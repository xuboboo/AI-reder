"""Full 360 bapi.safe.360.cn search: a-z, 0-9, and selected Chinese keywords.

Each query fetches up to 100 results. Deduplicates by softid. Writes directly
to StoreListing (bypasses collector_runner to avoid lease/scheduler contention).
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

import httpx
from dateutil import parser as dt_parser
from sqlalchemy import func, select

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("360_full")

from app.config import get_settings
from app.db import SessionLocal, init_db
from app.models import StoreListing
from app.services.normalization import clean_text, normalize_name, stable_fingerprint

KEYWORDS: list[str] = list("abcdefghijklmnopqrstuvwxyz0123456789")

CN_KEYWORDS = [
    "微信", "QQ", "浏览器", "播放器", "下载", "输入法", "杀毒", "安全",
    "卫士", "清理", "压缩", "截图", "录屏", "音乐", "视频", "影音",
    "办公", "翻译", "网盘", "云盘", "游戏", "加速", "驱动", "管家",
    "聊天", "通讯", "邮箱", "壁纸", "桌面", "美化", "系统", "优化",
    "恢复", "备份", "加密", "解密", "PDF", "阅读", "编辑", "OCR",
    "画图", "修图", "剪映", "直播", "会议", "远程", "控制", "监控",
    "炒股", "理财", "记账", "日历", "时钟", "天气", "地图", "导航",
    "学习", "教育", "编程", "开发", "数据库", "服务器", "终端", "IDE",
    "虚拟机", "Docker", "VPN", "代理", "防火墙", "路由", "网络",
    "音频", "视频", "转换", "格式", "刻录", "光驱", "U盘", "硬盘",
    "蓝牙", "无线", "键盘", "鼠标", "打印机", "扫描", "传真",
    "酷狗", "酷我", "网易", "搜狐", "新浪", "百度", "腾讯", "阿里",
    "360", "金山", "搜狗", "哔哩", "抖音", "快手", "小红书", "知乎",
    "企业微信", "钉钉", "飞书", "腾讯会议", "zoom", "Teams", "Telegram",
    "WPS", "Excel", "Word", "PPT", "Photoshop", "CAD", "3D", "建模",
    "英语", "日语", "韩语", "法语", "德语", "俄语", "西班牙语",
    "象棋", "围棋", "麻将", "扑克", "斗地主", "消除", "解谜", "RPG",
    "射击", "竞速", "模拟", "策略", "塔防", "格斗", "体育", "足球",
    "篮球", "网球", "高尔夫", "台球", "游泳", "健身", "跑步",
    "医疗", "健康", "心率", "血压", "运动", "饮食", "减肥",
    "购物", "淘宝", "京东", "拼多多", "美团", "饿了么", "携程",
]

CONCURRENCY = 8
PER_QUERY_SIZE = 100


async def main() -> None:
    settings = get_settings()
    await init_db()

    async with SessionLocal() as s:
        before = await s.scalar(
            select(func.count()).select_from(StoreListing).where(StoreListing.source == "qihoo360")
        )
    logger.info("360 before: %d", before)

    headers = {
        "User-Agent": settings.user_agent,
        "Accept": "application/json",
        "Referer": "https://baoku.360.cn/",
    }

    all_items: dict[str, dict] = {}
    sem = asyncio.Semaphore(CONCURRENCY)
    all_keywords = KEYWORDS + CN_KEYWORDS

    async def fetch_one(client: httpx.AsyncClient, kw: str) -> int:
        async with sem:
            total = 0
            for page in range(1, 4):  # up to 3 pages × 100 = 300 per keyword
                try:
                    resp = await client.get(
                        "https://bapi.safe.360.cn/soft/search",
                        params={"keyword": kw, "size": PER_QUERY_SIZE, "pn": page},
                        timeout=15,
                    )
                    resp.raise_for_status()
                    data = ((resp.json() or {}).get("data") or {}).get("list") or []
                    page_total = 0
                    for item in data:
                        sid = str(item.get("softid") or "")
                        if not sid:
                            continue
                        if sid not in all_items:
                            all_items[sid] = item
                        page_total += 1
                    total += page_total
                    if len(data) < PER_QUERY_SIZE:
                        break
                except Exception as exc:
                    logger.debug("kw=%s page=%d err=%s", kw, page, exc)
                    break
            return total

    async with httpx.AsyncClient(
        timeout=20,
        headers=headers,
        follow_redirects=True,
        limits=httpx.Limits(max_connections=CONCURRENCY, max_keepalive_connections=CONCURRENCY),
    ) as client:
        tasks = [fetch_one(client, kw) for kw in all_keywords]
        for done in asyncio.as_completed(tasks):
            await done

    logger.info("fetched all keywords: %d unique items", len(all_items))

    now = datetime.now(timezone.utc)
    new_count = 0
    skip_count = 0

    async with SessionLocal() as s:
        existing_sids: set[str] = set()
        rows = await s.execute(
            select(StoreListing.store_item_id).where(StoreListing.source == "qihoo360")
        )
        for row in rows:
            existing_sids.add(row[0])

        for sid, item in all_items.items():
            if sid in existing_sids:
                skip_count += 1
                continue
            name = clean_text(str(item.get("softname") or "")) or ""
            version = clean_text(str(item.get("version") or "")) or ""
            if not name or not version:
                skip_count += 1
                continue
            logo = item.get("logo") or ""
            if isinstance(logo, str) and logo.startswith("//"):
                logo = "https:" + logo
            desc = clean_text(str(item.get("desc") or ""))
            pub_date = None
            try:
                rd = str(item.get("date") or "")
                if rd:
                    pub_date = dt_parser.parse(rd)
                    if pub_date.tzinfo is None:
                        pub_date = pub_date.replace(tzinfo=timezone.utc)
            except (ValueError, OverflowError):
                pass

            s.add(StoreListing(
                source="qihoo360",
                store_item_id=sid,
                name=name,
                normalized_name=normalize_name(name),
                version_claimed=version,
                publisher_claimed=clean_text(str(item.get("vendor") or "")),
                description=desc,
                icon_url=logo,
                store_date=pub_date,
                content_fingerprint=stable_fingerprint({"source": "qihoo360", "store_item_id": sid, "name": name}),
                is_active=True,
                first_seen_at=now,
                last_seen_at=now,
                raw_metadata={"batch": "full_search", "softid": sid},
            ))
            new_count += 1
            if new_count % 500 == 0:
                await s.flush()
        await s.commit()

    async with SessionLocal() as s:
        q360 = await s.scalar(
            select(func.count()).select_from(StoreListing).where(StoreListing.source == "qihoo360")
        )
        total = await s.scalar(select(func.count()).select_from(StoreListing))
    logger.info("360 catalog: %d (+%d new, %d skipped) total catalog: %d", q360, new_count, skip_count, total)


if __name__ == "__main__":
    asyncio.run(main())