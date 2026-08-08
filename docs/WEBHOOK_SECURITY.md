# Webhook 签名与防重放

## 1. 签名格式

通用 Webhook 使用规范化 JSON 字节作为请求体，并发送：

```text
X-Radar-Timestamp: 1722924000
X-Radar-Delivery: <event-id-or-derived-id>
X-Radar-Signature: v1=<hex-hmac-sha256>
```

签名输入：

```text
timestamp + "." + raw_request_body
```

密钥优先使用渠道级 `signing_secret`，否则使用全局 `WEBHOOK_SIGNING_SECRET`。

## 2. 接收端必须验证

1. 使用原始请求体，不要先反序列化再重新编码；
2. 计算 HMAC-SHA256 并使用恒定时间比较；
3. 拒绝超过允许时间窗口的时间戳；
4. 持久化 `X-Radar-Delivery`，拒绝重复 ID；
5. 先完成必要的持久化，再返回 2xx；
6. 始终使用 HTTPS。

项目提供参考接收器：

```bash
export RADAR_WEBHOOK_SECRET='replace-me'
uvicorn examples.webhook_receiver:app --host 0.0.0.0 --port 9000
```

示例为了便于阅读使用进程内缓存。生产环境应使用 Redis 或数据库唯一约束保存 delivery ID，并配置过期策略。

## 3. 配置

```dotenv
WEBHOOK_SIGNING_SECRET=replace-with-a-long-random-secret
```

渠道配置也可以单独设置签名密钥，以便独立轮换和隔离接收方。

## 4. 轮换建议

当前 MVP 每个渠道保存一个活动密钥。轮换时：

1. 在接收端短期同时接受旧密钥和新密钥；
2. 更新 Radar 渠道配置；
3. 验证测试投递；
4. 删除旧密钥。

后续可扩展 `kid` 和双密钥窗口，但不是当前非商业化 MVP 的启动依赖。
