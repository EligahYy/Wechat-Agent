import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { AppSettings, V2CompanyBentoDetail } from "../../api/types";

const requestMock = vi.fn();

vi.mock("../../api/client", () => ({
  request: (...args: unknown[]) => requestMock(...args),
  messageFor: (e: unknown) => (e instanceof Error ? e.message : String(e)),
}));

vi.mock("../../app/useOperations", () => ({
  useOperations: () => ({ active: null, history: [] }),
}));

import { App } from "../../app/App";
import { CompanyBentoRoom } from "./CompanyBentoRoom";

const baseSettings = {
  account_id: "wx_acc_1",
  accounts: [{ account_id: "wx_acc_1", display_name: "测试坐席" }],
  version: 1,
  data_dir: "/tmp",
  database_path: "/tmp/db.sqlite",
  source_configured: true,
  model_configured: true,
  source: { state: "configured", summary: "ok" },
  model: {
    state: "configured",
    connection_state: "passed",
    model_id: "deepseek-chat",
    base_url: "https://api.deepseek.com/chat/completions",
  },
  preferences: {
    appearance: "light",
    reduce_motion: true,
    disabled_group_ids: [],
  },
} as unknown as AppSettings;

function makeCompanyDetailWithSuggestions(): V2CompanyBentoDetail {
  return {
    company: {
      company_id: "cmp_yt",
      company_name: "云拓",
      name_confirmed: true,
      ai_suggested_name: "",
      name_evidence_msg_id: null,
      primary_contact_id: "c_kola",
      primary_contact_name: "kola🍀",
      primary_contact_copy: "kola🍀",
      contact_count: 1,
      shop_count: 0,
      shops_preview: [],
      stage: "新建联",
      stage_locked: false,
      rolling_memory: "【最新动态】商家在群内咨询欧洲站点工业工具备货",
      cargo_profile: {
        target_markets: "欧洲",
        preferred_channels: "",
        cargo_category: "工业工具类",
        typical_volume: "",
        latest_quote_summary: "",
      },
      blocker_type: "",
      blocker_label: "",
      blocker_note: "",
      blocker_locked: false,
      followup_mode: "price_card_pool",
      next_review_at: null,
      silence_chase_count: 0,
      pending_agent_trigger: "",
      manual_note: "",
      ordered_shipment_count: 0,
      intent_shipment_count: 0,
      total_shipment_count: 0,
      latest_shipment_summary: "",
      open_todo_count: 1,
      top_todo_title: "新价卡触达推进",
      top_todo_due_date: "2026-12-21",
      merge_suggestions_count: 4,
      last_message_at: "2026-12-21T03:00:00Z",
      last_analyzed_at: "2026-12-21T03:05:00Z",
      updated_at: "2026-12-21T03:05:00Z",
    },
    contacts: [
      {
        contact_id: "c_kola",
        display_name: "kola🍀",
        copy_name: "kola🍀",
        is_primary: true,
        created_at: "2026-12-09T00:00:00Z",
      },
    ],
    merge_suggestions: [
      {
        contact_id: "c_zlb",
        display_name: "涨鲁贝。半模式+站点咨询",
        copy_name: "涨鲁贝。半模式+站点咨询",
        shared_group_title: "工业-云拓634418223212106",
      },
      {
        contact_id: "c_myq",
        display_name: "马亚青 26 27日出差 信息稍晚回",
        copy_name: "马亚青 26 27日出差 信息稍晚回",
        shared_group_title: "工业-云拓634418223212106",
      },
      {
        contact_id: "c_wnx",
        display_name: "王南希",
        copy_name: "王南希",
        shared_group_title: "工业-云拓634418223212106",
      },
      {
        contact_id: "c_lta",
        display_name: "鲁图安",
        copy_name: "鲁图安",
        shared_group_title: "工业-云拓634418223212106",
      },
    ],
    shops: [],
    shipments: [],
    todos: [],
    logs: [],
  };
}

