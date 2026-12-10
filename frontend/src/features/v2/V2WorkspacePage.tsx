import { useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { AnimatePresence, motion } from "motion/react";
import {
  Building2,
  Check,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Copy,
  FileText,
  Filter,
  Link2,
  MessageSquare,
  PauseCircle,
  Pencil,
  RefreshCw,
  RotateCcw,
  Search,
  UserCheck,
  X,
} from "lucide-react";
import { request, messageFor } from "../../api/client";
import type {
  AppSettings,
  Role,
  V2Channel,
  V2CompanyCandidate,
  V2DemandEntry,
  V2EvidenceSnippet,
  V2FollowUpLog,
  V2MerchantCard,
  V2MerchantList,
  V2MerchantTodo,
  V2RoleUpdateResponse,
  V2Stage,
  V2StatusFilter,
} from "../../api/types";
import { MessageBrowser, type MessageJumpTarget } from "../messages/MessageBrowser";
import { beijingDateFromIso } from "./beijingTime";
import { DemandTimelinePane } from "./DemandTimelinePane";
import { FollowUpTimeline } from "./FollowUpTimeline";
import { FollowUpTodoPane, type V2TodoPatchInput } from "./FollowUpTodoPane";
import { MerchantQueuePane } from "./MerchantQueuePane";
import {
  ORDERED_STAGES,
  PIPELINE_STAGES,
  UNCONVERTED_STAGES,
  countStagesInStatus,
  filterMerchants,
  formatStageLabel,
  isSuspectedNonMerchant,
  mergeMerchantList,
  removeMerchantFromList,
  resolveNextActiveIdAfterUpdate,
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

function defaultDraft(card: V2MerchantCard): ContactDraft {
  return {
    nextDate: card.next_follow_up_at || "",
    nextAction: card.next_action || "",
    logNote: "",
    manualNote: card.contact_note || card.manual_note || "",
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
  const [inspectorTab, setInspectorTab] = useState<"todos" | "dossier" | "messages">("todos");
  const [messagesMountedFor, setMessagesMountedFor] = useState<string | null>(null);
  const [messageMemberId, setMessageMemberId] = useState<string | null>(null);
  const [jumpTarget, setJumpTarget] = useState<{ contactId: string; target: MessageJumpTarget } | null>(null);
  const [refreshingId, setRefreshingId] = useState<string | null>(null);

  // Header inline contact remark & note editor
  const [remarkEditorOpen, setRemarkEditorOpen] = useState(false);
  const [customRemarkInput, setCustomRemarkInput] = useState("");
  const [contactNoteInput, setContactNoteInput] = useState("");
  const [savingRemark, setSavingRemark] = useState(false);

  // Header same-company linking panel
  const [companyPickerOpen, setCompanyPickerOpen] = useState(false);
  const [companyQuery, setCompanyQuery] = useState("");
  const [companyRoleLabel, setCompanyRoleLabel] = useState("");
  const [companyCandidates, setCompanyCandidates] = useState<V2CompanyCandidate[]>([]);
  const [companyBusy, setCompanyBusy] = useState(false);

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
          if (totalTodo === 0 && result.status_counts.unconverted > 0) {
            setStatusFilter("unconverted");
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
        pinnedContactId: null,
        suspectedOnly,
      }),
    [data, statusFilter, stageFilter, query, suspectedOnly],
  );

  useEffect(() => {
    if (!focusContactId || !data) return;
    const target =
      data.items.find((x) => x.contact_id === focusContactId) ||
      data.items.find((x) =>
        (x.linked_members || []).some((m) => m.contact_id === focusContactId),
      );
    if (target) {
      if (target.stage === "暂缓" || target.stage === "无效") {
        setStatusFilter("archived");
      } else if (target.stage === "备货中") {
        setStatusFilter("ordered");
      } else {
        setStatusFilter("unconverted");
      }
      setStageFilter("all");
      setSuspectedOnly(false);
      setQuery("");
      setActiveId(target.contact_id);
      if (target.contact_id !== focusContactId) {
        setMessageMemberId(focusContactId);
      }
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
    setRemarkEditorOpen(false);
    setCompanyPickerOpen(false);
    setCompanyQuery("");
    setCompanyRoleLabel("");
    setMessageMemberId(selected?.contact_id ?? null);
  }, [selected?.contact_id]);

  useEffect(() => {
    if (inspectorTab === "messages" && selected) {
      setMessagesMountedFor(selected.contact_id);
    }
  }, [inspectorTab, selected?.contact_id]);

  useEffect(() => {
    setJumpTarget((prev) => {
      if (!prev || !selected) return null;
      const clusterIds = new Set([
        selected.contact_id,
        ...(selected.linked_members || []).map((m) => m.contact_id),
      ]);
      return clusterIds.has(prev.contactId) ? prev : null;
    });
  }, [selected?.contact_id, selected?.linked_members]);

  useEffect(() => {
    if (!selected) return;
    const saved = draftsRef.current.get(selected.contact_id);
    setDraft(saved && saved.dirty ? saved : defaultDraft(selected));
  }, [
    selected?.contact_id,
    selected?.next_follow_up_at,
    selected?.next_action,
    selected?.manual_note,
    selected?.contact_note,
  ]);

  useEffect(() => {
    if (!account || !selected || !companyPickerOpen) {
      setCompanyCandidates([]);
      return;
    }
    const controller = new AbortController();
    setCompanyBusy(true);
    const params = new URLSearchParams({ account_id: account });
    if (companyQuery.trim()) params.set("q", companyQuery.trim());
    request<{ items: V2CompanyCandidate[] }>(
      `/api/v2/merchants/${encodeURIComponent(selected.contact_id)}/company-candidates?${params}`,
      { signal: controller.signal },
    )
      .then((res) => {
        if (!controller.signal.aborted) setCompanyCandidates(res.items || []);
      })
      .catch(() => {
        if (!controller.signal.aborted) setCompanyCandidates([]);
      })
      .finally(() => {
        if (!controller.signal.aborted) setCompanyBusy(false);
      });
    return () => controller.abort();
  }, [account, selected?.contact_id, companyPickerOpen, companyQuery]);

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

  const applyCardAndAdvanceIfOut = (
    card: V2MerchantCard,
    extraRemoveIds: string[] = [],
  ) => {
    if (!data) return;
    const prevVisible = items;
    let nextList = mergeMerchantList(data, card);
    for (const rid of extraRemoveIds) {
      if (rid !== card.contact_id) {
        nextList = removeMerchantFromList(nextList, rid);
      }
    }
    const nextVisible = filterMerchants(nextList.items, {
      statusFilter,
      stageFilter,
      query,
      pinnedContactId: null,
      suspectedOnly,
    }).items;
    const nextActive = resolveNextActiveIdAfterUpdate(prevVisible, nextVisible, activeId);
    setData(nextList);
    setActiveId(nextActive);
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
      applyCardAndAdvanceIfOut(updated);
      setTodosReload((v) => v + 1);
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
        applyCardAndAdvanceIfOut(res.card);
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
      if (data) {
        const prevVisible = items;
        const nextList = removeMerchantFromList(data, merchant.contact_id);
        const nextVisible = filterMerchants(nextList.items, {
          statusFilter,
          stageFilter,
          query,
          pinnedContactId: null,
          suspectedOnly,
        }).items;
        setData(nextList);
        setActiveId(resolveNextActiveIdAfterUpdate(prevVisible, nextVisible, activeId));
      }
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
      applyCardAndAdvanceIfOut(updated);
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

  const openRemarkEditor = () => {
    if (!selected) return;
    setCompanyPickerOpen(false);
    setCustomRemarkInput(selected.custom_remark || "");
    setContactNoteInput(selected.contact_note || selected.manual_note || "");
    setRemarkEditorOpen((v) => !v);
  };

  const saveContactRemark = async () => {
    if (!account || !selected || savingRemark) return;
    setSavingRemark(true);
    try {
      const res = await request<{
        contact_id: string;
        display_name: string;
        custom_remark: string;
        copy_name: string;
        contact_note: string;
        card: V2MerchantCard | null;
      }>(`/api/v2/contacts/${encodeURIComponent(selected.contact_id)}/remark`, {
        method: "PATCH",
        body: JSON.stringify({
          account_id: account,
          custom_remark: customRemarkInput,
          contact_note: contactNoteInput,
        }),
      });
      clearDraft(selected.contact_id);
      if (res.card) {
        applyCardAndAdvanceIfOut(res.card);
      }
      setRemarkEditorOpen(false);
      notify("已保存联系人备注");
    } catch (reason) {
      notify(messageFor(reason));
    } finally {
      setSavingRemark(false);
    }
  };

  const linkSameCompanyMember = async (candidate: V2CompanyCandidate) => {
    if (!account || !selected || companyBusy) return;
    setCompanyBusy(true);
    try {
      const res = await request<{ primary_contact_id: string; card: V2MerchantCard }>(
        `/api/v2/merchants/${encodeURIComponent(selected.contact_id)}/company-links`,
        {
          method: "POST",
          body: JSON.stringify({
            account_id: account,
            member_contact_id: candidate.contact_id,
            role_label: companyRoleLabel.trim(),
          }),
        },
      );
      applyCardAndAdvanceIfOut(res.card, [candidate.contact_id]);
      setTodosReload((v) => v + 1);
      setDemandReload((v) => v + 1);
      setLogsReload((v) => v + 1);
      setCompanyRoleLabel("");
      setCompanyPickerOpen(false);
      notify(`已将 ${candidate.display_name} 归并到 ${res.card.display_name} 同公司名下`);
    } catch (reason) {
      notify(messageFor(reason));
    } finally {
      setCompanyBusy(false);
    }
  };

  const unlinkSameCompanyMember = async (memberId: string, memberName: string) => {
    if (!account || !selected) return;
    try {
      const params = new URLSearchParams({ account_id: account });
      const res = await request<{ unlinked: string; card: V2MerchantCard }>(
        `/api/v2/merchants/${encodeURIComponent(selected.contact_id)}/company-links/${encodeURIComponent(memberId)}?${params}`,
        { method: "DELETE" },
      );
      applyCardAndAdvanceIfOut(res.card);
      setReload((v) => v + 1);
      setTodosReload((v) => v + 1);
      setDemandReload((v) => v + 1);
      setLogsReload((v) => v + 1);
      if (messageMemberId === memberId) {
        setMessageMemberId(selected.contact_id);
      }
      notify(`已解除 ${memberName} 的同公司关联`);
    } catch (reason) {
      notify(messageFor(reason));
    }
  };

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
      applyCardAndAdvanceIfOut(res.card);
      notify("已新增跟进待办");
      return true;
    } catch (reason) {
      notify(messageFor(reason));
      return false;
    }
  };

  const updateTodo = async (
    todoId: string,
    patch: V2TodoPatchInput,
  ): Promise<void> => {
    if (!account || !selected) return;
    try {
      const res = await request<{
        todo: V2MerchantTodo;
        next_todo?: V2MerchantTodo;
        card: V2MerchantCard;
      }>(
        `/api/v2/merchants/${encodeURIComponent(selected.contact_id)}/todos/${encodeURIComponent(todoId)}`,
        {
          method: "PATCH",
          body: JSON.stringify({ account_id: account, ...patch }),
        },
      );
      setTodos((prev) => {
        const next = prev.map((t) => (t.todo_id === todoId ? res.todo : t));
        return res.next_todo ? [res.next_todo, ...next] : next;
      });
      applyCardAndAdvanceIfOut(res.card);
      if (patch.status === "done") {
        setLogsReload((v) => v + 1);
        notify(res.next_todo ? "已完成待办并排入下次跟进" : "已完成待办并记入跟进时间线");
      } else if (patch.status === "dismissed") {
        notify("已取消该待办");
      } else if (patch.title !== undefined || patch.due_date !== undefined) {
        notify("已修改跟进待办");
      } else if (patch.status === "open") {
        notify("已确认加入待执行清单");
      }
    } catch (reason) {
      notify(messageFor(reason));
    }
  };

  const createManualFollowUpLog = async (payload: {
    note: string;
    next_follow_up_at: string | null;
  }): Promise<boolean> => {
    if (!account || !selected) return false;
    try {
      const res = await request<{ card: V2MerchantCard; log: V2FollowUpLog }>(
        `/api/v2/merchants/${encodeURIComponent(selected.contact_id)}/follow-up`,
        {
          method: "POST",
          body: JSON.stringify({
            account_id: account,
            note: payload.note,
            next_follow_up_at: payload.next_follow_up_at,
          }),
        },
      );
      setLogs((prev) => [res.log, ...prev]);
      applyCardAndAdvanceIfOut(res.card);
      notify("已记录跟进轨迹");
      return true;
    } catch (reason) {
      notify(messageFor(reason));
      return false;
    }
  };

  const updateFollowUpLog = async (
    logId: number,
    patch: { note?: string; next_follow_up_at?: string | null },
  ): Promise<boolean> => {
    if (!account || !selected) return false;
    try {
      const res = await request<{ log: V2FollowUpLog }>(
        `/api/v2/merchants/${encodeURIComponent(selected.contact_id)}/logs/${logId}`,
        {
          method: "PATCH",
          body: JSON.stringify({ account_id: account, ...patch }),
        },
      );
      setLogs((prev) => prev.map((l) => (l.id === logId ? res.log : l)));
      notify("已修改跟进记录");
      return true;
    } catch (reason) {
      notify(messageFor(reason));
      return false;
    }
  };

  const deleteFollowUpLog = async (logId: number): Promise<void> => {
    if (!account || !selected) return;
    try {
      const params = new URLSearchParams({ account_id: account });
      const res = await request<{ deleted: number; card: V2MerchantCard }>(
        `/api/v2/merchants/${encodeURIComponent(selected.contact_id)}/logs/${logId}?${params}`,
        { method: "DELETE" },
      );
      setLogs((prev) => prev.filter((l) => l.id !== logId));
      applyCardAndAdvanceIfOut(res.card);
      notify("已删除该条跟进记录");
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
      setTodosReload((v) => v + 1);
      applyCardAndAdvanceIfOut(res.card);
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
      setTodosReload((v) => v + 1);
      applyCardAndAdvanceIfOut(res.card);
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
      setTodosReload((v) => v + 1);
      applyCardAndAdvanceIfOut(res.card);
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
      setTodosReload((v) => v + 1);
      applyCardAndAdvanceIfOut(res.card);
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
      applyCardAndAdvanceIfOut(updated);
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
    const targetContactId = snippet.source_contact_id || selected.contact_id;
    setMessageMemberId(targetContactId);
    setMessagesMountedFor(selected.contact_id);
    setInspectorTab("messages");
    setJumpTarget((prev) => ({
      contactId: targetContactId,
      target: { day, messageId: snippet.message_id, seq: (prev?.target.seq ?? 0) + 1 },
    }));
  };

  const statusCounts = data?.status_counts || {
    pending_confirm: 0,
    todo: data?.due_count ?? 0,
    scheduled: 0,
    unconverted: data ? UNCONVERTED_STAGES.reduce((sum, s) => sum + (data.funnel_counts[s] ?? 0), 0) : 0,
    ordered: data ? ORDERED_STAGES.reduce((sum, s) => sum + (data.funnel_counts[s] ?? 0), 0) : 0,
    active: data ? PIPELINE_STAGES.reduce((sum, s) => sum + (data.funnel_counts[s] ?? 0), 0) : 0,
    archived: data ? (data.funnel_counts["暂缓"] ?? 0) + (data.funnel_counts["无效"] ?? 0) : 0,
  };

  const combinedTodoCount = statusCounts.todo + statusCounts.scheduled;
  const statusTabs: { value: V2StatusFilter; label: string; count: number }[] = [
    { value: "todo", label: "待跟进", count: combinedTodoCount },
    { value: "unconverted", label: "未转化商家", count: statusCounts.unconverted },
    { value: "ordered", label: "已下单", count: statusCounts.ordered },
    { value: "archived", label: "已暂缓", count: statusCounts.archived },
  ];

  const availableStages: V2Stage[] = UNCONVERTED_STAGES;

  const stageCounts = useMemo(
    () => countStagesInStatus(data?.items || [], statusFilter),
    [data, statusFilter],
  );

  const activeTodoCount = selected ? (selected.open_todo_count ?? 0) : 0;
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
    statusFilter === "todo"
      ? "跟进日程"
      : statusFilter === "ordered"
        ? "已下单老客"
        : statusFilter === "archived"
          ? "已暂缓"
          : "未转化商家";

  const linkedMembers = selected?.linked_members || [];
  const effectiveMessageContactId =
    selected &&
    messageMemberId &&
    (messageMemberId === selected.contact_id ||
      linkedMembers.some((m) => m.contact_id === messageMemberId))
      ? messageMemberId
      : (selected?.contact_id ?? null);
  const currentNoteText = (selected?.contact_note || selected?.manual_note || "").trim();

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
            {(statusFilter === "todo" || statusFilter === "unconverted") && (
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
                placeholder="搜索商家、备注或同公司成员…"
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
          onSelect={(cid) => setActiveId(cid)}
        />

        <section className="ag-inspector-pane" aria-label="商家跟进状态工作区">
          {!selected || !account ? (
            <div className="ag-empty tall">
              <CheckCircle2 size={24} />
              <strong>当前列表暂无待处理商家</strong>
              <p>可从左侧切换其他状态列表，或等待下一轮微信消息自动同步。</p>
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
                    {selected.custom_remark && selected.custom_remark !== selected.copy_name && (
                      <span className="ag-wechat-subname" title="原始微信名（点右侧复制可直接搜微信）">
                        微信: {selected.copy_name}
                      </span>
                    )}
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
                    <button
                      type="button"
                      className={`ag-btn ghost${remarkEditorOpen ? " active" : ""}`}
                      onClick={openRemarkEditor}
                      title="设置联系人备注名与跟进备注说明（不受微信同步覆盖）"
                    >
                      <Pencil size={13} />
                      备注
                    </button>
                    <button
                      type="button"
                      className={`ag-btn ghost${companyPickerOpen ? " active" : ""}`}
                      onClick={() => {
                        setRemarkEditorOpen(false);
                        setCompanyPickerOpen((v) => !v);
                      }}
                      title="关联同一家公司的老板/运营/单证联系人，合并为一张主卡跟进并共享已下单状态"
                    >
                      <Link2 size={13} />
                      关联同公司
                    </button>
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

                {(currentNoteText || linkedMembers.length > 0) && (
                  <div className="ag-contact-context-strip">
                    {currentNoteText && (
                      <button
                        type="button"
                        className="ag-contact-note-chip"
                        onClick={openRemarkEditor}
                        title="点击修改联系人备注"
                      >
                        <Pencil size={11} />
                        <span>备注：{currentNoteText}</span>
                      </button>
                    )}
                    {linkedMembers.map((m) => (
                      <span key={m.contact_id} className="ag-company-member-pill">
                        <Building2 size={11} />
                        <button
                          type="button"
                          className="ag-company-member-jump"
                          title={`点击查看 ${m.display_name} 的沟通原文`}
                          onClick={() => {
                            setMessageMemberId(m.contact_id);
                            setMessagesMountedFor(selected.contact_id);
                            setInspectorTab("messages");
                          }}
                        >
                          {m.role_label ? `${m.role_label} · ` : ""}
                          {m.display_name}
                        </button>
                        <button
                          type="button"
                          className="ag-company-member-unlink"
                          aria-label={`解除关联 ${m.display_name}`}
                          title="解除同公司关联"
                          onClick={() => void unlinkSameCompanyMember(m.contact_id, m.display_name)}
                        >
                          <X size={11} />
                        </button>
                      </span>
                    ))}
                  </div>
                )}

                {remarkEditorOpen && (
                  <div className="ag-inline-drawer" role="region" aria-label="编辑联系人备注">
                    <div className="ag-inline-drawer-row">
                      <input
                        type="text"
                        aria-label="联系人备注名"
                        value={customRemarkInput}
                        onChange={(e) => setCustomRemarkInput(e.target.value)}
                        placeholder={`备注名（可选，留空显示微信名 ${selected.copy_name}）`}
                      />
                      <input
                        type="text"
                        aria-label="联系人备注说明"
                        value={contactNoteInput}
                        onChange={(e) => setContactNoteInput(e.target.value)}
                        onKeyDown={(e) => {
                          if (e.key === "Enter") {
                            e.preventDefault();
                            void saveContactRemark();
                          } else if (e.key === "Escape") {
                            setRemarkEditorOpen(false);
                          }
                        }}
                        placeholder="备注说明（如：主营德国灯具、老板拍板、每周四出货）…"
                      />
                      <button
                        type="button"
                        className="ag-btn solid"
                        disabled={savingRemark}
                        onClick={() => void saveContactRemark()}
                      >
                        {savingRemark ? "保存中…" : "保存联系人备注"}
                      </button>
                      <button
                        type="button"
                        className="ag-btn ghost"
                        disabled={savingRemark}
                        onClick={() => setRemarkEditorOpen(false)}
                      >
                        取消
                      </button>
                    </div>
                  </div>
                )}

                {companyPickerOpen && (
                  <div className="ag-inline-drawer" role="region" aria-label="关联同公司联系人">
                    <div className="ag-inline-drawer-row">
                      <input
                        type="search"
                        aria-label="搜索同公司联系人"
                        value={companyQuery}
                        onChange={(e) => setCompanyQuery(e.target.value)}
                        placeholder="搜索微信名或备注（默认优先推荐同群成员）…"
                      />
                      <input
                        type="text"
                        aria-label="同公司成员分工标签"
                        className="ag-role-tag-input"
                        value={companyRoleLabel}
                        onChange={(e) => setCompanyRoleLabel(e.target.value)}
                        placeholder="分工（如：运营 / 单证）"
                      />
                      <button
                        type="button"
                        className="ag-btn ghost"
                        onClick={() => setCompanyPickerOpen(false)}
                      >
                        收起
                      </button>
                    </div>
                    {companyBusy ? (
                      <div className="ag-hint">正在查找同群及可关联联系人…</div>
                    ) : !companyCandidates.length ? (
                      <div className="ag-hint">未找到匹配的候选联系人，可输入名称检索全量名录。</div>
                    ) : (
                      <div className="ag-company-candidates">
                        {companyCandidates.map((cand) => (
                          <div key={cand.contact_id} className="ag-company-candidate-row">
                            <div className="ag-company-candidate-info">
                              <strong>{cand.display_name}</strong>
                              {cand.shared_group_title && (
                                <span className="ag-shared-group-badge">
                                  同群：{cand.shared_group_title}
                                </span>
                              )}
                              {cand.linked_to_primary_name && (
                                <span className="ag-hint">
                                  当前已关联至 {cand.linked_to_primary_name}
                                </span>
                              )}
                            </div>
                            <button
                              type="button"
                              className="ag-btn solid"
                              aria-label={`关联 ${cand.display_name}`}
                              disabled={companyBusy}
                              onClick={() => void linkSameCompanyMember(cand)}
                            >
                              关联
                            </button>
                          </div>
                        ))}
                      </div>
                    )}
                  </div>
                )}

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
                    <FollowUpTimeline
                      logs={logs}
                      busy={logsBusy}
                      onCreateLog={createManualFollowUpLog}
                      onUpdateLog={updateFollowUpLog}
                      onDeleteLog={deleteFollowUpLog}
                    />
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

                {(inspectorTab === "messages" || messagesMountedFor === selected.contact_id) &&
                  effectiveMessageContactId && (
                    <div className="ag-inspector-messages" hidden={inspectorTab !== "messages"}>
                      {linkedMembers.length > 0 && (
                        <div className="ag-member-session-bar" role="group" aria-label="切换同公司成员会话">
                          <span className="ag-hint">查看会话：</span>
                          <button
                            type="button"
                            className={`ag-date-pill${effectiveMessageContactId === selected.contact_id ? " active" : ""}`}
                            onClick={() => setMessageMemberId(selected.contact_id)}
                          >
                            主：{selected.display_name}
                          </button>
                          {linkedMembers.map((m) => (
                            <button
                              key={m.contact_id}
                              type="button"
                              className={`ag-date-pill${effectiveMessageContactId === m.contact_id ? " active" : ""}`}
                              onClick={() => setMessageMemberId(m.contact_id)}
                            >
                              {m.role_label ? `${m.role_label}：` : ""}
                              {m.display_name}
                            </button>
                          ))}
                        </div>
                      )}
                      <MessageBrowser
                        key={`${account}:${effectiveMessageContactId}`}
                        contact={{ account_id: account, contact_id: effectiveMessageContactId }}
                        revision={revision}
                        visible={inspectorTab === "messages"}
                        jumpTarget={
                          jumpTarget && jumpTarget.contactId === effectiveMessageContactId
                            ? jumpTarget.target
                            : null
                        }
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
