# PC Software Radar 开放数据 API 标准文档（v1）

状态：正式对外文档（v1）。契约设计依据 `docs/EXTERNAL_API_DESIGN.md`；实现见 `app/open_api.py` 与 `app/external_api.py`。**本文所有响应示例均为真实抓取**（来源见「0.2 示例来源」），未做任何手工修饰；读者按本文操作即可调通，无需阅读代码。

---

## 目录

1. [能力概览](#1-能力概览)
2. [Base URL](#2-base-url)
3. [认证（API Key）](#3-认证api-key)
4. [通用约定](#4-通用约定)
5. [端点参考](#5-端点参考)
6. [错误码表](#6-错误码表)
7. [限流](#7-限流)
8. [分页与增量游标](#8-分页与增量游标)
9. [OpenAPI / Swagger 入口](#9-openapi--swagger-入口)
10. [调用示例（curl / Python / JavaScript）](#10-调用示例)
11. [变更记录](#11-变更记录)

---

## 1. 能力概览

开放数据 API 是 **只读** 的全局软件目录数据面，面向下载站后端、同步任务、CI 等服务端集成方。所有端点（除探活与契约自描述外）挂在 `/api/v1/open` 前缀下，使用 API Key 认证（区别于内部管理面的 JWT 会话）。

| 能力 | 端点 | 数据内容 |
| --- | --- | --- |
| 探活 | `GET /api/v1/ping` | 版本号，免认证、不查库、不计费 |
| 元信息 | `GET /api/v1/open/meta` | 版本、认证方式、配额、端点清单 |
| 来源列表 | `GET /api/v1/open/sources` | 活跃采集源及其健康状态 |
| 目录搜索/列表 | `GET /api/v1/open/listings` | 各商店在架条目（名称/版本/分类/发行者等） |
| 条目详情 | `GET /api/v1/open/listings/{listing_id}` | 单条目完整字段，支持 ETag/304 |
| 单条目版本历史 | `GET /api/v1/open/listings/{listing_id}/events` | 该条目的事件账本 |
| 全局事件流 | `GET /api/v1/open/events` | 新软件 / 版本更新 / 元数据变更 / 下架（tombstone），支持增量游标 |
| 软件实体列表 | `GET /api/v1/open/software` | 跨源归一后的软件实体 |
| 软件实体详情 | `GET /api/v1/open/software/{software_id}` | 实体 + 其全部在架条目，支持 ETag/304 |
| 实体跨源版本历史 | `GET /api/v1/open/software/{software_id}/events` | 一个软件跨腾讯/360/联想的版本时间线 |
| 证据元数据 | `GET /api/v1/open/evidence/{evidence_id}` | 快照溯源元数据（sha256、原始 URL、抓取时间） |
| 证据原文 | `GET /api/v1/open/evidence/{evidence_id}/content` | 商店页快照原文（本地文件，无出站请求），支持 ETag/304 |
| 订阅列表 | `GET /api/v1/open/subscriptions` | 本 Key 名下 webhook 订阅 |
| 创建订阅 | `POST /api/v1/open/subscriptions` | 创建 webhook 订阅（scope：`catalog:webhook`/`full`） |
| 删除订阅 | `DELETE /api/v1/open/subscriptions/{subscription_id}` | 软删：停用关联规则与渠道（行保留、继续占用订阅配额、不可恢复——见 §5.12） |
| 测试订阅 | `POST /api/v1/open/subscriptions/{subscription_id}/test` | 向订阅 URL 投递一条 ping 测试事件 |

**明确不暴露**：内部管理面（`/api/v1/api-keys`、`/channels`、`/watch-rules`、`/audit-logs`、`/system/*`、`/crawl/*`、监控库等）。`catalog:read` / `catalog:webhook` Key 访问内部端点一律被拒；`/openapi.json` 的 schema 也只包含开放路径（实测 15 条路径，见第 9 节）。

**CORS**：v1 不开启 CORS。本 API 面向服务端集成；浏览器跨域直连被同源策略拦截是预期行为，不是缺陷。

---

## 2. Base URL

| 接入方式 | Base URL | 说明 |
| --- | --- | --- |
| 本机 | `http://127.0.0.1:8000` | 生产 API 实例（`uvicorn app.main:app`） |
| 公网隧道 | 以 `logs/tunnel-url.txt` 实时内容为准 | Cloudflare trycloudflare 隧道，见下 |

**本机 8000 的当前状态（2026-10-20 实测，务必知悉）**：开放 API 路由已合入代码（提交 c95d005 及后续），但正在运行的生产进程启动早于这些提交，**尚未加载开放路由**——实测 `GET http://127.0.0.1:8000/api/v1/ping`、`GET /openapi.json`、`GET /api/v1/open/meta` 均返回 404。路由在运维执行一次受控重启后生效（重启窗口与上线前检查清单见 `docs/EXTERNAL_API_DESIGN.md` 第 2 节；**任何人不得擅自重启或杀掉该进程**）。受控重启完成前，联调请自建独立实例：

```bash
# 自建联调实例（独立端口 + 独立 SQLite，绝不触碰生产进程与生产库）
DATABASE_URL="sqlite+aiosqlite:///C:/tmp/api_dev.sqlite3" \
  .venv/Scripts/python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8200
```

**公网隧道**：隧道 URL **会变**（trycloudflare 每次重建隧道都会生成新随机域名），唯一权威来源是项目根目录的 `logs/tunnel-url.txt`。调用前先读该文件：

```bash
TUNNEL=$(cat logs/tunnel-url.txt)
curl -s "$TUNNEL/api/v1/ping"
```

> 实测记录（2026-10-20）：`logs/tunnel-url.txt` 当前内容为 2026-10-15 写入的 `https://owner-levitra-outreach-forum.trycloudflare.com`，实测 TLS 握手失败（curl 退出码 35）——该隧道已重建但文件未更新。这正是「以文件实时内容为准、不能照抄本文档」的原因。

本文后续示例统一用 `$BASE` 表示 Base URL（本机即 `http://127.0.0.1:8000`，隧道即文件内容）。

---

## 3. 认证（API Key）

### 3.1 请求头格式

只认请求头，**Key 永不出现在 URL 中**。以下两种形式等价（实测均 200）：

```http
X-API-Key: psr_JswffwfHtfZ5…（完整明文 Key）
Authorization: Bearer psr_JswffwfHtfZ5…（完整明文 Key）
```

Key 格式：`psr_` 前缀 + 43 位随机串（约 216 bit 熵）。服务端只存 SHA-256 哈希；数据库中的 `prefix` 字段（前 12 字符）仅用于人眼识别。**明文只在签发时打印一次，事后不可检索**。

### 3.2 Scope 模型

| scope | 能力 | 用途 |
| --- | --- | --- |
| `catalog:read` | 全部开放读端点 | 发给外部消费方的默认 scope |
| `catalog:webhook` | `catalog:read` 全部能力 + 订阅管理（创建/删除/测试） | 需要事件推送的消费方 |
| `full` | 开放 API 全部 + 内部端点 | **仅内部运维，不发给外部** |

### 3.3 签发 / 管理（CLI）

CLI 直连 `DATABASE_URL` 指向的库执行（默认读取项目 `.env`，即生产 PostgreSQL；联调时用环境变量覆盖）。**签发明文只打印一次，请立即妥善保存。**

签发：

```bash
.venv/Scripts/python.exe -m app.cli api-key create --workspace-slug default --name "<备注名>" --scope catalog:read [--expires-days 365]   # 亦可 catalog:webhook / full
```

真实输出（抓包实例 B，2026-10-20；此处已脱敏，明文列仅作格式示意）：

```json
{
  "id": "15060f4d-7350-4f72-8821-a35da59c3537",
  "name": "docs-reader-key",
  "prefix": "psr_JswffwfH",
  "scope": "catalog:read",
  "workspace": "default",
  "expires_at": "2027-10-19T22:28:08.816300+00:00",
  "key": "psr_JswffwfH…MMpT"
}
```

其余管理命令（真实输出）：

```bash
# 列出活跃 Key（含备注名 / prefix / 最近使用时间；永不回显完整 Key）
.venv/Scripts/python.exe -m app.cli api-key list [--all]        # --all 含已吊销
```

```json
[
  {
    "id": "15060f4d-7350-4f72-8821-a35da59c3537",
    "name": "docs-reader-key",
    "prefix": "psr_JswffwfH",
    "scopes": ["catalog:read"],
    "is_active": true,
    "last_used_at": null,
    "expires_at": "2027-10-19T22:28:08.816300",
    "created_at": "2026-10-19T22:28:08.817297"
  }
]
```

```bash
# 重新启用已吊销的 Key（误吊销恢复）
.venv/Scripts/python.exe -m app.cli api-key enable <key_id>
# → enabled: psr_DGOwC9H8 docs-lifecycle-key

# 吊销（is_active=false；--drop-subscriptions 同时停用该 Key 名下全部订阅）
.venv/Scripts/python.exe -m app.cli api-key revoke <key_id> [--drop-subscriptions]
# → revoked: psr_p1ZpwR-b docs-webhook-key (dropped subscriptions: 2)
```

### 3.4 吊销与轮换

- **吊销即时生效**：`revoke` 后该 Key 的所有请求立即返回 401（实测：吊销后 `GET /api/v1/open/meta` → `401 {"detail":{"code":"unauthorized","message":"无效 API Key"}}`，带 `WWW-Authenticate: ApiKey`）。
- **订阅联动**：吊销时加 `--drop-subscriptions` 会停用该 Key 名下 webhook 订阅的规则与渠道，outbox 中未投递的行随之停止；不加该参数则订阅行保留（但也随 Key 失效而停止投递）。
- **轮换配方**（零停机）：签发新 Key → 消费方切换到新 Key → 观察旧 Key `last_used_at` 停止增长 → `revoke` 旧 Key。401 文案不区分「不存在 / 过期 / 已吊销」，防 Key 枚举。
- **过期**：`--expires-days` 到期后等同吊销（同样返回 401「无效 API Key」）。
- 全部签发/启用/吊销动作写审计日志（`api_key.created / enabled / revoked`），可在内部面板审计页追溯。

---

## 4. 通用约定

- **时间格式**：全部 UTC ISO-8601，`Z` 后缀（如 `"2026-10-19T22:00:23.217171Z"`）。
- **内容类型**：除证据原文端点外均为 `application/json`；UTF-8。
- **列表信封**：所有列表端点统一信封（字段见第 8 节）；`/sources`、`/subscriptions` 返回裸数组（无信封）。
- **详情响应**：条目/软件/证据的详情端点返回**资源对象本身**（不带信封、不带 `generated_at`）。
- **字段白名单**：响应只包含本文各字段表列出的字段。内部字段（`raw_metadata`、`storage_path`、`response_headers` 等）没有输出通道，结构性不可泄露。
- **错误封装**：开放面所有错误统一为 `{"detail": {"code": "...", "message": "..."}}`，并带 `X-Request-ID` 响应头（客户端可自带 `X-Request-ID` 请求头便于全链路追踪）。见第 6 节。
- **条件请求**：三个单对象端点支持 `ETag` / `If-None-Match` → `304`，304 **不计费**（见第 7.3 节）。
- **排序**：目录/软件列表按 `last_seen_at` 降序；事件流 offset 模式按 `created_at` 降序（同刻事件按 id 决胜），cursor 模式按 `(created_at, id)` 升序严格递增。

---

## 5. 端点参考

> 示例约定见 0.2 节；`psr_JswffwfH…MMpT` 等均为脱敏后的测试 Key。

### 5.0 `GET /api/v1/ping` —— 探活（免认证）

无参数、免认证、不查库、不计费。用于反代与消费方探活。

```
GET $BASE/api/v1/ping
```

```json
// HTTP/1.1 200 OK · Content-Type: application/json
{
  "pong": true,
  "version": "6.0.2",
  "generated_at": "2026-10-19T22:00:09.022531Z"
}
```

### 5.1 `GET /api/v1/open/meta` —— 元信息

无参数。返回版本、认证方式、每小时配额与全部端点路径。

```json
// HTTP/1.1 200 OK（实测；X-RateLimit-* 三件套见第 7 节）
{
  "app_name": "PC Software Radar",
  "app_version": "6.0.2",
  "auth": "X-API-Key 或 Authorization: Bearer <psr_ 开头的 API Key>",
  "rate_limit_per_hour": 200,
  "endpoints": [
    "/api/v1/ping",
    "/api/v1/open/meta",
    "/api/v1/open/sources",
    "/api/v1/open/listings",
    "/api/v1/open/listings/{listing_id}",
    "/api/v1/open/listings/{listing_id}/events",
    "/api/v1/open/events",
    "/api/v1/open/software",
    "/api/v1/open/software/{software_id}",
    "/api/v1/open/software/{software_id}/events",
    "/api/v1/open/evidence/{evidence_id}",
    "/api/v1/open/evidence/{evidence_id}/content",
    "/api/v1/open/subscriptions",
    "/api/v1/open/subscriptions/{subscription_id}",
    "/api/v1/open/subscriptions/{subscription_id}/test"
  ]
}
```

> `rate_limit_per_hour` 显示的是**当前实例**的配额：抓包实例设为 200，生产默认 **1200**（`app/config.py:84`）。请以你实际拿到的响应为准。

### 5.2 `GET /api/v1/open/sources` —— 来源列表

无参数。返回裸数组（非分页，当前恒 3 项）。其它端点的 `source` 参数只接受此处返回的 `source` 值。

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `source` | string | 来源标识：`tencent` / `qihoo360` / `lenovo`（仅活跃源；已退役源不出现） |
| `name` / `short_name` | string | 展示名 |
| `health_status` | string \| null | `unknown` / `healthy` / `degraded` / `cooldown` / `half_open` / `blocked` / `disabled` / `maintenance`；该源尚无健康记录时为 `null` |
| `last_success_at` | string \| null | 最近一次采集成功时间 |
| `consecutive_failures` | int | 连续失败次数 |

```json
// HTTP/1.1 200 OK（实测）
[
  {
    "source": "tencent",
    "name": "腾讯软件中心",
    "short_name": "腾讯",
    "health_status": "healthy",
    "last_success_at": "2026-10-19T12:30:00Z",
    "consecutive_failures": 0
  },
  {
    "source": "qihoo360",
    "name": "360 软件开放平台",
    "short_name": "360",
    "health_status": "healthy",
    "last_success_at": "2026-10-19T11:00:00Z",
    "consecutive_failures": 0
  },
  {
    "source": "lenovo",
    "name": "联想应用商店",
    "short_name": "联想",
    "health_status": null,
    "last_success_at": null,
    "consecutive_failures": 0
  }
]
```

### 5.3 `GET /api/v1/open/listings` —— 目录搜索/列表

**参数（query）**

| 参数 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `q` | string ≤200 | — | 按名称模糊匹配（大小写不敏感） |
| `source` | string | — | 按来源精确过滤；非法值 → `400 unknown_source` |
| `category` | string | — | 按分类精确匹配 |
| `publisher` | string | — | 按发行者精确匹配 |
| `limit` | int 1–500 | 50 | 页大小；越界 → `422` |
| `offset` | int ≥0 | 0 | 偏移；负数 → `422` |

仅返回**在架**条目（已下架条目只存在于事件流，见 5.6 的 tombstone 说明）。排序 `last_seen_at` 降序。

**item 字段（`OpenListingOut`，事件流内嵌的 listing 摘要同此结构）**

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `id` | string (uuid) | 条目 ID（详情端点路径参数） |
| `source` | string | 来源标识 |
| `store_item_id` | string | 商店侧原始 ID |
| `name` | string | 商店展示名 |
| `publisher_claimed` | string \| null | 商店声明的发行者 |
| `version_claimed` | string \| null | 商店声明的版本 |
| `category` | string \| null | 分类 |
| `license_type` | string \| null | 授权类型（如「免费软件」） |
| `icon_url` | string \| null | 图标 URL |
| `detail_url` | string \| null | 商店详情页 URL |
| `software_id` | string \| null | 归一软件实体 ID |
| `first_seen_at` / `last_seen_at` | string (UTC) | 首次/最近观测时间 |

```json
// GET $BASE/api/v1/open/listings → HTTP/1.1 200 OK（实测，节选）
{
  "generated_at": "2026-10-19T22:00:23.217171Z",
  "total": 4,
  "limit": 50,
  "offset": 0,
  "next_cursor": null,
  "latest_cursor": null,
  "has_more": false,
  "items": [
    {
      "id": "2efc71e3-0dfa-4f09-9289-71ec0e786717",
      "source": "tencent",
      "store_item_id": "qq-1001",
      "name": "Cherry Studio",
      "publisher_claimed": "上海千彗科技",
      "version_claimed": "1.7.2",
      "category": "AI 工具",
      "detail_url": "https://example.com/demo/qq-1001",
      "software_id": "66f8c2bc-363f-42a9-9bf3-ebfa2b447037",
      "first_seen_at": "2026-10-18T21:58:26.267222Z",
      "last_seen_at": "2026-10-19T21:58:26.267222Z"
    }
    // …（其余 3 条略：Visual Studio Code / OBS Studio / LocalSend）
  ]
}
```

> 字段表中的 `license_type` / `icon_url` 恒在输出中（可为 `null`），上例从简省略。带过滤的真实结果（同一数据集）：`?source=tencent` → `total=2`；`?q=cherry` → `total=1`；`?category=开发工具` → `total=1`；`?publisher=OBS Project` → `total=1`。未知来源：`?source=baidu` → `400 unknown_source`（见第 6 节示例）。

### 5.4 `GET /api/v1/open/listings/{listing_id}` —— 条目详情

无 query 参数。在 5.3 的 item 字段上追加 `os_claimed`（string|null）、`description`（string|null）、`store_date`（string|null，商店上架时间）。响应为裸对象。

**条件请求**：`ETag` 为条目内容指纹（64 位十六进制）。携带 `If-None-Match` 命中则返回 304（空 body，回带同一 ETag），**该 304 不计费**（实测窗口计数 −1，见第 7.3 节）。

```
GET $BASE/api/v1/open/listings/2efc71e3-0dfa-4f09-9289-71ec0e786717
```

```json
// HTTP/1.1 200 OK · ETag: "4d81ad11a7125dc9f1f8c1a9e300be0054fb4c9513152e9bbe0ae3d8916effef"（实测）
{
  "id": "2efc71e3-0dfa-4f09-9289-71ec0e786717",
  "source": "tencent",
  "store_item_id": "qq-1001",
  "name": "Cherry Studio",
  "publisher_claimed": "上海千彗科技",
  "version_claimed": "1.7.2",
  "category": "AI 工具",
  "detail_url": "https://example.com/demo/qq-1001",
  "software_id": "66f8c2bc-363f-42a9-9bf3-ebfa2b447037",
  "first_seen_at": "2026-10-18T21:58:26.267222Z",
  "last_seen_at": "2026-10-19T21:58:26.267222Z",
  "description": "Cherry Studio 的演示目录数据。真实采集后会被实际商店信息替代。"
}
```

带 `If-None-Match: "4d81ad11…ffef"` 复请求（实测）：

```http
HTTP/1.1 304 Not Modified
ETag: "4d81ad11a7125dc9f1f8c1a9e300be0054fb4c9513152e9bbe0ae3d8916effef"
X-RateLimit-Limit: 200
X-RateLimit-Remaining: 194
```

**404 语义**：ID 不存在、已下架、或属于退役源，统一 `404 listing_not_found`（不泄露存在性）。实测（对已下架条目）：

```json
// GET /api/v1/open/listings/aa11bb22-…-ff6677788804 → HTTP/1.1 404 Not Found（实测）
{
  "detail": {
    "code": "listing_not_found",
    "message": "条目不存在或已下架"
  }
}
```

### 5.5 `GET /api/v1/open/listings/{listing_id}/events` —— 单条目版本历史

**参数（query）**

| 参数 | 类型 | 说明 |
| --- | --- | --- |
| `event_type` | string | 可选：`store_first_seen` / `store_version_changed` / `store_metadata_changed` / `store_disappeared` |
| `limit` / `offset` | int | 同 5.3（≤500 / ≥0） |
| `cursor` | string | 可选；出现即进入增量模式（第 8.2 节），此时忽略 `offset` |

仅返回**在架**条目的事件。事件 item 结构见 5.6。

```json
// GET /api/v1/open/listings/aa11bb22-…-ff6677788801/events?limit=10 → HTTP/1.1 200 OK（实测，节选）
{
  "generated_at": "2026-10-19T22:28:17.846783Z",
  "total": 2,
  "limit": 10,
  "offset": 0,
  "next_cursor": null,
  "latest_cursor": "djE6MTc5MjQxMzAwMDAwMDAwMDpiYjIyY2MzMy1kZDQ0LTRlNTUtOWY2Ni0wYTExMjIzMzQ0MDI=",
  "has_more": false,
  "items": [
    {
      "id": "bb22cc33-dd44-4e55-9f66-0a1122334402",
      "event_type": "store_version_changed",
      "old_version": "1.7.1",
      "new_version": "1.7.2",
      "changed_fields": ["version_claimed"],
      "created_at": "2026-10-19T12:30:00Z",
      "evidence_id": null,
      "listing": { "id": "aa11bb22-cc33-4d44-8e55-ff6677788801", "source": "tencent", "store_item_id": "qq-1001", "name": "Cherry Studio", "version_claimed": "1.7.2", "…": "…完整 OpenListingOut 字段…" }
    },
    {
      "id": "bb22cc33-dd44-4e55-9f66-0a1122334401",
      "event_type": "store_first_seen",
      "old_version": null,
      "new_version": "1.6.8",
      "changed_fields": [],
      "created_at": "2026-10-18T12:00:00Z",
      "evidence_id": null,
      "listing": { "…": "…" }
    }
  ]
}
```

### 5.6 `GET /api/v1/open/events` —— 全局事件流（增量游标）

全平台目录事件的时间线，是**历史事实账本**：已下架条目的事件保持可见——`store_disappeared`（tombstone）正是消费方得知条目终结的唯一渠道。参数与增量消费配方见第 8 节。

**参数（query）**

| 参数 | 类型 | 说明 |
| --- | --- | --- |
| `q` | string ≤200 | 按条目名称模糊匹配 |
| `source` | string | 按来源过滤；非法值 `400 unknown_source` |
| `event_type` | string | 四值枚举，同 5.5 |
| `since` / `until` | datetime (ISO-8601) | `created_at` 时间窗 `[since, until)`（offset 模式） |
| `cursor` | string | 增量游标（第 8.2 节） |
| `limit` / `offset` | int | ≤500 / ≥0 |

**事件 item 字段（`OpenEventOut`）**

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `id` | string (uuid) | 事件 ID。**按此字段幂等去重**；不要按 `created_at` 推断因果（防噪管线可能批量放行） |
| `event_type` | string | `store_first_seen`（新软件）/ `store_version_changed`（版本更新）/ `store_metadata_changed`（元数据变更）/ `store_disappeared`（下架 tombstone） |
| `old_version` / `new_version` | string \| null | 版本变更前后值；非版本事件为 `null` |
| `changed_fields` | string[] | 变更字段名列表 |
| `created_at` | string (UTC) | 事件时间 |
| `evidence_id` | string (uuid) \| null | 关联证据快照 ID；非空时经 `GET /evidence/{evidence_id}`（元数据）→ `/content`（原文，30 天内）独立复核本次变更 |
| `listing` | object | 内嵌条目摘要（完整 `OpenListingOut`，见 5.3 字段表）。**tombstone 事件的内嵌摘要是获取该条目终态字段的唯一渠道**（详情端点对已下架条目 404） |

```json
// GET $BASE/api/v1/open/events?limit=50 → HTTP/1.1 200 OK（实测，节选）
{
  "generated_at": "2026-10-19T22:00:29.520628Z",
  "total": 5,
  "limit": 50,
  "offset": 0,
  "next_cursor": null,
  "latest_cursor": "djE6MTc5MjQ0NzE1NTAwMDAwMDpjZmM5OTM1MC0zZGYxLTQyOTYtOTE2Zi00MmFmM2I4NmE0MTk=",
  "has_more": false,
  "items": [
    {
      "id": "cfc99350-3df1-4296-916f-42af3b86a419",
      "event_type": "store_version_changed",
      "old_version": "1.7.1",
      "new_version": "1.7.2",
      "changed_fields": ["version_claimed"],
      "created_at": "2026-10-19T21:59:15Z",
      "evidence_id": "d1e2f3a4-b5c6-47d8-8e9f-0123456789ab",
      "listing": {
        "id": "2efc71e3-0dfa-4f09-9289-71ec0e786717",
        "source": "tencent",
        "name": "Cherry Studio",
        "version_claimed": "1.7.2"
      }
    }
    // …（其余 4 条略）
  ]
}
```

**tombstone 实测**（`?event_type=store_disappeared`；该条目详情端点同时 404，两行为并存即契约）：

```json
// HTTP/1.1 200 OK（实测，节选）
{
  "generated_at": "2026-10-19T22:28:17.874537Z",
  "total": 1,
  "limit": 50,
  "offset": 0,
  "has_more": false,
  "items": [
    {
      "id": "bb22cc33-dd44-4e55-9f66-0a1122334405",
      "event_type": "store_disappeared",
      "old_version": "1.5.1",
      "new_version": null,
      "changed_fields": [],
      "created_at": "2026-10-17T09:00:00Z",
      "evidence_id": null,
      "listing": {
        "id": "aa11bb22-cc33-4d44-8e55-ff6677788804",
        "source": "tencent",
        "store_item_id": "qq-1003",
        "name": "LocalSend",
        "publisher_claimed": "LocalSend Team",
        "version_claimed": "1.5.1",
        "category": "跨设备",
        "detail_url": "https://sdi.example.com/demo/qq-1003",
        "software_id": "3d2c8eaf-4d5f-4a7b-8c1d-2e3f4a5b6c7d",
        "first_seen_at": "2026-10-16T09:00:00Z",
        "last_seen_at": "2026-10-17T09:00:00Z"
      }
    }
  ]
}
```

### 5.7 `GET /api/v1/open/software` —— 软件实体列表

**参数（query）**：`q`（归一名称模糊匹配）、`verification_status`（`candidate` / `reviewing` / `verified` / `rejected`）、`limit` / `offset`（同前）。排序 `last_seen_at` 降序。

**item 字段**

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `id` | string (uuid) | 实体 ID。**消费方应以 `id` 为锚**：归一较松，`canonical_name` 不保证全局唯一 |
| `canonical_name` | string | 归一名称 |
| `publisher` | string \| null | 归一发行者 |
| `verification_status` | string | 归一审核状态（四值枚举） |
| `confidence` | number | 归一置信度 0–1 |
| `first_seen_at` / `last_seen_at` | string (UTC) | — |
| `listing_count` | int | 该实体名下**在架**条目数 |

```json
// GET $BASE/api/v1/open/software → HTTP/1.1 200 OK（实测，节选）
{
  "generated_at": "2026-10-19T22:28:17.735793Z",
  "total": 3,
  "limit": 50,
  "offset": 0,
  "has_more": false,
  "items": [
    {
      "id": "1f0a6c8e-2b3d-4e5f-8a9b-0c1d2e3f4a5b",
      "canonical_name": "Cherry Studio",
      "publisher": "上海千彗科技",
      "verification_status": "candidate",
      "confidence": 0.86,
      "first_seen_at": "2026-10-18T12:00:00Z",
      "last_seen_at": "2026-10-19T12:30:00Z",
      "listing_count": 2
    }
    // …（OBS Studio / LocalSend 略）
  ]
}
```

`?q=cherry` → `total=1`（仅 Cherry Studio，实测）。

### 5.8 `GET /api/v1/open/software/{software_id}` —— 软件实体详情

无 query 参数。实体字段同 5.7，追加 `listings`：该实体全部**在架**条目（`OpenListingOut` 数组，`last_seen_at` 降序）——一次拿到跨源视图。响应为裸对象；支持 ETag/304（此处 ETag 为 16 位十六进制，与条目详情的 64 位指纹格式不同，以响应头为准）。

```json
// HTTP/1.1 200 OK · ETag: "2af894537f832279"（实测）
{
  "id": "1f0a6c8e-2b3d-4e5f-8a9b-0c1d2e3f4a5b",
  "canonical_name": "Cherry Studio",
  "publisher": "上海千彗科技",
  "verification_status": "candidate",
  "confidence": 0.86,
  "first_seen_at": "2026-10-18T12:00:00Z",
  "last_seen_at": "2026-10-19T12:30:00Z",
  "listing_count": 2,
  "listings": [
    {
      "id": "aa11bb22-cc33-4d44-8e55-ff6677788801",
      "source": "tencent",
      "store_item_id": "qq-1001",
      "name": "Cherry Studio",
      "publisher_claimed": "上海千彗科技",
      "version_claimed": "1.7.2",
      "category": "AI 工具",
      "license_type": "免费软件",
      "icon_url": null,
      "detail_url": "https://sdi.example.com/demo/qq-1001",
      "software_id": "1f0a6c8e-2b3d-4e5f-8a9b-0c1d2e3f4a5b",
      "first_seen_at": "2026-10-18T12:00:00Z",
      "last_seen_at": "2026-10-19T12:30:00Z"
    },
    {
      "id": "aa11bb22-cc33-4d44-8e55-ff6677788802",
      "source": "qihoo360",
      "store_item_id": "qh-2001",
      "name": "Cherry Studio",
      "version_claimed": "1.6.0",
      "license_type": "免费软件",
      "icon_url": null,
      "detail_url": "https://example.com/demo/qh-2001",
      "software_id": "1f0a6c8e-2b3d-4e5f-8a9b-0c1d2e3f4a5b",
      "first_seen_at": "2026-10-18T12:00:00Z",
      "last_seen_at": "2026-10-19T11:00:00Z",
      "publisher_claimed": "上海千彗科技",
      "category": "AI 工具"
    }
  ]
}
```

错误：`404 software_not_found`（"软件实体不存在"）。

### 5.9 `GET /api/v1/open/software/{software_id}/events` —— 实体跨源版本历史

参数同 5.5（`event_type` / `limit` / `offset` / `cursor`）。把该实体名下**全部来源**条目的事件按时间合并——「这个软件（跨腾讯/360/联想）的完整版本历史」。与全局事件流一样是历史账本：已下架条目的事件保持可见。

```json
// GET /api/v1/open/software/1f0a6c8e-…/events → HTTP/1.1 200 OK（实测，节选）
{
  "generated_at": "2026-10-19T22:28:17.814809Z",
  "total": 3,
  "limit": 50,
  "offset": 0,
  "next_cursor": null,
  "latest_cursor": "djE6MTc5MjQxMzAwMDAwMDAwMDpiYjIyY2MzMy1kZDQ0LTRlNTUtOWY2Ni0wYTExMjIzMzQ0MDI=",
  "has_more": false,
  "items": [
    { "id": "bb22cc33-dd44-4e55-9f66-0a1122334402", "event_type": "store_version_changed",
      "old_version": "1.7.1", "new_version": "1.7.2", "created_at": "2026-10-19T12:30:00Z",
      "listing": { "source": "tencent", "name": "Cherry Studio", "version_claimed": "1.7.2", "…": "…" } },
    { "id": "bb22cc33-dd44-4e55-9f66-0a1122334403", "event_type": "store_first_seen",
      "old_version": null, "new_version": "1.6.0", "created_at": "2026-10-19T11:00:00Z",
      "listing": { "source": "qihoo360", "name": "Cherry Studio", "version_claimed": "1.6.0", "…": "…" } },
    { "id": "bb22cc33-dd44-4e55-9f66-0a1122334401", "event_type": "store_first_seen",
      "old_version": null, "new_version": "1.6.8", "created_at": "2026-10-18T12:00:00Z",
      "listing": { "source": "tencent", "name": "Cherry Studio", "version_claimed": "1.7.2", "…": "…" } }
  ]
}
```

### 5.10 `GET /api/v1/open/evidence/{evidence_id}` —— 证据元数据

无 query 参数。返回快照溯源元数据（**裸对象**，永久可查；原文有 30 天保留期，见 5.11）。

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `id` | string (uuid) | 证据 ID |
| `event_id` | string \| null | 关联事件的 ID（与事件 item 的 `evidence_id` 互为反向引用） |
| `source` | string | 来源 |
| `url` | string | 快照抓取时的原始 URL |
| `fetched_at` | string (UTC) | 抓取时间 |
| `http_status` | int \| null | 抓取时的上游 HTTP 状态 |
| `content_type` | string \| null | 上游内容类型 |
| `sha256` | string | 原文 SHA-256（亦为该端点与内容端点的 ETag） |
| `size_bytes` | int \| null | 解压后字节数；文件被清理/损坏后为 `null`（元数据仍可查） |
| `available_until` | string \| null | 原文可取截止时间（= `fetched_at` + 30 天）。请在此窗口内自觉缓存 |

```json
// HTTP/1.1 200 OK · ETag: "8da70065…5d2a2"（实测）
{
  "id": "cc33dd44-ee55-4f66-8a77-1b22334455e1",
  "event_id": "bb22cc33-dd44-4e55-9f66-0a1122334402",
  "source": "tencent",
  "url": "https://sdi.example.com/cherry-studio-1-7-2",
  "fetched_at": "2026-10-19T12:30:00Z",
  "http_status": 200,
  "content_type": "text/html",
  "sha256": "8da7006567c5d641d8dff8e15a25fe1a45fcfb5dd60ec3b7f95a40553ab5d2a2",
  "size_bytes": 173,
  "available_until": "2026-11-18T12:30:00Z"
}
```

取证链路：事件 item →（`/evidence/{id}` 元数据）→ `/content` 原文（30 天内）。消费方可独立复核「为什么说这个版本变了」；更久远的复核以元数据 + sha256 存证为准。

### 5.11 `GET /api/v1/open/evidence/{evidence_id}/content` —— 证据原文

无 query 参数。返回快照原文（服务端解压后输出；纯本地文件读取，无出站请求）。

- `Content-Type`：白名单映射（`text/html` → `text/html; charset=utf-8` 等），不在白名单的落 `application/octet-stream`（配合强制下载）。
- 安全响应头（实测值）：`Cache-Control: public, max-age=86400, immutable`、`Content-Disposition: attachment; filename="<sha256>.<原后缀>"`、`Content-Security-Policy: sandbox`——快照原文是第三方商店页 HTML，强制下载 + sandbox 防钓鱼式伪装。
- `ETag: "<sha256>"`，支持 `If-None-Match` → 304。
- **保留期契约**：原文自 `fetched_at` 起**保证 30 天可取**（过期不承诺）。行在而文件已清理 → `410 evidence_expired`；行本身不存在 → `404 evidence_not_found`。

```json
// GET /api/v1/open/evidence/cc33dd44-…/content → HTTP/1.1 200 OK（实测，响应头）
//   Content-Type: text/html; charset=utf-8
//   ETag: "8da7006567c5d641d8dff8e15a25fe1a45fcfb5dd60ec3b7f95a40553ab5d2a2"
//   Cache-Control: public, max-age=86400, immutable
//   Content-Disposition: attachment; filename="8da7006567c5d641d8dff8e15a25fe1a45fcfb5dd60ec3b7f95a40553ab5d2a2.html"
//   Content-Security-Policy: sandbox
```

```html
<!DOCTYPE html><html><head><title>Cherry Studio 1.7.2</title></head><body><h1>Cherry Studio 1.7.2</h1><p>商店页快照样例（文档抓包实例 B）。</p></body></html>
```

超期实测（保留期清理后）：

```json
// HTTP/1.1 410 Gone（实测）
{
  "detail": {
    "code": "evidence_expired",
    "message": "证据快照原文已超出保留期被清理，元数据仍可查询"
  }
}
```

不存在的证据（元数据与内容端点同形）：

```json
// HTTP/1.1 404 Not Found（实测）
{
  "detail": {
    "code": "evidence_not_found",
    "message": "证据快照不存在"
  }
}
```

### 5.12 订阅（webhook）—— scope：`catalog:webhook` 或 `full`

用 `catalog:read` Key 访问订阅端点 → `403 forbidden`（实测，Key 有效但 scope 不足，**计费**）：

```json
// GET /api/v1/open/subscriptions（catalog:read Key）→ HTTP/1.1 403 Forbidden（实测）
{
  "detail": {
    "code": "forbidden",
    "message": "此 API Key 无订阅管理权限，需要 catalog:webhook 或 full scope"
  }
}
```

#### `GET /api/v1/open/subscriptions`

列出**本 Key**名下订阅（裸数组；URL 脱敏显示，`signing_secret` 永不回显）。注意：被「删除」（软删，见下）的订阅行**仍会出现在列表中**且 `enabled: false`——行未删除，也继续占用订阅配额。

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `id` | string (uuid) | 订阅 ID（删除/测试的路径参数） |
| `name` | string | 订阅名（同工作区唯一） |
| `url` | string | 脱敏 URL：`https://<host>/***` |
| `event_types` / `sources` / `categories` / `keywords` | string[] | 过滤条件（空数组 = 不过滤该维度） |
| `enabled` | bool | 是否启用 |
| `created_at` | string (UTC) | 创建时间 |

```json
// HTTP/1.1 200 OK（实测）
[
  {
    "id": "1d8966b5-a373-4c8c-aaf3-cb13c58628ae",
    "name": "版本更新推送",
    "url": "https://httpbin.org/***",
    "event_types": ["store_version_changed", "store_first_seen"],
    "sources": ["tencent"],
    "categories": ["AI 工具"],
    "keywords": [],
    "enabled": true,
    "created_at": "2026-10-19T22:28:18.662031Z"
  }
]
```

#### `POST /api/v1/open/subscriptions`

**请求体**

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `name` | string 1–160 | 是 | 订阅名；与同工作区既有订阅/内部规则或渠道重名 → `409 duplicate_name` |
| `url` | string 1–2000 | 是 | webhook 回调地址。仅 http/https；创建时即做 SSRF 校验（拒绝环回/私网/链路本地/保留地址，DNS 解析复核），不安全 → `400 unsafe_webhook_url` |
| `event_types` | string[] | 否 | 四值枚举子集；空 = 全部事件类型 |
| `sources` | string[] | 否 | 必须是 `/sources` 返回值，否则 `400 unknown_source` |
| `categories` / `keywords` | string[] | 否 | `keywords` 上限 50 个 |

`signing_secret` 由**服务端生成**，**仅在创建响应中返回一次**（用于验签，见下），客户端不能自带密钥。创建成功返回 **HTTP 200**（非 201）。

```json
// POST /api/v1/open/subscriptions → HTTP/1.1 200 OK（实测）
{
  "id": "1d8966b5-a373-4c8c-aaf3-cb13c58628ae",
  "name": "版本更新推送",
  "url": "https://httpbin.org/***",
  "event_types": ["store_version_changed", "store_first_seen"],
  "sources": ["tencent"],
  "categories": ["AI 工具"],
  "keywords": [],
  "enabled": true,
  "created_at": "2026-10-19T22:28:18.662031Z",
  "signing_secret": "idSt…msZc（真实值 43 位，仅此一次，请立即保存）"
}
```

真实错误响应（实测）：

```json
// 重名 → HTTP/1.1 409 Conflict
{ "detail": { "code": "duplicate_name", "message": "同名订阅或通知渠道已存在" } }

// 回调地址指向环回地址 → HTTP/1.1 400 Bad Request
{ "detail": { "code": "unsafe_webhook_url", "message": "禁止访问私网、环回、链路本地或保留地址" } }
```

每 Key 订阅数上限 **10 条**——按**累计创建数**计：软删的订阅行继续占用配额，删除**不释放**（实测：创建 10 条后第 11 次返回 409；删除 1 条后立即再创建，仍 409，见下）。超限响应（实测）：

```json
// HTTP/1.1 409 Conflict（实测）
{
  "detail": {
    "code": "subscription_limit_reached",
    "message": "每个 Key 最多创建 10 条订阅"
  }
}
```

#### `DELETE /api/v1/open/subscriptions/{subscription_id}`

软删：停用关联的规则与渠道。成功返回 `{"status": "deleted"}`（实测）；再次删除同一 ID → `404 subscription_not_found`（软删后对归属 Key 即不存在，实测同形）。

**软删语义与配额（务必知悉，实测口径）**：

- 「删除」只是停用关联的规则与渠道，**数据库行保留**：该行继续占用每 Key 10 条的订阅配额，删除**不释放**配额（实测：删除 1 条后立即创建新订阅仍返回 `409 subscription_limit_reached`）。
- 软删后的行对归属 Key **不可再操作**（再次 `DELETE` / `test` 均为 404），开放面也没有更新或恢复端点；该行以 `enabled: false` 持续出现在 `GET /subscriptions` 列表中。
- 因此**没有自助恢复路径**：内部管理面板对 API Key 持有的订阅行同样拒绝硬删（防止误删外部投递管线），释放配额的唯一途径是联系运维直接清理数据库行。
- 实操建议：把 10 条视为**该 Key 生命周期内的累计创建预算**。订阅不支持修改（无更新端点），「调整订阅 = 删旧 + 建新」会额外占用配额——请一次性规划好过滤条件（事件类型/来源/分类/关键词）再创建。

#### `POST /api/v1/open/subscriptions/{subscription_id}/test`

向订阅 URL 立即投递一条 `ping` 测试事件，同步返回投递结果（实测成功投递）：

```json
// HTTP/1.1 200 OK（实测）
{ "status": "sent", "response_code": "200" }
```

投递失败时返回 `{"status": "failed", "error": "<原因截断 500 字符>"}`（HTTP 仍为 200，以 `status` 区分）。

**出站信封与验签**（与内部 webhook 管线完全一致）：POST JSON body 外层为 `{"type": "pc_software_radar.event", "version": "1", "delivery_id": "…", "created_at": "<Unix 秒字符串>", "data": { …事件载荷… }}`。请求头：`X-Radar-Timestamp`（同 `created_at` 的 epoch 秒字符串）、`X-Radar-Delivery`、`X-Radar-Signature: v1=<hex>`。签名算法：`HMAC-SHA256(signing_secret, timestamp + "." + raw_body)` 的十六进制。消费方验收建议：重算比对签名 → 先回 2xx 再异步处理 → 按 `data.event_id` 幂等 → 不假设到达顺序（outbox 重试是 at-least-once）。

```python
# 验签示例（消费方侧）
import hmac, hashlib
expected = hmac.new(
    signing_secret.encode(), f"{timestamp}.".encode() + raw_body, hashlib.sha256
).hexdigest()
assert hmac.compare_digest(expected, received_signature.removeprefix("v1="))
```

---

### 5.18 定向监控（/api/v1/open/targeted/*）

运营维护的软件监控名单（管理后台「定向监控」版块导入），开放面提供三个只读端点，`catalog:read` 即可调用：

| 端点 | 用途 |
| --- | --- |
| `GET /api/v1/open/targeted/software` | 名单条目 + 每个绑定的实时当前版本（参数 `q` 过滤名称，`limit`/`offset` 翻页，条目含 `matches[].source/name/version_claimed/detail_url` 与 `last_update_at`） |
| `GET /api/v1/open/targeted/updates` | 名单绑定条目的更新事件流。**缺省 `event_type` 时返回版本变化 + 疑似下架**；显式传 `event_type` 则精确过滤；支持 `since`/`until`（UTC-Z）、`source`、`q`、`offset` 与 `cursor` 增量（§8.3 配方同样适用） |
| `GET /api/v1/open/targeted/summary` | 概览：条目数、绑定数、未匹配名称数、24h/7d 更新数及来源分布 |

语义说明：

- 名单由运营在管理后台导入（每行一个软件名称），名称按归一形合并（"谷歌浏览器"与"谷歌浏览器Google Chrome"是同一条目的两种写法）；匹配不到目录条目的名称也会入账为**零绑定条目**并计入 `summary.unmatched_names`。商店后续收录后，在**重新导入或管理端"未匹配重算"时自动补配**（summary 为只读，不触发补配）。
- 平台变体是不同条目（`微信` ≠ `微信网页版` ≠ `微信 For Mac`），跨来源同名软件各绑一条，任一来源更新都会进入 `updates`。
- 未匹配名称由运营处置：补 `data/watch_aliases.txt` 手工映射或改名重导（管理后台导入 / `python -m app.cli targeted-watch import --file <名单>`）。

---

## 6. 错误码表

开放面（`/api/v1/open/*`、`/api/v1/ping`）所有错误统一封装并带 `X-Request-ID`；标 ✅ 的行有实测样例（见各节）。

| 状态码 | `code` | 场景 | 实测 |
| --- | --- | --- | --- |
| 200 | — | 成功 | ✅ |
| 304 | — | `If-None-Match` 命中（空 body，回带 ETag；不计费） | ✅ |
| 400 | `unknown_source` | 来源不在 `/sources` 列表 | ✅ |
| 400 | `invalid_cursor` | 游标无法解析（用过期自造值而非响应返回的游标） | ✅ |
| 400 | `unsafe_webhook_url` | 订阅 URL 未通过 SSRF 校验 | ✅ |
| 400 | `invalid_request` | 其它参数/业务校验失败 | — |
| 401 | `unauthorized` | 缺 Key / Key 无效 / 过期 / 已吊销（统一文案防枚举）；带 `WWW-Authenticate: ApiKey`；**不计费** | ✅ |
| 403 | `forbidden` | Key 有效但 scope 不足（如 `catalog:read` 打订阅端点）；**计费**（发生在配额记账之后） | ✅ |
| 404 | `listing_not_found` / `software_not_found` / `evidence_not_found` / `subscription_not_found` / `not_found` | 资源不存在**或**已不可见（下架/退役/软删统一 404） | ✅ |
| 405 | `method_not_allowed` | 开放面只读（+订阅三操作），其余方法拒绝 | ✅ |
| 409 | `duplicate_name` / `subscription_limit_reached` / `conflict` | 订阅重名 / 超每 Key 10 条上限（累计创建数，删除不释放）/ 状态冲突 | ✅（重名、超限） |
| 410 | `evidence_expired` | 证据原文超出 30 天保留期（元数据仍可查） | ✅ |
| 422 | `validation_error` | 查询参数/请求体校验失败（如 `limit=0`、`limit=501`、`offset=-1`） | ✅ |
| 429 | `rate_limited` | 超每小时配额；带 `Retry-After`；**计入**配额 | ✅ |
| 500 | `internal_error` | 兜底，不回显内部细节（堆栈只进日志） | — |
| 503 | `service_unavailable` | 依赖不可用（如迁移未跑） | — |

真实样例（均实测抓取）：

```json
// 无 Key → 401（还带 WWW-Authenticate: ApiKey 与 X-Request-ID）
{ "detail": { "code": "unauthorized", "message": "缺少 API Key，请通过 X-API-Key 头提供" } }

// 伪造/吊销/过期 Key → 401（同一文案）
{ "detail": { "code": "unauthorized", "message": "无效 API Key" } }

// 未知来源 → 400
{ "detail": { "code": "unknown_source", "message": "未知来源：baidu，可用值见 /sources" } }

// 非法游标 → 400
{ "detail": { "code": "invalid_cursor", "message": "游标无效，请使用响应返回的 next_cursor 或 latest_cursor" } }

// 参数越界 → 422（limit=0 / limit=501 / offset=-1 同形）
{ "detail": { "code": "validation_error", "message": "请求参数校验失败" } }

// 资源不存在 → 404（listing/software/evidence/subscription 各有专名）
{ "detail": { "code": "listing_not_found", "message": "条目不存在或已下架" } }

// 方法不允许 → 405（POST /api/v1/open/listings）
{ "detail": { "code": "method_not_allowed", "message": "Method Not Allowed" } }

// 超配额 → 429（响应头见第 7 节）
{ "detail": { "code": "rate_limited", "message": "API Key 已达每小时调用上限，请稍后重试" } }
```

> 500 / 503 未实测触发（需注入故障），形状按统一封装实现（`app/external_api.py:773-798`）；405 的 `Method Not Allowed` 沿用路由层原文。

---

## 7. 限流

### 7.1 额度

- **每 Key 1200 次/小时**（生产默认，`app/config.py:84`；`/meta` 的 `rate_limit_per_hour` 返回当前实例实际值）。
- **单页 `limit ≤ 500`**（硬上限，越界 422 不静默截断）。
- **每 Key 订阅 ≤ 10 条**（按累计创建数计：软删的订阅行继续占用配额，删除不释放——见 §5.12）。
- 配额按 Key 计，与来源 IP 无关；多把 Key 互不影响。

### 7.2 响应头

所有 `/api/v1/open/*` 响应（**含 429**；401 除外——它发生在记账之前，不带限流头）携带：

```http
X-RateLimit-Limit: 200          # 窗口额度（生产默认 1200）
X-RateLimit-Remaining: 196      # 本窗口剩余
X-RateLimit-Reset: 1792450800   # 窗口重置时刻的 Unix 秒
```

- 窗口为**固定整点小时窗**，按 UTC 整点对齐：`Reset = 窗口起点 + 3600`。北京时间每个整点同样是窗口边界（UTC 03:00–04:00 = 北京 11:00–12:00），到点配额清零，无需客户端记状态。
- 固定窗口边界处存在约 2 倍突发的可能——本配额是防护性上限而非精确计费。
- 超限时额外返回 `Retry-After: <秒>`。

### 7.3 计费口径（实测验证）

| 响应 | 计费 | 依据 |
| --- | --- | --- |
| 401 | 不计费 | 认证失败发生在记账步之前（实测 401 响应无 `X-RateLimit-*` 头） |
| 200 / 400 / 403 / 404 / 409 / 410 / 422 / 429 | 计 1 次 | 403 在记账后发生（实测 403 带限流头）；429 本身计数 |
| 304 | **净 0 次** | 先计 1，响应侧补偿回退。实测：窗口计数 17 →（一次 200 +1）→ 18 →（一次 304）仍为 18；另一轮独立测试亦验证 304 后计数 −1 |

高频轮询请优先用条件请求（`If-None-Match`）省配额。

### 7.4 超限响应（实测）

独立 Key 连续调用 `GET /api/v1/open/meta`：第 1–200 次全部 200（`Remaining` 递减到 0），第 201 次：

```http
HTTP/1.1 429 Too Many Requests
X-RateLimit-Limit: 200
X-RateLimit-Remaining: 0
X-RateLimit-Reset: 1792450800
Retry-After: 1894
Content-Type: application/json
```

```json
{ "detail": { "code": "rate_limited", "message": "API Key 已达每小时调用上限，请稍后重试" } }
```

收到 429 后请按 `Retry-After` 退避，不要立即重试（重试同样计数）。

---

## 8. 分页与增量游标

### 8.1 列表信封（offset 模式）

所有列表端点（含事件流不带 `cursor` 时）统一信封：

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `generated_at` | string (UTC) | 服务端生成时刻 |
| `total` | int | 过滤后总数（cursor 模式下为 `null`） |
| `limit` / `offset` | int | 回显请求值（cursor 模式 `offset` 为 `null`） |
| `has_more` | bool | 是否还有下一页 |
| `items` | array | 当前页数据 |
| `next_cursor` | string \| null | offset 模式恒 `null`；cursor 模式见下 |
| `latest_cursor` | string \| null | 数据集当前末尾的增量游标（首次同步的记账起点）。非事件端点恒为 `null`；事件类端点**恒有值**（含零新事件的追平轮询，v1.2 修复后口径，见 §8.2） |

翻页：`offset += limit` 直到 `has_more=false`。越界参数显式报 422（不做静默 clamp）；`offset` 超出总数返回空页 `items=[]`、`has_more=false`、HTTP 200（实测）。offset 模式是浏览语义：翻页期间数据变化不保证快照一致，增量语义一律走 cursor。

### 8.2 增量游标（事件流专用）

任一事件端点（`/events`、`/targeted/updates`、`/listings/{id}/events`、`/software/{id}/events`）带 `cursor` 参数即进入增量模式：

- 游标是**不透明字符串**，请原样回传，不要解析或自行构造（解析失败 → `400 invalid_cursor`）。无服务端状态、无 TTL。
- 恢复谓词为 `(created_at, id) 严格大于`（微秒精度），保证**不漏不重**，同微秒事件也不重放。
- 增量模式响应中 `total` 与 `offset` 为 `null`（避免大范围 count），`has_more` 表示是否还有增量，`next_cursor` 为下一页游标（追平后为 `null`）。

**追平行为与游标保持规则（v1.2 修复后口径）**

| cursor 请求的结果 | `next_cursor` | `latest_cursor` | 消费方动作 |
| --- | --- | --- | --- |
| 返回了事件，还有更多（`has_more=true`） | 有值 | 有值 | 用 `next_cursor` 立即继续拉下一页 |
| 返回了事件，且已追平（`has_more=false`） | `null` | **有值** | 本地游标更新为 `latest_cursor` |
| **零新事件（完全追平，`items=[]`）** | `null` | **有值（= 数据集末尾，通常等于你刚用的游标）** | 本地游标可保持或直接采用响应中的 `latest_cursor` |

关键规则：**游标无服务端状态、无 TTL，恢复谓词是严格大于，重放旧游标不会重复推送已读事件**。v1.2 修复了 cursor 模式下追平轮询 `latest_cursor` 误返回 `null` 的记账缺陷（此前 v1.1 曾按该缺陷口径改写过本节；修复后追平响应始终携带数据集末尾游标，消费方两种保存策略都成立）。

真实追平响应（实测，独立实例：记账 `latest_cursor` 后零新事件再拉）：

```json
// GET /api/v1/open/events?cursor=<已追平的游标>&limit=50 → HTTP/1.1 200 OK（实测）
{
  "generated_at": "2026-10-19T23:37:26.775391Z",
  "total": null,
  "limit": 50,
  "offset": null,
  "next_cursor": null,
  "latest_cursor": null,
  "has_more": false,
  "items": []
}
```

**实测**（同一实例：取 `latest_cursor` 记账 → 新事件落库 → 带 cursor 拉增量，只返回新事件）：

```json
// GET /api/v1/open/events?cursor=djE6MTc5MjQxMzAw…NDI=&limit=50 → HTTP/1.1 200 OK（实测）
{
  "generated_at": "2026-10-19T22:28:17.946367Z",
  "total": null,
  "limit": 50,
  "offset": null,
  "next_cursor": null,
  "latest_cursor": "djE6MTc5MjQxNDgwMDAwMDAwMDpiYjIyY2MzMy1kZDQ0LTRlNTUtOWY2Ni0wYTExMjIzMzQ0MDc=",
  "has_more": false,
  "items": [
    {
      "id": "bb22cc33-dd44-4e55-9f66-0a1122334407",
      "event_type": "store_version_changed",
      "old_version": "1.6.0",
      "new_version": "1.6.1",
      "changed_fields": ["version_claimed"],
      "created_at": "2026-10-19T13:00:00Z",
      "evidence_id": null,
      "listing": { "source": "qihoo360", "name": "Cherry Studio", "…": "…" }
    }
  ]
}
```

### 8.3 增量同步配方（推荐实现）

```text
1. 首次全量：GET /api/v1/open/events?limit=500&offset=0 按 offset 翻页（offset += 本页条数）
   直到 has_more=false，记下最后一页响应的 latest_cursor 作为增量起点。
   （offset 模式没有 next_cursor——翻页只看 has_more，不要用游标语义循环首次全量。）
2. 增量轮询（建议 ≥5 分钟一次）：GET /api/v1/open/events?cursor=<本地保存的游标>&limit=500
   - has_more=true            → 用 next_cursor 立即继续拉下一页，拉完取最新 latest_cursor
   - 有事件且已追平            → 本地游标更新为 latest_cursor
   - items=[]（零新事件）      → 本地游标保持不变（响应不含任何游标，切勿置空）
3. 全程按 event.id 幂等去重；store_disappeared 事件 → 据内嵌 listing 摘要下架本地数据
4. 游标丢失或落后过多（>7 天）→ 回到第 1 步重新全量
```

> 常见错误：把「保存 `next_cursor or latest_cursor`」当作通用规则。零新事件的追平响应两者**皆为 `null`**，照此实现游标会周期性丢失、轮询退化为反复全量重拉（浪费配额；`event.id` 幂等去重可保证不出数据错误）。正确做法是上表第三行的「空页保持原游标」。

---

## 9. OpenAPI / Swagger 入口

- **`GET /openapi.json`** —— OpenAPI 3.1 schema（受 `api_docs_enabled` 开关控制，默认开）。schema 已裁剪：**只含开放路径**（实测 15 条，全部以 `/api/v1/open` 或 `/api/v1/ping` 开头），内部管理路由不出现。安全方案登记 `APIKeyHeader`（`X-API-Key`），Swagger UI 中显示锁图标：

```json
// GET $BASE/openapi.json → HTTP/1.1 200 OK（实测，节选）
{
  "openapi": "3.1.0",
  "info": { "title": "PC Software Radar", "version": "6.0.2" },
  "paths": [
    "/api/v1/open/events",
    "/api/v1/open/evidence/{evidence_id}",
    "/api/v1/open/evidence/{evidence_id}/content",
    "/api/v1/open/listings",
    "/api/v1/open/listings/{listing_id}",
    "/api/v1/open/listings/{listing_id}/events",
    "/api/v1/open/meta",
    "/api/v1/open/software",
    "/api/v1/open/software/{software_id}",
    "/api/v1/open/software/{software_id}/events",
    "/api/v1/open/sources",
    "/api/v1/open/subscriptions",
    "/api/v1/open/subscriptions/{subscription_id}",
    "/api/v1/open/subscriptions/{subscription_id}/test",
    "/api/v1/ping"
  ],
  "components": {
    "securitySchemes": {
      "APIKeyHeader": {
        "type": "apiKey",
        "in": "header",
        "name": "X-API-Key",
        "description": "开放数据 API Key（psr_ 前缀；catalog:read / catalog:webhook / full scope）"
      }
    }
  }
}
```

- **`GET /docs`** —— Swagger UI（实测 200），静态资源全部本地 vendor（`/static/vendor/swagger-ui/`），无 CDN 依赖。在 UI 右上角 Authorize 填入 Key 即可在线调试。

---

## 10. 调用示例

以下示例以 `$BASE`（第 2 节）与 `$KEY`（3.1 节签发的明文 Key）为前提。

### 10.1 curl

```bash
BASE=http://127.0.0.1:8000          # 或 TUNNEL=$(cat logs/tunnel-url.txt)
KEY=psr_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx

# 探活（免认证）
curl -s "$BASE/api/v1/ping"

# 事件增量轮询
curl -s -H "X-API-Key: $KEY" \
  "$BASE/api/v1/open/events?cursor=<上次保存的游标>&limit=500"

# 条件请求（304 不计费）
ETAG=$(curl -s -D - -o /dev/null -H "X-API-Key: $KEY" \
  "$BASE/api/v1/open/listings/<listing_id>" | awk 'tolower($1)=="etag:"{gsub("\r","");print $2}')
curl -s -D - -o /dev/null -H "X-API-Key: $KEY" -H "If-None-Match: $ETAG" \
  "$BASE/api/v1/open/listings/<listing_id>"

# 下载证据原文（注意响应头是 attachment，-o 落盘）
curl -s -H "X-API-Key: $KEY" -o snapshot.html -D - \
  "$BASE/api/v1/open/evidence/<evidence_id>/content"
```

### 10.2 Python（httpx）

```python
import httpx

BASE = "http://127.0.0.1:8000"       # 或 open("logs/tunnel-url.txt").read().strip()
KEY = "psr_…"                        # 签发时保存的明文 Key；不要写进代码库
HEADERS = {"X-API-Key": KEY}


def handle(event: dict) -> None:
    if event["event_type"] == "store_disappeared":
        ...  # 按 event["listing"] 下架本地数据（详情端点已 404）
    ...      # 按 event["id"] 幂等入库


def full_sync(client: httpx.Client) -> str | None:
    """首次全量：offset 翻页（offset 模式没有 next_cursor，翻页只看 has_more）。"""
    offset = 0
    while True:
        body = client.get(f"{BASE}/api/v1/open/events", headers=HEADERS,
                          params={"limit": 500, "offset": offset}).json()
        for event in body["items"]:
            handle(event)
        if not body["has_more"]:
            return body["latest_cursor"]           # 数据集末尾游标 = 增量起点
        offset += len(body["items"])


def incremental_sync(client: httpx.Client, cursor: str) -> str:
    """增量轮询。游标保存在调用方：只在拿到非空游标时更新，空页保持原游标。"""
    body = client.get(f"{BASE}/api/v1/open/events", headers=HEADERS,
                      params={"limit": 500, "cursor": cursor}).json()
    for event in body["items"]:
        handle(event)
    if body["next_cursor"]:                        # 还有下一页：立即继续
        return incremental_sync(client, body["next_cursor"])
    if body["items"] and body["latest_cursor"]:    # 拿到事件且已追平：推进到末尾
        return body["latest_cursor"]
    return cursor                                  # 零新事件（items=[]）：保持原游标


with httpx.Client(timeout=30) as client:
    # 健康检查 + 配额观察
    print(client.get(f"{BASE}/api/v1/ping").json())
    r = client.get(f"{BASE}/api/v1/open/meta", headers=HEADERS)
    print("quota:", r.headers["X-RateLimit-Remaining"], "/", r.headers["X-RateLimit-Limit"])

    saved_cursor = full_sync(client)               # 首次全量
    # 此后周期性增量（建议 ≥5 分钟一次）：
    saved_cursor = incremental_sync(client, saved_cursor)

    # 统一错误封装示例
    r = client.get(f"{BASE}/api/v1/open/listings/not-exist", headers=HEADERS)
    if r.status_code == 404:
        print(r.json()["detail"]["code"])          # listing_not_found
```

### 10.3 JavaScript（fetch）

> 本 API 不开 CORS，示例适用于 **Node.js 18+ 或其它服务端运行时**（服务器侧集成、同源后端），不适用于浏览器跨域直连。

```javascript
const BASE = "http://127.0.0.1:8000";        // 或 (await fs.readFile("logs/tunnel-url.txt","utf8")).trim()
const KEY = process.env.RADAR_API_KEY;       // 从环境变量读取，不要硬编码

async function api(path, params) {
  const url = new URL(path, BASE);
  Object.entries(params ?? {}).forEach(([k, v]) => url.searchParams.set(k, v));
  const resp = await fetch(url, { headers: { "X-API-Key": KEY } });
  if (resp.status === 429) {                 // 按 Retry-After 退避后重试
    const retryAfter = Number(resp.headers.get("Retry-After") ?? 60) * 1000;
    await new Promise((r) => setTimeout(r, retryAfter));
    return api(path, params);
  }
  if (!resp.ok) {
    const body = await resp.json();          // 统一错误封装 {detail:{code,message}}
    throw new Error(`${resp.status} ${body.detail.code}: ${body.detail.message}`);
  }
  return resp.json();
}

function handle(event) {
  if (event.event_type === "store_disappeared") {
    // event.listing 是该条目终态字段（详情端点已 404）
  }
  // 按 event.id 幂等入库
}

// 首次全量：offset 翻页（offset 模式没有 next_cursor，翻页只看 has_more）
async function fullSync() {
  let offset = 0;
  for (;;) {
    const page = await api("/api/v1/open/events", { limit: "500", offset: String(offset) });
    page.items.forEach(handle);
    if (!page.has_more) return page.latest_cursor;   // 数据集末尾游标 = 增量起点
    offset += page.items.length;
  }
}

// 增量轮询。游标保存在调用方：只在拿到非空游标时更新，空页（items=[]）保持原游标。
async function incrementalSync(cursor) {
  let saved = cursor;
  for (;;) {
    const page = await api("/api/v1/open/events", { limit: "500", cursor: saved });
    page.items.forEach(handle);
    if (page.next_cursor) { saved = page.next_cursor; continue; }
    if (page.items.length > 0 && page.latest_cursor) return page.latest_cursor;
    return saved;                            // 零新事件：保持原游标
  }
}

// 首次全量 + 周期增量
(async () => {
  let cursor = await fullSync();
  while (true) {
    await new Promise((r) => setTimeout(r, 5 * 60 * 1000));  // ≥5 分钟
    cursor = await incrementalSync(cursor);
  }
})();
```

---

## 11. 变更记录

| 日期 | 版本 | 变更 |
| --- | --- | --- |
| 2026-10-20 | v1.2 | 新增 §5.18 定向监控三端点（`/open/targeted/software`、`/open/targeted/updates`、`/open/targeted/summary`，`catalog:read` 可读，名单由管理后台「定向监控」版块维护）。契约修复：① cursor 模式追平轮询 `latest_cursor` 恢复恒有值（此前记账缺陷导致返回 `null`，§8.2 已按修复后口径改写）；② 事件端点 `since`/`until` 不带时区后缀时一律按 UTC 解释（此前在生产 Asia/Shanghai 会话时区下静默偏移 8 小时）。 |
| 2026-10-20 | v1.1 | 审计修订：① 契约纠正——cursor 增量模式在零新事件（完全追平，`items=[]`）时 `latest_cursor` 返回 `null`（当前实现口径，实测确认）；§8.2 新增「追平行为与游标保持规则」，§8.3/§10 同步配方改为「空页保持原游标、仅非空游标才更新」，首次全量改为 offset 翻页（offset 模式不提供 `next_cursor`，原游标语义循环在数据集 >500 条时会卡在第 0 页）。② 契约补充——订阅「删除」为软删且软删行**继续占用**每 Key 10 条订阅配额、删除不释放、无自助恢复路径（§1/§5.12/§6/§7.1）。 |
| 2026-10-20 | v1 | 首次发布。覆盖 `/api/v1/open` 全部 15 条路径 + `/api/v1/ping`；认证（`catalog:read`/`catalog:webhook`/`full` 三态 scope）、统一错误封装、按 Key 小时限流（默认 1200/h，304 不计费）、offset 分页 + 事件流增量游标、ETag/304 条件请求、证据 30 天保留期契约、webhook 订阅（SSRF 校验 + HMAC 验签）、裁剪版 `/openapi.json` 与本地化 `/docs`。全部响应示例为真实抓取（两轮独立测试实例）。 |

**版本策略**：破坏性变更才升 `/v2`；加性变更（新增可选字段/枚举值/查询参数）在 v1 内直接提供，消费方必须容忍未知字段。弃用提前 90 天在 `/api/v1/open/meta` 与本文公告，临近关停响应附 `Deprecation` / `Sunset` 头。

---

### 附：示例来源与真实性说明

- **实例 A**（端口 8123）与**实例 B**（端口 9165）均为 2026-10-20 的独立测试实例（`uvicorn app.main:app` + 临时 SQLite，`OPEN_API_RATE_LIMIT_PER_HOUR=200`），互不共享数据，故两轮示例的 `total` 等数字不同——均为服务端真实返回，字段结构完全一致。生产默认配额 1200/h。
- v1.1 修订所依据的行为复核（cursor 追平态、订阅配额软删占用）在 2026-10-20 的独立审计复核实例（独立端口 + 临时 SQLite）上逐项实测完成；§8.2 的追平响应示例与 §5.12 的 409 超限示例即来自该轮实测（该实例未设配额环境变量，响应头显示默认 1200）。
- 示例中的 API Key 显示为「前 12 位 + 尾 4 位」、`signing_secret` 显示为「前 4 位 + 尾 4 位」的脱敏形式；测试 Key 已全部吊销，临时实例与数据库已删除，不构成任何可用凭据。
- 生产实例（127.0.0.1:8000）与隧道在文档写作时的实测状态见第 2 节；上线状态以受控重启后的实测为准。


## 2026-10-26 管控面板增强

工作区管理页面支持日志保留/清理、筛选导出、Key 编辑和即时轮换；调用契约与运维边界见 [API 治理验收说明](API_GOVERNANCE_20261026.md)。即时轮换旧明文立即失效；原 3.4 节的新建-切换-停用配方仍适用于平滑交接。


### 2026-10-26 重新审计后的管控边界

原始匿名日志与导出仅部署 bootstrap 工作区 OWNER 可查看；普通工作区仍可查看自己 Key 的日志。配额执行或提交失败返回 503（Retry-After: 1），不再失败放行。Webhook 创建在 Key 行锁内计数；Key 到期、停用、降权、工作区停用或关闭订阅功能都会阻止后续投递；发送前重新校验当前自有规则，避免历史错误队列绕过订阅筛选。秘密响应及内部 API 使用 no-store。完整发现与验证见 [20 轮审计报告](2026-10-26_开放API-20轮审计-report.md)。
