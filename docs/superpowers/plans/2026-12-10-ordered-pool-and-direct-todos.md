# 「已下单」独立分池与 AI 待办直入单列表优化 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 将「已下单」（数据库枚举 `备货中`）商家从售前促单漏斗剥离为独立的低频复购跟进池，同时取消【待确认】二段式中转池，在收紧并合并 AI/巡检生成规则后让待办直接进入单列表闭环（完成即接受、点 `×` 即拒绝防复活）。

**Architecture:** 后端通过 Schema 35（`034_ordered_pool_and_direct_todos.sql`）完成存量 `suggested` 待办平滑升级与已下单老客售前噪音清理；在 `follow_up_rules.py` 中新增 `"ordered"` 跟进状态桶并将纯 AI 无日期尽快待办排在人工待办与私聊待回之后；在 `auto_patrol.py`、`shipment_scanner.py` 与 `summarizer.py` 中全面停用 `备货中` 的售前待办生成，将未转化商家的待办收紧合并（`48h 核实未下单` 仅限 `询价中/方案对接` 且单商家合并为 1 条，LLM 单商家上限 1 条）后直接以 `status='open', source='ai'` 落库并支持动态撤回。前端将顶栏重构为 `待跟进 | 未转化商家 | 已下单 | 已暂缓`，并在 `FollowUpTodoPane.tsx` 中移除「待确认建议」中转框，合并为带 `AI` 标签与一键拒绝（`dismissed`）的单一待办列表。

**Tech Stack:** Python 3.12, FastAPI, SQLite (WAL), React 19, TypeScript 7, Lucide Icons, Vitest, Pytest.

**Spec:** `docs/superpowers/specs/2026-12-10-ordered-pool-and-direct-todos-design.md`

## Global Constraints

* 数据库枚举严格保持向后兼容：`merchant_cards.stage` 继续使用 `待破冰 / 需求沟通 / 询价中 / 方案对接 / 备货中 / 暂缓`（前端 `STAGE_LABELS` 映射为 `新建联 / 聊需求 / 已报价 / 待下单 / 已下单 / 已暂缓`）；`merchant_todos.status` 表结构保留 `('suggested', 'open', 'done', 'dismissed')` 约束。

* 头程渠道固定为 `海运` / `班列` / `卡航`；平台发货单号正则固定为 `EU-FH[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*`。

* 遵守零时间窗漏跟反目标：严禁引入 7 天 / 14 天过期丢弃逻辑；仅对 `备货中 / 暂缓 / 无效` 停止生成售前 AI 待办。

* 严格保护人工数据：`clear_presales_ai_todos`、自动撤回及 LLM 动态收敛仅允许删除 `status IN ('open', 'suggested') AND source = 'ai'` 的记录，严禁删除 `source = 'manual'` 或 `status IN ('done', 'dismissed')` 的记录。

* Python 基线 3.12（`pytest` 全绿），前端基线 Node 24.14.1（`npm run test:unit` 与 `npm run build` 零类型错误、零未使用变量）。

## Review Focus

1. **商家刚扫出首单 `EU-FH` 升入 `已下单（备货中）` 时的待办清理边界**：此前在未转化阶段产生的 `verify_intent:*` / `provider_timeout:*` / `ai|*` 待办必须自动清除使商家立即迁入 `已下单` Tab，但人工手建的 `source='manual'` 待办必须保留，且带人工待办的 `已下单` 商家仍归属 `ordered` 池顶部而不混回售前 `待跟进`（由 Task 1 与 Task 2 测试固定）。

2. **同一未转化商家多批未下单意向的合并更新、拒绝防复活与新批次再触发**：同一 `询价中/方案对接` 商家出现 2 条以上满 48h `unverified_intent` 时只能存在 1 条合并 `open` 待办（`核实平台未下单（共2批）：...`）；用户点 `×` 置为 `dismissed` 后重跑巡检绝不复活，但后续出现更新 `dedupe_key` 的新意向满 48h 后必须能生成新待办（由 Task 2 测试固定）。

3. **直入 `open` 的 AI 待办在群回复或新消息重刷时的误删防护**：6h 群超时待办在服务商补回后自动撤回、以及 LLM 重刷清理旧 `ai|*` 待办时，严禁误删同商家的 `source='manual'` 待办或已勾选 `status='done'` 的历史记录（由 Task 2 与 Task 3 测试固定）。

4. **`今日与尽快` 分组内纯 AI 待办不得挤占人工待办与私聊未回**：无截止日期的纯 AI 待办商家必须进入 `待跟进 -> 今日与尽快`，且排序严格排在 `已逾期 -> 今日到期 -> 人工尽快待办 -> 72h 私聊待回` 之后（由 Task 1 与 Task 4 测试固定）。

5. **Schema 34 -> 35 升级对存量 `suggested` 数据的零漏跟收敛**：存量未转化商家的 `icebreak:*`、`provider_timeout:*` 与最新 1 条 `ai|*` 必须平滑升级为 `open`，存量 `备货中 / 暂缓` 的售前 `ai` 待办与旧拆分 `verify_intent:*` 被清理，`status_counts["pending_confirm"]` 恒为 `0`（由 Task 1 测试固定）。

## File Structure

