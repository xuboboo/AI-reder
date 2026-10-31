from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field, computed_field, field_validator

from app.models import (
    ChannelType,
    CrawlStatus,
    EventType,
    NotificationStatus,
    SourceHealthStatus,
    SourceProbeType,
    UserRole,
    VerificationStatus,
)


class ORMModel(BaseModel):
    model_config = ConfigDict(from_attributes=True)


# Mirrors app.collectors.qihoo360.APPID_RE: numeric sids of any length get a
# detail page candidate; dead links are verified and cleared by maintenance.
_APPID_RE = re.compile(r"(?:[0-9a-f]{32}|\d+)")


class LoginIn(BaseModel):
    email: EmailStr
    password: str = Field(min_length=8, max_length=200)


class ChangePasswordIn(BaseModel):
    current_password: str = Field(min_length=8, max_length=200)
    new_password: str = Field(min_length=10, max_length=200)


class UserOut(ORMModel):
    id: str
    workspace_id: str
    email: str
    display_name: str
    role: UserRole
    is_active: bool
    created_at: datetime
    last_login_at: datetime | None


class WorkspaceOut(ORMModel):
    id: str
    name: str
    slug: str
    is_active: bool
    created_at: datetime


class MeOut(BaseModel):
    user: UserOut
    workspace: WorkspaceOut
    csrf_token: str


class CrawlRunOut(ORMModel):
    id: str
    source: str
    status: CrawlStatus
    started_at: datetime
    finished_at: datetime | None
    fetched_count: int
    new_count: int
    changed_count: int
    error_count: int
    message: str | None
    metadata_json: dict[str, Any]


class SoftwareOut(ORMModel):
    id: str
    canonical_name: str
    publisher: str | None
    verification_status: VerificationStatus
    confidence: float
    first_seen_at: datetime
    last_seen_at: datetime


class HuajunMappingOut(BaseModel):
    huajun_id: str
    huajun_name: str
    page_type: str


class ListingOut(ORMModel):
    huajun_mappings: list[HuajunMappingOut] = Field(default_factory=list)
    id: str
    software_id: str | None
    source: str
    store_item_id: str
    name: str
    normalized_name: str | None
    publisher_claimed: str | None
    version_claimed: str | None
    category: str | None
    license_type: str | None
    store_date: datetime | None
    detail_url: str | None
    download_reference: str | None
    icon_url: str | None
    os_claimed: str | None
    description: str | None
    first_seen_at: datetime
    last_seen_at: datetime
    detail_verified_at: datetime | None
    is_active: bool
    raw_metadata: dict[str, Any]

    @computed_field  # type: ignore[prop-decorator]
    @property
    def detail_url_state(self) -> Literal["live", "dead", "placeholder"]:
        # live = public detail page present; dead = detail page existed but was
        # verified 404 (likely delisted); placeholder = featured-slot sids that
        # never had a public detail page.
        if self.detail_url:
            return "live"
        if self.store_item_id and _APPID_RE.fullmatch(self.store_item_id):
            return "dead"
        return "placeholder"

    @field_validator("icon_url")
    @classmethod
    def pin_icon_https(cls, value: str | None) -> str | None:
        # Store feeds occasionally return icon URLs with leading whitespace,
        # protocol-relative (//cdn…) or plain http:// prefixes; the strict
        # img-src CSP (self, data:, https:) blocks all of them, so strip and
        # pin to https at the API boundary (survives even stale cached JS).
        if not value:
            return value
        value = value.strip()
        if value.startswith("//"):
            return "https://" + value[2:]
        if value.startswith("http://"):
            return "https://" + value[len("http://"):]
        return value


class EventOut(ORMModel):
    manual_import_id: str | None = None
    id: str
    event_type: EventType
    old_version: str | None
    new_version: str | None
    changed_fields: list[str]
    created_at: datetime
    listing: ListingOut


