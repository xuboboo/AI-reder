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

from contextlib import aclosing

import asyncio
import json
import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

from app.collectors.base import BaseCollector, CollectedItem, CollectorError, SourceHTTPError
from app.services.normalization import clean_text, has_cjk

logger = logging.getLogger(__name__)

# region agent log
_DEBUG_LOG_PATH = Path(r"C:\Users\YDSD\Desktop\ai-reader\AI-reder\.cursor\debug-552ec0.log")
_DEBUG_SESSION_ID = "552ec0"


def _debug_write(run_id: str, hypothesis_id: str, location: str, message: str, data: dict[str, Any]) -> None:
    if not run_id:
        return
    timestamp = int(datetime.now(timezone.utc).timestamp() * 1000)
    payload = {
        "sessionId": _DEBUG_SESSION_ID,
        "runId": run_id,
        "hypothesisId": hypothesis_id,
        "location": location,
        "message": message,
        "data": data,
        "timestamp": timestamp,
        "id": f"log_{timestamp}_{hypothesis_id}",
    }
    try:
        with _DEBUG_LOG_PATH.open("a", encoding="utf-8") as debug_file:
            debug_file.write(json.dumps(payload, ensure_ascii=False) + "\n")
    except OSError:
        logger.warning("debug instrumentation could not write its session log", exc_info=True)
# endregion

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
from app.services.source_patterns import APPID_RE


def _snapshot_is_complete(data: dict[str, Any]) -> bool:
    if not isinstance(data, dict):
        return False
    categories = data.get("categories")
    if not isinstance(categories, dict) or not categories:
        return False
    try:
        requested = data.get("categories_requested")
        if requested is not None and set(categories) != set(requested):
            return False
        expected = data.get("expected_pages")
        if isinstance(expected, dict):
            if set(expected) != set(categories):
                return False
            for slug, urls in expected.items():
                if not isinstance(urls, list) or not urls:
                    return False
                stats = categories.get(slug)
                if (
                    not isinstance(stats, dict)
                    or int(stats.get("pages_expected") or 0) != len(urls)
                    or int(stats.get("pages_captured") or 0) != len(urls)
                ):
                    return False
            if data.get("page_errors"):
                return False
            return True
        return all(
            isinstance(stats, dict)
            and (
                (
                    int(stats.get("pages_expected") or 0) <= 0
                    and int(stats.get("data_total") or 0) > 0
                    and int(stats.get("collected") or 0) >= int(stats.get("data_total") or 0)
                )
                or (
                    int(stats.get("pages_expected") or 0) > 0
                    and int(stats.get("pages_captured") or 0) == int(stats.get("pages_expected") or 0)
                )
            )
            for stats in categories.values()
        )
    except (TypeError, ValueError):
        return False


