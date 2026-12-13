"""Zero-Token deterministic pre-shipment patrol:
1) Admit pure new private-chat friends directly into merchant '新建联' with an icebreak todo
   (strictly excluding 0-message metadata_candidate rooms and buyer/provider names);
2) Seed icebreak todos for newly classified direct-communication merchants (e.g. buyer-pulled docking groups)
   who remain in '新建联' with 0 todos after initial summary;
3) 48h delayed verification todo for unresolved 'unverified_intent' (zero day-cutoff leaks);
4) 6h group freight-inquiry unanswered-by-provider timeout todo + auto-withdraw when answered.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import re
import sqlite3
import uuid

from ..contacts.classifier import is_bot_name
from .company_links import load_company_link_maps, resolve_cluster_conversations
from .context_loader import POST_SHIPMENT_PROVIDER_NOISE_RE, is_closing_ack
from .direct_comm import DOCKING_GROUP_HINT_RE, collect_direct_communications
from .follow_up_rules import clear_presales_ai_todos

INTENT_VERIFY_DELAY_HOURS = 48.0
PROVIDER_TIMEOUT_HOURS = 6.0
ICEBREAK_FOLLOWUP_DELAY_HOURS = 72.0
QUOTE_FOLLOWUP_DELAY_HOURS = 72.0

QUOTE_RESPONSE_RE = re.compile(
    r"(?:元\s*/\s*(?:kg|KG|公斤|方|cbm|CBM)|/\s*(?:kg|KG|公斤|方|cbm|CBM)|报价|单价|普货|带电|包税|海运|班列|卡航|海派|海卡|铁派|时效|截单|开船|发车)",
    re.IGNORECASE,
)

NON_MERCHANT_NAME_RE = re.compile(
    r"(?:国际物流|货代|货运代理|报关行|清关行|供应链物流|海运庄家|空派庄家|专线物流|海外仓|船务|航运|买手|小二|官方运营|平台运营)",
    re.IGNORECASE,
)

GROUP_FREIGHT_INQUIRY_RE = re.compile(
    r"(?:什么价|价格|报价|多少钱|怎么收|运费|海运|班列|卡航|海派|海卡|铁派|铁路|时效|截单|舱位|仓位|渠道|怎么发|能走吗|可走)",
    re.IGNORECASE,
)


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.strip().replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _has_cluster_message_after(
    conn: sqlite3.Connection,
    account_id: str,
    rooms: list[str],
    cluster_ids: list[str],
    after_dt: datetime | None,
) -> bool:
    if after_dt is None or not rooms or not cluster_ids:
        return False
    r_ph = ",".join("?" for _ in rooms)
    c_ph = ",".join("?" for _ in cluster_ids)
    rows = conn.execute(
        f"""
        SELECT sent_at
        FROM messages
        WHERE account_id = ?
          AND conversation_id IN ({r_ph})
          AND sender_id IN ({c_ph})
          AND kind NOT IN ('system', 'revoke')
        ORDER BY sent_at DESC
        LIMIT 15
        """,
        [account_id, *rooms, *cluster_ids],
    ).fetchall()
    return any((dt := _parse_iso(r["sent_at"])) is not None and dt > after_dt for r in rows)


def admit_private_contacts(
    conn: sqlite3.Connection,
    account_id: str,
    *,
    now: datetime | None = None,
) -> dict:
    """0-Token admission of brand-new real private-chat friends (bare friend-verify or short greeting)
    into role='merchant', stage='新建联', plus a deduplicated icebreak suggested todo.
    Contacts with buyer/provider names, docking-group discussions, or multi-message chats are deferred
    to LLM classification with full direct-communication context.
    """
    ref_now = now or datetime.now(timezone.utc)
    now_str = _utc_iso(ref_now)

    member_to_primary, _ = load_company_link_maps(conn, account_id)
    excluded = {
        r[0]
        for r in conn.execute(
            "SELECT contact_id FROM business_scope_overrides WHERE account_id=? AND included=0",
            (account_id,),
        )
    } | set(member_to_primary.keys())

    direct_profiles = collect_direct_communications(conn, account_id)
    if not direct_profiles:
        return {"admitted": 0, "contact_ids": []}

    rows = conn.execute(
        """
        SELECT
            c.contact_id,
            COALESCE(NULLIF(trim(c.remark), ''), NULLIF(trim(c.nickname), ''), c.contact_id) AS display_name
        FROM contacts c
        WHERE c.account_id = ?
          AND c.is_self = 0
          AND c.identity_state = 'active'
          AND c.role = 'unknown'
          AND c.role_locked = 0
        """,
        (account_id,),
    ).fetchall()

    admitted_ids: list[str] = []
    for r in rows:
        cid = r["contact_id"]
        prof = direct_profiles.get(cid)
        if prof is None or not prof.has_real_private_chat or prof.has_group_direct_comm:
            continue
        name = r["display_name"]
        if cid in excluded or is_bot_name(name) or NON_MERCHANT_NAME_RE.search(name):
            continue

        # Defer to LLM if private chat already has substantive conversation (> 1 human msg or > 10 chars)
        if prof.private_human_msg_count >= 2:
            continue

        priv_msgs = [
            (m[0] or "").strip()
            for m in conn.execute(
                """
                SELECT m.body
                FROM messages m
                JOIN conversations conv
                  ON conv.account_id = m.account_id AND conv.conversation_id = m.conversation_id
                WHERE m.account_id = ?
                  AND conv.kind = 'private'
                  AND m.conversation_id IN (
                      SELECT ?
                      UNION
                      SELECT s.conversation_id
                      FROM members s
                      WHERE s.account_id = m.account_id AND s.contact_id = ?
                  )
                  AND m.kind NOT IN ('system', 'revoke')
                  AND trim(COALESCE(m.body, '')) != ''
                LIMIT 3
                """,
                (account_id, cid, cid),
            ).fetchall()
        ]
        if len(priv_msgs) >= 2:
            continue
        if len(priv_msgs) == 1 and (len(priv_msgs[0]) > 10 or GROUP_FREIGHT_INQUIRY_RE.search(priv_msgs[0])):
            continue

        conn.execute(
            """
            UPDATE contacts
            SET role = 'merchant',
                role_source = 'rule',
                role_reason = '私聊新好友待破冰',
                role_classified_at = ?,
                role_version = role_version + 1
            WHERE account_id = ? AND contact_id = ? AND role = 'unknown' AND role_locked = 0
            """,
            (now_str, account_id, cid),
        )
        conn.execute(
            """
            INSERT INTO merchant_cards (
                account_id, contact_id, stage, stage_locked, summary,
                analysis_version, updated_at
            ) VALUES (?, ?, '新建联', 0, '新添加私聊好友，待破冰了解欧区头程需求', 2, ?)
            ON CONFLICT(account_id, contact_id) DO NOTHING
            """,
            (account_id, cid, now_str),
        )
        conn.execute(
            """
            INSERT OR IGNORE INTO merchant_todos (
                todo_id, account_id, contact_id, title, due_date,
                status, source, evidence_msg_id, completion_note, dedupe_key,
                created_at, updated_at
            ) VALUES (?, ?, ?, '新好友破冰：了解欧区头程货品与目的国需求', NULL, 'open', 'ai', NULL, '', ?, ?, ?)
            """,
            (f"td-{uuid.uuid4().hex[:12]}", account_id, cid, f"icebreak:{cid}", now_str, now_str),
        )
        admitted_ids.append(cid)

    if admitted_ids:
        conn.commit()
    return {"admitted": len(admitted_ids), "contact_ids": admitted_ids}


def seed_new_merchant_icebreaks(
    conn: sqlite3.Connection,
    account_id: str,
    contact_ids: list[str] | set[str],
    *,
    now: datetime | None = None,
    commit: bool = True,
) -> dict:
    """Ensure newly classified direct-communication merchants (such as buyer-pulled docking groups)
    who are still in '新建联' with 0 todos and 0 demand entries receive a deduplicated icebreak todo.
    """
    unique_cids = [cid for cid in dict.fromkeys(contact_ids) if cid]
    if not unique_cids:
        return {"seeded": 0, "contact_ids": []}

    ref_now = now or datetime.now(timezone.utc)
    now_str = _utc_iso(ref_now)

    excluded = {
        r[0]
        for r in conn.execute(
            "SELECT contact_id FROM business_scope_overrides WHERE account_id=? AND included=0",
            (account_id,),
        )
    }

    member_to_primary_seed, _ = load_company_link_maps(conn, account_id)
    seeded_ids: list[str] = []
    for cid in unique_cids:
        if cid in excluded or cid in member_to_primary_seed:
            continue
        c_row = conn.execute(
            """
            SELECT role, identity_state, is_self
            FROM contacts
            WHERE account_id = ? AND contact_id = ?
            """,
            (account_id, cid),
        ).fetchone()
        if not c_row or c_row["is_self"] or c_row["identity_state"] != "active" or c_row["role"] != "merchant":
            continue

        conn.execute(
            """
            INSERT INTO merchant_cards (
                account_id, contact_id, stage, stage_locked, summary,
                analysis_version, updated_at
            ) VALUES (?, ?, '新建联', 0, '新建联客户（拉群/直接沟通），待破冰了解欧区头程需求', 2, ?)
            ON CONFLICT(account_id, contact_id) DO NOTHING
            """,
            (account_id, cid, now_str),
        )
        mc = conn.execute(
            "SELECT stage FROM merchant_cards WHERE account_id = ? AND contact_id = ?",
            (account_id, cid),
        ).fetchone()
        if not mc or mc["stage"] != "新建联":
            continue

        has_todo = conn.execute(
            "SELECT 1 FROM merchant_todos WHERE account_id = ? AND contact_id = ? LIMIT 1",
            (account_id, cid),
        ).fetchone()
        if has_todo:
            continue

        has_demand = conn.execute(
            "SELECT 1 FROM merchant_demand_entries WHERE account_id = ? AND contact_id = ? LIMIT 1",
            (account_id, cid),
        ).fetchone()
        if has_demand:
            continue

        cur = conn.execute(
            """
            INSERT OR IGNORE INTO merchant_todos (
                todo_id, account_id, contact_id, title, due_date,
                status, source, evidence_msg_id, completion_note, dedupe_key,
                created_at, updated_at
            ) VALUES (?, ?, ?, '新客破冰：了解欧区头程货品与目的国需求', NULL, 'open', 'ai', NULL, '', ?, ?, ?)
            """,
            (f"td-{uuid.uuid4().hex[:12]}", account_id, cid, f"icebreak:{cid}", now_str, now_str),
        )
        if cur.rowcount > 0:
            seeded_ids.append(cid)

    if seeded_ids and commit:
        conn.commit()
    return {"seeded": len(seeded_ids), "contact_ids": seeded_ids}


def wake_returning_paused_merchants(
    conn: sqlite3.Connection,
    account_id: str,
    *,
    now: datetime | None = None,
    commit: bool = True,
) -> dict[str, int]:
    """Auto-wake '暂缓' primary merchants when a cluster member sends a post-pause head-haul inquiry
    (strictly excluding closing acks like '好的谢谢' and non-business chit-chat).
    """
    ref_now = now or datetime.now(timezone.utc)
    now_str = _utc_iso(ref_now)
    member_to_primary, primary_to_members = load_company_link_maps(conn, account_id)
    excluded_scope = {
        r[0]
        for r in conn.execute(
            "SELECT contact_id FROM business_scope_overrides WHERE account_id=? AND included=0",
            (account_id,),
        )
    }

    paused_rows = conn.execute(
        """
        SELECT mc.contact_id, mc.route_quote, mc.updated_at
        FROM merchant_cards mc
        JOIN contacts c
          ON c.account_id = mc.account_id AND c.contact_id = mc.contact_id
        WHERE mc.account_id = ?
          AND mc.stage = '暂缓'
          AND c.role = 'merchant'
          AND c.is_self = 0
          AND c.identity_state = 'active'
        """,
        (account_id,),
    ).fetchall()

    woken = 0
    for row in paused_rows:
        cid = row["contact_id"]
        if cid in member_to_primary or cid in excluded_scope:
            continue
        paused_at = (row["updated_at"] or "").strip()
        paused_dt = _parse_iso(paused_at)
        if paused_dt is None:
            continue
        cluster_ids = [cid, *primary_to_members.get(cid, [])]
        rooms = list(resolve_cluster_conversations(conn, account_id, cluster_ids))
        if not rooms:
            continue
        c_ph = ",".join("?" for _ in cluster_ids)
        r_ph = ",".join("?" for _ in rooms)
        cand_msgs = conn.execute(
            f"""
            SELECT message_id, sent_at, body
            FROM messages
            WHERE account_id = ?
              AND conversation_id IN ({r_ph})
              AND sender_id IN ({c_ph})
              AND kind IN ('text', 'quote')
              AND trim(COALESCE(body, '')) != ''
            ORDER BY sent_at DESC, message_id DESC
            LIMIT 25
            """,
            [account_id, *rooms, *cluster_ids],
        ).fetchall()
        post_pause_msgs: list[tuple[datetime, sqlite3.Row]] = []
        for m in cand_msgs:
            m_dt = _parse_iso(m["sent_at"])
            if m_dt is not None and m_dt > paused_dt:
                post_pause_msgs.append((m_dt, m))
        post_pause_msgs.sort(key=lambda pair: (pair[0], pair[1]["message_id"]), reverse=True)

        wake_msg = None
        wake_dt: datetime | None = None
        for m_dt, m in post_pause_msgs:
            body = (m["body"] or "").strip()
            if is_closing_ack(body):
                continue
            if GROUP_FREIGHT_INQUIRY_RE.search(body) or DOCKING_GROUP_HINT_RE.search(body):
                wake_msg = m
                wake_dt = m_dt
                break
        if wake_msg is None or wake_dt is None:
            continue

        body_clean = re.sub(r"\s+", " ", (wake_msg["body"] or "").strip())
        next_stage = (
            "报价促单"
            if (GROUP_FREIGHT_INQUIRY_RE.search(body_clean) or (row["route_quote"] or "").strip())
            else "需求沟通"
        )
        eff_updated = _utc_iso(max(ref_now, wake_dt))
        conn.execute(
            """
            UPDATE merchant_cards
            SET stage = ?,
                stage_locked = 0,
                updated_at = ?
            WHERE account_id = ? AND contact_id = ?
            """,
            (next_stage, eff_updated, account_id, cid),
        )
        conn.execute(
            """
            INSERT OR IGNORE INTO merchant_todos (
                todo_id, account_id, contact_id, title, due_date,
                status, source, evidence_msg_id, completion_note, dedupe_key,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, NULL, 'open', 'ai', ?, '', ?, ?, ?)
            """,
            (
                f"td-{uuid.uuid4().hex[:12]}",
                account_id,
                cid,
                f"暂缓客户重新询盘：{body_clean[:32]}",
                wake_msg["message_id"],
                f"paused_wakeup:{wake_msg['message_id']}",
                now_str,
                now_str,
            ),
        )
        woken += 1

    if woken and commit:
        conn.commit()
    return {"woken": woken}


def run_preshipment_patrol(
    conn: sqlite3.Connection,
    account_id: str,
    *,
    now: datetime | None = None,
) -> dict[str, int]:
    """Run 0-Token deterministic patrol (direct-to-open, skipping '已下单' / '暂缓'):
    1) Merge 48h+ unverified_intent rows into at most 1 open verify_intent:* todo per merchant in ('报价促单', '已下单');
    2) Auto-withdraw open/suggested AI provider_timeout:* todos once answered;
    3) Create direct-open provider_timeout:* todos for group freight inquiries unanswered >= 6h.
    """
    ref_now = now or datetime.now(timezone.utc)
    now_str = _utc_iso(ref_now)

    wake_res = wake_returning_paused_merchants(conn, account_id, now=ref_now, commit=False)
    paused_woken = wake_res["woken"]

    member_to_primary, primary_to_members = load_company_link_maps(conn, account_id)
    for sec_id in member_to_primary:
        clear_presales_ai_todos(conn, account_id, sec_id)

    paused_only = {
        r[0]
        for r in conn.execute(
            "SELECT contact_id FROM merchant_cards WHERE account_id=? AND stage = '暂缓'",
            (account_id,),
        )
    }
    muted_or_ordered = {
        r[0]
        for r in conn.execute(
            "SELECT contact_id FROM merchant_cards WHERE account_id=? AND stage IN ('已下单', '暂缓')",
            (account_id,),
        )
    }
    excluded_scope = {
        r[0]
        for r in conn.execute(
            "SELECT contact_id FROM business_scope_overrides WHERE account_id=? AND included=0",
            (account_id,),
        )
    }
    skip_for_intents = paused_only | excluded_scope
    skip_merchants = muted_or_ordered | excluded_scope

    # --- 1. 48h Unverified Intent Patrol (covers '报价促单' and '已下单' repurchase intents, merged 1-per-company) ---
    intent_todos_created = 0
    intents = conn.execute(
        """
        SELECT d.entry_id,
               COALESCE(cl.primary_contact_id, d.contact_id) AS owner_cid,
               d.contact_id,
               d.event_date, d.summary, d.evidence_msg_ids, d.dedupe_key, d.created_at
        FROM merchant_demand_entries d
        LEFT JOIN merchant_company_links cl
          ON cl.account_id = d.account_id AND cl.member_contact_id = d.contact_id
        JOIN contacts c
          ON c.account_id = d.account_id AND c.contact_id = COALESCE(cl.primary_contact_id, d.contact_id)
        JOIN merchant_cards mc
          ON mc.account_id = d.account_id AND mc.contact_id = COALESCE(cl.primary_contact_id, d.contact_id)
        WHERE d.account_id = ?
          AND d.order_status = 'unverified_intent'
          AND d.category = '备货意向'
          AND mc.stage IN ('报价促单', '已下单')
          AND c.role = 'merchant' AND c.is_self = 0 AND c.identity_state = 'active'
        ORDER BY d.event_date DESC, d.created_at DESC, d.entry_id DESC
        """,
        (account_id,),
    ).fetchall()

    qualifying_by_cid: dict[str, list[tuple[sqlite3.Row, str | None]]] = {}
    for row in intents:
        cid = row["owner_cid"]
        if cid in skip_for_intents:
            continue
        ev_ids: list[str] = []
        if row["evidence_msg_ids"]:
            try:
                parsed_ev = json.loads(row["evidence_msg_ids"])
                if isinstance(parsed_ev, list):
                    ev_ids = [x for x in parsed_ev if isinstance(x, str)]
            except (ValueError, TypeError):
                ev_ids = []

        anchor_dt: datetime | None = None
        if ev_ids:
            m_row = conn.execute(
                "SELECT sent_at FROM messages WHERE account_id=? AND message_id=?",
                (account_id, ev_ids[0]),
            ).fetchone()
            if m_row:
                anchor_dt = _parse_iso(m_row["sent_at"])
        if anchor_dt is None:
            anchor_dt = _parse_iso(row["created_at"]) or _parse_iso(f"{row['event_date']}T00:00:00Z")
        if anchor_dt is None:
            continue

        age_hours = (ref_now - anchor_dt).total_seconds() / 3600.0
        if age_hours < INTENT_VERIFY_DELAY_HOURS:
            continue

        cluster_ids = [cid, *primary_to_members.get(cid, [])]
        c_ph = ",".join("?" for _ in cluster_ids)
        has_later_order = conn.execute(
            f"""
            SELECT 1 FROM merchant_demand_entries
            WHERE account_id = ? AND contact_id IN ({c_ph})
              AND order_status = 'ordered' AND order_no != ''
              AND event_date >= ?
            LIMIT 1
            """,
            [account_id, *cluster_ids, row["event_date"]],
        ).fetchone()
        if has_later_order:
            continue

        qualifying_by_cid.setdefault(cid, []).append((row, ev_ids[0] if ev_ids else None))

    intent_todos_cleaned = 0
    if qualifying_by_cid:
        q_placeholders = ",".join("?" for _ in qualifying_by_cid)
        cur_clean = conn.execute(
            f"""
            DELETE FROM merchant_todos
            WHERE account_id = ?
              AND status IN ('open', 'suggested')
              AND source = 'ai'
              AND COALESCE(dedupe_key, '') LIKE 'verify_intent:%'
              AND contact_id NOT IN ({q_placeholders})
            """,
            [account_id, *qualifying_by_cid.keys()],
        )
        intent_todos_cleaned += int(cur_clean.rowcount or 0)
    else:
        cur_clean = conn.execute(
            """
            DELETE FROM merchant_todos
            WHERE account_id = ?
              AND status IN ('open', 'suggested')
              AND source = 'ai'
              AND COALESCE(dedupe_key, '') LIKE 'verify_intent:%'
            """,
            (account_id,),
        )
        intent_todos_cleaned += int(cur_clean.rowcount or 0)

    for cid, group in qualifying_by_cid.items():
        cluster_ids = [cid, *primary_to_members.get(cid, [])]
        c_ph = ",".join("?" for _ in cluster_ids)
        latest_row, latest_ev_id = group[0]
        target_key = f"verify_intent:{latest_row['dedupe_key']}"
        summary_clean = (latest_row["summary"] or "").strip()
        if len(group) == 1:
            merged_title = f"核实平台未下单：{summary_clean[:35]}"
        else:
            merged_title = f"核实平台未下单（共{len(group)}批）：{summary_clean[:30]}"

        existing_vi = conn.execute(
            f"""
            SELECT todo_id, title, status, source, dedupe_key
            FROM merchant_todos
            WHERE account_id = ?
              AND contact_id IN ({c_ph})
              AND COALESCE(dedupe_key, '') LIKE 'verify_intent:%'
            ORDER BY created_at DESC, todo_id DESC
            """,
            [account_id, *cluster_ids],
        ).fetchall()
        active_vi = [r for r in existing_vi if r["status"] in {"open", "suggested"} and r["source"] == "ai"]

        dismissed_mids = {
            r[0]
            for r in conn.execute(
                f"""
                SELECT evidence_msg_id
                FROM merchant_todos
                WHERE account_id = ?
                  AND contact_id IN ({c_ph})
                  AND evidence_msg_id IS NOT NULL
                  AND (status IN ('dismissed', 'done') OR (status = 'open' AND source = 'manual'))
                """,
                [account_id, *cluster_ids],
            ).fetchall()
        }
        if (latest_ev_id and latest_ev_id in dismissed_mids) or any(
            r["dedupe_key"] == target_key and (r["status"] in {"done", "dismissed"} or r["source"] == "manual")
            for r in existing_vi
        ):
            for stale in active_vi:
                conn.execute("DELETE FROM merchant_todos WHERE todo_id = ?", (stale["todo_id"],))
                intent_todos_cleaned += 1
            continue
        if active_vi:
            keep = active_vi[0]
            for extra in active_vi[1:]:
                conn.execute("DELETE FROM merchant_todos WHERE todo_id = ?", (extra["todo_id"],))
            if keep["dedupe_key"] != target_key or keep["title"] != merged_title or keep["status"] != "open":
                key_changed = keep["dedupe_key"] != target_key
                conn.execute(
                    """
                    UPDATE merchant_todos
                    SET title = ?, status = 'open', evidence_msg_id = ?, dedupe_key = ?, updated_at = ?
                    WHERE todo_id = ?
                    """,
                    (merged_title, latest_ev_id, target_key, now_str, keep["todo_id"]),
                )
                if key_changed:
                    intent_todos_created += 1
        else:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO merchant_todos (
                    todo_id, account_id, contact_id, title, due_date,
                    status, source, evidence_msg_id, completion_note, dedupe_key,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, NULL, 'open', 'ai', ?, '', ?, ?, ?)
                """,
                (
                    f"td-{uuid.uuid4().hex[:12]}",
                    account_id,
                    cid,
                    merged_title,
                    latest_ev_id,
                    target_key,
                    now_str,
                    now_str,
                ),
            )
            if cur.rowcount > 0:
                intent_todos_created += 1

    # --- 2. Auto-withdraw answered open/suggested AI provider_timeout:* todos ---
    responder_ids: set[str] = set()
    bot_ids: set[str] = set()
    active_merchants: set[str] = set()
    all_merchant_primaries: set[str] = set()
    for r in conn.execute(
        """
        SELECT contact_id, is_self, role, identity_state,
               COALESCE(NULLIF(trim(remark),''), NULLIF(trim(nickname),''), '') AS display_name
        FROM contacts
        WHERE account_id = ?
        """,
        (account_id,),
    ):
        cid = r["contact_id"]
        if r["is_self"]:
            responder_ids.add(cid)
        elif is_bot_name(r["display_name"]):
            bot_ids.add(cid)
        elif r["role"] in {"provider", "platform"}:
            responder_ids.add(cid)
        elif (
            r["role"] == "merchant"
            and r["identity_state"] == "active"
            and cid not in member_to_primary
            and cid not in excluded_scope
        ):
            all_merchant_primaries.add(cid)
            if cid not in skip_merchants:
                active_merchants.add(cid)

    provider_timeout_todos_withdrawn = 0
    existing_timeouts = conn.execute(
        """
        SELECT todo_id, contact_id, evidence_msg_id
        FROM merchant_todos
        WHERE account_id = ?
          AND status IN ('open', 'suggested')
          AND source = 'ai'
          AND COALESCE(dedupe_key, '') LIKE 'provider_timeout:%'
        """,
        (account_id,),
    ).fetchall()

    for td in existing_timeouts:
        ev_mid = td["evidence_msg_id"]
        if not ev_mid:
            continue
        q_msg = conn.execute(
            "SELECT conversation_id, sent_at FROM messages WHERE account_id=? AND message_id=?",
            (account_id, ev_mid),
        ).fetchone()
        q_dt = _parse_iso(q_msg["sent_at"]) if q_msg else None
        if not q_msg or q_dt is None:
            continue
        replies = conn.execute(
            """
            SELECT sender_id, sent_at, body
            FROM messages
            WHERE account_id = ?
              AND conversation_id = ?
              AND kind NOT IN ('system', 'revoke')
            ORDER BY sent_at DESC
            LIMIT 40
            """,
            (account_id, q_msg["conversation_id"]),
        ).fetchall()
        answered = any(
            (rep_dt := _parse_iso(rep["sent_at"])) is not None
            and rep_dt > q_dt
            and (rep["sender_id"] in responder_ids)
            and (rep["sender_id"] not in bot_ids)
            and not POST_SHIPMENT_PROVIDER_NOISE_RE.search(rep["body"] or "")
            for rep in replies
        )
        if answered:
            conn.execute(
                "DELETE FROM merchant_todos WHERE todo_id = ? AND status IN ('open', 'suggested') AND source = 'ai'",
                (td["todo_id"],),
            )
            provider_timeout_todos_withdrawn += 1

    # --- 3. 6h Group Freight Inquiry Unanswered Patrol ---
    provider_timeout_todos_created = 0
    group_rows = conn.execute(
        """
        SELECT s.conversation_id, s.contact_id
        FROM members s
        JOIN conversations conv
          ON conv.account_id = s.account_id AND conv.conversation_id = s.conversation_id
        WHERE s.account_id = ? AND conv.kind = 'group'
        """,
        (account_id,),
    ).fetchall()

    groups_by_merchant: dict[str, list[str]] = {}
    merchant_owners_by_group: dict[str, set[str]] = {}
    group_room_ids: set[str] = set()
    for gr in group_rows:
        conv_id = gr["conversation_id"]
        group_room_ids.add(conv_id)
        owner_cid = member_to_primary.get(gr["contact_id"], gr["contact_id"])
        if owner_cid in all_merchant_primaries:
            merchant_owners_by_group.setdefault(conv_id, set()).add(owner_cid)
        if owner_cid in active_merchants:
            rooms = groups_by_merchant.setdefault(owner_cid, [])
            if conv_id not in rooms:
                rooms.append(conv_id)

    for cid, room_ids in groups_by_merchant.items():
        cluster_ids = [cid, *primary_to_members.get(cid, [])]
        c_ph = ",".join("?" for _ in cluster_ids)
        for room_id in room_ids:
            last_m = conn.execute(
                f"""
                SELECT message_id, sent_at, body
                FROM messages
                WHERE account_id = ?
                  AND conversation_id = ?
                  AND sender_id IN ({c_ph})
                  AND kind IN ('text', 'quote')
                  AND trim(COALESCE(body, '')) != ''
                ORDER BY sent_at DESC, message_id DESC
                LIMIT 1
                """,
                [account_id, room_id, *cluster_ids],
            ).fetchone()
            if not last_m:
                continue
            body = (last_m["body"] or "").strip()
            if is_closing_ack(body) or not GROUP_FREIGHT_INQUIRY_RE.search(body):
                continue
            sent_dt = _parse_iso(last_m["sent_at"])
            if sent_dt is None:
                continue
            elapsed_h = (ref_now - sent_dt).total_seconds() / 3600.0
            if elapsed_h < PROVIDER_TIMEOUT_HOURS:
                continue

            after_rows = conn.execute(
                """
                SELECT sender_id, sent_at, body
                FROM messages
                WHERE account_id = ?
                  AND conversation_id = ?
                  AND kind NOT IN ('system', 'revoke')
                ORDER BY sent_at DESC
                LIMIT 40
                """,
                (account_id, room_id),
            ).fetchall()
            answered = any(
                (ar_dt := _parse_iso(ar["sent_at"])) is not None
                and ar_dt > sent_dt
                and (ar["sender_id"] in responder_ids)
                and (ar["sender_id"] not in bot_ids)
                and not POST_SHIPMENT_PROVIDER_NOISE_RE.search(ar["body"] or "")
                for ar in after_rows
            )
            if answered:
                continue

            timeout_key = f"provider_timeout:{last_m['message_id']}"
            already_tracked = conn.execute(
                f"""
                SELECT 1
                FROM merchant_todos
                WHERE account_id = ?
                  AND contact_id IN ({c_ph})
                  AND (
                      dedupe_key = ?
                      OR (
                          evidence_msg_id = ?
                          AND (status IN ('dismissed', 'done') OR (status = 'open' AND source = 'manual'))
                      )
                  )
                LIMIT 1
                """,
                [account_id, *cluster_ids, timeout_key, last_m["message_id"]],
            ).fetchone()
            if already_tracked:
                continue

            snippet = re.sub(r"\s+", " ", body)[:30]
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO merchant_todos (
                    todo_id, account_id, contact_id, title, due_date,
                    status, source, evidence_msg_id, completion_note, dedupe_key,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, NULL, 'open', 'ai', ?, '', ?, ?, ?)
                """,
                (
                    f"td-{uuid.uuid4().hex[:12]}",
                    account_id,
                    cid,
                    f"催服务商响应：{snippet}",
                    last_m["message_id"],
                    timeout_key,
                    now_str,
                    now_str,
                ),
            )
            if cur.rowcount > 0:
                provider_timeout_todos_created += 1

    # --- 4. 72h Single-Shot Secondary Icebreak Patrol ('新建联') + Auto-Withdraw on Reply ---
    icebreak_followups_created = 0
    open_ice_fups = conn.execute(
        """
        SELECT todo_id, contact_id, created_at
        FROM merchant_todos
        WHERE account_id = ?
          AND status IN ('open', 'suggested')
          AND source = 'ai'
          AND COALESCE(dedupe_key, '') LIKE 'icebreak_followup:%'
        """,
        (account_id,),
    ).fetchall()
    for td in open_ice_fups:
        owner_cid = member_to_primary.get(td["contact_id"], td["contact_id"])
        cluster_ids = [owner_cid, *primary_to_members.get(owner_cid, [])]
        rooms = list(resolve_cluster_conversations(conn, account_id, cluster_ids))
        if not rooms:
            continue
        if _has_cluster_message_after(conn, account_id, rooms, cluster_ids, _parse_iso(td["created_at"])):
            conn.execute("DELETE FROM merchant_todos WHERE todo_id = ?", (td["todo_id"],))

    ice_cards = conn.execute(
        """
        SELECT mc.contact_id, mc.next_follow_up_at, mc.last_followed_at
        FROM merchant_cards mc
        JOIN contacts c
          ON c.account_id = mc.account_id AND c.contact_id = mc.contact_id
        WHERE mc.account_id = ?
          AND mc.stage = '新建联'
          AND c.role = 'merchant' AND c.is_self = 0 AND c.identity_state = 'active'
        """,
        (account_id,),
    ).fetchall()
    for ic in ice_cards:
        cid = ic["contact_id"]
        if cid in skip_merchants or cid in member_to_primary:
            continue
        if (ic["next_follow_up_at"] or "").strip():
            continue
        cluster_ids = [cid, *primary_to_members.get(cid, [])]
        c_ph = ",".join("?" for _ in cluster_ids)
        has_active_td = conn.execute(
            f"""
            SELECT 1 FROM merchant_todos
            WHERE account_id = ?
              AND contact_id IN ({c_ph})
              AND status IN ('open', 'suggested')
              AND COALESCE(dedupe_key, '') NOT LIKE 'campaign:%'
            LIMIT 1
            """,
            [account_id, *cluster_ids],
        ).fetchone()
        if has_active_td:
            continue
        fup_key = f"icebreak_followup:{cid}"
        already_fup = conn.execute(
            f"SELECT 1 FROM merchant_todos WHERE account_id=? AND contact_id IN ({c_ph}) AND dedupe_key=? LIMIT 1",
            [account_id, *cluster_ids, fup_key],
        ).fetchone()
        if already_fup:
            continue
        done_ice = conn.execute(
            f"""
            SELECT COALESCE(completed_at, updated_at, created_at) AS anchor_ts
            FROM merchant_todos
            WHERE account_id = ?
              AND contact_id IN ({c_ph})
              AND COALESCE(dedupe_key, '') LIKE 'icebreak:%'
              AND status IN ('done', 'dismissed')
            ORDER BY anchor_ts DESC
            LIMIT 1
            """,
            [account_id, *cluster_ids],
        ).fetchone()
        anchor_str = (done_ice["anchor_ts"] if done_ice else None) or ic["last_followed_at"]
        anchor_dt = _parse_iso(anchor_str)
        if anchor_dt is None:
            continue
        if (ref_now - anchor_dt).total_seconds() / 3600.0 < ICEBREAK_FOLLOWUP_DELAY_HOURS:
            continue
        rooms = list(resolve_cluster_conversations(conn, account_id, cluster_ids))
        if rooms and _has_cluster_message_after(conn, account_id, rooms, cluster_ids, anchor_dt):
            continue
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO merchant_todos (
                todo_id, account_id, contact_id, title, due_date,
                status, source, evidence_msg_id, completion_note, dedupe_key,
                created_at, updated_at
            ) VALUES (?, ?, ?, '二次破冰：跟进确认是否有欧区头程备货计划', NULL, 'open', 'ai', NULL, '', ?, ?, ?)
            """,
            (f"td-{uuid.uuid4().hex[:12]}", account_id, cid, fup_key, now_str, now_str),
        )
        if cur.rowcount > 0:
            icebreak_followups_created += 1

    # --- 5. 72h Single-Shot Post-Quote Follow-up Patrol ('报价促单') + Auto-Withdraw on Reply ---
    quote_followups_created = 0
    open_quote_fups = conn.execute(
        """
        SELECT todo_id, contact_id, evidence_msg_id, created_at
        FROM merchant_todos
        WHERE account_id = ?
          AND status IN ('open', 'suggested')
          AND source = 'ai'
          AND COALESCE(dedupe_key, '') LIKE 'quote_followup:%'
        """,
        (account_id,),
    ).fetchall()
    for td in open_quote_fups:
        owner_cid = member_to_primary.get(td["contact_id"], td["contact_id"])
        cluster_ids = [owner_cid, *primary_to_members.get(owner_cid, [])]
        rooms = list(resolve_cluster_conversations(conn, account_id, cluster_ids))
        if not rooms:
            continue
        anchor_sent_at = td["created_at"]
        if td["evidence_msg_id"]:
            qm = conn.execute(
                "SELECT sent_at FROM messages WHERE account_id=? AND message_id=?",
                (account_id, td["evidence_msg_id"]),
            ).fetchone()
            if qm and qm["sent_at"]:
                anchor_sent_at = qm["sent_at"]
        if _has_cluster_message_after(conn, account_id, rooms, cluster_ids, _parse_iso(anchor_sent_at)):
            conn.execute("DELETE FROM merchant_todos WHERE todo_id = ?", (td["todo_id"],))

    quote_cards = conn.execute(
        """
        SELECT mc.contact_id, mc.next_follow_up_at, mc.last_followed_at
        FROM merchant_cards mc
        JOIN contacts c
          ON c.account_id = mc.account_id AND c.contact_id = mc.contact_id
        WHERE mc.account_id = ?
          AND mc.stage = '报价促单'
          AND c.role = 'merchant' AND c.is_self = 0 AND c.identity_state = 'active'
        """,
        (account_id,),
    ).fetchall()
    valid_responders = responder_ids - bot_ids
    if valid_responders:
        resp_ph = ",".join("?" for _ in valid_responders)
        for qc in quote_cards:
            cid = qc["contact_id"]
            if cid in skip_merchants or cid in member_to_primary:
                continue
            if (qc["next_follow_up_at"] or "").strip():
                continue
            cluster_ids = [cid, *primary_to_members.get(cid, [])]
            cluster_id_set = set(cluster_ids)
            c_ph = ",".join("?" for _ in cluster_ids)
            has_active_td = conn.execute(
                f"""
                SELECT 1 FROM merchant_todos
                WHERE account_id = ?
                  AND contact_id IN ({c_ph})
                  AND status IN ('open', 'suggested')
                  AND COALESCE(dedupe_key, '') NOT LIKE 'campaign:%'
                LIMIT 1
                """,
                [account_id, *cluster_ids],
            ).fetchone()
            if has_active_td:
                continue
            has_unv_intent = conn.execute(
                f"SELECT 1 FROM merchant_demand_entries WHERE account_id=? AND contact_id IN ({c_ph}) AND order_status='unverified_intent' AND category='备货意向' LIMIT 1",
                [account_id, *cluster_ids],
            ).fetchone()
            if has_unv_intent:
                continue
            rooms = list(resolve_cluster_conversations(conn, account_id, cluster_ids))
            if not rooms:
                continue
            r_ph = ",".join("?" for _ in rooms)
            raw_cand_quotes = conn.execute(
                f"""
                SELECT message_id, conversation_id, sent_at, body, reply_to
                FROM messages
                WHERE account_id = ?
                  AND conversation_id IN ({r_ph})
                  AND sender_id IN ({resp_ph})
                  AND kind IN ('text', 'quote')
                  AND trim(COALESCE(body, '')) != ''
                ORDER BY sent_at DESC, message_id DESC
                LIMIT 20
                """,
                [account_id, *rooms, *valid_responders],
            ).fetchall()
            cand_quotes = sorted(
                raw_cand_quotes,
                key=lambda r: (_parse_iso(r["sent_at"]) or datetime.min.replace(tzinfo=timezone.utc), r["message_id"]),
                reverse=True,
            )
            latest_quote = None
            q_dt: datetime | None = None
            for qm in cand_quotes:
                qm_dt = _parse_iso(qm["sent_at"])
                if qm_dt is None:
                    continue
                qbody = (qm["body"] or "").strip()
                if is_closing_ack(qbody) or POST_SHIPMENT_PROVIDER_NOISE_RE.search(qbody):
                    continue
                if not QUOTE_RESPONSE_RE.search(qbody):
                    continue
                conv_id = qm["conversation_id"]
                if conv_id in group_room_ids or conv_id.endswith("@chatroom"):
                    if len(merchant_owners_by_group.get(conv_id, set())) >= 2:
                        matched_target = False
                        rep_to = (qm["reply_to"] or "").strip()
                        if rep_to:
                            target_row = conn.execute(
                                "SELECT sender_id FROM messages WHERE account_id=? AND message_id=?",
                                (account_id, rep_to),
                            ).fetchone()
                            if target_row and target_row["sender_id"] in cluster_id_set:
                                matched_target = True
                        else:
                            recent_grp_msgs = conn.execute(
                                """
                                SELECT sender_id, sent_at, body
                                FROM messages
                                WHERE account_id = ?
                                  AND conversation_id = ?
                                  AND kind IN ('text', 'quote')
                                  AND trim(COALESCE(body, '')) != ''
                                ORDER BY sent_at DESC, message_id DESC
                                LIMIT 30
                                """,
                                (account_id, conv_id),
                            ).fetchall()
                            prior_inquiries: list[tuple[datetime, str]] = []
                            for gm in recent_grp_msgs:
                                gm_dt = _parse_iso(gm["sent_at"])
                                if gm_dt is None or gm_dt > qm_dt or (qm_dt - gm_dt).total_seconds() > 14400:
                                    continue
                                g_sender = gm["sender_id"] or ""
                                g_owner = member_to_primary.get(g_sender, g_sender)
                                if g_owner in all_merchant_primaries and GROUP_FREIGHT_INQUIRY_RE.search(gm["body"] or ""):
                                    prior_inquiries.append((gm_dt, g_owner))
                            if prior_inquiries:
                                prior_inquiries.sort(key=lambda x: x[0], reverse=True)
                                if prior_inquiries[0][1] == cid:
                                    matched_target = True
                        if not matched_target:
                            continue
                    else:
                        part_rows = conn.execute(
                            f"""
                            SELECT sent_at FROM messages
                            WHERE account_id = ?
                              AND conversation_id = ?
                              AND sender_id IN ({c_ph})
                              AND kind NOT IN ('system', 'revoke')
                            ORDER BY sent_at DESC
                            LIMIT 15
                            """,
                            [account_id, conv_id, *cluster_ids],
                        ).fetchall()
                        if not any((dt := _parse_iso(pr["sent_at"])) is not None and dt <= qm_dt for pr in part_rows):
                            continue
                latest_quote = qm
                q_dt = qm_dt
                break
            if latest_quote is None or q_dt is None:
                continue
            if (ref_now - q_dt).total_seconds() / 3600.0 < QUOTE_FOLLOWUP_DELAY_HOURS:
                continue
            lf_dt = _parse_iso(qc["last_followed_at"])
            if lf_dt is not None and lf_dt >= q_dt:
                continue
            if _has_cluster_message_after(conn, account_id, rooms, cluster_ids, q_dt):
                continue
            qf_key = f"quote_followup:{latest_quote['message_id']}"
            already_qf = conn.execute(
                f"""
                SELECT 1 FROM merchant_todos
                WHERE account_id = ?
                  AND contact_id IN ({c_ph})
                  AND (dedupe_key = ? OR (evidence_msg_id = ? AND status IN ('done', 'dismissed')))
                LIMIT 1
                """,
                [account_id, *cluster_ids, qf_key, latest_quote["message_id"]],
            ).fetchone()
            if already_qf:
                continue
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO merchant_todos (
                    todo_id, account_id, contact_id, title, due_date,
                    status, source, evidence_msg_id, completion_note, dedupe_key,
                    created_at, updated_at
                ) VALUES (?, ?, ?, '报价跟进：了解价格反馈与近期出货安排', NULL, 'open', 'ai', ?, '', ?, ?, ?)
                """,
                (
                    f"td-{uuid.uuid4().hex[:12]}",
                    account_id,
                    cid,
                    latest_quote["message_id"],
                    qf_key,
                    now_str,
                    now_str,
                ),
            )
            if cur.rowcount > 0:
                quote_followups_created += 1

    conn.commit()
    return {
        "paused_woken": paused_woken,
        "intent_todos_created": intent_todos_created,
        "provider_timeout_todos_created": provider_timeout_todos_created,
        "provider_timeout_todos_withdrawn": provider_timeout_todos_withdrawn,
        "icebreak_followups_created": icebreak_followups_created,
        "quote_followups_created": quote_followups_created,
    }
