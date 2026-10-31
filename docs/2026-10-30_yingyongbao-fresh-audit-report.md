# 应用宝模块五轮复审：仅使用本轮直接证据

审计日期：2026-10-30，北京时间。本轮从当前工作树重新检查，未读取Codex记忆、历史会话摘要或上一份审计报告，没有沿用旧的测试结果。旧报告的“通过”不作为本报告依据。

结果：发现并修复8处问题；最终84项Python回归全部通过，2个前端逻辑场景通过，Bandit无告警、Ruff及依赖检查通过。独立PostgreSQL schema验证和本机真实HTTP验证通过。此结论限于本次应用宝功能，不代表全仓库或公网环境的全面安全保证。

## 授权、范围和取证方式

用户要求“审计五次不依赖记忆”。沿用用户此前限定的本机测试范围，公网由用户同步，本轮没有连接或部署公网服务器。

检查对象包括：每日Excel解析及归档、软件目录写入、版本动态、独立应用宝接口、权限及请求限额、0025迁移和上传页面逻辑。依据来自实际读取的当前源码、新构造的复现输入、隔离数据库、本轮测试输出和当前运行服务。

已有测试夹具仅作为当前仓库代码生成输入，所有结果重新运行取得。原始Excel和当前数据库作为业务数据来源，不作为历史审计结论。没有读取或改写记忆文件。

本轮证据目录：`outputs/yingyongbao-fresh-audit-20261030/`。保留了修复前的失败XML、修复后结果、PostgreSQL与HTTP探针及源文件摘要。

## 五轮执行记录

| 轮次 | 审计内容 | 新取得的证据及结论 |
| --- | --- | --- |
| 第一轮：输入完整性 | 手工追踪ZIP/XML、工作表范围、版本字段和同包名的一致性；新构造少报范围、隐藏额外列、基线冲突及数字版本单元格 | 复现范围截行、基线冲突和版本精度问题；修复后覆盖真实行、拒绝额外列及冲突、拒绝数字版本。原始全量表重新校验为52,833条／43,859个包名，完整通过 |
| 第二轮：事务与并发 | 新建随机PostgreSQL schema；并发相同导入；读会话预加载目录后由另一会话提交较新版本；提交前注入异常 | 3个并发请求只提交1批、另外2个判重；缓存刷新后保留另一会话写入的9.0；失败事务无部分快照、事件或目录变更。schema已清理。证据`postgres-current.json` |
| 第三轮：迁移与兼容 | 实际执行SQLite全链新建→回滚0025→再次升级；PostgreSQL新建schema上执行降级、升级和元数据比较；版本事件、轮转和旧接口回归 | 新安装库的外键命名差异导致回滚失败，已修复。SQLite及PostgreSQL往返通过，PG迁移与模型无差异；版本及目录相关回归通过 |
| 第四轮：鉴权与传输 | 当前权限函数逐项审查；重跑目录只读Key、错误CSRF、不同部署工作区、管理员写入、参数绑定测试；新增超大请求头、无长度和虚假长度的流式请求测试 | 原限制在multipart解析后才生效，已加路由级前置与流式限额。超限返回413，未发送正文的真实请求也立即拒绝；已打开的spool文件会关闭，权限拒绝及安全查询测试通过 |
| 第五轮：页面与运行环境 | 执行实际上传函数的Node VM场景；重载最终API，真实Key查询、固定快照完整翻页、数据库ID集合比对、重复上传；扫描和依赖检查 | 修复刷新失败误报导入失败，以及重复导入显示旧新增数。106页返回52,833个唯一记录，ID集合与数据库完全一致；281个更新包名有事件覆盖，重复上传判重成功；健康200，无Key401。证据`live-current.json` |

各轮发现的问题均修复后重新验证，最终回归并非复用旧XML。前端测试执行当前`app.js`内真实的上传函数，模拟API已提交而动态刷新失败的情形；没有把它描述成真实浏览器视觉测试。

## 发现与修复：Evidence → Finding → Path

