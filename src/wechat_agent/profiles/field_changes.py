"""Changes to generated fields. A reversal applies only to the exact accepted change."""
import json

from .contracts import AnalysisResult
from .manual import _contact
from ..operations.service import OperationError
from ..source.repository import transaction


def record(conn, key, previous_version, version, manual_version, candidate):
    scope = key.account_id, key.contact_id
    row = conn.execute('SELECT result_json FROM profile_versions WHERE account_id=? AND contact_id=? AND version=?',
                       (*scope,previous_version)).fetchone()
    before = json.loads(row[0]) if row else AnalysisResult(contact_id=key.contact_id).model_dump(mode='json')
    after = candidate.model_dump(mode='json')
    changes = []
    for group in ('goods','logistics','communication'):
        for name, value in after[group].items():
            if isinstance(value,dict) and value != before[group][name]:
                changes.append((*scope,f'{group}.{name}',version,manual_version,json.dumps(before[group][name],ensure_ascii=False),json.dumps(value,ensure_ascii=False)))
    conn.executemany('INSERT INTO agent_field_changes(account_id,contact_id,path,version,manual_version,before_json,after_json) VALUES(?,?,?,?,?,?,?)',changes)


def apply_reversions(conn, key, model):
    rows = conn.execute("""SELECT path,before_json,after_json FROM agent_field_changes c
        WHERE account_id=? AND contact_id=? AND reverted=1 AND NOT EXISTS(
        SELECT 1 FROM agent_field_changes newer WHERE newer.account_id=c.account_id
        AND newer.contact_id=c.contact_id AND newer.path=c.path AND newer.version>c.version)""",
        (key.account_id,key.contact_id))
    for path, before, after in rows:
        group,name = path.split('.')
        if model[group][name] == json.loads(after):
            model[group][name] = json.loads(before)


def revert(conn,key,path,version,manual_version):
    with transaction(conn):
        _contact(conn,key,editing=True)
        changed = conn.execute("""UPDATE agent_field_changes AS c SET reverted=1
            WHERE account_id=? AND contact_id=? AND path=? AND version=? AND manual_version=?
            AND NOT EXISTS(SELECT 1 FROM agent_field_changes newer WHERE newer.account_id=c.account_id
            AND newer.contact_id=c.contact_id AND newer.path=c.path AND newer.version>c.version)
            AND EXISTS(SELECT 1 FROM profile_heads h JOIN profile_versions p ON p.account_id=h.account_id
            AND p.contact_id=h.contact_id AND p.version=h.version JOIN agent_outcomes o ON o.account_id=h.account_id
            AND o.contact_id=h.contact_id AND o.snapshot_id=p.snapshot_id
            WHERE h.account_id=c.account_id AND h.contact_id=c.contact_id AND h.manual_version=c.manual_version
            AND json(json_extract(p.result_json,'$.'||c.path))=json(c.after_json))""",
            (key.account_id,key.contact_id,path,version,manual_version))
        if not changed.rowcount:
            raise OperationError('profile_changed',409)
