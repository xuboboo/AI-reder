# 应用宝每日导入与独立接口：五轮本地审计

2026-10-30，北京时间。结论：本次功能在本机测试环境完成，五轮审计发现的问题已修复，最终73项回归无失败、无跳过；Bandit、Ruff和依赖一致性检查通过。实际HTTP导入成功，独立接口完整返回52,833条记录。公网同步由用户执行，本报告不宣称生产服务器已更新。

## 授权与范围

用户要求：“你帮我在本地测试环境搞定就行，然后呀审计五次”。检查范围是本次应用宝每日导入、软件目录同步、更新动态、独立查询接口及相关迁移、页面和依赖。没有进行公网渗透、外部消息发送、服务器部署、提交或推送。

主要源文件：`app/services/yingyongbao_daily.py`、`app/yingyongbao_api.py`、`app/models.py`、`app/schemas.py`、`app/api.py`、`app/open_api.py`、`app/external_api.py`、`app/main.py`、`app/services/collector_runner.py`、`app/templates/index.html`、`app/static/app.js`、新增0025迁移和命令行脚本。保留工作区其他既有未提交改动。

信任边界：用户上传xlsx → 有限且安全的解析 → 原表归档 → 单事务快照／目录／动态 → 持API Key的只读查询；浏览器上传还需要CSRF及部署工作区所有者权限。接口数据是共享软件目录，不是租户私有监控库。

## 五轮检查结果

| 轮次 | 检查重点与实际执行 | 结果与证据 |
| --- | --- | --- |
| 第一轮：输入与解析 | 人工审查ZIP、XML、列名、包名URL、版本、汇总行数；注入超大行列范围、未知状态、空版本、无限数、公式、冲突、损坏XML和小型实体声明 | 已限制20MB输入、250MB解压总量、10万数据行、九列及汇总读取范围；安全解析缺失则拒绝。异常输入均被拒绝，未进入入库路径。`tests/test_yingyongbao_daily_audit.py`、最终回归XML |
| 第二轮：归档、事务与并发 | 原表摘要校验、归档中断恢复；在独立PostgreSQL schema中发起3个相同并发导入，提交前注入异常，并与持行锁的采集写入竞速 | 并发仅1批提交、2次判重；异常后目录、快照和事件均未残留；较新的采集版本9.0保留；隔离schema已清理。`audit-round2-pg.json`及归档恢复测试 |
| 第三轮：目录与动态语义 | 读写路径追踪；二次确认、首次详情采样、元数据保留、同日修订、跨日相同版本上游更新、非法包名、失败结果及事件去重 | 人工动态按核对日期判重，后续自动采集不会删除人工历史；同版本上游更新明确标注；失败不清空有效版本，非法包名不创建目录；新手工应用不扩大固定名单轮转。相关daily、baseline、ingestion、version及FIFO回归通过 |
| 第四轮：接口和权限 | 真实路由及API Key鉴权链；无Key、目录只读Key写入、错误CSRF、不同部署工作区、管理员写入、SQL特殊字符串查询；分页和固定快照 | 未授权和越权请求被拒绝；查询保持参数绑定；只读接口按Key复用现有限流；分页和历史快照稳定。`test_yingyongbao_daily_upload.py`、`test_yingyongbao_daily_audit.py`及真实HTTP记录 |
| 第五轮：运行服务及完整性 | 重载最终API；实际登录上传、坏表上传、重复上传、页面与静态资源、真实只读Key完整分页、数据库逐条比对；静态扫描及依赖检查 | 106页／52,833条，无重复或遗漏，ID集合与数据库完全相等；坏表及实体XML为400，无Key为401，健康为200，重复导入不写新数据。73项回归通过；Bandit零结果，Ruff通过，pip check通过。`audit-round5-live.json`、`audit-round5-xml-runtime.json`、`audit-final-regression.xml`、`audit-sast.json` |

每轮都包含人工验证；扫描器输出只是证据之一。修复后重新执行相关检查，最后以同一最终实现运行回归和实际服务复验。

## 发现、修复与验证路径

| 编号 | 证据 → 问题 → 处理路径 | 最终状态 |
| --- | --- | --- |
| F1，中 | 构造声明XFD列、1048576行的工作表 → 解析可能被超大空区域拖慢 → 限制声明范围和实际迭代列数，汇总最多读取100行2列 | 回归拒绝异常范围 |
| F2，中 | 检查先写归档再入库的中断路径 → 非原子写入可能留下同名残缺证据 → 临时文件写入、flush/fsync后原子替换，已存在文件也校验摘要，损坏时修复 | 原表中断恢复测试通过；真实归档SHA-256匹配 |
| F3，中 | 同一核对时间修订表回归 → 用事件入库日去判历史核对日，会重复生成动态 → 人工事件使用其导入批次的核对日，自动事件使用创建日 | 同时刻修订不重复；下一核对日允许真实上游更新 |
| F4，中 | 两次真实采样接在人工导入之后 → 原自动版本链合并可能删除人工历史 → 版本链合并排除带`manual_import_id`的不可变快照事件 | 原人工事件与后续自动升级同时保留 |
| F5，中 | 本机`openpyxl.xml.DEFUSEDXML=False`，安全XML依赖缺失；静态XML告警复核 → 原解析环境未启用相应加固 → 增加并锁定`defusedxml==0.7.1`，明确检查启用状态，关闭外部链接保留，归一化拒绝异常XML | 小型实体声明在隔离测试和真实运行API均返回400，原数据不变 |
| F6，低 | 无限数字和损坏XML输入 → 第三方异常或数值转换可能形成500 → 有限数检查、读取及迭代异常归一化为工作簿校验失败 | 回归与实际错误响应通过 |

