# PC Software Radar 6.0.2 · 自托管软件监控与通知平台

**[部署手册](docs/DEPLOYMENT.md) · [运维手册](docs/OPERATIONS.md) · [完整文档导航](docs/README.md) · [English](README.md)**

云主机或 Linux 服务器从零上线请直接阅读[服务器部署完整步骤](docs/SERVER_DEPLOYMENT.md)。

本文根据 2026-10-27 当前仓库整理。版本以 `app/version.py` 为准；[验证记录](VALIDATION.md)及文件名带日期的审计、部署报告保留各自时间和范围，不能当作当前实例在线或验收通过的保证。

PC Software Radar 是一套面向 Windows/PC 软件的**新软件发现、版本更新监控、证据溯源与通知平台**。它持续扫描腾讯、360 和联想的 active 软件目录，通过 Windows 节点 WinGet 查询版本，也能导入你自己的 Excel/CSV 软件清单，按计划或手工检查每款软件的最新版本。

本项目专注监控与通知，不包含支付、计费、套餐或订单逻辑。

项目支持工作区及 Owner/Admin/Viewer 权限，定位单租户自托管；账号由 Owner 创建，没有公开注册流程。除商店发现和自定义监控库外，还支持定向名单匹配、人工绑定、热度分析、邮件报表，以及按权限开放业务 API；外部接入见[标准接入](docs/OPEN_API_GUIDE.md)和[业务操作](docs/BUSINESS_API_OPERATIONS.md)。

本项目将微软应用商店定义为**已下线来源（retired）**：采集器代码和历史数据保留，实时来源列表、调度、来源健康、通知和默认目录查询均只使用腾讯、360、联想。历史列表、事件、软件和运行记录可通过 `include_retired=true` 显式读取；这不会重新启用采集。

## 1. 你现在可以直接做什么

### 自定义软件库

- 下载标准 Excel 模板，批量导入 `.xlsx`、`.xlsm` 或 `.csv`。
- 支持中文和英文列名，最大文件和最大行数可配置。
- 导入任务异步执行，10 万级清单不会阻塞浏览器请求。
- 同名同来源条目自动更新，标签与别名合并。
- 导入后可立即进入监控，也可只建立库后再手工检查。
- 支持单个检查、批量选择、全库检查和 CSV 导出。
- 每款软件可独立配置检查间隔、优先级、版本通道和通知开关。

### 最新版本搜索与溯源

输入软件名称即可创建异步搜索任务。系统会优先查本地目录和已知来源，再根据配置尝试：

- 明确指定的 GitHub Releases；
- WinGet（Windows 专用节点）；
- Sparkle/WinSparkle Appcast；
- 官方 JSON 更新接口；
- 可配置 HTML 版本提取；
- 已采集的软件商店目录；
- 名称搜索时的 GitHub 候选发现。

结果会同时展示候选版本、来源地址、抓取时间、来源可信度、身份匹配、跨源共识和最终选择原因。GitHub 名称搜索只作为候选发现，不会自动冒充官方仓库。

### 自动与手工监控

- Monitor Scheduler 定期领取到期软件。
- 单个软件可点击“立即检查”。
- 管理员可点击“检查全部”，由后台分批编排，不让一次 HTTP 请求创建几十万个任务。
- 更新频率会根据历史更新周期、连续失败和优先级自适应调整。
- 首次成功检查只建立基线；后续检测到更高版本才产生更新事件。
- 连续失败达到阈值可通知，恢复成功后也可通知。

### 新软件商店雷达

进入「软件动态」点击「只看新软件」，可按时间、来源筛选并分页查看历史；顶部独立显示完整巡检状态与耗时，条目展示最近详情核验时间。验收口径与限制见 [新软件发现验收](docs/DISCOVERY_ACCEPTANCE_20261026.md)。

- 腾讯、360 和联想的 active 软件目录。
- 微软应用商店采集器已于 2026-10-11 下线：保留采集器、历史数据和审计归档，但不再进入实时来源列表、调度、来源健康、通知或默认查询。原 Excel 工作簿和微软历史 JSON 已归档，历史数据只能通过显式审计范围读取。
- WinGet 版本查询，通过 Windows 专用节点执行。
- 第一次成功采集只建立来源基线，不发送历史通知。
- 后续检测新的商店 ID、版本变化和元数据变化。
- 保存原始 HTML/命令输出、抓取时间和 SHA-256 快照。

