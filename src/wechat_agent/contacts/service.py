from .conversations import CONTACT_CONVERSATIONS_SQL,conversation_params
"""Account-scoped contact reads and optimistic manual role changes."""

import json
from typing import Literal

from pydantic import BaseModel, Field

from ..source.contracts import ContactKey
from .names import load_catalog, resolve_name, identity_quality, metadata_status, present_source_title, match_contact_names, fallback_group_titles


Role = Literal["merchant", "provider", "platform", "unknown"]
ROLES = ("merchant", "provider", "platform", "unknown")


class ContactError(Exception):
    def __init__(self, code, status=409):
        self.code = code
        self.status = status
        super().__init__(code)


class RoleChange(BaseModel):
    key: ContactKey
    role: Role
    role_version: int
    changed: bool
    cancelled_analysis_items: int = 0
    cancelled_operations: int = 0


class RoleFailure(BaseModel):
    key: ContactKey
    code: str
    current_version: int | None = None


class RoleUpdateResult(BaseModel):
    status: Literal["succeeded", "partial", "failed"] = "succeeded"
    updated: list[RoleChange] = Field(default_factory=list)
    failed: list[RoleFailure] = Field(default_factory=list)


def _filters(account_id, q, role=None, *, matching_rowids=None):
    clauses = ["c.account_id=?", "c.is_self=0", "c.identity_state='active'"]
    params = [account_id]
    if q:
        # These integer rowids come from this account's database snapshot, never
        # from query text. Integer literals avoid SQLite's parameter-count limit
        # when a common name matches thousands of people.
        ids = ','.join(str(int(rowid)) for rowid in (matching_rowids or []))
        clauses.append(f"c.rowid IN ({ids})" if ids else "0")
    if role and role != "all":
        clauses.append("c.role=?")
        params.append(role)
    return " AND ".join(clauses), params


def _source_gaps(conn, account_id, contact_id):
    gaps = set()
    scopes = CONTACT_CONVERSATIONS_SQL
    params = (account_id,*conversation_params(ContactKey(account_id=account_id,contact_id=contact_id)))
    for row in conn.execute(f"SELECT complete,gaps_json FROM sync_cursors WHERE account_id=? AND conversation_id IN ({scopes})", params):
        gaps.update(json.loads(row[1]))
        if not row[0]:
            gaps.add("source_history_incomplete")
    for row in conn.execute(f"SELECT code FROM source_issues WHERE account_id=? AND resolved=0 AND conversation_id IN ({scopes})", params):
        gaps.add(row[0])
    for row in conn.execute(f"""SELECT a.gaps_json FROM sync_attempts a WHERE a.account_id=?
                            AND a.conversation_id IN ({scopes}) AND NOT EXISTS (
                            SELECT 1 FROM sync_attempts b WHERE b.account_id=a.account_id
                            AND b.conversation_id=a.conversation_id
                            AND (b.started_at>a.started_at OR (b.started_at=a.started_at AND b.attempt_id>a.attempt_id)))""", params):
        gaps.update(json.loads(row[0]))
    return sorted(gaps)


