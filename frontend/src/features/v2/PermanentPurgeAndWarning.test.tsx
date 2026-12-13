import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { App } from "../../app/App";
import { V2IdentityDirectoryPage } from "./V2IdentityDirectoryPage";
import type { AppSettings } from "../../api/types";

const BASE_SETTINGS: AppSettings = {
  account_id: "wxid_owner_01",
  version: 1,
  timezone: "Asia/Shanghai",
  preferences: {
    daily_time: "08:30",
    daily_enabled: false,
    appearance: "light",
    reduce_motion: true,
  },
  source: { state: "not_checked" },
  model: { state: "unconfigured", model_id: null },
  capabilities: { organize: false, scheduler: false, raw_browser: true },
};

describe("Permanent contact purge & WeChat version warning banner", () => {
  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it("enforces exact '确认永久移除' phrase before submitting single or bulk contact purge", async () => {
    const purgeBodies: unknown[] = [];

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      if (url.startsWith("/api/v2/contacts/directory")) {
        return new Response(
          JSON.stringify({
            counts: { all: 2, merchant: 1, provider: 0, platform: 0, unknown: 1, suspected: 0 },
            total: 2,
            items: [
              {
                contact_id: "wxid_private_1",
                display_name: "家人私聊",
                copy_name: "家人私聊",
                role: "unknown",
                role_version: 1,
                role_locked: false,
                role_source: "unknown",
                role_reason: "",
                stage: null,
                suggested_role: "unknown",
                suggested_reason: "",
                is_suspected: false,
                has_direct_comm: true,
                last_activity_at: "2026-12-11T06:00:00Z",
                preview_snippet: "今晚吃什么",
              },
              {
                contact_id: "wxid_merchant_1",
                display_name: "德国灯具王总",
                copy_name: "德国灯具王总",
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
                last_activity_at: "2026-12-11T05:00:00Z",
                preview_snippet: "下周发海运",
              },
            ],
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url === "/api/v2/contacts/purge" && init?.method === "POST") {
        const parsed = JSON.parse(String(init.body || "{}"));
        purgeBodies.push(parsed);
        return new Response(
          JSON.stringify({
            purged_count: parsed.contact_ids.length,
            purged_contact_ids: parsed.contact_ids,
            promoted_primary_ids: [],
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      return new Response(
        JSON.stringify({
          items: [],
          total: 0,
          sources: [],
          next_cursor: null,
          has_more: false,
          timezone: "Asia/Shanghai",
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    });

    const onRoleChanged = vi.fn();
    const notify = vi.fn();

    render(
      <V2IdentityDirectoryPage
        settings={BASE_SETTINGS}
        revision={0}
        onRoleChanged={onRoleChanged}
        onOpenInWorkspace={() => {}}
        notify={notify}
      />,
    );

    await screen.findByRole("heading", { name: "家人私聊" });

    // Trigger single-contact permanent purge dialog from inspector action bar
    const openBtn = screen.getByRole("button", { name: "永久移除" });
    fireEvent.click(openBtn);

    const dialog = await screen.findByRole("dialog", { name: "确认永久移除联系人" });
    expect(dialog).toBeTruthy();

    const input = screen.getByLabelText("永久移除确认口令") as HTMLInputElement;
    const submitBtn = screen.getByRole("button", { name: "确认永久移除" }) as HTMLButtonElement;
    expect(submitBtn.disabled).toBe(true);

    // Wrong phrase keeps button disabled
    fireEvent.change(input, { target: { value: "确认删除" } });
    expect(submitBtn.disabled).toBe(true);

    // Exact phrase unlocks button
    fireEvent.change(input, { target: { value: "确认永久移除" } });
    expect(submitBtn.disabled).toBe(false);

    fireEvent.click(submitBtn);

    await waitFor(() => {
      expect(purgeBodies.length).toBe(1);
    });
    expect(purgeBodies[0]).toEqual({
      account_id: "wxid_owner_01",
      contact_ids: ["wxid_private_1"],
      confirm_phrase: "确认永久移除",
    });

    // Purged contact disappears immediately from directory while merchant remains
    await waitFor(() => {
      expect(screen.queryByRole("heading", { name: "家人私聊" })).toBeNull();
    });
    expect(screen.getByRole("heading", { name: "德国灯具王总" })).toBeTruthy();
    expect(onRoleChanged).toHaveBeenCalled();
  });

  it("displays top warning banner and sidebar alert status when WeChat upgrade breaks wx-cli", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      if (url.startsWith("/api/settings")) {
        return new Response(
          JSON.stringify({
            account_id: "wxid_owner_01",
            version: 1,
            preferences: { appearance: "light", reduce_motion: true },
            model: { state: "unconfigured", model_id: null, connection_state: "not_checked" },
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.startsWith("/api/v2/source/status")) {
        return new Response(
          JSON.stringify({
            configured: true,
            base_url: "http://127.0.0.1:9100",
            reachable: true,
            ready: false,
            warning_level: "incompatible",
            cli_version: "0.7.4+wechat-agent.2",
            wechat_installed: true,
            wechat_version: "4.1.0",
            wechat_is_app_store: true,
            bound_account_id: "wxid_owner_01",
            last_sync_at: null,
            message: "检测到 wx-cli 读取微信数据库失败（本机微信 v4.1.0），可能因微信版本升级导致暂不兼容，请检查或更新采集组件",
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.startsWith("/api/v2/pipeline/")) {
        return new Response(
          JSON.stringify({ enabled: true, running: false, completed_seq: 0, progress_text: "" }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.startsWith("/api/v2/merchants")) {
        return new Response(
          JSON.stringify({
            items: [],
            total: 0,
            due_count: 0,
            funnel_counts: {},
            status_counts: {
              pending_confirm: 0,
              todo: 0,
              scheduled: 0,
              unconverted: 0,
              ordered: 0,
              active: 0,
              archived: 0,
            },
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      return new Response(JSON.stringify({ items: [] }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    });

    render(<App />);
    const alertBanner = await screen.findByRole("alert", { name: "微信采集兼容性告警" });
    expect(alertBanner.textContent).toContain("本机微信 v4.1.0");
    expect(await screen.findByText("采集异常 · 请检查")).toBeTruthy();
  });
});
