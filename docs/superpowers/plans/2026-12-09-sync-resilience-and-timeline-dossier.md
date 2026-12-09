# Sync Resilience, Sticky Queue & Chronological Timeline Dossier/Todos Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Eliminate false-failure sync aborts on single malformed WeChat messages, fix left-pane viewport truncation, and replace overwritten v2 summary/follow-up forms with append-only chronological demand entries (`merchant_demand_entries`) and AI-assisted follow-up todos (`merchant_todos`).

**Architecture:**
1. Source sync isolates all 5 single-message-level anomalies into `source_issues` without halting conversation pagination or failing the batch operation.
2. SQLite Schema 30 adds `merchant_demand_entries` (append-only, deduplicated by `(account_id, contact_id, dedupe_key)`) and `merchant_todos` (`suggested | open | done | dismissed`, deduplicated for AI suggestions so dismissed/done todos never resurrect).
3. Frontend splits the right inspector cleanly into 3 tabs (`跟进待办`, `备货档案`, `沟通原文`), makes `.ag-queue-pane` sticky full-viewport height, and groups demand entries by date with category filter chips and default 8-item collapse.

**Tech Stack:** Python 3.12, FastAPI, Pydantic v2, SQLite (Schema 30), React 19, TypeScript, Vite 8, Vitest.

**Spec:** `docs/superpowers/specs/2026-12-09-sync-resilience-and-timeline-dossier-design.md`

## Global Constraints
- `SCHEMA_VERSION` increments cleanly from `29` to `30` via `029_merchant_timeline_and_todos.sql` with automatic backfill of existing `next_action`/`next_follow_up_at` into `merchant_todos`.
- All date boundaries strictly use `Asia/Shanghai` (`time_utils.py` / `beijingTime.ts`).
- AI refresh (`summarizer.py`) must NEVER overwrite or delete existing `merchant_demand_entries` or resurrect `done`/`dismissed` `merchant_todos`.
- Zero unused TypeScript imports (`tsc -b` strict mode) and zero missing `ag-*` CSS classes in `v2.css`.

## Review Focus
1. Single malformed message (`message_sender_missing` or `source_message_id_unavailable`) on page 1 of a multi-page conversation must still advance to page 2 and complete the sync operation as `succeeded`.
2. Re-running AI refresh on the same merchant after the user dismissed an AI-suggested todo must NOT recreate that todo.
3. Re-running AI refresh after new messages arrive must append new `merchant_demand_entries` without deleting earlier dated entries.
4. A merchant with only a future `open` todo (`due_date > today`) lands in `scheduled`; adding an immediate/overdue `open` todo or having a `suggested` AI todo moves it to `todo`.
5. Filtering demand entries by category and toggling "展开更早的 N 条历史记录" works cleanly when a merchant has >8 entries across multiple dates.

---

### Task 1: Sync Single-Message Quarantine Resilience

**Files:**
- Modify: `src/wechat_agent/source/coverage.py` (export `QUARANTINABLE_MESSAGE_GAPS`, treat all 5 as non-blocking warnings)
- Modify: `src/wechat_agent/source/adapter.py` (advance `next_cursor` when gaps are subset of `QUARANTINABLE_MESSAGE_GAPS`)
- Modify: `src/wechat_agent/source/sync.py` (use `QUARANTINABLE_MESSAGE_GAPS` as `recoverable`; mark conversation complete/successful when only quarantinable gaps occur)
- Modify: `src/wechat_agent/operations/worker.py` (do not fail `action='sync'` when `result.gaps` only contains `QUARANTINABLE_MESSAGE_GAPS | WARNINGS`)
- Test: `tests/test_sync_quarantine_resilience.py`

- [ ] **Step 1**: Write failing tests in `tests/test_sync_quarantine_resilience.py` verifying multi-page conversation with `message_sender_missing` on page 1 advances to page 2, archives valid messages, quarantines invalid row into `source_issues`, counts conversation in `successful_conversations`, and passes `assess_sync` without `global_blocked`.
- [ ] **Step 2**: Implement changes in `coverage.py`, `adapter.py`, `sync.py`, `worker.py`.
- [ ] **Step 3**: Verify via `py_compile` + direct unit assertions, then commit.

---

