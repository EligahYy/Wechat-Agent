import type {
  V2AutoPipelineStatus,
  V2Channel,
  V2DemandEntry,
  V2DemandFilter,
  V2DemandOrderStatus,
  V2FollowUpStatus,
  V2MerchantCard,
  V2MerchantList,
  V2ScheduleGroup,
  V2ScheduleGroupKey,
  V2Stage,
  V2StatusFilter,
} from "../../api/types";
import { beijingOffsetDate } from "./beijingTime";

export const UNCONVERTED_STAGES: V2Stage[] = [
  "新建联",
  "需求沟通",
  "报价促单",
];

export const ORDERED_STAGES: V2Stage[] = ["已下单"];

export const PIPELINE_STAGES: V2Stage[] = [
  ...UNCONVERTED_STAGES,
  ...ORDERED_STAGES,
];

export const STAGE_LABELS: Record<V2Stage, string> = {
  新建联: "新建联",
  需求沟通: "需求沟通",
  报价促单: "报价促单",
  已下单: "已下单",
  暂缓: "已暂缓",
};

const LEGACY_STAGE_DISPLAY: Record<string, string> = {
  待破冰: "新建联",
  询价中: "报价促单",
  方案对接: "报价促单",
  备货中: "已下单",
  无效: "已暂缓",
};

export function formatStageLabel(stage: string): string {
  return STAGE_LABELS[stage as V2Stage] || LEGACY_STAGE_DISPLAY[stage] || stage;
}

export function nextPipelineStage(stage: V2Stage): V2Stage | null {
  const idx = PIPELINE_STAGES.indexOf(stage);
  if (idx < 0 || idx >= PIPELINE_STAGES.length - 1) return null;
  return PIPELINE_STAGES[idx + 1];
}

export type ContactDraft = {
  manualNote: string;
  dirty: boolean;
};

export function inferFollowUpStatus(card: V2MerchantCard): V2FollowUpStatus {
  if (card.stage === "暂缓") return "archived";
  if (card.stage === "已下单") return "ordered";
  if (card.follow_up_status) return card.follow_up_status;
  if (card.follow_up_priority === 0) return "todo";
  if (card.next_follow_up_at) return "scheduled";
  return "normal";
}

export function isSuspectedNonMerchant(card: V2MerchantCard): boolean {
  return !card.role_locked && Boolean(card.suggested_role) && card.suggested_role !== "merchant";
}

export function resolveReactivatedStage(card: V2MerchantCard): V2Stage {
  if ((card.shipment_batch_count ?? 0) > 0) return "已下单";
  if ((card.route_quote || "").trim()) return "报价促单";
  if ((card.goods_summary || "").trim()) return "需求沟通";
  return "新建联";
}

function parseIsoDayMs(dayStr: string | null | undefined): number | null {
  if (!dayStr) return null;
  const match = /^(\d{4})-(\d{2})-(\d{2})/.exec(dayStr.trim());
  if (!match) return null;
  return Date.UTC(Number(match[1]), Number(match[2]) - 1, Number(match[3]));
}

function diffDaysIso(dueStr: string | null | undefined, todayStr: string): number | null {
  const dueMs = parseIsoDayMs(dueStr);
  const todayMs = parseIsoDayMs(todayStr);
  if (dueMs === null || todayMs === null) return null;
  return Math.round((dueMs - todayMs) / 86_400_000);
}

function effectiveDueDate(card: V2MerchantCard): string | null {
  const source =
    card.next_todo_due_date !== undefined ? card.next_todo_due_date : card.next_follow_up_at;
  const raw = (source ?? "").trim();
  return raw ? raw.slice(0, 10) : null;
}

export function isCardInTodoInbox(card: V2MerchantCard, todayStr: string): boolean {
  if (card.stage === "暂缓") return false;
  if (typeof card.in_todo_inbox === "boolean") {
    return card.in_todo_inbox;
  }
  if (card.stage === "已下单") {
    const due = effectiveDueDate(card);
    const diff = diffDaysIso(due, todayStr);
    if (diff !== null && diff <= 0) return true;
    if (diff === null && (card.open_todo_count ?? 0) > 0) return true;
    return false;
  }
  const status = inferFollowUpStatus(card);
  return status === "todo" || status === "scheduled";
}

