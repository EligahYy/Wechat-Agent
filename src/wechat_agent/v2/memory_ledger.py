"""Deterministic Structured Per-Company JSON Memory Ledger (`CompanyMemoryDoc`, Schema 43).

Maintains each company's persistent semantic memory (`companies.memory_doc_json`) in a single
SQLite WAL transaction with `company_todos` and `company_shipments`:
- `profile`: contact responsibilities, cargo attributes (battery/magnet/liquid), pickup/customs constraints
- `quote_matrix`: deduplicated multi-route valid quote baselines (`<= 12` routes)
- `active_threads`: unlimited concurrent open business threads keyed by normalized `topic_key`,
  carrying per-thread `operator_gate` anti-resurrection locks and 1:1 todo specs
- `recent_outcomes`: FIFO queue (`<= 5` entries) of recently closed/lost batches & lessons learned
- `ui_digest`: 2-3 tagged summary lines (`<= 160` chars) projected back to `companies.rolling_memory`
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import re
import sqlite3
from typing import Any
import uuid

from pydantic import BaseModel, Field, model_validator

from ..time_utils import beijing_today

MAX_CONTACT_ROLES = 15
MAX_PICKUP_LOCATIONS = 8
MAX_PREFERRED_PROVIDERS = 8
MAX_TRAITS = 8
MAX_CONSTRAINTS = 8
MAX_QUOTE_MATRIX = 12
MAX_RECENT_OUTCOMES = 5

VALID_TODO_KINDS_SET = {
    "icebreak",
    "reply_inquiry",
    "chase_provider",
    "follow_quote",
    "verify_intent",
    "campaign",
    "manual",
}


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _coerce_str(val: Any, max_len: int = 160) -> str:
    if val is None:
        return ""
    s = re.sub(r"\s+", " ", str(val)).strip()
    return s[:max_len]


def normalize_topic_key(raw_key: str | None, *, fallback_kind: str = "follow_quote", fallback_title: str = "") -> str:
    raw = (raw_key or "").strip().lower()
    if raw in ("icebreak", "campaign"):
        return raw
    if raw:
        cleaned = re.sub(r"[^a-z0-9\u4e00-\u9fff:_-]+", "-", raw).strip("-:")
        if cleaned:
            return cleaned[:64]
    if fallback_kind in ("icebreak", "campaign"):
        return fallback_kind
    title_norm = re.sub(r"[^\w\u4e00-\u9fff]+", "", (fallback_title or "").lower())[:28]
    if title_norm:
        return f"topic:{fallback_kind}:{title_norm}"
    return f"topic:{fallback_kind}"


class ContactRoleEntry(BaseModel):
    contact_id: str = ""
    name: str = ""
    role_note: str = ""

    @model_validator(mode="before")
    @classmethod
    def _clean(cls, data: Any) -> Any:
        if isinstance(data, ContactRoleEntry):
            return data
        if not isinstance(data, dict):
            return {}
        return {
            "contact_id": _coerce_str(data.get("contact_id"), 128),
            "name": _coerce_str(data.get("name"), 48),
            "role_note": _coerce_str(data.get("role_note") or data.get("responsibility"), 64),
        }


class ProviderPreferenceEntry(BaseModel):
    provider_name: str = ""
    channels: str = ""
    price_note: str = ""
    batch_count: int = 0
    status_note: str = ""

    @model_validator(mode="before")
    @classmethod
    def _clean(cls, data: Any) -> Any:
        if isinstance(data, ProviderPreferenceEntry):
            return data
        if not isinstance(data, dict):
            return {}
        try:
            bc = max(0, int(data.get("batch_count") or 0))
        except (TypeError, ValueError):
            bc = 0
        return {
            "provider_name": _coerce_str(data.get("provider_name") or data.get("provider") or data.get("name"), 48),
            "channels": _coerce_str(data.get("channels") or data.get("channel"), 64),
            "price_note": _coerce_str(data.get("price_note") or data.get("quote_note") or data.get("price"), 80),
            "batch_count": bc,
            "status_note": _coerce_str(data.get("status_note") or data.get("status"), 48),
        }


class MemoryProfileSection(BaseModel):
    pickup_locations: list[str] = Field(default_factory=list)
    preferred_providers: list[ProviderPreferenceEntry] = Field(default_factory=list)
    contact_roles: list[ContactRoleEntry] = Field(default_factory=list)
    cargo_traits: list[str] = Field(default_factory=list)
    operation_constraints: list[str] = Field(default_factory=list)
    target_markets: str = ""
    preferred_channels: str = ""
    cargo_category: str = ""
    typical_volume: str = ""

    @model_validator(mode="before")
    @classmethod
    def _clean(cls, data: Any) -> Any:
        if isinstance(data, MemoryProfileSection):
            return data
        if not isinstance(data, dict):
            return {}
        pickups = [
            _coerce_str(x, 120)
            for x in (
                data.get("pickup_locations")
                or data.get("pickup_addresses")
                or data.get("pickup_info")
                or []
            )
            if _coerce_str(x, 120)
        ]
        traits = [
            _coerce_str(x, 60)
            for x in (data.get("cargo_traits") or [])
            if _coerce_str(x, 60)
        ]
        constraints = [
            _coerce_str(x, 60)
            for x in (data.get("operation_constraints") or data.get("operation_notes") or [])
            if _coerce_str(x, 60)
        ]
        raw_provs = data.get("preferred_providers") or data.get("providers") or []
        return {
            "pickup_locations": list(dict.fromkeys(pickups))[:MAX_PICKUP_LOCATIONS],
            "preferred_providers": raw_provs,
            "contact_roles": data.get("contact_roles") or data.get("contacts_roles") or [],
            "cargo_traits": list(dict.fromkeys(traits))[:MAX_TRAITS],
            "operation_constraints": list(dict.fromkeys(constraints))[:MAX_CONSTRAINTS],
            "target_markets": _coerce_str(data.get("target_markets"), 80),
            "preferred_channels": _coerce_str(data.get("preferred_channels"), 80),
            "cargo_category": _coerce_str(data.get("cargo_category"), 80),
            "typical_volume": _coerce_str(data.get("typical_volume"), 80),
        }


class QuoteMatrixEntry(BaseModel):
    route_key: str = ""
    provider_name: str = ""
    volume_hint: str = ""
    quote_text: str = ""
    quoted_at: str = ""
    status: str = "valid"
    evidence_msg_id: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _clean(cls, data: Any) -> Any:
        if isinstance(data, QuoteMatrixEntry):
            return data
        if not isinstance(data, dict):
            return {}
        rk = _coerce_str(data.get("route_key") or data.get("route"), 48)
        qt = _coerce_str(data.get("quote_text") or data.get("quote") or data.get("price"), 80)
        return {
            "route_key": rk or "默认航线",
            "provider_name": _coerce_str(data.get("provider_name") or data.get("provider"), 48),
            "volume_hint": _coerce_str(data.get("volume_hint") or data.get("volume"), 48),
            "quote_text": qt,
            "quoted_at": _coerce_str(data.get("quoted_at") or data.get("date"), 20),
            "status": _coerce_str(data.get("status"), 16) or "valid",
            "evidence_msg_id": _coerce_str(data.get("evidence_msg_id"), 160) or None,
        }


class ThreadOperatorGate(BaseModel):
    last_action: str = ""
    acted_at_ingest_seq: int = 0
    acted_on_date: str = ""


class ThreadTodoSpec(BaseModel):
    needed: bool = False
    todo_id: str | None = None
    kind: str = "follow_quote"
    title: str = ""
    reason: str = ""
    due_date: str | None = None
    evidence_msg_id: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _clean(cls, data: Any) -> Any:
        if isinstance(data, ThreadTodoSpec):
            return data
        if not isinstance(data, dict):
            return {}
        title = _coerce_str(data.get("title"), 120)
        needed = bool(data.get("needed", bool(title)))
        return {
            "needed": needed and bool(title),
            "todo_id": _coerce_str(data.get("todo_id"), 64) or None,
            "kind": _coerce_str(data.get("kind"), 32) or "follow_quote",
            "title": title,
            "reason": _coerce_str(data.get("reason"), 160),
            "due_date": _coerce_str(data.get("due_date"), 16) or None,
            "evidence_msg_id": _coerce_str(data.get("evidence_msg_id"), 160) or None,
        }


class ActiveThreadEntry(BaseModel):
    topic_key: str = ""
    contact_id: str | None = None
    shop_id: str = ""
    status: str = "active"
    context: str = ""
    blocker_type: str = ""
    blocker_note: str = ""
    next_review_at: str | None = None
    silence_chase_count: int = 0
    operator_gate: ThreadOperatorGate = Field(default_factory=ThreadOperatorGate)
    todo: ThreadTodoSpec = Field(default_factory=ThreadTodoSpec)

    @model_validator(mode="before")
    @classmethod
    def _clean(cls, data: Any) -> Any:
        if isinstance(data, ActiveThreadEntry):
            return data
        if not isinstance(data, dict):
            return {}
        raw_todo_val = data.get("todo")
        if isinstance(raw_todo_val, ThreadTodoSpec):
            td = raw_todo_val
        elif isinstance(raw_todo_val, dict):
            td = ThreadTodoSpec.model_validate(raw_todo_val)
        else:
            td = ThreadTodoSpec()
        raw_gate = data.get("operator_gate")
        if isinstance(raw_gate, ThreadOperatorGate):
            gate = raw_gate
        elif isinstance(raw_gate, dict):
            gate = ThreadOperatorGate.model_validate(raw_gate)
        else:
            gate = ThreadOperatorGate()
        tk = normalize_topic_key(
            data.get("topic_key"),
            fallback_kind=td.kind,
            fallback_title=td.title or str(data.get("context") or ""),
        )
        return {
            "topic_key": tk,
            "contact_id": _coerce_str(data.get("contact_id"), 128) or None,
            "shop_id": _coerce_str(data.get("shop_id"), 64),
            "status": _coerce_str(data.get("status"), 32) or "active",
            "context": _coerce_str(data.get("context") or data.get("summary"), 180),
            "blocker_type": _coerce_str(data.get("blocker_type"), 32),
            "blocker_note": _coerce_str(data.get("blocker_note"), 160),
            "next_review_at": _coerce_str(data.get("next_review_at"), 16) or None,
            "silence_chase_count": int(data.get("silence_chase_count") or 0),
            "operator_gate": gate,
            "todo": td,
        }


class RecentOutcomeEntry(BaseModel):
    closed_at: str = ""
    topic_key: str = ""
    outcome: str = ""
    lesson: str = ""

    @model_validator(mode="before")
    @classmethod
    def _clean(cls, data: Any) -> Any:
        if isinstance(data, RecentOutcomeEntry):
            return data
        if not isinstance(data, dict):
            return {}
        return {
            "closed_at": _coerce_str(data.get("closed_at"), 20),
            "topic_key": normalize_topic_key(data.get("topic_key"), fallback_title=str(data.get("lesson") or data.get("summary") or "closed")),
            "outcome": _coerce_str(data.get("outcome"), 24) or "closed",
            "lesson": _coerce_str(data.get("lesson") or data.get("summary"), 100),
        }


class CompanyMemoryDoc(BaseModel):
    schema_version: int = 3
    profile: MemoryProfileSection = Field(default_factory=MemoryProfileSection)
    quote_matrix: list[QuoteMatrixEntry] = Field(default_factory=list)
    active_threads: list[ActiveThreadEntry] = Field(default_factory=list)
    recent_outcomes: list[RecentOutcomeEntry] = Field(default_factory=list)
    ui_digest: str = ""


class MemoryPatchPayload(BaseModel):
    action: str = "patch"
    recommended_stage: str = ""
    detected_company_name: str = ""
    name_evidence_msg_id: str | None = None
    suspected_non_merchant_role: str = ""
    suspected_role_reason: str = ""
    profile_patch: MemoryProfileSection | None = None
    quote_upserts: list[QuoteMatrixEntry] = Field(default_factory=list)
    upsert_threads: list[ActiveThreadEntry] = Field(default_factory=list)
    close_threads: list[RecentOutcomeEntry] = Field(default_factory=list)
    shipments: list[dict[str, Any]] = Field(default_factory=list)
    resolve_todo_ids: list[str] = Field(default_factory=list)
    ui_digest: str = ""


def compact_memory_doc(
    doc: CompanyMemoryDoc,
    *,
    bound_contact_ids: set[str] | None = None,
) -> CompanyMemoryDoc:
    """Enforce deterministic size bounds (`< 4.5KB`) and deduplicate routes & thread topic_keys."""
    roles = [r for r in doc.profile.contact_roles if r.contact_id or r.name]
    if bound_contact_ids is not None:
        roles = [r for r in roles if not r.contact_id or r.contact_id in bound_contact_ids]
    dedup_roles: dict[str, ContactRoleEntry] = {}
    for r in roles:
        key = r.contact_id or r.name
        if key:
            dedup_roles[key] = r
    doc.profile.pickup_locations = list(
        dict.fromkeys(x for x in doc.profile.pickup_locations if x)
    )[:MAX_PICKUP_LOCATIONS]
    doc.profile.contact_roles = list(dedup_roles.values())[:MAX_CONTACT_ROLES]
    doc.profile.cargo_traits = list(dict.fromkeys(x for x in doc.profile.cargo_traits if x))[:MAX_TRAITS]
    doc.profile.operation_constraints = list(
        dict.fromkeys(x for x in doc.profile.operation_constraints if x)
    )[:MAX_CONSTRAINTS]

    dedup_providers: dict[str, ProviderPreferenceEntry] = {}
    for p in doc.profile.preferred_providers:
        pname = (p.provider_name or "").strip()
        if not pname:
            continue
        pkey = pname.lower()
        prev_p = dedup_providers.get(pkey)
        if prev_p is None:
            dedup_providers[pkey] = p
        else:
            ch_parts = list(
                dict.fromkeys(
                    x.strip()
                    for src in (prev_p.channels, p.channels)
                    for x in re.split(r"[/、,，]+", src or "")
                    if x.strip()
                )
            )
            dedup_providers[pkey] = ProviderPreferenceEntry(
                provider_name=p.provider_name or prev_p.provider_name,
                channels=" / ".join(ch_parts)[:64],
                price_note=p.price_note or prev_p.price_note,
                batch_count=max(prev_p.batch_count, p.batch_count),
                status_note=p.status_note or prev_p.status_note,
            )
    doc.profile.preferred_providers = list(dedup_providers.values())[:MAX_PREFERRED_PROVIDERS]

    quotes_by_route: dict[str, QuoteMatrixEntry] = {}
    for q in doc.quote_matrix:
        if not q.quote_text:
            continue
        rk = q.route_key.strip().lower() or "default"
        p_key = q.provider_name.strip().lower()
        dedup_qk = f"{rk}|{p_key}" if p_key else rk
        if not p_key and any(existing_k.startswith(f"{rk}|") for existing_k in quotes_by_route):
            continue
        if p_key and rk in quotes_by_route and not quotes_by_route[rk].provider_name:
            quotes_by_route.pop(rk, None)
        quotes_by_route[dedup_qk] = q
    doc.quote_matrix = list(quotes_by_route.values())[-MAX_QUOTE_MATRIX:]

    terminal_statuses = {"ordered", "external", "cancelled", "closed", "done", "polite_hold"}
    open_threads_by_key: dict[str, ActiveThreadEntry] = {}
    extra_outcomes: list[RecentOutcomeEntry] = []
    for th in doc.active_threads:
        if th.status in terminal_statuses:
            if th.context or th.blocker_note:
                extra_outcomes.append(
                    RecentOutcomeEntry(
                        closed_at=beijing_today().isoformat(),
                        topic_key=th.topic_key,
                        outcome=th.status,
                        lesson=(th.context or th.blocker_note)[:100],
                    )
                )
            continue
        open_threads_by_key[th.topic_key] = th
    if len(open_threads_by_key) > 1 and "icebreak" in open_threads_by_key:
        if any(k not in ("icebreak", "campaign") for k in open_threads_by_key):
            open_threads_by_key.pop("icebreak", None)
    doc.active_threads = list(open_threads_by_key.values())

    combined_outcomes = [*doc.recent_outcomes, *extra_outcomes]
    dedup_outcomes: list[RecentOutcomeEntry] = []
    seen_lessons: set[str] = set()
    for oc in combined_outcomes:
        if not oc.lesson:
            continue
        lk = f"{oc.topic_key}:{oc.lesson}"
        if lk not in seen_lessons:
            seen_lessons.add(lk)
            dedup_outcomes.append(oc)
    doc.recent_outcomes = dedup_outcomes[-MAX_RECENT_OUTCOMES:]

    raw_digest = "\n".join(
        line.strip() for line in (doc.ui_digest or "").splitlines() if line.strip()
    )
    doc.ui_digest = raw_digest[:220]
    return doc


_FORWARDER_RECEIVING_WH_RE = re.compile(
    r"(收货入仓|收货仓|入仓地址|送仓地址|进仓地址|寄样地址|海外仓地址|收件地址|进仓请贴|入仓号|进仓号)",
    re.I,
)
_OVERSEAS_DEST_RE = re.compile(
    r"(HiPark|Rzepin|05-825|DTM\d|FRA\d|WRO\d|ONT\d|LAX\d|Germany|Poland|France|Spain|Italy)",
    re.I,
)
_EXPLICIT_PICKUP_LABEL_RE = re.compile(
    r"(?:提货|取货|装货|装柜|工厂)(?:地址|地点|信息|仓库|位置)[：:\s]*([^\n]{6,130})"
)
_MERCHANT_STREET_ADDR_RE = re.compile(
    r"((?:[\u4e00-\u9fff]{2,6}(?:省|自治区))?[\u4e00-\u9fff]{2,6}(?:市|区|县)"
    r"[\u4e00-\u9fff]{1,10}(?:区|县|镇|街道|开发区|保税区)"
    r"[\u4e00-\u9fff0-9A-Za-z\-]{2,26}(?:路|街|大道|巷|工业区|工业园|科技园|产业园|物流园)"
    r"[\u4e00-\u9fff0-9A-Za-z\-号栋幢层楼室座单元#（）() ]{1,30}"
    r"(?:[\s，,、;；]*(?:联系人[：:\s]*)?[\u4e00-\u9fff]{1,6}(?:厂长|经理|先生|小姐|女士|总|生|姐|哥)?[\s：:]*1[3-9]\d{9})?)"
)
_SELF_DELIVERY_HABIT_RE = re.compile(
    r"((?:平时|一般|固定|常规|小货|大货|我们)?自送[\u4e00-\u9fff]{2,14}仓)"
)
_PICKUP_SPLIT_TAIL_RE = re.compile(
    r"[，,。;；]\s*(?=(?:工厂|仓库)?(?:限进|禁进|只能进)|一般贸易|买单报关|产品|货品|内置|带电|带磁|需要|麻烦|走|发往|目的)"
)


def _clean_pickup_candidate(raw_text: str) -> str:
    txt = re.sub(r"\s+", " ", (raw_text or "").strip()).strip("，,。;；:： ")
    if not txt:
        return ""
    txt = _PICKUP_SPLIT_TAIL_RE.split(txt, maxsplit=1)[0].strip("，,。;；:： ")
    if len(txt) < 6 or _FORWARDER_RECEIVING_WH_RE.search(txt) or _OVERSEAS_DEST_RE.search(txt):
        return ""
    return txt[:120]


def mine_company_pickup_and_constraints_from_history(
    conn: sqlite3.Connection,
    account_id: str,
    company_id: str,
) -> tuple[list[str], list[str], list[str]]:
    """0-Token deterministic miner scanning full company chat history for pickup addresses,
    customs/truck constraints, and battery/magnet/inspection cargo traits.
    Strictly excludes forwarder receiving warehouses ('收货入仓地址') and overseas warehouses.
    """
    from .business_agent import (
        filter_company_visible_rows,
        load_company_contact_aliases,
        resolve_company_rooms,
    )

    cids = [
        str(r["contact_id"])
        for r in conn.execute(
            "SELECT contact_id FROM company_contacts WHERE account_id = ? AND company_id = ?",
            (account_id, company_id),
        ).fetchall()
    ]
    if not cids:
        return [], [], []
    cids_set = set(cids)
    all_rooms, multi_groups = resolve_company_rooms(conn, account_id, cids, company_id=company_id)
    if not all_rooms:
        return [], [], []

    rph = ",".join("?" for _ in all_rooms)
    kw_clauses = " OR ".join(
        f"m.body LIKE ?"
        for _ in (
            "%提货%", "%取货%", "%装柜%", "%装货%", "%工厂地址%", "%自送%",
            "%镇%", "%街道%", "%工业区%", "%工业园%", "%大道%", "%路%",
            "%退税%", "%买单%", "%限进%", "%米车%", "%40HQ%", "%打托%",
            "%锂电%", "%带电%", "%MSDS%", "%带磁%", "%商检%", "%熏蒸%",
        )
    )
    kw_args = [
        "%提货%", "%取货%", "%装柜%", "%装货%", "%工厂地址%", "%自送%",
        "%镇%", "%街道%", "%工业区%", "%工业园%", "%大道%", "%路%",
        "%退税%", "%买单%", "%限进%", "%米车%", "%40HQ%", "%打托%",
        "%锂电%", "%带电%", "%MSDS%", "%带磁%", "%商检%", "%熏蒸%",
    ]
    cand_rows = conn.execute(
        f"""
        SELECT m.message_id, m.conversation_id, m.sender_id, m.sent_at, m.kind, m.body, m.raw_json,
               c.is_self, c.role
        FROM messages m
        LEFT JOIN contacts c ON c.account_id = m.account_id AND c.contact_id = m.sender_id
        WHERE m.account_id = ? AND m.conversation_id IN ({rph})
          AND m.kind NOT IN ('system', 'revoke')
          AND ({kw_clauses})
        ORDER BY m.sent_at DESC, m.message_id DESC
        LIMIT 120
        """,
        [account_id, *all_rooms, *kw_args],
    ).fetchall()
    if not cand_rows:
        return [], [], []

    _, aliases = load_company_contact_aliases(conn, account_id, cids)
    vis_rows = filter_company_visible_rows(
        conn,
        account_id,
        list(reversed(cand_rows)),
        cids_set=cids_set,
        aliases=aliases,
        multi_groups=multi_groups,
    )

    pickups: list[str] = []
    constraints: list[str] = []
    traits: list[str] = []

    for r in reversed(vis_rows):
        body = str(r["body"] or "").strip()
        if not body:
            continue
        sender_id = str(r["sender_id"] or "")
        sender_role = str(r["role"] or "")
        is_merchant_sender = sender_id in cids_set
        is_provider_or_self = bool(r["is_self"]) or sender_role in ("provider", "platform")

        # 1. Pickup locations
        for line in body.splitlines():
            ln = line.strip()
            if not ln or _FORWARDER_RECEIVING_WH_RE.search(ln):
                continue
            m_lbl = _EXPLICIT_PICKUP_LABEL_RE.search(ln)
            if m_lbl and sender_role != "provider":
                cand = _clean_pickup_candidate(m_lbl.group(1))
                if cand and not any(cand in p or p in cand for p in pickups):
                    pickups.append(cand)
                continue
            if is_merchant_sender and not is_provider_or_self:
                m_addr = _MERCHANT_STREET_ADDR_RE.search(ln)
                if m_addr:
                    cand = _clean_pickup_candidate(m_addr.group(1))
                    if cand and not any(cand in p or p in cand for p in pickups):
                        pickups.append(cand)
                m_self_deliv = _SELF_DELIVERY_HABIT_RE.search(ln)
                if m_self_deliv:
                    hab = m_self_deliv.group(1).strip()
                    if hab and hab not in pickups:
                        pickups.append(hab)

        # 2. Operation constraints (customs, truck size, palletizing) — from merchant or confirmed by self
        if is_merchant_sender or bool(r["is_self"]):
            if re.search(r"一般贸易\s*退税|退税报关", body):
                constraints.append("一般贸易退税报关")
            elif "一般贸易报关" in body:
                constraints.append("一般贸易报关")
            if "买单报关" in body:
                constraints.append("买单报关")
            if re.search(r"自有\s*VAT", body, re.I):
                constraints.append("自有VAT清关")
            for m_trk in re.finditer(r"((?:工厂|仓库)?(?:限进|禁进|只能进)\s*[0-9.]+\s*米(?:车|厢车|货车)?|禁(?:进|入)?\s*40HQ)", body, re.I):
                constraints.append(re.sub(r"\s+", "", m_trk.group(1))[:48])
            for m_appt in re.finditer(r"(需提前\s*\d+\s*(?:天|小时)预约(?:提货|入仓)?)", body):
                constraints.append(re.sub(r"\s+", "", m_appt.group(1))[:48])
            if re.search(r"免熏蒸托盘|打托缠膜|需要打托", body):
                constraints.append("需打托出货")

        # 3. Cargo traits (battery/MSDS, magnetic, wood inspection, overweight/oversize)
        if is_merchant_sender or bool(r["is_self"]):
            if re.search(r"内置锂电|配套电池|纯电|带电", body):
                if re.search(r"MSDS|UN38\.3|有资质", body, re.I):
                    traits.append("内置锂电（有MSDS）")
                else:
                    traits.append("带电产品")
            elif re.search(r"\bMSDS\b|UN38\.3", body, re.I):
                traits.append("带电/MSDS")
            if re.search(r"带磁|强磁", body):
                traits.append("带磁需磁检")
            if re.search(r"商检|熏蒸", body) and re.search(r"木|竹|草|藤", body):
                traits.append("竹木制品需商检/熏蒸")
            if re.search(r"单箱超重|超长超重", body):
                traits.append("超长/单箱超重")
            if re.search(r"轻抛货|泡货", body):
                traits.append("轻抛泡货")

    return (
        list(dict.fromkeys(pickups))[:MAX_PICKUP_LOCATIONS],
        list(dict.fromkeys(constraints))[:MAX_CONSTRAINTS],
        list(dict.fromkeys(traits))[:MAX_TRAITS],
    )



_VOLUME_TOKEN_RE = re.compile(
    r"(\d+(?:\.\d+)?\s*(?:KG|kg|公斤|吨|T|CBM|cbm|方|立方)|\d+\s*[*]\s*(?:20GP|40GP|40HQ)|\d+\s*(?:箱|件|托|卡板))",
    re.I,
)


def extract_volume_hint_from_cargo_summary(cargo_summary: str | None) -> str:
    s = (cargo_summary or "").strip()
    if not s:
        return ""
    hits = [re.sub(r"\s+", "", m.group(1)) for m in _VOLUME_TOKEN_RE.finditer(s)]
    if not hits:
        return ""
    return " ".join(dict.fromkeys(hits))[:48]


def _rollup_shipments_into_doc_in_place(
    conn: sqlite3.Connection,
    account_id: str,
    company_id: str,
    doc: CompanyMemoryDoc,
    *,
    fallback_market: str = "",
) -> None:
    ship_cols = {r[1] for r in conn.execute("PRAGMA table_info(company_shipments)").fetchall()}
    has_prov_col = "provider_name" in ship_cols
    prov_sel = "COALESCE(provider_name, '') AS provider_name" if has_prov_col else "'' AS provider_name"
    sh_rows = conn.execute(
        f"""
        SELECT event_date, status, order_no, {prov_sel}, channel, cargo_summary, target_warehouse, quote_note, evidence_msg_ids
        FROM company_shipments
        WHERE account_id = ? AND company_id = ?
        ORDER BY event_date ASC, created_at ASC
        """,
        (account_id, company_id),
    ).fetchall()
    if not sh_rows:
        return

    prov_agg: dict[str, dict[str, Any]] = {}
    for sh in sh_rows:
        pname = str(sh["provider_name"] or "").strip()
        ch = str(sh["channel"] or "").strip()
        qnote = str(sh["quote_note"] or "").strip()
        wh = str(sh["target_warehouse"] or "").strip()
        csum = str(sh["cargo_summary"] or "").strip()
        st = str(sh["status"] or "intent").strip()
        ev_date = str(sh["event_date"] or "").strip()
        vol_hint = extract_volume_hint_from_cargo_summary(csum)

        if pname:
            pkey = pname.lower()
            bucket = prov_agg.setdefault(
                pkey,
                {
                    "provider_name": pname,
                    "channels": [],
                    "ordered_count": 0,
                    "total_count": 0,
                    "latest_price": "",
                },
            )
            bucket["provider_name"] = pname
            bucket["total_count"] += 1
            if st == "ordered" or str(sh["order_no"] or "").strip():
                bucket["ordered_count"] += 1
            if ch and ch not in bucket["channels"]:
                bucket["channels"].append(ch)
            if qnote:
                prefix = f"{wh or fallback_market}{ch}" if (wh or fallback_market or ch) else ""
                bucket["latest_price"] = f"{prefix} {qnote}".strip()[:80]

        if qnote:
            rk = f"{wh or fallback_market or doc.profile.target_markets or '航线'}:{ch or '头程'}"[:48]
            try:
                ev_list = json.loads(sh["evidence_msg_ids"] or "[]")
            except Exception:
                ev_list = []
            doc.quote_matrix.append(
                QuoteMatrixEntry(
                    route_key=rk,
                    provider_name=pname,
                    volume_hint=vol_hint,
                    quote_text=qnote,
                    quoted_at=ev_date,
                    evidence_msg_id=str(ev_list[0]) if ev_list else None,
                )
            )

    if prov_agg:
        # Preserve any existing manual/AI providers that aren't in shipment rows, while refreshing shipment-backed ones
        existing_non_ship = [
            p for p in doc.profile.preferred_providers
            if p.provider_name and p.provider_name.strip().lower() not in prov_agg
        ]
        ship_provider_entries: list[ProviderPreferenceEntry] = []
        for b in sorted(
            prov_agg.values(),
            key=lambda item: (item["ordered_count"], item["total_count"]),
            reverse=True,
        ):
            if b["ordered_count"] > 0:
                st_note = f"已走承运 {b['ordered_count']} 票"
            else:
                st_note = "曾询价比价"
            ship_provider_entries.append(
                ProviderPreferenceEntry(
                    provider_name=b["provider_name"],
                    channels=" / ".join(b["channels"])[:64],
                    price_note=b["latest_price"],
                    batch_count=b["total_count"],
                    status_note=st_note,
                )
            )
        doc.profile.preferred_providers = [*ship_provider_entries, *existing_non_ship][:MAX_PREFERRED_PROVIDERS]


def sync_shipments_into_memory_ledger(
    conn: sqlite3.Connection,
    account_id: str,
    company_id: str,
    *,
    persist: bool = True,
) -> CompanyMemoryDoc:
    """0-Token deterministic batch-to-memory rollup called whenever shipments are added, edited, or committed."""
    co = conn.execute(
        "SELECT * FROM companies WHERE account_id = ? AND company_id = ?",
        (account_id, company_id),
    ).fetchone()
    if co is None:
        return CompanyMemoryDoc()
    co_keys = set(co.keys())
    tmk = str(co["target_markets"] or "").strip() if "target_markets" in co_keys else ""
    doc = load_company_memory_doc(conn, account_id, company_id, auto_bootstrap=True, persist_bootstrap=False)
    _rollup_shipments_into_doc_in_place(conn, account_id, company_id, doc, fallback_market=tmk)
    bound_cids = {
        str(r["contact_id"])
        for r in conn.execute(
            "SELECT contact_id FROM company_contacts WHERE account_id = ? AND company_id = ?",
            (account_id, company_id),
        ).fetchall()
    }
    doc.schema_version = 3
    doc = compact_memory_doc(doc, bound_contact_ids=bound_cids or None)
    if persist:
        save_company_memory_doc(conn, account_id, company_id, doc)
    return doc


def save_company_memory_doc(
    conn: sqlite3.Connection,
    account_id: str,
    company_id: str,
    doc: CompanyMemoryDoc,
) -> None:
    cols = {r[1] for r in conn.execute("PRAGMA table_info(companies)").fetchall()}
    if "memory_doc_json" not in cols:
        return
    doc.schema_version = max(int(doc.schema_version or 3), 3)
    conn.execute(
        "UPDATE companies SET memory_doc_json = ?, memory_doc_version = ? WHERE account_id = ? AND company_id = ?",
        (json.dumps(doc.model_dump(), ensure_ascii=False), doc.schema_version, account_id, company_id),
    )


def bootstrap_company_memory_doc(
    conn: sqlite3.Connection,
    account_id: str,
    company_id: str,
    *,
    persist: bool = True,
    mine_history: bool = True,
) -> CompanyMemoryDoc:
    """0-Token deterministic bootstrap of `CompanyMemoryDoc` from existing relational columns, shipments, chat history clues, and open todos."""
    co = conn.execute(
        "SELECT * FROM companies WHERE account_id = ? AND company_id = ?",
        (account_id, company_id),
    ).fetchone()
    if co is None:
        return CompanyMemoryDoc()
    co_keys = set(co.keys())

    contact_roles: list[ContactRoleEntry] = []
    bound_cids: set[str] = set()
    for cr in conn.execute(
        """
        SELECT cc.contact_id, COALESCE(c.custom_remark, '') AS custom_remark,
               COALESCE(c.remark, '') AS remark, COALESCE(c.nickname, '') AS nickname,
               COALESCE(c.contact_note, '') AS contact_note
        FROM company_contacts cc
        LEFT JOIN contacts c ON c.account_id = cc.account_id AND c.contact_id = cc.contact_id
        WHERE cc.account_id = ? AND cc.company_id = ?
        ORDER BY cc.created_at ASC
        """,
        (account_id, company_id),
    ).fetchall():
        cid = str(cr["contact_id"])
        bound_cids.add(cid)
        disp = cr["custom_remark"].strip() or cr["remark"].strip() or cr["nickname"].strip() or cid
        note = cr["contact_note"].strip() or ("主沟通人" if cid == co["primary_contact_id"] else "同司沟通人")
        contact_roles.append(ContactRoleEntry(contact_id=cid, name=disp, role_note=note[:60]))

    cat = str(co["cargo_category"] or "").strip() if "cargo_category" in co_keys else ""
    vol = str(co["typical_volume"] or "").strip() if "typical_volume" in co_keys else ""
    if mine_history:
        mined_pickups, mined_constraints, mined_traits = mine_company_pickup_and_constraints_from_history(
            conn, account_id, company_id
        )
    else:
        mined_pickups, mined_constraints, mined_traits = ([], [], [])
    traits: list[str] = list(mined_traits)
    if cat and (not traits or re.search(r"[（(]|带电|锂电|带磁|强磁|液体|粉末|商检|熏蒸|超重|泡货", cat)):
        if cat not in traits:
            traits.insert(0, cat)

    constraints: list[str] = []
    mnote = str(co["manual_note"] or "").strip()
    if mnote:
        constraints.append(mnote[:60])
    constraints.extend(mined_constraints)

    quotes: list[QuoteMatrixEntry] = []
    lqs = str(co["latest_quote_summary"] or "").strip() if "latest_quote_summary" in co_keys else ""
    tmk = str(co["target_markets"] or "").strip() if "target_markets" in co_keys else ""
    pch = str(co["preferred_channels"] or "").strip() if "preferred_channels" in co_keys else ""
    if lqs:
        rk = f"{tmk or '常用线'}:{pch or '报价'}"[:48]
        quotes.append(QuoteMatrixEntry(route_key=rk, quote_text=lqs))

    for sh in conn.execute(
        """
        SELECT event_date, status, channel, cargo_summary, target_warehouse, quote_note, evidence_msg_ids
        FROM company_shipments
        WHERE account_id = ? AND company_id = ? AND COALESCE(quote_note, '') != ''
        ORDER BY event_date ASC, created_at ASC
        LIMIT 12
        """,
        (account_id, company_id),
    ).fetchall():
        rk = f"{sh['target_warehouse'] or tmk or '航线'}:{sh['channel'] or '头程'}"[:48]
        ev_list = json.loads(sh["evidence_msg_ids"] or "[]")
        quotes.append(
            QuoteMatrixEntry(
                route_key=rk,
                quote_text=str(sh["quote_note"]),
                quoted_at=str(sh["event_date"] or ""),
                evidence_msg_id=str(ev_list[0]) if ev_list else None,
            )
        )

    threads: list[ActiveThreadEntry] = []
    bt = str(co["blocker_type"] or "") if "blocker_type" in co_keys else ""
    bn = str(co["blocker_note"] or "") if "blocker_note" in co_keys else ""
    td_cols = {r[1] for r in conn.execute("PRAGMA table_info(company_todos)").fetchall()}
    has_topic_col = "topic_key" in td_cols
    for td in conn.execute(
        "SELECT * FROM company_todos WHERE account_id = ? AND company_id = ? AND status = 'open' ORDER BY due_date ASC, created_at ASC",
        (account_id, company_id),
    ).fetchall():
        raw_tk = str(td["topic_key"] or "") if has_topic_col else ""
        tk = normalize_topic_key(raw_tk, fallback_kind=str(td["kind"]), fallback_title=str(td["title"]))
        if persist and has_topic_col and not raw_tk and str(td["source"]) == "ai":
            try:
                conn.execute("UPDATE company_todos SET topic_key = ? WHERE todo_id = ?", (tk, td["todo_id"]))
            except sqlite3.OperationalError:
                pass
        threads.append(
            ActiveThreadEntry(
                topic_key=tk,
                contact_id=td["contact_id"] or co["primary_contact_id"],
                status="active",
                context=str(td["reason"] or td["title"])[:180],
                blocker_type=bt,
                blocker_note=bn,
                todo=ThreadTodoSpec(
                    needed=True,
                    todo_id=str(td["todo_id"]),
                    kind=str(td["kind"]),
                    title=str(td["title"]),
                    reason=str(td["reason"] or ""),
                    due_date=td["due_date"],
                    evidence_msg_id=td["evidence_msg_id"],
                ),
            )
        )

    outcomes: list[RecentOutcomeEntry] = []
    for csh in conn.execute(
        """
        SELECT event_date, status, channel, cargo_summary, target_warehouse, quote_note
        FROM company_shipments
        WHERE account_id = ? AND company_id = ? AND status IN ('external', 'cancelled')
        ORDER BY event_date ASC
        LIMIT 5
        """,
        (account_id, company_id),
    ).fetchall():
        summary = " ".join(
            p for p in (csh["target_warehouse"], csh["channel"], csh["cargo_summary"], csh["quote_note"]) if p
        )
        if summary:
            outcomes.append(
                RecentOutcomeEntry(
                    closed_at=str(csh["event_date"] or ""),
                    topic_key=f"hist:{csh['channel'] or 'ship'}",
                    outcome=str(csh["status"]),
                    lesson=summary[:100],
                )
            )

    doc = CompanyMemoryDoc(
        schema_version=2,
        profile=MemoryProfileSection(
            pickup_locations=mined_pickups,
            contact_roles=contact_roles,
            cargo_traits=traits,
            operation_constraints=constraints,
            target_markets=tmk,
            preferred_channels=pch,
            cargo_category=cat,
            typical_volume=vol,
        ),
        quote_matrix=quotes,
        active_threads=threads,
        recent_outcomes=outcomes,
        ui_digest=str(co["rolling_memory"] or "").strip()[:220],
    )
    doc = compact_memory_doc(doc, bound_contact_ids=bound_cids or None)
    if persist:
        try:
            save_company_memory_doc(conn, account_id, company_id, doc)
        except sqlite3.OperationalError:
            pass
    return doc


def load_company_memory_doc(
    conn: sqlite3.Connection,
    account_id: str,
    company_id: str,
    *,
    auto_bootstrap: bool = True,
    persist_bootstrap: bool = True,
) -> CompanyMemoryDoc:
    row = conn.execute(
        "SELECT * FROM companies WHERE account_id = ? AND company_id = ?",
        (account_id, company_id),
    ).fetchone()
    if row is None:
        return CompanyMemoryDoc()
    rkeys = set(row.keys())
    raw_json = str(row["memory_doc_json"] or "").strip() if "memory_doc_json" in rkeys else ""
    if raw_json and raw_json != "{}":
        try:
            parsed = json.loads(raw_json)
            if isinstance(parsed, dict) and parsed:
                doc = CompanyMemoryDoc.model_validate(parsed)
                raw_ver = int(parsed.get("schema_version") or 1)
                raw_prof = parsed.get("profile") if isinstance(parsed.get("profile"), dict) else {}
                if raw_ver < 3 or "pickup_locations" not in raw_prof or "preferred_providers" not in raw_prof:
                    if raw_ver < 2 or "pickup_locations" not in raw_prof:
                        mined_p, mined_c, mined_t = mine_company_pickup_and_constraints_from_history(
                            conn, account_id, company_id
                        )
                        cat_cur = str(row["cargo_category"] or "").strip() if "cargo_category" in rkeys else ""
                        cleaned_traits = [
                            t
                            for t in doc.profile.cargo_traits
                            if t and not t.startswith("常规货量：") and t != cat_cur
                        ]
                        doc.profile.pickup_locations = list(
                            dict.fromkeys([*doc.profile.pickup_locations, *mined_p])
                        )[:MAX_PICKUP_LOCATIONS]
                        doc.profile.operation_constraints = list(
                            dict.fromkeys([*doc.profile.operation_constraints, *mined_c])
                        )[:MAX_CONSTRAINTS]
                        doc.profile.cargo_traits = list(
                            dict.fromkeys([*cleaned_traits, *mined_t])
                        )[:MAX_TRAITS]
                    tmk_cur = str(row["target_markets"] or "").strip() if "target_markets" in rkeys else ""
                    _rollup_shipments_into_doc_in_place(conn, account_id, company_id, doc, fallback_market=tmk_cur)
                    doc.schema_version = 3
                    doc = compact_memory_doc(doc)
                    if persist_bootstrap:
                        try:
                            save_company_memory_doc(conn, account_id, company_id, doc)
                        except sqlite3.OperationalError:
                            pass
                return doc
        except Exception:
            pass
    if auto_bootstrap:
        return bootstrap_company_memory_doc(conn, account_id, company_id, persist=persist_bootstrap)
    return CompanyMemoryDoc()


def enrich_company_memory_doc_after_commit(
    conn: sqlite3.Connection,
    account_id: str,
    company_id: str,
    *,
    pickup_locations: list[str] | None = None,
    operation_constraints: list[str] | None = None,
    cargo_traits: list[str] | None = None,
) -> CompanyMemoryDoc:
    """Losslessly sync relational updates & newly mined/AI pickup/constraint items into existing `CompanyMemoryDoc`
    WITHOUT wiping previously saved `pickup_locations`, `operation_constraints`, `cargo_traits`, or `quote_matrix`.
    """
    co = conn.execute(
        "SELECT * FROM companies WHERE account_id = ? AND company_id = ?",
        (account_id, company_id),
    ).fetchone()
    if co is None:
        return CompanyMemoryDoc()
    co_keys = set(co.keys())
    doc = load_company_memory_doc(conn, account_id, company_id, auto_bootstrap=True, persist_bootstrap=False)
    mined_p, mined_c, mined_t = mine_company_pickup_and_constraints_from_history(conn, account_id, company_id)

    doc.profile.pickup_locations.extend(pickup_locations or [])
    doc.profile.pickup_locations.extend(mined_p)
    doc.profile.operation_constraints.extend(operation_constraints or [])
    doc.profile.operation_constraints.extend(mined_c)
    doc.profile.cargo_traits.extend(cargo_traits or [])
    doc.profile.cargo_traits.extend(mined_t)

    for pcol in ("target_markets", "preferred_channels", "cargo_category", "typical_volume"):
        if pcol in co_keys and str(co[pcol] or "").strip():
            setattr(doc.profile, pcol, str(co[pcol]).strip()[:80])

    lqs = str(co["latest_quote_summary"] or "").strip() if "latest_quote_summary" in co_keys else ""
    if lqs:
        rk = f"{doc.profile.target_markets or '常用线'}:{doc.profile.preferred_channels or '报价'}"[:48]
        doc.quote_matrix.append(QuoteMatrixEntry(route_key=rk, quote_text=lqs))

    _rollup_shipments_into_doc_in_place(
        conn, account_id, company_id, doc, fallback_market=doc.profile.target_markets
    )

    if str(co["rolling_memory"] or "").strip():
        doc.ui_digest = str(co["rolling_memory"]).strip()[:220]

    bound_cids = {
        str(r["contact_id"])
        for r in conn.execute(
            "SELECT contact_id FROM company_contacts WHERE account_id = ? AND company_id = ?",
            (account_id, company_id),
        ).fetchall()
    }
    doc.schema_version = 3
    doc = compact_memory_doc(doc, bound_contact_ids=bound_cids or None)
    save_company_memory_doc(conn, account_id, company_id, doc)
    return doc


def sync_manual_company_edits_to_memory_doc(
    conn: sqlite3.Connection,
    account_id: str,
    company_id: str,
) -> None:
    """0-Token hook called after manual `update_company`: reflects manual locked fields into `memory_doc_json`."""
    co = conn.execute(
        "SELECT * FROM companies WHERE account_id = ? AND company_id = ?",
        (account_id, company_id),
    ).fetchone()
    if co is None or "memory_doc_json" not in set(co.keys()):
        return
    doc = load_company_memory_doc(conn, account_id, company_id, auto_bootstrap=True)
    doc.profile.target_markets = str(co["target_markets"] or "").strip()
    doc.profile.preferred_channels = str(co["preferred_channels"] or "").strip()
    doc.profile.cargo_category = str(co["cargo_category"] or "").strip()
    doc.profile.typical_volume = str(co["typical_volume"] or "").strip()
    if str(co["rolling_memory"] or "").strip():
        doc.ui_digest = str(co["rolling_memory"]).strip()[:220]
    save_company_memory_doc(conn, account_id, company_id, compact_memory_doc(doc))


def record_todo_operator_gate(
    conn: sqlite3.Connection,
    account_id: str,
    company_id: str,
    todo_row: sqlite3.Row | dict[str, Any],
    *,
    action: str,
) -> None:
    """0-Token hook called when operator marks a specific todo `done` or `dismissed`:
    stamps `operator_gate` on ONLY that `topic_key` thread so sibling threads stay unaffected
    and this completed slot cannot resurrect without new customer messages.
    """
    cols = {r[1] for r in conn.execute("PRAGMA table_info(companies)").fetchall()}
    if "memory_doc_json" not in cols:
        return
    msg_cols = {r[1] for r in conn.execute("PRAGMA table_info(messages)").fetchall()}
    max_seq = 0
    if "ingest_seq" in msg_cols:
        max_seq = int(
            conn.execute(
                "SELECT COALESCE(MAX(ingest_seq), 0) FROM messages WHERE account_id = ?",
                (account_id,),
            ).fetchone()[0]
        )
    today_iso = beijing_today().isoformat()
    td_dict = dict(todo_row)
    tk = normalize_topic_key(
        str(td_dict.get("topic_key") or ""),
        fallback_kind=str(td_dict.get("kind") or "follow_quote"),
        fallback_title=str(td_dict.get("title") or ""),
    )
    td_id = str(td_dict.get("todo_id") or "")
    doc = load_company_memory_doc(conn, account_id, company_id, auto_bootstrap=True)
    matched = False
    for th in doc.active_threads:
        if th.topic_key == tk or (td_id and th.todo.todo_id == td_id):
            th.operator_gate = ThreadOperatorGate(
                last_action=action,
                acted_at_ingest_seq=max_seq,
                acted_on_date=today_iso,
            )
            th.todo.needed = False
            matched = True
    if not matched and tk:
        doc.active_threads.append(
            ActiveThreadEntry(
                topic_key=tk,
                contact_id=td_dict.get("contact_id"),
                status="waiting_reply",
                context=str(td_dict.get("title") or "")[:120],
                operator_gate=ThreadOperatorGate(
                    last_action=action,
                    acted_at_ingest_seq=max_seq,
                    acted_on_date=today_iso,
                ),
                todo=ThreadTodoSpec(needed=False, kind=str(td_dict.get("kind") or "follow_quote")),
            )
        )
    save_company_memory_doc(conn, account_id, company_id, doc)


def merge_memory_docs(
    target_doc: CompanyMemoryDoc,
    source_doc: CompanyMemoryDoc,
    *,
    bound_contact_ids: set[str] | None = None,
) -> CompanyMemoryDoc:
    """Losslessly combine two `CompanyMemoryDoc` ledgers during `merge_companies`."""
    merged_threads: list[ActiveThreadEntry] = list(target_doc.active_threads)
    existing_tks = {t.topic_key for t in merged_threads}
    for sth in source_doc.active_threads:
        tk = sth.topic_key
        if tk in existing_tks and tk not in ("icebreak", "campaign"):
            suffix = (sth.contact_id or "merged")[-6:]
            sth = sth.model_copy(update={"topic_key": f"{tk}:{suffix}"[:64]})
        merged_threads.append(sth)
        existing_tks.add(sth.topic_key)

    merged = CompanyMemoryDoc(
        schema_version=2,
        profile=MemoryProfileSection(
            pickup_locations=[
                *target_doc.profile.pickup_locations,
                *source_doc.profile.pickup_locations,
            ],
            contact_roles=[*target_doc.profile.contact_roles, *source_doc.profile.contact_roles],
            cargo_traits=[*target_doc.profile.cargo_traits, *source_doc.profile.cargo_traits],
            operation_constraints=[
                *target_doc.profile.operation_constraints,
                *source_doc.profile.operation_constraints,
            ],
            target_markets=target_doc.profile.target_markets or source_doc.profile.target_markets,
            preferred_channels=target_doc.profile.preferred_channels or source_doc.profile.preferred_channels,
            cargo_category=target_doc.profile.cargo_category or source_doc.profile.cargo_category,
            typical_volume=target_doc.profile.typical_volume or source_doc.profile.typical_volume,
        ),
        quote_matrix=[*source_doc.quote_matrix, *target_doc.quote_matrix],
        active_threads=merged_threads,
        recent_outcomes=[*source_doc.recent_outcomes, *target_doc.recent_outcomes],
        ui_digest=target_doc.ui_digest or source_doc.ui_digest,
    )
    return compact_memory_doc(merged, bound_contact_ids=bound_contact_ids)


def detach_contact_from_memory_doc(
    doc: CompanyMemoryDoc,
    contact_id: str,
) -> tuple[CompanyMemoryDoc, list[ActiveThreadEntry], list[ContactRoleEntry]]:
    """Strip a detached/blacklisted contact's roles and exclusive threads from a company's memory doc."""
    cid = (contact_id or "").strip()
    if not cid:
        return doc, [], []
    kept_roles = [r for r in doc.profile.contact_roles if r.contact_id != cid]
    moved_roles = [r for r in doc.profile.contact_roles if r.contact_id == cid]
    kept_threads = [t for t in doc.active_threads if t.contact_id != cid]
    moved_threads = [t for t in doc.active_threads if t.contact_id == cid]
    next_doc = doc.model_copy(
        update={
            "profile": doc.profile.model_copy(update={"contact_roles": kept_roles}),
            "active_threads": kept_threads,
        }
    )
    return compact_memory_doc(next_doc), moved_threads, moved_roles


def sync_threads_to_unlimited_ai_todos(
    conn: sqlite3.Connection,
    account_id: str,
    company_id: str,
    doc: CompanyMemoryDoc,
    *,
    primary_contact_id: str | None,
    next_stage: str,
    max_inbound_merchant_seq_by_contact: dict[str, int],
    max_any_inbound_merchant_seq: int,
    closed_topic_keys: set[str],
    seen_msg_ids: set[str],
) -> int:
    """Upsert unlimited parallel `source='ai'` todos keyed 1:1 by `ActiveThreadEntry.topic_key`,
    honoring per-slot `operator_gate` anti-resurrection and `due_snoozed_by_user` locks.
    Returns count of open AI todos after reconciliation.
    """
    from .effective_comm import is_buyer_merchandising_todo, is_provider_dunning_or_inverted_todo

    now = _utc_now()
    today_iso = beijing_today().isoformat()
    tomorrow_iso = (beijing_today() + timedelta(days=1)).isoformat()

    # Close open AI todos belonging to explicitly closed threads
    if closed_topic_keys:
        cph = ",".join("?" for _ in closed_topic_keys)
        conn.execute(
            f"""
            UPDATE company_todos
            SET status = 'done', completion_note = '该业务批次/线程已结案归档', completed_at = ?, updated_at = ?
            WHERE account_id = ? AND company_id = ? AND source = 'ai' AND status = 'open' AND topic_key IN ({cph})
            """,
            [now, now, account_id, company_id, *closed_topic_keys],
        )

    existing_open_ai = {
        (str(r["topic_key"] or "") or normalize_topic_key("", fallback_kind=str(r["kind"]), fallback_title=str(r["title"]))): dict(r)
        for r in conn.execute(
            "SELECT * FROM company_todos WHERE account_id = ? AND company_id = ? AND source = 'ai' AND status = 'open'",
            (account_id, company_id),
        ).fetchall()
    }
    existing_by_id = {str(v["todo_id"]): v for v in existing_open_ai.values()}

    has_concrete_thread = any(
        th.todo.needed and th.topic_key not in ("icebreak", "campaign")
        for th in doc.active_threads
    )
    if has_concrete_thread:
        conn.execute(
            """
            UPDATE company_todos
            SET status = 'done', completion_note = '已进入具体备货询盘跟进', completed_at = ?, updated_at = ?
            WHERE account_id = ? AND company_id = ? AND source = 'ai' AND status = 'open' AND kind = 'icebreak'
            """,
            (now, now, account_id, company_id),
        )

    for th in doc.active_threads:
        tk = th.topic_key
        if not th.todo.needed or not th.todo.title.strip():
            # If thread explicitly turned off todo.needed, close its open AI todo unless user snoozed it into the future
            prev_td = existing_open_ai.get(tk)
            if prev_td and not (bool(prev_td.get("due_snoozed_by_user")) and str(prev_td.get("due_date") or "") > today_iso):
                conn.execute(
                    "UPDATE company_todos SET status = 'done', completion_note = '当前线程转入等待复盘', completed_at = ?, updated_at = ? WHERE todo_id = ?",
                    (now, now, prev_td["todo_id"]),
                )
            continue

        ev_mid = th.todo.evidence_msg_id if (th.todo.evidence_msg_id and th.todo.evidence_msg_id in seen_msg_ids) else None
        ev_body = ""
        ev_sender_role = ""
        if ev_mid:
            er = conn.execute(
                """
                SELECT m.body, COALESCE(c.role, 'unknown') AS sender_role
                FROM messages m
                LEFT JOIN contacts c ON c.account_id = m.account_id AND c.contact_id = m.sender_id
                WHERE m.account_id = ? AND m.message_id = ?
                """,
                (account_id, ev_mid),
            ).fetchone()
            if er is not None:
                ev_body = str(er["body"] or "")
                ev_sender_role = str(er["sender_role"] or "")
        if is_buyer_merchandising_todo(th.todo.title, th.todo.reason, ev_body) or is_provider_dunning_or_inverted_todo(
            th.todo.title,
            th.todo.reason,
            kind=th.todo.kind,
            evidence_body=ev_body,
            evidence_sender_role=ev_sender_role,
        ):
            th.todo.needed = False
            prev_exempt = existing_by_id.get(th.todo.todo_id or "") or existing_open_ai.get(tk)
            if prev_exempt is not None:
                conn.execute(
                    "UPDATE company_todos SET status = 'dismissed', updated_at = ? WHERE todo_id = ?",
                    (now, prev_exempt["todo_id"]),
                )
            continue

        # Per-slot operator_gate anti-resurrection check!
        gate = th.operator_gate
        if gate.last_action in ("done", "dismissed") and gate.acted_on_date == today_iso:
            # Did a new inbound customer message arrive AFTER operator clicked done on this slot?
            # Check evidence_msg_id's ingest_seq if present, otherwise contact-specific / global max inbound seq
            ev_seq = 0
            if ev_mid:
                seq_r = conn.execute(
                    "SELECT COALESCE(ingest_seq, 0) FROM messages WHERE account_id = ? AND message_id = ?",
                    (account_id, ev_mid),
                ).fetchone()
                if seq_r is not None:
                    ev_seq = int(seq_r[0] or 0)
            else:
                cid_seq = max_inbound_merchant_seq_by_contact.get(th.contact_id or "", 0)
                ev_seq = cid_seq or max_any_inbound_merchant_seq
            if ev_seq <= gate.acted_at_ingest_seq:
                th.todo.needed = False
                th.next_review_at = max(th.next_review_at or tomorrow_iso, tomorrow_iso)
                continue

        raw_kind = th.todo.kind if th.todo.kind in VALID_TODO_KINDS_SET and th.todo.kind != "manual" else "follow_quote"
        if next_stage == "新建联" and raw_kind in ("follow_quote", "verify_intent", "chase_provider"):
            norm_kind = "icebreak"
        else:
            norm_kind = raw_kind

        clean_due = (th.todo.due_date or "").strip()
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", clean_due):
            clean_due = today_iso
        eff_cid = th.contact_id or primary_contact_id
        dedupe_key = f"ai:slot:{tk}"

        prev_td = (
            existing_by_id.get(th.todo.todo_id or "")
            or existing_open_ai.get(tk)
        )
        has_new_inbound = max_any_inbound_merchant_seq > 0
        if prev_td is not None:
            is_snoozed = bool(prev_td.get("due_snoozed_by_user"))
            prev_due = str(prev_td.get("due_date") or "")
            if is_snoozed and prev_due > today_iso and not has_new_inbound:
                final_due = prev_due
                final_snoozed = 1
            else:
                final_due = clean_due
                final_snoozed = 0
            conn.execute(
                """
                UPDATE company_todos
                SET kind = ?, title = ?, reason = ?, due_date = ?, due_snoozed_by_user = ?,
                    contact_id = COALESCE(?, contact_id), evidence_msg_id = COALESCE(?, evidence_msg_id),
                    topic_key = ?, dedupe_key = ?, updated_at = ?
                WHERE todo_id = ?
                """,
                (
                    norm_kind,
                    th.todo.title.strip(),
                    th.todo.reason.strip() or str(prev_td.get("reason") or ""),
                    final_due,
                    final_snoozed,
                    eff_cid,
                    ev_mid,
                    tk,
                    dedupe_key,
                    now,
                    prev_td["todo_id"],
                ),
            )
            th.todo.todo_id = str(prev_td["todo_id"])
        else:
            new_tid = f"ctd_{uuid.uuid4().hex[:12]}"
            conn.execute(
                """
                INSERT INTO company_todos (
                    todo_id, account_id, company_id, contact_id, kind, title, reason, due_date,
                    due_snoozed_by_user, status, source, evidence_msg_id, completion_note,
                    dedupe_key, topic_key, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 'open', 'ai', ?, '', ?, ?, ?, ?)
                ON CONFLICT(account_id, company_id, topic_key) WHERE status = 'open' AND source = 'ai' AND topic_key != ''
                DO UPDATE SET
                    kind = excluded.kind,
                    title = excluded.title,
                    reason = excluded.reason,
                    due_date = excluded.due_date,
                    evidence_msg_id = COALESCE(excluded.evidence_msg_id, company_todos.evidence_msg_id),
                    updated_at = excluded.updated_at
                """,
                (
                    new_tid,
                    account_id,
                    company_id,
                    eff_cid,
                    norm_kind,
                    th.todo.title.strip(),
                    th.todo.reason.strip(),
                    clean_due,
                    ev_mid,
                    dedupe_key,
                    tk,
                    now,
                    now,
                ),
            )
            th.todo.todo_id = new_tid

    open_cnt = int(
        conn.execute(
            "SELECT COUNT(*) FROM company_todos WHERE account_id = ? AND company_id = ? AND status = 'open'",
            (account_id, company_id),
        ).fetchone()[0]
    )
    return open_cnt
