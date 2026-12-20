# Company-Centric Rolling-Memory & Scheme-A Bento Workspace Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Upgrade EU Desk from single-contact `direct_comm` cards (Schema 38) to an independent `company_id`-centric architecture (Schema 39) with full-message L1->L2 rolling-memory AI analysis and a Scheme-A two-level full-width Bento card workspace.

**Architecture:** Schema 39 adds clean `companies` (`cmp_<12hex>`), `company_contacts` (single `primary_contact_id`, no internal role labels), `company_shops` (flat optional `merchant_entity_id`), `company_shipments`, `company_todos`, `company_logs`, `conversation_watermarks`, and `company_merge_suggestions` tables with lossless backfill from Schema 38. A two-tier `rolling_engine.py` scans all private and group conversations incrementally by watermark (routing demand-side merchant speakers while blocking supply-side provider/internal groups from creating companies) and updates each company's `<=400`-char rolling memory, shipments, and self-resolving AI todos. The React frontend replaces the cramped split-pane with a Level-1 `WorkspaceOverviewPage` (`今日待办流` + `公司卡片库`) and a Level-2 full-width `CompanyBentoRoom` (65%/35% Bento cards + compact single-column `CompanyChatDrawer`).

**Tech Stack:** Python `>=3.11,<3.14`, FastAPI, SQLite (`SCHEMA_VERSION = 39`, zero extra PyPI dependencies), React 18, TypeScript, Vite (`Node >= 24.14.1`), Vitest + Testing Library.

**Spec:** `docs/superpowers/specs/2026-12-14-company-bento-workspace-design.md`

## Global Constraints

- Zero extra PyPI or npm runtime dependencies; keep app version `1.0.1` and increment SQLite `SCHEMA_VERSION` from `38` to `39` via `src/wechat_agent/storage/migrations/038_company_bento_workspace.sql` while keeping existing Schema 38 tables intact.
- `company_id` MUST be an independent immutable ID matching `^cmp_[0-9a-f]{12}$` (`generate_company_id()`), never concatenated from `contact_id`, `shop_id`, or `conversation_id`.
- `company_contacts` has zero internal company-role/title fields; only `companies.primary_contact_id` designates the single primary logistics contact (**主要物流沟通人**).
- Conversations/groups MUST NEVER create a `Company` row from a group title or with 0 demand-side merchant speakers; AI-detected company names MUST write to `ai_suggested_name` without overwriting `company_name`.
- Deleting a company MUST lock its bound contacts' role (default `'unknown'` or caller-specified `'provider' | 'platform' | 'unknown'`, `role_locked = 1`) and mark any 0-merchant shared group `excluded = 1` in `conversation_watermarks` so L1 sync never resurrects deleted companies.
- All company/contact selectors across the UI MUST use searchable `Combobox` inputs (zero long native `<select>` lists), and `MessageBrowser(compact=true)` MUST collapse the 280px calendar column by default.
- First release excludes Excel/CSV ledger import.

## Review Focus

1. **Deleted or provider-demoted company resurrection on next L1 scan**: When a user deletes a misclassified company (e.g. a freight forwarder or irrelevant contact) and a new message arrives in that chat/group, L1 must respect `contacts.role_locked = 1` (`role != 'merchant'`) and `conversation_watermarks.excluded = 1` and never re-create a seed company. (Pinned in Task 1 & Task 2 tests.)
2. **Primary contact unbinding / permanent contact purge fallback**: When a company's `primary_contact_id` is unbound or permanently purged via `privacy_purge.py`, `primary_contact_id` must atomically fall back to the next remaining bound contact (or `NULL` if 0 contacts remain) without dangling references. (Pinned in Task 1 test.)
3. **Manual todo & locked shipment field preservation during L2 AI refresh**: L2 AI refresh may auto-resolve obsolete `source='ai'` open todos when answered/ordered, but MUST NEVER auto-close `source='manual'` todos or overwrite shipment fields locked in `field_locks_json`, nor overwrite `company_name` directly. (Pinned in Task 2 test.)
4. **0-contact manually created company opening Chat Drawer**: Requesting `/api/contacts/company:<company_id>/message-calendar` or `/messages` on a manually created company with 0 bound contacts must return an empty 200 payload (`items: []`, `days: {}`) rather than HTTP 404 crashing `MessageBrowser`. (Pinned in Task 3 test.)
5. **Multi-company merge collision on duplicate `shop_id` / shipment `dedupe_key` / open AI todo**: Merging Company B into Company A when both contain overlapping `dedupe_key` or `order_no` must merge idempotently inside one SQLite transaction without `UNIQUE constraint failed` 500 errors. (Pinned in Task 1 & Task 3 tests.)

