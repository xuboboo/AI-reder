import pytest
from app.collectors.yingyongbao_manifest import HEADERS, normalize_rows


def row(hid=1, page="安卓", url="https://sj.qq.com/appdetail/com.example.app"):
    return (hid, "测试应用", page, "com.example.app", url, "测试应用")


def test_shared_application_preserves_all_business_mappings():
    apps = normalize_rows([HEADERS, row(), row(2, "移动电脑版"), (None,) * 6])
    assert len(apps) == 1
    assert apps[0]["monitor_mode"] == "version_only"
    assert apps[0]["huajun_mappings"] == [
        {"huajun_id": "1", "huajun_name": "测试应用", "page_type": "安卓"},
        {"huajun_id": "2", "huajun_name": "测试应用", "page_type": "移动电脑版"},
    ]


@pytest.mark.parametrize("url", ["http://sj.qq.com/appdetail/com.example.app", "https://sj.qq.com.evil.test/appdetail/com.example.app", "https://sj.qq.com/appdetail/other", "https://sj.qq.com/appdetail/com.example.app?x=1"])
def test_unexpected_urls_rejected(url):
    with pytest.raises(ValueError):
        normalize_rows([HEADERS, row(url=url)])


def test_conflicting_business_id_rejected():
    with pytest.raises(ValueError):
        normalize_rows([HEADERS, row(), row(page="移动电脑版")])
