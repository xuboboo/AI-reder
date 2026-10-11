from __future__ import annotations

"""Software heat: Baidu Fengchao (凤巢) keyword monthly-PV sweeps.

Implementation notes
--------------------
* The keyword snapshot is pulled fresh from ``software_entities`` at the start
  of every sweep (never a cached copy), so newly ingested software is covered
  by the current run even when the previous run was interrupted or resumed.
* There is intentionally no checkpoint file: each sweep is complete-or-none at
  the run level. A crashed sweep is marked ``failed`` and simply repeated at
  the next due check; per-keyword lossless resume is unnecessary because the
  full sweep is cheap relative to the 12h cadence.
* Login-state expiry is detected per response with explicit markers plus a
  run-level sanity fallback (a valid session essentially never returns zero
  data for the whole software catalog), then surfaced via the notification
  outbox once per cooldown window (dedupe + rate limit).
"""

import asyncio
import json
import logging
import textwrap
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
from sqlalchemy import and_, delete, func, or_, select, update

from app.models import (
    NotificationChannel,
    NotificationOutbox,
    SoftwareEntity,
    StoreListing,
    SoftwareHeatRun,
    SoftwareHeatSettings,
    SoftwareHeatSnapshot,
)
from app.security import decrypt_secret

from app.source_registry import ACTIVE_SOURCE_KEYS, RETIRED_SOURCE_KEYS
from app.timeutil import ensure_utc, utcnow

logger = logging.getLogger(__name__)

FENGCHAO_URL = "https://fengchao.baidu.com/hairuo/request.ajax"
FENGCHAO_PATH = "puppet/GET/PvSearchFunction/getPvSearch"
# 全国区域集合（与同事的批量工具保持一致）
FENGCHAO_REGIONS = [
    1000, 2000, 3000, 4000, 5000, 200000, 8000, 9000, 10000, 11000, 12000,
    13000, 14000, 15000, 16000, 17000, 18000, 19000, 20000, 21000, 22000,
    23000, 24000, 25000, 26000, 27000, 28000, 29000, 30000, 31000, 32000,
    33000, 34000, 35000, 36000, 300000,
]


# --------------------------------------------------------------------------
# Credentials & request shaping (mirrors baidu_keyword_query.py v2.3)
# --------------------------------------------------------------------------

def _build_headers(cookie: str, user_id: str) -> dict[str, str]:
    referer = (
        f"https://fengchao.baidu.com/fc/toolscenter/orientation/kr/user/{user_id}"
        f"?from=qingge&globalProduct=1&userId={user_id}&in=iframe&host_app=qingge"
        f"&userstat=&kr_tab=new_kr_flow"
    )
    return {
        "Accept": "application/json",
        "Accept-Encoding": "gzip, deflate, br",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Connection": "keep-alive",
        "Content-Type": "application/x-www-form-urlencoded",
        "Host": "fengchao.baidu.com",
        "Origin": "https://fengchao.baidu.com",
        "Referer": referer,
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Site": "same-origin",
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/147.0.0.0 Safari/537.36"
        ),
        "Cookie": (cookie or "").strip(),
    }


def build_params(keywords: list[str], batch_limit: int = 1000) -> str:
    """params body for a keyword batch (limit caps how many the API accepts)."""
    kw_entries = [{"keywordName": kw, "price": None, "matchType": None, "phraseType": None} for kw in keywords]

    payload = {
        "logid": "-1",
        "entry": "kr_station_bidestimate_tab",
        "bidWordSource": "wordList",
        "regions": FENGCHAO_REGIONS,
        "device": 0,
        "limit": [0, batch_limit],
        "orderBy": "",
        "order": "desc",
        "campaignId": None,
        "adgroupId": None,
        "keywordList": kw_entries,
        "fields": ["keywordName", "showReasons", "price", "matchType", "averageMonthPv", "competition"],
    }
    return json.dumps(payload, ensure_ascii=False)


