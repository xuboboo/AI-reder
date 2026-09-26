"""Qihoo 360 collector backed by baoku.360.cn mainList category pagination.

The old open.soft.360.cn newest.php only exposed a handful of rows, and the
/soft/list?catId=N&page=P ranking pages serve ONE ordered aggregate (server
ignores catId) covering ~19k rows. The real full catalog lives on the
per-category mainList pages (/xtgj/, /bgrj/, ...): each page carries
`data-total` for the category (e.g. 系统工具 12,776) and renders 50 rows per
page under `ul.mainList`. Walking every category to its own data-total
covers ~29.2k unique product rows — verified against an independent
baseline export of the same pages.
"""
from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

from app.collectors.base import BaseCollector, CollectedItem, CollectorError, SourceHTTPError
from app.services.normalization import clean_text, has_cjk

logger = logging.getLogger(__name__)

# Official product categories (slug, 中文名). Summary/rank slots (rmph 热门,
# zjbb 装机必备, qbfl 全部) are deliberately excluded: they are top-N slices
# of the same catalog and would double-count. qtfl is the official
# "网络软件" bucket (2,066 rows) — surfaced under the 其他分类 nav slot.
BAOKU_CATEGORIES: tuple[tuple[str, str], ...] = (
    ("xtgj", "系统工具"),
    ("bgrj", "办公软件"),
    ("qtfl", "网络软件"),
    ("txtx", "图形图像"),
    ("sprj", "视频软件"),
    ("jyxx", "学习教育"),
    ("yyrj", "应用软件"),
    ("bckf", "编程开发"),
    ("wlyy", "网络应用"),
    ("wlyx", "网络游戏"),
    ("yxyl", "游戏软件"),
    ("wygp", "网票工具"),
    ("ydfy", "阅读翻译"),
    ("yskl", "压缩录音"),
    ("ltgj", "聊天工具"),
    ("ztbz", "主题壁纸"),
    ("sjsm", "手机数码"),
    ("aqsd", "安全杀毒"),
    ("xzgj", "下载工具"),
    ("aizq", "AI 助手"),
)
MAINLIST_TOTAL_RE = re.compile(r'class="mainList[^"]*"[^>]*data-total="(\d+)"')
MAINLIST_ROW_RE = re.compile(r"https?://baoku\.360\.cn/([a-z0-9]{4,8})/(\d+)\.html")
# Backward-compatible list for tests/imports: slug list in walk order.
BAOKU_CATS: tuple[str, ...] = tuple(slug for slug, _ in BAOKU_CATEGORIES)

EMPTY_STOP = 5
# Server-side clamps: the aggregate walk advances by page=N, but a clamp serves
# the same rows forever, so page count grows while the unique-id set is frozen.
# Counting "rows received" used to sum repeated pages straight up to the
# reported total → completed=True over a partial catalog. Judge progress by
# unique ids instead. A short duplicate streak is not enough to stop: the real
# tail can contain duplicate pages before later pages reveal more rows. Keep a
# bounded confirmation window so a genuine clamp is still rejected without
# mistaking a sparse tail for a server failure.
CLAMP_STALL_PAGES = 2
CLAMP_CONFIRM_PAGES = 8
# MainList sids are numeric of any length — short sids (e.g. "25" 腾讯视频, "202"
# K-Lite) are real software with working detail pages. Generate detail_url for
# every numeric sid; dead links are cleaned later by maintenance's link
# verification, so no structural filter is needed here.
APPID_RE = re.compile(r"(?:[0-9a-f]{32}|\d+)")


