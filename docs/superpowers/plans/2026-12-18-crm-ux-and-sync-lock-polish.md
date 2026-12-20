# 半托头程CRM 合并交互、同步锁消除、侧边栏折叠、Tag 动画与跨天原文优化 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 修复合并公司下拉框排版崩坏、微信同步期间 SQLite 锁库无法修改非业务人员身份、「回到最新」未定位联系人本人/主沟通人最新消息、聊天抽屉不自动收起与跨天读消息不便问题，并新增左侧栏展开/收起与全站 Tag 切换动画。

**Architecture:** 后端通过拆分 `archive_metadata` 微批次事务、将 `derive_activity` 与 `assess_sync` 只读重算移出 `BEGIN IMMEDIATE` 写事务并补充退避重试消除同步期写锁；`read_calendar` 增量输出跨月 `active_days` 与主沟通人优先的 `latest_focus`。前端对齐并 Portal 化 `CompanySearchCombobox`，加固 `CompanyChatDrawer` 外点击与切 Tab 自动收起，重构 `MessageBrowser` / `MessageTimeline` 精准定位与跨天连续浏览，并在 `App.tsx` 与三大业务页落地可折叠侧边栏与 `motion/react` Tag 弹簧过渡。

**Tech Stack:** Python 3.12, FastAPI, SQLite WAL, React 18, TypeScript, motion/react, Vitest, Pytest, Playwright Chromium.

**Spec:** `docs/superpowers/specs/2026-12-18-crm-ux-and-sync-lock-polish-design.md`

## Global Constraints

- 保持现有 Schema 41 数据库结构向后兼容（无需破坏性表迁移），不触碰用户本地 `.venv`、`node_modules`、`.local` 与 `archive.sqlite3`。
- 保持 `read_timeline(..., date_latest=True)` 与 `read_calendar` 原有返回字段 100% 兼容，新增 `active_days` 与 `latest_focus` 为纯增量字段。
- 所有动画必须自动遵循 `App.tsx` 顶层 `<MotionConfig reducedMotion=... skipAnimations=...>` 与 `prefers-reduced-motion`。
- 聊天抽屉外部点击收起必须排除 `.crm-calendar-popover`、`.select-menu`、`.lightbox-backdrop`、`[role="dialog"]` 与 `[data-chat-drawer-trigger]`，严禁误关日历选年/选月或大图预览。

## Review Focus

1. **同步写入与人工改身份并发冲突**：多线程模拟 `archive_metadata`（数千群成员）与 `refresh_activity` 持续运行时，并发调用 `POST /api/v2/contacts/roles` 修改 `unknown`（非业务人员）身份不得抛出 `sqlite3.OperationalError: database is locked`。
2. **多人公司「回到最新」主沟通人优先级**：当公司主沟通人在 12-16 发言、同公司次要成员或群内货代在 12-18 发言时，`latest_focus` 必须指向主沟通人的最新发言（若主沟通人从未发言才兜底次要成员或私聊消息）。
3. **合并公司弹窗浮层定位与键盘操作**：`CompanySearchCombobox` 使用 Portal 渲染 `.bento-combo-menu` 时，点击候选词不得触发外层 Modal 关闭，且 `Escape` 仅先收起候选下拉框而不直接关掉整个合并弹窗。
4. **抽屉外点击与浮层互不干扰**：在聊天抽屉打开状态下打开就近日历浮层并切换年份下拉框（`.select-menu`），抽屉不得被外部点击监听器误关；点击左侧主导航切换 Tab 或点击主工作区空白处则必须立即收起抽屉。
5. **侧边栏收起态可访问性与记忆持久化**：收起侧边栏刷新页面后保持收起态，4 个导航按钮仍具备明确的 `aria-label` 与 `title`，所有既有 `getByRole("button", { name: "公司档案" })` 测试与键盘导航完全可用。

---

