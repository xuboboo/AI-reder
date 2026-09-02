"""Qihoo 360 collector backed by baoku.360.cn category pagination.

The old open.soft.360.cn newest.php only exposed a handful of rows; the real
catalog lives on baoku.360.cn/soft/list?catId=N&page=P (SSR, 50/page). catId is
ignored by the server (every category returns the same ranking), so a single
walk over catId=0 covers the whole catalog.
"""
from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timezone

import httpx
from bs4 import BeautifulSoup

from app.collectors.base import BaseCollector, CollectedItem, CollectorError, SourceHTTPError
from app.services.normalization import clean_text, has_cjk

logger = logging.getLogger(__name__)

BAOKU_CATS = [0, 149, 150, 151, 153, 100000409, 157, 154, 155, 156, 152,
              158, 159, 100000186, 161, 162, 163, 165, 167, 168, 100000376, 169]
EMPTY_STOP = 5
# Baoku sids are numeric of any length — short sids (e.g. "25" 腾讯视频, "202"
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
            # src attributes on baoku carry a leading space; strip before
            # normalizing so scheme detection actually matches. A row without
            # the icon element is not fatal: every other optional field here is
            # None-guarded, and an unguarded .get() on a missing <img> raised
            # AttributeError out of the whole collect_iter generator, failing
            # the entire crawl run over one malformed list row.
            icon = ((img.get("src") if img else None) or "").strip() or None
            # qhimg CDN serves both schemes; pin to https so the strict
            # img-src CSP (self, data:, https:) never blocks the icon.
            if icon and icon.startswith("http://"):
                icon = "https://" + icon[len("http://"):]
            items.append(
                CollectedItem(
                    source=self.source,
                    store_item_id=sid,
                    name=name,
                    description=desc,
                    download_reference=dl_url,
                    icon_url=icon,
                    # Only real appids have a public detail page; placeholder
                    # sids from featured slots would render a 404.
                    detail_url=f"https://baoku.360.cn/soft/show/appid/{sid}" if APPID_RE.fullmatch(sid) else None,
                    raw_metadata={"baoku_list": page_url, "size_text": size_text, "rating": rating},
                    evidence_url=page_url,
                )
            )
        # Baoku does not render pagination anchors; pages are walked numerically.
        return items, []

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

        for cat_id in BAOKU_CATS:
            empties = 0
            page = 1
            while empties < EMPTY_STOP:
                url = f"https://baoku.360.cn/soft/list?catId={cat_id}&page={page}"
                response = await fetch_page(url)
                if response is None:
                    break
                items, _ = self.parse_list_page(response.text, str(response.url))
                if not items:
                    empties += 1
                else:
                    empties = 0
                    for item in items:
                        collected[item.store_item_id] = item
                page += 1
                await asyncio.sleep(0.30)
            else:
                # EMPTY_STOP consecutive empty pages: this category genuinely
                # ran out of rows (the loop was not broken out of).
                categories_completed += 1

        self.walk_report = {
            "completed": categories_completed == len(BAOKU_CATS) and not failed_pages,
            "pages": page_count,
            "items_seen": len(collected),
            "categories": len(BAOKU_CATS),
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