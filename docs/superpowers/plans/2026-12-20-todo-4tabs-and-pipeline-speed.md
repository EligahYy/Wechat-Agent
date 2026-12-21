# 跟进待办四分法重构、移除「已排期」与后台整理提速 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 将跟进待办页签重构为「待响应 / 报价攻坚 / 核单与老客 / 破冰与触达 / 全部」四分法、移除反直觉的「已排期」隐藏开关（未来待办原位沉底展示），并通过 4 并发无锁 LLM 请求、实时剩余倒数、L1 私聊免标脏过滤及失败退避解决右上角长期停留「正在整理待办…」的问题。

**Architecture:** 后端在 `list_todos_feed` 中将 `include_scheduled` 默认改为 `True`，按 `(todo.kind, is_future, company.stage)` 联合判定 `immediate | quoting | verify | planned` 四桶并统一按「今日/逾期在前、未来排期沉底 + 高阶段优先」排序；`rolling_engine.py` 与 `auto_pipeline.py` 将 L1 与 Business Agent 网络请求改造为 `asyncio.Semaphore(4)` 有界并发（SQLite 短读写事务独立串行），实时回调 `_remaining_cards` 并加入 L1 私聊纯噪音免入队与 `ModelCallError` 15 分钟内存冷却退避。前端 `WorkspaceOverviewPage.tsx` 升级为 5 个平级页签并移除 `已排期` 按钮与冗余标签。

**Tech Stack:** Python 3.11+, FastAPI, SQLite WAL (`PRAGMA busy_timeout = 15000`), React 18, TypeScript, Vitest, Pytest.

**Spec:** `docs/superpowers/specs/2026-12-20-todo-4tabs-and-pipeline-speed-design.md`

## Global Constraints

- `SCHEMA_VERSION` 保持 `42` 不变，零破坏性数据库变更，100% 兼容现有 `archive.sqlite3`。
- `PRAGMA busy_timeout` 保持 `<= 15000`（当前 `15000`），严禁在 `await llm_caller(...)` 期间持有 SQLite 连接或事务锁。
- `frontend/src/features/v2/` 下严禁引入原生 `<select>` 标签。
- 点击「价卡更新推进」批量生成的 `campaign` 待办必须严格留在 `planned`（`破冰与触达`），绝不污染 `报价攻坚` 或 `核单与老客`。

## Review Focus

1. **高阶段客户挂着历史 `icebreak` 待办**：`stage IN ('需求沟通', '报价促单')` 的公司若存在旧 `kind='icebreak'` 待办，必须归入 `quoting`（`报价攻坚`）；若 `stage == '已下单'` 则归入 `verify`（`核单与老客`），绝不滞留在 `破冰与触达`。
2. **`待响应` 待办被人工点「明天 / 下周」顺延**：`kind IN ('reply_inquiry', 'chase_provider')` 且 `due_date > today` 时移出 `immediate`（让今日待响应可清零），按公司阶段归入 `verify`（`已下单`）或 `quoting`（其余阶段）并沉在今日待办下方。
3. **当日普通 `manual` 人工待办不挤占 `待响应`**：`kind == 'manual'` 且 `due_date <= today` 时，若 `stage == '已下单'` 归入 `verify`，否则归入 `quoting`，不再混入 `immediate`。
4. **从公司详情点「返回跟进待办」的页签记忆兼容**：用户在 `报价攻坚` 或 `核单与老客` 点进某公司详情再返回，必须保留原选中页签、搜索词与滚动锚点（旧会话遗留 `"deal"` 自动平滑映射为 `"quoting"`）。
5. **单家公司 `ModelCallError` 不卡死后台队列且倒数归零**：并发执行中某家公司抛 `ModelCallError` 时，其余公司正常落库，失败公司进入 15 分钟冷却并清理 `pending_agent_trigger`，且 `_remaining_cards` 实时递减并在结束后归 `0`。

---

### Task 1: 后端四分法分桶、默认展示未来排期沉底排序与后台 4 并发提速/倒数/退避

**Files:**
- Modify: `src/wechat_agent/v2/companies_service.py`
- Modify: `src/wechat_agent/api/v2_companies.py`
- Modify: `src/wechat_agent/v2/rolling_engine.py`
- Modify: `src/wechat_agent/v2/auto_pipeline.py`
- Test: `tests/test_schema42_lifecycle_and_campaigns.py`
- Test: `tests/test_schema41_lock_cargo_and_tabs.py`
- Test: `tests/test_business_agent_v42.py`

