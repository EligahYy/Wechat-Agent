# 工作台双层跟进状态重构、增量 AI 流水线与原话直达 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 将工作台重构为「跟进待办状态 × 业务转化阶段」双层正交筛选与零跳变原地更新架构，打通同步后「0-Token 增量短路 + 自动识人 + 增量刷卡」一键流水线，并实现原话溯源一键跳转高亮与全链路北京时间统一。

**Architecture:** 后端新增 `time_utils.py` 统一 `Asia/Shanghai` 日期计算，在 `api/v2_workspace.py` 输出显式四态 `follow_up_status`（`todo` / `scheduled` / `normal` / `archived`）及单卡完整视图构造器 `build_merchant_card_response`，并在 `v2/summarizer.py` 基于 `last_analyzed_msg_id` 实现无新消息 0-Token 短路与 `/api/v2/pipeline/sync-digest` 编排接口；前端将千行 `V2WorkspacePage.tsx` 拆分为职责独立的队列、打卡台、时间轴与纯状态模块，用原地合并 + 当前选中项驻留（Pinning）+ 按联系人草稿缓存取代全量 `reload`，同时打通 `evidence_snippets` 点击直达 `MessageTimeline` 指定消息。

**Tech Stack:** Python 3.11+ (`zoneinfo`), FastAPI, SQLite (Schema 29, 无需升库), Pydantic v2, httpx (async), React 19, TypeScript 7, Vite 8, Vitest 5, pytest

**Spec:** 基于代码库 `HEAD (910d10b)` 架构审查结论（P0 双层跟进状态与原地更新、P1 增量 AI 流水线、P2 北京时间统一与原话点击直达、P3 千行组件拆分）。

## Global Constraints

* 所有用户可见文案、状态徽标、错误提示与按钮文案使用简体中文。

* 无需修改 SQLite 表结构（保持 `SCHEMA_VERSION = 29`）；所有日期跨天边界统一使用 `Asia/Shanghai`（北京时间），严禁继续混用无时区的 `datetime.now().date()` 或浏览器本地时区 `new Date()` 拼日期。

* SQLite 短连接铁律：等待 LLM HTTP 响应期间不得持有任何 SQLite 连接；并发 LLM 请求统一以 `asyncio.Semaphore(3)` 限流。

* 人工锁定铁律：`contacts.role_locked = 1`、`business_scope_overrides`、`merchant_cards.stage_locked = 1`、`manual_note` 与 `tracking_numbers` 绝不可被增量流水线覆盖。

* 保持 `operations` 模块对 `sync_and_organize` 历史记录协议的向后兼容，不得破坏现有 `tests/test_sync_operations.py` 与 `frontend/src/components/OperationDetails.test.tsx`。

* 前端保持零未使用 TypeScript 导入与严格类型检查，每个前端任务必须通过 `cd frontend && npm run build`（`tsc -b && vite build`）及 `npx vitest run`。

## Review Focus

1. **跨时区 / 凌晨 00:00–08:00 北京时间跨天错位**：UTC `2026-12-08T18:30:00Z` 在北京时间已是 `2026-12-09`；排期为 `2026-12-09` 的客户在 UTC 18:30 必须进入 `todo`（今日必跟），且原话 `sent_at` 换算日历 `day` 必须落到 `2026-12-09`（在 Task 1 与 Task 4 单元测试固定）。

2. **打卡或改阶段后当前选中客户跌出筛选导致右侧面板瞬间跳人**：在 `todo` 视图给当前商家打卡并排期到 3 天后，其 `follow_up_status` 变为 `scheduled`；此时右侧面板与左侧高亮项必须继续驻留该商家（带「已移出当前筛选」轻提示），直到用户主动点击其他商家或切换筛选栏（在 Task 4 单元测试固定）。

3. **切换客户时未提交的跟进备注或人工备注草稿丢失**：用户在某商家输入框敲了一半文字尚未点保存就切到另一位商家，再切回原商家时草稿必须完好保留；仅在保存/打卡成功后清除对应草稿（在 Task 4 单元测试固定）。

