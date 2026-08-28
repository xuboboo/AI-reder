"""Full catalog expansion: 360 Chinese chars + tencent bulk + msstore."""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("full_expand")

from app.config import get_settings
from app.db import SessionLocal, init_db
from app.models import StoreListing
from app.services.normalization import clean_text, normalize_name, stable_fingerprint
from sqlalchemy import select

# All Chinese characters that commonly start software names (by pinyin group + common first chars)
CHINESE_CHARS = list(
    "一七三上下不与个中临为主么九二五井人今他众企他伏体佳信做停公其六其冰几出刀分创别到制办力加动包化十华博原去发变只可合同名向启和器四回国在型基场大天太失头好如字存安定实审家对小层就山工布带常平并广应度建开归录形往很得从微心志快思总情成就我战所手打技把折投报指按提操改放教数文新方无日时明是星昨更书最会未末本机权限次正步段母每比毛气永汇求法没流测活海深源激点爆状独率现理生用电的异发登白百的目直相真知码社私科秒立第等签系统经网组维缺网署美群老能自至致与船色节艺花范若行术表被要见规解言该说说变记让议讲许证识话该语误识设评试诸识该评该让议讲识话评试语该识评调让选议该设评语"
)

QUERIES = (
    list("abcdefghijklmnopqrstuvwxyz0123456789")
    + list(CHINESE_CHARS)
    + [
        "soft", "app", "win", "pc", "tool", "manager", "player", "viewer",
        "editor", "maker", "studio", "code", "pro", "free", "install",
        "中文", "免费", "下载", "电脑", "手机", "系统", "游戏", "办公",
        "视频", "音乐", "安全", "输入法", "网络", "工具", "杀毒", "浏览器",
        "播放器", "压缩", "聊天", "邮箱", "桌面", "壁纸", "学习", "编程",
        "远程", "连接", "监控", "驱动", "数据", "恢复", "加密", "字典",
        "翻译", "地图", "记事本", "截图", "录屏", "闹钟", "时钟",
        "驱动器", "虚拟", "光驱", "格式", "转换", "下载器", "优化",
        "管家", "加速", "精灵", "外挂", "工具箱", "清理",
    ]
)


async def collect_360() -> int:
    """Full 360 enumeration via bapi search API."""
    import httpx
    headers = {"User-Agent": get_settings().user_agent, "Accept": "application/json", "Referer": "https://baoku.360.cn/"}
    seen: dict[str, dict] = {}
    async with httpx.AsyncClient(timeout=15, headers=headers) as client:
        for idx, kw in enumerate(QUERIES):
            try:
                resp = await client.get("https://bapi.safe.360.cn/soft/search", params={"keyword": kw, "size": 50})
                resp.raise_for_status()
                items = (((resp.json() or {}).get("data") or {}).get("list")) or []
                for item in items:
                    sid = item.get("softid")
                    key = f"360_{sid}" if sid else normalize_name(str(item.get("softname") or ""))
                    if key not in seen:
                        seen[key] = item
            except Exception as exc:
                logger.warning("360 query %s failed: %s", kw, exc)
            if (idx + 1) % 50 == 0:
                logger.info("360 %d/%d unique=%d", idx + 1, len(QUERIES), len(seen))
    logger.info("360 done: %d unique items", len(seen))

    now = datetime.now(timezone.utc)
    new = changed = 0
    async with SessionLocal() as s:
        for item in seen.values():
            name = clean_text(str(item.get("softname") or "")) or ""
            version = clean_text(str(item.get("version") or "")) or ""
            if not name or not version:
                continue
            store_item_id = str(item.get("softid"))
            existing = None
            if store_item_id:
                existing = await s.scalar(select(StoreListing).where(
                    StoreListing.source == "qihoo360", StoreListing.store_item_id == store_item_id))
            if existing:
                existing.last_seen_at = now
                existing.version_claimed = version
                changed += 1
            else:
                logo = (item.get("logo") or "").replace("//", "https://") if item.get("logo") else None
                fp = stable_fingerprint({"source": "qihoo360", "id": store_item_id, "name": name, "ver": version})
                s.add(StoreListing(
                    source="qihoo360", store_item_id=store_item_id, name=name,
                    normalized_name=normalize_name(name), version_claimed=version,
                    description=clean_text(str(item.get("desc") or ""))[:2000],
                    icon_url=logo, content_fingerprint=fp, is_active=True,
                    first_seen_at=now, last_seen_at=now, raw_metadata={"source": "360_api_full_2"},
                ))
                new += 1
            if (new + changed) % 300 == 0:
                await s.flush()
        await s.commit()
    logger.info("360 upserted: new=%d changed=%d", new, changed)
    return new + changed


