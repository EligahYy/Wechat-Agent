# 半托头程CRM 云端共用版（v2.0）与升级版 Mac 采集器实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 在保持现有单机版 584 条测试向后兼容的前提下，交付跑在腾讯云轻量 `2核 2GB` 公网 IP 上的多人共用云端工作台（欧区/美区双档案、`CompanyMemoryDoc` 结构化公司 JSON 记忆账本、`ingest_seq + sent_at` 防漏扫不乱序水位引擎、近 30 天正向首扫、无上限槽位多待办与按公司聚合待办台、两级权限、黑名单双向同步及 `团队与采集` 管理台）及兼容 macOS 微信 `4.1.x ~ 4.2.x+` 的后台静默纯文本推送采集器。

**Architecture:** 同仓支持 `CRM_MODE=local|cloud` 双模式；云端共享通信池 `account_id='cloud_shared'` 群聊按原生 `chatroom_id + server_id` 幂等去重、私聊按 `priv:<collector_wxid>:<peer_wxid>` 分席位存储。每家公司在 SQLite `companies.memory_doc_json` 内维护一份恒定 `<4.5KB` 的结构化记忆账本（`CompanyMemoryDoc`：沉淀联系人角色分工、货品特性与提货约束、多航线有效报价矩阵、在谈活跃线程 `active_threads` 与最近 5 条丢单/结案教训），通过 `memory_ledger.py` 与人工锁定字段、公司合并、联系人解绑/拉黑、待办办结/顺延及关系列索引做单事务 0-Token 同步；L2 Agent 基于 `ingest_seq` 抓增量 + `sent_at ASC` 排真实时间线执行 `noop`（零改写）或 `patch`（按 `topic_key` 槽位增量演进无上限并行待办）。

**Tech Stack:** Python 3.11~3.13, FastAPI, SQLite WAL (`busy_timeout=15000`, FTS5 trigram), React 19 + TypeScript + Vite, Rust (`wx-cli` patch + macOS LLDB `CCKeyDerivationPBKDF`), Docker Compose + Caddy (`tls internal` 公网 IP HTTPS), DeepSeek `deepseek-flash`（显式关闭思考模式）.

**Spec:** `docs/superpowers/specs/2026-12-21-cloud-server-and-collector-design.md`

## Global Constraints

- 只读红线：采集端与服务端严禁向微信客户端注入写操作或代发任何消息。
- 记忆账本原子性与防膨胀红线：`CompanyMemoryDoc` 必须存储在 SQLite `companies.memory_doc_json` 列内与 `company_todos / company_shipments` 同事务提交（严禁散落磁盘 `.json` 小文件）；每次写回必须执行确定性裁剪（`quote_matrix <= 12` 条按航线去重、`recent_outcomes <= 5` 条 FIFO、已出单/取消/外走线程自动移出 `active_threads`），并强制保留 `cargo_locks_json` 中所有人工锁定值。
- 时间线保真红线：`ingest_seq` **仅**用于增量触发与防离线补推漏读；送入 L1/L2 Agent 的对话片段与前端 `聊天原文` 必须**严格按微信真实时间 `ORDER BY sent_at ASC, message_id ASC` 排序**。
- 多待办去重无上限红线：AI 待办**不设单公司条数上限**，与 `active_threads[].topic_key` 1:1 绑定原地演进防重；人工完成/顺延与防复活门禁（`operator_gate`）严格隔离在单个 `topic_key` / `todo_id` 槽位，绝不误关同公司其他并行待办。
- 首扫窗口与排空护栏：新工作微信号/新群首次接入云端正向分页回扫 **近 `30` 天** 对话；后台异步 Worker 按 `dirty_since ASC` 持续公平排空，`await llm_caller(...)` 期间严禁持有未提交 SQLite 写事务。
- 内存、带宽与 AI 成本红线（腾讯云 `2核 2GB / 40GB SSD / 3Mbps`）：`uvicorn --workers 1`，绝不在云机运行 `npm run build`，自动挂载 `2GB /swapfile`；一期仅推纯文本与 `[文件: 文件名]` 元数据；`deepseek-flash` 显式关闭思考模式（`thinking={"type": "disabled"}`）。
- 分大区单号防串单：欧区（`eu`）匹配 `EU-FH[A-Z0-9-]+`；美区（`us`）匹配 `(?<![A-Z0-9-])FH\d{6,}[A-Z0-9-]*`（严格排除 `EU-FH`）。
- 前端交互红线：`frontend/src/features/v2/` 及 `frontend/src/features/cloud/` 严禁使用原生 `<select>`；涉及 `frontend/` 改动必须通过 `npm --prefix frontend run build`。

## Review Focus

