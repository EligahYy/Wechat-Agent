import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { AppSettings } from "../../api/types";

const requestMock = vi.fn();

vi.mock("../../api/client", () => ({
  request: (...args: unknown[]) => requestMock(...args),
  messageFor: (err: unknown) => (err instanceof Error ? err.message : String(err)),
}));

import { CompanyArchivePage } from "./CompanyArchivePage";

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

describe("CompanyArchivePage structured CRM table", () => {
  beforeEach(() => {
    requestMock.mockReset();
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it("renders high-density 6-column CRM table with 常用备货信息 column (omitting verbose todo detail text), supports keyboard access & Escape modal close, and intersects visible selection on batch delete", async () => {
    const user = userEvent.setup();
    const onOpenCompany = vi.fn();
    const notify = vi.fn();
    let lastDeletedIds: string[] = [];

    requestMock.mockImplementation(async (url: string, init?: RequestInit) => {
      if (url.startsWith("/api/v2/companies?")) {
        return {
          funnel_counts: { 新建联: 1, 需求沟通: 0, 报价促单: 1, 已下单: 0, 暂缓: 0 },
          total: 2,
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
              contact_count: 2,
              shop_count: 2,
              shops_preview: [{ shop_id: "SHOP-8801", shop_name: "Yingke DE", merchant_entity_id: "", route_note: "常走德国卡航" }],
              stage: "报价促单",
              stage_locked: false,
              rolling_memory: "主营餐厨刀具，每周发德国卡航",
              cargo_profile: {
                target_markets: "德国 DTM2",
                preferred_channels: "卡航包税",
                cargo_category: "餐厨刀具",
                typical_volume: "每周30箱",
                latest_quote_summary: "16.5/KG包税",
              },
              manual_note: "",
              ordered_shipment_count: 3,
              intent_shipment_count: 1,
              total_shipment_count: 4,
              latest_shipment_summary: "卡航 · 18箱餐厨刀具",
              cargo_profile_summary: "卡航 · 德国DTM2 · 18箱餐厨刀具 · 16.5/KG ｜ 常走德国卡航",
              open_todo_count: 1,
              top_todo_title: "回复18箱餐厨刀具德国卡航报价",
              top_todo_due_date: "2026-12-15",
              merge_suggestions_count: 0,
              search_text: "深圳盈客贸易 王总 shop-8801",
              last_message_at: "2026-12-15T08:00:00Z",
              last_analyzed_at: "2026-12-15T08:01:00Z",
              updated_at: "2026-12-15T08:01:00Z",
            },
            {
              company_id: "cmp_bogus",
              company_name: "误判货代小刘",
              name_confirmed: false,
              ai_suggested_name: "",
              name_evidence_msg_id: null,
              primary_contact_id: "c_fwd",
              primary_contact_name: "小刘",
              primary_contact_copy: "liu_fwd",
              contact_count: 1,
              shop_count: 0,
              shops_preview: [],
              stage: "新建联",
              stage_locked: false,
              rolling_memory: "",
              manual_note: "",
              ordered_shipment_count: 0,
              intent_shipment_count: 0,
              total_shipment_count: 0,
              latest_shipment_summary: "",
              cargo_profile_summary: "",
              open_todo_count: 0,
              top_todo_title: "",
              top_todo_due_date: null,
              merge_suggestions_count: 0,
              search_text: "误判货代小刘",
              last_message_at: "2026-12-15T07:00:00Z",
              last_analyzed_at: null,
              updated_at: "2026-12-15T07:00:00Z",
            },
          ],
        };
      }
      if (url === "/api/v2/companies/batch-delete" && init?.method === "POST") {
        const parsed = JSON.parse(String(init.body));
        lastDeletedIds = parsed.company_ids;
        return { deleted_count: lastDeletedIds.length, deleted_company_ids: lastDeletedIds };
      }
      return {};
    });

    const { container } = render(
      <CompanyArchivePage
        settings={baseSettings}
        revision={1}
        onOpenCompany={onOpenCompany}
        notify={notify}
      />,
    );

    const table = await screen.findByRole("table", { name: "公司档案列表" });
    expect(table).toBeTruthy();
    expect(container.querySelector(".bento-company-grid")).toBeNull();
    expect(screen.queryByText("种子档案")).toBeNull();

    // Dedicated 常用备货信息 column is shown; verbose todo detail text is NOT shown in archive table
    expect(screen.getByRole("columnheader", { name: "常用备货信息" })).toBeTruthy();
    expect(screen.getByRole("columnheader", { name: "最近互动" })).toBeTruthy();
    expect(container.querySelector(".crm-cargo-structured")).toBeTruthy();
    expect(screen.getByText("德国 DTM2")).toBeTruthy();
    expect(screen.getByText("卡航包税")).toBeTruthy();
    expect(screen.getByText(/餐厨刀具/)).toBeTruthy();
    expect(screen.getByText(/16\.5\/KG包税/)).toBeTruthy();
    expect(screen.queryByText("暂未提炼货盘与常走渠道")).toBeNull();
    expect(screen.queryByText("近期无头程相关有效沟通")).toBeNull();
    expect(screen.getByText("1 待办")).toBeTruthy();
    expect(screen.queryByText(/回复18箱餐厨刀具德国卡航报价/)).toBeNull();

    // Company name is rendered as a keyboard-accessible button inside the row
    const rowTitleBtn = screen.getByRole("button", { name: "深圳盈客贸易" });
    rowTitleBtn.focus();
    await user.keyboard("{Enter}");
    expect(onOpenCompany).toHaveBeenCalledWith("cmp_yk01", ["cmp_yk01", "cmp_bogus"]);

    // Escape dismisses 新建客户公司 modal cleanly without propagating to window listeners
    const bgEscapeSpy = vi.fn();
    window.addEventListener("keydown", bgEscapeSpy);
    try {
      await user.click(screen.getByRole("button", { name: /新建公司/ }));
      expect(screen.getByRole("dialog", { name: "新建客户公司" })).toBeTruthy();
      await user.keyboard("{Escape}");
      expect(screen.queryByRole("dialog", { name: "新建客户公司" })).toBeNull();
      expect(bgEscapeSpy).not.toHaveBeenCalled();
    } finally {
      window.removeEventListener("keydown", bgEscapeSpy);
    }

    // Batch mode: select both, then filter to 新建联 -> batch delete must ONLY delete visible cmp_bogus!
    await user.click(screen.getByRole("button", { name: /批量管理/ }));
    await user.click(screen.getByLabelText("选择公司 深圳盈客贸易"));
    await user.click(screen.getByLabelText("选择公司 误判货代小刘"));
    await user.click(screen.getByRole("tab", { name: /新建联/ }));
    await user.click(screen.getByRole("button", { name: /删除选中 \(1\)/ }));

    await waitFor(() => {
      expect(lastDeletedIds).toEqual(["cmp_bogus"]);
    });
  });
});
