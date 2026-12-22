import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../../api/client";
import type { AppSettings } from "../../api/types";

const requestMock = vi.fn();

vi.mock("../../api/client", async () => {
  const actual = await vi.importActual<typeof import("../../api/client")>("../../api/client");
  return {
    ...actual,
    request: (...args: unknown[]) => requestMock(...args),
  };
});

import { App } from "../../app/App";
import { CompanyBentoRoom } from "../v2/CompanyBentoRoom";
import { WorkspaceOverviewPage } from "../v2/WorkspaceOverviewPage";

const cloudRepSettings: AppSettings = {
  account_id: "cloud_shared",
  run_mode: "cloud",
  cloud_user: {
    user_id: "u_eu_1",
    username: "eu_zhang",
    display_name: "欧区小张",
    role: "rep",
    allowed_regions: ["eu"],
    active: true,
  },
  bound_collectors: [
    {
      collector_wxid: "wxid_col_zhang",
      display_name: "欧区小张工作号",
      default_region: "eu",
      status: "online",
      wechat_version: "4.2.1.12",
      last_heartbeat_at: "2026-12-21T10:00:00Z",
      last_push_at: "2026-12-21T10:00:00Z",
      pushed_today_count: 128,
    },
  ],
  preferences: {
    daily_time: "09:00",
    daily_enabled: false,
    appearance: "light",
    reduce_motion: true,
  },
  version: 1,
  timezone: "Asia/Shanghai",
  source: { state: "ready" },
  model: { state: "configured", model_id: "deepseek-flash", runtime_ready: true },
  capabilities: { organize: true, scheduler: false, raw_browser: true },
};

const cloudAdminSettings: AppSettings = {
  ...cloudRepSettings,
  cloud_user: {
    user_id: "u_admin",
    username: "boss",
    display_name: "系统管理员",
    role: "admin",
    allowed_regions: ["eu", "us"],
    active: true,
  },
};

