import { useEffect, useRef, useState } from "react";
import { Check, ClipboardPaste, Copy, Eye, EyeOff, RefreshCw, Sparkles } from "lucide-react";
import { messageFor, request } from "../../api/client";
import { Dialog } from "../../components/Dialog";
import { FormField } from "../../components/FormField";
import { SelectField } from "../../components/SelectField";
import { ModelConnectionStatus } from "./ModelConnectionStatus";

export type ModelSettings = {
  account_id: string;
  version: number;
  configured: boolean;
  endpoint?: string;
  model_id?: string;
  response_mode?: string;
  context_tokens?: number;
  max_output_tokens?: number;
  runtime_ready?: boolean;
  connection: {
    state: string;
    code?: string | null;
    capacity_verified: boolean;
    vision_verified: boolean;
  };
};

const MODEL_PRESETS = [
  {
    id: "deepseek",
    label: "DeepSeek 官方",
    endpoint: "https://api.deepseek.com/chat/completions",
    model: "deepseek-chat",
    mode: "json_object",
    context: "64000",
    output: "4096",
  },
  {
    id: "openai",
    label: "OpenAI 兼容",
    endpoint: "https://api.openai.com/v1/chat/completions",
    model: "gpt-4o-mini",
    mode: "json_object",
    context: "128000",
    output: "4096",
  },
] as const;

async function writeClipboardText(value: string): Promise<boolean> {
  if (!value) return false;
  if (navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(value);
      return true;
    } catch {
      // Fallback to hidden textarea copy for macOS WKWebView/Safari async gesture policies
    }
  }
  try {
    const ta = document.createElement("textarea");
    ta.value = value;
    ta.setAttribute("readonly", "");
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    ta.style.pointerEvents = "none";
    document.body.appendChild(ta);
    ta.focus();
    ta.select();
    const ok = typeof document.execCommand === "function" ? document.execCommand("copy") : false;
    document.body.removeChild(ta);
    return ok;
  } catch {
    return false;
  }
}

