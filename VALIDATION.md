# PC Software Radar 6.0.2 验证报告

验收日期：2026-10-11。验证对象为当前开发工作区和隔离容器；生产服务未重启，业务数据库未执行写操作。

## 当前事实

| 项目 | 结果 |
|---|---|
| 全量 pytest | **759 passed，0 failed，0 skipped** |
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
