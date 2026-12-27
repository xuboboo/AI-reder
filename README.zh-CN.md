# PC Software Radar

<p align="center">
  <img src="docs/assets/radar-banner-zh.svg" alt="PC Software Radar 软件雷达 — 每一次版本变化，都有迹可循。" width="1280" />
</p>

<p align="center">
  <strong>每一次版本变化，都有迹可循。</strong><br />
  自托管的 PC 软件发现、版本监控、证据复核与通知平台。
</p>

<p align="center">
  <a href="#快速开始"><img src="docs/assets/readme-quickstart-zh.svg" alt="快速开始" /></a>
  <a href="#文档导航"><img src="docs/assets/readme-docs-zh.svg" alt="文档导航" /></a>
</p>

<p align="center">
  中文 · <a href="README.md">English</a><br />
  <a href="#它盯哪些来源">来源</a> ·
  <a href="#能做什么">功能</a> ·
  <a href="#开放-api">开放 API</a> ·
  <a href="#版本真相如何把关">数据质量</a> ·
  <a href="#文档导航">文档导航</a> ·
  <a href="docs/CHANGELOG.md">更新日志</a>
</p>

**PC Software Radar 6.0.2（软件雷达）是一套自托管、多工作区的 PC 软件发现、版本监控、证据复核与通知平台。** 它持续巡检腾讯、360 和联想的在架软件目录，把列表里的变化拿回原始详情页核实，也能把 GitHub、WinGet、Appcast、JSON、HTML 数据源和你自己的 Excel/CSV 软件库汇入同一条时间线。每条结论都能追溯到当时的原始快照；有风险的变更会停在人工复核队列里，而不是悄悄覆盖已信任的版本。

它首先是监控与通知产品——不包含支付、计费、订单、套餐或结账逻辑。

## 它盯哪些来源

| 来源 | 软件雷达怎么读 |
| --- | --- |
| **腾讯软件中心**（`tencent`） | 活跃目录。列表巡检加详情页核实；严格模式下，列表接口报出的升级候选必须由详情页独立确认后，才会发布版本事件。 |
| **360 软件开放平台** | 活跃目录。聚合列表巡检并做尾部去重确认，详情页增强，死链验证与链接恢复。 |
| **联想应用商店**（`lenovo`） | 活跃目录。列表巡检加详情校验；优先复核让被关注的软件保持新鲜。 |
| **应用宝**（`yingyongbao`） | 在来源注册表中处于 active，但按人工导入使用：运营人员上传每日核对表；默认关闭自动采集（`YINGYONGBAO_ENABLED=false`、`YINGYONGBAO_MANUAL_IMPORT_ONLY=true`）。 |
| **你自己的软件库** | Excel/CSV 导入、手工条目，按配置的解析器持续检查。 |
| **解析器** | GitHub Releases（`github`）、WinGet（Windows 节点上的 `winget`）、`appcast`、`json`、`html`、`catalog`、`manual` 与 `auto`。 |

微软应用商店（Microsoft Store）已于 2026-10-11 下线并标记为 retired：保留采集器代码与历史归档，但实时调度、来源健康、通知和默认查询均排除它；历史记录可通过 `include_retired=true` 显式读取。

## 能做什么

