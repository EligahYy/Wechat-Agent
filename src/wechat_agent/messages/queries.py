"""Author-indexed browse scopes; supports both single contact_id and virtual company:<company_id>."""
from ..operations.service import OperationError
from ..contacts.names import fallback_group_titles, present_source_title

ORDER='julianday(m.sent_at)'


def resolve_scope_contacts(conn, account_id: str, contact_id: str) -> tuple[bool, list[str]]:
    if isinstance(contact_id, str) and contact_id.startswith('company:'):
        co_id = contact_id[len('company:'):].strip()
        if not co_id:
            raise OperationError('messages_not_found', 404)
        exists = conn.execute(
            'SELECT 1 FROM companies WHERE account_id=? AND company_id=?',
            (account_id, co_id),
        ).fetchone()
        if exists is None:
            raise OperationError('messages_not_found', 404)
        cids = [
            row[0]
            for row in conn.execute(
                """SELECT cc.contact_id FROM company_contacts cc
                   JOIN contacts c ON c.account_id=cc.account_id AND c.contact_id=cc.contact_id
                   WHERE cc.account_id=? AND cc.company_id=? AND c.is_self=0 AND c.identity_state='active'
                   ORDER BY cc.created_at ASC""",
                (account_id, co_id),
            ).fetchall()
        ]
        return True, cids

    contact = conn.execute(
        "SELECT 1 FROM contacts WHERE account_id=? AND contact_id=? AND is_self=0 AND identity_state='active'",
        (account_id, contact_id),
    ).fetchone()
    if contact is None:
        raise OperationError('messages_not_found', 404)
    return False, [contact_id]


def _resolve_contact_label(conn, account_id: str, cid: str) -> str:
    row = conn.execute(
        "SELECT custom_remark, remark, nickname FROM contacts WHERE account_id=? AND contact_id=?",
        (account_id, cid),
    ).fetchone()
    if row is None:
        return cid
    return (
        str(row["custom_remark"] or "").strip()
        or str(row["remark"] or "").strip()
        or str(row["nickname"] or "").strip()
        or cid
    )


def _resolve_collector_label(conn, account_id: str, collector_wxid: str) -> str:
    if not collector_wxid:
        return ""
    try:
        crow = conn.execute(
            "SELECT display_name FROM collector_accounts WHERE collector_wxid=?",
            (collector_wxid,),
        ).fetchone()
        if crow is not None and str(crow["display_name"] or "").strip():
            return str(crow["display_name"]).strip()
    except Exception:
        pass
    return _resolve_contact_label(conn, account_id, collector_wxid)


def _extract_private_collector_wxid(conv_id: str, raw_col_wxid: str = "") -> str:
    col = (raw_col_wxid or "").strip()
    if not col and conv_id.startswith("priv:"):
        parts = conv_id.split(":", 2)
        if len(parts) == 3:
            col = parts[1].strip()
    return col


def _single_contact_sources(
    conn,
    account_id: str,
    cid: str,
    *,
    allowed_collector_wxids: set[str] | None = None,
) -> list[dict]:
    conv_cols = {r[1] for r in conn.execute("PRAGMA table_info(conversations)").fetchall()}
    has_priv_cols = "peer_contact_id" in conv_cols and "collector_wxid" in conv_cols
    col_expr = "COALESCE(v.collector_wxid, '')" if has_priv_cols else "''"

    groups = conn.execute(
        """SELECT DISTINCT v.conversation_id,v.kind,v.title FROM messages m
        JOIN conversations v ON v.account_id=m.account_id AND v.conversation_id=m.conversation_id
        WHERE m.account_id=? AND m.sender_id=? AND m.kind NOT IN ('system','revoke')
        AND v.kind='group'""",
        (account_id, cid),
    ).fetchall()
    private = conn.execute(
        f"""SELECT v.conversation_id,v.kind,v.title,{col_expr} AS collector_wxid FROM members peer
        JOIN conversations v ON v.account_id=peer.account_id AND v.conversation_id=peer.conversation_id
        WHERE peer.account_id=? AND peer.contact_id=? AND v.kind='private'
        AND EXISTS(SELECT 1 FROM messages actual WHERE actual.account_id=v.account_id AND actual.conversation_id=v.conversation_id AND actual.kind NOT IN ('system','revoke'))
        AND NOT EXISTS(SELECT 1 FROM members other JOIN contacts person ON person.account_id=other.account_id AND person.contact_id=other.contact_id WHERE other.account_id=v.account_id AND other.conversation_id=v.conversation_id AND other.contact_id NOT IN (?,?) AND person.is_self=0)
        AND NOT EXISTS(SELECT 1 FROM messages other WHERE other.account_id=v.account_id AND other.conversation_id=v.conversation_id AND other.kind NOT IN ('system','revoke') AND (other.sender_id IS NULL OR (other.sender_id NOT IN (?,?) AND NOT EXISTS(SELECT 1 FROM contacts person WHERE person.account_id=other.account_id AND person.contact_id=other.sender_id AND person.is_self=1))))
        """,
        (account_id, cid, cid, account_id, cid, account_id),
    ).fetchall()
    out = [dict(row) for row in groups]
    for prow in private:
        pconv = str(prow["conversation_id"])
        col_wxid = _extract_private_collector_wxid(pconv, str(prow["collector_wxid"] or ""))
        if allowed_collector_wxids is not None and col_wxid and col_wxid not in allowed_collector_wxids:
            continue
        out.append({"conversation_id": pconv, "kind": prow["kind"], "title": prow["title"]})
    seen_convs = {r["conversation_id"] for r in out}

    if has_priv_cols:
        cloud_privs = conn.execute(
            """
            SELECT v.conversation_id, v.kind, v.title, COALESCE(v.collector_wxid, '') AS collector_wxid
            FROM conversations v
            WHERE v.account_id=? AND v.kind='private'
              AND (v.peer_contact_id=? OR v.conversation_id LIKE ?)
              AND EXISTS(
                  SELECT 1 FROM messages actual
                  WHERE actual.account_id=v.account_id
                    AND actual.conversation_id=v.conversation_id
                    AND actual.kind NOT IN ('system','revoke')
              )
            ORDER BY v.conversation_id ASC
            """,
            (account_id, cid, f"priv:%:{cid}"),
        ).fetchall()
        if cloud_privs:
            peer_label = _resolve_contact_label(conn, account_id, cid)
            for pr in cloud_privs:
                pconv = str(pr["conversation_id"])
                if pconv in seen_convs:
                    continue
                col_wxid = _extract_private_collector_wxid(pconv, str(pr["collector_wxid"] or ""))
                if allowed_collector_wxids is not None and col_wxid and col_wxid not in allowed_collector_wxids:
                    continue
                col_label = _resolve_collector_label(conn, account_id, col_wxid)
                label_title = f"私聊（{col_label} ↔ {peer_label}）" if col_label else (str(pr["title"] or "") or peer_label)
                out.append(
                    {
                        "conversation_id": pconv,
                        "kind": "private",
                        "title": label_title,
                        "_preserve_private_label": True,
                    }
                )
                seen_convs.add(pconv)
    return out


