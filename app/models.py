from __future__ import annotations

import enum
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import JSON, Boolean, DateTime, Enum, Float, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from app.timeutil import utcnow


class Base(DeclarativeBase):
    pass


class CrawlStatus(str, enum.Enum):
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    # The crawl produced data but its catalog walk ended before the source
    # reported the end (patient retries exhausted). Distinct from FAILED so a
    # flaky deep page never discards collected items, and from SUCCEEDED so a
    # truncated walk can never masquerade as complete coverage.
    PARTIAL = "partial"
    FAILED = "failed"
    SKIPPED = "skipped"


class EventType(str, enum.Enum):
    STORE_FIRST_SEEN = "store_first_seen"
    STORE_VERSION_CHANGED = "store_version_changed"
    STORE_METADATA_CHANGED = "store_metadata_changed"
    STORE_DISAPPEARED = "store_disappeared"


class VerificationStatus(str, enum.Enum):
    CANDIDATE = "candidate"
    REVIEWING = "reviewing"
    VERIFIED = "verified"
    REJECTED = "rejected"


class NotificationStatus(str, enum.Enum):
    PENDING = "pending"
    SENDING = "sending"
    RETRY = "retry"
    SENT = "sent"
    DEAD = "dead"


class UserRole(str, enum.Enum):
    OWNER = "owner"
    ADMIN = "admin"
    VIEWER = "viewer"


class MonitorSourceType(str, enum.Enum):
    AUTO = "auto"
    CATALOG = "catalog"
    GITHUB = "github"
    WINGET = "winget"
    APPCAST = "appcast"
    JSON = "json"
    HTML = "html"
    MANUAL = "manual"


class LibraryItemStatus(str, enum.Enum):
    ACTIVE = "active"
    PAUSED = "paused"
    RESOLVING = "resolving"
    ERROR = "error"


class TaskStatus(str, enum.Enum):
    QUEUED = "queued"
    DISPATCHED = "dispatched"
    RUNNING = "running"
    RETRY = "retry"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELED = "canceled"


class ImportStatus(str, enum.Enum):
    QUEUED = "queued"
    PROCESSING = "processing"
    SUCCEEDED = "succeeded"
    PARTIAL = "partial"
    FAILED = "failed"


class CheckTrigger(str, enum.Enum):
    SCHEDULED = "scheduled"
    MANUAL = "manual"
    IMPORT = "import"
    SEARCH = "search"


class ChannelType(str, enum.Enum):
    FEISHU = "feishu"
    TELEGRAM = "telegram"
    NTFY = "ntfy"
    WEBHOOK = "webhook"


class SourceHealthStatus(str, enum.Enum):
    UNKNOWN = "unknown"
    HEALTHY = "healthy"
    DEGRADED = "degraded"
    COOLDOWN = "cooldown"
    HALF_OPEN = "half_open"
    BLOCKED = "blocked"
    DISABLED = "disabled"
    MAINTENANCE = "maintenance"


class SourceProbeType(str, enum.Enum):
    NETWORK = "network"
    BUSINESS = "business"
    COLLECTION = "collection"
    MANUAL = "manual"


