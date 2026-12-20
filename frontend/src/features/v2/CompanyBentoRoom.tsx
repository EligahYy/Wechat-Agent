import { motion } from "motion/react";
import { Fragment, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import {
  ArrowLeft,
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
  V2CompanyBentoDetail,
  V2CompanyListResponse,
  V2CompanyShipment,
  V2CompanyTodo,
  V2CompanyTodoKind,
  V2ContactCandidateItem,
  V2ShipmentChannel,
  V2ShipmentStatus,
  V2Stage,
} from "../../api/types";
import type { MessageJumpTarget } from "../messages/MessageBrowser";
import { beijingTodayIso, formatBeijingShortTime } from "./beijingTime";
import { CompanySearchCombobox, type CompanySearchOption } from "./CompanySearchCombobox";

const FUNNEL_STAGES: V2Stage[] = ["新建联", "需求沟通", "报价促单", "已下单"];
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
  onCompanyDeleted,
  onOpenChat,
  onCloseChat,
  onCompanyLoaded,
  autoSyncControl,
  notify,
}: {
  settings: AppSettings;
  companyId: string;
  queueIds?: string[];
  revision: number;
  backLabel?: string;
  onBack: () => void;
  onNavigateCompany: (nextCompanyId: string) => void;
  onCompanyDeleted: (deletedCompanyId: string) => void;
  onOpenChat: (target?: MessageJumpTarget | null, companyName?: string) => void;
  onCloseChat?: () => void;
  onCompanyLoaded?: (companyName: string) => void;
  autoSyncControl?: ReactNode;
  notify: (text: string) => void;
}) {
  const account = settings.account_id;
  const [detail, setDetail] = useState<V2CompanyBentoDetail | null>(null);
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

  // Contacts candidate search modal
  const [addContactOpen, setAddContactOpen] = useState(false);
  const [candQuery, setCandQuery] = useState("");
  const [candidates, setCandidates] = useState<V2ContactCandidateItem[]>([]);

  // Merge & Delete modals
  const [mergeOpen, setMergeOpen] = useState(false);
  const [allCompanies, setAllCompanies] = useState<CompanySearchOption[]>([]);
  const [mergeSourceId, setMergeSourceId] = useState("");
  const [deleteOpen, setDeleteOpen] = useState(false);
  const [deleteRoleMark, setDeleteRoleMark] = useState<"provider" | "unknown">("provider");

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
    const params = new URLSearchParams({ account_id: account, q: candQuery.trim() });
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
  }, [addContactOpen, candQuery, account, companyId, detail?.contacts?.length]);

  useEffect(() => {
    if (!mergeOpen || !account) return;
    const controller = new AbortController();
    const params = new URLSearchParams({ account_id: account });
    request<V2CompanyListResponse>(`/api/v2/companies?${params}`, {
      signal: controller.signal,
    })
      .then((res) => {
        if (controller.signal.aborted) return;
        setAllCompanies(
          (res.items || [])
            .filter((c) => c.company_id !== companyId)
            .map((c) => ({
              id: c.company_id,
              label: c.company_name,
              sublabel: [
                c.primary_contact_name ? `主沟通人: ${c.primary_contact_name}` : "",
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
    setShStatus("intent");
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
        setAddContactOpen(false);
        setCandQuery("");
        setReload((v) => v + 1);
        notify("已关联微信沟通人");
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
        notify("已解绑该联系人");
      } catch (err) {
        notify(messageFor(err));
      }
    });
  };

  const handleResolveMergeSug = async (cid: string, action: "accept" | "split" | "dismiss") => {
    if (!account) return;
    await runMutation(async () => {
      try {
        await request(
          `/api/v2/companies/${encodeURIComponent(companyId)}/merge-suggestions/${encodeURIComponent(cid)}/resolve`,
          {
            method: "POST",
            body: JSON.stringify({ account_id: account, action }),
          },
        );
        setReload((v) => v + 1);
        notify(action === "accept" ? "已并入本公司沟通人" : "已处理同群建议");
      } catch (err) {
        notify(messageFor(err));
      }
    });
  };

  const handleConfirmMerge = async () => {
    if (!account || !mergeSourceId) return;
    await runMutation(async () => {
      try {
        await request(`/api/v2/companies/${encodeURIComponent(companyId)}/merge`, {
          method: "POST",
          body: JSON.stringify({ account_id: account, source_company_id: mergeSourceId }),
        });
        setMergeOpen(false);
        setMergeSourceId("");
        setReload((v) => v + 1);
        notify("已合并客户档案及名下联系人、店铺与备货记录");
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
            disabled={aiRefreshing}
            onClick={() => void triggerAiRefresh()}
          >
            <RefreshCw size={13} className={aiRefreshing ? "spin" : undefined} />
            <span>AI 刷新记忆</span>
          </button>
          <button
            type="button"
            className="bento-btn ghost sm"
            onClick={() => setMergeOpen(true)}
          >
            <GitMerge size={13} />
            <span>合并公司</span>
          </button>
          <button
            type="button"
            className="bento-btn danger sm"
            onClick={() => setDeleteOpen(true)}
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
                  {co.cargo_profile &&
                    (co.cargo_profile.target_markets ||
                      co.cargo_profile.preferred_channels ||
                      co.cargo_profile.cargo_category ||
                      co.cargo_profile.typical_volume ||
                      co.cargo_profile.latest_quote_summary) && (
                      <div className="crm-cargo-row-main">
                        {co.cargo_profile.target_markets && (
                          <span className="crm-cargo-tag is-market">
                            {co.cargo_profile.target_markets}
                          </span>
                        )}
                        {co.cargo_profile.preferred_channels && (
                          <span className="crm-cargo-tag is-channel">
                            {co.cargo_profile.preferred_channels}
                          </span>
                        )}
                        {(co.cargo_profile.cargo_category ||
                          co.cargo_profile.typical_volume) && (
                          <span className="crm-cargo-goods">
                            {[
                              co.cargo_profile.cargo_category,
                              co.cargo_profile.typical_volume,
                            ]
                              .filter(Boolean)
                              .join(" · ")}
                          </span>
                        )}
                        {co.cargo_profile.latest_quote_summary && (
                          <span className="crm-cargo-quote">
                            报价：{co.cargo_profile.latest_quote_summary}
                          </span>
                        )}
                      </div>
                    )}
                  <div className="crm-digest-memory">
                    <Sparkles size={13} />
                    <span>
                      {co.rolling_memory ||
                        "可点击右侧「备货画像」手工维护标准字段，或点顶栏「AI 刷新记忆」从聊天自动提炼"}
                    </span>
                  </div>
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

          {/* Same-Group Colleague Suggestions Banner */}
          {(detail?.merge_suggestions?.length ?? 0) > 0 && (
            <div className="crm-merge-banner-stack">
              {detail!.merge_suggestions.map((ms) => (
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
          )}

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
                    <button
                      type="button"
                      className="bento-btn ghost sm"
                      onClick={() => setAddContactOpen(true)}
                    >
                      <UserPlus size={14} />
                      <span>关联微信</span>
                    </button>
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
              <div className="bento-field" role="group" aria-label="头程渠道">
                <span>头程渠道</span>
                <div className="bento-stage-pills">
                  {(["海运", "班列", "卡航", "空派"] as V2ShipmentChannel[]).map((ch) => (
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
                <span>EU-FH 平台单号（选填，填写自动归为已下单）</span>
                <input
                  type="text"
                  value={shOrderNo}
                  onChange={(e) => setShOrderNo(e.target.value)}
                  placeholder="EU-FH单号 (选填)"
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
              <input
                type="search"
                className="crm-modal-search"
                value={candQuery}
                onChange={(e) => setCandQuery(e.target.value)}
                placeholder="搜索微信昵称或备注添加…"
                autoFocus
              />
              <div className="crm-candidate-scroll">
                {candidates.length === 0 ? (
                  <div className="bento-asset-sub">未找到匹配的未关联联系人。</div>
                ) : (
                  candidates.slice(0, 12).map((cand) => (
                    <div key={cand.contact_id} className="crm-flat-row">
                      <div className="bento-asset-main">
                        <span className="bento-asset-title">{cand.display_name}</span>
                        {cand.current_company_name && (
                          <span className="bento-asset-sub">当前归属：{cand.current_company_name}</span>
                        )}
                      </div>
                      <button
                        type="button"
                        className="bento-btn primary xs"
                        disabled={submitting}
                        onClick={() => void handleBindCandidate(cand.contact_id)}
                      >
                        关联
                      </button>
                    </div>
                  ))
                )}
              </div>
            </div>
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
            aria-label="合并其他公司档案"
          >
            <header className="bento-modal-head">
              <h3>将其他公司档案合并入「{co.company_name}」</h3>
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
              <p className="bento-asset-sub" style={{ margin: 0 }}>
                选择要被合并的重复客户档案，其名下微信沟通人、店铺、备货记录与待办将全部自动归入当前公司：
              </p>
              <CompanySearchCombobox
                ariaLabel="搜索要并入的公司"
                options={allCompanies}
                value={mergeSourceId}
                onSelect={setMergeSourceId}
                placeholder="输入公司名、微信名、店铺ID搜索…"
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
                确认合并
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
                删除后将移除该公司档案及待办，同时锁定名下联系人身份以防后续同步再次自动建档：
              </p>
              <div className="bento-stage-selector">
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
