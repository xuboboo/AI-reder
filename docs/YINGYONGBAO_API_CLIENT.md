# 应用宝核对数据接口：同事接入说明

维护日期：2026-10-31。本文可直接转发给调用方。数据由管理员每日上传的全量核对表产生；接口读取已导入快照，不会替调用方即时抓取应用宝。

## 1. 地址与认证

正式部署地址：`https://radar.ydsdoa.cn/soft`。部署者需先确认该地址已上线新版，并完成首次导入。

```http
GET /soft/api/v1/open/yingyongbao
X-API-Key: 由部署者单独提供的Key
```

- 方法：GET，无请求体；响应为JSON。
- Key由部署者在“开放API管控”签发，建议使用 `catalog:read` 只读权限。Key通过私密渠道单独提供，不写进本文或代码仓库。
- 支持 `X-API-Key`，也可使用 `Authorization: Bearer`；每次请求使用一种认证方式即可。网页登录Cookie不能代替Key。
- 示例从环境变量 `RADAR_API_KEY` 读取Key；可选 `RADAR_BASE_URL` 覆盖地址，值包含 `/soft` 且不要重复拼接该前缀。
- 同事从其他机器访问正式域名，不使用部署者的 `127.0.0.1`。

## 2. 最简调用示例

### curl（Bash）

先在调用环境配置 `RADAR_API_KEY`。以下两次调用分别取最新完整快照的一页、只取标记有更新的一页：

```bash
curl --fail-with-body --get \
  'https://radar.ydsdoa.cn/soft/api/v1/open/yingyongbao' \
  --header "X-API-Key: ${RADAR_API_KEY}" \
  --data-urlencode 'limit=100'

curl --fail-with-body --get \
  'https://radar.ydsdoa.cn/soft/api/v1/open/yingyongbao' \
  --header "X-API-Key: ${RADAR_API_KEY}" \
  --data-urlencode 'updated_only=true' \
  --data-urlencode 'limit=500'
```

### Python：查询一个包名（无需第三方库）

```python
import json
import os
from urllib.parse import urlencode
from urllib.request import Request, urlopen

base = os.environ.get("RADAR_BASE_URL", "https://radar.ydsdoa.cn/soft").rstrip("/")
params = {"package_name": "com.tencent.mobileqq", "limit": 100}
request = Request(base + "/api/v1/open/yingyongbao?" + urlencode(params),
                  headers={"X-API-Key": os.environ["RADAR_API_KEY"]})
with urlopen(request, timeout=30) as response:
    page = json.load(response)
print(json.dumps(page, ensure_ascii=False, indent=2))
```

包名或华军ID查询仍可能有多条映射，应检查 `total` 并按分页规则读取。

## 3. 查询参数

不传参数时，先选择核对时间最新的完整导入批次，再返回该批次的第一页。筛选只发生在选中的批次内，不会因最新表查不到包名而倒查历史表。

| 参数 | 类型 / 默认值 | 说明 |
| --- | --- | --- |
| `updated_only` | boolean，默认false | true仅取 `status=updated`；不表示版本号一定变化 |
| `huajun_id` | string，可选，最长100字符 | 精确匹配华军ID，保留为字符串 |
| `package_name` | string，可选，最长300字符 | 精确匹配包名 |
| `status` | string，可选 | 仅允许updated、unchanged、unavailable、failed |
| `check_date` | YYYY-MM-DD，可选 | 按北京时间的**核对日期**选择当天最新批次，不是上传日期 |
| `import_id` | string，可选 | 精确指定快照ID；分页使用首次响应的 `snapshot.id` |
| `limit` | integer，默认100 | 每页1–2000条 |
| `offset` | integer，默认0 | 从0开始的偏移量，范围0～9223372036854775807，超出返回422 |
| `cursor` | string，可选，最长200字符 | 增量游标，取上次响应的 `latest_cursor`（格式 `yyb:<snapshot-id>`）；快照未变时返回空 items 表示已追平，有新导入批次时返回该批次数据；非法值返回400 `invalid_cursor` |
| `dedupe` | string，默认auto | `package`=按包名合并（同一应用映射多个华军ID时只返回一行，并用 `huajun_ids` 给出全部华军ID）；`none`=逐行返回；`auto`=事件格式默认按包名合并、核对表格式保持逐行 |
| `format` | string，默认checks | `checks`=核对表行（默认）；`events`=软件雷达事件格式（items 含 event_type/old_version/new_version/changed_fields/created_at/listing，只返回 status=updated 的行，另带 huajun_id 等华军字段），供通用更新调度台直接消费。兼容第三方工作台把路径后缀拼进该参数（如 `events/targeted/updates` 只取第一段），未知值返回400 `invalid_format` |

