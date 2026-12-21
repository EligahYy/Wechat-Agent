import { Toast } from "../components/Toast";
import { useCallback, useEffect, useRef, useState } from "react";
import {
  Building2,
  ListTodo,
  Settings as SettingsIcon,
  Sun,
  Moon,
  RefreshCw,
  Pause,
  Play,
  AlertTriangle,
  PanelLeftClose,
  PanelLeftOpen,
  Users,
} from "lucide-react";
import { MotionConfig, motion } from "motion/react";
import { request, messageFor } from "../api/client";
import type {
  AppSettings,
  Preferences,
  V2AutoPipelineStatus,
  V2SourceLiveStatus,
} from "../api/types";
import type { MessageJumpTarget } from "../features/messages/MessageBrowser";
import {
  CompanyArchivePage,
  type CompanyArchiveViewState,
} from "../features/v2/CompanyArchivePage";
import { CompanyBentoRoom } from "../features/v2/CompanyBentoRoom";
import { CompanyChatDrawer } from "../features/v2/CompanyChatDrawer";
import {
  WorkspaceOverviewPage,
  type TodoOverviewViewState,
} from "../features/v2/WorkspaceOverviewPage";
import {
  V2IdentityDirectoryPage,
  type IdentityDirectoryViewState,
} from "../features/v2/V2IdentityDirectoryPage";
import { evaluateAutoPipelineTransition } from "../features/v2/workspaceState";
import { SettingsPage } from "../features/settings/SettingsPage";
import { useOperations } from "./useOperations";

