"""Versioned field projection for one frozen organizer run."""
import json
from uuid import uuid4
from ..source.repository import transaction
from ..model.contracts import ModelCallError
from .publisher import check_inputs, publish


def publication_snapshot(conn, snapshot, token):
    """Each projection has an independent id; advance only over this run's own writes."""
    with transaction(conn):
        _, head, reason = check_inputs(conn, snapshot, token)
        if reason:
            raise ModelCallError(reason)
        version = head['version'] if head else 0
        if version != snapshot.profile_version:
            own = conn.execute("""SELECT 1 FROM agent_outcomes o JOIN profile_versions p
                ON p.account_id=o.account_id AND p.contact_id=o.contact_id AND p.snapshot_id=o.snapshot_id
                WHERE o.account_id=? AND o.contact_id=? AND o.operation_id=? AND p.version=?""",
                (snapshot.key.account_id,snapshot.key.contact_id,token.operation_id,version)).fetchone()
            if not own:
                raise ModelCallError('profile_changed')
        result = snapshot.model_copy(update={'id': str(uuid4()), 'profile_version':version})
        conn.execute("""INSERT INTO snapshots(account_id,contact_id,snapshot_id,manifest_json,payload_json,material_fingerprint)
            SELECT account_id,contact_id,?,?,'{}',material_fingerprint FROM snapshots WHERE account_id=? AND snapshot_id=?""",
            (result.id,result.model_dump_json(),snapshot.key.account_id,snapshot.id))
        conn.execute("""INSERT INTO agent_snapshot_sources VALUES(?,?,COALESCE(
            (SELECT source_id FROM agent_snapshot_sources WHERE account_id=? AND snapshot_id=?),?))""",
            (snapshot.key.account_id,result.id,snapshot.key.account_id,snapshot.id,snapshot.id))
    return result


def publish_projection(conn, snapshot, candidate, token):
    return publish(conn,publication_snapshot(conn,snapshot,token),candidate,token)


def visible_model(conn, key, model):
    """Check entire support groups against current scope and message revisions."""
    from ..contacts.conversations import CONTACT_CONVERSATIONS_SQL, conversation_params
    from .contracts import Communication, Fact
    from .field_changes import apply_reversions
    apply_reversions(conn,key,model)
    frozen = conn.execute("""SELECT json_extract(s.payload_json,'$.actors') FROM agent_outcomes o
        JOIN resolved_snapshots s ON s.account_id=o.account_id AND s.snapshot_id=o.snapshot_id
        WHERE o.account_id=? AND o.contact_id=?""",(key.account_id,key.contact_id)).fetchone()
    actors = json.loads(frozen[0]) if frozen else {}
    rows = conn.execute(f"""
        SELECT m.message_id,m.revision,m.sender_id,author.role_version,author.is_self
        FROM messages m JOIN contacts author ON author.account_id=m.account_id AND author.contact_id=m.sender_id
        WHERE m.account_id=? AND author.identity_state='active'
        AND m.conversation_id IN ({CONTACT_CONVERSATIONS_SQL}) AND NOT EXISTS(
        SELECT 1 FROM messages revoke WHERE revoke.account_id=m.account_id
        AND revoke.conversation_id=m.conversation_id AND revoke.kind='revoke' AND revoke.reply_to=m.message_id)
        """,(key.account_id,*conversation_params(key)))
    allowed = {(identifier,revision) for identifier,revision,sender,version,is_self in rows
               if sender in actors and actors[sender]['role_version']==version and actors[sender]['is_self']==bool(is_self)}
    def supported(value):
        refs = value.get('sources', [])
        return all((ref['message_id'],ref['revision']) in allowed for ref in refs)
    for group in ('goods','logistics'):
        for name, fact in model[group].items():
            if not supported(fact):
                model[group][name] = Fact().model_dump()
    if not supported(model['communication']['summary']):
        model['communication'] = Communication().model_dump()
    model['shipments'] = [b for b in model['shipments'] if supported(b)
                          and all(supported(f) for f in [*b['goods'],*b['logistics']])]
    return model
