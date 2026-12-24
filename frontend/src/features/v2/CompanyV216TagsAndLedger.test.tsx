import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { AppSettings } from "../../api/types";

const requestMock = vi.fn();

vi.mock("../../api/client", async () => {
  const actual = await vi.importActual<typeof import("../../api/client")>("../../api/client");
  return {
    ...actual,
    request: (...args: unknown[]) => requestMock(...args),
  };
});

import { CompanyBentoRoom } from "./CompanyBentoRoom";

const testSettings: AppSettings = {
  account_id: "cloud_shared",
  run_mode: "cloud",
  cloud_user: {
    user_id: "u_admin",
    username: "admin",
    display_name: "系统管理员",
    role: "admin",
    allowed_regions: ["eu", "us"],
    active: true,
  },
  bound_collectors: [],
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

describe("v2.1.16 CompanyBentoRoom habitual+latest tags & redesigned MemoryLedgerDrawer", () => {
  beforeEach(() => {
    requestMock.mockReset();
  });

  afterEach(() => {
    cleanup();
  });

  it("displays both 常用 and 最新 cargo tags alongside AI识别公司名, and manages 常用提货信息 in MemoryLedgerDrawer without dev jargon", async () => {
    const user = userEvent.setup();
    const notify = vi.fn();
    let lastMemoryPatch: Record<string, unknown> | null = null;

    requestMock.mockImplementation(async (url: string, init?: RequestInit) => {
      if (url.startsWith("/api/v2/companies/cmp_jk?")) {
        return {
          company: {
            company_id: "cmp_jk",
            company_name: "陈小姐CICI",
            region: "eu",
            name_confirmed: false,
            ai_suggested_name: "深圳钧坤科技有限公司",
            name_evidence_msg_id: "m_early_intro",
            primary_contact_id: "c_cici",
            primary_contact_name: "陈小姐CICI",
            primary_contact_copy: "c_cici",
            contact_count: 1,
            shop_count: 0,
            shops_preview: [],
            stage: "已下单",
            stage_locked: false,
            rolling_memory: "【最新动态】12-23新增波兰HiPark仓26箱400KG竹木制品询卡航价",
            manual_note: "",
            ordered_shipment_count: 2,
            intent_shipment_count: 1,
            total_shipment_count: 3,
            latest_shipment_summary: "卡航 · 26箱400KG 竹木制品",
            cargo_profile: {
              target_markets: "德国",
              preferred_channels: "海运",
              cargo_category: "家居地垫",
              typical_volume: "500KG+",
              latest_quote_summary: "波兰卡航 14.5/kg包税",
            },
            latest_cargo_profile: {
              event_date: "2026-12-23",
              status: "intent",
              target_market: "波兰HiPark仓",
              channel: "卡航",
              cargo_summary: "26箱400KG 竹木制品",
              quote_summary: "14.5/kg包税",
              is_distinct_from_habitual: true,
            },
            open_todo_count: 0,
            top_todo_title: "",
            top_todo_due_date: null,
            merge_suggestions_count: 0,
            last_message_at: "2026-12-23T08:00:00Z",
            last_analyzed_at: "2026-12-23T08:01:00Z",
            updated_at: "2026-12-23T08:01:00Z",
          },
          memory_doc: {
            schema_version: 1,
            profile: {
              pickup_locations: ["广东省东莞市凤岗镇雁田祥新东路28号A栋1楼（王厂长 13800138000）"],
              contact_roles: [{ contact_id: "c_cici", name: "陈小姐CICI", role_note: "头程物流询价与排仓" }],
              cargo_traits: ["内置锂电需MSDS"],
              operation_constraints: ["工厂限进9.6米车", "一般贸易退税报关"],
              target_markets: "德国",
              preferred_channels: "海运",
              cargo_category: "家居地垫",
              typical_volume: "500KG+",
            },
            quote_matrix: [
              { route_key: "PL-HiPark:卡航", quote_text: "14.5/kg包税", quoted_at: "2026-12-23", status: "valid" },
            ],
            active_threads: [],
            recent_outcomes: [],
            ui_digest: "【最新动态】12-23新增波兰HiPark仓26箱400KG竹木制品询卡航价",
          },
          contacts: [
            { contact_id: "c_cici", display_name: "陈小姐CICI", copy_name: "c_cici", is_primary: true },
          ],
          merge_suggestions: [],
          shops: [],
          shipments: [],
          todos: [],
          logs: [],
        };
      }
      if (url === "/api/v2/companies/cmp_jk/memory-doc" && init?.method === "PATCH") {
        lastMemoryPatch = JSON.parse(String(init.body));
        return {
          company_id: "cmp_jk",
          memory_doc: {
            schema_version: 1,
            profile: {
              pickup_locations: (lastMemoryPatch?.pickup_locations as string[]) || [],
              contact_roles: [],
              cargo_traits: ["内置锂电需MSDS"],
              operation_constraints: ["工厂限进9.6米车", "一般贸易退税报关"],
              target_markets: "德国",
              preferred_channels: "海运",
              cargo_category: "家居地垫",
              typical_volume: "500KG+",
            },
            quote_matrix: [],
            active_threads: [],
            recent_outcomes: [],
            ui_digest: "",
          },
        };
      }
      return {};
    });

    render(
      <CompanyBentoRoom
        settings={testSettings}
        companyId="cmp_jk"
        revision={1}
        onBack={vi.fn()}
        onNavigateCompany={vi.fn()}
        onCompanyDeleted={vi.fn()}
        onOpenChat={vi.fn()}
        notify={notify}
      />,
    );

    expect(await screen.findByText("深圳钧坤科技有限公司")).toBeTruthy();

    // Both 常用 and 最新 tag badges and their respective contents are rendered simultaneously
    expect(screen.getByText("常用")).toBeTruthy();
    expect(screen.getByText("德国")).toBeTruthy();
    expect(screen.getByText("海运")).toBeTruthy();
    expect(screen.getByText(/家居地垫/)).toBeTruthy();

    expect(screen.getByText("最新")).toBeTruthy();
    expect(screen.getByText("波兰HiPark仓")).toBeTruthy();
    expect(screen.getByText("卡航")).toBeTruthy();
    expect(screen.getByText(/26箱400KG 竹木制品/)).toBeTruthy();

    // Open MemoryLedgerDrawer
    await user.click(screen.getByRole("button", { name: /记忆账本/ }));
    const dialog = await screen.findByRole("dialog", { name: /记忆账本/ });

    // Developer jargon (< 4.5KB / 复制 JSON) is gone; human-friendly summary copy & 常用提货信息 are shown
    expect(within(dialog).queryByText(/4\.5KB/)).toBeNull();
    expect(within(dialog).queryByText("复制 JSON")).toBeNull();
    expect(within(dialog).getByRole("button", { name: /复制账本摘要/ })).toBeTruthy();
    expect(within(dialog).getByText(/广东省东莞市凤岗镇雁田祥新东路28号A栋1楼/)).toBeTruthy();

    // Add a second pickup location
    const pickupInput = within(dialog).getByLabelText("新增常用提货信息");
    await user.type(pickupInput, "义乌北苑街道秋实路88号（小货自送义乌仓）");
    await user.click(within(dialog).getByRole("button", { name: /添加提货/ }));

    await waitFor(() => {
      expect(lastMemoryPatch).toMatchObject({
        pickup_locations: [
          "广东省东莞市凤岗镇雁田祥新东路28号A栋1楼（王厂长 13800138000）",
          "义乌北苑街道秋实路88号（小货自送义乌仓）",
        ],
      });
    });
  });
});
