"""Operator-approved daily snapshots. No upstream HTTP or notification sends."""
from __future__ import annotations

import hashlib
import io
import math
import os
import re
import unicodedata
import uuid
import zipfile
import zlib
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path

from defusedxml.common import DefusedXmlException
from defusedxml.ElementTree import ParseError
from lxml.etree import XMLSyntaxError
from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException
from openpyxl.xml import DEFUSEDXML
from sqlalchemy import and_, insert, or_, select, text, func
from rapidfuzz.fuzz import ratio

from app.algorithms.versions import version_is_newer, versions_equal
from app.models import (
    DiscoveryEvent,
    EventType,
    SourceState,
    StoreListing,
    YingyongbaoCheck,
    YingyongbaoImport,
    YingyongbaoImportEvent,
)
from app.services.normalization import normalize_name, stable_fingerprint
from app.services.yingyongbao_page_types import huajun_mapping, UNKNOWN_PAGE_TYPE, PAGE_TYPES, mapping_revision_for, mapping_pair_valid
from app.timeutil import ensure_utc, utcnow

HEADERS = ("华军id", "华军软件名称", "应用标识(package)", "应用宝URL", "应用宝名称",
           "应用宝最新版本号", "昨日版本号", "应用宝更新时间", "核对结果")
STATUSES = {"今日有更新/升级": "updated", "无更新（记录版本号）": "unchanged",
            "应用宝未收录/已下架": "unavailable", "抓取失败(待重跑)": "failed",
            "本轮未覆盖(限流待补)": "pending", "新补核对(无昨日基线)": "baseline"}
SUCCESS_STATUSES = frozenset({"updated", "unchanged", "baseline"})
PACKAGE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+")
MAX_BYTES = 20 * 1024 * 1024
MAX_SUMMARY_ROWS = 1000


def daily_version(value):
    if not value:
        return None
    text = unicodedata.normalize("NFKC", value).strip()
    # Normalize formatting without trimming a real build suffix such as (456).
    text = re.sub(r"^[vV](?=[\d.:#\-\s])\s*[:#\-]?\s*", "", text).strip()
    return text or None


def mapping_quality(record) -> dict:
    """Workbook package identity is exact; names only gate business-ID attachment.

    A low score is a review signal, never authority to invent a replacement ID.
    Original workbook/check rows remain available for operator review.
    """
    app_name = record.get("app_name") if isinstance(record, dict) else record.app_name
    huajun_name = record.get("huajun_name") if isinstance(record, dict) else record.huajun_name
    left, right = normalize_name(app_name or ""), normalize_name(huajun_name or "")
    score = ratio(left, right) / 100 if left and right else 0.0
    page_type=record.get('page_type') if isinstance(record,dict) else getattr(record,'page_type',None)
    if page_type in PAGE_TYPES:
        return {"mapping_status":"matched","mapping_score":1.0}
    return {"mapping_status": "matched" if score >= 0.75 else "ambiguous", "mapping_score": round(score, 4)}


@dataclass
class DailyWorkbook:
    sha256: str
    checked_at: datetime
    rows: list[dict]
    authoritative_mappings: bool = False
    mapping_revision: str | None = None
    source_format: str = 'manual_list_v1'
    source_summary: dict = field(default_factory=dict)


def _text(value, maximum, *, required=False):
    if value is None:
        if required:
            raise ValueError("必填单元格为空")
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError("单元格不能是无限值或非数字值")
        value = str(int(value)) if value == int(value) else str(value)
    if not isinstance(value, str):
        raise ValueError("单元格必须是文本")  # noqa: TRY004 - workbook validation uses ValueError for HTTP 400
    value = value.strip()
    if not value and required:
        raise ValueError("必填单元格为空")
    if value.startswith("=") or len(value) > maximum or any(ord(c) < 32 for c in value):
        raise ValueError("单元格包含公式、控制字符或超过长度限制")
    return value or None


def _version(value):
    # Excel numeric cells can erase significant trailing zeroes (2.0 -> 2).
    # Keep numeric business IDs supported while requiring version text.
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("版本号不能是无限值或非数字值")
    if value is not None and not isinstance(value, str):
        raise ValueError("版本号必须使用文本，避免丢失版本精度")
    return daily_version(_text(value, 200))


