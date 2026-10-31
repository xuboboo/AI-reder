# 部署手册

已有服务升级应用宝每日核对表功能，请先看 [应用宝部署与使用](YINGYONGBAO_DEPLOYMENT.md)：一次性更新依赖、迁移和服务，之后每天直接在网页导入。

适用版本：PC Software Radar 6.0.2；按 2026-10-27 仓库核对。本文用于安装和首次验收；日常备份、恢复、升级、回滚见[运维手册](OPERATIONS.md)，域名和 HTTPS 见[公网部署](PUBLIC_DEPLOYMENT.md)。文件名带日期的部署记录仅描述当时环境。

## 1. 选择部署方式

**从空白 Linux 服务器开始，请先读[Linux 服务器部署：从空机到上线](SERVER_DEPLOYMENT.md)**，包含 Ubuntu/Docker 安装、云安全组、源码目录、固定域名、Caddy、重启恢复和备份计划。本文提供各运行方式共用的详细配置与组件说明。

| 方式 | 适用场景 | 必须准备 |
|---|---|---|
| Docker Compose 主栈 | Linux 服务器或安装 Docker 的主机 | Docker Engine、Compose v2、可拉取镜像的网络 |
| 原生 Windows 完整栈 | 单机运行全部应用进程，直接使用 WinGet | Python 3.12、PostgreSQL 16、NATS Server、可用的 WinGet |
| Docker 主栈 + Windows 专用节点 | 通用服务与 Windows 能力分离 | 上述主栈，加能通过私网连接数据库和 NATS 的 Windows 主机 |

完整业务栈使用 PostgreSQL 和启用 JetStream 的 NATS。`.env.example` 的 `DATABASE_URL=sqlite+aiosqlite:///./data/radar.db` 只适合开发试验，不是原生 Windows 完整部署配置。Compose 会覆盖这一地址为容器内 PostgreSQL。

`auto` 和 `winget` 的监控、搜索任务都走 Windows 队列；Linux 主栈不含 Windows Worker。没有 Windows 节点时应使用明确的通用来源类型，不要把 API 可访问误认为所有解析业务可用。

容量应按目录规模、详情预算、并发、数据库连接和证据/制品保留量测定。仓库没有适用于所有规模的最低内存或吞吐承诺；先用小清单验收，再观察[运行监控](RUNTIME_MONITORING.md)及[内存专项](MEMORY_OPTIMIZATION_20261027.md)中的适用条件。

## 2. 配置环境

所有命令在仓库根目录执行。首次创建配置：

```bash
cp .env.example .env
python -c "import secrets; [print(secrets.token_urlsafe(48)) for _ in range(6)]"
```

Windows 使用 `Copy-Item .env.example .env`。已有 `.env` 时仅补充或修改必要键，不覆盖原密钥。将生成的六行分别填入下表的六个秘密项，不要提交 `.env` 或把展开后的连接字符串贴入工单。

| 配置 | 填写与约束 |
|---|---|
| `APP_SECRET_KEY` | 第一组随机值，至少 32 字符，用于会话签名 |
| `FIELD_ENCRYPTION_KEY` | 第二组独立随机值，至少 32 字符；保存渠道密文的解密能力，恢复时必须保留 |
| `POSTGRES_USER`、`POSTGRES_DB` | 默认均可用 `radar`；Compose 预检要求 URL 安全字符 |
| `POSTGRES_PASSWORD` | 第三组随机值；Compose 至少 16 字符，URL 安全字符 |
| `NATS_PASSWORD` | 第四组随机值，对应固定账号 `radar_system` |
| `NATS_WORKER_PASSWORD` | 第五组随机值，对应固定账号 `radar_worker`，必须与 system 密码不同 |
| `BOOTSTRAP_ADMIN_EMAIL` | 首次创建 Owner 的真实邮箱 |
| `BOOTSTRAP_ADMIN_PASSWORD` | 第六组随机值，首次 Owner 密码；不是已有账号重置工具 |
| `NATS_URL` | 原生部署填写 `radar_system` 的实际地址和密码 |
| `NATS_WORKER_URL` | 原生部署填写 `radar_worker` 的实际地址和密码 |
| `DATABASE_URL` | 原生部署填写 `postgresql+asyncpg://` 连接串；Compose 自动覆盖 |
| `TRUSTED_HOSTS` | JSON 数组，例如 `["localhost","127.0.0.1"]`，加域名时也保留本机验收所需主机名 |
| `DASHBOARD_BASE_URL` | 用户实际访问地址，用于生成链接 |