### Task 2: Schema 30 Migration (`merchant_demand_entries` & `merchant_todos`)

**Files:**
- Create: `src/wechat_agent/storage/migrations/029_merchant_timeline_and_todos.sql`
- Modify: `src/wechat_agent/storage/db.py` (`SCHEMA_VERSION = 30`, register `(30, "029_merchant_timeline_and_todos.sql")`)
- Test: `tests/test_schema30_timeline_todos.py`

- [ ] **Step 1**: Create `029_merchant_timeline_and_todos.sql` creating `merchant_demand_entries`, `merchant_todos`, indexes, and backfilling non-empty `merchant_cards.next_action` / `next_follow_up_at` into `merchant_todos`.
- [ ] **Step 2**: Update `db.py` to `SCHEMA_VERSION = 30` and add migration tuple.
- [ ] **Step 3**: Write and run `tests/test_schema30_timeline_todos.py` verifying migration idempotency, backfill, and unique dedupe constraints directly against SQLite, then commit.

---

### Task 3: AI Incremental Append & REST APIs for Demand Timeline and Todos

**Files:**
- Modify: `src/wechat_agent/v2/summarizer.py` (extract `demand_entries` + `suggested_todos`, validate `evidence_msg_ids`, `INSERT OR IGNORE` by `dedupe_key`)
- Modify: `src/wechat_agent/api/v2_workspace.py` (compute `follow_up_status` from `merchant_todos` + 72h reply + legacy fallback; include `open_todo_count`, `suggested_todo_count`, `next_todo_title`, `next_todo_due_date` in card responses; add `GET/POST/DELETE /demand-entries` and `GET/POST/PATCH /todos`)
- Test: `tests/test_v2_timeline_and_todos.py`

- [ ] **Step 1**: Write tests in `tests/test_v2_timeline_and_todos.py` covering AI append-only demand entries, dismissed todo non-resurrection, todo status transitions (`suggested -> open -> done / dismissed`), and `follow_up_status` calculation (`todo` vs `scheduled` vs `normal`).
- [ ] **Step 2**: Implement `summarizer.py` and `api/v2_workspace.py`.
- [ ] **Step 3**: Verify via `py_compile` and pure-Python SQLite assertions, then commit.

---

### Task 4: Sticky Queue CSS + Frontend Types & Pure State Helpers

**Files:**
- Modify: `frontend/src/styles/v2.css` (sticky `.ag-queue-pane`, full-height `.ag-queue-list`, plus all new styles for `.ag-todo-*` and `.ag-demand-*`)
- Modify: `frontend/src/api/types.ts` (add `V2DemandCategory`, `V2DemandEntry`, `V2TodoStatus`, `V2MerchantTodo`, and card todo summary fields)
- Modify: `frontend/src/features/v2/workspaceState.ts` + `frontend/src/features/v2/workspaceState.test.ts` (add `groupDemandEntriesByDate` + category filtering helper and tests)

- [ ] **Step 1**: Update `types.ts`, `workspaceState.ts`, `workspaceState.test.ts`, and `v2.css`.
- [ ] **Step 2**: Verify unused imports, CSS brace balance, and Node runtime assertions, then commit.

---

### Task 5: Frontend Dual-Timeline Components (`FollowUpTodoPane` & `DemandTimelinePane`) & Workspace Wiring

**Files:**
- Create: `frontend/src/features/v2/FollowUpTodoPane.tsx`
- Create: `frontend/src/features/v2/DemandTimelinePane.tsx`
- Modify: `frontend/src/features/v2/MerchantQueuePane.tsx` (preview `next_todo_title` / `suggested_todo_count` badge)
- Modify: `frontend/src/features/v2/V2WorkspacePage.tsx` (3 clean tabs: `跟进待办`, `备货档案`, `沟通原文`; wire demand-entries and todos APIs with in-place card updates)

- [ ] **Step 1**: Create `FollowUpTodoPane.tsx` and `DemandTimelinePane.tsx`.
- [ ] **Step 2**: Update `MerchantQueuePane.tsx` and `V2WorkspacePage.tsx`.
- [ ] **Step 3**: Run full cross-file export/import audit, unused import audit, and `ag-*` CSS class audit (0 missing classes), then commit.
