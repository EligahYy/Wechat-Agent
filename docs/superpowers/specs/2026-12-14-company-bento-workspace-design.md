# 公司维度全量上下文 AI 跟进与方案 A Bento 工作台设计规范

**日期**：2026-12-14
**基线版本**：EU Desk `v1.0.1`（Commit `30a96fd`，SQLite `SCHEMA_VERSION = 38` -> 升级至 `SCHEMA_VERSION = 39`）

## 1. 背景与设计意图（Intent & Why）

在 `30a96fd`（Schema 38）基线中，EU Desk 的跟进实体绑死在单个微信联系人（`contact_id`）上，且依赖 `direct_comm`（仅限私聊、`<=15` 人小群关键词或 `@我`）做准入过滤，存在两大根本瓶颈：
1. **视野盲区**：买手拉的平台大群、未 `@我` 的群内商家真实备货讨论被 `direct_comm` 硬性丢弃，丢失促单机会。
2. **实体粒度过碎且缺乏店铺资产沉淀**：一家跨境卖家的老板、运营、物流单证分散在不同微信号甚至多个群聊中，`contact_id` 粒度导致备货记录、待办和店铺信息无法在统一的**客户公司**维度汇聚。

同时，吸收此前实验迭代的教训，本次重构确立三条核心纪律：
- **彻底解耦「微信会话（信息通道）」与「客户公司（业务主体）」**：群聊绝不能直接生成公司，杜绝头程服务商报价群、平台内部项目群污染客户库。
- **独立不可变的唯一 `company_id` + 极简附属关系**：每家公司拥有独立唯一 ID（`cmp_<12hex>`），不与任何 `contact_id` 拼接耦合；公司下联系人**不设职务/角色标签**，仅需指定一个 **主要物流沟通人（`primary_contact_id`）**；`店铺主体ID` 拍平为店铺的选填文本属性，不拆三级实体。
- **方案 A 二级全宽 Bento 卡片交互**：彻底放弃在 `1440px` 笔记本屏上“左窄列表 + 右窄详情”的拥挤常驻分栏，拆分为 **第一层「全局总览页（今日待办流 / 公司卡片库）」** 与 **第二层「全宽公司主页（左 65% 业务推进卡 + 右 35% 档案资产 Bento 小卡）」**，配非阻塞单栏紧凑聊天原文抽屉。

## 2. 目标、非目标与反目标（Goals, Non-Goals & Anti-Goals）

### Goals（第一版核心目标）
1. **平滑种子建档与合并（方案 1）**：每个确认的真实商家默认拥有一条独立 `company_id` 档案（未获知正式公司名前使用微信备注/昵称，绝不拆“公司池 vs 待归属散客池”两个割裂列表），随跟进深入逐步改名或合并为多人多店公司。
2. **全量消息 L1->L2 滚动记忆上下文引擎**：废除 `direct_comm` 门槛；L1 按水位线增量扫描所有私聊与群聊（严格区分买方货主与卖方服务商/平台同事），L2 维护每家公司 `<= 400` 字结构化 `rolling_memory`，输出公司名建议、备货演进与 AI 智能待办闭环。
3. **四大业务管理闭环**：
   - 管理公司下联系人（增删绑定 + 指定唯一 **主要物流沟通人**，无公司内职务字段）；
   - 管理公司下店铺（手工增删改 `shop_id / shop_name / 选填 merchant_entity_id / route_note`）；
   - 管理公司下备货记录（AI 提炼 + 手工增改核销，支持可选关联名下 `shop_id`）；
   - AI 智能推荐待办（附带一句话推荐依据 + 原文消息定位，并在检测到我方已回或客户已下单时自动消解过时 AI 待办）。
4. **方案 A 二级全宽 Bento 交互**：全局总览（待办流 + 公司卡片库）与全宽公司主页双层联动，全站公司/联系人选择一律采用可搜索输入框（`Combobox`）。

### Non-Goals（第一版明确不做）
- 不包含 Excel / CSV 平台发货单台账导入与自动认领空壳公司逻辑（聚焦把微信全量 AI 提取 + 手工增改打磨扎实）。
- 不设计公司内部员工的“职务/身份标签”管理。
- 不自动代发微信消息（严格只读本地 `wx-cli` 数据源）。

