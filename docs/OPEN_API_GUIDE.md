# 开放 API 接入文档

适用版本：v1，2026-10-27。面向服务端批量同步软件目录、定向名单当前版本、版本更新和新软件发现。请求只读取已采集的数据，不会触发即时抓取；商店最新发布与本服务发现之间存在采集间隔。

[Swagger 交互调试](/docs) · [OpenAPI JSON](/openapi.json) · [Python 同步示例](/static/api-examples/radar_sync.py) · [Node.js 示例](/static/api-examples/radar_query.mjs) · [真实调用记录](/static/api-live-examples.json)

[TOC]

## 0. 一起拉取三个来源的新发现与版本更新

同一个事件流可同时筛选两类事件，省略 source 即合并腾讯、360、联想。不需要调用端再过滤信息变化和下架事件：

```http
GET /api/v1/open/events?event_types=store_first_seen&event_types=store_version_changed&cursor=start&limit=500
X-API-Key: <完整只读密钥>
```

```bash
curl --fail-with-body --get "$RADAR_BASE/api/v1/open/events" \
  -H "X-API-Key: $RADAR_API_KEY" \
  --data-urlencode 'event_types=store_first_seen' \
  --data-urlencode 'event_types=store_version_changed' \
  --data-urlencode 'cursor=start' --data-urlencode 'limit=500'
```

每页最多 500 条，两类事件合并按 created_at、id 升序，不是每类各返回 500 条。处理整页成功后保存 resume_cursor；has_more=true 时保持两个 event_types 不变并用该断点立即拉下一页。has_more=false 时结束本轮，下次仍用同一断点；空页保持断点不变。每个事件的 event_type 表示其具体类型。

自动分页、写入调用方 SQLite 和下次增量续拉：

```bash
python radar_sync.py --mode changes --state combined-changes.sqlite3
```

再次执行同一命令会从已保存的合并流断点继续。Node.js 单页示例：`node radar_query.mjs changes`；用 RADAR_CURSOR 设置已成功处理的断点。管控页选择“三个来源新发现＋版本更新”即可复制当前站点的 PowerShell 或 curl 命令。

新参数 event_types 采用重复查询参数（数组），最多 4 项，按任一类型匹配；重复值去重。不能使用逗号拼接，也不能同时传旧的 event_type；同时传两种参数返回 400 conflicting_event_types。旧的单个 event_type 调用保持兼容，不传两种参数时保持各接口原有默认行为。支持该参数的事件接口：/events、/targeted/updates、/listings/{listing_id}/events、/software/{software_id}/events。

### 0.1 合并筛选真实调用结果

2026-10-27 15:44（Asia/Shanghai）使用固定 until 时间边界验证，未向生产库注入测试发现事件：

| 验证项 | 实际结果 |
| --- | --- |
| 合并事件 | 5935 条，12 页（每页最多 500） |
| 新软件发现 | 4947 条 |
| 版本变化 | 988 条 |
| 腾讯 / 360 / 联想 | 139 / 4663 / 1133 条 |
| 信息变化 / 下架混入 | 0 条 |
| 合并流重复 ID | 0 条 |
| Python 首次同步 | 5935 条写入调用方 SQLite，保存已消费断点 |
| Python 再次执行 | 0 条新事件，0 条重复写入，断点保持 |
| Node.js 示例 | 返回 500 条，has_more=true，可用 resume_cursor 继续 |

真实请求、分页检查和示例执行结果见“真实调用记录”的 multi_event_filter_verification 字段。空轮询只证明该查询已追平；新事件到来时继续使用相同筛选条件与断点。新增事件在断点后同时有两种类型的场景，另由隔离回归验证。

## 1. 先选查询方式

