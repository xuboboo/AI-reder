from __future__ import annotations

import asyncio
import csv
import hashlib
import logging
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator

from openpyxl import Workbook, load_workbook
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.algorithms.versions import normalize_version
from app.config import Settings, get_settings
from app.models import ImportBatch, ImportStatus, MonitorSourceType, SoftwareLibraryItem, TaskRecord
from app.services.normalization import normalize_name

logger = logging.getLogger(__name__)

HEADER_ALIASES = {
    "name": {"软件名称", "名称", "软件", "software", "software name", "name", "product"},
    "publisher": {"发布者", "开发商", "厂商", "publisher", "vendor", "developer"},
    "official_url": {"官网", "官方网站", "official url", "official_url", "website", "homepage"},
    "source_type": {"来源类型", "监控类型", "source type", "source_type", "type"},
    "source_ref": {"来源标识", "来源地址", "source ref", "source_ref", "repo", "package id", "feed url"},
    "current_version": {"当前版本", "已知版本", "current version", "current_version", "version"},
    "check_interval_minutes": {"监控间隔分钟", "检查间隔", "频率分钟", "check interval", "check_interval_minutes", "interval"},
    "priority": {"优先级", "priority"},
    "tags": {"标签", "tags", "tag"},
    "aliases": {"别名", "aliases", "alias"},
    "notify_on_update": {"更新通知", "通知", "notify", "notify_on_update"},
    "version_channel": {"版本通道", "channel", "version_channel"},
    "version_path": {"版本字段路径", "version path", "version_path", "json path"},
    "published_at_path": {"发布日期字段路径", "published at path", "published_at_path"},
    "detail_url_path": {"详情地址字段路径", "detail url path", "detail_url_path"},
    "css_selector": {"CSS选择器", "CSS 选择器", "css selector", "css_selector"},
    "version_regex": {"版本正则", "version regex", "version_regex"},
    "notes": {"备注", "notes", "note"},
}
ALIAS_LOOKUP = {alias.casefold().strip(): key for key, aliases in HEADER_ALIASES.items() for alias in aliases}
SOURCE_ALIASES = {
    "自动": MonitorSourceType.AUTO,
    "auto": MonitorSourceType.AUTO,
    "目录": MonitorSourceType.CATALOG,
    "catalog": MonitorSourceType.CATALOG,
    "github": MonitorSourceType.GITHUB,
    "github releases": MonitorSourceType.GITHUB,
    "winget": MonitorSourceType.WINGET,
    "appcast": MonitorSourceType.APPCAST,
    "sparkle": MonitorSourceType.APPCAST,
    "json": MonitorSourceType.JSON,
    "html": MonitorSourceType.HTML,
    "manual": MonitorSourceType.MANUAL,
    "手动": MonitorSourceType.MANUAL,
}


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _split_list(value: Any) -> list[str]:
    if value is None:
        return []
    return [part.strip() for part in str(value).replace("；", ";").replace("，", ",").replace(";", ",").split(",") if part.strip()]


def _bool(value: Any, default: bool = True) -> bool:
    if value is None or str(value).strip() == "":
        return default
    return str(value).strip().casefold() not in {"0", "false", "no", "off", "否", "不", "关闭"}


def _int(value: Any, default: int, minimum: int, maximum: int) -> int:
    try:
        result = int(float(str(value).strip()))
    except (TypeError, ValueError):
        result = default
    return max(minimum, min(maximum, result))


def infer_source_type(source_type: Any, source_ref: str | None, official_url: str | None) -> MonitorSourceType:
    text = str(source_type or "").strip().casefold()
    if text in SOURCE_ALIASES:
        return SOURCE_ALIASES[text]
    ref = (source_ref or "").casefold()
    url = (official_url or "").casefold()
    if "github.com/" in ref or "github.com/" in url:
        return MonitorSourceType.GITHUB
    if ref.endswith(".xml") or "appcast" in ref:
        return MonitorSourceType.APPCAST
    if ref.endswith(".json"):
        return MonitorSourceType.JSON
    return MonitorSourceType.AUTO


def _map_headers(values: Iterable[Any]) -> dict[int, str]:
    mapped: dict[int, str] = {}
    for index, value in enumerate(values):
        key = ALIAS_LOOKUP.get(str(value or "").strip().casefold())
        if key:
            mapped[index] = key
    if "name" not in mapped.values():
        raise ValueError("Excel/CSV 必须包含“软件名称”列")
    return mapped


