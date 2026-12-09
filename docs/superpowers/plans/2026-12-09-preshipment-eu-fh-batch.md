# 发货前待办与 EU-FH 发货批次台账改造实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 将 V2 工作台收口为平台欧区半托管头程备货产品视角：以 `EU-FH` 平台发货单号为主键建立「发货批次台账 + 平台未下单闭环核实（方案 A）」，并将 AI 摘要、渠道口径（海运 / 班列 / 卡航）与跟进待办严格聚焦于发货前需求。

**Architecture:** 在 Schema 30 的 `merchant_demand_entries` 上通过 Schema 31 增加 `order_no`、`channel`、`order_status`、`resolution_note` 及单号唯一索引；引入零 AI 消耗的 `EU-FH` 正则回溯扫描器锁定首次下单日期，再由收口后的 `summarizer.py` 补全批次摘要、提取未下单备货意向并自动联动生成核实待办；前端将 7 类杂项收口为批次台账 + 方案 A 一键核销交互。

**Tech Stack:** Python 3.12 / FastAPI / SQLite (Schema 31) / Pydantic v2 / React 19 / TypeScript / Vite 8 / Vitest / Pytest

**Spec:** `docs/superpowers/specs/2026-12-09-preshipment-eu-fh-batch-design.md`

## Global Constraints

- 渠道口径全链路统一为 **`海运`、`班列`、`卡航`** 三种（历史聊天中的“海卡/海派/整柜/拼箱”归一为 `海运`，“铁路/铁派/火车”归一为 `班列`，“卡派”归一为 `卡航`）。
- 备货记录 `category` 收口为 **`发货批次`** 与 **`备货意向`** 两类；`order_status` 取值为 `ordered | unverified_intent | converted | external | cancelled`。
- 平台发货单号正则固定为 `r"EU-FH[A-Za-z0-9-]+"`（大小写不敏感提取、统一大写存储）；同一商家同一 `order_no` 严格一单一档，**锁定首次出现日期**。
- 方案 A 闭环联动：新增 `unverified_intent`（平台未下单 · 待核实）时，自动向 `merchant_todos` 追加一条带 `dedupe_key` 的核实建议待办（忽略后永不复发）。
- 发货后履约黑名单（清关、查验、付款、账期、开票、尾程派送、仓库复测、面单/箱唛、打单接口超时）严禁生成 `suggested_todos` 或写入 `blocker`。
- 所有 Schema 迁移与数据清理均向后兼容 Schema 30，**严禁删除 `source='manual'` 的人工记录**。

## Review Focus

1. **老 `EU-FH` 单号数周后因查验/对账被重提**：按时间升序扫入后 `INSERT OR IGNORE` 锁定首次出现日期，后续重提绝不覆写 `event_date`、不重复建档（Task 2 测试锁定）。
2. **单条消息同时出现多个 `EU-FH` 单号（如盐田/天津分港）**：正则必须拆出全部单号并各自生成独立批次记录，共享该原文 ID（Task 2 测试锁定）。
3. **「平台未下单」意向补录已存在的 `EU-FH` 单号**：`PATCH /demand-entries/{id}` 遇到目标 `order_no` 已被正则提前建档时，不得触发 UNIQUE 冲突 500，而应将意向标记为 `converted` 并记录关联单号（Task 4 测试锁定）。
4. **发货后履约对话（清关/查验/付款/打单超时）触发 AI 刷新**：`summarizer` 必须将其过滤，不生成发货后待办，且不覆写已有有效 `blocker`（Task 3 测试锁定）。
5. **升级前旧库残留的 7 类历史记录（如 `异常卡点`/`合规资质`）**：列表接口和前端分组/筛选必须平稳兼容展示，且提供一键清理旧 AI 非批次噪声而不误删人工记录（Task 4 & Task 5 测试锁定）。

---

## File Structure

