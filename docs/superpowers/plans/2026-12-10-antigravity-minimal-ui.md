# Apple × Antigravity 极简工作台与状态减负 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 将工作台状态收敛为 4 态时间序日程（合并「待跟进+已排期」为时间分组日程、合并「暂缓+无效」为静默「已暂缓」），移除设置页 4 处过时 v1 配置并补齐 `wx-cli` 实时探测与模型极简预设，以 Apple × Antigravity 方案 A（单行顶栏 + 无框悬浮双栏 + 渐进式展开）大幅降低页面信息密度。

**Architecture:** 后端通过 Schema 34 将存量 `无效` 归并入 `暂缓`，并将 `暂缓` 统一为“默认静默不产待办、仅手动恢复或扫出新 `EU-FH` 单自动唤醒至 `备货中`”；同时新增轻量 `GET /api/v2/source/status` 探测本地 `wx-cli` 在线状态。前端在 `workspaceState.ts` 中将 `todo` 与 `scheduled` 聚合为按 `今日与尽快 / 明天 / 近 7 天 / 后续排期` 严格排序的日程组，把原本 6 层纵向顶栏与套娃描边卡片重构为单行悬浮顶栏、两行极简左列表、标题内联阶段浮层与聚焦展开式新建待办条，并瘦身重构设置页与模型配置弹窗。

**Tech Stack:** Python 3.12, FastAPI, SQLite (WAL), React 19, TypeScript, Motion (`motion/react`), Lucide Icons, Vitest, Pytest.

**Spec:** `docs/superpowers/specs/2026-12-10-antigravity-minimal-ui-design.md`

## Global Constraints

- 界面语言统一为简体中文；头程渠道仅限 `海运` / `班列` / `卡航`；平台发货单号正则保持 `EU-FH[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*`。
- 顶部主状态固定为 4 个：`待跟进`（合并原 `todo` + `scheduled`）| `待确认`（仅 `suggested_todo_count > 0`）| `全部商家` | `已暂缓`（合并原 `暂缓` + `无效`）。
- 处于 `暂缓` 的商家默认静默：不触发 48h 备货意向核实待办与 6h 群服务商超时待办，普通聊天消息不自动唤醒；仅手动点击「恢复跟进 / 活跃阶段」或检测到新 `EU-FH` 平台单号时唤醒至 `备货中`。
- 保持人工身份确认原则（不自动踢出未锁定商家），保留「确认是商家（忽略）」「改为服务商」与移出后「撤销」能力。
- 视觉遵循方案 A（Apple × Antigravity）：移除全局点阵网格背景、移除外层套娃实线框、移除常驻五步大阶段卡片与常驻多行日期胶囊区，确保 `tsc -b && vite build` 零未使用变量与零类型错误。

## Review Focus

1. **已暂缓商家收到普通寒暄 vs 收到新 `EU-FH` 单号**：收到普通询价/寒暄时必须保持 `暂缓` 且 0 新增建议待办；一旦聊天中出现新 `EU-FH` 单号，必须在单号回溯时自动解除暂缓并唤醒为 `备货中`（由 Task 1 测试固定）。
2. **存量 `stage = '无效'` 商家升级与旧请求兼容**：升级 Schema 34 后存量 `无效` 自动转为 `暂缓` 且清理残留 `suggested` 待办；若 API 收到 `stage="无效"` 请求应平滑归一化为 `暂缓` 不抛 500（由 Task 1 测试固定）。
3. **跨天排期商家的严格时间顺序与分组归属**：同时存在“已逾期 2 天”“今天到期”“尽快（无日期）”“明天”“5 天后”“15 天后”的待办商家时，`待跟进` 列表必须严格按 `已逾期 -> 今天 -> 尽快 -> 私聊待回 -> 明天 -> 近 7 天 -> 后续排期` 顺序排列且分组标题无空组（由 Task 3 测试固定）。
4. **刚记入未满 48h 的备货意向（`suggested_todo_count == 0`）不得提前挤入「待确认」**：只有真正生成了 `suggested` 待办的商家才计入 `待确认`，避免出现“点进待确认却看不到待确认卡片”的空状态（由 Task 1 & Task 3 测试固定）。
5. **`wx-cli` 未启动或超时时设置页探测不崩不卡**：`GET /api/v2/source/status` 在本地 `wx-cli` 未运行或连接被拒绝时，必须在 2 秒内返回 `200 OK` 且 `reachable: false` 及可读提示，绝不抛 500（由 Task 2 测试固定）。

