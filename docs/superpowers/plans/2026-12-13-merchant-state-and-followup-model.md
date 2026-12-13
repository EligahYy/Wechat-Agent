# 商家 5 阶段状态模型与双周期跟进闭环 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 将商家状态机收敛为标准 5 阶段（`新建联 / 需求沟通 / 报价促单 / 已下单 / 暂缓`），在顶栏物理隔离「待跟进」行动收件箱与「未转化 · 已下单 · 已暂缓」三块互斥客户底盘，并落地“短期 72h 单次热追单 + 半月价卡一键批次激活 + 老客到期上浮 + 暂缓询价自唤醒”完整闭环。

**Architecture:** 通过 SQLite Schema 38（`037_five_stage_and_wave_model.sql`）将历史 7 态原子归并为 5 态并新增 `campaign_waves` 波次表，在入口处提供 `normalize_stage()` 兼容大模型与外部历史阶段别名；在 `auto_patrol.py` 中基于幂等 `dedupe_key` 实现破冰后 72h 二次跟进、报价后 72h 单次追单、老客 48h 新意向核实与暂缓后主动询价解锁；前端将顶栏拆分为左右双胶囊组，并在「待跟进」队列中设立独立可折叠的「本轮价卡触达」分组以免冲乱紧急询价。

**Tech Stack:** Python 3.11+, FastAPI, SQLite (WAL, Schema 38), React 19, TypeScript, Framer Motion, Vitest, Pytest.

**Spec:** `docs/superpowers/specs/2026-12-13-merchant-state-and-followup-model-design.md`

## Global Constraints

- SQLite `SCHEMA_VERSION` 必须升级为 `38`，迁移脚本为 `src/wechat_agent/storage/migrations/037_five_stage_and_wave_model.sql`，旧数据零丢失迁移（`待破冰 -> 新建联`，`询价中 | 方案对接 -> 报价促单`，`备货中 -> 已下单`，`无效 -> 暂缓`）。
- 标准 5 阶段枚举固定为：`STAGES = ("新建联", "需求沟通", "报价促单", "已下单", "暂缓")`，其中 `UNCONVERTED_STAGES = ("新建联", "需求沟通", "报价促单")`。
- 严守只读红线：半月价卡触达波次仅在本地库生成 `campaign:{wave_id}:{cid}` 待办并追踪完成进度，绝不向微信客户端自动发消息。
- 右侧三池人数必须严格互斥且完备：`status_counts["unconverted"] + status_counts["ordered"] + status_counts["archived"] == 活跃业务范围内主卡总数`。
- 前端验证命令需携带 Node 24 PATH：`PATH="/home/spark/.local/node24/bin:$PATH" npm --prefix frontend run test:unit -- --run` 与 `npm --prefix frontend run build`；后端验证命令为 `PYTHONPATH=src pytest -q`。

## Review Focus

1. **大模型惯性返回旧阶段名（`询价中 / 方案对接 / 待破冰 / 备货中 / 无效`）导致写库违背 `CHECK` 约束**：`normalize_stage()` 必须在 LLM JSON 解析与 PATCH API 入口统一将旧阶段名映射为标准 5 态（Task 1 测试固定）。
2. **72h 热追单被点完成或忽略后再次无限重弹**：`icebreak_followup:{cid}` 与 `quote_followup:{msg_id}` 一旦存在 `status IN ('done', 'dismissed')` 记录，在没有更新的报价消息锚点前绝不再次生成（Task 3 测试固定）。
3. **归入「暂缓」后客户仅发“好的/谢谢/收到”被误唤醒**：暂缓唤醒必须同时满足 `sent_at > merchant_cards.updated_at`、发言人为商家集群成员、命中头程询价/业务正则且 `not is_closing_ack(body)`（Task 3 测试固定）。
4. **「已下单」老客设置远期回访（如 15 天后）污染每日「待跟进」**：`已下单` 老客在 `due_date > today` 且无即时待办/无 48h 未见单意向时，`in_todo_inbox` 必须为 `False`（仅留在「已下单」池）；仅到期当天及逾期、有即时人工待办或满 48h 新意向时浮上「待跟进」且不改变其 `ordered` 资产池计数（Task 2 & Task 5 测试固定）。
5. **半月价卡批量激活把已有紧急询价的商家降级到折叠组**：同时拥有非价卡紧急待办（或 72h 私聊待回）与 `campaign:*` 价卡待办的商家，必须优先排在「今日与尽快」分组，仅当唯一即时触发源为 `campaign:*` 时才归入「本轮价卡触达」分组（Task 4 & Task 5 测试固定）。

