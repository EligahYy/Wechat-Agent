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

from ..contacts.classifier import classify_by_rules, is_bot_name
from ..wechat_xml import is_wechat_xml_payload, parse_wechat_xml_message, sanitize_display_name
from ..time_utils import beijing_day_str, beijing_today
from .company_links import atomic_transaction
from .follow_up_rules import VALID_STAGES, normalize_stage
from .effective_comm import has_explicit_merchant_remark
from .privacy_purge import load_purged_contact_ids

VALID_SHIPMENT_STATUSES = {"intent", "ordered", "external", "cancelled"}
VALID_CHANNELS = {"", "海运", "班列", "卡航", "空派", "美森", "以星", "普船", "海卡"}

_CHANNEL_SYNONYM_MAP = {
    "铁运": "班列",
    "铁路": "班列",
    "中欧班列": "班列",
    "铁派": "班列",
    "空运": "空派",
    "空卡": "空派",
    "海派": "海运",
    "快船": "美森",
    "卡派": "卡航",
    "中欧卡航": "卡航",
}


def normalize_shipment_channel(raw_ch: str | None) -> str:
    s = (raw_ch or "").strip()
    if not s:
        return ""
    if s in VALID_CHANNELS:
        return s
    if s in _CHANNEL_SYNONYM_MAP:
        return _CHANNEL_SYNONYM_MAP[s]
    for kw, target in (
        ("美森", "美森"),
        ("以星", "以星"),
        ("海卡", "海卡"),
        ("普船", "普船"),
        ("卡航", "卡航"),
        ("班列", "班列"),
        ("铁", "班列"),
        ("空", "空派"),
        ("海", "海运"),
    ):
        if kw in s:
            return target
    return ""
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
VALID_BLOCKER_TYPES = {
    "",
    "price",
    "timeliness",
    "waiting_cargo",
    "qualification",
    "platform_issue",
    "awaiting_quote",
    "polite_hold",
    "other",
}
BLOCKER_TYPE_LABELS: dict[str, str] = {
    "price": "价格不满意",
    "timeliness": "时效船期不合",
    "waiting_cargo": "等货好/箱单",
    "qualification": "税号资质办理中",
    "platform_issue": "平台政策/建单受阻",
    "awaiting_quote": "等服务商核价",
    "polite_hold": "客套暂无货",
    "other": "其他卡点",
}
VALID_FOLLOWUP_MODES = {"active", "price_card_pool", "dormant"}
UNSET = object()


def clean_blocker_note(val: str | None, max_len: int = 160) -> str:
    s = re.sub(r"\s+", " ", (val or "").strip())
    if not s or EMPTY_CARGO_FILLER_RE.fullmatch(s):
        return ""
    return s[:max_len]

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
    if (s.startswith("<") and s.endswith(">")) or "或留空" in s:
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
    r"(?:(?:海运|卡航|班列|铁路|空派|包税|自税)[^\n，。；;|｜]{0,8}?)?\d+(?:\.\d+)?(?:/\d+(?:\.\d+)?)?(?:\+\d+(?:\.\d+)?)?\s*元?/(?:kg|公斤|方|cbm)(?:\s*(?:\+\s*[^\n，。；;|｜]{1,12}|包税|含税|自税))?",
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
        fallback_q = ""
        for qm in _QUOTE_EXTRACT_RE.finditer(blob):
            cand_q = clean_cargo_value(qm.group(0), 56)
            if not cand_q:
                continue
            if not fallback_q:
                fallback_q = cand_q
            ctx_after = blob[qm.end() : qm.end() + 8]
            num_m = re.search(r"\d+(?:\.\d+)?", cand_q)
            first_num = float(num_m.group(0)) if num_m else 0.0
            is_surcharge = first_num < 3.0 and "提货" in (cand_q + ctx_after)
            if not is_surcharge and first_num >= 3.0:
                quote_sum = cand_q
                break
        if not quote_sum and fallback_q:
            num_fb = re.search(r"\d+(?:\.\d+)?", fallback_q)
            if not (num_fb and float(num_fb.group(0)) < 3.0 and "提货" in blob):
                quote_sum = fallback_q

    return {
        "target_markets": clean_cargo_value(target_markets, 60),
        "preferred_channels": clean_cargo_value(preferred_channels, 48),
        "cargo_category": clean_cargo_value(cargo_cat, 60),
        "typical_volume": clean_cargo_value(typical_volume, 40),
        "latest_quote_summary": clean_cargo_value(quote_sum, 60),
    }

_ORDER_AND_TRACKING_TOKEN_RE = re.compile(
    r"(?:EU-FH[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*|\b[A-Z]{3,6}\d{7,16}\b|\b\d{3}[A-Z0-9]{8,16}\b)",
    re.IGNORECASE,
)
_ORDER_LABEL_PREFIX_RE = re.compile(
    r"(?:平台|物流|头程|发货)?(?:订单号|运单号|提单号|账单号|单号)\s*[:：#\-—~～]*",
    re.IGNORECASE,
)
_SHIP_NOTICE_CLAUSE_RE = re.compile(
    r"(?:船名\s*[A-Za-z0-9][A-Za-z0-9\s/\-_.]*(?:转[A-Za-z0-9\s/\-_.]+)?"
    r"|绕行好望角"
    r"|[^，。,;；\n]*(?:全段账单|账单请查收|船东通知|请注意如下|开船通知|到港通知|已经提交了|已提交)[^，。,;；\n]*"
    r"|(?:盐田|蛇口|南沙|上海|宁波|青岛|厦门|天津)\s*起运"
    r"|\b\d{1,2}\s*号\s*(?:盐田|蛇口|南沙|上海|宁波|青岛|厦门|天津)的?)",
    re.IGNORECASE,
)
_BARE_PORT_LABEL_RE = re.compile(
    r"(?:^|[\s，。,;；/|+\-—]+)(?:上海|天津|盐田|蛇口|南沙|宁波|青岛|厦门|深圳|广州)\s*(?:[:：]|[-—]{2,})?\s*(?=$|[\s，。,;；/|+\-—])"
)
_REAL_CARGO_OR_VOLUME_RE = re.compile(
    r"(?:\d+(?:\.\d+)?\s*(?:箱|件|托|托盘|方|立方|cbm|kg|公斤|吨|柜|gp|hq|票)"
    r"|整柜|拼柜|拼箱|高柜|小柜|大柜|40hq|40gp|20gp"
    r"|带电|内置电|纯电|带磁|液体|粉末|敏感货|普货"
    r"|厨具|刀具|锅具|家具|家居|灯具|灯饰|玩具|服装|女装|男装|鞋|包|箱包|家电|小家电|电器|插座|电子|数码|汽配|五金|工具|宠物|美妆|护肤|日用|百货|户外|运动|自行车|滑板车|器械|绿植|饰品|文具|母婴)",
    re.IGNORECASE,
)


def shipment_cargo_has_order_noise(raw_text: str | None) -> bool:
    s = (raw_text or "").strip()
    if not s:
        return False
    return bool(
        _ORDER_AND_TRACKING_TOKEN_RE.search(s)
        or _ORDER_LABEL_PREFIX_RE.search(s)
        or _SHIP_NOTICE_CLAUSE_RE.search(s)
    )


def clean_shipment_cargo_summary(raw_text: str | None, *, from_raw_order_msg: bool = False) -> str:
    """Sanitize `company_shipments.cargo_summary` ('货量与品名') so EU-FH order numbers, B/L codes,
    port-to-order lists, vessel schedules, and billing notices NEVER pollute the cargo column.
    """
    s = (raw_text or "").strip()
    if not s:
        return ""
    had_noise = shipment_cargo_has_order_noise(s)
    s = _SHIP_NOTICE_CLAUSE_RE.sub(" ", s)
    s = _ORDER_AND_TRACKING_TOKEN_RE.sub(" ", s)
    s = _ORDER_LABEL_PREFIX_RE.sub(" ", s)
    # Remove leftover port labels like '上海：  天津：  盐田：' or '---盐田 ---天津'
    for _ in range(2):
        s = _BARE_PORT_LABEL_RE.sub(" ", s)
    # Collapse repeated separators and trim punctuation
    s = re.sub(r"[\s\-—~～:：|+/]+(?=[，。,;；]|$)", "", s)
    s = re.sub(r"(?:^|[，。,;；])\s*[\-—~～:：|+/]+", " ", s)
    parts = [
        seg.strip(" ，。,;；:：-—~～/|+!！?？")
        for seg in re.split(r"[，。,;；\n]+", s)
    ]
    parts = [seg for seg in parts if seg]
    if from_raw_order_msg or had_noise:
        parts = [seg for seg in parts if _REAL_CARGO_OR_VOLUME_RE.search(seg)]
    cleaned = "，".join(parts)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip(" ，。,;；:：-—~～/|+!！?？")
    return cleaned[:80]


def contact_has_recorded_messages(conn: sqlite3.Connection, account_id: str, contact_id: str) -> bool:
    """Return True iff `contact_id` has >= 1 real recorded message (non-system/revoke, non-friend-verify,
    non-bare-sticker): either authored by `contact_id` in ANY conversation, OR inside a 1:1 private
    conversation belonging to `contact_id`.
    """
    from .effective_comm import is_bare_visual_noise, is_friend_verify_only

    cid = (contact_id or "").strip()
    if not cid:
        return False

    # 1) Authored by cid in any non-excluded room
    authored_rows = conn.execute(
        """
        SELECT kind, body FROM messages
        WHERE account_id = ? AND sender_id = ? AND kind NOT IN ('system', 'revoke')
        ORDER BY sent_at DESC LIMIT 15
        """,
        (account_id, cid),
    ).fetchall()
    for r in authored_rows:
        b = str(r["body"] or "")
        k = str(r["kind"] or "text")
        if not is_bare_visual_noise(b, k) and not is_friend_verify_only(b):
            return True

    # 2) Any real message (including outbound self icebreak) in cid's 1:1 private room
    conv_cols = {r[1] for r in conn.execute("PRAGMA table_info(conversations)").fetchall()}
    peer_col_clause = "OR v.peer_contact_id = ? " if "peer_contact_id" in conv_cols else ""
    priv_args = [account_id, cid, f"priv:%:{cid}"] + ([cid] if "peer_contact_id" in conv_cols else []) + [cid]
    priv_rows = conn.execute(
        f"""
        SELECT m.kind, m.body
        FROM messages m
        JOIN conversations v ON v.account_id = m.account_id AND v.conversation_id = m.conversation_id
        WHERE m.account_id = ?
          AND v.kind = 'private'
          AND (
              v.conversation_id = ?
              OR v.conversation_id LIKE ?
              {peer_col_clause}
              OR EXISTS (
                  SELECT 1 FROM members peer
                  WHERE peer.account_id = v.account_id
                    AND peer.conversation_id = v.conversation_id
                    AND peer.contact_id = ?
              )
          )
          AND m.kind NOT IN ('system', 'revoke')
        ORDER BY m.sent_at DESC LIMIT 15
        """,
        priv_args,
    ).fetchall()
    for r in priv_rows:
        b = str(r["body"] or "")
        k = str(r["kind"] or "text")
        if not is_bare_visual_noise(b, k) and not is_friend_verify_only(b):
            return True

    return False



def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def generate_company_id() -> str:
    """Return a globally unique, immutable company_id decoupled from any contact_id."""
    return f"cmp_{secrets.token_hex(6)}"


def _contact_display_and_copy(row: sqlite3.Row | dict) -> tuple[str, str]:
    cid = str(row["contact_id"])
    custom = sanitize_display_name(str(row["custom_remark"] or ""), cid) if "custom_remark" in row.keys() else ""
    remark = sanitize_display_name(str(row["remark"] or ""), cid) if "remark" in row.keys() else ""
    nickname = sanitize_display_name(str(row["nickname"] or ""), cid) if "nickname" in row.keys() else ""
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
    lock_contact_role: bool = True,
    region: str = "eu",
    owner_user_id: str | None = None,
    lead_source: str = "native",
) -> dict[str, Any]:
    name = (company_name or "").strip()
    if not name:
        raise ValueError("company_name_required")
    norm_stage = normalize_stage(stage)
    norm_region = "us" if (region or "").strip().lower() == "us" else "eu"
    norm_source = lead_source if lead_source in ("native", "cross_region", "manual") else "native"
    now = _utc_now()
    company_id = generate_company_id()
    with atomic_transaction(conn):
        while conn.execute(
            "SELECT 1 FROM companies WHERE account_id = ? AND company_id = ?",
            (account_id, company_id),
        ).fetchone():
            company_id = generate_company_id()
        co_cols = {r[1] for r in conn.execute("PRAGMA table_info(companies)").fetchall()}
        if "region" in co_cols:
            conn.execute(
                """
                INSERT INTO companies (
                    account_id, company_id, company_name, name_confirmed,
                    primary_contact_id, stage, stage_locked, rolling_memory,
                    manual_note, region, owner_user_id, lead_source, created_at, updated_at
                ) VALUES (?, ?, ?, ?, NULL, ?, 0, '', ?, ?, ?, ?, ?, ?)
                """,
                (
                    account_id,
                    company_id,
                    name,
                    1 if name_confirmed else 0,
                    norm_stage,
                    (manual_note or "").strip(),
                    norm_region,
                    owner_user_id,
                    norm_source,
                    now,
                    now,
                ),
            )
        else:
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
            bind_company_contact(conn, account_id, company_id, primary_contact_id, set_primary=True, lock_contact_role=lock_contact_role)
    return get_company_summary(conn, account_id, company_id)


