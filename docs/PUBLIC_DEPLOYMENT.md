# 公网部署指南（单租户）

本项目定位单租户自托管。以下 checklist 面向把本机 Windows 部署暴露到公网（或迁移到云服务器）的场景。**按顺序执行**。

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
- 推荐把 api 绑定改为仅 `127.0.0.1:8000`（`start-windows.ps1` 默认 0.0.0.0，公网直接暴露 8000 端口无 TLS——必须由 Caddy/反向代理承接）

## 3. 网络边界

| 端口 | 默认绑定 | 公网策略 |
|---|---|---|
| 8000（API） | 0.0.0.0 | **只允许 Caddy 反向代理访问**，防火墙不放行公网直连 |
| 4222（NATS） | 127.0.0.1 | 不暴露公网 |
| 8222（NATS 监控） | 127.0.0.1 | 不暴露公网 |
| 5432（PostgreSQL，如用） | 私网 | 不暴露公网 |

Windows 防火墙只放行 80/443（Caddy）。

## 4. 凭据轮换

- 首次登录后立即修改管理员密码（改密会注销所有已登录会话，属预期行为）
- 如配置了 API Key / Webhook 签名密钥，定期轮换
- NATS 凭据在 `data/nats/nats.conf`（双角色：`radar_system` 发布任务、`radar_worker` 消费任务）与 `.env` 中成对修改

## 5. 运维

- 启动：`scripts\start-windows.ps1`；停止：`scripts\stop-windows.ps1`
- 监控：运行监控页（运行监控 → 复制诊断信息）可查看全部服务心跳；`/metrics` 配置 `ADMIN_API_KEY` 后需 Bearer 认证
- 备份：`data/radar.db`（SQLite）+ `data/snapshots/`；备份恢复后实际演练一次
- 升级：`git pull`（如用 git）→ 重启脚本（自动执行 alembic 迁移）

## 6. 已知边界（单租户可接受，公网注意）

- NATS 凭据单份共享（已做双角色 subject 隔离，但同一角色内组件互不区分）
- 登录页无密码找回流程（忘记密码需运维重置数据库）
- 360/腾讯采集遵守来源冷却与 robots 规则，频率受控
- DNS rebinding 极小时间窗（面向公网注册环境可叠加出站代理）