* **Task 1 — Schema 35 迁移、「已下单」状态桶与优先级排序后端底座**

  * Create: `src/wechat_agent/storage/migrations/034_ordered_pool_and_direct_todos.sql` — Schema 35 数据迁移脚本。

  * Modify: `src/wechat_agent/storage/db.py` — `SCHEMA_VERSION = 35` 并注册 `(35, "034_ordered_pool_and_direct_todos.sql")`。

  * Modify: `src/wechat_agent/v2/follow_up_rules.py` — 新增 `"ordered"` 状态桶、`clear_presales_ai_todos` 辅助函数、「已下单」低频复购徽章与排序、以及纯 AI 尽快待办后置优先级。

  * Modify: `src/wechat_agent/api/v2_workspace.py` — 卡片新增 `last_order_date` / `manual_open_todo_count` / `ai_open_todo_count`，`status_counts` 增加 `unconverted` 与 `ordered`，`patch_v2_merchant` 切入 `备货中 / 暂缓` 时调用 `clear_presales_ai_todos`。

  * Test: `tests/test_ordered_pool_and_direct_todos.py`（新建）、更新 `tests/test_v2_followup_status.py`、`tests/test_paused_silence_and_schedule_order.py`、`tests/test_group_context_and_queue_priority.py`。

* **Task 2 — 0-Token 巡检直入 `open`、48h 多意向单户合并与核销自动撤回**

  * Modify: `src/wechat_agent/v2/auto_patrol.py` — 破冰与 6h 群超时直入 `open`；巡检跳过 `备货中`；`48h 核实平台未下单` 限定 `询价中 / 方案对接` 且按商家合并为单条 `open` 待办；6h 超时已回复撤回兼容 `open`。

  * Modify: `src/wechat_agent/v2/shipment_scanner.py` — `_advance_card_on_new_order` 推进至 `备货中` 时调用 `clear_presales_ai_todos`；`reconcile_single_unverified_intent` 核销后清理未完成 `verify_intent:%` AI 待办。

  * Modify: `src/wechat_agent/api/v2_workspace.py` — `resolve_demand_entry` 与 `delete_demand_entry` 在该商家无剩余 `unverified_intent` 时自动清理未完成 `verify_intent:%` AI 待办。

  * Test: `tests/test_auto_patrol_and_reconcile.py`、`tests/test_zero_msg_pollution_cleanup_and_toggle.py`。

* **Task 3 — LLM 摘要待办收紧（单户上限 1 条、禁入已下单、直入 `open` 动态收敛）**

  * Modify: `src/wechat_agent/v2/summarizer.py` — 收紧 `SUMMARIZE_PROMPT` 第 11 条（上限 1 条，`备货中/暂缓/无效` 必返 `[]`）；`_sweep_active_llm_todos` 动态清理未完成 `ai|*` `open/suggested` 待办；离开 `待破冰` 清理未完成 `icebreak:*`；`final_stage in {"备货中", "暂缓"}` 拦截落库并调用 `clear_presales_ai_todos`；未转化阶段直入 `status='open'`。

  * Test: `tests/test_summarizer_platform_todos.py`、`tests/test_v2_timeline_and_todos.py`。

* **Task 4 — 前端 4 态队列（待跟进 / 未转化商家 / 已下单 / 已暂缓）、单列表待办与文档同步**

  * Modify: `frontend/src/api/types.ts` — 更新 `V2FollowUpStatus`、`V2StatusFilter`、`V2MerchantCard` 与 `V2MerchantList`。

  * Modify: `frontend/src/features/v2/workspaceState.ts` — 拆分 `UNCONVERTED_STAGES` / `ORDERED_STAGES`，实现 `ordered` 过滤与复购排序 `compareOrderedMerchants`，调整 `scheduleSortTuple` 将纯 AI 尽快待办排在人工待办与私聊待回之后。

  * Modify: `frontend/src/features/v2/V2WorkspacePage.tsx` & `frontend/src/features/v2/MerchantQueuePane.tsx` — 顶栏切换为 `待跟进 | 未转化商家 | 已下单 | 已暂缓`，阶段筛选器在 `待跟进/未转化商家` 下仅展示前 4 阶段，名录跳转路由适配 `ordered`。

  * Modify: `frontend/src/features/v2/FollowUpTodoPane.tsx` — 移除 `待确认建议` 区块，统一为单「待办列表」（展示 `AI` 标签、`看原文` 及一键 `×` 拒绝按钮）。

  * Modify: `frontend/src/features/v2/workspaceState.test.ts`、`docs/PRODUCT_DESIGN.md`、`docs/INTERACTION_DESIGN.md`。

### Task 1: Schema 35 迁移、「已下单」状态桶与优先级排序后端底座

**Files:**

* Create: `src/wechat_agent/storage/migrations/034_ordered_pool_and_direct_todos.sql`

* Modify: `src/wechat_agent/storage/db.py:9,83-125`

* Modify: `src/wechat_agent/v2/follow_up_rules.py:1-142`

* Modify: `src/wechat_agent/api/v2_workspace.py:280-530,605-625`

* Create: `tests/test_ordered_pool_and_direct_todos.py`

* Modify: `tests/test_v2_followup_status.py`, `tests/test_paused_silence_and_schedule_order.py`, `tests/test_group_context_and_queue_priority.py`

**Interfaces:**