- **Create**: `src/wechat_agent/storage/migrations/030_preshipment_eu_fh_batches.sql` — Schema 31 迁移（扩展 `merchant_demand_entries` 字段与 `order_no` 部分唯一索引）
- **Modify**: `src/wechat_agent/storage/db.py` — `SCHEMA_VERSION` 从 `30` 升至 `31`
- **Create**: `src/wechat_agent/v2/shipment_scanner.py` — `EU-FH` 正则提取、渠道归一化、按时间升序零消耗回溯扫描器
- **Modify**: `src/wechat_agent/v2/context_loader.py` — 高优业务关键词补充 `EU-FH`、`海运`、`班列`、`卡航`
- **Modify**: `src/wechat_agent/v2/summarizer.py` — 改写 `SUMMARIZE_PROMPT` 为发货前视角 + 方案 A 自动联动核实待办 + 刷新前先跑单号扫描
- **Modify**: `src/wechat_agent/api/v2_workspace.py` — 扩展 `demand-entries` 字段、新增 `PATCH` 闭环核销、`POST /pipeline/backfill-shipments`、`POST /demand-entries/cleanup-legacy` 及卡片批次计数
- **Modify**: `frontend/src/api/types.ts` — 新增 `V2Channel`、`V2DemandOrderStatus` 及卡片 `shipment_batch_count` / `unverified_intent_count`
- **Modify**: `frontend/src/features/v2/workspaceState.ts` & `workspaceState.test.ts` — 更新渠道常量与按 `order_status` 过滤的分组函数
- **Modify**: `frontend/src/features/v2/DemandTimelinePane.tsx` — 发货批次台账视图（`EU-FH` 徽章+复制、渠道标签、方案 A 一键核销交互、发货前 Bento 文案）
- **Modify**: `frontend/src/features/v2/FollowUpTodoPane.tsx` — 发货前待办引导文案与三渠道示例
- **Modify**: `frontend/src/features/v2/MerchantQueuePane.tsx` — 队列卡片展示 `已发 N 批` / `未下单 N` 轻量标签
- **Modify**: `frontend/src/features/v2/V2WorkspacePage.tsx` — 接入单号回溯按钮、方案 A 闭环核销接口与旧噪声清理
- **Modify**: `frontend/src/styles/v2.css` — 补充 `EU-FH` 单号徽章、未下单警示条、方案 A 核销操作条样式
- **Create / Modify Tests**:
  - `tests/test_schema31_preshipment_batches.py`
  - `tests/test_shipment_scanner.py`
  - `tests/test_v2_timeline_and_todos.py`

---

### Task 1: Schema 31 迁移（扩展 `merchant_demand_entries` 批次单号与闭环状态）

**Files:**
- Create: `src/wechat_agent/storage/migrations/030_preshipment_eu_fh_batches.sql`
- Modify: `src/wechat_agent/storage/db.py`
- Test: `tests/test_schema31_preshipment_batches.py`

**Interfaces:**
- Consumes: `src/wechat_agent/storage/migrations/029_merchant_timeline_and_todos.sql`
- Produces:
  - `SCHEMA_VERSION = 31`
  - `merchant_demand_entries` 新增列：`order_no TEXT NOT NULL DEFAULT ''`, `channel TEXT NOT NULL DEFAULT ''`, `order_status TEXT NOT NULL DEFAULT 'ordered'`, `resolution_note TEXT NOT NULL DEFAULT ''`
  - 部分唯一索引：`uq_demand_order_no ON merchant_demand_entries(account_id, contact_id, order_no) WHERE order_no != ''`

- [ ] **Step 1: Write the failing test**

