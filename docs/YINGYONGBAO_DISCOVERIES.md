# 应用宝手动新软件名单

2026-11-04。每日版本核对继续使用原入口。本功能接受运营者明确确认的新软件名单，生成 `store_first_seen`，独立导入、查询和保存消费断点。

## 操作

部署工作区所有者登录“软件动态”，点击“下载新软件名单模板”，填写后点击“导入应用宝新软件名单”。成功后列表切换到应用宝的新软件发现。普通成员、其他工作区所有者和 `catalog:read` Key 不能导入；读取接口复用 `catalog:read` Key。

发现状态卡显示“手动导入”、最近名单入库时间及真实新发现数量，不把手动导入当作自动全站巡检成功。重复原件的提示按本次零新增、全部包名已发布显示。

模板下载：`GET /api/v1/yingyongbao/discoveries/template`（登录）。
导入：`POST /api/v1/yingyongbao/discoveries/imports`（文件字段 `file`；网页登录须带 CSRF）。

兼容的手填八列表须有“核对汇总”中的“核对基准日期”（YYYY.MM.DD），以及“新软件名单”（兼容“新软件”“发现新软件”）工作表。不能把版本核对全表当作新软件名单。最多20MB、100000行，整批验证并提交，失败或取消不会留下部分目录及事件。原始文件按SHA-256归档；同一原件改名重复上传仍返回 `duplicate=true`。

| 列 | 规则 |
| --- | --- |
| 应用标识(package) | 必填，合法包名，大小写敏感 |
| 应用宝名称 | 必填 |
| 应用宝最新版本号 | 文本；未知留空，不填写数字单元格或猜测版本 |
| 应用宝URL | 可空；填写时须与包名对应，留空按固定应用宝详情地址生成 |
| 应用宝更新时间 | 可空，按原表保留，不能从导入时间推造 |
| 华军id / 华军软件名称 / 页面类型 | 三项一起填写，或全部留空；未建档不生成假ID。类型支持Android软件、移动电脑版及旧称安卓 |

手填八列表可省略可选列、调整列顺序，但列名必须匹配模板。相同包名的别名映射可多行填写，名称/版本/更新时间必须一致；相同华军ID不能指向两个包名。华军ID的前导零按同一数字ID处理。已核验的华军ID及页面类型不能被后续新名单重新分配；如需纠正已有映射，先导入经确认的完整版本核对表。旧名单原件和历史返回中的原始映射保留。

## 新发现的判定

“新软件发现”指首次由新软件名单确认并发布的应用宝包名，不声称软件全球首发。目录可能已由早期版本核对建立基线；只要没有过该包名的 `store_first_seen` 事实，运营者仍可在新名单中首次公告。已有新发现事实的包名，即使换文件名、改软件名、换批次、补映射或改版本，也不会再次公告。

一个包名生成一条新发现，多华军ID保留在 `huajun_mappings`。首次发现事件及文件中的名称、版本、映射被冻结；未来目录更新不会改写历史返回。重复名单中的已有公告项保留在 `format=checks`，状态为 `already_announced`，默认事件流不重复吐出它们。

新名单为新目录写入已知版本基线；已有目录的有效版本不会被新名单覆盖，升级仍由原版本流程处理。未知版本保持null。手动来源标记、首次公告标记和版本基线在后续自动采集中受到保护。

名单不会替换每日版本快照、重置版本游标或重写完整华军映射基线。已有目录的权威映射仍由完整版本核对表维护；新发现接口返回该名单原件中的映射，便于按证据追溯。

## 独立接口

`GET https://radar.ydsdoa.cn/soft/api/v1/open/yingyongbao/discoveries`

请求头 `X-API-Key`，不要把Key放入URL。支持 `format=events`（默认）或 `checks`、`package_name`、`huajun_id`、`check_date`（北京时间确认日期）、`import_id`、`limit`（1—2000）、`offset`、`cursor`。

不传游标时读取最新新软件名单；首次全历史同步用 `cursor=start`。分页保留相同筛选条件，处理成功后保存 `resume_cursor`。`has_more=true` 时立即使用 `next_cursor` 继续，**即使当前页items为空**：下一批可能含新软件。分页游标固定快照；末页断点按导入顺序推进，因此补交较早日期的名单也不会漏掉。所有批次追平后items为空、has_more=false，断点保持稳定，下次继续用同一断点。

分页及批次断点均签名并绑定筛选条件；变更筛选应重新开始，不与版本接口或其他来源共享断点。`offset`不能和游标混用。固定 `import_id` 用于复核某一原件，分页期间须一直携带该值；末页 `resume_cursor` 再次请求返回空结果并保持断点，不进入其他批次。固定批次和全历史流的游标不能互换。旧版未绑定固定批次的游标会明确返回400，应保留 `import_id` 重新开始读取；未固定批次的原有游标继续可用。

响应包含 `import_kind=discoveries`、`schema_version=1`、`snapshot`、`evidence`、`summary`、`items` 和分页字段。默认每个item是真实新发现事件ID，`event_type=store_first_seen`、`old_version=null`、`new_version`为原件版本或null。`manual_import_id`及`evidence_id`指向新名单原件；`evidence.content_url`下载原始xlsx，并校验 `X-Checksum-SHA256`。`checked_at`是原件确认日期，`created_at`是实际公告入库时间，两者不能混用。