* Produces:

  * `SCHEMA_VERSION = 35` in `src/wechat_agent/storage/db.py`

  * `FollowUpStatus = Literal["todo", "scheduled", "normal", "ordered", "archived"]` in `src/wechat_agent/v2/follow_up_rules.py`

  * `UNCONVERTED_STAGES: tuple[str, ...] = ("待破冰", "需求沟通", "询价中", "方案对接")` in `src/wechat_agent/v2/follow_up_rules.py`

  * `clear_presales_ai_todos(conn: sqlite3.Connection, account_id: str, contact_id: str) -> int` in `src/wechat_agent/v2/follow_up_rules.py` (deletes `status IN ('open', 'suggested') AND source = 'ai'`, returns deleted rowcount)

  * `compute_follow_up_priority(..., has_manual_immediate_todo: bool = False, shipment_batch_count: int = 0, last_order_date: str | None = None) -> tuple[int, str, float]`

  * `compute_follow_up_status(*, stage: str, priority: int, next_follow_up_at: str | None = None, today: date | None = None) -> FollowUpStatus` (returns `"archived"` for `{"暂缓", "无效"}`, `"ordered"` for `"备货中"`, `"todo"` for `priority == 0`, `"scheduled"` for `due_date > today_date`, else `"normal"`)

  * `GET /api/v2/merchants` item keys added: `last_order_date: str | None`, `manual_open_todo_count: int`, `ai_open_todo_count: int`; `status_counts` keys: `{"todo": int, "scheduled": int, "unconverted": int, "ordered": int, "active": int, "archived": int, "pending_confirm": 0}`

* \[ \] **Step 1: Write failing tests in `tests/test_ordered_pool_and_direct_todos.py`**

```
from datetime import date
from wechat_agent.storage.db import SCHEMA_VERSION, migrate, open_db
from wechat_agent.v2.follow_up_rules import (
    clear_presales_ai_todos,
    compute_follow_up_priority,
    compute_follow_up_status,
)


def test_ordered_stage_always_maps_to_ordered_bucket_with_repurchase_badges():
    today = date(2026, 12, 10)
    # 1) Ordered merchant with new unverified intent floats above plain repeat customers
    p_intent, badge_intent, sk_intent = compute_follow_up_priority(
        stage="备货中",
        awaiting_reply=True,
        private_awaiting_reply=True,
        silent_hours=2.0,
        has_messages=True,
        today=today,
        unverified_intent_count=2,
        shipment_batch_count=3,
        last_order_date="2026-12-01",
    )
    assert compute_follow_up_status(stage="备货中", priority=p_intent, today=today) == "ordered"
    assert badge_intent == "新意向 2批未见单"

    # 2) Ordered merchant without unverified intent shows days since last order & batch count
    p_old, badge_old, sk_old = compute_follow_up_priority(
        stage="备货中",
        awaiting_reply=False,
        silent_hours=48.0,
        has_messages=True,
        today=today,
        shipment_batch_count=4,
        last_order_date="2026-11-20",
    )
    assert badge_old == "上次下单 20天前 · 共4单"
    assert (p_intent, sk_intent) < (p_old, sk_old)

    # 3) Ordered merchant with manual open todo stays in 'ordered' pool at top
    p_manual, badge_manual, sk_manual = compute_follow_up_priority(
        stage="备货中",
        awaiting_reply=False,
        silent_hours=10.0,
        has_messages=True,
        today=today,
        open_todo_count=1,
        has_immediate_todo=True,
        has_manual_immediate_todo=True,
        shipment_batch_count=1,
        last_order_date="2026-12-08",
    )
    assert compute_follow_up_status(stage="备货中", priority=p_manual, today=today) == "ordered"
    assert badge_manual == "复购待跟进"
    assert (p_manual, sk_manual) < (p_intent, sk_intent)


def test_ai_only_immediate_todo_ranks_below_manual_and_private_awaiting():
    today = date(2026, 12, 10)
    p_man, _, sk_man = compute_follow_up_priority(
        stage="询价中", awaiting_reply=False, silent_hours=12.0, has_messages=True,
        today=today, open_todo_count=1, has_immediate_todo=True, has_manual_immediate_todo=True,
    )
    p_priv, _, sk_priv = compute_follow_up_priority(
        stage="询价中", awaiting_reply=True, private_awaiting_reply=True, silent_hours=5.0,
        has_messages=True, today=today,
    )
    p_ai, badge_ai, sk_ai = compute_follow_up_priority(
        stage="询价中", awaiting_reply=False, silent_hours=5.0, has_messages=True,
        today=today, open_todo_count=1, has_immediate_todo=True, has_manual_immediate_todo=False,
    )
    assert p_man == p_priv == p_ai == 0
    assert badge_ai == "AI待办 1项"
    assert sk_man < sk_priv < sk_ai

```

Also add a migration test `test_schema35_migration_promotes_unconverted_and_cleans_ordered(tmp_path)` in `tests/test_ordered_pool_and_direct_todos.py` asserting:

* `SCHEMA_VERSION == 35`;

* upgrading a Schema 34 DB deletes `source='ai', status IN ('open', 'suggested')` on `备货中` while keeping `source='manual'` and `status='done'`/`'dismissed'`;

* deletes legacy `status='suggested' AND dedupe_key LIKE 'verify_intent:%'` on unconverted merchants;

* promotes surviving unconverted `suggested` (`icebreak:*`, `provider_timeout:*`, and newest 1 `ai|*`) to `status='open'`.

