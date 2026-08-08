from app.models import DiscoveryEvent, EventType, StoreListing, WatchRule
from app.services.notifications import rule_matches


def make_listing(**kwargs):
    defaults = dict(
        source="tencent",
        store_item_id="abc",
        name="Cherry Studio",
        normalized_name="cherry studio",
        publisher_claimed="Shanghai Qianhui",
        version_claimed="1.2.0",
        category="AI 工具",
        content_fingerprint="x" * 64,
    )
    defaults.update(kwargs)
    return StoreListing(**defaults)


def make_event(event_type=EventType.STORE_VERSION_CHANGED):
    return DiscoveryEvent(listing_id="listing-1", event_type=event_type, old_version="1.1", new_version="1.2")


def test_rule_matches_keyword_source_category_and_event():
    rule = WatchRule(
        workspace_id="w1",
        name="AI updates",
        is_enabled=True,
        event_types=[EventType.STORE_VERSION_CHANGED.value],
        sources=["tencent"],
        keywords=["cherry"],
        categories=["AI"],
        channel_ids=[],
    )
    assert rule_matches(rule, make_event(), make_listing())


def test_rule_rejects_wrong_source():
    rule = WatchRule(
        workspace_id="w1",
        name="only microsoft",
        is_enabled=True,
        event_types=[],
        sources=["msstore"],
        keywords=[],
        categories=[],
        channel_ids=[],
    )
    assert not rule_matches(rule, make_event(), make_listing())


def test_disabled_rule_never_matches():
    rule = WatchRule(
        workspace_id="w1",
        name="disabled",
        is_enabled=False,
        event_types=[],
        sources=[],
        keywords=[],
        categories=[],
        channel_ids=[],
    )
    assert not rule_matches(rule, make_event(EventType.STORE_FIRST_SEEN), make_listing())
