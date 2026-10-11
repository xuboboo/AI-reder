"""Microsoft Store collector: workbook parsing, displaycatalog merge, wiring.

The discovery source is operator-curated (data/microsoft_store_list.xlsx), so
row parsing and the displaycatalog version merge are the two places a silent
regression would corrupt the catalog: a dropped column mapping or a wrong
max-package-version pick would rewrite thousands of version claims.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from app.collectors import RETIRED_COLLECTOR_TYPES
from app.collectors.base import CollectedItem, SourceHTTPError
from app.collectors.microsoft import (
    DETAIL_403_CIRCUIT_THRESHOLD,
    NEW_RELEASES_URL,
    MicrosoftStoreCollector,
    _coerce_version,
    _store_version,
)
from app.config import Settings


def make_product(
    pid: str = "9MSMJQD017X7",
    title: str = "Raft WSL",
    versions: tuple[str, ...] = ("23.4.0.0", "26.5.0.0", "26.5.1.0"),
) -> dict:
    return {
        "ProductId": pid,
        "LastModifiedDate": "2026-05-28T00:04:40.0000000Z",
        "LocalizedProperties": [
            {
                "Language": "zh-cn",
                "ProductTitle": title,
                "PublisherName": "Whitewater Foundry",
                "ShortDescription": "Run WSL distros on Windows",
                "Images": [
                    {"ImageType": "BoxArt", "SourceUrl": "https://img.example/box.png", "Height": 720},
                    {"ImageType": "Logo", "SourceUrl": "https://img.example/logo.png", "Height": 256},
                ],
            }
        ],
        "DisplaySkuAvailabilities": [
            {
                "Sku": {
                    "Properties": {
                        "VersionString": "",
                        "LastUpdateDate": "2026-05-28T00:04:40.0000000Z",
                        "Packages": [
                            {"PackageFullName": f"WhitewaterFoundry.App_{versions[0]}_neutral_xx"},
                            {"Architectures": [
                                {"PackageFullName": f"WhitewaterFoundry.App2_{versions[-1]}_x64"},
                                {"PackageFullName": "WhitewaterFoundry.Bad_notaversion_x64"},
                            ]},
                        ],
                    }
                }
            }
        ],
    }


def payload_text(products: list[dict]) -> str:
    return json.dumps({"Products": products})


# ----------------------------------------------------------------------
# Workbook parsing
# ----------------------------------------------------------------------
def build_workbook(tmp_path: Path, rows: list[tuple]) -> Path:
    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["微软应用商店发现源 —— 清单模板（每行一个软件）", None])
    sheet.append(["带 * 为必填", None])
    sheet.append([None, None])
    sheet.append(["软件名*", "唯一ID*", "版本号", "图标URL", "详情/商店URL", "类目", "发布者"])
    for row in rows:
        sheet.append(list(row))
    path = tmp_path / "list.xlsx"
    workbook.save(path)
    return path


def make_collector(tmp_path: Path) -> MicrosoftStoreCollector:
    settings = Settings(_env_file=None, microsoft_list_file=str(tmp_path / "list.xlsx"))
    collector = MicrosoftStoreCollector(settings=settings)
    return collector


def test_collector_registered() -> None:
    assert "microsoft" in RETIRED_COLLECTOR_TYPES
    assert RETIRED_COLLECTOR_TYPES["microsoft"] is MicrosoftStoreCollector


def test_detail_poll_cap_wiring() -> None:
    settings = Settings(_env_file=None, )
    assert settings.detail_poll_effective_cap("microsoft") == max(50, settings.microsoft_detail_budget)


def test_workbook_rows_parse_with_header_mapping(tmp_path: Path) -> None:
    build_workbook(
        tmp_path,
        [
            ("Raft WSL", "9MSMJQD017X7", "26.5.1.0", "https://img.example/icon.png",
             "https://apps.microsoft.com/detail/9msmjqd017x7?hl=zh-CN&gl=CN", "开发人员工具(apps)", "Whitewater Foundry"),
            ("Not A Store Id", "工具", None, None, None, None, None),
            ("Dup Row", "9msmjqd017x7", None, None, None, None, None),
            ("Long Id App", "xp87vtpjgv2367", "1.0.0.0", None, None, None, None),
        ],
    )
    collector = make_collector(tmp_path)
    items = collector._load_rows_sync()
    # One row has no valid store id, one is a duplicate id -> 2 items.
    assert len(items) == 2
    item = items[0]
    assert item.source == "microsoft"
    assert item.store_item_id == "9msmjqd017x7"
    assert item.name == "Raft WSL"
    assert item.version_claimed == "26.5.1.0"
    assert item.icon_url == "https://img.example/icon.png"
    assert item.category == "开发人员工具(apps)"
    assert item.publisher_claimed == "Whitewater Foundry"
    assert item.detail_url.startswith("https://apps.microsoft.com/detail/")
    assert item.raw_metadata["list_source"] == "excel"


def test_workbook_missing_detail_url_gets_default(tmp_path: Path) -> None:
    build_workbook(tmp_path, [("Some App", "9msmjh3c6tkr", None, None, None, None, None)])
    collector = make_collector(tmp_path)
    items = collector._load_rows_sync()
    assert items[0].detail_url == "https://apps.microsoft.com/detail/9msmjh3c6tkr?hl=zh-CN&gl=CN"


def test_workbook_foreign_detail_url_is_replaced(tmp_path: Path) -> None:
    # A mistyped/foreign detail URL must never be fetched by the crawler:
    # only the apps.microsoft.com detail page of THIS product is kept.
    build_workbook(
        tmp_path,
        [
            ("Internal App", "9msmjh3c6tkr", None, None, "http://192.168.1.10/admin", None, None),
            ("Other Product", "9msmjqd017x7", None, None, "https://apps.microsoft.com/detail/9msmjh3c6tkr", None, None),
        ],
    )
    collector = make_collector(tmp_path)
    items = {item.store_item_id: item for item in collector._load_rows_sync()}
    assert items["9msmjh3c6tkr"].detail_url == "https://apps.microsoft.com/detail/9msmjh3c6tkr?hl=zh-CN&gl=CN"
    assert items["9msmjqd017x7"].detail_url == "https://apps.microsoft.com/detail/9msmjqd017x7?hl=zh-CN&gl=CN"


def test_missing_workbook_is_a_clean_collector_error(tmp_path: Path) -> None:
    from app.collectors.base import CollectorError

    collector = make_collector(tmp_path)
    with pytest.raises(CollectorError, match="missing"):
        collector._load_rows_sync()


# ----------------------------------------------------------------------
# displaycatalog merge
# ----------------------------------------------------------------------
def test_store_version_picks_highest_modern() -> None:
    props = {"Packages": [
        {"PackageFullName": "App_1.2.0.0_x64"},
        {"PackageFullName": "App_10.0.1.0_x64"},
        {"PackageFullName": "App_2.0.0.0_x64"},
        {"Architectures": [{"PackageFullName": "App_3.1.0.0_x64"}]},
    ]}
    assert _store_version(props) == "10.0.1.0"


def test_store_version_prefers_version_string() -> None:
    props = {
        "VersionString": "4.1.0.0",
        "Packages": [{"PackageFullName": "App_2.0.0.0_x64"}],
    }
    assert _store_version(props) == "4.1.0.0"


def test_store_version_skips_legacy_date_packages() -> None:
    # WorldoClock ships 3.8.26.0 next to historical date-shaped manifests;
    # a plain numeric max would report the stale 2017 package.
    props = {"Packages": [
        {"PackageFullName": "App_3.8.26.0_neutral_xx"},
        {"PackageFullName": "App_2017.309.2114.0_neutral_xx"},
        {"PackageFullName": "App_2017.309.2143.0_neutral_xx"},
    ]}
    assert _store_version(props) == "3.8.26.0"


def test_store_version_falls_back_to_legacy_when_alone() -> None:
    props = {"Packages": [{"PackageFullName": "App_2017.309.2143.0_neutral_xx"}]}
    assert _store_version(props) == "2017.309.2143.0"


def test_store_version_empty() -> None:
    assert _store_version({}) is None
    assert _store_version({"Packages": [{"PackageFullName": "App_no_version"}]}) is None


def test_parse_detail_page_fallback_extracts_state() -> None:
    # Field order mirrors the real embedded state blob: productId anchors the
    # window, title/description/categories/publisherName/images/version follow.
    html = (
        '<html><head><script>window.state={"other":{"version":"9.9.9"},'
        '"productId":"xpfpsdd480k7bs","title":"XGraphing",'
        '"description":"\\u4e00\\u6b3e\\u56fe\\u5f62\\u751f\\u6210\\u5de5\\u5177",'
        '"categories":["\\u5b9e\\u7528\\u7a0b\\u5e8f"],'
        '"publisherName":"Yuny Software",'
        '"images":[{"imageType":"logo","url":"https://img.example/logo.png"},'
        '{"imageType":"boxart","url":"https://img.example/box.png"}],'
        '"version":"1.17"}};</script></html>'
    )
    collector = MicrosoftStoreCollector.__new__(MicrosoftStoreCollector)
    item = collector.parse_detail_page(html, "https://apps.microsoft.com/detail/xpfpsdd480k7bs", base_item("xpfpsdd480k7bs"))
    assert item.name == "XGraphing"
    assert item.publisher_claimed == "Yuny Software"
    assert item.version_claimed == "1.17"
    assert item.icon_url == "https://img.example/logo.png"
    assert item.description == "一款图形生成工具"
    assert item.raw_metadata["detail_verified"] is True


def test_parse_detail_page_without_state_raises() -> None:
    from app.collectors.base import CollectorError

    collector = MicrosoftStoreCollector.__new__(MicrosoftStoreCollector)
    with pytest.raises(CollectorError):
        collector.parse_detail_page("<html>404</html>", "https://apps.microsoft.com/detail/9abc", base_item("9abc"))


def test_coerce_version_guards() -> None:
    assert _coerce_version("26.5.1.0") == "26.5.1.0"
    assert _coerce_version("未知") is None
    assert _coerce_version("-") is None
    assert _coerce_version("版本 26.5") is None
    assert _coerce_version("") is None


def base_item(pid: str = "9msmjqd017x7") -> CollectedItem:
    return CollectedItem(
        source="microsoft",
        store_item_id=pid,
        name="Workbook Name",
        version_claimed="1.0.0.0",
        raw_metadata={"list_source": "excel"},
    )


def test_parse_products_payload_merges_workbook_item() -> None:
    collector = MicrosoftStoreCollector.__new__(MicrosoftStoreCollector)  # no network state needed
    merged = collector.parse_products_payload(
        payload_text([make_product()]),
        "https://displaycatalog.mp.microsoft.com/v7.0/products",
        {"9msmjqd017x7": base_item()},
    )
    item = merged["9msmjqd017x7"]
    assert item.name == "Raft WSL"
    assert item.publisher_claimed == "Whitewater Foundry"
    assert item.version_claimed == "26.5.1.0"
    assert item.icon_url == "https://img.example/logo.png"  # Logo beats BoxArt
    assert item.description == "Run WSL distros on Windows"
    assert item.raw_metadata["detail_verified"] is True
    assert item.raw_metadata["msstore_last_update"] == "2026-05-28"
    assert item.raw_metadata["list_source"] == "excel"


def test_parse_products_payload_probes_unknown_ids() -> None:
    collector = MicrosoftStoreCollector.__new__(MicrosoftStoreCollector)
    merged = collector.parse_products_payload(
        payload_text([make_product(pid="9NBLGGH4NNS1", title="Minecraft")]),
        "https://displaycatalog.mp.microsoft.com/v7.0/products",
        None,
    )
    item = merged["9nblggh4nns1"]
    assert item.name == "Minecraft"
    assert item.version_claimed == "26.5.1.0"
    assert item.raw_metadata["list_source"] == "api"


def test_parse_products_payload_rejects_bad_body() -> None:
    from app.collectors.base import CollectorError

    collector = MicrosoftStoreCollector.__new__(MicrosoftStoreCollector)
    with pytest.raises(CollectorError):
        collector.parse_products_payload("<html>oops</html>", "https://x/", None)


def test_parse_list_page_for_probe() -> None:
    collector = MicrosoftStoreCollector.__new__(MicrosoftStoreCollector)
    items, next_pages = collector.parse_list_page(
        payload_text([make_product(), make_product(pid="9MSMJH3C6TKR", title="Carrion", versions=("1.0.0.0",))]),
        "https://displaycatalog.mp.microsoft.com/v7.0/products",
    )
    assert [item.store_item_id for item in items] == ["9msmjqd017x7", "9msmjh3c6tkr"]
    assert next_pages == []


def test_products_url_batches_and_normalizes_ids() -> None:
    settings = Settings(_env_file=None, )
    collector = MicrosoftStoreCollector.__new__(MicrosoftStoreCollector)
    collector.settings = settings
    url = collector.products_url([" 9MSMJQD017X7 ", "9msmlrh6lzf3"])
    assert url.startswith("https://displaycatalog.mp.microsoft.com/v7.0/products?")
    assert "bigIds=9msmjqd017x7%2C9msmlrh6lzf3" in url or "bigIds=9msmjqd017x7%2C+9msmlrh6lzf3" in url or "9msmjqd017x7,9msmlrh6lzf3" in url
    assert "market=CN" in url
    assert "fieldsTemplate=details" in url


def test_source_health_probe_policy_covers_microsoft() -> None:
    from app.services.source_health import default_source_policy

    settings = Settings(_env_file=None, )
    policy = default_source_policy(settings, "microsoft")
    assert policy["base_rpm_limit"] > 0
    assert policy["base_concurrency"] >= 1

# ----------------------------------------------------------------------
# Audit-hardening regressions
# ----------------------------------------------------------------------
def test_products_payload_rejects_non_object_json(tmp_path: Path) -> None:
    from app.collectors.base import CollectorError

    collector = make_collector(tmp_path)
    for body in ("null", "[]", "123", "\"str\"", "\"x\""):
        with pytest.raises(CollectorError, match="non-object"):
            collector.parse_products_payload(body, "https://displaycatalog.test/products")


def test_detail_page_unreadable_blob_stays_unverified(tmp_path: Path) -> None:
    from app.collectors.base import CollectorError

    build_workbook(tmp_path, [("Some App", "xpfpsdd480k7bs", None, None, None, None, None)])
    collector = make_collector(tmp_path)
    item = collector._load_rows_sync()[0]
    with pytest.raises(CollectorError, match="unreadable"):
        collector.parse_detail_page(
            '<html>"productId":"xpfpsdd480k7bs"</html>',
            "https://apps.microsoft.com/detail/xpfpsdd480k7bs",
            item,
        )
    assert not item.raw_metadata.get("detail_verified")


def test_detail_page_escaped_quotes_survive(tmp_path: Path) -> None:
    build_workbook(tmp_path, [("Some App", "xpfpsdd480k7bs", None, None, None, None, None)])
    collector = make_collector(tmp_path)
    item = collector._load_rows_sync()[0]
    # JSON-escaped quotes inside the description stay part of the value.
    html = (
        '<html>"productId":"xpfpsdd480k7bs"'
        '"description":"supports \\\"dark mode\\\" and more"'
    )
    parsed = collector.parse_detail_page(html, "https://apps.microsoft.com/detail/xpfpsdd480k7bs", item)
    assert parsed.description == 'supports "dark mode" and more'
    assert parsed.raw_metadata.get("detail_verified") is True

def test_workbook_detail_url_with_foreign_port_rejected(tmp_path: Path) -> None:
    # A non-443 port on an otherwise valid host must not be fetched.
    build_workbook(
        tmp_path,
        [
            ("Port App", "9msmjh3c6tkr", None, None, "https://apps.microsoft.com:8443/detail/9msmjh3c6tkr", None, None),
            ("Explicit 443", "9msmjqd017x7", None, None, "https://apps.microsoft.com:443/detail/9msmjqd017x7", None, None),
        ],
    )
    collector = make_collector(tmp_path)
    items = {item.store_item_id: item for item in collector._load_rows_sync()}
    assert items["9msmjh3c6tkr"].detail_url == "https://apps.microsoft.com/detail/9msmjh3c6tkr?hl=zh-CN&gl=CN"
    # An explicit :443 port is still the legitimate store host — kept as-is.
    assert items["9msmjqd017x7"].detail_url == "https://apps.microsoft.com:443/detail/9msmjqd017x7"


def test_fingerprint_view_merges_stored_values_and_drops_metadata() -> None:
    # A blanked (not-enriched-this-run) payload must fingerprint the same as
    # an enriched payload holding the same stored values — otherwise every
    # blanked pass misses the fingerprint fast path and rewrites the row.
    from types import SimpleNamespace

    from app.services.collector_runner import TRACKED_FIELDS, _fingerprint_view
    from app.services.normalization import stable_fingerprint

    values = {field: f"val-{field}" for field in TRACKED_FIELDS}
    stored = SimpleNamespace(**values, icon_url="val-icon")
    enriched = {
        **values,
        "icon_url": "val-icon",
        "raw_metadata": {"detail_verified": True},
        "source": "microsoft",
        "store_item_id": "aaaaaaaaaaaa",
        "normalized_name": "app",
    }
    blanked = {
        **{field: None for field in TRACKED_FIELDS},
        "icon_url": None,
        "raw_metadata": {"list_source": "excel"},
        "source": "microsoft",
        "store_item_id": "aaaaaaaaaaaa",
        "normalized_name": "app",
    }
    assert stable_fingerprint(_fingerprint_view(enriched, stored)) == stable_fingerprint(_fingerprint_view(blanked, stored))
    varied = {**enriched, "raw_metadata": {"detail_error": "boom"}}
    assert stable_fingerprint(_fingerprint_view(varied, stored)) == stable_fingerprint(_fingerprint_view(enriched, stored))

class _FakeResponse:
    def __init__(self, text: str, url: str):
        self.text = text
        self.content = text.encode("utf-8")
        self.url = url


def test_collect_iter_plan_and_blanking(tmp_path: Path) -> None:
    # Three workbook ids: A is polled (enriched from displaycatalog),
    # B is known but not polled (must be BLANKED, never regressing stored
    # values with the stale workbook version), C is genuinely new
    # (always enriched). Everything resolves in the batch, so the detail
    # fallback must not fire at all.
    build_workbook(
        tmp_path,
        [
            ("App A", "aaaaaaaaaaaa", "0.9.0.0", None, None, None, None),
            ("App B", "bbbbbbbbbbbb", "0.9.0.0", None, None, None, None),
            ("App C", "cccccccccccc", "0.9.0.0", None, None, None, None),
        ],
    )
    settings = Settings(_env_file=None, microsoft_list_file=str(tmp_path / "list.xlsx"))
    collector = MicrosoftStoreCollector.__new__(MicrosoftStoreCollector)
    collector.settings = settings
    collector.traffic_policy = {}
    collector.known_ids = {"aaaaaaaaaaaa", "bbbbbbbbbbbb"}
    collector.poll_ids = {"aaaaaaaaaaaa"}
    collector.poll_rank = {"aaaaaaaaaaaa": 0}

    detail_calls: list[str] = []

    async def fake_fetch(url: str):
        if url == NEW_RELEASES_URL:
            return _FakeResponse("<html></html>", url)
        if "bigIds=" in url:
            # Unknown ids are enriched FIRST, polled known ids after.
            assert url.index("cccccccccccc") < url.index("aaaaaaaaaaaa")
            return _FakeResponse(
                payload_text([
                    make_product(pid="cccccccccccc", title="App C", versions=("1.2.0.0",)),
                    make_product(pid="aaaaaaaaaaaa", title="App A", versions=("1.1.0.0",)),
                ]),
                url,
            )
        detail_calls.append(url)
        raise AssertionError("detail fallback must not fire when every id resolves")

    collector.fetch = fake_fetch

    async def run():
        return [item async for item in collector.collect_iter()]

    items = {item.store_item_id: item for item in asyncio.run(run())}

    assert set(items) == {"aaaaaaaaaaaa", "bbbbbbbbbbbb", "cccccccccccc"}
    # Polled known id: API values win.
    assert items["aaaaaaaaaaaa"].version_claimed == "1.1.0.0"
    assert items["aaaaaaaaaaaa"].raw_metadata["detail_verified"] is True
    # Unknown id: fully enriched from the API (workbook provenance kept).
    assert items["cccccccccccc"].version_claimed == "1.2.0.0"
    assert items["cccccccccccc"].raw_metadata["list_source"] == "excel"
    # Known id NOT refreshed this run: tracked values blanked INCLUDING name
    # (a divergent workbook title must not flap against the store title; the
    # runner keeps the stored values).
    assert items["bbbbbbbbbbbb"].name is None
    assert items["bbbbbbbbbbbb"].version_claimed is None
    assert items["bbbbbbbbbbbb"].icon_url is None
    assert items["bbbbbbbbbbbb"].publisher_claimed is None
    assert "detail_verified" not in items["bbbbbbbbbbbb"].raw_metadata
    # Walk report: workbook walk completed, batch health reported separately.
    report = collector.walk_report
    assert report["completed"] is True
    assert report["enriched"] == 2
    assert report["new"] == 1
    assert report["pages"] == 1
    assert report["detail_fallback"] == 0
    assert report["fallback_deferred"] == 0
    assert report["failed_batches"] == []
    assert detail_calls == []


async def test_detail_fallback_circuit_stops_after_repeated_403s(tmp_path: Path) -> None:
    ids = [f"{letter * 12}" for letter in "abcdefghi"]
    build_workbook(
        tmp_path,
        [(f"App {sid[0]}", sid, None, None, None, None, None) for sid in ids],
    )
    collector = make_collector(tmp_path)
    collector.settings.microsoft_detail_concurrency = 1
    collector.settings.microsoft_detail_fallback_budget = 20
    collector.settings.microsoft_detail_page_delay_seconds = 0.0
    detail_calls: list[str] = []

    async def fake_fetch(url: str):
        if url == NEW_RELEASES_URL:
            return _FakeResponse("<html></html>", url)
        if "bigIds=" in url:
            return _FakeResponse(payload_text([make_product(pid=ids[0])]), url)
        detail_calls.append(url)
        raise SourceHTTPError(
            "HTTP 403 from apps.microsoft.com",
            kind="blocked",
            url=url,
            status_code=403,
        )

    collector.fetch = fake_fetch
    try:
        items = {item.store_item_id: item async for item in collector.collect_iter()}
    finally:
        await collector.client.aclose()

    report = collector.walk_report
    assert len(detail_calls) == DETAIL_403_CIRCUIT_THRESHOLD
    assert report["completed"] is True
    assert report["enrich_failed"] is True
    assert report["fallback_403_count"] == DETAIL_403_CIRCUIT_THRESHOLD
    assert report["fallback_circuit_open"] is True
    assert report["fallback_circuit_skipped"] == 3
    assert report["detail_fallback"] == DETAIL_403_CIRCUIT_THRESHOLD
    assert report["detail_fallback_planned"] == 8
    assert report["fallback_deferred"] == 3
    # Deferred ids receive the ordinary per-id backoff marker so the next
    # detail poll does not immediately recreate the same blocked burst.
    for sid in ids[-3:]:
        assert items[sid].raw_metadata["msstore_blocked_403"] is True
        assert "deferred" in items[sid].raw_metadata["detail_error"]


async def test_detail_fallback_403_streak_resets_after_success(tmp_path: Path) -> None:
    ids = [f"{letter * 12}" for letter in "abcdefghi"]
    build_workbook(
        tmp_path,
        [(f"App {sid[0]}", sid, None, None, None, None, None) for sid in ids],
    )
    collector = make_collector(tmp_path)
    collector.settings.microsoft_detail_concurrency = 1
    collector.settings.microsoft_detail_fallback_budget = 20
    collector.settings.microsoft_detail_page_delay_seconds = 0.0
    detail_calls: list[str] = []
    # Two failures, one healthy response, then four failures: the healthy
    # result breaks the streak, so four alone cannot open the five-403 gate.
    results: list[str] = ["403", "403", "200", "403", "403", "403", "403", "200"]

    async def fake_fetch(url: str):
        if url == NEW_RELEASES_URL:
            return _FakeResponse("<html></html>", url)
        if "bigIds=" in url:
            return _FakeResponse(payload_text([make_product(pid=ids[0])]), url)
        sid = url.split("/detail/")[1].split("?")[0]
        outcome = results[len(detail_calls)]
        detail_calls.append(url)
        if outcome == "403":
            raise SourceHTTPError(
                "HTTP 403 from apps.microsoft.com",
                kind="blocked",
                url=url,
                status_code=403,
            )
        return _FakeResponse(f'"productId":"{sid}","title":"App {sid[0]}","version":"1.2.3"', url)

    collector.fetch = fake_fetch
    try:
        _items = [item async for item in collector.collect_iter()]
    finally:
        await collector.client.aclose()

    report = collector.walk_report
    assert len(detail_calls) == 8
    assert report["fallback_403_count"] == 6
    assert report["fallback_circuit_open"] is False
    assert report["fallback_circuit_skipped"] == 0
    assert report["detail_fallback"] == 8


@pytest.mark.parametrize("mode", ["empty", "outage", "fresh"])
async def test_new_release_discovery_is_separate_and_workbook_survives(tmp_path: Path, mode: str) -> None:
    """Exercise the archive collector directly without enabling a live source."""
    build_workbook(tmp_path, [("App A", "aaaaaaaaaaaa", "0.9", None, None, None, None)])
    collector = MicrosoftStoreCollector.__new__(MicrosoftStoreCollector)
    collector.settings = Settings(
        _env_file=None, microsoft_list_file=tmp_path / "list.xlsx",
        microsoft_enabled=False, microsoft_new_releases_enabled=True,
    )
    collector.traffic_policy = {}
    collector.known_ids = {"bbbbbbbbbbbb"}
    collector.poll_ids = set()
    collector.poll_rank = {}
    discovery_calls = []
    detail_calls = []

    async def fetch(url: str):
        if url == NEW_RELEASES_URL:
            discovery_calls.append(url)
            if mode == "outage":
                raise CollectorError("new releases unavailable")
            body = (
                '<a href="/detail/cccccccccccc?hl=zh-CN">New</a>'
                '<a href="/detail/bbbbbbbbbbbb?hl=zh-CN">Known removed</a>'
                if mode == "fresh" else "<html>empty</html>"
            )
            return _FakeResponse(body, url)
        if "bigIds=" in url:
            products = [make_product(pid="aaaaaaaaaaaa", title="App A")]
            if mode == "fresh":
                products.append(make_product(pid="cccccccccccc", title="New App"))
            return _FakeResponse(payload_text(products), url)
        detail_calls.append(url)
        raise AssertionError("fully resolved products need no detail fallback")

    from app.collectors.base import CollectorError
    collector.fetch = fetch
    items = {item.store_item_id: item async for item in collector.collect_iter()}
    assert discovery_calls == [NEW_RELEASES_URL]
    assert detail_calls == []
    assert collector.walk_report["completed"] is True
    assert items["aaaaaaaaaaaa"].name == "App A"
    assert "bbbbbbbbbbbb" not in items
    assert set(items) == ({"aaaaaaaaaaaa", "cccccccccccc"} if mode == "fresh" else {"aaaaaaaaaaaa"})
    if mode == "fresh":
        assert items["cccccccccccc"].raw_metadata["list_source"] == "new_releases"

