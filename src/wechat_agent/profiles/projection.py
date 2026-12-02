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
        conn.execute("""INSERT INTO snapshots(account_id,contact_id,snapshot_id,manifest_json,payload_json)
            SELECT account_id,contact_id,?,?,payload_json FROM snapshots WHERE account_id=? AND snapshot_id=?""",
            (result.id,result.model_dump_json(),snapshot.key.account_id,snapshot.id))
    return result


def publish_projection(conn, snapshot, candidate, token):
    return publish(conn,publication_snapshot(conn,snapshot,token),candidate,token)
