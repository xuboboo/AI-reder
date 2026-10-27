# 全部业务 API 操作索引

该索引中的路径相对于 Base URL；本机 Base URL 为 http://127.0.0.1:8000/soft，正式 Base URL 为 https://radar.ydsdoa.cn/soft。请求字段、响应模型和文件格式以运行实例的 /soft/openapi.json 为准。最低 scope 还须与创建者当前角色、工作区及资源状态同时满足。

| 业务组 | 方法 | 开放路径 | 最低 Key 权限 | 操作 |
| --- | --- | --- | --- | --- |
| 来源与运行管理 | GET | /api/v1/open/business/health | business:read | health |
| 来源与运行管理 | GET | /api/v1/open/business/ready | business:read | ready |
| 目录与发现 | GET | /api/v1/open/business/dashboard/stats | business:read | dashboard_stats |
| 目录与发现 | GET | /api/v1/open/business/discovery/status | business:read | get_discovery_status |
| 目录与发现 | GET | /api/v1/open/business/events | business:read | list_events |
| 目录与发现 | GET | /api/v1/open/business/version-candidates | business:read | list_version_candidates |
| 目录与发现 | GET | /api/v1/open/business/listings | business:read | list_listings |
| 目录与发现 | GET | /api/v1/open/business/listings/export | business:read | export_listings |
| 目录与发现 | GET | /api/v1/open/business/software | business:read | list_software |
| 来源与运行管理 | GET | /api/v1/open/business/crawl-runs | business:read | list_crawl_runs |
| 来源与运行管理 | GET | /api/v1/open/business/source-states | business:read | list_source_states |
| 目录与发现 | GET | /api/v1/open/business/sources | business:read | list_catalog_sources |
| 来源与运行管理 | GET | /api/v1/open/business/source-health/{source}/samples | business:read | list_source_health_samples |
| 来源与运行管理 | GET | /api/v1/open/business/source-health/{source}/events | business:read | list_source_health_events |
| 来源与运行管理 | GET | /api/v1/open/business/source-health/{source}/summary | business:read | get_source_health_summary |
| 来源与运行管理 | POST | /api/v1/open/business/source-health/{source}/probe | operations:manage | probe_source_now |
| 来源与运行管理 | POST | /api/v1/open/business/source-health/{source}/cooldown | operations:manage | cooldown_source |
| 来源与运行管理 | POST | /api/v1/open/business/source-health/{source}/half-open | operations:manage | half_open_source |
| 来源与运行管理 | POST | /api/v1/open/business/source-health/{source}/mode/{mode} | operations:manage | change_source_mode |
| 来源与运行管理 | PATCH | /api/v1/open/business/source-health/{source}/policy | operations:manage | patch_source_policy |
| 通知渠道与规则 | GET | /api/v1/open/business/notifications | business:read | list_notifications |
| 通知渠道与规则 | POST | /api/v1/open/business/notifications/{notification_id}/hide | business:write | hide_notification |
| 通知渠道与规则 | POST | /api/v1/open/business/notifications/{notification_id}/restore | business:write | restore_notification |
| 来源与运行管理 | POST | /api/v1/open/business/crawl/{source} | operations:manage | trigger_crawl |
| 通知渠道与规则 | POST | /api/v1/open/business/notifications/test-environment | operations:manage | test_environment_notifications |
| 通知渠道与规则 | POST | /api/v1/open/business/notifications/{notification_id}/retry | business:write | retry_notification |
| 来源与运行管理 | POST | /api/v1/open/business/source-states/{source}/reset-baseline | operations:manage | reset_baseline |
| 通知渠道与规则 | GET | /api/v1/open/business/channels | business:read | list_channels |
| 通知渠道与规则 | POST | /api/v1/open/business/channels | business:write | create_channel |
| 通知渠道与规则 | PATCH | /api/v1/open/business/channels/{channel_id} | business:write | update_channel |
| 通知渠道与规则 | DELETE | /api/v1/open/business/channels/{channel_id} | business:write | delete_channel |
| 通知渠道与规则 | POST | /api/v1/open/business/channels/{channel_id}/test | business:write | test_channel |
| 通知渠道与规则 | GET | /api/v1/open/business/watch-rules | business:read | list_watch_rules |
| 通知渠道与规则 | POST | /api/v1/open/business/watch-rules | business:write | create_watch_rule |
| 通知渠道与规则 | PATCH | /api/v1/open/business/watch-rules/{rule_id} | business:write | update_watch_rule |
| 通知渠道与规则 | DELETE | /api/v1/open/business/watch-rules/{rule_id} | business:write | delete_watch_rule |
| 邮件报表 | GET | /api/v1/open/business/email-report/settings | business:read | get_email_report_settings |
| 邮件报表 | PATCH | /api/v1/open/business/email-report/settings | business:write | update_email_report_settings |
| 邮件报表 | POST | /api/v1/open/business/email-report/test | business:write | test_email_report |
| 邮件报表 | POST | /api/v1/open/business/email-report/send-now | business:write | send_email_report_now |
| 邮件报表 | GET | /api/v1/open/business/email-report/logs | business:read | list_email_report_logs |
| 邮件报表 | POST | /api/v1/open/business/email-report/logs/{log_id}/hide | business:write | hide_email_report_log |
| 邮件报表 | POST | /api/v1/open/business/email-report/logs/{log_id}/restore | business:write | restore_email_report_log |
| 团队、审计与 API 治理 | GET | /api/v1/open/business/team | full | list_team |
| 团队、审计与 API 治理 | POST | /api/v1/open/business/team | full | create_team_user |
| 团队、审计与 API 治理 | PATCH | /api/v1/open/business/team/{target_user_id} | full | update_team_user |
| 团队、审计与 API 治理 | DELETE | /api/v1/open/business/team/{target_user_id} | full | delete_team_user |
| 团队、审计与 API 治理 | GET | /api/v1/open/business/api-keys | full | list_api_keys |
| 团队、审计与 API 治理 | GET | /api/v1/open/business/api-keys/usage | full | api_keys_usage |
| 团队、审计与 API 治理 | GET | /api/v1/open/business/api-request-logs | full | list_api_request_logs |
| 定向监控管理 | GET | /api/v1/open/business/targeted-watch/entries | business:read | targeted_watch_entries |
| 定向监控管理 | GET | /api/v1/open/business/targeted-watch/overview | business:read | targeted_watch_overview |
| 定向监控管理 | GET | /api/v1/open/business/targeted-watch/unmatched | business:read | targeted_watch_unmatched |
| 定向监控管理 | POST | /api/v1/open/business/targeted-watch/import | business:write | targeted_watch_import |
| 定向监控管理 | DELETE | /api/v1/open/business/targeted-watch/entries/{entry_id} | business:write | targeted_watch_delete |
| 团队、审计与 API 治理 | POST | /api/v1/open/business/api-keys | full | create_api_key |
| 团队、审计与 API 治理 | POST | /api/v1/open/business/api-keys/{key_id}/enable | full | enable_api_key |
| 团队、审计与 API 治理 | DELETE | /api/v1/open/business/api-keys/{key_id} | full | revoke_api_key |
| 团队、审计与 API 治理 | GET | /api/v1/open/business/audit-logs | full | list_audit_logs |
| 团队、审计与 API 治理 | POST | /api/v1/open/business/audit-logs/cleanup | full | cleanup_audit_logs |
| 团队、审计与 API 治理 | DELETE | /api/v1/open/business/audit-logs/{audit_log_id} | full | delete_audit_log |
| 来源与运行管理 | GET | /api/v1/open/business/system/runtime-health | business:read | system_runtime_health |
| 来源与运行管理 | GET | /api/v1/open/business/system/config | full | system_config |
| 自定义监控库与导入 | GET | /api/v1/open/business/library/stats | business:read | library_stats |
| 自定义监控库与导入 | GET | /api/v1/open/business/library/items | business:read | list_library_items |
| 自定义监控库与导入 | POST | /api/v1/open/business/library/items | business:write | create_library_item |
| 自定义监控库与导入 | PATCH | /api/v1/open/business/library/items/{item_id} | business:write | update_library_item |
| 自定义监控库与导入 | DELETE | /api/v1/open/business/library/items/{item_id} | business:write | delete_library_item |
| 自定义监控库与导入 | POST | /api/v1/open/business/library/items/{item_id}/check | business:write | check_library_item |
| 自定义监控库与导入 | POST | /api/v1/open/business/library/checks/{check_id}/acknowledge | business:write | acknowledge_library_check |
| 自定义监控库与导入 | POST | /api/v1/open/business/library/check-all | business:write | check_all_library_items |
| 自定义监控库与导入 | GET | /api/v1/open/business/library/items/{item_id}/history | business:read | library_item_history |
| 自定义监控库与导入 | GET | /api/v1/open/business/library/export.csv | business:read | export_library |
| 自定义监控库与导入 | GET | /api/v1/open/business/library/import-template.xlsx | business:read | import_template |
| 自定义监控库与导入 | POST | /api/v1/open/business/library/imports | business:write | create_import |
| 自定义监控库与导入 | GET | /api/v1/open/business/library/imports | business:read | list_imports |
| 自定义监控库与导入 | POST | /api/v1/open/business/library/imports/{batch_id}/hide | business:write | hide_import_batch |
| 自定义监控库与导入 | POST | /api/v1/open/business/library/imports/{batch_id}/restore | business:write | restore_import_batch |
| 版本溯源搜索 | POST | /api/v1/open/business/search/resolve | business:write | create_search |
| 版本溯源搜索 | GET | /api/v1/open/business/search/requests/{request_id} | business:read | get_search |
| 任务管理 | GET | /api/v1/open/business/tasks | business:read | list_tasks |
| 任务管理 | GET | /api/v1/open/business/tasks/summary | business:read | task_summary |
| 任务管理 | POST | /api/v1/open/business/tasks/{task_id}/hide | business:write | hide_finished_task |
| 任务管理 | POST | /api/v1/open/business/tasks/{task_id}/restore | business:write | restore_hidden_task |
| 任务管理 | POST | /api/v1/open/business/tasks/{task_id}/retry | business:write | retry_task |
| 任务管理 | POST | /api/v1/open/business/tasks/{task_id}/cancel | business:write | cancel_task |
| 质量复核与安装包 | GET | /api/v1/open/business/quality/summary | business:read | quality_summary |
| 质量复核与安装包 | GET | /api/v1/open/business/quality/reviews | business:read | list_reviews |
| 质量复核与安装包 | POST | /api/v1/open/business/quality/reviews/{review_id}/hide | business:write | hide_review |
| 质量复核与安装包 | POST | /api/v1/open/business/quality/reviews/{review_id}/restore | business:write | restore_review |
| 质量复核与安装包 | GET | /api/v1/open/business/quality/reviews/{review_id} | business:read | review_detail |
| 质量复核与安装包 | POST | /api/v1/open/business/quality/reviews/{review_id}/approve | business:write | approve_review |
| 质量复核与安装包 | POST | /api/v1/open/business/quality/reviews/{review_id}/reject | business:write | reject_review |
| 质量复核与安装包 | POST | /api/v1/open/business/quality/reviews/{review_id}/ignore | business:write | ignore_review |
| 质量复核与安装包 | GET | /api/v1/open/business/quality/artifacts | business:read | list_artifacts |
| 质量复核与安装包 | POST | /api/v1/open/business/quality/artifacts/{artifact_id}/hide | business:write | hide_artifact |
| 质量复核与安装包 | POST | /api/v1/open/business/quality/artifacts/{artifact_id}/restore | business:write | restore_artifact |
| 质量复核与安装包 | POST | /api/v1/open/business/quality/artifacts | business:write | create_artifact |
| 质量复核与安装包 | POST | /api/v1/open/business/quality/artifacts/{artifact_id}/retry | business:write | retry_artifact |
| 软件热度 | GET | /api/v1/open/business/heat/settings | business:read | get_heat_settings |
| 软件热度 | PATCH | /api/v1/open/business/heat/settings | business:write | update_heat_settings |
| 软件热度 | POST | /api/v1/open/business/heat/run | business:write | trigger_heat_run |
| 软件热度 | GET | /api/v1/open/business/heat/rank | business:read | get_heat_rank |
| 软件热度 | GET | /api/v1/open/business/heat/export.xlsx | business:read | export_heat_excel |
| 软件热度 | GET | /api/v1/open/business/heat/runs | business:read | list_heat_runs |
| 来源与运行管理 | GET | /api/v1/open/business/system/monitoring/summary | business:read | runtime_monitoring_summary |
| 来源与运行管理 | GET | /api/v1/open/business/system/monitoring/timeline | business:read | runtime_monitoring_timeline |
| 团队、审计与 API 治理 | PATCH | /api/v1/open/business/api-keys/{key_id} | full | edit_key |
| 团队、审计与 API 治理 | POST | /api/v1/open/business/api-keys/{key_id}/rotate | full | rotate_key |
| 团队、审计与 API 治理 | GET | /api/v1/open/business/api-governance/overview | full | overview |
| 团队、审计与 API 治理 | PUT | /api/v1/open/business/api-governance/log-policy | full | update_policy |
| 团队、审计与 API 治理 | POST | /api/v1/open/business/api-governance/log-cleanup | full | cleanup_logs |
| 团队、审计与 API 治理 | POST | /api/v1/open/business/api-governance/logs/manual-cleanup | full | manual_cleanup_logs |
| 团队、审计与 API 治理 | GET | /api/v1/open/business/api-governance/log-export | full | export_logs |
| 任务管理 | GET | /api/v1/open/business/tasks/{task_id} | business:read | task_detail |
| 自定义监控库与导入 | GET | /api/v1/open/business/library/items/{item_id} | business:read | library_item_detail |
| 自定义监控库与导入 | GET | /api/v1/open/business/library/imports/{batch_id} | business:read | import_batch_detail |
| 定向监控管理 | POST | /api/v1/open/business/targeted-watch/entries/{entry_id}/matches | business:write | targeted_manual_match |
| 定向监控管理 | DELETE | /api/v1/open/business/targeted-watch/entries/{entry_id}/matches/{listing_id} | business:write | targeted_remove_match |
