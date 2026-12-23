import { render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { App } from "../../app/App";

function mockSettingsBootstrapFetch() {
  return vi.fn(async (input: RequestInfo | URL) => {
    const rawUrl = typeof input === "string" ? input : input.toString();
    const url = rawUrl.replace(/^https?:\/\/[^/]+/, "");

    if (url === "/api/cloud/auth/me") {
      return new Response(
        JSON.stringify({
          cloud_mode: true,
          authenticated: true,
          user: {
            user_id: "u_danil",
            username: "danil",
            display_name: "欧区Danil",
            role: "rep",
            allowed_regions: ["eu"],
          },
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    if (url === "/api/settings") {
      return new Response(
        JSON.stringify({
          run_mode: "cloud",
          database_path: "/tmp/cloud.db",
          schema_version: 44,
          active_account_id: "cloud_shared",
          accounts: [{ account_id: "cloud_shared", display_name: "Cloud Shared" }],
          model: { provider: "openai_compatible", base_url: "https://api.deepseek.com/v1", model: "deepseek-flash", has_api_key: true },
          source: { kind: "cloud_collector", base_url: "", expected_account_id: "cloud_shared" },
          preferences: { theme: "light", sync_interval_seconds: 180 },
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    if (url.startsWith("/api/v2/source/live-status")) {
      return new Response(JSON.stringify({ status: "ready", collectors_online: 1, collectors_total: 1 }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    if (url.startsWith("/api/v2/auto-pipeline/status")) {
      return new Response(JSON.stringify({ enabled: true, running: false, interval_seconds: 3600 }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    if (url === "/api/operations") {
      return new Response(JSON.stringify({ items: [] }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    if (url === "/api/cloud/me/collector-onboarding") {
      return new Response(
        JSON.stringify({
          bind_token: "bind_123",
          install_command: "curl -fsS https://203.0.113.10/api/collector/v1/install.sh?token=bind_123 | bash",
          command_download_url: "/api/collector/v1/install.command?token=bind_123",
          collectors: [],
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    if (url === "/api/cloud/me/blacklist") {
      return new Response(JSON.stringify({ policy_version: 1, items: [] }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    if (url.startsWith("/api/v2/todos") || url.startsWith("/api/v2/workspace")) {
      return new Response(JSON.stringify({ counts: {}, items: [], price_card_pool_count: 0 }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    return new Response(JSON.stringify({ ok: true, items: [] }), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    });
  });
}

describe("macOS Menu Bar deep link to Settings & Personal Blacklist", () => {
  const origFetch = globalThis.fetch;

  afterEach(() => {
    globalThis.fetch = origFetch;
    window.history.replaceState({}, "", "/");
  });

  it("opens SettingsPage directly when launched via /?page=settings#blacklist from macOS Menu Bar", async () => {
    window.history.replaceState({}, "", "/?page=settings#blacklist");
    globalThis.fetch = mockSettingsBootstrapFetch() as unknown as typeof fetch;

    render(<App />);

    expect(await screen.findByLabelText("我的同步黑名单")).toBeTruthy();
  });
});