### Anti-Goals（绝对禁止的反模式）
- **严禁把群聊本身建成公司**，或用群聊名称直接覆盖 `company_name`。
- **严禁 AI 静默篡改人工展示的公司名称**：AI 识别出的公司名只能写入 `ai_suggested_name` 供人工一键 `[采纳]`。
- **严禁已删除的公司在下次同步时“死灰复燃”**：删除公司时必须同步提供联系人角色锁定（如改标为 `服务商 / 非业务`）及无关群 `excluded = 1` 屏蔽。
- **严禁在聊天原文抽屉中常驻展开 280px 宽大日历挤压文字**，或渲染超过 10 项的原生 `<select>` 长下拉菜单。

## 3. 架构方案对比与选型（Approaches）

### 技术引擎对比
1. **路线 A（已选）：L1 全量会话增量路由 + L2 公司滚动记忆账本（Rolling Memory）双层架构**
   - L1 负责按会话水位线扫描全量新消息、过滤服务商/内部群噪音并将买方卖家发言投递到对应 `company_id`；L2 以 `[公司滚动记忆 + 当前未完结批次/待办 + 新增对话 Delta]` 单次结构化推理更新公司状态。兼顾零视野盲区、跨群上下文贯通与极低 Token 消耗。
2. **路线 B（弃用）：单会话滑窗直接提取**
   - 跨私聊与对接群失忆，同一客户在多会话发言会产生冲突待办与重复备货记录，大群重复重读历史消息浪费 Token。
3. **路线 C（弃用）：Agent 多轮 Tool-Calling 查库**
   - 后台批量巡检数百会话时延迟与调用次数翻 3~5 倍，轻量模型多轮工具调用稳定性不足。

### 前端交互布局对比
1. **交互方案 A（已选）：全局总览页（今日待办流 / 公司卡片库） -> 下钻全宽公司主页（65% / 35% Bento 模块卡片网格）**
   - 广度浏览与深度跟进各自独享 `1200px+` 全宽画布；公司主页右侧 Bento 小卡直观呈现 AI 记忆备注、名下店铺与微信沟通人，左侧宽幅承载待办与备货表，顶栏支持 `上一家 / 下一家待跟进` 秒切与单栏紧凑聊天原文对照。
2. **交互方案 B（弃用）：五阶段看板墙 + 滑出浮层**
   - 单阶段超过 50 家公司时纵向检索效率低。
3. **交互方案 C（融合其单栏原文优点）：固定三列驾驶舱**
   - 常驻三列会压缩中间备货表宽度；方案 A 在打开“原文对照”抽屉（宽屏下可停靠）时自然获得同屏对照能力。

## 4. Schema 39 数据模型（`038_company_bento_workspace.sql`）

保留现有 Schema 38 旧表以确保历史迁移与底层存储测试平滑兼容，新增 8 张核心公司域表并自动从 Schema 38 无损回填已有商家数据：

1. **`companies`**
   - `account_id TEXT NOT NULL`, `company_id TEXT NOT NULL`（格式：`cmp_` + 12 位随机十六进制字符，独立唯一主键）
   - `company_name TEXT NOT NULL`, `name_confirmed INTEGER NOT NULL DEFAULT 0`
   - `ai_suggested_name TEXT NOT NULL DEFAULT ''`, `name_evidence_msg_id TEXT DEFAULT NULL`
   - `primary_contact_id TEXT DEFAULT NULL`（**主要物流沟通人**）
   - `stage TEXT NOT NULL DEFAULT '新建联' CHECK(stage IN ('新建联', '需求沟通', '报价促单', '已下单', '暂缓'))`
   - `stage_locked INTEGER NOT NULL DEFAULT 0`
   - `rolling_memory TEXT NOT NULL DEFAULT ''`（L2 滚动记忆摘要，上限 400 字）
   - `manual_note TEXT NOT NULL DEFAULT ''`
   - `last_message_at TEXT DEFAULT NULL`, `last_analyzed_at TEXT DEFAULT NULL`
   - `created_at TEXT NOT NULL`, `updated_at TEXT NOT NULL`
   - `PRIMARY KEY (account_id, company_id)`

2. **`company_contacts`**（无职务字段）
   - `account_id TEXT NOT NULL`, `contact_id TEXT NOT NULL`, `company_id TEXT NOT NULL`, `created_at TEXT NOT NULL`
   - `PRIMARY KEY (account_id, contact_id)`，`FOREIGN KEY (account_id, company_id) REFERENCES companies(account_id, company_id) ON DELETE CASCADE`