| 目的 | 方法与路径 | 关键参数 |
| --- | --- | --- |
| 同时拉新发现和版本更新，合并三个来源 | GET /api/v1/open/events | 重复 event_types=store_first_seen 与 event_types=store_version_changed；cursor=start |
| 批量取定向名单及各来源当前版本 | GET /api/v1/open/targeted/software | limit=500；可重复传 entry_ids 选择最多 100 条 |
| 只取定向名单的版本升级 | GET /api/v1/open/targeted/updates | event_type=store_version_changed |
| 看定向名单规模与更新概况 | GET /api/v1/open/targeted/summary | 无 |
| 三个来源的版本升级明细 | GET /api/v1/open/events | event_type=store_version_changed；source 可省略或单选 |
| 三个来源的新软件发现明细 | GET /api/v1/open/events | event_type=store_first_seen；source 可省略或单选 |
| 查询商店当前在架版本 | GET /api/v1/open/listings | source、q、limit、offset |
| 获取描述、操作系统、发行者等详情 | GET /api/v1/open/listings/{listing_id} | 用 matches[].listing_id 或事件 listing.id |
| 获取发现证据与页面快照 | GET /api/v1/open/evidence/{evidence_id} | 用事件 evidence_id；再取 /content |

来源代码固定为 `tencent`（腾讯软件中心）、`qihoo360`（360 软件宝库）、`lenovo`（联想应用商店）。省略 source 表示三个来源合并；单选时每个来源独立保存增量游标。`360`、`qq` 等简称无效。以 GET /api/v1/open/sources 为权威来源清单。

“新软件发现”表示本系统首次发现某个商店条目，不代表软件刚刚发布，也不代表全球首次出现。跨商店同一软件可能有多条发现。版本号按来源原样返回，不能用字符串大小比较来断定升级。

## 2. 地址、认证和权限

本机服务 Base URL：`http://127.0.0.1:8000`。公网使用部署方提供的 HTTPS 域名；控制台中的请求以当前页面所在站点为准。命令行的 RADAR_BASE 必须是根地址，不包含 /api/v1/open。

在“开放 API 管控 → 创建 API Key”签发 `catalog:read` Key，妥善保存仅显示一次的明文。`catalog:webhook` 包含只读能力，另可管理本 Key 的 Webhook；`full` 仅供内部管理。Key 的工作区决定定向名单可见范围，普通目录为共享目录。

二选一请求头，切勿把 Key 放入 URL 或示例文件：

```http
X-API-Key: <创建时保存的完整密钥>
```

```http
Authorization: Bearer <创建时保存的完整密钥>
```

登录 Cookie 不能代替开放 API Key。请求均用 UTF-8 JSON。API 不开启跨域 CORS，应从自己的后端调用，避免将 Key 暴露给浏览器访问者。

PowerShell 环境准备：

```powershell
$env:RADAR_BASE = 'http://127.0.0.1:8000'
$env:RADAR_API_KEY = Read-Host '粘贴只读 API Key'
$headers = @{ 'X-API-Key' = $env:RADAR_API_KEY }
Invoke-RestMethod "$env:RADAR_BASE/api/v1/open/sources" -Headers $headers
```

Bash 环境准备：

```bash
export RADAR_BASE=http://127.0.0.1:8000
read -rsp 'API Key: ' RADAR_API_KEY; export RADAR_API_KEY; echo
curl --fail-with-body "$RADAR_BASE/api/v1/open/sources" -H "X-API-Key: $RADAR_API_KEY"
```

后续 curl 示例使用 Bash；Windows 请使用上面的 Invoke-RestMethod 或下载 Python 示例。

## 3. 批量取定向名单当前版本

```bash
curl --fail-with-body --get "$RADAR_BASE/api/v1/open/targeted/software" \
  -H "X-API-Key: $RADAR_API_KEY" --data-urlencode 'limit=500' --data-urlencode 'offset=0'
```

| 参数 | 类型 | 默认值与约束 |
| --- | --- | --- |
| entry_ids | 重复的 UUID 查询参数 | 可省略；最多 100 个名单 ID；不同工作区、停用、不存在的 ID 不返回；重复 ID 不会重复返回 |
| q | string | 可省略，最多 200 字符；按名单名/归一名模糊过滤，与 entry_ids 取交集 |
| limit | integer | 50，范围 1–500 |
| offset | integer | 0，不能小于 0 |