def timeline_sources(conn, account_id, contact_id, conversation_id=None, *, allowed_collector_wxids=None):
    is_company, cids = resolve_scope_contacts(conn, account_id, contact_id)
    if is_company and not cids:
        if conversation_id is not None:
            raise OperationError('messages_not_found', 404)
        return []

    by_conv: dict[str, dict] = {}
    for cid in cids:
        for row in _single_contact_sources(conn, account_id, cid, allowed_collector_wxids=allowed_collector_wxids):
            by_conv.setdefault(row['conversation_id'], row)

    sources = sorted(by_conv.values(), key=lambda row: (row['kind'], row['conversation_id']))
    missing_groups = []
    for source in sources:
        if source.pop('_preserve_private_label', False):
            continue
        source['title'] = present_source_title(source['title'], source['conversation_id'])
        if source['kind'] == 'group' and not source['title']:
            missing_groups.append(source['conversation_id'])
    if missing_groups:
        fb = fallback_group_titles(conn, account_id, missing_groups)
        for source in sources:
            if source['kind'] == 'group' and not source['title'] and source['conversation_id'] in fb:
                source['title'] = fb[source['conversation_id']]
    if conversation_id is not None and conversation_id not in {row['conversation_id'] for row in sources}:
        raise OperationError('messages_not_found', 404)
    return sources


def message_scope(conn, account, contact, *, sources, conversation_id=None, bounds=None, preserve_rooms=None):
    """Resolve eligible rooms once, then reuse simple indexed predicates per read."""
    _, cids = resolve_scope_contacts(conn, account, contact)
    if not cids:
        return "m.account_id=? AND 0", [account]
    rooms = {row['conversation_id'] for row in sources}
    if bounds:
        cph = ','.join('?' for _ in cids)
        authored = {
            row[0]
            for row in conn.execute(
                f"""SELECT DISTINCT conversation_id FROM messages
                WHERE account_id=? AND sender_id IN ({cph}) AND kind NOT IN ('system','revoke')
                AND julianday(sent_at)>=julianday(?) AND julianday(sent_at)<julianday(?)""",
                [account, *cids, *bounds],
            )
        }
        pinned = set(preserve_rooms or ()) & rooms
        rooms &= authored | {row['conversation_id'] for row in sources if row['kind'] == 'private'} | pinned
    if conversation_id is not None:
        rooms &= {conversation_id}
    where = "m.account_id=? AND m.kind NOT IN ('system','revoke') AND julianday(m.sent_at) IS NOT NULL"
    params = [account]
    if rooms:
        where += ' AND m.conversation_id IN (' + ','.join('?' for _ in rooms) + ')'
        params.extend(sorted(rooms))
    else:
        where += ' AND 0'
    if bounds:
        where += ' AND julianday(m.sent_at)>=julianday(?) AND julianday(m.sent_at)<julianday(?)'
        params.extend(bounds)
    return where, params
