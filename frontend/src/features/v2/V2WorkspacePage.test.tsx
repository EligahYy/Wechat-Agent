import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type {
  AppSettings,
  V2DemandEntry,
  V2MerchantCard,
  V2MerchantList,
  V2MerchantTodo,
} from "../../api/types";
import { V2WorkspacePage } from "./V2WorkspacePage";

const requestMock = vi.fn();

vi.mock("../../api/client", () => ({
  request: (...args: unknown[]) => requestMock(...args),
  messageFor: (err: unknown) => String(err),
}));

const baseSettings: AppSettings = {
  account_id: "acc1",
  preferences: {
    daily_time: "09:00",
    daily_enabled: false,
    appearance: "light",
    reduce_motion: true,
  },
  version: 1,
  timezone: "Asia/Shanghai",
  source: { state: "ready" },
  model: { state: "ready", model_id: "gpt-4o-mini" },
  capabilities: { organize: true, scheduler: false, raw_browser: true },
};

function makeCard(overrides: Partial<V2MerchantCard> = {}): V2MerchantCard {
  return {
    contact_id: "m1",
    role: "merchant",
    role_version: 1,
    role_locked: true,
    suggested_role: "merchant",
    role_reason: "",
    display_name: "聚.",
    copy_name: "聚.",
    stage: "询价中",
    stage_locked: false,
    goods_summary: "英国与德国灯具",
    route_quote: "英国海派",
    blocker: "",
    summary: "待核实下单",
    evidence_msg_ids: [],
    evidence_snippets: [],
    manual_note: "",
    tracking_numbers: "",
    next_follow_up_at: null,
    next_action: "",
    open_todo_count: 1,
    manual_open_todo_count: 0,
    ai_open_todo_count: 1,
    last_followed_at: null,
    last_message_at: "2026-12-10T01:00:00Z",
    awaiting_reply: false,
    silent_hours: 5,
    follow_up_priority: 0,
    follow_up_badge: "AI待办 1项",
    follow_up_status: "todo",
    last_analyzed_at: "2026-12-10T01:05:00Z",
    ...overrides,
  };
}

