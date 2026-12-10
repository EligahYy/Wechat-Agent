# Auto-Pipeline, Zero-Window-Leak Platform Todos & 5-Tab Status Bar Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 取消所有容易漏跟的人为天数/小时截断窗，改为「只筛 0 消息、其余按规则全自动建待办 + 专群完整带入服务商回复 + 顶栏 5 态待办状态栏 + 打开工作台与后台每 60 分钟静默自动运转 + 移除备注区关联单号」。

**Architecture:** 新增 Schema 32（`merchant_cards.analysis_version`）让存量有消息商家一次性后台升级重刷，日常按消息水线增量触发（0 消息与群潜水成员 0-Token 跳过）；`context_loader` 对单商家三方专群全量带入服务商/平台同事回复（跨夜回复不丢），仅对多商家大群做防串台隔离；`auto_patrol` 0-Token 引擎负责新私聊好友直入「待破冰」、48h 未出 `EU-FH` 单自动建核实待办、6h 群服务商未接话自动建催办（补回后自动撤回）及单意向出单自动销账；顶栏状态栏与后端 `follow_up_status` 重构为 `待确认 / 待跟进 / 已排期 / 全部活跃 / 暂缓与无效` 五态，彻底对齐待办生命周期。

**Tech Stack:** Python 3.12, FastAPI, SQLite (Schema 32), Pydantic v2, React 19, TypeScript, Vite 8, Vitest.

**Spec:** `docs/superpowers/specs/2026-12-10-auto-pipeline-and-platform-todos-design.md`

## Global Constraints

- **零截断丢弃窗 · 只筛 0 消息**：严禁设置 7 天/14 天过期丢弃窗；群内 0 发言潜水成员与 0 消息空号 **0-Token 跳过**（保留 `role_classified_at IS NULL` 待日后开口再识别）；新加私聊好友（非机器人/非明显货代名且私聊对方文本 ≤ 1 条）**0-Token 直接归为 `merchant` + `待破冰`** 并建破冰建议待办；其余所有有消息的联系人与商家按消息水线全覆盖。
- **三方专群完整视野 vs 多商混群防串台**：单商家专属群（群内 `merchant` 成员数 ≤ 1）不设回复时间窗，全量带入 `服务商` 与 `平台同事` 回复（含跨夜次日回复）；多商家大群（`merchant` ≥ 2）仅带入引用回复或目标商家发言段内的回复。
- **平台侧待办边界与动态收敛**：服务商已回复报价/解答、日常订舱留位及所有发货后履约（清关/查验/付款/面单/尾程）严禁入待办；仅未闭环的私聊头程诉求、群内平台政策/补贴/系统下单异常咨询、嫌平台贵/慢外流风险、群内 `@我方` 未回生成 AI 建议待办；每次重刷清理已被解决的旧 `ai|*` `suggested` 待办，严格保留 `open / done / dismissed` 状态且已 `dismissed` 的消息不复活。
- **延时触发与单意向自动核销（48h / 6h）**：新 `unverified_intent` 先静默记入档案，满 **48 小时** 仍未出 `EU-FH` 单再由 0-Token 巡检生成 `verify_intent:*` 待办；三方群商家问头程价格/渠道满 **6 小时** 无服务商/我方/平台同事接话生成 `provider_timeout:*` 催办（后续有人回复自动撤回未确认 `suggested` 催办）；新扫入 `EU-FH` 单号时仅当该商家 `event_date <= 出单日` 的未核销意向**恰好为 1 条**时自动核销为 `converted`。
- **顶栏 5 态状态栏严格对齐待办生命周期**：`follow_up_status` 与顶栏 Tab 统一为 **`待确认`（`pending_confirm`） / `待跟进`（`todo`） / `已排期`（`scheduled`） / `全部活跃`（`active`） / `暂缓与无效`（`archived`）**，彻底废除旧版靠群聊最后谁发言或沉默天数硬塞队列的逻辑。
- **阶段水线锁定 + 暂缓自动唤醒 / 无效永久静音**：人工改阶段仅锁定当前消息水线（无新消息重刷不回跳）；后续来新业务消息（`last_message_id` 推进且 `has_business_update=True`）或新 `EU-FH` 单时自动解锁演进（有 `EU-FH` 单自动对齐 `备货中`）；`暂缓` 商家来新头程线索/待办/私聊未回时自动唤醒出归档，而 `无效` 商家永久静音跳过自动待办与巡检（人工设 `无效` 时清掉未确认 `suggested` 待办）。
- **60 分钟静默自动运转 & 备注瘦身**：打开工作台自动唤醒（最小间隔 5 分钟）+ 后台每 **60 分钟（`3600s`）** 定时运行，分批刷新渐进更新 `completed_seq`，微信离线静默跳过不弹报错 Toast；前端移除备注下方「补充关联单号」，保留数据库 `tracking_numbers` 列兼容。