def auth_expired(status_code: int, body_text: str, payload: Any) -> bool:
    """Baidu Fengchao returns HTML/login JSON when the session is dead.

    Marker heuristics (kept intentionally conservative):
    * HTTP 401/403
    * status-like keys with login values (code/status/statusCode/errno/errorcode)
    * an errmsg/msg/message that mentions login state
    * a non-HTML-with-data response whose body has no "data" envelope but
      mentions login (page redirect to account center).
    """
    if status_code in (401, 403):
        return True
    text = body_text or ""
    if "<html" in text[:400].lower() and ("登录" in text[:3000] or "login" in text[:3000].lower()):
        return True
    if isinstance(payload, dict):
        low = {str(k).lower(): v for k, v in payload.items()}
        for key in ("code", "status", "statuscode", "errno", "errorcode", "ret", "error"):
            if str(low.get(key, "")).strip().lower() in {"401", "403", "-101", "-200", "-2", "logout", "login_needed", "unauthenticated", "session_expired", "token_expired"}:
                return True
        message = " ".join(str(low.get(k, "")) for k in ("errmsg", "msg", "message", "data", "tip"))
        if any(
            phrase in message
            for phrase in ("登录态失效", "登录失效", "未登录", "请登录", "登录后", "登录超时", "身份失效", "需要登录", "登录已过期")
        ):
            return True
    if not isinstance(payload, dict) and any(
        phrase in text for phrase in (
            "登录态失效", "登录失效", "未登录", "请登录", "登录已过期",
            "need login", "login required", "session expired", "logout",
        )
    ):
        return True
    return False


def parse_response(data: Any, keyword_batch: list[str]) -> tuple[dict[str, int], list[str]]:
    """(keyword -> pv) plus keywords the API did not return at all."""
    results: dict[str, int] = {}
    missing: list[str] = []
    try:
        for item in data.get("data", {}).get("data", []):
            kw = str(item.get("keywordName", ""))
            if not kw:
                continue
            results[kw] = int(item.get("averageMonthPv", 0) or 0)
    except Exception:
        pass
    for kw in keyword_batch:
        if kw not in results:
            missing.append(kw)
    return results, missing


# --------------------------------------------------------------------------
# Keyword source: always the freshest full entity list
# --------------------------------------------------------------------------

def _clean_keyword(raw: str) -> str:
    # 去掉 BOM/零宽字符等不可见字符；保留空格但收紧首尾
    cleaned = raw.replace("\ufeff", "").replace("\u200b", "").replace("\u200c", "").replace("\u200d", "")
    return cleaned.strip()


async def collect_keywords(session: Any, limit: int | None = None) -> list[tuple[str, str]]:
    """Fresh full snapshot of software entity names (requirement: never reuse a
    previous keyword list; new software must be covered by the current run)."""
    # Keep independent/manual entities, but never query products known only
    # through retired stores. Shared entities with an active listing stay live.
    retired_listing = select(StoreListing.id).where(
        StoreListing.software_id == SoftwareEntity.id,
        StoreListing.source.in_(RETIRED_SOURCE_KEYS),
    ).exists()
    active_listing = select(StoreListing.id).where(
        StoreListing.software_id == SoftwareEntity.id,
        StoreListing.source.in_(ACTIVE_SOURCE_KEYS),
    ).exists()
    stmt = select(SoftwareEntity.id, SoftwareEntity.canonical_name).where(
        or_(~retired_listing, active_listing)
    ).order_by(SoftwareEntity.id)
    if limit:
        stmt = stmt.limit(limit)
    rows = list((await session.execute(stmt)).all())
    seen: dict[str, str] = {}
    for software_id, name in rows:
        kw = _clean_keyword(name)
        if not kw:
            continue
        # 同名的实体只保留一个关键词，避免向凤巢发重复词
        seen.setdefault(kw, software_id)
    return [(software_id, kw) for kw, software_id in seen.items()]


# --------------------------------------------------------------------------
# Sweep execution
# --------------------------------------------------------------------------