async def collect_tencent_bulk() -> int:
    """Tencent bulk collect: scrape list pages at high speed, skip detail enrichment.
    List pages already contain name+detail_url; just collect names and URLs.
    Then make targeted detail requests for version data.
    """
    import httpx
    from bs4 import BeautifulSoup
    import re

    settings = get_settings()
    ua = settings.user_agent
    cat_urls = [f"https://pc.qq.com/category/c{n}.html" for n in [0,1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,16,17,18,99]]
    # Also time-sort pages for each category
    time_urls = [f"https://pc.qq.com/category/c{n}.html?type=add_time" for n in [0,1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,16,17,18,99]]
    start_urls = cat_urls + time_urls

    seen_items = {}
    visited = set()
    queue = list(start_urls)
    page_num = 0
    max_pages = 2000  # high limit for bulk scrape
    detail_re = re.compile(r"/detail/\d+/detail_(\d+)\.html")

    async with httpx.AsyncClient(timeout=20, follow_redirects=True, headers={"User-Agent": ua}) as client:
        while queue and page_num < max_pages:
            url = queue.pop(0)
            if url in visited:
                continue
            visited.add(url)
            try:
                resp = await client.get(url)
            except Exception:
                continue
            page_num += 1
            soup = BeautifulSoup(resp.text, "lxml")
            # Extract items
            for a in soup.find_all("a", href=True):
                m = detail_re.search(a["href"])
                if not m:
                    continue
                item_id = m.group(1)
                if item_id in seen_items:
                    continue
                container = a.find_parent(["li", "article", "section", "div"]) or a
                name = a.get("title") or a.get_text(" ", strip=True) or ""
                if not name or name in {"立即下载", "普通下载", "详情"}:
                    continue
                seen_items[item_id] = {
                    "id": item_id,
                    "name": name,
                    "url": a["href"] if a["href"].startswith("http") else f"https://pc.qq.com{a['href']}",
                }
            # Follow pagination
            for a in soup.find_all("a", href=True):
                href = a["href"]
                if "category" in href and (re.search(r"[?&]p(?:age)?=", href) or "下一页" in a.get_text()):
                    full_url = href if href.startswith("http") else f"https://pc.qq.com{href}"
                    if full_url not in visited and full_url not in queue:
                        queue.append(full_url)
            if page_num % 100 == 0:
                logger.info("tencent scraped %d pages, %d items found", page_num, len(seen_items))

    logger.info("tencent list done: %d items from %d pages", len(seen_items), page_num)

    # Now enrich with detail pages (4 concurrent, 0.8s delay)
    import asyncio as _asyncio
    sem = _asyncio.Semaphore(4)
    enriched = 0
    now = datetime.now(timezone.utc)

    async def enrich(item):
        nonlocal enriched
        async with sem:
            try:
                resp = await client.get(item["url"])
                soup = BeautifulSoup(resp.text, "lxml")
                text = soup.get_text("\n", strip=True)
                # Extract version
                ver_match = re.search(r"版本(?:号)?[:：]?\s*([vV]?\d[\w.+_-]{0,80})", text)
                if not ver_match:
                    ver_match = re.search(r"软件版本[:：]?\s*([vV]?\d[\w.+_-]{0,80})", text)
                publisher = None
                pub_match = re.search(r"(?:开发商|发布者|作者)[:：]?\s*([^\n]{2,60})", text)
                if pub_match:
                    publisher = pub_match.group(1).strip()
                if ver_match:
                    item["version"] = ver_match.group(1).strip()
                    item["publisher"] = publisher
                    enriched += 1
            except Exception:
                pass

    # Reset client for enriched phase
    async with httpx.AsyncClient(timeout=20, follow_redirects=True, headers={"User-Agent": ua}) as client:
        tasks = [enrich(item) for item in seen_items.values()]
        # Batch in groups to log progress
        batch_size = 200
        for i in range(0, len(tasks), batch_size):
            await _asyncio.gather(*tasks[i:i+batch_size])
            logger.info("tencent enriched %d/%d (found_version=%d)", min(i+batch_size, len(tasks)), len(tasks), enriched)
            await _asyncio.sleep(0.5)

    logger.info("tencent enrichment done: %d/%d items have version", enriched, len(seen_items))

    # Upsert into catalog
    new = changed = 0
    async with SessionLocal() as s:
        for item in seen_items.values():
            if not item.get("version"):
                continue
            fp = stable_fingerprint({"source": "tencent", "id": item["id"], "name": item["name"], "ver": item["version"]})
            existing = await s.scalar(select(StoreListing).where(
                StoreListing.source == "tencent", StoreListing.store_item_id == item["id"]))
            if existing:
                existing.last_seen_at = now
                existing.version_claimed = item["version"]
                existing.is_active = True
                changed += 1
            else:
                s.add(StoreListing(
                    source="tencent", store_item_id=item["id"],
                    name=item["name"], normalized_name=normalize_name(item["name"]),
                    version_claimed=item["version"],
                    publisher_claimed=item.get("publisher"),
                    detail_url=item["url"],
                    content_fingerprint=fp, is_active=True,
                    first_seen_at=now, last_seen_at=now,
                    raw_metadata={"source": "tencent_bulk_2"},
                ))
                new += 1
            if (new + changed) % 300 == 0:
                await s.flush()
        await s.commit()
    logger.info("tencent upserted: new=%d changed=%d", new, changed)
    return new + changed


