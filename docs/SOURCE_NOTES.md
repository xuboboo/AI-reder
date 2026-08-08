# 数据源说明

检查日期：2026-08-06。

## WinGet / Microsoft Store

官方文档：

- https://learn.microsoft.com/en-us/windows/package-manager/winget/search
- https://learn.microsoft.com/en-us/windows/package-manager/winget/show
- https://learn.microsoft.com/en-us/windows/package-manager/winget/source

项目通过官方 WinGet 客户端查询 `winget` 和 `msstore` 来源。WinGet 支持按名称、ID 和来源筛选；单次 `--count` 上限为 1000。关键词分片能扩大 Microsoft Store 候选覆盖，但不能证明完整枚举整个 Store。

## GitHub

官方文档：

- https://docs.github.com/en/rest/releases/releases
- https://docs.github.com/en/rest/search/search
- https://docs.github.com/en/rest/using-the-rest-api/rate-limits-for-the-rest-api
- https://docs.github.com/en/rest/using-the-rest-api/best-practices-for-using-the-rest-api

明确配置的 `owner/repo` 使用 Latest Release API。名称搜索使用 Repository Search 生成低信任候选。推荐配置 `GITHUB_TOKEN` 并遵守速率限制和条件请求最佳实践。

## NATS JetStream

官方文档：

- https://docs.nats.io/nats-concepts/jetstream/streams
- https://docs.nats.io/nats-concepts/jetstream/consumers
- https://docs.nats.io/using-nats/developer/develop_jetstream

项目使用 WorkQueue stream、Pull Consumer、显式 ACK、`MaxAckPending` 和任务心跳。

## PostgreSQL

官方文档：

- https://www.postgresql.org/docs/current/sql-select.html

Dispatcher 和 Scheduler 使用 `FOR UPDATE SKIP LOCKED`，让多个实例领取不同任务行而不是互相等待。

## 通知

- 飞书机器人：https://open.feishu.cn/document/client-docs/bot-v3/add-custom-bot
- Telegram Bot API：https://core.telegram.org/bots/api
- ntfy：https://docs.ntfy.sh/publish/

## 腾讯与 360

默认入口：

- https://pc.qq.com/category/c0.html
- https://open.soft.360.cn/newest.php

它们是 HTML 采集来源，不是稳定数据 API。应保持低请求频率、遵守 robots、保留解析样本和原始证据，并在页面结构变化时更新解析器。
