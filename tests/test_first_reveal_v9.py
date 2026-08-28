"""First build-reveal adoption guard tests (v9).

A listing whose stored version came from the list API or a backfill has
detail_verified_at IS NULL. The first detail-page observation of the true
build (which may carry a different prefix: 1.8 -> 1.9.0.1) is adoption, not
an update — it must heal silently so a 3000-item watch rollout never floods
the feed with fake version events.
"""
from __future__ import annotations

from app.collectors.base import CollectedItem
from app.models import StoreListing
from app.services.collector_runner import _first_build_reveal


def _listing(detail_verified_at=None, version="1.8"):
    listing = StoreListing()
    listing.id = "l1"
    listing.source = "tencent"
    listing.store_item_id = "1"
    listing.version_claimed = version
    listing.detail_verified_at = detail_verified_at
    return listing


def _item(verified_flag=True):
    return CollectedItem(
        source="tencent", store_item_id="1", name="T", version_claimed="1.9.0.1",
        raw_metadata={"detail_verified": True} if verified_flag else {},
    )


def test_first_reveal_detected() -> None:
    assert _first_build_reveal(_item(), _listing(detail_verified_at=None))


def test_never_verified_without_flag_is_not_reveal() -> None:
    # No detail_verified flag in raw metadata (e.g. list-page payload)
    assert not _first_build_reveal(_item(verified_flag=False), _listing(detail_verified_at=None))


def test_already_build_verified_is_not_first_reveal() -> None:
    assert not _first_build_reveal(_item(), _listing(detail_verified_at="2026-01-01"))


def test_no_stored_version_is_not_reveal() -> None:
    # First-ever version observation for a listing without version is handled
    # by the old_version None rule, not the reveal guard.
    assert not _first_build_reveal(_item(), _listing(version=None))