从上述响应 items[].id 选择两条，再批量查询，不能用商店软件 ID 或名称代替名单 UUID：

```bash
curl --fail-with-body --get "$RADAR_BASE/api/v1/open/targeted/software" \
  -H "X-API-Key: $RADAR_API_KEY" \
  --data-urlencode "entry_ids=$ENTRY_ID_1" --data-urlencode "entry_ids=$ENTRY_ID_2" \
  --data-urlencode 'limit=500'
```

| 响应字段 | 含义 |
| --- | --- |
| items[].id / name / aliases | 名单 ID、原名称、同软件别名 |
| items[].is_active / created_at | 名单启用状态及导入时间 |
| items[].matches | 已确认的商店绑定；空数组表示未匹配，不能理解为“无更新” |
| matches[].listing_id | 本系统商店条目 UUID，用于详情和单条目事件接口 |
| matches[].software_id | 跨来源归一实体 ID，可能为空；不保证所有来源都已归一 |
| matches[].source / store_item_id | 来源和商店自身的 ID；不得混用不同来源的数字 ID |
| matches[].name / version_claimed | 商店名称和当前采集版本；版本可能为空 |
| matches[].is_active | 商店条目是否仍在架；false 时当前版本只是历史末态 |
| matches[].detail_verified_at | 最近成功核验详情页的时间；null 表示未核验，不能声称实时最新 |
| matches[].detail_url / match_type | 原商店链接；绑定类型（含 manual 人工绑定） |
| items[].last_update_at | 已记录的最近版本变化或疑似下架时间；不是详情页核验时间 |

名单列表按 created_at、id 升序，按 has_more 翻 offset。一次请求可取 500 条名单，并非只返回 500 个商店绑定。名单被修改时 offset 全量页不是一致性快照，可定期重新拉取名单并以 ID 覆盖本地数据。

## 4. 定向监控版本更新

```bash
curl --fail-with-body --get "$RADAR_BASE/api/v1/open/targeted/updates" \
  -H "X-API-Key: $RADAR_API_KEY" \
  --data-urlencode 'event_type=store_version_changed' --data-urlencode 'cursor=start' \
  --data-urlencode 'limit=500'
```

省略 event_type 时返回“版本变化 + 疑似下架”，不是纯升级流。需要纯版本更新请显式指定 store_version_changed。显式指定其他合法类型时按该类型过滤。可重复传 entry_ids（与第 3 节相同），只拉选中的定向软件；省略则拉整个工作区当前活跃名单的绑定。

名单新绑定条目可能已有历史事件，接口会返回该条目的已有历史，并不限于绑定之后。增量游标之前才补绑定的历史不会自动重新播放：名单范围变化时重置这条订阅的游标并按 event.id 去重，或对新增 listing_id 单独回补其 /events。

GET /api/v1/open/targeted/summary 返回 entries、active_entries、matched_listings、unmatched_names、updates_24h、updates_7d、updates_24h_by_source。计数窗口是滚动 24 小时/7 天，“更新”包含版本变化与疑似下架；来源计数中缺失键按 0 处理。unmatched_names 是零绑定名单条目数，与商店条目数量不同。

## 5. 三来源版本更新和新软件发现

三来源一起查询升级，省略 source：

```bash
curl --fail-with-body --get "$RADAR_BASE/api/v1/open/events" \
  -H "X-API-Key: $RADAR_API_KEY" --data-urlencode 'event_type=store_version_changed' \
  --data-urlencode 'cursor=start' --data-urlencode 'limit=500'
```

按来源查询新软件发现：

```bash
for source in tencent qihoo360 lenovo; do
  curl --fail-with-body --get "$RADAR_BASE/api/v1/open/events" \
    -H "X-API-Key: $RADAR_API_KEY" --data-urlencode "source=$source" \
    --data-urlencode 'event_type=store_first_seen' --data-urlencode 'cursor=start' \
    --data-urlencode 'limit=500'
done
```