创建 `tests/test_schema31_preshipment_batches.py`：
```python
import sqlite3
import pytest
from wechat_agent.storage.db import SCHEMA_VERSION, migrate, open_db


def test_schema_31_adds_order_no_and_enforces_unique_batch_per_merchant(tmp_path):
    assert SCHEMA_VERSION == 31
    conn = open_db(tmp_path / "schema31.sqlite3")
    migrate(conn)
    assert conn.execute("SELECT version FROM schema_version WHERE singleton=1").fetchone()[0] == 31

    cols = {r[1] for r in conn.execute("PRAGMA table_info(merchant_demand_entries)")}
    assert {"order_no", "channel", "order_status", "resolution_note"} <= cols

    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'Me')")
    conn.execute("INSERT INTO contacts(account_id, contact_id, remark, role) VALUES ('acc1', 'm1', 'Azsm', 'merchant')")
    conn.execute(
        "INSERT INTO merchant_demand_entries(entry_id, account_id, contact_id, event_date, category, summary, order_no, channel, order_status, dedupe_key) "
        "VALUES ('e1', 'acc1', 'm1', '2026-11-13', '发货批次', '盐田发德国', 'EU-FH2611120002013', '海运', 'ordered', 'order:EU-FH2611120002013')"
    )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO merchant_demand_entries(entry_id, account_id, contact_id, event_date, category, summary, order_no, channel, order_status, dedupe_key) "
            "VALUES ('e2', 'acc1', 'm1', '2026-12-05', '发货批次', '查验重提', 'EU-FH2611120002013', '海运', 'ordered', 'other-key')"
        )
    # 两条空 order_no 的备货意向允许共存
    conn.execute(
        "INSERT INTO merchant_demand_entries(entry_id, account_id, contact_id, event_date, category, summary, order_no, channel, order_status, dedupe_key) "
        "VALUES ('i1', 'acc1', 'm1', '2026-12-01', '备货意向', '300箱德国海运', '', '海运', 'unverified_intent', 'intent-1')"
    )
    conn.execute(
        "INSERT INTO merchant_demand_entries(entry_id, account_id, contact_id, event_date, category, summary, order_no, channel, order_status, dedupe_key) "
        "VALUES ('i2', 'acc1', 'm1', '2026-12-08', '备货意向', '100箱波兰班列', '', '班列', 'unverified_intent', 'intent-2')"
    )
    conn.close()
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest -q tests/test_schema31_preshipment_batches.py`
Expected: FAIL (`AssertionError: assert 30 == 31`)

- [ ] **Step 3: Create `030_preshipment_eu_fh_batches.sql` and bump `SCHEMA_VERSION = 31`**

在 `030_preshipment_eu_fh_batches.sql` 中 `ALTER TABLE merchant_demand_entries` 新增 `order_no`、`channel`、`order_status`、`resolution_note` 4 列，建立 `CREATE UNIQUE INDEX IF NOT EXISTS uq_demand_order_no ON merchant_demand_entries(account_id, contact_id, order_no) WHERE order_no != ''` 与 `idx_demand_entries_status` 索引；更新 `db.py` 中 `SCHEMA_VERSION = 31`。

- [ ] **Step 4: Run test to verify it passes**

Run: `.venv/bin/pytest -q tests/test_schema31_preshipment_batches.py`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add src/wechat_agent/storage/migrations/030_preshipment_eu_fh_batches.sql src/wechat_agent/storage/db.py tests/test_schema31_preshipment_batches.py
git commit -m "feat(storage): add Schema 31 EU-FH order_no and pre-shipment closure columns"
```

---

### Task 2: `EU-FH` 确定性单号提取与零消耗回溯扫描器

**Files:**
- Create: `src/wechat_agent/v2/shipment_scanner.py`
- Test: `tests/test_shipment_scanner.py`

**Interfaces:**
- Consumes: Task 1 (`merchant_demand_entries.order_no`, `uq_demand_order_no`)
- Produces:
  - `VALID_CHANNELS: tuple[str, ...] = ("海运", "班列", "卡航")`
  - `extract_eu_fh_orders(text: str) -> list[str]`
  - `normalize_channel(text: str) -> str`（返回 `"海运" | "班列" | "卡航" | ""`）
  - `backfill_merchant_shipments(conn: sqlite3.Connection, account_id: str, contact_id: str | None = None) -> dict`（返回 `{"merchants_scanned": int, "orders_found": int, "orders_inserted": int}`）

- [ ] **Step 1: Write the failing tests (covering Review Focus #1 & #2)**

创建 `tests/test_shipment_scanner.py`，覆盖：
1. `extract_eu_fh_orders("订单号eu-fh2611120002013---盐田 订单号EU-FH2611120002017---天津")` 返回 `["EU-FH2611120002013", "EU-FH2611120002017"]`。
2. `normalize_channel` 映射验证：`海派/海卡/整柜` -> `海运`，`铁路/铁派/火车/班列` -> `班列`，`卡航/卡派` -> `卡航`，`空派` -> `""`。
3. `backfill_merchant_shipments` 端到端测试：
   - 11 月 13 日消息含 2 个单号（盐田/天津），12 月 5 日查验消息再次提及其中一个单号；
   - 运行回溯后仅落库 2 条 `category='发货批次', order_status='ordered'`；
   - 重复提及的单号 `event_date` 锁定为 `2026-11-13`（绝不被 `2026-12-05` 覆盖）；
   - 再次运行回溯 `orders_inserted == 0`（完全幂等）。

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest -q tests/test_shipment_scanner.py`
Expected: FAIL (`ModuleNotFoundError: wechat_agent.v2.shipment_scanner`)

