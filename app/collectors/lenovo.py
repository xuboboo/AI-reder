"""Lenovo App Store collector (lestore.lenovo.com).

The site is a React SPA; its data lives behind a private JSON API at
/api/webstorecontents/* on the same host. POST bodies are AES-128-CBC
encrypted (key == iv == the configured 16-byte key, Pkcs7 padding) and
wrapped as {"data": "<base64 ciphertext>"}; responses are plain JSON.

The list API omits the full build number (it only carries a coarse display
version inside each app's bizInfo blob), so detail enrichment runs for
genuinely new ids and the runner's poll rotation — the same pattern as the
qihoo360 collector. The catalog walk is full-coverage: every class returned
by class_list is paged to its own reported count, so no hot-list limit can
truncate the catalog.

Compliance note: only metadata (name, version, dates, descriptions, icons)
is captured. Download links are stored as references only, never fetched.
"""
from __future__ import annotations

from contextlib import aclosing

import asyncio
import base64
import json
import logging
from datetime import datetime, timezone
from typing import Any

import httpx
from bs4 import BeautifulSoup
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from app.collectors.base import BaseCollector, CollectedItem, CollectorError, SourceHTTPError
from app.services.normalization import clean_text, has_cjk

logger = logging.getLogger(__name__)

API_PAGE = "page/contents"
API_CLASS_LIST = "class/class_list"
API_CLASS_APPS = "class/class_apps_list"
API_DETAIL = "app/details"

# Consecutive empty pages before a category walk is considered exhausted.
EMPTY_STOP = 5
# Consecutive same-content pages (zero new ids) before a category's deep
# pagination is treated as server-side clamped: the store re-serves its tail
# instead of advancing, which advances `skip` forever without adding rows —
# so progress must be measured in unique ids, and repeated pages must cut the
# category short instead of silently losing its tail.
STALLED_PAGES_STOP = 2
# The web UI tags every row with tagId -1 meaning "all tags"; mirror that so
# the walk never excludes rows the store shows by default.
TAG_ID_ALL = "-1"
SOFT_CATEGORY_CODE = "soft"

# Version fields sometimes carry placeholder junk; keep the same guard
# semantics the other collectors use.
BAD_VERSIONS = frozenset({"unknown", "未知", "n/a", "-", "--"})


def pkcs7_pad(data: bytes) -> bytes:
    pad_len = 16 - (len(data) % 16)
    return data + bytes([pad_len]) * pad_len


def encrypt_payload(body: dict, key: bytes | str) -> str:
    """AES-128-CBC (key == iv == key bytes, Pkcs7) -> raw base64 ciphertext.

    Byte-for-byte compatible with the site's webpack bundle: the front-end
    calls CryptoJS.AES.encrypt(JSON.stringify(params), keyWordArray, {iv:
    keyWordArray, mode: CryptoJS.mode.CBC, padding: CryptoJS.pad.Pkcs7})
    and sends the resulting raw base64 string (no OpenSSL "Salted__"
    envelope) inside {"data": ...}.
    """
    key_bytes = key.encode() if isinstance(key, str) else key
    cipher = Cipher(algorithms.AES(key_bytes), modes.CBC(key_bytes))
    encryptor = cipher.encryptor()
    ct = encryptor.update(pkcs7_pad(json.dumps(body, separators=(",", ":")).encode())) + encryptor.finalize()
    return base64.b64encode(ct).decode()


def _extract_app_groups(payload: dict) -> tuple[list[dict], int | None]:
    """Pull (apps, count) out of every API response shape the store uses.

    - class_apps_list / search:      data = {"apps": [...], "count": N}
    - homepage page/contents:        data = [{"dataList": [{"apps": [...]}]}]
    """
    data = payload.get("data")
    apps: list[dict] = []
    count: int | None = None
    if isinstance(data, dict):
        apps = list(data.get("apps") or [])
        raw_count = data.get("count")
        count = int(raw_count) if raw_count is not None else None
    elif isinstance(data, list):
        for page in data:
            if not isinstance(page, dict):
                continue
            for section in page.get("dataList") or []:
                if isinstance(section, dict) and isinstance(section.get("apps"), list):
                    apps.extend(section["apps"])
                    if section.get("apps") and count is None:
                        # Homepage sections do not report a count; each section
                        # is complete on its own by definition.
                        count = -1
    return apps, (count if not (count == -1) else None)


