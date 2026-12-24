import { useEffect, useState } from "react";
import { BookOpen, Copy, History, MapPin, Package, Plus, ShieldAlert, Trash2, Truck, Users, X } from "lucide-react";
import type { CompanyMemoryDoc } from "../../api/types";
import { beijingTodayIso } from "../v2/beijingTime";

const EMPTY_DOC: CompanyMemoryDoc = {
  schema_version: 3,
  profile: {
    pickup_locations: [],
    preferred_providers: [],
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
  pickup_locations?: string[];
  cargo_traits?: string[];
  operation_constraints?: string[];
  upsert_quotes?: Array<{
    route_key: string;
    quote_text: string;
    provider_name?: string;
    volume_hint?: string;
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

function normalizeProviderChannels(raw: string | string[] | undefined | null): string[] {
  if (Array.isArray(raw)) {
    return raw.map((item) => String(item || "").trim()).filter(Boolean);
  }
  if (typeof raw === "string") {
    return raw
      .split(/[/、,，;；]+/)
      .map((item) => item.trim())
      .filter(Boolean);
  }
  return [];
}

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
  const [pickupDraft, setPickupDraft] = useState("");
  const [routeKeyDraft, setRouteKeyDraft] = useState("");
  const [quoteTextDraft, setQuoteTextDraft] = useState("");
  const [quoteProviderDraft, setQuoteProviderDraft] = useState("");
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
  const pickups = doc.profile?.pickup_locations || [];
  const providers = doc.profile?.preferred_providers || [];
  const quotes = doc.quote_matrix || [];
  const constraints = doc.profile?.operation_constraints || [];
  const traits = doc.profile?.cargo_traits || [];
  const roles = doc.profile?.contact_roles || [];
  const cargoCategory = (doc.profile?.cargo_category || "").trim();
  const typicalVolume = (doc.profile?.typical_volume || "").trim();
  const targetMarkets = (doc.profile?.target_markets || "").trim();
  const preferredChannels = (doc.profile?.preferred_channels || "").trim();

  const handleCopyReadableSummary = () => {
    const lines: string[] = [`【${companyName} · 长期备货与作业底账】`];
    const cargoBits = [targetMarkets, cargoCategory, typicalVolume].filter(Boolean);
    if (cargoBits.length > 0 || traits.length > 0) {
      lines.push(
        `常备货量：${[...cargoBits, ...(traits.length > 0 ? [`特性:${traits.join("/")}`] : [])].join(" · ")}`,
      );
    }
    if (providers.length > 0) {
      lines.push(
        `合作/报价服务商：${providers
          .map((p) => {
            const chs = normalizeProviderChannels(p.channels);
            return `${p.provider_name}${chs.length ? `(${chs.join("/")})` : ""}${p.price_note ? ` ${p.price_note}` : ""}`;
          })
          .join(" ； ")}`,
      );
    }
    if (quotes.length > 0) {
      lines.push(
        `曾走渠道与价格：${quotes
          .map(
            (q) =>
              `${q.route_key}${q.provider_name ? `[${q.provider_name}]` : ""} ${q.quote_text}${q.volume_hint ? ` (${q.volume_hint})` : ""}${q.quoted_at ? ` @${q.quoted_at}` : ""}`,
          )
          .join(" ； ")}`,
      );
    }
    if (pickups.length > 0) {
      lines.push(`常用提货：${pickups.join(" ； ")}`);
    }
    if (constraints.length > 0) {
      lines.push(`报关/作业要求：${constraints.join(" · ")}`);
    }
    if (lines.length === 1) {
      lines.push("暂无已沉淀的长期备货、服务商或提货信息");
    }
    void navigator.clipboard?.writeText(lines.join("\n"));
    notify("已复制客户账本摘要，可直接粘贴发给货代或同事");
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
              <h3>客户长期记忆账本 · {companyName}</h3>
              <small>按每个备货批次持续沉淀货量规律、合作服务商、曾走渠道单价与提货报关底账</small>
            </div>
          </div>
          <div className="bento-asset-actions">
            <button
              type="button"
              className="bento-btn ghost xs"
              onClick={handleCopyReadableSummary}
              title="复制可读文字摘要，方便发给服务商排提货或内部交接"
            >
              <Copy size={12} />
              <span>复制账本摘要</span>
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
          <section className="cloud-ledger-section" aria-label="常备货品与货量规律">
            <div className="cloud-ledger-sec-head">
              <strong>
                <Package size={14} /> 常备货品与货量规律
              </strong>
              <span className="bento-count-pill">{traits.length + (cargoCategory ? 1 : 0) + (typicalVolume ? 1 : 0)}</span>
            </div>
            {(targetMarkets || cargoCategory || typicalVolume) ? (
              <div className="cloud-ledger-tag-wrap" style={{ marginBottom: 8 }}>
                {targetMarkets && <span className="crm-cargo-tag is-market">主力市场：{targetMarkets}</span>}
                {cargoCategory && <span className="crm-cargo-tag">主力品类：{cargoCategory}</span>}
                {typicalVolume && <span className="crm-cargo-tag is-volume">单票规律：{typicalVolume}</span>}
              </div>
            ) : (
              <p className="bento-asset-sub">随历史备货批次自动归纳主力品类、单票货量区间与带电/商检敏感属性。</p>
            )}

            {traits.length > 0 && (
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
                placeholder="新增敏感或特殊属性（如：内置锂电有MSDS、竹木制品需商检、单箱超重）…"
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

          <section className="cloud-ledger-section" aria-label="合作与报价服务商记录">
            <div className="cloud-ledger-sec-head">
              <strong>
                <Truck size={14} /> 合作与报价服务商记录
              </strong>
              <span className="bento-count-pill">{providers.length}</span>
            </div>
            {providers.length === 0 ? (
              <p className="bento-asset-sub">
                暂无明确服务商记录。在备货记录填写服务商或群内出现货代报价/下单后自动汇总至此处。
              </p>
            ) : (
              <div className="cloud-ledger-quote-list">
                {providers.map((p) => (
                  <div key={p.provider_name} className="cloud-ledger-quote-row">
                    <div className="cloud-ledger-quote-main" style={{ flexWrap: "wrap", gap: 6 }}>
                      <strong>{p.provider_name}</strong>
                      {normalizeProviderChannels(p.channels).map((ch) => (
                        <span key={ch} className="crm-cargo-tag is-channel">
                          {ch}
                        </span>
                      ))}
                      {p.status_note && (
                        <span className={`bento-badge ${/(成交|已走|承运)/.test(p.status_note) ? "green" : "muted"}`}>
                          {p.status_note}
                        </span>
                      )}
                      {p.batch_count > 0 && <small>累计 {p.batch_count} 批</small>}
                      {p.price_note && <small>代表价：{p.price_note}</small>}
                    </div>
                  </div>
                ))}
              </div>
            )}
          </section>

          <section className="cloud-ledger-section" aria-label="曾走渠道与分航线价格底账">
            <div className="cloud-ledger-sec-head">
              <strong>
                <History size={14} /> 曾走渠道与分航线价格底账
              </strong>
              <span className="bento-count-pill">{quotes.length}</span>
            </div>
            {preferredChannels && (
              <div className="cloud-ledger-tag-wrap" style={{ marginBottom: 6 }}>
                <span className="crm-cargo-tag is-channel">常走渠道：{preferredChannels}</span>
              </div>
            )}
            {quotes.length === 0 ? (
              <p className="bento-asset-sub">暂无历史分航线报价记录，批次落单或对话出现明确单价后自动归档。</p>
            ) : (
              <div className="cloud-ledger-quote-list">
                {quotes.map((q, idx) => (
                  <div key={`${q.route_key}|${q.provider_name || ""}|${q.quoted_at || ""}|${idx}`} className="cloud-ledger-quote-row">
                    <div className="cloud-ledger-quote-main" style={{ flexWrap: "wrap", gap: 6 }}>
                      <span className="crm-cargo-tag is-channel">{q.route_key}</span>
                      {q.provider_name && <span className="bento-badge muted">{q.provider_name}</span>}
                      <strong>{q.quote_text}</strong>
                      {q.volume_hint && <small>货量：{q.volume_hint}</small>}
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
                placeholder="航线/目的仓 (如 德国DTM2:卡航)"
                aria-label="新增报价航线标识"
              />
              <input
                type="text"
                value={quoteProviderDraft}
                onChange={(e) => setQuoteProviderDraft(e.target.value)}
                placeholder="服务商 (选填)"
                aria-label="新增报价服务商"
              />
              <input
                type="text"
                className="grow"
                value={quoteTextDraft}
                onChange={(e) => setQuoteTextDraft(e.target.value)}
                placeholder="有效报价 (如 15.8/kg包税)"
                aria-label="新增报价内容"
              />
              <button
                type="button"
                className="bento-btn ghost xs"
                disabled={submitting || !routeKeyDraft.trim() || !quoteTextDraft.trim()}
                onClick={() => {
                  const rk = routeKeyDraft.trim();
                  const qt = quoteTextDraft.trim();
                  const pv = quoteProviderDraft.trim();
                  setRouteKeyDraft("");
                  setQuoteTextDraft("");
                  setQuoteProviderDraft("");
                  void onPatch(
                    {
                      upsert_quotes: [
                        {
                          route_key: rk,
                          quote_text: qt,
                          provider_name: pv,
                          quoted_at: beijingTodayIso(),
                          status: "valid",
                        },
                      ],
                    },
                    `已记录航线报价 ${rk}`,
                  );
                }}
              >
                <Plus size={12} />
                <span>记录报价</span>
              </button>
            </div>
          </section>

          <section className="cloud-ledger-section is-pickup-highlight" aria-label="常用提货信息">
            <div className="cloud-ledger-sec-head">
              <strong>
                <MapPin size={14} /> 常用提货信息（工厂地址 / 联系人 / 交货方式）
              </strong>
              <span className="bento-count-pill">{pickups.length}</span>
            </div>
            {pickups.length === 0 ? (
              <p className="bento-asset-sub">
                聊天记录暂未识别到明确提货地址或自送习惯，可在下方手动补充（下次排车一键复制）。
              </p>
            ) : (
              <ul className="cloud-ledger-chip-list">
                {pickups.map((p) => (
                  <li key={p} className="cloud-ledger-chip-item is-pickup-row">
                    <span className="cloud-ledger-pickup-text">{p}</span>
                    <div className="cloud-ledger-row-actions">
                      <button
                        type="button"
                        className="bento-btn ghost xs"
                        aria-label={`复制提货信息 ${p}`}
                        onClick={() => {
                          void navigator.clipboard?.writeText(p);
                          notify("已复制提货信息");
                        }}
                      >
                        <Copy size={11} />
                        <span>复制</span>
                      </button>
                      <button
                        type="button"
                        className="bento-icon-btn"
                        disabled={submitting}
                        aria-label={`删除提货信息 ${p}`}
                        onClick={() =>
                          void onPatch(
                            { pickup_locations: pickups.filter((item) => item !== p) },
                            "已删除该条提货信息",
                          )
                        }
                      >
                        <X size={13} />
                      </button>
                    </div>
                  </li>
                ))}
              </ul>
            )}

            <div className="bento-quick-form">
              <input
                type="text"
                className="grow"
                value={pickupDraft}
                onChange={(e) => setPickupDraft(e.target.value)}
                placeholder="补充工厂提货地址+联系人电话，或自送仓习惯（如：东莞凤岗祥新东路28号 王生138xxxx / 平时自送深圳仓）…"
                aria-label="新增常用提货信息"
              />
              <button
                type="button"
                className="bento-btn ghost xs"
                disabled={submitting || !pickupDraft.trim()}
                onClick={() => {
                  const val = pickupDraft.trim();
                  setPickupDraft("");
                  if (pickups.includes(val)) return;
                  void onPatch(
                    { pickup_locations: [...pickups, val] },
                    "已保存常用提货信息",
                  );
                }}
              >
                <Plus size={12} />
                <span>添加提货</span>
              </button>
            </div>
          </section>

          <section className="cloud-ledger-section" aria-label="报关与作业硬约束">
            <div className="cloud-ledger-sec-head">
              <strong>
                <ShieldAlert size={14} /> 报关与作业硬约束
              </strong>
              <span className="bento-count-pill">{constraints.length}</span>
            </div>
            {constraints.length === 0 ? (
              <p className="bento-asset-sub">
                记录报关方式（一般贸易退税/买单）、自有VAT、工厂限进车型、需打托预约等长期固定要求。
              </p>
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
                          "已删除作业约束",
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
                placeholder="补充长期报关/车型/打托要求（如：一般贸易退税、工厂限进9.6米车、需提前1天预约）…"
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

          {roles.length > 0 && (
            <section className="cloud-ledger-section" aria-label="对接人角色分工">
              <div className="cloud-ledger-sec-head">
                <strong>
                  <Users size={14} /> 客户沟通人分工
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
        </div>
      </aside>
    </div>
  );
}
