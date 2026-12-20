import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { App } from "./App";

describe("App 半托头程CRM branding, Temu mark, and 4-tab main navigation", () => {
  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it("renders Temu logo mark, 半托头程CRM brand title, 4 sidebar tabs, and clean cross-tab return navigation", async () => {
    const user = userEvent.setup();
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      if (url.startsWith("/api/settings")) {
        return new Response(
          JSON.stringify({
            account_id: "wxid_test",
            version: 1,
            preferences: { appearance: "light", reduce_motion: true },
            model: { state: "unconfigured", model_id: null, connection_state: "not_checked" },
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.startsWith("/api/operations")) {
        return new Response(JSON.stringify({ items: [] }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (url.startsWith("/api/v2/pipeline/")) {
        return new Response(
          JSON.stringify({ enabled: true, running: false, completed_seq: 0, progress_text: "" }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.startsWith("/api/v2/todos/feed")) {
        return new Response(
          JSON.stringify({
            today: "2026-12-15",
            total: 1,
            counts: { immediate: 1, quoting: 0, verify: 0, planned: 0 },
            items: [
              {
                todo_id: "ctd_1",
                company_id: "cmp_yk01",
                company_name: "深圳盈客贸易",
                company_stage: "报价促单",
                primary_contact_name: "王总",
                contact_id: "c1",
                contact_name: "王总",
                kind: "reply_inquiry",
                title: "回复18箱刀具卡航报价",
                reason: "客户询问德国卡航价格",
                due_date: "2026-12-15",
                status: "open",
                source: "ai",
                evidence_msg_id: null,
                evidence_snippet: null,
                completion_note: "",
                bucket: "immediate",
                is_overdue: false,
                created_at: "2026-12-15T08:00:00Z",
                updated_at: "2026-12-15T08:00:00Z",
                completed_at: null,
              },
            ],
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.startsWith("/api/v2/companies/cmp_yk01")) {
        return new Response(
          JSON.stringify({
            company: {
              company_id: "cmp_yk01",
              company_name: "深圳盈客贸易",
              name_confirmed: true,
              ai_suggested_name: "",
              name_evidence_msg_id: null,
              primary_contact_id: "c1",
              primary_contact_name: "王总",
              primary_contact_copy: "wang_yk",
              contact_count: 1,
              shop_count: 1,
              shops_preview: [],
              stage: "报价促单",
              stage_locked: false,
              rolling_memory: "主营餐厨刀具",
              manual_note: "",
              ordered_shipment_count: 1,
              intent_shipment_count: 0,
              total_shipment_count: 1,
              latest_shipment_summary: "卡航 · 18箱刀具",
              open_todo_count: 1,
              top_todo_title: "回复18箱刀具卡航报价",
              top_todo_due_date: "2026-12-15",
              merge_suggestions_count: 0,
              last_message_at: "2026-12-15T08:00:00Z",
              last_analyzed_at: "2026-12-15T08:00:00Z",
              updated_at: "2026-12-15T08:00:00Z",
            },
            contacts: [{ contact_id: "c1", display_name: "王总", copy_name: "wang_yk", is_primary: true }],
            merge_suggestions: [],
            shops: [],
            shipments: [],
            todos: [],
            logs: [],
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.startsWith("/api/v2/companies?")) {
        return new Response(
          JSON.stringify({
            funnel_counts: { 新建联: 0, 需求沟通: 0, 报价促单: 1, 已下单: 0, 暂缓: 0 },
            total: 1,
            items: [
              {
                company_id: "cmp_yk01",
                company_name: "深圳盈客贸易",
                name_confirmed: true,
                ai_suggested_name: "",
                name_evidence_msg_id: null,
                primary_contact_id: "c1",
                primary_contact_name: "王总",
                primary_contact_copy: "wang_yk",
                contact_count: 1,
                shop_count: 1,
                shops_preview: [],
                stage: "报价促单",
                stage_locked: false,
                rolling_memory: "主营餐厨刀具",
                manual_note: "",
                ordered_shipment_count: 1,
                intent_shipment_count: 0,
                total_shipment_count: 1,
                latest_shipment_summary: "卡航 · 18箱刀具",
                open_todo_count: 1,
                top_todo_title: "回复18箱刀具卡航报价",
                top_todo_due_date: "2026-12-15",
                merge_suggestions_count: 0,
                last_message_at: "2026-12-15T08:00:00Z",
                last_analyzed_at: "2026-12-15T08:00:00Z",
                updated_at: "2026-12-15T08:00:00Z",
              },
            ],
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      return new Response(JSON.stringify({ items: [] }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    });

    const { container } = render(<App />);
    const brandTitle = await screen.findByText("半托头程CRM");
    expect(brandTitle.tagName).toBe("STRONG");
    expect(screen.queryByText("EU Desk")).toBeNull();

    const logoMark = container.querySelector('.ag-logo-mark[data-brand-mark="TEMU"]');
    expect(logoMark).not.toBeNull();
    expect(logoMark?.querySelector("svg")).not.toBeNull();

    // Verify 4 top-level sidebar tabs
    const nav = screen.getByRole("navigation", { name: "主导航" });
    expect(nav.textContent).toContain("跟进待办");
    expect(nav.textContent).toContain("公司档案");
    expect(nav.textContent).toContain("联系人身份");
    expect(nav.textContent).toContain("设置");

    // Clicking company link from 跟进待办 jumps to company detail; opening 聊天原文 then switching tabs auto-closes drawer
    await user.click(await screen.findByRole("button", { name: /深圳盈客贸易/ }));
    expect(await screen.findByRole("heading", { name: "深圳盈客贸易" })).toBeTruthy();
    await user.click(screen.getByRole("button", { name: /聊天原文/ }));
    expect(screen.getByLabelText(/微信沟通原文/)).toBeTruthy();
    await user.click(screen.getByRole("button", { name: "跟进待办" }));
    expect(screen.queryByLabelText(/微信沟通原文/)).toBeNull();

    // Re-enter company detail from 跟进待办 to verify back button also returns cleanly
    await user.click(await screen.findByRole("button", { name: /深圳盈客贸易/ }));
    expect(await screen.findByRole("heading", { name: "深圳盈客贸易" })).toBeTruthy();
    const backToTodos = screen.getByRole("button", { name: /返回跟进待办/ });
    await user.click(backToTodos);
    expect(await screen.findByText("回复18箱刀具卡航报价")).toBeTruthy();

    // Switching to 公司档案 tab renders structured CRM table instead of card grid + animated pill indicator
    await user.click(screen.getByRole("button", { name: "公司档案" }));
    expect(await screen.findByRole("table", { name: "公司档案列表" })).toBeTruthy();
    expect(container.querySelector(".bento-company-grid")).toBeNull();
    expect(container.querySelector(".crm-tab-active-pill")).not.toBeNull();

    // Collapsible left sidebar toggles cleanly, persists in localStorage, and keeps nav items accessible
    const collapseBtn = screen.getByRole("button", { name: "收起侧边栏" });
    await user.click(collapseBtn);
    expect(container.querySelector(".app-shell.is-sidebar-collapsed")).not.toBeNull();
    expect(localStorage.getItem("eu-desk-sidebar-collapsed")).toBe("1");
    expect(screen.getByRole("button", { name: "跟进待办" })).toBeTruthy();

    const expandBtn = screen.getByRole("button", { name: "展开侧边栏" });
    await user.click(expandBtn);
    expect(container.querySelector(".app-shell.is-sidebar-collapsed")).toBeNull();
    expect(localStorage.getItem("eu-desk-sidebar-collapsed")).toBe("0");
  });

  it("preserves active tab (e.g. 报价与核单), search query, and scroll position when returning from CompanyBentoRoom to 跟进待办 or 公司档案", async () => {
    const user = userEvent.setup();
    const scrollCalls: Array<[number, number]> = [];
    vi.spyOn(window, "scrollTo").mockImplementation(((x: number | ScrollToOptions, y?: number) => {
      if (typeof x === "object" && x !== null) {
        scrollCalls.push([Number(x.left ?? 0), Number(x.top ?? 0)]);
      } else {
        scrollCalls.push([Number(x ?? 0), Number(y ?? 0)]);
      }
    }) as typeof window.scrollTo);

    const makeCompanyDetail = (id: string, name: string, contactName: string) => ({
      company: {
        company_id: id,
        company_name: name,
        name_confirmed: true,
        ai_suggested_name: "",
        name_evidence_msg_id: null,
        primary_contact_id: `c_${id}`,
        primary_contact_name: contactName,
        primary_contact_copy: contactName,
        contact_count: 1,
        shop_count: 0,
        shops_preview: [],
        stage: "报价促单",
        stage_locked: false,
        rolling_memory: "德国空运询价中",
        manual_note: "",
        ordered_shipment_count: 0,
        intent_shipment_count: 0,
        total_shipment_count: 0,
        latest_shipment_summary: "",
        open_todo_count: 1,
        top_todo_title: `跟进${name}德国发货信息`,
        top_todo_due_date: "2026-12-14",
        merge_suggestions_count: 0,
        last_message_at: "2026-12-14T08:00:00Z",
        last_analyzed_at: "2026-12-14T08:00:00Z",
        updated_at: "2026-12-14T08:00:00Z",
      },
      contacts: [{ contact_id: `c_${id}`, display_name: contactName, copy_name: contactName, is_primary: true }],
      merge_suggestions: [],
      shops: [],
      shipments: [],
      todos: [],
      logs: [],
    });

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      if (url.startsWith("/api/settings")) {
        return new Response(
          JSON.stringify({
            account_id: "wxid_test",
            version: 1,
            preferences: { appearance: "light", reduce_motion: true },
            model: { state: "unconfigured", model_id: null, connection_state: "not_checked" },
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.startsWith("/api/operations")) {
        return new Response(JSON.stringify({ items: [] }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (url.startsWith("/api/v2/pipeline/")) {
        return new Response(
          JSON.stringify({ enabled: true, running: false, completed_seq: 0, progress_text: "" }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.startsWith("/api/v2/todos/feed")) {
        return new Response(
          JSON.stringify({
            today: "2026-12-18",
            total: 3,
            counts: { immediate: 1, quoting: 2, verify: 0, planned: 0 },
            items: [
              {
                todo_id: "ctd_urgent",
                company_id: "cmp_zelz",
                company_name: "Zelz",
                company_stage: "需求沟通",
                primary_contact_name: "Zelz",
                contact_id: "c_zelz",
                contact_name: "Zelz",
                kind: "reply_inquiry",
                title: "回复Zelz英国伯明翰仓疑问",
                reason: "客户私聊待回复",
                due_date: "2026-12-14",
                status: "open",
                source: "ai",
                evidence_msg_id: null,
                evidence_snippet: null,
                completion_note: "",
                bucket: "immediate",
                is_overdue: true,
                created_at: "2026-12-14T08:00:00Z",
                updated_at: "2026-12-14T08:00:00Z",
                completed_at: null,
              },
              {
                todo_id: "ctd_lin",
                company_id: "cmp_lin",
                company_name: "商家-lin",
                company_stage: "报价促单",
                primary_contact_name: "商家-lin",
                contact_id: "c_lin",
                contact_name: "商家-lin",
                kind: "follow_quote",
                title: "跟进商家补充德国发货信息",
                reason: "已发信息模版待补充",
                due_date: "2026-12-14",
                status: "open",
                source: "ai",
                evidence_msg_id: null,
                evidence_snippet: null,
                completion_note: "",
                bucket: "quoting",
                is_overdue: true,
                created_at: "2026-12-14T08:00:00Z",
                updated_at: "2026-12-14T08:00:00Z",
                completed_at: null,
              },
              {
                todo_id: "ctd_zq",
                company_id: "cmp_zq",
                company_name: "商家-子乔",
                company_stage: "报价促单",
                primary_contact_name: "商家-子乔",
                contact_id: "c_zq",
                contact_name: "商家-子乔",
                kind: "follow_quote",
                title: "跟进荣达确认下旬英国卡航包税价格",
                reason: "等待下旬运价确认",
                due_date: "2026-12-16",
                status: "open",
                source: "ai",
                evidence_msg_id: null,
                evidence_snippet: null,
                completion_note: "",
                bucket: "quoting",
                is_overdue: true,
                created_at: "2026-12-16T08:00:00Z",
                updated_at: "2026-12-16T08:00:00Z",
                completed_at: null,
              },
            ],
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.startsWith("/api/v2/companies/cmp_lin")) {
        return new Response(JSON.stringify(makeCompanyDetail("cmp_lin", "商家-lin", "商家-lin")), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (url.startsWith("/api/v2/companies/cmp_zq")) {
        return new Response(JSON.stringify(makeCompanyDetail("cmp_zq", "商家-子乔", "商家-子乔")), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (url.startsWith("/api/v2/companies?")) {
        return new Response(
          JSON.stringify({
            funnel_counts: { 新建联: 1, 需求沟通: 0, 报价促单: 2, 已下单: 0, 暂缓: 0 },
            total: 3,
            items: [
              makeCompanyDetail("cmp_lin", "商家-lin", "商家-lin").company,
              makeCompanyDetail("cmp_zq", "商家-子乔", "商家-子乔").company,
              {
                ...makeCompanyDetail("cmp_calm", "Calm.", "Calm.").company,
                stage: "新建联",
              },
            ],
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      return new Response(JSON.stringify({ items: [] }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    });

    const { container } = render(<App />);

    // 1. Default tab starts on 待回复 / 紧急 (1 item), then user switches to 报价与核单 (2 items)
    expect(await screen.findByText("回复Zelz英国伯明翰仓疑问")).toBeTruthy();
    const dealTab = screen.getByRole("tab", { name: /报价与核单/ });
    await user.click(dealTab);
    expect(dealTab.getAttribute("aria-selected")).toBe("true");
    expect(screen.getByText("跟进商家补充德国发货信息")).toBeTruthy();

    // Filter by keyword "商家" and simulate scrolling down to y = 380 before clicking 商家-lin
    const todoSearch = screen.getByLabelText("搜索跟进待办") as HTMLInputElement;
    await user.type(todoSearch, "商家");
    Object.defineProperty(window, "scrollY", { value: 380, configurable: true, writable: true });
    scrollCalls.length = 0;

    await user.click(screen.getByRole("button", { name: /商家-lin/ }));
    expect(await screen.findByRole("heading", { name: "商家-lin" })).toBeTruthy();
    expect(scrollCalls).toContainEqual([0, 0]);

    // 2. Click 返回跟进待办 -> MUST stay on 报价与核单 (NOT reset to 待回复 / 紧急!), keep query "商家", restore scroll 380, and mark anchor card
    Object.defineProperty(window, "scrollY", { value: 0, configurable: true, writable: true });
    scrollCalls.length = 0;
    await user.click(screen.getByRole("button", { name: /返回跟进待办/ }));

    const restoredDealTab = await screen.findByRole("tab", { name: /报价与核单/ });
    expect(restoredDealTab.getAttribute("aria-selected")).toBe("true");
    expect(screen.getByRole("tab", { name: /待回复 \/ 紧急/ }).getAttribute("aria-selected")).toBe("false");
    expect((screen.getByLabelText("搜索跟进待办") as HTMLInputElement).value).toBe("商家");
    expect(screen.getByText("跟进商家补充德国发货信息")).toBeTruthy();
    expect(container.querySelector('[data-company-id="cmp_lin"].is-return-anchor')).not.toBeNull();
    expect(scrollCalls).toContainEqual([0, 380]);

    // 2b. Re-enter 商家-lin, step via 下一家 to 商家-子乔, then 返回跟进待办 -> stays on 报价与核单 & updates anchor to cmp_zq
    await user.click(screen.getByRole("button", { name: /商家-lin/ }));
    expect(await screen.findByRole("heading", { name: "商家-lin" })).toBeTruthy();
    await user.click(screen.getByRole("button", { name: "下一家" }));
    expect(await screen.findByRole("heading", { name: "商家-子乔" })).toBeTruthy();
    await user.click(screen.getByRole("button", { name: /返回跟进待办/ }));
    expect((await screen.findByRole("tab", { name: /报价与核单/ })).getAttribute("aria-selected")).toBe("true");
    expect(container.querySelector('[data-company-id="cmp_zq"].is-return-anchor')).not.toBeNull();

    // 3. Same guarantee on 公司档案: filter stage 报价促单 + search "lin" + scroll 240 -> enter detail -> 返回公司档案 preserves all three
    await user.click(screen.getByRole("button", { name: "公司档案" }));
    expect(await screen.findByRole("table", { name: "公司档案列表" })).toBeTruthy();
    const archiveStageBtn = screen.getByRole("tab", { name: /报价促单/ });
    await user.click(archiveStageBtn);
    expect(archiveStageBtn.className).toContain("is-active");
    await user.type(screen.getByLabelText("搜索公司档案"), "lin");
    Object.defineProperty(window, "scrollY", { value: 240, configurable: true, writable: true });

    await user.click(screen.getByRole("button", { name: "商家-lin" }));
    expect(await screen.findByRole("heading", { name: "商家-lin" })).toBeTruthy();

    scrollCalls.length = 0;
    await user.click(screen.getByRole("button", { name: /返回公司档案/ }));
    expect(await screen.findByRole("table", { name: "公司档案列表" })).toBeTruthy();
    expect(screen.getByRole("tab", { name: /报价促单/ }).className).toContain("is-active");
    expect((screen.getByLabelText("搜索公司档案") as HTMLInputElement).value).toBe("lin");
    expect(container.querySelector('tr[data-company-id="cmp_lin"].is-return-anchor')).not.toBeNull();
    expect(scrollCalls).toContainEqual([0, 240]);
  });
});
