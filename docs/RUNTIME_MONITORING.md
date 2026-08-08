# 运行监控面板

V5 新增独立的“运行监控”后台页面，用于汇总应用服务、任务系统、通知、来源、数据库和 NATS JetStream 的实时状态。

## 1. 监控范围

### 服务实例

每个 API、调度器和 Worker 定期写入 `service_heartbeats`：

- 服务名称和任务通道；
- 主机名与进程 ID；
- 启动时间；
- 最后心跳；
- Worker 并发、durable 等元数据；
- 健康和过期状态。

默认超过 `SERVICE_HEARTBEAT_STALE_SECONDS` 未更新即视为过期。

### 任务系统

面板按数据库权威任务状态统计：

- queued、dispatched、running、retry、succeeded、failed；
- 当前积压总数；
- 最老积压时间；
- 过期任务租约；
- 窗口内成功率；
- 执行时长 P50、P95 和最大值；
- 按 NATS Subject 聚合的通道积压。

数据库仍是任务状态的权威来源，因此即使 NATS 暂时不可访问，积压任务仍可被审计。

### NATS JetStream

API 只从容器内部访问 NATS 监控端点：

```text
/healthz
/varz
/jsz
```

展示连接数、订阅数、输入/输出消息和字节数、慢消费者、JetStream stream/consumer/message 数量、内存和磁盘占用。

`NATS_MONITOR_URL` 默认：

- Docker：`http://nats:8222`
- 本机或 Windows：`http://127.0.0.1:8222`

NATS 监控 HTTP 端点没有应用级认证，必须只暴露在 localhost、容器私网或受防火墙保护的运维网络中。

### PostgreSQL

PostgreSQL 模式读取：

- `pg_stat_database`；
- `pg_stat_activity`；
- 当前连接和等待；
- 事务提交、回滚和死锁；
- buffer cache 命中率；
- SQLAlchemy 连接池使用情况；
- 简单查询延迟。

SQLite 开发模式展示连接延迟、页数、页大小和估算文件体积。

### 通知投递

- 启用渠道数；
- pending、sending、retry、sent、dead；
- 窗口内投递成功率；
- 最老待发送时间；
- 渠道最近测试结果。

### 来源状态

- 来源健康状态；
- 健康分；
- 最近 HTTP 状态和延迟；
- 最近成功；
- 冷却或阻断原因。

完整探测和冷却时间线仍在“来源健康中心”中查看。

## 2. 自动刷新

后台支持：

- 手工刷新；
- 15 秒；
- 30 秒；
- 60 秒；
- 关闭自动刷新。

离开监控页面后会停止页面专属刷新计时器，避免产生无意义的后台请求。

## 3. 时间窗口

可选择：

- 最近 6 小时；
- 最近 24 小时；
- 最近 3 天；
- 最近 7 天。

时间序列自动选择 10 分钟、30 分钟、1 小时或 3 小时桶。

## 4. 综合告警

当前内置规则：

- 核心服务没有健康实例；
- 存在过期实例；
- 任务严重积压；
- 最老任务等待过久；
- 运行任务租约过期；
- 任务成功率下降；
- 通知死信或长时间延迟；
- 来源降级、冷却或阻断；
- 数据库不可用、缓存命中率低或等待连接过多；
- NATS 不可用或存在慢消费者。

告警分为 `critical` 和 `warning`。面板只提供运营告警，不会自动执行危险修复操作。

## 5. API

```http
GET /api/v1/system/monitoring/summary?hours=24
GET /api/v1/system/monitoring/timeline?hours=24&bucket_minutes=30
```

只有 Owner 和 Admin 可访问。

## 6. 诊断导出

页面“复制诊断信息”会复制经过筛选的 JSON：

- 不包含登录密码；
- 不包含 API Key；
- 不包含通知渠道密钥；
- 包含主机名、服务实例、告警、任务和基础设施状态。

发送给第三方支持前仍应检查主机名和内部拓扑是否需要脱敏。

## 7. 生产建议

- 不要将 NATS 8222 暴露到公网；
- 对 `/api/v1/system/monitoring/*` 保持管理员权限；
- 大规模部署应使用 Prometheus 长期存储指标，后台面板用于即时运营；
- 日志和分布式 Trace 可在后续接入 OpenTelemetry Collector；
- 任务通道持续积压时应扩容对应 Worker，而不是盲目提高全部并发。

## V6 质量指标

统一运行监控新增质量摘要与告警：

- pending 复核总数；
- high/critical 待复核数；
- 最老待复核时间；
- 制品 queued/downloading/verified/failed；
- 监控窗口内制品失败；
- artifact-worker 心跳。

Prometheus 采用数据库权威指标，而不是假定不同容器内的进程 Counter 能自动汇总。