## Review Focus

1. **三方专群服务商隔夜/当场回复报价（图 3 `聚.` 场景及跨夜次日早上回复）**：单商家专群中哪怕服务商隔了 12 小时在次日早上回复价格，`load_merchant_context` 也必须完整带入 `服务商:` 行，且重刷后自动清掉旧的未确认 `ai|*` 报价建议待办，保护 `open` 与 `dismissed` 不丢不复活（Task 2 & Task 4 测试锁定）。
2. **顶栏 5 态分桶准确性（群聊无待办不进待跟进 vs 私聊未回进待跟进 vs AI 建议/未下单进待确认）**：三方群商家最后发日常履约消息且无待办时归为 `normal`（仅在「全部活跃」展示）；有 `suggested` 待办或 `unverified_intent`（且无立即 `open` 待办/私聊未回）归为 `pending_confirm`（「待确认」），哪怕同时有下周的排期也不被藏进「已排期」；有今日/逾期/无日期 `open` 待办或私聊未回归为 `todo`（「待跟进」）（Task 2 & Task 6 测试锁定）。
3. **聊完无人再说话时的 48h 未出单（含跨周 >7 天未处理）与 6h 服务商漏回触发及迟到回复撤回**：无新消息触发 LLM 时，0-Token 巡检为满 48h（包括 10 天前仍未出单、未核销）的 `unverified_intent` 生成核实待办，绝不因跨周漏掉；6h 服务商漏回生成催办后，服务商补回即自动撤回未确认 `suggested` 催办，已点 `open` 的保留（Task 3 测试锁定）。
4. **先有 `平台未下单` 意向、后扫入 `EU-FH` 单号的单条 vs 多条归并边界**：商家仅有 1 条未核销意向时扫入新单自动变为 `converted` 并清掉未确认核实待办；同时有英、德 2 条未核销意向时保留给人工核对（Task 3 测试锁定）。
5. **只筛 0 消息不漏存量商家**：群内 0 发言潜水成员不调大模型且 `role_classified_at` 保持 `NULL`；新私聊好友 0-Token 直入 `待破冰`；25 天前有消息但 `analysis_version = 0` 的存量旧卡照常纳入一次性升级重刷（不被天数截断漏掉），升至 `analysis_version = 2` 后无新消息不再重复调模型（Task 5 测试锁定）。

---

## File Structure

- **Create**: `src/wechat_agent/storage/migrations/031_analysis_version_and_auto_pipeline.sql` — Schema 32 迁移（`merchant_cards.analysis_version`）
- **Modify**: `src/wechat_agent/storage/db.py` & `tests/test_schema31_preshipment_batches.py` — 升级 `SCHEMA_VERSION = 32`
- **Modify**: `src/wechat_agent/v2/context_loader.py` — 单商专群全量带入服务商/平台同事跨夜回复、多商混群防串台、拆分 `private_awaiting_reply`
- **Create**: `src/wechat_agent/v2/auto_patrol.py` — 0-Token 引擎（新私聊好友直入待破冰、48h 未出单核实待办、6h 群服务商漏回催办与迟到回复撤回）
- **Modify**: `src/wechat_agent/v2/shipment_scanner.py` — 新增 `reconcile_single_unverified_intent`，新单入库自动核销唯一未下单意向
- **Modify**: `src/wechat_agent/v2/summarizer.py` — `CURRENT_ANALYSIS_VERSION = 2`、平台侧待办 Prompt、取消新意向即时绑待办、动态替换旧 `ai|*` 未确认建议待办
- **Modify**: `src/wechat_agent/contacts/classifier.py` — 0 发言潜水成员 0-Token 跳过，有发言未知人全覆盖识人
- **Create**: `src/wechat_agent/v2/auto_pipeline.py` — `AutoPipelineCoordinator`（单飞锁、启动与 60 分钟后台循环、分批渐进刷新、离线静默容错）
- **Modify**: `src/wechat_agent/api/v2_workspace.py` & `src/wechat_agent/api/app.py` — 5 态 `compute_follow_up_status` 与 `status_counts`、零窗口漏跟 `_find_dirty_merchants`、挂载 `AutoPipelineCoordinator` 与 `/pipeline/auto-tick`、`/pipeline/auto-status`
- **Modify**: `frontend/src/api/types.ts`, `frontend/src/features/v2/workspaceState.ts`, `frontend/src/features/v2/workspaceState.test.ts`, `frontend/src/features/v2/DemandTimelinePane.tsx`, `frontend/src/features/v2/V2WorkspacePage.tsx` — 顶栏 5 态 Tab（`待确认 / 待跟进 / 已排期 / 全部活跃 / 暂缓与无效`）、移除「补充关联单号」、接入启动唤醒与 `completed_seq` 无感刷新
- **Create / Modify Tests**:
  - `tests/test_schema32_analysis_version.py`
  - `tests/test_group_context_and_queue_priority.py`
  - `tests/test_auto_patrol_and_reconcile.py`
  - `tests/test_v2_timeline_and_todos.py`
  - `tests/test_auto_pipeline_and_token_guard.py`

