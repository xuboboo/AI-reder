# 应用宝每日核对接口

新软件名单另见[应用宝手动新软件发现](YINGYONGBAO_DISCOVERIES.md)，使用独立导入及 `/api/v1/open/yingyongbao/discoveries`。本接口继续只处理每日版本核对。

维护日期：2026-11-04。接口读取管理员导入的工作簿，不即时抓取应用宝。

核对结果“新补核对(无昨日基线)”保留为 `status=baseline`，可用同名状态过滤。它必须有本轮有效版本、昨日版本必须为空；成功版本写入目录并建立后续比较基线，但本次不生成版本升级或同版本更新事件，也不出现在默认仅更新结果中。后续失败或待补查不会清空该成功基线；更高版本仍按正常人工导入或自动核验流程判断。`upstream_updated_on` 保留原表空值，不从导入时间推造上游更新时间。

完整十列表支持工作表名“完整表”“全部核对结果”“完整表(已补填)”或“全部核对”。核对结果“本轮未覆盖(限流待补)”保留为 `status=pending`，可传 `status=pending` 查询；原始 `status_text` 不变。待补查行必须没有本轮成功版本，不产生更新事件、不声明下架、不清空已有版本或成功基线。`summary.status_counts.pending` 按映射行计数；原表“本轮未覆盖”和“本轮已核对”等汇总按包名去重核验，两种数量不可混算。无需新增数据库迁移；升级服务后可直接上传原始完整表。

**华军映射订正**：以《1102华军包名信息_已核对补填.xlsx》的“完整表(已补填)”52,918行作为权威名单。导入后返回 `schema_version="3"`、`mapping_revision` 和 `mapping_reference`。原错误映射快照返回409，调用方应清除旧游标，从最新快照重新同步。复用事件保留原ID，请按事件ID更新映射，避免重复发送升级通知。

**既有接口行为**：省略 `updated_only` 默认只取更新；需要全量核对表请显式传 `updated_only=false`。事件 ID 改为真实落库事件 ID；同版本上游更新使用 `store_metadata_changed`。消费方应按新 ID 幂等写入，不再按旧核对行 ID 记账。已存的原始工作簿和核对明细不删除。

## 1. 调用并完成一轮同步

正式 Base URL：`https://radar.ydsdoa.cn/soft`。实际可用版本以部署者验证为准。签发带 `catalog:read` scope 的 API Key；使用 `X-API-Key` 或 `Authorization: Bearer`，不要写入 URL、代码或日志。

```bash
curl --fail-with-body --compressed --get 'https://radar.ydsdoa.cn/soft/api/v1/open/yingyongbao' \
  --header "X-API-Key: ${RADAR_API_KEY}" \
  --data-urlencode 'format=events' --data-urlencode 'limit=2000'
```

同一轮保持筛选条件不变，将响应 `next_cursor` 作为下一次请求的 `cursor`。每页处理成功后保存 `resume_cursor`；处理或网络失败时重试同一页，不能推进检查点。`has_more=true` 必有非空 `next_cursor`；末页 `next_cursor=null`，此时 `resume_cursor=latest_cursor`，下一轮用它检测新批次。

首次不带 cursor 选择最新快照。保存过增量检查点后，服务依快照顺序时间、入库时间和批次 ID 顺序逐个读取后续批次，不跳过中间导入；没有新批次返回空数组。重复读取用事件 ID 幂等写入。检查点按查询条件分别保存；不要跨不同筛选任务复用。

## 2. 查询参数

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `format` | checks | checks 保留原始核对行；events 读取实际落库事件。响应显式返回 format、schema_version=3（旧未订正快照为2）。events 兼容路径后缀形式，未知格式返回400 |
| `updated_only` | 未指定时只取更新 | true 只取 updated；false 读取全量。显式 status 且未传本参数时按 status 读取 |
| `huajun_id` | 无 | 精确过滤，最长100字符；作为字符串保存 |
| `package_name` | 无 | 精确过滤包名，最长300字符，不按名称猜包名 |
| `status` | 无 | updated / unchanged / unavailable / failed；events 始终仅使用 updated 核对行 |
| `event_type` | 无 | events 专用，可选 store_version_changed / store_metadata_changed |
| `check_date` | 无 | YYYY-MM-DD，北京时间核对日期；选择该日批次 |
| `import_id` | 无 | 精确固定快照；不存在或与日期不匹配返回404；不得与游标内快照冲突 |
| `limit` | 100 | 每页1–2000条；分页时可调整 |
| `offset` | 0 | 兼容旧调用，最大9223372036854775807；不能与分页游标混用 |
| `cursor` | 无 | 最长4096字符；next_cursor 翻页，末页 resume_cursor 增量。不得自行构造 |
| `dedupe` | auto | checks 默认逐行，package 合并同包映射；events 始终每个应用一次真实事件，none 不会重新展开成重复事件 |