function effectiveTodoSchedule(
  card: V2MerchantCard,
  todayStr: string,
): { due: string | null; diff: number | null } {
  const due = effectiveDueDate(card);
  const diff = diffDaysIso(due, todayStr);
  if (inferFollowUpStatus(card) === "todo" && diff !== null && diff > 0) {
    return { due: null, diff: null };
  }
  if (card.stage === "已下单" && isCardInTodoInbox(card, todayStr) && diff !== null && diff > 0) {
    return { due: null, diff: null };
  }
  return { due, diff };
}

function resolvedManualOpenCount(card: V2MerchantCard): number {
  if (typeof card.manual_open_todo_count === "number") {
    return card.manual_open_todo_count;
  }
  const totalOpen = card.open_todo_count ?? 0;
  const aiOpen = card.ai_open_todo_count ?? card.ai_immediate_todo_count ?? 0;
  return Math.max(0, totalOpen - aiOpen);
}

function resolvedManualImmediateCount(card: V2MerchantCard): number {
  if (typeof card.manual_immediate_todo_count === "number") {
    return card.manual_immediate_todo_count;
  }
  if (card.follow_up_badge?.startsWith("AI待办")) {
    return 0;
  }
  return resolvedManualOpenCount(card);
}

function resolvedAiImmediateCount(card: V2MerchantCard): number {
  if (typeof card.ai_immediate_todo_count === "number") {
    return card.ai_immediate_todo_count;
  }
  return card.ai_open_todo_count ?? 0;
}

function scheduleSortTuple(card: V2MerchantCard, todayStr: string): [number, number] {
  if (card.campaign_only_todo) {
    return [4.5, card.silent_hours ?? 999999];
  }
  const { diff } = effectiveTodoSchedule(card, todayStr);
  const manualImmediate = resolvedManualImmediateCount(card);
  const aiImmediate = resolvedAiImmediateCount(card);

  // 已下单（老客复购）：整体优先级低于所有未转化（未下单）待跟进客户，排在「今日与尽快」末尾
  if (card.stage === "已下单") {
    if (diff !== null && diff < 0) {
      return [4.1, diff];
    }
    if (diff === 0) {
      return [4.2, 0];
    }
    if (manualImmediate > 0) {
      return [4.3, -manualImmediate];
    }
    if (aiImmediate > 0 || (card.open_todo_count ?? 0) > 0) {
      return [4.4, -(aiImmediate || card.open_todo_count || 1)];
    }
    return [4.45, card.silent_hours ?? 999999];
  }

  if (diff !== null && diff < 0) {
    return [0, diff];
  }
  if (diff === 0) {
    return [1, 0];
  }
  if (diff === null && manualImmediate > 0) {
    return [2, -manualImmediate];
  }
  const status = inferFollowUpStatus(card);
  if (diff === null && status === "todo" && card.awaiting_reply) {
    return [3, card.silent_hours ?? 999999];
  }
  if (diff === null && (aiImmediate > 0 || (card.open_todo_count ?? 0) > 0)) {
    return [4, -(aiImmediate || card.open_todo_count || 1)];
  }
  if (diff !== null && diff > 0) {
    return [5, diff];
  }
  return [6, card.silent_hours ?? 999999];
}

export function compareTodoChronology(
  a: V2MerchantCard,
  b: V2MerchantCard,
  todayStr: string,
): number {
  const [ar, asub] = scheduleSortTuple(a, todayStr);
  const [br, bsub] = scheduleSortTuple(b, todayStr);
  if (ar !== br) return ar - br;
  if (asub !== bsub) return asub - bsub;
  return (a.silent_hours ?? 999999) - (b.silent_hours ?? 999999);
}

function orderedSortTuple(card: V2MerchantCard, todayStr: string): [number, number] {
  const due = effectiveDueDate(card);
  const diff = diffDaysIso(due, todayStr);
  if ((diff !== null && diff <= 0) || (diff === null && (card.open_todo_count ?? 0) > 0)) {
    return [0, diff ?? 0];
  }
  const intents = card.unverified_intent_count ?? 0;
  if (intents > 0) {
    return [1, -intents];
  }
  if (diff !== null && diff > 0) {
    return [2, diff];
  }
  const lastOrderDiff = diffDaysIso(card.last_order_date, todayStr);
  if (lastOrderDiff !== null) {
    const daysSinceOrder = Math.max(0, -lastOrderDiff);
    return [3, -daysSinceOrder];
  }
  return [4, card.silent_hours ?? 999999];
}

export function compareOrderedMerchants(
  a: V2MerchantCard,
  b: V2MerchantCard,
  todayStr: string,
): number {
  const [ar, asub] = orderedSortTuple(a, todayStr);
  const [br, bsub] = orderedSortTuple(b, todayStr);
  if (ar !== br) return ar - br;
  if (asub !== bsub) return asub - bsub;
  return (a.silent_hours ?? 999999) - (b.silent_hours ?? 999999);
}