4. **增量刷新短路与单卡手动强制重刷的边界**：批量增量流水线对 `existing["last_analyzed_msg_id"] == ctx.last_message_id` 的商家必须 0-Token 短路跳过，但用户在单卡右上角点击「AI 刷新」（`force=True`）或 `existing is None` 时必须穿透调用模型，且短路返回时 `evidence_msg_ids` 必须反序列化为 `list[str]` 而非原始 JSON 字符串（在 Task 2 单元测试固定）。

5. **点击“我方发送”的原话溯源跳转时报 404 `message_focus_not_found`**：`evidence_snippets` 常包含我方发出的报价或截单消息（`m.sender_id != contact_id`），现有 `src/wechat_agent/api/messages.py:69` 在传 `focus_id` 时强制拼了 `AND m.sender_id=?`，会导致 404；显式传入 `focus_id` 时必须在会话作用域内不限发言人定位消息（在 Task 3 单元测试固定）。

### Task 1: 北京时间基准工具 + 双层正交跟进状态模型与单卡完整响应（后端）

**Files:**

* Create: `src/wechat_agent/time_utils.py`

* Modify: `src/wechat_agent/api/v2_workspace.py:1-150,194-585`

* Test: `tests/test_v2_followup_status.py`

**Interfaces:**

* Consumes: `batch_merchant_signals`, `_parse_iso` (`src/wechat_agent/v2/context_loader.py`), `scope_decisions` (`src/wechat_agent/contacts/scope.py`)

* Produces:

  * `src/wechat_agent/time_utils.py`:

    * `SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")`

    * `beijing_today(now: datetime | None = None) -> date`

    * `beijing_day_str(iso_ts: str | None) -> str | None`（将任意 ISO 时间戳转为北京时间 `YYYY-MM-DD`，非法输入返回 `None`）

  * `src/wechat_agent/api/v2_workspace.py`:

    * `FollowUpStatus = Literal["todo", "scheduled", "normal", "archived"]`

    * `compute_follow_up_status(*, stage: str, priority: int, next_follow_up_at: str | None, today: date) -> FollowUpStatus`：

      * `stage in {"暂缓", "无效"}` -> `"archived"`

      * `priority in {0, 1}`（含逾期/今日到期排期、72h 待回复、询价/方案黄金催单期） -> `"todo"`

      * `due_date > today` -> `"scheduled"`

      * 其余活跃商家 -> `"normal"`

    * `build_merchant_card_response(conn: sqlite3.Connection, account_id: str, contact_id: str, *, today: date | None = None) -> dict`：返回与 `GET /api/v2/merchants` 单项完全同构的完整 `V2MerchantCard` 字典（含新增字段 `follow_up_status`、实时计算的 `follow_up_priority`、`follow_up_badge`、`awaiting_reply`、`silent_hours`、`evidence_snippets`）

    * `GET /api/v2/merchants` 响应新增 `status_counts: {"todo": int, "scheduled": int, "active": int, "archived": int}`，每条 item 新增 `follow_up_status: FollowUpStatus`

    * `PATCH /api/v2/merchants/{contact_id}` 与 `POST /api/v2/merchants/{contact_id}/refresh` 直接返回 `build_merchant_card_response(...)`；`POST /api/v2/merchants/{contact_id}/follow-up` 中的 `card` 字段同样返回 `build_merchant_card_response(...)`

* \[ \] **Step 1: Write the failing test**

创建 `tests/test_v2_followup_status.py`，覆盖：

1. `beijing_today(datetime(2026, 12, 8, 18, 30, tzinfo=timezone.utc)) == date(2026, 12, 9)` 且 `beijing_day_str("2026-12-08T18:30:00Z") == "2026-12-09"`；

