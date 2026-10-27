# 系统架构

按 2026-10-27 当前源码整理。部署步骤见[部署手册](DEPLOYMENT.md)，历史验收见 [VALIDATION.md](../VALIDATION.md)。来源生命周期由 `app/source_registry.py` 统一定义。

## 1. 架构目标

- 前台请求不执行慢速采集、Excel 解析或版本解析。
- 每类任务可独立扩容。
- Windows 专属任务不会被 Linux Worker 领取。
- Worker 中断后任务可恢复。
- 重复消息不会产生重复更新事件或重复通知。
- 每个版本结论都能回到原始观察和来源地址。

## 2. 组件

### Migration Service

在 API 和 Worker 启动前执行一次 Alembic 升级。PostgreSQL 运行时服务只做连接检查，不并发执行 `create_all`。

### API

负责认证、权限、软件库 CRUD、文件上传、异步任务创建、查询和前端资源。API 不直接执行长任务。

### PostgreSQL

业务和任务的权威状态存储：

- 软件目录与商店条目；
- 自定义软件库；
- 导入批次；
- 任务状态；
- 监控检查、版本观察和更新事件；
- 通知 Outbox；
- 用户、工作区、密钥和审计；
- 服务实例心跳。

### NATS JetStream

任务传输层。任务先写 PostgreSQL，再由 Dispatcher 发布到 JetStream。消费者使用显式 ACK、Pull Consumer、`MaxAckPending` 和租约心跳。

任务主题：

```text
radar.task.import
radar.task.bulk
radar.task.monitor.default
radar.task.monitor.windows
radar.task.search.default
radar.task.search.windows
radar.task.artifact.default
radar.task.artifact.windows
```

`auto` 与 `winget` 的监控、搜索均由 `app/routing.py` 路由到 Windows lane；明确的其他来源走 default lane。Windows Worker 同时消费监控、搜索、制品三类任务。默认 Compose 不包含该节点。

### Dispatcher

使用 `FOR UPDATE SKIP LOCKED` 批量领取到期任务，发布后标记为 `dispatched`。每次实际投递使用不同消息幂等 ID，避免重试消息被 JetStream 去重窗口吞掉。

### Workers

- Import Worker：流式读取 Excel/CSV，分块写库。
- Bulk Worker：分批编排全库检查。
- Resolver Worker：HTTP/GitHub/Appcast/JSON/HTML/目录解析。
- Search Worker：名称搜索和证据融合。
- Windows Worker：WinGet 解析和搜索。
- Artifact Worker：通用制品哈希/静态元数据；Windows 制品任务由 Windows Worker 完成签名与资源信息验证，不执行安装包。
- Source Health Worker：来源状态探测、冷却与恢复。
- Heat Worker：软件热度分析。
- Report Worker：邮件报表调度与生成，独立于通知 Outbox 发送循环。
- Notifier：Outbox 通知发送。
- Maintenance Worker：恢复过期租约、清理历史任务和导入文件。

### Schedulers

- Monitor Scheduler：领取到期自定义软件，并创建检查任务。
- Collector Scheduler：执行腾讯、360、联想目录发现；微软采集器代码保留，但 retired 来源不会被调度。

## 3. 任务状态机

```text
queued → dispatched → running → succeeded
   │          │           │
   └──────── retry ◄───────┘
                          └→ failed
queued/dispatched/retry → canceled
```

关键保障：

- `dedupe_key` 唯一约束；
- 数据库任务租约；
- JetStream `in_progress` 心跳；
- 软件条目检查租约；
- 维护进程恢复超时的 `dispatched/running`；
- 更新事件和通知 Outbox 幂等约束。

## 4. 软件监控流程

```text
到期软件
  ↓
Monitor Scheduler 创建任务
  ↓
按 source_type 路由 default/windows
  ↓
解析多个候选来源
  ↓
版本归一化 + 身份评分 + 证据融合
  ↓
保存 MonitoringCheck 和 VersionObservation
  ↓
首次建立基线 / 检测到更高版本
  ↓
MonitorEvent + NotificationOutbox
```

## 5. Excel 导入流程

```text
浏览器上传
  ↓
校验扩展名和文件大小
  ↓
写入 data/imports + SHA-256
  ↓
创建 ImportBatch 和 library.import 任务
  ↓
Import Worker 只读流式解析
  ↓
1000 行一批预取已有条目并批量写入
  ↓
需要检查的条目 next_check_at 设为到期
  ↓
Monitor Scheduler 分批创建检查任务
```

该设计避免导入 Worker 为每一行同步创建消息，也避免 API 请求超时。

## 6. 名称搜索流程

