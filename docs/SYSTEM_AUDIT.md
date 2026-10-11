> **历史报告：** 当前来源、版本、部署与验收事实请以 [AUDIT_20261011.md](AUDIT_20261011.md) 为准；本文保留当时的审计结论。

# PC Software Radar 6.0 系统全面审计报告

- 审计时间：2026-09（commit dcdcd12，dev 分支）
- 审计方式：6 路并行独立审计（安全 / 未提交变更 / 架构与代码质量 / 配置与部署 / 测试体系 / 文档一致性）+ 主会话对全部 critical/high 结论的逐条复核
- 审计基线：20 个已修改文件 + 1 个未跟踪测试文件（+583/-176）的未提交工作区；232 项测试全部通过

## 总体结论

**无远程可直接利用的 Critical 漏洞，无数据丢失级缺陷。** 系统工程质量高于同类自托管项目平均水准：分层清晰无循环依赖、异步纪律严格、密钥卫生闭环、SSRF 防护体系化、232 项测试零 skip 全绿。但存在 **4 条 High 级问题**（3 条属"照文档部署即踩坑"类）和一条贯穿性主题：**文档/模板与实现漂移**。

---

## 🔴 Critical（0 条）

无。安全、部署、变更三线独立审计均未发现可直接利用或必然造成数据丢失的问题。

## 🟠 High（4 条 + 1 条同级架构问题）

### H1 · 生产配置自检可被自带模板占位值绕过（安全 H1 = 部署 H2，已主会话复核证实）
- 证据：app/main.py:68（仅拦 "change-this-before-production" 或长度<32）、app/config.py:406-409（production_errors 同样只比对自身默认值，管理员密码仅比对 "ChangeMe123!"）。而 .env.example:20 的 APP_SECRET_KEY=CHANGE_ME_WITH_AT_LEAST_48_RANDOM_CHARACTERS（43 字符）与 :34 的 BOOTSTRAP_ADMIN_PASSWORD=CHANGE_ME_NOW **均能通过两层防线**。
- 影响：照抄示例部署 → 持有仓库公开的 JWT/Fernet 签名密钥（可伪造任意用户 token）+ 公知管理员密码占位。
- 修复：守卫增加 CHANGE_ME/CHANGE_ME_NOW 占位前缀显式拒绝；启动脚本加预检（grep .env 中的 CHANGE_ME）；顺带修正模板自相矛盾（.env.example:9 ENVIRONMENT=production 与 :25 COOKIE_SECURE=false 组合会直接拒绝启动）。

### H2 · Docker 主路径下 9 个 worker 全部崩溃循环（部署 H1，已主会话复核证实）
- 证据：.env.example:54 的 NATS_WORKER_URL 指向 127.0.0.1:4222，经 env_file 渗入容器（docker-compose.yml 只改写了 NATS_URL）；app/messaging.py:28 worker 优先使用 nats_worker_url。即使改为主机名，compose 的 NATS 服务器只建了单账号（:50），radar_worker 账号根本不存在。
- 影响：按 README §3.1 部署 → 9 个 worker 连接失败 → restart: unless-stopped 无限重启，任务总线瘫痪。README「至少替换」清单（README.zh-CN.md:203-213）完全没提该变量。
- 修复：x-app-common 显式覆盖 NATS_WORKER_URL；或用 NATS account/resolver 真正落地双账号（同时解决安全 L9 与部署 M1 的"双角色隔离未落地"）。

### H3 · 全新 clone 的 Windows 一键启动必失败（部署 H3）
- 证据：scripts/start-nats.ps1:18 硬依赖 data/nats/nats.conf，但该文件被 .gitignore:25 排除且无任何脚本/文档生成它。
- 修复：模板迁至 scripts/ 或 config/ 入库；缺失时报明确错误；4222 探测从 netstat 文本匹配改为 TCP 连接检测。

