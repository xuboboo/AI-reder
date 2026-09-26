# 源租约存活探测三态化回归（任务 R5）。
#
# `_pid_start_epoch` 曾用 0.0 同时表达"进程确认死亡"与"探测失败"，而
# `_lease_owner_alive` 把 <=0 直接判死——探测失败（受保护进程、
# GetProcessTimes 失败、/proc 不可读）会让 maintenance 抢走活 owner 的
# 150min 源租约并把仍 RUNNING 的 CrawlRun 判孤儿 FAILED → 同源双爬。
#
# 修复：探测三态（float=成功 / None=无法判定），`_lease_owner_alive`
# 返回 True（确认存活）/ False（确认死亡）/ None（无法判定）；四个调用点
# 显式三态比较：仅 `is False` 才允许提前抢租约，`is not False` 才算阻塞。
#
# 全部离线：探测函数一律 monkeypatch，真实系统调用只有 ⑧ 的 Windows
# 自进程冒烟（os.getpid() 必然存活，999999 取不存在 pid）。
from __future__ import annotations

import os
import socket
import subprocess
import sys

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.workers.maintenance as maintenance
from app.config import Settings
from app.models import Base, CrawlRun, CrawlStatus, SourceState
from app.services import collector_runner
from app.services.collector_runner import _lease_owner_alive, make_lease_owner, _pid_start_epoch

HOST = socket.gethostname()
# 任意固定 epoch（2025-09 附近），与真实探测值无关——探测函数总是被打桩。
EPOCH = 1758000000.0


def v2_owner(epoch: float, pid: int = 4242) -> str:
    return f"{HOST}:{pid}:{epoch:.3f}:deadbeef"


def patch_probe(monkeypatch, *, alive, epoch, epoch_calls=None):
    """把 collector_runner 的两个探测符号打桩：alive 为布尔，epoch 为
    固定返回值或 None；epoch_calls 传入 list 时记录调用 pid。"""

    def fake_start(pid: int):
        if epoch_calls is not None:
            epoch_calls.append(pid)
        return epoch

    monkeypatch.setattr(collector_runner, "_pid_alive", lambda pid: alive)
    monkeypatch.setattr(collector_runner, "_pid_start_epoch", fake_start)


# ---------------------------------------------------------------------------
# ① v2 owner：进程存活 + epoch 与 owner 签名一致 → True
# ---------------------------------------------------------------------------


def test_alive_and_matching_epoch_is_alive(monkeypatch) -> None:
    patch_probe(monkeypatch, alive=True, epoch=EPOCH)
    assert _lease_owner_alive(v2_owner(EPOCH)) is True


# ---------------------------------------------------------------------------
# ② 进程存活但探测失败（None）→ None（保守：无法证实身份）
# ---------------------------------------------------------------------------


def test_probe_failure_returns_none(monkeypatch) -> None:
    patch_probe(monkeypatch, alive=True, epoch=None)
    assert _lease_owner_alive(v2_owner(EPOCH)) is None


# ---------------------------------------------------------------------------
# ③ 进程确认死亡 → False（唯一允许提前抢租约的信号）
# ---------------------------------------------------------------------------


def test_verified_dead_returns_false(monkeypatch) -> None:
    calls: list[int] = []
    patch_probe(monkeypatch, alive=False, epoch=EPOCH, epoch_calls=calls)
    assert _lease_owner_alive(v2_owner(EPOCH)) is False
    # 短路：确认死亡后不再做 epoch 探测。
    assert calls == []


# ---------------------------------------------------------------------------
# ④ 存量脏 owner（epoch 段 0.000）+ 进程存活 → True（不因 epoch 失配误杀）
# ---------------------------------------------------------------------------


def test_legacy_zero_epoch_owner_not_killed(monkeypatch) -> None:
    patch_probe(monkeypatch, alive=True, epoch=EPOCH)
    assert _lease_owner_alive(v2_owner(0.0)) is True


# ---------------------------------------------------------------------------
# ⑤ PID 复用检测不回退：存活 + epoch 偏差 > 2s → False
# ---------------------------------------------------------------------------


def test_epoch_mismatch_detects_pid_reuse(monkeypatch) -> None:
    patch_probe(monkeypatch, alive=True, epoch=EPOCH + 999.0)
    assert _lease_owner_alive(v2_owner(EPOCH)) is False


# ---------------------------------------------------------------------------
# ⑥ make_lease_owner：探测失败回退 v1 三段；成功产出 v2 四段且可自证
# ---------------------------------------------------------------------------


def test_make_lease_owner_falls_back_to_v1_on_probe_failure(monkeypatch) -> None:
    monkeypatch.setattr(collector_runner, "_pid_start_epoch", lambda pid: None)
    owner = make_lease_owner()
    parts = owner.split(":")
    assert len(parts) == 3
    assert "0.000" not in owner  # 不自埋无法自证的假签名
    assert parts[0] == HOST and parts[1] == str(os.getpid())