| 你想完成的事 | 软件雷达如何帮忙 |
| --- | --- |
| **第一时间发现新收录的 PC 软件** | 按计划巡检腾讯、360、联想活跃目录。第一次完整巡检只建立来源基线，之后的商店新 ID、版本变化和元数据变化才形成事件；每次结果保留原始 HTML/命令输出、抓取时间与 SHA-256。[检测时效](docs/DETECTION_TIMELINE.md) |
| **带证据地跟踪更新** | 回到商品详情页确认变化，保留版本历史，并附上可随时打开的证据快照。[架构](docs/ARCHITECTURE.md) · [新软件发现验收](docs/DISCOVERY_ACCEPTANCE_20261026.md) |
| **导入自己的软件库** | 上传 `.xlsx`、`.xlsm` 或 `.csv`（支持中英文表头），合并重复条目，然后以异步方式执行单项、批量或全库检查。[Excel/CSV 导入](docs/EXCEL_IMPORT.md) |
| **跨来源搜索版本** | 可解释的版本搜索：GitHub Releases、WinGet、Sparkle Appcast、JSON 更新接口、可配置 HTML 提取器和已采集目录。结果展示候选版本、来源、新鲜度、可信度、身份匹配与共识。[算法说明](docs/ALGORITHMS.md) |
| **把信号从噪声里分出来** | 精度守卫、自适应调度、可解释的更新风险分和人工复核队列；待核实候选不会改写已信任版本，也不会发出版本发布通知。[质量门禁与制品验证](docs/QUALITY_AND_ARTIFACTS.md) |
| **让来源保持健康** | 所有 Worker 共享 PostgreSQL 中的来源状态：限速、冷却、半开恢复与熔断。遇到 403、验证码或 robots 限制时选择停止与冷却，不用换 IP 绕过。[来源健康](docs/SOURCE_HEALTH.md) |
| **把消息送到该收到的人手里** | 飞书、Telegram、ntfy 与通用 JSON Webhook；可按事件类型、来源、分类、关键词建立关注规则；数据库 Outbox 提供重试、退避、死信与人工重试。[签名 Webhook](docs/WEBHOOK_SECURITY.md) |
| **不运行安装包也能检查它** | 流式下载、体积限制、每次重定向的 SSRF 复检、SHA-256 对比，以及通过 Windows 节点读取 Authenticode 签名、证书和文件版本元数据；下载文件从不执行。[质量门禁与制品验证](docs/QUALITY_AND_ARTIFACTS.md) |
| **看见平台自己的状态** | 运行监控聚合服务心跳、任务积压、租约与耗时统计、通知投递、来源健康以及 PostgreSQL/NATS 指标；可选启用 Prometheus。[运行监控](docs/RUNTIME_MONITORING.md) |
| **通过 HTTP 接入** | 只读开放数据 API、证据接口、Webhook 订阅，以及 11 个业务组、119 项操作的角色感知业务 API。[开放 API 接入文档](docs/OPEN_API_GUIDE.md) |

## 架构一览

```mermaid
flowchart LR
    Client["浏览器 / API 客户端"] --> API["FastAPI API"]
    API --> DB[("PostgreSQL")]
    API -->|"创建任务"| Dispatcher["task-dispatcher"]
    Dispatcher --> NATS[["NATS JetStream"]]
    NATS --> Workers["import · bulk · resolver · search · artifact 等 Worker"]
    Workers --> Fusion["证据融合 · 复核队列 · 通知 Outbox"]
    Fusion --> DB
    Windows["Windows 节点 · WinGet Worker"] --> NATS
    Schedulers["采集 · 监控 · 来源健康调度器"] --> DB
    DB --> Notifier["notifier"]
    Notifier --> Channels["飞书 · Telegram · ntfy · Webhook"]
    DB --> Ops["heat · report · maintenance 等 Worker"]
```

PostgreSQL 是任务与目录状态的权威来源；NATS JetStream 负责持久化的任务投递、显式确认与 Pull Worker 横向扩容。Worker 使用租约、心跳、幂等键与维护进程恢复，异常退出也不会让任务永久卡住。

仓库随附的 Compose 共 20 个服务：默认 profile 运行 18 个，Prometheus（`observability`）和 Caddy（`https`）按需启用。`migrate` 与 `deployment-preflight` 只运行一次便退出。Windows WinGet Worker 是独立节点，不在默认 Compose 中。详见 [系统架构](docs/ARCHITECTURE.md)。

## 快速开始

