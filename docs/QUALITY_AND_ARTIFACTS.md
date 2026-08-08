# 质量门禁、异常复核与制品验证

## 1. 为什么需要质量门禁

多来源版本监控最危险的错误不是“晚发现几分钟”，而是低可信页面、测试通道、版本字符串误解析或商店离群数据被直接写成正式最新版并推送。V6 在证据融合之后增加一层可解释风险评估。

以下信号会提高风险：

- 只有单一弱来源；
- 软件身份匹配度低；
- 候选来源之间存在可信冲突；
- 主版本出现异常大跨度；
- 候选是预发布或草稿版本；
- 缺少原始证据 URL；
- 下载制品没有可核验摘要；
- 最终融合置信度不足。

风险分达到 `REVIEW_RISK_THRESHOLD` 后：

1. 保存本次 `MonitoringCheck` 和全部 `VersionObservation`；
2. 创建 `UpdateReviewCase`；
3. 不修改软件当前版本；
4. 不创建正式更新事件；
5. 不发送版本更新通知；
6. 管理员在“质量与复核”页面批准、拒绝或忽略。

批准操作在数据库事务内更新版本、创建正式事件并写入通知 Outbox。复核决定和备注进入审计日志。

## 2. 风险算法

算法标识：`update-risk-v1.0`。

输出：

- `risk_score`：0–100；
- `severity`：low / medium / high / critical；
- `requires_review`；
- 逐项 `reasons`，包含代码、权重和可读解释。

默认阈值：

```dotenv
REVIEW_ENABLED=true
REVIEW_RISK_THRESHOLD=45
REVIEW_HIGH_RISK_THRESHOLD=60
REVIEW_CRITICAL_RISK_THRESHOLD=75
REVIEW_EXPIRY_DAYS=30
```

该分数用于工作流门禁，不等同于恶意软件判定，也不应被解释为安全认证。

## 3. 制品静态验证

管理员可从复核案件或软件详情创建制品验证任务。系统：

- 对每次重定向执行 SSRF 安全检查；
- 只允许配置的 HTTP/HTTPS 端口；
- 限制响应体积、重定向次数和超时；
- 流式下载并计算 SHA-256；
- 与来源给出的期望 SHA-256 比较；
- 提取文件名、Content-Type、体积；
- Windows 节点使用 `Get-AuthenticodeSignature` 读取 Authenticode 状态、签名者和证书指纹；
- Windows 节点读取 FileVersion、ProductName、CompanyName；
- 将签名发布者与软件库发布者做保守匹配；
- 永不执行下载的安装包。

Linux Worker 可以完成下载、大小和 SHA-256 验证；需要 Authenticode 时选择 Windows 节点或在后台点击“Windows 复验”。

默认配置：

```dotenv
ARTIFACT_DIR=/app/data/artifacts
ARTIFACT_MAX_BYTES=536870912
ARTIFACT_TIMEOUT_SECONDS=120
ARTIFACT_ALLOWED_PORTS=[80,443]
ARTIFACT_WORKER_CONCURRENCY=2
ARTIFACT_RETENTION_DAYS=14
```

制品原文件按保留策略删除，哈希、签名结果、证据 URL、错误与审计记录继续保留。

## 4. 状态

复核：

```text
pending → approved / rejected / ignored / expired
```

制品：

```text
queued → downloading → verified
                    └→ failed
```

`verified` 仅表示配置的静态检查执行成功；未签名文件、签名有效但发布者不匹配、或缺少期望哈希仍需要人工判断。

## 5. API

```text
GET  /api/v1/quality/summary
GET  /api/v1/quality/reviews
GET  /api/v1/quality/reviews/{id}
POST /api/v1/quality/reviews/{id}/approve
POST /api/v1/quality/reviews/{id}/reject
POST /api/v1/quality/reviews/{id}/ignore
GET  /api/v1/quality/artifacts
POST /api/v1/quality/artifacts
POST /api/v1/quality/artifacts/{id}/retry
```

写接口要求 Owner/Admin 和 CSRF；Bearer/API Key 客户端按现有安全模型处理。

## 6. 边界

- Authenticode 有效说明 Windows 信任验证成功、文件自签名后未被篡改，并不自动证明软件没有恶意行为。
- SHA-256 一致只证明下载内容与已知摘要一致。
- 系统不执行安装包，因此不是动态沙箱。
- 后续可增加 YARA、AV 多引擎、SBOM、Sigstore/SLSA provenance，但这些不应阻塞当前更新监控主链路。