describe("V2WorkspacePage queue auto-advance, todo sync, contact remarks & company linking", () => {
  let cardsById: Record<string, V2MerchantCard>;
  let todosById: Record<string, V2MerchantTodo[]>;
  let entriesById: Record<string, V2DemandEntry[]>;

  beforeEach(() => {
    requestMock.mockReset();
    cardsById = {
      m1: makeCard({ contact_id: "m1", display_name: "聚.", copy_name: "聚." }),
      m2: makeCard({
        contact_id: "m2",
        display_name: "喜盈运营小李",
        copy_name: "喜盈运营小李",
        stage: "待破冰",
        follow_up_badge: "AI待办 1项",
      }),
    };
    todosById = {
      m1: [
        {
          todo_id: "td-vi-1",
          contact_id: "m1",
          title: "核实平台未下单：英国59件/2.01CBM",
          due_date: null,
          status: "open",
          source: "ai",
          evidence_msg_id: null,
          evidence_snippet: null,
          completion_note: "",
          created_at: "2026-12-10T01:00:00Z",
          updated_at: "2026-12-10T01:00:00Z",
          completed_at: null,
        },
      ],
      m2: [
        {
          todo_id: "td-ice-2",
          contact_id: "m2",
          title: "新客破冰：了解欧区头程货品与目的国需求",
          due_date: null,
          status: "open",
          source: "ai",
          evidence_msg_id: null,
          evidence_snippet: null,
          completion_note: "",
          created_at: "2026-12-10T01:00:00Z",
          updated_at: "2026-12-10T01:00:00Z",
          completed_at: null,
        },
      ],
    };
    entriesById = {
      m1: [
        {
          entry_id: "de-1",
          contact_id: "m1",
          event_date: "2026-12-08",
          category: "备货意向",
          summary: "英国59件/2.01CBM",
          order_no: "",
          channel: "海运",
          order_status: "unverified_intent",
          resolution_note: "",
          source: "ai",
          evidence_msg_ids: [],
          evidence_snippets: [],
          created_at: "2026-12-08T08:00:00Z",
        },
      ],
      m2: [],
    };

    requestMock.mockImplementation(async (url: string, init?: RequestInit) => {
      const method = (init?.method || "GET").toUpperCase();
      if (url.startsWith("/api/v2/merchants?") && method === "GET") {
        const items = Object.values(cardsById);
        const list: V2MerchantList = {
          funnel_counts: {
            待破冰: items.filter((x) => x.stage === "待破冰").length,
            需求沟通: items.filter((x) => x.stage === "需求沟通").length,
            询价中: items.filter((x) => x.stage === "询价中").length,
            方案对接: 0,
            备货中: items.filter((x) => x.stage === "备货中").length,
            暂缓: items.filter((x) => x.stage === "暂缓").length,
            无效: 0,
          },
          status_counts: {
            pending_confirm: 0,
            todo: items.filter((x) => x.follow_up_status === "todo").length,
            scheduled: 0,
            unconverted: items.filter((x) => x.stage !== "备货中" && x.stage !== "暂缓").length,
            ordered: items.filter((x) => x.stage === "备货中").length,
            active: items.filter((x) => x.stage !== "暂缓").length,
            archived: items.filter((x) => x.stage === "暂缓").length,
          },
          due_count: items.filter((x) => x.follow_up_status === "todo").length,
          total: items.length,
          items,
        };
        return list;
      }
      const todoMatch = /^\/api\/v2\/merchants\/([^/]+)\/todos\?/.exec(url);
      if (todoMatch && method === "GET") {
        return { items: [...(todosById[todoMatch[1]] || [])] };
      }
      const logMatch = /^\/api\/v2\/merchants\/([^/]+)\/logs\?/.exec(url);
      if (logMatch && method === "GET") {
        return { items: [] };
      }
      const deMatch = /^\/api\/v2\/merchants\/([^/]+)\/demand-entries\?/.exec(url);
      if (deMatch && method === "GET") {
        return { items: [...(entriesById[deMatch[1]] || [])] };
      }
      if (url === "/api/v2/merchants/m1" && method === "PATCH") {
        const body = JSON.parse(String(init?.body || "{}"));
        if (body.stage === "暂缓") {
          todosById.m1 = [];
          cardsById.m1 = makeCard({
            contact_id: "m1",
            stage: "暂缓",
            stage_locked: true,
            open_todo_count: 0,
            ai_open_todo_count: 0,
            follow_up_status: "archived",
            follow_up_priority: 5,
            follow_up_badge: "已暂缓",
          });
        }
        return cardsById.m1;
      }
      if (url === "/api/v2/merchants/m2" && method === "PATCH") {
        const body = JSON.parse(String(init?.body || "{}"));
        if (body.stage === "需求沟通") {
          todosById.m2 = [];
          cardsById.m2 = makeCard({
            ...cardsById.m2,
            stage: "需求沟通",
            stage_locked: true,
            open_todo_count: 0,
            ai_open_todo_count: 0,
            follow_up_status: "normal",
            follow_up_priority: 3,
            follow_up_badge: "活跃 5h",
          });
        }
        return cardsById.m2;
      }
      if (url === "/api/v2/merchants/m1/todos/td-vi-1" && method === "PATCH") {
        const doneTodo: V2MerchantTodo = {
          ...todosById.m1[0],
          status: "done",
        };
        todosById.m1 = [doneTodo];
        cardsById.m1 = makeCard({
          contact_id: "m1",
          open_todo_count: 0,
          ai_open_todo_count: 0,
          follow_up_status: "normal",
          follow_up_priority: 3,
          follow_up_badge: "活跃 5h",
        });
        return { todo: doneTodo, card: cardsById.m1 };
      }
      if (url === "/api/v2/contacts/m1/remark" && method === "PATCH") {
        const body = JSON.parse(String(init?.body || "{}"));
        cardsById.m1 = {
          ...cardsById.m1,
          display_name: body.custom_remark || cardsById.m1.copy_name,
          custom_remark: body.custom_remark || "",
          contact_note: body.contact_note || "",
          manual_note: body.contact_note || "",
        } as V2MerchantCard;
        return {
          contact_id: "m1",
          display_name: cardsById.m1.display_name,
          custom_remark: body.custom_remark || "",
          copy_name: "聚.",
          contact_note: body.contact_note || "",
          card: cardsById.m1,
        };
      }
      if (url.startsWith("/api/v2/merchants/m1/company-candidates?") && method === "GET") {
        return {
          items: [
            {
              contact_id: "m2",
              display_name: "喜盈运营小李",
              copy_name: "喜盈运营小李",
              role: "merchant",
              stage: "待破冰",
              shared_group_title: "喜盈甄选头程对接群",
              linked_to_primary_id: null,
              linked_to_primary_name: "",
            },
          ],
        };
      }
      if (url === "/api/v2/merchants/m1/company-links" && method === "POST") {
        const body = JSON.parse(String(init?.body || "{}"));
        delete cardsById.m2;
        cardsById.m1 = {
          ...cardsById.m1,
          linked_members: [
            {
              contact_id: "m2",
              display_name: "喜盈运营小李",
              copy_name: "喜盈运营小李",
              role_label: body.role_label || "",
            },
          ],
        } as V2MerchantCard;
        return { primary_contact_id: "m1", card: cardsById.m1 };
      }
      throw new Error(`Unhandled mock URL: ${method} ${url}`);
    });
  });

  it("auto-advances right detail pane to next merchant when pausing or completing all todos removes merchant from 待跟进", async () => {
    const user = userEvent.setup();
    render(<V2WorkspacePage settings={baseSettings} revision={1} notify={vi.fn()} />);

    expect(await screen.findByRole("heading", { name: "聚." })).toBeInTheDocument();

    // Complete the only open todo on m1 without next follow-up -> m1 leaves 待跟进, right pane advances to m2!
    await user.click(await screen.findByRole("button", { name: /完成待办：核实平台未下单/ }));
    await user.click(screen.getByRole("button", { name: "确认完成" }));

    await waitFor(() => {
      expect(screen.getByRole("heading", { name: "喜盈运营小李" })).toBeInTheDocument();
    });
    expect(screen.queryByText("已移出当前筛选")).toBeNull();
  });

  it("reloads todos in place when stage changes inside 未转化商家", async () => {
    const user = userEvent.setup();
    render(<V2WorkspacePage settings={baseSettings} revision={1} notify={vi.fn()} />);

    await screen.findByRole("heading", { name: "聚." });
    await user.click(screen.getByRole("tab", { name: /未转化商家/ }));
    await user.click(screen.getByText("喜盈运营小李"));
    expect(await screen.findByText(/新客破冰/)).toBeInTheDocument();

    const stageGroup = screen.getByRole("group", { name: "一键流转转化阶段" });
    const reqBtn = Array.from(stageGroup.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("聊需求"),
    );
    await user.click(reqBtn!);

    await waitFor(() => {
      expect(screen.queryByText(/新客破冰/)).toBeNull();
    });
    expect(screen.getByRole("heading", { name: "喜盈运营小李" })).toBeInTheDocument();
  });

  it("supports creating contact remark and linking same-company contacts from the workspace header", async () => {
    const user = userEvent.setup();
    render(<V2WorkspacePage settings={baseSettings} revision={1} notify={vi.fn()} />);

    expect(await screen.findByRole("heading", { name: "聚." })).toBeInTheDocument();

    // 1) Create contact remark & note
    await user.click(screen.getByRole("button", { name: /备注/ }));
    await user.type(screen.getByLabelText("联系人备注名"), "喜盈甄选-张总");
    await user.type(screen.getByLabelText("联系人备注说明"), "主营德国灯具，决策人");
    await user.click(screen.getByRole("button", { name: "保存联系人备注" }));

    expect(await screen.findByRole("heading", { name: "喜盈甄选-张总" })).toBeInTheDocument();

    // 2) Link same-company contact m2
    await user.click(screen.getByRole("button", { name: /关联同公司/ }));
    expect(await screen.findByText(/喜盈甄选头程对接群/)).toBeInTheDocument();
    await user.type(screen.getByLabelText("同公司成员分工标签"), "运营");
    await user.click(screen.getByRole("button", { name: "关联 喜盈运营小李" }));

    expect(await screen.findByText(/喜盈运营小李/)).toBeInTheDocument();
    expect(screen.getByText(/运营/)).toBeInTheDocument();
  });
});
