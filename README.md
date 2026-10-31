# PC Software Radar 6.0.2

Documentation checked against the repository on 2026-10-27. Start with the [Chinese project guide](README.zh-CN.md), [deployment guide](docs/DEPLOYMENT.md), [operations manual](docs/OPERATIONS.md) or [documentation index](docs/README.md). Dated reports describe historical verification, not live service status.

External integration: [Open API guide (Chinese)](docs/OPEN_API_GUIDE.md), with tested batch queries, event checkpoints, real responses, and downloadable Python/Node.js examples. The same guide and Swagger UI are available under the Open API console.

A self-hosted, multi-workspace PC software discovery, version-monitoring, evidence, review and notification platform.

It supports:

- Excel/CSV software-library imports;
- scheduled and manual version checks;
- provenance-aware version search and multi-source evidence fusion;
- Tencent/360/Lenovo catalog discovery and WinGet version checks through a Windows worker;
- Microsoft Store is retired: its collector and historical archives remain, while live scheduling, health, notifications and default catalog queries exclude it;
- an explainable update-risk gate and administrator review queue;
- static artifact download, SHA-256 verification and Windows Authenticode metadata checks without executing installers;
- HMAC-SHA256 signed webhooks with timestamp and delivery identifiers;
- reliable notifications, runtime monitoring, audit logs and a PostgreSQL + NATS JetStream distributed task architecture.

No payment, billing, order, subscription-plan or commercial checkout logic is included.

Start here: [README.zh-CN.md](README.zh-CN.md)

```bash
cp .env.example .env
python -c "import secrets; [print(secrets.token_urlsafe(48)) for _ in range(6)]"
# Edit .env before starting; see the deployment guide for the six independent secrets.
docker compose config --quiet
docker compose up -d --build
docker compose ps -a
curl --fail http://127.0.0.1:8000/soft/api/v1/ready
```

Open `http://127.0.0.1:8000/soft`.

For a fresh Linux server, follow the [server deployment walkthrough (Chinese)](docs/SERVER_DEPLOYMENT.md): Docker installation, cloud firewall, DNS, HTTPS, backups and restart acceptance.

Sign in with the configured bootstrap owner. API startup creates the initial workspace and account; changing bootstrap settings does not reset an existing password. Both `auto` and `winget` monitoring/search tasks require the separate Windows worker, which is not included in the default Compose stack. Follow the [deployment guide](docs/DEPLOYMENT.md) for native Windows, networking, HTTPS and first-run acceptance.

New V6 documentation:

- `docs/QUALITY_AND_ARTIFACTS.md`
- `docs/WEBHOOK_SECURITY.md`
- `docs/RUNTIME_MONITORING.md`
- `docs/SOURCE_HEALTH.md`

应用宝固定名单版本监控、华军ID/页面类型接口映射与限速说明：[2026-10-28 使用说明](docs/YINGYONGBAO_CURATED.md)。
