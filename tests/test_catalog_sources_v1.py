"""Catalog source registry and retired-source lifecycle contracts."""
from __future__ import annotations

import asyncio
import re
from pathlib import Path

import pytest

from app.api import SOURCE_SHORT_NAMES, list_catalog_sources, list_source_states
from app.models import SourceState
from app.source_registry import ACTIVE_SOURCE_KEYS, SOURCE_REGISTRY

ROOT = Path(__file__).resolve().parent.parent
INDEX = (ROOT / "app" / "templates" / "index.html").read_text(encoding="utf-8")
APP_JS = (ROOT / "app" / "static" / "app.js").read_text(encoding="utf-8")
STYLES = (ROOT / "app" / "static" / "styles.css").read_text(encoding="utf-8")


def test_registry_lists_active_sources_only() -> None:
    result = asyncio.run(list_catalog_sources(user=None))
    keys = [item["key"] for item in result["store"]]
    assert keys == list(ACTIVE_SOURCE_KEYS)
    assert "microsoft" not in keys
    extended_keys = [item["key"] for item in result["extended"]]
    assert "custom_library" in extended_keys
    for item in result["store"]:
        assert item["name"] and item["short"]


def test_filter_options_are_not_hardcoded() -> None:
    # The static options were removed in favour of JS-filled placeholders.
    for select_id in ("events-source", "catalog-source", "source-health-filter"):
        assert re.search(rf'id="{select_id}"[^>]*></?[^>]*>', INDEX) or f'id="{select_id}"' in INDEX
    assert '<option value="qihoo360">' not in INDEX
    assert '<option value="lenovo">' not in INDEX


def test_rule_sources_grid_is_dynamic() -> None:
    assert 'id="rule-sources-grid"' in INDEX
    assert 'value="custom_library">' not in INDEX


def test_js_name_maps_cover_active_registry() -> None:
    for key in ACTIVE_SOURCE_KEYS:
        assert f"{key}:" in APP_JS
        assert SOURCE_REGISTRY[key].short_name in APP_JS
    assert "联想应用商店" in APP_JS
    assert "'联想'" in APP_JS
    assert "microsoft:" not in APP_JS


def test_css_logo_color_covers_active_sources() -> None:
    for key in ACTIVE_SOURCE_KEYS:
        assert f".source-logo.{key}" in STYLES
    assert ".source-logo.microsoft" not in STYLES


def test_short_name_map_consistent() -> None:
    assert SOURCE_SHORT_NAMES["lenovo"] == "联想"


@pytest.mark.asyncio
async def test_source_states_does_not_recreate_retired_source(db_session) -> None:
    """Live source state API must not resurrect archived Microsoft state rows."""
    db_session.add(SourceState(source="microsoft"))
    await db_session.commit()

    rows = await list_source_states(user=None, session=db_session)

    assert {row.source for row in rows} == set(ACTIVE_SOURCE_KEYS)
    assert "microsoft" not in {row.source for row in rows}
    retired = await db_session.get(SourceState, "microsoft")
    assert retired is not None
