"""Configuration and schema generation must work with warnings as errors."""
import os
from pathlib import Path
import warnings

from alembic.config import Config
from fastapi.openapi.utils import get_openapi

from app.main import app


def test_alembic_paths_preserve_spaces_and_platform_separators(tmp_path):
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    paths = [str(tmp_path / "first path"), str(tmp_path / "second path")]
    config.set_main_option("prepend_sys_path", os.pathsep.join(paths))
    config.set_main_option("version_locations", os.pathsep.join(paths))
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert config.get_prepend_sys_paths_list() == paths
        assert config.get_version_locations_list() == paths


def test_page_routes_have_unique_schema_ids_and_keep_head_routes():
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        schema = get_openapi(title=app.title, version=app.version, routes=app.routes)
    operations = [operation["operationId"] for path in schema["paths"].values()
                  for operation in path.values() if isinstance(operation, dict) and "operationId" in operation]
    assert len(operations) == len(set(operations))
    for path in ("/", "/login"):
        assert "get" in schema["paths"][path]
        assert "head" not in schema["paths"][path]
        assert any(route_supports_head(route, path) for route in app.routes)


def route_supports_head(route, expected_path):
    """FastAPI ≥0.141 的惰性 include 标记不暴露 path/methods，访问会抛 AttributeError。"""
    try:
        return route.path == expected_path and "HEAD" in route.methods
    except AttributeError:
        return False
