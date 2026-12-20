import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { AppSettings, V2CompanyBentoDetail } from "../../api/types";

const requestMock = vi.fn();

vi.mock("../../api/client", () => ({
  request: (...args: unknown[]) => requestMock(...args),
  messageFor: (err: unknown) => (err instanceof Error ? err.message : String(err)),
}));

import { CompanyBentoRoom } from "./CompanyBentoRoom";

const baseSettings: AppSettings = {
  account_id: "acc1",
  preferences: {
    daily_time: "09:00",
    daily_enabled: false,
    appearance: "light",
    reduce_motion: true,
  },
  version: 1,
  timezone: "Asia/Shanghai",
  source: { state: "ready" },
  model: { state: "configured", model_id: "glm-4.7-flash", runtime_ready: true },
  capabilities: { organize: true, scheduler: true, raw_browser: true },
};

function makeDetailPayload(): V2CompanyBentoDetail {
  return {
    company: {
      company_id: "cmp_yk01",
      company_name: "王总（刀具）",
      name_confirmed: false,
      ai_suggested_name: "深圳盈客贸易有限公司",
      name_evidence_msg_id: "m_name_ev",
      name_evidence_snippet: {
        message_id: "m_name_ev",
        sent_at: "2026-12-14T10:05:00Z",
        day: "2026-12-14",
        sender_name: "王总",
        source_title: "私聊",
        text: "我们公司抬头是深圳盈客贸易有限公司",
      },
      primary_contact_id: "c1",
      primary_contact_name: "王总",
      primary_contact_copy: "wang_yk",
      contact_count: 2,
      shop_count: 1,
      shops_preview: [],
      stage: "报价促单",
      stage_locked: false,
      rolling_memory: "主营餐厨刀具，每周固定走德国DTM2卡航，对清关时效敏感。",
      manual_note: "周五固定发车",
      ordered_shipment_count: 1,
      intent_shipment_count: 1,
      total_shipment_count: 2,
      latest_shipment_summary: "卡航 · 18箱刀具",
      open_todo_count: 1,
      top_todo_title: "确认18箱刀具周五卡航锁舱",
      top_todo_due_date: "2026-12-14",
      merge_suggestions_count: 1,
      last_message_at: "2026-12-14T10:05:00Z",
      last_analyzed_at: "2026-12-14T10:06:00Z",
      updated_at: "2026-12-14T10:06:00Z",
    },
    contacts: [
      { contact_id: "c1", display_name: "王总", copy_name: "wang_yk", is_primary: true },
      { contact_id: "c2", display_name: "小李船务", copy_name: "li_ship", is_primary: false },
    ],
    merge_suggestions: [
      {
        contact_id: "c3",
        display_name: "小赵单证",
        copy_name: "zhao_doc",
        shared_group_title: "盈客欧洲对接群",
      },
    ],
    shops: [
      {
        shop_id: "SHOP-8801",
        shop_name: "Yingke Kitchen DE",
        merchant_entity_id: "ENT-52088",
        route_note: "常走德国卡航",
      },
    ],
    shipments: [
      {
        shipment_id: "shp_1",
        company_id: "cmp_yk01",
        shop_id: "SHOP-8801",
        event_date: "2026-12-14",
        status: "intent",
        order_no: "",
        channel: "卡航",
        cargo_summary: "18箱餐厨刀具 340KG",
        target_warehouse: "德国DTM2",
        quote_note: "16.5/KG",
        evidence_msg_ids: ["m_name_ev"],
        source: "ai",
        created_at: "2026-12-14T10:00:00Z",
        updated_at: "2026-12-14T10:00:00Z",
      },
    ],
    todos: [
      {
        todo_id: "ctd_1",
        company_id: "cmp_yk01",
        contact_id: "c1",
        contact_name: "王总",
        kind: "follow_quote",
        title: "确认18箱刀具周五卡航锁舱",
        reason: "已报16.5/KG，待客户发箱单",
        due_date: "2026-12-14",
        status: "open",
        source: "ai",
        evidence_msg_id: "m_name_ev",
        evidence_snippet: {
          message_id: "m_name_ev",
          sent_at: "2026-12-14T10:05:00Z",
          day: "2026-12-14",
          sender_name: "王总",
          source_title: "私聊",
          text: "我们公司抬头是深圳盈客贸易有限公司",
        },
        completion_note: "",
        created_at: "2026-12-14T10:05:00Z",
        updated_at: "2026-12-14T10:05:00Z",
        completed_at: null,
      },
    ],
    logs: [
      {
        id: 1,
        action_type: "note",
        stage_before: "",
        stage_after: "",
        note: "首单报价已发送",
        next_follow_up_at: null,
        created_at: "2026-12-14T09:00:00Z",
      },
    ],
  };
}

