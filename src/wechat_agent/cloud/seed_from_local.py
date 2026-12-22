"""One-click seed migration from a single-operator macOS `archive.sqlite3` into Cloud Server Edition (`cloud_shared`)."""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote
import uuid

from ..storage.db import migrate, open_db
from ..v2.company_links import atomic_transaction
from ..v2.memory_ledger import bootstrap_company_memory_doc, normalize_topic_key
from .regions import CLOUD_SHARED_ACCOUNT_ID, RegionCode, normalize_region


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _normalize_private_conv_id(collector_wxid: str, peer_wxid: str) -> str:
    if peer_wxid.startswith("priv:"):
        return peer_wxid
    return f"priv:{collector_wxid}:{peer_wxid}"


def _remap_message_id(raw_msg_id: str, old_conv_id: str, new_conv_id: str) -> str:
    if old_conv_id == new_conv_id:
        return raw_msg_id
    enc_old = quote(old_conv_id, safe="")
    enc_new = quote(new_conv_id, safe="")
    prefix_plain = f"wx-cli:{old_conv_id}:"
    prefix_enc = f"wx-cli:{enc_old}:"
    if raw_msg_id.startswith(prefix_plain):
        return f"wx-cli:{new_conv_id}:{raw_msg_id[len(prefix_plain):]}"
    if raw_msg_id.startswith(prefix_enc):
        return f"wx-cli:{enc_new}:{raw_msg_id[len(prefix_enc):]}"
    return f"{new_conv_id}:{raw_msg_id}"