2. 四态映射：

   * 排期 `<= today`、72h 内待回复、无排期且处于 `询价中` 沉默 72h 的商家均返回 `follow_up_status == "todo"`；

   * 排期 `> today` 且无新待回复消息返回 `"scheduled"`；

   * 普通跟进中无逾期排期返回 `"normal"`；

   * `stage` 为 `暂缓` 或 `无效`（即便有逾期排期或待回复）一律返回 `"archived"`；

3. 调用 `PATCH /api/v2/merchants/{contact_id}` 修改 `stage` 或 `next_follow_up_at`，以及调用 `POST /api/v2/merchants/{contact_id}/follow-up` 打卡后，接口返回的卡片对象直接携带完整的 `display_name`、`follow_up_status`、`follow_up_priority`、`follow_up_badge`、`awaiting_reply` 与 `evidence_snippets`；`GET /api/v2/merchants` 返回准确的 `status_counts`。

* \[ \] **Step 2: Run test to verify it fails**

Run: `pytest tests/test_v2_followup_status.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'wechat_agent.time_utils'`)

* \[ \] **Step 3: Implement `time_utils.py` and refactor `v2_workspace.py` card builder**

1. 新建 `src/wechat_agent/time_utils.py` 实现 `SHANGHAI_TZ`、`beijing_today`、`beijing_day_str`。

2. 在 `src/wechat_agent/api/v2_workspace.py` 中：

   * 将所有 `datetime.now().date()` 替换为 `beijing_today()`；

   * 抽离批量构建辅助函数 `_build_cards_for_contacts(conn, account_id, contact_rows, *, today=None) -> list[dict]`，使 `list_v2_merchants` 与单卡 `build_merchant_card_response` 共用完全一致的信号计算、原话片段查询与优先级/状态组装逻辑（DRY，无重复字段拼装）；

   * 在 `list_v2_merchants` 中统计并返回 `status_counts`（其中 `active = todo + scheduled + normal`），同时保留原有 `due_count`（`priority == 0` 且非归档）与 `funnel_counts` 兼容旧测试；

   * 更新 `patch_v2_merchant`、`create_follow_up_log`、`refresh_v2_merchant` 使用 `build_merchant_card_response` 返回完整卡片。

* \[ \] **Step 4: Run tests to verify they pass**

Run: `pytest tests/test_v2_followup_status.py tests/test_v2_workspace.py -v`
Expected: PASS

* \[ \] **Step 5: Commit**

```
git add src/wechat_agent/time_utils.py src/wechat_agent/api/v2_workspace.py tests/test_v2_followup_status.py
git commit -m "feat(v2): unify Beijing date boundary, add 4-bucket follow_up_status and full single-card responses"

```

### Task 2: 增量 AI 卡片短路与一键「增量识人 + 增量刷卡」流水线 API（后端）

**Files:**

* Modify: `src/wechat_agent/v2/summarizer.py:198-238,331-363`

* Modify: `src/wechat_agent/api/v2_workspace.py:183-193,561-615`

* Test: `tests/test_v2_incremental_pipeline.py`

**Interfaces:**

* Consumes: `classify_unknown_contacts_short_conn` (`src/wechat_agent/contacts/classifier.py`), `build_merchant_card_response` (Task 1)

* Produces:

  * `refresh_merchant_card(conn, key, credentials, *, force: bool = False, caller=call_chat_json) -> dict`

  * `refresh_merchant_card_short_conn(db_path: Path, key: ContactKey, credentials: CredentialStore, *, force: bool = False) -> dict`

  * `RefreshRequest`: 新增 `force: bool = True`（单卡手动刷新默认强制重刷）

  * `BatchRefreshRequest`: 新增 `force: bool = False`（批量刷新默认跳过无新消息商家）

  * `POST /api/v2/pipeline/sync-digest`：

    * 请求体：`PipelineDigestRequest(account_id: str, classify_limit: int = Field(default=120, ge=0, le=500), refresh_limit: int = Field(default=15, ge=0, le=50))`

    * 响应体：

      ```
      {
        "role_scan": {"scanned": 0, "rule_updated": 0, "ai_updated": 0, "auto_excluded": 0, "skipped": 0, "failed_batches": 0, "remaining": 0},
        "cards_refreshed": 3,
        "cards_skipped": 0,
        "cards_remaining": 5,
        "updated_contact_ids": ["wxid_1", "wxid_2", "wxid_3"],
        "failed": []
      }
      
      ```

