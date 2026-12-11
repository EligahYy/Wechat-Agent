import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type {
  AppSettings,
  V2MerchantCard,
  V2MerchantList,
  V2MerchantTodo,
} from "../../api/types";

const requestMock = vi.fn();

vi.mock("../../api/client", () => ({
  request: (...args: unknown[]) => requestMock(...args),
  messageFor: (err: unknown) => (err instanceof Error ? err.message : String(err)),
}));

import { V2WorkspacePage } from "./V2WorkspacePage";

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
  model: { state: "configured", model_id: "gpt-test", runtime_ready: true },
  capabilities: { organize: true, scheduler: true, raw_browser: true },
};

function makeCard(overrides: Partial<V2MerchantCard> = {}): V2MerchantCard {
  return {
    contact_id: "m1",
    role: "merchant",
    role_version: 1,
    role_locked: true,
    display_name: "聚.",
    custom_remark: "",
    contact_note: "档案下方备注内容",
    copy_name: "聚.",
    linked_members: [],
    stage: "方案对接",
    stage_locked: false,
    goods_summary: "英国59件",
    route_quote: "海派13.5",
    blocker: "",
    summary: "待下单",
    evidence_msg_ids: [],
    evidence_snippets: [],
    suggested_role: "merchant",
    role_reason: "",
    manual_note: "档案下方备注内容",
    tracking_numbers: "",
    next_follow_up_at: null,
    next_action: "核实平台未下单",
    open_todo_count: 1,
    manual_open_todo_count: 0,
    manual_immediate_todo_count: 0,
    ai_open_todo_count: 1,
    ai_immediate_todo_count: 1,
    suggested_todo_count: 0,
    next_todo_title: "核实平台未下单",
    next_todo_due_date: null,
    demand_entry_count: 1,
    shipment_batch_count: 0,
    unverified_intent_count: 1,
    last_order_date: null,
    last_followed_at: null,
    last_message_at: "2026-12-10T03:00:00Z",
    awaiting_reply: false,
    silent_hours: 5,
    follow_up_priority: 0,
    follow_up_badge: "AI待办",
    follow_up_status: "todo",
    last_analyzed_at: "2026-12-10T03:05:00Z",
    ...overrides,
  };
}