---

## File Structure

- **Backend Storage & Rules (Task 1)**
  - Create: `src/wechat_agent/storage/migrations/033_merge_invalid_into_paused.sql` — Schema 34 迁移：存量 `无效` 归并为 `暂缓` 并清理 `暂缓` 商家的未确认 `suggested` 待办。
  - Modify: `src/wechat_agent/storage/db.py` — `SCHEMA_VERSION = 34` 并注册迁移 `033`。
  - Modify: `src/wechat_agent/v2/follow_up_rules.py` — `暂缓`（及兼容 `无效`）统一静默归档；`pending_confirm` 严格对齐 `suggested_todo_count > 0`。
  - Modify: `src/wechat_agent/v2/auto_patrol.py` — `run_preshipment_patrol` 跳过 `stage IN ('暂缓', '无效')` 商家。
  - Modify: `src/wechat_agent/v2/shipment_scanner.py` — `backfill_merchant_shipments` 在为 `stage IN ('暂缓', '无效')` 商家新插入 `EU-FH` 批次时，自动将其唤醒为 `stage = '备货中', stage_locked = 0`。
  - Modify: `src/wechat_agent/v2/summarizer.py` & `src/wechat_agent/v2/auto_pipeline.py` & `src/wechat_agent/api/v2_workspace.py` — `find_dirty_merchants` 跳过 `stage IN ('暂缓', '无效')`（新 `EU-FH` 单已由前置 `backfill_merchant_shipments` 0-Token 唤醒后再进 dirty 刷新！），`PATCH /api/v2/merchants/{id}` 设 `暂缓`（或兼容入参 `无效` 归一化为 `暂缓`）时清理未确认 `suggested` 待办。
  - Create/Modify Tests: `tests/test_paused_silence_and_schedule_order.py`, `tests/test_summarizer_platform_todos.py`, `tests/test_group_context_and_queue_priority.py`, `tests/test_zero_msg_pollution_cleanup_and_toggle.py`.
- **Backend `wx-cli` Probe & Model Quick-Config Support (Task 2)**
  - Modify: `src/wechat_agent/api/v2_workspace.py` — 新增 `GET /api/v2/source/status` 只读探测本地 `wx-cli` `/api/v1/health`（2s 超时容错）。
  - Test: `tests/test_v2_source_status.py`.
- **Frontend Pure State & Chronological Agenda Grouping (Task 3)**
  - Modify: `frontend/src/api/types.ts` — `V2StatusFilter = "todo" | "pending_confirm" | "active" | "archived"`，`V2ScheduleGroupKey = "today" | "tomorrow" | "week" | "later"`，`V2SourceLiveStatus`。
  - Modify: `frontend/src/features/v2/workspaceState.ts` — `待跟进`（`todo`）聚合 `todo + scheduled`，新增 `groupTodoMerchantsBySchedule(items, todayStr)` 按时间严格排序并输出非空时间分组，移除前端 `ARCHIVED_STAGES` 中的 `"无效"`。
  - Modify: `frontend/src/features/v2/workspaceState.test.ts` — 覆盖 4 态计数、时间分组排序与边界用例。
- **Frontend Apple × Antigravity Workspace & Directory Redesign (Task 4)**
  - Modify: `frontend/src/app/App.tsx` — 工作台与联系人身份页采用一体化沉浸式单行顶栏（去掉高占位的旧 `page-header` 大标题行，将自动同步胶囊/启停开关嵌入顶栏右侧）。
  - Modify: `frontend/src/features/v2/V2WorkspacePage.tsx` — 4 态分段顶栏 + 轻量阶段/疑似非商家弹出筛选器 + 详情区标题旁可点击阶段切换胶囊 + 右上角单「暂缓 / 恢复跟进」幽灵动作。
  - Modify: `frontend/src/features/v2/MerchantQueuePane.tsx` — 支持时间分组黏性小标题 + 极简两行无描边悬浮列表项。
  - Modify: `frontend/src/features/v2/FollowUpTodoPane.tsx` — 移除五步大阶段卡片；顶部改为单行无框 `+ 添加跟进事项…`（聚焦/输入时展开快捷日期条），突出待确认/待执行清单。
  - Modify: `frontend/src/features/v2/V2IdentityDirectoryPage.tsx` & `frontend/src/styles/v2.css` — 移除全局点阵网格与多层套娃描边，全面切换为 Apple × Antigravity 无框毛玻璃悬浮视觉系统。
