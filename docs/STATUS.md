# 项目状态（半托头程CRM 本地版 v1.0.1）

| 模块 | 当前状态 |
| --- | --- |
| 版本与数据库 Schema | **v1.0.1 · Schema 41**（最新迁移 `038_company_bento_workspace.sql`：建立独立唯一 `company_id` 客户公司档案表 `companies`、沟通人映射 `company_contacts`、店铺 `company_shops`、备货台账 `company_shipments`、待办 `company_todos`、跟进流水 `company_follow_up_logs` 与同群合并建议 `company_merge_suggestions`，无损平滑升级自历史 `001`~`037`） |
| 微信采集、富媒体与兼容诊断（`source/adapter.py`、`source/wechat_app.py`、`api/attachments.py`、`api/messages.py`） | 已交付：只读对接 `wx-cli 0.7.4+wechat-agent.2`，支持 `company:<company_id>` 跨同公司多微信号合并会话与原始消息时间线，完整打通 `/api/v1/media` 图片预览+高清灯箱、中文附件下载、语音实时转码 MP3 与视频播放 |
| 全量微信 L1 分流与 L2 滚动记忆引擎（`v2/companies_service.py`、`v2/rolling_engine.py`、`v2/auto_pipeline.py`） | 已交付：去掉 `direct_comm` 过滤盲区，全量私聊与对接群按 `last_scanned_at` 水位增量扫描；严禁群名直接建公司、区分需求方商家与供给方货代同行、专群同公司新成员生成归并建议、删除公司自动锁定防复活；L2 按公司维护 `<= 400` 字滚动记忆、备货演进与过期 AI 待办自动完结 |
| 隐私隔离与身份治理（`v2/privacy_purge.py`、`V2IdentityDirectoryPage.tsx`、`SettingsPage.tsx`） | 已交付：联系人身份页支持通过可搜索 `CompanySearchCombobox` 直接归入目标公司或跳转查看公司档案；强口令（`确认永久移除`）单事务物理擦除私聊、修订、FTS5 索引、本地缓存附件及群内本人发言并写入永久隔离名单 |
| 前端品牌与四项导航工作台（`App.tsx`、`WorkspaceOverviewPage.tsx`、`CompanyArchivePage.tsx`、`CompanyBentoRoom.tsx`、`CompanyChatDrawer.tsx`） | 已交付：**半托头程CRM** 品牌与 Temu 橙色圆角标识（`#FB7701`）、左侧四项一级导航（`跟进待办 / 公司档案 / 联系人身份 / 设置`）、规整对齐 CRM 数据表公司档案（去卡片墙杂乱感）、单公司「紧凑抬头 + `备货与待办` / `店铺与沟通人` 双分区页签 + 弹窗收纳」与右侧单栏紧凑聊天抽屉 |
| 一键部署与完整文档体系（`scripts/deploy-local.sh`、`scripts/start-local.sh`、`docs/FEATURES.md`、`docs/USER_GUIDE.md`、`docs/MAC_SETUP.md`） | 已交付：支持 Python 3.11~3.13 的幂等一键安装部署脚本、自动注入 `ffmpeg` 环境并托管 `wx-cli + uvicorn` 生命周期的一键联启脚本、功能白皮书与日常操作排障手册 |
| 测试与构建基线 | 全量后端 Pytest、前端 Vitest 单元测试与 TypeScript + Vite 生产打包 100% 零失败通过 |

## 本地验收与 v1.0.1 发布推送步骤

1. 全量后端测试：`PYTHONPATH=src ./.venv/bin/python -m pytest -q`
2. 全量前端单元测试与生产构建：`npm --prefix frontend run test:unit -- --run && npm --prefix frontend run build`
3. 启动服务验证 `GET /api/health` 返回 `{"status": "ok", "schema_version": 40}`，核查 Temu 品牌标识、左侧四项导航、公司档案数据表、双分区公司详情及右侧原文抽屉。
4. 确认 `git status` 干净后提交并打标签 `v1.0.1` 推送至 `origin main`，作为本地稳定基线。
