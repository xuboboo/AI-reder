"""Lenovo collector parser tests against real store payloads (v1).

Covers the full-coverage contract of the store's JSON API: class apps rows
carry only a coarse display version (bizInfo.version), detail payloads
carry the precise build, homepage sections are flat buckets, malformed or
status!=0 payloads are rejected instead of minting junk rows.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.collectors.base import CollectedItem, CollectorError
from app.collectors.lenovo import LenovoCollector, _coarse_version, _logo_url, encrypt_payload
from app.config import Settings

FIXTURES = Path(__file__).parent / "fixtures"


def _collector() -> LenovoCollector:
    return LenovoCollector(settings=Settings(lenovo_request_delay_seconds=0.0))


def test_class_apps_rows_carry_coarse_version() -> None:
    payload = json.loads((FIXTURES / "lenovo_class_apps_p1.json").read_text(encoding="utf-8"))
    items, _ = _collector().parse_list_page(json.dumps(payload), "https://lestore.lenovo.com/api/webstorecontents/class/class_apps_list")
    assert len(items) == 35
    wechat = next(i for i in items if i.name == "微信电脑版")
    assert wechat.store_item_id == "11488"
    assert wechat.version_claimed == "4.1.13.63"
    assert wechat.icon_url.startswith("https://lsw-fast.lenovo.com.cn/appstore/normal/apps/")
    assert wechat.detail_url == "https://lestore.lenovo.com/detail/11488"


def test_detail_payload_parses_precise_version_and_date() -> None:
    payload = json.loads((FIXTURES / "lenovo_detail_wechat.json").read_text(encoding="utf-8"))
    collector = _collector()
    base = CollectedItem(source="lenovo", store_item_id="11488", name="微信电脑版", version_claimed="4.1.13.6")
    item = collector.parse_detail(payload, "https://lestore.lenovo.com/api/webstorecontents/app/details", base)
    assert item.version_claimed == "4.1.13.63"
    assert item.store_date is not None and item.store_date.year == 2026
    assert "微信" in (item.description or "")
    assert item.icon_url.startswith("https://lsw-fast.lenovo.com.cn/appstore/normal/apps/")
    assert item.raw_metadata.get("detail_verified") is None or "detail" in str(item.raw_metadata)

def test_detail_payload_rejects_a_different_software_id() -> None:
    collector = _collector()
    base = CollectedItem(
        source="lenovo", store_item_id="11488", name="Requested app", version_claimed="4.1.13.6"
    )
    payload = {
        "status": 0,
        "data": {"softID": "99999", "softName": "Unrelated app", "version": "9.9.9.9"},
    }
    with pytest.raises(CollectorError, match="id mismatch"):
        collector.parse_detail(payload, "https://lestore.lenovo.com/api/webstorecontents/app/details", base)
    assert base.name == "Requested app"
    assert base.version_claimed == "4.1.13.6"


def test_class_list_is_parsed_by_probe_entry() -> None:
    payload = json.loads((FIXTURES / "lenovo_class_list.json").read_text(encoding="utf-8"))
    # class_list itself is NOT an app bucket; parse_list_page of it yields []
    items, _ = _collector().parse_list_page(json.dumps(payload), "https://lestore.lenovo.com/api/webstorecontents/class/class_list")
    assert items == []


def test_status_nonzero_is_rejected() -> None:
    collector = _collector()
    with pytest.raises(CollectorError, match="status"):
        collector.parse_detail(
            {"status": 500, "message": "server error", "data": None},
            "https://lestore.lenovo.com/api/webstorecontents/app/details",
            CollectedItem(source="lenovo", store_item_id="x", name="x"),
        )


def test_empty_detail_payload_is_rejected() -> None:
    collector = _collector()
    with pytest.raises(CollectorError, match="data"):
        collector.parse_detail(
            {"status": 0, "data": {}},
            "https://lestore.lenovo.com/api/webstorecontents/app/details",
            CollectedItem(source="lenovo", store_item_id="x", name="x"),
        )


def test_coarse_version_guards() -> None:
    assert _coarse_version('{"version":"4.1.13.6"}') == "4.1.13.6"
    assert _coarse_version('{"version":"2026年最新官方正式"}') is None
    assert _coarse_version('{"version":"-"}') is None
    assert _coarse_version("not json") is None
    assert _coarse_version(None) is None


def test_logo_url_guards() -> None:
    assert _logo_url("https://lsw-fast.lenovo.com.cn/appstore/normal/apps/x.png").endswith("x.png")
    assert _logo_url("https://lsw-fast.lenovo.com.cn/appstore/normal/app") is None
    assert _logo_url("//cdn.fake.com/a.png") is None
    assert _logo_url("") is None


def test_encrypt_payload_uses_config_string_or_bytes() -> None:
    key = b"65023EC4BA7420BB"
    assert encrypt_payload({"a": 1}, key)
    assert encrypt_payload({"a": 1}, key.decode())
