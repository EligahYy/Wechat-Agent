# CRM 架构参考与本项目选型

日期为 2026-12-01，北京时间。本文是源码研究和重建建议，不表示这些产品已在本环境部署验收。

## 调研范围

选择三个不同方向的开源 CRM。Twenty 用于参考现代 CRM 与 Agent 集成，Frappe CRM 用于参考 Python 业务模型和资料补全，EspoCRM 用于参考传统 CRM 的实体、字段与任务管理。检查官方仓库的依赖清单、部署文件和关键实现，不用星标数量代替成熟度评价。

本次读取各仓库默认分支的以下提交。默认分支的新功能不等于稳定发行版承诺，尤其不能据此保证它们的 AI 提取质量或处理速度。

| 仓库 | 检查提交 |
| --- | --- |
| [twentyhq/twenty](https://github.com/twentyhq/twenty) | `41837081546f4f99fbaec89b187998a29c61e804` |
| [frappe/crm](https://github.com/frappe/crm) | `fae1f720d6a18631c1ee2c2aff8c928f274773c1` |
| [frappe/frappe](https://github.com/frappe/frappe) | `44f2079b072a122d5f922f190c4fb52087f7414b` |
| [espocrm/espocrm](https://github.com/espocrm/espocrm) | `1dab7f0ccbb8613bf85d3290e4b3ddc472dfd73a` |

Frappe CRM 与 Framework 的默认分支分别用于阅读。本文没有验证这两个具体提交可组合部署。

## 技术栈比较

| 产品 | 前端 | 后端及资料模型 | 存储与后台工作 | 对本项目的参考价值 |
| --- | --- | --- | --- | --- |
| Twenty | React、TypeScript，monorepo | NestJS、TypeORM、GraphQL，元数据驱动的对象和字段 | PostgreSQL；Redis、BullMQ；server 和 worker 分进程 | 对象与视图解耦、任务生命周期、Agent 身份上下文与执行边界 |
| Frappe CRM | Vue 3、Vite、Frappe UI、Pinia | Python、Frappe；DocType 描述字段、关系和权限 | Frappe 的数据库层与 Redis/RQ 后台任务；常见部署用 MariaDB，Framework 另有 PostgreSQL 等适配 | 与现有 Python 最接近；字段写入策略、资料补全记录、变更审计 |
| EspoCRM | JavaScript SPA，Backbone/Bullbone、模板视图 | PHP、REST API、自有 ORM；JSON 元数据定义实体、字段和关系 | MySQL/MariaDB 或 PostgreSQL；持久 Job、调度和任务运行器 | 资料状态与任务状态分离、字段审计、可扩展的业务实体 |

来源为依赖、部署及模型源码 [T1] [T2] [T3] [F1] [F2] [E1] [E2]。数据库适配器存在不代表任意 CRM 版本都已支持该数据库，部署时仍需按发行版验证。

## Twenty 的可借鉴实现

其 Docker Compose 明确包含 `server`、`worker`、`db`、`redis`。worker 使用同一应用镜像的独立命令运行，Web 请求不承担整个后台任务的生命周期。消息队列服务提供添加、查询在途任务、删除任务和周期调度接口。[T3] [T4]

Agent 是 CRM 运行体系的一部分。创建运行时构造 workspace、调用应用和执行成员的身份上下文，生成独立 `runId`。步进循环具备模型、工具、取消信号、步骤上限、用量记录和停止条件。运行结束结果通过 Redis 保存并通知等待者，订阅错过通知时还会查询已存结果。[T5] [T6] [T7]

适合迁移的思想是“一次业务任务、一组执行尝试、一份可查询结果”。我们应分别持久化这三者，网页关闭、刷新或通知丢失都不能改变任务事实。Agent 只能获得本客户、本快照内允许使用的工具与原文。

Twenty 当前的通用 Agent 步数上限为 300，服务的是更广的 CRM 自动化场景。本项目一次资料提取不采用这个数值，应把正常路径控制在一次提取，只给补证和纠错少量额外调用。[T6]

## Frappe CRM 的可借鉴实现

DocType 把业务对象的字段、关系、权限和控制器联系起来。Framework 的 Document 保存流程包括权限检查、校验和数据库更新；后台任务通过 `enqueue` 提供任务 ID、去重、超时、重试和提交后入队选项。[F2] [F3]

与本项目最接近的是 Domain Enrichment。它从客户网站提取资料，使用规则执行，不是聊天大模型 Agent，因此只借鉴其数据和任务边界，不拿其速度证明我们的模型会变快。[F4]

其关键职责分工已经落实到代码中。

| 模块 | 源码行为 | 本项目对应 |
| --- | --- | --- |
| `pipeline.py` | 提取并返回 `EnrichmentResult` | 模型生成带证据的事实候选，不能直接覆盖资料 |
| `mapper.py` | 按字段映射和写入策略产生 `FieldChange`，不自行保存文档 | 唯一的资料投影与发布入口 |
| `tasks.py` | 统一入队、运行记录和进度；同一记录使用固定 job ID 去重并在事务提交后入队 | 客户级去重、持久任务与独立尝试 ID |
| `CRM Enrichment Run` | 保存结果与来源、字段旧值和新值；具备运行状态 | 整理记录与资料变更记录分开存储并关联 |
| `undo()` | 只撤销仍等于本次写入值的字段，跳过后来被用户修改的字段 | 带版本检查的撤销，人工修改不被迟到结果覆盖 |

来源 [F4] [F5] [F6] [F7]。其中 `Fill if empty`、`Always refresh`、`Override defaults` 是其网站资料写入政策。我们的货量、报价和批次状态有时间与归属要求，不能照搬“永远刷新”；必须结合客户、批次、时间、证据和人工版本判断。

## EspoCRM 的可借鉴实现

EspoCRM 使用 JSON 元数据定义字段类型、关联、审计和界面表现。Opportunity 是独立实体，其金额、业务阶段、关联客户与联系人都有自己的字段，不与后台执行状态混用。[E2]

Job 也是独立实体。源码中的状态为 `Pending → Ready → Running → Success/Failed`，还保存尝试次数、开始和结束时间、目标对象、队列与分组。JobRunner 更新任务结果并记录计划任务日志。[E3] [E4]

这直接对应本项目的问题。“客户资料可用”“最新一次整理失败”“原文有新变化”应当能够同时存在，不能挤进同一个红绿状态或一个 `complete` 布尔值。CRM 的业务阶段同样不能直接替代本项目的沟通标签和备货批次状态。

## 应吸收的设计与选型结论

| 当前问题 | 参考做法 | 本项目落地 |
| --- | --- | --- |
| 重试重复调用、进度丢失 | 固定业务任务身份，执行记录独立 | work 内容身份稳定，attempt 每次唯一；原文修订有处理凭证 |
| 一处格式错误使整体无法更新 | 提取结果与字段写入分开 | 合格事实入库，可独立发布的字段先更新，其余保留原因 |
| 旧资料、失败任务和待更新混淆 | CRM 实体与 Job 分离 | 资料状态、运行状态、覆盖状态分别计算 |
| 人工修改被自动处理覆盖 | 变更日志与条件撤销 | 发布比较人工版本与资料版本，保存 old/new/source |
| Agent 越执行越久 | 有界工具循环、取消和用量记录 | 普通资料直接提取，缺证据才补查；一个调度器掌握重试预算 |
| 字段定义分散导致契约漂移 | DocType / 元数据驱动字段 | 固定版本的字段注册表，统一提示词、校验和前端展示契约 |

建议采用模块化单体，先继续使用 Python、FastAPI、React 和 SQLite WAL。前提是当前仍以单机 Mac、一个本地资料库为主要交付方式。保留技术栈并不意味着保留当前多套 workflow 的叠加方式，整理执行器和发布边界需要重建。

三种可行路线的取舍如下。

| 路线 | 收益 | 代价与适用条件 | 建议 |
| --- | --- | --- | --- |
| 现有技术栈重建整理核心 | 复用微信归档、人工编辑、证据查看和 Mac 交付；可直接回归真实问题 | 要自行实现持久任务、版本和发布契约 | 当前采用 |
| 基于 Twenty/Frappe CRM 二次开发 | 获得成熟的权限、对象管理、多用户视图和 CRM 扩展体系 | 微信本地接入、证据账本、批次识别仍需开发；部署和迁移成本增加 | 若产品目标转为团队共享 CRM，再单独评估 |
| 自建 FastAPI + PostgreSQL + Redis 任务系统 | 延续 Python，同时支持多 worker 与集中数据库 | 增加 Mac 安装、备份、维护负担；单机模型耗时未必改善 | 团队部署或实测数据库争用形成瓶颈后采用 |

不要仅因为其他产品使用 PostgreSQL、NestJS 或 Redis 就替换现有组件。前次 V6 检查发现的跳过失败窗口、重用请求身份、空响应算成功、批次误合并和流式响应误判，均需要业务契约修复，替换数据库不能自动解决。

本轮不引入通用低代码对象编辑器、微服务集群或自治多 Agent。先完成资料整理的持久任务、事实账本、确定性发布和最小补证闭环。完整目标见[重建设计](2026-12-01-profile-agent-design.md)，技术任务见[开发计划](../plans/2026-12-01-profile-agent-rebuild.md)。

## 源码索引

- [T1 Twenty 后端依赖](https://github.com/twentyhq/twenty/blob/41837081546f4f99fbaec89b187998a29c61e804/packages/twenty-server/package.json)
- [T2 Twenty 前端依赖](https://github.com/twentyhq/twenty/blob/41837081546f4f99fbaec89b187998a29c61e804/packages/twenty-front/package.json)
- [T3 Twenty 服务部署](https://github.com/twentyhq/twenty/blob/41837081546f4f99fbaec89b187998a29c61e804/packages/twenty-docker/docker-compose.yml)
- [T4 Twenty 消息队列服务](https://github.com/twentyhq/twenty/blob/41837081546f4f99fbaec89b187998a29c61e804/packages/twenty-server/src/engine/core-modules/message-queue/services/message-queue.service.ts)
- [T5 Twenty Agent 运行入口](https://github.com/twentyhq/twenty/blob/41837081546f4f99fbaec89b187998a29c61e804/packages/twenty-server/src/engine/metadata-modules/ai/ai-agent-execution/services/agent-run.service.ts)
- [T6 Twenty Agent 步进循环](https://github.com/twentyhq/twenty/blob/41837081546f4f99fbaec89b187998a29c61e804/packages/twenty-server/src/engine/metadata-modules/ai/ai-agent-execution/services/agent-step-loop.service.ts)，[步数配置](https://github.com/twentyhq/twenty/blob/41837081546f4f99fbaec89b187998a29c61e804/packages/twenty-server/src/engine/metadata-modules/ai/ai-agent/constants/agent-config.const.ts)
- [T7 Twenty 运行结果通知与查询](https://github.com/twentyhq/twenty/blob/41837081546f4f99fbaec89b187998a29c61e804/packages/twenty-server/src/engine/metadata-modules/ai/ai-agent-execution/services/agent-run-settlement.service.ts)
- [F1 Frappe CRM 前端](https://github.com/frappe/crm/blob/fae1f720d6a18631c1ee2c2aff8c928f274773c1/frontend/package.json)，[CRM Deal 定义](https://github.com/frappe/crm/blob/fae1f720d6a18631c1ee2c2aff8c928f274773c1/crm/fcrm/doctype/crm_deal/crm_deal.json)
- [F2 Frappe Framework 依赖](https://github.com/frappe/frappe/blob/44f2079b072a122d5f922f190c4fb52087f7414b/pyproject.toml)，[Document 保存流程](https://github.com/frappe/frappe/blob/44f2079b072a122d5f922f190c4fb52087f7414b/frappe/model/document.py)
- [F3 Frappe 后台任务](https://github.com/frappe/frappe/blob/44f2079b072a122d5f922f190c4fb52087f7414b/frappe/utils/background_jobs.py)
- [F4 Frappe CRM 资料补全设计](https://github.com/frappe/crm/blob/fae1f720d6a18631c1ee2c2aff8c928f274773c1/crm/domain_enrichment/README.md)，[提取管线](https://github.com/frappe/crm/blob/fae1f720d6a18631c1ee2c2aff8c928f274773c1/crm/domain_enrichment/pipeline.py)
- [F5 Frappe CRM 字段映射](https://github.com/frappe/crm/blob/fae1f720d6a18631c1ee2c2aff8c928f274773c1/crm/domain_enrichment/mapper.py)
- [F6 Frappe CRM 任务与历史](https://github.com/frappe/crm/blob/fae1f720d6a18631c1ee2c2aff8c928f274773c1/crm/domain_enrichment/tasks.py)
- [F7 Frappe CRM 撤销与权限](https://github.com/frappe/crm/blob/fae1f720d6a18631c1ee2c2aff8c928f274773c1/crm/domain_enrichment/doctype/crm_enrichment_run/crm_enrichment_run.py)
- [E1 EspoCRM 环境和 API](https://github.com/espocrm/espocrm/blob/1dab7f0ccbb8613bf85d3290e4b3ddc472dfd73a/README.md)，[前端依赖](https://github.com/espocrm/espocrm/blob/1dab7f0ccbb8613bf85d3290e4b3ddc472dfd73a/package.json)
- [E2 EspoCRM 业务实体元数据](https://github.com/espocrm/espocrm/blob/1dab7f0ccbb8613bf85d3290e4b3ddc472dfd73a/application/Espo/Modules/Crm/Resources/metadata/entityDefs/Opportunity.json)
- [E3 EspoCRM Job 定义](https://github.com/espocrm/espocrm/blob/1dab7f0ccbb8613bf85d3290e4b3ddc472dfd73a/application/Espo/Resources/metadata/entityDefs/Job.json)
- [E4 EspoCRM JobRunner](https://github.com/espocrm/espocrm/blob/1dab7f0ccbb8613bf85d3290e4b3ddc472dfd73a/application/Espo/Core/Job/JobRunner.php)
