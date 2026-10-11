# 公网部署指南（单租户）

当前部署与隔离验收见 [AUDIT_20261011.md](AUDIT_20261011.md)。

本项目定位单租户自托管。以下 checklist 面向把本机 Windows 部署暴露到公网（或迁移到云服务器）的场景。**按顺序执行**。

## 0. Cloudflare Tunnel 快速公网暴露（无服务器，推荐首选）

不需要云服务器：本机运行完整服务栈（`scripts\start-windows.ps1`），通过
Cloudflare Tunnel 把 `127.0.0.1:8000` 暴露到公网，HTTPS 由 Cloudflare 边缘终结。

### 0.1 安装 cloudflared

```powershell
winget install --id Cloudflare.cloudflared --accept-source-agreements --accept-package-agreements
# 安装后可执行文件在 C:\Program Files (x86)\cloudflared\cloudflared.exe
```

### 0.2 临时隧道（验证用，无需账号/域名）

```powershell
& "C:\Program Files (x86)\cloudflared\cloudflared.exe" tunnel --url http://127.0.0.1:8000 --no-autoupdate
```

- 输出会给出形如 `https://xxx.trycloudflare.com` 的随机域名
- `.env.example` 默认只允许 `localhost` 和 `127.0.0.1`；测试临时隧道时需将实际生成的域名加入 `TRUSTED_HOSTS`，避免放行所有随机隧道。
- 注意：域名随机、重启隧道后变化、无 uptime 保证，仅用于验证；**不要用于正式使用**

### 0.3 正式命名隧道（绑定自己的域名）

前置条件：一个域名，并将 nameserver 托管到 Cloudflare（免费，Cloudflare Registrar 或任意注册商均可）。

```powershell
# 1) 浏览器登录 Cloudflare 授权本机
& "C:\Program Files (x86)\cloudflared\cloudflared.exe" tunnel login

# 2) 创建命名隧道（输出 tunnel ID 与凭据文件路径）
& "C:\Program Files (x86)\cloudflared\cloudflared.exe" tunnel create radar

# 3) 绑定 DNS：radar.example.com -> 隧道
& "C:\Program Files (x86)\cloudflared\cloudflared.exe" tunnel route dns radar radar.example.com

# 4) 写配置 ~\.cloudflared\config.yml
#    tunnel: <TUNNEL_ID>
#    credentials-file: C:\Users\<你>\.cloudflared\<TUNNEL_ID>.json
#    ingress:
#      - hostname: radar.example.com
#        service: http://127.0.0.1:8000
#      - service: http_status:404

# 5) 安装为 Windows 服务（开机自启，随系统常驻）
& "C:\Program Files (x86)\cloudflared\cloudflared.exe" service install

# 6) 更新 .env 并重启服务栈
#    TRUSTED_HOSTS=["localhost","127.0.0.1","radar.example.com"]
#    DASHBOARD_BASE_URL=https://radar.example.com
#    COOKIE_SECURE=true
#    ENVIRONMENT=production
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\start-windows.ps1
```

此时 Caddy 不再需要（TLS 由 Cloudflare 终结），API 保持 `127.0.0.1:8000`
回环绑定即可，公网永远接触不到源端口。

### 0.4 边界

- 隧道依赖本机在线：本机关机则服务不可达
- 临时隧道域名无鉴权（谁拿到 URL 都能访问登录页，登录仍需密码）
- Cloudflare 在大陆访问质量不稳定；目标用户在国内需评估国内云 + 备案方案

## 1. 配置强校验（启动前）

`.env` 中必须设置（生产环境配置不通过会直接拒绝启动）：

```
ENVIRONMENT=production
APP_SECRET_KEY=<至少 32 位随机值>
FIELD_ENCRYPTION_KEY=<另一组随机值>
BOOTSTRAP_ADMIN_PASSWORD=<强密码>
COOKIE_SECURE=true
TRUSTED_HOSTS=你的域名,127.0.0.1
DASHBOARD_BASE_URL=https://你的域名
```

生成随机值的命令：`.venv\Scripts\python.exe -c "import secrets; print(secrets.token_urlsafe(48))"`

注意：`ENVIRONMENT=production` 还会关闭 `/docs` 接口，并在配置不合格时阻止启动。

## 2. HTTPS（Caddy 已就绪）

`deploy/Caddyfile` 已配置自动 TLS、HSTS、gzip 反代：

```
{$RADAR_DOMAIN:localhost} {
    encode zstd gzip
    reverse_proxy api:8000
    header { Strict-Transport-Security ... }
}
```

- 域名解析到公网 IP 后，`RADAR_DOMAIN=你的域名` 启动 Caddy 即可自动签发证书
- Windows 启动脚本与 Compose 的宿主 API 端口均默认绑定 `127.0.0.1:8000`，公网入口由 Caddy 或隧道提供 HTTPS。

## 3. 网络边界

| 端口 | 默认绑定 | 公网策略 |
|---|---|---|
| 8000（API） | 127.0.0.1 | 仅允许本机反向代理访问，防火墙不放行公网直连 |
| 4222（NATS） | 127.0.0.1 | 不暴露公网 |
| 8222（NATS 监控） | 127.0.0.1 | 不暴露公网 |
| 5432（PostgreSQL，如用） | 私网 | 不暴露公网 |

Windows 防火墙只放行 80/443（Caddy）。

## 4. 凭据轮换

- 首次登录后立即修改管理员密码（改密会注销所有已登录会话，属预期行为）
- 如配置了 API Key / Webhook 签名密钥，定期轮换
- NATS 凭据在 `.env` 中成对修改（`NATS_PASSWORD` + `NATS_WORKER_PASSWORD`，两个密码必须不同）；双角色权限模板见 `deploy/nats.conf`（`radar_system` 发布任务、`radar_worker` 仅消费任务且无法发布），Docker 与 Windows 本地栈共用该模板

## 5. 运维

- 启动：`scripts\start-windows.ps1`；停止：`scripts\stop-windows.ps1`
- 监控：运行监控页（运行监控 → 复制诊断信息）可查看全部服务心跳；`/metrics` 配置 `ADMIN_API_KEY` 后需 Bearer 认证
- 备份：PostgreSQL 数据卷、NATS JetStream 数据卷、`snapshots/`、`imports/`、`artifacts/`，以及退休微软来源的独立归档。`data/radar.db` 只是一份旧 SQLite 样本，不能替代 PostgreSQL 备份；恢复后必须在隔离副本上演练。
- 升级：`git pull`（如用 git）→ 重启脚本（自动执行 alembic 迁移）

## 6. 已知边界（单租户可接受，公网注意）

- NATS 凭据按角色区分（`deploy/nats.conf` 双账号：worker 无法发布任务/事件；同一 worker 角色内各组件互不区分，共享一个 worker 账号）
- 登录页无密码找回流程（忘记密码需运维重置数据库）
- 360、腾讯和联想采集遵守来源冷却与 robots 规则，频率受控；微软来源已 retired，不再进行在线采集。
- DNS rebinding 极小时间窗（面向公网注册环境可叠加出站代理）