def list_contacts(conn, account_id, *, q="", role="all", page=1, page_size=20, scope="all", membership="all", profile_status="all"):
    from .scope import decisions
    if scope not in ("all", "business") or membership not in ("all", "included", "excluded"):
        raise ContactError("invalid_contact_query", 422)
    if role not in ("all", *ROLES) or not 1 <= page_size <= 20 or page < 1:
        raise ContactError("invalid_contact_query", 422)
    q = q.strip()
    catalog = load_catalog(conn, account_id)
    matching_rowids, presentations = (None, None)
    if q:
        matching_rowids, presentations = match_contact_names(conn, account_id, q, catalog)
    where, params = _filters(account_id, q, role, matching_rowids=matching_rowids)
    base_where, base_params = _filters(account_id, q, matching_rowids=matching_rowids)
    candidate_ids={row[0] for row in conn.execute(f"SELECT c.contact_id FROM contacts c WHERE {base_where}",base_params)}
    scope_decisions=decisions(conn,account_id,contact_ids=candidate_ids)
    all_total = conn.execute(f"SELECT COUNT(*) FROM contacts c WHERE {base_where}", base_params).fetchone()[0]
    business_ids = [row[0] for row in conn.execute(f"SELECT c.rowid,c.contact_id FROM contacts c WHERE {base_where}", base_params)
                    if scope_decisions[row[1]].included]
    scope_totals = {"all": all_total, "business": len(business_ids)}
    if scope == "business" or membership != "all":
        ids = ','.join(str(int(value)) for value in business_ids)
        clause = f"c.rowid {'NOT IN' if membership == 'excluded' and scope == 'all' else 'IN'} ({ids})" if ids else ('1' if membership == 'excluded' and scope == 'all' else '0')
        where += ' AND ' + clause
        base_where += ' AND ' + clause
    total = conn.execute(f"SELECT COUNT(*) FROM contacts c WHERE {where}", params).fetchone()[0]
    counts = {name: 0 for name in ROLES}
    for row in conn.execute(f"SELECT c.role,COUNT(*) FROM contacts c WHERE {base_where} GROUP BY c.role", base_params):
        counts[row[0]] = row[1]
    from .activity import instant
    offset = (page - 1) * page_size
    eligible_rows = conn.execute(f"SELECT c.* FROM contacts c WHERE {where}", params).fetchall()
    eligible_ids = {row["contact_id"] for row in eligible_rows}
    last_msg_by_contact: dict[str, tuple[float, str]] = {}

    def _update_last(cid: str, ts: str | None) -> None:
        if not ts or cid not in eligible_ids:
            return
        dt = instant(ts)
        epoch = dt.timestamp() if dt is not None else 0.0
        cur = last_msg_by_contact.get(cid)
        if cur is None or epoch > cur[0] or (epoch == cur[0] and ts > cur[1]):
            last_msg_by_contact[cid] = (epoch, ts)

    if eligible_ids:
        # 走覆盖索引 messages_sender(account_id, sender_id, sent_at) 一次性取每位发言人最新时间
        for cid, ts in conn.execute(
            "SELECT sender_id, MAX(sent_at) FROM messages WHERE account_id=? AND sender_id IS NOT NULL GROUP BY sender_id",
            (account_id,),
        ):
            _update_last(cid, ts)
        # 私聊会话走覆盖索引 messages_chronology(account_id, conversation_id, sent_at, message_id) 单点 seek
        for cid, conv_id in conn.execute(
            """SELECT s.contact_id, s.conversation_id
               FROM members s
               JOIN conversations v
                 ON v.account_id=s.account_id AND v.conversation_id=s.conversation_id AND v.kind='private'
               WHERE s.account_id=?""",
            (account_id,),
        ):
            if cid not in eligible_ids:
                continue
            row_ts = conn.execute(
                "SELECT MAX(sent_at) FROM messages WHERE account_id=? AND conversation_id=?",
                (account_id, conv_id),
            ).fetchone()
            if row_ts and row_ts[0]:
                _update_last(cid, row_ts[0])

    # 保持与原排序一致：last_message_at DESC NULLS LAST, 备注/昵称不区分大小写 ASC, contact_id ASC
    eligible_rows.sort(
        key=lambda r: (
            ((r["remark"] or "").strip() or (r["nickname"] or "").strip()).lower(),
            r["contact_id"],
        )
    )
    with_ts = [r for r in eligible_rows if r["contact_id"] in last_msg_by_contact]
    no_ts = [r for r in eligible_rows if r["contact_id"] not in last_msg_by_contact]
    with_ts.sort(key=lambda r: last_msg_by_contact[r["contact_id"]], reverse=True)
    ordered = with_ts + no_ts

    results = [(row, None, last_msg_by_contact.get(row["contact_id"], (0.0, None))[1]) for row in ordered]
    if profile_status != 'all':
        results = [entry for entry in results if entry[1] == profile_status]
        total = len(results)
    results = results[offset:offset + page_size]
    items = []
    for row, status, last_message_at in results:
        presentation = resolve_name(row, catalog[row['contact_id']])
        sources = [dict(source) for source in conn.execute("""SELECT v.conversation_id,v.kind,v.title,v.provenance,v.title_state,
                      EXISTS(SELECT 1 FROM messages m WHERE m.account_id=v.account_id
                             AND m.conversation_id=v.conversation_id) AS has_messages FROM members s
                      JOIN conversations v ON v.account_id=s.account_id AND v.conversation_id=s.conversation_id
                      WHERE s.account_id=? AND s.contact_id=? ORDER BY v.kind,v.conversation_id""",
                    (account_id, row["contact_id"]))]
        missing_group_ids = []
        for source in sources:
            source['title'] = present_source_title(source['title'], source['conversation_id'])
            source['has_messages'] = bool(source['has_messages'])
            if source['kind'] == 'group' and not source['title'] and source.get('title_state') != 'unreadable':
                missing_group_ids.append(source['conversation_id'])
        if missing_group_ids:
            fb_titles = fallback_group_titles(conn, account_id, missing_group_ids)
            for source in sources:
                if source['kind'] == 'group' and not source['title'] and source['conversation_id'] in fb_titles:
                    source['title'] = fb_titles[source['conversation_id']]
        summary={'goods':None,'logistics':None,'communication':None,'tags':[]}
        items.append({"key": {"account_id": account_id, "contact_id": row["contact_id"]},
                      **presentation, "business_scope": scope_decisions[row["contact_id"]].model_dump(),
                      "role": row["role"], "role_version": row["role_version"],
                      "role_source": row["role_source"], "role_locked": bool(row["role_locked"]),
                      "role_reason": row["role_reason"] or "", "sources": sources,
                      "last_message_at": last_message_at, "last_business_at": None, "profile_summary":summary,
                      "profile_status": status,
                      "organization_attempt": None,
                      "profile_updated_at": None, "source_gaps": _source_gaps(conn, account_id, row["contact_id"])})
    quality = identity_quality(conn, account_id, catalog, presentations)
    return {"items": items, "total": total, "page": page, "page_size": page_size,
            "scope_totals": scope_totals, "role_counts": {"all": sum(counts.values()), **counts}, "identity_quality": quality,
            "metadata_status": metadata_status(conn, account_id)}