| 组件 | 要求 |
| --- | --- |
| 宿主机 | Linux 主机，Docker Engine 与 Docker Compose v2。文档也提供原生 Windows 安装路径。 |
| 运行时 | 镜像内为 Python 3.12；管理台是服务端渲染的 HTML/CSS/JS，无需 npm 构建。 |
| 数据存储 | PostgreSQL 16 与 NATS 2.11 JetStream，均由 Compose 启动。 |
| 网络暴露 | API 默认只绑定 `127.0.0.1:8000`。公网使用请置于 HTTPS 反向代理之后；可选 `https` profile 启动 Caddy。 |
| 可选组件 | 用于 `winget` / `auto` 检查的 Windows 10/11 或 Windows Server 节点；`observability` profile 在 `127.0.0.1:9090` 提供 Prometheus。 |

### 启动整套服务

```bash
cp .env.example .env
python -c "import secrets; [print(secrets.token_urlsafe(48)) for _ in range(6)]"
```

启动前替换 `.env` 里所有 `CHANGE_ME` 占位值——启动自检会直接拒绝它们。必须设置：

| 变量 | 填什么 |
| --- | --- |
| `APP_SECRET_KEY` | 第一段随机密钥。 |
| `FIELD_ENCRYPTION_KEY` | 第二段随机密钥，用于加密数据库里保存的通知渠道凭据。 |
| `POSTGRES_PASSWORD` | 第三段随机密钥。 |
| `NATS_PASSWORD`、`NATS_WORKER_PASSWORD` | 第四、第五段随机密钥；两者必须不同。 |
| `NATS_URL`、`NATS_WORKER_URL` | 按 `.env.example` 给出的格式，分别用 `radar_system` 与 `radar_worker` 账号和上述 NATS 密码拼出的连接地址。 |
| `BOOTSTRAP_ADMIN_EMAIL`、`BOOTSTRAP_ADMIN_PASSWORD` | 初始 Owner 登录信息；密码使用第六段随机密钥。 |
| `TRUSTED_HOSTS` | 你的域名，另加 `127.0.0.1` 与 `localhost`。 |

本机 HTTP 使用 `ENVIRONMENT=development`、`COOKIE_SECURE=false` 与 `DASHBOARD_BASE_URL=http://127.0.0.1:8000/soft`。公网 HTTPS 则设置 `ENVIRONMENT=production`、`COOKIE_SECURE=true`、实际的 `DASHBOARD_BASE_URL`、`RADAR_DOMAIN` 与 `TRUSTED_HOSTS`。

```bash
docker compose config --quiet
docker compose up -d --build
docker compose ps -a
curl --fail http://127.0.0.1:8000/soft/api/v1/ready
```

打开 `http://127.0.0.1:8000/soft`，使用初始 Owner 账号登录。bootstrap 只创建不存在的账号；之后修改 `.env` 不会重置已有密码。

<details>
<summary><b>启用 HTTPS、Prometheus 或 Windows WinGet 节点</b></summary>

- **内置 HTTPS** —— DNS 已指向本机且 80/443 空闲时，运行 `docker compose --profile https up -d --build`。如果已有站点占用这两个端口，应复用它的反向代理并参考[子路径部署](docs/SUBPATH_DEPLOYMENT.md)，不要重复启动内置 Caddy。
- **Prometheus** —— 运行 `docker compose --profile observability up -d --build`；Prometheus 仅监听 `127.0.0.1:9090`，自身没有认证，不要直接暴露公网。
- **Windows WinGet 节点** —— 在 Windows 上安装 Python 3.12 与 `requirements.lock.txt`，将 `DATABASE_URL` 和 NATS 地址指向主栈的私网地址，然后运行 `.\scripts\start-windows-node.ps1`。`winget` 与 `auto` 检查发往 `windows` 任务通道，没有存活节点时会一直排队。该节点不在默认 Compose 中，详见[部署手册](docs/DEPLOYMENT.md)。

</details>

### 首次运行清单

首次验收请使用工作区所有者或管理员账号。登录后可先查阅[工作台使用指南](docs/WORKSPACE.md)，了解 16 个页面的入口、权限、快捷键和常见问题。