1. **人工编辑/合并/解绑与 `memory_doc_json` 双账本撕裂**：人工锁定的 `preferred_channels` 在下一轮 AI `patch` 时被模型覆盖，或解绑误并联系人后原公司 `memory_doc_json` 仍残留该联系人的活跃线程与待办（在 Task 4.5 / Task 5 测试锁定）。
2. **离线笔记本补推早先消息时的时间线乱序或漏读**：公司已分析到 `16:00`，同事 B 随后补推 `14:20` 私聊消息——必须靠 `ingest_seq` 触发并按 `sent_at ASC`（`14:20 -> ... -> 16:00`）重组真实因果时间线送入 Agent（在 Task 5 测试锁定）。
3. **无上限多待办的同槽位去重 vs 单槽位办结隔离**：同公司 4 票不同航线货盘必须保留 4 条并行待办；同一票货连续追问只原地更新同一 `topic_key`；点完成其中 1 条不得误关其余 3 条，也不得在无新入站消息时复活刚办结的那 1 条（在 Task 5 与 Task 6 测试锁定）。
4. **欧区 `EU-FH` 单号误触发美区 `FH` 正则 & 同事群内发言误判为商家**：`EU-FH261218000023` 在美区提取器必须返回 `[]`；`collector_accounts` 同事发言一律标为“我方（同事名）”，空备注不得覆盖已有非空备注（在 Task 1、Task 3、Task 5 测试锁定）。
5. **拉黑个人误删公共商家对接群 & 普通商务（`rep`）越权读取他人客户**：按 `contact` 拉黑仅清私聊与单人壳公司，保留多方商家群；`rep` 越权访问他人 `company_id` 或会话原文一律返回 `403`（在 Task 4 与 Task 6 测试锁定）。

## File Structure

- **新增后端模块（`src/wechat_agent/cloud/`、`src/wechat_agent/v2/memory_ledger.py` & `migrations/`）**：
  - `src/wechat_agent/storage/migrations/043_cloud_multi_region_and_collectors.sql`：Schema 43 云端用户/会话/采集号/备注池/黑名单/回补任务表；`messages.ingest_seq`；`conversation_watermarks.last_scanned_ingest_seq`；`companies(region, owner_user_id, lead_source, last_analyzed_ingest_seq, dirty_since, memory_doc_json, memory_doc_version)`；`company_todos.topic_key`；分大区 `company_contacts` 与 `company_shops` 主键。
  - `src/wechat_agent/v2/memory_ledger.py`：`CompanyMemoryDoc` Pydantic Schema、0-Token 存量冷启动 `bootstrap_company_memory_doc`、`apply_memory_patch`（含防幻觉核验、人工锁强制保护、冷热归档容量裁剪与关系表投影）、`merge_memory_docs`（公司合并无损融合）、`detach_contact_from_memory_doc`（解绑/拉黑剥离）与 `record_todo_operator_gate`（槽位级防复活门禁）。
  - `src/wechat_agent/cloud/regions.py`：欧/美大区配置、渠道字典、`extract_regional_orders(text, region)` 与跨区意图信号检测。
  - `src/wechat_agent/cloud/auth.py`：密码 `scrypt` 哈希、Cookie 会话鉴权、`require_cloud_user` / `require_cloud_admin` 与名下客户批量移交。
  - `src/wechat_agent/cloud/ingest.py`：采集器 Token 鉴权、单调 `ingest_seq`、群幂等去重、`priv:<collector>:<peer>` 私聊入库、多人备注防覆盖合并、切号熔断与 `dirty_since` 标记。
  - `src/wechat_agent/cloud/blacklist.py`：`sync_blacklist` 版本化下发、预注册、原子物理清理（联动 `detach_contact_from_memory_doc`）、移出生成 `collector_resync_tasks` 与 `resync-ack`。
  - `src/wechat_agent/cloud/seed_from_local.py`：单机 `archive.sqlite3` 一键迁云（自动执行 `bootstrap_company_memory_doc` 0-Token 生成初始记忆 JSON）。
  - `src/wechat_agent/api/cloud_auth_admin.py` & `src/wechat_agent/api/cloud_collector.py`：云端鉴权/管理端 API 与采集器心跳/推送/黑名单 API。
- **重点升级后端 AI 与业务模块（`src/wechat_agent/v2/`）**：
  - `src/wechat_agent/v2/rolling_engine.py`：近 30 天新会话正向分页首扫、`ingest_seq` 增量扫描、多工作号“我方”识别、跨区线索自动落档、按 `dirty_since ASC` 持续公平排空 Worker。
  - `src/wechat_agent/v2/business_agent.py`：`ingest_seq + sent_at ASC` 时间线重组快照、基于 `CompanyMemoryDoc` 的 `noop / patch / tool_call` 增量推理循环、分大区提示词、无上限 `topic_key` 多待办演进。
  - `src/wechat_agent/v2/companies_service.py` & `src/wechat_agent/api/v2_companies.py`：在 `update_company`、`update_company_todo`、`merge_companies`、`unbind_company_contact`、`push_price_card_to_unconverted` 中接入 `memory_ledger.py` 同步钩子；新增 `PATCH /api/v2/companies/{company_id}/memory-doc` 支持人工微调记忆条目；`/api/v2/todos/feed` 输出按公司聚合的 `company_groups`。
  - `src/wechat_agent/v2/summarizer.py`：`deepseek-flash` 默认注入 `thinking={"type": "disabled"}`。
  - `src/wechat_agent/messages/timeline.py` & `src/wechat_agent/api/messages.py`：多同事 `私聊（同事 ↔ 客户）` 来源标签与 `rep` 归属权限校验。
