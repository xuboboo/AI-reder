"""Release-gate checks, run explicitly outside the ordinary business suite."""
import hashlib
import importlib.util
import json
from pathlib import Path
import xml.etree.ElementTree as ET

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("memory_acceptance", ROOT / "scripts/check-memory-acceptance.py")
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)


@pytest.fixture
def complete_evidence(tmp_path):
    def xml(filename, count, seconds=1):
        suite = ET.Element("testsuite", tests=str(count), failures="0", errors="0")
        for index in range(count):
            ET.SubElement(suite, "testcase", name=f"case{index}", time=str(seconds))
        ET.ElementTree(suite).write(tmp_path / filename)
    xml("windows-final-recheck.xml", 1046)
    xml("linux-full-final.xml", 1046)
    xml("evidence-and-bounds.xml", 9)
    xml("postgres-streaming.xml", 1)
    xml("release-gate-tests.xml", 5)
    name = "app/services/bounded_tasks.py"
    (tmp_path / "source-manifest.json").write_text(json.dumps({name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest()}))
    for platform in ("windows", "linux"):
        for scenario in ("match", "enrichment"):
            for size in (78000, 156000):
                for version in ("before", "after"):
                    if platform == "windows":
                        filename = f"{'enrich' if scenario == 'enrichment' else scenario}-{version}-{'78k' if size == 78000 else '156k'}.json"
                    else:
                        filename = f"linux-{scenario}-{version}-{size}.json"
                    row = {"digest": "same", "seconds": 1 if version == "before" else .9,
                           "memory": {"peak_rss_bytes": 100 if version == "before" else 90}}
                    (tmp_path / filename).write_text(json.dumps({"runs": [row] * 3}))
        xml(f"{platform}-fixed-before.xml", 1, 1800)
        xml(f"{platform}-long-after.xml", 1, 86400)
        for version, duration in (("fixed-before", 1800), ("long-after", 86400)):
            rows = [{"elapsed_seconds": elapsed, "api_p95_ms": 10, "task_ms": 10, "work_seconds": 1,
                     "api_latencies_ms": [10] * 12, "task_wait_ms": 1, "task_processing_ms": 10,
                     "memory": {"rss_bytes": 100, "memory.events": {"oom_kill": 0}}}
                    for elapsed in range(60, duration + 1, 60)]
            (tmp_path / f"{platform}-{version}.jsonl").write_text("\n".join(map(json.dumps, rows)))
    return tmp_path


def test_complete_evidence_passes(complete_evidence):
    assert gate.evaluate(complete_evidence)["release_ready"]


def test_partial_observation_cannot_release(complete_evidence):
    (complete_evidence / "windows-long-after.xml").unlink()
    result = gate.evaluate(complete_evidence)
    assert result["status"] == "pending" and not result["release_ready"]


def test_changed_source_cannot_release(complete_evidence):
    (complete_evidence / "source-manifest.json").write_text(json.dumps({"app/services/bounded_tasks.py": "changed"}))
    assert gate.evaluate(complete_evidence)["status"] == "failed"


def test_performance_regression_cannot_release(complete_evidence):
    path = complete_evidence / "match-after-78k.json"
    document = json.loads(path.read_text())
    document["runs"][0]["seconds"] = 2
    document["runs"][1]["seconds"] = 2
    path.write_text(json.dumps(document))
    assert gate.evaluate(complete_evidence)["status"] == "failed"


def test_oom_cannot_release(complete_evidence):
    path = complete_evidence / "linux-long-after.jsonl"
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    rows[-1]["memory"]["memory.events"]["oom_kill"] = 1
    path.write_text("\n".join(map(json.dumps, rows)))
    assert gate.evaluate(complete_evidence)["status"] == "failed"


def test_unfinished_balanced_plan_cannot_fall_back_to_old_pass(complete_evidence):
    (complete_evidence / "windows-balanced").mkdir()
    result = gate.evaluate(complete_evidence)
    assert not result["release_ready"]
    assert next(row for row in result["checks"] if row["name"] == "windows mixed-load performance")["status"] == "pending"


def test_current_regression_count_is_required(complete_evidence):
    path = complete_evidence / "windows-final-recheck.xml"
    doc = ET.parse(path)
    doc.getroot().remove(doc.getroot()[-1])
    doc.write(path)
    assert gate.evaluate(complete_evidence)["status"] == "failed"


def test_balanced_comparison_still_requires_observation_samples(complete_evidence):
    (complete_evidence / "windows-balanced").mkdir()
    (complete_evidence / "windows-long-after.jsonl").unlink()
    result = gate.evaluate(complete_evidence)
    assert next(row for row in result["checks"] if row["name"] == "windows observation samples")["status"] == "pending"
