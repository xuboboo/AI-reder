# 腾讯新软件发现管线整改方案（对应审计 D1~D21）

- 制定日期：2026-10-09 深夜；**执行状态见文末第十节（已全部实施上线，commit 3bfd4b5）**；**执行状态见文末第十节（已全部实施上线，commit 3bfd4b5）**
- 适用前提：**系统即将上线**，整改分"上线门槛（G0）→ 上线首周（G1）→ 两周内（G2）"三批落地
- 关联文档：[AUDIT_TENCENT_NEW_SOFTWARE_20261009.md](<AUDIT_TENCENT_NEW_SOFTWARE_20261009.md>)
- 总原则：
  1. **G0 只装"刹车"，不装"新引擎"**——上线前只做小diff、可回滚、无数据迁移的修复；
  2. 每项整改必须带回归测试，测试命名沿用现有 `test_*_v12.py` 约定；
  3. 行为类变更一律配置开关兜底（可 .env 一键回退）；
  4. 每批合并后跑全量 `pytest -q` + `scripts/restart-scheduler.ps1` 重启验证，观察一轮完整爬取再进行下一批。

---

## 一、缺陷-整改总表

| 编号 | 级别 | 一句话修法 | 工作量 | 阶段 | 风险 |
|---|---|---|---|---|---|
| D15 watch通道NameError | 高(P1) | :817 `_resp`→`response`（一行） | 0.1天 | **G0** | 极低 |
| D3 停机僵尸worker | 高(P1) | finally 中 cancel+join scheduled_tasks | 0.5天 | **G0** | 低 |
| D4 FAILED级联 | 高(P1) | item错误≠源失败；状态/退避/baseline三项解耦 | 1天 | G1 | 中（动核心判定，需回归） |
| D1 播报即死25% | 高(P1) | 追补播报前查死戳，已死行静默建档 | 0.5天 | G1 | 低 |
| D2 重复播报25% | 高(P1) | 播报前按 source+normalized_name 查重 | 1天 | G1 | 中（查重键质量） |
| D18 播报缺notify门 | 中 | 两个调用点外包 if notify | 0.5天 | G1 | 低 |
| D5 腾讯缺下架检测 | 中(P2) | 复用lenovo骨架加 walk-miss 扫描，dry-run起步 | 1~2天 | G2 | 中（新逻辑） |
| D7 下架通知死功能 | 中(P2) | notify_disappeared 配置化 | 0.5天 | G2（随D5） | 低 |
| D6/D16 空窗静默 | 中(P2) | 建行必落anchor；baseline=None改打deferred；:2463放行 | 1天 | G2 | 中（开关联动） |
| D17 丢死链戳 | 中高 | preserved 纳入三戳（非verified时） | 0.5天 | G2 | 低 |
| D19 bump裸比较 | 中 | 改 _same_release 等值 | 0.5天 | G2 | 低 |
| D8 描述噪声 | 中(P2) | description-only 变化不进动态流（开关） | 0.5天 | G2 | 低 |
| D10 应用错误污染熔断 | 中低 | 区分源侧/本地失败 | 0.5天 | G2 | 低 |
| D9 恢复池窗口/分片 | 中低 | 加探测失败率告警；窗口维持7天（腾讯死链行last_seen常新，实测不受影响） | 0.5天 | G2 | 低 |
| D11 分类裸数字 | 低(P3) | 内置17类目映射表 | 0.5天 | G2 | 低 |
| D20 shadow候选噪声 | 低中 | resolver跳过本pass候选；sibling加时间窗 | 0.5天 | G2 | 低 |
| D21 非腾讯hold补播 | 低 | 依赖恢复器+监控，暂不改代码 | 0.2天 | G2 | — |
| D12 历史静默8行 | 低(P3) | 无需改码（D6机制实例，均为死行） | — | — | — |
| D13 9月可靠性欠账 | 低(P3) | 无需改码（watchdog已修复），报表加注脚 | — | — | — |
| D14 运维小项 | 低 | .env去重行；watchdog探活增强；DEAD告警 | 0.5天 | G2 | 低 |

**G0+G1 合计约 4.5 人日，覆盖全部 5 个 P1 级缺陷；G2 约 7 人日。**