async def _query_batch(
    client: httpx.AsyncClient,
    row: SoftwareHeatSettings,
    headers: dict[str, str],
    user_id: str,
    token: str,
    keywords: list[str],
    batch_no: int,
    max_attempts: int = 3,
) -> tuple[dict[str, int], list[str], bool]:
    req_id = str(uuid.uuid4())
    form_data = {
        "reqid": req_id,
        "userid": user_id,
        "token": token,
        "path": FENGCHAO_PATH,
        "params": build_params(keywords, batch_limit=row.batch_size or 1000),
        "source": "aix",
    }
    query_params = {"path": FENGCHAO_PATH, "reqid": req_id}
    last_error = ""
    for attempt in range(max_attempts):
        try:
            response = await client.post(
                FENGCHAO_URL,
                headers=headers,
                data=form_data,
                params=query_params,
                timeout=30,
            )
            body_text = response.text[:4000]
            try:
                body_json = response.json()
            except Exception:
                body_json = None
            if auth_expired(response.status_code, body_text, body_json):
                return {}, keywords, True
            if response.status_code != 200:
                last_error = f"HTTP {response.status_code}"
            else:
                found, missing = parse_response(body_json, keywords)
                return found, missing, False
        except Exception as exc:
            last_error = str(exc)
            if last_error:
                logger.debug("batch request attempt failed detail", exc_info=True)
            await asyncio.sleep(2**attempt)
    logger.warning("heat batch=%s failed: %s", batch_no, last_error)
    return {}, keywords, False