`updated_only=true&status=unchanged` 返回空集合；显式查询失败或下架记录不代表它们会生成更新事件。invalid_cursor 返回400：包括未知但格式合法的 UUID、事件 ID 冒充批次、损坏/篡改游标、筛选改变、混用 offset 或快照冲突。验证在空数据库上同样执行，禁止静默降级为全量。

## 3. 响应与对账

| 字段 | 含义 |
| --- | --- |
| `total` / `total_estimate` | 当前快照、当前格式及筛选范围的精确总数；后者为兼容字段，并非抽样估计 |
| `items` | 本页数据；checks 是华军 ID × 包名核对行，events 是落库事件 |
| `items[].upstream_updated_on` | 表中“应用宝更新时间”，字符串或null；checks、events、按包合并及华军ID筛选均返回。保留当前快照原表值，空值不补成核对或导入时间 |
| `has_more` / `next_cursor` | 是否存在下一页及下一页游标；游标固定快照，翻页期间新导入不改变当前集合 |
| `resume_cursor` | 本页处理成功后应保存的断点；未到末页时等于 next_cursor，末页等于 latest_cursor |
| `latest_cursor` | 本响应快照的增量检查点，形如 yyb:批次ID；读完全部分页后才可提交它 |
| `snapshot` | 批次 ID、原文件 SHA256、文件名、checked_at、imported_at 和原始导入统计；未导入时为 null |
| `summary` | events 专有：events_available 与 total 对账；events_created_at_import 是历史入库数，count_basis 解释统计口径 |
| `evidence` | 原始工作簿证据；content_url 已包含实际挂载前缀，按响应 URL 下载，不再自行补 /soft |

`snapshot.summary.rows` 是核对行数，packages 是包名数，status_counts 是按行状态数，events_created 是该批真实新增动态数。`events_reused` 是同日沿用的已有事件数，不计入 `events_created`；`events_available` 对账新增及复用事实经筛选后的数量。新批次另含 version_events_created（版本升级）和 metadata_events_created（同版本上游更新），两者之和等于 events_created；旧批次可能缺少细分计数，不能把旧 events_created 全部当成版本升级。修订表、同日重复通报、无效包名、待复核映射不会凭核对行数重复生成事件。ambiguous_mapping_rows 是名称置信度不足的核对行数。历史统计不覆写；筛选、映射复核和历史重复过滤后的事件数以顶层 summary.events_available 为准，不与整批原表行数混算。

## 4. 事件、版本和华军映射

事件 id、created_at 来自 DiscoveryEvent，checked_at 保留原表核对时间，imported_at 是入库时间。原表只有日期时 checked_at 为当日零点，不伪造抓取时间。listing 的名称优先取当前目录，版本使用事件事实，不能拿当前目录版本覆盖历史事件版本。

取应用宝上游更新时间请读取 `items[].upstream_updated_on`，例如 `"2026.10.29"`。它是原表文本，不保证包含时分秒或采用ISO格式；只提供日期时不推测具体时刻。`checked_at`是人工核对时间，`imported_at`是系统入库时间，`created_at`是事件落库时间。订正版复用旧事件时，事件ID及created_at保留，upstream_updated_on取订正版核对行的值；原事件时间不会被当成应用宝更新时间。

版本比较先做 NFKC、去首尾空白和 v 前缀，再做版本等价判断。新旧版本相等不生成 store_version_changed；原表明确记录的同版本上游发布保留为 store_metadata_changed，changed_fields=[upstream_updated_on]。需要纯版本升级时传 event_type=store_version_changed。

含页面类型的十列完整表是运营者确认的ID×包名×类型，标记 matched / 1.0，不用名称差异否决已确认的别名。九列旧表在订正版基线建立后必须逐对匹配该基线并继承类型；建立基线前保留原名称相似度至少0.75规则。低于阈值或缺名称的历史关系为ambiguous，保留checks和证据供审核，不作为可信事件映射。

事件 huajun_ids 与 listing.huajun_mappings 来自同一快照、同一筛选范围的可信映射，按华军 ID 排序；一个事件包含多个华军 ID，不能拆成多个升级任务。checks 的 huajun_ids 保留原表映射，同时提供 mapping_status / mapping_score，不能把 ambiguous 当成确认关系。错配应回到来源表核查并导入修订版，不根据名称自动编造正确 ID。

### 华军 ID 对应的页面类型

`checks` 和 `events` 都返回顶层 `page_type`，对应当前项的 `huajun_id`。两种格式都提供 `huajun_mappings` 数组，每个对象包含 `huajun_id`、`huajun_name`、`page_type`。`events` 中该数组与 `listing.huajun_mappings` 一致。

