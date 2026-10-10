# triggered-confirm 热修回归（v12，审计 D22）。
#
# 背景：strict 版本判定（7e94b8c）的 _confirm_detail_version 使用了未导入
# 的 urlparse → 腾讯列表粗粒度版本变化触发确认抓取时必抛 NameError，每轮
# 数千条 item 记为错误（实测 6,071/8,921/10,945 递增）。修复：补 import；
# 并为 confirm 直连抓取加每轮预算（confirm_client._confirm_budget），耗尽
# 回退列表值，防止修复后数千次无节奏抓取打挂源站。
from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.services.collector_runner import _confirm_detail_version


class _FakeClient:
    def __init__(self, budget):
        if budget is not None:
            self._confirm_budget = budget
        self.calls = 0

    async def get(self, url):
        self.calls += 1
        return SimpleNamespace(status_code=200, content=b"<html>" + b"x" * 600 + b"</html>", text="<html>版本 9.9.9.9 详细介绍</html>", url=url)


class _FakeCollector:
    def parse_detail_page(self, text, url, base):
        base.version_claimed = "9.9.9.9"
        return base


def _listing(url="https://pc.qq.com/detail/1/detail_42.html"):
    return SimpleNamespace(detail_url=url, source="tencent", store_item_id="42",
                           name="测试", version_claimed="1.0.0")


@pytest.mark.asyncio
async def test_confirm_resolves_qq_com_url_without_name_error():
    """D22 回归：urlparse 已导入，qq.com 详情 URL 正常解析出确认版本。"""
    client = _FakeClient(budget=None)
    confirmed = await _confirm_detail_version(client, _FakeCollector(), _listing())
    assert confirmed == "9.9.9.9"
    assert client.calls == 1


@pytest.mark.asyncio
async def test_confirm_rejects_non_qq_host():
    client = _FakeClient(budget=None)
    confirmed = await _confirm_detail_version(
        client, _FakeCollector(), _listing(url="https://evil.example.com/detail_42.html")
    )
    assert confirmed is None
    assert client.calls == 0


@pytest.mark.asyncio
async def test_confirm_budget_exhausted_falls_back_to_list_value():
    client = _FakeClient(budget=1)
    listing = _listing()
    first = await _confirm_detail_version(client, _FakeCollector(), listing)
    assert first == "9.9.9.9"  # 预算内：抓取成功
    second = await _confirm_detail_version(client, _FakeCollector(), listing)
    assert second is None  # 预算耗尽：回退列表值，不再抓取
    assert client.calls == 1
