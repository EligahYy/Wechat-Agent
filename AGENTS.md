# 本项目开发约定

## 产品依据（半托头程CRM v1.0.1）

以 `docs/README.md` 指向的当前文档为准，用户后续明确调整优先。

- **当前产品核心**：围绕跨境电商欧区半托管头程备货的**独立公司唯一 ID（`cmp_<12hex>`）领域模型、标准 5 阶段转化漏斗（`新建联 / 需求沟通 / 报价促单 / 已下单 / 暂缓`）、左侧四项一级导航（`跟进待办 / 公司档案 / 联系人身份 / 设置`）、全量微信消息 L1 分流 + L2 滚动记忆（`<= 400` 字）与智能待办推荐、主要物流沟通人（`primary_contact_id`）及名下店铺/备货台账闭环、富媒体原文溯源与隐私硬隔离治理**，追求“单机轻量、信息克制、每天用得上”。
- **架构边界**：
  - 核心公司级能力统一在 `src/wechat_agent/v2/`（`companies_service.py`、`rolling_engine.py`、`privacy_purge.py`、`auto_pipeline.py`）与 `src/wechat_agent/api/v2_companies.py` 演进，基于 **Schema 41**（`038_company_bento_workspace.sql`：`companies`、`company_contacts`、`company_shops`、`company_shipments`、`company_todos`、`company_follow_up_logs`、`company_merge_suggestions`）。
  - 数据库、API、AI 提示词与前端全面统一为 5 个标准阶段 `新建联 / 需求沟通 / 报价促单 / 已下单 / 暂缓`，入口层通过 `normalize_stage()` 兼容大模型或历史输入别名。
  - `source/`（只读 `wx-cli` 消息与 `/api/v1/media` 富媒体流拉取、本机微信版本探测与历史导入）、`model/`（配置与 Keychain 凭证）、`messages/`（跨同公司多联系人 `company:<company_id>` 原文查阅与跨群定位）、`attachments/`（本地缓存安全读取）、`contacts/`（联系人范围与防复活身份锁）为稳定底座，继续复用。
  - 旧版 v1 的 `analysis/`、`profiles/`、`context/`、`discovery/`、话术模块与前端无引用旧组件已彻底清理，不再引入重型快照或复杂多轮 Agent 状态机。

## Superpowers

用户要求后续开发使用 [obra/superpowers](https://github.com/obra/superpowers)。本仓库采用项目级技能安装，固定版本及恢复命令见 `docs/DEVELOPMENT_WORKFLOW.md`。

每次开始本项目工作，先读取 `.agents/skills/superpowers-using-superpowers/SKILL.md`，再按任务读取适用技能。若文件缺失，先执行 `bash scripts/install-superpowers.sh`；网络不通时说明实际缺失，不假装技能已加载。

- 审查批注用 `receiving-code-review`，故障排查用 `systematic-debugging`，开发使用 `test-driven-development`，结束前使用 `verification-before-completion`。
- 用户明确要求的范围和权限优先于技能默认动作。本地稳定版（`v1.0.1`）统一收口在 `main`，待推送稳定版本后切新分支推进多用户 `server` 版。

## 云端开发与本地验证

- 编码、修复和自动化测试优先完成并给出可复现的验证命令；前端最低兼容基线为 Node 24.14.1，Python 基线为 3.11 ~ 3.13（推荐 3.12）。
- 区分云端静态/单元测试与 Mac 本机实机验证状态，不编造真实微信或模型接口的通过结论。
