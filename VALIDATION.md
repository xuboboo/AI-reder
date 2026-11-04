# PC Software Radar 6.0.2 验证报告

2026-10-27 内存优化新增验证：Windows 全量复跑 1009 passed / 0 failed / 0 skipped（796.59 秒），执行记录为 `tmp/memory-optimization/windows-final-recheck.xml`；Linux 996 passed / 13 个平台或测试工具专用跳过 / 0 failed，执行记录为 `tmp/memory-optimization/linux-full-final.xml`；跨平台与长测门禁另见 docs/MEMORY_OPTIMIZATION_20261027.md；长时间观察位于 validation/，不计入常规回归。

2026-10-27 完整业务 API：1001 passed，收尾认证与业务权限复核另有 120 passed；业务权限、隔离、角色变化、共享任务、配置隐藏、人工绑定、全清单拒绝目录 Key 的回归，以及现有业务完整测试。执行记录：`data/reports/business-api-full-tests.xml`。

2026-10-27 多类型事件联合筛选：998 passed，覆盖三来源 OR 筛选、offset/cursor 分页、增量追平及旧参数兼容。完整回归记录：`data/reports/api-multi-events-full-tests.xml`。

2026-10-27 开放 API 接入文档与批量查询：回归规模更新为 996 passed（原 991 项加 5 项批量筛选、消费断点及下载示例验证）。本轮完整执行记录见 `data/reports/api-guide-full-tests.xml`；接口另以本机真实 HTTP 调用验证，文档与原始响应可从“开放 API 管控”打开。

初始验收日期：2026-10-11，当时验证对象为开发工作区和隔离容器，未重启生产服务或写入业务数据库。2026-10-23 的运行修复另行备份数据库、补导入和修复监控关联，并重启服务；详情与验证边界见 [运行修复报告](docs/RUNTIME_REPAIR_20261023.md)。

## 当前事实

2026-10-23 运行修复后的完整回归：`768 passed, 13 warnings in 430.70s`，无失败或跳过；JUnit 证据位于 `data/reports/runtime-repair-tests-20261023.xml`。

| 项目 | 结果 |
|---|---|
| 全量 pytest | **768 passed，0 failed，0 skipped** |
| Python compileall | 通过（app、tests、scripts） |
| 前端 JavaScript 语法 | 通过（app.js、login.js） |
| Alembic revision / head | 22 / `20261020_0021` |
| ORM 业务表 | 39（不含 alembic_version） |
| Compose 服务 | 20 全声明 / 18 默认；另有 observability、https 各 1 个 |
| active 商店来源 | tencent、qihoo360、lenovo |
| retired 商店来源 | microsoft |
| 实际 Docker 构建 | 通过；固定 Python 依赖，pip check 通过 |
| 镜像扫描 | 非 root UID 10001；禁止文件扫描为 0（含 .env、DB、EXE、开发工具和缓存）；不安装 pytest |
| 隔离 PostgreSQL 16 | upgrade head、重复 upgrade 和 ORM 对比通过；0 结构差异 |
| 现有 SQLite 副本 | 33 个原业务表行数不变；升级 head 和重复升级通过；0 结构差异；原文件 SHA-256 不变 |
| 隔离 NATS 2.11 | system 发布、worker pull / in_progress / ACK 通过；worker 发布任务及事件均被拒绝 |
| 真实应用 HTTP 冒烟 | ready 200、login 200、3 个来源状态、微软 crawl 404、CSV export 200 |
| 隔离资源清理 | 容器和网络已移除，反查确认不存在 |
| 历史文件保全 | 微软 JSON 包、原工作簿及备份的 SHA-256 清单保存在 ignored archives/ |
| 本地源码检查点 | 394 个源文件；当前 .env 凭据精确匹配 0；ZIP 完整性及反向 patch 检查通过；不含业务数据 |
| diff 格式检查 | `git diff --check` 通过 |