* \[ \] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_ordered_pool_and_direct_todos.py -v`
Expected: FAIL with `ImportError: cannot import name 'clear_presales_ai_todos'` / `SCHEMA_VERSION == 34`.

* \[ \] **Step 3: Create migration `034_ordered_pool_and_direct_todos.sql` and update `db.py`, `follow_up_rules.py`, and `v2_workspace.py`**

1. Create `src/wechat_agent/storage/migrations/034_ordered_pool_and_direct_todos.sql`:

   * Delete `merchant_todos` where `status IN ('open', 'suggested') AND source = 'ai'` and `(account_id, contact_id)` belongs to `merchant_cards` with `stage IN ('备货中', '暂缓', '无效')`.

   * Delete `merchant_todos` where `status = 'suggested' AND COALESCE(dedupe_key, '') LIKE 'verify_intent:%'`.

   * Delete excess older `status = 'suggested' AND source = 'ai' AND COALESCE(dedupe_key, '') LIKE 'ai|%'` keeping only the single row with max `(created_at, todo_id)` per `(account_id, contact_id)`.

   * `UPDATE merchant_todos SET status = 'open' WHERE status = 'suggested'`.

2. In `src/wechat_agent/storage/db.py`: set `SCHEMA_VERSION = 35` and append `(35, "034_ordered_pool_and_direct_todos.sql")` to `_MIGRATIONS`.

3. In `src/wechat_agent/v2/follow_up_rules.py`:

   * Implement `clear_presales_ai_todos(conn, account_id, contact_id) -> int`.

   * Add `stage == "备货中"` branch right after `stage in {"暂缓", "无效"}`:

     * If `(due_date is not None and due_date <= today_date) or has_immediate_todo`: return `(2, "复购待跟进", -5000.0)`

     * If `unverified_intent_count > 0`: return `(2, f"新意向 {unverified_intent_count}批未见单", -2000.0 - unverified_intent_count)`

     * If `due_date is not None and due_date > today_date`: `days_until = (due_date - today_date).days`; return `(3, f"{days_until}天后回访", float(days_until))`

     * Parse `last_order_date`: if valid, `days_since = max(0, (today_date - last_order).days)`, label `f"今日下单 · 共{shipment_batch_count}单"` when `days_since == 0` else `f"上次下单 {days_since}天前 · 共{shipment_batch_count}单"`, sort key `-float(days_since)`; otherwise `(3, f"已下单 · 共{shipment_batch_count}单" if shipment_batch_count else "已下单", h)`.

   * For unconverted stages (`P0`):

     * Overdue: `(0, f"已逾期 {overdue_days}天", -10000.0 - overdue_days)`

     * Today: `(0, "今日待办", -5000.0)`

     * `has_manual_immediate_todo`: `(0, f"待办 {open_todo_count}项", -4000.0)`

     * `eff_private_awaiting and h <= 72`: `(0, f"{prefix} {fmt_days_or_hours(h)}", -3000.0 + h)`

     * `has_immediate_todo` (AI-only): `(0, f"AI待办 {open_todo_count}项", -1000.0 + min(h, 999.0))`

4. In `src/wechat_agent/api/v2_workspace.py`:

   * Query `MAX(CASE WHEN order_status = 'ordered' THEN event_date ELSE NULL END) AS last_order_date` alongside `batch_cnt` and `intent_cnt`.

   * Compute `manual_open_todo_count`, `ai_open_todo_count`, and `has_manual_immediate_todo = any(t["source"] == "manual" and not (t["due_date"] or "").strip() for t in open_todos)`.

   * Populate `status_counts` (`unconverted` counts `current_stage in UNCONVERTED_STAGES`, `ordered` counts `st == "ordered"`, `todo` / `scheduled` only count unconverted merchants, `pending_confirm` stays `0`, `active` remains `unconverted + ordered` for legacy callers).

   * Add `stage == "unconverted"` filter support in `list_v2_merchants` (`current_stage in UNCONVERTED_STAGES`) and `stage == "ordered"` (`current_stage == "备货中"`).

   * In `patch_v2_merchant`, when `stage in {"备货中", "暂缓"}`, call `clear_presales_ai_todos(conn, body.account_id, contact_id)`.

5. Update outdated `pending_confirm` assertions in `tests/test_v2_followup_status.py`, `tests/test_paused_silence_and_schedule_order.py`, and `tests/test_group_context_and_queue_priority.py` to match the direct-open & `ordered` rules.

* \[ \] **Step 4: Run backend status and migration tests to verify they pass**

Run: `pytest tests/test_ordered_pool_and_direct_todos.py tests/test_v2_followup_status.py tests/test_paused_silence_and_schedule_order.py tests/test_group_context_and_queue_priority.py -v`
Expected: PASS

* \[ \] **Step 5: Commit**

```
git add src/wechat_agent/storage/migrations/034_ordered_pool_and_direct_todos.sql src/wechat_agent/storage/db.py src/wechat_agent/v2/follow_up_rules.py src/wechat_agent/api/v2_workspace.py tests/test_ordered_pool_and_direct_todos.py tests/test_v2_followup_status.py tests/test_paused_silence_and_schedule_order.py tests/test_group_context_and_queue_priority.py
git commit -m "feat(v2): isolate ordered merchant pool and add schema 35 direct-todo rules"