- **新增与升级前端模块（`frontend/src/`）**：
  - `frontend/src/features/v2/WorkspaceOverviewPage.tsx`：升级为**按公司卡片聚合展示全部并行子待办**。
  - `frontend/src/features/v2/CompanyBentoRoom.tsx`：新增结构化 **「记忆账本」抽屉/面板**（查看与微调分航线有效报价、对接人分工、作业约束与近期丢单教训）+ 管理员负责人指派与 `跨区线索` 标记。
  - `frontend/src/features/cloud/LoginPage.tsx` & `frontend/src/features/cloud/TeamAndCollectorsPage.tsx`：登录页与管理员专属 `团队与采集` 一级管理台。
  - 修改 `App.tsx`、`CompanyArchivePage.tsx`、`SettingsPage.tsx`、`api/types.ts`：顶栏 `欧区 | 美区` 切换、管理员负责人筛选与批量指派、瘦身个人 `设置` 页。
- **新增采集端与云部署模块**：
  - `patches/wx-cli/identity-names-v2.patch`、`scripts/wx_key_macos_42.py`、`src/wechat_agent/collector_daemon/*`、`scripts/install-mac-collector.sh`。
  - `deploy/cloud/*`、`scripts/deploy-cloud.sh`、`scripts/backup-cloud-sqlite.sh`、`docs/CLOUD_SETUP.md`。

## Milestone M1：云端共享数据底座、鉴权、采集入库与黑名单同步

### Task 1: Schema 43 表结构（双区 + `ingest_seq` + `memory_doc_json` + `topic_key`）、欧美单号提取器与单机迁云工具

**Files:**
- Create: `src/wechat_agent/storage/migrations/043_cloud_multi_region_and_collectors.sql`
- Create: `src/wechat_agent/cloud/__init__.py`
- Create: `src/wechat_agent/cloud/regions.py`
- Create: `src/wechat_agent/v2/memory_ledger.py` (core schema + `bootstrap_company_memory_doc` + compaction helpers)
- Create: `src/wechat_agent/cloud/seed_from_local.py`
- Modify: `src/wechat_agent/config.py`, `src/wechat_agent/storage/db.py`, `tests/test_deploy_scripts_and_docs.py`
- Test: `tests/test_cloud_m1_schema_and_seed.py`

**Interfaces:**
- Produces:
  - `SCHEMA_VERSION = 43`, `CLOUD_SHARED_ACCOUNT_ID = "cloud_shared"`
  - `CompanyMemoryDoc` Pydantic model (`profile`, `quote_matrix`, `active_threads`, `recent_outcomes`, `ui_digest`) + `bootstrap_company_memory_doc(conn, account_id, company_id) -> CompanyMemoryDoc`
  - `extract_regional_orders(text: str, region: Literal["eu", "us"]) -> list[str]`
  - `detect_cross_region_signals(text: str) -> set[Literal["eu", "us"]]`
  - `seed_cloud_from_local_sqlite(local_db_path: Path, cloud_db_path: Path, *, source_account_id: str, owner_user_id: str, region: Literal["eu", "us"] = "eu") -> dict[str, int]`

- [ ] **Step 1: Write the failing test in `tests/test_cloud_m1_schema_and_seed.py`**

Verify: (1) `extract_regional_orders` strictly separates `EU-FH261218000023` (`eu`) from `FH261219000088` (`us`), returning `[]` for `us` on `EU-FH`-only text; (2) inserting messages auto-assigns monotonically increasing `ingest_seq` even when `sent_at` is older; (3) `company_contacts` allows the same `contact_id` in `eu` and `us` simultaneously while blocking duplicates in the same region; (4) `seed_cloud_from_local_sqlite` migrates a Schema 42 local DB into `cloud_shared` (`region='eu'`) and 0-Token bootstraps valid `memory_doc_json` (`quote_matrix`, `active_threads`, `profile`) from existing columns/shipments/todos.

- [ ] **Step 2: Run test to verify it fails**

Run: `PYTHONPATH=src pytest tests/test_cloud_m1_schema_and_seed.py -q`
Expected: FAIL

- [ ] **Step 3: Implement Schema 43 migration, `regions.py`, initial `memory_ledger.py` bootstrap, and `seed_from_local.py`**

