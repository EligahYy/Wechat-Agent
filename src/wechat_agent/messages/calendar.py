"""Author-only monthly metadata and Beijing day boundaries (supports single contact & company:<company_id>)."""
from datetime import date, datetime, time, timedelta, timezone
from .queries import resolve_scope_contacts, timeline_sources, message_scope
from ..operations.service import OperationError


def day_bounds(value):
    try:
        local = date.fromisoformat(value)
        if local.isoformat() != value:
            raise ValueError()
        start = datetime.combine(local, time(), timezone(timedelta(hours=8)))
        return start.isoformat(), (start + timedelta(days=1)).isoformat()
    except (ValueError, TypeError, OverflowError):
        raise OperationError('message_day_invalid', 422) from None


def read_calendar(conn, account, contact, month, conversation_id=None, *, allowed_collector_wxids=None):
    is_company, cids = resolve_scope_contacts(conn, account, contact)
    try:
        first = date.fromisoformat(month + '-01')
        if first.strftime('%Y-%m') != month:
            raise ValueError()
        following = date(first.year + int(first.month == 12), first.month % 12 + 1, 1)
    except (ValueError, TypeError, OverflowError):
        raise OperationError('message_month_invalid', 422) from None

    if is_company and not cids:
        if conversation_id is not None:
            raise OperationError('messages_not_found', 404)
        return {
            'month': month,
            'days': {},
            'speech_days': {},
            'active_days': [],
            'latest_day': None,
            'earliest_day': None,
            'latest_focus': None,
            'sources': [],
            'timezone': 'Asia/Shanghai',
        }

    sources = timeline_sources(conn, account, contact, conversation_id, allowed_collector_wxids=allowed_collector_wxids)
    cph = ','.join('?' for _ in cids)
    where = f"account_id=? AND sender_id IN ({cph}) AND kind NOT IN ('system','revoke') AND julianday(sent_at) IS NOT NULL"
    params = [account, *cids]
    allowed = {row['conversation_id'] for row in sources}
    if conversation_id:
        allowed &= {conversation_id}
    sorted_allowed = sorted(allowed)
    if sorted_allowed:
        where += ' AND conversation_id IN (' + ','.join('?' for _ in sorted_allowed) + ')'
        params.extend(sorted_allowed)
    else:
        where += ' AND 0'

    edges = []
    for direction in ('DESC', 'ASC'):
        row = conn.execute(
            "SELECT date(sent_at,'+8 hours') FROM messages WHERE "
            + where
            + f' ORDER BY julianday(sent_at) {direction},message_id {direction} LIMIT 1',
            params,
        ).fetchone()
        edges.append(row[0] if row else None)

    start = day_bounds(first.isoformat())[0]
    end = day_bounds(following.isoformat())[0]
    days = {
        row[0]: row[1]
        for row in conn.execute(
            "SELECT date(sent_at,'+8 hours') AS day,COUNT(*) FROM messages WHERE "
            + where
            + " AND julianday(sent_at)>=julianday(?) AND julianday(sent_at)<julianday(?) GROUP BY day",
            [*params, start, end],
        )
        if row[0]
    }

    active_days = sorted(
        row[0]
        for row in conn.execute(
            "SELECT DISTINCT date(sent_at,'+8 hours') AS day FROM messages WHERE "
            + where
            + " ORDER BY day DESC LIMIT 240",
            params,
        ).fetchall()
        if row[0]
    )

    latest_focus = None
    # Priority 1 (company scope): company's primary_contact_id latest own message in allowed sources
    if is_company and sorted_allowed and isinstance(contact, str) and contact.startswith('company:'):
        co_id = contact[len('company:'):].strip()
        co_row = conn.execute(
            "SELECT primary_contact_id FROM companies WHERE account_id=? AND company_id=?",
            (account, co_id),
        ).fetchone()
        primary_cid = str(co_row[0] or '') if co_row else ''
        if primary_cid and primary_cid in set(cids):
            aph = ','.join('?' for _ in sorted_allowed)
            prow = conn.execute(
                f"SELECT date(sent_at,'+8 hours') AS day, message_id FROM messages "
                f"WHERE account_id=? AND sender_id=? AND kind NOT IN ('system','revoke') "
                f"AND julianday(sent_at) IS NOT NULL AND conversation_id IN ({aph}) "
                f"ORDER BY julianday(sent_at) DESC, message_id DESC LIMIT 1",
                [account, primary_cid, *sorted_allowed],
            ).fetchone()
            if prow and prow[0]:
                latest_focus = {'day': prow[0], 'message_id': prow[1]}

    # Priority 2: any bound scope contact's latest own message
    if latest_focus is None:
        srow = conn.execute(
            "SELECT date(sent_at,'+8 hours') AS day, message_id FROM messages WHERE "
            + where
            + " ORDER BY julianday(sent_at) DESC, message_id DESC LIMIT 1",
            params,
        ).fetchone()
        if srow and srow[0]:
            latest_focus = {'day': srow[0], 'message_id': srow[1]}

    # Priority 3 (0 own messages, e.g. outbound-only private icebreak): private chat fallback
    if edges[0] is None:
        private = [row for row in sources if row['kind'] == 'private']
        fallback, values = message_scope(conn, account, contact, sources=private, conversation_id=conversation_id)
        for i, direction in enumerate(('DESC', 'ASC')):
            row = conn.execute(
                "SELECT date(m.sent_at,'+8 hours') FROM messages m WHERE "
                + fallback
                + f' ORDER BY julianday(m.sent_at) {direction},m.message_id {direction} LIMIT 1',
                values,
            ).fetchone()
            edges[i] = row[0] if row else None
        if not active_days:
            active_days = sorted(
                row[0]
                for row in conn.execute(
                    "SELECT DISTINCT date(m.sent_at,'+8 hours') AS day FROM messages m WHERE "
                    + fallback
                    + " ORDER BY day DESC LIMIT 240",
                    values,
                ).fetchall()
                if row[0]
            )
        if latest_focus is None:
            frow = conn.execute(
                "SELECT date(m.sent_at,'+8 hours') AS day, m.message_id FROM messages m WHERE "
                + fallback
                + " ORDER BY julianday(m.sent_at) DESC, m.message_id DESC LIMIT 1",
                values,
            ).fetchone()
            if frow and frow[0]:
                latest_focus = {'day': frow[0], 'message_id': frow[1]}

    return {
        'month': month,
        'days': days,
        'speech_days': days,
        'active_days': active_days,
        'latest_day': edges[0],
        'earliest_day': edges[1],
        'latest_focus': latest_focus,
        'sources': sources,
        'timezone': 'Asia/Shanghai',
    }
