import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { App } from "./App";

describe("App EU Desk branding", () => {
  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it("renders EU geometric logo mark and EU Desk brand title in sidebar", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      if (url.startsWith("/api/settings")) {
        return new Response(
          JSON.stringify({
            account_id: "wxid_test",
            version: 1,
            preferences: { appearance: "light", reduce_motion: true },
            model: { state: "unconfigured", model_id: null, connection_state: "not_checked" },
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.startsWith("/api/operations")) {
        return new Response(JSON.stringify({ items: [] }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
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

    const { container } = render(<App />);
    const brandTitle = await screen.findByText("EU Desk");
    expect(brandTitle.tagName).toBe("STRONG");
    expect(screen.queryByText("欧区半托CRM")).toBeNull();

    const logoMark = container.querySelector('.ag-logo-mark[data-brand-mark="EU"]');
    expect(logoMark).not.toBeNull();
    expect(logoMark?.querySelectorAll("svg path").length).toBe(2);
  });
});