Compose 的数据库密码和 NATS 密码使用 `secrets.token_urlsafe` 生成，可避免连接串中 `@`、`:` 等保留字符造成歧义。原生 PostgreSQL 连接串若使用含保留字符的密码，应正确 URL 编码。

本机 HTTP 保留：

```dotenv
ENVIRONMENT=development
COOKIE_SECURE=false
DASHBOARD_BASE_URL=http://127.0.0.1:8000/soft
TRUSTED_HOSTS=["localhost","127.0.0.1"]
```

`.env.example` 的 `CHANGE_ME` 不是可用默认值。应用启动会拒绝默认/占位的应用密钥和管理员密码；Compose 还会预检数据库和两个 NATS 密码。进程环境变量优先于 `.env`，排查配置不生效时检查旧的环境覆盖。

其他常用设置：

| 配置组 | 作用与调整原则 |
|---|---|
| `GITHUB_TOKEN` | 可选，提高 GitHub 查询限额；不保证仓库身份或结果一定存在 |
| `TENCENT_ENABLED`、`QIHOO360_ENABLED`、`LENOVO_ENABLED` | 在线商店采集开关；`MICROSOFT_ENABLED` 不能复活 retired 来源 |
| `TENCENT_VERSION_DECISION_MODE` | 示例默认 `shadow`，记录候选但不发腾讯版本变更事件；切换前阅读[时效说明](DETECTION_TIMELINE.md) |
| `RESOLVER_WORKER_CONCURRENCY`、`SEARCH_WORKER_CONCURRENCY`、`WINDOWS_WORKER_CONCURRENCY` | 按来源预算和数据库承载调整，不应只按 CPU 增大 |
| `DB_POOL_SIZE`、`DB_MAX_OVERFLOW`、`DB_POOL_OVERRIDES` | 每个进程/实例都有连接池，扩容前计算总连接预算 |
| `SNAPSHOT_DIR`、`IMPORT_DIR`、`ARTIFACT_DIR`、`REPORT_DIR` | 数据目录；Compose 只为前三类提供默认共享卷 |
| `METRICS_ENABLED`、`ADMIN_API_KEY` | 指标开关和访问凭据；无管理员 Key 时 `/metrics` 不开放 |
| `API_DOCS_ENABLED` | 控制外部 OpenAPI/文档可用性；生产模式不会自动关闭它 |

完整默认值和限制以 `.env.example`、`app/config.py` 为准。

## 3. Docker Compose 主栈

### 启动和检查

完成上一节配置后：

```bash
docker compose config --quiet
docker compose up -d --build
docker compose ps -a
docker compose logs --tail=100 deployment-preflight migrate api
curl --fail http://127.0.0.1:8000/soft/api/v1/health
curl --fail http://127.0.0.1:8000/soft/api/v1/ready
```

`config --quiet` 只检查配置解析，不输出展开后的凭据；实际凭据预检由 `deployment-preflight` 执行。不要为排查问题直接公开 `docker compose config` 的完整输出。

启动顺序：基础凭据预检 → PostgreSQL/NATS 健康 → Alembic 迁移完成 → API 健康 → 后台服务。API 生命周期创建初始工作区与 Owner。`deployment-preflight`、`migrate` 应以退出码 0 完成；其余默认服务应持续运行。

| 组件 | Compose 服务名 | 作用 |
|---|---|---|
| 一次性检查/迁移 | `deployment-preflight`、`migrate` | 基础凭据检查、升级数据库 |
| 基础设施 | `db`、`nats` | PostgreSQL、NATS JetStream |
| 入口 | `api` | Web、管理与开放接口 |
| 投递与导入 | `task-dispatcher`、`import-worker`、`bulk-worker` | 领取投递、导入、全库任务编排 |
| 解析与验证 | `resolver-worker`、`search-worker`、`artifact-worker` | 通用版本解析、搜索、哈希和元数据验证 |
| 调度与来源 | `monitor-scheduler`、`collector-scheduler`、`source-health-worker` | 到期检查、商店巡检、来源状态 |
| 分析与投递 | `heat-worker`、`notifier`、`report-worker` | 热度、通知 Outbox、邮件报表 |
| 恢复与清理 | `maintenance-worker` | 过期租约、保留期清理等 |
| 可选入口 | `caddy`，profile `https` | HTTPS 反向代理 |
| 可选观测 | `prometheus`，profile `observability` | 指标抓取和规则评估 |