def _coarse_version(biz_info: str | None) -> str | None:
    """The list API's coarse display version (bizInfo.version), if sane."""
    if not biz_info:
        return None
    try:
        blob = json.loads(biz_info)
    except ValueError:
        return None
    if not isinstance(blob, dict):
        return None
    version = clean_text(str(blob.get("version") or ""))
    if not version or version.casefold() in BAD_VERSIONS or has_cjk(version):
        return None
    return version


def _logo_url(value: str | None) -> str | None:
    """lsw-fast CDN logos are absolute https URLs pointing at real files; a
    truncated logoFile (e.g. ".../normal/app" as served by homepage rows)
    would 404 as an icon, so require a proper filename extension."""
    value = (value or "").strip()
    if not value or not value.startswith("http"):
        return None
    path = value.replace("https://", "", 1).split("/", 1)
    if len(path) < 2:
        return None
    filename = path[1].split("?", 1)[0].split("#", 1)[0]
    if "." not in filename.rsplit("/", 1)[-1]:
        return None
    return value


class LenovoCollector(BaseCollector):
    source = "lenovo"

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        key = (self.settings.lenovo_api_aes_key or "").encode()
        if len(key) != 16:
            raise CollectorError(
                f"lenovo_api_aes_key must be exactly 16 bytes (got {len(key)}); "
                f"expected a 16-character hex-like string"
            )
        self._aes_key = key

    @property
    def request_delay_seconds(self) -> float:
        return self.settings.lenovo_request_delay_seconds

    def _api_root(self) -> str:
        return (self.settings.lenovo_api_base or "").rstrip("/")

    def _api_url(self, path: str) -> str:
        return f"{self._api_root()}/api/webstorecontents/{path}"

    def _wrapped(self, body: dict) -> dict:
        return {"data": encrypt_payload(body, self._aes_key)}

    async def _api(self, path: str, body: dict) -> httpx.Response:
        return await self.fetch_post(self._api_url(path), self._wrapped(body))

    async def fetch_detail_for_recheck(self, listing: Any) -> tuple[httpx.Response, CollectedItem]:
        """Lenovo details come from the encrypted POST API, not a fetchable HTML
        page, so the hot/watch recheck lanes must hit the API instead of the
        human-readable SPA /detail/{sid} URL. Same contract as the base method."""
        probe = CollectedItem(
            source=self.source,
            store_item_id=listing.store_item_id,
            name=listing.name or "",
            version_claimed=None,
        )
        response = await self._api(API_DETAIL, {"softId": listing.store_item_id})
        parsed = self.parse_detail(self._payload(response), str(response.url), probe)
        return response, parsed

    @staticmethod
    def _payload(response: httpx.Response | dict) -> dict:
        """Normalize an httpx response (or a scripted dict in tests) to the
        parsed JSON payload, rejecting business-level error envelopes."""
        if isinstance(response, dict):
            payload = response
        else:
            try:
                payload = response.json()
            except ValueError as exc:
                raise CollectorError(f"lenovo api returned non-json body: {response.url}") from exc
        if not isinstance(payload, dict) or payload.get("status") not in (0, None):
            raise CollectorError(
                f"lenovo api error status={payload.get('status') if isinstance(payload, dict) else '?'} "
                f"message={str(payload.get('message'))[:120] if isinstance(payload, dict) else ''}"
            )
        return payload

    @staticmethod
    def _parse_date(value: str | None) -> datetime | None:
        if not value:
            return None
        text = value.strip().replace(" ", "T", 1)
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed

    def parse_detail(self, payload: dict, detail_url: str, base: CollectedItem) -> CollectedItem:
        if payload.get("status") not in (0, None):
            raise CollectorError(
                f"lenovo detail error status={payload.get('status')} message={str(payload.get('message'))[:120]}"
            )
        data = payload.get("data")
        if not isinstance(data, dict) or not data.get("softID"):
            raise CollectorError(f"lenovo detail payload missing data: {detail_url}")
        reported_sid = str(data.get("softID") or "").strip()
        if reported_sid.casefold() != str(base.store_item_id).strip().casefold():
            raise CollectorError(
                f"lenovo detail id mismatch: requested={base.store_item_id} returned={reported_sid}"
            )
        name = clean_text(str(data.get("softName") or "")) or base.name
        if not name:
            raise CollectorError(f"lenovo detail page has no name: {detail_url}")
        base.name = name
        version = clean_text(str(data.get("version") or ""))
        if version and version.casefold() not in BAD_VERSIONS and not has_cjk(version):
            base.version_claimed = version
        base.icon_url = _logo_url(str(data.get("logoFile") or "")) or base.icon_url
        base.store_date = self._parse_date(str(data.get("createTime") or ""))
        size_info = clean_text(str(data.get("installFileSize") or ""))
        if size_info:
            base.raw_metadata.update({"size_text": size_info})
        what_new = clean_text(str(data.get("whatNew") or ""))
        if what_new:
            base.raw_metadata.update({"what_new": what_new})
        intro_html = data.get("detailInfo")
        if intro_html:
            introduction = clean_text(BeautifulSoup(str(intro_html), "lxml").get_text(" ", strip=True))
            if introduction:
                base.description = introduction[:1200]
        downloads = clean_text(str(data.get("downloadCount") or ""))
        if downloads:
            base.raw_metadata.update({"download_count": downloads})
        return base

    def parse_list_page(self, text: str, page_url: str) -> tuple[list[CollectedItem], list[str]]:
        """Probe-friendly entry: parse a page/contents (or class apps) JSON.

        Returns (items, []) so the source-health probe can reuse it exactly
        like the tencent/qihoo360 probes reuse parse_list_page.
        """
        try:
            payload = json.loads(text)
        except ValueError as exc:
            raise CollectorError(f"lenovo list page non-json: {page_url}") from exc
        apps, _ = _extract_app_groups(payload)
        items = [self._item_from_app_row(app, page_url) for app in apps if app]
        return [item for item in items if item.name], []

    def _item_from_app_row(self, app: dict, page_url: str) -> CollectedItem:
        sid = str(app.get("softID") or "").strip()
        name = clean_text(str(app.get("softName") or ""))
        detail_url = f"{self._api_root()}/detail/{sid}" if sid else None
        return CollectedItem(
            source=self.source,
            store_item_id=sid,
            name=name,
            version_claimed=_coarse_version(str(app.get("bizInfo") or "")),
            icon_url=_logo_url(str(app.get("logoFile") or "")),
            download_reference=None,
            description=clean_text(str(app.get("introduction") or "")) or None,
            detail_url=detail_url,
            raw_metadata={
                "list_source": "api",
                "score": str(app.get("score") or ""),
                "download_count": str(app.get("downloadCount") or ""),
                "list_page": page_url,
            },
            evidence_url=page_url,
        )

    async def collect_iter(self):
        sem = asyncio.Semaphore(self.effective_concurrency(min(3, self.settings.lenovo_detail_concurrency)))
        collected: dict[str, CollectedItem] = {}
        failed_pages: list[str] = []
        interrupted_reason: str | None = None
        page_count = 0
        category_plan: list[tuple[str, str]] = []
        category_total_requested = 0
        categories_completed = 0
        empty_stop = EMPTY_STOP
        max_pages = self.settings.lenovo_max_catalog_pages
        page_size = max(20, min(100, self.settings.lenovo_page_size))
        max_categories = max(1, self.settings.lenovo_max_categories)

        async def _list_request(path: str, body: dict, label: str) -> dict | None:
            nonlocal page_count, interrupted_reason
            if page_count >= max_pages:
                interrupted_reason = interrupted_reason or "page_cap_reached"
                return None
            try:
                async with sem:
                    response = await self._api(path, body)
                page_count += 1
                return self._payload(response)
            except CollectorError as exc:
                logger.warning("lenovo list failed %s: %s", label, exc)
                failed_pages.append(f"{label} ({exc})")
                interrupted_reason = interrupted_reason or "list_api_failed"
                return None

        # 1) Category manifest: dynamic, so newly added store classes are
        # picked up without code changes.
        payload = await _list_request(API_CLASS_LIST, {"code": SOFT_CATEGORY_CODE}, "class_list")
        if payload is not None:
            data = payload.get("data")
            if not isinstance(data, list):
                failed_pages.append("class_list malformed")
                interrupted_reason = interrupted_reason or "class_list_failed"
            else:
                if len(data) > max_categories:
                    # The slice below silently drops whole store categories
                    # while categories_completed keeps matching the walked
                    # subset, so completed would stay True — surface it.
                    failed_pages.append(
                        f"class_list truncated: {len(data)} returned, walking first {max_categories}"
                    )
                    interrupted_reason = interrupted_reason or "category_list_truncated"
                for cat in data[:max_categories]:
                    cat_id = str(cat.get("classId") or "")
                    name = clean_text(str(cat.get("className") or ""))
                    if cat_id:
                        category_plan.append((cat_id, name))
                category_total_requested = len(category_plan)
        if not category_plan:
            failed_pages.append("no categories returned")
            interrupted_reason = interrupted_reason or "class_list_failed"

        # 2) Homepage "网页版装机必备" section: extra discovery channel that
        # may surface rows the rank list pages do not include.
        if payload_home := await _list_request(API_PAGE, {"pageType": "webHomepage"}, "page/contents"):
            apps, _ = _extract_app_groups(payload_home)
            for app in apps:
                item = self._item_from_app_row(app, "page/contents")
                if item.store_item_id and item.name:
                    collected.setdefault(item.store_item_id, item)

        # 3) Full catalog walk: page every category to its reported count —
        # no hot-list truncation, tagId=-1 means "all tags". Progress is
        # measured in unique ids per category, because a server-side clamp
        # re-serves the same tail forever: `skip` advances while coverage
        # does not, and the old skip-based completion would call that done.
        for cat_id, cat_name in category_plan:
            skip = 0
            empties = 0
            stalled_pages = 0
            cat_count: int | None = None
            # Fresh per category, so ids first discovered by the homepage
            # section (which only setdefaults into the global `collected`)
            # never leak into a category's coverage count.
            cat_ids: set[str] = set()
            while empties < empty_stop:
                if cat_count is not None and len(cat_ids) >= cat_count:
                    break
                resp = await _list_request(
                    API_CLASS_APPS,
                    {"code": SOFT_CATEGORY_CODE, "id": cat_id, "limit": page_size, "skip": skip, "tagId": TAG_ID_ALL},
                    f"class_apps(#{cat_id} {cat_name})",
                )
                if resp is None:
                    break
                apps, count = _extract_app_groups(resp)
                if count is not None:
                    cat_count = count
                if not apps:
                    empties += 1
                    if cat_count is not None and skip > 0 and empties >= empty_stop:
                        # The store reported more rows than it serves: cut the
                        # loop here but mark the category incomplete.
                        if "page_cap_reached" not in failed_pages:
                            failed_pages.append(f"category#{cat_id} tail truncated (count={cat_count}, got={skip})")
                        interrupted_reason = interrupted_reason or "category_truncated"
                        break
                else:
                    empties = 0
                    new_ids = 0
                    for app in apps:
                        item = self._item_from_app_row(app, f"class#{cat_id}")
                        # Coverage counts every row carrying an id (a name-less
                        # row still proves the page moved); collection keeps its
                        # stricter id+name gate below.
                        if item.store_item_id and item.store_item_id not in cat_ids:
                            cat_ids.add(item.store_item_id)
                            new_ids += 1
                        if item.store_item_id and item.name:
                            collected.setdefault(item.store_item_id, item)
                    if new_ids == 0:
                        stalled_pages += 1
                        if stalled_pages >= STALLED_PAGES_STOP:
                            # Left alone, the clamp would page identical tail
                            # content until the page cap: cut the category here
                            # and let the missing unique rows fail `completed`.
                            failed_pages.append(
                                f"category#{cat_id} pagination stalled (count={cat_count}, unique={len(cat_ids)})"
                            )
                            interrupted_reason = interrupted_reason or "deep_pagination_clamped"
                            break
                    else:
                        stalled_pages = 0
                skip += len(apps)
            if (cat_count is not None and len(cat_ids) >= cat_count) or empties >= empty_stop:
                categories_completed += 1

        self.walk_report = {
            "completed": bool(
                category_plan
                and categories_completed == category_total_requested
                and not failed_pages
                and interrupted_reason is None
            ),
            "pages": page_count,
            "items_seen": len(collected),
            "categories": category_total_requested,
            "categories_completed": categories_completed,
            "failed_pages": failed_pages[:20],
            "interrupted_reason": interrupted_reason,
        }

        # 4) Detail enrichment: new ids must get a full build number in the
        # same run (announcement freshness); the poll rotation only ever
        # trims known-id candidates, never new ids — see qihoo360 for the
        # same discipline.
        budget = max(50, self.settings.lenovo_detail_budget)
        unknown_ids = sorted(sid for sid in collected if sid not in self.known_ids)
        unknown_detail = set(unknown_ids)
        self.known_detail_budget = max(0, budget - len(unknown_detail))
        poll_cap = max(0, self.known_detail_budget - self.known_detail_requests)
        poll_detail = {sid for sid in collected if sid in self.poll_ids}
        if len(poll_detail) > poll_cap:
            poll_detail = set(sorted(poll_detail, key=lambda sid: self.poll_rank.get(sid, 1 << 30))[:poll_cap])
        enrich_ids = unknown_detail | poll_detail
        logger.info(
            "lenovo enrich plan: total=%d known=%d new=%d detail_budget=%d poll=%d",
            len(collected), len(collected) - len(unknown_ids), len(unknown_ids), budget, len(poll_detail),
        )

        async def enrich(item: CollectedItem) -> CollectedItem:
            if item.store_item_id not in enrich_ids:
                return item
            async with sem:
                if not self.claim_known_detail(item.store_item_id):
                    return item
                try:
                    with self.detail_request(item.store_item_id):
                        response = await self._api(API_DETAIL, {"softId": item.store_item_id})
                    if len(response.content) > self.settings.resolver_max_response_bytes:
                        raise CollectorError("detail payload exceeds size limit")
                    item = self.parse_detail(self._payload(response), str(response.url), item)
                    item.evidence_body = response.content
                    item.evidence_status = response.status_code
                    item.evidence_content_type = response.headers.get("content-type")
                    item.evidence_headers = dict(response.headers)
                    item.raw_metadata["detail_verified"] = True
                except (SourceHTTPError, CollectorError) as exc:
                    item.raw_metadata["detail_error"] = str(exc)
            return item

        async with aclosing(self.enrich_in_priority_order(enrich, lambda: iter(collected.values()),
            limit=max(32, self.effective_concurrency(min(3, self.settings.lenovo_detail_concurrency)) * 2))) as enriched_stream:
            async for item in enriched_stream:
                yield item

    async def collect(self) -> list[CollectedItem]:
        return [item async for item in self.collect_iter()]
