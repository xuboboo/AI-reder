# 每日应用宝核对表与独立查询接口

2026-11-02：本次包含华军ID和页面类型订正，除迁移外还须导入已核验的十列完整表。具体顺序以 [本次发布说明](YINGYONGBAO_PAGE_TYPES_DEPLOY.md) 为准。


**发给同事请使用 [应用宝接口接入说明](YINGYONGBAO_API_CLIENT.md)**：包含调用示例、完整JSON与返回字段、固定快照分页、空结果和错误处理；无需发送本文中的导入和运维部分。

**部署者先看 [应用宝部署与使用](YINGYONGBAO_DEPLOYMENT.md)**：包含Docker/Windows升级命令、首次上线验收和常见故障。部署完成后按本文日常导入即可。

2026-10-30补充复审：[不依赖旧报告的五轮审计](2026-10-30_yingyongbao-fresh-audit-report.md)。已加强真实行范围、基线一致性、文本版本、上传传输限额和迁移回滚检查。

每日上传核对表后，软件目录和“软件动态 → 版本更新”立即读取入库结果，同事通过独立接口获取人工核对的数据，无需等待应用宝巡检。

## 每天导入

使用部署工作区所有者账号登录，打开“软件动态”，点击“导入应用宝核对表”，选择当日 `.xlsx`。导入成功后页面自动切换到应用宝的版本更新。表格整批校验、整批提交；失败不会出现部分入库。相同文件按 SHA-256 去重，改文件名也不会重复生成动态。

输入使用现有全量表格式：`核对汇总` 中保留 `核对基准日期`，完整数据使用 `全部核对结果` 工作表，其九列按顺序为：

```text
华军id | 华军软件名称 | 应用标识(package) | 应用宝URL | 应用宝名称 | 应用宝最新版本号 | 昨日版本号 | 应用宝更新时间 | 核对结果
```

新版本号和昨日版本号都必须使用文本；数字型单元格会被拒绝，避免把2.0误变成2。核对日期采用北京时间；汇总标题有抓取起止时间时，以结束时间作为 `checked_at`，否则采用基准日期零点。`imported_at` 为实际入库时间，响应时间均带时区。同一核对时间允许上传修订表，最新提交成为默认快照；比已有快照更早的表会被拒绝。原表按摘要归档在配置的 `import_dir/yingyongbao/`。

汇总中提供的原表行数、去重后应用数及四种核对状态数量必须与明细一致；后五项按包名去重计数。同一应用对应多个华军ID时，记录数可以大于应用数。汇总与明细矛盾会整批拒绝，请重新导出完整表，无需改动原表模板。

十列完整表（含“页面类型”）也支持2026年11月5日的汇总布局：行数可标为“原表总行数”“原表行数”“原表行数（明细保留全部行）”或“全部核对结果 明细行数”，至少提供一种，出现多种时须全部一致。“去重后应用数 / 本轮核对范围”、状态名后带“（唯一包名）”的指标，以及“成功抓取 / 在架（唯一包名）”“在架(有版本号)”均按唯一包名核验；在架数为有更新、无更新和新补核对之和。旧九列表、订正版和新增子集表继续使用原有校验；无需修改原件或换导入按钮。

双日或多日对比区按“核对基准日期”选择对应的日期列，列顺序不限；日期表头支持YYYY.M.D、YYYY-MM-DD及Excel日期单元格。不把历史日期或差值列当成本轮计数。带日期的对比区必须存在唯一的本轮日期列；日期无效、缺失或重复，以及受核验的本轮计数值为空、含公式或与明细不符，均拒绝导入。没有日期表头的旧式对比区仍按第二列读取。对比区后的说明标题、空行或新的“指标/数值”表头结束当前对比区，后续普通汇总继续读取第二列。

同名计数指标重复出现时，本轮值必须一致；相同值可重复，冲突值会整批拒绝，不能由后一行覆盖前一行。普通说明文字不参与计数验证。

命令行使用同一导入逻辑，工作簿路径作为参数：

```powershell
.venv\Scripts\python.exe scripts/import-yingyongbao-daily.py "C:\Users\YDSD\Downloads\华军包名_应用宝核对结果_20261030_全量.xlsx" --dry-run
.venv\Scripts\python.exe scripts/import-yingyongbao-daily.py "C:\Users\YDSD\Downloads\华军包名_应用宝核对结果_20261030_全量.xlsx"
```

## 同事调用独立接口

本机 Base URL：`http://127.0.0.1:8000/soft`。在“开放 API 管控”创建 `catalog:read` Key，或复用现有具备目录读取权限的 Key。请求使用 `X-API-Key`，也支持 `Authorization: Bearer`。同事在其他机器上调用时，应将 Base URL 换成已经验证可达的部署地址。

```http
GET /soft/api/v1/open/yingyongbao?updated_only=true&limit=500
X-API-Key: 由开放API管控签发的Key
```

查询方式可组合：

| 参数 | 含义 | 示例 |
| --- | --- | --- |
| `updated_only` | 仅返回原表标记有更新的记录 | `true` |
| `huajun_id` | 精确查询华军软件ID | `49946` |
| `package_name` | 精确查询包名 | `com.tencent.mobileqq` |
| `status` | 核对状态 | `updated`、`unchanged`、`unavailable`、`failed` |
| `check_date` | 按北京时间日期取该日最新快照 | `2026-10-30` |
| `import_id` | 固定指定快照，翻页时应传入 | 首次响应的 `snapshot.id` |
| `limit` | 每页1–500条，默认100 | `500` |
| `offset` | 偏移量，默认0 | `500` |

