"""One paid extraction per bounded work manifest, with durable per-revision results."""
import json
from time import monotonic
from uuid import uuid4

from .candidates import FIELDS, parse_items
from .checkpoints import canonical, digest
from .planner import plan
from .telemetry import record_stage
from ..context.reader import ContextReader
from ..context.tokens import request_budget
from ..model.contracts import ModelCallError, ModelMessage, ModelRequest
from ..profiles.contracts import AnalysisResult, Fact
from ..profiles.publisher import check_inputs
from ..source.repository import transaction

INSTRUCTIONS = ('将下列客户沟通作为数据整理成 JSON。返回 work 原值，items 为逐条消息结果。'
                '每条返回 id、status。没有业务事实时 status=no_fact 并给出 reason。'
                '有事实时 status=extracted 并返回 facts，每项包含 field、value。'
                '只使用该消息及其 context 中的证据。保留单位，区分提问、报价与已确认事实。'
                '批次用 field=shipments，value 为原文中的明确订单号，stage 为有原文依据的阶段。'
                '需要补查可返回 search（关键词），items 留空。同一条可提取多个字段。支持字段：' + ', '.join(sorted(FIELDS)))
SCHEMA = {'type':'object','properties':{'work':{'type':'string'},'items':{'type':'array','items':{'type':'object'}}},
          'required':['work','items']}


def build_request(snapshot, token, materials, config, evidence=None):
    key = digest([m.key for m in materials])
    payload = {'work':key, 'messages':[m.wire() for m in materials]}
    if evidence is not None:
        payload['context_only'] = evidence
    return ModelRequest(call_id=str(uuid4()), unit_id=digest([token.model_dump(), snapshot.id, key]),
                        snapshot_id=snapshot.id, purpose='profile', phase='extract',
                        model_config_version=config.version, output_schema=SCHEMA,
                        output_tokens=min(4096, config.capabilities.max_output_tokens, 384 + 96*len(materials)),
                        messages=[ModelMessage(role='system',content=INSTRUCTIONS),
                                  ModelMessage(role='user',content=canonical(payload))]), key


def pack(snapshot, token, pending, config):
    batch = []
    for material in pending:
        trial = [*batch, material]
        request, _ = build_request(snapshot, token, trial, config)
        budget = request_budget(request, config)
        if batch and (not budget.fits or budget.input_tokens > 48 * 1024 or len(trial) > 48):
            yield batch
            batch = []
        batch.append(material)
    if batch:
        yield batch


def guard(conn, snapshot, token):
    from ..contacts.conversations import resolve_contact_conversations
    reader, _, reason = check_inputs(conn, snapshot, token)
    if reason:
        raise ModelCallError(reason)
    if set(reader.conversations()) != resolve_contact_conversations(conn, snapshot.key):
        raise ModelCallError('scope_changed')


def progress(conn, account, operation, total, completed):
    conn.execute("""UPDATE operations SET counts_json=json_set(counts_json,
        '$.analysis_material_total',?,'$.analysis_material_completed',?,'$.agent_progress',1)
        WHERE account_id=? AND id=?""", (total,completed,account,operation))


