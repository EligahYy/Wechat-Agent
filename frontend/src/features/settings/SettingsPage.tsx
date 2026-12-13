import { useCallback, useEffect, useRef, useState } from "react";
import {
  Cpu,
  ExternalLink,
  Monitor,
  RefreshCw,
  RotateCcw,
  ShieldCheck,
  Upload,
  UserX,
} from "lucide-react";
import { messageFor, request } from "../../api/client";
import type {
  AppSettings,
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
}) {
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
    if (!accountId) return;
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
  }, [accountId]);

  const loadAutoConfig = useCallback(async () => {
    if (!accountId) return;
    try {
      const snap = await request<V2AutoPipelineStatus>(
        `/api/v2/pipeline/auto-status?${new URLSearchParams({ account_id: accountId })}`,
      );
      if (typeof snap.interval_minutes === "number" && snap.interval_minutes >= 5) {
        setIntervalMinutes(snap.interval_minutes);
      }
    } catch {}
  }, [accountId]);

  const loadPurgedList = useCallback(async () => {
    if (!accountId) return;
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
  }, [accountId]);

  useEffect(() => {
    void probeSource();
    void loadAutoConfig();
    void loadPurgedList();
  }, [probeSource, loadAutoConfig, loadPurgedList, revision, syncCompletedSeq]);

  const prevActiveRef = useRef(active);
  useEffect(() => {
    if (active && !prevActiveRef.current) {
      void probeSource();
      void loadAutoConfig();
      void loadPurgedList();
    }
    prevActiveRef.current = active;
  }, [active, probeSource, loadAutoConfig, loadPurgedList]);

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
          EU Desk 通过本机回环地址（默认 <code>http://127.0.0.1:9100</code>）以只读方式拉取微信消息，所有数据仅保存在本机 SQLite 数据库中。
        </p>
        <p className="field-hint">
          如需自定义端口或令牌，可在运行目录 <code>.local/config/source.json</code> 中配置 <code>base_url</code> 与 <code>token_env</code>，随后点击「检测连接」验证即可。
        </p>
      </Dialog>
    </div>
  );
}
