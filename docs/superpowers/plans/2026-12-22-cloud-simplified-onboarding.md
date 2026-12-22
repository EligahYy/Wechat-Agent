# Cloud v2.1 Simplified Self-Service Onboarding & Shared Company Pool Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace manual admin `wxid` issuance and per-rep ownership/public-pool complexity with login-based 1-click Mac collector self-onboarding (nickname picker + session preview + 1-click wrong-WeChat physical cloud purge), a unified region-shared company pool, and a "My WeChat" default view in Contact Identity Directory.

**Architecture:** Schema 44 adds `cloud_user_bind_tokens` and `messages.ingested_by_wxid` so any logged-in user can bootstrap a self-contained Mac collector bundle without repo access, bind their chosen WeChat nickname automatically, and physically purge all records uploaded by that `collector_wxid` if bound by mistake. Company/todo/message RBAC simplifies to pure `region in user.allowed_regions` shared pools, while `pusher.py` drops inactive address-book contacts and `/api/v2/contacts/directory` defaults to `scope="mine"` in cloud mode.

**Tech Stack:** Python 3.11+, FastAPI, SQLite (WAL + FTS5, Schema 44), httpx, React 19, TypeScript, Vitest.

**Spec:** `docs/superpowers/specs/2026-12-22-cloud-simplified-onboarding-design.md`

## Global Constraints

- Smoothly migrate existing `Schema 43` SQLite databases to `Schema 44` (`SCHEMA_VERSION = 44`) without manual database deletion.
- Preserve 100% of `CRM_MODE=local` single-machine behavior and existing local tests.
- Zero native `<select>` elements anywhere in `frontend/src/features/v2/` or `frontend/src/features/cloud/`.
- Never upload binary images/files in Phase 1 collector; never dump zero-message zombie address-book contacts to cloud.
- `purge_and_unbind_collector` must physically wipe `priv:<wxid>:*` messages, exclusive groups, FTS5 entries, and orphan contacts/companies while preserving shared group messages also ingested/shared with other active collectors.

## Review Focus

1. **Wrong-WeChat purge on shared vs. private groups**: Unbinding & purging collector A must delete collector A's private chats (`priv:wxid_A:*`) and A-only family groups completely (including FTS5 & orphan seeded companies), while NOT deleting a business group conversation or its messages when collector B is also a registered member in `conversation_collectors`.
2. **Piped `curl | bash` interactive nickname selection**: When `install.sh` is piped into `bash`, `stdin` is consumed by the script; interactive nickname selection must read from `/dev/tty` when available and support non-interactive `--nickname` / `--wxid` flags cleanly.
3. **Unbound user opening `联系人身份` (`scope=mine`)**: Before a newly created user binds their work WeChat, `scope=mine` must return 0 contacts (with `my_collector_bound: false`), never falling back to dumping all team contacts into `"我的微信"`.
4. **Rep self-service contact purge boundary**: A non-admin `rep` purging a personal contact in `联系人身份` must blacklist that contact for their own collector(s) and wipe their own `priv:<my_wxid>:<cid>` messages without wiping another colleague's private chat with the same `contact_id`.
5. **Cross-region boundary still enforced**: Removing `owner_user_id` isolation merges the company pool *within* an authorized region (`eu` or `us`), while an EU-only rep requesting `region=us` companies/todos/messages still receives `403`.

---

### Task 1: Schema 44, Self-Service Bind Tokens, Self-Contained Bundle Endpoints & Physical Collector Purge

**Files:**
- Create: `src/wechat_agent/storage/migrations/044_cloud_self_bind_and_provenance.sql`
- Modify: `src/wechat_agent/storage/db.py`
- Modify: `src/wechat_agent/cloud/ingest.py`
- Modify: `src/wechat_agent/api/cloud_collector.py`
- Modify: `src/wechat_agent/api/cloud_auth_admin.py`
- Modify: `deploy/cloud/Dockerfile`
- Test: `tests/test_cloud_v21_simplified_onboarding.py`, `tests/test_deploy_scripts_and_docs.py`

