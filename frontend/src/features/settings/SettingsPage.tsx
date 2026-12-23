import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";
import {
  AlertTriangle,
  Copy,
  Cpu,
  Eye,
  EyeOff,
  ExternalLink,
  KeyRound,
  LogOut,
  Monitor,
  RefreshCw,
  RotateCcw,
  ShieldBan,
  ShieldCheck,
  Trash2,
  Upload,
  UserCheck,
  UserX,
  X,
} from "lucide-react";
import { messageFor, request } from "../../api/client";
import type {
  AppSettings,
  CloudCollectorOnboardingResponse,
  CloudCollectorSummary,
  Preferences,
  V2AutoPipelineStatus,
  V2PurgedContactItem,
  V2PurgedContactsResponse,
  V2SourceLiveStatus,
} from "../../api/types";
import { Dialog } from "../../components/Dialog";
import { SegmentedControl } from "../../components/SegmentedControl";
import { formatBeijingShortTime } from "../v2/beijingTime";
import { ImportDialog } from "./ImportDialog";
import { ModelConfigDialog } from "./ModelConfigDialog";
import { ModelConnectionStatus } from "./ModelConnectionStatus";

type PersonalBlacklistCandidate = {
  target_type: "contact" | "group";
  target_id: string;
  display_name: string;
  secondary_name?: string;
  subtitle?: string;
};

const AUTO_INTERVAL_OPTIONS = [
  { value: 5, label: "每 5 分钟（最快上限）" },
  { value: 15, label: "每 15 分钟" },
  { value: 30, label: "每 30 分钟" },
  { value: 60, label: "每 60 分钟（默认）" },
  { value: 120, label: "每 120 分钟" },
];