F5参考：[openpyxl官方安全说明](https://openpyxl.readthedocs.io/en/stable/)、[defusedxml官方说明](https://github.com/tiran/defusedxml/blob/main/README.md)。没有通过运行大型资源消耗攻击来推断漏洞影响。

补充修复F7：最终逐条版本分类发现，通用版本比较器无法排序部分字母后缀；导入不能将“不可比较”误当作“旧版本”。现在仅在目录版本可明确判定更高时阻止覆盖，较新的人工快照可写入自定义后缀版本；既有更晚采集保护仍生效，新增回归通过。实库确认两条记录没有更晚详情核验后，已定向补正目录旧值；逐条核对所有有效快照与目录后，未发现无法由版本等价、更高版本或更晚核验解释的差异。

## 实际数据核验

源表：下载目录中的`华军包名_应用宝核对结果_20261030_全量.xlsx`；SHA-256为`2db7288ccd3fab9faa68c95946d2f25b96cc8f974dc3d1d9259dc7ef46b5b893`；核对时间为北京时间2026-10-30 16:30。入库批次`50573227-519e-447f-9fe2-c65533fd1e79`。

- 52,833条华军ID／包名记录、43,859个包名；状态分别为更新517条、无更新23,595条、未收录或已下架28,546条、失败175条。
- 更新517条映射对应281个应用；新增279条人工动态，另外2个应用已有当天同版本事件，281个均有覆盖。
- 初次导入新增3,225条软件目录、写入3,724个版本；随后补正2个字母后缀版本，修复前备份、数据库审计及结果保存在`custom-suffix-repair-before.json`和`custom-suffix-repair.json`，没有新增重复动态。32条非法包名保留为原始核对记录，不据此创建目录或发更新事件。
- 39个“今日有更新”的应用前后版本相同，按上游同版本更新保留；另外2个应用使用字母后缀版本（3.6pe→3.6pf、4.2qs→4.2qt），不将这些误算为版本未变。
- 最终数据库仍为52,833条本批快照记录、279条人工动态；没有为人工动态创建外发通知Outbox。
- 实际PostgreSQL迁移为`20261030_0025`；写入前已备份受影响原表至`data/backups/yingyongbao-daily-20261030-182443.dump`。

## 复现与交付

本机地址：`http://127.0.0.1:8000/soft`。所有者登录后，在“软件动态”点击“导入应用宝核对表”。独立接口：

```http
GET /soft/api/v1/open/yingyongbao?updated_only=true&limit=500
X-API-Key: 由开放API管控签发的Key
```

完整参数、查询示例和每日工作流见[接口说明](YINGYONGBAO_DAILY_API.md)。同步服务器时应先安装锁定依赖，再迁移数据库并更新API及采集调度服务；应在目标环境重新验收，不把本地通过当作生产发布结果。

最终回归命令：

```powershell
.venv\Scripts\python.exe -m pytest tests/test_yingyongbao_daily.py tests/test_yingyongbao_daily_upload.py tests/test_yingyongbao_daily_audit.py tests/test_yingyongbao_baseline.py tests/test_yingyongbao_ingestion.py tests/test_yingyongbao_manifest.py tests/test_yingyongbao_parser.py tests/test_open_api_v1.py tests/test_schema_parity_v11.py tests/test_tencent_fifo_rotation.py tests/test_version_bump_window.py tests/test_version_precision_v7.py --tb=short --junitxml=outputs/yingyongbao-daily-20261030/audit-final-regression.xml -q
```

其他可复现证据均位于`outputs/yingyongbao-daily-20261030/`。隔离并发与回滚脚本为`audit_pg_isolation.py`，只在随机命名schema中执行并清理，不在业务表上注入失败。

## 适用边界

本报告不等于对整个仓库或所有部署方式的安全担保。实际浏览器视觉／点击回放未执行：Tabbit CLI诊断返回69，路由不可用；没有为此修改浏览器配置。页面入口、权限标记、JS语法和上传调用链已人工核对，真实HTTP覆盖了上传、查询、动态数据和页面资源。

本轮不重新抓应用宝上游，也不判定每条人工核对结果是否代表真实下架。核对表的`unavailable`保留“未收录／已下架”的原始歧义，失败不等同于无更新。原表快照与更晚的采集版本允许不同，调用方可据核对时间区分。

审计工具脚本曾在关闭数据库连接时跨用了两个asyncio事件循环，产生连接清理日志；该问题只出现在临时检查脚本，完整分页与逐条比对已经成功。后续最终数据库核验改为在同一事件循环内关闭连接，完成且无此错误。
