# 项目状态（欧区半托CRM）

| 模块 | 当前状态 |
| --- | --- |
| 数据库 Schema | **Schema 36**（最新迁移 `035_contact_notes_and_company_links.sql`：新增防微信同步覆写的 `contacts.custom_remark` / `contact_note` 与同公司多联系人星型归并表 `merchant_company_links`；兼容 `034_ordered_pool_and_direct_todos.sql` 及历史 `028`~`033` 平滑升级） |
| 增量 AI 与自动流水线（`v2/company_links.py`、`v2/context_loader.py`、`v2/summarizer.py`、`v2/auto_pipeline.py`、`v2/auto_patrol.py`、`v2/shipment_scanner.py`） | 已交付：同公司主从归并（从卡免重复催单、专群合并计 1 户、`EU-FH` 单据共享归集并推进主卡至 `已下单`）+ 单商家专群全视野 + `已下单（备货中）` 退出售前巡检与 LLM 待办 + `48h 核实未下单` 限定 `询价中/方案对接` 且单户合并为 1 条 + LLM 单户最多 1 条直入 `open` |
| 后端 API（`api/v2_workspace.py`、`api/messages.py`、`api/contacts.py`、`api/settings.py`） | 已交付：4 池计数与复购指标聚合、待办行内修改（AI 转人工接管）与完成续接下次跟进、跟进记录增删改（`PATCH/DELETE /logs/{log_id}`）、联系人独立备注（`PATCH /contacts/{id}/note`）、同公司候选推荐与绑定解绑（`company-candidates` / `company-links`）、`wx-cli` 探活与群聊 `focus_id` 定位 |
| 前端工作台与设置页（`App.tsx`、`V2WorkspacePage.tsx`、`MerchantQueuePane.tsx`、`FollowUpTodoPane.tsx`、`FollowUpTimeline.tsx`、`V2IdentityDirectoryPage.tsx`、`SettingsPage.tsx`） | 已交付：`待跟进 | 未转化商家 | 已下单 | 已暂缓` 顶栏、移出当前列表自动顺延切换右侧详情、单一 `待办列表`（行内改文案/排期 + 完成续接下次跟进）、跟进记录时间轴补记/编辑/删除、工作台与身份页联系人备注、同公司关联抽屉与沟通原文成员会话切换 |
| 旧版 v1 清理 | 已彻底移除旧版 `analysis/`、`profiles/`、`context/`、`discovery/`、话术模块与过时设置卡片 |

## 本地验收与推送清单

1. 后端测试：`.venv/bin/pytest tests/test_company_links_notes_and_logs.py tests/test_ordered_pool_and_direct_todos.py tests/test_auto_patrol_and_reconcile.py tests/test_summarizer_platform_todos.py tests/test_v2_followup_status.py tests/test_paused_silence_and_schedule_order.py tests/test_group_context_and_queue_priority.py tests/test_zero_msg_pollution_cleanup_and_toggle.py tests/test_v2_timeline_and_todos.py -q`。
2. 前端测试与构建：`cd frontend && npm run test:unit -- --run && npm run build && cd ..`。
3. 启动服务验证 `GET /api/health` 返回 `status=ok` 且 `schema_version=36`，确认暂缓/完成待办移出列表自动顺延、跟进记录编辑删除、联系人备注及同公司关联归并均正常工作。
4. 核对 `git status` 无多余临时文件后提交并推送至 `origin main`。