最终全量回归实测为 `699 passed in 212.68s`（2026-10-19，开放数据 API 变更后）；对外 API 契约实施后为 `731 passed / 0 failed / 0 skipped`（2026-10-20，`/api/v1` 契约 + 迁移 0019 + 32 项新测试）；审计修复（SSRF 组播/保留段拦截、/metrics fail-closed、订阅竞态 409、配额释放、事件 evidence_id）后为 `743 passed / 0 failed / 0 skipped`（2026-10-20）；开放 API 管控面板（`api_request_logs` 访问日志表 + 迁移 0020、`/api-keys/usage` 与 `/api-request-logs` 管理端点、前端「开放 API」管控页）落地后为 `749 passed / 0 failed / 0 skipped`（2026-10-20，含 `tests/test_api_console_v1.py` 6 项）；公网模拟调用发现 cursor 追平场景 `latest_cursor` 仍返回 null（docs-0 审计残留：谓词并入记账查询只修了 offset 分支），修复游标分支记账并补回归测试后为 `750 passed / 0 failed / 0 skipped`（2026-10-20）；定向监控版块（`targeted_watch_entries`/`targeted_watch_matches` + 迁移 0021、`/open/targeted/*` 三个开放端点、管理端点与「定向监控」面板页、cursor 追平记账修复与 since/until UTC 归一）落地后为 `755 passed / 0 failed / 0 skipped`（2026-10-20，含 `tests/test_targeted_watch_v1.py` 5 项）；全面审计修复（定向 software 端点混合绑定 last_update 的 max(None) 崩溃 500、summary 摘除全量匹配重算改只读 SQL 计数——生产实测 12.7s/次）并补 4 项回归后为 `759 passed / 0 failed / 0 skipped`（2026-10-20）。最终镜像为 `pc-software-radar:audit-6.0.2`，Docker 镜像标识为 `sha256:88c819083ce0221bbc4ea6390debab10ca7ce867ccafb173986758448551fe88`；隔离验收使用该镜像，结束后的独立容器及网络反查均为空。

可机读事实见 [docs/RELEASE_FACTS_20261011.json](docs/RELEASE_FACTS_20261011.json)，当前审计、剩余边界及回滚说明见 [docs/AUDIT_20261011.md](docs/AUDIT_20261011.md)。旧验证文档里的 53/68 测试、25 表、旧迁移 head 和 17 服务数已经由本次实测替换。

## 可复现命令

```powershell
.venv\Scripts\python.exe -m pytest -o addopts='' -q --tb=short -p no:cacheprovider -p no:warnings
.venv\Scripts\python.exe -m compileall -q app tests scripts
node --check app/static/app.js
node --check app/static/login.js
.venv\Scripts\alembic.exe heads
docker build --progress plain -t pc-software-radar:audit-6.0.2 .
.venv\Scripts\python.exe scripts/verify_isolated_stack.py --image pc-software-radar:audit-6.0.2
.venv\Scripts\python.exe scripts/create_audit_checkpoint.py
git diff --check
```

`verify_isolated_stack.py` 用内存生成的随机凭据和临时 env 文件验证 Compose 全部 profiles，禁止服务 env_file 解析真实 `.env`。它创建唯一命名的 internal 网络和临时 PostgreSQL/NATS 容器，不发布宿主端口、不挂生产数据，结束时清理并反查资源。验收没有运行 `docker compose up`。

## 回归覆盖

- 56 项真实 HTTP 认证回归：Argon2、登录限流、Cookie/Bearer/API Key、CSRF、角色、工作区、过期 Key、密码修改和令牌注销；保留生产的两个数据库会话边界。
- active/retired 查询和调度隔离、已下线 pending 通知转 dead 而不发送、报表/监控/指标/目录解析/热度关键词范围。
- 分页、最大导出数量、稳定排序、公式注入防护，以及 10,005 条目录的大数据量导出与字段投影。
- 微软榜单和详情测试隔离、双 404 下架、空榜单/故障/新条目分支。
- 版本事件单日上限、跨 UTC 日期恢复、预算耗尽历史保留、元数据变更不删除版本历史。
- 既有 importer 心跳、worker 租约/重试/重复投递、通知幂等/死信、Webhook 签名与重定向 SSRF 测试。
- 文档版本、迁移、表数、服务清单、来源生命周期、历史报告链接和 pytest 收集数量一致性。