* \[ \] **Step 1: Write the failing test**

创建 `tests/test_v2_incremental_pipeline.py`，覆盖：

1. 当 `merchant_cards.last_analyzed_msg_id == ctx.last_message_id` 时：

   * `refresh_merchant_card(..., force=False)` **不调用** `caller`（调用次数为 `0`），直接返回已有卡片且 `evidence_msg_ids` 为合法列表或可被序列化层正确解析；

   * `refresh_merchant_card(..., force=True)` 正常调用 `caller` 一次并更新卡片；

   * 当商家新增一条实质消息（`ctx.last_message_id != last_analyzed_msg_id`）时，`force=False` 自动调用 `caller` 并推进 `last_analyzed_msg_id`。

2. `POST /api/v2/pipeline/sync-digest` 端到端测试（注入 stub 模型）：

   * 库中有 1 位未识别新商家 `u1`（有询价发言）、1 位已有卡片且无新消息的商家 `m_clean`、1 位有新询价消息的老商家 `m_dirty`；

   * 单次请求后：`u1` 被自动识别为 `merchant` 且其卡片连同 `m_dirty` 一并被刷新（`cards_refreshed == 2`），而 `m_clean` 完全不触发摘要模型请求，`cards_remaining == 0`。

* \[ \] **Step 2: Run test to verify it fails**

Run: `pytest tests/test_v2_incremental_pipeline.py -v`
Expected: FAIL (`TypeError: refresh_merchant_card() got an unexpected keyword argument 'force'`)

* \[ \] **Step 3: Implement `force` short-circuit in `summarizer.py` and `/pipeline/sync-digest` in `v2_workspace.py`**

1. 在 `src/wechat_agent/v2/summarizer.py`：

   * `_prepare_refresh(conn, key, *, force: bool = False)`：若 `not force and existing is not None and existing["last_analyzed_msg_id"] and existing["last_analyzed_msg_id"] == ctx.last_message_id`，直接返回 `dict(existing), None`；

   * `refresh_merchant_card` 与 `refresh_merchant_card_short_conn` 透传 `force: bool = False`。

2. 在 `src/wechat_agent/api/v2_workspace.py`：

   * `RefreshRequest` 增加 `force: bool = True`；`BatchRefreshRequest` 增加 `force: bool = False`；

   * 实现脏卡片发现辅助函数 `_find_dirty_merchants(conn, account_id) -> list[str]`：筛选业务范围内活跃 `role = 'merchant'` 的联系人，利用 `batch_merchant_signals` 或消息最新 ID 比对找出“有消息且（尚无 `merchant_cards` 记录，或 `last_analyzed_at IS NULL`，或最新有效消息时间/ID 晚于已分析记录）”的商家，按最近消息时间倒序排列；

   * 实现 `POST /api/v2/pipeline/sync-digest`：

     * 若 `classify_limit > 0`，先执行 `classify_unknown_contacts_short_conn(db_path, body.account_id, creds, limit=body.classify_limit)`；

     * 短连接查询 `_find_dirty_merchants`，截取前 `body.refresh_limit` 位以 `Semaphore(3)` 并发调用 `refresh_merchant_card_short_conn(..., force=False)`，计算剩余 `cards_remaining = max(0, len(all_dirty) - len(targets))` 并返回统计结果。

* \[ \] **Step 4: Run tests to verify they pass**

Run: `pytest tests/test_v2_incremental_pipeline.py tests/test_v2_summarizer_gating.py tests/test_v2_workspace.py -v`
Expected: PASS

* \[ \] **Step 5: Commit**

