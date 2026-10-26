# 热车道后台化回归（v11）。
#
# 背景：热车道此前在调度主循环里顺序 await 三个源（各至多 ~300 条 detail，
# 分钟级），期间到期的全量爬与 watch 启动被整体推迟；watch 车道早已后台化，
# hot 没有。本文件钉住三件事：
# ① 后台化后主循环不被热任务阻塞（三源热任务挂起期间，到期的 run_collector
#   仍被调用、watch 照常启动），且跨车道并发峰值 == recheck_lane_concurrency；
# ② hot_running 单源防抖：调度周期到点时未完成的源不重复启动（假时钟快进
#   多个周期验证）；
# ③ hot_recheck_background=False 时行为回到顺序 await：第一个源挂起期间
#   run_collector 不被调用、并发峰值 1（严格串行），即一键回退开关。
#
# 手法：monkeypatch app.scheduler 的模块级符号（get_settings / init_db /
# recheck_hot_source / recheck_watch_source / run_collector /
# heartbeat_context），全部离线。asyncio.sleep 被换成"让出一次事件循环"的
# 版本，让 while True 循环全速空转而不真等 15s；② 用可推进的假时钟（真实
# 单调时间 + offset；loop.call_later 的定时器与 _run_once 同源读 loop.time，
# 真实时间照常流动，因此测试自身的等待不受影响）。
from __future__ import annotations

import asyncio
import contextlib
import time
from types import SimpleNamespace

import pytest

import app.scheduler as scheduler_module
from app.config import Settings


async def test_busy_lanes_retry_after_release_without_waiting_full_interval(fast_loop, monkeypatch):
    settings = Settings(_env_file=None, qihoo360_enabled=False, lenovo_enabled=False,
                        tencent_hot_recheck_minutes=60, watch_recheck_minutes=120)
    probe = LaneProbe(hot_block=set())
    wire(monkeypatch, probe, settings)
    calls = {"hot": 0, "watch": 0}
    blocked = True

    async def hot(source, settings=None):
        calls["hot"] += 1
        return {"checked": 0 if blocked else 1, "skipped": -4 if blocked else 0}

    async def watch(source, settings=None):
        calls["watch"] += 1
        return {"checked": 0 if blocked else 1, "skipped": -7 if blocked else 0}

    monkeypatch.setattr(scheduler_module, "recheck_hot_source", hot)
    monkeypatch.setattr(scheduler_module, "recheck_watch_source", watch)
    loop = asyncio.get_running_loop()
    clock = FakeClock(loop.time())
    monkeypatch.setattr(loop, "time", clock)
    async with running_scheduler():
        await wait_until(lambda: calls["hot"] == 1 and calls["watch"] == 1)
        blocked = False
        clock.advance(31)
        await wait_until(lambda: calls["hot"] == 2 and calls["watch"] == 2)
        clock.advance(31)
        await _REAL_SLEEP(0.1)
        assert calls == {"hot": 2, "watch": 2}

# fast_loop 覆盖全局 asyncio.sleep 之前捕获原函数，测试自身的等待仍用真睡。
_REAL_SLEEP = asyncio.sleep


class LaneProbe:
    """记录热/观察车道调用与并发峰值的假实现。

    hot_block 中的源会挂起在 gate 上（模拟 300 条 detail 的慢通过），其余
    立即返回；gate 打开后放行。watch 通道永远立即返回（noop）。
    """

    def __init__(self, hot_block: set[str]) -> None:
        self.gate = asyncio.Event()
        self.hot_block = hot_block
        self.hot_calls: list[str] = []
        self.watch_calls: list[str] = []
        self.collected: list[str] = []
        self.current = 0
        self.peak = 0

    async def hot(self, source: str) -> dict[str, int]:
        self.hot_calls.append(source)
        if source in self.hot_block:
            self.current += 1
            self.peak = max(self.peak, self.current)
            try:
                await self.gate.wait()
            finally:
                self.current -= 1
        return {"checked": 1, "changed": 0, "failed": 0, "skipped": 0}

    async def watch(self, source: str) -> dict[str, int]:
        self.watch_calls.append(source)
        return {"checked": 0, "changed": 0, "failed": 0, "skipped": 0}


class FakeClock:
    """真实单调时间 + 可手动推进的 offset：调度循环读到的是被快进的时钟，
    而 _REAL_SLEEP 依赖的 loop 定时器仍按真实时间到期（两者同源，自洽）。"""

    def __init__(self, start: float) -> None:
        self.base = time.monotonic()
        self.offset = start - self.base

    def advance(self, seconds: float) -> None:
        self.offset += seconds

    def __call__(self) -> float:
        return time.monotonic() + self.offset


