# 发布应用宝接口的华军页面类型

本次只增加返回信息，不改鉴权、分页游标、事件ID、版本事实或导入表格式。现有九列每日核对表继续使用。无需数据库迁移、SQL回填或重新导入历史表，也不会为补类型生成新版本动态。

## 调用方如何取值

- 默认 `format=checks`：`items[].page_type` 对应该行 `huajun_id`。
- `format=events` 或 `dedupe=package`：遍历 `items[].huajun_mappings`，逐个取 `huajun_id` 与 `page_type`。同包不同ID可能有不同类型，不能共用顶层类型。
- 事件的 `huajun_mappings` 与 `listing.huajun_mappings` 一致。传华军ID筛选时，数组也限定在筛选范围内。
- 值为 `安卓`、`移动电脑版`，对照表没有的ID返回 `未注明`。这不是身份匹配确认；原有名称置信度规则继续生效。

来源是提供的《华军id类型.xlsx》，SHA256为 `13d5c44f4119196253c85fc1c8cc365ae468852011b11bcfb376735f2862476f`。随镜像携带的资源含53,010个唯一ID：安卓30,129个，移动电脑版22,881个。

对2026-11-01原核对表的52,833行，52,491行可补类型，342行缺少对应ID，其中4行标记更新。这些行保留并返回 `未注明`，不能伪造类型；缺失清单见本次交付的 `outputs/page-types/missing-page-types.csv`。此前公网返回的100条动态，其全部映射均被类型表覆盖。以上是指定快照的对账，不保证未来新增ID一定已在对照表中。

## 生产环境操作

在现有生产项目目录中执行。沿用当前 Git 发布流程取得已验收提交；若服务器从 main 发布，工作区干净后执行：

```bash
git pull --ff-only origin main
```

确认更新后的代码包含下列三个文件：

```bash
test -f app/services/yingyongbao_page_types.py
test -f app/resources/yingyongbao_huajun_page_types.json.gz
test -f scripts/verify_yingyongbao_page_types.py
```

对本仓库的 Compose 服务，最小更新是重建并重新创建API容器。pip镜像参数沿用服务器当前已验证的构建方式：

```bash
docker compose build api
docker compose up -d --no-deps api
docker compose exec -T api python -c "from app.services.yingyongbao_page_types import load_page_types; print(len(load_page_types()))"
```

最后一条应输出53010。仅执行 `docker compose restart api` 不会把新代码和资源复制进旧镜像。保留现有 `.env`、本地Compose覆盖文件、数据库和命名数据卷；本次无需调整Nginx、CSP或文档开关，也不要执行 `down -v`。非Compose部署按现有服务管理方式更新代码与资源，并重启所有API worker。

## 发布后只读验收

在Bash中读入现有有权读取该工作区的API Key，不把Key写进代码或命令历史。验证脚本只发GET请求，不写业务记录：

```bash
read -r -s -p '现有读取 API Key: ' RADAR_API_KEY
echo
export RADAR_API_KEY
docker compose exec -T -e RADAR_API_KEY api python - --full-checks \
  --report /app/data/artifacts/yingyongbao-page-types-verification.json \
  < scripts/verify_yingyongbao_page_types.py
unset RADAR_API_KEY
```

脚本使用正式公网 `/soft` 地址，检查同一快照的全部核对行和动态分页、每个ID对应的类型、顶层与嵌套映射一致性，并输出 `status: passed`；历史没有类型的ID会按真实缺失情况计为 `未注明`，不会悄悄套用别的ID类型。若正式域名无法从容器访问，应在可访问公网且已安装项目运行依赖的主机运行同一脚本，不能把未执行写成通过。

如返回503 `page_type_registry_unavailable`，检查新镜像是否携带资源以及gzip/JSON完整性。服务失效不能通过修改Key或重新导入每日表解决。

## 后续补齐或更新类型表

类型表保持一个工作表，两列必须为 `华军ID`、`页面类型`。ID为正整数且不能重复，类型只接受上述两类。新表必须是完整表；生成器是整体替换，不是把增量拼接进旧资源。

在安装了开发依赖的项目环境中执行：

```bash
python scripts/build_yingyongbao_page_types.py ./华军id类型.xlsx \
  --report outputs/page-types/source-build.json
```

脚本先完整验证再原子替换 `app/resources/yingyongbao_huajun_page_types.json.gz`，校验失败不破坏已有资源，不连接数据库。更新后重新执行统一验收、发布新资源及代码、重建镜像并重新创建API容器。引用表在worker进程内缓存，不能只修改宿主机文件而不更新容器。

## 本次验证范围

隔离回归覆盖同包多ID异类型、默认核对行、按包合并、事件格式、ID筛选、未知ID、低置信度隔离、旧批次只读关联、幂等，以及类型源失效时的503与事务回滚。完整验收与本机真实PostgreSQL服务验证的最终报告路径随交付给出；公网新功能只有部署后执行本节验证，才可标记为通过。
