# 半托头程CRM 文档总览（本地版 `v1.0.1`）

本目录汇总 **半托头程CRM**（欧区半托管头程备货跟进工作台 · 本地版 `v1.0.1`，SQLite `Schema 42`）的部署指南、日常运营手册与产品技术说明：

- **[功能说明 (`FEATURES.md`)](FEATURES.md)**：系统在微信只读采集、联系人身份与买手大群降噪、公司档案多店铺与 `EU-FH` 备货管理、L1+L2 四步业务跟进 Agent、待价卡更新推进池及后台自动同步上的完整能力清单。
- **[运营使用手册 (`USER_GUIDE.md`)](USER_GUIDE.md)**：面向一线头程运营的日常跟进 SOP，涵盖 `跟进待办` 五大场景页签处理、`价卡更新推进`、`公司档案` 备货画像与同群对接人身份治理、`联系人身份` 筛查及永久移除。
- **[Mac 一键部署与启动手册 (`MAC_SETUP.md`)](MAC_SETUP.md)**：新 Mac 环境前置要求（macOS 14+、Python 3.11~3.13、Node.js 24.14.1+、Rust）、`deploy-local.sh` 一键初始化、`start-local.sh` 日常启动、Keychain 密钥配置及常见故障排查。
- **[产品设计说明 (`PRODUCT_DESIGN.md`)](PRODUCT_DESIGN.md)**：Schema 42 公司中心化领域模型、五阶段转化漏斗与推进门槛、有效沟通准入与买手工作豁免规则、四步业务跟进 Agent 状态机与防骚扰机制。
- **[交互与视觉设计 (`INTERACTION_DESIGN.md`)](INTERACTION_DESIGN.md)**：四栏侧边导航、五场景待办流、6 列企业 CRM 表格、紧凑公司档案详情（`CompanyBentoRoom`）、右侧聊天原文抽屉与锚定日历浮层规范。
- **[当前状态 (`STATUS.md`)](STATUS.md)**：本地版 `v1.0.1`（`Schema 42`）模块就绪状态与自动化验收基线。
- **[开发工作流 (`DEVELOPMENT_WORKFLOW.md`)](DEVELOPMENT_WORKFLOW.md)**：仓库分支协作、测试驱动开发与合并前验证流程。
