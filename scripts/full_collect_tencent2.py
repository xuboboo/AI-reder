"""Full Tencent pc.qq.com collection using the REAL pagination URL (c0-2.html).

Discovers every category page (c0..c18, c99) until empty, dedupes by store id,
then enriches detail pages for ids not yet in the catalog.
"""
from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timezone

import httpx
from sqlalchemy import func, select

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("tencent_full2")

from app.config import get_settings
from app.db import SessionLocal, init_db
from app.models import StoreListing
from app.services.normalization import clean_text, normalize_name, stable_fingerprint

CATS = [f"c{i}" for i in range(19)] + ["c99"]
DETAIL_RE = re.compile(r"/detail/(\d+)/detail_(\d+)\.html", re.I)
LIST_CONCURRENCY = 3
DETAIL_CONCURRENCY = 12
EMPTY_STOP = 5  # stop after N consecutive empty pages


def parse_detail(html: str) -> dict:
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "lxml")
    full = clean_text(soup.get_text("\n", strip=True)) or ""
    name = None
    for sel, attr in [
        ('meta[property="og:title"]', "content"),
        ('meta[name="description"]', "content"),
        ("h1", None),
        ("title", None),
    ]:
        node = soup.select_one(sel)
        if not node:
            continue
        val = node.get(attr) if attr else node.get_text(" ", strip=True)
        cand = clean_text(str(val)) if val else None
        if cand:
            name = re.sub(r"(?:下载|\s*[-_–—]?\s*腾讯软件中心).*$", "", cand).strip(" \t-_–—")
            if name:
                break

    version = _labeled(full, [r"版本(?:号)?", r"软件版本"], r"[vV]?\d[\w.+_-]{0,80}")
    publisher = _labeled(full, [r"开发商", r"软件厂商", r"发布者", r"作者"], r"[^\n|]{2,120}")
    os_cl = _labeled(full, [r"操作系统", r"支持系统", r"运行环境"], r"[^\n|]{2,160}")
    date_str = _labeled(full, [r"更新时间", r"更新日期", r"发布日期"], r"20\d{2}[-/.年]\d{1,2}[月/]\d{1,2}")

    from dateutil import parser as dt_parser

    store_date = None
    if date_str:
        try:
            d = dt_parser.parse(date_str.replace("年", "-").replace("月", "-").replace("日", ""), fuzzy=True)
            if d.tzinfo is None:
                d = d.replace(tzinfo=timezone.utc)
            store_date = d
        except (ValueError, OverflowError):
            pass

    desc = None
    desc_node = soup.select_one('meta[name="description"]') or soup.select_one('[class*="intro"]')
    if desc_node:
        desc = clean_text(desc_node.get("content") if desc_node.name == "meta" else desc_node.get_text(" ", strip=True))

    return {
        "name": name or "",
        "version": version,
        "publisher": publisher,
        "os": os_cl,
        "date": store_date,
        "desc": desc,
    }


def _labeled(text: str, labels: list[str], pattern: str) -> str | None:
    for label in labels:
        for p in [rf"(?:{label})\s*[:：]?\s*(?P<v>{pattern})", rf"(?P<v>{pattern})\s*(?:{label})"]:
            m = re.search(p, text, re.I)
            if m:
                v = clean_text(m.group("v"))
                if v:
                    if any("版本" in lb for lb in labels) and re.fullmatch(r"20\d{2}[-/.]\d{1,2}[-/.]\d{1,2}", v):
                        continue
                    return v
    return None


async def discover(client: httpx.AsyncClient, settings) -> dict[str, dict]:
    """Walk every category page until EMPTY_STOP empties; return id -> meta."""
    found: dict[str, dict] = {}
    sem = asyncio.Semaphore(LIST_CONCURRENCY)
    lock = asyncio.Lock()
    list_pages = 0

    async def walk(cat: str) -> None:
        nonlocal list_pages
        empties = 0
        page = 1
        while empties < EMPTY_STOP:
            url = f"https://pc.qq.com/category/{cat}.html" if page == 1 else f"https://pc.qq.com/category/{cat}-{page}.html"
            text = None
            for attempt in range(4):
                try:
                    async with sem:
                        r = await client.get(url, timeout=20)
                    if r.status_code == 200:
                        text = r.text
                        break
                except Exception:
                    pass
                await asyncio.sleep(0.8 + attempt)
            if text is None:
                empties += 1
                page += 1
                continue
            ids = []
            for m in DETAIL_RE.finditer(text):
                sid, name = m.group(2), None
                # name lives in the anchor text; grab from the html snippet around it
                start = max(0, m.start() - 400)
                snippet = text[start : m.end() + 80]
                am = re.search(r"title=\"([^\"]{1,150})\"", snippet)
                name = clean_text(am.group(1)) if am else None
                if not name:
                    name = re.sub(r"<[^>]+>", " ", text[m.end() : m.end() + 300]).strip()[:150]
                    name = clean_text(name)
                ids.append((sid, name))
            if not ids:
                empties += 1
            else:
                empties = 0
                list_pages += 1
                async with lock:
                    for sid, name in ids:
                        if sid not in found:
                            found[sid] = {
                                "store_item_id": sid,
                                "name": (name or "").strip()[:150],
                                "detail_url": f"https://pc.qq.com/detail/{cat}/detail_{sid}.html",
                            }
            page += 1
            if page % 50 == 0:
                logger.info("  cat=%s page=%d found=%d", cat, page, len(found))
            await asyncio.sleep(0.35)  # polite pacing to avoid rate limiting
        logger.info("cat=%s done at page=%d", cat, page - 1)

    await asyncio.gather(*(walk(cat) for cat in CATS))
    logger.info("discovery done: %d unique ids over %d list pages", len(found), list_pages)
    return found