def iter_tabular_rows(path: Path) -> Iterator[dict[str, Any]]:
    suffix = path.suffix.casefold()
    if suffix in {".xlsx", ".xlsm"}:
        # Guard against zip bombs: cap total uncompressed size and entry count
        # before openpyxl inflates anything.
        with zipfile.ZipFile(path) as archive:
            total = sum(info.file_size for info in archive.infolist())
            if len(archive.infolist()) > 2000 or total > 512 * 1024 * 1024:
                raise ValueError("Excel 文件解压后体积异常，已拒绝解析（疑似 zip bomb）")
        workbook = load_workbook(path, read_only=True, data_only=True)
        sheet = workbook.active
        iterator = sheet.iter_rows(values_only=True)
        try:
            header = next(iterator)
        except StopIteration:
            return
        mapping = _map_headers(header)
        for values in iterator:
            yield {field: values[index] if index < len(values) else None for index, field in mapping.items()}
        workbook.close()
        return
    if suffix == ".csv":
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.reader(handle)
            try:
                header = next(reader)
            except StopIteration:
                return
            mapping = _map_headers(header)
            for values in reader:
                yield {field: values[index] if index < len(values) else None for index, field in mapping.items()}
        return
    raise ValueError("仅支持 .xlsx、.xlsm 和 .csv 文件")


def _drain_tabular_rows(path: Path, cap: int) -> tuple[list[tuple[int, dict[str, Any]]], bool]:
    """Blocking parse of the first 'cap' data rows; run from a thread.

    openpyxl parsing is pure blocking I/O+CPU: draining on the event loop
    (import caps: 25MB / 200k rows) would stall the import worker's loop,
    including its task-lease heartbeat, until the lease expired and the task
    got reclaimed and re-dispatched. Returns the (row_number, row) pairs and
    whether the file has more rows beyond the cap.
    """
    rows: list[tuple[int, dict[str, Any]]] = []
    overflow = False
    for row_number, raw in enumerate(iter_tabular_rows(path), start=2):
        if len(rows) >= cap:
            overflow = True
            break
        rows.append((row_number, raw))
    return rows, overflow


def build_import_template() -> bytes:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "软件监控库"
    headers = [
        "软件名称", "发布者", "官网", "来源类型", "来源标识", "当前版本", "监控间隔分钟", "优先级", "标签", "别名", "更新通知", "版本通道", "版本字段路径", "发布日期字段路径", "详情地址字段路径", "CSS 选择器", "版本正则", "备注"
    ]
    sheet.append(headers)
    sheet.append(["Visual Studio Code", "Microsoft", "https://code.visualstudio.com", "github", "microsoft/vscode", "", 360, 90, "开发工具,编辑器", "VS Code", "是", "stable", "", "", "", "", "", "GitHub Release 监控"])
    sheet.append(["示例 JSON 软件", "Example Inc.", "https://example.com", "json", "https://example.com/update.json", "", 180, 60, "示例", "", "是", "stable", "latest.version", "latest.published_at", "latest.url", "", "", "JSON 路径可用点号"])
    sheet.append(["示例 HTML 软件", "Example Inc.", "https://example.com", "html", "https://example.com/download", "", 360, 50, "示例", "", "否", "stable", "", "", "", ".current-version", r"(?i)version\s*([0-9.]+)", "HTML 提取建议同时配置选择器和正则"])
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = f"A1:{chr(64+len(headers))}{sheet.max_row}"
    widths = [24, 20, 34, 16, 42, 16, 18, 12, 24, 24, 12, 14, 22, 22, 22, 24, 30, 32]
    for index, width in enumerate(widths, start=1):
        sheet.column_dimensions[chr(64 + index)].width = width
    from io import BytesIO
    buffer = BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def _parse_import_row(raw: dict[str, Any], *, default_interval: int, settings: Settings) -> dict[str, Any]:
    name = str(raw.get("name") or "").strip()
    if not name:
        raise ValueError("软件名称为空")
    normalized = normalize_name(name)
    if not normalized:
        raise ValueError("软件名称无法归一化")
    publisher = str(raw.get("publisher") or "").strip() or None
    official_url = str(raw.get("official_url") or "").strip() or None
    source_ref = str(raw.get("source_ref") or "").strip() or None
    source_type = infer_source_type(raw.get("source_type"), source_ref, official_url)
    source_config: dict[str, Any] = {}
    for key in ("version_path", "published_at_path", "detail_url_path", "css_selector", "version_regex"):
        if raw.get(key) not in (None, ""):
            source_config[key] = str(raw[key]).strip()
    return {
        "name": name,
        "normalized_name": normalized,
        "publisher": publisher,
        "official_url": official_url,
        "source_type": source_type,
        "source_ref": source_ref,
        "source_config": source_config,
        "current_version": str(raw.get("current_version") or "").strip() or None,
        "check_interval_minutes": _int(raw.get("check_interval_minutes"), default_interval, settings.monitor_min_interval_minutes, settings.monitor_max_interval_minutes),
        "priority": _int(raw.get("priority"), 50, 0, 100),
        "tags": _split_list(raw.get("tags")),
        "aliases": _split_list(raw.get("aliases")),
        "notify_on_update": _bool(raw.get("notify_on_update"), True),
        "version_channel": str(raw.get("version_channel") or "stable").strip().casefold(),
        "notes": raw.get("notes"),
    }


