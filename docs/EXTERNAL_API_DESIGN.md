# 对外数据 API 契约设计（EXTERNAL API DESIGN）

状态：设计稿（未实施）。本文是外部消费方的完整契约：端点、参数、响应 schema、错误码、限流额度与依据、认证与 Key 生命周期、安全约束与验收条件。
修订：2026-10-20 按评审意见修订 12 处（4 项 blocking：tombstone 可见性、/metrics 暴露面与隧道门、证据保留期契约、scope 三态自洽），见第 2/3.3/4.1/6.8/6.9/7/8/12 节。

事实基础：开放数据 API 骨架已提交（`app/open_api.py`，前缀 `/api/v1/open`，提交 c95d005），但**当前生产进程（uvicorn 127.0.0.1:8000，2026-10-17 启动）尚未加载这些路由**——实测 `GET /openapi.json` 与 `GET /api/v1/open/meta` 均 404，`GET /api/v1/health` 200。上线需要一次受控重启。生产库 `api_keys=0`（勘察数据），尚无外部消费方，因此本设计**可以直接修订契约**（新增游标、统一错误封装、订阅），不存在兼容包袱。

## 1. 目标与范围

**释放的能力**（全部落在 `/api/v1` 版本化前缀下）：

| 能力 | 端点 | 数据来源 |
| --- | --- | --- |
| 来源列表与健康 | `GET /api/v1/open/sources` | `source_registry` + `source_states` |
| 目录搜索/列表 | `GET /api/v1/open/listings` | `store_listings`（活跃 3 源，生产 76,823 行，勘察数据） |
| 应用详情 | `GET /api/v1/open/listings/{id}` | 同上 |
| 软件实体（跨源归一） | `GET /api/v1/open/software`、`/software/{id}` | `software_entities`（生产 87,673 行，勘察数据） |
| 版本历史（单应用/跨源） | `GET /api/v1/open/listings/{id}/events`、`/software/{id}/events` | `discovery_events` |
| 版本更新事件流（增量游标） | `GET /api/v1/open/events` | `discovery_events`（生产 94,160 行，勘察数据） |
| 新软件流 | 同上，`event_type=store_first_seen` | 同上 |
| 下架事件（tombstone） | 同上，`event_type=store_disappeared` | 同上 |
| 溯源/证据 | `GET /api/v1/open/evidence/{id}`、`/evidence/{id}/content` | `evidence_snapshots`（生产 615,779 行，勘察数据） |
| 事件订阅（webhook） | `GET/POST/DELETE /api/v1/open/subscriptions` | 复用 `watch_rules` + `notification_channels(webhook)` + `notification_outbox` |
| 探活 | `GET /api/v1/ping`（免认证） | 无库访问 |
| 契约自描述 | `GET /openapi.json`、`GET /docs` | FastAPI schema |

**明确不暴露**（内部管理面，保持 JWT + CSRF，`catalog:read` Key 在内部端点一律 403，`app/security.py:174-180`）：`/api/v1/api-keys`、`/channels`、`/watch-rules`、`/watchlist`、`/audit-logs`、`/system/*`、`/crawl/*`、`/library/*`、`/quality/*`、`/heat/*`、per-workspace 监控库数据（`app/open_api.py:15-16`）。

**`/metrics` 必须单独点名**：代码路径是"仅当配置了 `ADMIN_API_KEY` 才校验"（`app/main.py:203` `if settings.admin_api_key:`），而当前 `.env` **没有** `ADMIN_API_KEY`（`grep -c "^ADMIN_API_KEY" .env` = 0）且 `metrics_enabled` 缺省 True（`app/config.py:510`）——本机实测 `curl http://127.0.0.1:8000/metrics` 无任何凭据返回 **200**，内含库规模与服务健康数据。这不是已受保护的面，而是上线门前必须处置的口子（清单见第 2 节）。

"零暴露"的准确口径：**内部端点数据零暴露**（Key + 角色双重挡住），**路由结构暴露**由 `/openapi.json` 的 schema 裁剪约束（第 8 节：schema 只保留开放路径）。

**版本策略**：破坏性变更才升 `/v2`；加性变更（新增可选字段/枚举值/查询参数）在 v1 内直接提供，消费方必须容忍未知字段。弃用时提前 90 天在 `/api/v1/open/meta` 与文档公告，临近关停响应附 `Deprecation` / `Sunset` 头，过期返回 410。

## 2. 挂载与运行方式

- 全部挂载在现有 FastAPI `app.main:app`（`app/open_api.py` 的 `APIRouter(prefix="/api/v1/open")` 已挂载，`app/main.py:107` 附近 `app.include_router(open_router)`），随 `uvicorn app.main:app --host 127.0.0.1 --port 8000` 上线，公共流量走既有 Caddy/Cloudflare 反代。
- 新增 `GET /api/v1/ping`、`GET /docs`、`GET /api/v1/open/*` 新端点同样挂在该 app 上；不需要新进程、新端口。
- Key 签发 CLI 经 `.venv/Scripts/python.exe -m app.cli api-key …` 直连 `DATABASE_URL` 执行（argparse 子命令，`app/cli.py` 既有风格），不占用 HTTP 端口。

**公网隧道前置检查清单（上线门，逐项通过才允许把 Caddy/Cloudflare 隧道指向本服务）**——当前 `.env` 含 `ENVIRONMENT` 键（实测第 12 行存在；评审指出其值为 development），`production_errors` 的强制项（`cookie_secure` 生产强制 True、`trusted_hosts` 生产强制非 `["*"]`，`app/config.py:694-701`，勘察材料）全部未生效，`TrustedHostMiddleware` 实际按 `["*"]` 放行（`app/main.py:104`）：