describe("V2WorkspacePage Scheme A compact header, queue auto-advance & multi-company primary switch", () => {
  let cardsById: Record<string, V2MerchantCard>;
  let todosByContact: Record<string, V2MerchantTodo[]>;

  beforeEach(() => {
    requestMock.mockReset();
    cardsById = {
      m1: makeCard({
        contact_id: "m1",
        display_name: "聚.",
        copy_name: "聚.",
        stage: "方案对接",
        open_todo_count: 1,
        ai_open_todo_count: 1,
        ai_immediate_todo_count: 1,
        follow_up_status: "todo",
      }),
      m2: makeCard({
        contact_id: "m2",
        display_name: "喜盈运营小李",
        copy_name: "喜盈运营小李",
        stage: "待破冰",
        open_todo_count: 1,
        ai_open_todo_count: 1,
        ai_immediate_todo_count: 1,
        next_todo_title: "新客破冰：了解欧区头程货品与目的国需求",
        follow_up_status: "todo",
      }),
      m3: makeCard({
        contact_id: "m3",
        display_name: "喜盈老板张总",
        copy_name: "A001张总",
        stage: "待破冰",
        open_todo_count: 0,
        ai_open_todo_count: 0,
        ai_immediate_todo_count: 0,
        follow_up_status: "normal",
        follow_up_priority: 3,
      }),
    };
    todosByContact = {
      m1: [
        {
          todo_id: "td-m1",
          contact_id: "m1",
          title: "核实平台未下单：英国59件",
          due_date: null,
          status: "open",
          source: "ai",
          evidence_msg_id: null,
          evidence_snippet: null,
          completion_note: "",
          created_at: "2026-12-10T03:00:00Z",
          updated_at: "2026-12-10T03:00:00Z",
          completed_at: null,
        },
      ],
      m2: [
        {
          todo_id: "td-ice",
          contact_id: "m2",
          title: "新客破冰：了解欧区头程货品与目的国需求",
          due_date: null,
          status: "open",
          source: "ai",
          evidence_msg_id: null,
          evidence_snippet: null,
          completion_note: "",
          created_at: "2026-12-10T02:00:00Z",
          updated_at: "2026-12-10T02:00:00Z",
          completed_at: null,
        },
      ],
      m3: [],
    };

    requestMock.mockImplementation(async (url: string, init?: RequestInit) => {
      const method = (init?.method || "GET").toUpperCase();
      if (url.startsWith("/api/v2/merchants?")) {
        const items = Object.values(cardsById);
        const res: V2MerchantList = {
          funnel_counts: {
            待破冰: 2,
            需求沟通: 0,
            询价中: 0,
            方案对接: 1,
            备货中: 0,
            暂缓: 0,
            无效: 0,
          },
          status_counts: {
            pending_confirm: 0,
            todo: items.filter((c) => c.follow_up_status === "todo").length,
            scheduled: 0,
            unconverted: items.filter((c) => c.stage !== "备货中" && c.stage !== "暂缓").length,
            ordered: 0,
            active: items.length,
            archived: 0,
          },
          due_count: items.filter((c) => c.follow_up_status === "todo").length,
          total: items.length,
          items,
        };
        return res;
      }
      const todosMatch = url.match(/^\/api\/v2\/merchants\/([^/]+)\/todos\?/);
      if (todosMatch && method === "GET") {
        const cid = decodeURIComponent(todosMatch[1]);
        return { items: todosByContact[cid] || [] };
      }
      if (url.includes("/demand-entries?") && method === "GET") {
        return { items: [] };
      }
      if (url.includes("/logs?") && method === "GET") {
        return { items: [] };
      }
      if (url === "/api/v2/merchants/m2" && method === "PATCH") {
        const body = JSON.parse(String(init?.body || "{}"));
        if (body.stage && body.stage !== "待破冰") {
          todosByContact.m2 = [];
        }
        cardsById.m2 = makeCard({
          ...cardsById.m2,
          stage: body.stage || cardsById.m2.stage,
          stage_locked: true,
          open_todo_count: todosByContact.m2.length,
          ai_open_todo_count: todosByContact.m2.length,
          ai_immediate_todo_count: todosByContact.m2.length,
          next_todo_title: "",
          follow_up_status: todosByContact.m2.length ? "todo" : "normal",
          follow_up_priority: todosByContact.m2.length ? 0 : 3,
          follow_up_badge: "活跃 5h",
        });
        return cardsById.m2;
      }
      if (url === "/api/v2/merchants/m1/todos/td-m1" && method === "PATCH") {
        const doneTodo: V2MerchantTodo = {
          ...todosByContact.m1[0],
          status: "done",
          completed_at: "2026-12-10T08:00:00Z",
        };
        todosByContact.m1 = [doneTodo];
        cardsById.m1 = makeCard({
          ...cardsById.m1,
          open_todo_count: 0,
          ai_open_todo_count: 0,
          ai_immediate_todo_count: 0,
          next_todo_title: "",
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
        } as V2MerchantCard;
        return {
          contact_id: "m1",
          display_name: cardsById.m1.display_name,
          custom_remark: body.custom_remark || "",
          copy_name: "聚.",
          contact_note: cardsById.m1.contact_note,
          card: cardsById.m1,
        };
      }
      if (url.startsWith("/api/v2/merchants/m1/company-candidates?") && method === "GET") {
        const linkedSet = new Set((cardsById.m1?.linked_members || []).map((m) => m.contact_id));
        const allCands = [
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
          {
            contact_id: "m3",
            display_name: "喜盈老板张总",
            copy_name: "A001张总",
            role: "merchant",
            stage: "待破冰",
            shared_group_title: "喜盈甄选头程对接群",
            linked_to_primary_id: null,
            linked_to_primary_name: "",
          },
        ];
        return { items: allCands.filter((c) => !linkedSet.has(c.contact_id)) };
      }
      if (url.startsWith("/api/v2/merchants/m3/company-candidates?") && method === "GET") {
        return { items: [] };
      }
      if (url === "/api/v2/merchants/m1/company-links" && method === "POST") {
        const body = JSON.parse(String(init?.body || "{}"));
        const target =
          body.member_contact_id === "m2"
            ? { contact_id: "m2", display_name: "喜盈运营小李", copy_name: "喜盈运营小李" }
            : { contact_id: "m3", display_name: "喜盈老板张总", copy_name: "A001张总" };
        delete cardsById[body.member_contact_id];
        cardsById.m1 = {
          ...cardsById.m1,
          linked_members: [
            ...(cardsById.m1.linked_members || []),
            {
              ...target,
              role_label: body.role_label || "",
            },
          ],
        } as V2MerchantCard;
        return { primary_contact_id: "m1", card: cardsById.m1 };
      }
      if (url === "/api/v2/merchants/m1/company-primary" && method === "POST") {
        const oldM1 = cardsById.m1;
        delete cardsById.m1;
        todosByContact.m3 = todosByContact.m1;
        cardsById.m3 = makeCard({
          contact_id: "m3",
          display_name: "喜盈老板张总",
          copy_name: "A001张总",
          stage: oldM1.stage,
          open_todo_count: oldM1.open_todo_count,
          ai_open_todo_count: oldM1.ai_open_todo_count,
          ai_immediate_todo_count: oldM1.ai_immediate_todo_count,
          follow_up_status: oldM1.follow_up_status,
          linked_members: [
            {
              contact_id: "m2",
              display_name: "喜盈运营小李",
              copy_name: "喜盈运营小李",
              role_label: "运营",
            },
            {
              contact_id: "m1",
              display_name: oldM1.display_name,
              copy_name: oldM1.copy_name,
              role_label: "",
            },
          ],
        });
        return { primary_contact_id: "m3", card: cardsById.m3 };
      }
      throw new Error(`Unhandled mock URL: ${method} ${url}`);
    });
  });

  it("auto-advances right detail pane to next merchant when completing all todos removes merchant from 待跟进", async () => {
    const user = userEvent.setup();
    render(<V2WorkspacePage settings={baseSettings} revision={1} notify={vi.fn()} />);

    expect(await screen.findByRole("heading", { name: "聚." })).toBeInTheDocument();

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
    await screen.findByRole("heading", { name: "喜盈运营小李" });
    expect((await screen.findAllByText(/新客破冰/)).length).toBeGreaterThan(0);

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

  it("keeps archive note out of header tags, places company capsule after WeChat name, supports continuous multi-linking and 1-click primary switch", async () => {
    const user = userEvent.setup();
    render(<V2WorkspacePage settings={baseSettings} revision={1} notify={vi.fn()} />);

    expect(await screen.findByRole("heading", { name: "聚." })).toBeInTheDocument();

    // Archive manual_note must NOT render as a top header tag
    expect(screen.queryByText(/备注：档案下方备注内容/)).toBeNull();

    // 1) Click top 备注 capsule -> opens floating mini bubble that ONLY edits remark name (no 备注说明 input!)
    await user.click(screen.getByRole("button", { name: "编辑联系人备注名" }));
    expect(screen.getByRole("dialog", { name: "修改联系人备注名" })).toBeInTheDocument();
    expect(screen.queryByLabelText("联系人备注说明")).toBeNull();
    await user.type(screen.getByLabelText("联系人备注名"), "喜盈单证小王");
    await user.click(screen.getByRole("button", { name: "保存备注名" }));

    expect(await screen.findByRole("heading", { name: "喜盈单证小王" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /微信: 聚\./ })).toBeInTheDocument();

    // 2) Click inline same-company capsule right after WeChat name & link TWO members continuously (no redundant 分工 inputs!)
    await user.click(screen.getByRole("button", { name: /同公司/ }));
    expect(await screen.findAllByText(/喜盈甄选头程对接群/)).toHaveLength(2);
    expect(screen.queryByLabelText("同公司成员分工标签")).toBeNull();
    expect(screen.queryByRole("group", { name: "快捷分工标签" })).toBeNull();

    await user.click(screen.getByRole("button", { name: "关联 喜盈运营小李" }));

    // Panel stays open! Candidate m3 is still right there for continuous linking!
    expect(await screen.findByRole("button", { name: "关联 喜盈老板张总" })).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "关联 喜盈老板张总" }));

    // Inline capsule after WeChat name shows multi-member summary ("运营·喜盈运营小李 等2人")
    expect(await screen.findByRole("button", { name: /喜盈运营小李 等2人/ })).toBeInTheDocument();

    // Left queue card displays compact same-company count badge ("共3人")
    expect(screen.getByText("共3人")).toBeInTheDocument();

    // 3) Click "设为主卡" on 喜盈老板张总 -> losslessly switches primary card to 喜盈老板张总!
    await user.click(screen.getByRole("button", { name: "设为主卡 喜盈老板张总" }));
    expect(await screen.findByRole("heading", { name: "喜盈老板张总" })).toBeInTheDocument();

    // 4) Escape dismisses open company popover and stage filter popover
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("dialog", { name: "同公司成员管理" })).toBeNull();

    await user.click(screen.getByRole("button", { name: /阶段/ }));
    expect(screen.getByRole("menu", { name: "按阶段筛选" })).toBeInTheDocument();
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("menu", { name: "按阶段筛选" })).toBeNull();
  });
});