- [ ] **Step 4: Run tests to verify pass**

Run: `PYTHONPATH=src pytest tests/test_cloud_m1_schema_and_seed.py tests/test_deploy_scripts_and_docs.py -q`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add src/wechat_agent/storage src/wechat_agent/config.py src/wechat_agent/cloud src/wechat_agent/v2/memory_ledger.py tests/test_cloud_m1_schema_and_seed.py tests/test_deploy_scripts_and_docs.py
git commit -m "feat(cloud-m1): add Schema 43 dual-region tables, ingest_seq, CompanyMemoryDoc bootstrap & local seed tool"
```

### Task 2: 云端账号登录、两级权限（`admin` / `rep`）与名下客户批量移交

**Files:**
- Create: `src/wechat_agent/cloud/auth.py`
- Create: `src/wechat_agent/api/cloud_auth_admin.py`
- Modify: `src/wechat_agent/api/app.py`
- Test: `tests/test_cloud_m1_auth_and_handover.py`

**Interfaces:**
- Consumes: `cloud_users`, `cloud_sessions`, `companies.owner_user_id` (Task 1)
- Produces:
  - `CloudUser`, `require_cloud_user`, `require_cloud_admin`, `transfer_user_companies`
  - Endpoints: `/api/cloud/auth/login|logout|me|password`, `/api/cloud/admin/users`, `/api/cloud/admin/users/{user_id}/handover`

- [ ] **Step 1: Write the failing test in `tests/test_cloud_m1_auth_and_handover.py`**

Verify bootstrap admin login, `HttpOnly` session cookie, `403` on `rep` calling admin routes, password rotation invalidating old sessions, and customer handover updating `owner_user_id` + `company_logs`.

- [ ] **Step 2: Run test to verify it fails**

Run: `PYTHONPATH=src pytest tests/test_cloud_m1_auth_and_handover.py -q`
Expected: FAIL

- [ ] **Step 3: Implement `cloud/auth.py` and user routes in `api/cloud_auth_admin.py`**

- [ ] **Step 4: Run tests to verify pass**

Run: `PYTHONPATH=src pytest tests/test_cloud_m1_auth_and_handover.py -q`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add src/wechat_agent/cloud/auth.py src/wechat_agent/api/cloud_auth_admin.py src/wechat_agent/api/app.py tests/test_cloud_m1_auth_and_handover.py
git commit -m "feat(cloud-m1): add cloud user session auth, admin/rep RBAC & customer handover API"
```

### Task 3: 采集器 Token 鉴权、同群幂等去重、私聊分席位入库、备注防覆盖与脏队列标记

**Files:**
- Create: `src/wechat_agent/cloud/ingest.py`
- Create: `src/wechat_agent/api/cloud_collector.py`
- Modify: `src/wechat_agent/api/cloud_auth_admin.py`, `src/wechat_agent/api/app.py`
- Test: `tests/test_cloud_m1_collector_ingest.py`

**Interfaces:**
- Consumes: `CLOUD_SHARED_ACCOUNT_ID` (Task 1), `require_cloud_admin` (Task 2)
- Produces:
  - `ingest_collector_batch(conn, collector_wxid: str, payload: CollectorPushBatch) -> dict[str, Any]`
  - `resolve_best_contact_remark(conn, contact_id: str, preferred_owner_user_id: str | None = None) -> str`
  - Endpoints: `/api/cloud/admin/collectors`, `/api/collector/v1/heartbeat`, `/api/collector/v1/push`

- [ ] **Step 1: Write the failing test in `tests/test_cloud_m1_collector_ingest.py`**

Verify group message deduplication across 2 collectors, `priv:<collector>:<peer>` private isolation, non-empty remark protection against `remark=""`, `409` on `account_mismatch`, pure-text `[文件: 文件名]` normalization, and `dirty_since` stamping even on delayed older-`sent_at` pushes.

- [ ] **Step 2: Run test to verify it fails**

Run: `PYTHONPATH=src pytest tests/test_cloud_m1_collector_ingest.py -q`
Expected: FAIL

- [ ] **Step 3: Implement `cloud/ingest.py` and `api/cloud_collector.py`**

- [ ] **Step 4: Run tests to verify pass**

