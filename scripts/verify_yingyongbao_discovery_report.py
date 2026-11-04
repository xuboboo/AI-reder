"""Exercise an operator report against the disposable runtime stack only."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import hashlib
import io
import json

from openpyxl import load_workbook


def verify_discovery_report(*, owner, output, csrf, read_headers, expect, sql, workbook_path):
    content = workbook_path.read_bytes()
    book = load_workbook(io.BytesIO(content), read_only=True)
    def read(name):
        rows = iter(book[name].values); headers = next(rows)
        return [dict(zip(headers, row)) for row in rows if any(v is not None for v in row)]
    full = read('全部核对结果'); selected = read('今日新软件'); book.close()
    expected = {r['应用标识(package)']: r for r in full}
    wanted = {r['应用标识(package)'] for r in selected}
    endpoint = '/soft/api/v1/open/yingyongbao/discoveries'
    path = '/soft/api/v1/yingyongbao/discoveries/imports'
    def quote(value):
        return "'" + str(value).replace("'", "''") + "'"
    before_daily = owner.get('/soft/api/v1/open/yingyongbao', headers=read_headers).json().get('snapshot')
    announced = set(json.loads(sql("select coalesce(json_agg(distinct l.store_item_id),'[]'::json) from store_listings l join discovery_events e on e.listing_id=l.id where l.source='yingyongbao' and e.event_type='STORE_FIRST_SEEN';")))
    mapped_packages = {r['应用标识(package)'] for r in selected if r['华军id'] is not None}
    mapping_sql = ("select coalesce(json_object_agg(store_item_id,raw_metadata->'manual_huajun_mappings'),'{}'::json) from store_listings where source='yingyongbao' and store_item_id in ("
        + ','.join(quote(p) for p in sorted(mapped_packages)) + ');') if mapped_packages else None
    before_mappings = json.loads(sql(mapping_sql)) if mapping_sql else None
    def upload(data=content, name=None, headers=csrf):
        return owner.post(path, headers=headers, files={'file': (name or workbook_path.name, data)})
    expect('report_requires_csrf', upload(headers={}).status_code == 403)
    expect('report_read_key_cannot_write', upload(headers=read_headers).status_code == 403)
    wrong = owner.post('/soft/api/v1/yingyongbao/imports', headers=csrf,
        files={'file': (workbook_path.name, content)})
    expect('report_cannot_be_used_as_daily_version_workbook', wrong.status_code == 400)
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda _: upload(), range(2)))
    for response in responses:
        response.raise_for_status()
    expect('report_concurrent_original_import_once', sorted(r.json()['duplicate'] for r in responses) == [False, True])
    batch = next(r.json()['snapshot'] for r in responses if not r.json()['duplicate'])
    fixed = batch['id']; summary = batch['summary']
    expect('report_announcement_and_baseline_counts', summary['packages'] == len(expected)
        and summary['announcement_packages'] == len(wanted)
        and summary['baseline_packages'] == len(expected) - len(wanted)
        and summary['events_created'] == len(wanted - announced)
        and summary['already_announced'] == len(wanted & announced))
    def get(params):
        response = owner.get(endpoint, headers=read_headers, params=params)
        response.raise_for_status(); return response.json()
    events = get({'import_id': fixed, 'limit': 2000})
    expect('report_only_selected_candidates_announced', {r['package_name'] for r in events['items']} == wanted - announced
        and all(r['event_type'] == 'store_first_seen' for r in events['items']))
    (output/'report-events.pretty.json').write_text(json.dumps(events, ensure_ascii=False, indent=2), encoding='utf-8')
    rows = []; page = get({'import_id': fixed, 'format': 'checks', 'limit': 37})
    for _ in range(3000):
        rows.extend(page['items'])
        if not page['has_more']:
            break
        page = get({'import_id': fixed, 'format': 'checks', 'limit': 37, 'cursor': page['next_cursor']})
    else:
        raise AssertionError('Report paging did not finish')
    expect('report_complete_checks_paging', len(rows) == len(expected)
        and len({r['package_name'] for r in rows}) == len(expected))
    for item in rows:
        raw = expected[item['package_name']]
        assert item['app_name'] == raw['应用宝名称']
        assert item['version'] == raw['应用宝最新版本号'], (item['package_name'], item['version'], raw['应用宝最新版本号'])
        assert item['baseline_version'] == raw['昨日版本号']
        assert item['upstream_updated_on'] == raw['应用宝更新时间']
        assert item['source_status'] == raw['核对结果']
        assert item['page_type'] == raw['页面类型']
        assert item['detail_url'] == raw['应用宝URL']
        if raw['华军id'] is None:
            assert item['huajun_id'] is None and item['huajun_mappings'] == []
        else:
            assert item['huajun_id'] == str(raw['华军id'])
            assert item['huajun_mappings'] == [{'huajun_id': str(raw['华军id']),
                'huajun_name': raw['华军软件名称'], 'page_type': raw['页面类型']}]
    expect('report_every_source_field_matches_original', True, rows=len(rows))
    expect('report_stock_records_are_not_announcements', all(r['status'] == 'baseline'
        and not r['announcement_eligible'] for r in rows if r['package_name'] not in wanted))
    expect('report_no_version_events_created', sql("select count(*) from discovery_events where manual_import_id="
        + quote(fixed) + " and event_type<>'STORE_FIRST_SEEN';") == '0')
    (output/'report-checks-complete.pretty.json').write_text(json.dumps({'snapshot': batch, 'items': rows},
        ensure_ascii=False, indent=2), encoding='utf-8')
    filtered = get({'import_id': fixed, 'format': 'checks', 'source_status': '应用宝有·华军库无（存量）', 'limit': 1})
    expect('report_source_status_filter_counts_stock', filtered['total'] == len(expected) - len(wanted))
    expect('report_source_status_is_bound_to_cursor', owner.get(endpoint, headers=read_headers,
        params={'import_id': fixed, 'format': 'checks', 'source_status': '今日新上架（高置信）',
                'cursor': filtered['next_cursor']}).status_code == 400)
    evidence = owner.get(events['evidence']['content_url'], headers=read_headers)
    expect('report_original_download_sha_exact', evidence.status_code == 200 and evidence.content == content
        and evidence.headers['x-checksum-sha256'] == hashlib.sha256(content).hexdigest())
    ui = owner.get('/soft/api/v1/events', params={'source': 'yingyongbao', 'event_type': 'store_first_seen', 'limit': 1000})
    ui.raise_for_status(); ui_items = [r for r in ui.json() if r.get('manual_import_id') == fixed]
    expect('report_generic_event_feed_keeps_source_classification', len(ui_items) == len(wanted - announced)
        and all(r['source_status'] == expected[r['listing']['store_item_id']]['核对结果']
            and r['source_page_type'] == expected[r['listing']['store_item_id']]['页面类型'] for r in ui_items))
    expect('report_existing_catalog_mapping_not_rewritten', not mapping_sql or json.loads(sql(mapping_sql)) == before_mappings)
    after_daily = owner.get('/soft/api/v1/open/yingyongbao', headers=read_headers).json().get('snapshot')
    expect('report_daily_snapshot_unchanged', after_daily == before_daily)
    frozen = get({'import_id': fixed, 'limit': 2000})
    renamed = upload(name='renamed-report.xlsx'); renamed.raise_for_status()
    expect('report_original_retry_idempotent', renamed.json()['duplicate'] and renamed.json()['snapshot']['id'] == fixed
        and get({'import_id': fixed, 'limit': 2000})['items'] == frozen['items'])
    # Invalid optional observations must fail before replacing the snapshot.
    counts_sql = "select json_build_object('imports',(select count(*) from yingyongbao_imports),'checks',(select count(*) from yingyongbao_discoveries),'events',(select count(*) from discovery_events),'listings',(select count(*) from store_listings));"
    before_invalid = sql(counts_sql)
    for column, value, label in [('昨日版本号', 'not-a-version', 'baseline'),
            ('应用宝更新时间', '2026.02.30', 'calendar_date'),
            ('应用宝更新时间', '2099.01.01', 'future_date')]:
        invalid = load_workbook(io.BytesIO(content)); sheet = invalid['全部核对结果']
        headers = [c.value for c in sheet[1]]
        number = next(i for i in range(2, sheet.max_row + 1)
            if sheet.cell(i, headers.index('核对结果') + 1).value == '应用宝有·华军库无（存量）')
        sheet.cell(number, headers.index(column) + 1).value = value
        stream = io.BytesIO(); invalid.save(stream); invalid.close()
        rejected = upload(stream.getvalue(), 'invalid-stock.xlsx')
        expect('report_invalid_stock_' + label + '_rejected', rejected.status_code == 400
            and sql(counts_sql) == before_invalid
            and get({'limit': 1})['snapshot']['id'] == fixed)
    # Use a distinct archive to exercise a real failing database transaction,
    # rather than the duplicate fast path of an already committed original.
    changed = load_workbook(io.BytesIO(content)); changed['核对汇总'].append(['故障验证', '独立原件事务回滚'])
    stream = io.BytesIO(); changed.save(stream); changed.close(); variant = stream.getvalue()
    before = sql(counts_sql)
    sql("CREATE FUNCTION audit_reject_report() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'injected report failure'; END; $$; CREATE TRIGGER audit_reject_report BEFORE INSERT ON yingyongbao_discoveries FOR EACH ROW EXECUTE FUNCTION audit_reject_report();")
    try:
        failed = upload(variant, 'report-failure.xlsx')
        expect('report_database_failure_rolls_back_full_workbook', failed.status_code == 500 and sql(counts_sql) == before)
    finally:
        sql('DROP TRIGGER audit_reject_report ON yingyongbao_discoveries; DROP FUNCTION audit_reject_report();')
    recovery = upload(variant, 'report-recovery.xlsx'); recovery.raise_for_status()
    expect('report_retry_after_database_failure_commits_once', not recovery.json()['duplicate']
        and recovery.json()['snapshot']['summary']['events_created'] == 0
        and recovery.json()['snapshot']['summary']['already_announced'] == len(wanted)
        and upload(variant).json()['duplicate'])
    return {'sha256': hashlib.sha256(content).hexdigest(), 'original_import_id': fixed,
        'rows': len(rows), 'selected_packages': len(wanted), 'baseline_packages': len(expected)-len(wanted),
        'events_created': summary['events_created'], 'source_status_counts': dict(Counter(r['核对结果'] for r in full))}