export function SettingsPage({
  settings,
  saving,
  revision = 0,
  syncCompletedSeq = 0,
  active = true,
  onSave,
  onImported,
  onModelChanged,
  onAutoConfigChanged,
  onManualSync,
  onSourceStatusUpdated,
  onLoggedOut,
}: {
  settings: AppSettings;
  saving: boolean;
  revision?: number;
  syncCompletedSeq?: number;
  active?: boolean;
  onSave: (changes: Partial<Preferences>) => Promise<void>;
  onImported?: () => void;
  onModelChanged?: () => void;
  onAutoConfigChanged?: (snap: V2AutoPipelineStatus) => void;
  onManualSync?: () => Promise<void> | void;
  onSourceStatusUpdated?: (status: V2SourceLiveStatus) => void;
  onLoggedOut?: () => void;
}) {
  const isCloudMode = settings.run_mode === "cloud";
  const cloudUser = settings.cloud_user || null;

  const [pwdModalOpen, setPwdModalOpen] = useState(false);
  const [oldPassword, setOldPassword] = useState("");
  const [newPassword, setNewPassword] = useState("");
  const [confirmPassword, setConfirmPassword] = useState("");
  const [showPwdFields, setShowPwdFields] = useState(false);
  const [pwdSaving, setPwdSaving] = useState(false);
  const [pwdMsg, setPwdMsg] = useState("");
  const [pwdErr, setPwdErr] = useState("");
  const [loggingOut, setLoggingOut] = useState(false);

  const [onboarding, setOnboarding] = useState<CloudCollectorOnboardingResponse | null>(null);
  const [onboardingLoading, setOnboardingLoading] = useState(false);
  const [cmdCopied, setCmdCopied] = useState(false);
  const [unbindTarget, setUnbindTarget] = useState<CloudCollectorSummary | null>(null);
  const [unbinding, setUnbinding] = useState(false);
  const [unbindErr, setUnbindErr] = useState("");

  const [personalBlItems, setPersonalBlItems] = useState<
    Array<{
      entry_id: string;
      target_type: "contact" | "group";
      target_id: string;
      match_name: string;
      resolved_name?: string;
      reason: string;
    }>
  >([]);
  const [blType, setBlType] = useState<"contact" | "group">("contact");
  const [blMatchName, setBlMatchName] = useState("");
  const [blSelectedCand, setBlSelectedCand] = useState<PersonalBlacklistCandidate | null>(null);
  const [blCandidates, setBlCandidates] = useState<PersonalBlacklistCandidate[]>([]);
  const [blSearchOpen, setBlSearchOpen] = useState(false);
  const [blSearchLoading, setBlSearchLoading] = useState(false);
  const [blActiveIdx, setBlActiveIdx] = useState(-1);
  const [blBusy, setBlBusy] = useState(false);
  const [blErr, setBlErr] = useState("");
  const blSearchWrapRef = useRef<HTMLDivElement | null>(null);
  const blSearchInputRef = useRef<HTMLInputElement | null>(null);
  const blSelectedPillRef = useRef<HTMLDivElement | null>(null);
  const blSearchReqSeqRef = useRef(0);
  const blDebounceTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const blQueryCacheRef = useRef<Map<string, PersonalBlacklistCandidate[]>>(new Map());

  const [modelOpen, setModelOpen] = useState(false);
  const [infoOpen, setInfoOpen] = useState(false);
  const [importOpen, setImportOpen] = useState(false);
  const [sourceLive, setSourceLive] = useState<V2SourceLiveStatus | null>(null);
  const [probing, setProbing] = useState(false);
  const [probeError, setProbeError] = useState("");

  const [intervalMinutes, setIntervalMinutes] = useState<number>(60);
  const [savingInterval, setSavingInterval] = useState(false);
  const [intervalError, setIntervalError] = useState("");

  const [purgedItems, setPurgedItems] = useState<V2PurgedContactItem[]>([]);
  const [purgedLoading, setPurgedLoading] = useState(false);
  const [unblockingId, setUnblockingId] = useState<string | null>(null);
  const [purgedError, setPurgedError] = useState("");

  const accountId = settings.account_id;
  const disabled = saving || !accountId;
  const onSourceStatusUpdatedRef = useRef(onSourceStatusUpdated);
  onSourceStatusUpdatedRef.current = onSourceStatusUpdated;

  const probeSource = useCallback(async () => {
    if (!accountId || isCloudMode) return;
    setProbing(true);
    setProbeError("");
    try {
      const res = await request<V2SourceLiveStatus>(
        `/api/v2/source/status?${new URLSearchParams({ account_id: accountId })}`,
      );
      setSourceLive(res);
      onSourceStatusUpdatedRef.current?.(res);
    } catch (reason) {
      setProbeError(messageFor(reason));
    } finally {
      setProbing(false);
    }
  }, [accountId, isCloudMode]);

  const loadAutoConfig = useCallback(async () => {
    if (!accountId || isCloudMode) return;
    try {
      const snap = await request<V2AutoPipelineStatus>(
        `/api/v2/pipeline/auto-status?${new URLSearchParams({ account_id: accountId })}`,
      );
      if (typeof snap.interval_minutes === "number" && snap.interval_minutes >= 5) {
        setIntervalMinutes(snap.interval_minutes);
      }
    } catch {}
  }, [accountId, isCloudMode]);

  const loadPurgedList = useCallback(async () => {
    if (!accountId || isCloudMode) return;
    setPurgedLoading(true);
    setPurgedError("");
    try {
      const res = await request<V2PurgedContactsResponse>(
        `/api/v2/contacts/purged?${new URLSearchParams({ account_id: accountId })}`,
      );
      setPurgedItems(Array.isArray(res?.items) ? res.items : []);
    } catch (reason) {
      setPurgedError(messageFor(reason));
    } finally {
      setPurgedLoading(false);
    }
  }, [accountId, isCloudMode]);

  const loadPersonalBlacklist = useCallback(async () => {
    if (!isCloudMode) return;
    try {
      const res = await request<{
        items: Array<{
          entry_id: string;
          target_type: "contact" | "group";
          target_id: string;
          match_name: string;
          resolved_name?: string;
          reason: string;
        }>;
      }>("/api/cloud/me/blacklist");
      setPersonalBlItems(Array.isArray(res?.items) ? res.items : []);
    } catch {}
  }, [isCloudMode]);

  const fetchBlacklistCandidates = useCallback(
    async (typeVal: "contact" | "group", queryVal: string) => {
      if (!isCloudMode) return;
      const seq = ++blSearchReqSeqRef.current;
      const trimmed = queryVal.trim();
      const cacheKey = `${typeVal}:${trimmed.toLowerCase()}`;
      const cached = blQueryCacheRef.current.get(cacheKey);
      if (cached) {
        setBlCandidates(cached);
        setBlSearchLoading(false);
        setBlActiveIdx((prev) => (prev >= 0 && prev < cached.length ? prev : -1));
        return;
      }
      setBlSearchLoading(true);
      try {
        const qs = new URLSearchParams({
          target_type: typeVal,
          q: trimmed,
          limit: "25",
        });
        const res = await request<{ items?: PersonalBlacklistCandidate[] }>(
          `/api/cloud/me/blacklist/candidates?${qs.toString()}`,
        );
        if (seq !== blSearchReqSeqRef.current) return;
        const nextItems = Array.isArray(res?.items) ? res.items : [];
        blQueryCacheRef.current.set(cacheKey, nextItems);
        setBlCandidates(nextItems);
        setBlActiveIdx((prev) => (prev >= 0 && prev < nextItems.length ? prev : -1));
      } catch {
        if (seq === blSearchReqSeqRef.current) {
          setBlCandidates([]);
        }
      } finally {
        if (seq === blSearchReqSeqRef.current) {
          setBlSearchLoading(false);
        }
      }
    },
    [isCloudMode],
  );

  useEffect(() => {
    // Invalidate before every early return, including cache hits and closing the menu.
    blSearchReqSeqRef.current += 1;
    if (!isCloudMode || !blSearchOpen || blSelectedCand || !active) {
      setBlSearchLoading(false);
      return;
    }
    const trimmed = blMatchName.trim();
    const cacheKey = `${blType}:${trimmed.toLowerCase()}`;
    const cached = blQueryCacheRef.current.get(cacheKey);
    if (cached) {
      setBlCandidates(cached);
      setBlSearchLoading(false);
      return;
    }
    setBlCandidates([]);
    setBlSearchLoading(true);
    if (blDebounceTimerRef.current) {
      clearTimeout(blDebounceTimerRef.current);
    }
    blDebounceTimerRef.current = setTimeout(() => {
      void fetchBlacklistCandidates(blType, blMatchName);
    }, 90);
    return () => {
      if (blDebounceTimerRef.current) {
        clearTimeout(blDebounceTimerRef.current);
        blDebounceTimerRef.current = null;
      }
    };
  }, [active, isCloudMode, blSearchOpen, blSelectedCand, blType, blMatchName, fetchBlacklistCandidates]);

  useEffect(() => {
    if (!blSearchOpen) return;
    const onDocMouseDown = (ev: MouseEvent) => {
      if (blSearchWrapRef.current && !blSearchWrapRef.current.contains(ev.target as Node)) {
        setBlSearchOpen(false);
        setBlActiveIdx(-1);
      }
    };
    document.addEventListener("mousedown", onDocMouseDown);
    return () => document.removeEventListener("mousedown", onDocMouseDown);
  }, [blSearchOpen]);

  const loadCloudOnboarding = useCallback(async () => {
    if (!isCloudMode) return;
    setOnboardingLoading(true);
    try {
      const [res] = await Promise.all([
        request<CloudCollectorOnboardingResponse>("/api/cloud/me/collector-onboarding"),
        loadPersonalBlacklist(),
      ]);
      if (res && typeof res.install_command === "string") {
        setOnboarding(res);
      }
    } catch {} finally {
      setOnboardingLoading(false);
    }
  }, [isCloudMode, loadPersonalBlacklist]);

  useEffect(() => {
    if (isCloudMode) {
      void loadCloudOnboarding();
      return;
    }
    void probeSource();
    void loadAutoConfig();
    void loadPurgedList();
  }, [
    isCloudMode,
    loadCloudOnboarding,
    probeSource,
    loadAutoConfig,
    loadPurgedList,
    revision,
    syncCompletedSeq,
  ]);

  useEffect(() => {
    if (active && typeof window !== "undefined" && window.location.hash === "#blacklist") {
      const el = document.getElementById("sync-blacklist");
      el?.scrollIntoView?.({ behavior: "smooth", block: "start" });
    }
  }, [active]);

  const prevActiveRef = useRef(active);
  useEffect(() => {
    if (active && !prevActiveRef.current) {
      if (isCloudMode) {
        void loadCloudOnboarding();
      } else {
        void probeSource();
        void loadAutoConfig();
        void loadPurgedList();
      }
    }
    prevActiveRef.current = active;
  }, [isCloudMode, active, loadCloudOnboarding, probeSource, loadAutoConfig, loadPurgedList]);

  const handlePasswordChange = async (ev: FormEvent) => {
    ev.preventDefault();
    if (!oldPassword || newPassword.length < 6 || pwdSaving) return;
    if (newPassword !== confirmPassword) {
      setPwdErr("两次输入的新密码不一致");
      return;
    }
    setPwdSaving(true);
    setPwdErr("");
    setPwdMsg("");
    try {
      await request("/api/cloud/auth/password", {
        method: "POST",
        body: JSON.stringify({ old_password: oldPassword, new_password: newPassword }),
      });
      setOldPassword("");
      setNewPassword("");
      setConfirmPassword("");
      setPwdModalOpen(false);
      setPwdMsg("密码已更新（其他设备登录会话已自动下线）");
    } catch (err) {
      setPwdErr(messageFor(err));
    } finally {
      setPwdSaving(false);
    }
  };

  const handleLogout = async () => {
    if (loggingOut) return;
    setLoggingOut(true);
    try {
      await request("/api/cloud/auth/logout", { method: "POST" });
    } catch {}
    setLoggingOut(false);
    onLoggedOut?.();
  };

  const confirmSelfUnbindPurge = async () => {
    if (!unbindTarget || unbinding) return;
    setUnbinding(true);
    setUnbindErr("");
    try {
      await request(
        `/api/cloud/me/collectors/${encodeURIComponent(unbindTarget.collector_wxid)}/unbind-purge`,
        { method: "POST" },
      );
      setUnbindTarget(null);
      await loadCloudOnboarding();
      onImported?.();
    } catch (err) {
      const msg = messageFor(err);
      if (msg.includes("不存在") || msg.includes("已解绑") || msg.includes("404")) {
        setUnbindTarget(null);
        await loadCloudOnboarding();
        onImported?.();
      } else {
        setUnbindErr(msg);
      }
    } finally {
      setUnbinding(false);
    }
  };

  const selectBlacklistCandidate = (cand: PersonalBlacklistCandidate) => {
    setBlSelectedCand(cand);
    setBlMatchName(cand.display_name || cand.target_id);
    setBlSearchOpen(false);
    setBlActiveIdx(-1);
    setTimeout(() => blSelectedPillRef.current?.focus(), 0);
  };

  const clearSelectedBlacklistCandidate = () => {
    setBlSelectedCand(null);
    setBlMatchName("");
    setBlSearchOpen(false);
    setBlActiveIdx(-1);
    setTimeout(() => blSearchInputRef.current?.focus(), 0);
  };

  const submitPersonalBlacklist = async () => {
    const raw = blMatchName.trim();
    if (!blSelectedCand && !raw) return;
    if (blBusy) return;
    let payloadType: "contact" | "group" = blType;
    let payloadName = "";
    let payloadId = "";
    if (blSelectedCand) {
      payloadType = blSelectedCand.target_type;
      payloadName = (blSelectedCand.display_name || "").trim();
      payloadId = (blSelectedCand.target_id || "").trim();
    } else if (/^[a-z0-9_.-]+@chatroom$/i.test(raw)) {
      payloadType = "group";
      payloadId = raw;
    } else if (/^(?:wxid_[a-z0-9_-]+|[a-z0-9_.-]+@openim)$/i.test(raw)) {
      payloadType = "contact";
      payloadId = raw;
    } else {
      payloadName = raw;
    }

    setBlBusy(true);
    setBlErr("");
    try {
      await request("/api/cloud/me/blacklist", {
        method: "POST",
        body: JSON.stringify({
          target_type: payloadType,
          match_name: payloadName,
          target_id: payloadId,
        }),
      });
      blQueryCacheRef.current.clear();
      setBlSelectedCand(null);
      setBlMatchName("");
      setBlCandidates([]);
      setBlSearchOpen(false);
      setBlActiveIdx(-1);
      await loadPersonalBlacklist();
      onImported?.();
    } catch (err) {
      setBlErr(messageFor(err));
    } finally {
      setBlBusy(false);
    }
  };

  const handleRemovePersonalBlacklist = async (entryId: string) => {
    if (blBusy) return;
    setBlBusy(true);
    setBlErr("");
    try {
      await request(`/api/cloud/me/blacklist/${encodeURIComponent(entryId)}`, {
        method: "DELETE",
      });
      blQueryCacheRef.current.clear();
      await loadPersonalBlacklist();
      onImported?.();
    } catch (err) {
      setBlErr(messageFor(err));
    } finally {
      setBlBusy(false);
    }
  };

  if (isCloudMode) {
    const collectors =
      onboarding?.collectors && onboarding.collectors.length > 0
        ? onboarding.collectors
        : settings.bound_collectors || [];
    return (
      <div className="ag-settings-bento">
        {/* 1. 个人云端账号与登录安全 */}
        <section className="ag-settings-card">
          <header className="ag-settings-card-head">
            <span className="ag-settings-card-title">
              <UserCheck size={18} aria-hidden="true" />
              个人账号与登录安全
            </span>
            <span className="ag-status-badge ok">
              {cloudUser?.role === "admin" ? "管理员" : "业务跟进"}
            </span>
          </header>

          <div className="ag-kv-list">
            <div className="ag-kv-row">
              <span>姓名 / 登录名</span>
              <strong>
                {cloudUser ? `${cloudUser.display_name}（@${cloudUser.username}）` : "—"}
              </strong>
            </div>
            <div className="ag-kv-row">
              <span>可访问工作区</span>
              <strong>
                {(cloudUser?.allowed_regions || ["eu"])
                  .map((r) => (r === "us" ? "美区 (GLO)" : "欧区 (EU)"))
                  .join(" · ")}
              </strong>
            </div>
            <div className="ag-kv-row">
              <span>登录密码安全</span>
              <strong>已启用</strong>
            </div>
          </div>

          {pwdMsg && (
            <p className="field-hint" role="status">
              {pwdMsg}
            </p>
          )}

          <div className="ag-settings-actions">
            <button
              type="button"
              className="button secondary ag-settings-btn"
              onClick={() => {
                setOldPassword("");
                setNewPassword("");
                setConfirmPassword("");
                setShowPwdFields(false);
                setPwdErr("");
                setPwdModalOpen(true);
              }}
            >
              <KeyRound size={13.5} />
              修改登录密码
            </button>
            <button
              type="button"
              className="button secondary ag-settings-btn"
              disabled={loggingOut}
              onClick={() => void handleLogout()}
            >
              <LogOut size={13.5} />
              {loggingOut ? "正在退出…" : "退出登录"}
            </button>
          </div>

          {pwdModalOpen && (
          <Dialog
            open
            title="修改登录密码"
            onClose={() => !pwdSaving && setPwdModalOpen(false)}
            footer={
              <div className="cloud-modal-footer-actions">
                <button
                  type="button"
                  aria-label="取消修改密码"
                  className="bento-btn ghost sm"
                  disabled={pwdSaving}
                  onClick={() => setPwdModalOpen(false)}
                >
                  取消
                </button>
                <button
                  type="submit"
                  form="cloud-self-pwd-form"
                  className="bento-btn primary sm"
                  disabled={
                    !oldPassword ||
                    newPassword.length < 6 ||
                    newPassword !== confirmPassword ||
                    pwdSaving
                  }
                >
                  {pwdSaving ? "正在保存…" : "保存新密码"}
                </button>
              </div>
            }
          >
            <form
              id="cloud-self-pwd-form"
              className="cloud-modal-form"
              onSubmit={(ev) => void handlePasswordChange(ev)}
            >
              <label className="cloud-form-field">
                <span>当前密码</span>
                <div className="cloud-pwd-input-wrap">
                  <input
                    type={showPwdFields ? "text" : "password"}
                    autoFocus
                    value={oldPassword}
                    onChange={(e) => setOldPassword(e.target.value)}
                    placeholder="请输入当前登录密码"
                    aria-label="当前密码"
                  />
                  <button
                    type="button"
                    className="cloud-pwd-eye-btn"
                    aria-label={showPwdFields ? "隐藏密码明文" : "显示密码明文"}
                    onClick={() => setShowPwdFields((v) => !v)}
                  >
                    {showPwdFields ? <EyeOff size={15} /> : <Eye size={15} />}
                  </button>
                </div>
              </label>
              <label className="cloud-form-field">
                <span>新密码（至少 6 位）</span>
                <input
                  type={showPwdFields ? "text" : "password"}
                  value={newPassword}
                  onChange={(e) => setNewPassword(e.target.value)}
                  placeholder="请输入至少 6 位新密码"
                  aria-label="新密码"
                />
              </label>
              <label className="cloud-form-field">
                <span>确认新密码</span>
                <input
                  type={showPwdFields ? "text" : "password"}
                  value={confirmPassword}
                  onChange={(e) => setConfirmPassword(e.target.value)}
                  placeholder="请再次输入新密码"
                  aria-label="确认新密码"
                />
              </label>
              {confirmPassword && newPassword !== confirmPassword && (
                <p className="ag-purge-error" role="alert">
                  两次输入的新密码不一致，请核对。
                </p>
              )}
              {pwdErr && (
                <p className="ag-purge-error" role="alert">
                  {pwdErr}
                </p>
              )}
            </form>
          </Dialog>
          )}
        </section>

        {/* 2. 名下绑定工作微信采集状态 */}
        <section className="ag-settings-card">
          <header className="ag-settings-card-head">
            <span className="ag-settings-card-title">
              <ShieldCheck size={18} aria-hidden="true" />
              我的工作微信采集状态
            </span>
            <span className={`ag-status-badge ${collectors.some((c) => c.status === "online") ? "ok" : "off"}`}>
              {collectors.length > 0 ? `已绑定 ${collectors.length} 个工作号` : "待安装绑定"}
            </span>
          </header>

          {collectors.length === 0 ? (
            <>
              {onboarding?.install_command && (
                <div className="cloud-install-cmd-banner" style={{ margin: "8px 0 10px" }}>
                  <div>
                    <strong>Mac 终端一键安装并自动绑定命令：</strong>
                    <code>{onboarding.install_command}</code>
                  </div>
                </div>
              )}
              <div className="ag-settings-actions">
                {onboarding?.install_command && (
                  <button
                    type="button"
                    className="button primary ag-settings-btn"
                    onClick={() => {
                      void navigator.clipboard?.writeText(onboarding.install_command);
                      setCmdCopied(true);
                    }}
                  >
                    <Copy size={13.5} />
                    {cmdCopied ? "已复制（请打开 Mac 终端粘贴回车）" : "一键复制安装命令"}
                  </button>
                )}
                <button
                  type="button"
                  className="button secondary ag-settings-btn"
                  disabled={onboardingLoading}
                  onClick={() => {
                    void loadCloudOnboarding();
                    onImported?.();
                  }}
                >
                  <RefreshCw size={13.5} className={onboardingLoading ? "spin" : undefined} />
                  刷新绑定状态
                </button>
              </div>
            </>
          ) : (
            <div className="ag-kv-list">
              {collectors.map((col) => (
                <div key={col.collector_wxid} className="ag-kv-row" style={{ flexWrap: "wrap", gap: "8px" }}>
                  <div>
                    <strong>{col.display_name || col.collector_wxid}</strong>{" "}
                    <span className="crm-muted">({col.collector_wxid})</span>
                    {col.wechat_version ? ` · 微信 v${col.wechat_version}` : ""}
                    <div className="field-hint" style={{ marginTop: 2 }}>
                      {col.status === "online"
                        ? `在线推送中（今日 ${col.pushed_today_count} 条）`
                        : col.status === "account_mismatch"
                          ? "切号熔断暂停（请切回已绑定的工作微信号）"
                          : col.status === "wx_cli_error"
                            ? "本机数据源未就绪（请重新执行下方采集启动命令）"
                            : col.status === "wechat_locked"
                              ? "桌面微信尚未登录或未解锁"
                              : col.last_heartbeat_at
                                ? `最近心跳 ${formatBeijingShortTime(col.last_heartbeat_at)}`
                                : "等待首次连接"}
                    </div>
                    {col.last_error && (
                      <div className="ag-purge-error" style={{ marginTop: 4, fontSize: 12 }}>
                        {col.last_error}
                      </div>
                    )}
                  </div>
                  <div className="ag-settings-actions" style={{ marginTop: 0 }}>
                    {onboarding?.install_command && (
                      <button
                        type="button"
                        className="button secondary ag-settings-btn"
                        onClick={() => {
                          void navigator.clipboard?.writeText(onboarding.install_command);
                          setCmdCopied(true);
                        }}
                      >
                        <Copy size={13} />
                        {cmdCopied ? "已复制（粘贴到 Mac 终端回车）" : "复制重装/重启采集命令"}
                      </button>
                    )}
                    <button
                      type="button"
                      className="button secondary ag-settings-btn"
                      onClick={() => {
                        setUnbindErr("");
                        setUnbindTarget(col);
                      }}
                    >
                      <Trash2 size={13} />
                      选错微信号？解绑并清除该号上云数据
                    </button>
                  </div>
                </div>
              ))}
            </div>
          )}

        </section>

        {/* 3. 个人同步黑名单（每个成员独立维护自己微信不采集的私人好友与非业务群） */}
        <section id="sync-blacklist" className="ag-settings-card" aria-label="我的同步黑名单">
          <header className="ag-settings-card-head">
            <span className="ag-settings-card-title">
              <ShieldBan size={18} aria-hidden="true" />
              我的同步黑名单
            </span>
            <span className="ag-status-badge off">{personalBlItems.length} 项</span>
          </header>

          <div className="cloud-personal-bl-form">
            <div className="bento-role-segment" role="group" aria-label="黑名单目标类型">
              <button
                type="button"
                aria-label="黑名单类型联系人"
                className={`bento-seg-btn${blType === "contact" ? " is-active" : ""}`}
                onClick={() => {
                  setBlType("contact");
                  setBlSelectedCand(null);
                  setBlMatchName("");
                  setBlCandidates([]);
                  setBlSearchOpen(false);
                  setBlActiveIdx(-1);
                }}
              >
                个人联系人
              </button>
              <button
                type="button"
                aria-label="黑名单类型群聊"
                className={`bento-seg-btn${blType === "group" ? " is-active" : ""}`}
                onClick={() => {
                  setBlType("group");
                  setBlSelectedCand(null);
                  setBlMatchName("");
                  setBlCandidates([]);
                  setBlSearchOpen(false);
                  setBlActiveIdx(-1);
                }}
              >
                微信群聊
              </button>
            </div>

            <div className="cloud-personal-bl-search-wrap" ref={blSearchWrapRef}>
              {blSelectedCand ? (
                <div
                  ref={blSelectedPillRef}
                  tabIndex={0}
                  className="cloud-bl-selected-pill"
                  onKeyDown={(ev) => {
                    if (ev.key === "Enter") {
                      ev.preventDefault();
                      void submitPersonalBlacklist();
                    } else if (ev.key === "Backspace" || ev.key === "Delete" || ev.key === "Escape") {
                      ev.preventDefault();
                      clearSelectedBlacklistCandidate();
                    }
                  }}
                >
                  <span className="cloud-bl-selected-text">
                    <strong>{blSelectedCand.display_name}</strong>
                    {blSelectedCand.secondary_name &&
                      blSelectedCand.secondary_name !== blSelectedCand.display_name && (
                        <span className="cloud-bl-suggest-nick">
                          昵称: {blSelectedCand.secondary_name}
                        </span>
                      )}
                  </span>
                  <button
                    type="button"
                    className="cloud-bl-selected-clear"
                    aria-label="清除已选黑名单对象"
                    onClick={clearSelectedBlacklistCandidate}
                  >
                    <X size={13} />
                  </button>
                </div>
              ) : (
                <>
                  <label htmlFor="cloud-personal-bl-search-input" className="sr-only">
                    搜索黑名单联系人或群聊
                  </label>
                  <label htmlFor="cloud-personal-bl-search-input" className="sr-only">
                    黑名单备注或群名
                  </label>
                  <input
                    ref={blSearchInputRef}
                    id="cloud-personal-bl-search-input"
                    type="text"
                    role="combobox"
                    aria-expanded={blSearchOpen}
                    aria-autocomplete="list"
                    aria-controls="cloud-personal-bl-listbox"
                    autoComplete="off"
                    value={blMatchName}
                    onFocus={() => {
                      if (blMatchName.trim().length > 0) {
                        setBlSearchOpen(true);
                      }
                    }}
                    onChange={(e) => {
                      const val = e.target.value;
                      blSearchReqSeqRef.current += 1;
                      setBlMatchName(val);
                      setBlActiveIdx(-1);
                      const trimmed = val.trim();
                      if (trimmed.length > 0) {
                        setBlSearchOpen(true);
                        const cached = blQueryCacheRef.current.get(
                          `${blType}:${trimmed.toLowerCase()}`,
                        );
                        if (cached) {
                          setBlCandidates(cached);
                          setBlSearchLoading(false);
                        } else {
                          setBlCandidates([]);
                          setBlSearchLoading(true);
                        }
                      } else {
                        setBlSearchOpen(false);
                        setBlSearchLoading(false);
                        setBlCandidates([]);
                      }
                    }}
                    onKeyDown={(ev) => {
                      if (ev.key === "ArrowDown") {
                        ev.preventDefault();
                        if (!blSearchOpen) {
                          setBlSearchLoading(true);
                          setBlSearchOpen(true);
                          return;
                        }
                        setBlActiveIdx((prev) =>
                          blCandidates.length === 0 ? -1 : (prev + 1) % blCandidates.length,
                        );
                      } else if (ev.key === "ArrowUp") {
                        ev.preventDefault();
                        if (!blSearchOpen || blCandidates.length === 0) return;
                        setBlActiveIdx((prev) => (prev <= 0 ? blCandidates.length - 1 : prev - 1));
                      } else if (ev.key === "Enter") {
                        ev.preventDefault();
                        ev.stopPropagation();
                        if (blSearchOpen && blActiveIdx >= 0 && blCandidates[blActiveIdx]) {
                          selectBlacklistCandidate(blCandidates[blActiveIdx]);
                        } else if (blMatchName.trim().length > 0) {
                          setBlSearchOpen(true);
                          if (!blSearchLoading && blCandidates.length > 0) {
                            setBlActiveIdx(0);
                          } else {
                            if (blDebounceTimerRef.current) {
                              clearTimeout(blDebounceTimerRef.current);
                              blDebounceTimerRef.current = null;
                            }
                            void fetchBlacklistCandidates(blType, blMatchName);
                          }
                        }
                      } else if (ev.key === "Escape") {
                        setBlSearchOpen(false);
                        setBlActiveIdx(-1);
                      }
                    }}
                    placeholder={
                      blType === "group"
                        ? "输入群名关键字搜索…"
                        : "输入备注名、微信昵称或 wxid 搜索…"
                    }
                  />
                  {blSearchLoading && (
                    <span className="cloud-bl-input-spinner" aria-hidden="true">
                      <RefreshCw size={13} className="spin" />
                    </span>
                  )}
                </>
              )}
              {!blSelectedCand &&
                blSearchOpen &&
                (blSearchLoading || blCandidates.length > 0 || blMatchName.trim() !== "") && (
                  <div
                    id="cloud-personal-bl-listbox"
                    className="cloud-bl-suggest-popover"
                    role="listbox"
                  >
                    {blSearchLoading && blCandidates.length === 0 ? (
                      <div className="cloud-bl-suggest-loading" role="status" aria-live="polite">
                        <RefreshCw size={13.5} className="spin" aria-hidden="true" />
                        <span>
                          {blType === "group" ? "正在搜索匹配群聊…" : "正在搜索匹配联系人…"}
                        </span>
                      </div>
                    ) : blCandidates.length === 0 ? (
                      <div className="cloud-bl-suggest-empty">
                        无已同步匹配项，可直接点右侧「添加黑名单」按此名称拦截
                      </div>
                    ) : (
                      <>
                        {blSearchLoading && (
                          <div className="cloud-bl-suggest-updating" role="status" aria-live="polite">
                            <RefreshCw size={12} className="spin" aria-hidden="true" />
                            <span>正在更新搜索结果…</span>
                          </div>
                        )}
                        {blCandidates.map((cand, idx) => (
                          <button
                            key={`${cand.target_type}:${cand.target_id}`}
                            type="button"
                            role="option"
                            aria-selected={idx === blActiveIdx}
                            className={`cloud-bl-suggest-item${idx === blActiveIdx ? " is-active" : ""}`}
                            onMouseDown={(e) => e.preventDefault()}
                            onMouseEnter={() => setBlActiveIdx(idx)}
                            onClick={() => selectBlacklistCandidate(cand)}
                          >
                            <span className="cloud-bl-suggest-main">
                              <strong>{cand.display_name}</strong>
                              {cand.secondary_name && cand.secondary_name !== cand.display_name && (
                                <span className="cloud-bl-suggest-nick">
                                  昵称: {cand.secondary_name}
                                </span>
                              )}
                            </span>
                            {cand.target_id && cand.target_id !== cand.display_name && (
                              <code className="cloud-bl-suggest-id">{cand.target_id}</code>
                            )}
                          </button>
                        ))}
                      </>
                    )}
                  </div>
                )}
            </div>

            <button
              type="button"
              className="bento-btn danger sm cloud-bl-submit-btn"
              disabled={(!blSelectedCand && !blMatchName.trim()) || blBusy}
              onClick={() => void submitPersonalBlacklist()}
            >
              <ShieldBan size={13} />
              <span>添加黑名单</span>
            </button>
          </div>

          {blErr && (
            <p className="ag-purge-error" role="alert">
              {blErr}
            </p>
          )}

          {personalBlItems.length === 0 ? (
            <div className="field-hint">当前未设置同步黑名单。</div>
          ) : (
            <div className="ag-kv-list">
              {personalBlItems.map((b) => {
                const dispName = b.match_name || b.resolved_name || b.target_id;
                return (
                  <div key={b.entry_id} className="ag-kv-row cloud-bl-saved-row">
                    <div className="cloud-bl-saved-meta">
                      <span className="bento-badge muted">
                        {b.target_type === "group" ? "群聊" : "联系人"}
                      </span>
                      <strong className="cloud-bl-saved-name">{dispName}</strong>
                      {b.target_id && dispName !== b.target_id && (
                        <code className="cloud-bl-saved-id">{b.target_id}</code>
                      )}
                    </div>
                    <button
                      type="button"
                      className="bento-btn ghost xs"
                      style={{ flexShrink: 0 }}
                      aria-label={`移出黑名单 ${b.entry_id}`}
                      disabled={blBusy}
                      onClick={() => void handleRemovePersonalBlacklist(b.entry_id)}
                    >
                      <RotateCcw size={12} />
                      <span>移出</span>
                    </button>
                  </div>
                );
              })}
            </div>
          )}
        </section>

        {/* 4. 个人界面偏好 */}
        <section className="ag-settings-card">
          <header className="ag-settings-card-head">
            <span className="ag-settings-card-title">
              <Monitor size={18} aria-hidden="true" />
              个人界面外观
            </span>
          </header>

          <div className="settings-row">
            <div className="settings-row-copy">
              <strong>主题外观</strong>
            </div>
            <div inert={disabled}>
              <SegmentedControl
                label="外观主题"
                value={settings.preferences.appearance}
                onChange={(appearance) => void onSave({ appearance }).catch(() => {})}
                options={[
                  { value: "system", label: "跟随系统" },
                  { value: "light", label: "浅色" },
                  { value: "dark", label: "深色" },
                ]}
              />
            </div>
          </div>

          <div className="settings-row">
            <div className="settings-row-copy">
              <strong>减少动态效果</strong>
            </div>
            <button
              type="button"
              className="switch"
              role="switch"
              aria-label="减少动态效果"
              aria-checked={settings.preferences.reduce_motion}
              disabled={disabled}
              onClick={() =>
                void onSave({
                  reduce_motion: !settings.preferences.reduce_motion,
                }).catch(() => {})
              }
            >
              <span />
            </button>
          </div>
        </section>

        {unbindTarget && (
          <div
            className="ag-purge-modal-backdrop"
            onMouseDown={(e) => {
              if (e.target === e.currentTarget && !unbinding) setUnbindTarget(null);
            }}
          >
            <div
              className="ag-purge-modal"
              role="dialog"
              aria-modal="true"
              aria-label="解绑微信号并清空上云记录"
            >
              <div className="ag-purge-modal-head">
                <span className="ag-purge-warn-icon" aria-hidden="true">
                  <AlertTriangle size={18} />
                </span>
                <div>
                  <h3>解绑微信号并清空该号上云记录</h3>
                  <p>
                    目标微信号：
                    <strong>
                      {unbindTarget.display_name || unbindTarget.collector_wxid}（{unbindTarget.collector_wxid}）
                    </strong>
                  </p>
                </div>
              </div>
              <ul className="ag-purge-consequences">
                <li>立即吊销该微信号的采集推送令牌，本机采集器停止继续上传；</li>
                <li>物理删除该微信号已上传云端的全部私聊记录、专属群聊、全文检索索引及仅关联该号的孤立联系人与空壳公司（其他同事共有的业务群不受影响）；</li>
                <li>清理完成后，你可重新运行一键安装脚本按昵称选择正确的工作微信号。</li>
              </ul>
              {unbindErr && (
                <p className="ag-purge-error" role="alert">
                  {unbindErr}
                </p>
              )}
              <div className="ag-purge-modal-foot">
                <button
                  type="button"
                  className="ag-btn ghost"
                  disabled={unbinding}
                  onClick={() => setUnbindTarget(null)}
                >
                  取消
                </button>
                <button
                  type="button"
                  className="ag-btn danger-solid"
                  disabled={unbinding}
                  onClick={() => void confirmSelfUnbindPurge()}
                >
                  {unbinding ? "正在解绑并清库…" : "确认解绑并清空云端记录"}
                </button>
              </div>
            </div>
          </div>
        )}
      </div>
    );
  }

  const handleIntervalChange = async (nextMinutes: number) => {
    if (!accountId || savingInterval) return;
    setSavingInterval(true);
    setIntervalError("");
    const prev = intervalMinutes;
    setIntervalMinutes(nextMinutes);
    try {
      const snap = await request<V2AutoPipelineStatus>("/api/v2/pipeline/auto-config", {
        method: "POST",
        body: JSON.stringify({ account_id: accountId, interval_minutes: nextMinutes }),
      });
      if (typeof snap.interval_minutes === "number") {
        setIntervalMinutes(snap.interval_minutes);
      }
      onAutoConfigChanged?.(snap);
    } catch (reason) {
      setIntervalMinutes(prev);
      setIntervalError(messageFor(reason));
    } finally {
      setSavingInterval(false);
    }
  };

  const handleUnblockPurged = async (contactId: string) => {
    if (!accountId || unblockingId) return;
    setUnblockingId(contactId);
    setPurgedError("");
    try {
      await request<{ restored: string }>(
        `/api/v2/contacts/purged/${encodeURIComponent(contactId)}?${new URLSearchParams({ account_id: accountId })}`,
        { method: "DELETE" },
      );
      setPurgedItems((prev) => prev.filter((item) => item.contact_id !== contactId));
    } catch (reason) {
      setPurgedError(messageFor(reason));
    } finally {
      setUnblockingId(null);
    }
  };

  const hasCompatWarn =
    sourceLive?.warning_level === "incompatible" ||
    sourceLive?.warning_level === "account_mismatch";

  const sourceBadgeClass = probing
    ? "ag-status-badge off"
    : sourceLive?.ready
      ? "ag-status-badge ok"
      : hasCompatWarn || sourceLive?.reachable
        ? "ag-status-badge warn"
        : "ag-status-badge off";

  const sourceBadgeLabel = probing
    ? "检测中…"
    : sourceLive?.ready
      ? "在线就绪"
      : hasCompatWarn
        ? "异常告警"
        : sourceLive?.reachable
          ? "已连接未就绪"
          : sourceLive
            ? "未连接"
            : "待检测";

  return (
    <div className="ag-settings-bento">
      {modelOpen && accountId && (
        <ModelConfigDialog
          accountId={accountId}
          onClose={() => setModelOpen(false)}
          onChanged={() => onModelChanged?.()}
        />
      )}

      {/* 1. 微信数据源 (wx-cli) */}
      <section className="ag-settings-card">
        <header className="ag-settings-card-head">
          <span className="ag-settings-card-title">
            <ShieldCheck size={18} aria-hidden="true" />
            微信数据源（wx-cli）
          </span>
          <span className={sourceBadgeClass} role="status">
            {sourceBadgeLabel}
          </span>
        </header>

        <div className="ag-kv-list">
          <div className="ag-kv-row">
            <span>绑定账号</span>
            <strong>
              {accountId
                ? sourceLive?.bound_account_name && sourceLive.bound_account_name !== accountId
                  ? `${sourceLive.bound_account_name}（${accountId}）`
                  : accountId
                : "未绑定"}
            </strong>
          </div>
          <div className="ag-kv-row">
            <span>本地服务地址</span>
            <code>{sourceLive?.base_url || "http://127.0.0.1:9100"}</code>
          </div>
          {sourceLive?.wechat_version && (
            <div className="ag-kv-row">
              <span>本机微信版本</span>
              <strong>
                v{sourceLive.wechat_version}
                {sourceLive.wechat_is_app_store ? "（App Store 版）" : "（官网安装版）"}
              </strong>
            </div>
          )}
          {sourceLive?.cli_version && (
            <div className="ag-kv-row">
              <span>采集组件版本</span>
              <code>{sourceLive.cli_version}</code>
            </div>
          )}
          {typeof sourceLive?.ffmpeg_available === "boolean" && (
            <div className="ag-kv-row">
              <span>高清图与语音解码</span>
              <strong>{sourceLive.ffmpeg_available ? "ffmpeg 已就绪" : "未安装 ffmpeg"}</strong>
            </div>
          )}
          <div className="ag-kv-row">
            <span>最近同步</span>
            <strong>
              {sourceLive?.last_sync_at
                ? formatBeijingShortTime(sourceLive.last_sync_at)
                : "尚无记录"}
            </strong>
          </div>
          <div className="ag-kv-row">
            <label htmlFor="ag-auto-interval-select">自动同步频率</label>
            <select
              id="ag-auto-interval-select"
              aria-label="自动同步频率"
              className="ag-inline-select"
              value={String(intervalMinutes)}
              disabled={!accountId || savingInterval}
              onChange={(ev) => void handleIntervalChange(Number(ev.target.value))}
            >
              {AUTO_INTERVAL_OPTIONS.map((opt) => (
                <option key={opt.value} value={opt.value}>
                  {opt.label}
                </option>
              ))}
            </select>
          </div>
        </div>

        {intervalError && (
          <p className="field-hint" role="alert">
            {intervalError}
          </p>
        )}

        <p className="field-hint">
          {probeError ||
            sourceLive?.message ||
            "通过本机 loopback 接口只读同步微信聊天记录，不向微信发送消息。"}
        </p>
        {sourceLive?.wechat_installed && sourceLive.wechat_is_app_store === false && (
          <p className="field-hint">
            提示：建议在桌面微信「设置 → 通用」中关闭自动更新，避免微信大版本静默升级中断采集。
          </p>
        )}
        {sourceLive?.ffmpeg_available === false && (
          <p className="field-hint">
            提示：未检测到本机 ffmpeg，部分微信 WXGF 高清图与语音转码需终端执行 brew install ffmpeg 并重启 wx-cli。
          </p>
        )}

        <div className="ag-settings-actions">
          <div className="ag-settings-actions-main">
            <button
              type="button"
              className="button secondary ag-settings-btn"
              disabled={!accountId || probing}
              onClick={() => void probeSource()}
            >
              <RefreshCw size={13.5} className={probing ? "spin" : undefined} />
              {probing ? "正在检测…" : "检测连接"}
            </button>
            {onManualSync && (
              <button
                type="button"
                className="button secondary ag-settings-btn is-accent"
                disabled={!accountId}
                onClick={() => void onManualSync()}
              >
                立即同步
              </button>
            )}
          </div>
          <button
            type="button"
            className="ag-settings-help-link"
            onClick={() => setInfoOpen(true)}
          >
            连接说明 <ExternalLink size={12.5} />
          </button>
        </div>
      </section>

      {/* 2. AI 模型服务 */}
      <section className="ag-settings-card">
        <header className="ag-settings-card-head">
          <span className="ag-settings-card-title">
            <Cpu size={18} aria-hidden="true" />
            AI 模型服务
          </span>
          {settings.model.state === "configured" ? (
            <ModelConnectionStatus state={settings.model.connection_state} />
          ) : (
            <span className="ag-status-badge off">未配置</span>
          )}
        </header>

        <div className="ag-kv-list">
          <div className="ag-kv-row">
            <span>当前模型</span>
            <strong>{settings.model.model_id || "尚未接入模型"}</strong>
          </div>
          <div className="ag-kv-row">
            <span>用途</span>
            <strong>联系人身份识别 · 待办提炼 · 备货档案提取</strong>
          </div>
        </div>

        <p className="field-hint">
          支持 DeepSeek 及任意 OpenAI 兼容接口；API 密钥仅保存在本机 Keychain。
        </p>

        <div className="ag-settings-actions">
          <div className="ag-settings-actions-main">
            <button
              type="button"
              className="button primary ag-settings-btn"
              disabled={!accountId}
              onClick={() => setModelOpen(true)}
            >
              {settings.model.state === "configured" ? "修改模型配置" : "配置模型"}
            </button>
          </div>
        </div>
      </section>

      {/* 3. 外观与历史数据 */}
      <section className="ag-settings-card">
        <header className="ag-settings-card-head">
          <span className="ag-settings-card-title">
            <Monitor size={18} aria-hidden="true" />
            外观与历史数据
          </span>
        </header>

        <div className="settings-row">
          <div className="settings-row-copy">
            <strong>主题外观</strong>
            <p>切换界面明暗风格</p>
          </div>
          <div inert={disabled}>
            <SegmentedControl
              label="外观主题"
              value={settings.preferences.appearance}
              onChange={(appearance) =>
                void onSave({ appearance }).catch(() => {})
              }
              options={[
                { value: "system", label: "跟随系统" },
                { value: "light", label: "浅色" },
                { value: "dark", label: "深色" },
              ]}
            />
          </div>
        </div>

        <div className="settings-row">
          <div className="settings-row-copy">
            <strong>减少动态效果</strong>
            <p>系统已启用时会自动遵循</p>
          </div>
          <button
            type="button"
            className="switch"
            role="switch"
            aria-label="减少动态效果"
            aria-checked={settings.preferences.reduce_motion}
            disabled={disabled}
            onClick={() =>
              void onSave({
                reduce_motion: !settings.preferences.reduce_motion,
              }).catch(() => {})
            }
          >
            <span />
          </button>
        </div>

        <div className="settings-row">
          <div className="settings-row-copy">
            <strong>导入历史聊天记录</strong>
            <p>支持 CSV / JSON 预览核对后导入本地库</p>
          </div>
          <button
            type="button"
            className="button secondary ag-settings-btn"
            disabled={disabled}
            onClick={() => setImportOpen(true)}
          >
            <Upload size={13.5} />
            导入文件
          </button>
        </div>
      </section>

      {/* 4. 永久隔离名单（独立防误删管理卡片） */}
      <section className="ag-settings-card">
        <header className="ag-settings-card-head">
          <span className="ag-settings-card-title">
            <UserX size={18} aria-hidden="true" />
            永久隔离名单
          </span>
          <span className="ag-status-badge off" role="status">
            {purgedLoading ? "读取中…" : `${purgedItems.length} 人已隔离`}
          </span>
        </header>

        <p className="field-hint">
          在「联系人身份」页执行确认永久移除的账号会记入此名单，后续微信同步与媒体读取均自动跳过；若误删业务客户可在此一键解除隔离。
        </p>

        {purgedError && (
          <p className="field-hint" role="alert">
            {purgedError}
          </p>
        )}

        {purgedLoading ? (
          <div className="ag-purged-empty">正在读取隔离名单…</div>
        ) : purgedItems.length === 0 ? (
          <div className="ag-purged-empty">
            当前暂无已永久隔离的联系人
          </div>
        ) : (
          <ul className="ag-purged-list">
            {purgedItems.map((item) => (
              <li key={item.contact_id} className="ag-purged-item">
                <div className="ag-purged-meta">
                  <code>{item.masked_id}</code>
                  <span>{formatBeijingShortTime(item.purged_at)} 移除</span>
                </div>
                <button
                  type="button"
                  className="ag-btn ghost ag-btn-xs"
                  disabled={unblockingId === item.contact_id}
                  onClick={() => void handleUnblockPurged(item.contact_id)}
                >
                  <RotateCcw size={12} />
                  {unblockingId === item.contact_id ? "解除中…" : "解除隔离"}
                </button>
              </li>
            ))}
          </ul>
        )}
      </section>

      {importOpen && accountId && (
        <ImportDialog
          accountId={accountId}
          onClose={() => setImportOpen(false)}
          onImported={() => onImported?.()}
        />
      )}

      <Dialog
        open={infoOpen}
        title="本机 wx-cli 连接说明"
        onClose={() => setInfoOpen(false)}
      >
        <p className="field-hint">
          半托头程CRM 通过本机回环地址（默认 <code>http://127.0.0.1:9100</code>）以只读方式拉取微信消息，所有数据仅保存在本机 SQLite 数据库中。
        </p>
        <p className="field-hint">
          如需自定义端口或令牌，可在运行目录 <code>.local/config/source.json</code> 中配置 <code>base_url</code> 与 <code>token_env</code>，随后点击「检测连接」验证即可。
        </p>
      </Dialog>
    </div>
  );
}