---

## File Structure

- **Create `src/wechat_agent/storage/migrations/037_five_stage_and_wave_model.sql`**：重建 `merchant_cards` 5 阶段 `CHECK` 约束、迁移历史阶段值与 `follow_up_logs` 阶段文本、清理失效旧待办并创建 `campaign_waves` 表。
- **Modify `src/wechat_agent/storage/db.py`**：将 `SCHEMA_VERSION` 升至 `38` 并注册 `037_five_stage_and_wave_model.sql`。
- **Modify `src/wechat_agent/v2/follow_up_rules.py`**：定义 `STAGES`、`UNCONVERTED_STAGES`、`normalize_stage()`、老客到期 `is_actionable_in_todo_inbox()` 判定及 `clear_open_campaign_todos()`。
- **Modify `src/wechat_agent/v2/summarizer.py`、`company_links.py`、`shipment_scanner.py`**：切换至 5 阶段常量并在 LLM 输出与阶段回退处接入 `normalize_stage()`。
- **Modify `src/wechat_agent/v2/auto_patrol.py` & `auto_pipeline.py`**：新增 `新建联` 72h 二次破冰、`报价促单` 72h 报价后沉默追单、`已下单` 48h 新意向核实、以及 `暂缓` 客户主动头程询价自动解锁唤醒。
- **Create `src/wechat_agent/v2/campaigns.py`**：封装半月价卡波次候选人筛选、预览计数、旧波次残余替换、新波次批量建待办与 15 天周期提醒摘要计算。
- **Modify `src/wechat_agent/api/v2_workspace.py`**：手动设 `role='merchant'` 时自动建 `新建联` 卡并补破冰待办；商家卡片序列化输出 `in_todo_inbox` 与 `campaign_only_todo`；暴露 `GET /api/v2/campaigns/status` 与 `POST /api/v2/campaigns/waves` 并在 `/api/v2/merchants` 附带 `campaign_summary`。
- **Modify `frontend/src/api/types.ts` & `frontend/src/features/v2/workspaceState.ts`**：同步 5 阶段类型、双区池过滤、5 组日程分组（插入 `campaign`「本轮价卡触达」组）及老客到期上浮排序。
- **Create `frontend/src/features/v2/CampaignWaveDialog.tsx`**：半月价卡/海报触达发起弹窗（阶段多选、静默天数阈值、实时命中预览与一键派发）。
- **Modify `frontend/src/features/v2/V2WorkspacePage.tsx`、`MerchantQueuePane.tsx`、`V2IdentityDirectoryPage.tsx`、`frontend/src/styles/v2.css`**：顶栏拆分为 `[ 待跟进 ] | [ 未转化 · 已下单 · 已暂缓 ]`，`未转化` 队列头部内联 3 阶段筛选胶囊与「发起价卡触达」入口（含 15 天周期徽标）。
- **Create / Update Tests**：`tests/test_schema38_five_stage_model.py`、`tests/test_hot_window_patrol_and_wakeup.py`、`tests/test_campaign_waves.py`、更新历史测试中的旧阶段字面量，以及 `frontend/src/features/v2/StateModelAndCampaignWave.test.tsx`。

---

### Task 1: Schema 38 数据库迁移与全局 5 阶段枚举归一化

