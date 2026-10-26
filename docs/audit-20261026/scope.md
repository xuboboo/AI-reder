# 本轮审计范围

- auth：用户直接请求 `/goal 做个全面代码审计，不依赖记忆`。
- in_scope：当前 `AI-reder` 工作区源码、未提交修改、测试、打包、Python 锁定依赖及部署配置。
- baseline：Git HEAD `c6fa0404e38b13b9e5a493696910329853e4f03d`；工作区开始时已有未提交修改。本轮不将整个 Git diff 归因于本次修改。
- network_profile：漏洞复现仅使用临时 SQLite、本机临时 HTTP 服务和 MockTransport；依赖下载、公告查询和漏洞数据库检查访问公网。
- excluded：生产数据库读写、生产服务重启、真实消息投递、安装包执行、公网主动攻击、既有记忆文件。
- validation_environment：Windows、Python 3.12.6；独立 `tmp/audit_20261026_env`，从更新后的 `requirements-dev.txt`/运行锁文件安装。
- flavor：null；普通源码安全与可靠性审计。

审计采用全仓静态扫描、关键路径人工审查、既有测试和新增复现相结合；并非对每一行源码做形式化证明。
