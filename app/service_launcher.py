"""Windows service entry point; the writer owns rotation and keeps UTF-8 logs."""
from __future__ import annotations

import argparse
import io
import logging
import os
from logging.handlers import RotatingFileHandler
from pathlib import Path
import runpy
import sys
import traceback

from app.services.process_lock import ProcessLock


class RotatingStream(io.TextIOBase):
    def __init__(self, path: Path, max_bytes: int, backups: int = 3):
        self.handler = RotatingFileHandler(
            path, maxBytes=max_bytes, backupCount=backups, encoding="utf-8",
        )
        self.handler.terminator = ""
        self.handler.setFormatter(logging.Formatter("%(message)s"))

    @property
    def encoding(self):
        return "utf-8"

    def writable(self):
        return True

    def write(self, value):
        if value:
            self.handler.handle(logging.LogRecord("service", logging.INFO, "", 0, value, (), None))
        return len(value)

    def flush(self):
        self.handler.flush()

    def close(self):
        if not self.closed:
            self.handler.close()
        super().close()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--module", required=True)
    parser.add_argument("--log-name", required=True)
    parser.add_argument("args", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if Path(args.log_name).name != args.log_name or "/" in args.log_name or "\\" in args.log_name:
        parser.error("log name must be a filename")
    os.environ["RADAR_SERVICE_NAME"] = args.log_name
    root = Path(__file__).resolve().parents[1]
    lock = ProcessLock(root / "data" / (args.log_name + ".service.lock"))
    if not lock.acquire():
        return 0
    old_out, old_err = sys.stdout, sys.stderr
    streams = []
    try:
        from app.config import get_settings
        log_dir = root / "logs"
        log_dir.mkdir(exist_ok=True)
        for suffix in ("out", "err"):
            streams.append(RotatingStream(log_dir / f"{args.log_name}.{suffix}.log", max(1024, get_settings().log_rotate_max_bytes)))
        sys.stdout, sys.stderr = streams
        sys.argv = [args.module] + (args.args[1:] if args.args[:1] == ["--"] else args.args)
        try:
            runpy.run_module(args.module, run_name="__main__", alter_sys=True)
        except SystemExit as exc:
            return exc.code if isinstance(exc.code, int) else (1 if exc.code else 0)
        except BaseException:
            traceback.print_exc()
            return 1
        return 0
    finally:
        sys.stdout, sys.stderr = old_out, old_err
        for stream in streams:
            stream.close()
        lock.release()


if __name__ == "__main__":
    raise SystemExit(main())