```
git add src/wechat_agent/v2/summarizer.py src/wechat_agent/api/v2_workspace.py tests/test_v2_incremental_pipeline.py
git commit -m "feat(v2): add 0-token last_analyzed_msg_id short-circuit and incremental sync-digest pipeline"

```

### Task 3: 原话溯源 `focus_id` 跨发言人定位修复（后端）

**Files:**

* Modify: `src/wechat_agent/api/messages.py:67-76`

* Test: `tests/test_message_focus_navigation.py`

**Interfaces:**

* Consumes: `read_timeline` (`src/wechat_agent/api/messages.py`)

* Produces:

  * `GET /api/contacts/{contact_id}/messages?account_id=...&day=YYYY-MM-DD&focus_id=<msg_id>`：只要 `<msg_id>` 属于该联系人的可见会话范围（`base_where`），无论该消息由目标联系人本人、`is_self`（我方）还是同群其他成员发送，均可正常作为 `target` 居中分页返回，不再抛 404 `message_focus_not_found`。

* \[ \] **Step 1: Write the failing test**

创建 `tests/test_message_focus_navigation.py`：

1. 在目标商家 `m1` 的私聊（或共同群聊）中插入一条商家消息 `msg_m1` 和一条我方报价回复 `msg_self`（`sender_id` 为我方账号）；

2. 调用 `read_timeline(conn, account_id, "m1", day="2026-12-09", focus_id="msg_self")`；

3. 断言不抛 `OperationError`，且返回的 `items` 中包含 `msg_self`。

4. 同时验证传入不属于 `m1` 会话的陌生 `focus_id="msg_unrelated"` 时，依然正确抛出 `OperationError("message_focus_not_found", 404)`。

* \[ \] **Step 2: Run test to verify it fails**

Run: `pytest tests/test_message_focus_navigation.py -v`
Expected: FAIL (`OperationError: message_focus_not_found` on `focus_id="msg_self"`)

* \[ \] **Step 3: Fix `focus_id` sender filter in `src/wechat_agent/api/messages.py`**

修改 `src/wechat_agent/api/messages.py:68-71`：

* 仅在 `focus_latest`（未指定 `focus_id` 且非 `date_latest`）时附加 `AND m.sender_id=?`；

* 当显式传入 `focus_id` 时，查询条件仅附加 `AND m.message_id=?`（仍受外层 `base_where` 会话与日期范围严格约束）：

  ```
  if focus_id or focus_latest or date_latest:
      only_contact_sender = not (date_latest or focus_id)
      extra_sql = ("" if not only_contact_sender else " AND m.sender_id=?") + (" AND m.message_id=?" if focus_id else "")
      extra_vals = ([] if not only_contact_sender else [contact_id]) + ([focus_id] if focus_id else [])
      candidates = select(extra_sql, extra_vals, descending=True, limit=1)
      if focus_id and not candidates:
          raise OperationError("message_focus_not_found", 404)
      target = candidates[0] if candidates else None
  
  ```

* \[ \] **Step 4: Run tests to verify they pass**

Run: `pytest tests/test_message_focus_navigation.py -v`
Expected: PASS

* \[ \] **Step 5: Commit**

```
git add src/wechat_agent/api/messages.py tests/test_message_focus_navigation.py
git commit -m "fix(messages): allow focus_id timeline navigation to target self-sent or context messages"

```

### Task 4: 工作台前端组件化拆分、双层正交筛选、原地更新与草稿保护（前端）

**Files:**

* Modify: `frontend/src/api/types.ts:115-165`

* Create: `frontend/src/features/v2/beijingTime.ts`

* Create: `frontend/src/features/v2/workspaceState.ts`

* Create: `frontend/src/features/v2/MerchantQueuePane.tsx`

* Create: `frontend/src/features/v2/FollowUpStudio.tsx`

* Create: `frontend/src/features/v2/FollowUpTimeline.tsx`

* Modify: `frontend/src/features/v2/V2WorkspacePage.tsx`

* Modify: `frontend/src/styles/v2.css`

