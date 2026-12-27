# PC Software Radar

<p align="center">
  <img src="docs/assets/radar-banner-en.svg" alt="PC Software Radar — Every version leaves a trace." width="1280" />
</p>

<p align="center">
  <strong>Every version leaves a trace.</strong><br />
  Self-hosted PC software discovery, version monitoring, evidence and notifications.
</p>

<p align="center">
  <a href="#quick-start"><img src="docs/assets/readme-quickstart-en.svg" alt="Quick start" /></a>
  <a href="#documentation"><img src="docs/assets/readme-docs-en.svg" alt="Documentation" /></a>
</p>

<p align="center">
  English · <a href="README.zh-CN.md">中文</a><br />
  <a href="#what-it-watches">Sources</a> ·
  <a href="#what-you-can-do">Features</a> ·
  <a href="#open-api">Open API</a> ·
  <a href="#how-version-truth-is-enforced">Data quality</a> ·
  <a href="#documentation">Documentation</a> ·
  <a href="docs/CHANGELOG.md">Changelog</a>
</p>

**PC Software Radar 6.0.2 (软件雷达) is a self-hosted, multi-workspace platform for PC software discovery, version monitoring, evidence review and notifications.** It walks the active catalogs of Tencent, 360 and Lenovo, verifies changes against original detail pages, and brings GitHub, WinGet, Appcast, JSON and HTML sources plus your own Excel/CSV library onto one timeline. Every finding stays traceable to the snapshot it came from. Risky changes wait in a human review queue instead of silently replacing a trusted version.

It is a monitoring and notification product first — there is no payment, billing, order, subscription-plan or checkout logic.

## What it watches

| Source | How PC Software Radar reads it |
| --- | --- |
| **Tencent Software Center** (`tencent`) | Active catalog. List walk plus detail pages; in strict mode a list-API upgrade candidate needs independent detail-page confirmation before a version event is published. |
| **360 Software Open Platform** | Active catalog. Aggregate catalog walk with tail confirmation, detail-page enrichment, dead-link verification and link recovery. |
| **Lenovo App Store** (`lenovo`) | Active catalog. List walk plus detail checks; priority rechecks keep watched software current. |
| **Yingyongbao** (`yingyongbao`) | Active in the source registry for manual imports. Operators upload the daily checked workbook; automatic collection is off by default (`YINGYONGBAO_ENABLED=false`, `YINGYONGBAO_MANUAL_IMPORT_ONLY=true`). |
| **Your software library** | Excel/CSV imports, manual entries and continuous checks through configured resolvers. |
| **Resolvers** | GitHub Releases (`github`), WinGet (`winget` on a Windows node), `appcast`, `json`, `html`, `catalog`, `manual` and `auto`. |

The Microsoft Store is retired as of 2026-10-11: its collector code and historical archives are kept, while live scheduling, health, notifications and default queries exclude it. Historical records remain explicitly readable with `include_retired=true`.

## What you can do