## 已确认边界

- 真实第三方通知投递、公网 TLS、Windows Authenticode 和线上全栈持续运行不属于本次隔离验收的实测范围。
- 微软 17,035 listings 和 6,264 events 存在于历史归档；当前 `.env` 指向的 PostgreSQL 只读查询为微软业务行 0、状态行 1。两者不能混为同一库的实时数据量。
- 初始迁移仍使用动态 `Base.metadata.create_all`，本次没有重写已发布迁移。当前 SQLite/PG 终态与模型一致，但历史中间 revision 的独立可重现性仍是后续迁移治理项。
- 验收中一次未脱敏的 Compose 输出包含真实连接凭据；凭据未提交、未放入镜像，也未擅自轮换。**上线前应轮换相关 PostgreSQL/NATS 凭据**，后续检查只输出键名或使用临时随机值。
- 当前修改尚未 Git 提交。回滚以基线提交和本地检查点为依据，不能通过删除业务数据实现。


## 2026-10-26 当前工作区审计验证

当前工作区独立环境实测：**789 passed, 13 warnings in 340.52s**，0 failed、0 skipped；最后 Checker 定向 17 passed。证据：`data/audit_20261026_final.xml`、`data/audit_20261026_final.log`。完整结果和验证限制见 `docs/2026-10-26_代码审计-PC软件雷达-report.md`。以上历史结果保留各自日期，不代表本轮环境。


## 2026-10-26 定向监控修复

本轮实测 **796 passed, 13 warnings in 306.72s**，0 failed / 0 skipped。真实浏览器和接口性能证据见 `docs/TARGETED_MONITOR_FIX_20261026.md`。此前 789 项结果属于审计阶段。


## 2026-10-26 版本监控时效专项

版本监控新增 9 项回归，合并同工作区的新软件发现专项后最终实测 **819 passed, 13 warnings in 327.67s**，0 failed / 0 skipped。真实页面与正常停止后重启的采集调度器已验证，17 个服务角色心跳新鲜，health/ready 返回正常。结果及范围见 `docs/VERSION_TIMELINESS_20261026.md`。

## 2026-10-26 新软件发现专项

新增 14 项发现时效 / HTTP 回归，另有并行工作区的 9 项定向时效用例。共享工作区最终合并回归实测 **819 passed, 13 warnings in 327.67s**，0 failed / 0 skipped；XML 已确认包含全部 14 项发现用例。全量结果与页面验收详见 `docs/DISCOVERY_ACCEPTANCE_20261026.md`。完整巡检证据决定时效状态；近 24 小时计数只统计 active 来源的活跃公告条目，不是全球首发数。


## 2026-10-26 开放 API 治理增强

迁移 head `20261026_0022`，23 revisions，39 tables。本轮实测 **862 passed / 0 failed / 0 skipped，415.03 秒**（13 项既有 Alembic 弃用警告）。27 项新增治理用例、真实 PostgreSQL / HTTP / Chrome 页面和 wheel 验证通过。验收说明见 `docs/API_GOVERNANCE_20261026.md`。


## 2026-10-26 长期时效问题整改

本轮增加通知公平调度、领取令牌、总超时、守护进程归属与恢复、候选优先级和延迟可见性回归。当前共享工作区共收集 862 项（目标 862 passed）；全量验证进行中，实际结果与故障恢复记录在完成后写入时效整改报告。