### 通知与订阅

- 飞书机器人。
- Telegram Bot。
- ntfy。
- 通用 JSON Webhook。
- 可按事件类型、来源、软件分类和关键词创建规则。
- 数据库 Outbox、幂等键、指数退避、最大尝试次数、死信和人工重试。
- 通知渠道凭据使用 Fernet 加密后存入数据库。


### 来源冷却与可用性中心

- 所有 Worker 共享 PostgreSQL 中的来源状态，避免分布式实例各自重试。
- 429 优先遵循 `Retry-After`，否则指数退避并加入随机抖动。
- 403、验证码和 robots 禁止进入阻断状态，不自动换 IP 对抗。
- 5xx、超时和解析失败达到阈值后自动熔断。
- 冷却结束只开放半开探测，连续成功后按 10%→30%→60%→100% 渐进恢复。
- 管理后台展示状态、健康分、冷却倒计时、成功率、P50/P95、错误分类和状态时间线。
- 管理员可立即探测、手工冷却、暂停、维护、半开恢复及调整 RPM/并发/阈值。
- 来源异常、冷却、阻断和恢复可通过现有通知渠道推送。

详细说明见 [docs/SOURCE_HEALTH.md](docs/SOURCE_HEALTH.md)。

### 检测时效与发现流水线

- 四类采集工作：热榜快检、关注名单 watch、列表巡检与巡检中的详情轮转。仅调度腾讯、360、联想，频率和预算以配置为准。
- 时效由调度间隔、详情预算、来源冷却和版本确认次数共同决定；配置间隔不是端到端检测时效保证。
- 通过精度揭示、日期翻转、震荡、跨源重复及事件数量上限减少误报；具体语义由回归测试保护。

详细说明见 [docs/DETECTION_TIMELINE.md](docs/DETECTION_TIMELINE.md)。

### 统一运行监控面板

- 独立“运行监控”页面，不再把服务状态藏在系统设置中。
- 聚合 API、Dispatcher、Scheduler、各类 Worker 和 Notifier 的实例心跳。
- 查看任务积压、最老等待、过期租约、成功率以及 P50/P95 执行耗时。
- 按 NATS Subject 查看 default/windows/import/bulk 等任务通道积压。
- 通过内部 `/healthz`、`/varz`、`/jsz` 读取 NATS 与 JetStream 状态。
- 读取 PostgreSQL 连接、事务、缓存命中、等待、死锁和 SQLAlchemy 连接池。
- 查看通知成功率、待发送、重试、死信和渠道状态。
- 6 小时至 7 天运行趋势，支持 15/30/60 秒自动刷新。
- 自动生成核心服务缺失、队列积压、通知异常、来源冷却、数据库和 NATS 告警。
- 一键复制不包含凭据的诊断 JSON。

详细说明见 [docs/RUNTIME_MONITORING.md](docs/RUNTIME_MONITORING.md)。

### 质量门禁与异常复核

- 证据融合后计算可解释更新风险分，不让低可信离群版本直接覆盖正式版本。
- 单一弱来源、身份匹配不足、可信来源冲突、大跨度主版本、预发布等情况进入复核队列。
- 待复核候选不会修改当前版本，也不会发送正式更新通知。
- Owner/Admin 可查看全部原始证据，批准、拒绝或忽略，并填写处理备注。
- 批准后在同一事务中更新版本、创建正式事件并写入通知 Outbox。
- 待办数量、高风险积压和制品失败会进入统一运行监控告警。

### 安装包与制品静态验证

- 从复核记录或软件条目创建独立制品验证任务。
- 流式下载、体积限制、每次重定向 SSRF 复检和 SHA-256 计算。
- 可与来源提供的期望 SHA-256 比较。
- Windows Worker 使用 Authenticode 读取签名状态、签名发布者、证书指纹和文件版本信息。
- Linux Worker 可完成哈希与元数据验证，之后可转到 Windows 节点复验签名。
- 下载文件从不执行，并按保留策略自动清理；验证元数据和审计记录继续保留。

详见 [docs/QUALITY_AND_ARTIFACTS.md](docs/QUALITY_AND_ARTIFACTS.md)。

### 签名 Webhook