def wire(monkeypatch, probe: LaneProbe, settings: Settings) -> None:
    """把 scheduler_loop 的全部外部依赖指到测试替身。"""

    async def fake_init_db() -> None:
        return None

    async def fake_hot(source, settings=None):
        return await probe.hot(source)

    async def fake_watch(source, settings=None):
        return await probe.watch(source)

    async def fake_run_collector(source):
        probe.collected.append(source)
        # _run_source 读 status.value / fetched_count / new_count / changed_count
        # / error_count，回一个形状兼容的假 CrawlRun。
        return SimpleNamespace(
            status=SimpleNamespace(value="completed"),
            fetched_count=0,
            new_count=0,
            changed_count=0,
            error_count=0,
        )

    @contextlib.asynccontextmanager
    async def fake_heartbeat(*args, **kwargs):
        yield

    monkeypatch.setattr(scheduler_module, "get_settings", lambda: settings)
    monkeypatch.setattr(scheduler_module, "init_db", fake_init_db)
    monkeypatch.setattr(scheduler_module, "recheck_hot_source", fake_hot)
    monkeypatch.setattr(scheduler_module, "recheck_watch_source", fake_watch)
    monkeypatch.setattr(scheduler_module, "run_collector", fake_run_collector)
    monkeypatch.setattr(scheduler_module, "heartbeat_context", fake_heartbeat)


@pytest.fixture
def fast_loop(monkeypatch):
    """把 asyncio.sleep 换成'让出一次循环'：调度循环的 15s 轮询变成全速
    空转，测试用真实 sleep 等条件即可，不必等真实周期。"""

    async def yield_once(_delay: float) -> None:
        await _REAL_SLEEP(0)

    monkeypatch.setattr(asyncio, "sleep", yield_once)


@contextlib.asynccontextmanager
async def running_scheduler():
    task = asyncio.create_task(scheduler_module.scheduler_loop())
    try:
        yield task
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def wait_until(predicate, timeout: float = 5.0) -> None:
    waited = 0.0
    while not predicate():
        await _REAL_SLEEP(0.02)
        waited += 0.02
        if waited > timeout:
            raise AssertionError("condition not met within timeout")


async def test_zero_watch_interval_really_disables_watch(fast_loop, monkeypatch):
    settings = Settings(_env_file=None, watch_recheck_minutes=0)
    probe = LaneProbe(hot_block=set())
    wire(monkeypatch, probe, settings)
    async with running_scheduler():
        await wait_until(lambda: len(probe.collected) == 3 and len(probe.hot_calls) == 3)
        await _REAL_SLEEP(0.05)
        assert probe.watch_calls == []


async def test_short_watch_period_staggers_all_sources_within_first_period(fast_loop, monkeypatch):
    settings = Settings(_env_file=None, watch_recheck_minutes=1)
    probe = LaneProbe(hot_block=set())
    wire(monkeypatch, probe, settings)
    loop = asyncio.get_running_loop()
    clock = FakeClock(loop.time())
    monkeypatch.setattr(loop, "time", clock)
    async with running_scheduler():
        await wait_until(lambda: "tencent" in probe.watch_calls)
        assert "qihoo360" not in probe.watch_calls and "lenovo" not in probe.watch_calls
        clock.advance(46)
        await wait_until(lambda: "qihoo360" in probe.watch_calls and "lenovo" in probe.watch_calls)
        assert probe.watch_calls.count("tencent") == 1


async def test_watch_cadence_does_not_add_pass_duration_to_period(fast_loop, monkeypatch):
    settings = Settings(_env_file=None, watch_recheck_minutes=1, qihoo360_enabled=False, lenovo_enabled=False)
    probe = LaneProbe(hot_block=set())
    wire(monkeypatch, probe, settings)
    loop = asyncio.get_running_loop()
    clock = FakeClock(loop.time())
    monkeypatch.setattr(loop, "time", clock)
    gate = asyncio.Event()
    calls = []

    async def slow_watch(source, settings=None):
        calls.append(source)
        if len(calls) == 1:
            await gate.wait()
        return {"checked": 1, "skipped": 0}

    monkeypatch.setattr(scheduler_module, "recheck_watch_source", slow_watch)
    async with running_scheduler():
        await wait_until(lambda: len(calls) == 1)
        clock.advance(90)
        await _REAL_SLEEP(0.03)
        assert len(calls) == 1  # No overlapping pass even after its period.
        gate.set()
        await _REAL_SLEEP(0.03)
        clock.advance(6)  # Wake the scheduler's five-second poll after completion.
        await wait_until(lambda: len(calls) == 2)
        await _REAL_SLEEP(0.03)
        assert len(calls) == 2  # The next normal period still applies.