const SCHEDULE_GROUP_LABELS: Record<V2ScheduleGroupKey, string> = {
  today: "今日与尽快",
  campaign: "本轮价卡触达",
  tomorrow: "明天",
  week: "近 7 天",
  later: "后续排期",
};

const SCHEDULE_GROUP_ORDER: V2ScheduleGroupKey[] = [
  "today",
  "campaign",
  "tomorrow",
  "week",
  "later",
];

export function groupTodoMerchantsBySchedule(
  items: V2MerchantCard[],
  todayStr: string,
): V2ScheduleGroup[] {
  const sorted = [...items].sort((a, b) => compareTodoChronology(a, b, todayStr));
  const buckets: Record<V2ScheduleGroupKey, V2MerchantCard[]> = {
    today: [],
    campaign: [],
    tomorrow: [],
    week: [],
    later: [],
  };

  for (const card of sorted) {
    if (card.campaign_only_todo) {
      buckets.campaign.push(card);
      continue;
    }
    if (card.stage === "已下单") {
      buckets.today.push(card);
      continue;
    }
    const { diff } = effectiveTodoSchedule(card, todayStr);
    if (diff === null || diff <= 0) {
      buckets.today.push(card);
    } else if (diff === 1) {
      buckets.tomorrow.push(card);
    } else if (diff <= 7) {
      buckets.week.push(card);
    } else {
      buckets.later.push(card);
    }
  }

  return SCHEDULE_GROUP_ORDER.filter((key) => buckets[key].length > 0).map((key) => ({
    key,
    label: SCHEDULE_GROUP_LABELS[key],
    items: buckets[key],
  }));
}

export function formatCompactScheduleTag(
  card: V2MerchantCard,
  todayStr: string,
): { text: string; tone: "urgent" | "today" | "upcoming" | "muted" } {
  if (card.stage === "暂缓") {
    return { text: "已暂缓", tone: "muted" };
  }
  if (card.stage === "已下单") {
    const actionable = isCardInTodoInbox(card, todayStr);
    const needsCheck = actionable || (card.unverified_intent_count ?? 0) > 0;
    return {
      text: actionable ? card.follow_up_badge || "老客复购" : card.follow_up_badge || "已下单",
      tone: needsCheck ? "today" : "muted",
    };
  }
  if (card.campaign_only_todo) {
    return { text: "价卡触达", tone: "today" };
  }
  const status = inferFollowUpStatus(card);
  const { due, diff } = effectiveTodoSchedule(card, todayStr);
  if (diff !== null && due) {
    if (diff < 0) return { text: `逾期 ${Math.abs(diff)}天`, tone: "urgent" };
    if (diff === 0) return { text: "今天", tone: "today" };
    if (diff === 1) return { text: "明天", tone: "upcoming" };
    if (diff <= 7) return { text: `${diff}天后`, tone: "upcoming" };
    return { text: due.slice(5), tone: "muted" };
  }
  if (status === "todo" && card.awaiting_reply && resolvedManualImmediateCount(card) === 0) {
    return { text: card.follow_up_badge || "私聊待回", tone: "today" };
  }
  if ((card.open_todo_count ?? 0) > 0) {
    const isAiOnly =
      resolvedManualImmediateCount(card) === 0 && resolvedAiImmediateCount(card) > 0;
    return { text: isAiOnly ? "AI待办" : "尽快", tone: "today" };
  }
  if (status === "todo" && card.awaiting_reply) {
    return { text: card.follow_up_badge || "私聊待回", tone: "today" };
  }
  return { text: card.follow_up_badge || formatStageLabel(card.stage), tone: "muted" };
}