---

### Task 1: Schema 39 Migration & Company Domain Service (`companies_service.py`)

**Files:**
- Create: `src/wechat_agent/storage/migrations/038_company_bento_workspace.sql`
- Create: `src/wechat_agent/v2/companies_service.py`
- Modify: `src/wechat_agent/storage/db.py`
- Modify: `src/wechat_agent/v2/privacy_purge.py`
- Modify: `tests/test_schema38_five_stage_model.py`
- Modify: `tests/test_deploy_scripts_and_docs.py`
- Modify: `README.md`, `docs/FEATURES.md`, `docs/MAC_SETUP.md`, `docs/STATUS.md`
- Test: `tests/test_schema39_companies_service.py`

**Interfaces:**
- Produces in `src/wechat_agent/v2/companies_service.py`:
  - `generate_company_id() -> str` (`^cmp_[0-9a-f]{12}$`)
  - `create_company(conn, account_id, company_name, *, stage='新建联', name_confirmed=True, primary_contact_id=None, manual_note='') -> dict`
  - `ensure_seed_company_for_contact(conn, account_id, contact_id) -> str | None`
  - `update_company(conn, account_id, company_id, *, company_name=None, accept_suggested_name=False, dismiss_suggested_name=False, stage=None, manual_note=None, rolling_memory=None, primary_contact_id=None) -> dict`
  - `bind_company_contact(conn, account_id, company_id, contact_id, *, set_primary=False) -> dict`
  - `unbind_company_contact(conn, account_id, company_id, contact_id) -> dict`
  - `resolve_merge_suggestion(conn, account_id, company_id, candidate_contact_id, action: Literal['accept', 'split', 'dismiss']) -> dict`
  - `upsert_company_shop(conn, account_id, company_id, shop_id, *, shop_name='', merchant_entity_id='', route_note='') -> dict`
  - `delete_company_shop(conn, account_id, company_id, shop_id) -> None`
  - `create_or_update_shipment(conn, account_id, company_id, *, shipment_id=None, shop_id='', event_date=None, status='intent', order_no='', channel='', cargo_summary='', target_warehouse='', quote_note='', evidence_msg_ids=None, source='manual', dedupe_key=None) -> dict`
  - `delete_company_shipment(conn, account_id, company_id, shipment_id) -> None`
  - `create_company_todo(conn, account_id, company_id, *, title, kind='manual', reason='', due_date=None, contact_id=None, evidence_msg_id=None, source='manual', dedupe_key=None) -> dict`
  - `update_company_todo(conn, account_id, todo_id, *, title=None, due_date=..., status=None, completion_note=None) -> dict`
  - `merge_companies(conn, account_id, target_company_id, source_company_id) -> dict`
  - `delete_companies(conn, account_id, company_ids: list[str], *, mark_contacts_role: str | None = 'unknown', exclude_groups: bool = True) -> dict`

- [ ] **Step 1: Write failing migration & domain service tests in `tests/test_schema39_companies_service.py`**
  Cover: (a) lossless Schema 38 -> 39 backfill consolidating `merchant_cards` + `merchant_company_links` clusters into unique `cmp_*` `companies`, `company_contacts`, `company_shipments`, `company_todos`, and `company_logs`; (b) `bind_company_contact` / `unbind_company_contact` & `privacy_purge` automatic `primary_contact_id` fallback; (c) collision-safe `merge_companies` when both companies have overlapping `dedupe_key` / `order_no` shipments and open AI todos; (d) `delete_companies` locking bound contacts to `role_locked=1` and preventing `ensure_seed_company_for_contact` from resurrecting deleted contacts.

- [ ] **Step 2: Run `PYTHONPATH=src pytest tests/test_schema39_companies_service.py -v` and confirm FAIL (`ModuleNotFoundError: No module named 'wechat_agent.v2.companies_service'`)**