class ReviewStatus(str, enum.Enum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    IGNORED = "ignored"
    EXPIRED = "expired"


class ReviewSeverity(str, enum.Enum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class ArtifactStatus(str, enum.Enum):
    QUEUED = "queued"
    DOWNLOADING = "downloading"
    VERIFIED = "verified"
    FAILED = "failed"
    SKIPPED = "skipped"


class ServiceHeartbeat(Base):
    __tablename__ = "service_heartbeats"
    __table_args__ = (
        Index("ix_service_heartbeat_name_seen", "service_name", "last_seen_at"),
        Index("ix_service_heartbeat_seen", "last_seen_at"),
    )

    id: Mapped[str] = mapped_column(String(240), primary_key=True)
    service_name: Mapped[str] = mapped_column(String(120), index=True)
    lane: Mapped[str] = mapped_column(String(160), default="default", index=True)
    hostname: Mapped[str] = mapped_column(String(255))
    process_id: Mapped[int] = mapped_column(Integer)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    # Tombstone set by maintenance when the process stopped heartbeating: the
    # row stays queryable for outage forensics (start/stop window) while every
    # live-view query filters exited_at IS NULL. Replaces the v11 hard DELETE
    # at 900s staleness, which erased all outage history.
    exited_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Workspace(Base):
    __tablename__ = "workspaces"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    name: Mapped[str] = mapped_column(String(200))
    slug: Mapped[str] = mapped_column(String(120), unique=True, index=True)
    api_log_retention_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    api_log_last_cleanup_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    users: Mapped[list[User]] = relationship(back_populates="workspace", cascade="all, delete-orphan")
    channels: Mapped[list[NotificationChannel]] = relationship(back_populates="workspace", cascade="all, delete-orphan")
    rules: Mapped[list[WatchRule]] = relationship(back_populates="workspace", cascade="all, delete-orphan")


class User(Base):
    __tablename__ = "users"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"), index=True)
    email: Mapped[str] = mapped_column(String(320), unique=True, index=True)
    display_name: Mapped[str] = mapped_column(String(160))
    password_hash: Mapped[str] = mapped_column(Text)
    role: Mapped[UserRole] = mapped_column(Enum(UserRole), default=UserRole.VIEWER, index=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Incremented on password change so previously issued JWTs are revoked.
    token_version: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    workspace: Mapped[Workspace] = relationship(back_populates="users")


# API key access scopes (see ApiKey.scopes).
API_KEY_SCOPE_FULL = "full"
API_KEY_SCOPE_CATALOG_READ = "catalog:read"
# catalog:webhook is a strict superset of catalog:read: it adds management of
# the key's own webhook subscriptions (app/external_api.py) on top of every
# open read endpoint, but still cannot touch any internal endpoint.
API_KEY_SCOPE_CATALOG_WEBHOOK = "catalog:webhook"


class ApiKey(Base):
    __tablename__ = "api_keys"

    # Access scopes. Legacy rows (and NULL) mean ["full"]: the key acts as its
    # creator on every internal endpoint. ["catalog:read"] keys are limited to
    # the public read-only data API (app/open_api.py) and are rejected by all
    # internal endpoints, so a key handed to an external consumer can never
    # inherit owner/admin powers.
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(160))
    description: Mapped[str | None] = mapped_column(String(500), nullable=True)
    rate_limit_per_hour: Mapped[int | None] = mapped_column(Integer, nullable=True)
    rotated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    prefix: Mapped[str] = mapped_column(String(16), index=True)
    key_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    created_by_user_id: Mapped[str | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    scopes: Mapped[list[str] | None] = mapped_column(JSON, default=lambda: [API_KEY_SCOPE_FULL])
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ApiKeyRateWindow(Base):
    """Fixed-hour request counter backing the public-data-API per-key quota.

    One row per (key, current window). DB-backed instead of in-memory so the
    quota survives API restarts and stays correct if the api service ever
    scales beyond one replica.
    """

    __tablename__ = "api_key_rate_windows"

    api_key_id: Mapped[str] = mapped_column(
        ForeignKey("api_keys.id", ondelete="CASCADE"), primary_key=True
    )
    window_started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    request_count: Mapped[int] = mapped_column(Integer, default=0)


class ApiRequestLog(Base):
    """One row per request served by the open data API surface.

    Written best-effort by the open-surface middleware (app/external_api.py)
    for the operator console (调用日志/配额页). Rows with api_key_id NULL are
    anonymous or rejected attempts (401/403 without an identified key); ping
    is exempt so its health-check traffic never grows this table. Pruned by
    the maintenance worker after open_api_log_retention_days.
    """

    __tablename__ = "api_request_logs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    api_key_id: Mapped[str | None] = mapped_column(
        ForeignKey("api_keys.id", ondelete="SET NULL"), nullable=True, index=True
    )
    method: Mapped[str] = mapped_column(String(8))
    request_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    path: Mapped[str] = mapped_column(String(500))
    status_code: Mapped[int] = mapped_column(Integer, index=True)
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)
    client_ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(String(300), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    __table_args__ = (Index("ix_api_request_logs_key_created", "api_key_id", "created_at"),)


class AuditLog(Base):
    __tablename__ = "audit_logs"
    __table_args__ = (Index("ix_audit_workspace_created", "workspace_id", "created_at"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    workspace_id: Mapped[str | None] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=True, index=True)
    user_id: Mapped[str | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    action: Mapped[str] = mapped_column(String(120), index=True)
    resource_type: Mapped[str | None] = mapped_column(String(80), nullable=True)
    resource_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    ip_address: Mapped[str | None] = mapped_column(String(64), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(String(500), nullable=True)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class CrawlRun(Base):
    __tablename__ = "crawl_runs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    source: Mapped[str] = mapped_column(String(32), index=True)
    status: Mapped[CrawlStatus] = mapped_column(Enum(CrawlStatus), default=CrawlStatus.RUNNING, index=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    fetched_count: Mapped[int] = mapped_column(Integer, default=0)
    new_count: Mapped[int] = mapped_column(Integer, default=0)
    changed_count: Mapped[int] = mapped_column(Integer, default=0)
    error_count: Mapped[int] = mapped_column(Integer, default=0)
    message: Mapped[str | None] = mapped_column(Text, nullable=True)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)


class SoftwareEntity(Base):
    __tablename__ = "software_entities"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    canonical_name: Mapped[str] = mapped_column(String(300), index=True)
    normalized_name: Mapped[str] = mapped_column(String(300), index=True)
    publisher: Mapped[str | None] = mapped_column(String(300), nullable=True, index=True)
    verification_status: Mapped[VerificationStatus] = mapped_column(
        Enum(VerificationStatus), default=VerificationStatus.CANDIDATE, index=True
    )
    confidence: Mapped[float] = mapped_column(Float, default=0.1)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)

    listings: Mapped[list[StoreListing]] = relationship(back_populates="software")


class StoreListing(Base):
    __tablename__ = "store_listings"
    __table_args__ = (
        UniqueConstraint("source", "store_item_id", name="uq_listing_source_item"),
        Index("ix_listing_source_last_seen", "source", "last_seen_at"),
        # detail 轮转查询永远带 source 等值过滤、再按 detail_verified_at ASC
        # NULLS FIRST 排序（strict-FIFO，见 collector_runner._poll_rotation_ordering），
        # 所以复合 (source, detail_verified_at) 是唯一会被真正利用的形态；单列
        # detail_verified_at 索引只会放大每次轮转写入的维护成本。名字沿用 0008
        # 迁移里的同名复合索引，create_all 与迁移守卫按名去重不重复建；同时删掉
        # 单列索引抵消新增复合的写放大，净索引数不变。
        Index("ix_listing_detail_verified", "source", "detail_verified_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    software_id: Mapped[str | None] = mapped_column(ForeignKey("software_entities.id"), nullable=True, index=True)
    source: Mapped[str] = mapped_column(String(32), index=True)
    store_item_id: Mapped[str] = mapped_column(String(300))
    name: Mapped[str] = mapped_column(String(500), index=True)
    normalized_name: Mapped[str] = mapped_column(String(500), index=True)
    publisher_claimed: Mapped[str | None] = mapped_column(String(500), nullable=True, index=True)
    version_claimed: Mapped[str | None] = mapped_column(String(200), nullable=True)
    category: Mapped[str | None] = mapped_column(String(300), nullable=True, index=True)
    license_type: Mapped[str | None] = mapped_column(String(100), nullable=True)
    store_date: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    detail_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Version-bump confirmation window: {"candidate": "2.1.1.9", "old": "2.1.1.8",
    # "first_seen_at": iso}. A single observation of a higher version may be a
    # store-side publish-then-rollback; the update is only announced after a
    # second poll still sees the candidate (anti-flap). none_as_null=True: the
    # JSON default binds None as jsonb 'null', so every rollback/consume left a
    # SQL-non-null ghost row and IS NOT NULL stats overcounted pending bumps.
    pending_version_bump: Mapped[dict[str, Any] | None] = mapped_column(
        JSON(none_as_null=True), nullable=True
    )
    download_reference: Mapped[str | None] = mapped_column(Text, nullable=True)
    icon_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    os_claimed: Mapped[str | None] = mapped_column(String(500), nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    content_fingerprint: Mapped[str] = mapped_column(String(64), index=True)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    # When the store detail page was last fetched for this listing. Drives the
    # known-id detail poll (full build number detection); NULL rows are picked
    # first, then oldest first.
    detail_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    raw_metadata: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)

    software: Mapped[SoftwareEntity | None] = relationship(back_populates="listings")
    @property
    def huajun_mappings(self) -> list[dict]:
        if self.source == 'yingyongbao' and (self.raw_metadata or {}).get('mapping_revision'):
            return list((self.raw_metadata or {}).get('manual_huajun_mappings') or [])
        value = (self.raw_metadata or {}).get("huajun_mappings", [])
        result = list(value) if isinstance(value, list) else []
        seen = {r.get("huajun_id") for r in result}
        for row in (self.raw_metadata or {}).get("manual_huajun_mappings", []):
            if row.get("huajun_id") not in seen:
                result.append(row)
                seen.add(row.get("huajun_id"))
        return result

    events: Mapped[list[DiscoveryEvent]] = relationship(back_populates="listing")
    snapshots: Mapped[list[EvidenceSnapshot]] = relationship(back_populates="listing")


class YingyongbaoImport(Base):
    __tablename__ = "yingyongbao_imports"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    kind: Mapped[str] = mapped_column(String(16), default='updates', server_default='updates', index=True)
    sha256: Mapped[str] = mapped_column(String(64), unique=True)
    filename: Mapped[str] = mapped_column(String(500))
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    sequence_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    imported_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    summary: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)


class YingyongbaoCheck(Base):
    __tablename__ = "yingyongbao_checks"
    __table_args__ = (
        UniqueConstraint("import_id", "huajun_id", "package_name", name="uq_yyb_check_import_item"),
        Index("ix_yyb_check_import_status", "import_id", "status"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    import_id: Mapped[str] = mapped_column(ForeignKey("yingyongbao_imports.id"), index=True)
    listing_id: Mapped[str | None] = mapped_column(ForeignKey("store_listings.id"), nullable=True)
    huajun_id: Mapped[str] = mapped_column(String(100), index=True)
    huajun_name: Mapped[str] = mapped_column(String(500))
    page_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    package_name: Mapped[str] = mapped_column(String(300), index=True)
    detail_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    app_name: Mapped[str | None] = mapped_column(String(500), nullable=True)
    version: Mapped[str | None] = mapped_column(String(200), nullable=True)
    baseline_version: Mapped[str | None] = mapped_column(String(200), nullable=True)
    upstream_updated_on: Mapped[str | None] = mapped_column(String(100), nullable=True)
    status: Mapped[str] = mapped_column(String(32))
    status_text: Mapped[str] = mapped_column(String(100))
    package_valid: Mapped[bool] = mapped_column(Boolean)


class YingyongbaoImportEvent(Base):
    """A corrected mapping snapshot can reuse an existing, unchanged event fact."""
    __tablename__ = "yingyongbao_import_events"
    import_id: Mapped[str] = mapped_column(ForeignKey("yingyongbao_imports.id", ondelete="CASCADE"), primary_key=True)
    event_id: Mapped[str] = mapped_column(ForeignKey("discovery_events.id", ondelete="CASCADE"), primary_key=True, index=True)


class YingyongbaoDiscovery(Base):
    __tablename__ = 'yingyongbao_discoveries'
    __table_args__ = (UniqueConstraint('import_id','package_name',name='uq_yyb_discovery_import_package'),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    import_id: Mapped[str] = mapped_column(ForeignKey('yingyongbao_imports.id'), index=True)
    package_name: Mapped[str] = mapped_column(String(300), index=True)
    listing_id: Mapped[str] = mapped_column(ForeignKey('store_listings.id'))
    event_id: Mapped[str | None] = mapped_column(ForeignKey('discovery_events.id'), nullable=True, unique=True)
    app_name: Mapped[str] = mapped_column(String(500))
    version: Mapped[str | None] = mapped_column(String(200))
    detail_url: Mapped[str] = mapped_column(String(2000))
    upstream_updated_on: Mapped[str | None] = mapped_column(String(100))
    status: Mapped[str] = mapped_column(String(32))
    source_metadata: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, server_default="{}")


class YingyongbaoDiscoveryMapping(Base):
    __tablename__ = 'yingyongbao_discovery_mappings'
    __table_args__ = (UniqueConstraint('discovery_id','huajun_id',name='uq_yyb_discovery_mapping'),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    discovery_id: Mapped[str] = mapped_column(ForeignKey('yingyongbao_discoveries.id',ondelete='CASCADE'), index=True)
    huajun_id: Mapped[str] = mapped_column(String(100), index=True)
    huajun_name: Mapped[str] = mapped_column(String(500))
    page_type: Mapped[str] = mapped_column(String(32))


class DiscoveryEvent(Base):
    __tablename__ = "discovery_events"
    __table_args__ = (Index("ix_event_created_type", "created_at", "event_type"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    listing_id: Mapped[str] = mapped_column(ForeignKey("store_listings.id"), index=True)
    event_type: Mapped[EventType] = mapped_column(Enum(EventType), index=True)
    old_version: Mapped[str | None] = mapped_column(String(200), nullable=True)
    new_version: Mapped[str | None] = mapped_column(String(200), nullable=True)
    manual_import_id: Mapped[str | None] = mapped_column(ForeignKey("yingyongbao_imports.id"), nullable=True)
    changed_fields: Mapped[list[str]] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    evidence_snapshot_id: Mapped[str | None] = mapped_column(
        ForeignKey("evidence_snapshots.id"), nullable=True, index=True
    )
    # New Tencent strict-mode events link to the candidate whose multi-run
    # evidence satisfied the release decision. Historical events stay NULL.
    # Plain string, NOT a ForeignKey: ALTER TABLE ADD CONSTRAINT is impossible
    # on SQLite and the CI schema-parity gate runs the full migration chain
    # there; the reference is informational (same style as the candidate's
    # first/last_observation_id columns).
    version_candidate_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)

    listing: Mapped[StoreListing] = relationship(back_populates="events")


class EvidenceSnapshot(Base):
    __tablename__ = "evidence_snapshots"
    __table_args__ = (UniqueConstraint("sha256", name="uq_snapshot_sha256"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    listing_id: Mapped[str | None] = mapped_column(ForeignKey("store_listings.id"), nullable=True, index=True)
    source: Mapped[str] = mapped_column(String(32), index=True)
    url: Mapped[str] = mapped_column(Text)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    http_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    content_type: Mapped[str | None] = mapped_column(String(200), nullable=True)
    etag: Mapped[str | None] = mapped_column(String(500), nullable=True)
    last_modified: Mapped[str | None] = mapped_column(String(500), nullable=True)
    sha256: Mapped[str] = mapped_column(String(64), index=True)
    storage_path: Mapped[str] = mapped_column(Text)
    response_headers: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)

    listing: Mapped[StoreListing | None] = relationship(back_populates="snapshots")


class TencentVersionObservation(Base):
    """An auditable Tencent list/detail version observation."""

    __tablename__ = "tencent_version_observations"
    __table_args__ = (
        Index("ix_tencent_version_observation_listing_seen", "listing_id", "observed_at"),
        Index("ix_tencent_version_observation_source_seen", "source", "observed_at"),
        Index("ix_tencent_version_observation_candidate", "candidate_id", "observed_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    source: Mapped[str] = mapped_column(String(32), index=True)
    listing_id: Mapped[str] = mapped_column(ForeignKey("store_listings.id", ondelete="CASCADE"), index=True)
    software_id: Mapped[str | None] = mapped_column(
        ForeignKey("software_entities.id", ondelete="SET NULL"), nullable=True, index=True
    )
    crawl_run_id: Mapped[str | None] = mapped_column(String(120), nullable=True, index=True)
    channel: Mapped[str] = mapped_column(String(32), index=True)  # list / detail
    observed_version: Mapped[str | None] = mapped_column(String(200), nullable=True)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    http_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    evidence_snapshot_id: Mapped[str | None] = mapped_column(
        ForeignKey("evidence_snapshots.id", ondelete="SET NULL"), nullable=True, index=True
    )
    parser_available: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    candidate_id: Mapped[str | None] = mapped_column(
        ForeignKey("version_change_candidates.id", ondelete="SET NULL"), nullable=True, index=True
    )


class VersionChangeCandidate(Base):
    """Strict-mode release candidate awaiting independent confirmation."""

    __tablename__ = "version_change_candidates"
    __table_args__ = (
        Index("ix_version_candidate_active", "source", "listing_id", "status"),
        Index("ix_version_candidate_entity", "source", "software_id", "candidate_version", "status"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    source: Mapped[str] = mapped_column(String(32), index=True)
    listing_id: Mapped[str] = mapped_column(ForeignKey("store_listings.id", ondelete="CASCADE"), index=True)
    software_id: Mapped[str | None] = mapped_column(
        ForeignKey("software_entities.id", ondelete="SET NULL"), nullable=True, index=True
    )
    old_version: Mapped[str | None] = mapped_column(String(200), nullable=True)
    candidate_version: Mapped[str] = mapped_column(String(200), index=True)
    status: Mapped[str] = mapped_column(String(32), default="pending", index=True)
    first_observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    last_observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    first_crawl_run_id: Mapped[str | None] = mapped_column(String(120), nullable=True, index=True)
    last_crawl_run_id: Mapped[str | None] = mapped_column(String(120), nullable=True, index=True)
    observation_count: Mapped[int] = mapped_column(Integer, default=0)
    detail_observation_count: Mapped[int] = mapped_column(Integer, default=0)
    matching_detail_count: Mapped[int] = mapped_column(Integer, default=0)
    first_matching_detail_run_id: Mapped[str | None] = mapped_column(String(120), nullable=True)
    last_matching_detail_run_id: Mapped[str | None] = mapped_column(String(120), nullable=True)
    pending_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    conflict_count: Mapped[int] = mapped_column(Integer, default=0)
    first_observation_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    last_observation_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    confirmation_observation_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    resolution_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)


class WatchedItem(Base):
    """Manual priority list: store items the operator wants build-verified
    on a fast cadence (watch recheck), independent of the generic rotation.
    """

    __tablename__ = "watched_items"
    __table_args__ = (
        UniqueConstraint("source", "store_item_id", name="uq_watched_source_item"),
        Index("ix_watched_source_active", "source", "is_active"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    source: Mapped[str] = mapped_column(String(32), index=True)
    store_item_id: Mapped[str] = mapped_column(String(300))
    name: Mapped[str] = mapped_column(String(500))
    listing_id: Mapped[str | None] = mapped_column(
        ForeignKey("store_listings.id"), nullable=True, index=True
    )
    added_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, index=True)


class TargetedWatchEntry(Base):
    """定向监控版块：运营名单里的一条软件（独立于 watch_rules 通知订阅和
    watched_items 手工表——活跃绑定会直接加入快速复查，把运营关心的软件钉在目录上，
    供开放 API 按名单吐版本更新）。同一软件的多种写法（谷歌浏览器 /
    谷歌浏览器Google Chrome / WinRAR官方版免费版）按 canonical 归一形合并为
    一个条目，其余原始写法存 aliases_json。"""

    __tablename__ = "targeted_watch_entries"
    __table_args__ = (
        UniqueConstraint("workspace_id", "canonical_name", name="uq_targeted_entry_ws_canonical"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(500))
    canonical_name: Mapped[str] = mapped_column(String(500))
    aliases_json: Mapped[list[str]] = mapped_column(JSON, default=list)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class TargetedWatchMatch(Base):
    """定向名单条目 → 商店条目的绑定（导入时按 watchlist 精确优先阶梯匹配；
    跨来源同名软件各绑一条，任一来源更新都算该软件更新）。listing 删除时
    绑定级联消失，名单条目本身保留待重配。"""

    __tablename__ = "targeted_watch_matches"
    __table_args__ = (
        UniqueConstraint("entry_id", "listing_id", name="uq_targeted_match_entry_listing"),
        Index("ix_targeted_match_listing", "listing_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    entry_id: Mapped[str] = mapped_column(
        ForeignKey("targeted_watch_entries.id", ondelete="CASCADE"), index=True
    )
    listing_id: Mapped[str] = mapped_column(
        ForeignKey("store_listings.id", ondelete="CASCADE"), index=True
    )
    source: Mapped[str] = mapped_column(String(32))
    store_item_id: Mapped[str] = mapped_column(String(300))
    listing_name: Mapped[str] = mapped_column(String(500))
    match_type: Mapped[str] = mapped_column(String(16), default="exact")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class SourceState(Base):
    __tablename__ = "source_states"
    __table_args__ = (
        Index("ix_source_health_status", "health_status"),
        Index("ix_source_health_probe_due", "health_status", "next_probe_at"),
        Index("ix_source_health_cooldown", "cooldown_until"),
    )

    source: Mapped[str] = mapped_column(String(32), primary_key=True)
    baseline_completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_run_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    lease_owner: Mapped[str | None] = mapped_column(String(120), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    consecutive_failures: Mapped[int] = mapped_column(Integer, default=0)

    health_status: Mapped[SourceHealthStatus] = mapped_column(
        Enum(SourceHealthStatus), default=SourceHealthStatus.UNKNOWN, index=True
    )
    status_changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_probe_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    last_probe_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_failure_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_http_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_latency_ms: Mapped[float | None] = mapped_column(Float, nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    http_available: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    parser_available: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    robots_allowed: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    last_probe_records: Mapped[int] = mapped_column(Integer, default=0)
    health_score: Mapped[float] = mapped_column(Float, default=100.0)

    cooldown_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cooldown_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    cooldown_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
    retry_after_raw: Mapped[str | None] = mapped_column(String(200), nullable=True)
    consecutive_rate_limits: Mapped[int] = mapped_column(Integer, default=0)
    consecutive_successes: Mapped[int] = mapped_column(Integer, default=0)
    half_open_remaining: Mapped[int] = mapped_column(Integer, default=0)
    recovery_stage: Mapped[int] = mapped_column(Integer, default=0)

    base_rpm_limit: Mapped[float] = mapped_column(Float, default=4.0)
    current_rpm_limit: Mapped[float] = mapped_column(Float, default=4.0)
    base_concurrency: Mapped[int] = mapped_column(Integer, default=1)
    current_concurrency: Mapped[int] = mapped_column(Integer, default=1)
    policy_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    manually_overridden: Mapped[bool] = mapped_column(Boolean, default=False)

    next_probe_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    probe_lease_owner: Mapped[str | None] = mapped_column(String(120), nullable=True)
    probe_lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_transition_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class SourceExclusion(Base):
    """Collector filter list: (source, store_item_id) pairs that must never be
    ingested again (e.g. entries deleted as permanently delisted). Collectors
    drop matching items before upsert, so they cannot re-enter the catalog."""

    __tablename__ = "source_exclusions"
    __table_args__ = (UniqueConstraint("source", "store_item_id", name="uq_source_exclusion"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    source: Mapped[str] = mapped_column(String(32), index=True)
    # 与同族 store_listings / watched_items 的 store_item_id（String(300)）对齐：
    # 这里存的是门店原始 id，宽度必须容得下所有来源。
    store_item_id: Mapped[str] = mapped_column(String(300))
    reason: Mapped[str | None] = mapped_column(String(300), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class SourceHealthSample(Base):
    __tablename__ = "source_health_samples"
    __table_args__ = (
        Index("ix_source_health_sample_source_created", "source", "created_at"),
        Index("ix_source_health_sample_success_created", "success", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    source: Mapped[str] = mapped_column(ForeignKey("source_states.source", ondelete="CASCADE"), index=True)
    probe_type: Mapped[SourceProbeType] = mapped_column(Enum(SourceProbeType), index=True)
    health_status: Mapped[SourceHealthStatus] = mapped_column(Enum(SourceHealthStatus), index=True)
    success: Mapped[bool] = mapped_column(Boolean, index=True)
    http_available: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    parser_available: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    http_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    latency_ms: Mapped[float | None] = mapped_column(Float, nullable=True)
    parsed_records: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class SourceHealthEvent(Base):
    __tablename__ = "source_health_events"
    __table_args__ = (Index("ix_source_health_event_source_created", "source", "created_at"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    source: Mapped[str] = mapped_column(ForeignKey("source_states.source", ondelete="CASCADE"), index=True)
    old_status: Mapped[SourceHealthStatus | None] = mapped_column(Enum(SourceHealthStatus), nullable=True)
    new_status: Mapped[SourceHealthStatus] = mapped_column(Enum(SourceHealthStatus), index=True)
    reason: Mapped[str] = mapped_column(String(500))
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class NotificationChannel(Base):
    __tablename__ = "notification_channels"
    __table_args__ = (
        UniqueConstraint("workspace_id", "name", name="uq_channel_workspace_name"),
        # 设计文档 §10 的显式索引名（不用 index=True 的默认命名，保证
        # create_all 与迁移 0019 产出同一个索引，schema-parity 才零漂移）。
        Index("ix_notification_channels_created_by_key", "created_by_api_key_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(160))
    channel_type: Mapped[ChannelType] = mapped_column(Enum(ChannelType), index=True)
    is_enabled: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    config_encrypted: Mapped[str] = mapped_column(Text)
    last_test_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_test_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)
    # Set when the channel was created through the open-API subscription
    # surface: internal panel edits/deletes must refuse these rows (409) so an
    # operator cannot silently cut an external delivery pipeline; revoking the
    # owning key with --drop-subscriptions disables them instead.
    created_by_api_key_id: Mapped[str | None] = mapped_column(
        ForeignKey("api_keys.id", ondelete="SET NULL"), nullable=True
    )

    workspace: Mapped[Workspace] = relationship(back_populates="channels")


class WatchRule(Base):
    __tablename__ = "watch_rules"
    __table_args__ = (
        UniqueConstraint("workspace_id", "name", name="uq_rule_workspace_name"),
        # 同 NotificationChannel：显式设计文档索引名，保持 create_all 与
        # 迁移 0019 一致。
        Index("ix_watch_rules_created_by_key", "created_by_api_key_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(160))
    is_enabled: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    event_types: Mapped[list[str]] = mapped_column(JSON, default=list)
    sources: Mapped[list[str]] = mapped_column(JSON, default=list)
    keywords: Mapped[list[str]] = mapped_column(JSON, default=list)
    categories: Mapped[list[str]] = mapped_column(JSON, default=list)
    channel_ids: Mapped[list[str]] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)
    # Subscription provenance, paired with NotificationChannel.created_by_api_key_id.
    created_by_api_key_id: Mapped[str | None] = mapped_column(
        ForeignKey("api_keys.id", ondelete="SET NULL"), nullable=True
    )

    workspace: Mapped[Workspace] = relationship(back_populates="rules")


class NotificationOutbox(Base):
    __tablename__ = "notification_outbox"
    __table_args__ = (
        UniqueConstraint("event_id", "workspace_id", "channel_key", name="uq_notification_event_target"),
        Index("ix_notification_due", "status", "next_attempt_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    event_id: Mapped[str | None] = mapped_column(ForeignKey("discovery_events.id"), nullable=True, index=True)
    workspace_id: Mapped[str | None] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=True, index=True)
    channel_id: Mapped[str | None] = mapped_column(ForeignKey("notification_channels.id", ondelete="SET NULL"), nullable=True, index=True)
    channel_key: Mapped[str] = mapped_column(String(120), index=True)
    channel: Mapped[str] = mapped_column(String(32), index=True)
    status: Mapped[NotificationStatus] = mapped_column(
        Enum(NotificationStatus), default=NotificationStatus.PENDING, index=True
    )
    attempt_count: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    response_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    payload_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)

    event: Mapped[DiscoveryEvent | None] = relationship()
    notification_channel: Mapped[NotificationChannel | None] = relationship()


class NotificationHiddenRecord(Base):
    """Workspace-local presentation state for shared or private outbox rows."""
    __tablename__ = "notification_hidden_records"

    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"), primary_key=True)
    notification_id: Mapped[str] = mapped_column(ForeignKey("notification_outbox.id", ondelete="CASCADE"), primary_key=True)
    hidden_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class SoftwareLibraryItem(Base):
    __tablename__ = "software_library_items"
    __table_args__ = (
        Index("ix_library_workspace_next", "workspace_id", "is_enabled", "next_check_at"),
        Index("ix_library_workspace_name", "workspace_id", "normalized_name"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"), index=True)
    software_id: Mapped[str | None] = mapped_column(ForeignKey("software_entities.id", ondelete="SET NULL"), nullable=True, index=True)
    name: Mapped[str] = mapped_column(String(500), index=True)
    normalized_name: Mapped[str] = mapped_column(String(500), index=True)
    publisher: Mapped[str | None] = mapped_column(String(500), nullable=True, index=True)
    aliases: Mapped[list[str]] = mapped_column(JSON, default=list)
    tags: Mapped[list[str]] = mapped_column(JSON, default=list)
    official_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    source_type: Mapped[MonitorSourceType] = mapped_column(Enum(MonitorSourceType), default=MonitorSourceType.AUTO, index=True)
    source_ref: Mapped[str | None] = mapped_column(Text, nullable=True)
    source_config: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    current_version: Mapped[str | None] = mapped_column(String(200), nullable=True)
    normalized_version: Mapped[str | None] = mapped_column(String(200), nullable=True, index=True)
    version_channel: Mapped[str] = mapped_column(String(40), default="stable", index=True)
    confidence: Mapped[float] = mapped_column(Float, default=0.0)
    evidence_count: Mapped[int] = mapped_column(Integer, default=0)
    check_interval_minutes: Mapped[int] = mapped_column(Integer, default=360)
    priority: Mapped[int] = mapped_column(Integer, default=50, index=True)
    status: Mapped[LibraryItemStatus] = mapped_column(Enum(LibraryItemStatus), default=LibraryItemStatus.ACTIVE, index=True)
    is_enabled: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    notify_on_update: Mapped[bool] = mapped_column(Boolean, default=True)
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    next_check_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    consecutive_failures: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    check_lease_owner: Mapped[str | None] = mapped_column(String(80), nullable=True, index=True)
    check_lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_by_user_id: Mapped[str | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class ImportBatch(Base):
    __tablename__ = "import_batches"
    __table_args__ = (Index("ix_import_workspace_created", "workspace_id", "created_at"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"), index=True)
    filename: Mapped[str] = mapped_column(String(500))
    storage_path: Mapped[str] = mapped_column(Text)
    sha256: Mapped[str] = mapped_column(String(64), index=True)
    status: Mapped[ImportStatus] = mapped_column(Enum(ImportStatus), default=ImportStatus.QUEUED, index=True)
    hidden_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    total_rows: Mapped[int] = mapped_column(Integer, default=0)
    valid_rows: Mapped[int] = mapped_column(Integer, default=0)
    imported_rows: Mapped[int] = mapped_column(Integer, default=0)
    updated_rows: Mapped[int] = mapped_column(Integer, default=0)
    skipped_rows: Mapped[int] = mapped_column(Integer, default=0)
    error_rows: Mapped[int] = mapped_column(Integer, default=0)
    errors_json: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    options_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_by_user_id: Mapped[str | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class TaskRecord(Base):
    __tablename__ = "task_records"
    __table_args__ = (
        UniqueConstraint("dedupe_key", name="uq_task_dedupe_key"),
        Index("ix_task_dispatch", "status", "not_before", "priority"),
        Index("ix_task_workspace_created", "workspace_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    workspace_id: Mapped[str | None] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=True, index=True)
    task_type: Mapped[str] = mapped_column(String(120), index=True)
    subject: Mapped[str] = mapped_column(String(160), index=True)
    dedupe_key: Mapped[str] = mapped_column(String(300))
    payload_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    result_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    status: Mapped[TaskStatus] = mapped_column(Enum(TaskStatus), default=TaskStatus.QUEUED, index=True)
    hidden_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    priority: Mapped[int] = mapped_column(Integer, default=50, index=True)
    attempt_count: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, default=8)
    not_before: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    lease_owner: Mapped[str | None] = mapped_column(String(160), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    dispatched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class MonitoringCheck(Base):
    __tablename__ = "monitoring_checks"
    __table_args__ = (Index("ix_check_item_created", "library_item_id", "created_at"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"), index=True)
    library_item_id: Mapped[str] = mapped_column(ForeignKey("software_library_items.id", ondelete="CASCADE"), index=True)
    task_id: Mapped[str | None] = mapped_column(ForeignKey("task_records.id", ondelete="SET NULL"), nullable=True, index=True)
    trigger: Mapped[CheckTrigger] = mapped_column(Enum(CheckTrigger), default=CheckTrigger.SCHEDULED, index=True)
    status: Mapped[TaskStatus] = mapped_column(Enum(TaskStatus), default=TaskStatus.RUNNING, index=True)
    old_version: Mapped[str | None] = mapped_column(String(200), nullable=True)
    selected_version: Mapped[str | None] = mapped_column(String(200), nullable=True)
    changed: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    confidence: Mapped[float] = mapped_column(Float, default=0.0)
    algorithm_version: Mapped[str] = mapped_column(String(80), default="evidence-fusion-v1")
    evidence_summary: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Update ledger acknowledgement: when the owner confirms they handled an
    # applied update, the timestamp is recorded here.
    acknowledged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    acknowledged_by: Mapped[str | None] = mapped_column(String(160), nullable=True)


class VersionObservation(Base):
    __tablename__ = "version_observations"
    __table_args__ = (
        Index("ix_observation_item_fetched", "library_item_id", "fetched_at"),
        Index("ix_observation_version", "normalized_version", "source_type"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"), index=True)
    library_item_id: Mapped[str] = mapped_column(ForeignKey("software_library_items.id", ondelete="CASCADE"), index=True)
    check_id: Mapped[str] = mapped_column(ForeignKey("monitoring_checks.id", ondelete="CASCADE"), index=True)
    source_type: Mapped[str] = mapped_column(String(80), index=True)
    source_name: Mapped[str] = mapped_column(String(200))
    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    observed_version: Mapped[str] = mapped_column(String(200))
    normalized_version: Mapped[str] = mapped_column(String(200), index=True)
    channel: Mapped[str] = mapped_column(String(40), default="stable", index=True)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    source_trust: Mapped[float] = mapped_column(Float, default=0.0)
    identity_score: Mapped[float] = mapped_column(Float, default=0.0)
    freshness_score: Mapped[float] = mapped_column(Float, default=0.0)
    consensus_score: Mapped[float] = mapped_column(Float, default=0.0)
    final_score: Mapped[float] = mapped_column(Float, default=0.0, index=True)
    is_selected: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    evidence_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    content_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)


class MonitorEvent(Base):
    __tablename__ = "monitor_events"
    __table_args__ = (Index("ix_monitor_event_workspace_created", "workspace_id", "created_at"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"), index=True)
    library_item_id: Mapped[str] = mapped_column(ForeignKey("software_library_items.id", ondelete="CASCADE"), index=True)
    check_id: Mapped[str] = mapped_column(ForeignKey("monitoring_checks.id", ondelete="CASCADE"), index=True)
    event_type: Mapped[str] = mapped_column(String(80), default="library_version_changed", index=True)
    old_version: Mapped[str | None] = mapped_column(String(200), nullable=True)
    new_version: Mapped[str] = mapped_column(String(200))
    confidence: Mapped[float] = mapped_column(Float, default=0.0)
    payload_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class SearchRequest(Base):
    __tablename__ = "search_requests"
    __table_args__ = (Index("ix_search_workspace_created", "workspace_id", "created_at"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"), index=True)
    query: Mapped[str] = mapped_column(String(500), index=True)
    publisher: Mapped[str | None] = mapped_column(String(500), nullable=True)
    official_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    source_type: Mapped[MonitorSourceType] = mapped_column(Enum(MonitorSourceType), default=MonitorSourceType.AUTO)
    source_ref: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[TaskStatus] = mapped_column(Enum(TaskStatus), default=TaskStatus.QUEUED, index=True)
    result_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by_user_id: Mapped[str | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class UpdateReviewCase(Base):
    __tablename__ = "update_review_cases"
    __table_args__ = (
        Index("ix_review_workspace_status_created", "workspace_id", "status", "created_at"),
        Index("ix_review_item_created", "library_item_id", "created_at"),
        UniqueConstraint("check_id", name="uq_review_check"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"), index=True)
    library_item_id: Mapped[str] = mapped_column(ForeignKey("software_library_items.id", ondelete="CASCADE"), index=True)
    check_id: Mapped[str] = mapped_column(ForeignKey("monitoring_checks.id", ondelete="CASCADE"), index=True)
    status: Mapped[ReviewStatus] = mapped_column(Enum(ReviewStatus), default=ReviewStatus.PENDING, index=True)
    hidden_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    severity: Mapped[ReviewSeverity] = mapped_column(Enum(ReviewSeverity), default=ReviewSeverity.MEDIUM, index=True)
    risk_score: Mapped[float] = mapped_column(Float, default=0.0, index=True)
    current_version: Mapped[str | None] = mapped_column(String(200), nullable=True)
    proposed_version: Mapped[str] = mapped_column(String(200))
    confidence: Mapped[float] = mapped_column(Float, default=0.0)
    selected_source_type: Mapped[str | None] = mapped_column(String(80), nullable=True)
    selected_source_name: Mapped[str | None] = mapped_column(String(300), nullable=True)
    selected_source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    reasons_json: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    evidence_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    resolution_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    decided_by_user_id: Mapped[str | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)


class ArtifactVerification(Base):
    __tablename__ = "artifact_verifications"
    __table_args__ = (
        Index("ix_artifact_workspace_created", "workspace_id", "created_at"),
        Index("ix_artifact_status_created", "status", "created_at"),
        UniqueConstraint("workspace_id", "url", "expected_sha256", name="uq_artifact_target_digest"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"), index=True)
    library_item_id: Mapped[str | None] = mapped_column(ForeignKey("software_library_items.id", ondelete="SET NULL"), nullable=True, index=True)
    review_case_id: Mapped[str | None] = mapped_column(ForeignKey("update_review_cases.id", ondelete="SET NULL"), nullable=True, index=True)
    task_id: Mapped[str | None] = mapped_column(ForeignKey("task_records.id", ondelete="SET NULL"), nullable=True, index=True)
    url: Mapped[str] = mapped_column(Text)
    filename: Mapped[str | None] = mapped_column(String(500), nullable=True)
    expected_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    sha256: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    size_bytes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    content_type: Mapped[str | None] = mapped_column(String(200), nullable=True)
    status: Mapped[ArtifactStatus] = mapped_column(Enum(ArtifactStatus), default=ArtifactStatus.QUEUED, index=True)
    hidden_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    signature_status: Mapped[str | None] = mapped_column(String(80), nullable=True, index=True)
    signer_subject: Mapped[str | None] = mapped_column(String(500), nullable=True, index=True)
    certificate_thumbprint: Mapped[str | None] = mapped_column(String(128), nullable=True)
    file_version: Mapped[str | None] = mapped_column(String(200), nullable=True)
    product_name: Mapped[str | None] = mapped_column(String(500), nullable=True)
    publisher_match: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_by_user_id: Mapped[str | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class EmailReportSettings(Base):
    """Periodic Excel digest settings (one row per workspace), fully managed
    from the dashboard: SMTP credentials are stored encrypted, and the row
    also carries the last-run state so the report worker can be idempotent."""

    __tablename__ = "email_report_settings"
    __table_args__ = (UniqueConstraint("workspace_id", name="uq_email_report_workspace"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"), index=True)
    is_enabled: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    smtp_host: Mapped[str] = mapped_column(String(200), default="smtp.qiye.aliyun.com")
    smtp_port: Mapped[int] = mapped_column(Integer, default=465)
    smtp_use_ssl: Mapped[bool] = mapped_column(Boolean, default=True)
    smtp_username: Mapped[str] = mapped_column(String(320), default="")
    smtp_password_encrypted: Mapped[str] = mapped_column(Text, default="")
    sender: Mapped[str] = mapped_column(String(500), default="")
    recipients: Mapped[list[str]] = mapped_column(JSON, default=list)
    interval_hours: Mapped[int] = mapped_column(Integer, default=48)
    archive_days: Mapped[int] = mapped_column(Integer, default=30)
    subject_prefix: Mapped[str] = mapped_column(String(200), default="[PC软件雷达]")
    # Runtime state for the scheduled digest worker.
    last_report_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_report_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    last_report_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_report_new_count: Mapped[int] = mapped_column(Integer, default=0)
    last_report_version_count: Mapped[int] = mapped_column(Integer, default=0)
    last_report_disappeared_count: Mapped[int] = mapped_column(Integer, default=0)
    last_report_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    consecutive_failures: Mapped[int] = mapped_column(Integer, default=0)
    # Backoff gate for failed digests: earliest time the worker may retry.
    # NULL means "no backoff" (legacy rows, first run, and after a successful
    # send); the worker's claim clears it so a stale claim is not stuck on an
    # outdated backoff.
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class EmailReportLog(Base):
    """Send history of the periodic Excel digest for full traceability."""

    __tablename__ = "email_report_logs"
    __table_args__ = (Index("ix_report_log_workspace_created", "workspace_id", "created_at"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"), index=True)
    status: Mapped[str] = mapped_column(String(32), default="sent", index=True)
    hidden_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    window_start: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    window_end: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    new_count: Mapped[int] = mapped_column(Integer, default=0)
    version_count: Mapped[int] = mapped_column(Integer, default=0)
    disappeared_count: Mapped[int] = mapped_column(Integer, default=0)
    major_count: Mapped[int] = mapped_column(Integer, default=0)
    recipients: Mapped[list[str]] = mapped_column(JSON, default=list)
    storage_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class LoginAttempt(Base):
    """Shared (DB-backed) login failure ledger so rate limiting works across
    multiple API workers, unlike an in-process dict."""

    __tablename__ = "login_attempts"
    __table_args__ = (Index("ix_login_attempt_key_created", "client_ip", "email", "created_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    client_ip: Mapped[str] = mapped_column(String(64), index=True)
    email: Mapped[str] = mapped_column(String(300))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class SoftwareHeatSettings(Base):
    """Software heat (Baidu Fengchao keyword PV) feature settings, one row per
    workspace, fully managed from the dashboard. Baidu credentials are stored
    encrypted; the row also carries runtime state (last run, auth-expiry
    notification ledger) so the query worker is idempotent."""

    __tablename__ = "software_heat_settings"
    __table_args__ = (UniqueConstraint("workspace_id", name="uq_heat_settings_workspace"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"), index=True)
    # Master switch for the whole feature (requirement: 支持在系统配置关闭和开启).
    is_enabled: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    # Full-run cadence; 12h = twice a day.
    interval_hours: Mapped[int] = mapped_column(Integer, default=12)
    # Baidu marketing platform credentials (凤巢 keyword PV API).
    cookie_encrypted: Mapped[str] = mapped_column(Text, default="")
    user_id_encrypted: Mapped[str] = mapped_column(Text, default="")
    token_encrypted: Mapped[str] = mapped_column(Text, default="")
    batch_size: Mapped[int] = mapped_column(Integer, default=1000)
    concurrency: Mapped[int] = mapped_column(Integer, default=3)
    delay_seconds: Mapped[float] = mapped_column(Float, default=1.5)
    retention_days: Mapped[int] = mapped_column(Integer, default=30)
    # Run state for the background worker.
    running: Mapped[bool] = mapped_column(Boolean, default=False)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_run_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    last_run_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_run_total: Mapped[int] = mapped_column(Integer, default=0)
    last_run_with_data: Mapped[int] = mapped_column(Integer, default=0)
    last_run_zero: Mapped[int] = mapped_column(Integer, default=0)
    consecutive_failures: Mapped[int] = mapped_column(Integer, default=0)
    # Auth-expiry alert ledger: dedupe = one notification per cooldown window.
    last_expiry_notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class SoftwareHeatRun(Base):
    """One full keyword-PV sweep: run metadata + status used by the UI and the
    "re-pull the full software list every run" guarantee (never a checkpoint)."""

    __tablename__ = "software_heat_runs"
    __table_args__ = (Index("ix_heat_run_workspace_started", "workspace_id", "started_at"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"), index=True)
    status: Mapped[str] = mapped_column(String(32), default="running", index=True)  # running/succeeded/auth_failed/failed
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    total_keywords: Mapped[int] = mapped_column(Integer, default=0)
    with_data: Mapped[int] = mapped_column(Integer, default=0)
    zero: Mapped[int] = mapped_column(Integer, default=0)
    error_count: Mapped[int] = mapped_column(Integer, default=0)
    message: Mapped[str | None] = mapped_column(Text, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)


class SoftwareHeatSnapshot(Base):
    """Per-software PV per sweep: the time-series row powering ranking,
    trend comparisons and the top-500 list."""

    __tablename__ = "software_heat_snapshots"
    __table_args__ = (
        Index("ix_heat_snap_software_created", "software_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("software_heat_runs.id", ondelete="CASCADE"), index=True)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"), index=True)
    # 刻意不加 FK（决策记录）：快照是必须独立于实体生命周期存活的历史时间序列，
    # 实体改名/合并/删除都不能断链；写入侧允许 "" 哨兵（software_heat.py 的
    # sid_by_name.get(kw, "")），且历史悬挂 id 会让 PG 的 ADD CONSTRAINT 直接
    # 失败。完整性由写入时的实时实体查询保证，由 scripts/check_heat_orphans.py
    # 只读巡检兜底。
    software_id: Mapped[str] = mapped_column(String(36), index=True)
    keyword: Mapped[str] = mapped_column(String(300))
    monthly_pv: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(16), default="ok", index=True)  # ok / zero / failed
    batch_no: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class SourceRequestBudget(Base):
    """Committed before sending; shared across processes and request lanes."""
    __tablename__ = "source_request_budgets"
    source: Mapped[str] = mapped_column(String(64), primary_key=True)
    day_key: Mapped[str] = mapped_column(String(10), default="", nullable=False)
    used: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    next_request_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cooldown_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
