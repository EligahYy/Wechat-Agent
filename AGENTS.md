# AGENTS.md

半托头程CRM（`Wechat-Agent` 本地版 `v1.0.1`）开发与协作约定：在本仓库工作时，若本地已安装 Superpowers 技能目录（`.agents/skills/`），先按需读取适用技能再开展规划、调试、测试或代码审查；技能依赖通过 `bash scripts/install-superpowers.sh` 本地恢复，不提交 `.agents/` 目录。

## 当前有效设计基线（Schema 44）

1. **只读边界与隐私安全**：系统仅在本机回环地址只读采集桌面微信消息、管理本地 SQLite 客户公司跟进档案并调用用户自行配置的模型 API（密钥仅存 macOS Keychain，支持按需受控回显与复制）；严禁自动发送任何微信消息，且必须遵守 `purged_contacts` 永久物理抹除黑名单。
2. **核心代码入口**：
   - 公司级业务与资产治理：`src/wechat_agent/v2/companies_service.py`、`src/wechat_agent/api/v2_companies.py`
   - 双层 AI 跟进引擎：`src/wechat_agent/v2/rolling_engine.py`（0-Token 基线 + L1 会话路由 + 优先级队列）与 `src/wechat_agent/v2/business_agent.py`（Schema 44 四步受控业务跟进 Agent，只读查证工具 + 买手工作豁免 + 多商家群严格隔离）
   - 有效沟通降噪与角色规则：`src/wechat_agent/v2/effective_comm.py`、`src/wechat_agent/contacts/classifier.py`
   - 自动同步协调器与工作台接口：`src/wechat_agent/v2/auto_pipeline.py`、`src/wechat_agent/api/v2_workspace.py`
   - 前端四栏工作台：`frontend/src/app/App.tsx`、`frontend/src/features/v2/`（`WorkspaceOverviewPage.tsx`、`CompanyArchivePage.tsx`、`CompanyBentoRoom.tsx`、`V2IdentityDirectoryPage.tsx`、`CompanyChatDrawer.tsx`）
3. **工程红线**：
   - 保持 SQLite `WAL` 短连接与 `busy_timeout = 15000`，任何 `await llm_caller(...)` 网络等待期间严禁持有未提交写事务。
   - `frontend/src/features/v2/` 业务页面与弹窗严禁使用浏览器原生 `<select>`，统一采用自定义分段胶囊或搜索下拉框。
   - 涉及 `frontend/` 修改时必须执行 `npm --prefix frontend run build` 更新静态资源，确保 FastAPI 托管页面与源码一致。
4. **参考文档**：
   - [文档总览](docs/README.md)
   - [产品设计说明](docs/PRODUCT_DESIGN.md)
   - [交互与视觉设计](docs/INTERACTION_DESIGN.md)
   - [功能说明](docs/FEATURES.md)
   - [当前状态](docs/STATUS.md)
   - [开发工作流](docs/DEVELOPMENT_WORKFLOW.md)
