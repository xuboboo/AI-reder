"""One-shot comprehensive backfill for tencent (sitemap) and qihoo360 (baoku + keyword net).

Standalone by design: bypasses the scheduler/lease machinery so it cannot fight
with the hourly stack, and writes directly with per-item commits (WAL-safe).
"""
from __future__ import annotations

import asyncio
import logging
import re
import urllib.parse
from datetime import datetime, timezone

import httpx
from dateutil import parser as dt_parser
from sqlalchemy import select

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("backfill_full")

from app.collectors.base import CollectedItem
from app.collectors.tencent import DETAIL_RE as TX_DETAIL_RE
from app.collectors.tencent import SITEMAP_LOC_RE, TencentCollector
from app.config import get_settings
from app.db import SessionLocal, init_db
from app.models import StoreListing
from app.services.normalization import clean_text, normalize_name, stable_fingerprint

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
HEADERS = {"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.6"}

# ---------------------------------------------------------------- tencent

async def backfill_tencent() -> tuple[int, int]:
    settings = get_settings()
    async with SessionLocal() as s:
        rows = await s.execute(
            select(StoreListing.store_item_id).where(StoreListing.source == "tencent")
        )
        known = {r[0] for r in rows}
    logger.info("tencent: %d known ids in catalog", len(known))

    collector = TencentCollector()
    # Slightly faster than the hourly collector's 1.0s, still polite; the earlier
    # manual enumeration at 0.3s caused no rate limiting.
    collector.settings.tencent_request_delay_seconds = 0.35
    try:
        response = await collector.fetch(settings.tencent_sitemap_url)
    except Exception as exc:
        logger.error("tencent sitemap fetch failed: %s", exc)
        return 0, 0

    targets: list[tuple[str, str]] = []  # (item_id, detail_url)
    for loc in SITEMAP_LOC_RE.findall(response.text):
        match = TX_DETAIL_RE.search(urllib.parse.urlparse(loc).path)
        if not match:
            continue
        item_id = match.group(1)
        if item_id not in known:
            targets.append((item_id, loc.replace("http://", "https://", 1)))
    logger.info("tencent: %d sitemap urls to backfill", len(targets))

    new_count = 0
    updated_count = 0
    failed = 0
    sem = asyncio.Semaphore(4)

    async def handle(item_id: str, url: str) -> None:
        nonlocal new_count, updated_count, failed
        async with sem:
            await collector._throttle()
            try:
                resp = await collector.fetch(url)
            except Exception:
                failed += 1
                return
        base = CollectedItem(source="tencent", store_item_id=item_id, name="", detail_url=url, evidence_url=url)
        try:
            item = collector.parse_detail_page(resp.text, str(resp.url), base)
        except Exception:
            failed += 1
            return
        if not item.name:
            failed += 1
            return
        async with SessionLocal() as s:
            existing = await s.scalar(
                select(StoreListing).where(
                    StoreListing.source == "tencent",
                    StoreListing.store_item_id == item_id,
                )
            )
            now = datetime.now(timezone.utc)
            payload = {
                "name": clean_text(item.name),
                "version_claimed": clean_text(item.version_claimed),
                "publisher_claimed": clean_text(item.publisher_claimed),
                "os_claimed": clean_text(item.os_claimed),
                "description": clean_text(item.description),
                "store_date": item.store_date,
                "detail_url": str(resp.url),
                "download_reference": item.download_reference,
            }
            if existing:
                for key, value in payload.items():
                    if value:
                        setattr(existing, key, value)
                existing.last_seen_at = now
                existing.is_active = True
                updated_count += 1
            else:
                s.add(StoreListing(
                    source="tencent",
                    store_item_id=item_id,
                    normalized_name=normalize_name(payload["name"]),
                    content_fingerprint=stable_fingerprint({
                        "source": "tencent",
                        "store_item_id": item_id,
                        "name": payload["name"],
                        "version_claimed": payload["version_claimed"],
                    }),
                    is_active=True,
                    first_seen_at=now,
                    last_seen_at=now,
                    raw_metadata={"discovered_via": "sitemap_backfill"},
                    **payload,
                ))
                new_count += 1
            await s.commit()

    # Global throttle lives on the collector instance; batch tasks over it.
    tasks = [asyncio.create_task(handle(i, u)) for i, u in targets]
    done = 0
    for batch_start in range(0, len(tasks), 200):
        await asyncio.gather(*tasks[batch_start:batch_start + 200])
        done = min(batch_start + 200, len(tasks))
        logger.info("tencent progress %d/%d new=%d updated=%d failed=%d", done, len(tasks), new_count, updated_count, failed)
    return new_count, updated_count


# ---------------------------------------------------------------- qihoo360