---

### Task 1: Schema 32 迁移（`merchant_cards.analysis_version` 规则版本列）

**Files:**
- Create: `src/wechat_agent/storage/migrations/031_analysis_version_and_auto_pipeline.sql`
- Modify: `src/wechat_agent/storage/db.py`
- Modify: `tests/test_schema31_preshipment_batches.py`
- Test: `tests/test_schema32_analysis_version.py`

**Interfaces:**
- Consumes: `src/wechat_agent/storage/migrations/030_preshipment_eu_fh_batches.sql`
- Produces:
  - `SCHEMA_VERSION = 32`
  - `merchant_cards.analysis_version INTEGER NOT NULL DEFAULT 0`

- [ ] **Step 1: Write the failing test**

创建 `tests/test_schema32_analysis_version.py`（并将 `tests/test_schema31_preshipment_batches.py` 中的 `assert SCHEMA_VERSION == 31` 放宽为 `assert SCHEMA_VERSION >= 31`）：

```python
from wechat_agent.storage.db import SCHEMA_VERSION, migrate, open_db


def test_schema_32_adds_analysis_version_with_zero_default(tmp_path):
    assert SCHEMA_VERSION == 32
    conn = open_db(tmp_path / "s32.sqlite3")
    migrate(conn)

    cols = {r["name"]: r for r in conn.execute("PRAGMA table_info(merchant_cards)").fetchall()}
    assert "analysis_version" in cols
    assert str(cols["analysis_version"]["dflt_value"]) == "0"

    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'Me')")
    conn.execute("INSERT INTO contacts(account_id, contact_id, role) VALUES ('acc1', 'm1', 'merchant')")
    conn.execute("INSERT INTO merchant_cards(account_id, contact_id) VALUES ('acc1', 'm1')")
    row = conn.execute(
        "SELECT analysis_version, tracking_numbers FROM merchant_cards WHERE account_id='acc1' AND contact_id='m1'"
    ).fetchone()
    assert row["analysis_version"] == 0
    assert row["tracking_numbers"] == ""
    conn.close()
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest -q tests/test_schema32_analysis_version.py`
Expected: FAIL (`AssertionError: assert 31 == 32`)

- [ ] **Step 3: Create `031_analysis_version_and_auto_pipeline.sql` and register Schema 32 in `db.py`**

在 `031_analysis_version_and_auto_pipeline.sql` 中执行 `ALTER TABLE merchant_cards ADD COLUMN analysis_version INTEGER NOT NULL DEFAULT 0;`；在 `db.py` 中将 `SCHEMA_VERSION` 设为 `32` 并在 `_MIGRATIONS` 追加 `(32, "031_analysis_version_and_auto_pipeline.sql")`。

- [ ] **Step 4: Run tests to verify they pass**