### Task 1: 同步阶段 SQLite 写锁拆分重试 & 消息日历 `latest_focus` / `active_days` (Backend TDD)

**Files:**
- Modify: `src/wechat_agent/storage/db.py`
- Modify: `src/wechat_agent/source/repository.py`
- Modify: `src/wechat_agent/v2/company_links.py`
- Modify: `src/wechat_agent/contacts/activity.py`
- Modify: `src/wechat_agent/operations/worker.py`
- Modify: `src/wechat_agent/messages/calendar.py`
- Test: `tests/test_sync_lock_and_latest_focus.py`

**Interfaces:**
- Produces:
  - `GET /api/contacts/{contact_id}/message-calendar` -> adds `active_days: list[str]` and `latest_focus: {"day": str, "message_id": str} | None`
  - Non-blocking micro-batched `archive_metadata` & read-outside-write-tx `refresh_activity` / `_complete_source`

- [ ] **Step 1: Write failing backend tests in `tests/test_sync_lock_and_latest_focus.py`**
  1. `test_role_update_on_unknown_contact_succeeds_concurrently_during_heavy_sync_metadata_and_activity_refresh`: spawn a background thread running `archive_metadata` (with 400 contacts & 80 groups × 40 members) + `refresh_activity` while concurrently firing `POST /api/v2/contacts/roles` updating `unknown` contacts to `merchant` / `provider` / `unknown` (locked) on a tight `busy_timeout`; assert zero 500 / `database is locked` errors.
  2. `test_read_calendar_returns_active_days_and_primary_contact_latest_focus`: seed a company with `primary_contact_id='c_primary'` (spoke on `2026-12-15` msg `m_pri_latest`, while secondary member `c_sec` and provider `c_prov` spoke on `2026-12-18` in the same group), plus earlier speech on `2026-11-28`; assert `read_calendar` for `company:<id>` returns `active_days == ['2026-11-28', '2026-12-15', '2026-12-18']` and `latest_focus == {'day': '2026-12-15', 'message_id': 'm_pri_latest'}`; and for single contact `'c_sec'` returns `latest_focus == {'day': '2026-12-18', 'message_id': 'm_sec_latest'}`.

- [ ] **Step 2: Run Pytest to verify RED**
  Run: `PYTHONPATH=src pytest tests/test_sync_lock_and_latest_focus.py -q`
  Expected: FAIL (`active_days` / `latest_focus` missing and/or lock contention).

- [ ] **Step 3: Implement backend sync-lock splitting & `latest_focus` / `active_days`**
  - Raise `busy_timeout` to `30000` (`timeout=30`) in `storage/db.py`.
  - Add 8-step transient `locked`/`busy` retry backoff in `source/repository.py:transaction` and `v2/company_links.py:atomic_transaction`.
  - Refactor `source/repository.py:archive_metadata` into micro-transactions (`contacts` batch + chunks of 25 `conversations` using `executemany` + `finish_metadata`) when `not conn.in_transaction`.
  - Refactor `contacts/activity.py:refresh_activity` and `operations/worker.py` (`run_next` line 240 & `_complete_source` line 129) so `derive_activity`, `decisions`, and `assess_sync` execute outside `BEGIN IMMEDIATE`, locking only for the final fast DML writes (and skipping `contact_activity` rewrite when `generation` is unchanged).
  - Enhance `messages/calendar.py:read_calendar` to compute `active_days` (up to latest 240 distinct Beijing days ascending) and `latest_focus` (prioritizing `companies.primary_contact_id` for `company:<id>`, then `cids`, then `private` chat fallback).

- [ ] **Step 4: Run Pytest suite to verify GREEN**
  Run: `PYTHONPATH=src pytest tests/test_sync_lock_and_latest_focus.py tests/test_message_calendar.py tests/test_speech_navigation.py -q`
  Expected: PASS.

- [ ] **Step 5: Commit Task 1**

---

### Task 2: 合并公司下拉框修复、左侧可折叠侧边栏与全站 Tag 切换动画 (Frontend TDD)