**Interfaces:**
- Produces:
  - `list_todos_feed(conn: sqlite3.Connection, account_id: str, *, include_scheduled: bool = True) -> dict[str, Any]`（`GET /api/v2/todos/feed` 的 `include_scheduled` Query 默认改为 `True`）
  - `run_company_rolling_pipeline_short_conn(..., max_concurrency: int = 4, on_progress: Callable[[str, int], None] | None = None) -> dict[str, Any]`
  - `reset_agent_failure_cooldowns() -> None`（供测试清理内存退避表）

- [ ] **Step 1: 编写失败测试覆盖四分法分桶、未来排期默认沉底排序、L1 私聊免标脏、4 并发进度倒数与 `ModelCallError` 退避**

在 `tests/test_schema42_lifecycle_and_campaigns.py` 与 `tests/test_business_agent_v42.py` 新增测试断言：
1) `stage='报价促单'` + `kind='icebreak'` 归入 `quoting`；`stage='已下单'` + `kind='follow_quote'/'manual'/'icebreak'` 归入 `verify`；`kind='manual'` + `due_date=today` 归入 `quoting`（非 `immediate`）；`kind='reply_inquiry'` + `due_date > today` 移出 `immediate` 沉入 `quoting`/`verify` 底部；`kind='campaign'` 即使 `stage='报价促单'` 仍留在 `planned` 且排在 `stage='新建联'` 的 `campaign` 之前；默认 `list_todos_feed(conn, "acc1")` 直接包含未来排期待办且排在今日/逾期待办之后。
2) L1 已绑定公司的私聊若新增消息仅含 `[表情]` 或时间戳 `<= last_analyzed_at`，推进 `conversation_watermarks` 但不把公司塞入 `dirty_company_ids`。
3) `run_company_rolling_pipeline_short_conn` 支持 4 并发执行（4 家各 sleep 0.08s 总耗时 `< 0.22s`），通过 `on_progress` 依次上报递减的 `remaining`；单家抛 `ModelCallError` 后清理 `pending_agent_trigger` 并在冷却期内被 `select_prioritized_agent_queue` 跳过。

- [ ] **Step 2: 运行后端新增测试确认 RED 失败**

Run: `PYTHONPATH=src pytest tests/test_schema42_lifecycle_and_campaigns.py tests/test_business_agent_v42.py -q`
Expected: FAIL on new 4-bucket routing, default `include_scheduled=True`, `on_progress`, and failure cooldown assertions.

- [ ] **Step 3: 实现 `list_todos_feed` 四分法与默认排期沉底，以及 `rolling_engine.py` / `auto_pipeline.py` 4 并发、进度回调、L1 免标脏和失败退避**

1) 在 `companies_service.py` 与 `api/v2_companies.py` 将 `include_scheduled` 默认设为 `True`；按 Spec §4.1 & §4.2 实现 `(kind, is_scheduled, stage)` 四桶判定与 `(is_scheduled, bucket_rank, stage_rank, due_or_today, kind_rank)` 排序。
2) 在 `rolling_engine.py` 实现：
   - L1 已绑定私聊快速通道检查实质消息且 `newest_ts > last_analyzed_at` 才入 `dirty_company_ids`；
   - L1 待调 LLM 的会话分阶段处理（短读收集 payload -> `asyncio.Semaphore(max_concurrency)` 并发调用 `llm_caller` -> 逐会话短写事务落库）；
   - Business Agent 队列通过 `asyncio.Semaphore(max_concurrency)` 并发调用 `run_company_business_agent`，每完成 1 家触发 `on_progress("refresh_cards", remaining)`；
   - `_AGENT_FAILURE_COOLDOWN: dict[tuple[str, str], float]`（15 分钟冷却），`ModelCallError` 时写入冷却时间并清空该公司的 `pending_agent_trigger`，`select_prioritized_agent_queue` 自动跳过冷却未到期的公司。
3) 在 `auto_pipeline.py` 的 `run_cycle` 与 `run_pending_agent_only` 中接入 `on_progress` 实时更新 `self._phase` 与 `self._remaining_cards`，并使 `run_pending_agent_only` 同样使用 `asyncio.Semaphore(4)` 并发与实时倒数。同步更新 `tests/test_schema41_lock_cargo_and_tabs.py` 与 `tests/test_schema42_lifecycle_and_campaigns.py` 中旧 `include_scheduled=False` 默认行为的预期。

- [ ] **Step 4: 运行全量后端测试确认 GREEN**

Run: `PYTHONPATH=src pytest -q`
Expected: All backend tests PASS with 0 failures.

- [ ] **Step 5: 提交 Task 1**

