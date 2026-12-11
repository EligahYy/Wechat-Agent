# 项目状态（EU Desk 本地终版）

| 模块 | 当前状态 |
| --- | --- |
| 数据库 Schema | **Schema 37**（最新迁移 `036_purged_contacts.sql` 永久移除隐私隔离墓碑表；含 `035_contact_notes_and_company_links.sql` 防微信同步覆写的 `custom_remark` / `contact_note` 与同公司星型归并表 `merchant_company_links`；含 `034_ordered_pool_and_direct_todos.sql` 及历史 `001`~`033` 无损平滑迁移） |
| 微信采集、富媒体与兼容诊断（`source/adapter.py`、`source/wechat_app.py`、`api/attachments.py`、`api/messages.py`） | 已交付：只读对接 `wx-cli 0.7.4+wechat-agent.2`，完整打通 `/api/v1/media` 图片内联预览+高清灯箱、真实中文文件名附件下载、语音实时转码 MP3 点播与视频播放；自动探测 `/Applications/WeChat.app` 版本与安装渠道，异常/串号顶栏实时告警 |
| 增量 AI 与可调频同步流水线（`v2/auto_pipeline.py`、`v2/auto_patrol.py`、`v2/summarizer.py`、`v2/shipment_scanner.py`、`v2/company_links.py`） | 已交付：自动同步周期可配置（`5 ~ 1440` 分钟，最快下限 5 分钟）+ 顶栏/设置页一键「立即同步」（支持暂停态单次触发，内置 30 秒最快冷却上限）+ 单商家 `↻` 刷新前置增量拉取该商家簇最新微信消息并扫描 `EU-FH` 单号（离线优雅降级）+ 同公司一对多归并与一键无损 `设为主卡` |
| 隐私隔离与身份治理（`v2/privacy_purge.py`、`V2IdentityDirectoryPage.tsx`、`SettingsPage.tsx`） | 已交付：强口令（`确认永久移除`）物理擦除私聊、修订、FTS5 索引、本地缓存附件及群内本人发言并永久拉黑阻断 `wx-cli` 再次采集；设置页内置折叠式「已永久隔离名单」支持防误删 `解除隔离` |
| 前端工作台（`App.tsx`、`V2WorkspacePage.tsx`、`MessageTimeline.tsx`、`SettingsPage.tsx`） | 已交付：`待跟进 \| 未转化商家 \| 已下单 \| 已暂缓` 4 态顶栏、全局 `EU-FH` 单号搜索、可折叠跟进日程、单层紧凑头部、单列表直入待办与跟进时间轴（支持补记/编辑/删除）、富媒体沟通原文与 3 卡 Bento 设置页 |
| 一键部署与完整文档体系（`scripts/deploy-local.sh`、`scripts/start-local.sh`、`docs/FEATURES.md`、`docs/USER_GUIDE.md`） | 已交付：幂等一键安装部署脚本、自动注入 `ffmpeg` 环境并托管 `wx-cli + uvicorn` 生命周期的一键联启脚本、功能白皮书与日常操作排障手册 |
| 遗留清理与测试基线 | 已清理根目录历史补丁文件与全部零引用前端 v1 遗留组件；全仓裸 `.venv/bin/pytest -q`、`npm --prefix frontend run test:unit -- --run` 与 `npm --prefix frontend run build` 100% 零失败通过 |

## 本地验收与推送步骤

1. 全量后端测试：`.venv/bin/pytest -q`
2. 全量前端单元测试与生产构建：`npm --prefix frontend run test:unit -- --run && npm --prefix frontend run build`
3. 启动服务验证 `GET /api/health` 返回 `{"status": "ok", "schema_version": 37}`，核查图片/文件/语音附件预览下载、顶栏「立即同步」与设置页同步频率调节、`EU-FH` 单号搜索及设置页「已永久隔离名单」解除功能。
4. 确认 `git status` 干净后推送至 `origin main`，再基于最新稳定 `main` 切出新分支开展多用户 `server` 版开发。