**Files:**
- Create: `src/wechat_agent/storage/migrations/037_five_stage_and_wave_model.sql`
- Modify: `src/wechat_agent/storage/db.py:9,83-122`
- Modify: `src/wechat_agent/v2/follow_up_rules.py:10-60`
- Modify: `src/wechat_agent/v2/summarizer.py:39-95,135-160,420-530,715-730`
- Modify: `src/wechat_agent/v2/company_links.py:220-300,390-415,535-555,685-695`
- Modify: `src/wechat_agent/v2/shipment_scanner.py:153-193`
- Test: `tests/test_schema38_five_stage_model.py` (new) + update stage literals in existing `tests/test_*.py`

**Interfaces:**
- Produces in `wechat_agent.v2.follow_up_rules`:
  - `Stage = Literal["新建联", "需求沟通", "报价促单", "已下单", "暂缓"]`
  - `STAGES: tuple[str, ...] = ("新建联", "需求沟通", "报价促单", "已下单", "暂缓")`
  - `UNCONVERTED_STAGES: tuple[str, ...] = ("新建联", "需求沟通", "报价促单")`
  - `normalize_stage(raw: str | None, *, default: str = "新建联") -> str`
  - `clear_open_campaign_todos(conn: sqlite3.Connection, account_id: str, contact_id: str) -> int`

- [ ] **Step 1: Write the failing test in `tests/test_schema38_five_stage_model.py`**

```python
from wechat_agent.storage.db import SCHEMA_VERSION, _MIGRATIONS, _run_sql_migration, migrate, open_db
from wechat_agent.v2.follow_up_rules import STAGES, UNCONVERTED_STAGES, normalize_stage
from wechat_agent.v2.summarizer import SummaryDraft


def test_schema_38_migrates_legacy_seven_stages_and_creates_campaign_waves(tmp_path):
    assert SCHEMA_VERSION == 38
    assert STAGES == ("新建联", "需求沟通", "报价促单", "已下单", "暂缓")
    assert UNCONVERTED_STAGES == ("新建联", "需求沟通", "报价促单")

    db_file = tmp_path / "legacy37.sqlite3"
    conn = open_db(db_file)
    conn.execute("CREATE TABLE schema_version (singleton INTEGER PRIMARY KEY CHECK(singleton=1), version INTEGER NOT NULL)")
    for ver, mig in _MIGRATIONS:
        if ver >= 38:
            break
        if isinstance(mig, str):
            _run_sql_migration(conn, mig)
        else:
            mig(conn)
        conn.execute("INSERT OR REPLACE INTO schema_version(singleton, version) VALUES (1, ?)", (ver,))
    conn.commit()

    conn.execute("INSERT INTO accounts(account_id) VALUES ('acc1')")
    for cid, old_stage in [
        ("c_ice", "待破冰"),
        ("c_need", "需求沟通"),
        ("c_quote", "询价中"),
        ("c_plan", "方案对接"),
        ("c_ord", "备货中"),
        ("c_inv", "无效"),
    ]:
        conn.execute(
            "INSERT INTO contacts(account_id, contact_id, is_self, identity_state, role) VALUES ('acc1', ?, 0, 'active', 'merchant')",
            (cid,),
        )
        conn.execute(
            "INSERT INTO merchant_cards(account_id, contact_id, stage) VALUES ('acc1', ?, ?)",
            (cid, old_stage),
        )
    conn.commit()

    migrate(conn)
    mapped = dict(conn.execute("SELECT contact_id, stage FROM merchant_cards WHERE account_id='acc1'").fetchall())
    assert mapped == {
        "c_ice": "新建联",
        "c_need": "需求沟通",
        "c_quote": "报价促单",
        "c_plan": "报价促单",
        "c_ord": "已下单",
        "c_inv": "暂缓",
    }
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "campaign_waves" in tables


def test_normalize_stage_maps_legacy_llm_and_api_aliases():
    assert normalize_stage("待破冰") == "新建联"
    assert normalize_stage("询价中") == "报价促单"
    assert normalize_stage("方案对接") == "报价促单"
    assert normalize_stage("备货中") == "已下单"
    assert normalize_stage("无效") == "暂缓"
    assert normalize_stage("已暂缓") == "暂缓"
    draft = SummaryDraft.model_validate({"has_business_update": True, "stage": "方案对接"})
    assert normalize_stage(draft.stage) == "报价促单"
```

