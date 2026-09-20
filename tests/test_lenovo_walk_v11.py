"""Lenovo walk hardening (v11): manifest truncation + deep-pagination clamp.

Two silent-loss paths the walk used to report as completed:
- class_list returning more categories than the walk cap: the extra classes
  were dropped whole while categories_completed still matched the walked
  subset, so completed stayed True with no signal;
- a server-side clamp on deep pages: the store re-serves the same tail batch
  for every skip, so the old skip-based completion declared categories done
  while their tail rows were never fetched.

Both must interrupt the walk with an explicit reason and a failed_pages
entry; healthy walks must keep the exact page count the old skip cursor
produced.
"""
from __future__ import annotations

import json

from app.collectors.lenovo import LenovoCollector, STALLED_PAGES_STOP
from app.config import Settings


def _app_row(sid: str, name: str) -> dict:
    return {
        "softID": sid,
        "softName": name,
        "score": "0",
        "logoFile": f"https://cd/icon/{sid}.png",
        "downloadCount": "x",
    }


class _FakeResponse:
    def __init__(self, payload: dict) -> None:
        self._payload = payload
        self.content = json.dumps(payload).encode("utf-8")
        self.status_code = 200
        self.headers = {"content-type": "application/json"}
        self.url = "https://lestore.lenovo.com/api/webstorecontents/x"

    def json(self) -> dict:
        return self._payload


class _ScriptedCollector(LenovoCollector):
    """Offline collector extending the v1 _ScriptedCollector pattern with a
    parameterizable class_list manifest and a `serve_fixed` lane that ignores
    `skip` and re-serves one fixed id batch — the store-side deep-pagination
    clamp, reproduced exactly."""

    def __init__(
        self,
        *,
        catalog: dict[str, int],
        class_list_rows: list[dict] | None = None,
        serve_fixed: dict[str, list[str]] | None = None,
        page_size: int = 35,
        max_categories: int = 64,
        max_catalog_pages: int = 2000,
        budget: int = 200,
    ) -> None:
        # Explicit caps (not .env-dependent) so the truncation cases pin the
        # exact max_categories boundary the walk is supposed to honour.
        super().__init__(
            settings=Settings(
                lenovo_request_delay_seconds=0.0,
                lenovo_page_size=page_size,
                lenovo_detail_budget=budget,
                lenovo_max_categories=max_categories,
                lenovo_max_catalog_pages=max_catalog_pages,
            )
        )
        self._class_list_rows = class_list_rows or [{"classId": "1", "className": "聊天社交", "tags": []}]
        self._catalog = catalog
        self._serve_fixed = dict(serve_fixed or {})
        self.calls: list[tuple[str, dict]] = []

    async def _api(self, path: str, body: dict) -> object:
        self.calls.append((path, body))
        if path == "class/class_list":
            return _FakeResponse({"status": 0, "data": self._class_list_rows})
        if path == "page/contents":
            return _FakeResponse({"status": 0, "data": [{"pageType": "webHomepage", "dataList": []}]})
        if path == "class/class_apps_list":
            marker = f"class#{body['id']}"
            count = self._catalog.get(marker, 0)
            fixed = self._serve_fixed.get(marker)
            if fixed is not None:
                # Clamp simulation: identical rows on every skip.
                rows = [_app_row(sid, f"app#{sid}") for sid in fixed]
            else:
                skip, limit = body["skip"], body["limit"]
                rows = [
                    _app_row(f"{body['id']}-{skip + i}", f"app#{body['id']}-{skip + i}")
                    for i in range(min(limit, max(0, count - skip)))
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


def _app_calls(collector: _ScriptedCollector) -> list[dict]:
    return [body for path, body in collector.calls if path == "class/class_apps_list"]


async def test_clamped_deep_pagination_marks_walk_incomplete() -> None:
    # count=1000 but the store re-serves the same 35 ids for every skip.
    fixed = [f"1-{i}" for i in range(35)]
    collector = _ScriptedCollector(catalog={"class#1": 1000}, serve_fixed={"class#1": fixed}, page_size=35)
    items = [item async for item in collector.collect_iter()]
    assert collector.walk_report["completed"] is False
    assert collector.walk_report["interrupted_reason"] == "deep_pagination_clamped"
    assert any(
        fp.startswith("category#1 pagination stalled (count=1000, unique=35)")
        for fp in collector.walk_report["failed_pages"]
    )
    # One progressing page + STALLED_PAGES_STOP identical pages, then the
    # category is cut: under skip semantics this would have paged on to
    # skip>=1000 (29 calls) with completed=True.
    assert len(_app_calls(collector)) == 1 + STALLED_PAGES_STOP
    # The fetched prefix is still usable.
    assert {item.store_item_id for item in items} == set(fixed)


async def test_healthy_walk_keeps_skip_equivalent_page_count() -> None:
    collector = _ScriptedCollector(catalog={"class#1": 224}, page_size=100)
    items = [item async for item in collector.collect_iter()]
    assert collector.walk_report["completed"] is True
    assert collector.walk_report["interrupted_reason"] is None
    assert collector.walk_report["failed_pages"] == []
    # ceil(224/100) = 3 pages under the old skip cursor; unique-id coverage
    # must stop at exactly the same point when every page brings new ids.
    assert len(_app_calls(collector)) == 3
    assert len(items) == 224


async def test_class_list_over_cap_reports_truncation_and_walks_subset() -> None:
    rows = [{"classId": str(i + 1), "className": f"分类{i + 1}", "tags": []} for i in range(70)]
    catalog = {f"class#{i + 1}": 1 for i in range(70)}
    collector = _ScriptedCollector(catalog=catalog, class_list_rows=rows)
    items = [item async for item in collector.collect_iter()]
    assert collector.walk_report["completed"] is False
    assert collector.walk_report["interrupted_reason"] == "category_list_truncated"
    assert any(
        fp.startswith("class_list truncated: 70 returned, walking first 64")
        for fp in collector.walk_report["failed_pages"]
    )
    # The walk covers only the first 64 classes and reports that subset —
    # which is exactly why the truncation must surface via interrupted_reason.
    assert collector.walk_report["categories"] == 64
    assert collector.walk_report["categories_completed"] == 64
    walked = {body["id"] for body in _app_calls(collector)}
    assert walked == {str(i + 1) for i in range(64)}
    assert len(items) == 64


async def test_class_list_at_cap_walks_complete() -> None:
    rows = [{"classId": str(i + 1), "className": f"分类{i + 1}", "tags": []} for i in range(64)]
    catalog = {f"class#{i + 1}": 1 for i in range(64)}
    collector = _ScriptedCollector(catalog=catalog, class_list_rows=rows)
    items = [item async for item in collector.collect_iter()]
    assert collector.walk_report["completed"] is True
    assert collector.walk_report["interrupted_reason"] is None
    assert collector.walk_report["failed_pages"] == []
    assert collector.walk_report["categories_completed"] == 64
    assert len(items) == 64