1. 打开 **运行监控**，确认 API、Dispatcher、调度器、各 Worker 与 Notifier 的心跳。
2. 打开 **数据源**，等待采集器完成一次完整巡检；基线是静默建立的，不会把历史软件播报成新软件。
3. 在 **批量导入** 上传一个小型 `.xlsx`/`.csv`，或从 `/api/v1/library/import-template.xlsx` 下载模板，然后检查几款软件。
4. 在 **开放 API 管控** 创建一个 API Key，调用 `GET /api/v1/open/sources`（部署在 `/soft` 下时使用 `GET /soft/api/v1/open/sources`） 验证外部访问。
5. 添加一个通知渠道并发送测试消息，然后按你关心的事件配置关注规则。

## 开放 API

**从你自己的工具读取目录。** 开放数据 API 读取的是已入库的数据，不会触发即时抓取。在管理台创建 API Key 后，用 `X-API-Key: <key>` 或 `Authorization: Bearer <key>` 发送。

```bash
curl -sS -H "X-API-Key: $RADAR_API_KEY" \
  "http://127.0.0.1:8000/soft/api/v1/open/listings?source=tencent&limit=5"
```

| 你需要什么 | `/api/v1/open` 下的接口 |
| --- | --- |
| API 元信息与限额 | `GET /meta` |
| 活跃来源与健康状态 | `GET /sources` |
| 目录条目 | `GET /listings`（过滤参数 `source`、`category`、`publisher`、`q`；`limit` 1–500） |
| 条目详情、历史 | `GET /listings/{listing_id}`、`GET /listings/{listing_id}/events` |
| 全局目录事件流 | `GET /events`（别名 `/events/targeted/updates`；offset 与 `cursor` 分页，以及 `resume_cursor`） |
| 归一软件实体 | `GET /software`、`GET /software/{software_id}`、`GET /software/{software_id}/events` |
| 定向监控名单 | `GET /targeted/software`、`/targeted/updates`、`/targeted/summary` |
| 证据快照 | `GET /evidence/{evidence_id}`、`GET /evidence/{evidence_id}/content` |
| 应用宝每日更新 | `GET /yingyongbao?updated_only=true`（也支持 `format=events`） |
| Webhook 订阅 | `GET`/`POST /subscriptions`、`DELETE /subscriptions/{id}`、`POST /subscriptions/{id}/test` |

分页响应使用统一信封（`items`、`total`、`limit`、`offset`、`has_more` 与游标字段）。只读 Key 使用 `catalog:read` scope；默认每 Key 每小时 1,200 次请求（`OPEN_API_RATE_LIMIT_PER_HOUR`，`0` 关闭限流），超限返回 `429` 并带 `Retry-After`。目录事件流覆盖三个自动采集的 PC 商店；应用宝使用独立接口。`API_DOCS_ENABLED` 开启时，Swagger UI 在 `/soft/docs`，OpenAPI schema 在 `/soft/openapi.json`。

如需写入和运维操作，`/api/v1/open/business` 提供 11 个业务组的 119 项角色感知操作，覆盖监控库、导入、搜索、任务、质量复核、定向名单、通知、报表与来源管理等。它需要 `full` Key 并满足对应工作区角色权限。接入方法见[开放 API 接入文档](docs/OPEN_API_GUIDE.md)与[业务 API 操作](docs/BUSINESS_API_OPERATIONS.md)。

## 版本真相如何把关

**一次更新在有证据同意之前只是候选。** 商店列表是信号，但列表上的版本号不一定等于软件真实发布版。PC Software Radar 把观察与确认分开：

