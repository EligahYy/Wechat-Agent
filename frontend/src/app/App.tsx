import {OperationHistory} from '../components/OperationHistory';
import {Toast} from "../components/Toast";
import { ContactManager } from "../features/settings/ContactManager";
import { useCallback, useEffect, useRef, useState } from "react";
import {
  LayoutDashboard,
  Settings as SettingsIcon,
  Sun,
  Moon,
  RefreshCw,
  Inbox,
} from "lucide-react";
import { MotionConfig, motion } from "motion/react";
import { request, messageFor } from "../api/client";
import type { AppSettings, Preferences, Operation } from "../api/types";
import { V2WorkspacePage } from "../features/v2/V2WorkspacePage";
import { SettingsPage } from "../features/settings/SettingsPage";
import { Dialog } from "../components/Dialog";
import { OperationDetails } from "../components/OperationDetails";
import { active, useOperations } from "./useOperations";
export function App() {
  const [manageContacts,setManageContacts]=useState(false);
  const [settings, setSettings] = useState<AppSettings | null>(null),
    [loadError, setLoadError] = useState(""),
    [prefError, setPrefError] = useState(""),
    [page, setPage] = useState<"workspace" | "settings">("workspace"),
    [revision, setRevision] = useState(0),
    [saving, setSaving] = useState(false),
    [toast, setToast] = useState(""),
    [theme, setTheme] = useState("light");
  const [recordsOpen, setRecordsOpen] = useState(false),
    [recordsLoading, setRecordsLoading] = useState(false),
    [recordsError, setRecordsError] = useState(""),
    [selectedJob, setSelectedJob] = useState<Operation | null>(null),
    [recordDetailLoading, setRecordDetailLoading] = useState(false),
    [recordDetailError, setRecordDetailError] = useState("");
  const recordRequest = useRef<AbortController | null>(null);
  const recordDetailRef = useRef<HTMLElement | null>(null), revealRecord = useRef(false);
  useEffect(() => () => recordRequest.current?.abort(), [recordsOpen, settings?.account_id]);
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
    void loadSettings();
  }, [loadSettings]);
  const operations = useOperations(settings?.account_id || null, finished);
  useEffect(() => {
    if (recordsOpen && revealRecord.current && recordDetailRef.current) {
      recordDetailRef.current.scrollIntoView({block:"start", behavior:"instant"});
      revealRecord.current = false;
    }
  }, [recordsOpen, selectedJob?.id, recordsLoading, operations.history]);
  useEffect(() => {
    if (!settings) return;
    const media = window.matchMedia("(prefers-color-scheme: dark)");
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
      document.documentElement.dataset.reduceMotion = String(
        settings?.preferences.reduce_motion || false,
      );
      setTheme(actual);
    };
    apply();
    media.addEventListener("change", apply);
    return () => media.removeEventListener("change", apply);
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
  const selectRecord = async (item: Operation, retry = false) => {
    revealRecord.current = false;
    recordRequest.current?.abort();
    setRecordDetailError("");
    setRecordDetailLoading(false);
    if (!retry && selectedJob?.id === item.id) {
      setSelectedJob(null);
      return;
    }
    setSelectedJob(item);
    const controller = new AbortController();
    recordRequest.current = controller;
    setRecordDetailLoading(true);
    try {
      const result = await operations.read(item.id, controller.signal);
      if (!controller.signal.aborted) setSelectedJob(result);
    } catch (reason) {
      if (!controller.signal.aborted) setRecordDetailError(messageFor(reason));
    } finally {
      if (!controller.signal.aborted) setRecordDetailLoading(false);
    }
  };
  const showOperation = (operation: Operation) => {
    revealRecord.current = true;
    recordRequest.current?.abort();
    setRecordDetailLoading(false);
    setRecordDetailError("");
    setRecordsError("");
    operations.remember(operation);
    setSelectedJob(operation);
    setRecordsOpen(true);
  };
  const showRecords = async () => {
    revealRecord.current = false;
    recordRequest.current?.abort();
    setRecordDetailLoading(false);
    setRecordDetailError("");
    setRecordsOpen(true);
    setRecordsLoading(true);
    setRecordsError("");
    setSelectedJob(null);
    try {
      await operations.loadHistory();
    } catch (reason) {
      setRecordsError(messageFor(reason));
    } finally {
      setRecordsLoading(false);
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
  const job = operations.job;
  const current =
    selectedJob &&
    selectedJob.id === job?.id &&
    job?.items &&
    Date.parse(job.updated_at) >= Date.parse(selectedJob.updated_at)
      ? job
      : selectedJob;
  const recordDetail = current && (
    <section ref={recordDetailRef} className="history-detail" id={`record-${current.id}`} role="region" aria-label="记录详情" aria-busy={recordDetailLoading}>
      {recordDetailLoading ? <p className="muted" role="status">正在读取记录详情…</p> : recordDetailError ? (
        <div className="error-banner" role="alert"><span>{recordDetailError}</span><button className="text-button" onClick={() => void selectRecord(current, true)}>重试</button></div>
      ) : <>
        <OperationDetails operation={current} onReview={current.scope.contact_id ? refs => void operations.start(current.scope.contact_id || undefined, "relevance", refs) : undefined} onAction={(action)=>{if(action==='open_model_settings'){setRecordsOpen(false);setManageContacts(false);setPage('settings');}else if(action==='review_contact'){setRecordsOpen(false);setManageContacts(true);setPage('settings');}else if(action==='retry_sync'){void operations.start(current.scope.contact_id || undefined, current.options?.text_strategy === 'relevance' ? 'relevance' : undefined, current.options?.relevance_review_refs);}}} />
        {current.available_actions.includes("resume") && (
          <button className="button secondary" disabled={operations.submitting} onClick={() => void operations.resume(current)}>{current.error_code === "agent_result_unknown" ? "重新提交（可能再次计费）" : "继续整理"}</button>
        )}
        {current.available_actions.includes("stop") && current.id === job?.id && (
          <button className="button secondary" disabled={operations.submitting} onClick={() => void operations.stop()}>停止本次</button>
        )}
      </>}
    </section>
  );
  return (
    <MotionConfig
      reducedMotion={settings.preferences.reduce_motion ? "always" : "user"}
    >
      <div className="app-shell">
        <aside className="sidebar">
          <div className="brand ag-brand">
            <span className="ag-logo-mark" aria-hidden="true">
              <svg viewBox="0 0 32 32" width="22" height="22" fill="none">
                <defs>
                  <linearGradient id="agLogoGrad" x1="4" y1="4" x2="28" y2="28" gradientUnits="userSpaceOnUse">
                    <stop offset="0%" stopColor="currentColor" stopOpacity="1" />
                    <stop offset="100%" stopColor="#60a5fa" stopOpacity="0.95" />
                  </linearGradient>
                </defs>
                <path d="M16 4L26 24.5H20.8L16 14.2L11.2 24.5H6L16 4Z" fill="url(#agLogoGrad)" />
                <circle cx="16" cy="24.5" r="2.6" fill="currentColor" />
              </svg>
            </span>
            <div className="ag-brand-copy">
              <div className="ag-brand-title">
                <strong>EU Desk</strong>
                <span className="ag-ver-tag">v2</span>
              </div>
              <small>半托欧区促单助手</small>
            </div>
          </div>
          <nav aria-label="主导航">
            {(
              [
                { value: "workspace", label: "工作台", icon: LayoutDashboard },
                { value: "settings", label: "设置", icon: SettingsIcon },
              ] as const
            ).map((item) => (
              <button
                type="button"
                className="nav-button"
                key={item.value}
                aria-current={page === item.value ? "page" : undefined}
                onClick={() => setPage(item.value)}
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
                  {item.label}
                </span>
              </button>
            ))}
          </nav>
          <div className="sidebar-bottom ag-sidebar-bottom">
            <div className="ag-sidebar-status" title={settings.account_id || "未绑定工作微信"}>
              <span className={`ag-status-dot${settings.account_id ? " online" : ""}`} />
              <span>{settings.account_id ? "本机微信已连接" : "未绑定微信"}</span>
            </div>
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
        <main className="main">
          <header className="page-header">
            <h1>{page === "workspace" ? "工作台" : "设置"}</h1>
            {page === "workspace" && (
              <div className="header-actions">
                <button
                  className="button primary"
                  disabled={
                    operations.submitting ||
                    !settings.account_id ||
                    job?.state === "stop_requested"
                  }
                  onClick={() =>
                    void (active(job) ? operations.stop() : operations.start())
                  }
                >
                  <RefreshCw size={17} className={active(job) ? "spin" : ""} />
                  {operations.submitting
                    ? "提交中…"
                    : active(job)
                      ? job?.state === "stop_requested"
                        ? "正在停止"
                        : "停止本次"
                      : "同步微信消息"}
                </button>
                <button
                  className="button secondary"
                  disabled={!settings.account_id}
                  onClick={() => void showRecords()}
                >
                  同步记录
                </button>
              </div>
            )}
          </header>
          {prefError && (
            <div className="error-banner" role="alert">
              <span>{prefError}</span>
              <button className="text-button" onClick={() => setPrefError("")}>
                关闭
              </button>
            </div>
          )}
          <div
            hidden={page !== "workspace"}
            className={page === "workspace" ? "page-enter" : undefined}
          >
            <V2WorkspacePage
              settings={settings}
              revision={revision}
              notify={setToast}
            />
          </div>
          <div
            hidden={page !== "settings"}
            className={page === "settings" ? "page-enter" : undefined}
          >
            {manageContacts?<><button className="text-button" onClick={()=>setManageContacts(false)}>返回设置</button><ContactManager settings={settings} revision={revision} onScopeChanged={()=>setRevision(value=>value+1)} onSync={operations.start} operation={job} syncSubmitting={operations.submitting} syncError={operations.error} syncErrorScope={operations.errorScope} onStop={()=>void operations.stop()} onShowOperation={showOperation} notify={setToast}/></>:<SettingsPage
              settings={settings}
              saving={saving}
              onSave={savePreferences}
              onImported={finished}
              onModelChanged={()=>void loadSettings()}
              onManageContacts={()=>setManageContacts(true)}
            />}
          </div>
        </main>
        <Dialog
          open={recordsOpen}
          title="整理记录"
          onClose={() => setRecordsOpen(false)}
          wide
        >
          {recordsError && (
            <div className="error-banner" role="alert">
              <span>{recordsError}</span>
              <button
                className="text-button"
                onClick={() => void showRecords()}
              >
                重试
              </button>
            </div>
          )}
          {recordsLoading ? (
            <p className="muted" role="status">
              正在读取记录…
            </p>
          ) : operations.history.length ? (
            <OperationHistory operations={operations.history} selectedId={current?.id} onSelect={item=>void selectRecord(item)} detail={recordDetail}/>
          ) : (
            <div className="empty-state">
              <Inbox size={28} />
              <strong>暂无整理记录</strong>
            </div>
          )}
        </Dialog>
        {toast && <Toast message={toast} onDismiss={()=>setToast("")}/>}
      </div>
    </MotionConfig>
  );
}