| Your goal | What PC Software Radar provides |
| --- | --- |
| **Discover newly listed PC software** | Watch the active Tencent, 360 and Lenovo catalogs on a schedule. The first complete walk builds a silent baseline; later new store IDs, version changes and metadata changes become events. Raw HTML/command output, fetch time and SHA-256 digests are preserved with each result. [Detection timeline](docs/DETECTION_TIMELINE.md) |
| **Track updates with proof** | Confirm changes against product detail pages, keep version history and attach evidence snapshots you can open later. [Architecture](docs/ARCHITECTURE.md) · [Discovery acceptance](docs/DISCOVERY_ACCEPTANCE_20261026.md) |
| **Import your own software library** | Upload `.xlsx`, `.xlsm` or `.csv` (Chinese or English headers), merge duplicates, then run single, selected, or whole-library checks asynchronously. [Excel/CSV import](docs/EXCEL_IMPORT.md) |
| **Search versions across sources** | Explainable version lookup through GitHub Releases, WinGet, Sparkle Appcast, JSON update feeds, configurable HTML extractors and the collected catalogs. Results show candidates, sources, freshness, trust, identity and consensus. [Algorithms](docs/ALGORITHMS.md) |
| **Separate signal from noise** | Precision guards, adaptive scheduling, an explainable update-risk score and a human review queue; pending candidates never overwrite the trusted version or send a release notification. [Quality gates & artifacts](docs/QUALITY_AND_ARTIFACTS.md) |
| **Keep sources healthy** | Shared source state across workers with rate limits, cooldowns, half-open recovery and circuit breakers. On 403, challenge pages or robots restrictions Radar stops and cools down instead of bypassing them. [Source health](docs/SOURCE_HEALTH.md) |
| **Notify the right people** | Feishu, Telegram, ntfy and generic JSON webhooks, with watch rules by event type, source, category and keyword; durable Outbox, retries, backoff, dead-letter handling and manual retry. [Signed webhooks](docs/WEBHOOK_SECURITY.md) |
| **Inspect installers without running them** | Streamed downloads, size limits, per-redirect SSRF re-checks, SHA-256 comparison and Windows Authenticode metadata through the Windows node. Downloaded files are never executed. [Quality gates & artifacts](docs/QUALITY_AND_ARTIFACTS.md) |
| **See the platform itself** | Runtime monitoring for service heartbeats, task backlog, lease and latency statistics, notification delivery, source health and PostgreSQL/NATS metrics; optional Prometheus profile. [Runtime monitoring](docs/RUNTIME_MONITORING.md) |
| **Integrate over HTTP** | Open read-only data API, evidence endpoints, webhook subscriptions, and a role-aware business API with 119 operations across 11 groups. [Open API guide](docs/OPEN_API_GUIDE.md) |

## Architecture at a glance

```mermaid
flowchart LR
    Client["Dashboard / API client"] --> API["FastAPI API"]
    API --> DB[("PostgreSQL")]
    API -->|"creates tasks"| Dispatcher["task-dispatcher"]
    Dispatcher --> NATS[["NATS JetStream"]]
    NATS --> Workers["import · bulk · resolver · search · artifact workers"]
    Workers --> Fusion["evidence fusion · review queue · notification outbox"]
    Fusion --> DB
    Windows["Windows node · WinGet worker"] --> NATS
    Schedulers["collector · monitor · source-health schedulers"] --> DB
    DB --> Notifier["notifier"]
    Notifier --> Channels["Feishu · Telegram · ntfy · Webhook"]
    DB --> Ops["heat · report · maintenance workers"]
```

PostgreSQL is the authoritative source for tasks and catalog state; NATS JetStream carries durable task delivery with explicit acknowledgement and pull workers. Workers use leases, heartbeats, idempotency keys and a maintenance recovery loop, so a crashed worker does not leave tasks stuck forever.

The repository ships a Compose stack with 20 services in total: 18 run in the default profile, while Prometheus (`observability`) and Caddy (`https`) are opt-in. `migrate` and `deployment-preflight` run once and exit. The Windows WinGet worker is a separate node and is not part of the default Compose stack. See [Architecture](docs/ARCHITECTURE.md) for details.

## Quick start

| Component | Requirement |
| --- | --- |
| Host | Linux host with Docker Engine and Docker Compose v2. A native Windows installation path is also documented. |
| Runtime | Python 3.12 inside the images; the dashboard is server-rendered HTML/CSS/JS with no npm build step. |
| Data stores | PostgreSQL 16 and NATS 2.11 JetStream, both started by Compose. |
| Network exposure | The API binds to `127.0.0.1:8000` by default. Put an HTTPS reverse proxy in front for public use; the optional `https` profile starts Caddy. |
| Optional | Windows 10/11 or Windows Server node for `winget` / `auto` checks; `observability` profile for Prometheus on `127.0.0.1:9090`. |

### Launch the stack

```bash
cp .env.example .env
python -c "import secrets; [print(secrets.token_urlsafe(48)) for _ in range(6)]"
```

Replace every `CHANGE_ME` placeholder in `.env` before start — the startup self-check rejects them. The essential values are:

| Variable | Set it to |
| --- | --- |
| `APP_SECRET_KEY` | First generated random secret. |
| `FIELD_ENCRYPTION_KEY` | Second generated secret, used to encrypt stored channel credentials. |
| `POSTGRES_PASSWORD` | Third generated secret. |
| `NATS_PASSWORD`, `NATS_WORKER_PASSWORD` | Fourth and fifth generated secrets; the two passwords must differ. |
| `NATS_URL`, `NATS_WORKER_URL` | `radar_system` and `radar_worker` connection URLs using those NATS passwords, following the shape shown in `.env.example`. |
| `BOOTSTRAP_ADMIN_EMAIL`, `BOOTSTRAP_ADMIN_PASSWORD` | Initial owner login; the sixth generated secret for the password. |
| `TRUSTED_HOSTS` | Your domain plus `127.0.0.1` and `localhost`. |

For local HTTP use `ENVIRONMENT=development`, `COOKIE_SECURE=false` and `DASHBOARD_BASE_URL=http://127.0.0.1:8000/soft`. For public HTTPS set `ENVIRONMENT=production`, `COOKIE_SECURE=true`, your `DASHBOARD_BASE_URL`, `RADAR_DOMAIN` and `TRUSTED_HOSTS`.

```bash
docker compose config --quiet
docker compose up -d --build
docker compose ps -a
curl --fail http://127.0.0.1:8000/soft/api/v1/ready
```

Open `http://127.0.0.1:8000/soft` and sign in with the bootstrap owner. Bootstrap only creates missing accounts; changing `.env` later does not reset an existing password.

<details>
<summary><b>Enable HTTPS, Prometheus, or a Windows WinGet node</b></summary>

- **Built-in HTTPS** — with DNS pointing at the host and ports 80/443 free, run `docker compose --profile https up -d --build`. If an existing website already owns those ports, reuse its reverse proxy instead and follow [subpath deployment](docs/SUBPATH_DEPLOYMENT.md).
- **Prometheus** — run `docker compose --profile observability up -d --build`; Prometheus listens on `127.0.0.1:9090` only and has no built-in authentication.
- **Windows WinGet node** — install Python 3.12 and `requirements.lock.txt` on Windows, point `DATABASE_URL` and NATS URLs at the private addresses of the main stack, and start `.\scripts\start-windows-node.ps1`. `winget` and `auto` checks are routed to the `windows` task lane and wait until a Windows node is alive. The node is not in the default Compose stack; see [Deployment](docs/DEPLOYMENT.md).

</details>

### First run checklist

Sign in as a workspace owner or administrator for these checks. See the [workspace guide in Chinese](docs/WORKSPACE.md) for page names, roles, keyboard shortcuts and troubleshooting.

1. Open **运行监控** and confirm heartbeats for the API, dispatcher, schedulers, workers and notifier.
2. Open **数据源** and let the collectors finish a first complete walk. That baseline is deliberately silent — historical items are not announced.
3. Import a small `.xlsx`/`.csv` in **批量导入**, or download the template from `/api/v1/library/import-template.xlsx`, then check a few items.
4. Create an API Key in **开放 API 管控** and call `GET /api/v1/open/sources` (use `GET /soft/api/v1/open/sources` under `/soft`) with it to confirm external access.
5. Add a notification channel, send a test, and then configure watch rules for the events you care about.

## Open API

**Read the catalog from your own tools.** The open data API returns stored catalog data and does not trigger an immediate crawl. Create an API key in the dashboard, then send it with either `X-API-Key: <key>` or `Authorization: Bearer <key>`.

```bash
curl -sS -H "X-API-Key: $RADAR_API_KEY" \
  "http://127.0.0.1:8000/soft/api/v1/open/listings?source=tencent&limit=5"
```

| What you need | Endpoint under `/api/v1/open` |
| --- | --- |
| API metadata and limits | `GET /meta` |
| Active sources and health | `GET /sources` |
| Catalog entries | `GET /listings` (filters: `source`, `category`, `publisher`, `q`; `limit` 1–500) |
| Entry detail, history | `GET /listings/{listing_id}`, `GET /listings/{listing_id}/events` |
| Global catalog event stream | `GET /events` (alias `/events/targeted/updates`; offset and `cursor` pagination, `resume_cursor`) |
| Software entities | `GET /software`, `GET /software/{software_id}`, `GET /software/{software_id}/events` |
| Targeted watch list | `GET /targeted/software`, `/targeted/updates`, `/targeted/summary` |
| Evidence | `GET /evidence/{evidence_id}`, `GET /evidence/{evidence_id}/content` |
| Yingyongbao daily updates | `GET /yingyongbao?updated_only=true` (also `format=events`) |
| Webhook subscriptions | `GET`/`POST /subscriptions`, `DELETE /subscriptions/{id}`, `POST /subscriptions/{id}/test` |

