"""Deployment-only complete workbook import. Preview is the default and opens no DB."""
from __future__ import annotations

import argparse
import asyncio
from collections import Counter
import json
from pathlib import Path

from app.services.yingyongbao_daily import parse_daily_workbook, archive_daily_workbook, import_daily_workbook

BUNDLED_WORKBOOK = Path(__file__).resolve().parents[1] / 'resources' / 'yingyongbao_corrected_20261102.xlsx'


async def apply_workbook(content, workbook, filename):
    from app.config import get_settings
    from app.db import SessionLocal, engine
    from app.services.audit import write_audit
    settings = get_settings()
    try:
        archive_daily_workbook(Path(settings.import_dir) / 'yingyongbao', workbook, content)
        async with SessionLocal.begin() as session:
            batch, duplicate = await import_daily_workbook(session, workbook, filename)
            if not duplicate:
                await write_audit(session, action='yingyongbao.daily_import',
                    resource_type='yingyongbao_import', resource_id=batch.id,
                    metadata={'actor':'deployment_cli', 'sha256':batch.sha256, **batch.summary})
            return {'import_id':batch.id, 'duplicate':duplicate, 'summary':batch.summary}
    finally:
        await engine.dispose()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--workbook', type=Path)
    parser.add_argument('--apply', action='store_true', help='Explicitly commit the validated complete workbook')
    parser.add_argument('--report', type=Path)
    args = parser.parse_args(argv)
    result = {'mode':'apply' if args.apply else 'preview', 'database_written':False}
    try:
        path = args.workbook or BUNDLED_WORKBOOK
        content = path.read_bytes()
        workbook = parse_daily_workbook(content)
        if not workbook.authoritative_mappings:
            raise ValueError('映射订正必须使用含页面类型和汇总的完整十列表')
        if args.workbook is None:
            from app.services.yingyongbao_page_types import load_reference
            if workbook.sha256 != load_reference()['source_sha256']:
                raise ValueError('镜像内工作簿与已核验基线摘要不一致')
        result.update(source_sha256=workbook.sha256, mapping_revision=workbook.mapping_revision,
            checked_at=workbook.checked_at.isoformat(), rows=len(workbook.rows),
            packages=len({r['package_name'] for r in workbook.rows}),
            page_type_counts=dict(Counter(r['page_type'] for r in workbook.rows)),
            status_counts=dict(Counter(r['status'] for r in workbook.rows)))
        if args.apply:
            result.update(asyncio.run(apply_workbook(content, workbook, path.name)))
            result['database_written'] = not result['duplicate']
        result['status'] = 'passed'
        code = 0
    except Exception as exc:
        result.update(status='failed', error_type=type(exc).__name__,
            error=str(exc) if isinstance(exc,(ValueError,FileNotFoundError)) else '导入未提交；请检查数据库迁移、连接和归档目录权限后重试')
        code = 1
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps(result,ensure_ascii=False))
    return code


if __name__ == '__main__':
    raise SystemExit(main())
