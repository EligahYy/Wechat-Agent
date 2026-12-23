import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { request } from "../../api/client";
import type { AppSettings } from "../../api/types";
import { SettingsPage } from "./SettingsPage";

vi.mock("../../api/client", () => ({
  request: vi.fn(),
  messageFor: (err: unknown) => (err instanceof Error ? err.message : String(err)),
}));

const mockedRequest = vi.mocked(request);

const cloudSettings: AppSettings = {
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
      status: "online",
      wechat_version: "4.2.1",
      last_heartbeat_at: "2026-12-23T03:30:00Z",
      last_push_at: "2026-12-23T03:30:00Z",
      pushed_today_count: 120,
      last_error: "",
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

describe("v2.1.11 Instant Loading Dropdown & Fast Personal Blacklist Picker", () => {
  beforeEach(() => {
    mockedRequest.mockReset();
  });

  it("opens dropdown immediately with a loading spinner on first keystroke, resolves candidates smoothly, and adds selected candidate chip", async () => {
    let resolveCandidates: ((val: unknown) => void) | null = null;

    mockedRequest.mockImplementation((url: string, init?: RequestInit) => {
      if (url === "/api/cloud/me/collector-onboarding") {
        return Promise.resolve({
          bind_token: "bind_123",
          server_origin: "http://127.0.0.1:8768",
          install_command: 'curl -fsSLk "http://127.0.0.1:8768/api/collector/v1/install.sh?token=bind_123" | bash',
          command_download_url: "http://127.0.0.1:8768/api/collector/v1/install.command?token=bind_123",
          collectors: cloudSettings.bound_collectors,
        });
      }
      if (url === "/api/cloud/me/blacklist" && (!init || !init.method || init.method === "GET")) {
        return Promise.resolve({ policy_version: 1, items: [] });
      }
      if (url.startsWith("/api/cloud/me/blacklist/candidates?")) {
        return new Promise((resolve) => {
          resolveCandidates = resolve;
        });
      }
      if (url === "/api/cloud/me/blacklist" && init?.method === "POST") {
        return Promise.resolve({ ok: true, entry: { entry_id: "bl_new_1" } });
      }
      return Promise.resolve({});
    });

    render(<SettingsPage settings={cloudSettings} saving={false} onSave={async () => {}} />);

    const searchInput = await screen.findByLabelText("搜索黑名单联系人或群聊");
    expect(screen.queryByLabelText("黑名单微信ID选填")).toBeNull();

    // Focusing an empty input keeps dropdown closed
    fireEvent.focus(searchInput);
    expect(screen.queryByRole("listbox")).toBeNull();

    // As soon as the user types, the dropdown MUST appear IMMEDIATELY with a visible loading spinner!
    fireEvent.change(searchInput, { target: { value: "二舅" } });
    const listboxWhileLoading = screen.getByRole("listbox");
    expect(listboxWhileLoading).toBeTruthy();
    expect(listboxWhileLoading.textContent).toContain("正在搜索");
    expect(listboxWhileLoading.querySelector(".spin")).toBeTruthy();

    // Pressing Enter while searching MUST NOT submit raw text prematurely
    fireEvent.keyDown(searchInput, { key: "Enter", code: "Enter" });
    const prematurePosts = mockedRequest.mock.calls.filter(
      ([u, opts]) => u === "/api/cloud/me/blacklist" && opts?.method === "POST",
    );
    expect(prematurePosts.length).toBe(0);

    // Wait for debounce to fire the candidates request, then resolve it
    await waitFor(() => {
      expect(resolveCandidates).not.toBeNull();
    });
    await act(async () => {
      resolveCandidates?.({
        items: [
          {
            target_type: "contact",
            target_id: "wxid_uncle_li",
            display_name: "二舅",
            secondary_name: "Li_Uncle_88",
            subtitle: "wxid_uncle_li",
          },
          {
            target_type: "contact",
            target_id: "purejang",
            display_name: "purejang",
            secondary_name: "",
            subtitle: "purejang",
          },
        ],
      });
    });

    const optionBtn = await screen.findByRole("option", { name: /二舅/ });
    expect(optionBtn.textContent).toContain("Li_Uncle_88");
    const rawOnlyOption = screen.getByRole("option", { name: "purejang" });
    expect(rawOnlyOption.querySelectorAll("code").length).toBe(0);

    fireEvent.click(optionBtn);
    expect(screen.getByLabelText("清除已选黑名单对象")).toBeTruthy();

    const addBtn = screen.getByRole("button", { name: /添加黑名单/ });
    fireEvent.click(addBtn);

    await waitFor(() => {
      expect(mockedRequest).toHaveBeenCalledWith(
        "/api/cloud/me/blacklist",
        expect.objectContaining({
          method: "POST",
          body: JSON.stringify({
            target_type: "contact",
            match_name: "二舅",
            target_id: "wxid_uncle_li",
          }),
        }),
      );
    });
  });
});

it("ignores a delayed response after switching back to cached results", async () => {
  let replyB!: (value: unknown) => void;
  const row = (name: string) => ({
    items: [{ target_id: "wxid_" + name, target_type: "contact", display_name: name, secondary_name: "", subtitle: name }],
  });
  mockedRequest.mockImplementation((url: string) => {
    if (url.includes("/candidates?")) {
      return url.includes("q=Alice") ? Promise.resolve(row("Alice")) : new Promise(resolve => { replyB = resolve; });
    }
    return Promise.resolve({ items: [], collectors: cloudSettings.bound_collectors });
  });
  render(<SettingsPage settings={cloudSettings} saving={false} onSave={async () => {}} />);
  const input = await screen.findByLabelText("搜索黑名单联系人或群聊");
  const type = (value: string) => fireEvent.change(input, { target: { value } });
  type("Alice");
  await screen.findByRole("option", { name: /Alice/ });
  type("Bob");
  expect(screen.queryByRole("option", { name: /Alice/ })).toBeNull();
  await waitFor(() => expect(replyB).toBeDefined());
  type("Alice");
  await act(async () => { replyB(row("Bob")); });
  expect(input).toHaveValue("Alice");
  expect(screen.getByRole("listbox")).toHaveTextContent("Alice");
});
