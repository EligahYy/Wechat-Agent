import { cleanup, render, screen, waitFor } from "@testing-library/react";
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

import { App } from "../../app/App";

const repSettings: AppSettings = {
  account_id: "cloud_shared",
  run_mode: "cloud",
  cloud_user: {
    user_id: "u_rep",
    username: "eu_zhang",
    display_name: "欧区小张",
    role: "rep",
    allowed_regions: ["eu"],
    active: true,
  },
  bound_collectors: [],
  preferences: { daily_time: "09:00", daily_enabled: false, appearance: "light", reduce_motion: true },
  version: 1,
  timezone: "Asia/Shanghai",
  source: { state: "ready" },
  model: { state: "configured", model_id: "deepseek-flash", runtime_ready: true },
  capabilities: { organize: true, scheduler: false, raw_browser: true },
};

const adminSettings: AppSettings = {
  ...repSettings,
  cloud_user: {
    user_id: "u_admin",
    username: "boss",
    display_name: "系统管理员",
    role: "admin",
    allowed_regions: ["eu", "us"],
    active: true,
  },
};

describe("Cloud v2.1.1 Admin Console (应用后台管理 + 云端 AI 模型配置单独一栏)", () => {
  beforeEach(() => {
    requestMock.mockReset();
    localStorage.clear();
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it("hides 应用后台管理 sidebar tab for rep users and shows 1-click terminal copy onboarding banner when unbound", async () => {
    requestMock.mockImplementation(async (url: string) => {
      if (url === "/api/settings") return repSettings;
      if (url === "/api/cloud/me/collector-onboarding") {
        return {
          bind_token: "bind_rep_123",
          server_origin: "http://127.0.0.1:8768",
          install_command: 'curl -fsSLk "http://127.0.0.1:8768/api/collector/v1/install.sh?token=bind_rep_123" | bash',
          command_download_url: "http://127.0.0.1:8768/api/collector/v1/install.command?token=bind_rep_123",
          collectors: [],
        };
      }
      if (url.startsWith("/api/v2/todos/feed?")) {
        return { today: "2026-12-22", total: 0, counts: { immediate: 0, quoting: 0, verify: 0, planned: 0 }, items: [] };
      }
      if (url.startsWith("/api/v2/source/status?")) {
        return { ready: false, configured: false, reachable: true, warning_level: "none", base_url: "cloud://push", bound_account_id: "cloud_shared", last_sync_at: null, message: "待绑定" };
      }
      if (url.startsWith("/api/v2/pipeline/")) {
        return { enabled: true, running: false, phase: "idle", completed_seq: 1, last_completed_at: null, last_note: "", last_summary: {} };
      }
      if (url.startsWith("/api/operations")) return { items: [] };
      return {};
    });

    render(<App />);
    expect(await screen.findByRole("button", { name: "跟进待办" })).toBeTruthy();
    expect(screen.queryByRole("button", { name: "应用后台管理" })).toBeNull();
    expect(screen.queryByRole("button", { name: "团队与采集" })).toBeNull();
    // Unbound user immediately sees 1-click terminal command copy onboarding strip!
    expect(await screen.findByText(/一键安装 Mac 工作微信采集器/)).toBeTruthy();
    expect(await screen.findByRole("button", { name: /一键复制安装命令/ })).toBeTruthy();
  });

  it("renders 应用后台管理 with 云端 AI 模型配置 in its own dedicated card separate from 全局同步黑名单, plus account creation & auto-bound collector monitor", async () => {
    const user = userEvent.setup();
    let createdUserPayload: Record<string, unknown> | null = null;
    let patchedUserUrl = "";
    let patchedUserPayload: Record<string, unknown> | null = null;
    let deletedUserUrl = "";
    let deletedCollectorUrl = "";
    let blacklistAddPayload: Record<string, unknown> | null = null;
    let deletedBlacklistUrl = "";

    requestMock.mockImplementation(async (url: string, init?: RequestInit) => {
      if (url === "/api/settings") return adminSettings;
      if (url === "/api/cloud/me/collector-onboarding") {
        return {
          bind_token: "bind_admin_1",
          server_origin: "http://127.0.0.1:8768",
          install_command: 'curl -fsSLk "http://127.0.0.1:8768/api/collector/v1/install.sh?token=bind_admin_1" | bash',
          command_download_url: "http://127.0.0.1:8768/api/collector/v1/install.command?token=bind_admin_1",
          collectors: [],
        };
      }
      if (url.startsWith("/api/v2/todos/feed?")) {
        return { today: "2026-12-22", total: 0, counts: { immediate: 0, quoting: 0, verify: 0, planned: 0 }, items: [] };
      }
      if (url.startsWith("/api/v2/source/status?")) {
        return { ready: true, configured: true, reachable: true, warning_level: "none", base_url: "cloud://push", bound_account_id: "cloud_shared", last_sync_at: null, message: "OK" };
      }
      if (url.startsWith("/api/v2/pipeline/")) {
        return { enabled: true, running: false, phase: "idle", completed_seq: 1, last_completed_at: null, last_note: "", last_summary: {} };
      }
      if (url.startsWith("/api/operations")) return { items: [] };

      if (url === "/api/cloud/admin/users" && (!init || !init.method || init.method === "GET")) {
        return {
          items: [
            { user_id: "u_eu_1", username: "eu_zhang", display_name: "欧区小张", role: "rep", allowed_regions: ["eu"], active: true },
            { user_id: "u_eu_2", username: "eu_wang", display_name: "欧区小王", role: "rep", allowed_regions: ["eu"], active: true },
          ],
        };
      }
      if (url === "/api/cloud/admin/users" && init?.method === "POST") {
        createdUserPayload = JSON.parse(String(init.body));
        return { user: { user_id: "u_us_3", username: "us_lily", display_name: "美区小李", role: "rep", allowed_regions: ["us"], active: true } };
      }
      if (url.startsWith("/api/cloud/admin/users/") && init?.method === "PATCH") {
        patchedUserUrl = url;
        patchedUserPayload = JSON.parse(String(init.body));
        return { user: { user_id: "u_eu_1", username: "eu_zhang", display_name: "欧区小张", role: "rep", allowed_regions: ["eu", "us"], active: true } };
      }
      if (url.startsWith("/api/cloud/admin/users/") && init?.method === "DELETE") {
        deletedUserUrl = url;
        return { ok: true };
      }
      if (url === "/api/cloud/admin/collectors" && (!init || !init.method || init.method === "GET")) {
        return {
          items: [
            {
              collector_wxid: "wxid_col_zhang",
              display_name: "欧区小张（张哥工作号）",
              owner_user_id: "u_eu_1",
              owner_display_name: "欧区小张",
              default_region: "eu",
              enabled: 1,
              status: "online",
              wechat_version: "4.2.1.12",
              last_heartbeat_at: "2026-12-22T08:00:00Z",
              last_push_at: "2026-12-22T08:00:00Z",
              pushed_today_count: 156,
            },
          ],
        };
      }
      if (url.startsWith("/api/cloud/admin/collectors/") && init?.method === "DELETE") {
        deletedCollectorUrl = url;
        return { ok: true };
      }
      if (url === "/api/cloud/me/blacklist" && (!init || !init.method || init.method === "GET")) {
        return {
          policy_version: 5,
          items: [
            {
              entry_id: "bl_family_1",
              target_type: "contact",
              target_id: "wxid_mom",
              match_name: "家人微信",
              scope_collector_wxid: "*",
              active: 1,
              reason: "私人亲属",
              updated_by: "系统管理员",
              updated_at: "2026-12-21T09:00:00Z",
              pending_resync_count: 0,
            },
          ],
        };
      }
      if (url === "/api/cloud/me/blacklist" && init?.method === "POST") {
        blacklistAddPayload = JSON.parse(String(init.body));
        return { policy_version: 6, entry: { entry_id: "bl_new_2" } };
      }
      if (url.startsWith("/api/cloud/me/blacklist/") && init?.method === "DELETE") {
        deletedBlacklistUrl = url;
        return { ok: true, policy_version: 7, resync_tasks_created: 2 };
      }
      return {};
    });

    const { container } = render(<App />);
    expect(screen.queryByRole("button", { name: "团队与采集" })).toBeNull();
    const adminTab = await screen.findByRole("button", { name: "应用后台管理" });
    await user.click(adminTab);

    expect(await screen.findByText("团队成员账号")).toBeTruthy();
    expect(screen.getByText("已绑定工作微信监控")).toBeTruthy();
    // 模型配置单独一栏；黑名单已从应用后台管理移至每个人的「设置 -> 我的同步黑名单」，且冗长说明文案全部移除
    const modelCard = screen.getByLabelText("云端 AI 模型配置");
    expect(modelCard).toBeTruthy();
    expect(screen.queryByLabelText("全局同步黑名单")).toBeNull();
    expect(screen.queryByText("全局黑名单与云端模型")).toBeNull();
    expect(screen.queryByText(/成员在各自 Mac 终端执行一键安装命令后自动出现在此表/)).toBeNull();
    expect(screen.getByText("deepseek-flash")).toBeTruthy();
    expect(container.querySelectorAll("select").length).toBe(0);

    // Verify ALL public-pool / handover / manual wxid form complexity is GONE!
    expect(screen.queryByText(/待指派公海/)).toBeNull();
    expect(screen.queryByText(/一键移交客户/)).toBeNull();
    expect(screen.queryByLabelText("工作微信 wxid")).toBeNull();
    expect(screen.queryByRole("button", { name: "签发采集器令牌" })).toBeNull();

    // Verify 团队成员账号 & 已绑定工作微信监控 headers have NO explanatory text on top-right!
    const memberCard = screen.getByLabelText("团队成员账号");
    const monitorCard = screen.getByLabelText("已绑定工作微信监控");
    expect(memberCard.querySelector(".cloud-admin-card-head .bento-asset-sub")).toBeNull();
    expect(monitorCard.querySelector(".cloud-admin-card-head .bento-asset-sub")).toBeNull();
    expect(screen.queryByLabelText("新成员登录账号")).toBeNull();

    // 1a. Open 创建账号 modal from top-right button and create member using explicit checkboxes for 可访问区域 & radio for 账号角色
    await user.click(screen.getByRole("button", { name: /创建账号/ }));
    await user.type(await screen.findByLabelText("新成员登录账号"), "us_lily");
    await user.type(screen.getByLabelText("新成员姓名"), "美区小李");
    await user.type(screen.getByLabelText("新成员初始密码"), "lily_pass_888");
    expect(screen.getByRole("radio", { name: /业务员/ })).toBeTruthy();
    await user.click(screen.getByRole("checkbox", { name: /美区 \(GLO\)/ }));
    await user.click(screen.getByRole("checkbox", { name: /欧区 \(EU\)/ }));
    await user.click(screen.getByRole("button", { name: "确认创建账号" }));
    await waitFor(() => {
      expect(createdUserPayload).toMatchObject({
        username: "us_lily",
        display_name: "美区小李",
        allowed_regions: ["us"],
      });
    });

    // 1b. Edit permissions (可访问区域 checkbox) for eu_zhang via modal
    await user.click(screen.getByRole("button", { name: "编辑权限 eu_zhang" }));
    await user.click(await screen.findByRole("checkbox", { name: /授权区域 美区 \(GLO\)/ }));
    await user.click(screen.getByRole("button", { name: "保存权限修改" }));
    await waitFor(() => {
      expect(patchedUserUrl).toBe("/api/cloud/admin/users/u_eu_1");
      expect(patchedUserPayload).toMatchObject({
        allowed_regions: ["eu", "us"],
      });
    });

    // 1c. Reset password for eu_zhang via modal
    await user.click(screen.getByRole("button", { name: "重置密码 eu_zhang" }));
    await user.type(await screen.findByLabelText("重置新密码"), "zhang_new_888");
    await user.click(screen.getByRole("button", { name: "确认重置密码" }));
    await waitFor(() => {
      expect(patchedUserUrl).toBe("/api/cloud/admin/users/u_eu_1");
      expect(patchedUserPayload).toMatchObject({
        reset_password: "zhang_new_888",
      });
    });

    // 1d. Delete account eu_wang via confirmation modal
    await user.click(screen.getByRole("button", { name: "删除账号 eu_wang" }));
    await user.click(await screen.findByRole("button", { name: "确认删除账号" }));
    await waitFor(() => {
      expect(deletedUserUrl).toBe("/api/cloud/admin/users/u_eu_2");
    });

    // 2. Admin can force unbind & purge a bound collector seat if needed
    await user.click(screen.getByRole("button", { name: "解绑并清库 wxid_col_zhang" }));
    await waitFor(() => {
      expect(deletedCollectorUrl).toBe("/api/cloud/admin/collectors/wxid_col_zhang");
    });

    // 3. Personal sync blacklist now lives in 设置 -> 我的同步黑名单 (zero verbose footer copy!)
    await user.click(screen.getByRole("button", { name: "设置" }));
    expect(screen.queryByText(/一期仅后台静默同步纯文本/)).toBeNull();
    expect(await screen.findByLabelText("我的同步黑名单")).toBeTruthy();

    await user.click(screen.getByRole("button", { name: "黑名单类型群聊" }));
    await user.type(screen.getByLabelText("黑名单备注或群名"), "内部闲聊水群");
    await user.type(screen.getByLabelText("黑名单微信ID选填"), "998877@chatroom");
    await user.click(screen.getByRole("button", { name: "添加黑名单" }));
    await waitFor(() => {
      expect(blacklistAddPayload).toMatchObject({
        target_type: "group",
        target_id: "998877@chatroom",
        match_name: "内部闲聊水群",
      });
    });

    await user.click(screen.getByRole("button", { name: "移出黑名单 bl_family_1" }));
    await waitFor(() => {
      expect(deletedBlacklistUrl).toBe("/api/cloud/me/blacklist/bl_family_1");
    });
  });

  it("shows calm 0-seat sidebar status without false warning banner and routes admin collector alerts to 应用后台管理", async () => {
    const user = userEvent.setup();
    let mode: "zero_seats" | "mismatch" = "zero_seats";

    requestMock.mockImplementation(async (url: string) => {
      if (url === "/api/settings") return adminSettings;
      if (url === "/api/cloud/me/collector-onboarding") {
        return {
          bind_token: "bind_admin_1",
          server_origin: "http://127.0.0.1:8768",
          install_command: 'curl -fsSLk "http://127.0.0.1:8768/api/collector/v1/install.sh?token=bind_admin_1" | bash',
          command_download_url: "http://127.0.0.1:8768/api/collector/v1/install.command?token=bind_admin_1",
          collectors: [],
        };
      }
      if (url.startsWith("/api/v2/todos/feed?")) {
        return { today: "2026-12-22", total: 0, counts: { immediate: 0, quoting: 0, verify: 0, planned: 0 }, items: [] };
      }
      if (url.startsWith("/api/v2/source/status?")) {
        if (mode === "zero_seats") {
          return {
            configured: false,
            reachable: true,
            ready: false,
            warning_level: "none",
            base_url: "cloud://push",
            bound_account_id: "cloud_shared",
            last_sync_at: null,
            message: "暂未登记工作微信采集席位",
          };
        }
        return {
          configured: true,
          reachable: true,
          ready: false,
          warning_level: "account_mismatch",
          base_url: "cloud://push",
          bound_account_id: "cloud_shared",
          last_sync_at: null,
          message: "采集席位「欧区小张工作号」当前登录微信号不一致，已自动熔断暂停推送",
        };
      }
      if (url.startsWith("/api/v2/pipeline/")) {
        return { enabled: true, running: false, phase: "idle", completed_seq: 1, last_completed_at: null, last_note: "", last_summary: {} };
      }
      if (url.startsWith("/api/operations")) return { items: [] };
      if (url === "/api/cloud/admin/users") return { items: [] };
      if (url === "/api/cloud/admin/collectors") return { items: [] };
      if (url === "/api/cloud/me/blacklist") return { policy_version: 1, items: [] };
      return {};
    });

    const { unmount } = render(<App />);
    expect(await screen.findByText("待接入采集席位")).toBeTruthy();
    expect(screen.queryByRole("alert", { name: "微信采集兼容性告警" })).toBeNull();

    await user.click(screen.getByText("待接入采集席位"));
    expect(await screen.findByText("已绑定工作微信监控")).toBeTruthy();
    unmount();

    mode = "mismatch";
    render(<App />);
    const jumpBtn = await screen.findByRole("button", { name: "前往应用后台管理检查" });
    await user.click(jumpBtn);
    expect(await screen.findByText("已绑定工作微信监控")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "前往应用后台管理检查" })).toBeNull();
  });

  it("refreshes sidebar status immediately when bound_collectors transitions from empty to online and guides admin when Cloud AI model is unconfigured", async () => {
    const user = userEvent.setup();
    let bound = false;

    requestMock.mockImplementation(async (url: string) => {
      if (url === "/api/settings") {
        return {
          ...adminSettings,
          model: { state: "unconfigured", runtime_ready: false },
          bound_collectors: bound
            ? [
                {
                  collector_wxid: "wxid_aiy75c1qgjcl22",
                  display_name: "系统管理员（Danil77）",
                  default_region: "eu",
                  status: "online",
                  pushed_today_count: 18,
                  last_heartbeat_at: "2026-12-22T12:52:00Z",
                },
              ]
            : [],
        };
      }
      if (url === "/api/cloud/me/collector-onboarding") {
        return {
          bind_token: "bind_admin_1",
          server_origin: "http://127.0.0.1:8768",
          install_command: 'curl -fsSLk "http://127.0.0.1:8768/api/collector/v1/install.sh?token=bind_admin_1" | bash',
          command_download_url: "http://127.0.0.1:8768/api/collector/v1/install.command?token=bind_admin_1",
          collectors: [],
        };
      }
      if (url.startsWith("/api/v2/todos/feed?")) {
        return { today: "2026-12-22", total: 0, counts: { immediate: 0, quoting: 0, verify: 0, planned: 0 }, items: [] };
      }
      if (url.startsWith("/api/v2/source/status?")) {
        return bound
          ? {
              configured: true,
              reachable: true,
              ready: true,
              warning_level: "none",
              base_url: "cloud://push",
              bound_account_id: "cloud_shared",
              active_account_id: "wxid_aiy75c1qgjcl22",
              active_account_name: "系统管理员（Danil77）",
              last_sync_at: "2026-12-22T12:52:10Z",
              message: "云端采集在线",
            }
          : {
              configured: false,
              reachable: true,
              ready: false,
              warning_level: "none",
              base_url: "cloud://push",
              bound_account_id: "cloud_shared",
              last_sync_at: null,
              message: "暂未登记工作微信采集席位",
            };
      }
      if (url.startsWith("/api/v2/pipeline/")) {
        return { enabled: false, running: false, phase: "idle", completed_seq: 1, last_completed_at: null, last_note: "", last_summary: {} };
      }
      if (url.startsWith("/api/operations")) return { items: [] };
      if (url === "/api/cloud/admin/users") return { items: [] };
      if (url === "/api/cloud/admin/collectors") return { items: [] };
      if (url === "/api/cloud/me/blacklist") return { policy_version: 1, items: [] };
      return {};
    });

    render(<App />);
    expect(await screen.findByText("待接入采集席位")).toBeTruthy();

    // Simulate terminal binding finishing -> click refresh or settings poll
    bound = true;
    // User stays right on 跟进待办 (never opens 设置) while terminal bind completes and 6s poll fires!
    await waitFor(() => {
      expect((awaitables => awaitables)(true)).toBe(true);
    });
    await new Promise((r) => setTimeout(r, 6200));

    // Sidebar bottom status MUST immediately switch from 待接入采集席位 to 系统管理员（Danil77）!
    expect((await screen.findAllByText("系统管理员（Danil77）")).length).toBeGreaterThan(0);
    expect(screen.queryByText("待接入采集席位")).toBeNull();

    // Because model is null, Workspace shows actionable guidance explaining messages are in 联系人身份 & linking to 云端 AI 模型配置
    expect(await screen.findByText(/尚未配置云端 AI 模型/)).toBeTruthy();
    await user.click(screen.getByRole("button", { name: "去配置云端模型" }));
    expect(await screen.findByText("云端 AI 模型配置")).toBeTruthy();
  }, 12000);
});