### 持久化与端口

| 卷 | 内容 |
|---|---|
| `postgres_data` | 业务库、任务、事件、渠道密文、心跳和审计 |
| `nats_data` | JetStream 消息与消费者状态 |
| `snapshots` | 原始页面、命令等证据 |
| `imports` | 导入文件（按保留期清理） |
| `artifacts` | 下载制品（按保留期清理） |
| `prometheus_data` | 可选指标历史 |
| `caddy_data`、`caddy_config` | 可选证书与代理状态 |

默认项目名为 `pc-software-radar`，实际卷名受 Compose project name 影响。升级时保持项目名，否则可能连接一套新卷。默认没有 `REPORT_DIR` 持久卷；如需长期留存生成的邮件附件，应为 `report-worker` 的报表目录增加卷并纳入备份。

API 默认仅发布 `127.0.0.1:8000`；NATS 4222/8222、Prometheus 9090 默认也只绑定回环；PostgreSQL 不发布宿主端口。远程节点使用单独配置的私网/VPN 入口，不能直接把 Compose 内的 `db`、`nats` 主机名复制到另一台机器。

## 4. 原生 Windows 完整栈

### 基础设施与安装前置

自行安装 Python 3.12、PostgreSQL 16，并创建数据库、具备该库迁移权限的角色和密码。PostgreSQL 先作为系统服务运行。将 NATS Server 放到 `tools\nats-server\nats-server.exe`；使用仓库的 `deploy/nats.conf` 权限模板，由启动脚本开启 JetStream。WinGet 必须在**实际运行 Worker 的 Windows 账户**下可执行。

`setup-windows.ps1` 只创建虚拟环境、安装开发依赖、执行迁移和 bootstrap；**不会安装 PostgreSQL、NATS 或 WinGet**。它会立即连接数据库，因此先配置 `.env`，不能先盲跑安装脚本。

在配置编辑器中设置本机 PostgreSQL 的 `DATABASE_URL`，并将 `NATS_URL`、`NATS_WORKER_URL` 中的主机改为 `127.0.0.1`、密码改为对应的两组真实随机值。保留共同的应用密钥和本机路径设置。

```powershell
py -3.12 --version
Test-Path .\tools\nats-server\nats-server.exe
winget --version
.\scripts\setup-windows.ps1
```

由于 Windows PowerShell 对原生命令退出码的处理不同，安装后显式确认：

```powershell
.\.venv\Scripts\python.exe -m pip check
.\.venv\Scripts\python.exe -m alembic current
.\.venv\Scripts\python.exe -m alembic heads
.\scripts\start-nats.ps1 -ValidateOnly
```

迁移 current 与 heads 应一致。`-ValidateOnly` 只检查凭据配置，不证明现有 NATS 正在使用这些凭据。

### 启动、停止与日志

```powershell
.\scripts\start-windows.ps1 -PlanOnly
.\scripts\start-windows.ps1
Invoke-RestMethod http://127.0.0.1:8000/soft/api/v1/ready
Get-Content .\logs\api.err.log -Tail 80
Get-Content .\logs\pids.json
```

`-PlanOnly` 查看将被选中的本项目进程，不启停业务进程。正式启动会终止本项目既有应用进程、升级迁移、bootstrap、确保本机 NATS 存在，再后台启动 15 个应用入口；这不是无中断重载。Windows Worker 一个入口产生监控、搜索、制品三个角色心跳，进程数和角色数不能直接等同。

API 固定绑定 `127.0.0.1:8000`，当前 Windows 脚本不使用 Compose 的 `APP_PORT`/`API_WORKERS` 改变该入口。日志由 `app.service_launcher` 轮转，位于 `logs/<服务名>.out.log`、`logs/<服务名>.err.log`；NATS 日志为 `logs/nats.out.log`、`logs/nats.err.log`。

```powershell
.\scripts\stop-windows.ps1 -PlanOnly
.\scripts\stop-windows.ps1
```

停止脚本针对项目应用进程；PostgreSQL、NATS 和公网隧道需各自管理。若注册了 `RadarWatchdog`，计划停机会被看门狗拉起，先按[运维手册](OPERATIONS.md)暂停对应计划任务。

## 5. Windows 专用节点

