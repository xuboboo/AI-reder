# /soft 部署说明

本机测试地址为 `http://127.0.0.1:8000/soft/`，正式地址为 `https://radar.ydsdoa.cn/soft/`。应用通过 `app.entrypoint:app` 挂载前缀，内部路由仍使用 `/api/v1/...`。`APP_ROOT_PATH=/soft` 为默认值；配置为空可恢复根路径。改变前缀时应同步调整反向代理、Prometheus 的 metrics_path 和其他探活脚本。

在服务器现有 HTTPS 站点的 server 块中合并 `deploy/nginx-soft.conf`，校验后重载现有 Nginx。示例按宿主机 Nginx 连接 `127.0.0.1:8000` 编写；容器中的 Nginx 需要使用其网络能到达的上游地址。`proxy_pass` 必须保留 `/soft`，不要在地址后面加 `/`。原有 `/` 站点继续使用其现有配置。如果服务器 8000 已被占用，设置 `APP_PORT` 并同步修改代理上游。此场景不要启用占用 80/443 的 Compose `https` profile。

生产 `.env` 至少设置：

```dotenv
ENVIRONMENT=production
APP_ROOT_PATH=/soft
DASHBOARD_BASE_URL=https://radar.ydsdoa.cn/soft
TRUSTED_HOSTS=["radar.ydsdoa.cn","127.0.0.1","localhost"]
COOKIE_SECURE=true
```

还需按 `.env.example` 配置生产密钥、数据库与消息队列。代理使用 HTTPS；如代理与应用处于不同主机或容器网络，设置 `PROXY_TRUSTED_IPS` 为实际代理来源，不要设置为 `*`。本机 Windows 启动脚本使用 loopback 信任。公网 API Base URL 为 `https://radar.ydsdoa.cn/soft`，例如 `GET https://radar.ydsdoa.cn/soft/api/v1/ping`；Swagger 位于 `/soft/docs`。文档列出的 `/api/v1/...` 为相对于 Base URL 的路径。

部署后检查 `/soft` 跳转、登录与退出、页面导航、导入/导出、Swagger 和 API 调用；同时检查现有根站点。页面入口（`/soft`、`/soft/`、`/soft/login`、`/soft/favicon.ico`）支持 HEAD 请求，可直接用于 uptime 探测。本机可用 `.venv/Scripts/python.exe scripts/verify_soft_prefix.py` 对运行实例执行 82 项真实调用验收（凭据运行时从 `.env` 读取，不落盘）。对隔离数据库可运行 `python scripts/audit_subpath.py`，其中无凭据路由探测仅证明路由和鉴权入口，不代表全部业务状态均已测试。五轮独立审计的方法、证据与结论见 [SUBPATH_AUDIT_20261028.md](SUBPATH_AUDIT_20261028.md)，其中的上线检查清单可作为部署验收单使用。