BAOKU_PAGES = [
    "https://baoku.360.cn/",
    "https://baoku.360.cn/bgrj/",
    "https://baoku.360.cn/llq/",
    "https://baoku.360.cn/ltgj/",
    "https://baoku.360.cn/qtfl/",
    "https://baoku.360.cn/sprj/",
    "https://baoku.360.cn/srf/",
    "https://baoku.360.cn/yxyl/",
    "https://baoku.360.cn/yyrj/",
]
BAOKU_DL_RE = re.compile(r"softdl[^\"']*?/pcrj/setup(.+?)_(\d{4,})_\d+\.exe", re.I)

# Common Chinese software vocabulary: singles + curated names. Bigrams of the top
# characters multiply coverage because bapi search only exposes <=50 items per keyword.
CN_CHARS = (
    "软工安系视音办聊下输浏图文电数网快清管家宝卫士魔影拍画写读译码播录"
    "辑转存压解备扫毒修测提速优加缩小大新轻极速版专免中文手机脑平云端"
    "学课试教字词表册笔纸账票财税商务邮件传真会议直播歌戏曲影视动漫游"
    "棋牌驾驶地图导航天气象日历钟闹钟提醒记事待办项团队协作项目管理"
)
CURATED_NAMES = [
    "微信", "QQ", "钉钉", "飞书", "企业微信", "支付宝", "淘宝", "京东", "拼多多", "抖音",
    "快手", "哔哩哔哩", "优酷", "爱奇艺", "腾讯视频", "芒果TV", "搜狐视频", "网易云音乐",
    "酷狗音乐", "酷我音乐", "QQ音乐", "喜马拉雅", "蜻蜓FM", "番茄小说", "起点读书", "掌阅",
    "WPS", "福昕", "Adobe", "Photoshop", "剪映", "必剪", "美图秀秀", "光影魔术手", "可画",
    "搜狗输入法", "百度输入法", "讯飞输入法", "五笔", "360浏览器", "QQ浏览器", "火绒",
    "迅雷", "IDM", "比特彗星", "网盘", "百度网盘", "阿里云盘", "天翼云盘", "移动云盘",
    "向日葵", "ToDesk", "TeamViewer", "AnyDesk", " rustdesk", "腾讯会议", "Zoom", " OBS",
    "格式工厂", "暴风影音", "PotPlayer", "VLC", "KMPlayer", "完美解码", "射手播放器",
    "Everything", "Listary", "uTools", "Quicker", "Ditto", "Snipaste", "ShareX", "Bandicam",
    "EV录屏", "嗨格式", "万兴", "亿图", "XMind", "幕布", "Notion", "Obsidian", "Typora",
    "VSCode", "Sublime", "EditPlus", "Notepad", "HBuilder", "微信开发者工具", "Postman",
    "Xshell", "FinalShell", "MobaXterm", "WinSCP", "FileZilla", "SecureCRT", "Redis",
    "Navicat", "DBeaver", "MySQL", "SQLyog", "HeidiSQL", "宝塔", "phpStudy", "Docker",
    "VMware", "VirtualBox", "MuMu模拟器", "雷电模拟器", "蓝叠", "夜神", "逍遥模拟器",
    "鲁大师", "驱动精灵", "驱动人生", "DirectX", "运行库", "Geek", "CCleaner", "Dism++",
    "软媒魔方", "火绒剑", "ProcessOn", "百度翻译", "有道词典", "金山词霸", "欧路词典",
    "网易有道", "百度文库", "豆丁", "道客巴巴", "作业帮", "猿辅导", "学而思", "粉笔",
    "东方财富", "同花顺", "通达信", "大智慧", "国泰君安", "华泰", "招商证券", "雪球",
    "天若OCR", "白描", "扫描全能王", "ABBYY", "汉王", "方正", "字体管家", "字由",
    "壁纸", "Wallpaper Engine", "小鸟壁纸", "搜狗壁纸", "飞火动态壁纸", "护眼", "f.lux",
    "解压", "Bandizip", "7-Zip", "WinRAR", "好压", "快压", "截图", "录屏", "贴图",
    "计算器", "万年历", "中华万年历", "天气", "墨迹天气", "2345天气", "彩云天气",
]

# Bigrams from the highest-signal characters widen the net cheaply.
BIGRAM_BASE = "安视音办输浏图文电数网快清管家宝影拍画写读播录辑转存压解备扫毒修测学课教字表账财税邮聊游棋牌"


def gen_360_queries() -> list[str]:
    queries: list[str] = list("abcdefghijklmnopqrstuvwxyz0123456789")
    queries += [c for c in CN_CHARS]
    queries += [n.strip() for n in CURATED_NAMES if n.strip()]
    base = list(dict.fromkeys(BIGRAM_BASE))
    queries += [a + b for a in base for b in base]
    return list(dict.fromkeys(queries))