按时间浏览最近版本变化（返回倒序，适合展示）：

```bash
curl --fail-with-body --get "$RADAR_BASE/api/v1/open/events" \
  -H "X-API-Key: $RADAR_API_KEY" --data-urlencode 'source=tencent' \
  --data-urlencode 'event_type=store_version_changed' \
  --data-urlencode 'since=2026-10-26T00:00:00+08:00' \
  --data-urlencode 'until=2026-10-27T00:00:00+08:00' --data-urlencode 'limit=500'
```

| 参数 | 适用接口 | 说明 |
| --- | --- | --- |
| source | /events、/targeted/updates | 单个来源；省略为全部 |
| event_type | 所有事件接口 | 单个类型：store_first_seen、store_version_changed、store_metadata_changed、store_disappeared |
| event_types | 所有事件接口 | 重复参数，最多 4 项，类型之间取 OR；不能和 event_type 同时使用，非法值/逗号拼接/超限返回 422 |
| q | /events、/targeted/updates | 商店当前名称模糊过滤，最多 200 字符 |
| since / until | /events、/targeted/updates | 按事件 created_at 过滤，[since, until)；建议 RFC3339 明确时区；无时区按 UTC |
| limit / offset | 所有事件接口 | 50 / 0；limit 1–500，offset ≥ 0；offset 模式倒序 |
| cursor | 所有事件接口 | start 从头顺序消费，后续用 resume_cursor；有 cursor 时 offset 被忽略，total/offset 为 null |
| entry_ids | 仅 /targeted/software、/targeted/updates | 重复传名单 UUID，最多 100 个 |

## 6. 事件详情、当前目录与发现证据

| 事件响应字段 | 类型与含义 |
| --- | --- |
| id | string，事件唯一 ID；按此幂等处理 |
| event_type | string，事件类型 |
| old_version / new_version | string 或 null，事件发生时的版本变化 |
| changed_fields | string[]，变化字段名 |
| created_at | UTC 时间，本系统发现/记录时间，不是厂商发布时间 |
| evidence_id | string 或 null；快照元数据入口 |
| listing | 商店条目摘要，含 id、source、store_item_id、name、version_claimed、publisher_claimed、category、license_type、icon_url、detail_url、software_id、first_seen_at、last_seen_at、detail_verified_at |

listing 是查询时的目录状态，可能已发生后续更新；历史版本必须看事件 old_version/new_version。first_seen_at 是条目首次入库时间，last_seen_at 是最近目录观测时间，detail_verified_at 是详情页核验时间，三者不同。新发现事件的 new_version 也可能为 null，不能据此丢弃事件。

取到事件后，按以下链路获取更多详情：

```bash
curl --fail-with-body "$RADAR_BASE/api/v1/open/listings/$LISTING_ID" -H "X-API-Key: $RADAR_API_KEY"
curl --fail-with-body "$RADAR_BASE/api/v1/open/listings/$LISTING_ID/events?limit=50" -H "X-API-Key: $RADAR_API_KEY"
curl --fail-with-body "$RADAR_BASE/api/v1/open/evidence/$EVIDENCE_ID" -H "X-API-Key: $RADAR_API_KEY"
curl --fail-with-body "$RADAR_BASE/api/v1/open/evidence/$EVIDENCE_ID/content" -H "X-API-Key: $RADAR_API_KEY" -o evidence-page.html
```

LISTING_ID、EVIDENCE_ID 分别取 listing.id 和 evidence_id，仅 evidence_id 非空时请求证据。目录详情增加 os_claimed、description、store_date。证据元数据包含 id、event_id、source、url、fetched_at、http_status、content_type、sha256、size_bytes、available_until。原文端点返回文件内容而非 JSON；缺失或已过保留期会返回 410，不能假定快照永久可下载。下架事件仍保留在事件流，目录详情可能已返回 404。

## 7. 分页与可靠增量消费

列表/事件统一分页外壳：generated_at、total、limit、offset、has_more、next_cursor、latest_cursor、resume_cursor、items。来源接口直接返回数组，summary/meta/详情返回对象，不使用分页壳。

