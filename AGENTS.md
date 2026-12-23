# AGENTS.md

半托头程CRM（云端共用版 `v2.1` / 本地单机版 `v1.0.1`，SQLite `Schema 44`）工程协作约定：

1. **安全与只读边界**：仅只读采集工作微信文本与文件名占位信息，严禁自动发送微信消息；严格执行 `sync_blacklist` / `purged_contacts` 隔离与云端大区 RBAC、私聊席位隔离及 CSRF/登录限流校验。
2. **核心模块**：
   - 云端认证、采集接入与底库晋升：`src/wechat_agent/cloud/`、`src/wechat_agent/api/cloud_*.py`、`src/wechat_agent/collector_daemon/`
   - 公司档案、记忆账本与多待办 AI 引擎：`src/wechat_agent/v2/companies_service.py`、`src/wechat_agent/v2/memory_ledger.py`、`src/wechat_agent/v2/rolling_engine.py`、`src/wechat_agent/v2/business_agent.py`
   - 降噪与身份/待办豁免规则：`src/wechat_agent/v2/effective_comm.py`、`src/wechat_agent/wechat_xml.py`
   - 前端工作台：`frontend/src/app/App.tsx`、`frontend/src/features/v2/`、`frontend/src/features/cloud/`
3. **工程红线**：
   - SQLite 保持 `WAL` 短连接（`busy_timeout = 15000`），`await llm_caller(...)` 期间禁止持有写事务。
   - 前端业务视图与弹窗禁止使用原生 `<select>`；修改 `frontend/` 后必须运行 `npm --prefix frontend run build`。
4. **文档索引**：[文档目录](docs/README.md) · [功能设计](docs/FEATURES.md) · [使用 SOP](docs/USER_GUIDE.md) · [云端部署](docs/CLOUD_SETUP.md) · [Mac 单机部署](docs/MAC_SETUP.md)