export function ModelConfigDialog({
  accountId,
  onClose,
  onChanged,
}: {
  accountId: string;
  onClose: () => void;
  onChanged: () => void;
}) {
  const [saved, setSaved] = useState<ModelSettings | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState("loading");
  const [endpoint, setEndpoint] = useState("");
  const [model, setModel] = useState("");
  const [secret, setSecret] = useState("");
  const [secretEdited, setSecretEdited] = useState(false);
  const [revealedSecret, setRevealedSecret] = useState("");
  const [showSecret, setShowSecret] = useState(false);
  const [secretActionBusy, setSecretActionBusy] = useState(false);
  const [copyNotice, setCopyNotice] = useState("");
  const [mode, setMode] = useState("json_object");
  const [context, setContext] = useState("64000");
  const [output, setOutput] = useState("4096");
  const mounted = useRef(true);
  const noticeTimer = useRef<number | null>(null);

  const flashNotice = (msg: string) => {
    if (!mounted.current) return;
    setCopyNotice(msg);
    if (noticeTimer.current) window.clearTimeout(noticeTimer.current);
    noticeTimer.current = window.setTimeout(() => {
      if (mounted.current) setCopyNotice("");
    }, 2200);
  };

  const apply = (value: ModelSettings) => {
    setSaved(value);
    setEndpoint(value.endpoint || "");
    setModel(value.model_id || "");
    setMode(value.response_mode || "json_object");
    setContext(value.context_tokens ? String(value.context_tokens) : "64000");
    setOutput(value.max_output_tokens ? String(value.max_output_tokens) : "4096");
    setSecret("");
    setSecretEdited(false);
    setRevealedSecret("");
    setShowSecret(false);
  };

  useEffect(() => {
    mounted.current = true;
    const controller = new AbortController();
    request<ModelSettings>(
      `/api/model?${new URLSearchParams({ account_id: accountId })}`,
      { signal: controller.signal },
    )
      .then((value) => {
        if (mounted.current && !controller.signal.aborted) {
          apply(value);
          if (value.configured && value.connection.state !== "running") {
            onChanged();
          }
        }
      })
      .catch((reason) => {
        if (!controller.signal.aborted) setError(messageFor(reason));
      })
      .finally(() => {
        if (mounted.current) setBusy("");
      });
    return () => {
      mounted.current = false;
      if (noticeTimer.current) window.clearTimeout(noticeTimer.current);
      controller.abort();
    };
  }, [accountId]);

  useEffect(() => {
    if (saved?.connection.state !== "running") return;
    const controller = new AbortController();
    const timer = window.setInterval(() => {
      request<ModelSettings>(
        `/api/model?${new URLSearchParams({ account_id: accountId })}`,
        { signal: controller.signal },
      )
        .then((value) => {
          if (mounted.current && !controller.signal.aborted) {
            setSaved((previous) =>
              previous?.version === value.version ? value : previous,
            );
            if (value.connection.state !== "running") onChanged();
          }
        })
        .catch(() => {});
    }, 1000);
    return () => {
      window.clearInterval(timer);
      controller.abort();
    };
  }, [accountId, saved?.connection.state]);

  const trimmedSecret = secret.trim();
  const hasNewSecret =
    secretEdited &&
    Boolean(trimmedSecret) &&
    (!saved?.configured || !revealedSecret || trimmedSecret !== revealedSecret);

  const dirty =
    !!saved &&
    (hasNewSecret ||
      endpoint !== (saved.endpoint || "") ||
      model !== (saved.model_id || "") ||
      mode !== (saved.response_mode || "json_object") ||
      context !== (saved.context_tokens ? String(saved.context_tokens) : "64000") ||
      output !== (saved.max_output_tokens ? String(saved.max_output_tokens) : "4096"));

  const fetchSavedSecret = async (): Promise<string> => {
    if (revealedSecret) return revealedSecret;
    if (!saved?.configured) return "";
    setSecretActionBusy(true);
    setError("");
    try {
      const res = await request<{ api_key: string }>("/api/model/reveal", {
        method: "POST",
        body: JSON.stringify({ account_id: accountId }),
      });
      const key = (res?.api_key || "").trim();
      if (mounted.current) setRevealedSecret(key);
      return key;
    } catch (reason) {
      if (mounted.current) setError(messageFor(reason));
      return "";
    } finally {
      if (mounted.current) setSecretActionBusy(false);
    }
  };

  const handleToggleSecretVisibility = async () => {
    if (showSecret) {
      setShowSecret(false);
      return;
    }
    if (!secretEdited && saved?.configured && !revealedSecret) {
      const key = await fetchSavedSecret();
      if (!key) return;
    }
    if (mounted.current) setShowSecret(true);
  };

  const handleCopySecret = async () => {
    const currentVal = secretEdited ? trimmedSecret : revealedSecret;
    const targetKey = currentVal || (await fetchSavedSecret());
    if (!targetKey) return;
    const ok = await writeClipboardText(targetKey);
    if (ok) flashNotice("已复制 API 密钥");
  };

  const handlePasteSecret = async () => {
    if (!navigator.clipboard?.readText) return;
    setError("");
    try {
      const clip = (await navigator.clipboard.readText()).trim();
      if (!clip) return;
      setSecret(clip);
      setSecretEdited(true);
      flashNotice("已粘贴 API 密钥");
    } catch {
      setError("无法读取剪贴板，请直接点击输入框按 Cmd+V / Ctrl+V 粘贴。");
    }
  };

  const handleCopyField = async (val: string, label: string) => {
    const clean = val.trim();
    if (!clean) return;
    const ok = await writeClipboardText(clean);
    if (ok) flashNotice(`已复制${label}`);
  };

  const applyPreset = (preset: (typeof MODEL_PRESETS)[number]) => {
    setEndpoint(preset.endpoint);
    setModel(preset.model);
    setMode(preset.mode);
    setContext(preset.context);
    setOutput(preset.output);
    setError("");
  };

  const save = async () => {
    if (!saved || busy) return;
    setBusy("saving");
    setError("");
    try {
      const value = await request<ModelSettings>("/api/model", {
        method: "PUT",
        body: JSON.stringify({
          account_id: accountId,
          expected_version: saved.version,
          endpoint: endpoint.trim(),
          model_id: model.trim(),
          response_mode: mode,
          context_tokens: Number(context) || 64000,
          max_output_tokens: Number(output) || 4096,
          api_key: hasNewSecret ? trimmedSecret : null,
        }),
      });
      if (mounted.current) apply(value);
      onChanged();
    } catch (reason) {
      if (mounted.current) setError(messageFor(reason));
    } finally {
      if (mounted.current) setBusy("");
    }
  };

  const check = async () => {
    if (!saved || busy || dirty) return;
    setBusy("checking");
    setError("");
    try {
      const value = await request<ModelSettings>("/api/model/check", {
        method: "POST",
        body: JSON.stringify({
          account_id: accountId,
          expected_version: saved.version,
        }),
      });
      if (mounted.current) setSaved(value);
      onChanged();
    } catch (reason) {
      if (mounted.current) setError(messageFor(reason));
    } finally {
      if (mounted.current) setBusy("");
    }
  };

  const state = saved?.connection.state;
  const displayedSecret = secretEdited ? secret : showSecret ? revealedSecret : "";
  const canCopySecret = Boolean(
    (secretEdited && trimmedSecret) || revealedSecret || saved?.configured,
  );

  return (
    <Dialog
      open
      wide
      title="AI 模型配置"
      onClose={() => {
        if (busy !== "saving") onClose();
      }}
      footer={
        <>
          <button
            className="button secondary"
            disabled={busy === "saving"}
            onClick={onClose}
          >
            完成
          </button>
          <button
            className="button primary"
            disabled={
              !!busy ||
              !dirty ||
              !endpoint.trim() ||
              !model.trim() ||
              (!saved?.configured && !hasNewSecret)
            }
            onClick={() => void save()}
          >
            {busy === "saving" ? "正在保存…" : "保存配置"}
          </button>
        </>
      }
    >
      <div className="import-stack">
        {error && (
          <p className="error-banner" role="alert">
            {error}
          </p>
        )}
        {busy === "loading" && <p role="status">正在读取配置…</p>}

        <section>
          <h3>快捷预设</h3>
          <div className="ag-preset-row">
            {MODEL_PRESETS.map((preset) => (
              <button
                key={preset.id}
                type="button"
                className="button secondary"
                disabled={!!busy}
                onClick={() => applyPreset(preset)}
              >
                <Sparkles size={14} />
                {preset.label}
              </button>
            ))}
          </div>
        </section>

        <section>
          <div className="model-section-head">
            <h3>服务连接</h3>
            {copyNotice && (
              <span className="model-copy-status" role="status">
                <Check size={13} />
                {copyNotice}
              </span>
            )}
          </div>
          <div className="import-mapping">
            <FormField
              label="接口地址"
              value={endpoint}
              disabled={!!busy}
              placeholder="https://api.deepseek.com/chat/completions"
              onChange={(event) => setEndpoint(event.target.value)}
              trailing={
                <span className="field-trailing-single">
                  <button
                    type="button"
                    className="field-action-chip"
                    aria-label="复制接口地址"
                    disabled={!!busy || !endpoint.trim()}
                    onClick={() => void handleCopyField(endpoint, "接口地址")}
                  >
                    <Copy size={12} />
                    <span>复制</span>
                  </button>
                </span>
              }
            />
            <FormField
              label="模型 ID"
              value={model}
              disabled={!!busy}
              placeholder="deepseek-chat"
              onChange={(event) => setModel(event.target.value)}
              autoComplete="off"
              trailing={
                <span className="field-trailing-single">
                  <button
                    type="button"
                    className="field-action-chip"
                    aria-label="复制模型 ID"
                    disabled={!!busy || !model.trim()}
                    onClick={() => void handleCopyField(model, "模型 ID")}
                  >
                    <Copy size={12} />
                    <span>复制</span>
                  </button>
                </span>
              }
            />
            <FormField
              fieldClassName="field-full"
              label="API 密钥"
              type={showSecret ? "text" : "password"}
              value={displayedSecret}
              disabled={!!busy}
              onChange={(event) => {
                const nextVal = event.target.value;
                if (!nextVal && !showSecret) {
                  setSecret("");
                  setSecretEdited(false);
                } else if (showSecret && revealedSecret && nextVal === revealedSecret) {
                  setSecret("");
                  setSecretEdited(false);
                } else {
                  setSecret(nextVal);
                  setSecretEdited(true);
                }
              }}
              autoComplete="off"
              spellCheck={false}
              placeholder={
                saved?.configured
                  ? "已存入本机 Keychain（可点右侧显示/复制，留空则沿用已存密钥）"
                  : "填写或粘贴供应商 API Key"
              }
              trailing={
                <span className="field-trailing-actions">
                  <button
                    type="button"
                    className="field-action-chip"
                    aria-label={showSecret ? "隐藏 API 密钥" : "显示 API 密钥"}
                    disabled={!!busy || secretActionBusy || (!saved?.configured && !trimmedSecret)}
                    onClick={() => void handleToggleSecretVisibility()}
                  >
                    {showSecret ? <EyeOff size={12} /> : <Eye size={12} />}
                    <span>{showSecret ? "隐藏" : "显示"}</span>
                  </button>
                  <button
                    type="button"
                    className="field-action-chip"
                    aria-label="复制 API 密钥"
                    disabled={!!busy || secretActionBusy || !canCopySecret}
                    onClick={() => void handleCopySecret()}
                  >
                    <Copy size={12} />
                    <span>复制</span>
                  </button>
                  <button
                    type="button"
                    className="field-action-chip"
                    aria-label="粘贴 API 密钥"
                    disabled={!!busy || secretActionBusy}
                    onClick={() => void handlePasteSecret()}
                  >
                    <ClipboardPaste size={12} />
                    <span>粘贴</span>
                  </button>
                </span>
              }
            />
          </div>
          <p className="field-hint">
            密钥保存在本机 Keychain；支持一键显示或复制当前已存密钥，更换接口地址时请重新填写或粘贴密钥。
          </p>
        </section>

        <details className="ag-advanced-details">
          <summary>高级参数（上下文 {context || "64000"} / 最大输出 {output || "4096"}）</summary>
          <div className="ag-advanced-grid">
            <FormField
              label="上下文上限"
              type="number"
              min={1}
              value={context}
              disabled={!!busy}
              onChange={(event) => setContext(event.target.value)}
            />
            <FormField
              label="最大输出"
              type="number"
              min={16}
              value={output}
              disabled={!!busy}
              onChange={(event) => setOutput(event.target.value)}
            />
          </div>
          <div style={{ marginTop: 10 }}>
            <SelectField
              label="响应格式"
              value={mode}
              disabled={!!busy}
              onValueChange={setMode}
              options={[
                { value: "json_object", label: "JSON 对象（推荐）" },
                { value: "json_schema", label: "JSON Schema" },
                { value: "text", label: "文本 JSON" },
              ]}
            />
          </div>
        </details>

        {saved?.configured && (
          <section className="import-preview">
            <h3>连通性测试</h3>
            <div className="model-connection-row">
              <ModelConnectionStatus
                state={busy === "checking" ? "running" : state}
                modified={dirty}
              />
              <button
                type="button"
                className="button secondary"
                disabled={!!busy || dirty || state === "running"}
                onClick={() => void check()}
              >
                <RefreshCw
                  size={15}
                  className={
                    busy === "checking" || state === "running"
                      ? "spin"
                      : undefined
                  }
                />
                测试连接
              </button>
            </div>
            {!dirty && state === "failed" && (
              <p className="muted">
                {saved.connection.code === "model_authentication_failed"
                  ? "请检查 API 密钥及账号余额/权限。"
                  : "请核对接口地址、模型 ID 及网络连通性后重试。"}
              </p>
            )}
            {dirty && (
              <p className="field-hint">修改参数后请先点击「保存配置」，再测试连接。</p>
            )}
          </section>
        )}
      </div>
    </Dialog>
  );
}
