from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from app.models import NotificationStatus, TaskStatus
from app.services.runtime_monitoring import (
    bucket_runtime_timeline,
    build_runtime_alerts,
    derive_overall_status,
    percentile,
)


def test_percentile_interpolates_and_handles_empty():
    assert percentile([], 0.95) is None
    assert percentile([1], 0.95) == 1
    assert percentile([1, 2, 3, 4], 0.5) == 2.5


def test_runtime_alerts_and_overall_status():
    summary = {
        "services": {"missing_core_services": ["notifier"], "stale_instance_count": 1},
        "tasks": {"backlog": 6000, "oldest_backlog_age_seconds": 4000, "expired_lease_count": 1, "created_in_window": 100, "success_rate": 80},
        "notifications": {"dead_in_window": 2, "delivery_success_rate": 80, "sent_in_window": 20, "oldest_pending_age_seconds": 1000},
        "sources": {"sources": [{"source": "tencent", "status": "blocked", "cooldown_reason": "HTTP 403"}]},
        "database": {"available": False, "error": "offline"},
        "messaging": {"available": False, "error": "offline"},
        "quality": {"high_risk_pending": 2, "oldest_pending_age_seconds": 90000, "artifact_failures_in_window": 1},
    }
    alerts = build_runtime_alerts(summary)
    assert any(alert["code"] == "services.missing" for alert in alerts)
    assert any(alert["code"] == "tasks.backlog.critical" for alert in alerts)
    assert any(alert["code"] == "quality.high_risk" for alert in alerts)
    assert any(alert["code"] == "quality.artifact_failed" for alert in alerts)
    assert derive_overall_status(alerts) == "critical"


def test_runtime_timeline_buckets_events():
    now = datetime(2026, 8, 6, 8, 0, tzinfo=timezone.utc)
    task_ok = SimpleNamespace(created_at=now - timedelta(minutes=35), finished_at=now - timedelta(minutes=30), status=TaskStatus.SUCCEEDED)
    task_bad = SimpleNamespace(created_at=now - timedelta(minutes=5), finished_at=now - timedelta(minutes=2), status=TaskStatus.FAILED)
    notification = SimpleNamespace(created_at=now - timedelta(minutes=20), sent_at=now - timedelta(minutes=18), status=NotificationStatus.SENT)
    probe = SimpleNamespace(created_at=now - timedelta(minutes=10), success=False)
    points = bucket_runtime_timeline(now=now, hours=1, bucket_minutes=10, tasks=[task_ok, task_bad], notifications=[notification], probes=[probe])
    assert sum(point["tasks_created"] for point in points) == 2
    assert sum(point["tasks_succeeded"] for point in points) == 1
    assert sum(point["tasks_failed"] for point in points) == 1
    assert sum(point["notifications_sent"] for point in points) == 1
    assert sum(point["source_probes_failed"] for point in points) == 1


def test_rows_as_objects_maps_sqlalchemy_style_tuples():
    from app.monitoring_api import _rows_as_objects

    rows = _rows_as_objects(
        [
            (datetime(2026, 8, 6, 1, 0, tzinfo=timezone.utc), datetime(2026, 8, 6, 1, 5, tzinfo=timezone.utc), TaskStatus.SUCCEEDED),
            (datetime(2026, 8, 6, 1, 10, tzinfo=timezone.utc), None, TaskStatus.FAILED),
        ],
        ["created_at", "finished_at", "status"],
    )
    assert rows[0].status == TaskStatus.SUCCEEDED
    assert rows[1].finished_at is None
    points = bucket_runtime_timeline(
        now=datetime(2026, 8, 6, 2, 0, tzinfo=timezone.utc),
        hours=2,
        bucket_minutes=30,
        tasks=rows,
        notifications=[],
        probes=[],
    )
    assert sum(point["tasks_created"] for point in points) == 2
    assert sum(point["tasks_succeeded"] for point in points) == 1
