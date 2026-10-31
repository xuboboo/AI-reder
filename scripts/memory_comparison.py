"""Validate a prespecified, serialized three-pair mixed-load comparison.

All requests are pooled, including cold-start samples. Failed attempts remain
separate evidence; this module never retries, selects runs, or changes limits.
"""
from __future__ import annotations

from datetime import datetime
import hashlib
import json
import math
from pathlib import Path
import statistics
import xml.etree.ElementTree as ET

ORDER = ["before", "after", "after", "before", "before", "after"]


def p95(values):
    return sorted(values)[math.ceil(len(values) * .95) - 1]


def evaluate(directory: Path):
    planfile = directory / "plan.json"
    if not planfile.exists():
        return {"status": "pending", "reason": "prespecified comparison plan missing"}
    try:
        plan = json.loads(planfile.read_text(encoding="utf-8"))
        assert plan["order"] == ORDER and plan["seconds"] == 1800 and plan["interval_seconds"] == 8
        manifest = directory.parent / "source-manifest.json"
        assert plan["candidate_manifest_sha256"] == hashlib.sha256(manifest.read_bytes()).hexdigest()
        planned_at = datetime.fromisoformat(plan["created_at"])
        groups = {"before": [], "after": []}
        prior_end = planned_at
        counts = []
        durations = {"before": [], "after": []}
        for index, version in enumerate(ORDER, 1):
            stem = directory / f"{index}-{version}"
            paths = [stem.with_suffix(ext) for ext in (".jsonl", ".xml", ".run.json")]
            if not all(path.exists() for path in paths):
                return {"status": "pending", "reason": f"run {index} is incomplete"}
            data, xml, record = paths
            run = json.loads(record.read_text(encoding="utf-8"))
            start, end = [datetime.fromisoformat(run[key]) for key in ("started_at", "ended_at")]
            assert start >= prior_end and end > start
            assert run["version"] == version and run["returncode"] == 0
            assert run["candidate_manifest_sha256"] == plan["candidate_manifest_sha256"]
            prior_end = end
            doc = ET.parse(xml).getroot()
            cases = list(doc.iter("testcase"))
            assert cases and not any(list(doc.iter(tag)) for tag in ("failure", "error", "skipped"))
            assert max(float(case.get("time", "0")) for case in cases) >= 1800
            rows = [json.loads(line) for line in data.read_text(encoding="utf-8").splitlines() if line.strip()]
            assert rows and rows[-1]["elapsed_seconds"] >= 1770
            elapsed = [row["elapsed_seconds"] for row in rows]
            assert all(0 < b - a <= 60 for a, b in zip([0] + elapsed, elapsed))
            assert elapsed[-1] <= 1860
            for number, row in enumerate(rows, 1):
                assert row["iteration"] == number and row["size"] == (78000 if number % 2 else 156000)
                assert row.get("api_prefix", "") == plan.get("api_prefix", {}).get(version, "")
                assert len(row["api_latencies_ms"]) == 12
                values = row["api_latencies_ms"] + [row[key] for key in ("task_wait_ms", "task_processing_ms", "work_seconds")]
                assert all(isinstance(v, (int, float)) and math.isfinite(v) and v >= 0 for v in values)
                assert not row["memory"].get("memory.events", {}).get("oom_kill", 0)
            counts.append(len(rows))
            groups[version].extend(rows)
            durations[version].append((end - start).total_seconds())
        assert len(set(counts)) == 1, "unequal workload counts"
        ratios = {}
        for key in ("api_p95_ms", "task_wait_ms", "task_processing_ms"):
            values = {version: ([v for row in rows for v in row["api_latencies_ms"]]
                                if key == "api_p95_ms" else [row[key] for row in rows])
                      for version, rows in groups.items()}
            baseline = p95(values["before"])
            assert baseline > 0
            ratios[key] = p95(values["after"]) / baseline
        ratios["work_seconds"] = (statistics.median(row["work_seconds"] for row in groups["after"]) /
                                   statistics.median(row["work_seconds"] for row in groups["before"]))
        throughput = ((len(groups["after"]) / sum(durations["after"])) /
                      (len(groups["before"]) / sum(durations["before"])))
        passed = max(ratios.values()) <= 1.05 and throughput >= .95
        return {"status": "passed" if passed else "failed", "ratios": ratios,
                "throughput_ratio": throughput, "runs_per_revision": 3,
                "request_count_per_revision": len(groups["before"]) * 12,
                "method": "serialized ABBAAB; pooled complete request sets; no exclusions"}
    except (AssertionError, ValueError, KeyError, TypeError, ZeroDivisionError, OSError, ET.ParseError) as exc:
        return {"status": "failed", "reason": str(exc) or "invalid comparison evidence"}
