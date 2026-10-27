# 运维手册

## 1. 服务清单

```bash
docker compose ps
```

正常应看到：

```text
db
nats
migrate（完成后退出）
api
task-dispatcher
import-worker
bulk-worker
resolver-worker
search-worker
monitor-scheduler
source-health-worker
collector-scheduler
notifier
maintenance-worker
```

Windows Worker 在外部主机运行，不在默认 Compose 中。

## 2. 常用日志

```bash
docker compose logs -f api
docker compose logs -f task-dispatcher resolver-worker search-worker
docker compose logs -f import-worker bulk-worker
docker compose logs -f monitor-scheduler source-health-worker collector-scheduler
docker compose logs -f notifier maintenance-worker
```

后台“系统设置”可查看每个服务实例的最后心跳。

## 3. 扩容

```bash
docker compose up -d --scale resolver-worker=4
docker compose up -d --scale search-worker=3
docker compose up -d --scale import-worker=2
```

建议先观察：

- PostgreSQL 活跃连接；
- NATS `MaxAckPending`；
- 任务队列深度；
- 外部来源限流；
- CPU、内存和网络。

并发越高不代表越快，官网和 GitHub API 可能成为约束。

## 4. 备份

### PostgreSQL

```bash
docker compose exec -T db pg_dump -U "$POSTGRES_USER" "$POSTGRES_DB" \
  | gzip > radar-$(date +%F-%H%M).sql.gz
```

恢复前先停 API 和 Worker：

```bash
docker compose stop api task-dispatcher import-worker bulk-worker resolver-worker search-worker monitor-scheduler source-health-worker collector-scheduler notifier maintenance-worker
```

### 证据和导入目录

```bash
docker run --rm -v pc-software-radar_snapshots:/data -v "$PWD":/backup alpine \
  tar czf /backup/snapshots-$(date +%F-%H%M).tar.gz -C /data .
```

导入源文件默认会定期清理；是否备份取决于你的审计要求。

### NATS

NATS 只是任务传输层，PostgreSQL 是权威状态。仍建议备份 `nats_data`，但灾难恢复优先恢复 PostgreSQL，然后由维护进程和 Dispatcher 恢复待执行任务。

## 5. 数据库迁移

```bash
docker compose exec api alembic current
docker compose exec api alembic upgrade head
```

升级前先做数据库备份。

## 6. 任务故障处理

### 大量 `retry`

检查：

1. 外部来源是否限流或不可达；
2. `GITHUB_TOKEN` 是否配置；
3. Windows Worker 是否在线；
4. NATS 和 PostgreSQL 是否连通；
5. `last_error` 是否为解析结构变化。

### `dispatched` 长时间不动

Maintenance Worker 会在 `TASK_DISPATCH_TIMEOUT_SECONDS` 后恢复。检查 Dispatcher、对应 Worker 主题和服务心跳。

### `running` 长时间不动

任务执行期间会更新数据库租约并向 JetStream 发送 `in_progress`。超过租约仍未更新时，Maintenance Worker 会重新排队。

### 通知进入 `dead`

修复渠道配置后，在通知中心点击重试。常见原因：Webhook 失效、Token 错误、目标群权限变化或网络出口限制。

## 7. Excel 导入故障

- 文件必须是 `.xlsx/.xlsm/.csv`。
- 至少有“软件名称”列。
- 查看导入中心的行号和错误明细。
- 大文件确认 `IMPORT_MAX_BYTES` 和 `IMPORT_MAX_ROWS`。
- 导入积压时增加 Import Worker，但不要超过磁盘和数据库能力。

## 8. Windows Worker

Windows 主机必须：

- 安装 Python 3.12；
- 安装 App Installer/WinGet；
- 能访问共享 PostgreSQL 和 NATS；
- 使用与主服务一致的代码版本；
- 系统时间同步。

NATS 连接只放在受控内网。系统设置中应看到：

```text
monitor-windows-worker
search-windows-worker
```

## 9. Prometheus

```bash
docker compose --profile observability up -d prometheus
```

默认地址：

```text
http://127.0.0.1:9090
```

建议告警：

- API 5xx 比例；
- API P95 延迟；
- 失败/重试任务持续增长；
- 通知死信；
- 来源连续失败；
- 服务心跳超过 45 秒；
- PostgreSQL 连接池耗尽；
- NATS 存储空间不足。

