"""Microsoft state blob anchor validation (v11).

The detail fallback reads fields from the window after "productId":"<pid>".
Real pages repeat the productId (navigation state, recommendation cards for
OTHER products), so the parse now collects every occurrence of THIS pid as an
anchor, cuts each window at the next foreign productId, and fails closed
(unreadable / ambiguous) when no window cleanly describes the product.
Regression: tests/test_microsoft_collector.py pins the single-anchor behavior;
here the audit scenario is the recommendation card that used to poison the row
with a foreign product's title/publisher/version.
"""
from __future__ import annotations

import pytest

from app.collectors.base import CollectedItem, CollectorError
from app.collectors.microsoft import MicrosoftStoreCollector

PID = "xpfpsdd480k7bs"
DETAIL_URL = f"https://apps.microsoft.com/detail/{PID}"


def make_collector() -> MicrosoftStoreCollector:
    # parse_detail_page touches no settings/network state, so skip __init__
    # the same way tests/test_microsoft_collector.py does.
    return MicrosoftStoreCollector.__new__(MicrosoftStoreCollector)


def base_item(pid: str = PID) -> CollectedItem:
    return CollectedItem(
        source="microsoft",
        store_item_id=pid,
        name="Workbook Name",
        version_claimed="1.0.0.0",
        raw_metadata={"list_source": "excel"},
    )


def test_card_after_anchor_is_not_adopted() -> None:
    # Audit scenario: the first OURPID blob carries no readable fields
    # (name/rating are not extracted), then a recommendation card embeds its
    # own productId with a full field set. The old single 12KB window
    # swallowed the card's fields and pinned them onto this row; now the
    # window is cut at the card's productId, leaving zero candidates ->
    # unreadable, and the workbook values stay untouched.
    html = (
        '<html><script>window.state={'
        f'"productId":"{PID}","name":"Graph Maker","rating":4.5,'
        '"productId":"9card99999999","title":"别家商店","publisherName":"别家公司","version":"9.9.9"};'
        "</script></html>"
    )
    item = base_item()
    with pytest.raises(CollectorError, match="unreadable"):
        make_collector().parse_detail_page(html, DETAIL_URL, item)
    assert item.name == "Workbook Name"
    assert item.publisher_claimed is None
    assert item.version_claimed == "1.0.0.0"
    assert not item.raw_metadata.get("detail_verified")


def test_bare_anchor_then_real_blob_adopts_real_fields() -> None:
    # The id can appear once with no fields nearby (route/config state) and
    # again as the real blob ~200 chars later; both occurrences anchor
    # candidates (case-insensitively), all agreeing on the real fields, so
    # the real blob is adopted.
    html = (
        "<html>{"
        f'"route":{{"productId":"{PID}","layout":"grid"}},'
        + "-" * 200
        + '"productId":"XPFPSDD480K7BS","title":"RealTitle",'
        '"publisherName":"Real Publisher","version":"2.0.0"}};</html>'
    )
    item = make_collector().parse_detail_page(html, DETAIL_URL, base_item())
    assert item.name == "RealTitle"
    assert item.publisher_claimed == "Real Publisher"
    assert item.version_claimed == "2.0.0"
    assert item.raw_metadata["detail_verified"] is True


def test_conflicting_anchor_titles_raise_ambiguous() -> None:
    # Two occurrences of THIS pid whose windows disagree on the title (one
    # stale blob): the richest window would mix fields across both, so the
    # page is rejected outright and the row stays unverified for retry.
    html = (
        f'"productId":"{PID}","title":"Alpha Editor","publisherName":"Alpha Works",'
        f'"productId":"{PID}","title":"Beta Editor","version":"2.0.0"'
    )
    item = base_item()
    with pytest.raises(CollectorError, match="ambiguous product state"):
        make_collector().parse_detail_page(html, DETAIL_URL, item)
    assert item.name == "Workbook Name"
    assert not item.raw_metadata.get("detail_verified")


# ----------------------------------------------------------------------
# Regression: single-anchor behavior identical to the previous implementation
# (inputs mirror tests/test_microsoft_collector.py).
# ----------------------------------------------------------------------
def test_single_anchor_blob_regression() -> None:
    # Field order mirrors the real embedded state blob; the "other" preamble
    # sits BEFORE the anchor and must stay outside every candidate window.
    html = (
        '<html><head><script>window.state={"other":{"version":"9.9.9"},'
        f'"productId":"{PID}","title":"XGraphing",'
        '"description":"\\u4e00\\u6b3e\\u56fe\\u5f62\\u751f\\u6210\\u5de5\\u5177",'
        '"categories":["\\u5b9e\\u7528\\u7a0b\\u5e8f"],'
        '"publisherName":"Yuny Software",'
        '"images":[{"imageType":"logo","url":"https://img.example/logo.png"},'
        '{"imageType":"boxart","url":"https://img.example/box.png"}],'
        '"version":"1.17"}};</script></html>'
    )
    item = make_collector().parse_detail_page(html, DETAIL_URL, base_item())
    assert item.name == "XGraphing"
    assert item.publisher_claimed == "Yuny Software"
    assert item.version_claimed == "1.17"
    assert item.icon_url == "https://img.example/logo.png"
    assert item.description == "一款图形生成工具"
    assert item.raw_metadata["detail_verified"] is True


def test_escaped_quotes_description_regression() -> None:
    # Description-only blob with JSON-escaped quotes: still the only field,
    # still unescaped verbatim, still enough for a verified row.
    html = (
        f'<html>"productId":"{PID}"'
        '"description":"supports \\\"dark mode\\\" and more"'
    )
    item = make_collector().parse_detail_page(html, DETAIL_URL, base_item())
    assert item.description == 'supports "dark mode" and more'
    assert item.raw_metadata.get("detail_verified") is True


def test_zero_field_blob_regression() -> None:
    # An anchor with zero readable fields stays a failure (row unverified).
    html = f'<html>"productId":"{PID}"</html>'
    item = base_item()
    with pytest.raises(CollectorError, match="unreadable"):
        make_collector().parse_detail_page(html, DETAIL_URL, item)
    assert not item.raw_metadata.get("detail_verified")


def test_foreign_id_beyond_window_keeps_full_window() -> None:
    # The foreign-productId cut must not over-truncate: when the next card
    # sits beyond the 12KB window, the window still spans the full budget
    # and fields scattered deep inside it (version at ~11KB here) survive.
    html = (
        f'"productId":"{PID}","title":"PadSafe Editor","publisherName":"Pad Works",'
        + "x" * 11000
        + ',"version":"3.1.4.1"'
        + "y" * 1500
        + '"productId":"9card99999999","title":"别家商店","publisherName":"别家公司","version":"9.9.9"'
    )
    item = make_collector().parse_detail_page(html, DETAIL_URL, base_item())
    assert item.name == "PadSafe Editor"
    assert item.publisher_claimed == "Pad Works"
    assert item.version_claimed == "3.1.4.1"
    assert item.raw_metadata["detail_verified"] is True
