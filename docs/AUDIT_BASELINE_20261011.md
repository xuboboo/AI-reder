> **历史基线：** 本文只记录 2026-10-11 审计开始前的状态；当前验收结果请以 [AUDIT_20261011.md](AUDIT_20261011.md) 为准。

# 审计修复基线（2026-10-11）

本文件记录开始本轮审计修复前的可复现状态。它描述的是本地开发工作区；本地 SQLite 文件不是生产数据库，微软历史业务数据以归档包为准。

## 代码与工作区

- 分支：`dev`
- 基线提交：`093b9fb`（来源健康 worker 不再为下线源重建状态行）
- Git 工作区：审计启动时已有未提交修改；`.env`、本地数据库、归档和日志均为忽略文件，未纳入版本控制。

## 测试

基线命令：

```powershell
.venv\Scripts\python.exe -m pytest -q --tb=no -p no:cacheprovider -p no:warnings
```

结果：**568 项，562 通过、4 失败、2 跳过**。

失败项：

- `tests/test_catalog_sources_v1.py::test_js_name_maps_cover_the_registry`
- `tests/test_microsoft_collector.py::test_collect_iter_plan_and_blanking`
- `tests/test_microsoft_collector.py::test_detail_fallback_circuit_stops_after_repeated_403s`
- `tests/test_microsoft_enrich_health_v11.py::test_full_displaycatalog_outage_keeps_completed_and_reports_reason`

两个跳过项来自 `tests/test_event_noise_v12.py`，因为 bump-window 配置默认关闭；后续将改为由测试显式设置配置。

## 数据库结构与迁移

- Alembic revision 文件：18 个。
- 唯一 head：`20261009_0017`。
- ORM 元数据表：35 张。
- 本机 `data/radar.db` 是旧 SQLite 样本：未包含 `discovery_events` 表，不能作为完整项目历史数据的来源。

微软源历史数据归档 `archives/microsoft_source_20261011.json.gz` 当前记录数：

| 数据类型 | 记录数 |
|---|---:|
| store listings | 17,035 |
| discovery events | 6,264 |
| crawl runs | 138 |
| source health events | 154 |
| source states | 1 |

归档仅作为统计和审计依据，本轮不删除这些记录。

## 来源配置

- `app.collectors.COLLECTOR_TYPES` 当前含 `tencent`、`qihoo360`、`lenovo`、`microsoft`。
- 本地 `.env` 当前将 `MICROSOFT_ENABLED` 设为 `false`。
- 微软来源仍可由应用配置重新启用，且 `/source-states` 会遍历采集器注册表并调用 `ensure_source_state`。
- 来源显示名映射未完全统一，微软仍存在于采集器注册表，但已从 API 简称、通知名和前端名称映射中移除。

## 部署

- `docker compose config --quiet` 通过。
- Compose 声明 18 个服务：16 个默认服务，以及 `observability`、`https` profile 服务各 1 个。
- `collector-scheduler` 单独覆盖 `environment`，遗漏公共环境中的 `NATS_WORKER_URL` 和 `NATS_MONITOR_URL`。
- Compose 仍有可运行的弱默认密码；Compose 未定义 heat worker。
- Dockerfile 使用 `COPY . .`；`.dockerignore` 尚未排除所有开发工具和归档目录。
- `deploy/nats.conf` 是双账号配置；`data/nats/nats.conf` 另有一份旧的本地配置。

## 版本和文档

- `app/config.py` 版本：6.0.1。
- `pyproject.toml` 版本：6.0.0。
- `BUILD_INFO.txt` 和 CHANGELOG 仍声明 6.0.0；验证文档中的测试数、表数和 Alembic head 已过期。
- 本地 `.env` 的 `BOOTSTRAP_WORKSPACE_NAME` 行损坏并吞入了下一配置键；`.env` 不进入 Git，本轮仅修复本地副本并验证不提交。

## 安全注意

本基线文档不包含密钥、密码、连接串或令牌值。所有历史数据和本地凭据均保持原状，除非对应阶段明确要求修复配置格式。