3. **`company_shops`**（主体 ID 拍平为选填字段）
   - `account_id TEXT NOT NULL`, `shop_id TEXT NOT NULL`, `company_id TEXT NOT NULL`
   - `shop_name TEXT NOT NULL DEFAULT ''`
   - `merchant_entity_id TEXT NOT NULL DEFAULT ''`
   - `route_note TEXT NOT NULL DEFAULT ''`
   - `created_at TEXT NOT NULL`
   - `PRIMARY KEY (account_id, shop_id)`，`FOREIGN KEY (account_id, company_id) REFERENCES companies(account_id, company_id) ON DELETE CASCADE`

4. **`company_shipments`**（备货记录）
   - `shipment_id TEXT PRIMARY KEY`, `account_id TEXT NOT NULL`, `company_id TEXT NOT NULL`
   - `shop_id TEXT NOT NULL DEFAULT ''`（可选关联名下 `shop_id`）
   - `event_date TEXT NOT NULL`（`YYYY-MM-DD`）
   - `status TEXT NOT NULL DEFAULT 'intent' CHECK(status IN ('intent', 'ordered', 'external', 'cancelled'))`
   - `order_no TEXT NOT NULL DEFAULT ''`（如 `EU-FH...`）
   - `channel TEXT NOT NULL DEFAULT '' CHECK(channel IN ('', '海运', '班列', '卡航', '空派'))`
   - `cargo_summary TEXT NOT NULL DEFAULT ''`
   - `target_warehouse TEXT NOT NULL DEFAULT ''`
   - `quote_note TEXT NOT NULL DEFAULT ''`
   - `evidence_msg_ids TEXT NOT NULL DEFAULT '[]'`
   - `source TEXT NOT NULL DEFAULT 'manual' CHECK(source IN ('ai', 'manual'))`
   - `dedupe_key TEXT NOT NULL`
   - `field_locks_json TEXT NOT NULL DEFAULT '{}'`
   - `created_at TEXT NOT NULL`, `updated_at TEXT NOT NULL`
   - `UNIQUE(account_id, company_id, dedupe_key)`

5. **`company_todos`**（AI 智能推荐待办 + 人工待办）
   - `todo_id TEXT PRIMARY KEY`, `account_id TEXT NOT NULL`, `company_id TEXT NOT NULL`
   - `contact_id TEXT DEFAULT NULL`（触发该待办的具体发言人）
   - `kind TEXT NOT NULL DEFAULT 'manual' CHECK(kind IN ('icebreak', 'reply_inquiry', 'chase_provider', 'follow_quote', 'verify_intent', 'campaign', 'manual'))`
   - `title TEXT NOT NULL`
   - `reason TEXT NOT NULL DEFAULT ''`（AI 推荐理由）
   - `due_date TEXT DEFAULT NULL`
   - `status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open', 'done', 'dismissed'))`
   - `source TEXT NOT NULL DEFAULT 'manual' CHECK(source IN ('ai', 'manual'))`
   - `evidence_msg_id TEXT DEFAULT NULL`
   - `completion_note TEXT NOT NULL DEFAULT ''`
   - `dedupe_key TEXT DEFAULT NULL`
   - `created_at TEXT NOT NULL`, `updated_at TEXT NOT NULL`, `completed_at TEXT DEFAULT NULL`

6. **`company_logs`**（公司级跟进与合并流水）
   - `id INTEGER PRIMARY KEY AUTOINCREMENT`, `account_id TEXT NOT NULL`, `company_id TEXT NOT NULL`, `contact_id TEXT DEFAULT NULL`
   - `action_type TEXT NOT NULL CHECK(action_type IN ('check_in', 'stage_change', 'note', 'merge'))`
   - `stage_before TEXT NOT NULL DEFAULT ''`, `stage_after TEXT NOT NULL DEFAULT ''`
   - `note TEXT NOT NULL DEFAULT ''`, `next_follow_up_at TEXT DEFAULT NULL`, `created_at TEXT NOT NULL`

7. **`conversation_watermarks`**（L1 全量会话增量水位）
   - `account_id TEXT NOT NULL`, `conversation_id TEXT NOT NULL`
   - `scene_type TEXT NOT NULL DEFAULT 'unknown' CHECK(scene_type IN ('unknown', 'merchant_chat', 'dedicated_group', 'multi_merchant_group', 'provider_group', 'internal_group', 'noise'))`
   - `scene_locked INTEGER NOT NULL DEFAULT 0`, `excluded INTEGER NOT NULL DEFAULT 0`
   - `last_scanned_msg_id TEXT DEFAULT NULL`, `last_scanned_at TEXT DEFAULT NULL`
   - `topic_hint TEXT NOT NULL DEFAULT ''`, `updated_at TEXT NOT NULL`
   - `PRIMARY KEY (account_id, conversation_id)`