- [ ] **Step 2: Run test to verify it fails**

Run: `PYTHONPATH=src pytest tests/test_schema38_five_stage_model.py -v`
Expected: FAIL (`AssertionError: assert 37 == 38` / `ImportError: cannot import name 'normalize_stage'`).

- [ ] **Step 3: Create `037_five_stage_and_wave_model.sql`, bump `SCHEMA_VERSION = 38`, and implement `normalize_stage` across `follow_up_rules.py`, `summarizer.py`, `company_links.py`, `shipment_scanner.py`**

Rebuild `merchant_cards` preserving all 18 columns (`account_id, contact_id, stage, stage_locked, goods_summary, route_quote, blocker, summary, evidence_msg_ids, suggested_role, role_reason, manual_note, tracking_numbers, last_analyzed_msg_id, last_analyzed_at, updated_at, next_follow_up_at, next_action, last_followed_at, analysis_version`) with `DEFAULT '新建联'` and `CHECK(stage IN ('新建联', '需求沟通', '报价促单', '已下单', '暂缓'))`; normalize `follow_up_logs.stage_before` / `stage_after`; create `campaign_waves` table and `idx_campaign_waves_account_created`. Update existing backend test files (`tests/test_deploy_scripts_and_docs.py` and the 14 v2 stage test files) to the 5 canonical stage literals.

- [ ] **Step 4: Run test suite to verify migration and existing tests pass**

Run: `PYTHONPATH=src pytest -q`
Expected: PASS (0 failures).

- [ ] **Step 5: Commit**

```bash
git add src/wechat_agent/storage/ src/wechat_agent/v2/ tests/
git commit -m "feat(v2): migrate merchant state machine to 5 canonical stages (Schema 38)"
```

---

### Task 2: 统一「待跟进」行动收件箱规则（老客到期上浮 + 手动设商家自动挂破冰待办）

**Files:**
- Modify: `src/wechat_agent/v2/follow_up_rules.py:108-217`
- Modify: `src/wechat_agent/api/v2_workspace.py:420-660,705-795,980-1035,1905-1985`
- Test: `tests/test_schema38_five_stage_model.py`

**Interfaces:**
- Produces in `wechat_agent.v2.follow_up_rules`:
  - `is_ordered_actionable(*, stage: str, next_follow_up_at: str | None, has_immediate_todo: bool, has_due_48h_intent: bool, today: date | None = None) -> bool`
- Produces on every serialized card dict from `build_merchant_card_response` / `GET /api/v2/merchants`:
  - `in_todo_inbox: bool` (`True` when unconverted card has `follow_up_status in {"todo", "scheduled"}`, OR when `stage == "已下单"` and `is_ordered_actionable(...)` is `True`)
  - `campaign_only_todo: bool` (`True` iff card is in `todo` strictly because all its immediate open todos have `dedupe_key LIKE 'campaign:%'` and it has no overdue/today due date and no 72h `awaiting_reply`)

- [ ] **Step 1: Append failing tests in `tests/test_schema38_five_stage_model.py`**

