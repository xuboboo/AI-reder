# API 示例

本机 Base URL 为 `http://127.0.0.1:8000/soft`，正式 Base URL 为 `https://radar.ydsdoa.cn/soft`。下面示例假设使用浏览器登录 Cookie。脚本集成建议在后台创建 API Key，并使用项目 OpenAPI 页面确认认证头格式。

## 下载导入模板

```bash
curl -b cookies.txt -o template.xlsx \
  http://127.0.0.1:8000/soft/api/v1/library/import-template.xlsx
```

## 上传 Excel

```bash
curl -b cookies.txt \
  -H "X-CSRF-Token: <csrf-token>" \
  -F "file=@software.xlsx" \
  "http://127.0.0.1:8000/soft/api/v1/library/imports?default_interval_minutes=360&check_after_import=true"
```

返回 `202 Accepted`：

```json
{
  "id": "...",
  "task_id": "...",
  "filename": "software.xlsx",
  "status": "queued"
}
```

## 手工添加软件

```bash
curl -b cookies.txt \
  -H "Content-Type: application/json" \
  -H "X-CSRF-Token: <csrf-token>" \
  -d '{
    "name":"Visual Studio Code",
    "publisher":"Microsoft",
    "official_url":"https://code.visualstudio.com",
    "source_type":"github",
    "source_ref":"microsoft/vscode",
    "check_interval_minutes":360,
    "priority":90,
    "notify_on_update":true,
    "check_now":true
  }' \
  http://127.0.0.1:8000/soft/api/v1/library/items
```

## 查询软件库

```bash
curl -b cookies.txt \
  "http://127.0.0.1:8000/soft/api/v1/library/items?q=Visual&limit=100&offset=0"
```

## 立即检查单个软件

```bash
curl -b cookies.txt \
  -H "X-CSRF-Token: <csrf-token>" \
  -X POST \
  http://127.0.0.1:8000/soft/api/v1/library/items/<item-id>/check
```

## 全库检查

```bash
curl -b cookies.txt \
  -H "X-CSRF-Token: <csrf-token>" \
  -X POST \
  http://127.0.0.1:8000/soft/api/v1/library/check-all
```

接口返回一个后台编排任务 ID，不会等待所有软件检查完成。

## 名称搜索最新版本

```bash
curl -b cookies.txt \
  -H "Content-Type: application/json" \
  -H "X-CSRF-Token: <csrf-token>" \
  -d '{"query":"Visual Studio Code","publisher":"Microsoft","source_type":"auto"}' \
  http://127.0.0.1:8000/soft/api/v1/search/resolve
```

轮询：

```bash
curl -b cookies.txt \
  http://127.0.0.1:8000/soft/api/v1/search/requests/<request-id>
```

## 查询溯源历史

```bash
curl -b cookies.txt \
  http://127.0.0.1:8000/soft/api/v1/library/items/<item-id>/history
```

返回：

- `checks`：每次检查；
- `observations`：所有版本观察和评分；
- `events`：确认的版本更新事件。

## 查询任务

```bash
curl -b cookies.txt \
  "http://127.0.0.1:8000/soft/api/v1/tasks?status=failed&limit=100"
```

## 重试任务

```bash
curl -b cookies.txt \
  -H "X-CSRF-Token: <csrf-token>" \
  -X POST \
  http://127.0.0.1:8000/soft/api/v1/tasks/<task-id>/retry
```

## 服务心跳

```bash
curl -b cookies.txt \
  http://127.0.0.1:8000/soft/api/v1/system/runtime-health
```

## 来源健康与冷却

查询全部来源：

```bash
curl -b cookies.txt http://127.0.0.1:8000/soft/api/v1/source-states
```

查询 24 小时健康汇总：

```bash
curl -b cookies.txt \
  "http://127.0.0.1:8000/soft/api/v1/source-health/tencent/summary?hours=24"
```

立即执行业务探测：

```bash
curl -b cookies.txt \
  -H "X-CSRF-Token: <csrf-token>" \
  -X POST \
  http://127.0.0.1:8000/soft/api/v1/source-health/tencent/probe
```

手工冷却 60 分钟：

```bash
curl -b cookies.txt \
  -H "Content-Type: application/json" \
  -H "X-CSRF-Token: <csrf-token>" \
  -d '{"minutes":60,"reason":"人工降低来源压力"}' \
  http://127.0.0.1:8000/soft/api/v1/source-health/tencent/cooldown
```

进入半开探测：

```bash
curl -b cookies.txt \
  -H "X-CSRF-Token: <csrf-token>" \
  -X POST \
  http://127.0.0.1:8000/soft/api/v1/source-health/tencent/half-open
```

调整访问策略：

```bash
curl -b cookies.txt \
  -H "Content-Type: application/json" \
  -H "X-CSRF-Token: <csrf-token>" \
  -X PATCH \
  -d '{"base_rpm_limit":4,"base_concurrency":1,"failure_threshold":3,"success_threshold":2,"max_cooldown_seconds":86400}' \
  http://127.0.0.1:8000/soft/api/v1/source-health/tencent/policy
```

停用、维护或恢复：

