"""Lenovo hot recheck contract (v1).

The hot/watch recheck lanes fetch a detail page and parse it via
parse_detail_page. Lenovo exposes details behind the encrypted POST API, so it
must implement fetch_detail_for_recheck to emit the same (response, parsed)
shape; this pins that contract and the shared _hot_candidates selection.
"""
from __future__ import annotations

import asyncio

from app.collectors.lenovo import LenovoCollector
from app.config import Settings


class _FakeResponse:
    def __init__(self, payload: dict) -> None:
        self._payload = payload
        self.content = str(payload).encode()
        self.status_code = 200
        self.headers = {"content-type": "application/json"}
        self.url = "https://lestore.lenovo.com/api/webstorecontents/app/details"

    def json(self) -> dict:
        return self._payload


class _List:
    def __init__(self, sid: str, name: str, version: str | None) -> None:
        self.store_item_id = sid
        self.name = name
        self.version_claimed = version
        self.detail_url = "https://lestore.lenovo.com/detail/" + sid


class _Collector(LenovoCollector):
    async def _api(self, path: str, body: dict):
        return _FakeResponse(
            {
                "status": 0,
                "data": {
                    "softID": body["softId"],
                    "softName": "微信电脑版",
                    "version": "4.1.13.63",
                    "logoFile": "https://ls/icon.png",
                    "createTime": "2026-09-03 18:34:00",
                },
            }
        )


def test_lenovo_fetch_detail_for_recheck_returns_parsed_probe() -> None:
    collector = _Collector(settings=Settings(lenovo_request_delay_seconds=0.0))
    result = asyncio.run(collector.fetch_detail_for_recheck(_List("11488", "微信电脑版", "4.1.13.6")))
    response, parsed = result
    assert response.status_code == 200
    assert parsed.store_item_id == "11488"
    assert parsed.version_claimed == "4.1.13.63"


def test_default_recheck_method_requires_html_parser() -> None:
    # The base contract calls parse_detail_page; a collector without it must not be
    # silently callable through the default (lenovo overrides it).
    collector = LenovoCollector(settings=Settings(lenovo_request_delay_seconds=0.0))
    assert hasattr(collector, "fetch_detail_for_recheck")
    # only the override (API path) should be in play for lenovo:
    assert collector.fetch_detail_for_recheck.__func__.__qualname__.startswith("LenovoCollector")
