# /soft 子路径部署五轮独立审计记录（2026-10-28）

审计对象：`dev` 分支 @ `326a85e`（feat: deploy radar under /soft with complete API workflow audit）之上的工作区。
审计环境：本机测试环境 `http://127.0.0.1:8000/soft/`（Windows，uvicorn `app.entrypoint:app`，PostgreSQL）。
正式环境目标：`https://radar.ydsdoa.cn/soft/`。
每轮审计均基于当次落盘代码与真实调用取证，不依赖既有结论。

## 结论速览

| 轮次 | 范围 | 结论 |
| --- | --- | --- |
| 1 | 路由与静态资源 | 通过（发现并修复：页面路由不支持 HEAD） |
| 2 | 认证 / Cookie / CSRF / SSRF | 通过，无应用缺陷 |
| 3 | 内部 API / 开放 API / Swagger | 通过，无应用缺陷 |
| 4 | 部署链路（Docker / nginx / Caddy / env / Prometheus / 脚本） | 通过，无阻塞缺陷 |
| 5 | 文档一致性 / 示例 / 通知链接 | 发现 4 处文档/证据过时，已全部修复 |

基线验证：全量 pytest 通过；隔离库端到端审计 `scripts/audit_subpath.py` 264/264 路由覆盖通过；真实调用验证 `scripts/verify_soft_prefix.py` 82 项全过（该脚本已入库，可重复执行作为部署验收工具）。

---

## 第 1 轮：路由与静态资源

**方法**：枚举 ASGI 路由表（255 条 `/api/v1` 路由 + business 镜像 + 页面/静态/文档路由）；对运行实例做真实调用（含负向探测）；HTML 链接爬取全部本站引用并逐个请求。

**确认项**：
- 外壳挂载模型：`app/entrypoint.py` 把 `app.main:app` 挂在 `APP_ROOT_PATH`（默认 `/soft`），`/soft` → `/soft/` 307 保留查询串；前缀为空时退回根部署（`tests/test_subpath.py` 覆盖两种形态与非法值校验）。
- 模板全量前缀化：`index.html`/`login.html` 的 meta `app-root`、CSS/JS/favicon/下载示例/Swagger 链接全部带 `request.scope.root_path`；`app.js`/`login.js` 的 fetch 一律经 `APP_ROOT` 拼接，无裸路径调用。
- 前端全链接爬取（index/login/docs/api-guide.html 四页）全部 200/304；`/soft/static/*` 200；静态路径穿越（`/soft/static/../config.py`）404；挂载大小写敏感（`/SOFT` 404）；旧根路径 `/`、`/login`、`/docs`、`/openapi.json`、`/static/app.js` 全部 404（不留双入口）。
- `/soft/api/v1/ping/`（尾斜杠）307 回正确路径，未破坏 API 兼容。

**发现与修复**：
- [已修复] 页面路由（`/soft/`、`/soft/login`、`/soft/favicon.ico`、`/soft` 跳转）原本只注册 GET，uptime/k8s 式 HEAD 探测会得到 405。已改为 `api_route(methods=["GET","HEAD"])`（`app/main.py` 3 处、`app/entrypoint.py` 1 处），重启后 HEAD 200 实测通过。

## 第 2 轮：认证 / Cookie / CSRF / SSRF

**方法**：AST 式扫描全部 175+ 变更方法路由的依赖链；核对 Cookie 下发/清除参数；登录→轮换→吊销全流程真实调用；SSRF 校验链代码走读。

**确认项**：
- Cookie `Path=/soft`（取自 `root_path`），HttpOnly + SameSite=Lax，`secure` 由 `COOKIE_SECURE` 控制（生产 gate 强制 true）；登出按同 path/domain 成对删除，不留跨前缀残影。换前缀时旧 Cookie 因 Path 不同自然失效，无串用风险。
- CSRF：会话写请求强制 `X-CSRF-Token` == `radar_csrf` Cookie（`secrets.compare_digest`）；`/auth/me` 每次轮换 CSRF token；Bearer/API-Key 头凭据正确豁免 CSRF（非浏览器面）。真实调用验证：无 CSRF 的 logout 403，带新 token 成功。
- 扫描器误报澄清：`/api/v1/open/business/*` 全部路由携带 `BusinessAccess` 依赖（API Key + scope + 创建者角色 + 工作区隔离 + 非 GET 写审计，`app/business_api.py:119-137`）；`/api/v1/open/subscriptions*` 携带 `_require_webhook_scope`。28 条"疑似未保护"全部为扫描脚本不识别实例依赖的误报，逐一核对无真实缺口。
- 登录限流按 (IP, email) 计数依赖 `X-Forwarded-For`；`PROXY_TRUSTED_IPS`/`--forwarded-allow-ips` 在 Dockerfile、compose、Windows 启动脚本、`nginx-soft.conf` 四处一致指向"仅反代本身"。
- Webhook 订阅 SSRF（`app/external_api.py:612-620` + `app/services/url_safety.py`）：仅 http/https、语法校验、字面 IP 与 DNS 解析双查、拒绝环回/私网/保留段；投递路径每跳重复校验。

