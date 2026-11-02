"""Offline coverage audit; reads a daily workbook, never touches the database."""
from __future__ import annotations
import argparse
from collections import Counter
import csv
import json
from pathlib import Path
import sys

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from app.services.yingyongbao_daily import parse_daily_workbook
from app.services.yingyongbao_page_types import load_page_types, huajun_mapping


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('workbook',type=Path)
    parser.add_argument('--output-dir',type=Path,default=Path('outputs/page-types'))
    args=parser.parse_args()
    workbook=parse_daily_workbook(args.workbook.read_bytes())
    mapping=load_page_types()
    missing=[r for r in workbook.rows if not r.get('page_type') and r['huajun_id'] not in mapping]
    report={'source_sha256':workbook.sha256,'rows':len(workbook.rows),
        'known_page_type_rows':len(workbook.rows)-len(missing),'unknown_page_type_rows':len(missing),
        'page_type_counts':dict(Counter(huajun_mapping(r)['page_type'] for r in workbook.rows)),
        'unknown_status_counts':dict(Counter(r['status'] for r in missing))}
    args.output_dir.mkdir(parents=True,exist_ok=True)
    (args.output_dir/'coverage.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    with (args.output_dir/'missing-page-types.csv').open('w',newline='',encoding='utf-8-sig') as stream:
        writer=csv.writer(stream)
        writer.writerow(['华军ID','页面类型','华军软件名称','应用标识(package)','核对结果'])
        for row in missing:
            # Literal text only, including operator-controlled workbook names.
            safe=lambda value: "'"+str(value) if str(value).startswith(('=','+','-','@')) else value
            writer.writerow([row['huajun_id'],'',safe(row['huajun_name']),safe(row['package_name']),row['status_text']])
    print(json.dumps(report,ensure_ascii=False))
    return 0


if __name__=='__main__':
    raise SystemExit(main())