Run: `.venv/bin/pytest -q tests/test_schema30_timeline_todos.py tests/test_schema31_preshipment_batches.py tests/test_schema32_analysis_version.py`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add src/wechat_agent/storage/migrations/031_analysis_version_and_auto_pipeline.sql src/wechat_agent/storage/db.py tests/test_schema31_preshipment_batches.py tests/test_schema32_analysis_version.py
git commit -m "feat(storage): add Schema 32 analysis_version column on merchant_cards"
```

---

### Task 2: 三方专群完整视野（含跨夜服务商回复）与后端 5 态待办分桶

**Files:**
- Modify: `src/wechat_agent/v2/context_loader.py`
- Modify: `src/wechat_agent/api/v2_workspace.py`
- Test: `tests/test_group_context_and_queue_priority.py`

**Interfaces:**
- Consumes: `contacts.role` (`merchant | provider | platform | unknown`)
- Produces:
  - `load_merchant_context(conn, key, *, limit=80, now=None, include_provider_freight=True) -> MerchantContext`（单商家专群全量带入 `"服务商"` / `"平台同事"` / `"我方"` 回复，跨夜不丢；多商家大群按引用或目标商家发言段隔离）
  - `MerchantSignal(last_message_at: str | None, awaiting_reply: bool, silent_hours: float | None, private_awaiting_reply: bool = False)`
  - `FollowUpStatus = Literal["pending_confirm", "todo", "scheduled", "normal", "archived"]`
  - `compute_follow_up_priority(..., private_awaiting_reply: bool | None = None, unverified_intent_count: int = 0) -> tuple[int, str, float]`
  - `compute_follow_up_status(...) -> FollowUpStatus` & `GET /api/v2/merchants` 返回 5 态 `status_counts: {pending_confirm, todo, scheduled, active, archived}`

- [ ] **Step 1: Write the failing tests (covering Review Focus #1 & #2)**

创建 `tests/test_group_context_and_queue_priority.py`：
1. `test_dedicated_group_includes_overnight_provider_reply_while_multimerchant_group_isolates`：
   - 专属对接群 `room_dedicated@chatroom`（仅 1 位商家 `m1` + 服务商 `p1`）：商家前一天 `21:30` 问 `"看看什么价格"`，服务商次日早上 `09:35`（间隔 12 小时）回 `"德国DDP 14.5元/kg，英国16元/kg"`：断言 `load_merchant_context` 完整包含该 `服务商:` 行，且 `ctx.awaiting_reply is False`。
   - 多商家大群 `room_shared@chatroom`（含商家 `m1` 与商家 `m2`）：`m2` 发言后服务商回复 `m2` 的报价不会混入 `m1` 的上下文。
2. `test_five_bucket_follow_up_status_aligns_strictly_with_todo_lifecycle`：
   - 三方群商家最后发 `"水单已发"` 且无待办、无未下单意向 -> `follow_up_status == "normal"`（不进 `todo`，不进 `pending_confirm`）；
   - 私聊商家最后发 `"德国卡航怎么发"` 未回 -> `follow_up_status == "todo"`，徽章含 `"私聊待回"`；
   - 有 `suggested_todo_count == 1`（或 `unverified_intent_count == 1`）且同时有下周的未来 `open` 待办 -> `follow_up_status == "pending_confirm"`（新线索优先浮现在「待确认」，不被埋进「已排期」）；
   - 无 `suggested` / 未核实意向，仅有下周的 `open` 待办 -> `follow_up_status == "scheduled"`；
   - 有今日到期或无截止日期的 `open` 待办 -> `follow_up_status == "todo"`。

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest -q tests/test_group_context_and_queue_priority.py`
Expected: FAIL

- [ ] **Step 3: Update `context_loader.py` and `v2_workspace.py`**

1. `context_loader.py`：
   - 查询目标群聊中 `role == 'merchant'` 的成员数 `merchant_count_by_room`（包含在群内发过言的 `merchant`）；
   - `load_merchant_context` 默认 `include_provider_freight: bool = True`：当 `merchant_count_by_room.get(room, 0) <= 1` 时，`is_self` 以及 `include_provider_freight and sender_role in {"provider", "platform"}` 的消息一律 `include = True`（不受时间窗限制）；当 `merchant_count >= 2` 时，仅当 `replied_to_target` 或 `(last_merchant_dt_by_room.get(room) is not None and not other_merchant_spoke.get(room, False))` 时 `include = True`；`sender_label` 区分 `"商家"` / `"我方"` / `"服务商"` / `"平台同事"`；
   - `batch_merchant_signals` 同步按相同专群/混群规则把 `self | provider | platform` 计为回复方，并单独统计私聊最后一条实质消息得出 `private_awaiting_reply`。
2. `v2_workspace.py`：
   - 废除旧版 `询价沉默` / `复购唤醒` 塞入 `todo` 的逻辑，重构 `compute_follow_up_priority` 与 `compute_follow_up_status` 为五态：`archived`（暂缓/无效）→ `todo`（到期/逾期/立即 `open` 待办，或 72h 内 `private_awaiting_reply`，优先级 `0`）→ `pending_confirm`（`suggested_todo_count > 0` 或 `unverified_intent_count > 0`，优先级 `1`）→ `scheduled`（未来 `open` 待办或未来 `next_follow_up_at`，优先级 `2`）→ `normal`（其余活跃商家，优先级 `3`/`4`）；
   - `list_v2_merchants` 的 `status_counts` 输出 `pending_confirm`、`todo`、`scheduled`、`active`、`archived`。

- [ ] **Step 4: Run tests to verify they pass**

