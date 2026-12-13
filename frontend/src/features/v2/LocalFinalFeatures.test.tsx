import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { AppSettings, TimelinePage, V2MerchantCard } from "../../api/types";
import { App } from "../../app/App";
import { Dialog } from "../../components/Dialog";
import { MessageTimeline } from "../messages/MessageTimeline";
import { SettingsPage } from "../settings/SettingsPage";
import { DemandTimelinePane } from "./DemandTimelinePane";
import { evaluateAutoPipelineTransition, filterMerchants } from "./workspaceState";

function jsonResp(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function makeCard(overrides: Partial<V2MerchantCard> = {}): V2MerchantCard {
  return {
    contact_id: "wxid_merchant_1",
    role: "merchant",
    role_version: 1,
    role_locked: true,
    suggested_role: "merchant",
    role_reason: "",
    display_name: "深圳储能科技",
    copy_name: "深圳储能科技",
    stage: "已下单",
    stage_locked: false,
    goods_summary: "储能逆变器",
    route_quote: "海运 12/kg",
    blocker: "",
    summary: "已下单备货",
    evidence_msg_ids: [],
    manual_note: "",
    tracking_numbers: "EU-FH2612119988, EU-FH2612011122",
    next_follow_up_at: null,
    next_action: "",
    last_followed_at: null,
    last_message_at: "2026-12-11T01:00:00Z",
    awaiting_reply: false,
    silent_hours: 1,
    follow_up_priority: 1,
    follow_up_badge: "已下单",
    follow_up_status: "ordered",
    last_analyzed_at: "2026-12-11T01:05:00Z",
    ...overrides,
  };
}

const mockSettings: AppSettings = {
  account_id: "wxid_self_01",
  preferences: {
    daily_time: "09:00",
    daily_enabled: false,
    appearance: "light",
    reduce_motion: true,
  },
  version: 1,
  timezone: "Asia/Shanghai",
  source: { state: "ready" },
  model: { state: "configured", model_id: "deepseek-chat", connection_state: "ready", runtime_ready: true },
  capabilities: { organize: true, scheduler: true, raw_browser: true },
};

describe("Local Edition final features", () => {
  afterEach(() => {
    cleanup();
    delete document.documentElement.dataset.reduceMotion;
    vi.restoreAllMocks();
  });

  it("matches EU-FH order numbers in workspace search and reflects dynamic interval & manual run", () => {
    const card = makeCard({ tracking_numbers: "EU-FH2612119988" });
    const res = filterMerchants([card], {
      statusFilter: "ordered",
      stageFilter: "all",
      query: "eu-fh2612119988",
      pinnedContactId: null,
    });
    expect(res.items.map((i) => i.contact_id)).toEqual(["wxid_merchant_1"]);

    const tr15 = evaluateAutoPipelineTransition(0, {
      enabled: true,
      interval_minutes: 15,
      running: false,
      phase: "idle",
      completed_seq: 0,
      last_completed_at: null,
      last_note: "",
      last_summary: {},
    });
    expect(tr15.badgeText).toContain("15分钟");

    const trManualPaused = evaluateAutoPipelineTransition(0, {
      enabled: false,
      interval_minutes: 15,
      running: true,
      phase: "sync",
      progress_text: "正在同步微信消息…",
      completed_seq: 0,
      last_completed_at: null,
      last_note: "",
      last_summary: {},
    });
    expect(trManualPaused.running).toBe(true);
    expect(trManualPaused.badgeText).toBe("正在同步微信消息…");
  });

  it("renders inline image preview + lightbox, real filename file card, and voice player in MessageTimeline", async () => {
    const page: TimelinePage = {
      total: 3,
      has_more: false,
      next_cursor: null,
      previous_cursor: null,
      timezone: "Asia/Shanghai",
      sources: [{ conversation_id: "wxid_merchant_1", kind: "private", title: "私聊" }],
      speech: { total: 3, current_id: "m1", index: 1, previous_id: null, next_id: null, positions: [] },
      items: [
        {
          message_id: "wx-cli:wxid_merchant_1:1001",
          conversation_id: "wxid_merchant_1",
          source_title: "私聊",
          source_kind: "private",
          sender: { contact_id: "wxid_merchant_1", display_name: "深圳储能科技", role: "merchant", is_self: false, identity_state: "active" },
          sent_at: "2026-12-11T01:00:00Z",
          kind: "image",
          body: "[图片]",
          revision: 1,
          reply_to: null,
          origin: "archive",
          attachments: [
            {
              id: "media:wx-cli:wxid_merchant_1:1001",
              state: "unfetched",
              mime: null,
              reason: null,
              downloadable: true,
              previewable: true,
              media_kind: "image",
              filename: "wechat-image.jpg",
            },
          ],
        },
        {
          message_id: "wx-cli:wxid_merchant_1:1002",
          conversation_id: "wxid_merchant_1",
          source_title: "私聊",
          source_kind: "private",
          sender: { contact_id: "wxid_merchant_1", display_name: "深圳储能科技", role: "merchant", is_self: false, identity_state: "active" },
          sent_at: "2026-12-11T01:01:00Z",
          kind: "file",
          body: "欧洲电池海运箱单-2026.xlsx",
          revision: 1,
          reply_to: null,
          origin: "archive",
          attachments: [
            {
              id: "media:wx-cli:wxid_merchant_1:1002",
              state: "unfetched",
              mime: null,
              reason: null,
              downloadable: true,
              previewable: false,
              media_kind: "file",
              filename: "欧洲电池海运箱单-2026.xlsx",
            },
          ],
        },
        {
          message_id: "wx-cli:wxid_merchant_1:1003",
          conversation_id: "wxid_merchant_1",
          source_title: "私聊",
          source_kind: "private",
          sender: { contact_id: "wxid_merchant_1", display_name: "深圳储能科技", role: "merchant", is_self: false, identity_state: "active" },
          sent_at: "2026-12-11T01:02:00Z",
          kind: "voice",
          body: "[语音]",
          revision: 1,
          reply_to: null,
          origin: "archive",
          attachments: [
            {
              id: "media:wx-cli:wxid_merchant_1:1003",
              state: "unfetched",
              mime: null,
              reason: null,
              downloadable: true,
              previewable: true,
              media_kind: "voice",
              filename: "wechat-voice.mp3",
            },
          ],
        },
      ],
    };

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      if (url.includes("/messages?")) return jsonResp(page);
      return new Response(new Blob(["FAKE_FILE"]), { status: 200 });
    });

    render(
      <MessageTimeline
        contact={{ account_id: "wxid_self_01", contact_id: "wxid_merchant_1" }}
        revision={1}
      />,
    );

    const thumb = await screen.findByAltText("微信图片预览");
    expect(thumb.getAttribute("src")).toContain("inline=1");

    // Click image thumbnail opens full-screen lightbox preview
    fireEvent.click(thumb);
    expect(await screen.findByRole("dialog", { name: "图片大图预览" })).toBeTruthy();

    // Real filename card & voice audio control rendered
    expect(screen.getAllByText("欧洲电池海运箱单-2026.xlsx").length).toBeGreaterThanOrEqual(1);
    const audioEl = document.querySelector("audio");
    expect(audioEl).not.toBeNull();
    expect(audioEl?.getAttribute("src")).toContain("format=mp3");
  });

  it("configures auto-sync interval and unblocks purged contacts in SettingsPage", async () => {
    const calls: { url: string; method: string; body?: unknown }[] = [];
    let purgedItems = [
      { contact_id: "wxid_friend_99", masked_id: "wxid_fr***d_99", purged_at: "2026-12-11T00:00:00Z" },
    ];

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      const method = (init?.method || "GET").toUpperCase();
      const body = typeof init?.body === "string" ? JSON.parse(init.body) : undefined;
      calls.push({ url, method, body });

      if (url.includes("/api/v2/source/status")) {
        return jsonResp({
          configured: true,
          base_url: "http://127.0.0.1:9100",
          reachable: true,
          ready: true,
          warning_level: "none",
          bound_account_id: "wxid_self_01",
          bound_account_name: "欧区头程阿泽",
          ffmpeg_available: false,
          last_sync_at: null,
          message: "就绪",
        });
      }
      if (url.includes("/api/v2/pipeline/auto-status")) {
        return jsonResp({
          enabled: true,
          interval_minutes: 60,
          min_interval_minutes: 5,
          manual_cooldown_seconds: 30,
          manual_cooldown_remaining_seconds: 0,
          running: false,
          phase: "idle",
          completed_seq: 1,
          last_completed_at: null,
          last_note: "",
          last_summary: {},
        });
      }
      if (url.includes("/api/v2/pipeline/auto-config") && method === "POST") {
        return jsonResp({
          enabled: true,
          interval_minutes: (body as { interval_minutes: number }).interval_minutes,
          min_interval_minutes: 5,
          running: false,
          phase: "idle",
          completed_seq: 1,
          last_completed_at: null,
          last_note: "",
          last_summary: {},
        });
      }
      if (url.includes("/api/v2/contacts/purged/") && method === "DELETE") {
        purgedItems = [];
        return jsonResp({ restored: "wxid_friend_99" });
      }
      if (url.includes("/api/v2/contacts/purged")) {
        return jsonResp({ total: purgedItems.length, items: purgedItems });
      }
      return jsonResp({});
    });

    let manualSyncClicked = 0;
    const { container } = render(
      <SettingsPage
        settings={mockSettings}
        saving={false}
        onSave={async () => {}}
        onManualSync={() => {
          manualSyncClicked += 1;
        }}
      />,
    );

    // Source card footer must split main operational buttons (left) and lightweight help link (right) in one row
    const actionsBar = container.querySelector(".ag-settings-actions");
    expect(actionsBar).not.toBeNull();
    const mainGroup = actionsBar!.querySelector(".ag-settings-actions-main");
    await waitFor(() => {
      expect(mainGroup?.textContent).toContain("检测连接");
    });
    expect(mainGroup?.textContent).toContain("立即同步");
    expect(await screen.findByText(/欧区头程阿泽/)).toBeTruthy();
    const helpBtn = screen.getByRole("button", { name: /连接说明/ });
    expect(helpBtn.classList.contains("ag-settings-help-link")).toBe(true);
    fireEvent.click(screen.getByRole("button", { name: /立即同步/ }));
    expect(manualSyncClicked).toBe(1);

    // Select 15 minutes interval
    const select = await screen.findByLabelText("自动同步频率");
    fireEvent.change(select, { target: { value: "15" } });
    await waitFor(() => {
      expect(calls.some((c) => c.url.includes("/api/v2/pipeline/auto-config") && (c.body as { interval_minutes?: number })?.interval_minutes === 15)).toBe(true);
    });

    // Verify 永久隔离名单 is rendered as its own standalone settings card (separate from 外观与历史数据)
    const appearanceHead = screen.getByText("外观与历史数据");
    const purgedHead = await screen.findByText("永久隔离名单");
    expect(purgedHead.closest(".ag-settings-card")).not.toBeNull();
    expect(purgedHead.closest(".ag-settings-card")).not.toBe(appearanceHead.closest(".ag-settings-card"));
    expect(await screen.findByText("wxid_fr***d_99")).toBeTruthy();

    const unblockBtn = screen.getByRole("button", { name: "解除隔离" });
    fireEvent.click(unblockBtn);
    await waitFor(() => {
      expect(calls.some((c) => c.method === "DELETE" && c.url.includes("/api/v2/contacts/purged/wxid_friend_99"))).toBe(true);
    });
  });

  it("triggers manual immediate sync from top bar and reports cooldown when throttled", async () => {
    let manualCalls = 0;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      const method = (init?.method || "GET").toUpperCase();
      const body = typeof init?.body === "string" ? JSON.parse(init.body) : undefined;

      if (url.endsWith("/api/settings")) return jsonResp(mockSettings);
      if (url.includes("/api/operations")) return jsonResp({ items: [] });
      if (url.includes("/api/v2/source/status")) {
        return jsonResp({
          configured: true,
          base_url: "http://127.0.0.1:9100",
          reachable: true,
          ready: true,
          warning_level: "none",
          bound_account_id: "wxid_self_01",
          last_sync_at: null,
          message: "就绪",
        });
      }
      if (url.includes("/api/v2/merchants")) {
        return jsonResp({
          funnel_counts: { 新建联: 0, 需求沟通: 0, 报价促单: 0, 已下单: 0, 暂缓: 0 },
          status_counts: { todo: 0, scheduled: 0, unconverted: 0, ordered: 0, active: 0, archived: 0 },
          due_count: 0,
          total: 0,
          items: [],
        });
      }
      if (url.includes("/api/v2/pipeline/auto-tick") && method === "POST") {
        if ((body as { manual?: boolean })?.manual) {
          manualCalls += 1;
          return jsonResp({
            enabled: true,
            interval_minutes: 60,
            throttled: true,
            manual_cooldown_remaining_seconds: 22,
            running: false,
            phase: "idle",
            completed_seq: 1,
            last_completed_at: null,
            last_note: "",
            last_summary: {},
          });
        }
        return jsonResp({
          enabled: true,
          interval_minutes: 60,
          running: false,
          phase: "idle",
          completed_seq: 1,
          last_completed_at: null,
          last_note: "",
          last_summary: {},
        });
      }
      if (url.includes("/api/v2/pipeline/auto-status")) {
        return jsonResp({
          enabled: true,
          interval_minutes: 60,
          running: false,
          phase: "idle",
          completed_seq: 1,
          last_completed_at: null,
          last_note: "",
          last_summary: {},
        });
      }
      return jsonResp({});
    });

    render(<App />);
    const syncNowBtns = await screen.findAllByRole("button", { name: "立即同步" });
    fireEvent.click(syncNowBtns[0]);

    await waitFor(() => {
      expect(manualCalls).toBe(1);
    });
    expect(await screen.findByText(/22 秒后再试/)).toBeTruthy();
  });

  it("refreshes SettingsPage 最近同步 when syncCompletedSeq advances and closes Dialog immediately when reduce_motion is enabled", async () => {
    let currentLastSync = "2026-12-01T12:17:00Z";
    const statusUpdates: string[] = [];

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      if (url.includes("/api/v2/source/status")) {
        return jsonResp({
          configured: true,
          base_url: "http://127.0.0.1:9100",
          reachable: true,
          ready: true,
          warning_level: "none",
          bound_account_id: "wxid_self_01",
          last_sync_at: currentLastSync,
          message: "本机 wx-cli 在线",
        });
      }
      if (url.includes("/api/v2/pipeline/auto-status")) {
        return jsonResp({
          enabled: true,
          interval_minutes: 60,
          running: false,
          phase: "idle",
          completed_seq: 1,
          last_completed_at: currentLastSync,
          last_note: "",
          last_summary: {},
        });
      }
      if (url.includes("/api/v2/contacts/purged")) {
        return jsonResp({ total: 0, items: [] });
      }
      return jsonResp({});
    });

    const { rerender } = render(
      <SettingsPage
        settings={{
          ...mockSettings,
          preferences: { ...mockSettings.preferences, reduce_motion: true },
        }}
        saving={false}
        revision={1}
        syncCompletedSeq={1}
        onSourceStatusUpdated={(st) => statusUpdates.push(st.last_sync_at || "")}
        onSave={async () => {}}
      />,
    );

    expect(await screen.findByText("12-01 20:17")).toBeTruthy();

    // Background or manual sync finishes -> syncCompletedSeq increments to 2 -> SettingsPage must refresh 最近同步!
    currentLastSync = "2026-12-11T08:40:00Z";
    rerender(
      <SettingsPage
        settings={{
          ...mockSettings,
          preferences: { ...mockSettings.preferences, reduce_motion: true },
        }}
        saving={false}
        revision={1}
        syncCompletedSeq={2}
        onSourceStatusUpdated={(st) => statusUpdates.push(st.last_sync_at || "")}
        onSave={async () => {}}
      />,
    );

    expect(await screen.findByText("12-11 16:40")).toBeTruthy();
    expect(statusUpdates).toContain("2026-12-11T08:40:00Z");

    // Verify Dialog closes synchronously (0ms, no 180ms invisible backdrop wait) when reduceMotion is active
    document.documentElement.dataset.reduceMotion = "true";
    const dlg = render(
      <Dialog open={true} title="减少动效测试弹窗" onClose={() => {}}>
        <p>内容</p>
      </Dialog>,
    );
    const dialogEl = dlg.container.querySelector("dialog");
    expect(dialogEl?.hasAttribute("open")).toBe(true);
    dlg.rerender(
      <Dialog open={false} title="减少动效测试弹窗" onClose={() => {}}>
        <p>内容</p>
      </Dialog>,
    );
    expect(dialogEl?.hasAttribute("open")).toBe(false);
  });

  it("portals image lightbox directly onto document.body outside .ag-inspector-pane with zoom and friendly title", async () => {
    const page: TimelinePage = {
      total: 1,
      has_more: false,
      next_cursor: null,
      previous_cursor: null,
      timezone: "Asia/Shanghai",
      sources: [{ conversation_id: "wxid_fanfan", kind: "private", title: "私聊" }],
      speech: { total: 1, current_id: "m1", index: 1, previous_id: null, next_id: null, positions: [] },
      items: [
        {
          message_id: "wx-cli:wxid_fanfan:3001",
          conversation_id: "wxid_fanfan",
          source_title: "私聊",
          source_kind: "private",
          sender: { contact_id: "wxid_fanfan", display_name: "Fanfan", role: "merchant", is_self: false, identity_state: "active" },
          sent_at: "2026-12-11T01:30:00Z",
          kind: "image",
          body: "[图片]",
          revision: 1,
          reply_to: null,
          origin: "archive",
          attachments: [
            {
              id: "media:wx-cli:wxid_fanfan:3001",
              state: "unfetched",
              mime: null,
              reason: null,
              downloadable: true,
              previewable: true,
              media_kind: "image",
              filename: "wechat-image.jpg",
            },
          ],
        },
      ],
    };

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      if (url.includes("/messages?")) return jsonResp(page);
      return new Response(new Blob(["FAKE_IMAGE"]), { status: 200 });
    });

    const { container } = render(
      <section className="ag-inspector-pane" data-testid="inspector-pane">
        <div className="ag-inspector-inner">
          <MessageTimeline
            contact={{ account_id: "wxid_self_01", contact_id: "wxid_fanfan" }}
            revision={1}
          />
        </div>
      </section>,
    );

    const thumb = await screen.findByAltText("微信图片预览");
    fireEvent.click(thumb);

    const dialog = await screen.findByRole("dialog", { name: "图片大图预览" });
    const inspectorPane = container.querySelector(".ag-inspector-pane")!;
    // Must escape .ag-inspector-pane (which has backdrop-filter + overflow: hidden) and mount directly under document.body
    expect(inspectorPane.contains(dialog)).toBe(false);
    expect(dialog.parentElement).toBe(document.body);
    // Friendly header context instead of raw placeholder "wechat-image.jpg"
    expect(dialog.textContent).toContain("Fanfan");
    expect(dialog.textContent).not.toContain("wechat-image.jpg");

    const zoomBtn = screen.getByRole("button", { name: "原尺寸放大" });
    fireEvent.click(zoomBtn);
    expect(dialog.querySelector(".message-lightbox-img")?.classList.contains("is-zoomed")).toBe(true);
  });

  it("diagnoses specific image load failure reasons instead of false wx-cli offline text and retries cleanly", async () => {
    let uncachedFixed = false;
    const page: TimelinePage = {
      total: 2,
      has_more: false,
      next_cursor: null,
      previous_cursor: null,
      timezone: "Asia/Shanghai",
      sources: [{ conversation_id: "9988@chatroom", kind: "group", title: "曾依童、主管董盈kiwi等(7人)" }],
      speech: { total: 2, current_id: "m1", index: 1, previous_id: null, next_id: null, positions: [] },
      items: [
        {
          message_id: "wx-cli:9988%40chatroom:4001",
          conversation_id: "9988@chatroom",
          source_title: "曾依童、主管董盈kiwi等(7人)",
          source_kind: "group",
          sender: { contact_id: "wxid_huen", display_name: "商家-huen", role: "merchant", is_self: false, identity_state: "active" },
          sent_at: "2026-11-20T01:55:00Z",
          kind: "image",
          body: "[图片]",
          revision: 1,
          reply_to: null,
          origin: "archive",
          attachments: [
            {
              id: "media:wx-cli:9988%40chatroom:4001",
              state: "unfetched",
              mime: null,
              reason: null,
              downloadable: true,
              previewable: true,
              media_kind: "image",
              filename: "wechat-image.jpg",
            },
          ],
        },
        {
          message_id: "wx-cli:9988%40chatroom:4002",
          conversation_id: "9988@chatroom",
          source_title: "曾依童、主管董盈kiwi等(7人)",
          source_kind: "group",
          sender: { contact_id: "wxid_huen", display_name: "商家-huen", role: "merchant", is_self: false, identity_state: "active" },
          sent_at: "2026-11-20T01:56:00Z",
          kind: "image",
          body: "[图片]",
          revision: 1,
          reply_to: null,
          origin: "archive",
          attachments: [
            {
              id: "media:wx-cli:9988%40chatroom:4002",
              state: "unfetched",
              mime: null,
              reason: null,
              downloadable: true,
              previewable: true,
              media_kind: "image",
              filename: "wechat-image.jpg",
            },
          ],
        },
      ],
    };

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      if (url.includes("/messages?")) return jsonResp(page);
      if (url.includes("4001")) {
        if (uncachedFixed) {
          return new Response(new Blob(["RECOVERED_JPG"], { type: "image/jpeg" }), {
            status: 200,
            headers: { "Content-Type": "image/jpeg" },
          });
        }
        return jsonResp(
          { code: "attachment_not_found", details: { state: "unfetched", reason: "media_not_cached_in_wechat" } },
          404,
        );
      }
      if (url.includes("4002")) {
        return jsonResp(
          { code: "attachment_not_available", details: { state: "unfetched", reason: "media_wxgf_ffmpeg_required" } },
          409,
        );
      }
      return jsonResp({});
    });

    render(
      <MessageTimeline
        contact={{ account_id: "wxid_self_01", contact_id: "wxid_huen" }}
        revision={1}
      />,
    );

    const imgs = await screen.findAllByAltText("微信图片预览");
    expect(imgs.length).toBe(2);

    fireEvent.error(imgs[0]);
    fireEvent.error(imgs[1]);

    expect(await screen.findByText(/本机微信未缓存该图/)).toBeTruthy();
    expect(await screen.findByText(/WXGF 高清图需安装 ffmpeg/)).toBeTruthy();
    expect(screen.queryByText("需启动本机 wx-cli")).toBeNull();

    // Simulate user clicking the image in desktop WeChat to download it locally, then clicking 重试 in EU Desk
    uncachedFixed = true;
    const retryButtons = screen.getAllByRole("button", { name: /重试加载图片|重试/ });
    fireEvent.click(retryButtons[0]);

    await waitFor(() => {
      const recovered = screen.getAllByAltText("微信图片预览");
      expect(recovered.length).toBe(1);
      expect(recovered[0].getAttribute("src")).toContain("retry=1");
    });
  });

  it("splits crowded DemandTimelinePane row buttons into primary 补录单号 + 更多操作 menu + drawer mode tabs", async () => {
    const resolvedPayloads: unknown[] = [];
    const deletedIds: string[] = [];
    const jumpedIds: string[] = [];

    const { container } = render(
      <DemandTimelinePane
        selected={makeCard()}
        entries={[
          {
            entry_id: "dem-1",
            contact_id: "wxid_merchant_1",
            event_date: "2026-12-11",
            category: "备货意向",
            channel: "卡航",
            order_status: "unverified_intent",
            summary: "英国卡航29件/0.98CBM/571KGS，待确认舱位",
            source: "ai",
            evidence_msg_ids: ["m-101"],
            evidence_snippets: [
              {
                message_id: "m-101",
                sent_at: "2026-12-11T02:00:00Z",
                sender_label: "深圳储能科技",
                text: "29件英国卡航",
              },
            ],
            created_at: "2026-12-11T02:00:00Z",
          },
        ]}
        busy={false}
        manualNote=""
        savingNotes={false}
        onChangeManualNote={() => {}}
        onSaveNotes={() => {}}
        onCreateEntry={async () => true}
        onResolveEntry={async (entryId, payload) => {
          resolvedPayloads.push({ entryId, ...payload });
          return true;
        }}
        onCleanupLegacy={async () => {}}
        onDeleteEntry={async (id) => {
          deletedIds.push(id);
        }}
        onCopyOrderNo={() => {}}
        onJumpToMessage={(snip) => jumpedIds.push(snip.message_id)}
      />,
    );

    const rowActions = container.querySelector(".ag-demand-row .ag-demand-row-actions")!;
    // Resting row must NOT render 走了外部 or 取消 inline on the row, nor put AI tag inside rowActions
    expect(rowActions.textContent).toContain("补录单号");
    expect(rowActions.textContent).toContain("看原文");
    expect(rowActions.textContent).not.toContain("走了外部");
    expect(rowActions.textContent).not.toContain("取消");
    expect(rowActions.textContent).not.toContain("AI");

    // Open 更多操作 menu -> reveals 走了外部渠道, 取消备货意向, 删除该条记录
    const moreBtn = screen.getByRole("button", { name: /更多操作/ });
    fireEvent.click(moreBtn);
    const externalMenuItem = await screen.findByRole("menuitem", { name: /走了外部/ });
    expect(screen.getByRole("menuitem", { name: /取消备货/ })).toBeTruthy();
    expect(screen.getByRole("menuitem", { name: /删除/ })).toBeTruthy();

    // Selecting 走了外部 opens the inline resolve drawer pre-selected on external mode
    fireEvent.click(externalMenuItem);
    const noteInput = screen.getByPlaceholderText(/记录流失原因/);
    fireEvent.change(noteInput, { target: { value: "同行海运报价更低" } });

    // Also verify user can switch mode tabs right inside the resolve drawer and back
    const convertTab = screen.getByRole("tab", { name: "补录单号" });
    fireEvent.click(convertTab);
    expect(screen.getByPlaceholderText(/输入平台发货单号/)).toBeTruthy();
    fireEvent.click(screen.getByRole("tab", { name: "走了外部" }));

    fireEvent.click(screen.getByRole("button", { name: "确认核销" }));
    await waitFor(() => {
      expect(resolvedPayloads).toEqual([
        {
          entryId: "dem-1",
          action: "external",
          order_no: "",
          resolution_note: "同行海运报价更低",
        },
      ]);
    });
  });
});
