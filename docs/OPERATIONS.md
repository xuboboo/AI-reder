# 运维手册

按 2026-10-27 当前仓库维护。首次安装见[部署手册](DEPLOYMENT.md)，域名与 HTTPS 见[公网部署](PUBLIC_DEPLOYMENT.md)。以下命令均在仓库根目录执行；Bash 与 PowerShell 示例已分别标注。实际业务操作应在维护窗口执行，历史测试记录不等于当前服务健康。

## 1. 服务清单

```bash
docker compose ps
```

正常应看到：

```text
db
nats
deployment-preflight（检查成功后退出）
migrate（完成后退出）
api
task-dispatcher
import-worker
bulk-worker
resolver-worker
search-worker
artifact-worker
monitor-scheduler
source-health-worker
collector-scheduler
heat-worker
notifier
report-worker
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

后台“运行监控”可查看每个服务实例的最后心跳。`docker compose ps -a` 同时显示一次性服务；预检和迁移退出码应为 0。

Windows 原生栈：

```powershell
Get-Content .\logs\api.err.log -Tail 100
Get-Content .\logs\collector_scheduler.err.log -Tail 100
Get-Content .\logs\windows_worker.err.log -Tail 100
.\.venv\Scripts\python.exe -m app.service_health
```

应用日志按服务分为 `.out.log` 和 `.err.log` 并由写入进程轮转。`logs/pids.json` 是辅助定位信息，不能仅凭旧 PID 判断进程归属；启停脚本会核对项目解释器与进程身份。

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

先建立备份目录。以下命令在容器内展开数据库身份，使用 custom 格式并通过 `docker compose cp` 复制二进制，避免宿主未设置 `POSTGRES_USER` 或 PowerShell 重定向破坏归档：

```bash
mkdir -p backups
docker compose exec -T db sh -ec 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc -f /tmp/radar.dump'
docker compose exec -T db pg_restore --list /tmp/radar.dump
docker compose cp db:/tmp/radar.dump ./backups/radar.dump
```

将 `radar.dump` 改为带时间戳的备份名并复制到独立存储；每条命令成功后再继续，记录大小、哈希、源码版本和 Alembic revision。`pg_restore --list` 只证明归档目录可读，不能替代恢复演练。

Windows 原生部署已有备份脚本：

```powershell
.\scripts\db_backup.ps1 -Destination .\data\backups -KeepCount 14
```

该脚本固定调用 `C:\Program Files\PostgreSQL\16\bin\pg_dump.exe`，从本项目 `.env` 解析连接；当前未把解析出的端口传给 pg_dump，因此仅适用于默认 5432（且没有其他 `PGPORT` 环境覆盖）的简单连接配置。自定义端口、不同安装目录或复杂连接串需先适配脚本。它会清理超出 `KeepCount` 的旧归档；不要在唯一备份副本上做未经验证的保留策略调整。

Maintenance Worker 只检查备份新鲜度并告警，不会自动运行这个备份脚本。需要另行配置备份计划任务，核对其运行身份、目录权限、目的磁盘和实际新文件。

### 一致性停写

普通 `pg_dump` 提供数据库事务快照；若要求数据库与证据、导入、制品文件严格一致，应先停止写入方再备份。以下 Bash 命令会中断服务，保留 `db`/`nats` 供备份使用：

```bash
docker compose stop api task-dispatcher import-worker bulk-worker resolver-worker search-worker artifact-worker monitor-scheduler source-health-worker collector-scheduler heat-worker notifier report-worker maintenance-worker
```

外部 Windows 节点也需停止。原生 Windows 停写前暂停看门狗，再运行项目停止脚本，见下文升级流程。

### 文件、密钥和消息

数据库之外还需备份 `.env`（加密保存）、快照、导入源文件、制品，以及按需保存的报表和退休来源归档。`FIELD_ENCRYPTION_KEY` 丢失会使数据库中的渠道密文无法解密；只备份数据库不够。

Compose 使用实际卷名，不应盲猜项目名前缀。以下 Bash 示例借助服务既有挂载导出三类文件，无需手写卷名；`backups` 必须先存在，若应用仍在写文件则不构成一致性快照：

```bash
docker compose run --rm --no-deps --user 0 -v "$(pwd)/backups:/backup" --entrypoint tar api -czf /backup/radar-files.tar.gz -C /app/data snapshots imports artifacts
```

原生路径从 `.env` 的 `SNAPSHOT_DIR`、`IMPORT_DIR`、`ARTIFACT_DIR`、`REPORT_DIR` 确认。默认 Compose 没有报表持久卷，长期保留邮件附件需要另配。导入和制品文件有保留期，备份策略不能假定它们永久存在。

### NATS

NATS 只是任务传输层，PostgreSQL 是权威状态。仍建议备份 `nats_data`，但灾难恢复优先恢复 PostgreSQL，然后由维护进程和 Dispatcher 恢复待执行任务。

对 `nats_data` 做离线卷备份前先停止 `nats`，备份后恢复启动。跨系统恢复若同时使用旧数据库和旧消息状态，必须重新核对租约、消费者和幂等记录；不要把不同时间点的快照直接当作一致备份。

### 隔离恢复演练

使用与生产备份兼容的 PostgreSQL 版本、独立容器及独立数据；不要向正在运行的业务库执行试恢复。先在本地创建不提交到 Git 的 `restore-db.env`，其中仅包含独立生成的 `POSTGRES_PASSWORD`，不能用业务 `.env` 代替。

下面命令使用全新且未被占用的容器名，无宿主端口、无网络、无生产卷；若同名容器已存在，换名而非删除未知实例：

```bash
docker run -d --name radar-restore-db --network none --env-file restore-db.env postgres:16-alpine
docker exec radar-restore-db pg_isready -U postgres
```

确认 ready 后再执行，失败即停止后续步骤：

```bash
docker cp ./backups/radar.dump radar-restore-db:/tmp/radar.dump
docker exec radar-restore-db createdb -U postgres radar_restore
docker exec radar-restore-db pg_restore -U postgres -d radar_restore --no-owner --no-privileges --exit-on-error /tmp/radar.dump
docker exec radar-restore-db psql -U postgres -d radar_restore -c 'SELECT version_num FROM alembic_version;'
```

比对预先记录的关键业务表数量、事件时间范围与归档可读性；在另建的隔离应用环境中验证账号、渠道解密与证据引用，禁用采集、通知、报表调度和真实外部投递。这个无网络容器示例只验证数据库恢复，不代表应用级演练完成。记录恢复耗时及缺失项，完成后停止演练容器并按演练资源清单清理。

正式恢复须额外恢复角色权限、原密钥和文件挂载，明确恢复时间点；`--no-owner --no-privileges` 仅为演练导入到独立角色方便，不是生产权限恢复方案。

## 5. 数据库迁移

```bash
docker compose exec api alembic current
docker compose exec api alembic upgrade head
```

升级前先做数据库备份。迁移只能由一个维护入口执行，不要在多台节点上同时运行。可先用 `alembic heads` 查看源码目标，再比较 `alembic current`；不要把旧报告中的 revision 硬编码为最新 head。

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
artifact-windows-worker
```

