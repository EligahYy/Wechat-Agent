"""Select only attributable material. Cache identities include the exact supporting text."""
from dataclasses import dataclass
import re
from .checkpoints import digest
from ..context.relevance import RULE_VERSION, classify_messages


THIRD_PARTY = re.compile(r'代转|转问|(?:帮|替|受).{0,14}(?:客户|同事|朋友|同行|别人|同学|老板|对方)'
                         r'|与我.{0,8}无关|其他客户|另[一位个]+客户|(?:他|她|对方|别人)(?:们)?(?:的|这票|那票|这单|那单|要发|要走)')


@dataclass(frozen=True)
class Material:
    key: str
    row: dict
    context: tuple
    level: str
    fields: tuple

    def wire(self):
        return {'id': self.row['message_id'], 'room': self.row['conversation_id'],
                'sender': self.row['sender_id'], 'time': self.row['sent_at'], 'body': self.row['body'],
                'context': list(self.context)}


def plan(snapshot, reader, excluded=None):
    rows = reader.messages()
    rooms, actors = reader.conversations(), reader.actors()
    entries = classify_messages(snapshot, rows, actors, rooms).entries
    scope = [snapshot.key.model_dump(), snapshot.versions, snapshot.role_version,
             snapshot.manual_version, snapshot.scope_version, RULE_VERSION]
    revoked = {(r['conversation_id'], r.get('reply_to')) for r in rows if r['kind']=='revoke'}
    known = {}
    materials = []
    for row, entry in zip(rows, entries, strict=True):
        room = row['conversation_id']
        forwarded = THIRD_PARTY.search(row['body'])
        def exclude(reason):
            if excluded is not None:
                excluded.append((digest([scope,row['message_id'],row['revision'],reason]),row['message_id'],row['revision']))
        if forwarded or (room,row['message_id']) in revoked:
            exclude('forwarded' if forwarded else 'revoked')
            continue
        parent = known.get((room, row.get('reply_to')))
        owned = row['sender_id'] == snapshot.key.contact_id
        private = rooms[room]['kind'] == 'private'
        if not private and row.get('reply_to') and parent is None:
            # An unresolved or excluded thread cannot be attributed afresh by its latest sender.
            exclude('reply_outside_customer')
            continue
        linked = parent is not None and actors.get(row['sender_id'], {}).get('role') != 'merchant'
        if not (owned or private or linked) or not entry.usable or not row['body'].strip():
            exclude(entry.reason_codes)
            continue
        if row['kind'] not in {'text','quote'}:
            exclude('unsupported_kind')
            continue
        context = (parent,) if parent else ()
        known[(room, row['message_id'])] = {'id':row['message_id'], 'revision':row['revision'],
                                            'body':row['body'], 'sender':row['sender_id']}
        if entry.level == 'medium' and not entry.field_paths and not parent and not entry.needs_review:
            exclude('context_only')
            continue
        key = digest([scope, row, context, entry.level, entry.field_paths, actors.get(row['sender_id']),
                      [actors.get(r['sender']) for r in context]])
        materials.append(Material(key, row, context, entry.level, entry.field_paths))
    return materials
