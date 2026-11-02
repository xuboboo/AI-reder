# 应用宝每日核对表：部署与使用

2026-11-02：本次包含华军ID和页面类型订正，除迁移外还须导入已核验的十列完整表。具体顺序以 [本次发布说明](YINGYONGBAO_PAGE_TYPES_DEPLOY.md) 为准。


## 当前采用手工导入更新

部署时设置 `YINGYONGBAO_MANUAL_IMPORT_ONLY=true`（默认开启），并保持 `YINGYONGBAO_ENABLED=false`，重启 API 和 scheduler，让旧进程退出后再导入工作簿。该模式阻止自动巡检、详情网络请求及自动采集写入；手工导入、版本动态和独立接口继续可用。

目前已在隔离 PostgreSQL 复现自动旧版本覆盖和同时首次插入冲突，因此请勿关闭 manual-only 开关恢复自动巡检。恢复前需要单独完成共存修复与并发验收。本次交付采用暂停自动巡检的方案。

维护日期：2026-10-31。目标流程：**升级部署一次 → 每天在网页上传全量Excel → 软件动态显示版本更新 → 同事通过独立接口读取**。日常导入不需要执行脚本、重新部署或等待应用宝自动巡检。

本文面向已有雷达服务的升级。空白服务器先看 [Linux服务器安装](SERVER_DEPLOYMENT.md) 或 [通用部署手册](DEPLOYMENT.md)。以下公网地址按当前计划使用的 `https://radar.ydsdoa.cn/soft` 编写，生产环境是否可用须按本文验收，不能由本机通过推定。

## 1. 部署前准备（只做一次）

