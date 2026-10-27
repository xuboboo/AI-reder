# Excel/CSV 软件库导入

## 支持格式

- `.xlsx`
- `.xlsm`
- `.csv`（UTF-8 或 UTF-8 BOM）

不支持旧式二进制 `.xls`。

## 获取模板

后台点击“下载模板”，或调用：

```bash
curl -b cookies.txt -o software-library-template.xlsx \
  http://127.0.0.1:8000/soft/api/v1/library/import-template.xlsx
```

## 字段

| 标准字段 | 中文别名示例 | 必填 | 说明 |
|---|---|---:|---|
| `name` | 软件名称、名称、软件 | 是 | 软件显示名 |
| `publisher` | 发布者、开发商、厂商 | 否 | 用于身份匹配 |
| `official_url` | 官网、官方网站 | 否 | 官方主页 |
| `source_type` | 来源类型、监控类型 | 否 | 默认 `auto` |
| `source_ref` | 来源标识、来源地址 | 否 | 仓库、包 ID 或 Feed URL |
| `current_version` | 当前版本、已知版本 | 否 | 初始基线 |
| `check_interval_minutes` | 监控间隔分钟、检查间隔 | 否 | 默认 360 |
| `priority` | 优先级 | 否 | 0～100 |
| `tags` | 标签 | 否 | 逗号、分号均可 |
| `aliases` | 别名 | 否 | 用于匹配 |
| `notify_on_update` | 更新通知、通知 | 否 | 默认是 |
| `version_channel` | 版本通道 | 否 | 默认 stable |
| `version_path` | 版本字段路径 | 否 | JSON 点号路径 |
| `published_at_path` | 发布日期字段路径 | 否 | JSON 点号路径 |
| `detail_url_path` | 详情地址字段路径 | 否 | JSON 点号路径 |
| `css_selector` | CSS 选择器 | 否 | HTML 页面局部提取 |
| `version_regex` | 版本正则 | 否 | HTML 版本捕获规则 |
| `notes` | 备注 | 否 | 保存在元数据中 |

## 来源示例

```text
Visual Studio Code | Microsoft | github | microsoft/vscode
Google Chrome      | Google    | winget | Google.Chrome
示例客户端          | Example   | json   | https://example.com/update.json
macOS 客户端        | Example   | appcast| https://example.com/appcast.xml
```

## 重复判断

有来源标识时，优先按：

```text
工作区 + 归一化名称 + 来源类型 + 来源标识
```

没有来源标识时，按归一化名称、来源类型和发布者保守匹配。存在歧义时不会盲目合并。

## 安全处理

- 服务端生成随机文件名，不信任上传文件名作为路径。
- 校验扩展名和文件大小。
- 只读模式打开 Excel。
- 限制最大行数。
- 导出 CSV 时对 `= + - @` 开头单元格加前缀，降低公式注入风险。
- 完成后的源文件按保留期自动清理。

## 大文件策略

- 流式读取；
- 分块预取数据库已有行；
- 默认每 1000 行提交一次；
- 导入完成后只把软件标记为到期，由 Monitor Scheduler 分批创建任务；
- 不在上传请求中同步检查版本。
