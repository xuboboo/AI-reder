# 公网部署指南（单租户）

**本次应用宝每日Excel导入功能上线，请按 [应用宝部署与使用](YINGYONGBAO_DEPLOYMENT.md) 执行。** 其中包含一次性升级命令、生产验收、每天网页导入、同事独立接口和故障处理；本页继续说明通用公网入口配置。

维护日期：2026-10-27，依据当前仓库的 Compose、启动脚本、配置校验和 API 文档代码。先完成[部署手册](DEPLOYMENT.md)的本机安装与业务验收，再配置公网入口；[运维手册](OPERATIONS.md)负责备份、升级和恢复。历史审计结果不代表当前公网可用性。

本项目定位单租户自托管。以下 checklist 面向把本机 Windows 部署暴露到公网（或迁移到云服务器）的场景。**按顺序执行**。

空白云服务器从零安装请先按[Linux 服务器部署](SERVER_DEPLOYMENT.md)执行；本页专门说明公网入口与应用安全配置。

## 0. 选择公网入口

- 服务器直连：域名解析到服务器，使用 Compose 的 Caddy，开放 80/443，适用于固定服务器入口。
- 本机隧道：本机保持在线，通过 Cloudflare Tunnel 转发到回环 API。临时域名仅用于验证；长期使用应单独配置命名隧道、固定域名及常驻运行身份。

两种方式均需设置正式访问域名、Secure Cookie 和可信代理。Docker 内置 Caddy 与原生 Windows 的代理入口不同，不能在 Windows 上直接使用 Caddyfile 中的 `api:8000` 容器主机名。

## 1. Cloudflare Tunnel 验证路径

不需要云服务器：本机运行完整服务栈（`scripts\start-windows.ps1`），通过
Cloudflare Tunnel 把 `127.0.0.1:8000` 暴露到公网，HTTPS 由 Cloudflare 边缘终结。

### 安装前置

```powershell
Test-Path "C:\Program Files (x86)\cloudflared\cloudflared.exe"
```

当前 `scripts/start-tunnel.ps1` 固定使用上述二进制路径；需先自行安装到该位置或按实际安装路径维护脚本。该脚本会识别并可能停止本机 `tunnel --url` quick-tunnel 进程，不适合多项目共用临时隧道的机器直接执行。

### 临时隧道（验证用）

```powershell
.\scripts\start-tunnel.ps1
Get-Content .\logs\tunnel-url.txt
```

- 输出会给出形如 `https://xxx.trycloudflare.com` 的随机域名
- `.env.example` 默认只允许 `localhost` 和 `127.0.0.1`；测试临时隧道时需将实际生成的域名加入 `TRUSTED_HOSTS`，避免放行所有随机隧道。
- 注意：域名随机、重启隧道后变化、无 uptime 保证，仅用于验证；**不要用于正式使用**

### 临时隧道自愈（watchdog + 控制台）

quick tunnel 由 Cloudflare 边缘临时分配，**没有 uptime 保证**：边缘可能随时回收它
（cloudflared 日志出现 `Unauthorized: Tunnel not found`），此时 cloudflared 进程仍在
运行，但该域名永久失效。只看"进程是否存活"会把这种情况误判为隧道正常，表现为公网地址
一直打不开、重启脚本又原样复用旧地址。

本仓库的健康判据改为"边缘已注册"：

- `scripts\tunnel-health.ps1`（只定义函数）：`Get-RadarTunnelState` 汇总进程、
  `logs\tunnel-url.txt`、cloudflared 指标端口 `/ready`（200 表示至少一条边缘连接已注册）
  以及 `logs\tunnel.err.log` 中的回收记录。
- `scripts\ensure-tunnel.ps1`（守护入口）：不可自愈的状态（进程消失、URL 缺失、边缘已回收）
  立即重建；只有"边缘未注册"的网络抖动才给 180 秒自恢复宽限；两次重建之间至少间隔 150 秒，
  并用 `logs\tunnel-guard.lock` 防止并发；重建后等待边缘注册成功才写入新地址。
- `RadarWatchdog` 计划任务每分钟经 `scripts\watchdog-radar.ps1` 调用该守护；
  `scripts\radar-console.ps1` 的状态循环每 60 秒同样调用一次。结果前缀 `tunnel` 写入
  `logs\watchdog.log`。
- `scripts\start-tunnel.ps1` 的复用判断也走 `Get-RadarTunnelState`，不会复用一个已失效的地址。

