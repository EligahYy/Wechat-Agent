# 本项目开发约定

## 产品依据（v2 极简跟进工作台）

以 `docs/README.md` 指向的当前文档为准，用户后续明确调整优先。

- **当前产品核心**：围绕跨境电商欧区半托管头程备货的**转化漏斗（7 阶段）、今日必跟队列、核心卡点摘要与闭环跟进状态管理（排期 + 打卡 + 时间轴）**，追求“单机轻量、跑得通、每天用得上”。
- **架构边界**：
  - 核心业务能力统一在 `src/wechat_agent/v2/` 与 `src/wechat_agent/api/v2_workspace.py` 演进，采用“1 商家 = 1 行 `merchant_cards` + 1 次 LLM 调用 + `follow_up_logs` 跟进流水”的极简架构（Schema 27）。
  - `source/`（微信拉取与导入）、`model/`（配置与 Keychain 凭证）、`messages/`（原文查阅）、`contacts/`（联系人范围与身份）为稳定底座，继续复用。
  - 旧版 v1 的 `analysis/`、`profiles/`、`context/`、`discovery/`、话术生成模块与前端旧档案组件已彻底清理，不再引入重型快照或复杂多轮 Agent 状态机。

## Superpowers

用户要求后续开发使用 [obra/superpowers](https://github.com/obra/superpowers)。本仓库采用项目级技能安装，固定版本及恢复命令见 `docs/DEVELOPMENT_WORKFLOW.md`。

每次开始本项目工作，先读取 `.agents/skills/superpowers-using-superpowers/SKILL.md`，再按任务读取适用技能。若文件缺失，先执行 `bash scripts/install-superpowers.sh`；网络不通时说明实际缺失，不假装技能已加载。

- 审查批注用 `receiving-code-review`，故障排查用 `systematic-debugging`，开发使用 `test-driven-development`，结束前使用 `verification-before-completion`。
- 用户明确要求的范围和权限优先于技能默认动作。后续开发和文档更新统一在 `main` 完成。

## 云端开发与本地验证

- 编码、修复和自动化测试优先完成并给出可复现的验证命令；前端最低兼容基线为 Node 24.14.1，Python 基线为 3.12。
- 区分云端静态/单元测试与 Mac 本机实机验证状态，不编造真实微信或模型接口的通过结论。