async def backfill_360() -> tuple[int, int]:
    async with SessionLocal() as s:
        rows = await s.execute(
            select(StoreListing.store_item_id).where(StoreListing.source == "qihoo360")
        )
        known = {r[0] for r in rows}
    logger.info("360: %d known ids in catalog", len(known))

    seen: dict[str, dict] = {}
    queries = gen_360_queries()
    logger.info("360: %d search queries planned", len(queries))

    async with httpx.AsyncClient(timeout=15, headers={**HEADERS, "Accept": "application/json", "Referer": "https://baoku.360.cn/"}) as client:
        # Phase B1: keyword net via bapi search
        for idx, kw in enumerate(queries):
            try:
                resp = await client.get(
                    "https://bapi.safe.360.cn/soft/search",
                    params={"keyword": kw, "size": 50},
                )
                items = (((resp.json() or {}).get("data")) or {}).get("list") or []
                for item in items:
                    sid = str(item.get("softid") or "")
                    if sid and sid not in seen:
                        seen[sid] = item
            except Exception as exc:
                logger.warning("360 query %r failed: %s", kw, str(exc)[:80])
            if (idx + 1) % 200 == 0:
                logger.info("360 search %d/%d unique=%d", idx + 1, len(queries), len(seen))
            await asyncio.sleep(0.15)

        # Phase B2: server-rendered baoku pages (names+ids embedded in download URLs)
        baoku_only: list[tuple[str, str]] = []
        for url in BAOKU_PAGES:
            try:
                resp = await client.get(url)
                for match in BAOKU_DL_RE.finditer(resp.text):
                    name = urllib.parse.unquote(match.group(1))
                    sid = match.group(2)
                    if sid not in seen and (sid, name) not in baoku_only:
                        baoku_only.append((sid, name))
            except Exception as exc:
                logger.warning("baoku page %s failed: %s", url, str(exc)[:80])
            await asyncio.sleep(0.3)
        logger.info("360 baoku pages: %d ids not covered by search", len(baoku_only))

        # Enrich baoku-only ids by exact-name search; fall back to name-only records.
        for sid, name in baoku_only:
            try:
                resp = await client.get(
                    "https://bapi.safe.360.cn/soft/search",
                    params={"keyword": name, "size": 10},
                )
                items = (((resp.json() or {}).get("data")) or {}).get("list") or []
                hit = next((i for i in items if str(i.get("softid")) == sid), None)
                if hit is not None:
                    seen[sid] = hit
                    continue
            except Exception:
                pass
            seen[sid] = {"softid": sid, "softname": name, "version": ""}
            await asyncio.sleep(0.15)

    logger.info("360: %d unique items collected (%d known)", len(seen), len(known))

    new_count = 0
    changed_count = 0
    now = datetime.now(timezone.utc)
    async with SessionLocal() as s:
        for sid, item in seen.items():
            name = clean_text(str(item.get("softname") or ""))
            version = clean_text(str(item.get("version") or "")) or None
            if not name:
                continue
            logo = item.get("logo") or ""
            if isinstance(logo, str) and logo.startswith("//"):
                logo = "https:" + logo
            desc = clean_text(str(item.get("desc") or "")) or None
            pub_date = None
            raw_date = str(item.get("date") or "")
            if raw_date:
                try:
                    pub_date = dt_parser.parse(raw_date)
                    if pub_date.tzinfo is None:
                        pub_date = pub_date.replace(tzinfo=timezone.utc)
                except (ValueError, OverflowError):
                    pass

            existing = await s.scalar(
                select(StoreListing).where(
                    StoreListing.source == "qihoo360",
                    StoreListing.store_item_id == sid,
                )
            )
            if existing:
                if version:
                    existing.version_claimed = version
                if desc:
                    existing.description = desc
                if logo:
                    existing.icon_url = logo
                if pub_date:
                    existing.store_date = pub_date
                existing.last_seen_at = now
                existing.is_active = True
                changed_count += 1
            else:
                s.add(StoreListing(
                    source="qihoo360",
                    store_item_id=sid,
                    name=name,
                    normalized_name=normalize_name(name),
                    version_claimed=version,
                    description=desc,
                    icon_url=logo or None,
                    store_date=pub_date,
                    content_fingerprint=stable_fingerprint({
                        "source": "qihoo360",
                        "store_item_id": sid,
                        "name": name,
                        "version_claimed": version,
                    }),
                    is_active=True,
                    first_seen_at=now,
                    last_seen_at=now,
                    raw_metadata={"source": "360_full_backfill"},
                ))
                new_count += 1
            await s.commit()
    return new_count, changed_count


async def main() -> None:
    await init_db()
    tx_new, tx_upd = await backfill_tencent()
    logger.info("tencent done: new=%d updated=%d", tx_new, tx_upd)
    q_new, q_chg = await backfill_360()
    logger.info("360 done: new=%d changed=%d", q_new, q_chg)

    from sqlalchemy import func
    async with SessionLocal() as s:
        rows = (await s.execute(
            select(StoreListing.source, func.count()).group_by(StoreListing.source)
        )).all()
        total = sum(b for _, b in rows)
        logger.info("FINAL catalog: total=%d by_source=%s", total, {a: b for a, b in rows})


if __name__ == "__main__":
    asyncio.run(main())