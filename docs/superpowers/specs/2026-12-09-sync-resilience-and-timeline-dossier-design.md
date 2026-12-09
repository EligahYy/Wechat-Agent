# 同步容错、左栏吸顶布局与双时间线档案/待办设计方案

- **日期**：2026-12-09
- **适用仓库**：`Wechat-Agent`（FastAPI + SQLite + React 19 / Vite 8 / TypeScript）
- **目标版本**：Schema 30（新增 `029_merchant_timeline_and_todos.sql`）

---

## 1. 背景与核心目标

当前工作台在实际使用中暴露出 3 个影响日常促单的核心问题：

1. **微信同步因单条脏消息中断**：`source/adapter.py` 与 `source/sync.py` 目前仅允许 `source_message_id_unavailable` 隔离后继续翻页；一旦会话内出现 `message_sender_missing`（如系统提示、早期群残缺记录），即中止该会话后续分页并将整批同步标红 `failed`（2,889 个会话中仅 458 个判为完全无缺口），同时阻断同步后的自动增量 AI 刷卡。
2. **左侧商家队列高度被截断在首屏**：`v2.css` 中 `.ag-queue-list` 写死 `max-height: calc(100vh - 242px)`，右侧详情撑高至 1200px+ 时，左栏外框被拉伸但列表被硬裁，且页面下滑时左栏顶部滚出视口。
3. **备货档案与跟进待办缺少「时间线条例化沉淀」**：
   - 现有 `merchant_cards` 每次 AI 刷新都会覆写 4 段自由文本，早期聊过的品类、货量、VAT/EORI 资质等会被近期「查验催进度」冲掉，无法长期沉淀。
   - 现有 `FollowUpStudio` 把「仅保存排期」「完成本次跟进」「下一步动作」「本次结论」混在同一表单里，心智模型不清晰，用户看不懂如何新建、确认、勾选或取消待办。

### 非目标与反目标（Non-Goals / Anti-Goals）
- **不恢复** v1 的 `profile_versions` / `shipments` 多表快照与严格字段阻断发布机制。
- **不允许** AI 刷新覆盖或删除历史上已沉淀的备货时间线条目，也不允许 AI 重新复活人工已取消（`dismissed`）或已完成（`done`）的待办。
- **不把**缺发送人或无编号的脏消息写入正常 `messages` 表污染联系人归属，它们仍隔离在 `source_issues`。

---

## 2. 方案对比与最终选型

| 问题 | 备选方案 | 最终选型与理由 |
| --- | --- | --- |
| **问题 1：同步容错** | A. 严格阻断（现状）<br>B. 单条消息级异常全部隔离并继续翻页，无全局错误即正常完成 | **选 B**：保留 `source_issues` 隔离审计，同时确保全部 2,889 个会话的正常消息都能完整入库并触发后续增量 AI 刷卡。 |
| **问题 2：左栏截断** | A. 左栏 `position: sticky` 吸顶铺满视口高度独立滚动，右栏自然滚动<br>B. 整页锁死 `100vh` 双栏独立滚动 | **选 A**：在桌面大屏与笔记本屏幕下都能让左侧队列始终贴合视口全高独立滚动，不破坏右侧「跟进/档案/原文」的自然阅读节奏。 |
| **问题 3：档案与待办** | A. 单卡字段覆盖（现状）<br>B. v1 多表快照 `profile_versions` + `shipments`<br>C. **双时间线条例化（只追加不覆盖）**：`merchant_demand_entries`（备货需求时间线）+ `merchant_todos`（AI 建议 + 人工确认/新增/完成/取消） | **选 C**：天然契合跨境头程「按时间持续询价、备货、走货、处理异常」的真实业务流；历史沉淀永不丢失，待办交互直观可控。 |

---

## 3. 详细设计

### 3.1 同步单条脏消息隔离与整批正常完成（问题 1）

1. **隔离集合统一**：在 `src/wechat_agent/source/adapter.py` 与 `src/wechat_agent/source/sync.py` 定义统一的单条可隔离异常集合：
   ```python
   QUARANTINABLE_MESSAGE_GAPS = frozenset({
       "source_message_id_unavailable",
       "message_sender_missing",
       "message_sender_invalid",
       "message_sender_conflict",
       "message_contract_invalid",
   })
   ```
2. **分页推进**：
   - `adapter.py:345`：当 `set(gaps) - QUARANTINABLE_MESSAGE_GAPS` 为空且 `page.paging.has_more` 为真时，正常推进 `next_cursor` 翻下一页（脏消息已写入 `issues` 隔离列表，不影响有效消息入库）。
   - `sync.py:196,222`：`recoverable = QUARANTINABLE_MESSAGE_GAPS`；当一个会话读完所有页且仅包含 `QUARANTINABLE_MESSAGE_GAPS` 时，该会话计入 `successful_conversations`（同时在 `conversation_gaps` 与 `sync_attempts.gaps_json` 记录隔离类型供诊断查看，不再计入 `failed_conversations`）。
   - `sync.py:180`：已读完且仅有可隔离脏消息的会话，保存最新向前游标并标记 `complete=1`，避免下次同步反复从头重扫同一批脏消息。
