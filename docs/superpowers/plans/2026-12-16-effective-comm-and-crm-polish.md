# Effective Communication (Schema 40) & CRM UI Polish Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Remove `direct_comm` blind spots in favor of full effective-communication filtering, clean up ghost/non-merchant and greeting-only `rule` companies via Schema 40 (enforcing automatic company deletion when the last merchant contact leaves), and polish the 4 CRM surfaces (wider drawer + modal date picker, connected stage funnel stepper, decoupled side-by-side Todos vs Follow-up Timeline, and high-density `常用备货信息` archive table).

**Architecture:** Introduce `wechat_agent.v2.effective_comm` for unified noise/lurker filtering across all private and group conversations regardless of group size or `@mention`, run a deterministic Schema 40 migration callable in `storage/db.py` to reconcile `companies`/`company_contacts`, and upgrade `MessageBrowser.tsx`, `V2IdentityDirectoryPage.tsx`, `CompanyBentoRoom.tsx`, and `CompanyArchivePage.tsx` with clean modal isolation and structured tabular/timeline layouts.

**Tech Stack:** Python 3.11–3.13, FastAPI, SQLite (`SCHEMA_VERSION = 40`), React 19, TypeScript, Vite, Vitest, Testing Library, Pytest.

**Spec:** `docs/superpowers/specs/2026-12-16-effective-comm-and-crm-polish-design.md`

## Global Constraints

- App brand stays `半托头程CRM` with Temu `#FB7701` mark and version `1.0.1`; database `SCHEMA_VERSION` upgrades from `39` to `40` (updating all docs that assert `Schema {SCHEMA_VERSION}`).
- Zero `仅直接沟通` UI toggle in `V2IdentityDirectoryPage.tsx`; directory and L1/L2 analysis include speakers with substantive messages in groups of any size (`> 15` members included) without requiring `@mention` or `reply_to`, while filtering out 0-message lurkers and pure greeting/emoji/friend-verify noise.
- Never drop short confirmation replies (`"好"`, `"可以"`, `"收到"`) from an L1/L2 conversation window that already contains at least one substantive business message.
- When a company's last remaining contact is switched to non-merchant (`provider | platform | unknown`), permanently purged, or unbound, unconditionally delete that company (`DELETE FROM companies`).
- Modal date picker inside `MessageBrowser` and new Todo / Log modals inside `CompanyBentoRoom` must intercept `Escape` in capture phase so pressing `Escape` closes the foreground modal without closing `CompanyChatDrawer` behind it.
- Incremental patch base commit is `0603a72` (must apply cleanly on a detached worktree at `0603a72`).

## Review Focus

1. **Short confirmation reply inside active business chat (`"对吧 可以"`, `"好"`)**: L1/L2 must skip a conversation delta ONLY when *every* message in the delta is trivial noise; once >= 1 message is substantive, short replies in that delta stay intact so AI knows the merchant agreed.
2. **Last contact switched to non-merchant or unbound on a company with `name_confirmed=1` or `manual_note != ''`**: Must still delete the company (`companies` row removed, returning `company_deleted: true` on unbind so UI navigates back to `公司档案` instead of crashing on 404).
3. **Schema 40 migration safety on real merchants**: A `role='merchant'` contact with `role_locked=1` OR `role_source IN ('manual', 'ai')` OR `>= 1` substantive message OR any shop/shipment must NEVER be downgraded by Schema 40; only non-merchant `company_contacts`, 0-contact ghost companies, and `role_source='rule'` (`role_locked=0`) contacts with zero substantive messages and zero shops/shipments are cleaned.
4. **Pressing `Escape` while `选择消息日期` calendar modal is open inside `CompanyChatDrawer`**: Must close ONLY the calendar modal (`calendarOpen -> false`) and keep `CompanyChatDrawer` open.
5. **Completing a Todo with a completion note in `CompanyBentoRoom`**: Must mark the todo `done` AND write a `check_in` entry into `company_logs` so the note immediately appears in the right-hand `历史跟进流水` timeline.

---

### Task 1: Schema 40 Migration, Effective Communication Engine, Cargo Profile Summary & Last-Contact Auto-Delete

**Files:**
- Create: `src/wechat_agent/v2/effective_comm.py`
- Modify: `src/wechat_agent/storage/db.py`
- Modify: `src/wechat_agent/v2/companies_service.py`
- Modify: `src/wechat_agent/v2/rolling_engine.py`
- Modify: `src/wechat_agent/v2/auto_pipeline.py`
- Modify: `src/wechat_agent/api/v2_companies.py`
- Modify: `src/wechat_agent/api/v2_workspace.py`
- Modify: `tests/test_auto_pipeline_and_token_guard.py`
- Modify: `tests/test_zero_msg_pollution_cleanup_and_toggle.py`
- Modify: `tests/test_schema39_companies_service.py`
- Modify: `tests/test_deploy_scripts_and_docs.py`
- Create: `tests/test_schema40_effective_comm_and_cleanup.py`