```

### Task 2: 0-Token 巡检直入 `open`、48h 多意向单户合并与核销自动撤回

**Files:**

* Modify: `src/wechat_agent/v2/auto_patrol.py:150-535`

* Modify: `src/wechat_agent/v2/shipment_scanner.py:60-140`

* Modify: `src/wechat_agent/api/v2_workspace.py:1079-1201`

* Modify: `tests/test_auto_patrol_and_reconcile.py`, `tests/test_zero_msg_pollution_cleanup_and_toggle.py`

**Interfaces:**

* Consumes: `clear_presales_ai_todos(conn, account_id, contact_id) -> int` from `src/wechat_agent/v2/follow_up_rules.py`

* Produces:

  * `withdraw_open_verify_intent_todos_if_clear(conn: sqlite3.Connection, account_id: str, contact_id: str) -> int` in `src/wechat_agent/v2/shipment_scanner.py` (deletes `status IN ('open', 'suggested') AND source = 'ai' AND COALESCE(dedupe_key, '') LIKE 'verify_intent:%'` when the merchant has 0 remaining `order_status = 'unverified_intent' AND category = '备货意向'` rows)

  * `admit_private_contacts` & `seed_new_merchant_icebreaks` write `status = 'open', source = 'ai'`

  * `run_preshipment_patrol`:

    * skips `stage IN ('备货中', '暂缓', '无效')` across all patrol rules;

    * restricts 48h `verify_intent` creation strictly to `mc.stage IN ('询价中', '方案对接')`;

    * merges multiple qualifying 48h `unverified_intent` rows per merchant into at most **1** `status = 'open'` todo (`核实平台未下单：{summary[:35]}` for 1 batch, `核实平台未下单（共{n}批）：{latest_summary[:30]}` for `n >= 2`, `dedupe_key = f"verify_intent:{latest_row['dedupe_key']}"`);

    * creates `provider_timeout:{msg_id}` with `status = 'open', source = 'ai'`, and withdraws `status IN ('open', 'suggested') AND source = 'ai' AND dedupe_key LIKE 'provider_timeout:%'` once answered.

* \[ \] **Step 1: Write failing tests in `tests/test_auto_patrol_and_reconcile.py`**

Add tests covering:

1. `test_patrol_skips_ordered_merchants_and_new_order_clears_presales_ai_todos`:

   * A merchant in `'方案对接'` has open `provider_timeout:m1` (`source='ai'`), open `verify_intent:d1` (`source='ai'`), and open `"下周回访二批计划"` (`source='manual'`).

   * New message `"已下平台单 EU-FH26121099"` runs through `backfill_merchant_shipments`: merchant advances to `'备货中'`, both `source='ai'` open todos are deleted, the `source='manual'` todo remains `'open'`, and subsequent `run_preshipment_patrol` creates `0` todos for this `'备货中'` merchant even if another 48h `unverified_intent` or 6h group inquiry exists.

2. `test_patrol_merges_multiple_48h_intents_and_respects_dismissed_until_newer_batch`:

   * Merchant in `'询价中'` has 2 `unverified_intent` rows aged 72h (`d_old`, `d_new`) and merchant in `'待破冰'` has 1 `unverified_intent` aged 72h.

   * `run_preshipment_patrol` ignores `'待破冰'`, creates **1** `status='open'` todo on the `'询价中'` merchant titled `"核实平台未下单（共2批）：..."` with `dedupe_key == f"verify_intent:{d_new}"`.

   * User dismisses that todo (`status = 'dismissed'`). Re-running `run_preshipment_patrol` creates `0` todos.

   * A third `unverified_intent` (`d_third`) arrives and ages 49h: `run_preshipment_patrol` creates **1** new `open` todo anchored to `verify_intent:{d_third}`.

   * Resolving all remaining `unverified_intent` entries via `PATCH /api/v2/merchants/{cid}/demand-entries/{eid}` (`action="external"` / `"cancelled"` / `"convert"`) automatically deletes the open `verify_intent:*` AI todo.

3. `test_provider_timeout_creates_open_todo_and_withdraws_only_ai_todo_when_answered`:

   * 6h unanswered group inquiry creates `status='open', source='ai'` todo; responder reply at 7h deletes that `open` AI todo while leaving manual open todos and `'done'` todos untouched.

* \[ \] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_auto_patrol_and_reconcile.py -v`
Expected: FAIL on `status == 'suggested'`, multiple `verify_intent` rows created, and `'备货中'` not skipped.

* \[ \] **Step 3: Implement patrol merging, direct-`open` insertion, and order/intent cleanup**

1. In `src/wechat_agent/v2/shipment_scanner.py`:

   * Implement `withdraw_open_verify_intent_todos_if_clear(conn, account_id, contact_id) -> int`.

   * Call `clear_presales_ai_todos(conn, account_id, contact_id)` inside `_advance_card_on_new_order` after updating `stage = '备货中'`.

   * Update `reconcile_single_unverified_intent` to delete `status IN ('open', 'suggested') AND source = 'ai'` matching `verify_intent:{target['dedupe_key']}` and call `withdraw_open_verify_intent_todos_if_clear`.

2. In `src/wechat_agent/api/v2_workspace.py`:

   * Call `withdraw_open_verify_intent_todos_if_clear(conn, body.account_id, contact_id)` (and `account_id` in `delete_demand_entry`) before `conn.commit()` in `resolve_demand_entry` and `delete_demand_entry`.