1. `ADMIN_API_KEY` 必须设置（使 `/metrics` 的 Bearer 校验生效），或设 `METRICS_ENABLED=false` 直接关掉——二选一，验收标准是**未带凭据 `GET /metrics` 不得 200**（当前实测 200）；
2. `TRUSTED_HOSTS` 收敛为实际对外域名，不得保持 `["*"]`；
3. 评估切 `ENVIRONMENT=production`（连带强制 `cookie_secure` 与启动告警）；若保持 development，须在运维记录中显式接受该偏差；
4. 实现约束先合入：全局中间件的 `Cache-Control: no-cache` 改为 `response.headers.setdefault(...)`（现状 `app/main.py:127` 无条件覆盖路由已设的头——`app/main.py:193` favicon 设的 `public, max-age=86400` 即被覆盖的现成反例），否则 6.9 的证据缓存头与 CSP sandbox 落不了地；
5. `/openapi.json` schema 裁剪先合入（第 8 节），避免内部 API 地图随 schema 公开；
6. 上线前复验：`curl -D - http://127.0.0.1:8000/metrics` 未带凭据 → 401/404；带 `X-API-Key` 访问任一内部管理端点 → 403。

- 上线顺序（受控窗口内）：`alembic upgrade head` → 重启 api 服务（当前进程早于 c95d005，重启后才加载 open 路由）→ `curl /openapi.json` 与 `/api/v1/open/meta` 验证 200。生产存续期严禁 `scripts/start-windows.ps1` 非 PlanOnly（会先杀全部 15 个服务）。

## 3. 认证与 API Key 生命周期

### 3.1 传输与格式

- 仅认请求头：`X-API-Key: psr_…` 或 `Authorization: Bearer psr_…`（`app/security.py:117-133` 的 `extract_api_key`）。**Key 永不出现在 URL/查询串**。
- Key 格式沿用现状：`psr_` 前缀 + `secrets.token_urlsafe(36)`（约 216 bit 熵，`app/api.py:1732`）。库内存 `prefix`（前 12 字符，供人眼识别）+ `key_hash`（SHA-256 全量哈希，唯一索引，`app/models.py:216-226`）。
- **明文仅在签发响应中返回一次**，事后不可检索（落库只存哈希，`app/api.py:1738`）。

### 3.2 常数时间比较（验收条件，需小改 `app/security.py`）

现状 `_load_active_api_key`（`app/security.py:207-216`）用 SQL 等值查询命中候选行。设计修订为：

1. 按 `key_hash` 等值查出候选行（唯一索引选择子，输入已单向哈希，无逐字节 oracle）；
2. 命中后用 `hmac.compare_digest(hash_api_key(raw), row.key_hash)` 复核；
3. 未命中路径对固定哑哈希执行同一 `hmac.compare_digest` 再抛 401，两条路径耗时拉平（与登录防枚举的 dummy argon2 同一手法，`app/api.py:205-211`）；
4. 401 文案统一为"无效 API Key"，不区分"不存在/已过期/已吊销"，防 Key 枚举。

### 3.3 Scope 模型

| scope | 能力 | 说明 |
| --- | --- | --- |
| `catalog:read` | 全部开放读端点（第 1 节除订阅写操作外） | 发给外部消费方的默认 scope；被一切内部端点拒绝 |
| `catalog:webhook` | `catalog:read` 的**全部能力** + 订阅管理（创建/删除/测试） | 新增常量 `API_KEY_SCOPE_CATALOG_WEBHOOK`（`app/models.py:203-205` 旁） |
| `full` | 超集：开放 API 全部 + 内部端点（以签发者身份） | 仅内部运维用，**不给外部** |

scope 校验点（**两处都要改，缺一不可**）：

1. `get_open_api_key`（`app/security.py:236-255`）的放行条件从现有的"`catalog:read` 或 `full` 之一"（`security.py:254` 的双值判断）改为 **`catalog:read` / `catalog:webhook` / `full` 三者其一放行**——否则只有 `catalog:webhook` 的 Key 连自己的订阅端点前置依赖都过不了（403），scope 表就自相矛盾；
2. 订阅写端点在此之上额外要求 `catalog:webhook` 或 `full`。

配套改动：内部签发面的 `ApiKeyCreate.scope` 现为 `Literal["full", "catalog:read"]`（`app/schemas.py:404`），必须同步扩为三值；CLI 的 `--scope` 参数做同一白名单校验。验收用例见第 12 节（webhook Key 能读 `/events`、能管订阅、打内部端点仍 403）。

### 3.4 签发 / 启用 / 吊销（备注名）

**CLI（新增，运维执行）**——`app/cli.py` 增加 `api-key` 子命令组：

```bash
# 签发（明文只打印这一次）；--workspace-slug 缺省为引导工作区
.venv/Scripts/python.exe -m app.cli api-key create \
    --workspace-slug default --name "示例下载站" \
    --scope catalog:read [--expires-days 365]

.venv/Scripts/python.exe -m app.cli api-key list [--all]        # 含已吊销，显示备注名/prefix/last_used_at
.venv/Scripts/python.exe -m app.cli api-key enable <key_id>     # 重新启用
.venv/Scripts/python.exe -m app.cli api-key revoke <key_id> [--drop-subscriptions]
# revoke 置 is_active=false；--drop-subscriptions 同时停用该 Key 名下订阅（见 7.4）
```

**内部管理面**（JWT + CSRF，仅 OWNER/ADMIN）：`GET/POST /api/v1/api-keys`、`DELETE /api/v1/api-keys/{id}` 已存在（`app/api.py:1716-1765`），补一个 `POST /api/v1/api-keys/{id}/enable` 与 CLI 的 enable 对应。全部写操作走 `write_audit`（`api_key.created/revoked/enabled`），可经 `GET /api/v1/audit-logs` 追溯。

`name` 即备注名（String(160)），必填；审计与 Key 列表都以 `name + prefix` 呈现，绝不回显完整 Key。

## 4. 限流

### 4.1 额度与依据