3. **整批同步状态**：
   - `source/coverage.py` 与 `operations`：仅存在 `QUARANTINABLE_MESSAGE_GAPS` 时，记为 `warning` 级别提示（「已跳过部分缺少发送人/编号的系统或残缺消息」），整批同步任务状态为 `succeeded`，自动触发工作台的 `syncCompletedSeq` 增量 AI 刷新。

---

### 3.2 左侧队列吸顶铺满视口（问题 2）

在 `frontend/src/styles/v2.css` 中调整：
- `.ag-split` 保持 `grid-template-columns: 356px minmax(0, 1fr); align-items: start;`（避免左栏被右栏拉伸出底部大段空白）。
- `.ag-queue-pane` 设置：
  ```css
  position: sticky;
  top: 16px;
  max-height: calc(100vh - 32px);
  ```
- `.ag-queue-list` 移除写死的 `max-height: calc(100vh - 242px)`，改为 `flex: 1; min-height: 0; overflow-y: auto;`，使列表自动撑满左栏剩余的全部视口高度并在内部丝滑滚动。

---

### 3.3 双时间线数据模型（Schema 30：`029_merchant_timeline_and_todos.sql`）

#### 表 1：`merchant_demand_entries`（备货需求时间线，只追加不覆盖）
```sql
CREATE TABLE IF NOT EXISTS merchant_demand_entries (
    entry_id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    contact_id TEXT NOT NULL,
    event_date TEXT NOT NULL,              -- YYYY-MM-DD（北京时间）
    category TEXT NOT NULL CHECK(category IN (
        '备货计划', '询价报价', '渠道时效', '异常卡点', '合规资质', '发货单号', '其他'
    )),
    summary TEXT NOT NULL,                 -- 一句条例化核心事实
    evidence_msg_ids TEXT NOT NULL DEFAULT '[]' CHECK(json_valid(evidence_msg_ids)),
    source TEXT NOT NULL DEFAULT 'ai' CHECK(source IN ('ai', 'manual')),
    dedupe_key TEXT NOT NULL,              -- 幂等键：如 event_date|category|首条evidence_msg_id 或 hash
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE(account_id, contact_id, dedupe_key),
    FOREIGN KEY (account_id, contact_id) REFERENCES contacts(account_id, contact_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_demand_entries_contact_date
    ON merchant_demand_entries(account_id, contact_id, event_date DESC, created_at DESC);
```

#### 表 2：`merchant_todos`（AI 辅助待办 + 人工确认/执行/完成/取消）
```sql
CREATE TABLE IF NOT EXISTS merchant_todos (
    todo_id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    contact_id TEXT NOT NULL,
    title TEXT NOT NULL,                   -- 待办事项标题
    due_date TEXT,                         -- YYYY-MM-DD，可为空（表示尽快/无固定日期）
    status TEXT NOT NULL DEFAULT 'open'
        CHECK(status IN ('suggested', 'open', 'done', 'dismissed')),
    source TEXT NOT NULL DEFAULT 'manual' CHECK(source IN ('ai', 'manual')),
    evidence_msg_id TEXT,                  -- AI 建议时关联的触发原话 message_id
    completion_note TEXT NOT NULL DEFAULT '', -- 完成或跟进时的补充结果
    dedupe_key TEXT,                       -- AI 幂等键（避免已取消/已完成的同源建议被重复创建）
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    completed_at TEXT,
    FOREIGN KEY (account_id, contact_id) REFERENCES contacts(account_id, contact_id) ON DELETE CASCADE
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_merchant_todos_ai_dedupe
    ON merchant_todos(account_id, contact_id, dedupe_key)
    WHERE dedupe_key IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_merchant_todos_contact_status
    ON merchant_todos(account_id, contact_id, status, due_date);
```

#### 与原有字段的平滑兼容
- 保留 `merchant_cards` 上的 `goods_summary`、`route_quote`、`blocker`、`summary` 作为顶部精简摘要（并兼容旧卡片），同时由 `merchant_todos` 驱动队列状态：
  - `archived`：`stage in ('暂缓', '无效')`
  - `todo`：存在 `status='open'` 且 `due_date IS NULL OR due_date <= 北京今天` 的待办，**或**存在 `status='suggested'` 待人工确认的 AI 建议待办，**或**商家 72 小时内有未回复新消息（兼容旧 `next_follow_up_at <= 今天`）
  - `scheduled`：不属于 `todo`，但存在 `status='open'` 且 `due_date > 北京今天` 的未来待办（取最早一条 `due_date` 展示为 `X天后跟进`）
  - `normal`：其余活跃商家
- 迁移时若已有 `merchant_cards.next_action` 或 `next_follow_up_at`，自动回填为一条 `source='manual', status='open'` 的待办，零数据丢失。

---

### 3.4 AI 增量提取规则（`v2/summarizer.py`）

