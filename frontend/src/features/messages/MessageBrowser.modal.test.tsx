import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { AppSettings } from "../../api/types";

const requestMock = vi.fn();

vi.mock("../../api/client", () => ({
  request: (...args: unknown[]) => requestMock(...args),
  messageFor: (err: unknown) => (err instanceof Error ? err.message : String(err)),
}));

import { CompanyChatDrawer } from "../v2/CompanyChatDrawer";
import { V2IdentityDirectoryPage } from "../v2/V2IdentityDirectoryPage";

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

describe("Anchored Calendar Popover in Chat Drawer & Silent-Contact Toggle in Identity Directory", () => {
  beforeEach(() => {
    requestMock.mockReset();
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it("opens calendar in a nearby anchored popover (no full-screen centered backdrop), isolates Escape across SelectField & drawer, and closes on outside click or date pick", async () => {
    const user = userEvent.setup();
    const onCloseDrawer = vi.fn();

    requestMock.mockImplementation(async (url: string) => {
      if (url.includes("/message-calendar?")) {
        return {
          month: "2026-12",
          days: { "2026-12-08": 3, "2026-12-14": 5 },
          speech_days: { "2026-12-08": 3, "2026-12-14": 5 },
          latest_day: "2026-12-14",
          earliest_day: "2026-12-01",
        };
      }
      return {
        sources: [],
        timezone: "Asia/Shanghai",
        items: [],
        total: 0,
        next_cursor: null,
        previous_cursor: null,
        has_more: false,
      };
    });

    const { container } = render(
      <CompanyChatDrawer
        open
        accountId="acc1"
        companyId="cmp_dmj"
        companyName="商家-武汉大麦佳"
        revision={1}
        onClose={onCloseDrawer}
      />,
    );

    expect(container.querySelector(".message-calendar-column")).toBeNull();

    const pickDateBtn = await screen.findByRole("button", { name: /选择日期/ });
    await user.click(pickDateBtn);

    const calPopover = screen.getByRole("dialog", { name: "选择消息日期" });
    expect(calPopover.classList.contains("crm-calendar-popover")).toBe(true);
    // Must NOT render a full-screen centered modal backdrop!
    expect(document.querySelector(".crm-calendar-backdrop")).toBeNull();
    expect(within(calPopover).getByText("2026年12月")).toBeTruthy();

    // Open Year SelectField inside popover -> pressing Escape closes ONLY the dropdown, keeping calendar popover open!
    const yearCombo = within(calPopover).getByRole("combobox", { name: "年份" });
    await user.click(yearCombo);
    expect(yearCombo.getAttribute("aria-expanded")).toBe("true");
    calPopover.focus();
    await user.keyboard("{Escape}");
    expect(screen.getByRole("dialog", { name: "选择消息日期" })).toBeTruthy();
    expect(yearCombo.getAttribute("aria-expanded")).toBe("false");

    // Pressing Escape again closes ONLY the calendar popover (NOT background CompanyChatDrawer) and restores focus!
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("dialog", { name: "选择消息日期" })).toBeNull();
    expect(onCloseDrawer).not.toHaveBeenCalled();
    expect(document.activeElement).toBe(pickDateBtn);

    // Reopen calendar popover and click 2026-12-08 -> updates heading and auto-closes popover
    await user.click(screen.getByRole("button", { name: /选择日期/ }));
    const reopened = screen.getByRole("dialog", { name: "选择消息日期" });
    const day8Btn = within(reopened).getByRole("button", { name: /2026-12-08/ });
    await user.click(day8Btn);
    expect(screen.queryByRole("dialog", { name: "选择消息日期" })).toBeNull();
    expect(await screen.findByRole("heading", { name: "2026 / 12 / 08" })).toBeTruthy();
  });

  it("replaces legacy 仅直接沟通 with an opt-in 含潜水/仅打招呼 toggle in V2IdentityDirectoryPage", async () => {
    const user = userEvent.setup();
    const seenUrls: string[] = [];
    requestMock.mockImplementation(async (url: string) => {
      seenUrls.push(url);
      const isDirectOnly = url.includes("direct_only=true");
      const items = [
        {
          contact_id: "c_mu",
          display_name: "Mu",
          custom_remark: "",
          contact_note: "",
          copy_name: "Mu",
          primary_contact_id: null,
          primary_display_name: "",
          company_id: "cmp_1",
          company_name: "Mu",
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
          last_activity_at: "2026-12-14T02:49:00Z",
          preview_snippet: "[群:泰商贸] Mu: 这一个箱子",
        },
        ...(isDirectOnly
          ? []
          : [
              {
                contact_id: "c_lurk",
                display_name: "潜水号A",
                custom_remark: "",
                contact_note: "",
                copy_name: "潜水号A",
                primary_contact_id: null,
                primary_display_name: "",
                company_id: null,
                company_name: "",
                role: "unknown",
                role_version: 1,
                role_locked: false,
                role_source: "rule",
                role_reason: "",
                stage: "",
                suggested_role: "unknown",
                suggested_reason: "",
                is_suspected: false,
                has_direct_comm: false,
                last_activity_at: "2026-12-01T00:00:00Z",
                preview_snippet: "",
              },
            ]),
      ];
      return {
        counts: { all: items.length, merchant: 1, provider: 0, platform: 0, unknown: isDirectOnly ? 0 : 1, suspected: 0 },
        hidden_silent_count: 1980,
        companies: [{ company_id: "cmp_1", company_name: "Mu", stage: "报价促单" }],
        total: items.length,
        items,
      };
    });

    render(
      <V2IdentityDirectoryPage
        settings={baseSettings}
        revision={1}
        onRoleChanged={() => {}}
        onOpenInWorkspace={() => {}}
        notify={() => {}}
      />,
    );

    await waitFor(() => {
      expect(screen.getByRole("heading", { name: "Mu" })).toBeTruthy();
    });
    expect(screen.queryByText("仅直接沟通")).toBeNull();

    // Unambiguous 2-segment scope switch: '仅有效沟通' is active by default, '全部含潜水' shows hidden count 1980
    const effectiveOnlyBtn = screen.getByRole("button", { name: "仅有效沟通" });
    const allWithSilentBtn = screen.getByRole("button", { name: /全部含潜水/ });
    expect(effectiveOnlyBtn.getAttribute("aria-pressed")).toBe("true");
    expect(allWithSilentBtn.getAttribute("aria-pressed")).toBe("false");
    expect(allWithSilentBtn.textContent).toContain("1980");

    await user.click(allWithSilentBtn);
    await waitFor(() => {
      expect(seenUrls.some((u) => u.includes("direct_only=false"))).toBe(true);
      expect(screen.getByText("潜水号A")).toBeTruthy();
      expect(allWithSilentBtn.getAttribute("aria-pressed")).toBe("true");
      expect(effectiveOnlyBtn.getAttribute("aria-pressed")).toBe("false");
    });

    // Select the silent contact, then click '仅有效沟通' back ON -> hidden selection MUST be pruned!
    await user.click(screen.getByLabelText("选择 潜水号A"));
    expect(screen.getByRole("region", { name: "批量修改身份" })).toBeTruthy();
    await user.click(effectiveOnlyBtn);
    await waitFor(() => {
      expect(screen.queryByText("潜水号A")).toBeNull();
      expect(screen.queryByRole("region", { name: "批量修改身份" })).toBeNull();
      expect(effectiveOnlyBtn.getAttribute("aria-pressed")).toBe("true");
    });
  });

  it("focuses primary contact latest_focus on 回到最新, supports 上一活跃日/下一活跃日 & 跨天连续, and closes CompanyChatDrawer on outside click", async () => {
    const user = userEvent.setup();
    const seenMsgUrls: string[] = [];
    requestMock.mockImplementation(async (url: string) => {
      if (url.includes("/message-calendar?")) {
        return {
          month: "2026-12",
          days: { "2026-12-10": 1, "2026-12-14": 2 },
          speech_days: { "2026-12-10": 1, "2026-12-14": 2 },
          active_days: ["2026-11-28", "2026-12-10", "2026-12-14"],
          latest_day: "2026-12-14",
          earliest_day: "2026-11-28",
          latest_focus: { day: "2026-12-10", message_id: "m_primary_last" },
          sources: [],
          timezone: "Asia/Shanghai",
        };
      }
      if (url.includes("/messages?")) {
        seenMsgUrls.push(url);
        return {
          items: [
            {
              message_id: "m_primary_last",
              conversation_id: "grp_1",
              source_title: "对接群",
              source_kind: "group",
              sent_at: "2026-12-10T06:00:00Z",
              kind: "text",
              body: "主沟通人最新询价消息",
              origin: "live",
              sender: {
                contact_id: "c_pri",
                display_name: "主沟通人",
                role: "merchant",
                is_self: false,
                identity_state: "active",
              },
              attachments: [],
            },
          ],
          total: 1,
          sources: [
            { conversation_id: "grp_1", kind: "group", title: "对接群" },
            { conversation_id: "grp_2", kind: "group", title: "二号群" },
          ],
          next_cursor: null,
          previous_cursor: null,
          speech: {
            total: 1,
            current_id: "m_primary_last",
            index: 1,
            previous_id: null,
            next_id: null,
            positions: [{ current_id: "m_primary_last", index: 1, previous_id: null, next_id: null }],
          },
          has_more: false,
          timezone: "Asia/Shanghai",
        };
      }
      return {};
    });

    const onClose = vi.fn();
    const { container } = render(
      <div>
        <div data-testid="outside-workspace">主工作区空白处</div>
        <button type="button" data-chat-drawer-trigger="true">看上下文触发器</button>
        <CompanyChatDrawer
          open
          accountId="acc1"
          companyId="cmp_1"
          companyName="盈客贸易"
          revision={1}
          onClose={onClose}
        />
      </div>,
    );

    // 1) Initial open targets primary contact's latest_focus (2026-12-10 + focus_id=m_primary_last)
    expect(await screen.findByRole("heading", { name: "2026 / 12 / 10" })).toBeTruthy();
    await waitFor(() => {
      expect(seenMsgUrls.some((u) => u.includes("day=2026-12-10") && u.includes("focus_id=m_primary_last"))).toBe(true);
    });

    // 2) Cross-month 上一活跃日 jumps directly to 2026-11-28 and clears focus highlight
    await user.click(screen.getByRole("button", { name: "上一活跃日" }));
    expect(await screen.findByRole("heading", { name: "2026 / 11 / 28" })).toBeTruthy();
    expect(container.querySelector('[data-message="m_primary_last"].is-evidence-focus')).toBeNull();

    // 3) Clicking 回到最新 jumps back to primary contact's latest_focus (2026-12-10) and re-focuses m_primary_last
    await user.click(screen.getByRole("button", { name: "回到最新" }));
    expect(await screen.findByRole("heading", { name: "2026 / 12 / 10" })).toBeTruthy();
    await waitFor(() => {
      expect(container.querySelector('[data-message="m_primary_last"].is-evidence-focus')).not.toBeNull();
    });

    // 4) Navigate to older date 2026-11-28, then toggle 跨天连续 -> anchors at viewed speech message_id & groups days cleanly
    await user.click(screen.getByRole("button", { name: "上一活跃日" }));
    expect(await screen.findByRole("heading", { name: "2026 / 11 / 28" })).toBeTruthy();
    seenMsgUrls.length = 0;
    await user.click(screen.getByRole("button", { name: "跨天连续" }));
    await waitFor(() => {
      expect(seenMsgUrls.some((u) => !u.includes("day=") && u.includes("focus_id=m_primary_last"))).toBe(true);
      expect(container.querySelectorAll(".timeline-day-group").length).toBeGreaterThanOrEqual(1);
      expect(container.querySelector(".timeline-scroll > .timeline-day")).toBeNull();
    });

    // 4b) Selecting a source filter (二号群) and clicking 回到最新 MUST preserve conversation_id=grp_2 without wiping source
    await user.click(screen.getByRole("button", { name: "跨天连续" }));
    await user.click(screen.getByRole("combobox", { name: "消息来源" }));
    await user.click(await screen.findByRole("option", { name: "二号群" }));
    seenMsgUrls.length = 0;
    await user.click(screen.getByRole("button", { name: "回到最新" }));
    await waitFor(() => {
      expect(seenMsgUrls.length).toBeGreaterThan(0);
      expect(seenMsgUrls.every((u) => u.includes("conversation_id=grp_2"))).toBe(true);
    });

    // 5) Clicking a drawer trigger or calendar popover does NOT close drawer, while outside click DOES close drawer
    await user.click(screen.getByRole("button", { name: "看上下文触发器" }));
    expect(onClose).not.toHaveBeenCalled();
    await user.click(screen.getByTestId("outside-workspace"));
    expect(onClose).toHaveBeenCalledTimes(1);
  });
});