export function App() {
  const [sidebarCollapsed, setSidebarCollapsed] = useState<boolean>(() => {
    try {
      return localStorage.getItem("eu-desk-sidebar-collapsed") === "1";
    } catch {
      return false;
    }
  });
  const toggleSidebarCollapsed = useCallback(() => {
    setSidebarCollapsed((prev) => {
      const next = !prev;
      try {
        localStorage.setItem("eu-desk-sidebar-collapsed", next ? "1" : "0");
      } catch {}
      return next;
    });
  }, []);
  const [returnToPage, setReturnToPage] = useState<"todos" | "companies">("companies");
  const [activeCompanyId, setActiveCompanyId] = useState<string | null>(null);
  const [companyQueueIds, setCompanyQueueIds] = useState<string[]>([]);
  const [todoViewState, setTodoViewState] = useState<TodoOverviewViewState>({
    activeTab: "immediate",
    userPickedTab: false,
    query: "",
    scrollY: 0,
    anchorCompanyId: null,
    steppedInDetail: false,
    cachedFeed: null,
  });
  const [archiveViewState, setArchiveViewState] = useState<CompanyArchiveViewState>({
    stageFilter: "all",
    query: "",
    scrollY: 0,
    anchorCompanyId: null,
    steppedInDetail: false,
    cachedCompanies: null,
  });
  const [directoryViewState, setDirectoryViewState] = useState<IdentityDirectoryViewState>({
    roleFilter: "all",
    includeSilent: false,
    query: "",
    activeId: null,
    cachedDirectory: null,
  });
  const lastAccountIdRef = useRef<string | null>(null);
  const [chatDrawer, setChatDrawer] = useState<{ open: boolean; companyId: string | null; companyName: string; jumpTarget: MessageJumpTarget | null }>({ open: false, companyId: null, companyName: "", jumpTarget: null });
  const [settings, setSettings] = useState<AppSettings | null>(null),
    [loadError, setLoadError] = useState(""),
    [prefError, setPrefError] = useState(""),
    [page, setPage] = useState<"todos" | "companies" | "contacts" | "settings">("todos"),
    [revision, setRevision] = useState(0),
    [syncCompletedSeq, setSyncCompletedSeq] = useState(0),
    [saving, setSaving] = useState(false),
    [toast, setToast] = useState(""),
    [theme, setTheme] = useState("light");
  const settingsRef = useRef<AppSettings | null>(null),
    prefLock = useRef(false);
  const loadSettings = useCallback(async () => {
    try {
      const result = await request<AppSettings>("/api/settings");
      settingsRef.current = result;
      setSettings(result);
      setLoadError("");
    } catch (reason) {
      setLoadError(messageFor(reason));
    }
  }, []);
  useEffect(() => {
    void loadSettings();
  }, [loadSettings]);
  const finished = useCallback(() => {
    setRevision((value) => value + 1);
    setSyncCompletedSeq((value) => value + 1);
    void loadSettings();
  }, [loadSettings]);
  useOperations(settings?.account_id || null, finished);

  const [sourceLive, setSourceLive] = useState<V2SourceLiveStatus | null>(null);
  const [dismissedWarningMsg, setDismissedWarningMsg] = useState("");

  useEffect(() => {
    const accountId = settings?.account_id || null;
    if (lastAccountIdRef.current !== null && lastAccountIdRef.current !== accountId) {
      setTodoViewState({
        activeTab: "immediate",
        userPickedTab: false,
        query: "",
        scrollY: 0,
        anchorCompanyId: null,
        steppedInDetail: false,
        cachedFeed: null,
      });
      setArchiveViewState({
        stageFilter: "all",
        query: "",
        scrollY: 0,
        anchorCompanyId: null,
        steppedInDetail: false,
        cachedCompanies: null,
      });
      setDirectoryViewState({
        roleFilter: "all",
        includeSilent: false,
        query: "",
        activeId: null,
        cachedDirectory: null,
      });
    }
    lastAccountIdRef.current = accountId;
  }, [settings?.account_id]);

  useEffect(() => {
    const accountId = settings?.account_id;
    if (!accountId) {
      setSourceLive(null);
      return;
    }
    let cancelled = false;
    const params = new URLSearchParams({ account_id: accountId });
    void request<V2SourceLiveStatus>(`/api/v2/source/status?${params}`)
      .then((res) => {
        if (!cancelled && res && typeof res.ready === "boolean") {
          setSourceLive(res);
        }
      })
      .catch(() => {});
    return () => {
      cancelled = true;
    };
  }, [settings?.account_id, syncCompletedSeq]);

  const [autoEnabled, setAutoEnabled] = useState(true);
  const [autoRunning, setAutoRunning] = useState(false);
  const [autoStatusText, setAutoStatusText] = useState("自动同步运行中 · 每60分钟");
  const [autoToggling, setAutoToggling] = useState(false);
  const [manualSyncing, setManualSyncing] = useState(false);
  const lastAutoSeqRef = useRef<number | null>(null);

  const applyAutoSnapshot = useCallback((snap: V2AutoPipelineStatus) => {
    const tr = evaluateAutoPipelineTransition(lastAutoSeqRef.current, snap);
    lastAutoSeqRef.current = tr.nextSeq;
    setAutoEnabled(tr.enabled);
    setAutoRunning(tr.running);
    setAutoStatusText(tr.badgeText);
    if (tr.shouldReload) {
      setRevision((v) => v + 1);
      setSyncCompletedSeq((v) => v + 1);
    }
    return tr;
  }, []);

  useEffect(() => {
    lastAutoSeqRef.current = null;
  }, [settings?.account_id]);

  useEffect(() => {
    const accountId = settings?.account_id;
    if (!accountId || (!autoEnabled && !autoRunning)) return;
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout> | null = null;

    if (autoEnabled) {
      void request<V2AutoPipelineStatus>("/api/v2/pipeline/auto-tick", {
        method: "POST",
        body: JSON.stringify({ account_id: accountId, force: false }),
      })
        .then((snap) => {
          if (!cancelled) applyAutoSnapshot(snap);
        })
        .catch(() => {});
    }

    const scheduleNext = (delayMs: number) => {
      if (cancelled) return;
      if (timer) clearTimeout(timer);
      timer = setTimeout(() => void pollAutoStatus(), delayMs);
    };

    const pollAutoStatus = async () => {
      if (cancelled) return;
      if (typeof document !== "undefined" && document.hidden && !autoRunning) {
        scheduleNext(120000);
        return;
      }
      try {
        const params = new URLSearchParams({ account_id: accountId });
        const snap = await request<V2AutoPipelineStatus>(`/api/v2/pipeline/auto-status?${params}`);
        if (cancelled) return;
        const tr = applyAutoSnapshot(snap);
        if (!tr.enabled && !tr.running) {
          return;
        }
        scheduleNext(tr.running ? 4000 : 120000);
      } catch {
        scheduleNext(120000);
      }
    };

    const onVisibility = () => {
      if (typeof document !== "undefined" && !document.hidden && !cancelled) {
        scheduleNext(1500);
      }
    };
    if (typeof document !== "undefined") {
      document.addEventListener("visibilitychange", onVisibility);
    }

    scheduleNext(autoRunning ? 2500 : 3000);
    return () => {
      cancelled = true;
      if (timer) clearTimeout(timer);
      if (typeof document !== "undefined") {
        document.removeEventListener("visibilitychange", onVisibility);
      }
    };
  }, [settings?.account_id, autoEnabled, autoRunning, applyAutoSnapshot]);

  const toggleAutoPipeline = async () => {
    if (!settings?.account_id || autoToggling) return;
    const targetEnabled = !autoEnabled;
    setAutoToggling(true);
    try {
      const snap = await request<V2AutoPipelineStatus>("/api/v2/pipeline/auto-toggle", {
        method: "POST",
        body: JSON.stringify({ account_id: settings.account_id, enabled: targetEnabled }),
      });
      applyAutoSnapshot(snap);
      setToast(targetEnabled ? "已启动全自动同步与待办整理" : "已暂停后台自动同步");
    } catch (reason) {
      setToast(messageFor(reason));
    } finally {
      setAutoToggling(false);
    }
  };

  const triggerManualSync = async () => {
    if (!settings?.account_id || manualSyncing || autoRunning) return;
    setManualSyncing(true);
    try {
      const snap = await request<V2AutoPipelineStatus>("/api/v2/pipeline/auto-tick", {
        method: "POST",
        body: JSON.stringify({
          account_id: settings.account_id,
          force: true,
          manual: true,
        }),
      });
      applyAutoSnapshot(snap);
      if (snap.throttled) {
        const waitSec = snap.manual_cooldown_remaining_seconds || 30;
        setToast(`操作过快，请 ${waitSec} 秒后再试`);
      } else {
        setToast("已触发立即同步与待办整理");
      }
    } catch (reason) {
      setToast(messageFor(reason));
    } finally {
      setManualSyncing(false);
    }
  };

  const [systemReduceMotion, setSystemReduceMotion] = useState(false);

  useEffect(() => {
    if (!settings) return;
    const media = window.matchMedia("(prefers-color-scheme: dark)");
    const reduceMedia = window.matchMedia("(prefers-reduced-motion: reduce)");
    const apply = () => {
      const actual =
        settings?.preferences.appearance === "system"
          ? media.matches
            ? "dark"
            : "light"
          : settings?.preferences.appearance || "light";
      document.documentElement.dataset.theme = actual;
      try {
        localStorage.setItem(
          "wechat-agent-appearance",
          settings.preferences.appearance,
        );
      } catch {}
      const sysReduced = Boolean(reduceMedia.matches);
      setSystemReduceMotion(sysReduced);
      document.documentElement.dataset.reduceMotion = String(
        Boolean(settings?.preferences.reduce_motion || sysReduced),
      );
      setTheme(actual);
    };
    apply();
    media.addEventListener("change", apply);
    reduceMedia.addEventListener("change", apply);
    return () => {
      media.removeEventListener("change", apply);
      reduceMedia.removeEventListener("change", apply);
    };
  }, [settings?.preferences.appearance, settings?.preferences.reduce_motion]);

  useEffect(() => {
    if (!toast) return;
    const timer = setTimeout(() => setToast(""), 3200);
    return () => clearTimeout(timer);
  }, [toast]);

  const savePreferences = async (changes: Partial<Preferences>) => {
    const current = settingsRef.current;
    if (!current?.account_id || prefLock.current)
      throw Error("settings_not_ready");
    prefLock.current = true;
    setSaving(true);
    setPrefError("");
    try {
      const result = await request<AppSettings>("/api/settings", {
        method: "PATCH",
        body: JSON.stringify({
          account_id: current.account_id,
          expected_version: current.version,
          preferences: changes,
        }),
      });
      settingsRef.current = result;
      setSettings(result);
    } catch (reason) {
      setPrefError(messageFor(reason));
      await loadSettings();
      throw reason;
    } finally {
      prefLock.current = false;
      setSaving(false);
    }
  };

  if (!settings)
    return (
      <main className="app-loading">
        {loadError ? (
          <>
            <p role="alert">{loadError}</p>
            <button
              className="button primary"
              onClick={() => void loadSettings()}
            >
              重新连接
            </button>
          </>
        ) : (
          <p className="muted" role="status">
            正在打开工作台…
          </p>
        )}
      </main>
    );

  const effectiveReduceMotion = Boolean(
    settings.preferences.reduce_motion || systemReduceMotion,
  );

  return (
    <MotionConfig
      reducedMotion={effectiveReduceMotion ? "always" : "user"}
      skipAnimations={effectiveReduceMotion}
    >
      <div className={`app-shell${sidebarCollapsed ? " is-sidebar-collapsed" : ""}`}>
        <aside className={`sidebar${sidebarCollapsed ? " is-collapsed" : ""}`}>
          <div className="brand ag-brand">
            <span className="ag-logo-mark temu-mark" aria-hidden="true" data-brand-mark="TEMU">
              <svg viewBox="0 0 32 32" width="28" height="28" fill="none">
                <path d="M5.6 6.2h2.2l.8 2.1-.9.7.9 3.6H4.8l.9-3.6-.9-.7.8-2.1Z" fill="#FFFFFF" />
                <path
                  d="M11.6 10.2c0-1.5 1.2-2.6 2.7-2.6h1.2l.9-1.4 1 .8-.6 1.5c.4.5.6 1.1.6 1.7v2.4h-1.4v-1.6h-3v1.6h-1.4v-2.4Zm-0.5 2.7c1.9.8 4.6.8 6.5 0"
                  stroke="#FFFFFF"
                  strokeWidth="1.15"
                  strokeLinecap="round"
                  strokeLinejoin="round"
                />
                <path d="M19.5 8.1l1.4 2.6h2.1c.7 0 1.2.5 1.2 1.1v.8h-3.6l-1.3-1.8v1.8h-1.1V8.1h1.3Z" fill="#FFFFFF" />
                <path
                  d="M25.4 8.2h3.4l.4 4.4h-4.2l.4-4.4Zm.8 0v-.7a.9.9 0 0 1 1.8 0v.7"
                  stroke="#FFFFFF"
                  strokeWidth="1.15"
                  strokeLinecap="round"
                  strokeLinejoin="round"
                />
                <path
                  d="M3.6 17.4h5.2M6.2 17.4v7.4M10.4 17.4h4.4M10.4 21.1h3.8M10.4 24.8h4.4M10.4 17.4v7.4M16.8 24.8v-7.4l2.5 4.4 2.5-4.4v7.4M24.2 17.4v4.7a2.3 2.3 0 0 0 4.6 0v-4.7"
                  stroke="#FFFFFF"
                  strokeWidth="2.05"
                  strokeLinecap="round"
                  strokeLinejoin="round"
                />
              </svg>
            </span>
            <div className="ag-brand-copy">
              <div className="ag-brand-title">
                <strong>半托头程CRM</strong>
              </div>
              <small>欧区头程跟进工作台</small>
            </div>
            <button
              type="button"
              className="ag-sidebar-collapse-btn"
              aria-label={sidebarCollapsed ? "展开侧边栏" : "收起侧边栏"}
              title={sidebarCollapsed ? "展开侧边栏" : "收起侧边栏"}
              onClick={toggleSidebarCollapsed}
            >
              {sidebarCollapsed ? <PanelLeftOpen size={15} /> : <PanelLeftClose size={15} />}
            </button>
          </div>
          <nav aria-label="主导航">
            {(
              [
                { value: "todos", label: "跟进待办", icon: ListTodo },
                { value: "companies", label: "公司档案", icon: Building2 },
                { value: "contacts", label: "联系人身份", icon: Users },
                { value: "settings", label: "设置", icon: SettingsIcon },
              ] as const
            ).map((item) => (
              <button
                type="button"
                className="nav-button"
                key={item.value}
                aria-label={item.label}
                title={sidebarCollapsed ? item.label : undefined}
                aria-current={page === item.value ? "page" : undefined}
                onClick={() => {
                  setChatDrawer((prev) => (prev.open ? { ...prev, open: false } : prev));
                  if (item.value === "companies") {
                    setActiveCompanyId(null);
                    setReturnToPage("companies");
                  }
                  setPage(item.value);
                }}
              >
                {page === item.value && (
                  <motion.span
                    className="nav-indicator"
                    layoutId="main-navigation"
                    transition={{ type: "spring", stiffness: 400, damping: 36 }}
                  />
                )}
                <span>
                  <item.icon size={19} />
                  <span className="ag-nav-label">{item.label}</span>
                </span>
              </button>
            ))}
          </nav>
          <div className="sidebar-bottom ag-sidebar-bottom">
            {(() => {
              const warnLevel = sourceLive?.warning_level;
              const hasHardWarn = warnLevel === "incompatible" || warnLevel === "account_mismatch";
              const isOffline = sourceLive !== null && !sourceLive.ready && !hasHardWarn;
              const dotClass = !settings.account_id
                ? ""
                : hasHardWarn
                  ? " warn"
                  : isOffline
                    ? ""
                    : " online";
              const statusText = !settings.account_id
                ? "未绑定微信"
                : hasHardWarn
                  ? "采集异常 · 请检查"
                  : isOffline
                    ? "采集服务未就绪"
                    : "本机微信已连接";
              const titleTip = sourceLive?.message || settings.account_id || "未绑定工作微信";
              return (
                <button
                  type="button"
                  className="ag-sidebar-status ag-sidebar-status-btn"
                  title={`${statusText} · ${titleTip}`}
                  onClick={() => setPage("settings")}
                >
                  <span className={`ag-status-dot${dotClass}`} />
                  <span className="ag-status-label">{statusText}</span>
                </button>
              );
            })()}
            <div className="theme-toggle" aria-label="快速切换外观">
              {(
                [
                  { value: "light", label: "切换浅色外观", icon: Sun },
                  { value: "dark", label: "切换深色外观", icon: Moon },
                ] as const
              ).map((item) => (
                <button
                  key={item.value}
                  type="button"
                  aria-label={item.label}
                  aria-pressed={theme === item.value}
                  disabled={saving || !settings.account_id}
                  onClick={() =>
                    void savePreferences({ appearance: item.value }).catch(
                      () => {},
                    )
                  }
                >
                  {theme === item.value && (
                    <motion.span
                      className="theme-indicator"
                      layoutId="theme-indicator"
                      transition={{
                        type: "spring",
                        stiffness: 460,
                        damping: 36,
                      }}
                    />
                  )}
                  <item.icon size={16} />
                </button>
              ))}
            </div>
          </div>
        </aside>
        <main className={`main${page !== "settings" ? " ag-main-immersive" : ""}`}>
          {page === "settings" && (
            <header className="page-header">
              <h1>设置</h1>
            </header>
          )}
          {sourceLive &&
            (sourceLive.warning_level === "incompatible" ||
              sourceLive.warning_level === "account_mismatch") &&
            sourceLive.message &&
            dismissedWarningMsg !== sourceLive.message && (
              <div
                className={`ag-source-warning-banner${sourceLive.warning_level === "account_mismatch" ? " is-danger" : ""}`}
                role="alert"
                aria-label="微信采集兼容性告警"
              >
                <div className="ag-source-warning-copy">
                  <AlertTriangle size={16} aria-hidden="true" />
                  <span>{sourceLive.message}</span>
                </div>
                <div className="ag-source-warning-actions">
                  {page !== "settings" && (
                    <button
                      type="button"
                      className="ag-btn ghost ag-btn-xs"
                      onClick={() => setPage("settings")}
                    >
                      前往设置检查
                    </button>
                  )}
                  <button
                    type="button"
                    className="text-button"
                    onClick={() => setDismissedWarningMsg(sourceLive.message)}
                  >
                    知道了
                  </button>
                </div>
              </div>
            )}
          {prefError && (
            <div className="error-banner" role="alert">
              <span>{prefError}</span>
              <button className="text-button" onClick={() => setPrefError("")}>
                关闭
              </button>
            </div>
          )}
          {(() => {
            const autoSyncControls = (
              <div className="ag-sync-control-group">
                <button
                  type="button"
                  className="ag-sync-now-btn"
                  disabled={manualSyncing || autoRunning || !settings.account_id}
                  onClick={() => void triggerManualSync()}
                  title="立即增量拉取微信新消息并整理待办（最快间隔 30 秒）"
                >
                  <RefreshCw size={12} className={manualSyncing ? "spin" : undefined} />
                  <span>立即同步</span>
                </button>
                <button
                  type="button"
                  className={`ag-sync-compact${!autoEnabled && !autoRunning ? " is-paused" : autoRunning ? " is-running" : " is-active"}`}
                  disabled={autoToggling || !settings.account_id}
                  onClick={() => void toggleAutoPipeline()}
                  title={`${autoStatusText}（点击${autoEnabled ? "暂停" : "启动"}自动同步）`}
                >
                  {autoRunning ? (
                    <RefreshCw size={12} className="spin" />
                  ) : (
                    <span className="ag-auto-dot" aria-hidden="true" />
                  )}
                  <span>
                    {autoToggling
                      ? "切换中…"
                      : autoRunning
                        ? autoStatusText
                        : autoEnabled
                          ? "自动同步"
                          : "已暂停"}
                  </span>
                  {autoEnabled ? <Pause size={11} /> : <Play size={11} />}
                </button>
              </div>
            );
            return (
              <>
                {page === "todos" && (
                  <div className="page-enter">
                    <WorkspaceOverviewPage
                      settings={settings}
                      revision={revision}
                      viewState={todoViewState}
                      onViewStateChange={(patch) =>
                        setTodoViewState((prev) => ({ ...prev, ...patch }))
                      }
                      onOpenCompany={(coId, qIds = []) => {
                        setChatDrawer((prev) => (prev.open ? { ...prev, open: false } : prev));
                        setCompanyQueueIds(qIds.length > 0 ? qIds : [coId]);
                        setReturnToPage("todos");
                        setActiveCompanyId(coId);
                        setPage("companies");
                        try {
                          window.scrollTo(0, 0);
                        } catch {}
                      }}
                      onPreviewEvidence={(coId, coName, target) =>
                        setChatDrawer({
                          open: true,
                          companyId: coId,
                          companyName: coName,
                          jumpTarget: target,
                        })
                      }
                      onCloseEvidence={() =>
                        setChatDrawer((prev) => (prev.open ? { ...prev, open: false } : prev))
                      }
                      autoSyncControl={autoSyncControls}
                      notify={setToast}
                    />
                  </div>
                )}
                {page === "companies" && (
                  <div className="page-enter">
                    {activeCompanyId ? (
                      <CompanyBentoRoom
                        key={activeCompanyId}
                        settings={settings}
                        companyId={activeCompanyId}
                        queueIds={companyQueueIds}
                        revision={revision}
                        backLabel={returnToPage === "todos" ? "返回跟进待办" : "返回公司档案"}
                        onBack={() => {
                          setChatDrawer((prev) => (prev.open ? { ...prev, open: false } : prev));
                          setActiveCompanyId(null);
                          if (returnToPage === "todos") {
                            setPage("todos");
                          }
                        }}
                        onCloseChat={() =>
                          setChatDrawer((prev) => (prev.open ? { ...prev, open: false } : prev))
                        }
                        onNavigateCompany={(nextId) => {
                          setActiveCompanyId(nextId);
                          if (returnToPage === "todos") {
                            setTodoViewState((prev) => ({
                              ...prev,
                              anchorCompanyId: nextId,
                              steppedInDetail: true,
                            }));
                          } else {
                            setArchiveViewState((prev) => ({
                              ...prev,
                              anchorCompanyId: nextId,
                              steppedInDetail: true,
                            }));
                          }
                          setChatDrawer((prev) =>
                            prev.open
                              ? { ...prev, companyId: nextId, jumpTarget: null }
                              : prev,
                          );
                          try {
                            window.scrollTo(0, 0);
                          } catch {}
                        }}
                        onCompanyMergedInto={(absorbedId, targetId) => {
                          setCompanyQueueIds((prev) => {
                            const filtered = prev.filter((id) => id !== absorbedId);
                            return filtered.includes(targetId) ? filtered : [targetId, ...filtered];
                          });
                          setRevision((v) => v + 1);
                          setActiveCompanyId(targetId);
                          if (returnToPage === "todos") {
                            setTodoViewState((prev) => ({
                              ...prev,
                              anchorCompanyId: targetId,
                              steppedInDetail: true,
                            }));
                          } else {
                            setArchiveViewState((prev) => ({
                              ...prev,
                              anchorCompanyId: targetId,
                              steppedInDetail: true,
                            }));
                          }
                          setChatDrawer((prev) =>
                            prev.open ? { ...prev, companyId: targetId, jumpTarget: null } : prev,
                          );
                          try {
                            window.scrollTo(0, 0);
                          } catch {}
                        }}
                        onCompanyLoaded={(loadedName) => {
                          setChatDrawer((prev) =>
                            prev.open && prev.companyId === activeCompanyId && prev.companyName !== loadedName
                              ? { ...prev, companyName: loadedName }
                              : prev,
                          );
                        }}
                        onCompanyDeleted={(delId) => {
                          const remaining = companyQueueIds.filter((id) => id !== delId);
                          setCompanyQueueIds(remaining);
                          setActiveCompanyId(null);
                          setChatDrawer((prev) => (prev.companyId === delId ? { ...prev, open: false } : prev));
                          setRevision((v) => v + 1);
                          if (returnToPage === "todos") {
                            setPage("todos");
                          }
                        }}
                        onOpenChat={(target = null, coName = "公司沟通原文") =>
                          setChatDrawer({
                            open: true,
                            companyId: activeCompanyId,
                            companyName: coName,
                            jumpTarget: target,
                          })
                        }
                        autoSyncControl={autoSyncControls}
                        notify={setToast}
                      />
                    ) : (
                      <CompanyArchivePage
                        settings={settings}
                        revision={revision}
                        viewState={archiveViewState}
                        onViewStateChange={(patch) =>
                          setArchiveViewState((prev) => ({ ...prev, ...patch }))
                        }
                        onOpenCompany={(coId, qIds = []) => {
                          setCompanyQueueIds(qIds.length > 0 ? qIds : [coId]);
                          setReturnToPage("companies");
                          setActiveCompanyId(coId);
                          try {
                            window.scrollTo(0, 0);
                          } catch {}
                        }}
                        autoSyncControl={autoSyncControls}
                        notify={setToast}
                      />
                    )}
                  </div>
                )}
                {page === "contacts" && (
                  <div className="page-enter">
                    <V2IdentityDirectoryPage
                      settings={settings}
                      revision={revision}
                      viewState={directoryViewState}
                      onViewStateChange={(patch) =>
                        setDirectoryViewState((prev) => ({ ...prev, ...patch }))
                      }
                      onRoleChanged={() => {
                        setRevision((v) => v + 1);
                      }}
                      onOpenInWorkspace={(targetCompanyId) => {
                        setReturnToPage("companies");
                        if (targetCompanyId && targetCompanyId.startsWith("cmp_")) {
                          setCompanyQueueIds([targetCompanyId]);
                          setActiveCompanyId(targetCompanyId);
                        } else {
                          setActiveCompanyId(null);
                        }
                        setPage("companies");
                      }}
                      autoSyncControl={autoSyncControls}
                      notify={setToast}
                    />
                  </div>
                )}
                <CompanyChatDrawer
                  open={chatDrawer.open && (page === "todos" || page === "companies")}
                  accountId={settings.account_id || ""}
                  companyId={chatDrawer.companyId}
                  companyName={chatDrawer.companyName}
                  revision={revision}
                  jumpTarget={chatDrawer.jumpTarget}
                  onClose={() => setChatDrawer((prev) => ({ ...prev, open: false }))}
                />
              </>
            );
          })()}
          <div
            hidden={page !== "settings"}
            className={page === "settings" ? "page-enter" : undefined}
          >
            <SettingsPage
              settings={settings}
              saving={saving}
              revision={revision}
              syncCompletedSeq={syncCompletedSeq}
              active={page === "settings"}
              onSave={savePreferences}
              onImported={finished}
              onModelChanged={() => void loadSettings()}
              onAutoConfigChanged={applyAutoSnapshot}
              onManualSync={triggerManualSync}
              onSourceStatusUpdated={setSourceLive}
            />
          </div>
        </main>
        {toast && <Toast message={toast} onDismiss={() => setToast("")} />}
      </div>
    </MotionConfig>
  );
}