单次 AI 刷卡请求仍只需 1 次模型调用（不增加 Token 轮次），输出 JSON 在原有字段基础上新增两个数组：
- `demand_entries`（0~5 条）：仅提取本窗口内有明确业务事实的事件条目 `{event_date, category, summary, evidence_msg_ids}`，后台校验 `evidence_msg_ids` 均真实存在于本次上下文，按 `dedupe_key` 执行 `INSERT OR IGNORE` 追加到 `merchant_demand_entries`，**永不覆盖或删除历史条目**。
- `suggested_todos`（0~2 条）：仅当商家有未回复提问、明确等待报价/核对/查验反馈、或双方有明确下一步承诺时才生成 `{title, due_date, evidence_msg_id}`，后台以 `status='suggested'` + `dedupe_key` 执行 `INSERT OR IGNORE` 写入 `merchant_todos`（若人工已取消或已完成同源待办，不会重复弹出）。

---

### 3.5 REST API 设计（`api/v2_workspace.py`）

- `GET /api/v2/merchants` 与单卡响应 `build_merchant_card_response`：
  - 附加 `open_todo_count`、`suggested_todo_count`、`next_todo_title`、`next_todo_due_date`（供左侧队列卡片一眼预览最重要待办）。
- **备货需求时间线 API**：
  - `GET /api/v2/merchants/{contact_id}/demand-entries?account_id=...`：按 `event_date DESC, created_at DESC` 返回条例化备货需求列表（含解析好的 `evidence_snippets` 供一键跳原文）。
  - `POST /api/v2/merchants/{contact_id}/demand-entries`：人工手动追加一条备货需求记录（`event_date`, `category`, `summary`）。
  - `DELETE /api/v2/merchants/{contact_id}/demand-entries/{entry_id}`：删除误提取或无效条目。
- **跟进待办 API**：
  - `GET /api/v2/merchants/{contact_id}/todos?account_id=...`：返回该商家全部待办（前端按 `suggested` 待确认、`open` 待执行、`done` 已完成时间线分组；取消的 `dismissed` 默认折叠或隐藏）。
  - `POST /api/v2/merchants/{contact_id}/todos`：人工新增一条 `status='open'` 待办（`title`, `due_date`），返回 `{ todo, card }` 供前端原地刷新。
  - `PATCH /api/v2/merchants/{contact_id}/todos/{todo_id}`：统一处理人工操作并返回 `{ todo, card }`：
    - 确认 AI 建议：`status='open'`（可同时改 `title` / `due_date`）
    - 完成待办并补充跟进情况：`status='done'`, `completion_note='...'`（自动写入 `completed_at` 并同步记一条 `follow_up_logs`）
    - 取消/忽略待办：`status='dismissed'`
    - 补充或修改待办内容/日期：`title` / `due_date` / `completion_note`

---

### 3.6 前端工作区交互设计

右侧工作区保留 3 个清晰页签，心智模型彻底统一：
1. **「跟进待办」**（默认页签，取代旧的混乱表单）：
   - 顶部保留 5 步转化阶段条（一键推进并锁定）。
   - **快速新增待办条**：单行输入框（输入待办事项）+ 快捷日期胶囊（`今天 / 明天 / 3天后 / 下周 / 选日期`）+ `添加待办` 按钮。
   - **AI 建议待办区**（有 `suggested` 条目时展示）：淡蓝色高亮条，每条显示建议事项 + 来源原话跳转按钮 + 3 个直觉按钮：**确认执行** / **直接完成** / **忽略**。
   - **待执行清单（`open`）**：左侧勾选框 + 待办标题 + 到期日标签（逾期标红/今日标橙）+ 展开填写「补充跟进情况」后点「确认完成」+「取消」图标。
   - **已完成时间线（`done` + 阶段变更日志）**：按时间倒序展示所有已勾选完成的待办（含完成时间与补充的跟进结论）和阶段变更记录。
2. **「备货档案」**（条例化时间线，新增核心沉淀区）：
   - 顶部紧凑摘要卡：4 个精简标签/概况（当前卡点、目的国与渠道、货品概况、近期摘要）。
   - 顶部 `+ 手动补记一条` 折叠输入栏（选日期 + 选分类标签 + 填一句事实）。
   - 主体为**按日期倒序排列的条例化时间线**：每条带日期徽标、分类胶囊（`备货计划` / `询价报价` / `渠道时效` / `异常卡点` / `合规资质` / `发货单号`）、AI/人工标记、事实内容、一键「看原文 >」跳转与删除按钮。
3. **「沟通原文」**（保持现有按需加载 + 证据高亮定位）。
4. 原「人工备注与单号」收口到「备货档案」页签底部的固定区（或保留精简卡片），避免页签过多分散注意力。

---

## 4. 留给实施阶段的工程约束

- `SCHEMA_VERSION` 递增至 `30`，并同步更新 `tests/test_v2_workspace.py` 与新增迁移测试。
- 所有日期判定继续严格使用 `Asia/Shanghai` 北京时间（后端 `time_utils.py`、前端 `beijingTime.ts`）。
- 严格遵循 TDD 与验收纪律：每个任务先写失败测试再实现，前端必须跑通 `npx vitest run` 与 `npm run build`（零 TS 错误），后端必须跑通全部 v2 + sync + speech 测试。