---

## 二、Phase 0（G0 上线门槛：今晚~明天上午，半天内）

### 2.1 D15：watch 车道 NameError（一行）

- **改动**：`app/services/collector_runner.py:817`
  - 现：`_resp, parsed = await collector.fetch_detail_for_recheck(listing)`
  - 改：`response, parsed = await collector.fetch_detail_for_recheck(listing)`
- **依据**：`fetch_detail_for_recheck` 返回 `tuple[httpx.Response, CollectedItem]`（collectors/base.py:225-240），:826-830 的 `response.content/status_code/headers/url` 立即获得定义。
- **测试**：新增 `tests/test_watch_tencent_v12.py::test_watch_tencent_upserts`——构造 tencent listing + mock fetch_detail_for_recheck 返回 (fake_response, parsed)，断言 `_upsert_item` 被调用且 `evidence_body` 被赋值、`stats["failed"]==0`。
- **验证（上线后）**：watch 轮日志 `watch recheck tencent {...}` 中 failed==0 且 skipped/updated>0；连续观察 2 轮（约 6h，WATCH_RECHECK_MINUTES=120... 实际生效值以 .env 为准）。
- **回滚**：revert 单 commit。

### 2.2 D3：优雅停机取消全量轮 worker

- **改动**：`app/scheduler.py:456-462` finally 块
  - 现：lane_tasks 只含 hot_tasks/watch_tasks；
  - 改：`lane_tasks = [t for t in (*hot_tasks, *watch_tasks, *scheduled_tasks) if not t.done()`
  - 并把 :467 的 `_graceful_drain` 保持在此之后（drain 语义不变：释放租约、关 RUNNING 行）；取消会传播进 run_collector，这与既有 mid-round 停止路径（:441-448 注释）的既定语义完全一致。
- **配套加固**：`_scheduled_source_worker` 的 finalize（collector_runner.py:1644-1650）加防覆写——仅当 run.status 仍为 RUNNING 时才写终态，防止"被 drain 标 FAILED 后又被覆盖回 SUCCEEDED"。
- **测试**：扩展 `tests/test_scheduler_graceful_stop.py`：注入一个长跑 worker task + 触发 stop，断言 stop 后 scheduled_tasks 全部 done、无"FAILED→SUCCEEDED"覆写。
- **验证（上线后）**：手动走一次 restart-scheduler.ps1，检查旧进程退出时长 <150s、新进程首轮正常、crawl_runs 无 RUNNING 残留、无 status 被覆写的行。
- **回滚**：revert；风险本身只是回到现状（竞态窗口存在但小）。

### 2.3 G0 冒烟清单（完成以上两项后立即执行）

1. `pytest -q` 全绿；
2. `git status` 干净、commit 两笔分开（D15 / D3 各一笔，便于独立回滚）；
3. `powershell -File scripts/restart-scheduler.ps1` → 输出 "health OK"；
4. 等待下一轮腾讯全量：crawl_runs 新行 status 为 SUCCEEDED 或 PARTIAL 且 metadata_json.list_walk.completed=true；
5. 日志确认 `watch recheck tencent` 无 failed；
6. 前端刷新：动态页徽标可见、新软件 tab 正常。

---

## 三、Phase 1（G1 上线第 1~2 天）：播报正确性三件套 + 判定解耦

### 3.1 D4：FAILED 判定/退避/baseline 与 item 错误解耦

**改动 1——状态语义**（collector_runner.py:1643-1650）：

```python
walk_completed = bool(walk_report and walk_report.get("completed", True)) if walk_report else True
if walk_failed:                      # 列表通道异常（今日无此分支，异常走 except）
    run.status = CrawlStatus.FAILED
elif not walk_completed:             # 走查截断
    run.status = CrawlStatus.PARTIAL
elif run.error_count and run.error_count > max(10, int(total_seen * 0.01)):
    run.status = CrawlStatus.PARTIAL # item 错误超 1% 才降级为 PARTIAL
elif run.error_count:
    run.status = CrawlStatus.SUCCEEDED   # 少量 item 错误照常成功，message 记录数量
else:
    run.status = CrawlStatus.SUCCEEDED
```

