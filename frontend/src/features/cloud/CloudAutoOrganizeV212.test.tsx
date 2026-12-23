import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { App } from "../../app/App";
import { request } from "../../api/client";
import type { AppSettings } from "../../api/types";

vi.mock("../../api/client", () => ({
  request: vi.fn(),
  messageFor: (err: unknown) => (err instanceof Error ? err.message : String(err)),
}));

const requestMock = vi.mocked(request);

function makeCloudSettings(role: "admin" | "rep"): AppSettings {
  return {
    account_id: "cloud_shared",
    run_mode: "cloud",
    version: 1,
    timezone: "Asia/Shanghai",
    source: { state: "connected" },
    capabilities: { organize: true, scheduler: false, raw_browser: true },
    cloud_user: {
      user_id: role === "admin" ? "u_admin" : "u_rep",
      username: role === "admin" ? "admin" : "rep_li",
      display_name: role === "admin" ? "系统管理员" : "业务小李",
      role,
      allowed_regions: ["eu", "us"],
      active: true,
    },
    bound_collectors: [
      {
        collector_wxid: "wxid_col_1",
        display_name: "工作号1",
        default_region: "eu",
        status: "online",
        wechat_version: "4.2.1",
        last_heartbeat_at: "2026-12-23T06:30:00Z",
        last_push_at: "2026-12-23T06:30:00Z",
        pushed_today_count: 35,
        last_error: "",
      },
    ],
    preferences: {
      daily_time: "09:00",
      daily_enabled: false,
      appearance: "light",
      reduce_motion: true,
    },
    model: {
      state: "configured",
      model_id: "deepseek-flash",
      connection_state: "connected",
      runtime_ready: true,
    },
  };
}

