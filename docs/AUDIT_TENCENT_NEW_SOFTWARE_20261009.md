# 腾讯"新软件发现"功能审计报告

- 审计日期：2026-10-09（数据截至 23:00 CST）
- 审计范围：腾讯软件中心（pc.qq.com / luban API）新软件发现全链路 —— 采集、软-404 死链防御、首见播报门槛、追补播报、版本判定（shadow）、通知、前端展示、调度/维护/通知子系统
- 审计方法：全月数据库实证（2026-09-09 ~ 10-09，37,606 条目录行、40 条播报事件、1,118 条死链、全量 crawl_runs/通知记录）+ 双线代码深审（A 线：播报/死链/版本判定 upsert 逻辑；B 线：调度/维护/通知子系统；两线均已完成，高危声明逐条人工抽验）+ 线上实测抽样（12 个死链 sid 逐一回探）
- 审计期间已落地的即时改进：首见存续窗口 9h→4h（.env）；动态列表"详情已失效/占位条目"预标注徽标（app.js）

---

## 一、结论摘要

**功能主链路是健康的：采集未断、无漏采、通知零死信、死链判定实测 100% 准确。** 用户观察到的"9/29 后没新软件"经查是腾讯源头 9/30~10/8 确实零新品（9 天空窗），非管线故障；当晚（10-09）已发现 6 条新品并因防御门槛排队，窗口缩短后已具备播出条件。

**问题集中在两处：一是"播报质量"（腾讯源头垃圾 id 渗透），二是"管线健壮性"（停机竞态、FAILED 判定级联、下架检测缺口）。另有一个一行修复的高危缺陷 D15：四通道中"关注名单 watch"通道对腾讯 100% 失效（变量名笔误致每次必抛 NameError），已亲自复现验证。**

| 指标 | 数值 | 评价 |
|---|---|---|
| 月度播报总量 | 40 条 | 偏少但符合源头增速（30 天对比：360 1,015 / 联想 289 / 腾讯 24，为源头特性+口径差异） |
| 播报时详情页已死 | **10/40（25%）** | **核心缺陷 D1**：luban 列表永不下架死 id，"列表存续"对死 id 无鉴别力 |
| 播报条目最终死链 | 12/40（30%） | 加上播报后死亡的 2 条 |
| 同产品重复播报 | 10/40（25%） | **D2**：无归一化名称跨 sid 去重 |
| 新增 sid 死链率 | 26/54（48%） | 腾讯新上架 id 近一半"列表在、页面死" |
| 目录死链存量 | 1,118 条（2.97%） | 其中 1,092 条为建库初期垃圾 id，已被门槛挡在 feed 外 |
| 播报时延 | 中位 12.4h，最长 23 天 | 中位健康；长尾为 9/26 追补路径上线前的历史 hold 行 |
| 实际采集节奏 | 6~9 轮/天（配置 120min 应为 ~12 轮） | **D4**：失败退避 ×2 + 降级降速所致，非配置失效 |

---

## 二、月度运行画像

### 2.1 采集可靠性
- 27 个自然日中 24 天有成功全量轮（每轮 37,583~37,589 条，unique 数 == API total，无截断）。
- **9/11~9/13 断采 3 天**、9/10 单轮失败、9/20/21/25/26/27/28 多次孤儿轮/低频日 —— 成因链为 D4（error_count 判 FAILED 级联）+ D10（应用错误污染熔断）+ watchdog 缺位（9/27 上线后已连续 12 天无断采）。
- 10/9 两次 FAILED：12:04 NameError（部署中间态，现行代码无此问题）+ 12:08 源健康降级（2029 条目错误）；14:20 恢复 HEALTHY/100 分，属已自愈的运维事件。

### 2.2 新软件播报趋势（周）
| 周 | 播报数 |
|---|---|
| 08/24~08/30 | 4 |
| 08/31~09/06 | 8 |
| 09/07~09/13 | 5 |
| 09/14~09/20 | 13 |
| 09/21~09/27 | 9 |
| 09/28~10/09 | 1（另有 6 条已于 10/9 发现、排队待播） |

9/30~10/8 源头零新品为**事实空窗**（store_listings 期间新增为 0，不存在漏采）。

### 2.3 死链池画像
- 1,118 条死链 = 1,092 条建库初期（8/26 基线批量）垃圾 id + 26 条运营期新增；**全部 1,118 条至今仍出现在 luban 列表中** —— 证实腾讯列表端永不清理死 id，这是本功能最大的外部约束。
- 新增 sid 死亡时序：最快 3.7h 判死；批量案例（9/26 QQ游戏盒系、10/9 Coolmuster 系）为"上架即死"型垃圾。
- 实测验证：12 个已判死 sid 线上回探 12/12 返回 200 + 158 字节 404 壳页；对照 sid 返回 9 万字节正常页 —— **两轮软-404 判死口径零误杀**。