**Interfaces:**
- Produces:
  - `is_trivial_noise_message(body: str | None, kind: str = "text") -> bool` in `wechat_agent.v2.effective_comm`
  - `collect_effective_communications(conn: sqlite3.Connection, account_id: str) -> dict[str, EffectiveCommProfile]` in `wechat_agent.v2.effective_comm`
  - `SCHEMA_VERSION = 40` with `_migrate_v40_effective_comm_and_company_cleanup(conn)` in `wechat_agent.storage.db`
  - `cargo_profile_summary: str` on each company item returned by `list_companies`
  - `unbind_company_contact(...) -> dict[str, Any]` returning `{"company_deleted": True, "company_id": company_id}` when the last contact is unbound (and `update_company_todo` recording a `company_logs` entry when `status == "done"` and `completion_note` is non-empty).

- [ ] **Step 1: Write failing backend tests in `tests/test_schema40_effective_comm_and_cleanup.py`**

Cover:
1. `is_trivial_noise_message` & `collect_effective_communications`: filters 0-msg lurkers, system friend-verify, emojis/stickers, punctuation (`"、"`), and bare greetings (`"你好"`, `"在吗"`, `"收到"`), while admitting substantive speakers in a **35-member group without `@mention`**.
2. Schema 40 migration from a Schema 39 database:
   - Removes ghost companies whose bound contact has `role='provider'` / `'unknown'` (leaked via old `mc.contact_id IS NOT NULL`), and 0-contact orphan companies;
   - Downgrades unlocked `role_source='rule'` merchants who only have friend-verify/greeting messages and deletes their empty `新建联` companies, while preserving real merchants (`role_locked=1`, `role_source='ai'`, or having substantive chat / shops / shipments);
   - Guarantees `COUNT(companies) <= COUNT(active role='merchant' contacts)`.
3. Runtime invariant: switching the last contact of a company (even one with `name_confirmed=1` and `manual_note='备注'`) to `provider`/`unknown` via `POST /api/v2/contacts/roles` or unbinding via `DELETE /api/v2/companies/{id}/contacts/{cid}` deletes the company immediately.
4. L1/L2 context preservation: a conversation with ONLY `"你好"` + `"[表情]"` skips LLM (0 calls), whereas a conversation with `"周五义乌海运17/kg"` followed by `"好"` + `"对吧 可以"` calls LLM and preserves `"好"` and `"对吧 可以"` in the payload.
5. `list_companies` populates `cargo_profile_summary` (combining latest shipment channel/warehouse/cargo/quote + shop route notes + rolling memory digest, excluding todo titles), and completing a todo with `completion_note` appends a `company_logs` timeline entry.

- [ ] **Step 2: Run pytest on `tests/test_schema40_effective_comm_and_cleanup.py` to verify RED failure**

Run: `PYTHONPATH=src pytest tests/test_schema40_effective_comm_and_cleanup.py -q`
Expected: FAIL (`ModuleNotFoundError: No module named 'wechat_agent.v2.effective_comm'`)

- [ ] **Step 3: Implement `effective_comm.py`, Schema 40 migration, `companies_service.py` auto-delete/cargo summary/todo-log sync, `rolling_engine.py`, `auto_pipeline.py`, and `v2_workspace.py` updates (plus docs & schema version assertions)**

- [ ] **Step 4: Run full backend pytest suite to verify GREEN**

Run: `PYTHONPATH=src pytest -q`
Expected: All backend tests PASS (`0` failures).

- [ ] **Step 5: Commit Task 1**

---

### Task 2: Wider Chat Drawer, Modal Date Picker & Identity Directory `仅直接沟通` Removal

**Files:**
- Modify: `frontend/src/features/messages/MessageBrowser.tsx`
- Modify: `frontend/src/features/v2/V2IdentityDirectoryPage.tsx`
- Modify: `frontend/src/features/v2/CompanyChatDrawer.tsx`
- Modify: `frontend/src/styles/v2.css`
- Create: `frontend/src/features/messages/MessageBrowser.modal.test.tsx`

**Interfaces:**
- Consumes: `/api/v2/contacts/directory?account_id=...` (defaulting to full effective communication without `仅直接沟通` UI toggle).
- Produces: Modal calendar dialog (`role="dialog" aria-label="选择消息日期"`) inside `MessageBrowser` with capture-phase `Escape` isolation and wider `.bento-chat-drawer` (`width: min(560px, 42vw)`, `min-width: 460px` on desktop).

- [ ] **Step 1: Write failing frontend unit tests in `frontend/src/features/messages/MessageBrowser.modal.test.tsx`**

Cover:
1. `MessageBrowser` does NOT render an inline `.message-calendar-column` when closed; clicking `选择日期` opens `role="dialog" aria-label="选择消息日期"`; pressing `Escape` closes the calendar dialog without triggering a background drawer `Escape` listener; picking a day updates the date heading and closes the dialog.
2. `V2IdentityDirectoryPage` does NOT render any `仅直接沟通` button and requests `/api/v2/contacts/directory?account_id=acc1` cleanly.

