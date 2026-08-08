from pathlib import Path

from app.collectors.qihoo360 import Qihoo360Collector
from app.collectors.tencent import TencentCollector
from app.resolvers.winget import decode_winget_output, parse_search_table

FIXTURES = Path(__file__).parent / "fixtures"


def test_qihoo360_parser() -> None:
    html = (FIXTURES / "qihoo360_baoku_list.html").read_text(encoding="utf-8")
    collector = Qihoo360Collector()
    items, pages = collector.parse_list_page(html, "https://baoku.360.cn/soft/list?catId=0&page=1")
    assert len(items) == 50
    first = items[0]
    assert first.store_item_id == "100923"
    assert first.name == "360安全浏览器"
    assert first.description and "浏览器" in first.description
    assert first.download_reference and first.download_reference.startswith("https://softdl")
    assert pages == []


def test_tencent_list_and_detail_parser() -> None:
    list_html = (FIXTURES / "tencent_category.html").read_text(encoding="utf-8")
    detail_html = (FIXTURES / "tencent_detail.html").read_text(encoding="utf-8")
    collector = TencentCollector()
    items, pages = collector.parse_list_page(list_html, "https://pc.qq.com/category/c0.html")
    assert len(items) == 1
    assert items[0].store_item_id == "35810"
    assert pages == ["https://pc.qq.com/category/c0-p2.html"]
    item = collector.parse_detail_page(detail_html, items[0].detail_url or "", items[0])
    assert item.name == "电脑管家18"
    assert item.version_claimed == "18.1.2.3"
    assert item.store_date is not None
    assert item.download_reference == "https://example.invalid/setup.exe"


def test_winget_parser_english() -> None:
    output = """Name                    Id            Version Source
-------------------------------------------------------
Microsoft PowerToys     Microsoft.PowerToys 0.92.1 winget
Windows Terminal        Microsoft.WindowsTerminal 1.22.0 winget
"""
    rows = parse_search_table(output)
    assert [row.package_id for row in rows] == ["Microsoft.PowerToys", "Microsoft.WindowsTerminal"]
    assert [row.source for row in rows] == ["winget", "winget"]


def test_winget_parser_chinese_no_source_column() -> None:
    output = "Name Id Version\n--- -- -------\n企业微信 Tencent.WeCom 5.0.9.6063\n"
    rows = parse_search_table(output)
    assert len(rows) == 1
    assert rows[0].package_id == "Tencent.WeCom"
    assert rows[0].version == "5.0.9.6063"
    assert rows[0].source is None


def test_decode_winget_output_prefers_chinese_console_bytes() -> None:
    raw = "找不到与输入条件匹配的程序包。".encode("gbk")
    text = decode_winget_output(raw)
    assert "找不到" in text
    assert "\ufffd" not in text


def test_winget_path_default() -> None:
    from app.config import Settings

    settings = Settings(_env_file=None)
    assert settings.winget_path == "winget"