class SourceStateOut(ORMModel):
    source: str
    baseline_completed_at: datetime | None
    last_success_at: datetime | None
    last_run_id: str | None
    consecutive_failures: int
    health_status: SourceHealthStatus
    status_changed_at: datetime
    last_probe_at: datetime | None
    last_probe_success_at: datetime | None
    last_failure_at: datetime | None
    last_http_status: int | None
    last_latency_ms: float | None
    last_error: str | None
    http_available: bool | None
    parser_available: bool | None
    robots_allowed: bool | None
    last_probe_records: int
    health_score: float
    cooldown_started_at: datetime | None
    cooldown_until: datetime | None
    cooldown_reason: str | None
    retry_after_raw: str | None
    consecutive_rate_limits: int
    consecutive_successes: int
    half_open_remaining: int
    recovery_stage: int
    base_rpm_limit: float
    current_rpm_limit: float
    base_concurrency: int
    current_concurrency: int
    policy_json: dict[str, Any]
    manually_overridden: bool
    next_probe_at: datetime | None
    last_transition_reason: str | None
    created_at: datetime
    updated_at: datetime


class SourceHealthSampleOut(ORMModel):
    id: str
    source: str
    probe_type: SourceProbeType
    health_status: SourceHealthStatus
    success: bool
    http_available: bool | None
    parser_available: bool | None
    http_status: int | None
    latency_ms: float | None
    parsed_records: int
    error: str | None
    metadata_json: dict[str, Any]
    created_at: datetime


class SourceHealthEventOut(ORMModel):
    id: str
    source: str
    old_status: SourceHealthStatus | None
    new_status: SourceHealthStatus
    reason: str
    metadata_json: dict[str, Any]
    created_at: datetime


class SourceCooldownIn(BaseModel):
    minutes: int = Field(default=60, ge=1, le=43200)
    reason: str = Field(default="管理员手动冷却", min_length=1, max_length=500)


class SourceModeIn(BaseModel):
    reason: str = Field(default="管理员操作", min_length=1, max_length=500)


class SourcePolicyUpdate(BaseModel):
    base_rpm_limit: float | None = Field(default=None, ge=0.1, le=600)
    base_concurrency: int | None = Field(default=None, ge=1, le=100)
    failure_threshold: int | None = Field(default=None, ge=1, le=20)
    success_threshold: int | None = Field(default=None, ge=1, le=20)
    max_cooldown_seconds: int | None = Field(default=None, ge=60, le=604800)


class NotificationOut(ORMModel):
    id: str
    event_id: str | None
    workspace_id: str | None
    channel_id: str | None
    channel: str
    channel_key: str
    status: NotificationStatus
    attempt_count: int
    next_attempt_at: datetime
    created_at: datetime
    sent_at: datetime | None
    last_error: str | None
    response_code: int | None
    payload_json: dict[str, Any]
    is_hidden: bool = False
    can_retry: bool = False


class DashboardStats(BaseModel):
    total_software: int
    total_listings: int
    new_today: int
    updates_today: int
    events_7d: int
    notifications_pending: int
    notification_success_rate: float
    active_sources: int
    source_total: int
    trend: list[dict[str, Any]]
    source_breakdown: list[dict[str, Any]]
    top_categories: list[dict[str, Any]]