Run: `.venv/bin/pytest -q tests/test_group_context_and_queue_priority.py`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add src/wechat_agent/v2/context_loader.py src/wechat_agent/api/v2_workspace.py tests/test_group_context_and_queue_priority.py
git commit -m "feat(v2): include full dedicated-group provider context and align status buckets to 5-tab todo lifecycle"
```

---

### Task 3: 0-Token 新私聊好友破冰、48h/6h 延时巡检与单意向自动核销（零过期丢弃）

**Files:**
- Modify: `src/wechat_agent/v2/shipment_scanner.py`
- Create: `src/wechat_agent/v2/auto_patrol.py`
- Test: `tests/test_auto_patrol_and_reconcile.py`

**Interfaces:**
- Consumes: Tasks 1–2 (`merchant_demand_entries`, `merchant_todos`, `merchant_cards`, `contacts`)
- Produces:
  - `shipment_scanner.reconcile_single_unverified_intent(conn: sqlite3.Connection, account_id: str, contact_id: str, order_no: str, order_date: str) -> bool`
  - `auto_patrol.admit_private_contacts(conn: sqlite3.Connection, account_id: str, *, now: datetime | None = None) -> dict`（返回 `{"admitted": int, "contact_ids": list[str]}`）
  - `auto_patrol.run_preshipment_patrol(conn: sqlite3.Connection, account_id: str, *, now: datetime | None = None) -> dict`（返回 `{"intent_todos_created": int, "provider_timeout_todos_created": int, "provider_timeout_todos_withdrawn": int}`）

- [ ] **Step 1: Write the failing tests (covering Review Focus #3 & #4)**

创建 `tests/test_auto_patrol_and_reconcile.py`：
1. `test_patrol_creates_verify_todo_after_48h_without_dropping_cross_week_intents`：插入 3 条未出单 `unverified_intent`（距今 12h、距今 50h、以及跨周 10 天前仍未处理）：断言 `run_preshipment_patrol` 为 **50h 和 10 天前** 两条均生成 `verify_intent:*` 的 `suggested` 待办（绝不因超过 7 天而漏掉），12h 的暂不打扰。
2. `test_patrol_flags_6h_unanswered_group_freight_inquiry_and_withdraws_on_late_provider_reply`：
   - 群内商家问 `"德国卡航最新报价多少"`，4h 时不生成，满 6.5h 无任何人接话时生成 `provider_timeout:msg1` 的 `suggested` 待办；
   - 第 8h 服务商在群内回复报价后再次巡检，未确认的 `suggested` 待办被自动删除；而用户已点为 `status='open'` 的催办保留不动。
3. `test_new_eu_fh_order_auto_converts_single_unverified_intent_but_skips_when_multiple`：
   - 商家 `m1` 仅有 1 条 `unverified_intent`（挂着 `suggested` 核实待办）-> 扫入后续新 `EU-FH` 单号后自动变为 `order_status='converted'` 且未确认核实待办被撤回；
   - 商家 `m2` 同时有英、德 2 条 `unverified_intent` -> 扫入 1 个新单号后 2 条均保持 `unverified_intent` 留给人工核对。
4. `test_admit_private_contacts_zero_token_icebreak`：有一条私聊好友验证/打招呼的 `unknown` 联系人被 0-Token 归为 `role='merchant'`、`stage='待破冰'` 并生成 `icebreak:*` 建议待办；机器人名或 `"XX国际物流货代"` 不被误归为商家。

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest -q tests/test_auto_patrol_and_reconcile.py`
Expected: FAIL (`ModuleNotFoundError: No module named 'wechat_agent.v2.auto_patrol'`)

- [ ] **Step 3: Implement `reconcile_single_unverified_intent` and `src/wechat_agent/v2/auto_patrol.py`**

1. `shipment_scanner.py`：实现 `reconcile_single_unverified_intent` 并在 `backfill_merchant_shipments` 新单 `cur.rowcount > 0` 时调用——查询该商家 `order_status = 'unverified_intent' AND event_date <= ?` 的记录，仅当 `len(rows) == 1` 时将其更新为 `converted`（`resolution_note = f"已自动关联平台单 {order_no}"`）并删除 `status = 'suggested'` 的 `verify_intent:{dedupe_key}` 待办。
2. `auto_patrol.py`：实现 `admit_private_contacts`（0-Token 吸纳非机器人/非明显货代名且私聊对方文本 ≤ 1 条的未知私聊好友并建 `icebreak:{cid}` 待办）与 `run_preshipment_patrol`（无过期截断窗的 48h 未出单核实待办 + 6h 三方群头程询价漏回催办与迟到回复自动撤回）。

- [ ] **Step 4: Run tests to verify they pass**

