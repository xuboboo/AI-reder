"""Offline curated universe: retain all Huajun mappings, never fetch a URL here."""
from __future__ import annotations

import re
from collections.abc import Iterable
from urllib.parse import urlsplit

HEADERS = ("华军id", "华军软件名称", "华军页面类型", "应用标识", "应用宝_url", "应用宝软件名称")
PACKAGE = re.compile(r"[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)+")


def normalize_rows(rows: Iterable[tuple]) -> list[dict]:
    iterator = iter(rows)
    if tuple(next(iterator, ())) != HEADERS:
        raise ValueError("Unexpected spreadsheet columns")
    apps: dict[str, dict] = {}
    ids: dict[str, tuple] = {}
    for number, row in enumerate(iterator, 2):
        if not any(value is not None and str(value).strip() for value in row):
            continue
        if len(row) != 6:
            raise ValueError(f"Row {number}: expected six columns")
        raw_id, name, page_type, package, url, store_name = row
        huajun_id = str(raw_id).strip()
        if not huajun_id.isdigit() or int(huajun_id) <= 0:
            raise ValueError(f"Row {number}: invalid Huajun ID")
        package = str(package or "").strip()
        if not PACKAGE.fullmatch(package):
            raise ValueError(f"Row {number}: invalid package")
        parsed = urlsplit(str(url or "").strip())
        if (parsed.scheme != "https" or parsed.netloc != "sj.qq.com"
                or parsed.path != f"/appdetail/{package}" or parsed.query or parsed.fragment):
            raise ValueError(f"Row {number}: unexpected application URL")
        if page_type not in ("安卓", "移动电脑版") or not str(name or "").strip():
            raise ValueError(f"Row {number}: invalid mapping")
        identity = (package, str(name).strip(), page_type)
        if huajun_id in ids and ids[huajun_id] != identity:
            raise ValueError(f"Row {number}: conflicting Huajun ID")
        if huajun_id in ids:
            continue
        ids[huajun_id] = identity
        app = apps.setdefault(package, {
            "store_item_id": package, "name": str(store_name or name).strip(),
            "detail_url": f"https://sj.qq.com/appdetail/{package}",
            "monitor_mode": "version_only", "huajun_mappings": [],
        })
        app["huajun_mappings"].append({
            "huajun_id": huajun_id, "huajun_name": str(name).strip(), "page_type": page_type,
        })
    return list(apps.values())