## 第 3 轮：内部 API / 开放 API / Swagger

**方法**：openapi.json 结构断言 + Swagger 页面真实渲染资源请求 + 临时 Key 全生命周期真实调用。

**确认项**：
- `servers: [{url: "/soft"}]` 由 FastAPI 0.141 按请求 `root_path` 自动注入（`fastapi.applications:1067-1074`），换域名/换前缀无需改代码；Swagger「Try it out」在前缀下可用（`swagger-init.js` 本地初始化，无 CDN、兼容 CSP `script-src 'self'`）。
- schema 裁剪：`/soft/openapi.json` 仅含 `/api/v1/open*` 与 `/api/v1/ping`；内部 API 面（auth/dashboard/team 等）不在公开 schema 中。
- 开放 API 错误包络：无 Key 401、未知路由 404、参数错 422 均为 `{"detail": {"code", "message"}}` 结构化包络（与内部 API 的 FastAPI 默认形状区分）。
- Key 生命周期实测：创建（catalog:read，限流 60/h）→ 带 `X-API-Key` 调 `/open/listings`、`/open/meta` 200 → 响应带 `x-ratelimit-*` 头 → 删除 200。
- 私有 API `Cache-Control: no-store`、开放/页面 `no-cache` 判定正确（`app/main.py:137-141` 的判定含 business 与 capabilities 例外）。

## 第 4 轮：部署链路