8. **`company_merge_suggestions`**（同群对接人轻量合并提示）
   - `account_id TEXT NOT NULL`, `company_id TEXT NOT NULL`, `candidate_contact_id TEXT NOT NULL`
   - `shared_conversation_id TEXT NOT NULL DEFAULT ''`
   - `status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'accepted', 'dismissed'))`
   - `created_at TEXT NOT NULL`
   - `PRIMARY KEY (account_id, company_id, candidate_contact_id)`

## 5. L1 -> L2 全量消息上下文引擎详细设计（`rolling_engine.py`）

1. **预处理与噪音剥离**：
   - 跳过 `kind IN ('system', 'revoke')`、0 消息 `metadata_candidate` 合成私聊房、`excluded = 1` 的屏蔽群。
   - 对单会话增量消息超过 45 条的刷屏群按时间顺序分批扫描，更新 `last_scanned_msg_id` 水位线，永不重复消费历史消息。
2. **L1 会话增量路由与供需方向防误建**：
   - **私聊快通道（零额外 L1 Token）**：若私聊对端已绑定某 `company_id`，直接标记该公司为 `dirty` 进入 L2；若对端已 `role_locked = 1` 且角色为 `provider / platform / unknown`，直接推进水位跳过。
   - **群聊与未知私聊 AI 路由**：L1 Prompt 输出 `{ scene_type, topic_hint, demand_merchants: [{ sender_id, evidence_msg_id, confidence, reason }], supply_or_internal_ids: [...] }`。
   - **严格铁律**：
     - 仅当发言人明确处于**买方货主侧**（询问头程运价/渠道、提供自身货盘尺寸箱数、发出自家 `EU-FH` 建单需求）且未被锁定为非商家角色时，才允许路由到商家侧；发布运价表、播报清关/尾程轨迹的货代或平台同事一律归入 `supply_or_internal_ids`。
     - 在 `dedicated_group`（单客户专属对接群）中，若群内已有成员归属某 `company_id`，新识别出的另一位未归属买方发言人写入 `company_merge_suggestions`（不直接裂变第二张公司卡）；否则以该发言人的 `custom_remark || remark || nickname` 自动建一条种子 `Company`（`cmp_<12hex>`），设置其为 `primary_contact_id`。
3. **L2 公司滚动记忆更新（`State + Delta -> Diff`）**：
   - 输入：`company_name`、当前 `stage`、现有 `rolling_memory`（`<=400` 字）、已绑 `shops`、近 15 条活跃 `shipments`、当前 `open` 状态的 `todos`，以及名下所有联系人在私聊与群聊中的**新增消息 Delta**（附带发言人身份：`商家:姓名` / `我方` / `服务商` / `平台同事`）。
   - 输出并落库：
     - 更新 `rolling_memory`（强制截断控制在 400 字内的高密度业务画像）；
     - 若未锁定阶段则更新 `stage`（一旦存在 `status='ordered'` 批次且未锁定，阶段至少升至 `已下单`）；
     - 若 `name_confirmed == 0` 且对话中自报了明确企业名，更新 `ai_suggested_name` + `name_evidence_msg_id`；
     - `shipments` 增量合并：按 `order_no`（如 `EU-FH...`）或 `dedupe_key` 幂等更新，尊重 `field_locks_json`；当新出现 `EU-FH` 单号且公司存在唯一未核实 `intent` 批次时自动将其升级为 `ordered`；
     - `todos` 智能闭环：按 `(company_id, kind)` 去重合并新推荐待办（写入 `title`、`reason`、`due_date`、`evidence_msg_id`），同时将 AI 判定已回复/已下单闭环的旧 AI 待办置为 `done`（人工创建的 `source='manual'` 待办永不被 AI 自动关闭）。

## 6. API 与多联系人消息时间线契约

1. **多联系人聚合消息浏览（复用 `MessageBrowser`）**：
   - 在 `src/wechat_agent/messages/queries.py`、`calendar.py`、`api/messages.py` 中原生支持虚拟标识 `contact_id = "company:<company_id>"`：自动聚合该公司 `company_contacts` 名下所有联系人的真实私聊与曾发言群聊（支持 `conversation_id` 单会话过滤、关键词搜索、按天日历圆点及 `focus_id` 原文定位跳转；0 联系人新建公司返回空列表不报 404）。