- **Frontend Minimalist Settings & Model Dialog Overhaul (Task 5)**
  - Modify: `frontend/src/features/settings/SettingsPage.tsx` — 移除「联系人管理」「每日整理（调度待接入）」「图片与文件（待接入）」与误导性“文本预算未核对”提示；重构为「工作微信连接（含实时探测）」「AI 模型服务」「外观与数据导入」三块极简 Bento 卡片。
  - Modify: `frontend/src/features/settings/ModelConfigDialog.tsx` — 增加 `DeepSeek` / `OpenAI 兼容` 一键预设，默认自动填充 `context_tokens=64000, max_output_tokens=4096`（高级参数可折叠），彻底移除繁琐的“供应商 HTTPS 文档预算核对”步骤。

---

### Task 1: Schema 34 合并「暂缓+无效」与「暂缓默认静默 / 新 EU-FH 单自动唤醒」后端规则

**Files:**
- Create: `src/wechat_agent/storage/migrations/033_merge_invalid_into_paused.sql`
- Modify: `src/wechat_agent/storage/db.py`
- Modify: `src/wechat_agent/v2/follow_up_rules.py`
- Modify: `src/wechat_agent/v2/auto_patrol.py`
- Modify: `src/wechat_agent/v2/shipment_scanner.py`
- Modify: `src/wechat_agent/v2/summarizer.py`
- Modify: `src/wechat_agent/v2/auto_pipeline.py`
- Modify: `src/wechat_agent/api/v2_workspace.py`
- Create: `tests/test_paused_silence_and_schedule_order.py`
- Modify: `tests/test_summarizer_platform_todos.py`, `tests/test_group_context_and_queue_priority.py`, `tests/test_zero_msg_pollution_cleanup_and_toggle.py`

**Interfaces:**
- Produces:
  - `SCHEMA_VERSION = 34`
  - `backfill_merchant_shipments(conn, account_id, contact_id=None)` returns `{"merchants_scanned": int, "orders_found": int, "orders_inserted": int, "merchants_woken": int}` (waking `stage IN ('暂缓', '无效')` to `stage='备货中', stage_locked=0` whenever a new `EU-FH` order is inserted).
  - `PATCH /api/v2/merchants/{contact_id}` normalizes `stage="无效"` -> `"暂缓"`, sets `stage_locked=1`, and deletes `status='suggested'` todos when entering `"暂缓"`.

- [ ] **Step 1: Write failing tests in `tests/test_paused_silence_and_schedule_order.py`**

```python
def test_schema_34_merges_invalid_into_paused_and_clears_suggested_todos(tmp_path):
    # Pre-seed schema 33 DB with stage='无效' card + suggested todo on '暂缓' card
    # Run migrate(conn) -> assert SCHEMA_VERSION == 34, stage == '暂缓', suggested todo count == 0
    ...

def test_paused_merchant_stays_silent_on_chat_and_patrol_but_wakes_on_new_eu_fh_order(tmp_path):
    # 1. Merchant in stage='暂缓' receives normal inquiry + 50h old unverified_intent + 8h unanswered group inquiry
    #    -> find_dirty_merchants skips it, run_preshipment_patrol skips it, compute_follow_up_status == 'archived'
    # 2. New message with 'EU-FH261210999' arrives -> backfill_merchant_shipments wakes stage to '备货中', stage_locked == 0
    ...

def test_unverified_intent_under_48h_without_suggested_todo_does_not_enter_pending_confirm():
    # suggested_todo_count == 0, unverified_intent_count == 1 -> compute_follow_up_status == 'normal' (not 'pending_confirm')
    ...
```

- [ ] **Step 2: Run tests to verify failure**

Run: `.venv/bin/pytest -q tests/test_paused_silence_and_schedule_order.py`
Expected: FAIL (`SCHEMA_VERSION` is 33; `暂缓` still wakes on private messages / patrol; `unverified_intent_count` triggers `pending_confirm`).