| 模式 | 用法与顺序 | 断点处理 |
| --- | --- | --- |
| offset 浏览 | 不传 cursor；total/offset 有值；事件按 created_at、id 倒序 | has_more=true 时 offset += items.length |
| cursor 同步 | 首次 cursor=start；按 created_at、id 升序；total/offset 为 null | 成功处理整页后保存 resume_cursor；has_more=true 立即继续，否则稍后轮询 |
| 从此刻开始 | 首次浏览接口获取 latest_cursor，主动放弃已有历史 | 只适合明确不需要历史的场景；无事件时使用 start |

`latest_cursor` 是查询时数据集末尾，不一定是本页最后交付的事件，不能在未处理完分页时把它作为消费断点。同步统一保存 `resume_cursor`，即已交付页末尾；空页保持原游标。next_cursor 只在还有更多页时非空。不要解析或自行拼装不透明游标。

游标与查询条件一起保存：路径、source、event_type/event_types、q、entry_ids、since/until 任一变化就建立新的订阅断点。滚动 since + 旧 cursor 不宜混用，容易人为漏过事件。不要用“上一轮本地时间”代替游标；同一微秒的多条事件依赖 id 排序。

本服务以事件时间和 ID 排序，不是数据库提交序号。极端并发事务延后提交、历史回灌、事后名单绑定或 q 依赖的名称变化可能使旧事件落在游标之前。需要严格完整的同步时，定期用固定时间重叠窗口（例如近 24 小时，按自己的写入延迟调整）从 start 回补并按 event.id 去重；批量历史导入后重跑相应历史范围。空页只表示该过滤下暂时追平，不表示采集器已核验所有软件。

下载 Python 示例可直接全量分页、保存原始事件到 SQLite 并持久化断点，写事件和更新断点在同一事务；崩溃后可重放去重。默认只同步所选流，不触发采集或通知：

```bash
python radar_sync.py --mode targeted-current --output targeted-current.json
python radar_sync.py --mode targeted-updates --state radar-sync.sqlite3
python radar_sync.py --mode changes --state radar-sync.sqlite3
python radar_sync.py --mode source-updates --source all --state radar-sync.sqlite3
python radar_sync.py --mode discoveries --source tencent --state radar-sync.sqlite3
```

脚本只需 Python 3.10+ 标准库。读取 RADAR_BASE、RADAR_API_KEY。--source all 合并三个来源，或选单一来源；重复 --entry-id 选择定向名单。首次从 start 拉完现有历史，下次从已保存断点继续。无数据也会建立 start 断点；事件数大时首次拉取可能消耗较多配额。脚本运行一次后退出，生产周期由调用方调度。`--reset` 重置该流断点重新扫描，已有事件仍按 ID 去重；`--since` 可用于固定时间窗口回补，该过滤有独立断点。不同 Base URL、过滤条件、Key 指纹各自独立保存断点，避免切换工作区后误用旧游标；Key 轮换后会新建流并重新同步。

Node.js 18+ 示例（只查询一页，响应完整打印，不自动持久化）：

```bash
node radar_query.mjs targeted-current
node radar_query.mjs targeted-updates
node radar_query.mjs changes
node radar_query.mjs source-updates qihoo360
node radar_query.mjs discoveries lenovo
```

## 8. 完整端点索引

所有路径除 /ping 外均以 /api/v1/open 为前缀。字段精确类型、枚举及请求模型以本实例 /openapi.json 为准。

