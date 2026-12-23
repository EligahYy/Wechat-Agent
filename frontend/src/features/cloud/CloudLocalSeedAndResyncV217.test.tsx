import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { request } from "../../api/client";
import type { AppSettings } from "../../api/types";
import { TeamAndCollectorsPage } from "./TeamAndCollectorsPage";

vi.mock("../../api/client", () => ({
  request: vi.fn(),
  messageFor: (err: unknown) => (err instanceof Error ? err.message : String(err)),
}));

const mockedRequest = vi.mocked(request);

const adminSettings: AppSettings = {
  account_id: "cloud_shared",
  run_mode: "cloud",
  version: 1,
  timezone: "Asia/Shanghai",
  source: { state: "not_checked" },
  capabilities: { organize: true, scheduler: false, raw_browser: true },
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
    reduce_motion: false,
  },
  model: {
    state: "configured",
    model_id: "deepseek-flash",
    runtime_ready: true,
  },
};

describe("v2.1.8 No manual local-seed UI button & full-history collector resync", () => {
  beforeEach(() => {
    mockedRequest.mockReset();
  });

  it("omits manual local-seed import UI card to prevent accidental overwrite while supporting full-history collector resync", async () => {
    mockedRequest.mockImplementation(async (url: string, init?: RequestInit) => {
      if (url === "/api/cloud/admin/users") return { items: [adminSettings.cloud_user] };
      if (url === "/api/cloud/admin/collectors") {
        return {
          items: [
            {
              collector_wxid: "wxid_aiy75c1qgjcl22",
              display_name: "系统管理员（Danil77）",
              owner_user_id: "u_admin",
              owner_display_name: "系统管理员",
              default_region: "eu",
              enabled: 1,
              status: "online",
              wechat_version: "4.2.1",
              last_heartbeat_at: "2026-12-22T15:20:00Z",
              last_push_at: "2026-12-22T15:20:00Z",
              pushed_today_count: 85,
              last_error: "",
            },
          ],
        };
      }
      if (url === "/api/cloud/admin/collectors/wxid_aiy75c1qgjcl22/resync-history" && init?.method === "POST") {
        return { ok: true, collector_wxid: "wxid_aiy75c1qgjcl22" };
      }
      return {};
    });

    render(<TeamAndCollectorsPage settings={adminSettings} notify={() => {}} />);

    const resyncBtn = await screen.findByRole("button", { name: /全量补拉历史 wxid_aiy75c1qgjcl22/ });
    expect(resyncBtn).toBeTruthy();

    // Must NOT render any manual local-seed import card or buttons in UI
    expect(screen.queryByText(/本地版数据初始化导入/)).toBeNull();
    expect(screen.queryByRole("button", { name: /一键导入本机本地版数据/ })).toBeNull();
    expect(screen.queryByRole("button", { name: /选择 archive\.sqlite3 文件导入/ })).toBeNull();

    fireEvent.click(resyncBtn);
    await waitFor(() => {
      expect(mockedRequest).toHaveBeenCalledWith(
        "/api/cloud/admin/collectors/wxid_aiy75c1qgjcl22/resync-history",
        expect.objectContaining({ method: "POST" }),
      );
    });
  });
});
