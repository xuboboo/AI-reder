from app.resolvers.winget import parse_search_table


def test_parse_generic_winget_search_table():
    output = """
Name                        Id                          Version Source
--------------------------------------------------------------------
Visual Studio Code          Microsoft.VisualStudioCode 1.103.0 winget
Visual Studio Code Insiders Microsoft.VisualStudioCode.Insiders 1.104.0 winget
"""
    rows = parse_search_table(output)
    assert rows[0].package_id == "Microsoft.VisualStudioCode"
    assert rows[0].version == "1.103.0"
    assert rows[1].name == "Visual Studio Code Insiders"


def test_parse_chinese_winget_search_without_source_column():
    """Chinese winget often prints Name/Id/Version only — no Source column."""
    output = """
名称     ID            版本
---------------------------------
企业微信 Tencent.WeCom 5.0.9.6063
"""
    rows = parse_search_table(output)
    assert len(rows) == 1
    assert rows[0].name == "企业微信"
    assert rows[0].package_id == "Tencent.WeCom"
    assert rows[0].version == "5.0.9.6063"
    assert rows[0].source is None


def test_parse_mixed_query_results():
    output = """
名称     ID                       版本
--------------------------------------------
GSAK     CWEcomputerservices.GSAK 9.0.0.14
企业微信 Tencent.WeCom            5.0.9.6063
"""
    rows = parse_search_table(output)
    assert [r.package_id for r in rows] == ["CWEcomputerservices.GSAK", "Tencent.WeCom"]
    assert rows[1].version == "5.0.9.6063"