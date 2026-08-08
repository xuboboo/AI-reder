from pathlib import Path

from openpyxl import load_workbook

from app.importer import build_import_template, infer_source_type, iter_tabular_rows
from app.models import MonitorSourceType


def test_import_template_can_roundtrip(tmp_path: Path):
    path = tmp_path / "template.xlsx"
    path.write_bytes(build_import_template())
    workbook = load_workbook(path, read_only=True)
    assert workbook.active["A1"].value == "软件名称"
    workbook.close()
    rows = list(iter_tabular_rows(path))
    assert rows[0]["name"] == "Visual Studio Code"
    assert rows[0]["source_type"] == "github"


def test_source_type_inference():
    assert infer_source_type("", "microsoft/vscode", "https://github.com/microsoft/vscode") == MonitorSourceType.GITHUB
    assert infer_source_type("json", "https://example.com/latest.json", None) == MonitorSourceType.JSON