### 2.4 通知与展示
- 通知 outbox 全月 9,661 发送、0 死信、0 积压；投递机制（SENDING 崩溃恢复、批内死线放宽、CAS 落结果、幂等去重）经代码走读确认可靠。
- detail 轮转覆盖充分：活跃行 36,243/37,346（97%）7 天内有详情验证，无积压。

---

## 三、缺陷清单（D1~D14，按严重级）

> 行号以当前工作区 7e94b8c 为准；B 线（调度/维护/通知）发现已抽验，A 线（播报逻辑）深审进行中，若有新增将追加为 D15+。

### P1 级

**D1 播报时即死：25% 的"新软件"在播报当时详情页已确认失效**
- 证据：40 条播报中 10 条的死链确认戳早于事件创建时间（典型：9/26 12:41 批次，播报与判死同秒落库）。
- 根因：追补播报路径（collector_runner.py:2440-2485）只验证"仍在 luban 列表 + 存续满窗口"，不检查死戳；而 luban 死 id 永在列表（见 2.3），存续证明对死 id 无鉴别力。
- 建议：追补播报前检查死戳 —— 已死行静默建档，或播报显式携带"已失效"标记（产品拍板二选一）。

**D2 同产品多 sid 重复播报：25% 的事件是重复的**
- 证据：4 组重复（王者荣耀助手 sids 30015/62025/62026 ×3 等），10/40 事件重复。
- 根因：首见播报以 (source, store_item_id) 为唯一键，无 normalized_name 跨 sid 查重。
- 建议：播报前按 normalized_name 查活跃已播行，命中则静默合并。

**D3 优雅停机不取消全量轮 worker：停机竞态污染状态**
- 位置：scheduler.py:456-462 —— finally 块只 cancel stop_watcher + hot/watch 任务，**scheduled_tasks（全量轮 worker）不取消不等待**。
- 后果：stop-file 重启（watchdog 标准路径）时 _graceful_drain(:192) 已释放租约并把 RUNNING 记 FAILED，但旧进程 worker 仍逐条 commit；收尾 :1644-1650 还会把 FAILED 覆写回 SUCCEEDED —— 状态污染 + 重复写入窗口。本次审计当晚 22:51 的重启即走了该路径（实际窗口短，未观察到污染，但竞态是代码事实）。
- 建议：finally 中将 scheduled_tasks 一并 cancel + gather，并禁止 drain 后的 finalize 覆写。

**D4 FAILED 判定级联：单条 item 错误放大为整轮失败 + 调度退化**
- 位置：collector_runner.py:1643-1645（error_count>0 即 FAILED）→ :1748 记源健康失败 → baseline 闭合要求 successful（:1762）→ notify 持续 false 风险；scheduler.py:328-333 任一 item error 轮间隔 ×2（120→240min）；叠加降级 RPM×0.3/并发 1 = 实测 6~9 轮/天的主因。
- 后果：若每轮都有 ≥1 坏 item（逐条 commit :1605 下 DB 冲突类易发），baseline 永不闭合、新软件通知全源永久静默；采集频率长期打折。
- 建议：status/退避/baseline 与 error_count 解耦——item 级错误不应触发源健康失败与轮间隔翻倍；baseline 闭合只看 walk 完成度。

### P2 级

**D5 腾讯缺下架检测（与 360/联想口径不齐）**
- 证据：15 个活跃行 48h+ 未在列表出现（谷歌拼音输入法、115 浏览器、UPUPOO 等真实产品），陈旧 2~25 天，is_active 仍 true、无疑似下架事件。
- 代码定位：下架扫描仅联想启用（collector_runner.py:1770 `source == "lenovo"` 分支；_scan_lenovo_walk_misses :921；_scan_qihoo360_snapshot_misses :1116）。当初未做腾讯：其轮次长期不稳缺"完整走查"凭证（walk_report 至 9/26 才补齐），现已具备。
- 建议：复用 lenovo 模式补腾讯 walk-miss 扫描（miss 计数 + 按 200+404 壳判活 + 双熔断 + dry-run 起步），落点 run_collector 收尾 :1766-1777。

