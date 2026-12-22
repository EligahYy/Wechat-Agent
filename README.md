# 半托头程CRM (`v1.0.1`)

面向欧区半托管头程备货运营的本地 macOS 桌面微信跟进工作台（Local Edition `v1.0.1`，SQLite `Schema 44`）。通过只读采集本机桌面微信消息，以**客户公司（Company）**为核心聚合跨私聊与多对接群上下文、管理多店铺与多沟通人、跟进 `EU-FH` 备货批次，并由增量会话路由与 4 步受控业务跟进 Agent 自动维护滚动记忆与行动待办；不代发任何外部消息。

## 核心工作台架构（Schema 44）

- **左侧四栏导航（支持一键折叠/展开记忆）**：
  1. **`跟进待办`**：聚焦每日待办清零，按业务动作分为 **`待响应`**、**`破冰与触达`**、**`报价攻坚`**、**`核单与老客`**、**`全部`** 五个场景页签，支持一键完成、记结果、顺延排期、转入`等价卡`池及 **`价卡更新推进`** 0-Token 批量触达。
  2. **`公司档案`**：高密度 6 列企业 CRM 表格（`公司名称 / 跟进阶段 / 主要沟通人 / 店铺·备货 / 常用备货信息 / 最近互动`），支持五态阶段筛选（`新建联 / 需求沟通 / 报价促单 / 已下单 / 暂缓`）、多维检索、新建公司与批量删除防重建。
  3. **`联系人身份`**：快速核对微信联系人身份（`商家 / 服务商 / 平台 / 非业务`），顶部提供 **`仅有效沟通 / 全部含潜水`** 范围切换（跨导航页保持筛选状态，且仅作用于目录视图，不影响后台 Agent 扫描范围）、修改本地防覆盖备注名、归并至目标公司及 **`永久移除`** 物理抹除黑名单。
  4. **`设置`**：管理微信采集源连接状态、AI 模型配置（支持 macOS Keychain 密钥明文切换、一键复制与粘贴）、后台自动同步间隔（默认 60 分钟，下限 5 分钟，手动同步 30 秒防抖）及历史已移除联系人恢复。
- **客户公司详情（`CompanyBentoRoom`）**：
  - 顶部紧凑单带档案头：横向 4 步转化漏斗（`新建联 -> 需求沟通 -> 报价促单 -> 已下单`）+ 独立 `暂缓` 按钮、5 字段标准备货画像（常走国家/仓、偏好渠道、主营货品、常规货量、最新报价基准）、未下单卡点标签及 **2~3 条带标签高信噪比 AI 要点总结**（`【最新动态】/【报价基准】/【跟进重点】`）。
  - 同群身份快捷治理：大群（`>8` 人）自动过滤与公司名无关的买手/路人噪声，顶部待确认建议默认折叠并支持行内一键 **`并入本公司 / 平台 / 服务商 / 非业务`** 与 **`全部忽略`**；`店铺与沟通人` 内提供连续关联微信弹窗、`同群身份核对` 名单、解绑恢复独立档案与待办、以及默认 **`将当前档案并入已有目标公司`** 的合并交互。
  - 右侧只读 **`聊天原文`** 抽屉：聚合公司名下全部沟通人的私聊与对接群消息，支持按来源会话筛选、全文搜索与锚定日历浮层按天跳转。
- **双层 AI 跟进引擎（L1 会话路由 + L2 4 步业务跟进 Agent）**：
  - **0-Token 规则与离线基线**：自动提取 `EU-FH` 平台单号并过滤单号噪声，预筛平台买手/内部工号与货代角色，严格排除买手侧选品/SKU/外站参考链接工作。
  - **L1 增量会话路由**：按会话水位扫描新增私聊与群聊（私聊 0-Token 快速通道不占用群扫描预算），区分 `merchant_chat`、`dedicated_group`、`multi_merchant_group`、`provider_group`、`internal_group` 与 `noise`。
  - **L2 业务跟进 Agent（`business_agent.py`）**：最多 4 步只读工具查证（跨会话历史检索、消息前后窗口展开、完整备货与人工流水读取），严格隔离多商家大群无关消息，要求具备明确备货需求与针对性报价证据才允许推进阶段，按商机状态自动收敛至单一精准待办、`wait_and_review`、`price_card_pool` 或 `dormant`。

