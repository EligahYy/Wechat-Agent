import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const requestMock = vi.fn();

vi.mock("../../api/client", () => ({
  request: (...args: unknown[]) => requestMock(...args),
  messageFor: (err: unknown) => (err instanceof Error ? err.message : String(err)),
}));

import { ModelConfigDialog, type ModelSettings } from "./ModelConfigDialog";

describe("ModelConfigDialog API copy / reveal / paste UX", () => {
  beforeEach(() => {
    requestMock.mockReset();
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it("allows copying & revealing saved Keychain API key without dirtying config, copying endpoint, and pasting trimmed new key", async () => {
    const user = userEvent.setup();
    const writeTextMock = vi.fn().mockResolvedValue(undefined);
    const readTextMock = vi.fn().mockResolvedValue("  sk-new-pasted-key-888 \n");
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: {
        writeText: writeTextMock,
        readText: readTextMock,
      },
    });

    let savedConfig: ModelSettings = {
      account_id: "acct-1",
      version: 1,
      configured: true,
      endpoint: "https://api.deepseek.com/chat/completions",
      model_id: "deepseek-chat",
      response_mode: "json_object",
      context_tokens: 64000,
      max_output_tokens: 4096,
      runtime_ready: true,
      connection: {
        state: "passed",
        capacity_verified: false,
        vision_verified: false,
      },
    };
    let lastPutPayload: Record<string, unknown> | null = null;

    requestMock.mockImplementation(async (url: string, init?: RequestInit) => {
      if (url.startsWith("/api/model?")) return savedConfig;
      if (url === "/api/model/reveal" && init?.method === "POST") {
        return { api_key: "sk-saved-deepseek-999" };
      }
      if (url === "/api/model" && init?.method === "PUT") {
        lastPutPayload = JSON.parse(String(init.body));
        savedConfig = { ...savedConfig, version: savedConfig.version + 1 };
        return savedConfig;
      }
      return {};
    });

    render(
      <ModelConfigDialog
        accountId="acct-1"
        onClose={() => {}}
        onChanged={() => {}}
      />,
    );

    await screen.findByDisplayValue("https://api.deepseek.com/chat/completions");

    // 1) Copy endpoint directly
    await user.click(screen.getByRole("button", { name: "复制接口地址" }));
    expect(writeTextMock).toHaveBeenCalledWith("https://api.deepseek.com/chat/completions");

    // 2) Copy saved API key when input is empty -> fetches /api/model/reveal and writes to clipboard
    await user.click(screen.getByRole("button", { name: "复制 API 密钥" }));
    await waitFor(() => {
      expect(writeTextMock).toHaveBeenCalledWith("sk-saved-deepseek-999");
    });

    // 3) Reveal saved API key -> switches input type to 'text' with saved key visible, WITHOUT marking form dirty!
    const secretInput = screen.getByLabelText("API 密钥") as HTMLInputElement;
    expect(secretInput.type).toBe("password");
    await user.click(screen.getByRole("button", { name: "显示 API 密钥" }));
    await waitFor(() => {
      expect(secretInput.type).toBe("text");
      expect(secretInput.value).toBe("sk-saved-deepseek-999");
    });
    expect((screen.getByRole("button", { name: "保存配置" }) as HTMLButtonElement).disabled).toBe(true);

    // 4) Paste a new API key with trailing spaces/newline -> enables save & trims before PUT /api/model
    await user.click(screen.getByRole("button", { name: "粘贴 API 密钥" }));
    await waitFor(() => {
      expect(secretInput.value).toBe("sk-new-pasted-key-888");
    });
    const saveBtn = screen.getByRole("button", { name: "保存配置" }) as HTMLButtonElement;
    expect(saveBtn.disabled).toBe(false);
    await user.click(saveBtn);

    await waitFor(() => {
      expect(lastPutPayload).toMatchObject({
        account_id: "acct-1",
        api_key: "sk-new-pasted-key-888",
      });
    });
  });
});