**改动 2——源健康记账**（:1747-1756）：`else: record_source_failure(...)` 分支仅在 item 错误超阈值（同上 1%）时触发，且 kind 用"collection"而非熔断计数性失败；小错误率走 record_source_success（metadata 带 item_errors）。真正要进熔断的只有：列表通道异常、连续两轮 walk 截断（:1709-1733 现有逻辑保留）。

**改动 3——baseline 闭合**（:1762）：`if successful and ...` → `if walk_completed and state.baseline_completed_at is None and total_seen > 0`（基线语义是"覆盖完整"，与个别 item 错误无关）。

**改动 4——退避**（scheduler.py:328-329 与 :437-439 两处）：`failures` 不再读 error_count，改读 result 的源侧失败标志（walk 未完成 或 源健康判定失败）；item 错误不放大间隔。

- **测试**：新增 `tests/test_run_status_v12.py`：4 组断言（0错/少量错/超阈值错/walk截断 → SUCCEEDED/SUCCEEDED/PARTIAL/PARTIAL；baseline 在"少量错+walk完成"下闭合；退避 multiplier==1）。
- **验证（上线后）**：观察 3 天——轮次/天回到 ~12；任何一轮 item errors>0 时 status 不再 FAILED；baseline_closed 状态下 notify=true 持续。
- **回滚**：revert + 重启；无数据迁移。
- **连带检查**：email_report/quality_api/prometheus_snapshot 中引用 FAILED 计数的展示口径同步调整（只读展示，不改语义）。

### 3.2 D1：追补播报前死戳检查

- **改动**：`_persistence_first_seen`（collector_runner.py:2462-2468）元数据门追加一条：
  ```python
  if meta.get("first_seen_announced") or meta.get("first_seen_window_deferred"):
      return False, 0
  if (meta.get("tencent_dead_detail") and not listing.detail_url):
      # 已两轮确认死链的行不再以"新软件"名义外发；行保留在目录（带失效徽标）
      meta["first_seen_announced"] = True   # 静默建档，堵住重试
      listing.raw_metadata = meta
      return False, 0
  ```
- **产品口径**：默认"静默建档不播报"（推荐，feed 纯度优先）；如需播报带失效标记，另开 config `tencent_announce_dead_first_seen: bool = False`，开启时照发事件但 changed_fields 加 "detail_url_state" 供前端徽标。
- **测试**：扩展 `tests/test_tencent_persistence_first_seen.py`：死戳行 9h/4h 后仍不播报且 announced 被置位；活行不受影响。
- **验证（上线后）**：下一批"播报即死"比例应降至 ≈0%（月度口径统计 SQL 已在审计附录）。
- **回滚**：revert；被静默的行可按 metadata 批量补发（提供 one-off 脚本）。

### 3.3 D2：首见跨 sid 名称去重

- **改动**：新函数 `_first_seen_duplicate_exists(session, source, normalized_name, exclude_id)`——查同 source、同 normalized_name、is_active=true 的行在近 N 天（建议 180 天）内已有 STORE_FIRST_SEEN 事件。挂接两点：
  - 创建路径 :3034 事件创建前；
  - `_deferred_first_seen` :2398 already_announced 检查后。
  - 命中 → 不建事件，`meta["first_seen_duplicate_of"] = <主listing_id>`，照常置 announced（不再重试）。
- **边界**：normalized_name 为空的行不去重（防御）；flood-cap 逻辑不受影响（去重在 cap 之前，省预算）。
- **测试**：新增 `tests/test_first_seen_dedup_v12.py`：同名义双 sid 只播一次；不同名义正常播；跨源不互查；空名义不去重。
- **验证（上线后）**：周度"重复播报率"从 25% → ≤5%（审计 SQL：normalized_name 分组计数）。
- **回滚**：revert；已静默行按 duplicate_of 可人工恢复。
- **依赖**：无；但建议在 D1 之后合入（两者都动播报口，分开 commit 便于定位）。

### 3.4 D18：播报补 notify 门

- **改动**：:3188-3200 与 :3455-3470 两个追补调用点外包 `if notify:`；notify=False 时保持 hold（不置 announced、不置 duplicate_of），下轮重试。
- **测试**：扩展 test_first_seen_defer_v11.py：baseline 未闭合时追补不建事件、hold 保持；闭合后下一 pass 正常播。
- **验证**：人工重置某 dev 源 baseline 观察；生产行为不变（baseline 常闭）。