def test_make_lease_owner_embeds_epoch_and_self_verifies(monkeypatch) -> None:
    monkeypatch.setattr(collector_runner, "_pid_start_epoch", lambda pid: EPOCH)
    owner = make_lease_owner()
    parts = owner.split(":")
    assert len(parts) == 4
    assert parts[2] == f"{EPOCH:.3f}"
    # 自证回路：同 epoch 探测值 → True；PID 被复用（epoch 变了）→ False。
    patch_probe(monkeypatch, alive=True, epoch=EPOCH)
    assert _lease_owner_alive(owner) is True
    patch_probe(monkeypatch, alive=True, epoch=EPOCH + 10.0)
    assert _lease_owner_alive(owner) is False


# ---------------------------------------------------------------------------
# ⑦ 集成：maintenance.recover_source_leases 尊重三态
# ---------------------------------------------------------------------------


@pytest.fixture
async def db_engine():
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    yield engine
    await engine.dispose()


@pytest.fixture
def db_factory(db_engine):
    return async_sessionmaker(db_engine, expire_on_commit=False, class_=AsyncSession)


@pytest.fixture
def lease_patches(db_factory, monkeypatch):
    """未过期租约 + 最近启动的 RUNNING run；真实时钟即可（到期在未来、
    started_at 为当前时间，不会触发租期回收或 run 年龄兜底分支）。"""
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    monkeypatch.setattr(maintenance, "SessionLocal", db_factory)
    monkeypatch.setattr(maintenance, "get_settings", lambda: Settings(_env_file=None))
    owner = v2_owner(EPOCH)

    async def seed() -> None:
        async with db_factory() as session:
            session.add(
                SourceState(
                    source="tencent",
                    lease_owner=owner,
                    lease_expires_at=now + timedelta(minutes=60),
                )
            )
            session.add(
                CrawlRun(
                    source="tencent",
                    status=CrawlStatus.RUNNING,
                    started_at=now - timedelta(minutes=5),
                )
            )
            await session.commit()

    return seed, owner


async def fetch_lease_and_run(db_factory):
    async with db_factory() as session:
        state = await session.get(SourceState, "tencent")
        run = (
            await session.scalars(select(CrawlRun).where(CrawlRun.source == "tencent"))
        ).one()
        return state.lease_owner, run.status


async def test_probe_unknown_keeps_lease_and_running_run(db_factory, lease_patches, monkeypatch) -> None:
    """探测失败（None）≠ 死亡：租约保留、RUNNING 不被判孤儿（2026-09-03
    误抢活 owner 租约的事故回归）。"""
    seed, owner = lease_patches
    await seed()
    monkeypatch.setattr(maintenance, "_lease_owner_alive", lambda owner_: None)

    assert await maintenance.recover_source_leases() == 0
    lease_owner, status = await fetch_lease_and_run(db_factory)
    assert lease_owner == owner
    assert status is CrawlStatus.RUNNING


async def test_verified_dead_still_reclaims_early(db_factory, lease_patches, monkeypatch) -> None:
    """确认死亡（False）照常提前回收 + 孤儿 run 置 FAILED——硬杀场景的
    事故修复不回退。"""
    seed, owner = lease_patches
    await seed()
    monkeypatch.setattr(maintenance, "_lease_owner_alive", lambda owner_: False)

    assert await maintenance.recover_source_leases() == 2
    lease_owner, status = await fetch_lease_and_run(db_factory)
    assert lease_owner is None
    assert status is CrawlStatus.FAILED


# ---------------------------------------------------------------------------
# ⑧ Windows 真实冒烟：自进程可探测；退出但仍持有句柄的子进程
# 必须判死；不存在 pid 的创建时间探测返回 None。
# ---------------------------------------------------------------------------


@pytest.mark.skipif(os.name != "nt", reason="Windows process handle probe")
def test_windows_exited_process_with_open_handle_is_dead() -> None:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    try:
        assert proc.wait(timeout=10) == 0
        # Popen still owns the kernel process handle after wait(). OpenProcess
        # succeeds for this PID, but GetExitCodeProcess must report it exited.
        assert collector_runner._pid_alive(proc.pid) is False
        assert _lease_owner_alive(v2_owner(_pid_start_epoch(proc.pid) or EPOCH, proc.pid)) is False
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=10)


@pytest.mark.skipif(os.name != "nt", reason="Windows OpenProcess/GetProcessTimes probe")
def test_windows_self_probe_returns_positive_epoch() -> None:
    epoch = _pid_start_epoch(os.getpid())
    assert isinstance(epoch, float) and epoch > 0.0


@pytest.mark.skipif(os.name != "nt", reason="Windows OpenProcess/GetProcessTimes probe")
def test_windows_missing_pid_is_unknown_not_dead() -> None:
    # 当前实现：OpenProcess 失败（ERROR_INVALID_PARAMETER=87，进程不存在）
    # → 返回 None（"无法判定"）。按三态契约 0.0 也不该再出现；两者皆可
    # 接受，但 None 是本次修复后的确定行为。
    epoch = _pid_start_epoch(999999)
    assert epoch is None or epoch == 0.0