# ---------------------------------------------------------------------------
# ① 正例：三源热任务全部挂起期间，主循环继续跑全量爬与 watch；并发受闸门限制
# ---------------------------------------------------------------------------


async def test_background_hot_lane_does_not_block_loop(fast_loop, monkeypatch) -> None:
    settings = Settings(_env_file=None)  # hot_recheck_background=True、并发闸门=3
    probe = LaneProbe(hot_block={"tencent", "qihoo360", "lenovo"})
    wire(monkeypatch, probe, settings)
    async with running_scheduler():
        # 三个热任务都挂起在 gate 上：证明它们是并发后台任务而非顺序 await。
        await wait_until(lambda: probe.current == 3)
        # 主循环不被阻塞：到期全量爬（3 个 active 源）在热任务挂起期间照常被调度。
        assert len(probe.collected) == 3
        assert probe.peak <= settings.recheck_lane_concurrency
        assert probe.peak == 3
        probe.gate.set()
        # 热任务排空；等槽位释放后 watch（tencent 首轮即到期）也启动。
        await wait_until(lambda: probe.current == 0 and "tencent" in probe.watch_calls)
        # 周期在触发时即 +interval，窗口内不重复触发。
        assert probe.hot_calls.count("tencent") == 1
        assert probe.hot_calls.count("qihoo360") == 1
        assert probe.hot_calls.count("lenovo") == 1


# ---------------------------------------------------------------------------
# ② 反例：同一源首个热任务未完成时，周期到点也不重复启动（hot_running 防抖）
# ---------------------------------------------------------------------------


async def test_hot_running_debounces_same_source(fast_loop, monkeypatch) -> None:
    # 热周期取 10min 下限：假时钟每快进 700s 必跨过一次周期到点。
    settings = Settings(_env_file=None, tencent_hot_recheck_minutes=10)
    probe = LaneProbe(hot_block={"tencent"})  # 只有 tencent 挂起不完成
    wire(monkeypatch, probe, settings)
    loop = asyncio.get_running_loop()
    clock = FakeClock(loop.time())
    monkeypatch.setattr(loop, "time", clock)
    async with running_scheduler():
        await wait_until(lambda: probe.current == 1 and "tencent" in probe.hot_calls)
        # 快进一个热周期（tencent_hot_recheck_minutes 下限 10min）：tencent
        # 未完成 → 不得重复启动；其余两源不受牵连，正常重跑。
        clock.advance(700.0)
        await wait_until(lambda: probe.hot_calls.count("qihoo360") >= 2)
        assert probe.hot_calls.count("tencent") == 1
        # 再快进一个周期，防抖依旧。
        clock.advance(700.0)
        await wait_until(lambda: probe.hot_calls.count("qihoo360") >= 3)
        assert probe.hot_calls.count("tencent") == 1
        probe.gate.set()
        await wait_until(lambda: probe.current == 0)


# ---------------------------------------------------------------------------
# ③ 反例：hot_recheck_background=False → 行为回到顺序 await（阻塞主循环）
# ---------------------------------------------------------------------------


async def test_legacy_inline_mode_still_blocks_loop(fast_loop, monkeypatch) -> None:
    settings = Settings(
        _env_file=None,
        hot_recheck_background=False,
        # 独立调度默认把全量爬后台化，会淹没本测试钉住的旧行为；这里显式
        # 关掉，钉的是"顺序 await 热车道阻塞主循环"这一回退开关的组合。
        collector_independent_schedule=False,
    )
    probe = LaneProbe(hot_block={"tencent", "qihoo360", "lenovo"})
    wire(monkeypatch, probe, settings)
    async with running_scheduler():
        await wait_until(lambda: probe.current == 1)
        # 顺序 await：第一个源未返回，后续源不可能被启动。
        assert probe.hot_calls == ["tencent"]
        for _ in range(5):
            await _REAL_SLEEP(0.02)
        # 主循环被热车道阻塞：到期全量爬与 watch 都没动。
        assert probe.collected == []
        assert probe.watch_calls == []
        probe.gate.set()
        # 顺序排空后主循环恢复，全量爬照常执行。
        await wait_until(lambda: len(probe.collected) == 3)
        assert probe.hot_calls == ["tencent", "qihoo360", "lenovo"]
        assert probe.peak == 1  # 全程严格串行
        await wait_until(lambda: probe.current == 0 and "tencent" in probe.watch_calls)