| 维度 | 额度 | 依据 |
| --- | --- | --- |
| 每 Key 总量 | **1200 次/小时**（默认，`app/config.py:84` `open_api_rate_limit_per_hour`） | 采集节奏为小时级（tencent/qihoo360 60 分钟、lenovo 120 分钟一轮，勘察数据 config.py:88/185/225），外部数据新鲜度上限≈小时级，秒级轮询无意义；一次全天增量（约 1,500 事件 ≈ 3 页）+ 数百次详情查询远在额度内；固定整点窗口让 `Reset` 可预期 |
| 单页上限 | `limit ≤ 500`（硬上限） | 现有校验 `open_api.py:143`；防单请求拖库（76,823 行目录一次拉完需 154 页，天然摊平压力） |
| 订阅数量 | 每 Key ≤ 10 条（新增配置） | 每 webhook 是一条持久出站投递管线，需封顶防滥用 |
| 304 响应 | **不计费**（响应侧补偿扣减，见下） | 高频轮询场景鼓励条件请求（GitHub 同策略） |

**304 免计费的实现机制**——现有计数流程在认证依赖内先扣后答并独立 commit（`app/security.py:258-263`），彼时响应码未知，所以不在计数处判断（无法实现），而是**响应侧补偿**：全局中间件（第 2 节要求改造 `Cache-Control` 的同一处）发现"开放端点 + `request.state` 标记已计数 + 响应 304"时，对 `api_key_rate_windows` 做一次 `-1` 扣减（仅当 `window_started_at` 仍是当前窗口且计数 > 0；补偿 commit 失败则放弃并记日志，与现有 fail-open 精神一致）。

**计费口径（写进对外文档）**：401/403 **不计费**（发生在记账步之前，`security.py:249-255`）；429 **计入**（超限请求本身已递增计数）；304 经补偿后不计费；其余响应一律计费。

算法为**按 Key 固定整点小时窗口**，窗口与 `X-RateLimit-Reset` 均按 **UTC 整点**对齐（`utcnow().replace(minute=0,…)`，`app/security.py:292`）。对北京时间消费方：UTC 与北京相差整 8 小时，北京时间每个整点同样是窗口边界（例：UTC 03:00–04:00 窗口 = 北京 11:00–12:00）。DB 表 `api_key_rate_windows` 记账（`app/security.py:278-307`），跨重启、多副本成立。已知固定窗口边界可通过约 2 倍突发——本 API 是防护性上限而非精确计费（代码注释同义，`security.py:287-288`），且目录数据无写操作风险，接受该折中；文档如实告知消费方"整点重置"。

### 4.2 响应头与 429

所有 `/api/v1/open/*` 响应（含 429）携带：

```
X-RateLimit-Limit: 1200          # 窗口额度
X-RateLimit-Remaining: 1147      # 本窗口剩余
X-RateLimit-Reset: 1760924400    # 窗口重置的 Unix 秒（UTC 整点，见 4.1）
```

超限返回 `429` + `Retry-After: <秒>`（已实现，`security.py:269-274`）+ 与统一错误封装同形的 body `{"detail":{"code":"rate_limited",...}}`。实现方式：`_consume_rate_window` 返回当前计数，依赖项写入 `request.state`，全局中间件对 open 路径补头；304 免计费走 4.1 的响应侧补偿扣减。IETF `RateLimit`/`RateLimit-Policy` 结构化头仍是草案（2026-05 的 draft-11），v1 不发，只发事实标准的 `X-RateLimit-*`。

## 5. 通用契约

### 5.1 响应封装

- 所有 datetime 经 `UTCJSONResponse` 序列化为 UTC + `Z` 后缀（`app/main.py:37-47`）。
- **列表响应统一信封**（扩展现有 `OpenPage`，`app/schemas.py:504-510`）：

```json
{
  "generated_at": "2026-10-20T03:00:00Z",
  "total": 76823,
  "limit": 50,
  "offset": 0,
  "next_cursor": null,
  "latest_cursor": "v2lnaXQ…",
  "has_more": true,
  "items": [ … ]
}
```

  - `generated_at`：服务端生成时刻（每次响应都有，满足"响应带生成时间"）。
  - offset 模式：`total/limit/offset` 有效；cursor 模式：`total/offset` 为 `null`（避免大范围 count，Zalando #254），`next_cursor` 有效。
  - `latest_cursor`：事件类端点恒定给出——数据集当前末尾的增量游标，供客户端首次同步后记账（见 5.3）。
- 详情/单对象响应外层统一 `{"generated_at": "…", <资源字段…>}`。

### 5.2 分页硬上限

`limit` 默认 50，`ge=1, le=500`；`offset ge=0`。越界返回 `422`（FastAPI 校验，文档明示）。不做静默 clamp——对外契约宁可显式报错。翻页期间过滤参数不一致不校验（offset 模式是浏览语义，接受漂移；增量语义一律走 cursor，见下）。

### 5.3 增量游标（事件流专用）

- 游标是不透明字符串：`base64url("v1:<created_at 的 Unix epoch 微秒>:<event_id>")`——**携带完整微秒精度**（PG `timestamptz` 与 `utcnow` 均为微秒精度），恢复谓词 `(created_at, id) > (cursor_ts, cursor_id)` 严格大于，不做毫秒截断（截断会把游标事件本身及同毫秒前缘事件重放一遍，违背"不重"）。解析失败 → `400 invalid_cursor`。游标无服务端状态、无 TTL。
- 排序键为复合单调键 `(created_at, id)`，杜绝 `sort=updated` 重排导致的漏读/重读（GitHub 文档警告的情形）。同微秒多事件靠 `id` 决胜。
- 消费方仍须按 `event_id` 幂等去重：增量拉取本身已严格不重不漏，但 webhook 投递是 at-least-once 语义（outbox 重试），两条通道都要求幂等。
- **同步配方**（写进文档）：
  1. 首次全量：`GET /events?limit=500&offset=…`（desc 浏览）或直接 `GET /events?cursor=<latest_cursor 首次取自 /meta 或任一响应>` 从头拉；
  2. 循环 `GET /events?cursor=<next_cursor>&limit=500` 直到 `has_more=false`；
  3. 此后周期性（建议 ≥5 分钟）带上次 `next_cursor` 取增量；游标落后过多（>7 天）建议重新全量。
