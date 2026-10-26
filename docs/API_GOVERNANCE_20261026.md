> 本文是开发阶段验收记录。随后 20 轮重新审计发现并修复了权限、并发和投递等问题；当前结论见 [20 轮审计报告](2026-10-26_开放API-20轮审计-report.md)。匿名日志可见范围与配额故障策略已在该审计中收紧。

# 开放 API 管控增强验收（2026-10-26）

## 完成范围

在原有只读目录 / Webhook、按 Key 小时限流和调用日志之上，补齐可操作的治理界面。

| 方面 | 实现与行为 |
| --- | --- |
| 日志保留 | 管理员可设置工作区保留期 1–3650 天；留空继承 `OPEN_API_LOG_RETENTION_DAYS`，默认 30 天 |
| 自动清理 | 维护服务对各工作区按自己的保留期执行；匿名日志按部署默认值清理；每个范围每轮最多 5000 条，后续循环继续处理积压 |
| 手动清理 | 先预览数量和截止时间，再确认删除这一批；只删本工作区具名 Key 的访问日志，清理操作与审计同事务 |
| 清理可观测性 | 展示总量、最早日志、到期条数、最近清理时间和单批上限；最近清理时间包含零删除量的自动巡检 |
| 日志检索 | Key / 匿名、状态类别、精确状态码、路径、预设时间范围、自定义起止时间、慢请求阈值和精确请求 ID；时间为左闭右开，输入无时区按 UTC 解释 |
| 导出 | 当前筛选前 500 条 CSV，UTF-8 BOM，返回总匹配数，防公式注入，操作审计和 `Cache-Control: no-store` |
| Key 编辑 | 名称、用途备注、权限、有效期、独立小时限额；空配额继承默认配置；修改配额不会重置已消耗计数 |
| Key 轮换 | 原地换随机明文，只展示一次；旧密钥立即失效，保留 Key ID、配额、历史和订阅；如需平滑切换，仍可创建新 Key 后逐步停用旧 Key |
| 到期管理 | 创建表单默认只读目录和 30 天；显示 7 天内即将到期；过期 Key 须先续期才能启用；停用订阅不会随 Key 启用而自动恢复 |
| 权限边界 | Owner / Admin 管理权限，写操作校验 CSRF；其他工作区 Key 编辑 / 轮换返回 404；降低为只读前要求先停止既有活跃 Webhook 订阅 |
| 调用观测 | 24h 调用、错误数 / 比例、429、平均耗时、≥1s 慢请求和共享匿名请求；显示下次 UTC 小时窗口重置时刻 |
| 关联追踪 | 开放请求生成服务器请求 ID，响应头与落库一致；匿名 401 和异常 500 也记录；不采集 query、请求体、授权头或响应体 |

## 管理接口

以下接口均在现有 `/api/v1` 内部鉴权边界下，不加入公开 OpenAPI schema。

- `GET /api-governance/overview`
- `PUT /api-governance/log-policy`，`{"retention_days":7}`，`null` 恢复继承。
- `POST /api-governance/log-cleanup`，`{"older_than_days":30,"dry_run":true}`。执行时传 `dry_run:false` 并复用预览返回的 `cutoff`。
- `GET /api-governance/log-export`，沿用日志列表筛选，`limit<=500`。
- `PATCH /api-keys/{id}`，省略字段保持现值，`rate_limit_per_hour:null` 恢复继承，`expires_in_days:null` 表示永不过期。
- `POST /api-keys/{id}/rotate`，即时失效轮换，没有旧明文宽限期。
- 原 `GET /api-request-logs` 增加 `since` / `until` / `status_code` / `min_duration_ms` / `request_id`。

独立配额只控制 `/api/v1/open/*`；full Key 的内部接口能力继续遵循原鉴权约定。小时限额 0（部署级配置）仍代表不限额；单 Key 覆盖只能填正整数，避免误把 0 当成停用。

## 研究依据

