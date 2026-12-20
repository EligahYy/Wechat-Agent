import { motion } from "motion/react";
import { useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";
import {
  Building2,
  CalendarClock,
  Check,
  CheckCircle2,
  CheckSquare,
  ListTodo,
  MessageSquare,
  RefreshCw,
  Search,
  Sparkles,
  Trash2,
  User,
} from "lucide-react";
import { messageFor, request } from "../../api/client";
import type {
  AppSettings,
  V2TodoFeedItem,
  V2TodosFeedResponse,
} from "../../api/types";
import type { MessageJumpTarget } from "../messages/MessageBrowser";
import { beijingTodayIso } from "./beijingTime";

export type TodoScenarioTab = "immediate" | "deal" | "icebreak" | "all";

export type TodoOverviewViewState = {
  activeTab: TodoScenarioTab;
  userPickedTab: boolean;
  query: string;
  scrollY: number;
  anchorCompanyId: string | null;
  steppedInDetail: boolean;
  cachedFeed: V2TodosFeedResponse | null;
};

const TAB_META: {
  key: TodoScenarioTab;
  label: string;
  subtitle: string;
  tone: string;
}[] = [
  {
    key: "immediate",
    label: "待回复 / 紧急",
    subtitle: "客户询问尚未回复、催服务商报价或已到期人工待办",
    tone: "urgent",
  },
  {
    key: "deal",
    label: "报价与核单",
    subtitle: "已发报价促成锁舱及备货意向核对 EU-FH 平台发货单",
    tone: "active",
  },
  {
    key: "icebreak",
    label: "新客破冰",
    subtitle: "新建联商家摸底及存量初始化破冰池（支持批量忽略清理）",
    tone: "calm",
  },
  {
    key: "all",
    label: "全部",
    subtitle: "当前所有未完成跟进待办汇总",
    tone: "amber",
  },
];

const KIND_LABELS: Record<string, string> = {
  reply_inquiry: "待回消息",
  chase_provider: "催服务商",
  follow_quote: "报价促单",
  verify_intent: "意向核单",
  icebreak: "新客破冰",
  campaign: "价格触达",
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
  if (tab === "deal") return item.bucket === "quoting" || item.bucket === "verify";
  return item.bucket === "planned";
}

export function WorkspaceOverviewPage({
  settings,
  revision,
  viewState,
  onViewStateChange,
  onOpenCompany,
  onPreviewEvidence,
  onCloseEvidence,
  autoSyncControl,
  notify,
}: {
  settings: AppSettings;
  revision: number;
  viewState?: TodoOverviewViewState;
  onViewStateChange?: (patch: Partial<TodoOverviewViewState>) => void;
  onOpenCompany: (companyId: string, queueIds?: string[]) => void;
  onPreviewEvidence: (companyId: string, companyName: string, target: MessageJumpTarget | null) => void;
  onCloseEvidence?: () => void;
  autoSyncControl?: ReactNode;
  notify: (text: string) => void;
}) {
  const account = settings.account_id;
  const [todosFeed, setTodosFeed] = useState<V2TodosFeedResponse | null>(
    viewState?.cachedFeed ?? null,
  );
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [reload, setReload] = useState(0);

  const [activeTab, setActiveTab] = useState<TodoScenarioTab>(
    viewState?.activeTab ?? "immediate",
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

  const jumpSeqRef = useRef(0);
  const prevAccountRef = useRef(account);

  useEffect(() => {
    if (prevAccountRef.current !== account) {
      prevAccountRef.current = account;
      userPickedTabRef.current = false;
      restoredScrollRef.current = false;
      setTodosFeed(null);
      setActiveTab("immediate");
      setQuery("");
    }
  }, [account]);

  useEffect(() => {
    if (!account) return;
    const controller = new AbortController();
    setLoading(true);
    setError("");
    const params = new URLSearchParams({ account_id: account });
    request<V2TodosFeedResponse>(`/api/v2/todos/feed?${params}`, { signal: controller.signal })
      .then((feedRes) => {
        if (controller.signal.aborted) return;
        setTodosFeed(feedRes);
        if (!userPickedTabRef.current) {
          const c = feedRes.counts;
          const autoTab: TodoScenarioTab =
            c.immediate > 0
              ? "immediate"
              : c.quoting + c.verify > 0
                ? "deal"
                : c.planned > 0
                  ? "icebreak"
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
  }, [account, revision, reload]);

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
      `${t.company_name} ${t.title} ${t.reason} ${t.primary_contact_name} ${t.evidence_snippet?.text || ""}`
        .toLowerCase()
        .includes(needle),
    );
  }, [todosFeed, needle]);

  const tabCounts = useMemo(() => {
    const res: Record<TodoScenarioTab, number> = {
      immediate: 0,
      deal: 0,
      icebreak: 0,
      all: searchFilteredTodos.length,
    };
    for (const item of searchFilteredTodos) {
      if (item.bucket === "immediate") res.immediate += 1;
      else if (item.bucket === "quoting" || item.bucket === "verify") res.deal += 1;
      else res.icebreak += 1;
    }
    return res;
  }, [searchFilteredTodos]);

  const visibleTodos = useMemo(
    () => searchFilteredTodos.filter((t) => matchesTab(t, activeTab)),
    [searchFilteredTodos, activeTab],
  );

  const visibleSelectedIds = useMemo(() => {
    const vis = new Set(visibleTodos.map((t) => t.todo_id));
    return Array.from(selectedTodoIds).filter((id) => vis.has(id));
  }, [visibleTodos, selectedTodoIds]);

  const allVisibleSelected =
    visibleTodos.length > 0 && visibleSelectedIds.length === visibleTodos.length;

  const todoQueueCompanyIds = useMemo(
    () => Array.from(new Set(visibleTodos.map((t) => t.company_id))),
    [visibleTodos],
  );

  const todayIso = todosFeed?.today || beijingTodayIso();
  const staleCutoffIso = useMemo(() => addDaysIso(todayIso, -7), [todayIso]);

  const patchTodo = async (
    todo: V2TodoFeedItem,
    patch: { status?: "done" | "dismissed"; due_date?: string; completion_note?: string },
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
    action: "dismiss" | "done" | "snooze",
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
            : `已将 ${res.updated_count} 条待办顺延至 ${dueDate}`,
      );
    } catch (err) {
      notify(messageFor(err));
    } finally {
      setBatchBusy(false);
    }
  };

  const activeMeta = TAB_META.find((t) => t.key === activeTab) || TAB_META[0];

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
              placeholder="搜索待办、公司名、原话关键词…"
              aria-label="搜索跟进待办"
            />
          </label>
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

      <div key={activeTab} className="bento-todo-stream crm-tab-panel-enter">
        {loading && !todosFeed ? (
          <div className="bento-empty-card">
            <RefreshCw size={20} className="spin" />
            <span>正在汇总 AI 智能待办流…</span>
          </div>
        ) : searchFilteredTodos.length === 0 ? (
          <div className="bento-empty-card">
            <CheckCircle2 size={26} />
            <strong>当前跟进待办已全部清空</strong>
            <p>可点击左侧导航「公司档案」查阅客户备货台账或新增公司。</p>
          </div>
        ) : visibleTodos.length === 0 ? (
          <div className="bento-empty-card">
            <CheckCircle2 size={24} />
            <strong>「{activeMeta.label}」下暂无待办事项</strong>
            <p>可切换上方其他待办分类页签查看。</p>
          </div>
        ) : (
          <div className="bento-todo-cards">
            {visibleTodos.map((td) => {
              const busy = mutatingTodoId === td.todo_id;
              const noteOpen = noteOpenTodoId === td.todo_id;
              const checked = selectedTodoIds.has(td.todo_id);
              const isReturnAnchor = viewState?.anchorCompanyId === td.company_id;
              return (
                <article
                  key={td.todo_id}
                  data-company-id={td.company_id}
                  className={`bento-todo-card${checked ? " is-checked" : ""}${isReturnAnchor ? " is-return-anchor" : ""}`}
                >
                  <div className="bento-todo-card-main">
                    <div className="bento-todo-meta-row">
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
                            anchorCompanyId: td.company_id,
                            steppedInDetail: false,
                            cachedFeed: todosFeed,
                          });
                          onOpenCompany(td.company_id, todoQueueCompanyIds);
                        }}
                      >
                        <Building2 size={14} />
                        <strong>{td.company_name}</strong>
                      </button>
                      <span className={`bento-stage-pill stage-${td.company_stage}`}>
                        {td.company_stage}
                      </span>
                      <span className="bento-badge">
                        {KIND_LABELS[td.kind] || "跟进"}
                      </span>
                      {td.primary_contact_name && (
                        <span className="bento-meta-text">
                          <User size={12} /> {td.primary_contact_name}
                        </span>
                      )}
                      {td.due_date && (
                        <span className={`bento-meta-text${td.is_overdue ? " is-overdue" : ""}`}>
                          <CalendarClock size={12} /> {td.due_date}
                        </span>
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
                          {td.evidence_snippet.sender_name}（{td.evidence_snippet.source_title}）：
                        </span>
                        <span className="bento-quote-body">“{td.evidence_snippet.text}”</span>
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
                          placeholder="记录一句跟进结论（可选，自动沉淀到公司流水）…"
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

                  <div className="bento-todo-card-actions">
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
                    <button
                      type="button"
                      className="bento-btn ghost sm"
                      disabled={busy}
                      onClick={() =>
                        void patchTodo(
                          td,
                          { due_date: addDaysIso(todayIso, 1) },
                          "已推迟至明天",
                        )
                      }
                    >
                      明天
                    </button>
                    <button
                      type="button"
                      className="bento-btn ghost sm"
                      disabled={busy}
                      onClick={() =>
                        void patchTodo(
                          td,
                          { due_date: addDaysIso(todayIso, 3) },
                          "已推迟至3天后",
                        )
                      }
                    >
                      3天后
                    </button>
                    <button
                      type="button"
                      className="bento-btn ghost sm"
                      disabled={busy}
                      onClick={() =>
                        void patchTodo(
                          td,
                          { due_date: addDaysIso(todayIso, 7) },
                          "已推迟至下周",
                        )
                      }
                    >
                      下周
                    </button>
                    <button
                      type="button"
                      className="bento-btn subtle sm"
                      disabled={busy}
                      onClick={() =>
                        void patchTodo(td, { status: "dismissed" }, "已忽略该建议待办")
                      }
                    >
                      忽略
                    </button>
                  </div>
                </article>
              );
            })}
          </div>
        )}
      </div>
    </section>
  );
}