**Files:**
- Modify: `frontend/src/features/v2/CompanySearchCombobox.tsx`
- Modify: `frontend/src/app/App.tsx`
- Modify: `frontend/src/features/v2/WorkspaceOverviewPage.tsx`
- Modify: `frontend/src/features/v2/CompanyArchivePage.tsx`
- Modify: `frontend/src/features/v2/CompanyBentoRoom.tsx`
- Modify: `frontend/src/styles/v2.css`
- Test: `frontend/src/features/v2/WorkspaceOverviewPage.test.tsx`
- Test: `frontend/src/app/AppBrand.test.tsx`

**Interfaces:**
- Produces:
  - Fixed `CompanySearchCombobox` using `.bento-combo-input`, Portal `.bento-combo-menu`, `.bento-combo-opt`, `.bento-combo-opt-title`, with `Escape` isolation and outside `mousedown` handling across Portal.
  - Collapsible `.app-shell.is-sidebar-collapsed` (`localStorage["eu-desk-sidebar-collapsed"]`) with `收起侧边栏` / `展开侧边栏` button.
  - `motion/react` `layoutId` spring indicators on `WorkspaceOverviewPage`, `CompanyArchivePage`, and `CompanyBentoRoom` tabs.

- [ ] **Step 1: Write failing Vitest assertions in `WorkspaceOverviewPage.test.tsx` and `AppBrand.test.tsx`**
  - Assert `CompanySearchCombobox` input carries `.bento-combo-input`, opening options renders `.bento-combo-menu` in `document.body` Portal with `.bento-combo-opt` vertical option items, and pressing `Escape` closes `.bento-combo-menu`.
  - Assert `App` renders `收起侧边栏` button, clicking it adds `.is-sidebar-collapsed` on `.app-shell`, persists `"1"` to `localStorage["eu-desk-sidebar-collapsed"]`, keeps all 4 nav buttons accessible by `aria-label`, and clicking `展开侧边栏` restores expanded state.

- [ ] **Step 2: Run Vitest to verify RED**
  Run: `PATH=/home/spark/.local/node24/bin:$PATH npm --prefix frontend run test:unit -- --run src/features/v2/WorkspaceOverviewPage.test.tsx src/app/AppBrand.test.tsx`
  Expected: FAIL.

- [ ] **Step 3: Implement Combobox fix, Collapsible Sidebar & Animated Tag/Tab Transitions**
  - Update `CompanySearchCombobox.tsx` + `v2.css` with aligned `.bento-combo-*` classes and `createPortal` anchored floating menu (`z-index: 160`).
  - Update `App.tsx` + `v2.css` with `sidebarCollapsed` state (`eu-desk-sidebar-collapsed`), toggle button (`PanelLeftClose` / `PanelLeftOpen`), `68px` collapsed icon rail, and compact status dot / single-icon theme toggle when collapsed.
  - Add `motion.span` `layoutId` spring tab indicators and subtle content entry transitions to `WorkspaceOverviewPage.tsx`, `CompanyArchivePage.tsx`, and `CompanyBentoRoom.tsx`.

- [ ] **Step 4: Run Vitest to verify GREEN**
  Run: `PATH=/home/spark/.local/node24/bin:$PATH npm --prefix frontend run test:unit -- --run src/features/v2/WorkspaceOverviewPage.test.tsx src/app/AppBrand.test.tsx`
  Expected: PASS.

- [ ] **Step 5: Commit Task 2**

---

### Task 3: 聊天抽屉自动收起、「回到最新」精准定位联系人/主沟通人消息与醒目跨天浏览 (Frontend TDD)

