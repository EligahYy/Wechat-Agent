import { render, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { request } from "../../api/client";
import { MessageTimeline } from "./MessageTimeline";

vi.mock("../../api/client", async () => {
  const actual = await vi.importActual<typeof import("../../api/client")>("../../api/client");
  return {
    ...actual,
    request: vi.fn(),
  };
});

describe("MessageTimeline focusTarget", () => {
  it("requests focus_id without mutually exclusive date_latest and highlights target message", async () => {
    const mockedRequest = vi.mocked(request);
    mockedRequest.mockResolvedValueOnce({
      items: [
        {
          message_id: "msg_quote_1",
          conversation_id: "priv_m1",
          source_title: "欧洲灯具张总",
          source_kind: "private",
          sender: {
            contact_id: "wxid_self",
            display_name: "我方",
            role: null,
            is_self: true,
            identity_state: "active",
          },
          sent_at: "2026-12-09T02:05:00Z",
          kind: "text",
          body: "德国海派 9.8/kg，周五截单",
          revision: 1,
          reply_to: null,
          origin: "archive",
          attachments: [],
        },
      ],
      total: 1,
      sources: [],
      next_cursor: null,
      previous_cursor: null,
      has_more: false,
      timezone: "Asia/Shanghai",
    });

    const { container } = render(
      <MessageTimeline
        contact={{ account_id: "acc1", contact_id: "m1" }}
        revision={1}
        day="2026-12-09"
        latestVersion={1}
        focusTarget={{ messageId: "msg_quote_1", seq: 1 }}
      />,
    );

    await waitFor(() => {
      expect(mockedRequest).toHaveBeenCalled();
    });

    const url = mockedRequest.mock.calls[0][0];
    expect(url).toContain("day=2026-12-09");
    expect(url).toContain("focus_id=msg_quote_1");
    expect(url).not.toContain("date_latest=true");

    await waitFor(() => {
      const article = container.querySelector('article[data-message="msg_quote_1"]');
      expect(article).not.toBeNull();
      expect(article?.className).toContain("is-evidence-focus");
    });
  });
});
