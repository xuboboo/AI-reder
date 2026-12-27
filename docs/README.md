# 文档导航

维护日期：2026-12-27。通用手册按当前源码维护；文件名带日期的报告记录当时的操作、证据和限制，不表示当前服务仍处于相同状态。项目首页、功能总览与快速开始见 [README.zh-CN.md](../README.zh-CN.md) / [README.md](../README.md)。

## 按任务阅读

| 要做什么 | 从这里开始 | 继续阅读 |
|---|---|---|
| 了解项目与开发入口 | [项目说明](../README.zh-CN.md) | [English](../README.md)、[架构](ARCHITECTURE.md) |
| 登录后查软件、看动态、排查权限与导航 | [工作台使用指南](WORKSPACE.md) | [来源健康](SOURCE_HEALTH.md)、[统一验收](ACCEPTANCE_GATE.md) |
| 从零安装 Docker / Windows | [部署手册](DEPLOYMENT.md) | [公网 HTTPS](PUBLIC_DEPLOYMENT.md) |
| 从空白 Linux 云服务器上线 | [服务器部署完整步骤](SERVER_DEPLOYMENT.md) | [运维备份与回滚](OPERATIONS.md) |
| 上线应用宝每日Excel导入 | [应用宝部署与使用](YINGYONGBAO_DEPLOYMENT.md) | [独立接口与原表格式](YINGYONGBAO_DAILY_API.md) |
| 给同事接入应用宝数据 | [可直接转发的接口说明](YINGYONGBAO_API_CLIENT.md) | 调用示例、返回字段、分页和错误处理 |
| 备份恢复、升级与值守 | [运维手册](OPERATIONS.md) | [运行监控](RUNTIME_MONITORING.md)、[来源健康](SOURCE_HEALTH.md) |
| 导入自定义软件清单 | [Excel/CSV 导入](EXCEL_IMPORT.md) | [API 示例](API_EXAMPLES.md) |
| 外部查询与事件消费 | [开放 API 标准接入](OPEN_API_GUIDE.md) | [接口契约](EXTERNAL_API.md)、[业务操作](BUSINESS_API_OPERATIONS.md) |
| 理解版本与人工复核 | [算法](ALGORITHMS.md) | [质量门禁和制品](QUALITY_AND_ARTIFACTS.md) |
| 保护账号和通知 | [安全](SECURITY.md) | [Webhook 签名](WEBHOOK_SECURITY.md) |
| 判断覆盖与时效 | [来源说明](SOURCE_NOTES.md) | [检测时效](DETECTION_TIMELINE.md)、[发现验收](DISCOVERY_ACCEPTANCE_20261026.md) |
| 查看测试与发布变化 | [验证记录](../VALIDATION.md) | [变更日志](CHANGELOG.md) |

## 历史记录与专项报告

阅读时同时核对环境、时间和未覆盖范围：

- [2026-10-11 基线审计](AUDIT_20261011.md)。
- [2026-10-23 运行修复](RUNTIME_REPAIR_20261023.md)。
- [2026-10-26 部署记录](DEPLOYMENT_20261026.md)：当时的备份与临时隧道，不是安装指南。
- [2026-10-26 定向监控修复](TARGETED_MONITOR_FIX_20261026.md)、[版本时效](VERSION_TIMELINESS_20261026.md)、[发现长期运行](DISCOVERY_LONGTERM_20261026.md)。
- [2026-10-27 管理功能审计](2026-10-27_管理功能审计-report.md)。
- [2026-10-27 内存优化](MEMORY_OPTIMIZATION_20261027.md)、[上线链路记录](PRELAUNCH_CHAIN_20261027.md)：按各自门禁判定，不因安装步骤可执行就推断已批准上线。

## 维护依据

| 事实 | 仓库依据 |
|---|---|
| 版本 | `app/version.py` |
| 配置、默认值、启动校验 | `app/config.py`、`.env.example` |
| 服务、端口、卷和启动依赖 | `docker-compose.yml`、`Dockerfile` |
| Windows 安装与启停 | `scripts/setup-windows.ps1`、`scripts/start-windows.ps1`、`scripts/stop-windows.ps1` |
| NATS 权限与预检 | `deploy/nats.conf`、`scripts/validate_deployment.py`、`scripts/start-nats.ps1` |
| 平台任务路由 | `app/routing.py`、`app/workers/windows_worker.py` |
| API 文档与指标 | `app/main.py`、`app/external_api.py` |

新增功能同步修改相应通用手册；实际部署、测试或修复另写日期、结果和证据，保留历史结论的适用范围。

- [应用宝固定名单版本监控](YINGYONGBAO_CURATED.md)：2026-10-28，名单、华军映射接口、请求预算与轮转限制。
