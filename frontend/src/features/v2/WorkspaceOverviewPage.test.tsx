import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { AppSettings } from "../../api/types";

const requestMock = vi.fn();

vi.mock("../../api/client", () => ({
  request: (...args: unknown[]) => requestMock(...args),
  messageFor: (err: unknown) => (err instanceof Error ? err.message : String(err)),
}));

import { MessageBrowser } from "../messages/MessageBrowser";
import { CompanySearchCombobox } from "./CompanySearchCombobox";
import { WorkspaceOverviewPage } from "./WorkspaceOverviewPage";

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

describe("Dedicated Follow-up Todo Page (WorkspaceOverviewPage), CompanySearchCombobox & compact MessageBrowser", () => {
  beforeEach(() => {
    requestMock.mockReset();
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it("renders MessageBrowser in compact single-column mode when compact=true", async () => {
    requestMock.mockResolvedValue({
      month: "2026-12",
      days: { "2026-12-14": 2 },
      speech_days: { "2026-12-14": 2 },
      latest_day: "2026-12-14",
      earliest_day: "2026-12-14",
      sources: [],
      timezone: "Asia/Shanghai",
      items: [],
      total: 0,
      next_cursor: null,
      previous_cursor: null,
      has_more: false,
    });

    const { container } = render(
      <MessageBrowser contact={{ account_id: "acc1", contact_id: "company:cmp_1" }} revision={1} compact />,
    );
    expect(container.querySelector(".message-browser.is-compact")).toBeTruthy();
    expect(await screen.findByRole("button", { name: /选择日期/ })).toBeTruthy();
  });

  it("filters CompanySearchCombobox options by company name, shop ID, or contact name without native <select>", async () => {
    const user = userEvent.setup();
    const onSelect = vi.fn();

    const { container } = render(
      <CompanySearchCombobox
        ariaLabel="搜索目标公司"
        value=""
        onSelect={onSelect}
        options={[
          {
            id: "cmp_001",
            label: "深圳盈客贸易有限公司",
            sublabel: "主沟通人: 王总 · 2店",
            searchText: "SHOP-8801 ENT-52088 王总",
          },
          {
            id: "cmp_002",
            label: "汕头如庆玩具",
            sublabel: "主沟通人: 张萍 · 1店",
            searchText: "SHOP-9902 张萍",
          },
        ]}
      />,
    );

    expect(container.querySelectorAll("select")).toHaveLength(0);
    const input = screen.getByLabelText("搜索目标公司");
    expect(input.classList.contains("bento-combo-input")).toBe(true);
    await user.click(input);
    const portalMenu = document.body.querySelector(".bento-combo-menu");
    expect(portalMenu).toBeTruthy();
    expect(document.body.querySelectorAll(".bento-combo-opt").length).toBe(2);
    expect(document.body.querySelector(".bento-combo-opt-title")?.textContent).toBe("深圳盈客贸易有限公司");
    await user.type(input, "SHOP-8801");
    expect(screen.queryByText("汕头如庆玩具")).toBeNull();
    await user.click(screen.getByRole("option", { name: /深圳盈客贸易有限公司/ }));
    expect(onSelect).toHaveBeenCalledWith("cmp_001");

    // Verify >30 options keyboard ArrowUp wraps to index 29 (visible cap), not unrendered index 34
    cleanup();
    const manyOpts = Array.from({ length: 35 }, (_, i) => ({
      id: `cmp_${i}`,
      label: `候选公司_${i}`,
    }));
    render(<CompanySearchCombobox ariaLabel="大数据下拉" value="" onSelect={onSelect} options={manyOpts} />);
    const bigInput = screen.getByLabelText("大数据下拉");
    await user.click(bigInput);
    await user.keyboard("{ArrowUp}");
    const highlighted = document.body.querySelector(".bento-combo-opt.is-highlighted .bento-combo-opt-title");
    expect(highlighted?.textContent).toBe("候选公司_29");
  });

  it("renders pure Follow-up Todo Stream without mixed Company Card Library sub-tab and executes inline todo actions", async () => {
    const user = userEvent.setup();
    const onOpenCompany = vi.fn();
    const onPreviewEvidence = vi.fn();
    const notify = vi.fn();

    requestMock.mockImplementation(async (url: string, init?: RequestInit) => {
      if (url.startsWith("/api/v2/todos/feed?")) {
        return {
          today: "2026-12-14",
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
              title: "回复18箱餐厨刀具德国卡航报价",
              reason: "客户 08:00 私聊询问含税特价尚未回复",
              due_date: "2026-12-14",
              status: "open",
              source: "ai",
              evidence_msg_id: "m_c1_priv",
              evidence_snippet: {
                message_id: "m_c1_priv",
                sent_at: "2026-12-14T08:00:00Z",
                day: "2026-12-14",
                sender_name: "王总",
                source_title: "私聊",
                text: "德国卡航18箱刀具能给特价吗？",
              },
              completion_note: "",
              bucket: "immediate",
              is_overdue: false,
              created_at: "2026-12-14T08:01:00Z",
              updated_at: "2026-12-14T08:01:00Z",
              completed_at: null,
            },
          ],
        };
      }
      if (url === "/api/v2/company-todos/ctd_1" && init?.method === "PATCH") {
        return { todo_id: "ctd_1", status: "done" };
      }
      return {};
    });

    render(
      <WorkspaceOverviewPage
        settings={baseSettings}
        revision={1}
        onOpenCompany={onOpenCompany}
        onPreviewEvidence={onPreviewEvidence}
        notify={notify}
      />,
    );

    expect(await screen.findByText("回复18箱餐厨刀具德国卡航报价")).toBeTruthy();
    expect(screen.queryByText("公司卡片库")).toBeNull();
    expect(requestMock).not.toHaveBeenCalledWith(expect.stringMatching(/^\/api\/v2\/companies\?/), expect.anything());

    expect(screen.getByRole("button", { name: /看上下文/ }).getAttribute("data-chat-drawer-trigger")).toBe("true");
    await user.click(screen.getByRole("button", { name: /看上下文/ }));
    expect(onPreviewEvidence).toHaveBeenCalledWith(
      "cmp_yk01",
      "深圳盈客贸易",
      expect.objectContaining({ day: "2026-12-14", messageId: "m_c1_priv" }),
    );

    await user.click(screen.getByRole("button", { name: /深圳盈客贸易/ }));
    expect(onOpenCompany).toHaveBeenCalledWith("cmp_yk01", ["cmp_yk01"]);

    await user.click(screen.getByRole("button", { name: /^完成$/ }));
    await waitFor(() => {
      expect(requestMock).toHaveBeenCalledWith(
        "/api/v2/company-todos/ctd_1",
        expect.objectContaining({ method: "PATCH" }),
      );
    });
  });

  it("splits Todo Stream into 5 tabs (待响应, 报价攻坚, 核单与老客, 破冰与触达, 全部), removes 已排期 toggle, and executes batch dismiss", async () => {
    const user = userEvent.setup();
    let batchBody: Record<string, unknown> | null = null;

    requestMock.mockImplementation(async (url: string, init?: RequestInit) => {
      if (url.startsWith("/api/v2/todos/feed?")) {
        return {
          today: "2026-12-20",
          total: 4,
          counts: { immediate: 1, quoting: 1, verify: 1, planned: 1 },
          items: [
            {
              todo_id: "td_imm",
              company_id: "cmp_1",
              company_name: "紧急询价客户",
              company_stage: "需求沟通",
              primary_contact_name: "张总",
              contact_id: "c1",
              contact_name: "张总",
              kind: "reply_inquiry",
              title: "回复英国仓换单时效",
              reason: "客户群内刚提问",
              due_date: "2026-12-20",
              status: "open",
              source: "ai",
              evidence_msg_id: null,
              evidence_snippet: null,
              completion_note: "",
              bucket: "immediate",
              is_overdue: false,
              created_at: "2026-12-20T01:00:00Z",
              updated_at: "2026-12-20T01:00:00Z",
              completed_at: null,
            },
            {
              todo_id: "td_quo",
              company_id: "cmp_2",
              company_name: "报价锁舱客户",
              company_stage: "报价促单",
              primary_contact_name: "李总",
              contact_id: "c2",
              contact_name: "李总",
              kind: "follow_quote",
              title: "跟进德国海运6.3+1报价出单",
              reason: "已发报价单",
              due_date: "2026-12-19",
              status: "open",
              source: "ai",
              evidence_msg_id: null,
              evidence_snippet: null,
              completion_note: "",
              bucket: "quoting",
              is_overdue: true,
              created_at: "2026-12-19T01:00:00Z",
              updated_at: "2026-12-19T01:00:00Z",
              completed_at: null,
            },
            {
              todo_id: "td_ver",
              company_id: "cmp_4",
              company_name: "复购老客王总",
              company_stage: "已下单",
              primary_contact_name: "王总",
              contact_id: "c4",
              contact_name: "王总",
              kind: "verify_intent",
              title: "核收周五50箱灯具EU-FH平台单号",
              reason: "客户已确认打托",
              due_date: "2026-12-27",
              status: "open",
              source: "ai",
              evidence_msg_id: null,
              evidence_snippet: null,
              completion_note: "",
              bucket: "verify",
              is_overdue: false,
              is_scheduled: true,
              created_at: "2026-12-20T01:00:00Z",
              updated_at: "2026-12-20T01:00:00Z",
              completed_at: null,
            },
            {
              todo_id: "td_ice",
              company_id: "cmp_3",
              company_name: "存量破冰新客",
              company_stage: "新建联",
              primary_contact_name: "Calm.",
              contact_id: "c3",
              contact_name: "Calm.",
              kind: "icebreak",
              title: "回访Calm.摸底欧区货品",
              reason: "存量建联",
              due_date: "2026-12-10",
              status: "open",
              source: "ai",
              evidence_msg_id: null,
              evidence_snippet: null,
              completion_note: "",
              bucket: "planned",
              is_overdue: true,
              created_at: "2026-12-10T01:00:00Z",
              updated_at: "2026-12-10T01:00:00Z",
              completed_at: null,
            },
          ],
        };
      }
      if (url === "/api/v2/company-todos/batch" && init?.method === "POST") {
        batchBody = JSON.parse(String(init.body));
        return { updated_count: 1, action: "dismiss" };
      }
      return {};
    });

    render(
      <WorkspaceOverviewPage
        settings={baseSettings}
        revision={1}
        onOpenCompany={() => {}}
        onPreviewEvidence={() => {}}
        notify={() => {}}
      />,
    );

    // Default tab is 待响应 -> ONLY renders td_imm; NO 已排期 toggle button exists!
    expect(await screen.findByText("回复英国仓换单时效")).toBeTruthy();
    const allTabs = screen.getAllByRole("tab").map((el) => el.textContent || "");
    expect(allTabs[0]).toContain("待响应");
    expect(allTabs[1]).toContain("破冰与触达");
    expect(allTabs[2]).toContain("报价攻坚");
    expect(allTabs[3]).toContain("核单与老客");
    expect(allTabs[4]).toContain("全部");
    expect(screen.queryByRole("button", { name: /已排期/ })).toBeNull();
    expect(screen.queryByText("跟进德国海运6.3+1报价出单")).toBeNull();
    expect(screen.queryByText("核收周五50箱灯具EU-FH平台单号")).toBeNull();

    // Switch to 报价攻坚 tab -> renders td_quo ONLY (NOT td_ver!)
    await user.click(screen.getByRole("tab", { name: /报价攻坚/ }));
    expect(screen.getByText("跟进德国海运6.3+1报价出单")).toBeTruthy();
    expect(screen.queryByText("核收周五50箱灯具EU-FH平台单号")).toBeNull();

    // Switch to 核单与老客 tab -> renders future-dated td_ver inline without needing any scheduled toggle!
    await user.click(screen.getByRole("tab", { name: /核单与老客/ }));
    expect(screen.getByText("核收周五50箱灯具EU-FH平台单号")).toBeTruthy();
    expect(screen.getByText("2026-12-27")).toBeTruthy();
    expect(screen.queryByText("已排期")).toBeNull();

    // Switch to 破冰与触达 tab and batch-dismiss current tab
    await user.click(screen.getByRole("tab", { name: /破冰与触达/ }));
    expect(screen.getByText("回访Calm.摸底欧区货品")).toBeTruthy();
    await user.click(screen.getByRole("button", { name: /批量管理/ }));
    await user.click(screen.getByRole("button", { name: /全选当前/ }));
    await user.click(screen.getByRole("button", { name: /批量忽略/ }));
    await waitFor(() => {
      expect(batchBody).toMatchObject({ action: "dismiss", todo_ids: ["td_ice"] });
    });
  });

  it("renders blocker pills, shows future todos inline below today items, executes 1-click 等价卡, and runs 价卡更新推进 preview+push modal", async () => {
    const user = userEvent.setup();
    const notify = vi.fn();
    let parkedPatchBody: Record<string, unknown> | null = null;
    let pushPostBody: Record<string, unknown> | null = null;

    requestMock.mockImplementation(async (url: string, init?: RequestInit) => {
      if (url.startsWith("/api/v2/todos/feed?")) {
        const baseItem = {
          todo_id: "td_price_blk",
          company_id: "cmp_de01",
          company_name: "深圳德航厨具",
          company_stage: "报价促单",
          primary_contact_name: "王总",
          contact_id: "c_de",
          contact_name: "王总",
          kind: "follow_quote",
          title: "跟进35箱锅具德国卡航报价",
          reason: "已报16.5/kg待确认",
          due_date: "2026-12-20",
          status: "open",
          source: "ai",
          blocker_type: "price",
          blocker_label: "价格不满意",
          blocker_note: "嫌德国卡航16.5/kg偏高，期望15以内",
          followup_mode: "active",
          evidence_msg_id: null,
          evidence_snippet: null,
          completion_note: "",
          bucket: "quoting",
          is_overdue: false,
          is_scheduled: false,
          created_at: "2026-12-20T01:00:00Z",
          updated_at: "2026-12-20T01:00:00Z",
          completed_at: null,
        };
        const schedItem = {
          ...baseItem,
          todo_id: "td_future_1",
          company_id: "cmp_sched02",
          company_name: "宁波排期灯饰",
          title: "下周核对50箱灯具报价",
          blocker_type: "waiting_cargo",
          blocker_label: "等货好/箱单",
          blocker_note: "下周三出箱单",
          due_date: "2026-12-27",
          is_scheduled: true,
        };
        return {
          today: "2026-12-20",
          total: 2,
          scheduled_count: 1,
          price_card_pool_count: 12,
          counts: { immediate: 0, quoting: 2, verify: 0, planned: 0 },
          items: [baseItem, schedItem],
        };
      }
      if (url === "/api/v2/company-todos/td_price_blk" && init?.method === "PATCH") {
        parkedPatchBody = JSON.parse(String(init.body));
        return { todo_id: "td_price_blk", status: "done" };
      }
      if (url.startsWith("/api/v2/campaigns/price-card-preview?")) {
        return {
          unconverted_total: 18,
          eligible_count: 14,
          refresh_existing_count: 2,
          skipped_active_count: 4,
          price_card_pool_count: 12,
        };
      }
      if (url === "/api/v2/campaigns/price-card-push" && init?.method === "POST") {
        pushPostBody = JSON.parse(String(init.body));
        return {
          pushed_count: 14,
          created_count: 12,
          refreshed_count: 2,
          skipped_active_count: 4,
          unconverted_total: 18,
        };
      }
      return {};
    });

    render(
      <WorkspaceOverviewPage
        settings={baseSettings}
        revision={1}
        onOpenCompany={() => {}}
        onPreviewEvidence={() => {}}
        notify={notify}
      />,
    );

    // 1. Auto-selects 报价攻坚 and renders both today + future items inline with structured blocker pill
    expect(await screen.findByText("跟进35箱锅具德国卡航报价")).toBeTruthy();
    expect(screen.getByText("下周核对50箱灯具报价")).toBeTruthy();
    expect(screen.getByText(/价格不满意/)).toBeTruthy();
    expect(screen.getByText(/嫌德国卡航16.5\/kg偏高/)).toBeTruthy();

    // 2. One-click 等价卡 sends park_price_card: true
    await user.click(screen.getAllByRole("button", { name: "等价卡" })[0]);
    await waitFor(() => {
      expect(parkedPatchBody).toEqual({ account_id: "acc1", park_price_card: true });
    });

    // Verify Todo card right-side action buttons are split into primary execution row and secondary snooze/dismiss row
    expect(document.querySelector(".crm-todo-actions-primary")).not.toBeNull();
    expect(document.querySelector(".crm-todo-actions-secondary")).not.toBeNull();

    // 3. Open 价卡更新推进 modal, inspect preview stats, fill price-card note, and execute batch push
    await user.click(screen.getByRole("button", { name: /价卡更新推进/ }));
    const dialog = await screen.findByRole("dialog", { name: /价卡更新推进/ });
    expect(dialog.textContent).toContain("14");
    expect(dialog.textContent).toContain("4");
    await user.type(
      screen.getByPlaceholderText(/如：12月下旬德国卡航特价/),
      "12月下旬德国卡航14.2/kg包税",
    );
    await user.click(screen.getByRole("button", { name: /确认生成价卡待办/ }));
    await waitFor(() => {
      expect(pushPostBody).toEqual({
        account_id: "acc1",
        note: "12月下旬德国卡航14.2/kg包税",
        refresh_existing: false,
      });
    });
  });

  it("normalizes legacy viewState activeTab ('deal' -> 'quoting') cleanly", async () => {
    requestMock.mockResolvedValue({
      today: "2026-12-20",
      total: 1,
      counts: { immediate: 0, quoting: 1, verify: 0, planned: 0 },
      items: [
        {
          todo_id: "td_legacy_deal",
          company_id: "cmp_s1",
          company_name: "报价跟进公司",
          company_stage: "报价促单",
          primary_contact_name: "赵总",
          contact_id: "c_s1",
          contact_name: "赵总",
          kind: "follow_quote",
          title: "兼容旧会话状态恢复到报价攻坚",
          reason: "",
          due_date: "2026-12-20",
          status: "open",
          source: "ai",
          evidence_msg_id: null,
          evidence_snippet: null,
          completion_note: "",
          bucket: "quoting",
          is_overdue: false,
          is_scheduled: false,
          created_at: "2026-12-20T01:00:00Z",
          updated_at: "2026-12-20T01:00:00Z",
          completed_at: null,
        },
      ],
    });

    render(
      <WorkspaceOverviewPage
        settings={baseSettings}
        revision={1}
        viewState={{
          activeTab: "deal" as never,
          userPickedTab: true,
          query: "",
          scrollY: 0,
          anchorCompanyId: null,
          steppedInDetail: false,
          cachedFeed: null,
        }}
        onOpenCompany={() => {}}
        onPreviewEvidence={() => {}}
        notify={() => {}}
      />,
    );

    expect(await screen.findByText("兼容旧会话状态恢复到报价攻坚")).toBeTruthy();
    expect(screen.getByRole("tab", { name: /报价攻坚/ }).getAttribute("aria-selected")).toBe("true");
  });

  it("copies primary contact WeChat search name in 1 click directly from Todo card without opening company detail", async () => {
    const user = userEvent.setup();
    const onOpenCompany = vi.fn();
    const notify = vi.fn();
    const writeTextMock = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText: writeTextMock },
      configurable: true,
    });

    requestMock.mockResolvedValue({
      today: "2026-12-20",
      total: 1,
      scheduled_count: 0,
      price_card_pool_count: 0,
      counts: { immediate: 1, quoting: 0, verify: 0, planned: 0 },
      items: [
        {
          todo_id: "td_copy_1",
          company_id: "cmp_ysxf",
          company_name: "壹生幸福",
          company_stage: "新建联",
          primary_contact_name: "壹生幸福（胡总）",
          primary_contact_copy: "壹生幸福",
          contact_id: "wxid_ysxf01",
          contact_name: "壹生幸福（胡总）",
          kind: "reply_inquiry",
          title: "跟进回访",
          reason: "",
          due_date: "2026-12-20",
          status: "open",
          source: "ai",
          evidence_msg_id: null,
          evidence_snippet: null,
          completion_note: "",
          bucket: "immediate",
          is_overdue: false,
          is_scheduled: false,
          created_at: "2026-12-20T01:00:00Z",
          updated_at: "2026-12-20T01:00:00Z",
          completed_at: null,
        },
      ],
    });

    render(
      <WorkspaceOverviewPage
        settings={baseSettings}
        revision={1}
        onOpenCompany={onOpenCompany}
        onPreviewEvidence={() => {}}
        notify={notify}
      />,
    );

    expect(await screen.findByText("跟进回访")).toBeTruthy();
    const copyBtn = screen.getByRole("button", { name: "复制主联系人微信" });
    await user.click(copyBtn);

    expect(writeTextMock).toHaveBeenCalledWith("壹生幸福");
    expect(notify).toHaveBeenCalledWith(expect.stringContaining("壹生幸福"));
    expect(onOpenCompany).not.toHaveBeenCalled();
  });

  it("disables duplicate price-card push when all eligible leads are already pushed (eligible_count=0, already_pushed_count=113) unless overwrite checkbox is checked", async () => {
    const user = userEvent.setup();
    let pushBody: Record<string, unknown> | null = null;
    requestMock.mockImplementation(async (url: string, init?: RequestInit) => {
      if (url.startsWith("/api/v2/todos/feed?")) {
        return {
          today: "2026-12-20",
          total: 1,
          price_card_pool_count: 0,
          counts: { immediate: 0, quoting: 0, verify: 0, planned: 1 },
          items: [
            {
              todo_id: "td_camp_1",
              company_id: "cmp_c1",
              company_name: "已触达商家",
              company_stage: "报价促单",
              primary_contact_name: "刘总",
              contact_id: "c1",
              contact_name: "刘总",
              kind: "campaign",
              title: "新价卡触达推进",
              reason: "",
              due_date: "2026-12-20",
              status: "open",
              source: "ai",
              followup_mode: "price_card_pool",
              evidence_msg_id: null,
              evidence_snippet: null,
              completion_note: "",
              bucket: "planned",
              is_overdue: false,
              created_at: "2026-12-20T01:00:00Z",
              updated_at: "2026-12-20T01:00:00Z",
              completed_at: null,
            },
          ],
        };
      }
      if (url.startsWith("/api/v2/campaigns/price-card-preview?")) {
        return {
          unconverted_total: 158,
          eligible_count: 0,
          already_pushed_count: 113,
          refresh_existing_count: 0,
          skipped_active_count: 45,
          price_card_pool_count: 0,
        };
      }
      if (url === "/api/v2/campaigns/price-card-push" && init?.method === "POST") {
        pushBody = JSON.parse(String(init.body));
        return { pushed_count: 113, created_count: 0, refreshed_count: 113, skipped_active_count: 45, unconverted_total: 158 };
      }
      return {};
    });

    render(
      <WorkspaceOverviewPage
        settings={baseSettings}
        revision={1}
        onOpenCompany={() => {}}
        onPreviewEvidence={() => {}}
        notify={() => {}}
      />,
    );

    expect(await screen.findByText("新价卡触达推进")).toBeTruthy();
    expect(document.querySelector(".crm-todo-actions-primary")).not.toBeNull();
    expect(document.querySelector(".crm-todo-actions-secondary")).not.toBeNull();
    expect(screen.queryByRole("button", { name: "等价卡" })).toBeNull();
    const triggerBtn = screen.getByRole("button", { name: /价卡更新推进/ });
    // Badge count 113 is NOT shown on top trigger button once already pushed!
    expect(triggerBtn.textContent).not.toContain("113");

    await user.click(triggerBtn);
    await screen.findByRole("dialog", { name: /价卡更新推进/ });
    const disabledSubmit = await screen.findByRole("button", { name: /当前均已在触达或跟进中/ });
    expect((disabledSubmit as HTMLButtonElement).disabled).toBe(true);

    // Explicitly checking overwrite unlocks push for a newer price-card cycle
    await user.click(screen.getByRole("checkbox"));
    const enabledSubmit = screen.getByRole("button", { name: /确认生成价卡待办 \(113\)/ });
    expect((enabledSubmit as HTMLButtonElement).disabled).toBe(false);
    await user.click(enabledSubmit);
    await waitFor(() => {
      expect(pushBody).toMatchObject({ account_id: "acc1", refresh_existing: true });
    });
  });
});