| 方法与相对路径 | 请求参数 | 返回与权限 |
| --- | --- | --- |
| GET /api/v1/ping（完整路径） | 无 | pong/version/generated_at；免认证，不代表数据库或采集健康 |
| GET /meta | 无 | app_name/app_version/auth/rate_limit_per_hour/endpoints；配额字段为部署默认，Key 实际配额看响应头 |
| GET /sources | 无 | 来源数组，含 health_status/last_success_at/consecutive_failures |
| GET /listings | q/source/category/publisher/limit/offset | 在架商店摘要分页；分类和发行者精确匹配 |
| GET /listings/{listing_id} | If-None-Match 可选 | 商店完整详情，支持 ETag/304 |
| GET /listings/{listing_id}/events | event_type 或 event_types/limit/offset/cursor | 单条目事件分页；要求当前目录可见 |
| GET /events | 见第 5 节 | 历史事件分页，保留下架事件 |
| GET /targeted/software | 见第 3 节 | 当前 Key 工作区活跃名单及商店绑定 |
| GET /targeted/updates | 见第 4、5 节 | 当前 Key 工作区名单对应历史事件 |
| GET /targeted/summary | 无 | 定向库规模、匹配数、滚动更新计数 |
| GET /software | q/verification_status/limit/offset | 跨来源实体分页，含 canonical_name/publisher/confidence/listing_count |
| GET /software/{software_id} | If-None-Match 可选 | 实体 + 在架 listings，支持 ETag/304 |
| GET /software/{software_id}/events | event_type 或 event_types/limit/offset/cursor | 一个实体跨来源事件分页 |
| GET /evidence/{evidence_id} | 无 | 证据元数据 |
| GET /evidence/{evidence_id}/content | If-None-Match 可选 | 原文文件流，支持 ETag/304 |
| GET /subscriptions | 无 | 本 Key 的订阅数组 |
| POST /subscriptions | JSON：name/url/event_types/sources/categories/keywords | 需要 catalog:webhook；返回订阅 + 仅一次 signing_secret |
| DELETE /subscriptions/{subscription_id} | 无 | 本 Key 订阅停用，规则/渠道行保留，仍占订阅配额 |
| POST /subscriptions/{subscription_id}/test | 无 | 本 Key 订阅测试结果，会向订阅地址发真实测试通知 |

订阅 url 须 HTTPS 且通过公网地址检查，空的筛选数组表示该维度不限；keywords 最多 50 项。Key 到期/停用/降权后不再发送；重新启用 Key 不会自动启用已停用订阅。签名规范和 Webhook 详细接入见 [历史扩展参考](/static/api-extended-reference.md) §5.11–5.12；拉取上述三类数据只需只读 Key，无需订阅。

## 9. 错误、配额与缓存

```json
{"detail":{"code":"unknown_source","message":"未知来源：bad，可用值见 /sources"}}
```

| HTTP 状态 | 常见 code | 处理 |
| --- | --- | --- |
| 400 | unknown_source / invalid_cursor / conflicting_event_types / invalid_request | 修正来源/游标/请求；不要原样重试 |
| 401 | unauthorized | 缺少或无效 Key，或已到期/吊销；重新配置有效 Key |
| 403 | forbidden | 权限或工作区不可用；检查 scope 和所属工作区 |
| 404 | listing_not_found / software_not_found / evidence_not_found / not_found | 检查资源；下架时从事件流保留的 listing 摘要读取末态 |
| 410 | evidence_expired | 快照已缺失或过期；保留元数据，停止重复下载 |
| 422 | validation_error | 检查 limit、UUID、时间、枚举等类型与范围 |
| 429 | rate_limited | 按 Retry-After 秒数等待；限流头给出 UTC 整点配额 |
| 500 / 503 | internal_error / service_unavailable | 记录 X-Request-ID，有限次数退避重试；503 可能是配额存储不可用 |

错误返回 detail.code、detail.message，响应头含 X-Request-ID。正确识别 Key 后，响应包含 X-RateLimit-Limit、X-RateLimit-Remaining、X-RateLimit-Reset（Unix 秒）。每小时配额使用 UTC 整点窗口，不是滑动一小时；每页请求算一次。401 等未识别 Key 的请求不一定带配额头。304 没有响应体且不扣配额；收到 304 使用本地缓存，不调用 JSON 解析。不要对 400/401/403/404/410/422 自动循环重试。

详情支持 If-None-Match，列表/事件不使用 ETag。不要把 null 版本/核验时间当成字符串“null”，也不要把 total=null 的游标响应当作零条数据。