```bash
curl -b cookies.txt -H "Content-Type: application/json" -H "X-CSRF-Token: <csrf-token>" -X POST \
  -d '{"reason":"parser-upgrade"}' \
  "http://127.0.0.1:8000/soft/api/v1/source-health/tencent/mode/maintenance"

curl -b cookies.txt -H "Content-Type: application/json" -H "X-CSRF-Token: <csrf-token>" -X POST \
  -d '{"reason":"maintenance-complete"}' \
  "http://127.0.0.1:8000/soft/api/v1/source-health/tencent/mode/healthy"
```

## 运行监控

管理员查看 24 小时综合状态：

```bash
curl -b cookies.txt \
  'http://127.0.0.1:8000/soft/api/v1/system/monitoring/summary?hours=24'
```

读取 30 分钟桶的运行趋势：

```bash
curl -b cookies.txt \
  'http://127.0.0.1:8000/soft/api/v1/system/monitoring/timeline?hours=24&bucket_minutes=30'
```

返回内容包括服务实例、任务队列、通知、来源、数据库、NATS JetStream、综合告警和总体状态。

## V6 质量复核

```bash
curl -b cookies.txt \
  'http://127.0.0.1:8000/soft/api/v1/quality/reviews?status=pending'
```

批准候选：

```bash
curl -X POST -b cookies.txt \
  -H "X-CSRF-Token: $CSRF" \
  -H 'Content-Type: application/json' \
  -d '{"note":"已核对官方来源与安装包签名"}' \
  http://127.0.0.1:8000/soft/api/v1/quality/reviews/REVIEW_ID/approve
```

拒绝误报：

```bash
curl -X POST -b cookies.txt \
  -H "X-CSRF-Token: $CSRF" \
  -H 'Content-Type: application/json' \
  -d '{"note":"商店页面版本字段解析错误"}' \
  http://127.0.0.1:8000/soft/api/v1/quality/reviews/REVIEW_ID/reject
```

## V6 制品验证

```bash
curl -X POST -b cookies.txt \
  -H "X-CSRF-Token: $CSRF" \
  -H 'Content-Type: application/json' \
  -d '{
    "url":"https://vendor.example/download/app.exe",
    "expected_sha256":"0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
    "library_item_id":"ITEM_ID",
    "review_case_id":"REVIEW_ID",
    "prefer_windows":true
  }' \
  http://127.0.0.1:8000/soft/api/v1/quality/artifacts
```

## V6 Webhook 验证

发送端请求头：

```text
X-Radar-Timestamp
X-Radar-Delivery
X-Radar-Signature: v1=<HMAC-SHA256>
```

参考接收器：`examples/webhook_receiver.py`。完整规则见 `docs/WEBHOOK_SECURITY.md`。

## 开放数据 API（/api/v1/open）

面向外部系统（下载站、看板等）的**只读目录查询接口**。与内部接口的区别：

- 认证只认 API Key：`X-API-Key: psr_...` 或 `Authorization: Bearer psr_...`，不接受登录 Cookie。
- Key 需具备 `catalog:read` scope（`full` 为超集）；scoped Key 调用任何内部接口都会被 403 拒绝。
- 每个 Key 默认每小时 1200 次调用（`OPEN_API_RATE_LIMIT_PER_HOUR` 可调，0 为不限）；超限返回 `429` 与 `Retry-After` 秒数。
- 所有列表接口返回统一 envelope：`{"total", "limit", "offset", "items"}`。
- 只暴露全局目录（active 来源、active 条目）；监控软件库等 workspace 私有数据不在开放面内。
- OpenAPI schema 见 `/soft/openapi.json`（`API_DOCS_ENABLED=false` 可关闭）；认证头格式以 schema 里的 `APIKeyHeader` 为准。

创建只读 Key（Owner/Admin，后台 → 团队 → 创建 API Key，权限选「只读目录」）：

```bash
curl -X POST -b cookies.txt \
  -H "X-CSRF-Token: $CSRF" \
  -H 'Content-Type: application/json' \
  -d '{"name":"下载站集成","scope":"catalog:read"}' \
  http://127.0.0.1:8000/soft/api/v1/api-keys
```

查询目录条目（分页 + 过滤）：

```bash
curl -H "X-API-Key: psr_..." \
  "http://127.0.0.1:8000/soft/api/v1/open/listings?q=会议&source=tencent&limit=50&offset=0"
```

条目详情（含描述、系统要求）：

```bash
curl -H "X-API-Key: psr_..." \
  http://127.0.0.1:8000/soft/api/v1/open/listings/<listing-id>
```

条目版本事件历史 / 全局事件流：

```bash
curl -H "X-API-Key: psr_..." \
  "http://127.0.0.1:8000/soft/api/v1/open/listings/<listing-id>/events?event_type=store_version_changed"

curl -H "X-API-Key: psr_..." \
  "http://127.0.0.1:8000/soft/api/v1/open/events?source=lenovo&since=2026-10-18T00:00:00Z"
```

归一软件实体与来源健康：

```bash
curl -H "X-API-Key: psr_..." "http://127.0.0.1:8000/soft/api/v1/open/software?q=会议"
curl -H "X-API-Key: psr_..." "http://127.0.0.1:8000/soft/api/v1/open/sources"
```

错误响应带机器可读码：`404` → `{"detail":{"code":"listing_not_found",...}}`，未知来源 → `{"detail":{"code":"unknown_source",...}}`；无效/缺失 Key 返回 `401` 并附 `WWW-Authenticate: ApiKey`。
