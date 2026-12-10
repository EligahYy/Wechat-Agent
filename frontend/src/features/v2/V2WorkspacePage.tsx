import { useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { AnimatePresence, motion } from "motion/react";
import {
  Check,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Copy,
  FileText,
  Filter,
  MessageSquare,
  PauseCircle,
  RefreshCw,
  RotateCcw,
  Search,
  UserCheck,
} from "lucide-react";
import { request, messageFor } from "../../api/client";
import type {
  AppSettings,
  Role,
  V2RoleUpdateResponse,
  V2Channel,
  V2DemandEntry,
  V2EvidenceSnippet,
  V2FollowUpLog,
  V2MerchantCard,
  V2MerchantList,
  V2MerchantTodo,
  V2Stage,
  V2StatusFilter,
} from "../../api/types";
import { MessageBrowser, type MessageJumpTarget } from "../messages/MessageBrowser";
import { beijingDateFromIso } from "./beijingTime";
import { DemandTimelinePane } from "./DemandTimelinePane";
import { FollowUpTimeline } from "./FollowUpTimeline";
import { FollowUpTodoPane } from "./FollowUpTodoPane";
import { MerchantQueuePane } from "./MerchantQueuePane";
import {
  ARCHIVED_STAGES,
  PIPELINE_STAGES,
  countStagesInStatus,
  filterMerchants,
  formatStageLabel,
  isSuspectedNonMerchant,
  mergeMerchantList,
  removeMerchantFromList,
  resolveReactivatedStage,
  type ContactDraft,
} from "./workspaceState";

const ROLE_LABELS: Record<Role, string> = {
  merchant: "商家",
  provider: "服务商/货代",
  platform: "平台",
  unknown: "非业务",
};

const SPRING_PILL = { type: "spring" as const, stiffness: 500, damping: 38, mass: 0.7 };

// Compact schedule tags are rendered by MerchantQueuePane and inline stage popover.

function defaultDraft(card: V2MerchantCard): ContactDraft {
  return {
    nextDate: card.next_follow_up_at || "",
    nextAction: card.next_action || "",
    logNote: "",
    manualNote: card.manual_note || "",
    dirty: false,
  };
}

export function V2WorkspacePage({
  settings,
  revision,
  syncCompletedSeq = 0,
  focusContactId = null,
  onFocusConsumed,
  onOpenDirectory,
  autoSyncControl,
  notify,
}: {
  settings: AppSettings;
  revision: number;
  syncCompletedSeq?: number;
  focusContactId?: string | null;
  onFocusConsumed?: () => void;
  onOpenDirectory?: () => void;
  autoSyncControl?: ReactNode;
  notify: (text: string) => void;
}) {
  const account = settings.account_id;
  const [statusFilter, setStatusFilter] = useState<V2StatusFilter>("todo");
  const [stageFilter, setStageFilter] = useState<V2Stage | "all">("all");
  const [suspectedOnly, setSuspectedOnly] = useState(false);
  const [stageFilterMenuOpen, setStageFilterMenuOpen] = useState(false);
  const [query, setQuery] = useState("");
  const [undoBanner, setUndoBanner] = useState<{
    contactId: string;
    displayName: string;
    newRole: Role;
  } | null>(null);
  const [data, setData] = useState<V2MerchantList | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [reload, setReload] = useState(0);

  const [activeId, setActiveId] = useState<string | null>(null);
  const [pinnedId, setPinnedId] = useState<string | null>(null);
  const [inspectorTab, setInspectorTab] = useState<"todos" | "dossier" | "messages">("todos");
  const [messagesMountedFor, setMessagesMountedFor] = useState<string | null>(null);
  const [jumpTarget, setJumpTarget] = useState<{ contactId: string; target: MessageJumpTarget } | null>(null);
  const [refreshingId, setRefreshingId] = useState<string | null>(null);

  const lastSyncSeqRef = useRef(syncCompletedSeq);
  const initialTabAdjustedRef = useRef(false);

  const draftsRef = useRef<Map<string, ContactDraft>>(new Map());
  const [draft, setDraft] = useState<ContactDraft>({
    nextDate: "",
    nextAction: "",
    logNote: "",
    manualNote: "",
    dirty: false,
  });

  const [savingNotes, setSavingNotes] = useState(false);
  const [logs, setLogs] = useState<V2FollowUpLog[]>([]);
  const [logsBusy, setLogsBusy] = useState(false);
  const [logsReload, setLogsReload] = useState(0);

  const [todos, setTodos] = useState<V2MerchantTodo[]>([]);
  const [todosBusy, setTodosBusy] = useState(false);
  const [todosReload, setTodosReload] = useState(0);

  const [demandEntries, setDemandEntries] = useState<V2DemandEntry[]>([]);
  const [demandBusy, setDemandBusy] = useState(false);
  const [demandReload, setDemandReload] = useState(0);

  const seq = useRef(0);

  useEffect(() => {
    if (!account) return;
    const id = ++seq.current;
    const controller = new AbortController();
    setBusy(true);
    const params = new URLSearchParams({ account_id: account, stage: "everything" });
    request<V2MerchantList>(`/api/v2/merchants?${params}`, { signal: controller.signal })
      .then((result) => {
        if (id !== seq.current) return;
        setData(result);
        if (!initialTabAdjustedRef.current && result.status_counts) {
          initialTabAdjustedRef.current = true;
          const totalTodo = result.status_counts.todo + result.status_counts.scheduled;
          if (totalTodo === 0 && result.status_counts.pending_confirm > 0) {
            setStatusFilter("pending_confirm");
          }
        }
        setError("");
      })
      .catch((reason) => {
        if (!controller.signal.aborted && id === seq.current) {
          setError(messageFor(reason));
        }
      })
      .finally(() => {
        if (!controller.signal.aborted && id === seq.current) {
          setBusy(false);
        }
      });
    return () => controller.abort();
  }, [account, revision, reload]);

  const { items, pinnedOutOfFilter } = useMemo(
    () =>
      filterMerchants(data?.items || [], {
        statusFilter,
        stageFilter,
        query,
        pinnedContactId: pinnedId,
        suspectedOnly,
      }),
    [data, statusFilter, stageFilter, query, pinnedId, suspectedOnly],
  );

  useEffect(() => {
    if (!focusContactId || !data) return;
    const target = data.items.find((x) => x.contact_id === focusContactId);
    if (target) {
      if (target.stage === "暂缓" || target.stage === "无效") {
        setStatusFilter("archived");
      } else {
        setStatusFilter("active");
      }
      setStageFilter("all");
      setSuspectedOnly(false);
      setQuery("");
      setPinnedId(target.contact_id);
      setActiveId(target.contact_id);
    }
    onFocusConsumed?.();
  }, [focusContactId, data, onFocusConsumed]);

  useEffect(() => {
    if (!undoBanner) return;
    const t = setTimeout(() => setUndoBanner(null), 9000);
    return () => clearTimeout(t);
  }, [undoBanner]);

  useEffect(() => {
    setActiveId((prev) => {
      if (prev && items.some((item) => item.contact_id === prev)) return prev;
      return items[0]?.contact_id ?? null;
    });
  }, [items]);

  const selected = items.find((item) => item.contact_id === activeId) || null;

  useEffect(() => {
    if (inspectorTab === "messages" && selected) {
      setMessagesMountedFor(selected.contact_id);
    }
  }, [inspectorTab, selected?.contact_id]);

  useEffect(() => {
    setJumpTarget((prev) => (prev && prev.contactId !== selected?.contact_id ? null : prev));
  }, [selected?.contact_id]);

  useEffect(() => {
    if (!selected) return;
    const saved = draftsRef.current.get(selected.contact_id);
    setDraft(saved && saved.dirty ? saved : defaultDraft(selected));
  }, [
    selected?.contact_id,
    selected?.next_follow_up_at,
    selected?.next_action,
    selected?.manual_note,
  ]);

  useEffect(() => {
    if (!account || !selected) {
      setLogs([]);
      return;
    }
    const controller = new AbortController();
    setLogsBusy(true);
    const params = new URLSearchParams({ account_id: account, limit: "30" });
    request<{ items: V2FollowUpLog[] }>(
      `/api/v2/merchants/${encodeURIComponent(selected.contact_id)}/logs?${params}`,
      { signal: controller.signal },
    )
      .then((res) => {
        if (!controller.signal.aborted) setLogs(res.items || []);
      })
      .catch(() => {
        if (!controller.signal.aborted) setLogs([]);
      })
      .finally(() => {
        if (!controller.signal.aborted) setLogsBusy(false);
      });
    return () => controller.abort();
  }, [account, selected?.contact_id, logsReload]);

  useEffect(() => {
    if (!account || !selected) {
      setTodos([]);
      return;
    }
    const controller = new AbortController();
    setTodosBusy(true);
    const params = new URLSearchParams({ account_id: account });
    request<{ items: V2MerchantTodo[] }>(
      `/api/v2/merchants/${encodeURIComponent(selected.contact_id)}/todos?${params}`,
      { signal: controller.signal },
    )
      .then((res) => {
        if (!controller.signal.aborted) setTodos(res.items || []);
      })
      .catch(() => {
        if (!controller.signal.aborted) setTodos([]);
      })
      .finally(() => {
        if (!controller.signal.aborted) setTodosBusy(false);
      });
    return () => controller.abort();
  }, [account, selected?.contact_id, todosReload]);

  useEffect(() => {
    if (!account || !selected) {
      setDemandEntries([]);
      return;
    }
    const controller = new AbortController();
    setDemandBusy(true);
    const params = new URLSearchParams({ account_id: account });
    request<{ items: V2DemandEntry[] }>(
      `/api/v2/merchants/${encodeURIComponent(selected.contact_id)}/demand-entries?${params}`,
      { signal: controller.signal },
    )
      .then((res) => {
        if (!controller.signal.aborted) setDemandEntries(res.items || []);
      })
      .catch(() => {
        if (!controller.signal.aborted) setDemandEntries([]);
      })
      .finally(() => {
        if (!controller.signal.aborted) setDemandBusy(false);
      });
    return () => controller.abort();
  }, [account, selected?.contact_id, demandReload]);

  const updateDraft = (patch: Partial<ContactDraft>) => {
    if (!selected) return;
    setDraft((prev) => {
      const next: ContactDraft = { ...prev, ...patch, dirty: true };
      draftsRef.current.set(selected.contact_id, next);
      return next;
    });
  };

  const clearDraft = (contactId: string) => {
    draftsRef.current.delete(contactId);
  };

  const applyCardInPlace = (card: V2MerchantCard) => {
    setPinnedId(card.contact_id);
    setData((prev) => (prev ? mergeMerchantList(prev, card) : prev));
  };

  const copyText = async (text: string, tip: string) => {
    try {
      await navigator.clipboard.writeText(text);
      notify(tip);
    } catch {
      notify("复制失败，请检查剪贴板权限");
    }
  };

  const changeStage = async (
    merchant: V2MerchantCard,
    nextStage: V2Stage,
    lockStage = true,
  ) => {
    if (!account || merchant.stage === nextStage) return;
    const wasArchived = merchant.stage === "暂缓" || merchant.stage === "无效";
    try {
      const updated = await request<V2MerchantCard>(
        `/api/v2/merchants/${encodeURIComponent(merchant.contact_id)}`,
        {
          method: "PATCH",
          body: JSON.stringify({
            account_id: account,
            stage: nextStage,
            stage_locked: lockStage,
          }),
        },
      );
      applyCardInPlace(updated);
      setLogsReload((v) => v + 1);
      notify(
        nextStage === "无效" || nextStage === "暂缓"
          ? `已将 ${merchant.display_name} 移入「已暂缓」（静默不提醒，有新 EU-FH 单或手动恢复时唤醒）`
          : wasArchived
            ? `已恢复 ${merchant.display_name} 跟进（当前阶段：${formatStageLabel(nextStage)}）`
            : `已流转至「${formatStageLabel(nextStage)}」`,
      );
    } catch (reason) {
      notify(messageFor(reason));
    }
  };

  const reactivateMerchant = async (merchant: V2MerchantCard) => {
    const targetStage = resolveReactivatedStage(merchant);
    await changeStage(merchant, targetStage, false);
  };

  const confirmMerchantRole = async (merchant: V2MerchantCard) => {
    if (!account) return;
    try {
      const res = await request<V2RoleUpdateResponse>("/api/v2/contacts/roles", {
        method: "POST",
        body: JSON.stringify({
          account_id: account,
          contact_ids: [merchant.contact_id],
          role: "merchant",
        }),
      });
      if (res.card) {
        applyCardInPlace(res.card);
      }
      notify(`已确认 ${merchant.display_name} 为「商家」身份，不再提示疑似非商家`);
    } catch (reason) {
      notify(messageFor(reason));
    }
  };

  const changeRole = async (merchant: V2MerchantCard, nextRole: Role) => {
    if (!account) return;
    if (nextRole === "merchant") {
      await confirmMerchantRole(merchant);
      return;
    }
    try {
      await request<V2RoleUpdateResponse>("/api/v2/contacts/roles", {
        method: "POST",
        body: JSON.stringify({
          account_id: account,
          contact_ids: [merchant.contact_id],
          role: nextRole,
        }),
      });
      clearDraft(merchant.contact_id);
      if (pinnedId === merchant.contact_id) setPinnedId(null);
      setData((prev) => (prev ? removeMerchantFromList(prev, merchant.contact_id) : prev));
      setUndoBanner({
        contactId: merchant.contact_id,
        displayName: merchant.display_name,
        newRole: nextRole,
      });
    } catch (reason) {
      notify(messageFor(reason));
    }
  };

  const undoRemoveMerchant = async () => {
    if (!account || !undoBanner) return;
    const target = undoBanner;
    setUndoBanner(null);
    try {
      const res = await request<V2RoleUpdateResponse>("/api/v2/contacts/roles", {
        method: "POST",
        body: JSON.stringify({
          account_id: account,
          contact_ids: [target.contactId],
          role: "merchant",
        }),
      });
      if (res.card) {
        setData((prev) => (prev ? mergeMerchantList(prev, res.card!) : prev));
        setActiveId(target.contactId);
      } else {
        setReload((v) => v + 1);
      }
      notify(`已撤销并恢复 ${target.displayName} 为「商家」`);
    } catch (reason) {
      notify(messageFor(reason));
    }
  };

  const refreshOne = async (merchant: V2MerchantCard) => {
    if (!account || refreshingId) return;
    setRefreshingId(merchant.contact_id);
    try {
      const updated = await request<V2MerchantCard>(
        `/api/v2/merchants/${encodeURIComponent(merchant.contact_id)}/refresh`,
        { method: "POST", body: JSON.stringify({ account_id: account, force: true }) },
      );
      applyCardInPlace(updated);
      setTodosReload((v) => v + 1);
      setDemandReload((v) => v + 1);
      notify(`已更新 ${merchant.display_name} 的跟进待办与备货档案`);
    } catch (reason) {
      notify(messageFor(reason));
    } finally {
      setRefreshingId(null);
    }
  };

  useEffect(() => {
    if (syncCompletedSeq <= lastSyncSeqRef.current) return;
    lastSyncSeqRef.current = syncCompletedSeq;
    setTodosReload((v) => v + 1);
    setDemandReload((v) => v + 1);
  }, [syncCompletedSeq]);

  const createTodo = async (title: string, dueDate: string): Promise<boolean> => {
    if (!account || !selected) return false;
    try {
      const res = await request<{ todo: V2MerchantTodo; card: V2MerchantCard }>(
        `/api/v2/merchants/${encodeURIComponent(selected.contact_id)}/todos`,
        {
          method: "POST",
          body: JSON.stringify({
            account_id: account,
            title,
            due_date: dueDate || null,
          }),
        },
      );
      setTodos((prev) => [res.todo, ...prev]);
      applyCardInPlace(res.card);
      notify("已新增跟进待办");
      return true;
    } catch (reason) {
      notify(messageFor(reason));
      return false;
    }
  };

  const updateTodo = async (
    todoId: string,
    patch: {
      status?: "open" | "done" | "dismissed";
      due_date?: string;
      completion_note?: string;
    },
  ): Promise<void> => {
    if (!account || !selected) return;
    try {
      const res = await request<{ todo: V2MerchantTodo; card: V2MerchantCard }>(
        `/api/v2/merchants/${encodeURIComponent(selected.contact_id)}/todos/${encodeURIComponent(todoId)}`,
        {
          method: "PATCH",
          body: JSON.stringify({ account_id: account, ...patch }),
        },
      );
      setTodos((prev) => prev.map((t) => (t.todo_id === todoId ? res.todo : t)));
      applyCardInPlace(res.card);
      if (patch.status === "done") {
        setLogsReload((v) => v + 1);
        notify("已完成待办并记入跟进时间线");
      } else if (patch.status === "open") {
        notify("已确认加入待执行清单");
      } else if (patch.status === "dismissed") {
        notify("已取消该待办");
      }
    } catch (reason) {
      notify(messageFor(reason));
    }
  };

  const createDemandEntry = async (payload: {
    event_date: string;
    order_no: string;
    channel: V2Channel;
    summary: string;
  }): Promise<boolean> => {
    if (!account || !selected) return false;
    try {
      const res = await request<{ entry: V2DemandEntry; card: V2MerchantCard }>(
        `/api/v2/merchants/${encodeURIComponent(selected.contact_id)}/demand-entries`,
        {
          method: "POST",
          body: JSON.stringify({
            account_id: account,
            event_date: payload.event_date,
            category: payload.order_no ? "发货批次" : "备货意向",
            order_no: payload.order_no,
            channel: payload.channel,
            summary: payload.summary,
          }),
        },
      );
      setDemandReload((v) => v + 1);
      applyCardInPlace(res.card);
      notify(payload.order_no ? "已录入 EU-FH 发货批次" : "已记入平台未下单意向");
      return true;
    } catch (reason) {
      notify(messageFor(reason));
      return false;
    }
  };

  const resolveDemandEntry = async (
    entryId: string,
    payload: {
      action: "convert" | "external" | "cancelled";
      order_no?: string;
      resolution_note?: string;
    },
  ): Promise<boolean> => {
    if (!account || !selected) return false;
    try {
      const res = await request<{ entry: V2DemandEntry; card: V2MerchantCard }>(
        `/api/v2/merchants/${encodeURIComponent(selected.contact_id)}/demand-entries/${encodeURIComponent(entryId)}`,
        {
          method: "PATCH",
          body: JSON.stringify({ account_id: account, ...payload }),
        },
      );
      setDemandEntries((prev) => prev.map((e) => (e.entry_id === entryId ? res.entry : e)));
      applyCardInPlace(res.card);
      notify(
        payload.action === "convert"
          ? "已补录 EU-FH 发货单号并核销"
          : payload.action === "external"
            ? "已标记为外部渠道并记录流失原因"
            : "已取消该备货意向",
      );
      return true;
    } catch (reason) {
      notify(messageFor(reason));
      return false;
    }
  };

  const cleanupLegacyDemandEntries = async (): Promise<void> => {
    if (!account || !selected) return;
    try {
      const params = new URLSearchParams({ account_id: account });
      const res = await request<{ deleted_count: number; card: V2MerchantCard }>(
        `/api/v2/merchants/${encodeURIComponent(selected.contact_id)}/demand-entries/cleanup-legacy?${params}`,
        { method: "POST" },
      );
      setDemandReload((v) => v + 1);
      applyCardInPlace(res.card);
      notify(`已清理 ${res.deleted_count} 条旧版非批次杂项`);
    } catch (reason) {
      notify(messageFor(reason));
    }
  };

  const deleteDemandEntry = async (entryId: string): Promise<void> => {
    if (!account || !selected) return;
    try {
      const params = new URLSearchParams({ account_id: account });
      const res = await request<{ deleted: boolean; card: V2MerchantCard }>(
        `/api/v2/merchants/${encodeURIComponent(selected.contact_id)}/demand-entries/${encodeURIComponent(entryId)}?${params}`,
        { method: "DELETE" },
      );
      setDemandEntries((prev) => prev.filter((e) => e.entry_id !== entryId));
      applyCardInPlace(res.card);
      notify("已删除该条备货记录");
    } catch (reason) {
      notify(messageFor(reason));
    }
  };

  const saveNotes = async () => {
    if (!account || !selected || savingNotes) return;
    setSavingNotes(true);
    try {
      const updated = await request<V2MerchantCard>(
        `/api/v2/merchants/${encodeURIComponent(selected.contact_id)}`,
        {
          method: "PATCH",
          body: JSON.stringify({
            account_id: account,
            manual_note: draft.manualNote,
          }),
        },
      );
      clearDraft(selected.contact_id);
      applyCardInPlace(updated);
      notify("人工备注已保存");
    } catch (reason) {
      notify(messageFor(reason));
    } finally {
      setSavingNotes(false);
    }
  };

  const handleJumpToEvidence = (snippet: V2EvidenceSnippet) => {
    if (!selected) return;
    const day = beijingDateFromIso(snippet.sent_at);
    if (!day) {
      notify("无法解析该原话日期");
      return;
    }
    setMessagesMountedFor(selected.contact_id);
    setInspectorTab("messages");
    setJumpTarget((prev) => ({
      contactId: selected.contact_id,
      target: { day, messageId: snippet.message_id, seq: (prev?.target.seq ?? 0) + 1 },
    }));
  };

  const statusCounts = data?.status_counts || {
    pending_confirm: 0,
    todo: data?.due_count ?? 0,
    scheduled: 0,
    active: data ? PIPELINE_STAGES.reduce((sum, s) => sum + (data.funnel_counts[s] ?? 0), 0) : 0,
    archived: data ? ARCHIVED_STAGES.reduce((sum, s) => sum + (data.funnel_counts[s] ?? 0), 0) : 0,
  };

  const combinedTodoCount = statusCounts.todo + statusCounts.scheduled;
  const statusTabs: { value: V2StatusFilter; label: string; count: number }[] = [
    { value: "todo", label: "待跟进", count: combinedTodoCount },
    { value: "pending_confirm", label: "待确认", count: statusCounts.pending_confirm },
    { value: "active", label: "全部商家", count: statusCounts.active },
    { value: "archived", label: "已暂缓", count: statusCounts.archived },
  ];

  const availableStages: V2Stage[] =
    statusFilter === "archived" ? ARCHIVED_STAGES : PIPELINE_STAGES;

  const stageCounts = useMemo(
    () => countStagesInStatus(data?.items || [], statusFilter),
    [data, statusFilter],
  );

  const activeTodoCount = selected
    ? (selected.open_todo_count ?? 0) + (selected.suggested_todo_count ?? 0)
    : 0;
  const dossierCount = selected
    ? Math.max(selected.demand_entry_count ?? 0, demandEntries.length)
    : 0;

  const inspectorTabs = [
    {
      value: "todos" as const,
      label: activeTodoCount > 0 ? `跟进待办 (${activeTodoCount})` : "跟进待办",
      icon: CheckCircle2,
    },
    {
      value: "dossier" as const,
      label: dossierCount > 0 ? `备货档案 (${dossierCount})` : "备货档案",
      icon: FileText,
    },
    {
      value: "messages" as const,
      label: "沟通原文",
      icon: MessageSquare,
    },
  ];

  const queueHeading =
    statusFilter === "pending_confirm"
      ? "待确认建议"
      : statusFilter === "todo"
        ? "跟进日程"
        : statusFilter === "archived"
          ? "已暂缓"
          : "全部商家";

  return (
    <section className="ag-workspace" aria-label="半托商家跟进控制台">
      <div className="ag-command-strip ag-command-single">
        <div className="ag-command-top">
          <div className="ag-funnel-rail" role="tablist" aria-label="跟进待办状态">
            {statusTabs.map((opt) => {
              const active = statusFilter === opt.value;
              return (
                <button
                  key={opt.value}
                  type="button"
                  role="tab"
                  aria-selected={active}
                  className={`ag-stage-tab${active ? " active" : ""}${opt.value === "todo" && opt.count > 0 ? " has-due" : ""}`}
                  onClick={() => {
                    setStatusFilter(opt.value);
                    setStageFilter("all");
                    setSuspectedOnly(false);
                    setStageFilterMenuOpen(false);
                    setPinnedId(null);
                  }}
                >
                  {active && (
                    <motion.span
                      className="ag-stage-bg"
                      layoutId="ag-funnel-pill"
                      transition={SPRING_PILL}
                    />
                  )}
                  <span className="ag-stage-label">{opt.label}</span>
                  <em className="ag-stage-count">{opt.count}</em>
                </button>
              );
            })}
          </div>

          <div className="ag-command-right">
            {statusFilter !== "archived" && (
              <div className="ag-popover-wrap">
                <button
                  type="button"
                  className={`ag-filter-trigger${stageFilter !== "all" ? " active" : ""}`}
                  aria-expanded={stageFilterMenuOpen}
                  onClick={() => setStageFilterMenuOpen((v) => !v)}
                >
                  <Filter size={13} />
                  <span>{stageFilter === "all" ? "阶段" : formatStageLabel(stageFilter)}</span>
                  <ChevronDown size={13} />
                </button>
                {stageFilterMenuOpen && (
                  <div className="ag-glass-popover" role="menu" aria-label="按阶段筛选">
                    <button
                      type="button"
                      role="menuitem"
                      className={`ag-popover-item${stageFilter === "all" && !suspectedOnly ? " active" : ""}`}
                      onClick={() => {
                        setStageFilter("all");
                        setSuspectedOnly(false);
                        setStageFilterMenuOpen(false);
                        setPinnedId(null);
                      }}
                    >
                      <span>全部阶段</span>
                      <em>{stageCounts.total}</em>
                    </button>
                    {availableStages.map((s) => {
                      const count = stageCounts.byStage[s] ?? 0;
                      const active = stageFilter === s && !suspectedOnly;
                      return (
                        <button
                          key={s}
                          type="button"
                          role="menuitem"
                          className={`ag-popover-item${active ? " active" : ""}`}
                          onClick={() => {
                            setStageFilter(s);
                            setSuspectedOnly(false);
                            setStageFilterMenuOpen(false);
                            setPinnedId(null);
                          }}
                        >
                          <span>{formatStageLabel(s)}</span>
                          <em>{count}</em>
                        </button>
                      );
                    })}
                  </div>
                )}
              </div>
            )}

            {(stageCounts.suspectedCount > 0 || suspectedOnly) && (
              <button
                type="button"
                className={`ag-filter-trigger is-warn${suspectedOnly ? " active" : ""}`}
                onClick={() => {
                  setSuspectedOnly((v) => !v);
                  setStageFilter("all");
                  setStageFilterMenuOpen(false);
                  setPinnedId(null);
                }}
                title="仅看 AI 提示疑似非商家的卡片"
              >
                <span>疑似非商家</span>
                <em>{stageCounts.suspectedCount}</em>
              </button>
            )}

            <label className="ag-search compact">
              <Search size={14} />
              <input
                type="search"
                value={query}
                onChange={(e) => setQuery(e.target.value)}
                placeholder="搜索商家或货品…"
                aria-label="搜索商家队列"
              />
            </label>

            {autoSyncControl}
          </div>
        </div>
      </div>

      {undoBanner && (
        <div className="ag-undo-strip" role="status">
          <span>
            已将 <strong>{undoBanner.displayName}</strong> 改为「{ROLE_LABELS[undoBanner.newRole]}」并移出商家工作台
          </span>
          <div className="ag-undo-actions">
            <button
              type="button"
              className="ag-btn ghost"
              onClick={() => void undoRemoveMerchant()}
            >
              <RotateCcw size={13} />
              撤销（恢复为商家）
            </button>
            {onOpenDirectory && (
              <button
                type="button"
                className="text-button"
                onClick={onOpenDirectory}
              >
                去身份名录查看
              </button>
            )}
          </div>
        </div>
      )}

      {error && (
        <div className="error-banner" role="alert">
          <span>{error}</span>
          <button type="button" className="text-button" onClick={() => setReload((v) => v + 1)}>
            重试
          </button>
        </div>
      )}

      <div className="ag-split">
        <MerchantQueuePane
          heading={queueHeading}
          statusFilter={statusFilter}
          items={items}
          activeId={activeId}
          pinnedOutOfFilter={pinnedOutOfFilter}
          busy={busy}
          hasData={!!data}
          onSelect={(cid) => {
            setPinnedId(null);
            setActiveId(cid);
          }}
        />

        <section className="ag-inspector-pane" aria-label="商家跟进状态工作区">
          {!selected || !account ? (
            <div className="ag-empty tall">
              <CheckCircle2 size={24} />
              <strong>从左侧选择一位商家开始跟进</strong>
              <p>选中后可确认 AI 建议待办、沉淀时间线备货档案，并随时溯源微信原文。</p>
            </div>
          ) : (
            <AnimatePresence mode="wait" initial={false}>
              <motion.div
                key={selected.contact_id}
                className="ag-inspector-inner"
                initial={{ opacity: 0, y: 6 }}
                animate={{ opacity: 1, y: 0 }}
                exit={{ opacity: 0, y: -4 }}
                transition={{ duration: 0.16, ease: [0.22, 1, 0.36, 1] }}
              >
                <header className="ag-inspector-header">
                  <div className="ag-inspector-title">
                    <h2 title={selected.display_name}>{selected.display_name}</h2>
                    {(selected.stage === "暂缓" || selected.stage === "无效") && (
                      <span className="ag-stage-trigger is-paused">已暂缓</span>
                    )}
                    <div className="ag-inline-stage-bar" role="group" aria-label="一键流转转化阶段">
                      {PIPELINE_STAGES.map((s, idx) => {
                        const currentIdx = PIPELINE_STAGES.indexOf(selected.stage);
                        const isCurrent = selected.stage === s;
                        const isPassed = currentIdx > idx;
                        return (
                          <span key={s} className="ag-inline-stage-step">
                            <button
                              type="button"
                              className={`ag-inline-stage-pill${isCurrent ? " current" : ""}${isPassed ? " passed" : ""}`}
                              aria-pressed={isCurrent}
                              onClick={() => void changeStage(selected, s)}
                            >
                              {isPassed && <Check size={11} />}
                              <span>{formatStageLabel(s)}</span>
                            </button>
                            {idx < PIPELINE_STAGES.length - 1 && (
                              <ChevronRight size={12} className="ag-inline-stage-sep" aria-hidden="true" />
                            )}
                          </span>
                        );
                      })}
                    </div>
                  </div>
                  <div className="ag-inspector-actions">
                    <div className="ag-stage-picker" title="快捷修改联系人身份">
                      <UserCheck size={13} className="ag-lock" />
                      <select
                        aria-label="联系人身份"
                        value={selected.role}
                        onChange={(e) => void changeRole(selected, e.target.value as Role)}
                      >
                        {(Object.entries(ROLE_LABELS) as [Role, string][]).map(([val, lbl]) => (
                          <option key={val} value={val}>
                            {lbl}
                          </option>
                        ))}
                      </select>
                    </div>
                    {selected.stage === "暂缓" || selected.stage === "无效" ? (
                      <button
                        type="button"
                        className="ag-btn reactivate"
                        onClick={() => void reactivateMerchant(selected)}
                        title="解除静默并恢复到活跃跟进队列"
                      >
                        <RotateCcw size={13} />
                        恢复跟进
                      </button>
                    ) : (
                      <button
                        type="button"
                        className="ag-btn ghost"
                        onClick={() => void changeStage(selected, "暂缓")}
                        title="暂缓跟进（默认静默，仅手动恢复或出新 EU-FH 单唤醒）"
                      >
                        <PauseCircle size={13} />
                        暂缓
                      </button>
                    )}
                    <button
                      type="button"
                      className="ag-btn ghost"
                      onClick={() => void copyText(selected.copy_name, "已复制微信名称")}
                    >
                      <Copy size={13} />
                      复制
                    </button>
                    <button
                      type="button"
                      className="ag-btn ghost"
                      disabled={refreshingId === selected.contact_id}
                      onClick={() => void refreshOne(selected)}
                    >
                      <RefreshCw
                        size={13}
                        className={refreshingId === selected.contact_id ? "spin" : ""}
                      />
                      刷新
                    </button>
                  </div>
                </header>

                {isSuspectedNonMerchant(selected) && (
                  <div className="ag-role-banner" role="status">
                    <span>
                      <strong>AI 辅助身份判断：</strong>
                      该联系人疑似「{ROLE_LABELS[selected.suggested_role] || selected.suggested_role}」
                      {selected.role_reason ? `（${selected.role_reason}）` : ""}
                    </span>
                    <div className="ag-role-banner-actions">
                      <button
                        type="button"
                        className="ag-btn ghost"
                        onClick={() => void confirmMerchantRole(selected)}
                      >
                        <Check size={14} />
                        确认是商家（忽略）
                      </button>
                      {selected.suggested_role !== "provider" && (
                        <button
                          type="button"
                          className="ag-btn ghost"
                          onClick={() => void changeRole(selected, "provider")}
                        >
                          改为「服务商/货代」
                        </button>
                      )}
                      <button
                        type="button"
                        className="ag-btn solid"
                        onClick={() => void changeRole(selected, selected.suggested_role)}
                      >
                        改为「{ROLE_LABELS[selected.suggested_role] || selected.suggested_role}」并移出
                      </button>
                    </div>
                  </div>
                )}

                <div className="ag-seg-tabs" role="tablist">
                  {inspectorTabs.map((t) => {
                    const active = inspectorTab === t.value;
                    const Icon = t.icon;
                    return (
                      <button
                        key={t.value}
                        type="button"
                        role="tab"
                        aria-selected={active}
                        className={active ? "active" : ""}
                        onClick={() => {
                          setInspectorTab(t.value);
                          if (t.value === "messages" && selected) {
                            setMessagesMountedFor(selected.contact_id);
                          }
                        }}
                      >
                        {active && (
                          <motion.span
                            className="ag-seg-bg"
                            layoutId="ag-inspector-tab"
                            transition={SPRING_PILL}
                          />
                        )}
                        <span className="ag-seg-content">
                          <Icon size={14} />
                          {t.label}
                        </span>
                      </button>
                    );
                  })}
                </div>

                {inspectorTab === "todos" && (
                  <div className="ag-inspector-body">
                    <FollowUpTodoPane
                      todos={todos}
                      todosBusy={todosBusy}
                      onCreateTodo={createTodo}
                      onUpdateTodo={updateTodo}
                      onJumpToMessage={handleJumpToEvidence}
                    />
                    <FollowUpTimeline logs={logs} busy={logsBusy} />
                  </div>
                )}

                {inspectorTab === "dossier" && (
                  <div className="ag-inspector-body">
                    <DemandTimelinePane
                      selected={selected}
                      entries={demandEntries}
                      busy={demandBusy}
                      manualNote={draft.manualNote}
                      savingNotes={savingNotes}
                      onChangeManualNote={(value) => updateDraft({ manualNote: value })}
                      onSaveNotes={() => void saveNotes()}
                      onCreateEntry={createDemandEntry}
                      onResolveEntry={resolveDemandEntry}
                      onCleanupLegacy={cleanupLegacyDemandEntries}
                      onDeleteEntry={deleteDemandEntry}
                      onCopyOrderNo={(no) => void copyText(no, `已复制发货单号 ${no}`)}
                      onJumpToMessage={handleJumpToEvidence}
                    />
                  </div>
                )}

                {(inspectorTab === "messages" || messagesMountedFor === selected.contact_id) && (
                  <div className="ag-inspector-messages" hidden={inspectorTab !== "messages"}>
                    <MessageBrowser
                      key={`${account}:${selected.contact_id}`}
                      contact={{ account_id: account, contact_id: selected.contact_id }}
                      revision={revision}
                      visible={inspectorTab === "messages"}
                      jumpTarget={jumpTarget && jumpTarget.contactId === selected.contact_id ? jumpTarget.target : null}
                    />
                  </div>
                )}
              </motion.div>
            </AnimatePresence>
          )}
        </section>
      </div>
    </section>
  );
}