- `store_disappeared` 事件即**下架 tombstone**：条目 `is_active=false` 后详情端点 404（`open_api.py:85-89`），tombstone 事件内嵌的 listing 摘要是消费方获取该条目终态的唯一渠道；消费方必须据之下架本地数据。`store_first_seen` 即新软件信号（detail 页核验后才播报，勘察数据 collector_runner.py:3335）。

### 5.4 统一错误封装与状态码

开放面（`/api/v1/open/*`、`/api/v1/ping`）所有错误统一：

```json
{ "detail": { "code": "listing_not_found", "message": "条目不存在或已下架" } }
```

现状 `{"detail":{"code","message"}}` 只覆盖 `open_api.py:71-72` 手工抛出的部分；FastAPI 默认 422/405/500 仍是别的形状。设计：注册 app 级异常处理，凡请求路径以 `/api/v1/open` 或 `/api/v1/ping` 开头，把 `RequestValidationError`、`HTTPException`（含字符串 detail，如 `security.py:251/255/272`）与兜底 500 全部映射为上述结构（`code` 从状态/异常推导，消息沿用现有中文文案），并带 `X-Request-ID`。内部 API 维持现状不改。

| 状态码 | `code` | 场景 |
| --- | --- | --- |
| 200 | — | 成功 |
| 304 | — | 条件请求命中（见 5.5） |
| 400 | `unknown_source` / `invalid_cursor` / `unsafe_webhook_url` / `invalid_request` | 参数与业务校验失败（现有 `unknown_source`，`open_api.py:79-82`） |
| 401 | `unauthorized` | 缺 Key / Key 无效 / 过期 / 吊销（统一文案防枚举）；带 `WWW-Authenticate: ApiKey` |
| 403 | `forbidden` | Key 有效但无所需 scope |
| 404 | `listing_not_found` / `software_not_found` / `evidence_not_found` / `subscription_not_found` | 资源不存在**或**已不可见（下架/退役源条目统一 404，不泄露存在性） |
| 405 | `method_not_allowed` | 开放面全部只读 + 订阅三操作，其余方法拒绝 |
| 409 | `subscription_limit_reached` / `duplicate_name` | 订阅数超每 Key 上限；订阅名与同工作区既有订阅/内部规则或渠道重名（创建前预检，并发兜底捕 IntegrityError 转 409） |
| 410 | `evidence_expired` | 证据原文超出 30 天保留期已被清理（元数据仍可查，见 6.9） |
| 422 | `validation_error` | 查询参数/请求体校验失败（FastAPI 422 转形） |
| 429 | `rate_limited` | 超配额，带 `Retry-After` |
| 500 | `internal_error` | 兜底，不回显内部细节（堆栈只进日志） |
| 503 | `service_unavailable` | 依赖库不可用（如迁移未跑） |

### 5.5 条件请求（轮询省配额）

- 单对象端点（`/listings/{id}`、`/software/{id}`、`/evidence/{id}`）：`ETag = "<content_fingerprint 或 max(last_seen_at)+id 的 sha256 前 16 字节hex>"`；请求带 `If-None-Match` 命中则 304（空 body）。
- 列表/事件流：v1 不提供集合 ETag（集合易变，语义易踩坑），靠 cursor + `generated_at`。
- 304 不消耗限流配额（4.1，响应侧补偿）。
- 同发 `If-Modified-Since` 与 `If-None-Match` 时按 HTTP 语义 ETag 优先。

### 5.6 CORS 与浏览器直连

v1 **明确不开启 CORS**（现状无 CORSMiddleware，`app/main.py:103-104` 仅 GZip + TrustedHost，维持不动）：本 API 面向**服务端集成**（下载站后端、同步任务、CI），不支持浏览器跨域直连——同源策略拦截是预期行为，不视为缺陷。若未来出现浏览器直连需求，另立受限 origin 白名单方案评审，不带凭证、不回显任意 Origin。

## 6. 端点参考

除 `/api/v1/ping`、`/openapi.json`、`/docs` 外全部需要 `X-API-Key`/`Bearer psr_`（`catalog:read` 及以上）。字段均为**白名单输出**（第 9 节）：下表没有的字段一律不出现在响应里。

### 6.0 探活与契约自描述

**`GET /api/v1/ping`**（新增，免认证、免限流、不查库）

- 响应 200：`{"pong": true, "version": "6.0.2", "generated_at": "…Z"}`
- 用途：反代/消费方探活。与现有 `/api/v1/health`（内部，同样免认证）并存；`/healthz` 不存在（实测 404），不新增别名。

**`GET /openapi.json`**：OpenAPI 3.1 schema，受 `api_docs_enabled`（`app/config.py:85`，默认 true）开关；`securitySchemes` 登记 `ApiKeyHeader`（`APIKeyHeader(name="X-API-Key")` 已声明于 `app/security.py:229-233`，锁图标自动出现）。

**`GET /docs`**（新增）：Swagger UI，**只加载本地 vendor 资产**（`app/static/vendor/swagger-ui/`）——全局 CSP `script-src 'self'` 禁止 CDN（`app/main.py:93-99` 注释），这是 Swagger UI 此前被关掉的唯一原因；本地化后重开 `docs_url`。

### 6.1 `GET /api/v1/open/meta`

API 元信息（已存在，`open_api.py:92-109`）。响应：

```json
{
  "app_name": "…", "app_version": "6.0.2",
  "auth": "X-API-Key 或 Authorization: Bearer <psr_ 开头的 API Key>",
  "rate_limit_per_hour": 1200,
  "endpoints": ["…全部开放端点…"],
  "generated_at": "…Z"
}
```

