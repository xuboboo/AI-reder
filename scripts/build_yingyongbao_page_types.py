"""Build the offline page-type reference from an operator-approved two-column XLSX.

This command never connects to a database or makes HTTP requests.
"""
from __future__ import annotations

import argparse
from collections import Counter
import gzip
import hashlib
import io
import json
import math
from pathlib import Path
import sys
import os
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from openpyxl import load_workbook
from openpyxl.xml import DEFUSEDXML

from app.services.yingyongbao_page_types import PAGE_TYPES, REGISTRY_PATH, mapping_revision_for


def parse_page_types(content: bytes, *, with_rows=False):
    if not DEFUSEDXML:
        raise ValueError('安全XML解析未启用')
    if not content or len(content) > 20 * 1024 * 1024:
        raise ValueError('类型表必须是20MB以内的xlsx')
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        if sum(x.file_size for x in archive.infolist()) > 100 * 1024 * 1024:
            raise ValueError('类型表解压后过大')
    book = load_workbook(io.BytesIO(content), read_only=True, data_only=False, keep_links=False)
    try:
        if '完整表(已补填)' in book.sheetnames or '全部核对' in book.sheetnames:
            from app.services.yingyongbao_daily import parse_daily_workbook
            rows=parse_daily_workbook(content).rows
            mapping={r['huajun_id']:r['page_type'] for r in rows}
            return (mapping,rows) if with_rows else mapping
        if len(book.worksheets) != 1:
            raise ValueError('类型表必须仅包含一个工作表')
        sheet = book.worksheets[0]
        if (sheet.max_column or 0) > 2 or (sheet.max_row or 0) > 200001:
            raise ValueError('类型表最多两列、200000条记录')
        sheet.reset_dimensions()
        iterator = sheet.iter_rows(values_only=True)
        if tuple(next(iterator, ())) != ('华军ID', '页面类型'):
            raise ValueError('类型表列名必须为：华军ID、页面类型')
        result = {}
        for number, row in enumerate(iterator, 2):
            if number > 200001 or len(row) > 2:
                raise ValueError('类型表超过行列限制')
            if not any(x is not None for x in row):
                continue
            hid, kind = (*row, *((None,) * (2 - len(row))))
            if isinstance(hid, bool):
                raise ValueError(f'第{number}行：无效华军ID')
            if isinstance(hid, (int, float)):
                if not math.isfinite(hid) or hid != int(hid):
                    raise ValueError(f'第{number}行：华军ID必须为正整数')
                hid = str(int(hid))
            hid = hid.strip() if isinstance(hid, str) else ''
            if not hid.isascii() or not hid.isdigit() or int(hid) <= 0 or len(hid) > 100:
                raise ValueError(f'第{number}行：无效华军ID')
            kind = kind.strip() if isinstance(kind, str) else ''
            if kind not in PAGE_TYPES:
                raise ValueError(f'第{number}行：页面类型仅支持安卓、移动电脑版')
            if hid in result:
                raise ValueError(f'第{number}行：华军ID重复：{hid}')
            result[hid] = kind
        if not result:
            raise ValueError('类型表为空')
        return (result,None) if with_rows else result
    finally:
        book.close()


def build_reference(content: bytes, output: Path) -> dict:
    mapping,rows = parse_page_types(content,with_rows=True)
    payload = {'schema_version': 1, 'source_sha256': hashlib.sha256(content).hexdigest(),
               'mapping_count': len(mapping), 'page_types': dict(sorted(mapping.items()))}
    if rows is not None:
        packages={}
        for r in rows:
            packages.setdefault(r['package_name'],[]).append({k:r[k] for k in ('huajun_id','huajun_name','page_type')})
        payload.update(schema_version=2,mapping_revision=mapping_revision_for(rows),
            package_mappings={p:sorted(ms,key=lambda m:m['huajun_id']) for p,ms in sorted(packages.items())})
    data = gzip.compress(json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode(), mtime=0)
    output.parent.mkdir(parents=True, exist_ok=True)
    # Validate everything first; never truncate a working registry on failure.
    handle, name = tempfile.mkstemp(prefix='.' + output.name, suffix='.tmp', dir=output.parent)
    temporary = Path(name)
    try:
        with os.fdopen(handle, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, output)
    finally:
        temporary.unlink(missing_ok=True)
    return {'mapping_count': len(mapping), 'page_type_counts': dict(Counter(mapping.values())),
            'source_sha256': payload['source_sha256'], 'output_sha256': hashlib.sha256(data).hexdigest()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('workbook', type=Path)
    parser.add_argument('--output', type=Path, default=REGISTRY_PATH)
    parser.add_argument('--report', type=Path)
    args = parser.parse_args()
    try:
        result = {'status': 'passed', **build_reference(args.workbook.read_bytes(), args.output)}
        code = 0
    except Exception as exc:
        result = {'status': 'failed', 'error': str(exc)}
        code = 1
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps(result, ensure_ascii=False))
    return code


if __name__ == '__main__':
    raise SystemExit(main())
