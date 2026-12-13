import { describe, expect, it } from "vitest";
import type { V2DemandEntry, V2MerchantCard, V2MerchantList } from "../../api/types";
import { beijingDateFromIso, beijingOffsetDate, formatBeijingShortTime } from "./beijingTime";
import {
  ORDERED_STAGES,
  UNCONVERTED_STAGES,
  compareOrderedMerchants,
  countStagesInStatus,
  evaluateAutoPipelineTransition,
  filterMerchants,
  formatCompactScheduleTag,
  formatStageLabel,
  groupDemandEntriesByDate,
  groupTodoMerchantsBySchedule,
  inferFollowUpStatus,
  isSuspectedNonMerchant,
  mergeMerchantList,
  nextPipelineStage,
  removeMerchantFromList,
  resolveReactivatedStage,
} from "./workspaceState";

function makeCard(overrides: Partial<V2MerchantCard> = {}): V2MerchantCard {
  return {
    contact_id: "m1",
    role: "merchant",
    role_version: 1,
    suggested_role: "merchant",
    role_reason: "",
    display_name: "欧洲灯具张总",
    copy_name: "欧洲灯具张总",
    stage: "报价促单",
    stage_locked: false,
    goods_summary: "灯具 10方",
    route_quote: "德国海派",
    blocker: "比价中",
    summary: "已报价",
    evidence_msg_ids: [],
    evidence_snippets: [],
    manual_note: "",
    tracking_numbers: "",
    next_follow_up_at: null,
    next_action: "",
    last_followed_at: null,
    last_message_at: "2026-12-09T02:00:00Z",
    awaiting_reply: true,
    silent_hours: 2,
    follow_up_priority: 0,
    follow_up_badge: "待回复 2h",
    follow_up_status: "todo",
    last_analyzed_at: "2026-12-09T02:01:00Z",
    ...overrides,
  };
}

describe("beijingTime", () => {
  it("converts UTC late-night timestamps to next Beijing day", () => {
    expect(beijingDateFromIso("2026-12-08T18:30:00Z")).toBe("2026-12-09");
    expect(beijingDateFromIso("2026-12-09T02:00:00+08:00")).toBe("2026-12-09");
    expect(beijingDateFromIso(null)).toBeNull();
    expect(beijingOffsetDate(0, new Date("2026-12-08T18:30:00Z"))).toBe("2026-12-09");
    expect(beijingOffsetDate(3, new Date("2026-12-08T18:30:00Z"))).toBe("2026-12-12");
    expect(formatBeijingShortTime("2026-12-08T18:30:00Z")).toBe("12-09 02:30");
  });
});

