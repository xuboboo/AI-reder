"""Microsoft Store discovery collector (apps.microsoft.com).

The discovery universe is the operator-curated Excel list (default
data/microsoft_store_list.xlsx, template columns 软件名 / 唯一ID / 版本号 /
图标URL / 详情URL / 类目 / 发布者). Each crawl re-reads the workbook, so rows
the operator adds appear as genuinely new software and rows removed stop
being refreshed. The workbook is the LIST evidence; it carries no fresh
version data, so version and metadata refresh go through Microsoft's public
displaycatalog API (anonymous, batched):

    GET {base}/v7.0/products?bigIds=<id,id,...>&market=CN&languages=zh-cn,en-us

One request resolves up to "microsoft_batch_size" product ids (~46KB per
product with fieldsTemplate=details), so the enrichment budget translates to
few, polite requests instead of one request per listing. The store display
version is extracted from the SKU package manifests (the plain-text display
field "VersionString" is empty for most products; the max PackageFullName
version matches what the store page shows).

Compliance note: only public metadata (title, publisher, version, icon,
description, update dates) is captured. The batch response is NOT persisted
as evidence (a single batch is multiple MB and would bloat the snapshot
store); "detail_verified" still gates first-seen announcements because the
product id was confirmed to exist in the live catalog.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlparse

from app.collectors.base import BaseCollector, CollectedItem, CollectorError, SourceHTTPError
from app.services.normalization import clean_text, has_cjk

logger = logging.getLogger(__name__)

# Microsoft Store product ids: 12-char ids (9MSMLRH6LZF3) plus longer
# 14-char variants (xp87vtpjgv2367) seen on newer listings.
PRODUCT_ID_RE = re.compile(r"[0-9a-z]{6,20}")

# Versions live inside package full names:
# WhitewaterFoundry.Raft-WSL_23.4.0.0_neutral_~_r1wwvvmhjq692
PACKAGE_VERSION_RE = re.compile(r"_(\d+(?:\.\d+){1,5})_")

BAD_VERSIONS = frozenset({"unknown", "未知", "n/a", "-", "--"})

# Window of the detail page's embedded state blob scanned for product fields.
# The blob starts at "productId":"<id>" and carries title/description/
# categories/publisherName/images/version.
_DETAIL_STATE_WINDOW = 12000

# Cap on how many occurrences of THIS product's productId are evaluated as
# blob anchors per detail page. Real pages repeat the id a handful of times
# (main blob plus recommendation widgets); the cap keeps a pathological or
# hostile page from turning the fallback parse into unbounded work.
_DETAIL_MAX_ANCHORS = 5

DETAIL_URL_TEMPLATE = "https://apps.microsoft.com/detail/{pid}?hl=zh-CN&gl=CN"
# 审计 M-2（2026-10-10）：商店"新发布"榜单页——自动发现通道的数据源
NEW_RELEASES_URL = "https://apps.microsoft.com/store/category/new?hl=zh-CN&gl=CN"
# 榜单页的详情链接形态（12~14 位小写字母数字产品 id）
_NEW_RELEASE_PID_RE = re.compile(r"/detail/([0-9a-z]{12,14})[?\"\\)]")
# A burst of consecutive 403s means the store detail host is blocking the
# fallback channel, not that each individual product is independently bad.
# Stop that run's remaining HTML fallbacks after a small confirmation window;
# per-id backoff still allows polite retries in later rounds.
DETAIL_403_CIRCUIT_THRESHOLD = 5


def _unescape_json_string(raw: str) -> str:
    try:
        return json.loads(f'"{raw}"')
    except ValueError:
        return raw

# Display version sanity: never prose, never CJK, never absurdly long.
_VERSION_OK_RE = re.compile(r"[0-9][\w.+-]{0,79}")

# Template column aliases -> canonical field. The template ships a fixed
# order (软件名, 唯一ID, 版本号, 图标URL, 详情URL, 类目, 发布者) but a header
# driven mapping keeps older/renamed workbooks readable.
_COLUMN_ALIASES: dict[str, tuple[str, ...]] = {
    "name": ("软件名", "软件名称", "名称", "name"),
    "id": ("唯一ID", "唯一id", "ID", "id"),
    "version": ("版本号", "版本", "version"),
    "icon": ("图标URL", "图标", "icon"),
    "detail": ("详情", "详情/商店URL", "详情URL", "商店URL", "detail"),
    "category": ("类目", "分类", "category"),
    "publisher": ("发布者", "发行者", "开发商", "publisher"),
}


def _coerce_version(value: str | None) -> str | None:
    text = clean_text(value or "")
    if not text or text.casefold() in BAD_VERSIONS or has_cjk(text):
        return None
    if not _VERSION_OK_RE.fullmatch(text):
        return None
    return text


def _version_sort_key(version: str) -> tuple[int, ...]:
    parts: tuple[int, ...] = ()
    for part in version.split("."):
        if part.isdigit():
            parts += (int(part),)
        else:
            return (0,)
    return parts


def _store_version(sku_props: dict[str, Any]) -> str | None:
    """The store display version for a SKU.

    Preference order:
    1. Sku.Properties.VersionString (the display field; empty for most
       products, so this alone is not enough).
    2. The highest package version among the SKU's PackageFullNames, EXCLUDING
       legacy date-shaped versions (first segment >= 1000, e.g.
       2017.309.2143.0) whenever modern versions exist. Package lists mix the
       current build with historical manifests (WorldoClock ships 3.8.26.0
       next to 2017.309.2143.0) and their order is not consistent across
       products, so a plain numeric max reports the stale date-package.
    """
    display = _coerce_version(str(sku_props.get("VersionString") or ""))
    if display:
        return display
    candidates: set[str] = set()

    def visit(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "PackageFullName" and isinstance(value, str):
                    match = PACKAGE_VERSION_RE.search(value)
                    if match:
                        candidates.add(match.group(1))
                else:
                    visit(value)
        elif isinstance(node, list):
            for value in node:
                visit(value)

    visit(sku_props.get("Packages") or [])
    if not candidates:
        return None

    def is_legacy(version: str) -> bool:
        first = version.split(".", 1)[0]
        return first.isdigit() and int(first) >= 1000

    modern = [version for version in candidates if not is_legacy(version)]
    pool = modern or list(candidates)
    return max(pool, key=_version_sort_key)


def _parse_date(value: str | None) -> datetime | None:
    text = clean_text(value or "")
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00", 1).replace(" ", "T", 1))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _pick_logo(localized: dict[str, Any]) -> str | None:
    """Best icon URL from LocalizedProperties.Images (Logo before BoxArt)."""
    best: str | None = None
    best_rank = (99, 0)
    for image in localized.get("Images") or []:
        if not isinstance(image, dict):
            continue
        image_type = str(image.get("ImageType") or "").casefold()
        url = str(image.get("SourceUrl") or "").strip()
        if not url.startswith("http"):
            continue
        try:
            height = int(image.get("Height") or 0)
        except (TypeError, ValueError):
            height = 0
        # Rank: prefer Logo (0) over BoxArt (1), then the largest variant.
        rank = (1 if image_type != "logo" else 0, -height)
        if rank < best_rank:
            best_rank = rank
            best = url
    return best


def _coerce_text(value: Any) -> str | None:
    text = clean_text(str(value)) if value is not None else ""
    return text or None


def _is_store_detail_url(url: str, sid: str) -> bool:
    """True only for an apps.microsoft.com detail page of THIS product.

    The workbook is operator-supplied, but its detail column is fetched by
    the collector's fallback path — a mistyped or foreign URL must never
    redirect the crawler at another host (internal addresses included), so
    anything that is not this exact store page is replaced by the canonical
    https://apps.microsoft.com/detail/{pid} URL.
    """
    if not url:
        return False
    parsed = urlparse(url)
    return (
        parsed.scheme == "https"
        and parsed.port in (None, 443)
        and parsed.hostname == "apps.microsoft.com"
        and parsed.path.strip("/").casefold() == f"detail/{sid}"
    )


class MicrosoftStoreCollector(BaseCollector):
    source = "microsoft"

    @property
    def request_delay_seconds(self) -> float:
        return self.settings.microsoft_request_delay_seconds

    def _api_root(self) -> str:
        return (self.settings.microsoft_displaycatalog_base or "https://displaycatalog.mp.microsoft.com").rstrip("/")

    def products_url(self, ids: list[str]) -> str:
        """Batched displaycatalog lookup for the given (lowercase) ids."""
        clean_ids = [sid.strip().lower() for sid in ids if sid and sid.strip()]
        if not clean_ids:
            raise CollectorError("microsoft products_url needs at least one product id")
        query = urlencode(
            {
                "bigIds": ",".join(clean_ids),
                "market": self.settings.microsoft_market or "CN",
                "languages": self.settings.microsoft_languages or "zh-cn,en-us",
                "fieldsTemplate": "details",
            }
        )
        return f"{self._api_root()}/v7.0/products?{query}"

    # ------------------------------------------------------------------
    # Workbook (list evidence) parsing
    # ------------------------------------------------------------------
    @staticmethod
    def _locate_columns(rows: list[tuple]) -> tuple[int, dict[str, int]] | None:
        """Find the header row and map canonical field -> column index.

        Returns (header_row_index, columns); the column map may be partial
        (only 软件名/唯一ID are required).
        """
        for index, row in enumerate(rows):
            cells = [str(cell).strip().casefold() if cell is not None else "" for cell in row]
            if any("唯一id" in cell for cell in cells):
                # The template decorates headers with * (软件名*), so aliases
                # match as substrings, never as exact cells.
                columns: dict[str, int] = {}
                for field, aliases in _COLUMN_ALIASES.items():
                    for alias in aliases:
                        key = alias.casefold()
                        for cell_index, cell_text in enumerate(cells):
                            if cell_text and key in cell_text:
                                columns[field] = cell_index
                                break
                        if field in columns:
                            break
                return index, columns
        return None

    def _item_from_row(self, cells: list[Any], columns: dict[str, int]) -> CollectedItem | None:
        def cell(field: str) -> str:
            index = columns.get(field)
            if index is None or index >= len(cells):
                return ""
            return clean_text(str(cells[index])) if cells[index] is not None else ""

        sid = cell("id").strip().lower()
        name = cell("name")
        if not sid or not PRODUCT_ID_RE.fullmatch(sid):
            return None
        if not name:
            return None
        raw_detail = cell("detail")
        detail_url = (
            raw_detail
            if _is_store_detail_url(raw_detail, sid)
            else DETAIL_URL_TEMPLATE.format(pid=sid)
        )
        icon_url = cell("icon") if cell("icon").startswith("http") else None
        return CollectedItem(
            source=self.source,
            store_item_id=sid,
            name=name,
            publisher_claimed=cell("publisher") or None,
            version_claimed=_coerce_version(cell("version")),
            category=cell("category") or None,
            icon_url=icon_url,
            detail_url=detail_url,
            raw_metadata={"list_source": "excel"},
            evidence_url=detail_url,
        )

    def _load_rows_sync(self) -> list[CollectedItem]:
        from openpyxl import load_workbook

        path = Path(self.settings.microsoft_list_file)
        if not path.exists():
            raise CollectorError(
                f"microsoft discovery list missing: {path} "
                f"(set MICROSOFT_LIST_FILE in .env or restore the workbook)"
            )
        try:
            workbook = load_workbook(path, read_only=True, data_only=True)
        except Exception as exc:  # openpyxl raises a zoo of subclasses
            raise CollectorError(f"microsoft list workbook unreadable: {path} ({exc})") from exc
        try:
            sheet = workbook[workbook.sheetnames[0]]
            raw_rows = [row for row in sheet.iter_rows(values_only=True)]
        finally:
            workbook.close()
        located = self._locate_columns(raw_rows)
        if located is None:
            # Template-less fallback: fixed column order (name, id, version,
            # icon, detail, category, publisher).
            located = (-1, {field: index for index, field in enumerate(
                ("name", "id", "version", "icon", "detail", "category", "publisher")
            )})
        _, columns = located
        items: list[CollectedItem] = []
        seen_ids: set[str] = set()
        for row in raw_rows:
            if not row or all(cell is None or str(cell).strip() == "" for cell in row):
                continue
            item = self._item_from_row(list(row), columns)
            if item is None or item.store_item_id in seen_ids:
                continue
            seen_ids.add(item.store_item_id)
            items.append(item)
        if not items:
            raise CollectorError(f"microsoft list workbook has no parsable rows: {path}")
        return items

    # ------------------------------------------------------------------
    # displaycatalog payload parsing
    # ------------------------------------------------------------------
    def parse_product(self, product: dict[str, Any], base: CollectedItem) -> CollectedItem:
        """Merge one displaycatalog product into a CollectedItem (probe-safe)."""
        localized_list = [lp for lp in (product.get("LocalizedProperties") or []) if isinstance(lp, dict)]
        localized = next((lp for lp in localized_list if str(lp.get("Language") or "").startswith("zh")), None)
        localized = localized or (localized_list[0] if localized_list else {})

        title = _coerce_text(localized.get("ProductTitle"))
        if title:
            base.name = title
        publisher = _coerce_text(localized.get("PublisherName")) or _coerce_text(localized.get("DeveloperName"))
        if publisher:
            base.publisher_claimed = publisher
        logo = _pick_logo(localized)
        if logo:
            base.icon_url = logo
        description = _coerce_text(localized.get("ShortDescription"))
        if description:
            base.description = description[:1200]

        sku_list = [
            entry.get("Sku", {})
            for entry in (product.get("DisplaySkuAvailabilities") or [])
            if isinstance(entry, dict)
        ]
        sku = next((s for s in sku_list if isinstance(s, dict) and s), {})
        sku_props = sku.get("Properties") or {}
        version = _store_version(sku_props)
        if version:
            base.version_claimed = version
        last_update = _parse_date(str(sku_props.get("LastUpdateDate") or ""))
        base.raw_metadata["msstore_last_update"] = last_update.date().isoformat() if last_update else None
        modified = _parse_date(str(product.get("LastModifiedDate") or ""))
        base.raw_metadata["msstore_catalog_modified"] = modified.date().isoformat() if modified else None
        base.raw_metadata["detail_verified"] = True
        return base

    def parse_products_payload(
        self,
        text: str,
        page_url: str,
        bases: dict[str, CollectedItem] | None = None,
    ) -> dict[str, CollectedItem]:
        """Parse a displaycatalog products response, keyed by lowercase id.

        "bases" supplies the workbook-derived items the response enriches;
        products absent from "bases" are still parsed (probe path).
        """
        try:
            payload = json.loads(text)
        except ValueError as exc:
            raise CollectorError(f"microsoft displaycatalog non-json: {page_url}") from exc
        if not isinstance(payload, dict):
            # A body of null/[]/123/"str" parses as JSON but has no .get —
            # without this guard the AttributeError escapes the batch's
            # CollectorError handling and kills the whole crawl run.
            raise CollectorError(f"microsoft displaycatalog non-object payload: {page_url}")
        products = payload.get("Products")
        if not isinstance(products, list):
            raise CollectorError(f"microsoft displaycatalog payload missing Products: {page_url}")
        merged: dict[str, CollectedItem] = {}
        for product in products:
            if not isinstance(product, dict):
                continue
            pid = str(product.get("ProductId") or "").strip().lower()
            if not pid:
                continue
            workbook_item = (bases or {}).get(pid)
            base = workbook_item or CollectedItem(
                source=self.source,
                store_item_id=pid,
                name="",
                detail_url=f"https://apps.microsoft.com/detail/{pid}?hl=zh-CN&gl=CN",
                evidence_url=page_url,
            )
            item = self.parse_product(product, base)
            item.raw_metadata["list_source"] = (
                (workbook_item.raw_metadata or {}).get("list_source", "excel") if workbook_item else "api"
            )
            item.evidence_url = page_url
            merged[pid] = item
        return merged

    def parse_list_page(self, text: str, page_url: str) -> tuple[list[CollectedItem], list[str]]:
        """Probe-friendly entry: parse a displaycatalog products response."""
        merged = self.parse_products_payload(text, page_url)
        items = [item for item in merged.values() if item.name]
        return items, []

    def parse_detail_page(self, html: str, detail_url: str, base: CollectedItem) -> CollectedItem:
        """Fallback: parse the public store detail page for one product.

        displaycatalog does not return every catalog id (14-char XP ids are a
        separate id namespace it does not resolve), but the page's embedded
        state blob carries the same fields (title, description, categories,
        publisherName, images, display version). Fields are read from the
        window following "productId":"<pid>" so unrelated page state (also
        featured apps, tracking blobs) cannot leak in.

        The page may embed productId several times — our own blob, but also
        recommendation cards for OTHER products. Each occurrence of THIS pid
        anchors one candidate window whose right edge stops at the next
        foreign productId, fields are extracted per window (never spliced
        across windows), and windows that disagree on the title reject the
        whole page instead of pinning a foreign product's fields onto this
        row. Any rejection raises, so the row stays unverified and retries.
        """
        pid = base.store_item_id

        def grab(pattern: str, limit: int = 0) -> str | None:
            found = re.search(pattern, window)
            if not found:
                return None
            value = _unescape_json_string(found.group(1))
            return (value[:limit] if limit else value) or None

        # Step 1: anchors. Only occurrences of THIS pid may anchor a field
        # window; foreign productIds merely act as window boundaries below.
        marks = list(re.finditer(r'"productId":"([^"]{1,64})"', html, re.I))
        anchors = [m for m in marks if m.group(1).casefold() == pid.casefold()][:_DETAIL_MAX_ANCHORS]
        if not anchors:
            raise CollectorError(f"microsoft detail page has no product state: {detail_url}")
        foreign_starts = sorted(m.start() for m in marks if m.group(1).casefold() != pid.casefold())

        # Step 2: one candidate per anchor; every field comes from the same
        # window, never spliced across windows.
        candidates: list[tuple[int, dict[str, str | None]]] = []
        for anchor in anchors:
            right = anchor.start() + _DETAIL_STATE_WINDOW
            # The window's right edge stops at the next FOREIGN productId:
            # a recommendation card embeds its own productId exactly where
            # its fields begin, so without this cut the 12KB window would
            # swallow the card's title/publisherName/version and pin them
            # onto this row. The card's id sits behind our blob's fields,
            # so cutting there trims exactly the foreign fields, never ours.
            next_foreign = next((start for start in foreign_starts if start > anchor.start()), None)
            if next_foreign is not None:
                right = min(right, next_foreign)
            window = html[anchor.start() : right]
            # Escape-aware captures: (?:[^"\\]|\\.)* keeps an escaped quote
            # inside the value instead of stopping the match at the quote and
            # feeding a dangling backslash into _unescape_json_string.
            title = grab(r'"title":"((?:[^"\\]|\\.){1,300}?)"')
            publisher = grab(r'"publisherName":"((?:[^"\\]|\\.){1,300}?)"')
            description = grab(r'"description":"((?:[^"\\]|\\.){1,4000}?)"', 1200)
            icon = grab(r'"imageType":"[Ll]ogo"\s*,\s*"url":"((?:[^"\\]|\\.){1,500}?)"')
            if not icon:
                icon = grab(r'"imageType":"[Bb]ox[Aa]?[Rr]t"\s*,\s*"url":"((?:[^"\\]|\\.){1,500}?)"')
            version = _coerce_version(grab(r'"version":"([0-9][\w.+-]{0,39})"'))
            fields = {"title": title, "publisher": publisher, "description": description, "icon": icon, "version": version}
            field_count = sum(1 for value in fields.values() if value)
            # An anchor window with zero readable fields is not evidence the
            # page really describes this product (recommendation cards can
            # carry the productId too); it simply yields no candidate.
            if field_count:
                candidates.append((field_count, fields))

        # Step 3: acceptance. No candidate at all means no window actually
        # described this product — treat as a failure so the row stays
        # unverified and retries instead of announcing workbook data as
        # verified. Conflicting titles across windows mean the page carries
        # more than one product's state (e.g. two id mentions, one stale);
        # fail closed rather than guess which window is the real blob.
        if not candidates:
            raise CollectorError(f"microsoft detail page state blob unreadable: {detail_url}")
        titles = {fields["title"].casefold() for _, fields in candidates if fields["title"]}
        if len(titles) > 1:
            raise CollectorError(f"microsoft detail page ambiguous product state: {detail_url}")
        # Richest window wins (ties: the earliest anchor); fields are taken
        # from that single window only.
        fields = max(candidates, key=lambda entry: entry[0])[1]
        title = fields["title"]
        publisher = fields["publisher"]
        description = fields["description"]
        icon = fields["icon"]
        version = fields["version"]
        if title:
            base.name = title
        if publisher:
            base.publisher_claimed = publisher
        if description:
            base.description = description
        if icon:
            base.icon_url = icon
        if version:
            base.version_claimed = version
        base.raw_metadata["detail_verified"] = True
        return base
    async def _fetch_new_release_pids(self) -> set[str]:
        """审计 M-2（2026-10-10）：抓取商店"新发布"榜单页并提取产品 id。

        榜单页是 React 应用，产品列表在服务端渲染的首屏 HTML 中（实测
        /store/category/new 返回 200 且含 22 个 /detail/ 链接）。抓取失败
        返回空集合——调用方降级为仅工作簿主通道，不影响主发现流程。"""
        async with httpx.AsyncClient(
            timeout=20,
            follow_redirects=True,
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
        ) as client:
            response = await client.get(NEW_RELEASES_URL)
            response.raise_for_status()
            body = response.text or ""
        return set(_NEW_RELEASE_PID_RE.findall(body))


    # ------------------------------------------------------------------
    # Collection
    # ------------------------------------------------------------------
    async def collect_iter(self):
        # openpyxl is blocking I/O+CPU; keep the loop free for leases/probes.
        rows = await asyncio.to_thread(self._load_rows_sync)
        collected: dict[str, CollectedItem] = {}
        for item in rows:
            collected.setdefault(item.store_item_id, item)

        # 审计 M-2（2026-10-10）：新发布发现通道——商店"新发布"榜单上的产品
        # 自动进入发现管线，不再依赖运营手工维护工作簿。榜单 pid 不在
        # collected（工作簿）也不在 known_ids（运营明确移除的行不复活）
        # 时，作为无版本候选加入本轮（displaycatalog 批量富化补全元数据；
        # 14 位 XP id 由详情回退兜底）。抓取失败不影响工作簿主通道。
        if self.settings.microsoft_new_releases_enabled:
            try:
                new_pids = await self._fetch_new_release_pids()
            except Exception as exc:
                logger.warning("microsoft new-releases discovery failed: %s", exc)
                new_pids = set()
            fresh = sorted(
                pid for pid in new_pids
                if pid not in collected and pid not in self.known_ids
            )
            if fresh:
                logger.info(
                    "microsoft new-releases discovered %d new product ids: %s",
                    len(fresh), fresh[:10],
                )
                for pid in fresh:
                    collected.setdefault(
                        pid,
                        CollectedItem(
                            source=self.source, store_item_id=pid,
                            raw_metadata={"list_source": "new_releases"},
                        ),
                    )

        # Enrichment plan: genuinely new ids are ALWAYS enriched in the same
        # run (announcement freshness, same discipline as lenovo/qihoo360);
        # the poll rotation only ever trims known-id candidates to whatever
        # budget the new ids leave over.
        budget = max(50, self.settings.microsoft_detail_budget)
        unknown_ids = sorted(sid for sid in collected if sid not in self.known_ids)
        poll_cap = max(0, budget - len(unknown_ids))
        poll_detail = {sid for sid in collected if sid in self.poll_ids}
        if len(poll_detail) > poll_cap:
            poll_detail = set(sorted(poll_detail, key=lambda sid: self.poll_rank.get(sid, 1 << 30))[:poll_cap])
        enrich_ids = unknown_ids + sorted(poll_detail, key=lambda sid: self.poll_rank.get(sid, 1 << 30))
        logger.info(
            "microsoft enrich plan: total=%d known=%d new=%d detail_budget=%d poll=%d",
            len(collected), len(collected) - len(unknown_ids), len(unknown_ids), budget, len(poll_detail),
        )

        failed_batches: list[str] = []
        empty_batches: list[str] = []
        batch_size = max(1, min(200, self.settings.microsoft_batch_size))
        sem = asyncio.Semaphore(self.effective_concurrency(self.settings.microsoft_detail_concurrency))
        page_count = 0
        # Sids whose catalog data was refreshed from Microsoft this run. Used
        # to avoid regressing stored catalog values with stale workbook data
        # for known ids that were not enriched in this run.
        enriched_ok: set[str] = set()

        async def enrich_batch(batch: list[str]) -> None:
            nonlocal page_count
            async with sem:
                url = self.products_url(batch)
                try:
                    response = await self.fetch(url)
                    if len(response.content) > self.settings.resolver_max_response_bytes:
                        raise CollectorError("displaycatalog payload exceeds size limit")
                    merged = self.parse_products_payload(
                        response.text,
                        str(response.url),
                        {sid: collected[sid] for sid in batch},
                    )
                except (SourceHTTPError, CollectorError) as exc:
                    logger.warning("microsoft batch enrich failed (%d ids): %s", len(batch), exc)
                    failed_batches.append(f"batch@{batch[0]} ({exc})")
                    for sid in batch:
                        collected[sid].raw_metadata["detail_error"] = str(exc)
                    return
                page_count += 1
                resolved_any = False
                for sid, item in merged.items():
                    if sid in collected:
                        collected[sid] = item
                        enriched_ok.add(sid)
                        resolved_any = True
                if not resolved_any:
                    # A 200 response with zero of the batch's ids (wrong
                    # market/languages config, regional shift) is not a
                    # healthy batch — count it into the outage signature so
                    # the fallback does not fire a full detail crawl at the
                    # detail host on a displaycatalog misconfiguration.
                    empty_batches.append(f"batch@{batch[0]} (0 of {len(batch)} ids returned)")

        tasks = [
            asyncio.create_task(enrich_batch(enrich_ids[index : index + batch_size]))
            for index in range(0, len(enrich_ids), batch_size)
        ]
        if tasks:
            await asyncio.gather(*tasks)

        # Detail-page fallback: products displaycatalog does not return (XP
        # ids, geo-unlisted products) are resolved from their public store
        # detail page instead, so they still get a verified build and can be
        # announced as first-seen on a later pass.
        unresolved = [
            sid for sid in enrich_ids if not collected[sid].raw_metadata.get("detail_verified")
        ]
        fallback_failures: list[str] = []
        fallback_403_total = 0
        fallback_403_streak = 0
        fallback_circuit_skipped = 0
        fallback_circuit_open = asyncio.Event()
        fallback_state_lock = asyncio.Lock()

        async def enrich_detail_page(sid: str) -> None:
            nonlocal fallback_403_total, fallback_403_streak, fallback_circuit_skipped
            async with sem:
                item = collected[sid]
                if fallback_circuit_open.is_set():
                    # Stop sending requests after the host has confirmed a
                    # block; defer the rest with per-id backoff for a later run.
                    item.raw_metadata["detail_error"] = (
                        "detail fallback deferred after repeated HTTP 403 responses"
                    )
                    item.raw_metadata["msstore_blocked_403"] = True
                    fallback_circuit_skipped += 1
                    fallback_failures.append(f"{sid} (detail fallback circuit open after HTTP 403)")
                    return
                detail_url = item.detail_url or DETAIL_URL_TEMPLATE.format(pid=sid)
                try:
                    response = await self.fetch(detail_url)
                    # apps.microsoft.com bot protection starts answering 403
                    # after ~900 rapid sequential page fetches; the shared
                    # throttle alone is too fast for that host.
                    await asyncio.sleep(max(0.0, self.settings.microsoft_detail_page_delay_seconds))
                    if len(response.content) > self.settings.resolver_max_response_bytes:
                        raise CollectorError("detail page exceeds size limit")
                    collected[sid] = self.parse_detail_page(response.text, str(response.url), item)
                    # A prior batch failure may have stamped detail_error; the
                    # fallback just succeeded, so the error no longer applies.
                    collected[sid].raw_metadata.pop("detail_error", None)
                    enriched_ok.add(sid)
                    async with fallback_state_lock:
                        fallback_403_streak = 0
                except (SourceHTTPError, CollectorError) as exc:
                    logger.info("microsoft detail fallback failed %s: %s", sid, exc)
                    item.raw_metadata["detail_error"] = str(exc)
                    if isinstance(exc, SourceHTTPError) and exc.status_code == 404:
                        # A 404 on the canonical detail page is a strong
                        # delisting signal (unlike 403s, which are bot
                        # protection). Stamp it; the runner confirms the
                        # delisting when the stamp persists across runs.
                        item.raw_metadata["msstore_404"] = datetime.now(timezone.utc).isoformat()
                    elif isinstance(exc, SourceHTTPError) and exc.status_code == 403:
                        # Per-id backoff keeps directly blocked products out
                        # of the next poll rotation.
                        item.raw_metadata["msstore_blocked_403"] = True
                        async with fallback_state_lock:
                            fallback_403_total += 1
                            fallback_403_streak += 1
                            if (
                                fallback_403_streak >= DETAIL_403_CIRCUIT_THRESHOLD
                                and not fallback_circuit_open.is_set()
                            ):
                                fallback_circuit_open.set()
                                logger.warning(
                                    "microsoft detail fallback circuit opened after %d consecutive HTTP 403s; "
                                    "remaining ids will be deferred",
                                    fallback_403_streak,
                                )
                    else:
                        # A healthy HTTP response with an unparseable page, or
                        # another non-403 status, breaks the 403 streak.
                        async with fallback_state_lock:
                            fallback_403_streak = 0
                    fallback_failures.append(f"{sid} ({exc})")

        # Cap per-run detail fetches: with 2s pacing ~1500 pages is the safe
        # ceiling (the unpaced regime tripped bot protection around 900).
        # Deferred ids stay detail_verified_at=NULL, so the next run's poll
        # rotation picks them FIRST (nullsfirst ordering) until caught up.
        fallback_budget = max(0, self.settings.microsoft_detail_fallback_budget)
        deferred_fallback = 0
        if len(unresolved) > fallback_budget:
            deferred_fallback = len(unresolved) - fallback_budget
            unresolved = unresolved[:fallback_budget]
        # Outage signature: EVERY batch failed outright or resolved zero of
        # its ids (200-with-empty-Products counts too). Retrying every id
        # against the detail host would burn thousands of pages on a
        # displaycatalog outage or misconfiguration; skip the fallback this
        # run and let the next one retry.
        total_batches = (len(enrich_ids) + batch_size - 1) // batch_size
        all_batches_failed = bool(enrich_ids) and len(failed_batches) + len(empty_batches) >= total_batches
        if all_batches_failed:
            logger.warning(
                "microsoft displaycatalog outage signature (failed=%d empty=%d total=%d); skipping detail fallback",
                len(failed_batches), len(empty_batches), total_batches,
            )
            for entry in empty_batches:
                failed_batches.append(entry)
            fallback_failures.extend(f"{sid} (displaycatalog outage)" for sid in unresolved[:20])
            deferred_fallback += len(unresolved)
            unresolved = []
        if unresolved:
            logger.info("microsoft detail fallback: %d ids not in displaycatalog", len(unresolved))
            await asyncio.gather(*(asyncio.create_task(enrich_detail_page(sid)) for sid in unresolved))
        deferred_fallback += fallback_circuit_skipped

        # The list walk itself is the local workbook and cannot truncate —
        # completion must NOT depend on enrichment health, otherwise one
        # transient displaycatalog 429 would hold the run PARTIAL and (while
        # such failures recur) keep the source baseline open forever, which
        # suppresses all notifications. Enrichment health is reported in
        # enrich_failed; failed batches self-heal via the poll rotation.
        # Structured enrichment diagnosis for the runner's health escalation
        # (see collector_runner._enrichment_escalation). Precedence follows the
        # failure surface: full outage > partial batch failure > fallback-only
        # failure. completed stays unconditionally True — the degradation only
        # travels as a diagnosis, never as walk completeness.
        if all_batches_failed:
            enrich_failed_reason = "displaycatalog_outage"
        elif failed_batches:
            enrich_failed_reason = "batches_failed"
        elif fallback_failures:
            enrich_failed_reason = "detail_fallback_failed"
        else:
            enrich_failed_reason = None
        self.walk_report = {
            "completed": True,
            "pages": page_count,
            "items_seen": len(collected),
            "enriched": len(enriched_ok),
            "new": len(unknown_ids),
            "detail_fallback": len(unresolved) - fallback_circuit_skipped,
            "detail_fallback_planned": len(unresolved),
            "enrich_failed": bool(failed_batches) or bool(fallback_failures),
            "enrich_failed_reason": enrich_failed_reason,
            "batches_total": total_batches,
            "fallback_deferred": deferred_fallback,
            "fallback_403_count": fallback_403_total,
            "fallback_circuit_open": fallback_circuit_open.is_set(),
            "fallback_circuit_skipped": fallback_circuit_skipped,
            "failed_batches": failed_batches[:20],
            "failed_fallback": fallback_failures[:20],
            "interrupted_reason": "batch_failed" if failed_batches else None,
            # Runner-compatible keys: the PARTIAL crawl message renders these
            # when a batch walk was truncated mid-run.
            "gaps": failed_batches[:20],
            "total": len(collected),
            "interrupted_at_offset": page_count if failed_batches else None,
        }

        for sid, item in collected.items():
            if sid not in unknown_ids and sid not in enriched_ok:
                # Known id not refreshed from Microsoft this run (budget trim,
                # failed batch, failed fallback). The workbook copy may be
                # weeks old — yielding it verbatim would downgrade enriched
                # catalog values and later mint fake "update" events when the
                # row is refreshed again. Blank the tracked values (the
                # runner keeps the stored value when a payload value is None)
                # including name: a divergent workbook title would otherwise
                # flap against the store title on every other pass. detail_url
                # is kept so poll ordering and the fallback path still work.
                item.version_claimed = None
                item.icon_url = None
                item.publisher_claimed = None
                item.description = None
                item.category = None
                item.store_date = None
                item.name = None
            yield item

    async def collect(self) -> list[CollectedItem]:
        return [item async for item in self.collect_iter()]
