import { useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { AnimatePresence, motion, useReducedMotion } from "motion/react";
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
import { CampaignWaveDialog } from "./CampaignWaveDialog";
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
  platform: "平台同事",
  unknown: "非业务",
};

const SPRING_PILL = { type: "spring" as const, stiffness: 500, damping: 38, mass: 0.7 };

function defaultDraft(card: V2MerchantCard): ContactDraft {
  return {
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
  const systemReducedMotion = useReducedMotion();
  const reduceMotion = Boolean(settings.preferences.reduce_motion || systemReducedMotion);
  const [statusFilter, setStatusFilter] = useState<V2StatusFilter>("todo");
  const [stageFilter, setStageFilter] = useState<V2Stage | "all">("all");
  const [suspectedOnly, setSuspectedOnly] = useState(false);
  const [stageFilterMenuOpen, setStageFilterMenuOpen] = useState(false);
  const [campaignDialogOpen, setCampaignDialogOpen] = useState(false);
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
  const [pinnedContactId, setPinnedContactId] = useState<string | null>(null);
  const [inspectorTab, setInspectorTab] = useState<"todos" | "dossier" | "messages">("todos");
  const [messagesMountedFor, setMessagesMountedFor] = useState<string | null>(null);
  const [messageMemberId, setMessageMemberId] = useState<string | null>(null);
  const [jumpTarget, setJumpTarget] = useState<{ contactId: string; target: MessageJumpTarget } | null>(null);
  const [refreshingId, setRefreshingId] = useState<string | null>(null);

  // Header inline contact remark-name editor (archive note stays in 备货档案 bottom)
  const [remarkEditorOpen, setRemarkEditorOpen] = useState(false);
  const [customRemarkInput, setCustomRemarkInput] = useState("");
  const [savingRemark, setSavingRemark] = useState(false);

  // Header same-company multi-member & primary-switch panel
  const [companyPickerOpen, setCompanyPickerOpen] = useState(false);
  const [companyQuery, setCompanyQuery] = useState("");
  const [companyCandidates, setCompanyCandidates] = useState<V2CompanyCandidate[]>([]);
  const [companyCandidatesReload, setCompanyCandidatesReload] = useState(0);
  const [companyLoading, setCompanyLoading] = useState(false);
  const [companyMutating, setCompanyMutating] = useState(false);
  const keepCompanyOpenForRef = useRef<string | null>(null);
  const paneMotionKeyRef = useRef<{ contactId: string; motionKey: string } | null>(null);
  const stageFilterPopoverRef = useRef<HTMLDivElement | null>(null);
  const remarkPopoverRef = useRef<HTMLDivElement | null>(null);
  const companyPopoverRef = useRef<HTMLDivElement | null>(null);

  const dataRef = useRef<V2MerchantList | null>(data);
  dataRef.current = data;
  const activeIdRef = useRef<string | null>(activeId);
  activeIdRef.current = activeId;
  const pinnedContactIdRef = useRef<string | null>(pinnedContactId);
  pinnedContactIdRef.current = pinnedContactId;
  const clearPinnedContact = () => {
    if (pinnedContactIdRef.current !== null) {
      pinnedContactIdRef.current = null;
      setPinnedContactId(null);
    }
  };
  const filtersRef = useRef({
    statusFilter,
    stageFilter,
    query,
    suspectedOnly,
  });
  filtersRef.current = { statusFilter, stageFilter, query, suspectedOnly };

  useEffect(() => {
    if (!remarkEditorOpen && !companyPickerOpen && !stageFilterMenuOpen) return;
    const handleDocMouseDown = (ev: MouseEvent) => {
      const target = ev.target as Node | null;
      if (!target) return;
      if (remarkEditorOpen && remarkPopoverRef.current && !remarkPopoverRef.current.contains(target)) {
        setRemarkEditorOpen(false);
      }
      if (companyPickerOpen && companyPopoverRef.current && !companyPopoverRef.current.contains(target)) {
        setCompanyPickerOpen(false);
      }
      if (
        stageFilterMenuOpen &&
        stageFilterPopoverRef.current &&
        !stageFilterPopoverRef.current.contains(target)
      ) {
        setStageFilterMenuOpen(false);
      }
    };
    const handleDocKeyDown = (ev: KeyboardEvent) => {
      if (ev.key !== "Escape") return;
      if (remarkEditorOpen) setRemarkEditorOpen(false);
      if (companyPickerOpen) setCompanyPickerOpen(false);
      if (stageFilterMenuOpen) setStageFilterMenuOpen(false);
    };
    document.addEventListener("mousedown", handleDocMouseDown);
    document.addEventListener("keydown", handleDocKeyDown);
    return () => {
      document.removeEventListener("mousedown", handleDocMouseDown);
      document.removeEventListener("keydown", handleDocKeyDown);
    };
  }, [remarkEditorOpen, companyPickerOpen, stageFilterMenuOpen]);

  const lastSyncSeqRef = useRef(syncCompletedSeq);
  const initialTabAdjustedRef = useRef(false);

  const draftsRef = useRef<Map<string, ContactDraft>>(new Map());
  const [draft, setDraft] = useState<ContactDraft>({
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
        pinnedContactId,
        suspectedOnly,
      }),
    [data, statusFilter, stageFilter, query, pinnedContactId, suspectedOnly],
  );

  useEffect(() => {
    if (!focusContactId || !data) return;
    const target =
      data.items.find((x) => x.contact_id === focusContactId) ||
      data.items.find((x) =>
        (x.linked_members || []).some((m) => m.contact_id === focusContactId),
      );
    if (target) {
      if (target.stage === "暂缓") {
        setStatusFilter("archived");
      } else if (target.stage === "已下单") {
        setStatusFilter("ordered");
      } else {
        setStatusFilter("unconverted");
      }
      setStageFilter("all");
      setSuspectedOnly(false);
      setQuery("");
      clearPinnedContact();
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
    if (selected && keepCompanyOpenForRef.current === selected.contact_id) {
      keepCompanyOpenForRef.current = null;
    } else {
      setCompanyPickerOpen(false);
      setCompanyQuery("");
    }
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
  ]);

  useEffect(() => {
    if (!account || !selected || !companyPickerOpen) {
      setCompanyCandidates([]);
      setCompanyLoading(false);
      return;
    }
    const controller = new AbortController();
    setCompanyLoading((prev) => prev || companyCandidates.length === 0);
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
        if (!controller.signal.aborted) setCompanyLoading(false);
      });
    return () => controller.abort();
  }, [account, selected?.contact_id, companyPickerOpen, companyQuery, companyCandidatesReload]);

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
    options?: {
      mode?: "advance" | "keep";
      extraRemoveIds?: string[];
      preferredActiveId?: string;
      sourceContactId?: string;
      alsoMergeCard?: V2MerchantCard;
    },
  ) => {
    const mode = options?.mode ?? "keep";
    const extraRemoveIds = options?.extraRemoveIds ?? [];
    const preferredActiveId = options?.preferredActiveId;
    const sourceContactId = options?.sourceContactId;
    const alsoMergeCard = options?.alsoMergeCard;

    const prevData = dataRef.current;
    if (!prevData) {
      setData((prev) => (prev ? mergeMerchantList(prev, card) : prev));
      return;
    }

    const liveFilters = filtersRef.current;
    const liveActiveId = activeIdRef.current;
    const livePinnedId = pinnedContactIdRef.current;

    let nextList = mergeMerchantList(prevData, card);
    if (alsoMergeCard && alsoMergeCard.contact_id) {
      nextList = mergeMerchantList(nextList, alsoMergeCard);
    }
    for (const rid of extraRemoveIds) {
      if (rid !== card.contact_id) {
        nextList = removeMerchantFromList(nextList, rid);
      }
    }

    const userStayedOnTarget =
      !sourceContactId ||
      liveActiveId === sourceContactId ||
      liveActiveId === card.contact_id ||
      liveActiveId === null;

    if (userStayedOnTarget) {
      if (mode === "keep") {
        const targetId = preferredActiveId || card.contact_id;
        const targetCard =
          nextList.items.find((x) => x.contact_id === targetId) ?? card;
        const stillMatches =
          filterMerchants([targetCard], {
            ...liveFilters,
            pinnedContactId: null,
          }).items.length > 0;
        const nextPin = stillMatches ? null : targetId;
        if (nextPin !== livePinnedId) {
          pinnedContactIdRef.current = nextPin;
          setPinnedContactId(nextPin);
        }
        if (liveActiveId !== targetId) {
          activeIdRef.current = targetId;
          setActiveId(targetId);
        }
      } else {
        const prevVisible = filterMerchants(prevData.items, {
          ...liveFilters,
          pinnedContactId: livePinnedId,
        }).items;
        const nextPin =
          livePinnedId &&
          (livePinnedId === sourceContactId ||
            livePinnedId === card.contact_id ||
            extraRemoveIds.includes(livePinnedId))
            ? null
            : livePinnedId;
        if (nextPin !== livePinnedId) {
          pinnedContactIdRef.current = nextPin;
          setPinnedContactId(nextPin);
        }
        const nextVisible = filterMerchants(nextList.items, {
          ...liveFilters,
          pinnedContactId: nextPin,
        }).items;
        const nextActive =
          preferredActiveId && nextVisible.some((x) => x.contact_id === preferredActiveId)
            ? preferredActiveId
            : resolveNextActiveIdAfterUpdate(prevVisible, nextVisible, liveActiveId);
        if (nextActive !== liveActiveId) {
          activeIdRef.current = nextActive;
          setActiveId(nextActive);
        }
      }
    }

    dataRef.current = nextList;
    setData(nextList);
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
    const targetId = merchant.contact_id;
    const wasArchived = merchant.stage === "暂缓";
    try {
      const updated = await request<V2MerchantCard>(
        `/api/v2/merchants/${encodeURIComponent(targetId)}`,
        {
          method: "PATCH",
          body: JSON.stringify({
            account_id: account,
            stage: nextStage,
            stage_locked: lockStage,
          }),
        },
      );
      applyCardAndAdvanceIfOut(updated, { mode: "advance", sourceContactId: targetId });
      if (activeIdRef.current === updated.contact_id) {
        setTodosReload((v) => v + 1);
        setLogsReload((v) => v + 1);
      }
      notify(
        nextStage === "暂缓"
          ? `已将 ${merchant.display_name} 移入「已暂缓」（静默免打扰，主动询价或出新 EU-FH 单自动唤醒）`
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
    const targetId = merchant.contact_id;
    try {
      const res = await request<V2RoleUpdateResponse>("/api/v2/contacts/roles", {
        method: "POST",
        body: JSON.stringify({
          account_id: account,
          contact_ids: [targetId],
          role: "merchant",
        }),
      });
      if (res.card) {
        applyCardAndAdvanceIfOut(res.card, {
          mode: filtersRef.current.suspectedOnly ? "advance" : "keep",
          sourceContactId: targetId,
        });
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
    const targetId = merchant.contact_id;
    try {
      const res = await request<V2RoleUpdateResponse>("/api/v2/contacts/roles", {
        method: "POST",
        body: JSON.stringify({
          account_id: account,
          contact_ids: [targetId],
          role: nextRole,
        }),
      });
      clearDraft(targetId);
      if (res.promoted_primary_card) {
        applyCardAndAdvanceIfOut(res.promoted_primary_card, {
          mode: "advance",
          extraRemoveIds: [targetId],
          preferredActiveId: res.promoted_primary_card.contact_id,
          sourceContactId: targetId,
        });
      } else {
        const prevData = dataRef.current;
        if (prevData) {
          const liveFilters = filtersRef.current;
          const liveActiveId = activeIdRef.current;
          const livePinnedId = pinnedContactIdRef.current;
          const prevVisible = filterMerchants(prevData.items, {
            ...liveFilters,
            pinnedContactId: livePinnedId,
          }).items;
          if (livePinnedId === targetId) {
            pinnedContactIdRef.current = null;
            setPinnedContactId(null);
          }
          const nextList = removeMerchantFromList(prevData, targetId);
          const nextVisible = filterMerchants(nextList.items, {
            ...liveFilters,
            pinnedContactId: livePinnedId === targetId ? null : livePinnedId,
          }).items;
          if (liveActiveId === targetId || liveActiveId === null) {
            const nextActive = resolveNextActiveIdAfterUpdate(prevVisible, nextVisible, liveActiveId);
            activeIdRef.current = nextActive;
            setActiveId(nextActive);
          }
          dataRef.current = nextList;
          setData(nextList);
        }
      }
      setUndoBanner({
        contactId: targetId,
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
        applyCardAndAdvanceIfOut(res.card, {
          mode: "keep",
          preferredActiveId: target.contactId,
        });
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
    const targetId = merchant.contact_id;
    setRefreshingId(targetId);
    try {
      const updated = await request<V2MerchantCard>(
        `/api/v2/merchants/${encodeURIComponent(targetId)}/refresh`,
        { method: "POST", body: JSON.stringify({ account_id: account, force: true }) },
      );
      applyCardAndAdvanceIfOut(updated, { sourceContactId: targetId });
      if (activeIdRef.current === updated.contact_id) {
        setTodosReload((v) => v + 1);
        setDemandReload((v) => v + 1);
      }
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
    setRemarkEditorOpen((v) => !v);
  };

  const saveContactRemark = async () => {
    if (!account || !selected || savingRemark) return;
    const targetId = selected.contact_id;
    setSavingRemark(true);
    try {
      const res = await request<{
        contact_id: string;
        display_name: string;
        custom_remark: string;
        copy_name: string;
        contact_note: string;
        card: V2MerchantCard | null;
      }>(`/api/v2/contacts/${encodeURIComponent(targetId)}/remark`, {
        method: "PATCH",
        body: JSON.stringify({
          account_id: account,
          custom_remark: customRemarkInput,
        }),
      });
      if (res.card) {
        applyCardAndAdvanceIfOut(res.card, { sourceContactId: targetId });
      }
      if (activeIdRef.current === targetId) {
        setRemarkEditorOpen(false);
      }
      notify("已更新联系人备注名");
    } catch (reason) {
      notify(messageFor(reason));
    } finally {
      setSavingRemark(false);
    }
  };

  const linkSameCompanyMember = async (candidate: V2CompanyCandidate) => {
    if (!account || !selected || companyMutating) return;
    const targetId = selected.contact_id;
    setCompanyMutating(true);
    try {
      const res = await request<{ primary_contact_id: string; card: V2MerchantCard }>(
        `/api/v2/merchants/${encodeURIComponent(targetId)}/company-links`,
        {
          method: "POST",
          body: JSON.stringify({
            account_id: account,
            member_contact_id: candidate.contact_id,
          }),
        },
      );
      applyCardAndAdvanceIfOut(res.card, {
        extraRemoveIds: [candidate.contact_id],
        sourceContactId: targetId,
      });
      if (activeIdRef.current === res.card.contact_id) {
        setCompanyCandidates((prev) => prev.filter((c) => c.contact_id !== candidate.contact_id));
        setTodosReload((v) => v + 1);
        setDemandReload((v) => v + 1);
        setLogsReload((v) => v + 1);
        setCompanyCandidatesReload((v) => v + 1);
      }
      notify(`已将 ${candidate.display_name} 归并到 ${res.card.display_name} 同公司名下`);
    } catch (reason) {
      notify(messageFor(reason));
    } finally {
      setCompanyMutating(false);
    }
  };

  const promoteCompanyPrimary = async (memberId: string, memberName: string) => {
    if (!account || !selected || companyMutating) return;
    const oldPrimaryId = selected.contact_id;
    const currentMotionKey =
      paneMotionKeyRef.current && paneMotionKeyRef.current.contactId === oldPrimaryId
        ? paneMotionKeyRef.current.motionKey
        : oldPrimaryId;
    setCompanyMutating(true);
    try {
      const res = await request<{ primary_contact_id: string; card: V2MerchantCard }>(
        `/api/v2/merchants/${encodeURIComponent(oldPrimaryId)}/company-primary`,
        {
          method: "POST",
          body: JSON.stringify({
            account_id: account,
            new_primary_contact_id: memberId,
          }),
        },
      );
      clearDraft(oldPrimaryId);
      if (activeIdRef.current === oldPrimaryId) {
        keepCompanyOpenForRef.current = res.card.contact_id;
        paneMotionKeyRef.current = {
          contactId: res.card.contact_id,
          motionKey: currentMotionKey,
        };
      }
      applyCardAndAdvanceIfOut(res.card, {
        extraRemoveIds: [oldPrimaryId],
        preferredActiveId: res.card.contact_id,
        sourceContactId: oldPrimaryId,
      });
      if (activeIdRef.current === res.card.contact_id) {
        setTodosReload((v) => v + 1);
        setDemandReload((v) => v + 1);
        setLogsReload((v) => v + 1);
        setCompanyCandidatesReload((v) => v + 1);
      }
      notify(`已将 ${memberName} 设为主卡，原阶段、待办与跟进记录已无损迁移`);
    } catch (reason) {
      notify(messageFor(reason));
    } finally {
      setCompanyMutating(false);
    }
  };

  const unlinkSameCompanyMember = async (memberId: string, memberName: string) => {
    if (!account || !selected || companyMutating) return;
    const targetId = selected.contact_id;
    setCompanyMutating(true);
    try {
      const params = new URLSearchParams({ account_id: account });
      const res = await request<{
        unlinked: string;
        card: V2MerchantCard;
        unlinked_card?: V2MerchantCard;
      }>(
        `/api/v2/merchants/${encodeURIComponent(targetId)}/company-links/${encodeURIComponent(memberId)}?${params}`,
        { method: "DELETE" },
      );
      if (res.unlinked_card && res.unlinked_card.contact_id) {
        applyCardAndAdvanceIfOut(res.card, {
          sourceContactId: targetId,
          alsoMergeCard: res.unlinked_card,
        });
      } else {
        applyCardAndAdvanceIfOut(res.card, { sourceContactId: targetId });
        setReload((v) => v + 1);
      }
      if (activeIdRef.current === res.card.contact_id) {
        setTodosReload((v) => v + 1);
        setDemandReload((v) => v + 1);
        setLogsReload((v) => v + 1);
        setCompanyCandidatesReload((v) => v + 1);
        if (messageMemberId === memberId) {
          setMessageMemberId(res.card.contact_id);
        }
      }
      notify(`已解除 ${memberName} 的同公司关联，数据已按来源拆分恢复`);
    } catch (reason) {
      notify(messageFor(reason));
    } finally {
      setCompanyMutating(false);
    }
  };

  const createTodo = async (title: string, dueDate: string): Promise<boolean> => {
    if (!account || !selected) return false;
    const targetId = selected.contact_id;
    try {
      const res = await request<{ todo: V2MerchantTodo; card: V2MerchantCard }>(
        `/api/v2/merchants/${encodeURIComponent(targetId)}/todos`,
        {
          method: "POST",
          body: JSON.stringify({
            account_id: account,
            title,
            due_date: dueDate || null,
          }),
        },
      );
      if (activeIdRef.current === targetId) {
        setTodos((prev) => [res.todo, ...prev]);
      }
      applyCardAndAdvanceIfOut(res.card, { sourceContactId: targetId });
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
    const targetId = selected.contact_id;
    try {
      const res = await request<{
        todo: V2MerchantTodo;
        next_todo?: V2MerchantTodo;
        card: V2MerchantCard;
      }>(
        `/api/v2/merchants/${encodeURIComponent(targetId)}/todos/${encodeURIComponent(todoId)}`,
        {
          method: "PATCH",
          body: JSON.stringify({ account_id: account, ...patch }),
        },
      );
      if (activeIdRef.current === targetId) {
        setTodos((prev) => {
          const next = prev.map((t) => (t.todo_id === todoId ? res.todo : t));
          return res.next_todo ? [res.next_todo, ...next] : next;
        });
      }
      applyCardAndAdvanceIfOut(res.card, {
        mode: patch.status === "done" ? "advance" : "keep",
        sourceContactId: targetId,
      });
      if (patch.status === "done") {
        if (activeIdRef.current === res.card.contact_id) {
          setLogsReload((v) => v + 1);
        }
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
    const targetId = selected.contact_id;
    try {
      const res = await request<{ card: V2MerchantCard; log: V2FollowUpLog }>(
        `/api/v2/merchants/${encodeURIComponent(targetId)}/follow-up`,
        {
          method: "POST",
          body: JSON.stringify({
            account_id: account,
            note: payload.note,
            next_follow_up_at: payload.next_follow_up_at,
          }),
        },
      );
      if (activeIdRef.current === targetId) {
        setLogs((prev) => [res.log, ...prev]);
      }
      applyCardAndAdvanceIfOut(res.card, { sourceContactId: targetId });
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
    const targetId = selected.contact_id;
    try {
      const res = await request<{ log: V2FollowUpLog; card?: V2MerchantCard }>(
        `/api/v2/merchants/${encodeURIComponent(targetId)}/logs/${logId}`,
        {
          method: "PATCH",
          body: JSON.stringify({ account_id: account, ...patch }),
        },
      );
      if (activeIdRef.current === targetId) {
        setLogs((prev) => prev.map((l) => (l.id === logId ? res.log : l)));
      }
      if (res.card) {
        applyCardAndAdvanceIfOut(res.card, { sourceContactId: targetId });
      }
      notify("已修改跟进记录");
      return true;
    } catch (reason) {
      notify(messageFor(reason));
      return false;
    }
  };

  const deleteFollowUpLog = async (logId: number): Promise<void> => {
    if (!account || !selected) return;
    const targetId = selected.contact_id;
    try {
      const params = new URLSearchParams({ account_id: account });
      const res = await request<{ deleted: number; card: V2MerchantCard }>(
        `/api/v2/merchants/${encodeURIComponent(targetId)}/logs/${logId}?${params}`,
        { method: "DELETE" },
      );
      if (activeIdRef.current === targetId) {
        setLogs((prev) => prev.filter((l) => l.id !== logId));
      }
      applyCardAndAdvanceIfOut(res.card, { sourceContactId: targetId });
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
    const targetId = selected.contact_id;
    try {
      const res = await request<{ entry: V2DemandEntry; card: V2MerchantCard }>(
        `/api/v2/merchants/${encodeURIComponent(targetId)}/demand-entries`,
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
      applyCardAndAdvanceIfOut(res.card, { sourceContactId: targetId });
      if (activeIdRef.current === res.card.contact_id) {
        setDemandReload((v) => v + 1);
        setTodosReload((v) => v + 1);
      }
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
    const targetId = selected.contact_id;
    try {
      const res = await request<{ entry: V2DemandEntry; card: V2MerchantCard }>(
        `/api/v2/merchants/${encodeURIComponent(targetId)}/demand-entries/${encodeURIComponent(entryId)}`,
        {
          method: "PATCH",
          body: JSON.stringify({ account_id: account, ...payload }),
        },
      );
      if (activeIdRef.current === targetId) {
        setDemandEntries((prev) => prev.map((e) => (e.entry_id === entryId ? res.entry : e)));
      }
      applyCardAndAdvanceIfOut(res.card, { sourceContactId: targetId });
      if (activeIdRef.current === res.card.contact_id) {
        setTodosReload((v) => v + 1);
      }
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
    const targetId = selected.contact_id;
    try {
      const params = new URLSearchParams({ account_id: account });
      const res = await request<{ deleted_count: number; card: V2MerchantCard }>(
        `/api/v2/merchants/${encodeURIComponent(targetId)}/demand-entries/cleanup-legacy?${params}`,
        { method: "POST" },
      );
      applyCardAndAdvanceIfOut(res.card, { sourceContactId: targetId });
      if (activeIdRef.current === res.card.contact_id) {
        setDemandReload((v) => v + 1);
        setTodosReload((v) => v + 1);
      }
      notify(`已清理 ${res.deleted_count} 条旧版非批次杂项`);
    } catch (reason) {
      notify(messageFor(reason));
    }
  };

  const deleteDemandEntry = async (entryId: string): Promise<void> => {
    if (!account || !selected) return;
    const targetId = selected.contact_id;
    try {
      const params = new URLSearchParams({ account_id: account });
      const res = await request<{ deleted: boolean; card: V2MerchantCard }>(
        `/api/v2/merchants/${encodeURIComponent(targetId)}/demand-entries/${encodeURIComponent(entryId)}?${params}`,
        { method: "DELETE" },
      );
      if (activeIdRef.current === targetId) {
        setDemandEntries((prev) => prev.filter((e) => e.entry_id !== entryId));
      }
      applyCardAndAdvanceIfOut(res.card, { sourceContactId: targetId });
      if (activeIdRef.current === res.card.contact_id) {
        setTodosReload((v) => v + 1);
      }
      notify("已删除该条备货记录");
    } catch (reason) {
      notify(messageFor(reason));
    }
  };

  const saveNotes = async () => {
    if (!account || !selected || savingNotes) return;
    const targetId = selected.contact_id;
    const noteToSave = draft.manualNote;
    setSavingNotes(true);
    try {
      const updated = await request<V2MerchantCard>(
        `/api/v2/merchants/${encodeURIComponent(targetId)}`,
        {
          method: "PATCH",
          body: JSON.stringify({
            account_id: account,
            manual_note: noteToSave,
          }),
        },
      );
      clearDraft(targetId);
      applyCardAndAdvanceIfOut(updated, { sourceContactId: targetId });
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
    archived: data ? data.funnel_counts["暂缓"] ?? 0 : 0,
  };

  const combinedTodoCount = statusCounts.todo + statusCounts.scheduled;
  const inboxTab: { value: V2StatusFilter; label: string; count: number } = {
    value: "todo",
    label: "待跟进",
    count: combinedTodoCount,
  };
  const poolTabs: { value: V2StatusFilter; label: string; count: number }[] = [
    { value: "unconverted", label: "未转化", count: statusCounts.unconverted },
    { value: "ordered", label: "已下单", count: statusCounts.ordered },
    { value: "archived", label: "已暂缓", count: statusCounts.archived },
  ];

  const availableStages: V2Stage[] = statusFilter === "todo" ? PIPELINE_STAGES : UNCONVERTED_STAGES;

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
  const paneMotionKey = (() => {
    if (!selected) return "empty";
    if (paneMotionKeyRef.current && paneMotionKeyRef.current.contactId === selected.contact_id) {
      return paneMotionKeyRef.current.motionKey;
    }
    paneMotionKeyRef.current = {
      contactId: selected.contact_id,
      motionKey: selected.contact_id,
    };
    return selected.contact_id;
  })();
  const effectiveMessageContactId =
    selected &&
    messageMemberId &&
    (messageMemberId === selected.contact_id ||
      linkedMembers.some((m) => m.contact_id === messageMemberId))
      ? messageMemberId
      : (selected?.contact_id ?? null);

  return (
    <section className="ag-workspace" aria-label="半托商家跟进控制台">
      <div className="ag-command-strip ag-command-single">
        <div className="ag-command-top">
          <div className="ag-dual-rail-wrap">
            <div className="ag-inbox-rail" role="tablist" aria-label="行动收件箱">
              <button
                type="button"
                role="tab"
                aria-selected={statusFilter === inboxTab.value}
                className={`ag-stage-tab is-inbox${statusFilter === inboxTab.value ? " active" : ""}${inboxTab.count > 0 ? " has-due" : ""}`}
                onClick={() => {
                  clearPinnedContact();
                  setStatusFilter(inboxTab.value);
                  setStageFilter("all");
                  setSuspectedOnly(false);
                  setStageFilterMenuOpen(false);
                }}
              >
                {statusFilter === inboxTab.value && (
                  <motion.span
                    className="ag-stage-bg"
                    layoutId="ag-funnel-pill"
                    transition={SPRING_PILL}
                  />
                )}
                <span className="ag-inbox-dot" aria-hidden="true" />
                <span className="ag-stage-label">{inboxTab.label}</span>
                <em className="ag-stage-count">{inboxTab.count}</em>
              </button>
            </div>

            <span className="ag-rail-divider" aria-hidden="true" />

            <div className="ag-pool-rail" role="tablist" aria-label="客户资产池">
              {poolTabs.map((opt) => {
                const active = statusFilter === opt.value;
                return (
                  <button
                    key={opt.value}
                    type="button"
                    role="tab"
                    aria-selected={active}
                    className={`ag-stage-tab${active ? " active" : ""}`}
                    onClick={() => {
                      clearPinnedContact();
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
          </div>

          <div className="ag-command-right">
            {statusFilter === "todo" && (
              <div className="ag-popover-wrap" ref={stageFilterPopoverRef}>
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
                        clearPinnedContact();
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
                            clearPinnedContact();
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
                  clearPinnedContact();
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
                onChange={(e) => {
                  clearPinnedContact();
                  setQuery(e.target.value);
                }}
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
          stageFilter={stageFilter}
          stageCounts={stageCounts}
          campaignSummary={data?.campaign_summary}
          items={items}
          activeId={activeId}
          pinnedOutOfFilter={pinnedOutOfFilter}
          busy={busy}
          hasData={!!data}
          onSelect={(cid) => {
            setActiveId(cid);
            if (pinnedContactIdRef.current && pinnedContactIdRef.current !== cid) {
              clearPinnedContact();
            }
          }}
          onChangeStageFilter={(next) => {
            clearPinnedContact();
            setStageFilter(next);
            setSuspectedOnly(false);
          }}
          onOpenCampaignDialog={() => setCampaignDialogOpen(true)}
        />

        <section className="ag-inspector-pane" aria-label="商家跟进状态工作区">
          {!selected || !account ? (
            <div className="ag-empty tall">
              <CheckCircle2 size={24} />
              <strong>当前列表暂无待处理商家</strong>
              <p>可从左侧切换其他状态列表，或等待下一轮微信消息自动同步。</p>
            </div>
          ) : (() => {
            const inspectorInner = (
              <>
                <header className="ag-inspector-header">
                  <div className="ag-inspector-title">
                    <div className="ag-title-identity">
                      <h2 title={selected.display_name}>{selected.display_name}</h2>
                      <div className="ag-popover-wrap" ref={remarkPopoverRef}>
                        <button
                          type="button"
                          className={`ag-remark-trigger-pill${remarkEditorOpen ? " active" : ""}`}
                          onClick={openRemarkEditor}
                          aria-label="编辑联系人备注名"
                          aria-expanded={remarkEditorOpen}
                          title="点击通过小气泡修改联系人备注名（不受微信同步覆盖）"
                        >
                          <Pencil size={11} />
                          <span>备注</span>
                        </button>
                        {remarkEditorOpen && (
                          <div
                            className="ag-remark-bubble"
                            role="dialog"
                            aria-label="修改联系人备注名"
                          >
                            <div className="ag-remark-bubble-head">
                              <strong>修改备注名字</strong>
                              <span className="ag-hint">微信原名：{selected.copy_name}</span>
                            </div>
                            <input
                              type="text"
                              aria-label="联系人备注名"
                              autoFocus
                              value={customRemarkInput}
                              onChange={(e) => setCustomRemarkInput(e.target.value)}
                              onKeyDown={(e) => {
                                if (e.key === "Enter") {
                                  e.preventDefault();
                                  void saveContactRemark();
                                } else if (e.key === "Escape") {
                                  setRemarkEditorOpen(false);
                                }
                              }}
                              placeholder={`留空恢复显示 ${selected.copy_name}`}
                            />
                            <div className="ag-remark-bubble-foot">
                              {customRemarkInput ? (
                                <button
                                  type="button"
                                  className="text-button"
                                  disabled={savingRemark}
                                  onClick={() => setCustomRemarkInput("")}
                                >
                                  清空
                                </button>
                              ) : (
                                <span />
                              )}
                              <div className="ag-remark-bubble-btns">
                                <button
                                  type="button"
                                  className="ag-btn ghost ag-btn-xs"
                                  disabled={savingRemark}
                                  onClick={() => setRemarkEditorOpen(false)}
                                >
                                  取消
                                </button>
                                <button
                                  type="button"
                                  className="ag-btn solid ag-btn-xs"
                                  disabled={savingRemark}
                                  onClick={() => void saveContactRemark()}
                                >
                                  {savingRemark ? "保存中…" : "保存备注名"}
                                </button>
                              </div>
                            </div>
                          </div>
                        )}
                      </div>
                      {selected.custom_remark && selected.custom_remark !== selected.copy_name ? (
                        <button
                          type="button"
                          className="ag-wechat-copy-pill"
                          onClick={() => void copyText(selected.copy_name, "已复制微信名称")}
                          title="点击复制原始微信名去微信搜索"
                        >
                          <span>微信: {selected.copy_name}</span>
                          <Copy size={11} />
                        </button>
                      ) : (
                        <button
                          type="button"
                          className="ag-inline-icon-btn"
                          aria-label="复制微信名称"
                          title={`点击复制微信名称：${selected.copy_name}`}
                          onClick={() => void copyText(selected.copy_name, "已复制微信名称")}
                        >
                          <Copy size={13} />
                        </button>
                      )}
                      <div className="ag-popover-wrap" ref={companyPopoverRef}>
                        <button
                          type="button"
                          className={`ag-company-trigger-pill${linkedMembers.length > 0 ? " has-members" : ""}${companyPickerOpen ? " active" : ""}`}
                          aria-expanded={companyPickerOpen}
                          onClick={() => {
                            setRemarkEditorOpen(false);
                            setCompanyPickerOpen((v) => !v);
                          }}
                          title={
                            linkedMembers.length > 0
                              ? `同公司共 ${linkedMembers.length + 1} 人，点击管理成员、连续关联多人或切换主卡`
                              : "关联同一家公司的其他微信号，合并为一张主卡跟进并共享已下单状态"
                          }
                        >
                          {linkedMembers.length > 0 ? (
                            <>
                              <Building2 size={12} />
                              <span>
                                {linkedMembers[0].display_name}
                                {linkedMembers.length > 1 ? ` 等${linkedMembers.length}人` : ""}
                              </span>
                              <ChevronDown size={11} />
                            </>
                          ) : (
                            <>
                              <Link2 size={11} />
                              <span>同公司</span>
                            </>
                          )}
                        </button>
                        {companyPickerOpen && (
                          <div className="ag-company-popover" role="dialog" aria-label="同公司成员管理">
                            <div className="ag-company-roster">
                              <div className="ag-company-roster-row is-primary">
                                <div className="ag-company-roster-left">
                                  <span className="ag-primary-badge">主卡</span>
                                  <strong className="ag-roster-name" title={selected.display_name}>
                                    {selected.display_name}
                                  </strong>
                                  <span className="ag-roster-sub">当前主跟踪（汇总全公司单号与待办）</span>
                                </div>
                              </div>
                              {linkedMembers.map((m) => (
                                <div key={m.contact_id} className="ag-company-roster-row">
                                  <div className="ag-company-roster-left">
                                    <Building2 size={12} className="ag-roster-icon" />
                                    <strong className="ag-roster-name" title={m.display_name}>
                                      {m.display_name}
                                    </strong>
                                    {m.display_name !== m.copy_name && (
                                      <span className="ag-roster-sub" title={m.copy_name}>
                                        微信: {m.copy_name}
                                      </span>
                                    )}
                                  </div>
                                  <div className="ag-company-roster-actions">
                                    <button
                                      type="button"
                                      className="ag-btn ghost ag-btn-xs"
                                      onClick={() => {
                                        setMessageMemberId(m.contact_id);
                                        setMessagesMountedFor(selected.contact_id);
                                        setInspectorTab("messages");
                                        setCompanyPickerOpen(false);
                                      }}
                                    >
                                      看会话
                                    </button>
                                    <button
                                      type="button"
                                      className="ag-btn ghost ag-btn-xs"
                                      aria-label={`设为主卡 ${m.display_name}`}
                                      disabled={companyMutating}
                                      title="将该联系人切换为主跟踪卡，无损迁移当前阶段、待办与跟进记录"
                                      onClick={() => void promoteCompanyPrimary(m.contact_id, m.display_name)}
                                    >
                                      设为主卡
                                    </button>
                                    <button
                                      type="button"
                                      className="ag-icon-del"
                                      aria-label={`解除关联 ${m.display_name}`}
                                      title="解除同公司关联"
                                      onClick={() => void unlinkSameCompanyMember(m.contact_id, m.display_name)}
                                    >
                                      <X size={13} />
                                    </button>
                                  </div>
                                </div>
                              ))}
                            </div>

                            <label className="ag-popover-search">
                              <Search size={13} />
                              <input
                                type="search"
                                aria-label="搜索同公司联系人"
                                value={companyQuery}
                                onChange={(e) => setCompanyQuery(e.target.value)}
                                placeholder="搜索微信名或备注添加同公司成员（优先推荐同群）…"
                              />
                            </label>

                            {companyLoading && !companyCandidates.length ? (
                              <div className="ag-hint">正在查找同群及可关联联系人…</div>
                            ) : !companyCandidates.length ? (
                              <div className="ag-hint">暂无更多同群候选人，可在上方输入名字搜索全量联系人连续关联。</div>
                            ) : (
                              <div className="ag-company-candidates">
                                {companyCandidates.map((cand) => (
                                  <div key={cand.contact_id} className="ag-company-candidate-row">
                                    <div className="ag-company-candidate-info">
                                      <strong className="ag-candidate-name" title={cand.display_name}>
                                        {cand.display_name}
                                      </strong>
                                      {(cand.shared_group_title || cand.linked_to_primary_name) && (
                                        <div className="ag-candidate-meta">
                                          {cand.shared_group_title && (
                                            <span
                                              className="ag-shared-group-badge"
                                              title={`同群：${cand.shared_group_title}`}
                                            >
                                              同群：{cand.shared_group_title}
                                            </span>
                                          )}
                                          {cand.linked_to_primary_name && (
                                            <span className="ag-candidate-linked">
                                              已关联至 {cand.linked_to_primary_name}
                                            </span>
                                          )}
                                        </div>
                                      )}
                                    </div>
                                    <button
                                      type="button"
                                      className="ag-btn solid ag-btn-xs"
                                      aria-label={`关联 ${cand.display_name}`}
                                      disabled={companyMutating}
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
                      </div>
                    </div>
                    {selected.stage === "暂缓" && (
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
                    {selected.stage === "暂缓" ? (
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
                        title="暂缓跟进（默认静默，客户主动发头程询价、出新 EU-FH 单或手动恢复时自动唤醒）"
                      >
                        <PauseCircle size={13} />
                        暂缓
                      </button>
                    )}
                    <button
                      type="button"
                      className="ag-btn ghost ag-icon-action"
                      aria-label="刷新"
                      title="增量 AI 刷新当前商家卡片"
                      disabled={refreshingId === selected.contact_id}
                      onClick={() => void refreshOne(selected)}
                    >
                      <RefreshCw
                        size={13}
                        className={refreshingId === selected.contact_id ? "spin" : ""}
                      />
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
              </>
            );
            return reduceMotion ? (
              <div key={paneMotionKey} className="ag-inspector-inner">
                {inspectorInner}
              </div>
            ) : (
              <AnimatePresence mode="wait" initial={false}>
                <motion.div
                  key={paneMotionKey}
                  className="ag-inspector-inner"
                  initial={{ opacity: 0, y: 6 }}
                  animate={{ opacity: 1, y: 0 }}
                  exit={{ opacity: 0, y: -4 }}
                  transition={{ duration: 0.16, ease: [0.22, 1, 0.36, 1] }}
                >
                  {inspectorInner}
                </motion.div>
              </AnimatePresence>
            );
          })()}
        </section>
      </div>

      {campaignDialogOpen && account && (
        <CampaignWaveDialog
          open={campaignDialogOpen}
          accountId={account}
          summary={data?.campaign_summary}
          onClose={() => setCampaignDialogOpen(false)}
          onLaunched={(res) => {
            setCampaignDialogOpen(false);
            setStatusFilter("todo");
            setStageFilter("all");
            setReload((v) => v + 1);
            notify(`已发起「${res.title}」，${res.target_count} 家未转化商家已推入待跟进`);
          }}
        />
      )}
    </section>
  );
}