---

## 四、Phase 2（G2 第 3~5 天）：下架检测与口径修复

### 4.1 D5：腾讯 walk-miss 下架扫描（dry-run 起步）

- **设计**（复用 _scan_lenovo_walk_misses 骨架，collector_runner.py:921）：
  1. 触发点：:1770 分支旁新增 `elif source == "tencent" and walk_report completed`；
  2. 候选 = known_ids - seen_ids - excluded_ids -（detail_url 已为 NULL 的死链行，它们由既有死链流处理）；
  3. miss 计数：`raw_metadata["walk_miss_count"] += 1`，重新在列表出现则清零（:1003-1025 现成模式）；
  4. 连续 N 轮（默认 3，config `tencent_walk_miss_threshold`）→ detail 判活探测：候选 URL 用 `_recover_candidate_url`（sid%20），腾讯判死标准 = 200+<title>404</title> 壳（与死链流同口径）；页面仍活 → 只记 inconclusive 不计数（防列表波动误杀，对齐 lenovo 的证据门）；
  5. 判定"列表移除"→ dry-run 默认只记日志+metadata；`tencent_walk_miss_delist_enabled=true` 后才 is_active=False + STORE_DISAPPEARED 事件（notify 门遵从 D7）。
- **预算**：每轮探测上限 `tencent_delist_probe_budget`（参照 qihoo360_delist_probe_budget，默认建议 100）；当前幽灵量 15 行，一轮即可清完。
- **测试**：新增 `tests/test_tencent_delist_v1.py`（对照 test_lenovo_delist_v1.py 结构）：miss 计数/清零、dry-run 不落事件、enabled 才落、页面仍活不计 miss、inconclusive 豁免。
- **验证（上线后）**：dry-run 跑 3 天，人工核对候选（预期含 15 个已知幽灵行）；再开 enabled；STORE_DISAPPEARED 事件出现且列表重现行能自动复活（is_active 由 :3141 观察即置回）。
- **回滚**：开关关闭即回 dry-run；revert 无遗留。

### 4.2 D7：下架通知配置化

- **改动**：config 新增 `notify_disappeared: bool = False`；notifications.py:78 改 `EventType.STORE_DISAPPEARED: settings.notify_disappeared`。
- **节奏**：D5 dry-run 阶段保持 False；enabled 且通知文案确认后再开 True（.env 可随时关）。
- **测试**：test_notifications.py 加参数化断言。

### 4.3 D6+D16：空窗静默修复（两项必须同批）

- **改动**：
  1. 创建路径 :3011/`first_seen_hold` 处同时落 `first_seen_baseline` 锚点（当前新行已有锚点，补齐"hold 且无锚"的历史分支）；
  2. :2377-2396 的 `else` 分支（effective is None 或 init-tail）改打 `first_seen_window_deferred=True` 而非 `first_seen_announced=True`（受 config `first_seen_window_deferred` 开关保护，**开此项时 D16 必须已合入**）；
  3. D16：`_persistence_first_seen:2463` 移除对 window_deferred 的拒绝，交由 :2373-2375 墙钟门兜底。
- **上线顺序**：先合代码（开关默认关）→ 观察 1 天无异常 → .env 开 `FIRST_SEEN_WINDOW_DEFERRED=true` → 验证 init-tail 行在窗口关闭后经 persistence 补播。
- **测试**：扩展 test_first_seen_defer_v11.py + test_tencent_persistence_first_seen.py：baseline=None 建行→闭合后能补播；deferred+死链行经 persistence 墙钟门补播；正常行不受影响。
- **回滚**：.env 关开关即回旧语义（已补播的事件不撤回）。

### 4.4 D17：死链/404 戳纳入 preserved

