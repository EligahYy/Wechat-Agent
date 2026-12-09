import { useEffect, useMemo, useRef, useState } from "react";
import { AnimatePresence, motion } from "motion/react";
import {
  ArrowRight,
  Ban,
  CalendarClock,
  Check,
  CheckCircle2,
  Clock,
  Copy,
  FileText,
  Lock,
  MessageSquare,
  PauseCircle,
  RefreshCw,
  Search,
  StickyNote,
  UserCheck,
} from "lucide-react";
import { request, messageFor } from "../../api/client";
import type {
  AppSettings,
  Role,
  RoleUpdate,
  V2FollowUpLog,
  V2MerchantCard,
  V2MerchantList,
  V2Stage,
} from "../../api/types";
import { MessageBrowser } from "../messages/MessageBrowser";

const PIPELINE_STAGES: V2Stage[] = [
  "待破冰",
  "需求沟通",
  "询价中",
  "方案对接",
  "备货中",
];

const STAGES: V2Stage[] = [...PIPELINE_STAGES, "暂缓", "无效"];

const ROLE_LABELS: Record<Role, string> = {
  merchant: "商家",
  provider: "服务商/货代",
  platform: "平台",
  unknown: "非业务",
};

const SPRING_PILL = { type: "spring" as const, stiffness: 500, damping: 38, mass: 0.7 };

function offsetDate(days: number): string {
  const d = new Date();
  d.setDate(d.getDate() + days);
  const y = d.getFullYear();
  const m = String(d.getMonth() + 1).padStart(2, "0");
  const day = String(d.getDate()).padStart(2, "0");
  return `${y}-${m}-${day}`;
}

function formatShortTime(iso: string | null): string {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso.slice(0, 16);
  const m = String(d.getMonth() + 1).padStart(2, "0");
  const day = String(d.getDate()).padStart(2, "0");
  const hh = String(d.getHours()).padStart(2, "0");
  const mm = String(d.getMinutes()).padStart(2, "0");
  return `${m}-${day} ${hh}:${mm}`;
}

function priorityClass(priority: number): string {
  if (priority === 0) return "ag-pill p0";
  if (priority === 1) return "ag-pill p1";
  if (priority === 2) return "ag-pill p2";
  return "ag-pill p3";
}

function dotClass(priority: number): string {
  if (priority === 0) return "ag-dot p0";
  if (priority === 1) return "ag-dot p1";
  if (priority === 2) return "ag-dot p2";
  return "ag-dot p3";
}

