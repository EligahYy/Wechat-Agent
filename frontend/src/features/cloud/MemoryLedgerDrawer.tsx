import { useEffect, useState } from "react";
import { BookOpen, Copy, Plus, ShieldAlert, Tag, Trash2, Users, X } from "lucide-react";
import type { CompanyMemoryDoc } from "../../api/types";
import { beijingTodayIso } from "../v2/beijingTime";

const EMPTY_DOC: CompanyMemoryDoc = {
  schema_version: 1,
  profile: {
    contact_roles: [],
    cargo_traits: [],
    operation_constraints: [],
    target_markets: "",
    preferred_channels: "",
    cargo_category: "",
    typical_volume: "",
  },
  quote_matrix: [],
  active_threads: [],
  recent_outcomes: [],
  ui_digest: "",
};

export type MemoryDocPatchInput = {
  cargo_traits?: string[];
  operation_constraints?: string[];
  upsert_quotes?: Array<{
    route_key: string;
    quote_text: string;
    quoted_at?: string;
    status?: "valid" | "expired" | "rejected";
  }>;
  remove_route_keys?: string[];
  recent_outcomes?: Array<{
    closed_at: string;
    topic_key: string;
    outcome: string;
    lesson: string;
  }>;
};

export function MemoryLedgerDrawer({
  open,
  companyName,
  memoryDoc,
  submitting = false,
  onClose,
  onPatch,
  notify,
}: {
  open: boolean;
  companyName: string;
  memoryDoc?: CompanyMemoryDoc | null;
  submitting?: boolean;
  onClose: () => void;
  onPatch: (patch: MemoryDocPatchInput, toastMsg: string) => Promise<void>;
  notify: (msg: string) => void;
}) {
  const [routeKeyDraft, setRouteKeyDraft] = useState("");
  const [quoteTextDraft, setQuoteTextDraft] = useState("");
  const [constraintDraft, setConstraintDraft] = useState("");
  const [traitDraft, setTraitDraft] = useState("");

  useEffect(() => {
    if (!open) return;
    const onEsc = (ev: KeyboardEvent) => {
      if (ev.key !== "Escape") return;
      ev.preventDefault();
      ev.stopPropagation();
      onClose();
    };
    window.addEventListener("keydown", onEsc, true);
    return () => window.removeEventListener("keydown", onEsc, true);
  }, [open, onClose]);

  if (!open) return null;

  const doc = memoryDoc || EMPTY_DOC;
  const quotes = doc.quote_matrix || [];
  const constraints = doc.profile?.operation_constraints || [];
  const traits = doc.profile?.cargo_traits || [];
  const roles = doc.profile?.contact_roles || [];
  const outcomes = doc.recent_outcomes || [];

  const handleCopyJson = () => {
    const raw = JSON.stringify(doc, null, 2);
    void navigator.clipboard?.writeText(raw);
    notify("已复制公司记忆账本 JSON");
  };

  return (
    <div
      className="bento-modal-backdrop is-drawer"
      onMouseDown={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <aside
        className="cloud-ledger-drawer"
        role="dialog"
        aria-modal="true"
        aria-label="公司记忆账本"
      >
        <header className="cloud-ledger-head">
          <div className="cloud-ledger-title">
            <BookOpen size={17} />
            <div>
              <h3>公司记忆账本 · {companyName}</h3>
              <small>AI 增量沉淀与人工纠偏（单公司恒定 &lt; 4.5KB 结构化账本）</small>
            </div>
          </div>
          <div className="bento-asset-actions">
            <button
              type="button"
              className="bento-btn ghost xs"
              onClick={handleCopyJson}
              title="复制完整 JSON 记忆文档"
            >
              <Copy size={12} />
              <span>复制 JSON</span>
            </button>
            <button
              type="button"
              className="bento-icon-btn"
              aria-label="关闭记忆账本"
              onClick={onClose}
            >
              <X size={16} />
            </button>
          </div>
        </header>

        <div className="cloud-ledger-body">
          {/* 1. Quote Matrix */}
          <section className="cloud-ledger-section" aria-label="分航线有效报价矩阵">
            <div className="cloud-ledger-sec-head">
              <strong>分航线有效报价矩阵（最多保留 12 条航线）</strong>
              <span className="bento-count-pill">{quotes.length}</span>
            </div>
            {quotes.length === 0 ? (
              <p className="bento-asset-sub">暂无已沉淀航线报价，AI 将在对话出现明确报价后自动记录。</p>
            ) : (
              <div className="cloud-ledger-quote-list">
                {quotes.map((q) => (
                  <div key={q.route_key} className="cloud-ledger-quote-row">
                    <div className="cloud-ledger-quote-main">
                      <span className="crm-cargo-tag is-channel">{q.route_key}</span>
                      <strong>{q.quote_text}</strong>
                      {q.quoted_at && <small>{q.quoted_at}</small>}
                    </div>
                    <button
                      type="button"
                      className="bento-icon-btn"
                      disabled={submitting}
                      aria-label={`移除报价 ${q.route_key}`}
                      onClick={() =>
                        void onPatch({ remove_route_keys: [q.route_key] }, `已移除航线报价 ${q.route_key}`)
                      }
                    >
                      <Trash2 size={13} />
                    </button>
                  </div>
                ))}
              </div>
            )}

            <div className="bento-quick-form">
              <input
                type="text"
                value={routeKeyDraft}
                onChange={(e) => setRouteKeyDraft(e.target.value)}
                placeholder="航线标识 (如 DE-DTM2:卡航)"
                aria-label="新增报价航线标识"
              />
              <input
                type="text"
                className="grow"
                value={quoteTextDraft}
                onChange={(e) => setQuoteTextDraft(e.target.value)}
                placeholder="报价标准 (如 15.8/kg包税)"
                aria-label="新增报价内容"
              />
              <button
                type="button"
                className="bento-btn ghost xs"
                disabled={submitting || !routeKeyDraft.trim() || !quoteTextDraft.trim()}
                onClick={() => {
                  const rk = routeKeyDraft.trim();
                  const qt = quoteTextDraft.trim();
                  setRouteKeyDraft("");
                  setQuoteTextDraft("");
                  void onPatch(
                    {
                      upsert_quotes: [
                        { route_key: rk, quote_text: qt, quoted_at: beijingTodayIso(), status: "valid" },
                      ],
                    },
                    `已写入航线报价 ${rk}`,
                  );
                }}
              >
                <Plus size={12} />
                <span>添加报价</span>
              </button>
            </div>
          </section>

          {/* 2. Operation Constraints */}
          <section className="cloud-ledger-section" aria-label="作业与提货硬约束">
            <div className="cloud-ledger-sec-head">
              <strong>
                <ShieldAlert size={14} /> 作业与提货硬约束
              </strong>
              <span className="bento-count-pill">{constraints.length}</span>
            </div>
            {constraints.length === 0 ? (
              <p className="bento-asset-sub">暂无特殊提货、车型或打托硬约束。</p>
            ) : (
              <ul className="cloud-ledger-chip-list">
                {constraints.map((c) => (
                  <li key={c} className="cloud-ledger-chip-item">
                    <span>{c}</span>
                    <button
                      type="button"
                      className="bento-icon-btn"
                      disabled={submitting}
                      aria-label={`删除约束 ${c}`}
                      onClick={() =>
                        void onPatch(
                          { operation_constraints: constraints.filter((item) => item !== c) },
                          "已删除过时作业约束",
                        )
                      }
                    >
                      <X size={13} />
                    </button>
                  </li>
                ))}
              </ul>
            )}

            <div className="bento-quick-form">
              <input
                type="text"
                className="grow"
                value={constraintDraft}
                onChange={(e) => setConstraintDraft(e.target.value)}
                placeholder="补充长期提货/报关/打托约束（如：工厂限进40HQ、需提前1天预约）…"
                aria-label="新增作业约束"
              />
              <button
                type="button"
                className="bento-btn ghost xs"
                disabled={submitting || !constraintDraft.trim()}
                onClick={() => {
                  const val = constraintDraft.trim();
                  setConstraintDraft("");
                  if (constraints.includes(val)) return;
                  void onPatch(
                    { operation_constraints: [...constraints, val] },
                    "已添加作业约束",
                  );
                }}
              >
                <Plus size={12} />
                <span>添加约束</span>
              </button>
            </div>
          </section>

          {/* 3. Cargo Traits */}
          <section className="cloud-ledger-section" aria-label="货品敏感属性标签">
            <div className="cloud-ledger-sec-head">
              <strong>
                <Tag size={14} /> 货品特性与敏感属性
              </strong>
              <span className="bento-count-pill">{traits.length}</span>
            </div>
            {traits.length === 0 ? (
              <p className="bento-asset-sub">暂无特殊带电/带磁/超大件属性标签。</p>
            ) : (
              <div className="cloud-ledger-tag-wrap">
                {traits.map((t) => (
                  <span key={t} className="cloud-ledger-tag">
                    <span>{t}</span>
                    <button
                      type="button"
                      disabled={submitting}
                      aria-label={`删除货品特性 ${t}`}
                      onClick={() =>
                        void onPatch(
                          { cargo_traits: traits.filter((item) => item !== t) },
                          "已移除货品特性标签",
                        )
                      }
                    >
                      <X size={11} />
                    </button>
                  </span>
                ))}
              </div>
            )}

            <div className="bento-quick-form">
              <input
                type="text"
                className="grow"
                value={traitDraft}
                onChange={(e) => setTraitDraft(e.target.value)}
                placeholder="新增货品属性（如：内置锂电需MSDS、单箱超重）…"
                aria-label="新增货品特性"
              />
              <button
                type="button"
                className="bento-btn ghost xs"
                disabled={submitting || !traitDraft.trim()}
                onClick={() => {
                  const val = traitDraft.trim();
                  setTraitDraft("");
                  if (traits.includes(val)) return;
                  void onPatch({ cargo_traits: [...traits, val] }, "已添加货品特性标签");
                }}
              >
                <Plus size={12} />
                <span>添加属性</span>
              </button>
            </div>
          </section>

          {/* 4. Contact Roles */}
          {roles.length > 0 && (
            <section className="cloud-ledger-section" aria-label="对接人角色分工">
              <div className="cloud-ledger-sec-head">
                <strong>
                  <Users size={14} /> 对接人决策分工
                </strong>
              </div>
              <div className="cloud-ledger-role-list">
                {roles.map((r) => (
                  <div key={r.contact_id || r.name} className="cloud-ledger-role-row">
                    <strong>{r.name}</strong>
                    <span>{r.role_note || "业务对接"}</span>
                  </div>
                ))}
              </div>
            </section>
          )}

          {/* 5. Recent Outcomes */}
          {outcomes.length > 0 && (
            <section className="cloud-ledger-section" aria-label="近期结案与外走教训">
              <div className="cloud-ledger-sec-head">
                <strong>近期结案 / 外走复盘（保留最近 5 条）</strong>
              </div>
              <div className="cloud-ledger-outcome-list">
                {outcomes.map((o, idx) => (
                  <div key={`${o.topic_key}-${idx}`} className="cloud-ledger-outcome-row">
                    <div>
                      <span className="bento-badge muted">{o.closed_at || "近期"}</span>
                      <span className="cloud-ledger-outcome-text">{o.lesson}</span>
                    </div>
                    <button
                      type="button"
                      className="bento-icon-btn"
                      disabled={submitting}
                      aria-label={`移除复盘 ${o.lesson}`}
                      onClick={() =>
                        void onPatch(
                          { recent_outcomes: outcomes.filter((_, i) => i !== idx) },
                          "已移除历史复盘条目",
                        )
                      }
                    >
                      <Trash2 size={12} />
                    </button>
                  </div>
                ))}
              </div>
            </section>
          )}
        </div>
      </aside>
    </div>
  );
}