- [ ] **Step 3: Implement Schema 34 migration & unified `暂缓` silence / `EU-FH` wake rules**
  - In `033_merge_invalid_into_paused.sql`: `UPDATE merchant_cards SET stage='暂缓', stage_locked=1 WHERE stage='无效'; DELETE FROM merchant_todos WHERE status='suggested' AND EXISTS (SELECT 1 FROM merchant_cards mc WHERE mc.account_id=merchant_todos.account_id AND mc.contact_id=merchant_todos.contact_id AND mc.stage='暂缓');`
  - Bump `SCHEMA_VERSION = 34` in `db.py` (relax `assert SCHEMA_VERSION >= 33` in `tests/test_zero_msg_pollution_cleanup_and_toggle.py`).
  - In `follow_up_rules.py`: treat `stage in {"暂缓", "无效"}` uniformly as `(5, "已暂缓", h)` -> `archived`; trigger `priority = 1` (`pending_confirm`) strictly on `suggested_todo_count > 0`.
  - In `auto_patrol.py`: skip `stage IN ('暂缓', '无效')` in `run_preshipment_patrol`.
  - In `shipment_scanner.py`: when `cur.rowcount > 0` inserts a new `EU-FH` batch, `UPDATE merchant_cards SET stage='备货中', stage_locked=0, updated_at=? WHERE account_id=? AND contact_id=? AND stage IN ('暂缓', '无效')`.
  - In `auto_pipeline.py` (`find_dirty_merchants`) & `summarizer.py` (`_persist_refresh`) & `v2_workspace.py` (`patch_v2_merchant`): normalize `"无效"` -> `"暂缓"`, skip `stage IN ('暂缓', '无效')` in `find_dirty_merchants`, mute `暂缓` unless `has_new_eu_fh_order`, and clear `status='suggested'` todos when patching to `"暂缓"`.
  - Update outdated assertions in `tests/test_summarizer_platform_todos.py` and `tests/test_group_context_and_queue_priority.py` to match the unified `暂缓` silence contract.

- [ ] **Step 4: Run backend tests to verify all pass**

Run: `.venv/bin/pytest -q tests/test_paused_silence_and_schedule_order.py tests/test_summarizer_platform_todos.py tests/test_group_context_and_queue_priority.py tests/test_auto_patrol_and_reconcile.py tests/test_auto_pipeline_and_token_guard.py`
Expected: All PASS.

- [ ] **Step 5: Commit**

```bash
git add src/wechat_agent/storage/ src/wechat_agent/v2/ src/wechat_agent/api/v2_workspace.py tests/
git commit -m "feat(v2): merge invalid into silent paused state with EU-FH-only auto-wake (Schema 34)"
```

---

### Task 2: `wx-cli` 本地连接实时探测接口（`GET /api/v2/source/status`）

**Files:**
- Modify: `src/wechat_agent/api/v2_workspace.py`
- Create: `tests/test_v2_source_status.py`

**Interfaces:**
- Produces:
  - `GET /api/v2/source/status?account_id=<id>` returning:
    `{"configured": bool, "base_url": str, "reachable": bool, "ready": bool, "bound_account_id": str, "last_sync_at": str | None, "message": str}` (always HTTP 200 for authorized accounts; 2.0s loopback HTTP timeout).

- [ ] **Step 1: Write failing tests in `tests/test_v2_source_status.py`**

```python
def test_source_status_returns_clean_offline_state_when_wx_cli_unreachable(tmp_path):
    # Configure source.json pointing to an unused local port; call GET /api/v2/source/status
    # Assert 200 OK, reachable is False, base_url matches, no 500 exception
    ...
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest -q tests/test_v2_source_status.py`
Expected: FAIL with 404 Not Found.

- [ ] **Step 3: Implement `GET /api/v2/source/status` in `src/wechat_agent/api/v2_workspace.py`**
  - Read `request.app.state.settings.source_config` via `SourceConfig` (default `http://127.0.0.1:9100`), query last sync timestamp from `operations`, perform a bounded `httpx.AsyncClient(timeout=2.0, trust_env=False)` GET to `{base_url}/api/v1/health`, and return structured online/offline status without mutating DB.

- [ ] **Step 4: Run test to verify it passes**

