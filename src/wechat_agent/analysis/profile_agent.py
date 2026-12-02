"""One paid extraction per bounded work manifest, with durable per-revision results."""
import json
from collections import deque
from time import monotonic
from uuid import uuid4

from .candidates import FIELDS, parse_items
from .checkpoints import canonical, digest
from .planner import plan
from .evidence_tools import lookup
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
                '批次用 field=shipments，value 为原文中的明确订单号，stage 为有原文依据的阶段；同单分批时 lot 填明确的批次标识。'
                '补证事实的 sources 数组须包含当前消息 id 和所用补证 id。归纳非原文字面值时提供原文 quote。'
                '主体非本客户或代他人询问时返回 no_fact。补查 search 可填关键词、ref:原文ID 或 order:订单号，items 留空。同一条可提取多个字段。支持字段：' + ', '.join(sorted(FIELDS)))
MAX_BATCH_OUTPUT_TOKENS = 4096
SCHEMA = {'type':'object','properties':{'work':{'type':'string'},'items':{'type':'array','items':{'type':'object'}}},
          'required':['work','items']}


def provider_schema():
    # Providers using strict JSON Schema require every property, including nullable ones.
    def obj(properties):
        return {'type':'object','properties':properties,'required':list(properties),'additionalProperties':False}
    string = {'type':'string'}
    optional = {'type':['string','null']}
    fact = obj({'field':{'type':'string','enum':sorted(FIELDS)},'value':string,'stage':optional,
                'lot':optional,'quote':optional,'sources':{'type':'array','items':string}})
    item = obj({'id':string,'status':{'type':'string','enum':['no_fact','extracted']},'reason':optional,
                'facts':{'type':'array','items':fact}})
    return obj({'work':string,'search':optional,'items':{'type':'array','items':item}})


def build_request(snapshot, token, materials, config, evidence=None, *, output_floor=0):
    key = digest([m.key for m in materials])
    payload = {'work':key, 'messages':[m.wire() for m in materials]}
    if evidence is not None:
        payload['context_only'] = evidence
    request = ModelRequest(call_id=str(uuid4()), unit_id=digest([token.model_dump(), snapshot.id, key]),
                        snapshot_id=snapshot.id, purpose='profile', phase='extract',
                        model_config_version=config.version, output_schema=provider_schema() if config.response_mode=='json_schema' else SCHEMA,
                        output_tokens=min(MAX_BATCH_OUTPUT_TOKENS, config.capabilities.max_output_tokens, 384 + 96*len(materials)),
                        messages=[ModelMessage(role='system',content=INSTRUCTIONS),
                                  ModelMessage(role='user',content=canonical(payload))])
    if output_floor > request.output_tokens:
        # A smaller input batch can still need the original output allowance.
        enlarged = request.model_copy(update={'output_tokens': min(output_floor, config.capabilities.max_output_tokens)})
        budget = request_budget(enlarged, config)
        available = budget.context_tokens - budget.input_tokens - budget.safety_tokens
        output = min(enlarged.output_tokens, available)
        if output > request.output_tokens:
            request = enlarged.model_copy(update={'output_tokens': output})
    return request, key


def pack(snapshot, token, pending, config):
    batch = []
    for material in pending:
        trial = [*batch, material]
        request, _ = build_request(snapshot, token, trial, config)
        budget = request_budget(request, config)
        if batch and (any(m.row["message_id"] == material.row["message_id"] for m in batch) or not budget.fits or budget.input_tokens > 48 * 1024 or len(trial) > 48):
            yield batch
            batch = []
        batch.append(material)
    if batch:
        yield batch


def fragments(snapshot, token, material, config):
    """Split a single long message on Unicode boundaries; each part has a stable identity."""
    from dataclasses import replace
    body = material.row['body']
    def part(start, end):
        return replace(material, key=digest([material.key, start, end]),
                       row={**material.row, 'body':body[start:end]})
    def fits(candidate):
        req, _ = build_request(snapshot, token, [candidate], config)
        budget = request_budget(req, config)
        return budget.fits and budget.input_tokens <= 48 * 1024
    if fits(material):
        return [material]
    if not fits(part(0,1)):
        raise ModelCallError('context_reference_too_large')
    parts = []
    start = 0
    while start < len(body):
        low, high = start + 1, min(len(body), start + 48 * 1024)
        while low < high:
            mid = (low + high + 1) // 2
            if fits(part(start,mid)):
                low = mid
            else:
                high = mid - 1
        fragment = part(start,low)
        if not fits(fragment):
            raise ModelCallError('context_reference_too_large')
        parts.append(fragment)
        start = low
    return parts


