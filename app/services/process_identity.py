"""Lightweight process and source-lease identity probes; no database or collectors."""
from __future__ import annotations

import os
import socket
import uuid

def _pid_alive(pid: int) -> bool:
    if os.name == "nt":
        # OpenProcess can succeed for an exited process while another handle
        # keeps its process object around. Check the exit code too, otherwise a
        # dead scheduler retains the source lease until its full expiry.
        # os.kill(pid, 0) is unsafe on Windows (it terminates the process).
        import ctypes
        from ctypes import wintypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            # Access denied is inconclusive: don't reclaim a possibly live owner.
            return ctypes.get_last_error() != 87  # ERROR_INVALID_PARAMETER: PID absent
        try:
            exit_code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return True  # probe failed; preserve the lease
            return exit_code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _pid_start_epoch(pid: int) -> float | None:
    """Process creation time as unix epoch, or None when the probe cannot
    decide. Used to detect Windows PID reuse, which makes a plain OpenProcess
    liveness probe report dead collectors as alive.

    三态契约: float=探测成功; None=无法判定（OpenProcess/GetProcessTimes 失败、
    /proc 不可读）。绝不用 0.0 表达"探测失败"——曾经 0.0 同时表示"确认死亡"
    与"探测失败"，_lease_owner_alive 据此判死，让 maintenance 在探测失败时
    误抢活 owner 的 150min 源租约并把仍 RUNNING 的 CrawlRun 判孤儿（双爬）。
    """
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        # WinDLL(use_last_error=True) 而非 windll：ctypes.windll 共享全局
        # 函数表，GetLastError 读到的是"某个"先前调用的残留错误码；只有
        # use_last_error=True 的实例才通过 ctypes.get_last_error() 拿到本
        # 次 OpenProcess 的可靠错误码。
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetProcessTimes.argtypes = (wintypes.HANDLE,) + (ctypes.POINTER(wintypes.FILETIME),) * 4
        kernel32.GetProcessTimes.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            # 87 (ERROR_INVALID_PARAMETER) = 进程不存在。本函数只在
            # _pid_alive 确认存活后才被调用，该分支实际不可达；返回 None
            # 把"确认死亡"的裁决权留给调用方的 _pid_alive 复查。5
            # (ERROR_ACCESS_DENIED, 受保护进程) 及其他错误码同样是"无法
            # 判定"而非"死亡"——一律 None。
            return None
        try:
            creation = wintypes.FILETIME()
            exit_ = wintypes.FILETIME()
            kernel = wintypes.FILETIME()
            user = wintypes.FILETIME()
            if not kernel32.GetProcessTimes(
                handle, ctypes.byref(creation), ctypes.byref(exit_), ctypes.byref(kernel), ctypes.byref(user)
            ):
                return None
            filetime_100ns = (creation.dwHighDateTime << 32) | creation.dwLowDateTime
            return filetime_100ns / 10_000_000.0 - 11644473600.0
        finally:
            kernel32.CloseHandle(handle)
    try:
        # POSIX: /proc starttime (clock ticks) plus kernel boot time.
        with open(f"/proc/{pid}/stat", encoding="ascii") as f:
            start_ticks = float(f.read().rsplit(")", 1)[1].split()[19])
        with open("/proc/stat", encoding="ascii") as f:
            btime = float(next(line for line in f if line.startswith("btime")).split()[1])
        hz = float(os.sysconf("SC_CLK_TCK"))
        return btime + start_ticks / hz
    except OSError:
        # ProcessLookupError（进程消失，但 _pid_alive 已先行裁决该情形）与
        # 其他 /proc 读取失败都归"无法判定"。解析类异常（内核格式稳定，
        # 实际不会发生）不吞——留成显式故障好过静默给出误导性答案。
        return None


LEASE_HOST_ENV = "RADAR_LEASE_HOST"


def lease_host() -> str:
    """Stable identity for the process group that may hold source leases.

    socket.gethostname() is the container id inside Docker and therefore
    changes on every "docker compose up --recreate". A lease taken by the
    pre-recreate container then looks like a *remote* owner and blocks the
    source for the whole lease window (COLLECTOR_LEASE_MINUTES; 300 minutes in
    production), so a routine deploy stalled discovery for hours.

    Containers set RADAR_LEASE_HOST (or a stable compose hostname:) to a
    per-service constant instead. A recreated instance then probes the dead
    predecessor's pid/epoch locally, proves it gone and reclaims immediately;
    two different services still see each other as remote and stay
    conservative.
    """
    value = (os.environ.get(LEASE_HOST_ENV) or "").strip()
    return value or socket.gethostname()


def make_lease_owner(*, start_probe=None) -> str:
    """Lease owner identity. The process creation epoch makes a lease
    self-verifying: if Windows reuses the PID for an unrelated process, the
    epoch mismatch reveals the original owner is gone.

    自身探测失败（None / 非正 epoch）时回退 v1 三段格式，而不是自埋一个
    ':0.000:' 假签名——那样的 owner 连自己都无法自证，只会被后续探测
    判成"无法判定"而多锁一个过期周期。"""
    epoch = (start_probe or _pid_start_epoch)(os.getpid())
    host = lease_host()
    token = uuid.uuid4().hex[:8]
    if not epoch or epoch <= 0.0:
        return f"{host}:{os.getpid()}:{token}"
    return f"{host}:{os.getpid()}:{epoch:.3f}:{token}"


def _lease_owner_alive(lease_owner: str | None, *, alive_probe=None, start_probe=None) -> bool | None:
    """Lease owners look like 'hostname:pid:token' (v1) or
    'hostname:pid:start_epoch:token' (v2).

    三态契约（tri-state contract）:
    - True: owner 进程确认存活（或远端主机/格式可疑）——租约照常阻塞。
    - False: owner 进程确认死亡——仅此情形允许提前抢租约。
    - None: 无法判定（探测失败/受保护进程/系统调用失败）——调用方必须
      保守处理：当作存活，等自然过期，绝不抢活 owner 的租约。
    A lease whose owner process on this host is *verifiably* dead must not
    block collection until its natural expiry."""
    alive_probe = alive_probe or _pid_alive
    start_probe = start_probe or _pid_start_epoch
    if not lease_owner:
        return False
    parts = lease_owner.split(":")
    if len(parts) < 2:
        return True
    host, pid_text = parts[0], parts[1]
    if host != lease_host():
        return True  # remote owner: only the expiry can decide
    try:
        pid = int(pid_text)
    except ValueError:
        return True
    if len(parts) >= 4:
        # v2: verify the process is the *same* process that took the lease.
        try:
            expected = float(parts[2])
        except ValueError:
            return True
        if not alive_probe(pid):
            return False  # verified gone: only then may we reclaim
        actual = start_probe(pid)
        if actual is None:
            return None  # cannot verify identity: stay conservative
        if expected <= 0.0:
            return True  # legacy zero-epoch owner (old bug): PID liveness already passed
        return abs(actual - expected) < 2.0
    # v1 (legacy): PID liveness only; PID reuse may extend the block until expiry.
    return alive_probe(pid)