describe("Scheme-A De-Cluttered Single-Company Detail (Compact Header + Section Tabs + Modals)", () => {
  beforeEach(() => {
    requestMock.mockReset();
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it("renders compact header + 2 focused tabs (备货与待办 / 店铺与沟通人) without 5-card pileup, tucks add forms into modals, and executes key mutations", async () => {
    const user = userEvent.setup();
    const onBack = vi.fn();
    const onNavigateCompany = vi.fn();
    const onCompanyDeleted = vi.fn();
    const onOpenChat = vi.fn();
    const notify = vi.fn();

    let state = makeDetailPayload();

    requestMock.mockImplementation(async (url: string, init?: RequestInit) => {
      if (url.startsWith("/api/v2/companies/cmp_yk01?")) return state;
      if (url.startsWith("/api/v2/companies?")) {
        return {
          funnel_counts: { 新建联: 0, 需求沟通: 0, 报价促单: 2, 已下单: 0, 暂缓: 0 },
          total: 2,
          items: [
            state.company,
            {
              ...state.company,
              company_id: "cmp_other",
              company_name: "盈客二部分公司",
              primary_contact_name: "小陈",
            },
          ],
        };
      }
      if (url === "/api/v2/companies/cmp_yk01" && init?.method === "PATCH") {
        const body = JSON.parse(String(init.body));
        if (body.accept_suggested_name) {
          state = {
            ...state,
            company: {
              ...state.company,
              company_name: "深圳盈客贸易有限公司",
              name_confirmed: true,
              ai_suggested_name: "",
            },
          };
        }
        if (body.primary_contact_id) {
          state = {
            ...state,
            company: { ...state.company, primary_contact_id: body.primary_contact_id },
            contacts: state.contacts.map((c) => ({
              ...c,
              is_primary: c.contact_id === body.primary_contact_id,
            })),
          };
        }
        return state.company;
      }
      if (url === "/api/v2/companies/cmp_yk01/merge-suggestions/c3/resolve" && init?.method === "POST") {
        state = {
          ...state,
          merge_suggestions: [],
          contacts: [
            ...state.contacts,
            { contact_id: "c3", display_name: "小赵单证", copy_name: "zhao_doc", is_primary: false },
          ],
        };
        return state;
      }
      if (url === "/api/v2/companies/cmp_yk01/shops" && init?.method === "POST") {
        const body = JSON.parse(String(init.body));
        const shop = {
          shop_id: body.shop_id,
          shop_name: body.shop_name,
          merchant_entity_id: body.merchant_entity_id,
          route_note: body.route_note,
        };
        state = { ...state, shops: [...state.shops, shop] };
        return shop;
      }
      if (url === "/api/v2/companies/cmp_yk01/shipments" && init?.method === "POST") {
        const body = JSON.parse(String(init.body));
        const shp = {
          shipment_id: "shp_2",
          company_id: "cmp_yk01",
          shop_id: body.shop_id || "",
          event_date: "2026-12-14",
          status: body.status,
          order_no: body.order_no,
          channel: body.channel,
          cargo_summary: body.cargo_summary,
          target_warehouse: body.target_warehouse,
          quote_note: body.quote_note,
          evidence_msg_ids: [],
          source: "manual" as const,
          created_at: "2026-12-14T11:00:00Z",
          updated_at: "2026-12-14T11:00:00Z",
        };
        state = { ...state, shipments: [shp, ...state.shipments] };
        return shp;
      }
      return { items: [] };
    });

    const { container } = render(
      <CompanyBentoRoom
        settings={baseSettings}
        companyId="cmp_yk01"
        queueIds={["cmp_yk01", "cmp_other"]}
        revision={1}
        onBack={onBack}
        onNavigateCompany={onNavigateCompany}
        onCompanyDeleted={onCompanyDeleted}
        onOpenChat={onOpenChat}
        notify={notify}
      />,
    );

    // 1. Verify compact header & NO 5-card 2-column Bento grid pileup
    expect(await screen.findByRole("heading", { name: "王总（刀具）" })).toBeTruthy();
    expect(container.querySelector(".bento-grid-layout")).toBeNull();
    expect(screen.getByText(/主营餐厨刀具，每周固定走德国DTM2卡航/)).toBeTruthy();
    expect(screen.getByRole("tab", { name: /备货与待办/ })).toBeTruthy();
    expect(screen.getByRole("tab", { name: /店铺与沟通人/ })).toBeTruthy();

    // Accept AI suggested company name
    await user.click(screen.getByRole("button", { name: "采纳" }));
    expect(await screen.findByRole("heading", { name: "深圳盈客贸易有限公司" })).toBeTruthy();

    // 2. Accept same-group colleague merge suggestion directly from top banner
    expect(screen.getByText(/小赵单证/)).toBeTruthy();
    await user.click(screen.getByRole("button", { name: "并入本公司" }));
    await waitFor(() => {
      expect(requestMock).toHaveBeenCalledWith(
        "/api/v2/companies/cmp_yk01/merge-suggestions/c3/resolve",
        expect.objectContaining({ method: "POST" }),
      );
    });

    // 3. Add a new shipment via clean Modal dialog on default 备货与待办 tab
    await user.click(screen.getByRole("button", { name: /新增备货/ }));
    expect(screen.getByRole("dialog", { name: "新增备货记录" })).toBeTruthy();
    await user.type(screen.getByPlaceholderText("货量与品名摘要 (如 20箱灯具 420KG)"), "30箱不锈钢锅");
    await user.type(screen.getByPlaceholderText("EU-FH单号 (选填)"), "EU-FH2612149999");
    await user.click(screen.getByRole("button", { name: "保存备货" }));
    expect(await screen.findByText("30箱不锈钢锅")).toBeTruthy();

    // 4. Switch to 店铺与沟通人 tab to manage shops & primary logistics contact cleanly
    await user.click(screen.getByRole("tab", { name: /店铺与沟通人/ }));
    expect(screen.getByText("ENT-52088")).toBeTruthy();

    await user.click(screen.getByRole("button", { name: /添加店铺/ }));
    expect(screen.getByRole("dialog", { name: "添加名下店铺" })).toBeTruthy();
    await user.type(screen.getByPlaceholderText("店铺ID (必填)"), "SHOP-8802");
    await user.type(screen.getByPlaceholderText("店铺名称"), "Yingke FR");
    await user.click(screen.getByRole("button", { name: "保存店铺" }));
    expect(await screen.findByText("SHOP-8802")).toBeTruthy();

    await user.click(screen.getByRole("button", { name: "设为主沟通人 小李船务" }));
    await waitFor(() => {
      expect(requestMock).toHaveBeenCalledWith(
        "/api/v2/companies/cmp_yk01",
        expect.objectContaining({
          method: "PATCH",
          body: expect.stringContaining('"primary_contact_id":"c2"'),
        }),
      );
    });

    // 5. Stepper navigates to next company in queue and keeps open chat drawer alive via data-chat-drawer-trigger
    expect(screen.getByRole("button", { name: "下一家" }).closest("[data-chat-drawer-trigger='true']")).not.toBeNull();
    await user.click(screen.getByRole("button", { name: "下一家" }));
    expect(onNavigateCompany).toHaveBeenCalledWith("cmp_other");
  });

  it("preserves intent status when editing quote note only, jumps to evidence_snippet.day on shipment 原文, and supports modal shop edit", async () => {
    const user = userEvent.setup();
    const onOpenChat = vi.fn();
    let state = makeDetailPayload();
    state = {
      ...state,
      shipments: [
        {
          ...state.shipments[0],
          event_date: "2026-12-25",
          evidence_snippet: {
            message_id: "m_name_ev",
            sent_at: "2026-12-10T10:05:00Z",
            day: "2026-12-10",
            sender_name: "王总",
            source_title: "私聊",
            text: "25号准备发18箱",
          },
        },
      ],
    };

    let lastPatchedShipmentBody: Record<string, unknown> | null = null;
    let lastPatchedShopUrl = "";

    requestMock.mockImplementation(async (url: string, init?: RequestInit) => {
      if (url.startsWith("/api/v2/companies/cmp_yk01?")) return state;
      if (url === "/api/v2/companies/cmp_yk01/shipments/shp_1" && init?.method === "PATCH") {
        lastPatchedShipmentBody = JSON.parse(String(init.body));
        return { ...state.shipments[0], ...lastPatchedShipmentBody };
      }
      if (url === "/api/v2/companies/cmp_yk01/shops/SHOP-8801" && init?.method === "PATCH") {
        lastPatchedShopUrl = url;
        return state.shops[0];
      }
      return {};
    });

    render(
      <CompanyBentoRoom
        settings={baseSettings}
        companyId="cmp_yk01"
        queueIds={["cmp_yk01"]}
        revision={1}
        onBack={() => {}}
        onNavigateCompany={() => {}}
        onCompanyDeleted={() => {}}
        onOpenChat={onOpenChat}
        notify={() => {}}
      />,
    );

    await screen.findByRole("heading", { name: "王总（刀具）" });

    // 1. Editing quote_note on an intent row without entering EU-FH order_no must keep status === "intent"!
    await user.click(screen.getByRole("button", { name: "核单/改" }));
    const quoteInput = screen.getByPlaceholderText("报价备注");
    await user.clear(quoteInput);
    await user.type(quoteInput, "16.0/KG优惠价");
    await user.click(screen.getByRole("button", { name: "保存" }));
    expect((lastPatchedShipmentBody as Record<string, unknown> | null)?.status).toBe("intent");

    // 2. Clicking shipment 原文 jumps to evidence_snippet.day ("2026-12-10"), NOT event_date ("2026-12-25")
    const evButtons = screen.getAllByRole("button", { name: "原文" });
    await user.click(evButtons[evButtons.length - 1]);
    expect(onOpenChat).toHaveBeenLastCalledWith(
      expect.objectContaining({ day: "2026-12-10", messageId: "m_name_ev" }),
      "王总（刀具）",
    );

    // 3. Switch to 店铺与沟通人 tab and edit SHOP-8801 via modal
    await user.click(screen.getByRole("tab", { name: /店铺与沟通人/ }));
    await user.click(screen.getByLabelText("编辑店铺 SHOP-8801"));
    expect(screen.getByRole("dialog", { name: /编辑店铺 SHOP-8801/ })).toBeTruthy();
    await user.click(screen.getByRole("button", { name: "保存店铺" }));
    expect(lastPatchedShopUrl).toBe("/api/v2/companies/cmp_yk01/shops/SHOP-8801");
  });

  it("closes foreground modal on Escape without firing background drawer Escape listener, preserves active shopFilter & note draft across reload, resets shShopId, and blocks double-submit", async () => {
    const user = userEvent.setup();
    let state = makeDetailPayload();
    let shipmentPostCount = 0;
    let resolveShipmentPost: ((val: unknown) => void) | null = null;

    requestMock.mockImplementation(async (url: string, init?: RequestInit) => {
      if (url.startsWith("/api/v2/companies/cmp_yk01?")) return state;
      if (url === "/api/v2/companies/cmp_yk01/shipments" && init?.method === "POST") {
        shipmentPostCount += 1;
        return await new Promise((resolve) => {
          resolveShipmentPost = (val) => {
            state = {
              ...state,
              shipments: [
                {
                  shipment_id: `shp_new_${shipmentPostCount}`,
                  company_id: "cmp_yk01",
                  shop_id: JSON.parse(String(init.body)).shop_id || "",
                  event_date: "2026-12-14",
                  status: "intent",
                  order_no: "",
                  channel: "卡航",
                  cargo_summary: JSON.parse(String(init.body)).cargo_summary,
                  target_warehouse: "",
                  quote_note: "",
                  evidence_msg_ids: [],
                  source: "manual",
                  created_at: "2026-12-14T11:00:00Z",
                  updated_at: "2026-12-14T11:00:00Z",
                },
                ...state.shipments,
              ],
            };
            resolve(val);
          };
        });
      }
      return {};
    });

    const { rerender } = render(
      <CompanyBentoRoom
        settings={baseSettings}
        companyId="cmp_yk01"
        queueIds={["cmp_yk01"]}
        revision={1}
        onBack={() => {}}
        onNavigateCompany={() => {}}
        onCompanyDeleted={() => {}}
        onOpenChat={() => {}}
        notify={() => {}}
      />,
    );

    await screen.findByRole("heading", { name: "王总（刀具）" });

    // 1. Select shopFilter "Yingke Kitchen DE"
    const shipmentsSection = screen.getByLabelText("公司备货记录");
    const shopFilterBtn = within(shipmentsSection).getByRole("button", { name: "Yingke Kitchen DE" });
    await user.click(shopFilterBtn);
    expect(shopFilterBtn.className).toContain("is-active");

    // 2. Open note modal, edit draft, trigger background revision bump -> draft & shopFilter MUST survive!
    await user.click(screen.getByLabelText("编辑人工备注"));
    const noteDialog = screen.getByRole("dialog", { name: "编辑人工备注" });
    const noteArea = within(noteDialog).getByPlaceholderText("输入人工长期备注…");
    await user.clear(noteArea);
    await user.type(noteArea, "正在编辑未保存的备注草稿");

    rerender(
      <CompanyBentoRoom
        settings={baseSettings}
        companyId="cmp_yk01"
        queueIds={["cmp_yk01"]}
        revision={2}
        onBack={() => {}}
        onNavigateCompany={() => {}}
        onCompanyDeleted={() => {}}
        onOpenChat={() => {}}
        notify={() => {}}
      />,
    );
    await waitFor(() => {
      expect(requestMock).toHaveBeenCalledTimes(2);
    });
    expect((noteArea as HTMLTextAreaElement).value).toBe("正在编辑未保存的备注草稿");

    // 3. Pressing Escape closes foreground modal and stops propagation so background drawer listener does NOT fire
    const bgDrawerEscapeSpy = vi.fn();
    window.addEventListener("keydown", bgDrawerEscapeSpy);
    try {
      await user.keyboard("{Escape}");
      expect(screen.queryByRole("dialog", { name: "编辑人工备注" })).toBeNull();
      expect(bgDrawerEscapeSpy).not.toHaveBeenCalled();
    } finally {
      window.removeEventListener("keydown", bgDrawerEscapeSpy);
    }

    // Active shopFilter is still preserved after background revision reload!
    expect(
      within(screen.getByLabelText("公司备货记录")).getByRole("button", { name: "Yingke Kitchen DE" })
        .className,
    ).toContain("is-active");

    // 4. Open 新增备货记录 modal, select shop SHOP-8801, rapid double-click 保存备货 -> only 1 POST sent
    await user.click(screen.getByRole("button", { name: /新增备货/ }));
    const shDialog = screen.getByRole("dialog", { name: "新增备货记录" });
    await user.click(within(shDialog).getByRole("button", { name: "Yingke Kitchen DE" }));
    await user.type(within(shDialog).getByPlaceholderText("货量与品名摘要 (如 20箱灯具 420KG)"), "12箱电水壶");

    const saveBtn = within(shDialog).getByRole("button", { name: "保存备货" });
    fireEvent.click(saveBtn);
    fireEvent.click(saveBtn);
    expect(shipmentPostCount).toBe(1);

    (resolveShipmentPost as ((val: unknown) => void) | null)?.({});
    await waitFor(() => {
      expect(screen.queryByRole("dialog", { name: "新增备货记录" })).toBeNull();
    });

    // Reopening 新增备货记录 resets shShopId to "" ("不限店铺" active)
    await user.click(screen.getByRole("button", { name: /新增备货/ }));
    const reopenedDialog = screen.getByRole("dialog", { name: "新增备货记录" });
    expect(within(reopenedDialog).getByRole("button", { name: "不限店铺" }).className).toContain("is-active");
  });

  it("renders connected 4-step stage pipeline + separated 暂缓 button, decouples Todos from Follow-up Timeline with modals, and navigates back if unbinding last contact deletes company", async () => {
    const user = userEvent.setup();
    const onCompanyDeleted = vi.fn();
    let state = makeDetailPayload();
    let lastTodoPatchBody: Record<string, unknown> | null = null;

    requestMock.mockImplementation(async (url: string, init?: RequestInit) => {
      if (url.startsWith("/api/v2/companies/cmp_yk01?")) return state;
      if (url === "/api/v2/companies/cmp_yk01/todos" && init?.method === "POST") {
        const body = JSON.parse(String(init.body));
        state = {
          ...state,
          todos: [
            {
              todo_id: "ctd_new",
              company_id: "cmp_yk01",
              contact_id: null,
              contact_name: "",
              kind: "manual",
              title: body.title,
              reason: body.reason || "",
              due_date: body.due_date,
              status: "open",
              source: "manual",
              evidence_msg_id: null,
              evidence_snippet: null,
              completion_note: "",
              created_at: "2026-12-16T01:00:00Z",
              updated_at: "2026-12-16T01:00:00Z",
              completed_at: null,
            },
            ...state.todos,
          ],
        };
        return state.todos[0];
      }
      if (url === "/api/v2/companies/cmp_yk01/logs" && init?.method === "POST") {
        const body = JSON.parse(String(init.body));
        state = {
          ...state,
          logs: [
            {
              id: 2,
              action_type: body.action_type || "check_in",
              stage_before: "",
              stage_after: "",
              note: body.note,
              next_follow_up_at: null,
              created_at: "2026-12-16T02:00:00Z",
            },
            ...state.logs,
          ],
        };
        return state.logs[0];
      }
      if (url === "/api/v2/company-todos/ctd_1" && init?.method === "PATCH") {
        lastTodoPatchBody = JSON.parse(String(init.body));
        state = {
          ...state,
          todos: state.todos.map((td) =>
            td.todo_id === "ctd_1" ? { ...td, status: "done" as const } : td,
          ),
          logs: [
            {
              id: 3,
              action_type: "check_in",
              stage_before: "",
              stage_after: "",
              note: `完成待办：${String(lastTodoPatchBody?.completion_note || "")}`,
              next_follow_up_at: null,
              created_at: "2026-12-16T03:00:00Z",
            },
            ...state.logs,
          ],
        };
        return state.todos[0];
      }
      if (url.startsWith("/api/v2/companies/cmp_yk01/contacts/c1") && init?.method === "DELETE") {
        return { company_deleted: true, company_id: "cmp_yk01" };
      }
      return {};
    });

    const { container } = render(
      <CompanyBentoRoom
        settings={baseSettings}
        companyId="cmp_yk01"
        queueIds={["cmp_yk01"]}
        revision={1}
        onBack={() => {}}
        onNavigateCompany={() => {}}
        onCompanyDeleted={onCompanyDeleted}
        onOpenChat={() => {}}
        notify={() => {}}
      />,
    );

    await screen.findByRole("heading", { name: "王总（刀具）" });

    // 1. Connected 4-step stage funnel pipeline + separated 暂缓 button
    const stagePipeline = container.querySelector(".crm-stage-pipeline");
    expect(stagePipeline).toBeTruthy();
    expect(container.querySelectorAll(".crm-stage-arrow").length).toBe(3);
    expect(container.querySelector(".crm-stage-step.is-current")?.textContent).toContain("报价促单");
    expect(container.querySelectorAll(".crm-stage-step.is-passed").length).toBe(2);
    expect(container.querySelector(".crm-stage-pause-btn")?.textContent).toContain("暂缓");

    // 2. No permanent inline todo creation form clutter; dedicated Todo & Timeline columns exist
    expect(screen.queryByPlaceholderText(/快速新增跟进待办/)).toBeNull();
    const todoRegion = screen.getByLabelText("当前跟进待办");
    const logRegion = screen.getByLabelText("历史跟进流水");
    expect(within(todoRegion).getByText("确认18箱刀具周五卡航锁舱")).toBeTruthy();
    expect(within(todoRegion).getByText(/已报16\.5\/KG，待客户发箱单/)).toBeTruthy();
    expect(within(logRegion).getByText("首单报价已发送")).toBeTruthy();

    // 3. Create Todo via clean modal
    await user.click(within(todoRegion).getByRole("button", { name: /新建待办/ }));
    const todoModal = screen.getByRole("dialog", { name: "新建跟进待办" });
    await user.type(within(todoModal).getByPlaceholderText(/例如：周五核对箱单/), "核对下周英国海运舱位");
    await user.click(within(todoModal).getByRole("button", { name: "保存待办" }));
    expect(await screen.findByText("核对下周英国海运舱位")).toBeTruthy();

    // 4. Create Follow-up Log via clean modal
    await user.click(within(logRegion).getByRole("button", { name: /记流水/ }));
    const logModal = screen.getByRole("dialog", { name: "记录跟进流水" });
    await user.type(within(logModal).getByPlaceholderText(/记录本次沟通结论/), "电话确认客户周五备好箱单");
    await user.click(within(logModal).getByRole("button", { name: "保存流水" }));
    expect(await within(logRegion).findByText("电话确认客户周五备好箱单")).toBeTruthy();

    // 5. Complete existing todo with completion note -> syncs to timeline
    await user.click(within(todoRegion).getByRole("button", { name: "完成并记流水 确认18箱刀具周五卡航锁舱" }));
    const doneModal = screen.getByRole("dialog", { name: "完成待办并记流水" });
    await user.type(within(doneModal).getByPlaceholderText(/选填：补充一句沟通结果/), "已锁定周五卡航舱位");
    await user.click(within(doneModal).getByRole("button", { name: "确认完成" }));
    expect(lastTodoPatchBody).toMatchObject({ status: "done", completion_note: "已锁定周五卡航舱位" });

    // 6. Unbinding last contact when backend returns company_deleted=true triggers onCompanyDeleted
    await user.click(screen.getByRole("tab", { name: /店铺与沟通人/ }));
    const unbindBtns = screen.getAllByRole("button", { name: "解绑" });
    await user.click(unbindBtns[0]);
    await waitFor(() => {
      expect(onCompanyDeleted).toHaveBeenCalledWith("cmp_yk01");
    });
  });

  it("restores previous funnel stage from stage_change log when resuming from 暂缓 and yields Escape if calendar modal is open on top", async () => {
    const user = userEvent.setup();
    let state = makeDetailPayload();
    state = {
      ...state,
      company: { ...state.company, stage: "暂缓" },
      logs: [
        {
          id: 99,
          action_type: "stage_change",
          stage_before: "报价促单",
          stage_after: "暂缓",
          note: "阶段变更：报价促单 → 暂缓",
          next_follow_up_at: null,
          created_at: "2026-12-15T09:00:00Z",
        },
        ...state.logs,
      ],
    };
    let lastPatchedStage = "";

    requestMock.mockImplementation(async (url: string, init?: RequestInit) => {
      if (url.startsWith("/api/v2/companies/cmp_yk01?")) return state;
      if (url === "/api/v2/companies/cmp_yk01" && init?.method === "PATCH") {
        const body = JSON.parse(String(init.body));
        if (body.stage) {
          lastPatchedStage = body.stage;
          state = { ...state, company: { ...state.company, stage: body.stage } };
        }
        return state;
      }
      return {};
    });

    const { container } = render(
      <CompanyBentoRoom
        settings={baseSettings}
        companyId="cmp_yk01"
        queueIds={["cmp_yk01"]}
        revision={1}
        onBack={() => {}}
        onNavigateCompany={() => {}}
        onCompanyDeleted={() => {}}
        onOpenChat={() => {}}
        notify={() => {}}
      />,
    );

    await screen.findByRole("heading", { name: "王总（刀具）" });

    // While paused, prior progress up to 报价促单 stays visually indicated
    expect(container.querySelector(".crm-stage-step.is-paused-anchor")?.textContent).toContain("报价促单");
    expect(container.querySelectorAll(".crm-stage-step.is-passed").length).toBe(2);

    // Toggling 暂缓 off resumes to 报价促单 (not hardcoded 需求沟通!)
    await user.click(screen.getByRole("button", { name: "暂缓" }));
    await waitFor(() => {
      expect(lastPatchedStage).toBe("报价促单");
    });

    // If a CompanyBentoRoom modal AND top-level .crm-calendar-modal exist simultaneously, Escape yields to .crm-calendar-modal
    await user.click(screen.getByLabelText("编辑人工备注"));
    expect(screen.getByRole("dialog", { name: "编辑人工备注" })).toBeTruthy();
    const fakeCal = document.createElement("div");
    fakeCal.className = "crm-calendar-modal";
    document.body.appendChild(fakeCal);
    try {
      await user.keyboard("{Escape}");
      expect(screen.getByRole("dialog", { name: "编辑人工备注" })).toBeTruthy();
    } finally {
      fakeCal.remove();
    }
  });

  it("opens 编辑常用备货画像 modal with 5 standardized fields and patches company cargo profile", async () => {
    const user = userEvent.setup();
    let state = makeDetailPayload();
    let patchedCargo: Record<string, unknown> | null = null;

    requestMock.mockImplementation(async (url: string, init?: RequestInit) => {
      if (url.startsWith("/api/v2/companies/cmp_yk01?")) return state;
      if (url === "/api/v2/companies/cmp_yk01" && init?.method === "PATCH") {
        patchedCargo = JSON.parse(String(init.body));
        return state.company;
      }
      return {};
    });

    const { rerender } = render(
      <CompanyBentoRoom
        settings={baseSettings}
        companyId="cmp_yk01"
        queueIds={["cmp_yk01", "cmp_yk02"]}
        revision={1}
        onBack={() => {}}
        onNavigateCompany={() => {}}
        onCompanyDeleted={() => {}}
        onOpenChat={() => {}}
        notify={() => {}}
      />,
    );

    await screen.findByRole("heading", { name: "王总（刀具）" });
    await user.click(screen.getByRole("button", { name: /备货画像/ }));
    const modal = screen.getByRole("dialog", { name: "编辑常用备货画像" });
    await user.type(within(modal).getByPlaceholderText(/如：德国 DTM2/), "德国 DTM2");
    await user.type(within(modal).getByPlaceholderText(/如：海运包税/), "卡航包税");
    await user.type(within(modal).getByPlaceholderText(/如：除湿器/), "不锈钢刀具");
    await user.click(within(modal).getByRole("button", { name: "保存画像" }));
    await waitFor(() => {
      expect(patchedCargo).toEqual({
        account_id: "acc1",
        target_markets: "德国 DTM2",
        preferred_channels: "卡航包税",
        cargo_category: "不锈钢刀具",
      });
    });

    // Reopen modal and switch companyId -> modal MUST close automatically so stale draft cannot leak
    await user.click(screen.getByRole("button", { name: /备货画像/ }));
    expect(screen.getByRole("dialog", { name: "编辑常用备货画像" })).toBeTruthy();
    rerender(
      <CompanyBentoRoom
        settings={baseSettings}
        companyId="cmp_yk02"
        queueIds={["cmp_yk01", "cmp_yk02"]}
        revision={1}
        onBack={() => {}}
        onNavigateCompany={() => {}}
        onCompanyDeleted={() => {}}
        onOpenChat={() => {}}
        notify={() => {}}
      />,
    );
    await waitFor(() => {
      expect(screen.queryByRole("dialog", { name: "编辑常用备货画像" })).toBeNull();
    });
  });
});
