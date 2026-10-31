"""Full-snapshot counters must reconcile by package, not Huajun mapping."""
from xml.sax.saxutils import escape

import pytest
from test_yingyongbao_daily_audit import modify_sheet
from test_yingyongbao_daily_upload import xlsx_bytes

from app.services.yingyongbao_daily import parse_daily_workbook


def with_metrics(payload, metrics):
    rows = []
    for index, (label, value) in enumerate(metrics.items(), 3):
        kind = "b" if isinstance(value, bool) else "n"
        number = int(value) if isinstance(value, bool) else value
        rows.append(f'<row r="{index}"><c r="A{index}" t="inlineStr"><is><t>{escape(label)}</t></is></c>'
                    f'<c r="B{index}" t="{kind}"><v>{number}</v></c></row>')
    return modify_sheet(payload, lambda xml: xml.replace('</sheetData>', ''.join(rows) + '</sheetData>'),
                        "xl/worksheets/sheet1.xml")


@pytest.mark.parametrize("metric,value", [
    ("去重后应用数", 2), ("今日有更新/升级", 0), ("无更新（记录版本号）", 1),
    ("应用宝未收录/已下架", 1), ("抓取失败(待重跑)", 1),
])
def test_conflicting_source_app_counters_reject_partial_snapshot(metric, value):
    payload = with_metrics(xlsx_bytes(), {"原表行数": 1, metric: value})
    with pytest.raises(ValueError, match="汇总"):
        parse_daily_workbook(payload)


def test_boolean_is_not_a_row_counter():
    with pytest.raises(ValueError, match="原表行数"):
        parse_daily_workbook(with_metrics(xlsx_bytes(), {"原表行数": True}))


def test_app_counters_do_not_count_multiple_huajun_mappings_twice():
    def duplicate_mapping(xml):
        row = xml[xml.index('<row r="2">'):xml.index('</sheetData>')]
        second = row.replace('r="2"', 'r="3"').replace('2"', '3"').replace('<t>1</t>', '<t>2</t>')
        return xml.replace('</sheetData>', second + '</sheetData>')
    payload = modify_sheet(xlsx_bytes(), duplicate_mapping)
    payload = with_metrics(payload, {"原表行数": 2, "去重后应用数": 1, "今日有更新/升级": 1,
                                    "无更新（记录版本号）": 0, "应用宝未收录/已下架": 0, "抓取失败(待重跑)": 0})
    parsed = parse_daily_workbook(payload)
    assert len(parsed.rows) == 2
    assert len({r["package_name"] for r in parsed.rows}) == 1
