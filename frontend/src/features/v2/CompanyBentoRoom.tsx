import { motion } from "motion/react";
import { Fragment, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import {
  AlertCircle,
  ArrowLeft,
  BookOpen,
  Building2,
  Check,
  ChevronLeft,
  ChevronRight,
  Clock,
  Copy,
  FileText,
  GitMerge,
  History,
  ListTodo,
  MessageSquare,
  Package,
  PauseCircle,
  Pencil,
  Plus,
  RefreshCw,
  Sparkles,
  Star,
  Store,
  Trash2,
  UserPlus,
  Users,
  X,
} from "lucide-react";
import { messageFor, request } from "../../api/client";
import type {
  AppSettings,
  CloudUserPublic,
  CompanyMemoryDoc,
  Role,
  V2BlockerType,
  V2CompanyBentoDetail,
  V2CompanyListResponse,
  V2CompanyShipment,
  V2CompanyTodo,
  V2CompanyTodoKind,
  V2ContactCandidateItem,
  V2MergeSuggestionAction,
  V2RoleUpdateResponse,
  V2ShipmentChannel,
  V2ShipmentStatus,
  V2Stage,
} from "../../api/types";
import type { MessageJumpTarget } from "../messages/MessageBrowser";
import { beijingTodayIso, formatBeijingShortTime } from "./beijingTime";
import { MemoryLedgerDrawer, type MemoryDocPatchInput } from "../cloud/MemoryLedgerDrawer";
import { CompanySearchCombobox, type CompanySearchOption } from "./CompanySearchCombobox";

const FUNNEL_STAGES: V2Stage[] = ["新建联", "需求沟通", "报价促单", "已下单"];
const BLOCKER_OPTIONS: { key: V2BlockerType; label: string }[] = [
  { key: "", label: "无卡点" },
  { key: "price", label: "价格不满意" },
  { key: "timeliness", label: "时效/船期不匹配" },
  { key: "waiting_cargo", label: "等货好/等箱单" },
  { key: "qualification", label: "税号/VAT/资质办理中" },
  { key: "platform_issue", label: "平台政策/建单受阻" },
  { key: "awaiting_quote", label: "等服务商/内部核价" },
  { key: "polite_hold", label: "客套回复/暂无出货计划" },
  { key: "other", label: "其他原因" },
];
const SHIPMENT_STATUS_LABELS: Record<V2ShipmentStatus, string> = {
  intent: "待核实意向",
  ordered: "已下平台单",
  external: "外走流失",
  cancelled: "已取消",
};
const TODO_KIND_LABELS: Record<V2CompanyTodoKind, string> = {
  icebreak: "新客破冰",
  reply_inquiry: "询价待回",
  chase_provider: "催服务商",
  follow_quote: "报价跟进",
  verify_intent: "意向核单",
  campaign: "价卡触达",
  manual: "跟进计划",
};
const LOG_ACTION_LABELS: Record<string, string> = {
  check_in: "跟进记录",
  note: "跟进备注",
  stage_change: "阶段推进",
  merge: "档案归并",
};

export interface RollingMemoryHighlight {
  tag?: string;
  text: string;
}

const MEMORY_FILLER_RE =
  /(?:当前处于备货中，?平台侧无需介入[。；;.]*|平台侧无需介入[。；;.]*|近期无头程相关有效沟通[。；;.]*|具体报价未在近期信息中更新，?)/g;

function truncateHighlight(s: string, maxLen = 88): string {
  const clean = s.replace(/^[，,。；;、\s]+|[，,。；;、\s]+$/g, "").trim();
  if (clean.length <= maxLen) return clean;
  return `${clean.slice(0, maxLen - 1).trim()}…`;
}

export function parseRollingMemoryHighlights(
  raw: string | null | undefined,
  hasStructuredCargo = false,
): RollingMemoryHighlight[] {
  const stripped = (raw || "").replace(MEMORY_FILLER_RE, " ").trim();
  if (!stripped) return [];

  // 1) New explicit tagged lines: 【最新动态】... / [报价基准] ... / - 跟进重点：...
  const rawLines = stripped
    .split(/\r?\n+/)
    .map((l) => l.trim())
    .filter(Boolean);
  const taggedItems: RollingMemoryHighlight[] = [];
  for (const line of rawLines) {
    const bracketMatch = line.match(/^[-•·*\d.)\s]*[【\[]([\u4e00-\u9fa5A-Za-z0-9]{2,8})[】\]][：:\s]*(.+)$/);
    if (bracketMatch) {
      const txt = truncateHighlight(bracketMatch[2], 96);
      if (txt) taggedItems.push({ tag: bracketMatch[1], text: txt });
      continue;
    }
    const colonBulletMatch = line.match(/^[-•·*]\s*([\u4e00-\u9fa5]{2,6})[：:]\s*(.+)$/);
    if (colonBulletMatch) {
      const txt = truncateHighlight(colonBulletMatch[2], 96);
      if (txt) taggedItems.push({ tag: colonBulletMatch[1], text: txt });
    }
  }
  if (taggedItems.length > 0) {
    return taggedItems.slice(0, 3);
  }

  // 2) Short single-sentence summary without legacy multi-section labels -> render cleanly as 1 item
  const hasLegacyLabels = /(?:货盘|航线报价|下一步)[:：]?/.test(stripped);
  if (rawLines.length === 1 && stripped.length <= 78 && !hasLegacyLabels) {
    return [{ text: stripped }];
  }

  // 3) Legacy merged paragraphs / walls-of-text -> distill into <= 3 deduplicated high-signal bullets
  const normalized = stripped
    .replace(/\s+(?=(?:货盘|航线报价|最新动态|最新进展|下一步)[:：]?)/g, "\n")
    .replace(/(?<=[。！？])\s*/g, "\n");
  const segments = normalized
    .split(/\r?\n+/)
    .map((s) => s.trim())
    .filter((s) => s.length >= 4);

  const progressList: string[] = [];
  const quoteList: string[] = [];
  const actionList: string[] = [];
  const cargoList: string[] = [];

  for (const seg of segments) {
    if (/^货盘[:：]/.test(seg)) {
      const body = seg.replace(/^货盘[:：]\s*/, "").trim();
      if (body && !cargoList.includes(body)) cargoList.push(body);
      continue;
    }
    if (/^航线报价[:：]/.test(seg)) {
      const body = seg.replace(/^航线报价[:：]\s*/, "").trim();
      if (body && !quoteList.includes(body)) quoteList.push(body);
      continue;
    }
    if (/^(?:下一步(?:平台侧重点)?|待跟进|重点跟进|需进一步)/.test(seg)) {
      const body = seg
        .replace(/^(?:下一步(?:平台侧重点)?|待跟进)[:：\s]*/, "")
        .trim();
      if (body && !actionList.includes(body)) actionList.push(body);
      continue;
    }
    if (/\d+(?:\.\d+)?(?:\+\d+(?:\.\d+)?)?\s*元?\/(?:kg|cbm|方)/i.test(seg) && quoteList.length === 0 && !/商家\d+月/.test(seg)) {
      quoteList.push(seg);
      continue;
    }
    if (!progressList.includes(seg)) {
      progressList.push(seg);
    }
  }

  const out: RollingMemoryHighlight[] = [];
  if (progressList.length > 0) {
    out.push({ tag: "最新动态", text: truncateHighlight(progressList[0], 88) });
  }
  if (quoteList.length > 0) {
    out.push({ tag: "报价基准", text: truncateHighlight(quoteList[0], 88) });
  }
  if (actionList.length > 0) {
    out.push({ tag: "跟进重点", text: truncateHighlight(actionList[0], 84) });
  }
  if (out.length < 3 && progressList.length > 1) {
    out.push({ tag: "补充进展", text: truncateHighlight(progressList[1], 84) });
  }
  if (out.length < 2 && !hasStructuredCargo && cargoList.length > 0) {
    out.unshift({ tag: "货盘概况", text: truncateHighlight(cargoList[0], 84) });
  }

  if (out.length === 0) {
    return [{ text: truncateHighlight(stripped, 120) }];
  }
  return out.slice(0, 3);
}

function addDaysIso(baseIso: string, days: number): string {
  const [y, m, d] = baseIso.split("-").map(Number);
  const dt = new Date(Date.UTC(y, (m || 1) - 1, (d || 1) + days));
  return dt.toISOString().slice(0, 10);
}

