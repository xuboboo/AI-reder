"""Deterministic offline before/after benchmark; each repeat uses a fresh process."""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time


def memory():
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes as w
        class Counters(ctypes.Structure):
            _fields_ = [("cb", w.DWORD), ("faults", w.DWORD)] + [(key, ctypes.c_size_t) for key in
                ("peak_rss", "rss", "peak_paged", "paged", "peak_nonpaged", "nonpaged", "commit", "peak_commit", "private")]
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.GetCurrentProcess.restype = w.HANDLE
        probe = ctypes.WinDLL("psapi", use_last_error=True).GetProcessMemoryInfo
        probe.argtypes = (w.HANDLE, ctypes.POINTER(Counters), w.DWORD)
        probe.restype = w.BOOL
        row = Counters()
        row.cb = ctypes.sizeof(row)
        if not probe(kernel.GetCurrentProcess(), ctypes.byref(row), row.cb):
            raise ctypes.WinError(ctypes.get_last_error())
        return {"rss_bytes": row.rss, "private_bytes": row.private, "peak_rss_bytes": row.peak_rss, "peak_commit_bytes": row.peak_commit}
    import resource
    result = {"peak_rss_bytes": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024}
    for line in Path("/proc/self/smaps_rollup").read_text().splitlines():
        if line.startswith(("Rss:", "Pss:", "Private_Clean:", "Private_Dirty:")):
            key, value, _ = line.split()
            result[key.rstrip(":").lower() + "_bytes"] = int(value) * 1024
    root = Path("/sys/fs/cgroup")
    for name in ("memory.current", "memory.peak"):
        try:
            result[name] = int((root / name).read_text())
        except (OSError, ValueError):
            pass
    try:
        result["memory.events"] = dict((key, int(value)) for key, value in (line.split() for line in (root / "memory.events").read_text().splitlines()))
    except OSError:
        pass
    return result


async def enrichment(size, body_bytes, concurrency):
    from app.collectors.base import CollectedItem
    semaphore = asyncio.Semaphore(concurrency)
    async def enrich(item):
        async with semaphore:
            await asyncio.sleep(0.0001)
            item.evidence_body = b"x" * body_bytes
            return item
    # Model the existing collector contract: catalog candidates survive to end
    # of pass, consumed evidence is released by the optimized ingestion path.
    items = [CollectedItem("tencent", str(i), f"Product {i}") for i in range(size)]
    try:
        from app.services.bounded_tasks import bounded_map
        stream = bounded_map(enrich, items, limit=max(32, concurrency * 2))
    except ImportError:
        tasks = [asyncio.create_task(enrich(item)) for item in items]
        async def original():
            for task in asyncio.as_completed(tasks):
                yield await task
        stream = original()
    total = 0
    optimized = "app.services.bounded_tasks" in sys.modules
    async for item in stream:
        total += len(item.evidence_body)
        if optimized:
            item.evidence_body = None
    return str(total)


def workload(args):
    sys.path.insert(0, str(args.code_root.resolve()))
    if args.scenario == "match":
        from app.services.watchlist import ListingHit, match_names
    started = time.perf_counter()
    if args.scenario == "import":
        import importlib
        importlib.import_module(args.module)
        semantic = args.module
    elif args.scenario == "match":
        hits = [ListingHit(("tencent", "qihoo360", "lenovo")[i % 3], str(i), str(i), f"Business application {i:08d} desktop", True, True) for i in range(args.size)]
        names = [f"Business application {i * 797 % args.size:08d} desktop" for i in range(80)]
        names += ["Business application 00000123 desktopz", "Unmatched enterprise application"]
        matched, unmatched = match_names(names, hits, aliases={})
        semantic = json.dumps(([ (row.name, row.fuzzy_used, [hit.listing_id for hit in row.hits]) for row in matched], unmatched), sort_keys=True)
    else:
        semantic = asyncio.run(enrichment(args.size, args.body_bytes, args.concurrency))
    return {"scenario": args.scenario, "size": args.size, "seconds": time.perf_counter() - started,
            "digest": hashlib.sha256(semantic.encode()).hexdigest(), "memory": memory()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--code-root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--scenario", choices=("match", "enrichment", "import"), default="match")
    parser.add_argument("--module", default="app.workers.maintenance")
    parser.add_argument("--size", type=int, default=78000)
    parser.add_argument("--body-bytes", type=int, default=8192)
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--worker", action="store_true")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.worker:
        print(json.dumps(workload(args)))
        return
    result = []
    for _ in range(args.repeats):
        command = [sys.executable, str(Path(__file__).resolve()), "--worker", "--code-root", str(args.code_root.resolve()),
                   "--scenario", args.scenario, "--module", args.module, "--size", str(args.size), "--body-bytes", str(args.body_bytes), "--concurrency", str(args.concurrency)]
        result.append(json.loads(subprocess.check_output(command, cwd=args.code_root, text=True)))
    output = {"code_root": str(args.code_root), "runs": result}
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(output, indent=2), encoding="utf-8")
    print(json.dumps(output))


if __name__ == "__main__":
    main()