3. In `src/wechat_agent/v2/auto_patrol.py`:

   * Change `'suggested'` to `'open'` in `admit_private_contacts` and `seed_new_merchant_icebreaks`.

   * In `run_preshipment_patrol`:

     * Expand `muted_invalid` query to `stage IN ('备货中', '暂缓', '无效')`.

     * Join `merchant_cards mc` in the 48h `intents` query and filter `mc.stage IN ('询价中', '方案对接')`.

     * Group qualifying aged (`>= 48h`, without later `ordered` EU-FH batch) rows per `cid` sorted by `(event_date DESC, created_at DESC)`. For each `cid`:

       * Compute `latest = group[0]`, `target_key = f"verify_intent:{latest['dedupe_key']}"`, `title = f"核实平台未下单：{summary[:35]}"` if `len(group) == 1` else `f"核实平台未下单（共{len(group)}批）：{summary[:30]}"`.

       * Query existing `merchant_todos` for `cid` with `COALESCE(dedupe_key, '') LIKE 'verify_intent:%'` plus `dismissed` `evidence_msg_id`s:

         * If `target_key` already exists with `status IN ('done', 'dismissed')` or `latest_ev_id in dismissed_msg_ids`: skip.

         * Else if an `open` (or `suggested`) `verify_intent:%` row exists for `cid`: `UPDATE` that single row's `title`, `status='open'`, `evidence_msg_id`, `dedupe_key=target_key`, `updated_at=now_str` in place (delete any extra legacy open `verify_intent:%` rows if >1).

         * Else `INSERT OR IGNORE` 1 row with `status='open', source='ai', dedupe_key=target_key`.

     * Update Rule 2 (provider timeout auto-withdraw) to select and delete `status IN ('open', 'suggested') AND source = 'ai' AND COALESCE(dedupe_key, '') LIKE 'provider_timeout:%'`.

     * Update Rule 3 (6h group inquiry timeout) to insert with `status = 'open', source = 'ai'`.

4. Update assertions in `tests/test_auto_patrol_and_reconcile.py` and `tests/test_zero_msg_pollution_cleanup_and_toggle.py` where `'suggested'` was previously expected for patrol todos.

* \[ \] **Step 4: Run patrol and shipment scanner tests to verify they pass**

Run: `pytest tests/test_auto_patrol_and_reconcile.py tests/test_shipment_scanner.py tests/test_zero_msg_pollution_cleanup_and_toggle.py -v`
Expected: PASS

* \[ \] **Step 5: Commit**

```
git add src/wechat_agent/v2/auto_patrol.py src/wechat_agent/v2/shipment_scanner.py src/wechat_agent/api/v2_workspace.py tests/test_auto_patrol_and_reconcile.py tests/test_zero_msg_pollution_cleanup_and_toggle.py
git commit -m "feat(v2): emit direct-open patrol todos, merge 48h intents, and skip ordered stage"

```

### Task 3: LLM 摘要待办收紧（单户上限 1 条、禁入已下单、直入 `open` 动态收敛）

**Files:**

* Modify: `src/wechat_agent/v2/summarizer.py:80-90,331-345,429-435,610-665`

* Modify: `tests/test_summarizer_platform_todos.py`, `tests/test_v2_timeline_and_todos.py`

**Interfaces:**

* Consumes: `clear_presales_ai_todos(conn, account_id, contact_id) -> int` from `src/wechat_agent/v2/follow_up_rules.py`

* Produces:

  * `_sweep_active_llm_todos(conn: sqlite3.Connection, account_id: str, contact_id: str) -> None` in `src/wechat_agent/v2/summarizer.py` (deletes `status IN ('open', 'suggested') AND source = 'ai' AND COALESCE(dedupe_key, '') LIKE 'ai|%'`)

  * `_persist_refresh`:

    * cleans `status IN ('open', 'suggested') AND source = 'ai' AND COALESCE(dedupe_key, '') LIKE 'icebreak:%'` when `final_stage != "待破冰"`;

    * when `final_stage in {"备货中", "暂缓"}`: calls `clear_presales_ai_todos` and inserts `0` todos (while still persisting `demand_entries` for `"备货中"`);

    * when `final_stage in {"待破冰", "需求沟通", "询价中", "方案对接"}`: persists at most `parsed.suggested_todos[:1]` with `status = 'open', source = 'ai'`, skipping `ev_mid in dismissed_msg_ids`.

* \[ \] **Step 1: Write failing tests in `tests/test_summarizer_platform_todos.py`**

Add tests asserting:

1. `test_summarizer_caps_direct_open_llm_todo_at_one_and_sweeps_stale_ai_open_todo`:

   * When LLM returns 2 `suggested_todos` for an unconverted `'询价中'` merchant, `_persist_refresh` inserts only **1** todo with `status == 'open'` and `source == 'ai'`.

   * On a subsequent message refresh where LLM returns `suggested_todos: []` (issue resolved), the prior `ai|*` `open` todo is swept away, while `source == 'manual'` `open` todos, `provider_timeout:*` `open` todos, and `status == 'done'` / `'dismissed'` todos remain intact.

2. `test_summarizer_blocks_todos_for_ordered_merchants_while_recording_new_demand_intent`:

   * For a `'备货中'` merchant with a new chat batch plan (no `EU-FH` order number yet), `_persist_refresh` saves the new `备货意向` (`unverified_intent`) into `merchant_demand_entries`, clears any pre-existing `source='ai'` open todos, and inserts **0** todos even if the mock LLM returned a non-empty `suggested_todos` array.

3. `test_summarizer_clears_open_icebreak_todo_once_stage_advances_past_icebreak`:

   * Advancing from `'待破冰'` to `'需求沟通'` automatically removes the uncompleted `icebreak:{cid}` `open` todo.