export function CompanyBentoRoom({
  settings,
  companyId,
  queueIds = [],
  revision,
  backLabel = "返回公司档案",
  onBack,
  onNavigateCompany,
  onCompanyMergedInto,
  onCompanyDeleted,
  onOpenChat,
  onCloseChat,
  onCompanyLoaded,
  autoSyncControl,
  notify,
}: {
  settings: AppSettings;
  companyId: string;
  cloudUsers?: CloudUserPublic[];
  queueIds?: string[];
  revision: number;
  backLabel?: string;
  onBack: () => void;
  onNavigateCompany: (nextCompanyId: string) => void;
  onCompanyMergedInto?: (absorbedCompanyId: string, targetCompanyId: string) => void;
  onCompanyDeleted: (deletedCompanyId: string) => void;
  onOpenChat: (target?: MessageJumpTarget | null, companyName?: string) => void;
  onCloseChat?: () => void;
  onCompanyLoaded?: (companyName: string) => void;
  autoSyncControl?: ReactNode;
  notify: (text: string) => void;
}) {
  const account = settings.account_id;
  const isCloudMode = settings.run_mode === "cloud";
  const [detail, setDetail] = useState<V2CompanyBentoDetail | null>(null);
  const [ledgerOpen, setLedgerOpen] = useState(false);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [reload, setReload] = useState(0);
  const [aiRefreshing, setAiRefreshing] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const submittingRef = useRef(false);

  // Focused 2-tab layout
  const [activeTab, setActiveTab] = useState<"shipments_todos" | "shops_contacts">("shipments_todos");

  // Inline rename & modal manual note
  const [renaming, setRenaming] = useState(false);
  const [nameInput, setNameInput] = useState("");
  const [noteModalOpen, setNoteModalOpen] = useState(false);
  const [noteDraft, setNoteDraft] = useState("");
  const [cargoModalOpen, setCargoModalOpen] = useState(false);
  const [cargoMarketsDraft, setCargoMarketsDraft] = useState("");
  const [cargoChannelsDraft, setCargoChannelsDraft] = useState("");
  const [cargoCategoryDraft, setCargoCategoryDraft] = useState("");
  const [cargoVolumeDraft, setCargoVolumeDraft] = useState("");
  const [cargoQuoteDraft, setCargoQuoteDraft] = useState("");
  const [blockerTypeDraft, setBlockerTypeDraft] = useState<V2BlockerType>("");
  const [blockerNoteDraft, setBlockerNoteDraft] = useState("");

  // Decoupled Todo modal, Complete-with-note modal & Follow-up Log modal
  const [todoModalOpen, setTodoModalOpen] = useState(false);
  const [newTodoTitle, setNewTodoTitle] = useState("");
  const [newTodoReason, setNewTodoReason] = useState("");
  const [newTodoDue, setNewTodoDue] = useState("");

  const [completingTodo, setCompletingTodo] = useState<V2CompanyTodo | null>(null);
  const [completionNoteDraft, setCompletionNoteDraft] = useState("");

  const [logModalOpen, setLogModalOpen] = useState(false);
  const [newLogNote, setNewLogNote] = useState("");

  // Shops modal state (create & edit)
  const [shopModalOpen, setShopModalOpen] = useState(false);
  const [editingShopId, setEditingShopId] = useState<string | null>(null);
  const [shopIdInput, setShopIdInput] = useState("");
  const [shopNameInput, setShopNameInput] = useState("");
  const [shopEntityInput, setShopEntityInput] = useState("");
  const [shopRouteInput, setShopRouteInput] = useState("");

  // Shipments filter, modal create & inline row edit
  const [shopFilter, setShopFilter] = useState<string>("all");
  const [shipmentModalOpen, setShipmentModalOpen] = useState(false);
  const [shCargo, setShCargo] = useState("");
  const [shProvider, setShProvider] = useState("");
  const [editProvider, setEditProvider] = useState("");
  const [shStatus, setShStatus] = useState<V2ShipmentStatus>("intent");
  const [shChannel, setShChannel] = useState<V2ShipmentChannel>("卡航");
  const [shShopId, setShShopId] = useState("");
  const [shOrderNo, setShOrderNo] = useState("");
  const [shWarehouse, setShWarehouse] = useState("");
  const [shQuote, setShQuote] = useState("");
  const [editingShId, setEditingShId] = useState<string | null>(null);
  const [editOrderNo, setEditOrderNo] = useState("");
  const [editStatus, setEditStatus] = useState<V2ShipmentStatus>("ordered");
  const [editQuote, setEditQuote] = useState("");

  // Contacts candidate search modal, shared-group roster mode & suggestion collapse state
  const [addContactOpen, setAddContactOpen] = useState(false);
  const [candScope, setCandScope] = useState<"candidates" | "shared_groups">("candidates");
  const [candQuery, setCandQuery] = useState("");
  const [candidates, setCandidates] = useState<V2ContactCandidateItem[]>([]);
  const [mergeSugsExpanded, setMergeSugsExpanded] = useState(false);
  const [editingContactRemark, setEditingContactRemark] = useState<{
    contact_id: string;
    display_name: string;
    copy_name: string;
  } | null>(null);
  const [contactRemarkDraft, setContactRemarkDraft] = useState("");

  // Merge & Delete modals
  const [mergeOpen, setMergeOpen] = useState(false);
  const [mergeDirection, setMergeDirection] = useState<"into_target" | "absorb_source">("into_target");
  const [allCompanies, setAllCompanies] = useState<CompanySearchOption[]>([]);
  const [mergeSourceId, setMergeSourceId] = useState("");
  const [deleteOpen, setDeleteOpen] = useState(false);
  const [deleteRoleMark, setDeleteRoleMark] = useState<"keep" | "provider" | "unknown">("provider");

  const jumpSeqRef = useRef(0);
  const activeCompanyRef = useRef(companyId);
  const loadedCompanyIdRef = useRef<string>("");
  const renamingRef = useRef(false);
  const noteModalOpenRef = useRef(false);
  renamingRef.current = renaming;
  noteModalOpenRef.current = noteModalOpen;

  useEffect(() => {
    activeCompanyRef.current = companyId;
    return () => {
      activeCompanyRef.current = "";
    };
  }, [companyId]);

  const anyModalOpen =
    noteModalOpen ||
    cargoModalOpen ||
    todoModalOpen ||
    Boolean(completingTodo) ||
    logModalOpen ||
    shipmentModalOpen ||
    shopModalOpen ||
    addContactOpen ||
    Boolean(editingContactRemark) ||
    mergeOpen ||
    deleteOpen;

  useEffect(() => {
    if (!anyModalOpen) return;
    const onEsc = (ev: KeyboardEvent) => {
      if (ev.key !== "Escape") return;
      if (
        document.querySelector(".crm-calendar-popover") ||
        document.querySelector(".crm-calendar-modal") ||
        document.querySelector('[role="combobox"][aria-expanded="true"]')
      ) {
        return;
      }
      ev.preventDefault();
      ev.stopPropagation();
      if (deleteOpen) setDeleteOpen(false);
      else if (mergeOpen) setMergeOpen(false);
      else if (editingContactRemark) setEditingContactRemark(null);
      else if (addContactOpen) setAddContactOpen(false);
      else if (shopModalOpen) setShopModalOpen(false);
      else if (shipmentModalOpen) setShipmentModalOpen(false);
      else if (completingTodo) setCompletingTodo(null);
      else if (logModalOpen) setLogModalOpen(false);
      else if (todoModalOpen) setTodoModalOpen(false);
      else if (cargoModalOpen) setCargoModalOpen(false);
      else if (noteModalOpen) setNoteModalOpen(false);
    };
    window.addEventListener("keydown", onEsc, true);
    return () => window.removeEventListener("keydown", onEsc, true);
  }, [
    anyModalOpen,
    deleteOpen,
    mergeOpen,
    addContactOpen,
    editingContactRemark,
    shopModalOpen,
    shipmentModalOpen,
    completingTodo,
    logModalOpen,
    todoModalOpen,
    cargoModalOpen,
    noteModalOpen,
  ]);

  useEffect(() => {
    setCargoModalOpen(false);
    setMergeSugsExpanded(false);
    setLedgerOpen(false);
  }, [companyId]);

  useEffect(() => {
    if (!account || !companyId) return;
    const controller = new AbortController();
    setLoading(true);
    setError("");
    const params = new URLSearchParams({ account_id: account });
    request<V2CompanyBentoDetail>(
      `/api/v2/companies/${encodeURIComponent(companyId)}?${params}`,
      { signal: controller.signal },
    )
      .then((res) => {
        if (controller.signal.aborted) return;
        const isCompanySwitch = loadedCompanyIdRef.current !== companyId;
        loadedCompanyIdRef.current = companyId;
        setDetail(res);
        onCompanyLoaded?.(res.company.company_name);
        if (isCompanySwitch || !renamingRef.current) {
          setNameInput(res.company.company_name);
        }
        if (isCompanySwitch) {
          setRenaming(false);
        }
        if (isCompanySwitch || !noteModalOpenRef.current) {
          setNoteDraft(res.company.manual_note || "");
        }
        if (isCompanySwitch) {
          setNoteModalOpen(false);
          setCargoModalOpen(false);
          setTodoModalOpen(false);
          setCompletingTodo(null);
          setLogModalOpen(false);
          setShopFilter("all");
          setShShopId("");
        } else {
          setShopFilter((prev) =>
            prev !== "all" && res.shops.some((s) => s.shop_id === prev) ? prev : "all",
          );
          setShShopId((prev) =>
            prev && res.shops.some((s) => s.shop_id === prev) ? prev : "",
          );
        }
        setLoading(false);
      })
      .catch((err) => {
        if (controller.signal.aborted) return;
        setError(messageFor(err));
        setLoading(false);
      });
    return () => controller.abort();
  }, [account, companyId, revision, reload]);

  useEffect(() => {
    if (!addContactOpen || !account) return;
    const controller = new AbortController();
    const params = new URLSearchParams({
      account_id: account,
      q: candQuery.trim(),
      scope: candScope,
    });
    request<{ items: V2ContactCandidateItem[] }>(
      `/api/v2/companies/${encodeURIComponent(companyId)}/contact-candidates?${params}`,
      { signal: controller.signal },
    )
      .then((res) => {
        if (!controller.signal.aborted) setCandidates(res.items || []);
      })
      .catch(() => {
        if (!controller.signal.aborted) setCandidates([]);
      });
    return () => controller.abort();
  }, [addContactOpen, candQuery, candScope, account, companyId, detail?.contacts?.length, reload]);

  useEffect(() => {
    if (!mergeOpen || !account) return;
    const controller = new AbortController();
    const params = new URLSearchParams({ account_id: account });
    if (isCloudMode && detail?.company?.region) {
      params.set("region", detail.company.region);
    }
    request<V2CompanyListResponse>(`/api/v2/companies?${params}`, {
      signal: controller.signal,
    })
      .then((res) => {
        if (controller.signal.aborted) return;
        const peers = (res.items || []).filter((c) => c.company_id !== companyId);
        peers.sort((a, b) => {
          const scoreA = (a.name_confirmed ? 2 : 0) + (a.contact_count > 1 ? 2 : 0) + (a.shop_count > 0 ? 1 : 0);
          const scoreB = (b.name_confirmed ? 2 : 0) + (b.contact_count > 1 ? 2 : 0) + (b.shop_count > 0 ? 1 : 0);
          return scoreB - scoreA;
        });
        setAllCompanies(
          peers.map((c) => ({
            id: c.company_id,
            label: c.company_name,
            sublabel: [
              c.primary_contact_name ? `主沟通人: ${c.primary_contact_name}` : "",
              c.contact_count > 1 ? `${c.contact_count}位沟通人` : "",
              c.shop_count > 0 ? `${c.shop_count}店` : "",
            ]
              .filter(Boolean)
              .join(" · "),
            badge: c.stage,
            searchText: c.search_text || "",
          })),
        );
      })
      .catch(() => {});
    return () => controller.abort();
  }, [mergeOpen, account, companyId]);

  const queueIndex = useMemo(() => queueIds.indexOf(companyId), [queueIds, companyId]);
  const prevCompanyId = queueIndex > 0 ? queueIds[queueIndex - 1] : null;
  const nextCompanyId =
    queueIndex >= 0 && queueIndex < queueIds.length - 1 ? queueIds[queueIndex + 1] : null;

  const runMutation = async (fn: () => Promise<void>) => {
    if (submittingRef.current) return;
    submittingRef.current = true;
    setSubmitting(true);
    try {
      await fn();
    } finally {
      submittingRef.current = false;
      setSubmitting(false);
    }
  };

  const patchCompany = async (body: Record<string, unknown>, toast?: string) => {
    if (!account) return;
    await runMutation(async () => {
      try {
        await request(`/api/v2/companies/${encodeURIComponent(companyId)}`, {
          method: "PATCH",
          body: JSON.stringify({ account_id: account, ...body }),
        });
        setReload((v) => v + 1);
        if (toast) notify(toast);
      } catch (err) {
        notify(messageFor(err));
      }
    });
  };

  const patchMemoryDoc = async (patch: MemoryDocPatchInput, toastMsg: string) => {
    if (!account) return;
    await runMutation(async () => {
      try {
        const res = await request<{ company_id: string; memory_doc: CompanyMemoryDoc }>(
          `/api/v2/companies/${encodeURIComponent(companyId)}/memory-doc`,
          {
            method: "PATCH",
            body: JSON.stringify({ account_id: account, ...patch }),
          },
        );
        if (res?.memory_doc) {
          setDetail((prev) => (prev ? { ...prev, memory_doc: res.memory_doc } : prev));
        }
        setReload((v) => v + 1);
        notify(toastMsg);
      } catch (err) {
        notify(messageFor(err));
      }
    });
  };

  const triggerAiRefresh = async () => {
    if (!account || aiRefreshing) return;
    const reqCompanyId = companyId;
    setAiRefreshing(true);
    try {
      const updated = await request<V2CompanyBentoDetail>(
        `/api/v2/companies/${encodeURIComponent(reqCompanyId)}/refresh`,
        {
          method: "POST",
          body: JSON.stringify({ account_id: account }),
        },
      );
      if (activeCompanyRef.current === reqCompanyId) {
        setDetail(updated);
        onCompanyLoaded?.(updated.company.company_name);
        notify("已完成该公司 L2 滚动记忆与待办刷新");
      }
    } catch (err) {
      if (activeCompanyRef.current === reqCompanyId) {
        notify(messageFor(err));
      }
    } finally {
      if (activeCompanyRef.current === reqCompanyId) {
        setAiRefreshing(false);
      }
    }
  };

  const openCreateTodoModal = () => {
    setNewTodoTitle("");
    setNewTodoReason("");
    setNewTodoDue("");
    setTodoModalOpen(true);
  };

  const handleAddTodo = async () => {
    const title = newTodoTitle.trim();
    if (!account || !title) return;
    await runMutation(async () => {
      try {
        await request(`/api/v2/companies/${encodeURIComponent(companyId)}/todos`, {
          method: "POST",
          body: JSON.stringify({
            account_id: account,
            title,
            reason: newTodoReason.trim(),
            kind: "manual",
            due_date: newTodoDue || null,
          }),
        });
        setNewTodoTitle("");
        setNewTodoReason("");
        setNewTodoDue("");
        setTodoModalOpen(false);
        setReload((v) => v + 1);
        notify("已新建跟进待办");
      } catch (err) {
        notify(messageFor(err));
      }
    });
  };

  const handleTodoStatus = async (todoId: string, patch: Record<string, unknown>, msg: string) => {
    if (!account) return;
    await runMutation(async () => {
      try {
        await request(`/api/v2/company-todos/${encodeURIComponent(todoId)}`, {
          method: "PATCH",
          body: JSON.stringify({ account_id: account, ...patch }),
        });
        setCompletingTodo(null);
        setCompletionNoteDraft("");
        setReload((v) => v + 1);
        notify(msg);
      } catch (err) {
        notify(messageFor(err));
      }
    });
  };

  const handleAddLog = async () => {
    const note = newLogNote.trim();
    if (!account || !note) return;
    await runMutation(async () => {
      try {
        await request(`/api/v2/companies/${encodeURIComponent(companyId)}/logs`, {
          method: "POST",
          body: JSON.stringify({ account_id: account, note, action_type: "check_in" }),
        });
        setNewLogNote("");
        setLogModalOpen(false);
        setReload((v) => v + 1);
        notify("已记录跟进流水");
      } catch (err) {
        notify(messageFor(err));
      }
    });
  };

  const openCreateShopModal = () => {
    setEditingShopId(null);
    setShopIdInput("");
    setShopNameInput("");
    setShopEntityInput("");
    setShopRouteInput("");
    setShopModalOpen(true);
  };

  const handleSaveShop = async () => {
    const sid = (editingShopId || shopIdInput).trim();
    if (!account || !sid) return;
    await runMutation(async () => {
      try {
        if (editingShopId) {
          await request(
            `/api/v2/companies/${encodeURIComponent(companyId)}/shops/${encodeURIComponent(editingShopId)}`,
            {
              method: "PATCH",
              body: JSON.stringify({
                account_id: account,
                shop_name: shopNameInput.trim(),
                merchant_entity_id: shopEntityInput.trim(),
                route_note: shopRouteInput.trim(),
              }),
            },
          );
        } else {
          await request(`/api/v2/companies/${encodeURIComponent(companyId)}/shops`, {
            method: "POST",
            body: JSON.stringify({
              account_id: account,
              shop_id: sid,
              shop_name: shopNameInput.trim(),
              merchant_entity_id: shopEntityInput.trim(),
              route_note: shopRouteInput.trim(),
            }),
          });
        }
        setEditingShopId(null);
        setShopIdInput("");
        setShopNameInput("");
        setShopEntityInput("");
        setShopRouteInput("");
        setShopModalOpen(false);
        setReload((v) => v + 1);
        notify(`已保存店铺 ${sid}`);
      } catch (err) {
        notify(messageFor(err));
      }
    });
  };

  const handleDeleteShop = async (shopId: string) => {
    if (!account) return;
    await runMutation(async () => {
      try {
        await request(
          `/api/v2/companies/${encodeURIComponent(companyId)}/shops/${encodeURIComponent(shopId)}?account_id=${encodeURIComponent(account)}`,
          { method: "DELETE" },
        );
        setShShopId((prev) => (prev === shopId ? "" : prev));
        setShopFilter((prev) => (prev === shopId ? "all" : prev));
        setReload((v) => v + 1);
        notify(`已移除店铺 ${shopId}`);
      } catch (err) {
        notify(messageFor(err));
      }
    });
  };

  const openCreateShipmentModal = () => {
    setShCargo("");
    setShOrderNo("");
    setShWarehouse("");
    setShQuote("");
    setShProvider("");
    setShStatus("intent");
    setShChannel(detail?.company?.region === "us" ? "美森" : "卡航");
    setShShopId("");
    setShipmentModalOpen(true);
  };

  const handleAddShipment = async () => {
    if (!account || (!shCargo.trim() && !shOrderNo.trim())) return;
    await runMutation(async () => {
      try {
        const effectiveStatus = shOrderNo.trim() && shStatus === "intent" ? "ordered" : shStatus;
        await request(`/api/v2/companies/${encodeURIComponent(companyId)}/shipments`, {
          method: "POST",
          body: JSON.stringify({
            account_id: account,
            shop_id: shShopId,
            status: effectiveStatus,
            order_no: shOrderNo.trim(),
            provider_name: shProvider.trim(),
            channel: shChannel,
            cargo_summary: shCargo.trim(),
            target_warehouse: shWarehouse.trim(),
            quote_note: shQuote.trim(),
          }),
        });
        setShCargo("");
        setShOrderNo("");
        setShWarehouse("");
        setShQuote("");
        setShProvider("");
        setShStatus("intent");
        setShShopId("");
        setShipmentModalOpen(false);
        setReload((v) => v + 1);
        notify("已新增备货记录");
      } catch (err) {
        notify(messageFor(err));
      }
    });
  };

  const handleSaveEditShipment = async (sh: V2CompanyShipment) => {
    if (!account) return;
    const trimmedOrderNo = editOrderNo.trim();
    const effectiveStatus: V2ShipmentStatus =
      trimmedOrderNo && sh.status === "intent" && editStatus === "intent"
        ? "ordered"
        : editStatus;
    await runMutation(async () => {
      try {
        await request(
          `/api/v2/companies/${encodeURIComponent(companyId)}/shipments/${encodeURIComponent(sh.shipment_id)}`,
          {
            method: "PATCH",
            body: JSON.stringify({
              account_id: account,
              status: effectiveStatus,
              order_no: trimmedOrderNo,
              provider_name: editProvider.trim(),
              quote_note: editQuote.trim(),
            }),
          },
        );
        setEditingShId(null);
        setReload((v) => v + 1);
        notify("已更新备货状态");
      } catch (err) {
        notify(messageFor(err));
      }
    });
  };

  const handleDeleteShipment = async (shipmentId: string) => {
    if (!account) return;
    await runMutation(async () => {
      try {
        await request(
          `/api/v2/companies/${encodeURIComponent(companyId)}/shipments/${encodeURIComponent(shipmentId)}?account_id=${encodeURIComponent(account)}`,
          { method: "DELETE" },
        );
        setReload((v) => v + 1);
        notify("已删除备货记录");
      } catch (err) {
        notify(messageFor(err));
      }
    });
  };

  const handleBindCandidate = async (cid: string) => {
    if (!account) return;
    await runMutation(async () => {
      try {
        await request(`/api/v2/companies/${encodeURIComponent(companyId)}/contacts`, {
          method: "POST",
          body: JSON.stringify({ account_id: account, contact_id: cid }),
        });
        setCandidates((prev) => prev.filter((c) => c.contact_id !== cid));
        setReload((v) => v + 1);
        notify("已关联微信沟通人（可继续勾选关联其他同群同事）");
      } catch (err) {
        notify(messageFor(err));
      }
    });
  };

  const handleUnbindContact = async (cid: string) => {
    if (!account) return;
    await runMutation(async () => {
      try {
        const res = await request<{ company_deleted?: boolean }>(
          `/api/v2/companies/${encodeURIComponent(companyId)}/contacts/${encodeURIComponent(cid)}?account_id=${encodeURIComponent(account)}`,
          { method: "DELETE" },
        );
        if (res?.company_deleted) {
          notify("最后一位商家沟通人已解绑，该公司档案已自动清理");
          onCompanyDeleted(companyId);
          return;
        }
        setReload((v) => v + 1);
        notify("已解绑并恢复为独立客户档案与待办");
      } catch (err) {
        notify(messageFor(err));
      }
    });
  };

  const handleResolveMergeSug = async (cid: string, action: V2MergeSuggestionAction) => {
    if (!account) return;
    const toastByAction: Record<V2MergeSuggestionAction, string> = {
      accept: "已并入本公司沟通人",
      split: "已独立建档",
      dismiss: "已忽略该同群建议",
      mark_platform: "已标为「平台同事」并锁定（自动清理误建档案与待办）",
      mark_provider: "已标为「服务商」并锁定（自动清理误建档案与待办）",
      mark_unknown: "已标为「非业务」并锁定（自动清理误建档案与待办）",
    };
    await runMutation(async () => {
      try {
        const updated = await request<V2CompanyBentoDetail & { company_deleted?: boolean }>(
          `/api/v2/companies/${encodeURIComponent(companyId)}/merge-suggestions/${encodeURIComponent(cid)}/resolve`,
          {
            method: "POST",
            body: JSON.stringify({ account_id: account, action }),
          },
        );
        if (updated?.company_deleted) {
          notify(toastByAction[action]);
          onCompanyDeleted(companyId);
          return;
        }
        if (updated && updated.company) {
          setDetail(updated);
        }
        setReload((v) => v + 1);
        notify(toastByAction[action]);
      } catch (err) {
        notify(messageFor(err));
      }
    });
  };

  const handleDismissAllMergeSugs = async () => {
    if (!account) return;
    await runMutation(async () => {
      try {
        const updated = await request<V2CompanyBentoDetail>(
          `/api/v2/companies/${encodeURIComponent(companyId)}/merge-suggestions/dismiss-all`,
          {
            method: "POST",
            body: JSON.stringify({ account_id: account }),
          },
        );
        if (updated && updated.company) {
          setDetail(updated);
        }
        setMergeSugsExpanded(false);
        setReload((v) => v + 1);
        notify("已全部忽略当前同群待确认提示");
      } catch (err) {
        notify(messageFor(err));
      }
    });
  };

  const handleMarkContactNonMerchantRole = async (
    cid: string,
    targetRole: Exclude<Role, "merchant">,
    opts?: { fromBoundTable?: boolean },
  ) => {
    if (!account) return;
    const roleLabelMap: Record<Exclude<Role, "merchant">, string> = {
      platform: "平台同事",
      provider: "服务商",
      unknown: "非业务",
    };
    const isSoleBound = Boolean(opts?.fromBoundTable && (detail?.contacts?.length ?? 0) <= 1);
    await runMutation(async () => {
      try {
        await request<V2RoleUpdateResponse>("/api/v2/contacts/roles", {
          method: "POST",
          body: JSON.stringify({
            account_id: account,
            contact_ids: [cid],
            role: targetRole,
          }),
        });
        setCandidates((prev) =>
          prev.map((c) =>
            c.contact_id === cid
              ? {
                  ...c,
                  role: targetRole,
                  role_locked: true,
                  current_company_name: "",
                  is_same_group_recommend: false,
                }
              : c,
          ),
        );
        if (isSoleBound) {
          notify(`已将该联系人改标为「${roleLabelMap[targetRole]}」，原单人公司档案已自动清理`);
          onCompanyDeleted(companyId);
          return;
        }
        setReload((v) => v + 1);
        notify(`已标为「${roleLabelMap[targetRole]}」并锁定身份`);
      } catch (err) {
        notify(messageFor(err));
      }
    });
  };

  const handleConfirmMerge = async () => {
    if (!account || !mergeSourceId) return;
    const pickedLabel = allCompanies.find((x) => x.id === mergeSourceId)?.label || "目标公司";
    await runMutation(async () => {
      try {
        if (mergeDirection === "into_target") {
          const targetId = mergeSourceId;
          await request(`/api/v2/companies/${encodeURIComponent(targetId)}/merge`, {
            method: "POST",
            body: JSON.stringify({ account_id: account, source_company_id: companyId }),
          });
          setMergeOpen(false);
          setMergeSourceId("");
          notify(`已将「${co?.company_name || "当前档案"}」并入「${pickedLabel}」`);
          if (onCompanyMergedInto) {
            onCompanyMergedInto(companyId, targetId);
          } else {
            onNavigateCompany(targetId);
          }
          return;
        }
        await request(`/api/v2/companies/${encodeURIComponent(companyId)}/merge`, {
          method: "POST",
          body: JSON.stringify({ account_id: account, source_company_id: mergeSourceId }),
        });
        setMergeOpen(false);
        setMergeSourceId("");
        setReload((v) => v + 1);
        notify(`已将「${pickedLabel}」并入当前公司档案`);
      } catch (err) {
        notify(messageFor(err));
      }
    });
  };

  const handleConfirmDelete = async () => {
    if (!account) return;
    await runMutation(async () => {
      try {
        await request(
          `/api/v2/companies/${encodeURIComponent(companyId)}?account_id=${encodeURIComponent(account)}&mark_contacts_role=${deleteRoleMark}`,
          { method: "DELETE" },
        );
        setDeleteOpen(false);
        notify("已删除公司档案并锁定防自动重建");
        onCompanyDeleted(companyId);
      } catch (err) {
        notify(messageFor(err));
      }
    });
  };

  const co = detail?.company;
  const openTodos = useMemo(
    () => (detail?.todos || []).filter((t) => t.status === "open"),
    [detail?.todos],
  );
  const filteredShipments = useMemo(() => {
    const list = detail?.shipments || [];
    if (shopFilter === "all") return list;
    return list.filter((s) => s.shop_id === shopFilter);
  }, [detail?.shipments, shopFilter]);

  const todayIso = beijingTodayIso();
  const lastActiveFunnelStage = useMemo<V2Stage>(() => {
    const hit = (detail?.logs || []).find(
      (lg) =>
        lg.action_type === "stage_change" &&
        lg.stage_after === "暂缓" &&
        (FUNNEL_STAGES as readonly string[]).includes(lg.stage_before),
    );
    return (hit?.stage_before as V2Stage) || "需求沟通";
  }, [detail?.logs]);
  const isPausedStage = co?.stage === "暂缓";
  const currentFunnelIdx = co ? FUNNEL_STAGES.indexOf(co.stage) : -1;
  const pausedAnchorIdx = isPausedStage ? FUNNEL_STAGES.indexOf(lastActiveFunnelStage) : -1;

  return (
    <section className="bento-room-page" aria-label="客户公司档案详情">
      <header className="bento-room-topbar">
        <div className="bento-room-nav-left">
          <button type="button" className="bento-btn ghost sm" onClick={onBack}>
            <ArrowLeft size={14} />
            <span>{backLabel}</span>
          </button>

          {queueIds.length > 1 && queueIndex >= 0 && (
            <div className="bento-stepper" data-chat-drawer-trigger="true" aria-label="队列快速切换">
              <button
                type="button"
                className="bento-btn subtle xs"
                disabled={!prevCompanyId}
                aria-label="上一家"
                onClick={() => prevCompanyId && onNavigateCompany(prevCompanyId)}
              >
                <ChevronLeft size={14} />
                上一家
              </button>
              <span>
                {queueIndex + 1} / {queueIds.length}
              </span>
              <button
                type="button"
                className="bento-btn subtle xs"
                disabled={!nextCompanyId}
                aria-label="下一家"
                onClick={() => nextCompanyId && onNavigateCompany(nextCompanyId)}
              >
                下一家
                <ChevronRight size={14} />
              </button>
            </div>
          )}
        </div>

        <div className="bento-room-actions">
          <button
            type="button"
            className="bento-btn ghost sm"
            onClick={() => setLedgerOpen(true)}
          >
            <BookOpen size={13} />
            <span>记忆账本</span>
          </button>
          <button
            type="button"
            className="bento-btn ghost sm"
            disabled={aiRefreshing}
            onClick={() => void triggerAiRefresh()}
          >
            <RefreshCw size={13} className={aiRefreshing ? "spin" : undefined} />
            <span>AI 刷新记忆</span>
          </button>
          <button
            type="button"
            className="bento-btn ghost sm"
            onClick={() => {
              setMergeDirection("into_target");
              setMergeSourceId("");
              setMergeOpen(true);
            }}
          >
            <GitMerge size={13} />
            <span>合并公司</span>
          </button>
          <button
            type="button"
            className="bento-btn danger sm"
            onClick={() => {
              setDeleteRoleMark(co?.lead_source === "cross_region" ? "keep" : "provider");
              setDeleteOpen(true);
            }}
          >
            <Trash2 size={13} />
            <span>删除</span>
          </button>
          <button
            type="button"
            data-chat-drawer-trigger="true"
            className="bento-btn primary sm"
            onClick={() => onOpenChat(null, co?.company_name)}
          >
            <MessageSquare size={13} />
            <span>聊天原文</span>
          </button>
          {autoSyncControl}
        </div>
      </header>

      {error && (
        <div className="error-banner" role="alert">
          <span>{error}</span>
          <button type="button" className="text-button" onClick={() => setReload((v) => v + 1)}>
            重试
          </button>
        </div>
      )}

      {loading && !co ? (
        <div className="bento-empty-card">
          <RefreshCw size={22} className="spin" />
          <span>正在加载公司档案…</span>
        </div>
      ) : co ? (
        <>
          {/* Compact Single-Strip Company Header with Connected 4-Step Stage Funnel */}
          <div className="crm-company-header">
            <div className="crm-company-header-top">
              <div className="bento-room-title-group">
                <Building2 size={20} />
                {!renaming ? (
                  <>
                    <h1 className="bento-room-title">{co.company_name}</h1>
                    <button
                      type="button"
                      className="bento-icon-btn"
                      aria-label="编辑公司名称"
                      onClick={() => {
                        setNameInput(co.company_name);
                        setRenaming(true);
                      }}
                    >
                      <Pencil size={14} />
                    </button>
                  </>
                ) : (
                  <div className="bento-inline-rename">
                    <input
                      type="text"
                      value={nameInput}
                      onChange={(e) => setNameInput(e.target.value)}
                      aria-label="公司名称输入框"
                      autoFocus
                    />
                    <button
                      type="button"
                      className="bento-btn primary xs"
                      disabled={submitting}
                      onClick={() => {
                        if (nameInput.trim()) {
                          void patchCompany({ company_name: nameInput.trim() }, "已确认公司名称");
                          setRenaming(false);
                        }
                      }}
                    >
                      保存
                    </button>
                    <button
                      type="button"
                      className="bento-btn ghost xs"
                      onClick={() => setRenaming(false)}
                    >
                      取消
                    </button>
                  </div>
                )}

                {co.lead_source === "cross_region" && (
                  <span className="bento-badge cloud-cross-badge">跨区线索</span>
                )}

                {co.ai_suggested_name && (
                  <div className="bento-ai-name-banner">
                    <Sparkles size={13} />
                    <span>
                      AI识别公司名：<strong>{co.ai_suggested_name}</strong>
                    </span>
                    {co.name_evidence_snippet && (
                      <button
                        type="button"
                        className="bento-btn subtle xs"
                        data-chat-drawer-trigger="true"
                        onClick={() =>
                          onOpenChat(
                            {
                              day: co.name_evidence_snippet!.day,
                              messageId: co.name_evidence_snippet!.message_id,
                              seq: ++jumpSeqRef.current,
                            },
                            co.company_name,
                          )
                        }
                      >
                        原文
                      </button>
                    )}
                    <button
                      type="button"
                      className="bento-btn primary xs"
                      disabled={submitting}
                      onClick={() =>
                        void patchCompany(
                          { accept_suggested_name: true },
                          `已采纳公司名「${co.ai_suggested_name}」`,
                        )
                      }
                    >
                      采纳
                    </button>
                    <button
                      type="button"
                      className="bento-icon-btn"
                      aria-label="忽略AI识别公司名"
                      disabled={submitting}
                      onClick={() => void patchCompany({ dismiss_suggested_name: true })}
                    >
                      <X size={12} />
                    </button>
                  </div>
                )}
              </div>

              <div className="crm-stage-pipeline-wrap" role="group" aria-label="公司跟进阶段链路">
                <div className="crm-stage-pipeline">
                  {FUNNEL_STAGES.map((st, idx) => {
                    const isCurrent = co.stage === st;
                    const isPausedAnchor = isPausedStage && pausedAnchorIdx === idx;
                    const isPassed = isPausedStage ? pausedAnchorIdx > idx : currentFunnelIdx > idx;
                    return (
                      <Fragment key={st}>
                        <button
                          type="button"
                          disabled={submitting}
                          aria-pressed={isCurrent}
                          className={`crm-stage-step${isCurrent ? " is-current" : isPausedAnchor ? " is-paused-anchor" : isPassed ? " is-passed" : ""}`}
                          onClick={() => {
                            if (co.stage !== st) {
                              void patchCompany({ stage: st }, `阶段已推进至「${st}」`);
                            }
                          }}
                        >
                          {isPassed ? (
                            <Check size={12} className="crm-stage-check" aria-hidden="true" />
                          ) : (
                            <span className="crm-stage-num" aria-hidden="true">
                              {idx + 1}
                            </span>
                          )}
                          <span>{st}</span>
                        </button>
                        {idx < FUNNEL_STAGES.length - 1 && (
                          <ChevronRight
                            size={13}
                            className={`crm-stage-arrow${isPassed ? " is-passed" : ""}`}
                            aria-hidden="true"
                          />
                        )}
                      </Fragment>
                    );
                  })}
                </div>

                <span className="crm-stage-divider" aria-hidden="true" />

                <button
                  type="button"
                  disabled={submitting}
                  aria-pressed={co.stage === "暂缓"}
                  className={`crm-stage-pause-btn${co.stage === "暂缓" ? " is-active" : ""}`}
                  onClick={() => {
                    const nextSt: V2Stage = co.stage === "暂缓" ? lastActiveFunnelStage : "暂缓";
                    void patchCompany(
                      { stage: nextSt },
                      nextSt === "暂缓" ? "已将该客户置为「暂缓」" : `已恢复跟进（${nextSt}）`,
                    );
                  }}
                >
                  <PauseCircle size={13} />
                  <span>暂缓</span>
                </button>
              </div>
            </div>

            <div className="crm-company-digest">
              <div className="crm-digest-facts">
                {co.primary_contact_name ? (
                  <button
                    type="button"
                    className="crm-fact-chip"
                    title="点击复制主物流沟通人微信号/原名"
                    onClick={() => {
                      const copyVal = co.primary_contact_copy || co.primary_contact_name;
                      void navigator.clipboard?.writeText(copyVal);
                      notify(`已复制「${copyVal}」`);
                    }}
                  >
                    <Star size={12} className="crm-star-icon" />
                    <span>主沟通人：{co.primary_contact_name}</span>
                    {co.contact_count > 1 && <em>+{co.contact_count - 1}</em>}
                    <Copy size={11} />
                  </button>
                ) : (
                  <span className="crm-fact-plain">尚未指定主要沟通人</span>
                )}
                <span className="crm-sep">·</span>
                <span className="crm-fact-plain">{detail?.shops?.length ?? 0} 家店铺</span>
                <span className="crm-sep">·</span>
                <span className="crm-fact-plain">
                  已下 {co.ordered_shipment_count} 批 / 意向 {co.intent_shipment_count} 批
                </span>
              </div>

              <div className="crm-digest-memory-row">
                <div className="crm-digest-memory-stack">
                  {(() => {
                    const cp = co.cargo_profile;
                    const lp = co.latest_cargo_profile;
                    const hasHabitual = Boolean(
                      cp &&
                        (cp.target_markets ||
                          cp.preferred_channels ||
                          cp.cargo_category ||
                          cp.typical_volume),
                    );
                    const hasLatest = Boolean(
                      lp &&
                        (lp.target_market || lp.channel || lp.cargo_summary || lp.quote_summary) &&
                        (lp.is_distinct_from_habitual || !hasHabitual),
                    );
                    if (!hasHabitual && !hasLatest && !(cp && cp.latest_quote_summary)) {
                      return null;
                    }
                    return (
                      <div className="crm-cargo-dual-stack">
                        {hasHabitual && cp && (
                          <div className="crm-cargo-row-main">
                            <span className="crm-cargo-kind-badge is-habitual">常用</span>
                            {cp.target_markets && (
                              <span className="crm-cargo-tag is-market">{cp.target_markets}</span>
                            )}
                            {cp.preferred_channels && (
                              <span className="crm-cargo-tag is-channel">{cp.preferred_channels}</span>
                            )}
                            {(cp.cargo_category || cp.typical_volume) && (
                              <span className="crm-cargo-goods">
                                {[cp.cargo_category, cp.typical_volume].filter(Boolean).join(" · ")}
                              </span>
                            )}
                            {!hasLatest && cp.latest_quote_summary && (
                              <span className="crm-cargo-quote">报价：{cp.latest_quote_summary}</span>
                            )}
                          </div>
                        )}
                        {hasLatest && lp && (
                          <div className="crm-cargo-row-main is-latest-row">
                            <span className="crm-cargo-kind-badge is-latest">最新</span>
                            {lp.target_market && (
                              <span className="crm-cargo-tag is-market">{lp.target_market}</span>
                            )}
                            {lp.channel && (
                              <span className="crm-cargo-tag is-channel">{lp.channel}</span>
                            )}
                            {lp.cargo_summary && (
                              <span className="crm-cargo-goods">{lp.cargo_summary}</span>
                            )}
                            {(lp.quote_summary || cp?.latest_quote_summary) && (
                              <span className="crm-cargo-quote">
                                报价：{lp.quote_summary || cp?.latest_quote_summary}
                              </span>
                            )}
                          </div>
                        )}
                      </div>
                    );
                  })()}
                  {(co.blocker_label || co.blocker_note || co.followup_mode === "price_card_pool" || co.next_review_at) && (
                    <div className="crm-digest-blocker-row">
                      {(co.blocker_label || co.blocker_note) && (
                        <span className={`crm-blocker-pill type-${co.blocker_type || "other"}`}>
                          <AlertCircle size={12} />
                          <span>
                            卡点：
                            {[co.blocker_label, co.blocker_note].filter(Boolean).join(" · ")}
                          </span>
                        </span>
                      )}
                      {co.followup_mode === "price_card_pool" && (
                        <span className="crm-followup-chip is-pool">待价卡更新推进池</span>
                      )}
                      {co.followup_mode === "active" && co.next_review_at && openTodos.length === 0 && (
                        <span className="crm-followup-chip is-scheduled">
                          下次复盘：{co.next_review_at}
                        </span>
                      )}
                    </div>
                  )}
                  {(() => {
                    const hasCargoPills = Boolean(
                      co.cargo_profile &&
                        (co.cargo_profile.target_markets ||
                          co.cargo_profile.preferred_channels ||
                          co.cargo_profile.cargo_category ||
                          co.cargo_profile.typical_volume ||
                          co.cargo_profile.latest_quote_summary),
                    );
                    const highlights = parseRollingMemoryHighlights(
                      co.rolling_memory,
                      hasCargoPills,
                    );
                    if (highlights.length === 0) {
                      return (
                        <div className="crm-digest-memory is-empty">
                          <Sparkles size={13} className="crm-memory-sparkle" />
                          <span>
                            可点击右侧「备货画像」手工维护标准字段与未下单卡点，或点顶栏「AI 刷新记忆」自动提炼
                          </span>
                        </div>
                      );
                    }
                    if (highlights.length === 1 && !highlights[0].tag) {
                      return (
                        <div className="crm-digest-memory">
                          <Sparkles size={13} className="crm-memory-sparkle" />
                          <span>{highlights[0].text}</span>
                        </div>
                      );
                    }
                    return (
                      <div className="crm-digest-memory is-structured">
                        <Sparkles size={13} className="crm-memory-sparkle" />
                        <ul className="crm-memory-list">
                          {highlights.map((item, idx) => (
                            <li key={`${item.tag || "m"}-${idx}`} className="crm-memory-item">
                              {item.tag && <span className="crm-memory-tag">{item.tag}</span>}
                              <span className="crm-memory-text">{item.text}</span>
                            </li>
                          ))}
                        </ul>
                      </div>
                    );
                  })()}
                </div>
                <div className="bento-asset-actions">
                  <button
                    type="button"
                    className="bento-btn ghost xs"
                    aria-label="编辑备货画像"
                    onClick={() => {
                      const cp = co.cargo_profile;
                      setCargoMarketsDraft(cp?.target_markets || "");
                      setCargoChannelsDraft(cp?.preferred_channels || "");
                      setCargoCategoryDraft(cp?.cargo_category || "");
                      setCargoVolumeDraft(cp?.typical_volume || "");
                      setCargoQuoteDraft(cp?.latest_quote_summary || "");
                      setBlockerTypeDraft((co.blocker_type as V2BlockerType) || "");
                      setBlockerNoteDraft(co.blocker_note || "");
                      setCargoModalOpen(true);
                    }}
                  >
                    <Pencil size={12} />
                    <span>备货画像</span>
                  </button>
                  <button
                    type="button"
                    className="bento-btn ghost xs"
                    aria-label="编辑人工备注"
                    onClick={() => {
                      setNoteDraft(co.manual_note || "");
                      setNoteModalOpen(true);
                    }}
                  >
                    <FileText size={12} />
                    <span>{co.manual_note ? `备注：${co.manual_note.slice(0, 22)}` : "添加备注"}</span>
                  </button>
                </div>
              </div>
            </div>
          </div>

          {/* Compact Same-Group Colleague Suggestions Panel with 1-Click Role Triage */}
          {(detail?.merge_suggestions?.length ?? 0) > 0 && (() => {
            const allSugs = detail!.merge_suggestions;
            const collapsedLimit = 2;
            const hasOverflow = allSugs.length > collapsedLimit;
            const shownSugs = hasOverflow && !mergeSugsExpanded ? allSugs.slice(0, collapsedLimit) : allSugs;
            return (
              <div className="crm-merge-banner-panel" role="region" aria-label="同群待确认联系人">
                {allSugs.length > 1 && (
                  <div className="crm-merge-banner-head">
                    <span className="crm-merge-banner-summary">
                      发现 <strong>{allSugs.length}</strong> 位同群待确认联系人（买手/同事/货代可直接一键定性排除）
                    </span>
                    <div className="bento-asset-actions">
                      {hasOverflow && (
                        <button
                          type="button"
                          className="bento-btn ghost xs"
                          onClick={() => setMergeSugsExpanded((v) => !v)}
                        >
                          {mergeSugsExpanded ? "收起" : `展开全部 (${allSugs.length})`}
                        </button>
                      )}
                      <button
                        type="button"
                        className="bento-btn ghost xs"
                        onClick={() => {
                          setCandScope("shared_groups");
                          setCandQuery("");
                          setAddContactOpen(true);
                        }}
                      >
                        同群成员管理
                      </button>
                      <button
                        type="button"
                        className="bento-btn subtle xs"
                        disabled={submitting}
                        onClick={() => void handleDismissAllMergeSugs()}
                      >
                        全部忽略
                      </button>
                    </div>
                  </div>
                )}
                <div className="crm-merge-banner-stack">
                  {shownSugs.map((ms) => (
                    <div key={ms.contact_id} className="bento-merge-hint-card">
                      <span>
                        发现同群对接人 <strong>{ms.display_name}</strong>
                        {ms.shared_group_title ? `（${ms.shared_group_title}）` : ""}
                      </span>
                      <div className="bento-asset-actions">
                        <button
                          type="button"
                          className="bento-btn primary xs"
                          disabled={submitting}
                          onClick={() => void handleResolveMergeSug(ms.contact_id, "accept")}
                        >
                          并入本公司
                        </button>
                        <button
                          type="button"
                          className="bento-btn ghost xs"
                          title="标记为平台买手/运营同事并锁定（自动清理误建单人档案与待办）"
                          disabled={submitting}
                          onClick={() => void handleResolveMergeSug(ms.contact_id, "mark_platform")}
                        >
                          平台
                        </button>
                        <button
                          type="button"
                          className="bento-btn ghost xs"
                          title="标记为物流服务商/货代并锁定（自动清理误建单人档案与待办）"
                          disabled={submitting}
                          onClick={() => void handleResolveMergeSug(ms.contact_id, "mark_provider")}
                        >
                          服务商
                        </button>
                        <button
                          type="button"
                          className="bento-btn ghost xs"
                          title="标记为非业务人员并锁定（自动清理误建单人档案与待办）"
                          disabled={submitting}
                          onClick={() => void handleResolveMergeSug(ms.contact_id, "mark_unknown")}
                        >
                          非业务
                        </button>
                        <button
                          type="button"
                          className="bento-btn subtle xs"
                          disabled={submitting}
                          onClick={() => void handleResolveMergeSug(ms.contact_id, "split")}
                        >
                          独立建档
                        </button>
                        <button
                          type="button"
                          className="bento-icon-btn"
                          aria-label={`忽略同群建议 ${ms.display_name}`}
                          disabled={submitting}
                          onClick={() => void handleResolveMergeSug(ms.contact_id, "dismiss")}
                        >
                          <X size={12} />
                        </button>
                      </div>
                    </div>
                  ))}
                </div>
              </div>
            );
          })()}

          {/* Unified Clean Detail Surface with 2 Focused Section Tabs */}
          <div className="crm-detail-surface">
            <div className="crm-detail-tabs" role="tablist" aria-label="公司档案详情分区">
              <button
                type="button"
                role="tab"
                aria-selected={activeTab === "shipments_todos"}
                className={`crm-detail-tab has-motion${activeTab === "shipments_todos" ? " is-active" : ""}`}
                onClick={() => { setActiveTab("shipments_todos"); onCloseChat?.(); }}
              >
                <Package size={15} />
                <span>备货与待办</span>
                <em className="bento-count-pill">
                  {(detail?.shipments?.length ?? 0) + openTodos.length}
                </em>
                {activeTab === "shipments_todos" && (
                  <motion.span
                    className="crm-detail-tab-indicator"
                    layoutId="company-detail-tab-indicator"
                    transition={{ type: "spring", stiffness: 460, damping: 36 }}
                  />
                )}
              </button>
              <button
                type="button"
                role="tab"
                aria-selected={activeTab === "shops_contacts"}
                className={`crm-detail-tab has-motion${activeTab === "shops_contacts" ? " is-active" : ""}`}
                onClick={() => { setActiveTab("shops_contacts"); onCloseChat?.(); }}
              >
                <Store size={15} />
                <span>店铺与沟通人</span>
                <em className="bento-count-pill">
                  {(detail?.shops?.length ?? 0) + (detail?.contacts?.length ?? 0)}
                </em>
                {activeTab === "shops_contacts" && (
                  <motion.span
                    className="crm-detail-tab-indicator"
                    layoutId="company-detail-tab-indicator"
                    transition={{ type: "spring", stiffness: 460, damping: 36 }}
                  />
                )}
              </button>
            </div>

            {activeTab === "shipments_todos" ? (
              <div key="shipments_todos" className="crm-detail-body crm-tab-panel-enter">
                {/* Scheme-A Decoupled 2-Column Split: Left = Open Todos, Right = Vertical Follow-up Timeline */}
                <div className="crm-followup-split">
                  <section className="crm-followup-pane" aria-label="当前跟进待办">
                    <header className="crm-section-bar">
                      <div className="crm-section-title">
                        <ListTodo size={16} />
                        <h2>跟进待办</h2>
                        <span className="bento-count-pill">{openTodos.length}</span>
                      </div>
                      <button
                        type="button"
                        className="bento-btn ghost sm"
                        onClick={openCreateTodoModal}
                      >
                        <Plus size={14} />
                        <span>新建待办</span>
                      </button>
                    </header>

                    {openTodos.length === 0 ? (
                      <div className="crm-pane-empty">
                        <span>当前无待执行事项</span>
                        <small>AI 将随新微信对话自动提炼推荐动作，也可点右上角手工新建。</small>
                      </div>
                    ) : (
                      <div className="crm-todo-stack">
                        {openTodos.map((td) => {
                          const isOverdue = Boolean(td.due_date && td.due_date <= todayIso);
                          return (
                            <article key={td.todo_id} className="crm-todo-card">
                              <div className="crm-todo-card-meta">
                                <span className={`bento-badge ${td.source === "ai" ? "amber" : "muted"}`}>
                                  {td.source === "ai" ? "AI推荐" : "人工"} ·{" "}
                                  {TODO_KIND_LABELS[td.kind] || "待办"}
                                </span>
                                {td.due_date && (
                                  <span
                                    className={`crm-todo-due${isOverdue ? " is-due" : ""}`}
                                    title="计划跟进日期"
                                  >
                                    <Clock size={11} />
                                    {td.due_date}
                                  </span>
                                )}
                                {td.contact_name && (
                                  <span className="crm-todo-contact">对接：{td.contact_name}</span>
                                )}
                              </div>

                              <strong className="crm-todo-card-title">{td.title}</strong>

                              {(td.reason || td.evidence_snippet?.text) && (
                                <div className="crm-todo-reason">
                                  {td.reason && <span>依据：{td.reason}</span>}
                                  {td.evidence_snippet?.text && (
                                    <q>
                                      {td.evidence_snippet.sender_name}：{td.evidence_snippet.text}
                                    </q>
                                  )}
                                </div>
                              )}

                              <div className="crm-todo-card-actions">
                                <div className="bento-asset-actions">
                                  <button
                                    type="button"
                                    className="bento-btn solid-ok xs"
                                    disabled={submitting}
                                    onClick={() =>
                                      void handleTodoStatus(td.todo_id, { status: "done" }, "已完成待办")
                                    }
                                  >
                                    <Check size={12} /> 完成
                                  </button>
                                  <button
                                    type="button"
                                    className="bento-btn ghost xs"
                                    aria-label={`完成并记流水 ${td.title}`}
                                    disabled={submitting}
                                    onClick={() => {
                                      setCompletingTodo(td);
                                      setCompletionNoteDraft("");
                                    }}
                                  >
                                    记结果
                                  </button>
                                  {td.evidence_snippet && (
                                    <button
                                      type="button"
                                      className="bento-btn subtle xs"
                                      data-chat-drawer-trigger="true"
                                      onClick={() =>
                                        onOpenChat(
                                          {
                                            day: td.evidence_snippet!.day,
                                            messageId: td.evidence_snippet!.message_id,
                                            seq: ++jumpSeqRef.current,
                                          },
                                          co.company_name,
                                        )
                                      }
                                    >
                                      原文
                                    </button>
                                  )}
                                </div>

                                <div className="bento-asset-actions">
                                  <button
                                    type="button"
                                    className="bento-btn ghost xs"
                                    disabled={submitting}
                                    onClick={() =>
                                      void handleTodoStatus(
                                        td.todo_id,
                                        { due_date: addDaysIso(todayIso, 1) },
                                        "已推迟至明天",
                                      )
                                    }
                                  >
                                    明天
                                  </button>
                                  <button
                                    type="button"
                                    className="bento-btn ghost xs"
                                    disabled={submitting}
                                    onClick={() =>
                                      void handleTodoStatus(
                                        td.todo_id,
                                        { due_date: addDaysIso(todayIso, 7) },
                                        "已推迟至下周",
                                      )
                                    }
                                  >
                                    下周
                                  </button>
                                  <button
                                    type="button"
                                    className="bento-btn subtle xs"
                                    disabled={submitting}
                                    onClick={() =>
                                      void handleTodoStatus(
                                        td.todo_id,
                                        { status: "dismissed" },
                                        "已忽略待办",
                                      )
                                    }
                                  >
                                    忽略
                                  </button>
                                </div>
                              </div>
                            </article>
                          );
                        })}
                      </div>
                    )}
                  </section>

                  <section
                    className="crm-followup-pane is-timeline-pane"
                    aria-label="历史跟进流水"
                  >
                    <header className="crm-section-bar">
                      <div className="crm-section-title">
                        <History size={16} />
                        <h2>历史跟进流水</h2>
                        <span className="bento-count-pill">{detail?.logs?.length ?? 0}</span>
                      </div>
                      <button
                        type="button"
                        className="bento-btn ghost sm"
                        onClick={() => {
                          setNewLogNote("");
                          setLogModalOpen(true);
                        }}
                      >
                        <Plus size={14} />
                        <span>记流水</span>
                      </button>
                    </header>

                    {(detail?.logs?.length ?? 0) === 0 ? (
                      <div className="crm-pane-empty">
                        <span>暂无历史跟进记录</span>
                        <small>完成待办或点右上角「+ 记流水」后将按时间轴沉淀于此。</small>
                      </div>
                    ) : (
                      <ol className="crm-timeline-list">
                        {detail!.logs.slice(0, 15).map((lg) => {
                          const isStage = lg.action_type === "stage_change";
                          return (
                            <li
                              key={lg.id}
                              className={`crm-timeline-item${isStage ? " is-stage" : ""}`}
                            >
                              <span className="crm-timeline-dot" aria-hidden="true" />
                              <div className="crm-timeline-content">
                                <div className="crm-timeline-head">
                                  <time>{formatBeijingShortTime(lg.created_at)}</time>
                                  <span className="crm-timeline-tag">
                                    {LOG_ACTION_LABELS[lg.action_type] || "记录"}
                                  </span>
                                </div>
                                <p className="crm-timeline-note">
                                  {isStage
                                    ? `阶段流转：${lg.stage_before} → ${lg.stage_after}${lg.note ? `（${lg.note}）` : ""}`
                                    : lg.note}
                                </p>
                              </div>
                            </li>
                          );
                        })}
                      </ol>
                    )}
                  </section>
                </div>

                {/* Section 2: Full-Width Shipments Ledger Table */}
                <section className="crm-detail-section is-divided" aria-label="公司备货记录">
                  <header className="crm-section-bar">
                    <div className="crm-section-title">
                      <Package size={16} />
                      <h2>备货记录</h2>
                      <span className="bento-count-pill">{detail?.shipments?.length ?? 0}</span>
                    </div>
                    <div className="bento-stage-pills">
                      <button
                        type="button"
                        className={`bento-filter-pill${shopFilter === "all" ? " is-active" : ""}`}
                        onClick={() => setShopFilter("all")}
                      >
                        全部
                      </button>
                      {(detail?.shops || []).map((sp) => (
                        <button
                          key={sp.shop_id}
                          type="button"
                          className={`bento-filter-pill${shopFilter === sp.shop_id ? " is-active" : ""}`}
                          onClick={() => setShopFilter(sp.shop_id)}
                        >
                          {sp.shop_name || sp.shop_id}
                        </button>
                      ))}
                      <button
                        type="button"
                        className="bento-btn primary sm"
                        onClick={openCreateShipmentModal}
                      >
                        <Plus size={14} />
                        <span>新增备货</span>
                      </button>
                    </div>
                  </header>

                  {filteredShipments.length === 0 ? (
                    <div className="bento-asset-sub">暂无备货记录，AI 将从聊天中自动提炼意向与 EU-FH 发货单。</div>
                  ) : (
                    <div className="bento-table-wrap">
                      <table className="crm-archive-table is-subtable">
                        <thead>
                          <tr>
                            <th>日期</th>
                            <th>状态</th>
                            <th>服务商</th>
                            <th>店铺</th>
                            <th>货量与品名</th>
                            <th>渠道 / 目的仓</th>
                            <th>单号 / 报价备注</th>
                            <th>操作</th>
                          </tr>
                        </thead>
                        <tbody>
                          {filteredShipments.map((sh) => {
                            const isEditing = editingShId === sh.shipment_id;
                            return (
                              <tr key={sh.shipment_id}>
                                <td>{sh.event_date}</td>
                                <td>
                                  <span
                                    className={`bento-badge ${
                                      sh.status === "ordered"
                                        ? "green"
                                        : sh.status === "intent"
                                          ? "amber"
                                          : "muted"
                                    }`}
                                  >
                                    {SHIPMENT_STATUS_LABELS[sh.status] || sh.status}
                                  </span>
                                </td>
                                <td>{sh.provider_name || "—"}</td>
                                <td>{sh.shop_id || "—"}</td>
                                <td>{sh.cargo_summary || "—"}</td>
                                <td>
                                  {[sh.channel, sh.target_warehouse].filter(Boolean).join(" · ") || "—"}
                                </td>
                                <td>
                                  {isEditing ? (
                                    <div className="bento-quick-form">
                                      <div className="bento-stage-pills">
                                        {(["intent", "ordered", "external", "cancelled"] as V2ShipmentStatus[]).map(
                                          (st) => (
                                            <button
                                              key={st}
                                              type="button"
                                              className={`bento-filter-pill${editStatus === st ? " is-active" : ""}`}
                                              onClick={() => setEditStatus(st)}
                                            >
                                              {SHIPMENT_STATUS_LABELS[st]}
                                            </button>
                                          ),
                                        )}
                                      </div>
                                      <input
                                        type="text"
                                        value={editProvider}
                                        onChange={(e) => setEditProvider(e.target.value)}
                                        placeholder="服务商"
                                      />
                                      <input
                                        type="text"
                                        value={editOrderNo}
                                        onChange={(e) => setEditOrderNo(e.target.value)}
                                        placeholder="EU-FH单号"
                                      />
                                      <input
                                        type="text"
                                        value={editQuote}
                                        onChange={(e) => setEditQuote(e.target.value)}
                                        placeholder="报价备注"
                                      />
                                      <button
                                        type="button"
                                        className="bento-btn primary xs"
                                        disabled={submitting}
                                        onClick={() => void handleSaveEditShipment(sh)}
                                      >
                                        保存
                                      </button>
                                    </div>
                                  ) : (
                                    [sh.order_no, sh.quote_note].filter(Boolean).join(" · ") || "—"
                                  )}
                                </td>
                                <td>
                                  <div className="bento-asset-actions">
                                    {(Boolean(sh.evidence_snippet) || sh.evidence_msg_ids.length > 0) && (
                                      <button
                                        type="button"
                                        className="bento-btn subtle xs"
                                        data-chat-drawer-trigger="true"
                                        onClick={() =>
                                          onOpenChat(
                                            {
                                              day: sh.evidence_snippet?.day || sh.event_date,
                                              messageId:
                                                sh.evidence_snippet?.message_id || sh.evidence_msg_ids[0],
                                              seq: ++jumpSeqRef.current,
                                            },
                                            co.company_name,
                                          )
                                        }
                                      >
                                        原文
                                      </button>
                                    )}
                                    <button
                                      type="button"
                                      className="bento-btn ghost xs"
                                      onClick={() => {
                                        setEditingShId(isEditing ? null : sh.shipment_id);
                                        setEditProvider(sh.provider_name || "");
                                        setEditOrderNo(sh.order_no);
                                        setEditStatus(sh.status);
                                        setEditQuote(sh.quote_note);
                                      }}
                                    >
                                      {isEditing ? "取消" : "核单/改"}
                                    </button>
                                    <button
                                      type="button"
                                      className="bento-icon-btn"
                                      aria-label={`删除备货 ${sh.shipment_id}`}
                                      disabled={submitting}
                                      onClick={() => void handleDeleteShipment(sh.shipment_id)}
                                    >
                                      <Trash2 size={13} />
                                    </button>
                                  </div>
                                </td>
                              </tr>
                            );
                          })}
                        </tbody>
                      </table>
                    </div>
                  )}
                </section>
              </div>
            ) : (
              <div key="shops_contacts" className="crm-detail-body crm-tab-panel-enter">
                {/* Tab 2 Section 1: Linked Shops Table */}
                <section className="crm-detail-section" aria-label="名下店铺管理">
                  <header className="crm-section-bar">
                    <div className="crm-section-title">
                      <Store size={16} />
                      <h2>名下店铺</h2>
                      <span className="bento-count-pill">{detail?.shops?.length ?? 0}</span>
                    </div>
                    <button
                      type="button"
                      className="bento-btn primary sm"
                      onClick={openCreateShopModal}
                    >
                      <Plus size={14} />
                      <span>添加店铺</span>
                    </button>
                  </header>

                  {(detail?.shops?.length ?? 0) === 0 ? (
                    <div className="bento-asset-sub">暂未登记平台店铺，点击右上角「添加店铺」录入。</div>
                  ) : (
                    <div className="bento-table-wrap">
                      <table className="crm-archive-table is-subtable">
                        <thead>
                          <tr>
                            <th>店铺ID</th>
                            <th>店铺名称</th>
                            <th>店铺主体ID</th>
                            <th>常走渠道 / 目的仓备注</th>
                            <th>操作</th>
                          </tr>
                        </thead>
                        <tbody>
                          {detail!.shops.map((sp) => (
                            <tr key={sp.shop_id}>
                              <td>
                                <strong>{sp.shop_id}</strong>
                              </td>
                              <td>{sp.shop_name || "—"}</td>
                              <td>{sp.merchant_entity_id || "—"}</td>
                              <td>{sp.route_note || "—"}</td>
                              <td>
                                <div className="bento-asset-actions">
                                  <button
                                    type="button"
                                    className="bento-icon-btn"
                                    aria-label={`编辑店铺 ${sp.shop_id}`}
                                    onClick={() => {
                                      setEditingShopId(sp.shop_id);
                                      setShopIdInput(sp.shop_id);
                                      setShopNameInput(sp.shop_name || "");
                                      setShopEntityInput(sp.merchant_entity_id || "");
                                      setShopRouteInput(sp.route_note || "");
                                      setShopModalOpen(true);
                                    }}
                                  >
                                    <Pencil size={13} />
                                  </button>
                                  <button
                                    type="button"
                                    className="bento-icon-btn"
                                    aria-label={`删除店铺 ${sp.shop_id}`}
                                    disabled={submitting}
                                    onClick={() => void handleDeleteShop(sp.shop_id)}
                                  >
                                    <Trash2 size={13} />
                                  </button>
                                </div>
                              </td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  )}
                </section>

                {/* Tab 2 Section 2: WeChat Contacts Table */}
                <section className="crm-detail-section is-divided" aria-label="微信沟通人管理">
                  <header className="crm-section-bar">
                    <div className="crm-section-title">
                      <Users size={16} />
                      <h2>微信沟通人</h2>
                      <span className="bento-count-pill">{detail?.contacts?.length ?? 0}</span>
                    </div>
                    <div className="bento-asset-actions">
                      <button
                        type="button"
                        className="bento-btn ghost sm"
                        onClick={() => {
                          setCandScope("shared_groups");
                          setCandQuery("");
                          setAddContactOpen(true);
                        }}
                      >
                        <Users size={14} />
                        <span>同群身份核对</span>
                      </button>
                      <button
                        type="button"
                        className="bento-btn ghost sm"
                        onClick={() => {
                          setCandScope("candidates");
                          setAddContactOpen(true);
                        }}
                      >
                        <UserPlus size={14} />
                        <span>关联微信</span>
                      </button>
                    </div>
                  </header>

                  {(detail?.contacts?.length ?? 0) === 0 ? (
                    <div className="bento-asset-sub">尚未绑定微信沟通人，点击右上角「关联微信」搜索绑定。</div>
                  ) : (
                    <div className="bento-table-wrap">
                      <table className="crm-archive-table is-subtable">
                        <thead>
                          <tr>
                            <th>沟通人名称</th>
                            <th>微信原名</th>
                            <th>角色标识</th>
                            <th>操作</th>
                          </tr>
                        </thead>
                        <tbody>
                          {detail!.contacts.map((ct) => (
                            <tr key={ct.contact_id}>
                              <td>
                                <strong>{ct.display_name}</strong>
                              </td>
                              <td className="crm-muted">{ct.copy_name}</td>
                              <td>
                                {ct.is_primary ? (
                                  <span className="bento-badge green">
                                    <Star size={11} /> 主物流沟通人
                                  </span>
                                ) : (
                                  <span className="bento-badge muted">同公司联系人</span>
                                )}
                              </td>
                              <td>
                                <div className="bento-asset-actions">
                                  <button
                                    type="button"
                                    className="bento-btn ghost xs"
                                    title="为特殊表情/频繁改名的微信联系人设置固定 CRM 备注名"
                                    aria-label={`编辑沟通人备注 ${ct.display_name}`}
                                    onClick={() => {
                                      setEditingContactRemark({
                                        contact_id: ct.contact_id,
                                        display_name: ct.display_name,
                                        copy_name: ct.copy_name,
                                      });
                                      setContactRemarkDraft(
                                        ct.display_name !== ct.copy_name ? ct.display_name : "",
                                      );
                                    }}
                                  >
                                    <Pencil size={12} />
                                    <span>备注</span>
                                  </button>
                                  <button
                                    type="button"
                                    className="bento-icon-btn"
                                    title="复制微信号/备注"
                                    aria-label={`复制 ${ct.display_name}`}
                                    onClick={() => {
                                      void navigator.clipboard?.writeText(ct.copy_name);
                                      notify(`已复制「${ct.copy_name}」`);
                                    }}
                                  >
                                    <Copy size={13} />
                                  </button>
                                  {!ct.is_primary && (
                                    <button
                                      type="button"
                                      className="bento-btn ghost xs"
                                      aria-label={`设为主沟通人 ${ct.display_name}`}
                                      disabled={submitting}
                                      onClick={() =>
                                        void patchCompany(
                                          { primary_contact_id: ct.contact_id },
                                          `已将「${ct.display_name}」设为主要物流沟通人`,
                                        )
                                      }
                                    >
                                      设为主沟通人
                                    </button>
                                  )}
                                  <button
                                    type="button"
                                    className="bento-btn subtle xs"
                                    title="误绑了买手或平台同事？一键移出并锁定为平台同事（不生成独立商家卡）"
                                    disabled={submitting}
                                    onClick={() =>
                                      void handleMarkContactNonMerchantRole(ct.contact_id, "platform", {
                                        fromBoundTable: true,
                                      })
                                    }
                                  >
                                    改标平台
                                  </button>
                                  <button
                                    type="button"
                                    className="bento-btn subtle xs"
                                    title="误绑了物流货代？一键移出并锁定为服务商（不生成独立商家卡）"
                                    disabled={submitting}
                                    onClick={() =>
                                      void handleMarkContactNonMerchantRole(ct.contact_id, "provider", {
                                        fromBoundTable: true,
                                      })
                                    }
                                  >
                                    改标服务商
                                  </button>
                                  <button
                                    type="button"
                                    className="bento-btn subtle xs"
                                    disabled={submitting}
                                    onClick={() => void handleUnbindContact(ct.contact_id)}
                                  >
                                    解绑
                                  </button>
                                </div>
                              </td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  )}
                </section>
              </div>
            )}
          </div>
        </>
      ) : null}

      {/* Modal: Create Manual Todo */}
      {todoModalOpen && co && (
        <div
          className="bento-modal-backdrop"
          onMouseDown={(e) => {
            if (e.target === e.currentTarget) setTodoModalOpen(false);
          }}
        >
          <div
            className="bento-modal-card"
            role="dialog"
            aria-modal="true"
            aria-label="新建跟进待办"
          >
            <header className="bento-modal-head">
              <h3>新建跟进待办 · {co.company_name}</h3>
              <button
                type="button"
                className="bento-icon-btn"
                aria-label="关闭新建待办弹窗"
                onClick={() => setTodoModalOpen(false)}
              >
                <X size={16} />
              </button>
            </header>
            <div className="bento-modal-body">
              <label className="bento-field">
                <span>待办动作标题</span>
                <input
                  type="text"
                  value={newTodoTitle}
                  onChange={(e) => setNewTodoTitle(e.target.value)}
                  placeholder="例如：周五核对箱单确认德国卡航锁舱"
                  autoFocus
                />
              </label>
              <label className="bento-field">
                <span>背景或备注说明（选填）</span>
                <input
                  type="text"
                  value={newTodoReason}
                  onChange={(e) => setNewTodoReason(e.target.value)}
                  placeholder="例如：客户等仓库清点完箱数后确认"
                />
              </label>
              <label className="bento-field">
                <span>计划跟进日期（选填）</span>
                <input
                  type="date"
                  value={newTodoDue}
                  onChange={(e) => setNewTodoDue(e.target.value)}
                />
              </label>
            </div>
            <footer className="bento-modal-foot">
              <button type="button" className="bento-btn ghost" onClick={() => setTodoModalOpen(false)}>
                取消
              </button>
              <button
                type="button"
                className="bento-btn primary"
                disabled={!newTodoTitle.trim() || submitting}
                onClick={() => void handleAddTodo()}
              >
                保存待办
              </button>
            </footer>
          </div>
        </div>
      )}

      {/* Modal: Complete Todo & Write Follow-up Timeline Log */}
      {completingTodo && co && (
        <div
          className="bento-modal-backdrop"
          onMouseDown={(e) => {
            if (e.target === e.currentTarget) setCompletingTodo(null);
          }}
        >
          <div
            className="bento-modal-card"
            role="dialog"
            aria-modal="true"
            aria-label="完成待办并记流水"
          >
            <header className="bento-modal-head">
              <h3>完成待办并沉淀流水</h3>
              <button
                type="button"
                className="bento-icon-btn"
                aria-label="关闭完成待办弹窗"
                onClick={() => setCompletingTodo(null)}
              >
                <X size={16} />
              </button>
            </header>
            <div className="bento-modal-body">
              <div className="bento-asset-sub">待办事项：{completingTodo.title}</div>
              <label className="bento-field">
                <span>跟进结果（保存后自动记入右侧历史跟进流水）</span>
                <textarea
                  rows={3}
                  value={completionNoteDraft}
                  onChange={(e) => setCompletionNoteDraft(e.target.value)}
                  placeholder="选填：补充一句沟通结果，如已锁定周五义乌仓海运…"
                  autoFocus
                />
              </label>
            </div>
            <footer className="bento-modal-foot">
              <button type="button" className="bento-btn ghost" onClick={() => setCompletingTodo(null)}>
                取消
              </button>
              <button
                type="button"
                className="bento-btn primary"
                disabled={submitting}
                onClick={() =>
                  void handleTodoStatus(
                    completingTodo.todo_id,
                    { status: "done", completion_note: completionNoteDraft.trim() },
                    "已完成待办并记入跟进流水",
                  )
                }
              >
                确认完成
              </button>
            </footer>
          </div>
        </div>
      )}

      {/* Modal: Record Follow-up Timeline Log */}
      {logModalOpen && co && (
        <div
          className="bento-modal-backdrop"
          onMouseDown={(e) => {
            if (e.target === e.currentTarget) setLogModalOpen(false);
          }}
        >
          <div
            className="bento-modal-card"
            role="dialog"
            aria-modal="true"
            aria-label="记录跟进流水"
          >
            <header className="bento-modal-head">
              <h3>记录跟进流水 · {co.company_name}</h3>
              <button
                type="button"
                className="bento-icon-btn"
                aria-label="关闭记流水弹窗"
                onClick={() => setLogModalOpen(false)}
              >
                <X size={16} />
              </button>
            </header>
            <div className="bento-modal-body">
              <label className="bento-field">
                <span>本次跟进结论与后续安排</span>
                <textarea
                  rows={3}
                  value={newLogNote}
                  onChange={(e) => setNewLogNote(e.target.value)}
                  placeholder="记录本次沟通结论（如：已电话沟通下周出货节奏与目标价）…"
                  autoFocus
                />
              </label>
            </div>
            <footer className="bento-modal-foot">
              <button type="button" className="bento-btn ghost" onClick={() => setLogModalOpen(false)}>
                取消
              </button>
              <button
                type="button"
                className="bento-btn primary"
                disabled={!newLogNote.trim() || submitting}
                onClick={() => void handleAddLog()}
              >
                保存流水
              </button>
            </footer>
          </div>
        </div>
      )}

      {/* Modal: Manual Long-term Note */}
      {noteModalOpen && co && (
        <div
          className="bento-modal-backdrop"
          onMouseDown={(e) => {
            if (e.target === e.currentTarget) setNoteModalOpen(false);
          }}
        >
          <div
            className="bento-modal-card"
            role="dialog"
            aria-modal="true"
            aria-label="编辑人工备注"
          >
            <header className="bento-modal-head">
              <h3>人工长期备注 · {co.company_name}</h3>
              <button
                type="button"
                className="bento-icon-btn"
                aria-label="关闭备注弹窗"
                onClick={() => setNoteModalOpen(false)}
              >
                <X size={16} />
              </button>
            </header>
            <div className="bento-modal-body">
              <label className="bento-field">
                <span>记录结算偏好、关键决策人习惯、特殊注意事项</span>
                <textarea
                  rows={4}
                  value={noteDraft}
                  onChange={(e) => setNoteDraft(e.target.value)}
                  placeholder="输入人工长期备注…"
                  autoFocus
                />
              </label>
            </div>
            <footer className="bento-modal-foot">
              <button type="button" className="bento-btn ghost" onClick={() => setNoteModalOpen(false)}>
                取消
              </button>
              <button
                type="button"
                className="bento-btn primary"
                disabled={submitting}
                onClick={() => {
                  setNoteModalOpen(false);
                  void patchCompany({ manual_note: noteDraft }, "已保存公司备注");
                }}
              >
                保存备注
              </button>
            </footer>
          </div>
        </div>
      )}

      {/* Modal: Create Shipment */}
      {shipmentModalOpen && co && (
        <div
          className="bento-modal-backdrop"
          onMouseDown={(e) => {
            if (e.target === e.currentTarget) setShipmentModalOpen(false);
          }}
        >
          <div
            className="bento-modal-card"
            role="dialog"
            aria-modal="true"
            aria-label="新增备货记录"
          >
            <header className="bento-modal-head">
              <h3>新增备货记录 · {co.company_name}</h3>
              <button
                type="button"
                className="bento-icon-btn"
                aria-label="关闭新增备货弹窗"
                onClick={() => setShipmentModalOpen(false)}
              >
                <X size={16} />
              </button>
            </header>
            <div className="bento-modal-body">
              <label className="bento-field">
                <span>货量与品名摘要</span>
                <input
                  type="text"
                  value={shCargo}
                  onChange={(e) => setShCargo(e.target.value)}
                  placeholder="货量与品名摘要 (如 20箱灯具 420KG)"
                  autoFocus
                />
              </label>
              <label className="bento-field">
                <span>服务商（选填）</span>
                <input
                  type="text"
                  value={shProvider}
                  onChange={(e) => setShProvider(e.target.value)}
                  placeholder="服务商 (如 云途货运 / 九方通逊)"
                />
              </label>
              <div className="bento-field" role="group" aria-label="头程渠道">
                <span>头程渠道</span>
                <div className="bento-stage-pills">
                  {((co.region === "us" ? ["美森", "以星", "普船", "海卡", "空派"] : ["海运", "班列", "卡航", "空派"]) as V2ShipmentChannel[]).map((ch) => (
                    <button
                      key={ch}
                      type="button"
                      className={`bento-filter-pill${shChannel === ch ? " is-active" : ""}`}
                      onClick={() => setShChannel(ch)}
                    >
                      {ch}
                    </button>
                  ))}
                </div>
              </div>
              {(detail?.shops?.length ?? 0) > 0 && (
                <div className="bento-field" role="group" aria-label="归属店铺">
                  <span>归属店铺</span>
                  <div className="bento-stage-pills">
                    <button
                      type="button"
                      className={`bento-filter-pill${shShopId === "" ? " is-active" : ""}`}
                      onClick={() => setShShopId("")}
                    >
                      不限店铺
                    </button>
                    {detail!.shops.map((s) => (
                      <button
                        key={s.shop_id}
                        type="button"
                        className={`bento-filter-pill${shShopId === s.shop_id ? " is-active" : ""}`}
                        onClick={() => setShShopId(s.shop_id)}
                      >
                        {s.shop_name || s.shop_id}
                      </button>
                    ))}
                  </div>
                </div>
              )}
              <label className="bento-field">
                <span>{co.region === "us" ? "FH 美区平台单号" : "EU-FH 平台单号"}（选填，填写自动归为已下单）</span>
                <input
                  type="text"
                  value={shOrderNo}
                  onChange={(e) => setShOrderNo(e.target.value)}
                  placeholder={co.region === "us" ? "FH单号 (选填)" : "EU-FH单号 (选填)"}
                />
              </label>
              <div className="bento-field" role="group" aria-label="目的仓与报价备注">
                <span>目的仓与报价备注</span>
                <div className="bento-quick-form">
                  <input
                    type="text"
                    className="grow"
                    value={shWarehouse}
                    onChange={(e) => setShWarehouse(e.target.value)}
                    placeholder="目的仓 (如 德国DTM2)"
                  />
                  <input
                    type="text"
                    className="grow"
                    value={shQuote}
                    onChange={(e) => setShQuote(e.target.value)}
                    placeholder="报价/备注"
                  />
                </div>
              </div>
            </div>
            <footer className="bento-modal-foot">
              <button type="button" className="bento-btn ghost" onClick={() => setShipmentModalOpen(false)}>
                取消
              </button>
              <button
                type="button"
                className="bento-btn primary"
                disabled={(!shCargo.trim() && !shOrderNo.trim()) || submitting}
                onClick={() => void handleAddShipment()}
              >
                保存备货
              </button>
            </footer>
          </div>
        </div>
      )}

      {/* Modal: Create / Edit Shop */}
      {shopModalOpen && co && (
        <div
          className="bento-modal-backdrop"
          onMouseDown={(e) => {
            if (e.target === e.currentTarget) setShopModalOpen(false);
          }}
        >
          <div
            className="bento-modal-card"
            role="dialog"
            aria-modal="true"
            aria-label={editingShopId ? `编辑店铺 ${editingShopId}` : "添加名下店铺"}
          >
            <header className="bento-modal-head">
              <h3>{editingShopId ? `编辑店铺 ${editingShopId}` : "添加名下店铺"}</h3>
              <button
                type="button"
                className="bento-icon-btn"
                aria-label="关闭店铺弹窗"
                onClick={() => setShopModalOpen(false)}
              >
                <X size={16} />
              </button>
            </header>
            <div className="bento-modal-body">
              <label className="bento-field">
                <span>平台店铺 ID</span>
                <input
                  type="text"
                  value={shopIdInput}
                  disabled={Boolean(editingShopId)}
                  onChange={(e) => setShopIdInput(e.target.value)}
                  placeholder="店铺ID (必填)"
                  autoFocus={!editingShopId}
                />
              </label>
              <label className="bento-field">
                <span>店铺名称</span>
                <input
                  type="text"
                  value={shopNameInput}
                  onChange={(e) => setShopNameInput(e.target.value)}
                  placeholder="店铺名称"
                  autoFocus={Boolean(editingShopId)}
                />
              </label>
              <label className="bento-field">
                <span>店铺主体 ID（选填）</span>
                <input
                  type="text"
                  value={shopEntityInput}
                  onChange={(e) => setShopEntityInput(e.target.value)}
                  placeholder="店铺主体ID (选填)"
                />
              </label>
              <label className="bento-field">
                <span>常走渠道 / 目的仓备注（选填）</span>
                <input
                  type="text"
                  value={shopRouteInput}
                  onChange={(e) => setShopRouteInput(e.target.value)}
                  placeholder="常走渠道/目的仓备注 (选填)"
                />
              </label>
            </div>
            <footer className="bento-modal-foot">
              <button type="button" className="bento-btn ghost" onClick={() => setShopModalOpen(false)}>
                取消
              </button>
              <button
                type="button"
                className="bento-btn primary"
                disabled={!(editingShopId || shopIdInput).trim() || submitting}
                onClick={() => void handleSaveShop()}
              >
                保存店铺
              </button>
            </footer>
          </div>
        </div>
      )}

      {/* Modal: Bind WeChat Contact */}
      {addContactOpen && co && (
        <div
          className="bento-modal-backdrop"
          onMouseDown={(e) => {
            if (e.target === e.currentTarget) setAddContactOpen(false);
          }}
        >
          <div
            className="bento-modal-card"
            role="dialog"
            aria-modal="true"
            aria-label="关联微信沟通人"
          >
            <header className="bento-modal-head">
              <h3>关联微信沟通人 · {co.company_name}</h3>
              <button
                type="button"
                className="bento-icon-btn"
                aria-label="关闭关联微信弹窗"
                onClick={() => setAddContactOpen(false)}
              >
                <X size={16} />
              </button>
            </header>
            <div className="bento-modal-body">
              <div className="bento-stage-pills" role="group" aria-label="联系人筛选范围">
                <button
                  type="button"
                  className={`bento-filter-pill${candScope === "candidates" ? " is-active" : ""}`}
                  onClick={() => setCandScope("candidates")}
                >
                  全部可关联
                </button>
                <button
                  type="button"
                  className={`bento-filter-pill${candScope === "shared_groups" ? " is-active" : ""}`}
                  onClick={() => setCandScope("shared_groups")}
                >
                  同群成员身份管理
                </button>
              </div>
              <input
                type="search"
                className="crm-modal-search"
                value={candQuery}
                onChange={(e) => setCandQuery(e.target.value)}
                placeholder="搜索昵称、备注、群名片、曾用名或所在群名…"
                autoFocus
              />
              <div className="crm-candidate-scroll">
                {candidates.length === 0 ? (
                  <div className="bento-asset-sub">
                    {candScope === "shared_groups"
                      ? "当前公司沟通人暂无共享微信群其他成员，可切换到「全部可关联」按姓名搜索。"
                      : "未找到匹配的未关联联系人（可输入对方所在对接群名称或群名片查找表情昵称联系人）。"}
                  </div>
                ) : (
                  candidates.slice(0, candScope === "shared_groups" ? 50 : 20).map((cand) => {
                    const roleBadgeText =
                      cand.role === "merchant"
                        ? "商家"
                        : cand.role === "platform"
                          ? "平台同事"
                          : cand.role === "provider"
                            ? "服务商"
                            : "非业务/未定";
                    return (
                      <div key={cand.contact_id} className="crm-flat-row">
                        <div className="bento-asset-main">
                          <span className="bento-asset-title">
                            {cand.display_name}
                            {cand.is_same_group_recommend && (
                              <span className="bento-badge green" style={{ marginLeft: 6 }}>同群推荐</span>
                            )}
                            <span className="bento-badge muted" style={{ marginLeft: 6 }}>
                              {roleBadgeText}
                              {cand.role_locked ? " · 已锁定" : ""}
                            </span>
                          </span>
                          {cand.shared_group_title && (
                            <span className="bento-asset-sub">同群：{cand.shared_group_title}</span>
                          )}
                          {cand.alias_hint && (
                            <span className="bento-asset-sub">{cand.alias_hint}</span>
                          )}
                          {cand.current_company_name && (
                            <span className="bento-asset-sub">当前归属：{cand.current_company_name}</span>
                          )}
                        </div>
                        <div className="bento-asset-actions">
                          <button
                            type="button"
                            className="bento-btn primary xs"
                            disabled={submitting}
                            onClick={() => void handleBindCandidate(cand.contact_id)}
                          >
                            关联
                          </button>
                          <button
                            type="button"
                            className={`bento-btn xs ${cand.role === "platform" && cand.role_locked ? "subtle" : "ghost"}`}
                            disabled={submitting}
                            onClick={() => void handleMarkContactNonMerchantRole(cand.contact_id, "platform")}
                          >
                            平台
                          </button>
                          <button
                            type="button"
                            className={`bento-btn xs ${cand.role === "provider" && cand.role_locked ? "subtle" : "ghost"}`}
                            disabled={submitting}
                            onClick={() => void handleMarkContactNonMerchantRole(cand.contact_id, "provider")}
                          >
                            服务商
                          </button>
                          <button
                            type="button"
                            className={`bento-btn xs ${cand.role === "unknown" && cand.role_locked ? "subtle" : "ghost"}`}
                            disabled={submitting}
                            onClick={() => void handleMarkContactNonMerchantRole(cand.contact_id, "unknown")}
                          >
                            非业务
                          </button>
                        </div>
                      </div>
                    );
                  })
                )}
              </div>
            </div>
            <footer className="bento-modal-foot" style={{ justifyContent: "space-between" }}>
              <span className="bento-asset-sub">
                当前已关联 {detail?.contacts?.length ?? 1} 位沟通人，可连续点击「关联」批量添加
              </span>
              <button
                type="button"
                className="bento-btn primary"
                onClick={() => setAddContactOpen(false)}
              >
                完成
              </button>
            </footer>
          </div>
        </div>
      )}

      {/* Modal: Edit Bound Contact CRM Remark (for emoji/special-char or renamed nicknames) */}
      {editingContactRemark && (
        <div
          className="bento-modal-backdrop"
          onMouseDown={(e) => {
            if (e.target === e.currentTarget) setEditingContactRemark(null);
          }}
        >
          <div
            className="bento-modal-card"
            role="dialog"
            aria-modal="true"
            aria-label="修改沟通人备注名"
          >
            <header className="bento-modal-head">
              <h3>修改沟通人备注名</h3>
              <button
                type="button"
                className="bento-icon-btn"
                aria-label="关闭沟通人备注弹窗"
                onClick={() => setEditingContactRemark(null)}
              >
                <X size={16} />
              </button>
            </header>
            <div className="bento-modal-body">
              <div className="bento-asset-sub">
                微信原名：<strong>{editingContactRemark.copy_name}</strong>（设置 CRM 备注后，即使对方微信改名或用特殊表情，系统内也始终固定显示你的备注名，且不影响一键复制微信原名）
              </div>
              <label className="bento-field">
                <span>沟通人备注名</span>
                <input
                  type="text"
                  aria-label="沟通人备注名"
                  autoFocus
                  value={contactRemarkDraft}
                  onChange={(e) => setContactRemarkDraft(e.target.value)}
                  placeholder={`如：${co?.company_name || "商家"}-物流对接人（留空恢复显示微信原名）`}
                />
              </label>
            </div>
            <footer className="bento-modal-foot">
              <button type="button" className="bento-btn ghost" onClick={() => setEditingContactRemark(null)}>
                取消
              </button>
              <button
                type="button"
                className="bento-btn primary"
                disabled={submitting}
                onClick={() =>
                  void runMutation(async () => {
                    try {
                      await request(`/api/v2/contacts/${encodeURIComponent(editingContactRemark.contact_id)}/remark`, {
                        method: "PATCH",
                        body: JSON.stringify({
                          account_id: account,
                          custom_remark: contactRemarkDraft.trim(),
                        }),
                      });
                      setEditingContactRemark(null);
                      setReload((v) => v + 1);
                      notify("已保存沟通人备注名");
                    } catch (err) {
                      notify(messageFor(err));
                    }
                  })
                }
              >
                保存备注
              </button>
            </footer>
          </div>
        </div>
      )}

      {/* Searchable Merge Modal */}
      {mergeOpen && co && (
        <div
          className="bento-modal-backdrop"
          onMouseDown={(e) => {
            if (e.target === e.currentTarget) setMergeOpen(false);
          }}
        >
          <div
            className="bento-modal-card"
            role="dialog"
            aria-modal="true"
            aria-label="合并公司档案"
          >
            <header className="bento-modal-head">
              <h3>
                {mergeDirection === "into_target"
                  ? `将「${co.company_name}」并入已有公司`
                  : `将其他公司档案合并入「${co.company_name}」`}
              </h3>
              <button
                type="button"
                className="bento-icon-btn"
                aria-label="关闭合并弹窗"
                onClick={() => setMergeOpen(false)}
              >
                <X size={16} />
              </button>
            </header>
            <div className="bento-modal-body">
              <div className="crm-scope-segmented" role="group" aria-label="合并方向" style={{ alignSelf: "flex-start" }}>
                <button
                  type="button"
                  aria-pressed={mergeDirection === "into_target"}
                  className={`crm-scope-seg-btn${mergeDirection === "into_target" ? " is-active" : ""}`}
                  onClick={() => setMergeDirection("into_target")}
                >
                  并入所选已有公司（推荐）
                </button>
                <button
                  type="button"
                  aria-pressed={mergeDirection === "absorb_source"}
                  className={`crm-scope-seg-btn${mergeDirection === "absorb_source" ? " is-active" : ""}`}
                  onClick={() => setMergeDirection("absorb_source")}
                >
                  吸纳其他档案入本公司
                </button>
              </div>
              <p className="bento-asset-sub" style={{ margin: 0 }}>
                {mergeDirection === "into_target" ? (
                  <>
                    保留下方选中的<strong>目标公司</strong>主档案，将当前「<strong>{co.company_name}</strong>」的联系人、店铺、备货与跟进记录全部归入目标公司，并自动跳转至该公司：
                  </>
                ) : (
                  <>
                    保留当前主档案「<strong>{co.company_name}</strong>」，将下方选中的重复档案并入当前公司并移除原重复卡：
                  </>
                )}
              </p>
              <CompanySearchCombobox
                ariaLabel={mergeDirection === "into_target" ? "搜索目标已有公司" : "搜索要并入的公司"}
                options={allCompanies}
                value={mergeSourceId}
                onSelect={setMergeSourceId}
                placeholder="输入目标公司名、微信名、店铺ID搜索…"
              />
            </div>
            <footer className="bento-modal-foot">
              <button type="button" className="bento-btn ghost" onClick={() => setMergeOpen(false)}>
                取消
              </button>
              <button
                type="button"
                className="bento-btn primary"
                disabled={!mergeSourceId || submitting}
                onClick={() => void handleConfirmMerge()}
              >
                {mergeDirection === "into_target" ? "确认并入" : "确认合并"}
              </button>
            </footer>
          </div>
        </div>
      )}

      {/* Standardized 5-Field Cargo Profile Modal */}
      {cargoModalOpen && co && (
        <div
          className="bento-modal-backdrop"
          onMouseDown={(e) => {
            if (e.target === e.currentTarget) setCargoModalOpen(false);
          }}
        >
          <div
            className="bento-modal-card"
            role="dialog"
            aria-modal="true"
            aria-label="编辑常用备货画像"
          >
            <header className="bento-modal-head">
              <h3>编辑常用备货画像</h3>
              <button
                type="button"
                className="bento-icon-btn"
                aria-label="关闭备货画像弹窗"
                onClick={() => setCargoModalOpen(false)}
              >
                <X size={16} />
              </button>
            </header>
            <div className="bento-modal-body">
              <label className="bento-field">
                <span>常走目的国 / 海外仓</span>
                <input
                  type="text"
                  value={cargoMarketsDraft}
                  onChange={(e) => setCargoMarketsDraft(e.target.value)}
                  placeholder="如：德国 DTM2 / 英国 BHX4"
                />
              </label>
              <label className="bento-field">
                <span>偏好渠道与税制</span>
                <input
                  type="text"
                  value={cargoChannelsDraft}
                  onChange={(e) => setCargoChannelsDraft(e.target.value)}
                  placeholder="如：海运包税 / 卡航包税"
                />
              </label>
              <label className="bento-field">
                <span>主营货品与带电/液体属性</span>
                <input
                  type="text"
                  value={cargoCategoryDraft}
                  onChange={(e) => setCargoCategoryDraft(e.target.value)}
                  placeholder="如：除湿器(带磁)、服装"
                />
              </label>
              <label className="bento-field">
                <span>常规货量 / 出货频次</span>
                <input
                  type="text"
                  value={cargoVolumeDraft}
                  onChange={(e) => setCargoVolumeDraft(e.target.value)}
                  placeholder="如：每周200方、30箱/批"
                />
              </label>
              <label className="bento-field">
                <span>近期报价基准</span>
                <input
                  type="text"
                  value={cargoQuoteDraft}
                  onChange={(e) => setCargoQuoteDraft(e.target.value)}
                  placeholder="如：海运 6.3+1/kg"
                />
              </label>

              <div className="bento-field">
                <span>未下单卡点分类（手工选择后自动防覆盖锁定）</span>
                <div className="crm-blocker-type-pills" role="group" aria-label="未下单卡点分类">
                  {BLOCKER_OPTIONS.map((opt) => (
                    <button
                      key={opt.key || "none"}
                      type="button"
                      aria-pressed={blockerTypeDraft === opt.key}
                      className={`bento-filter-pill xs${blockerTypeDraft === opt.key ? " is-active" : ""}`}
                      onClick={() => setBlockerTypeDraft(opt.key)}
                    >
                      {opt.label}
                    </button>
                  ))}
                </div>
              </div>

              <label className="bento-field">
                <span>未下单具体症结（选填，160字内）</span>
                <input
                  type="text"
                  maxLength={160}
                  value={blockerNoteDraft}
                  onChange={(e) => setBlockerNoteDraft(e.target.value)}
                  placeholder="写明具体未下单症结，如：嫌德国卡航16.5/kg偏高，期望15以内"
                />
              </label>
            </div>
            <footer className="bento-modal-foot">
              <button
                type="button"
                className="bento-btn ghost"
                onClick={() => setCargoModalOpen(false)}
              >
                取消
              </button>
              <button
                type="button"
                className="bento-btn primary"
                disabled={submitting}
                onClick={() => {
                  const prevCp = co.cargo_profile;
                  const drafts = {
                    target_markets: cargoMarketsDraft.trim(),
                    preferred_channels: cargoChannelsDraft.trim(),
                    cargo_category: cargoCategoryDraft.trim(),
                    typical_volume: cargoVolumeDraft.trim(),
                    latest_quote_summary: cargoQuoteDraft.trim(),
                  };
                  const diffPatch: Record<string, string> = {};
                  (Object.keys(drafts) as Array<keyof typeof drafts>).forEach((k) => {
                    if (drafts[k] !== (prevCp?.[k] || "").trim()) {
                      diffPatch[k] = drafts[k];
                    }
                  });
                  if (blockerTypeDraft !== ((co.blocker_type as V2BlockerType) || "")) {
                    diffPatch.blocker_type = blockerTypeDraft;
                  }
                  if (blockerNoteDraft.trim() !== (co.blocker_note || "").trim()) {
                    diffPatch.blocker_note = blockerNoteDraft.trim();
                  }
                  if (Object.keys(diffPatch).length > 0) {
                    void patchCompany(diffPatch, "已保存常用备货画像");
                  }
                  setCargoModalOpen(false);
                }}
              >
                保存画像
              </button>
            </footer>
          </div>
        </div>
      )}

      <MemoryLedgerDrawer
        open={ledgerOpen && Boolean(co)}
        companyName={co?.company_name || ""}
        memoryDoc={detail?.memory_doc}
        submitting={submitting}
        onClose={() => setLedgerOpen(false)}
        onPatch={patchMemoryDoc}
        notify={notify}
      />

      {/* Anti-Resurrection Delete Modal */}
      {deleteOpen && co && (
        <div
          className="bento-modal-backdrop"
          onMouseDown={(e) => {
            if (e.target === e.currentTarget) setDeleteOpen(false);
          }}
        >
          <div
            className="bento-modal-card"
            role="dialog"
            aria-modal="true"
            aria-label="删除公司档案"
          >
            <header className="bento-modal-head">
              <h3>删除「{co.company_name}」</h3>
              <button
                type="button"
                className="bento-icon-btn"
                aria-label="关闭删除弹窗"
                onClick={() => setDeleteOpen(false)}
              >
                <X size={16} />
              </button>
            </header>
            <div className="bento-modal-body">
              <p className="bento-asset-sub" style={{ margin: 0 }}>
                仅移除当前大区的这份公司档案及待办，不影响另一大区已有的公司档案（若联系人在另一大区仍有档案，系统会自动保护其商家身份）：
              </p>
              <div className="bento-stage-selector">
                <button
                  type="button"
                  className={`bento-filter-pill${deleteRoleMark === "keep" ? " is-active" : ""}`}
                  onClick={() => setDeleteRoleMark("keep")}
                >
                  仅移除本区档案（保留商家身份）
                </button>
                <button
                  type="button"
                  className={`bento-filter-pill${deleteRoleMark === "provider" ? " is-active" : ""}`}
                  onClick={() => setDeleteRoleMark("provider")}
                >
                  名下联系人标为「服务商/同行」
                </button>
                <button
                  type="button"
                  className={`bento-filter-pill${deleteRoleMark === "unknown" ? " is-active" : ""}`}
                  onClick={() => setDeleteRoleMark("unknown")}
                >
                  名下联系人标为「非业务」
                </button>
              </div>
            </div>
            <footer className="bento-modal-foot">
              <button type="button" className="bento-btn ghost" onClick={() => setDeleteOpen(false)}>
                取消
              </button>
              <button
                type="button"
                className="bento-btn danger"
                disabled={submitting}
                onClick={() => void handleConfirmDelete()}
              >
                确认删除防重建
              </button>
            </footer>
          </div>
        </div>
      )}
    </section>
  );
}