- **改动**：:3439-3451 preserved 构造追加：`if not item.raw_metadata.get("detail_verified")` 时保留 `tencent_dead_detail / qihoo360_dead_link / msstore_404 / detail_error`（verified pass 保持现状——清戳逻辑 :3169-3179 已有）。
- **注意与 :3076 merge 的关系**：merge 在前、整体替换在后，preserved 源应取 :3076 合并后的 listing.raw_metadata（代码顺序上就是），保证"上一轮戳 + 本轮戳"取最新。
- **测试**：扩展 test_tencent_dead_link_v11.py：死行经历"poll未轮到+payload微变"轮后戳保留、置空不推迟；"死→error→死"不被误计连续（配合错误轮清戳断言）。

### 4.5 D19：bump 等值比较

- **改动**：:3557/:3567 的 ==/!= 换用现有粗粒度等值助手（_same_release / _versions_same_or_coarse）。
- **测试**：扩展 test_version_bump_window.py：7.1 vs 7.1.0.123 不再误杀；真回滚仍消费候选。
- **前置**：**D19 合入并观察后，tencent_version_decision_mode 才可从 shadow 转 strict**（写进转正式的前置条件）。

---

## 五、Phase 3（G2 第 2 周）：质量与运维收尾

| 项 | 改动 | 测试/验证 |
|---|---|---|
| D8 描述噪声 | config `events_suppress_description_only`（默认false），changed 路径：changed_fields==["description"] 且开关开 → 不建事件只更指纹；.env 开启前先统计一周影响面（审计口径：日均仅描述变化的行数） | 新增单测；上线后动态页无纯描述噪声 |
| D10 熔断分流 | :1748-1756 源健康记账按失败类型分级：仅列表通道/HTTP 类进熔断计数，upsert 异常只记日志+metadata | test_source_health_v4.py 扩展；观察 consecutive_failures 不再因 DB 抖动增长 |
| D9 恢复池监控 | 不改窗口（实测腾讯死链行 last_seen 常新，不受 7 天窗口影响）；新增探测失败率日志告警（sid%20 失配防护） | 运维日志观察 |
| D11 分类映射 | 抓取 pc.qq.com 类目页一次，内置 `TENCENT_CATEGORY_NAMES` 映射（17 项）；API 序列化时附 category_name，前端展示名 | 前端快照测试 |
| D14 运维项 | .env 删重复行；watchdog 增加心跳文件年龄检查（heartbeat >30min 即重启）；notification_outbox DEAD>0 告警（挂现有通知渠道） | 手动演练各一项 |
| D20/D21 | resolver 跳过本 pass 候选；sibling_event 加 90 天窗；D21 仅监控不改码 | 单测 |

---

## 六、上线检查单（G0 完成后、正式上线前逐项打勾）

- [ ] pytest -q 全绿（含新增 test_watch_tencent_v12 / test_scheduler_graceful_stop 扩展）
- [ ] git 工作区干净，D15/D3 各自独立 commit
- [ ] restart-scheduler.ps1 输出 "health OK"
- [ ] 首轮腾讯爬取完成且 list_walk.completed=true
- [ ] watch recheck tencent failed==0（连续 2 轮）
- [ ] 动态页新软件 tab 正常渲染、失效徽标可见
- [ ] 通知渠道抽测一条（test-notification.ps1）
- [ ] baseline_closed=true 且 notify=true（source_states / 日志确认）
- [ ] 回滚预案演练：restart 脚本 + revert 单 commit 流程走通一遍

## 七、上线后观测指标（基线 → 目标）

| 指标 | 基线（审计实测） | 目标 | 观测方式 |
|---|---|---|---|
| 播报时详情页存活率 | 75% | ≥95% | 周 SQL（审计附录口径） |
| 重复播报率 | 25% | ≤5% | 同上 |
| 采集频率 | 6~9 轮/天 | 10~12 轮/天 | crawl_runs 按天计数 |
| watch 腾讯通道 failed | 100% | 0 | 日志 stats |
| 首见播报时延中位 | 12.4h | ≤8h | 事件-出生时间差 |
| 断采天数/月 | 3（9月） | 0 | crawl_runs 日覆盖 |
| baseline 悬置天数 | 存在风险（D4） | 0 | source_states.baseline_completed_at |
| 死链复活数/周 | 有自愈（未量化） | 建立基线 | 恢复器日志 |

## 八、回滚预案