- [ ] **Step 2: Run Vitest on `MessageBrowser.modal.test.tsx` to verify RED failure**

Run: `PATH=/home/spark/.local/node24/bin:$PATH npm --prefix frontend run test:unit -- --run src/features/messages/MessageBrowser.modal.test.tsx`
Expected: FAIL

- [ ] **Step 3: Implement modal calendar in `MessageBrowser.tsx`, remove `仅直接沟通` from `V2IdentityDirectoryPage.tsx`, and widen `.bento-chat-drawer` in `v2.css`**

- [ ] **Step 4: Run Vitest on `MessageBrowser.modal.test.tsx` to verify GREEN**

Run: `PATH=/home/spark/.local/node24/bin:$PATH npm --prefix frontend run test:unit -- --run src/features/messages/MessageBrowser.modal.test.tsx`
Expected: PASS

- [ ] **Step 5: Commit Task 2**

---

### Task 3: Connected Stage Funnel Stepper, Side-by-Side Todo vs Follow-up Timeline & High-Density `公司档案` Table

**Files:**
- Modify: `frontend/src/api/types.ts`
- Modify: `frontend/src/features/v2/CompanyArchivePage.tsx`
- Modify: `frontend/src/features/v2/CompanyArchivePage.test.tsx`
- Modify: `frontend/src/features/v2/CompanyBentoRoom.tsx`
- Modify: `frontend/src/features/v2/CompanyBentoRoom.test.tsx`
- Modify: `frontend/src/styles/v2.css`
- Modify: `docs/USER_GUIDE.md`
- Modify: `docs/INTERACTION_DESIGN.md`

**Interfaces:**
- Consumes: `cargo_profile_summary?: string` on `V2CompanySummary` and `{"company_deleted"?: boolean}` on unbind contact response.
- Produces:
  - `CompanyArchivePage.tsx`: 6 tight columns (`公司名称`, `跟进阶段`, `主要沟通人`, `店铺 / 备货`, `常用备货信息`, `最近互动`) with zero inline todo title clutter.
  - `CompanyBentoRoom.tsx`:
    - `.crm-stage-pipeline` with 4 connected progression steps (`新建联` -> `需求沟通` -> `报价促单` -> `已下单` with arrows & passed checkmarks) + separated `暂缓` button;
    - `.crm-followup-split` side-by-side 2-column top section (`跟进待办` on left with `+ 新建待办` modal & structured reason callout + `完成/记结果` modal; `历史跟进流水` on right with `+ 记流水` modal & explicit vertical timeline);
    - Automatic `onCompanyDeleted(companyId)` navigation if unbinding the last contact deletes the company.

- [ ] **Step 1: Update `CompanyArchivePage.test.tsx` & `CompanyBentoRoom.test.tsx` with failing assertions (RED)**

Cover:
1. `CompanyArchivePage`: renders `常用备货信息` column header and `cargo_profile_summary` content, renders compact `1 待办` badge in `最近互动` column, and does NOT render `top_todo_title` text (`回复18箱餐厨刀具德国卡航报价`) inside the archive table.
2. `CompanyBentoRoom`:
   - Renders `.crm-stage-pipeline` with progression connectors and distinct `暂缓` button;
   - Renders separate `跟进待办` and `历史跟进流水` regions without permanent inline todo input clutter; opens `新建跟进待办` modal via `+ 新建待办` and `记录跟进流水` modal via `+ 记流水`;
   - Completing a todo via `完成并记结果` (or one-click `完成`) updates todo status and records completion note into `历史跟进流水`;
   - Unbinding the last contact when API returns `company_deleted: true` calls `onCompanyDeleted(companyId)`.

- [ ] **Step 2: Run Vitest on `CompanyArchivePage.test.tsx` and `CompanyBentoRoom.test.tsx` to verify RED failure**

Run: `PATH=/home/spark/.local/node24/bin:$PATH npm --prefix frontend run test:unit -- --run src/features/v2/CompanyArchivePage.test.tsx src/features/v2/CompanyBentoRoom.test.tsx`
Expected: FAIL

- [ ] **Step 3: Implement `types.ts`, `CompanyArchivePage.tsx`, `CompanyBentoRoom.tsx`, `v2.css`, and docs updates**

- [ ] **Step 4: Run full Vitest + Pytest + TypeScript production build to verify GREEN**

Run: `PATH=/home/spark/.local/node24/bin:$PATH npm --prefix frontend run test:unit -- --run && PYTHONPATH=src pytest -q && PATH=/home/spark/.local/node24/bin:$PATH npm --prefix frontend run build`
Expected: 100% PASS and exit code `0`.

- [ ] **Step 5: Commit Task 3**
