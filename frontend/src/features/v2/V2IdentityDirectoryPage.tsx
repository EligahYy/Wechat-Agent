import { useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { motion } from "motion/react";
import {
  ArrowUpRight,
  Building2,
  Check,
  Copy,
  Lock,
  Pencil,
  RefreshCw,
  Search,
  Users,
} from "lucide-react";
import { messageFor, request } from "../../api/client";
import type {
  AppSettings,
  Role,
  V2ContactDirectoryItem,
  V2ContactDirectoryResponse,
  V2DirectoryRoleFilter,
  V2RoleUpdateResponse,
} from "../../api/types";
import { MessageBrowser } from "../messages/MessageBrowser";
import { formatBeijingShortTime } from "./beijingTime";
import { formatStageLabel } from "./workspaceState";

const ROLE_OPTIONS: { value: Role; label: string; shortLabel: string }[] = [
  { value: "merchant", label: "商家", shortLabel: "商家" },
  { value: "provider", label: "服务商/货代", shortLabel: "服务商" },
  { value: "platform", label: "平台同事", shortLabel: "平台" },
  { value: "unknown", label: "非业务", shortLabel: "非业务" },
];

const ROLE_LABELS: Record<Role, string> = {
  merchant: "商家",
  provider: "服务商/货代",
  platform: "平台同事",
  unknown: "非业务",
};

const SPRING_PILL = { type: "spring" as const, stiffness: 500, damping: 38, mass: 0.7 };

export function V2IdentityDirectoryPage({
  settings,
  revision,
  onRoleChanged,
  onOpenInWorkspace,
  autoSyncControl,
  notify,
}: {
  settings: AppSettings;
  revision: number;
  onRoleChanged: () => void;
  onOpenInWorkspace: (contactId: string) => void;
  autoSyncControl?: ReactNode;
  notify: (text: string) => void;
}) {
  const account = settings.account_id;
  const [roleFilter, setRoleFilter] = useState<V2DirectoryRoleFilter>("all");
  const [directOnly, setDirectOnly] = useState(true);
  const [query, setQuery] = useState("");
  const [data, setData] = useState<V2ContactDirectoryResponse | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [reload, setReload] = useState(0);

  const [activeId, setActiveId] = useState<string | null>(null);
  const [checkedIds, setCheckedIds] = useState<Set<string>>(new Set());
  const [updatingKey, setUpdatingKey] = useState<string | null>(null);
  const [renderLimit, setRenderLimit] = useState(120);
  const [remarkOpen, setRemarkOpen] = useState(false);
  const [customRemarkInput, setCustomRemarkInput] = useState("");
  const [contactNoteInput, setContactNoteInput] = useState("");
  const [savingRemark, setSavingRemark] = useState(false);

  const seq = useRef(0);

  useEffect(() => {
    if (!account) return;
    const id = ++seq.current;
    const controller = new AbortController();
    setBusy(true);
    const params = new URLSearchParams({
      account_id: account,
      direct_only: directOnly ? "true" : "false",
    });
    request<V2ContactDirectoryResponse>(`/api/v2/contacts/directory?${params}`, {
      signal: controller.signal,
    })
      .then((res) => {
        if (id !== seq.current) return;
        setData(res);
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
  }, [account, directOnly, revision, reload]);

  const filteredItems = useMemo(() => {
    const all = data?.items || [];
    const needle = query.trim().toLowerCase();
    return all.filter((item) => {
      if (roleFilter === "suspected") {
        if (!item.is_suspected) return false;
      } else if (roleFilter !== "all") {
        if (item.role !== roleFilter) return false;
      }
      if (needle) {
        return (
          (item.display_name || "").toLowerCase().includes(needle) ||
          (item.copy_name || "").toLowerCase().includes(needle) ||
          (item.contact_note || "").toLowerCase().includes(needle) ||
          (item.preview_snippet || "").toLowerCase().includes(needle) ||
          (item.role_reason || "").toLowerCase().includes(needle) ||
          (item.suggested_reason || "").toLowerCase().includes(needle)
        );
      }
      return true;
    });
  }, [data, roleFilter, query]);

  const visibleItems = useMemo(
    () => filteredItems.slice(0, renderLimit),
    [filteredItems, renderLimit],
  );

  useEffect(() => {
    setRenderLimit(120);
  }, [roleFilter, query, directOnly]);

  useEffect(() => {
    setActiveId((prev) => {
      if (prev && filteredItems.some((x) => x.contact_id === prev)) return prev;
      return filteredItems[0]?.contact_id ?? null;
    });
  }, [filteredItems]);

  const selected = filteredItems.find((x) => x.contact_id === activeId) || null;

  useEffect(() => {
    setRemarkOpen(false);
  }, [selected?.contact_id]);

  const openDirRemark = () => {
    if (!selected) return;
    setCustomRemarkInput(selected.custom_remark || "");
    setContactNoteInput(selected.contact_note || "");
    setRemarkOpen((v) => !v);
  };

  const saveDirRemark = async () => {
    if (!account || !selected || savingRemark) return;
    setSavingRemark(true);
    try {
      const res = await request<{
        contact_id: string;
        display_name: string;
        custom_remark: string;
        copy_name: string;
        contact_note: string;
      }>(`/api/v2/contacts/${encodeURIComponent(selected.contact_id)}/remark`, {
        method: "PATCH",
        body: JSON.stringify({
          account_id: account,
          custom_remark: customRemarkInput,
          contact_note: contactNoteInput,
        }),
      });
      setData((prev) => {
        if (!prev) return prev;
        return {
          ...prev,
          items: prev.items.map((it) =>
            it.contact_id === res.contact_id
              ? {
                  ...it,
                  display_name: res.display_name,
                  custom_remark: res.custom_remark,
                  contact_note: res.contact_note,
                }
              : it,
          ),
        };
      });
      onRoleChanged();
      setRemarkOpen(false);
      notify("已保存联系人备注");
    } catch (reason) {
      notify(messageFor(reason));
    } finally {
      setSavingRemark(false);
    }
  };

  const recomputeCounts = (items: V2ContactDirectoryItem[]) => {
    const counts = {
      all: items.length,
      merchant: 0,
      provider: 0,
      platform: 0,
      unknown: 0,
      suspected: 0,
    };
    for (const x of items) {
      counts[x.role] = (counts[x.role] ?? 0) + 1;
      if (x.is_suspected) counts.suspected += 1;
    }
    return counts;
  };

  const applyRolesLocally = (targetIds: Set<string>, nextRole: Role) => {
    setData((prev) => {
      if (!prev) return prev;
      const nextItems = prev.items.map((item) => {
        if (!targetIds.has(item.contact_id)) return item;
        const nextSuspected = false;
        return {
          ...item,
          role: nextRole,
          role_locked: true,
          role_source: "manual" as const,
          role_reason: "",
          suggested_role: nextRole === "merchant" ? ("merchant" as Role) : item.suggested_role,
          suggested_reason: nextRole === "merchant" ? "" : item.suggested_reason,
          is_suspected: nextSuspected,
          stage: nextRole === "merchant" ? item.stage || "待破冰" : null,
        };
      });
      return {
        ...prev,
        counts: recomputeCounts(nextItems),
        items: nextItems,
      };
    });
  };

  const updateRoles = async (contactIds: string[], nextRole: Role, labelForToast?: string) => {
    if (!account || !contactIds.length || updatingKey) return;
    const key = contactIds.length === 1 ? `${contactIds[0]}:${nextRole}` : `batch:${nextRole}`;
    setUpdatingKey(key);
    try {
      const res = await request<V2RoleUpdateResponse>("/api/v2/contacts/roles", {
        method: "POST",
        body: JSON.stringify({
          account_id: account,
          contact_ids: contactIds,
          role: nextRole,
        }),
      });
      const idSet = new Set(res.updated_contact_ids);
      applyRolesLocally(idSet, nextRole);
      if (contactIds.length > 1) {
        setCheckedIds(new Set());
      }
      onRoleChanged();
      notify(
        labelForToast ||
          (contactIds.length === 1
            ? `已确认设为「${ROLE_LABELS[nextRole]}」并锁定`
            : `已批量将 ${res.updated_count} 位联系人设为「${ROLE_LABELS[nextRole]}」`),
      );
    } catch (reason) {
      notify(messageFor(reason));
    } finally {
      setUpdatingKey(null);
    }
  };

  const toggleChecked = (contactId: string, checked: boolean) => {
    setCheckedIds((prev) => {
      const next = new Set(prev);
      if (checked) next.add(contactId);
      else next.delete(contactId);
      return next;
    });
  };

  const allVisibleChecked =
    visibleItems.length > 0 && visibleItems.every((item) => checkedIds.has(item.contact_id));

  const toggleAllVisible = () => {
    if (allVisibleChecked) {
      setCheckedIds((prev) => {
        const next = new Set(prev);
        for (const item of visibleItems) next.delete(item.contact_id);
        return next;
      });
    } else {
      setCheckedIds((prev) => {
        const next = new Set(prev);
        for (const item of visibleItems) next.add(item.contact_id);
        return next;
      });
    }
  };

  const copyText = async (text: string) => {
    try {
      await navigator.clipboard.writeText(text);
      notify("已复制微信名称");
    } catch {
      notify("复制失败，请检查剪贴板权限");
    }
  };

  const counts = data?.counts || {
    all: 0,
    merchant: 0,
    provider: 0,
    platform: 0,
    unknown: 0,
    suspected: 0,
  };

  const roleTabs: { value: V2DirectoryRoleFilter; label: string; count: number; warn?: boolean }[] = [
    { value: "all", label: "全部建联", count: counts.all },
    ...(counts.suspected > 0 || roleFilter === "suspected"
      ? [{ value: "suspected" as const, label: "疑似非商家", count: counts.suspected, warn: true }]
      : []),
    { value: "merchant", label: "商家", count: counts.merchant },
    { value: "provider", label: "服务商/货代", count: counts.provider },
    { value: "platform", label: "平台同事", count: counts.platform },
    { value: "unknown", label: "非业务/未定", count: counts.unknown },
  ];

  return (
    <section className="ag-workspace" aria-label="联系人身份快捷管理">
      <div className="ag-command-strip ag-command-single">
        <div className="ag-command-top">
          <div className="ag-funnel-rail" role="tablist" aria-label="身份分类筛选">
            {roleTabs.map((tab) => {
              const active = roleFilter === tab.value;
              return (
                <button
                  key={tab.value}
                  type="button"
                  role="tab"
                  aria-selected={active}
                  className={`ag-stage-tab${active ? " active" : ""}${tab.warn && tab.count > 0 ? " has-due" : ""}`}
                  onClick={() => setRoleFilter(tab.value)}
                >
                  {active && (
                    <motion.span
                      className="ag-stage-bg"
                      layoutId="ag-dir-role-pill"
                      transition={SPRING_PILL}
                    />
                  )}
                  <span className="ag-stage-label">{tab.label}</span>
                  <em className="ag-stage-count">{tab.count}</em>
                </button>
              );
            })}
          </div>

          <div className="ag-command-right">
            <button
              type="button"
              className={`ag-stage-chip${directOnly ? " active" : ""}`}
              onClick={() => setDirectOnly((v) => !v)}
              title="默认过滤大群中从未直接互动过的潜水成员；关闭后可查看微信通讯录全量成员"
            >
              {directOnly && <Check size={12} />}
              <span>仅直接沟通</span>
            </button>
            <label className="ag-search compact">
              <Search size={14} />
              <input
                type="search"
                value={query}
                onChange={(e) => setQuery(e.target.value)}
                placeholder="搜索昵称或关键词…"
                aria-label="搜索联系人身份"
              />
            </label>
            {autoSyncControl}
          </div>
        </div>

        {checkedIds.size > 0 && (
          <div className="ag-dir-batch-bar" role="region" aria-label="批量修改身份">
            <span>
              已选 <strong>{checkedIds.size}</strong> 位联系人，批量设为：
            </span>
            <div className="ag-dir-batch-actions">
              {ROLE_OPTIONS.map((opt) => (
                <button
                  key={opt.value}
                  type="button"
                  className="ag-btn ghost"
                  disabled={Boolean(updatingKey)}
                  onClick={() => void updateRoles(Array.from(checkedIds), opt.value)}
                >
                  {opt.label}
                </button>
              ))}
              <button
                type="button"
                className="text-button"
                onClick={() => setCheckedIds(new Set())}
              >
                取消选择
              </button>
            </div>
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

      <div className="ag-split ag-dir-split">
        <aside className="ag-queue-pane ag-dir-list-pane" aria-label="联系人身份列表">
          <div className="ag-pane-caption">
            <label className="ag-dir-select-all">
              <input
                type="checkbox"
                checked={allVisibleChecked}
                onChange={toggleAllVisible}
                aria-label="全选当前可见联系人"
              />
              <span>全选当前列表</span>
            </label>
            <em>共 {filteredItems.length} 人</em>
          </div>

          {busy && !data ? (
            <div className="ag-empty">
              <RefreshCw size={20} className="spin" />
              <span>正在加载联系人名录…</span>
            </div>
          ) : !visibleItems.length ? (
            <div className="ag-empty">
              <Users size={22} />
              <strong>暂无符合筛选条件的联系人</strong>
              <p>可切换顶部身份分类，或关闭右上角「仅直接沟通」检索全量群成员。</p>
            </div>
          ) : (
            <div className="ag-queue-list" role="listbox" aria-label="联系人列表">
              {visibleItems.map((item) => {
                const isSelected = activeId === item.contact_id;
                const isChecked = checkedIds.has(item.contact_id);
                return (
                  <div
                    key={item.contact_id}
                    className={`ag-queue-card ag-dir-card${isSelected ? " selected" : ""}`}
                    onClick={() => setActiveId(item.contact_id)}
                  >
                    <div className="ag-dir-row-top">
                      <label
                        className="ag-dir-check"
                        onClick={(e) => e.stopPropagation()}
                      >
                        <input
                          type="checkbox"
                          checked={isChecked}
                          onChange={(e) => toggleChecked(item.contact_id, e.target.checked)}
                          aria-label={`选择 ${item.display_name}`}
                        />
                      </label>
                      <strong className="ag-dir-name">{item.display_name}</strong>
                      {item.role_locked && (
                        <span className="ag-dir-source locked" title="已由人工确认锁定">
                          <Lock size={10} />
                          人工确认
                        </span>
                      )}
                      {!item.role_locked && item.role_source === "ai" && (
                        <span className="ag-dir-source">AI识别</span>
                      )}
                      {!item.role_locked && item.role_source === "rule" && (
                        <span className="ag-dir-source">规则初筛</span>
                      )}
                      {item.primary_display_name && (
                        <span className="ag-mini-stage" title="已归并到同公司主联系人名下">
                          同公司：{item.primary_display_name}
                        </span>
                      )}
                      {item.stage && !item.primary_display_name && (
                        <span className="ag-mini-stage">{formatStageLabel(item.stage)}</span>
                      )}
                      {item.is_suspected && (
                        <span className="ag-role-warn">
                          疑似{ROLE_LABELS[item.suggested_role] || "非商家"}
                        </span>
                      )}
                      {item.last_activity_at && (
                        <span className="ag-dir-time">
                          {formatBeijingShortTime(item.last_activity_at)}
                        </span>
                      )}
                    </div>

                    {item.preview_snippet && (
                      <p className="ag-queue-preview ag-dir-preview">{item.preview_snippet}</p>
                    )}

                    <div
                      className="ag-dir-role-pills"
                      role="group"
                      aria-label={`${item.display_name} 身份切换`}
                      onClick={(e) => e.stopPropagation()}
                    >
                      {ROLE_OPTIONS.map((opt) => {
                        const activeRole = item.role === opt.value;
                        const isConfirmingSuspectedMerchant =
                          activeRole && opt.value === "merchant" && item.is_suspected;
                        return (
                          <button
                            key={opt.value}
                            type="button"
                            disabled={Boolean(updatingKey)}
                            className={`ag-role-pill${activeRole ? " active" : ""}${isConfirmingSuspectedMerchant ? " needs-confirm" : ""}`}
                            onClick={() => {
                              if (activeRole && item.role_locked && !item.is_suspected) return;
                              void updateRoles(
                                [item.contact_id],
                                opt.value,
                                isConfirmingSuspectedMerchant
                                  ? `已确认 ${item.display_name} 为「商家」并消除疑似提示`
                                  : `已将 ${item.display_name} 设为「${opt.label}」`,
                              );
                            }}
                          >
                            {isConfirmingSuspectedMerchant ? "确认是商家" : opt.shortLabel}
                          </button>
                        );
                      })}
                    </div>
                  </div>
                );
              })}

              {filteredItems.length > renderLimit && (
                <button
                  type="button"
                  className="ag-btn ghost ag-dir-more"
                  onClick={() => setRenderLimit((v) => v + 120)}
                >
                  显示更多（还有 {filteredItems.length - renderLimit} 人）
                </button>
              )}
            </div>
          )}
        </aside>

        <section className="ag-inspector-pane" aria-label="联系人沟通原文预览">
          {!selected || !account ? (
            <div className="ag-empty tall">
              <Users size={24} />
              <strong>点击左侧联系人核对沟通原文</strong>
              <p>可在左侧直接一键切换「商家 / 服务商 / 平台 / 非业务」，无需弹窗确认。</p>
            </div>
          ) : (
            <div className="ag-inspector-inner">
              <header className="ag-inspector-header">
                <div className="ag-inspector-title">
                  <h2>{selected.display_name}</h2>
                  {selected.custom_remark && selected.custom_remark !== selected.copy_name && (
                    <span className="ag-wechat-subname">微信: {selected.copy_name}</span>
                  )}
                  <span className="ag-mini-stage">{ROLE_LABELS[selected.role]}</span>
                  {selected.primary_display_name ? (
                    <span className="ag-company-member-pill">
                      <Building2 size={11} />
                      已归并至：{selected.primary_display_name}
                    </span>
                  ) : (
                    selected.stage && <span className="ag-pill p2">{formatStageLabel(selected.stage)}</span>
                  )}
                </div>
                <div className="ag-inspector-actions">
                  <button
                    type="button"
                    className={`ag-btn ghost${remarkOpen ? " active" : ""}`}
                    onClick={openDirRemark}
                  >
                    <Pencil size={13} />
                    备注
                  </button>
                  <button
                    type="button"
                    className="ag-btn ghost"
                    onClick={() => void copyText(selected.copy_name)}
                  >
                    <Copy size={14} />
                    复制微信名
                  </button>
                  {selected.role === "merchant" && (
                    <button
                      type="button"
                      className="ag-btn solid"
                      onClick={() => onOpenInWorkspace(selected.primary_contact_id || selected.contact_id)}
                    >
                      在工作台跟进
                      <ArrowUpRight size={14} />
                    </button>
                  )}
                </div>
              </header>

              {selected.contact_note && !remarkOpen && (
                <div className="ag-contact-context-strip">
                  <button
                    type="button"
                    className="ag-contact-note-chip"
                    onClick={openDirRemark}
                  >
                    <Pencil size={11} />
                    <span>备注：{selected.contact_note}</span>
                  </button>
                </div>
              )}

              {remarkOpen && (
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
                          void saveDirRemark();
                        } else if (e.key === "Escape") {
                          setRemarkOpen(false);
                        }
                      }}
                      placeholder="填写联系人备注说明…"
                    />
                    <button
                      type="button"
                      className="ag-btn solid"
                      disabled={savingRemark}
                      onClick={() => void saveDirRemark()}
                    >
                      {savingRemark ? "保存中…" : "保存联系人备注"}
                    </button>
                    <button
                      type="button"
                      className="ag-btn ghost"
                      disabled={savingRemark}
                      onClick={() => setRemarkOpen(false)}
                    >
                      取消
                    </button>
                  </div>
                </div>
              )}

              {selected.is_suspected && (
                <div className="ag-role-banner" role="status">
                  <span>
                    <strong>AI 辅助身份判断：</strong>
                    该联系人疑似「{ROLE_LABELS[selected.suggested_role] || selected.suggested_role}」
                    {selected.suggested_reason ? `（${selected.suggested_reason}）` : ""}
                  </span>
                  <div className="ag-role-banner-actions">
                    <button
                      type="button"
                      className="ag-btn ghost"
                      disabled={Boolean(updatingKey)}
                      onClick={() =>
                        void updateRoles(
                          [selected.contact_id],
                          "merchant",
                          `已确认 ${selected.display_name} 为「商家」并忽略提示`,
                        )
                      }
                    >
                      <Check size={14} />
                      确认是商家（忽略）
                    </button>
                    <button
                      type="button"
                      className="ag-btn solid"
                      disabled={Boolean(updatingKey)}
                      onClick={() =>
                        void updateRoles([selected.contact_id], selected.suggested_role)
                      }
                    >
                      改为「{ROLE_LABELS[selected.suggested_role]}」
                    </button>
                  </div>
                </div>
              )}

              <div className="ag-inspector-messages">
                <MessageBrowser
                  key={`${account}:${selected.contact_id}`}
                  contact={{ account_id: account, contact_id: selected.contact_id }}
                  revision={revision}
                  visible
                  jumpTarget={null}
                />
              </div>
            </div>
          )}
        </section>
      </div>
    </section>
  );
}
