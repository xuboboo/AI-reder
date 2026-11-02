# 2026-11-01 版本升级部署记录（xuboboo/AI-reder @ 16f45fe）

## 升级内容（上游 8 个新提交，最新 2026-11-01 08:23 +08）

- 新增「应用宝（Yingyongbao）」来源：采集器、清单 manifest、每日导入、基线服务
- 新增 `source_request_budget` 服务与两个 Alembic 迁移：`20261028_0024_source_request_budget`、`20261030_0025_yingyongbao_daily_import`（线上已从 0023 迁移到 **0025**，migrate/preflight 均 exit 0）
- 登录页重设计、管理端 UI 表格/图表优化、告警成因修复
- 默认配置：`YINGYONGBAO_ENABLED=false`、`MANUAL_IMPORT_ONLY=true`（仅手动导入，未启用自动采集，已按 .env.example 默认值写入 .env）

## 服务器侧合并的关键差异（上游未包含，已重新套用）

2026-10-29 的三项生产修复只存在于服务器、不在上游仓库，本次升级**逐一重新套用**并验证：

1. `app/scheduler.py`：SIGTERM 处理（compose 停止/重建时优雅排空租约）、SKIPPED 短重试（忙=60s、健康门按 retry_at）、启动时回收可证明死亡前驱的租约与 RUNNING 行
2. `app/services/process_identity.py`：`lease_host()` 稳定租约身份（RADAR_LEASE_HOST / 稳定 hostname）
3. `docker-compose.yml`：api 与 collector-scheduler 的稳定 `hostname:`、scheduler `stop_grace_period: 45s`
4. 服务器本地文件：`docker-compose.override.yml`（API 绑定 172.17.0.1:8000 供 news-radar nginx 反代）——**升级时被 rsync --delete 误删导致短暂 502，已恢复并回归**；该文件不在上游仓库，后续升级需注意保留
5. 保留文件：`.env`、`data/`、`docs/SCHEDULER_RESTART_RECOVERY_20261029.md`、`tests/test_scheduler_restart_recovery.py`

## 部署前验证

- 数据库备份：`/root/backups/radar_db_20261101_0913.dump.gz`（41M，OK）
- 代码备份：`/root/backups/ai-reder-code-20261101_0913.tgz`
- 统一验收入口（scripts/check_acceptance.py，含依赖自检、应用宝前端状态测试、1173 项收集与全量执行、源码摘要前后一致）：
  - 依赖/前端/收集全部 exit 0
  - 全量：**1162 passed / 0 failed / 0 errors / 12 skipped**
  - 12 个 skipped 全部为 **Windows 专用平台测试**（3 个进程句柄探测 + 8 个 PowerShell 服务守卫参数化 + 1 个模块级 UI 恢复），Linux 上按设计跳过，与 STATE.md 历史 Linux 回归一致
  - 首轮跑出门禁失败的原因是服务器生产 `.env` 的 `API_DOCS_ENABLED=false` 泄漏进测试（期望 /openapi.json 200 得 404），以进程环境变量 `API_DOCS_ENABLED=true` 中和后该项通过；未改动生产 .env

## 部署后端到端审计 ×5（scripts/e2e_audit.sh，每轮 14 项）

| # | 时间 | 结果 |
|---|---|---|
| 1 | 09:51:05 | 14/14 PASS |
| 2 | 09:51:21 | 14/14 PASS |
| 3 | 09:51:30 | 14/14 PASS |
| 4 | 09:51:45 | 14/14 PASS |
| 5 | 09:51:53 | 14/14 PASS |

每轮覆盖：公网 health/ready、UI 可达、临时 Key（catalog:read + business:read）创建→开放 API 拉事件（有数据）→/sources→业务版候选→Key 回收后 401、近 3 小时采集连续、SKIPPED=0、调度器 30 分钟零错误、三来源 fresh、应用宝来源注册。**5 轮合计 70/70 通过。**

## 部署后运行

- 10:07 全栈重建（compose up -d 实际执行时刻），旧腾讯轮按预期标记 FAILED（graceful drain），10:07:31 三来源立即重新开跑（优雅停机生效，无 SKIPPED、无 4 小时退避）
- API 重绑定后公网 health 200；migrate/preflight exit 0
- **新版首个完整周期三来源全部 SUCCEEDED**：lenovo 20.9 分钟（10:28）、qihoo360 68.9 分钟（11:16）、tencent 124.9 分钟（12:12，267 条变更）
- start-to-start 链式调度准点：lenovo/360 于 10:07:31+120min=12:07:33 续跑；tencent 完成同秒（12:12:23）续跑
- 部署以来调度器 0 traceback/exception

## 时间线备注

compose up -d 后台任务实际执行于 10:07:11-10:07:12（此前 09:50 修复 API 端口绑定时 api 容器已先重建为新镜像）。

## 附录：每日图标回填通道（2026-11-01 下午追加）

