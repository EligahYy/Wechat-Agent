# 半托头程CRM（Temu 标识）与独立「公司档案」清爽架构 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 将全局品牌升级为「半托头程CRM」与 Temu 橙色标识，并将左侧主导航拆分为 `跟进待办 / 公司档案 / 联系人身份 / 设置` 四项，用规整 CRM 数据表与紧凑抬头双页签详情彻底消除多卡片杂乱感。

**Architecture:** 前端将原混装组件拆分为专注待办清零的 `WorkspaceOverviewPage`（仅请求 `/api/v2/todos/feed`）与专注客户资产检索的 `CompanyArchivePage`（规整对齐表格 + 防复活批量删除）；重构 `CompanyBentoRoom` 为单面板「紧凑抬头 + `备货与待办` / `店铺与沟通人` 双页签 + 弹窗表单」；同步更新侧边栏、Favicon、HTML Title、FastAPI Title 与项目文档。

**Tech Stack:** React 19, TypeScript 5.8, Lucide Icons, Vitest + Testing Library, FastAPI, SQLite Schema 39.

**Spec:** `docs/superpowers/specs/2026-12-15-temu-brand-and-clean-company-tab-design.md`

## Global Constraints

- 应用名称统一为 `半托头程CRM`，图标标识 `data-brand-mark="TEMU"`，主色 `#FB7701`。
- 版本号保持 `1.0.1`，数据库版本保持 `SCHEMA_VERSION = 39`（零破坏性迁移）。
- 所有公司选择器继续使用可搜索 `CompanySearchCombobox`，禁止长列表原生 `<select>`。
- 新增备货、添加/编辑店铺、关联微信沟通人全部收进按钮弹窗，禁止在页面常驻堆叠多张表单卡片。

## Review Focus

1. 从 `跟进待办` 点击公司名跳入 `公司档案` 详情页后，点击左上角返回按钮应精准退回 `跟进待办`，而从 `公司档案` 列表点入时应退回 `公司档案` 列表。
2. `CompanyArchivePage` 表格在搜索或切换阶段筛选后执行「批量删除」，必须仅删除当前可见且勾选的行（防止隐藏勾选行被误删）。
3. `CompanyBentoRoom` 切换至弹窗编辑店铺与新增备货后，编辑备货报价备注且未填 `EU-FH` 单号时仍必须保持 `status === "intent"`，点备货 `[原文]` 仍跳往 `evidence_snippet.day`。
4. 切换详情页签（`备货与待办` <-> `店铺与沟通人`）或通过顶栏 `上一家 / 下一家` 切换公司时，已打开的弹窗状态应重置，右侧打开的 `CompanyChatDrawer` 应同步跟随当前公司。
5. `docs/USER_GUIDE.md` 与全套 `docs/*.md` 更新为 `半托头程CRM` 与四项导航后，`tests/test_deploy_scripts_and_docs.py` 所有版本、链接与 Schema 39 断言必须 100% 通过。

### Task 1: Temu 品牌重塑、4 项主导航拆分与独立 `CompanyArchivePage` 清爽数据表

**Files:**
- Create: `frontend/src/features/v2/CompanyArchivePage.tsx`
- Create: `frontend/src/features/v2/CompanyArchivePage.test.tsx`
- Modify: `frontend/public/favicon.svg`
- Modify: `frontend/index.html`
- Modify: `frontend/src/app/App.tsx`
- Modify: `frontend/src/app/AppBrand.test.tsx`
- Modify: `frontend/src/features/v2/WorkspaceOverviewPage.tsx`
- Modify: `frontend/src/features/v2/WorkspaceOverviewPage.test.tsx`
- Modify: `frontend/src/features/settings/SettingsPage.tsx`
- Modify: `src/wechat_agent/api/app.py`

**Interfaces:**
- Produces:
  - `CompanyArchivePage({ settings, revision, onOpenCompany, autoSyncControl, notify })` rendering aligned `<table className="crm-archive-table">`
  - Simplified `WorkspaceOverviewPage({ settings, revision, onOpenCompany, onPreviewEvidence, autoSyncControl, notify })` dedicated purely to `跟进待办`
  - 4-tab `App.tsx` navigation: `todos` (`跟进待办`), `companies` (`公司档案`), `contacts` (`联系人身份`), `settings` (`设置`) + Temu `#FB7701` SVG mark (`data-brand-mark="TEMU"`)

- [ ] **Step 1: Write failing tests in `AppBrand.test.tsx`, `CompanyArchivePage.test.tsx`, and update `WorkspaceOverviewPage.test.tsx`**
- [ ] **Step 2: Run Vitest on those 3 test files to verify RED failure**
- [ ] **Step 3: Implement `favicon.svg`, `index.html`, `CompanyArchivePage.tsx`, streamlined `WorkspaceOverviewPage.tsx`, `App.tsx`, `SettingsPage.tsx`, and `api/app.py`**
- [ ] **Step 4: Run Vitest + Pytest to verify GREEN**
- [ ] **Step 5: Commit Task 1**

### Task 2: 单家公司详情页去卡片堆叠重构（紧凑抬头 + 双分区页签 + 弹窗表单）与文档/视觉验收

**Files:**
- Modify: `frontend/src/features/v2/CompanyBentoRoom.tsx`
- Modify: `frontend/src/features/v2/CompanyBentoRoom.test.tsx`
- Modify: `frontend/src/features/v2/V2IdentityDirectoryPage.tsx`
- Modify: `frontend/src/styles/v2.css`
- Modify: `README.md`, `docs/PRODUCT_DESIGN.md`, `docs/INTERACTION_DESIGN.md`, `docs/USER_GUIDE.md`

**Interfaces:**
- Consumes: `App.tsx` `backLabel` prop (`onBack`, `backLabel?: string`) passed into `CompanyBentoRoom`
- Produces: Clean header + 2-tab (`备货与待办` / `店铺与沟通人`) + modal-based shop/shipment/contact forms in `CompanyBentoRoom.tsx`, crisp table/header CSS in `v2.css`, and aligned docs

- [ ] **Step 1: Update `CompanyBentoRoom.test.tsx` to assert compact header, 2 section tabs (`备货与待办` / `店铺与沟通人`), modal-based `+ 新增备货` & `+ 添加店铺` & `关联微信`, intent status preservation, and `evidence_snippet.day` jump**
- [ ] **Step 2: Run Vitest on `CompanyBentoRoom.test.tsx` to verify RED failure**
- [ ] **Step 3: Implement refactored `CompanyBentoRoom.tsx`, `v2.css` table & compact-header styles, `V2IdentityDirectoryPage.tsx` copy (`在公司档案跟进`), and docs updates**
- [ ] **Step 4: Run full Vitest suite, full Pytest suite, `tsc -b && vite build`, and live Chromium `1440x900` visual inspection**
- [ ] **Step 5: Commit Task 2, run fresh Whole-Branch Code Review subagent, export & verify `30a96fd..HEAD` patch**