def _find_in_prefetch(
    parsed: dict[str, Any],
    by_exact: dict[tuple[str, str, str], SoftwareLibraryItem],
    by_name: dict[str, list[SoftwareLibraryItem]],
) -> SoftwareLibraryItem | None:
    normalized = parsed["normalized_name"]
    source_type = parsed["source_type"]
    source_ref = parsed["source_ref"]
    if source_ref:
        return by_exact.get((normalized, source_type.value, source_ref))
    candidates = by_name.get(normalized, [])
    publisher = parsed["publisher"]
    for candidate in candidates:
        if candidate.source_type == source_type and (not publisher or candidate.publisher in {publisher, None}):
            return candidate
    return candidates[0] if len(candidates) == 1 else None


async def _apply_import_chunk(
    session: AsyncSession,
    batch: ImportBatch,
    rows: list[tuple[int, dict[str, Any]]],
    *,
    check_after_import: bool,
) -> tuple[int, int]:
    names = {row["normalized_name"] for _, row in rows}
    existing_rows = list(
        (
            await session.scalars(
                select(SoftwareLibraryItem).where(
                    SoftwareLibraryItem.workspace_id == batch.workspace_id,
                    SoftwareLibraryItem.normalized_name.in_(names),
                )
            )
        ).all()
    )
    by_exact: dict[tuple[str, str, str], SoftwareLibraryItem] = {}
    by_name: dict[str, list[SoftwareLibraryItem]] = {}
    for item in existing_rows:
        by_name.setdefault(item.normalized_name, []).append(item)
        if item.source_ref:
            by_exact[(item.normalized_name, item.source_type.value, item.source_ref)] = item

    created = updated = 0
    now = utcnow()
    for _, parsed in rows:
        item = _find_in_prefetch(parsed, by_exact, by_name)
        if item is None:
            item = SoftwareLibraryItem(
                workspace_id=batch.workspace_id,
                name=parsed["name"],
                normalized_name=parsed["normalized_name"],
                publisher=parsed["publisher"],
                official_url=parsed["official_url"],
                source_type=parsed["source_type"],
                source_ref=parsed["source_ref"],
                source_config=parsed["source_config"],
                current_version=parsed["current_version"],
                normalized_version=normalize_version(parsed["current_version"]),
                check_interval_minutes=parsed["check_interval_minutes"],
                priority=parsed["priority"],
                tags=parsed["tags"],
                aliases=parsed["aliases"],
                notify_on_update=parsed["notify_on_update"],
                version_channel=parsed["version_channel"],
                metadata_json={"notes": parsed["notes"], "import_batch_id": batch.id},
                created_by_user_id=batch.created_by_user_id,
                next_check_at=now if check_after_import else now + timedelta(minutes=parsed["check_interval_minutes"]),
            )
            session.add(item)
            by_name.setdefault(item.normalized_name, []).append(item)
            if item.source_ref:
                by_exact[(item.normalized_name, item.source_type.value, item.source_ref)] = item
            created += 1
        else:
            item.name = parsed["name"]
            item.publisher = parsed["publisher"] or item.publisher
            item.official_url = parsed["official_url"] or item.official_url
            item.source_type = parsed["source_type"]
            item.source_ref = parsed["source_ref"] or item.source_ref
            item.source_config = {**(item.source_config or {}), **parsed["source_config"]}
            item.check_interval_minutes = parsed["check_interval_minutes"]
            item.priority = parsed["priority"]
            item.tags = sorted(set((item.tags or []) + parsed["tags"]))
            item.aliases = sorted(set((item.aliases or []) + parsed["aliases"]))
            item.notify_on_update = parsed["notify_on_update"]
            item.version_channel = parsed["version_channel"]
            if parsed["current_version"] and not item.current_version:
                item.current_version = parsed["current_version"]
                item.normalized_version = normalize_version(parsed["current_version"])
            item.metadata_json = {**(item.metadata_json or {}), "notes": parsed["notes"], "last_import_batch_id": batch.id}
            if check_after_import:
                item.next_check_at = min(item.next_check_at, now)
            updated += 1
    await session.flush()
    return created, updated


