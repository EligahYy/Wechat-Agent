# SQLite Write-Lock Fix & Schema 41 CRM Polish Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Eliminate `sqlite3.OperationalError: database is locked` when updating contact roles during background AI sync, restore closed-window historical `metadata_candidate` private chats to effective communication (with a silent-contact toggle in directory), split the Todo Stream into 4 scenario tabs with batch cleanup, replace free-text `常用备货信息` with Schema 41 5-field structured cargo profiles, and turn `选择日期` into a nearby anchored popover.

**Architecture:** Shorten every SQLite write transaction in `rolling_engine.py` to `< 5ms` so zero DB locks are held across `await llm_caller(...)`; upgrade SQLite to Schema 41 (`target_markets`, `preferred_channels`, `cargo_category`, `typical_volume`, `latest_quote_summary`, `cargo_locks_json`) with deterministic backfill and noise stripping; expose `/api/v2/company-todos/batch` and `hidden_silent_count` on `/api/v2/contacts/directory`; and refactor the React frontend (`MessageBrowser.tsx`, `WorkspaceOverviewPage.tsx`, `CompanyArchivePage.tsx`, `CompanyBentoRoom.tsx`, `V2IdentityDirectoryPage.tsx`).

**Tech Stack:** Python 3.11–3.13, FastAPI, SQLite (WAL, Schema 41), React 19, TypeScript, Vite, Vitest, Pytest.

**Spec:** `docs/superpowers/specs/2026-12-17-sqlite-lock-fix-and-crm-v41-design.md`

## Global Constraints

- Zero open SQLite transactions (`conn.in_transaction == False`) across any `await llm_caller(...)` in `v2/rolling_engine.py`.
- `SCHEMA_VERSION = 41` in `src/wechat_agent/storage/db.py`, keeping all docs (`README.md`, `AGENTS.md`, `docs/*.md`) aligned with `Schema 41`.
- Never surface `"近期无头程相关有效沟通"` or similar negative placeholder filler in `常用备货信息` or `rolling_memory`; empty cargo fields display `—`.
- Overdue `icebreak` / `campaign` todos must stay in `planned` (`新客破冰`), never entering `immediate` (`待回复 / 紧急`).
- Manual edits to any of the 5 structured cargo fields lock that field in `cargo_locks_json` so subsequent L2 AI runs cannot overwrite user edits.
- `.crm-calendar-popover` must anchor near `.calendar-toggle` without pushing drawer layout, without closing when clicking inside `.select-menu` Year/Month dropdowns, and must isolate `Escape` from closing `CompanyChatDrawer`.

## Review Focus

1. Concurrent `POST /api/v2/contacts/roles` executed mid-flight while `scan_incremental_conversations` or `run_company_rolling_pipeline_short_conn` is awaiting a slow `llm_caller` after updating a fast-path `conversation_watermarks` row must succeed (`200 OK`) immediately with zero `database is locked`.
2. Historical private conversation with `provenance = 'metadata_candidate'` that has `>= 1` real non-trivial message enters `collect_effective_communications` and L1 `scan_incremental_conversations`, whereas a `0`-message or system-only `metadata_candidate` stub stays excluded unless `direct_only=false`.
3. Schema 41 migration backfills the 5 structured cargo fields from existing shipments/rolling_memory, strips `"近期无头程相关有效沟通"` filler, and respects `cargo_locks_json` when L2 refreshes later.
4. Overdue `icebreak` todo (`due_date < today`) stays in `planned` (`新客破冰`) tab instead of `immediate` (`待回复 / 紧急`), and `POST /api/v2/company-todos/batch` only mutates visible/targeted todos for that `account_id`.
5. Clicking an option inside `.select-menu` (Year/Month portal popover) when `.crm-calendar-popover` is open changes the calendar month without dismissing `.crm-calendar-popover`, while clicking outside both closes `.crm-calendar-popover`.

---

### Task 1: Fix SQLite Write-Lock Hold Across LLM Calls & Fix `metadata_candidate` Private Chat Leak + Silent Contact Directory Count

**Files:**
- Modify: `src/wechat_agent/v2/rolling_engine.py`
- Modify: `src/wechat_agent/v2/company_links.py`
- Modify: `src/wechat_agent/v2/effective_comm.py`
- Modify: `src/wechat_agent/api/v2_workspace.py`
- Test: `tests/test_schema41_lock_cargo_and_tabs.py`

**Interfaces:**
- Produces:
  - `GET /api/v2/contacts/directory?account_id=<id>&direct_only=<bool>` returning `hidden_silent_count: int` alongside `counts`, `items`, `companies`, `total`.
  - Short-lock `scan_incremental_conversations` and `run_company_rolling_pipeline_short_conn` guaranteeing `conn.in_transaction is False` during every `await llm_caller(...)`.

- [ ] **Step 1: Write failing tests in `tests/test_schema41_lock_cargo_and_tabs.py` for concurrent `POST /api/v2/contacts/roles` during slow L1/L2 `llm_caller` and `metadata_candidate` private chat inclusion + `hidden_silent_count`**
- [ ] **Step 2: Run `PYTHONPATH=src pytest tests/test_schema41_lock_cargo_and_tabs.py -q` and confirm RED failure**
- [ ] **Step 3: Implement short-transaction watermark commits & connection release around `await llm_caller` in `rolling_engine.py`, transient busy retry in `company_links.py:atomic_transaction`, `metadata_candidate` message-backed admission in `effective_comm.py` + `rolling_engine.py`, and `hidden_silent_count` in `v2_workspace.py`**
- [ ] **Step 4: Run `PYTHONPATH=src pytest tests/test_schema41_lock_cargo_and_tabs.py -q` and confirm GREEN**
- [ ] **Step 5: Commit Task 1**

