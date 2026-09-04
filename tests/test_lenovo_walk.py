"""Lenovo full-coverage walk + enrichment budget (v1).

The catalog walk must page every class to its own reported count, must not
truncate on store-side empty tails without reporting a partial walk, and must
enrich genuinely new ids without budget capping (same discipline as the
qihoo360 collector: the budget only trims the known-id poll rotation).
"""
from __future__ import annotations

import json

import pytest

from app.collectors.base import SourceHTTPError
from app.collectors.lenovo import LenovoCollector
from app.config import Settings


def _app_row(sid: str, name: str, version: str | None = None) -> dict:
    row = {"softID": sid, "softName": name, "score": "0", "logoFile": f"https://cd/icon/{sid}.png", "downloadCount": "x"}
    if version:
        row["bizInfo"] = json.dumps({"version": version})
    return row


class _FakeResponse:
    def __init__(self, payload: dict) -> None:
        self._payload = payload
        self.content = json.dumps(payload).encode("utf-8")
        self.status_code = 200
        self.headers = {"content-type": "application/json"}
        self.url = "https://lestore.lenovo.com/api/webstorecontents/x"

    def json(self) -> dict:
        return self._payload

    def text(self) -> str:
        return self.content.decode("utf-8")


class _ScriptedCollector(LenovoCollector):
    """Offline collector whose _api() is scripted: a real class walk that
    observes the exact skip sequence the store would produce."""

    def __init__(self, *, catalog: dict, page_size: int = 35, budget: int = 200, fail_once: set[str] | None = None, serve: dict | None = None) -> None:
        super().__init__(settings=Settings(lenovo_request_delay_seconds=0.0, lenovo_page_size=page_size, lenovo_detail_budget=budget))
        self._catalog = catalog
        self._fail_once = set(fail_once or ())
        self._serve = dict(serve or {})
        self.calls: list[tuple[str, dict]] = []
        self._row = _app_row

    async def _api(self, path: str, body: dict) -> object:
        self.calls.append((path, body))
        if path == "class/class_list":
            return _FakeResponse({"status": 0, "data": [{"classId": "1", "className": "聊天社交", "tags": []}]})
        if path == "page/contents":
            return _FakeResponse({"status": 0, "data": [{"pageType": "webHomepage", "dataList": []}]})
        if path == "class/class_apps_list":
            marker = f"class#{body['id']}"
            if marker in self._fail_once:
                self._fail_once.discard(marker)
                raise SourceHTTPError("source server error: HTTP 500", kind="server_error", url=marker, status_code=500)
            skip, limit, count = body["skip"], body["limit"], self._catalog.get(marker, 0)
            served = self._serve.get(marker, count)
            rows = [
                self._row(f"{body['id']}-{skip + i}", f"app#{body['id']}-{skip + i}")
                for i in range(min(limit, max(0, served - skip)))
            ]
            return _FakeResponse({"status": 0, "data": {"count": count, "apps": rows}})
        if path == "app/details":
            sid = body["softId"]
            page, _, seq = sid.partition("-")
            return _FakeResponse({
                "status": 0,
                "data": {
                    "softID": sid,
                    "softName": f"app#{page}-{seq}",
                    "version": f"1.{seq}",
                    "logoFile": f"https://cd/icon/{sid}.png",
                    "createTime": "2026-01-02 03:04:05",
                },
            })
        raise AssertionError(f"unexpected API path {path}")


async def test_full_catalog_walk_reports_completed() -> None:
    collector = _ScriptedCollector(catalog={"class#1": 224}, page_size=100)
    items = [item async for item in collector.collect_iter()]
    assert collector.walk_report["completed"] is True
    assert collector.walk_report["categories_completed"] == 1
    assert collector.walk_report["gaps" if "gaps" in collector.walk_report else "interrupted_reason"] in (None, [])
    assert collector.walk_report["pages"] >= 3  # class_list + 3 app pages
    assert len(items) == 224
    # Every new id was detail-enriched in the same run: precise versions.
    assert all(item.version_claimed.startswith("1.") and item.icon_url for item in items)


async def test_store_reported_more_rows_than_served_marks_partial() -> None:
    collector = _ScriptedCollector(catalog={"class#1": 1000}, serve={"class#1": 30})
    items = [item async for item in collector.collect_iter()]
    assert collector.walk_report["completed"] is False
    assert collector.walk_report["interrupted_reason"] in ("category_truncated", "list_api_failed")
    # the fetched prefix is still usable
    assert len(items) > 0


async def test_unknown_ids_ignore_the_budget() -> None:
    collector = _ScriptedCollector(catalog={"class#1": 90}, page_size=30, budget=10)
    items = [item async for item in collector.collect_iter()]
    # every row new -> every row enriched even though budget=10
    assert len(items) == 90
    assert all((i.raw_metadata or {}).get("detail_verified") for i in items)


async def test_poll_rotation_keeps_priority_when_trimming() -> None:
    collector = _ScriptedCollector(catalog={"class#1": 60}, page_size=60, budget=50)
    known = {f"1-{i}" for i in range(20)}  # 1-0..1-19
    collector.known_ids = known
    # runner would hand poll_ids in priority order [1-59 down to 1-20];
    # the collector must keep the top-priority slice when trimming to budget.
    collector.poll_ids = [f"1-{i}" for i in range(59, 19, -1)]
    collector.poll_rank = {sid: rank for rank, sid in enumerate(collector.poll_ids)}
    items = [item async for item in collector.collect_iter()]
    verified = {i.store_item_id for i in items if (i.raw_metadata or {}).get("detail_verified")}
    new_ids = {f"1-{i}" for i in range(20, 60)}  # 40 genuinely new ids
    # new ids always enrich; budget 50 leaves poll_cap 10 for known ids and
    # the poll must pick the highest-priority 10 (rank order = 1-59..1-50).
    top_poll = {f"1-{i}" for i in range(50, 60)}
    assert verified == new_ids | top_poll


async def test_list_api_failure_marks_walk_incomplete() -> None:
    collector = _ScriptedCollector(catalog={"class#1": 5}, fail_once={"class#1"})
    items = [item async for item in collector.collect_iter()]
    assert collector.walk_report["completed"] is False
    assert collector.walk_report["failed_pages"]
