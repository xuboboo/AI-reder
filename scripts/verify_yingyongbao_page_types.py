"""Read-only HTTP acceptance for Huajun page types. Key comes from RADAR_API_KEY."""
from __future__ import annotations

import argparse
import hashlib
from collections import Counter
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
from urllib.parse import urljoin

import httpx

ROOT = Path(__file__).resolve().parents[1] if __file__ != '<stdin>' else Path.cwd()
sys.path.insert(0, str(ROOT))
from app.services.yingyongbao_page_types import page_type_for
from app.services.yingyongbao_daily import parse_daily_workbook


def ensure(condition, message):
    if not condition:
        raise AssertionError(message)


def validate_item(item, *, events, reference=None, observations=None):
    ensure('upstream_updated_on' in item, 'missing application store update time')
    ensure(item['upstream_updated_on'] is None or isinstance(item['upstream_updated_on'],str),
        'invalid application store update time')
    if observations is not None:
        row=observations.get((item['huajun_id'],item['package_name']))
        ensure(row is not None, 'update time observation absent from snapshot workbook')
        ensure(item['upstream_updated_on']==row['upstream_updated_on'],
            'application store update time differs from snapshot workbook')
    def expected(hid):
        if reference is None:
            return page_type_for(hid)
        row = reference.get((hid,item['package_name']))
        ensure(row is not None, 'Huajun ID/package absent from corrected reference')
        return row['page_type']
    ensure(item['page_type'] == expected(item['huajun_id']), 'primary Huajun page type mismatch')
    mappings = item['huajun_mappings']
    ensure([m['huajun_id'] for m in mappings] == item['huajun_ids'], 'Huajun ID/mapping mismatch')
    ensure(all(m['page_type'] == expected(m['huajun_id']) for m in mappings), 'per-ID page type mismatch')
    if events:
        ensure(item['listing']['huajun_mappings'] == mappings, 'nested event mappings mismatch')


def read_workbook_evidence(client,evidence):
    target=httpx.URL(urljoin(str(client.base_url),evidence['content_url']))
    ensure((target.scheme,target.host,target.port)==(client.base_url.scheme,client.base_url.host,client.base_url.port),
        'workbook evidence must use the same server')
    source=client.get(target);source.raise_for_status()
    ensure(hashlib.sha256(source.content).hexdigest()==evidence['sha256'],'workbook SHA256 mismatch')
    return parse_daily_workbook(source.content)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base-url', default='https://radar.ydsdoa.cn/soft')
    parser.add_argument('--full-checks', action='store_true')
    parser.add_argument('--report', type=Path, default=Path('outputs/page-types-verification') /
        (datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ') + '.json'))
    args = parser.parse_args()
    report = {'production_writes': False, 'base_url': args.base_url, 'checks': []}
    key = os.environ.get('RADAR_API_KEY')
    try:
        if not key:
            raise ValueError('请通过环境变量 RADAR_API_KEY 提供现有读取Key')
        with httpx.Client(base_url=args.base_url.rstrip('/'), timeout=60, headers={'X-API-Key': key}) as client:
            snapshot = None
            reference = None
            revision = None
            observations = None
            workbooks = {}
            def source_for(evidence):
                if evidence['sha256'] not in workbooks:
                    workbooks[evidence['sha256']]=read_workbook_evidence(client,evidence)
                return workbooks[evidence['sha256']]
            for kind in ('checks', 'events'):
                params = {'format': kind, 'limit': 2000}
                if kind == 'checks' and args.full_checks:
                    params['updated_only'] = 'false'
                ids = set()
                types = Counter()
                pages = 0
                while True:
                    if snapshot:
                        params['import_id'] = snapshot
                    response = client.get('/api/v1/open/yingyongbao', params=params)
                    response.raise_for_status()
                    data = response.json()
                    if not data.get('snapshot'):
                        raise ValueError('当前没有可供验证的已导入快照')
                    snapshot = snapshot or data['snapshot']['id']
                    ensure(data['snapshot']['id'] == snapshot, 'snapshot changed while paging')
                    if observations is None:
                        observed=source_for(data['evidence'])
                        observations={(r['huajun_id'],r['package_name']):r for r in observed.rows}
                        report.update(observation_source_sha256=observed.sha256,observation_rows=len(observations))
                    ensure(data['evidence']['sha256']==report['observation_source_sha256'],
                        'observation evidence changed while paging')
                    if snapshot and revision is None and data.get('mapping_revision'):
                        evidence=data['mapping_reference']
                        parsed=source_for(evidence)
                        ensure(parsed.authoritative_mappings and parsed.mapping_revision==data['mapping_revision'],
                            'mapping revision differs from original complete workbook')
                        reference={(r['huajun_id'],r['package_name']):r for r in parsed.rows}
                        revision=parsed.mapping_revision
                        report.update(mapping_revision=revision,reference_sha256=parsed.sha256,reference_rows=len(reference))
                    ensure(data.get('mapping_revision')==revision,'mapping revision changed while paging')
                    pages += 1
                    for item in data['items']:
                        validate_item(item, events=kind == 'events',reference=reference,observations=observations)
                        ensure(item['id'] not in ids, 'duplicate record across pages')
                        ids.add(item['id'])
                        types[item['page_type']] += 1
                    if not data['has_more']:
                        ensure(data['next_cursor'] is None, 'terminal cursor must be null')
                        break
                    ensure(data['next_cursor'] and pages <= 200, 'missing cursor or paging loop')
                    params['cursor'] = data['next_cursor']
                ensure(len(ids) == data['total'], 'incomplete page coverage')
                report['checks'].append({'format': kind, 'snapshot_id': snapshot, 'rows': len(ids),
                    'pages': pages, 'primary_page_type_counts': dict(types), 'update_times_match_workbook':True})
        report['status'] = 'passed'
        code = 0
    except Exception as exc:
        report.update(status='failed', error=type(exc).__name__ + ': ' + str(exc))
        code = 1
    report['finished_at'] = datetime.now(timezone.utc).isoformat()
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps(report, ensure_ascii=False))
    return code


if __name__ == '__main__':
    raise SystemExit(main())
