# 2026-10-26 审计修复部署记录

> 历史操作记录：以下地址、备份、迁移和验收结果仅对应 2026-10-26。通用安装步骤见[部署手册](DEPLOYMENT.md)，日常维护见[运维手册](OPERATIONS.md)；临时隧道域名不保证仍可访问。

完成时间：2026-10-26 20:11:05 +08:00。

当前工作区已部署至本机 Windows 运行栈，版本仍为 6.0.2；没有启动其他项目的 Docker 栈。

- 本机地址：http://127.0.0.1:8000
- 公网临时地址：https://thinkpad-liberal-pursuit-stunning.trycloudflare.com
- PostgreSQL Alembic head：`20261020_0021`，升级命令成功，本次没有新增迁移。

## 备份与启动

部署前 PostgreSQL custom 备份：`C:\Users\YDSD\Desktop\ai-reader\AI-reder\data\backups\deploy-audit-20261026_200306\radar.dump`。

- 大小：125,362,466 bytes。
- SHA-256：`96fe38fc96fa887283dad7ab29c5be126dbc9f5f819ac303142c0fc3e72b6e44`。
- `pg_restore --list` 校验成功，461 行归档目录；备份没有执行恢复演练。
- 部署前依赖和服务心跳：备份目录中的 `before.json`。

部署持有项目共享启动互斥锁，防止 RadarWatchdog 与重启重叠；先让采集调度器正常停止，再使用项目启动脚本重启 15 个入口。NATS 和 PostgreSQL 进程保持运行。

运行环境仅更新两个依赖：certifi 2026.7.22 → 2026.10.19；PyJWT 2.13.0 → 2.15.0。`uv pip check` 检查 64 个已安装包兼容，其他已安装包没有被清空。

## 部署验收

| 项目 | 结果 |
|---|---|
| 服务心跳 | 17 个角色 / 17 个新鲜实例，无重复；采样最大年龄 14.252 秒 |
| HTTP | health、ready、auth/me、目录查询、监控库统计均 200 |
| NATS | system 与 worker 身份均认证成功，可读取 RADAR_TASKS 流信息 |
| PostgreSQL 配额 | 额度 1 时两次请求结果 true/false、计数 2；测试事务已回滚，无探针 Key 遗留 |
| 真实公网出站 | PublicNetworkTransport 请求 pc.qq.com，TLS 与 HTTP 200 成功 |
| 公网隧道 | 新地址 health 返回 200 |
| RadarWatchdog | Ready，最近返回值 0；部署没有禁用该任务 |
| 定向回归 | 17 passed；快照并发用例另连续 8 次独立进程通过 |
| 静态校验 | 本次补丁 Ruff 致命规则、git diff --check 通过 |

## 部署时追加的 Windows 快照边界修复

首次运行环境定向补测得到 16 passed / 1 failed，发现两个同内容快照原子发布时，Windows 仍可能短暂拒绝替换已存在的目标。

`app/services/snapshots.py` 现在仅在已经有完整内容地址目标文件时接受并发写入者的胜出结果；目标不存在时仍抛出 PermissionError，不掩盖真实权限错误。原并发回归补充了两种确定性分支，再连续独立复测 8 次通过。修复后重启 API 与采集调度器，随后重新完成上表验收。

此前审计的 789 项全量结果属于追加边界补丁之前；追加补丁后执行的是上述定向回归，未宣称再次跑过全量 789 项。

## 隧道恢复

原 quick-tunnel 进程已不存在，日志停在 17:18；保存旧隧道日志与地址后重新启动 HTTP/2 隧道，临时域名因此改变。新地址只代表当前隧道有效，临时域名不保证永久保留。

## 证据与范围

- 运行验收：备份目录的 `after.json` 和 `verification-summary.json`。
- 追加测试：`tmp/deploy_audit_20261026_tests.log`、`tmp/deploy_audit_20261026_snapshot_repeats.log`。
- 部署脚本：`tmp/deploy_audit_20261026.ps1`、`tmp/deploy_audit_20261026_snapshot_fix.ps1`。
- 没有发送人工测试通知；正常启动后的既有 outbox 和采集任务按原配置运行。
- 未重建 Docker 镜像，未执行完整长周期采集验收或下载制品 Authenticode 验收。
- 原有未提交代码继续保留；此次部署来自当前工作区，没有创建 Git 提交或发布标签。