整改首轮完整回归 862 passed / 0 failed / 0 skipped（406.90 秒）。之后补充总发送超时上限和停机按进程身份清理租约两项边界，当前最终目标为 864 passed，最终完整回归进行中。

停机身份与发送总超时修复后完整回归 864 passed / 0 failed / 0 skipped（383.11 秒）；随后补充真实采集器页间提前输出及进程重启身份回归，最终目标为 867 passed。

最终时效整改回归：**867 passed, 13 warnings in 385.80s**，0 failed / 0 skipped；消费者异常退出到新心跳实测约 42.5 秒（守护确认约 45.3 秒），本轮未发送人工测试通知。证据见 `docs/TIMELINESS_REPAIR_20261026.md`。


## 开放 API 20 轮重新审计

本轮全量 886 passed / 0 failed / 0 skipped，404.61 秒；最终旧队列投递守卫补丁后另有通知定向 21 项通过。20 轮真实隔离调用与生产 33 次受控调用通过，报告见 `docs/2026-10-26_开放API-20轮审计-report.md`。此前结果不作为本轮审计依据。


## 管理界面重设计（2026-10-26）

前端全面重构为 macOS 设计语言：浅色（默认）/深色双主题、Apple 蓝 accent、白卡片分层阴影、渐变胶囊导航选中态、主题三态分段控件（浅色/跟随系统/深色，持久化 `radar-theme`）、侧边栏导航分组手风琴（自动展开当前页所在组）、顶栏实时时钟与毛玻璃效果。`styles.css` 全量重写；`index.html` 重构侧边栏/顶栏/页脚；`app.js` 增量改造（`applyThemeMode`/`setNavGroup`/`syncNavGroups`、ECharts 趋势图与环形图调色板随主题切换重绘）；新增 `app/static/theme-init.js` 首帧主题解析外链脚本（CSP `script-src 'self'` 禁止内联脚本）。回归：`node --check` app.js / login.js / theme-init.js 通过；Playwright 16 个页面 × 明暗主题截图与交互链路（导航切换、分组手风琴、详情抽屉、渠道/监控库弹窗、全局搜索、侧边栏折叠与移动端抽屉、主题切换与持久化、分页、刷新 toast）全部通过，控制台 0 错误；全量后端测试套件通过（退出码 0，无失败）。


## UI 重设计五遍独立审计（2026-10-27）

不依赖记忆、全部基于磁盘文件与实时系统重新取证：①静态完整性（类名覆盖矩阵 182 静态类 + 动态白名单全部有 CSS 规则；三 JS `node --check` 通过；CSS 括号配平；两模板内联脚本为 0 满足 CSP；无 `#theme-toggle` 等残留引用）→ 修复 2 处旧样式回归（`.targeted-updates .table-wrap` 24rem 限高滚动、runtime 组件卡 `min-width:0` 防溢出）；②浅色 16 页渲染断言全 PASS、0 控制台错误、无水平溢出；③深色 16 页渲染断言全 PASS + 主题系统行为（system 解析/持久化/登录页跟随/`theme-init.js` head 内阻塞执行保证首帧前生效）；④交互链路 31/31 PASS（16 页导航+高亮+hash、手风琴互斥与持久化、events/catalog 行抽屉与 Esc/遮罩关闭、12 个弹窗开合、全局搜索与 Ctrl+K、事件分页往返、刷新 toast、折叠展开、移动端抽屉）→ 修复可发现性缺陷：events/catalog/library/imports/review 五张表行有点击监听但缺 `.clickable` 手型光标（此前仅 heat 行有），已在绑定循环统一补齐；⑤全量后端测试 886 passed / 0 failed（退出码 0），API 健康 200，`logs/api.err.log` 尾部仅 NATS 健康轮询，其中两条 `api_log_retention_days` 启动失败经时间界定为 2026-10-26 22:27–23:12 的历史残留（早于当前 23:47:58 启动的健康进程，与 UI 无关）。审计脚本留存于 `tmp/audit_render.py`（明暗两用）与 `tmp/audit_interact.py`。


