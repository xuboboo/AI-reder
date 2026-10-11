"""Read-only, standard-library deployment preflight; never prints credentials.

Usage: python scripts/validate_deployment.py [--scope compose|nats]
Input comes ONLY from the process environment. This script never opens .env,
connects to services, writes files, or imports app settings. Compose invokes it
before PostgreSQL/NATS; start-nats.ps1 loads local credentials before invoking it.
Generate independent URL-safe passwords with secrets.token_urlsafe(32).
"""
from __future__ import annotations

import argparse
import os
import re
import sys
from collections.abc import Mapping

MIN_PASSWORD_LENGTH = 16
_URL_SAFE = re.compile(r"^[A-Za-z0-9_.~-]+$")
_PLACEHOLDER_PREFIXES = (
    "changeme", "changethis", "replaceme", "replacethis", "replacewith",
    "yourpassword", "yoursecret", "yourstrongpassword", "placeholder",
    "example", "setme", "todo",
)
_WEAK_VALUES = {"password", "secret", "radar", "admin", "default", "test"}


def is_placeholder(value: str) -> bool:
    compact = re.sub(r"[^a-z0-9]", "", value.casefold())
    return compact in _WEAK_VALUES or compact.startswith(_PLACEHOLDER_PREFIXES)


def _password_errors(key: str, value: str, *, url_safe: bool) -> list[str]:
    # Errors identify configuration keys and requirements, NEVER their values.
    if not value or not value.strip():
        return [f"{key}: required non-empty password"]
    if is_placeholder(value):
        return [f"{key}: placeholder/default password is forbidden"]
    errors = []
    if len(value) < MIN_PASSWORD_LENGTH:
        errors.append(f"{key}: must contain at least {MIN_PASSWORD_LENGTH} characters")
    if value != value.strip() or any(character.isspace() for character in value):
        errors.append(f"{key}: whitespace is forbidden")
    if len(set(value)) < 4:
        errors.append(f"{key}: repeated-character password is forbidden")
    # Compose embeds raw credentials in URLs, so reserved characters would
    # change the URL parser's interpretation. Reject rather than silently alter.
    if url_safe and not _URL_SAFE.fullmatch(value):
        errors.append(f"{key}: use URL-safe letters, digits or -._~")
    return errors


def validate_environment(environ: Mapping[str, str], *, scope: str = "compose") -> list[str]:
    if scope not in {"compose", "nats"}:
        raise ValueError("Unknown deployment validation scope")
    errors: list[str] = []
    system_password = environ.get("NATS_PASSWORD", "")
    worker_password = environ.get("NATS_WORKER_PASSWORD", "")
    for key, value in (("NATS_PASSWORD", system_password), ("NATS_WORKER_PASSWORD", worker_password)):
        errors.extend(_password_errors(key, value, url_safe=scope == "compose"))
    if system_password and worker_password and system_password == worker_password:
        errors.append("NATS_PASSWORD/NATS_WORKER_PASSWORD: must be different")
    if environ.get("NATS_USER", "radar_system") != "radar_system":
        errors.append("NATS_USER: must be radar_system to match deploy/nats.conf")
    if scope == "compose":
        user = environ.get("POSTGRES_USER", "")
        if not user or not _URL_SAFE.fullmatch(user):
            errors.append("POSTGRES_USER: required URL-safe database username")
        errors.extend(_password_errors("POSTGRES_PASSWORD", environ.get("POSTGRES_PASSWORD", ""), url_safe=True))
        database = environ.get("POSTGRES_DB", "radar")
        if not database or not _URL_SAFE.fullmatch(database):
            errors.append("POSTGRES_DB: required URL-safe database name")
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scope", choices=("compose", "nats"), default="compose")
    args = parser.parse_args(argv)
    errors = validate_environment(os.environ, scope=args.scope)
    if errors:
        print("Deployment preflight failed:", file=sys.stderr)
        for error in errors:
            print(f"- {error}", file=sys.stderr)
        return 1
    print(f"Deployment preflight passed ({args.scope}); no credentials displayed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