- [ ] **Step 3: Implement `038_company_bento_workspace.sql`, bump `SCHEMA_VERSION = 39` in `db.py`, implement `companies_service.py`, hook `privacy_purge.py`, and align `Schema 39` in docs & version tests**

- [ ] **Step 4: Run `PYTHONPATH=src pytest tests/test_schema39_companies_service.py tests/test_schema38_five_stage_model.py tests/test_deploy_scripts_and_docs.py tests/test_privacy_permanent_purge.py -q` and confirm PASS**

- [ ] **Step 5: Commit Task 1 (`feat(schema39): add independent company_id domain tables, lossless migration, and companies_service`)**

### Task 2: L1 Full-Conversation Incremental Router & L2 Per-Company Rolling-Memory AI Engine (`rolling_engine.py`)

**Files:**
- Create: `src/wechat_agent/v2/rolling_engine.py`
- Modify: `src/wechat_agent/v2/auto_pipeline.py`
- Test: `tests/test_rolling_memory_engine.py`

**Interfaces:**
- Consumes: Task 1 `companies_service` helpers + `summarizer._load_model_request_config` / `_post_chat_json` / `extract_json`.
- Produces in `src/wechat_agent/v2/rolling_engine.py`:
  - `L1RouterOutput` & `L2CompanyDeltaOutput` (Pydantic schemas with tolerant coercion)
  - `scan_incremental_conversations(conn, account_id, *, llm_caller=None, max_conversations=40) -> dict`
  - `refresh_company_rolling_state(conn, account_id, company_id, *, llm_caller=None) -> dict`
  - `run_company_rolling_pipeline_short_conn(database_path: Path, account_id: str, credentials: CredentialStore, *, llm_caller=None) -> dict`

- [ ] **Step 1: Write failing tests in `tests/test_rolling_memory_engine.py`**
  Cover: (a) full-message visibility in a 30-person group without `@me` or private chat — demand-side merchant speaker seeds a `cmp_*` company using their contact remark/nickname while supply-side provider quote group (`九方谷仓专线`) is tagged `provider_group` and creates **zero** companies; (b) second merchant colleague in a `dedicated_group` creates a `company_merge_suggestions` row instead of exploding a duplicate company card; (c) deleted/locked non-merchant contact speaking again never resurrects a company; (d) L2 `refresh_company_rolling_state` updates `rolling_memory` (`<=400` chars), writes `ai_suggested_name` without overwriting `company_name`, upgrades an `intent` shipment to `ordered` on `EU-FH` order number while preserving `field_locks_json`, deduplicates AI todos, and auto-resolves answered `source='ai'` todos without touching `source='manual'` todos.

- [ ] **Step 2: Run `PYTHONPATH=src pytest tests/test_rolling_memory_engine.py -v` and confirm FAIL**

- [ ] **Step 3: Implement `rolling_engine.py` and integrate `run_company_rolling_pipeline_short_conn` into `AutoPipelineCoordinator` (`auto_pipeline.py`)**

- [ ] **Step 4: Run `PYTHONPATH=src pytest tests/test_rolling_memory_engine.py tests/test_auto_pipeline_and_token_guard.py -q` and confirm PASS**

- [ ] **Step 5: Commit Task 2 (`feat(v2-ai): add L1 full-conversation incremental router and L2 company rolling-memory engine`)**

### Task 3: Company REST API (`api/v2_companies.py`) & Multi-Contact Timeline Scope (`company:<company_id>`)

**Files:**
- Create: `src/wechat_agent/api/v2_companies.py`
- Modify: `src/wechat_agent/api/app.py`
- Modify: `src/wechat_agent/api/v2_workspace.py` (enrich `/contacts/directory` items with `company_id` & `company_name` and `confirmed_companies` list from `companies` table)
- Modify: `src/wechat_agent/messages/queries.py`, `src/wechat_agent/messages/calendar.py`, `src/wechat_agent/api/messages.py`
- Test: `tests/test_v2_companies_api_and_timeline.py`