- 通用 Webhook 支持渠道级或全局 HMAC-SHA256 密钥。
- 请求包含时间戳、唯一 Delivery ID 和 `X-Radar-Signature`。
- 提供带时间窗与重复 Delivery 拒绝逻辑的参考接收器。
- Bearer Token 仍可与 HMAC 同时使用。

详见 [docs/WEBHOOK_SECURITY.md](docs/WEBHOOK_SECURITY.md)。

### 管理与可观测性

- 工作区和 Owner/Admin/Viewer 权限。
- Argon2 密码哈希、HttpOnly Cookie、CSRF、登录限流。
- API Key 只存哈希，明文只在创建时显示一次。
- 审计日志。
- 任务中心、导入中心、来源健康、通知投递状态。
- API、调度器和 Worker 实例心跳。
- Prometheus 指标、健康检查和请求 ID。
- 明暗主题、移动端布局和证据详情抽屉。

## 2. 分布式架构

```text
Browser / API Client
         │
         ▼
FastAPI API ─────────────── PostgreSQL
         │                       │
         │ create task           │ authoritative state
         ▼                       │
Task Dispatcher ───────► NATS JetStream
                             │
       ┌─────────────────────┼────────────────────────┐
       ▼                     ▼                        ▼
Import Worker          Resolver/Search Worker    Windows Worker
Excel / CSV            HTTP/GitHub/Appcast       WinGet
       │                     │                        │
       └──────────────► evidence fusion ◄────────────┘
                             │
                             ▼
                  Monitoring events / Outbox
                             │
                             ▼
                         Notifier
```

独立服务包括：

- `migrate`（一次性数据库迁移）
- `api`
- `task-dispatcher`
- `import-worker`
- `bulk-worker`
- `resolver-worker`
- `artifact-worker`（通用 SHA-256/元数据验证）
- `search-worker`
- `windows-worker`（独立 Windows 节点）
- `monitor-scheduler`
- `source-health-worker`
- `collector-scheduler`
- `heat-worker`（热度分析）
- `notifier`
- `report-worker`（邮件报表）
- `maintenance-worker`

Compose 另有只读 `deployment-preflight`，在 PostgreSQL/NATS 启动前校验基础凭据。Windows Worker 不在默认 Compose 中。

PostgreSQL 是任务和业务状态的权威来源；JetStream 负责持久化投递、显式确认和横向扩容。任务使用租约、心跳、幂等键与维护进程恢复，避免 Worker 异常退出后永久卡住。

## 3. Docker 快速部署

### 3.1 复制配置

```bash
# 在仓库根目录执行；已有 .env 时不要覆盖。
cp .env.example .env
```

生成独立随机值：

```bash
python -c "import secrets; [print(secrets.token_urlsafe(48)) for _ in range(6)]"
```

至少替换（CHANGE_ME 占位值会被启动自检直接拒绝）：

```dotenv
APP_SECRET_KEY=第一段随机值
FIELD_ENCRYPTION_KEY=第二段随机值
POSTGRES_PASSWORD=第三段随机值
NATS_PASSWORD=第四段随机值
NATS_WORKER_PASSWORD=第五段随机值（必须与第四段不同）
NATS_URL=nats://radar_system:与NATS_PASSWORD一致@nats:4222
NATS_WORKER_URL=nats://radar_worker:与NATS_WORKER_PASSWORD一致@nats:4222
BOOTSTRAP_ADMIN_EMAIL=你的邮箱
BOOTSTRAP_ADMIN_PASSWORD=第六段独立随机值
TRUSTED_HOSTS=["你的域名","127.0.0.1","localhost"]
```

本机 HTTP：

```dotenv
ENVIRONMENT=development
COOKIE_SECURE=false
DASHBOARD_BASE_URL=http://127.0.0.1:8000/soft
```

公网 HTTPS：

```dotenv
ENVIRONMENT=production
COOKIE_SECURE=true
DASHBOARD_BASE_URL=https://radar.ydsdoa.cn/soft
RADAR_DOMAIN=radar.ydsdoa.cn
TRUSTED_HOSTS=["radar.ydsdoa.cn","localhost","127.0.0.1"]
```

### 3.2 启动

```bash
docker compose config --quiet
docker compose up -d --build
docker compose ps -a
curl --fail http://127.0.0.1:8000/soft/api/v1/ready
```

启用 Prometheus：