## 10. 本次实测与可复核证据

真实 HTTP 调用响应保存在“真实调用记录”中：包含验证时间、方法、路径、参数、状态码、请求 ID、配额和响应体，完整 Key 不会写入文档。各来源的空结果也如实记录，不用伪造事件补样例。

证据链：真实响应 → 可核对的字段/分页行为 → 上述任务示例与参数表。批量过滤、工作区隔离、空名单、参数错误、从 start 遍历和消费断点由自动化回归覆盖；真实调用验证实际运行实例加载了当前代码。接口读取数据库目录，不承诺每个软件在任何时刻都已拿到厂商最新版本。

### 10.1 真实结果快照

实测时间：2026-10-27 15:16（Asia/Shanghai）。以下为当时响应，并非实时计数。

| 来源 | 全历史版本变化事件 | 全历史新发现事件 |
| --- | --- | --- |
| tencent | 68 | 71 |
| qihoo360 | 395 | 4268 |
| lenovo | 525 | 608 |

定向概览原始响应（GET /api/v1/open/targeted/summary，HTTP 200）：

```json
{
  "entries": 208,
  "active_entries": 208,
  "matched_listings": 247,
  "unmatched_names": 89,
  "updates_24h": 3,
  "updates_7d": 17,
  "updates_24h_by_source": {
    "lenovo": 2,
    "qihoo360": 1
  }
}
```

当前版本响应摘录，仅展示第一条名单；保留真实 ID/版本/核验时间，完整响应见调用记录：

```json
{
  "total": 208,
  "limit": 2,
  "item_excerpt": {
    "id": "089c2f57-cac4-40eb-9b1e-f9b52847b45a",
    "name": "谷歌浏览器",
    "aliases": [],
    "created_at": "2026-10-20T13:07:56.157218Z",
    "is_active": true,
    "matches": [
      {
        "source": "lenovo",
        "listing_id": "985c1f9e-2ce1-4124-843d-96bce0899dc1",
        "software_id": "52ba4a6c-3ba2-42c0-a504-588a7f8407e5",
        "store_item_id": "2661",
        "name": "谷歌浏览器 稳定版",
        "version_claimed": "153.0.8010.37",
        "is_active": true,
        "detail_url": "https://lestore.lenovo.com/detail/2661",
        "match_type": "exact",
        "detail_verified_at": "2026-10-27T06:54:34.956448Z"
      },
      {
        "source": "lenovo",
        "listing_id": "f2d0cb72-1a83-46ad-b78e-6f079cdcafba",
        "software_id": "fb476017-9bdb-4b1b-81e8-43e7af908fd7",
        "store_item_id": "21258",
        "name": "谷歌浏览器 稳定版(64位)",
        "version_claimed": "156.0.8078.48",
        "is_active": true,
        "detail_url": "https://lestore.lenovo.com/detail/21258",
        "match_type": "exact",
        "detail_verified_at": "2026-10-27T06:53:12.553212Z"
      },
      {
        "source": "lenovo",
        "listing_id": "22252c4e-935d-4001-beed-4fef77989503",
        "software_id": "79dacb3e-9e5e-43e7-8ba9-da9705ce498f",
        "store_item_id": "L123044",
        "name": "谷歌浏览器(ARM64)",
        "version_claimed": "155.0.8059.40",
        "is_active": true,
        "detail_url": "https://lestore.lenovo.com/detail/L123044",
        "match_type": "exact",
        "detail_verified_at": "2026-10-27T07:09:24.985141Z"
      },
      {
        "source": "tencent",
        "listing_id": "19aec941-da72-4213-b30d-e4b34aec2fb7",
        "software_id": "52ba4a6c-3ba2-42c0-a504-588a7f8407e5",
        "store_item_id": "21258",
        "name": "谷歌浏览器 稳定版",
        "version_claimed": "151.0.7922.109",
        "is_active": true,
        "detail_url": "https://pc.qq.com/detail/18/detail_21258.html",
        "match_type": "exact",
        "detail_verified_at": "2026-10-27T06:50:20.314824Z"
      },
      {
        "source": "tencent",
        "listing_id": "a418696d-fed0-4aa2-ad70-332dae882d6c",
        "software_id": "52ba4a6c-3ba2-42c0-a504-588a7f8407e5",
        "store_item_id": "2661",
        "name": "谷歌浏览器 稳定版",
        "version_claimed": "153.0.8010.37",
        "is_active": true,
        "detail_url": "https://pc.qq.com/detail/1/detail_2661.html",
        "match_type": "exact",
        "detail_verified_at": "2026-10-27T06:50:20.300787Z"
      },
      {
        "source": "tencent",
        "listing_id": "24353def-8250-43b2-bab3-a3113a6ab412",
        "software_id": "52ba4a6c-3ba2-42c0-a504-588a7f8407e5",
        "store_item_id": "30599",
        "name": "谷歌浏览器 稳定版",
        "version_claimed": "109.0.5414.120",
        "is_active": true,
        "detail_url": "https://pc.qq.com/detail/19/detail_30599.html",
        "match_type": "exact",
        "detail_verified_at": "2026-10-27T05:09:21.685872Z"
      },
      {
        "source": "tencent",
        "listing_id": "628f1fee-d34b-42b7-9ec8-bb23d2decf44",
        "software_id": "52ba4a6c-3ba2-42c0-a504-588a7f8407e5",
        "store_item_id": "30598",
        "name": "谷歌浏览器 稳定版",
        "version_claimed": "109.0.5414.120",
        "is_active": false,
        "detail_url": "https://pc.qq.com/detail/18/detail_30598.html",
        "match_type": "exact",
        "detail_verified_at": "2026-10-27T05:09:56.911734Z"
      }
    ],
    "last_update_at": "2026-10-22T07:05:18.650424Z"
  }
}
```