Pagination responses carry the standard envelope (`items`, `total`, `limit`, `offset`, `has_more`, cursor fields). Read-only keys use the `catalog:read` scope; the default per-key limit is 1,200 requests per hour (`OPEN_API_RATE_LIMIT_PER_HOUR`; `0` disables it), and `429` responses include `Retry-After`. The catalog event stream covers the three auto-collected PC stores; Yingyongbao has its dedicated endpoints. Interactive Swagger UI is served under `/soft/docs` when `API_DOCS_ENABLED` is true, with the schema at `/soft/openapi.json`.

For writing and operations, `/api/v1/open/business` exposes 119 role-aware operations in 11 groups, including monitoring library, imports, search, tasks, quality review, targeted watch, notifications, reports and source management. It requires a `full` key and the appropriate workspace role. See the [Open API guide](docs/OPEN_API_GUIDE.md) and [Business API operations](docs/BUSINESS_API_OPERATIONS.md).

## How version truth is enforced

**An update is a claim until the evidence agrees.** Store lists are useful signals, but a version number on a list page is not always the product's true release. PC Software Radar separates observation from confirmation:

- **Evidence snapshots.** A successful fetch can store the original HTML or command output along with URL, fetch time, HTTP status, content type, selected response headers and SHA-256. Events link back to this evidence.
- **Tencent two-channel confirmation.** Tencent's list API may report a coarse version (for example `9.5`) while the detail page shows a full build (`9.2.72.1001`). `TENCENT_VERSION_DECISION_MODE` supports `legacy`, `shadow` and `strict`. In `strict` mode an upgrade candidate is recorded separately and becomes trusted only after the detail channel confirms it on two different full-crawl runs; when list and detail disagree the candidate is marked `conflict` and no update event is emitted. The default in `app/config.py` is `shadow`; set `strict` explicitly to enforce confirmation.
- **Compatible coarse versions are not conflicts.** A leading release tuple shared between spellings (for example `5.6` and `5.6.2.100`) counts as compatible evidence; an unrelated newer or older detail version is a conflict.
- **Mini-game runtime noise stays quiet.** Tencent's `c16` game catalog contains thousands of WeChat mini-game shells that share a runtime version (`2.8`, `1.8.85.127`, `2.8.88.127`), not a product release. With `EVENTS_SUPPRESS_TENCENT_MINIGAME_VERSIONS=true` (default), those shell version changes are adopted silently and do not emit `store_version_changed`; real games in `c16` still announce normally.
- **Dead links are evidence-checked, then reversed when a page returns.** A 360 detail URL that redirects to the 404 page (or answers 404) is only a suspect on the first read: the daily link verifier re-probes after a delay and clears `detail_url` only when two reads both say dead. Defaults: 24-hour verify interval, concurrency 4, confirm delay 2 s. Recovery runs independently every 6 hours with a batch of 1,000 per source. When a collector's fresh detail fetch renders a valid product page for a row whose link was cleared, the link is restored immediately and stale dead-link/`detail_error` marks are removed.
- **Soft-404 shells need two rounds.** A 360 or Tencent detail response that comes back as a soft-404 shell is stamped rather than instantly treated as dead; two consecutive soft-404 rounds clear the link. A later genuine detail verification heals the stale stamp. The internal events feed hides rows whose link is known dead unless `include_dead=true` is passed.

The result is a catalog that keeps verified values, records conflicting candidates for inspection, and reports updates only when the configured evidence standard is met. The trade-off is deliberate: an unconfirmed list-only claim is not announced. Details and algorithms are in [Algorithms](docs/ALGORITHMS.md) and [Quality gates & artifacts](docs/QUALITY_AND_ARTIFACTS.md).

## More workflows

### Import an Excel or CSV library