## 浅色可读性修正与命名调整（2026-10-27）

用户反馈日间模式字体看不清、系统不应命名「情报系统」。修正：浅色主题文本 token 全局加深（text #17171f / text-2 #3a3a45 / muted #565660 / muted-2 #75757f，浅色 muted-2 对白底对比度由约 2.9:1 提升至约 4.5:1，muted 约 6.6:1；dark 块独立定义不受影响），全部小于 11px 的辅助文字上调至 11–12px、表格正文 13→13.5px、表头加重，实测线上计算对比度：表格正文 11.2:1、卡头描述与空态 7.25:1、页头描述 6.66:1（均达 WCAG AA）。命名：页脚「跨商店软件情报系统」→「跨商店软件更新追踪」，总览眉题「实时软件情报」→「软件更新追踪」，导航分组「软件情报」→「软件追踪」，登录页「官方软件情报」→「官方软件更新追踪」。回归：UI/文档一致性 51 项测试通过（exit 0），CSS 括号配平，JS 未改动。


## 全局搜索下拉修复与类覆盖盲区修正（2026-10-27）

用户反馈全局搜索下拉结果渲染为破碎大块。根因两层：①设计系统重写时丢失了一批仅由 app.js 模板串生成的组件样式（`.search-result` 下拉条目、`.timeline` 容器与 `.timeline-item i` 状态点、`.runtime-pill` 状态胶囊、`.metric-card.runtime.good/warn/bad` 色调、`.metric-card small`、`.tw-match`、`.muted`、`.pt-dot`），已按新设计语言补回；②修复过程中发现并修正 `.search-result > span` 选择器误中图标 span（`flex:1` 使图标膨胀至 237px），改为 `:not(.software-icon)` 并给 `.software-icon` 补 `flex:none`。附带修正：此前审计①的 JS 类提取正则存在缺陷（`\?` 写法导致匹配数为 0，类覆盖结论对 JS 生成类不可靠），已用修正后的提取器全量复检，当前模板+JS 全部动态类均有 CSS 规则。实测：搜索下拉 8 条结果单条高 58px、图标 34×34、点击条目打开证据抽屉并收起下拉（浅色/深色截图验证）；UI/文档回归测试通过（exit 0）。


## 工作流全面审计（五路并行 + 门禁）修复（2026-10-27）

CreateWorkflow 编排的上线的全面审计完成：4 道确定性门禁（JS×3 + 静态门禁）、pytest 全量、五位审计员（代码评审/浅色/深色/交互/运维）并行、medium/high 发现独立复核。11 项发现中 2 项 medium 经独立复现确认，9 项 low 待人工确认——本轮全部修复并浏览器实测：

1. `.badge.dead` 红色规则在重写中丢失（疑似下架/监控失败/来源阻断/停用/登录态失效徽标退化为灰）→ 并入红色组，已确认；
2. `data/*.bak` 含凭据的备份不在 .gitignore（`git add -A` 有入库风险）→ 增加 `data/*.bak` 规则，check-ignore 验证命中；
3. 总览「最近动态」行可点击无手型光标 → 绑定循环补 clickable + `.activity-item.clickable` 光标，实测 cursor=pointer；
4. `.nav-group-toggle.has-active-child` 蓝点死功能（JS 从未添加类）→ syncNavGroups 接线，实测收起含当前页分组时蓝点 display:block；
5. 主题切换只重绘趋势图不重绘环形图 → renderDonut 暂存 rows 并入 applyThemeMode，实测 light→dark→light 往返换色与复原；
6. localStorage `nav-open-group` 未校验直接拼 querySelector（损坏键可中断 init 于 wireEvents 之前）→ 白名单正则 + 元素存在性双重校验；
7. API 调用日志 request_id 180px 截断守护回归 → 恢复 `#apilogs-table .table-sub` 截断规则；
8. 搜索页空态文案孤行 → `.empty-hero p` 加 text-wrap: balance；
9. 来源「状态变化」表时间列日期拆行 → 该列 nowrap；
10. 移动端 390px 顶栏右侧溢出 56px → ≤640px 隐藏全局刷新按钮、搜索可收缩、seg 按钮收窄，实测 actionsRight=380、横向溢出=0。

