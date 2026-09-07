"""Catalog source registry + dashboard filter bindings (v1).

Adding a collector used to leave the dashboard's source dropdowns stale
(hardcoded tencent/qihoo360 options), so every source surfaced by the API
registry must be reflected in the HTML placeholders, the JS name maps and
the CSS logo palette.
"""
from __future__ import annotations

import re
from pathlib import Path

from app.api import SOURCE_SHORT_NAMES, list_catalog_sources
from app.collectors import COLLECTOR_TYPES

ROOT = Path(__file__).resolve().parent.parent
INDEX = (ROOT / "app" / "templates" / "index.html").read_text(encoding="utf-8")
APP_JS = (ROOT / "app" / "static" / "app.js").read_text(encoding="utf-8")
STYLES = (ROOT / "app" / "static" / "styles.css").read_text(encoding="utf-8")


def test_registry_lists_every_store_collector() -> None:
    import asyncio

    result = asyncio.run(list_catalog_sources(user=None))
    keys = [item["key"] for item in result["store"]]
    assert keys == list(COLLECTOR_TYPES)
    assert "lenovo" in keys
    extended_keys = [item["key"] for item in result["extended"]]
    assert "custom_library" in extended_keys
    for item in result["store"]:
        assert item["name"] and item["short"]


def test_filter_options_are_not_hardcoded() -> None:
    # The static options were removed in favour of JS-filled placeholders.
    for select_id in ("events-source", "catalog-source", "source-health-filter"):
        assert re.search(
            rf'id="{select_id}"[^>]*></?[^>]*>', INDEX
        ) or f'id="{select_id}"' in INDEX
    # No leftover hardcoded store options outside the placeholder shell.
    assert '<option value="qihoo360">' not in INDEX
    assert '<option value="lenovo">' not in INDEX


def test_rule_sources_grid_is_dynamic() -> None:
    assert 'id="rule-sources-grid"' in INDEX
    assert 'value="custom_library">' not in INDEX  # rendered by JS, not static


def test_js_name_maps_cover_the_registry() -> None:
    for key in COLLECTOR_TYPES:
        assert f"lenovo:" in APP_JS  # at least the new source is mapped
        assert f"{key}:" in APP_JS
    assert "联想应用商店" in APP_JS
    assert "'联想'" in APP_JS


def test_css_logo_color_covers_store_sources() -> None:
    for key in ["tencent", "qihoo360", "lenovo", "microsoft"]:
        assert f".source-logo.{key}" in STYLES


def test_short_name_map_consistent() -> None:
    assert SOURCE_SHORT_NAMES["lenovo"] == "联想"