def ensure_seed_company_for_contact(
    conn: sqlite3.Connection,
    account_id: str,
    contact_id: str,
    *,
    require_messages: bool = False,
    region: str = "eu",
    owner_user_id: str | None = None,
    lead_source: str = "native",
) -> str | None:
    """Ensure a demand-side merchant contact belongs to a Company in `region`; return company_id or None if blocked."""
    cid = (contact_id or "").strip()
    if not cid or cid in load_purged_contact_ids(conn, account_id):
        return None
    norm_region = "us" if (region or "").strip().lower() == "us" else "eu"
    cc_cols = {r[1] for r in conn.execute("PRAGMA table_info(company_contacts)").fetchall()}
    if "region" in cc_cols:
        existing = conn.execute(
            "SELECT company_id FROM company_contacts WHERE account_id = ? AND region = ? AND contact_id = ?",
            (account_id, norm_region, cid),
        ).fetchone()
    else:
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
    if not bool(c_row["role_locked"]):
        r_dec = classify_by_rules(display_name)
        if r_dec is not None and r_dec.role in ("platform", "provider"):
            return None
    if require_messages and not contact_has_recorded_messages(conn, account_id, cid):
        return None

    now = _utc_now()
    name_confirmed = bool(str(c_row["custom_remark"] or "").strip()) and lead_source != "cross_region"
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
            lock_contact_role=bool(c_row["role_locked"]),
            region=norm_region,
            owner_user_id=owner_user_id,
            lead_source=lead_source,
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
    lock_contact_role: bool = True,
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

        co_keys_bind = set(co.keys())
        has_region_cc = "region" in {r[1] for r in conn.execute("PRAGMA table_info(company_contacts)").fetchall()}
        co_region = str(co["region"] or "eu") if "region" in co_keys_bind else "eu"
        if has_region_cc:
            prev_binding = conn.execute(
                "SELECT company_id FROM company_contacts WHERE account_id = ? AND region = ? AND contact_id = ?",
                (account_id, co_region, cid),
            ).fetchone()
        else:
            prev_binding = conn.execute(
                "SELECT company_id FROM company_contacts WHERE account_id = ? AND contact_id = ?",
                (account_id, cid),
            ).fetchone()
        prev_company_id = str(prev_binding["company_id"]) if prev_binding else None
        pre_other_members = conn.execute(
            "SELECT COUNT(*) FROM company_contacts WHERE account_id = ? AND company_id = ? AND contact_id != ?",
            (account_id, company_id, cid),
        ).fetchone()[0]

        if prev_company_id and prev_company_id != company_id:
            prev_count = conn.execute(
                "SELECT COUNT(*) FROM company_contacts WHERE account_id = ? AND company_id = ?",
                (account_id, prev_company_id),
            ).fetchone()[0]
            if prev_count == 1:
                # Single-contact company moving into target company -> full merge so zero shops/shipments/todos/logs are lost
                return merge_companies(conn, account_id, company_id, prev_company_id, new_primary_contact_id=cid if set_primary else None)
            _move_todos_to_company_collision_safe(
                conn,
                account_id,
                target_company_id=company_id,
                source_company_id=prev_company_id,
                contact_id_filter=cid,
                default_contact_id=cid,
            )
            conn.execute(
                "UPDATE company_logs SET company_id = ? WHERE account_id = ? AND company_id = ? AND contact_id = ?",
                (company_id, account_id, prev_company_id, cid),
            )
            if has_region_cc:
                conn.execute(
                    "DELETE FROM company_contacts WHERE account_id = ? AND region = ? AND contact_id = ?",
                    (account_id, co_region, cid),
                )
            else:
                conn.execute(
                    "DELETE FROM company_contacts WHERE account_id = ? AND contact_id = ?",
                    (account_id, cid),
                )
            if _reconcile_primary_contact(conn, account_id, prev_company_id) is None:
                conn.execute(
                    "DELETE FROM companies WHERE account_id = ? AND company_id = ?",
                    (account_id, prev_company_id),
                )

        if has_region_cc:
            conn.execute(
                """
                INSERT INTO company_contacts (account_id, region, contact_id, company_id, created_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(account_id, region, contact_id) DO UPDATE SET company_id = excluded.company_id
                """,
                (account_id, co_region, cid, company_id, now),
            )
        else:
            conn.execute(
                """
                INSERT INTO company_contacts (account_id, contact_id, company_id, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(account_id, contact_id) DO UPDATE SET company_id = excluded.company_id
                """,
                (account_id, cid, company_id, now),
            )
        if lock_contact_role:
            conn.execute(
                "UPDATE contacts SET role = 'merchant', role_locked = 1, role_source = 'manual', role_version = role_version + 1 WHERE account_id = ? AND contact_id = ?",
                (account_id, cid),
            )
        conn.execute(
            "DELETE FROM company_merge_suggestions WHERE account_id = ? AND candidate_contact_id = ?",
            (account_id, cid),
        )
        is_multi_contact_merge = bool(pre_other_members >= 1 or (prev_company_id and prev_company_id != company_id))
        if is_multi_contact_merge:
            _reconcile_company_todos_on_merge(conn, account_id, company_id, now=now)
        trig_sql = (
            ", pending_agent_trigger = 'company_merge', last_operator_event_at = ?"
            if (is_multi_contact_merge and "pending_agent_trigger" in set(co.keys()) and co["stage"] != "暂缓")
            else ""
        )
        trig_vals = [now] if trig_sql else []
        if set_primary or not co["primary_contact_id"]:
            conn.execute(
                f"UPDATE companies SET primary_contact_id = ?, last_analyzed_at = NULL, updated_at = ?{trig_sql} WHERE account_id = ? AND company_id = ?",
                (cid, now, *trig_vals, account_id, company_id),
            )
        else:
            conn.execute(
                f"UPDATE companies SET last_analyzed_at = NULL, updated_at = ?{trig_sql} WHERE account_id = ? AND company_id = ?",
                (now, *trig_vals, account_id, company_id),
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
    restored_company_id: str | None = None
    now = _utc_now()
    with atomic_transaction(conn):
        host_co = _ensure_company_exists(conn, account_id, company_id)
        cur = conn.execute(
            "DELETE FROM company_contacts WHERE account_id = ? AND company_id = ? AND contact_id = ?",
            (account_id, company_id, contact_id),
        )
        next_primary = _reconcile_primary_contact(conn, account_id, company_id)
        if next_primary is None:
            if cur.rowcount:
                conn.execute(
                    "UPDATE contacts SET role = 'unknown', role_locked = 1, role_source = 'manual', role_version = role_version + 1 WHERE account_id = ? AND contact_id = ? AND is_self = 0",
                    (account_id, contact_id),
                )
            conn.execute(
                "DELETE FROM companies WHERE account_id = ? AND company_id = ?",
                (account_id, company_id),
            )
            deleted_company = True
        else:
            # Unbinding one contact out of a multi-contact company: restore their standalone 1-person company & original todos!
            if cur.rowcount:
                c_row = conn.execute(
                    "SELECT role FROM contacts WHERE account_id = ? AND contact_id = ? AND is_self = 0",
                    (account_id, contact_id),
                ).fetchone()
                if c_row is not None and c_row["role"] not in ("provider", "platform"):
                    conn.execute(
                        "UPDATE contacts SET role = 'merchant', role_version = role_version + 1 WHERE account_id = ? AND contact_id = ? AND role != 'merchant'",
                        (account_id, contact_id),
                    )
                    host_reg = str(host_co["region"] or "eu") if "region" in set(host_co.keys()) else "eu"
                    host_owner = host_co["owner_user_id"] if "owner_user_id" in set(host_co.keys()) else None
                    restored_company_id = ensure_seed_company_for_contact(
                        conn, account_id, contact_id, require_messages=False, region=host_reg, owner_user_id=host_owner
                    )
                if restored_company_id:
                    _move_todos_to_company_collision_safe(
                        conn,
                        account_id,
                        target_company_id=restored_company_id,
                        source_company_id=company_id,
                        contact_id_filter=contact_id,
                        default_contact_id=contact_id,
                    )
                    conn.execute(
                        "UPDATE company_logs SET company_id = ? WHERE account_id = ? AND company_id = ? AND contact_id = ?",
                        (restored_company_id, account_id, company_id, contact_id),
                    )
                    # Re-open this contact's todo if it was auto-closed ONLY by merge reconciliation
                    solo_open_cnt = int(
                        conn.execute(
                            "SELECT COUNT(*) FROM company_todos WHERE account_id = ? AND company_id = ? AND status = 'open'",
                            (account_id, restored_company_id),
                        ).fetchone()[0]
                    )
                    if solo_open_cnt == 0:
                        suppressed_solo = conn.execute(
                            """
                            SELECT todo_id, kind, source FROM company_todos
                            WHERE account_id = ? AND company_id = ?
                              AND status = 'done' AND completion_note LIKE '合并公司档案%'
                            ORDER BY updated_at DESC LIMIT 1
                            """,
                            (account_id, restored_company_id),
                        ).fetchone()
                        if suppressed_solo is not None:
                            restored_dk = f"ai:{suppressed_solo['kind']}" if suppressed_solo["source"] == "ai" else None
                            conn.execute(
                                """
                                UPDATE company_todos
                                SET status = 'open', completion_note = '', completed_at = NULL,
                                    dedupe_key = ?, updated_at = ?
                                WHERE todo_id = ?
                                """,
                                (restored_dk, now, suppressed_solo["todo_id"]),
                            )
                            solo_open_cnt = 1
                    if solo_open_cnt == 0 and contact_has_recorded_messages(conn, account_id, contact_id):
                        host_keys = set(host_co.keys())
                        host_fmode = str(host_co["followup_mode"] or "active") if "followup_mode" in host_keys else "active"
                        if host_fmode == "price_card_pool":
                            conn.execute(
                                "UPDATE companies SET followup_mode = 'price_card_pool' WHERE account_id = ? AND company_id = ?",
                                (account_id, restored_company_id),
                            )
                        upsert_single_ai_todo(
                            conn,
                            account_id,
                            restored_company_id,
                            title="破冰了解欧区头程备货计划与常走渠道",
                            kind="icebreak",
                            reason="解绑恢复独立客户档案，待跟进触达",
                            due_date=beijing_today().isoformat(),
                            contact_id=contact_id,
                        )
                    else:
                        _reconcile_company_todos_on_merge(conn, account_id, restored_company_id, now=now)

                    # Symmetrically: if host company lost its active winner todo to the unbound contact, re-open host's merge-suppressed todo!
                    host_open_cnt = int(
                        conn.execute(
                            "SELECT COUNT(*) FROM company_todos WHERE account_id = ? AND company_id = ? AND status = 'open'",
                            (account_id, company_id),
                        ).fetchone()[0]
                    )
                    if host_open_cnt == 0:
                        suppressed_host = conn.execute(
                            """
                            SELECT todo_id, kind, source FROM company_todos
                            WHERE account_id = ? AND company_id = ?
                              AND status = 'done' AND completion_note LIKE '合并公司档案%'
                            ORDER BY updated_at DESC LIMIT 1
                            """,
                            (account_id, company_id),
                        ).fetchone()
                        if suppressed_host is not None:
                            host_dk = f"ai:{suppressed_host['kind']}" if suppressed_host["source"] == "ai" else None
                            conn.execute(
                                """
                                UPDATE company_todos
                                SET status = 'open', completion_note = '', completed_at = NULL,
                                    dedupe_key = ?, updated_at = ?
                                WHERE todo_id = ?
                                """,
                                (host_dk, now, suppressed_host["todo_id"]),
                            )

            if "memory_doc_json" in set(host_co.keys()):
                from .memory_ledger import (
                    CompanyMemoryDoc,
                    MemoryProfileSection,
                    compact_memory_doc,
                    detach_contact_from_memory_doc,
                    load_company_memory_doc,
                    save_company_memory_doc,
                )

                host_doc = load_company_memory_doc(conn, account_id, company_id, auto_bootstrap=True)
                cleaned_host_doc, moved_threads, moved_roles = detach_contact_from_memory_doc(host_doc, contact_id)
                save_company_memory_doc(conn, account_id, company_id, cleaned_host_doc)
                if restored_company_id and (moved_threads or moved_roles):
                    split_doc = CompanyMemoryDoc(
                        profile=MemoryProfileSection(contact_roles=moved_roles),
                        active_threads=moved_threads,
                    )
                    save_company_memory_doc(conn, account_id, restored_company_id, compact_memory_doc(split_doc))

            conn.execute(
                "UPDATE companies SET updated_at = ? WHERE account_id = ? AND company_id = ?",
                (now, account_id, company_id),
            )
    if deleted_company:
        return {"company_deleted": True, "company_id": company_id}
    det = get_company_detail(conn, account_id, company_id)
    if restored_company_id:
        det["restored_company_id"] = restored_company_id
        det["new_company_id"] = restored_company_id
    return det


MergeSuggestionAction = Literal[
    "accept",
    "split",
    "dismiss",
    "mark_platform",
    "mark_provider",
    "mark_unknown",
]


def resolve_merge_suggestion(
    conn: sqlite3.Connection,
    account_id: str,
    company_id: str,
    candidate_contact_id: str,
    action: MergeSuggestionAction,
) -> dict[str, Any]:
    now = _utc_now()
    role_mark_map = {
        "mark_platform": "platform",
        "mark_provider": "provider",
        "mark_unknown": "unknown",
    }
    with atomic_transaction(conn):
        if action not in role_mark_map:
            _ensure_company_exists(conn, account_id, company_id)
        if action in role_mark_map:
            target_role = role_mark_map[action]
            conn.execute(
                """
                UPDATE contacts
                SET role = ?,
                    role_locked = 1,
                    role_source = 'manual',
                    role_reason = '',
                    role_classified_at = COALESCE(role_classified_at, ?),
                    role_version = role_version + 1
                WHERE account_id = ? AND contact_id = ? AND is_self = 0
                """,
                (target_role, now, account_id, candidate_contact_id),
            )
            handle_purged_contact_in_companies(conn, account_id, candidate_contact_id, now=now)
            from .company_links import detach_contact_from_company_on_non_merchant
            from .follow_up_rules import clear_presales_ai_todos

            detach_contact_from_company_on_non_merchant(
                conn,
                account_id,
                candidate_contact_id,
                excluding_non_merchant_ids={candidate_contact_id},
                now=now,
            )
            clear_presales_ai_todos(conn, account_id, candidate_contact_id)
            still_exists = conn.execute(
                "SELECT 1 FROM companies WHERE account_id = ? AND company_id = ?",
                (account_id, company_id),
            ).fetchone()
            if still_exists is None:
                return {"company_deleted": True, "company_id": company_id}
            conn.execute(
                """
                INSERT INTO company_merge_suggestions (
                    account_id, company_id, candidate_contact_id, shared_conversation_id, status, created_at
                ) VALUES (?, ?, ?, '', 'dismissed', ?)
                ON CONFLICT(account_id, company_id, candidate_contact_id) DO UPDATE SET status = 'dismissed'
                """,
                (account_id, company_id, candidate_contact_id, now),
            )
            return get_company_detail(conn, account_id, company_id)

        target_status = "accepted" if action == "accept" else "dismissed"
        conn.execute(
            """
            INSERT INTO company_merge_suggestions (
                account_id, company_id, candidate_contact_id, shared_conversation_id, status, created_at
            ) VALUES (?, ?, ?, '', ?, ?)
            ON CONFLICT(account_id, company_id, candidate_contact_id) DO UPDATE SET status = excluded.status
            """,
            (account_id, company_id, candidate_contact_id, target_status, now),
        )
        if action == "accept":
            return bind_company_contact(conn, account_id, company_id, candidate_contact_id)
        if action == "split":
            conn.execute(
                """
                UPDATE contacts
                SET role = 'merchant',
                    role_locked = 1,
                    role_source = 'manual',
                    role_reason = '',
                    role_classified_at = COALESCE(role_classified_at, ?),
                    role_version = role_version + 1
                WHERE account_id = ? AND contact_id = ? AND is_self = 0 AND identity_state = 'active'
                """,
                (now, account_id, candidate_contact_id),
            )
            split_coid = ensure_seed_company_for_contact(
                conn, account_id, candidate_contact_id, require_messages=False
            )
            if split_coid:
                has_open = conn.execute(
                    "SELECT 1 FROM company_todos WHERE account_id = ? AND company_id = ? AND status = 'open' LIMIT 1",
                    (account_id, split_coid),
                ).fetchone()
                if has_open is None:
                    upsert_single_ai_todo(
                        conn,
                        account_id,
                        split_coid,
                        title="破冰了解欧区头程备货计划与常走渠道",
                        kind="icebreak",
                        reason="同群拆分独立建档，待首轮破冰触达",
                        due_date=beijing_today().isoformat(),
                        contact_id=candidate_contact_id,
                    )
            return get_company_detail(conn, account_id, company_id)
    return get_company_detail(conn, account_id, company_id)


def dismiss_all_merge_suggestions(
    conn: sqlite3.Connection,
    account_id: str,
    company_id: str,
) -> dict[str, Any]:
    now = _utc_now()
    with atomic_transaction(conn):
        cur_detail = get_company_detail(conn, account_id, company_id)
        for sug in cur_detail.get("merge_suggestions", []):
            cand_cid = str(sug.get("contact_id") or "").strip()
            if not cand_cid:
                continue
            conn.execute(
                """
                INSERT INTO company_merge_suggestions (
                    account_id, company_id, candidate_contact_id, shared_conversation_id, status, created_at
                ) VALUES (?, ?, ?, '', 'dismissed', ?)
                ON CONFLICT(account_id, company_id, candidate_contact_id) DO UPDATE SET status = 'dismissed'
                """,
                (account_id, company_id, cand_cid, now),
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
    blocker_type: str | None = None,
    blocker_note: str | None = None,
    followup_mode: str | None = None,
    unlock_blocker: bool = False,
    owner_user_id: Any = UNSET,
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
                    if "followup_mode" in set(co.keys()) and followup_mode is None:
                        sets.extend(["followup_mode = 'dormant'", "next_review_at = NULL", "pending_agent_trigger = ''"])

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
        co_keys_all = set(co.keys())
        try:
            merged_locks: dict[str, bool] = json.loads(co["cargo_locks_json"] or "{}") if "cargo_locks_json" in co_keys_all else {}
        except Exception:
            merged_locks = {}
        locks_dirty = False

        if any(v is not None for v in cargo_updates.values()):
            prev_effective = get_company_summary(conn, account_id, company_id).get("cargo_profile", {})
            for k, raw_v in cargo_updates.items():
                if raw_v is None or k not in co_keys_all:
                    continue
                cleaned_v = clean_cargo_value(raw_v, 80)
                prev_val = str(prev_effective.get(k) or "").strip()
                sets.append(f"{k} = ?")
                vals.append(cleaned_v)
                if cleaned_v != prev_val or merged_locks.get(k):
                    merged_locks[k] = True
            locks_dirty = True

        if followup_mode is not None and "followup_mode" in co_keys_all:
            if followup_mode not in VALID_FOLLOWUP_MODES:
                raise ValueError("invalid_followup_mode")
            sets.append("followup_mode = ?")
            vals.append(followup_mode)
            if followup_mode in ("price_card_pool", "dormant"):
                sets.extend(["next_review_at = NULL", "pending_agent_trigger = ''"])

        if (blocker_type is not None or blocker_note is not None or unlock_blocker) and "blocker_type" in co_keys_all:
            if blocker_type is not None:
                bt = blocker_type.strip()
                if bt not in VALID_BLOCKER_TYPES:
                    raise ValueError("invalid_blocker_type")
                sets.append("blocker_type = ?")
                vals.append(bt)
            if blocker_note is not None:
                bn = clean_blocker_note(blocker_note, 160)
                sets.append("blocker_note = ?")
                vals.append(bn)
            if unlock_blocker:
                merged_locks.pop("blocker", None)
            else:
                merged_locks["blocker"] = True
            locks_dirty = True

        if locks_dirty and "cargo_locks_json" in co_keys_all:
            sets.append("cargo_locks_json = ?")
            vals.append(json.dumps(merged_locks, ensure_ascii=False))

        if owner_user_id is not UNSET and "owner_user_id" in co_keys_all:
            clean_owner = (str(owner_user_id).strip() or None) if owner_user_id is not None else None
            if clean_owner is not None:
                u_chk = conn.execute("SELECT display_name FROM cloud_users WHERE user_id = ? AND active = 1", (clean_owner,)).fetchone()
                if u_chk is None:
                    raise ValueError("owner_user_not_found")
                target_disp = str(u_chk["display_name"])
            else:
                target_disp = "待指派公海"
            sets.append("owner_user_id = ?")
            vals.append(clean_owner)
            conn.execute(
                "INSERT INTO company_logs (account_id, company_id, action_type, note, created_at) VALUES (?, ?, 'handover', ?, ?)",
                (account_id, company_id, f"指派负责人 → {target_disp}", now),
            )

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
        if "memory_doc_json" in co_keys_all:
            from .memory_ledger import sync_manual_company_edits_to_memory_doc

            sync_manual_company_edits_to_memory_doc(conn, account_id, company_id)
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
        co_sh = _ensure_company_exists(conn, account_id, company_id)
        has_region_cs = "region" in {r[1] for r in conn.execute("PRAGMA table_info(company_shops)").fetchall()}
        sh_region = str(co_sh["region"] or "eu") if "region" in set(co_sh.keys()) else "eu"
        if has_region_cs:
            owner = conn.execute(
                "SELECT company_id FROM company_shops WHERE account_id = ? AND region = ? AND shop_id = ?",
                (account_id, sh_region, sid),
            ).fetchone()
        else:
            owner = conn.execute(
                "SELECT company_id FROM company_shops WHERE account_id = ? AND shop_id = ?",
                (account_id, sid),
            ).fetchone()
        if owner is not None and str(owner["company_id"]) != company_id:
            raise ValueError("shop_already_bound_to_other_company")
        if has_region_cs:
            conn.execute(
                """
                INSERT INTO company_shops (account_id, region, shop_id, company_id, shop_name, merchant_entity_id, route_note, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(account_id, region, shop_id) DO UPDATE SET
                    company_id = excluded.company_id,
                    shop_name = excluded.shop_name,
                    merchant_entity_id = excluded.merchant_entity_id,
                    route_note = excluded.route_note
                """,
                (account_id, sh_region, sid, company_id, shop_name.strip(), merchant_entity_id.strip(), route_note.strip(), now),
            )
        else:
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
    if has_region_cs:
        row = conn.execute(
            "SELECT * FROM company_shops WHERE account_id = ? AND region = ? AND shop_id = ?",
            (account_id, sh_region, sid),
        ).fetchone()
    else:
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
    provider_name: str | None = None,
    channel: str | None = None,
    cargo_summary: str | None = None,
    target_warehouse: str | None = None,
    quote_note: str | None = None,
    evidence_msg_ids: list[str] | None = None,
    source: str = "manual",
    dedupe_key: str | None = None,
) -> dict[str, Any]:
    if source != "manual" and channel is not None:
        channel = normalize_shipment_channel(channel)
    if source != "manual" and cargo_summary is not None:
        cargo_summary = clean_shipment_cargo_summary(
            cargo_summary,
            from_raw_order_msg=bool((order_no or "").strip() and shipment_cargo_has_order_noise(cargo_summary)),
        )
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
            ex_keys = set(existing.keys())
            fields: dict[str, Any] = {
                "shop_id": existing["shop_id"],
                "event_date": existing["event_date"],
                "status": existing["status"],
                "order_no": existing["order_no"],
                "provider_name": existing["provider_name"] if "provider_name" in ex_keys else "",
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
                "provider_name": provider_name,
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
                    prev_k_val = existing[k] if k in ex_keys else ""
                    if cleaned_v != prev_k_val:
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
                    shop_id = ?, event_date = ?, status = ?, order_no = ?, provider_name = ?, channel = ?,
                    cargo_summary = ?, target_warehouse = ?, quote_note = ?,
                    evidence_msg_ids = ?, field_locks_json = ?, updated_at = ?
                WHERE shipment_id = ?
                """,
                (
                    fields["shop_id"],
                    fields["event_date"],
                    fields["status"],
                    fields["order_no"],
                    fields["provider_name"],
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
            final_provider = (provider_name or "").strip()[:48]
            locks = (
                {k: True for k, v in {
                    "shop_id": shop_id,
                    "event_date": event_date,
                    "status": final_status,
                    "order_no": final_order,
                    "provider_name": final_provider,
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
                    status, order_no, provider_name, channel, cargo_summary, target_warehouse,
                    quote_note, evidence_msg_ids, source, dedupe_key, field_locks_json,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    final_id,
                    account_id,
                    company_id,
                    (shop_id or "").strip(),
                    final_date,
                    final_status,
                    final_order,
                    final_provider,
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

        from .memory_ledger import sync_shipments_into_memory_ledger
        sync_shipments_into_memory_ledger(conn, account_id, company_id, persist=True)

    row = conn.execute("SELECT * FROM company_shipments WHERE shipment_id = ?", (final_id,)).fetchone()
    return _serialize_shipment(conn, account_id, row)


def delete_company_shipment(conn: sqlite3.Connection, account_id: str, company_id: str, shipment_id: str) -> None:
    from .memory_ledger import sync_shipments_into_memory_ledger

    with atomic_transaction(conn):
        _ensure_company_exists(conn, account_id, company_id)
        conn.execute(
            "DELETE FROM company_shipments WHERE account_id = ? AND company_id = ? AND shipment_id = ?",
            (account_id, company_id, shipment_id),
        )
        sync_shipments_into_memory_ledger(conn, account_id, company_id, persist=True)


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


def upsert_single_ai_todo(
    conn: sqlite3.Connection,
    account_id: str,
    company_id: str,
    *,
    title: str,
    kind: str = "follow_quote",
    reason: str = "",
    due_date: str | None = None,
    contact_id: str | None = None,
    evidence_msg_id: str | None = None,
    inbound_merchant_msg: bool = False,
) -> dict[str, Any]:
    """Enforce at-most-1 open source='ai' todo per company while respecting due_snoozed_by_user."""
    cleaned_title = (title or "").strip()[:240]
    if not cleaned_title:
        raise ValueError("todo_title_required")
    norm_kind = kind if kind in VALID_TODO_KINDS and kind != "manual" else "follow_quote"
    today_iso = beijing_today().isoformat()
    clean_due = (due_date or "").strip() or today_iso
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", clean_due):
        clean_due = today_iso
    now = _utc_now()
    clean_dk = f"ai:{norm_kind}"

    with atomic_transaction(conn):
        co = _ensure_company_exists(conn, account_id, company_id)
        eff_contact_id = contact_id or co["primary_contact_id"]
        open_ai_rows = conn.execute(
            """
            SELECT * FROM company_todos
            WHERE account_id = ? AND company_id = ? AND status = 'open' AND source = 'ai'
            ORDER BY CASE WHEN due_snoozed_by_user = 1 THEN 0 ELSE 1 END, updated_at DESC
            """,
            (account_id, company_id),
        ).fetchall()

        if open_ai_rows:
            keep = open_ai_rows[0]
            for extra in open_ai_rows[1:]:
                conn.execute("DELETE FROM company_todos WHERE todo_id = ?", (extra["todo_id"],))

            keep_keys = set(keep.keys())
            is_snoozed = bool(keep["due_snoozed_by_user"]) if "due_snoozed_by_user" in keep_keys else False
            keep_due = str(keep["due_date"] or "")
            if is_snoozed and keep_due > today_iso and not inbound_merchant_msg:
                final_due = keep_due
                final_snoozed = 1
            else:
                final_due = clean_due
                final_snoozed = 0

            conn.execute(
                """
                UPDATE company_todos SET
                    kind = ?,
                    title = ?,
                    reason = ?,
                    due_date = ?,
                    due_snoozed_by_user = ?,
                    contact_id = COALESCE(?, contact_id),
                    evidence_msg_id = COALESCE(?, evidence_msg_id),
                    dedupe_key = ?,
                    updated_at = ?
                WHERE todo_id = ?
                """,
                (
                    norm_kind,
                    cleaned_title,
                    (reason or "").strip() or keep["reason"],
                    final_due,
                    final_snoozed,
                    eff_contact_id,
                    evidence_msg_id,
                    clean_dk,
                    now,
                    keep["todo_id"],
                ),
            )
            todo_id = str(keep["todo_id"])
        else:
            todo_id = f"ctd_{uuid.uuid4().hex[:12]}"
            conn.execute(
                """
                INSERT INTO company_todos (
                    todo_id, account_id, company_id, contact_id, kind,
                    title, reason, due_date, due_snoozed_by_user, status, source,
                    evidence_msg_id, completion_note, dedupe_key, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 'open', 'ai', ?, '', ?, ?, ?)
                """,
                (
                    todo_id,
                    account_id,
                    company_id,
                    eff_contact_id,
                    norm_kind,
                    cleaned_title,
                    (reason or "").strip(),
                    clean_due,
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
    park_price_card: bool = False,
) -> dict[str, Any]:
    now = _utc_now()
    today_iso = beijing_today().isoformat()
    if park_price_card and status is None:
        status = "done"

    with atomic_transaction(conn):
        row = conn.execute(
            "SELECT * FROM company_todos WHERE account_id = ? AND todo_id = ?",
            (account_id, todo_id),
        ).fetchone()
        if row is None:
            raise KeyError("todo_not_found")
        row_keys = set(row.keys())
        co = _ensure_company_exists(conn, account_id, row["company_id"])
        co_keys = set(co.keys())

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
            if "due_snoozed_by_user" in row_keys:
                sets.append("due_snoozed_by_user = ?")
                vals.append(1 if (clean_d and clean_d > today_iso) else 0)

        eff_note = completion_note.strip() if completion_note is not None else ""
        if park_price_card and not eff_note:
            eff_note = "转待下次价卡更新推进"
        if completion_note is not None or park_price_card:
            sets.append("completion_note = ?")
            vals.append(eff_note)

        if status is not None:
            if status not in VALID_TODO_STATUSES:
                raise ValueError("invalid_todo_status")
            sets.append("status = ?")
            vals.append(status)
            if status == "done":
                sets.append("completed_at = ?")
                vals.append(now)
                log_note = f"完成待办「{row['title']}」" + (f"：{eff_note}" if eff_note else "")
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

        if status in ("done", "dismissed") and "memory_doc_json" in co_keys:
            from .memory_ledger import record_todo_operator_gate

            record_todo_operator_gate(conn, account_id, str(row["company_id"]), row, action=status)

        # Lifecycle state transitions on company when todo is parked, dismissed, or completed
        if "followup_mode" in co_keys and status in ("done", "dismissed"):
            rem_open = conn.execute(
                "SELECT COUNT(*) FROM company_todos WHERE account_id = ? AND company_id = ? AND status = 'open'",
                (account_id, row["company_id"]),
            ).fetchone()[0]
            if park_price_card:
                conn.execute(
                    "UPDATE companies SET followup_mode = 'price_card_pool', next_review_at = NULL, pending_agent_trigger = '', updated_at = ? WHERE account_id = ? AND company_id = ?",
                    (now, account_id, row["company_id"]),
                )
            elif status == "dismissed":
                if rem_open == 0:
                    next_mode = "dormant" if co["stage"] in ("已下单", "暂缓") else "price_card_pool"
                    conn.execute(
                        "UPDATE companies SET followup_mode = ?, next_review_at = NULL, pending_agent_trigger = '', updated_at = ? WHERE account_id = ? AND company_id = ?",
                        (next_mode, now, account_id, row["company_id"]),
                    )
            elif status == "done":
                has_user_note = bool((completion_note or "").strip())
                if has_user_note:
                    conn.execute(
                        "UPDATE companies SET pending_agent_trigger = 'operator_note', last_operator_event_at = ?, updated_at = ? WHERE account_id = ? AND company_id = ?",
                        (now, now, account_id, row["company_id"]),
                    )
                elif row["kind"] in ("campaign", "icebreak"):
                    if rem_open == 0:
                        next_mode = "dormant" if co["stage"] in ("已下单", "暂缓") else "price_card_pool"
                        conn.execute(
                            "UPDATE companies SET followup_mode = ?, next_review_at = NULL, pending_agent_trigger = '', updated_at = ? WHERE account_id = ? AND company_id = ?",
                            (next_mode, now, account_id, row["company_id"]),
                        )
                elif rem_open == 0 and co["stage"] != "暂缓":
                    conn.execute(
                        "UPDATE companies SET pending_agent_trigger = 'operator_done', last_operator_event_at = ?, updated_at = ? WHERE account_id = ? AND company_id = ?",
                        (now, now, account_id, row["company_id"]),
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
        co = _ensure_company_exists(conn, account_id, company_id)
        cur = conn.execute(
            """
            INSERT INTO company_logs (account_id, company_id, action_type, note, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (account_id, company_id, action_type if action_type in {"check_in", "note"} else "note", cleaned, now),
        )
        if "pending_agent_trigger" in set(co.keys()) and co["stage"] != "暂缓":
            conn.execute(
                "UPDATE companies SET pending_agent_trigger = 'operator_note', last_operator_event_at = ?, updated_at = ? WHERE account_id = ? AND company_id = ?",
                (now, now, account_id, company_id),
            )
        row = conn.execute("SELECT * FROM company_logs WHERE id = ?", (cur.lastrowid,)).fetchone()
    return dict(row)


_TODO_MERGE_KIND_PRIORITY: dict[str, int] = {
    "reply_inquiry": 0,
    "chase_provider": 1,
    "verify_intent": 2,
    "follow_quote": 3,
    "campaign": 4,
    "icebreak": 5,
    "manual": 6,
}


def _normalize_todo_topic(title: str | None) -> str:
    s = re.sub(r"[\s：:，,。·\-—_()（）【】\[\]「」]+", "", (title or "").strip()).lower()
    for prefix in ("回复客户消息", "回复客户", "跟进", "确认", "核实"):
        if s.startswith(prefix) and len(s) - len(prefix) >= 4:
            s = s[len(prefix) :]
    return s


def _reconcile_company_todos_on_merge(
    conn: sqlite3.Connection,
    account_id: str,
    company_id: str,
    *,
    now: str,
) -> None:
    """Reconcile multi-contact todos after merging companies or moving a contact:
    1) Auto-close any open AI todo whose topic/kind was already completed or dismissed on another contact;
    2) Consolidate multiple remaining open AI todos into the single highest-urgency AI todo (preserving context in reason);
    3) Deduplicate identical open manual todos.
    """
    all_todos = conn.execute(
        "SELECT * FROM company_todos WHERE account_id = ? AND company_id = ?",
        (account_id, company_id),
    ).fetchall()
    if not all_todos:
        return

    closed_todos = [r for r in all_todos if r["status"] in ("done", "dismissed")]
    open_ai = [r for r in all_todos if r["status"] == "open" and r["source"] == "ai"]
    open_manual = [r for r in all_todos if r["status"] == "open" and r["source"] == "manual"]

    closed_topics: list[tuple[str, str, str]] = []
    for cr in closed_todos:
        ctopic = _normalize_todo_topic(cr["title"])
        cts = str(cr["completed_at"] or cr["updated_at"] or "")
        closed_topics.append((ctopic, str(cr["kind"] or ""), cts))

    from .business_agent import _parse_iso_dt

    surviving_ai: list[sqlite3.Row] = []
    for td in open_ai:
        otopic = _normalize_todo_topic(td["title"])
        oactive_dt = max(
            [d for d in (_parse_iso_dt(str(td["updated_at"] or "")), _parse_iso_dt(str(td["created_at"] or ""))) if d is not None],
            default=None,
        )
        already_handled = False
        for ctopic, ckind, cts in closed_topics:
            cts_dt = _parse_iso_dt(cts)
            is_closed_newer = bool(cts_dt is not None and oactive_dt is not None and cts_dt > oactive_dt)
            topic_match = bool(
                otopic
                and ctopic
                and (
                    otopic == ctopic
                    or (len(otopic) >= 4 and otopic in ctopic)
                    or (len(ctopic) >= 4 and ctopic in otopic)
                )
            )
            newer_same_kind_done = bool(ckind and ckind == td["kind"] and is_closed_newer)
            if topic_match or newer_same_kind_done:
                already_handled = True
                break
        if already_handled:
            conn.execute(
                """
                UPDATE company_todos
                SET status = 'done',
                    completion_note = '合并公司档案自动归并（另一沟通人同事项已办结）',
                    completed_at = ?,
                    updated_at = ?
                WHERE todo_id = ?
                """,
                (now, now, td["todo_id"]),
            )
        else:
            surviving_ai.append(td)

    def _has_explicit_distinct_topics(rows_list: list[sqlite3.Row]) -> bool:
        if not rows_list or "topic_key" not in set(rows_list[0].keys()):
            return False
        tks = [str(r["topic_key"] or "").strip() for r in rows_list]
        if any(not tk or tk in ("icebreak", "campaign") for tk in tks):
            return False
        return len(set(tks)) == len(tks)

    if len(surviving_ai) > 1 and not _has_explicit_distinct_topics(surviving_ai):
        surviving_ai.sort(
            key=lambda r: (
                _TODO_MERGE_KIND_PRIORITY.get(str(r["kind"] or ""), 9),
                0 if ("due_snoozed_by_user" in r.keys() and r["due_snoozed_by_user"]) else 1,
                "" if not r["updated_at"] else "".join(chr(255 - ord(ch)) if ord(ch) < 128 else ch for ch in str(r["updated_at"])),
            )
        )
        winner = surviving_ai[0]
        extra_notes: list[str] = []
        if str(winner["reason"] or "").strip():
            extra_notes.append(str(winner["reason"]).strip())
        for sec in surviving_ai[1:]:
            sec_title = str(sec["title"] or "").strip()
            if sec_title and sec_title not in " ".join(extra_notes) and sec_title != winner["title"]:
                extra_notes.append(f"并入待办：{sec_title}")
            conn.execute(
                """
                UPDATE company_todos
                SET status = 'done',
                    completion_note = ?,
                    completed_at = ?,
                    updated_at = ?
                WHERE todo_id = ?
                """,
                (f"合并公司档案归并至主待办「{str(winner['title'])[:36]}」", now, now, sec["todo_id"]),
            )
        merged_reason = " ｜ ".join(extra_notes)[:220]
        conn.execute(
            "UPDATE company_todos SET reason = ?, dedupe_key = ?, updated_at = ? WHERE todo_id = ?",
            (merged_reason, f"ai:{winner['kind']}", now, winner["todo_id"]),
        )
    elif len(surviving_ai) == 1:
        only_ai = surviving_ai[0]
        expected_dk = f"ai:{only_ai['kind']}"
        if only_ai["dedupe_key"] != expected_dk:
            conn.execute(
                "UPDATE company_todos SET dedupe_key = ? WHERE todo_id = ?",
                (expected_dk, only_ai["todo_id"]),
            )

    seen_manual_topics: set[str] = set()
    for mtd in open_manual:
        mt = _normalize_todo_topic(mtd["title"])
        if mt and mt in seen_manual_topics:
            conn.execute(
                "UPDATE company_todos SET status = 'done', completion_note = '合并公司档案自动去重同名人工待办', completed_at = ?, updated_at = ? WHERE todo_id = ?",
                (now, now, mtd["todo_id"]),
            )
        elif mt:
            seen_manual_topics.add(mt)


def _move_todos_to_company_collision_safe(
    conn: sqlite3.Connection,
    account_id: str,
    *,
    target_company_id: str,
    source_company_id: str,
    contact_id_filter: str | None = None,
    default_contact_id: str | None = None,
) -> None:
    """Move `company_todos` across companies without ever tripping `uq_company_todos_dedupe`
    (`UNIQUE(account_id, company_id, dedupe_key) WHERE dedupe_key IS NOT NULL AND status = 'open'`),
    while stamping `contact_id` on untagged solo-company todos so later unbinding can restore ownership.
    """
    where_cid = " AND contact_id = ?" if contact_id_filter else ""
    cid_params = [contact_id_filter] if contact_id_filter else []
    if default_contact_id:
        conn.execute(
            f"UPDATE company_todos SET contact_id = COALESCE(contact_id, ?) WHERE account_id = ? AND company_id = ?{where_cid}",
            [default_contact_id, account_id, source_company_id, *cid_params],
        )
    conn.execute(
        f"UPDATE company_todos SET dedupe_key = NULL WHERE account_id = ? AND company_id = ? AND status = 'open'{where_cid}",
        [account_id, source_company_id, *cid_params],
    )
    td_cols_mv = {r[1] for r in conn.execute("PRAGMA table_info(company_todos)").fetchall()}
    if "topic_key" in td_cols_mv:
        conn.execute(
            f"""
            UPDATE company_todos
            SET topic_key = ''
            WHERE account_id = ? AND company_id = ? AND status = 'open' AND source = 'ai' AND topic_key != ''{where_cid}
              AND topic_key IN (
                  SELECT t2.topic_key FROM company_todos t2
                  WHERE t2.account_id = ? AND t2.company_id = ? AND t2.status = 'open' AND t2.source = 'ai' AND t2.topic_key != ''
              )
            """,
            [account_id, source_company_id, *cid_params, account_id, target_company_id],
        )
    conn.execute(
        f"UPDATE company_todos SET company_id = ? WHERE account_id = ? AND company_id = ?{where_cid}",
        [target_company_id, account_id, source_company_id, *cid_params],
    )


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
                        provider_name = COALESCE(NULLIF(provider_name, ''), ?),
                        channel = COALESCE(NULLIF(channel, ''), ?),
                        target_warehouse = COALESCE(NULLIF(target_warehouse, ''), ?),
                        quote_note = COALESCE(NULLIF(quote_note, ''), ?),
                        evidence_msg_ids = ?, updated_at = ?
                       WHERE shipment_id = ?""",
                    (merged_st, merged_ord, sh["shop_id"], sh["provider_name"] if "provider_name" in sh.keys() else "", sh["channel"], sh["target_warehouse"], sh["quote_note"], json.dumps(merged_ev, ensure_ascii=False), now, tgt_sh["shipment_id"]),
                )
                conn.execute("DELETE FROM company_shipments WHERE shipment_id = ?", (sh["shipment_id"],))
            else:
                conn.execute(
                    "UPDATE company_shipments SET company_id = ? WHERE shipment_id = ?",
                    (target_company_id, sh["shipment_id"]),
                )

        # 3. Move all todos to target company collision-safely, preserving source contact ownership, then reconcile
        src_sole_cid = source["primary_contact_id"]
        _move_todos_to_company_collision_safe(
            conn,
            account_id,
            target_company_id=target_company_id,
            source_company_id=source_company_id,
            default_contact_id=str(src_sole_cid) if src_sole_cid else None,
        )
        _reconcile_company_todos_on_merge(conn, account_id, target_company_id, now=now)

        # 4. Move logs (stamping source primary contact if untagged) & clean merge suggestions
        if src_sole_cid:
            conn.execute(
                "UPDATE company_logs SET contact_id = COALESCE(contact_id, ?) WHERE account_id = ? AND company_id = ?",
                (str(src_sole_cid), account_id, source_company_id),
            )
        conn.execute(
            "UPDATE company_logs SET company_id = ? WHERE account_id = ? AND company_id = ?",
            (target_company_id, account_id, source_company_id),
        )
        conn.execute(
            "DELETE FROM company_merge_suggestions WHERE account_id = ? AND company_id = ?",
            (account_id, source_company_id),
        )
        conn.execute(
            """
            DELETE FROM company_merge_suggestions
            WHERE account_id = ? AND company_id = ?
              AND candidate_contact_id IN (
                  SELECT contact_id FROM company_contacts WHERE account_id = ? AND company_id = ?
              )
            """,
            (account_id, target_company_id, account_id, target_company_id),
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
            if "blocker_type" in t_keys and "blocker_type" in set(source.keys()):
                tb_t = str(target["blocker_type"] or "")
                tb_n = clean_blocker_note(target["blocker_note"], 160)
                sb_t = str(source["blocker_type"] or "")
                sb_n = clean_blocker_note(source["blocker_note"], 160)
                if not (tb_t or tb_n) and (sb_t or sb_n):
                    extra_cargo_sets.extend(["blocker_type = ?", "blocker_note = ?"])
                    extra_cargo_vals.extend([sb_t, sb_n])
                    if s_locks.get("blocker"):
                        t_locks["blocker"] = True
            if "pending_agent_trigger" in t_keys and merged_stage != "暂缓":
                extra_cargo_sets.extend(["pending_agent_trigger = 'company_merge'", "last_operator_event_at = ?"])
                extra_cargo_vals.append(now)
            if "last_message_at" in t_keys and "last_message_at" in set(source.keys()):
                from .business_agent import _max_utc_ts
                merged_last_msg = _max_utc_ts(str(target["last_message_at"] or ""), str(source["last_message_at"] or "")) or None
                extra_cargo_sets.append("last_message_at = ?")
                extra_cargo_vals.append(merged_last_msg)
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
        if "memory_doc_json" in t_keys:
            from .memory_ledger import load_company_memory_doc, merge_memory_docs, save_company_memory_doc

            t_doc = load_company_memory_doc(conn, account_id, target_company_id, auto_bootstrap=True)
            s_doc = load_company_memory_doc(conn, account_id, source_company_id, auto_bootstrap=True)
            bound_after = {
                str(r["contact_id"])
                for r in conn.execute(
                    "SELECT contact_id FROM company_contacts WHERE account_id = ? AND company_id = ?",
                    (account_id, target_company_id),
                ).fetchall()
            }
            merged_doc = merge_memory_docs(t_doc, s_doc, bound_contact_ids=bound_after or None)
            # Enforce locked cargo overrides on merged_doc
            t_locks_cur = json.loads(
                conn.execute(
                    "SELECT COALESCE(cargo_locks_json, '{}') FROM companies WHERE account_id = ? AND company_id = ?",
                    (account_id, target_company_id),
                ).fetchone()[0]
                or "{}"
            )
            t_cur_row = conn.execute(
                "SELECT * FROM companies WHERE account_id = ? AND company_id = ?",
                (account_id, target_company_id),
            ).fetchone()
            for lk_col in ("target_markets", "preferred_channels", "cargo_category", "typical_volume"):
                if t_locks_cur.get(lk_col) and t_cur_row is not None:
                    setattr(merged_doc.profile, lk_col, str(t_cur_row[lk_col] or ""))
            save_company_memory_doc(conn, account_id, target_company_id, merged_doc)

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
        co_cols = {r[1] for r in conn.execute("PRAGMA table_info(companies)").fetchall()}
        has_reg_meta = "region" in co_cols and "lead_source" in co_cols
        has_cloud_meta = (
            conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='cloud_meta'").fetchone()
            is not None
        )
        ph = ",".join("?" for _ in target_ids)
        if has_reg_meta:
            co_rows = conn.execute(
                f"SELECT company_id, COALESCE(region, 'eu') AS region, COALESCE(lead_source, 'native') AS lead_source FROM companies WHERE account_id = ? AND company_id IN ({ph})",
                [account_id, *target_ids],
            ).fetchall()
        else:
            co_rows = conn.execute(
                f"SELECT company_id, 'eu' AS region, 'native' AS lead_source FROM companies WHERE account_id = ? AND company_id IN ({ph})",
                [account_id, *target_ids],
            ).fetchall()
        existing_ids = [str(r["company_id"]) for r in co_rows]
        if not existing_ids:
            return {"deleted_count": 0, "deleted_company_ids": []}
        co_meta_by_id = {str(r["company_id"]): (str(r["region"] or "eu"), str(r["lead_source"] or "native")) for r in co_rows}

        eph = ",".join("?" for _ in existing_ids)
        cc_rows = conn.execute(
            f"SELECT company_id, contact_id FROM company_contacts WHERE account_id = ? AND company_id IN ({eph})",
            [account_id, *existing_ids],
        ).fetchall()
        affected_cids = list(dict.fromkeys(str(r["contact_id"]) for r in cc_rows if r["contact_id"]))

        # Delete companies (cascades company_contacts, shops, shipments, todos, logs, merge_suggestions)
        conn.execute(
            f"DELETE FROM companies WHERE account_id = ? AND company_id IN ({eph})",
            [account_id, *existing_ids],
        )

        # Contacts still bound to another active company (e.g. EU archive when deleting a US cross-region duplicate)
        # MUST preserve their `merchant` role and record a per-region cross-region suppression tombstone instead!
        still_bound_cids: set[str] = set()
        if affected_cids:
            cph_all = ",".join("?" for _ in affected_cids)
            still_bound_cids = {
                str(r[0])
                for r in conn.execute(
                    f"SELECT DISTINCT contact_id FROM company_contacts WHERE account_id = ? AND contact_id IN ({cph_all})",
                    [account_id, *affected_cids],
                ).fetchall()
                if r[0]
            }

        if has_cloud_meta:
            for r in cc_rows:
                cid = str(r["contact_id"] or "")
                coid = str(r["company_id"] or "")
                if not cid or coid not in co_meta_by_id:
                    continue
                co_reg, co_src = co_meta_by_id[coid]
                if co_src == "cross_region" or cid in still_bound_cids or mark_contacts_role == "keep":
                    conn.execute(
                        "INSERT OR REPLACE INTO cloud_meta (meta_key, int_value, text_value) VALUES (?, 1, ?)",
                        (f"suppress_cross_region:{co_reg}:{cid}", now),
                    )

        orphan_cids = [cid for cid in affected_cids if cid not in still_bound_cids]
        # Lock demoted contacts ONLY when they have zero remaining active companies in any region
        if valid_role and orphan_cids:
            cph = ",".join("?" for _ in orphan_cids)
            conn.execute(
                f"""
                UPDATE contacts
                SET role = ?, role_locked = 1, role_source = 'manual', role_version = role_version + 1
                WHERE account_id = ? AND contact_id IN ({cph}) AND is_self = 0
                """,
                [valid_role, account_id, *orphan_cids],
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
        "provider_name": (row["provider_name"] if "provider_name" in row.keys() else "") or "",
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
        "topic_key": str(row["topic_key"] or "") if "topic_key" in set(row.keys()) else "",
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
        "due_snoozed_by_user": bool(row["due_snoozed_by_user"]) if "due_snoozed_by_user" in set(row.keys()) else False,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "completed_at": row["completed_at"],
    }



def _load_cloud_user_names(conn: sqlite3.Connection) -> dict[str, str]:
    try:
        rows = conn.execute("SELECT user_id, display_name FROM cloud_users").fetchall()
        return {str(r["user_id"]): str(r["display_name"] or r["user_id"]) for r in rows if r["user_id"]}
    except sqlite3.OperationalError:
        return {}


def batch_assign_companies(
    conn: sqlite3.Connection,
    account_id: str,
    company_ids: list[str],
    *,
    owner_user_id: str | None,
    actor_name: str = "管理员",
) -> dict[str, Any]:
    coids = [c.strip() for c in dict.fromkeys(company_ids or []) if c and c.strip()]
    if not coids:
        return {"assigned_count": 0, "owner_user_id": owner_user_id, "owner_display_name": ""}
    clean_owner = (owner_user_id or "").strip() or None
    target_name = "待指派公海"
    if clean_owner is not None:
        urow = conn.execute(
            "SELECT display_name FROM cloud_users WHERE user_id = ? AND active = 1",
            (clean_owner,),
        ).fetchone()
        if urow is None:
            raise ValueError("owner_user_not_found")
        target_name = str(urow["display_name"])
    now = _utc_now()
    ph = ",".join("?" for _ in coids)
    with atomic_transaction(conn):
        existing_ids = [
            str(r["company_id"])
            for r in conn.execute(
                f"SELECT company_id FROM companies WHERE account_id = ? AND company_id IN ({ph})",
                [account_id, *coids],
            ).fetchall()
        ]
        if existing_ids:
            eph = ",".join("?" for _ in existing_ids)
            conn.execute(
                f"UPDATE companies SET owner_user_id = ?, updated_at = ? WHERE account_id = ? AND company_id IN ({eph})",
                [clean_owner, now, account_id, *existing_ids],
            )
            note = f"客户负责人指派 → {target_name}（操作人：{actor_name}）"
            conn.executemany(
                "INSERT INTO company_logs (account_id, company_id, action_type, note, created_at) VALUES (?, ?, 'handover', ?, ?)",
                [(account_id, cid, note, now) for cid in existing_ids],
            )
    return {
        "assigned_count": len(existing_ids),
        "owner_user_id": clean_owner,
        "owner_display_name": target_name,
    }


def update_company_memory_doc(
    conn: sqlite3.Connection,
    account_id: str,
    company_id: str,
    *,
    pickup_locations: list[str] | None = None,
    preferred_providers: list[dict[str, Any]] | None = None,
    cargo_traits: list[str] | None = None,
    operation_constraints: list[str] | None = None,
    contact_roles: list[dict[str, Any]] | None = None,
    quote_matrix: list[dict[str, Any]] | None = None,
    upsert_quotes: list[dict[str, Any]] | None = None,
    remove_route_keys: list[str] | None = None,
    recent_outcomes: list[dict[str, Any]] | None = None,
    ui_digest: str | None = None,
) -> dict[str, Any]:
    from .memory_ledger import (
        ContactRoleEntry,
        ProviderPreferenceEntry,
        QuoteMatrixEntry,
        RecentOutcomeEntry,
        compact_memory_doc,
        load_company_memory_doc,
        save_company_memory_doc,
    )

    now = _utc_now()
    with atomic_transaction(conn):
        co = _ensure_company_exists(conn, account_id, company_id)
        bound_cids = {
            str(r["contact_id"])
            for r in conn.execute(
                "SELECT contact_id FROM company_contacts WHERE account_id = ? AND company_id = ?",
                (account_id, company_id),
            ).fetchall()
        }
        doc = load_company_memory_doc(conn, account_id, company_id, auto_bootstrap=True)
        if pickup_locations is not None:
            doc.profile.pickup_locations = [str(x).strip()[:120] for x in pickup_locations if str(x).strip()]
        if preferred_providers is not None:
            doc.profile.preferred_providers = [ProviderPreferenceEntry.model_validate(x) for x in preferred_providers]
        if cargo_traits is not None:
            doc.profile.cargo_traits = [str(x).strip()[:48] for x in cargo_traits if str(x).strip()]
        if operation_constraints is not None:
            doc.profile.operation_constraints = [str(x).strip()[:64] for x in operation_constraints if str(x).strip()]
        if contact_roles is not None:
            doc.profile.contact_roles = [ContactRoleEntry.model_validate(x) for x in contact_roles]
        if quote_matrix is not None:
            doc.quote_matrix = [QuoteMatrixEntry.model_validate(x) for x in quote_matrix]
        if remove_route_keys:
            rm_set = {str(k).strip() for k in remove_route_keys if str(k).strip()}
            doc.quote_matrix = [q for q in doc.quote_matrix if q.route_key not in rm_set]
        if upsert_quotes:
            doc.quote_matrix.extend(QuoteMatrixEntry.model_validate(x) for x in upsert_quotes)
        if recent_outcomes is not None:
            doc.recent_outcomes = [RecentOutcomeEntry.model_validate(x) for x in recent_outcomes]
        if ui_digest is not None:
            doc.ui_digest = clean_rolling_memory_text(ui_digest, 220)
            conn.execute(
                "UPDATE companies SET rolling_memory = ?, updated_at = ? WHERE account_id = ? AND company_id = ?",
                (doc.ui_digest, now, account_id, company_id),
            )
        else:
            conn.execute(
                "UPDATE companies SET updated_at = ? WHERE account_id = ? AND company_id = ?",
                (now, account_id, company_id),
            )
        doc = compact_memory_doc(doc, bound_contact_ids=bound_cids or None)
        save_company_memory_doc(conn, account_id, company_id, doc)
    return {"company_id": company_id, "memory_doc": doc.model_dump()}


def get_company_summary(conn: sqlite3.Connection, account_id: str, company_id: str) -> dict[str, Any]:
    res = list_companies(conn, account_id, company_id_only=company_id)
    if not res["items"]:
        raise KeyError("company_not_found")
    return res["items"][0]


def _apply_region_and_owner_sql_filters(
    co_cols: set[str],
    where: list[str],
    params: list[Any],
    *,
    table_alias: str = "",
    region: str | None = None,
    allowed_regions: list[str] | None = None,
    owner_user_id: str | None = None,
) -> None:
    pfx = f"{table_alias}." if table_alias else ""
    if "region" in co_cols:
        reg_clean = (region or "").strip().lower()
        if reg_clean in ("eu", "us"):
            where.append(f"{pfx}region = ?")
            params.append(reg_clean)
        elif allowed_regions:
            valid_regs = [r for r in allowed_regions if r in ("eu", "us")]
            if valid_regs:
                rph = ",".join("?" for _ in valid_regs)
                where.append(f"{pfx}region IN ({rph})")
                params.extend(valid_regs)
    if "owner_user_id" in co_cols and owner_user_id is not None:
        own_clean = owner_user_id.strip()
        if own_clean == "unassigned":
            where.append(f"COALESCE({pfx}owner_user_id, '') = ''")
        elif own_clean and own_clean != "all":
            where.append(f"{pfx}owner_user_id = ?")
            params.append(own_clean)


def list_companies(
    conn: sqlite3.Connection,
    account_id: str,
    *,
    stage: str | None = None,
    q: str = "",
    company_id_only: str | None = None,
    region: str | None = None,
    allowed_regions: list[str] | None = None,
    owner_user_id: str | None = None,
) -> dict[str, Any]:
    funnel_counts = {s: 0 for s in ("新建联", "需求沟通", "报价促单", "已下单", "暂缓")}
    co_cols_schema = {r[1] for r in conn.execute("PRAGMA table_info(companies)").fetchall()}
    user_names = _load_cloud_user_names(conn)
    where = ["account_id = ?"]
    params: list[Any] = [account_id]
    if company_id_only:
        where.append("company_id = ?")
        params.append(company_id_only)
    else:
        _apply_region_and_owner_sql_filters(
            co_cols_schema,
            where,
            params,
            region=region,
            allowed_regions=allowed_regions,
            owner_user_id=owner_user_id,
        )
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

    def _strip_qty_prefix_for_habitual_cat(raw_cargo: str) -> str:
        s = clean_cargo_value(raw_cargo, 60)
        if not s:
            return ""
        s = re.sub(
            r"^(?:\d+(?:\.\d+)?\s*(?:箱|件|托|方|CBM|cbm|KG|kg|吨|票|柜|GP|HQ)[\s/·,+]*)+",
            "",
            s,
        ).strip(" ·,/+-")
        s = re.sub(
            r"(?:\s+\d+(?:\.\d+)?\s*(?:箱|件|托|方|CBM|cbm|KG|kg|吨))+$",
            "",
            s,
        ).strip(" ·,/+-")
        return s[:32]

    def _merge_ranked_tokens(freq_map: dict[str, int], base_str: str, *, max_items: int = 3) -> str:
        ranked = [k for k, _ in sorted(freq_map.items(), key=lambda kv: (-kv[1], kv[0])) if k]
        existing = [
            seg.strip()
            for seg in re.split(r"\s*[/｜|、,，]\s*", (base_str or "").strip())
            if seg.strip()
        ]
        merged: list[str] = []
        for cand in [*ranked, *existing]:
            if not cand:
                continue
            if not any(cand in m or m in cand for m in merged):
                merged.append(cand)
            if len(merged) >= max_items:
                break
        return " / ".join(merged)[:80]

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
            {
                "ordered": 0,
                "intent": 0,
                "total": 0,
                "latest_summary": "",
                "latest_detail": "",
                "latest_warehouse": "",
                "latest_channel": "",
                "latest_cargo": "",
                "latest_quote": "",
                "latest_event_date": "",
                "latest_status": "",
                "market_freq": {},
                "channel_freq": {},
                "category_freq": {},
                "order_nos": [],
            },
        )
        st["total"] += 1
        weight = 2 if r["status"] == "ordered" else 1
        if r["status"] == "ordered":
            st["ordered"] += 1
        elif r["status"] == "intent":
            st["intent"] += 1
        if r["status"] != "cancelled":
            wh_raw = str(r["target_warehouse"] or "").strip()
            if wh_raw:
                inferred_mkt = extract_structured_cargo_from_text("", ship_warehouse=wh_raw).get("target_markets") or wh_raw
                for mk_tok in [x.strip() for x in re.split(r"\s*[/、,，]\s*", inferred_mkt) if x.strip()]:
                    st["market_freq"][mk_tok] = st["market_freq"].get(mk_tok, 0) + weight
            ch_raw = str(r["channel"] or "").strip()
            if ch_raw:
                st["channel_freq"][ch_raw] = st["channel_freq"].get(ch_raw, 0) + weight
            cat_tok = _strip_qty_prefix_for_habitual_cat(str(r["cargo_summary"] or ""))
            if cat_tok:
                st["category_freq"][cat_tok] = st["category_freq"].get(cat_tok, 0) + weight
            if not st["latest_summary"] and (r["cargo_summary"] or r["channel"] or r["target_warehouse"] or r["quote_note"]):
                parts = [p for p in (r["channel"], r["target_warehouse"], r["cargo_summary"], r["quote_note"]) if p]
                st["latest_summary"] = f"{r['channel'] + ' · ' if r['channel'] else ''}{r['cargo_summary'] or r['target_warehouse']}"
                st["latest_detail"] = " · ".join(parts)
                st["latest_warehouse"] = wh_raw
                st["latest_channel"] = ch_raw
                st["latest_cargo"] = str(r["cargo_summary"] or "")
                st["latest_quote"] = str(r["quote_note"] or "")
                st["latest_event_date"] = str(r["event_date"] or "")
                st["latest_status"] = str(r["status"] or "")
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
        sh_stat = ship_stats_by_co.get(cid, {"ordered": 0, "intent": 0, "total": 0, "latest_summary": "", "latest_detail": "", "latest_warehouse": "", "latest_channel": "", "latest_cargo": "", "latest_quote": "", "latest_event_date": "", "latest_status": "", "market_freq": {}, "channel_freq": {}, "category_freq": {}, "order_nos": []})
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
        # Aggregate habitual ('常用') markets, channels, and categories from historical shipments so a single new inquiry never hides long-term core routes/goods
        if not cargo_locks.get("target_markets") and sh_stat.get("market_freq"):
            cargo_profile["target_markets"] = _merge_ranked_tokens(
                sh_stat["market_freq"], cargo_profile["target_markets"], max_items=3
            )
        if not cargo_locks.get("preferred_channels") and sh_stat.get("channel_freq"):
            cargo_profile["preferred_channels"] = _merge_ranked_tokens(
                sh_stat["channel_freq"], cargo_profile["preferred_channels"], max_items=3
            )
        is_hist_init = bool(co["history_initialized"]) if "history_initialized" in co_col_keys else False
        if not cargo_locks.get("cargo_category") and (not is_hist_init or not stored_profile["cargo_category"]) and sh_stat.get("category_freq") and (sh_stat["ordered"] > 0 or sh_stat["total"] >= 2):
            cargo_profile["cargo_category"] = _merge_ranked_tokens(
                sh_stat["category_freq"], cargo_profile["cargo_category"], max_items=2
            )

        latest_mkt_val = clean_cargo_value(sh_stat.get("latest_warehouse", ""), 48)
        latest_ch_val = clean_cargo_value(sh_stat.get("latest_channel", ""), 32)
        latest_cg_val = clean_cargo_value(sh_stat.get("latest_cargo", ""), 64)
        latest_qt_val = clean_cargo_value(
            sh_stat.get("latest_quote", "") or cargo_profile["latest_quote_summary"], 80
        )
        hab_goods_str = " · ".join(
            x for x in (cargo_profile["cargo_category"], cargo_profile["typical_volume"]) if x
        )
        has_any_latest = bool(latest_mkt_val or latest_ch_val or latest_cg_val or latest_qt_val)
        is_latest_distinct = bool(
            has_any_latest
            and (
                (latest_mkt_val and latest_mkt_val != cargo_profile["target_markets"])
                or (latest_ch_val and latest_ch_val != cargo_profile["preferred_channels"])
                or (latest_cg_val and latest_cg_val != hab_goods_str and latest_cg_val != cargo_profile["cargo_category"])
                or bool(latest_qt_val)
            )
        )
        latest_cargo_profile = {
            "event_date": str(sh_stat.get("latest_event_date") or ""),
            "status": str(sh_stat.get("latest_status") or ""),
            "target_market": latest_mkt_val,
            "channel": latest_ch_val,
            "cargo_summary": latest_cg_val,
            "quote_summary": latest_qt_val,
            "is_distinct_from_habitual": is_latest_distinct,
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

        blocker_type_val = str(co["blocker_type"] or "") if "blocker_type" in co_col_keys else ""
        blocker_note_val = clean_blocker_note(co["blocker_note"], 160) if "blocker_note" in co_col_keys else ""
        blocker_label_val = BLOCKER_TYPE_LABELS.get(blocker_type_val, "")
        blocker_locked_val = bool(cargo_locks.get("blocker"))
        followup_mode_val = str(co["followup_mode"] or "active") if "followup_mode" in co_col_keys else "active"
        next_review_val = co["next_review_at"] if "next_review_at" in co_col_keys else None
        silence_cnt_val = int(co["silence_chase_count"] or 0) if "silence_chase_count" in co_col_keys else 0

        search_blob = " ".join(
            [
                co["company_name"],
                co["ai_suggested_name"],
                mem_txt,
                co["manual_note"],
                blocker_label_val,
                blocker_note_val,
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
                "region": str(co["region"] or "eu") if "region" in co_col_keys else "eu",
                "owner_user_id": co["owner_user_id"] if "owner_user_id" in co_col_keys else None,
                "owner_display_name": user_names.get(str(co["owner_user_id"] or ""), "") if "owner_user_id" in co_col_keys else "",
                "lead_source": str(co["lead_source"] or "native") if "lead_source" in co_col_keys else "native",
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
                "latest_cargo_profile": latest_cargo_profile,
                "blocker_type": blocker_type_val,
                "blocker_label": blocker_label_val,
                "blocker_note": blocker_note_val,
                "blocker_locked": blocker_locked_val,
                "followup_mode": followup_mode_val,
                "next_review_at": next_review_val,
                "silence_chase_count": silence_cnt_val,
                "pending_agent_trigger": str(co["pending_agent_trigger"] or "") if "pending_agent_trigger" in co_col_keys else "",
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

    bound_cids = [str(ct["contact_id"]) for ct in contacts]
    bound_cids_set = set(bound_cids)
    purged_set = load_purged_contact_ids(conn, account_id)
    resolved_sug_cids = {
        str(r[0])
        for r in conn.execute(
            "SELECT candidate_contact_id FROM company_merge_suggestions WHERE account_id = ? AND company_id = ? AND status != 'pending'",
            (account_id, company_id),
        ).fetchall()
    }
    from .business_agent import _company_name_matches_group_title

    co_name_for_match = str(co_summary.get("company_name") or "").strip()
    has_cn_table = (
        conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='contact_names'").fetchone()
        is not None
    )

    def _is_non_merchant_by_rule(disp_val: str, copy_val: str, locked_flag: bool) -> bool:
        if is_bot_name(disp_val) or is_bot_name(copy_val):
            return True
        if not locked_flag:
            for nm_val in (disp_val, copy_val):
                dec = classify_by_rules(nm_val)
                if dec is not None and dec.role in ("platform", "provider"):
                    return True
        return False

    merge_suggestions = []
    seen_sug_cids: set[str] = set()
    for r in conn.execute(
        """
        SELECT ms.candidate_contact_id, ms.shared_conversation_id, ms.created_at,
               c.custom_remark, c.remark, c.nickname, c.role, COALESCE(c.role_locked, 0) AS role_locked,
               v.title AS group_title
        FROM company_merge_suggestions ms
        JOIN contacts c ON c.account_id = ms.account_id AND c.contact_id = ms.candidate_contact_id
        LEFT JOIN conversations v ON v.account_id = ms.account_id AND v.conversation_id = ms.shared_conversation_id
        WHERE ms.account_id = ? AND ms.company_id = ? AND ms.status = 'pending'
          AND c.is_self = 0 AND c.identity_state = 'active'
          AND c.role NOT IN ('platform', 'provider')
          AND NOT (c.role = 'unknown' AND COALESCE(c.role_locked, 0) = 1)
        ORDER BY ms.created_at DESC
        """,
        (account_id, company_id),
    ).fetchall():
        cand_cid = str(r["candidate_contact_id"])
        if cand_cid in bound_cids_set or cand_cid in purged_set:
            continue
        disp, copy_n = _contact_display_and_copy(dict(r, contact_id=cand_cid))
        if disp == cand_cid and has_cn_table:
            for ar in conn.execute(
                "SELECT trim(COALESCE(value, '')) FROM contact_names WHERE account_id = ? AND contact_id = ? AND trim(COALESCE(value, '')) != '' ORDER BY current DESC, CASE WHEN origin = 'group_member' THEN 0 ELSE 1 END, observed_at DESC",
                (account_id, cand_cid),
            ).fetchall():
                clean_alias = sanitize_display_name(str(ar[0]), cand_cid)
                if clean_alias:
                    disp = clean_alias
                    break
        if disp == cand_cid and cand_cid.lower().startswith("wxid_"):
            continue
        if _is_non_merchant_by_rule(disp, copy_n, bool(r["role_locked"])):
            continue
        seen_sug_cids.add(cand_cid)
        merge_suggestions.append(
            {
                "contact_id": cand_cid,
                "display_name": disp,
                "copy_name": copy_n,
                "role": str(r["role"] or "unknown"),
                "shared_group_title": r["group_title"] or "",
            }
        )

    # Dynamically recommend same-group non-platform, non-provider contacts:
    # - Small dedicated groups (<= 8 members): surface non-platform/non-provider/non-locked-unknown members directly.
    # - Medium/large buyer-pulled groups (9..30 members): ONLY surface members whose nickname/remark/group-card matches
    #   the company's name stem, preventing 8+ buyer/bystander banners from flooding the company workspace.
    if bound_cids:
        bph = ",".join("?" for _ in bound_cids)
        has_wm = (
            conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='conversation_watermarks'").fetchone()
            is not None
        )
        wm_join = (
            "LEFT JOIN conversation_watermarks wm ON wm.account_id = v.account_id AND wm.conversation_id = v.conversation_id"
            if has_wm
            else ""
        )
        wm_cond = (
            "AND COALESCE(wm.excluded, 0) = 0 AND COALESCE(wm.scene_type, '') NOT IN ('multi_merchant_group', 'provider_group', 'internal_group', 'noise')"
            if has_wm
            else ""
        )
        docking_grps = [
            (str(gr["conversation_id"]), str(gr["title"] or gr["conversation_id"]), int(gr["mem_cnt"] or 0))
            for gr in conn.execute(
                f"""
                SELECT v.conversation_id, v.title,
                       (SELECT COUNT(*) FROM members m_cnt WHERE m_cnt.account_id = v.account_id AND m_cnt.conversation_id = v.conversation_id) AS mem_cnt
                FROM conversations v
                {wm_join}
                WHERE v.account_id = ? AND v.kind = 'group' {wm_cond}
                  AND EXISTS (
                      SELECT 1 FROM members mb
                      WHERE mb.account_id = v.account_id AND mb.conversation_id = v.conversation_id AND mb.contact_id IN ({bph})
                  )
                """,
                [account_id, *bound_cids],
            ).fetchall()
            if 0 < int(gr["mem_cnt"] or 0) <= 30
        ]
        if docking_grps:
            d_ids = [g[0] for g in docking_grps]
            d_title_by_id = {g[0]: g[1] for g in docking_grps}
            d_cnt_by_id = {g[0]: g[2] for g in docking_grps}
            dph = ",".join("?" for _ in d_ids)
            for mr in conn.execute(
                f"""
                SELECT m.conversation_id, c.contact_id, c.custom_remark, c.remark, c.nickname, c.role,
                       COALESCE(c.role_locked, 0) AS role_locked
                FROM members m
                JOIN contacts c ON c.account_id = m.account_id AND c.contact_id = m.contact_id
                WHERE m.account_id = ? AND m.conversation_id IN ({dph})
                  AND c.is_self = 0 AND c.identity_state = 'active'
                  AND c.role NOT IN ('platform', 'provider')
                  AND NOT (c.role = 'unknown' AND COALESCE(c.role_locked, 0) = 1)
                ORDER BY CASE WHEN c.role = 'merchant' THEN 0 ELSE 1 END, c.contact_id ASC
                """,
                [account_id, *d_ids],
            ).fetchall():
                cand_cid = str(mr["contact_id"])
                if (
                    cand_cid in bound_cids_set
                    or cand_cid in seen_sug_cids
                    or cand_cid in resolved_sug_cids
                    or cand_cid in purged_set
                ):
                    continue
                disp, copy_n = _contact_display_and_copy(mr)
                if disp == cand_cid and has_cn_table:
                    for ar in conn.execute(
                        "SELECT trim(COALESCE(value, '')) FROM contact_names WHERE account_id = ? AND contact_id = ? AND trim(COALESCE(value, '')) != '' ORDER BY current DESC, CASE WHEN origin = 'group_member' THEN 0 ELSE 1 END, observed_at DESC",
                        (account_id, cand_cid),
                    ).fetchall():
                        clean_alias = sanitize_display_name(str(ar[0]), cand_cid)
                        if clean_alias:
                            disp = clean_alias
                            break
                if disp == cand_cid and cand_cid.lower().startswith("wxid_"):
                    continue
                if _is_non_merchant_by_rule(disp, copy_n, bool(mr["role_locked"])):
                    continue
                grp_id_str = str(mr["conversation_id"])
                grp_cnt = d_cnt_by_id.get(grp_id_str, 0)
                if grp_cnt > 8:
                    alias_vals: list[str] = [disp, copy_n]
                    if has_cn_table:
                        alias_vals.extend(
                            str(ar[0])
                            for ar in conn.execute(
                                "SELECT trim(COALESCE(value, '')) FROM contact_names WHERE account_id = ? AND contact_id = ? AND trim(COALESCE(value, '')) != ''",
                                (account_id, cand_cid),
                            ).fetchall()
                        )
                    if not _company_name_matches_group_title(co_name_for_match, " ".join(alias_vals)):
                        continue
                seen_sug_cids.add(cand_cid)
                merge_suggestions.append(
                    {
                        "contact_id": cand_cid,
                        "display_name": disp,
                        "copy_name": copy_n,
                        "role": str(mr["role"] or "unknown"),
                        "shared_group_title": d_title_by_id.get(grp_id_str, ""),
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

    from .memory_ledger import load_company_memory_doc

    memory_doc = load_company_memory_doc(
        conn, account_id, company_id, auto_bootstrap=True, persist_bootstrap=False
    ).model_dump()
    name_evidence = _load_message_snippet(conn, account_id, co_row["name_evidence_msg_id"])
    return {
        "company": {**co_summary, "name_evidence_snippet": name_evidence},
        "memory_doc": memory_doc,
        "contacts": contacts,
        "merge_suggestions": merge_suggestions,
        "shops": shops,
        "shipments": shipments,
        "todos": todos,
        "logs": logs,
    }


def list_todos_feed(
    conn: sqlite3.Connection,
    account_id: str,
    *,
    include_scheduled: bool = True,
    region: str | None = None,
    allowed_regions: list[str] | None = None,
    owner_user_id: str | None = None,
) -> dict[str, Any]:
    today_iso = beijing_today().isoformat()
    co_cols = {r[1] for r in conn.execute("PRAGMA table_info(companies)").fetchall()}
    user_names = _load_cloud_user_names(conn)
    has_v42 = "blocker_type" in co_cols
    has_v43 = "region" in co_cols and "owner_user_id" in co_cols
    extra_select = (
        ", co.blocker_type, co.blocker_note, co.followup_mode"
        if has_v42
        else ", '' AS blocker_type, '' AS blocker_note, 'active' AS followup_mode"
    )
    v43_select = (
        ", co.region AS co_region, co.owner_user_id AS co_owner_user_id, co.lead_source AS co_lead_source"
        if has_v43
        else ", 'eu' AS co_region, NULL AS co_owner_user_id, 'native' AS co_lead_source"
    )
    where = ["t.account_id = ?", "t.status = 'open'"]
    params: list[Any] = [account_id]
    _apply_region_and_owner_sql_filters(
        co_cols,
        where,
        params,
        table_alias="co",
        region=region,
        allowed_regions=allowed_regions,
        owner_user_id=owner_user_id,
    )
    rows = conn.execute(
        f"""
        SELECT t.*, co.company_name, co.stage, co.primary_contact_id{extra_select}{v43_select}
        FROM company_todos t
        JOIN companies co ON co.account_id = t.account_id AND co.company_id = t.company_id
        WHERE {' AND '.join(where)}
        """,
        params,
    ).fetchall()

    price_card_pool_count = (
        _count_unpushed_price_card_pool(
            conn,
            account_id,
            region=region,
            allowed_regions=allowed_regions,
            owner_user_id=owner_user_id,
        )
        if has_v42
        else 0
    )

    bucket_rank = {
        "immediate": 0,
        "planned": 1,
        "quoting": 2,
        "verify": 3,
    }
    stage_rank = {
        "报价促单": 0,
        "已下单": 1,
        "需求沟通": 2,
        "新建联": 3,
        "暂缓": 4,
    }
    kind_rank = {
        "reply_inquiry": 0,
        "chase_provider": 1,
        "verify_intent": 2,
        "follow_quote": 3,
        "manual": 4,
        "campaign": 5,
        "icebreak": 6,
    }

    scheduled_count = 0
    items: list[dict[str, Any]] = []
    for r in rows:
        due = r["due_date"]
        is_scheduled = bool(due and due > today_iso)
        if is_scheduled:
            scheduled_count += 1
            if not include_scheduled:
                continue

        serialized = _serialize_todo(conn, account_id, r)
        is_overdue = bool(due and due < today_iso)
        stage_val = str(r["stage"] or "新建联")
        kind_val = str(r["kind"] or "follow_quote")
        if kind_val in ("reply_inquiry", "chase_provider") and not is_scheduled:
            bucket = "immediate"
        elif kind_val == "campaign" or (kind_val == "icebreak" and stage_val == "新建联"):
            bucket = "planned"
        elif kind_val == "verify_intent" or stage_val == "已下单":
            bucket = "verify"
        else:
            bucket = "quoting"

        primary_name = ""
        primary_copy = ""
        eff_cid = r["primary_contact_id"] or r["contact_id"]
        if not eff_cid:
            fb_c = conn.execute(
                "SELECT contact_id FROM company_contacts WHERE account_id = ? AND company_id = ? ORDER BY created_at ASC LIMIT 1",
                (account_id, r["company_id"]),
            ).fetchone()
            if fb_c:
                eff_cid = fb_c["contact_id"]
        if eff_cid:
            pc = conn.execute(
                "SELECT * FROM contacts WHERE account_id = ? AND contact_id = ?",
                (account_id, eff_cid),
            ).fetchone()
            if pc:
                primary_name, primary_copy = _contact_display_and_copy(pc)

        bt = str(r["blocker_type"] or "")
        bn = clean_blocker_note(r["blocker_note"], 160)
        items.append(
            {
                **serialized,
                "company_name": r["company_name"],
                "company_stage": r["stage"],
                "region": str(r["co_region"] or "eu"),
                "owner_user_id": r["co_owner_user_id"],
                "owner_display_name": user_names.get(str(r["co_owner_user_id"] or ""), ""),
                "lead_source": str(r["co_lead_source"] or "native"),
                "primary_contact_name": primary_name,
                "primary_contact_copy": primary_copy,
                "blocker_type": bt,
                "blocker_label": BLOCKER_TYPE_LABELS.get(bt, ""),
                "blocker_note": bn,
                "followup_mode": str(r["followup_mode"] or "active"),
                "bucket": bucket,
                "is_overdue": is_overdue,
                "is_scheduled": is_scheduled,
                "_sort": (
                    1 if is_scheduled else 0,
                    bucket_rank.get(bucket, 9),
                    *(
                        (stage_rank.get(stage_val, 5), due or today_iso)
                        if bucket == "planned"
                        else (due or today_iso, stage_rank.get(stage_val, 5))
                    ),
                    kind_rank.get(kind_val, 9),
                ),
            }
        )

    items.sort(key=lambda x: x["_sort"])
    for it in items:
        it.pop("_sort", None)

    grouped_map: dict[str, list[dict[str, Any]]] = {}
    for it in items:
        grouped_map.setdefault(str(it["company_id"]), []).append(it)

    company_groups: list[dict[str, Any]] = []
    for co_id, co_todos in grouped_map.items():
        first = co_todos[0]
        company_groups.append(
            {
                "company_id": co_id,
                "company_name": first["company_name"],
                "company_stage": first["company_stage"],
                "region": first["region"],
                "owner_user_id": first["owner_user_id"],
                "owner_display_name": first["owner_display_name"],
                "lead_source": first["lead_source"],
                "primary_contact_id": first.get("contact_id"),
                "primary_contact_name": first["primary_contact_name"],
                "primary_contact_copy": first["primary_contact_copy"],
                "blocker_type": first["blocker_type"],
                "blocker_label": first["blocker_label"],
                "blocker_note": first["blocker_note"],
                "followup_mode": first["followup_mode"],
                "top_bucket": first["bucket"],
                "buckets": list(dict.fromkeys(t["bucket"] for t in co_todos)),
                "open_todo_count": len(co_todos),
                "has_overdue": any(t["is_overdue"] for t in co_todos),
                "all_scheduled": all(t["is_scheduled"] for t in co_todos),
                "todos": co_todos,
            }
        )

    return {
        "today": today_iso,
        "total": len(items),
        "company_group_count": len(company_groups),
        "scheduled_count": scheduled_count,
        "price_card_pool_count": price_card_pool_count,
        "counts": {
            "immediate": sum(1 for x in items if x["bucket"] == "immediate"),
            "quoting": sum(1 for x in items if x["bucket"] == "quoting"),
            "verify": sum(1 for x in items if x["bucket"] == "verify"),
            "planned": sum(1 for x in items if x["bucket"] == "planned"),
        },
        "company_groups": company_groups,
        "items": items,
    }


def load_contact_aliases_and_groups(
    conn: sqlite3.Connection,
    account_id: str,
) -> tuple[dict[str, list[tuple[str, str]]], dict[str, list[tuple[str, str]]]]:
    """Batch-load `(aliases_by_cid, groups_by_cid)`:
    - `aliases_by_cid[cid]`: list of `(origin, value)` from `contact_names` (in-group card aliases `group_member`
      and historical nicknames `session_sender`), allowing lookup even when a contact's current WeChat nickname
      is pure emoji/symbols or was recently renamed.
    - `groups_by_cid[cid]`: list of `(conversation_id, group_title)` across non-excluded group chats.
    """
    existing_tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    aliases_by_cid: dict[str, list[tuple[str, str]]] = {}
    if "contact_names" in existing_tables:
        for r in conn.execute(
            """
            SELECT contact_id, origin, trim(COALESCE(value, '')) AS val
            FROM contact_names
            WHERE account_id = ? AND trim(COALESCE(value, '')) != ''
            ORDER BY observed_at DESC
            """,
            (account_id,),
        ).fetchall():
            cid_s = str(r["contact_id"])
            val_s = sanitize_display_name(str(r["val"]), cid_s)
            orig_s = str(r["origin"] or "")
            if not val_s:
                continue
            cur_list = aliases_by_cid.setdefault(cid_s, [])
            if all(existing_v != val_s for _, existing_v in cur_list):
                cur_list.append((orig_s, val_s))

    groups_by_cid: dict[str, list[tuple[str, str]]] = {}
    has_wm = "conversation_watermarks" in existing_tables
    wm_join = (
        "LEFT JOIN conversation_watermarks wm ON wm.account_id = v.account_id AND wm.conversation_id = v.conversation_id"
        if has_wm
        else ""
    )
    wm_where = "AND COALESCE(wm.excluded, 0) = 0" if has_wm else ""
    for r in conn.execute(
        f"""
        SELECT m.contact_id, v.conversation_id, trim(COALESCE(v.title, '')) AS gtitle
        FROM members m
        JOIN conversations v ON v.account_id = m.account_id AND v.conversation_id = m.conversation_id
        {wm_join}
        WHERE m.account_id = ? AND v.kind = 'group' {wm_where}
        """,
        (account_id,),
    ).fetchall():
        cid_s = str(r["contact_id"])
        gid_s = str(r["conversation_id"])
        gt_s = str(r["gtitle"] or gid_s)
        cur_g = groups_by_cid.setdefault(cid_s, [])
        if all(existing_gid != gid_s for existing_gid, _ in cur_g):
            cur_g.append((gid_s, gt_s))

    return aliases_by_cid, groups_by_cid


def format_contact_alias_hint(
    aliases: list[tuple[str, str]],
    *,
    exclude_names: set[str],
) -> str:
    grp_cards: list[str] = []
    hist_names: list[str] = []
    for orig, val in aliases:
        if not val or val in exclude_names:
            continue
        if orig == "group_member":
            if val not in grp_cards:
                grp_cards.append(val)
        else:
            if val not in hist_names and val not in grp_cards:
                hist_names.append(val)
    bits: list[str] = []
    if grp_cards:
        bits.append(f"群名片: {' / '.join(grp_cards[:2])}")
    if hist_names:
        bits.append(f"曾用名: {' / '.join(hist_names[:2])}")
    return " · ".join(bits)


def list_contact_candidates(
    conn: sqlite3.Connection,
    account_id: str,
    company_id: str,
    *,
    q: str = "",
    limit: int = 25,
    scope: str = "candidates",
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
    aliases_by_cid, groups_by_cid = load_contact_aliases_and_groups(conn, account_id)
    company_group_titles: dict[str, str] = {}
    for b_cid in bound_here:
        for gid_s, gt_s in groups_by_cid.get(b_cid, []):
            company_group_titles.setdefault(gid_s, gt_s)

    is_shared_roster = scope == "shared_groups"
    eff_limit = max(limit, 60) if is_shared_roster else limit
    needle = q.strip().lower()
    scored: list[tuple[tuple[int, int, str], dict[str, Any]]] = []
    for r in conn.execute(
        """
        SELECT contact_id, custom_remark, remark, nickname, role, COALESCE(role_locked, 0) AS role_locked
        FROM contacts
        WHERE account_id = ? AND is_self = 0 AND identity_state = 'active'
        """,
        (account_id,),
    ).fetchall():
        cid = str(r["contact_id"])
        if cid in bound_here:
            continue
        disp, copy_n = _contact_display_and_copy(r)
        c_aliases = aliases_by_cid.get(cid, [])
        if disp == cid and c_aliases:
            disp = c_aliases[0][1]
        if is_bot_name(disp):
            continue
        c_groups = groups_by_cid.get(cid, [])
        shared_titles = [gt for gid, gt in c_groups if gid in company_group_titles and gt]
        if is_shared_roster and not shared_titles:
            continue
        shared_group_title = " / ".join(shared_titles[:2])
        alias_hint = format_contact_alias_hint(c_aliases, exclude_names={disp, copy_n, cid})

        search_haystack = " ".join(
            [
                disp,
                copy_n,
                cid,
                *(v for _, v in c_aliases),
                *(gt for _, gt in c_groups),
            ]
        ).lower()
        if needle and needle not in search_haystack:
            continue

        is_locked = bool(r["role_locked"])
        r_dec = None if is_locked else (classify_by_rules(disp) or classify_by_rules(copy_n))
        is_non_merch_rule = bool(r_dec is not None and r_dec.role in ("platform", "provider"))
        is_same_grp_rec = bool(
            shared_titles
            and not (disp == cid and cid.lower().startswith("wxid_"))
            and r["role"] not in ("platform", "provider")
            and not (r["role"] == "unknown" and is_locked)
            and not is_non_merch_rule
        )
        sort_key = (
            0 if is_same_grp_rec else 1,
            0 if r["role"] == "merchant" else (1 if r["role"] == "unknown" else 2),
            cid,
        )
        scored.append(
            (
                sort_key,
                {
                    "contact_id": cid,
                    "display_name": disp,
                    "copy_name": copy_n,
                    "role": r["role"],
                    "role_locked": is_locked,
                    "current_company_name": other_bindings.get(cid, ""),
                    "shared_group_title": shared_group_title if (is_same_grp_rec or is_shared_roster) else "",
                    "alias_hint": alias_hint,
                    "is_same_group_recommend": is_same_grp_rec,
                },
            )
        )
    scored.sort(key=lambda item: item[0])
    return [item[1] for item in scored[:eff_limit]]


def batch_update_company_todos(
    conn: sqlite3.Connection,
    account_id: str,
    todo_ids: list[str],
    *,
    action: Literal["dismiss", "done", "snooze", "park_price_card"],
    due_date: str | None = None,
) -> dict[str, Any]:
    ids = [t.strip() for t in dict.fromkeys(todo_ids or []) if t and t.strip()]
    if not ids:
        return {"updated_count": 0, "action": action}
    if action not in ("dismiss", "done", "snooze", "park_price_card"):
        raise ValueError("invalid_batch_todo_action")
    clean_due = (due_date or "").strip()
    if action == "snooze":
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", clean_due):
            raise ValueError("due_date_required")
    now = _utc_now()
    today_iso = beijing_today().isoformat()
    ph = ",".join("?" for _ in ids)
    co_cols = {r[1] for r in conn.execute("PRAGMA table_info(companies)").fetchall()}
    td_cols = {r[1] for r in conn.execute("PRAGMA table_info(company_todos)").fetchall()}
    has_v42 = "followup_mode" in co_cols

    with atomic_transaction(conn):
        affected_rows = conn.execute(
            f"SELECT todo_id, company_id, kind FROM company_todos WHERE account_id = ? AND status = 'open' AND todo_id IN ({ph})",
            [account_id, *ids],
        ).fetchall()
        affected_coids = list(dict.fromkeys(str(r["company_id"]) for r in affected_rows))

        if action == "dismiss":
            cur = conn.execute(
                f"UPDATE company_todos SET status = 'dismissed', updated_at = ? WHERE account_id = ? AND status = 'open' AND todo_id IN ({ph})",
                [now, account_id, *ids],
            )
            if has_v42 and affected_coids:
                for coid in affected_coids:
                    rem = conn.execute(
                        "SELECT COUNT(*) FROM company_todos WHERE account_id = ? AND company_id = ? AND status = 'open'",
                        (account_id, coid),
                    ).fetchone()[0]
                    if rem == 0:
                        conn.execute(
                            "UPDATE companies SET followup_mode = CASE WHEN stage IN ('已下单', '暂缓') THEN 'dormant' ELSE 'price_card_pool' END, next_review_at = NULL, pending_agent_trigger = '', updated_at = ? WHERE account_id = ? AND company_id = ?",
                            (now, account_id, coid),
                        )
        elif action in ("done", "park_price_card"):
            note_val = "转待下次价卡更新推进" if action == "park_price_card" else ""
            cur = conn.execute(
                f"UPDATE company_todos SET status = 'done', completion_note = CASE WHEN ? != '' THEN ? ELSE completion_note END, completed_at = ?, updated_at = ? WHERE account_id = ? AND status = 'open' AND todo_id IN ({ph})",
                [note_val, note_val, now, now, account_id, *ids],
            )
            if has_v42 and affected_coids:
                kinds_by_co: dict[str, set[str]] = {}
                for r in affected_rows:
                    kinds_by_co.setdefault(str(r["company_id"]), set()).add(str(r["kind"]))
                for coid in affected_coids:
                    if action == "park_price_card" or kinds_by_co.get(coid, set()) <= {"campaign", "icebreak"}:
                        conn.execute(
                            "UPDATE companies SET followup_mode = CASE WHEN stage IN ('已下单', '暂缓') THEN 'dormant' ELSE 'price_card_pool' END, next_review_at = NULL, pending_agent_trigger = '', updated_at = ? WHERE account_id = ? AND company_id = ?",
                            (now, account_id, coid),
                        )
                    else:
                        rem = conn.execute(
                            "SELECT COUNT(*) FROM company_todos WHERE account_id = ? AND company_id = ? AND status = 'open'",
                            (account_id, coid),
                        ).fetchone()[0]
                        if rem == 0:
                            conn.execute(
                                "UPDATE companies SET pending_agent_trigger = 'operator_done', last_operator_event_at = ?, updated_at = ? WHERE account_id = ? AND company_id = ? AND stage != '暂缓'",
                                (now, now, account_id, coid),
                            )
        else:
            snooze_flag = 1 if clean_due > today_iso else 0
            snooze_sql = ", due_snoozed_by_user = ?" if "due_snoozed_by_user" in td_cols else ""
            snooze_args = [clean_due, *([snooze_flag] if snooze_sql else []), now, account_id, *ids]
            cur = conn.execute(
                f"UPDATE company_todos SET due_date = ?{snooze_sql}, updated_at = ? WHERE account_id = ? AND status = 'open' AND todo_id IN ({ph})",
                snooze_args,
            )
    return {"updated_count": int(cur.rowcount or 0), "action": action}


def _count_unpushed_price_card_pool(
    conn: sqlite3.Connection,
    account_id: str,
    *,
    region: str | None = None,
    allowed_regions: list[str] | None = None,
    owner_user_id: str | None = None,
) -> int:
    co_cols = {r[1] for r in conn.execute("PRAGMA table_info(companies)").fetchall()}
    where = [
        "c.account_id = ?",
        "c.stage IN ('新建联', '需求沟通', '报价促单')",
        "c.followup_mode = 'price_card_pool'",
        "NOT EXISTS (SELECT 1 FROM company_todos td WHERE td.account_id = c.account_id AND td.company_id = c.company_id AND td.status = 'open')",
    ]
    params: list[Any] = [account_id]
    _apply_region_and_owner_sql_filters(
        co_cols,
        where,
        params,
        table_alias="c",
        region=region,
        allowed_regions=allowed_regions,
        owner_user_id=owner_user_id,
    )
    return int(
        conn.execute(f"SELECT COUNT(*) FROM companies c WHERE {' AND '.join(where)}", params).fetchone()[0]
    )


def _build_campaign_reason_for_company(co: sqlite3.Row | dict[str, Any]) -> str:
    co_keys = set(co.keys())
    bt = str(co["blocker_type"] or "") if "blocker_type" in co_keys else ""
    bn = clean_blocker_note(co["blocker_note"], 120) if "blocker_note" in co_keys else ""
    blabel = BLOCKER_TYPE_LABELS.get(bt, "")
    cargo_bits = [
        clean_cargo_value(co[k], 40)
        for k in ("target_markets", "preferred_channels", "cargo_category")
        if k in co_keys and clean_cargo_value(co[k], 40)
    ]
    reason_parts: list[str] = []
    if bn or blabel:
        reason_parts.append(
            f"上次卡点：{blabel + ' · ' if blabel and blabel not in bn else ''}{bn or blabel}"
        )
    if cargo_bits:
        reason_parts.append(f"常走：{' · '.join(cargo_bits)}")
    return " ｜ ".join(reason_parts) if reason_parts else "未转化客户新价卡全量触达"


def _classify_price_card_candidates(
    conn: sqlite3.Connection,
    account_id: str,
    *,
    refresh_in_progress: bool = False,
    region: str | None = None,
    allowed_regions: list[str] | None = None,
    owner_user_id: str | None = None,
) -> dict[str, Any]:
    co_cols = {r[1] for r in conn.execute("PRAGMA table_info(companies)").fetchall()}
    where = ["account_id = ?", "stage IN ('新建联', '需求沟通', '报价促单')"]
    params: list[Any] = [account_id]
    _apply_region_and_owner_sql_filters(
        co_cols,
        where,
        params,
        region=region,
        allowed_regions=allowed_regions,
        owner_user_id=owner_user_id,
    )
    unconverted = conn.execute(
        f"""
        SELECT * FROM companies
        WHERE {' AND '.join(where)}
        ORDER BY COALESCE(last_message_at, updated_at) DESC, company_name ASC
        """,
        params,
    ).fetchall()
    if not unconverted:
        return {
            "unconverted_total": 0,
            "eligible": [],
            "skipped_active_count": 0,
            "already_pushed_count": 0,
            "refresh_existing_count": 0,
        }

    open_todos_by_co: dict[str, list[sqlite3.Row]] = {}
    for td in conn.execute(
        "SELECT * FROM company_todos WHERE account_id = ? AND status = 'open'",
        (account_id,),
    ).fetchall():
        open_todos_by_co.setdefault(str(td["company_id"]), []).append(td)

    eligible: list[tuple[sqlite3.Row, sqlite3.Row | None]] = []
    skipped_active = 0
    already_pushed = 0
    refresh_existing = 0

    for co in unconverted:
        coid = str(co["company_id"])
        tds = open_todos_by_co.get(coid, [])
        has_specific_business_td = any(
            str(t["kind"]) in ("reply_inquiry", "chase_provider", "follow_quote", "verify_intent", "manual")
            for t in tds
        )
        if has_specific_business_td:
            skipped_active += 1
            continue
        open_campaign = next((t for t in tds if str(t["kind"]) == "campaign"), None)
        if open_campaign is not None:
            already_pushed += 1
            if not refresh_in_progress:
                continue
            refresh_existing += 1
            eligible.append((co, open_campaign))
            continue
        replaceable_icebreak = next((t for t in tds if str(t["kind"]) == "icebreak"), None)
        if replaceable_icebreak is not None:
            refresh_existing += 1
        eligible.append((co, replaceable_icebreak))

    return {
        "unconverted_total": len(unconverted),
        "eligible": eligible,
        "skipped_active_count": skipped_active,
        "already_pushed_count": already_pushed,
        "refresh_existing_count": refresh_existing,
    }


def preview_price_card_push(
    conn: sqlite3.Connection,
    account_id: str,
    *,
    region: str | None = None,
    allowed_regions: list[str] | None = None,
    owner_user_id: str | None = None,
) -> dict[str, Any]:
    info = _classify_price_card_candidates(
        conn, account_id, refresh_in_progress=False, region=region, allowed_regions=allowed_regions, owner_user_id=owner_user_id
    )
    pool_cnt = _count_unpushed_price_card_pool(
        conn, account_id, region=region, allowed_regions=allowed_regions, owner_user_id=owner_user_id
    )
    return {
        "unconverted_total": info["unconverted_total"],
        "eligible_count": len(info["eligible"]),
        "already_pushed_count": info["already_pushed_count"],
        "skipped_active_count": info["skipped_active_count"],
        "refresh_existing_count": info["refresh_existing_count"],
        "price_card_pool_count": pool_cnt,
    }


def push_price_card_to_unconverted(
    conn: sqlite3.Connection,
    account_id: str,
    *,
    note: str = "",
    refresh_in_progress: bool = False,
    region: str | None = None,
    allowed_regions: list[str] | None = None,
    owner_user_id: str | None = None,
) -> dict[str, Any]:
    """0-Token batch price-card push across unconverted companies, skipping already-pushed open campaigns unless refresh_in_progress=True."""
    clean_note = re.sub(r"\s+", " ", (note or "").strip())[:80]
    today_iso = beijing_today().isoformat()
    now = _utc_now()
    title = f"新价卡触达推进：{clean_note}" if clean_note else "新价卡触达推进：同步最新欧区头程运价并摸底近期货盘"

    with atomic_transaction(conn):
        info = _classify_price_card_candidates(conn, account_id, refresh_in_progress=refresh_in_progress, region=region, allowed_regions=allowed_regions, owner_user_id=owner_user_id)
        pushed = 0
        for co, replaceable in info["eligible"]:
            co_keys = set(co.keys())
            bt = str(co["blocker_type"] or "") if "blocker_type" in co_keys else ""
            bn = clean_blocker_note(co["blocker_note"], 120) if "blocker_note" in co_keys else ""
            blabel = BLOCKER_TYPE_LABELS.get(bt, "")
            cargo_bits = [
                clean_cargo_value(co[k], 40)
                for k in ("target_markets", "preferred_channels", "cargo_category")
                if k in co_keys and clean_cargo_value(co[k], 40)
            ]
            reason_parts: list[str] = []
            if bn or blabel:
                reason_parts.append(
                    f"上次卡点：{blabel + ' · ' if blabel and blabel not in bn else ''}{bn or blabel}"
                )
            if cargo_bits:
                reason_parts.append(f"常走：{' · '.join(cargo_bits)}")
            reason_txt = " ｜ ".join(reason_parts) if reason_parts else "未转化客户新价卡全量触达"

            if replaceable is not None:
                conn.execute(
                    """
                    UPDATE company_todos SET
                        kind = 'campaign',
                        title = ?,
                        reason = ?,
                        due_date = ?,
                        due_snoozed_by_user = 0,
                        dedupe_key = 'ai:campaign',
                        updated_at = ?
                    WHERE todo_id = ?
                    """,
                    (title, reason_txt, today_iso, now, replaceable["todo_id"]),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO company_todos (
                        todo_id, account_id, company_id, contact_id, kind,
                        title, reason, due_date, due_snoozed_by_user, status, source,
                        evidence_msg_id, completion_note, dedupe_key, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, 'campaign', ?, ?, ?, 0, 'open', 'ai', NULL, '', 'ai:campaign', ?, ?)
                    """,
                    (
                        f"ctd_{uuid.uuid4().hex[:12]}",
                        account_id,
                        co["company_id"],
                        co["primary_contact_id"],
                        title,
                        reason_txt,
                        today_iso,
                        now,
                        now,
                    ),
                )
            if "followup_mode" in co_keys:
                conn.execute(
                    "UPDATE companies SET followup_mode = 'price_card_pool', next_review_at = NULL, pending_agent_trigger = '', updated_at = ? WHERE account_id = ? AND company_id = ?",
                    (now, account_id, co["company_id"]),
                )
            pushed += 1

    refreshed_cnt = int(info["refresh_existing_count"])
    return {
        "pushed_count": pushed,
        "created_count": max(0, pushed - refreshed_cnt),
        "refreshed_count": refreshed_cnt,
        "refresh_existing_count": refreshed_cnt,
        "unconverted_total": info["unconverted_total"],
        "skipped_active_count": info["skipped_active_count"],
        "today": today_iso,
    }


def _has_operator_edits(company: sqlite3.Row) -> bool:
    values = dict(company)
    return bool(
        values.get("name_confirmed") or values.get("stage_locked")
        or str(values.get("manual_note") or "").strip()
        or values.get("last_operator_event_at") or values.get("lead_source") == "manual"
        or str(values.get("cargo_locks_json") or "{}") != "{}"
    )


def repair_ungrounded_company_cargo_and_shipments(conn: sqlite3.Connection) -> dict[str, int]:
    """Idempotent startup repair that scrubs:
    1) Legacy v41 prompt-template cargo echoes ('不锈钢餐厨刀具', '18箱 · 340KG', '德国 DTM2 / 英国', '德国卡航 16.5/kg含税')
       when ungrounded in the company's messages, re-backfilling from rolling_memory;
    2) Multi-merchant group cross-talk / hallucinated cargo_category & rolling_memory (e.g. '仿真绿植') and
       evidenceless duplicate AI intent shipments when concrete product bigrams have zero match in the
       company's strictly isolated visible messages;
    3) Stale open `campaign` todo `reason` strings on repaired companies.
    """
    from .effective_comm import is_buyer_merchandising_todo
    from .business_agent import (
        _KNOWN_TEMPLATE_PROBES,
        company_has_concrete_shipment_demand,
        extract_concrete_product_bigrams,
        filter_company_visible_rows,
        heal_bound_company_group_watermarks,
        is_cargo_category_grounded_in_company,
        load_company_contact_aliases,
        resolve_company_rooms,
    )
    for acc_r in conn.execute("SELECT account_id FROM accounts").fetchall():
        heal_bound_company_group_watermarks(conn, str(acc_r[0]))

    existing_tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    if "companies" not in existing_tables:
        return {"companies_repaired": 0, "shipments_deleted": 0}
    co_cols = {r[1] for r in conn.execute("PRAGMA table_info(companies)").fetchall()}
    if "cargo_category" not in co_cols:
        return {"companies_repaired": 0, "shipments_deleted": 0}

    if "conversation_watermarks" in existing_tables and "conversations" in existing_tables:
        for gr in conn.execute(
            """
            SELECT wm.account_id, wm.conversation_id, COALESCE(v.title, '') AS title
            FROM conversation_watermarks wm
            JOIN conversations v ON v.account_id = wm.account_id AND v.conversation_id = wm.conversation_id
            WHERE v.kind = 'group' AND wm.scene_type = 'noise' AND COALESCE(wm.scene_locked, 0) = 0
            """
        ).fetchall():
            if re.search(r"(?:类目|对接|半托|全托|欧区|英区|欧洲|头程|商家|卖家)", str(gr["title"] or "")):
                conn.execute(
                    "UPDATE conversation_watermarks SET scene_type = 'multi_merchant_group' WHERE account_id = ? AND conversation_id = ?",
                    (gr["account_id"], gr["conversation_id"]),
                )

    rows = conn.execute("SELECT * FROM companies").fetchall()
    companies_repaired = 0
    shipments_deleted = 0
    now = _utc_now()

    with atomic_transaction(conn):
        # Pre-pass: auto-correct unlocked contacts matching deterministic platform/buyer or provider rules
        if "contacts" in existing_tables:
            for cr in conn.execute(
                """
                SELECT contact_id, role, COALESCE(role_locked, 0) AS role_locked,
                       custom_remark, remark, nickname, account_id
                FROM contacts
                WHERE is_self = 0 AND identity_state = 'active' AND COALESCE(role_locked, 0) = 0
                """
            ).fetchall():
                c_acc = str(cr["account_id"])
                c_id = str(cr["contact_id"])
                if has_explicit_merchant_remark(cr["custom_remark"], cr["remark"], cr["nickname"]):
                    continue
                c_disp, c_copy = _contact_display_and_copy(cr)
                r_dec = classify_by_rules(c_disp) or classify_by_rules(c_copy)
                if r_dec is None or r_dec.role not in ("platform", "provider"):
                    continue
                bindings = conn.execute(
                    "SELECT company_id FROM company_contacts WHERE account_id = ? AND contact_id = ?",
                    (c_acc, c_id),
                ).fetchall()
                if len(bindings) > 1:
                    continue
                bound_co_row = bindings[0] if bindings else None
                can_reclassify = True
                if bound_co_row is not None:
                    b_coid = str(bound_co_row["company_id"])
                    b_co = conn.execute(
                        "SELECT * FROM companies WHERE account_id = ? AND company_id = ?",
                        (c_acc, b_coid),
                    ).fetchone()
                    b_mem_cnt = int(
                        conn.execute(
                            "SELECT COUNT(*) FROM company_contacts WHERE account_id = ? AND company_id = ?",
                            (c_acc, b_coid),
                        ).fetchone()[0]
                    )
                    b_protected = bool(
                        b_co is None
                        or b_mem_cnt > 1
                        or _has_operator_edits(b_co)
                        or conn.execute(
                            "SELECT 1 FROM company_shops WHERE account_id = ? AND company_id = ? LIMIT 1",
                            (c_acc, b_coid),
                        ).fetchone() is not None
                        or conn.execute(
                            "SELECT 1 FROM company_shipments WHERE account_id = ? AND company_id = ? AND (source = 'manual' OR status = 'ordered' OR field_locks_json <> '{}') LIMIT 1",
                            (c_acc, b_coid),
                        ).fetchone() is not None
                        or conn.execute(
                            "SELECT 1 FROM company_todos WHERE account_id = ? AND company_id = ? AND (source = 'manual' OR due_snoozed_by_user=1 OR status != 'open') LIMIT 1",
                            (c_acc, b_coid),
                        ).fetchone() is not None
                        or conn.execute(
                            "SELECT 1 FROM company_logs WHERE account_id = ? AND company_id = ? LIMIT 1",
                            (c_acc, b_coid),
                        ).fetchone() is not None
                    )
                    if b_protected:
                        can_reclassify = False
                    else:
                        conn.execute("DELETE FROM company_todos WHERE account_id = ? AND company_id = ?", (c_acc, b_coid))
                        conn.execute("DELETE FROM company_shipments WHERE account_id = ? AND company_id = ?", (c_acc, b_coid))
                        conn.execute("DELETE FROM company_merge_suggestions WHERE account_id = ? AND company_id = ?", (c_acc, b_coid))
                        conn.execute("DELETE FROM company_contacts WHERE account_id = ? AND company_id = ?", (c_acc, b_coid))
                        conn.execute("DELETE FROM companies WHERE account_id = ? AND company_id = ?", (c_acc, b_coid))
                        companies_repaired += 1
                if can_reclassify:
                    conn.execute(
                        "UPDATE contacts SET role = ?, role_source = 'rule', role_reason = ?, role_version = role_version + 1 WHERE account_id = ? AND contact_id = ?",
                        (r_dec.role, r_dec.reason, c_acc, c_id),
                    )
                    if "company_merge_suggestions" in existing_tables:
                        conn.execute(
                            "DELETE FROM company_merge_suggestions WHERE account_id = ? AND candidate_contact_id = ?",
                            (c_acc, c_id),
                        )

        rows = conn.execute("SELECT * FROM companies").fetchall()
        for co in rows:
            acc_id = str(co["account_id"])
            co_id = str(co["company_id"])
            try:
                locks = json.loads(co["cargo_locks_json"] or "{}") if "cargo_locks_json" in co_cols else {}
            except Exception:
                locks = {}

            cids = [
                str(r["contact_id"])
                for r in conn.execute(
                    "SELECT contact_id FROM company_contacts WHERE account_id = ? AND company_id = ?",
                    (acc_id, co_id),
                ).fetchall()
            ]
            # 0) Purge zero-message auto-created ghost companies (e.g. silent group lurker '🌰' with 0 recorded messages and 0 manual assets)
            has_any_recorded = any(contact_has_recorded_messages(conn, acc_id, cid) for cid in cids)
            if not has_any_recorded:
                has_protected = (
                    _has_operator_edits(co)
                    or conn.execute(
                        "SELECT 1 FROM company_shops WHERE account_id = ? AND company_id = ? LIMIT 1",
                        (acc_id, co_id),
                    ).fetchone() is not None
                    or conn.execute(
                        "SELECT 1 FROM company_shipments WHERE account_id = ? AND company_id = ? AND (source = 'manual' OR status = 'ordered' OR field_locks_json <> '{}') LIMIT 1",
                        (acc_id, co_id),
                    ).fetchone() is not None
                    or conn.execute(
                        "SELECT 1 FROM company_todos WHERE account_id = ? AND company_id = ? AND (source = 'manual' OR due_snoozed_by_user=1 OR status != 'open' OR reason = '手动标记商家，待首轮破冰触达') LIMIT 1",
                        (acc_id, co_id),
                    ).fetchone() is not None
                    or conn.execute(
                        "SELECT 1 FROM company_logs WHERE account_id = ? AND company_id = ? LIMIT 1",
                        (acc_id, co_id),
                    ).fetchone() is not None
                    or (
                        bool(cids)
                        and any(
                            has_explicit_merchant_remark(cr["custom_remark"], cr["remark"], cr["nickname"])
                            for cr in conn.execute(
                                f"SELECT role, role_locked, custom_remark, remark, nickname FROM contacts WHERE account_id = ? AND contact_id IN ({','.join('?' for _ in cids)})",
                                [acc_id, *cids],
                            ).fetchall()
                        )
                    )
                )
                if not has_protected:
                    conn.execute("DELETE FROM company_todos WHERE account_id = ? AND company_id = ?", (acc_id, co_id))
                    conn.execute("DELETE FROM company_shipments WHERE account_id = ? AND company_id = ?", (acc_id, co_id))
                    conn.execute("DELETE FROM company_merge_suggestions WHERE account_id = ? AND company_id = ?", (acc_id, co_id))
                    conn.execute("DELETE FROM company_contacts WHERE account_id = ? AND company_id = ?", (acc_id, co_id))
                    conn.execute("DELETE FROM companies WHERE account_id = ? AND company_id = ?", (acc_id, co_id))
                    for cid_ghost in cids:
                        conn.execute(
                            "UPDATE contacts SET role = 'unknown', role_source = '', role_reason = '' WHERE account_id = ? AND contact_id = ? AND role = 'merchant' AND COALESCE(role_locked, 0) = 0",
                            (acc_id, cid_ghost),
                        )
                    companies_repaired += 1
                    continue

            # 0a) Dismiss open AI todos generated from out-of-scope Buyer / Category Merchandising chats (e.g. SKU IDs / Amazon reference links)
            open_ai_tds = conn.execute(
                """
                SELECT td.todo_id, td.title, td.reason, COALESCE(m.body, '') AS ev_body
                FROM company_todos td
                LEFT JOIN messages m ON m.account_id = td.account_id AND m.message_id = td.evidence_msg_id
                WHERE td.account_id = ? AND td.company_id = ? AND td.status = 'open' AND td.source = 'ai' AND td.due_snoozed_by_user=0
                """,
                (acc_id, co_id),
            ).fetchall()
            dismissed_buyer_td = False
            for td_r in open_ai_tds:
                if is_buyer_merchandising_todo(str(td_r["title"] or ""), str(td_r["reason"] or ""), str(td_r["ev_body"] or "")):
                    conn.execute(
                        "UPDATE company_todos SET status = 'dismissed', updated_at = ? WHERE todo_id = ?",
                        (now, td_r["todo_id"]),
                    )
                    dismissed_buyer_td = True
            if dismissed_buyer_td:
                rem_open = conn.execute(
                    "SELECT COUNT(*) FROM company_todos WHERE account_id = ? AND company_id = ? AND status = 'open'",
                    (acc_id, co_id),
                ).fetchone()[0]
                if rem_open == 0 and "followup_mode" in co_cols:
                    conn.execute(
                        "UPDATE companies SET followup_mode = 'dormant', next_review_at = NULL, updated_at = ? WHERE account_id = ? AND company_id = ?",
                        (now, acc_id, co_id),
                    )
                companies_repaired += 1

            # 0b) Scrub order numbers / B/L codes / shipping notices from unlocked AI company_shipments.cargo_summary
            ship_cs_repaired_any = False
            ai_ships_for_clean = conn.execute(
                "SELECT shipment_id, cargo_summary, field_locks_json FROM company_shipments WHERE account_id = ? AND company_id = ? AND source = 'ai' AND cargo_summary != ''",
                (acc_id, co_id),
            ).fetchall()
            for sh_row in ai_ships_for_clean:
                try:
                    sh_locks = json.loads(sh_row["field_locks_json"] or "{}")
                except Exception:
                    sh_locks = {}
                if sh_locks.get("cargo_summary"):
                    continue
                raw_cs = str(sh_row["cargo_summary"] or "")
                if shipment_cargo_has_order_noise(raw_cs):
                    cleaned_cs = clean_shipment_cargo_summary(raw_cs, from_raw_order_msg=True)
                    if cleaned_cs != raw_cs:
                        conn.execute(
                            "UPDATE company_shipments SET cargo_summary = ?, updated_at = ? WHERE shipment_id = ?",
                            (cleaned_cs, now, sh_row["shipment_id"]),
                        )
                        changed_ship_cs = True
                    else:
                        changed_ship_cs = False
                else:
                    changed_ship_cs = False
                if changed_ship_cs:
                    ship_cs_repaired_any = True

            cids_set, aliases = load_company_contact_aliases(conn, acc_id, cids) if cids else (set(), set())
            all_rooms, multi_groups = resolve_company_rooms(conn, acc_id, cids, company_id=co_id) if cids else ([], set())

            total_msgs_in_db = 0
            if cids:
                cph = ",".join("?" for _ in cids)
                total_msgs_in_db = int(
                    conn.execute(
                        f"SELECT COUNT(*) FROM messages WHERE account_id = ? AND (conversation_id IN ({cph}) OR sender_id IN ({cph})) AND kind NOT IN ('system', 'revoke')",
                        [acc_id, *cids, *cids],
                    ).fetchone()[0]
                )

            def _probe_missing(val_str: str) -> bool:
                probe = _KNOWN_TEMPLATE_PROBES.get((val_str or "").strip())
                if not probe:
                    return False
                if not all_rooms:
                    return True
                rph = ",".join("?" for _ in all_rooms)
                hit = conn.execute(
                    f"SELECT 1 FROM messages WHERE account_id = ? AND conversation_id IN ({rph}) AND body LIKE ? LIMIT 1",
                    [acc_id, *all_rooms, f"%{probe}%"],
                ).fetchone()
                return hit is None

            cur_vals = {k: str(co[k] or "").strip() for k in CARGO_PROFILE_KEYS}
            mem_txt = str(co["rolling_memory"] or "")
            changed = False

            # 1) Scrub known v41 prompt-template cargo echoes
            template_hit = False
            for ck in CARGO_PROFILE_KEYS:
                if not locks.get(ck) and cur_vals[ck] and _probe_missing(cur_vals[ck]):
                    cur_vals[ck] = ""
                    template_hit = True
                    changed = True
            if template_hit and not locks.get("preferred_channels") and cur_vals["preferred_channels"] == "卡航包税":
                if not all_rooms or conn.execute(
                    f"SELECT 1 FROM messages WHERE account_id = ? AND conversation_id IN ({','.join('?' for _ in all_rooms)}) AND body LIKE '%卡航包税%' LIMIT 1",
                    [acc_id, *all_rooms],
                ).fetchone() is None:
                    cur_vals["preferred_channels"] = ""

            if _probe_missing("18箱餐厨刀具 340KG"):
                cur_del = conn.execute(
                    "DELETE FROM company_shipments WHERE account_id = ? AND company_id = ? AND source = 'ai' AND status = 'intent' AND cargo_summary = '18箱餐厨刀具 340KG' AND (field_locks_json IS NULL OR field_locks_json = '{}')",
                    (acc_id, co_id),
                ).rowcount
                if cur_del > 0:
                    shipments_deleted += cur_del
                    changed = True

            # 2) Scrub ungrounded cargo_category & cross-talk rolling_memory / evidenceless AI intent shipments on companies that have real messages
            if total_msgs_in_db > 0 or all_rooms:
                # Check unlocked AI intent shipments: remove evidenceless rows whose cargo_summary is ungrounded, or duplicate evidenceless rows
                ai_intents = conn.execute(
                    "SELECT * FROM company_shipments WHERE account_id = ? AND company_id = ? AND source = 'ai' AND status = 'intent' AND (field_locks_json IS NULL OR field_locks_json = '{}') ORDER BY updated_at DESC",
                    (acc_id, co_id),
                ).fetchall()
                seen_date_ch: set[tuple[str, str]] = set()
                for sh in ai_intents:
                    try:
                        ev_list = json.loads(sh["evidence_msg_ids"] or "[]")
                    except Exception:
                        ev_list = []
                    key_dc = (str(sh["event_date"] or ""), str(sh["channel"] or ""))
                    sh_grounded = is_cargo_category_grounded_in_company(
                        conn,
                        acc_id,
                        co_id,
                        cids_set=cids_set,
                        aliases=aliases,
                        all_rooms=all_rooms,
                        multi_groups=multi_groups,
                        val=str(sh["cargo_summary"] or ""),
                    )
                    if (not ev_list and (not sh_grounded or key_dc in seen_date_ch)) or (not sh_grounded and not ev_list):
                        conn.execute("DELETE FROM company_shipments WHERE shipment_id = ?", (sh["shipment_id"],))
                        shipments_deleted += 1
                        changed = True
                    else:
                        seen_date_ch.add(key_dc)

                if not locks.get("cargo_category") and cur_vals["cargo_category"]:
                    if not is_cargo_category_grounded_in_company(
                        conn,
                        acc_id,
                        co_id,
                        cids_set=cids_set,
                        aliases=aliases,
                        all_rooms=all_rooms,
                        multi_groups=multi_groups,
                        val=cur_vals["cargo_category"],
                    ):
                        bad_bigrams = extract_concrete_product_bigrams(cur_vals["cargo_category"])
                        cur_vals["cargo_category"] = ""
                        # If rolling_memory also contains those ungrounded cross-talk bigrams, clear contaminated rolling_memory & reset watermark for clean re-summary
                        if mem_txt and any(bg in mem_txt.lower() for bg in bad_bigrams):
                            mem_txt = ""
                            for ck_other in ("target_markets", "preferred_channels", "typical_volume", "latest_quote_summary"):
                                if not locks.get(ck_other):
                                    cur_vals[ck_other] = ""
                        changed = True

            # 3) Demote prematurely promoted stages ('需求沟通' / '报价促单' -> '新建联') when merchant gave zero concrete shipment demand
            next_repaired_stage = str(co["stage"])
            if (
                not bool(co["stage_locked"])
                and next_repaired_stage in ("需求沟通", "报价促单")
                and (total_msgs_in_db > 0 or all_rooms)
            ):
                has_ord_sh = (
                    conn.execute(
                        "SELECT 1 FROM company_shipments WHERE account_id = ? AND company_id = ? AND status = 'ordered' LIMIT 1",
                        (acc_id, co_id),
                    ).fetchone()
                    is not None
                )
                if not has_ord_sh and not company_has_concrete_shipment_demand(
                    conn,
                    acc_id,
                    co_id,
                    co=dict(co),
                    resolved_cargo=cur_vals,
                    cids_set=cids_set,
                    aliases=aliases,
                    all_rooms=all_rooms,
                    multi_groups=multi_groups,
                ):
                    next_repaired_stage = "新建联"
                    changed = True

            if changed:
                grounded_corpus_parts: list[str] = []
                if mem_txt:
                    grounded_corpus_parts.append(mem_txt)
                if all_rooms:
                    rph = ",".join("?" for _ in all_rooms)
                    recent_desc = conn.execute(
                        f"SELECT m.message_id, m.conversation_id, m.sender_id, m.sent_at, m.body, m.raw_json, COALESCE(ct.is_self, 0) AS is_self, COALESCE(ct.role, 'unknown') AS role FROM messages m LEFT JOIN contacts ct ON ct.account_id = m.account_id AND ct.contact_id = m.sender_id WHERE m.account_id = ? AND m.conversation_id IN ({rph}) AND m.kind NOT IN ('system', 'revoke') ORDER BY m.sent_at DESC LIMIT 40",
                        [acc_id, *all_rooms],
                    ).fetchall()
                    vis_rows = filter_company_visible_rows(
                        conn,
                        acc_id,
                        list(reversed(recent_desc)),
                        cids_set=cids_set,
                        aliases=aliases,
                        multi_groups=multi_groups,
                    )
                    for vr in vis_rows:
                        btxt = str(vr["body"] or "").strip()
                        if btxt:
                            grounded_corpus_parts.append(btxt)
                if grounded_corpus_parts:
                    re_inferred = extract_structured_cargo_from_text("\n".join(grounded_corpus_parts))
                    for ck in CARGO_PROFILE_KEYS:
                        if not locks.get(ck) and not cur_vals[ck] and re_inferred.get(ck):
                            cur_vals[ck] = re_inferred[ck]

                reset_an_sql = ", last_analyzed_at = NULL" if not mem_txt and total_msgs_in_db > 0 else ""
                conn.execute(
                    f"""
                    UPDATE companies SET
                        stage = ?,
                        rolling_memory = ?,
                        target_markets = ?,
                        preferred_channels = ?,
                        cargo_category = ?,
                        typical_volume = ?,
                        latest_quote_summary = ?,
                        updated_at = ?{reset_an_sql}
                    WHERE account_id = ? AND company_id = ?
                    """,
                    (
                        next_repaired_stage,
                        mem_txt,
                        cur_vals["target_markets"],
                        cur_vals["preferred_channels"],
                        cur_vals["cargo_category"],
                        cur_vals["typical_volume"],
                        cur_vals["latest_quote_summary"],
                        now,
                        acc_id,
                        co_id,
                    ),
                )
                updated_co = conn.execute(
                    "SELECT * FROM companies WHERE account_id = ? AND company_id = ?",
                    (acc_id, co_id),
                ).fetchone()
                if next_repaired_stage == "新建联":
                    conn.execute(
                        "UPDATE company_todos SET kind = 'icebreak', updated_at = ? WHERE account_id = ? AND company_id = ? AND status = 'open' AND source = 'ai' AND kind IN ('follow_quote', 'verify_intent', 'chase_provider')",
                        (now, acc_id, co_id),
                    )
                if updated_co is not None:
                    new_reason = _build_campaign_reason_for_company(updated_co)
                    conn.execute(
                        "UPDATE company_todos SET reason = ?, updated_at = ? WHERE account_id = ? AND company_id = ? AND status = 'open' AND kind = 'campaign'",
                        (new_reason, now, acc_id, co_id),
                    )
                companies_repaired += 1
            elif ship_cs_repaired_any:
                companies_repaired += 1

    return {"companies_repaired": companies_repaired, "shipments_deleted": shipments_deleted}


def repair_inverted_provider_ai_todos(conn: sqlite3.Connection) -> int:
    """Idempotent startup cleanup dismissing open `source='ai'` todos that were erroneously generated from
    confirmed `provider` payment-dunning / `@merchant` reminder messages (e.g. `孙玉慧: @陈小姐CICI ... 麻烦看下`).
    """
    from .effective_comm import is_provider_dunning_or_inverted_todo

    existing_tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    if not {"company_todos", "messages", "contacts"} <= existing_tables:
        return 0
    now = _utc_now()
    rows = conn.execute(
        """
        SELECT td.todo_id, td.kind, td.title, td.reason,
               COALESCE(m.body, '') AS ev_body,
               COALESCE(c.role, 'unknown') AS ev_role
        FROM company_todos td
        LEFT JOIN messages m ON m.account_id = td.account_id AND m.message_id = td.evidence_msg_id
        LEFT JOIN contacts c ON c.account_id = m.account_id AND c.contact_id = m.sender_id
        WHERE td.source = 'ai' AND td.status = 'open'
        """
    ).fetchall()
    dismissed = 0
    with atomic_transaction(conn):
        for r in rows:
            if is_provider_dunning_or_inverted_todo(
                r["title"],
                r["reason"],
                kind=r["kind"],
                evidence_body=r["ev_body"],
                evidence_sender_role=r["ev_role"],
            ):
                conn.execute(
                    "UPDATE company_todos SET status = 'dismissed', completion_note = '系统自动清理服务商催商家/账务结算误建待办', updated_at = ? WHERE todo_id = ?",
                    (now, r["todo_id"]),
                )
                dismissed += 1
    return dismissed


def repair_false_positive_cross_region_companies(conn: sqlite3.Connection) -> dict[str, int]:
    r"""Idempotent startup cleanup for false-positive `lead_source='cross_region'` companies:
    - Previously, generic freight words (`海卡`, `快船`, `正班船`, `以星`), case-insensitive `ORD\d+` matches,
      or shorthand `FH...` numbers caused pure EU chats to spawn bogus `region='us'` (`美区 GLO`) cross-region leads.
    - For any unedited `lead_source='cross_region'` company (0 manual locks, notes, shops, shipments/todos, or logs),
      we re-verify all bound-contact messages and company text fields with the hardened `detect_cross_region_signals`.
    - If `co.region` has 0 genuine signals:
      * If the contact has no company in the opposite region AND opposite-region signals exist, migrate it back to `native` in the opposite region.
      * Remove only empty duplicates with all contacts represented by one native company.
    """
    from ..cloud.regions import (
        detect_cross_region_signals,
        normalize_region,
        strip_quoted_context_for_region_detect,
    )

    existing_tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    if "companies" not in existing_tables:
        return {"purged": 0, "migrated": 0}
    co_cols = {r[1] for r in conn.execute("PRAGMA table_info(companies)").fetchall()}
    if "lead_source" not in co_cols or "region" not in co_cols:
        return {"purged": 0, "migrated": 0}

    has_conv_peer = (
        "conversations" in existing_tables
        and "peer_contact_id" in {r[1] for r in conn.execute("PRAGMA table_info(conversations)").fetchall()}
    )
    rows = conn.execute("SELECT * FROM companies WHERE lead_source = 'cross_region'").fetchall()
    if not rows:
        return {"purged": 0, "migrated": 0}

    purged = 0
    migrated = 0
    now = _utc_now()

    with atomic_transaction(conn):
        for co in rows:
            acc_id = str(co["account_id"])
            co_id = str(co["company_id"])
            reg = normalize_region(str(co["region"] or "eu"))
            opp_reg = "eu" if reg == "us" else "us"

            has_manual_shop = (
                "company_shops" in existing_tables
                and conn.execute(
                    "SELECT 1 FROM company_shops WHERE account_id=? AND company_id=? LIMIT 1",
                    (acc_id, co_id),
                ).fetchone()
                is not None
            )
            has_manual_log = (
                "company_logs" in existing_tables
                and conn.execute(
                    "SELECT 1 FROM company_logs WHERE account_id=? AND company_id=? LIMIT 1",
                    (acc_id, co_id),
                ).fetchone()
                is not None
            )
            has_manual_shipment = (
                "company_shipments" in existing_tables
                and conn.execute(
                    "SELECT 1 FROM company_shipments WHERE account_id=? AND company_id=? AND (COALESCE(source, 'ai') = 'manual' OR COALESCE(field_locks_json, '{}') != '{}') LIMIT 1",
                    (acc_id, co_id),
                ).fetchone()
                is not None
            )
            has_manual_todo = (
                "company_todos" in existing_tables
                and conn.execute(
                    "SELECT 1 FROM company_todos WHERE account_id=? AND company_id=? AND (COALESCE(source, 'ai') = 'manual' OR status = 'done' OR COALESCE(due_snoozed_by_user, 0) = 1) LIMIT 1",
                    (acc_id, co_id),
                ).fetchone()
                is not None
            )
            cids = [
                str(r["contact_id"])
                for r in conn.execute(
                    "SELECT contact_id FROM company_contacts WHERE account_id = ? AND company_id = ?",
                    (acc_id, co_id),
                ).fetchall()
                if r["contact_id"]
            ]
            prim_cid = str(co["primary_contact_id"] or "").strip()
            if prim_cid and prim_cid not in cids:
                cids.append(prim_cid)

            # Note: `ensure_seed_company_for_contact` historically set `name_confirmed = 1` whenever the contact
            # already had `custom_remark` from EU! Only treat `name_confirmed` as an operator edit on a `cross_region`
            # shadow row if `company_name` was manually changed away from the bound contact's own names.
            contact_known_names: set[str] = set()
            if cids:
                cph_nm = ",".join("?" for _ in cids)
                for cr in conn.execute(
                    f"SELECT custom_remark, remark, nickname FROM contacts WHERE account_id = ? AND contact_id IN ({cph_nm})",
                    [acc_id, *cids],
                ).fetchall():
                    for k in ("custom_remark", "remark", "nickname"):
                        v = str(cr[k] or "").strip()
                        if v:
                            contact_known_names.add(v)
                for ocr in conn.execute(
                    f"SELECT c.company_name FROM company_contacts cc JOIN companies c USING(account_id, company_id) WHERE cc.account_id = ? AND cc.region = ? AND cc.contact_id IN ({cph_nm})",
                    [acc_id, opp_reg, *cids],
                ).fetchall():
                    ov = str(ocr[0] or "").strip()
                    if ov:
                        contact_known_names.add(ov)
            co_vals = dict(co)
            manually_renamed_on_this_row = bool(co_vals.get("name_confirmed")) and (
                str(co_vals.get("company_name") or "").strip() not in contact_known_names
            )
            has_direct_operator_edits = bool(
                manually_renamed_on_this_row
                or co_vals.get("stage_locked")
                or str(co_vals.get("manual_note") or "").strip()
                or co_vals.get("last_operator_event_at")
                or co_vals.get("lead_source") == "manual"
                or str(co_vals.get("cargo_locks_json") or "{}") != "{}"
            )

            is_protected = (
                has_direct_operator_edits
                or has_manual_shop
                or has_manual_log
                or has_manual_shipment
                or has_manual_todo
            )
            if is_protected:
                continue

            if not cids:
                continue

            # IMPORTANT: Do NOT inspect AI's `rolling_memory` / `blocker_note` / `latest_quote_summary` here,
            # because the US-region AI prompt echoes "暂未提及美区/美国" when summarizing a pure EU chat!
            detected: set[str] = set()
            if "target_markets" in co_cols:
                tm_val = str(co["target_markets"] or "").strip()
                if tm_val:
                    detected.update(detect_cross_region_signals(tm_val))

            if "messages" in existing_tables:
                cph = ",".join("?" for _ in cids)
                for mr in conn.execute(
                    f"SELECT body FROM messages WHERE account_id = ? AND sender_id IN ({cph}) AND kind NOT IN ('system', 'revoke')",
                    [acc_id, *cids],
                ).fetchall():
                    if mr["body"]:
                        clean_body = strip_quoted_context_for_region_detect(str(mr["body"]))
                        if clean_body:
                            detected.update(detect_cross_region_signals(clean_body))
                if has_conv_peer:
                    for pmr in conn.execute(
                        f"""
                        SELECT m.body
                        FROM messages m
                        JOIN conversations v ON v.account_id = m.account_id AND v.conversation_id = m.conversation_id
                        WHERE m.account_id = ? AND v.kind = 'private'
                          AND (v.conversation_id IN ({cph}) OR v.peer_contact_id IN ({cph}))
                          AND m.kind NOT IN ('system', 'revoke')
                        """,
                        [acc_id, *cids, *cids],
                    ).fetchall():
                        if pmr["body"]:
                            clean_pbody = strip_quoted_context_for_region_detect(str(pmr["body"]))
                            if clean_pbody:
                                detected.update(detect_cross_region_signals(clean_pbody))

            if reg in detected:
                continue

            # False-positive cross-region row confirmed (`reg` never mentioned).
            can_migrate_to_opp = False
            if len(cids) == 1 and opp_reg in detected:
                conflict = conn.execute(
                    "SELECT 1 FROM company_contacts WHERE account_id = ? AND region = ? AND contact_id = ? LIMIT 1",
                    (acc_id, opp_reg, cids[0]),
                ).fetchone()
                if conflict is None:
                    can_migrate_to_opp = True

            if can_migrate_to_opp:
                conn.execute(
                    "UPDATE companies SET region = ?, lead_source = 'native', updated_at = ? WHERE account_id = ? AND company_id = ?",
                    (opp_reg, now, acc_id, co_id),
                )
                conn.execute(
                    "UPDATE company_contacts SET region = ? WHERE account_id = ? AND company_id = ?",
                    (opp_reg, acc_id, co_id),
                )
                migrated += 1
            else:
                # Every contact on this false-positive cross-region company must already have a native/manual archive in `opp_reg`.
                all_represented_in_opp = all(
                    conn.execute(
                        """SELECT 1 FROM company_contacts cc JOIN companies c USING(account_id, company_id)
                           WHERE cc.account_id=? AND cc.region=? AND cc.contact_id=?
                             AND c.lead_source != 'cross_region' LIMIT 1""",
                        (acc_id, opp_reg, cid_item),
                    ).fetchone()
                    is not None
                    for cid_item in cids
                )
                if not all_represented_in_opp:
                    continue
                conn.execute(
                    "DELETE FROM companies WHERE account_id = ? AND company_id = ?",
                    (acc_id, co_id),
                )
                purged += 1

    return {"purged": purged, "migrated": migrated}


def repair_xml_polluted_contacts_and_messages(conn: sqlite3.Connection) -> dict[str, int]:
    """Idempotent startup cleanup for raw WeChat XML (`<msg>`, `<appmsg>`, etc.) that previously leaked
    from `wx-cli` `last_sender_display_name` / `sender_display_name` or unparsed `msg_type=49` rows into:
    - `contact_collector_remarks` (`remark`, `nickname`)
    - `contact_names` (`value`)
    - `contacts` (`custom_remark`, `remark`, `nickname`, backfilling clean names from collector remarks or group cards)
    - `conversations` (`title`)
    - `companies` (`suggested_name`, unconfirmed `company_name`)
    - `messages` (`kind`, `body`, `reply_to` extracted from quote-reply `<type>57</type>` or file `<type>6/74</type>`)
    """
    existing_tables = {
        str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }
    contacts_cleaned = 0
    messages_cleaned = 0
    conversations_cleaned = 0
    companies_cleaned = 0

    with atomic_transaction(conn):
        if "contact_collector_remarks" in existing_tables:
            for r in conn.execute(
                """
                SELECT collector_wxid, contact_id, remark, nickname
                FROM contact_collector_remarks
                WHERE remark LIKE '%<%' OR remark LIKE '%&lt;%' OR nickname LIKE '%<%' OR nickname LIKE '%&lt;%'
                """
            ).fetchall():
                cid = str(r["contact_id"])
                old_rem = str(r["remark"] or "")
                old_nick = str(r["nickname"] or "")
                new_rem = sanitize_display_name(old_rem, cid) if (is_wechat_xml_payload(old_rem) or '"raw_xml"' in old_rem) else old_rem
                new_nick = sanitize_display_name(old_nick, cid) if (is_wechat_xml_payload(old_nick) or '"raw_xml"' in old_nick) else old_nick
                if new_rem != old_rem or new_nick != old_nick:
                    conn.execute(
                        "UPDATE contact_collector_remarks SET remark = ?, nickname = ? WHERE collector_wxid = ? AND contact_id = ?",
                        (new_rem, new_nick, r["collector_wxid"], cid),
                    )

        if "contact_names" in existing_tables:
            for r in conn.execute(
                """
                SELECT account_id, contact_id, origin, conversation_id, value
                FROM contact_names
                WHERE value LIKE '%<%' OR value LIKE '%&lt;%' OR value LIKE '%raw_xml%'
                """
            ).fetchall():
                val = str(r["value"] or "")
                if is_wechat_xml_payload(val) or (val.lstrip().startswith("{") and '"raw_xml"' in val):
                    conn.execute(
                        "UPDATE contact_names SET value = '', state = 'empty' WHERE account_id = ? AND contact_id = ? AND origin = ? AND conversation_id = ?",
                        (r["account_id"], r["contact_id"], r["origin"], r["conversation_id"]),
                    )

        if "contacts" in existing_tables:
            c_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(contacts)").fetchall()}
            cust_expr = "COALESCE(custom_remark, '')" if "custom_remark" in c_cols else "''"
            for r in conn.execute(
                f"""
                SELECT account_id, contact_id, COALESCE(remark, '') AS remark, COALESCE(nickname, '') AS nickname, {cust_expr} AS custom_remark
                FROM contacts
                WHERE nickname LIKE '%<%' OR nickname LIKE '%&lt;%'
                   OR remark LIKE '%<%' OR remark LIKE '%&lt;%'
                   OR {cust_expr} LIKE '%<%' OR {cust_expr} LIKE '%&lt;%'
                """
            ).fetchall():
                acc_id = str(r["account_id"])
                cid = str(r["contact_id"])
                old_rem = str(r["remark"] or "")
                old_nick = str(r["nickname"] or "")
                old_cust = str(r["custom_remark"] or "")
                new_rem = sanitize_display_name(old_rem, cid) if (is_wechat_xml_payload(old_rem) or '"raw_xml"' in old_rem) else old_rem
                new_nick = sanitize_display_name(old_nick, cid) if (is_wechat_xml_payload(old_nick) or '"raw_xml"' in old_nick) else old_nick
                new_cust = sanitize_display_name(old_cust, cid) if (is_wechat_xml_payload(old_cust) or '"raw_xml"' in old_cust) else old_cust
                if new_rem == old_rem and new_nick == old_nick and new_cust == old_cust:
                    continue

                if (not new_rem or not new_nick) and "contact_collector_remarks" in existing_tables:
                    for cr in conn.execute(
                        "SELECT remark, nickname FROM contact_collector_remarks WHERE contact_id = ? ORDER BY updated_at DESC",
                        (cid,),
                    ).fetchall():
                        cand_r = sanitize_display_name(str(cr["remark"] or ""), cid)
                        cand_n = sanitize_display_name(str(cr["nickname"] or ""), cid)
                        if not new_rem and cand_r:
                            new_rem = cand_r
                        if not new_nick and cand_n:
                            new_nick = cand_n
                        if new_rem and new_nick:
                            break

                if not new_nick and "contact_names" in existing_tables:
                    for nr in conn.execute(
                        """
                        SELECT value FROM contact_names
                        WHERE account_id = ? AND contact_id = ? AND trim(COALESCE(value, '')) != ''
                        ORDER BY current DESC, CASE WHEN origin = 'group_member' THEN 0 ELSE 1 END, observed_at DESC
                        """,
                        (acc_id, cid),
                    ).fetchall():
                        cand_alias = sanitize_display_name(str(nr[0] or ""), cid)
                        if cand_alias:
                            new_nick = cand_alias
                            break

                if "custom_remark" in c_cols:
                    conn.execute(
                        "UPDATE contacts SET remark = ?, nickname = ?, custom_remark = ? WHERE account_id = ? AND contact_id = ?",
                        (new_rem, new_nick, new_cust, acc_id, cid),
                    )
                else:
                    conn.execute(
                        "UPDATE contacts SET remark = ?, nickname = ? WHERE account_id = ? AND contact_id = ?",
                        (new_rem, new_nick, acc_id, cid),
                    )
                contacts_cleaned += 1

        if "conversations" in existing_tables:
            for r in conn.execute(
                "SELECT account_id, conversation_id, title FROM conversations WHERE title LIKE '%<%' OR title LIKE '%&lt;%'"
            ).fetchall():
                t_val = str(r["title"] or "")
                if is_wechat_xml_payload(t_val):
                    conn.execute(
                        "UPDATE conversations SET title = '' WHERE account_id = ? AND conversation_id = ?",
                        (r["account_id"], r["conversation_id"]),
                    )
                    conversations_cleaned += 1

        if "companies" in existing_tables:
            co_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(companies)").fetchall()}
            sug_col = next((c for c in ("ai_suggested_name", "suggested_company_name", "suggested_name") if c in co_cols), "")
            sug_expr = f"COALESCE({sug_col}, '')" if sug_col else "''"
            for r in conn.execute(
                f"""
                SELECT account_id, company_id, company_name, name_confirmed, {sug_expr} AS sug_val, primary_contact_id
                FROM companies
                WHERE company_name LIKE '%<%' OR company_name LIKE '%&lt;%'
                   OR {sug_expr} LIKE '%<%' OR {sug_expr} LIKE '%&lt;%'
                """
            ).fetchall():
                acc_id = str(r["account_id"])
                co_id = str(r["company_id"])
                cname = str(r["company_name"] or "")
                sname = str(r["sug_val"] or "")
                new_sname = "" if is_wechat_xml_payload(sname) else sname
                new_cname = cname
                if not r["name_confirmed"] and is_wechat_xml_payload(cname):
                    pcid = str(r["primary_contact_id"] or "")
                    fallback_name = pcid or co_id
                    if pcid and "contacts" in existing_tables:
                        pc_row = conn.execute(
                            "SELECT * FROM contacts WHERE account_id = ? AND contact_id = ?",
                            (acc_id, pcid),
                        ).fetchone()
                        if pc_row is not None:
                            fallback_name, _ = _contact_display_and_copy(pc_row)
                    new_cname = fallback_name
                if new_cname != cname or new_sname != sname:
                    if sug_col:
                        conn.execute(
                            f"UPDATE companies SET company_name = ?, {sug_col} = ? WHERE account_id = ? AND company_id = ?",
                            (new_cname, new_sname, acc_id, co_id),
                        )
                    else:
                        conn.execute(
                            "UPDATE companies SET company_name = ? WHERE account_id = ? AND company_id = ?",
                            (new_cname, acc_id, co_id),
                        )
                    companies_cleaned += 1

        if "messages" in existing_tables:
            for r in conn.execute(
                """
                SELECT account_id, message_id, sender_id, kind, body, reply_to
                FROM messages
                WHERE (
                    body LIKE '%<msg%'
                    OR body LIKE '%<appmsg%'
                    OR body LIKE '%<?xml%'
                    OR body LIKE '%<sysmsg%'
                    OR body LIKE '%<voicemsg%'
                    OR body LIKE '%<videomsg%'
                    OR body LIKE '%<emoji%'
                    OR body LIKE '%<location%'
                    OR body LIKE '%<img%'
                    OR body LIKE '%&lt;msgsource&gt;%'
                )
                AND body NOT LIKE '{%}'
                """
            ):
                b_val = str(r["body"] or "")
                if not is_wechat_xml_payload(b_val):
                    continue
                orig_kind = str(r["kind"] or "text").strip() or "text"
                new_kind, new_body, _, svrid = parse_wechat_xml_message(b_val, fallback_kind=orig_kind)
                if not new_kind.strip():
                    new_kind = orig_kind
                sid_val = str(r["sender_id"] or "").strip()
                # Preserve SQLite CHECK((sender_id IS NOT NULL AND length(trim(sender_id))>0) OR (sender_id IS NULL AND kind IN ('system', 'revoke')))
                if not sid_val and new_kind not in ("system", "revoke"):
                    new_kind = orig_kind if orig_kind in ("system", "revoke") else "system"
                new_reply_to = r["reply_to"]
                mid_str = str(r["message_id"] or "")
                if not new_reply_to and svrid and mid_str.startswith("wx-cli:") and ":" in mid_str[7:]:
                    prefix = mid_str.rpartition(":")[0]
                    new_reply_to = f"{prefix}:{svrid}"
                final_body = new_body or ""
                if new_kind == orig_kind and final_body == b_val and new_reply_to == r["reply_to"]:
                    continue
                conn.execute(
                    """INSERT OR IGNORE INTO message_revisions
                       (account_id,message_id,revision,source_revision,sender_id,sent_at,kind,body,reply_to,raw_json)
                       SELECT account_id,
                              message_id,
                              MAX(revision, COALESCE((SELECT MAX(mr.revision) + 1 FROM message_revisions mr WHERE mr.account_id = messages.account_id AND mr.message_id = messages.message_id), revision)),
                              source_revision,sender_id,sent_at,kind,body,reply_to,raw_json
                       FROM messages WHERE account_id=? AND message_id=?""",
                    (r["account_id"], r["message_id"]),
                )
                conn.execute(
                    """UPDATE messages
                       SET revision = MAX(revision + 1, COALESCE((SELECT MAX(mr.revision) + 1 FROM message_revisions mr WHERE mr.account_id = messages.account_id AND mr.message_id = messages.message_id), revision + 1)),
                           kind = ?, body = ?, reply_to = ?
                       WHERE account_id = ? AND message_id = ?""",
                    (new_kind, final_body, new_reply_to, r["account_id"], mid_str),
                )
                messages_cleaned += 1

    return {
        "contacts_cleaned": contacts_cleaned,
        "messages_cleaned": messages_cleaned,
        "conversations_cleaned": conversations_cleaned,
        "companies_cleaned": companies_cleaned,
    }