同一包名可能同时对应安卓页和移动电脑版页。消费方应遍历 `huajun_mappings`，逐个读取 ID 与类型，不要把顶层单个 `page_type` 套给整个 `huajun_ids` 数组。`dedupe=package` 合并核对行时仍保留每个映射的类型；传 `huajun_id` 筛选后，数组仅包含当前筛选范围内的映射。

```json
{
  "huajun_id": "示例ID-A",
  "page_type": "Android软件",
  "huajun_ids": ["示例ID-A", "示例ID-B"],
  "huajun_mappings": [
    {"huajun_id": "示例ID-A", "huajun_name": "示例软件", "page_type": "Android软件"},
    {"huajun_id": "示例ID-B", "huajun_name": "示例软件电脑版", "page_type": "移动电脑版"}
  ]
}
```

页面类型保存在每条订正版核对行中，原值为 `Android软件` 或 `移动电脑版`；旧称 `安卓` 仍可读取，未知历史类型为 `未注明`。本次完整名单52,918个唯一ID、43,970个包名，Android软件30,116行、移动电脑版22,802行；不会把332条新增明细当成全量表。后续十列完整表可更新ID、包名和类型，无需重建镜像；原始工作簿归档并校验摘要，历史证据保留。

`mapping_revision` 标识完整 ID×包名×类型集合，与行顺序或当日版本号无关；`mapping_reference` 指向权威完整表证据。订正会替换条目映射并清理已移除包名的旧ID，不凭名单删除把应用判成商店下架。相同北京时间日期、相同包名及版本的旧事件可在新批次中复用：事件ID、时间、版本及原 `event_import_id` 保留，`manual_import_id` 和 `evidence_id` 指向当前核对批次，`mapping_correction=true` 表示沿用其他批次的事实。新建事件该标记为false。

API拒绝已被其他映射版本替代的指定批次或旧分页游标，返回409 `mapping_revision_changed`。尚未导入订正版且已有快照明确违反随镜像基线时，返回409 `mapping_correction_required`，不会继续输出已知错误ID。下载历史原始证据仍可用于追溯。

类型表缺失或损坏时，有数据的查询返回503 `page_type_registry_unavailable`，不会把整张类型表失效伪装成所有ID都未知。部署与后续更新步骤见 [页面类型发布说明](YINGYONGBAO_PAGE_TYPES_DEPLOY.md)。

事件分页以 created_at DESC、id DESC 为稳定键；核对行分页使用华军 ID、包名、行 ID 升序，按包合并时使用包名升序。游标绑定快照及查询条件并签名；保存完整字符串。

## 5. 下载证据

事件 evidence_id 为工作簿批次 ID，evidence_type=operator_workbook，使用嵌套 evidence.content_url 下载；它不是 HTML 详情页快照 ID，不要把它传到 /open/evidence/{id}。自动详情页回填产生的证据仍使用原有详情页证据接口。

下载请求需同一读取权限，响应 X-Checksum-SHA256 应等于 evidence.sha256。原始文件缺失返回404 evidence_missing，内容摘要异常返回409 evidence_corrupt。响应不暴露服务器磁盘路径。

## 6. 错误、文档及部署核对

| 情况 | 结果 |
| --- | --- |
| 未导入或指定日期无批次 | 200，snapshot=null、items=[] |
| 筛选无匹配、已追平、offset 超界 | 200，空数组；保留对应快照和统计口径 |
| 缺失/无效/过期 Key | 401 unauthorized |
| 权限不足 | 403 forbidden |
| 映射订正后使用旧批次/旧分页游标 | 409 mapping_revision_changed，清除游标重新读取最新快照 |
| 尚未导入完整订正版且旧表包含已知错配 | 409 mapping_correction_required，管理员先导入订正版 |
| 不存在的 import_id | 404 not_found |
| 无效游标/游标条件冲突 | 400 invalid_cursor |
| limit 超过2000、负 offset、非法枚举 | 422 validation_error |
| 配额耗尽/配额服务不可用 | 429 / 503；按 Retry-After 重试当前页 |

错误结构为 detail.code 和 detail.message；保存 X-Request-ID，不能把失败页记为成功。应用宝不在三个 PC 商店的 /open/events 流中，必须使用本独立接口。

本地在线文档为 /soft/docs，标准 schema 为 /soft/openapi.json，另兼容 /soft/api/openapi.json；受 API_DOCS_ENABLED 控制。应用已启用 GZipMiddleware，客户端需发送 Accept-Encoding: gzip。Nginx 模板启用 JSON 压缩，并在 /soft/ location 接管一次 CSP，保留上游证据 sandbox 和 HTTPS HSTS；合并服务器实际配置后须 nginx -t、reload 并检查最终响应。应用隔离测试通过不等于公网代理已经修复或代码已经部署。