Run: `.venv/bin/pytest -q tests/test_shipment_scanner.py tests/test_auto_patrol_and_reconcile.py`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add src/wechat_agent/v2/shipment_scanner.py src/wechat_agent/v2/auto_patrol.py tests/test_auto_patrol_and_reconcile.py
git commit -m "feat(v2): add zero-leak 48h/6h patrol, new private friend icebreak, and single-intent auto-conversion"
```

---

### Task 4: 平台侧 AI 待办 Prompt 收口与未确认 `suggested` 待办动态收敛

**Files:**
- Modify: `src/wechat_agent/v2/summarizer.py`
- Modify: `tests/test_v2_timeline_and_todos.py`

**Interfaces:**
- Consumes: Task 1 (`analysis_version`), Task 2 (`load_merchant_context`), Task 3 (`reconcile_single_unverified_intent`)
- Produces:
  - `CURRENT_ANALYSIS_VERSION = 2`
  - `_persist_refresh` 写入 `analysis_version = CURRENT_ANALYSIS_VERSION`，移除新 `unverified_intent` 落库时的无脑即时 `verify_intent:*` 待办插入，并在每次重刷时动态清理已被解答的旧 `ai|*` `suggested` 待办（保护 `open / done / dismissed` 并阻止在已被 `dismissed` 的消息上复活）。

- [ ] **Step 1: Update tests in `tests/test_v2_timeline_and_todos.py` (covering Review Focus #1)**

更新 `tests/test_v2_timeline_and_todos.py`：
1. `test_ai_refresh_records_intent_quietly_without_instant_todo_and_stamps_version_2`：AI 返回无单号 `备货意向` 时落库 `unverified_intent`（卡片进入 `follow_up_status == "pending_confirm"`），当下不立即插 `verify_intent:*` 待办，`merchant_cards.analysis_version == 2`。
2. `test_stage_lock_holds_on_same_watermark_but_unlocks_on_new_message_and_wakes_paused_while_muting_invalid`：
   - 人工将卡片设为 `询价中`（`stage_locked=1`，水线 `m20`）：无新消息强制重刷时保持 `询价中`；当新增业务消息 `m30`（或扫入 `EU-FH` 单号）后重刷，自动解锁推进至新阶段 / `备货中`；
   - 人工设为 `暂缓` 后若新增业务消息 `m31`（询价/平台诉求），自动解除 `暂缓` 唤醒并生成待办进入 `pending_confirm`；
   - 人工设为 `无效` 时清理未确认 `suggested` 待办，且后续即使有新消息也不在自动流水线与巡检中生成待办或自动唤醒。
3. `test_ai_refresh_sweeps_resolved_suggested_todos_while_preserving_open_and_dismissed`：第 1 轮生成 2 条 `ai|*` `suggested` 待办（用户确认 1 条为 `open`，另有 1 条绑定 `m10` 的待办已被 `dismissed`）；第 2 轮服务商已回复报价后 AI 不再返回未确认那条，并试图在 `m10` 上换措辞再出一条 -> 断言已解决的旧 `suggested` 自动消失，`open` 完好保留，`m10` 上的已忽略待办绝不复活。

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest -q tests/test_v2_timeline_and_todos.py`
Expected: FAIL

- [ ] **Step 3: Update `SUMMARIZE_PROMPT`, `_prepare_refresh`, and `_persist_refresh` in `summarizer.py`**

1. 定义 `CURRENT_ANALYSIS_VERSION = 2`。
2. 升级 `SUMMARIZE_PROMPT`：区分 `(私聊)` 与 `(群:...)` 职责——群内 `服务商` / `平台同事` / `我方` 已回复报价或解答的事项严禁入待办；群聊仅对仍未闭环的 ① 平台政策/补贴减免/系统下单异常、② 嫌平台贵/慢有走外部流失风险、③ `@我方` 或呼叫平台未回 生成 `suggested_todos`；刚提货量无异议只记 `备货意向`，禁止生成“核实未下单”待办。
3. `_prepare_refresh` 将现有 `status='open'` 待办标题附入 `user_msg` 避免重复生成。
4. `_persist_refresh`：所有卡片写库分支同步更新 `analysis_version = CURRENT_ANALYSIS_VERSION`；有新 `order_no` 入库时调 `reconcile_single_unverified_intent`；移除新 `备货意向` 落库时的即时 `verify_intent:*` 插入；写入新 `suggested_todos` 前先读取 `status='dismissed'` 的 `evidence_msg_id` 集合，删除该商家 `status='suggested' AND source='ai' AND COALESCE(dedupe_key, '') LIKE 'ai|%'`，再插入未命中 `dismissed` 的新建议。

- [ ] **Step 4: Run tests to verify they pass**