**Files:**
- Modify: `frontend/src/api/types.ts`
- Modify: `frontend/src/app/App.tsx`
- Modify: `frontend/src/features/v2/CompanyBentoRoom.tsx`
- Modify: `frontend/src/features/v2/WorkspaceOverviewPage.tsx`
- Modify: `frontend/src/features/v2/CompanyChatDrawer.tsx`
- Modify: `frontend/src/features/messages/MessageCalendar.tsx`
- Modify: `frontend/src/features/messages/MessageBrowser.tsx`
- Modify: `frontend/src/features/messages/MessageTimeline.tsx`
- Modify: `frontend/src/styles/v2.css`
- Modify: `docs/INTERACTION_DESIGN.md`
- Modify: `docs/USER_GUIDE.md`
- Test: `frontend/src/features/messages/MessageBrowser.modal.test.tsx`
- Test: `frontend/src/app/AppBrand.test.tsx`

**Interfaces:**
- Consumes: `active_days?: string[]` and `latest_focus?: { day: string; message_id: string } | null` on `CalendarData` (`MessageCalendar.tsx`).
- Produces:
  - Auto-closing `CompanyChatDrawer` on outside `pointerdown`, main sidebar tab change, `onBack`, and `CompanyBentoRoom` sub-tab switch.
  - Contact/primary-contact-targeted `回到最新` (`focus_id = latest_focus.message_id`) + centered scroll on `data.speech.current_id`.
  - Prominent date bar (`上一活跃日` / `下一活跃日`, active-day quick pills, `跨天连续` seamless multi-day stream toggle) and sticky high-contrast `.timeline-day` date banners.

- [ ] **Step 1: Write failing Vitest tests in `MessageBrowser.modal.test.tsx` and `AppBrand.test.tsx`**
  - Assert `MessageBrowser` uses `latest_focus` (`{ day: "2026-12-10", message_id: "m_primary_last" }`) on initial load and when clicking `回到最新` (requesting `focus_id=m_primary_last` on `2026-12-10` even when another day `2026-12-14` exists), renders `上一活跃日` / `下一活跃日` + `跨天连续` toggle + active-day quick pills, and switches to `day`-free cross-day mode when `跨天连续` is clicked.
  - Assert `CompanyChatDrawer` closes on outside `pointerdown` (while staying open when clicking inside `.crm-calendar-popover` or `.select-menu`) and closes automatically when switching main navigation tabs in `App`.

- [ ] **Step 2: Run Vitest to verify RED**
  Run: `PATH=/home/spark/.local/node24/bin:$PATH npm --prefix frontend run test:unit -- --run src/features/messages/MessageBrowser.modal.test.tsx src/app/AppBrand.test.tsx`
  Expected: FAIL.

- [ ] **Step 3: Implement Drawer Auto-Close, `latest_focus` `回到最新`, and Cross-Day Date UX**
  - Add `data-chat-drawer-trigger="true"` to chat drawer open buttons (`CompanyBentoRoom`, `WorkspaceOverviewPage`); implement outside `pointerdown` dismissal in `CompanyChatDrawer.tsx` and tab-switch / `onBack` / sub-tab auto-close in `App.tsx` & `CompanyBentoRoom.tsx`.
  - Update `MessageCalendar.tsx` (`CalendarData`), `MessageBrowser.tsx`, `MessageTimeline.tsx`, and `v2.css` for `latest_focus`-driven `回到最新`, `上一活跃日` / `下一活跃日`, recent active-day quick pills, `跨天连续` mode (`day={continuous ? undefined : day}`), and sticky pill `.timeline-day` weekday banners.
  - Sync `docs/INTERACTION_DESIGN.md` and `docs/USER_GUIDE.md`.

- [ ] **Step 4: Run full Vitest + Pytest + Vite build to verify GREEN**
  Run: `PATH=/home/spark/.local/node24/bin:$PATH npm --prefix frontend run test:unit -- --run && PYTHONPATH=src pytest -q && PATH=/home/spark/.local/node24/bin:$PATH npm --prefix frontend run build`
  Expected: 100% PASS and zero build errors.

- [ ] **Step 5: Commit Task 3**