* Test: `frontend/src/features/v2/workspaceState.test.ts`

**Interfaces:**

* Consumes: Task 1 `GET /api/v2/merchants` (`follow_up_status`, `status_counts`), `PATCH /api/v2/merchants/{id}` -> `V2MerchantCard`, `POST /api/v2/merchants/{id}/follow-up` -> `{ card: V2MerchantCard; log: V2FollowUpLog }`

* Produces:

  * `frontend/src/api/types.ts`:

    * `export type V2FollowUpStatus = "todo" | "scheduled" | "normal" | "archived";`

    * `export type V2StatusFilter = "todo" | "scheduled" | "active" | "archived";`

    * `V2MerchantCard` 新增 `follow_up_status: V2FollowUpStatus;`

    * `V2MerchantList` 新增 `status_counts: { todo: number; scheduled: number; active: number; archived: number };`

  * `frontend/src/features/v2/beijingTime.ts`:

    * `beijingDateFromIso(iso: string | null): string | null`（用 `Intl.DateTimeFormat("en-CA", { timeZone: "Asia/Shanghai", ... })` 转 `YYYY-MM-DD`）

    * `beijingOffsetDate(days: number, baseNow?: Date): string`（基于北京时间当天加减天数返回 `YYYY-MM-DD`）

    * `formatBeijingShortTime(iso: string | null): string`（基于 `Asia/Shanghai` 格式化 `MM-DD HH:mm`）

  * `frontend/src/features/v2/workspaceState.ts`:

    * `filterMerchants(allItems: V2MerchantCard[], opts: { statusFilter: V2StatusFilter; stageFilter: V2Stage | "all"; query: string; pinnedContactId: string | null }): { items: V2MerchantCard[]; pinnedOutOfFilter: boolean }`

    * `mergeMerchantList(list: V2MerchantList, updatedCard: V2MerchantCard): V2MerchantList`（原地替换卡片、按 `(follow_up_priority, -(Date.parse(last_message_at || "") || 0))` 稳定保序或保持当前相对位置，并重算 `funnel_counts`、`due_count`、`status_counts`）

    * `removeMerchantFromList(list: V2MerchantList, contactId: string): V2MerchantList`（修改身份移出商家队列时原地移除并更新计数）

    * `type ContactDraft = { nextDate: string; nextAction: string; logNote: string; manualNote: string; trackingNumbers: string; dirty: boolean }`

* \[ \] **Step 1: Write the failing Vitest unit test**

创建 `frontend/src/features/v2/workspaceState.test.ts`，覆盖：

1. `beijingDateFromIso("2026-12-08T18:30:00Z") === "2026-12-09"`；

2. 双层正交过滤：`statusFilter = "todo"` + `stageFilter = "询价中"` 仅返回同时满足两者的卡片；当 `statusFilter = "active"` 时排除 `archived`（除非输入非空搜索词 `query` 跨全局检索）；

3. **驻留防跳飞（Focus Pinning）**：当前 `pinnedContactId = "m1"` 在打卡后 `follow_up_status` 从 `"todo"` 变为 `"scheduled"`，在 `statusFilter = "todo"` 下调用 `filterMerchants` 仍将 `"m1"` 保留在结果列表中，且标记 `pinnedOutOfFilter === true`；当用户切换到其他筛选或选中 `"m2"` 后，`"m1"` 自然从 `"todo"` 列表消失；

4. `mergeMerchantList` 原地更新某商家的 `stage` 与 `follow_up_status` 后，`status_counts` 与 `funnel_counts` 精确同步变化，无需重新请求列表。

* \[ \] **Step 2: Run Vitest to verify it fails**

Run: `cd frontend && npx vitest run src/features/v2/workspaceState.test.ts`
Expected: FAIL (`Cannot find module './workspaceState'`)

* \[ \] **Step 3: Implement `beijingTime.ts`, `workspaceState.ts`, split subcomponents, and wire `V2WorkspacePage.tsx`**