Run: `.venv/bin/pytest -q tests/test_v2_source_status.py`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/wechat_agent/api/v2_workspace.py tests/test_v2_source_status.py
git commit -m "feat(api): add non-blocking /api/v2/source/status probe for wx-cli health"
```

---

### Task 3: 前端 4 态模型与「待跟进」时间分组严格排序算法

**Files:**
- Modify: `frontend/src/api/types.ts`
- Modify: `frontend/src/features/v2/workspaceState.ts`
- Modify: `frontend/src/features/v2/workspaceState.test.ts`

**Interfaces:**
- Produces:
  - `V2StatusFilter = "todo" | "pending_confirm" | "active" | "archived"`
  - `V2ScheduleGroupKey = "today" | "tomorrow" | "week" | "later"`
  - `V2ScheduleGroup = { key: V2ScheduleGroupKey; label: string; items: V2MerchantCard[] }`
  - `groupTodoMerchantsBySchedule(items: V2MerchantCard[], todayStr: string): V2ScheduleGroup[]`
  - `formatCompactScheduleTag(card: V2MerchantCard, todayStr: string): { text: string; tone: "urgent" | "today" | "upcoming" | "muted" }`

- [ ] **Step 1: Write failing tests in `frontend/src/features/v2/workspaceState.test.ts`**
  - Test that `filterMerchants` with `statusFilter: "todo"` includes both `follow_up_status: "todo"` and `follow_up_status: "scheduled"` cards, sorted chronologically: `overdue (2026-12-08) -> today (2026-12-10) -> immediate (no due_date) -> private awaiting reply -> tomorrow (2026-12-11) -> within 7 days (2026-12-14) -> later (2026-12-25)`.
  - Test that `groupTodoMerchantsBySchedule` groups those items into `今日与尽快`, `明天`, `近 7 天`, `后续排期` and omits empty groups.

- [ ] **Step 2: Run Vitest to verify failure**

Run: `cd frontend && npx vitest run src/features/v2/workspaceState.test.ts`
Expected: FAIL (`groupTodoMerchantsBySchedule` missing; `todo` filter excludes `scheduled`).

- [ ] **Step 3: Implement 4-tab filtering, chronological sorting, and schedule grouping in `types.ts` and `workspaceState.ts`**
  - Update `V2StatusFilter` (drop `"scheduled"`), update `ARCHIVED_STAGES = ["暂缓"]`.
  - In `matchesFilter`: `statusFilter === "todo"` matches `status === "todo" || status === "scheduled"`.
  - Implement `compareTodoChronology(a, b, todayStr)`, `groupTodoMerchantsBySchedule(items, todayStr)`, and `formatCompactScheduleTag(card, todayStr)`.

- [ ] **Step 4: Run Vitest to verify all pass**

Run: `cd frontend && npx vitest run src/features/v2/workspaceState.test.ts`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add frontend/src/api/types.ts frontend/src/features/v2/workspaceState.ts frontend/src/features/v2/workspaceState.test.ts
git commit -m "feat(v2-state): unify todo and scheduled into chronological schedule groups"
```

---

### Task 4: 方案 A — Apple × Antigravity 无框悬浮工作台与联系人名录重构

**Files:**
- Modify: `frontend/src/app/App.tsx`
- Modify: `frontend/src/features/v2/V2WorkspacePage.tsx`
- Modify: `frontend/src/features/v2/MerchantQueuePane.tsx`
- Modify: `frontend/src/features/v2/FollowUpTodoPane.tsx`
- Modify: `frontend/src/features/v2/V2IdentityDirectoryPage.tsx`
- Modify: `frontend/src/styles/v2.css`

**Interfaces:**
- Consumes: `groupTodoMerchantsBySchedule`, `formatCompactScheduleTag`, `V2StatusFilter` from Task 3.
- Produces:
  - Single-row floating top command bar in `V2WorkspacePage` & `V2IdentityDirectoryPage` (receiving `autoSyncControl: ReactNode` from `App.tsx`, eliminating the redundant `<h1>工作台</h1>` header row on workspace/contacts views).
  - Compact clickable stage pill popover (`询价中 ▾`) in inspector header + single `暂缓` / `恢复跟进` ghost button (no `无效` button, no 5-step giant stepper box).
  - Progressive-disclosure `+ 添加跟进事项…` single-line borderless composer in `FollowUpTodoPane` (date pills reveal smoothly on focus or non-empty input).
  - Two-line borderless queue items with sticky chronological group headers (`今日与尽快` / `明天` / `近 7 天` / `后续排期`) in `MerchantQueuePane`.

- [ ] **Step 1: Refactor `App.tsx`, `V2WorkspacePage.tsx`, `MerchantQueuePane.tsx`, `FollowUpTodoPane.tsx`, and `V2IdentityDirectoryPage.tsx`**
  - Pass `autoSyncControl` compact pill into `V2WorkspacePage` and `V2IdentityDirectoryPage`; render `<header className="page-header">` only on `设置` page.
  - Replace persistent `ag-stage-subrail` row with a compact filter dropdown chip (`阶段筛选 ▾` + conditional `疑似非商家 N` pill) on the single top command bar.
  - Replace `暂缓` + `无效` dual buttons with a single `暂缓` (when active) or `恢复跟进` (when `stage === "暂缓"`) button.
  - Replace `ag-stepper-card` in `FollowUpTodoPane.tsx` with an inline clickable stage badge (`selected.stage ▾`) next to `selected.display_name` in `V2WorkspacePage.tsx`, and collapse `.ag-schedule-row` unless composer input is focused or has text.
  - Simplify `MerchantQueuePane.tsx` cards to 2 crisp lines + sticky time-group headers when `statusFilter === "todo"`.

