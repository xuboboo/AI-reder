# 更新日志

## 未发布

- 新增开放数据 API `/api/v1/open`：只读目录查询（listings 详情/事件、全局事件流、归一软件实体、来源健康、meta），统一 `{total, limit, offset, items}` 分页 envelope 与机器可读错误码。
- API Key 新增权限域：`catalog:read` 只读 Key 只能调用开放数据接口，访问内部端点一律 403；`full`（含历史 NULL 行为不变）保持继承创建者。后台创建 API Key 时可选择权限。
- 开放数据接口按 Key 每小时限流（`OPEN_API_RATE_LIMIT_PER_HOUR`，默认 1200，0 不限），DB 共享计数，429 返回 `Retry-After`。
- 开放 OpenAPI schema `/openapi.json`（`API_DOCS_ENABLED=false` 可关闭；CDN 版 Swagger UI 因全局 CSP 保持关闭）；迁移 0018 新增 `api_keys.scopes` 与 `api_key_rate_windows`。

## 6.0.2 · 2026-10-11

- 统一来源注册表：腾讯、360、联想为 active，微软永久 retired；保留采集器、历史数据与工作簿归档。
- 默认目录、事件、采集运行、来源健康、报表、指标和目录版本解析排除微软；历史查询须显式 `include_retired=true`。
- 修复改密未持久化、成员重置未注销旧令牌、错误 Authorization 绕过 CSRF、工作区及 API Key scope/过期校验。
- 修复版本事件单日上限被历史合并提前删除事件绕过，以及元数据更新误删版本历史；显式覆盖跨日恢复。
- 修复 Compose 公共环境继承，增加 heat-worker 与凭据预检；NATS 固定双账号且拒绝消费账号发布任务/事件。
- 固定运行依赖并验证 Linux uvloop；镜像非 root 运行，只复制运行资产，递归排除缓存、秘密、数据库和工具。
- 统一发布版本，增加未知配置键诊断，分页限制 CSV 导出，收敛共享 UTC 时间工具。
- 增加真实 HTTP 认证、来源生命周期和部署回归；实际隔离验证 PostgreSQL 迁移与 NATS 权限。
- 重写当前审计和验证文档，保留旧报告并标明历史范围；增加文档一致性检查。

## 6.0.0 · 2026-08-06

- 新增可解释更新风险门禁和异常复核中心。
- 高风险候选在批准前不改写版本、不创建正式事件、不发送正式更新通知。
- 新增复核待办通知和通知深链接。
- 新增制品验证任务、SHA-256、体积/重定向/SSRF 限制。
- Windows Worker 新增 Authenticode、证书指纹和版本资源提取。
- 新增通用 Webhook HMAC-SHA256 签名、时间戳和 Delivery ID。
- 附带接收端签名和防重放参考实现。
- 新增数据库权威 Prometheus 指标，修复多容器进程指标无法自然汇总的问题。
- 新增质量、制品、通知死信和指标快照告警规则。
- 新增质量 API、后台页面、审计、维护清理和 artifact-worker。


## 5.0.0 · 2026-08-06

### 统一运行监控

- 新增独立运行监控后台页面。
- 服务实例健康、核心服务缺失和过期心跳。
- 任务积压、通道分布、最老等待、过期租约与 P50/P95。
- 通知投递成功率、延迟、重试和死信。
- NATS `/healthz`、`/varz`、`/jsz` 内部监控聚合。
- PostgreSQL `pg_stat_database`、`pg_stat_activity` 与连接池状态。
- 6 小时至 7 天任务、通知和来源探测时间序列。
- 可行动综合告警、自动刷新和安全诊断复制。
- 管理员专属监控 API 与前端契约测试。

## 4.0.0 · 2026-08-06

### 来源冷却与可用性

- PostgreSQL 共享来源状态机：健康、降级、冷却、半开、阻断、停用和维护。
- 429 `Retry-After`、403/验证码、5xx、超时、robots 和解析失败分类。
- 指数退避、随机抖动、冷却上限和渐进恢复。
- 独立 `source-health-worker` 业务探测与探测租约。
- 后台来源健康中心、健康分、冷却倒计时、历史样本和状态时间线。
- 管理员探测、冷却、半开、模式和访问策略 API。
- 来源状态变化通知、Prometheus 指标和告警规则。
- 冷却门禁接入真实目录采集链路。

## 3.0.0 · 2026-08-06

### 自定义软件库

- Excel/CSV 异步导入。
- 中英文列名和标准模板。
- 重复项更新、错误行明细、CSV 导出。
- 单个、全库、定时检查。
- 每软件间隔、优先级、通道和通知配置。

### 版本溯源

- GitHub Release、GitHub 候选发现、WinGet、Appcast、JSON、HTML、目录和手工解析器。
- 版本归一化、身份评分、证据融合和自适应调度。
- 全部观察、评分和诊断时间线。

### 分布式架构

- PostgreSQL 权威任务状态。
- NATS JetStream 持久化任务流。
- Dispatcher、Import、Bulk、Resolver、Search、Windows、Scheduler、Notifier、Maintenance 独立服务。
- 平台专属任务主题。
- 任务租约、心跳、重试恢复和幂等投递。
- 服务实例心跳。

### 前端

- 自定义监控库、导入中心、版本搜索、任务中心和服务心跳页面。
- 移动端和暗色模式。
- 证据详情抽屉与批量操作。

### 安全与运维

- 导入安全限制和 CSV 公式注入缓解。
- Prometheus、Caddy、健康检查、审计和备份文档。
