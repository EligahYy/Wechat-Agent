# Schema 42 CRM Business Follow-up Agent & Lifecycle Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Upgrade the passive single-shot L2 summarizer into a 4-step tool-equipped Business Follow-up Agent with structured deal-blocker memory, dual-window pre-watermark context, multi-merchant group isolation, non-resurrecting todo completion, snooze hiding/protection, and 0-Token unconverted price-card batch pushing.

**Architecture:** SQLite advances from Schema 41 to Schema 42 by adding structured blocker & follow-up state columns on `companies` and user-snooze protection on `company_todos`. A new `src/wechat_agent/v2/business_agent.py` module runs a lock-free `<= 4`-step JSON Action ReAct loop (`search_company_messages`, `get_message_context_window`, `get_company_full_history`, `commit`) over short read-only snapshots before applying atomic short-transaction writes via `companies_service.py`, surfaced across `WorkspaceOverviewPage`, `CompanyArchivePage`, and `CompanyBentoRoom`.

**Tech Stack:** Python 3.11+ / FastAPI / SQLite3 / Pydantic v2, React 19 / TypeScript / Vite / Vitest / `motion/react`.

**Spec:** `docs/superpowers/specs/2026-12-18-crm-business-agent-and-lifecycle-design.md`

## Global Constraints