async def run_heat_query(
    session: Any,
    heat_row: SoftwareHeatSettings,
    settings: Any,
) -> dict[str, Any]:
    """Execute one full sweep. Caller owns the claim guard (running flag)."""
    now = utcnow()
    run = SoftwareHeatRun(
        workspace_id=heat_row.workspace_id,
        status="running",
        started_at=now,
    )
    session.add(run)
    await session.commit()
    results: dict[str, int] = {}
    finished: dict[str, Any] = {"status": "failed"}

    try:
        # Hard guard: the classic Redis/boolean race — two claimers (scheduled
        # worker + manual trigger, or duplicate worker copies) can both pass
        # their UPDATE between commits. Never run two sweeps for the same
        # workspace within the half-life of a sweep.
        recent = await session.scalar(
            select(func.count())
            .select_from(SoftwareHeatRun)
            .where(
                SoftwareHeatRun.workspace_id == heat_row.workspace_id,
                SoftwareHeatRun.started_at >= now - timedelta(minutes=90),
                SoftwareHeatRun.status.in_(["running", "succeeded"]),
            )
        )
        if int(recent or 0) > 1:
            run.status = "failed"
            run.finished_at = utcnow()
            run.message = "检测到 90 分钟内已有运行/成功的查询，跳过重复执行"
            heat_row.last_run_at = run.finished_at
            heat_row.last_run_status = "failed"
            heat_row.last_run_error = run.message
            await session.commit()
            logger.warning("heat duplicate sweep guarded workspace=%s", heat_row.workspace_id)
            return {"status": "failed", "total": heat_row.last_run_total or 0, "reason": "duplicate_guard"}

        kw_pairs = await collect_keywords(session)
        sid_by_name: dict[str, str] = {}
        for software_id, name in kw_pairs:
            sid_by_name.setdefault(name, software_id)
        names = list(sid_by_name)
        total = len(names)
        run.total_keywords = total
        if not total:
            run.status = "failed"
            run.finished_at = now
            run.message = "软件实体列表为空，跳过本次查询"
            heat_row.last_run_at = now
            heat_row.last_run_status = "failed"
            heat_row.last_run_error = run.message
            heat_row.consecutive_failures += 1
            await session.commit()
            return {"status": "failed", "total": 0, "reason": "no_keywords"}

        if not heat_row.cookie_encrypted or not heat_row.user_id_encrypted:
            run.status = "failed"
            run.finished_at = now
            run.message = "Cookie / UserID 配置不完整，请在系统设置中填写"
            heat_row.last_run_at = now
            heat_row.last_run_status = "failed"
            heat_row.last_run_error = run.message
            heat_row.consecutive_failures += 1
            await session.commit()
            return {"status": "failed", "total": total, "reason": "incomplete_config"}

        cookie = decrypt_secret(heat_row.cookie_encrypted, settings)
        user_id = decrypt_secret(heat_row.user_id_encrypted, settings)
        token = decrypt_secret(heat_row.token_encrypted, settings) if heat_row.token_encrypted else ""

        batch_size = max(1, heat_row.batch_size or 1000)
        concurrency = max(1, heat_row.concurrency or 3)
        delay = max(0.0, heat_row.delay_seconds or 1.5)
        batches = [names[i : i + batch_size] for i in range(0, len(names), batch_size)]
        header = _build_headers(cookie, user_id)
        semaphore = asyncio.Semaphore(concurrency)

        async with httpx.AsyncClient(
            timeout=30,
            follow_redirects=True,
            headers={"Accept-Encoding": "gzip, deflate"},
            limits=httpx.Limits(max_connections=concurrency * 2),
        ) as client:
            auth_flags: list[bool] = []
            error_batches: int = 0
            auth_abort = False

            async def worker(batch_no: int, batch: list[str]) -> None:
                nonlocal error_batches, auth_abort
                async with semaphore:
                    if auth_abort:
                        error_batches += len(batch)  # 会话已失效：跳过，计入未返回
                        return
                    found, missing, auth = await _query_batch(
                        client, heat_row, header, user_id, token, batch, batch_no
                    )
                auth_flags.append(auth)
                if auth:
                    auth_abort = True
                    error_batches += len(batch)
                else:
                    error_batches += len(missing)
                results.update(found)
                await asyncio.sleep(delay)

            await asyncio.gather(*(worker(no, b) for no, b in enumerate(batches)))

        with_data = sum(1 for v in results.values() if v > 0)
        zero = sum(1 for v in results.values() if v == 0)
        # error_count = 接口未返回结果的关键词数（含登录态失效时被跳过的批次）
        run.error_count = error_batches
        run.with_data = with_data
        run.zero = zero
        run.finished_at = utcnow()

        auth_hit = any(auth_flags)
        suspicion = (not auth_hit) and with_data == 0 and total >= 10 and error_batches == total
        # error_batches 含义 = 未返回结果的词数；total 非零时校验避免误判：
        # 全部词都无结果（正常情况不可能）才提升为失效怀疑。
        if auth_hit or suspicion:
            run.status = "auth_failed"
            run.message = "百度凤巢接口登录态失效" if auth_hit else "本批次均未返回数据，疑似登录态失效"
            heat_row.last_run_status = "auth_failed"
            heat_row.last_run_error = run.message
            await _enqueue_auth_expiry(session, heat_row, settings)
        else:
            run.status = "succeeded"
            heat_row.last_run_status = "succeeded"
            heat_row.last_run_error = None
            heat_row.last_expiry_notified_at = None
            heat_row.consecutive_failures = 0

        # Write per-software time-series rows (also keeps "failed" keywords as
        # status=failed so the trend is gap-free).
        # Auth failures are NOT materialized: a dead session would otherwise
        # write 50k+ no-data rows per failure (5 failures = 267k useless rows).
        if run.status != "auth_failed":
            snapshots: list[SoftwareHeatSnapshot] = []
            for no, batch in enumerate(batches):
                for kw in batch:
                    software_id = sid_by_name.get(kw, "")
                    pv = results.get(kw)
                    if pv is None:
                        snap_status = "failed"
                        pv = 0
                    elif pv == 0:
                        snap_status = "zero"
                    else:
                        snap_status = "ok"
                    snapshots.append(
                        SoftwareHeatSnapshot(
                            run_id=run.id,
                            workspace_id=heat_row.workspace_id,
                            software_id=software_id,
                            keyword=kw,
                            monthly_pv=pv,
                            status=snap_status,
                            batch_no=no,
                            created_at=run.finished_at,
                        )
                    )
            for offset in range(0, len(snapshots), 1000):
                session.add_all(snapshots[offset : offset + 1000])
                await session.flush()

        heat_row.last_run_at = run.finished_at
        heat_row.last_run_total = total
        heat_row.last_run_with_data = with_data
        heat_row.last_run_zero = zero
        if run.status == "succeeded":
            heat_row.consecutive_failures = 0
        await prune_old_runs(session, heat_row)
        await session.commit()

        finished = {
            "status": run.status,
            "run_id": run.id,
            "total": total,
            "with_data": with_data,
            "zero": zero,
            "error_count": error_batches,
            "auth_expired": bool(auth_hit or suspicion),
        }
        logger.info("heat sweep status=%s total=%s with_data=%s", run.status, total, with_data)
        return finished
    except Exception as exc:
        logger.exception("heat sweep failed")
        run.status = "failed"
        run.finished_at = utcnow()
        run.error = str(exc)[:2000]
        heat_row.last_run_at = run.finished_at
        heat_row.last_run_status = "failed"
        heat_row.last_run_error = str(exc)[:2000]
        heat_row.consecutive_failures += 1
        await session.commit()
        return {"status": "failed", "total": run.total_keywords}


