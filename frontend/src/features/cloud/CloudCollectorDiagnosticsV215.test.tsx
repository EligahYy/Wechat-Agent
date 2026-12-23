import { render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { request } from "../../api/client";
import type { AppSettings } from "../../api/types";
import { SettingsPage } from "../settings/SettingsPage";
import { TeamAndCollectorsPage } from "./TeamAndCollectorsPage";

vi.mock("../../api/client", () => ({
  request: vi.fn(),
  messageFor: (err: unknown) => (err instanceof Error ? err.message : String(err)),
}));

const mockedRequest = vi.mocked(request);

const baseCloudSettings: AppSettings = {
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
  bound_collectors: [
    {
      collector_wxid: "wxid_aiy75c1qgjcl22",
      display_name: "系统管理员（Danil77）",
      default_region: "eu",
      status: "wx_cli_error",
      wechat_version: "4.2.1",
      last_heartbeat_at: "2026-12-22T14:15:00Z",
      last_push_at: null,
      pushed_today_count: 0,
      last_error: "本机 wx-cli 未连接: All connection attempts failed",
    },
  ],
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

describe("v2.1.5 Collector sync diagnostics visibility", () => {
  beforeEach(() => {
    mockedRequest.mockReset();
  });

  it("renders wx_cli_error badge and last_error detail in TeamAndCollectorsPage", async () => {
    mockedRequest.mockImplementation(async (url: string) => {
      if (url === "/api/cloud/admin/users") return { items: [baseCloudSettings.cloud_user] };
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
              status: "wx_cli_error",
              wechat_version: "4.2.1",
              last_heartbeat_at: "2026-12-22T14:15:00Z",
              last_push_at: null,
              pushed_today_count: 0,
              last_error: "本机 wx-cli 未连接: All connection attempts failed",
            },
          ],
        };
      }
      return {};
    });

    render(<TeamAndCollectorsPage settings={baseCloudSettings} notify={() => {}} />);

    expect(await screen.findByText("数据源异常")).toBeTruthy();
    expect(await screen.findByText(/All connection attempts failed/)).toBeTruthy();
  });

  it("renders last_error and repair/reinstall command button in SettingsPage even when bound", async () => {
    mockedRequest.mockImplementation(async (url: string) => {
      if (url === "/api/cloud/me/collector-onboarding") {
        return {
          bind_token: "bind_123",
          server_origin: "http://127.0.0.1:8768",
          install_command: 'curl -fsSLk "http://127.0.0.1:8768/api/collector/v1/install.sh?token=bind_123" | bash',
          command_download_url: "http://127.0.0.1:8768/api/collector/v1/install.command?token=bind_123",
          collectors: baseCloudSettings.bound_collectors,
        };
      }
      if (url === "/api/cloud/me/blacklist") return { policy_version: 1, items: [] };
      return {};
    });

    render(<SettingsPage settings={baseCloudSettings} saving={false} onSave={async () => {}} />);

    expect(await screen.findByText(/All connection attempts failed/)).toBeTruthy();
    expect(await screen.findByRole("button", { name: /复制重装\/重启采集命令/ })).toBeTruthy();
  });
});