```bash
docker compose --profile observability up -d --build
```

已有网站时复用其反向代理并参考 [子路径部署说明](docs/SUBPATH_DEPLOYMENT.md)；不要启用占用 80/443 的内置 Caddy。独立服务器可启用内置 Caddy HTTPS：

```bash
docker compose --profile https up -d --build
```

打开：

```text
http://127.0.0.1:8000/soft
```

查看状态：

```bash
docker compose ps
docker compose logs -f api task-dispatcher resolver-worker artifact-worker notifier
```

首次登录使用 `.env` 的管理员邮箱和密码；bootstrap 只创建不存在的用户，不会重置已有用户密码。依次确认服务心跳、来源首次巡检、少量软件检查任务和证据，再配置通知规则与 API Key。完整配置、原生 Windows 安装、首次业务验收及失败排查见[部署手册](docs/DEPLOYMENT.md)。

## 4. Excel/CSV 导入

后台进入“批量导入”，点击“上传文件”或先下载模板；“自定义监控库”页提供导出与全库检查。

最小文件只需要一列：

| 软件名称 |
|---|
| Visual Studio Code |
| Google Chrome |

推荐字段：

| 字段 | 说明 |
|---|---|
| 软件名称 | 必填 |
| 发布者 | 提高身份匹配准确率 |
| 官网 | 软件官方主页 |
| 来源类型 | `auto/github/winget/appcast/json/html/manual/catalog` |
| 来源标识 | GitHub `owner/repo`、包 ID、Feed URL 等 |
| 当前版本 | 已知基线版本，可留空 |
| 监控间隔分钟 | 15～43200，默认 360 |
| 优先级 | 0～100 |
| 标签、别名 | 逗号分隔 |
| 更新通知 | 是/否 |
| 版本通道 | `stable` 或自定义通道 |
| 版本字段路径 | JSON 中的点号路径，例如 `latest.version` |

导入限制默认是 25 MB、200,000 行，可通过 `.env` 调整。错误行会保留行号和原因，最多展示 500 条错误明细，完整错误数量仍会统计。

详细说明见 [docs/EXCEL_IMPORT.md](docs/EXCEL_IMPORT.md)。

## 5. 监控来源配置

| 类型 | `source_ref` 示例 | 说明 |
|---|---|---|
| `auto` | 可留空 | 自动使用本地目录和可用解析器；名称搜索可发现 GitHub 候选 |
| `github` | `microsoft/vscode` | 明确指定仓库的最新 Release |
| `winget` | `Microsoft.VisualStudioCode` | Windows Worker 精确查询 WinGet |
| `appcast` | `https://example.com/appcast.xml` | Sparkle/WinSparkle Feed |
| `json` | `https://example.com/update.json` | 配合 `version_path` |
| `html` | 页面 URL | 配合来源配置中的选择器/模式 |
| `catalog` | 可留空 | 使用已经采集的软件目录 |
| `manual` | 可留空 | 只保存人工版本，不自动联网 |

`auto` 和 `winget` 的监控、搜索任务都会发往 Windows 专用主题（`app/routing.py`），Linux Worker 不会领取。没有 Windows 节点时这些任务会积压；明确的 GitHub/Appcast/JSON/HTML/目录来源可由通用 Worker 处理。

## 6. Windows WinGet 节点

推荐 Linux/Docker 运行 PostgreSQL、NATS、API 和通用 Worker，另准备一台 Windows 10/11 或 Windows Server 节点运行 WinGet Worker。

