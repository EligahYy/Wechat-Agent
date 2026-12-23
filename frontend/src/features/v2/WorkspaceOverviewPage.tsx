import { motion } from "motion/react";
import { useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";
import {
  AlertCircle,
  Building2,
  CalendarClock,
  Check,
  CheckCircle2,
  CheckSquare,
  Copy,
  ListTodo,
  Megaphone,
  MessageSquare,
  RefreshCw,
  Search,
  Sparkles,
  Trash2,
  User,
  X,
} from "lucide-react";
import { messageFor, request } from "../../api/client";
import type {
  AppSettings,
  CloudRegion,
  CloudUserPublic,
  V2BlockerType,
  V2PriceCardPreviewResponse,
  V2PriceCardPushResponse,
  V2Stage,
  V2TodoFeedItem,
  V2TodosFeedResponse,
} from "../../api/types";
import type { MessageJumpTarget } from "../messages/MessageBrowser";
import { beijingTodayIso } from "./beijingTime";

export type TodoScenarioTab = "immediate" | "quoting" | "verify" | "icebreak" | "all";

export type TodoOverviewViewState = {
  activeTab: TodoScenarioTab;
  userPickedTab: boolean;
  query: string;
  ownerFilter?: string;
  scrollY: number;
  anchorCompanyId: string | null;
  steppedInDetail: boolean;
  cachedFeed: V2TodosFeedResponse | null;
};

type AggregatedCompanyTodoCard = {
  company_id: string;
  company_name: string;
  company_stage: V2Stage;
  lead_source?: string;
  owner_user_id?: string | null;
  owner_display_name?: string;
  primary_contact_name: string;
  primary_contact_copy?: string;
  blocker_type?: V2BlockerType;
  blocker_label?: string;
  blocker_note?: string;
  allScheduled: boolean;
  anyChecked: boolean;
  todos: V2TodoFeedItem[];
};

function normalizeTodoTab(raw?: string): TodoScenarioTab {
  if (raw === "quoting" || raw === "deal") return "quoting";
  if (raw === "verify" || raw === "icebreak" || raw === "all" || raw === "immediate") {
    return raw;
  }
  return "immediate";
}

const TAB_META: {
  key: TodoScenarioTab;
  label: string;
  subtitle: string;
  tone: string;
}[] = [
  {
    key: "immediate",
    label: "待响应",
    subtitle: "客户提问尚未回复或专群待催服务商报价（优先清零）",
    tone: "urgent",
  },
  {
    key: "icebreak",
    label: "破冰与触达",
    subtitle: "新建联商家首轮破冰及新价卡更新批量触达",
    tone: "calm",
  },
  {
    key: "quoting",
    label: "报价攻坚",
    subtitle: "需求沟通与报价促单阶段谈价、解卡点及人工跟进",
    tone: "active",
  },
  {
    key: "verify",
    label: "核单与老客",
    subtitle: "确认出货跟进箱单/回收平台单号及已下单老客复购",
    tone: "active",
  },
  {
    key: "all",
    label: "全部",
    subtitle: "全部未完结跟进待办汇总（按公司聚合 · 逾期/今日在前）",
    tone: "amber",
  },
];

const KIND_LABELS: Record<string, string> = {
  reply_inquiry: "待回消息",
  chase_provider: "催服务商",
  follow_quote: "报价促单",
  verify_intent: "意向核单",
  icebreak: "新客破冰",
  campaign: "价卡触达",
  manual: "人工待办",
};

function addDaysIso(baseIso: string, days: number): string {
  const [y, m, d] = baseIso.split("-").map(Number);
  const dt = new Date(Date.UTC(y, (m || 1) - 1, (d || 1) + days));
  return dt.toISOString().slice(0, 10);
}

function matchesTab(item: V2TodoFeedItem, tab: TodoScenarioTab): boolean {
  if (tab === "all") return true;
  if (tab === "immediate") return item.bucket === "immediate";
  if (tab === "quoting") return item.bucket === "quoting";
  if (tab === "verify") return item.bucket === "verify";
  return item.bucket === "planned";
}

async function copyTextToClipboard(text: string): Promise<void> {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      return;
    }
  } catch {}
  try {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    document.execCommand("copy");
    ta.remove();
  } catch {}
}

function formatBlockerSummary(label?: string, note?: string): string {
  const l = (label || "").trim();
  const n = (note || "").trim();
  if (l && n) return `${l} · ${n}`;
  return l || n;
}