1. 创建 `SearchRequest` 和异步任务。
2. 优先查询已采集目录。
3. 根据明确来源调用相应解析器。
4. `auto` 搜索可使用 GitHub Repository Search 生成候选。
5. 候选仓库的来源可信度低于明确配置的官方仓库。
6. 保存诊断、全部观察和最终融合结果。
7. 用户可一键把搜索结果加入监控库。

## 7. 高并发策略

- API 使用多个 Uvicorn Worker。
- 数据库连接池可配置。
- Pull Consumers 共享 durable，可横向扩容。
- 每个 Worker 有有界并发和 `MaxAckPending`。
- `SKIP LOCKED` 避免多个 Dispatcher/Scheduler 互相等待。
- 导入分块提交和预取现有行，避免 N+1 查询。
- 全库检查采用后台编排和批量创建。
- 统计接口使用数据库聚合。
- Windows 任务独立通道，避免平台错配。
- HTTP 客户端使用连接池、超时、最大响应大小和重试。

## 8. 一致性模型

本项目选择“至少一次投递 + 业务幂等”，而不是假设网络和 Worker 能提供绝对只执行一次：

- JetStream 可以重新投递未 ACK 消息；
- 任务表、业务事件和 Outbox 通过唯一键去重；
- 更新动作在数据库事务内完成；
- 消息 ACK 在数据库状态提交之后执行。

## 9. 可观测性

- `/api/v1/health` 和 `/api/v1/ready`；
- `/metrics` Prometheus 指标；
- 请求 ID 和 Server-Timing；
- 任务状态、错误、尝试次数和执行时间；
- 服务实例心跳；
- 来源采集运行历史；
- 通知状态和死信；
- 审计日志；
- 运行监控 API 聚合 PostgreSQL、NATS、任务、通知、来源和服务心跳；
- 管理后台展示运行趋势、积压、P95、慢消费者和综合告警。

运行监控 API 只从服务端访问 NATS 8222 端口，浏览器不会直接连接无认证的 NATS 监控端点。数据库任务表仍是队列状态权威来源，NATS 监控主要用于消息总线自身健康和流量诊断。

## 10. 来源健康与冷却协调

`source-health-worker` 负责主动业务探测；实际目录采集在发送网络请求前必须通过共享健康门禁。

```text
Collector Scheduler / Manual Crawl
              │
              ▼
       Source Health Gate
       │              │
 allowed          cooldown/blocked
       │              │
       ▼              └── 延迟任务，不发网络请求
  Collector
       │
       ├── success ──► Health Sample + 渐进恢复
       └── failure ──► 分类错误 + 熔断/冷却
```

健康状态、探测租约、当前 RPM、并发和冷却截止时间统一保存在 PostgreSQL。半开状态使用探测预算，防止多个 Worker 在冷却结束时同时恢复流量。

采集器返回结构化错误：`rate_limit`、`blocked`、`server_error`、`timeout`、`parser`、`robots`。429 优先使用 `Retry-After`；所有退避均有上限与随机抖动。

## 11. V6 质量门禁与制品验证

版本解析不会直接把任何“更高版本”写成正式状态。证据融合后进入 `update-risk-v1.0`：

```text
VersionObservation
  ↓ 版本/身份/来源/共识融合
Risk Assessment
  ├── 低风险 → 更新当前版本 → MonitorEvent → Outbox
  └── 高风险 → UpdateReviewCase → 管理员复核
                                  ├── approve → MonitorEvent → Outbox
                                  ├── reject
                                  └── ignore
```

风险理由和分值持久化，复核决定进入审计日志。新复核案件可产生 `review_pending` 通知；通知链接可直接打开对应复核记录。

制品验证独立于版本解析：

```text
quality API
  ↓ artifact.verify task
radar.task.artifact.default / radar.task.artifact.windows
  ↓
Artifact Worker / Windows Worker
  ↓
安全下载 → SHA-256 → Authenticode/VersionInfo → ArtifactVerification
```

通用 Worker 负责哈希和 HTTP 元数据；Windows Worker 额外读取 Authenticode。任何节点都不会执行安装包。

## 12. 跨容器 Prometheus 指标

进程内 Counter 只代表单个容器。V6 的 `/metrics` 除标准进程指标外，还从 PostgreSQL 生成低基数、权威状态快照：

- `radar_db_task_records`；
- `radar_db_review_cases`；
- `radar_db_artifact_verifications`；
- `radar_db_notification_outbox`；
- `radar_db_service_instances`；
- `radar_db_source_health_score`；
- `radar_db_source_cooldown_remaining_seconds`。

指标不包含 workspace ID、任务 ID、URL 或软件名，避免高基数标签。数据库快照失败会输出 `radar_db_snapshot_success 0`，且不会把连接串或错误正文暴露到指标中。