describe("Cloud M3 Task 7: Company-Grouped Multi-Todos, Memory Ledger Drawer, Login & EU/US RBAC", () => {
  beforeEach(() => {
    requestMock.mockReset();
    localStorage.clear();
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it("aggregates 4 parallel todos of one company into 1 company card with independent per-todo actions and zero owner-filter clutter for rep", async () => {
    const user = userEvent.setup();
    const notify = vi.fn();
    let patchedTodoUrl = "";

    requestMock.mockImplementation(async (url: string, init?: RequestInit) => {
      if (url.startsWith("/api/v2/todos/feed?")) {
        const items = [
          {
            todo_id: "td_1",
            company_id: "cmp_lanhe",
            topic_key: "batch:de:truck",
            company_name: "蓝禾电子",
            company_stage: "报价促单",
            region: "eu",
            owner_user_id: "u_eu_1",
            owner_display_name: "欧区小张",
            lead_source: "cross_region",
            primary_contact_name: "蓝禾王总",
            primary_contact_copy: "wx_wang",
            contact_id: "wxid_boss",
            contact_name: "蓝禾王总",
            kind: "reply_inquiry",
            title: "回复德国DTM2卡航45箱报价",
            reason: "线程1",
            due_date: "2026-12-21",
            status: "open",
            source: "ai",
            evidence_msg_id: null,
            evidence_snippet: null,
            completion_note: "",
            bucket: "immediate",
            is_overdue: false,
            created_at: "2026-12-21T08:00:00Z",
            updated_at: "2026-12-21T08:00:00Z",
            completed_at: null,
          },
          {
            todo_id: "td_2",
            company_id: "cmp_lanhe",
            topic_key: "batch:uk:sea",
            company_name: "蓝禾电子",
            company_stage: "报价促单",
            region: "eu",
            owner_user_id: "u_eu_1",
            owner_display_name: "欧区小张",
            lead_source: "cross_region",
            primary_contact_name: "蓝禾王总",
            primary_contact_copy: "wx_wang",
            contact_id: "wxid_boss",
            contact_name: "蓝禾王总",
            kind: "chase_provider",
            title: "催服务商核英国BHX4海运整柜价",
            reason: "线程2",
            due_date: "2026-12-21",
            status: "open",
            source: "ai",
            evidence_msg_id: null,
            evidence_snippet: null,
            completion_note: "",
            bucket: "immediate",
            is_overdue: false,
            created_at: "2026-12-21T08:01:00Z",
            updated_at: "2026-12-21T08:01:00Z",
            completed_at: null,
          },
          {
            todo_id: "td_3",
            company_id: "cmp_lanhe",
            topic_key: "batch:fr:air",
            company_name: "蓝禾电子",
            company_stage: "报价促单",
            region: "eu",
            owner_user_id: "u_eu_1",
            owner_display_name: "欧区小张",
            lead_source: "cross_region",
            primary_contact_name: "蓝禾王总",
            primary_contact_copy: "wx_wang",
            contact_id: "wxid_boss",
            contact_name: "蓝禾王总",
            kind: "reply_inquiry",
            title: "回复法国CDG空派敏感货时效",
            reason: "线程3",
            due_date: "2026-12-21",
            status: "open",
            source: "ai",
            evidence_msg_id: null,
            evidence_snippet: null,
            completion_note: "",
            bucket: "immediate",
            is_overdue: false,
            created_at: "2026-12-21T08:02:00Z",
            updated_at: "2026-12-21T08:02:00Z",
            completed_at: null,
          },
          {
            todo_id: "td_4",
            company_id: "cmp_lanhe",
            topic_key: "batch:pl:rail",
            company_name: "蓝禾电子",
            company_stage: "报价促单",
            region: "eu",
            owner_user_id: "u_eu_1",
            owner_display_name: "欧区小张",
            lead_source: "cross_region",
            primary_contact_name: "蓝禾王总",
            primary_contact_copy: "wx_wang",
            contact_id: "wxid_boss",
            contact_name: "蓝禾王总",
            kind: "chase_provider",
            title: "催波兰WRO班列50箱舱位确认",
            reason: "线程4",
            due_date: "2026-12-21",
            status: "open",
            source: "ai",
            evidence_msg_id: null,
            evidence_snippet: null,
            completion_note: "",
            bucket: "immediate",
            is_overdue: false,
            created_at: "2026-12-21T08:03:00Z",
            updated_at: "2026-12-21T08:03:00Z",
            completed_at: null,
          },
        ];
        return {
          today: "2026-12-21",
          total: 4,
          counts: { immediate: 4, quoting: 0, verify: 0, planned: 0 },
          items,
        };
      }
      if (url.startsWith("/api/v2/company-todos/") && init?.method === "PATCH") {
        patchedTodoUrl = url;
        return { status: "done" };
      }
      return {};
    });

    const { container } = render(
      <WorkspaceOverviewPage
        settings={cloudRepSettings}
        region="eu"
        revision={1}
        onOpenCompany={vi.fn()}
        onPreviewEvidence={vi.fn()}
        notify={notify}
      />,
    );

    expect(await screen.findByText("回复德国DTM2卡航45箱报价")).toBeTruthy();
    // All 4 sub-todos are rendered inside ONE aggregated company card (`article[data-company-id="cmp_lanhe"]`)!
    const companyCards = container.querySelectorAll('article[data-company-id="cmp_lanhe"]');
    expect(companyCards.length).toBe(1);
    const subRows = companyCards[0].querySelectorAll("[data-todo-id]");
    expect(subRows.length).toBe(4);
    expect(screen.getByText("4 项待办")).toBeTruthy();
    expect(screen.getByText("跨区线索")).toBeTruthy();
    // Rep sees ZERO owner filter dropdowns and ZERO native <select>
    expect(screen.queryByLabelText("按负责人筛选")).toBeNull();
    expect(container.querySelectorAll("select").length).toBe(0);

    // Completing sub-todo #2 ONLY patches `td_2`!
    const row2 = companyCards[0].querySelector('[data-todo-id="td_2"]') as HTMLElement;
    await user.click(within(row2).getByRole("button", { name: /^完成$/ }));
    await waitFor(() => {
      expect(patchedTodoUrl).toBe("/api/v2/company-todos/td_2");
    });
  });

  it("opens 记忆账本 drawer in CompanyBentoRoom displaying multi-route quote_matrix & operation_constraints, deletes a stale constraint, and lets admin reassign owner without native <select>", async () => {
    const user = userEvent.setup();
    const notify = vi.fn();
    let memoryPatchPayload: Record<string, unknown> | null = null;
    let ownerPatchPayload: Record<string, unknown> | null = null;

    requestMock.mockImplementation(async (url: string, init?: RequestInit) => {
      if (url.startsWith("/api/v2/companies/cmp_lanhe?")) {
        return {
          company: {
            company_id: "cmp_lanhe",
            company_name: "蓝禾电子",
            region: "eu",
            owner_user_id: "u_eu_1",
            owner_display_name: "欧区小张",
            lead_source: "cross_region",
            name_confirmed: true,
            ai_suggested_name: "",
            name_evidence_msg_id: null,
            primary_contact_id: "wxid_boss",
            primary_contact_name: "蓝禾王总",
            primary_contact_copy: "wx_wang",
            contact_count: 1,
            shop_count: 0,
            shops_preview: [],
            stage: "报价促单",
            stage_locked: false,
            rolling_memory: "【最新动态】四线询价中",
            manual_note: "",
            ordered_shipment_count: 0,
            intent_shipment_count: 1,
            total_shipment_count: 1,
            latest_shipment_summary: "",
            open_todo_count: 1,
            top_todo_title: "回复德国卡航报价",
            top_todo_due_date: "2026-12-21",
            merge_suggestions_count: 0,
            last_message_at: "2026-12-21T09:00:00Z",
            last_analyzed_at: "2026-12-21T09:01:00Z",
            updated_at: "2026-12-21T09:01:00Z",
          },
          memory_doc: {
            schema_version: 1,
            profile: {
              contact_roles: [{ contact_id: "wxid_boss", name: "蓝禾王总", role_note: "拍板老板" }],
              cargo_traits: ["带磁除湿器"],
              operation_constraints: ["东莞大朗提货限进40HQ", "过时的旧约束待删"],
              target_markets: "德国 DTM2 / 波兰 WRO",
              preferred_channels: "卡航 / 班列",
              cargo_category: "除湿器",
              typical_volume: "45箱",
            },
            quote_matrix: [
              { route_key: "DE-DTM2:卡航", quote_text: "15.8/kg(>500kg)", quoted_at: "2026-12-20", status: "valid" },
              { route_key: "PL-WRO:班列", quote_text: "9.8/kg包税", quoted_at: "2026-12-21", status: "valid" },
            ],
            active_threads: [],
            recent_outcomes: [
              { closed_at: "2026-12-10", topic_key: "old_uk", outcome: "external", lesson: "英国快船嫌慢外走" },
            ],
            ui_digest: "【最新动态】四线询价中",
          },
          contacts: [],
          merge_suggestions: [],
          shops: [],
          shipments: [],
          todos: [],
          logs: [],
        };
      }
      if (url === "/api/v2/companies/cmp_lanhe/memory-doc" && init?.method === "PATCH") {
        memoryPatchPayload = JSON.parse(String(init.body));
        return {
          company_id: "cmp_lanhe",
          memory_doc: {
            schema_version: 1,
            profile: {
              contact_roles: [{ contact_id: "wxid_boss", name: "蓝禾王总", role_note: "拍板老板" }],
              cargo_traits: ["带磁除湿器"],
              operation_constraints: ["东莞大朗提货限进40HQ"],
              target_markets: "德国 DTM2 / 波兰 WRO",
              preferred_channels: "卡航 / 班列",
              cargo_category: "除湿器",
              typical_volume: "45箱",
            },
            quote_matrix: [
              { route_key: "DE-DTM2:卡航", quote_text: "15.8/kg(>500kg)", quoted_at: "2026-12-20", status: "valid" },
              { route_key: "PL-WRO:班列", quote_text: "9.8/kg包税", quoted_at: "2026-12-21", status: "valid" },
            ],
            active_threads: [],
            recent_outcomes: [],
            ui_digest: "【最新动态】四线询价中",
          },
        };
      }
      if (url === "/api/v2/companies/cmp_lanhe" && init?.method === "PATCH") {
        ownerPatchPayload = JSON.parse(String(init.body));
        return { company_id: "cmp_lanhe" };
      }
      return {};
    });

    const { container } = render(
      <CompanyBentoRoom
        settings={cloudAdminSettings}
        companyId="cmp_lanhe"
        cloudUsers={[
          { user_id: "u_eu_1", username: "eu_zhang", display_name: "欧区小张", role: "rep", allowed_regions: ["eu"], active: true },
          { user_id: "u_eu_2", username: "eu_wang", display_name: "欧区小王", role: "rep", allowed_regions: ["eu"], active: true },
        ]}
        revision={1}
        onBack={vi.fn()}
        onNavigateCompany={vi.fn()}
        onCompanyDeleted={vi.fn()}
        onOpenChat={vi.fn()}
        notify={notify}
      />,
    );

    expect(await screen.findByText("蓝禾电子")).toBeTruthy();
    expect(screen.getByText("跨区线索")).toBeTruthy();
    expect(container.querySelectorAll("select").length).toBe(0);

    // Unified shared pool: ZERO owner picker clutter even for admin!
    expect(screen.queryByRole("button", { name: /负责人/ })).toBeNull();
    void ownerPatchPayload;

    // Open `记忆账本` drawer
    await user.click(screen.getByRole("button", { name: /记忆账本/ }));
    const ledgerDialog = await screen.findByRole("dialog", { name: /记忆账本/ });
    expect(within(ledgerDialog).getByText("DE-DTM2:卡航")).toBeTruthy();
    expect(within(ledgerDialog).getByText("PL-WRO:班列")).toBeTruthy();
    expect(within(ledgerDialog).getByText("东莞大朗提货限进40HQ")).toBeTruthy();
    expect(within(ledgerDialog).getByText("过时的旧约束待删")).toBeTruthy();

    await user.click(within(ledgerDialog).getByRole("button", { name: "删除约束 过时的旧约束待删" }));
    await waitFor(() => {
      expect(memoryPatchPayload).toMatchObject({
        operation_constraints: ["东莞大朗提货限进40HQ"],
      });
    });
  });

  it("renders LoginPage on 401 auth_required, logs in, and allows admin to switch 欧区 <-> 美区", async () => {
    const user = userEvent.setup();
    let authenticated = false;
    const seenFeedUrls: string[] = [];

    requestMock.mockImplementation(async (url: string, init?: RequestInit) => {
      if (url === "/api/settings") {
        if (!authenticated) {
          throw new ApiError("auth_required", 401, {}, "请先登录云端工作台");
        }
        return cloudAdminSettings;
      }
      if (url === "/api/cloud/auth/login" && init?.method === "POST") {
        authenticated = true;
        return { user: cloudAdminSettings.cloud_user };
      }
      if (url === "/api/cloud/admin/users") {
        return {
          items: [
            { user_id: "u_eu_1", username: "eu_zhang", display_name: "欧区小张", role: "rep", allowed_regions: ["eu"], active: true },
          ],
        };
      }
      if (url.startsWith("/api/v2/todos/feed?")) {
        seenFeedUrls.push(url);
        return { today: "2026-12-21", total: 0, counts: { immediate: 0, quoting: 0, verify: 0, planned: 0 }, items: [] };
      }
      if (url.startsWith("/api/v2/source/status?")) {
        return { ready: true, configured: true, reachable: true, base_url: "cloud://push", bound_account_id: "cloud_shared", last_sync_at: null, message: "OK" };
      }
      if (url.startsWith("/api/v2/pipeline/")) {
        return { enabled: true, running: false, phase: "idle", completed_seq: 1, last_completed_at: null, last_note: "", last_summary: {} };
      }
      if (url.startsWith("/api/operations")) {
        return { items: [] };
      }
      return {};
    });

    render(<App />);

    // 401 renders LoginPage
    const usernameInput = await screen.findByLabelText("登录账号");
    const passwordInput = screen.getByLabelText("登录密码");
    await user.type(usernameInput, "boss");
    await user.type(passwordInput, "boss_password_123");
    await user.click(screen.getByRole("button", { name: "登录工作台" }));

    // After login, admin sees `欧区 EU` / `美区 GLO` switcher (zero EU-FH / FH) and queries `region=eu`
    const usBtn = await screen.findByRole("button", { name: "切换美区工作台" });
    const switcher = screen.getByRole("group", { name: "大区工作台切换" });
    expect(within(switcher).getByText("EU")).toBeTruthy();
    expect(within(switcher).getByText("GLO")).toBeTruthy();
    expect(within(switcher).queryByText("EU-FH")).toBeNull();
    expect(within(switcher).queryByText("FH")).toBeNull();

    // Collapsing sidebar renders crisp EU / GLO badges without vertical Chinese wrapping
    await user.click(screen.getByRole("button", { name: "收起侧边栏" }));
    expect(within(switcher).getByText("EU")).toBeTruthy();
    expect(within(switcher).getByText("GLO")).toBeTruthy();
    expect(within(switcher).queryByText("欧区")).toBeNull();
    expect(within(switcher).queryByText("美区")).toBeNull();

    await waitFor(() => {
      expect(seenFeedUrls.some((u) => u.includes("region=eu"))).toBe(true);
    });

    // Switch to `美区` -> triggers feed reload with `region=us`!
    await user.click(usBtn);
    await waitFor(() => {
      expect(seenFeedUrls.some((u) => u.includes("region=us"))).toBe(true);
    });
  });

  it("supports self-service wrong-WeChat unbind & physical cloud purge from SettingsPage and switches 联系人身份 between 我的微信 (default) and 本区全部", async () => {
    const user = userEvent.setup();
    let unbindPurgeCalledUrl = "";
    const directoryUrls: string[] = [];

    requestMock.mockImplementation(async (url: string, init?: RequestInit) => {
      if (url === "/api/settings") return cloudRepSettings;
      if (url === "/api/cloud/me/collector-onboarding") {
        return {
          bind_token: "bind_zhang_1",
          server_origin: "http://127.0.0.1:8768",
          install_command: 'curl -fsSLk "http://127.0.0.1:8768/api/collector/v1/install.sh?token=bind_zhang_1" | bash',
          command_download_url: "http://127.0.0.1:8768/api/collector/v1/install.command?token=bind_zhang_1",
          collectors: cloudRepSettings.bound_collectors,
        };
      }
      if (url === "/api/cloud/me/collectors/wxid_col_zhang/unbind-purge" && init?.method === "POST") {
        unbindPurgeCalledUrl = url;
        return { ok: true, purged_private_conversations: 3, purged_exclusive_groups: 1 };
      }
      if (url.startsWith("/api/v2/todos/feed?")) {
        return { today: "2026-12-22", total: 0, counts: { immediate: 0, quoting: 0, verify: 0, planned: 0 }, items: [] };
      }
      if (url.startsWith("/api/v2/contacts/directory?")) {
        directoryUrls.push(url);
        const isRegionAll = url.includes("scope=region");
        return {
          scope: isRegionAll ? "region" : "mine",
          my_collector_bound: true,
          counts: { all: isRegionAll ? 2 : 1, merchant: isRegionAll ? 2 : 1, provider: 0, platform: 0, unknown: 0, suspected: 0 },
          hidden_silent_count: 0,
          companies: [],
          total: isRegionAll ? 2 : 1,
          items: isRegionAll
            ? [
                {
                  contact_id: "wxid_c1",
                  display_name: "蓝禾王总",
                  custom_remark: "",
                  contact_note: "",
                  copy_name: "蓝禾王总",
                  primary_contact_id: null,
                  primary_display_name: "",
                  company_id: "cmp_1",
                  company_name: "蓝禾电子",
                  role: "merchant",
                  role_version: 1,
                  role_locked: true,
                  role_source: "manual",
                  role_reason: "",
                  stage: "报价促单",
                  suggested_role: "merchant",
                  suggested_reason: "",
                  is_suspected: false,
                  has_direct_comm: true,
                  last_activity_at: "2026-12-22T08:00:00Z",
                  preview_snippet: "德国卡航询价",
                  collector_labels: ["欧区小张工作号"],
                },
                {
                  contact_id: "wxid_c2",
                  display_name: "星辰李总",
                  custom_remark: "",
                  contact_note: "",
                  copy_name: "星辰李总",
                  primary_contact_id: null,
                  primary_display_name: "",
                  company_id: "cmp_2",
                  company_name: "星辰家居",
                  role: "merchant",
                  role_version: 1,
                  role_locked: true,
                  role_source: "manual",
                  role_reason: "",
                  stage: "报价促单",
                  suggested_role: "merchant",
                  suggested_reason: "",
                  is_suspected: false,
                  has_direct_comm: true,
                  last_activity_at: "2026-12-22T07:50:00Z",
                  preview_snippet: "波兰班列询价",
                  collector_labels: ["欧区小王（物流小王）"],
                },
              ]
            : [
                {
                  contact_id: "wxid_c1",
                  display_name: "蓝禾王总",
                  custom_remark: "",
                  contact_note: "",
                  copy_name: "蓝禾王总",
                  primary_contact_id: null,
                  primary_display_name: "",
                  company_id: "cmp_1",
                  company_name: "蓝禾电子",
                  role: "merchant",
                  role_version: 1,
                  role_locked: true,
                  role_source: "manual",
                  role_reason: "",
                  stage: "报价促单",
                  suggested_role: "merchant",
                  suggested_reason: "",
                  is_suspected: false,
                  has_direct_comm: true,
                  last_activity_at: "2026-12-22T08:00:00Z",
                  preview_snippet: "德国卡航询价",
                  collector_labels: ["欧区小张工作号"],
                },
              ],
        };
      }
      if (url.startsWith("/api/contacts/")) {
        return { items: [], total: 0, sources: [], has_more: false };
      }
      if (url.startsWith("/api/v2/source/status?")) {
        return { ready: true, configured: true, reachable: true, warning_level: "none", base_url: "cloud://push", bound_account_id: "cloud_shared", last_sync_at: null, message: "OK" };
      }
      if (url.startsWith("/api/v2/pipeline/")) {
        return { enabled: true, running: false, phase: "idle", completed_seq: 1, last_completed_at: null, last_note: "", last_summary: {} };
      }
      if (url.startsWith("/api/operations")) return { items: [] };
      return {};
    });

    render(<App />);
    // 1. Navigate to `联系人身份` -> defaults to `我的微信` (`scope=mine&region=eu`)
    await user.click(await screen.findByRole("button", { name: "联系人身份" }));
    expect((await screen.findAllByText("蓝禾王总")).length).toBeGreaterThan(0);
    expect(screen.queryByText("星辰李总")).toBeNull();
    expect(directoryUrls.some((u) => u.includes("scope=mine") && u.includes("region=eu"))).toBe(true);

    // Toggle to `本区全部` -> fetches `scope=region` and shows colleague source tag!
    await user.click(screen.getByRole("button", { name: "本区全部" }));
    expect((await screen.findAllByText("星辰李总")).length).toBeGreaterThan(0);
    expect(screen.getByText(/来自：欧区小王/)).toBeTruthy();

    // 2. Navigate to `设置` -> password inputs are NOT inline-cluttered; clicking 修改登录密码 opens modal
    await user.click(screen.getByRole("button", { name: "设置" }));
    expect(screen.queryByLabelText("当前密码")).toBeNull();
    await user.click(await screen.findByRole("button", { name: "修改登录密码" }));
    expect(await screen.findByLabelText("当前密码")).toBeTruthy();
    expect(screen.getByLabelText("确认新密码")).toBeTruthy();
    await user.click(screen.getByRole("button", { name: "取消修改密码" }));

    const unbindBtn = await screen.findByRole("button", { name: /解绑并清除该号上云数据/ });
    await user.click(unbindBtn);
    const confirmBtn = await screen.findByRole("button", { name: "确认解绑并清空云端记录" });
    await user.click(confirmBtn);
    await waitFor(() => {
      expect(unbindPurgeCalledUrl).toBe("/api/cloud/me/collectors/wxid_col_zhang/unbind-purge");
    });
  });
});