async def main() -> None:
    settings = get_settings()
    await init_db()

    async with SessionLocal() as s:
        before = await s.scalar(select(func.count()).select_from(StoreListing).where(StoreListing.source == "tencent"))
    logger.info("tencent before: %d", before)

    headers = {"User-Agent": settings.user_agent, "Accept-Language": "zh-CN,zh;q=0.9"}
    async with httpx.AsyncClient(
        timeout=25, follow_redirects=True, headers=headers,
        limits=httpx.Limits(max_connections=LIST_CONCURRENCY, max_keepalive_connections=LIST_CONCURRENCY),
    ) as client:
        discovered = await discover(client, settings)

    # ids already in catalog
    async with SessionLocal() as s:
        existing: set[str] = set()
        for row in (await s.execute(select(StoreListing.store_item_id).where(StoreListing.source == "tencent"))):
            existing.add(row[0])

    todo = {sid: meta for sid, meta in discovered.items() if sid not in existing}
    logger.info("to enrich: %d (existing %d)", len(todo), len(existing))

    # enrich details for new ids
    results: list[tuple[str, dict, dict]] = []
    sem = asyncio.Semaphore(DETAIL_CONCURRENCY)
    done_count = 0
    err = 0

    async def enrich(client: httpx.AsyncClient, sid: str, meta: dict) -> None:
        nonlocal done_count, err
        async with sem:
            try:
                r = await client.get(meta["detail_url"], timeout=20)
                if r.status_code != 200:
                    err += 1
                    return
                parsed = parse_detail(r.text)
                if not parsed["name"]:
                    err += 1
                    return
                results.append((sid, meta, parsed))
            except Exception:
                err += 1
            done_count += 1
            if done_count % 500 == 0:
                logger.info("  enrich %d/%d err=%d", done_count, len(todo), err)

    async with httpx.AsyncClient(
        timeout=25, follow_redirects=True, headers=headers,
        limits=httpx.Limits(max_connections=DETAIL_CONCURRENCY, max_keepalive_connections=DETAIL_CONCURRENCY),
    ) as client:
        tasks = [enrich(client, sid, meta) for sid, meta in todo.items()]
        await asyncio.gather(*tasks)
    logger.info("enrich done: %d ok, %d err", len(results), err)

    # upsert: new + refresh existing names/last_seen
    now = datetime.now(timezone.utc)
    new_count = 0
    upd_count = 0
    batch = 100
    for i in range(0, len(results), batch):
        chunk = results[i : i + batch]
        async with SessionLocal() as s:
            for sid, meta, parsed in chunk:
                row = await s.scalar(
                    select(StoreListing).where(StoreListing.source == "tencent", StoreListing.store_item_id == sid)
                )
                fp = stable_fingerprint({"source": "tencent", "store_item_id": sid, "name": parsed["name"]})
                if row:
                    row.last_seen_at = now
                    row.is_active = True
                    if parsed["name"] and row.name != parsed["name"]:
                        row.name = parsed["name"]
                        row.normalized_name = normalize_name(parsed["name"])
                    row.version_claimed = parsed["version"] or row.version_claimed
                    row.publisher_claimed = parsed["publisher"] or row.publisher_claimed
                    if parsed["desc"]:
                        row.description = parsed["desc"]
                    if parsed["date"]:
                        row.store_date = parsed["date"]
                    row.detail_url = meta["detail_url"]
                    row.content_fingerprint = fp
                    upd_count += 1
                else:
                    s.add(StoreListing(
                        source="tencent",
                        store_item_id=sid,
                        name=parsed["name"],
                        normalized_name=normalize_name(parsed["name"]),
                        version_claimed=parsed["version"],
                        publisher_claimed=parsed["publisher"],
                        description=parsed["desc"],
                        store_date=parsed["date"],
                        os_claimed=parsed["os"],
                        detail_url=meta["detail_url"],
                        content_fingerprint=fp,
                        is_active=True,
                        first_seen_at=now,
                        last_seen_at=now,
                        raw_metadata={"batch": "full_cat_walk"},
                    ))
                    new_count += 1
            await s.commit()
        if (i // batch + 1) % 10 == 0:
            logger.info("  upsert %d/%d new=%d upd=%d", i + len(chunk), len(results), new_count, upd_count)

    # refresh last_seen for ALL discovered ids (even without detail fetch)
    async with SessionLocal() as s:
        ids = list(discovered.keys())
        for j in range(0, len(ids), 1000):
            chunk = ids[j : j + 1000]
            await s.execute(
                StoreListing.__table__.update()
                .where(StoreListing.source == "tencent", StoreListing.store_item_id.in_(chunk))
                .values(last_seen_at=now, is_active=True)
            )
        await s.commit()

    async with SessionLocal() as s:
        tx = await s.scalar(select(func.count()).select_from(StoreListing).where(StoreListing.source == "tencent"))
        total = await s.scalar(select(func.count()).select_from(StoreListing))
    logger.info("RESULT tencent=%d (+%d new, %d upd) catalog_total=%d", tx, new_count, upd_count, total)


if __name__ == "__main__":
    asyncio.run(main())