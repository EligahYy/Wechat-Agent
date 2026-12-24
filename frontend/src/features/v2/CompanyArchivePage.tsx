import { motion } from "motion/react";
import { useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";
import {
  AlertCircle,
  Building2,
  CheckSquare,
  ChevronRight,
  Plus,
  RefreshCw,
  Search,
  Trash2,
  X,
} from "lucide-react";
import { messageFor, request } from "../../api/client";
import type {
  AppSettings,
  CloudRegion,
  CloudUserPublic,
  V2CompanyListResponse,
  V2CompanySummary,
  V2Stage,
} from "../../api/types";
import { formatBeijingShortTime } from "./beijingTime";

const ALL_STAGES: V2Stage[] = ["新建联", "需求沟通", "报价促单", "已下单", "暂缓"];

export type CompanyArchiveViewState = {
  stageFilter: V2Stage | "all";
  query: string;
  ownerFilter?: string;
  scrollY: number;
  anchorCompanyId: string | null;
  steppedInDetail: boolean;
  cachedCompanies: V2CompanyListResponse | null;
};

export function CompanyArchivePage({
  settings,
  region,
  revision,
  viewState,
  onViewStateChange,
  onOpenCompany,
  autoSyncControl,
  notify,
}: {
  settings: AppSettings;
  region?: CloudRegion;
  cloudUsers?: CloudUserPublic[];
  revision: number;
  viewState?: CompanyArchiveViewState;
  onViewStateChange?: (patch: Partial<CompanyArchiveViewState>) => void;
  onOpenCompany: (companyId: string, queueIds?: string[]) => void;
  autoSyncControl?: ReactNode;
  notify: (text: string) => void;
}) {
  const account = settings.account_id;
  const isCloudMode = settings.run_mode === "cloud";
  const effectiveRegion: CloudRegion | undefined =
    region ?? (isCloudMode ? settings.cloud_user?.allowed_regions?.[0] || "eu" : undefined);

  const [companiesData, setCompaniesData] = useState<V2CompanyListResponse | null>(
    viewState?.cachedCompanies ?? null,
  );
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [reload, setReload] = useState(0);
  const restoredScrollRef = useRef(false);

  const [query, setQuery] = useState<string>(viewState?.query ?? "");
  const [stageFilter, setStageFilter] = useState<V2Stage | "all">(
    viewState?.stageFilter ?? "all",
  );
  const prevScopeRef = useRef(`${account || ""}:${effectiveRegion || ""}`);

  useEffect(() => {
    const scopeKey = `${account || ""}:${effectiveRegion || ""}`;
    if (prevScopeRef.current !== scopeKey) {
      prevScopeRef.current = scopeKey;
      restoredScrollRef.current = false;
      setCompaniesData(null);
      setQuery("");
      setStageFilter("all");
      setSelectedIds(new Set());
    }
  }, [account, effectiveRegion]);

  // Batch manage mode
  const [batchMode, setBatchMode] = useState(false);
  const [selectedIds, setSelectedIds] = useState<Set<string>>(new Set());
  const [deleteRoleMark, setDeleteRoleMark] = useState<"keep" | "provider" | "unknown">("provider");
  const [deletingBatch, setDeletingBatch] = useState(false);

  // Create Company modal
  const [createOpen, setCreateOpen] = useState(false);
  const [newCompanyName, setNewCompanyName] = useState("");
  const [newCompanyStage, setNewCompanyStage] = useState<V2Stage>("新建联");
  const [newCompanyNote, setNewCompanyNote] = useState("");
  const [creating, setCreating] = useState(false);

  useEffect(() => {
    if (!createOpen) return;
    const onEsc = (ev: KeyboardEvent) => {
      if (ev.key !== "Escape") return;
      ev.preventDefault();
      ev.stopPropagation();
      setCreateOpen(false);
    };
    window.addEventListener("keydown", onEsc, true);
    return () => window.removeEventListener("keydown", onEsc, true);
  }, [createOpen]);

  useEffect(() => {
    if (!account) return;
    const controller = new AbortController();
    setLoading(true);
    setError("");
    const params = new URLSearchParams({ account_id: account });
    if (effectiveRegion) {
      params.set("region", effectiveRegion);
    }
    request<V2CompanyListResponse>(`/api/v2/companies?${params}`, { signal: controller.signal })
      .then((coRes) => {
        if (controller.signal.aborted) return;
        setCompaniesData(coRes);
        onViewStateChange?.({ cachedCompanies: coRes });
        setLoading(false);
      })
      .catch((err) => {
        if (controller.signal.aborted) return;
        setError(messageFor(err));
        setLoading(false);
      });
    return () => controller.abort();
  }, [account, effectiveRegion, revision, reload]);

  useLayoutEffect(() => {
    if (restoredScrollRef.current || !companiesData || !viewState) return;
    if (!viewState.anchorCompanyId && viewState.scrollY <= 0) return;
    restoredScrollRef.current = true;
    if (viewState.steppedInDetail && viewState.anchorCompanyId) {
      const sel = `tr[data-company-id="${viewState.anchorCompanyId.replace(/"/g, '\"')}"]`;
      const row = document.querySelector<HTMLElement>(sel);
      if (row) {
        row.scrollIntoView?.({ block: "center" });
        return;
      }
    }
    try {
      window.scrollTo(0, viewState.scrollY);
    } catch {}
  }, [companiesData, viewState]);

  const needle = query.trim().toLowerCase();

  const filteredCompanies = useMemo(() => {
    const list = companiesData?.items || [];
    return list.filter((c) => {
      if (stageFilter !== "all" && c.stage !== stageFilter) return false;
      if (!needle) return true;
      return `${c.company_name} ${c.ai_suggested_name} ${c.primary_contact_name} ${c.owner_display_name || ""} ${c.blocker_label || ""} ${c.blocker_note || ""} ${c.cargo_profile_summary || ""} ${c.search_text || ""} ${c.rolling_memory}`
        .toLowerCase()
        .includes(needle);
    });
  }, [companiesData, stageFilter, needle]);

  const companyQueueIds = useMemo(
    () => filteredCompanies.map((c) => c.company_id),
    [filteredCompanies],
  );

  const visibleSelectedIds = useMemo(() => {
    const visibleSet = new Set(companyQueueIds);
    return Array.from(selectedIds).filter((id) => visibleSet.has(id));
  }, [selectedIds, companyQueueIds]);

  const allVisibleSelected =
    companyQueueIds.length > 0 && visibleSelectedIds.length === companyQueueIds.length;

  const toggleAllVisible = () => {
    setSelectedIds((prev) => {
      const next = new Set(prev);
      if (allVisibleSelected) {
        for (const id of companyQueueIds) next.delete(id);
      } else {
        for (const id of companyQueueIds) next.add(id);
      }
      return next;
    });
  };

  const handleCreateCompany = async () => {
    const trimmed = newCompanyName.trim();
    if (!account || !trimmed || creating) return;
    setCreating(true);
    try {
      const payload: Record<string, unknown> = {
        account_id: account,
        company_name: trimmed,
        stage: newCompanyStage,
        manual_note: newCompanyNote.trim(),
      };
      if (effectiveRegion && isCloudMode) {
        payload.region = effectiveRegion;
      }
      const created = await request<V2CompanySummary>("/api/v2/companies", {
        method: "POST",
        body: JSON.stringify(payload),
      });
      setCreateOpen(false);
      setNewCompanyName("");
      setNewCompanyNote("");
      notify(`已创建公司档案「${created.company_name}」`);
      onOpenCompany(created.company_id, [created.company_id, ...companyQueueIds]);
    } catch (err) {
      notify(messageFor(err));
    } finally {
      setCreating(false);
    }
  };

  const handleBatchDelete = async () => {
    if (!account || visibleSelectedIds.length === 0 || deletingBatch) return;
    setDeletingBatch(true);
    try {
      const res = await request<{ deleted_count: number }>("/api/v2/companies/batch-delete", {
        method: "POST",
        body: JSON.stringify({
          account_id: account,
          company_ids: visibleSelectedIds,
          mark_contacts_role: deleteRoleMark,
          exclude_groups: true,
        }),
      });
      setSelectedIds(new Set());
      setBatchMode(false);
      setReload((v) => v + 1);
      notify(`已删除 ${res.deleted_count} 家误建公司并锁定防复活`);
    } catch (err) {
      notify(messageFor(err));
    } finally {
      setDeletingBatch(false);
    }
  };

  const orderNoLabel = effectiveRegion === "us" ? "FH单号" : "EU-FH单号";

  return (
    <section className="bento-overview-page" aria-label="公司档案管理">
      <header className="bento-overview-topbar">
        <div className="crm-page-heading">
          <Building2 size={18} />
          <h1>公司档案</h1>
          <span className="bento-count-pill">{companiesData?.items?.length ?? 0}</span>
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
              placeholder={`搜索公司名、沟通人、店铺ID、${orderNoLabel}、货品渠道…`}
              aria-label="搜索公司档案"
            />
          </label>
          <button
            type="button"
            className={`bento-btn ghost sm${batchMode ? " is-active" : ""}`}
            onClick={() => {
              setBatchMode((v) => !v);
              setSelectedIds(new Set());
            }}
          >
            <CheckSquare size={14} />
            <span>{batchMode ? "退出批量" : "批量管理"}</span>
          </button>
          <button
            type="button"
            className="bento-btn primary"
            onClick={() => setCreateOpen(true)}
          >
            <Plus size={15} />
            <span>新建公司</span>
          </button>
          {autoSyncControl}
        </div>
      </header>

      <div className="bento-filter-toolbar">
        <div className="bento-stage-pills" role="tablist" aria-label="阶段筛选">
          <button
            type="button"
            role="tab"
            aria-selected={stageFilter === "all"}
            className={`bento-filter-pill has-motion${stageFilter === "all" ? " is-active" : ""}`}
            onClick={() => {
              setStageFilter("all");
              onViewStateChange?.({
                stageFilter: "all",
                scrollY: 0,
                anchorCompanyId: null,
                steppedInDetail: false,
              });
            }}
          >
            {stageFilter === "all" && (
              <motion.span
                className="crm-tab-active-pill"
                layoutId="archive-stage-pill"
                transition={{ type: "spring", stiffness: 460, damping: 35 }}
              />
            )}
            <span>全部</span>
            <em>{companiesData?.items?.length ?? 0}</em>
          </button>
          {ALL_STAGES.map((st) => (
            <button
              key={st}
              type="button"
              role="tab"
              aria-selected={stageFilter === st}
              className={`bento-filter-pill has-motion${stageFilter === st ? " is-active" : ""}`}
              onClick={() => {
                setStageFilter(st);
                onViewStateChange?.({
                  stageFilter: st,
                  scrollY: 0,
                  anchorCompanyId: null,
                  steppedInDetail: false,
                });
              }}
            >
              {stageFilter === st && (
                <motion.span
                  className="crm-tab-active-pill"
                  layoutId="archive-stage-pill"
                  transition={{ type: "spring", stiffness: 460, damping: 35 }}
                />
              )}
              <span>{st}</span>
              <em>{companiesData?.funnel_counts?.[st] ?? 0}</em>
            </button>
          ))}
        </div>

        {batchMode && (
          <div className="bento-batch-bar">
            <span>已选 {visibleSelectedIds.length} 家</span>
            <div className="bento-role-segment" role="group" aria-label="删除后联系人标记">
              <button
                type="button"
                className={`bento-seg-btn${deleteRoleMark === "keep" ? " is-active" : ""}`}
                onClick={() => setDeleteRoleMark("keep")}
              >
                仅删本区档案（保留商家）
              </button>
              <button
                type="button"
                className={`bento-seg-btn${deleteRoleMark === "provider" ? " is-active" : ""}`}
                onClick={() => setDeleteRoleMark("provider")}
              >
                标为服务商防重建
              </button>
              <button
                type="button"
                className={`bento-seg-btn${deleteRoleMark === "unknown" ? " is-active" : ""}`}
                onClick={() => setDeleteRoleMark("unknown")}
              >
                标为非业务防重建
              </button>
            </div>
            <button
              type="button"
              className="bento-btn danger sm"
              disabled={visibleSelectedIds.length === 0 || deletingBatch}
              onClick={() => void handleBatchDelete()}
            >
              <Trash2 size={13} />
              <span>删除选中 ({visibleSelectedIds.length})</span>
            </button>
          </div>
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

      {loading && !companiesData ? (
        <div className="bento-empty-card">
          <RefreshCw size={20} className="spin" />
          <span>正在读取公司档案…</span>
        </div>
      ) : filteredCompanies.length === 0 ? (
        <div className="bento-empty-card">
          <Building2 size={24} />
          <strong>暂无符合筛选条件的客户公司</strong>
          <p>可切换阶段筛选或点击右上角「新建公司」手工登记。</p>
        </div>
      ) : (
        <div key={stageFilter} className="crm-table-surface crm-tab-panel-enter">
          <table className="crm-archive-table is-archive-main" aria-label="公司档案列表">
            <thead>
              <tr>
                {batchMode && (
                  <th className="col-check">
                    <input
                      type="checkbox"
                      checked={allVisibleSelected}
                      onChange={toggleAllVisible}
                      aria-label="全选当前可见公司"
                    />
                  </th>
                )}
                <th className="col-name">公司名称</th>
                <th className="col-stage">跟进阶段</th>
                <th className="col-contact">主要沟通人</th>
                <th className="col-assets">店铺 / 备货</th>
                <th className="col-cargo">常用备货信息</th>
                <th className="col-activity">最近互动</th>
                <th className="col-act" aria-label="操作" />
              </tr>
            </thead>
            <tbody>
              {filteredCompanies.map((co) => {
                const checked = selectedIds.has(co.company_id);
                const cp = co.cargo_profile;
                const hasStructuredCargo = Boolean(
                  cp &&
                    (cp.target_markets ||
                      cp.preferred_channels ||
                      cp.cargo_category ||
                      cp.typical_volume ||
                      cp.latest_quote_summary),
                );
                const rawFallbackCargo =
                  co.cargo_profile_summary ||
                  co.latest_shipment_summary ||
                  co.rolling_memory ||
                  co.manual_note ||
                  "";
                const fallbackCargo = rawFallbackCargo.includes("无头程相关有效沟通")
                  ? ""
                  : rawFallbackCargo.replace(/\r?\n+/g, " · ");
                const activeTime = co.last_message_at || co.updated_at;
                const handleActivateRow = () => {
                  if (batchMode) {
                    setSelectedIds((prev) => {
                      const next = new Set(prev);
                      if (next.has(co.company_id)) next.delete(co.company_id);
                      else next.add(co.company_id);
                      return next;
                    });
                    return;
                  }
                  onViewStateChange?.({
                    stageFilter,
                    query,
                    scrollY: typeof window !== "undefined" ? window.scrollY : 0,
                    anchorCompanyId: co.company_id,
                    steppedInDetail: false,
                    cachedCompanies: companiesData,
                  });
                  onOpenCompany(co.company_id, companyQueueIds);
                };
                const isReturnAnchor = viewState?.anchorCompanyId === co.company_id;
                return (
                  <tr
                    key={co.company_id}
                    data-company-id={co.company_id}
                    className={`crm-archive-row${checked ? " is-checked" : ""}${isReturnAnchor ? " is-return-anchor" : ""}`}
                    onClick={handleActivateRow}
                  >
                    {batchMode && (
                      <td className="col-check" onClick={(e) => e.stopPropagation()}>
                        <input
                          type="checkbox"
                          checked={checked}
                          aria-label={`选择公司 ${co.company_name}`}
                          onChange={(e) => {
                            const nextChecked = e.target.checked;
                            setSelectedIds((prev) => {
                              const next = new Set(prev);
                              if (nextChecked) next.add(co.company_id);
                              else next.delete(co.company_id);
                              return next;
                            });
                          }}
                        />
                      </td>
                    )}
                    <td className="col-name">
                      <div className="crm-cell-name">
                        <button
                          type="button"
                          className="crm-row-title-btn"
                          onClick={(e) => {
                            e.stopPropagation();
                            handleActivateRow();
                          }}
                        >
                          {co.company_name}
                        </button>
                        {co.lead_source === "cross_region" && (
                          <span className="bento-badge cloud-cross-badge">跨区线索</span>
                        )}
                        {co.ai_suggested_name && (
                          <span className="bento-badge amber">
                            AI识别: {co.ai_suggested_name}
                          </span>
                        )}
                        {co.merge_suggestions_count > 0 && (
                          <span className="bento-badge">同群待并 +{co.merge_suggestions_count}</span>
                        )}
                      </div>
                    </td>
                    <td className="col-stage">
                      <div className="crm-stage-cell-stack">
                        <span className={`bento-stage-pill stage-${co.stage}`}>{co.stage}</span>
                        {co.followup_mode === "price_card_pool" && co.open_todo_count === 0 && (
                          <span className="crm-followup-chip is-pool">待价卡推进</span>
                        )}
                      </div>
                    </td>
                    <td className="col-contact">
                      {co.primary_contact_name ? (
                        <span className="crm-contact-text">
                          {co.primary_contact_name}
                          {co.contact_count > 1 && <em>+{co.contact_count - 1}</em>}
                        </span>
                      ) : (
                        <span className="crm-muted">—</span>
                      )}
                    </td>
                    <td className="col-assets">
                      <div className="crm-assets-inline">
                        <span>{co.shop_count > 0 ? `${co.shop_count} 店` : "0 店"}</span>
                        <span className="crm-sep">·</span>
                        {co.ordered_shipment_count > 0 ? (
                          <span className="crm-stat-ok">
                            已下 {co.ordered_shipment_count} 批
                            {co.intent_shipment_count > 0 ? ` / ${co.intent_shipment_count} 意向` : ""}
                          </span>
                        ) : co.intent_shipment_count > 0 ? (
                          <span className="crm-stat-amber">{co.intent_shipment_count} 意向</span>
                        ) : (
                          <span className="crm-muted">无备货</span>
                        )}
                      </div>
                    </td>
                    <td className="col-cargo">
                      {hasStructuredCargo && cp ? (
                        <div className="crm-cargo-structured">
                          {(cp.target_markets || cp.preferred_channels || cp.cargo_category || cp.typical_volume) && (
                            <div className="crm-cargo-row-main">
                              {co.latest_cargo_profile?.is_distinct_from_habitual && (
                                <span className="crm-cargo-kind-badge is-habitual">常用</span>
                              )}
                              {cp.target_markets && (
                                <span className="crm-cargo-tag is-market">{cp.target_markets}</span>
                              )}
                              {cp.preferred_channels && (
                                <span className="crm-cargo-tag is-channel">
                                  {cp.preferred_channels}
                                </span>
                              )}
                              {(cp.cargo_category || cp.typical_volume) && (
                                <span className="crm-cargo-goods">
                                  {[cp.cargo_category, cp.typical_volume]
                                    .filter(Boolean)
                                    .join(" · ")}
                                </span>
                              )}
                            </div>
                          )}
                          {co.latest_cargo_profile?.is_distinct_from_habitual &&
                          (co.latest_cargo_profile.target_market ||
                            co.latest_cargo_profile.channel ||
                            co.latest_cargo_profile.cargo_summary ||
                            co.latest_cargo_profile.quote_summary) ? (
                            <div className="crm-cargo-row-sub is-latest-sub">
                              <span className="crm-cargo-kind-badge is-latest">最新</span>
                              <span className="crm-cargo-quote">
                                {[
                                  co.latest_cargo_profile.target_market,
                                  co.latest_cargo_profile.channel,
                                  co.latest_cargo_profile.cargo_summary,
                                  co.latest_cargo_profile.quote_summary
                                    ? `报价 ${co.latest_cargo_profile.quote_summary}`
                                    : "",
                                ]
                                  .filter(Boolean)
                                  .join(" · ")}
                              </span>
                            </div>
                          ) : cp.latest_quote_summary ? (
                            <div className="crm-cargo-row-sub">
                              <span className="crm-cargo-quote">
                                报价：{cp.latest_quote_summary}
                              </span>
                            </div>
                          ) : null}
                        </div>
                      ) : fallbackCargo ? (
                        <span className="crm-cargo-summary" title={fallbackCargo}>
                          {fallbackCargo}
                        </span>
                      ) : !(co.blocker_label || co.blocker_note) ? (
                        <span className="crm-muted">—</span>
                      ) : null}
                      {(co.blocker_label || co.blocker_note) && (
                        <div className={`crm-blocker-pill is-compact type-${co.blocker_type || "other"}`}>
                          <AlertCircle size={11} />
                          <span>
                            卡点：
                            {[co.blocker_label, co.blocker_note].filter(Boolean).join(" · ")}
                          </span>
                        </div>
                      )}
                    </td>
                    <td className="col-activity">
                      <div className="crm-activity-cell">
                        {activeTime ? (
                          <span className="crm-activity-time">
                            {formatBeijingShortTime(activeTime)}
                          </span>
                        ) : (
                          <span className="crm-muted">—</span>
                        )}
                        {co.open_todo_count > 0 && (
                          <span className="crm-todo-count-chip">{co.open_todo_count} 待办</span>
                        )}
                      </div>
                    </td>
                    <td className="col-act">
                      <ChevronRight size={15} className="crm-row-arrow" />
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}

      {createOpen && (
        <div
          className="bento-modal-backdrop"
          onMouseDown={(e) => {
            if (e.target === e.currentTarget) setCreateOpen(false);
          }}
        >
          <div
            className="bento-modal-card"
            role="dialog"
            aria-modal="true"
            aria-label="新建客户公司"
          >
            <header className="bento-modal-head">
              <h3>新建客户公司</h3>
              <button
                type="button"
                className="bento-icon-btn"
                aria-label="关闭弹窗"
                onClick={() => setCreateOpen(false)}
              >
                <X size={16} />
              </button>
            </header>
            <div className="bento-modal-body">
              <label className="bento-field">
                <span>公司名称</span>
                <input
                  type="text"
                  value={newCompanyName}
                  onChange={(e) => setNewCompanyName(e.target.value)}
                  placeholder="例如：深圳盈客贸易有限公司"
                  autoFocus
                />
              </label>
              <div className="bento-field" role="group" aria-label="初始跟进阶段">
                <span>初始跟进阶段</span>
                <div className="bento-stage-selector">
                  {ALL_STAGES.map((st) => (
                    <button
                      key={st}
                      type="button"
                      className={`bento-filter-pill${newCompanyStage === st ? " is-active" : ""}`}
                      onClick={() => setNewCompanyStage(st)}
                    >
                      {st}
                    </button>
                  ))}
                </div>
              </div>
              <label className="bento-field">
                <span>备注（可选）</span>
                <textarea
                  rows={2}
                  value={newCompanyNote}
                  onChange={(e) => setNewCompanyNote(e.target.value)}
                  placeholder="主营品类、常走渠道等备注…"
                />
              </label>
            </div>
            <footer className="bento-modal-foot">
              <button type="button" className="bento-btn ghost" onClick={() => setCreateOpen(false)}>
                取消
              </button>
              <button
                type="button"
                className="bento-btn primary"
                disabled={!newCompanyName.trim() || creating}
                onClick={() => void handleCreateCompany()}
              >
                创建并进入档案
              </button>
            </footer>
          </div>
        </div>
      )}
    </section>
  );
}