可组合筛选，条件取交集。`updated_only=true&status=unchanged` 会得到空记录集。`import_id` 与 `check_date` 同时提供时必须匹配同一批次，否则404。

例如：

```http
GET /soft/api/v1/open/yingyongbao?huajun_id=49946&limit=100
GET /soft/api/v1/open/yingyongbao?check_date=2026-10-31&updated_only=true&limit=500
```

历史日期不一定存在快照，调用方按实际需求设置日期。

## 4. 成功响应示例

下面为**模拟数据**，展示一次 `limit=1` 的完整响应结构，不代表生产实际记录或数量。时间字符串为带时区的ISO8601；示例中的 `08:30Z` 对应北京时间16:30。

```json
{
  "generated_at": "2026-10-31T08:36:00Z",
  "total": 1,
  "limit": 1,
  "offset": 0,
  "snapshot": {
    "id": "11111111-1111-4111-8111-111111111111",
    "sha256": "0000000000000000000000000000000000000000000000000000000000000000",
    "filename": "应用宝核对结果_20261031_全量.xlsx",
    "checked_at": "2026-10-31T08:30:00Z",
    "imported_at": "2026-10-31T08:35:00Z",
    "summary": {
      "rows": 1,
      "packages": 1,
      "status_counts": {"updated": 1},
      "new_listings": 1,
      "catalog_versions_written": 1,
      "events_created": 1,
      "invalid_package_rows": 0
    }
  },
  "items": [
    {
      "id": "22222222-2222-4222-8222-222222222222",
      "import_id": "11111111-1111-4111-8111-111111111111",
      "listing_id": "33333333-3333-4333-8333-333333333333",
      "huajun_id": "123456",
      "huajun_name": "示例应用",
      "package_name": "com.example.demo",
      "detail_url": "https://sj.qq.com/appdetail/com.example.demo",
      "app_name": "示例应用",
      "version": "2.1.0",
      "baseline_version": "2.0.0",
      "upstream_updated_on": "2026.10.31",
      "status": "updated",
      "status_text": "今日有更新/升级",
      "package_valid": true
    }
  ]
}
```

### 顶层字段

| 字段 | 类型 / 可空 | 含义 |
| --- | --- | --- |
| `generated_at` | datetime，不可空 | 本次响应生成时间，不是数据核对时间 |
| `total` | integer，不可空 | 当前快照内**符合本次筛选条件**的映射记录总数，不是当前页条数 |
| `limit` | integer，不可空 | 本次请求的分页上限 |
| `offset` | integer，不可空 | 本次请求的偏移量 |
| `snapshot` | object，可null | 选中的导入批次；无符合日期的批次或首次尚未导入时为null |
| `items` | array，不可空 | 本页记录，可为空数组；每条是“华军ID＋包名”映射 |
| `latest_cursor` | string，可null | 当前快照的增量游标（`yyb:<snapshot-id>`），保存后下次带 `cursor` 即可增量读取；无快照时为null |
| `resume_cursor` | string，可null | 与 latest_cursor 相同，便于通用同步脚本读取 |
| `next_cursor` | string，可null | 本接口始终为null（使用 `offset` 分页） |
| `has_more` | boolean | `offset + 本页条数 < total` 时为true，按offset继续翻页 |

### 事件格式（可选）

`format=events` 时，每条 `items[]` 映射为软件雷达事件：

