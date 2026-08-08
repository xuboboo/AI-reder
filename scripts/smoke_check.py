"""End-to-end smoke checks for local radar stack. Prints PASS/FAIL per feature."""
from __future__ import annotations

import asyncio
import json
import sys
import time
import traceback
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@dataclass
class Check:
    name: str
    ok: bool
    detail: str = ""
    ms: float = 0.0


@dataclass
class Report:
    items: list[Check] = field(default_factory=list)

    def add(self, name: str, ok: bool, detail: str = "", ms: float = 0.0) -> None:
        self.items.append(Check(name, ok, detail, ms))

    def print(self) -> int:
        width = max(len(i.name) for i in self.items)
        fails = 0
        for item in self.items:
            mark = "PASS" if item.ok else "FAIL"
            if not item.ok:
                fails += 1
            line = f"[{mark}] {item.name.ljust(width)}  {item.ms:7.0f}ms  {item.detail}"
            print(line)
        print("-" * 72)
        print(f"total={len(self.items)} pass={len(self.items)-fails} fail={fails}")
        return fails


async def timed(coro):
    started = time.perf_counter()
    result = await coro
    return result, (time.perf_counter() - started) * 1000


async def main() -> int:
    from sqlalchemy import func, select

    from app.config import get_settings
    from app.db import SessionLocal
    from app.messaging import connect_nats, ensure_streams
    from app.models import CrawlRun, CrawlStatus, SoftwareLibraryItem, SourceState, StoreListing, TaskRecord, TaskStatus
    from app.services.collector_runner import run_collector
    from app.services.source_health import run_source_probe
    from app.tasks import create_task, dispatch_once
    from app.routing import monitor_subject
    from app.models import MonitorSourceType
    from app.services.normalization import normalize_name
    from app.algorithms.versions import clean_version, version_is_newer
    from app.collectors.msstore import MicrosoftStoreCollector, decode_winget_output

    report = Report()
    settings = get_settings()

    # 1. API ready
    try:
        import httpx

        async with httpx.AsyncClient(timeout=5) as client:
            (resp, ms) = await timed(client.get("http://127.0.0.1:8000/api/v1/ready"))
            report.add("API /ready", resp.status_code == 200 and resp.json().get("status") == "ready", resp.text[:120], ms)
    except Exception as exc:
        report.add("API /ready", False, str(exc)[:200])

    # 2. NATS
    try:
        async def nats_check():
            nc = await connect_nats(settings, name="smoke-check")
            await ensure_streams(nc, settings)
            await nc.drain()
            return True

        ok, ms = await timed(nats_check())
        report.add("NATS JetStream", ok, "connect + ensure_streams", ms)
    except Exception as exc:
        report.add("NATS JetStream", False, str(exc)[:200])

    # 3. DB counts
    try:
        async with SessionLocal() as session:
            listings = int(await session.scalar(select(func.count()).select_from(StoreListing)) or 0)
            sources = list((await session.scalars(select(SourceState))).all())
            states = {row.source: row.health_status.value for row in sources}
        report.add("DB 可读", True, f"listings={listings} sources={states}")
    except Exception as exc:
        report.add("DB 可读", False, str(exc)[:200])

    # 4. Version algorithm
    try:
        assert clean_version("v1.2.3") == "1.2.3"
        assert version_is_newer("2.0.0", "1.9.9") is True
        assert version_is_newer("1.0.0", "1.0.0") is False
        report.add("版本比较算法", True, "clean + newer checks")
    except Exception as exc:
        report.add("版本比较算法", False, str(exc)[:200])

    # 5. Winget decode + search (local Windows)
    try:
        text = decode_winget_output("找不到与输入条件匹配的程序包。".encode("gbk"))
        assert "找不到" in text
        async with MicrosoftStoreCollector(settings) as collector:
            output, ms = await timed(collector._run_winget("a"))
            rows = collector.parse_winget_table(output)
        report.add("WinGet msstore 搜索", len(rows) > 0, f"query=a rows={len(rows)} first={rows[0].name if rows else '-'}", ms)
    except Exception as exc:
        report.add("WinGet msstore 搜索", False, str(exc)[:200])

    # 6. Source health probes
    for source in ("tencent", "qihoo360", "msstore"):
        try:
            result, ms = await timed(run_source_probe(source, manual=True))
            enabled = bool(getattr(settings, f"{source}_enabled", True))
            if not enabled and result.state == "disabled":
                report.add(f"健康探测 {source}", True, f"disabled as configured success={result.success}", ms)
            else:
                report.add(
                    f"健康探测 {source}",
                    bool(result.success),
                    f"state={result.state} records={result.parsed_records} err={result.error or '-'}"[:180],
                    ms,
                )
        except Exception as exc:
            report.add(f"健康探测 {source}", False, str(exc)[:200])

    # 7. Full collectors (tencent / qihoo; msstore only if enabled)
    for source in ("tencent", "qihoo360"):
        try:
            run, ms = await timed(run_collector(source))
            ok = run.status == CrawlStatus.SUCCEEDED and run.fetched_count > 0
            report.add(
                f"全量采集 {source}",
                ok,
                f"status={run.status.value} fetched={run.fetched_count} new={run.new_count} changed={run.changed_count} err={run.error_count} msg={(run.message or '')[:80]}",
                ms,
            )
        except Exception as exc:
            report.add(f"全量采集 {source}", False, str(exc)[:200])

    if settings.msstore_enabled:
        try:
            run, ms = await timed(run_collector("msstore"))
            ok = run.status == CrawlStatus.SUCCEEDED and run.fetched_count > 0
            report.add(f"全量采集 msstore", ok, f"status={run.status.value} fetched={run.fetched_count}", ms)
        except Exception as exc:
            report.add("全量采集 msstore", False, str(exc)[:200])
    else:
        report.add("全量采集 msstore", True, "跳过：MSSTORE_ENABLED=false")

    # 8. Library item + monitor task pipeline
    try:
        async with SessionLocal() as session:
            item = SoftwareLibraryItem(
                workspace_id=(await session.scalar(select(SoftwareLibraryItem.workspace_id).limit(1)))
                or (await _bootstrap_workspace_id(session)),
                name="Visual Studio Code",
                normalized_name=normalize_name("Visual Studio Code"),
                publisher="Microsoft",
                source_type=MonitorSourceType.GITHUB,
                source_ref="https://github.com/microsoft/vscode",
                check_interval_minutes=360,
                is_enabled=True,
                notify_on_update=False,
            )
            # reuse existing workspace from bootstrap user if needed
            from app.models import Workspace

            if item.workspace_id is None:
                ws = await session.scalar(select(Workspace).limit(1))
                item.workspace_id = ws.id
            session.add(item)
            await session.flush()
            task, created = await create_task(
                session,
                task_type="monitor.check",
                subject=monitor_subject(item.source_type),
                dedupe_key=f"smoke-monitor:{item.id}:{int(time.time())}",
                payload={"library_item_id": item.id, "trigger": "manual"},
                workspace_id=item.workspace_id,
                priority=90,
            )
            await session.commit()
            item_id, task_id = item.id, task.id

        # dispatch once
        from app.messaging import connect_nats

        nc = await connect_nats(settings, name="smoke-dispatch")
        await ensure_streams(nc, settings)
        async with SessionLocal() as session:
            dispatched, ms = await timed(dispatch_once(session, nc, settings))
        await nc.drain()
        report.add("任务投递 dispatcher", dispatched >= 1, f"dispatched={dispatched} task={task_id[:8]}", ms)

        # wait for worker to process
        deadline = time.time() + 90
        final_status = None
        final_result = None
        while time.time() < deadline:
            async with SessionLocal() as session:
                task = await session.get(TaskRecord, task_id)
                item = await session.get(SoftwareLibraryItem, item_id)
                if task and task.status in {TaskStatus.SUCCEEDED, TaskStatus.FAILED, TaskStatus.CANCELED}:
                    final_status = task.status.value
                    final_result = task.result_json or {}
                    break
            await asyncio.sleep(2)
        ok = final_status == "succeeded"
        detail = f"status={final_status} version={getattr(item, 'current_version', None)} result={json.dumps(final_result, ensure_ascii=False)[:160]}"
        report.add("监控解析 GitHub(VSCode)", ok, detail)
    except Exception as exc:
        report.add("监控解析 GitHub(VSCode)", False, f"{exc}\n{traceback.format_exc()[-300:]}")

    # 9. Login API
    try:
        import httpx

        async with httpx.AsyncClient(base_url="http://127.0.0.1:8000", timeout=10) as client:
            (resp, ms) = await timed(
                client.post("/api/v1/auth/login", json={"email": "admin@local.dev", "password": "Admin123!"})
            )
            report.add("登录 API", resp.status_code == 200, f"status={resp.status_code}", ms)
            if resp.status_code == 200:
                (stats, ms2) = await timed(client.get("/api/v1/dashboard/stats"))
                report.add("仪表盘 stats", stats.status_code == 200, f"status={stats.status_code}", ms2)
                (events, ms3) = await timed(client.get("/api/v1/events?limit=5"))
                report.add("事件列表", events.status_code == 200, f"count={len(events.json()) if events.status_code==200 else 0}", ms3)
                (src, ms4) = await timed(client.get("/api/v1/source-states"))
                report.add("来源状态 API", src.status_code == 200, f"count={len(src.json()) if src.status_code==200 else 0}", ms4)
    except Exception as exc:
        report.add("登录/仪表盘 API", False, str(exc)[:200])

    # 10. Latest crawl runs summary
    try:
        async with SessionLocal() as session:
            runs = list((await session.scalars(select(CrawlRun).order_by(CrawlRun.started_at.desc()).limit(5))).all())
            summary = [f"{r.source}:{r.status.value}:f{r.fetched_count}" for r in runs]
        report.add("最近采集记录", len(runs) > 0, " | ".join(summary) or "无")
    except Exception as exc:
        report.add("最近采集记录", False, str(exc)[:200])

    return report.print()


async def _bootstrap_workspace_id(session):
    from sqlalchemy import select as sa_select

    from app.models import Workspace

    ws = await session.scalar(sa_select(Workspace).limit(1))
    return ws.id if ws else None


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))