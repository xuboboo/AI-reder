# 发布华军ID、页面类型和当日版本订正

本次需要**数据库迁移 + 一次完整订正版导入 + 重建相关服务**。仅重启旧容器不会生效。发布期间暂停API及采集调度，保留现有环境配置、数据库和数据卷；按现有备份流程备份数据库与imports卷。以下命令在服务器的现有项目目录执行，由部署者操作。

## 本次数据口径

以《1102华军包名信息_已核对补填.xlsx》的“完整表(已补填)”为准：52,918个唯一华军ID、43,970个包名；Android软件30,116行、移动电脑版22,802行。完整表有325条updated核对行；“本次新增”表里的7条更新仅是332行新增子集的一部分，不能替代全量。

原始文件随镜像保存为 `app/resources/yingyongbao_corrected_20261102.xlsx`，SHA256：`f3d3562302cf0f2657a5aa9b8acd431ddf9becdbf5a77e03c31c5ff87c7ef287`。导入会归档该原件，并整体替换条目华军映射。同日已产生的相同包名、版本事实保留原事件ID，不重复创建；新增及复用数量分别统计。名单移除只清理旧映射，不把应用推断成商店下架。

## 生产执行顺序

先按现有Git流程取得已验收提交，再执行：

```bash
git pull --ff-only origin main
docker compose build api migrate collector-scheduler
docker compose stop api collector-scheduler
docker compose run --rm --no-deps migrate
docker compose run --rm --no-deps api python -m app.services.yingyongbao_reconcile
```

预览必须显示 `status=passed`、`mode=preview`、`database_written=false`、rows=52918、packages=43970，并核对上述文件摘要、两种页面类型及数量。预览只读取镜像内工作簿，不连接数据库。确认预览符合这次完整名单后执行：

```bash
docker compose run --rm --no-deps api python -m app.services.yingyongbao_reconcile --apply \
  --report /app/data/artifacts/yingyongbao-correction-import.json
docker compose up -d --no-deps api collector-scheduler
```

`--apply` 单事务提交，记录审计；重复执行相同原件返回 `duplicate=true`，不新增记录。迁移目标为 `20261104_0027`，新增冻结类型、同日排序时间及事件引用表，不改旧事件ID和原始证据。服务未恢复前若导入失败，先根据错误修复迁移或归档权限后重试；不要清空数据库重做。复用数取决于服务器已存在的事件，不能预设为某个固定数字。

默认原件核对日期是北京时间2026-11-02；若服务器已导入更晚日期的核对表，工具会拒绝回退。此时须由运营者提供最新日期的十列完整订正版，通过 `--workbook /容器内实际文件路径` 导入，不能篡改旧表日期绕过保护。也可在软件动态页面使用已有导入按钮上传已核验的完整十列表；仅部署工作区所有者可操作，读取Key没有导入权限。

## 接口消费者需要处理

订正后为 `schema_version="3"`；`mapping_revision` 标识完整ID×包名×页面类型，`mapping_reference` 指向可下载校验的权威原件。`huajun_mappings` 内每个ID独立保留类型 `Android软件` / `移动电脑版`，不能将顶层类型套给同包其他ID。

旧映射版本的指定批次或分页游标返回409 `mapping_revision_changed`：清除旧游标，从最新快照重读。部署新代码后尚未导入订正版时，已知错配快照返回409 `mapping_correction_required`。同日复用事件仍使用原事件ID，`event_import_id` 保留原事实批次，`mapping_correction=true`；消费方应更新已有任务的映射，不再次通知版本升级。完整字段见 [应用宝接口说明](YINGYONGBAO_API_CLIENT.md)。

## 发布后只读复验

从交互环境读入现有读取Key，避免写入命令历史：

```bash
read -r -s -p '现有读取 API Key: ' RADAR_API_KEY
echo
export RADAR_API_KEY
docker compose exec -T -e RADAR_API_KEY api python - --full-checks \
  --report /app/data/artifacts/yingyongbao-correction-verification.json \
  < scripts/verify_yingyongbao_page_types.py
unset RADAR_API_KEY
```

脚本仅发GET：下载同源权威证据核对SHA256及映射版本，遍历同一快照的checks与events全部分页，验证ID×包名×类型、嵌套映射一致性及无重复记录。以本次运行的 `status=passed` 为准；若容器无法访问正式域名，改在能访问公网且已安装项目依赖的主机运行。此文档不代表已经执行公网部署。

## 后续每日表

十列依次为华军id、华军软件名称、应用标识(package)、页面类型、应用宝URL、应用宝名称、应用宝最新版本号、昨日版本号、应用宝更新时间、核对结果。需要核对汇总中的核对基准日期与原表总行数，以及“完整表(已补填)”或“全部核对”全量明细；页面类型表头也兼容“华军类型”。存在新增子表时，逐行核对子集与汇总，拒绝公式、冲突ID、状态/版本冲突和不完整表。

九列旧表仅在其ID×包名全部符合已确认基线时兼容，并继承冻结类型。修改关系或新增ID请用十列完整表；不能用九列表覆盖订正版。后续完整十列表的正常导入无需改镜像资源，接口以最新已入库权威工作簿为准。