1. 更新 `frontend/src/api/types.ts` 补齐 `V2FollowUpStatus`、`V2StatusFilter` 与 `status_counts`。

2. 实现 `beijingTime.ts` 与 `workspaceState.ts`。

3. 将 `V2WorkspacePage.tsx` 拆分为 4 个清晰文件（每个文件控制在 280 行以内）：

   * `MerchantQueuePane.tsx`：左侧商家队列、搜索框、批量动态更新按钮；对 `pinnedOutOfFilter` 的当前项显示浅色提示标签「已处理 · 切走后移出当前视图」；

   * `FollowUpStudio.tsx`：转化阶段 5 步推进条、4 格核心摘要 Bento 卡片、原话溯源卡片（预留 `onJumpToMessage?: (snippet: V2EvidenceSnippet) => void` 回调）、快捷排期与跟进打卡表单；

   * `FollowUpTimeline.tsx`：跟进与阶段变更历史流水列表；

   * `V2WorkspacePage.tsx`：顶部双层筛选栏（第一行：`待处理` / `已排期` / `全部活跃` / `归档` 四个主状态段控；第二行：当前主状态对应的阶段胶囊 `全部阶段` + `待破冰`\~`备货中` 或 `暂缓`/`无效`）、按 `contact_id` 索引的 `draftsRef` 草稿缓存（切走再切回不丢未保存输入，保存/打卡成功后清除该 `contact_id` 草稿）、以及基于 `mergeMerchantList` / `removeMerchantFromList` 的零 `reload` 原地状态更新。

4. 在 `frontend/src/styles/v2.css` 补充二级阶段筛选胶囊 `.ag-stage-subrail` 与 `.ag-pinned-tag` 样式。

* \[ \] **Step 4: Run Vitest and full TypeScript build**

Run: `cd frontend && npx vitest run && npm run build`
Expected: PASS (`tsc -b` 零错误，Vite 打包成功)

* \[ \] **Step 5: Commit**

```
git add frontend/src/api/types.ts frontend/src/features/v2/ frontend/src/styles/v2.css
git commit -m "feat(v2-ui): refactor workspace into orthogonal status/stage filters, modular components, and zero-jump in-place updates"

```

### Task 5: 同步后增量动态一键闭环 + 原话溯源点击直达「沟通原文」高亮定位（前端闭环）

**Files:**

* Modify: `frontend/src/features/messages/MessageBrowser.tsx`

* Modify: `frontend/src/features/messages/MessageTimeline.tsx`

* Modify: `frontend/src/features/v2/V2WorkspacePage.tsx`

* Modify: `frontend/src/app/App.tsx:55-60,359-364`

* Modify: `frontend/src/styles/v2.css`

* Test: `frontend/src/features/messages/MessageTimeline.focus.test.tsx`

**Interfaces:**

* Consumes:

  * `POST /api/v2/pipeline/sync-digest` (Task 2)

  * `GET /api/contacts/{id}/messages?day=...&focus_id=...` (Task 3)

  * `beijingDateFromIso` (Task 4)

* Produces:

  * `export type MessageJumpTarget = { day: string; messageId: string; seq: number };`（定义于 `MessageBrowser.tsx` 并导出）

  * `MessageBrowser` 新增可选属性 `jumpTarget?: MessageJumpTarget | null`：当 `jumpTarget.seq` 变化时，自动将 `day` 设为 `jumpTarget.day`、`month` 设为 `jumpTarget.day.slice(0, 7)`，并把 `focusTarget` 传给 `MessageTimeline`；

  * `MessageTimeline` 新增可选属性 `focusTarget?: { messageId: string; seq: number } | null`：

    * 当 `focusTarget` 触发时清空当前 `query` / `source` 过滤，若目标 `messageId` 已在当前 `data.items` 中则直接平滑滚动居中并高亮，否则请求 `path(undefined, false, focusTarget.messageId)` 拉取包含该消息的上下文页并居中高亮（`.is-evidence-focus` 持续高亮直到下次跳转或切换日期）；

  * `App.tsx` 在微信消息同步完成回调 `finished` 中递增 `syncCompletedSeq: number` 传给 `V2WorkspacePage`；`V2WorkspacePage` 收到新同步完成信号（或用户点击左侧顶部的「增量更新动态」按钮）时，循环调用 `POST /api/v2/pipeline/sync-digest` 直至 `role_scan.remaining === 0 && cards_remaining === 0`（支持随时点击停止），完成后静默刷新一次列表数据并保留当前 `activeId` 与草稿。

