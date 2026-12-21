# 半托头程CRM 业务跟进 Agent 升级与待办健康流转设计方案 (Schema 42)

- **日期**: 2026-12-20
- **适用分支基线**: 在 `dffad79` (`v41.2`) 之上增量演进至 Schema 42

## 1. 背景与核心目标 (Intent & Why)

当前半托头程CRM（`Wechat-Agent`）的客户跟进流转存在两类结构性断层：
1. **静态单次摘要器视野与上下文断裂**：现有 `rolling_engine.py` 中的 L2 模型仅作为单次静态 JSON 摘要器运行——增量拉取时只查 `sent_at > last_analyzed_at`（丢失紧邻前文，导致“好的/可以”等短回复失去语境）、未覆盖商家尚未发言的新拉专群、在多商家大群中会把“我方回复 A 商家”误喂给同群 B/C 商家，且**完全未读取用户在工作台填写的「记结果 / 历史跟进流水（`company_logs` 与已办结待办备注）」**，也没有沉淀结构化的「客户未下单卡点」。
2. **待办生命周期断线或错位**：
   - 仅在“有新微信消息进入”时才触发模型；用户在微信发完方案或点掉 `✓ 完成` 后，若商家一直沉默不回复，系统不会回看该公司，导致有真实需求的客户沉底漏跟。
   - 点击 `明天 / 3天后 / 下周` 修改 `due_date` 后，未到期卡片依然混在今日待办流中，且后续模型刷新还会把人工改期的 `due_date` 覆盖回今天。

**本次改造的核心理念（「放开业务大脑，收紧工程边界」）**：
- **放开 Agent 的语义推理与业务判断空间**：不设机械的 `6h / 48h / 72h` 连环死阈值框架，给 Agent `max_steps = 4` 的多步工具查证能力、完整 `500` 字消息视野与“前文背景 + 本次新增”双段上下文，让它结合客户货量潜力、未下单卡点与对话语境自主安排跟进与复联节奏。
- **收紧状态机与数据隔离边界**：修复大群串味、单公司多张 AI 待办堆叠、点完成后原地复活待办、人工排期被模型冲掉、`empty_delta` 卡死队列以及老客复购批次被误判静默等 6 项底层漏洞。

## 2. 目标、非目标与反目标 (Goals, Non-Goals, Anti-Goals)

### Goals
1. **升级为 4 步有界工具化业务跟进 Agent（`business_agent.py`）**：支持最多 `4` 步 ReAct 推理（最多 3 次历史查证 + 1 次提交），每次默认携带**水位前 12 条 `[前文背景]` + 水位后 `[本次新增]`**，打通跨群历史检索与工作台人工跟进流水（`company_logs` + 已完结待办 `completion_note`）。
2. **结构化「未下单卡点」沉淀与透出**：在 `companies` 表新增 `blocker_type` 与 `blocker_note`（160 字内具体症结，支持人工编辑锁定），在待办卡片、公司档案表格与公司详情顶栏直观展示。
3. **不复活、不堆卡、尊重人工排期的单轨待办流转**：
   - 每家公司同一时刻**最多只保留 1 条 `open` 状态的 `source = 'ai'` 待办**（新 AI 待办自动替代旧 AI 待办，绝不按 `kind` 拆出多张卡堆叠）；
   - 用户在工作台点 `✓ 完成` 后，**禁止 Agent 在无新商家消息的情况下原地重建今日（`due_date <= today`）待办**——只允许转入 `wait_and_review`（`next_review_at > today`）、`price_card_pool` 或 `dormant`，彻底杜绝“刚点掉几秒后又弹出来”；
   - 用户手工改期（`明天 / 3天后 / 下周`）写入排期保护标记：在商家本人发来新消息或到达该排期日前，Agent 更新案情时不覆盖用户设定的未来 `due_date`。
4. **支持老客复购新批次活跃跟进**：`stage = '已下单'` 仅代表历史已出过平台单；当老客发起新一轮询价或存在未下单新意向批次时，`followup_mode` 正常进入 `'active'` 记录本次新批次卡点并跟进，仅在当轮新消息抓到全新 `EU-FH` 单号结案或无未闭环意向时置为 `'dormant'`。
5. **排期待办真正暂离 + 新价卡一键全量推进未转化商家**：默认 4 个行动 Tab 仅展示 `due_date IS NULL OR due_date <= today` 的待办，未来排期收纳进 `已排期 (N)` 开关；提供「价卡更新推进」对未转化商家一键全量生成（或原地刷新）价卡待办，且冷客发价卡全程 0-Token。

### Non-Goals
- **不做复杂的价卡航线/国家自动精细匹配**（短期内价卡更新对未转化商家全量跟进即可）。
- **不在微信客户端内自动代发消息**。

### Anti-Goals
- **严禁点完 `✓ 完成` 后在无新聊天时立刻重新冒出一条今日待办**。
- **严禁多商家公共大群（`multi_merchant_group`）里我方回复 A 商家的消息串入 B 商家上下文或唤醒全群几十家公司**。
- **严禁在群发 200 家新价卡且对方未回时引发全库百级无效 LLM 调用**。
- **严禁在 `await` 调用大模型期间持有 SQLite 写事务锁，或覆盖人工锁定字段、编造假单号**。

