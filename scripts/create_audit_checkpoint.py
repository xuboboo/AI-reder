"""Create an ignored, secret-scanned source checkpoint without a Git commit.

Only source/config/example/docs paths are included. Operational .env, data,
archives, logs, tools and editor state are excluded. Verifies zip digests and
that the tracked patch can be reversed with `git apply --reverse --check`.
The script never changes the Git index, branch or live services.
"""
from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
import subprocess
from uuid import uuid4
import zipfile

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]
DIRECTORIES = {"app", "alembic", "tests", "scripts", "docs", "deploy", "examples"}
ROOT_FILES = {".dockerignore", ".env.example", ".gitignore", "Dockerfile", "docker-compose.yml",
              "pyproject.toml", "requirements.txt", "requirements-dev.txt", "requirements.lock.txt",
              "README.md", "README.zh-CN.md", "VALIDATION.md", "BUILD_INFO.txt", "alembic.ini"}


def allowed(name: str) -> bool:
    path = Path(name)
    parts = path.parts
    return bool(parts) and (name in ROOT_FILES or parts[0] in DIRECTORIES) and not (
        any(part in {"__pycache__", ".pytest_cache", ".env", ".git", "node_modules"} for part in parts)
        or path.suffix.lower() in {".db", ".sqlite", ".sqlite3", ".pyc", ".pyo", ".exe"}
        or (path.name.startswith(".env") and name != ".env.example")
    )


def git(*args: str, data: bytes | None = None) -> bytes:
    result = subprocess.run(["git", *args], cwd=ROOT, input=data, capture_output=True, check=False)
    if result.returncode:
        raise RuntimeError(f"Git {args[0]} failed; diagnostic withheld")
    return result.stdout


def secret_values() -> list[bytes]:
    values = dotenv_values(ROOT / ".env", encoding="utf-8-sig", interpolate=False)
    return [value.encode() for key, value in values.items() if value and len(value) >= 12
            and any(word in key.upper() for word in ("PASSWORD", "SECRET", "TOKEN", "ENCRYPTION", "API_KEY", "DATABASE_URL", "NATS_URL", "NATS_WORKER_URL"))]


def main() -> int:
    secrets = secret_values()
    paths = sorted({name for name in git("ls-files", "-co", "--exclude-standard", "-z").decode().split("\0") if allowed(name)})
    baseline = git("rev-parse", "HEAD").decode().strip()
    tracked = [name for name in git("ls-tree", "-r", "--name-only", "HEAD").decode().splitlines() if allowed(name)]
    baseline_zip = git("archive", "--format=zip", "HEAD", "--", *tracked)
    patch = git("diff", "--binary", "--", *paths)
    blobs = {name: (ROOT / name).read_bytes() for name in paths if (ROOT / name).is_file()}
    blobs["tracked-changes.patch"] = patch
    with zipfile.ZipFile(io.BytesIO(baseline_zip)) as archive:
        baseline_blobs = {name: archive.read(name) for name in archive.namelist() if not name.endswith("/")}
    for name, content in {**{f"baseline/{key}": value for key, value in baseline_blobs.items()}, **blobs}.items():
        if any(value in content for value in secrets):
            raise RuntimeError(f"Checkpoint refused: actual local credential detected in {name}; value withheld")
    git("apply", "--reverse", "--check", data=patch)
    destination = ROOT / "archives" / "checkpoints" / f"audit_20261011_{uuid4().hex[:10]}"
    destination.mkdir(parents=True)
    (destination / "baseline-source.zip").write_bytes(baseline_zip)
    snapshot = destination / "working-source.zip"
    with zipfile.ZipFile(snapshot, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in blobs.items():
            archive.writestr(name, content)
    with zipfile.ZipFile(snapshot) as archive:
        if archive.testzip() is not None or any(archive.read(name) != content for name, content in blobs.items()):
            raise RuntimeError("Checkpoint zip verification failed")
    manifest = {"baseline_commit": baseline, "source_file_count": len(blobs) - 1,
                "actual_credential_matches": 0, "patch_reverse_check": "passed", "zip_integrity": "passed",
                "business_data_included": False, "git_index_modified": False,
                "files": {name: hashlib.sha256(content).hexdigest() for name, content in blobs.items()},
                "baseline_zip_sha256": hashlib.sha256(baseline_zip).hexdigest(),
                "working_zip_sha256": hashlib.sha256(snapshot.read_bytes()).hexdigest()}
    (destination / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"checkpoint": destination.relative_to(ROOT).as_posix(),
                      **{key: value for key, value in manifest.items() if key != "files"}}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