describe("v2.1.12 Cloud AI Auto-Organize (自动整理 / 立即整理) Admin-Only Control & Rep Read-Only Status", () => {
  beforeEach(() => {
    requestMock.mockReset();
  });

  it("shows read-only auto-organize status and clickable 立即整理 button for ordinary rep users (no pause/resume toggle)", async () => {
    const user = userEvent.setup();
    let manualTickBody: Record<string, unknown> | null = null;

    requestMock.mockImplementation(async (url: string, init?: RequestInit) => {
      if (url.startsWith("/api/operations")) return { items: [] };
      if (url === "/api/settings") return makeCloudSettings("rep");
      if (url.startsWith("/api/v2/todos/feed?")) {
        return { today: "2026-12-23", total: 0, counts: { immediate: 0, quoting: 0, verify: 0, planned: 0 }, items: [] };
      }
      if (url.startsWith("/api/v2/source/status?")) {
        return { configured: true, reachable: true, ready: true, warning_level: "none", base_url: "cloud://push" };
      }
      if (url.startsWith("/api/v2/pipeline/auto-status?")) {
        return {
          enabled: true,
          interval_minutes: 60,
          min_interval_minutes: 5,
          manual_cooldown_seconds: 30,
          manual_cooldown_remaining_seconds: 0,
          throttled: false,
          running: false,
          phase: "idle",
          progress_text: "",
          completed_seq: 1,
          last_completed_at: "2026-12-23T06:00:00Z",
          last_note: "",
          last_summary: {},
        };
      }
      if (url === "/api/v2/pipeline/auto-tick" && init?.method === "POST") {
        manualTickBody = JSON.parse(String(init.body));
        return {
          enabled: true,
          interval_minutes: 60,
          running: true,
          phase: "patrol",
          progress_text: "正在扫描单号与待办线索…",
          throttled: false,
          completed_seq: 1,
        };
      }
      return {};
    });

    render(<App />);

    // Ordinary rep sees "立即整理" button (NOT "立即同步")
    const organizeBtn = await screen.findByRole("button", { name: "立即整理" });
    expect(organizeBtn).toBeTruthy();
    expect(screen.queryByRole("button", { name: "立即同步" })).toBeNull();

    // Ordinary rep sees read-only auto-organize status text, NOT a toggle button!
    expect(screen.queryByRole("button", { name: /自动整理|自动同步|已暂停/ })).toBeNull();
    expect(screen.getByLabelText("云端自动整理状态")).toBeTruthy();

    await user.click(organizeBtn);
    await waitFor(() => {
      expect(manualTickBody).toMatchObject({
        account_id: "cloud_shared",
        force: true,
        manual: true,
      });
    });
  });

  it("allows admin to toggle 自动整理 and select all 7 intervals (30分钟..每天) in 应用后台管理 without native <select>", async () => {
    const user = userEvent.setup();
    let autoConfigPayload: Record<string, unknown> | null = null;
    let curInterval = 60;

    requestMock.mockImplementation(async (url: string, init?: RequestInit) => {
      if (url.startsWith("/api/operations")) return { items: [] };
      if (url === "/api/settings") return makeCloudSettings("admin");
      if (url.startsWith("/api/v2/todos/feed?")) {
        return { today: "2026-12-23", total: 0, counts: { immediate: 0, quoting: 0, verify: 0, planned: 0 }, items: [] };
      }
      if (url.startsWith("/api/v2/source/status?")) {
        return { configured: true, reachable: true, ready: true, warning_level: "none", base_url: "cloud://push" };
      }
      if (url.startsWith("/api/v2/pipeline/auto-status?")) {
        return {
          enabled: true,
          interval_minutes: curInterval,
          min_interval_minutes: 5,
          manual_cooldown_seconds: 30,
          manual_cooldown_remaining_seconds: 0,
          throttled: false,
          running: false,
          phase: "idle",
          progress_text: "",
          completed_seq: 2,
          last_completed_at: "2026-12-23T06:00:00Z",
          last_note: "",
          last_summary: {},
        };
      }
      if (url === "/api/v2/pipeline/auto-config" && init?.method === "POST") {
        autoConfigPayload = JSON.parse(String(init.body));
        if (typeof autoConfigPayload?.interval_minutes === "number") {
          curInterval = autoConfigPayload.interval_minutes;
        }
        return {
          enabled: true,
          interval_minutes: curInterval,
          running: false,
          phase: "idle",
          progress_text: "",
          completed_seq: 2,
        };
      }
      if (url === "/api/cloud/admin/users") return { items: [] };
      if (url === "/api/cloud/admin/collectors") return { items: [] };
      return {};
    });

    const { container } = render(<App />);

    // Admin sees both "立即整理" and clickable "自动整理" toggle in top bar
    expect(await screen.findByRole("button", { name: "立即整理" })).toBeTruthy();
    expect(screen.getByRole("button", { name: /自动整理/ })).toBeTruthy();

    // Navigate to 应用后台管理 -> verify single-row inline layout (not stacked centered column!) + 7 interval pills & 0 native <select>
    await user.click(screen.getByRole("button", { name: "应用后台管理" }));
    expect(await screen.findByText("云端 AI 模型配置")).toBeTruthy();
    expect(container.querySelectorAll("select").length).toBe(0);
    const modelBar = container.querySelector(".cloud-model-info-bar.cloud-model-single-row") as HTMLElement | null;
    expect(modelBar).toBeTruthy();
    expect(modelBar?.style.gridTemplateColumns).toBe("");
    expect(container.querySelector(".cloud-auto-org-inline-bar")).toBeTruthy();

    for (const label of ["30分钟", "60分钟", "2小时", "4小时", "8小时", "12小时", "每天"]) {
      expect(screen.getByRole("button", { name: `自动整理间隔 ${label}` })).toBeTruthy();
    }

    await user.click(screen.getByRole("button", { name: "自动整理间隔 4小时" }));
    await waitFor(() => {
      expect(autoConfigPayload).toMatchObject({
        account_id: "cloud_shared",
        interval_minutes: 240,
      });
    });
  });
});
