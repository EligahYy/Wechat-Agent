import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { AppSettings, V2CompanyBentoDetail, V2ContactDirectoryResponse } from "../../api/types";
import { CompanyBentoRoom } from "./CompanyBentoRoom";
import { V2IdentityDirectoryPage } from "./V2IdentityDirectoryPage";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

const MOCK_SETTINGS: AppSettings = {
  account_id: "wxid_test_acc",
  version: 1,
  timezone: "Asia/Shanghai",
  source: { state: "ready" },
  model: { state: "configured", model_id: "deepseek-chat", runtime_ready: true },
  capabilities: { organize: true, scheduler: true, raw_browser: true },
  preferences: {
    daily_time: "09:00",
    daily_enabled: false,
    appearance: "light",
    reduce_motion: true,
  },
};

describe("v42.12 Pre-Merge Review Frontend Regressions", () => {
  it("immediately populates seeded company_id on marking merchant, clears company badge on marking platform, and syncs cachedDirectory", async () => {
    const initialDir: V2ContactDirectoryResponse = {
      counts: { all: 2, merchant: 1, provider: 0, platform: 0, unknown: 1, suspected: 0 },
      hidden_silent_count: 0,
      companies: [{ company_id: "cmp_existing", company_name: "已有公司", stage: "新建联" }],
      total: 2,
      items: [
        {
          contact_id: "wxid_new_seller",
          display_name: "新卖家王总",
          custom_remark: "",
          contact_note: "",
          copy_name: "新卖家王总",
          primary_contact_id: null,
          primary_display_name: "",
          company_id: null,
          company_name: "",
          role: "unknown",
          role_version: 1,
          role_locked: false,
          role_source: "unknown",
          role_reason: "",
          stage: null,
          suggested_role: "unknown",
          suggested_reason: "",
          is_suspected: false,
          has_direct_comm: true,
          last_activity_at: "2026-12-21T03:00:00Z",
          preview_snippet: "德国卡航怎么报价",
        },
        {
          contact_id: "wxid_misclassified_buyer",
          display_name: "买手小李",
          custom_remark: "",
          contact_note: "",
          copy_name: "买手小李",
          primary_contact_id: null,
          primary_display_name: "",
          company_id: "cmp_wrong",
          company_name: "买手小李",
          role: "merchant",
          role_version: 1,
          role_locked: false,
          role_source: "ai",
          role_reason: "",
          stage: "新建联",
          suggested_role: "merchant",
          suggested_reason: "",
          is_suspected: false,
          has_direct_comm: true,
          last_activity_at: "2026-12-21T02:00:00Z",
          preview_snippet: "帮忙对接下",
        },
      ],
    };

    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.includes("/api/v2/contacts/directory")) {
        return new Response(JSON.stringify(initialDir), { status: 200 });
      }
      if (url.includes("/api/v2/contacts/roles") && init?.method === "POST") {
        const body = JSON.parse(String(init.body || "{}"));
        if (body.role === "merchant") {
          return new Response(
            JSON.stringify({
              updated_count: 1,
              updated_contact_ids: body.contact_ids,
              role: "merchant",
              company_by_contact: {
                wxid_new_seller: { company_id: "cmp_seeded_99", company_name: "新卖家王总" },
              },
            }),
            { status: 200 },
          );
        }
        return new Response(
          JSON.stringify({
            updated_count: 1,
            updated_contact_ids: body.contact_ids,
            role: body.role,
            company_by_contact: {},
          }),
          { status: 200 },
        );
      }
      if (url.includes("/api/messages")) {
        return new Response(
          JSON.stringify({ items: [], has_more_before: false, has_more_after: false, sources: [] }),
          { status: 200 },
        );
      }
      return new Response(JSON.stringify({ days: [] }), { status: 200 });
    });
    vi.stubGlobal("fetch", fetchMock);

    const viewPatches: Record<string, unknown>[] = [];
    const openedWorkspaceIds: string[] = [];

    render(
      <V2IdentityDirectoryPage
        settings={MOCK_SETTINGS}
        revision={0}
        onViewStateChange={(patch) => viewPatches.push(patch)}
        onRoleChanged={() => {}}
        onOpenInWorkspace={(id) => openedWorkspaceIds.push(id)}
        notify={() => {}}
      />,
    );

    await screen.findByText("新卖家王总");

    // 1) Mark wxid_new_seller as 商家 -> immediately click "查看公司档案" without waiting for parent revision refetch
    const sellerGroup = screen.getByRole("group", { name: "新卖家王总 身份切换" });
    fireEvent.click(sellerGroup.querySelector("button")!);

    const openBtn = await screen.findByRole("button", { name: /查看公司档案/ });
    fireEvent.click(openBtn);
    expect(openedWorkspaceIds).toEqual(["cmp_seeded_99"]);

    // cachedDirectory must also have been synced in onViewStateChange
    const latestCachedAfterMerchant = [...viewPatches]
      .reverse()
      .find((p) => "cachedDirectory" in p)?.cachedDirectory as V2ContactDirectoryResponse | undefined;
    expect(
      latestCachedAfterMerchant?.items.find((x) => x.contact_id === "wxid_new_seller")?.company_id,
    ).toBe("cmp_seeded_99");

    // 2) Switch wxid_misclassified_buyer to 平台 -> immediately clears stale "公司：买手小李" badge
    expect(screen.getByText("公司：买手小李")).toBeTruthy();
    const buyerGroup = screen.getByRole("group", { name: "买手小李 身份切换" });
    const platformPill = Array.from(buyerGroup.querySelectorAll("button")).find(
      (b) => b.textContent === "平台",
    )!;
    fireEvent.click(platformPill);

    await waitFor(() => {
      expect(screen.queryByText("公司：买手小李")).toBeNull();
    });
  });

  it("navigates away via onCompanyDeleted when resolve_merge_suggestion deletes a stale sole-contact shell company", async () => {
    const detail: V2CompanyBentoDetail = {
      company: {
        company_id: "cmp_shell_1",
        company_name: "买手误建壳",
        name_confirmed: false,
        ai_suggested_name: "",
        name_evidence_msg_id: null,
        stage: "新建联",
        stage_locked: false,
        primary_contact_id: "wxid_buyer_1",
        primary_contact_name: "买手1",
        primary_contact_copy: "买手1",
        contact_count: 1,
        shop_count: 0,
        shops_preview: [],
        ordered_shipment_count: 0,
        intent_shipment_count: 0,
        total_shipment_count: 0,
        latest_shipment_summary: "",
        open_todo_count: 0,
        top_todo_title: "",
        top_todo_due_date: null,
        merge_suggestions_count: 1,
        rolling_memory: "",
        manual_note: "",
        followup_mode: "price_card_pool",
        blocker_type: "",
        blocker_label: "",
        blocker_note: "",
        cargo_profile: {
          target_markets: "",
          preferred_channels: "",
          cargo_category: "",
          typical_volume: "",
          latest_quote_summary: "",
        },
        cargo_profile_summary: "",
        last_message_at: "2026-12-21T01:00:00Z",
        last_analyzed_at: "2026-12-21T01:00:00Z",
        updated_at: "2026-12-21T01:00:00Z",
      },
      contacts: [
        {
          contact_id: "wxid_buyer_1",
          display_name: "买手1",
          copy_name: "买手1",
          is_primary: true,
        },
      ],
      shops: [],
      shipments: [],
      todos: [],
      logs: [],
      merge_suggestions: [
        {
          contact_id: "wxid_buyer_1",
          display_name: "买手1",
          copy_name: "买手1",
          shared_group_title: "工业对接群",
        },
      ],
    };

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url.includes("/merge-suggestions/") && init?.method === "POST") {
          return new Response(
            JSON.stringify({ company_deleted: true, company_id: "cmp_shell_1" }),
            { status: 200 },
          );
        }
        return new Response(JSON.stringify(detail), { status: 200 });
      }),
    );

    const deletedIds: string[] = [];
    render(
      <CompanyBentoRoom
        settings={MOCK_SETTINGS}
        companyId="cmp_shell_1"
        revision={0}
        onBack={() => {}}
        onNavigateCompany={() => {}}
        onCompanyDeleted={(id) => deletedIds.push(id)}
        onOpenChat={() => {}}
        notify={() => {}}
      />,
    );

    const markPlatBtn = await screen.findByRole("button", { name: "平台" });
    fireEvent.click(markPlatBtn);

    await waitFor(() => {
      expect(deletedIds).toEqual(["cmp_shell_1"]);
    });
  });
});