Run: `.venv/bin/pytest -q tests/test_v2_timeline_and_todos.py tests/test_group_context_and_queue_priority.py`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add src/wechat_agent/v2/summarizer.py tests/test_v2_timeline_and_todos.py
git commit -m "feat(v2): tighten AI prompt to platform-only unresolved clues and sweep stale AI suggestions"
```

---

### Task 5: 只筛 0 消息的全覆盖识人/增量队列与 60 分钟后台自动调度器（`AutoPipelineCoordinator`）

**Files:**
- Modify: `src/wechat_agent/contacts/classifier.py`
- Create: `src/wechat_agent/v2/auto_pipeline.py`
- Modify: `src/wechat_agent/api/v2_workspace.py`
- Modify: `src/wechat_agent/api/app.py`
- Test: `tests/test_auto_pipeline_and_token_guard.py`

**Interfaces:**
- Consumes: Tasks 1–4 (`CURRENT_ANALYSIS_VERSION`, `admit_private_contacts`, `backfill_merchant_shipments`, `run_preshipment_patrol`, `refresh_merchant_card_short_conn`)
- Produces:
  - `classify_unknown_contacts_short_conn`（0 发言潜水成员 0-Token 跳过且保留 `role_classified_at IS NULL`；有发言未知人全覆盖识人，无天数丢弃窗）
  - `_find_dirty_merchants(conn, account_id) -> list[str]`（只筛 0 消息空商家，凡有消息且有新消息或 `COALESCE(mc.analysis_version, 0) < CURRENT_ANALYSIS_VERSION` 全部入列）
  - `AutoPipelineCoordinator`（单飞锁、60 分钟后台循环、分批刷新每批递增 `completed_seq`、离线静默容错）
  - `POST /api/v2/pipeline/auto-tick` & `GET /api/v2/pipeline/auto-status`

- [ ] **Step 1: Write the failing tests (covering Review Focus #5)**

创建 `tests/test_auto_pipeline_and_token_guard.py`：
1. `test_classifier_skips_zero_message_group_lurkers_and_classifies_all_speakers`：造 1 个群潜水员（有昵称、在群里但 0 发言）和 2 个有发言的未知联系人（1 个昨天发言、1 个 25 天前发言）：断言 `fake_caller` 仅收到 **2 个有发言联系人**（25 天前的也不漏），0 发言潜水员不耗 Token 且 `role_classified_at IS NULL`。
2. `test_find_dirty_merchants_skips_zero_message_and_upgrades_all_old_version_cards`：0 消息空商家被跳过；25 天前有消息但 `analysis_version = 0` 的存量商家照常进入 `_find_dirty_merchants` 升级重刷；升至 `analysis_version = 2` 且无新消息后再次调用返回 `[]`（0 重复消耗）。
3. `test_auto_tick_and_status_endpoints_run_end_to_end_and_tolerate_offline_source`：在 `source=None`（模拟微信离线）下调用 `POST /api/v2/pipeline/auto-tick`，断言不抛 500，静默完成新好友破冰、单号回溯与超时巡检，`GET /api/v2/pipeline/auto-status` 返回 `completed_seq >= 1` 且 `running == False`。

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest -q tests/test_auto_pipeline_and_token_guard.py`
Expected: FAIL

- [ ] **Step 3: Update `classifier.py`, create `auto_pipeline.py`, and wire `v2_workspace.py` & `app.py`**

1. `classifier.py`：先跑 `classify_by_rules`（机器人名 0-Token 排除）；对未命中硬规则的 `unknown` 联系人，凡 `not item["samples"]`（0 文本发言）一律不放入 `llm_queue` 也不放入 `no_signal_ids`（0-Token 跳过且保留 `role_classified_at IS NULL`），`_count_remaining` 也同步只统计有文本发言或命中机器人名的待识别人数，避免把群潜水员计入 `remaining` 造成死循环。
2. `v2_workspace.py`：
   - `_find_dirty_merchants` 只跳过 `not sig or not sig.last_message_at`（0 消息），当 `not last_at or not last_mid or sig.last_message_at > last_at or COALESCE(r["analysis_version"], 0) < CURRENT_ANALYSIS_VERSION` 时入列；
   - `run_sync_digest_pipeline` 串联 `admit_private_contacts` → `backfill_merchant_shipments` → `run_preshipment_patrol` → `classify_unknown_contacts_short_conn` → `_find_dirty_merchants` 并发刷新 → `run_preshipment_patrol`；
   - 新增 `POST /api/v2/pipeline/auto-tick` 与 `GET /api/v2/pipeline/auto-status`。
3. 创建 `src/wechat_agent/v2/auto_pipeline.py` 实现 `AutoPipelineCoordinator`（单飞锁、`interval_seconds=3600`、`min_tick_gap_seconds=300`，分批每 20 位商家刷新后递增 `completed_seq` 让前端渐进看到结果，捕获离线 `SourceError / OperationError / AccountError` 静默记入 `last_note`），并在 `app.py` 挂载（`services.auto_run=True` 时启动后台定时循环）。

- [ ] **Step 4: Run tests to verify they pass**