Run: `PYTHONPATH=src pytest tests/test_cloud_m1_collector_ingest.py -q`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add src/wechat_agent/cloud/ingest.py src/wechat_agent/api/cloud_collector.py src/wechat_agent/api/cloud_auth_admin.py src/wechat_agent/api/app.py tests/test_cloud_m1_collector_ingest.py
git commit -m "feat(cloud-m1): add collector token auth, group dedup, private namespace & remark protection"
```

### Task 4: 黑名单双向同步、原子物理清理与移出游标回补协议

**Files:**
- Create: `src/wechat_agent/cloud/blacklist.py`
- Modify: `src/wechat_agent/api/cloud_collector.py`, `src/wechat_agent/api/cloud_auth_admin.py`, `src/wechat_agent/api/v2_workspace.py`
- Test: `tests/test_cloud_m1_blacklist_sync.py`

**Interfaces:**
- Consumes: `ingest_collector_batch` (Task 3), `memory_ledger` detach hook
- Produces:
  - `add_to_cloud_blacklist`, `remove_from_cloud_blacklist`, `get_collector_sync_policy`
  - Endpoints: `GET/POST/DELETE /api/cloud/admin/blacklist`, `POST /api/collector/v1/blacklist/register`, `POST /api/collector/v1/resync-ack`

- [ ] **Step 1: Write the failing test in `tests/test_cloud_m1_blacklist_sync.py`**

Verify pre-first-sync `blacklist/register`, contact-scoped physical purge (preserving shared merchant docking groups while detaching that contact's threads from any multi-contact company's `memory_doc_json`), and un-blacklisting generating `pending_resync_targets` until `resync-ack`.

- [ ] **Step 2: Run test to verify it fails**

Run: `PYTHONPATH=src pytest tests/test_cloud_m1_blacklist_sync.py -q`
Expected: FAIL

- [ ] **Step 3: Implement `cloud/blacklist.py` and wire admin/collector/purge endpoints**

- [ ] **Step 4: Run tests to verify pass**

Run: `PYTHONPATH=src pytest tests/test_cloud_m1_blacklist_sync.py -q`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add src/wechat_agent/cloud/blacklist.py src/wechat_agent/api/cloud_collector.py src/wechat_agent/api/cloud_auth_admin.py src/wechat_agent/api/v2_workspace.py tests/test_cloud_m1_blacklist_sync.py
git commit -m "feat(cloud-m1): add bidirectional blacklist sync, contact-scoped purge & resync tasks"
```

## Milestone M2：`CompanyMemoryDoc` 全链路记忆账本、双锚点 Agent 2.0、无上限多待办与双区 API

### Task 5: `CompanyMemoryDoc` 增量账本引擎（`noop / patch` + 7 大业务钩子适配）、双锚点时间线、近30天首扫与无上限多待办

**Files:**
- Modify: `src/wechat_agent/v2/memory_ledger.py`, `src/wechat_agent/v2/companies_service.py`, `src/wechat_agent/v2/business_agent.py`, `src/wechat_agent/v2/rolling_engine.py`, `src/wechat_agent/v2/summarizer.py`, `src/wechat_agent/v2/auto_pipeline.py`
- Test: `tests/test_cloud_m2_memory_ledger_and_agent_v2.py`