- [ ] **Step 3: Implement `src/wechat_agent/v2/shipment_scanner.py`**

按 `sent_at ASC` 扫描目标商家关联会话中含 `EU-FH`（`LIKE '%EU-FH%'`）的消息，逐条提取 `order_no`、首次北京日期 `beijing_day_str(sent_at)`、归一化 `channel` 与精简上下文摘要（截断至 80 字），以 `dedupe_key = f"order:{order_no}"` 执行 `INSERT OR IGNORE INTO merchant_demand_entries`。

- [ ] **Step 4: Run test to verify it passes**

Run: `.venv/bin/pytest -q tests/test_shipment_scanner.py`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add src/wechat_agent/v2/shipment_scanner.py tests/test_shipment_scanner.py
git commit -m "feat(v2): add deterministic EU-FH shipment scanner and channel normalizer"
```

---

### Task 3: AI Prompt 发货前收口、方案 A 自动联动待办与上下文关键词对齐

**Files:**
- Modify: `src/wechat_agent/v2/context_loader.py`
- Modify: `src/wechat_agent/v2/summarizer.py`
- Test: `tests/test_v2_timeline_and_todos.py`

**Interfaces:**
- Consumes: Task 2 (`extract_eu_fh_orders`, `normalize_channel`, `backfill_merchant_shipments`)
- Produces:
  - `DEMAND_CATEGORIES = ("发货批次", "备货意向")`
  - `DemandEntryDraft` 增加 `order_no: str = ""`、`channel: str = ""`
  - `refresh_merchant_card` 在调用 LLM 前自动对该商家执行 `backfill_merchant_shipments`，在写入 `category == "备货意向"` 且 `order_no == ""` 时自动落库 `order_status = "unverified_intent"` 并向 `merchant_todos` 插入去重后的核实建议待办（`dedupe_key = f"verify_intent:{entry_dedupe_key}"`）。

- [ ] **Step 1: Write the failing tests (covering Review Focus #4 & Plan A auto-todo)**

在 `tests/test_v2_timeline_and_todos.py` 新增/更新用例：
1. `test_ai_refresh_creates_unverified_intent_and_auto_links_verification_todo`：AI 返回一条无单号的 `备货意向`（如 `300箱德国海运`）后，`merchant_demand_entries` 中落库 `order_status='unverified_intent', channel='海运'`，且 `merchant_todos` 自动生成一条 `status='suggested'` 的核实未下单待办；若用户忽略该待办后再次刷新，绝不复活。
2. `test_ai_refresh_updates_existing_eu_fh_summary_without_changing_first_date`：先由正则扫入 `EU-FH2611120002013`（日期 `2026-11-13`），AI 刷新带回更清晰的批次摘要时只润色摘要与渠道，不改动 `event_date`、不新增重复行。
3. `test_preshipment_prompt_contains_three_channels_and_postshipment_blacklist`：断言 `SUMMARIZE_PROMPT` 明确包含 `海运`、`班列`、`卡航`、`EU-FH`，以及发货后黑名单（`清关`、`查验`、`付款`、`尾程派送`、`面单`）。

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest -q tests/test_v2_timeline_and_todos.py`
Expected: FAIL

- [ ] **Step 3: Update `context_loader.py` and `summarizer.py`**

1. `context_loader.py`：`BUSINESS_RE` 加入 `EU-FH|海运|班列|卡航`，移除非必要杂项词。
2. `summarizer.py`：
   - 改写 `SUMMARIZE_PROMPT`：明确三渠道（`海运` / `班列` / `卡航`）、两类备货记录（`发货批次` 必须带 `EU-FH` 单号；`备货意向` 仅记录明确箱数/方数/目的国但未出单号的计划）、发货前待办白名单与发货后履约黑名单（清关/查验/付款/账期/开票/面单/尾程派送/打单报错）。
   - `refresh_merchant_card` 流程：先调 `backfill_merchant_shipments(conn, account_id, contact_id)`；解析 `demand_entries` 时统一 `normalize_channel` 与 `order_no` 大写；带 `order_no` 的走 `ON CONFLICT(account_id, contact_id, order_no)` 仅在原摘要为正则原始摘录时润色摘要、绝不改 `event_date`；无 `order_no` 的落库 `category='备货意向', order_status='unverified_intent'` 并自动插入一条 `核实平台未下单：{summary[:30]}` 的 `suggested` 待办。

