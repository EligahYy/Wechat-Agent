# 项目状态（欧区半托CRM）

| 模块 | 当前状态 |
| --- | --- |
| 数据库 Schema | **Schema 34**（最新迁移 `033_merge_invalid_into_paused.sql`：合并 `无效` 至静默 `暂缓`；此前已完成 `028` 自动身份、`029` 时间线与待办、`030` `EU-FH` 备货批次、`031` 分析版本与自动流水线、`032` 零消息污染清理，并优化无迁移启动跳过写锁） |
| 增量 AI 与自动流水线（`v2/context_loader.py`、`v2/summarizer.py`、`v2/auto_pipeline.py`、`v2/auto_patrol.py`、`v2/shipment_scanner.py`） | 已交付：私聊全取 + 群聊 10 分钟窗口关联 + 附件占位 + 单次 LLM 刷新 + AI 待办建议 + `EU-FH` 单据识别 + 后台自动同步 + 暂缓静默仅 `EU-FH`/人工唤醒 |
| 后端 API（`api/v2_workspace.py`、`api/messages.py`、`api/contacts.py`、`api/settings.py`） | 已交付：4 态工作台聚合、单/批量刷新、阶段变更与一键恢复、AI 身份忽略/纠偏、待办确认与打卡、`GET /api/v2/source/status` 2 秒超时 `wx-cli` 探活、群聊 `focus_id` 跨会话定位修复 |
| 前端工作台与设置页（`App.tsx`、`V2WorkspacePage.tsx`、`MerchantQueuePane.tsx`、`V2IdentityDirectoryPage.tsx`、`SettingsPage.tsx`） | 已交付：更名 **欧区半托CRM**、Apple × Antigravity 极简悬浮风格、可折叠 4 分组跟进日程、顶栏内联单点阶段流转条（`新建联 › 聊需求 › 已报价 › 待下单 › 已下单`）、统一联系人身份页、3 卡 Bento 设置页与 DeepSeek/OpenAI 快捷预设 |
| 旧版 v1 清理 | 已彻底移除旧版 `analysis/`、`profiles/`、`context/`、`discovery/`、话术模块、过时设置卡片与失效测试 |

## 本地验收与推送清单

1. 后端测试：`.venv/bin/pytest -q`（核心关注 `test_v2_workspace.py`、`test_paused_silence_and_schedule_order.py`、`test_v2_source_status.py`、`test_identity_management_and_reactivate.py`、`test_message_focus_navigation.py`）。
2. 前端测试与构建：`cd frontend && npx vitest run src/features/v2/workspaceState.test.ts && npm run build && cd ..`。
3. 启动服务验证 `GET /api/health` 返回 `status=ok` 且 `schema_version=34`，确认 `GET /api/v2/source/status` 正常返回。
4. 核对 `git status` 无多余临时文件后提交并推送至 `origin main`。
