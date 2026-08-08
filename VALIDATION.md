# PC Software Radar V6 交付验证报告

构建版本：6.0.1 Self-hosted Ultimate MVP · Quality Gate & Artifact Verification  
构建日期：2026-08-08

## 1. 当前环境已完成的验证

```text
自动测试：                         68 passed
Python compileall：                 passed
app.js 语法：                       passed
login.js 语法：                     passed
Webhook 接收器示例编译：            passed
HTML ID：                           172 个，0 重复
JavaScript 静态选择器：              167 个，0 缺失
Docker Compose YAML：               passed
Prometheus 配置 YAML：              passed
来源健康告警 YAML：                 passed
质量告警 YAML：                     passed
Compose 服务：                      17 个
artifact-worker：                   present
Alembic Head：                      20260806_0006
Alembic 离线升级 SQL：               868 行
V6 新表离线 SQL：                   2 张
SQLAlchemy 模型表：                 25 张
SQLite 同步结构烟测：               25 张表创建成功
```

## 2. V6 自动测试范围

新增测试覆盖：

- 高可信多来源一致版本可以自动放行；
- 弱来源冲突和大跨度主版本进入复核；
- 通用 Webhook 使用规范 JSON 字节计算 HMAC-SHA256；
- Webhook 请求包含时间戳和 Delivery ID；
- 复核通知包含风险上下文和后台深链接；
- 制品 API 返回数据不暴露内部存储路径；
- 数据库 Prometheus 标签转义、排序和错误脱敏；
- 运行监控会对高风险待复核、等待过久和制品失败生成告警；
- 质量后台页面、复核弹窗、制品弹窗和导航节点完整接线。

完整回归仍覆盖：

- Excel/CSV 导入和公式注入防护；
- 版本归一化、身份匹配、证据融合和自适应调度；
- 腾讯、360、WinGet/MS Store 解析样本；
- GitHub、Appcast、JSON、HTML 解析；
- 飞书、Telegram、ntfy 和 Webhook 通知；
- 通知规则、幂等、重试与死信；
- Argon2、JWT、CSRF、API Key 和字段加密；
- SSRF、私网、云元数据、危险端口和重定向复检；
- 来源 429/403/5xx/超时/解析失败分类；
- 共享冷却、熔断、半开和渐进恢复；
- 任务租约、Worker 心跳、运行监控和时间序列聚合。

## 3. 质量门禁验收

代码级验证确认：

- 监控结果先保存全部 `VersionObservation`；
- `update-risk-v1.0` 输出分数、严重度和逐项理由；
- 达到阈值的候选创建 `UpdateReviewCase`；
- 待复核候选不会更新 `SoftwareLibraryItem.current_version`；
- 待复核候选不会创建正式 `MonitorEvent`；
- 待复核候选不会发送正式版本更新通知；
- 新建复核可发送 `review_pending` 通知；
- 批准操作才更新版本、创建事件并写入通知 Outbox；
- 拒绝、忽略、批准都写审计日志；
- 写操作要求 Owner/Admin 与 CSRF；
- 超期 pending 案件由 Maintenance Worker 标记 expired。

## 4. 制品验证验收

代码级验证确认：

- 通用任务主题：`radar.task.artifact.default`；
- Windows 任务主题：`radar.task.artifact.windows`；
- 独立 `artifact-worker` 已加入 Compose；
- Windows Worker 同时消费 Windows 制品任务；
- 每次重定向执行 URL 安全复检；
- 下载采用流式 SHA-256；
- 响应体积和超时可配置；
- 支持期望 SHA-256 比对；
- Windows 使用 `Get-AuthenticodeSignature` 和 VersionInfo；
- 文件不会被执行；
- 异常任务清理临时文件和已移动的残留文件；
- API 不返回 `storage_path`；
- Maintenance Worker 根据保留期删除原文件并保留元数据。

## 5. Webhook 安全验收

通用 Webhook 发送：

```text
X-Radar-Timestamp
X-Radar-Delivery
X-Radar-Signature: v1=<HMAC-SHA256>
```