def _corrected_record(row):
    """Validate the ten-column operator identity/observation row."""
    if len(row)>10:
        raise ValueError('订正版最多十列')
    row=(*row,*((None,)*(10-len(row))))
    hid=_text(row[0],100,required=True)
    if not hid.isascii() or not hid.isdigit() or int(hid)<=0:
        raise ValueError('华军id必须为正整数')
    package=_text(row[2],300,required=True)
    kind=_text(row[3],32,required=True)
    if kind not in PAGE_TYPES:
        raise ValueError('未知页面类型，只支持Android软件、移动电脑版或旧称安卓')
    status_text=_text(row[9],100,required=True)
    if status_text not in STATUSES:
        raise ValueError(f'未知核对结果：{status_text}')
    status=STATUSES[status_text];version=_version(row[6]);valid=bool(PACKAGE.fullmatch(package))
    if status in SUCCESS_STATUSES and (not version or not re.search(r'\d',version)):
        raise ValueError('成功核对行必须有版本号')
    if status in {'unavailable','failed','pending'} and version:
        raise ValueError('未收录、失败或待补查行不能包含成功版本')
    baseline=_version(row[7])
    if status=='baseline' and baseline is not None:
        raise ValueError('新补核对(无昨日基线)行不能包含昨日版本号')
    url=_text(row[4],2000)
    if valid and url!=f'https://sj.qq.com/appdetail/{package}':
        raise ValueError('详情URL与包名不一致')
    return {'huajun_id':hid,'huajun_name':_text(row[1],500,required=True),'package_name':package,
        'page_type':kind,'detail_url':url if valid else None,'app_name':_text(row[5],500),
        'version':version,'baseline_version':baseline,'upstream_updated_on':_text(row[8],100),
        'status':status,'status_text':status_text,'package_valid':valid}


def _summary_column_day(value):
    if isinstance(value,datetime):return value.date()
    if isinstance(value,date):return value
    if isinstance(value,str):
        text=value.strip()
        match=re.fullmatch(r'(\d{4})[./-](\d{1,2})[./-](\d{1,2})',text)
        if match is None:match=re.fullmatch(r'(\d{4})年(\d{1,2})月(\d{1,2})日',text)
        if match:return date(*(int(part) for part in match.groups()))
    return None


def _corrected_summary_rows(sheet):
    # Never silently truncate a summary: a later metric can contradict an
    # earlier one. Bound logical rows, including sparse gaps, while streaming.
    sheet.reset_dimensions()
    for number,row in enumerate(sheet.iter_rows(values_only=True),1):
        if number>MAX_SUMMARY_ROWS:raise ValueError('核对汇总最多1000行，不能忽略超出范围的内容')
        yield row


def _corrected_summary_values(sheet,day,count_labels):
    column=1
    current_labels={'本轮','本轮值','本轮数值','本次','本次值','本次数值','今日','今日值',
                    '当日','当日值','本日','当前','当前值','数值'}
    for row in _corrected_summary_rows(sheet):
        key=row[0] if row else None
        if isinstance(key,str):key=key.strip()
        if key is None or key=='':continue  # Visual spacers do not change a table's columns.
        if isinstance(key,str) and '对比' in key:
            try:
                dates=[(i,_summary_column_day(value)) for i,value in enumerate(row[1:],1)]
            except ValueError as exc:
                raise ValueError('汇总对比区存在无效日期列') from exc
            dated=any(value is not None for _,value in dates)
            headings=[value for value in row[1:] if value is not None]
            if key.startswith('与') or dated or len(headings)>1:
                if dated:
                    matches=[i for i,value in dates if value==day]
                    if len(matches)!=1:
                        raise ValueError(f'汇总对比区须包含唯一的核对日期列（{day.isoformat()}）')
                    column=matches[0]
                elif not headings:
                    column=1  # A legacy title without column headings.
                else:
                    matches=[i for i,value in enumerate(row[1:],1)
                        if isinstance(value,str) and value.strip() in current_labels]
                    if len(matches)!=1:
                        raise ValueError('汇总对比区未明确唯一的本轮日期或本轮列，不能回退到历史列')
                    column=matches[0]
                continue
        if (key not in count_labels and not any(value is not None for value in row[1:])) or (
                key=='指标' and len(row)>1 and isinstance(row[1],str) and row[1].strip()=='数值'):
            column=1
        selected=1 if key=='核对基准日期' else column
        yield key,row[selected] if len(row)>selected else None


