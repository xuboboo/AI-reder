# 来源冷却、熔断与可用性监控

当前来源生命周期和验收结果见 [AUDIT_20261011.md](AUDIT_20261011.md)。

## 1. 目标

来源健康模块用于保护腾讯、360、联想三个 active 目录来源。微软应用商店已 retired；其历史 `source_states`、事件和样本可保留，但不再初始化、展示、探测、告警或发送通知。WinGet 属于版本解析来源，不属于这三个商店目录的实时来源状态。

它提供：

- 按来源共享的全局状态；
- 429 `Retry-After` 解析；
- 403、验证码、robots 禁止识别；
- 5xx、超时、解析失败阈值熔断；
- 冷却、半开探测和渐进恢复；
- 网络与业务解析探测；
- 后台健康评分、历史样本和状态时间线；
- 管理员冷却、暂停、维护、半开、恢复和策略调整；
- 来源状态变化通知；
- Prometheus 指标和告警规则。

## 2. 状态机

```text
UNKNOWN → HEALTHY
HEALTHY → DEGRADED → COOLDOWN → HALF_OPEN → DEGRADED → HEALTHY
                       │
                       └────────再次失败──────────────┘
403 / CAPTCHA / robots denied → BLOCKED
管理员操作 → DISABLED / MAINTENANCE
```

- `HEALTHY`：正常流量。
- `DEGRADED`：降低访问速率和并发。
- `COOLDOWN`：正常采集暂停，任务延迟到冷却结束。
- `HALF_OPEN`：只允许有限探测请求。
- `BLOCKED`：检测到明确拒绝，正常采集停止，只保留低频健康探测。
- `DISABLED`：管理员停用。
- `MAINTENANCE`：管理员维护。

状态保存在 PostgreSQL 的 `source_states`，所有 API、Scheduler 和 Worker 共享，因此不会出现单个 Worker 自己冷却、其他实例继续访问的情况。

## 3. 默认冷却策略

| 异常 | 默认行为 |
|---|---|
| HTTP 429 | 优先遵循 `Retry-After`；否则从 30 分钟开始指数退避 |
| HTTP 403 / CAPTCHA | 进入 `BLOCKED`，默认冷却 24 小时并低频探测 |
| HTTP 5xx | 达到失败阈值后从 5 分钟开始指数退避 |
| 超时/网络错误 | 达到失败阈值后从 1 分钟开始指数退避 |
| 业务解析为空 | 达到失败阈值后从 10 分钟开始指数退避 |
| robots.txt 禁止 | 进入 `BLOCKED`，不继续采集该路径 |

所有冷却均加入随机抖动，并受 `SOURCE_HEALTH_MAX_COOLDOWN_SECONDS` 上限约束。

## 4. 渐进恢复

冷却结束后不会直接恢复全流量：

1. `HALF_OPEN`：约 10% 速率，并发限制为 1；
2. 连续成功达到阈值后进入 `DEGRADED`：约 30%；
3. 后续成功逐步提升到 60%；
4. 再次达到连续成功阈值后恢复 100%。

恢复比例由：

```dotenv
SOURCE_HEALTH_RECOVERY_RATIOS=[0.10,0.30,0.60,1.0]
```

控制。

## 5. 后台健康中心

进入左侧“来源健康”页面可查看：

- 当前状态和健康分；
- 冷却倒计时与原因；
- 最后成功/失败/探测时间；
- 当前 RPM 与并发；
- 24 小时成功率；
- P50/P95 响应时间；
- 429、403、5xx 和解析失败次数；
- 最近可用性样本；
- 状态迁移时间线；
- 来源采集历史。

管理员可执行：

- 立即业务探测；
- 手动进入冷却；
- 强制半开探测；
- 启用、停用、维护；
- 修改 RPM、并发、失败阈值、恢复阈值和最大冷却；
- 查看失败证据并重新执行采集。

## 6. API

```http
GET  /api/v1/source-states
GET  /api/v1/source-health/{source}/summary?hours=24
GET  /api/v1/source-health/{source}/samples
GET  /api/v1/source-health/{source}/events
POST /api/v1/source-health/{source}/probe
POST /api/v1/source-health/{source}/cooldown
POST /api/v1/source-health/{source}/half-open
POST /api/v1/source-health/{source}/mode/{mode}
PATCH /api/v1/source-health/{source}/policy
```

`source` 当前支持 `tencent`、`qihoo360` 和 `lenovo`。

## 7. Prometheus 指标

```text
radar_source_probes_total
radar_source_health_score
radar_source_cooldown_remaining_seconds
radar_source_http_errors_total
```

启用：

```bash
docker compose --profile observability up -d
```

项目附带 `deploy/source-health-alerts.yml`，包含来源低健康分、长时间冷却和高频 HTTP 错误告警。

## 8. 合规边界

本模块用于减少请求、自动暂停和合规恢复，不包含住宅代理轮换、验证码破解、浏览器指纹伪装或在明确封禁后自动切换 IP 继续访问。

遇到明确封禁时应降低或停止访问、保留证据，并优先申请官方 API、白名单或数据合作。
