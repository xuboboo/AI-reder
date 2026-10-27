# PC Software Radar 6.0.2 · 自托管软件监控与通知平台

当前审计与验收：[docs/AUDIT_20261011.md](docs/AUDIT_20261011.md)、[VALIDATION.md](VALIDATION.md)。

PC Software Radar 是一套面向 Windows/PC 软件的**新软件发现、版本更新监控、证据溯源与通知平台**。它持续扫描腾讯、360 和联想的 active 软件目录，通过 Windows 节点 WinGet 查询版本，也能导入你自己的 Excel/CSV 软件清单，按计划或手工检查每款软件的最新版本。

本项目专注监控与通知，不包含支付、计费、套餐或订单逻辑。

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
- `notifier`
- `maintenance-worker`

PostgreSQL 是任务和业务状态的权威来源；JetStream 负责持久化投递、显式确认和横向扩容。任务使用租约、心跳、幂等键与维护进程恢复，避免 Worker 异常退出后永久卡住。

## 3. Docker 快速部署

### 3.1 复制配置

```bash
unzip pc-software-radar-ultimate-v6.zip
cd pc-software-radar-ultimate-v6
cp .env.example .env
```

生成独立随机值：

```bash
python -c "import secrets; print(secrets.token_urlsafe(48))"
python -c "import secrets; print(secrets.token_urlsafe(48))"
python -c "import secrets; print(secrets.token_urlsafe(32))"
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
BOOTSTRAP_ADMIN_PASSWORD=高强度密码
TRUSTED_HOSTS=["你的域名","127.0.0.1","localhost"]
```

本机 HTTP：

```dotenv
ENVIRONMENT=development
COOKIE_SECURE=false
DASHBOARD_BASE_URL=http://127.0.0.1:8000
```

公网 HTTPS：

```dotenv
ENVIRONMENT=production
COOKIE_SECURE=true
DASHBOARD_BASE_URL=https://radar.example.com
RADAR_DOMAIN=radar.example.com
TRUSTED_HOSTS=["radar.example.com"]
```

### 3.2 启动

```bash
docker compose up -d --build
```

启用 Prometheus：

```bash
docker compose --profile observability up -d --build
```

启用内置 Caddy HTTPS：

```bash
docker compose --profile https up -d --build
```

打开：

```text
http://127.0.0.1:8000
```

查看状态：

```bash
docker compose ps
docker compose logs -f api task-dispatcher resolver-worker artifact-worker notifier
```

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

WinGet 任务只会发往 Windows 专用主题，Linux Worker 不会误领。

## 6. Windows WinGet 节点

推荐 Linux/Docker 运行 PostgreSQL、NATS、API 和通用 Worker，另准备一台 Windows 10/11 或 Windows Server 节点运行 WinGet Worker。

在 Windows 节点：

```powershell
Set-ExecutionPolicy -Scope Process Bypass
.\scripts\setup-windows.ps1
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

NATS 4222 应只通过内网、VPN 或安全组开放，不要直接暴露到公网。系统设置页会显示 Windows Worker 心跳。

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
http://127.0.0.1:8000/docs
```

核心接口：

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