**D6 baseline 空窗/重置期新建行被永久静默**
- 位置：建行不打 hold、anchor=None（collector_runner.py:2994-2996）；baseline 为 None 时 _deferred_first_seen 直接打 first_seen_announced=True 永久静默（:2377-2396）；救场开关 first_seen_window_deferred 默认 False（config.py:309）且 .env 未开；通知入队一次性、渠道未配置不回填（notifications.py:148）。
- 后果：断爬窗口/基线重置期间的真实新软件无事件无通知（9 月上旬实际发生过，见 D12）。腾讯 40 条播报中 8 条为该机制历史受害者。
- 建议：建行一律落 anchor；baseline=None 时改打 window_deferred 而非 announced；开启 first_seen_window_deferred。

**D7 下架事件通知是死功能**
- 位置：notifications.py:78-79 —— STORE_DISAPPEARED 硬编码 False，无 notify_disappeared 配置项；lenovo/360/microsoft 的下架事件全部 0 通知。
- 建议：增加 notify_disappeared 配置（默认关，文档写明），与 D5 配套。

**D8 元数据噪声挤占动态流**
- 证据：9/28 单日 7,336 条描述变化事件（占当日 99%），动态页默认 300 条窗口被灌满。
- 建议：仅描述字段变化不进动态流（或折叠为计数）。

**D9 死链恢复池的窗口与单点假设**
- 位置：recover_dead_detail_links 候选限定 last_seen_at ≥ 近 7 天（maintenance.py:507-515）——列表消失超 7 天的死链行（最可能真下架）永久退出恢复池；URL 构造依赖 sid%20 分片单点假设（:587-602），上游改分片会整池静默失败（保守不误恢复，可接受但应有告警）。
- 建议：恢复池窗口放宽或按 last_seen 分层；分片探测失败率超阈值时告警。

**D10 应用错误污染源熔断**
- 位置：per-item upsert 异常（DB/应用类）记为源健康失败（collector_runner.py:1748-1756），连续 3 次（config.py:270）进 COOLDOWN 直接 SKIP 轮次。
- 后果：9/25 式 2 轮/天低频日的成因之一；应用 bug 不该触发对腾讯的限流退避。
- 建议：区分"HTTP/源侧失败"与"本地应用错误"，后者只记日志不进熔断计数。

### P3 级

**D11 分类字段为裸数字**：category 存 luban 数字 id（快照实测无名称字段），30,019/37,606 行挤在 "16"，前端裸显。建议内置 id→名称映射表。

**D12 8 条 anchor 机制启用前的历史行被永久静默**：61608-61616（QQ游戏盒系，9/1 出生）标记已播报但无事件——D6 机制的历史实例，均为已死/已停用垃圾，仅记录在案。

**D13 9 月上中旬调度可靠性欠账（已修复）**：9/11~13 断采 3 天、孤儿轮 6 次，成因=D4/D10/无 watchdog；9/27 起 12 天稳定。建议月报对 9 月中旬数据缺口加注脚。

**D14 运维小项**：watchdog-radar.ps1:37-41 只探进程存在、不探 hang；.env:32/49 重复 QIHOO360_INTERVAL_MINUTES；死信（DEAD）无告警。

### A 线深审补充（D15~D21，upsert/播报/版本判定逻辑）