排查时按顺序看：`logs\tunnel-url.txt`（当前地址）→ `logs\watchdog.log` 的
`tunnel` 行（最近一次判定/重建）→ `logs\tunnel.err.log`（边缘连接与回收原因）。
手动强制重建：`scripts\start-tunnel.ps1 -Restart`。

**创建阶段也会失败**：`cloudflared` 申请临时隧道时要访问
`https://api.trycloudflare.com/tunnel`，在本机实测会遇到
`failed to request quick Tunnel: Post "...": EOF` 或 TLS 超时——这是本机到 Cloudflare 的
链路问题，不是脚本问题。当前实现会重试 3 次，全部失败时**不写** `logs\tunnel-url.txt`，
因此"文件不存在或地址已过期"本身就表示没有可用隧道；守护会每 150 秒冷却后继续尝试，
网络恢复时自动补上地址。`logs\watchdog.log` 的 `tunnel rebuilding` / `recovered` /
`FAIL` 行可区分"正在重建 / 已恢复 / 建不起来"。

本机网络的两个已知放大器（2026-10-28 实测）：系统 DNS 会把 `*.argotunnel.com`、
`*.trycloudflare.com` 解析到 `198.88.0.0/16` 的本地伪 IP（TTL=1），而公网 DNS 返回
`198.41.192.x` / `104.16.x`；到真实 Cloudflare 地址的 TCP 443/7844 会间歇阻断，链路
抖动可达 1.2 秒。两者叠加会让 quick tunnel 反复断连并被边缘回收——**这是选择
trycloudflare 作为公网入口的固有代价**，自愈只能缩短不可用时间，不能消除它。

### 正式命名隧道（绑定自己的域名）

前置条件：自己控制的域名及相应 Cloudflare 账户、DNS 路由权限，具体配置按所用隧道模式处理。

仓库只提供临时隧道脚本，没有自动配置命名隧道。部署者需在自己的 Cloudflare 环境建立固定域名路由，目标服务设为 `http://127.0.0.1:8000`，并按实际 cloudflared 安装方式配置常驻运行。服务账户必须能读取配置和凭据，不能假设交互用户目录中的配置会自动被系统服务读取。

设置下一节的生产配置后重启应用，并从外网验证登录、静态资源、API 与 Cookie。不要把某次历史报告中的 `trycloudflare.com` 地址当作固定部署地址。

此时 Caddy 不再需要（TLS 由 Cloudflare 终结），API 保持 `127.0.0.1:8000`
回环绑定即可，公网永远接触不到源端口。

### 边界

- 隧道依赖本机在线：本机关机则服务不可达
- 临时隧道域名无鉴权（谁拿到 URL 都能访问登录页，登录仍需密码）
- Cloudflare 在大陆访问质量不稳定；目标用户在国内需评估国内云 + 备案方案

## 2. 生产配置（启动前）

`.env` 中必须设置（生产环境配置不通过会直接拒绝启动）：

```dotenv
ENVIRONMENT=production
APP_ROOT_PATH=/soft
COOKIE_SECURE=true
TRUSTED_HOSTS=["radar.ydsdoa.cn","localhost","127.0.0.1"]
DASHBOARD_BASE_URL=https://radar.ydsdoa.cn/soft
RADAR_DOMAIN=radar.ydsdoa.cn
```

`APP_ROOT_PATH=/soft` 是 `.env.example` 的默认值（`.env` 缺省时同样生效）；反向代理必须原样保留该前缀，详见[子路径部署说明](SUBPATH_DEPLOYMENT.md)。

域名为本项目正式域名。应用、字段加密、数据库、NATS 和管理员秘密按[部署手册](DEPLOYMENT.md)配置；已有数据库不要重新生成字段加密密钥，否则既有渠道密文将无法解密。

`ENVIRONMENT=production` 会执行额外启动校验，但**不会自动关闭 `/soft/docs`**。外部文档和 `/soft/openapi.json` 由 `API_DOCS_ENABLED` 控制，设为 `false` 才关闭对应文档表面；开放数据和业务请求仍分别执行自己的权限校验。

已有网站的服务器应复用现有反向代理，参见 [子路径部署说明](SUBPATH_DEPLOYMENT.md)，不要启动占用 80/443 的内置 Caddy。

## 3. Docker Caddy HTTPS（独立新站点）

`deploy/Caddyfile` 已配置自动 TLS、HSTS、gzip 反代：

```caddyfile
{$RADAR_DOMAIN:localhost} {
    encode zstd gzip
    handle /metrics* {
        respond "not found" 404
    }
    handle {
        reverse_proxy api:8000
    }
    header Strict-Transport-Security "max-age=31536000; includeSubDomains"
}
```