专用节点只运行 `windows_worker`，不需要本机 PostgreSQL/NATS Server，不需要运行迁移和 bootstrap：

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.lock.txt
winget --version
```

复制 `.env.example` 到节点后编辑：

- 使用与主栈一致的源码版本、`APP_SECRET_KEY`、`FIELD_ENCRYPTION_KEY`，以及符合启动校验的其他必要项。
- `DATABASE_URL` 指向主栈数据库的私网地址；`NATS_URL` 与 `NATS_WORKER_URL` 指向主栈 NATS 私网地址，分别匹配 system/worker 凭据；`NATS_MONITOR_URL` 只在确需私网监控时另配。
- 三个商店采集开关可设为 `false`；该节点仅运行专用 Worker，不承担商店调度。
- 为节点建立可写的快照、导入和制品目录。多机共享原文件时需另行挂载受控共享存储；相同相对路径不等于共享文件。

主栈网络侧必须先配置私网数据库入口及 PostgreSQL 访问规则、私网 NATS 4222，并限制为节点地址/VPN。Compose 默认数据库无 `ports`，需要部署者增加明确绑定私网 IP 的端口映射或使用已有受控数据库；NATS 可设置 `NATS_BIND_ADDRESS` 为指定私网地址。8222 保持回环即可，不必为 Worker 暴露监控口。

```powershell
.\scripts\start-windows-node.ps1
Get-Content .\logs\windows_worker.err.log -Tail 80
```

在主站运行监控中核对 `monitor-windows-worker`、`search-windows-worker`、`artifact-windows-worker`。该节点不仅提供 WinGet，也消费 Windows 静态签名验证任务；不执行安装包。

## 6. 可选服务

公网 HTTPS 配置完成后：

```bash
docker compose --profile https up -d --build
```

指标抓取先设置 `METRICS_ENABLED=true` 和独立高强度 `ADMIN_API_KEY`，并在 `deploy/prometheus.yml` 的 `authorization.credentials` 配置相同值（作为本地敏感配置管理，不提交真实值），再启动：

```bash
docker compose --profile observability up -d prometheus
```

`/metrics` 在未启用指标或未设管理员 Key 时返回 404，错误/缺失 Bearer 返回 401。仅启动 Prometheus 容器不会自动配置认证。规则文件只负责评估；如需告警外发，还要另配告警接收链路。

## 7. 首次验收与故障定位

1. 检查 health/ready、登录和工作区。初始账号由配置创建；更改 bootstrap 密码不会改已有账号。
2. 在运行监控核对各角色心跳、NATS/数据库连通及队列积压；Windows 能力按需单独验收。
3. 导入两三行软件清单，使用明确 `github` 或其他已配置来源发起检查。确认任务由 queued/dispatched 进入 succeeded，并查看证据与历史；首次检查建立基线，不要求立即产生版本更新通知。
4. 等待商店首次成功巡检，核对来源基线与详情核验时间。`shadow` 模式、来源冷却和发现预算都可能影响事件产出。
5. 配置渠道和规则，再由操作者主动发送一次测试消息，确认投递记录。邮件报表单独验收 SMTP/报表设置。
6. 外部接入创建合适权限 Key，按[开放 API 文档](OPEN_API_GUIDE.md)验证查询和增量断点；不要把全权限 Key 交给只读调用方。
7. 完成一次备份和隔离恢复演练后，再承接正式清单与通知流量。

| 现象 | 首先检查 |
|---|---|
| 预检失败 | 键是否缺失、仍为占位、密码太短/相同、Compose 密码含 URL 保留字符 |
| API 未启动 | `migrate` 退出码、数据库权限、应用密钥、生产 Cookie/Host 校验 |
| HTTP 400 / Invalid host | 实际域名是否在 JSON 格式的 `TRUSTED_HOSTS` 中，是否已重建容器/重启进程 |
| 登录后状态丢失 | HTTP 下误设 Secure Cookie、浏览器访问域名与 Cookie/代理配置 |
| `auto` 检查长期等待 | Windows Worker 三个角色的心跳，以及私网数据库/NATS 连接 |
| 有渠道无消息 | 规则绑定、事件类型、首次基线、shadow 模式、Outbox 状态 |
| 指标 404/401 | `METRICS_ENABLED`、`ADMIN_API_KEY` 与 Prometheus Bearer 配置 |
| Windows NATS 无法启动 | 二进制路径、双账号凭据、4222 占用、`logs/nats.err.log` |

本次文档维护本身不启动、迁移或重启现有业务栈，不替代上述安装后的实际验收。
