# Linux 服务器部署：从空机到上线

适用版本 6.0.2，维护日期 2026-10-27。以 **Ubuntu 24.04 LTS、单台服务器、Docker Compose、域名 + Caddy HTTPS** 为具体路径。以下 Bash 命令在服务器 SSH 终端运行；Windows 开发机不执行这些系统安装命令。其他发行版按其 Docker 安装方式调整。

这是一套可执行部署说明，不代表本文维护时已在你的服务器实际安装或验收。原生 Windows、配置细节与专用节点见[部署手册](DEPLOYMENT.md)，恢复和回滚见[运维手册](OPERATIONS.md)。

已有根站点的 `radar.ydsdoa.cn` 服务器应复用现有反向代理，参见 [子路径部署说明](SUBPATH_DEPLOYMENT.md)，不要启动占用 80/443 的内置 Caddy；以下 Caddy 步骤适用于独立新站点。

## 1. 上线前准备

| 项目 | 准备内容 |
|---|---|
| 主机 | 64 位 Linux，具备 sudo/SSH 权限，系统盘与数据盘留足空间 |
| 网络 | 能访问镜像仓库、Python 包源，以及实际需要的商店/GitHub/通知服务 |
| 域名 | 自己控制的固定域名，A 记录指向服务器公网 IPv4；有 AAAA 时需保证 IPv6 同样可达 |
| 端口 | SSH 仅向运维地址开放；公网 TCP 80/443；8000、4222、8222、5432、9090 不向公网开放 |
| Windows 能力 | 如需 `auto`/WinGet 或 Authenticode，另备 Windows 私网节点；Linux 容器不能替代它 |
| 备份 | 独立于服务器系统盘的备份目的地、保留策略及恢复窗口 |

仓库没有经过所有数据规模验证的最低硬件规格。初始容量应基于清单数量、商店详情预算、下载上限和保留期估算，先做小规模业务验收，再根据实测内存、数据库连接和磁盘增长扩容。不要把历史测试机器规格写成部署承诺。

如需域名备案等地区性要求，由部署者按实际服务器和访问区域办理；本文不假设所有公网环境条件相同。

## 2. 安装 Docker 与基础工具

先查看系统与端口，确认服务器没有占用 80/443 的既有站点：

```bash
cat /etc/os-release
uname -m
df -h
sudo ss -lntp
```