**Interfaces:**
- Produces:
  - `SCHEMA_VERSION = 44`
  - `get_or_create_user_bind_token(conn, user_id: str, *, rotate: bool = False) -> str`
  - `claim_collector_by_bind_token(conn, raw_bind_token: str, *, collector_wxid: str, wechat_nickname: str = "", default_region: str | None = None, wechat_version: str = "") -> tuple[dict[str, Any], str]`
  - `purge_and_unbind_collector(conn, collector_wxid: str) -> dict[str, int]`
  - HTTP endpoints:
    - `GET /api/cloud/me/collector-onboarding`
    - `POST /api/cloud/me/collectors/{collector_wxid}/unbind-purge`
    - `DELETE /api/cloud/admin/collectors/{collector_wxid}`
    - `POST /api/collector/v1/bind`
    - `POST /api/collector/v1/unbind-purge`
    - `GET /api/collector/v1/install.sh`
    - `GET /api/collector/v1/install.command`
    - `GET /api/collector/v1/bundle.tar.gz`

- [ ] **Step 1: Write failing tests in `tests/test_cloud_v21_simplified_onboarding.py` covering Schema 43->44 upgrade, self-service onboarding/bind endpoints, `bundle.tar.gz` & `.command` generation, and `purge_and_unbind_collector` shared-group preservation vs exclusive-data physical wipe**
- [ ] **Step 2: Run `PYTHONPATH=src python3 -m pytest tests/test_cloud_v21_simplified_onboarding.py -q` and verify RED failure**
- [ ] **Step 3: Implement Schema 44 migration, `ingest.py` bind/purge functions (stamping `ingested_by_wxid`), API routes in `cloud_collector.py` & `cloud_auth_admin.py`, and `Dockerfile` `patches`+`scripts` copy**
- [ ] **Step 4: Run `PYTHONPATH=src python3 -m pytest tests/test_cloud_v21_simplified_onboarding.py tests/test_cloud_m1_foundation.py -q` and verify GREEN**
- [ ] **Step 5: Commit Task 1**

### Task 2: Region-Shared Company Pool (Remove Per-Owner Isolation) & Scoped Contact Identity Directory (`scope=mine|region`)

**Files:**
- Modify: `src/wechat_agent/api/v2_companies.py`
- Modify: `src/wechat_agent/api/messages.py`
- Modify: `src/wechat_agent/api/v2_workspace.py`
- Test: `tests/test_cloud_v21_simplified_onboarding.py`, `tests/test_cloud_m2_scoped_apis.py`

**Interfaces:**
- Consumes: `collector_accounts.owner_user_id`, `contact_collector_remarks`, `conversation_collectors`
- Produces:
  - Region-only RBAC on `/api/v2/todos/feed`, `/api/v2/companies*`, `/api/v2/company-todos*`, `/api/contacts/{id}/messages` (`eu` colleagues share all `eu` companies/todos/messages; `us` remains `403` to `eu`-only users)
  - `GET /api/v2/contacts/directory?account_id=...&scope=mine|region&region=eu|us` returning `scope`, `my_collector_bound`, and per-item `collector_labels: list[str]`
  - `POST /api/v2/contacts/purge` supporting non-admin `rep` self-service collector-scoped blacklist + private-chat purge

- [ ] **Step 1: Write failing tests in `tests/test_cloud_v21_simplified_onboarding.py` for shared EU pool collaboration across two EU reps, cross-region `403`, `/api/v2/contacts/directory` `scope=mine` (bound vs unbound) & `scope=region` (`collector_labels`), and rep self-service `POST /api/v2/contacts/purge`**
- [ ] **Step 2: Run `PYTHONPATH=src python3 -m pytest tests/test_cloud_v21_simplified_onboarding.py -q` and verify RED failure**
- [ ] **Step 3: Update `v2_companies.py`, `messages.py`, and `v2_workspace.py` (and update `tests/test_cloud_m2_scoped_apis.py` assertions from old per-owner `403` to shared-region pool + cross-region `403`)**
- [ ] **Step 4: Run `PYTHONPATH=src python3 -m pytest tests/test_cloud_v21_simplified_onboarding.py tests/test_cloud_m2_scoped_apis.py -q` and verify GREEN**
- [ ] **Step 5: Commit Task 2**

### Task 3: Mac Collector Active-Contact-Only Sync, Nickname Picker & CLI `bind` / `unbind --purge`

**Files:**
- Modify: `src/wechat_agent/collector_daemon/pusher.py`
- Modify: `src/wechat_agent/collector_daemon/cli.py`
- Modify: `scripts/install-mac-collector.sh`
- Test: `tests/test_cloud_m4_collector_daemon.py`, `tests/test_cloud_v21_simplified_onboarding.py`