- **证据快照优先。** 每次成功抓取可保存原始 HTML 或命令输出，以及 URL、抓取时间、HTTP 状态、Content-Type、选定的响应头和 SHA-256；事件可以一路回溯到这份证据。
- **腾讯双通道确认。** 腾讯列表接口可能给粗版本号（如 `9.5`），详情页却给完整构建号（如 `9.2.72.1001`）。`TENCENT_VERSION_DECISION_MODE` 支持 `legacy`、`shadow`、`strict`。`strict` 模式下，升级候选先被单独记录，只有在两次不同的全量采集中都由详情通道确认后，才成为可信版本并进入正式流程；列表与详情不一致时候选标记为 `conflict`，不发布更新事件。`app/config.py` 的默认值是 `shadow`，需要显式设置 `strict` 才启用严格确认。
- **粗细写法兼容不算冲突。** 两种写法共享前导版本元组时（如 `5.6` 与 `5.6.2.100`）视为可兼容证据；完全对不上的新旧版本才是冲突。
- **小游戏运行时噪声保持安静。** 腾讯 `c16` 游戏目录里大量微信小游戏壳共享同一个运行时版本（`2.8`、`1.8.85.127`、`2.8.88.127`），它不是产品自身的发布版。`EVENTS_SUPPRESS_TENCENT_MINIGAME_VERSIONS=true`（默认）会静默采纳这些壳版本号，不发 `store_version_changed`；`c16` 里真正的游戏更新仍照常播报。
- **死链先核实，页面恢复后再还原。** 360 详情地址若跳到 404 页面（或返回 404），第一次只是“疑似”：每日链接校验会在延迟后复核，只有两次读取都为死链时才清空 `detail_url`。默认校验间隔 24 小时、并发 4、复核等待 2 秒；恢复通道独立运行，每 6 小时一轮、每源每批 1,000 条。当采集器的新鲜详情抓取确认某个已清空链接的页面恢复正常时，会立即写回链接，并清除旧的死链戳记与 `detail_error`。
- **软 404 壳页需要两轮确认。** 360 或腾讯详情页返回软 404 壳页时先落戳，不立即判死；连续两轮软 404 才清空链接。之后的真实详情验证会清除陈旧戳记。内部事件流默认隐藏链接已确认失效的行，传入 `include_dead=true` 才会显示。

结果是：目录保留已验证的值，记录冲突候选供人工查看，并且只在满足当前证据标准时报告更新。代价是刻意的：仅有列表证据、未经确认的升级不会被播报。细节见[算法说明](docs/ALGORITHMS.md)与[质量门禁与制品验证](docs/QUALITY_AND_ARTIFACTS.md)。

## 更多用法

### 导入 Excel / CSV 软件库

在 **批量导入** 上传 `.xlsx`、`.xlsm` 或 `.csv`。最小只需一列 `软件名称`；推荐列包括发布者、官网、来源类型与标识、当前版本、检查间隔（15–43,200 分钟）、优先级、标签、别名、通知开关与版本通道。导入由 `import-worker` 异步处理；默认限额 25 MB、200,000 行，可通过 `.env` 调整，错误行保留行号与原因。同来源同标识的同名条目会合并，首次成功检查只建立基线，不会发布更新通知。[Excel/CSV 导入](docs/EXCEL_IMPORT.md) · [API 示例](docs/API_EXAMPLES.md)

### 跟踪应用宝每日核对表

应用宝按人工维护的固定名单工作：在 **软件动态** 上传每日全量核对表（`核对汇总`、`全部核对结果`）后，版本更新会进入动态流与独立接口。部署时保持 `YINGYONGBAO_ENABLED=false` 与 `YINGYONGBAO_MANUAL_IMPORT_ONLY=true`；手工导入、版本事件与独立接口照常可用，自动巡检则被刻意关闭，直到单独完成共存与并发验收。独立接口为 `GET /api/v1/open/yingyongbao?updated_only=true`，复用 `catalog:read` Key。[应用宝部署与使用](docs/YINGYONGBAO_DEPLOYMENT.md) · [每日导入与接口](docs/YINGYONGBAO_DAILY_API.md) · [固定名单版本监控](docs/YINGYONGBAO_CURATED.md)

### 保持来源健康