function matchesFilter(
  card: V2MerchantCard,
  statusFilter: V2StatusFilter,
  stageFilter: V2Stage | "all",
  needle: string,
  suspectedOnly = false,
  todayStr = beijingOffsetDate(0),
): boolean {
  const status = inferFollowUpStatus(card);
  if (statusFilter === "todo") {
    if (!isCardInTodoInbox(card, todayStr)) return false;
  } else if (statusFilter === "ordered") {
    if (status !== "ordered") return false;
  } else if (statusFilter === "archived") {
    if (status !== "archived") return false;
  } else {
    // statusFilter === "unconverted": strictly pre-conversion 3 stages
    if (status === "ordered" || status === "archived") return false;
  }

  if (suspectedOnly && !isSuspectedNonMerchant(card)) {
    return false;
  }

  if (stageFilter !== "all" && card.stage !== stageFilter) {
    return false;
  }

  if (needle) {
    const memberText = (card.linked_members || [])
      .map((m) => `${m.display_name} ${m.copy_name} ${m.role_label}`)
      .join(" ")
      .toLowerCase();
    return (
      (card.display_name || "").toLowerCase().includes(needle) ||
      (card.copy_name || "").toLowerCase().includes(needle) ||
      (card.contact_note || card.manual_note || "").toLowerCase().includes(needle) ||
      memberText.includes(needle) ||
      (card.goods_summary || "").toLowerCase().includes(needle) ||
      (card.blocker || "").toLowerCase().includes(needle) ||
      (card.next_action || "").toLowerCase().includes(needle) ||
      (card.tracking_numbers || "").toLowerCase().includes(needle)
    );
  }
  return true;
}

export function countStagesInStatus(
  allItems: V2MerchantCard[],
  statusFilter: V2StatusFilter,
  todayStr = beijingOffsetDate(0),
): { total: number; suspectedCount: number; byStage: Record<V2Stage, number> } {
  const byStage: Record<V2Stage, number> = {
    新建联: 0,
    需求沟通: 0,
    报价促单: 0,
    已下单: 0,
    暂缓: 0,
  };
  let total = 0;
  let suspectedCount = 0;
  for (const item of allItems) {
    if (!matchesFilter(item, statusFilter, "all", "", false, todayStr)) continue;
    total += 1;
    byStage[item.stage] = (byStage[item.stage] ?? 0) + 1;
    if (isSuspectedNonMerchant(item)) {
      suspectedCount += 1;
    }
  }
  return { total, suspectedCount, byStage };
}

export function filterMerchants(
  allItems: V2MerchantCard[],
  opts: {
    statusFilter: V2StatusFilter;
    stageFilter: V2Stage | "all";
    query: string;
    pinnedContactId: string | null;
    suspectedOnly?: boolean;
    todayStr?: string;
  },
): { items: V2MerchantCard[]; pinnedOutOfFilter: boolean } {
  const refToday = opts.todayStr || beijingOffsetDate(0);
  const needle = opts.query.trim().toLowerCase();
  const matched: V2MerchantCard[] = [];
  let pinnedCard: V2MerchantCard | null = null;
  let pinnedMatched = false;

  for (const item of allItems) {
    const ok = matchesFilter(
      item,
      opts.statusFilter,
      opts.stageFilter,
      needle,
      Boolean(opts.suspectedOnly),
      refToday,
    );
    if (ok) {
      matched.push(item);
      if (opts.pinnedContactId && item.contact_id === opts.pinnedContactId) {
        pinnedMatched = true;
      }
    } else if (opts.pinnedContactId && item.contact_id === opts.pinnedContactId) {
      pinnedCard = item;
    }
  }

  if (opts.statusFilter === "todo") {
    matched.sort((a, b) => compareTodoChronology(a, b, refToday));
  } else if (opts.statusFilter === "ordered") {
    matched.sort((a, b) => compareOrderedMerchants(a, b, refToday));
  }

  if (pinnedCard && !pinnedMatched) {
    return { items: [pinnedCard, ...matched], pinnedOutOfFilter: true };
  }
  return { items: matched, pinnedOutOfFilter: false };
}

function recomputeCounts(items: V2MerchantCard[]): Pick<
  V2MerchantList,
  "funnel_counts" | "status_counts" | "due_count" | "total"
> {
  const todayStr = beijingOffsetDate(0);
  const funnel_counts: Record<V2Stage, number> = {
    新建联: 0,
    需求沟通: 0,
    报价促单: 0,
    已下单: 0,
    暂缓: 0,
  };
  const status_counts = {
    pending_confirm: 0,
    todo: 0,
    scheduled: 0,
    unconverted: 0,
    ordered: 0,
    active: 0,
    archived: 0,
  };
  let due_count = 0;

  for (const card of items) {
    if (card.stage in funnel_counts) {
      funnel_counts[card.stage] += 1;
    }
    const status = inferFollowUpStatus(card);
    const actionableOrdered = status === "ordered" && isCardInTodoInbox(card, todayStr);
    if (status === "archived") {
      status_counts.archived += 1;
    } else if (status === "ordered") {
      status_counts.ordered += 1;
      status_counts.active += 1;
      if (actionableOrdered) {
        status_counts.todo += 1;
      }
    } else {
      status_counts.unconverted += 1;
      status_counts.active += 1;
      if (status === "todo") status_counts.todo += 1;
      else if (status === "scheduled") status_counts.scheduled += 1;
    }
    if (status === "todo" || actionableOrdered) {
      due_count += 1;
    }
  }

  return { funnel_counts, status_counts, due_count, total: items.length };
}