* \[ \] **Step 1: Write the failing Vitest component test**

创建 `frontend/src/features/messages/MessageTimeline.focus.test.tsx`：

1. Mock `request` 客户端，渲染 `<MessageTimeline contact={...} revision={1} day="2026-12-09" focusTarget={{ messageId: "msg_quote_1", seq: 1 }} />`；

2. 断言发出的请求 URL 包含 `day=2026-12-09` 与 `focus_id=msg_quote_1`（且不含互斥的 `date_latest=true`）；

3. 断言渲染出的 `<article data-message="msg_quote_1">` 带有 `is-evidence-focus` 高亮类名。

* \[ \] **Step 2: Run Vitest to verify it fails**

Run: `cd frontend && npx vitest run src/features/messages/MessageTimeline.focus.test.tsx`
Expected: FAIL (`focusTarget` 属性尚未支持，请求未携带 `focus_id=msg_quote_1`)

* \[ \] **Step 3: Implement evidence jump-to-message and post-sync incremental digest loop**

1. 在 `MessageTimeline.tsx` 支持 `focusTarget`：

   * 当 `focusTarget?.seq` 更新时，优先携带 `focus_id` 请求对应 `day` 的消息页（注意遵守 `api/messages.py:45` 互斥约束：传 `focus_id` 时不传 `date_latest` 或 `focus_latest`），定位滚动到 `[data-message="${focusTarget.messageId}"]` 并添加 `.is-evidence-focus`。

2. 在 `MessageBrowser.tsx` 支持 `jumpTarget?: MessageJumpTarget | null`：

   * 监听 `jumpTarget?.seq`，同步切换 `day` 与 `month`（若 `initialized.current` 尚未完成，直接将 `initialized.current = true` 以免首次日历返回覆盖跳转目标日期）。

3. 在 `V2WorkspacePage.tsx` 与 `FollowUpStudio.tsx`：

   * 将每条原话溯源渲染为可点击行（带「查看上下文 →」微提示），点击后调用 `handleJumpToEvidence(snippet)`：通过 `beijingDateFromIso(snippet.sent_at)` 计算北京时间日期，切换 `inspectorTab` 到 `"messages"` 并更新 `jumpTarget`；

   * 将原「刷新前10个」按钮升级为「增量更新动态」（执行多批次 `/api/v2/pipeline/sync-digest` 循环，按钮实时展示 `识人剩余 X · 待刷卡片 Y（点击停止）`），并在 `App.tsx` 同步完成时自动触发一轮增量更新（仅当 `settings.model.state === "configured"` 时自动触发，未配置模型时静默跳过不报错）。

4. 在 `frontend/src/styles/v2.css` 增加 `.ag-evidence-item` 悬停交互样式与 `.timeline-message.is-evidence-focus` 琥珀/蓝色边框脉冲高亮样式。

* \[ \] **Step 4: Run full frontend & backend test suites and production build**

Run:

```
pytest -q
cd frontend && npx vitest run && npm run build

```

Expected: 后端 `pytest` 全部 PASS，前端 `vitest` 全部 PASS，`npm run build` 零错误产出静态资源。

* \[ \] **Step 5: Commit**

```
git add frontend/src/features/messages/ frontend/src/features/v2/ frontend/src/app/App.tsx frontend/src/styles/v2.css
git commit -m "feat(v2): wire post-sync incremental AI digest and one-click jump from evidence snippet to message timeline"

```