Upload `.xlsx`, `.xlsm` or `.csv` from **批量导入**. A single `软件名称` column is enough; recommended columns cover publisher, official site, source type/ref, current version, interval (15–43,200 minutes), priority, tags, aliases, notifications and channel. Import jobs run asynchronously on `import-worker`. Defaults are 25 MB and 200,000 rows, adjustable through `.env`; bad rows keep row numbers and reasons. Duplicate names of the same source/source-ref merge, and first successful checks establish a baseline instead of firing a notification. [Excel/CSV import](docs/EXCEL_IMPORT.md) · [API examples](docs/API_EXAMPLES.md)

### Track Yingyongbao daily workbooks

Yingyongbao (应用宝) is handled as an operator-curated source: in **软件动态**, upload the daily full checked workbook (`核对汇总`, `全部核对结果`) and version updates flow into the feed and the dedicated API. Ship and keep `YINGYONGBAO_ENABLED=false` with `YINGYONGBAO_MANUAL_IMPORT_ONLY=true`; manual import, version events and the API continue to work, while automatic inspection is intentionally off until coexistence and concurrency acceptance is done separately. The standalone endpoint is `GET /api/v1/open/yingyongbao?updated_only=true` with the same `catalog:read` key. [Yingyongbao deployment & use](docs/YINGYONGBAO_DEPLOYMENT.md) · [Daily import & API](docs/YINGYONGBAO_DAILY_API.md) · [Curated list version monitoring](docs/YINGYONGBAO_CURATED.md)

### Keep sources healthy

All workers share source state in PostgreSQL: request budgets, RPM/concurrency limits, cooldowns, health score and cooldown history live in one place, so distributed workers do not retry independently. `429` honours `Retry-After` first; 403, CAPTCHA challenges and robots restrictions enter a blocking/cooldown state and are never fought with IP rotation or anti-bot bypasses; 5xx/timeouts/parse failures trip circuit breakers after thresholds. Cooldowns reopen through half-open probes and recover in gradual stages (10% → 30% → 60% → 100%). Admins can probe now, cool down, pause, set maintenance or adjust limits. [Source health](docs/SOURCE_HEALTH.md) · [Source notes](docs/SOURCE_NOTES.md)

### Review risky updates and inspect artifacts

Evidence fusion produces an explainable update-risk score; a single weak source, poor identity match, conflicting trusted sources, large major-version jumps or prereleases enter a review queue instead of replacing the trusted version. Owner/Admin can inspect raw evidence and approve, reject or ignore with notes; approval updates version, creates the official event and enqueues notifications in one transaction. Artifact verification streams downloads with size limits and per-redirect SSRF protection, compares SHA-256 and can use the Windows worker for Authenticode signer, certificate and file-version metadata. Installers are never executed and downloaded files are cleaned up under retention policy. [Quality gates and artifacts](docs/QUALITY_AND_ARTIFACTS.md)

### Notify and sign webhooks

Configure Feishu, Telegram, ntfy or a generic JSON webhook, then create watch rules by event type, source, category and keyword. The notifier reads a durable database Outbox with idempotency keys, exponential backoff, maximum attempts, dead-letter state and manual retry; channel credentials are encrypted in the database. Generic webhooks support HMAC-SHA256 at channel or global level with timestamp and unique Delivery ID in `X-Radar-Signature`, plus an optional Bearer token and a reference receiver with replay protection. [Webhook security](docs/WEBHOOK_SECURITY.md) · [Security](docs/SECURITY.md)

### Monitor the platform

The separate **运行监控** page aggregates heartbeats from the API, dispatcher, schedulers, workers and notifier; shows task backlog, oldest wait time, expired leases, success rate and P50/P95 durations; reads NATS `/healthz`, `/varz`, `/jsz`, PostgreSQL connection and lock metrics, notification delivery states and 6-hour to 7-day trends with auto-refresh. It generates alerts for missing services, backlog, delivery failures, source cooldown, database and NATS health, and can copy a diagnostics JSON without credentials. [Runtime monitoring](docs/RUNTIME_MONITORING.md)

### Scale workers and add a Windows node

Only task delivery uses NATS JetStream: workers under the same durable consumer share work, and database claiming uses row locks with `SKIP LOCKED`, task/software leases and heartbeats to prevent duplicate execution. Scale with Compose:

