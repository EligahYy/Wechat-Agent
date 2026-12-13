import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { AppSettings, V2MerchantCard, V2MerchantList } from "../../api/types";
import { V2WorkspacePage } from "./V2WorkspacePage";
import { filterMerchants, groupTodoMerchantsBySchedule } from "./workspaceState";

function jsonResp(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function makeCard(overrides: Partial<V2MerchantCard> & { contact_id: string }): V2MerchantCard {
  return {
    role: "merchant",
    role_version: 1,
    role_locked: true,
    suggested_role: "merchant",
    role_reason: "",
    display_name: overrides.contact_id,
    copy_name: overrides.contact_id,
    stage: "报价促单",
    stage_locked: false,
    goods_summary: "户外灯具",
    route_quote: "德国海运 11/kg",
    blocker: "",
    summary: "已报价待确认",
    evidence_msg_ids: [],
    manual_note: "",
    tracking_numbers: "",
    next_follow_up_at: null,
    next_action: "",
    open_todo_count: 0,
    last_followed_at: null,
    last_message_at: "2026-12-10T08:00:00Z",
    awaiting_reply: false,
    silent_hours: 12,
    follow_up_priority: 3,
    follow_up_badge: "活跃 12h",
    follow_up_status: "normal",
    in_todo_inbox: false,
    campaign_only_todo: false,
    last_analyzed_at: "2026-12-10T08:00:00Z",
    ...overrides,
  };
}

describe("Schema 38 5-stage state model, dual-zone topbar & bi-weekly campaign wave UI", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("places campaign-only cards into collapsible 本轮价卡触达 group below 今日与尽快 while keeping urgent & due ordered cards in 今日与尽快", () => {
    const todayStr = "2026-12-13";
    const cUrgent = makeCard({
      contact_id: "c_urgent",
      stage: "报价促单",
      follow_up_priority: 0,
      follow_up_status: "todo",
      open_todo_count: 1,
      manual_immediate_todo_count: 1,
      in_todo_inbox: true,
      campaign_only_todo: false,
      next_todo_title: "确认德国卡航补贴",
    });
    const cBoth = makeCard({
      contact_id: "c_both",
      stage: "报价促单",
      follow_up_priority: 0,
      follow_up_status: "todo",
      open_todo_count: 2,
      ai_immediate_todo_count: 2,
      in_todo_inbox: true,
      campaign_only_todo: false,
      next_todo_title: "催服务商响应：法国海运",
    });
    const cDueOrdered = makeCard({
      contact_id: "c_ord_due",
      stage: "已下单",
      follow_up_priority: 2,
      follow_up_status: "ordered",
      open_todo_count: 1,
      next_follow_up_at: "2026-12-13",
      next_todo_due_date: "2026-12-13",
      follow_up_badge: "老客复购",
      in_todo_inbox: true,
      campaign_only_todo: false,
      next_todo_title: "回访第二批出货计划",
    });
    const cFutureOrdered = makeCard({
      contact_id: "c_ord_future",
      stage: "已下单",
      follow_up_priority: 3,
      follow_up_status: "ordered",
      open_todo_count: 1,
      next_follow_up_at: "2026-12-28",
      next_todo_due_date: "2026-12-28",
      follow_up_badge: "15天后回访",
      in_todo_inbox: false,
      campaign_only_todo: false,
    });
    const cCampaignOnly = makeCard({
      contact_id: "c_wave_only",
      stage: "需求沟通",
      follow_up_priority: 0,
      follow_up_status: "todo",
      open_todo_count: 1,
      ai_immediate_todo_count: 1,
      in_todo_inbox: true,
      campaign_only_todo: true,
      next_todo_title: "价卡触达：12月下半月欧区新价卡",
    });
    const cTomorrow = makeCard({
      contact_id: "c_tmr",
      stage: "新建联",
      follow_up_priority: 4,
      follow_up_status: "scheduled",
      next_follow_up_at: "2026-12-14",
      in_todo_inbox: true,
      campaign_only_todo: false,
    });

    const filteredTodo = filterMerchants(
      [cUrgent, cBoth, cDueOrdered, cFutureOrdered, cCampaignOnly, cTomorrow],
      {
        statusFilter: "todo",
        stageFilter: "all",
        query: "",
        pinnedContactId: null,
        todayStr,
      },
    );
    // Future-scheduled ordered merchant MUST stay out of 待跟进, while due ordered merchant surfaces!
    expect(filteredTodo.items.map((x) => x.contact_id)).not.toContain("c_ord_future");
    expect(filteredTodo.items.map((x) => x.contact_id)).toContain("c_ord_due");

    const groups = groupTodoMerchantsBySchedule(filteredTodo.items, todayStr);
    expect(groups.map((g) => g.key)).toEqual(["today", "campaign", "tomorrow"]);
    expect(groups[0].label).toBe("今日与尽快");
    expect(groups[0].items.map((x) => x.contact_id)).toEqual([
      "c_urgent",
      "c_both",
      "c_ord_due",
    ]);
    expect(groups[1].label).toBe("本轮价卡触达");
    expect(groups[1].items.map((x) => x.contact_id)).toEqual(["c_wave_only"]);
    expect(groups[2].items.map((x) => x.contact_id)).toEqual(["c_tmr"]);
  });

  it("separates 待跟进 action inbox from [未转化 · 已下单 · 已暂缓] asset pools and launches a bi-weekly price-card wave", async () => {
    const mockSettings: AppSettings = {
      account_id: "acc1",
      preferences: { appearance: "light", reduce_motion: true },
      model: { state: "configured", connection_state: "connected", base_url: "https://api.deepseek.com", model_id: "deepseek-chat" },
      source: { state: "configured", base_url: "http://127.0.0.1:9100" },
    } as unknown as AppSettings;

    const calls: { url: string; method: string; body?: unknown }[] = [];
    const listPayload: V2MerchantList = {
      funnel_counts: { 新建联: 1, 需求沟通: 1, 报价促单: 1, 已下单: 1, 暂缓: 1 },
      status_counts: { todo: 1, scheduled: 0, unconverted: 3, ordered: 1, active: 4, archived: 1 },
      due_count: 1,
      campaign_summary: {
        wave_id: "wv_prev",
        title: "12月上旬价卡",
        created_at: "2026-11-26T08:00:00Z",
        days_since_last_wave: 17,
        cycle_due: true,
        open_count: 0,
        done_count: 12,
        target_count: 12,
        default_eligible_count: 2,
      },
      total: 5,
      items: [
        makeCard({
          contact_id: "m_new",
          display_name: "新建联卖家A",
          stage: "新建联",
          follow_up_priority: 0,
          follow_up_status: "todo",
          open_todo_count: 1,
          in_todo_inbox: true,
          next_todo_title: "新客破冰",
        }),
        makeCard({ contact_id: "m_need", display_name: "需求卖家B", stage: "需求沟通" }),
        makeCard({ contact_id: "m_quote", display_name: "报价卖家C", stage: "报价促单" }),
        makeCard({
          contact_id: "m_ord",
          display_name: "已下单卖家D",
          stage: "已下单",
          follow_up_status: "ordered",
        }),
        makeCard({
          contact_id: "m_pau",
          display_name: "已暂缓卖家E",
          stage: "暂缓",
          follow_up_status: "archived",
        }),
      ],
    };

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      const method = (init?.method || "GET").toUpperCase();
      const body = init?.body ? JSON.parse(String(init.body)) : undefined;
      calls.push({ url, method, body });

      if (url.includes("/api/v2/campaigns/waves") && method === "POST") {
        return jsonResp({
          preview_only: Boolean(body?.preview_only),
          wave_id: body?.preview_only ? null : "wv_new",
          title: body?.title || "12月下半月欧区新价卡",
          stages: body?.stages || ["新建联", "需求沟通", "报价促单"],
          min_silent_days: body?.min_silent_days ?? 10,
          target_count: 2,
          contact_ids: ["m_need", "m_quote"],
          summary: body?.preview_only
            ? {
                ...listPayload.campaign_summary!,
                open_count: 1,
                done_count: 11,
                target_count: 12,
              }
            : {
                wave_id: "wv_new",
                title: body?.title || "12月下半月欧区新价卡",
                created_at: "2026-12-13T08:00:00Z",
                days_since_last_wave: 0,
                cycle_due: false,
                open_count: 2,
                done_count: 0,
                target_count: 2,
                default_eligible_count: 2,
              },
        });
      }
      if (url.includes("/api/v2/merchants?")) {
        return jsonResp(listPayload);
      }
      if (url.includes("/todos")) {
        return jsonResp({ open: [], done: [] });
      }
      if (url.includes("/demands")) {
        return jsonResp({ items: [] });
      }
      if (url.includes("/logs")) {
        return jsonResp({ items: [] });
      }
      return jsonResp({});
    });

    const { container } = render(<V2WorkspacePage settings={mockSettings} revision={0} notify={() => {}} />);

    await screen.findByText("新建联卖家A");

    // 1) Verify physical separation between left action inbox (.ag-inbox-rail) and right 3 asset pools (.ag-pool-rail)
    const inboxRail = container.querySelector(".ag-inbox-rail") as HTMLElement | null;
    const poolRail = container.querySelector(".ag-pool-rail") as HTMLElement | null;
    expect(inboxRail).not.toBeNull();
    expect(poolRail).not.toBeNull();
    expect(within(inboxRail!).getByRole("tab", { name: /待跟进/ })).toBeTruthy();
    expect(within(poolRail!).queryByRole("tab", { name: /待跟进/ })).toBeNull();
    expect(within(poolRail!).getByRole("tab", { name: /未转化/ })).toBeTruthy();
    expect(within(poolRail!).getByRole("tab", { name: /已下单/ })).toBeTruthy();
    expect(within(poolRail!).getByRole("tab", { name: /已暂缓/ })).toBeTruthy();

    // 1b) In 待跟进 view, stage filter popover MUST include '已下单' so due repeat-customer callbacks can be filtered
    fireEvent.click(screen.getByRole("button", { name: /阶段/ }));
    const stageMenu = screen.getByRole("menu", { name: "按阶段筛选" });
    expect(within(stageMenu).getByRole("menuitem", { name: /已下单/ })).toBeTruthy();

    // 2) Switch to 未转化 -> inline 3-stage pills + 发起价卡触达 button appear
    fireEvent.click(within(poolRail!).getByRole("tab", { name: /未转化/ }));
    expect(await screen.findByRole("button", { name: /发起价卡触达/ })).toBeTruthy();
    const subbar = container.querySelector(".ag-unconverted-subbar") as HTMLElement | null;
    expect(subbar).not.toBeNull();
    expect(within(subbar!).getByRole("button", { name: /新建联/ })).toBeTruthy();
    expect(within(subbar!).getByRole("button", { name: /需求沟通/ })).toBeTruthy();
    expect(within(subbar!).getByRole("button", { name: /报价促单/ })).toBeTruthy();

    // 3) Launch wave via CampaignWaveDialog
    fireEvent.click(screen.getByRole("button", { name: /发起价卡触达/ }));
    const titleInput = await screen.findByLabelText(/本轮价卡或海报主题/);
    expect(await screen.findByText(/已完成 11\/12 家/)).toBeTruthy();
    fireEvent.change(titleInput, { target: { value: "12月下半月欧区新价卡" } });
    fireEvent.click(screen.getByRole("button", { name: /一键推入待跟进/ }));

    await waitFor(() => {
      expect(
        calls.some(
          (c) =>
            c.url.includes("/api/v2/campaigns/waves") &&
            c.method === "POST" &&
            (c.body as { preview_only?: boolean; title?: string })?.preview_only === false &&
            (c.body as { title?: string })?.title === "12月下半月欧区新价卡",
        ),
      ).toBe(true);
    });
  });
});
