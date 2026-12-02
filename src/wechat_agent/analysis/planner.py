"""Select only attributable material. Cache identities include the exact supporting text."""
from dataclasses import dataclass
from .checkpoints import digest
from ..context.relevance import RULE_VERSION, classify_messages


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


def plan(snapshot, reader):
    rows = reader.messages()
    rooms, actors = reader.conversations(), reader.actors()
    entries = classify_messages(snapshot, rows, actors, rooms).entries
    scope = [snapshot.key.model_dump(), snapshot.versions, snapshot.role_version,
             snapshot.manual_version, snapshot.scope_version, RULE_VERSION]
    known = {}
    materials = []
    for row, entry in zip(rows, entries, strict=True):
        room = row['conversation_id']
        parent = known.get((room, row.get('reply_to')))
        owned = row['sender_id'] == snapshot.key.contact_id
        private = rooms[room]['kind'] == 'private'
        linked = parent is not None and actors.get(row['sender_id'], {}).get('role') != 'merchant'
        if not (owned or private or linked) or not entry.usable or not row['body'].strip():
            continue
        if row['kind'] not in {'text','quote'}:
            continue
        context = (parent,) if parent else ()
        known[(room, row['message_id'])] = {'id':row['message_id'], 'revision':row['revision'],
                                            'body':row['body'], 'sender':row['sender_id']}
        if entry.level == 'medium' and not entry.field_paths and not parent and not entry.needs_review:
            continue
        key = digest([scope, row, context, entry.level, entry.field_paths])
        materials.append(Material(key, row, context, entry.level, entry.field_paths))
    return materials
