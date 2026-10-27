from __future__ import annotations

from contextlib import aclosing

import asyncio
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup, Tag
from dateutil import parser as date_parser

from app.collectors.base import BaseCollector, CollectedItem, CollectorError, SourceHTTPError
from app.services.normalization import clean_text, has_cjk, stable_item_id, strip_display_brackets

logger = logging.getLogger(__name__)

DETAIL_RE = re.compile(r"/detail/\d+/detail_(\d+)\.html", re.I)
SITEMAP_LOC_RE = re.compile(r"<loc>\s*(.*?)\s*</loc>", re.I)

# Patient-retry policy for the luban getSoftList pagination walk. A mid-walk
# 500 used to silently truncate the rest of the catalog for the run while the
# run still reported SUCCEEDED. Deep-offset 500s are usually transient, so the
# walk retries a failing page with growing waits before recording a gap and
# probing deeper offsets; only repeated dead pages abandon the tail.
LUBAN_PAGE_SIZE = 100
LUBAN_PAGE_PATIENT_RETRIES = 2
LUBAN_STALL_RETRY_WAIT_SECONDS = 30.0
LUBAN_MAX_STALL_SECONDS = 900.0
LUBAN_MAX_CONSECUTIVE_DEAD_PAGES = 3
# Deep-pagination clamp detection: luban has been observed to clamp deep
# offsets back to the tail page, so the walk keeps "advancing" offset by
# len(list) while the unique-id set has stopped growing — offset then reaches
# total with a partial catalog, the run reports completed, and the
# notification baseline closes over a silently missing tail. Two consecutive
# all-duplicate pages mean the offset is fictional: stop trusting it and
# report the stall instead of pretending the walk finished.
LUBAN_STALL_PAGE_LIMIT = 2
# Completion-guard slack: rows without a usable sid are filtered out, so
# items_seen may legitimately trail total by a hair; tolerate max(10, 1%)
# shortfall before disqualifying an "offset reached total" completion.
LUBAN_WALK_TOTAL_SLACK_RATIO = 0.01


