import { useEffect, useMemo, useRef, useState } from "react";
import {
  ArrowUpRight,
  ChevronRight,
  Copy,
  MoreHorizontal,
  Plus,
  Sparkles,
  Trash2,
  XCircle,
} from "lucide-react";
import type {
  V2Channel,
  V2DemandEntry,
  V2DemandFilter,
  V2EvidenceSnippet,
  V2MerchantCard,
} from "../../api/types";
import { beijingOffsetDate } from "./beijingTime";
import {
  PLATFORM_CHANNELS,
  groupDemandEntriesByDate,
  inferDemandOrderStatus,
} from "./workspaceState";

const DEFAULT_VISIBLE_LIMIT = 8;

type ResolveMode = "convert" | "external" | "cancelled";

const RESOLVE_MODE_TABS: { mode: ResolveMode; label: string }[] = [
  { mode: "convert", label: "补录单号" },
  { mode: "external", label: "走了外部" },
  { mode: "cancelled", label: "取消备货" },
];

export function DemandTimelinePane({
  selected,
  entries,
  busy,
  manualNote,
  savingNotes,
  onChangeManualNote,
  onSaveNotes,
  onCreateEntry,
  onResolveEntry,
  onCleanupLegacy,
  onDeleteEntry,
  onCopyOrderNo,
  onJumpToMessage,
}: {
  selected: V2MerchantCard;
  entries: V2DemandEntry[];
  busy: boolean;
  manualNote: string;
  savingNotes: boolean;
  onChangeManualNote: (value: string) => void;
  onSaveNotes: () => void;
  onCreateEntry: (payload: {
    event_date: string;
    order_no: string;
    channel: V2Channel;
    summary: string;
  }) => Promise<boolean>;
  onResolveEntry: (
    entryId: string,
    payload: {
      action: ResolveMode;
      order_no?: string;
      resolution_note?: string;
    },
  ) => Promise<boolean>;
  onCleanupLegacy: () => Promise<void>;
  onDeleteEntry: (entryId: string) => Promise<void>;
  onCopyOrderNo: (orderNo: string) => void;
  onJumpToMessage: (snippet: V2EvidenceSnippet) => void;
}) {
  const [statusFilter, setStatusFilter] = useState<V2DemandFilter>("all");
  const [expanded, setExpanded] = useState(false);
  const [formOpen, setFormOpen] = useState(false);
  const [eventDate, setEventDate] = useState(() => beijingOffsetDate(0));
  const [orderNo, setOrderNo] = useState("");
  const [channel, setChannel] = useState<V2Channel>("海运");
  const [summary, setSummary] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [deletingId, setDeletingId] = useState<string | null>(null);
  const [cleaningLegacy, setCleaningLegacy] = useState(false);

  const [openMenuId, setOpenMenuId] = useState<string | null>(null);
  const menuContainerRef = useRef<HTMLDivElement | null>(null);

  const [resolving, setResolving] = useState<{ entryId: string; mode: ResolveMode } | null>(null);
  const [resolveOrderNo, setResolveOrderNo] = useState("");
  const [resolveNote, setResolveNote] = useState("");
  const [resolvingBusy, setResolvingBusy] = useState(false);

  useEffect(() => {
    if (!openMenuId) return;
    const onPointerDown = (ev: MouseEvent) => {
      if (menuContainerRef.current && !menuContainerRef.current.contains(ev.target as Node)) {
        setOpenMenuId(null);
      }
    };
    const onKeyDown = (ev: KeyboardEvent) => {
      if (ev.key === "Escape") setOpenMenuId(null);
    };
    document.addEventListener("mousedown", onPointerDown);
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("mousedown", onPointerDown);
      document.removeEventListener("keydown", onKeyDown);
    };
  }, [openMenuId]);

  const openResolveDrawer = (entryId: string, mode: ResolveMode) => {
    setOpenMenuId(null);
    if (resolving?.entryId === entryId && resolving.mode === mode) {
      setResolving(null);
      return;
    }
    setResolving({ entryId, mode });
    setResolveOrderNo("");
    setResolveNote("");
  };

  const counts = useMemo(() => {
    let ordered = 0;
    let unverified = 0;
    let closed = 0;
    let legacyNoise = 0;
    for (const e of entries) {
      const st = inferDemandOrderStatus(e);
      if (st === "ordered") ordered += 1;
      else if (st === "unverified_intent") unverified += 1;
      else closed += 1;
      if (
        e.source === "ai" &&
        !e.order_no &&
        e.category !== "发货批次" &&
        e.category !== "备货意向"
      ) {
        legacyNoise += 1;
      }
    }
    return { ordered, unverified, closed, legacyNoise };
  }, [entries]);

  const { groups, hiddenCount } = useMemo(
    () =>
      groupDemandEntriesByDate(
        entries,
        statusFilter,
        expanded ? undefined : DEFAULT_VISIBLE_LIMIT,
      ),
    [entries, statusFilter, expanded],
  );

  const handleSubmit = async () => {
    const trimmed = summary.trim();
    if (!trimmed || submitting) return;
    setSubmitting(true);
    try {
      const ok = await onCreateEntry({
        event_date: eventDate || beijingOffsetDate(0),
        order_no: orderNo.trim(),
        channel,
        summary: trimmed,
      });
      if (ok) {
        setOrderNo("");
        setSummary("");
        setFormOpen(false);
      }
    } finally {
      setSubmitting(false);
    }
  };

  const handleResolveSubmit = async () => {
    if (!resolving || resolvingBusy) return;
    if (resolving.mode === "convert" && !resolveOrderNo.trim()) return;
    setResolvingBusy(true);
    try {
      const ok = await onResolveEntry(resolving.entryId, {
        action: resolving.mode,
        order_no: resolveOrderNo.trim(),
        resolution_note: resolveNote.trim(),
      });
      if (ok) {
        setResolving(null);
        setResolveOrderNo("");
        setResolveNote("");
      }
    } finally {
      setResolvingBusy(false);
    }
  };

  const handleDelete = async (entryId: string) => {
    setDeletingId(entryId);
    try {
      await onDeleteEntry(entryId);
    } finally {
      setDeletingId(null);
    }
  };

  const handleCleanup = async () => {
    if (cleaningLegacy) return;
    setCleaningLegacy(true);
    try {
      await onCleanupLegacy();
    } finally {
      setCleaningLegacy(false);
    }
  };

  const filterTabs: { value: V2DemandFilter; label: string; count: number }[] = [
    { value: "all", label: "全部", count: entries.length },
    { value: "ordered", label: "已出单号 EU-FH", count: counts.ordered },
    { value: "unverified_intent", label: "平台未下单 · 待核实", count: counts.unverified },
    { value: "closed", label: "已归档", count: counts.closed },
  ];

  const closedLabel = (status: string) => {
    if (status === "converted") return "已转平台单";
    if (status === "external") return "已走外部渠道";
    return "已取消备货";
  };

  return (
    <>
      <div className="ag-bento-grid">
        <div className="ag-bento-card highlight">
          <span>未下单核心卡点</span>
          <p>{selected.blocker || "暂无明显发货前阻碍，可推进确认渠道与下单"}</p>
        </div>
        <div className="ag-bento-card">
          <span>关注渠道与报价时效（海运 / 班列 / 卡航）</span>
          <p>{selected.route_quote || "待确认目的国、海运/班列/卡航意向及报价要求"}</p>
        </div>
        <div className="ag-bento-card">
          <span>近期货品与货量</span>
          <p>{selected.goods_summary || "待补充品类、箱数或方数"}</p>
        </div>
        <div className="ag-bento-card">
          <span>发货前沟通摘要</span>
          <p>{selected.summary || "点击右上角「AI 刷新」快速提取发货前进展"}</p>
        </div>
      </div>

      <div className="ag-demand-card">
        <div className="ag-demand-head">
          <strong>
            发货批次与备货意向（已出单 {counts.ordered} · 待核实 {counts.unverified}）
          </strong>
          <div className="ag-demand-head-actions">
            {counts.legacyNoise > 0 && (
              <button
                type="button"
                className="ag-btn ghost"
                disabled={cleaningLegacy}
                onClick={() => void handleCleanup()}
                title="清理此前旧版本 AI 抓取的清关/付款等非批次杂项（保留所有人工记录和 EU-FH 单号）"
              >
                <Sparkles size={13} />
                {cleaningLegacy ? "清理中…" : `清理旧杂项 (${counts.legacyNoise})`}
              </button>
            )}
            <button
              type="button"
              className="ag-btn ghost"
              onClick={() => setFormOpen((v) => !v)}
            >
              <Plus size={13} />
              {formOpen ? "收起输入" : "手动补记批次/意向"}
            </button>
          </div>
        </div>

        {formOpen && (
          <div className="ag-demand-form">
            <div className="ag-demand-form-row">
              <input
                type="date"
                aria-label="备货记录日期"
                value={eventDate}
                onChange={(e) => setEventDate(e.target.value)}
              />
              <input
                type="text"
                aria-label="平台发货单号"
                value={orderNo}
                onChange={(e) => setOrderNo(e.target.value)}
                placeholder="EU-FH 单号（留空则为平台未下单意向）"
              />
              <select
                aria-label="头程渠道"
                value={channel}
                onChange={(e) => setChannel(e.target.value as V2Channel)}
              >
                <option value="">渠道待定</option>
                {PLATFORM_CHANNELS.map((c) => (
                  <option key={c} value={c}>
                    {c}
                  </option>
                ))}
              </select>
              <input
                type="text"
                value={summary}
                onChange={(e) => setSummary(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter") {
                    e.preventDefault();
                    void handleSubmit();
                  }
                }}
                placeholder="货量与目的国摘要（如：盐田发德国300箱海运）…"
              />
              <button
                type="button"
                className="ag-btn solid"
                disabled={!summary.trim() || submitting}
                onClick={() => void handleSubmit()}
              >
                {submitting ? "保存中…" : "保存记录"}
              </button>
            </div>
          </div>
        )}

        <div className="ag-demand-filters" role="group" aria-label="备货记录状态筛选">
          {filterTabs.map((t) => {
            const active = statusFilter === t.value;
            return (
              <button
                key={t.value}
                type="button"
                className={`ag-stage-chip${active ? " active" : ""}${t.count === 0 && !active ? " is-empty" : ""}`}
                onClick={() => {
                  setStatusFilter(t.value);
                  setExpanded(false);
                }}
              >
                <span>{t.label}</span>
                <em>{t.count}</em>
              </button>
            );
          })}
        </div>

        {busy && !entries.length ? (
          <div className="ag-empty">正在读取发货批次台账…</div>
        ) : !groups.length ? (
          <div className="ag-empty">
            暂无符合条件的备货记录（系统后台会自动识别 EU-FH 发货单号与备货意向，也可在上方手动登记或点右上角「AI 刷新」）。
          </div>
        ) : (
          <>
            <div className="ag-demand-groups">
              {groups.map((g) => (
                <div key={g.date} className="ag-demand-group">
                  <div className="ag-demand-date">{g.date}</div>
                  {g.items.map((item) => {
                    const st = inferDemandOrderStatus(item);
                    const isResolvingThis = resolving?.entryId === item.entry_id;
                    const menuOpen = openMenuId === item.entry_id;

                    return (
                      <div key={item.entry_id} className="ag-demand-entry-wrap">
                        <div className={`ag-demand-row${isResolvingThis ? " is-resolving" : ""}`}>
                          <div className="ag-demand-row-main">
                            <div className="ag-demand-row-badges">
                              {item.order_no ? (
                                <button
                                  type="button"
                                  className="ag-order-badge"
                                  title="点击复制平台发货单号"
                                  onClick={() => onCopyOrderNo(item.order_no!)}
                                >
                                  {item.order_no}
                                  <Copy size={11} />
                                </button>
                              ) : st === "unverified_intent" ? (
                                <span className="ag-intent-badge">平台未下单 · 待核实</span>
                              ) : (
                                <span className="ag-closed-badge">{closedLabel(st)}</span>
                              )}
                              {item.channel && (
                                <span className="ag-channel-tag">{item.channel}</span>
                              )}
                            </div>

                            <div className="ag-demand-row-copy">
                              <span className="ag-demand-summary">{item.summary}</span>
                              <span
                                className="ag-demand-src-inline"
                                title={item.source === "ai" ? "AI 自动提炼" : "人工登记"}
                              >
                                {item.source === "ai" ? "AI" : "人工"}
                              </span>
                              {item.resolution_note && (
                                <span className="ag-resolution-note">
                                  核实结论：{item.resolution_note}
                                </span>
                              )}
                            </div>
                          </div>

                          <div className="ag-demand-row-actions">
                            {item.evidence_snippets[0] && (
                              <button
                                type="button"
                                className="ag-demand-link-btn"
                                onClick={() => onJumpToMessage(item.evidence_snippets[0])}
                              >
                                看原文
                                <ChevronRight size={12} />
                              </button>
                            )}

                            {st === "unverified_intent" && (
                              <button
                                type="button"
                                className={`ag-demand-primary-btn${isResolvingThis ? " active" : ""}`}
                                onClick={() => openResolveDrawer(item.entry_id, "convert")}
                              >
                                补录单号
                              </button>
                            )}

                            <div
                              className="ag-demand-more-wrap"
                              ref={menuOpen ? menuContainerRef : undefined}
                            >
                              <button
                                type="button"
                                className={`ag-icon-more${menuOpen ? " active" : ""}`}
                                aria-label={`更多操作：${item.summary}`}
                                aria-haspopup="menu"
                                aria-expanded={menuOpen}
                                title="更多操作"
                                onClick={() =>
                                  setOpenMenuId((prev) =>
                                    prev === item.entry_id ? null : item.entry_id,
                                  )
                                }
                              >
                                <MoreHorizontal size={15} />
                              </button>

                              {menuOpen && (
                                <div className="ag-demand-more-menu" role="menu">
                                  {st === "unverified_intent" && (
                                    <>
                                      <button
                                        type="button"
                                        role="menuitem"
                                        className="ag-demand-menu-item"
                                        onClick={() => openResolveDrawer(item.entry_id, "external")}
                                      >
                                        <ArrowUpRight size={13} />
                                        <span>走了外部渠道</span>
                                      </button>
                                      <button
                                        type="button"
                                        role="menuitem"
                                        className="ag-demand-menu-item"
                                        onClick={() =>
                                          openResolveDrawer(item.entry_id, "cancelled")
                                        }
                                      >
                                        <XCircle size={13} />
                                        <span>取消备货意向</span>
                                      </button>
                                      <div className="ag-demand-menu-sep" role="separator" />
                                    </>
                                  )}
                                  <button
                                    type="button"
                                    role="menuitem"
                                    className="ag-demand-menu-item is-danger"
                                    disabled={deletingId === item.entry_id}
                                    onClick={() => {
                                      setOpenMenuId(null);
                                      void handleDelete(item.entry_id);
                                    }}
                                  >
                                    <Trash2 size={13} />
                                    <span>
                                      {deletingId === item.entry_id ? "删除中…" : "删除该条记录"}
                                    </span>
                                  </button>
                                </div>
                              )}
                            </div>
                          </div>
                        </div>

                        {isResolvingThis && resolving && (
                          <div className="ag-intent-resolve-box">
                            <div
                              className="ag-intent-resolve-tabs"
                              role="tablist"
                              aria-label="备货意向核销方式"
                            >
                              {RESOLVE_MODE_TABS.map((tab) => {
                                const selectedMode = resolving.mode === tab.mode;
                                return (
                                  <button
                                    key={tab.mode}
                                    type="button"
                                    role="tab"
                                    aria-selected={selectedMode}
                                    className={`ag-intent-mode-tab${selectedMode ? " active" : ""}`}
                                    onClick={() =>
                                      setResolving({ entryId: item.entry_id, mode: tab.mode })
                                    }
                                  >
                                    {tab.label}
                                  </button>
                                );
                              })}
                            </div>

                            <div className="ag-intent-resolve-fields">
                              {resolving.mode === "convert" && (
                                <input
                                  type="text"
                                  value={resolveOrderNo}
                                  onChange={(e) => setResolveOrderNo(e.target.value)}
                                  placeholder="输入平台发货单号（如 EU-FH2612090001）…"
                                />
                              )}
                              <input
                                type="text"
                                value={resolveNote}
                                onChange={(e) => setResolveNote(e.target.value)}
                                onKeyDown={(e) => {
                                  if (e.key === "Enter") {
                                    e.preventDefault();
                                    void handleResolveSubmit();
                                  }
                                }}
                                placeholder={
                                  resolving.mode === "external"
                                    ? "记录流失原因（如：外部海运更便宜 / 班列时效不匹配 / 带电受限）…"
                                    : resolving.mode === "cancelled"
                                      ? "取消原因（可选）…"
                                      : "补充说明（可选）…"
                                }
                              />
                              <button
                                type="button"
                                className="ag-btn solid"
                                disabled={
                                  resolvingBusy ||
                                  (resolving.mode === "convert" && !resolveOrderNo.trim())
                                }
                                onClick={() => void handleResolveSubmit()}
                              >
                                {resolvingBusy ? "提交中…" : "确认核销"}
                              </button>
                              <button
                                type="button"
                                className="ag-btn ghost"
                                onClick={() => setResolving(null)}
                              >
                                收起
                              </button>
                            </div>
                          </div>
                        )}
                      </div>
                    );
                  })}
                </div>
              ))}
            </div>

            {(hiddenCount > 0 || expanded) && (
              <button
                type="button"
                className="ag-btn ghost ag-demand-more"
                onClick={() => setExpanded((v) => !v)}
              >
                {expanded ? "收起更早记录" : `展开更早的 ${hiddenCount} 条历史记录`}
              </button>
            )}
          </>
        )}
      </div>

      <div className="ag-notes-panel">
        <label>
          <span>人工备注（AI 刷新永不覆盖）</span>
          <textarea
            rows={4}
            value={manualNote}
            onChange={(e) => onChangeManualNote(e.target.value)}
            placeholder="记录商家渠道偏好、价格敏感度、决策人或合作意向结论…"
          />
        </label>
        <div className="ag-notes-foot">
          <button
            type="button"
            className="ag-btn solid"
            disabled={savingNotes}
            onClick={onSaveNotes}
          >
            {savingNotes ? "保存中…" : "保存备注"}
          </button>
        </div>
      </div>
    </>
  );
}