describe("v42.11 IdentityDirectory tab state persistence & CompanyBentoRoom contact identity UX", () => {
  beforeEach(() => {
    requestMock.mockReset();
    window.matchMedia =
      window.matchMedia ||
      ((() => ({
        matches: false,
        addEventListener: () => {},
        removeEventListener: () => {},
      })) as unknown as typeof window.matchMedia);
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it("preserves 全部含潜水, roleFilter, and search query in 联系人身份 across sidebar tab switches", async () => {
    const user = userEvent.setup();
    const directoryUrls: string[] = [];

    requestMock.mockImplementation(async (url: string) => {
      if (url === "/api/settings") return baseSettings;
      if (url.startsWith("/api/v2/source/status")) {
        return { ready: true, reachable: true, warning_level: "none", message: "ok" };
      }
      if (url.startsWith("/api/v2/pipeline/auto-status") || url === "/api/v2/pipeline/auto-tick") {
        return {
          enabled: false,
          running: false,
          phase: "idle",
          completed_seq: 1,
          last_completed_at: null,
          last_note: "",
          last_summary: {},
        };
      }
      if (url.startsWith("/api/v2/todos/feed")) {
        return {
          today: "2026-12-21",
          total: 0,
          scheduled_count: 0,
          price_card_pool_count: 0,
          counts: { immediate: 0, quoting: 0, verify: 0, planned: 0 },
          items: [],
        };
      }
      if (url.startsWith("/api/v2/contacts/directory?")) {
        directoryUrls.push(url);
        return {
          counts: { all: 2, merchant: 0, provider: 0, platform: 2, unknown: 0, suspected: 0 },
          hidden_silent_count: 5,
          companies: [],
          total: 2,
          items: [
            {
              contact_id: "wx_sancha_1",
              display_name: "叁查 邀请码：mhaxcw",
              copy_name: "叁查 邀请码：mhaxcw",
              role: "platform",
              role_version: 1,
              role_locked: true,
              role_source: "manual",
              role_reason: "",
              stage: null,
              suggested_role: "platform",
              suggested_reason: "",
              is_suspected: false,
              has_direct_comm: false,
              last_activity_at: "2026-09-21T09:50:00Z",
              preview_snippet: "@詹育樟 看下呀",
            },
          ],
        };
      }
      if (url.startsWith("/api/messages")) {
        return { items: [], days: [], sources: [], has_more_before: false, has_more_after: false };
      }
      return {};
    });

    render(<App />);

    // 1. Switch to 联系人身份 tab
    const contactsNavBtn = await screen.findByRole("button", { name: /联系人身份/ });
    await user.click(contactsNavBtn);

    const includeSilentBtn = await screen.findByRole("button", { name: /全部含潜水/ });
    await user.click(includeSilentBtn);

    await waitFor(() => {
      expect(directoryUrls[directoryUrls.length - 1]).toContain("direct_only=false");
    });

    const platformFilterTab = screen.getByRole("tab", { name: /平台同事/ });
    await user.click(platformFilterTab);

    const searchInput = screen.getByRole("searchbox", { name: "搜索联系人身份" });
    await user.type(searchInput, "叁查");

    // 2. Switch away to 跟进待办, then switch back to 联系人身份
    await user.click(screen.getByRole("button", { name: /跟进待办/ }));
    await user.click(screen.getByRole("button", { name: /联系人身份/ }));

    // 3. Must remain on 全部含潜水 (direct_only=false), 平台同事 filter, and query "叁查"!
    const includeSilentBtnAfter = await screen.findByRole("button", { name: /全部含潜水/ });
    expect(includeSilentBtnAfter.className).toContain("is-active");
    expect(directoryUrls[directoryUrls.length - 1]).toContain("direct_only=false");
    expect(screen.getByRole("tab", { name: /平台同事/ }).getAttribute("aria-selected")).toBe("true");

    const searchAfter = screen.getByRole("searchbox", { name: "搜索联系人身份" }) as HTMLInputElement;
    expect(searchAfter.value).toBe("叁查");
  });

  it("collapses >2 same-group suggestions, supports 1-click 平台/服务商/非业务 reclassification + 全部忽略, and manages 同群成员 roles in modal", async () => {
    const user = userEvent.setup();
    let state = makeCompanyDetailWithSuggestions();
    const resolveCalls: Array<{ cid: string; action: string }> = [];
    const roleCalls: Array<{ contact_ids: string[]; role: string }> = [];
    let dismissAllCalled = false;
    let sharedGroupRoster = [
      {
        contact_id: "c_myq",
        display_name: "马亚青 26 27日出差 信息稍晚回",
        copy_name: "马亚青 26 27日出差 信息稍晚回",
        role: "merchant",
        role_locked: false,
        current_company_name: "马亚青",
        shared_group_title: "工业-云拓634418223212106",
        alias_hint: "",
        is_same_group_recommend: true,
      },
      {
        contact_id: "c_aoe",
        display_name: "aoe.yu",
        copy_name: "aoe.yu",
        role: "platform",
        role_locked: false,
        current_company_name: "",
        shared_group_title: "工业-云拓634418223212106",
        alias_hint: "",
        is_same_group_recommend: false,
      },
    ];

    requestMock.mockImplementation(async (url: string, init?: RequestInit) => {
      if (url.startsWith("/api/v2/companies/cmp_yt?")) return state;
      if (url.includes("/merge-suggestions/dismiss-all") && init?.method === "POST") {
        dismissAllCalled = true;
        state = { ...state, merge_suggestions: [] };
        return state;
      }
      const m = url.match(/\/api\/v2\/companies\/cmp_yt\/merge-suggestions\/([^/]+)\/resolve/);
      if (m && init?.method === "POST") {
        const cid = decodeURIComponent(m[1]);
        const body = JSON.parse(String(init.body));
        resolveCalls.push({ cid, action: body.action });
        state = {
          ...state,
          merge_suggestions: state.merge_suggestions.filter((s) => s.contact_id !== cid),
        };
        return state;
      }
      if (url.startsWith("/api/v2/companies/cmp_yt/contact-candidates?")) {
        return { items: sharedGroupRoster };
      }
      if (url === "/api/v2/contacts/roles" && init?.method === "POST") {
        const b = JSON.parse(String(init.body));
        roleCalls.push({ contact_ids: b.contact_ids, role: b.role });
        sharedGroupRoster = sharedGroupRoster.map((it) =>
          b.contact_ids.includes(it.contact_id)
            ? { ...it, role: b.role, role_locked: true, current_company_name: "" }
            : it,
        );
        return { updated_count: b.contact_ids.length, updated_contact_ids: b.contact_ids, role: b.role, card: null };
      }
      return {};
    });

    render(
      <CompanyBentoRoom
        settings={baseSettings}
        companyId="cmp_yt"
        queueIds={["cmp_yt"]}
        revision={1}
        onBack={() => {}}
        onNavigateCompany={() => {}}
        onCompanyDeleted={() => {}}
        onOpenChat={() => {}}
        notify={() => {}}
      />,
    );

    await screen.findByRole("heading", { name: "云拓" });

    // 1) Compact suggestion panel collapses 4 items to 2 initially (preventing 8-banner screen flood)
    expect(screen.getByText("涨鲁贝。半模式+站点咨询")).toBeTruthy();
    expect(screen.getByText("马亚青 26 27日出差 信息稍晚回")).toBeTruthy();
    expect(screen.queryByText("鲁图安")).toBeNull();

    // Expand all
    const expandBtn = screen.getByRole("button", { name: /展开全部/ });
    await user.click(expandBtn);
    expect(screen.getByText("鲁图安")).toBeTruthy();

    // 2) One-click mark `涨鲁贝。半模式+站点咨询` as `平台` directly on the suggestion row!
    const zlbRow = screen.getByText("涨鲁贝。半模式+站点咨询").closest(".bento-merge-hint-card") as HTMLElement;
    await user.click(within(zlbRow).getByRole("button", { name: "平台" }));
    await waitFor(() => {
      expect(resolveCalls).toEqual([{ cid: "c_zlb", action: "mark_platform" }]);
    });

    // 3) One-click `全部忽略` clears remaining suggestions
    await user.click(screen.getByRole("button", { name: "全部忽略" }));
    await waitFor(() => {
      expect(dismissAllCalled).toBe(true);
    });

    // 4) Inside `关联微信沟通人` modal, switch to `同群成员` view and reclassify `马亚青` to `平台` without closing modal
    await user.click(screen.getByRole("tab", { name: /店铺与沟通人/ }));
    await user.click(await screen.findByRole("button", { name: /关联微信/ }));
    const dialog = await screen.findByRole("dialog", { name: "关联微信沟通人" });
    await user.click(within(dialog).getByRole("button", { name: /同群成员/ }));

    const myqModalRow = (await within(dialog).findByText("马亚青 26 27日出差 信息稍晚回")).closest(".crm-flat-row") as HTMLElement;
    await user.click(within(myqModalRow).getByRole("button", { name: "平台" }));
    await waitFor(() => {
      expect(roleCalls).toEqual([{ contact_ids: ["c_myq"], role: "platform" }]);
    });
    expect(screen.getByRole("dialog", { name: "关联微信沟通人" })).toBeTruthy();
  });
});