class TencentCollector(BaseCollector):
    source = "tencent"

    @property
    def request_delay_seconds(self) -> float:
        return self.settings.tencent_request_delay_seconds

    def parse_list_page(self, html: str, page_url: str) -> tuple[list[CollectedItem], list[str]]:
        soup = BeautifulSoup(html, "lxml")
        found: dict[str, CollectedItem] = {}

        for anchor in soup.find_all("a", href=True):
            detail_url = urljoin(page_url, anchor["href"])
            match = DETAIL_RE.search(urlparse(detail_url).path)
            if not match:
                continue
            item_id = match.group(1)
            container = anchor.find_parent(["li", "article", "section", "div"]) or anchor
            name = self._extract_name(anchor, container)
            if not name or name in {"立即下载", "普通下载", "详情"}:
                continue
            icon = None
            image = container.find("img") if isinstance(container, Tag) else None
            if isinstance(image, Tag):
                icon = (image.get("data-src") or image.get("src") or "").strip() or None
                if icon:
                    icon = urljoin(page_url, str(icon))
            found[item_id] = CollectedItem(
                source=self.source,
                store_item_id=item_id,
                name=name,
                detail_url=detail_url,
                icon_url=icon,
                raw_metadata={"list_page": page_url},
                evidence_url=page_url,
            )

        next_pages: list[str] = []
        current_host = urlparse(page_url).netloc
        current_match = re.search(r"/(c\d+?)(?:-(\d+))?\.html", urlparse(page_url).path, re.I)
        current_cat = current_match.group(1) if current_match else None
        current_page = int(current_match.group(2)) if current_match and current_match.group(2) else 1
        for anchor in soup.find_all("a", href=True):
            label = clean_text(anchor.get_text(" ", strip=True)) or ""
            target = urljoin(page_url, anchor["href"])
            parsed = urlparse(target)
            if parsed.netloc != current_host or "/category/" not in parsed.path:
                continue
            if (
                "时间排序" in label
                or label in {"下一页", "下页", ">", "»"}
                or re.search(r"(?:-p|[?&]p(?:age)?=)\d+", target, re.I)
            ):
                next_pages.append(target)
                continue
            # Tencent paginates as /category/c0-2.html (NOT c0-p2.html). If we are
            # on page N of a category, add page N+1 so the BFS can walk the site.
            m = re.search(r"/(c\d+?)(?:-(\d+))?\.html", parsed.path, re.I)
            if m and current_cat and m.group(1) == current_cat and m.group(2):
                next_page = int(m.group(2))
                if next_page == current_page + 1:
                    next_pages.append(target)
        return list(found.values()), list(dict.fromkeys(next_pages))

    def parse_detail_page(self, html: str, detail_url: str, base: CollectedItem) -> CollectedItem:
        soup = BeautifulSoup(html, "lxml")
        # Soft-404 guard: pc.qq.com serves its custom error page with HTTP 200
        # and <title>404</title>. Parsing that used to mint junk listings whose
        # name ("404") and version came from the error page layout itself.
        title_node = soup.find("title")
        if title_node and title_node.get_text(strip=True) in {"404", "页面不存在"}:
            raise CollectorError(f"soft-404 detail page: {detail_url}")
        full_text = clean_text(soup.get_text("\n", strip=True)) or ""

        title = None
        for selector, attr in [
            ('meta[property="og:title"]', "content"),
            ('meta[name="description"]', "content"),
            ("h1", None),
            ("title", None),
        ]:
            node = soup.select_one(selector)
            if not node:
                continue
            value = node.get(attr) if attr else node.get_text(" ", strip=True)
            candidate = clean_text(str(value)) if value else None
            if candidate:
                title = re.sub(r"(?:下载|\s*[-_–—]?\s*腾讯软件中心).*$", "", candidate).strip(" \t-_–—")
                if title:
                    break

        base.name = title or base.name

        # Labeled attributes: pc.qq.com renders each as a cell
        #   <div class="soft-sys-info"><div class="sys-info-value">VALUE</div>
        #   <div class="sys-info-desc">LABEL</div></div>
        # (value BEFORE label). Reading them structurally is required: the
        # flattened page text is one long line, so an unanchored regex
        # `[^\n|]{2,160}` before "操作系统" used to swallow the whole header
        # block ("5.1.7.1 版本 2026-08-27 更新时间 立即下载 软件详情 讯飞同传...").
        labeled: dict[str, str] = {}
        for cell in soup.select(".soft-sys-info"):
            desc = cell.select_one(".sys-info-desc")
            value = cell.select_one(".sys-info-value")
            if not desc or not value:
                continue
            label = clean_text(desc.get_text(" ", strip=True))
            text = clean_text(value.get_text(" ", strip=True))
            if label and text:
                labeled.setdefault(label, text)

        def dom_value(*labels: str) -> str | None:
            for label in labels:
                value = labeled.get(label)
                if value:
                    return value
            return None

        version = dom_value("版本", "软件版本", "版本号")
        if version is None or has_cjk(version):
            version = self._match_labeled_value(
                full_text,
                [r"版本(?:号)?", r"软件版本"],
                r"[vV]?\d[\w.+_-]{0,80}",
                # \w matches CJK, so without this guard the extractor happily
                # captures marketing copy ("15继承了这一传统", "2026年最新官方正式")
                # as the version. A real version never contains prose.
                reject=has_cjk,
            )
        if version:
            base.version_claimed = version

        # No publisher extraction: pc.qq.com pages never render publisher info
        # (0/40 sampled detail pages contain 开发商/软件厂商/发布者). A regex
        # hunt for "作者" used to false-positive on "创作者" inside recommended-
        # software copy and stored 5.5k garbage rows in the catalog.

        os_claimed = dom_value("操作系统", "支持系统", "运行环境")
        if os_claimed is None or has_cjk(os_claimed):
            # OS claims are ASCII-ish ("win10/win11"); rejecting CJK keeps the
            # value-before-label fallback from grabbing page copy.
            os_claimed = self._match_labeled_value(
                full_text,
                [r"操作系统", r"支持系统", r"运行环境"],
                r"[^\n|]{2,60}",
                reject=has_cjk,
            )
        if os_claimed:
            base.os_claimed = os_claimed

        date_value = dom_value("更新时间", "更新日期", "发布日期")
        if date_value is None:
            date_value = self._match_labeled_value(
                full_text,
                [r"更新时间", r"更新日期", r"发布日期"],
                r"20\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}日?",
            )
        if date_value:
            base.store_date = self._parse_date(date_value)

        # Description: the real prose lives in .detail-desc ("软件详情 <text>
        # ... 点击查看更多"). meta[name=description] is SEO boilerplate ("2026年
        # 最新官方正式版...高速下载") and once even carried another store's copy.
        description_node = (
            soup.select_one(".detail-desc")
            or soup.select_one('[class*="intro"]')
            or soup.select_one('meta[name="description"]')
        )
        if description_node:
            if description_node.name == "meta":
                description = clean_text(description_node.get("content"))
            else:
                description = clean_text(description_node.get_text(" ", strip=True))
                # Strip the tab label prefix and the truncated "点击查看更多" tail.
                description = re.sub(r"^(?:软件详情|软件简介|详细介绍|软件介绍)\s*[:：]?", "", description)
                description = re.sub(r"(?:[.\s…]*点击(?:查看)?更多\s*$)|(?:\s*\.{2,}\s*$)", "", description).strip()
            if description:
                base.description = description

        for anchor in soup.find_all("a", href=True):
            href = urljoin(detail_url, anchor["href"])
            label = clean_text(anchor.get_text(" ", strip=True)) or ""
            if (
                "下载" in label
                or re.search(r"\.(?:exe|msi|msix|zip)(?:$|\?)", href, re.I)
                or any(token in href.lower() for token in ("download", "dldir", "softfile"))
            ):
                base.download_reference = href
                break

        base.raw_metadata.update({"detail_parser": "semantic-v2", "detail_text_length": len(full_text)})
        base.evidence_url = detail_url
        return base

    async def collect(self) -> list[CollectedItem]:
        """Backward-compatible batch entry: drain collect_iter()."""
        return [item async for item in self.collect_iter()]

    async def collect_iter(self):
        """Async generator: yields CollectedItems as soon as they are ready.

        Unknown ids are verified and yielded during the list walk. Known
        inventory retains its existing post-walk detail budget and emission
        semantics; each unknown id is enriched only once per pass.
        """
        # Primary channel: luban.m.qq.com getSoftList API. This is what the
        # site's "load more" uses; it covers the full catalog (36k+) with
        # name/version/size/desc in one request per 100 items, far beyond the
        # ~562 page cap of /category/cN-NN.html. The sitemap channel is retired
        # (it reintroduced de-listed historical ids); full-catalog backfills use
        # the standalone scripts in scripts/.
        candidates: dict[str, CollectedItem] = {}
        list_evidence: dict[str, tuple[bytes, int, str | None, dict[str, str]]] = {}
        early_ids: set[str] = set()
        enrich_ids: set[str] = set()
        semaphore = asyncio.Semaphore(self.effective_concurrency(self.settings.tencent_detail_concurrency))

        def apply_list_fallback(item: CollectedItem) -> CollectedItem:
            fallback = list_evidence.get(item.store_item_id)
            if fallback is None:
                return item
            body, status, content_type, headers = fallback
            item.evidence_body, item.evidence_status = body, status
            item.evidence_content_type, item.evidence_headers = content_type, headers
            item.list_evidence_body, item.list_evidence_status = body, status
            item.list_evidence_content_type, item.list_evidence_headers = content_type, headers
            item.list_evidence_url = item.evidence_url
            return item

        async def enrich(item: CollectedItem) -> CollectedItem:
            if not item.detail_url or item.store_item_id not in enrich_ids:
                return apply_list_fallback(item)
            # Only trust qq.com hosts for detail enrichment; a compromised or
            # malicious luban response must not redirect the server anywhere.
            parsed = urlparse(item.detail_url)
            hostname = (parsed.hostname or "").lower()
            if parsed.scheme not in {"http", "https"} or not (hostname == "qq.com" or hostname.endswith(".qq.com")):
                return apply_list_fallback(item)
            async with semaphore:
                if not self.claim_known_detail(item.store_item_id):
                    return apply_list_fallback(item)
                try:
                    with self.detail_request(item.store_item_id):
                        response = await self.fetch(item.detail_url)
                    if len(response.content) > self.settings.resolver_max_response_bytes:
                        raise CollectorError("detail page exceeds size limit")
                    item = self.parse_detail_page(response.text, str(response.url), item)
                    item.raw_metadata["tencent_detail_observed"] = True
                    item.raw_metadata["tencent_detail_version"] = clean_text(item.version_claimed) if item.version_claimed else None
                    item.evidence_body = response.content
                    item.evidence_status = response.status_code
                    item.evidence_content_type = response.headers.get("content-type")
                    item.evidence_headers = dict(response.headers)
                    # Keep both channels separately: the detail response is the
                    # authoritative build evidence while the Luban API response
                    # remains the independent list observation.
                    fallback = list_evidence.get(item.store_item_id)
                    if fallback is not None:
                        body, status, content_type, headers = fallback
                        item.list_evidence_body = body
                        item.list_evidence_status = status
                        item.list_evidence_content_type = content_type
                        item.list_evidence_headers = headers
                        item.list_evidence_url = item.evidence_url
                    item.raw_metadata["detail_verified"] = True
                except SourceHTTPError as exc:
                    # A single detail page being rate-limited/blocked must not
                    # discard the whole crawl: fall back to list data and let
                    # source-health cooling handle the throttled source.
                    item = apply_list_fallback(item)
                    item.raw_metadata["detail_error"] = str(exc)
                except CollectorError as exc:
                    item = apply_list_fallback(item)
                    if "soft-404" in str(exc):
                        # Content-verified dead link: pc.qq.com serves the error
                        # shell with HTTP 200 + <title>404</title>. 落戳供
                        # runner 做两轮确认（对齐 qihoo360 口径），连续两轮
                        # 软 404 才置空 detail_url——死 id 永远不会 verify，
                        # 否则每轮都霸占 nulls-first 轮转头部重烧预算。
                        item.raw_metadata["tencent_dead_detail"] = datetime.now(timezone.utc).isoformat()
                return item

        page_count = 0
        api_url = "https://luban.m.qq.com/api/public/softReportApi/getSoftList"
        # Published for the runner: did the paginated walk reach the end the
        # API reports, or was the tail abandoned after patient retries?
        self.walk_report: dict[str, object] = {
            "completed": False,
            "total": None,
            "pages": 0,
            "items_seen": 0,
            "interrupted_at_offset": None,
            "interrupted_reason": None,
            "gaps": [],
            "stall_seconds": 0.0,
        }

        offset = 0
        total = None
        walk_completed = False
        walk_interrupted_at: int | None = None
        walk_interrupted_reason: str | None = None
        walk_gaps: list[int] = []
        stall_seconds = 0.0
        patient_retries = 0
        consecutive_dead_pages = 0
        stall_pages = 0
        while page_count < self.settings.tencent_max_list_pages:
            url = f"{api_url}?c=0&sort=0&offset={offset}&limit=100&noplugin=0"
            try:
                response = await self.fetch(url)
            except CollectorError as exc:
                if patient_retries < LUBAN_PAGE_PATIENT_RETRIES:
                    patient_retries += 1
                    wait = LUBAN_STALL_RETRY_WAIT_SECONDS * patient_retries
                    if stall_seconds + wait > LUBAN_MAX_STALL_SECONDS:
                        walk_interrupted_at = offset
                        walk_interrupted_reason = "stall_budget_exhausted"
                        logger.error(
                            "tencent luban walk stalled offset=%s stall_seconds=%.0f: %s",
                            offset, stall_seconds, exc,
                        )
                        break
                    stall_seconds += wait
                    logger.warning(
                        "tencent luban api failed offset=%s (%s); patient retry %d/%d in %.0fs",
                        offset, exc, patient_retries, LUBAN_PAGE_PATIENT_RETRIES, wait,
                    )
                    await asyncio.sleep(wait)
                    continue
                # Hopeless even after patient retries: record the gap, then
                # probe whether deeper offsets still work before abandoning
                # the rest of the catalog.
                walk_gaps.append(offset)
                consecutive_dead_pages += 1
                patient_retries = 0
                if consecutive_dead_pages >= LUBAN_MAX_CONSECUTIVE_DEAD_PAGES:
                    walk_interrupted_at = offset
                    walk_interrupted_reason = "consecutive_dead_pages"
                    logger.error(
                        "tencent luban walk abandoned offset=%s dead_pages=%d gaps=%s",
                        offset, consecutive_dead_pages, walk_gaps,
                    )
                    break
                logger.warning("tencent luban page dead offset=%s; probing deeper", offset)
                offset += LUBAN_PAGE_SIZE
                continue
            patient_retries = 0
            consecutive_dead_pages = 0
            page_count += 1
            try:
                data = response.json()
            except ValueError:
                # Same silent-truncation hazard as a failed fetch: a 200 with a
                # garbage body must not masquerade as the end of the catalog.
                logger.warning("tencent luban api non-json at offset=%s; stopping walk", offset)
                walk_interrupted_at = offset
                walk_interrupted_reason = "non_json_response"
                break
            if not isinstance(data, dict) or not isinstance(data.get("list"), list):
                # A 200 error envelope (or a changed API schema) used to look
                # like an empty final page when total was absent/zero. If prior
                # pages had yielded rows, that could close the catalog baseline
                # over a partial walk. Only an explicit list array is a valid
                # page, including an explicitly empty tail page.
                logger.warning("tencent luban api malformed payload at offset=%s; stopping walk", offset)
                walk_interrupted_at = offset
                walk_interrupted_reason = "malformed_response"
                break
            lst = data["list"]
            if any(not isinstance(it, dict) for it in lst):
                logger.warning("tencent luban api malformed list row at offset=%s; stopping walk", offset)
                walk_interrupted_at = offset
                walk_interrupted_reason = "malformed_response"
                break
            raw_total = data.get("total")
            if raw_total is not None:
                try:
                    page_total = int(raw_total)
                except (TypeError, ValueError):
                    logger.warning("tencent luban api invalid total at offset=%s; stopping walk", offset)
                    walk_interrupted_at = offset
                    walk_interrupted_reason = "malformed_response"
                    break
                if page_total < 0:
                    logger.warning("tencent luban api negative total at offset=%s; stopping walk", offset)
                    walk_interrupted_at = offset
                    walk_interrupted_reason = "malformed_response"
                    break
                if total is None:
                    total = page_total
                    logger.info("tencent luban total=%s", total)
            evidence = (response.content, response.status_code, response.headers.get("content-type"), dict(response.headers))
            known_before_page = len(candidates)
            for it in lst:
                sid = str(it.get("s") or "")
                if not sid:
                    continue
                detail_url = str(it.get("detailUrl") or "")
                if detail_url and not detail_url.startswith("http"):
                    detail_url = "https://pc.qq.com" + detail_url
                logo = str(it.get("lg") or "")
                if logo.startswith("//"):
                    logo = "https:" + logo
                item = CollectedItem(
                    source=self.source,
                    store_item_id=sid,
                    name=clean_text(str(it.get("sn") or "")) or "",
                    version_claimed=clean_text(str(it.get("ver") or "")) or None,
                    description=clean_text(str(it.get("fe") or "")) or None,
                    icon_url=logo or None,
                    detail_url=detail_url or None,
                    category=str(it.get("c") or ""),
                    raw_metadata={
                        "luban": True,
                        "size_text": it.get("fs"),
                        "tencent_list_version": clean_text(str(it.get("ver") or "")) or None,
                    },
                    evidence_url=str(response.url),
                )
                candidates[sid] = item
                list_evidence[sid] = evidence
                if sid not in self.known_ids and sid not in early_ids:
                    enrich_ids.add(sid)
                    item = await enrich(item)
                    candidates[sid] = item
                    early_ids.add(sid)
                    if item.name:
                        yield item
            # The request cursor still advances by len(list) (the API demands
            # it), but progress is judged by unique ids: a page of nothing but
            # already-seen sids means the server clamped the offset back to the
            # tail instead of skipping ahead.
            fresh = len(candidates) - known_before_page
            if lst and fresh == 0:
                stall_pages += 1
                if stall_pages >= LUBAN_STALL_PAGE_LIMIT:
                    # offset has NOT been advanced yet, so it points at the
                    # start of the stalled page.
                    walk_interrupted_at = offset
                    walk_interrupted_reason = "deep_pagination_clamped"
                    logger.error(
                        "tencent luban walk clamped offset=%s unique=%d total=%s: server repeats the same page",
                        offset, len(candidates), total,
                    )
                    break
            else:
                stall_pages = 0
            offset += len(lst)
            if total is not None and total > 0 and offset >= total:
                walk_completed = True
                break
            if not lst:
                # An empty page BEFORE the total the API itself reported is the
                # same silent-truncation hazard as a dead page or a garbage
                # body: treating it as "end of catalog" closed the notification
                # baseline over a partial walk. Only an empty page with no
                # known total can be the genuine end.
                if total:
                    walk_interrupted_at = offset
                    walk_interrupted_reason = "empty_page_before_total"
                    logger.error(
                        "tencent luban empty page at offset=%s while total=%s; walk truncated",
                        offset, total,
                    )
                else:
                    walk_completed = True
                break
            await asyncio.sleep(0.3)
        if not walk_completed and walk_interrupted_at is None:
            # Page budget ran out before the API reported the catalog end.
            walk_interrupted_at = offset
            walk_interrupted_reason = "page_cap_reached"
        if (
            walk_completed
            and total
            and len(candidates) < total - max(10, int(total * LUBAN_WALK_TOTAL_SLACK_RATIO))
        ):
            # The offset reached the reported total, but unique ids fell short
            # of it beyond the filtering slack: the walk skimmed a clamped or
            # sliding window instead of covering the catalog, so "completed"
            # would have closed the notification baseline over missing items.
            walk_completed = False
            walk_interrupted_reason = "items_seen_below_total"
        self.walk_report = {
            "completed": walk_completed,
            "total": total,
            "pages": page_count,
            "items_seen": len(candidates),
            "interrupted_at_offset": walk_interrupted_at,
            "interrupted_reason": walk_interrupted_reason,
            "gaps": walk_gaps,
            "stall_seconds": round(stall_seconds, 1),
        }

        # Enrichment budget: items already in the catalog carry a name from the
        # list page (upsert works without detail); genuinely new ids MUST get a
        # detail page in this very run so a new release is announced the same
        # cycle (no wait for a later fast-lane). The budget only trims the
        # known-id poll rotation, never freshness-critical new ids.
        detail_budget = max(200, self.settings.tencent_sitemap_detail_budget)
        unknown_ids = sorted(sid for sid in candidates if sid not in self.known_ids)
        unknown_detail = set(unknown_ids)
        self.known_detail_budget = max(0, detail_budget - len(unknown_detail))
        poll_cap = max(0, self.known_detail_budget - self.known_detail_requests)
        # Known-id detail poll: the list API reports coarse versions only, so a
        # rotating slice of known listings is re-checked against its detail page
        # every run (candidates chosen by the runner via detail_verified_at).
        poll_detail = {sid for sid in candidates if sid in self.poll_ids}
        if len(poll_detail) > poll_cap:
            # Keep the runner's priority order (hot list first, then
            # frequently-updating, then longest-unverified). Trimming by sid
            # instead threw the ranking away and polled whichever ids happened
            # to sort first.
            poll_detail = set(sorted(poll_detail, key=lambda sid: self.poll_rank.get(sid, 1 << 30))[:poll_cap])
        enrich_ids = unknown_detail | poll_detail
        logger.info(
            "tencent enrich plan: total=%d known=%d new=%d detail_budget=%d poll=%d",
            len(candidates), len(candidates) - len(unknown_ids), len(unknown_ids), detail_budget, len(poll_detail),
        )

        # Stream enrichment completions instead of waiting for the whole batch:
        # the runner upserts each item immediately, so feed events land
        # continuously during this phase.
        enriched_stream = self.enrich_in_priority_order(enrich,
            lambda: (item for item in candidates.values() if item.store_item_id not in early_ids),
            limit=max(32, self.effective_concurrency(self.settings.tencent_detail_concurrency) * 2))
        # Auto hot-list: the luban default ordering (sort=0) is Tencent's own
        # recommendation order (WeChat, Tencent Video, QQ Music, ...). Persist
        # the top slice so the detail-poll priority can favor it without any
        # manual curation; refreshed every run.
        try:
            top_n = self.settings.tencent_hot_auto_top
            hot_sids = list(candidates.keys())[: max(0, top_n)]
            (Path(__file__).resolve().parent.parent.parent / "data" / "hot_luban_top.txt").write_text(
                "\n".join(hot_sids), encoding="utf-8"
            )
        except Exception:
            logger.warning("tencent hot-list persistence failed", exc_info=True)
        # Sitemap-only candidates carry no list-page evidence; drop any whose
        # detail page did not yield a usable name.
        async with aclosing(enriched_stream):
            async for item in enriched_stream:
                if item.name:
                    yield item

    @staticmethod
    def _extract_name(anchor: Tag, container: Tag) -> str | None:
        candidates = [
            anchor.get("title"),
            anchor.get_text(" ", strip=True),
        ]
        image = container.find("img")
        if isinstance(image, Tag):
            candidates.extend([image.get("alt"), image.get("title")])
        for selector in ("h1", "h2", "h3", "h4", '[class*="name"]', '[class*="title"]'):
            node = container.select_one(selector)
            if node:
                candidates.append(node.get_text(" ", strip=True))
        for value in candidates:
            cleaned = clean_text(str(value)) if value else None
            if not cleaned or cleaned in {"立即下载", "普通下载", "详情"} or len(cleaned) > 200:
                continue
            # Detail titles occasionally wrap the product name in a display
            # bracket (【抖音); the list API spelling is the clean one.
            stripped = strip_display_brackets(cleaned)
            if stripped:
                return stripped
        return None

    @staticmethod
    def _match_labeled_value(
        text: str,
        labels: list[str],
        value_pattern: str,
        *,
        reject=None,
    ) -> str | None:
        candidates: list[str] = []
        for label in labels:
            patterns = [
                rf"(?:{label})\s*[:：]?\s*(?P<value>{value_pattern})",
                # Value-before-label form ("18.1.2.3 版本", "win10/win11 操作系统").
                # The value must sit right next to the label: an unanchored
                # `\s*` gap let a greedy value greedily swallow whole header
                # lines of unrelated page copy.
                rf"(?P<value>{value_pattern})\s{{0,2}}(?:{label})",
            ]
            for pattern in patterns:
                for match in re.finditer(pattern, text, re.I):
                    value = clean_text(match.group("value"))
                    if value and (reject is None or not reject(value)):
                        candidates.append(value)
        if any("版本" in label for label in labels):
            non_dates = [value for value in candidates if not re.fullmatch(r"20\d{2}[-/.]\d{1,2}[-/.]\d{1,2}", value)]
            if non_dates:
                return non_dates[0]
        return candidates[0] if candidates else None

    @staticmethod
    def _parse_date(value: str | None) -> datetime | None:
        if not value:
            return None
        try:
            normalized = value.replace("年", "-").replace("月", "-").replace("日", "")
            parsed = date_parser.parse(normalized, fuzzy=True)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed
        except (ValueError, OverflowError):
            return None