```python
def test_ordered_merchant_surfaces_in_todo_inbox_only_when_due_while_keeping_ordered_pool_count(client_with_account):
    client, account_id, db_path = client_with_account
    # Seed 1 ordered merchant with future follow-up (+15d) and 1 ordered merchant with today due todo
    # Assert: status_counts['ordered'] == 2, status_counts['unconverted'] == 0
    # Assert: future-scheduled ordered merchant has in_todo_inbox is False
    # Assert: due-today ordered merchant has in_todo_inbox is True and follow_up_badge == '老客复购'
    # Assert: GET /api/v2/merchants?stage=due returns ONLY the due-today ordered merchant


def test_manual_set_role_merchant_creates_new_connect_card_and_icebreak_todo(client_with_account):
    client, account_id, _ = client_with_account
    # Insert unknown contact 'wxid_manual_m1', call POST /api/v2/contacts/roles with role='merchant'
    # Assert returned card has stage == '新建联', open_todo_count == 1, in_todo_inbox is True
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `PYTHONPATH=src pytest tests/test_schema38_five_stage_model.py -k "ordered_merchant_surfaces or manual_set_role" -v`
Expected: FAIL (`KeyError: 'in_todo_inbox'` / `open_todo_count == 0`).

- [ ] **Step 3: Implement `is_ordered_actionable`, `in_todo_inbox`, `campaign_only_todo`, and manual-merchant icebreak seeding**

In `follow_up_rules.py`, keep `compute_follow_up_status(stage="已下单") == "ordered"` so `status_counts["ordered"]` stays 100% mutually exclusive with `unconverted` and `archived`, while computing `in_todo_inbox` (`status in {"todo", "scheduled"}` for `UNCONVERTED_STAGES`, or `is_ordered_actionable` for `stage == "已下单"` with badge `"老客复购"` / `"老客新意向"`). Increment `due_count` / `status_counts["todo"]` whenever `in_todo_inbox` is triggered by an immediate/due item (including actionable `已下单` cards), and include `in_todo_inbox` cards on `stage == "due"`. In `update_v2_contact_roles`, call `seed_new_merchant_icebreaks(conn, body.account_id, updated_ids)` inside the transaction when `body.role == "merchant"`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `PYTHONPATH=src pytest tests/test_schema38_five_stage_model.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/wechat_agent/v2/follow_up_rules.py src/wechat_agent/api/v2_workspace.py tests/test_schema38_five_stage_model.py
git commit -m "feat(v2): surface due ordered callbacks in todo inbox and seed icebreak on manual merchant role"
```

---

### Task 3: 短期 72h 热追单封顶巡检与「暂缓」回头询价自动唤醒

**Files:**
- Modify: `src/wechat_agent/v2/auto_patrol.py:51-681`
- Modify: `src/wechat_agent/v2/auto_pipeline.py:504-598`
- Test: `tests/test_hot_window_patrol_and_wakeup.py` (new)

**Interfaces:**
- Produces in `wechat_agent.v2.auto_patrol`:
  - `ICEBREAK_FOLLOWUP_DELAY_HOURS = 72.0`
  - `QUOTE_FOLLOWUP_DELAY_HOURS = 72.0`
  - `wake_returning_paused_merchants(conn: sqlite3.Connection, account_id: str, *, now: datetime | None = None) -> dict[str, int]` (returns `{"woken": int}`)
  - `run_preshipment_patrol(conn: sqlite3.Connection, account_id: str, *, now: datetime | None = None) -> dict[str, int]` (extended return keys: `icebreak_followups_created`, `quote_followups_created`, `paused_woken`, plus `intent_todos_created` now covering `stage IN ('报价促单', '已下单')`)

- [ ] **Step 1: Write failing tests in `tests/test_hot_window_patrol_and_wakeup.py`**

```python
def test_secondary_icebreak_fires_once_after_72h_silence_and_never_loops(tmp_path):
    # 1) Merchant in '新建联', initial 'icebreak:c1' marked done at T0.
    # 2) At T0 + 48h -> patrol creates 0 todos.
    # 3) At T0 + 73h with no merchant reply -> patrol creates 1 open 'icebreak_followup:c1'.
    # 4) Operator marks 'icebreak_followup:c1' done; at T0 + 160h -> patrol creates 0 todos (capped at 1).


