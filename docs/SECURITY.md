# 安全说明

## 已实现

- Argon2 密码哈希。
- JWT 登录令牌存放于 HttpOnly Cookie；令牌含版本号，修改密码后旧令牌立即失效。
- CSRF 双提交校验（全部写操作，含 library 模块）。
- 登录失败窗口限流（数据库共享，多 Worker 生效），失败登录写审计。
- Owner/Admin/Viewer 工作区权限（单租户部署时可忽略租户维度）。
- API Key 只保存 SHA-256，明文只显示一次。
- API Key 按权限域（scope）分级：`full` 继承创建者访问内部全部接口（历史行为）；`catalog:read` 只能调用 `/api/v1/open` 开放数据接口，访问任何内部端点被 403 拒绝。开放数据接口另有按 Key 的每小时调用配额（`OPEN_API_RATE_LIMIT_PER_HOUR`，0 不限），超限返回 429 + Retry-After，计数含被拒请求且独立提交（Handler 失败不回滚计数，配额组件故障时放行）。
- 通知渠道密钥使用 Fernet 加密后入库。
- 审计日志记录登录（含失败）和关键变更。
- Trusted Host、CSP、X-Frame-Options、Referrer-Policy 和 Permissions-Policy。
- 生产环境启动强校验（默认密钥/弱密码/非 HTTPS/通配 Host 直接拒绝启动）。
- Docker 非 root 用户和 `no-new-privileges`。
- 导入文件随机命名、扩展名/大小/行数限制、xlsx zip-bomb 预检。
- CSV 导出公式注入缓解。
- HTTP 请求超时、最大响应大小和有限重试。
- 用户配置版本正则受长度限制 + 正则引擎超时（防 ReDoS）。
- NATS 用户密码认证 + subject 权限白名单 + **dispatcher/worker 双角色隔离**（Worker 无法发布任务，也无法订阅事件；权限模板：`deploy/nats.conf`）。
- 采集租约、任务租约均校验持有者（防并发覆盖）。
- 外链 URL 前端协议白名单（拒绝 javascript:/data: 等）。

## 上线前必须做

- 替换所有 `CHANGE_ME`。
- `APP_SECRET_KEY`、`FIELD_ENCRYPTION_KEY`、数据库和 NATS 密码使用不同随机值。
- 使用 HTTPS，设置 `COOKIE_SECURE=true`。
- 限制 `TRUSTED_HOSTS`。
- NATS 4222 和 PostgreSQL 5432 仅在私网开放。
- 为 Windows Worker 使用 VPN、WireGuard、Tailscale 或受控 VPC。
- 限制 `/metrics` 和 NATS 8222 监控端口访问。
- 定期轮换通知 Token、API Key 和管理员密码。
- 数据库和备份采用静态加密。
- 对备份恢复做实际演练。

## SSRF 与外部 URL

自定义 JSON、Appcast 和 HTML 来源默认执行以下限制：

- 只允许 HTTP/HTTPS；
- 禁止 URL 用户名和密码；
- 禁止 localhost、`.local`、环回、私网、链路本地、保留和云元数据地址；
- 默认只允许 80/443；
- DNS 解析结果必须全部是公网地址；
- 每一次 HTTP 重定向都会重新校验；
- 响应大小和重定向次数受限。

内网自部署确实需要监控内部 Feed 时，可显式设置 `ALLOW_PRIVATE_SOURCE_URLS=true`，并通过 `CUSTOM_SOURCE_ALLOWED_PORTS` 限定端口。该开关会扩大攻击面，只应在受控工作区和隔离网络中使用。

DNS 校验与真实连接之间仍存在极小的 DNS rebinding 时间窗口；面向完全不受信任的公共注册环境时，建议再使用独立出站代理、固定解析和网络层 egress 策略。

## GitHub 候选

名称搜索得到的 GitHub 仓库只标记为候选。只有管理员明确配置仓库或建立官网/发布者关系后，才应当提升官方信任等级。

## 商店页面

腾讯和 360 采集器只应低频、增量运行，遵守 robots 规则和适用条款。不要重新分发安装包或大规模复制页面内容。

## 来源冷却与访问边界

来源健康模块的目标是减少请求和保护双方系统：

- 每个来源独立 RPM、并发和每日策略；
- 所有分布式 Worker 共享冷却状态；
- 429 遵循 `Retry-After`；
- 403、验证码和 robots 禁止不做自动代理轮换；
- 冷却结束通过半开探测和渐进恢复；
- User-Agent 应包含真实产品标识和可联系邮箱；
- 管理员强制恢复仍会经过来源门禁和审计记录。

项目不实现住宅代理池、验证码破解、浏览器指纹伪装或明确封禁后的自动 IP 轮换。

## V6 质量与供应链边界

### 复核写操作

复核批准、拒绝、忽略以及制品创建/重试同时要求 Owner/Admin 权限与 CSRF 校验。Bearer/API Key 客户端沿用非 Cookie CSRF 例外，但仍受角色权限约束。

### 制品下载

- 每次跳转重新执行 SSRF 校验；
- 默认只允许 80/443；
- 禁止环回、私网、链路本地、保留地址和云元数据地址；
- 限制响应体积、超时和跳转次数；
- 文件保存到非公开目录；
- 永不执行下载文件；
- Windows 验证读取 Authenticode 和版本资源，不加载目标程序。

有效签名和哈希一致都不是“无恶意代码”证明。它们用于确认完整性、发布者身份线索和来源一致性。

### Webhook

通用 Webhook 使用 HMAC-SHA256 对 `timestamp + "." + raw_body` 签名。接收端必须使用恒定时间比较、检查时间窗，并保存 Delivery ID 防止重放。只发送时间戳和 ID 不会自动让任意接收端具备防重放能力，因此项目附带参考验证器，生产环境需使用持久化去重存储。

### 指标

数据库 Prometheus 快照不输出 workspace ID、URL、软件名、错误正文、数据库 URL 或密钥。诊断页面仍可能包含主机名和服务拓扑，发送给第三方前需要人工脱敏。