```bash
docker compose up -d --scale resolver-worker=4
docker compose up -d --scale search-worker=3
docker compose up -d --scale import-worker=2
```

Set `API_WORKERS=4` in `.env` for the API. `winget` and `auto` checks require a live Windows worker; Linux workers never claim the `windows` lane. [Architecture](docs/ARCHITECTURE.md) · [Deployment](docs/DEPLOYMENT.md)

## Security and boundaries

PC Software Radar is self-hosted for a single operator workspace with Owner, Admin and Viewer roles. Accounts are created by the Owner; there is no public sign-up flow. Passwords use Argon2, sessions are HttpOnly cookies with CSRF protection and login-attempt throttling. API keys are stored as hashes, show plaintext only once at creation and carry scopes; `catalog:read` keys cannot call internal endpoints. Channel credentials are encrypted with Fernet in the database. Startup-level secret checks, non-root container user `10001`, loopback-only default ports and restricted NATS accounts are part of the deployment defaults.

Automated activity stays polite and bounded: robots rules and per-source request budgets are respected, `403`/`429`/challenge responses stop the lane, and Radar does not rotate IPs, spoof identities or bypass verification challenges. Source cooling, health and request accounting are shared across every worker.

| Boundary | What it means in practice |
| --- | --- |
| Store first seen ≠ first worldwide release | The radar reports first observation in the catalogs it watches, not global launch timing. |
| GitHub name discovery is a candidate | Search results never automatically become an official repository; source identity is scored and shown. |
| Config interval is not an end-to-end SLA | Detection time depends on scheduling, detail budgets, source cooling and confirmation rounds. |
| Risk scores are explainable engineering heuristics | They are not a third-party benchmark or a legal exclusivity claim. |
| Static artifact checks are not a malware sandbox | Hash, signature and metadata inspection does not execute installers or prove absolute safety. |
| Tencent and 360 are HTML sources | Page redesigns can require parser updates; regression fixtures protect known layouts. |
| Yingyongbao is manual-import-first | Automatic crawling remains disabled until the documented coexistence work is completed. |

## Updating

The single version authority is `app/version.py`; remove any legacy `APP_VERSION` override before upgrading. Keep secrets, `.env`, PostgreSQL volumes, NATS data and snapshot/import volumes intact — never overwrite them from a local checkout. Back up the database and `.env`, then update the code and rebuild:

```bash
docker compose build
docker compose up -d
curl --fail http://127.0.0.1:8000/soft/api/v1/ready
```

The one-shot `migrate` service runs `alembic upgrade head` before the API starts. `docker compose ps -a` should show `api`, `db`, `nats` healthy and workers up; `migrate` and `deployment-preflight` exiting with code 0 is expected. Completion of a migration does not by itself prove background workers picked up the new code; recreate the whole stack and check service heartbeats in **运行监控**. Follow [Operations](docs/OPERATIONS.md) for backup, maintenance windows, live upgrade checks and rollback, and [Deployment](docs/DEPLOYMENT.md) for first-time or native Windows installation.

For any code or documentation change that affects deliveries, run the unified acceptance gate on the source snapshot:

```bash
python scripts/check_acceptance.py
```

It checks dependencies, the frontend state test, complete test collection and execution with zero failures/errors/skips, and that the source digest before and after the run matches. A passing `outputs/acceptance/<run>/summary.json` proves that source snapshot only; dated reports in `docs/` are historical evidence, not live service status.

## Documentation