def set_roles(conn, keys: list[ContactKey], role: str, expected_versions: dict[str, int]) -> RoleUpdateResult:
    if role not in ROLES or not keys:
        raise ContactError("invalid_role_batch", 422)
    keys = [ContactKey.model_validate(key.model_dump()) for key in keys]
    if len(set(keys)) != len(keys) or len({key.account_id for key in keys}) != 1:
        raise ContactError("invalid_role_batch", 422)
    if conn.in_transaction:
        raise ContactError("role_write_requires_idle_connection")
    result = RoleUpdateResult()
    try:
        conn.execute("BEGIN IMMEDIATE")
        for key in keys:
            row = conn.execute("SELECT role,role_version,is_self,identity_state FROM contacts WHERE account_id=? AND contact_id=?",
                               (key.account_id, key.contact_id)).fetchone()
            code = None
            expected = expected_versions.get(key.contact_id)
            if row is None:
                code = "contact_not_found"
            elif row[2]:
                code = "self_role_locked"
            elif row[3] != "active":
                code = "contact_identity_quarantined"
            elif type(expected) is not int or not 1 <= expected <= 2**63 - 1:
                code = "expected_version_required"
            elif row[1] != expected:
                code = "role_version_conflict"
            if code:
                result.failed.append(RoleFailure(key=key, code=code, current_version=row[1] if row else None))
                continue
            changed = row[0] != role
            cancelled_items = cancelled_operations = 0
            if changed:
                conn.execute("""UPDATE contacts SET role=?,role_version=role_version+1,
                                role_locked=1,role_source='manual',role_reason=''
                                WHERE account_id=? AND contact_id=? AND role_version=?""",
                             (role, key.account_id, key.contact_id, expected))
            else:
                conn.execute("""UPDATE contacts SET role_locked=1,role_source='manual',role_reason=''
                                WHERE account_id=? AND contact_id=?""",
                             (key.account_id, key.contact_id))
            has_companies_table = (
                conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='companies'").fetchone()
                is not None
            )
            if role != "merchant":
                if has_companies_table:
                    from ..v2.companies_service import handle_purged_contact_in_companies
                    handle_purged_contact_in_companies(conn, key.account_id, key.contact_id)
                if changed:
                    from ..v2.company_links import detach_contact_from_company_on_non_merchant
                    from ..v2.follow_up_rules import clear_presales_ai_todos
                    detach_contact_from_company_on_non_merchant(
                        conn,
                        key.account_id,
                        key.contact_id,
                        excluding_non_merchant_ids={k.contact_id for k in keys},
                    )
                    clear_presales_ai_todos(conn, key.account_id, key.contact_id)
                cancelled_items = conn.execute("""UPDATE operation_items SET state='stopped',generation=generation+1,
                    error_code='contact_not_merchant' WHERE account_id=? AND contact_id=? AND state='queued'
                    AND phase='analysis'""", (key.account_id, key.contact_id)).rowcount
                cancelled_operations = conn.execute("""UPDATE operations SET state='stopped',generation=generation+1,
                    error_code='contact_not_merchant',updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')
                    WHERE account_id=? AND contact_id=? AND state='queued' AND phase='analysis'""",
                    (key.account_id, key.contact_id)).rowcount
            elif has_companies_table:
                from ..v2.companies_service import ensure_seed_company_for_contact
                ensure_seed_company_for_contact(conn, key.account_id, key.contact_id, require_messages=False)
            result.updated.append(RoleChange(key=key, role=role, role_version=expected + int(changed), changed=changed,
                                             cancelled_analysis_items=cancelled_items, cancelled_operations=cancelled_operations))
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    result.status = "partial" if result.failed and result.updated else "failed" if result.failed else "succeeded"
    return result