| 编号及级别 | 复现证据 | 影响与修复位置 | 修复验证 |
| --- | --- | --- | --- |
| F1，中 | 声明范围`A1:I2`但XML内含第3行；解析结果只有1条 | 可能悄悄截掉真实数据。`app/services/yingyongbao_daily.py`现在重置声明范围，按实际XML遍历，并单独限制实际行列 | 少报范围读出2条；隐藏第10列被拒绝，原始全量表通过 |
| F2，中 | 同包名、同新版本、相同状态，但两个华军ID的昨日版本分别为1.0和3.0；原代码接受并任取第一条旧版本 | 动态可能展示任意基线。包名一致性签名新增`baseline_version` | 冲突拒绝整批导入 |
| F3，中 | 读会话缓存2.0；写会话提交9.0及更晚核验；读会话再导入3.0，原代码最终写为3.0 | 行锁未刷新SQLAlchemy身份缓存。加`populate_existing=True`，锁定行时同时刷新实例 | SQLite与真实PostgreSQL隔离测试均保留9.0 |
| F4，中 | 全新数据库升级到head后回滚，报`No such constraint: fk_discovery_event_manual_import` | 初始迁移使用当前元数据，外键名可能为空或由数据库生成。0025降级按实际外键名删除，SQLite未命名外键使用命名约定 | SQLite全链往返、PostgreSQL往返及元数据对比通过；未降级业务库 |
| F5，中 | 对POST声明超大Content-Length，修复前仍进入正文读取；新失败测试得到400而非前置拒绝 | 20MiB文件校验发生在multipart解析之后。新增`BoundedUploadRoute`：请求总量上限20MiB+256KiB，并在声明长度及实际流累计两处检查 | 头部、无长度、虚假小长度、spool关闭测试通过；本机只发送头部即收到413 |
| F6，中 | API已经返回入库成功，但`loadEvents()`抛错；原函数显示“导入失败” | 用户误以为未提交。上传提交与动态刷新分开处理，保留成功结果并提示刷新失败 | Node执行真实函数，提交成功状态保持，按钮与输入恢复 |
| F7，低 | 重复导入分支读取原批次`events_created`，仍显示“新增”原数量 | 提示与实际判重结果不符。重复时明确显示本次新增0条 | Node重复导入场景通过 |
| F8，中 | 版本单元格是Excel数字2.0或1.0，原`_text`转换成2或1并接受 | 版本精度可能丢失。新版本及昨日版本都要求文本；数值业务ID仍支持 | 两个新复现用例及最终回归通过；原始全量表仍可导入 |

修复前失败证据分别保存在`reproduction.xml`、`upload-limit-before.xml`、`numeric-version-before.xml`。F7由当前源代码分支直接确认，并由修复后的前端场景检查；未声称每个问题都有单独的修复前录屏。

## 最终检查及复现入口

最终`final-regression.xml`：84 tests，0 failures，0 errors，0 skipped。还执行了：

```powershell
# 前端提交与刷新语义
& C:\Users\YDSD\.cache\codex-runtimes\codex-primary-runtime\dependencies\node\bin\node.exe tests/test_yingyongbao_import_ui.mjs

# 静态扫描；使用本机可用的离线工具环境
uvx --offline bandit app/services/yingyongbao_daily.py app/yingyongbao_api.py scripts/import-yingyongbao-daily.py -f json -o outputs/yingyongbao-fresh-audit-20261030/sast.json
uvx --offline ruff check app/services/yingyongbao_daily.py app/yingyongbao_api.py tests/test_yingyongbao_fresh_audit.py
.venv\Scripts\python.exe -m pip check

# 隔离PostgreSQL：临时schema中执行，随后清理
.venv\Scripts\python.exe outputs/yingyongbao-fresh-audit-20261030/probe_postgres.py

# 本机HTTP：只读Key完整遍历、重复原表上传及超限头部检查
.venv\Scripts\python.exe outputs/yingyongbao-fresh-audit-20261030/probe_live.py
```

本轮最终Python回归包含：daily、daily_upload、daily_audit、fresh_audit、baseline、ingestion、manifest、parser、open_api_v1、schema_parity、FIFO、version_bump_window及version_precision。准确命令保存在证据目录`commands.txt`。

本机HTTP只连接`127.0.0.1:8000/soft`；临时只读Key已吊销，登录会话已退出。重复上传既有原表，没有新增业务快照或动态，没有对外发送消息，也没有改变应用宝采集频率。API已加载本轮最终代码。

## 适用边界

本轮没有执行真实浏览器的视觉／点击回放；页面逻辑由当前JS函数测试、人工DOM事件链审查及真实HTTP上传／查询共同验证。本轮不是整个仓库、所有第三方依赖或生产环境的全面审计。测试中的Alembic仅产生既有`path_separator`弃用提示，无失败。

公网仍由用户同步。本轮未改动生产服务器，迁移回滚仅在独立测试库／schema执行。源码及测试摘要见证据目录`source-sha256.json`，便于核对交付内容与本次验证对象。
