"""Company-centric domain service (Schema 39): independent cmp_<12hex> company_id,
single primary_contact_id (no internal company roles), flat shops, shipments, smart todos,
collision-safe merge, and anti-resurrection delete.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import re
import secrets
import sqlite3
from typing import Any, Literal
import uuid

from ..contacts.classifier import is_bot_name
from ..time_utils import beijing_day_str, beijing_today
from .company_links import atomic_transaction
from .follow_up_rules import VALID_STAGES, normalize_stage
from .privacy_purge import load_purged_contact_ids

VALID_SHIPMENT_STATUSES = {"intent", "ordered", "external", "cancelled"}
VALID_CHANNELS = {"", "海运", "班列", "卡航", "空派"}
VALID_TODO_KINDS = {
    "icebreak",
    "reply_inquiry",
    "chase_provider",
    "follow_quote",
    "verify_intent",
    "campaign",
    "manual",
}
VALID_TODO_STATUSES = {"open", "done", "dismissed"}
UNSET = object()

CARGO_PROFILE_KEYS = (
    "target_markets",
    "preferred_channels",
    "cargo_category",
    "typical_volume",
    "latest_quote_summary",
)

EMPTY_CARGO_FILLER_RE = re.compile(
    r"^(?:近期无.*有效沟通.*|暂无.*有效沟通.*|暂无.*货盘.*|无头程相关.*|近期无.*沟通.*|未提及.*|未知|暂无|无|—|-|none|null|n/a)$",
    re.IGNORECASE,
)


def clean_cargo_value(val: str | None, max_len: int = 80) -> str:
    s = re.sub(r"\s+", " ", (val or "").strip())
    if not s:
        return ""
    if EMPTY_CARGO_FILLER_RE.fullmatch(s) or ("无头程相关有效沟通" in s and len(s) <= 32):
        return ""
    return s[:max_len]


def clean_rolling_memory_text(val: str | None, max_len: int = 400) -> str:
    s = (val or "").strip()
    if not s:
        return ""
    if EMPTY_CARGO_FILLER_RE.fullmatch(s) or ("无头程相关有效沟通" in s and len(s) <= 32):
        return ""
    return s[:max_len]


_MARKET_EXTRACT_RE = re.compile(
    r"(?:德国|英国|法国|意大利|西班牙|波兰|荷兰|比利时|欧洲|欧区|美国)(?:\s*[A-Za-z0-9\-]{2,12}仓?|仓)?",
    re.IGNORECASE,
)
_CHANNEL_EXTRACT_RE = re.compile(
    r"(?:海运|卡航|班列|铁路|空派|空运|海卡|海派|铁派)(?:包税|自税|递延|卡派|头仓一体)?",
    re.IGNORECASE,
)
_VOLUME_EXTRACT_RE = re.compile(
    r"(?:每周|每月|每批|单批|约|近)?\s*\d+(?:\.\d+)?\s*(?:方|cbm|箱|件|托|kg|公斤|吨)\+?(?:以上|/周|/月|/批)?",
    re.IGNORECASE,
)
_QUOTE_EXTRACT_RE = re.compile(
    r"(?:(?:海运|卡航|班列|空派|包税|自税)[^\n，。；;|｜]{0,8}?)?\d+(?:\.\d+)?(?:\+\d+(?:\.\d+)?)?\s*元?/(?:kg|公斤|方|cbm)(?:\s*(?:\+\s*[^\n，。；;|｜]{1,12}|包税|含税|自税))?",
    re.IGNORECASE,
)
_GOODS_LABEL_RE = re.compile(r"货盘[:：]\s*([^；;。\n|｜]+)")


def extract_structured_cargo_from_text(
    text: str,
    *,
    ship_warehouse: str = "",
    ship_channel: str = "",
    ship_cargo: str = "",
    ship_quote: str = "",
    route_notes: list[str] | None = None,
) -> dict[str, str]:
    mem = clean_rolling_memory_text(text)
    blob = " ｜ ".join(x for x in [ship_warehouse, ship_channel, ship_cargo, ship_quote, *(route_notes or []), mem] if x)

    markets: list[str] = []
    if clean_cargo_value(ship_warehouse, 40):
        markets.append(clean_cargo_value(ship_warehouse, 40))
    for m in _MARKET_EXTRACT_RE.findall(blob):
        cm = m.strip()
        if cm and not any(cm in ex or ex in cm for ex in markets):
            markets.append(cm)
        if len(markets) >= 2:
            break
    target_markets = " / ".join(markets)[:60]

    channels: list[str] = []
    for ch in _CHANNEL_EXTRACT_RE.findall(blob):
        cch = ch.strip()
        if cch and not any(cch in ex or ex in cch for ex in channels):
            channels.append(cch)
        if len(channels) >= 2:
            break
    if not channels and clean_cargo_value(ship_channel, 24):
        channels.append(clean_cargo_value(ship_channel, 24))
    preferred_channels = " / ".join(channels)[:48]

    vols = _VOLUME_EXTRACT_RE.findall(blob)
    typical_volume = clean_cargo_value(vols[0], 36) if vols else ""

    cargo_cat = ""
    gm = _GOODS_LABEL_RE.search(mem)
    if gm:
        raw_cat = gm.group(1).split("航线报价")[0].strip()
        parts = [p.strip() for p in re.split(r"[，,]", raw_cat) if p.strip()]
        kept = []
        for idx, p in enumerate(parts):
            if idx > 0 and (
                _VOLUME_EXTRACT_RE.fullmatch(p)
                or _MARKET_EXTRACT_RE.search(p)
                or _CHANNEL_EXTRACT_RE.search(p)
                or _QUOTE_EXTRACT_RE.search(p)
                or p.startswith(("目的国", "发", "近期", "走", "时效"))
            ):
                continue
            kept.append(p)
            if len(kept) >= 2:
                break
        cargo_cat = "，".join(kept)
    if not cargo_cat and clean_cargo_value(ship_cargo, 50):
        sc = clean_cargo_value(ship_cargo, 50)
        if typical_volume and sc != typical_volume:
            sc_stripped = sc.replace(typical_volume, "").strip(" ，,·-")
            if sc_stripped:
                sc = sc_stripped
        cargo_cat = sc

    quote_sum = clean_cargo_value(ship_quote, 56)
    if not quote_sum:
        qm = _QUOTE_EXTRACT_RE.search(blob)
        if qm:
            quote_sum = clean_cargo_value(qm.group(0), 56)

    return {
        "target_markets": clean_cargo_value(target_markets, 60),
        "preferred_channels": clean_cargo_value(preferred_channels, 48),
        "cargo_category": clean_cargo_value(cargo_cat, 60),
        "typical_volume": clean_cargo_value(typical_volume, 40),
        "latest_quote_summary": clean_cargo_value(quote_sum, 60),
    }



def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def generate_company_id() -> str:
    """Return a globally unique, immutable company_id decoupled from any contact_id."""
    return f"cmp_{secrets.token_hex(6)}"


def _contact_display_and_copy(row: sqlite3.Row | dict) -> tuple[str, str]:
    custom = str(row["custom_remark"] or "").strip() if "custom_remark" in row.keys() else ""
    remark = str(row["remark"] or "").strip() if "remark" in row.keys() else ""
    nickname = str(row["nickname"] or "").strip() if "nickname" in row.keys() else ""
    cid = str(row["contact_id"])
    display = custom or remark or nickname or cid
    copy_name = remark or nickname or cid
    return display, copy_name


def _merge_distinct_lines(*texts: str | None, max_chars: int | None = None) -> str:
    parts: list[str] = []
    for raw in texts:
        for line in (raw or "").splitlines():
            cleaned = line.strip()
            if not cleaned:
                continue
            if any(cleaned in existing for existing in parts):
                continue
            parts = [existing for existing in parts if existing not in cleaned]
            parts.append(cleaned)
    joined = "\n".join(parts)
    return joined[:max_chars] if max_chars is not None else joined


def _ensure_company_exists(conn: sqlite3.Connection, account_id: str, company_id: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM companies WHERE account_id = ? AND company_id = ?",
        (account_id, company_id),
    ).fetchone()
    if row is None:
        raise KeyError("company_not_found")
    return row


def _reconcile_primary_contact(conn: sqlite3.Connection, account_id: str, company_id: str) -> str | None:
    co = conn.execute(
        "SELECT primary_contact_id FROM companies WHERE account_id = ? AND company_id = ?",
        (account_id, company_id),
    ).fetchone()
    if co is None:
        return None
    members = [
        r["contact_id"]
        for r in conn.execute(
            "SELECT contact_id FROM company_contacts WHERE account_id = ? AND company_id = ? ORDER BY created_at ASC, contact_id ASC",
            (account_id, company_id),
        ).fetchall()
    ]
    cur_primary = co["primary_contact_id"]
    next_primary = cur_primary if (cur_primary and cur_primary in members) else (members[0] if members else None)
    if next_primary != cur_primary:
        conn.execute(
            "UPDATE companies SET primary_contact_id = ?, updated_at = ? WHERE account_id = ? AND company_id = ?",
            (next_primary, _utc_now(), account_id, company_id),
        )
    return next_primary


def handle_purged_contact_in_companies(
    conn: sqlite3.Connection,
    account_id: str,
    contact_id: str,
    *,
    now: str | None = None,
) -> str | None:
    """Clean company bindings when a contact is permanently purged; return promoted primary_contact_id if any."""
    existing_tables = {
        r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }
    if "companies" not in existing_tables or "company_contacts" not in existing_tables:
        return None
    ts = now or _utc_now()
    bound = conn.execute(
        "SELECT company_id FROM company_contacts WHERE account_id = ? AND contact_id = ?",
        (account_id, contact_id),
    ).fetchone()
    if "company_merge_suggestions" in existing_tables:
        conn.execute(
            "DELETE FROM company_merge_suggestions WHERE account_id = ? AND candidate_contact_id = ?",
            (account_id, contact_id),
        )
    if "company_todos" in existing_tables:
        conn.execute(
            "UPDATE company_todos SET contact_id = NULL WHERE account_id = ? AND contact_id = ?",
            (account_id, contact_id),
        )
    if "company_logs" in existing_tables:
        conn.execute(
            "UPDATE company_logs SET contact_id = NULL WHERE account_id = ? AND contact_id = ?",
            (account_id, contact_id),
        )
    if bound is None:
        return None

    company_id = bound["company_id"]
    conn.execute(
        "DELETE FROM company_contacts WHERE account_id = ? AND contact_id = ?",
        (account_id, contact_id),
    )
    next_primary = _reconcile_primary_contact(conn, account_id, company_id)
    if next_primary is None:
        conn.execute(
            "DELETE FROM companies WHERE account_id = ? AND company_id = ?",
            (account_id, company_id),
        )
    return next_primary


def create_company(
    conn: sqlite3.Connection,
    account_id: str,
    company_name: str,
    *,
    stage: str = "新建联",
    name_confirmed: bool = True,
    primary_contact_id: str | None = None,
    manual_note: str = "",
) -> dict[str, Any]:
    name = (company_name or "").strip()
    if not name:
        raise ValueError("company_name_required")
    norm_stage = normalize_stage(stage)
    now = _utc_now()
    company_id = generate_company_id()
    with atomic_transaction(conn):
        while conn.execute(
            "SELECT 1 FROM companies WHERE account_id = ? AND company_id = ?",
            (account_id, company_id),
        ).fetchone():
            company_id = generate_company_id()
        conn.execute(
            """
            INSERT INTO companies (
                account_id, company_id, company_name, name_confirmed,
                primary_contact_id, stage, stage_locked, rolling_memory,
                manual_note, created_at, updated_at
            ) VALUES (?, ?, ?, ?, NULL, ?, 0, '', ?, ?, ?)
            """,
            (
                account_id,
                company_id,
                name,
                1 if name_confirmed else 0,
                norm_stage,
                (manual_note or "").strip(),
                now,
                now,
            ),
        )
        if primary_contact_id:
            bind_company_contact(conn, account_id, company_id, primary_contact_id, set_primary=True)
    return get_company_summary(conn, account_id, company_id)


def ensure_seed_company_for_contact(
    conn: sqlite3.Connection,
    account_id: str,
    contact_id: str,
) -> str | None:
    """Ensure a demand-side merchant contact belongs to a Company; return company_id or None if blocked."""
    cid = (contact_id or "").strip()
    if not cid or cid in load_purged_contact_ids(conn, account_id):
        return None

    existing = conn.execute(
        "SELECT company_id FROM company_contacts WHERE account_id = ? AND contact_id = ?",
        (account_id, cid),
    ).fetchone()
    if existing is not None:
        return str(existing["company_id"])

    c_row = conn.execute(
        "SELECT * FROM contacts WHERE account_id = ? AND contact_id = ? AND is_self = 0 AND identity_state = 'active'",
        (account_id, cid),
    ).fetchone()
    if c_row is None:
        return None
    if bool(c_row["role_locked"]) and c_row["role"] != "merchant":
        return None
    display_name, _ = _contact_display_and_copy(c_row)
    if is_bot_name(display_name):
        return None

    now = _utc_now()
    name_confirmed = bool(str(c_row["custom_remark"] or "").strip())
    with atomic_transaction(conn):
        # Promote unlocked unknown contact to merchant when seeded
        if c_row["role"] != "merchant":
            conn.execute(
                "UPDATE contacts SET role = 'merchant', role_source = 'ai', role_version = role_version + 1 WHERE account_id = ? AND contact_id = ?",
                (account_id, cid),
            )
        co = create_company(
            conn,
            account_id,
            display_name,
            name_confirmed=name_confirmed,
            primary_contact_id=cid,
        )
        conn.execute(
            "UPDATE companies SET updated_at = ? WHERE account_id = ? AND company_id = ?",
            (now, account_id, co["company_id"]),
        )
        return str(co["company_id"])


def bind_company_contact(
    conn: sqlite3.Connection,
    account_id: str,
    company_id: str,
    contact_id: str,
    *,
    set_primary: bool = False,
) -> dict[str, Any]:
    cid = (contact_id or "").strip()
    if not cid:
        raise ValueError("contact_id_required")
    now = _utc_now()
    with atomic_transaction(conn):
        co = _ensure_company_exists(conn, account_id, company_id)
        c_row = conn.execute(
            "SELECT * FROM contacts WHERE account_id = ? AND contact_id = ? AND is_self = 0 AND identity_state = 'active'",
            (account_id, cid),
        ).fetchone()
        if c_row is None:
            raise KeyError("contact_not_found")

        prev_binding = conn.execute(
            "SELECT company_id FROM company_contacts WHERE account_id = ? AND contact_id = ?",
            (account_id, cid),
        ).fetchone()
        prev_company_id = str(prev_binding["company_id"]) if prev_binding else None

        if prev_company_id and prev_company_id != company_id:
            prev_count = conn.execute(
                "SELECT COUNT(*) FROM company_contacts WHERE account_id = ? AND company_id = ?",
                (account_id, prev_company_id),
            ).fetchone()[0]
            if prev_count == 1:
                # Single-contact company moving into target company -> full merge so zero shops/shipments/todos/logs are lost
                return merge_companies(conn, account_id, company_id, prev_company_id, new_primary_contact_id=cid if set_primary else None)
            conn.execute(
                "DELETE FROM company_contacts WHERE account_id = ? AND contact_id = ?",
                (account_id, cid),
            )
            if _reconcile_primary_contact(conn, account_id, prev_company_id) is None:
                conn.execute(
                    "DELETE FROM companies WHERE account_id = ? AND company_id = ?",
                    (account_id, prev_company_id),
                )

        conn.execute(
            """
            INSERT INTO company_contacts (account_id, contact_id, company_id, created_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(account_id, contact_id) DO UPDATE SET company_id = excluded.company_id
            """,
            (account_id, cid, company_id, now),
        )
        conn.execute(
            "UPDATE contacts SET role = 'merchant', role_locked = 1, role_source = 'manual', role_version = role_version + 1 WHERE account_id = ? AND contact_id = ?",
            (account_id, cid),
        )
        conn.execute(
            "DELETE FROM company_merge_suggestions WHERE account_id = ? AND candidate_contact_id = ?",
            (account_id, cid),
        )
        if set_primary or not co["primary_contact_id"]:
            conn.execute(
                "UPDATE companies SET primary_contact_id = ?, last_analyzed_at = NULL, updated_at = ? WHERE account_id = ? AND company_id = ?",
                (cid, now, account_id, company_id),
            )
        else:
            conn.execute(
                "UPDATE companies SET last_analyzed_at = NULL, updated_at = ? WHERE account_id = ? AND company_id = ?",
                (now, account_id, company_id),
            )
            _reconcile_primary_contact(conn, account_id, company_id)
    return get_company_detail(conn, account_id, company_id)


def unbind_company_contact(
    conn: sqlite3.Connection,
    account_id: str,
    company_id: str,
    contact_id: str,
) -> dict[str, Any]:
    deleted_company = False
    with atomic_transaction(conn):
        _ensure_company_exists(conn, account_id, company_id)
        cur = conn.execute(
            "DELETE FROM company_contacts WHERE account_id = ? AND company_id = ? AND contact_id = ?",
            (account_id, company_id, contact_id),
        )
        if cur.rowcount:
            conn.execute(
                "UPDATE contacts SET role = 'unknown', role_locked = 1, role_source = 'manual', role_version = role_version + 1 WHERE account_id = ? AND contact_id = ? AND is_self = 0",
                (account_id, contact_id),
            )
        next_primary = _reconcile_primary_contact(conn, account_id, company_id)
        if next_primary is None:
            conn.execute(
                "DELETE FROM companies WHERE account_id = ? AND company_id = ?",
                (account_id, company_id),
            )
            deleted_company = True
        else:
            conn.execute(
                "UPDATE companies SET updated_at = ? WHERE account_id = ? AND company_id = ?",
                (_utc_now(), account_id, company_id),
            )
    if deleted_company:
        return {"company_deleted": True, "company_id": company_id}
    return get_company_detail(conn, account_id, company_id)


def resolve_merge_suggestion(
    conn: sqlite3.Connection,
    account_id: str,
    company_id: str,
    candidate_contact_id: str,
    action: Literal["accept", "split", "dismiss"],
) -> dict[str, Any]:
    with atomic_transaction(conn):
        _ensure_company_exists(conn, account_id, company_id)
        if action == "accept":
            conn.execute(
                "UPDATE company_merge_suggestions SET status = 'accepted' WHERE account_id = ? AND company_id = ? AND candidate_contact_id = ?",
                (account_id, company_id, candidate_contact_id),
            )
            return bind_company_contact(conn, account_id, company_id, candidate_contact_id)
        if action == "split":
            conn.execute(
                "UPDATE company_merge_suggestions SET status = 'dismissed' WHERE account_id = ? AND company_id = ? AND candidate_contact_id = ?",
                (account_id, company_id, candidate_contact_id),
            )
            ensure_seed_company_for_contact(conn, account_id, candidate_contact_id)
            return get_company_detail(conn, account_id, company_id)
        conn.execute(
            "UPDATE company_merge_suggestions SET status = 'dismissed' WHERE account_id = ? AND company_id = ? AND candidate_contact_id = ?",
            (account_id, company_id, candidate_contact_id),
        )
    return get_company_detail(conn, account_id, company_id)


def update_company(
    conn: sqlite3.Connection,
    account_id: str,
    company_id: str,
    *,
    company_name: str | None = None,
    accept_suggested_name: bool = False,
    dismiss_suggested_name: bool = False,
    stage: str | None = None,
    manual_note: str | None = None,
    rolling_memory: str | None = None,
    primary_contact_id: str | None = None,
    target_markets: str | None = None,
    preferred_channels: str | None = None,
    cargo_category: str | None = None,
    typical_volume: str | None = None,
    latest_quote_summary: str | None = None,
) -> dict[str, Any]:
    now = _utc_now()
    with atomic_transaction(conn):
        co = _ensure_company_exists(conn, account_id, company_id)
        sets: list[str] = ["updated_at = ?"]
        vals: list[Any] = [now]

        if accept_suggested_name:
            suggested = str(co["ai_suggested_name"] or "").strip()
            if suggested:
                sets.extend(["company_name = ?", "name_confirmed = 1", "ai_suggested_name = ''", "name_evidence_msg_id = NULL"])
                vals.append(suggested)
        elif dismiss_suggested_name:
            sets.extend(["ai_suggested_name = ''", "name_evidence_msg_id = NULL"])

        if company_name is not None:
            cleaned_name = company_name.strip()
            if not cleaned_name:
                raise ValueError("company_name_required")
            sets.extend(["company_name = ?", "name_confirmed = 1"])
            vals.append(cleaned_name)
            if cleaned_name == str(co["ai_suggested_name"] or "").strip():
                sets.extend(["ai_suggested_name = ''", "name_evidence_msg_id = NULL"])

        if stage is not None:
            if stage not in VALID_STAGES:
                raise ValueError("invalid_stage")
            if stage != co["stage"]:
                sets.extend(["stage = ?", "stage_locked = 1"])
                vals.append(stage)
                conn.execute(
                    """
                    INSERT INTO company_logs (account_id, company_id, action_type, stage_before, stage_after, note, created_at)
                    VALUES (?, ?, 'stage_change', ?, ?, '', ?)
                    """,
                    (account_id, company_id, co["stage"], stage, now),
                )
                if stage in ("已下单", "暂缓"):
                    conn.execute(
                        "UPDATE company_todos SET status = 'dismissed', updated_at = ? WHERE account_id = ? AND company_id = ? AND status = 'open' AND source = 'ai'",
                        (now, account_id, company_id),
                    )

        if manual_note is not None:
            sets.append("manual_note = ?")
            vals.append(manual_note.strip())

        if rolling_memory is not None:
            sets.append("rolling_memory = ?")
            vals.append(clean_rolling_memory_text(rolling_memory, 400))

        cargo_updates = {
            "target_markets": target_markets,
            "preferred_channels": preferred_channels,
            "cargo_category": cargo_category,
            "typical_volume": typical_volume,
            "latest_quote_summary": latest_quote_summary,
        }
        if any(v is not None for v in cargo_updates.values()):
            prev_effective = get_company_summary(conn, account_id, company_id).get("cargo_profile", {})
            co_keys = set(co.keys())
            locks: dict[str, bool] = json.loads(co["cargo_locks_json"] or "{}") if "cargo_locks_json" in co_keys else {}
            for k, raw_v in cargo_updates.items():
                if raw_v is None or k not in co_keys:
                    continue
                cleaned_v = clean_cargo_value(raw_v, 80)
                prev_val = str(prev_effective.get(k) or "").strip()
                sets.append(f"{k} = ?")
                vals.append(cleaned_v)
                if cleaned_v != prev_val or locks.get(k):
                    locks[k] = True
            if "cargo_locks_json" in co_keys:
                sets.append("cargo_locks_json = ?")
                vals.append(json.dumps(locks, ensure_ascii=False))

        if primary_contact_id is not None:
            bound = conn.execute(
                "SELECT 1 FROM company_contacts WHERE account_id = ? AND company_id = ? AND contact_id = ?",
                (account_id, company_id, primary_contact_id),
            ).fetchone()
            if bound is None:
                raise ValueError("primary_contact_not_bound")
            sets.append("primary_contact_id = ?")
            vals.append(primary_contact_id)

        vals.extend([account_id, company_id])
        conn.execute(
            f"UPDATE companies SET {', '.join(sets)} WHERE account_id = ? AND company_id = ?",
            vals,
        )
    return get_company_summary(conn, account_id, company_id)


def upsert_company_shop(
    conn: sqlite3.Connection,
    account_id: str,
    company_id: str,
    shop_id: str,
    *,
    shop_name: str = "",
    merchant_entity_id: str = "",
    route_note: str = "",
) -> dict[str, Any]:
    sid = (shop_id or "").strip()
    if not sid:
        raise ValueError("shop_id_required")
    now = _utc_now()
    with atomic_transaction(conn):
        _ensure_company_exists(conn, account_id, company_id)
        owner = conn.execute(
            "SELECT company_id FROM company_shops WHERE account_id = ? AND shop_id = ?",
            (account_id, sid),
        ).fetchone()
        if owner is not None and str(owner["company_id"]) != company_id:
            raise ValueError("shop_already_bound_to_other_company")
        conn.execute(
            """
            INSERT INTO company_shops (account_id, shop_id, company_id, shop_name, merchant_entity_id, route_note, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(account_id, shop_id) DO UPDATE SET
                company_id = excluded.company_id,
                shop_name = excluded.shop_name,
                merchant_entity_id = excluded.merchant_entity_id,
                route_note = excluded.route_note
            """,
            (account_id, sid, company_id, shop_name.strip(), merchant_entity_id.strip(), route_note.strip(), now),
        )
        conn.execute(
            "UPDATE companies SET updated_at = ? WHERE account_id = ? AND company_id = ?",
            (now, account_id, company_id),
        )
    row = conn.execute(
        "SELECT * FROM company_shops WHERE account_id = ? AND shop_id = ?",
        (account_id, sid),
    ).fetchone()
    return dict(row)


def delete_company_shop(conn: sqlite3.Connection, account_id: str, company_id: str, shop_id: str) -> None:
    with atomic_transaction(conn):
        _ensure_company_exists(conn, account_id, company_id)
        conn.execute(
            "UPDATE company_shipments SET shop_id = '', updated_at = ? WHERE account_id = ? AND company_id = ? AND shop_id = ?",
            (_utc_now(), account_id, company_id, shop_id),
        )
        conn.execute(
            "DELETE FROM company_shops WHERE account_id = ? AND company_id = ? AND shop_id = ?",
            (account_id, company_id, shop_id),
        )


def create_or_update_shipment(
    conn: sqlite3.Connection,
    account_id: str,
    company_id: str,
    *,
    shipment_id: str | None = None,
    shop_id: str | None = None,
    event_date: str | None = None,
    status: str | None = None,
    order_no: str | None = None,
    channel: str | None = None,
    cargo_summary: str | None = None,
    target_warehouse: str | None = None,
    quote_note: str | None = None,
    evidence_msg_ids: list[str] | None = None,
    source: str = "manual",
    dedupe_key: str | None = None,
) -> dict[str, Any]:
    now = _utc_now()
    with atomic_transaction(conn):
        co = _ensure_company_exists(conn, account_id, company_id)
        existing: sqlite3.Row | None = None
        clean_order = (order_no or "").strip()
        if shipment_id:
            existing = conn.execute(
                "SELECT * FROM company_shipments WHERE account_id = ? AND company_id = ? AND shipment_id = ?",
                (account_id, company_id, shipment_id),
            ).fetchone()
            if existing is None:
                raise KeyError("shipment_not_found")
            if clean_order:
                other = conn.execute(
                    "SELECT shipment_id FROM company_shipments WHERE account_id = ? AND company_id = ? AND order_no = ? AND shipment_id != ?",
                    (account_id, company_id, clean_order, shipment_id),
                ).fetchone()
                if other is not None:
                    raise ValueError("duplicate_shipment_order_no")
        else:
            candidate_dk = (dedupe_key or "").strip() or (f"order:{clean_order}" if clean_order else "")
            if clean_order:
                existing = conn.execute(
                    "SELECT * FROM company_shipments WHERE account_id = ? AND company_id = ? AND order_no = ?",
                    (account_id, company_id, clean_order),
                ).fetchone()
                if existing is None and source == "ai":
                    intents = conn.execute(
                        "SELECT * FROM company_shipments WHERE account_id = ? AND company_id = ? AND status = 'intent' AND order_no = ''",
                        (account_id, company_id),
                    ).fetchall()
                    if len(intents) == 1:
                        existing = intents[0]
            if existing is None and candidate_dk:
                existing = conn.execute(
                    "SELECT * FROM company_shipments WHERE account_id = ? AND company_id = ? AND dedupe_key = ?",
                    (account_id, company_id, candidate_dk),
                ).fetchone()

        if existing is not None:
            locks: dict[str, bool] = json.loads(existing["field_locks_json"] or "{}")
            fields: dict[str, Any] = {
                "shop_id": existing["shop_id"],
                "event_date": existing["event_date"],
                "status": existing["status"],
                "order_no": existing["order_no"],
                "channel": existing["channel"],
                "cargo_summary": existing["cargo_summary"],
                "target_warehouse": existing["target_warehouse"],
                "quote_note": existing["quote_note"],
            }
            updates = {
                "shop_id": shop_id,
                "event_date": event_date,
                "status": status,
                "order_no": order_no,
                "channel": channel,
                "cargo_summary": cargo_summary,
                "target_warehouse": target_warehouse,
                "quote_note": quote_note,
            }
            for k, val in updates.items():
                if val is None:
                    continue
                cleaned_v = val.strip() if isinstance(val, str) else val
                if k == "status" and cleaned_v not in VALID_SHIPMENT_STATUSES:
                    raise ValueError("invalid_shipment_status")
                if k == "channel" and cleaned_v not in VALID_CHANNELS:
                    raise ValueError("invalid_channel")
                if source == "manual":
                    if cleaned_v != existing[k]:
                        locks[k] = True
                    fields[k] = cleaned_v
                elif not locks.get(k):
                    if cleaned_v != "" or not fields[k]:
                        fields[k] = cleaned_v

            prev_ev = json.loads(existing["evidence_msg_ids"] or "[]")
            merged_ev = list(dict.fromkeys([*prev_ev, *(evidence_msg_ids or [])]))
            conn.execute(
                """
                UPDATE company_shipments SET
                    shop_id = ?, event_date = ?, status = ?, order_no = ?, channel = ?,
                    cargo_summary = ?, target_warehouse = ?, quote_note = ?,
                    evidence_msg_ids = ?, field_locks_json = ?, updated_at = ?
                WHERE shipment_id = ?
                """,
                (
                    fields["shop_id"],
                    fields["event_date"],
                    fields["status"],
                    fields["order_no"],
                    fields["channel"],
                    fields["cargo_summary"],
                    fields["target_warehouse"],
                    fields["quote_note"],
                    json.dumps(merged_ev, ensure_ascii=False),
                    json.dumps(locks, ensure_ascii=False),
                    now,
                    existing["shipment_id"],
                ),
            )
            final_id = str(existing["shipment_id"])
            final_status = fields["status"]
        else:
            final_id = f"shp_{uuid.uuid4().hex[:12]}"
            final_status = (status or "intent").strip()
            if final_status not in VALID_SHIPMENT_STATUSES:
                raise ValueError("invalid_shipment_status")
            final_channel = (channel or "").strip()
            if final_channel not in VALID_CHANNELS:
                raise ValueError("invalid_channel")
            final_order = (order_no or "").strip()
            if final_order and status is None:
                final_status = "ordered"
            final_date = (event_date or "").strip() or beijing_today().isoformat()
            final_dk = (dedupe_key or "").strip() or (f"order:{final_order}" if final_order else f"manual:{final_id}")
            locks = (
                {k: True for k, v in {
                    "shop_id": shop_id,
                    "event_date": event_date,
                    "status": final_status,
                    "order_no": final_order,
                    "channel": final_channel,
                    "cargo_summary": cargo_summary,
                    "target_warehouse": target_warehouse,
                    "quote_note": quote_note,
                }.items() if v}
                if source == "manual"
                else {}
            )
            conn.execute(
                """
                INSERT INTO company_shipments (
                    shipment_id, account_id, company_id, shop_id, event_date,
                    status, order_no, channel, cargo_summary, target_warehouse,
                    quote_note, evidence_msg_ids, source, dedupe_key, field_locks_json,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    final_id,
                    account_id,
                    company_id,
                    (shop_id or "").strip(),
                    final_date,
                    final_status,
                    final_order,
                    final_channel,
                    (cargo_summary or "").strip(),
                    (target_warehouse or "").strip(),
                    (quote_note or "").strip(),
                    json.dumps(list(dict.fromkeys(evidence_msg_ids or [])), ensure_ascii=False),
                    "manual" if source == "manual" else "ai",
                    final_dk,
                    json.dumps(locks, ensure_ascii=False),
                    now,
                    now,
                ),
            )

        # Auto-promote unlocked company stage to '已下单' when an ordered shipment is recorded
        if final_status == "ordered" and not co["stage_locked"] and co["stage"] != "已下单":
            conn.execute(
                "UPDATE companies SET stage = '已下单', updated_at = ? WHERE account_id = ? AND company_id = ?",
                (now, account_id, company_id),
            )
        else:
            conn.execute(
                "UPDATE companies SET updated_at = ? WHERE account_id = ? AND company_id = ?",
                (now, account_id, company_id),
            )

    row = conn.execute("SELECT * FROM company_shipments WHERE shipment_id = ?", (final_id,)).fetchone()
    return _serialize_shipment(conn, account_id, row)


def delete_company_shipment(conn: sqlite3.Connection, account_id: str, company_id: str, shipment_id: str) -> None:
    with atomic_transaction(conn):
        _ensure_company_exists(conn, account_id, company_id)
        conn.execute(
            "DELETE FROM company_shipments WHERE account_id = ? AND company_id = ? AND shipment_id = ?",
            (account_id, company_id, shipment_id),
        )


def create_company_todo(
    conn: sqlite3.Connection,
    account_id: str,
    company_id: str,
    *,
    title: str,
    kind: str = "manual",
    reason: str = "",
    due_date: str | None = None,
    contact_id: str | None = None,
    evidence_msg_id: str | None = None,
    source: str = "manual",
    dedupe_key: str | None = None,
) -> dict[str, Any]:
    cleaned_title = (title or "").strip()
    if not cleaned_title:
        raise ValueError("todo_title_required")
    norm_kind = kind if kind in VALID_TODO_KINDS else "manual"
    norm_source = "ai" if source == "ai" else "manual"
    now = _utc_now()
    clean_due = (due_date or "").strip() or None
    clean_dk = (dedupe_key or "").strip() or (f"ai:{norm_kind}" if norm_source == "ai" else None)

    with atomic_transaction(conn):
        _ensure_company_exists(conn, account_id, company_id)
        existing = None
        if clean_dk:
            existing = conn.execute(
                "SELECT * FROM company_todos WHERE account_id = ? AND company_id = ? AND dedupe_key = ? AND status = 'open'",
                (account_id, company_id, clean_dk),
            ).fetchone()
        if existing is None and norm_source == "ai":
            existing = conn.execute(
                "SELECT * FROM company_todos WHERE account_id = ? AND company_id = ? AND status = 'open' AND source = 'ai' AND kind = ?",
                (account_id, company_id, norm_kind),
            ).fetchone()

        if existing is not None:
            # Never resurrect a dismissed/done manual-locked dedupe unless it is still open
            if existing["status"] == "open":
                conn.execute(
                    """
                    UPDATE company_todos SET
                        title = ?, reason = ?, due_date = COALESCE(?, due_date),
                        contact_id = COALESCE(?, contact_id),
                        evidence_msg_id = COALESCE(?, evidence_msg_id),
                        updated_at = ?
                    WHERE todo_id = ?
                    """,
                    (
                        cleaned_title,
                        (reason or "").strip() or existing["reason"],
                        clean_due,
                        contact_id,
                        evidence_msg_id,
                        now,
                        existing["todo_id"],
                    ),
                )
            todo_id = str(existing["todo_id"])
        else:
            todo_id = f"ctd_{uuid.uuid4().hex[:12]}"
            conn.execute(
                """
                INSERT INTO company_todos (
                    todo_id, account_id, company_id, contact_id, kind,
                    title, reason, due_date, status, source, evidence_msg_id,
                    completion_note, dedupe_key, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?, '', ?, ?, ?)
                """,
                (
                    todo_id,
                    account_id,
                    company_id,
                    contact_id,
                    norm_kind,
                    cleaned_title,
                    (reason or "").strip(),
                    clean_due,
                    norm_source,
                    evidence_msg_id,
                    clean_dk,
                    now,
                    now,
                ),
            )
    row = conn.execute("SELECT * FROM company_todos WHERE todo_id = ?", (todo_id,)).fetchone()
    return _serialize_todo(conn, account_id, row)


def update_company_todo(
    conn: sqlite3.Connection,
    account_id: str,
    todo_id: str,
    *,
    title: str | None = None,
    due_date: Any = UNSET,
    status: str | None = None,
    completion_note: str | None = None,
) -> dict[str, Any]:
    now = _utc_now()
    with atomic_transaction(conn):
        row = conn.execute(
            "SELECT * FROM company_todos WHERE account_id = ? AND todo_id = ?",
            (account_id, todo_id),
        ).fetchone()
        if row is None:
            raise KeyError("todo_not_found")

        sets: list[str] = ["updated_at = ?"]
        vals: list[Any] = [now]

        if title is not None:
            ct = title.strip()
            if not ct:
                raise ValueError("todo_title_required")
            sets.append("title = ?")
            vals.append(ct)

        if due_date is not UNSET:
            clean_d = (due_date or "").strip() if isinstance(due_date, str) else None
            sets.append("due_date = ?")
            vals.append(clean_d or None)

        if completion_note is not None:
            sets.append("completion_note = ?")
            vals.append(completion_note.strip())

        if status is not None:
            if status not in VALID_TODO_STATUSES:
                raise ValueError("invalid_todo_status")
            sets.append("status = ?")
            vals.append(status)
            if status == "done":
                sets.append("completed_at = ?")
                vals.append(now)
                note_txt = (completion_note or "").strip()
                log_note = f"完成待办「{row['title']}」" + (f"：{note_txt}" if note_txt else "")
                conn.execute(
                    """
                    INSERT INTO company_logs (account_id, company_id, contact_id, action_type, note, created_at)
                    VALUES (?, ?, ?, 'check_in', ?, ?)
                    """,
                    (account_id, row["company_id"], row["contact_id"], log_note, now),
                )

        vals.extend([account_id, todo_id])
        conn.execute(
            f"UPDATE company_todos SET {', '.join(sets)} WHERE account_id = ? AND todo_id = ?",
            vals,
        )
    updated = conn.execute("SELECT * FROM company_todos WHERE todo_id = ?", (todo_id,)).fetchone()
    return _serialize_todo(conn, account_id, updated)


def add_company_log(
    conn: sqlite3.Connection,
    account_id: str,
    company_id: str,
    *,
    note: str,
    action_type: str = "note",
) -> dict[str, Any]:
    cleaned = (note or "").strip()
    if not cleaned:
        raise ValueError("note_required")
    now = _utc_now()
    with atomic_transaction(conn):
        _ensure_company_exists(conn, account_id, company_id)
        cur = conn.execute(
            """
            INSERT INTO company_logs (account_id, company_id, action_type, note, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (account_id, company_id, action_type if action_type in {"check_in", "note"} else "note", cleaned, now),
        )
        row = conn.execute("SELECT * FROM company_logs WHERE id = ?", (cur.lastrowid,)).fetchone()
    return dict(row)


def merge_companies(
    conn: sqlite3.Connection,
    account_id: str,
    target_company_id: str,
    source_company_id: str,
    *,
    new_primary_contact_id: str | None = None,
) -> dict[str, Any]:
    if target_company_id == source_company_id:
        raise ValueError("cannot_merge_same_company")
    now = _utc_now()
    with atomic_transaction(conn):
        target = _ensure_company_exists(conn, account_id, target_company_id)
        source = _ensure_company_exists(conn, account_id, source_company_id)

        # 1. Move contacts & shops
        conn.execute(
            "UPDATE company_contacts SET company_id = ? WHERE account_id = ? AND company_id = ?",
            (target_company_id, account_id, source_company_id),
        )
        conn.execute(
            "UPDATE company_shops SET company_id = ? WHERE account_id = ? AND company_id = ?",
            (target_company_id, account_id, source_company_id),
        )

        # 2. Move shipments collision-safely (dedupe_key and non-empty order_no unique per company)
        src_shipments = conn.execute(
            "SELECT * FROM company_shipments WHERE account_id = ? AND company_id = ?",
            (account_id, source_company_id),
        ).fetchall()
        for sh in src_shipments:
            dup = None
            if sh["order_no"]:
                dup = conn.execute(
                    "SELECT shipment_id FROM company_shipments WHERE account_id = ? AND company_id = ? AND order_no = ?",
                    (account_id, target_company_id, sh["order_no"]),
                ).fetchone()
            if dup is None:
                dup = conn.execute(
                    "SELECT shipment_id FROM company_shipments WHERE account_id = ? AND company_id = ? AND dedupe_key = ?",
                    (account_id, target_company_id, sh["dedupe_key"]),
                ).fetchone()
            if dup is not None:
                tgt_sh = conn.execute("SELECT * FROM company_shipments WHERE shipment_id = ?", (dup["shipment_id"],)).fetchone()
                merged_st = "ordered" if ("ordered" in (tgt_sh["status"], sh["status"])) else tgt_sh["status"]
                merged_ord = tgt_sh["order_no"] or sh["order_no"]
                if merged_ord and merged_ord != tgt_sh["order_no"]:
                    ord_clash = conn.execute("SELECT 1 FROM company_shipments WHERE account_id = ? AND company_id = ? AND order_no = ? AND shipment_id != ?", (account_id, target_company_id, merged_ord, tgt_sh["shipment_id"])).fetchone()
                    if ord_clash:
                        merged_ord = tgt_sh["order_no"]
                merged_ev = list(dict.fromkeys([*json.loads(tgt_sh["evidence_msg_ids"] or "[]"), *json.loads(sh["evidence_msg_ids"] or "[]")]))
                conn.execute(
                    """UPDATE company_shipments SET
                        status = ?, order_no = ?, shop_id = COALESCE(NULLIF(shop_id, ''), ?),
                        channel = COALESCE(NULLIF(channel, ''), ?),
                        target_warehouse = COALESCE(NULLIF(target_warehouse, ''), ?),
                        quote_note = COALESCE(NULLIF(quote_note, ''), ?),
                        evidence_msg_ids = ?, updated_at = ?
                       WHERE shipment_id = ?""",
                    (merged_st, merged_ord, sh["shop_id"], sh["channel"], sh["target_warehouse"], sh["quote_note"], json.dumps(merged_ev, ensure_ascii=False), now, tgt_sh["shipment_id"]),
                )
                conn.execute("DELETE FROM company_shipments WHERE shipment_id = ?", (sh["shipment_id"],))
            else:
                conn.execute(
                    "UPDATE company_shipments SET company_id = ? WHERE shipment_id = ?",
                    (target_company_id, sh["shipment_id"]),
                )

        # 3. Move todos collision-safely
        src_todos = conn.execute(
            "SELECT * FROM company_todos WHERE account_id = ? AND company_id = ?",
            (account_id, source_company_id),
        ).fetchall()
        for td in src_todos:
            dup_td = None
            if td["status"] == "open":
                if td["dedupe_key"]:
                    dup_td = conn.execute(
                        "SELECT todo_id FROM company_todos WHERE account_id = ? AND company_id = ? AND status = 'open' AND dedupe_key = ?",
                        (account_id, target_company_id, td["dedupe_key"]),
                    ).fetchone()
                if dup_td is None and td["source"] == "ai":
                    dup_td = conn.execute(
                        "SELECT todo_id FROM company_todos WHERE account_id = ? AND company_id = ? AND status = 'open' AND source = 'ai' AND kind = ?",
                        (account_id, target_company_id, td["kind"]),
                    ).fetchone()
            if dup_td is not None:
                conn.execute("DELETE FROM company_todos WHERE todo_id = ?", (td["todo_id"],))
            else:
                conn.execute(
                    "UPDATE company_todos SET company_id = ? WHERE todo_id = ?",
                    (target_company_id, td["todo_id"]),
                )

        # 4. Move logs & merge suggestions
        conn.execute(
            "UPDATE company_logs SET company_id = ? WHERE account_id = ? AND company_id = ?",
            (target_company_id, account_id, source_company_id),
        )
        conn.execute(
            "DELETE FROM company_merge_suggestions WHERE account_id = ? AND company_id = ?",
            (account_id, source_company_id),
        )

        # 5. Merge rolling_memory, manual_note, stage progression, and primary contact
        stage_rank = {"暂缓": 0, "新建联": 1, "需求沟通": 2, "报价促单": 3, "已下单": 4}
        merged_stage = target["stage"]
        if not target["stage_locked"] and stage_rank.get(source["stage"], 0) > stage_rank.get(target["stage"], 0):
            merged_stage = source["stage"]
        merged_memory = _merge_distinct_lines(target["rolling_memory"], source["rolling_memory"], max_chars=400)
        merged_note = _merge_distinct_lines(target["manual_note"], source["manual_note"])
        primary_cid = (
            new_primary_contact_id
            or target["primary_contact_id"]
            or source["primary_contact_id"]
        )
        merged_suggested = target["ai_suggested_name"] or (source["ai_suggested_name"] if not target["name_confirmed"] else "")

        t_keys = set(target.keys())
        extra_cargo_sets: list[str] = []
        extra_cargo_vals: list[Any] = []
        if "target_markets" in t_keys:
            t_locks = json.loads(target["cargo_locks_json"] or "{}") if "cargo_locks_json" in t_keys else {}
            s_locks = json.loads(source["cargo_locks_json"] or "{}") if "cargo_locks_json" in set(source.keys()) else {}
            for ck in CARGO_PROFILE_KEYS:
                tv = clean_cargo_value(target[ck], 80)
                sv = clean_cargo_value(source[ck], 80)
                merged_cv = tv or sv
                extra_cargo_sets.append(f"{ck} = ?")
                extra_cargo_vals.append(merged_cv)
                if not tv and sv and s_locks.get(ck):
                    t_locks[ck] = True
            if "cargo_locks_json" in t_keys:
                extra_cargo_sets.append("cargo_locks_json = ?")
                extra_cargo_vals.append(json.dumps(t_locks, ensure_ascii=False))

        cargo_sql_clause = (", " + ", ".join(extra_cargo_sets)) if extra_cargo_sets else ""
        conn.execute(
            f"""
            UPDATE companies SET
                stage = ?, rolling_memory = ?, manual_note = ?,
                primary_contact_id = ?, ai_suggested_name = ?, last_analyzed_at = NULL, updated_at = ?{cargo_sql_clause}
            WHERE account_id = ? AND company_id = ?
            """,
            (
                merged_stage,
                clean_rolling_memory_text(merged_memory, 400),
                merged_note,
                primary_cid,
                merged_suggested,
                now,
                *extra_cargo_vals,
                account_id,
                target_company_id,
            ),
        )
        conn.execute(
            """
            INSERT INTO company_logs (account_id, company_id, action_type, note, created_at)
            VALUES (?, ?, 'merge', ?, ?)
            """,
            (account_id, target_company_id, f"已合并客户档案「{source['company_name']}」", now),
        )
        conn.execute(
            "DELETE FROM companies WHERE account_id = ? AND company_id = ?",
            (account_id, source_company_id),
        )
        _reconcile_primary_contact(conn, account_id, target_company_id)

    return get_company_detail(conn, account_id, target_company_id)


def delete_companies(
    conn: sqlite3.Connection,
    account_id: str,
    company_ids: list[str],
    *,
    mark_contacts_role: str | None = "unknown",
    exclude_groups: bool = True,
) -> dict[str, Any]:
    """Delete companies and lock demoted contacts / 0-merchant groups so L1 never resurrects them."""
    target_ids = [cid.strip() for cid in (company_ids or []) if cid and cid.strip()]
    if not target_ids:
        return {"deleted_count": 0, "deleted_company_ids": []}
    valid_role = None if mark_contacts_role == "keep" else (mark_contacts_role if mark_contacts_role in {"provider", "platform", "unknown"} else "unknown")
    now = _utc_now()

    with atomic_transaction(conn):
        ph = ",".join("?" for _ in target_ids)
        existing_ids = [
            str(r["company_id"])
            for r in conn.execute(
                f"SELECT company_id FROM companies WHERE account_id = ? AND company_id IN ({ph})",
                [account_id, *target_ids],
            ).fetchall()
        ]
        if not existing_ids:
            return {"deleted_count": 0, "deleted_company_ids": []}

        eph = ",".join("?" for _ in existing_ids)
        affected_cids = [
            str(r["contact_id"])
            for r in conn.execute(
                f"SELECT contact_id FROM company_contacts WHERE account_id = ? AND company_id IN ({eph})",
                [account_id, *existing_ids],
            ).fetchall()
        ]

        # Delete companies (cascades company_contacts, shops, shipments, todos, logs, merge_suggestions)
        conn.execute(
            f"DELETE FROM companies WHERE account_id = ? AND company_id IN ({eph})",
            [account_id, *existing_ids],
        )

        # Lock affected contacts so L1 incremental scan never re-seeds them
        if valid_role and affected_cids:
            cph = ",".join("?" for _ in affected_cids)
            conn.execute(
                f"""
                UPDATE contacts
                SET role = ?, role_locked = 1, role_source = 'manual', role_version = role_version + 1
                WHERE account_id = ? AND contact_id IN ({cph}) AND is_self = 0
                """,
                [valid_role, account_id, *affected_cids],
            )

        # Exclude any group where deleted contacts were members and 0 remaining active company contacts exist
        if exclude_groups and affected_cids:
            cph = ",".join("?" for _ in affected_cids)
            candidate_groups = [
                str(r["conversation_id"])
                for r in conn.execute(
                    f"""
                    SELECT DISTINCT m.conversation_id
                    FROM members m
                    JOIN conversations v ON v.account_id = m.account_id AND v.conversation_id = m.conversation_id
                    WHERE m.account_id = ? AND v.kind = 'group' AND m.contact_id IN ({cph})
                    """,
                    [account_id, *affected_cids],
                ).fetchall()
            ]
            for gid in candidate_groups:
                has_remaining_merchant = conn.execute(
                    """
                    SELECT 1 FROM members m
                    JOIN company_contacts cc ON cc.account_id = m.account_id AND cc.contact_id = m.contact_id
                    WHERE m.account_id = ? AND m.conversation_id = ?
                    LIMIT 1
                    """,
                    (account_id, gid),
                ).fetchone()
                if has_remaining_merchant is None:
                    conn.execute(
                        """
                        INSERT INTO conversation_watermarks (
                            account_id, conversation_id, scene_type, scene_locked, excluded, updated_at
                        ) VALUES (?, ?, 'noise', 1, 1, ?)
                        ON CONFLICT(account_id, conversation_id) DO UPDATE SET
                            excluded = 1, scene_locked = 1, updated_at = excluded.updated_at
                        """,
                        (account_id, gid, now),
                    )

    return {"deleted_count": len(existing_ids), "deleted_company_ids": existing_ids}


def _serialize_shipment(conn: sqlite3.Connection, account_id: str, row: sqlite3.Row) -> dict[str, Any]:
    ev_ids = json.loads(row["evidence_msg_ids"] or "[]")
    return {
        "shipment_id": row["shipment_id"],
        "company_id": row["company_id"],
        "shop_id": row["shop_id"],
        "event_date": row["event_date"],
        "status": row["status"],
        "order_no": row["order_no"],
        "channel": row["channel"],
        "cargo_summary": row["cargo_summary"],
        "target_warehouse": row["target_warehouse"],
        "quote_note": row["quote_note"],
        "evidence_msg_ids": ev_ids,
        "evidence_snippet": _load_message_snippet(conn, account_id, ev_ids[0] if ev_ids else None),
        "source": row["source"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _load_message_snippet(conn: sqlite3.Connection, account_id: str, message_id: str | None) -> dict[str, Any] | None:
    if not message_id:
        return None
    row = conn.execute(
        """
        SELECT m.message_id, m.sent_at, m.body, m.sender_id, v.title AS conv_title, v.kind AS conv_kind,
               c.custom_remark, c.remark, c.nickname, c.contact_id
        FROM messages m
        JOIN conversations v ON v.account_id = m.account_id AND v.conversation_id = m.conversation_id
        LEFT JOIN contacts c ON c.account_id = m.account_id AND c.contact_id = m.sender_id
        WHERE m.account_id = ? AND m.message_id = ?
        """,
        (account_id, message_id),
    ).fetchone()
    if row is None:
        return None
    sender_name = "未知"
    if row["contact_id"]:
        sender_name, _ = _contact_display_and_copy(row)
    sent_at = str(row["sent_at"] or "")
    return {
        "message_id": str(row["message_id"]),
        "sent_at": sent_at,
        "day": beijing_day_str(sent_at) if sent_at else beijing_today().isoformat(),
        "sender_name": sender_name,
        "source_title": str(row["conv_title"] or ("私聊" if row["conv_kind"] == "private" else "群聊")),
        "text": str(row["body"] or "").strip()[:160],
    }


def _serialize_todo(conn: sqlite3.Connection, account_id: str, row: sqlite3.Row) -> dict[str, Any]:
    trigger_name = ""
    if row["contact_id"]:
        c_row = conn.execute(
            "SELECT * FROM contacts WHERE account_id = ? AND contact_id = ?",
            (account_id, row["contact_id"]),
        ).fetchone()
        if c_row is not None:
            trigger_name, _ = _contact_display_and_copy(c_row)
    return {
        "todo_id": row["todo_id"],
        "company_id": row["company_id"],
        "contact_id": row["contact_id"],
        "contact_name": trigger_name,
        "kind": row["kind"],
        "title": row["title"],
        "reason": row["reason"],
        "due_date": row["due_date"],
        "status": row["status"],
        "source": row["source"],
        "evidence_msg_id": row["evidence_msg_id"],
        "evidence_snippet": _load_message_snippet(conn, account_id, row["evidence_msg_id"]),
        "completion_note": row["completion_note"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "completed_at": row["completed_at"],
    }


def get_company_summary(conn: sqlite3.Connection, account_id: str, company_id: str) -> dict[str, Any]:
    res = list_companies(conn, account_id, company_id_only=company_id)
    if not res["items"]:
        raise KeyError("company_not_found")
    return res["items"][0]


def list_companies(
    conn: sqlite3.Connection,
    account_id: str,
    *,
    stage: str | None = None,
    q: str = "",
    company_id_only: str | None = None,
) -> dict[str, Any]:
    funnel_counts = {s: 0 for s in ("新建联", "需求沟通", "报价促单", "已下单", "暂缓")}
    where = ["account_id = ?"]
    params: list[Any] = [account_id]
    if company_id_only:
        where.append("company_id = ?")
        params.append(company_id_only)
    rows = conn.execute(
        f"SELECT * FROM companies WHERE {' AND '.join(where)} ORDER BY COALESCE(last_message_at, updated_at) DESC, company_name ASC",
        params,
    ).fetchall()

    # Batch fetch contacts, shops, shipments, open todos, and merge suggestions
    contacts_by_co: dict[str, list[dict[str, str]]] = {}
    for r in conn.execute(
        """
        SELECT cc.company_id, c.contact_id, c.custom_remark, c.remark, c.nickname
        FROM company_contacts cc
        JOIN contacts c ON c.account_id = cc.account_id AND c.contact_id = cc.contact_id
        WHERE cc.account_id = ?
        ORDER BY cc.created_at ASC
        """,
        (account_id,),
    ).fetchall():
        disp, copy_n = _contact_display_and_copy(r)
        contacts_by_co.setdefault(r["company_id"], []).append(
            {"contact_id": r["contact_id"], "display_name": disp, "copy_name": copy_n}
        )

    shops_by_co: dict[str, list[dict[str, str]]] = {}
    for r in conn.execute(
        "SELECT * FROM company_shops WHERE account_id = ? ORDER BY created_at ASC",
        (account_id,),
    ).fetchall():
        shops_by_co.setdefault(r["company_id"], []).append(
            {
                "shop_id": r["shop_id"],
                "shop_name": r["shop_name"],
                "merchant_entity_id": r["merchant_entity_id"],
                "route_note": r["route_note"],
            }
        )

    ship_stats_by_co: dict[str, dict[str, Any]] = {}
    for r in conn.execute(
        """
        SELECT company_id, status, order_no, cargo_summary, channel, target_warehouse, quote_note, event_date
        FROM company_shipments
        WHERE account_id = ?
        ORDER BY event_date DESC, created_at DESC
        """,
        (account_id,),
    ).fetchall():
        st = ship_stats_by_co.setdefault(
            r["company_id"],
            {"ordered": 0, "intent": 0, "total": 0, "latest_summary": "", "latest_detail": "", "latest_warehouse": "", "latest_channel": "", "latest_cargo": "", "latest_quote": "", "order_nos": []},
        )
        st["total"] += 1
        if r["status"] == "ordered":
            st["ordered"] += 1
        elif r["status"] == "intent":
            st["intent"] += 1
        if r["status"] != "cancelled" and not st["latest_summary"] and (r["cargo_summary"] or r["channel"] or r["target_warehouse"] or r["quote_note"]):
            parts = [p for p in (r["channel"], r["target_warehouse"], r["cargo_summary"], r["quote_note"]) if p]
            st["latest_summary"] = f"{r['channel'] + ' · ' if r['channel'] else ''}{r['cargo_summary'] or r['target_warehouse']}"
            st["latest_detail"] = " · ".join(parts)
            st["latest_warehouse"] = str(r["target_warehouse"] or "")
            st["latest_channel"] = str(r["channel"] or "")
            st["latest_cargo"] = str(r["cargo_summary"] or "")
            st["latest_quote"] = str(r["quote_note"] or "")
        if r["order_no"]:
            st["order_nos"].append(r["order_no"])

    todos_by_co: dict[str, list[sqlite3.Row]] = {}
    for r in conn.execute(
        "SELECT * FROM company_todos WHERE account_id = ? AND status = 'open' ORDER BY COALESCE(due_date, '9999-12-31') ASC, created_at ASC",
        (account_id,),
    ).fetchall():
        todos_by_co.setdefault(r["company_id"], []).append(r)

    merge_sug_counts: dict[str, int] = {}
    for r in conn.execute(
        "SELECT company_id, COUNT(*) AS cnt FROM company_merge_suggestions WHERE account_id = ? AND status = 'pending' GROUP BY company_id",
        (account_id,),
    ).fetchall():
        merge_sug_counts[r["company_id"]] = int(r["cnt"])

    needle = q.strip().lower()
    items: list[dict[str, Any]] = []
    for co in rows:
        cid = co["company_id"]
        st_label = co["stage"]
        if st_label in funnel_counts:
            funnel_counts[st_label] += 1

        if stage and stage not in ("all", "") and st_label != stage:
            continue

        c_list = contacts_by_co.get(cid, [])
        s_list = shops_by_co.get(cid, [])
        sh_stat = ship_stats_by_co.get(cid, {"ordered": 0, "intent": 0, "total": 0, "latest_summary": "", "latest_detail": "", "latest_warehouse": "", "latest_channel": "", "latest_cargo": "", "latest_quote": "", "order_nos": []})
        t_list = todos_by_co.get(cid, [])

        primary_cid = co["primary_contact_id"]
        primary_obj = next((c for c in c_list if c["contact_id"] == primary_cid), c_list[0] if c_list else None)

        co_col_keys = set(co.keys())
        mem_txt = clean_rolling_memory_text(co["rolling_memory"])
        shop_routes = [s["route_note"].strip() for s in s_list if s.get("route_note") and s["route_note"].strip()]
        stored_profile = {
            k: clean_cargo_value(co[k], 80) if k in co_col_keys else ""
            for k in CARGO_PROFILE_KEYS
        }
        inferred_profile = extract_structured_cargo_from_text(
            mem_txt,
            ship_warehouse=sh_stat.get("latest_warehouse", ""),
            ship_channel=sh_stat.get("latest_channel", ""),
            ship_cargo=sh_stat.get("latest_cargo", ""),
            ship_quote=sh_stat.get("latest_quote", ""),
            route_notes=shop_routes,
        )
        try:
            cargo_locks = json.loads(co["cargo_locks_json"] or "{}") if "cargo_locks_json" in co_col_keys else {}
        except Exception:
            cargo_locks = {}
        cargo_profile = {
            k: stored_profile[k] if cargo_locks.get(k) else (stored_profile[k] or inferred_profile[k])
            for k in CARGO_PROFILE_KEYS
        }

        cargo_segments: list[str] = [
            v for v in (
                cargo_profile["target_markets"],
                cargo_profile["preferred_channels"],
                cargo_profile["cargo_category"],
                cargo_profile["typical_volume"],
                cargo_profile["latest_quote_summary"],
            ) if v
        ]
        latest_c_raw = clean_cargo_value(sh_stat.get("latest_cargo", ""), 60)
        if latest_c_raw and not any(latest_c_raw in seg for seg in cargo_segments):
            cargo_segments.append(latest_c_raw)
        if not cargo_segments:
            if sh_stat.get("latest_detail"):
                cargo_segments.append(str(sh_stat["latest_detail"]))
            for sr in shop_routes[:2]:
                if not any(sr in seg for seg in cargo_segments):
                    cargo_segments.append(sr)
            if mem_txt:
                cargo_segments.append(mem_txt)
            elif (co["manual_note"] or "").strip():
                cargo_segments.append((co["manual_note"] or "").strip())
        cargo_profile_summary = " ｜ ".join(cargo_segments)[:180]

        search_blob = " ".join(
            [
                co["company_name"],
                co["ai_suggested_name"],
                mem_txt,
                co["manual_note"],
                cargo_profile_summary,
                *cargo_profile.values(),
                *(c["display_name"] + " " + c["copy_name"] for c in c_list),
                *(s["shop_id"] + " " + s["shop_name"] + " " + s["merchant_entity_id"] + " " + (s.get("route_note") or "") for s in s_list),
                *sh_stat["order_nos"],
                sh_stat["latest_summary"],
                sh_stat["latest_detail"],
            ]
        ).lower()
        if needle and needle not in search_blob:
            continue

        items.append(
            {
                "company_id": cid,
                "company_name": co["company_name"],
                "name_confirmed": bool(co["name_confirmed"]),
                "ai_suggested_name": co["ai_suggested_name"],
                "name_evidence_msg_id": co["name_evidence_msg_id"],
                "primary_contact_id": primary_obj["contact_id"] if primary_obj else None,
                "primary_contact_name": primary_obj["display_name"] if primary_obj else "",
                "primary_contact_copy": primary_obj["copy_name"] if primary_obj else "",
                "contact_count": len(c_list),
                "shop_count": len(s_list),
                "shops_preview": s_list[:3],
                "stage": st_label,
                "stage_locked": bool(co["stage_locked"]),
                "rolling_memory": mem_txt,
                "cargo_profile": cargo_profile,
                "manual_note": co["manual_note"],
                "ordered_shipment_count": sh_stat["ordered"],
                "intent_shipment_count": sh_stat["intent"],
                "total_shipment_count": sh_stat["total"],
                "latest_shipment_summary": sh_stat["latest_summary"],
                "cargo_profile_summary": cargo_profile_summary,
                "open_todo_count": len(t_list),
                "top_todo_title": t_list[0]["title"] if t_list else "",
                "top_todo_due_date": t_list[0]["due_date"] if t_list else None,
                "merge_suggestions_count": merge_sug_counts.get(cid, 0),
                "search_text": search_blob[:500],
                "last_message_at": co["last_message_at"],
                "last_analyzed_at": co["last_analyzed_at"],
                "updated_at": co["updated_at"],
            }
        )

    # Sort companies with open todos or recent activity first
    items.sort(key=lambda x: (0 if x["open_todo_count"] > 0 else 1, -x["open_todo_count"]))
    return {
        "funnel_counts": funnel_counts,
        "total": len(items),
        "items": items,
    }


def get_company_detail(conn: sqlite3.Connection, account_id: str, company_id: str) -> dict[str, Any]:
    co_summary = get_company_summary(conn, account_id, company_id)
    co_row = _ensure_company_exists(conn, account_id, company_id)
    primary_cid = co_summary["primary_contact_id"]

    contacts = []
    for r in conn.execute(
        """
        SELECT cc.contact_id, cc.created_at, c.custom_remark, c.remark, c.nickname
        FROM company_contacts cc
        JOIN contacts c ON c.account_id = cc.account_id AND c.contact_id = cc.contact_id
        WHERE cc.account_id = ? AND cc.company_id = ?
        ORDER BY CASE WHEN cc.contact_id = ? THEN 0 ELSE 1 END, cc.created_at ASC
        """,
        (account_id, company_id, primary_cid or ""),
    ).fetchall():
        disp, copy_n = _contact_display_and_copy(r)
        contacts.append(
            {
                "contact_id": r["contact_id"],
                "display_name": disp,
                "copy_name": copy_n,
                "is_primary": r["contact_id"] == primary_cid,
                "created_at": r["created_at"],
            }
        )

    merge_suggestions = []
    for r in conn.execute(
        """
        SELECT ms.candidate_contact_id, ms.shared_conversation_id, ms.created_at,
               c.custom_remark, c.remark, c.nickname, v.title AS group_title
        FROM company_merge_suggestions ms
        JOIN contacts c ON c.account_id = ms.account_id AND c.contact_id = ms.candidate_contact_id
        LEFT JOIN conversations v ON v.account_id = ms.account_id AND v.conversation_id = ms.shared_conversation_id
        WHERE ms.account_id = ? AND ms.company_id = ? AND ms.status = 'pending'
        ORDER BY ms.created_at DESC
        """,
        (account_id, company_id),
    ).fetchall():
        disp, copy_n = _contact_display_and_copy(dict(r, contact_id=r["candidate_contact_id"]))
        merge_suggestions.append(
            {
                "contact_id": r["candidate_contact_id"],
                "display_name": disp,
                "copy_name": copy_n,
                "shared_group_title": r["group_title"] or "",
            }
        )

    shops = [
        dict(r)
        for r in conn.execute(
            "SELECT shop_id, shop_name, merchant_entity_id, route_note, created_at FROM company_shops WHERE account_id = ? AND company_id = ? ORDER BY created_at ASC",
            (account_id, company_id),
        ).fetchall()
    ]

    shipments = [
        _serialize_shipment(conn, account_id, r)
        for r in conn.execute(
            "SELECT * FROM company_shipments WHERE account_id = ? AND company_id = ? ORDER BY event_date DESC, created_at DESC",
            (account_id, company_id),
        ).fetchall()
    ]

    todos = [
        _serialize_todo(conn, account_id, r)
        for r in conn.execute(
            """
            SELECT * FROM company_todos
            WHERE account_id = ? AND company_id = ? AND status != 'dismissed'
            ORDER BY CASE WHEN status = 'open' THEN 0 ELSE 1 END,
                     COALESCE(due_date, '9999-12-31') ASC,
                     created_at DESC
            LIMIT 60
            """,
            (account_id, company_id),
        ).fetchall()
    ]

    logs = [
        dict(r)
        for r in conn.execute(
            "SELECT id, action_type, stage_before, stage_after, note, next_follow_up_at, created_at FROM company_logs WHERE account_id = ? AND company_id = ? ORDER BY created_at DESC, id DESC LIMIT 40",
            (account_id, company_id),
        ).fetchall()
    ]

    name_evidence = _load_message_snippet(conn, account_id, co_row["name_evidence_msg_id"])
    return {
        "company": {**co_summary, "name_evidence_snippet": name_evidence},
        "contacts": contacts,
        "merge_suggestions": merge_suggestions,
        "shops": shops,
        "shipments": shipments,
        "todos": todos,
        "logs": logs,
    }


def list_todos_feed(conn: sqlite3.Connection, account_id: str) -> dict[str, Any]:
    today_iso = beijing_today().isoformat()
    rows = conn.execute(
        """
        SELECT t.*, co.company_name, co.stage, co.primary_contact_id
        FROM company_todos t
        JOIN companies co ON co.account_id = t.account_id AND co.company_id = t.company_id
        WHERE t.account_id = ? AND t.status = 'open'
        """,
        (account_id,),
    ).fetchall()

    kind_rank = {
        "reply_inquiry": 0,
        "chase_provider": 1,
        "manual": 2,
        "follow_quote": 3,
        "verify_intent": 4,
        "icebreak": 5,
        "campaign": 6,
    }

    items: list[dict[str, Any]] = []
    for r in rows:
        serialized = _serialize_todo(conn, account_id, r)
        due = r["due_date"]
        is_overdue = bool(due and due < today_iso)
        is_today = bool(not due or due <= today_iso)
        if r["kind"] in ("reply_inquiry", "chase_provider") or (r["kind"] == "manual" and is_today):
            bucket = "immediate"
        elif r["kind"] == "verify_intent":
            bucket = "verify"
        elif r["kind"] in ("follow_quote", "manual"):
            bucket = "quoting"
        else:
            bucket = "planned"

        primary_name = ""
        if r["primary_contact_id"]:
            pc = conn.execute(
                "SELECT * FROM contacts WHERE account_id = ? AND contact_id = ?",
                (account_id, r["primary_contact_id"]),
            ).fetchone()
            if pc:
                primary_name, _ = _contact_display_and_copy(pc)

        items.append(
            {
                **serialized,
                "company_name": r["company_name"],
                "company_stage": r["stage"],
                "primary_contact_name": primary_name,
                "bucket": bucket,
                "is_overdue": is_overdue,
                "_sort": (
                    0 if bucket == "immediate" else 1 if bucket in ("quoting", "verify") else 2,
                    due or today_iso,
                    kind_rank.get(r["kind"], 9),
                ),
            }
        )

    items.sort(key=lambda x: x["_sort"])
    for it in items:
        it.pop("_sort", None)

    return {
        "today": today_iso,
        "total": len(items),
        "counts": {
            "immediate": sum(1 for x in items if x["bucket"] == "immediate"),
            "quoting": sum(1 for x in items if x["bucket"] == "quoting"),
            "verify": sum(1 for x in items if x["bucket"] == "verify"),
            "planned": sum(1 for x in items if x["bucket"] == "planned"),
        },
        "items": items,
    }


def list_contact_candidates(
    conn: sqlite3.Connection,
    account_id: str,
    company_id: str,
    *,
    q: str = "",
    limit: int = 25,
) -> list[dict[str, Any]]:
    _ensure_company_exists(conn, account_id, company_id)
    bound_here = {
        r["contact_id"]
        for r in conn.execute(
            "SELECT contact_id FROM company_contacts WHERE account_id = ? AND company_id = ?",
            (account_id, company_id),
        ).fetchall()
    }
    other_bindings = {
        r["contact_id"]: r["company_name"]
        for r in conn.execute(
            """
            SELECT cc.contact_id, co.company_name
            FROM company_contacts cc
            JOIN companies co ON co.account_id = cc.account_id AND co.company_id = cc.company_id
            WHERE cc.account_id = ? AND cc.company_id != ?
            """,
            (account_id, company_id),
        ).fetchall()
    }
    needle = q.strip().lower()
    results: list[dict[str, Any]] = []
    for r in conn.execute(
        """
        SELECT contact_id, custom_remark, remark, nickname, role
        FROM contacts
        WHERE account_id = ? AND is_self = 0 AND identity_state = 'active'
        ORDER BY CASE WHEN role = 'merchant' THEN 0 ELSE 1 END, contact_id ASC
        """,
        (account_id,),
    ).fetchall():
        cid = r["contact_id"]
        if cid in bound_here:
            continue
        disp, copy_n = _contact_display_and_copy(r)
        if is_bot_name(disp):
            continue
        if needle and needle not in f"{disp} {copy_n} {cid}".lower():
            continue
        results.append(
            {
                "contact_id": cid,
                "display_name": disp,
                "copy_name": copy_n,
                "role": r["role"],
                "current_company_name": other_bindings.get(cid, ""),
            }
        )
        if len(results) >= limit:
            break
    return results


def batch_update_company_todos(
    conn: sqlite3.Connection,
    account_id: str,
    todo_ids: list[str],
    *,
    action: Literal["dismiss", "done", "snooze"],
    due_date: str | None = None,
) -> dict[str, Any]:
    ids = [t.strip() for t in dict.fromkeys(todo_ids or []) if t and t.strip()]
    if not ids:
        return {"updated_count": 0, "action": action}
    if action not in ("dismiss", "done", "snooze"):
        raise ValueError("invalid_batch_todo_action")
    clean_due = (due_date or "").strip()
    if action == "snooze":
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", clean_due):
            raise ValueError("due_date_required")
    now = _utc_now()
    ph = ",".join("?" for _ in ids)
    with atomic_transaction(conn):
        if action == "dismiss":
            cur = conn.execute(
                f"UPDATE company_todos SET status = 'dismissed', updated_at = ? WHERE account_id = ? AND status = 'open' AND todo_id IN ({ph})",
                [now, account_id, *ids],
            )
        elif action == "done":
            cur = conn.execute(
                f"UPDATE company_todos SET status = 'done', completed_at = ?, updated_at = ? WHERE account_id = ? AND status = 'open' AND todo_id IN ({ph})",
                [now, now, account_id, *ids],
            )
        else:
            cur = conn.execute(
                f"UPDATE company_todos SET due_date = ?, updated_at = ? WHERE account_id = ? AND status = 'open' AND todo_id IN ({ph})",
                [clean_due, now, account_id, *ids],
            )
    return {"updated_count": int(cur.rowcount or 0), "action": action}
