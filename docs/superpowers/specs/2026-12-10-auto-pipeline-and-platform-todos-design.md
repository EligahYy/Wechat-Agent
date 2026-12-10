# 自动同步运转、零窗口漏跟待办规则与状态栏适配设计说明

## 1. 背景与目标（Intent & Why）

在 `EU-FH` 发货批次与方案 A 改造上线验证后，实际使用中暴露出四个影响「自动生成待办 → 人工确认跟进」核心体验的问题：

1. **三方群视野缺失与待办职责越界**：`load_merchant_context` 默认过滤了群内 `服务商 (provider)` 与 `平台同事 (platform)` 的回复，导致商家在群里问价、服务商 3 分钟后已报出英/德 DDP 价格（如商家 `聚.`），AI 仍误判无人回复并生成「提供报价」待办；同时代码对所有新识别的 `备货意向` 无脑即时强绑「核实平台未下单」待办，且未确认的 `suggested` 待办只增不减。作为**平台负责欧区半托管头程备货的产品**，用户只关心**与平台相关的未闭环线索**，不关心商家与服务商的日常报价、订舱留位及履约对接细节。
2. **人为时间截断窗容易造成漏跟死角**：若引入 14 天活跃截断、7 天新鲜度丢弃或 4 小时群回复截断，一旦跨周末/休假未开电脑、服务商隔夜次日早上报价、或促单期商家沉默超两周，就会出现未闭环线索被静默丢弃、商家永久漏跟的漏洞。最干净且零漏人的做法是：**不设任何天数/小时截断丢弃窗，只筛掉 0 消息/群内 0 发言的无效对象，其余有消息商家全覆盖并按消息水线增量自动建立待办**。
3. **手动逐个点「AI 刷新」违背自动运转目标，且顶栏状态栏未与待办生命周期对齐**：旧版顶栏 `待处理` Tab 把「已确认待办」「AI 建议待办」「群聊最后一句是商家发言」「询价沉默天数猜测」全混在一个桶里（导致 32 人刷屏）；待办规则收口后，顶栏状态栏应纯粹与**待办生命周期**（`待确认 → 待跟进 / 已排期 → 全部活跃 / 暂缓与无效`）绑定。
4. **备注区遗留冗余字段**：上方已有结构化 `EU-FH` 发货批次台账，底部人工备注下的「补充关联单号」自由文本框已无存在必要。

### 目标（Goals）
- **零截断窗口 · 只筛 0 消息**：
  - 群内 0 发言潜水成员、0 消息空联系人 **0 模型额度直接跳过**（保留 `role_classified_at IS NULL`，未来一旦开口自动识别）；
  - 新加私聊好友（纯工作微信环境，非机器人/非明显货代名，且尚无长业务对话，如刚通过好友验证或打招呼）**0 模型额度直接归为 `merchant` + `待破冰`** 并自动生成破冰建议待办；
  - 其余所有有消息的联系人与存量商家**全覆盖、不设天数丢弃窗**：存量有消息商家通过 `analysis_version` 在后台一次性升级重刷完，日常仅在有新消息（水线推进）时增量调用大模型，无新消息时天然 0 Token 消耗且绝不漏人。
- **三方专群完整视野 + 平台侧自动建待办与动态收敛**：
  - **单商家专属三方群**（群内仅 1 位 `merchant`）不设时间窗截断，完整带入 `服务商` 与 `平台同事` 的全部回复（含跨夜次日回复）；仅在多商家共用大群（≥ 2 位 `merchant`）中按引用回复或目标商家发言段隔离串台；
  - 凡未闭环的平台侧线索（私聊未回、群内询问平台政策/补贴/下单异常未解、嫌平台贵/慢有外流风险、群内 `@我方` 未回）一律自动生成 `suggested` 待办；服务商日常答疑、已回复报价及发货后清关/查验/付款细节绝不入待办；
  - 新识别的 `备货意向`（未出 `EU-FH` 单）先静默记入备货档案 `平台未下单 · 待核实`，满 **48 小时** 仍未出单再由 0-Token 巡检自动建立 `verify_intent:*` 待办；三方群商家问头程价格/渠道满 **6 小时** 无服务商/我方/平台同事接话自动建立 `provider_timeout:*` 催办，后续有人补回后自动撤回未确认催办；
  - 新扫入 `EU-FH` 单号时，若该商家当前**恰好只有 1 条**未核销 `unverified_intent`（且意向日期 ≤ 出单日期），自动核销为 `converted` 并撤回未确认的核实待办；
  - AI 重刷时自动清理已被解答的旧 `ai|*` 未确认 `suggested` 待办（人工 `open / done / dismissed` 状态严格保留，已忽略消息不复活）。