**Interfaces:**
- Consumes: `POST /api/collector/v1/bind`, `POST /api/collector/v1/unbind-purge`
- Produces:
  - `CollectorPushCoordinator.run_sync_cycle()` pushing ONLY contacts referenced by active synced messages/conversations (zero zombie address-book contacts) and enforcing optional `expected_wxid` locally before push
  - `discover_local_wechat_candidates(...)` & `select_wechat_account_by_nickname(...)` with recent 3 session title previews
  - `wechat-collector bind` and `wechat-collector unbind --purge` CLI subcommands

- [ ] **Step 1: Write failing tests for active-only contact filtering (500 zombie contacts skipped), nickname + session-preview discovery & selection, `wechat-collector bind`, and `wechat-collector unbind --purge`**
- [ ] **Step 2: Run `PYTHONPATH=src python3 -m pytest tests/test_cloud_m4_collector_daemon.py tests/test_cloud_v21_simplified_onboarding.py -q` and verify RED failure**
- [ ] **Step 3: Implement active-contact filtering in `pusher.py`, nickname picker + `bind` + `unbind --purge` in `cli.py`, and `--bind-token` / `--nickname` support in `scripts/install-mac-collector.sh`**
- [ ] **Step 4: Run `PYTHONPATH=src python3 -m pytest tests/test_cloud_m4_collector_daemon.py tests/test_cloud_v21_simplified_onboarding.py -q` and verify GREEN**
- [ ] **Step 5: Commit Task 3**

### Task 4: Simplified Frontend Workspace, Self-Service Collector Onboarding/Purge UI & `我的微信 / 本区全部` Directory Toggle

**Files:**
- Modify: `frontend/src/api/types.ts`
- Modify: `frontend/src/app/App.tsx`
- Modify: `frontend/src/features/v2/WorkspaceOverviewPage.tsx`
- Modify: `frontend/src/features/v2/CompanyArchivePage.tsx`
- Modify: `frontend/src/features/v2/CompanyBentoRoom.tsx`
- Modify: `frontend/src/features/v2/V2IdentityDirectoryPage.tsx`
- Modify: `frontend/src/features/settings/SettingsPage.tsx`
- Modify: `frontend/src/features/cloud/TeamAndCollectorsPage.tsx`
- Test: `frontend/src/features/cloud/CloudWorkspaceRBAC.test.tsx`, `frontend/src/features/cloud/TeamAndCollectorsPage.test.tsx`

**Interfaces:**
- Consumes: `GET /api/cloud/me/collector-onboarding`, `POST /api/cloud/me/collectors/{wxid}/unbind-purge`, `GET /api/v2/contacts/directory?scope=mine|region&region=...`, `DELETE /api/cloud/admin/collectors/{wxid}`
- Produces:
  - Zero `OwnerPickerMenu` / `负责人` / `待指派公海` / `一键移交客户` / manual `wxid` entry across the entire frontend
  - Unbound user self-service onboarding card (top workspace banner + `SettingsPage` `.command` download & 1-click copy command) + bound user `选错微信号？解绑并清除该号全部上云数据` modal action
  - `V2IdentityDirectoryPage` cloud-mode `我的微信` (default) / `本区全部` toggle with `来自：xxx` labels

- [ ] **Step 1: Write failing Vitest tests in `CloudWorkspaceRBAC.test.tsx` and `TeamAndCollectorsPage.test.tsx` asserting removal of owner/public-pool controls, self-service 1-click install & unbind-purge flow, simplified admin page, and `我的微信 / 本区全部` contact directory switching**
- [ ] **Step 2: Run `PATH="/home/spark/.local/node24/bin:$PATH" npm --prefix frontend run test:unit -- --run src/features/cloud/CloudWorkspaceRBAC.test.tsx src/features/cloud/TeamAndCollectorsPage.test.tsx` and verify RED failure**
- [ ] **Step 3: Implement simplified UI across `App.tsx`, `WorkspaceOverviewPage.tsx`, `CompanyArchivePage.tsx`, `CompanyBentoRoom.tsx`, `V2IdentityDirectoryPage.tsx`, `SettingsPage.tsx`, and `TeamAndCollectorsPage.tsx`**
- [ ] **Step 4: Run full backend pytest (`pytest -q`), full frontend Vitest (`vitest --run`), and `npm --prefix frontend run build` and verify 100% GREEN**
- [ ] **Step 5: Commit Task 4 and export single incremental patch `temu-crm-v2.1.0-cloud-simplified.patch`**