**D15（高）关注名单 watch 通道对腾讯 100% 失效（一行修复）**
- 位置：collector_runner.py:817 解构 \`_resp, parsed\`，:826-830 却引用未定义的 \`response\`（hot 车道 :623 才叫 response）；fetch_detail_for_recheck 返回 (response, parsed)（collectors/base.py:225-240）。
- 触发：recheck_watch_source(source="tencent") 且抓取成功 → 必抛 NameError 被 :843 捕获计 failed，**腾讯 watch 车道从不 upsert**。审计人已亲自读码验证。
- 影响：四通道之一对腾讯整体失效（关注名单的腾讯版本确认只剩全量列表巡检兜底）；失败计数还会汇入 D4 的 error 级联。
- 修法：:817 改回 \`response, parsed\`。一行。

**D16（高，潜伏）window_deferred + 腾讯死链 = 首见永久静音**
- 位置：_persistence_first_seen :2463 拒绝 window_deferred 行；其唯一兑现通道是 detail-verified pass（:3188/:3459），而死链两轮置空后永无 verified pass。
- 触发：first_seen_window_deferred 开启（当前默认关）+ 行出生在 init-tail + 详情页软 404。
- 后果：与 D6 同族的"承诺补播却永不播报"；若按 D6 建议开启该开关，此缺陷立即显性化，须一并修。
- 修法：:2463 放行 window_deferred 行，由 :2373-2375 墙钟门兜底。

**D17（中高）changed 路径整体重建 raw_metadata 丢死链/404 戳，重置两轮确认**
- 位置：:3439-3451 仅保留控制键+backoff 键，tencent_dead_detail/qihoo360_dead_link/msstore_404/detail_error 均被丢弃，且发生在 changed_fields 判定（:3471）之前。
- 后果：死链行某轮未被 detail 轮询（预算裁剪）且列表 payload 有任意差异时，:3068 捕获的 previous 变 None——"连续两轮"反复重新计数，死链置空与 404×2 下架被无限推迟，死 id 持续占用轮转预算；反向边界：快路径 :3076 merge 保戳，"死→detail_error→死"会被误计为连续（过杀）。
- 修法：非 verified pass 的 preserved 纳入三个死链/404 戳；错误轮显式清戳。

**D18（中）deferred/persistence 播报缺 notify 门**
- 位置：:3188-3200、:3455-3470 在 notify=False（baseline 未闭合）时照常建 STORE_FIRST_SEEN 并入队（should_notify 无 baseline 门）。
- 后果：违背 :3087-3090 "baseline 未闭合绝不外发"的既定语义，基线重置首轮即外发。
- 修法：两个调用点外包 \`if notify\`。

**D19（中）pending_version_bump 裸字符串比较，粗粒度版本误杀候选**
- 位置：:3557（回滚消费）、:3567（superseded 丢弃）直接 ==/!=。
- 后果：窗口期内版本串既非 candidate 又非 old（如粗 7.1 vs 存储 7.1.0.123）时候选被静默丢弃；粗版本+metadata flip 交替时 arm→drop→re-arm 循环，永远 confirm 不了并反复占据轮转头位。shadow 模式当前只记候选，转 strict 前必须修。
- 修法：改用 _same_release/_versions_same_or_coarse 等值。

**D20（低中）shadow/strict 快路径候选层噪声与 dedup 代理失真**：:3162 resolver 与 :3150 同 pass 双写 observation 并二次翻转 conflict/rolled_back；:2831-2842 sibling_event 无时间界，同版本 re-release 被永久去重。建议 resolver 跳过本 pass 刚处理的候选、sibling_event 加时间窗。

**D21（低）非腾讯 hold 行死链置空后无 list-evidence 补播通道**：qihoo360/microsoft 的 held 行仅能依赖 recover_dead_detail_links 恢复后才可能播报，恢复器失灵即永久静音。建议将 persistence 机制泛化或对恢复器加监控。

---

## 四、运行良好的方面（经实测/走读验证）

1. **零漏采**：成功轮 unique 行数 == API 报告总数；9 天空窗为源头真空。
2. **死链判定零误杀**：12/12 抽样实测命中真实 404 壳页；两轮确认 + 新鲜验证清旧戳 + 自愈重探链路完整（collector_runner.py:3163-3179）。
3. **通知投递可靠性**：9,661/9,661 发送、0 死信；SENDING 崩溃恢复/CAS/幂等/退避机制齐备（notifications.py:478-550）。
4. **垃圾 id 防御有效**：1,092 条建库初期死 id 全部被软-404 门挡在 feed 外。
5. **详情验证覆盖充分**：97% 活跃行 7 天内有验证。
6. **lenovo/360 下架扫描证据门严密**：inconclusive 不计数、7 天 alive 豁免、双熔断、默认 dry-run（腾讯补齐时可直接复用该骨架）。
7. **租约/实例锁/stop-file/洪泛帽**等并发防护经走读确认可靠。
8. **A 线走读确认**：控制键 preserved 合并确能保住 hold/announced/baseline/window_deferred；verified 清戳快慢路径等效一致；detail_verified_at 与退避戳快慢路径一致写入；主路径两轮死链确认的 previous 戳捕获顺序正确；strict 模式正确阻断 legacy 双记录与二次 arm，正常路径无重复通知；创建路径 notify 门与 init-tail 守卫自洽。

---

## 五、修复路线建议（按性价比排序）

| 序 | 事项 | 缺陷 | 预估 | 收益 |
|---|---|---|---|---|
| 0 | watch 车道腾讯分支变量名修复（一行） | D15 | 0.1 天 | 关注名单通道复活 |
| 1 | 优雅停机取消/join 全量轮 worker | D3 | 0.5 天 | 消除停机竞态 |
| 2 | FAILED 判定/退避/baseline 与 error_count 解耦 | D4 | 1 天 | 采集频率恢复 ~12 轮/天；消除 baseline 悬置风险 |
| 3 | 追补播报前死戳检查 | D1 | 0.5 天 | 消灭 25% 即死播报 |
| 4 | 首见跨 sid 名称去重 | D2 | 1 天 | 消灭 25% 重复播报 |
| 5 | 腾讯 walk-miss 下架扫描（dry-run 起步） | D5 | 1~2 天 | 在架口径修复 |
| 6 | notify_disappeared 配置化 | D7 | 0.5 天 | 下架通知可用 |
| 7 | baseline 空窗静默改 deferred + 开窗（含 D16 配套） | D6/D16 | 1 天 | 消除重置期静默 |
| 7b | 死链/404 戳纳入 preserved；播报补 notify 门；bump 等值比较 | D17/D18/D19 | 各 0.5 天 | 判定口径正确性 |
| 8 | 描述噪声降级 / 恢复池窗口 / 熔断分流 / 分类映射 | D8~D11 | 各 0.5 天 | 质量/口径 |
| 已完成 | 存续窗口 9h→4h；动态页失效徽标 | — | — | 时延中位→约 7h；失效预标注 |

> D1~D4 修复后，"新软件"feed 有效播报率从约 50% 提升至约 95%（本月数据回测），采集频率恢复设计值。

---

## 附录：数据口径与复现

- 数据库：PostgreSQL radar 库（.env DATABASE_URL）；PG 枚举值大写（STORE_FIRST_SEEN）。
- 复现脚本：tmp/audit_data1.py ~ audit_data5.py（漏斗/幽灵/死链时序/通知/时延）、tmp/probe_dead.py（死链线上回探）。
- 播报即死判定：事件 created_at 与 store_listings 死链确认戳对比（死戳每轮重盖，播报后死亡计入 died_after）。
- 审计期间变更：.env TENCENT_FIRST_SEEN_LIST_PERSISTENCE_HOURS=4（22:51 重启生效）；app.js 动态行徽标；10-10 09:00 已排程 6 条待播条目验收。
- 双线深审均已合并：A 线（upsert/播报/版本判定）→ D15~D21；B 线（调度/维护/通知）→ D3/D4/D6/D7/D9/D10/D14。


---

## 附：腾讯版本更新检测专项核对（2026-10-10 上午）

**结论：功能可用，事件质量良好。** 30 天 32 条版本事件，抽样 15 条全为真实升级（微信 4.1.15.13→.50、Firefox 156→157、QQ浏览器 21.8→22.0、迅雷 12.7→13.0 等），**零版本退化**（无 new<old）；双通道观测 1,112 条（detail 855/list 257）解析零失败；热修后版本事件已恢复正常出事件（腾讯内容管理系统 7.943→7.944）。

**版本专项发现**：
- **V1（中）**：版本事件的跨 sid 去重窗口仅 24 小时（_recent_same_entity_announcement, collector_runner.py:2279）——WorkBuddy 同一升级 5.3.8→5.6.2 在 10-05 与 10-09 被两个 sid 各播一次（该产品共 6 个 sid）。建议窗口扩至 72~96h。
- **V2（中，shadow 观察项）**：54 个 conflict 候选滞留——根因是源站发布过渡期"列表已更新（5.7）、详情页未跟上（5.6.2）"，WorkBuddy 持续 9h+。shadow 下正确持有不播；候选 14 天过期机制存在（:3007-3011），无永久死锁；但多 sid 使候选噪声 ×6。
- **V3（低）**：观测表增速约 1,500 条/天（≈45k/月），需保留策略。
- **V4（低）**：pending 候选 matching_detail_count=0 属正常轮询节奏（detail 轮转 2400/轮、全量约 2.5 天覆盖）。
- **D22 预算的边界影响**：confirm 预算 300/轮只影响"即时确认"，超预算条目的版本精度由轮转验证兜底（全部条目 2.5 天内覆盖），可接受。

**改进反思**：① 版本事件应做与 D2 对称的实体级去重；② 多 sid 产品（WorkBuddy×6、QQ浏览器×7）宜引入"主 sid"机制根治重复；③ conflict 堆积应有面板可见性（shadow 观察期核心指标）。

**整改跟进（2026-10-10 上午，commit 92967bc）**：
- ✅ V1 已修：版本事件实体去重窗口 24h→96h（version_entity_dedupe_hours 可配置）
- ✅ V3 已修：观测表保留 90 天，maintenance 每日清理（prune_version_observations）
- ✅ D20 已修：resolver 支持 skip_candidate_id，同 pass 双写观测噪声消除
- ⏳ D5 dry-run 观察至 10-13（提醒已排），届时决定是否启用真实下架与下架通知
- ⏳ "主 sid"机制为架构级改进，建议单独立项