describe("workspaceState", () => {
  it("isolates ordered ('已下单') merchants from unconverted & todo pools and sorts ordered pool by repurchase signals", () => {
    expect(UNCONVERTED_STAGES).toEqual(["新建联", "需求沟通", "报价促单"]);
    expect(ORDERED_STAGES).toEqual(["已下单"]);

    const today = "2026-12-10";
    const items = [
      makeCard({ contact_id: "m_unc_todo", stage: "报价促单", follow_up_status: "todo" }),
      makeCard({ contact_id: "m_unc_norm", stage: "需求沟通", follow_up_status: "normal", follow_up_priority: 3 }),
      makeCard({
        contact_id: "m_ord_recent",
        stage: "已下单",
        follow_up_status: "ordered",
        follow_up_priority: 3,
        follow_up_badge: "上次下单 2天前 · 共2单",
        shipment_batch_count: 2,
        last_order_date: "2026-12-08",
        open_todo_count: 0,
        unverified_intent_count: 0,
      }),
      makeCard({
        contact_id: "m_ord_old",
        stage: "已下单",
        follow_up_status: "ordered",
        follow_up_priority: 3,
        follow_up_badge: "上次下单 20天前 · 共4单",
        shipment_batch_count: 4,
        last_order_date: "2026-11-20",
        open_todo_count: 0,
        unverified_intent_count: 0,
      }),
      makeCard({
        contact_id: "m_ord_intent",
        stage: "已下单",
        follow_up_status: "ordered",
        follow_up_priority: 2,
        follow_up_badge: "新意向 2批未见单",
        shipment_batch_count: 3,
        last_order_date: "2026-12-05",
        open_todo_count: 0,
        unverified_intent_count: 2,
      }),
      makeCard({
        contact_id: "m_ord_manual",
        stage: "已下单",
        follow_up_status: "ordered",
        follow_up_priority: 2,
        follow_up_badge: "复购待跟进",
        shipment_batch_count: 1,
        last_order_date: "2026-12-09",
        open_todo_count: 1,
        manual_open_todo_count: 1,
        unverified_intent_count: 0,
      }),
      makeCard({ contact_id: "m_pau", display_name: "法国暂缓王总", stage: "暂缓", follow_up_status: "archived", follow_up_priority: 5 }),
    ];

    expect(inferFollowUpStatus(items[2])).toBe("ordered");
    expect(inferFollowUpStatus(items[6])).toBe("archived");

    // 1) 'todo' strictly excludes '已下单' (even with manual open todo) and '暂缓'
    const todoRes = filterMerchants(items, {
      statusFilter: "todo",
      stageFilter: "all",
      query: "",
      pinnedContactId: null,
      todayStr: today,
    });
    expect(todoRes.items.map((x) => x.contact_id)).toEqual(["m_unc_todo", "m_ord_manual"]);

    // 2) 'unconverted' strictly returns only the 4 pre-order stages
    const uncRes = filterMerchants(items, {
      statusFilter: "unconverted",
      stageFilter: "all",
      query: "",
      pinnedContactId: null,
    });
    expect(uncRes.items.map((x) => x.contact_id)).toEqual(["m_unc_todo", "m_unc_norm"]);

    // 3) 'ordered' returns only '已下单', ordered: manual due/open -> unverified intent -> oldest last_order_date
    const ordRes = filterMerchants(items, {
      statusFilter: "ordered",
      stageFilter: "all",
      query: "",
      pinnedContactId: null,
      todayStr: today,
    });
    expect(ordRes.items.map((x) => x.contact_id)).toEqual([
      "m_ord_manual",
      "m_ord_intent",
      "m_ord_old",
      "m_ord_recent",
    ]);
    expect(compareOrderedMerchants(items[5], items[4], today)).toBeLessThan(0);

    // Compact tag on ordered merchants highlights manual/intent items vs muted plain history
    expect(formatCompactScheduleTag(items[4], today)).toEqual({ text: "新意向 2批未见单", tone: "today" });
    expect(formatCompactScheduleTag(items[3], today)).toEqual({ text: "上次下单 20天前 · 共4单", tone: "muted" });
  });

  it("pins the currently selected merchant when a follow-up moves it out of the active filter", () => {
    const items = [
      makeCard({ contact_id: "m1", stage: "报价促单", follow_up_status: "normal", follow_up_priority: 3 }),
      makeCard({ contact_id: "m2", stage: "需求沟通", follow_up_status: "todo", follow_up_priority: 0 }),
    ];

    const pinned = filterMerchants(items, {
      statusFilter: "todo",
      stageFilter: "all",
      query: "",
      pinnedContactId: "m1",
    });
    expect(pinned.items.map((x) => x.contact_id)).toEqual(["m1", "m2"]);
    expect(pinned.pinnedOutOfFilter).toBe(true);

    const unpinned = filterMerchants(items, {
      statusFilter: "todo",
      stageFilter: "all",
      query: "",
      pinnedContactId: "m2",
    });
    expect(unpinned.items.map((x) => x.contact_id)).toEqual(["m2"]);
    expect(unpinned.pinnedOutOfFilter).toBe(false);
  });

  it("merges updated merchant card in place and recalculates unconverted & ordered counts", () => {
    const list: V2MerchantList = {
      funnel_counts: { 新建联: 0, 需求沟通: 1, 报价促单: 1, 已下单: 0, 暂缓: 0 },
      status_counts: { pending_confirm: 0, todo: 1, scheduled: 1, unconverted: 2, ordered: 0, active: 2, archived: 0 },
      due_count: 1,
      total: 2,
      items: [
        makeCard({ contact_id: "m1", stage: "报价促单", follow_up_status: "todo", follow_up_priority: 0 }),
        makeCard({ contact_id: "m2", stage: "需求沟通", follow_up_status: "scheduled", follow_up_priority: 4 }),
      ],
    };

    const updated = makeCard({
      contact_id: "m1",
      stage: "已下单",
      follow_up_status: "ordered",
      follow_up_priority: 3,
      follow_up_badge: "今日下单 · 共1单",
    });
    const merged = mergeMerchantList(list, updated);
    expect(merged.status_counts).toEqual({
      pending_confirm: 0,
      todo: 0,
      scheduled: 1,
      unconverted: 1,
      ordered: 1,
      active: 2,
      archived: 0,
    });
    expect(merged.funnel_counts["报价促单"]).toBe(0);
    expect(merged.funnel_counts["已下单"]).toBe(1);
    expect(merged.due_count).toBe(0);

    const removed = removeMerchantFromList(merged, "m2");
    expect(removed.items.map((x) => x.contact_id)).toEqual(["m1"]);
    expect(removed.status_counts?.ordered).toBe(1);
    expect(removed.status_counts?.unconverted).toBe(0);
    expect(removed.total).toBe(1);
  });

  it("computes stage counts dynamically scoped to unconverted, todo, and ordered tabs", () => {
    const items = [
      makeCard({ contact_id: "m1", stage: "已下单", follow_up_status: "ordered" }),
      makeCard({ contact_id: "m2", stage: "新建联", follow_up_status: "normal" }),
      makeCard({ contact_id: "m3", stage: "需求沟通", follow_up_status: "scheduled" }),
    ];
    const todoCounts = countStagesInStatus(items, "todo");
    expect(todoCounts.total).toBe(1);
    expect(todoCounts.byStage["已下单"]).toBe(0);
    expect(todoCounts.byStage["需求沟通"]).toBe(1);

    const uncCounts = countStagesInStatus(items, "unconverted");
    expect(uncCounts.total).toBe(2);
    expect(uncCounts.byStage["新建联"]).toBe(1);
    expect(uncCounts.byStage["已下单"]).toBe(0);

    const ordCounts = countStagesInStatus(items, "ordered");
    expect(ordCounts.total).toBe(1);
    expect(ordCounts.byStage["已下单"]).toBe(1);
  });

  it("groups demand entries by date with order_status filter, legacy fallback, and limit collapse", () => {
    const mk = (
      id: string,
      event_date: string,
      category: V2DemandEntry["category"],
      order_no = "",
      order_status?: V2DemandEntry["order_status"],
    ): V2DemandEntry => ({
      entry_id: id,
      contact_id: "m1",
      event_date,
      category,
      summary: `记录 ${id}`,
      order_no,
      channel: "海运",
      order_status,
      resolution_note: "",
      source: "ai",
      evidence_msg_ids: [],
      evidence_snippets: [],
      created_at: `${event_date}T08:00:00Z`,
    });
    const entries = [
      mk("1", "2026-12-09", "发货批次", "EU-FH261209001", "ordered"),
      mk("2", "2026-12-09", "备货意向", "", "unverified_intent"),
      mk("3", "2026-12-08", "备货意向", "", "external"),
      mk("4", "2026-12-01", "异常卡点", ""),
    ];

    const collapsed = groupDemandEntriesByDate(entries, "all", 2);
    expect(collapsed.totalMatching).toBe(4);
    expect(collapsed.hiddenCount).toBe(2);
    expect(collapsed.groups).toHaveLength(1);
    expect(collapsed.groups[0].date).toBe("2026-12-09");

    const ordered = groupDemandEntriesByDate(entries, "ordered");
    expect(ordered.totalMatching).toBe(1);
    expect(ordered.groups[0].items[0].order_no).toBe("EU-FH261209001");

    const unverified = groupDemandEntriesByDate(entries, "unverified_intent");
    expect(unverified.totalMatching).toBe(2);

    const closed = groupDemandEntriesByDate(entries, "closed");
    expect(closed.totalMatching).toBe(1);
    expect(closed.groups[0].items[0].entry_id).toBe("3");
  });

  it("evaluates auto-pipeline completed_seq transitions and filters suspected non-merchants", () => {
    const init = evaluateAutoPipelineTransition(null, {
      enabled: true,
      running: true,
      phase: "refresh_cards",
      progress_text: "正在整理待办（余 5 位）…",
      completed_seq: 3,
      last_completed_at: null,
      last_note: "",
      last_summary: {},
    });
    expect(init.shouldReload).toBe(false);
    expect(init.nextSeq).toBe(3);
    expect(init.badgeText).toBe("正在整理待办（余 5 位）…");

    const next = evaluateAutoPipelineTransition(3, {
      enabled: true,
      running: false,
      phase: "idle",
      progress_text: "",
      completed_seq: 4,
      last_completed_at: "2026-12-10T05:00:00Z",
      last_note: "sync_succeeded",
      last_summary: { cards_refreshed: 2 },
    });
    expect(next.shouldReload).toBe(true);
    expect(next.badgeText).toBe("自动同步运行中 · 每60分钟");

    const items = [
      makeCard({ contact_id: "c_sus", stage: "新建联", follow_up_status: "todo", suggested_role: "provider", role_locked: false }),
      makeCard({ contact_id: "c_confirmed", stage: "新建联", follow_up_status: "todo", suggested_role: "provider", role_locked: true }),
      makeCard({ contact_id: "c_normal", stage: "报价促单", follow_up_status: "normal", suggested_role: "merchant", role_locked: false }),
    ];
    expect(isSuspectedNonMerchant(items[0])).toBe(true);
    expect(isSuspectedNonMerchant(items[1])).toBe(false);

    const counts = countStagesInStatus(items, "unconverted");
    expect(counts.total).toBe(3);
    expect(counts.suspectedCount).toBe(1);

    const filtered = filterMerchants(items, {
      statusFilter: "unconverted",
      stageFilter: "all",
      query: "",
      pinnedContactId: null,
      suspectedOnly: true,
    });
    expect(filtered.items.map((x) => x.contact_id)).toEqual(["c_sus"]);

    expect(resolveReactivatedStage(makeCard({ stage: "暂缓", shipment_batch_count: 2, goods_summary: "", route_quote: "" }))).toBe("已下单");
    expect(resolveReactivatedStage(makeCard({ stage: "暂缓", shipment_batch_count: 0, route_quote: "德国海运 12/kg", goods_summary: "灯具" }))).toBe("报价促单");
    expect(resolveReactivatedStage(makeCard({ stage: "暂缓", shipment_batch_count: 0, route_quote: "", goods_summary: "陶瓷餐具" }))).toBe("需求沟通");
    expect(resolveReactivatedStage(makeCard({ stage: "暂缓", shipment_batch_count: 0, route_quote: "", goods_summary: "" }))).toBe("新建联");
  });

  it("places AI-only immediate todos after manual immediate todos and private awaiting reply inside 今日与尽快", () => {
    const today = "2026-12-10";
    const items = [
      makeCard({ contact_id: "later", follow_up_status: "scheduled", follow_up_priority: 4, next_follow_up_at: "2026-12-25", next_todo_due_date: "2026-12-25", open_todo_count: 1, awaiting_reply: false }),
      makeCard({ contact_id: "week", follow_up_status: "scheduled", follow_up_priority: 4, next_follow_up_at: "2026-12-14", next_todo_due_date: "2026-12-14", open_todo_count: 1, awaiting_reply: false }),
      makeCard({ contact_id: "tomorrow", follow_up_status: "scheduled", follow_up_priority: 4, next_follow_up_at: "2026-12-11", next_todo_due_date: "2026-12-11", open_todo_count: 1, awaiting_reply: false }),
      makeCard({
        contact_id: "ai_immediate",
        follow_up_status: "todo",
        follow_up_priority: 0,
        next_follow_up_at: null,
        next_todo_due_date: null,
        open_todo_count: 1,
        manual_open_todo_count: 0,
        ai_open_todo_count: 1,
        awaiting_reply: false,
        follow_up_badge: "AI待办 1项",
      }),
      makeCard({ contact_id: "reply", follow_up_status: "todo", follow_up_priority: 0, next_follow_up_at: null, next_todo_due_date: null, open_todo_count: 0, awaiting_reply: true, silent_hours: 3, follow_up_badge: "私聊待回 3h" }),
      makeCard({
        contact_id: "manual_immediate",
        follow_up_status: "todo",
        follow_up_priority: 0,
        next_follow_up_at: null,
        next_todo_due_date: null,
        open_todo_count: 1,
        manual_open_todo_count: 1,
        ai_open_todo_count: 0,
        awaiting_reply: false,
      }),
      makeCard({ contact_id: "today_due", follow_up_status: "todo", follow_up_priority: 0, next_follow_up_at: "2026-12-10", next_todo_due_date: "2026-12-10", open_todo_count: 1, awaiting_reply: false }),
      makeCard({ contact_id: "overdue", follow_up_status: "todo", follow_up_priority: 0, next_follow_up_at: "2026-12-08", next_todo_due_date: "2026-12-08", open_todo_count: 1, awaiting_reply: false }),
    ];

    const filtered = filterMerchants(items, {
      statusFilter: "todo",
      stageFilter: "all",
      query: "",
      pinnedContactId: null,
      todayStr: today,
    });
    expect(filtered.items.map((x) => x.contact_id)).toEqual([
      "overdue",
      "today_due",
      "manual_immediate",
      "reply",
      "ai_immediate",
      "tomorrow",
      "week",
      "later",
    ]);

    const groups = groupTodoMerchantsBySchedule(filtered.items, today);
    expect(groups[0].items.map((x) => x.contact_id)).toEqual([
      "overdue",
      "today_due",
      "manual_immediate",
      "reply",
      "ai_immediate",
    ]);

    expect(formatCompactScheduleTag(items[7], today)).toEqual({ text: "逾期 2天", tone: "urgent" });
    expect(formatCompactScheduleTag(items[6], today)).toEqual({ text: "今天", tone: "today" });
    expect(formatCompactScheduleTag(items[3], today)).toEqual({ text: "AI待办", tone: "today" });
    expect(formatStageLabel("已下单")).toBe("已下单");
    expect(nextPipelineStage("已下单")).toBeNull();
  });

  it("ranks all unconverted customers (including AI todos) ahead of 已下单 老客复购 inside 今日与尽快", () => {
    const today = "2026-12-13";
    const items = [
      makeCard({
        contact_id: "ord_overdue",
        stage: "已下单",
        follow_up_status: "ordered",
        follow_up_priority: 2,
        follow_up_badge: "老客复购",
        in_todo_inbox: true,
        open_todo_count: 1,
        manual_open_todo_count: 1,
        next_follow_up_at: "2026-12-10",
        next_todo_due_date: "2026-12-10",
        silent_hours: 1,
      }),
      makeCard({
        contact_id: "ord_ai_intent",
        stage: "已下单",
        follow_up_status: "ordered",
        follow_up_priority: 2,
        follow_up_badge: "老客复购",
        in_todo_inbox: true,
        open_todo_count: 1,
        ai_open_todo_count: 1,
        ai_immediate_todo_count: 1,
        silent_hours: 1,
      }),
      makeCard({
        contact_id: "unc_ai_quote",
        stage: "报价促单",
        follow_up_status: "todo",
        follow_up_priority: 0,
        follow_up_badge: "AI待办 1项",
        in_todo_inbox: true,
        open_todo_count: 1,
        ai_open_todo_count: 1,
        ai_immediate_todo_count: 1,
        silent_hours: 75,
      }),
      makeCard({
        contact_id: "unc_ai_icebreak",
        stage: "新建联",
        follow_up_status: "todo",
        follow_up_priority: 0,
        follow_up_badge: "AI待办 1项",
        in_todo_inbox: true,
        open_todo_count: 1,
        ai_open_todo_count: 1,
        ai_immediate_todo_count: 1,
        silent_hours: 80,
      }),
      makeCard({
        contact_id: "unc_manual",
        stage: "需求沟通",
        follow_up_status: "todo",
        follow_up_priority: 0,
        in_todo_inbox: true,
        open_todo_count: 1,
        manual_open_todo_count: 1,
        manual_immediate_todo_count: 1,
        silent_hours: 20,
      }),
    ];

    const groups = groupTodoMerchantsBySchedule(items, today);
    expect(groups).toHaveLength(1);
    expect(groups[0].key).toBe("today");
    expect(groups[0].items.map((x) => x.contact_id)).toEqual([
      "unc_manual",
      "unc_ai_quote",
      "unc_ai_icebreak",
      "ord_overdue",
      "ord_ai_intent",
    ]);
  });

  it("keeps a merchant with both future manual schedule and immediate AI todo inside 今日与尽快 below 72h reply", () => {
    const today = "2026-12-10";
    const futurePlusAi = makeCard({
      contact_id: "future_plus_ai",
      follow_up_status: "todo",
      follow_up_priority: 0,
      follow_up_badge: "AI待办 2项",
      next_follow_up_at: "2026-12-25",
      next_todo_due_date: null,
      open_todo_count: 2,
      manual_open_todo_count: 1,
      manual_immediate_todo_count: 0,
      ai_open_todo_count: 1,
      ai_immediate_todo_count: 1,
      awaiting_reply: false,
    });
    const reply = makeCard({
      contact_id: "reply_72h",
      follow_up_status: "todo",
      follow_up_priority: 0,
      follow_up_badge: "私聊待回 4h",
      next_follow_up_at: null,
      next_todo_due_date: null,
      open_todo_count: 0,
      awaiting_reply: true,
      silent_hours: 4,
    });
    const pureFuture = makeCard({
      contact_id: "pure_future",
      follow_up_status: "scheduled",
      follow_up_priority: 4,
      follow_up_badge: "15天后跟进",
      next_follow_up_at: "2026-12-25",
      next_todo_due_date: "2026-12-25",
      open_todo_count: 1,
      manual_open_todo_count: 1,
      manual_immediate_todo_count: 0,
      ai_open_todo_count: 0,
      ai_immediate_todo_count: 0,
      awaiting_reply: false,
    });

    const groups = groupTodoMerchantsBySchedule([pureFuture, futurePlusAi, reply], today);
    expect(groups.map((g) => g.key)).toEqual(["today", "later"]);
    expect(groups[0].items.map((x) => x.contact_id)).toEqual(["reply_72h", "future_plus_ai"]);
    expect(groups[1].items.map((x) => x.contact_id)).toEqual(["pure_future"]);
    expect(formatCompactScheduleTag(futurePlusAi, today)).toEqual({ text: "AI待办", tone: "today" });
  });
});

