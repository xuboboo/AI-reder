from app.services.prometheus_snapshot import _metric, render_database_metrics_error


def test_prometheus_label_escaping_and_sorting():
    line = _metric("radar_test", 3, {"z": 'a"b', "a": "x\\y\n"})
    assert line == 'radar_test{a="x\\\\y\\n",z="a\\"b"} 3'


def test_database_metrics_error_does_not_expose_message():
    text = render_database_metrics_error(RuntimeError("postgres://user:secret@example"))
    assert "secret" not in text
    assert 'type="RuntimeError"' in text
    assert "radar_db_snapshot_success 0" in text
