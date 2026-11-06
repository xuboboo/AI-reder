"""Read the operator's ten-column Android discovery report without promoting stock to news."""
from collections import Counter
from datetime import UTC, datetime, timedelta, timezone
import hashlib
import re

from app.services.yingyongbao_daily import DailyWorkbook, PACKAGE, _text, _version, _corrected_summary_rows
from app.timeutil import utcnow

REPORT_FORMAT = 'android_discovery_report_v1'
REPORT_HEADERS = ('华军id', '华军软件名称', '应用标识(package)', '页面类型', '应用宝URL',
                  '应用宝名称', '应用宝最新版本号', '昨日版本号', '应用宝更新时间', '核对结果')
ANNOUNCEMENT_STATUSES = frozenset({'今日新上架（高置信）', '今日新上架（待确认）',
                                 '今日首次发现（库外·今日更新）', '清单内今日新出现'})
STOCK_STATUS = '应用宝有·华军库无（存量）'
REPORT_STATUSES = ANNOUNCEMENT_STATUSES | {STOCK_STATUS}
COUNTER_LABELS = {s: s for s in ANNOUNCEMENT_STATUSES}
COUNTER_LABELS['应用宝有·华军库无（安卓存量）'] = STOCK_STATUS


def _day(value):
    try:
        return value.date() if isinstance(value, datetime) else datetime.strptime(str(value).replace('.', '-'), '%Y-%m-%d').date()
    except (TypeError, ValueError) as exc:
        raise ValueError('发现报告日期必须为YYYY.MM.DD') from exc


def _date_text(value):
    return value.date().isoformat() if isinstance(value, datetime) else _text(value, 100)


def _report_version(value):
    # Reuse the strict text/unknown-value validation, but freeze the operator's
    # spelling (including v/V prefixes). Catalog comparisons normalize separately.
    return _text(value, 200) if _version(value) is not None else None