export function mergeMerchantList(
  list: V2MerchantList,
  updatedCard: V2MerchantCard,
): V2MerchantList {
  let found = false;
  const nextItems = list.items.map((item) => {
    if (item.contact_id !== updatedCard.contact_id) return item;
    found = true;
    return { ...item, ...updatedCard };
  });
  if (!found) {
    nextItems.unshift(updatedCard);
  }
  return {
    ...list,
    ...recomputeCounts(nextItems),
    items: nextItems,
  };
}

export function resolveNextActiveIdAfterUpdate(
  prevVisibleItems: V2MerchantCard[],
  nextVisibleItems: V2MerchantCard[],
  currentActiveId: string | null,
): string | null {
  if (!nextVisibleItems.length) return null;
  if (!currentActiveId) return nextVisibleItems[0].contact_id;
  if (nextVisibleItems.some((item) => item.contact_id === currentActiveId)) {
    return currentActiveId;
  }
  const prevIndex = prevVisibleItems.findIndex((item) => item.contact_id === currentActiveId);
  if (prevIndex < 0) return nextVisibleItems[0].contact_id;
  return nextVisibleItems[Math.min(prevIndex, nextVisibleItems.length - 1)].contact_id;
}

export function removeMerchantFromList(
  list: V2MerchantList,
  contactId: string,
): V2MerchantList {
  const nextItems = list.items.filter((item) => item.contact_id !== contactId);
  return {
    ...list,
    ...recomputeCounts(nextItems),
    items: nextItems,
  };
}

export function evaluateAutoPipelineTransition(
  prevSeq: number | null,
  status: V2AutoPipelineStatus,
): {
  shouldReload: boolean;
  nextSeq: number;
  enabled: boolean;
  running: boolean;
  badgeText: string;
} {
  const enabled = status.enabled ?? true;
  const running = Boolean(status.running);
  const intervalMinutes = status.interval_minutes ?? 60;
  const nextSeq = status.completed_seq ?? 0;
  const shouldReload = prevSeq !== null && nextSeq > prevSeq;
  let badgeText = "";
  if (running) {
    badgeText = (status.progress_text || "").trim() || "自动整理中…";
  } else if (!enabled) {
    badgeText = "自动同步已暂停";
  } else {
    badgeText = `自动同步运行中 · 每${intervalMinutes}分钟`;
  }
  return { shouldReload, nextSeq, enabled, running, badgeText };
}

export const PLATFORM_CHANNELS: Exclude<V2Channel, "">[] = [
  "海运",
  "班列",
  "卡航",
];

export type DemandDateGroup = {
  date: string;
  items: V2DemandEntry[];
};

export function inferDemandOrderStatus(entry: V2DemandEntry): V2DemandOrderStatus {
  if (entry.order_status) return entry.order_status;
  return entry.order_no ? "ordered" : "unverified_intent";
}

export function groupDemandEntriesByDate(
  entries: V2DemandEntry[],
  filter: V2DemandFilter,
  limit?: number,
): { groups: DemandDateGroup[]; totalMatching: number; hiddenCount: number } {
  const filtered =
    filter === "all"
      ? entries
      : entries.filter((e) => {
          const st = inferDemandOrderStatus(e);
          if (filter === "ordered") return st === "ordered";
          if (filter === "unverified_intent") return st === "unverified_intent";
          return st === "converted" || st === "external" || st === "cancelled";
        });
  const totalMatching = filtered.length;
  const visible =
    typeof limit === "number" && limit > 0 ? filtered.slice(0, limit) : filtered;
  const hiddenCount = Math.max(0, totalMatching - visible.length);

  const byDate = new Map<string, V2DemandEntry[]>();
  for (const item of visible) {
    const key = item.event_date || "未知日期";
    const bucket = byDate.get(key);
    if (bucket) {
      bucket.push(item);
    } else {
      byDate.set(key, [item]);
    }
  }
  const groups: DemandDateGroup[] = Array.from(byDate.entries()).map(
    ([date, items]) => ({ date, items }),
  );
  return { groups, totalMatching, hiddenCount };
}