- **顶栏状态栏 Tab 适配待办生命周期（5 态 Tab）**：
  - 废除旧版靠“群聊最后谁发言 / 沉默天数”猜测塞队列的逻辑，顶栏重构为 **`待确认` / `待跟进` / `已排期` / `全部活跃` / `暂缓与无效`** 五个清晰状态桶。
- **启动 + 每 60 分钟后台静默自动运转 & 备注区瘦身**：
  - 打开工作台自动触发增量同步与消化（最小间隔 5 分钟）+ 后台每 **60 分钟** 定时运转，微信离线静默跳过不弹窗；前端移除「补充关联单号」输入框。

### 非目标与反目标（Non-Goals & Anti-Goals）
- **Non-Goal**：不删除数据库 `merchant_cards.tracking_numbers` 物理列（保留列兼容旧表，仅移除前端输入框）。
- **Anti-Goal 1（严禁因天数窗口丢弃未闭环商家）**：严禁对有消息的联系人、未解决诉求或未核销的 `平台未下单` 设置 7 天/14 天过期丢弃逻辑。
- **Anti-Goal 2（严禁群潜水员消耗额度 & 严禁服务商日常答疑入待办）**：0 发言群成员绝不调大模型；服务商已回复报价或发货后清关/查验/付款绝不生成待办。
- **Anti-Goal 3（严禁后台自动任务弹窗打扰）**：后台定时同步遇到微信离线/未解锁时静默记录状态，绝不弹报错 Toast。

## 2. 技术方案对比与选型（Approaches）

### 方案 A：纯前端定时器驱动（React `setInterval` 轮询触发 `operations` 与 `sync-digest`）
- **取舍**：实现集中在前端，但用户切换到「设置」页或最小化/刷新页面时会中断多步流水线，且无新消息时的 48h/6h 超时巡检无法在后台稳定准点运行。

### 方案 B（选定）：后端常驻单飞自动调度器（`AutoPipelineCoordinator`）+ 前端启动唤醒与静默状态订阅
- **做法**：在 FastAPI 生命周期内挂载单飞协调器 `AutoPipelineCoordinator`（`services.auto_run=True` 时启动 60 分钟后台循环；测试环境 `auto_run=False` 不启后台循环保证测试确定性），暴露幂等的 `POST /api/v2/pipeline/auto-tick` 与 `GET /api/v2/pipeline/auto-status`。
- **选定理由**：后端单飞锁天然避免手动同步与定时同步冲突；0-Token 超时巡检每 60 分钟稳定执行；前端监听 `completed_seq` 即可无感刷新。

## 3. 核心设计细则

### 3.1 Schema 32 迁移（规则版本破壳）
- 新增 `031_analysis_version_and_auto_pipeline.sql`，`SCHEMA_VERSION` 升至 `32`：
  - `ALTER TABLE merchant_cards ADD COLUMN analysis_version INTEGER NOT NULL DEFAULT 0;`
- `summarizer.py` 定义 `CURRENT_ANALYSIS_VERSION = 2`。存量有消息的旧卡片因 `analysis_version = 0 < 2` 会在后台自动按新规则重刷一次（清掉旧版噪音建议待办与旧清关卡点），升至 `2` 后仅当 `last_message_id` 推进时才增量调用模型。

### 3.2 三方群完整视野与私聊/群聊信号拆分（`context_loader.py`）
- **单商家专群全量放行 vs 多商家混群防串台**：
  - 预先统计每个群聊内 `role == 'merchant'` 的成员数 `merchant_count_by_room`；
  - 若该群 `merchant_count <= 1`（一客一专群）：群内所有 `is_self`、`sender_role == 'provider'`（标注为 `"服务商"`）、`sender_role == 'platform'`（标注为 `"平台同事"`）的非机器人消息**全量保留**，不受时间窗限制，隔夜次日早上服务商的报价也 100% 进入上下文；
  - 若该群 `merchant_count >= 2`（多商家大群）：仅当引用回复目标商家（`replied_to_target`）或紧跟在目标商家发言之后、下一位其他商家发言之前（`not other_merchant_spoke`）时保留回复，防止跨商家串台。
- **区分私聊未回与群聊发言**：
  - `MerchantSignal` 增加 `private_awaiting_reply: bool = False`（仅当该商家在**私聊**中的最后一条实质消息来自商家本人且我方尚未回复时为 `True`）。
  - 群聊中 `self / provider / platform` 的后续发言均消除 `awaiting_reply`。