## 10. 升级

1. 备份 PostgreSQL 和证据。
2. 阅读 `docs/CHANGELOG.md`。
3. 拉取/解压新版本。
4. 保留 `.env` 和持久卷。
5. 执行 `docker compose build`。
6. 执行迁移。
7. 分批重启服务。
8. 查看服务心跳、任务中心和通知测试。

## 11. 来源冷却与封禁处理

后台进入“来源健康”查看状态、冷却倒计时、最近样本和状态时间线。

### 429 / COOLDOWN

- 不要重复点击采集或切换代理继续访问。
- 检查 `Retry-After`、当前 RPM、并发和冷却原因。
- 等待系统进入半开探测；确有必要时管理员可延长冷却。
- 冷却期间任务会延迟，不会作为普通失败无限重试。

### 403 / BLOCKED

- 查看最近响应证据，确认是否为验证码、Access Denied 或 robots 禁止。
- 保持阻断，联系来源申请 API、白名单或数据合作。
- 只有在确认允许访问后，使用“半开探测”，不要直接恢复满流量。

### 解析失败

HTTP 200 但业务探测失败通常代表页面结构变化、登录页或挑战页。先保存样本并修复解析器，避免简单提高重试次数。

### 手工操作 API

参考 `docs/API_EXAMPLES.md` 的来源健康章节。所有写操作需要管理员权限和 CSRF Token。

### Prometheus

启用 observability profile 后，项目加载 `deploy/source-health-alerts.yml`。告警触发后应结合后台状态、来源样本和采集运行记录排查。

## 运行监控面板

后台“运行监控”用于日常值守：

1. 先看综合状态和活动告警；
2. 服务缺失时查看 `docker compose ps` 与对应日志；
3. 任务积压时按 Subject 找到需要扩容的 Worker；
4. NATS 异常时检查 `nats` 容器和 8222 内部监控；
5. 数据库等待或缓存异常时检查 `pg_stat_activity`、锁和慢查询；
6. 通知死信时测试渠道后在通知页面重试；
7. 来源冷却时进入“来源健康中心”查看证据和状态时间线。

NATS 监控端点无应用级认证。保持 `NATS_MONITOR_BIND_ADDRESS=127.0.0.1`，不要将 8222 暴露到公网。

## V6 质量与制品运维

### 复核队列

- 每日检查“质量与复核”中的 pending/high/critical 数量。
- 建议为高风险案件设置内部处理时限；默认 30 天未处理自动过期。
- 不要为了减少待办而直接关闭质量门禁，应先分析主要风险原因并调整来源身份或阈值。
- 复核批准会生成正式更新事件，拒绝和忽略不会改写当前版本。

### 制品目录

`ARTIFACT_DIR` 应使用独立持久卷，并设置磁盘告警。默认单文件上限 512 MiB、保留 14 天。维护 Worker 删除到期原文件，但保留哈希、签名结果和审计信息。

推荐：

```dotenv
ARTIFACT_MAX_BYTES=536870912
ARTIFACT_RETENTION_DAYS=14
ARTIFACT_WORKER_CONCURRENCY=2
```

- Linux 节点适合批量哈希验证。
- Windows 节点用于 Authenticode 和版本资源复验。
- 不要将 artifact 目录作为公开静态目录挂载。
- 定期检查 `failed`，区分哈希不一致、URL 失效、体积超限、SSRF 拦截和签名验证错误。

### Webhook 密钥

- 每个接收方使用独立 `signing_secret`。
- 接收端允许的时钟偏差建议不超过 5 分钟。
- Delivery ID 应写入 Redis/数据库唯一键，不能只保存在进程内存。
- 轮换时先让接收端同时接受新旧密钥，再更新发送端。

### Prometheus

V6 的关键告警规则位于：

```text
deploy/source-health-alerts.yml
deploy/quality-alerts.yml
```

数据库快照指标是跨容器任务、复核、制品、通知和来源状态的权威指标。若 `radar_db_snapshot_success` 为 0，先检查 API 到 PostgreSQL 的连接与迁移状态。

## 内存与上线验收

2026-10-27 的启动开销、采集峰值、名单匹配优化及跨平台验收步骤见 [内存优化记录](MEMORY_OPTIMIZATION_20261027.md)。长测完成前不视为已批准部署；服务连接池覆盖默认留空。
