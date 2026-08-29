import re
from pathlib import Path


def test_javascript_id_selectors_exist_in_html():
    html = Path("app/templates/index.html").read_text(encoding="utf-8")
    js = Path("app/static/app.js").read_text(encoding="utf-8")
    ids = set(re.findall(r'id="([A-Za-z0-9_-]+)"', html))
    selectors = set(re.findall(r"\$\('#([A-Za-z0-9_-]+)'\)", js))
    # Some controls are intentionally rendered after an async API response.
    dynamic_ids = {"add-search-result", "catalog-load-more"}
    missing = sorted(selectors - ids - dynamic_ids)
    assert not missing, missing


def test_new_pages_are_wired():
    html = Path("app/templates/index.html").read_text(encoding="utf-8")
    for page in ("library", "search", "imports", "tasks", "quality", "monitoring"):
        assert f'data-page-panel="{page}"' in html
        assert f'data-page="{page}"' in html


def test_source_health_center_is_wired_and_ids_are_unique():
    html = Path("app/templates/index.html").read_text(encoding="utf-8")
    ids = re.findall(r'id="([A-Za-z0-9_-]+)"', html)
    assert len(ids) == len(set(ids))
    for node_id in (
        "source-health-metrics",
        "source-health-filter",
        "source-health-table",
        "source-health-events-table",
        "source-control-modal",
    ):
        assert node_id in ids
    assert 'data-page-panel="sources"' in html
    assert 'data-page="sources"' in html


def test_runtime_monitoring_console_is_wired():
    html = Path("app/templates/index.html").read_text(encoding="utf-8")
    for node_id in (
        "runtime-status-banner",
        "runtime-metrics",
        "runtime-task-chart",
        "runtime-alert-list",
        "runtime-services-table",
        "runtime-queues-table",
        "runtime-sources-table",
    ):
        assert f'id="{node_id}"' in html
    assert 'data-page-panel="monitoring"' in html
    assert 'data-page="monitoring"' in html


def test_quality_control_center_is_wired():
    html = Path("app/templates/index.html").read_text(encoding="utf-8")
    for node_id in (
        "quality-metrics",
        "review-table",
        "artifact-table",
        "review-modal",
        "artifact-modal",
        "nav-review-badge",
    ):
        assert f'id="{node_id}"' in html
    assert 'data-page-panel="quality"' in html
    assert 'data-page="quality"' in html


def test_dialog_cancel_is_not_blocked_by_submit_handlers():
    """Cancel/× buttons use method=dialog + value=cancel; handlers must not always preventDefault."""
    js = Path("app/static/app.js").read_text(encoding="utf-8")
    html = Path("app/templates/index.html").read_text(encoding="utf-8")
    assert "function isCancelDialogSubmit" in js
    assert "isCancelDialogSubmit(event)" in js
    # All primary modal forms use method=dialog with cancel buttons.
    for form_id in (
        "channel-form",
        "rule-form",
        "user-form",
        "password-form",
        "api-key-form",
        "library-item-form",
        "import-form",
        "artifact-form",
        "source-control-form",
    ):
        assert f'id="{form_id}"' in html
        assert re.search(rf'id="{form_id}"[^>]*method="dialog"|method="dialog"[^>]*id="{form_id}"', html)
    assert 'value="cancel"' in html
    # Every modal submit handler that preventDefaults must first allow cancel.
    blocked = re.findall(
        r"async function (submit\w+)\(event\)\{(?!if\(isCancelDialogSubmit\(event\)\)return;)event\.preventDefault\(\)",
        js,
    )
    # version search is a page form (not dialog cancel), so it may preventDefault immediately.
    blocked = [name for name in blocked if name != "submitVersionSearch"]
    assert not blocked, f"modal submit handlers still block cancel: {blocked}"