### 3.3 只筛 0 消息的新客自动入列（`classifier.py` & `auto_patrol.py`）
- **新私聊好友 0-Token 直入「待破冰」**（`admit_private_contacts`）：
  - 扫描 `role = 'unknown' AND role_locked = 0 AND is_self = 0 AND identity_state = 'active'` 且未被 `business_scope_overrides` 手动排除的联系人；
  - 若存在 `conversations.kind = 'private'` 会话，名称未命中机器人规则（`is_bot_name`）及明显货代词（`货代|国际物流|供应链|报关|海运庄家`），且私聊中对方文本消息 ≤ 1 条（如仅好友验证系统消息或一句简短问候）：
    - **0-Token 直接更新** `role = 'merchant', role_source = 'rule', role_reason = '私聊新好友待破冰'`，初始化 `merchant_cards(stage='待破冰', analysis_version=2)`，并插入去重 `suggested` 待办 `新好友破冰：了解欧区头程货品与目的国需求`（`dedupe_key = f"icebreak:{contact_id}"`）；
    - 若私聊已有 ≥ 2 条业务对话，则交由下方 AI 识人精准判定角色。
- **0 发言潜水成员 0-Token 跳过（`classifier.py`）**：
  - `classifier` 先执行 0-Token 机器人规则排除；对未命中硬规则的 `unknown` 联系人，凡是 **`not item["samples"]`（0 条文本/引用发言）** 一律不送入 `llm_queue`，也不写入 `role_classified_at`（0-Token 跳过，等未来开口发言再识别）；凡是有发言（`len(samples) >= 1`）的未知联系人全部进入打包 LLM 识人，不设天数截断。

### 3.4 平台侧待办生成、动态收敛与 0-Token 延时巡检
1. **AI 待办生成与动态收敛（`summarizer.py`）**：
   - `SUMMARIZE_PROMPT` 明确：
     - `(私聊)`：商家提出的欧区头程询价、时效、渠道、拉群诉求只要 `我方` 尚未回复闭环 -> 生成 `suggested_todos`；
     - `(群:...)`：日常报价、订舱留位、截单确认由 `服务商` 负责；若 `服务商 / 平台同事 / 我方` 已回复报价或解答（如图 3 服务商已报出英/德 DDP 价格），**严禁生成待办**；群聊仅对仍未闭环的 ① 平台政策/补贴减免/系统下单异常咨询、② 嫌平台价格高/时效慢有走外部货代流失风险、③ `@我方` 或呼叫平台未回 生成 `suggested_todos`；
     - 商家刚提货量无异议时仅记入 `demand_entries`（`category="备货意向"`），禁止即时生成“核实未下单”待办；所有发货后清关/查验/付款/面单/尾程一律禁止入待办与 `blocker`。
   - **动态收敛**：`_persist_refresh` 先读取该商家 `status = 'dismissed'` 的 `evidence_msg_id` 集合，执行 `DELETE FROM merchant_todos WHERE account_id=? AND contact_id=? AND status='suggested' AND source='ai' AND COALESCE(dedupe_key, '') LIKE 'ai|%'` 清掉已过时的旧模型建议，再插入新建议（跳过已被 `dismissed` 的消息）。
2. **0-Token 延时巡检与单意向自动销账（`auto_patrol.py` & `shipment_scanner.py`）**：
   - **满 48 小时未出单核实待办**：凡 `order_status = 'unverified_intent'`、距证据消息时间（无证据消息取 `created_at`）已满 **48 小时**、且该商家在 `event_date` 当日及之后尚无 `order_status = 'ordered'` 的 `EU-FH` 批次（不设过期丢弃窗），自动 `INSERT OR IGNORE` `suggested` 待办 `核实平台未下单：{summary[:35]}`（`dedupe_key = f"verify_intent:{entry_dedupe_key}"`）。
   - **满 6 小时三方群服务商漏回催办与自动撤回**：三方群内目标商家最后一条实质发言命中头程询价/渠道词（`价格|报价|多少钱|海运|班列|卡航|时效|截单|渠道|舱位|怎么发`），距今已满 **6 小时** 且此后群内无 `self / provider / platform` 回复，自动 `INSERT OR IGNORE` `suggested` 待办 `催服务商响应：{snippet[:30]}`（`dedupe_key = f"provider_timeout:{message_id}"`）；后续群内出现 `self / provider / platform` 回复时，自动删除仍处于 `status = 'suggested'` 的该条催办。
   - **新 `EU-FH` 单自动核销唯一未下单意向**：每当为某商家新插入 `EU-FH` 批次（日期 `D`）时，若该商家 `event_date <= D` 的 `unverified_intent` 记录**恰好只有 1 条**，自动更新为 `order_status = 'converted', resolution_note = f'已自动关联平台单 {order_no}'` 并删除仍为 `suggested` 的对应 `verify_intent:*` 待办（≥ 2 条时保留人工补录）。

### 3.5 顶栏 5 态状态栏 Tab 与卡片徽章适配（`v2_workspace.py` & 前端）
彻底废除旧版按群聊 `awaiting_reply` 和 `询价沉默/复购唤醒` 塞进 `待处理` 的模糊规则，将商家状态 `follow_up_status` 与顶栏 Tab 严格绑定到待办生命周期：