2. **公司域 REST API（`src/wechat_agent/api/v2_companies.py`）**：
   - `GET /api/v2/todos/feed`：返回按紧急度排序的全局待办卡片流（含公司阶段、主沟通人、AI 推荐理由、触发消息原文摘录 `evidence_snippet`）。
   - `GET /api/v2/companies` / `POST /api/v2/companies`：公司卡片库列表（含 `funnel_counts`、`open_todo_count`、主沟通人、店铺数、备货统计、记忆摘要）与手动新建公司。
   - `GET /api/v2/companies/{company_id}`：单次请求返回完整 Company Room Bento 数据包（`company`, `contacts`, `merge_suggestions`, `shops`, `shipments`, `todos`, `logs`）。
   - `PATCH /api/v2/companies/{company_id}`：改名/确认名称、采纳或忽略 `ai_suggested_name`、改阶段、改备注/记忆、切换 `primary_contact_id`。
   - `POST /api/v2/companies/{company_id}/merge`：将 `source_company_id` 原子合并入当前公司。
   - `DELETE /api/v2/companies/{company_id}` & `POST /api/v2/companies/batch-delete`：删除公司并同步锁定联系人角色（防复活）。
   - 子资源增删改：`/contacts`、`/contact-candidates`、`/merge-suggestions/{contact_id}/resolve`、`/shops`、`/shipments`、`/todos`、`/refresh`（单公司手动触发 L2 刷新）以及 `PATCH /api/v2/company-todos/{todo_id}`。

## 7. 方案 A 前端交互规范

1. **极简 3 项一级侧边栏**：`客户工作台`、`微信名录`、`设置`。
2. **第一层：`WorkspaceOverviewPage`（全宽 `1200px+` 全局总览）**
   - 顶部切换器：**`今日待办流 (N)`** | **`公司卡片库 (M)`** + 全局搜索框 + `+ 新建公司`。
   - **今日待办流**：按 `需立即回复 / 报价与催单 / 备货意向核单 / 新客破冰与计划` 分组展示宽幅行动卡；卡内直显 `公司名 + 阶段`、`待办标题 + AI 推荐理由`、`原话摘录`；支持点 `[看上下文]` 直接在右侧滑出单栏聊天原文抽屉，点 `[完成] [明天/3天后/下周/忽略]` 原地消化，或点公司名进入公司主页。
   - **公司卡片库**：5 阶段漏斗筛选胶囊 + 批量多选删除；响应式网格展示清爽公司概览卡（公司名与 AI 建议名提示、阶段、主沟通人 + 店铺数 + 备货批次数、最近动态/记忆摘要）。
3. **第二层：`CompanyBentoRoom`（全宽 `1200px+` 双栏 Bento 公司主页）**
   - **顶栏**：`← 返回总览` + `上一家 / 下一家待跟进` 快捷步进 + 可直改公司名 + `AI识别名: XXX [原文] [采纳] [×]` 轻量胶囊 + `5阶段胶囊切换` + `[AI刷新] [合并公司] [删除] [💬 聊天原文]`。
   - **左主栏（65%）**：
     - **【AI 智能待办 & 跟进推进卡】**：待办列表（含推荐理由、原文定位、完成记结果、快捷改期、忽略）+ 一行新建待办 + 最近跟进流水。
     - **【备货记录卡片】**：顶部店铺筛选胶囊（`全部 / 各店铺`）+ `+ 新增备货`，宽幅表格展示日期、状态、店铺、货量品名、渠道/目的仓、`EU-FH` 单号/报价备注与原文跳转，支持行内快捷编辑。
   - **右副栏（35%）**：
     - **【AI 货盘记忆 & 备注卡】**：展示 `rolling_memory` 画像与可编辑 `manual_note`。
     - **【名下店铺卡】**：展示 `店铺ID · 店铺名 · 主体ID(如有) · 备注`，支持内联新增/编辑/删除。
     - **【微信沟通人卡】**：展示名下联系人，星标突出 **主要物流沟通人**（一键复制微信号、一键切换主沟通人、解绑），若有 `merge_suggestions` 在卡内顶部给出轻量一键并入条，右上角 `+ 关联` 支持搜索添加微信联系人。
4. **单栏紧凑聊天原文抽屉（`CompanyChatDrawer` + `MessageBrowser(compact=true)`）**：
   - 默认折叠日历为 `选择日期` 按钮，顶部胶囊切换该公司关联的各私聊与群会话，支持证据消息精准高亮定位，绝不挤压主页面卡片。