def seed_cloud_from_local_sqlite(
    local_db_path: Path,
    cloud_db_path: Path,
    *,
    source_account_id: str,
    owner_user_id: str | None = None,
    region: RegionCode = "eu",
) -> dict[str, int]:
    """Import curated contacts, private/group conversations, messages, companies, shipments, shops, todos,
    and blacklist entries from a local single-user SQLite DB into the shared cloud DB (`cloud_shared`).
    """
    reg = normalize_region(region)
    now = _utc_now()
    src_acc = source_account_id.strip()
    if not src_acc:
        raise ValueError("source_account_id_required")

    with closing(open_db(local_db_path)) as lconn, closing(open_db(cloud_db_path)) as cconn:
        migrate(lconn)
        migrate(cconn)

        src_acc_row = lconn.execute(
            "SELECT display_name FROM accounts WHERE account_id = ?",
            (src_acc,),
        ).fetchone()
        operator_name = (str(src_acc_row["display_name"] or "").strip() if src_acc_row else "") or src_acc

        purged_ids = {
            str(r["contact_id"])
            for r in lconn.execute(
                "SELECT contact_id FROM purged_contacts WHERE account_id = ?",
                (src_acc,),
            ).fetchall()
            if r["contact_id"]
        }

        contacts_imported = 0
        conversations_imported = 0
        messages_imported = 0
        companies_imported = 0
        blacklist_imported = 0
        msg_id_map: dict[str, str] = {}

        with atomic_transaction(cconn):
            cconn.execute(
                """
                INSERT INTO accounts (account_id, display_name, created_at)
                VALUES (?, 'Cloud Shared Pool', ?)
                ON CONFLICT(account_id) DO NOTHING
                """,
                (CLOUD_SHARED_ACCOUNT_ID, now),
            )

            # Ensure owner_user_id exists in cloud_users if specified and not yet created
            eff_owner: str | None = (owner_user_id or "").strip() or None
            if eff_owner:
                u_exists = cconn.execute(
                    "SELECT 1 FROM cloud_users WHERE user_id = ?",
                    (eff_owner,),
                ).fetchone()
                if u_exists is None:
                    cconn.execute(
                        """
                        INSERT INTO cloud_users (
                            user_id, username, password_hash, display_name, role, allowed_regions_json, active, created_at, updated_at
                        ) VALUES (?, ?, 'bootstrap_pending', ?, 'admin', '["eu","us"]', 1, ?, ?)
                        """,
                        (eff_owner, eff_owner, operator_name, now, now),
                    )

            cconn.execute(
                """
                INSERT INTO collector_accounts (
                    collector_wxid, display_name, owner_user_id, default_region, enabled, created_at, updated_at
                ) VALUES (?, ?, ?, ?, 1, ?, ?)
                ON CONFLICT(collector_wxid) DO UPDATE SET
                    display_name = COALESCE(NULLIF(collector_accounts.display_name, ''), excluded.display_name),
                    owner_user_id = COALESCE(collector_accounts.owner_user_id, excluded.owner_user_id),
                    updated_at = excluded.updated_at
                """,
                (src_acc, operator_name, eff_owner, reg, now, now),
            )

            # 1. Import purged_contacts into cloud sync_blacklist so collectors never upload them
            for pid in sorted(purged_ids):
                existing_bl = cconn.execute(
                    "SELECT 1 FROM sync_blacklist WHERE target_type = 'contact' AND target_id = ? AND active = 1",
                    (pid,),
                ).fetchone()
                if existing_bl is None:
                    cconn.execute(
                        """
                        INSERT INTO sync_blacklist (
                            entry_id, target_type, target_id, scope_collector_wxid, active, reason, updated_by, created_at, updated_at
                        ) VALUES (?, 'contact', ?, '*', 1, 'local_seed_purged', ?, ?, ?)
                        """,
                        (f"bl_{uuid.uuid4().hex[:12]}", pid, eff_owner or "seed", now, now),
                    )
                    blacklist_imported += 1

            # 2. Import contacts (excluding purged_ids; operator's own wxid becomes platform internal contact)
            l_contacts = lconn.execute(
                "SELECT * FROM contacts WHERE account_id = ?",
                (src_acc,),
            ).fetchall()
            l_c_keys = set(l_contacts[0].keys()) if l_contacts else set()
            for cr in l_contacts:
                cid = str(cr["contact_id"])
                if cid in purged_ids:
                    continue
                is_op_self = bool(cr["is_self"]) or cid == src_acc
                role = "platform" if is_op_self else str(cr["role"] or "unknown")
                role_locked = 1 if is_op_self else int(cr["role_locked"] if "role_locked" in l_c_keys else 0)
                remark = str(cr["remark"] or "").strip()
                nickname = str(cr["nickname"] or "").strip()
                custom_remark = str(cr["custom_remark"] or "").strip() if "custom_remark" in l_c_keys else ""
                contact_note = str(cr["contact_note"] or "").strip() if "contact_note" in l_c_keys else ""

                cconn.execute(
                    """
                    INSERT INTO contacts (
                        account_id, contact_id, remark, custom_remark, nickname, is_self,
                        role, role_locked, role_source, contact_note, identity_state
                    ) VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?, ?, 'active')
                    ON CONFLICT(account_id, contact_id) DO UPDATE SET
                        remark = CASE WHEN excluded.remark != '' THEN excluded.remark ELSE contacts.remark END,
                        custom_remark = CASE WHEN excluded.custom_remark != '' THEN excluded.custom_remark ELSE contacts.custom_remark END,
                        nickname = CASE WHEN excluded.nickname != '' THEN excluded.nickname ELSE contacts.nickname END,
                        contact_note = CASE WHEN excluded.contact_note != '' THEN excluded.contact_note ELSE contacts.contact_note END,
                        role = CASE WHEN contacts.role_locked = 1 THEN contacts.role ELSE excluded.role END,
                        role_locked = MAX(contacts.role_locked, excluded.role_locked)
                    """,
                    (
                        CLOUD_SHARED_ACCOUNT_ID,
                        cid,
                        remark,
                        custom_remark,
                        nickname,
                        role,
                        role_locked,
                        "manual" if role_locked else "seed",
                        contact_note,
                    ),
                )
                if remark or nickname:
                    cconn.execute(
                        """
                        INSERT INTO contact_collector_remarks (collector_wxid, contact_id, remark, nickname, updated_at)
                        VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(collector_wxid, contact_id) DO UPDATE SET
                            remark = CASE WHEN excluded.remark != '' THEN excluded.remark ELSE contact_collector_remarks.remark END,
                            nickname = CASE WHEN excluded.nickname != '' THEN excluded.nickname ELSE contact_collector_remarks.nickname END,
                            updated_at = excluded.updated_at
                        """,
                        (src_acc, cid, remark, nickname, now),
                    )
                contacts_imported += 1

            # 3. Import conversations (skipping private chats with purged contacts)
            conv_map: dict[str, str] = {}
            for cv in lconn.execute(
                "SELECT conversation_id, kind, title FROM conversations WHERE account_id = ?",
                (src_acc,),
            ).fetchall():
                old_cid = str(cv["conversation_id"])
                kind = str(cv["kind"])
                if kind == "private" and old_cid in purged_ids:
                    continue
                new_cid = _normalize_private_conv_id(src_acc, old_cid) if kind == "private" else old_cid
                peer_cid = old_cid if kind == "private" else None
                conv_map[old_cid] = new_cid
                cconn.execute(
                    """
                    INSERT INTO conversations (account_id, conversation_id, kind, title, collector_wxid, peer_contact_id)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(account_id, conversation_id) DO UPDATE SET
                        title = COALESCE(NULLIF(conversations.title, ''), excluded.title)
                    """,
                    (CLOUD_SHARED_ACCOUNT_ID, new_cid, kind, cv["title"], src_acc if kind == "private" else "", peer_cid),
                )
                cconn.execute(
                    """
                    INSERT INTO conversation_collectors (account_id, conversation_id, collector_wxid, first_seen_at, last_seen_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(account_id, conversation_id, collector_wxid) DO UPDATE SET last_seen_at = excluded.last_seen_at
                    """,
                    (CLOUD_SHARED_ACCOUNT_ID, new_cid, src_acc, now, now),
                )
                conversations_imported += 1

            # 4. Import group members & messages in chronological order
            for mem in lconn.execute(
                "SELECT conversation_id, contact_id, provenance FROM members WHERE account_id = ?",
                (src_acc,),
            ).fetchall():
                old_conv = str(mem["conversation_id"])
                mcid = str(mem["contact_id"])
                if old_conv not in conv_map or mcid in purged_ids:
                    continue
                cconn.execute(
                    """
                    INSERT OR IGNORE INTO members (account_id, conversation_id, contact_id, provenance)
                    VALUES (?, ?, ?, ?)
                    """,
                    (CLOUD_SHARED_ACCOUNT_ID, conv_map[old_conv], mcid, mem["provenance"]),
                )

            for m in lconn.execute(
                """
                SELECT message_id, conversation_id, sender_id, sent_at, kind, body, reply_to, source_revision, revision, raw_json
                FROM messages
                WHERE account_id = ?
                ORDER BY sent_at ASC, message_id ASC
                """,
                (src_acc,),
            ).fetchall():
                old_conv = str(m["conversation_id"])
                sid = str(m["sender_id"]) if m["sender_id"] is not None else None
                if old_conv not in conv_map or (sid and sid in purged_ids):
                    continue
                new_conv = conv_map[old_conv]
                new_mid = _remap_message_id(str(m["message_id"]), old_conv, new_conv)
                msg_id_map[str(m["message_id"])] = new_mid
                cconn.execute(
                    """
                    INSERT OR IGNORE INTO messages (
                        account_id, message_id, conversation_id, sender_id, sent_at, kind, body, reply_to, source_revision, revision, raw_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        CLOUD_SHARED_ACCOUNT_ID,
                        new_mid,
                        new_conv,
                        sid,
                        m["sent_at"],
                        m["kind"],
                        m["body"],
                        msg_id_map.get(str(m["reply_to"] or ""), m["reply_to"]),
                        m["source_revision"],
                        m["revision"],
                        m["raw_json"],
                    ),
                )
                messages_imported += 1

            max_seq = int(
                cconn.execute(
                    "SELECT COALESCE(MAX(ingest_seq), 0) FROM messages WHERE account_id = ?",
                    (CLOUD_SHARED_ACCOUNT_ID,),
                ).fetchone()[0]
            )

            # 5. Import conversation_watermarks
            for wm in lconn.execute(
                "SELECT * FROM conversation_watermarks WHERE account_id = ?",
                (src_acc,),
            ).fetchall():
                old_conv = str(wm["conversation_id"])
                if old_conv not in conv_map:
                    continue
                new_conv = conv_map[old_conv]
                mapped_last_mid = msg_id_map.get(str(wm["last_scanned_msg_id"] or ""), wm["last_scanned_msg_id"])
                cconn.execute(
                    """
                    INSERT INTO conversation_watermarks (
                        account_id, conversation_id, scene_type, scene_locked, excluded,
                        last_scanned_msg_id, last_scanned_at, last_scanned_ingest_seq, topic_hint, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(account_id, conversation_id) DO NOTHING
                    """,
                    (
                        CLOUD_SHARED_ACCOUNT_ID,
                        new_conv,
                        wm["scene_type"],
                        wm["scene_locked"],
                        wm["excluded"],
                        mapped_last_mid,
                        wm["last_scanned_at"],
                        max_seq,
                        wm["topic_hint"],
                        wm["updated_at"],
                    ),
                )

            # 6. Import companies, bindings, shops, shipments, todos, logs, and bootstrap CompanyMemoryDoc (0-Token)
            l_companies = lconn.execute(
                "SELECT * FROM companies WHERE account_id = ?",
                (src_acc,),
            ).fetchall()
            co_cols = set(l_companies[0].keys()) if l_companies else set()
            for co in l_companies:
                coid = str(co["company_id"])
                pri_cid = str(co["primary_contact_id"]) if co["primary_contact_id"] else None
                if pri_cid in purged_ids:
                    continue
                cconn.execute(
                    """
                    INSERT OR IGNORE INTO companies (
                        account_id, company_id, company_name, name_confirmed, ai_suggested_name,
                        name_evidence_msg_id, primary_contact_id, stage, stage_locked,
                        rolling_memory, manual_note, last_message_at, last_analyzed_at,
                        last_analyzed_ingest_seq, target_markets, preferred_channels,
                        cargo_category, typical_volume, latest_quote_summary, cargo_locks_json,
                        blocker_type, blocker_note, followup_mode, next_review_at, silence_chase_count,
                        region, owner_user_id, lead_source, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'native', ?, ?)
                    """,
                    (
                        CLOUD_SHARED_ACCOUNT_ID,
                        coid,
                        co["company_name"],
                        co["name_confirmed"],
                        co["ai_suggested_name"],
                        msg_id_map.get(str(co["name_evidence_msg_id"] or ""), co["name_evidence_msg_id"]),
                        pri_cid,
                        co["stage"],
                        co["stage_locked"],
                        co["rolling_memory"],
                        co["manual_note"],
                        co["last_message_at"],
                        co["last_analyzed_at"],
                        max_seq if co["last_analyzed_at"] else 0,
                        co["target_markets"] if "target_markets" in co_cols else "",
                        co["preferred_channels"] if "preferred_channels" in co_cols else "",
                        co["cargo_category"] if "cargo_category" in co_cols else "",
                        co["typical_volume"] if "typical_volume" in co_cols else "",
                        co["latest_quote_summary"] if "latest_quote_summary" in co_cols else "",
                        co["cargo_locks_json"] if "cargo_locks_json" in co_cols else "{}",
                        co["blocker_type"] if "blocker_type" in co_cols else "",
                        co["blocker_note"] if "blocker_note" in co_cols else "",
                        co["followup_mode"] if "followup_mode" in co_cols else "active",
                        co["next_review_at"] if "next_review_at" in co_cols else None,
                        co["silence_chase_count"] if "silence_chase_count" in co_cols else 0,
                        reg,
                        eff_owner,
                        co["created_at"],
                        co["updated_at"],
                    ),
                )
                companies_imported += 1

                for cc in lconn.execute(
                    "SELECT contact_id, created_at FROM company_contacts WHERE account_id = ? AND company_id = ?",
                    (src_acc, coid),
                ).fetchall():
                    bcid = str(cc["contact_id"])
                    if bcid in purged_ids:
                        continue
                    cconn.execute(
                        """
                        INSERT OR IGNORE INTO company_contacts (account_id, region, contact_id, company_id, created_at)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (CLOUD_SHARED_ACCOUNT_ID, reg, bcid, coid, cc["created_at"]),
                    )

                for sh_shop in lconn.execute(
                    "SELECT shop_id, shop_name, merchant_entity_id, route_note, created_at FROM company_shops WHERE account_id = ? AND company_id = ?",
                    (src_acc, coid),
                ).fetchall():
                    cconn.execute(
                        """
                        INSERT OR IGNORE INTO company_shops (
                            account_id, region, shop_id, company_id, shop_name, merchant_entity_id, route_note, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            CLOUD_SHARED_ACCOUNT_ID,
                            reg,
                            sh_shop["shop_id"],
                            coid,
                            sh_shop["shop_name"],
                            sh_shop["merchant_entity_id"],
                            sh_shop["route_note"],
                            sh_shop["created_at"],
                        ),
                    )

                for shp in lconn.execute(
                    "SELECT * FROM company_shipments WHERE account_id = ? AND company_id = ?",
                    (src_acc, coid),
                ).fetchall():
                    cconn.execute(
                        """
                        INSERT OR IGNORE INTO company_shipments (
                            shipment_id, account_id, company_id, shop_id, event_date, status, order_no,
                            channel, cargo_summary, target_warehouse, quote_note, evidence_msg_ids,
                            source, dedupe_key, field_locks_json, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            shp["shipment_id"],
                            CLOUD_SHARED_ACCOUNT_ID,
                            coid,
                            shp["shop_id"],
                            shp["event_date"],
                            shp["status"],
                            shp["order_no"],
                            shp["channel"],
                            shp["cargo_summary"],
                            shp["target_warehouse"],
                            shp["quote_note"],
                            shp["evidence_msg_ids"],
                            shp["source"],
                            shp["dedupe_key"],
                            shp["field_locks_json"],
                            shp["created_at"],
                            shp["updated_at"],
                        ),
                    )

                for td in lconn.execute(
                    "SELECT * FROM company_todos WHERE account_id = ? AND company_id = ?",
                    (src_acc, coid),
                ).fetchall():
                    td_keys = set(td.keys())
                    tk = normalize_topic_key(
                        str(td["topic_key"]) if "topic_key" in td_keys else "",
                        fallback_kind=str(td["kind"]),
                        fallback_title=str(td["title"]),
                    )
                    cconn.execute(
                        """
                        INSERT OR IGNORE INTO company_todos (
                            todo_id, account_id, company_id, contact_id, kind, title, reason, due_date,
                            due_snoozed_by_user, status, source, evidence_msg_id, completion_note,
                            dedupe_key, topic_key, created_at, updated_at, completed_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            td["todo_id"],
                            CLOUD_SHARED_ACCOUNT_ID,
                            coid,
                            td["contact_id"],
                            td["kind"],
                            td["title"],
                            td["reason"],
                            td["due_date"],
                            td["due_snoozed_by_user"] if "due_snoozed_by_user" in td_keys else 0,
                            td["status"],
                            td["source"],
                            msg_id_map.get(str(td["evidence_msg_id"] or ""), td["evidence_msg_id"]),
                            td["completion_note"],
                            td["dedupe_key"],
                            tk if str(td["source"]) == "ai" else "",
                            td["created_at"],
                            td["updated_at"],
                            td["completed_at"],
                        ),
                    )

                for lg in lconn.execute(
                    "SELECT contact_id, action_type, stage_before, stage_after, note, next_follow_up_at, created_at FROM company_logs WHERE account_id = ? AND company_id = ? ORDER BY id ASC",
                    (src_acc, coid),
                ).fetchall():
                    cconn.execute(
                        """
                        INSERT INTO company_logs (
                            account_id, company_id, contact_id, action_type, stage_before, stage_after, note, next_follow_up_at, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            CLOUD_SHARED_ACCOUNT_ID,
                            coid,
                            lg["contact_id"],
                            lg["action_type"],
                            lg["stage_before"],
                            lg["stage_after"],
                            lg["note"],
                            lg["next_follow_up_at"],
                            lg["created_at"],
                        ),
                    )

                bootstrap_company_memory_doc(cconn, CLOUD_SHARED_ACCOUNT_ID, coid)

    return {
        "contacts_imported": contacts_imported,
        "conversations_imported": conversations_imported,
        "messages_imported": messages_imported,
        "companies_imported": companies_imported,
        "blacklist_imported": blacklist_imported,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Seed Cloud CRM SQLite from a local macOS archive.sqlite3")
    parser.add_argument("--local-db", type=Path, required=True, help="Path to local archive.sqlite3")
    parser.add_argument("--cloud-db", type=Path, required=True, help="Path to target cloud archive.sqlite3")
    parser.add_argument("--source-account", required=True, help="Local WeChat wxid account_id to import")
    parser.add_argument("--owner-user-id", default="", help="Target cloud user_id to assign imported companies")
    parser.add_argument("--region", choices=["eu", "us"], default="eu", help="Target region ('eu' or 'us')")
    args = parser.parse_args(argv)
    stats = seed_cloud_from_local_sqlite(
        args.local_db,
        args.cloud_db,
        source_account_id=args.source_account,
        owner_user_id=args.owner_user_id or None,
        region=args.region,
    )
    print(stats)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