在 Windows 节点：

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.lock.txt
```

编辑 `.env`，使用主服务的 PostgreSQL 和 NATS 地址：

```dotenv
DATABASE_URL=postgresql+asyncpg://radar:密码@私网数据库地址:5432/radar
NATS_URL=nats://radar_system:密码@私网NATS地址:4222
NATS_WORKER_URL=nats://radar_worker:worker密码@私网NATS地址:4222
TENCENT_ENABLED=false
QIHOO360_ENABLED=false
LENOVO_ENABLED=false
MICROSOFT_ENABLED=false
```

启动：

```powershell
.\scripts\start-windows-node.ps1
```

专用节点无需运行数据库迁移或创建初始账号。主服务的 PostgreSQL 和 NATS 必须可从节点私网访问；Compose 默认不发布 PostgreSQL 端口，NATS 默认只绑定回环地址，需要另行配置私网入口和访问控制。NATS 4222 不要直接暴露到公网。运行监控页会显示 Windows 监控、搜索和制品三个 Worker 的心跳。详细网络要求见[部署手册](docs/DEPLOYMENT.md)。

## 7. 横向扩容

通用版本检查：

```bash
docker compose up -d --scale resolver-worker=4
```

名称搜索：

```bash
docker compose up -d --scale search-worker=3
```

Excel 导入：

```bash
docker compose up -d --scale import-worker=2
```

API：

```dotenv
API_WORKERS=4
```

同一 JetStream durable consumer 下的 Pull Worker 会共享任务；数据库领取与状态变更使用行锁和 `SKIP LOCKED`，任务级和软件级租约用于防重复执行。

## 8. API 示例

外部系统批量接入请使用 [开放 API 标准接入文档](docs/OPEN_API_GUIDE.md)：覆盖定向名单当前版本、版本升级、三来源新软件发现、分页断点和真实响应。登录管理后台的“开放 API 管控 → 接口文档与批量调用”可打开在线文档、Swagger、下载 Python/Node.js 示例并复制调用命令。

OpenAPI：

```text
http://127.0.0.1:8000/soft/docs
```

核心接口（路径相对于 Base URL；本机为 `http://127.0.0.1:8000/soft`，正式为 `https://radar.ydsdoa.cn/soft`）：

```text
GET  /api/v1/library/import-template.xlsx
POST /api/v1/library/imports
GET  /api/v1/library/items
POST /api/v1/library/items
POST /api/v1/library/items/{id}/check
POST /api/v1/library/check-all
GET  /api/v1/library/items/{id}/history
POST /api/v1/search/resolve
GET  /api/v1/search/requests/{id}
GET  /api/v1/tasks
POST /api/v1/tasks/{id}/retry
POST /api/v1/tasks/{id}/cancel
GET  /api/v1/system/runtime-health
GET  /api/v1/quality/summary
GET  /api/v1/quality/reviews
POST /api/v1/quality/reviews/{id}/approve
POST /api/v1/quality/reviews/{id}/reject
POST /api/v1/quality/artifacts
GET  /api/v1/quality/artifacts
```

完整调用示例见 [docs/API_EXAMPLES.md](docs/API_EXAMPLES.md)。

## 9. 原创算法模块

项目包含五个可解释、可单元测试的算法模块：

1. **版本归一化与比较**：处理 `v1.2.3`、`Version: 1.2.3`、日期版本、预发布标记和混合文本。
2. **软件身份评分**：名称、别名、发布者、官网域名和来源身份共同评分。
3. **多来源证据融合**：综合来源可信度、身份匹配、新鲜度和跨源共识；低可信离群版本不能覆盖多个高可信一致来源。
4. **自适应调度**：根据历史更新速度、失败次数、优先级和抖动计算下一次检查时间。
5. **更新风险评估**：根据置信度、身份、来源强度、版本冲突、版本跨度和预发布状态决定自动通过或进入人工复核。

算法输出理由和分数，不是不可解释的黑盒。它们是本项目的原创工程实现；没有第三方独立基准或专利审查，因此文档不会宣称已被证明为行业第一或法律意义上的独家技术。

详见 [docs/ALGORITHMS.md](docs/ALGORITHMS.md)。

## 10. 生产环境检查

上线前至少完成：

- 替换所有 `CHANGE_ME`。
- 使用 HTTPS 并开启 `COOKIE_SECURE`。
- 限制 `TRUSTED_HOSTS`。
- PostgreSQL、NATS、导入目录和证据快照做定期备份。
- NATS 仅在私网开放。
- 配置 GitHub Token，降低名称搜索和 Release 查询的限流风险。
- 对腾讯/360 HTML 解析建立真实响应契约测试。
- 配置通知渠道并发送测试消息。
- 为通用 Webhook 配置独立签名密钥，并在接收端校验时间戳与 Delivery ID。
- 为制品验证目录设置独立磁盘配额和保留期；Windows 节点验收 Authenticode。
- 根据误报率调整复核风险阈值，明确高风险待办处理责任人。
- 检查系统设置中的服务心跳和上线检查。
- 配置 Prometheus 告警：API 不可用、失败任务堆积、通知死信、来源连续失败、Worker 心跳消失。