### 6.2 `GET /api/v1/open/sources` —— 来源列表

已存在（`open_api.py:112-133`）。无参数。返回数组（非分页，最多 3 项）：

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `source` | str | `tencent` / `qihoo360` / `lenovo`（仅活跃源，`app/source_registry.py` ACTIVE_SOURCES；microsoft 已退役不出现） |
| `name` / `short_name` | str | 展示名 |
| `health_status` | str\|null | `unknown/healthy/degraded/cooldown/half_open/blocked/disabled/maintenance` |
| `last_success_at` / `consecutive_failures` | datetime\|int | 采集健康线索 |

错误码：无（恒 200）。消费方应以 `source` 值为其它端点 `source` 参数的唯一合法取值。

### 6.3 `GET /api/v1/open/listings` —— 目录搜索/列表

已存在（`open_api.py:136-167`），扩展 `publisher` 过滤。

| 参数 | 类型 | 说明 |
| --- | --- | --- |
| `q` | str ≤200 | 名称模糊匹配（`ILIKE`，`like_escape` 转义） |
| `source` | str | 见 6.2；非法值 `400 unknown_source` |
| `category` | str | 精确匹配 |
| `publisher` | str | 发行者精确匹配（新增） |
| `limit`/`offset` | int | 默认 50 / 0，上限 500 |

item schema = 现有 `OpenListingOut`（`app/schemas.py:444-457`）：`id, source, store_item_id, name, publisher_claimed, version_claimed, category, license_type, icon_url, detail_url, software_id, first_seen_at, last_seen_at`。排序 `last_seen_at` 降序。外层信封见 5.1。

### 6.4 `GET /api/v1/open/listings/{listing_id}` —— 应用详情

已存在（`open_api.py:170-173`）。在 6.3 的 item 字段上追加 `os_claimed, description, store_date`（现有 `OpenListingDetailOut`，`schemas.py:460-463`）。支持 ETag/304。**不输出** `raw_metadata`、`pending_version_bump`、`content_fingerprint`、`download_reference`（白名单外）。

错误：`404 listing_not_found`（含已下架/退役源，不区分）。

### 6.5 `GET /api/v1/open/listings/{listing_id}/events` —— 单应用版本历史

已存在（`open_api.py:176-212`），增加游标支持与 `evidence` 引用（见 6.8 的事件 item）。参数：`event_type`（四值枚举，`app/models.py:30-34`）、`limit/offset`（≤500）、`cursor`（可选，语义同 5.3）。排序 `created_at` 降序（offset 模式）。

### 6.6 `GET /api/v1/open/software` 与 `GET /api/v1/open/software/{id}`

列表已存在（`open_api.py:277-321`）：`q`（归一名模糊）、`verification_status`（`candidate/reviewing/verified/rejected`）、`limit/offset`。item：`id, canonical_name, publisher, verification_status, confidence, first_seen_at, last_seen_at, listing_count`。

**详情（新增）**：`{"generated_at", id, canonical_name, publisher, verification_status, confidence, first_seen_at, last_seen_at, listings: [6.3 的 item…]}`——一次拿到该实体的全部源内条目。注意实体归一目前较松（同名多 sid 各自成实体，勘察数据），`canonical_name` 不保证全局唯一，消费方应以 `id` 为锚。

错误：`404 software_not_found`。

### 6.7 `GET /api/v1/open/software/{id}/events` —— 跨源版本历史（新增）

`SoftwareEntity` 下的全部条目事件按时间合并，参数/事件 item 同 6.5；这是"该软件（跨腾讯/360/联想）的版本历史"视图。

### 6.8 `GET /api/v1/open/events` —— 全局事件流（增量游标）

已存在（`open_api.py:215-274`），**本设计的核心扩展**：加游标模式、`generated_at`、`latest_cursor`、事件 item 附证据引用。

| 参数 | 说明 |
| --- | --- |
| `q` / `source` / `event_type` | 同前 |
| `since` / `until` | `created_at` 时间窗（offset 模式用） |
| `cursor` | 出现即进入增量模式（5.3） |
| `limit` / `offset` | ≤500 / ≥0 |

事件 item schema（`OpenEventOut` 扩展，`schemas.py:466-473`）：

```json
{
  "id": "uuid",
  "event_type": "store_version_changed",
  "old_version": "2.1.1.8", "new_version": "2.1.1.9",
  "changed_fields": ["version_claimed"],
  "created_at": "…Z",
  "evidence_id": "uuid 或 null",
  "listing": { "id", "source", "store_item_id", "name", "publisher_claimed",
               "version_claimed", "category", "license_type", "icon_url",
               "detail_url", "software_id", "first_seen_at", "last_seen_at" }
}
```

`event_type` 四类即四条业务流：`store_first_seen`＝新软件流、`store_version_changed`＝版本更新流、`store_metadata_changed`＝元数据变更、`store_disappeared`＝下架 tombstone。近 30 天量级（勘察数据）：metadata 37,110 / first_seen 4,535 / version 580 / disappeared 33——新软件与版本事件是低频高价值流，小时级轮询 + 游标完全覆盖。

**可见性修订（本设计的必改项，否则 tombstone 承诺落空）**：现有 `open_events` 把 `StoreListing.is_active.is_(True)` 硬编码进 join 条件（`app/open_api.py:233-236`），而下架动作恰是把 `is_active` 置 false，因此 `store_disappeared` 事件永远查不出来。本机只读 SQL 实测（`.venv/Scripts/python.exe` + `app.db.SessionLocal`，只读 SELECT）：生产库 `discovery_events` 中 `STORE_DISAPPEARED` 共 **33** 条，按 `open_events` 现条件（join listing + `is_active` + 活跃源）可见 **0** 条。改动约定：

