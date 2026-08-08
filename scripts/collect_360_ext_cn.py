"""360 extended collection with more Chinese keywords."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

from sqlalchemy import func, select

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("360_ext")

from app.config import get_settings
from app.db import SessionLocal, init_db
from app.models import StoreListing
from app.services.normalization import clean_text, normalize_name, stable_fingerprint

# Cover all common Chinese software name characters.
# Each single Chinese character searches 360's full-text index.
CN_CHARS = (
    "的一是不了人我在有他这中大来上国个到说会也子"
    "时就要去学下过年生出自如之还发可面对后能行间"
    "天法心开身手小看点成事想作家把真情电日部那无"
    "她月白美力果造成条片心其但清为变看性几从些分"
    "定给长感该当两公外见被问理没实只百米打物实明"
    "全水队道议使海数口眼决报第里正然西任什山什样"
    "教入图将她色叫手内兵指做九十百六坐快走车你门"
    "声声根流点形路安候步花光表拉前收场立五万三义"
    "合边路争结北维式转南接比党别统思八区反论经交"
    "金温平规色命土飞先维新科号立单表边复总书十指"
    "大纪级直代律型状商专会战气放目标件级发建阶解"
    "示改了公格该关以调声身连起张相层求群类基地品"
    "机原红深字世件管身队千历节需任米值党难东支率"
    "案管程式据研界正存阶质识际示确消形证报斗史效"
    "状领号查术极写集布审联除何价护晚响该节费推段"
    "功育显左件李蓝块来图填颜角触窗升缩柔颜疏网管"
    "暗锁优酷QQ微软谷火狐傲雷影音播IOS电脑版WiFi"
    "微信企业钉钉字处QQ音酷鼠键全改优锁密D理办软"
)

async def main() -> None:
    settings = get_settings()
    await init_db()
    logger.info("360 extended search with %d CN chars", len(CN_CHARS))

    async with SessionLocal() as s:
        before = await s.scalar(select(func.count()).select_from(StoreListing).where(StoreListing.source == "qihoo360"))
        logger.info("360 before: %d", before)

    import httpx
    headers = {
        "User-Agent": settings.user_agent, "Accept": "application/json", "Referer": "https://baoku.360.cn/"
    }
    seen: dict[str, dict] = {}

    async with httpx.AsyncClient(timeout=15, headers=headers) as client:
        for idx, kw in enumerate(CN_CHARS):
            try:
                resp = await client.get(
                    "https://bapi.safe.360.cn/soft/search", params={"keyword": kw, "size": 50}
                )
                resp.raise_for_status()
                items = (((resp.json() or {}).get("data") or {}).get("list")) or []
                for item in items:
                    sid = item.get("softid")
                    key = f"360_{sid}" if sid else normalize_name(str(item.get("softname") or ""))
                    if key not in seen:
                        seen[key] = item
            except Exception as exc:
                pass
            if (idx + 1) % 20 == 0:
                logger.info("  %d/%d unique=%d", idx + 1, len(CN_CHARS), len(seen))

    logger.info("360 extended API done: %d unique items", len(seen))

    now = datetime.now(timezone.utc)
    new_count = 0

    async with SessionLocal() as s:
        for item in seen.values():
            name = clean_text(str(item.get("softname") or "")) or ""
            version = clean_text(str(item.get("version") or "")) or ""
            if not name or not version:
                continue
            sid = str(item.get("softid")) or ""
            existing = await s.scalar(
                select(StoreListing).where(StoreListing.source == "qihoo360", StoreListing.store_item_id == sid)
            )
            if existing:
                continue
            logo = item.get("logo") or ""
            if isinstance(logo, str) and logo.startswith("//"):
                logo = "https:" + logo
            desc = clean_text(str(item.get("desc") or ""))
            from dateutil import parser as dt_parser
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
                description=desc,
                icon_url=logo,
                store_date=pub_date,
                content_fingerprint=stable_fingerprint({"source": "qihoo360", "name": name}),
                is_active=True,
                first_seen_at=now,
                last_seen_at=now,
                raw_metadata={"batch": "ext_cn_search"},
            ))
            new_count += 1
            if new_count % 200 == 0:
                await s.flush()
        await s.commit()

    async with SessionLocal() as s:
        _360 = await s.scalar(select(func.count()).select_from(StoreListing).where(StoreListing.source == "qihoo360"))
        total = await s.scalar(select(func.count()).select_from(StoreListing))
        logger.info("360 catalog: %d (+%d new) total catalog: %d", _360, new_count, total)


if __name__ == "__main__":
    asyncio.run(main())