**Interfaces:**
- Produces HTTP endpoints:
  - `GET /api/v2/todos/feed`
  - `GET /api/v2/companies`, `POST /api/v2/companies`
  - `GET /api/v2/companies/{company_id}`, `PATCH /api/v2/companies/{company_id}`, `DELETE /api/v2/companies/{company_id}`
  - `POST /api/v2/companies/batch-delete`, `POST /api/v2/companies/{company_id}/merge`, `POST /api/v2/companies/{company_id}/refresh`
  - `GET /api/v2/companies/{company_id}/contact-candidates`, `POST /api/v2/companies/{company_id}/contacts`, `DELETE /api/v2/companies/{company_id}/contacts/{contact_id}`
  - `POST /api/v2/companies/{company_id}/merge-suggestions/{contact_id}/resolve`
  - `POST /api/v2/companies/{company_id}/shops`, `PATCH /api/v2/companies/{company_id}/shops/{shop_id}`, `DELETE /api/v2/companies/{company_id}/shops/{shop_id}`
  - `POST /api/v2/companies/{company_id}/shipments`, `PATCH /api/v2/companies/{company_id}/shipments/{shipment_id}`, `DELETE /api/v2/companies/{company_id}/shipments/{shipment_id}`
  - `POST /api/v2/companies/{company_id}/todos`, `PATCH /api/v2/company-todos/{todo_id}`
  - Virtual `contact_id = "company:<company_id>"` support on `GET /api/contacts/{contact_id}/message-calendar` and `GET /api/contacts/{contact_id}/messages`

- [ ] **Step 1: Write failing API & multi-contact timeline tests in `tests/test_v2_companies_api_and_timeline.py`**
  Cover: (a) `GET /api/v2/todos/feed` priority ordering + quoted `evidence_snippet`; (b) full Company Bento payload `GET /api/v2/companies/{id}` + CRUD for contacts (`primary_contact_id` switch), shops (flat `merchant_entity_id`), shipments (shop filter & field lock), todos (complete with note -> log entry), `ai_suggested_name` accept/dismiss, merge, and anti-resurrection batch delete; (c) `company:<company_id>` message-calendar & messages aggregating 2 contacts' private + group chats AND returning 200 empty state for a 0-contact manually created company.

- [ ] **Step 2: Run `PYTHONPATH=src pytest tests/test_v2_companies_api_and_timeline.py -v` and confirm FAIL**

- [ ] **Step 3: Implement `api/v2_companies.py`, mount in `api/app.py`, enrich `/api/v2/contacts/directory` in `v2_workspace.py`, and support `company:<company_id>` in `messages/queries.py`, `calendar.py`, and `api/messages.py`**

- [ ] **Step 4: Run `PYTHONPATH=src pytest -q` across the entire backend suite and confirm 100% PASS**

- [ ] **Step 5: Commit Task 3 (`feat(v2-api): expose Scheme-A company Bento endpoints, todos feed, and multi-contact message timeline`)**

### Task 4: Frontend Level-1 Global Overview (`今日待办流` + `公司卡片库`), Compact Chat Drawer & Searchable Combobox

**Files:**
- Create: `frontend/src/features/v2/CompanySearchCombobox.tsx`
- Create: `frontend/src/features/v2/CompanyChatDrawer.tsx`
- Create: `frontend/src/features/v2/WorkspaceOverviewPage.tsx`
- Modify: `frontend/src/features/messages/MessageBrowser.tsx`
- Modify: `frontend/src/api/types.ts`
- Modify: `frontend/src/styles/messages.css`, `frontend/src/styles/v2.css`
- Test: `frontend/src/features/v2/WorkspaceOverviewPage.test.tsx`

**Interfaces:**
- Produces:
  - `<MessageBrowser contact={...} revision={...} compact?: boolean />`
  - `<CompanySearchCombobox options={...} value={...} onSelect={...} />`
  - `<CompanyChatDrawer open={...} accountId={...} companyId={...} companyName={...} revision={...} jumpTarget={...} onClose={...} />`
  - `<WorkspaceOverviewPage settings={...} revision={...} viewMode={'todos' | 'companies'} onViewModeChange={...} onOpenCompany={(companyId, opts?) => void} onPreviewEvidence={(companyId, companyName, target) => void} notify={...} />`

