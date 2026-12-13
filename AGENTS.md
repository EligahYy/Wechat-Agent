# 本项目开发约定

## 产品依据（EU Desk v1.0.1）

以 `docs/README.md` 指向的当前文档为准，用户后续明确调整优先。

- **当前产品核心**：围绕跨境电商欧区半托管头程备货的**标准 5 阶段转化模型（`新建联 / 需求沟通 / 报价促单 / 已下单 / 暂缓`）、顶栏双区隔离（`待跟进` 行动收件箱 vs `未转化 · 已下单 · 已暂缓` 三池底盘）、双周期跟进闭环（短期 72h 单次热追单 + 半月价卡波次激活）、同公司多联系人主从协同、EU-FH 备货档案、富媒体原文溯源与隐私硬隔离治理**，追求“单机轻量、信息克制、每天用得上”。
- **架构边界**：
  - 核心业务能力统一在 `src/wechat_agent/v2/`（`campaigns.py`、`company_links.py`、`privacy_purge.py`、`context_loader.py`、`summarizer.py`、`auto_pipeline.py`、`auto_patrol.py`、`shipment_scanner.py`、`follow_up_rules.py`、`direct_comm.py`）与 `src/wechat_agent/api/v2_workspace.py` 演进，采用“1 商家 = 1 行 `merchant_cards` + 结构化 `merchant_todos` / `merchant_demand_entries` / `follow_up_logs` / `campaign_waves` + 1 次增量 LLM 调用”的轻量架构（**Schema 38**）。
  - 数据库、API、AI 提示词与前端全面统一为 5 个标准阶段 `新建联 / 需求沟通 / 报价促单 / 已下单 / 暂缓`，入口层通过 `normalize_stage()` 兼容大模型或历史输入别名。
  - `source/`（只读 `wx-cli` 消息与 `/api/v1/media` 富媒体流拉取、本机微信版本探测与历史导入）、`model/`（配置与 Keychain 凭证）、`messages/`（原文查阅与跨群定位）、`attachments/`（本地缓存安全读取）、`contacts/`（联系人范围与身份锁）为稳定底座，继续复用。
  - 旧版 v1 的 `analysis/`、`profiles/`、`context/`、`discovery/`、话术模块与前端无引用旧组件已彻底清理，不再引入重型快照或复杂多轮 Agent 状态机。

## Superpowers

用户要求后续开发使用 [obra/superpowers](https://github.com/obra/superpowers)。本仓库采用项目级技能安装，固定版本及恢复命令见 `docs/DEVELOPMENT_WORKFLOW.md`。

每次开始本项目工作，先读取 `.agents/skills/superpowers-using-superpowers/SKILL.md`，再按任务读取适用技能。若文件缺失，先执行 `bash scripts/install-superpowers.sh`；网络不通时说明实际缺失，不假装技能已加载。

- 审查批注用 `receiving-code-review`，故障排查用 `systematic-debugging`，开发使用 `test-driven-development`，结束前使用 `verification-before-completion`。
- 用户明确要求的范围和权限优先于技能默认动作。本地稳定版（`v1.0.1`）统一收口在 `main`，待推送稳定版本后切新分支推进多用户 `server` 版。

## 云端开发与本地验证

- 编码、修复和自动化测试优先完成并给出可复现的验证命令；前端最低兼容基线为 Node 24.14.1，Python 基线为 3.12。
- 区分云端静态/单元测试与 Mac 本机实机验证状态，不编造真实微信或模型接口的通过结论。