Run: `.venv/bin/pytest -q tests/test_auto_pipeline_and_token_guard.py tests/test_v2_timeline_and_todos.py tests/test_sync_quarantine_resilience.py`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add src/wechat_agent/contacts/classifier.py src/wechat_agent/v2/auto_pipeline.py src/wechat_agent/api/v2_workspace.py src/wechat_agent/api/app.py tests/test_auto_pipeline_and_token_guard.py
git commit -m "feat(pipeline): filter zero-message lurkers and add 60-minute background AutoPipelineCoordinator"
```

---

### Task 6: 前端顶栏 5 态状态栏适配、移除「补充关联单号」与后台无感自动刷新

**Files:**
- Modify: `frontend/src/api/types.ts`
- Modify: `frontend/src/features/v2/workspaceState.ts`
- Modify: `frontend/src/features/v2/workspaceState.test.ts`
- Modify: `frontend/src/features/v2/DemandTimelinePane.tsx`
- Modify: `frontend/src/features/v2/FollowUpTodoPane.tsx`
- Modify: `frontend/src/features/v2/V2WorkspacePage.tsx`

**Interfaces:**
- Consumes: Task 2 (5 态 `follow_up_status` 与 `status_counts`), Task 5 (`POST /api/v2/pipeline/auto-tick`, `GET /api/v2/pipeline/auto-status`)
- Produces:
  - `V2FollowUpStatus = "pending_confirm" | "todo" | "scheduled" | "normal" | "archived"`
  - `V2StatusFilter = "pending_confirm" | "todo" | "scheduled" | "active" | "archived"`
  - `V2AutoPipelineStatus` & `evaluateAutoPipelineTransition(prevSeq: number | null, status: V2AutoPipelineStatus) -> { shouldReload: boolean; nextSeq: number; badgeText: string }`
  - `ContactDraft` 移除 `trackingNumbers`，`DemandTimelinePane` 移除「补充关联单号」输入框，保存按钮改为 `保存备注`
  - 顶栏渲染 5 个状态 Tab：`待确认`、`待跟进`、`已排期`、`全部活跃`、`暂缓与无效`

- [ ] **Step 1: Write the failing Vitest unit tests**

在 `frontend/src/features/v2/workspaceState.test.ts` 更新/新增测试：
1. 验证 `filterMerchants`、`countStagesInStatus`、`mergeMerchantList` 完整支持 5 态 `pending_confirm / todo / scheduled / active / archived` 过滤与计数重算（`pending_confirm` 卡片确认待办变成 `todo` 后 `status_counts.pending_confirm` 减 1、`todo` 加 1，且在当前 Tab 保持 `pinnedOutOfFilter` 平滑过渡）。
2. 验证 `evaluateAutoPipelineTransition`：首次拿到基线 `prevSeq === null` 时 `shouldReload: false`；后台 `completed_seq` 从 `1` 升到 `2` 时 `shouldReload: true, nextSeq: 2`；`running: true` 时返回 `badgeText: "自动整理中…"`。

- [ ] **Step 2: Run Vitest to verify it fails**

Run: `cd frontend && npx vitest run src/features/v2/workspaceState.test.ts`
Expected: FAIL

- [ ] **Step 3: Update `types.ts`, `workspaceState.ts`, `DemandTimelinePane.tsx`, and `V2WorkspacePage.tsx`**

1. `types.ts` & `workspaceState.ts`：扩展 `V2FollowUpStatus`、`V2StatusFilter` 与 `V2StatusCounts` 加入 `pending_confirm`；新增 `V2AutoPipelineStatus` 与 `evaluateAutoPipelineTransition`；从 `ContactDraft` 移除 `trackingNumbers`。
2. `DemandTimelinePane.tsx`：删除「补充关联单号」输入框及相关 props，按钮文案改为 `保存备注`。
   `FollowUpTodoPane.tsx`：将阶段条右上角提示文案更新为 `点击可手动调整阶段，后续有新业务进展自动更新`。
3. `V2WorkspacePage.tsx`：
   - 顶栏 Tab 更新为 `待确认`（`pending_confirm`）、`待跟进`（`todo`）、`已排期`（`scheduled`）、`全部活跃`（`active`）、`暂缓与无效`（`archived`）；首次加载若 `todo === 0 && pending_confirm > 0` 自动聚焦到 `待确认`；
   - `saveNotes` 仅提交 `manual_note`；
   - 挂载时静默 `POST /api/v2/pipeline/auto-tick`（捕获异常不弹 Toast），轮询 `GET /api/v2/pipeline/auto-status`（运行中 3s，空闲 60s），`shouldReload` 为真时无感刷新列表、待办与备货档案。

- [ ] **Step 4: Run Vitest, TypeScript build, and full backend Pytest suite**

Run:
```bash
.venv/bin/pytest -q tests/test_schema30_timeline_todos.py tests/test_schema31_preshipment_batches.py tests/test_schema32_analysis_version.py tests/test_shipment_scanner.py tests/test_group_context_and_queue_priority.py tests/test_auto_patrol_and_reconcile.py tests/test_v2_timeline_and_todos.py tests/test_auto_pipeline_and_token_guard.py tests/test_sync_quarantine_resilience.py
cd frontend && npx vitest run src/features/v2/workspaceState.test.ts && npm run build
```
Expected: 全部测试通过，`tsc -b && vite build` 零报错。

- [ ] **Step 5: Commit**

```bash
git add frontend/src/api/types.ts frontend/src/features/v2/workspaceState.ts frontend/src/features/v2/workspaceState.test.ts frontend/src/features/v2/DemandTimelinePane.tsx frontend/src/features/v2/V2WorkspacePage.tsx
git commit -m "feat(v2-ui): adapt top bar to 5-tab todo lifecycle, drop tracking input, and wire silent auto-pipeline"
```