def _latest_complete_snapshot(
    audit_dir: Path | None = None,
    *,
    debug_run_id: str = "",
) -> dict[str, dict[str, Any]]:
    """Load the newest integrity-checked full-catalog snapshot, if available.

    The standard HTML list endpoint only exposes about 19k entries. The
    Playwright audit captures the category-only tail; using only complete
    snapshots here lets that tail participate in the same bounded detail
    rotation without treating a partial capture as catalog evidence.
    """
    directory = audit_dir or Path(os.environ.get("Q360_AUDIT_DIR", r"E:\\radar-qihoo360\\snapshots"))
    try:
        candidates = sorted(directory.glob("q360_snapshot_*.json"), reverse=True)
    except OSError:
        candidates = []
    for path in candidates:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            logger.warning("qihoo360 snapshot unreadable %s: %s", path, exc)
            continue
        sids = data.get("sids") if isinstance(data, dict) else None
        if _snapshot_is_complete(data) and isinstance(sids, dict):
            try:
                modified = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
                age_hours = round((datetime.now(timezone.utc) - modified).total_seconds() / 3600, 2)
            except OSError:
                age_hours = None
            # region agent log
            _debug_write(
                debug_run_id,
                "H4",
                "app/collectors/qihoo360.py:_latest_complete_snapshot",
                "selected complete catalog snapshot",
                {
                    "snapshot_file": path.name,
                    "snapshot_age_hours": age_hours,
                    "snapshot_sids": len(sids),
                    "categories": len(data.get("categories") or {}),
                    "integrity_complete": True,
                },
            )
            # endregion
            # region agent log
            _debug_write(
                debug_run_id,
                "H7",
                "app/collectors/qihoo360.py:_latest_complete_snapshot",
                "snapshot selection path and candidate inventory",
                {
                    "selected_snapshot_path": str(path),
                    "reader_audit_directory": str(directory),
                    "candidate_snapshot_files": len(candidates),
                },
            )
            # endregion
            return sids
        logger.warning("qihoo360 snapshot incomplete; ignoring %s", path)
    # region agent log
    _debug_write(
        debug_run_id,
        "H4",
        "app/collectors/qihoo360.py:_latest_complete_snapshot",
        "no complete catalog snapshot available",
        {"directory_exists": directory.is_dir(), "candidate_files": len(candidates)},
    )
    # endregion
    return {}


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

    def _snapshot_poll_candidates(self, already_collected: set[str]) -> dict[str, CollectedItem]:
        """Add full-snapshot listings selected by the runner's detail rotation.

        These ids are absent from the normal aggregate walk, so without this
        bridge their detail URLs can exist in the database but never reach the
        collector for version verification.
        """
        debug_run_id = getattr(self, "_debug_run_id", "")
        snapshot = _latest_complete_snapshot(debug_run_id=debug_run_id)
        snapshot_ids = set(snapshot)
        ordered_poll_ids = sorted(self.poll_ids, key=lambda value: self.poll_rank.get(value, 1 << 30))
        result: dict[str, CollectedItem] = {}
        missing_name = 0
        invalid_id = 0
        for sid in ordered_poll_ids:
            if sid in already_collected:
                continue
            entry = snapshot.get(sid)
            if not isinstance(entry, dict):
                continue
            name = clean_text(str(entry.get("name") or ""))
            if not name:
                missing_name += 1
                continue
            if not sid.isdigit():
                invalid_id += 1
                continue
            slug = str(entry.get("slug") or "xtgj")
            if slug not in BAOKU_CATS:
                slug = "xtgj"
            detail_url = f"https://baoku.360.cn/{slug}/{sid}.html"
            result[sid] = CollectedItem(
                source=self.source,
                store_item_id=sid,
                name=name,
                category=clean_text(str(entry.get("category") or "")) or None,
                detail_url=detail_url,
                raw_metadata={"full_catalog_snapshot": True},
                evidence_url=detail_url,
            )
        # region agent log
        _debug_write(
            debug_run_id,
            "H1",
            "app/collectors/qihoo360.py:_snapshot_poll_candidates",
            "full snapshot membership versus catalog and poll queue",
            {
                "snapshot_ids": len(snapshot_ids),
                "known_snapshot_ids": len(snapshot_ids & self.known_ids),
                "new_snapshot_ids_not_in_catalog": len(snapshot_ids - self.known_ids),
                "runner_poll_ids": len(self.poll_ids),
                "snapshot_ids_in_runner_poll": len(snapshot_ids & self.poll_ids),
                "snapshot_ids_already_in_aggregate_walk": len(snapshot_ids & already_collected),
                "snapshot_tail_candidates_selected": len(result),
                "new_snapshot_ids_selected": sum(sid not in self.known_ids for sid in result),
                "known_snapshot_ids_outside_poll_and_walk": len(
                    (snapshot_ids & self.known_ids) - self.poll_ids - already_collected
                ),
                "snapshot_candidates_missing_name": missing_name,
                "snapshot_candidates_invalid_id": invalid_id,
            },
        )
        # endregion
        return result

    async def collect_iter(self):
        self._debug_run_id = getattr(self, "_debug_run_id", "") or (
            f"qihoo360-{int(datetime.now(timezone.utc).timestamp() * 1000)}"
        )
        sem = asyncio.Semaphore(self.effective_concurrency(min(3, self.settings.qihoo360_detail_concurrency)))
        collected: dict[str, CollectedItem] = {}
        early_ids: set[str] = set()
        enrich_ids: set[str] = set()
        unlinked_poll_ids: set[str] = set()
        detail_stats: dict = {}
        unlinked_stats: dict = {}
        async def enrich(item: CollectedItem) -> CollectedItem:
            if not item.detail_url or item.store_item_id not in enrich_ids:
                return item
            if not self.claim_known_detail(item.store_item_id):
                return item
            is_snapshot_candidate = bool((item.raw_metadata or {}).get("full_catalog_snapshot"))
            is_unlinked_candidate = item.store_item_id in unlinked_poll_ids
            if is_snapshot_candidate:
                detail_stats["attempted"] += 1
            if is_unlinked_candidate:
                unlinked_stats["attempted"] += 1
            async with sem:
                try:
                    with self.detail_request(item.store_item_id):
                        response = await self.fetch(item.detail_url)
                    if is_snapshot_candidate:
                        status_key = str(response.status_code)
                        detail_stats["http_status_counts"][status_key] = (
                            detail_stats["http_status_counts"].get(status_key, 0) + 1
                        )
                    if len(response.content) > self.settings.resolver_max_response_bytes:
                        raise CollectorError("detail page exceeds size limit")
                    item = self.parse_detail_page(response.text, str(response.url), item)
                    item.evidence_body = response.content
                    item.evidence_status = response.status_code
                    item.evidence_content_type = response.headers.get("content-type")
                    item.evidence_headers = dict(response.headers)
                    item.raw_metadata["detail_verified"] = True
                    if is_snapshot_candidate:
                        detail_stats["detail_verified"] += 1
                        if item.version_claimed:
                            detail_stats["version_found"] += 1
                        else:
                            detail_stats["verified_without_version"] += 1
                    if is_unlinked_candidate:
                        unlinked_stats["detail_verified"] += 1
                        if item.version_claimed:
                            unlinked_stats["version_found"] += 1
                        else:
                            unlinked_stats["verified_without_version"] += 1
                except (SourceHTTPError, CollectorError) as exc:
                    if is_snapshot_candidate:
                        if isinstance(exc, SourceHTTPError):
                            detail_stats["source_http_failure"] += 1
                            status_key = str(exc.status_code or exc.kind)
                            detail_stats["http_status_counts"][status_key] = (
                                detail_stats["http_status_counts"].get(status_key, 0) + 1
                            )
                        else:
                            detail_stats["parse_or_payload_failure"] += 1
                        if "soft-404" in str(exc):
                            detail_stats["soft_404"] += 1
                    if is_unlinked_candidate:
                        if isinstance(exc, SourceHTTPError):
                            unlinked_stats["source_http_failure"] += 1
                        else:
                            unlinked_stats["parse_or_payload_failure"] += 1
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
                        sid = item.store_item_id
                        collected[sid] = item
                        if sid not in self.known_ids and sid not in early_ids:
                            enrich_ids.add(sid)
                            item = await enrich(item)
                            collected[sid] = item
                            early_ids.add(sid)
                            yield item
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

        # Bridge the full-catalog snapshot's category-only tail into this
        # source run's normal, leased detail-poll budget. These rows then use
        # the same rate limits, version parser, anti-flap window, and upsert
        # path as listings found by the aggregate walk.
        snapshot_candidates = self._snapshot_poll_candidates(set(collected))
        collected.update(snapshot_candidates)
        if snapshot_candidates:
            logger.info("baoku full-snapshot poll candidates=%d", len(snapshot_candidates))

        # Enrichment: baoku list pages carry no version; fetch detail pages for
        # genuinely new ids and the runner's poll rotation so versions land in
        # the same run instead of waiting for the slow detail-poll cycle. New
        # ids are never budget-capped: a new release must be announced in the
        # same cycle; the budget trims only the known-id rotation.
        budget = max(50, self.settings.qihoo360_detail_budget)
        unknown_ids = sorted(sid for sid in collected if sid not in self.known_ids)
        unknown_detail = set(unknown_ids)
        self.known_detail_budget = max(0, budget - len(unknown_detail))
        poll_cap = max(0, self.known_detail_budget - self.known_detail_requests)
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

        detail_stats = {
            "snapshot_candidates_planned": sum(sid in enrich_ids for sid in snapshot_candidates),
            "detail_budget": budget,
            "aggregate_unknown_ids": len(unknown_ids),
            "snapshot_tail_seen": len(snapshot_candidates),
            "snapshot_tail_selected_after_budget": sum(sid in enrich_ids for sid in snapshot_candidates),
            "attempted": 0,
            "detail_verified": 0,
            "version_found": 0,
            "verified_without_version": 0,
            "source_http_failure": 0,
            "parse_or_payload_failure": 0,
            "soft_404": 0,
            "http_status_counts": {},
        }
        unlinked_poll_ids = set(getattr(self, "_debug_unlinked_poll_ids", set()))
        unlinked_stats = {
            "selected": len(unlinked_poll_ids),
            "attempted": 0,
            "detail_verified": 0,
            "version_found": 0,
            "verified_without_version": 0,
            "source_http_failure": 0,
            "parse_or_payload_failure": 0,
        }

        async with aclosing(self.enrich_in_priority_order(enrich,
            lambda: (item for item in collected.values() if item.store_item_id not in early_ids),
            limit=max(32, self.effective_concurrency(min(3, self.settings.qihoo360_detail_concurrency)) * 2))) as enriched_stream:
            async for item in enriched_stream:
                yield item
        # region agent log
        _debug_write(
            self._debug_run_id,
            "H3",
            "app/collectors/qihoo360.py:collect_iter",
            "full snapshot detail fetch and version parse outcomes",
            detail_stats,
        )
        # endregion
        # region agent log
        _debug_write(
            self._debug_run_id,
            "H2",
            "app/collectors/qihoo360.py:collect_iter",
            "version verification outcomes for unlinked snapshot members",
            unlinked_stats,
        )
        # endregion

    async def collect(self) -> list[CollectedItem]:
        return [item async for item in self.collect_iter()]

    @staticmethod
    def _extract_item_id(url: str | None) -> str | None:
        if not url:
            return None
        match = re.search(r"(?:soft|id|sid|product)[_=/.-]?(\d{2,})", url, re.I)
        return match.group(1) if match else None

    def parse_detail_page(self, html: str, detail_url: str, base: CollectedItem) -> CollectedItem:
        """Extract labeled fields (版本/更新时间/大小) from a baoku detail page.

        Two layouts are supported:
        - legacy: <span class="type-name">版本</span> + <span class="type-info">…</span>
          and a .soft-name product block;
        - 2026-12 redesign: .bk-hero-meta-item pairs (.bk-hero-meta-label /
          .bk-hero-meta-value) and an h1 product name (no .soft-name, no
          span.type-name).
        Pages for dead appids come back as soft-404 shells and are rejected.
        """
        soup = BeautifulSoup(html, "lxml")
        title_node = soup.find("title")
        title_text = title_node.get_text(strip=True) if title_node else ""
        if not title_text or "404" in title_text[:12] or len(html) < 3000:
            raise CollectorError(f"soft-404 or empty baoku detail page: {detail_url}")
        if "/404.html" in detail_url:
            raise CollectorError(f"soft-404 baoku shell page: {detail_url}")
        soft_node = soup.select_one(".soft-name") or soup.select_one("h1.soft-name")
        hero_items = soup.select(".bk-hero-meta-item")
        # 360 下架的 appid 仍留在列表页，详情页会 302 到站点通用 404 壳页：
        # 没有商品区块（旧 .soft-name / 新版 .bk-hero-meta-item）才是死链。
        if soft_node is None and not hero_items:
            raise CollectorError(f"soft-404 baoku shell page: {detail_url}")

        # Product name: legacy pages carry .soft-name; the 2026 redesign shows
        # it in the h1. backfill/audit rows may arrive with an empty base.name.
        detail_name = None
        if soft_node is not None:
            detail_name = clean_text(soft_node.get_text(" ", strip=True))
        else:
            h1_node = soup.select_one("h1")
            if h1_node is not None:
                detail_name = clean_text(h1_node.get_text(" ", strip=True))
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
        # 2026-12 redesign: label/value pairs inside .bk-hero-meta.
        for hero_item in hero_items:
            label_node = hero_item.select_one(".bk-hero-meta-label")
            value_node = hero_item.select_one(".bk-hero-meta-value")
            if label_node is None or value_node is None:
                continue
            label = clean_text(label_node.get_text(strip=True))
            value = clean_text(value_node.get_text(" ", strip=True))
            if label and value and label not in labeled:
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