```json
{
  "id": "<核对行ID>",
  "event_type": "store_version_changed",
  "old_version": "1.0",
  "new_version": "2.0",
  "changed_fields": ["version_claimed"],
  "created_at": "<快照核对时间>",
  "evidence_id": null,
  "listing": {
    "source": "yingyongbao", "store_item_id": "com.example.app",
    "name": "...", "version_claimed": "2.0",
    "huajun_mappings": [{"huajun_id": "49946", "huajun_name": "...", "page_type": "未注明"}]
  },
  "huajun_id": "49946", "huajun_name": "...", "package_name": "com.example.app",
  "status": "updated", "status_text": "今日有更新/升级",
  "baseline_version": "1.0", "upstream_updated_on": "2026.10.30"
}
```

```bash
curl -s -H "X-API-Key: $KEY" \
  "$BASE/api/v1/open/yingyongbao?updated_only=true&format=events&limit=2000"
```

若消费方只读"已确认的版本变化事件"，也可以直接用原生事件流
`/open/events?source=yingyongbao&event_type=store_version_changed`（同一事件格式、游标增量）。

### 增量读取（推荐）

定时任务按快照增量拉取，无需重复处理历史数据：

```bash
# 首次：不带 cursor，保存响应里的 latest_cursor
curl -s -H "X-API-Key: $KEY" "$BASE/api/v1/open/yingyongbao?updated_only=true&limit=2000"
# → latest_cursor = "yyb:<snapshot-id>"

# 之后：带上保存的 cursor；快照未变 → items 为空（已追平）
curl -s -H "X-API-Key: $KEY" "$BASE/api/v1/open/yingyongbao?updated_only=true&limit=2000&cursor=yyb:<snapshot-id>"
# 新导入批次到达 → 返回该批次的更新行 + 新 latest_cursor，保存继续
```

同一快照内仍用 `offset` 翻页（`has_more=true` 时继续），`import_id` 固定快照。

### snapshot字段

| 字段 | 类型 / 可空 | 含义 |
| --- | --- | --- |
| `id` | string，不可空 | 快照ID；后续页传入 `import_id` |
| `sha256` | string，不可空 | 原文件SHA-256摘要，用于识别重复文件，不是下载地址 |
| `filename` | string，不可空 | 导入时的文件名 |
| `checked_at` | datetime，不可空 | 原表核对时间，用于判断这批数据的新鲜度 |
| `imported_at` | datetime，不可空 | 系统入库时间；补录时可能晚于核对时间 |
| `summary` | object，不可空 | 整批原表的统计，不随本次包名、状态等筛选变化 |

### snapshot.summary字段

| 字段 | 类型 | 含义 |
| --- | --- | --- |
| `rows` | integer | 整批入库的映射记录数 |
| `packages` | integer | 整批按包名去重的数量 |
| `status_counts` | object | 状态→映射记录数；未出现的状态可能没有键，调用方按0处理 |
| `new_listings` | integer | 本批次新建的软件目录条目数量 |
| `catalog_versions_written` | integer | 本批次写入目录版本的条目数量 |
| `events_created` | integer | 本批次新建的版本更新动态数量，不等于updated映射条数 |
| `invalid_package_rows` | integer | 包名不合法的映射数量；保留原始核对记录，但不据此创建目录和动态 |

### items记录字段

| 字段 | 类型 / 可空 | 含义 |
| --- | --- | --- |
| `id` | string，不可空 | 本快照内核对记录ID；同一映射跨快照可有不同ID |
| `import_id` | string，不可空 | 所属快照ID，与 `snapshot.id` 对应 |
| `listing_id` | string，可null | 对应软件目录ID，未建立目录关联时为null |
| `huajun_id` | string，不可空 | 华军软件ID；按字符串保存，避免数值转换丢失信息 |
| `huajun_name` | string，不可空 | 原表华军软件名称 |
| `package_name` | string，不可空 | 原表应用包名；结合 `package_valid` 使用 |
| `detail_url` | string，可null | 应用宝详情地址；非法包名记录为null |
| `app_name` | string，可null | 原表应用宝应用名称 |
| `version` | string，可null | 本次核对的版本原文；失败或未收录时可null，不是目录里保留的旧有效版本 |
| `baseline_version` | string，可null | 原表“昨日版本号”；不是接口推导的上一次升级版本 |
| `upstream_updated_on` | string，可null | 原表应用宝更新时间原文，不保证ISO日期格式，也不是精确发布时间 |
| `status` | string，不可空 | 机器处理用状态，见下表 |
| `status_text` | string，不可空 | 原表状态中文文本，用于展示 |
| `package_valid` | boolean，不可空 | 包名是否符合校验规则；false时不要据此拼接详情URL |

