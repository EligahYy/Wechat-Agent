import { render, screen, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { request } from "../../api/client";
import type { AppSettings } from "../../api/types";
import { SettingsPage } from "./SettingsPage";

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

describe("v2.1.17 No-Search Grouped Blacklist Settings View", () => {
  beforeEach(() => {
    mockedRequest.mockReset();
  });

  it("renders 全局同步黑名单管理 for admin without search/add inputs and displays masked colleague entries read-only", async () => {
    mockedRequest.mockImplementation(async (url: string) => {
      if (url === "/api/cloud/me/collector-onboarding") {
        return {
          bind_token: "bind_123",
          server_origin: "http://127.0.0.1:8768",
          install_command: "curl -fsS http://127.0.0.1:8768/install.sh | bash",
          command_download_url: "/api/collector/v1/install.command?token=bind_123",
          collectors: [],
        };
      }
      if (url === "/api/cloud/admin/blacklist/overview") {
        return {
          policy_version: 3,
          global_items: [],
          account_groups: [
            {
              account_key: "user:u_rep",
              account_name: "欧区小张",
              username: "eu_zhang",
              collector_labels: ["小张工作号"],
              is_self: false,
              can_remove: false,
              item_count: 1,
              items: [
                {
                  entry_id: "bl_z_1",
                  target_type: "contact",
                  target_id: "wxid_un***22",
                  match_name: "二*",
                  resolved_name: "二*",
                  reason: "personal_privacy",
                  updated_at: "2026-12-23T03:00:00Z",
                  masked: true,
                  can_remove: false,
                },
              ],
            },
          ],
        };
      }
      return {};
    });

    render(<SettingsPage settings={adminSettings} saving={false} onSave={async () => {}} />);
    const card = await screen.findByLabelText("全局同步黑名单管理");
    expect(screen.queryByLabelText("搜索黑名单联系人或群聊")).toBeNull();
    expect(screen.queryByRole("button", { name: /添加黑名单/ })).toBeNull();
    const zhangSec = within(card).getByLabelText("账号黑名单 欧区小张");
    expect(within(zhangSec).getByText("二*")).toBeTruthy();
    expect(within(zhangSec).queryByRole("button", { name: /移出/ })).toBeNull();
  });
});