def test_post_quote_72h_followup_fires_once_per_quote_and_withdraws_if_merchant_replies(tmp_path):
    # 1) Merchant in '报价促单', provider sent quote msg 'm_q1' at T0 ('英国卡航 16元/kg'), merchant silent.
    # 2) At T0 + 73h -> patrol creates 'quote_followup:m_q1'.
    # 3) Case A: merchant replies at T0 + 74h -> next patrol auto-withdraws open 'quote_followup:m_q1'.
    # 4) Case B: operator completes 'quote_followup:m_q1' -> no more todos until a new quote 'm_q2' arrives.


def test_paused_merchant_ignores_closing_ack_but_wakes_on_post_pause_freight_inquiry(tmp_path):
    # 1) Merchant paused ('暂缓', stage_locked=1) at T_pause.
    # 2) Merchant sends '好的谢谢' at T_pause + 5m -> stays '暂缓', 0 todos.
    # 3) Merchant sends '最近德国海运什么价格？有2方货要发' at T_pause + 2d -> wakes to '报价促单', stage_locked=0.
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `PYTHONPATH=src pytest tests/test_hot_window_patrol_and_wakeup.py -v`
Expected: FAIL (`ImportError` / missing keys).

- [ ] **Step 3: Implement `wake_returning_paused_merchants` and 72h single-shot patrols in `auto_patrol.py` & wire into `auto_pipeline.py`**

- `wake_returning_paused_merchants`: scan `stage == '暂缓'` primary cards; find latest cluster-member message with `sent_at > merchant_cards.updated_at` and `kind IN ('text', 'quote')`; skip if `is_closing_ack(body)` or neither `GROUP_FREIGHT_INQUIRY_RE.search(body)` nor `DOCKING_GROUP_HINT_RE.search(body)`; unlock to `'报价促单'` (if `GROUP_FREIGHT_INQUIRY_RE.search(body)` or `route_quote` non-empty) else `'需求沟通'`, setting `stage_locked = 0, updated_at = msg.sent_at` and inserting an immediate AI todo `paused_wakeup:{msg.message_id}` (`暂缓客户重新询盘：...`) so the merchant surfaces immediately in `待跟进` even without waiting for LLM refresh.
- `icebreak_followup:{cid}` & `quote_followup:{quote_msg_id}`: enforce single-shot history check across ALL statuses (`SELECT 1 FROM merchant_todos WHERE account_id=? AND contact_id IN (...) AND dedupe_key=?`), auto-withdrawing open ones if a newer cluster-member message arrived after `created_at`.
- Expand `48h unverified_intent` SQL filter from `mc.stage IN ('报价促单')` to `mc.stage IN ('报价促单', '已下单')` (removing `'已下单'` from `skip_merchants` only for step 1 intent verification, while keeping `'已下单'` excluded from presales quote/icebreak rules).

- [ ] **Step 4: Run tests to verify they pass**

Run: `PYTHONPATH=src pytest tests/test_hot_window_patrol_and_wakeup.py -v && PYTHONPATH=src pytest -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/wechat_agent/v2/auto_patrol.py src/wechat_agent/v2/auto_pipeline.py tests/test_hot_window_patrol_and_wakeup.py
git commit -m "feat(patrol): add 72h single-shot icebreak/quote follow-ups and paused inquiry auto-wakeup"
```

---

### Task 4: 半月价卡/海报一键批次激活引擎与 API（方式 1）

**Files:**
- Create: `src/wechat_agent/v2/campaigns.py`
- Modify: `src/wechat_agent/api/v2_workspace.py:615-685,2350-2450`
- Test: `tests/test_campaign_waves.py` (new)

**Interfaces:**
- Produces in `wechat_agent.v2.campaigns`:
  - `CAMPAIGN_CYCLE_DAYS = 15`
  - `DEFAULT_MIN_SILENT_DAYS = 10`
  - `get_campaign_status(conn: sqlite3.Connection, account_id: str, *, now: datetime | None = None) -> dict`
  - `preview_or_launch_campaign_wave(conn: sqlite3.Connection, account_id: str, *, title: str, stages: list[str], min_silent_days: int = 10, preview_only: bool = False, now: datetime | None = None) -> dict`