- [ ] **Step 1: Write failing unit tests in `frontend/src/features/v2/WorkspaceOverviewPage.test.tsx`**
  Cover: (a) `MessageBrowser(compact=true)` keeps calendar collapsed behind `选择日期` toggle; (b) `今日待办流` renders grouped AI todo cards with reason + evidence snippet, opens `CompanyChatDrawer` on `[看上下文]`, completes/reschedules todos inline, and drills into `onOpenCompany` on company click; (c) `公司卡片库` filters by 5 stages & search query, creates a new company, and executes batch delete with anti-resurrection contact-role lock; (d) `CompanySearchCombobox` filters by company name, shop ID, or contact name without native `<select>`.

- [ ] **Step 2: Run `PATH=/home/spark/.local/node24/bin:$PATH npm --prefix frontend run test:unit -- --run src/features/v2/WorkspaceOverviewPage.test.tsx` and confirm FAIL**

- [ ] **Step 3: Implement types in `api/types.ts`, `MessageBrowser(compact)`, `CompanySearchCombobox`, `CompanyChatDrawer`, `WorkspaceOverviewPage`, and styling**

- [ ] **Step 4: Run `PATH=/home/spark/.local/node24/bin:$PATH npm --prefix frontend run test:unit -- --run src/features/v2/WorkspaceOverviewPage.test.tsx` and confirm PASS**

- [ ] **Step 5: Commit Task 4 (`feat(v2-ui): build Level-1 Todo Stream, Company Card Library, compact chat drawer, and searchable combobox`)**

### Task 5: Frontend Level-2 Full-Width Company Bento Room (`CompanyBentoRoom.tsx`), App Wiring, Docs & Final Review

**Files:**
- Create: `frontend/src/features/v2/CompanyBentoRoom.tsx`
- Modify: `frontend/src/app/App.tsx`
- Modify: `frontend/src/features/v2/V2IdentityDirectoryPage.tsx`
- Modify: `frontend/src/app/AppBrand.test.tsx`, `frontend/src/features/v2/LocalFinalFeatures.test.tsx`, `frontend/src/features/v2/PermanentPurgeAndWarning.test.tsx`
- Modify: `docs/PRODUCT_DESIGN.md`, `docs/INTERACTION_DESIGN.md`, `docs/USER_GUIDE.md`
- Test: `frontend/src/features/v2/CompanyBentoRoom.test.tsx`

**Interfaces:**
- Produces:
  - `<CompanyBentoRoom settings={...} companyId={...} queueIds={...} revision={...} onBack={...} onNavigateCompany={...} onCompanyDeleted={...} onOpenChat={(jumpTarget?) => void} notify={...} />`
  - Wired into `App.tsx` 3-item navigation (`客户工作台` [Level-1 `WorkspaceOverviewPage` <-> Level-2 `CompanyBentoRoom` + `CompanyChatDrawer`], `微信名录`, `设置`).

- [ ] **Step 1: Write failing unit tests in `frontend/src/features/v2/CompanyBentoRoom.test.tsx`**
  Cover: (a) 65%/35% Bento cards render AI todos (with reason + evidence jump + quick create), shipments table (filterable by shop pills + add/edit status & `EU-FH` order no), AI rolling memory & manual note card, shops card (add/edit/delete with optional `主体ID`), and WeChat contacts card (zero role-title inputs, star primary contact switch, 1-click merge suggestion banner, searchable add contact); (b) `AI识别名` capsule supports `[看原文]`, `[采纳]`, and `[忽略]`; (c) searchable `合并公司` modal & anti-resurrection `删除` modal + `上一家 / 下一家` stepper navigation.

- [ ] **Step 2: Run `PATH=/home/spark/.local/node24/bin:$PATH npm --prefix frontend run test:unit -- --run src/features/v2/CompanyBentoRoom.test.tsx` and confirm FAIL**

- [ ] **Step 3: Implement `CompanyBentoRoom.tsx`, wire `App.tsx` & `V2IdentityDirectoryPage.tsx` searchable company binding/jump, update affected frontend integration tests and user/product docs**

- [ ] **Step 4: Run full verification (`PYTHONPATH=src pytest -q`, `npm --prefix frontend run test:unit -- --run`, `npm --prefix frontend run build`, and live 1440x900 Chromium visual inspection across Overview + Bento Room + Chat Drawer)**

- [ ] **Step 5: Commit Task 5, dispatch fresh Code Reviewer subagent on `30a96fd..HEAD`, resolve any Critical/Important findings via TDD, and export verified `30a96fd..HEAD` patch**
