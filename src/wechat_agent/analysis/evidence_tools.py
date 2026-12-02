"""Search only material admitted by this customer snapshot."""
from .checkpoints import canonical


def lookup(materials, query):
    if not isinstance(query,str) or not 2 <= len(query.strip()) <= 80:
        return []
    needle = query.strip().casefold()
    selected = []
    for material in reversed(materials):
        row = material.row
        if needle not in row['body'].casefold():
            continue
        candidate = {'id':row['message_id'], 'revision':row['revision'], 'body':row['body']}
        if len(canonical([*selected,candidate]).encode()) <= 8192:
            selected.append(candidate)
        if len(selected) == 8:
            break
    return selected
