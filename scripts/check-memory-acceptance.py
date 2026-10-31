"""Evaluate saved evidence; never deploy or change application settings.

Exit 0 = all release gates passed, 1 = failed, 2 = evidence still pending.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import math
import json
from pathlib import Path
import statistics
import xml.etree.ElementTree as ET


def median(rows, key):
    return statistics.median(row[key] for row in rows)


def p95(values):
    return sorted(values)[max(0, math.ceil(len(values) * .95) - 1)]


def evaluate(root):
    checks = []
    def add(name, status, **details):
        checks.append({"name": name, "status": status, **details})
    manifest = root / "source-manifest.json"
    if not manifest.exists():
        add("Observed source identity", "pending")
    else:
        project = Path(__file__).resolve().parents[1]
        changed = [name for name, digest in json.loads(manifest.read_text(encoding="utf-8")).items()
                   if not (project / name).is_file() or hashlib.sha256((project / name).read_bytes()).hexdigest() != digest]
        add("Observed source identity", "failed" if changed else "passed", changed=changed)
    def junit(name, filename, minimum_seconds=0, minimum_tests=1, allowed_skips=()):
        path = root / filename
        if not path.exists():
            add(name, "pending", file=filename)
            return False
        try:
            document = ET.parse(path).getroot()
            suites = list(document.iter("testsuite"))
            failures = sum(int(row.get("failures", 0)) + int(row.get("errors", 0)) for row in suites)
            cases = list(document.iter("testcase"))
            seconds = max((float(case.get("time", "0")) for case in cases), default=0)
            skipped = [case for case in cases if case.find("skipped") is not None]
            unexpected_skips = [case.get("name") for case in skipped if not any(
                case.get("name") == allowed or (allowed.endswith("[") and case.get("name", "").startswith(allowed))
                for allowed in allowed_skips)]
            ok = not failures and len(cases) >= minimum_tests and seconds >= minimum_seconds and not unexpected_skips
            add(name, "passed" if ok else "failed", failures=failures, tests=len(cases), seconds=seconds,
                skipped=sum(1 for case in cases if case.find("skipped") is not None), file=filename)
            return ok
        except ET.ParseError:
            add(name, "pending", file=filename)
            return False
    junit("Windows regression", "windows-final-recheck.xml", minimum_tests=1046)
    junit("Linux regression", "linux-full-final.xml", minimum_tests=1046, allowed_skips=(
        "test_compose_config_accepts_strong_temporary_credentials_without_reading_dotenv",
        "test_search_recovers_after_reload_and_ignores_stale_results",
        "test_windows_exited_process_with_open_handle_is_dead",
        "test_windows_self_probe_returns_positive_epoch",
        "test_windows_missing_pid_is_unknown_not_dead",
        "test_guard_decisions_and_foreign_process_isolation[",
    ))
    junit("Evidence persistence and bounded cancellation", "evidence-and-bounds.xml", minimum_tests=9)
    junit("PostgreSQL streamed read and batched update", "postgres-streaming.xml")
    junit("Release gate rejection scenarios", "release-gate-tests.xml", minimum_tests=5)
    for platform in ("windows", "linux"):
        for scenario in ("match", "enrichment"):
            for size in (78000, 156000):
                if platform == "windows":
                    names = [f"{'enrich' if scenario == 'enrichment' else scenario}-{version}-{'78k' if size == 78000 else '156k'}.json" for version in ("before", "after")]
                else:
                    names = [f"linux-{scenario}-{version}-{size}.json" for version in ("before", "after")]
                if not all((root / name).exists() for name in names):
                    add(f"{platform} {scenario} {size}", "pending")
                    continue
                before, after = [json.loads((root / name).read_text(encoding="utf-8"))["runs"] for name in names]
                equal = len(before) == len(after) == 3 and len({row["digest"] for row in before + after}) == 1
                time_ratio = median(after, "seconds") / median(before, "seconds")
                peak_before = statistics.median(row["memory"]["peak_rss_bytes"] for row in before)
                peak_after = statistics.median(row["memory"]["peak_rss_bytes"] for row in after)
                add(f"{platform} {scenario} {size}", "passed" if equal and time_ratio <= 1.05 and peak_after < peak_before else "failed",
                    equivalent=equal, time_ratio=time_ratio, peak_before=peak_before, peak_after=peak_after)
        balanced = root / f"{platform}-balanced"
        if balanced.exists():
            spec = importlib.util.spec_from_file_location("memory_comparison", Path(__file__).with_name("memory_comparison.py"))
            comparison = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(comparison)
            result = comparison.evaluate(balanced)
            add(f"{platform} mixed-load performance", **result)
        baseline_ok = False if balanced.exists() else junit(f"{platform} fixed-rate 30 minute baseline", f"{platform}-fixed-before.xml", 1800)
        long_ok = junit(f"{platform} 24 hour observation", f"{platform}-long-after.xml", 86400)
        # A reviewed serialized comparison is separate from the long-running
        # memory/stability observation. Preserve the legacy path for old reports.
        files = [root / f"{platform}-long-after.jsonl"] if balanced.exists() else [root / f"{platform}-fixed-before.jsonl", root / f"{platform}-long-after.jsonl"]
        if not all(path.exists() for path in files):
            add(f"{platform} observation samples", "pending")
            if not balanced.exists():
                add(f"{platform} mixed-load performance", "pending")
            continue
        rows = [[json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()] for path in files]
        if balanced.exists():
            rows.insert(0, [])
        before, after = [[row for row in series if 60 <= row["elapsed_seconds"] <= 1800] for series in rows]
        if balanced.exists():
            pass
        elif not before or not after or rows[0][-1]["elapsed_seconds"] < 1770 or rows[1][-1]["elapsed_seconds"] < 1770:
            add(f"{platform} mixed-load performance", "failed" if baseline_ok and long_ok else "pending")
        else:
            try:
                ratios = {"api_p95_ms": p95([latency for row in after for latency in row["api_latencies_ms"]]) /
                          p95([latency for row in before for latency in row["api_latencies_ms"]]),
                          "work_seconds": median(after, "work_seconds") / median(before, "work_seconds")}
                for key in ("task_wait_ms", "task_processing_ms"):
                    ratios[key] = p95([row[key] for row in after]) / p95([row[key] for row in before])
                add(f"{platform} mixed-load performance", "passed" if max(ratios.values()) <= 1.05 else "failed", ratios=ratios)
            except (KeyError, IndexError, ZeroDivisionError):
                add(f"{platform} mixed-load performance", "failed", reason="per-request or task latency evidence missing")
        if long_ok:
            elapsed = [row["elapsed_seconds"] for row in rows[1]]
            largest_gap = max((b - a for a, b in zip([0] + elapsed, elapsed + [86400])), default=86400)
            continuous = bool(elapsed) and elapsed[-1] >= 86370 and largest_gap <= 60
            add(f"{platform} continuous observation", "passed" if continuous else "failed", largest_sample_gap_seconds=largest_gap)
            stable = [row for row in rows[1] if row["elapsed_seconds"] >= 3600]
            if len(stable) < 20:
                add(f"{platform} memory plateau", "failed", reason="insufficient sustained samples")
            else:
                third = len(stable) // 3
                ratios = {}
                for metric in ("rss_bytes", "private_bytes", "pss_bytes"):
                    if all(row["memory"].get(metric) is not None for row in stable):
                        early = statistics.median(row["memory"][metric] for row in stable[:third])
                        late = statistics.median(row["memory"][metric] for row in stable[-third:])
                        ratios[metric] = late / early
                oom = max((row["memory"].get("memory.events", {}).get("oom_kill", 0) for row in stable), default=0)
                add(f"{platform} memory plateau", "passed" if ratios and max(ratios.values()) <= 1.05 and not oom else "failed", ratios=ratios, oom_kills=oom)
    status = "failed" if any(row["status"] == "failed" for row in checks) else "pending" if any(row["status"] == "pending" for row in checks) else "passed"
    return {"status": status, "release_ready": status == "passed", "checks": checks}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reports", type=Path, default=Path("tmp/memory-optimization"))
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    result = evaluate(args.reports)
    content = json.dumps(result, indent=2)
    if args.output:
        args.output.write_text(content, encoding="utf-8")
    print(content)
    raise SystemExit({"passed": 0, "failed": 1, "pending": 2}[result["status"]])