export function WorkspaceOverviewPage({
  settings,
  region,
  revision,
  viewState,
  onViewStateChange,
  onOpenCompany,
  onPreviewEvidence,
  onCloseEvidence,
  autoSyncControl,
  autoEnabled,
  onOpenAdminModelConfig,
  notify,
}: {
  settings: AppSettings;
  region?: CloudRegion;
  cloudUsers?: CloudUserPublic[];
  revision: number;
  viewState?: TodoOverviewViewState;
  onViewStateChange?: (patch: Partial<TodoOverviewViewState>) => void;
  onOpenCompany: (companyId: string, queueIds?: string[]) => void;
  onPreviewEvidence: (companyId: string, companyName: string, target: MessageJumpTarget | null) => void;
  onCloseEvidence?: () => void;
  autoSyncControl?: ReactNode;
  autoEnabled?: boolean;
  onOpenAdminModelConfig?: () => void;
  notify: (text: string) => void;
}) {
  const account = settings.account_id;
  const isCloudMode = settings.run_mode === "cloud";
  const isModelConfigured = settings.model?.state === "configured" && Boolean(settings.model?.model_id);
  const effectiveRegion: CloudRegion | undefined =
    region ?? (isCloudMode ? settings.cloud_user?.allowed_regions?.[0] || "eu" : undefined);

  const [todosFeed, setTodosFeed] = useState<V2TodosFeedResponse | null>(
    () => viewState?.cachedFeed ?? null,
  );
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [reload, setReload] = useState(0);

  const [activeTab, setActiveTab] = useState<TodoScenarioTab>(() =>
    normalizeTodoTab(viewState?.activeTab),
  );
  const userPickedTabRef = useRef<boolean>(viewState?.userPickedTab ?? false);
  const restoredScrollRef = useRef(false);

  const [query, setQuery] = useState<string>(viewState?.query ?? "");
  const [batchMode, setBatchMode] = useState(false);
  const [selectedTodoIds, setSelectedTodoIds] = useState<Set<string>>(new Set());
  const [batchBusy, setBatchBusy] = useState(false);

  const [mutatingTodoId, setMutatingTodoId] = useState<string | null>(null);
  const [noteInputByTodo, setNoteInputByTodo] = useState<Record<string, string>>({});
  const [noteOpenTodoId, setNoteOpenTodoId] = useState<string | null>(null);
  const [copiedCompanyId, setCopiedCompanyId] = useState<string | null>(null);
  const copyTimerRef = useRef<number | null>(null);

  // Price-card batch push modal state
  const [priceCardModalOpen, setPriceCardModalOpen] = useState(false);
  const [priceCardPreview, setPriceCardPreview] = useState<V2PriceCardPreviewResponse | null>(null);
  const [priceCardPreviewLoading, setPriceCardPreviewLoading] = useState(false);
  const [priceCardNote, setPriceCardNote] = useState("");
  const [priceCardRefreshExisting, setPriceCardRefreshExisting] = useState(false);
  const [priceCardPushing, setPriceCardPushing] = useState(false);

  const jumpSeqRef = useRef(0);
  const prevScopeKeyRef = useRef(`${account || ""}:${effectiveRegion || ""}`);

  useEffect(() => {
    return () => {
      if (copyTimerRef.current) window.clearTimeout(copyTimerRef.current);
    };
  }, []);

  useEffect(() => {
    const scopeKey = `${account || ""}:${effectiveRegion || ""}`;
    if (prevScopeKeyRef.current !== scopeKey) {
      prevScopeKeyRef.current = scopeKey;
      userPickedTabRef.current = false;
      restoredScrollRef.current = false;
      setTodosFeed(null);
      setActiveTab("immediate");
      setQuery("");
      setSelectedTodoIds(new Set());
      setPriceCardModalOpen(false);
    }
  }, [account, effectiveRegion]);

  useEffect(() => {
    if (!priceCardModalOpen) return;
    const onEsc = (ev: KeyboardEvent) => {
      if (ev.key !== "Escape") return;
      ev.preventDefault();
      ev.stopPropagation();
      setPriceCardModalOpen(false);
    };
    window.addEventListener("keydown", onEsc, true);
    return () => window.removeEventListener("keydown", onEsc, true);
  }, [priceCardModalOpen]);

  useEffect(() => {
    if (!account) return;
    const controller = new AbortController();
    setLoading(true);
    setError("");
    const params = new URLSearchParams({ account_id: account });
    if (effectiveRegion) {
      params.set("region", effectiveRegion);
    }
    request<V2TodosFeedResponse>(`/api/v2/todos/feed?${params}`, { signal: controller.signal })
      .then((feedRes) => {
        if (controller.signal.aborted) return;
        setTodosFeed(feedRes);
        if (!userPickedTabRef.current) {
          const c = feedRes.counts;
          const autoTab: TodoScenarioTab =
            c.immediate > 0
              ? "immediate"
              : c.planned > 0
                ? "icebreak"
                : c.quoting > 0
                  ? "quoting"
                  : c.verify > 0
                    ? "verify"
                    : "immediate";
          setActiveTab(autoTab);
          onViewStateChange?.({ cachedFeed: feedRes, activeTab: autoTab });
        } else {
          onViewStateChange?.({ cachedFeed: feedRes });
        }
        setLoading(false);
      })
      .catch((err) => {
        if (controller.signal.aborted) return;
        setError(messageFor(err));
        setLoading(false);
      });
    return () => controller.abort();
  }, [account, effectiveRegion, revision, reload]);

  useEffect(() => {
    if (!priceCardModalOpen || !account) return;
    const controller = new AbortController();
    setPriceCardRefreshExisting(false);
    setPriceCardPreviewLoading(true);
    const params = new URLSearchParams({ account_id: account });
    if (effectiveRegion) {
      params.set("region", effectiveRegion);
    }
    request<V2PriceCardPreviewResponse>(`/api/v2/campaigns/price-card-preview?${params}`, {
      signal: controller.signal,
    })
      .then((res) => {
        if (!controller.signal.aborted) {
          setPriceCardPreview(res);
          setPriceCardPreviewLoading(false);
        }
      })
      .catch((err) => {
        if (!controller.signal.aborted) {
          setPriceCardPreviewLoading(false);
          notify(messageFor(err));
        }
      });
    return () => controller.abort();
  }, [priceCardModalOpen, account, effectiveRegion]);

  useLayoutEffect(() => {
    if (restoredScrollRef.current || !todosFeed || !viewState) return;
    if (!viewState.anchorCompanyId && viewState.scrollY <= 0) return;
    restoredScrollRef.current = true;
    if (viewState.steppedInDetail && viewState.anchorCompanyId) {
      const sel = `[data-company-id="${viewState.anchorCompanyId.replace(/"/g, '\"')}"]`;
      const card = document.querySelector<HTMLElement>(sel);
      if (card) {
        card.scrollIntoView?.({ block: "center" });
        return;
      }
    }
    try {
      window.scrollTo(0, viewState.scrollY);
    } catch {}
  }, [todosFeed, viewState]);

  const needle = query.trim().toLowerCase();

  const searchFilteredTodos = useMemo(() => {
    const list = todosFeed?.items || [];
    if (!needle) return list;
    return list.filter((t) =>
      `${t.company_name} ${t.title} ${t.reason} ${t.primary_contact_name} ${t.primary_contact_copy || ""} ${t.owner_display_name || ""} ${t.blocker_label || ""} ${t.blocker_note || ""} ${t.evidence_snippet?.text || ""}`
        .toLowerCase()
        .includes(needle),
    );
  }, [todosFeed, needle]);

  const tabCounts = useMemo(() => {
    const res: Record<TodoScenarioTab, number> = {
      immediate: 0,
      quoting: 0,
      verify: 0,
      icebreak: 0,
      all: searchFilteredTodos.length,
    };
    for (const item of searchFilteredTodos) {
      if (item.bucket === "immediate") res.immediate += 1;
      else if (item.bucket === "quoting") res.quoting += 1;
      else if (item.bucket === "verify") res.verify += 1;
      else res.icebreak += 1;
    }
    return res;
  }, [searchFilteredTodos]);

  const visibleTodos = useMemo(
    () => searchFilteredTodos.filter((t) => matchesTab(t, activeTab)),
    [searchFilteredTodos, activeTab],
  );

  const groupedCompanyCards = useMemo<AggregatedCompanyTodoCard[]>(() => {
    const byId = new Map<string, AggregatedCompanyTodoCard>();
    for (const td of visibleTodos) {
      let group = byId.get(td.company_id);
      if (!group) {
        group = {
          company_id: td.company_id,
          company_name: td.company_name,
          company_stage: td.company_stage,
          lead_source: td.lead_source,
          owner_user_id: td.owner_user_id,
          owner_display_name: td.owner_display_name,
          primary_contact_name: td.primary_contact_name,
          primary_contact_copy: td.primary_contact_copy,
          blocker_type: td.blocker_type,
          blocker_label: td.blocker_label,
          blocker_note: td.blocker_note,
          allScheduled: Boolean(td.is_scheduled),
          anyChecked: selectedTodoIds.has(td.todo_id),
          todos: [td],
        };
        byId.set(td.company_id, group);
      } else {
        group.todos.push(td);
        if (!td.is_scheduled) group.allScheduled = false;
        if (selectedTodoIds.has(td.todo_id)) group.anyChecked = true;
      }
    }
    return Array.from(byId.values());
  }, [visibleTodos, selectedTodoIds]);

  const visibleSelectedIds = useMemo(() => {
    const vis = new Set(visibleTodos.map((t) => t.todo_id));
    return Array.from(selectedTodoIds).filter((id) => vis.has(id));
  }, [visibleTodos, selectedTodoIds]);

  const allVisibleSelected =
    visibleTodos.length > 0 && visibleSelectedIds.length === visibleTodos.length;

  const todoQueueCompanyIds = useMemo(
    () => groupedCompanyCards.map((g) => g.company_id),
    [groupedCompanyCards],
  );

  const todayIso = todosFeed?.today || beijingTodayIso();
  const staleCutoffIso = useMemo(() => addDaysIso(todayIso, -7), [todayIso]);

  const patchTodo = async (
    todo: V2TodoFeedItem,
    patch: {
      status?: "done" | "dismissed";
      due_date?: string;
      completion_note?: string;
      park_price_card?: boolean;
    },
    toastMsg: string,
  ) => {
    if (!account || mutatingTodoId) return;
    setMutatingTodoId(todo.todo_id);
    try {
      await request(`/api/v2/company-todos/${encodeURIComponent(todo.todo_id)}`, {
        method: "PATCH",
        body: JSON.stringify({ account_id: account, ...patch }),
      });
      setNoteOpenTodoId(null);
      setReload((v) => v + 1);
      notify(toastMsg);
    } catch (err) {
      notify(messageFor(err));
    } finally {
      setMutatingTodoId(null);
    }
  };

  const runBatchAction = async (
    action: "dismiss" | "done" | "snooze" | "park_price_card",
    dueDate?: string,
  ) => {
    if (!account || visibleSelectedIds.length === 0 || batchBusy) return;
    setBatchBusy(true);
    try {
      const res = await request<{ updated_count: number }>("/api/v2/company-todos/batch", {
        method: "POST",
        body: JSON.stringify({
          account_id: account,
          todo_ids: visibleSelectedIds,
          action,
          ...(dueDate ? { due_date: dueDate } : {}),
        }),
      });
      setSelectedTodoIds(new Set());
      setReload((v) => v + 1);
      notify(
        action === "dismiss"
          ? `已批量忽略 ${res.updated_count} 条待办`
          : action === "done"
            ? `已批量完成 ${res.updated_count} 条待办`
            : action === "park_price_card"
              ? `已将 ${res.updated_count} 家客户归入待价卡推进池`
              : `已将 ${res.updated_count} 条待办顺延至 ${dueDate}`,
      );
    } catch (err) {
      notify(messageFor(err));
    } finally {
      setBatchBusy(false);
    }
  };

  const handlePriceCardPush = async () => {
    if (!account || priceCardPushing) return;
    setPriceCardPushing(true);
    try {
      const payload: Record<string, unknown> = {
        account_id: account,
        note: priceCardNote.trim(),
        refresh_existing: priceCardRefreshExisting,
      };
      if (effectiveRegion && settings.run_mode === "cloud") {
        payload.region = effectiveRegion;
      }
      const res = await request<V2PriceCardPushResponse>("/api/v2/campaigns/price-card-push", {
        method: "POST",
        body: JSON.stringify(payload),
      });
      setPriceCardModalOpen(false);
      setPriceCardNote("");
      userPickedTabRef.current = true;
      setActiveTab("icebreak");
      onViewStateChange?.({ activeTab: "icebreak", userPickedTab: true, scrollY: 0 });
      setReload((v) => v + 1);
      notify(
        `已为 ${res.pushed_count} 家未转化商家生成价卡推进待办（跳过活跃跟进 ${res.skipped_active_count} 家）`,
      );
    } catch (err) {
      notify(messageFor(err));
    } finally {
      setPriceCardPushing(false);
    }
  };

  const activeMeta = TAB_META.find((t) => t.key === activeTab) || TAB_META[0];
  const priceCardPoolCount = todosFeed?.price_card_pool_count ?? 0;

  return (
    <section className="bento-overview-page" aria-label="跟进待办工作台">
      <header className="bento-overview-topbar">
        <div className="crm-page-heading">
          <ListTodo size={18} />
          <h1>跟进待办</h1>
          <span className="bento-count-pill">{todosFeed?.total ?? 0}</span>
        </div>

        <div className="bento-overview-actions">
          <label className="bento-search-box">
            <Search size={14} />
            <input
              type="search"
              value={query}
              onChange={(e) => {
                const next = e.target.value;
                setQuery(next);
                onViewStateChange?.({ query: next, scrollY: 0 });
              }}
              placeholder="搜索待办、公司名、未下单卡点、原话…"
              aria-label="搜索跟进待办"
            />
          </label>
          <button
            type="button"
            className="bento-btn ghost sm crm-campaign-trigger"
            onClick={() => setPriceCardModalOpen(true)}
          >
            <Megaphone size={14} />
            <span>价卡更新推进</span>
            {priceCardPoolCount > 0 && (
              <em className="crm-inline-pill-count">{priceCardPoolCount}</em>
            )}
          </button>
          <button
            type="button"
            className={`bento-btn ghost sm${batchMode ? " is-active" : ""}`}
            onClick={() => {
              setBatchMode((v) => !v);
              setSelectedTodoIds(new Set());
            }}
          >
            <CheckSquare size={14} />
            <span>{batchMode ? "退出批量" : "批量管理"}</span>
          </button>
          {autoSyncControl}
        </div>
      </header>

      <div className="bento-filter-toolbar">
        <div className="crm-todo-tabs-bar">
          <div className="bento-stage-pills" role="tablist" aria-label="待办场景分类">
            {TAB_META.map((tab) => {
              const isSelected = activeTab === tab.key;
              return (
                <button
                  key={tab.key}
                  type="button"
                  role="tab"
                  aria-selected={isSelected}
                  className={`bento-filter-pill has-motion${isSelected ? " is-active" : ""}`}
                  onClick={() => {
                    userPickedTabRef.current = true;
                    setActiveTab(tab.key);
                    onViewStateChange?.({
                      activeTab: tab.key,
                      userPickedTab: true,
                      scrollY: 0,
                      anchorCompanyId: null,
                      steppedInDetail: false,
                    });
                    onCloseEvidence?.();
                  }}
                >
                  {isSelected && (
                    <motion.span
                      className="crm-tab-active-pill"
                      layoutId="todo-scenario-pill"
                      transition={{ type: "spring", stiffness: 460, damping: 35 }}
                    />
                  )}
                  <span>{tab.label}</span>
                  <em>{tabCounts[tab.key]}</em>
                </button>
              );
            })}
          </div>
        </div>

        {batchMode ? (
          <div className="bento-batch-bar" role="region" aria-label="批量待办操作">
            <button
              type="button"
              className="bento-btn ghost xs"
              disabled={visibleTodos.length === 0}
              onClick={() => {
                if (allVisibleSelected) {
                  setSelectedTodoIds(new Set());
                } else {
                  setSelectedTodoIds(new Set(visibleTodos.map((t) => t.todo_id)));
                }
              }}
            >
              {allVisibleSelected ? "取消全选" : `全选当前 (${visibleTodos.length})`}
            </button>
            <button
              type="button"
              className="bento-btn ghost xs"
              disabled={visibleTodos.length === 0}
              onClick={() => {
                const staleIds = visibleTodos
                  .filter(
                    (t) =>
                      t.source === "ai" &&
                      (t.due_date || t.created_at.slice(0, 10)) <= staleCutoffIso,
                  )
                  .map((t) => t.todo_id);
                setSelectedTodoIds(new Set(staleIds));
                if (staleIds.length === 0) {
                  notify("当前页签下没有 7 天前的存量 AI 待办");
                }
              }}
            >
              选7天前存量
            </button>
            <button
              type="button"
              className="bento-btn ghost xs"
              disabled={visibleSelectedIds.length === 0 || batchBusy}
              onClick={() => void runBatchAction("park_price_card")}
            >
              批量转待价卡
            </button>
            <button
              type="button"
              className="bento-btn ghost xs"
              disabled={visibleSelectedIds.length === 0 || batchBusy}
              onClick={() => void runBatchAction("snooze", addDaysIso(todayIso, 7))}
            >
              批量顺延下周
            </button>
            <button
              type="button"
              className="bento-btn danger xs"
              disabled={visibleSelectedIds.length === 0 || batchBusy}
              onClick={() => void runBatchAction("dismiss")}
            >
              <Trash2 size={12} />
              <span>批量忽略 ({visibleSelectedIds.length})</span>
            </button>
          </div>
        ) : (
          <span className="bento-section-sub">{activeMeta.subtitle}</span>
        )}
      </div>

      {error && (
        <div className="error-banner" role="alert">
          <span>{error}</span>
          <button type="button" className="text-button" onClick={() => setReload((v) => v + 1)}>
            重试
          </button>
        </div>
      )}

      {isCloudMode && !isModelConfigured && (
        <div className="cloud-onboarding-strip" role="status">
          <div className="cloud-onboarding-copy">
            <strong>尚未配置云端 AI 模型</strong>
            <span>
              工作微信消息与联系人已同步至「联系人身份」，配置模型后将自动识别商家、建立公司档案并提取跟进待办。
            </span>
          </div>
          {onOpenAdminModelConfig && (
            <div className="cloud-onboarding-actions">
              <button
                type="button"
                className="ag-btn primary ag-btn-xs"
                onClick={onOpenAdminModelConfig}
              >
                <span>去配置云端模型</span>
              </button>
            </div>
          )}
        </div>
      )}

      <div key={activeTab} className="bento-todo-stream crm-tab-panel-enter">
        {loading && !todosFeed ? (
          <div className="bento-empty-card">
            <RefreshCw size={20} className="spin" />
            <span>正在汇总 AI 智能待办流…</span>
          </div>
        ) : searchFilteredTodos.length === 0 ? (
          <div className="bento-empty-card">
            <CheckCircle2 size={26} />
            <strong>当前待办已全部清空</strong>
            <p>
              {isCloudMode && isModelConfigured && autoEnabled === false
                ? (settings.run_mode === "cloud"
                  ? "当前云端 AI 自动整理处于「已暂停」状态，点击右上角「立即整理」即可对已入库消息执行商家归档与待办提炼。"
                  : "当前后台自动整理处于「已暂停」状态，点击右上角「已暂停」或「立即同步」即可对已同步的微信消息执行 AI 商家归档与待办提取。")
                : "有新价卡发布时可点击上方「价卡更新推进」一键触达未转化商家。"}
            </p>
          </div>
        ) : groupedCompanyCards.length === 0 ? (
          <div className="bento-empty-card">
            <CheckCircle2 size={24} />
            <strong>「{activeMeta.label}」下暂无待办事项</strong>
            <p>可切换上方其他待办分类页签查看。</p>
          </div>
        ) : (
          <div className="bento-todo-cards">
            {groupedCompanyCards.map((group) => {
              const isReturnAnchor = viewState?.anchorCompanyId === group.company_id;
              const blockerSummary = formatBlockerSummary(group.blocker_label, group.blocker_note);
              return (
                <article
                  key={group.company_id}
                  data-company-id={group.company_id}
                  className={`bento-todo-card is-company-grouped${group.anyChecked ? " is-checked" : ""}${isReturnAnchor ? " is-return-anchor" : ""}${group.allScheduled ? " is-scheduled" : ""}`}
                >
                  <header className="crm-company-todo-group-head">
                    <div className="bento-todo-meta-row">
                      <button
                        type="button"
                        className="bento-company-link"
                        onClick={() => {
                          userPickedTabRef.current = true;
                          onViewStateChange?.({
                            activeTab,
                            userPickedTab: true,
                            query,
                            scrollY: typeof window !== "undefined" ? window.scrollY : 0,
                            anchorCompanyId: group.company_id,
                            steppedInDetail: false,
                            cachedFeed: todosFeed,
                          });
                          onOpenCompany(group.company_id, todoQueueCompanyIds);
                        }}
                      >
                        <Building2 size={14} />
                        <strong>{group.company_name}</strong>
                      </button>
                      <span className={`bento-stage-pill stage-${group.company_stage}`}>
                        {group.company_stage}
                      </span>
                      {group.todos.length > 1 && (
                        <span className="bento-badge amber">{group.todos.length} 项待办</span>
                      )}
                      {group.lead_source === "cross_region" && (
                        <span className="bento-badge cloud-cross-badge">跨区线索</span>
                      )}

                      {group.primary_contact_name && (
                        <button
                          type="button"
                          className={`crm-todo-contact-copy${copiedCompanyId === group.company_id ? " is-copied" : ""}`}
                          aria-label="复制主联系人微信"
                          title={`点击复制微信搜索名：${group.primary_contact_copy || group.primary_contact_name}`}
                          onClick={(e) => {
                            e.stopPropagation();
                            const copyVal = (
                              group.primary_contact_copy || group.primary_contact_name
                            ).trim();
                            if (!copyVal) return;
                            void copyTextToClipboard(copyVal);
                            setCopiedCompanyId(group.company_id);
                            if (copyTimerRef.current) window.clearTimeout(copyTimerRef.current);
                            copyTimerRef.current = window.setTimeout(
                              () => setCopiedCompanyId(null),
                              1500,
                            );
                            notify(`已复制主联系人微信「${copyVal}」`);
                          }}
                        >
                          <User size={12} />
                          <span>{group.primary_contact_name}</span>
                          {copiedCompanyId === group.company_id ? (
                            <Check size={11} />
                          ) : (
                            <Copy size={11} />
                          )}
                        </button>
                      )}
                    </div>

                    {blockerSummary && (
                      <div className={`crm-blocker-pill type-${group.blocker_type || "other"}`}>
                        <AlertCircle size={12} />
                        <span>卡点：{blockerSummary}</span>
                      </div>
                    )}
                  </header>

                  <div className="crm-company-todo-sublist">
                    {group.todos.map((td) => {
                      const busy = mutatingTodoId === td.todo_id;
                      const noteOpen = noteOpenTodoId === td.todo_id;
                      const checked = selectedTodoIds.has(td.todo_id);
                      return (
                        <div
                          key={td.todo_id}
                          data-todo-id={td.todo_id}
                          className={`crm-company-todo-subrow${checked ? " is-checked" : ""}${td.is_scheduled ? " is-scheduled" : ""}`}
                        >
                          <div className="bento-todo-card-main">
                            <div className="bento-todo-meta-row is-subtodo-meta">
                              {batchMode && (
                                <input
                                  type="checkbox"
                                  checked={checked}
                                  aria-label={`选择待办 ${td.title}`}
                                  onChange={(e) => {
                                    const nextChecked = e.target.checked;
                                    setSelectedTodoIds((prev) => {
                                      const next = new Set(prev);
                                      if (nextChecked) next.add(td.todo_id);
                                      else next.delete(td.todo_id);
                                      return next;
                                    });
                                  }}
                                />
                              )}
                              <span className="bento-badge">
                                {KIND_LABELS[td.kind] || "跟进"}
                              </span>
                              {td.due_date && (
                                <span
                                  className={`bento-meta-text${td.is_overdue ? " is-overdue" : td.is_scheduled ? " is-future" : ""}`}
                                >
                                  <CalendarClock size={12} /> {td.due_date}
                                </span>
                              )}
                              {td.contact_name &&
                                td.contact_name !== group.primary_contact_name && (
                                  <span className="bento-meta-text">对接：{td.contact_name}</span>
                                )}
                            </div>

                            <h3 className="bento-todo-title">{td.title}</h3>

                            {td.reason && (
                              <p className="bento-todo-reason">
                                <Sparkles size={13} />
                                <span>{td.reason}</span>
                              </p>
                            )}

                            {td.evidence_snippet && (
                              <div className="bento-todo-quote">
                                <span className="bento-quote-author">
                                  {td.evidence_snippet.sender_name}（
                                  {td.evidence_snippet.source_title}）：
                                </span>
                                <span className="bento-quote-body">
                                  “{td.evidence_snippet.text}”
                                </span>
                              </div>
                            )}

                            {noteOpen && (
                              <div className="bento-todo-note-bar">
                                <input
                                  type="text"
                                  value={noteInputByTodo[td.todo_id] || ""}
                                  onChange={(e) =>
                                    setNoteInputByTodo((prev) => ({
                                      ...prev,
                                      [td.todo_id]: e.target.value,
                                    }))
                                  }
                                  placeholder="记录一句跟进结论（Agent 将读取流水安排后续节奏）…"
                                />
                                <button
                                  type="button"
                                  className="bento-btn primary sm"
                                  disabled={busy}
                                  onClick={() =>
                                    void patchTodo(
                                      td,
                                      {
                                        status: "done",
                                        completion_note: noteInputByTodo[td.todo_id] || "",
                                      },
                                      `已完成「${td.company_name}」待办`,
                                    )
                                  }
                                >
                                  确认完成
                                </button>
                                <button
                                  type="button"
                                  className="bento-btn ghost sm"
                                  onClick={() => setNoteOpenTodoId(null)}
                                >
                                  取消
                                </button>
                              </div>
                            )}
                          </div>

                          <div className="bento-todo-card-actions is-split">
                            <div className="crm-todo-actions-primary">
                              <button
                                type="button"
                                className="bento-btn ghost sm"
                                data-chat-drawer-trigger="true"
                                onClick={() => {
                                  const seq = ++jumpSeqRef.current;
                                  const target = td.evidence_snippet
                                    ? {
                                        day: td.evidence_snippet.day,
                                        messageId: td.evidence_snippet.message_id,
                                        seq,
                                      }
                                    : null;
                                  onPreviewEvidence(td.company_id, td.company_name, target);
                                }}
                              >
                                <MessageSquare size={13} />
                                <span>看上下文</span>
                              </button>
                              <button
                                type="button"
                                className="bento-btn solid-ok sm"
                                disabled={busy}
                                onClick={() =>
                                  void patchTodo(
                                    td,
                                    { status: "done" },
                                    `已完成「${td.company_name}」待办`,
                                  )
                                }
                              >
                                <Check size={13} />
                                <span>完成</span>
                              </button>
                              <button
                                type="button"
                                className="bento-btn ghost sm"
                                disabled={busy}
                                onClick={() => setNoteOpenTodoId(noteOpen ? null : td.todo_id)}
                              >
                                记结果
                              </button>
                              {!(
                                td.kind === "campaign" && td.followup_mode === "price_card_pool"
                              ) && (
                                <button
                                  type="button"
                                  className="bento-btn ghost sm"
                                  disabled={busy}
                                  title="完结当前待办并归入待价卡池，下次发布新价卡时统一触达"
                                  onClick={() =>
                                    void patchTodo(
                                      td,
                                      { park_price_card: true },
                                      `已将「${td.company_name}」转入待价卡更新池`,
                                    )
                                  }
                                >
                                  等价卡
                                </button>
                              )}
                            </div>

                            <div className="crm-todo-actions-secondary">
                              <span className="crm-todo-snooze-label">顺延</span>
                              <button
                                type="button"
                                className="bento-btn ghost xs"
                                disabled={busy}
                                onClick={() =>
                                  void patchTodo(
                                    td,
                                    { due_date: addDaysIso(todayIso, 1) },
                                    `已顺延「${td.company_name}」至明天`,
                                  )
                                }
                              >
                                明天
                              </button>
                              <button
                                type="button"
                                className="bento-btn ghost xs"
                                disabled={busy}
                                onClick={() =>
                                  void patchTodo(
                                    td,
                                    { due_date: addDaysIso(todayIso, 3) },
                                    `已顺延「${td.company_name}」至 3 天后`,
                                  )
                                }
                              >
                                3天后
                              </button>
                              <button
                                type="button"
                                className="bento-btn ghost xs"
                                disabled={busy}
                                onClick={() =>
                                  void patchTodo(
                                    td,
                                    { due_date: addDaysIso(todayIso, 7) },
                                    `已顺延「${td.company_name}」至下周`,
                                  )
                                }
                              >
                                下周
                              </button>
                              <span className="crm-todo-actions-sep" aria-hidden="true" />
                              <button
                                type="button"
                                className="bento-btn subtle xs"
                                disabled={busy}
                                onClick={() =>
                                  void patchTodo(
                                    td,
                                    { status: "dismissed" },
                                    `已忽略「${td.company_name}」待办`,
                                  )
                                }
                              >
                                忽略
                              </button>
                            </div>
                          </div>
                        </div>
                      );
                    })}
                  </div>
                </article>
              );
            })}
          </div>
        )}
      </div>

      {priceCardModalOpen && (() => {
        const newlyEligible = priceCardPreview?.eligible_count ?? 0;
        const alreadyPushed = priceCardPreview?.already_pushed_count ?? 0;
        const effectivePushCount = priceCardRefreshExisting ? newlyEligible + alreadyPushed : newlyEligible;
        return (
          <div
            className="bento-modal-backdrop"
            onMouseDown={(e) => {
              if (e.target === e.currentTarget) setPriceCardModalOpen(false);
            }}
          >
            <div
              className="bento-modal-card"
              role="dialog"
              aria-modal="true"
              aria-label="价卡更新推进"
            >
              <header className="bento-modal-head">
                <h3>价卡更新推进 · 未转化商家全量触达</h3>
                <button
                  type="button"
                  className="bento-icon-btn"
                  aria-label="关闭价卡推进弹窗"
                  onClick={() => setPriceCardModalOpen(false)}
                >
                  <X size={16} />
                </button>
              </header>
              <div className="bento-modal-body">
                <p className="bento-asset-sub" style={{ margin: 0 }}>
                  对尚未发起价卡触达的未转化商家一键生成待办并附带历史卡点；已经在「破冰与触达」列表中的待办默认不重复生成。
                </p>

                <div className="crm-campaign-stats-grid" aria-label="推进覆盖范围统计">
                  <div className="crm-campaign-stat-box is-primary">
                    <span>本次可生成</span>
                    <strong>{priceCardPreviewLoading ? "…" : effectivePushCount}</strong>
                  </div>
                  <div className="crm-campaign-stat-box">
                    <span>已在触达列表中</span>
                    <strong>{priceCardPreviewLoading ? "…" : alreadyPushed}</strong>
                  </div>
                  <div className="crm-campaign-stat-box">
                    <span>活跃促单跳过</span>
                    <strong>
                      {priceCardPreviewLoading ? "…" : (priceCardPreview?.skipped_active_count ?? 0)}
                    </strong>
                  </div>
                </div>

                {alreadyPushed > 0 && (
                  <label className="crm-campaign-overwrite-check">
                    <input
                      type="checkbox"
                      checked={priceCardRefreshExisting}
                      onChange={(e) => setPriceCardRefreshExisting(e.target.checked)}
                    />
                    <span>
                      新一期价卡已出，同时覆盖更新已在「破冰与触达」中的 {alreadyPushed} 条待办标题
                    </span>
                  </label>
                )}

                <label className="bento-field">
                  <span>本次价卡更新亮点（选填，将展示在待办标题中）</span>
                  <input
                    type="text"
                    value={priceCardNote}
                    onChange={(e) => setPriceCardNote(e.target.value)}
                    placeholder="如：12月下旬德国卡航特价 14.2/kg 包税"
                    autoFocus
                  />
                </label>
              </div>
              <footer className="bento-modal-foot">
                <button
                  type="button"
                  className="bento-btn ghost"
                  onClick={() => setPriceCardModalOpen(false)}
                >
                  取消
                </button>
                <button
                  type="button"
                  className="bento-btn primary"
                  disabled={
                    priceCardPushing ||
                    priceCardPreviewLoading ||
                    effectivePushCount === 0
                  }
                  onClick={() => void handlePriceCardPush()}
                >
                  <Megaphone size={14} />
                  <span>
                    {priceCardPushing
                      ? "正在生成…"
                      : effectivePushCount === 0
                        ? "当前均已在触达或跟进中"
                        : `确认生成价卡待办 (${effectivePushCount})`}
                  </span>
                </button>
              </footer>
            </div>
          </div>
        );
      })()}
    </section>
  );
}