- `/events` 与 `/software/{id}/events` **去掉 `is_active` 过滤，保留 `source ∈ ACTIVE_SOURCE_KEYS`**——事件流是历史事实账本，必须包含已下架条目的事件；
- `/listings`、`/listings/{id}`、`/listings/{id}/events` 维持仅活跃可见（`_visible_listing` 对下架条目 404 不变，`open_api.py:85-89`）；
- 两条规则并存不矛盾：**事件流可见终态，详情端点拒绝**。tombstone 事件内嵌的 listing 摘要（上方 schema）就是消费方获取该条目终态字段的唯一渠道；
- 上线前用 33 条存量数据验证"修订后事件流可见 33 条"（第 12 节）。

事件 `id` 是 UUID：消费方按 `event_id` 幂等去重，**不得**按 `created_at` 排序假设事件因果（防噪管线可能批量放行）。

### 6.9 `GET /api/v1/open/evidence/{evidence_id}` 与 `/content` —— 溯源/证据（新增）

**元数据端点**：

```json
{ "generated_at": "…Z",
  "id": "uuid", "event_id": "uuid 或 null",
  "source": "tencent", "url": "https://…",
  "fetched_at": "…Z", "http_status": 200,
  "content_type": "text/html", "sha256": "…", "size_bytes": 48213 }
```

**内容端点** `/evidence/{id}/content`：返回快照原文（落库 gzip，`app/services/snapshots.py:18-30`，存储于 `data/snapshots/<source>/<YYYY/MM/DD>/<sha256>.<suffix>.gz`，服务端解压后输出）。这是本地文件流式输出，**无任何出站请求，不涉及 SSRF**。

**内容可用期契约（30 天）**：快照文件由 maintenance 工作器按 `snapshot_retention_days=30`（`app/config.py:463`）每 12 小时清理（`app/workers/maintenance.py:926-947` `prune_snapshot_files`，调度点 :1035），而 `evidence_snapshots` 行永久保留——不写清这一点，同一 id 会出现"元数据 200、内容恒 404"的隐性矛盾。契约口径：**原文自 `fetched_at` 起保证 30 天可取**（接近到期不承诺），过期后内容端点返回 **`410 evidence_expired`**（与 404 `evidence_not_found` 区分：行在文件无 = 410，行不在 = 404）；元数据端点永久可用，且响应含 `available_until`（= `fetched_at + 30 天`）供消费方在窗口内自觉缓存。选此而非"被事件引用的快照豁免清理"，理由：`discovery_events` 永久保留意味着豁免等于无限期存储，取证用途集中在事件发生后的短窗口复核，30 天足够且不给磁盘增长开无底洞。

响应头：

- `Content-Type`：白名单化快照值，缺省 `application/octet-stream`；
- `ETag: "<sha256>"`，支持 `If-None-Match` 304；
- `Cache-Control: public, max-age=86400, immutable`——**依赖第 2 节第 4 条中间件 `setdefault` 改造**，否则被全局 `no-cache` 覆盖（`app/main.py:127`，favicon 同病 `app/main.py:193`）；
- `Content-Disposition: attachment; filename="<sha256>.<原后缀>"` 与 `Content-Security-Policy: sandbox`——快照原文是**第三方商店页 HTML**，挂公网域名后等于在自家域托管外部可控内容；全局 CSP（`script-src 'self'`，`app/main.py:128-131`）已挡脚本与外发表单、`nosniff` 已有（`app/main.py:121`），但仍可被样式注入/钓鱼式伪装，强制下载 + `sandbox` 作为补充条款（同样需要中间件不覆盖，见第 2 节第 4 条）。

**白名单红线**：`storage_path`（服务器路径）、`response_headers`（上游原始头，可能含内部代理痕迹）永不输出。

错误：`404 evidence_not_found`（行不存在）、`410 evidence_expired`（超保留期）。取证链路：事件 item 的 `evidence_id` → 元数据 → 原文（30 天内），消费方可独立复核"我们为什么说这个版本变了"；更久远的复核以元数据 + sha256 存证为准。

## 7. 事件订阅（webhook）

已有设施直接复用（不重造投递管线）：`watch_rules`（按事件类型/来源/分类/关键词过滤，`app/models.py:614-630`）→ webhook 通知渠道（`channel_type=webhook`，`models.py:101-106`）→ `notification_outbox`（SKIP LOCKED 认领 + 指数退避至 DEAD + 崩溃恢复）→ HMAC 签名出站（`app/services/notifications.py:360-397`）。开放 API 只新增一层**面向 Key 的订阅管理壳**。

### 7.1 端点（scope：`catalog:webhook` 或 `full`）

| 方法/路径 | 用途 |
| --- | --- |
| `GET /api/v1/open/subscriptions` | 列出本 Key 名下订阅（id、过滤条件、url 脱敏显示、enabled、创建时间） |
| `POST /api/v1/open/subscriptions` | 创建：`{"name", "url", "event_types": [...], "sources": [...], "categories": [...], "keywords": [...]}`；`signing_secret` 由**服务端生成**并在响应中返回一次（消费方保存用于验签），不接受客户端自带密钥 |
| `DELETE /api/v1/open/subscriptions/{id}` | 删除（软删：停用关联 rule/channel） |
| `POST /api/v1/open/subscriptions/{id}/test` | 投递一条 `ping` 测试事件到 `url`，返回投递结果 |

错误：`400 unsafe_webhook_url`、`409 subscription_limit_reached`（>10 条/Key）、`409 duplicate_name`（订阅名与同工作区既有订阅/内部规则或渠道重名——`watch_rules` 与 `notification_channels` 均有 `UNIQUE(workspace_id, name)`（`app/models.py:616`、`:597`），创建前先预检重名，并发窗口捕 `IntegrityError` 转 409，绝不裸 500）、`404 subscription_not_found`、`422 validation_error`。Key 的 `is_active=false` 后订阅端点 401，投递随 Key 吊销联动停止（7.4）。

### 7.2 出站信封与签名（与既有内部 webhook 完全一致）