- 域名解析到公网 IP 后，`RADAR_DOMAIN=你的域名` 启动 Caddy 即可自动签发证书
- Windows 启动脚本与 Compose 的宿主 API 端口均默认绑定 `127.0.0.1:8000`，公网入口由 Caddy 或隧道提供 HTTPS。

```bash
docker compose --profile https up -d --build
docker compose logs --tail=100 caddy api
curl --fail https://radar.ydsdoa.cn/soft/api/v1/ready
```

保持 `localhost`/`127.0.0.1` 在可信 Host 中，避免容器内 readiness 探针因 Host 校验失败。`PROXY_TRUSTED_IPS` 只允许实际代理来源，不能填 `*`；默认 `172.16.0.0/12` 覆盖 Docker 私有桥接范围，生产应按实际网络进一步缩小。原生 Windows 脚本只信任 `127.0.0.1` 本机代理。

修改 `.env` 后 Compose 需 `up -d` 重建相关容器，单纯 `restart` 不会重新加载容器环境变量。Windows 使用项目启动脚本会重启全部应用入口，需要安排停机窗口。

## 4. 网络边界

| 端口 | 默认绑定 | 公网策略 |
|---|---|---|
| 8000（API） | 127.0.0.1 | 仅允许本机反向代理访问，防火墙不放行公网直连 |
| 4222（NATS） | 127.0.0.1 | 不暴露公网 |
| 8222（NATS 监控） | 127.0.0.1 | 不暴露公网 |
| 5432（PostgreSQL，如用） | 私网 | 不暴露公网 |

Caddy 直连时防火墙放行 80/443；出站隧道无需为了 API 放行 8000。远程 Windows Worker 只通过受控私网访问数据库和 4222，配置见[专用节点](DEPLOYMENT.md#5-windows-专用节点)。

## 5. 凭据管理

- 首次登录后立即修改管理员密码（改密会注销所有已登录会话，属预期行为）
- 如配置了 API Key / Webhook 签名密钥，定期轮换
- NATS 凭据在 `.env` 中成对修改（`NATS_PASSWORD` + `NATS_WORKER_PASSWORD`，两个密码必须不同）；双角色权限模板见 `deploy/nats.conf`（`radar_system` 发布任务、`radar_worker` 仅消费任务且无法发布），Docker 与 Windows 本地栈共用该模板

- 原生部署还需同步 `NATS_URL`、`NATS_WORKER_URL`，并重启 NATS 本身；仅重启应用不会改变已有 NATS 进程凭据。
- 修改 `.env` 的 `POSTGRES_PASSWORD` 不会重设已有 PostgreSQL 数据卷里的角色密码，需安排数据库侧改密和应用连接串同步。
- `FIELD_ENCRYPTION_KEY` 不能当作普通密码直接替换；先备份并设计渠道密文重加密流程。

## 6. 上线后验证与运维

- 启动：`scripts\start-windows.ps1`；停止：`scripts\stop-windows.ps1`
- 监控：运行监控页可查看服务心跳；`/metrics` 需启用指标并配置 `ADMIN_API_KEY`，否则返回 404，访问使用 Bearer 认证。Prometheus 也需配置相同凭据。
- 备份：PostgreSQL 数据卷、NATS JetStream 数据卷、`snapshots/`、`imports/`、`artifacts/`，以及退休微软来源的独立归档。`data/radar.db` 只是一份旧 SQLite 样本，不能替代 PostgreSQL 备份；恢复后必须在隔离副本上演练。
- 升级：先备份数据库、文件和原密钥，核对版本与迁移，再按[运维手册](OPERATIONS.md)停写、升级和验收；不能用一次 `git pull` 替代升级与回滚方案。

外网验收至少覆盖 health/ready、登录及 Secure Cookie、软件检查任务完成、来源巡检状态、通知投递、开放 API 权限和增量断点。不得通过暴露数据库/NATS 监控口来排查外网不可达。

## 7. 已知边界

- NATS 凭据按角色区分（`deploy/nats.conf` 双账号：worker 无法发布任务/事件；同一 worker 角色内各组件互不区分，共享一个 worker 账号）
- 登录页无密码找回流程（忘记密码需运维重置数据库）
- 360、腾讯和联想采集遵守来源冷却与 robots 规则，频率受控；微软来源已 retired，不再进行在线采集。
- DNS rebinding 极小时间窗（面向公网注册环境可叠加出站代理）
