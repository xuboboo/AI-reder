from __future__ import annotations

from prometheus_client import Counter, Gauge, Histogram

HTTP_REQUESTS = Counter("radar_http_requests_total", "HTTP requests", ["method", "path", "status"])
HTTP_LATENCY = Histogram("radar_http_request_duration_seconds", "HTTP request latency", ["method", "path"])
TASKS_CREATED = Counter("radar_tasks_created_total", "Tasks created", ["task_type"])
MONITOR_CHECKS = Counter("radar_monitor_checks_total", "Monitor checks", ["status", "changed"])
LIBRARY_ITEMS = Gauge("radar_library_items", "Software library items", ["status"])
SOURCE_PROBES = Counter("radar_source_probes_total", "Source availability probes", ["source", "probe_type", "result"])
SOURCE_HEALTH_SCORE = Gauge("radar_source_health_score", "Source health score from 0 to 100", ["source"])
SOURCE_COOLDOWN_SECONDS = Gauge("radar_source_cooldown_remaining_seconds", "Remaining source cooldown", ["source"])
SOURCE_HTTP_ERRORS = Counter("radar_source_http_errors_total", "Source HTTP errors", ["source", "status", "kind"])

QUALITY_REVIEWS_CREATED = Counter("radar_quality_reviews_created_total", "Update review cases created", ["severity"])
QUALITY_REVIEW_DECISIONS = Counter("radar_quality_review_decisions_total", "Update review decisions", ["decision"])
ARTIFACT_VERIFICATIONS = Counter("radar_artifact_verifications_total", "Artifact verification outcomes", ["status"])
