# PC Software Radar 6.0.2

Current audit and verification: [docs/AUDIT_20261011.md](docs/AUDIT_20261011.md), [VALIDATION.md](VALIDATION.md).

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
# Replace every CHANGE_ME value
docker compose up -d --build
```

Open `http://127.0.0.1:8000`.

New V6 documentation:

- `docs/QUALITY_AND_ARTIFACTS.md`
- `docs/WEBHOOK_SECURITY.md`
- `docs/RUNTIME_MONITORING.md`
- `docs/SOURCE_HEALTH.md`