describe("resolveNextActiveIdAfterUpdate", () => {
  it("advances selection to the next merchant at the same index when active merchant leaves current list, or null when empty", async () => {
    const mod = await import("./workspaceState");
    const resolveNext = (mod as Record<string, unknown>).resolveNextActiveIdAfterUpdate as (
      prev: V2MerchantCard[],
      next: V2MerchantCard[],
      activeId: string | null,
    ) => string | null;

    expect(typeof resolveNext).toBe("function");
    const m1 = makeCard({ contact_id: "m1" });
    const m2 = makeCard({ contact_id: "m2" });
    const m3 = makeCard({ contact_id: "m3" });

    // Middle item leaves -> advances down to m3 (not jumping up to m1)
    expect(resolveNext([m1, m2, m3], [m1, m3], "m2")).toBe("m3");
    // First item leaves -> advances to m2
    expect(resolveNext([m1, m2, m3], [m2, m3], "m1")).toBe("m2");
    // Last item leaves -> falls back to new last item m2
    expect(resolveNext([m1, m2, m3], [m1, m2], "m3")).toBe("m2");
    // Only item leaves -> returns null so right pane shows clean empty state
    expect(resolveNext([m1], [], "m1")).toBeNull();
    // Item remains in list -> stays selected
    expect(resolveNext([m1, m2], [m1, m2], "m2")).toBe("m2");
  });
});