- Produces HTTP endpoints on `v2_workspace.router`:
  - `GET /api/v2/campaigns/status?account_id=...`
  - `POST /api/v2/campaigns/waves` (`{ account_id, title, stages?, min_silent_days?, preview_only? }`)
  - Embeds `campaign_summary` in `GET /api/v2/merchants` response.

- [ ] **Step 1: Write failing tests in `tests/test_campaign_waves.py`**

```python
def test_campaign_wave_filters_by_stage_and_silent_days_replaces_old_wave_and_tracks_15d_due(client_with_account):
    # Seed 4 merchants:
    # - m_silent_12d ('报价促单', last followed 12d ago) -> eligible
    # - m_recent_2d ('报价促单', last followed 2d ago) -> skipped when min_silent_days=10
    # - m_ordered ('已下单', silent 20d) -> strictly excluded
    # - m_paused ('暂缓', silent 30d) -> strictly excluded
    # 1) POST /api/v2/campaigns/waves with preview_only=True -> target_count == 1
    # 2) POST /api/v2/campaigns/waves with title='12月下半月欧区新价卡', preview_only=False -> creates wave & open todo '价卡触达：12月下半月欧区新价卡'
    # 3) m_silent_12d now has in_todo_inbox=True and campaign_only_todo=True; if an urgent manual todo is also added to m_silent_12d, campaign_only_todo becomes False!
    # 4) Launching a 2nd wave replaces uncompleted open campaign:* todos from wave 1 instead of stacking two price-card todos.
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `PYTHONPATH=src pytest tests/test_campaign_waves.py -v`
Expected: FAIL (`404 Not Found` on `/api/v2/campaigns/waves`).

- [ ] **Step 3: Implement `src/wechat_agent/v2/campaigns.py` and wire routes into `v2_workspace.py`**

Compute each unconverted primary card's last touch timestamp as `max(card.last_followed_at, latest_cluster_message_sent_at)` (cards with neither are eligible regardless of `min_silent_days`). When `preview_only=False`, delete open `dedupe_key LIKE 'campaign:%'` todos for `account_id`, insert row into `campaign_waves`, and insert `dedupe_key = f"campaign:{wave_id}:{cid}"` open todos (`source='ai'`). Clear open `campaign:*` todos automatically whenever a merchant enters `'已下单'` or `'暂缓'`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `PYTHONPATH=src pytest tests/test_campaign_waves.py -v && PYTHONPATH=src pytest -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/wechat_agent/v2/campaigns.py src/wechat_agent/api/v2_workspace.py tests/test_campaign_waves.py
git commit -m "feat(campaigns): add bi-weekly price-card batch wave preview, launch & 15d cycle status"
```

---

### Task 5: 前端顶栏双区隔离、未转化三态内联筛选与「本轮价卡触达」折叠组

**Files:**
- Modify: `frontend/src/api/types.ts:124-245`
- Modify: `frontend/src/features/v2/workspaceState.ts:17-345`
- Create: `frontend/src/features/v2/CampaignWaveDialog.tsx`
- Modify: `frontend/src/features/v2/MerchantQueuePane.tsx:18-153`
- Modify: `frontend/src/features/v2/V2WorkspacePage.tsx:210-270,1145-1340`
- Modify: `frontend/src/features/v2/V2IdentityDirectoryPage.tsx:248-260`
- Modify: `frontend/src/styles/v2.css`
- Test: `frontend/src/features/v2/StateModelAndCampaignWave.test.tsx` (new), update `frontend/src/features/v2/workspaceState.test.ts` & `frontend/src/features/v2/V2WorkspacePage.test.tsx`

**Interfaces:**
- Updates in `frontend/src/api/types.ts`:
  - `export type V2Stage = "新建联" | "需求沟通" | "报价促单" | "已下单" | "暂缓";`
  - `export type V2ScheduleGroupKey = "today" | "campaign" | "tomorrow" | "week" | "later";`
  - `V2CampaignSummary`: `{ wave_id: string | null; title: string; created_at: string | null; days_since_last_wave: number | null; cycle_due: boolean; open_count: number; done_count: number; target_count: number; default_eligible_count: number }`
  - `V2MerchantCard`: optional `in_todo_inbox?: boolean; campaign_only_todo?: boolean;`

- [ ] **Step 1: Write failing frontend unit tests in `frontend/src/features/v2/StateModelAndCampaignWave.test.tsx`**

```tsx
it("separates 待跟进 action inbox from [未转化 · 已下单 · 已暂缓] asset pools in topbar", async () => {
  // Render V2WorkspacePage; assert .ag-inbox-rail contains '待跟进' and separate .ag-pool-rail contains '未转化', '已下单', '已暂缓'
});