所有 Worker 共享 PostgreSQL 中的来源状态：请求预算、RPM/并发上限、冷却、健康分与冷却历史都在一处，分布式实例不会各自独立重试。`429` 优先遵守 `Retry-After`；403、验证码挑战与 robots 限制进入阻断或冷却状态，不靠轮换 IP 或反爬绕过继续请求；5xx、超时与解析失败达到阈值后触发熔断。冷却结束通过半开探测，并沿 10% → 30% → 60% → 100% 渐进恢复。管理员可以立即探测、手工冷却、暂停、设为维护或调整限值。[来源健康](docs/SOURCE_HEALTH.md) · [来源说明](docs/SOURCE_NOTES.md)

### 复核风险更新与静态检查安装包

证据融合形成可解释的更新风险分：单一弱来源、身份匹配不足、可信来源冲突、大幅主版本跳跃或预发布版本会进入复核队列，不直接替换已信任版本。Owner/Admin 可查看全部原始证据，带备注批准、拒绝或忽略；批准会在同一事务中更新版本、创建正式事件并写入通知 Outbox。制品验证以流式下载、体积限制和逐次重定向 SSRF 复检保护下载过程，计算 SHA-256，并可在 Windows Worker 上读取 Authenticode 签名者、证书与文件版本元数据；安装包从不执行，已下载文件按保留策略清理。[质量门禁与制品验证](docs/QUALITY_AND_ARTIFACTS.md)

### 通知与签名 Webhook

配置飞书、Telegram、ntfy 或通用 JSON Webhook，再按事件类型、来源、分类与关键词创建关注规则。Notifier 读取数据库中的持久化 Outbox，带幂等键、指数退避、最大尝试次数、死信状态和人工重试；渠道凭据在数据库中加密保存。通用 Webhook 支持渠道级或全局 HMAC-SHA256 签名，`X-Radar-Signature` 覆盖时间戳与唯一 Delivery ID，还支持可选 Bearer Token 与带防重放的参考接收器。[Webhook 安全](docs/WEBHOOK_SECURITY.md) · [安全说明](docs/SECURITY.md)

### 监控平台自身

独立的 **运行监控** 页面聚合 API、Dispatcher、调度器、Worker 和 Notifier 的心跳，展示任务积压、最老等待、过期租约、成功率与 P50/P95 耗时；读取 NATS 的 `/healthz`、`/varz`、`/jsz`，PostgreSQL 连接与锁指标，通知投递状态，以及 6 小时至 7 天的趋势和自动刷新。它会为服务缺失、积压、投递失败、来源冷却、数据库与 NATS 健康生成告警，并可一键复制不含凭据的诊断 JSON。[运行监控](docs/RUNTIME_MONITORING.md)

### 横向扩容与 Windows 节点

只有任务投递走 NATS JetStream：同一 durable consumer 下的 Worker 共享工作，数据库领取使用行锁与 `SKIP LOCKED`，任务/软件级租约和心跳防止重复执行。用 Compose 扩容：

```bash
docker compose up -d --scale resolver-worker=4
docker compose up -d --scale search-worker=3
docker compose up -d --scale import-worker=2
```

在 `.env` 设置 `API_WORKERS=4` 扩容 API。`winget` 与 `auto` 检查必须有在线的 Windows Worker；Linux Worker 不会领取 `windows` 通道。[系统架构](docs/ARCHITECTURE.md) · [部署手册](docs/DEPLOYMENT.md)

## 安全与边界

PC Software Radar 面向单个运营方的工作区自托管，角色分为 Owner、Admin、Viewer。账号由 Owner 创建，没有公开注册流程。密码使用 Argon2，会话使用 HttpOnly Cookie，并带 CSRF 防护与登录尝试限流。API Key 只保存哈希、仅在创建时显示一次明文，并携带权限范围；`catalog:read` Key 无法访问内部端点。通知渠道凭据使用 Fernet 加密存入数据库。启动期密钥自检、运行时镜像的非 root 用户 `10001`、默认仅回环监听的端口与受限的 NATS 账号，都是部署默认值的一部分。

