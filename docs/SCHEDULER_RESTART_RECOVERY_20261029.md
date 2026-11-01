# 采集巡检超时根治（2026-10-29）

## 现象

软件动态页 10-29 11:30 截图：

- 近 24 小时 0 条新发现，1/3 个来源巡检正常；
- 腾讯、360 的「发现链路」显示 **巡检超时**；
- 腾讯「本轮耗时 1083.5 分钟」；联想正常。

## 根因（证据链）

1. 10-29 09:32、10:29、10:47 连续发生镜像/前端发布，容器被重建。
2. Docker Compose 重建容器默认发 **SIGTERM**，而调度器只注册了
   SIGINT/SIGBREAK（`app/scheduler.py::_install_stop_signal_handlers`），
   SIGTERM 直接杀死进程，`_graceful_drain` 不执行。
3. 结果：`SourceState.lease_owner/lease_expires_at`（`COLLECTOR_LEASE_MINUTES=300`）
   和 `CrawlRun.status=RUNNING` 行都留在库里。
4. 容器主机名默认是容器 ID，重建后必然变化；`_lease_owner_alive` 把
   "不同主机"的 owner 判定为**远端存活**（保守 True），于是新调度器认为
   来源正在被采集，返回 **SKIPPED**。
5. 旧调度逻辑把 SKIPPED 当成失败，退避 **2 × 周期**：120 分钟 → 240 分钟，
   10:45 启动的新调度器把下一轮排到 14:45，期间没有任何完整巡检。
6. `discovery_status` 的判定是
   `now - 最近完整巡检开始 > 周期 + 上轮耗时 + 15min` → `stale`（巡检超时）。
   腾讯的上轮耗时是**基线全量**（38,925 条、1,298 页、30rpm/2 并发）的一次性
   18 小时成本，不是常规轮。

## 修复（`/root/AI-reder`）

| 文件 | 改动 |
|---|---|
| `app/scheduler.py` | 注册 **SIGTERM**；SKIPPED 改为**短重试**（忙=60s，健康门按 `retry_at`，无 retry_at 的 gate 等一个周期）；启动时回收"已证明死亡"的前驱 RUNNING 行与租约 |
| `app/services/process_identity.py` | 新增 `lease_host()`：租约身份优先取 `RADAR_LEASE_HOST`，否则 hostname；重建实例可用 pid+启动 epoch 证明前驱已死并立即接管 |
| `docker-compose.yml` | `api` / `collector-scheduler` 增加稳定 `hostname:`；scheduler 增加 `stop_grace_period: 45s` |
| `tests/test_scheduler_restart_recovery.py` | 9 项回归：SIGTERM 注册、SKIPPED 退避、健康门 retry_at、稳定租约主机、前驱回收 |

## 实测验证

| 场景 | 结果 |
|---|---|
| `SIGINT` 停止旧容器 | `scheduler stopped gracefully; released_runs=2`，租约清空 |
| 新版镜像启动（14:44:32） | 三来源立即 RUNNING，无 SKIPPED；租约 owner 为 `pc-software-radar-collector-scheduler:...` |
| `docker compose --force-recreate`（SIGTERM 路径） | 14:44:59 三行 `FAILED / scheduler graceful shutdown`；14:45:03 新容器立即开跑 |
| `SIGKILL` 模拟崩溃 | 租约保留至 19:46、三行 RUNNING 残留 |
| 崩溃后重启（14:46:46） | 日志 `reclaimed 3 crawl run(s) from a dead predecessor`；三来源**同秒**开跑，无 SKIPPED、无 4 小时退避；旧行标记 FAILED 并写明原因 |
| 定向回归 | `tests/test_scheduler_restart_recovery.py` + graceful stop + hot lane + discovery status + lease probe + tencent smoke + collector walk：**57 passed / 3 skipped** |
| 修复后首轮完整巡检 | lenovo 20.9 分钟、qihoo360 68.7 分钟、tencent 124.3 分钟全部 SUCCEEDED；按页面公式三来源 **全部 fresh**（部署前 1/3） |
| SKIPPED 复发 | 修复部署（14:46）以来 **0 条** SKIPPED；调度器日志 0 traceback |
| start-to-start 链式调度 | lenovo/360 于 14:46:46+120min=16:46:47 准时启动下一轮；tencent 因 124.3 分钟超过周期，完成后**同一秒**（16:51:02）立即续跑 |

## 运维注意

- 停止/重建调度器请用 `docker compose stop` 或 `kill -s TERM`，不要 `kill -9`；
  即使 `kill -9`，新实例也会在启动时立即回收（实测）。
- **不要 scale collector-scheduler > 1**：稳定 hostname 的前提是单实例。
  如需多实例，必须把 `app/data/scheduler.lock` 换到共享卷并重新设计租约。
- 备份：`/root/backups/radar-fix-20261029/`（scheduler.py、process_identity.py、docker-compose.yml）。