下面按 [Docker 官方 Ubuntu 安装说明](https://docs.docker.com/engine/install/ubuntu/)配置官方 apt 源。若主机已有 Docker/containerd 或其他业务容器，先核对安装冲突和影响，不直接卸载现有组件。

```bash
sudo apt-get update
sudo apt-get install -y ca-certificates curl git python3
sudo install -m 0755 -d /etc/apt/keyrings
sudo curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
sudo chmod a+r /etc/apt/keyrings/docker.asc
```

```bash
sudo tee /etc/apt/sources.list.d/docker.sources >/dev/null <<EOF
Types: deb
URIs: https://download.docker.com/linux/ubuntu
Suites: $(. /etc/os-release && echo "${UBUNTU_CODENAME:-$VERSION_CODENAME}")
Components: stable
Architectures: $(dpkg --print-architecture)
Signed-By: /etc/apt/keyrings/docker.asc
EOF
sudo apt-get update
sudo apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
sudo systemctl enable --now docker
sudo docker version
sudo docker compose version
```

本文使用 `sudo docker`，无需为了部署将普通账户加入 Docker 管理组。记录实际安装版本；服务器宿主只用 Python 生成配置随机值，应用 Python 3.12 来自 Dockerfile。

## 3. 放置代码和配置

统一将**审核过的项目源码**放在 `/opt/pc-software-radar`。先建立目录，下面的代码获取步骤二选一：

```bash
sudo install -d -m 0750 -o "$USER" -g "$(id -gn)" /opt/pc-software-radar
```

- Git：在终端设置 `RADAR_REPO_URL` 为本项目实际仓库地址（不要把访问 Token 写入 URL），然后在空目录执行以下命令；私有仓库预先配置受控 SSH Key/凭据。
- 源码包：将已审查的发布包上传到服务器，再解压到此目录，使 `docker-compose.yml`、`Dockerfile`、`app/` 直接处于该目录下。包中不能带开发机 `.env`、业务库、`data/`、`logs/`、`.venv/` 或工具缓存。

Git 路径（`RADAR_REPO_URL` 为必填的实际值，不是仓库预设变量）：

```bash
git clone "${RADAR_REPO_URL:?先设置本项目实际仓库地址}" /opt/pc-software-radar
cd /opt/pc-software-radar
git status --short
git rev-parse HEAD
```

核对所选代码版本与待部署内容；开发机未提交的修改不会因 clone 自动出现在服务器，需使用包含已审查改动的提交或发布包。不要把当前本机目录完整复制上云。

首次安装且 `.env` 不存在时执行：

```bash
cd /opt/pc-software-radar
cp .env.example .env
chmod 600 .env
python3 -c "import secrets; [print(secrets.token_urlsafe(48)) for _ in range(6)]"
nano .env
```

将六组随机值分别填入 `APP_SECRET_KEY`、`FIELD_ENCRYPTION_KEY`、`POSTGRES_PASSWORD`、`NATS_PASSWORD`、`NATS_WORKER_PASSWORD`、`BOOTSTRAP_ADMIN_PASSWORD`。两组 NATS 密码必须不同；填写真实 `BOOTSTRAP_ADMIN_EMAIL`。凭据完整规则见[配置表](DEPLOYMENT.md#2-配置环境)。

公网相关设置如下，示例域名必须换成自己的：

```dotenv
ENVIRONMENT=production
APP_ROOT_PATH=/soft
COOKIE_SECURE=true
TRUSTED_HOSTS=["radar.ydsdoa.cn","localhost","127.0.0.1"]
DASHBOARD_BASE_URL=https://radar.ydsdoa.cn/soft
RADAR_DOMAIN=radar.ydsdoa.cn
APP_PORT=8000
```

`APP_ROOT_PATH=/soft` 是 `.env.example` 的默认值（`.env` 缺省时同样生效）；反向代理必须原样保留该前缀。改用其他前缀或根路径部署时同步调整此值与代理配置，详见[子路径部署说明](SUBPATH_DEPLOYMENT.md)。

Compose 自动注入 `DATABASE_URL`、`NATS_URL`、`NATS_WORKER_URL` 的容器内地址；不要把容器连接改为 `127.0.0.1`。保留本机 Host 是为内部健康探针服务。`API_DOCS_ENABLED` 独立控制 API 文档，生产模式不会自动关闭它。

如果先用 SSH 隧道验收 HTTP，再切 HTTPS，应先按通用手册使用 development/非 Secure Cookie 配置；不要在公网 HTTP 登录生产账号。

例如在自己的电脑另开 SSH 会话，转发本地 18000 到服务器 8000。先设置 `RADAR_SSH_TARGET` 为实际 `用户名@服务器地址`：

```bash
ssh -N -L 18000:127.0.0.1:8000 "${RADAR_SSH_TARGET:?先设置实际SSH目标}"
```

随后在本地浏览器访问 `http://127.0.0.1:18000/soft/`，对应试用配置的 `DASHBOARD_BASE_URL` 也应设为这个实际访问地址。

## 4. 配置云安全组与 HTTPS

在云平台安全组/网络 ACL 放行运维来源的 SSH、面向用户的 TCP 80/443。确认域名 A/AAAA 与服务器对应，并检查主机防火墙。不要为了“先跑通”放行全部端口。

Docker 发布端口可能绕过 UFW 的部分过滤路径，因此应结合**云安全组、明确的回环/私网绑定和 Docker 对应过滤规则**检查，而不能只看 UFW 显示 active。依据见 [Docker 防火墙说明](https://docs.docker.com/engine/network/packet-filtering-firewalls/)。

默认 Compose 已将 API 和 NATS/Prometheus 管理入口限制在回环，PostgreSQL 无宿主发布端口。Caddy profile 仅发布 80/443。需要 Windows 节点时另外配置私网/VPN 入口，见[专用节点](DEPLOYMENT.md#5-windows-专用节点)。

若现有 Nginx/Caddy 已占用 80/443，使用现有代理将固定域名反代到 `127.0.0.1:8000`，不启动此项目的 Caddy profile；同时将 `PROXY_TRUSTED_IPS` 限制为容器实际看到的代理地址，并验证真实客户端 IP。禁止设为 `*`。

## 5. 首次启动与公网验收

```bash
cd /opt/pc-software-radar
sudo docker compose config --quiet
sudo docker compose --profile https up -d --build
sudo docker compose ps -a
sudo docker compose logs --tail=100 deployment-preflight migrate api caddy
curl --fail http://127.0.0.1:8000/soft/api/v1/ready
curl --fail https://radar.ydsdoa.cn/soft/api/v1/ready
```

最后一条使用自己的域名，并从另一台外网设备再次验证。Caddy 自动处理证书；域名解析、80/443 入站、证书服务出站连接必须正常。不要用 `curl -k` 掩盖证书错误作为上线验收。

`deployment-preflight` 和 `migrate` 退出码 0 属正常，其余默认常驻服务及 Caddy 应正常运行。浏览器打开正式 HTTPS 域名，使用初始 Owner 邮箱/密码登录，完成以下检查：

1. 登录保持正常，浏览器 Cookie 为 Secure，静态资源和 API 没有混合内容或 Host 错误。
2. 运行监控有 Dispatcher、调度器、各 Worker 和 Notifier 心跳；如使用 `auto`/WinGet，另验 Windows 三个角色。
3. 用少量明确来源软件发起检查，任务完成、有证据；三商店首次巡检有可解释的基线状态。
4. 配置通知渠道及规则，再主动发测试消息；邮件报表另验 SMTP/报表设置。
5. 对外 API 以独立、最小权限 Key 验证读权限、批量查询和事件断点。
6. 从外部确认 8000、4222、8222、5432、9090 没有被误开放；备份、恢复演练和重启验证完成。

没有域名时可先在 SSH 连接中把本地端口转发到服务器回环 API，按 HTTP 本机模式验证；正式生产 HTTPS 不以临时公网 HTTP 端口代替。

## 6. 重启恢复、磁盘与日志

Compose 常驻服务设置 `restart: unless-stopped`，Docker 已通过 `systemctl enable` 设置开机启动。应用必须先实际创建并成功运行，`migrate`/预检完成情况仍需保留。被手工停止的服务不会因该策略必然自动恢复。

在维护窗口进行一次受控主机重启，再核对 Docker、数据库、NATS、API、Caddy和后台角色，确认私网 Windows 节点恢复连接。不要仅凭 restart 字段宣称重启链路已验收。

```bash
sudo systemctl status docker --no-pager
sudo docker compose ps -a
sudo docker compose logs --tail=100 api notifier collector-scheduler
sudo docker system df
df -h
```

Docker 卷默认使用 Docker data-root 所在磁盘，并不会因为源码放到 `/opt` 就自动使用单独数据盘。需要独立数据盘时，应在首次建立业务卷前规划 Docker data-root/挂载；已有卷迁移先完整备份并停写，不在线搬目录。

默认 Compose 没有单独的容器日志限额。生产可在项目根目录新增 `compose.override.yaml`，用同一锚点为所有应用常驻服务设置日志轮转；保留已有 override 内容，不覆盖网络或私网映射。例如：

```yaml
x-bounded-logging: &bounded-logging
  driver: json-file
  options:
    max-size: "20m"
    max-file: "3"
services:
  api:
    logging: *bounded-logging
  collector-scheduler:
    logging: *bounded-logging
  notifier:
    logging: *bounded-logging
```

上例只覆盖三个服务，按[服务清单](DEPLOYMENT.md#3-docker-compose-主栈)扩展至其他常驻服务和基础设施。执行 `sudo docker compose config --quiet` 后在维护窗口 `up -d` 应用配置；旧容器仅 restart 不会更新日志驱动选项。日志轮转不代替快照/制品保留期与磁盘告警。

## 7. 建立服务器备份计划

先按[运维手册](OPERATIONS.md#4-备份)手动完成数据库归档、文件与密钥备份，以及一次隔离恢复演练。再建立自动任务。下面示例只自动备份数据库，不包含证据、密钥和报表，也不自动清理旧备份。

在服务器创建 `/opt/pc-software-radar/backup-db.sh`，内容如下：

```bash
#!/usr/bin/env bash
set -euo pipefail
umask 077
cd /opt/pc-software-radar
backup_dir=/var/backups/pc-software-radar
mkdir -p "$backup_dir"
stamp=$(date -u +%Y%m%dT%H%M%SZ)
docker compose exec -T db sh -ec 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc -f /tmp/radar-backup.dump'
docker compose exec -T db pg_restore --list /tmp/radar-backup.dump >/dev/null
docker compose cp db:/tmp/radar-backup.dump "$backup_dir/radar-$stamp.dump"
sha256sum "$backup_dir/radar-$stamp.dump" > "$backup_dir/radar-$stamp.dump.sha256"
```

先人工运行，确认退出码、归档大小及异机副本：

```bash
sudo chmod 700 /opt/pc-software-radar/backup-db.sh
sudo /bin/bash /opt/pc-software-radar/backup-db.sh
timedatectl
sudo crontab -e
```

添加下面一行，每天**服务器时区** 03:00 执行（不是自动按北京时间）；`flock` 保证该计划不重叠，脚本路径和项目名保持不变：

```cron
0 3 * * * /usr/bin/flock -n /run/lock/radar-db-backup.lock /bin/bash /opt/pc-software-radar/backup-db.sh >> /var/log/radar-db-backup.log 2>&1
```

该任务需要服务器实际安装并运行 cron、提供 flock；Ubuntu 可用 `sudo apt-get install -y cron util-linux` 并 `sudo systemctl enable --now cron`。定期检查新归档和任务失败；备份日志另纳入 logrotate。设置异机加密复制及保留策略，避免同盘损坏或备份无上限占满磁盘。不要将该 Linux 备份目录误认为已自动接入 Windows 的备份新鲜度告警。

## 8. 更新、迁移与故障处理

升级按[运维手册](OPERATIONS.md#10-升级与回滚)执行：记录当前提交/镜像与迁移 → 停写并备份 → 获取选定版本 → 构建 → 单入口迁移 → 保留原 profiles 启动 → 业务验收。不要在业务运行期间直接执行未知数据修复脚本。

| 故障 | 检查顺序 |
|---|---|
| 拉取镜像/安装依赖失败 | 服务器 DNS、出站连接、镜像/包源可达性；不要关闭 TLS 校验绕过 |
| 预检失败 | `.env` 是否仍有占位、两组 NATS 密码是否相同、数据库密码是否 URL 安全 |
| 外网 502/证书失败 | 本机 ready → Caddy 日志 → 域名 A/AAAA → 安全组和 80/443 占用 |
| 本机 ready 失败 | `migrate` 日志与退出码 → 数据库权限/健康 → API 启动校验 |
| 页面正常但检查积压 | Dispatcher → 任务 Subject → 对应 Worker，尤其 `auto` 的 Windows 节点 |
| 升级后看起来数据全空 | Compose 项目名/实际卷是否改变、是否连接了新库；先核对，不再次初始化覆盖 |
| 磁盘增长 | Docker 日志、PostgreSQL/NATS 卷、快照、导入、制品、备份；先确认保留规则，不删除卷 |

实际部署完成后另写带日期的记录，保存服务器标识（脱敏）、代码版本、迁移、备份、验收和剩余限制。本文不存放服务器密码、临时访问链接或 API Key。

## 9. 从现有 Windows 部署迁移到服务器

新部署和迁移不是同一流程。已有软件、名单、事件、渠道或用户时，不能只复制代码后重新 bootstrap；必须迁移 PostgreSQL、原加密密钥和文件数据。

1. 记录原机器的代码版本、Alembic revision、数据库身份、文件目录及计划任务。先做隔离恢复演练，安排停写窗口；暂停看门狗、采集/通知/报表及所有外部 Worker，避免迁移两端同时发送或写入。
2. 从原 PostgreSQL 导出 custom 归档，验证目录并记录哈希。按运维手册备份快照、导入、制品和需要保留的报表；将原 `.env` 加密保存，不放入源码包。
3. 服务器使用与归档兼容的 PostgreSQL 版本；先以相同应用代码恢复并验收，再单独升级。填写新的域名和容器连接配置，保留原 `APP_SECRET_KEY`、`FIELD_ENCRYPTION_KEY` 以及与现有数据解密相关的配置，不照新安装步骤重新生成。
4. 在**全新、空的目标业务卷**中只启动基础设施，导入数据库，再恢复文件。以下命令会向目标库写入，只能用于已核对为空的目标，不能试用于现有业务服务器。

```bash
cd /opt/pc-software-radar
sudo docker compose up -d db nats
sudo docker compose ps -a
```

确认 db/nats 健康和目标库为空，将审核后的备份命名为服务器 `backups/radar.dump`，将对应文件归档命名为 `backups/radar-files.tar.gz`（归档根目录包含 `snapshots/`、`imports/`、`artifacts/`；报表另行处理），再执行：

```bash
sudo docker compose cp ./backups/radar.dump db:/tmp/radar-restore.dump
sudo docker compose exec -T db sh -ec 'pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --no-owner --no-privileges --exit-on-error /tmp/radar-restore.dump'
sudo docker compose build
sudo docker compose run --rm --no-deps --user 0 -v /opt/pc-software-radar/backups:/backup --entrypoint sh api -ec 'tar -xzf /backup/radar-files.tar.gz -C /app/data && chown -R 10001:10001 /app/data/snapshots /app/data/imports /app/data/artifacts'
sudo docker compose run --rm --no-deps migrate
```

归档必须来自自己可信备份，解包前检查条目。上例把恢复对象统一归属于目标数据库连接角色；自定义角色/授权需另按原权限记录恢复。旧版本备份中的绝对 Windows 文件路径也需专项检查和适配，复制到 Linux 同名目录不会自动修复数据库中的绝对路径。

5. 保持源机器停写，先执行 `sudo docker compose --profile https up -d api caddy`，只启动 API 和 HTTPS 入口进行数据量、账号、证据引用与渠道解密验收。核对未完成任务、通知重试/死信和报表时间窗口后，再执行 `sudo docker compose --profile https up -d` 恢复正常调度，并恢复 Windows 专用节点，完成第五节的业务验收。
6. NATS 是传输层，可按运维恢复策略从数据库中的待处理任务重建；不要让新库混用原机不同时间点的 JetStream 状态。源机器备份与现场先保留，明确回滚窗口及迁移后新增写入的处理方案。

默认 Compose 依赖 API 健康后会启动调度和通知进程；若需要先做只读验收，须另建隔离验收栈或明确只启动 API，不能直接整栈启动后再声称尚未恢复投递。