- [ ] **Step 4: Run test to verify it passes**

Run: `.venv/bin/pytest -q tests/test_v2_timeline_and_todos.py`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add src/wechat_agent/v2/context_loader.py src/wechat_agent/v2/summarizer.py tests/test_v2_timeline_and_todos.py
git commit -m "feat(v2): tighten AI prompt to pre-shipment 3 channels and auto-link unverified intent todos"
```

---

### Task 4: REST API 适配（方案 A 闭环核销、一键单号回溯、旧噪声清理与批次计数）

**Files:**
- Modify: `src/wechat_agent/api/v2_workspace.py`
- Test: `tests/test_v2_timeline_and_todos.py`

**Interfaces:**
- Consumes: Task 1, Task 2 (`backfill_merchant_shipments`, `normalize_channel`), Task 3 (`DEMAND_CATEGORIES`)
- Produces:
  - `V2MerchantCard` 新增 `shipment_batch_count: int`、`unverified_intent_count: int`
  - `GET /api/v2/merchants/{contact_id}/demand-entries` 返回增加 `order_no`, `channel`, `order_status`, `resolution_note`
  - `POST /api/v2/merchants/{contact_id}/demand-entries` 支持 `order_no`、`channel`、`order_status`
  - `PATCH /api/v2/merchants/{contact_id}/demand-entries/{entry_id}`（方案 A 闭环：`action` in `convert | external | cancelled`, `order_no?`, `resolution_note?`）
  - `POST /api/v2/pipeline/backfill-shipments`（零 AI 消耗全量扫 `EU-FH` 单号）
  - `POST /api/v2/merchants/{contact_id}/demand-entries/cleanup-legacy`（清理旧版 AI 非批次噪声，保留 `source='manual'` 与所有 `order_no != ''` 记录）

- [ ] **Step 1: Write the failing tests (covering Review Focus #3 & #5)**

在 `tests/test_v2_timeline_and_todos.py` 新增 API 测试：
1. 创建一条 `unverified_intent`（`unverified_intent_count == 1`），调用 `PATCH` 补录一个**尚未存在**的 `EU-FH2612090001` -> 原地升级为 `category='发货批次', order_status='ordered'`，`shipment_batch_count == 1, unverified_intent_count == 0`。
2. 再创建一条 `unverified_intent`，调用 `PATCH` 补录**已存在**的 `EU-FH2612090001` -> 返回 200（无 UNIQUE 500 报错），该意向变为 `order_status='converted'` 且 `resolution_note` 记录已关联单号。
3. 再创建一条 `unverified_intent`，调用 `PATCH` 标记 `external` + `resolution_note='客户反馈海运比外部货代贵200/方'` -> 状态变为 `external`，`unverified_intent_count == 0`。
4. 验证 `POST /api/v2/pipeline/backfill-shipments` 与 `POST /api/v2/merchants/m1/demand-entries/cleanup-legacy`（旧 AI 噪声被删，手工记录与 `EU-FH` 批次完好保留）。

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest -q tests/test_v2_timeline_and_todos.py`
Expected: FAIL (`404 Not Found` / missing fields)

- [ ] **Step 3: Implement endpoints and card counters in `src/wechat_agent/api/v2_workspace.py`**

按上述接口签名实现 `PATCH /demand-entries/{entry_id}`（含 `order_no` 冲突归并处理）、`POST /pipeline/backfill-shipments`、`POST /demand-entries/cleanup-legacy`，并在 `list_v2_merchants` / `build_merchant_card_response` 中批量汇总 `shipment_batch_count`（`order_status='ordered'`）和 `unverified_intent_count`（`order_status='unverified_intent'`）。

- [ ] **Step 4: Run test to verify it passes**