**Interfaces:**
- Consumes: `messages.ingest_seq`, `companies.memory_doc_json`, `company_todos.topic_key`, `collector_accounts`, `regions.py` (Tasks 1–4)
- Produces:
  - `apply_memory_patch(conn, account_id, company_id, patch_or_commit, *, snap, seen_msg_ids) -> CompanyMemoryDoc` (enforces `cargo_locks_json` immutability, grounded product/order checks, `quote_matrix <= 12` & `recent_outcomes <= 5` compaction, projects `ui_digest` + cargo columns + derived `followup_mode / next_review_at` back to `companies`, and syncs unlimited `topic_key`-deduped AI todos)
  - 0-Token cross-module sync hooks in `companies_service.py`:
    - `update_company` -> syncs manual edits/locks into `memory_doc_json`
    - `update_company_todo` -> records per-thread `operator_gate` on `done/dismissed` (preventing single-slot resurrection while keeping sibling threads active; transitions company to `price_card_pool / dormant` only when `rem_open == 0`)
    - `merge_companies` -> runs 0-Token `merge_memory_docs` preserving historical `quote_matrix` & `operation_constraints`, then schedules `company_merge` reconciliation
    - `unbind_company_contact` -> calls `detach_contact_from_memory_doc` (moving detached contact's threads to newly split company or removing them)
  - Dual-anchor chronological snapshot (`ingest_seq` delta detection + `ORDER BY sent_at ASC` timeline assembly), `noop` zero-mutation short response, L1 30-day forward page scan, continuous FIFO `dirty_since` drain, cross-region spillover seeding, and `deepseek-flash` `thinking={"type": "disabled"}`

- [ ] **Step 1: Write the failing test in `tests/test_cloud_m2_memory_ledger_and_agent_v2.py`**

Verify 7 critical behaviors:
1. **`noop` zero-drift & multi-route quote retention**: Greeting/noise message triggers `{"action": "noop"}` leaving `memory_doc_json` byte-identical (preserving prior Germany `15.8/kg (>500kg)` special quote across subsequent Poland rail chats).
2. **Cross-module lock, merge & unbind consistency**: Manual edit locking `preferred_channels="卡航包税"` cannot be overwritten by subsequent AI `patch`; `merge_companies` preserves both companies' `quote_matrix` & `operation_constraints`; `unbind_company_contact(split)` cleanly migrates that contact's thread out of the original company's `memory_doc_json`.
3. **Compaction & cold archive**: Closing 8 historical threads keeps `active_threads` containing only open threads and caps `recent_outcomes` at 5 items (`len(json) < 4500`).
4. **Out-of-order delayed backfill preserves `sent_at` timeline**: Company analyzed to `16:00` (`ingest_seq=10`) receives delayed push from `14:20` (`ingest_seq=11`); Agent receives timeline strictly ordered `14:00 -> 14:20 -> 15:10 -> 16:00`.
5. **Unlimited `topic_key` parallel todos & per-slot `operator_gate`**: 4 concurrent threads create 4 open AI todos; updating 1 thread evolves it in-place (still 4 todos); completing 1 todo closes ONLY that todo, keeps company `followup_mode='active'`, and prevents that completed slot from resurrecting when another thread gets a message.
6. **30-day forward initial scan & FIFO drain**: New group scans all 110 messages from last 20 days forward while skipping 90-day-old dead messages; 55 dirty companies drain completely in `dirty_since ASC` order.
7. **Dual-region & `deepseek-flash` non-thinking**: Colleague B labeled `"我方（美区小李）"`; US merchant asking about Germany sea freight auto-seeds `eu` `cross_region` company; `deepseek-flash` sends `thinking={"type": "disabled"}`.

- [ ] **Step 2: Run test to verify it fails**

Run: `PYTHONPATH=src pytest tests/test_cloud_m2_memory_ledger_and_agent_v2.py -q`
Expected: FAIL

- [ ] **Step 3: Implement full `memory_ledger.py` hooks, `noop/patch` Agent 2.0 loop, 30-day scan, FIFO drain, and dual-region routing**

Maintain backward compatibility with existing Schema 42 `AgentCommitOutput` payloads in unit tests by normalizing legacy `commit` objects into `MemoryPatch` automatically.

- [ ] **Step 4: Run tests to verify pass**

Run: `PYTHONPATH=src pytest tests/test_cloud_m2_memory_ledger_and_agent_v2.py tests/test_v2_schema42_business_agent.py tests/test_v2_schema39_rolling_engine.py tests/test_v2_companies_workspace.py -q`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add src/wechat_agent/v2 tests/test_cloud_m2_memory_ledger_and_agent_v2.py
git commit -m "feat(cloud-m2): add CompanyMemoryDoc ledger, cross-module sync hooks, dual-anchor timeline & unlimited slot todos"
```

### Task 6: 按公司聚合的待办 Feed 接口、记忆账本读写 API、分大区/负责人隔离与多同事私聊标注

**Files:**
- Modify: `src/wechat_agent/v2/companies_service.py`, `src/wechat_agent/api/v2_companies.py`, `src/wechat_agent/api/v2_workspace.py`, `src/wechat_agent/api/messages.py`, `src/wechat_agent/messages/timeline.py`
- Test: `tests/test_cloud_m2_scoped_apis.py`

**Interfaces:**
- Consumes: `require_cloud_user` (Task 2), `memory_ledger` & regional companies (Task 5)
- Produces:
  - `/api/v2/todos/feed` returns `company_groups: list[CompanyTodoGroup]` (each company card ordered by its most urgent open todo, carrying company header metadata + `todos: list[TodoItem]`) alongside flat `items`
  - `GET /api/v2/companies/{company_id}` includes parsed `memory_doc: CompanyMemoryDoc`; `PATCH /api/v2/companies/{company_id}/memory-doc` allows manual editing/removal of `quote_matrix`, `cargo_traits`, `operation_constraints`, `contact_roles`, `recent_outcomes`
  - `region: Literal["eu", "us"] = "eu"` & admin `owner_user_id` filtering + `POST /api/v2/companies/batch-assign`
  - Strict `403` enforcement for `rep` on unowned companies & timelines; `私聊（<同事姓名> ↔ <客户名>）` chronological message labels

- [ ] **Step 1: Write the failing test in `tests/test_cloud_m2_scoped_apis.py`**

Verify: (1) `/api/v2/todos/feed` aggregates 4 parallel todos of one company into 1 `company_groups` card ordered by most urgent todo; (2) `PATCH /api/v2/companies/{id}/memory-doc` updates `operation_constraints` / deletes a stale quote atomically; (3) `rep_eu_1` receives `403` on `rep_eu_2`'s company detail, memory-doc, and message drawer; (4) `admin` filters/batch-assigns across `eu`/`us` and sees `私聊（欧区小张 ↔ 蓝禾王总）` source labels.

- [ ] **Step 2: Run test to verify it fails**

Run: `PYTHONPATH=src pytest tests/test_cloud_m2_scoped_apis.py -q`
Expected: FAIL

- [ ] **Step 3: Implement company-grouped todo feed, `memory-doc` API, region/owner RBAC, and private chat source labels**

- [ ] **Step 4: Run full backend test suite to verify zero regressions**

Run: `PYTHONPATH=src pytest -q`
Expected: All existing 584 + new M1/M2 backend tests PASS

- [ ] **Step 5: Commit**

```bash
git add src/wechat_agent/api src/wechat_agent/messages src/wechat_agent/v2 tests/test_cloud_m2_scoped_apis.py
git commit -m "feat(cloud-m2): add company-grouped todo feed, memory-doc API, region/owner RBAC & multi-operator chat labels"
```

## Milestone M3：云端多角色前端工作台（按公司聚合待办 + 记忆账本抽屉）与 `团队与采集` 管理中心

### Task 7: 按公司聚合多待办视图、公司详情「记忆账本」抽屉、云端登录、欧/美切换与指派交互

**Files:**
- Create: `frontend/src/features/cloud/LoginPage.tsx`
- Modify: `frontend/src/api/types.ts`, `frontend/src/api/client.ts`, `frontend/src/app/App.tsx`, `frontend/src/features/v2/WorkspaceOverviewPage.tsx`, `frontend/src/features/v2/CompanyArchivePage.tsx`, `frontend/src/features/v2/CompanyBentoRoom.tsx`, `frontend/src/features/settings/SettingsPage.tsx`, `frontend/src/styles.css`
- Test: `frontend/src/features/cloud/CloudWorkspaceRBAC.test.tsx`

**Interfaces:**
- Consumes: `/api/cloud/auth/*`, company-grouped `/api/v2/todos/feed`, `memory_doc` on `/api/v2/companies/{id}` (Tasks 2 & 6)
- Produces:
  - **Company-grouped `WorkspaceOverviewPage`**: one card per company with all matching sub-todos listed cleanly inside and independent per-todo actions
  - **`CompanyBentoRoom`「记忆账本」抽屉**: displays structured `quote_matrix` (multi-route historical quotes), `contact_roles`, `cargo_traits & operation_constraints`, and `recent_outcomes`, supporting inline manual add/delete + JSON copy/export
  - Session-aware `LoginPage`, `欧区 | 美区` switcher, admin `负责人` filter & `指派给 / 批量指派`, `跨区线索` badge, and slimmed personal `SettingsPage`

- [ ] **Step 1: Write the failing frontend test in `frontend/src/features/cloud/CloudWorkspaceRBAC.test.tsx`**

Verify: (1) 4 parallel todos of one company render inside 1 aggregated company card with independent complete/snooze controls; (2) opening「记忆账本」in `CompanyBentoRoom` displays multi-route `quote_matrix` & `operation_constraints` and allows deleting a stale constraint; (3) `401` renders `LoginPage`, `rep` sees zero owner-filter clutter, `admin` switches `欧区` <-> `美区` and reassigns owners with zero native `<select>`.

- [ ] **Step 2: Run test to verify it fails**

Run: `npm --prefix frontend run test:unit -- --run src/features/cloud/CloudWorkspaceRBAC.test.tsx`
Expected: FAIL

- [ ] **Step 3: Implement company-grouped `WorkspaceOverviewPage`, `CompanyBentoRoom` memory ledger drawer, `LoginPage`, EU/US & owner controls, and cloud `SettingsPage`**

- [ ] **Step 4: Run test to verify pass**

Run: `npm --prefix frontend run test:unit -- --run`
Expected: All unit tests PASS

- [ ] **Step 5: Commit**

```bash
git add frontend/src
git commit -m "feat(cloud-m3): add company-grouped todos, memory ledger drawer, cloud login & EU/US owner controls"
```

### Task 8: 管理员专属 `团队与采集` 一级管理页

**Files:**
- Create: `frontend/src/features/cloud/TeamAndCollectorsPage.tsx`
- Modify: `frontend/src/app/App.tsx`, `frontend/src/styles.css`
- Test: `frontend/src/features/cloud/TeamAndCollectorsPage.test.tsx`

**Interfaces:**
- Consumes: `/api/cloud/admin/users`, `/api/cloud/admin/collectors`, `/api/cloud/admin/blacklist`, `/api/model` (Tasks 2, 3, 4)
- Produces:
  - 3-section `TeamAndCollectorsPage` (`成员账号与一键移交`、`工作微信与采集器心跳监控`、`全局黑名单与云端 deepseek-flash 配置`)

- [ ] **Step 1: Write the failing frontend test in `frontend/src/features/cloud/TeamAndCollectorsPage.test.tsx`**

- [ ] **Step 2: Run test to verify it fails**

Run: `npm --prefix frontend run test:unit -- --run src/features/cloud/TeamAndCollectorsPage.test.tsx`
Expected: FAIL

- [ ] **Step 3: Implement `TeamAndCollectorsPage.tsx` and mount as 5th sidebar tab for `admin`**

- [ ] **Step 4: Run full frontend tests and production build**

Run: `npm --prefix frontend run test:unit -- --run && npm --prefix frontend run build`
Expected: All frontend tests PASS and `tsc -b && vite build` exits 0

- [ ] **Step 5: Commit**

```bash
git add frontend/src
git commit -m "feat(cloud-m3): add TeamAndCollectorsPage admin console for seats, collector heartbeats & blacklist"
```

## Milestone M4：升级版 Mac 采集守护端（兼容微信 `4.1.x ~ 4.2.x+`）与腾讯云 `2核2G` 公网 IP 部署包

### Task 9: 升级 `wx-cli` 4.2+ 密钥兼容与 Mac 静默推送守护进程（`crm-collector`）

**Files:**
- Create: `patches/wx-cli/identity-names-v2.patch`
- Create: `scripts/wx_key_macos_42.py`
- Create: `src/wechat_agent/collector_daemon/__init__.py`
- Create: `src/wechat_agent/collector_daemon/state_db.py`
- Create: `src/wechat_agent/collector_daemon/pusher.py`
- Create: `src/wechat_agent/collector_daemon/cli.py`
- Create: `scripts/install-mac-collector.sh`
- Modify: `patches/wx-cli/manifest.json`, `pyproject.toml`
- Test: `tests/test_cloud_m4_mac_collector_daemon.py`

**Interfaces:**
- Consumes: `/api/collector/v1/*` (Tasks 3 & 4), local `wx-cli` `127.0.0.1:9100`
- Produces:
  - `CollectorDaemon` + `wechat-collector` CLI + `scripts/install-mac-collector.sh` (`LaunchAgent`)

- [ ] **Step 1: Write the failing test in `tests/test_cloud_m4_mac_collector_daemon.py`**

- [ ] **Step 2: Run test to verify it fails**

Run: `PYTHONPATH=src pytest tests/test_cloud_m4_mac_collector_daemon.py -q`
Expected: FAIL

- [ ] **Step 3: Implement `wx-cli` patch v2, `wx_key_macos_42.py`, `collector_daemon/*`, and `install-mac-collector.sh`**

- [ ] **Step 4: Run tests to verify pass**

Run: `PYTHONPATH=src pytest tests/test_cloud_m4_mac_collector_daemon.py tests/test_wx_cli_installer.py -q`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add patches/wx-cli scripts/wx_key_macos_42.py scripts/install-mac-collector.sh src/wechat_agent/collector_daemon pyproject.toml tests/test_cloud_m4_mac_collector_daemon.py
git commit -m "feat(cloud-m4): add WeChat 4.2+ Mac collector daemon, LaunchAgent installer & resync cursor engine"
```

### Task 10: 腾讯云轻量 `2核 2GB` 公网 IP 一键部署套件与云端部署手册

**Files:**
- Create: `deploy/cloud/Dockerfile`, `deploy/cloud/docker-compose.yml`, `deploy/cloud/Caddyfile`
- Create: `scripts/deploy-cloud.sh`, `scripts/backup-cloud-sqlite.sh`, `docs/CLOUD_SETUP.md`
- Modify: `docs/README.md`
- Test: `tests/test_cloud_m4_deploy_bundle.py`

**Interfaces:**
- Consumes: All M1–M4 server & collector modules
- Produces:
  - Pre-built `frontend/dist` Docker bundle (`--workers 1`, Caddy `tls internal` over Public IP, `2GB /swapfile`, exported `/data/collector-ca.crt`, daily `sqlite3 .backup` cron) + `docs/CLOUD_SETUP.md`

- [ ] **Step 1: Write the failing test in `tests/test_cloud_m4_deploy_bundle.py`**

- [ ] **Step 2: Run test to verify it fails**

Run: `PYTHONPATH=src pytest tests/test_cloud_m4_deploy_bundle.py -q`
Expected: FAIL

- [ ] **Step 3: Implement `deploy/cloud/*`, `scripts/deploy-cloud.sh`, `scripts/backup-cloud-sqlite.sh`, and `docs/CLOUD_SETUP.md`**

- [ ] **Step 4: Run full project verification suite**

Run: `PYTHONPATH=src pytest -q && npm --prefix frontend run test:unit -- --run && npm --prefix frontend run build`
Expected: 100% PASS across backend tests, frontend tests, and production bundle build

- [ ] **Step 5: Commit**

```bash
git add deploy/cloud scripts/deploy-cloud.sh scripts/backup-cloud-sqlite.sh docs/CLOUD_SETUP.md docs/README.md tests/test_cloud_m4_deploy_bundle.py
git commit -m "feat(cloud-m4): add Tencent Lighthouse 2C2G public-IP TLS deploy bundle, swap guard & cloud guide"
```