版本字段保持字符串，不能转为浮点数；版本大小不能直接按字符串字典序比较。

### 四种状态

| status | 含义 | 调用方处理 |
| --- | --- | --- |
| `updated` | 原表标记今日有更新/升级 | 可进入更新列表；可能是版本未变的上游页面更新 |
| `unchanged` | 核对完成，原表标记无更新 | 可读取有效版本，不当作今日升级 |
| `unavailable` | 未收录或已下架，二者未明确区分 | 保留核对状态，不能据此确定软件已下架 |
| `failed` | 抓取失败，待重试 | 不能当作没有更新或确定下架 |

同一包名可能映射多个华军ID，接口保留所有映射。版本动态会去重，因此 `events_created` 可能小于updated映射数。该接口是导入表快照，可能与后来自动采集更新的软件目录版本不同。

## 5. Python完整分页示例

只需Python标准库。先配置 `RADAR_API_KEY`；下面默认拉取最新表中updated记录，取全量时将 `updated_only` 改为 `false`。HTTP失败会抛出异常并中止，不把失败页当成空结果或完整成功。

```python
import json
import os
from urllib.parse import urlencode
from urllib.request import Request, urlopen

base = os.environ.get("RADAR_BASE_URL", "https://radar.ydsdoa.cn/soft").rstrip("/")
headers = {"X-API-Key": os.environ["RADAR_API_KEY"]}
params = {"updated_only": "true", "limit": 500, "offset": 0}
snapshot_id = None

while True:
    request = Request(base + "/api/v1/open/yingyongbao?" + urlencode(params),
                      headers=headers)
    with urlopen(request, timeout=30) as response:
        page = json.load(response)
    snapshot = page["snapshot"]
    if snapshot is None:
        print("尚无符合条件的导入快照")
        break
    if snapshot_id is None:
        snapshot_id = snapshot["id"]
        params["import_id"] = snapshot_id
        print("固定快照:", snapshot_id, "核对时间:", snapshot["checked_at"])
    if snapshot["id"] != snapshot_id:
        raise RuntimeError("响应快照发生变化，停止同步")

    for item in page["items"]:
        print(item["huajun_id"], item["package_name"], item["version"], item["status"])
    params["offset"] += len(page["items"])
    if params["offset"] >= page["total"]:
        break
    if not page["items"]:
        raise RuntimeError("尚未读取完整结果却返回空页，停止同步")
```

每次新同步任务的第一页不带上次保存的 `import_id`，这样才能发现新表；同一轮后续页固定快照，并保持其他筛选条件不变。成功读完后再记录“整批同步成功”；需要原子替换调用方本地数据时，先写暂存区，全部完成后再切换。

建议保存最近成功处理的 `snapshot.id`；新一轮若ID未变且处理范围相同，可结束本次同步。跨日合并映射使用 `(huajun_id, package_name)` 作为业务键；保存快照明细可使用记录 `id`。不要仅按包名去重而丢掉华军映射。

## 6. 空数据与错误响应

| 情况 | HTTP / 结果 | 处理 |
| --- | --- | --- |
| 从未导入，或指定日期无批次 | 200，`snapshot=null`、`total=0`、`items=[]` | 正常空快照，等待管理员导入 |
| 快照存在但筛选无匹配 | 200，snapshot非空、total=0、items=[] | 正常空结果，不表示整批原表为空 |
| offset超出结果范围 | 200，items=[]，total仍是筛选总数 | 结束或检查调用方偏移量 |
| 缺Key、失效/过期Key | 401 / unauthorized | 检查Key，不能通过网页Cookie补认证 |
| Key权限不足 | 403 / forbidden | 请部署者签发目录读取权限 |
| 指定import_id不存在或与日期不匹配 | 404 / not_found | 检查快照ID与日期，不重置到最新表后接着翻旧页 |
| 参数格式或范围错误 | 422 / validation_error | 修正参数，如limit>500、负offset、非法status或日期 |
| Key配额耗尽 | 429 / rate_limited | 按Retry-After等待，不立即循环重试 |
| 配额服务暂不可用 | 503 / service_unavailable | 按Retry-After等待后重试当前页，不跳过该页 |
| 服务器异常 | 500 / internal_error | 保存X-Request-ID并联系部署者，不能记为同步成功 |