Run: `.venv/bin/pytest -q tests/test_v2_timeline_and_todos.py`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add src/wechat_agent/api/v2_workspace.py tests/test_v2_timeline_and_todos.py
git commit -m "feat(api): add EU-FH backfill, Plan-A intent closure, and legacy noise cleanup endpoints"
```

---

### Task 5: 前端交互与视觉适配（批次台账、方案 A 闭环操作、三渠道与队列计数）

**Files:**
- Modify: `frontend/src/api/types.ts`
- Modify: `frontend/src/features/v2/workspaceState.ts`
- Modify: `frontend/src/features/v2/workspaceState.test.ts`
- Modify: `frontend/src/features/v2/DemandTimelinePane.tsx`
- Modify: `frontend/src/features/v2/FollowUpTodoPane.tsx`
- Modify: `frontend/src/features/v2/MerchantQueuePane.tsx`
- Modify: `frontend/src/features/v2/V2WorkspacePage.tsx`
- Modify: `frontend/src/styles/v2.css`

**Interfaces:**
- Consumes: Task 4 API 响应与请求结构
- Produces:
  - `V2Channel = "海运" | "班列" | "卡航" | ""`
  - `V2DemandOrderStatus = "ordered" | "unverified_intent" | "converted" | "external" | "cancelled"`
  - `V2DemandFilter = "all" | "ordered" | "unverified_intent" | "closed"`
  - `groupDemandEntriesByDate(entries, filter: V2DemandFilter, limit?: number)`（兼容旧历史记录）

- [ ] **Step 1: Write the failing Vitest unit test**

在 `frontend/src/features/v2/workspaceState.test.ts` 新增/更新用例：验证 `groupDemandEntriesByDate` 按 `"all" | "ordered" | "unverified_intent" | "closed"` 过滤，并兼容旧记录（`order_status` 为空或旧分类名时不崩溃）。

- [ ] **Step 2: Run Vitest to verify it fails**

Run: `cd frontend && npx vitest run src/features/v2/workspaceState.test.ts`
Expected: FAIL

- [ ] **Step 3: Update types, state helpers, V2 components, and CSS**

1. `types.ts` & `workspaceState.ts`：更新类型与 `CHANNELS = ["海运", "班列", "卡航"]`、按 `order_status` 分组过滤逻辑。
2. `DemandTimelinePane.tsx`：
   - 顶部 4 张 Bento 卡片收口为发货前视角文案（`未下单卡点` / `关注渠道与报价时效（海运/班列/卡航）` / `近期货品与货量` / `发货前沟通摘要`）。
   - 时间线头部精简为 4 个状态筛选（`全部` / `已出单号 EU-FH` / `平台未下单 · 待核实` / `已归档`）+ 手动补记表单（日期 + `EU-FH` 单号 + 渠道下拉 + 货量摘要）。
   - `ordered` 行展示可一键复制的 `EU-FH...` 徽章与渠道标签；`unverified_intent` 行展示琥珀色 **`平台未下单 · 待核实`** 徽章与 3 个内联收口按钮（`补录单号` / `走了外部` / `取消`），展开轻量输入框即可提交 `PATCH`；`external`/`cancelled`/`converted` 行展示灰色归档结果与原因。
3. `FollowUpTodoPane.tsx`：更新输入框 placeholder 与引导说明为发货前动作（海运/班列/卡航报价、时效、截单、核实未下单）。
4. `MerchantQueuePane.tsx`：在 `.ag-queue-foot` 展示轻量批次标签（`已发 N 批`、`待核实 N`）。
5. `V2WorkspacePage.tsx`：顶部工具栏增加轻量 `扫描 EU-FH 单号` 按钮（调用 `POST /api/v2/pipeline/backfill-shipments`）；接线 `resolveDemandEntry`；若检测到当前商家存在旧版噪声记录，在档案头提供一次性的 `清理旧杂项` 入口。
6. `v2.css`：新增 `.ag-order-badge`、`.ag-channel-tag`、`.ag-intent-badge`、`.ag-intent-actions`、`.ag-intent-resolve-box`、`.ag-mini-batch` 样式，保持全套 `ag-*` 类名零缺失。

- [ ] **Step 4: Run Vitest, TypeScript build, and full Pytest verification**

Run:
```bash
.venv/bin/pytest -q tests/test_schema31_preshipment_batches.py tests/test_shipment_scanner.py tests/test_v2_timeline_and_todos.py tests/test_sync_quarantine_resilience.py
cd frontend && npx vitest run src/features/v2/workspaceState.test.ts && npm run build
```
Expected: 全部测试通过，`tsc -b && vite build` 零报错。

- [ ] **Step 5: Commit**

```bash
git add frontend/src/api/types.ts frontend/src/features/v2/ frontend/src/styles/v2.css
git commit -m "feat(v2-ui): adapt dossier to EU-FH shipment batches and Plan-A pre-shipment workflow"
```
