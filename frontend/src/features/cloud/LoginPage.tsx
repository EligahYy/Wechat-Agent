import { useState, type FormEvent } from "react";
import { Lock, LogIn, ShieldCheck, User } from "lucide-react";
import { messageFor, request } from "../../api/client";
import type { CloudUserPublic } from "../../api/types";

export function LoginPage({ onLoggedIn }: { onLoggedIn: () => Promise<void> | void }) {
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState("");

  const handleSubmit = async (ev: FormEvent) => {
    ev.preventDefault();
    const u = username.trim();
    if (!u || !password || submitting) return;
    setSubmitting(true);
    setError("");
    try {
      await request<{ user: CloudUserPublic }>("/api/cloud/auth/login", {
        method: "POST",
        body: JSON.stringify({ username: u, password }),
      });
      await onLoggedIn();
    } catch (err) {
      setError(messageFor(err));
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <main className="cloud-login-shell" aria-label="云端工作台登录">
      <div className="cloud-login-card">
        <div className="cloud-login-brand">
          <span className="ag-logo-mark temu-mark" aria-hidden="true">
            <ShieldCheck size={20} color="#FFFFFF" />
          </span>
          <div>
            <h1>半托头程CRM · 云端协同版</h1>
            <p>欧区 / 美区跨境头程跟进与多席位采集工作台</p>
          </div>
        </div>

        {error && (
          <div className="error-banner" role="alert">
            <span>{error}</span>
          </div>
        )}

        <form className="cloud-login-form" onSubmit={(ev) => void handleSubmit(ev)}>
          <label className="bento-field">
            <span>登录账号</span>
            <div className="cloud-input-icon-wrap">
              <User size={15} />
              <input
                type="text"
                aria-label="登录账号"
                autoComplete="username"
                value={username}
                onChange={(e) => setUsername(e.target.value)}
                placeholder="请输入团队账号（如 admin / zhangsan）"
                autoFocus
              />
            </div>
          </label>

          <label className="bento-field">
            <span>登录密码</span>
            <div className="cloud-input-icon-wrap">
              <Lock size={15} />
              <input
                type="password"
                aria-label="登录密码"
                autoComplete="current-password"
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                placeholder="请输入登录密码"
              />
            </div>
          </label>

          <button
            type="submit"
            className="bento-btn primary cloud-login-submit"
            disabled={!username.trim() || !password || submitting}
          >
            <LogIn size={15} />
            <span>{submitting ? "正在验证…" : "登录工作台"}</span>
          </button>
        </form>
      </div>
    </main>
  );
}