---

### Task 2: Schema 41 Standardized 5-Field Cargo Profile, Tabbed Todo Bucketing & Batch Todo Mutation API

**Files:**
- Modify: `src/wechat_agent/storage/db.py`
- Modify: `src/wechat_agent/v2/companies_service.py`
- Modify: `src/wechat_agent/v2/rolling_engine.py`
- Modify: `src/wechat_agent/api/v2_companies.py`
- Modify: `README.md`, `AGENTS.md`, `docs/FEATURES.md`, `docs/MAC_SETUP.md`, `docs/STATUS.md`, `docs/PRODUCT_DESIGN.md`, `docs/README.md`
- Modify: `tests/test_schema40_effective_comm_and_cleanup.py`
- Test: `tests/test_schema41_lock_cargo_and_tabs.py`

**Interfaces:**
- Produces:
  - `SCHEMA_VERSION = 41` with `companies` columns: `target_markets`, `preferred_channels`, `cargo_category`, `typical_volume`, `latest_quote_summary`, `cargo_locks_json`.
  - `CompanySummary` / `list_companies` item shape adding `cargo_profile: { target_markets, preferred_channels, cargo_category, typical_volume, latest_quote_summary }`.
  - `PATCH /api/v2/companies/{company_id}` accepting optional `target_markets`, `preferred_channels`, `cargo_category`, `typical_volume`, `latest_quote_summary` (locking edited keys in `cargo_locks_json`).
  - `list_todos_feed` keeping overdue `icebreak` / `campaign` todos in `planned`, and `POST /api/v2/company-todos/batch` (`{ account_id, todo_ids, action: "dismiss" | "done" | "snooze", due_date? }`).

- [ ] **Step 1: Add failing tests in `tests/test_schema41_lock_cargo_and_tabs.py` for Schema 40->41 backfill + filler stripping, manual cargo field locking vs L2 refresh, non-leaking `icebreak` overdue bucket, and `POST /api/v2/company-todos/batch`**
- [ ] **Step 2: Run `PYTHONPATH=src pytest tests/test_schema41_lock_cargo_and_tabs.py -q` and confirm RED failure**
- [ ] **Step 3: Implement `_migrate_v41_structured_cargo_profile`, structured cargo serialization/update/L2 extraction, `list_todos_feed` bucket fix, `/company-todos/batch` endpoint, and Schema 41 doc sync**
- [ ] **Step 4: Run `PYTHONPATH=src pytest -q` and confirm entire backend suite is GREEN**
- [ ] **Step 5: Commit Task 2**

---

### Task 3: Frontend Anchored Calendar Popover, 4-Tab Todo Stream + Batch Cleanup, Structured Cargo Slots & Silent-Contact Toggle

**Files:**
- Modify: `frontend/src/api/types.ts`
- Modify: `frontend/src/features/messages/MessageBrowser.tsx`
- Modify: `frontend/src/features/v2/WorkspaceOverviewPage.tsx`
- Modify: `frontend/src/features/v2/CompanyArchivePage.tsx`
- Modify: `frontend/src/features/v2/CompanyBentoRoom.tsx`
- Modify: `frontend/src/features/v2/V2IdentityDirectoryPage.tsx`
- Modify: `frontend/src/styles/v2.css`
- Modify: `docs/INTERACTION_DESIGN.md`, `docs/USER_GUIDE.md`
- Test: `frontend/src/features/messages/MessageBrowser.modal.test.tsx`
- Test: `frontend/src/features/v2/WorkspaceOverviewPage.test.tsx`
- Test: `frontend/src/features/v2/CompanyArchivePage.test.tsx`
- Test: `frontend/src/features/v2/CompanyBentoRoom.test.tsx`

**Interfaces:**
- Consumes: Task 1 `hidden_silent_count` & `direct_only=false`; Task 2 `cargo_profile` 5 fields, `PATCH /api/v2/companies/{company_id}` cargo fields, `GET /api/v2/todos/feed` clean buckets, and `POST /api/v2/company-todos/batch`.

- [ ] **Step 1: Update/add failing Vitest tests across `MessageBrowser.modal.test.tsx` (anchored popover positioning, `.select-menu` click retention, outside click & `Escape`), `WorkspaceOverviewPage.test.tsx` (4 scenario tabs + batch dismiss/snooze), `CompanyArchivePage.test.tsx` (structured 5-field cargo slots & `—` empty state), and `CompanyBentoRoom.test.tsx` (`编辑备货画像` modal)**
- [ ] **Step 2: Run `PATH=/home/spark/.local/node24/bin:$PATH npm --prefix frontend run test:unit -- --run` and confirm RED failures**
- [ ] **Step 3: Implement anchored calendar popover, 4-tab `WorkspaceOverviewPage` + batch bar, structured `常用备货信息` slots + `CompanyBentoRoom` cargo profile editor modal, and `含潜水/仅打招呼` toggle in `V2IdentityDirectoryPage`**
- [ ] **Step 4: Run full Vitest suite, Pytest suite, and `npm --prefix frontend run build` and confirm 100% GREEN**
- [ ] **Step 5: Commit Task 3**