## 3. 详细架构与关键漏洞闭环设计 (Detailed Architecture)

### 3.1 数据模型升级 (Schema 42)

1. **`companies` 表新增 7 个列**：
   - `blocker_type TEXT NOT NULL DEFAULT ''`：枚举 `''` | `'price'`（价格不满意）| `'timeliness'`（时效/船期不匹配）| `'waiting_cargo'`（等货好/等箱单）| `'qualification'`（税号/VAT/资质办理中）| `'platform_issue'`（平台政策/建单受阻）| `'awaiting_quote'`（等服务商/内部核价）| `'polite_hold'`（客套回复/暂无出货计划）| `'other'`（其他原因）。
   - `blocker_note TEXT NOT NULL DEFAULT ''`：具体卡点说明（上限 160 字）。人工修改时在 `cargo_locks_json` 写入 `{"blocker": true}`。
   - `followup_mode TEXT NOT NULL DEFAULT 'active'`：`'active'` | `'price_card_pool'` | `'dormant'`。
   - `next_review_at TEXT DEFAULT NULL`：`YYYY-MM-DD` 格式的下次 Agent 沉默复盘日期。
   - `silence_chase_count INTEGER NOT NULL DEFAULT 0`：连续沉默跟进轮次（商家本人新发消息即归零；`>= 3` 作为跨周死循环兜底转入 `price_card_pool`）。
   - `pending_agent_trigger TEXT NOT NULL DEFAULT ''`：待执行的非消息触发源（`''` | `'operator_note'` | `'operator_done'`），统一交由单飞协调器串行消费，避免 HTTP 后台协程与定时同步并发重入同一家公司。
   - `last_operator_event_at TEXT DEFAULT NULL`：最近一次人工流水/待办操作时间戳。
2. **`company_todos` 表新增 1 个列**：
   - `due_snoozed_by_user INTEGER NOT NULL DEFAULT 0`：标记用户是否手工将该待办顺延到了未来日期（`due_date > today`）。只要该标记为 `1` 且商家未发来新消息，Agent 更新待办文案时保留用户的 `due_date` 不被重置回今日。

**Schema 42 迁移回填 (`_migrate_v42_business_agent_and_lifecycle`)**：
- `stage = '暂缓'` 或（`stage = '已下单'` 且无 `open` 待办）的公司初始化 `followup_mode = 'dormant'`；
- 存在未完成非价卡业务待办的公司（含正在跟复购的 `已下单` 公司）初始化 `followup_mode = 'active'`；
- 其余存量无待办的未转化公司统一初始化为 `followup_mode = 'price_card_pool'`。

### 3.2 会话归属、双段上下文与队列防饿死修复

1. **修复专群归属盲区与公共大群串味**：
   - **专群全覆盖**：组装公司关联会话 `all_rooms` 时，除私聊与商家已发言群外，同时纳入 `members` 表中绑定联系人所在且 `scene_type != 'multi_merchant_group'`（排除 `provider_group / internal_group / noise`）的单客对接专群，确保买手刚拉群、商家尚未开口但服务商/我方已发报价的场景不漏收。
   - **公共大群严格隔离**：在 `multi_merchant_group` 中，L1 仅当某已绑定联系人本人发言（或消息明确 `@该联系人昵称` / `reply_to` 指向该联系人消息）时，才将该联系人所属的唯一公司标为 `dirty`；L2 提取 `multi_merchant_group` 消息时，仅保留该商家本人发言、直接 `reply_to` 该商家的回复、或紧跟在该商家发言后 15 分钟内 `@该商家` 的我方/平台回复，**彻底阻断大群内我方回复其他商家导致同群 30 家公司误唤醒与误核销**。
2. **「前文背景 + 本次新增」双段消息窗口**：
   - 增量运行 Agent 时，固定拉取 `sent_at <= last_analyzed_at` 的最近 **12 条消息标记为 `[前文背景（仅供理解语境，勿重复建单）]`**，以及 `sent_at > last_analyzed_at` 的新增消息标记为 **`[本次新增]`**（每条上限 `500` 字）。即使商家本次只回两个字“好的”或“可以”，Agent 也能直接对照上一句报价/锁舱询问做出准确判断。
3. **修复 `empty_delta` 永久占坑饿死队列 + 统一调度排序**：
   - 当某公司 `sent_at > last_analyzed_at` 的新增消息全为系统通知或无意义杂音（`empty_delta`）时，**必须推进 `companies.last_analyzed_at` 至已扫描消息时间戳**，防止该公司永久霸占 `LIMIT 25` 队列头部。
   - 单轮协调器按优先级合并待处理公司队列：① `pending_agent_trigger != ''`（人工刚记结果/操作，最优先响应）➔ ② `last_message_at > last_analyzed_at`（有微信新消息）➔ ③ `followup_mode = 'active' AND 无 open 待办 AND next_review_at <= today`（到期沉默复盘），并由同一单飞锁串行调度，杜绝同一公司并发重入。