def _summary_report_day(summary):
    values=[row[1] for row in summary if isinstance(row[0],str) and row[0].strip()=='核对基准日期']
    try:days=[_summary_column_day(value) for value in values]
    except ValueError as exc:raise ValueError('汇总核对基准日期无效') from exc
    if not days or any(day is None for day in days):raise ValueError('汇总核对基准日期必须为有效日期')
    if len(set(days))!=1:raise ValueError('汇总核对基准日期重复且不一致')
    return days[0]


def _parse_corrected_book(book,content,sheet_name):
    summary=[(row[0] if row else None,row[1] if len(row)>1 else None)
        for row in _corrected_summary_rows(book['核对汇总'])]
    day=_summary_report_day(summary)
    row_total_labels=('原表总行数','原表行数','原表行数（明细保留全部行）','全部核对结果 明细行数')
    count_labels=set(row_total_labels).union(
        ('去重后应用数','去重后应用数 / 本轮核对范围','成功抓取 / 在架（唯一包名）','在架(有版本号)',
         '本轮已核对','本轮抓取失败','本次待核对行数','本次待核对唯一包名'),
        STATUSES,(label+'（唯一包名）' for label in STATUSES))
    declared={}
    for key,count in _corrected_summary_values(book['核对汇总'],day,count_labels):
        if key is None:continue
        if key in count_labels and key in declared and (
                count!=declared[key] or isinstance(count,bool) or isinstance(declared[key],bool)):
            raise ValueError(f'汇总“{key}”重复指标不一致')
        declared[key]=count
    local=timezone(timedelta(hours=8));checked_at=datetime.combine(day,datetime.min.time(),local)
    title=str(summary[0][0]) if summary else ''
    window=re.search(r'\b\d{1,2}:\d{2}\s*[-—~至]\s*(\d{1,2}):(\d{2})',title)
    if window:checked_at=checked_at.replace(hour=int(window[1]),minute=int(window[2]))
    if checked_at>utcnow().astimezone(local)+timedelta(minutes=5):raise ValueError('核对时间不能在未来')
    headers=(*HEADERS[:3],'页面类型',*HEADERS[3:])
    def read(name):
        sheet=book[name]
        if (sheet.max_column or 0)>10 or (sheet.max_row or 0)>100001:raise ValueError('订正版最多十列、100000行')
        sheet.reset_dimensions();iterator=sheet.iter_rows(values_only=True)
        header=tuple(next(iterator,()))
        if header not in {headers,(*HEADERS[:3],'华军类型',*HEADERS[3:])}:raise ValueError('订正版十列列名或顺序不匹配')
        result=[]
        for number,row in enumerate(iterator,2):
            if number>100001:raise ValueError('订正版最多100000行')
            if not any(v is not None for v in row):continue
            try:result.append(_corrected_record(row))
            except ValueError as exc:raise ValueError(f'{name}第{number}行：{exc}') from exc
        return result
    records=read(sheet_name)
    if not records:raise ValueError('订正版完整表为空')
    if len({r['huajun_id'] for r in records})!=len(records):raise ValueError('订正版存在重复华军ID')
    # Full exports may name the same row count differently. Require an
    # explicit total and validate every supplied alias; never infer a missing
    # total from the detail table or let a second label hide a contradiction.
    totals=[declared[label] for label in row_total_labels if label in declared]
    if not totals or any(isinstance(count,bool) or count!=len(records) for count in totals):
        raise ValueError('汇总原表总行数与订正版完整表不一致')
    packages={}
    for r in records:
        observation=tuple(r[k] for k in ('app_name','version','baseline_version','upstream_updated_on','status'))
        if r['package_name'] in packages and packages[r['package_name']]!=observation:raise ValueError('同一包名的版本或状态冲突')
        packages[r['package_name']]=observation
    if '本次新增核对明细' not in book.sheetnames:
        counts=Counter(value[-1] for value in packages.values())
        expected={'去重后应用数':len(packages),
                  '去重后应用数 / 本轮核对范围':len(packages),
                  '成功抓取 / 在架（唯一包名）':sum(counts[status] for status in SUCCESS_STATUSES),
                  '在架(有版本号)':sum(counts[status] for status in SUCCESS_STATUSES),
                  '本轮已核对':len(packages)-counts['pending'],
                  '本轮抓取失败':counts['failed'],
                  **{label+'（唯一包名）':counts[status] for label,status in STATUSES.items()},
                  **{label:counts[status] for label,status in STATUSES.items()}}
        for label,value in expected.items():
            if label in declared and (isinstance(declared[label],bool) or declared[label]!=value):
                raise ValueError(f'汇总“{label}”与按包名去重后的核对记录不一致，请上传完整表')
    if '本次新增核对明细' in book.sheetnames:
        subset=read('本次新增核对明细');full={(r['huajun_id'],r['package_name']):r for r in records}
        if any(full.get((r['huajun_id'],r['package_name']))!=r for r in subset):raise ValueError('新增明细与完整表不一致')
        if declared.get('本次待核对行数')!=len(subset) or declared.get('本次待核对唯一包名')!=len({r['package_name'] for r in subset}):
            raise ValueError('新增子集汇总数量不一致')
        counts=Counter(r['status'] for r in subset)
        if any(declared.get(label,0)!=counts[status] for label,status in STATUSES.items()):raise ValueError('新增子集状态汇总不一致')
        if '本次今日有更新' in book.sheetnames:
            updated=read('本次今日有更新')
            if sorted(updated,key=lambda r:r['huajun_id'])!=sorted([r for r in subset if r['status']=='updated'],key=lambda r:r['huajun_id']):
                raise ValueError('新增更新子表与完整明细不一致')
    return DailyWorkbook(hashlib.sha256(content).hexdigest(),checked_at.astimezone(UTC),records,
        authoritative_mappings=True,mapping_revision=mapping_revision_for(records))