## 快速开始（macOS 本机一键部署与启动）

首次在新 Mac 上初始化环境、编译本机 `wx-cli`（`0.7.4+wechat-agent.2`）、构建前端静态资源并迁移本地 SQLite 数据库至 `Schema 44`：

```bash
bash scripts/deploy-local.sh
```

日常使用在已登录桌面微信后一键拉起本地 `wx-cli`（`127.0.0.1:9100`）与工作台服务（`127.0.0.1:8765`）：

```bash
bash scripts/start-local.sh
```

> 硬件与系统前置要求、离线包校验、Keychain 密钥配置及常见故障排查请查阅 **[Mac 一键部署与启动手册](docs/MAC_SETUP.md)**；日常跟进操作流程请查阅 **[运营使用手册](docs/USER_GUIDE.md)**。

## 代码结构

```text
src/wechat_agent/
  api/               FastAPI 路由：v2_companies、v2_workspace、messages、model、settings、operations
  v2/                核心业务层：
                       companies_service.py  公司档案/店铺/备货/待办/合并/同群身份治理与启动自愈
                       rolling_engine.py     0-Token 离线信号基线 + L1 增量会话路由 + Agent 优先级队列
                       business_agent.py     Schema 44 四步受控公司级业务跟进 Agent 与只读查证工具
                       auto_pipeline.py      单飞后台自动同步与 Agent 串行协调器
                       effective_comm.py     有效沟通判定、买手工作豁免与表情/验证语降噪
                       shipment_scanner.py   EU-FH 平台单号提取与渠道标准化
                       privacy_purge.py      联系人物理抹除与永久禁采黑名单
  contacts/          联系人角色 0-Token 硬规则预筛（买手/平台工号/货代/机器人）与批量分类
  messages/          跨会话消息时间线、FTS 全文检索、按日沟通日历与本地媒体预览
  model/             DeepSeek / OpenAI 兼容模型调用、macOS Keychain 凭据存储与连通性检查
  source/            本机 wx-cli 适配器、会话同步租约与历史导入校验
  storage/           SQLite WAL 短连接配置（busy_timeout=15000）与 001..042 版本化迁移
frontend/            React 19 + TypeScript + Vite 工作台前端（WorkspaceOverview / CompanyArchive / CompanyBentoRoom / V2IdentityDirectory）
scripts/             macOS 一键部署（deploy-local.sh / deploy-local.py）、一键启动（start-local.sh）与 wx-cli 构建脚本
docs/                功能说明、运营使用手册、Mac 部署指南、产品与交互设计说明
tests/               后端 pytest 回归测试套件
```

## 本地验证与构建命令

```bash
# 后端全量测试
.venv/bin/python -m pytest -q

# 前端单元测试与生产静态构建
npm --prefix frontend run test:unit -- --run
npm --prefix frontend run build

# 本地环境与数据库自检
.venv/bin/wechat-agent doctor
```

## 文档导航

- [文档总览](docs/README.md)
- [功能说明](docs/FEATURES.md)
- [运营使用手册](docs/USER_GUIDE.md)
- [Mac 一键部署与启动手册](docs/MAC_SETUP.md)
- [产品设计说明](docs/PRODUCT_DESIGN.md)
- [交互与视觉设计](docs/INTERACTION_DESIGN.md)
- [当前状态与验收结果](docs/STATUS.md)
- [开发工作流与技能安装](docs/DEVELOPMENT_WORKFLOW.md)