async def collect_msstore() -> int:
    """MS Store via winget search for all queries a-z, 0-9."""
    import subprocess
    queries = list("abcdefghijklmnopqrstuvwxyz0123456789")
    seen: dict[str, dict] = {}
    total_responses = 0

    for kw in queries:
        try:
            r = subprocess.run(
                ["winget", "search", "--query", kw, "--source", "msstore", "--count", "1000",
                 "--accept-source-agreements", "--disable-interactivity"],
                capture_output=True, text=True, timeout=30
            )
            if r.returncode != 0:
                continue
            text = r.stdout
            # Parse winget table: Name Id Version [Match]
            table_start = text.find("---")
            if table_start < 0:
                continue
            lines = text[table_start:].splitlines()
            data_lines = [l for l in lines[1:] if l.strip() and not l.strip().startswith("-") and not l.strip().startswith("=")]
            for line in data_lines:
                parts = line.split(None, 3)
                if len(parts) >= 3:
                    pkg_name = parts[0] if len(parts) > 0 else ""
                    pkg_id = parts[1] if len(parts) > 1 else ""
                    pkg_ver = parts[2] if len(parts) > 2 else ""
                    if pkg_id and pkg_name:
                        seen[pkg_id] = {"id": pkg_id, "name": pkg_name, "version": pkg_ver}
            total_responses += 1
        except Exception:
            pass
        if total_responses % 10 == 0:
            logger.info("msstore %d/%d unique=%d", total_responses, len(queries), len(seen))

    logger.info("msstore done: %d items", len(seen))

    now = datetime.now(timezone.utc)
    new = changed = 0
    async with SessionLocal() as s:
        for pkg_id, item in seen.items():
            name = clean_text(item["name"]) or item["name"]
            ver = item["version"]
            fp = stable_fingerprint({"source": "msstore", "id": pkg_id, "name": name, "ver": ver})
            existing = await s.scalar(select(StoreListing).where(
                StoreListing.source == "msstore", StoreListing.store_item_id == pkg_id))
            if existing:
                existing.last_seen_at = now
                if ver:
                    existing.version_claimed = ver
                changed += 1
            else:
                s.add(StoreListing(
                    source="msstore", store_item_id=pkg_id, name=name,
                    normalized_name=normalize_name(name), version_claimed=ver,
                    detail_url=f"ms-windows-store://pdp/?ProductId={pkg_id}",
                    content_fingerprint=fp, is_active=True,
                    first_seen_at=now, last_seen_at=now,
                    raw_metadata={"source": "winget_bulk"},
                ))
                new += 1
            if (new + changed) % 300 == 0:
                await s.flush()
        await s.commit()
    logger.info("msstore upserted: new=%d changed=%d", new, changed)
    return new + changed


async def count_all() -> dict:
    from sqlalchemy import func, select
    async with SessionLocal() as s:
        t = await s.scalar(select(func.count()).select_from(StoreListing))
        b = (await s.execute(select(StoreListing.source, func.count()).group_by(StoreListing.source))).all()
        return {"total": t, "by_source": dict((getattr(a, "value", a), c) for a, c in b)}


async def main() -> None:
    await init_db()
    logger.info("=== Starting full catalog expansion ===")
    c = await count_all()
    logger.info("BEFORE: %s", json.dumps(c, ensure_ascii=False))

    # Phase 1: 360
    logger.info("PHASE 1: 360 full Chinese enumeration")
    await collect_360()
    c = await count_all()
    logger.info("after 360: %s", json.dumps(c, ensure_ascii=False))

    # Phase 2: Tencent
    logger.info("PHASE 2: Tencent full crawl")
    await collect_tencent_bulk()
    c = await count_all()
    logger.info("after tencent: %s", json.dumps(c, ensure_ascii=False))

    # Phase 3: MS Store
    logger.info("PHASE 3: MS Store winget")
    await collect_msstore()
    c = await count_all()
    logger.info("after msstore: %s", json.dumps(c, ensure_ascii=False))

    logger.info("=== FINAL ===")
    c = await count_all()
    logger.info("DONE: %s", json.dumps(c, ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(main())