`auto` 与 `winget` 检查/搜索都使用 Windows 队列；仅重启 Linux resolver-worker 无法解决这类积压。专用节点还负责 Windows 制品签名验证。部署与网络步骤见[专用节点说明](DEPLOYMENT.md#5-windows-专用节点)。

## 9. Prometheus

先设置 `METRICS_ENABLED=true`、独立 `ADMIN_API_KEY`，在 `deploy/prometheus.yml` 配置相同 `authorization.credentials`；真实凭据不要提交。未设置 Key 时 `/metrics` 返回 404，缺失/错误 Bearer 返回 401。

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

## 10. 升级与回滚

1. 阅读变更记录和目标分支迁移，记录当前源码/镜像、依赖锁文件、Alembic revision、Compose 项目名和配置备份。
2. 在维护窗口停止写入进程和外部 Worker；备份 PostgreSQL、原密钥与文件，确认恢复演练可用。
3. 获取已选定的新版本，不覆盖 `.env`/数据卷；存在本地改动时先处理差异，不盲目 `git pull`。
4. 构建镜像，单独执行迁移；迁移失败立即停止，不让新旧 Worker 混跑。
5. 启动服务并核对健康、角色心跳、队列、检查任务、证据和通知。确认配置后再恢复外部节点。
6. 保存升级结果与失败处置记录。监控积压、数据库连接、错误率及来源冷却，不能只看网页能打开。

Docker 命令（前提：已按上一节停写和备份）：

```bash
docker compose build
docker compose run --rm --no-deps migrate
docker compose up -d
docker compose ps -a
docker compose exec -T api alembic current
```

启用 HTTPS/观测的部署在启动命令中保留原 profiles。迁移服务会在依赖启动时再次幂等检查 head；已经存在的 db/nats 应保持运行。修改环境变量后用 `up -d` 重建相关容器，`restart` 不会重新读取 env_file。

Windows 维护窗口先检查是否存在看门狗，若存在则暂停，避免停写期间自动拉起：

```powershell
Get-ScheduledTask -TaskName RadarWatchdog -ErrorAction SilentlyContinue
# 仅在上述任务存在且本次维护需要停写时执行：
Disable-ScheduledTask -TaskName RadarWatchdog
.\scripts\stop-windows.ps1 -PlanOnly
.\scripts\stop-windows.ps1
```

完成备份、源码和依赖更新后，`start-windows.ps1` 执行迁移、bootstrap 和应用重启；确认验收后恢复原本启用的看门狗。不要把原本禁用的任务误启用：

```powershell
.\scripts\start-windows.ps1
Invoke-RestMethod http://127.0.0.1:8000/soft/api/v1/ready
# 仅当维护前处于启用状态：
Enable-ScheduledTask -TaskName RadarWatchdog
```

当前 `register-watchdog.ps1` 创建的是当前用户交互会话任务，不保证用户未登录时运行。主机重启后的无人值守恢复需要单独验证计划任务运行身份、PostgreSQL、NATS、WinGet、隧道和目录权限。

回滚分两种：未迁移数据库且旧代码兼容时，可停写后恢复旧源码/镜像和配置；已发生不兼容迁移时，先停写，再恢复匹配的数据库、原密钥、文件与旧应用版本。不要默认执行 `alembic downgrade`，也不要用 `docker compose down -v` 回滚：后者会删除持久数据卷。恢复到备份时间点会丢失其后的写入，须明确恢复窗口并保留故障现场。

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