自动化活动保持克制、有边界：遵守 robots 规则与每来源请求预算；遇到 `403`、`429` 或验证挑战会停止当前通道；不轮换 IP、不伪造身份、不绕过验证。来源冷却、健康与请求记账在所有 Worker 间共享。

| 边界 | 实际含义 |
| --- | --- |
| 商店首次发现 ≠ 全球首发 | 雷达报告的是在它监控的目录中首次出现，不是软件在全球的发布时刻。 |
| GitHub 名称搜索是候选 | 搜索结果不会自动成为官方仓库；身份来源会被评分并展示。 |
| 配置的检查间隔不是端到端 SLA | 检测时效取决于调度、详情预算、来源冷却与确认轮次。 |
| 风险分是可解释的工程规则 | 不是第三方基准测试结论，也不是法律意义上的独家技术认证。 |
| 静态制品检查不是恶意软件沙箱 | 哈希、签名与元数据检查不执行安装包，也不等同于绝对安全认证。 |
| 腾讯和 360 是 HTML 数据源 | 页面改版可能需要更新解析器；回归夹具保护已知布局。 |
| 应用宝优先人工导入 | 在完成文档规定的共存工作之前，自动巡检保持关闭。 |

## 升级

版本号的唯一来源是 `app/version.py`；升级时移除旧的 `APP_VERSION` 覆盖值。保留原有密钥、`.env`、PostgreSQL 数据卷、NATS 数据以及快照和导入卷——不要从本地检出覆盖它们。备份数据库与 `.env` 后更新代码并重新构建：

```bash
docker compose build
docker compose up -d
curl --fail http://127.0.0.1:8000/soft/api/v1/ready
```

一次性 `migrate` 服务会在 API 启动前执行 `alembic upgrade head`。`docker compose ps -a` 应显示 `api`、`db`、`nats` 健康、Worker 全部在线；`migrate` 与 `deployment-preflight` 以退出码 0 结束属于正常。迁移完成本身不代表后台 Worker 已经运行新代码；请重建整套栈，并在 **运行监控** 检查服务心跳。备份、维护窗口、升级验收与回滚见[运维手册](docs/OPERATIONS.md)；首次安装或原生 Windows 安装见[部署手册](docs/DEPLOYMENT.md)。

任何影响交付的代码或文档改动，都应在源快照上运行统一验收入口：

```bash
python scripts/check_acceptance.py
```

它依次检查依赖、前端状态测试、完整测试收集与执行（零失败/错误/跳过），并要求运行前后的源码摘要一致。通过后生成的 `outputs/acceptance/<run>/summary.json` 只证明那一个源快照；`docs/` 里带日期的报告是历史证据，不等于当前线上状态。

## 文档导航

| 目标 | 指南 |
| --- | --- |
| 从空白 Linux 服务器上线 | [服务器部署完整步骤](docs/SERVER_DEPLOYMENT.md) |
| Docker、原生 Windows、首次业务验收 | [部署手册](docs/DEPLOYMENT.md) · [公网 HTTPS](docs/PUBLIC_DEPLOYMENT.md) · [子路径部署](docs/SUBPATH_DEPLOYMENT.md) |
| 备份、升级与回滚 | [运维手册](docs/OPERATIONS.md) |
| 理解组件与数据流 | [系统架构](docs/ARCHITECTURE.md) |
| 版本身份、融合、调度与风险 | [算法说明](docs/ALGORITHMS.md) |
| 通过 Excel/CSV 导入软件 | [Excel/CSV 导入](docs/EXCEL_IMPORT.md) |
| 从其他服务调用接口 | [开放 API 接入文档](docs/OPEN_API_GUIDE.md) · [业务 API 操作](docs/BUSINESS_API_OPERATIONS.md) |
| 了解证据质量与可信度 | [质量门禁与制品验证](docs/QUALITY_AND_ARTIFACTS.md) |
| 保护账号与 Webhook | [安全说明](docs/SECURITY.md) · [Webhook 安全](docs/WEBHOOK_SECURITY.md) |
| 了解来源与检测时效 | [来源说明](docs/SOURCE_NOTES.md) · [来源健康](docs/SOURCE_HEALTH.md) · [检测时效](docs/DETECTION_TIMELINE.md) |
| 监控运行时健康 | [运行监控](docs/RUNTIME_MONITORING.md) |
| 交付应用宝每日核对表 | [部署与使用](docs/YINGYONGBAO_DEPLOYMENT.md) · [每日导入与接口](docs/YINGYONGBAO_DAILY_API.md) |
| 检查本地交付要求 | [统一验收说明](docs/ACCEPTANCE_GATE.md) |
| 浏览全部文档 | [文档导航（完整版）](docs/README.md) |
| 查看最近变化 | [更新日志](docs/CHANGELOG.md) |