async def process_import_task(session: AsyncSession, task: TaskRecord, settings: Settings | None = None) -> dict[str, Any]:
    settings = settings or get_settings()
    batch_id = str(task.payload_json["import_batch_id"])
    batch = await session.get(ImportBatch, batch_id)
    if batch is None:
        raise ValueError("导入批次不存在")
    path = Path(batch.storage_path)
    if not path.exists():
        raise FileNotFoundError(path)
    batch.status = ImportStatus.PROCESSING
    batch.started_at = batch.started_at or utcnow()
    await session.commit()

    errors: list[dict[str, Any]] = []
    created = updated = skipped = total = valid = error_count = 0
    options = batch.options_json or {}
    default_interval = _int(options.get("default_interval_minutes"), settings.monitor_default_interval_minutes, settings.monitor_min_interval_minutes, settings.monitor_max_interval_minutes)
    check_after_import = bool(options.get("check_after_import", True))
    chunk: list[tuple[int, dict[str, Any]]] = []

    async def flush_chunk() -> None:
        nonlocal created, updated, chunk
        if not chunk:
            return
        chunk_created, chunk_updated = await _apply_import_chunk(
            session,
            batch,
            chunk,
            check_after_import=check_after_import,
        )
        created += chunk_created
        updated += chunk_updated
        batch.total_rows = total
        batch.valid_rows = valid
        batch.imported_rows = created
        batch.updated_rows = updated
        batch.skipped_rows = skipped
        batch.error_rows = error_count
        batch.errors_json = errors
        await session.commit()
        chunk = []

    try:
        # Parse off the event loop (see _drain_tabular_rows): the async loop
        # stays free for the lease heartbeat while openpyxl/CSV crunches.
        rows, overflow = await asyncio.to_thread(_drain_tabular_rows, path, settings.import_max_rows)
        for row_number, raw in rows:
            total += 1
            try:
                parsed = _parse_import_row(raw, default_interval=default_interval, settings=settings)
                chunk.append((row_number, parsed))
                valid += 1
            except Exception as exc:
                skipped += 1
                error_count += 1
                if len(errors) < 500:
                    errors.append({"row": row_number, "name": str(raw.get("name") or "")[:200], "error": str(exc)[:1000]})
            if len(chunk) >= settings.import_batch_commit_size:
                await flush_chunk()
        if overflow:
            error_count += 1
            errors.append({"row": (rows[-1][0] + 1) if rows else 2, "error": f"超过最大行数 {settings.import_max_rows}"})
        await flush_chunk()
        batch.total_rows = min(total, settings.import_max_rows)
        batch.valid_rows = valid
        batch.imported_rows = created
        batch.updated_rows = updated
        batch.skipped_rows = skipped
        batch.error_rows = error_count
        batch.errors_json = errors
        batch.finished_at = utcnow()
        batch.status = ImportStatus.SUCCEEDED if not error_count else (ImportStatus.PARTIAL if valid else ImportStatus.FAILED)
        await session.commit()
        return {"batch_id": batch.id, "total": batch.total_rows, "created": created, "updated": updated, "skipped": skipped, "errors": error_count}
    except Exception as exc:
        await session.rollback()
        batch = await session.get(ImportBatch, batch_id)
        if batch is not None:
            batch.status = ImportStatus.FAILED
            batch.finished_at = utcnow()
            batch.error_rows = max(batch.error_rows, 1)
            batch.errors_json = [*(batch.errors_json or [])[:499], {"row": None, "error": str(exc)[:1000]}]
            await session.commit()
        raise