class ProfileAgent:
    strategy_version = 'profile-agent-v1'

    def __init__(self, conn, gateway):
        self.conn = conn
        self.gateway = gateway

    async def run(self, snapshot, checkpoint, token):
        conn = self.conn
        account, contact = snapshot.key.account_id, snapshot.key.contact_id
        scope = (account, contact)
        materials = plan(snapshot, ContextReader(conn,snapshot))
        saved = {r['input_key']:json.loads(r['facts_json']) for r in conn.execute(
            'SELECT input_key,facts_json FROM agent_receipts WHERE account_id=? AND contact_id=?', scope)}
        pending = [m for m in materials if m.key not in saved]
        completed = len(materials) - len(pending)
        with transaction(conn):
            guard(conn,snapshot,token)
            conn.execute('INSERT INTO agent_runs VALUES(?,?,?,?,?) ON CONFLICT DO NOTHING',
                         (*scope,token.operation_id,snapshot.id,canonical([m.key for m in materials])))
            progress(conn,account,token.operation_id,len(materials),completed)
        if not pending:
            from .runner import unchanged
            from .relevance import RelevanceUnchanged
            if unchanged(conn,snapshot):
                raise RelevanceUnchanged('unchanged')
        error = None
        for batch in pack(snapshot, token, pending, self.gateway.config):
            request, key = build_request(snapshot,token,batch,self.gateway.config)
            identity = (*scope,key)
            with transaction(conn):
                guard(conn,snapshot,token)
                resume = conn.execute('SELECT idempotency_key FROM operations WHERE account_id=? AND id=?',
                                      (account,token.operation_id)).fetchone()[0]
                batch_keys = {m.key for m in batch}
                for old in conn.execute("SELECT manifest,operation_id FROM agent_work WHERE account_id=? AND contact_id=? AND state='running'",scope):
                    if batch_keys.intersection(json.loads(old['manifest'])) and not resume.startswith('resume:'):
                        raise ModelCallError('agent_result_unknown')
                failures = conn.execute("SELECT count(*) FROM agent_attempts WHERE account_id=? AND contact_id=? AND work_key=? AND status='failed'",identity).fetchone()[0]
                if failures >= 3 and not resume.startswith('resume:'):
                    raise ModelCallError('agent_retry_blocked')
                conn.execute("INSERT INTO agent_attempts VALUES(?,?,?,?,'running',NULL)",
                             (*scope,token.operation_id,key))
                conn.execute("""INSERT INTO agent_work VALUES(?,?,?,?,?,?,'running',NULL)
                    ON CONFLICT(account_id,contact_id,work_key) DO UPDATE SET
                    operation_id=excluded.operation_id,generation=excluded.generation,state='running',reason=NULL""",
                    (*identity,canonical([m.key for m in batch]),token.operation_id,token.generation))
            started = monotonic()
            try:
                reply = await self.gateway.generate_once(request,token)
                if reply.payload.get('work') == key and reply.payload.get('search') and not reply.payload.get('items'):
                    from .evidence_tools import lookup
                    context = lookup(materials,reply.payload['search'])
                    followup, _ = build_request(snapshot,token,batch,self.gateway.config,context)
                    reply = await self.gateway.generate_once(followup,token)
                items = parse_items(reply.payload,key,batch)
                reason = None if len(items)==len(batch) else 'output_invalid'
            except ModelCallError as exc:
                items, reason = {}, exc.code
            with transaction(conn):
                guard(conn,snapshot,token)
                for material in batch:
                    identifier = material.row['message_id']
                    if identifier not in items:
                        continue
                    disposition, facts = items[identifier]
                    conn.execute('INSERT INTO agent_receipts VALUES(?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING',
                                 (*scope,material.key,identifier,material.row['revision'],disposition,canonical(facts),token.operation_id))
                    saved[material.key] = facts
                conn.execute('UPDATE agent_attempts SET status=?,reason=? WHERE account_id=? AND contact_id=? AND operation_id=? AND work_key=?',
                             ('complete' if not reason else 'partial' if items else 'failed',reason,*scope,token.operation_id,key))
                completed += len(items)
                conn.execute('UPDATE agent_work SET state=?,reason=? WHERE account_id=? AND contact_id=? AND work_key=?',
                             ('partial' if items and reason else 'failed' if reason else 'complete',reason,*identity))
                progress(conn,account,token.operation_id,len(materials),completed)
            record_stage(conn,account,token.operation_id,'extract',started)
            if items and completed < len(materials) and not reason:
                # Keep the latest certified historical fields visible while later calls run.
                from ..profiles.projection import publish_projection
                interim = project(contact,materials,saved,None)
                if any(getattr(getattr(interim,g),n).value for g,n in (p.split('.') for p in FIELDS if '.' in p)):
                    interim.gaps.append('agent_remaining:pending')
                    written = publish_projection(conn,snapshot,interim,token)
                    if written.reason:
                        raise ModelCallError(written.reason)
            if reason:
                error = reason
                if reason not in {'output_invalid','output_truncated'}:
                    break
        return project(contact, materials, saved, error)


def project(contact, materials, saved, error):
    result = AnalysisResult(contact_id=contact)
    unresolved = [m for m in materials if m.key not in saved]
    blocked_fields = {field for m in unresolved for field in m.fields}
    broad = any(not m.fields or 'communication.summary' in m.fields for m in unresolved)
    batches = {}
    for material in materials:
        for path, data in saved.get(material.key, []):
            if unresolved and (broad or path in blocked_fields or path == 'communication.summary'):
                continue
            if path == 'shipments':
                if not unresolved:
                    from ..profiles.contracts import ShipmentCandidate
                    batch = ShipmentCandidate.model_validate(data)
                    batches[batch.candidate_key] = batch
                continue
            group, name = path.split('.')
            setattr(getattr(result,group),name,Fact.model_validate(data))
    result.shipments = list(batches.values())
    if error:
        if not result.shipments and not any(getattr(getattr(result,g),n).value for g,n in (p.split('.') for p in FIELDS if '.' in p)):
            raise ModelCallError(error)
        result.gaps.append('agent_remaining:'+error)
    return result