验证：node --check ×3、CSS 括号配平、UI/文档回归 exit 0、全量后端测试 exit 0 零失败、浏览器逐项实测通过、0 页面错误。


## 上线终审收尾（2026-10-27）

终审工作流（五路审计+复核+修复+回归+验收+推送，7724c8f）后，剩余 7 项低优先级发现逐条核实：5 项真实且廉价，本轮修复并浏览器实测；2 项无需处理（api.err.log 历史 10048 残留属已知、页脚无链接为现状非缺陷）。修复：①index.html meta theme-color 仍为旧深色 #0b1020（login 已改 index 漏改）→ 改 #f5f5f7 并加 id，applyThemeMode/theme-init.js 按当前主题动态更新（实测 light=#f5f5f7 / dark=#070b14）；②主题分段控件 localStorage.setItem 无保护（隐私模式点按钮主题不切换）→ 先应用后持久化 + try/catch，与其他两处一致；③theme-init.js 缓存指纹误用 app.js 的 → main.py 新增 theme_version=asset_version("theme-init.js")；④热度页「登录态失效」纯文本无警示色 → 查询状态改语义徽章（succeeded 绿/failed 红/running 琥珀/unknown 灰），实测 badge failed；⑤README 导入入口指引与实际 UI 不一致 → 更正为「批量导入」页。另：终审工作流修复的 loadSettings 不加载渠道导致上线检查恒「待处理」问题，本轮浏览器端到端复验通过——上线检查 6/6 全部「已通过」。验证：node --check ×3、CSS 配平、theme_version 落地、全量后端测试 exit 0 零失败、浏览器逐项实测 0 页面错误。


## Mimosa 钩子发现处置（2026-10-27）

提交 78e79a6 时 Mimosa 扫描报两类 high，逐项核实：①tmp/audit_20261026_env/ 下 mako codegen 的「代码注入」为本地审计环境副本内第三方库实现，tmp/ 已 gitignore、从未入库，不构成发布风险；②tests/test_auth_http_audit.py 的三个测试口令与 app_secret_key 为字面量且在库——按项目「测试口令/签名键运行时 secrets 生成」约定改为 secrets.token_urlsafe（PASSWORD/VIEWER_PASSWORD/NEW_PASSWORD 加 Aa/Bb 前缀保证复杂度，app_secret_key=token_urlsafe(48)），该测试文件独立跑与全量回归均 exit 0。本轮另完成终审工作流遗留的 5 项低优先级修复（theme-color 动态跟随、隐私模式主题切换保护、theme-init 独立缓存指纹、热度状态语义徽章、README 导入入口更正），浏览器实测上线检查 6/6 已通过、theme-color light/dark 正确、热度徽章语义正确，0 页面错误。

2026-10-27 管理功能增量：迁移 head `20261027_0023`，24 revisions，40 tables；新增历史记录隐藏及恢复所需结构。上文测试和验收数字保留为当时记录。

2026-10-27 管理功能回归：全量运行 988 passed、1 failed（测试总数文档未同步）、13 条弃用警告；修正文档后完整文档测试组 11 passed。合计 989 passed（分次验证），未重跑整套。

2026-10-27 最终完整回归：991 passed / 0 failed / 0 skipped，595.42 秒，13 条既有 Alembic 配置弃用警告。证据见 docs/management-audit-20261027/final-full.log 与 final-verification.json。