- [ ] **Step 2: Refactor `frontend/src/styles/v2.css` to Apple × Antigravity Spatial Minimalist Tokens**
  - Remove `radial-gradient(var(--ag-grid-dot) ...)` dot-grid background; apply clean ambient surface (`#f5f6f8` light / `#0b0c0f` dark) + floating translucent frosted planes (`backdrop-filter: blur(24px)`, soft diffuse shadow, zero nested box borders).

- [ ] **Step 3: Verify TypeScript build & unit tests**

Run: `cd frontend && npx vitest run src/features/v2/workspaceState.test.ts && npm run build`
Expected: 0 TypeScript errors, Vite production bundle succeeds.

- [ ] **Step 4: Commit**

```bash
git add frontend/src/app/App.tsx frontend/src/features/v2/ frontend/src/styles/v2.css
git commit -m "feat(v2-ui): redesign workspace with Apple x Antigravity floating layout and progressive disclosure"
```

---

### Task 5: 设置页瘦身、模型一键预设与 `wx-cli` 实时在线探测

**Files:**
- Modify: `frontend/src/features/settings/SettingsPage.tsx`
- Modify: `frontend/src/features/settings/ModelConfigDialog.tsx`
- Modify: `frontend/src/app/App.tsx` (clean up unused `onManageContacts` prop if removed)

**Interfaces:**
- Consumes: `GET /api/v2/source/status` from Task 2; existing `GET/PUT /api/model` and `POST /api/model/check`.
- Produces:
  - Streamlined 3-card Bento `SettingsPage`:
    1. **微信数据源 (`wx-cli`)**：绑定账号、本地接口地址、最近同步时间 + **「检测连接」** 实时状态徽章。
    2. **AI 模型服务**：当前模型名称、连通状态 + **「配置模型」**（不再显示过时的“文本预算尚未核对，整理未启用”）。
    3. **外观与历史数据**：明暗外观分段切换、减少动态效果开关、低频 CSV/JSON 聊天记录导入入口。
  - Simplified `ModelConfigDialog`:
    - 顶部快捷预设按钮：`DeepSeek 官方`（自动填 `https://api.deepseek.com` + `deepseek-chat`）与 `自定义 OpenAI 兼容`。
    - 默认内置 `context_tokens = 64000`、`max_output_tokens = 4096`（收纳进可选“高级参数”折叠项），彻底删除“文本整理预算 / 供应商文档 HTTPS 地址勾选”区块，保存后即可一键「测试连接」。

- [ ] **Step 1: Refactor `SettingsPage.tsx` and `ModelConfigDialog.tsx`**
  - Remove `联系人管理` card, `每日整理（调度待接入）` card & `TimePicker` import, and `图片与文件（待接入）` row from `SettingsPage.tsx`.
  - Wire `GET /api/v2/source/status?account_id=...` on mount and on clicking「检测连接」in `SettingsPage.tsx`.
  - Add provider preset pills, fold token limits under `<details>` advanced disclosure with defaults `64000 / 4096`, and remove `confirmBudget` / `budgetReference` UI from `ModelConfigDialog.tsx`.

- [ ] **Step 2: Run full backend + frontend verification suite**

Run:
```bash
.venv/bin/pytest -q tests/test_paused_silence_and_schedule_order.py tests/test_v2_source_status.py tests/test_identity_management_and_reactivate.py tests/test_message_focus_navigation.py tests/test_zero_msg_pollution_cleanup_and_toggle.py
cd frontend && npx vitest run src/features/v2/workspaceState.test.ts && npm run build
```
Expected: All backend pytest suites PASS, Vitest PASS, `tsc -b && vite build` PASS with 0 errors.

- [ ] **Step 3: Commit**

```bash
git add frontend/src/features/settings/ frontend/src/app/App.tsx
git commit -m "feat(settings): remove obsolete v1 cards, add wx-cli live probe, and simplify model preset config"
```