| 顶栏 Tab（左→右） | `follow_up_status` / 过滤值 | 命中条件（按优先级顺序互斥归桶，`active` 为前四桶总和） | 右上角徽章示例 |
| :--- | :--- | :--- | :--- |
| **待确认** | `pending_confirm` | 非暂缓/无效；无立即到期 `open` 待办与私聊未回，但有 **AI/规则建议待办（`suggested_todo_count > 0`）** 或 **未核销备货意向（`unverified_intent_count > 0`）** | `待确认 2项` / `待核实 1批` |
| **待跟进** | `todo` | 非暂缓/无效；有今日到期 / 已逾期 / 无截止日期（尽快执行）的 **`open` 待办**，或 **私聊最后发言未回（`private_awaiting_reply`）** | `今日待办` / `已逾期 2天` / `待办 1项` / `私聊待回 3h` |
| **已排期** | `scheduled` | 非暂缓/无效；无上述即时事项与待确认线索，且有未来日期的 **`open` 待办（`due_date > today`）** 或未来 `next_follow_up_at` | `3天后跟进` |
| **全部活跃** | `active`（普通卡片为 `normal`） | 所有非 `暂缓/无效` 的活跃商家（含 `pending_confirm + todo + scheduled + normal`） | `已发 3 批` / `活跃` / `待破冰` |
| **暂缓与无效** | `archived` | `stage in ('暂缓', '无效')` | `暂缓` / `无效` |

*(注：若某商家同时有排到下周的 `open` 待办，今天又新冒出了 `suggested` 建议待办，`pending_confirm` 优先于 `scheduled`，确保新冒出的 AI 线索第一时间浮现在「待确认」而不被藏在「已排期」里；若同时有今日立即执行的 `open` 待办和 `suggested` 待办，则优先在「待跟进」顶置处理，右侧待办面板同时展示待确认与待执行两栏。)*

### 3.6 阶段水线锁定与「暂缓自动唤醒 / 无效永久静音」
- **手动调整阶段仅锁定当前消息水线**：
  - 用户点击阶段条（或点「暂缓」）时，记录当前最新消息水线至 `last_analyzed_msg_id` 并设 `stage_locked = 1`；若无新消息重刷（`ctx.last_message_id == existing["last_analyzed_msg_id"]`），保持人工设定的阶段不变，防止被同一批旧消息覆盖。
  - 一旦后续**有新消息进入**（`ctx.last_message_id != existing["last_analyzed_msg_id"]`）且 `has_business_update == True`，自动解除锁定（`stage_locked = 0`）并随新进展更新阶段；只要商家已有 `EU-FH` 发货单号（非 `无效` 且非无新单的 `暂缓`），阶段自动对齐至 `备货中`。
- **「暂缓」与「无效」的差异化行为**：
  - **`暂缓`（短期不发，可自动唤醒）**：平时归入 `archived`（暂缓与无效 Tab）；一旦后续收到商家新的头程业务消息触发 `has_business_update == True`、新 `EU-FH` 发货单号、新待办或私聊新消息未回，**自动解除 `暂缓` 唤醒至对应活跃阶段**，并浮现到顶栏 `待确认 / 待跟进`。
  - **`无效`（永久静音屏蔽）**：人工设为 `无效` 时自动清理该卡片未确认的 `suggested` 待办；后续自动流水线与超时巡检均跳过 `stage == '无效'` 的商家，不再自动生成待办或自动唤醒，直至人工点击阶段条恢复。
- **前端提示更新**：将 `FollowUpTodoPane` 阶段条提示文案更新为 `点击可手动调整阶段，后续有新业务进展自动更新`。

### 3.7 60 分钟后台自动流水线与备注瘦身
- 后端 `AutoPipelineCoordinator`（启动唤醒最小间隔 5 分钟 + 后台每 `3600s` 定时运行）：
  1) 尝试入队一次本地微信 `sync` 并等待完成（离线时静默记入 `last_note`）；
  2) 执行 0-Token 三步：`admit_private_contacts` → `backfill_merchant_shipments` → `run_preshipment_patrol`；
  3) 模型已配置时：循环 `classify_unknown_contacts_short_conn`（仅扫有发言未知人）→ 补扫新增商家 `EU-FH` 单号 → 3 路并发刷新所有有消息且脏（有新消息或 `analysis_version < 2`）的商家（单批上限 25 人循环推进，每完成一批即递增 `completed_seq` 让前端渐进看到最新结果）→ 末尾再跑一次 `run_preshipment_patrol`。
- 前端移除 `DemandTimelinePane` 底部「补充关联单号」输入框，按钮改为 `保存备注`；工作台打开自动触发 `/api/v2/pipeline/auto-tick` 并轮询 `/api/v2/pipeline/auto-status` 实现无感刷新。
