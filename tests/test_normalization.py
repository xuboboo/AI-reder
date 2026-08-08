from app.services.normalization import normalize_name, stable_fingerprint


def test_normalize_name_removes_noise() -> None:
    assert normalize_name("测试工具 v1.2.3 64-bit 官方版") == "测试工具"


def test_fingerprint_is_stable() -> None:
    left = stable_fingerprint({"b": 2, "a": 1})
    right = stable_fingerprint({"a": 1, "b": 2})
    assert left == right