def guard(conn, snapshot, token):
    from ..contacts.conversations import resolve_contact_conversations
    reader, _, reason = check_inputs(conn, snapshot, token)
    if reason:
        raise ModelCallError(reason)
    revoked = conn.execute("""WITH frozen(id) AS (
        SELECT json_extract(value,'$.message_id') FROM snapshots s,json_each(s.manifest_json,'$.material_refs')
        WHERE s.account_id=? AND s.snapshot_id=?)
        SELECT 1 FROM messages r WHERE r.account_id=? AND r.kind='revoke'
        AND r.reply_to IN (SELECT id FROM frozen) AND r.message_id NOT IN (SELECT id FROM frozen)
        LIMIT 1""",(snapshot.key.account_id,snapshot.id,snapshot.key.account_id)).fetchone()
    if revoked:
        raise ModelCallError('material_changed')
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
        # The builder only reuses a published snapshot id when its complete input fingerprint matches.
        current = conn.execute("""SELECT r.material_keys FROM agent_outcomes o JOIN agent_runs r
            ON r.account_id=o.account_id AND r.contact_id=o.contact_id AND r.operation_id=o.operation_id
            WHERE o.account_id=? AND o.contact_id=? AND o.snapshot_id=?
            AND o.outcome IN ('updated','no_findings')""",(*scope,snapshot.id)).fetchone()
        if current:
            from .relevance import RelevanceUnchanged
            with transaction(conn):
                guard(conn,snapshot,token)
                total = len(json.loads(current[0]))
                progress(conn,account,token.operation_id,total,total)
            raise RelevanceUnchanged('unchanged')
        excluded = []
        materials = plan(snapshot, ContextReader(conn,snapshot),excluded)
        parts = {m.key:fragments(snapshot,token,m,self.gateway.config) for m in materials}
        part_keys = [p.key for group in parts.values() for p in group]
        saved = {}
        for receipt in conn.execute("""SELECT input_key,facts_json,lookup_json FROM agent_receipts
                WHERE account_id=? AND contact_id=? AND input_key IN (SELECT value FROM json_each(?))""",
                (*scope,canonical(part_keys))):
            if receipt['lookup_json']:
                query, signature = json.loads(receipt['lookup_json'])
                if digest(lookup(materials,query)) != signature:
                    continue
            saved[receipt['input_key']] = json.loads(receipt['facts_json'])
        def settled_facts():
            return {key:[fact for part in group for fact in saved[part.key]]
                    for key,group in parts.items() if all(part.key in saved for part in group)}
        pending = [part for group in parts.values() for part in group if part.key not in saved]
        completed = len(settled_facts())
        with transaction(conn):
            guard(conn,snapshot,token)
            conn.executemany("""INSERT OR IGNORE INTO agent_receipts
                (account_id,contact_id,input_key,message_id,revision,disposition,facts_json,operation_id)
                VALUES(?,?,?,?,?,'irrelevant','[]',?)""",
                ((*scope,key,identifier,revision,token.operation_id) for key,identifier,revision in excluded))
            conn.execute('INSERT INTO agent_runs VALUES(?,?,?,?,?) ON CONFLICT DO NOTHING',
                         (*scope,token.operation_id,snapshot.id,canonical([m.key for m in materials])))
            progress(conn,account,token.operation_id,len(materials),completed)
        if not pending:
            from .runner import unchanged
            from .relevance import RelevanceUnchanged
            settled = conn.execute("""SELECT o.outcome FROM agent_outcomes o JOIN profile_heads h
                ON h.account_id=o.account_id AND h.contact_id=o.contact_id JOIN profile_versions p
                ON p.account_id=h.account_id AND p.contact_id=h.contact_id AND p.version=h.version
                WHERE o.account_id=? AND o.contact_id=? AND o.snapshot_id=p.snapshot_id""",scope).fetchone()
            if settled and settled[0] in ('updated','no_findings') and unchanged(conn,snapshot):
                raise RelevanceUnchanged('unchanged')
        error = None
        batches = deque(pack(snapshot, token, pending, self.gateway.config))
        batch_limit = None
        output_floor = 0
        while batches:
            batch = batches.popleft()
            if batch_limit and len(batch) > batch_limit:
                batches.appendleft(batch[batch_limit:])
                batch = batch[:batch_limit]
            # A lone original cannot be split into smaller batches on a length
            # response, including when it is the only receipt missing on resume.
            batch_floor = MAX_BATCH_OUTPUT_TOKENS if len(batch) == 1 else output_floor
            request, key = build_request(snapshot, token, batch, self.gateway.config, output_floor=batch_floor)
            identity = (*scope,key)
            with transaction(conn):
                guard(conn,snapshot,token)
                resume = conn.execute('SELECT idempotency_key FROM operations WHERE account_id=? AND id=?',
                                      (account,token.operation_id)).fetchone()[0]
                batch_keys = {m.key for m in batch}
                for old in conn.execute("SELECT manifest,operation_id FROM agent_work WHERE account_id=? AND contact_id=? AND state='running'",scope):
                    if batch_keys.intersection(json.loads(old['manifest'])) and not resume.startswith('resume:'):
                        raise ModelCallError('agent_result_unknown')
                failures = conn.execute("SELECT count(*) FROM agent_attempts WHERE account_id=? AND contact_id=? AND work_key=? AND status='failed' AND reason NOT IN ('model_retry_cooling_down','analysis_budget_paused')",identity).fetchone()[0]
                if failures >= 3 and not resume.startswith('resume:'):
                    raise ModelCallError('agent_retry_blocked')
                conn.execute("INSERT INTO agent_attempts VALUES(?,?,?,?,'running',NULL)",
                             (*scope,token.operation_id,key))
                conn.execute("""INSERT INTO agent_work VALUES(?,?,?,?,?,?,'running',NULL)
                    ON CONFLICT(account_id,contact_id,work_key) DO UPDATE SET
                    operation_id=excluded.operation_id,generation=excluded.generation,state='running',reason=NULL""",
                    (*identity,canonical([m.key for m in batch]),token.operation_id,token.generation))
            started = monotonic()
            context, dependency = [], None
            try:
                reply = await self.gateway.generate_once(request,token)
                if reply.payload.get('work') == key and reply.payload.get('search') and not reply.payload.get('items'):
                    with transaction(conn):
                        guard(conn,snapshot,token)
                    context = lookup(materials,reply.payload['search'])
                    dependency = canonical([reply.payload['search'],digest(context)])
                    followup, _ = build_request(snapshot,token,batch,self.gateway.config,context,output_floor=batch_floor)
                    reply = await self.gateway.generate_once(followup,token)
                items = parse_items(reply.payload,key,batch,context)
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
                    conn.execute('INSERT OR REPLACE INTO agent_receipts VALUES(?,?,?,?,?,?,?,?,?)',
                                 (*scope,material.key,identifier,material.row['revision'],disposition,canonical(facts),token.operation_id,dependency))
                    saved[material.key] = facts
                conn.execute('UPDATE agent_attempts SET status=?,reason=? WHERE account_id=? AND contact_id=? AND operation_id=? AND work_key=?',
                             ('complete' if not reason else 'partial' if items else 'failed',reason,*scope,token.operation_id,key))
                completed = len(settled_facts())
                conn.execute('UPDATE agent_work SET state=?,reason=? WHERE account_id=? AND contact_id=? AND work_key=?',
                             ('partial' if items and reason else 'failed' if reason else 'complete',reason,*identity))
                progress(conn,account,token.operation_id,len(materials),completed)
            record_stage(conn,account,token.operation_id,'extract',started)
            if reason in {'output_truncated','model_reasoning_output_exhausted'} and len(batch)>1:
                # Retry strictly smaller batches. Subsequent work shares the learned
                # width and every dispatch still reserves the operation-wide budget.
                batch_limit = len(batch) // 2
                output_floor = max(output_floor, request.output_tokens)
                batches.appendleft(batch)
                continue
            if items and completed < len(materials) and not reason:
                # Keep the latest certified historical fields visible while later calls run.
                from ..profiles.projection import publish_projection
                interim = project(contact,materials,settled_facts(),None)
                if any(getattr(getattr(interim,g),n).value for g,n in (p.split('.') for p in FIELDS if '.' in p)):
                    interim.gaps.append('agent_remaining:pending')
                    written = publish_projection(conn,snapshot,interim,token)
                    if written.reason:
                        raise ModelCallError(written.reason)
            if reason:
                error = reason
                if reason not in {'output_invalid','output_truncated'}:
                    break
        return project(contact, materials, settled_facts(), error)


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