class NotificationChannelCreate(BaseModel):
    name: str = Field(min_length=1, max_length=160)
    channel_type: ChannelType
    is_enabled: bool = True
    config: dict[str, Any]

    @field_validator("name")
    @classmethod
    def valid_name(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("名称不能为空")
        return value.strip()


class NotificationChannelUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=160)
    is_enabled: bool | None = None
    config: dict[str, Any] | None = None

    @field_validator("name")
    @classmethod
    def valid_name(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("名称不能为空")
        return value.strip() if value is not None else None


class NotificationChannelOut(ORMModel):
    id: str
    workspace_id: str
    name: str
    channel_type: ChannelType
    is_enabled: bool
    created_by_api_key_id: str | None = None
    last_test_at: datetime | None
    last_test_status: str | None
    last_error: str | None
    created_at: datetime
    updated_at: datetime
    config_hint: dict[str, Any] = Field(default_factory=dict)


class WatchRuleCreate(BaseModel):
    name: str = Field(min_length=1, max_length=160)
    is_enabled: bool = True
    event_types: list[str] = Field(default_factory=list)
    sources: list[str] = Field(default_factory=list)
    keywords: list[str] = Field(default_factory=list)
    categories: list[str] = Field(default_factory=list)
    channel_ids: list[str] = Field(default_factory=list)

    @field_validator("name")
    @classmethod
    def valid_name(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("名称不能为空")
        return value.strip()


class WatchRuleUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=160)
    is_enabled: bool | None = None
    event_types: list[str] | None = None
    sources: list[str] | None = None
    keywords: list[str] | None = None
    categories: list[str] | None = None
    channel_ids: list[str] | None = None

    @field_validator("name", "is_enabled", "event_types", "sources", "keywords", "categories", "channel_ids", mode="before")
    @classmethod
    def required_patch_values(cls, value):
        if value is None:
            raise ValueError("字段不能为 null；不修改时请省略字段")
        return value

    @field_validator("name")
    @classmethod
    def valid_name(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("名称不能为空")
        return value.strip()


class WatchRuleOut(ORMModel):
    id: str
    workspace_id: str
    created_by_api_key_id: str | None = None
    name: str
    is_enabled: bool
    event_types: list[str]
    sources: list[str]
    keywords: list[str]
    categories: list[str]
    channel_ids: list[str]
    created_at: datetime
    updated_at: datetime


class EmailReportSettingsUpdate(BaseModel):
    is_enabled: bool | None = None
    smtp_host: str | None = Field(default=None, min_length=1, max_length=200)
    smtp_port: int | None = Field(default=None, ge=1, le=65535)
    smtp_use_ssl: bool | None = None
    smtp_username: str | None = Field(default=None, min_length=1, max_length=320)
    # Only set when the operator supplies a new one; absent/empty keeps the old.
    smtp_password: str | None = Field(default=None, max_length=500)
    sender: str | None = Field(default=None, max_length=500)
    recipients: list[str] | None = Field(default=None, max_length=50)
    interval_hours: int | None = Field(default=None, ge=1, le=720)
    archive_days: int | None = Field(default=None, ge=0, le=3650)
    subject_prefix: str | None = Field(default=None, min_length=1, max_length=200)

    @field_validator("is_enabled", "smtp_host", "smtp_port", "smtp_use_ssl", "smtp_username", "sender", "recipients", "interval_hours", "archive_days", "subject_prefix", mode="before")
    @classmethod
    def required_patch_values(cls, value):
        if value is None:
            raise ValueError("字段不能为 null；不修改时请省略字段")
        return value


class EmailReportSettingsOut(ORMModel):
    id: str
    is_enabled: bool
    smtp_host: str
    smtp_port: int
    smtp_use_ssl: bool
    smtp_username: str
    smtp_password_masked: str = ""
    sender: str
    recipients: list[str]
    interval_hours: int
    archive_days: int
    subject_prefix: str
    last_report_at: datetime | None
    last_report_status: str | None
    last_report_error: str | None
    last_report_new_count: int
    last_report_version_count: int
    last_report_disappeared_count: int
    last_report_path: str | None
    consecutive_failures: int
    next_report_at: datetime | None = None


class EmailReportSendNow(BaseModel):
    window_hours: float | None = Field(default=None, ge=1, le=720)


class EmailReportLogOut(ORMModel):
    id: str
    status: str
    window_start: datetime
    window_end: datetime
    new_count: int
    version_count: int
    disappeared_count: int
    major_count: int
    recipients: list[str]
    storage_path: str | None
    error: str | None
    created_at: datetime
    hidden_at: datetime | None = None


class TeamUserCreate(BaseModel):
    email: EmailStr
    display_name: str = Field(min_length=1, max_length=160)
    password: str = Field(min_length=10, max_length=200)
    role: UserRole = UserRole.VIEWER


class TeamUserUpdate(BaseModel):
    display_name: str | None = Field(default=None, min_length=1, max_length=160)
    role: UserRole | None = None
    is_active: bool | None = None
    password: str | None = Field(default=None, min_length=10, max_length=200)


class ApiKeyCreate(BaseModel):
    name: str = Field(min_length=1, max_length=160)
    description: str | None = Field(default=None, max_length=500)
    rate_limit_per_hour: int | None = Field(default=None, ge=1, le=1000000)
    expires_in_days: int | None = Field(default=None, ge=1, le=3650)
    # "full" keys act as their creator on every internal endpoint (legacy
    # behaviour); "catalog:read" keys are limited to the public read-only
    # data API (/api/v1/open/*) and rejected everywhere else; "catalog:webhook"
    # is catalog:read plus management of the key's own webhook subscriptions.
    scope: Literal["full", "catalog:read", "catalog:webhook", "business:read", "business:write", "operations:manage"] = "full"

    @field_validator("name")
    @classmethod
    def validate_key_name(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("名称不能为空")
        return value.strip()


class ApiKeyCreated(BaseModel):
    id: str
    name: str
    prefix: str
    key: str
    created_at: datetime
    expires_at: datetime | None
    scope: str = "full"


class ApiKeyOut(ORMModel):
    id: str
    name: str
    prefix: str
    description: str | None = None
    rate_limit_per_hour: int | None = None
    rotated_at: datetime | None = None
    is_active: bool
    scopes: list[str] = Field(default_factory=lambda: ["full"])
    last_used_at: datetime | None
    expires_at: datetime | None
    created_at: datetime
    can_manage: bool = False
    can_enable: bool = False

    @field_validator("scopes", mode="before")
    @classmethod
    def legacy_key_scopes(cls, value):
        return value or ["full"]


class ApiKeyUsageOut(ApiKeyOut):
    """Per-key quota snapshot for the operator console (开放 API 管控页)."""

    requests_this_hour: int = 0
    rate_limit_override: int | None = None
    requests_24h: int = 0
    rate_limit_per_hour: int
    active_subscriptions: int = 0
    subscription_limit: int


class ApiRequestLogOut(BaseModel):
    id: str
    request_id: str | None = None
    api_key_id: str | None
    key_name: str | None
    key_prefix: str | None
    method: str
    path: str
    status_code: int
    duration_ms: int
    client_ip: str | None
    created_at: datetime


class ApiRequestLogPage(BaseModel):
    items: list[ApiRequestLogOut]
    total: int
    limit: int
    offset: int


class AuditLogOut(ORMModel):
    id: str
    action: str
    resource_type: str | None
    resource_id: str | None
    ip_address: str | None
    metadata_json: dict[str, Any]
    created_at: datetime


# ---- Public read-only data API (app/open_api.py) ----
#
# Deliberately separate from the internal UI schemas: external consumers get a
# stable, documented surface (OpenAPI) while internal shapes keep evolving.


class OpenListingOut(ORMModel):
    huajun_mappings: list[HuajunMappingOut] = Field(default_factory=list)
    id: str
    source: str
    store_item_id: str
    name: str
    publisher_claimed: str | None
    version_claimed: str | None
    category: str | None
    license_type: str | None
    icon_url: str | None
    detail_url: str | None
    software_id: str | None
    first_seen_at: datetime
    last_seen_at: datetime
    detail_verified_at: datetime | None = None


class OpenListingDetailOut(OpenListingOut):
    os_claimed: str | None
    description: str | None
    store_date: datetime | None


class OpenEventOut(BaseModel):
    manual_import_id: str | None = None
    id: str
    event_type: EventType
    old_version: str | None
    new_version: str | None
    changed_fields: list[str]
    created_at: datetime
    # Provenance entry point (EXTERNAL_API_DESIGN.md §6.8/§6.9): consumers
    # walk event -> /evidence/{evidence_id} metadata -> /content body.
    evidence_id: str | None = None
    listing: OpenListingOut


class OpenSoftwareOut(BaseModel):
    id: str
    canonical_name: str
    publisher: str | None
    verification_status: VerificationStatus
    confidence: float
    first_seen_at: datetime
    last_seen_at: datetime
    listing_count: int


class OpenSourceOut(BaseModel):
    source: str
    name: str
    short_name: str
    health_status: SourceHealthStatus | None = None
    last_success_at: datetime | None = None
    consecutive_failures: int = 0


class OpenMetaOut(BaseModel):
    app_name: str
    app_version: str
    auth: str
    rate_limit_per_hour: int
    endpoints: list[str]


class OpenPingOut(BaseModel):
    pong: bool
    version: str
    generated_at: datetime


class OpenSoftwareDetailOut(OpenSoftwareOut):
    """Software entity detail: the entity plus all of its visible listings."""

    listings: list[OpenListingOut] = Field(default_factory=list)


class OpenEvidenceOut(BaseModel):
    id: str
    event_id: str | None = None
    source: str
    url: str
    fetched_at: datetime
    http_status: int | None = None
    content_type: str | None = None
    sha256: str
    size_bytes: int | None = None
    available_until: datetime | None = None


class OpenSubscriptionCreate(BaseModel):
    """Webhook subscription create request (scope: catalog:webhook / full).

    ``signing_secret`` is server-generated and returned once in the response;
    clients never supply their own key material.
    """

    name: str = Field(min_length=1, max_length=160)
    url: str = Field(min_length=1, max_length=2000)
    event_types: list[EventType] = Field(default_factory=list)
    sources: list[str] = Field(default_factory=list)
    categories: list[str] = Field(default_factory=list)
    keywords: list[str] = Field(default_factory=list, max_length=50)

    @field_validator("name")
    @classmethod
    def nonempty_subscription_name(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("订阅名称不能为空")
        return value.strip()


class OpenSubscriptionOut(BaseModel):
    """Subscription as seen by its owning key (URL masked, secret never)."""

    id: str
    name: str
    url: str
    event_types: list[str] = Field(default_factory=list)
    sources: list[str] = Field(default_factory=list)
    categories: list[str] = Field(default_factory=list)
    keywords: list[str] = Field(default_factory=list)
    enabled: bool = True
    created_at: datetime


class OpenSubscriptionCreated(OpenSubscriptionOut):
    """Creation response: signing_secret is returned exactly once."""

    signing_secret: str


class OpenPage(BaseModel):
    """Standard pagination envelope for every list response.

    Offset mode fills total/offset and leaves next_cursor null; cursor mode
    (incremental event streams) skips the expensive count and returns
    total=None/offset=None plus next_cursor/has_more. latest_cursor is the
    dataset's current end-of-stream bookmark, always present on event
    endpoints so clients can start incremental sync after a full pull.
    """

    generated_at: datetime
    total: int | None = None
    limit: int
    offset: int | None = None
    next_cursor: str | None = None
    latest_cursor: str | None = None
    resume_cursor: str | None = Field(default=None, description="游标模式中本页最后已交付事件的断点；处理整页成功后保存，空页保留请求游标。offset 模式为 null")
    has_more: bool = False
    items: list[Any]


# ---- Targeted watch (定向监控版块) ----


class OpenTargetedMatchOut(BaseModel):
    """一个名单条目在某来源的绑定与当前版本快照。"""

    source: str
    listing_id: str | None = None
    software_id: str | None = None
    store_item_id: str
    name: str
    version_claimed: str | None
    is_active: bool
    detail_url: str | None = None
    match_type: str = "exact"
    detail_verified_at: datetime | None = None


class OpenTargetedSoftwareOut(BaseModel):
    id: str
    name: str
    aliases: list[str] = Field(default_factory=list)
    created_at: datetime
    is_active: bool
    matches: list[OpenTargetedMatchOut] = Field(default_factory=list)
    last_update_at: datetime | None = None


class OpenTargetedSoftwarePage(OpenPage):
    items: list[OpenTargetedSoftwareOut]


class OpenTargetedSummaryOut(BaseModel):
    """定向库概览：同事接入前先看这个就知道名单规模与更新节奏。"""

    entries: int
    active_entries: int
    matched_listings: int
    unmatched_names: int
    updates_24h: int
    updates_7d: int
    updates_24h_by_source: dict[str, int] = Field(default_factory=dict)


class TargetedWatchImportIn(BaseModel):
    names: list[str] = Field(min_length=1, max_length=2000)


class TargetedWatchImportOut(BaseModel):
    imported: int
    merged: int
    matched_names: int
    bindings: int
    unmatched: list[dict[str, str]] = Field(default_factory=list)


class TargetedWatchMatchOut(BaseModel):
    source: str
    store_item_id: str
    name: str
    version_claimed: str | None
    is_active: bool
    detail_url: str | None = None
    match_type: str = "exact"
    last_update_at: datetime | None = None
    last_checked_at: datetime | None = None


class TargetedWatchEntryOut(BaseModel):
    id: str
    name: str
    aliases: list[str] = Field(default_factory=list)
    is_active: bool
    created_at: datetime
    matches: list[TargetedWatchMatchOut] = Field(default_factory=list)
    last_update_at: datetime | None = None
    last_old_version: str | None = None
    last_new_version: str | None = None
    last_update_source: str | None = None