新软件发现事件原文（联想来源的一条真实事件）：

```json
{
  "id": "06115769-84b2-47f5-9a71-5b144872b1e6",
  "event_type": "store_first_seen",
  "old_version": null,
  "new_version": "2.26.09.16",
  "changed_fields": [
    "name",
    "publisher_claimed",
    "version_claimed",
    "category",
    "license_type",
    "store_date",
    "detail_url",
    "download_reference",
    "os_claimed",
    "description"
  ],
  "created_at": "2026-10-27T02:51:43.865005Z",
  "evidence_id": "66188f14-1a19-44a8-a11c-0c85545ad6d1",
  "listing": {
    "id": "5fdcb0d9-0070-4c8c-a58f-b02648c3c319",
    "source": "lenovo",
    "store_item_id": "L122909",
    "name": "富豪传奇:自由交易",
    "publisher_claimed": null,
    "version_claimed": "2.26.09.16",
    "category": null,
    "license_type": null,
    "icon_url": "https://lsw-fast.lenovo.com.cn/appstore/apps/adp/logo/2019-2026-09-16022803-1789540083077.gif",
    "detail_url": "https://lestore.lenovo.com/detail/L122909",
    "software_id": "32069c4b-6de8-4a94-86dd-f712ddabb451",
    "first_seen_at": "2026-10-27T02:51:43.823211Z",
    "last_seen_at": "2026-10-27T06:26:40.090761Z",
    "detail_verified_at": "2026-10-27T02:51:43.823211Z"
  }
}
```

Python 同步近 24 小时数据实测：定向升级 3 条，三源合并升级 66 条；腾讯新发现 0 条、360 新发现 0 条、联想新发现 8 条。再次拉取同一定向升级流返回 0 条，断点不变。这里的近 24 小时结果与上表全历史计数口径不同。

补充真实全量分页验证（2026-10-27）：Python 示例按三源合并流拉取全历史版本变化 **988 条 / 2 页**，新软件发现 **4947 条 / 10 页**，全部写入调用方 SQLite 并保存页末断点。完整运行结果保存在真实调用记录的 additional_full_sync_verification 字段。
