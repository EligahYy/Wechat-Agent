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
  AlertTriangle,
  Search,
  Sparkles,
  Trash2,
  Users,
} from "lucide-react";
import { messageFor, request } from "../../api/client";
import type {
  AppSettings,
  CloudRegion,
  Role,
  V2ContactDirectoryItem,
  V2ContactDirectoryResponse,
  V2ContactsPurgeResponse,
  V2DirectoryRoleFilter,
  V2RoleUpdateResponse,
} from "../../api/types";
import { MessageBrowser } from "../messages/MessageBrowser";
import { CompanySearchCombobox } from "./CompanySearchCombobox";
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

export type IdentityDirectoryViewState = {
  roleFilter: V2DirectoryRoleFilter;
  includeSilent: boolean;
  directoryScope?: "mine" | "region";
  query: string;
  activeId: string | null;
  cachedDirectory: V2ContactDirectoryResponse | null;
};

export function V2IdentityDirectoryPage({
  settings,
  region,
  revision,
  viewState,
  onViewStateChange,
  onRoleChanged,
  onOpenInWorkspace,
  autoSyncControl,
  notify,
}: {
  settings: AppSettings;
  region?: CloudRegion;
  revision: number;
  viewState?: IdentityDirectoryViewState;
  onViewStateChange?: (patch: Partial<IdentityDirectoryViewState>) => void;
  onRoleChanged: () => void;
  onOpenInWorkspace: (contactId: string) => void;
  autoSyncControl?: ReactNode;
  notify: (text: string) => void;
}) {
  const account = settings.account_id;
  const isCloudMode = settings.run_mode === "cloud";
  const effectiveRegion: CloudRegion | undefined =
    region ?? (isCloudMode ? settings.cloud_user?.allowed_regions?.[0] || "eu" : undefined);
  const [localRoleFilter, setLocalRoleFilter] = useState<V2DirectoryRoleFilter>(
    viewState?.roleFilter ?? "all",
  );
  const [localIncludeSilent, setLocalIncludeSilent] = useState<boolean>(
    viewState?.includeSilent ?? false,
  );
  const [localDirectoryScope, setLocalDirectoryScope] = useState<"mine" | "region">(
    viewState?.directoryScope ?? "mine",
  );
  const [localQuery, setLocalQuery] = useState<string>(viewState?.query ?? "");
  const [localActiveId, setLocalActiveId] = useState<string | null>(viewState?.activeId ?? null);

  const roleFilter = viewState ? viewState.roleFilter : localRoleFilter;
  const includeSilent = viewState ? viewState.includeSilent : localIncludeSilent;
  const directoryScope = viewState?.directoryScope ?? localDirectoryScope;
  const query = viewState ? viewState.query : localQuery;
  const activeId = viewState ? viewState.activeId : localActiveId;

  const setRoleFilter = (next: V2DirectoryRoleFilter) => {
    setLocalRoleFilter(next);
    onViewStateChange?.({ roleFilter: next });
  };
  const setIncludeSilent = (next: boolean) => {
    setLocalIncludeSilent(next);
    onViewStateChange?.({ includeSilent: next });
  };
  const setDirectoryScope = (next: "mine" | "region") => {
    setLocalDirectoryScope(next);
    onViewStateChange?.({ directoryScope: next });
  };
  const setQuery = (next: string) => {
    setLocalQuery(next);
    onViewStateChange?.({ query: next });
  };
  const setActiveId = (nextOrUpdater: string | null | ((prev: string | null) => string | null)) => {
    const resolved = typeof nextOrUpdater === "function" ? nextOrUpdater(activeId) : nextOrUpdater;
    setLocalActiveId(resolved);
    if (resolved !== activeId) {
      onViewStateChange?.({ activeId: resolved });
    }
  };

  const [data, setData] = useState<V2ContactDirectoryResponse | null>(
    viewState?.cachedDirectory ?? null,
  );
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [reload, setReload] = useState(0);
  const [checkedIds, setCheckedIds] = useState<Set<string>>(new Set());
  const [updatingKey, setUpdatingKey] = useState<string | null>(null);
  const [renderLimit, setRenderLimit] = useState(120);
  const [remarkOpen, setRemarkOpen] = useState(false);
  const [customRemarkInput, setCustomRemarkInput] = useState("");
  const [savingRemark, setSavingRemark] = useState(false);
  const dirRemarkPopoverRef = useRef<HTMLDivElement | null>(null);

  const [purgeTargets, setPurgeTargets] = useState<V2ContactDirectoryItem[]>([]);
  const [purgeConfirmInput, setPurgeConfirmInput] = useState("");
  const [purgeScopeChoice, setPurgeScopeChoice] = useState<"personal" | "global">("personal");
  const [purging, setPurging] = useState(false);
  const [purgeError, setPurgeError] = useState("");
  const [classifyingAi, setClassifyingAi] = useState(false);

  const isCloudAdmin = isCloudMode && settings.cloud_user?.role === "admin";
  const myCollectorBound = isCloudMode ? (data?.my_collector_bound ?? (settings.bound_collectors?.length ?? 0) > 0) : true;

  const isItemOnMyCollector = (it: V2ContactDirectoryItem): boolean => {
    if (!isCloudMode) return true;
    if (typeof it.is_on_my_collector === "boolean") return it.is_on_my_collector;
    return directoryScope === "mine" && myCollectorBound;
  };

  const canUserPurgeItem = (it: V2ContactDirectoryItem): boolean => {
    if (!isCloudMode || isCloudAdmin) return true;
    return myCollectorBound && isItemOnMyCollector(it);
  };

  useEffect(() => {
    if (!remarkOpen) return;
    const onDown = (ev: MouseEvent) => {
      const t = ev.target as Node | null;
      if (t && dirRemarkPopoverRef.current && !dirRemarkPopoverRef.current.contains(t)) {
        setRemarkOpen(false);
      }
    };
    document.addEventListener("mousedown", onDown);
    return () => document.removeEventListener("mousedown", onDown);
  }, [remarkOpen]);

  const seq = useRef(0);

  useEffect(() => {
    if (!account) return;
    const id = ++seq.current;
    const controller = new AbortController();
    setBusy(true);
    const params = new URLSearchParams({
      account_id: account,
      direct_only: includeSilent ? "false" : "true",
    });
    if (isCloudMode) {
      params.set("scope", directoryScope);
      if (effectiveRegion) {
        params.set("region", effectiveRegion);
      }
    }
    request<V2ContactDirectoryResponse>(`/api/v2/contacts/directory?${params}`, {
      signal: controller.signal,
    })
      .then((res) => {
        if (id !== seq.current) return;
        setData(res);
        onViewStateChange?.({ cachedDirectory: res });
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
  }, [account, revision, reload, includeSilent, isCloudMode, directoryScope, effectiveRegion]);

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
          (item.company_name || item.primary_display_name || "").toLowerCase().includes(needle) ||
          (item.preview_snippet || "").toLowerCase().includes(needle) ||
          (item.role_reason || "").toLowerCase().includes(needle) ||
          (item.suggested_reason || "").toLowerCase().includes(needle) ||
          (item.search_aliases || "").toLowerCase().includes(needle)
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
  }, [roleFilter, query, includeSilent, directoryScope]);

  useEffect(() => {
    setCheckedIds((prev) => {
      if (prev.size === 0) return prev;
      const allowed = new Set(filteredItems.map((it) => it.contact_id));
      let changed = false;
      const next = new Set<string>();
      prev.forEach((id) => {
        if (allowed.has(id)) next.add(id);
        else changed = true;
      });
      return changed ? next : prev;
    });
  }, [filteredItems]);

  useEffect(() => {
    if (!data) return;
    setActiveId((prev) => {
      if (prev && filteredItems.some((x) => x.contact_id === prev)) return prev;
      return filteredItems[0]?.contact_id ?? null;
    });
  }, [data, filteredItems]);

  const selected = filteredItems.find((x) => x.contact_id === activeId) || null;

  useEffect(() => {
    setRemarkOpen(false);
  }, [selected?.contact_id]);

  const openDirRemark = () => {
    if (!selected) return;
    setCustomRemarkInput(selected.custom_remark || "");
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
        company_id?: string | null;
        company_name?: string | null;
      }>(`/api/v2/contacts/${encodeURIComponent(selected.contact_id)}/remark`, {
        method: "PATCH",
        body: JSON.stringify({
          account_id: account,
          custom_remark: customRemarkInput,
        }),
      });
      setData((prev) => {
        if (!prev) return prev;
        const next: V2ContactDirectoryResponse = {
          ...prev,
          items: prev.items.map((it) =>
            it.contact_id === res.contact_id
              ? {
                  ...it,
                  display_name: res.display_name,
                  custom_remark: res.custom_remark,
                  company_id: res.company_id !== undefined ? res.company_id : it.company_id,
                  company_name:
                    typeof res.company_name === "string" ? res.company_name : it.company_name,
                }
              : it,
          ),
        };
        onViewStateChange?.({ cachedDirectory: next });
        return next;
      });
      onRoleChanged();
      setRemarkOpen(false);
      notify("已更新联系人备注名");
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

  const applyRolesLocally = (
    targetIds: Set<string>,
    nextRole: Role,
    companyByContact?: Record<string, { company_id: string; company_name: string }>,
  ) => {
    setData((prev) => {
      if (!prev) return prev;
      const nextItems = prev.items.map((item) => {
        if (!targetIds.has(item.contact_id)) return item;
        const seeded = nextRole === "merchant" ? companyByContact?.[item.contact_id] : undefined;
        return {
          ...item,
          role: nextRole,
          role_locked: true,
          role_source: "manual" as const,
          role_reason: "",
          suggested_role: nextRole === "merchant" ? ("merchant" as Role) : item.suggested_role,
          suggested_reason: nextRole === "merchant" ? "" : item.suggested_reason,
          is_suspected: false,
          stage: nextRole === "merchant" ? item.stage || "新建联" : null,
          company_id:
            nextRole === "merchant" ? seeded?.company_id ?? item.company_id ?? null : null,
          company_name:
            nextRole === "merchant" ? seeded?.company_name ?? item.company_name ?? "" : "",
          primary_contact_id: nextRole === "merchant" ? item.primary_contact_id : null,
          primary_display_name: nextRole === "merchant" ? item.primary_display_name : "",
        };
      });
      const next: V2ContactDirectoryResponse = {
        ...prev,
        counts: recomputeCounts(nextItems),
        items: nextItems,
      };
      onViewStateChange?.({ cachedDirectory: next });
      return next;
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
      applyRolesLocally(idSet, nextRole, res.company_by_contact);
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

  useEffect(() => {
    if (purgeTargets.length === 0 || purging) return;
    const onKey = (ev: KeyboardEvent) => {
      if (ev.key === "Escape") {
        setPurgeTargets([]);
        setPurgeConfirmInput("");
        setPurgeError("");
      }
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [purgeTargets.length, purging]);

  const openPurgeModal = (targets: V2ContactDirectoryItem[]) => {
    const allowedTargets = targets.filter((t) => canUserPurgeItem(t));
    if (!allowedTargets.length) return;
    const adminCanChooseScope =
      isCloudMode && isCloudAdmin && myCollectorBound && allowedTargets.every((t) => isItemOnMyCollector(t));
    setPurgeScopeChoice(isCloudMode && isCloudAdmin && !adminCanChooseScope ? "global" : "personal");
    setPurgeTargets(allowedTargets);
    setPurgeConfirmInput("");
    setPurgeError("");
  };

  const runManualAiClassify = async () => {
    if (!account || classifyingAi) return;
    setClassifyingAi(true);
    try {
      const res = await request<{ classified?: number; remaining?: number }>("/api/v2/contacts/classify-auto", {
        method: "POST",
        body: JSON.stringify({ account_id: account, limit: 120 }),
      });
      setReload((v) => v + 1);
      onRoleChanged();
      notify(`已完成 AI 身份识别（本次更新 ${res?.classified ?? 0} 位联系人）`);
    } catch (reason) {
      notify(messageFor(reason));
    } finally {
      setClassifyingAi(false);
    }
  };

  const closePurgeModal = () => {
    if (purging) return;
    setPurgeTargets([]);
    setPurgeConfirmInput("");
    setPurgeError("");
  };

  const submitPermanentPurge = async () => {
    if (!account || !purgeTargets.length || purging) return;
    if (purgeConfirmInput.trim() !== "确认永久移除") return;
    const targetIds = purgeTargets.map((t) => t.contact_id);
    setPurging(true);
    setPurgeError("");
    try {
      const res = await request<V2ContactsPurgeResponse>("/api/v2/contacts/purge", {
        method: "POST",
        body: JSON.stringify({
          account_id: account,
          contact_ids: targetIds,
          confirm_phrase: purgeConfirmInput.trim(),
          ...(isCloudMode ? { purge_scope: purgeScopeChoice } : {}),
        }),
      });
      const removedSet = new Set(res.purged_contact_ids);
      if (activeId && removedSet.has(activeId)) {
        const curIdx = filteredItems.findIndex((it) => it.contact_id === activeId);
        const nextCandidate =
          filteredItems.slice(Math.max(0, curIdx)).find((it) => !removedSet.has(it.contact_id)) ||
          filteredItems.find((it) => !removedSet.has(it.contact_id)) ||
          null;
        setActiveId(nextCandidate?.contact_id ?? null);
      }
      setData((prev) => {
        if (!prev) return prev;
        const nextItems = prev.items.filter((it) => !removedSet.has(it.contact_id));
        const next: V2ContactDirectoryResponse = {
          ...prev,
          total: nextItems.length,
          counts: recomputeCounts(nextItems),
          items: nextItems,
        };
        onViewStateChange?.({ cachedDirectory: next });
        return next;
      });
      setCheckedIds((prev) => {
        const next = new Set(prev);
        for (const id of removedSet) next.delete(id);
        return next;
      });
      setPurgeTargets([]);
      setPurgeConfirmInput("");
      onRoleChanged();
      notify(`已永久移除 ${res.purged_count} 位联系人，今后不再纳入 wx-cli 采集`);
    } catch (reason) {
      setPurgeError(messageFor(reason));
    } finally {
      setPurging(false);
    }
  };

  const copyText = async (text: string) => {
    if (!text) return;
    try {
      if (navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(text);
        notify("已复制微信名称");
        return;
      }
    } catch {}
    try {
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.setAttribute("readonly", "");
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      const ok = typeof document.execCommand === "function" ? document.execCommand("copy") : false;
      ta.remove();
      if (ok) {
        notify("已复制微信名称");
        return;
      }
    } catch {}
    notify("复制失败，请检查剪贴板权限");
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
            {isCloudMode && (
              <div className="crm-scope-segmented" role="group" aria-label="微信来源范围">
                <button
                  type="button"
                  aria-pressed={directoryScope === "mine"}
                  className={`crm-scope-seg-btn${directoryScope === "mine" ? " is-active" : ""}`}
                  title="仅展示你本人已绑定工作微信上的活跃联系人"
                  onClick={() => setDirectoryScope("mine")}
                >
                  我的微信
                </button>
                <button
                  type="button"
                  aria-pressed={directoryScope === "region"}
                  className={`crm-scope-seg-btn${directoryScope === "region" ? " is-active" : ""}`}
                  title="展示当前大区团队全部工作微信同步的活跃联系人"
                  onClick={() => setDirectoryScope("region")}
                >
                  本区全部
                </button>
              </div>
            )}
            {((data?.hidden_silent_count ?? 0) > 0 || includeSilent) && (
              <div className="crm-scope-segmented" role="group" aria-label="沟通范围筛选">
                <button
                  type="button"
                  aria-pressed={!includeSilent}
                  className={`crm-scope-seg-btn${!includeSilent ? " is-active" : ""}`}
                  title="仅展示有实质业务/日常发言的联系人（自动排除零发言群潜水员与仅打招呼号）"
                  onClick={() => setIncludeSilent(false)}
                >
                  仅有效沟通
                </button>
                <button
                  type="button"
                  aria-pressed={includeSilent}
                  className={`crm-scope-seg-btn${includeSilent ? " is-active" : ""}`}
                  title="包含零发言群潜水员与仅打招呼账号，方便搜索并永久移除私人号"
                  onClick={() => setIncludeSilent(true)}
                >
                  <span>全部含潜水</span>
                  {!includeSilent && (data?.hidden_silent_count ?? 0) > 0 && (
                    <em>+{data!.hidden_silent_count}</em>
                  )}
                </button>
              </div>
            )}
            <button
              type="button"
              className="ag-btn ghost"
              disabled={classifyingAi || busy}
              onClick={() => void runManualAiClassify()}
              title="按20人/批对有发言的未定身份联系人执行 AI 角色识别（商家 / 服务商 / 平台同事）"
            >
              <Sparkles size={13} />
              <span>
                {classifyingAi
                  ? "AI 识别中…"
                  : `AI 识别未定身份${(data?.pending_ai_classify_count ?? 0) > 0 ? ` (${data!.pending_ai_classify_count})` : ""}`}
              </span>
            </button>
            <label className="ag-search compact">
              <Search size={14} />
              <input
                type="search"
                value={query}
                onChange={(e) => setQuery(e.target.value)}
                placeholder="搜索昵称、备注、群名片、曾用名或群名…"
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
                className="ag-btn danger-ghost"
                disabled={
                  Boolean(updatingKey) ||
                  purging ||
                  (data?.items || []).filter((it) => checkedIds.has(it.contact_id) && canUserPurgeItem(it)).length === 0
                }
                onClick={() => {
                  const targets = (data?.items || []).filter((it) => checkedIds.has(it.contact_id));
                  openPurgeModal(targets);
                }}
              >
                <Trash2 size={13} />
                永久移除 ({checkedIds.size})
              </button>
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
            isCloudMode && directoryScope === "mine" && data?.my_collector_bound === false ? (
              <div className="ag-empty">
                <Users size={22} />
                <strong>尚未绑定你的工作微信</strong>
                <p>安装并启动 Mac 工作微信采集器后，这里默认只展示你本人微信上的活跃联系人。</p>
                <button
                  type="button"
                  className="ag-btn ghost"
                  onClick={() => setDirectoryScope("region")}
                >
                  查看本区全部联系人
                </button>
              </div>
            ) : (
              <div className="ag-empty">
                <Users size={22} />
                <strong>暂无符合筛选条件的联系人</strong>
                <p>可切换顶部身份分类或调整搜索关键词。</p>
              </div>
            )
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
                      {(item.company_name || item.primary_display_name) && (
                        <span className="ag-mini-stage" title="当前所属公司档案">
                          公司：{item.company_name || item.primary_display_name}
                        </span>
                      )}
                      {isCloudMode &&
                        directoryScope === "region" &&
                        item.collector_labels &&
                        item.collector_labels.length > 0 && (
                          <span className="ag-dir-source" title="联系人来源工作微信">
                            来自：{item.collector_labels.join(" / ")}
                          </span>
                        )}
                      {item.stage && !(item.company_name || item.primary_display_name) && (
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
                  <div className="ag-popover-wrap" ref={dirRemarkPopoverRef}>
                    <button
                      type="button"
                      className={`ag-remark-trigger-pill${remarkOpen ? " active" : ""}`}
                      onClick={openDirRemark}
                      aria-label="编辑联系人备注名"
                      aria-expanded={remarkOpen}
                    >
                      <Pencil size={11} />
                      <span>备注</span>
                    </button>
                    {remarkOpen && (
                      <div className="ag-remark-bubble" role="dialog" aria-label="修改联系人备注名">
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
                              void saveDirRemark();
                            } else if (e.key === "Escape") {
                              setRemarkOpen(false);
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
                              onClick={() => setRemarkOpen(false)}
                            >
                              取消
                            </button>
                            <button
                              type="button"
                              className="ag-btn solid ag-btn-xs"
                              disabled={savingRemark}
                              onClick={() => void saveDirRemark()}
                            >
                              {savingRemark ? "保存中…" : "保存备注名"}
                            </button>
                          </div>
                        </div>
                      </div>
                    )}
                  </div>
                  {selected.custom_remark && selected.custom_remark !== selected.copy_name && (
                    <span className="ag-wechat-subname">微信: {selected.copy_name}</span>
                  )}
                  <span className="ag-mini-stage">{ROLE_LABELS[selected.role]}</span>
                  {(selected.company_name || selected.primary_display_name) ? (
                    <span className="ag-company-member-pill">
                      <Building2 size={11} />
                      所属公司：{selected.company_name || selected.primary_display_name}
                    </span>
                  ) : (
                    selected.stage && <span className="ag-pill p2">{formatStageLabel(selected.stage)}</span>
                  )}
                </div>
                <div className="ag-inspector-actions">
                  <button
                    type="button"
                    className="ag-btn danger-ghost"
                    disabled={purging || !canUserPurgeItem(selected)}
                    onClick={() => openPurgeModal([selected])}
                  >
                    <Trash2 size={14} />
                    永久移除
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
                      onClick={() => onOpenInWorkspace(selected.company_id || selected.primary_contact_id || selected.contact_id)}
                    >
                      查看公司档案
                      <ArrowUpRight size={14} />
                    </button>
                  )}
                </div>
              </header>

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

              {selected.role === "merchant" && (data?.companies?.length ?? 0) > 0 && (
                <div className="bento-quick-form" style={{ padding: "0 18px 10px" }}>
                  <span className="bento-asset-sub">
                    当前归属公司：<strong>{selected.company_name || "自动种子档案"}</strong>
                  </span>
                  <div style={{ flex: 1, minWidth: 220, maxWidth: 340 }}>
                    <CompanySearchCombobox
                      ariaLabel="将该商家联系人归入指定公司"
                      placeholder="搜索公司名归并该联系人…"
                      clearOnSelect
                      options={(data?.companies || []).map((co) => ({
                        id: co.company_id,
                        label: co.company_name,
                        badge: co.stage,
                      }))}
                      onSelect={(targetCoId) => {
                        if (!targetCoId || !account) return;
                        void request(`/api/v2/companies/${encodeURIComponent(targetCoId)}/contacts`, {
                          method: "POST",
                          body: JSON.stringify({ account_id: account, contact_id: selected.contact_id }),
                        })
                          .then(() => {
                            setReload((v) => v + 1);
                            onRoleChanged();
                            notify("已将该联系人归入目标公司");
                          })
                          .catch((err) => notify(messageFor(err)));
                      }}
                    />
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
                  compact
                />
              </div>
            </div>
          )}
        </section>
      </div>

      {purgeTargets.length > 0 && (
        <div
          className="ag-purge-modal-backdrop"
          onMouseDown={(e) => {
            if (e.target === e.currentTarget) closePurgeModal();
          }}
        >
          <div
            className="ag-purge-modal"
            role="dialog"
            aria-modal="true"
            aria-label="确认永久移除联系人"
          >
            <div className="ag-purge-modal-head">
              <span className="ag-purge-warn-icon" aria-hidden="true">
                <AlertTriangle size={18} />
              </span>
              <div>
                <h3>永久移除并禁止后续采集</h3>
                <p>
                  目标：
                  <strong>
                    {purgeTargets.length === 1
                      ? purgeTargets[0].display_name
                      : `${purgeTargets[0].display_name} 等 ${purgeTargets.length} 位联系人`}
                  </strong>
                </p>
              </div>
            </div>
            {isCloudMode &&
            isCloudAdmin &&
            myCollectorBound &&
            purgeTargets.every((t) => isItemOnMyCollector(t)) ? (
              <div
                className="bento-field"
                role="radiogroup"
                aria-label="移除作用范围"
                style={{ margin: "10px 0", display: "grid", gap: 8 }}
              >
                <label className="ag-kv-row" style={{ cursor: "pointer", justifyContent: "flex-start", gap: 8 }}>
                  <input
                    type="radio"
                    name="purge-scope-choice"
                    checked={purgeScopeChoice === "personal"}
                    onChange={() => setPurgeScopeChoice("personal")}
                  />
                  <span>仅从我本人微信移除（记入我的个人黑名单，不影响其他同事）</span>
                </label>
                <label className="ag-kv-row" style={{ cursor: "pointer", justifyContent: "flex-start", gap: 8 }}>
                  <input
                    type="radio"
                    name="purge-scope-choice"
                    checked={purgeScopeChoice === "global"}
                    onChange={() => setPurgeScopeChoice("global")}
                  />
                  <span>全局永久移除（全团队所有采集微信禁采并物理清除）</span>
                </label>
              </div>
            ) : isCloudMode ? (
              <p className="field-hint" style={{ margin: "8px 0" }}>
                {isCloudAdmin
                  ? "当前将执行「全局永久移除」：加入全团队全局同步黑名单并清理所有席位上的私聊与档案。"
                  : "当前将执行「个人微信永久移除」：记入您的个人同步黑名单并清理您微信同步的私聊，不影响其他同事。"}
              </p>
            ) : null}
            <ul className="ag-purge-consequences">
              <li>当场物理删除作用范围内该联系人的已同步私聊消息、跟进卡片与待办记录；</li>
              <li>加入同步黑名单（误删后可在「设置」页移出恢复）。</li>
            </ul>
            <label className="ag-purge-input-group">
              <span>
                为防误删，请在下方输入 <strong>确认永久移除</strong> 以继续：
              </span>
              <input
                type="text"
                aria-label="永久移除确认口令"
                autoFocus
                value={purgeConfirmInput}
                onChange={(e) => setPurgeConfirmInput(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter" && purgeConfirmInput.trim() === "确认永久移除") {
                    e.preventDefault();
                    void submitPermanentPurge();
                  }
                }}
                placeholder="请输入：确认永久移除"
              />
            </label>
            {purgeError && (
              <p className="ag-purge-error" role="alert">
                {purgeError}
              </p>
            )}
            <div className="ag-purge-modal-foot">
              <button
                type="button"
                className="ag-btn ghost"
                disabled={purging}
                onClick={closePurgeModal}
              >
                取消
              </button>
              <button
                type="button"
                className="ag-btn danger-solid"
                disabled={purging || purgeConfirmInput.trim() !== "确认永久移除"}
                onClick={() => void submitPermanentPurge()}
              >
                {purging ? "正在彻底移除…" : "确认永久移除"}
              </button>
            </div>
          </div>
        </div>
      )}
    </section>
  );
}
