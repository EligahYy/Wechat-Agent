# 项目状态（EU Desk 本地版 v1.0.0）

| 模块 | 当前状态 |
| --- | --- |
| 版本与数据库 Schema | **v1.0.0 · Schema 38**（最新迁移 `037_five_stage_and_wave_model.sql`：原子归并标准 5 阶段枚举并新增 `campaign_waves` 半月价卡波次表；含 `036_purged_contacts.sql` 隐私墓碑表、`035_contact_notes_and_company_links.sql` 同公司星型归并及历史 `001`~`034` 无损平滑迁移） |
| 微信采集、富媒体与兼容诊断（`source/adapter.py`、`source/wechat_app.py`、`api/attachments.py`、`api/messages.py`） | 已交付：只读对接 `wx-cli 0.7.4+wechat-agent.2`，完整打通 `/api/v1/media` 图片内联预览+高清灯箱、真实中文文件名附件下载、语音实时转码 MP3 点播与视频播放；自动探测 `/Applications/WeChat.app` 版本与安装渠道，异常/串号顶栏实时告警 |
| 双周期跟进与增量 AI 流水线（`v2/auto_pipeline.py`、`v2/auto_patrol.py`、`v2/campaigns.py`、`v2/summarizer.py`、`v2/shipment_scanner.py`、`v2/company_links.py`） | 已交付：标准 5 阶段（`新建联 / 需求沟通 / 报价促单 / 已下单 / 暂缓`）+ 破冰/报价 72h 单次封顶热追单 + 老客 48h 新意向核实 + 暂缓客户主动头程询价自唤醒 + 半月价卡/海报一键波次激活与 15 天周期提醒 + 同公司一对多归并与无损 `设为主卡` |
| 隐私隔离与身份治理（`v2/privacy_purge.py`、`V2IdentityDirectoryPage.tsx`、`SettingsPage.tsx`） | 已交付：手动标为「商家」自动建 `新建联` 卡并派发破冰待办；强口令（`确认永久移除`）物理擦除私聊、修订、FTS5 索引、本地缓存附件及群内本人发言并永久拉黑；设置页独立「永久隔离名单」卡片支持一键 `解除隔离` |
| 前端工作台（`App.tsx`、`V2WorkspacePage.tsx`、`MerchantQueuePane.tsx`、`CampaignWaveDialog.tsx`、`DemandTimelinePane.tsx`、`SettingsPage.tsx`） | 已交付：`[ 待跟进 ] \| [ 未转化 · 已下单 · 已暂缓 ]` 顶栏双区隔离、未转化三态内联筛选与「发起价卡触达」弹窗、五组可折叠日程（含 `本轮价卡触达`，且未转化客户严格排在 `老客复购` 之前）、完结顺延 vs 编辑置顶双轨焦点、备货档案分级行操作与 2×2 四卡 Bento 设置页 |
| 一键部署与完整文档体系（`scripts/deploy-local.sh`、`scripts/start-local.sh`、`docs/FEATURES.md`、`docs/USER_GUIDE.md`） | 已交付：幂等一键安装部署脚本、自动注入 `ffmpeg` 环境并托管 `wx-cli + uvicorn` 生命周期的一键联启脚本、功能白皮书与日常操作排障手册 |
| 测试与构建基线 | 全量后端测试、前端单元测试与 TypeScript + Vite 生产打包 100% 零失败通过 |

## 本地验收与 v1.0.0 发布推送步骤

1. 全量后端测试：`PYTHONPATH=src ./.venv/bin/python -m pytest -q`
2. 全量前端单元测试与生产构建：`npm --prefix frontend run test:unit -- --run && npm --prefix frontend run build`
3. 启动服务验证 `GET /api/health` 返回 `{"status": "ok", "schema_version": 38}`，核查双区顶栏、价卡触达弹窗、图片/附件预览下载及设置页 2×2 卡片布局。
4. 确认 `git status` 干净后提交并打标签 `v1.0.0` 推送至 `origin main`，作为本地终版稳定基线（后续多用户 `server` 版从该基线切新分支演进）。
