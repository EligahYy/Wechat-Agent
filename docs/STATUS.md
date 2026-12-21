# 当前状态（半托头程CRM 本地版 `v1.0.1` · Schema 42）

本仓库已完成 **半托头程CRM** 本地版 `v1.0.1`（SQLite `Schema 42`）全部核心业务闭环、买手大群降噪治理与合并前代码审查，可直接推送至 `main` 并在本机 macOS 投入日常头程促单使用：

- **客户公司中心化工作台（`Schema 42`）**：已完成独立 `companies`（`cmp_<12hex>`）、`company_contacts`、`company_shops`、`company_shipments`、`company_todos`、`company_logs`、`company_merge_suggestions` 与 `conversation_watermarks` 迁移；包含 5 字段标准备货画像、未下单结构化卡点（`blocker_type` + `blocker_note`）与跟进模式状态机（`active` / `price_card_pool` / `dormant`）。
- **有效沟通准入与买手大群身份治理**：统一通过 `effective_comm` 排除零发言潜水员与纯好友验证/打招呼噪声；内置平台买手/内部花名工号（`xxx.yyy`、`姓名(xxx.yy)`、`站点咨询`、`邀请码`、`temu...`）与物流服务商 0-Token 硬规则预筛；`>8` 人大群仅推荐含公司名关键词的同群候选，并在公司档案内支持一键改标 `平台 / 服务商 / 非业务`、全部忽略与连续关联。
- **L1 会话路由 + L2 四步业务跟进 Agent**：严格豁免买手选品/SKU/外站参考链接事项，隔离多商家大群无关对话；要求具备明确备货货盘与针对性报价证据才允许推进阶段；每家公司最多保留 1 条未完结 AI 待办，提炼 2~3 条带短标签高信噪比记忆要点，并在后台同步时自动自愈悬空无待办活跃公司。
- **高密度四栏交互与防覆盖保护**：`跟进待办`（`待响应 / 破冰与触达 / 报价攻坚 / 核单与老客 / 全部` + `价卡更新推进`）、`公司档案`（6 列企业表格）、`联系人身份`（跨页签保留筛选状态与 `确认永久移除` 物理抹除）、`设置`（Keychain API 密钥回显/复制/粘贴与自动同步管理）。
- **一键部署与启动闭环**：`scripts/deploy-local.sh` 支持 Python 3.11~3.13 环境初始化、`wx-cli`（`0.7.4+wechat-agent.2`）构建、前端打包、数据库迁移至 `Schema 42` 及已登录微信 `wxid` 自动探测绑定；`scripts/start-local.sh` 在检测到 `frontend/src` 更新时自动重编静态资源。

## 本地验收基线

- 后端测试套件：`.venv/bin/python -m pytest -q` 全量通过。
- 前端单测与构建：`npm --prefix frontend run test:unit -- --run` 全量通过，`npm --prefix frontend run build`（`tsc -b && vite build`）零错误产出 `frontend/dist/`。
- 运行态健康检查：`GET /api/health` 返回 `{"status": "ok", "schema_version": 42}`。
