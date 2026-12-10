import { useEffect, useRef, useState } from "react";
import { RefreshCw, Sparkles } from "lucide-react";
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
  const [mode, setMode] = useState("json_object");
  const [context, setContext] = useState("64000");
  const [output, setOutput] = useState("4096");
  const mounted = useRef(true);

  const apply = (value: ModelSettings) => {
    setSaved(value);
    setEndpoint(value.endpoint || "");
    setModel(value.model_id || "");
    setMode(value.response_mode || "json_object");
    setContext(value.context_tokens ? String(value.context_tokens) : "64000");
    setOutput(value.max_output_tokens ? String(value.max_output_tokens) : "4096");
    setSecret("");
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

  const dirty =
    !!saved &&
    (!!secret ||
      endpoint !== (saved.endpoint || "") ||
      model !== (saved.model_id || "") ||
      mode !== (saved.response_mode || "json_object") ||
      context !== (saved.context_tokens ? String(saved.context_tokens) : "64000") ||
      output !== (saved.max_output_tokens ? String(saved.max_output_tokens) : "4096"));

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
          api_key: secret || null,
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
              (!saved?.configured && !secret)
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
          <h3>服务连接</h3>
          <div className="import-mapping">
            <FormField
              label="接口地址"
              value={endpoint}
              disabled={!!busy}
              placeholder="https://api.deepseek.com/chat/completions"
              onChange={(event) => setEndpoint(event.target.value)}
            />
            <FormField
              label="模型 ID"
              value={model}
              disabled={!!busy}
              placeholder="deepseek-chat"
              onChange={(event) => setModel(event.target.value)}
              autoComplete="off"
            />
            <FormField
              label="API 密钥"
              type="password"
              value={secret}
              disabled={!!busy}
              onChange={(event) => setSecret(event.target.value)}
              autoComplete="new-password"
              placeholder={
                saved?.configured ? "留空沿用当前已存密钥" : "填写供应商 API Key"
              }
            />
          </div>
          <p className="field-hint">
            密钥仅保存在本机 Keychain，不会明文回显。更换接口地址时请重新填写密钥。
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
