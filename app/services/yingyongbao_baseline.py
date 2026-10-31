"""Validated manual version baselines; no HTTP and no update notifications."""
from __future__ import annotations
import hashlib
import re
from pathlib import Path
from sqlalchemy import select, update
from app.models import StoreListing
from app.timeutil import utcnow
from app.collectors.yingyongbao_manifest import HEADERS, normalize_rows


def load_baselines(path: Path):
    from openpyxl import load_workbook
    book = load_workbook(path, read_only=True, data_only=False)
    try:
        sheet = book[book.sheetnames[0]]
        rows = list(sheet.iter_rows(values_only=True))
    finally:
        book.close()
    if tuple(rows[0][:6]) != HEADERS or rows[0][6] != "应用宝详细页面版本号":
        raise ValueError("Unexpected baseline columns")
    apps = normalize_rows([tuple(r[:6]) for r in rows])
    versions = {}
    for number, row in enumerate(rows[1:], 2):
        if not any(v is not None for v in row):
            continue
        value = row[6]
        if value is None or (isinstance(value, str) and not value.strip()):
            continue
        if (not isinstance(value, str) or value.startswith("=") or len(value.strip()) > 200
                or any(ord(ch) < 32 for ch in value) or not re.search(r"[0-9]", value)):
            raise ValueError(f"Row {number}: version must be plain text with a digit, max 200 characters")
        sid = str(row[3]).strip()
        value = value.strip()
        if sid in versions and versions[sid] != value:
            raise ValueError(f"Row {number}: conflicting versions for package")
        versions[sid] = value
    return apps, versions, hashlib.sha256(path.read_bytes()).hexdigest()


async def import_baselines(session, apps, versions, digest):
    listings = (await session.scalars(select(StoreListing).where(StoreListing.source == "yingyongbao"))).all()
    by_id = {r.store_item_id: r for r in listings}
    expected = {a["store_item_id"]: a["huajun_mappings"] for a in apps}
    if set(expected) != set(by_id) or any(by_id[k].huajun_mappings != v for k, v in expected.items()):
        raise ValueError("Workbook universe/mappings differ from database; import aborted")
    count = 0
    protected = 0
    imported_at = utcnow().isoformat()
    for sid, version in versions.items():
        listing = by_id[sid]
        meta = {**(listing.raw_metadata or {}), "manual_version_baseline": {
            "version": version, "source": "user_spreadsheet", "source_sha256": digest,
            "imported_at": imported_at, "observed_at": None,
        }}
        # Conditional UPDATE rechecks after a concurrent crawler commits.
        # Do not fabricate detail verification or overwrite any stored version.
        result = await session.execute(update(StoreListing).where(
            StoreListing.id == listing.id, StoreListing.version_claimed.is_(None),
            StoreListing.detail_verified_at.is_(None), StoreListing.pending_version_bump.is_(None),
        ).values(version_claimed=version, raw_metadata=meta), execution_options={"synchronize_session": False})
        if result.rowcount:
            count += 1
        else:
            protected += 1
    await session.commit()
    return {"inserted_baselines": count, "protected_existing": protected, "blank_applications": len(apps) - len(versions), "application_count": len(apps), "provided_versions": len(versions)}