def parse_discovery_report(book, content):
    if '核对汇总' not in book.sheetnames or '全部核对结果' not in book.sheetnames:
        raise ValueError('发现报告须包含核对汇总、今日新软件、全部核对结果')
    summary = {}; notes = []
    for row in _corrected_summary_rows(book['核对汇总']):
        key,value=(row[0] if row else None,row[1] if len(row)>1 else None)
        if key is None and value is None:
            continue
        key = _text(key, 2000, required=True)
        if value is None:
            notes.append(key)
            continue
        if key in summary:
            raise ValueError(f'核对汇总存在重复指标：{key}')
        if key == '核对基准日期':
            summary[key] = _date_text(value)
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            if not value >= 0 or int(value) != value:
                raise ValueError(f'汇总指标必须为非负整数：{key}')
            summary[key] = int(value)
        else:
            summary[key] = _text(value, 2000)
    day = _day(summary.get('核对基准日期'))
    zone = timezone(timedelta(hours=8))
    checked_at = datetime.combine(day, datetime.min.time(), zone)
    if checked_at > utcnow().astimezone(zone) + timedelta(minutes=5):
        raise ValueError('核对时间不能在未来')

    def read(name):
        sheet = book[name]
        if (sheet.max_column or 0) > 10 or (sheet.max_row or 0) > 100001:
            raise ValueError('发现报告最多十列、100000行')
        sheet.reset_dimensions(); iterator = sheet.iter_rows(values_only=True)
        headers = tuple(next(iterator, ()))
        if len(headers) != 10 or set(headers) != set(REPORT_HEADERS):
            raise ValueError(f'{name}须包含发现报告的十个列名')
        rows = []; seen = set(); observations = {}; identities = {}
        for number, values in enumerate(iterator, 2):
            if number > 100001 or len(values) > 10:
                raise ValueError('发现报告超过十列或100000行限制')
            if not any(v is not None for v in values):
                continue
            try:
                cells = dict(zip(headers, values))
                package = _text(cells.get('应用标识(package)'), 300, required=True)
                if not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,299}',package):
                    raise ValueError('应用标识包含不安全路径或字符')
                app_name = _text(cells.get('应用宝名称'), 500, required=True)
                kind = _text(cells.get('页面类型'), 32, required=True)
                if kind not in {'Android软件', '安卓'}:
                    raise ValueError('本发现报告只接收安卓页面类型')
                version = _report_version(cells.get('应用宝最新版本号'))
                baseline = _report_version(cells.get('昨日版本号'))
                if any(value and not any(c.isdigit() for c in value) for value in (version, baseline)):
                    raise ValueError('版本号必须包含数字，未知请留空')
                url = _text(cells.get('应用宝URL'), 2000, required=True)
                if url != f'https://sj.qq.com/appdetail/{package}':
                    raise ValueError('详情URL与包名不一致')
                updated = _date_text(cells.get('应用宝更新时间'))
                if updated and _day(updated) > day:
                    raise ValueError('应用宝更新时间不能晚于核对日期')
                status = _text(cells.get('核对结果'), 100, required=True)
                if status not in REPORT_STATUSES:
                    raise ValueError(f'未知发现结果：{status}')
                eligible = status in ANNOUNCEMENT_STATUSES
                if eligible and baseline is not None:
                    raise ValueError('今日新软件不能包含昨日版本号')
                if status in ANNOUNCEMENT_STATUSES - {'清单内今日新出现'} and (not updated or _day(updated) != day):
                    raise ValueError('今日更新类发现须有与核对日期一致的应用宝更新时间')
                hid = _text(cells.get('华军id'), 100); hname = _text(cells.get('华军软件名称'), 500)
                mapping = None
                if hid or hname:
                    if not (hid and hid.isascii() and hid.isdigit() and int(hid) > 0 and hname):
                        raise ValueError('华军ID和名称须同时填写或同时留空；页面类型独立保留')
                    hid = str(int(hid))
                    mapping = {'huajun_id': hid, 'huajun_name': hname, 'page_type': kind}
                    if hid in identities and identities[hid] != (package, hname, kind):
                        raise ValueError('同一华军ID映射冲突')
                    identities[hid] = (package, hname, kind)
                key = (package, hid)
                if key in seen:
                    raise ValueError('发现报告存在重复记录')
                seen.add(key)
                observation = (app_name, version, baseline, url, updated, status, kind)
                if package in observations and observations[package] != observation:
                    raise ValueError('同一包名的发现结果或版本等信息冲突')
                observations[package] = observation
                rows.append({'package_name': package, 'app_name': app_name, 'version': version,
                    'detail_url': url, 'upstream_updated_on': updated, 'mapping': mapping,
                    'announcement_eligible': eligible, 'source_metadata': {'source_status': status, 'source_format': REPORT_FORMAT,
                        'page_type': kind, 'baseline_version': baseline, 'announcement_eligible': eligible,
                        'identifier_kind': 'android_package' if PACKAGE.fullmatch(package) else 'store_identifier'}})
            except ValueError as exc:
                raise ValueError(f'{name}第{number}行：{exc}') from exc
        return rows

    selected = read('今日新软件'); full = read('全部核对结果')
    if not full:
        raise ValueError('全部核对结果为空，不能导入空白模板；没有今日发现时应保留已核对的存量记录')
    def identity(row):
        return row['package_name'], row['mapping']['huajun_id'] if row['mapping'] else None
    declared = {identity(r): r for r in selected}
    expected = {identity(r): r for r in full if r['announcement_eligible']}
    if declared != expected:
        raise ValueError('今日新软件与全部核对结果中的今日发现子集不一致')
    status_by_package = {r['package_name']: r['source_metadata']['source_status'] for r in full}
    counts = Counter(status_by_package.values())
    for label, status in COUNTER_LABELS.items():
        if label in summary and (type(summary[label]) is not int or summary[label] != counts[status]):
            raise ValueError(f'汇总“{label}”与发现报告不一致')
    for row in full:
        row['source_metadata']['source_sheet'] = '全部核对结果'
        if row['announcement_eligible']:
            row['source_metadata']['announcement_sheet'] = '今日新软件'
    return DailyWorkbook(hashlib.sha256(content).hexdigest(), checked_at.astimezone(UTC), full,
        source_format=REPORT_FORMAT, source_summary={'metrics': summary, 'notes': notes})