# --------------------------------------------------------------------------
# Auth-expiry alerting (Feishu first), dedupe + rate limit
# --------------------------------------------------------------------------

AUTH_EXPIRY_MESSAGE = textwrap.dedent(
    """\
    软件热度 · 百度凤巢关键词查询的登录态已失效，本次全量查询未能取得月均搜索量数据。

    请同事登录百度营销后台取出最新的 Cookie / UserID / Token，
    前往本系统「系统设置 → 软件热度」页面粘贴保存即可自动恢复。
    更新后可在「软件热度」页面点击「立即查询」验证。
    """
)


async def _enqueue_auth_expiry(
    session: Any,
    heat_row: SoftwareHeatSettings,
    settings: Any,
) -> int:
    try:
        from app.config import get_settings as _get_settings
    except Exception:
        _get_settings = None
    app_settings = settings or (_get_settings() if _get_settings else None)
    if app_settings is None or not app_settings.notifications_enabled:
        return 0
    cooldown_hours = max(heat_row.interval_hours, 6)
    last = ensure_utc(heat_row.last_expiry_notified_at)
    now = utcnow()
    if last is not None and (now - last) < timedelta(hours=cooldown_hours):
        # 已提醒且处于冷却窗口内：不再重复打扰，只记录状态
        return 0
    payload = {
        "event_type": "heat_auth_expired",
        "name": "软件热度（百度凤巢）",
        "detected_at": now.isoformat(),
        "message": AUTH_EXPIRY_MESSAGE,
        "dashboard_url": (app_settings.dashboard_base_url or "").rstrip("/") + "/#settings",
    }
    created = 0
    for channel_type in app_settings.enabled_notification_channels():
        key = f"heat:auth-expired:env:{channel_type}"
        existing = await session.scalar(
            select(NotificationOutbox.id).where(
                NotificationOutbox.channel_key == key,
                NotificationOutbox.status.in_(["pending", "retry", "sending"]),
            )
        )
        if existing:
            continue
        session.add(
            NotificationOutbox(
                event_id=None,
                workspace_id=None,
                channel_id=None,
                channel_key=key,
                channel=channel_type,
                payload_json=payload,
            )
        )
        created += 1
    # 在系统内配置的飞书/Telegram/ntfy/Webhook 渠道同样收到该告警。
    db_channels = list(
        (
            await session.scalars(
                select(NotificationChannel).where(NotificationChannel.is_enabled.is_(True))
            )
        ).all()
    )
    for channel in db_channels:
        key = f"heat:auth-expired:db:{channel.id}"
        existing = await session.scalar(
            select(NotificationOutbox.id).where(
                NotificationOutbox.channel_key == key,
                NotificationOutbox.status.in_(["pending", "retry", "sending"]),
            )
        )
        if existing:
            continue
        session.add(
            NotificationOutbox(
                event_id=None,
                workspace_id=channel.workspace_id,
                channel_id=channel.id,
                channel_key=key,
                channel=channel.channel_type.value,
                payload_json=payload,
            )
        )
        created += 1
    heat_row.last_expiry_notified_at = now
    logger.info("auth expiry notification queued: %s channel(s)", created)
    return created


# --------------------------------------------------------------------------
# Worker support: claim + due logic, retention
# --------------------------------------------------------------------------