### 3.3 4 步有界业务跟进 Agent (`src/wechat_agent/v2/business_agent.py`)

#### 1) 查证工具箱（Step 1..3 按需调用，Step 4 强制 `commit`）
- `search_company_messages(keyword: str = "", before_time: str = "", limit: int = 25)`：跨该公司私聊与有效对接群搜索历史消息（每条保留 `500` 字；对 `multi_merchant_group` 同样执行上述商家隔离过滤）。
- `get_message_context_window(message_id: str, window: int = 10)`：围绕某条历史关键消息展开同会话前后各 `window` 条对话，还原完整报价/承诺上下文。
- `get_company_full_history()`：读取最多 30 条历史备货记录与 25 条历史人工跟进流水/完结待办。

#### 2) 提交决策与状态机硬不变量 (`commit` Action)
- **单公司单活跃 AI 待办不变量**：当 `followup_plan.mode == "todo"` 时，在一个原子写事务内更新或替换该公司现有的 `open` AI 待办（不再因 `kind` 从 `icebreak` 变为 `follow_quote` 而并存两张 AI 待办卡；`source = 'manual'` 人工自建待办独立保留不受影响）。
- **人工改期保护不变量**：若现有 `open` 待办 `due_snoozed_by_user == 1` 且 `due_date > today`，除非本次 `[本次新增]` 中包含**商家本人**发来的新消息（自动解除 `due_snoozed_by_user = 0` 并提升至今日处理），否则保留用户排定的 `due_date`。
- **点完成防原地复活不变量**：当触发源为 `pending_agent_trigger == 'operator_done'`（用户在工作台刚点掉 `✓ 完成` 且无新商家消息）时，落库层强制校验：若模型仍返回 `due_date <= today` 的 `todo`，自动将其转换为 `wait_and_review`（`next_review_at = max(模型建议日期, tomorrow)`），**100% 保证刚点完成的待办绝不会当场弹回今日列表**。
- **老客复购批次兼容**：仅当 `[本次新增]` 中检测到**全新** `EU-FH` 平台单号时，自动新增 `ordered` 批次、将阶段更新为 `已下单` 并核销当前批次售前 AI 待办；若老客（`stage = '已下单'`）在后续聊天中提出新的询价或未下单新意向，保持 `stage = '已下单'` 的同时允许 `followup_mode = 'active'` 正常挂出新批次卡点与跟进待办。
- **证据与人工锁校验**：`detected_company_name`、`shipments`、待办 `evidence_msg_id` 必须存在于该公司可见消息集合中；`EU-FH` 单号只认原文逐字正则；`name_confirmed`、`stage_locked`（除新出 `EU-FH` 单或 `暂缓` 客户主动发来新询盘自动唤醒外）、5 字段备货锁与 `blocker` 人工锁严格受保护。

### 3.4 待办工作台、排期隐藏与「价卡更新全量推进」

1. **排期真正隐藏 + 到期浮出 (`GET /api/v2/todos/feed`)**：
   - 默认（`include_scheduled = false`）4 个 Tab（`待回复 / 紧急`、`报价与核单`、`破冰与价卡`、`全部`）仅统计和展示 `due_date IS NULL OR due_date <= today` 的待办；点 `明天 / 3天后 / 下周` 立即置 `due_snoozed_by_user = 1` 并从今日列表收起。
   - 筛选栏右侧提供 **`已排期 N`** 开关（`include_scheduled = true`），开启后可查看或提前处理未来排期待办；到期当天自动浮回对应 Tab。
2. **卡点展示、编辑与一键「等价卡」**：
   - 待办卡片、公司档案表格、公司详情顶栏展示结构化卡点胶囊（如 `卡点: 价格不满意 · 嫌德国卡航16.5/kg偏高`）；详情页「备货画像与卡点」弹窗支持手工编辑并锁定；待办卡片提供一键 **`等价卡`**（完结当前待办并置 `followup_mode = 'price_card_pool'`、`next_review_at = NULL`）。
3. **「价卡更新推进」（未转化商家全量跟进，0-Token 防风暴 & 零堆卡）**：
   - `GET /api/v2/campaigns/price-card-preview` + `POST /api/v2/campaigns/price-card-push`：
     - 覆盖所有 `stage IN ('新建联', '需求沟通', '报价促单')` 未转化公司；
     - 自动跳过已有活跃业务待办（`reply_inquiry / chase_provider / follow_quote / verify_intent / manual`，含 `已排期`）的公司；
     - 对已有未完成旧 `campaign` 或 `icebreak` 待办的公司原地刷新为最新价卡待办（`due_date = today`、`due_snoozed_by_user = 0`）；
     - 对其余静默/待价卡公司批量生成 1 条附带该公司历史卡点与常走货盘摘要的 `campaign` 待办，保持 `followup_mode = 'price_card_pool'`——后续在微信群发价卡（仅我方发言商家未回）或无备注点完成时，本地 0-Token 自动核销并回归安静，仅在商家回复后切 `active` 唤醒 Agent。