export function V2WorkspacePage({
  settings,
  revision,
  notify,
}: {
  settings: AppSettings;
  revision: number;
  notify: (text: string) => void;
}) {
  const account = settings.account_id;
  const [stage, setStage] = useState<"due" | "all" | V2Stage>("all");
  const [query, setQuery] = useState("");
  const [data, setData] = useState<V2MerchantList | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [reload, setReload] = useState(0);

  const [activeId, setActiveId] = useState<string | null>(null);
  const [inspectorTab, setInspectorTab] = useState<"action" | "messages" | "notes">("action");
  const [messagesMountedFor, setMessagesMountedFor] = useState<string | null>(null);
  const [refreshingId, setRefreshingId] = useState<string | null>(null);
  const [batchBusy, setBatchBusy] = useState(false);

  const [nextDateInput, setNextDateInput] = useState("");
  const [nextActionInput, setNextActionInput] = useState("");
  const [logNoteInput, setLogNoteInput] = useState("");
  const [submittingFollowUp, setSubmittingFollowUp] = useState(false);
  const [savingPlan, setSavingPlan] = useState(false);
  const [logs, setLogs] = useState<V2FollowUpLog[]>([]);
  const [logsBusy, setLogsBusy] = useState(false);
  const [logsReload, setLogsReload] = useState(0);

  const [noteInput, setNoteInput] = useState("");
  const [trackingInput, setTrackingInput] = useState("");
  const [savingNotes, setSavingNotes] = useState(false);

  const seq = useRef(0);

  useEffect(() => {
    if (!account) return;
    const id = ++seq.current;
    const controller = new AbortController();
    setBusy(true);
    const params = new URLSearchParams({
      account_id: account,
      stage: "everything",
    });
    request<V2MerchantList>(`/api/v2/merchants?${params}`, {
      signal: controller.signal,
    })
      .then((result) => {
        if (id !== seq.current) return;
        setData(result);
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
    return () => {
      controller.abort();
    };
  }, [account, revision, reload]);

  const items = useMemo(() => {
    const allItems = data?.items || [];
    const needle = query.trim().toLowerCase();
    return allItems.filter((item) => {
      if (stage === "due") {
        if (item.stage === "暂缓" || item.stage === "无效" || item.follow_up_priority !== 0) {
          return false;
        }
      } else if (stage === "all") {
        if ((item.stage === "暂缓" || item.stage === "无效") && !needle) {
          return false;
        }
      } else if (item.stage !== stage) {
        return false;
      }
      if (needle) {
        return (
          (item.display_name || "").toLowerCase().includes(needle) ||
          (item.goods_summary || "").toLowerCase().includes(needle) ||
          (item.blocker || "").toLowerCase().includes(needle) ||
          (item.next_action || "").toLowerCase().includes(needle)
        );
      }
      return true;
    });
  }, [data, stage, query]);

  useEffect(() => {
    setActiveId((prev) => {
      if (prev && items.some((item) => item.contact_id === prev)) {
        return prev;
      }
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
    setLogNoteInput("");
  }, [selected?.contact_id]);

  useEffect(() => {
    if (!selected) return;
    setNoteInput(selected.manual_note || "");
    setTrackingInput(selected.tracking_numbers || "");
    setNextDateInput(selected.next_follow_up_at || "");
    setNextActionInput(selected.next_action || "");
  }, [
    selected?.contact_id,
    selected?.next_follow_up_at,
    selected?.next_action,
    selected?.manual_note,
    selected?.tracking_numbers,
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
        if (!controller.signal.aborted) {
          setLogs(res.items || []);
        }
      })
      .catch(() => {
        if (!controller.signal.aborted) {
          setLogs([]);
        }
      })
      .finally(() => {
        if (!controller.signal.aborted) {
          setLogsBusy(false);
        }
      });
    return () => controller.abort();
  }, [account, selected?.contact_id, logsReload]);

  const copyText = async (text: string, tip: string) => {
    try {
      await navigator.clipboard.writeText(text);
      notify(tip);
    } catch {
      notify("复制失败，请检查剪贴板权限");
    }
  };

  const changeStage = async (merchant: V2MerchantCard, nextStage: V2Stage) => {
    if (!account || merchant.stage === nextStage) return;
    try {
      await request<V2MerchantCard>(
        `/api/v2/merchants/${encodeURIComponent(merchant.contact_id)}`,
        {
          method: "PATCH",
          body: JSON.stringify({
            account_id: account,
            stage: nextStage,
            stage_locked: true,
          }),
        },
      );
      notify(
        nextStage === "无效" || nextStage === "暂缓"
          ? `已将 ${merchant.display_name} 移入「${nextStage}」`
          : `已切换为「${nextStage}」并锁定`,
      );
      setReload((v) => v + 1);
      setLogsReload((v) => v + 1);
    } catch (reason) {
      notify(messageFor(reason));
    }
  };

  const changeRole = async (merchant: V2MerchantCard, nextRole: Role) => {
    if (!account || merchant.role === nextRole) return;
    try {
      await request<RoleUpdate>("/api/contacts/roles", {
        method: "PATCH",
        body: JSON.stringify({
          account_id: account,
          role: nextRole,
          items: [
            {
              key: { account_id: account, contact_id: merchant.contact_id },
              expected_version: merchant.role_version,
            },
          ],
        }),
      });
      notify(`已将 ${merchant.display_name} 身份改为「${ROLE_LABELS[nextRole]}」并移出必催队列`);
      setReload((v) => v + 1);
    } catch (reason) {
      notify(messageFor(reason));
    }
  };

  const refreshOne = async (merchant: V2MerchantCard) => {
    if (!account || refreshingId) return;
    setRefreshingId(merchant.contact_id);
    try {
      await request<V2MerchantCard>(
        `/api/v2/merchants/${encodeURIComponent(merchant.contact_id)}/refresh`,
        {
          method: "POST",
          body: JSON.stringify({ account_id: account }),
        },
      );
      notify(`已更新 ${merchant.display_name} 的跟进卡片`);
      setReload((v) => v + 1);
    } catch (reason) {
      notify(messageFor(reason));
    } finally {
      setRefreshingId(null);
    }
  };

  const refreshTopBatch = async () => {
    if (!account || batchBusy || !items.length) return;
    const targets = items.slice(0, 10).map((item) => item.contact_id);
    setBatchBusy(true);
    try {
      const res = await request<{
        updated: string[];
        failed: { contact_id: string; reason: string }[];
      }>("/api/v2/merchants/refresh-batch", {
        method: "POST",
        body: JSON.stringify({ account_id: account, contact_ids: targets }),
      });
      const firstErr = res.failed[0]?.reason ? `（${res.failed[0].reason}）` : "";
      notify(
        `批量刷新完成：成功 ${res.updated.length} 个${res.failed.length ? `，失败 ${res.failed.length} 个${firstErr}` : ""}`,
      );
      setReload((v) => v + 1);
    } catch (reason) {
      notify(messageFor(reason));
    } finally {
      setBatchBusy(false);
    }
  };

  const saveFollowUpPlan = async () => {
    if (!account || !selected || savingPlan) return;
    setSavingPlan(true);
    try {
      await request<V2MerchantCard>(
        `/api/v2/merchants/${encodeURIComponent(selected.contact_id)}`,
        {
          method: "PATCH",
          body: JSON.stringify({
            account_id: account,
            next_follow_up_at: nextDateInput,
            next_action: nextActionInput,
          }),
        },
      );
      notify(
        nextDateInput
          ? `已设定下次跟进日期：${nextDateInput}`
          : "已更新跟进计划",
      );
      setReload((v) => v + 1);
    } catch (reason) {
      notify(messageFor(reason));
    } finally {
      setSavingPlan(false);
    }
  };

  const submitFollowUpCheckIn = async () => {
    if (!account || !selected || submittingFollowUp) return;
    setSubmittingFollowUp(true);
    try {
      await request<{ card: V2MerchantCard; log: V2FollowUpLog }>(
        `/api/v2/merchants/${encodeURIComponent(selected.contact_id)}/follow-up`,
        {
          method: "POST",
          body: JSON.stringify({
            account_id: account,
            note: logNoteInput,
            next_follow_up_at: nextDateInput,
            next_action: nextActionInput,
          }),
        },
      );
      setLogNoteInput("");
      notify(
        nextDateInput
          ? `已记录本次跟进，下次提醒：${nextDateInput}`
          : "已记录本次跟进",
      );
      setReload((v) => v + 1);
      setLogsReload((v) => v + 1);
    } catch (reason) {
      notify(messageFor(reason));
    } finally {
      setSubmittingFollowUp(false);
    }
  };

  const saveNotes = async () => {
    if (!account || !selected || savingNotes) return;
    setSavingNotes(true);
    try {
      await request<V2MerchantCard>(
        `/api/v2/merchants/${encodeURIComponent(selected.contact_id)}`,
        {
          method: "PATCH",
          body: JSON.stringify({
            account_id: account,
            manual_note: noteInput,
            tracking_numbers: trackingInput,
          }),
        },
      );
      notify("备注与单号已保存");
      setReload((v) => v + 1);
    } catch (reason) {
      notify(messageFor(reason));
    } finally {
      setSavingNotes(false);
    }
  };

  const counts = data?.funnel_counts;
  const activeTotal = counts
    ? PIPELINE_STAGES.reduce((sum, s) => sum + (counts[s] ?? 0), 0)
    : 0;
  const dueCount = data?.due_count ?? 0;

  const funnelOptions: { value: "due" | "all" | V2Stage; label: string; count: number }[] = [
    { value: "due", label: "今日必跟", count: dueCount },
    { value: "all", label: "全部活跃", count: activeTotal },
    ...STAGES.map((s) => ({ value: s, label: s, count: counts?.[s] ?? 0 })),
  ];

  const inspectorTabs = [
    { value: "action" as const, label: "跟进与推进", icon: CheckCircle2 },
    { value: "messages" as const, label: "沟通原文", icon: MessageSquare },
    { value: "notes" as const, label: "人工备注与单号", icon: StickyNote },
  ];

  const quickDates = [
    { label: "今天", value: offsetDate(0) },
    { label: "明天", value: offsetDate(1) },
    { label: "3天后", value: offsetDate(3) },
    { label: "下周", value: offsetDate(7) },
    { label: "不设日期", value: "" },
  ];

  const pipelineIndex = selected ? PIPELINE_STAGES.indexOf(selected.stage) : -1;

  const queueHeading =
    stage === "due"
      ? "今日必跟队列"
      : stage === "all"
        ? "全部活跃队列"
        : `${stage} 列表`;

  return (
    <section className="ag-workspace" aria-label="半托商家跟进控制台">
      <div className="ag-command-strip">
        <div className="ag-funnel-rail" role="tablist" aria-label="转化漏斗">
          {funnelOptions.map((opt) => {
            const active = stage === opt.value;
            return (
              <button
                key={opt.value}
                type="button"
                role="tab"
                aria-selected={active}
                className={`ag-stage-tab${active ? " active" : ""}${opt.value === "due" && opt.count > 0 ? " has-due" : ""}`}
                onClick={() => setStage(opt.value)}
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
          <label className="ag-search">
            <Search size={15} />
            <input
              type="search"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="搜索商家、货品、卡点或下一步…"
            />
          </label>
          <button
            type="button"
            className="ag-btn ghost"
            disabled={!account || batchBusy || !items.length}
            onClick={() => void refreshTopBatch()}
          >
            <RefreshCw size={14} className={batchBusy ? "spin" : ""} />
            {batchBusy ? "刷新中…" : "批量刷新 Top10"}
          </button>
        </div>
      </div>

      {error && (
        <div className="error-banner" role="alert">
          <span>{error}</span>
          <button className="text-button" onClick={() => setReload((v) => v + 1)}>
            重试
          </button>
        </div>
      )}

      <div className="ag-split">
        <aside className="ag-queue-pane" aria-label="商家跟进队列">
          <div className="ag-pane-caption">
            <span>{queueHeading}</span>
            <em>{items.length} 位商家</em>
          </div>

          {busy && !data ? (
            <div className="ag-empty">
              <RefreshCw size={20} className="spin" />
              <span>正在加载队列…</span>
            </div>
          ) : !items.length ? (
            <div className="ag-empty">
              <FileText size={22} />
              <strong>暂无符合条件的商家</strong>
              <p>可切换顶部漏斗阶段，或点击右上角“同步微信消息”拉取最新微信消息。</p>
            </div>
          ) : (
            <div className="ag-queue-list">
              {items.map((m) => {
                const isSelected = m.contact_id === selected?.contact_id;
                return (
                  <button
                    key={m.contact_id}
                    type="button"
                    className={`ag-queue-card${isSelected ? " selected" : ""}`}
                    onClick={() => setActiveId(m.contact_id)}
                  >
                    <div className="ag-queue-top">
                      <span className={dotClass(m.follow_up_priority)} />
                      <strong className="ag-queue-name">{m.display_name}</strong>
                      <span className={priorityClass(m.follow_up_priority)}>
                        {m.follow_up_badge}
                      </span>
                    </div>
                    <p className="ag-queue-preview">
                      {m.next_action
                        ? `下一步：${m.next_action}`
                        : m.blocker
                          ? `卡点：${m.blocker}`
                          : m.summary || "点击右侧 AI 刷新提取近期沟通"}
                    </p>
                    <div className="ag-queue-foot">
                      <span className="ag-mini-stage">
                        {m.stage}
                        {m.stage_locked && <Lock size={10} />}
                      </span>
                      {m.next_follow_up_at && (
                        <span className="ag-mini-date">
                          <CalendarClock size={10} />
                          {m.next_follow_up_at.slice(5)}
                        </span>
                      )}
                      {m.suggested_role !== "merchant" && (
                        <span className="ag-role-warn">疑似非商家</span>
                      )}
                      {m.goods_summary && (
                        <span className="ag-mini-meta">{m.goods_summary}</span>
                      )}
                    </div>
                  </button>
                );
              })}
            </div>
          )}
        </aside>

        <section className="ag-inspector-pane" aria-label="商家跟进状态工作区">
          {!selected || !account ? (
            <div className="ag-empty tall">
              <CheckCircle2 size={24} />
              <strong>从左侧选择一位商家开始跟进</strong>
              <p>选中后可推进转化阶段、设定下次跟进排期，并记录完整的跟进流水。</p>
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
                    <h2>{selected.display_name}</h2>
                    <span className={priorityClass(selected.follow_up_priority)}>
                      {selected.follow_up_badge}
                    </span>
                  </div>
                  <div className="ag-inspector-actions">
                    <div className="ag-stage-picker" title="快捷修改联系人身份">
                      <UserCheck size={13} className="ag-lock" />
                      <select
                        aria-label="联系人身份"
                        value={selected.role}
                        onChange={(e) =>
                          void changeRole(selected, e.target.value as Role)
                        }
                      >
                        {(Object.entries(ROLE_LABELS) as [Role, string][]).map(
                          ([val, lbl]) => (
                            <option key={val} value={val}>
                              {lbl}
                            </option>
                          ),
                        )}
                      </select>
                    </div>

                    {selected.stage !== "暂缓" && (
                      <button
                        type="button"
                        className="ag-btn ghost"
                        title="移入暂缓，暂停主动催单"
                        onClick={() => void changeStage(selected, "暂缓")}
                      >
                        <PauseCircle size={13} />
                        暂缓
                      </button>
                    )}

                    {selected.stage !== "无效" && (
                      <button
                        type="button"
                        className="ag-btn ghost"
                        title="标记为无效并移出活跃队列"
                        onClick={() => void changeStage(selected, "无效")}
                      >
                        <Ban size={13} />
                        无效
                      </button>
                    )}

                    <button
                      type="button"
                      className="ag-btn ghost"
                      onClick={() =>
                        void copyText(selected.copy_name, "已复制微信名称")
                      }
                    >
                      <Copy size={14} />
                      复制微信名
                    </button>
                    <button
                      type="button"
                      className="ag-btn ghost"
                      disabled={refreshingId === selected.contact_id}
                      onClick={() => void refreshOne(selected)}
                    >
                      <RefreshCw
                        size={14}
                        className={
                          refreshingId === selected.contact_id ? "spin" : ""
                        }
                      />
                      AI 刷新
                    </button>
                  </div>
                </header>

                {selected.suggested_role !== "merchant" && (
                  <div className="ag-role-banner" role="status">
                    <span>
                      <strong>AI 辅助身份判断：</strong>
                      该联系人疑似「{ROLE_LABELS[selected.suggested_role] || selected.suggested_role}」
                      {selected.role_reason ? `（${selected.role_reason}）` : ""}
                    </span>
                    <button
                      type="button"
                      className="ag-btn solid"
                      onClick={() => void changeRole(selected, selected.suggested_role)}
                    >
                      一键改身份并移出队列
                    </button>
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

                {inspectorTab === "action" && (
                  <div className="ag-inspector-body">
                    {/* 5步转化阶段可视化推进条 */}
                    <div className="ag-stepper-card">
                      <div className="ag-stepper-head">
                        <strong>转化阶段推进</strong>
                        <span className="ag-stepper-meta">
                          {selected.stage === "暂缓" || selected.stage === "无效"
                            ? `当前已归入「${selected.stage}」，点击下方任一阶段可重新激活`
                            : selected.stage_locked
                              ? "已人工锁定（AI 刷新不会覆盖）"
                              : "点击任一阶段即可一键推进并锁定"}
                        </span>
                      </div>
                      <div className="ag-stepper-track" role="group" aria-label="转化阶段">
                        {PIPELINE_STAGES.map((s, idx) => {
                          const isCurrent = selected.stage === s;
                          const isPassed = pipelineIndex > idx;
                          return (
                            <button
                              key={s}
                              type="button"
                              className={`ag-step-node${isCurrent ? " current" : ""}${isPassed ? " passed" : ""}`}
                              onClick={() => void changeStage(selected, s)}
                            >
                              <span className="ag-step-idx">
                                {isPassed ? <Check size={11} /> : idx + 1}
                              </span>
                              <span>{s}</span>
                            </button>
                          );
                        })}
                      </div>
                    </div>

                    <div className="ag-bento-grid">
                      <div className="ag-bento-card highlight">
                        <span>当前最大卡点</span>
                        <p>{selected.blocker || "暂无明显卡点"}</p>
                      </div>
                      <div className="ag-bento-card">
                        <span>目的国 / 渠道与报价</span>
                        <p>{selected.route_quote || "暂未提及"}</p>
                      </div>
                      <div className="ag-bento-card">
                        <span>货品与货量</span>
                        <p>{selected.goods_summary || "暂未提及"}</p>
                      </div>
                      <div className="ag-bento-card">
                        <span>近期沟通摘要</span>
                        <p>{selected.summary || "暂未生成摘要，点击右上角 AI 刷新"}</p>
                      </div>
                    </div>

                    {selected.evidence_snippets && selected.evidence_snippets.length > 0 && (
                      <div className="ag-evidence-card">
                        <div className="ag-evidence-head">
                          <FileText size={13} />
                          <strong>AI 判断依据（原话溯源）</strong>
                        </div>
                        <ul className="ag-evidence-list">
                          {selected.evidence_snippets.map((ev) => (
                            <li key={ev.message_id} className="ag-evidence-item">
                              <span className="ag-evidence-who">{ev.sender_label}</span>
                              <span className="ag-evidence-text">{ev.text}</span>
                              <time className="ag-evidence-time">{formatShortTime(ev.sent_at)}</time>
                            </li>
                          ))}
                        </ul>
                      </div>
                    )}

                    {/* 跟进打卡与排期工作区 */}
                    <div className="ag-followup-studio">
                      <div className="ag-followup-head">
                        <div className="ag-followup-title">
                          <CalendarClock size={15} />
                          <strong>跟进打卡与下次排期</strong>
                        </div>
                        <span className="ag-hint">
                          {selected.last_followed_at
                            ? `上次跟进：${formatShortTime(selected.last_followed_at)}`
                            : "尚未记录人工跟进"}
                        </span>
                      </div>

                      <div className="ag-schedule-row">
                        <div className="ag-quick-dates">
                          {quickDates.map((d) => (
                            <button
                              key={d.label}
                              type="button"
                              className={`ag-date-pill${nextDateInput === d.value ? " active" : ""}`}
                              onClick={() => setNextDateInput(d.value)}
                            >
                              {d.label}
                            </button>
                          ))}
                        </div>
                        <input
                          type="date"
                          className="ag-date-input"
                          aria-label="自定义下次跟进日期"
                          value={nextDateInput}
                          onChange={(e) => setNextDateInput(e.target.value)}
                        />
                      </div>

                      <div className="ag-followup-fields">
                        <input
                          type="text"
                          className="ag-field-input"
                          value={nextActionInput}
                          onChange={(e) => setNextActionInput(e.target.value)}
                          placeholder="下一步动作（如：周四核对装箱单与海派截单时间）"
                        />
                        <textarea
                          className="ag-field-textarea"
                          rows={2}
                          value={logNoteInput}
                          onChange={(e) => setLogNoteInput(e.target.value)}
                          placeholder="本次跟进结果（如：已发德国海外仓报价，等老板内部对比后周三回复）"
                        />
                      </div>

                      <div className="ag-followup-foot">
                        <span className="ag-hint">
                          设定未来日期后会自动移出今日紧急队列，到期日自动置顶提醒
                        </span>
                        <div className="ag-followup-btns">
                          <button
                            type="button"
                            className="ag-btn ghost"
                            disabled={savingPlan || submittingFollowUp}
                            onClick={() => void saveFollowUpPlan()}
                          >
                            {savingPlan ? "保存中…" : "仅保存排期"}
                          </button>
                          <button
                            type="button"
                            className="ag-btn solid"
                            disabled={submittingFollowUp || savingPlan}
                            onClick={() => void submitFollowUpCheckIn()}
                          >
                            <Check size={14} />
                            {submittingFollowUp ? "提交中…" : "完成本次跟进"}
                          </button>
                        </div>
                      </div>
                    </div>

                    {/* 跟进历史时间轴 */}
                    <div className="ag-timeline-card">
                      <div className="ag-timeline-head">
                        <Clock size={14} />
                        <strong>跟进记录时间轴</strong>
                        <span className="ag-hint">{logs.length} 条记录</span>
                      </div>

                      {logsBusy && !logs.length ? (
                        <p className="ag-timeline-empty">正在加载跟进记录…</p>
                      ) : !logs.length ? (
                        <p className="ag-timeline-empty">
                          暂无跟进记录。推进阶段或点击上方“完成本次跟进”后，这里会自动沉淀完整轨迹。
                        </p>
                      ) : (
                        <ol className="ag-timeline-list">
                          {logs.map((log) => (
                            <li key={log.id} className="ag-timeline-item">
                              <div className="ag-timeline-meta">
                                <span
                                  className={`ag-log-tag ${log.action_type === "stage_change" ? "stage" : "checkin"}`}
                                >
                                  {log.action_type === "stage_change"
                                    ? "阶段变更"
                                    : log.action_type === "note"
                                      ? "人工备注"
                                      : "跟进打卡"}
                                </span>
                                {log.stage_before &&
                                  log.stage_after &&
                                  log.stage_before !== log.stage_after && (
                                    <span className="ag-log-transition">
                                      {log.stage_before}
                                      <ArrowRight size={11} />
                                      {log.stage_after}
                                    </span>
                                  )}
                                {log.next_follow_up_at && (
                                  <span className="ag-log-next">
                                    下次：{log.next_follow_up_at}
                                  </span>
                                )}
                                <time className="ag-log-time">
                                  {formatShortTime(log.created_at)}
                                </time>
                              </div>
                              {log.note && (
                                <p className="ag-timeline-note">{log.note}</p>
                              )}
                            </li>
                          ))}
                        </ol>
                      )}
                    </div>
                  </div>
                )}

                {(inspectorTab === "messages" ||
                  messagesMountedFor === selected.contact_id) && (
                  <div
                    className="ag-inspector-messages"
                    hidden={inspectorTab !== "messages"}
                  >
                    <MessageBrowser
                      key={`${account}:${selected.contact_id}`}
                      contact={{
                        account_id: account,
                        contact_id: selected.contact_id,
                      }}
                      revision={revision}
                      visible={inspectorTab === "messages"}
                    />
                  </div>
                )}

                {inspectorTab === "notes" && (
                  <div className="ag-inspector-body">
                    <div className="ag-notes-panel">
                      <label>
                        <span>人工备注（AI 刷新永不覆盖）</span>
                        <textarea
                          rows={5}
                          value={noteInput}
                          onChange={(e) => setNoteInput(e.target.value)}
                          placeholder="记录老板偏好、账期要求、关键决策人或线下约见结论…"
                        />
                      </label>
                      <label>
                        <span>人工单号 / 柜号</span>
                        <input
                          type="text"
                          value={trackingInput}
                          onChange={(e) => setTrackingInput(e.target.value)}
                          placeholder="多个单号用逗号分隔"
                        />
                      </label>
                      <div className="ag-notes-foot">
                        <button
                          type="button"
                          className="ag-btn solid"
                          disabled={savingNotes}
                          onClick={() => void saveNotes()}
                        >
                          {savingNotes ? "保存中…" : "保存人工信息"}
                        </button>
                      </div>
                    </div>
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
