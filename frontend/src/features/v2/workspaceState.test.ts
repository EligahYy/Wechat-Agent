import { describe, expect, it } from "vitest";
import type { V2DemandEntry, V2MerchantCard, V2MerchantList } from "../../api/types";
import { beijingDateFromIso, beijingOffsetDate, formatBeijingShortTime } from "./beijingTime";
import {
  countStagesInStatus,
  evaluateAutoPipelineTransition,
  groupDemandEntriesByDate,
  filterMerchants,
  mergeMerchantList,
  isSuspectedNonMerchant,
  removeMerchantFromList,
  formatCompactScheduleTag,
  formatStageLabel,
  groupTodoMerchantsBySchedule,
  nextPipelineStage,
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
    stage: "询价中",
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
  it("applies orthogonal status and stage filters while excluding archived from active unless searching", () => {
    const items = [
      makeCard({ contact_id: "m1", stage: "询价中", follow_up_status: "todo" }),
      makeCard({ contact_id: "m2", stage: "需求沟通", follow_up_status: "todo" }),
      makeCard({ contact_id: "m3", stage: "询价中", follow_up_status: "scheduled", follow_up_priority: 4 }),
      makeCard({ contact_id: "m4", display_name: "法国暂缓王总", stage: "暂缓", follow_up_status: "archived", follow_up_priority: 5 }),
    ];

    const r1 = filterMerchants(items, {
      statusFilter: "todo",
      stageFilter: "询价中",
      query: "",
      pinnedContactId: null,
    });
    expect(r1.items.map((x) => x.contact_id)).toEqual(["m1", "m3"]);
    expect(r1.pinnedOutOfFilter).toBe(false);

    const r2 = filterMerchants(items, {
      statusFilter: "active",
      stageFilter: "all",
      query: "",
      pinnedContactId: null,
    });
    expect(r2.items.map((x) => x.contact_id)).toEqual(["m1", "m2", "m3"]);

    const r3 = filterMerchants(items, {
      statusFilter: "active",
      stageFilter: "all",
      query: "法国暂缓",
      pinnedContactId: null,
    });
    expect(r3.items.map((x) => x.contact_id)).toEqual(["m4"]);
  });

  it("pins the currently selected merchant when a follow-up moves it out of the active filter", () => {
    const items = [
      makeCard({ contact_id: "m1", stage: "询价中", follow_up_status: "normal", follow_up_priority: 3 }),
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

  it("merges updated merchant card in place and recalculates funnel and status counts", () => {
    const list: V2MerchantList = {
      funnel_counts: { 待破冰: 0, 需求沟通: 1, 询价中: 1, 方案对接: 0, 备货中: 0, 暂缓: 0, 无效: 0 },
      status_counts: { pending_confirm: 0, todo: 1, scheduled: 1, active: 2, archived: 0 },
      due_count: 1,
      total: 2,
      items: [
        makeCard({ contact_id: "m1", stage: "询价中", follow_up_status: "todo", follow_up_priority: 0 }),
        makeCard({ contact_id: "m2", stage: "需求沟通", follow_up_status: "scheduled", follow_up_priority: 4 }),
      ],
    };

    const updated = makeCard({
      contact_id: "m1",
      stage: "方案对接",
      follow_up_status: "scheduled",
      follow_up_priority: 4,
      follow_up_badge: "3天后跟进",
    });
    const merged = mergeMerchantList(list, updated);
    expect(merged.status_counts).toEqual({ pending_confirm: 0, todo: 0, scheduled: 2, active: 2, archived: 0 });
    expect(merged.funnel_counts["询价中"]).toBe(0);
    expect(merged.funnel_counts["方案对接"]).toBe(1);
    expect(merged.due_count).toBe(0);
    expect(merged.items.find((x) => x.contact_id === "m1")?.stage).toBe("方案对接");

    const removed = removeMerchantFromList(merged, "m2");
    expect(removed.items.map((x) => x.contact_id)).toEqual(["m1"]);
    expect(removed.status_counts?.active).toBe(1);
    expect(removed.total).toBe(1);
  });

  it("computes stage counts dynamically scoped to the active status tab", () => {
    const items = [
      makeCard({ contact_id: "m1", stage: "备货中", follow_up_status: "todo" }),
      makeCard({ contact_id: "m2", stage: "待破冰", follow_up_status: "normal" }),
      makeCard({ contact_id: "m3", stage: "需求沟通", follow_up_status: "scheduled" }),
    ];
    const todoCounts = countStagesInStatus(items, "todo");
    expect(todoCounts.total).toBe(2);
    expect(todoCounts.byStage["备货中"]).toBe(1);
    expect(todoCounts.byStage["需求沟通"]).toBe(1);
    expect(todoCounts.byStage["待破冰"]).toBe(0);

    const activeCounts = countStagesInStatus(items, "active");
    expect(activeCounts.total).toBe(3);
    expect(activeCounts.byStage["待破冰"]).toBe(1);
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
      mk("4", "2026-12-01", "异常卡点", ""), // legacy row without order_status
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

  it("supports 5-tab pending_confirm lifecycle filtering and auto-pipeline completed_seq transitions", () => {
    const items = [
      makeCard({ contact_id: "c_sug", stage: "询价中", follow_up_status: "pending_confirm", follow_up_priority: 1 }),
      makeCard({ contact_id: "c_todo", stage: "方案对接", follow_up_status: "todo", follow_up_priority: 0 }),
      makeCard({ contact_id: "c_sched", stage: "需求沟通", follow_up_status: "scheduled", follow_up_priority: 4 }),
      makeCard({ contact_id: "c_norm", stage: "备货中", follow_up_status: "normal", follow_up_priority: 3 }),
    ];

    const pendingRes = filterMerchants(items, {
      statusFilter: "pending_confirm",
      stageFilter: "all",
      query: "",
      pinnedContactId: null,
    });
    expect(pendingRes.items.map((x) => x.contact_id)).toEqual(["c_sug"]);

    const pendingStages = countStagesInStatus(items, "pending_confirm");
    expect(pendingStages.total).toBe(1);
    expect(pendingStages.byStage["询价中"]).toBe(1);

    // Baseline mount while running shows backend progress_text without forcing redundant reload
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
    expect(init.enabled).toBe(true);
    expect(init.running).toBe(true);
    expect(init.badgeText).toBe("正在整理待办（余 5 位）…");

    // Subsequent completed_seq bump triggers silent reload and displays active standby state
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
    expect(next.nextSeq).toBe(4);
    expect(next.enabled).toBe(true);
    expect(next.running).toBe(false);
    expect(next.badgeText).toBe("自动同步运行中 · 每60分钟");

    // Paused state disables running indicator and displays paused badge
    const paused = evaluateAutoPipelineTransition(4, {
      enabled: false,
      running: false,
      phase: "idle",
      progress_text: "已暂停",
      completed_seq: 4,
      last_completed_at: "2026-12-10T05:00:00Z",
      last_note: "",
      last_summary: {},
    });
    expect(paused.shouldReload).toBe(false);
    expect(paused.enabled).toBe(false);
    expect(paused.running).toBe(false);
    expect(paused.badgeText).toBe("自动同步已暂停");
  });

  it("filters suspected non-merchants (suppressing role_locked merchants) and resolves reactivation target stage", () => {
    const items = [
      makeCard({ contact_id: "c_sus", stage: "待破冰", follow_up_status: "pending_confirm", suggested_role: "provider", role_locked: false }),
      makeCard({ contact_id: "c_confirmed", stage: "待破冰", follow_up_status: "pending_confirm", suggested_role: "provider", role_locked: true }),
      makeCard({ contact_id: "c_normal", stage: "询价中", follow_up_status: "pending_confirm", suggested_role: "merchant", role_locked: false }),
    ];

    expect(isSuspectedNonMerchant(items[0])).toBe(true);
    expect(isSuspectedNonMerchant(items[1])).toBe(false);

    const counts = countStagesInStatus(items, "pending_confirm");
    expect(counts.total).toBe(3);
    expect(counts.suspectedCount).toBe(1);

    const filtered = filterMerchants(items, {
      statusFilter: "pending_confirm",
      stageFilter: "all",
      query: "",
      pinnedContactId: null,
      suspectedOnly: true,
    });
    expect(filtered.items.map((x) => x.contact_id)).toEqual(["c_sus"]);

    expect(resolveReactivatedStage(makeCard({ stage: "暂缓", shipment_batch_count: 2, goods_summary: "", route_quote: "" }))).toBe("备货中");
    expect(resolveReactivatedStage(makeCard({ stage: "暂缓", shipment_batch_count: 0, route_quote: "德国海运 12/kg", goods_summary: "灯具" }))).toBe("询价中");
    expect(resolveReactivatedStage(makeCard({ stage: "无效", shipment_batch_count: 0, route_quote: "", goods_summary: "陶瓷餐具" }))).toBe("需求沟通");
    expect(resolveReactivatedStage(makeCard({ stage: "无效", shipment_batch_count: 0, route_quote: "", goods_summary: "" }))).toBe("待破冰");
  });

  it("merges todo and scheduled chronologically and groups into non-empty schedule sections", () => {
    const today = "2026-12-10";
    const items = [
      makeCard({ contact_id: "later", follow_up_status: "scheduled", follow_up_priority: 4, next_follow_up_at: "2026-12-25", next_todo_due_date: "2026-12-25", open_todo_count: 1, awaiting_reply: false }),
      makeCard({ contact_id: "week", follow_up_status: "scheduled", follow_up_priority: 4, next_follow_up_at: "2026-12-14", next_todo_due_date: "2026-12-14", open_todo_count: 1, awaiting_reply: false }),
      makeCard({ contact_id: "tomorrow", follow_up_status: "scheduled", follow_up_priority: 4, next_follow_up_at: "2026-12-11", next_todo_due_date: "2026-12-11", open_todo_count: 1, awaiting_reply: false }),
      makeCard({ contact_id: "reply", follow_up_status: "todo", follow_up_priority: 0, next_follow_up_at: null, next_todo_due_date: null, open_todo_count: 0, awaiting_reply: true, silent_hours: 3, follow_up_badge: "私聊待回 3h" }),
      makeCard({ contact_id: "immediate", follow_up_status: "todo", follow_up_priority: 0, next_follow_up_at: null, next_todo_due_date: null, open_todo_count: 1, awaiting_reply: false }),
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
      "immediate",
      "reply",
      "tomorrow",
      "week",
      "later",
    ]);

    const groups = groupTodoMerchantsBySchedule(filtered.items, today);
    expect(groups.map((g) => g.key)).toEqual(["today", "tomorrow", "week", "later"]);
    expect(groups.map((g) => g.label)).toEqual(["今日与尽快", "明天", "近 7 天", "后续排期"]);
    expect(groups[0].items.map((x) => x.contact_id)).toEqual(["overdue", "today_due", "immediate", "reply"]);
    expect(groups[1].items.map((x) => x.contact_id)).toEqual(["tomorrow"]);
    expect(groups[2].items.map((x) => x.contact_id)).toEqual(["week"]);
    expect(groups[3].items.map((x) => x.contact_id)).toEqual(["later"]);

    // Omits empty groups
    const onlyLater = groupTodoMerchantsBySchedule([items[0]], today);
    expect(onlyLater.map((g) => g.key)).toEqual(["later"]);

    // Compact tags
    expect(formatCompactScheduleTag(items[6], today)).toEqual({ text: "逾期 2天", tone: "urgent" });
    expect(formatCompactScheduleTag(items[5], today)).toEqual({ text: "今天", tone: "today" });
    expect(formatCompactScheduleTag(items[4], today)).toEqual({ text: "尽快", tone: "today" });
    expect(formatCompactScheduleTag(items[2], today)).toEqual({ text: "明天", tone: "upcoming" });
    expect(formatCompactScheduleTag(items[1], today)).toEqual({ text: "4天后", tone: "upcoming" });
    expect(formatCompactScheduleTag(items[0], today)).toEqual({ text: "12-25", tone: "muted" });
    expect(formatStageLabel("待破冰")).toBe("新建联");
    expect(formatStageLabel("需求沟通")).toBe("聊需求");
    expect(formatStageLabel("询价中")).toBe("已报价");
    expect(formatStageLabel("方案对接")).toBe("待下单");
    expect(formatStageLabel("备货中")).toBe("已下单");
    expect(formatStageLabel("暂缓")).toBe("已暂缓");
    expect(nextPipelineStage("待破冰")).toBe("需求沟通");
    expect(nextPipelineStage("备货中")).toBeNull();
  });
});