async def maybe_run_due(
    session_scope: Any,
    app_settings: Any,
) -> dict[str, Any]:
    """Claim enabled rows whose sweep is due and run them. `session_scope` is
    the async_sessionmaker factory (each sweep gets its own transaction)."""
    stats = {"checked": 0, "started": 0, "skipped": 0, "failed": 0}
    async with session_scope() as session:
        rows = list(
            (await session.scalars(
                select(SoftwareHeatSettings).where(SoftwareHeatSettings.is_enabled.is_(True))
            )).all()
        )
    for row in rows:
        now = utcnow()
        interval = timedelta(hours=max(row.interval_hours, 1))
        last = ensure_utc(row.last_run_at)
        if row.running:
            # 崩溃遗留的 claim：超过 90 分钟（或从未记录时间戳）视为丢失，允许重跑
            stale = last is None or (now - last) >= timedelta(minutes=90)
            if not stale:
                stats["skipped"] += 1
                continue
        elif last is not None and (now - last) < interval:
            stats["skipped"] += 1
            continue
        stats["checked"] += 1
        async with session_scope() as session:
            claimed = await session.execute(
                update(SoftwareHeatSettings)
                .where(
                    SoftwareHeatSettings.id == row.id,
                    SoftwareHeatSettings.is_enabled.is_(True),
                    or_(
                        SoftwareHeatSettings.running.is_(False),
                        and_(
                            SoftwareHeatSettings.running.is_(True),
                            or_(
                                SoftwareHeatSettings.last_run_at.is_(None),
                                SoftwareHeatSettings.last_run_at <= now - timedelta(minutes=90),
                            ),
                        ),
                    ),
                )
                .values(running=True, last_run_at=now)
            )
            await session.commit()
            if claimed.rowcount != 1:
                stats["skipped"] += 1
                continue
            current = await session.get(SoftwareHeatSettings, row.id)
            if current is None:
                continue
            # 接管一个 90 分钟+ 的陈旧 claim：上一个 worker 已崩溃，把遗留的
            # running run 标记为失败，避免历史列表永远显示"查询中"。
            await session.execute(
                update(SoftwareHeatRun)
                .where(
                    SoftwareHeatRun.workspace_id == current.workspace_id,
                    SoftwareHeatRun.status == "running",
                )
                .values(status="failed", message="查询进程中断，任务被接管重跑")
            )
            stats["started"] += 1
            try:
                result = await run_heat_query(session, current, app_settings)
                if result.get("status") == "failed":
                    stats["failed"] += 1
            except Exception:
                logger.exception("heat sweep raised unexpectedly")
                stats["failed"] += 1
                current.last_run_status = "failed"
                current.last_run_error = "查询执行异常"
            finally:
                current.running = False
                await session.commit()
    return stats


async def prune_old_runs(session: Any, heat_row: SoftwareHeatSettings) -> int:
    try:
        retention = max(heat_row.retention_days, 1)
    except Exception:
        retention = 30
    cutoff = utcnow() - timedelta(days=retention)
    old_ids = list(
        (
            await session.scalars(
                select(SoftwareHeatRun.id).where(
                    SoftwareHeatRun.workspace_id == heat_row.workspace_id,
                    SoftwareHeatRun.started_at < cutoff,
                )
            )
        ).all()
    )
    if not old_ids:
        return 0
    await session.execute(
        delete(SoftwareHeatSnapshot).where(SoftwareHeatSnapshot.run_id.in_(old_ids))
    )
    await session.execute(delete(SoftwareHeatRun).where(SoftwareHeatRun.id.in_(old_ids)))
    await session.flush()
    return len(old_ids)


# --------------------------------------------------------------------------
# Read models for the API (rank + trend)
# --------------------------------------------------------------------------

async def latest_completed_run(session: Any, workspace_id: str) -> SoftwareHeatRun | None:
    """Last sweep that actually produced data (succeeded)."""
    return await session.scalar(
        select(SoftwareHeatRun)
        .where(
            SoftwareHeatRun.workspace_id == workspace_id,
            SoftwareHeatRun.status == "succeeded",
        )
        .order_by(SoftwareHeatRun.started_at.desc())
        .limit(1)
    )


async def latest_auth_failure_run(session: Any, workspace_id: str) -> SoftwareHeatRun | None:
    """Most recent sweep that ended in login expiry (for the status banner)."""
    return await session.scalar(
        select(SoftwareHeatRun)
        .where(
            SoftwareHeatRun.workspace_id == workspace_id,
            SoftwareHeatRun.status == "auth_failed",
        )
        .order_by(SoftwareHeatRun.started_at.desc())
        .limit(1)
    )


