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

  it("splits Todo Stream into 4 scenario tabs (待回复 / 紧急, 报价与核单, 新客破冰, 全部) and executes batch dismiss", async () => {
    const user = userEvent.setup();
    let batchBody: Record<string, unknown> | null = null;

    requestMock.mockImplementation(async (url: string, init?: RequestInit) => {
      if (url.startsWith("/api/v2/todos/feed?")) {
        return {
          today: "2026-12-17",
          total: 3,
          counts: { immediate: 1, quoting: 1, verify: 0, planned: 1 },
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
              due_date: "2026-12-17",
              status: "open",
              source: "ai",
              evidence_msg_id: null,
              evidence_snippet: null,
              completion_note: "",
              bucket: "immediate",
              is_overdue: false,
              created_at: "2026-12-17T01:00:00Z",
              updated_at: "2026-12-17T01:00:00Z",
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
              due_date: "2026-12-16",
              status: "open",
              source: "ai",
              evidence_msg_id: null,
              evidence_snippet: null,
              completion_note: "",
              bucket: "quoting",
              is_overdue: true,
              created_at: "2026-12-16T01:00:00Z",
              updated_at: "2026-12-16T01:00:00Z",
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

    // Default tab is 待回复 / 紧急 -> ONLY renders td_imm, NOT td_quo or td_ice!
    expect(await screen.findByText("回复英国仓换单时效")).toBeTruthy();
    expect(screen.queryByText("跟进德国海运6.3+1报价出单")).toBeNull();
    expect(screen.queryByText("回访Calm.摸底欧区货品")).toBeNull();

    // Switch to 报价与核单 tab
    await user.click(screen.getByRole("tab", { name: /报价与核单/ }));
    expect(screen.getByText("跟进德国海运6.3+1报价出单")).toBeTruthy();
    expect(screen.queryByText("回复英国仓换单时效")).toBeNull();

    // Switch to 新客破冰 tab and batch-dismiss current tab
    await user.click(screen.getByRole("tab", { name: /新客破冰/ }));
    expect(screen.getByText("回访Calm.摸底欧区货品")).toBeTruthy();
    await user.click(screen.getByRole("button", { name: /批量管理/ }));
    await user.click(screen.getByRole("button", { name: /全选当前/ }));
    await user.click(screen.getByRole("button", { name: /批量忽略/ }));
    await waitFor(() => {
      expect(batchBody).toMatchObject({ action: "dismiss", todo_ids: ["td_ice"] });
    });
  });
});