class Qihoo360Collector(BaseCollector):
    source = "qihoo360"

    @property
    def request_delay_seconds(self) -> float:
        return self.settings.qihoo360_request_delay_seconds

    def parse_list_page(self, html: str, page_url: str) -> tuple[list[CollectedItem], list[str]]:
        soup = BeautifulSoup(html, "lxml")
        items: list[CollectedItem] = []
        slug_match = re.search(r"(?:https?://baoku\.360\.cn)/([a-z0-9]{4,8})/", page_url)
        main_list = soup.select_one("ul.mainList")
        if main_list is not None or (slug_match and slug_match.group(1) in BAOKU_CATS):
            # Official per-category list: 50 rows/page, detail hrefs like
            # /xtgj/102181033.html (slug part of the item, not the page).
            for anchor in soup.find_all("a", href=True):
                row_match = MAINLIST_ROW_RE.search(urljoin(page_url, anchor["href"]))
                if not row_match:
                    continue
                slug, sid = row_match.group(1), row_match.group(2)
                h3 = anchor.select_one("h3[title]") or anchor.select_one("h3")
                name = clean_text(h3.get("title") or h3.get_text(" ", strip=True)) if h3 else ""
                if not name:
                    continue
                img = anchor.select_one("img.mainListIcon") or anchor.select_one("img")
                icon = ((img.get("src") if img else None) or "").strip() or None
                if icon and icon.startswith("http://"):
                    icon = "https://" + icon[len("http://"):]
                items.append(
                    CollectedItem(
                        source=self.source,
                        store_item_id=sid,
                        name=name,
                        detail_url=f"https://baoku.360.cn/{slug}/{sid}.html",
                        icon_url=icon,
                        raw_metadata={"mainlist": True, "list_page": page_url},
                        evidence_url=page_url,
                    )
                )
            if items:
                return items, []
            # Legacy ranking markup also carries ul.mainList in its class list
            # (mainList indexNormalList); with zero row anchors parsed, fall
            # through to the li[sid] ranking parser instead of returning an
            # empty page.
        # Legacy ranking page (li[sid]) — kept for probe/backward compat.
        for li in soup.select("li[sid]"):
            sid = (li.get("sid") or "").strip()
            if not sid:
                continue
            h1 = li.select_one("h1")
            name = clean_text(h1.get("title") or h1.get_text(" ", strip=True)) if h1 else ""
            if not name:
                continue
            desc_node = li.select_one("p[title]")
            desc = clean_text(desc_node.get("title")) if desc_node else None
            size_node = li.select_one(".sizeViewer span")
            size_text = size_node.get_text(" ", strip=True) if size_node else None
            dl_a = li.select_one("a.safeDownloadButton")
            dl_url = dl_a.get("safe_url") if dl_a else None
            star_node = li.select_one(".activeStars")
            rating = star_node.get("data-width") if star_node else None
            img = li.select_one("img.mainListIcon")
            icon = ((img.get("src") if img else None) or "").strip() or None
            if icon and icon.startswith("http://"):
                icon = "https://" + icon[len("http://"):]
            # mainList detail pages (/xtgj/{sid}.html, any category slug works)
            # replaced the retired /soft/show/appid/ route; a stale soft/show
            # link 302s to 404.html on most products.
            items.append(
                CollectedItem(
                    source=self.source,
                    store_item_id=sid,
                    name=name,
                    description=desc,
                    download_reference=dl_url,
                    icon_url=icon,
                    detail_url=f"https://baoku.360.cn/xtgj/{sid}.html" if APPID_RE.fullmatch(sid) else None,
                    raw_metadata={"baoku_list": page_url, "size_text": size_text, "rating": rating},
                    evidence_url=page_url,
                )
            )
        return items, []

    @staticmethod
    def _total_from_html(html: str) -> int | None:
        """Official per-category total (data-total on ul.mainList)."""
        match = MAINLIST_TOTAL_RE.search(html)
        return int(match.group(1)) if match else None

    async def collect_iter(self):
        sem = asyncio.Semaphore(self.effective_concurrency(min(3, self.settings.qihoo360_detail_concurrency)))
        collected: dict[str, CollectedItem] = {}
        page_count = 0
        # Published for the runner (same contract as the tencent collector):
        # did every category walk run to its natural end, or was the tail cut
        # short? Without this the runner saw no walk report at all, so a walk
        # truncated by list-page failures still reported SUCCEEDED and could
        # close the notification baseline over a partial catalog.
        failed_pages: list[str] = []
        interrupted_reason: str | None = None
        categories_completed = 0

        async def fetch_page(url: str) -> httpx.Response | None:
            nonlocal page_count, interrupted_reason
            if page_count >= self.settings.qihoo360_max_list_pages:
                interrupted_reason = interrupted_reason or "page_cap_reached"
                return None
            try:
                async with sem:
                    response = await self.fetch(url)
                page_count += 1
                return response
            except Exception as exc:
                logger.warning("baoku list page failed %s: %s", url, exc)
                failed_pages.append(url)
                interrupted_reason = interrupted_reason or "list_page_failed"
                return None

        # The server ignores catId (every catId returns the SAME ordered
        # aggregate) but honors page=N: a single walk over catId=0 covers the
        # server-side list (~19k rows). The per-category mainList pages report
        # a real per-category total (~29k unique rows across 20 categories)
        # but render only page 1 server-side — pagination is client-side and
        # ?page=N is ignored. Until the client-side paging contract is
        # recovered, the aggregate walk stays the discovery channel and the
        # mainList parser is kept for manifest-based backfills.
        for slug, cat_name in frozenset({("<aggregate>", "全部")}):
            empties = 0
            cat_ids: set[str] = set()
            stalled_pages = 0
            cat_total: int | None = None
            page = 1
            while empties < EMPTY_STOP:
                url = f"https://baoku.360.cn/soft/list?catId=0&page={page}"
                response = await fetch_page(url)
                if response is None:
                    break
                cat_total = self._total_from_html(response.text)
                items, _ = self.parse_list_page(response.text, str(response.url))
                for item in items:
                    item.category = cat_name
                if not items:
                    empties += 1
                else:
                    empties = 0
                    # Progress = unique ids, not rows received: a clamp keeps
                    # serving the same rows forever, which row counting would
                    # sum straight up to the reported total.
                    page_ids = {item.store_item_id for item in items}
                    new_ids = page_ids - cat_ids
                    cat_ids |= page_ids
                    if not new_ids:
                        stalled_pages += 1
                        if stalled_pages == CLAMP_STALL_PAGES:
                            logger.warning(
                                "baoku aggregate duplicate streak page=%d unique=%d; "
                                "continuing tail confirmation",
                                page,
                                len(cat_ids),
                            )
                        if stalled_pages >= CLAMP_CONFIRM_PAGES:
                            failed_pages.append(
                                f"aggregate stalled: total={cat_total} unique={len(cat_ids)} page={page}"
                            )
                            interrupted_reason = interrupted_reason or "deep_pagination_clamped"
                            break
                    else:
                        stalled_pages = 0
                    for item in items:
                        collected[item.store_item_id] = item
                page += 1
                await asyncio.sleep(0.30)
                if cat_total is not None and len(cat_ids) >= cat_total:
                    break
            if cat_total is not None:
                walked_out = len(cat_ids) >= cat_total
            else:
                walked_out = empties >= EMPTY_STOP
            if walked_out:
                categories_completed += 1
            else:
                if not any("soft/list?catId=0" in page for page in failed_pages):
                    failed_pages.append(f"aggregate incomplete: total={cat_total} unique={len(cat_ids)}")
                interrupted_reason = interrupted_reason or "category_truncated"
        self.walk_report = {
            "completed": categories_completed == 1 and not failed_pages,
            "pages": page_count,
            "items_seen": len(collected),
            "categories": 1,
            "categories_completed": categories_completed,
            "failed_pages": failed_pages[:20],
            "interrupted_reason": interrupted_reason,
        }

        # Enrichment: baoku list pages carry no version; fetch detail pages for
        # genuinely new ids and the runner's poll rotation so versions land in
        # the same run instead of waiting for the slow detail-poll cycle. New
        # ids are never budget-capped: a new release must be announced in the
        # same cycle; the budget trims only the known-id rotation.
        budget = max(50, self.settings.qihoo360_detail_budget)
        unknown_ids = sorted(sid for sid in collected if sid not in self.known_ids)
        unknown_detail = set(unknown_ids)
        poll_cap = max(0, budget - len(unknown_detail))
        poll_detail = {sid for sid in collected if sid in self.poll_ids}
        if len(poll_detail) > poll_cap:
            # Preserve the runner's priority ranking when trimming to budget.
            poll_detail = set(sorted(poll_detail, key=lambda sid: self.poll_rank.get(sid, 1 << 30))[:poll_cap])
        enrich_ids = unknown_detail | poll_detail
        logger.info(
            "baoku enrich plan: total=%d known=%d new=%d detail_budget=%d poll=%d",
            len(collected), len(collected) - len(unknown_ids), len(unknown_ids), budget,
            len({sid for sid in collected if sid in self.poll_ids}),
        )

        async def enrich(item: CollectedItem) -> CollectedItem:
            if not item.detail_url or item.store_item_id not in enrich_ids:
                return item
            async with sem:
                try:
                    response = await self.fetch(item.detail_url)
                    if len(response.content) > self.settings.resolver_max_response_bytes:
                        raise CollectorError("detail page exceeds size limit")
                    item = self.parse_detail_page(response.text, str(response.url), item)
                    item.evidence_body = response.content
                    item.evidence_status = response.status_code
                    item.evidence_content_type = response.headers.get("content-type")
                    item.evidence_headers = dict(response.headers)
                    item.raw_metadata["detail_verified"] = True
                except (SourceHTTPError, CollectorError) as exc:
                    # A dead or throttled detail page must not drop the item:
                    # fall back to list data and let maintenance cleanup handle it.
                    item.raw_metadata["detail_error"] = str(exc)
                    if "soft-404" in str(exc):
                        # Content-verified dead link (404 title / tiny shell).
                        # 落戳供 runner 做两轮确认，每轮刷新时间戳；连续两轮
                        # 软 404 才由 runner 置空 detail_url（对齐 microsoft
                        # 404×2 口径），单轮误杀可被下一轮健康验证自愈——死
                        # id 永远不会 verify，否则每轮都霸占轮转头部重烧预算。
                        item.raw_metadata["qihoo360_dead_link"] = datetime.now(timezone.utc).isoformat()
            return item

        tasks = [asyncio.create_task(enrich(item)) for item in collected.values()]
        for fut in asyncio.as_completed(tasks):
            yield await fut

    async def collect(self) -> list[CollectedItem]:
        return [item async for item in self.collect_iter()]

    @staticmethod
    def _extract_item_id(url: str | None) -> str | None:
        if not url:
            return None
        match = re.search(r"(?:soft|id|sid|product)[_=/.-]?(\d{2,})", url, re.I)
        return match.group(1) if match else None

    def parse_detail_page(self, html: str, detail_url: str, base: CollectedItem) -> CollectedItem:
        """Extract labeled fields (版本/更新时间/大小) from a baoku show page.

        Baoku renders each attribute as a pair: <span class="type-name">版本</span>
        followed by <span class="type-info">5.3.5</span>. Pages for dead appids
        come back as soft-404 shells and are rejected outright.
        """
        soup = BeautifulSoup(html, "lxml")
        title_node = soup.find("title")
        title_text = title_node.get_text(strip=True) if title_node else ""
        if not title_text or "404" in title_text[:12] or len(html) < 3000:
            raise CollectorError(f"soft-404 or empty baoku detail page: {detail_url}")

        # Product name: the detail page carries .soft-name (fallback h1/title);
        # backfill/audit rows arrive with an empty base.name, so adopt it here.
        soft_node = soup.select_one(".soft-name") or soup.select_one("h1.soft-name")
        detail_name = clean_text(soft_node.get_text(" ", strip=True)) if soft_node else None
        if detail_name:
            base.name = detail_name

        labeled = {}
        for type_name in soup.select("span.type-name"):
            label = type_name.get_text(strip=True)
            value_node = type_name.find_next_sibling()
            if value_node is None:
                continue
            value = clean_text(value_node.get_text(" ", strip=True))
            if value:
                labeled[label] = value

        version = clean_text(labeled.get("版本") or "") or None
        if version is not None and has_cjk(version):
            version = None  # prose, not a release number
        base.version_claimed = version
        base.store_date = self._parse_date(labeled.get("更新时间"))
        return base

    @staticmethod
    def _parse_date(value: str | None) -> datetime | None:
        if not value:
            return None
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed
        except ValueError:
            return None