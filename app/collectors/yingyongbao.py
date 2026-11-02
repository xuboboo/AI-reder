"""Curated version-only collector. No categories, recommendations or downloads."""
from __future__ import annotations
import asyncio
import gzip
import time
import urllib.robotparser
from urllib.parse import urlsplit
import json
import re
from pathlib import Path
from bs4 import BeautifulSoup
from app.collectors.base import BaseCollector, CollectedItem, CollectorError, SourceHTTPError


class YingyongbaoCollector(BaseCollector):
    source = "yingyongbao"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.settings = self.settings.model_copy(update={"max_retries": 1})
        self.client.follow_redirects = False
        self._robots_checked = False

    async def _reserve(self):
        from app.db import SessionLocal
        from app.services.source_request_budget import reserve_request
        from app.models import SourceRequestBudget
        from app.timeutil import ensure_utc, utcnow
        for attempt in range(2):
            async with SessionLocal() as session:
                if await reserve_request(session, self.source, gap=self.request_delay_seconds,
                                         daily_limit=self.settings.yingyongbao_daily_request_limit):
                    return
                budget = await session.get(SourceRequestBudget, self.source)
                now = utcnow()
                waits = [(ensure_utc(value) - now).total_seconds() for value in
                         (budget.next_request_at, budget.cooldown_until) if value]
                wait = max([0, *waits])
                if budget.day_key == now.date().isoformat() and budget.used >= min(2000, self.settings.yingyongbao_daily_request_limit):
                    raise CollectorError("Curated source daily request budget exhausted")
            if attempt or wait > 60:
                raise CollectorError("Curated source pacing/cooldown gate is active")
            await asyncio.sleep(max(0.05, wait + 0.05))

    async def _cooldown(self, seconds=3600):
        from app.db import SessionLocal
        from app.services.source_request_budget import impose_cooldown
        async with SessionLocal() as session:
            await impose_cooldown(session, self.source, seconds)

    async def _universe_ids(self) -> set[str]:
        """可请求的包集合：curated 清单 ∪ 运营者已导入的应用宝条目。

        清单是 2026-10-28 的固定快照，运营者每天都在导入新包；沿用“只请求
        运营者 curated 过的包”的安全边界，同时允许边界随导入自动扩大。
        结果缓存 10 分钟，避免每个请求都查一次数据库。
        """
        now = time.monotonic()
        if getattr(self, "_universe_cache_at", 0) and now - self._universe_cache_at < 600:
            return self._universe_cache
        ids = {app["store_item_id"] for app in self.load_manifest()}
        from app.db import SessionLocal
        from sqlalchemy import select
        from app.models import StoreListing
        async with SessionLocal() as session:
            rows = await session.execute(
                select(StoreListing.store_item_id).where(
                    StoreListing.source == "yingyongbao",
                    StoreListing.is_active.is_(True),
                )
            )
            ids |= set(rows.scalars().all())
        self._universe_cache = ids
        self._universe_cache_at = now
        return ids

    async def _allowed_by_robots(self, url):
        if not self._robots_checked:
            await self._reserve()
            response = await self.client.get("https://sj.qq.com/robots.txt")
            if response.status_code not in (200, 404):
                await self._cooldown(max(3600, self._retry_after_seconds(response.headers.get("retry-after")) or 0))
                raise CollectorError("Robots policy unavailable; no application requests sent")
            self._robots_parser = urllib.robotparser.RobotFileParser()
            self._robots_parser.parse(response.text.splitlines() if response.status_code == 200 else [])
            self._robots_checked = True
        return self._robots_parser.can_fetch(self.settings.user_agent, url)

    async def _request(self, method, url, **kwargs):
        if self.settings.yingyongbao_manual_import_only:
            raise CollectorError("Yingyongbao automatic inspection paused: manual import only")
        parsed = urlsplit(url)
        if method != "GET" or parsed.scheme != "https" or parsed.netloc != "sj.qq.com" or not re.fullmatch(r"/appdetail/[A-Za-z0-9_.]+", parsed.path) or parsed.query or parsed.fragment:
            raise CollectorError("Request outside curated application detail scope")
        if parsed.path.removeprefix("/appdetail/") not in await self._universe_ids():
            raise CollectorError("Application is not in the curated universe")
        if not await self._allowed_by_robots(url):
            raise CollectorError("Application detail forbidden by robots policy")
        await self._reserve()
        try:
            return await super()._request(method, url, **kwargs)
        except SourceHTTPError as error:
            if error.status_code != 404:
                await self._cooldown(max(3600, error.retry_after_seconds or 0))
            raise

    @property
    def request_delay_seconds(self) -> float:
        robots_delay = 0
        if self._robots_checked:
            robots_delay = self._robots_parser.crawl_delay(self.settings.user_agent) or self._robots_parser.crawl_delay("*") or 0
            rate = self._robots_parser.request_rate(self.settings.user_agent) or self._robots_parser.request_rate("*")
            if rate and rate.requests:
                robots_delay = max(robots_delay, rate.seconds / rate.requests)
        return max(30.0, robots_delay, self.settings.yingyongbao_request_delay_seconds)

    def load_manifest(self) -> list[dict]:
        if hasattr(self, "_manifest_cache"):
            return self._manifest_cache
        path = Path(self.settings.yingyongbao_manifest_file)
        payload = json.loads(gzip.decompress(path.read_bytes()) if path.suffix == ".gz" else path.read_text(encoding="utf-8"))
        apps = payload.get("applications")
        if not isinstance(apps, list) or not apps:
            raise CollectorError("Empty or invalid curated application manifest")
        seen = set()
        for app in apps:
            sid = app.get("store_item_id", "")
            if not re.fullmatch(r"[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)+", sid) or sid in seen:
                raise CollectorError("Invalid or duplicate curated package")
            if app.get("detail_url") != f"https://sj.qq.com/appdetail/{sid}":
                raise CollectorError("Unexpected curated application URL")
            seen.add(sid)
        self._manifest_cache = apps
        return apps

    def item_from_manifest(self, app: dict) -> CollectedItem:
        return CollectedItem(source=self.source, store_item_id=app["store_item_id"],
            name=app["name"], detail_url=app["detail_url"], os_claimed="Android",
            raw_metadata={"monitor_mode": "version_only", "huajun_mappings": app["huajun_mappings"]})

    def parse_detail_page(self, html: str, url: str, base: CollectedItem) -> CollectedItem:
        expected = f"https://sj.qq.com/appdetail/{base.store_item_id}"
        if url != expected:
            raise CollectorError("Unexpected application detail response URL")
        soup = BeautifulSoup(html, "html.parser")
        script = soup.find("script", id="__NEXT_DATA__")
        try:
            page = json.loads(script.string)["props"]["pageProps"]
            if page.get("canonicalUrl") != expected:
                raise ValueError("Package identity mismatch")
            components = page["dynamicCardResponse"]["data"]["components"]
            matches = [item for card in components if card.get("cardId") == "yybn_game_basic_info"
                       for item in card["data"]["itemData"] if item.get("pkg_name") == base.store_item_id]
            if len(matches) != 1:
                raise ValueError("Missing or ambiguous application version")
            version = matches[0].get("version_name")
            if not isinstance(version, str) or not (0 < len(version.strip()) <= 200 and re.search(r"[0-9]", version) and not any(ord(ch) < 32 for ch in version)):
                raise ValueError("Missing or invalid application version")
        except (AttributeError, KeyError, TypeError, ValueError) as error:
            raise CollectorError("Application detail schema or identity invalid") from error
        icon = matches[0].get("icon")
        if isinstance(icon, str):
            icon = icon.strip()
            if icon.startswith("//"):
                icon = "https:" + icon
            elif icon.startswith("http://"):
                icon = "https://" + icon[len("http://"):]
            parsed_icon = urlsplit(icon)
            if (parsed_icon.scheme == "https" and parsed_icon.netloc == "pp.myapp.com"
                    and parsed_icon.path and not parsed_icon.fragment):
                base.icon_url = icon
        base.version_claimed = version.strip()
        base.raw_metadata["detail_verified"] = True
        return base

    def _item_for_listing(self, listing) -> CollectedItem:
        """运营者导入条目的基础项（清单快照之外的包走这条路径）。"""
        return CollectedItem(source=self.source, store_item_id=listing.store_item_id,
            name=listing.name or "", detail_url=listing.detail_url, os_claimed="Android",
            raw_metadata={**(listing.raw_metadata or {})})

    async def fetch_detail_for_recheck(self, listing):
        rows = {app["store_item_id"]: app for app in self.load_manifest()}
        if listing.store_item_id in rows:
            base = self.item_from_manifest(rows[listing.store_item_id])
        else:
            base = self._item_for_listing(listing)
        response = await self.fetch(base.detail_url)
        return response, self.parse_detail_page(response.text, str(response.url), base)

    async def collect(self) -> list[CollectedItem]:
        return [item async for item in self.collect_iter()]

    async def collect_iter(self):
        if self.settings.yingyongbao_manual_import_only:
            return
        apps = self.load_manifest()
        by_id = {app["store_item_id"]: app for app in apps}
        # Import the fixed universe without issuing a request for every new ID.
        for app in apps:
            if app["store_item_id"] not in self.known_ids:
                yield self.item_from_manifest(app)
        cap = max(1, min(60, self.settings.yingyongbao_checks_per_run))
        self.walk_report = {"completed": True, "mode": "curated_version_only", "application_count": len(apps)}
        for sid in list(self.poll_rank)[:cap]:
            if sid not in by_id:
                continue
            item = self.item_from_manifest(by_id[sid])
            try:
                response = await self.fetch(item.detail_url)
                self.parse_detail_page(response.text, str(response.url), item)
                item.evidence_url = str(response.url)
                item.evidence_body = response.content
                item.evidence_status = response.status_code
                item.evidence_content_type = response.headers.get("content-type", "text/html")
            except SourceHTTPError as error:
                if error.status_code != 404:
                    raise
                item.raw_metadata["msstore_blocked_403"] = True
            except CollectorError:
                # A schema failure must stop this source rather than silently
                # cycling through thousands of pages with a broken parser.
                item.raw_metadata["msstore_blocked_403"] = True
                yield item
                await self._cooldown()
                raise
            yield item