需求：应用宝手动导入的 18,128 条目全部缺图标；因应用宝会封禁高频/并发访问，
要求低频、零并发、版本更新过的应用优先补齐。

实现：`app/yingyongbao_icon_backfill.py`（独立模块，经 cron 每日一次调用，
不在主管线内）：

- 复用 YingyongbaoCollector 的详情页解析（__NEXT_DATA__ 身份校验 + 图标
  pp.myapp.com 白名单 + 版本提取）与节流管道（>=30s 间隔、robots
  crawl-delay、每日 2000 请求预算 SourceRequestBudget）；
- **严格串行**：单进程顺序请求，无并发；
- 排序：最近 30 天核对为“今日有更新/升级”的条目优先，其余按最久未回填；
- 已入库版本变化时按跨实体去重播报 STORE_VERSION_CHANGED（伴随图标更新
  自动完成版本核对，替代原手工每日核对工作簿）；
- cron：`20 5 * * * docker exec pc-software-radar-api-1 python -m
  app.yingyongbao_icon_backfill --limit 600`（600/天 < 2000 预算；
  18k 全量约 30 天补齐，版本更新过的前几天即覆盖）；
- 手动补齐可随时执行：`docker exec pc-software-radar-api-1 python -m
  app.yingyongbao_icon_backfill --limit N`（`--dry-run` 只看候选）。

验证：回归 8 项（排序/过滤/图标写入/版本事件去重/limit/dry-run）全过；
线上实跑 8 条：fetched 8、icons_set 8、0 错误、241.9s（30.2s/请求），
预算记账 used=9/2000；DB 抽查 8 条 icon_url 均为 pp.myapp.com 官方地址。

边界：仅覆盖 curated 清单（15,845 个 package）内的条目；清单外导入的
2,283 条无法自动请求（上游采集器按 curated universe 设计拒绝），如需
覆盖需更新 `app/resources/yingyongbao_curated_*.json.gz` manifest。

## 附录补充：全自动每日处理（2026-11-01 晚追加）

运营者确认：以后每天都会导入新的应用宝条目，后续处理要求全自动。变更：

1. **可请求边界随导入自动扩大**：`YingyongbaoCollector._universe_ids()`
   = curated 清单 ∪ 数据库中已导入的应用宝条目（缓存 10 分钟）。
   每天新导入的包无需更新 manifest 即可回填。
2. **每日回填两次**（05:20 / 17:20，各限 600 次，总请求 ≤1200 < 2000 预算）：
   白天导入的新条目当晚处理，凌晨兜底。
3. 验证：清单外包「记事本子 com.aokj.jishiben」实测走通——universe 命中、
   详情解析出版本 6.0910.53 与官方图标、入库成功。
4. 回归：icon backfill 5 项 + 应用宝采集器/导入/解析套件 64 项全过。

## 2026-11-01 晚：应用宝快照接口 limit 上限 500 → 2000

- 变更：`GET /api/v1/open/yingyongbao` 的 `limit` 上限由 500 放宽到 **2000**（默认仍为 100），
  便于一次拉全每日更新清单；`offset` 翻页语义不变，文档
  `docs/OPEN_API_GUIDE.md`、`docs/YINGYONGBAO_API_CLIENT.md` 同步更新。
- 回归：新增 `test_snapshot_api_limit_upper_bound_is_2000`（limit 500/2000 → 200；
  2001/0 → 422）；应用宝 API 相关测试 28 项全过。
- 线上实测：`?updated_only=true&limit=2000` 一次返回 total=755 全部 755 条；
  limit=2001/0/-1 → 422；limit=500 仍 200（向后兼容）。

## 2026-11-02 凌晨：趋势图/今日计数器时区修复

现象：北京时间已过 00:00（11/02），「14 天动态趋势」最后一根柱仍停在 11/01，
今日计数器也按 UTC 日统计。服务器时钟正常（NTP 同步、CST 正确），根因是
容器与 PostgreSQL 都运行在 UTC：
- 趋势图用 func.date(created_at) 分组 → 按 DB 会话时区（UTC）分日；
- datetime.now().astimezone() 在 UTC 容器里等于 UTC，今日边界也是 UTC 日。

修复：
- 新增配置 APP_TIMEZONE（默认 Asia/Shanghai，.env/.env.example 已加）；
- dashboard/stats 的今日边界与 14 天趋势改为按 APP_TIMEZONE 在 Python 侧
  分桶（跨 PostgreSQL/SQLite 一致），不再依赖 DB 会话时区；
- 回归：test_dashboard_trend_buckets_by_app_timezone（北京 00:30 的事件必须
  落在当天柱，不能落到前一天）；dashboard/open-api 相关 38 项测试通过。

线上实测（api 容器内直接调用 dashboard_stats）：trend 末尾
10-30:61 / 10-31:25 / 11-01:567 / 11-02:0，11/02 柱子已正确出现；
今日计数器在新的一天归零。