```bash
git add src/wechat_agent/v2/companies_service.py src/wechat_agent/api/v2_companies.py src/wechat_agent/v2/rolling_engine.py src/wechat_agent/v2/auto_pipeline.py tests/test_schema42_lifecycle_and_campaigns.py tests/test_schema41_lock_cargo_and_tabs.py tests/test_business_agent_v42.py
git commit -m "feat(todos-pipeline-v42.3): implement 4-bucket stage-aware todo routing, show future todos inline & parallelize pipeline with progress/backoff"
```

---

### Task 2: 前端五页签（`待响应 / 报价攻坚 / 核单与老客 / 破冰与触达 / 全部`）重构与移除「已排期」开关

**Files:**
- Modify: `frontend/src/features/v2/WorkspaceOverviewPage.tsx`
- Modify: `frontend/src/styles/v2.css`
- Test: `frontend/src/features/v2/WorkspaceOverviewPage.test.tsx`
- Test: `frontend/src/app/AppBrand.test.tsx`

**Interfaces:**
- Consumes: `GET /api/v2/todos/feed` 返回的全量 `items`（含 `bucket: "immediate" | "quoting" | "verify" | "planned"` 与 `counts`）。
- Produces: `TodoScenarioTab = "immediate" | "quoting" | "verify" | "icebreak" | "all"`（若收到旧缓存 `"deal"` 自动归一为 `"quoting"`）。

- [ ] **Step 1: 编写失败前端测试验证 5 个新页签、移除「已排期」开关、未来待办原位沉底展示与返回页签记忆**

更新并扩展 `frontend/src/features/v2/WorkspaceOverviewPage.test.tsx` 与 `frontend/src/app/AppBrand.test.tsx`：
1) 断言渲染 5 个 `role="tab"`：`待响应`、`报价攻坚`、`核单与老客`、`破冰与触达`、`全部`；页面上不存在 `已排期` 切换按钮（`queryByRole("button", { name: /已排期/ }) === null`）且请求 `/api/v2/todos/feed` 不再隐藏未来待办。
2) 断言 `bucket="quoting"` 仅在 `报价攻坚` 与 `全部` 出现，`bucket="verify"` 仅在 `核单与老客` 与 `全部` 出现，未来日期卡片直接展示 `due_date` 且不带冗余 `已排期` 蓝紫胶囊。
3) 断言从 `报价攻坚` 或 `核单与老客` 点进公司详情再点击「返回跟进待办」，严格保持原页签选中状态、搜索词与滚动位置。

- [ ] **Step 2: 运行前端单测确认 RED 失败**

Run: `PATH=/home/spark/.local/node24/bin:$PATH npm --prefix frontend run test:unit -- --run`
Expected: FAIL on missing `待响应 / 报价攻坚 / 核单与老客 / 破冰与触达` tabs and unexpected `已排期` button.

- [ ] **Step 3: 实现 `WorkspaceOverviewPage.tsx` 五页签 UI 与状态清理**

1) 将 `TodoScenarioTab` 升级为 `"immediate" | "quoting" | "verify" | "icebreak" | "all"`（提供 `normalizeTodoTab` 兼容旧 `"deal"` -> `"quoting"`）；
2) 更新 `TAB_META`（`待响应`、`报价攻坚`、`核单与老客`、`破冰与触达`、`全部`）、`matchesTab`、`tabCounts` 及默认着陆优先级（`immediate > verify > quoting > icebreak`）；
3) 移除 `includeScheduled` / `cachedIncludeScheduled` 状态、`已排期` 按钮与卡片上的 `已排期` 胶囊，为未来日期芯片添加柔和区分样式（`.crm-todo-due.is-future`），保持卡片干净紧凑。

- [ ] **Step 4: 运行全量前端单测与生产构建确认 GREEN**

Run: `PATH=/home/spark/.local/node24/bin:$PATH npm --prefix frontend run test:unit -- --run && PATH=/home/spark/.local/node24/bin:$PATH npm --prefix frontend run build`
Expected: All Vitest suites PASS and Vite production build exits 0.

- [ ] **Step 5: 提交 Task 2**

```bash
git add frontend/src/features/v2/WorkspaceOverviewPage.tsx frontend/src/styles/v2.css frontend/src/features/v2/WorkspaceOverviewPage.test.tsx frontend/src/app/AppBrand.test.tsx
git commit -m "feat(ui-v42.3): replace 3-tab + scheduled toggle with 4 business todo tabs (待响应/报价攻坚/核单与老客/破冰与触达) + 全部"
```
