"""Run disposable Windows/Docker validation sequentially, never production.

Requires a fresh reports folder with frozen candidate/baseline snapshots and
source-manifest.json prepared beforehand. Stops on the first failed gate.
"""
from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import time
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
ORDER = ["before", "after", "after", "before", "before", "after"]


def now():
    return datetime.now(timezone.utc).isoformat()


async def wait_postgres_tcp(url, *, attempts=30, connector=None, sleep=asyncio.sleep):
    """Require an authenticated host TCP query, not the init-only Unix socket."""
    # The test itself uses SQLAlchemy's dialect URL; asyncpg accepts only the
    # native PostgreSQL scheme. Keep credentials/host/database unchanged.
    if url.startswith("postgresql+asyncpg://"):
        url = "postgresql://" + url.removeprefix("postgresql+asyncpg://")
    if connector is None:
        import asyncpg
        connector = asyncpg.connect
    for attempt in range(attempts):
        try:
            connection = await connector(dsn=url, timeout=2)
            try:
                assert await connection.fetchval("SELECT 1") == 1
            finally:
                await connection.close()
            return
        except (OSError, ConnectionError) as exc:
            if attempt + 1 == attempts:
                raise RuntimeError("disposable PostgreSQL host TCP probe did not become ready") from exc
            await sleep(1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reports", type=Path, required=True)
    parser.add_argument("--reuse-regressions-from", type=Path)
    args = parser.parse_args()
    reports = args.reports.resolve()
    assert reports.is_relative_to(ROOT / "tmp"), "only disposable task evidence is allowed"
    candidate, baseline = reports / "candidate", reports / "baseline"
    manifest = reports / "source-manifest.json"
    digest = hashlib.sha256(manifest.read_bytes()).hexdigest()
    revision = (reports / "runtime-revision.txt").read_text(encoding="utf-8").strip()
    image = f"pc-software-radar:memory-{revision[:7]}-{reports.name.rsplit('-', 1)[-1]}"
    stamp = reports.name
    def state(phase, **details):
        (reports / "driver-state.json").write_text(json.dumps({"phase": phase, "at": now(), **details}, indent=2), encoding="utf-8")
        print(phase, details, flush=True)
    def frozen():
        assert hashlib.sha256(manifest.read_bytes()).hexdigest() == digest
        assert all(hashlib.sha256((ROOT / name).read_bytes()).hexdigest() == expected
                   for name, expected in json.loads(manifest.read_text(encoding="utf-8")).items())
        assert all(hashlib.sha256((baseline / name).read_bytes()).hexdigest() == expected
                   for name, expected in json.loads((reports / "baseline-source-manifest.json").read_text(encoding="utf-8")).items())
    def run(command, name, cwd=ROOT, env=None):
        with (reports / f"{name}.log").open("w", encoding="utf-8") as log:
            subprocess.run([str(a) for a in command], cwd=cwd, env=env, stdout=log, stderr=subprocess.STDOUT,
                           check=True, creationflags=subprocess.CREATE_NO_WINDOW)
    def xmlcheck(name, minimum, skips):
        doc = ET.parse(reports / name).getroot()
        assert len(list(doc.iter("testcase"))) >= minimum
        assert not list(doc.iter("failure")) and not list(doc.iter("error"))
        assert len(list(doc.iter("skipped"))) == skips
    def docker(name, where="/validation", memory="2g"):
        return ["docker", "run", "--name", f"radar-memory-{stamp}-{name}", "--network", "none", "--memory", memory,
                "--tmpfs", "/tmp:rw,size=536870912,mode=1777", "--tmpfs", f"{where}/tmp:rw,size=67108864,mode=1777",
                "--mount", f"type=bind,source={reports},target=/reports",
                "--mount", f"type=bind,source={baseline},target=/baseline,readonly", "-w", where]
    def env_for(version, seconds, output):
        env = os.environ.copy()
        env.update(RADAR_MEMORY_SOAK_SECONDS=str(seconds), RADAR_MEMORY_SOAK_INTERVAL_SECONDS="8",
                   RADAR_MEMORY_SOAK_REPORT=str(output), RADAR_MEMORY_SOAK_PREFIX="/soft" if version == "after" else "")
        env.pop("RADAR_PHASE_REPORT", None)
        return env
    if (reports / "driver-state.json").exists():
        raise RuntimeError("do not overwrite a validation attempt")
    try:
        frozen()
        reuse = args.reuse_regressions_from
        if reuse:
            import shutil
            reuse = reuse.resolve()
            assert reuse.is_relative_to(ROOT / "tmp") and reuse != reports
            old = json.loads((reuse / "source-manifest.json").read_text(encoding="utf-8"))
            new = json.loads(manifest.read_text(encoding="utf-8"))
            differences = {key for key in old.keys() | new.keys() if old.get(key) != new.get(key)}
            assert differences <= {"scripts/run-memory-validation.py", "validation/test_memory_driver.py"}, differences
            for filename, minimum, skips in (("windows-final-recheck.xml", 1046, 0),
                                              ("linux-full-final.xml", 1046, 13), ("evidence-and-bounds.xml", 9, 0)):
                shutil.copy2(reuse / filename, reports / filename)
                xmlcheck(filename, minimum, skips)
            (reports / "regression-reuse.json").write_text(json.dumps({"from": str(reuse),
                "verified_manifest_differences": sorted(differences),
                "reason": "Only disposable PostgreSQL startup driver and its new tests changed; application, default tests and workload code identical."}, indent=2), encoding="utf-8")
        state("windows_regression")
        if not reuse:
            run([sys.executable, "-m", "pytest", "-q", "-o", "addopts=", "--junitxml=../windows-final-recheck.xml"], "windows-regression", candidate)
        xmlcheck("windows-final-recheck.xml", 1046, 0)
        if not reuse:
            run([sys.executable, "-m", "pytest", "tests/test_memory_optimization.py", "tests/test_tencent_run_collector_smoke.py",
                 "-q", "-o", "addopts=", "--junitxml=../evidence-and-bounds.xml"], "evidence-and-bounds", candidate)
        run([sys.executable, "-m", "pytest", "validation/test_memory_acceptance.py", "validation/test_memory_comparison.py",
             "validation/test_memory_driver.py",
             "-q", "-o", "addopts=", "--junitxml=../release-gate-tests.xml"], "release-gate-tests", candidate)
        frozen()
        state("linux_build_and_regression")
        run(["docker", "build", "-f", "deploy/Dockerfile.validation", "--build-context",
             f"validation={reports / 'docker-context'}", "-t", image, "."], "linux-build")
        if not reuse:
            run(docker("regression") + [image, "python", "-m", "pytest", "-q", "-o", "addopts=",
                "--basetemp=/tmp/regression", "-o", "cache_dir=/tmp/cache", "--junitxml=/reports/linux-full-final.xml"], "linux-regression")
        xmlcheck("linux-full-final.xml", 1046, 13)
        state("disposable_postgres")
        pg_name = f"radar-memory-{stamp}-pg"
        password = secrets.token_urlsafe(32)
        try:
            # A new randomly authenticated container/database, never production.
            subprocess.run(["docker", "run", "-d", "--name", pg_name, "-e", "POSTGRES_DB=memory_stream",
                            "-e", f"POSTGRES_PASSWORD={password}", "-p", "127.0.0.1::5432", "postgres:16"],
                           stdout=subprocess.DEVNULL, check=True)
            port = subprocess.check_output(["docker", "port", pg_name, "5432/tcp"], text=True).strip().rsplit(":", 1)[1]
            for _ in range(30):
                if subprocess.run(["docker", "exec", pg_name, "pg_isready", "-h", "127.0.0.1", "-U", "postgres", "-d", "memory_stream"],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0:
                    break
                time.sleep(1)
            else:
                raise RuntimeError("disposable PostgreSQL did not become ready")
            env = os.environ.copy()
            env["RADAR_TEST_DATABASE_URL"] = f"postgresql+asyncpg://postgres:{password}@127.0.0.1:{port}/memory_stream"
            asyncio.run(wait_postgres_tcp(env["RADAR_TEST_DATABASE_URL"]))
            run([sys.executable, "-m", "pytest", "validation/test_memory_postgres.py", "-q", "-o", "addopts=",
                 "--junitxml=../postgres-streaming.xml"], "postgres-streaming", candidate, env)
            xmlcheck("postgres-streaming.xml", 1, 0)
        finally:
            subprocess.run(["docker", "rm", "-f", pg_name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        frozen()
        state("sequential_models")
        for platform in ("windows", "linux"):
            for scenario in ("match", "enrichment"):
                for size in (78000, 156000):
                    for version in ("before", "after"):
                        name = (f"{'enrich' if scenario == 'enrichment' else scenario}-{version}-{'78k' if size == 78000 else '156k'}.json"
                                if platform == "windows" else f"linux-{scenario}-{version}-{size}.json")
                        options = ["--scenario", scenario, "--size", str(size), "--repeats", "3"]
                        if platform == "windows":
                            command = [sys.executable, candidate / "scripts/benchmark-memory.py", "--code-root",
                                       baseline if version == "before" else candidate, "--output", reports / name] + options
                        else:
                            command = docker(f"model-{scenario}-{version}-{size}") + [image, "python", "scripts/benchmark-memory.py",
                                "--code-root", "/baseline" if version == "before" else "/validation", "--output", f"/reports/{name}"] + options
                        run(command, name + ".driver")
        frozen()
        spec = importlib.util.spec_from_file_location("gate", ROOT / "scripts/check-memory-acceptance.py")
        gate = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(gate)
        assert not any(check["status"] == "failed" for check in gate.evaluate(reports)["checks"])
        spec = importlib.util.spec_from_file_location("comparison", ROOT / "scripts/memory_comparison.py")
        comparison = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(comparison)
        for platform in ("windows", "linux"):
            folder = reports / f"{platform}-balanced"
            plan = json.loads((folder / "plan.json").read_text(encoding="utf-8"))
            assert plan["candidate_manifest_sha256"] == digest
            for index, version in enumerate(ORDER, 1):
                frozen()
                state("serialized_comparison", platform=platform, index=index, version=version)
                stem = f"{index}-{version}"
                began = now()
                if platform == "windows":
                    command = [sys.executable, "-m", "pytest", "validation/test_memory_soak.py", "-q", "-o", "addopts=",
                               f"--junitxml={folder / (stem + '.xml')}"]
                    run(command, f"{platform}-{stem}", baseline if version == "before" else candidate,
                        env_for(version, 1800, folder / (stem + ".jsonl")))
                else:
                    where = "/baseline" if version == "before" else "/validation"
                    command = docker(f"comparison-{stem}", where) + ["-e", "RADAR_MEMORY_SOAK_SECONDS=1800",
                        "-e", "RADAR_MEMORY_SOAK_INTERVAL_SECONDS=8", "-e", f"RADAR_MEMORY_SOAK_PREFIX={plan['api_prefix'][version]}",
                        "-e", f"RADAR_MEMORY_SOAK_REPORT=/reports/{platform}-balanced/{stem}.jsonl", image,
                        "python", "-m", "pytest", "validation/test_memory_soak.py", "-q", "-o", "addopts=",
                        "--basetemp=/tmp/soak", "-o", "cache_dir=/tmp/cache", f"--junitxml=/reports/{platform}-balanced/{stem}.xml"]
                    run(command, f"{platform}-{stem}")
                (folder / (stem + ".run.json")).write_text(json.dumps({"version": version, "returncode": 0,
                    "started_at": began, "ended_at": now(), "candidate_manifest_sha256": digest}, indent=2), encoding="utf-8")
            result = comparison.evaluate(folder)
            (folder / "result.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
            assert result["status"] == "passed", result
        frozen()
        state("starting_observations")
        # Cross-platform observations start only after all functional/model/
        # serialized performance checks pass. They do not run another baseline.
        logs = []
        for ext in ("out", "err"):
            logs.append((reports / f"windows-long-after.{ext}.log").open("w", encoding="utf-8"))
        win_started = now()
        process = subprocess.Popen([sys.executable, "-m", "pytest", "validation/test_memory_soak.py", "-q", "-o", "addopts=",
            "--junitxml=../windows-long-after.xml"], cwd=candidate,
            env=env_for("after", 86400, reports / "windows-long-after.jsonl"),
            stdout=logs[0], stderr=logs[1], creationflags=subprocess.CREATE_NO_WINDOW)
        for log in logs:
            log.close()
        (reports / "windows-long.pid").write_text(str(process.pid), encoding="utf-8")
        (reports / "observation-state.json").write_text(json.dumps({"status": "starting_linux_observation",
            "windows_started_at": win_started, "windows_pid": process.pid,
            "candidate_manifest_sha256": digest}, indent=2), encoding="utf-8")
        command = docker("long-after", memory="1g")
        command.insert(2, "-d")
        command += ["-e", "RADAR_MEMORY_SOAK_SECONDS=86400", "-e", "RADAR_MEMORY_SOAK_INTERVAL_SECONDS=8",
            "-e", "RADAR_MEMORY_SOAK_PREFIX=/soft", "-e", "RADAR_MEMORY_SOAK_REPORT=/reports/linux-long-after.jsonl", image,
            "python", "-m", "pytest", "validation/test_memory_soak.py", "-q", "-o", "addopts=",
            "--basetemp=/tmp/soak", "-o", "cache_dir=/tmp/cache", "--junitxml=/reports/linux-long-after.xml"]
        run(command, "linux-long-start")
        observation = {"status": "observing", "windows_started_at": win_started, "windows_pid": process.pid,
                       "linux_started_at": now(), "linux_container": f"radar-memory-{stamp}-long-after",
                       "candidate_manifest_sha256": digest, "runtime_revision": revision}
        (reports / "observation-state.json").write_text(json.dumps(observation, indent=2), encoding="utf-8")
        state("observing", **{key: value for key, value in observation.items() if key != "status"})
    except BaseException as exc:
        state("failed", error=repr(exc))
        raise


if __name__ == "__main__":
    main()
