# 本项目开发约定

## 产品依据（v2 极简促单工作台）

以 `docs/README.md` 指向的当前文档为准，用户后续明确调整优先。

- **当前产品核心**：围绕跨境半托管头程备货的**转化漏斗（6 阶段）、今日必催队列、核心卡点摘要与催单话术草稿**，追求“单机轻量、跑得通、每天用得上”。
- **架构演进原则**：
  - 核心新能力统一在 `src/wechat_agent/v2/` 与 `src/wechat_agent/api/v2_workspace.py` 演进，采用“1 商家 = 1 行 `merchant_cards` + 1 次 LLM 调用”的极简架构，**不再给旧版 `analysis/`（多轮补查/凭证账本）和 `profiles/`（冻结快照/多版本撤销）堆叠新复杂度**。
  - `source/`（微信拉取与导入）、`model/`（配置与 Keychain 凭证）、`messages/`（原文查阅）、`contacts/`（联系人范围与身份）为稳定底座，继续复用。
  - 旧版 `analysis/`、`profiles/`、`context/` 及 8 态资料状态机已标记为废弃（Deprecated），待前端完全切换至 `/api/v2/*` 后直接移除。

## Superpowers

用户要求后续开发使用 [obra/superpowers](https://github.com/obra/superpowers)。本仓库采用项目级技能安装，固定版本及恢复命令见 `docs/DEVELOPMENT_WORKFLOW.md`。

每次开始本项目工作，先读取 `.agents/skills/superpowers-using-superpowers/SKILL.md` 及其 Codex 工具说明，再按任务读取适用技能。若文件缺失，先执行 `bash scripts/install-superpowers.sh`；网络不通时说明实际缺失，不假装技能已加载。

- 设计以已完成的用户讨论为上下文；审查批注用 `receiving-code-review`，修复用 `systematic-debugging`。
- 实施前把当前阶段拆成可执行任务；开发使用 `test-driven-development`，结束前使用 `verification-before-completion`。
- 不修改上游技能正文。工具名称、权限与并发能力以当前会话为准；是否委派遵循当前会话约束。
- 用户明确要求的范围和权限优先于技能默认动作。后续开发和文档更新统一在 `main` 完成。先同步远程，检查后直接提交并快进推送到 `main`。

## 云端开发与本地验证

- 所有编码、修复、计划维护和自动化测试在云端完成，使用 `executing-plans` 逐个任务推进；不把开发工作交给用户 Mac。
- 用户 Mac 只从 `main` pull 项目、安装运行依赖并验证真实微信、模型、附件和系统行为；云端提供可复制的验证命令及明确结果说明。
- 分别记录云端开发状态和本地实机验证状态。缺少 Mac 实测不阻塞可独立测试的后续模块开发，但不能宣称真实接入、质量验收或无人值守已经通过。
- 源端命令、模型 ID 或字段未知时，保留显式配置与未支持状态；用已定义契约及回放测试开发，依据用户提供的验证结果修正，不能编造成功。
- 前端最低兼容基线是 Node 24.14.1；更改依赖锁时，在云端用该版本执行 `npm ci --engine-strict`、前端测试和构建，不能只用云端较新的 Node 判断兼容。
- 不要求用户修改代码排错；收集必要的版本、脱敏报告和错误后，在云端修复，再推送 `main` 供用户 pull 复验。

Superpowers 是开发助手的工作流程，与产品运行时调用模型的链路分开。