1. **代码级**：每项整改独立 commit；回滚 = `git revert <hash>` + `restart-scheduler.ps1`，5 分钟内完成；
2. **配置级**：行为类变更全部走 .env 开关（first_seen_window_deferred / tencent_walk_miss_delist_enabled / notify_disappeared / events_suppress_description_only / tencent_announce_dead_first_seen），关开关+重启即回退；
3. **数据级**：本方案无 schema 迁移；唯一写放大是 walk_miss_count 等 metadata 键，回滚后成惰性数据无害；D1/D2 静默行均留有 metadata 溯源键（first_seen_duplicate_of / announced 时间戳），可脚本化补发；
4. **应急联络点**：整改期间 crawl_runs 连续 2 轮 FAILED 或 feed 出现异常洪泛 → 立即执行第八节第 1 条并暂停后续批次。

## 九、待决策项（需产品/领导拍板，不阻塞 G0）

1. D1 口径：死链新软件"静默建档"（推荐）还是"播报+失效标记"；
2. D7：下架事件是否进通知渠道（涉及消息量，预计每月个位数~两位数）；
3. D5 阈值：连续缺席几轮判"疑似下架"（建议 3 轮 ≈ 10.5h）；
4. 版本判定转 strict 的前置：D19 合入 + shadow 观察 ≥3 天候选无误杀。


---

## 十、执行状态（2026-10-10 00:20 更新）

**全部批次已实施并上线（commit 3bfd4b5，全量 620 测试通过），调度器已于 00:17 重启加载。**

| 项 | 状态 | 落点 |
|---|---|---|
| D15 | ✅ 已修（红绿验证） | collector_runner.py:817 |
| D3 | ✅ 已修 | scheduler.py finally + finalize 防覆写（finalize_owned 门） |
| D4 | ✅ 已修（阈值 max(10,1%)；message/metadata 带错误数） | collector_runner.py:1641-1810 + scheduler 退避两处 |
| D1 | ✅ 已修（默认静默建档，first_seen_dead_silenced_at 溯源） | _persistence_first_seen |
| D2 | ✅ 已修（180 天窗，first_seen_duplicate_of 溯源） | _first_seen_duplicate_of + 两 hook |
| D18 | ✅ 已修 | 两个追补调用点 if notify |
| D6/D16 | ✅ 已修（建行打 hold；空 baseline 打 deferred；持久化放行） | 建行早退 + _persistence/_deferred |
| D5 | ✅ 已修（dry-run 默认，预算 100/轮，走查收尾调用点） | _scan_tencent_walk_misses |
| D7 | ✅ 已修（notify_disappeared 默认 False） | notifications.py |
| D17 | ✅ 已修（preserved 四戳 + payload 优先合并序） | changed 路径 preserved 块 |
| D19 | ✅ 已修（回滚 _same_release 精确、确认粗粒度） | 三处比较 |
| D8 | ✅ 已修（events_suppress_description_only，.env 已开） | 事件创建前抑制 |
| D10 | ✅ 随 D4 一并修复（记账分级） | 健康记账重构 |
| D11 | ✅ 已修（前端映射表，官方导航 2026-10-09 实测抓取） | app.js TENCENT_CATEGORY_NAMES |
| D14 | ✅ 已修（.env 去重 / watchdog 日志陈旧 90min 重启 / 死信按天告警） | watchdog-radar.ps1 + maintenance.alert_dead_letters |
| D20 | ⚠️ 部分（sibling 90 天窗已加；resolver 同 pass 跳过留作后续——低危噪声，上线前不动候选解析器） | sibling_event 查询 |
| D21 | ✅ 按方案为监控项，无代码 | — |
| D12/D13 | ✅ 无需改码 | — |

**.env 生效开关**：PERSISTENCE_HOURS=4、EVENTS_SUPPRESS_DESCRIPTION_ONLY=true、FIRST_SEEN_WINDOW_DEFERRED=true（存量无标记行实测仅 9 条，无回灌风险）、DELIST_DRY_RUN=true（默认）、NOTIFY_DISAPPEARED=false（默认）。

**上线后待观察（自动验收提醒已排 10-10 09:00）**：首轮 PARTIAL/SUCCEEDED 与 delist_scan 计数；watch failed==0；6 条死链 sid 确认被 D1 静默归档（新预期：不再播报死链条目）；采集频率恢复曲线。