async def rank_payload(
    session: Any,
    workspace_id: str,
    heat_row: SoftwareHeatSettings,
    *,
    limit: int = 500,
) -> dict[str, Any]:
    run = await latest_completed_run(session, workspace_id)
    auth_run = await latest_auth_failure_run(session, workspace_id) if run is None else None
    hint = {
        "enabled": heat_row.is_enabled,
        "configured": bool(heat_row.cookie_encrypted and heat_row.user_id_encrypted),
    }
    if run is None:
        # 尚无成功查询；如果最近一次是登录态失效，把状态透传给前端展示。
        return {
            "run": {
                "id": auth_run.id,
                "status": auth_run.status,
                "started_at": auth_run.started_at.isoformat() if auth_run.started_at else None,
                "finished_at": auth_run.finished_at.isoformat() if auth_run.finished_at else None,
                "total_keywords": auth_run.total_keywords,
                "with_data": auth_run.with_data,
                "zero": auth_run.zero,
                "error_count": auth_run.error_count,
                "message": auth_run.message,
            } if auth_run else None,
            "items": [],
            "updated_at": None,
            "settings_hint": hint,
        }
    rows = list(
        (
            await session.scalars(
                select(SoftwareHeatSnapshot)
                .where(SoftwareHeatSnapshot.run_id == run.id)
                .order_by(SoftwareHeatSnapshot.monthly_pv.desc(), SoftwareHeatSnapshot.keyword.asc())
                .limit(max(1, min(limit, 1000)))
            )
        ).all()
    )
    spark_runs = list(
        (
            await session.scalars(
                select(SoftwareHeatRun.id)
                .where(
                    SoftwareHeatRun.workspace_id == workspace_id,
                    SoftwareHeatRun.status == "succeeded",
                )
                .order_by(SoftwareHeatRun.started_at.asc())
                .limit(12)
            )
        ).all()
    )
    spark_map: dict[str, list[int]] = {}
    if spark_runs:
        spark_rows = list(
            (
                await session.execute(
                    select(
                        SoftwareHeatSnapshot.software_id,
                        SoftwareHeatSnapshot.monthly_pv,
                        SoftwareHeatSnapshot.run_id,
                    ).where(
                        SoftwareHeatSnapshot.run_id.in_(spark_runs),
                        SoftwareHeatSnapshot.software_id.in_([r.software_id for r in rows]),
                    )
                )
            ).all()
        )
        for software_id, pv, spark_run_id in spark_rows:
            spark_map.setdefault(software_id, []).append((spark_run_id, pv))
    run_order = {rid: idx for idx, rid in enumerate(spark_runs)}
    prev_by_software: dict[str, int] = {}
    if len(spark_runs) >= 2:
        prev_run_id = spark_runs[-2]
        prev_rows = list(
            (
                await session.execute(
                    select(SoftwareHeatSnapshot.software_id, SoftwareHeatSnapshot.monthly_pv)
                    .where(
                        SoftwareHeatSnapshot.run_id == prev_run_id,
                        SoftwareHeatSnapshot.software_id.in_([r.software_id for r in rows]),
                    )
                )
            ).all()
        )
        prev_by_software = {software_id: pv for software_id, pv in prev_rows}

    items = []
    for rank, row in enumerate(rows, start=1):
        series = [pv for _rid, pv in sorted(spark_map.get(row.software_id, []), key=lambda pair: run_order[pair[0]])]
        prev = prev_by_software.get(row.software_id)
        items.append(
            {
                "rank": rank,
                "software_id": row.software_id,
                "name": row.keyword,
                "monthly_pv": row.monthly_pv,
                "status": row.status,
                "prev_pv": prev,
                "sparkline": series,
            }
        )
    return {
        "run": {
            "id": run.id,
            "status": run.status,
            "started_at": run.started_at.isoformat() if run.started_at else None,
            "finished_at": run.finished_at.isoformat() if run.finished_at else None,
            "total_keywords": run.total_keywords,
            "with_data": run.with_data,
            "zero": run.zero,
            "error_count": run.error_count,
            "message": run.message,
        },
        "items": items,
        "updated_at": (run.finished_at or run.started_at).isoformat() if (run.finished_at or run.started_at) else None,
        "settings_hint": {
            "enabled": heat_row.is_enabled,
            "configured": bool(heat_row.cookie_encrypted and heat_row.user_id_encrypted),
        },
    }