1. 安排维护窗口，按 [运维手册：备份、停写与升级](OPERATIONS.md#10-升级与回滚)停止应用写入、暂停看门狗/外部Worker，并备份数据库、原有 `.env` 和密钥、导入归档与其他持久文件。保留旧代码或旧镜像以便恢复。
2. 同步完整新版项目，不只复制网页或一个Python文件。保留服务器原有 `.env`、数据库、Docker数据卷和文件归档，不用本机配置覆盖它们。
3. 保持 `APP_ROOT_PATH=/soft`，入口使用 `app.entrypoint:app`。域名、HTTPS、可信代理沿用生产配置，具体见 [/soft代理说明](SUBPATH_DEPLOYMENT.md)。已有根站点不要另外启动抢占80/443端口的Caddy。
4. 原始工作簿使用现有两张工作表 `核对汇总`、`全部核对结果`，完整九列和文本版本格式见 [原表格式](YINGYONGBAO_DAILY_API.md#每天导入)。不需要改成通用监控库模板。

本功能的部署要点：

| 项目 | 要求 |
| --- | --- |
| Python依赖 | 使用当前 `requirements.lock.txt`，包含 `openpyxl`、`defusedxml`；不要只手装一个库 |
| 数据库 | 执行全部迁移；本文对应版本的head为 `20261102_0026` |
| 应用进程 | API与采集调度必须使用相同新版本；完整栈统一升级，避免旧Worker继续写入 |
| 文件存储 | `IMPORT_DIR/yingyongbao/` 可写并持久化；默认原生路径 `data/imports/yingyongbao/`，Compose使用imports卷 |
| 导入账号 | 部署工作区所有者账号；其他账号不能导入共享目录 |
| 同事调用 | 具备 `catalog:read` 权限的API Key；只需要一次签发或复用现有有效Key |

## 2. 更新服务（二选一）

### A. 已有Docker Compose部署

以下在服务器项目根目录的 **Bash** 执行。前提是已停写并备份，现有db/nats仍运行，生产 `.env` 已保留。Docker构建会安装锁定依赖，不需要在宿主机再pip安装。

```bash
set -e
docker compose config --quiet
docker compose build
docker compose run --rm --no-deps migrate
docker compose run --rm --no-deps api alembic current
docker compose up -d
docker compose ps -a
docker compose exec -T api alembic current
```

迁移输出应到 `20261102_0026`；任一步失败先处理错误，不继续启动新版本。`migrate`正常完成后退出0，其他长期服务应保持运行。原先启用的profiles在启动时保持原样；例如独立站点原本启用HTTPS时，启动行使用 `docker compose --profile https up -d`。已有Nginx站点按原代理运行。

只运行 `docker compose restart` 不会构建新代码或重新加载容器环境变量。不要执行 `docker compose down -v`，它会删除持久卷。

### B. 已有Windows原生部署

在项目根目录的 **PowerShell** 执行。先按运维手册暂停原本启用的看门狗、停止项目服务，完成备份和源码同步；数据库与NATS保留运行。使用项目虚拟环境：

```powershell
& .\.venv\Scripts\python.exe -m pip install -r requirements.lock.txt
if ($LASTEXITCODE -ne 0) { throw '依赖安装失败，停止升级' }
& .\.venv\Scripts\python.exe -m pip check
if ($LASTEXITCODE -ne 0) { throw '依赖检查失败，停止升级' }
& .\.venv\Scripts\python.exe -m alembic upgrade head
if ($LASTEXITCODE -ne 0) { throw '数据库迁移失败，停止升级' }
& .\.venv\Scripts\python.exe -m alembic current
if ($LASTEXITCODE -ne 0) { throw '迁移版本查询失败，停止升级' }
.\scripts\start-windows.ps1
Invoke-RestMethod http://127.0.0.1:8000/soft/api/v1/ready
```

确认迁移为 `20261102_0026`，启动脚本会统一启动API及调度/Worker。按下一节验收通过后，仅恢复维护前已启用的看门狗和外部节点。不要只启动开发模式API而遗漏调度服务。

## 3. 首次上线验收

先确认本机 `/soft/api/v1/ready`，再从部署者及同事的网络访问正式地址。下面各项都通过后，才算生产可用：

1. 打开 `https://radar.ydsdoa.cn/soft`，登录部署工作区所有者账号，确认页面与静态资源正常。
2. 打开 **软件动态**，确认存在 **导入应用宝核对表** 按钮；不是导航里的通用“批量导入”。
3. 选择当天完整 `.xlsx`，等待显示“导入完成”和本次记录/应用/新增动态数量，核对时间应与表中一致。
4. 页面自动切换至“应用宝＋版本更新”，核对表中的更新能查到。表中无更新时零新增是正常结果；“更新”也可能是上游页面更新而版本号未变，页面会标注。
5. 重复上传同一文件，显示“此表已导入”，本次新增动态为0；改文件名也不会重复生成动态。
6. 在“开放API管控”签发或复用 `catalog:read` Key，按下一节从同事网络调用，确认返回刚导入的快照。核对记录数以实际表为准，不要求固定为历史测试的52,833条。

**本地验收记录不等于公网验收记录。** 部署者应保存上述实际结果；本功能的历史测试结果见相关审计报告，其数字不作为新表必须达到的行数。

### 反向代理和超时

应用限制文件不超过20MiB，请求体限制为20MiB加256KiB；代理的请求体上限要能容纳multipart开销。仓库 `deploy/nginx-soft.conf` 示例为 `client_max_body_size 30m`、`proxy_read_timeout 120s`，且保留 `/soft` 前缀。合并配置后先检查现有Nginx配置再重载，按实际最大工作簿的耗时验证超时设置。

首次大表导入耗时取决于服务器和数据库；上传中不要连续重复点击。如果代理超时，先刷新动态并查询接口确认是否已提交，再重传同一原文件；同文件有摘要去重，不要靠改文件内容来规避重复检测。

## 4. 每天怎么用

**所有者登录 → 软件动态 → 导入应用宝核对表 → 选择当天全量Excel → 等待导入完成 → 查看版本更新。**

- 表保持原有完整工作表、九列和核对日期；版本列使用文本，工作簿不能加密，文件不超过20MiB。
- 全表校验后整批提交。坏表会提示失败，不会把半份表写入业务快照；修正后重新上传即可。
- 同一文件重复导入不会重复生成动态；旧于现有快照的表会被拒绝。
- “抓取失败”“未收录/已下架”保留核对状态，不清空已有有效版本；后续新版本仍可进入版本更新动态。
- 日常不需要重新部署、数据库迁移或运行命令行导入脚本。独立接口成功响应中的默认快照来自最近一次完整导入，不会自动替你生成次日核对表。

## 5. 同事怎么调用

部署后可直接转发 [应用宝接口接入说明](YINGYONGBAO_API_CLIENT.md)。网页下载路径为 `/soft/static/yingyongbao-api.md`，内容与该接入文档一致。

接口：`GET https://radar.ydsdoa.cn/soft/api/v1/open/yingyongbao`，请求头使用 `X-API-Key`。不要把本机 `127.0.0.1` 地址发给其他机器上的同事。

以下Python示例在同事机器运行，先在该机器环境中配置 `RADAR_API_KEY` 为已签发的Key；仅验证读取，不写入数据：

```python
import json
import os
from urllib.request import Request, urlopen

url = "https://radar.ydsdoa.cn/soft/api/v1/open/yingyongbao?limit=1"
request = Request(url, headers={"X-API-Key": os.environ["RADAR_API_KEY"]})
with urlopen(request, timeout=30) as response:
    data = json.load(response)
print({"snapshot": data["snapshot"], "total": data["total"]})
```

`snapshot`非空且核对时间对应本次表，表示数据已可读取。首次尚未导入时返回空列表和 `snapshot: null`。同事只取有更新的数据可加 `updated_only=true`；全量分页每页最多500条，第一次读取后固定 `import_id=snapshot.id` 再翻页，避免每日新表切换造成漏行。

字段含义、华军ID/包名/状态/日期筛选、分页示例见 [独立接口说明](YINGYONGBAO_DAILY_API.md#同事调用独立接口)。每条记录是“华军ID＋包名”映射，不是去重后的应用数量。

## 6. 常见问题与失败处理

| 现象 | 处理 |
| --- | --- |
| 没有导入按钮或上传403 | 确认是部署工作区所有者账号、API与前端均已更新；部署后强制刷新浏览器缓存 |
| 接口404 | 检查 `/soft` 前缀、代理是否保留路径、新API是否重建/重启；无需靠打开Swagger判断功能是否存在 |
| 接口401/403/429 | 分别检查Key是否有效、是否有 `catalog:read` 权限、是否超出Key配额 |
| 上传413 | 先确认文件≤20MiB；再检查代理、其他网关和应用请求体限制 |
| 上传400 | 按错误提示修正格式、日期、版本文本、汇总行数或同包名冲突；不拆表跳过失败行 |
| 提示安全XML解析未启用 | 安装锁定依赖并更新/重启API；只复制源码而不更新依赖不够 |
| 提示缺表/缺字段或服务器500 | 检查迁移head和API日志，停止继续导入；不能把导入失败当作没有更新 |
| 导入成功但列表刷新失败 | 数据已入库，点刷新或重开软件动态；保持应用宝与版本更新筛选 |
| 接口数据看起来仍是旧表 | 检查最新导入是否成功；查询是否仍固定旧 `import_id` 或旧日期；检查调用域名是否为本次部署 |
| 归档写入失败 | 检查 `IMPORT_DIR` 权限、剩余磁盘和Docker imports持久卷 |

Docker排查：`docker compose logs --tail=100 api collector-scheduler`；Windows查看 `logs/api.err.log` 和 `logs/collector_scheduler.err.log`。日志、Key和数据库凭据不要公开提交。

升级失败时先保持停写并保留日志，按 [运维回滚步骤](OPERATIONS.md#10-升级与回滚)恢复相互匹配的代码、配置、数据库和文件。已有导入数据时不要直接downgrade或删卷回滚；恢复到备份时间点会丢失之后的写入，应先明确恢复范围。
