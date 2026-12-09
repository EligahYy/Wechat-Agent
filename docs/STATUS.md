# 项目状态（v2）

| 模块 | 当前状态 |
| --- | --- |
| 数据库 Schema | Schema 27（`024_merchant_cards.sql` + `025_v2_stage_and_role_hint.sql` + `026_follow_up_management.sql`） |
| v2 AI 整理引擎（`v2/context_loader.py`、`v2/summarizer.py`） | 已交付：私聊全取 + 群聊 10 分钟窗口关联 + 附件占位 + 单次 LLM 刷新 + AI 身份辅助判断（已兼容 DeepSeek/OpenAI 网关与 400 自动降级） |
| v2 工作台 API（`api/v2_workspace.py`） | 已交付：7 阶段漏斗计数、今日必跟队列、逾期/到期置顶与未来排期延后、单/批量刷新、阶段变更自动记流水、跟进打卡与时间轴查询 |
| 前端工作台与设置页（`V2WorkspacePage.tsx`、`SettingsPage.tsx`） | 已交付：Antigravity 左右分栏、5 步可视化阶段进度条、快捷排期与跟进打卡、跟进时间轴、AI 身份纠正横幅、设置页对称 3 行 Bento 布局 |
| 旧版 v1 与废弃项清理 | 已彻底移除 `analysis/`、`profiles/`、`context/`、`discovery/`、`model/prompts/`、`api/profiles.py`、`api/shipments.py`、话术功能、旧版前端档案组件、失效旧测试及过时 CRM 调研文档 |

## 本地验收与同步清单

1. 执行 `.venv/bin/pytest tests/test_v2_workspace.py -q` 与 `cd frontend && npm run build` 确认前后端通过。
2. 启动服务自动完成 Schema 27 迁移，验证 `GET /api/health` 返回 `schema_version=27`。
3. 在本地确认无误后执行 `git add -A && git commit && git push origin main` 同步至 GitHub 私有仓库。