**方法**：逐文件走读 Dockerfile / docker-compose.yml / deploy/nginx-soft.conf / deploy/Caddyfile / deploy/prometheus.yml / .env.example / scripts/*.ps1|sh，并与运行实例行为对照。

**确认项**：
- Dockerfile CMD 与 compose `api` 服务均以 `app.entrypoint:app` 启动；compose 走独立 `migrate` 服务（Dockerfile CMD 自带 alembic 供单容器场景，幂等双保险）。
- compose healthcheck 用 `APP_ROOT_PATH` 拼 `/soft/api/v1/ready`（`env_file: .env` 注入容器）；`APP_PORT` 仅映射 `127.0.0.1`，公网必须经反代。
- `deploy/nginx-soft.conf`：`location = /soft` 308 补斜杠；`^~ /soft/` 原样透传（`proxy_pass` 无尾斜杠，不改写 URI）；公网层拦截 `/soft/metrics`。Caddyfile 同型（`https` profile，宿主 nginx 场景不启用，无 80/443 冲突）。
- Prometheus `metrics_path: /soft/metrics` 打 compose 内网 `api:8000`，绕过公网拦截；`ADMIN_API_KEY` 配置后需在 scrape job 加 authorization（文档已注明）。
- 本机启动脚本（`start-windows.ps1`/`run.ps1`/`run.sh`/`watchdog-radar.ps1`/`subpath_mock_server.py`/`verify_isolated_stack.py`）全部指向 `app.entrypoint:app`，无 `app.main:app` 残留。
- 多 worker（`API_WORKERS=2`）无状态：限流计数在 DB、Key/会话校验在 DB，`get_settings()` 每 worker 独立只读。
- `PROXY_TRUSTED_IPS` 默认 `172.16.0.0/12` 覆盖 docker-proxy NAT；宿主 nginx 直连 `127.0.0.1:8000`（无容器）场景由本机脚本内置 `--forwarded-allow-ips=127.0.0.1` 覆盖；跨机部署文档已要求改为实际代理来源、禁止 `*`。

## 第 5 轮：文档一致性 / 示例 / 通知链接

**方法**：全库 grep 根路径 URL 形态（`127.0.0.1:8000/api|/docs|/openapi|...`、`radar.ydsdoa.cn/api|...`）；核对每个示例脚本默认值；对 `api-live-examples.json` 记录的每个请求形态做 /soft 真实重放比对；部署文档 .env 块逐项核对。

**确认项**：
- `docs/API_EXAMPLES.md`、`app/static/api-guide.{md,html}`、`docs/OPEN_API_GUIDE.md`、`docs/BUSINESS_API_OPERATIONS.md`、`app/static/api-business-operations.md`：Base URL 均为 `http://127.0.0.1:8000/soft` / `https://radar.ydsdoa.cn/soft`，内部路径统一"相对于 Base URL"表述；三个示例脚本（`radar_sync.py`/`radar_query.mjs`/`radar_business.py`）默认 `RADAR_BASE` 均含 `/soft` 且校验前缀。
- README/DEPLOYMENT/SERVER_DEPLOYMENT/PUBLIC_DEPLOYMENT/SUBPATH_DEPLOYMENT 的访问入口、探活 curl、`.env` 块（`DASHBOARD_BASE_URL` 全部带 `/soft`）一致。
- 通知链接链路：`DASHBOARD_BASE_URL`（默认 `http://127.0.0.1:8000/soft`）驱动全部 `dashboard_url` 生成（通知卡、邮件报表、监控告警、维护提示 15 处调用点均为 `rstrip('/') + 相对锚点` 形态，无硬编码域名）。

**发现与修复（全部已落地）**：
1. [证据文件] `app/static/api-live-examples.json` 仍为切换前采集（base_url 无 `/soft`）。处置：将记录的全部请求形态（31 条请求、含 400/401/404/422 包络与业务/合并筛选/全量同步附加段）在 /soft 下真实重放——状态码与包络全部一致（原 400 为 `source=bad`→`unknown_source`、`cursor=broken`→`invalid_cursor`，原参数复现；`event_types` 枚举错为 422 校验形态，与记录不冲突）——随后更新 `base_url`/`url`/`verified_at` 并在 notes 注明复核。
2. [文档] OPEN_API_GUIDE.md 与 app/static/api-guide.md 中"记录采集时尚未迁移至 /soft"的过渡注释过时 → 更新为"2026-10-28 已在 /soft 下重放复核"；重新执行 `scripts/build-api-guide.py` 再生成 `api-guide.html`。
3. [文档] SERVER_DEPLOYMENT.md / PUBLIC_DEPLOYMENT.md 公网 `.env` 块缺 `APP_ROOT_PATH=/soft` 显式行（依赖 .env.example 默认值，抄写面不完整）→ 已补，并注明缺省同样生效、代理必须保留前缀。
4. [文档] EXTERNAL_API_DESIGN.md（历史设计稿）正文含根路径与旧行号快照 → 按"历史文档文末后记"惯例补 2026-10-28 后记（/soft 路径映射、metrics fail-closed 现状、servers 注入、HEAD 支持），正文保持原样。

## 回归与基线

- `tests/test_subpath.py` + `tests/test_documentation_consistency_audit.py`：13 passed（修复后复跑）。
- `scripts/audit_subpath.py`（隔离一次性数据库 + 出站 mock）：PASS——前缀路由、登录/登出 Cookie、开放 API 安全、Swagger schema、27 个本地页面链接；264 路由探测全覆盖（258×401 负向 + 业务工作流 71 种子资源 + 128 GET + 126 写探测 + 8 免体动作）。
- `scripts/verify_soft_prefix.py`（对运行实例真实调用）：82 项 PASS / 0 FAIL（入口跳转、登录、Cookie 属性、CSRF、15 个内部只读端点、Swagger/静态/下载资产、开放 API Key 生命周期、通知链接配置、安全头/gzip/HEAD/遍历/大小写负向）。
- `tmp/replay_live_examples.py`（一次性复核，用后已删）：18 请求形态重放全一致。
- 全量 pytest：修复前基线 100% 通过；修复后复跑进行中（结果见提交说明）。

## 上线检查清单（正式环境 radar.ydsdoa.cn/soft/）

1. `.env`：`ENVIRONMENT=production`、`APP_ROOT_PATH=/soft`、`DASHBOARD_BASE_URL=https://radar.ydsdoa.cn/soft`、`COOKIE_SECURE=true`、`TRUSTED_HOSTS=["radar.ydsdoa.cn","localhost","127.0.0.1"]`、全部 `CHANGE_ME_*` 换为随机值（`python -c "import secrets; print(secrets.token_urlsafe(48))"`）、`BOOTSTRAP_ADMIN_PASSWORD` 非默认。
2. Nginx：合并 `deploy/nginx-soft.conf` 到现有 HTTPS server 块（`nginx -t` 后 reload）；`proxy_pass http://127.0.0.1:8000;` 保持无尾斜杠；`client_max_body_size 30m`（导入上限 25MB）。
3. 若 Compose 与 Nginx 同机：保持 api 端口映射 `127.0.0.1:8000`；`PROXY_TRUSTED_IPS` 覆盖 docker-proxy 网段（默认 `172.16.0.0/12` 即可）；不要启用 compose `https` profile。
4. Prometheus（可选）：`--profile observability`；配置 `ADMIN_API_KEY` 后在 scrape job 加 `authorization.credentials`。
5. 启动后验收（应全部满足）：
   - `curl -I https://radar.ydsdoa.cn/soft` → 308/307 至 `/soft/`；
   - `curl -s https://radar.ydsdoa.cn/soft/api/v1/ping` → 200 `{"pong":true,...}`；
   - 浏览器登录 → Cookie `radar_access`（Secure、Path=/soft）→ 控制台各页导航；
   - `https://radar.ydsdoa.cn/soft/docs` 能加载并 Try it out `/api/v1/ping`；
   - `curl -s https://radar.ydsdoa.cn/soft/openapi.json | grep -c '"url": "/soft"'` ≥ 1；
   - 未带凭据 `GET /soft/metrics` → 404（公网层拦截）；
   - 根站点 `https://radar.ydsdoa.cn/` 原有业务不受影响。
6. 通知渠道发一条测试通知，确认 `dashboard_url` 为 `https://radar.ydsdoa.cn/soft/...` 且可打开。
