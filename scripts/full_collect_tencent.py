"""Full Tencent sitemap backfill: parse sitemap.xml, fetch every detail page,
parse name/version/publisher/date, upsert into StoreListing directly.

Bypasses collector_runner to avoid lease/scheduler contention. Processes items
in batches with a selectively-flushed session.
"""
from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timezone
from urllib.parse import urlparse

import httpx
from bs4 import BeautifulSoup
from sqlalchemy import func, select

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("tencent_sitemap_full")

from app.config import get_settings
from app.db import SessionLocal, init_db
from app.models import StoreListing
from app.services.normalization import clean_text, normalize_name, stable_fingerprint

SITEMAP_URL = "https://pc.qq.com/sitemap.xml"
DETAIL_RE = re.compile(r"/detail/(\d+)/detail_(\d+)\.html", re.I)
LOC_RE = re.compile(r"<loc>\s*(.*?)\s*</loc>", re.I)
CONCURRENCY = 12
BATCH_SIZE = 100


def parse_detail(html: str, url: str) -> dict:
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
        c = clean_text(str(val)) if val else None
        if c:
            name = re.sub(r"(?:下载|\s*[-_–—]?\s*腾讯软件中心).*$", "", c).strip(" \t-_–—")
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
        if desc_node.name == "meta":
            desc = clean_text(desc_node.get("content"))
        else:
            desc = clean_text(desc_node.get_text(" ", strip=True))

    dl_ref = None
    for a in soup.find_all("a", href=True):
        href = str(a["href"])
        label = clean_text(a.get_text(" ", strip=True)) or ""
        if ("下载" in label or re.search(r"\.(?:exe|msi|zip)(?:$|\?)", href, re.I)):
            dl_ref = href
            break

    return {
        "name": name or "",
        "version": version,
        "publisher": publisher,
        "os": os_cl,
        "date": store_date,
        "desc": desc,
        "dl": dl_ref,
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


async def main() -> None:
    settings = get_settings()
    await init_db()

    async with SessionLocal() as s:
        before = await s.scalar(
            select(func.count()).select_from(StoreListing).where(StoreListing.source == "tencent")
        )
    logger.info("tencent before: %d", before)

    # Fetch sitemap
    async with httpx.AsyncClient(
        timeout=20, follow_redirects=True, headers={"User-Agent": settings.user_agent}
    ) as client:
        resp = await client.get(SITEMAP_URL)
        resp.raise_for_status()
        locs = LOC_RE.findall(resp.text)
    detail_urls: dict[str, str] = {}
    for loc in locs:
        m = DETAIL_RE.search(urlparse(loc).path)
        if not m:
            continue
        sid = m.group(2)
        url = loc.replace("http://", "https://", 1) if loc.startswith("http://") else loc
        detail_urls[sid] = url
    logger.info("sitemap detail urls: %d", len(detail_urls))

    # Check existing
    async with SessionLocal() as s:
        existing: set[str] = set()
        rows = await s.execute(
            select(StoreListing.store_item_id).where(StoreListing.source == "tencent")
        )
        for row in rows:
            existing.add(row[0])
    todo = {sid: url for sid, url in detail_urls.items() if sid not in existing}
    logger.info("new to fetch: %d (existing: %d)", len(todo), len(existing))

    if not todo:
        logger.info("nothing to do")
        return

    # Fetch conventimento
    sem = asyncio.Semaphore(CONCURRENCY)
    results: list[tuple[str, str, dict]] = []
    errors = 0
    fetched = 0

    async def fetch_detail(client: httpx.AsyncClient, sid: str, url: str) -> None:
        nonlocal errors, fetched
        async with sem:
            try:
                r = await client.get(url, timeout=20)
                if r.status_code != 200:
                    errors += 1
                    return
                parsed = parse_detail(r.text, url)
                if not parsed["name"]:
                    errors += 1
                    return
                results.append((sid, url, parsed))
            except Exception:
                errors += 1
            finally:
                fetched += 1
                if fetched % 200 == 0:
                    logger.info("  progress: %d/%d fetched, errors=%d", fetched, len(todo), errors)

    async with httpx.AsyncClient(
        timeout=25,
        follow_redirects=True,
        headers={"User-Agent": settings.user_agent, "Accept-Language": "zh-CN,zh;q=0.9"},
        limits=httpx.Limits(max_connections=CONCURRENCY, max_keepalive_connections=CONCURRENCY),
    ) as client:
        tasks = [fetch_detail(client, sid, url) for sid, url in todo.items()]
        await asyncio.gather(*tasks)

    logger.info("fetch done: %d parsed, %d errors", len(results), errors)

    # Upsert
    now = datetime.now(timezone.utc)
    new_count = 0
    upd_count = 0
    for i in range(0, len(results), BATCH_SIZE):
        batch = results[i : i + BATCH_SIZE]
        async with SessionLocal() as s:
            for sid, url, parsed in batch:
                existing_row = await s.scalar(
                    select(StoreListing).where(
                        StoreListing.source == "tencent", StoreListing.store_item_id == sid
                    )
                )
                fp = stable_fingerprint({
                    "source": "tencent",
                    "store_item_id": sid,
                    "name": parsed["name"],
                })
                if existing_row:
                    existing_row.last_seen_at = now
                    existing_row.is_active = True
                    if existing_row.name != parsed["name"]:
                        existing_row.name = parsed["name"]
                        existing_row.normalized_name = normalize_name(parsed["name"])
                    if parsed["version"]:
                        existing_row.version_claimed = parsed["version"]
                    if parsed["publisher"]:
                        existing_row.publisher_claimed = parsed["publisher"]
                    if parsed["desc"]:
                        existing_row.description = parsed["desc"]
                    if parsed["date"]:
                        existing_row.store_date = parsed["date"]
                    existing_row.content_fingerprint = fp
                    existing_row.detail_url = url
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
                        detail_url=url,
                        download_reference=parsed["dl"],
                        os_claimed=parsed["os"],
                        content_fingerprint=fp,
                        is_active=True,
                        first_seen_at=now,
                        last_seen_at=now,
                        raw_metadata={"batch": "sitemap_full"},
                    ))
                    new_count += 1
            await s.commit()
        if (i // BATCH_SIZE + 1) % 10 == 0:
            logger.info("  upsert %d/%d (new=%d upd=%d)", i + len(batch), len(results), new_count, upd_count)

    async with SessionLocal() as s:
        tx = await s.scalar(
            select(func.count()).select_from(StoreListing).where(StoreListing.source == "tencent")
        )
        total = await s.scalar(select(func.count()).select_from(StoreListing))
    logger.info("tencent catalog: %d (+%d new, %d updated) total: %d", tx, new_count, upd_count, total)


if __name__ == "__main__":
    asyncio.run(main())