def open_safe_workbook(content: bytes):
    if not DEFUSEDXML:
        raise ValueError("安全XML解析未启用，请安装锁定依赖并重启服务")
    if not content or len(content) > MAX_BYTES:
        raise ValueError("请上传不超过20MB的xlsx文件")
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as z:
            if sum(f.file_size for f in z.infolist()) > 250 * 1024 * 1024:
                raise ValueError("工作簿解压后过大")
            if any(f.compress_type not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}
                   or f.flag_bits & (0x1 | 0x20 | 0x40) for f in z.infolist()):
                raise ValueError("工作簿必须使用未加密的标准ZIP压缩")
        return load_workbook(io.BytesIO(content), read_only=True, data_only=False, keep_links=False)
    except (zipfile.BadZipFile, KeyError, OSError, ParseError, InvalidFileException,
            DefusedXmlException, ValueError, XMLSyntaxError, zlib.error, EOFError, NotImplementedError) as exc:
        raise ValueError("无法读取xlsx工作簿：内容损坏或包含不安全XML") from exc
def parse_daily_workbook(content: bytes) -> DailyWorkbook:
    book = open_safe_workbook(content)
    try:
        corrected=next((name for name in ('完整表(已补填)','全部核对','完整表') if name in book.sheetnames),None)
        if corrected:
            if '核对汇总' not in book.sheetnames:raise ValueError('缺少核对汇总，请上传已补填的完整订正版，不要上传含公式的原始表')
            return _parse_corrected_book(book,content,corrected)
        if "全部核对结果" not in book.sheetnames or "核对汇总" not in book.sheetnames:
            raise ValueError("缺少“全部核对结果”或“核对汇总”工作表")
        summary=[(row[0] if row else None,row[1] if len(row)>1 else None)
            for row in _corrected_summary_rows(book['核对汇总'])]
        day=_summary_report_day(summary)
        local = timezone(timedelta(hours=8))
        checked_at = datetime.combine(day, datetime.min.time(), local)
        # Use the explicitly recorded end of the source capture window, when available.
        title = str(summary[0][0]) if summary else ""
        window = re.search(r"\b\d{1,2}:\d{2}\s*[-—~至]\s*(\d{1,2}):(\d{2})", title)
        if window:
            checked_at = checked_at.replace(hour=int(window[1]), minute=int(window[2]))
        if checked_at > utcnow().astimezone(local) + timedelta(minutes=5):
            raise ValueError("核对时间不能在未来")
        sheet = book["全部核对结果"]
        if (sheet.max_column or 0) > 10 or (sheet.max_row or 0) > 100001:
            raise ValueError("全部核对结果最多九列、100000条数据，请检查工作表范围")
        # Exporters can leave a stale, too-small dimension. Read the actual
        # XML rows, retaining our own row/column bounds instead of truncating.
        sheet.reset_dimensions()
        rows = sheet.iter_rows(values_only=True)
        header=tuple(next(rows,()))
        if header in {(*HEADERS[:3],'页面类型',*HEADERS[3:]),(*HEADERS[:3],'华军类型',*HEADERS[3:])}:
            return _parse_corrected_book(book,content,'全部核对结果')
        if header != HEADERS:
            raise ValueError("全部核对结果的九列列名或顺序不匹配")
        parsed, seen, packages = [], {}, {}
        for number, row in enumerate(rows, 2):
            if number > 100001:
                raise ValueError("单次最多导入100000行")
            if len(row) > 9:
                raise ValueError(f"第{number}行：全部核对结果最多九列")
            if not any(v is not None for v in row):
                continue
            row = (*row, *((None,) * (9 - len(row))))
            try:
                hid = _text(row[0], 100, required=True)
                if not hid.isdigit():
                    raise ValueError("华军id必须是数字标识")
                package = _text(row[2], 300, required=True)
                status_text = _text(row[8], 100, required=True)
                if status_text not in STATUSES:
                    raise ValueError(f"未知核对结果：{status_text}")
                status = STATUSES[status_text]
                version = _version(row[5])
                if status in SUCCESS_STATUSES and (not version or not re.search(r"\d", version)):
                    raise ValueError("成功核对行必须有版本号")
                if status in {"unavailable", "failed", "pending"} and version:
                    raise ValueError("未收录、失败或待补查行不能包含成功版本")
                baseline = _version(row[6])
                if status == 'baseline' and baseline is not None:
                    raise ValueError('新补核对(无昨日基线)行不能包含昨日版本号')
                valid = bool(PACKAGE.fullmatch(package))
                url = _text(row[3], 2000)
                if valid and url != f"https://sj.qq.com/appdetail/{package}":
                    raise ValueError("详情URL与包名不一致")
                record = {"huajun_id": hid, "huajun_name": _text(row[1], 500, required=True),
                    "package_name": package, "detail_url": url if valid else None,
                    "app_name": _text(row[4], 500), "version": version,
                    "baseline_version": baseline, "upstream_updated_on": _text(row[7], 100),
                    "status": status, "status_text": status_text, "package_valid": valid}
                key = (hid, package)
                if key in seen:
                    if seen[key] != record:
                        raise ValueError("同一华军ID和包名存在冲突")
                    continue
                signature = (record["app_name"], version, record["baseline_version"], record["upstream_updated_on"], status)
                if package in packages and packages[package] != signature:
                    raise ValueError("同一包名的版本或状态冲突")
                packages[package] = signature
                seen[key] = record
                parsed.append(record)
            except (ValueError, IndexError) as exc:
                raise ValueError(f"第{number}行：{exc}") from exc
        if not parsed:
            raise ValueError("全部核对结果为空")
        # The source summary counts applications by package, while detail
        # rows count Huajun mappings. Reconcile both grains: a partial export
        # can otherwise pass a recomputed row count and replace a full snapshot.
        package_statuses = Counter(signature[-1] for signature in packages.values())
        expected_counts = {"原表行数": len(parsed), "去重后应用数": len(packages),
                           "本轮抓取失败": package_statuses['failed'],
                           **{label: package_statuses[status] for label, status in STATUSES.items()}}
        declared_counts={}
        for label,count in _corrected_summary_values(book['核对汇总'],day,set(expected_counts)):
            if label not in expected_counts:continue
            if label in declared_counts and (count!=declared_counts[label]
                    or isinstance(count,bool) or isinstance(declared_counts[label],bool)):
                raise ValueError(f'汇总“{label}”重复指标不一致')
            declared_counts[label]=count
        for label, expected in expected_counts.items():
            if label in declared_counts and (isinstance(declared_counts[label],bool) or declared_counts[label]!=expected):
                if label == "原表行数":
                    raise ValueError("汇总原表行数与全部核对结果行数不一致，请上传完整表")
                raise ValueError(f"汇总“{label}”与按包名去重后的核对记录不一致，请上传完整表")
        return DailyWorkbook(hashlib.sha256(content).hexdigest(), checked_at.astimezone(UTC), parsed)
    except (KeyError, TypeError, OverflowError, ParseError, zipfile.BadZipFile, DefusedXmlException,
            XMLSyntaxError, zlib.error, EOFError, NotImplementedError) as exc:
        raise ValueError("工作簿内容损坏或单元格类型不正确") from exc
    finally:
        book.close()