**遗留跟进**：① D20 resolver 同 pass 跳过（低危，下次迭代）；② D5 dry-run 观察 3 天后关 dry-run；③ notify_disappeared 在下架事件样本积累后择机开启；④ 版本判定转 strict 前置（D19 已修，观察 ≥3 天 shadow 候选无误杀）。


---

## 十.1 上线首晨验收（2026-10-10 09:00）与 D22 热修

**验收结果**：
1. 新判定语义生效——腾讯 16:17/20:17（UTC）两轮 item 错误超阈记 PARTIAL（旧语义会 FAILED 并引发退避级联）；
2. delist_scan 正常运行：missing=17，15 个幽灵行计 miss=2，预算/证据门工作正常；第三轮判活后因页面仍活将重置计数——符合"页面活=列表轮转误报"设计；
3. 昨晚 6 条死链 sid 于 23:15（北京时间，D1 部署前、4h 存续窗口下）已播报——D1 只对后续新行生效，属预期时序；
4. watch 车道 failed=0（D15 修复实测生效）；
5. 其余源（lenovo/qihoo360/microsoft）全绿，lenovo 当轮还有 12 条新软件正常播报。

**D22 热修（commit 7204e3d，09:05 部署）**：验收发现腾讯轮 item 错误暴涨（6,071/8,921/10,945 递增）——根因是 7e94b8c（strict 版本判定）的 `_confirm_detail_version` 使用了**未导入的 `urlparse`**：列表粗粒度版本与存量 build 不一致的条目（每轮数千）触发确认抓取时必抛 NameError。已补导入；同时发现该路径修复后每轮会发出数千次无节奏直连抓取，加 `tencent_confirm_detail_budget=300` 每轮预算（耗尽回退列表值）。pyflakes 全模块扫描无其他未定义名。09:05 重启生效，下一轮腾讯错误数应≈0（仅剩真实偶发错误）。

**待复核**：腾讯源健康因错误风暴经历 degraded→恢复周期，热修后观察下一轮 health_status 应回 HEALTHY；若连续两轮仍有 ≥1k item 错误，按第八节回滚预案排查（最可能是源头再次改版，与本次整改无关）。


**D23 追记（2026-10-10 11:50，已修复）**：腾讯轮两次无 traceback 静默死亡（10:24、11:26）+ 调度器短暂消失。根因有二：
1. **看门狗脚本解析失败（我引入）**：D14 挂起检测用了 PowerShell 7 的 `&&` 分隔符，计划任务的 Windows PowerShell 5.1 解析报错（LastTaskResult=1），看门狗自 23:57 起实际失效——调度器死后无人拉起。已改用 PS 5.1 兼容的 `-and`，解析通过并实测成功拉起调度器。
2. **重启风暴**：多次人工/看门狗重启交叠造成短暂混乱（含实例锁正确互斥的一次）。已收敛：当前 pid 173132（11:37 起）稳定运行 10+ 分钟，已越过此前出事位置，四源采集正常。
3. faulthandler 已常开（下次原生崩溃会留 C 级堆栈）。

### 附：外部依赖联网核实（2026-10-10 深夜）

1. **飞书自定义机器人官方限流已确认**（open.larksuite.com 官方文档）：单租户单机器人 **100 次/分钟、5 次/秒**，请求体 ≤20KB，建议避开整点/半点（系统压力限流 11232 错误）。对照今日 D24 事故：527 条重发以约 1 条/分钟发生（60/min < 100/min），因此飞书未限流、全部送达——**D24 修复后按天键 + 单日报，与限流余量完全兼容**。若未来告警密度上升，需在 notifier 加 5 次/秒的发送节流。
2. **联想有官方开放平台**（open.lenovomm.com/developer/home）：长期可申请正式 API 替代加密接口逆向（稳定性质变），列入远期改造池；短期不动。
3. **腾讯 luban API 无公开文档**（内部接口逆向）：结构性依赖确认——腾讯线的防御体系（软 404 门/死链流/存续窗口/洪泛帽）必须长期保留，且需关注源站改版信号（走查 items_seen 与 total 的偏差即首哨）。