it("places campaign-only cards into collapsible 本轮价卡触达 group below 今日与尽快 while keeping urgent cards in 今日与尽快", () => {
  // Call groupTodoMerchantsBySchedule with 1 urgent card, 1 urgent+campaign card, 1 campaign-only card, 1 due ordered card
  // Assert group keys order is ['today', 'campaign'], today has 3 items (including urgent+campaign and due ordered), campaign has 1 item
});

it("previews and launches a bi-weekly price-card wave from 未转化 view", async () => {
  // Switch to '未转化', verify inline stage pills ('全部', '新建联', '需求沟通', '报价促单') and click '发起价卡触达'
  // Submit dialog with title '12月下半月欧区新价卡' -> assert POST /api/v2/campaigns/waves called and view switches/refreshes cleanly
});
```

- [ ] **Step 2: Run Vitest to verify tests fail**

Run: `PATH="/home/spark/.local/node24/bin:$PATH" npm --prefix frontend run test:unit -- --run src/features/v2/StateModelAndCampaignWave.test.tsx`
Expected: FAIL.

- [ ] **Step 3: Implement Dual-Zone Topbar, 5-Stage Frontend State, `本轮价卡触达` Schedule Group, and `CampaignWaveDialog`**

- Topbar (`V2WorkspacePage.tsx`): left `.ag-inbox-rail` renders standalone `[ ● 待跟进 N ]` tab; divider `.ag-rail-divider`; right `.ag-pool-rail` renders `[ 未转化 A | 已下单 B | 已暂缓 C ]`.
- Queue header (`MerchantQueuePane.tsx` / `V2WorkspacePage.tsx`): when `statusFilter === "unconverted"`, render compact 1-click stage pills (`全部 / 新建联 / 需求沟通 / 报价促单`) + `发起价卡触达` button (showing subtle `待触达 · 距上次 X 天` dot when `campaign_summary?.cycle_due` is `true`).
- `groupTodoMerchantsBySchedule`: route `card.campaign_only_todo === true` into `buckets.campaign` (`本轮价卡触达`, positioned right after `today` `今日与尽快`).
- Update existing frontend test fixtures from old stage names (`待破冰 / 询价中 / 方案对接 / 备货中`) to the 5 canonical stages.

- [ ] **Step 4: Run full frontend & backend test suites and production build**

Run:
```bash
PATH="/home/spark/.local/node24/bin:$PATH" npm --prefix frontend run test:unit -- --run && \
PATH="/home/spark/.local/node24/bin:$PATH" npm --prefix frontend run build && \
PYTHONPATH=src pytest -q
```
Expected: All frontend tests PASS, `tsc -b && vite build` exits 0, all backend tests PASS.

- [ ] **Step 5: Commit**

```bash
git add frontend/ docs/superpowers/
git commit -m "feat(ui): split inbox vs asset pools topbar, add campaign wave dialog & collapsible wave group"
```