def archive_daily_workbook(directory: Path, workbook: DailyWorkbook, content: bytes) -> Path:
    """Atomic source evidence; repair a previous interrupted/corrupt copy."""
    if hashlib.sha256(content).hexdigest() != workbook.sha256:
        raise ValueError("归档内容摘要与已验证工作簿不一致")
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / f"{workbook.sha256}.xlsx"
    if (target.exists() and target.stat().st_size == len(content)
            and hashlib.sha256(target.read_bytes()).hexdigest() == workbook.sha256):
        return target
    temporary = directory / f".{workbook.sha256}.{uuid.uuid4().hex}.tmp"
    try:
        with temporary.open("xb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)
    return target


async def latest_mapping_authority(session):
    return await session.scalar(select(YingyongbaoImport).where(
        YingyongbaoImport.summary['authoritative_mappings'].as_boolean().is_(True)
    ).order_by(YingyongbaoImport.imported_at.desc(),YingyongbaoImport.id.desc()).limit(1))


async def import_daily_workbook(session, workbook: DailyWorkbook, filename: str) -> tuple[YingyongbaoImport, bool]:
    # All operator imports serialize on the existing source row; PG row locks
    # also keep crawler writes from being lost when listing rows are locked below.
    if session.bind.dialect.name == "postgresql":
        await session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": 202610300025})
    await session.scalar(select(SourceState).where(SourceState.source == "yingyongbao").with_for_update())
    existing = await session.scalar(select(YingyongbaoImport).where(YingyongbaoImport.sha256 == workbook.sha256))
    if existing:
        if existing.kind != 'updates':raise ValueError('该文件已作为新软件名单导入，请使用对应导入入口')
        return existing, True
    latest = await session.scalar(select(YingyongbaoImport).order_by(
        func.coalesce(YingyongbaoImport.sequence_at,YingyongbaoImport.checked_at).desc(),
        YingyongbaoImport.imported_at.desc(),YingyongbaoImport.id.desc()).where(YingyongbaoImport.kind=='updates').limit(1))
    sequence_at=workbook.checked_at
    if latest and ensure_utc(latest.sequence_at or latest.checked_at)>workbook.checked_at:
        zone=timezone(timedelta(hours=8))
        if workbook.authoritative_mappings and ensure_utc(latest.checked_at).astimezone(zone).date()==workbook.checked_at.astimezone(zone).date():
            sequence_at=ensure_utc(latest.sequence_at or latest.checked_at)
        else:raise ValueError("核对时间早于已入库快照，请上传最新核对表")
    authority=await latest_mapping_authority(session)
    revision=workbook.mapping_revision
    input_rows=[dict(r) for r in workbook.rows]
    if not workbook.authoritative_mappings and authority:
        reference={(r.huajun_id,r.package_name):r.page_type for r in (await session.scalars(
            select(YingyongbaoCheck).where(YingyongbaoCheck.import_id==authority.id))).all()}
        for row in input_rows:
            pair=(row['huajun_id'],row['package_name'])
            if pair not in reference:raise ValueError('旧表华军映射不在订正版基线，请使用含页面类型的完整表更新映射')
            row['page_type']=reference[pair]
        revision=authority.summary['mapping_revision']
    elif not workbook.authoritative_mappings:
        for row in input_rows:
            if mapping_pair_valid(row['huajun_id'],row['package_name']) is False:
                raise ValueError('华军映射与订正版不一致，请使用含页面类型的完整表')
    grouped = defaultdict(list)
    for row in input_rows:
        grouped[row["package_name"]].append(row)
    now = utcnow()
    batch = YingyongbaoImport(id=str(uuid.uuid4()), sha256=workbook.sha256,
        filename=Path(filename.replace("\\", "/")).name[:500], checked_at=workbook.checked_at,
        sequence_at=sequence_at,imported_at=now, summary={})
    session.add(batch)
    await session.flush()
    counts = dict(Counter(r["status"] for r in workbook.rows))
    stats = {"rows": len(workbook.rows), "packages": len(grouped), "status_counts": counts,
             "new_listings": 0, "catalog_versions_written": 0, "events_created": 0,
             "version_events_created": 0, "metadata_events_created": 0,
             "events_reused":0,
             "ambiguous_mapping_rows": sum(mapping_quality(r)["mapping_status"] == "ambiguous" for r in input_rows),
             "invalid_package_rows": sum(not r["package_valid"] for r in workbook.rows)}
    if revision:
        stats.update(mapping_revision=revision,authoritative_mappings=workbook.authoritative_mappings,
            mapping_reference_import_id=batch.id if workbook.authoritative_mappings else authority.id)
    # Stable lock order across processes. Only lock this source's catalog.
    listings = {r.store_item_id: r for r in (await session.scalars(select(StoreListing).where(
        StoreListing.source == "yingyongbao").order_by(StoreListing.id).with_for_update()
        .execution_options(populate_existing=True))).all()}
    day_start = workbook.checked_at.astimezone(timezone(timedelta(hours=8))).replace(hour=0, minute=0, second=0, microsecond=0).astimezone(UTC)
    announced_query = select(DiscoveryEvent.listing_id, DiscoveryEvent.new_version,DiscoveryEvent.id).join(
        StoreListing, DiscoveryEvent.listing_id == StoreListing.id).outerjoin(
        YingyongbaoImport, YingyongbaoImport.id == DiscoveryEvent.manual_import_id).where(StoreListing.source == "yingyongbao",
        DiscoveryEvent.event_type.in_([EventType.STORE_VERSION_CHANGED, EventType.STORE_METADATA_CHANGED]),
        or_(and_(DiscoveryEvent.manual_import_id.is_(None), DiscoveryEvent.created_at >= day_start,
                 DiscoveryEvent.created_at < day_start + timedelta(days=1)),
            and_(YingyongbaoImport.checked_at >= day_start,
                 YingyongbaoImport.checked_at < day_start + timedelta(days=1))))
    announced_query=announced_query.order_by(DiscoveryEvent.created_at.desc(),DiscoveryEvent.id.desc())
    announced_rows=(await session.execute(announced_query)).all()
    announced = defaultdict(list)
    announced_refs=defaultdict(list)
    for listing_id, version,event_id in announced_rows:
        announced[listing_id].append(daily_version(version))
        announced_refs[listing_id].append((daily_version(version),event_id))
    if workbook.authoritative_mappings:
        for package,listing in listings.items():
            if package not in grouped and (listing.raw_metadata or {}).get('manual_daily_check'):
                listing.raw_metadata={**listing.raw_metadata,'huajun_mappings':[],'manual_huajun_mappings':[],
                    'manual_mapping_status':'removed','mapping_revision':revision}
    checks = []
    for package, records in grouped.items():
        first = records[0]
        listing = listings.get(package)
        success = first["package_valid"] and first["status"] in SUCCESS_STATUSES
        if listing is None and success:
            name = first["app_name"] or first["huajun_name"]
            listing = StoreListing(id=str(uuid.uuid4()), source="yingyongbao", store_item_id=package,
                name=name, normalized_name=normalize_name(name), detail_url=first["detail_url"],
                os_claimed="Android", content_fingerprint=stable_fingerprint({"package": package}),
                first_seen_at=now, last_seen_at=now, raw_metadata={"monitor_mode": "manual_import", "first_seen_announced": True}, is_active=True)
            session.add(listing)
            listings[package] = listing
            stats["new_listings"] += 1
        if listing is not None:
            meta = dict(listing.raw_metadata or {})
            previous = meta.get("manual_daily_check") or {}
            # Carry forward proof from already imported workbooks, including
            # legacy rows, before replacing the latest attempt with a failure.
            if (not meta.get("manual_daily_version_baseline")
                    and previous.get("status") in SUCCESS_STATUSES
                    and previous.get("version")
                    and versions_equal(previous["version"], listing.version_claimed)):
                meta["manual_daily_version_baseline"] = dict(previous)
            old_mappings = [] if workbook.authoritative_mappings else list(meta.get("huajun_mappings") or [])
            rejected_ids = {r["huajun_id"] for r in records if mapping_quality(r)["mapping_status"] == "ambiguous"}
            old_mappings = [m for m in old_mappings if m.get("huajun_id") not in rejected_ids]
            mapped = {m["huajun_id"] for m in old_mappings}
            for record in records:
                if mapping_quality(record)["mapping_status"] != "matched":
                    continue
                if record["huajun_id"] not in mapped:
                    old_mappings.append(huajun_mapping(record))
                    mapped.add(record["huajun_id"])
                else:
                    incoming_mapping = huajun_mapping(record)
                    if incoming_mapping["page_type"] != UNKNOWN_PAGE_TYPE:
                        old_mappings = [incoming_mapping if m["huajun_id"] == record["huajun_id"] else m for m in old_mappings]
            meta["huajun_mappings"] = old_mappings
            meta["manual_huajun_mappings"] = [huajun_mapping(r) for r in records if mapping_quality(r)["mapping_status"] == "matched"]
            if revision:meta.update(mapping_revision=revision,manual_mapping_status='current')
            meta["manual_daily_check"] = {"import_id": batch.id, "checked_at": workbook.checked_at.isoformat(),
                "status": first["status"], "version": first["version"], "source_sha256": workbook.sha256}
            listing.raw_metadata = meta
        if success:
            incoming, old = daily_version(first["version"]), listing.version_claimed
            # A later automatic verification or a newer catalog version wins.
            later_detail = listing.detail_verified_at and ensure_utc(listing.detail_verified_at) > workbook.checked_at
            # Some stores use ordered custom suffixes (3.6pe -> 3.6pf).
            # Incomparable does not mean older: a newer operator snapshot is
            # authoritative unless the catalog version is provably newer.
            stale_version = old and old != incoming and version_is_newer(old, incoming)
            if not later_detail and not stale_version:
                listing.version_claimed = incoming
                listing.last_seen_at = now
                listing.is_active = True
                listing.pending_version_bump = None
                listing.raw_metadata = {**listing.raw_metadata,
                    "manual_daily_version_baseline": dict(listing.raw_metadata["manual_daily_check"])}
                if incoming != old:
                    stats["catalog_versions_written"] += 1
            # The workbook's "updated" means either a version upgrade or a
            # same-version upstream republish. Preserve that source meaning;
            # unchanged rows only refresh the catalog, never invent updates.
            if (first["status"] == "updated" and not any(versions_equal(incoming, v) for v in announced[listing.id])
                    and any(mapping_quality(r)["mapping_status"] == "matched" for r in records)):
                event_old = daily_version(first["baseline_version"])
                same_version = versions_equal(incoming, event_old)
                fields = ["manual_daily_import", "upstream_updated_on" if same_version else "version_claimed"]
                session.add(DiscoveryEvent(listing_id=listing.id,
                    event_type=EventType.STORE_METADATA_CHANGED if same_version else EventType.STORE_VERSION_CHANGED,
                    old_version=event_old, new_version=incoming, changed_fields=fields,
                    manual_import_id=batch.id, created_at=now))
                announced[listing.id].append(incoming)
                stats["events_created"] += 1
                stats["metadata_events_created" if same_version else "version_events_created"] += 1
            elif revision and first['status']=='updated':
                reused=next((eid for version,eid in announced_refs[listing.id] if versions_equal(incoming,version)),None)
                if reused:
                    session.add(YingyongbaoImportEvent(import_id=batch.id,event_id=reused))
                    stats['events_reused']+=1
        for record in records:
            checks.append({**record, "id": str(uuid.uuid4()), "import_id": batch.id,
                           "listing_id": listing.id if listing else None})
    await session.flush()
    for offset in range(0, len(checks), 500):
        await session.execute(insert(YingyongbaoCheck), checks[offset:offset + 500])
    batch.summary = stats
    await session.flush()
    return batch, False