默认返回最近一次完整导入快照。每条 `items` 是“华军ID＋包名”组合，同一个应用可以对应多个华军页面；`total` 是映射记录数，`snapshot.summary.packages` 是去重包名数。

`snapshot` 含批次ID、文件摘要、文件名、核对时间、入库时间及统计；`items` 含 `huajun_id`、`huajun_name`、`package_name`、`app_name`、`version`、`baseline_version`、`upstream_updated_on`、`status`、`status_text`、`listing_id` 和 `package_valid`。

以下示例只从环境变量读取 Key，遍历更新数据时固定第一次返回的快照：

```python
import os
import requests

base = os.environ.get("RADAR_BASE_URL", "http://127.0.0.1:8000/soft")
headers = {"X-API-Key": os.environ["RADAR_API_KEY"]}
params = {"updated_only": "true", "limit": 500, "offset": 0}
while True:
    response = requests.get(base + "/api/v1/open/yingyongbao", params=params,
                            headers=headers, timeout=30)
    response.raise_for_status()
    page = response.json()
    if page["snapshot"] is None:
        break
    params["import_id"] = page["snapshot"]["id"]
    for item in page["items"]:
        print(item["huajun_id"], item["package_name"], item["version"], item["status"])
    params["offset"] += len(page["items"])
    if params["offset"] >= page["total"] or not page["items"]:
        break
```

## 状态和动态的含义

| 状态 | 原表含义 | 软件目录与动态 |
| --- | --- | --- |
| `updated` | 今日有更新/升级 | 记录更新动态；同包名多华军ID只产生一条，保留全部映射 |
| `unchanged` | 无更新（记录版本号） | 刷新已知版本，不把历史补录伪造为今日更新 |
| `unavailable` | 应用宝未收录/已下架 | 保留核对结果，不据此自动下架、清空旧版本 |
| `failed` | 抓取失败（待重跑） | 保留待重试状态，不覆盖目录已有有效版本 |

“今日有更新”也可能是版本号未变的上游页面更新；此时动态保留相同的前后版本，页面明确标注“版本未变，上游当日更新”。不能将其全部当作版本升级。

有效版本写入共享软件目录；不覆盖核对时间之后采集的结果或数值更新的目录版本。独立接口始终返回所选原表快照，因此可能与更晚的自动核验结果不同。人工导入不伪造详情页核验时间，不触发外部通知发送。新加入的手工应用不自动扩大原固定名单的采集流量。

事件中的 `manual_import_id` 可用于查询对应的原始核对快照。分页固定 `import_id` 可以避免同事拉取过程中每日新表切换造成漏行。

## 错误与运维

- 查询无有效 Key 返回401，权限不足403，非法参数422；受现有按Key配额约束，超限返回429。
- 不存在的 `import_id` 返回404；没有符合日期的快照返回空列表与 `snapshot: null`。
- 文件要求 `.xlsx` 且不超过20MiB；multipart请求总量上限为20MiB加256KiB，超限在正文读取前或流式累计时返回413。列名错误、成功行缺版本、数字型版本、包名与URL不符、公式、同包名新旧版本冲突、汇总行数不符或倒序快照均拒绝整批导入。
- 表里的非法包名保留为 `package_valid: false`，不由它创建软件目录或更新动态。
- 同步服务器时先安装 `requirements.lock.txt`（包含新增 `defusedxml==0.7.1`），再执行 `alembic upgrade head` 至 `20261104_0028`，然后更新API及采集调度服务。安全XML解析未启用时，导入会拒绝处理。

## 2026-10-30 本机验收

实际上传HTTP200，52,833条映射／43,859个包名完整入库。517条更新映射对应281个应用，新增279条动态，另外2个已有当天同版本动态；281个均有覆盖。新增3,225条软件目录，初次写入3,724个版本，审计另补正2个字母后缀版本。查询全部、更新、华军ID、包名、状态、日期及固定快照分页均HTTP200；无Key为401；重复上传HTTP200且 `duplicate: true`，没有重复写入。

证据：`outputs/yingyongbao-daily-20261030/import-result.json` 和 `live-api-verification.json`。原表摘要为 `2db7288ccd3fab9faa68c95946d2f25b96cc8f974dc3d1d9259dc7ef46b5b893`，核对时间为北京时间2026-10-30 16:30。公网访问另行验证，不能由本机通过推定公网可用。

五轮本地审计及修复后的73项回归通过，详见 [审计报告](2026-10-30_code-audit-yingyongbao-report.md)。实际接口固定快照连续遍历106页，52,833个记录ID与数据库完全一致。公网同步由部署者执行，本轮没有修改公网服务器。


## 第二次五轮审计补充

成功写入的人工版本基线会独立保留，后续每日表里的失败或未收录状态不会抹掉基线；之后自动发现的新版本仍可产生版本更新动态。没有成功人工版本的核对不会凭空创建基线。版本补零可视为同版，不同自定义字母后缀保持区分。

工作簿只接受未加密、采用标准存储或deflate压缩的XLSX；不支持的压缩、损坏压缩流和损坏包元数据XML返回400并拒绝整批导入。日期查询对最小和最大可表示日期进行了边界处理。

本轮故障复现、修复、五轮验证和最终封版记录见[第二次五轮审计报告](2026-10-30_yingyongbao-deep-audit-report.md)。此前报告中的历史通过数字仅代表其当时覆盖范围。
