import { useCallback, useEffect, useState } from "react";
import {
  Cpu,
  ExternalLink,
  Monitor,
  RefreshCw,
  ShieldCheck,
  Upload,
} from "lucide-react";
import { messageFor, request } from "../../api/client";
import type {
  AppSettings,
  Preferences,
  V2SourceLiveStatus,
} from "../../api/types";
import { Dialog } from "../../components/Dialog";
import { SegmentedControl } from "../../components/SegmentedControl";
import { formatBeijingShortTime } from "../v2/beijingTime";
import { ImportDialog } from "./ImportDialog";
import { ModelConfigDialog } from "./ModelConfigDialog";
import { ModelConnectionStatus } from "./ModelConnectionStatus";

export function SettingsPage({
  settings,
  saving,
  onSave,
  onImported,
  onModelChanged,
}: {
  settings: AppSettings;
  saving: boolean;
  onSave: (changes: Partial<Preferences>) => Promise<void>;
  onImported?: () => void;
  onModelChanged?: () => void;
}) {
  const [modelOpen, setModelOpen] = useState(false);
  const [infoOpen, setInfoOpen] = useState(false);
  const [importOpen, setImportOpen] = useState(false);
  const [sourceLive, setSourceLive] = useState<V2SourceLiveStatus | null>(null);
  const [probing, setProbing] = useState(false);
  const [probeError, setProbeError] = useState("");

  const accountId = settings.account_id;
  const disabled = saving || !accountId;

  const probeSource = useCallback(async () => {
    if (!accountId) return;
    setProbing(true);
    setProbeError("");
    try {
      const res = await request<V2SourceLiveStatus>(
        `/api/v2/source/status?${new URLSearchParams({ account_id: accountId })}`,
      );
      setSourceLive(res);
    } catch (reason) {
      setProbeError(messageFor(reason));
    } finally {
      setProbing(false);
    }
  }, [accountId]);

  useEffect(() => {
    void probeSource();
  }, [probeSource]);

  const sourceBadgeClass = probing
    ? "ag-status-badge off"
    : sourceLive?.ready
      ? "ag-status-badge ok"
      : sourceLive?.reachable
        ? "ag-status-badge warn"
        : "ag-status-badge off";

  const sourceBadgeLabel = probing
    ? "检测中…"
    : sourceLive?.ready
      ? "在线就绪"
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
            <strong>{accountId || "未绑定"}</strong>
          </div>
          <div className="ag-kv-row">
            <span>本地服务地址</span>
            <code>{sourceLive?.base_url || "http://127.0.0.1:9100"}</code>
          </div>
          <div className="ag-kv-row">
            <span>最近同步</span>
            <strong>
              {sourceLive?.last_sync_at
                ? formatBeijingShortTime(sourceLive.last_sync_at)
                : "尚无记录"}
            </strong>
          </div>
        </div>

        <p className="field-hint">
          {probeError ||
            sourceLive?.message ||
            "通过本机 loopback 接口只读同步微信聊天记录，不向微信发送消息。"}
        </p>

        <div className="ag-preset-row">
          <button
            type="button"
            className="button secondary"
            disabled={!accountId || probing}
            onClick={() => void probeSource()}
          >
            <RefreshCw size={14} className={probing ? "spin" : undefined} />
            {probing ? "正在检测…" : "检测连接"}
          </button>
          <button
            type="button"
            className="button secondary"
            onClick={() => setInfoOpen(true)}
          >
            连接说明 <ExternalLink size={14} />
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

        <div className="ag-preset-row">
          <button
            type="button"
            className="button primary"
            disabled={!accountId}
            onClick={() => setModelOpen(true)}
          >
            {settings.model.state === "configured" ? "修改模型配置" : "配置模型"}
          </button>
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
            className="button secondary"
            disabled={disabled}
            onClick={() => setImportOpen(true)}
          >
            <Upload size={14} />
            导入文件
          </button>
        </div>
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