`summary` 是原始导入批次的统计，重复上传或空断点响应也会保留原统计；重复上传须结合 `duplicate=true` 判断本次零新增，接口消费须按 `items` 和 `has_more` 处理。`summary.events_created`和`new_software_events_created`是该批次首次导入时的新增公告数；`already_announced`是跳过的已公告包名数；`new_listings`是新建目录数，两者口径不同。客户端按事件ID幂等写入。

```python
import os
import requests

url = "https://radar.ydsdoa.cn/soft/api/v1/open/yingyongbao/discoveries"
cursor = "start"  # 再次同步时替换为已成功消费的resume_cursor
while True:
    response = requests.get(url, params={"cursor": cursor, "limit": 500},
                            headers={"X-API-Key": os.environ["RADAR_API_KEY"]}, timeout=60)
    response.raise_for_status()
    page = response.json()
    # 先按item.id幂等持久化page['items']，成功后再持久化resume_cursor。
    cursor = page["resume_cursor"]
    if not page["has_more"]:
        break
```

应用宝新发现不混入三个PC来源的 `/api/v1/open/events`。现有 `/api/v1/open/yingyongbao` 继续提供每日版本核对。

## 部署

本功能需要迁移至 `20261104_0028`：包含0027的独立发现表，并增加source_metadata保存原表分类、页面类型和基线信息；旧记录默认空元数据，旧事件和原始文件保留。按现有停机迁移流程备份数据库，构建 `api migrate collector-scheduler`，停止旧API和采集调度，执行 `docker compose run --rm --no-deps migrate`，再启动更新后的API和调度。不要在新代码已连接的数据库上回退旧版本。完整验收入口仍为 `scripts/check_acceptance.py`。


## 十列安卓发现报告（以运营原件为准）

支持原件的三个工作表：核对汇总、今日新软件、全部核对结果。十列为华军id、华军软件名称、应用标识(package)、页面类型、应用宝URL、应用宝名称、应用宝最新版本号、昨日版本号、应用宝更新时间、核对结果；列名匹配即可调整顺序。可直接上传原表，无须转换成手填八列表。

`今日新软件`必须与`全部核对结果`中四类今日候选的内容完全一致，不能缺行、改值或夹入存量。候选分类为今日新上架（高置信）、今日新上架（待确认）、今日首次发现（库外·今日更新）、清单内今日新出现；“应用宝有·华军库无（存量）”只建立目录基线和核对记录，不发布新软件或版本更新事件。汇总中的分类计数如填写，必须按去重应用数与全表一致。有效的纯存量报告可以零公告，全部核对结果为空的空白模板不能导入。

本次2026年11月4日原件包含389条记录：5条今日候选、384条存量。发现池1292、安卓910和今日版本动作43是原表的范围统计，不是本次发布数量。上架高置信、待确认和首次发现均为原表的判断口径，不等同于已证明全球首发。API保留原始分类，不把所有候选改称“今日新上架”。

页面类型与华军ID是否存在分开处理。无ID及华军名称时，两项可同时留空，仍保留原表页面类型；不补造华军ID。十列报告的页面类型以本次原件为准，允许同一正确ID/包名的类型与旧版本参考不同，记录mapping_type_overrides供核对；不会重写旧版本快照或全局历史映射，也不会把本报告的页面类型差异提升成其他格式的全局约束。ID换绑其他包名仍会拒绝。手填八列表继续采用原有严格映射校验。

原表还含应用宝展示标识及wx标识。安全的非标准包名按原文保存，source_metadata.identifier_kind=store_identifier，不改写为Android包名；标准包名标为android_package。原始URL必须精确对应固定应用宝详情地址。已知版本保留原件的v/V前缀及大小写，目录比较另行规范化；最新与昨日版本有值时均须为含数字的文本；所有非空更新时间须为有效日期且不能晚于核对日期。未知版本和更新时间保持null，不从入库时间推造。

接口新增source_status、baseline_version、announcement_eligible、source_metadata；顶层page_type保留原表页面类型，包括无华军ID的记录。`format=events`只返回本次新增公告；`format=checks`返回全表，存量status=baseline，已公告候选status=already_announced。source_status查询参数按原表分类筛选，游标绑定该参数。原始名称、版本、分类、页面类型、更新时间及映射冻结，不被后续目录更新改写。

summary.announcement_packages表示今日候选包名数，baseline_packages表示存量包名数，already_announced只统计候选，不把存量算作已发布。重复原件仍为duplicate=true，本次零新增，原始批次summary不改写。软件动态保留source_status/source_page_type，界面显示原表分类和页面类型，并单独提示存量数。

报告模板使用`GET /api/v1/yingyongbao/discoveries/template?format=report`；不传format仍下载兼容的手填八列模板。报告模板的汇总分类计数可留空；如填写必须与记录一致。迁移0028须先于新版API及采集进程启动，已导入新报告后不要回退到不认识新元数据的旧代码。
