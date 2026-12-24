from __future__ import annotations

import json
import secrets
from functools import lru_cache
from pathlib import Path
from typing import Any, ClassVar

from pydantic import Field, field_validator
from dotenv import dotenv_values
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.version import __version__


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # Environment variables used by Docker Compose but not consumed directly
    # by pydantic-settings. They are allowed in .env without being mistaken
    # for misspelled application settings.
    COMPOSE_ENV_KEYS: ClassVar[frozenset[str]] = frozenset({
        "POSTGRES_DB", "POSTGRES_USER", "POSTGRES_PASSWORD",
        "NATS_USER", "NATS_PASSWORD", "NATS_WORKER_PASSWORD",
        "NATS_BIND_ADDRESS", "NATS_CLIENT_PORT",
        "NATS_MONITOR_BIND_ADDRESS", "NATS_MONITOR_PORT",
        "PROMETHEUS_BIND_ADDRESS", "PROMETHEUS_PORT", "RADAR_DOMAIN",
        "API_WORKERS", "PROXY_TRUSTED_IPS", "APP_PORT",
    })

    @field_validator("app_version")
    @classmethod
    def version_must_match_release(cls, value: str) -> str:
        if value != __version__:
            raise ValueError("APP_VERSION must match app.version.__version__; remove the override when upgrading")
        return value

    app_root_path: str = "/soft"

    @field_validator("app_root_path")
    @classmethod
    def validate_root_path(cls, value: str) -> str:
        value = value.strip().rstrip("/")
        if value and (not value.startswith("/") or "//" in value or any(part in {".", ".."} for part in value.split("/")) or any(c in value for c in "?#")):
            raise ValueError("APP_ROOT_PATH must be empty or an absolute URL path")
        return value

    app_name: str = "PC Software Radar"
    # Day bucketing for "today" counters and the 14-day trend chart. The
    # containers and PostgreSQL run in UTC, so an explicit display zone is
    # required: without it, Beijing 00:00-08:00 events fall into the previous
    # chart bar and the newest bar lags the operator's calendar day.
    app_timezone: str = "Asia/Shanghai"
    app_version: str = __version__
    environment: str = "development"
    database_url: str = "sqlite+aiosqlite:///./data/radar.db"
    snapshot_dir: Path = Path("./data/snapshots")
    import_dir: Path = Path("./data/imports")
    artifact_dir: Path = Path("./data/artifacts")
    # Archived Excel digests sent by the email report channel.
    report_dir: Path = Path("./data/reports")
    user_agent: str = "PCSoftwareRadar/6.0 (+https://example.com/bot)"
    contact_email: str = "ops@example.com"
    respect_robots: bool = True
    request_timeout_seconds: float = 25.0
    max_retries: int = 3
    dashboard_base_url: str = "http://127.0.0.1:8000/soft"

    # Authentication and SaaS bootstrap.
    app_secret_key: str = "change-this-before-production"
    field_encryption_key: str = ""
    access_token_minutes: int = 720
    login_max_attempts: int = 8
    login_window_seconds: int = 900
    cookie_secure: bool = False
    cookie_domain: str = ""
    bootstrap_workspace_name: str = "默认工作区"
    bootstrap_workspace_slug: str = "default"
    bootstrap_admin_email: str = "admin@example.com"
    bootstrap_admin_password: str = "ChangeMe123!"
    bootstrap_admin_name: str = "管理员"
    # Reserved compatibility field: self-service registration has no route in
    # this self-hosted release; only owners create accounts through /team.
    allow_public_registration: bool = False
    trusted_hosts: list[str] = Field(default_factory=lambda: ["*"])

    # Optional legacy administrator API key for automation.
    admin_api_key: str = ""

    # Public read-only data API (app/open_api.py): per-key hourly quota for
    # catalog:read keys (0 disables the quota) and the OpenAPI/docs surface.
    # The docs page exposes only route/schema structure, but operators can
    # still turn it off.
    open_api_rate_limit_per_hour: int = 1200
    api_docs_enabled: bool = True
    # Webhook subscriptions over the open API (app/external_api.py): a global
    # kill switch (False -> subscription endpoints 404) and a per-key ceiling.
    # Defaults are fail-safe: the feature can be shut off and each webhook is a
    # persistent outbound delivery pipeline that must stay capped.
    open_api_subscriptions_enabled: bool = True
    open_api_max_subscriptions_per_key: int = 10
    # Operator-console per-request access log (api_request_logs): pruned by the
    # maintenance worker; ping health checks are never logged.
    open_api_log_retention_days: int = 30

    tencent_enabled: bool = True
    tencent_interval_minutes: int = 60
    # Tencent release decisions are observed without changing the legacy event
    # path by default. Switch to strict only after shadow metrics are reviewed.
    tencent_version_decision_mode: str = "shadow"  # legacy / shadow / strict
    # Independent source clocks prevent a slow 360 round from delaying Tencent.
    collector_independent_schedule: bool = True
    tencent_list_urls: list[str] = Field(default_factory=lambda: [
        "https://pc.qq.com/category/c0.html",
        "https://pc.qq.com/category/c1.html",
        "https://pc.qq.com/category/c2.html",
        "https://pc.qq.com/category/c3.html",
        "https://pc.qq.com/category/c4.html",
        "https://pc.qq.com/category/c5.html",
        "https://pc.qq.com/category/c6.html",
        "https://pc.qq.com/category/c7.html",
        "https://pc.qq.com/category/c8.html",
        "https://pc.qq.com/category/c9.html",
        "https://pc.qq.com/category/c10.html",
        "https://pc.qq.com/category/c11.html",
        "https://pc.qq.com/category/c12.html",
        "https://pc.qq.com/category/c13.html",
        "https://pc.qq.com/category/c14.html",
        "https://pc.qq.com/category/c15.html",
        "https://pc.qq.com/category/c16.html",
        "https://pc.qq.com/category/c17.html",
        "https://pc.qq.com/category/c18.html",
        "https://pc.qq.com/category/c99.html",
        "https://pc.qq.com/category/c99.html?type=add_time",
    ])
    tencent_max_list_pages: int = 2000
    tencent_detail_concurrency: int = 4
    tencent_request_delay_seconds: float = 1.0
    # Category pages are JS-rendered past page 1; the canonical full-inventory
    # source is the luban getSoftList API (used in collect()). Sitemap stays
    # empty: it only lists a subset and would reintroduce de-listed ids.
    # Deprecated compatibility field, intentionally unused: the canonical
    # list API already covers the catalog; setting this emits a diagnostic.
    tencent_sitemap_url: str = ""
    # Detail pages fetched per run for sitemap-only candidates; catalog backfill
    # completes over several runs, then steady-state cost drops to new items only.
    # Also the per-run detail-poll cap. 2400 = one full rotation of the ~37.6k
    # catalog in ~1 day at hourly cadence (~22-40/120 rpm); keep the runner
    # budget (tencent_detail_poll_budget) in sync and watch source_health for
    # 429/403 cooldowns before doubling again.
    tencent_sitemap_detail_budget: int = 2400
    # Known-id detail poll per run: the luban list API only reports coarse
    # versions, so every known listing is re-checked against its detail page on
    # rotation (oldest detail_verified_at first). Aligned with the collector's
    # actual enrich cap (tencent_sitemap_detail_budget): a larger value here
    # only over-selects candidates the collector trims away anyway. Raise the
    # two together and watch source_health for 429/403 cooldowns before
    # doubling again.
    tencent_detail_poll_budget: int = 2400
    # Strict rotation for the known-id detail poll: order purely by oldest
    # detail_verified_at. The legacy ordering let frequently-updating and
    # short-version apps re-win slots every round — measured 8,835 distinct
    # verifications out of ~19k daily slots, with 52% of the catalog waiting
    # >72h for a build refresh. FIFO roughly doubles distinct coverage per day
    # at the same request volume; hot-list names keep their priority slot and
    # the hot/watch lanes remain the fast paths for apps that matter most.
    tencent_poll_strict_fifo: bool = True
    # Lightweight fast-lane for the hot list: every N minutes re-fetch the
    # top hot software detail pages (bypassing the ~4h full-round cadence) so
    # build-level updates on popular software surface within ~1h.
    # 每日图标回填发现真实版本升级时是否播报 STORE_VERSION_CHANGED。
    # 关闭后仍会核验并写回目录版本，但不产生事件（由每日导入核对表负责播报）。
    yingyongbao_backfill_announce_versions: bool = True
    # List-persistence first-seen evidence (tencent only): a row born without
    # detail proof (pc.qq.com answers soft-404 shells; the dead-link flow
    # nulls its detail_url after two rounds) used to sit unannounced forever,
    # real products among them (扣子 61599, 豆包工作 62065). When the row is
    # STILL on the luban list this many hours after first_seen, the walk
    # itself is the evidence: announce STORE_FIRST_SEEN on list data. Junk
    # that slips through is removable via source exclusions. 0 disables.
    # Init-tail rows (born inside the baseline walk, anchor-pinned at
    # creation) never qualify — the 1,104-row backlog stays silent.
    tencent_first_seen_list_persistence_hours: int = 9
    # 审计 D1（2026-10-09）：luban 列表永不下架死 id（实测 1,118 条死链
    # 至今全部仍在列表上），"列表存续"对死 id 无鉴别力——25% 的新软件播报
    # 在播报当时详情页已被两轮确认 404。默认 False：已判死的行静默建档
    # （不占 feed），行本身保留在目录并带失效徽标；置 True 则照发事件
    # （changed_fields 附 detail_url_state），供"要看到全部上架"的口径。
    tencent_announce_dead_first_seen: bool = False
    # 审计 D22（2026-10-10 热修）：triggered-confirm 每轮 detail 抓取预算。
    # 列表粗粒度版本与存量 build 不一致的条目每轮可触发数千次即时确认
    # 抓取（confirm_client 为无节奏直连），预算封顶防打挂源站；超出预算
    # 的条目回退列表值（旧行为）。
    tencent_confirm_detail_budget: int = 300
    # Auto hot-list size: the first N entries of the luban default ordering
    # (Tencent's recommendation order) get top detail-poll priority, refreshed
    # automatically every run into data/hot_luban_top.txt.
    tencent_hot_auto_top: int = 300
    # 腾讯热门快查的复查间隔（分钟）。调度器热通道与 crawl_priority 都依赖：
    # 该字段曾在新版配置重构中被误删，导致调度器启动即崩溃（2026-11-02）。
    tencent_hot_recheck_minutes: int = 30
    # Collector lease length. A full tencent crawl (list + detail poll +
    # upsert) takes 1.5-2h, well beyond the old 45min lease; an expiring lease
    # mid-crawl let maintenance soft-reclaim the run and let a duplicate
    # scheduler/API trigger start a second crawl concurrently.
    collector_lease_minutes: int = 150

    qihoo360_enabled: bool = True
    qihoo360_interval_minutes: int = 60
    qihoo360_list_urls: list[str] = Field(default_factory=lambda: [
        "https://baoku.360.cn/xtgj/",
    ])
    qihoo360_max_list_pages: int = 2000
    qihoo360_detail_concurrency: int = 4
    qihoo360_detail_budget: int = 1600
    qihoo360_detail_poll_budget: int = 1600
    qihoo360_request_delay_seconds: float = 1.0
    # Pure longest-unverified detail-poll rotation for qihoo360, mirroring
    # tencent_poll_strict_fifo: the legacy priority classes (frequently-updated
    # first, then short-version strings) let the same head apps re-win slots
    # every round, stretching full-catalog re-verification to ~3 days over a
    # ~10k URL catalog. FIFO maximizes distinct coverage per round; the hot
    # lane (30min) and watch lane remain the fast paths for priority apps.
    qihoo360_poll_strict_fifo: bool = True
    # Snapshot-miss delisting (weekly Playwright capture via
    # scripts/qihoo360-weekly.ps1 -> qihoo360_full_audit --compare). The
    # aggregate list crawl sees only ~19k rows, so ONLY the full-catalog
    # snapshot may drive delisting — a crawl-based scan would mass-flag the
    # ~11k category-only rows. A row absent from N consecutive COMPLETE
    # snapshots counts a miss; the first miss demands a detail verdict
    # (client-error 4xx / soft-404 = dead; 5xx/challenge/timeout =
    # inconclusive and counts nothing — the 09-08 baoku outage killed 92% of
    # detail pages while list pages stayed green). Storm breakers: >3% of the
    # active catalog missing in one scan (>3% and >50 rows), or >=20
    # first-miss probes with >50% dead, write nothing and log CRITICAL.
    # Dry-run only logs
    # threshold candidates; flip off in .env after two clean weekly scans.
    qihoo360_delist_dry_run: bool = True
    qihoo360_delist_miss_runs: int = 3
    qihoo360_delist_min_age_days: int = 14
    qihoo360_delist_probe_budget: int = 200

    # Lenovo App Store (lestore.lenovo.com). The SPA talks to a private JSON
    # API whose POST bodies are AES-128-CBC encrypted (key == iv, Pkcs7) and
    # wrapped as {"data": "<base64>"}; see app/collectors/lenovo.py. All
    # requests go through the shared httpx client with the common error
    # classification, so 429/403/5xx cooling and robots policy apply as-is.
    lenovo_enabled: bool = True
    lenovo_interval_minutes: int = 120
    lenovo_api_base: str = "https://lestore.lenovo.com"
    # 16-byte AES key for the store's encrypted POST envelope. Overridable so a
    # store-side key rotation can be applied via .env without code changes.
    lenovo_api_aes_key: str = "65023EC4BA7420BB"
    lenovo_page_size: int = 35
    lenovo_max_categories: int = 64
    lenovo_max_catalog_pages: int = 2000
    lenovo_detail_concurrency: int = 4
    lenovo_detail_budget: int = 1200
    lenovo_detail_poll_budget: int = 1200
    lenovo_request_delay_seconds: float = 1.0
    # Walk-miss delisting: a row absent from N consecutive COMPLETED full walks
    # (class pages + homepage channel) is a delisting candidate, but the detail
    # API must agree before STORE_DISAPPEARED fires — a live detail page means
    # the walk merely rotated the row between category/homepage slots (reset
    # the counter instead), and a challenge/blocked response is inconclusive
    # (hold). Dry-run only logs candidates; flip it off after a few days of
    # clean observation.
    lenovo_delist_dry_run: bool = True
    lenovo_delist_miss_runs: int = 6
    lenovo_delist_min_age_days: int = 14
    # 审计 D5（2026-10-09）：腾讯 walk-miss 下架检测——镜像 lenovo 骨架。
    # 仅在 COMPLETED 全量走查后扫描（walk_report.completed 证据门）；候选
    # = 完整走查缺席的活跃行，首轮缺席即做 detail 判活（200+<title>404</title>
    # 壳=死；活页=轮转误报，盖 7 天豁免；challenge/5xx=悬置不计数）。连续
    # N 轮缺席 + 判死才下架。dry_run=True 只记日志；生产启用顺序：先观察
    # 3 天 dry-run 计数，再 .env 关 dry-run。预算限制每轮 detail 探测数。
    tencent_delist_dry_run: bool = True
    tencent_delist_miss_runs: int = 3
    tencent_delist_min_age_days: int = 3
    tencent_delist_probe_budget: int = 100

    # Microsoft Store (apps.microsoft.com). The discovery universe is the
    # operator-curated Excel workbook (microsoft_list_file; template columns
    # 软件名/唯一ID/版本号/图标URL/详情URL/类目/发布者) — rows added there become
    # genuinely new software on the next crawl. Version/metadata refresh runs
    # through Microsoft's anonymous displaycatalog API in batches of
    # microsoft_batch_size product ids (one batch ≈ 46KB per id), so
    # microsoft_detail_budget ids per crawl cost only budget/batch requests.
    # The collector re-reads the workbook every crawl; replace the file to
    # add/remove apps.
    # Retired collector compatibility settings. These values are retained for
    # parser/backfill tests only; source_registry.py controls runtime lifecycle.
    # Fixed application universe; activation waits for the shared request budget.
    yingyongbao_enabled: bool = False
    # Keep automatic observations isolated from operator daily snapshots.
    yingyongbao_manual_import_only: bool = True
    yingyongbao_checks_per_run: int = Field(default=60, ge=1, le=60)
    yingyongbao_daily_request_limit: int = Field(default=2000, ge=1, le=2000)
    yingyongbao_interval_minutes: int = Field(default=60, ge=60)
    yingyongbao_manifest_file: Path = Path(__file__).parent / "resources" / "yingyongbao_curated_20261028.json.gz"
    yingyongbao_request_delay_seconds: float = Field(default=30.0, ge=30.0)

    microsoft_enabled: bool = False
    microsoft_interval_minutes: int = 120
    microsoft_list_file: Path = Path("./data/microsoft_store_list.xlsx")
    microsoft_displaycatalog_base: str = "https://displaycatalog.mp.microsoft.com"
    microsoft_market: str = "CN"
    microsoft_languages: str = "zh-cn,en-us"
    microsoft_batch_size: int = 50
    microsoft_detail_concurrency: int = 2
    microsoft_detail_budget: int = 3000
    microsoft_detail_poll_budget: int = 3000
    # Strict rotation for the known-id detail poll: order purely by oldest
    # detail_verified_at (tencent_poll_strict_fifo precedent). The legacy
    # ordering pinned ~99% of the budget on two fixed head classes —
    # ever-updated rows (all-time version-event count, no recency window) and
    # null-version rows (the short-version boolean key sorts NULLS FIRST on
    # PostgreSQL) — measured 2026-09-26: ~7,900 enrichments across 3 runs
    # covered only 3,381 distinct rows, with 34% of the catalog >7d stale.
    # FIFO rotates the full catalog in ~1.4 days; hot-list names keep their
    # priority slot and the watch lane remains the fast path for priority apps.
    microsoft_poll_strict_fifo: bool = True
    microsoft_request_delay_seconds: float = 1.0
    # Extra per-request pacing for the detail-page fallback (apps.microsoft.com
    # bot protection starts answering 403 after ~900 rapid sequential page
    # fetches; the shared throttle alone is too fast for that host).
    microsoft_detail_page_delay_seconds: float = 2.0
    # Max detail-page fallback fetches per run; deferred ids stay unverified
    # and are retried first on the next run's poll rotation.
    microsoft_detail_fallback_budget: int = 1500
    # 审计 M-2（2026-10-10）：商店"新发布"榜单自动发现通道开关——榜单上的
    # 新产品自动进入发现管线，不再依赖运营手工维护 Excel 清单。抓取失败
    # 自动降级为仅工作簿主通道。
    microsoft_new_releases_enabled: bool = True
    # Per-id exponential backoff after the detail-page fallback answers 403
    # (bot protection): the id leaves the poll rotation until the window
    # lapses, then re-probes once — 6h doubling to the 7d cap means a doomed
    # id hits the wall about once a week, which doubles as the block-lift
    # canary with zero fleet-wide cost.
    microsoft_detail_backoff_base_seconds: int = 6 * 3600
    microsoft_detail_backoff_max_seconds: int = 7 * 86400
    # Stable sample ids for the source-health probe (Windows Notepad + Raft WSL).
    microsoft_probe_ids: str = "9msmlrh6lzf3,9msmjqd017x7"

    # Watch list: operator-curated software getting fast build-level checks.
    # 0 disables the channel entirely; the recheck runs every
    # watch_recheck_minutes per source, staggered by the scheduler.
    watch_recheck_minutes: int = 360
    watch_recheck_max_items: int = 4000
    # Background the hot recheck lane so a 300-detail pass never blocks the
    # scheduler loop (full crawls/hot/watch stay responsive). False restores
    # the legacy inline sequential behaviour.
    hot_recheck_background: bool = True
    # Cross-lane cap for backgrounded hot/watch rechecks; each lane is still
    # bounded by its source's dynamic RPM/concurrency policy.
    recheck_lane_concurrency: int = 3

    # Source health, distributed cooldown and circuit breaker.
    source_health_enabled: bool = True
    source_health_worker_poll_seconds: int = 15
    source_health_probe_interval_seconds: int = 600
    source_health_degraded_probe_seconds: int = 300
    source_health_blocked_probe_seconds: int = 21600
    source_health_failure_threshold: int = 3
    source_health_success_threshold: int = 2
    source_health_half_open_requests: int = 1
    source_health_429_base_seconds: int = 1800
    source_health_403_seconds: int = 86400
    source_health_5xx_base_seconds: int = 300
    source_health_timeout_base_seconds: int = 60
    source_health_parser_base_seconds: int = 600
    source_health_max_cooldown_seconds: int = 86400
    source_health_jitter_ratio: float = 0.20
    source_health_probe_timeout_seconds: float = 20.0
    source_health_probe_batch_size: int = 20
    source_health_probe_concurrency: int = 3
    source_health_sample_retention_days: int = 30
    source_health_event_retention_days: int = 90
    source_health_notify_transitions: bool = True
    source_health_recovery_ratios: list[float] = Field(default_factory=lambda: [0.10, 0.30, 0.60, 1.0])

    winget_path: str = "winget"

    notifications_enabled: bool = True
    notify_new_software: bool = True
    # New-software announcement flood cap: at most this many STORE_FIRST_SEEN
    # events per rolling window. When the cap is reached the listing keeps its
    # catalog row but the announcement goes on hold (retried on a later pass)
    # instead of flooding the feed - a source id-scheme change or a mass
    # known-id mismatch would otherwise mint thousands of "new software"
    # announcements in one crawl. 0 disables the cap.
    first_seen_announce_window_cap: int = 500
    first_seen_announce_window_minutes: int = 360
    # 审计 D2（2026-10-09）：同一产品在源头常以多个 sid 分发（王者荣耀助手
    # 30015/62025/62026 等），旧逻辑按 sid 各播一次"新软件"——实测 40 条
    # 播报中 10 条是同名重复。窗口内同名（source+normalized_name）已有
    # STORE_FIRST_SEEN 的事件时，新 sid 静默归档并记 first_seen_duplicate_of。
    # 0 关闭去重。
    first_seen_dedupe_window_days: int = 180
    # 审计 V1（2026-10-10）：版本事件的跨 sid 实体去重窗口。原 24h 太短——
    # 多 sid 产品（WorkBuddy×6）各 sid 的轮询到位时间差可达数天，同一升级
    # 会重复播报（实测 WorkBuddy 5.3.8→5.6.2 在 10-05 与 10-09 各播一次）。
    # 同实体同版本的隔月重发极罕见，96h 安全。
    version_entity_dedupe_hours: int = 96
    # 审计 V3：腾讯版本观测表保留天数（增速约 1,500 条/天），超期由
    # maintenance 每日清理。
    version_observation_retention_days: int = 90
    # 播报质量日报（2026-10-10）：近 24 小时四项核心指标（死链率/重复播报/
    # 发现时延/conflict 候选）每日一条推送，channel_key 按天去重。
    quality_report_enabled: bool = True
    # 审计 N-1（2026-10-10，360 专项）：仅 detail_url 变化的事件静默化——
    # 310 个无链接行被走查逐步补齐详情链接时产生 375 条事件刷屏。列值照常
    # 更新，只是不发事件。与 description-only 抑制对称。
    events_suppress_detailurl_only: bool = False
    # 审计 N-2（2026-10-10，三源共有缺口）：版本事件无洪泛帽——上游批量
    # 更新时 feed 会刷屏。每源单日 version 事件达到该上限后静默（列值照常
    # 更新），次日自动恢复。0 = 关闭（默认，当前峰值 23/天远未触发）。
    version_events_daily_cap_per_source: int = 0
    # Opt-in softening of the 48h init-tail blind window. Off (default): rows
    # first seen inside the window are marked announced-silently forever — a
    # genuine product entering the catalog in that window is never announced
    # (the ece8639 anti-flood tradeoff). On: such rows get
    # first_seen_window_deferred instead and announce on the first
    # detail-verified pass AFTER the window closes (still subject to the
    # flood cap). The flag, not the live setting, decides resume behavior —
    # rows flagged while the switch was on keep announcing after closure even
    # if it is later turned off.
    first_seen_window_deferred: bool = False
    notify_version_changed: bool = True
    notify_metadata_changed: bool = False
    # 审计 D8（2026-10-09）：仅描述字段变化不产生 STORE_METADATA_CHANGED
    # 事件（09-28 源头批量改写一天 7,336 条）。列值照常更新；置 True 抑制
    # 事件（动态流不再被纯描述噪声灌满）。
    events_suppress_description_only: bool = False
    # 2026-12-24: Tencent's c16 game catalog carries ~29k WeChat mini-game
    # shell entries whose version string is the SHARED runtime build
    # (1.8.85.127 / 2.8.88.127 / 2.8), not the product's own release. When
    # Tencent backfills that runtime version across ~2k shells at once, strict
    # mode confirms and floods the feed with fake "version updates". Adopt the
    # version silently and suppress only these runtime-shell version events;
    # real games in c16 and every other category still announce normally.
    events_suppress_tencent_minigame_versions: bool = True
    # 审计 D7（2026-10-09）：下架事件通知曾硬编码关闭（疑似下架是死功能）。
    # 配置化后默认仍关（消息量可控后再开），与 D5 下架检测配套。
    notify_disappeared: bool = False
    notify_monitor_failures: bool = True
    monitor_failure_notify_threshold: int = 3
    # 同一监控库软件在窗口内升到同一版本只产生一个 MonitorEvent/一轮通知：
    # 防租约过期重投导致的双执行各自宣布（bucket 参与 uuid5 派生键）。
    monitor_event_dedupe_window_minutes: int = 1440
    notification_poll_seconds: int = 10
    notification_batch_size: int = 100
    notification_batch_max_seconds: float = Field(default=60.0, ge=1, le=600)
    notification_send_timeout_seconds: float = Field(default=30.0, ge=1, le=120)
    notification_max_attempts: int = 8
    notification_retry_base_seconds: int = 30
    notification_retry_max_seconds: int = 3600
    notification_send_delay_seconds: float = 0.2
    notification_source_allowlist: list[str] = Field(default_factory=list)
    notification_name_keywords: list[str] = Field(default_factory=list)
    # Email digest worker cadence (config stored in the dashboard, not env).
    email_report_poll_seconds: int = 300
    # 失败报表的指数退避：连续失败 n 次后等 base*2^(n-1)（封顶 max）才重试。
    # base 取 >= poll 周期，闸门才不会被下一次 poll 立刻穿透。
    email_report_retry_base_seconds: int = 300
    email_report_retry_max_seconds: int = 3600
    # 分级告警：第 2 次连续失败告警一次，此后每再失败 N 次再告警一次
    # （避免持续故障永久静默，也避免每个 poll 都刷屏）。
    email_report_alert_every_failures: int = 5
    # Software heat (Baidu Fengchao keyword PV) worker poll cadence. Feature
    # configuration (credentials, interval, enable switch) lives in the DB.
    heat_worker_poll_seconds: int = 60


    # Distributed task fabric and monitoring engine.
    nats_url: str = "nats://127.0.0.1:4222"
    # Workers use a separate NATS credential that cannot publish tasks
    # (component isolation); falls back to nats_url when unset.
    nats_worker_url: str = ""
    nats_task_stream: str = "RADAR_TASKS"
    # deprecated: RADAR_EVENTS removed; field kept so old .env files stay valid
    nats_event_stream: str = "RADAR_EVENTS"
    nats_monitor_url: str = "http://127.0.0.1:8222"
    runtime_monitor_timeout_seconds: float = 3.0
    dispatcher_poll_seconds: float = 1.0
    worker_fetch_batch: int = 20
    task_unclaimed_failure_minutes: int = 30
    # Worker-down patience: with no live heartbeat on the task's lane, unclaimed
    # tasks wait this long before the self-heal gives up (a 30-min worker restart
    # must not permanently fail the import/search backlog).
    task_unclaimed_hard_failure_hours: int = 24
    worker_concurrency: int = 16
    import_worker_concurrency: int = 2
    resolver_worker_concurrency: int = 24
    search_worker_concurrency: int = 12
    windows_worker_concurrency: int = 6
    task_max_attempts: int = 8
    task_lease_seconds: int = 300
    monitor_item_lease_seconds: int = 900
    task_dispatch_timeout_seconds: int = 180
    task_retention_days: int = 30
    import_file_retention_days: int = 14
    search_retention_days: int = 30
    maintenance_interval_seconds: int = 60
    # Raw collector page snapshots (data/snapshots/*) grow by ~100MB/day.
    # Anything older than this gets pruned by the maintenance worker.
    snapshot_retention_days: int = 30
    # Service-owned log rotation; keep three archives per stdout/stderr file.
    log_rotate_max_bytes: int = 25 * 1024 * 1024
    maintenance_batch_size: int = 1000
    service_heartbeat_stale_seconds: int = 45
    service_heartbeat_retention_days: int = 7
    # Delete a heartbeat row only after this much silence (>= ~20x the stale
    # window). A live process whose heartbeat writes stall behind a busy DB must
    # not be deleted and flipped into a false "service down" alert.
    service_heartbeat_delete_after_seconds: int = 900
    # Periodic verification of store detail links (qihoo360's baoku serves a
    # 200 + redirect to 404.html for delisted software, so dead links can only
    # be caught by probing). Runs once per interval over listings touched
    # within the window.
    source_link_verify_interval_hours: int = 24
    source_link_verify_window_days: int = 7
    # Keep the daily sweep gentle: 10 concurrent probes at the 2026-12-16
    # 07:36 UTC sweep coincided with thousands of live links looking dead.
    source_link_verify_concurrency: int = 4
    source_link_verify_timeout_seconds: float = 10.0
    # Suspected 404s are re-probed sequentially after this pause; only a
    # second dead read may null detail_url (a single transient 404 must not).
    source_link_verify_confirm_delay_seconds: float = 2.0
    # Dead-detail recovery: per interval, re-probe up to this many listings
    # whose detail URL was cleared, restoring it when the store page returns.
    # Bounded so the dead pool is re-checked over rounds instead of hammering
    # the source in one pass. It runs independently of the daily verify sweep.
    source_link_recover_batch: int = 1000
    source_link_recover_interval_hours: int = 6

    import_max_bytes: int = 25 * 1024 * 1024
    import_max_rows: int = 200000
    import_batch_commit_size: int = 1000

    monitor_scheduler_poll_seconds: int = 15
    monitor_default_interval_minutes: int = 360
    monitor_min_interval_minutes: int = 15
    monitor_max_interval_minutes: int = 43200
    monitor_claim_batch: int = 500
    resolver_timeout_seconds: float = 30.0
    resolver_max_response_bytes: int = 8 * 1024 * 1024
    allow_private_source_urls: bool = False
    custom_source_allowed_ports: list[int] = Field(default_factory=lambda: [80, 443])
    github_token: str = ""
    github_discovery_enabled: bool = True
    # GitHub name-discovery for SCHEDULED monitor checks (search tasks always
    # probe discovery when enabled). Off by default: discovery issues N+1
    # API calls per check and its candidates carry candidate-only trust, so
    # keep it opt-in for recurring monitoring.
    monitor_allow_github_discovery: bool = False
    github_discovery_max_candidates: int = 5
    search_max_pending_per_workspace: int = 100
    import_max_pending_per_workspace: int = 10
    metrics_enabled: bool = True
    db_pool_size: int = 20
    db_pool_overrides: dict[str, dict[str, int]] = Field(default_factory=dict)
    db_max_overflow: int = 40
    db_pool_recycle_seconds: int = 1800

    # Update review gate and artifact verification.
    review_enabled: bool = True
    review_risk_threshold: float = 45.0
    review_low_confidence_threshold: float = 0.72
    review_low_identity_threshold: float = 0.68
    review_low_trust_threshold: float = 0.70
    review_expiry_days: int = 30
    artifact_max_bytes: int = 512 * 1024 * 1024
    artifact_timeout_seconds: float = 120.0
    artifact_allowed_ports: list[int] = Field(default_factory=lambda: [80, 443])
    artifact_worker_concurrency: int = 2
    artifact_retention_days: int = 14
    webhook_signing_secret: str = ""

    # Environment-backed notification channels remain supported for the fastest setup.
    feishu_webhook_url: str = ""
    feishu_secret: str = ""
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    ntfy_server_url: str = "https://ntfy.sh"
    ntfy_topic: str = ""
    ntfy_token: str = ""
    ntfy_priority: int = 3
    generic_webhook_url: str = ""
    generic_webhook_bearer_token: str = ""

    @field_validator(
        "tencent_list_urls",
        "qihoo360_list_urls",
        "notification_source_allowlist",
        "notification_name_keywords",
        "trusted_hosts",
        "custom_source_allowed_ports",
        "source_health_recovery_ratios",
        "artifact_allowed_ports",
        mode="before",
    )
    @classmethod
    def parse_list_value(cls, value: Any) -> Any:
        if isinstance(value, list):
            return value
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return []
            if text.startswith("["):
                return json.loads(text)
            return [part.strip() for part in text.split(",") if part.strip()]
        return value

    @field_validator("db_pool_overrides")
    @classmethod
    def validate_db_pool_overrides(cls, value):
        for role, options in value.items():
            if not role or not options or set(options) - {"pool_size", "max_overflow"}:
                raise ValueError("DB_POOL_OVERRIDES requires service names and pool_size/max_overflow")
            if any(number < (1 if key == "pool_size" else 0) for key, number in options.items()):
                raise ValueError("pool_size must be positive; max_overflow must be nonnegative")
        return value

    def ensure_directories(self) -> None:
        self.snapshot_dir.mkdir(parents=True, exist_ok=True)
        self.import_dir.mkdir(parents=True, exist_ok=True)
        self.artifact_dir.mkdir(parents=True, exist_ok=True)
        self.report_dir.mkdir(parents=True, exist_ok=True)
        if self.database_url.startswith("sqlite"):
            db_path = self.database_url.rsplit("///", 1)[-1]
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)

    def enabled_notification_channels(self) -> list[str]:
        channels: list[str] = []
        if self.feishu_webhook_url:
            channels.append("feishu")
        if self.telegram_bot_token and self.telegram_chat_id:
            channels.append("telegram")
        if self.ntfy_topic:
            channels.append("ntfy")
        if self.generic_webhook_url:
            channels.append("webhook")
        return channels

    def detail_poll_effective_cap(self, source: str) -> int:
        """Detail fetches a collector will actually spend on the known-id poll.

        The runner selects `<source>_detail_poll_budget` rotation candidates,
        but each collector then trims that batch to its OWN enrichment budget
        (and spends it on genuinely new ids first). That second number is the
        real ceiling — the two are easy to drift apart, which is what
        `detail_poll_budget_warnings()` watches for.
        """
        if source == "yingyongbao":
            return max(1, min(60, self.yingyongbao_checks_per_run))
        if source == "tencent":
            return max(200, self.tencent_sitemap_detail_budget)
        if source == "qihoo360":
            return max(50, self.qihoo360_detail_budget)
        if source == "lenovo":
            return max(50, self.lenovo_detail_budget)
        if source == "microsoft":
            return max(50, self.microsoft_detail_budget)
        return 0

    def detail_poll_budget_warnings(self) -> list[str]:
        """Flag a detail-poll budget the collector cannot actually spend.

        Raising `<source>_detail_poll_budget` alone does nothing: the collector
        caps enrichment at its own budget, so the rotation keeps running at the
        smaller number while the config claims the larger one. Whether that
        matters depends on the crawl cadence (a per-hour full collect still
        rotates ~37k listings in a few days at 600/run), but the two knobs
        silently disagreeing is what made the discrepancy hard to see.
        """
        warnings: list[str] = []
        for source, poll_budget, cap_setting in (
            ("tencent", self.tencent_detail_poll_budget, "TENCENT_SITEMAP_DETAIL_BUDGET"),
            ("qihoo360", self.qihoo360_detail_poll_budget, "QIHOO360_DETAIL_BUDGET"),
            ("lenovo", self.lenovo_detail_poll_budget, "LENOVO_DETAIL_BUDGET"),
        ):
            cap = self.detail_poll_effective_cap(source)
            if poll_budget > cap:
                warnings.append(
                    f"{source.upper()}_DETAIL_POLL_BUDGET={poll_budget} 超出采集器实际 enrich 上限 {cap}"
                    f"（由 {cap_setting} 决定，且新增 id 优先占用）：每轮最多只会重查 {cap} 个已知 id。"
                    f"如需真正提高轮换速度，请同时抬高 {cap_setting} 并观察 source_health"
                )
        return warnings

    def unknown_env_keys(self, env_path: Path | None = None) -> list[str]:
        """Return .env keys ignored by Settings and not owned by Compose.

        pydantic-settings intentionally ignores extras for compatibility with
        Compose-only variables. Reporting the names prevents a misspelled
        application setting from silently becoming a default, without ever
        exposing values.
        """
        path = env_path or Path(".env")
        if not path.is_file():
            return []
        try:
            keys = dotenv_values(path, encoding="utf-8-sig", interpolate=False).keys()
        except UnicodeDecodeError:
            return ["<invalid UTF-8 .env>"]
        known = {name.upper() for name in type(self).model_fields}
        known.update(self.COMPOSE_ENV_KEYS)
        return sorted({key.upper() for key in keys if key.upper() not in known})

    def production_warnings(self) -> list[str]:
        warnings: list[str] = []
        if self.allow_public_registration:
            warnings.append("ALLOW_PUBLIC_REGISTRATION 是预留兼容配置；当前版本仅支持所有者创建成员")
        if self.tencent_sitemap_url:
            warnings.append("TENCENT_SITEMAP_URL 是已废弃配置；腾讯目录仅使用列表 API")
        if str(self.tencent_version_decision_mode).casefold() == "shadow":
            warnings.append("TENCENT_VERSION_DECISION_MODE=shadow 只记录腾讯升级候选，不会据此生成版本更新事件；待确认候选可在软件动态页查看")
        if self.webhook_signing_secret == "" and self.generic_webhook_url:
            warnings.append("WEBHOOK_SIGNING_SECRET should be configured for signed generic webhooks")
        warnings.extend(self.detail_poll_budget_warnings())
        unknown = self.unknown_env_keys()
        if unknown:
            warnings.append(".env 中未识别的配置键（仅显示键名）：" + ", ".join(unknown[:20]))
        return warnings

    @staticmethod
    def _is_placeholder_secret(value: str) -> bool:
        """True for the public template placeholders shipped in .env.example.

        Those values are long enough to pass a bare length check and differ
        from the code defaults, so a copy-paste deploy would otherwise boot
        with a publicly known JWT/Fernet signing key or owner password.
        """
        v = value.strip().upper()
        return v.startswith(("CHANGE_ME", "CHANGE-ME", "CHANGEME"))

    def bootstrap_secret_errors(self) -> list[str]:
        """Fatal secret problems that must block a boot in ANY environment."""
        errors: list[str] = []
        if (
            self.app_secret_key == "change-this-before-production"
            or len(self.app_secret_key) < 32
            or self._is_placeholder_secret(self.app_secret_key)
        ):
            errors.append("APP_SECRET_KEY 必须是至少 32 位的随机值（不能是模板占位符）")
        if self.field_encryption_key and (
            len(self.field_encryption_key) < 32
            or self._is_placeholder_secret(self.field_encryption_key)
        ):
            errors.append("FIELD_ENCRYPTION_KEY 必须是至少 32 位的随机值（不能是模板占位符）")
        if self.bootstrap_admin_password == "ChangeMe123!" or self._is_placeholder_secret(self.bootstrap_admin_password):
            errors.append("BOOTSTRAP_ADMIN_PASSWORD 仍是默认值或模板占位符")
        return errors

    def production_errors(self) -> list[str]:
        """Fatal configuration problems that must block a production boot."""
        errors: list[str] = list(self.bootstrap_secret_errors())
        if not self.cookie_secure:
            errors.append("COOKIE_SECURE 必须为 true（生产环境走 HTTPS）")
        if self.trusted_hosts == ["*"]:
            errors.append("TRUSTED_HOSTS 必须限制为实际域名")
        return errors

    @staticmethod
    def generate_secret() -> str:
        return secrets.token_urlsafe(48)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    settings = Settings()
    settings.ensure_directories()
    return settings
