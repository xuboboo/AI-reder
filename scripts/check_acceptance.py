"""Run the local acceptance gate; no deployment or live-data writes.

Usage: python scripts/check_acceptance.py [--node PATH]
Every run creates new evidence under outputs/acceptance. A passing summary is
written only after all checks and source identity verification succeed.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4
from xml.etree import ElementTree

SOURCE_DIRS = ("app", "alembic", "scripts", "tests", "docs", "deploy", "examples")
ROOT_FILES = (
    "pyproject.toml", "requirements.txt", "requirements.lock.txt", "requirements-dev.txt",
    "alembic.ini", "Dockerfile", "docker-compose.yml", "BUILD_INFO.txt", "VALIDATION.md",
    "README.md", "README.zh-CN.md", "AGENTS.md", ".env.example", ".gitignore", ".dockerignore",
)
IGNORED_PARTS = {"__pycache__", ".pytest_cache", "node_modules", ".git"}


def source_snapshot(root: Path) -> dict[str, str]:
    paths = {root / name for name in ROOT_FILES}
    for directory in SOURCE_DIRS:
        paths.update((root / directory).rglob("*"))
    result = {}
    for path in sorted(paths):
        relative = path.relative_to(root)
        if (not path.is_file() or IGNORED_PARTS.intersection(relative.parts)
                or path.suffix in {".pyc", ".pyo"}
                or (path.name.startswith(".env") and relative.as_posix() != ".env.example")):
            continue
        if not path.resolve().is_relative_to(root.resolve()):
            raise ValueError(f"Source link escapes repository: {relative}")
        result[relative.as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return result


def result_counts(path: Path) -> dict[str, int]:
    tree = ElementTree.parse(path).getroot()
    # Count actual testcase nodes, rather than trusting aggregate attributes.
    cases = list(tree.iter("testcase"))
    if not cases:
        raise ValueError("JUnit report contains no test cases")
    return {"tests": len(cases), **{
        name: sum(case.find(tag) is not None for case in cases)
        for name, tag in (("failures", "failure"), ("errors", "error"), ("skipped", "skipped"))
    }}


def run_gate(root: Path, node: str) -> tuple[int, Path]:
    destination = root / "outputs" / "acceptance" / (
        datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid4().hex[:12]
    )
    destination.mkdir(parents=True, exist_ok=False)
    summary = {"status": "running", "started_at": datetime.now(UTC).isoformat(), "checks": []}
    summary_path = destination / "summary.json"

    def save() -> None:
        summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

    save()
    try:
        before = source_snapshot(root)
        (destination / "source-before.json").write_text(json.dumps(before, indent=2), encoding="utf-8")
        node_path = shutil.which(node)
        if node_path is None:
            raise ValueError("Node executable missing; provide --node PATH")
        environment = dict(os.environ)
        environment.pop("PYTEST_ADDOPTS", None)
        pytest = [sys.executable, "-m", "pytest", "tests", "-o", "addopts=", "-q", "-p", "no:cacheprovider", "-W", "error"]
        checks = [
            ("dependencies", [sys.executable, "-m", "pip", "check"]),
            ("frontend", [node_path, "tests/test_yingyongbao_import_ui.mjs"]),
            ("collection", [*pytest, "--collect-only"]),
            ("full-suite", [*pytest, "--tb=short", f"--junitxml={destination / 'full-suite.xml'}"]),
        ]
        for name, command in checks:
            print(f"Acceptance: {name}", flush=True)
            log = destination / f"{name}.log"
            with log.open("wb") as stream:
                completed = subprocess.run(command, cwd=root, env=environment,
                                           stdout=stream, stderr=subprocess.STDOUT, check=False)
            summary["checks"].append({"name": name, "exit_code": completed.returncode, "log": log.name})
            save()
            if completed.returncode != 0:
                raise ValueError(f"{name} failed; see {log.name}")
            if name == "collection":
                nodeids = [line for line in log.read_text(encoding="utf-8", errors="replace").splitlines()
                           if line.startswith("tests/") and "::" in line]
                if not nodeids or len(nodeids) != len(set(nodeids)):
                    raise ValueError("Full test collection is empty or contains duplicate IDs")
                summary["collected_tests"] = len(nodeids)
        counts = result_counts(destination / "full-suite.xml")
        summary["full_suite"] = counts
        if counts["tests"] != summary["collected_tests"] or any(counts[k] for k in ("failures", "errors", "skipped")):
            raise ValueError("JUnit results must cover full collection with no failures, errors or skips")
        after = source_snapshot(root)
        (destination / "source-after.json").write_text(json.dumps(after, indent=2), encoding="utf-8")
        changes = sorted(name for name in before.keys() | after.keys() if before.get(name) != after.get(name))
        summary["changed_files"] = changes
        if changes:
            raise ValueError("Source changed during acceptance; run the entire gate again")
        summary["status"] = "passed"
        summary["source_file_count"] = len(before)
        return_code = 0
    except (OSError, ValueError, ElementTree.ParseError) as exc:
        summary["status"] = "failed"
        summary["error"] = str(exc)
        return_code = 1
    finally:
        summary["finished_at"] = datetime.now(UTC).isoformat()
        save()
        print(f"Acceptance {summary['status']}: {summary_path}", flush=True)
    return return_code, destination


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--node", default="node", help="Node executable name or path")
    args = parser.parse_args()
    code, _ = run_gate(Path(__file__).resolve().parents[1], args.node)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