### H4 · 功能宣称失实：msstore/Microsoft Store 全链路不存在（文档 C-1 = 部署 M4 = 架构 M-4，三线独立证实）
- 证据：grep -i "msstore|microsoft.?store" 在 app/*.py 零命中；MonitorSourceType（models.py:60-68）无 msstore；winget 解析器仅 --source winget。但 README.md:10、README.zh-CN.md:46/304/329、ARCHITECTURE.md:60、SOURCE_HEALTH.md:109、VALIDATION.md:48、.env.example:173-178、docker-compose.yml:162 均宣称/配置 MS Store。
- 修复：删除文档/.env/compose 的 MSSTORE 段（或补回实现）；SOURCE_HEALTH 改为 tencent/qihoo360/lenovo；清理真实 .env 的无效键。

### H5（同级架构问题）· Excel 导入在事件循环上同步解析（架构 H-1）
- 证据：app/importer.py:342 在 async 任务中同步迭代 iter_tabular_rows（内部 load_workbook，:119）。上限 25MB/20 万行 → import-worker 事件循环停摆 → 同循环的租约心跳（workers/runtime.py:70-82）停摆 → 租约超时被回收 → 任务重复派发。
- 修复：await asyncio.to_thread(...) 包裹解析（库内已有正确范例 email_report.py:521）。

## 🟡 Medium（摘要，按主题去重）

**本次未提交变更（v10 检测修复）内发现（均已主会话复核/认可）：**
1. _dateish_ym 非零填充日期解析错误（collector_runner.py:1044-1046）："2015-3-2" → 月份被解析为 32，同格式 dash 对比较被污染，可能吞掉真实升级。修复：按分隔符解析，补用例。
2. first-seen 洪泛 hold 行每轮 O(全部 held) 无预算扫描（:1585/1723/1404）：极端 id 重排下每轮 10 万+ 查询/3.5 万条 warning，排空约 18 天。修复：每 pass 设批量上限 + warning 聚合。
3. 解析引擎：显式来源条目主 resolver 瞬时失败时，弱来源证据可宣布版本更新且风险分可能低于复核阈值（engine.py:47-56 + monitoring.py:142,195 + review.py:57）。修复：降级证据加固定风险理由（+15~20）。
4. **tests/test_detection_fixes_v10.py 未跟踪**——8 项 v10 修复的回归测试若不 git add 将不入库（测试审计已逐组核实覆盖真实）。

**既有系统：**
5. 认证与权限关键路径零测试（测试 C1）：登录/限流锁定/token 轮换/CSRF/角色门禁无任何流程测试。
6. API 层 89 路由无 HTTP 级测试（测试 H1/H4）；resolvers 家族 ~665 行零覆盖（测试 H2）；NATS 分发层零覆盖（测试 H3）。
7. FIELD_ENCRYPTION_KEY 缺失时回退 APP_SECRET_KEY 派生（security.py:75-77），当前 .env 正缺失——密钥轮换耦合。
8. Webhook 发送端 follow_redirects=True 仅首跳校验（notifications.py:391/471/538、api.py:1211）；对比 artifacts.py:49 的逐跳校验是正确写法。
9. compose 弱默认密码兜底 change-me-now/change-me-nats（compose:10,35,50）。
10. NATS 双角色隔离两种部署模式均未落地（部署 M1 + 安全 L9）；.env.example:57-58 的 0.0.0.0 建议在无鉴权时危险。
11. Docker 镜像 ≥40MB 死重（单阶段 + COPY . .，.claude 22MB / tools 17.8MB 含 Windows nats-server.exe 且被 git 追踪）。
12. heat-worker 在 Docker 部署缺失（仅 Windows 栈启动），功能静默不可用。
13. .env.example 与 config.py 约 20 余个字段缺口（snapshot_retention_days、log_rotate_max_bytes、collector_lease_minutes 等磁盘治理类）。
14. SQLite dev 双轨建表迁移漂移（db.py:42-48）；models↔alembic 本身同步良好（33 表 vs 12 迁移吻合）。
15. 26 处重复的 utcnow()/ensure_utc() 本地定义（timeutil.py 是规范版）。
16. api.py（1735 行/50 路由）与 collector_runner.py（≈1877 行）上帝模块。
17. 文档漂移群：VALIDATION.md 数字全面过期且自相矛盾（68/53 tests、head 差 6 迁移、25/33 表、17/16 服务）；NATS 配置文档单账号 vs 双角色脱节；同 diff 内两份文档对同实体去重结论相反；REVIEW_HIGH_RISK_THRESHOLD=60 系虚设配置（实际硬编码 50，review.py:121）；PUBLIC_DEPLOYMENT 三处失实；CHANGELOG 停在 6.0.0；版本号 6.0.0/6.0.1 三处不一。
18. OWNER 可把工作区降级到无主状态（api.py:1534-1558）。

## 🟢 Low（摘要）

- 登录限流可被 IP 轮换绕过（api.py:234-250，(ip,email) 二元组计数）
- JWT 无服务端撤销手段（logout 仅删 cookie，token 最长 12h 有效）
- /metrics 未配置 ADMIN_API_KEY 时无认证（有回环绑定与 Caddy 404 缓解）
- 备份脚本异常输出泄露 DB 密码（db_backup.ps1:25-26 的 throw 含完整 $dbUrl）
- 无 lockfile + 生产镜像装 pytest（requirements.txt:18）；fastapi 下限可能解析出旧 starlette
- webhook 渠道无端口白名单（可达公网任意端口，对比 artifact 限 [80,443]）
- .env:20 中文乱码且吞掉 BOOTSTRAP_WORKSPACE_SLUG（编码事故遗留）
- compose 集群无网络分段/资源限制/日志轮转；collector-scheduler 覆盖 environment 丢 NATS_MONITOR_URL
- favicon 与热榜导出在事件循环内联生成；run.ps1/run.sh 绑 0.0.0.0
- 静默吞异常点：runtime.py:103 nak 失败、software_heat.py:157 JSON 结构解析、api.py:177 渠道解密
- 迁移命名混用（时间戳 vs hex）；告警规则无 alertmanager 投递；BUILD_INFO.txt 全面过期
- 运维脚本硬编码路径（cloudflared/E 盘/pg_dump/桌面路径）；pyproject 6.0.0 vs config 6.0.1
- extra="ignore" 使拼错的 env 静默失效；collector_runner 跨模块导入私有 _truncation_equivalent
- 导出无界查询（api.py:681-694，约 3.7 万行一次性载入）；ComparableVersion 相等按 raw 字符串（"5.0"≠"5.0.0"）

## ℹ️ 值得知晓的 Info

- .env 未被 git 跟踪，防护三层到位（.gitignore:1 / .dockerignore:1-4 / MANIFEST 无敏感条目）；当前 .env 含真实强随机凭据，但**曾因文件删除事故丢失后恢复**，头注释提示部分第三方密钥（NATS、Feishu/Telegram/SMTP 等）可能未恢复——建议对照自有记录核验，且避免放在桌面/云同步目录。
- .claude/worktrees/new-software-audit-5b058f/ 存在整库副本，其中有 4 个主树没有的测试（test_recheck_gates/baseline_reset_guard/lease_renewal/crawl_run_counters）——未合并的回归锚，建议清点后处理；该副本也污染行数统计与全文搜索。
- 历史曾重写：AUDIT/INCIDENT 文档引用的 commit 168a649/89a5028 在当前 105-commit 历史中不存在（初始提交 51589e4）。
- Lenovo AES key（SPA 公开值）、API key 无盐 SHA-256 存储、CSP unsafe-inline 样式等均为已评估的可接受设计，无需修改。

---

## 优先行动路线图

| 优先级 | 事项 | 工作量 |
|---|---|---|
| P0 | H1 占位符守卫 + 修正 .env.example 自相矛盾；H2 compose 覆盖 NATS_WORKER_URL；git add tests/test_detection_fixes_v10.py 并提交全部未提交工作（含 _dateish_ym 修复） | 小 |
| P1 | H3 nats.conf 模板入库；H4 清除 MSSTORE 残留（文档+compose+.env）；importer Excel 转 to_thread；NATS 双账号落地 | 小-中 |
| P2 | 补 auth 流程测试 → API fixture（library_api 优先）→ resolver 快照测试 → conftest 收敛；FIELD_ENCRYPTION_KEY 独立化；webhook 重定向逐跳校验 | 中 |
| P3 | 文档漂移群治理（VALIDATION 重算/CHANGELOG 补账/服务清单统一/版本号统一）；镜像瘦身；api.py/collector_runner 拆分；26 处 utcnow 收敛 | 中-大 |

## ✅ 系统做得好的地方（六线汇总）

1. **测试零水分**：41 个文件 / 232 用例全绿，零 skip/xfail/空壳；640+ 断言、事故驱动的回归文档（每个测试 docstring 锚定真实事故）、完全离线化（MockTransport + 受控时钟）、SSRF/安全原语覆盖到位。
2. **架构纪律**：分层清晰依赖单向、无循环导入、models↔alembic 12 迁移完全同步、全库 0 裸 except、worker 统一 logger.exception 继续、阻塞调用一律 to_thread 的整体纪律（仅 importer 一处违规）。
3. **安全纵深**：argon2id + 用户枚举防护（恒时 dummy hash）+ 跨 worker DB 限流账本 + token_version 改密吊销 + CSRF 双提交；SSRF 防护含 DNS rebinding 防护与逐跳重定向校验；CSV 公式注入/文件名/子进程三出口均净化；webhook HMAC 三方（文档/发送端/接收器）零漂移。
4. **容器卫生**：非 root(uid 10001)+tini+no-new-privileges、管理端口全部回环、公网只留 Caddy TLS 入口并封 /metrics、db 无 ports 映射、独立 migrate 服务门控启动。
5. **配置工程化**：pydantic-settings 字段校验器、启动 fail-fast 双层护栏（本意正确，只差占位符识别）、detail_poll_budget_warnings() 交叉校验易漂移参数、生产 production_errors() 硬闸。
6. **未提交变更质量高**：20 个文件逐行审查无 Critical/High，控制键合并/基线锚点/时区 tie-break/winget 死校验转真校验等设计皆有回归测试锁死，文档与代码同 diff 同步。

---

## 附：各审计线完整原始报告索引

- 测试体系：41 文件盘点 + 14 精读 + import 覆盖映射（约 25% app 代码零测试 import）；C1 auth 零测试 + H1/H2/H3 API/resolvers/NATS 零覆盖 + M1-M4 + L1-L4 + I1-I4
- 架构质量：78 模块 / 16593 行；H-1 importer 阻塞 + M-1~M-4 + L-1~L-8 + I-1~I-3
- 安全：1H/3M/9L/7I + 5 亮点（密钥卫生、认证纵深、SSRF 体系、容器端口、注入干净）
- 配置部署：3H/6M/6L/4I + 5 亮点（compose 锚点、migrate 门控、回环绑定、运维脚本克制、代理信任链）
- 文档一致性：1C/3H/8M/6L/6I + README 11 项功能宣称逐条 grep 实证表
- 未提交变更：20 文件逐行审查；4M/7L/8I；无调试残留；改动与测试精确匹配