2026-10-27 上线链路补测：Windows 全量 1044 passed / 0 failed / 0 skipped（678.983 秒）；Linux 全量 1031 passed / 0 failed / 13 平台或工具专用 skipped（418.481 秒）；新增 35 项和独立 PostgreSQL 5 项全部通过。源码与 wheel 一致；本轮结果与未部署限制见 docs/PRELAUNCH_CHAIN_20261027.md。


## 2026-10-30 当前工作树元数据校正

直接读取当前代码得到：Alembic head 为 `20261030_0025`，共 26 个迁移、43 张ORM表；active 来源为 `tencent, qihoo360, lenovo, yingyongbao`。这里只校正当前schema/source元数据，不将历史测试、镜像或生产验收记录改写为本日测量。新审计证据另见 `2026-10-30_yingyongbao-deep-audit-report.md`。

## 2026-11-02 软件动态翻页失败路径修复

用户报告「软件动态点下一页跳转逻辑不对」。浏览器逐页实测（Playwright，/soft 直连）证明正常路径（逐页前进/回退/页码标签/竞态连点/筛选重置/API 层 41 页 2050 行连续性）全部正常；确认真实缺陷在失败路径：翻页请求失败后「下一页」被永久禁用、页码标签停留在旧页与实际 offset 失配、重试会跳过失败页。修复 `app/static/app.js` loadEvents：新增 eventsLastGoodOffset/HasNext 锚点，失败回滚到最后成功渲染页并恢复双按钮与页码一致；筛选/刷新/搜索等重置加载同步归零锚点避免回滚到旧筛选窗口；确认监控更新后改用 loadEvents(true) 停留当前页不再跳回第 1 页。回归测试 tests/test_events_pagination_ux.py 4 项（源码契约）全过；node --check 通过；Playwright 错误注入实测：第 2 页失败→回滚第 1 页→重试直达第 2 页、第 3 页切筛选失败→回第 1 页→刷新恢复，均符合预期。全量 1169 passed / 0 failed / 0 skipped（Windows 本机）。上文历史测试与验收数字保留为当时记录。

## 2026-11-02 十轮独立审计扩展：全站分页器失败路径统一

对 a0c1974（软件动态翻页失败回滚）做十轮不依赖记忆的独立审计（提交对象新鲜读 diff／状态机穷举／9 处调用方契约／同级分页器对比／回归断言变异验证／浏览器 happy+error 回归／API 41 页连续性／VALIDATION 声明逐项对实物核实／运行态服务新代码验证／对抗性场景注入）。审计发现并修复两类问题：①loadEvents 失败自吞错误且无任何 toast，用户只能靠表格错误行感知（补 toast('动态加载失败')）；②五个同级分页器存在同类失败缺陷——审计日志/API 调用日志/定向监控(tw、tw-updates)/监控库/任务中心点击翻页后 offset 先行推进，失败不回滚导致页码标签失真、重试跳页，其中监控库与任务中心连 .catch 都缺失（未处理 Promise 拒绝、无提示）。统一改为「点击先记 prev、失败回滚到点击前的页并 toast」。回归测试扩至 6 项源码契约（新增同级回滚 9 处断言与失败提示断言）；对抗性浏览器实测：首次加载失败、上一页失败回滚、恰好 50 行末页探测、连续两次失败后重试均符合预期；修复后实测 events 与审计日志失败 toast 出现、回滚正确、重试直达目标页。全量 1171 passed / 0 failed / 0 skipped（Windows 本机）。上文历史测试与验收数字保留为当时记录。

## 2026-11-02 华军映射订正的当前结构元数据

当前Alembic head为 `20261104_0027`，共28个迁移、46张ORM表。新增冻结页面类型、同日排序时间及 yingyongbao_import_events 事件引用表。以上只同步结构事实；本次完整验收以 outputs/acceptance 本轮报告为准，历史测试与镜像数字保留。操作步骤见 docs/YINGYONGBAO_PAGE_TYPES_DEPLOY.md。
