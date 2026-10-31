import json
import pytest
from app.collectors.yingyongbao import YingyongbaoCollector
from app.collectors.base import CollectedItem, CollectorError
from app.models import StoreListing
from app.schemas import OpenListingOut, ListingOut

URL = "https://sj.qq.com/appdetail/com.example.app"


def html(package="com.example.app", version="1.2.3"):
    value = {"props": {"pageProps": {"canonicalUrl": URL, "dynamicCardResponse": {"data": {"components": [
        {"cardId": "yybn_game_basic_info", "data": {"itemData": [{"pkg_name": package, "version_name": version}]}},
        {"cardId": "recommendations", "data": {"itemData": [{"pkg_name": "other", "version_name": "999.0"}]}}
    ]}}}}}
    return '<script id="__NEXT_DATA__" type="application/json">' + json.dumps(value) + '</script>'


def parse(body):
    # Parsing is pure; avoid constructing an HTTP client in offline tests.
    collector = object.__new__(YingyongbaoCollector)
    return collector.parse_detail_page(body, URL, CollectedItem(source="yingyongbao", store_item_id="com.example.app", name="app"))


def test_version_comes_only_from_matching_basic_info():
    assert parse(html()).version_claimed == "1.2.3"


@pytest.mark.parametrize("body", [html(package="other"), html(version=""), "<html>captcha</html>"])
def test_missing_or_wrong_identity_fails_closed(body):
    with pytest.raises(CollectorError):
        parse(body)


def test_business_mapping_is_exposed_in_internal_and_open_schemas():
    mapping = {"huajun_id": "123", "huajun_name": "app", "page_type": "安卓"}
    listing = StoreListing(raw_metadata={"huajun_mappings": [mapping]})
    assert listing.huajun_mappings == [mapping]
    for schema in (ListingOut, OpenListingOut):
        assert "huajun_mappings" in schema.model_fields


@pytest.mark.parametrize("icon, expected", [
    ("http://pp.myapp.com/icon.png", "https://pp.myapp.com/icon.png"),
    ("//pp.myapp.com/icon.png", "https://pp.myapp.com/icon.png"),
    ("https://pp.myapp.com/icon.png", "https://pp.myapp.com/icon.png"),
    ("javascript:alert(1)", None),
    ("https://pp.myapp.com.evil.test/icon.png", None),
    ("http://127.0.0.1/icon.png", None),
])
def test_icon_comes_from_matching_application_and_uses_https(icon, expected):
    body = html().replace('"version_name": "1.2.3"', '"version_name": "1.2.3", "icon": ' + json.dumps(icon))
    assert parse(body).icon_url == expected