```json
{ "type": "pc_software_radar.event", "version": "1",
  "delivery_id": "…", "created_at": "1760924400",
  "data": { "event_id", "event_type", "event_name", "source", "source_name",
            "store_item_id", "software_id", "name", "publisher", "category",
            "old_version", "new_version", "store_date", "detected_at",
            "detail_url", "dashboard_url", "changed_fields", "watch_rule" } }
```

**时间字段按现有实现如实写**：`created_at` 是 **Unix 秒字符串**（`str(int(time.time()))`，`app/services/notifications.py:369-371`），不是 ISO-Z——7.2 不做"改管线发 ISO"的顺手变更，契约照实描述；`X-Radar-Timestamp` 头同为该 epoch 秒字符串。头：`X-Radar-Signature: v1=<hex>`，HMAC-SHA256 的签名输入就是 **`<timestamp 字符串> + "." + raw_body`**（`notifications.py:377-379`）。消费方文档给出验签示例（重算比对、先回 2xx 再异步处理、按 `event_id` 幂等、不假设顺序）。

### 7.3 SSRF 防护（验收条件，硬约束）

订阅 `url` 是服务端要主动请求的外部输入，必须走既有 `app/services/url_safety.py` 全链路，**默认 `allow_private_networks=False`，不提供绕过开关**：

1. **scheme 白名单**：仅 `http`/`https`，其余一律拒绝（`validate_url_syntax`，`url_safety.py:27-28`）；
2. **请求前 host 校验**：拒绝 `localhost`、`*.localhost`、`.local`（`url_safety.py:32-33`）；字面量 IP 必须 `is_global`——环回（127/8、::1）、私有（10/8、172.16/12、192.168/16）、链路本地（169.254/16 含云元数据 169.254.169.254）、保留与组播地址全被拒（`url_safety.py:41`）；
3. **DNS 解析后复核**：域名解析出的每个地址再过同一步（`ensure_safe_source_url`，`url_safety.py:46` 起），防 DNS rebinding 首跳；
4. **连接后逐跳复核**：每次重定向重新校验目标，最多 5 跳（`assert_post_connect_safe` + `safe_get`，`url_safety.py:76-128`；webhook 发送已按此实现，`notifications.py:360-397`）。

该约束与现有采集/webhook 同源同实现；新增订阅端点只是把创建时的 URL 接到同一 `validate_url_syntax`（创建期拒绝）+ 发送期既有的逐跳校验（运行期兜底）。

### 7.4 生命周期联动

- 迁移给 `notification_channels` 与 `watch_rules` 各加 `created_by_api_key_id`（nullable FK → `api_keys.id ON DELETE SET NULL`，见第 10 节），订阅创建时记录归属。
- **双控制面防误伤**：内部管理面的 `/channels`、`/watch-rules` 改删端点（`app/api.py:1323/:1343` 渠道、`:1420/:1438` 规则——现只校验 workspace、无归属校验）必须对 `created_by_api_key_id` 非空的行拒绝改删，返回 409 并提示"该渠道/规则由外部订阅持有，请走 `api-key revoke --drop-subscriptions` 或先删除对应订阅"——否则运营在面板上误删一个渠道就静默掐断外部投递（停用后投递确实会停，`notifications.py:580` 发送期检查 `is_enabled`，行为正确但无告警）。
- `api-key revoke --drop-subscriptions` 或内部管理面吊销时，把该 Key 名下 rule/channel `is_enabled=false`，outbox 中该渠道 pending 行不再投递。

## 8. OpenAPI 与文档发现

- `/openapi.json`：已具备（`api_docs_enabled` 默认开），安全方案 `ApiKeyHeader` 已登记。新增端点全部用 Pydantic response_model 声明，schema 自动完整。
- **schema 裁剪（必改）**：所有 router 挂同一 app（`app/main.py:105-110`），默认 `app.openapi()` 会把 `/api/v1/api-keys`、`/channels`、`/watch-rules`、`/audit-logs`、`/system/*`、`/crawl/*` 等全部内部路由的路径/参数/响应模型枚举进 schema——等于把内部 API 地图随隧道公开。实现：覆写 `app.openapi()`，`paths` 只保留 `/api/v1/open/*`、`/api/v1/ping` 与 schema 自身，**内部路由保持挂载不动、只从 schema 剔除**。`/docs` 展示的即裁剪后 schema。
- `/docs`：恢复并本地化（6.0）。`redoc_url` 保持关闭（内部模板资产引入无收益）。
- 人读文档：本文 + `docs/` 下新增 `EXTERNAL_API_QUICKSTART.md`（鉴权示例、同步配方、验签示例；后续实施任务）。

## 9. 安全约束与白名单策略

1. **响应字段白名单**：外部输出只经 `Open*Out` 系列 Pydantic 模型（`app/schemas.py:438-510`）序列化——`raw_metadata`、`pending_version_bump`、`content_fingerprint`、`download_reference`、`storage_path`、`response_headers`、任何 workspace/monitoring 数据没有字段通道，结构性不可泄露。新增端点一律"先定义 Out 模型、再写路由"，禁止直接 `dict(row)`。
2. **内部端点数据零暴露、结构受控暴露**：第 1 节清单；`catalog:read`/`catalog:webhook` Key 打内部端点一律 403（`security.py:174-180` 已实现并有注释背书）；内部路由的**结构**（路径/参数/模型）不在 `/openapi.json` 中出现（第 8 节 schema 裁剪）。Key 泄露的最坏影响 = 只读目录数据 + 该 Key 自己的 webhook 投递。
3. **ID 不枚举**：资源 id 为 UUID v4（`models.py` 各主键 `uuid4`）；不存在与不可见统一 404（5.4）。
4. **SSRF**：见 7.3（订阅 URL）；证据内容端点为纯本地文件读，无出站请求。
5. **SQL**：全部经 SQLAlchemy 参数绑定（现有代码即如此，`open_api.py` 无字符串拼 SQL）；模糊查询经 `like_escape`。
6. **日志**：Key 只以 `prefix` 出现；审计事件（签发/启用/吊销/订阅增删）入 `audit_logs`。
7. **错误信息最小化**：500 不回显内部细节；401 文案统一防枚举（3.2）。