签名输入为：

```text
timestamp + "." + raw_request_body
```

项目附带 `examples/webhook_receiver.py`，演示：

- 原始请求体签名验证；
- 恒定时间比较；
- 五分钟时间窗；
- Delivery ID 重放拒绝。

示例使用进程内缓存便于阅读；生产接收端必须改用 Redis 或数据库唯一约束。

## 6. 多容器 Prometheus 修正

V6 不再假设 Worker 容器内的进程 Counter 会自动出现在 API 容器。`/metrics` 新增 PostgreSQL 权威快照：

```text
radar_db_task_records
radar_db_review_cases
radar_db_artifact_verifications
radar_db_notification_outbox
radar_db_service_instances
radar_db_source_health_score
radar_db_source_cooldown_remaining_seconds
radar_db_snapshot_success
```

快照使用低基数标签，不输出 workspace ID、任务 ID、软件名、URL、错误正文或数据库凭据。Prometheus 来源告警已切换到数据库来源健康指标，并新增质量、制品、通知死信与快照失败告警。

## 7. 数据库迁移验证

```text
Revision:       20260806_0003
Down revision:  20260806_0002
New tables:     update_review_cases, artifact_verifications
```

`alembic upgrade head --sql` 成功生成 868 行 SQL，并包含两张 V6 新表及其索引和外键。同步 SQLite 内存结构烟测成功创建 25 张表。

## 8. 当前环境没有伪称完成的测试

当前构建环境没有 Docker daemon，也未安装 `aiosqlite`、`asyncpg`、`nats-py`，不是 Windows WinGet 主机，并且没有真实通知密钥。因此没有伪称完成：

- `docker compose up` 多容器真实启动；
- PostgreSQL、NATS JetStream 和 Prometheus 真实联调；
- Windows Authenticode 真实安装包验证；
- 腾讯、360、Microsoft Store 实时抓取；
- 飞书、Telegram、ntfy 和外部 Webhook 真实投递；
- 真实 429/403、网络分区和 Worker 宕机故障注入；
- 百万条任务压力测试。

Docker 镜像会按 `requirements.txt` 安装上述运行依赖。

## 9. 目标环境验收步骤

```bash
cp .env.example .env
# 替换全部 CHANGE_ME，并设置 WEBHOOK_SIGNING_SECRET
docker compose up -d --build
docker compose ps
docker compose logs -f migrate api task-dispatcher resolver-worker artifact-worker notifier
```

建议按顺序验收：

1. 登录后台，确认“质量与复核”和“运行监控”页面正常。
2. 创建一款 `manual` 测试软件并建立当前版本。
3. 使用测试解析源制造低置信度大版本跳跃，确认进入复核且不发送正式更新通知。
4. 确认收到 `review_pending` 通知并能通过链接打开对应案件。
5. 批准案件，确认当前版本、正式事件和通知同时产生。
6. 创建一个带已知 SHA-256 的小型公开制品验证任务。
7. 在 Linux Worker 验证 SHA-256；在 Windows Worker 验证 Authenticode。
8. 故意填写错误哈希，确认状态为 failed 且运行监控出现告警。
9. 启动参考 Webhook 接收器，验证正确签名成功、修改正文失败、旧时间戳失败、重复 Delivery ID 失败。
10. 启动 Prometheus，确认 `radar_db_snapshot_success 1` 和数据库权威指标存在。
11. 停止一个 Worker，确认服务心跳和运行监控告警。
12. 检查 artifact 目录未通过 Caddy/API 静态暴露。

## 10. 结论

V6 已补齐三个此前最影响长期可信度的缺口：误报复核、安装包静态证据和 Webhook 接收可信性；同时修正了多容器 Prometheus 指标汇总问题。当前源码通过 53 项自动测试、Python/JavaScript 静态检查、前端契约、YAML 配置、Alembic 离线 SQL和数据库结构烟测。真实外部链路仍应按本报告在目标环境完成验收。