| Goal | Guide |
| --- | --- |
| Start from a blank Linux server | [Server deployment walkthrough](docs/SERVER_DEPLOYMENT.md) |
| Docker, native Windows, first-run acceptance | [Deployment guide](docs/DEPLOYMENT.md) · [Public HTTPS](docs/PUBLIC_DEPLOYMENT.md) · [Subpath deployment](docs/SUBPATH_DEPLOYMENT.md) |
| Backup, upgrade and rollback | [Operations manual](docs/OPERATIONS.md) |
| Understand components and data flow | [Architecture](docs/ARCHITECTURE.md) |
| Version identity, fusion, scheduling and risk | [Algorithms](docs/ALGORITHMS.md) |
| Import software via Excel/CSV | [Excel/CSV import](docs/EXCEL_IMPORT.md) |
| Call the API from another service | [Open API guide](docs/OPEN_API_GUIDE.md) · [Business API operations](docs/BUSINESS_API_OPERATIONS.md) |
| Read evidence quality and trust | [Quality gates & artifacts](docs/QUALITY_AND_ARTIFACTS.md) |
| Protect accounts and webhooks | [Security](docs/SECURITY.md) · [Webhook security](docs/WEBHOOK_SECURITY.md) |
| Understand sources and timing | [Source notes](docs/SOURCE_NOTES.md) · [Source health](docs/SOURCE_HEALTH.md) · [Detection timeline](docs/DETECTION_TIMELINE.md) |
| Monitor runtime health | [Runtime monitoring](docs/RUNTIME_MONITORING.md) |
| Ship Yingyongbao daily workbooks | [Deployment & use](docs/YINGYONGBAO_DEPLOYMENT.md) · [Daily API](docs/YINGYONGBAO_DAILY_API.md) |
| Check delivery requirements | [Acceptance gate](docs/ACCEPTANCE_GATE.md) |
| Browse every document | [Documentation index](docs/README.md) |
| See what changed | [Changelog](docs/CHANGELOG.md) |

## For Developers

The backend is Python 3.12, FastAPI, SQLAlchemy async, Alembic, PostgreSQL 16 and NATS JetStream; the dashboard uses server-rendered templates and plain JavaScript/CSS, so there is no front-end bundler. Runtime dependencies are pinned in `requirements.lock.txt`; the test entry is `requirements-dev.txt` (pytest is not installed in the Docker runtime image).

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m pip check
```

Set up a separate development `.env` and PostgreSQL, then run migrations and the API. These commands start only the API — background work still needs NATS, the dispatcher and the workers:

```powershell
.\.venv\Scripts\python.exe -m alembic upgrade head
.\.venv\Scripts\python.exe -m app.cli bootstrap
.\.venv\Scripts\python.exe -m uvicorn app.entrypoint:app --host 127.0.0.1 --port 8000 --reload
```

For the complete local stack use the Compose quick start above rather than starting a second development API beside it. Run the regression suite with:

```powershell
.\.venv\Scripts\python.exe -m pytest
.\.venv\Scripts\python.exe scripts\check_acceptance.py
```

The complete acceptance on a Windows snapshot run for this revision (2026-12-27) reported **1,456 tests passed, 0 failed, 0 errors, 0 skipped**. Windows-only process and PowerShell guard tests skip on Linux by design; the [validation record](VALIDATION.md) keeps older measurements and their scope.

| Directory | Responsibility |
| --- | --- |
| `app/main.py`, `app/config.py`, `app/entrypoint.py` | Application assembly, validated settings and subpath entry |
| `app/*_api.py`, `app/api.py`, `app/open_api.py` | Admin, library, heat, quality, monitoring, open data and business routes |
| `app/collectors/`, `app/scheduler.py` | Tencent, 360, Lenovo, Yingyongbao and WinGet collectors plus store scheduling |
| `app/resolvers/`, `app/algorithms/` | Source resolvers, identity, evidence fusion, scheduling and review scoring |
| `app/workers/`, `app/tasks.py`, `app/messaging.py` | JetStream task delivery, workers, leases, recovery and maintenance |
| `app/services/` | Targeted watch, notifications, artifacts, reports, source health and runtime monitoring |
| `app/templates/`, `app/static/` | Dashboard pages, static assets, bundled docs and API examples |
| `deploy/`, `docker-compose.yml`, `Dockerfile` | NATS permissions, Caddy, Prometheus and container topology |
| `scripts/` | Start/validation/backup helpers and maintenance tools; do not run unknown repair scripts in bulk |
| `tests/`, `docs/` | Regression suites, manuals, dated audit reports and acceptance evidence |

## Contributors

Thank you to everyone who contributes code, documentation, tests and operational feedback. Repository history credits **xuboboo** and **Radar Ops**.

## License

[MIT](LICENSE) © 2026 PC Software Radar contributors.
