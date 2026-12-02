"""Bounded read-only lookups over material admitted for the frozen customer."""
import re
from .checkpoints import canonical


def lookup(materials, query):
    if not isinstance(query,str) or not 2 <= len(query.strip()) <= 80:
        return []
    kind, sep, value = query.strip().partition(':')
    if not sep or kind not in {'ref','order'}:
        kind, value = 'text', query.strip()
    if not value.strip():
        return []
    order = re.compile(r'(?<![a-zA-Z0-9-])'+re.escape(value)+r'(?![a-zA-Z0-9-])',re.I) if kind=='order' else None
    selected = []
    for material in reversed(materials):
        row = material.row
        if kind=='ref':
            matches = value in (row['message_id'],row.get('reply_to'))
        elif order:
            matches = bool(order.search(row['body']))
        else:
            matches = value.casefold() in row['body'].casefold()
        if matches:
            candidate = {'id':row['message_id'],'revision':row['revision'],'body':row['body']}
            if len(canonical([*selected,candidate]).encode()) <= 8192:
                selected.append(candidate)
            if len(selected)==8:
                break
    return selected