详细运维说明见 [docs/OPERATIONS.md](docs/OPERATIONS.md)。

## 11. 产品边界

- “商店首次发现”不等于软件在全球首次发布。
- GitHub 名称搜索结果是候选，不等于官方仓库。
- WinGet 查询依赖本机 winget 命令行可用性与版本清单更新节奏。
- 制品验证只做哈希、签名和静态元数据，不执行安装包，也不等同于恶意软件沙箱或绝对安全认证。
- 腾讯和 360 是 HTML 数据源，页面结构变化可能需要更新解析器。

## 12. 文档索引

- [按任务阅读全部文档](docs/README.md)
- [部署手册：Docker、原生 Windows 与专用节点](docs/DEPLOYMENT.md)
- [公网 HTTPS 部署](docs/PUBLIC_DEPLOYMENT.md)
- [架构设计](docs/ARCHITECTURE.md)
- [算法说明](docs/ALGORITHMS.md)
- [Excel 导入](docs/EXCEL_IMPORT.md)
- [API 示例](docs/API_EXAMPLES.md)
- [运维手册](docs/OPERATIONS.md)
- [安全说明](docs/SECURITY.md)
- [数据源说明](docs/SOURCE_NOTES.md)
- [产品研究](docs/PRODUCT_RESEARCH.md)
- [运行监控](docs/RUNTIME_MONITORING.md)
- [质量门禁与制品验证](docs/QUALITY_AND_ARTIFACTS.md)
- [Webhook 安全](docs/WEBHOOK_SECURITY.md)
- [验证报告](VALIDATION.md)
- [更新日志](docs/CHANGELOG.md)

## 13. 项目结构与开发

Python 3.12、FastAPI、SQLAlchemy async、Alembic、PostgreSQL 16 和 NATS JetStream 构成后端；前端为服务端模板与原生 JavaScript/CSS，无需 npm 构建。

| 路径 | 职责 |
|---|---|
| `app/main.py`、`app/config.py` | 应用装配、配置、启动校验 |
| `app/*api.py`、`app/external_api.py` | 管理端、开放数据与业务接口 |
| `app/models.py`、`alembic/` | 模型与数据库迁移 |
| `app/collectors/`、`app/scheduler.py` | 三来源采集与巡检 |
| `app/resolvers/`、`app/algorithms/` | 解析、身份与版本判断、证据融合、风险评分 |
| `app/workers/`、`app/tasks.py`、`app/messaging.py` | 消息投递、后台执行、租约与恢复 |
| `app/services/` | 定向名单、通知、制品、报表、来源健康与运行监控 |
| `app/templates/`、`app/static/` | 页面、静态资源、内置文档和 API 示例 |
| `deploy/`、`docker-compose.yml` | NATS 权限、Caddy、Prometheus 与容器编排 |
| `scripts/` | 启停、验证、备份和专项维护；不要批量执行未知修复脚本 |
| `tests/`、`docs/` | 回归与文档；原生数据及日志分别位于 `data/`、`logs/` |

Windows PowerShell 开发环境（仓库根目录）：

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m pip check
```

准备独立开发 `.env` 与 PostgreSQL 后：

```powershell
.\.venv\Scripts\python.exe -m alembic upgrade head
.\.venv\Scripts\python.exe -m app.cli bootstrap
.\.venv\Scripts\python.exe -m uvicorn app.entrypoint:app --host 127.0.0.1 --port 8000 --reload
```

此命令只启动 API，异步业务仍需要 NATS、Dispatcher 和对应 Worker；`scripts/run.ps1`、`scripts/run.sh` 同样只启动 API。完整本机栈按部署手册启动，不要同时再运行第二个开发 API。

```powershell
.\.venv\Scripts\python.exe -m pytest
git diff --check
```

`tests/conftest.py` 禁用测试中的真实 `.env` 加载。历史全量测试及平台差异见 [VALIDATION.md](VALIDATION.md)。运行依赖锁定在 `requirements.lock.txt`，测试入口为 `requirements-dev.txt`；Docker 不安装 pytest。升级时移除旧 `APP_VERSION` 覆盖值，版本唯一来源为 `app/version.py`。

应用宝固定名单版本监控、华军ID/页面类型接口映射与限速说明：[2026-10-28 使用说明](docs/YINGYONGBAO_CURATED.md)。