## 面向开发者

后端为 Python 3.12、FastAPI、SQLAlchemy async、Alembic、PostgreSQL 16 与 NATS JetStream；管理台使用服务端模板与原生 JavaScript/CSS，没有前端打包器。运行依赖锁定在 `requirements.lock.txt`，测试入口为 `requirements-dev.txt`（Docker 运行时镜像不安装 pytest）。

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m pip check
```

准备独立的开发 `.env` 与 PostgreSQL 后，执行迁移并启动 API。以下命令只启动 API——异步业务仍需 NATS、Dispatcher 与对应 Worker：

```powershell
.\.venv\Scripts\python.exe -m alembic upgrade head
.\.venv\Scripts\python.exe -m app.cli bootstrap
.\.venv\Scripts\python.exe -m uvicorn app.entrypoint:app --host 127.0.0.1 --port 8000 --reload
```

完整本机栈请使用上面的 Compose 快速开始，不要再并行启动第二个开发 API。运行回归与验收入口：

```powershell
.\.venv\Scripts\python.exe -m pytest
.\.venv\Scripts\python.exe scripts\check_acceptance.py
```

最近一次在 Windows 快照上运行的完整验收（2026-12-24）为 **1,452 项测试通过、0 失败、0 错误、0 跳过**。仅限 Windows 的进程句柄与 PowerShell 守护测试在 Linux 上会被跳过，属预期；[验证记录](VALIDATION.md)保留了更早的测量值及其适用范围。

| 目录 | 职责 |
| --- | --- |
| `app/main.py`、`app/config.py`、`app/entrypoint.py` | 应用装配、带校验的配置与子路径入口 |
| `app/*_api.py`、`app/api.py`、`app/open_api.py` | 管理端、监控库、热度、质量、运行监控、开放数据与业务接口 |
| `app/collectors/`、`app/scheduler.py` | 腾讯、360、联想、应用宝与 WinGet 采集器及商店调度 |
| `app/resolvers/`、`app/algorithms/` | 来源解析、身份、证据融合、调度与复核评分 |
| `app/workers/`、`app/tasks.py`、`app/messaging.py` | JetStream 任务投递、Worker、租约、恢复与维护 |
| `app/services/` | 定向名单、通知、制品、报表、来源健康与运行监控 |
| `app/templates/`、`app/static/` | 管理台页面、静态资源、内置文档与 API 示例 |
| `deploy/`、`docker-compose.yml`、`Dockerfile` | NATS 权限、Caddy、Prometheus 与容器拓扑 |
| `scripts/` | 启停、验证、备份与专项维护工具；不要批量执行未知修复脚本 |
| `tests/`、`docs/` | 回归测试、通用手册、带日期的审计报告与验收证据 |

## 贡献者

感谢每一位贡献代码、文档、测试与运维反馈的人。仓库历史记录的主要贡献者为 **xuboboo** 与 **Radar Ops**。

## 许可证

[MIT](LICENSE) © 2026 PC Software Radar contributors。