- [OWASP Logging Cheat Sheet](https://cheatsheetseries.owasp.org/cheatsheets/Logging_Cheat_Sheet.html)：明确日志保留和处置、记录可调查上下文、避免秘密信息入日志。落实为保留期、审计、服务器请求 ID，以及不收集 query / 授权头 / 请求体。
- [OWASP REST Security Cheat Sheet](https://cheatsheetseries.owasp.org/cheatsheets/REST_Security_Cheat_Sheet.html)：Key 生命周期、避免 Key 出现在 URL、适当的 429 与校验失败记录。落实为到期提示、轮换、限额和错误检索。
- [Kong Consumer Rate Limiting](https://developer.konghq.com/how-to/add-rate-limiting-for-a-consumer-with-kong-gateway/)：消费方差异化限额。落实为单 Key 限额及默认值继承。
- [Kong Key Authentication](https://developer.konghq.com/how-to/enable-key-auth-for-dev-portal/)：密钥过期策略。落实为默认有限有效期、续期和到期状态。

## 构建与检查证据

- 基线：原 console / open v1 / v2 的 52 项回归通过。
- 新增 27 项治理回归：26 项 HTTP / 隔离 / 清理 / 配额 / Key / 导出边界，以及 1 项旧库增量迁移与重复执行 / 降级保留数据验证。
- 定向：console 32 项 + schema 3 项，共 35 项通过。
- 最终全量：**862 passed / 0 failed / 0 skipped，415.03 秒，13 项既有 Alembic 配置弃用警告**。包含本轮全部 27 项新增治理回归及同工作区其他专项用例；证据 `api-governance-20261026/full-tests.xml`、`full-tests.log`。
- Ruff 致命规则、Python 编译与 JavaScript 语法检查通过；本轮相关文件 diff whitespace 检查通过。wheel 构建成功，确认包含治理模块、清理服务和页面资源，没有 .env / 数据库 / 备份；64 个已安装包依赖兼容。
- 第一轮全量仅有两个快照一致性失败：运行期间共享工作区增加 `NOTIFICATION_BATCH_MAX_SECONDS` 配置，以及测试收集从 839 变化至 846；当前配置 / 文档一致性定向 22 项已通过。未把这些失败当成功记录。

## 运行与页面验收

- PostgreSQL head 已确认 `20261026_0022`（23 revisions、39 tables）；本轮增加 6 个可空字段，不新增表，不改已有 Key 哈希。
- 新增治理字段与模型对照无差异。完整生产库对照存在一个既有重复索引名称差异：模型额外声明 `ix_targeted_watch_matches_listing_id`，0021 已创建等价的 `ix_targeted_match_listing`；本轮不创建重复索引。
- 本轮备份：`data/backups/api-governance-20261026_225629/radar.dump`，125539880 bytes，SHA-256 `25f8c92e9bed58609c66e49cf89d299f1a40b3d67cb29ff21c6c9e6d57abfc03`，归档目录校验通过（461 行）。共享工作区服务在本轮备份前已执行过迁移，故此备份不声称是 0021 的迁移前备份；既有部署备份仍保留。
- API、维护服务已加载当前实现；维护最近巡检时间在真实页面可见。API 重启持有项目启动互斥锁并验证进程归属。
- health、ready、overview、usage、日志和 CSV 导出均 200；清理预览匹配 0、删除 0。
- 生产 PostgreSQL 配额探针：额度 1 时第一次放行、第二次拒绝、计数 2；探针事务已回滚。
- 匿名 401 的响应 ID 能在真实日志列表精确查回；只增加一条验证请求记录，导出留下审计记录。
- Chrome 实际页面：桌面、390px 手机、Key 编辑弹窗、24h 筛选、空结果及清理预览可用；手机 document width = viewport width = 390，没有页面横向溢出。未改真实 Key、未执行真实删除。
- 页面自动化使用 browser-skill；Tabbit CLI 路由返回 69 后未能使用；browser-skill 的前台 daemon 在受管会话中启动，验收 session 已停止。

证据：`api-governance-20261026/desktop.png`、`mobile.png`、`filtered.png`、`live-verification.json`、`backup.json`、`source-sha256.json`。

## Checker 结论与边界

代码复读覆盖工作区隔离、CSRF、清理截止边界、CSV 注入、密钥明文去向、过期与停用状态、原子配额和迁移幂等性；没有发现本轮阻塞项。复读发现 CSV 前导空白绕过风险，已修复并将真实导出回归改为前导 Tab 的公式名称。

- 日志为 best-effort 写入，故不是计费或不可篡改审计账本；24h 统计从保留日志计算，清理后会变化。
- 日志批量删除不等于 PostgreSQL 文件立刻缩小；磁盘空间回收依赖数据库 vacuum / autovacuum。
- 保留策略由维护服务执行，页面展示最近巡检便于发现未运行；大量积压需要多轮处理。
- 匿名请求是既有共享基础设施日志，管理员仍可查询，工作区不能手动删除；若未来引入严格多租户隔离，应改为平台运维专有视图。
- 沿用既有固定小时配额和 304 补偿，以及配额 commit 失败时的 fail-open 策略；没有声称提供秒级突发保护、IP 白名单、WAF、Redis 分布式日配额或不可篡改归档。
- 没有人工发送邮件 / Webhook 测试通知；没有创建提交或远端发布。
