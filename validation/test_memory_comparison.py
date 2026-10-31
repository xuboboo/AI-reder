"""Reject biased, incomplete, malformed or regressed serialized evidence."""
from datetime import datetime, timedelta, timezone
import hashlib
import importlib.util
import json
from pathlib import Path
import xml.etree.ElementTree as ET

import pytest

spec = importlib.util.spec_from_file_location("memory_comparison", Path(__file__).resolve().parents[1] / "scripts/memory_comparison.py")
comparison = importlib.util.module_from_spec(spec)
spec.loader.exec_module(comparison)


@pytest.fixture
def evidence(tmp_path):
    folder = tmp_path / "windows-balanced"
    folder.mkdir()
    manifest = tmp_path / "source-manifest.json"
    manifest.write_text('{}')
    digest = hashlib.sha256(manifest.read_bytes()).hexdigest()
    now = datetime.now(timezone.utc)
    plan = {"order": comparison.ORDER, "seconds": 1800, "interval_seconds": 8,
            "created_at": now.isoformat(), "candidate_manifest_sha256": digest}
    (folder / "plan.json").write_text(json.dumps(plan))
    for index, version in enumerate(comparison.ORDER, 1):
        start = now + timedelta(seconds=(index - 1) * 1801)
        end = start + timedelta(seconds=1801)
        stem = folder / f"{index}-{version}"
        stem.with_suffix('.run.json').write_text(json.dumps({"version": version, "returncode": 0,
            "started_at": start.isoformat(), "ended_at": end.isoformat(), "candidate_manifest_sha256": digest}))
        doc = ET.Element('testsuite')
        ET.SubElement(doc, 'testcase', time='1800')
        ET.ElementTree(doc).write(stem.with_suffix('.xml'))
        rows = [{"iteration": n, "size": 78000 if n % 2 else 156000, "elapsed_seconds": n * 8,
                 "api_latencies_ms": [10] * 12, "task_wait_ms": 1, "task_processing_ms": 5,
                 "work_seconds": 1, "memory": {}} for n in range(1, 226)]
        stem.with_suffix('.jsonl').write_text('\n'.join(map(json.dumps, rows)))
    return folder


def alter(folder, filename, change):
    path = folder / filename
    doc = json.loads(path.read_text())
    change(doc)
    path.write_text(json.dumps(doc))


def test_complete_equal_workload_passes(evidence):
    result = comparison.evaluate(evidence)
    assert result['status'] == 'passed' and result['request_count_per_revision'] == 8100


def test_incomplete_run_stays_pending(evidence):
    (evidence / '6-after.xml').unlink()
    assert comparison.evaluate(evidence)['status'] == 'pending'


def test_overlapping_runs_are_rejected(evidence):
    first = json.loads((evidence / '1-before.run.json').read_text())
    alter(evidence, '2-after.run.json', lambda x: x.update(started_at=first['started_at']))
    assert comparison.evaluate(evidence)['status'] == 'failed'


def test_changed_source_is_rejected(evidence):
    (evidence.parent / 'source-manifest.json').write_text('{"changed":true}')
    assert comparison.evaluate(evidence)['status'] == 'failed'


def test_selected_or_reordered_runs_are_rejected(evidence):
    alter(evidence, 'plan.json', lambda x: x.update(order=['after'] * 6))
    assert comparison.evaluate(evidence)['status'] == 'failed'


@pytest.mark.parametrize('kind', ['tail_regression', 'missing_requests', 'unequal_samples', 'gap', 'nan', 'oom'])
def test_bad_raw_evidence_is_rejected(evidence, kind):
    path = evidence / '2-after.jsonl'
    rows = [json.loads(x) for x in path.read_text().splitlines()]
    if kind == 'tail_regression':
        # Only 1/6 of this run is slow: pooled P95 must see the tail even
        # though every per-run or per-window median remains unchanged.
        for row in rows[-40:]:
            row['api_latencies_ms'] = [20] * 12
    elif kind == 'missing_requests':
        rows[-1]['api_latencies_ms'].pop()
    elif kind == 'unequal_samples':
        rows.pop()
    elif kind == 'gap':
        rows[100]['elapsed_seconds'] += 70
    elif kind == 'nan':
        rows[0]['task_wait_ms'] = float('nan')
    else:
        rows[0]['memory']['memory.events'] = {'oom_kill': 1}
    path.write_text('\n'.join(map(json.dumps, rows)))
    assert comparison.evaluate(evidence)['status'] == 'failed'