## 10. 数据模型与迁移

**不新增表**——订阅复用 `watch_rules` + `notification_channels`，限流复用 `api_key_rate_windows`，事件/证据复用既有表。

新增 1 个迁移（命名沿用 `YYYYMMDD_NNNN_slug.py`，当前头 `20261019_0018_api_key_scopes`，实测 `alembic heads`）：

- `alembic/versions/20261020_0019_open_subscription_provenance.py`
  - `notification_channels` 增加 `created_by_api_key_id String(36) NULL`，FK `api_keys.id ON DELETE SET NULL`，索引 `ix_notification_channels_created_by_key`；
  - `watch_rules` 同样增加；
  - `downgrade` 反向删除。PG 线库当前落后一个迁移（`alembic current` = 20261009_0017，实测），上线窗口先 `upgrade head`。

## 11. 配置键（进 `app/config.py`，缺省安全）

| 键 | 缺省 | 说明 |
| --- | --- | --- |
| `open_api_rate_limit_per_hour` | `1200` | （已有，`config.py:84`）每 Key 小时配额 |
| `api_docs_enabled` | `True` | （已有，`config.py:85`）`/openapi.json` + `/docs` 开关；只暴露结构不含数据 |
| `open_api_subscriptions_enabled` | `True` | （新增）外部订阅功能总开关；False 时订阅端点 404 |
| `open_api_max_subscriptions_per_key` | `10` | （新增）每 Key 订阅上限 |

新增键缺省即安全（订阅可整体关闭、数量封顶）；不新增任何 `allow_private_networks` 类绕过键。

## 12. 测试与验收清单

- 基线：`.venv/Scripts/python.exe -m pytest tests/test_open_api_v1.py -q` → 15 passed（本次实测）。
- 新增契约测试（实施时）：
  - ping 免认证；无 Key/坏 Key/无 scope 三态 401/403 与 `WWW-Authenticate`；错误封装统一形状（含 422 转形）；
  - **scope 三态**：仅 `catalog:webhook` 的 Key 能读 `/events`、能增删订阅、打内部端点仍 403（回归 `security.py:254` 放行条件与 `schemas.py:404` Literal 扩展）；
  - **游标增量**：不漏事件、严格无重放（微秒精度谓词 `(created_at,id) >` 严格大于，含同微秒事件用例）；消费方侧 `event_id` 幂等去重另测；
  - **tombstone**：先对生产存量跑只读验证——`STORE_DISAPPEARED` 33 条在修订后的 `/events` 条件下全部可见（本设计修订前实测现条件可见 0 条），再以测试库造下架场景断言"事件流出现、详情 404"并存；
  - 证据端点字段白名单（断言无 `storage_path`/`response_headers`）；过期快照 410 `evidence_expired`；内容响应头断言实际值：`Cache-Control: public, max-age=86400, immutable`、`Content-Disposition: attachment`、`Content-Security-Policy: sandbox`（验证中间件 `setdefault` 改造后未被覆盖）；
  - 429 头三件套 + `Retry-After`；304 补偿扣减后计数回落；
  - 订阅重名 409 `duplicate_name`；内部 `/channels`、`/watch-rules` 改删外部持有行返回 409；
  - 订阅 URL 的 SSRF 用例（`http://`、`file://`、`localhost`、`127.0.0.1`、`169.254.169.254`、`10.0.0.1`、解析到私网域名——全部 400）；Key 吊销（`--drop-subscriptions`）后订阅停止投递；
  - **schema 裁剪**：`/openapi.json` 的 `paths` 不含任何 `/api/v1/open`、`/api/v1/ping`、`/docs` 之外的路径。
- schema 一致性按 `tests/test_schema_parity_v11.py` 模式跑迁移链对比（迁移 0019 落地后必须绿）。
- 上线验收：第 2 节隧道前置清单逐项通过（含**未带凭据 `GET /metrics` 返回 401/404**——修订前实测 200）→ 受控重启 → `GET /openapi.json` 200 且 `securitySchemes` 含 ApiKeyHeader、`GET /api/v1/open/meta` 200、`GET /api/v1/ping` 200、签发测试 Key 走通一轮增量同步。

---

## 后记（2026-10-28，/soft 子路径部署后）

本设计稿为历史契约文档；现行接入文档以 [OPEN_API_GUIDE.md](OPEN_API_GUIDE.md) 为准。正文中的行号与本机地址均为成文时快照，现状差异：

- 应用现以 `app.entrypoint:app` 挂载在 `APP_ROOT_PATH`（默认 `/soft`）前缀下：本机为 `http://127.0.0.1:8000/soft/`，生产为 `https://radar.ydsdoa.cn/soft/`。正文出现的 `/metrics`、`/openapi.json`、`/docs` 等根路径在实际部署中分别为 `/soft/metrics`、`/soft/openapi.json`、`/soft/docs`。
- `/metrics` 已按第 2 节改造为 fail-closed：未配置 `ADMIN_API_KEY` 时直接 404，配置后需 `Authorization: Bearer <key>`；`deploy/nginx-soft.conf` 与 `deploy/Caddyfile` 还在公网层拦截 `/soft/metrics`。
- `/soft/openapi.json` 通过 FastAPI 的 `root_path` 机制自动注入 `servers: [{url: "/soft"}]`，Swagger「Try it out」在前缀下开箱即用；schema 仅裁剪保留 `/api/v1/open` 与 `/api/v1/ping` 路径。
- 页面路由（`/soft/`、`/soft/login`、`/soft/favicon.ico`、`/soft` 跳转）已支持 HEAD，可供 uptime 探测器使用。