* \[ \] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_summarizer_platform_todos.py tests/test_v2_timeline_and_todos.py -v`
Expected: FAIL (`len(todos) == 2`, `status == 'suggested'`, and `'备货中'` still writes LLM todos).

* \[ \] **Step 3: Update `SUMMARIZE_PROMPT` and `_persist_refresh` in `src/wechat_agent/v2/summarizer.py`**

1. Update `SUMMARIZE_PROMPT` rule 11:

   * Change `(数组，0~2 条)` to `(数组，0~1 条，最多只允许输出当前最关键的 1 条)`.

   * Add explicit rule: `若当前 stage 判定为“备货中”、“暂缓”或“无效”，suggested_todos 必须返回空数组 []！`

2. In `_prepare_refresh` (lines 301-307): exclude `COALESCE(dedupe_key, '') LIKE 'ai|%'` from `open_todos` injected as `【已有待执行待办（勿重复生成）】` (so `_sweep_active_llm_todos` can cleanly re-evaluate whether an uncompleted LLM todo is still unresolved on the new transcript without self-suppressing an genuinely still-open platform blocker, while manual todos and patrol todos remain injected to prevent duplication!).

3. Replace `_sweep_unconfirmed_ai_todos` with `_sweep_active_llm_todos` (`status IN ('open', 'suggested') AND source = 'ai' AND COALESCE(dedupe_key, '') LIKE 'ai|%'`).

4. In `_persist_refresh`:

   * Expand the `final_stage != "待破冰"` cleanup to `status IN ('open', 'suggested') AND source = 'ai' AND COALESCE(dedupe_key, '') LIKE 'icebreak:%'`.

   * If `final_stage in {"备货中", "暂缓"}`: call `clear_presales_ai_todos(conn, key.account_id, key.contact_id)`.

   * Else: iterate `parsed.suggested_todos[:1]`, skip `ev_mid in dismissed_msg_ids`, and `INSERT OR IGNORE` with `status = 'open', source = 'ai'`.

5. Update existing expectations in `tests/test_summarizer_platform_todos.py` and `tests/test_v2_timeline_and_todos.py` from `'suggested'` to `'open'`.

* \[ \] **Step 4: Run full Python test suite to verify zero regressions**

Run: `pytest -q`
Expected: ALL backend tests PASS.

* \[ \] **Step 5: Commit**

```
git add src/wechat_agent/v2/summarizer.py tests/test_summarizer_platform_todos.py tests/test_v2_timeline_and_todos.py
git commit -m "feat(v2): cap llm direct-open todos at 1 and silence ordered stage todos"