接口错误结构如下（示例为不存在的快照）：

```json
{"detail":{"code":"not_found","message":"导入快照不存在"}}
```

错误的 `message` 用于展示，程序按HTTP状态和 `detail.code` 分支处理。保留响应头 `X-Request-ID` 便于排查。鉴权成功后的请求通常带 `X-RateLimit-Limit`、`X-RateLimit-Remaining`、`X-RateLimit-Reset`（UTC Unix秒）；429和部分503带 `Retry-After`（秒）。未能完成鉴权时不应假设配额头存在。

每页都消耗一次Key调用配额；需要定时同步时由部署者按实际页数和频率配置配额，不要通过无限重试绕过限制。代理返回的404/502/504等响应可能不是上述JSON格式，应先按HTTP状态处理。

## 7. 部署者转发前确认

1. 正式地址已部署新版，已成功导入实际全量表。
2. 独立提供有效Key，调用方从自己的网络能读取 `snapshot`。
3. 首次对照核对时间、筛选总数和分页完成情况；日期按北京时间理解，ISO时间按各自时区转换。

部署完成后，本文的网页下载地址为 `https://radar.ydsdoa.cn/soft/static/yingyongbao-api.md`；也可以直接发送这份Markdown文件。地址可达性需在生产部署后实测。

### 可追溯证据

每次响应都带 `evidence` 对象，指向本次核对表的**原始工作簿**（证据原文）：

```json
"evidence": {
  "type": "operator_workbook",
  "import_id": "1a5ac50b-...",
  "sha256": "e9f4b7ae...",
  "filename": "华军包名_应用宝核对结果_20261101.xlsx",
  "checked_at": "2026-11-01T00:00:00Z",
  "imported_at": "2026-11-01T23:31:10Z",
  "content_url": "/api/v1/open/yingyongbao/imports/1a5ac50b-.../content"
}
```

下载证据原文（API Key 鉴权，响应头 `X-Checksum-SHA256` 可直接校验）：

```bash
curl -s -H "X-API-Key: $KEY" -OJ \
  "$BASE/api/v1/open/yingyongbao/imports/<snapshot-id>/content"
```

追溯链：

1. **核对表行 / 事件** → `manual_import_id`（事件格式）或响应 `snapshot.id`
2. → `evidence.sha256` / `evidence.filename`（导入归档，sha256 唯一）
3. → `evidence.content_url` 下载原始 xlsx；sha256 与记录不一致时返回 409 `evidence_corrupt`
4. 行内另有 `baseline_version` / `upstream_updated_on` / `status_text` / `detail_url`，可与应用宝详情页人工复核

图标回填任务发现的版本变化事件同样保存详情页证据快照，可通过
`/open/evidence/{evidence_id}` 查看元信息与原文。


### 同一应用的多个华军映射（去重）

核对表是「华军ID × 包名」粒度：一个应用包可能映射多个华军ID
（例如 `cn.gov.tax.its` 映射 6 个、`com.deepseek.chat` 映射 19 个）。
直接按行读取会把同一次更新重复返回给下游。

- `format=events` **默认按包名合并**：一条更新=一个应用，`huajun_ids` 列出全部华军ID，
  `listing.huajun_mappings` 给出完整映射；需要逐行时传 `dedupe=none`
- 核对表格式默认逐行，需要合并时传 `dedupe=package`（每行带 `huajun_ids`）

```bash
# 自动化推荐：每个应用一条，含全部华军ID
curl -s -H "X-API-Key: $KEY" \
  "$BASE/api/v1/open/yingyongbao?updated_only=true&limit=2000&format=events"
# → total=115（同一批 183 行按包名合并后），items[].huajun_ids 为完整华军ID列表
```

分页在合并后的集合上进行：`total` 是去重后的条数，`offset/limit` 翻页不重不漏。