- SQLite `SCHEMA_VERSION = 42` migration must preserve all existing Schema 41 data losslessly and keep `PRAGMA busy_timeout <= 15000`.
- Zero SQLite write-transaction locks may be held across any `await` LLM HTTP call (`open_existing_db(..., readonly=True)` for context & read tools -> lock-free `await` -> short `atomic_transaction(conn)` commit).
- Every company may have **at most 1** `status = 'open'` `source = 'ai'` todo at a time (`source = 'manual'` todos remain independent).
- `operator_done` (user clicking `✓ 完成` with no new inbound merchant message) must NEVER create or keep an open AI todo with `due_date <= today` (auto-converts to `wait_and_review` with `next_review_at >= tomorrow`).
- `due_snoozed_by_user = 1` on an open todo with `due_date > today` must NOT be overwritten by Agent updates unless `[本次新增]` contains an inbound message authored by a bound contact of that company.
- In `multi_merchant_group` conversations, L1 and L2 must only wake and feed messages belonging to a specific company (authored by its bound contacts, `reply_to` its bound contacts' messages, or `@mentioning` its bound contacts).
- Pushing price cards (`POST /api/v2/campaigns/price-card-push`) and outbound-only price-card sending / bare completion must run in **0 LLM tokens** and keep cold companies in `followup_mode = 'price_card_pool'` until a merchant replies.
- All UI copy is Simplified Chinese; third Todo tab is named `破冰与价卡`.

## Review Focus

1. **Multi-merchant public group cross-talk**: When `我方` replies to Merchant A in a `multi_merchant_group` where Merchant B also belongs, Merchant B must NOT be marked dirty, must NOT have its open `reply_inquiry` / `follow_quote` todo resolved, and `search_company_messages` for Merchant B must not leak unrelated Merchant A exchanges. (Pinned in Task 2)
2. **Immediate resurrection on `✓ 完成`**: Clicking `✓ 完成` on an active `follow_quote` todo and triggering `pending_agent_trigger = 'operator_done'` when the LLM still proposes `{"mode": "todo", "due_date": today}` must convert to `wait_and_review` (`next_review_at >= tomorrow`) with 0 open today todos. (Pinned in Task 2)
3. **Snooze protection vs. inbound merchant wakeup**: Snoozing a todo via `下周` (`due_date = today + 7d`) hides it from default `GET /api/v2/todos/feed`, survives a forwarder-only group message without losing `due_date`, and automatically un-snoozes to `today` when the merchant sends a new inbound question. (Pinned in Task 1 & Task 2)
4. **Repeat-customer (`已下单`) new batch blocker & follow-up**: An `已下单` company with 2 historical `EU-FH` orders discussing a 3rd un-ordered batch with a price objection keeps `stage = '已下单'` while entering `followup_mode = 'active'`, saving `blocker_type = 'price'` and surfacing an active `follow_quote` todo. (Pinned in Task 2)
5. **`empty_delta` queue starvation**: A company whose `last_message_at > last_analyzed_at` delta contains only system/emoji noise advances `last_analyzed_at` immediately so it never re-enters `LIMIT 25` on the next cycle. (Pinned in Task 2)

---

### Task 1: Schema 42 Migration, Blocker & Single-AI-Todo / Snooze-Lock / Price-Card Push Data Layer

**Files:**
- Modify: `src/wechat_agent/storage/db.py`
- Modify: `src/wechat_agent/v2/companies_service.py`
- Modify: `src/wechat_agent/api/v2_companies.py`
- Create: `tests/test_schema42_lifecycle_and_campaigns.py`

**Interfaces:**
- Produces:
  - `VALID_BLOCKER_TYPES = {"", "price", "timeliness", "waiting_cargo", "qualification", "platform_issue", "awaiting_quote", "polite_hold", "other"}`
  - `BLOCKER_TYPE_LABELS: dict[str, str]` & `VALID_FOLLOWUP_MODES = {"active", "price_card_pool", "dormant"}`
  - `upsert_single_ai_todo(conn, account_id, company_id, *, title, kind, reason="", due_date=None, contact_id=None, evidence_msg_id=None, inbound_merchant_msg=False) -> dict[str, Any]`
  - `update_company_todo(..., park_price_card: bool = False)` and `batch_update_company_todos(..., action: Literal["dismiss", "done", "snooze", "park_price_card"])`
  - `list_todos_feed(conn, account_id, *, include_scheduled: bool = False) -> dict[str, Any]` (includes `scheduled_count`, `price_card_pool_count`, and per-item `blocker_type`, `blocker_note`, `followup_mode`, `is_scheduled`)
  - `preview_price_card_push(conn, account_id) -> dict[str, Any]` & `push_price_card_to_unconverted(conn, account_id, *, note: str = "") -> dict[str, Any]`
  - FastAPI routes: `GET /api/v2/todos/feed?include_scheduled=...`, `GET /api/v2/campaigns/price-card-preview`, `POST /api/v2/campaigns/price-card-push`

- [ ] **Step 1: Write failing tests in `tests/test_schema42_lifecycle_and_campaigns.py`** covering Schema 41->42 migration backfill, blocker edit + lock in `PATCH /api/v2/companies/{id}`, single-open-AI-todo replacement + `due_snoozed_by_user` preservation, default hiding of `due_date > today` in `list_todos_feed` (`include_scheduled=False` vs `True`), `等价卡` (`park_price_card`), and `price-card-preview` / `price-card-push` conflict rules.
- [ ] **Step 2: Run pytest to verify RED failure** (`PYTHONPATH=src pytest tests/test_schema42_lifecycle_and_campaigns.py -q`).
- [ ] **Step 3: Implement Schema 42 migration in `db.py` and service/API methods in `companies_service.py` & `v2_companies.py`**.
- [ ] **Step 4: Run pytest to verify GREEN** (`PYTHONPATH=src pytest tests/test_schema42_lifecycle_and_campaigns.py tests/test_storage.py -q`).
- [ ] **Step 5: Commit Task 1**.

### Task 2: 4-Step Bounded Business Follow-up Agent, Dual-Window Context, Multi-Group Isolation & Queue Scheduling

**Files:**
- Create: `src/wechat_agent/v2/business_agent.py`
- Modify: `src/wechat_agent/v2/rolling_engine.py`
- Modify: `src/wechat_agent/v2/auto_pipeline.py`
- Modify: `src/wechat_agent/api/v2_companies.py`
- Create: `tests/test_business_agent_v42.py`

**Interfaces:**
- Consumes: Task 1 Schema 42 columns, `VALID_BLOCKER_TYPES`, `VALID_FOLLOWUP_MODES`, `upsert_single_ai_todo`
- Produces:
  - `run_company_business_agent(database_path: Path, account_id: str, company_id: str, *, llm_caller: LlmCaller, trigger: str = "new_messages") -> dict[str, Any]`
  - `refresh_company_rolling_state(conn, account_id, company_id, *, llm_caller, trigger: str = "new_messages") -> dict[str, Any]` (delegating cleanly to the 4-step Business Agent so existing callers & `/companies/{id}/refresh` gain full Agent capabilities seamlessly)
  - Prioritized company queue in `run_company_rolling_pipeline_short_conn` (`pending_agent_trigger` -> `new_messages` -> `silence_review_due`) + single-flight wake hook on `AutoPipelineCoordinator.notify_pending_agent(account_id)`.

- [ ] **Step 1: Write failing tests in `tests/test_business_agent_v42.py`** covering:
  1. 4-step ReAct tool loop (`search_company_messages` + `get_message_context_window` + `get_company_full_history` -> `commit`) reading `company_logs` (`记结果`) and pre-watermark `[前文背景]` for a 2-char `"好的"` reply;
  2. `multi_merchant_group` isolation (our reply to Merchant A neither wakes Merchant B nor resolves Merchant B's todo);
  3. `operator_done` anti-resurrection invariant (LLM returning `due_date = today` converts to `wait_and_review` with `next_review_at >= tomorrow`);
  4. `price_card_pool` + open `campaign` todo 0-Token auto-close on our outbound WeChat message vs waking Agent when merchant replies;
  5. `已下单` repeat customer new batch blocker/todo active mode, `silence_chase_count` reset/cap (`>= 3` -> `price_card_pool`), and `empty_delta` watermark advancement.
- [ ] **Step 2: Run pytest to verify RED failure** (`PYTHONPATH=src pytest tests/test_business_agent_v42.py -q`).
- [ ] **Step 3: Implement `business_agent.py` and integrate into `rolling_engine.py`, `auto_pipeline.py`, and `v2_companies.py`**.
- [ ] **Step 4: Run full backend pytest suite to verify GREEN** (`PYTHONPATH=src pytest -q`).
- [ ] **Step 5: Commit Task 2**.

### Task 3: Frontend Follow-up Desk (`破冰与价卡`, `已排期 N`, Blocker Pills, `等价卡`, `价卡更新推进`) & Detail Blocker Editor

**Files:**
- Modify: `frontend/src/api/types.ts`
- Modify: `frontend/src/features/v2/WorkspaceOverviewPage.tsx`
- Modify: `frontend/src/features/v2/CompanyArchivePage.tsx`
- Modify: `frontend/src/features/v2/CompanyBentoRoom.tsx`
- Modify: `frontend/src/styles/v2.css`
- Modify: `frontend/src/features/v2/WorkspaceOverviewPage.test.tsx`
- Modify: `frontend/src/features/v2/CompanyBentoRoom.test.tsx`

**Interfaces:**
- Consumes: Task 1 & Task 2 `/api/v2/todos/feed?include_scheduled=...`, `/api/v2/campaigns/price-card-preview`, `/api/v2/campaigns/price-card-push`, `PATCH /api/v2/company-todos/{id}` (`park_price_card`), `PATCH /api/v2/companies/{id}` (`blocker_type`, `blocker_note`, `followup_mode`).

- [ ] **Step 1: Write failing Vitest tests in `WorkspaceOverviewPage.test.tsx` & `CompanyBentoRoom.test.tsx`** covering `破冰与价卡` tab, `已排期 N` toggle (`include_scheduled=true`), blocker pill rendering, 1-click `等价卡`, `价卡更新推进` preview+push modal, and `编辑备货画像与未下单卡点` modal in `CompanyBentoRoom`.
- [ ] **Step 2: Run Vitest to verify RED failure** (`PATH=/home/spark/.local/node24/bin:$PATH npm --prefix frontend run test:unit -- --run src/features/v2/WorkspaceOverviewPage.test.tsx src/features/v2/CompanyBentoRoom.test.tsx`).
- [ ] **Step 3: Implement TypeScript types, UI components, and styles**.
- [ ] **Step 4: Run full Vitest suite + TypeScript/Vite build to verify GREEN** (`PATH=/home/spark/.local/node24/bin:$PATH npm --prefix frontend run test:unit -- --run && PATH=/home/spark/.local/node24/bin:$PATH npm --prefix frontend run build`).
- [ ] **Step 5: Commit Task 3**.

### Task 4: Playwright Live Visual Critique, Independent Whole-Branch Code Review & Verified Patch Export

**Files:**
- Export: `/working_dir/c_c48612e866f87128/artifacts/file_generation/ttl=63d/output/temu-crm-business-agent-v42.patch` (`dffad79..HEAD`)
- Export: `/working_dir/c_c48612e866f87128/artifacts/file_generation/ttl=63d/output/temu-crm-full-v42-from-main.patch` (`30a96fd..HEAD`)

- [ ] **Step 1: Render live `1440x900` 2x2 Playwright contact sheet** and inspect via `view_file` for visual alignment, contrast, and zero truncation.
- [ ] **Step 2: Dispatch fresh-context code reviewer subagent** (`dffad79..HEAD`), fix any Critical/Important findings with RED->GREEN tests, and re-run full Pytest + Vitest + Vite build.
- [ ] **Step 3: Export incremental (`dffad79..HEAD`) and full (`30a96fd..HEAD`) patches** and verify `git apply --check` & `git apply` in detached temporary worktrees at both `dffad79` and `30a96fd`.