```

### Task 4: 前端 4 态队列（待跟进 / 未转化商家 / 已下单 / 已暂缓）、单列表待办与文档同步

**Files:**

* Modify: `frontend/src/api/types.ts:115-178`

* Modify: `frontend/src/features/v2/workspaceState.ts:18-360`

* Modify: `frontend/src/features/v2/V2WorkspacePage.tsx:150-205,668-785`

* Modify: `frontend/src/features/v2/MerchantQueuePane.tsx:43-85`

* Modify: `frontend/src/features/v2/FollowUpTodoPane.tsx:40-382`

* Modify: `frontend/src/features/v2/workspaceState.test.ts`

* Modify: `docs/PRODUCT_DESIGN.md`, `docs/INTERACTION_DESIGN.md`

**Interfaces:**

* Consumes: `GET /api/v2/merchants` from Task 1 (`follow_up_status: "todo" | "scheduled" | "normal" | "ordered" | "archived"`, `status_counts: { todo, scheduled, unconverted, ordered, active, archived, pending_confirm? }`, `last_order_date`, `manual_open_todo_count`, `ai_open_todo_count`).

* Produces:

  * `V2FollowUpStatus = "todo" | "scheduled" | "normal" | "ordered" | "archived"` in `frontend/src/api/types.ts`

  * `V2StatusFilter = "todo" | "unconverted" | "ordered" | "archived"` in `frontend/src/api/types.ts`

  * `UNCONVERTED_STAGES: V2Stage[] = ["待破冰", "需求沟通", "询价中", "方案对接"]` and `ORDERED_STAGES: V2Stage[] = ["备货中"]` in `frontend/src/features/v2/workspaceState.ts`

  * `compareOrderedMerchants(a: V2MerchantCard, b: V2MerchantCard, todayStr: string): number` in `frontend/src/features/v2/workspaceState.ts`

* \[ \] **Step 1: Write failing unit tests in `frontend/src/features/v2/workspaceState.test.ts`**

Update and add tests asserting:

1. `inferFollowUpStatus` maps `stage: "备货中"` strictly to `"ordered"`, `stage: "暂缓"` to `"archived"`, and unconverted stages to `"todo" | "scheduled" | "normal"`.

2. `filterMerchants`:

   * `statusFilter: "todo"` excludes `stage: "备货中"` and `stage: "暂缓"`, returning only unconverted `todo + scheduled` merchants;

   * `statusFilter: "unconverted"` returns all 4 pre-order stages (`待破冰 / 需求沟通 / 询价中 / 方案对接`) and excludes `备货中` & `暂缓`;

   * `statusFilter: "ordered"` returns only `stage: "备货中"`, sorted in order: manual open/due follow-up -> `unverified_intent_count > 0` -> oldest `last_order_date` first;

   * `groupTodoMerchantsBySchedule` places unconverted merchants with AI-only immediate todos (`ai_open_todo_count: 1, manual_open_todo_count: 0, awaiting_reply: false`) inside `today` (`今日与尽快`), strictly after overdue, due-today, manual immediate todos, and private awaiting reply.

3. `mergeMerchantList` recomputes `status_counts` with `{ todo, scheduled, unconverted, ordered, active, archived, pending_confirm: 0 }`.

* \[ \] **Step 2: Run frontend unit tests to verify they fail**

Run: `npm --prefix frontend run test:unit -- --run`
Expected: FAIL on new `V2StatusFilter` values (`"unconverted"`, `"ordered"`) and `compareOrderedMerchants`.

* \[ \] **Step 3: Implement 4-pool frontend state, top command tabs, ordered card preview, unified `FollowUpTodoPane`, and docs**

1. `frontend/src/api/types.ts`:

   * Update `V2FollowUpStatus = "todo" | "scheduled" | "normal" | "ordered" | "archived"`.

   * Update `V2StatusFilter = "todo" | "unconverted" | "ordered" | "archived"`.

   * Add optional `last_order_date?: string | null`, `manual_open_todo_count?: number`, `ai_open_todo_count?: number` to `V2MerchantCard`.

   * Update `V2MerchantList["status_counts"]` to `{ todo: number; scheduled: number; unconverted: number; ordered: number; active: number; archived: number; pending_confirm?: number }`.

2. `frontend/src/features/v2/workspaceState.ts`:

   * Export `UNCONVERTED_STAGES` and `ORDERED_STAGES` (keeping `PIPELINE_STAGES = [...UNCONVERTED_STAGES, ...ORDERED_STAGES]` for the right-pane inline stage switcher).

   * In `inferFollowUpStatus`: right after `archived`, add `if (card.stage === "备货中") return "ordered";`.

   * In `scheduleSortTuple`: split immediate open todos into `[2, -(card.manual_open_todo_count ?? 1)]` when `(card.manual_open_todo_count ?? (card.ai_open_todo_count ? 0 : card.open_todo_count ?? 0)) > 0`, `[3, card.silent_hours ?? 999999]` for `status === "todo" && card.awaiting_reply`, `[4, -(card.ai_open_todo_count ?? 1)]` for AI-only immediate todos, and `[5, diff]` for future `diff > 0`.

   * Implement `compareOrderedMerchants(a, b, todayStr)` and invoke it in `filterMerchants` when `opts.statusFilter === "ordered"`.

   * Update `formatCompactScheduleTag`: when `card.stage === "备货中"`, return `{ text: card.follow_up_badge || "已下单", tone: (card.open_todo_count ?? 0) > 0 || (card.unverified_intent_count ?? 0) > 0 ? "today" : "muted" }`.

   * Update `matchesFilter` & `recomputeCounts` for `"unconverted"` and `"ordered"`.

3. `frontend/src/features/v2/V2WorkspacePage.tsx` & `MerchantQueuePane.tsx`:

   * Remove initial fallback to `"pending_confirm"`; if `totalTodo === 0 && result.status_counts.unconverted > 0`, keep `"todo"` or fall back cleanly only when requested.

   * Update `focusContactId` effect: `"暂缓" | "无效"` -> `"archived"`, `"备货中"` -> `"ordered"`, else -> `"unconverted"`.

   * Set `statusTabs` to:

     * `{ value: "todo", label: "待跟进", count: combinedTodoCount }`

     * `{ value: "unconverted", label: "未转化商家", count: statusCounts.unconverted }`

     * `{ value: "ordered", label: "已下单", count: statusCounts.ordered }`

     * `{ value: "archived", label: "已暂缓", count: statusCounts.archived }`

   * Set `availableStages` to `UNCONVERTED_STAGES` when `statusFilter === "todo" || statusFilter === "unconverted"` (hide stage filter dropdown when `statusFilter === "ordered" || statusFilter === "archived"` and reset `stageFilter` to `"all"` on tab switch).

   * Set `queueHeading` to `"跟进日程"` (`todo`), `"未转化商家"` (`unconverted`), `"已下单老客"` (`ordered`), `"已暂缓"` (`archived`).

   * In `MerchantQueuePane.tsx`, for `m.stage === "备货中"`, prefer `m.next_todo_title` -> `(m.unverified_intent_count ? "有新备货意向待核实单号，点击查看备货档案" : "")` -> `m.goods_summary || m.route_quote || m.summary`.

4. `frontend/src/features/v2/FollowUpTodoPane.tsx`:

   * Remove `suggestedTodos` staging block completely; unify active items into `activeTodos = todos.filter((t) => t.status === "open" || t.status === "suggested")` under header **`待办列表（{activeTodos.length}）`**.

   * On each item: keep completion checkbox + inline completion note input; when `t.source === "ai"`, show `<span className="ag-todo-ai-tag">AI</span>` badge, `看原文` button (if `t.evidence_snippet`), and right-side reject button (`拒绝` / `<X size={14} />` with `aria-label="拒绝此 AI 待办"` calling `handleAction(t.todo_id, { status: "dismissed" })`).

5. Update `docs/PRODUCT_DESIGN.md` and `docs/INTERACTION_DESIGN.md` to document Schema 35, the 4 top queues (`待跟进 / 未转化商家 / 已下单 / 已暂缓`), and the direct-open single-list AI todo lifecycle.

* \[ \] **Step 4: Run frontend unit tests, TypeScript build, and full backend pytest**

Run: `npm --prefix frontend run test:unit -- --run && npm --prefix frontend run build && pytest -q`
Expected: ALL Vitest suites PASS, `tsc -b && vite build` succeeds with 0 errors, and `pytest -q` passes 100%.

* \[ \] **Step 5: Commit**

```
git add frontend/src/api/types.ts frontend/src/features/v2/workspaceState.ts frontend/src/features/v2/workspaceState.test.ts frontend/src/features/v2/V2WorkspacePage.tsx frontend/src/features/v2/MerchantQueuePane.tsx frontend/src/features/v2/FollowUpTodoPane.tsx docs/PRODUCT_DESIGN.md docs/INTERACTION_DESIGN.md
git commit -m "feat(v2-ui): split ordered tab and unify direct-open ai todo list"

```