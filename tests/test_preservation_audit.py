"""Source-file preservation is idempotent, digest checked and non-destructive."""
from pathlib import Path

import pytest

from scripts.preserve_audit_data import archive_workbook, digest


def test_archive_retains_original_and_validates_copy(tmp_path):
    source = tmp_path / "microsoft.xlsx"
    source.write_bytes(b"audit-fixture-not-a-real-workbook")
    before = digest(source)
    result = archive_workbook(source, tmp_path / "archives")
    assert result["status"] == "preserved" and result["original_retained"] is True
    assert digest(source) == before == result["sha256"]
    archived = list((tmp_path / "archives").glob("*.xlsx"))
    assert len(archived) == 1 and digest(archived[0]) == before
    assert archive_workbook(source, tmp_path / "archives") == result
    assert len(list((tmp_path / "archives").glob("*.xlsx"))) == 1


def test_archive_refuses_to_replace_inconsistent_destination(tmp_path):
    source = tmp_path / "microsoft.xlsx"
    source.write_bytes(b"original")
    target = tmp_path / "archives" / f"microsoft_store_list_{digest(source)[:12]}.xlsx"
    target.parent.mkdir()
    target.write_bytes(b"inconsistent")
    with pytest.raises(RuntimeError, match="different contents"):
        archive_workbook(source, target.parent)
    assert source.read_bytes() == b"original" and target.read_bytes() == b"inconsistent"


def test_missing_archive_source_does_not_create_destination(tmp_path):
    target = tmp_path / "archives"
    result = archive_workbook(tmp_path / "missing.xlsx", target)
    assert result["status"] == "missing" and not target.exists()
