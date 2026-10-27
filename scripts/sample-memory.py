"""Read-only process-tree / container sampler. Output contains no command lines.

python scripts/sample-memory.py --duration 1800 --interval 15 --output tmp/memory.jsonl
python scripts/sample-memory.py --pid 1 --duration 86400 --output /reports/memory.jsonl
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import time


def process_rows():
    if os.name == "nt":
        command = "Get-CimInstance Win32_Process | Select-Object ProcessId,ParentProcessId,Name,CreationDate,WorkingSetSize,PrivatePageCount,CommandLine | ConvertTo-Json -Compress"
        rows = json.loads(subprocess.check_output(["powershell.exe", "-NoProfile", "-Command", command], encoding="utf-8"))
        return [{"pid": int(r["ProcessId"]), "parent": int(r["ParentProcessId"]),
                 "name": r["Name"], "identity": r["CreationDate"],
                 "rss_bytes": int(r["WorkingSetSize"]), "private_bytes": int(r["PrivatePageCount"]),
                 "command": r["CommandLine"] or ""} for r in rows]
    result = []
    for path in Path("/proc").glob("[0-9]*"):
        try:
            fields = (path / "stat").read_text().rsplit(")", 1)[1].split()
            row = {"pid": int(path.name), "parent": int(fields[1]), "identity": fields[19],
                   "name": (path / "comm").read_text().strip(),
                   "command": (path / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace"),
                   "rss_bytes": int(fields[21]) * os.sysconf("SC_PAGE_SIZE")}
            try:
                row["cwd"] = str((path / "cwd").resolve(strict=True))
            except OSError:
                row["cwd"] = None
            try:
                values = {line.split(":")[0]: int(line.split()[1]) * 1024 for line in (path / "smaps_rollup").read_text().splitlines() if ":" in line and line.split()[1].isdigit()}
                row.update(pss_bytes=values.get("Pss"), private_bytes=values.get("Private_Clean", 0) + values.get("Private_Dirty", 0))
            except (OSError, ValueError):
                row.update(pss_bytes=None, private_bytes=None)
            result.append(row)
        except (OSError, ValueError, IndexError):
            continue
    return result


def descendants(rows, roots):
    selected = set(roots)
    while True:
        expanded = selected | {r["pid"] for r in rows if r["parent"] in selected}
        if expanded == selected:
            return [r for r in rows if r["pid"] in selected]
        selected = expanded


def cgroup_memory():
    # cgroup v2 (Docker defaults); unavailable counters remain explicitly absent.
    root = Path("/sys/fs/cgroup")
    result = {}
    for name in ("memory.current", "memory.peak", "memory.max"):
        try:
            raw = (root / name).read_text().strip()
            result[name] = int(raw) if raw.isdigit() else raw
        except OSError:
            pass
    try:
        result["memory.events"] = dict((key, int(value)) for key, value in (line.split() for line in (root / "memory.events").read_text().splitlines()))
    except OSError:
        pass
    if not result:
        for name in ("memory.usage_in_bytes", "memory.max_usage_in_bytes", "memory.limit_in_bytes", "memory.failcnt", "memory.oom_control"):
            try:
                raw = (root / "memory" / name).read_text().strip()
                result[name] = int(raw) if raw.isdigit() else raw
            except OSError:
                pass
    return result


def docker_memory(project):
    ids = subprocess.check_output(["docker", "ps", "-q", "--filter", f"label=com.docker.compose.project={project}"], text=True).split()
    if not ids:
        return []
    stats = [json.loads(line) for line in subprocess.check_output(["docker", "stats", "--no-stream", "--format", "{{json .}}", *ids], text=True).splitlines()]
    # Inspect only selected nonsensitive fields, never environment variables.
    state = [json.loads(subprocess.check_output(["docker", "inspect", "--format", '{"id":"{{.Id}}","oom_killed":{{.State.OOMKilled}},"restart_count":{{.RestartCount}},"memory_limit":{{.HostConfig.Memory}}}', item], text=True)) for item in ids]
    return {"stats": stats, "state": state}


def snapshot(root, pids=(), docker_project=None):
    rows = process_rows()
    roots = set(pids)
    if not roots:
        marker = str(root.resolve()).lower()
        # Anchor ownership in the project path; system Python alone is insufficient.
        roots = {r["pid"] for r in rows if
                 (marker in r["command"].lower() and any(x in r["command"] for x in ("app.service_launcher", "_run_service.ps1"))) or
                 (os.name != "nt" and (r.get("cwd") or "").lower() == marker and
                  any(x in r["command"] for x in ("app.workers.", "app.scheduler", "app.notifier", "app.main:app", "app.entrypoint:app")))}
    selected = descendants(rows, roots)
    public = [{k: v for k, v in row.items() if k not in {"command", "cwd"}} for row in selected]
    total = {field: sum(r[field] for r in public) if public and all(r.get(field) is not None for r in public) else None
             for field in ("rss_bytes", "private_bytes", "pss_bytes")}
    result = {"at": datetime.now(timezone.utc).isoformat(), "platform": os.name,
              "process_count": len(public), "totals": total, "processes": public}
    if os.name != "nt":
        result["cgroup"] = cgroup_memory()
    if docker_project:
        result["docker"] = docker_memory(docker_project)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--pid", type=int, action="append", default=[])
    parser.add_argument("--duration", type=float, default=0)
    parser.add_argument("--interval", type=float, default=15)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--docker-project")
    args = parser.parse_args()
    if args.duration < 0 or args.interval <= 0:
        parser.error("duration must be nonnegative and interval positive")
    end = time.monotonic() + args.duration
    while True:
        row = snapshot(args.root, args.pid, args.docker_project)
        line = json.dumps(row, ensure_ascii=False)
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            with args.output.open("a", encoding="utf-8") as out:
                out.write(line + "\n")
        else:
            print(line, flush=True)
        if time.monotonic() >= end:
            break
        time.sleep(min(args.interval, max(0, end - time.monotonic())))


if __name__ == "__main__":
    main()
