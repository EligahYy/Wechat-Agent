import json
from contextlib import closing

import httpx
import pytest

from tests.factories import make_message, make_page
from tests.test_single_customer_flow import flow, open_existing_db, review, run_next


async def organize(client, key):
    response = client.post('/api/operations', json={
        'scope': {'account_id': 'acct-1', 'contact_id': 'merchant-a'}, 'action': 'sync_and_organize',
        'idempotency_key': key, 'options': {'text_strategy': 'agent'},
    })
    assert response.status_code == 202, response.text
    with closing(open_existing_db(client.app.state.database_path)) as conn:
        return await run_next(conn, client.app.state.services)


@pytest.mark.asyncio
async def test_known_rows_are_settled_independently_and_reused(flow):
    client, _, _ = flow
    review(client)
    sent = []
    def transport(request):
        payload = json.loads(json.loads(request.content)['messages'][-1]['content'])
        rows = payload['messages']
        sent.append([r['id'] for r in rows])
        assert 'foreign' not in sent[-1]
        items = [{'id': r['id'], 'status': 'no_fact', 'reason': '无资料事实'} for r in rows]
        for item in items:
            if item['id'] == 'price':
                item.update(status='extracted', facts=[{'field':'logistics.price','value':'12 元'}])
            if item['id'] == 'bad' and len(sent) == 1:
                item['status'] = 'malformed'
        output = {'work':payload['work'], 'items':items}
        return httpx.Response(200, json={'model':'synthetic','choices':[{'finish_reason':'stop','message':{'content':json.dumps(output)}}]})
    client.app.state.services.model_transport = httpx.MockTransport(transport)
    client.app.state.services.source.pages['group-1'] = [make_page([
        make_message(message_id='price', body='确认报价 12 元'),
        make_message(message_id='bad', body='客户询问运输时效'),
        make_message(message_id='foreign', sender_id='merchant-b', body='确认报价 99 元')])]
    first = await organize(client, 'agent1')
    assert first.counts['analysis_material_completed'] < first.counts['analysis_material_total']
    assert 'resume' in first.available_actions and first.remaining == 1
    response = client.post('/api/operations',json={'action':'resume','account_id':'acct-1','operation_id':first.id})
    assert response.status_code == 202, response.text
    with closing(open_existing_db(client.app.state.database_path)) as conn:
        second = await run_next(conn,client.app.state.services)
    assert second.state == 'succeeded', second.error_code
    assert len(sent) == 2 and sent[-1] == ['bad']
    await organize(client, 'agent3')
    assert len(sent) == 2


@pytest.mark.asyncio
async def test_malformed_reply_never_issues_receipts(flow):
    client, _, _ = flow
    review(client)
    calls = []
    def transport(request):
        calls.append(request)
        return httpx.Response(200,json={'model':'synthetic','choices':[{'finish_reason':'stop','message':{'content':'{}'}}]})
    client.app.state.services.model_transport = httpx.MockTransport(transport)
    result = await organize(client,'empty')
    assert result.error_code == 'output_invalid' and len(calls) == 1
    with closing(open_existing_db(client.app.state.database_path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM agent_receipts WHERE disposition!='irrelevant'").fetchone()[0] == 0


def test_order_numbers_sharing_postcode_remain_separate():
    from wechat_agent.analysis.candidates import parse_items
    from wechat_agent.analysis.planner import Material
    material = Material('k', {'message_id':'m','revision':1,'body':'订单 ABC12345、DEF67890 备货，同邮编 10001'}, (), 'high', ())
    result = parse_items({'work':'w','items':[{'id':'m','status':'extracted','facts':[
        {'field':'shipments','value':number,'stage':'备货'} for number in ('ABC12345','DEF67890')]}]},'w',[material])
    assert {f['candidate_key'] for _, f in result['m'][1]} == {'order:ABC12345','order:DEF67890'}


@pytest.mark.asyncio
async def test_group_revoked_before_lookup_stops_second_request(flow):
    client, calls, _ = flow
    review(client)
    def transport(request):
        payload = json.loads(json.loads(request.content)['messages'][-1]['content'])
        calls.append(request)
        with closing(open_existing_db(client.app.state.database_path)) as conn, conn:
            conn.execute("INSERT INTO contact_conversation_exclusions(account_id,contact_id,conversation_id) VALUES('acct-1','merchant-a','group-1')")
        return httpx.Response(200,json={'model':'synthetic','choices':[{'finish_reason':'stop','message':{'content':json.dumps({'work':payload['work'],'items':[],'search':'收纳'})}}]})
    client.app.state.services.model_transport = httpx.MockTransport(transport)
    op = await organize(client,'scope-during-call')
    assert len(calls) == 1 and op.error_code=='scope_changed'


@pytest.mark.asyncio
async def test_crash_after_final_receipt_republishes_without_model(flow, monkeypatch):
    from wechat_agent.profiles import projection
    client, _, _ = flow
    review(client)
    provider_calls = []
    def transport(request):
        payload = json.loads(json.loads(request.content)['messages'][-1]['content'])
        provider_calls.append(payload)
        items = [{'id':row['id'],'status':'extracted','facts':[{'field':'goods.products','value':row['body']}]} for row in payload['messages']]
        return httpx.Response(200,json={'model':'synthetic','choices':[{'finish_reason':'stop','message':{'content':json.dumps({'work':payload['work'],'items':items})}}]})
    client.app.state.services.model_transport = httpx.MockTransport(transport)
    client.app.state.services.source.pages['group-1'] = [make_page([
        make_message(message_id=f'row-{i:03d}',body=f'塑料配件 {i}') for i in range(50)])]
    real = projection.publish_projection
    def interrupt(conn,snapshot,candidate,token):
        if not candidate.gaps:
            raise RuntimeError('interrupted before final projection')
        return real(conn,snapshot,candidate,token)
    with monkeypatch.context() as patch:
        patch.setattr(projection,'publish_projection',interrupt)
        first = await organize(client,'interrupted-publication')
        assert first.state == 'failed'
    before = len(provider_calls)
    final = await organize(client,'recover-publication')
    assert final.state == 'succeeded' and len(provider_calls)==before
    profile = client.get('/api/contacts/merchant-a/profile?account_id=acct-1').json()
    assert profile['model']['goods']['products']['value'] == '塑料配件 49'


@pytest.mark.asyncio
async def test_excluded_group_facts_and_evidence_disappear_on_read(flow):
    client, _, _ = flow
    review(client)
    client.app.state.services.source.pages['group-1'] = [make_page([make_message(message_id='sensitive',body='报价 33 元')])]
    def transport(req):
        p=json.loads(json.loads(req.content)['messages'][-1]['content'])
        items=[{'id':r['id'],'status':'no_fact','reason':'无事实'} for r in p['messages']]
        for i in items:
            if i['id']=='sensitive':
                i.update(status='extracted',facts=[{'field':'logistics.price','value':'33 元'}])
        return httpx.Response(200,json={'model':'synthetic','choices':[{'finish_reason':'stop','message':{'content':json.dumps({'work':p['work'],'items':items})}}]})
    client.app.state.services.model_transport=httpx.MockTransport(transport)
    assert (await organize(client,'private-fact')).state=='succeeded'
    with closing(open_existing_db(client.app.state.database_path)) as conn,conn:
        conn.execute("INSERT INTO contact_conversation_exclusions(account_id,contact_id,conversation_id) VALUES('acct-1','merchant-a','group-1')")
    path='/api/contacts/merchant-a/profile'
    response=client.get(path,params={'account_id':'acct-1'})
    assert response.json()['effective']['logistics']['price']['value'] is None
    assert client.get(path+'/evidence',params={'account_id':'acct-1','message_id':'sensitive','revision':1}).status_code==404


@pytest.mark.asyncio
async def test_provider_backoff_survives_new_operation(flow):
    client, _, _ = flow
    review(client)
    calls = []
    def transport(request):
        calls.append(request)
        return httpx.Response(429,headers={'Retry-After':'60'})
    client.app.state.services.model_transport=httpx.MockTransport(transport)
    first = await organize(client,'provider-limit')
    assert first.error_code=='rate_limited'
    again = await organize(client,'provider-limit-again')
    assert again.error_code=='model_retry_cooling_down' and len(calls)==1


@pytest.mark.asyncio
async def test_lost_response_needs_explicit_resubmission(flow):
    client, _, _ = flow
    review(client)
    calls = []
    def transport(request):
        p = json.loads(json.loads(request.content)['messages'][-1]['content'])
        calls.append(p)
        if len(calls)==1:
            raise RuntimeError('simulated lost worker after dispatch')
        items=[{'id':r['id'],'status':'no_fact','reason':'无可发布事实'} for r in p['messages']]
        return httpx.Response(200,json={'model':'synthetic','choices':[{'finish_reason':'stop',
            'message':{'content':json.dumps({'work':p['work'],'items':items})}}]})
    client.app.state.services.model_transport=httpx.MockTransport(transport)
    assert (await organize(client,'lost-response')).state=='failed'
    blocked=await organize(client,'no-silent-retry')
    assert blocked.error_code=='agent_result_unknown' and len(calls)==1
    response=client.post('/api/operations',json={'action':'resume','account_id':'acct-1','operation_id':blocked.id})
    assert response.status_code==202
    with closing(open_existing_db(client.app.state.database_path)) as conn:
        assert (await run_next(conn,client.app.state.services)).state=='succeeded'
    assert len(calls)==2


@pytest.mark.parametrize('body',['帮另外一位客户转问，德国仓 35 元，与我的订单无关。','替同事问一下，他这票发德国，运费99元。'])
def test_forwarded_third_party_order_is_excluded_before_model(body):
    from types import SimpleNamespace
    from wechat_agent.analysis.planner import plan
    from tests.test_agent_replay import snapshot
    row = dict(message_id='forward',revision=1,sender_id='merchant',sent_at='2026-12-01T10:00:00Z',
               conversation_id='group',author_state='active',kind='text',reply_to=None,
               body=body)
    reader = SimpleNamespace(messages=lambda:[row],conversations=lambda:{'group':{'kind':'group'}},
                             actors=lambda:{'merchant':{'role':'merchant'}})
    exclusions=[]
    assert plan(snapshot(),reader,exclusions)==[]
    assert len(exclusions)==1


@pytest.mark.asyncio
async def test_conditional_field_reversal_and_new_default(flow):
    client, _, _ = flow
    review(client)
    def transport(request):
        p=json.loads(json.loads(request.content)['messages'][-1]['content'])
        items=[{'id':r['id'],'status':'extracted','facts':[{'field':'goods.products','value':r['body']}]} for r in p['messages']]
        return httpx.Response(200,json={'model':'synthetic','choices':[{'finish_reason':'stop','message':{'content':json.dumps({'work':p['work'],'items':items})}}]})
    client.app.state.services.model_transport=httpx.MockTransport(transport)
    scope={'account_id':'acct-1','contact_id':'merchant-a'}
    response=client.post('/api/operations',json={'action':'sync_and_organize','scope':scope,'idempotency_key':'default-agent'})
    assert response.status_code==202 and response.json()['options']['text_strategy']=='agent'
    with closing(open_existing_db(client.app.state.database_path)) as conn:
        assert (await run_next(conn,client.app.state.services)).state=='succeeded'
    route='/api/contacts/merchant-a/profile'
    params={'account_id':'acct-1'}
    event=next(item for item in client.get(route+'/changes',params=params).json()['items'] if item['path']=='goods.products')
    target=route+'/changes/goods.products/revert'
    request={**params,'manual_version':event['manual_version'],'version':event['version']}
    assert client.post(target,json={**request,'version':request['version']+1}).status_code==409
    profile=client.post(target,json=request)
    assert profile.status_code==200,profile.text
    assert profile.json()['effective']['goods']['products']['value'] is None


@pytest.mark.asyncio
async def test_revoke_arrives_while_model_requests_evidence(flow):
    client, _, _ = flow
    review(client)
    sent=[]
    def transport(req):
        p=json.loads(json.loads(req.content)['messages'][-1]['content'])
        sent.append(p)
        msg=p['messages'][0]
        with closing(open_existing_db(client.app.state.database_path)) as conn,conn:
            conn.execute("""INSERT INTO messages(account_id,conversation_id,message_id,sender_id,sent_at,
                kind,body,source_revision,raw_json,reply_to) SELECT account_id,conversation_id,'new-revoke',
                sender_id,sent_at,'revoke','','v1','{}',message_id FROM messages WHERE account_id=? AND message_id=?""",
                ('acct-1',msg['id']))
        return httpx.Response(200,json={'model':'synthetic','choices':[{'finish_reason':'stop','message':{'content':json.dumps({'work':p['work'],'items':[],'search':'报价'})}}]})
    client.app.state.services.model_transport=httpx.MockTransport(transport)
    op=await organize(client,'revoked-mid-call')
    assert op.error_code=='material_changed' and len(sent)==1


def test_group_reply_to_another_merchant_excludes_entire_thread():
    from types import SimpleNamespace
    from wechat_agent.analysis.planner import plan
    from tests.test_agent_replay import snapshot
    rows=[dict(message_id=i,sender_id=sender,reply_to=parent,body=body,
               revision=1,sent_at='2026-12-01T10:00:00Z',conversation_id='room',kind='text',author_state='active')
          for i,sender,parent,body in [('b','another',None,'询海运价格'),('a','merchant','b','你那票海运报价99元，我自己的另算。'),
                                       ('a2','merchant','a','可以走海运')]]
    reader=SimpleNamespace(messages=lambda:rows,conversations=lambda:{'room':{'kind':'group'}},
                           actors=lambda:{s:{'role':'merchant'} for s in ('another','merchant')})
    assert plan(snapshot(),reader)==[]


@pytest.mark.asyncio
@pytest.mark.parametrize("pause_at_limit", [False, True])
async def test_truncated_batches_finish_remaining_messages_within_operation_budget(flow, monkeypatch, pause_at_limit):
    from wechat_agent.analysis import runtime
    from wechat_agent.analysis.execution import ExecutionBudget

    client, _, _ = flow
    review(client)
    originals = {f"budget-{i:03}" for i in range(149)}
    client.app.state.services.source.pages["group-1"] = [make_page([
        make_message(message_id=identifier, body="货量 55 kg") for identifier in sorted(originals)
    ])]
    sent = []
    verified = set()

    def transport(request):
        wire = json.loads(request.content)
        payload = json.loads(wire["messages"][-1]["content"])
        ids = [row["id"] for row in payload["messages"]]
        sent.append((len(ids), wire["max_tokens"]))
        assert not verified.intersection(ids)
        if len(ids) > 12:
            choice = {"finish_reason": "length", "message": {"content": "{"}}
        else:
            verified.update(ids)
            items = [{"id": identifier, "status": "no_fact", "reason": "无可发布事实"} for identifier in ids]
            choice = {"finish_reason": "stop", "message": {"content": json.dumps({"work": payload["work"], "items": items})}}
        return httpx.Response(200, json={"model": "synthetic", "choices": [choice]})

    client.app.state.services.model_transport = httpx.MockTransport(transport)
    if pause_at_limit:
        monkeypatch.setattr(runtime, "ExecutionBudget", lambda: ExecutionBudget(max_calls=5))
    operation = await organize(client, "truncated-batches")
    if pause_at_limit:
        assert operation.error_code == "analysis_budget_paused" and len(sent) == 5
        assert 0 < operation.counts["analysis_material_completed"] < operation.counts["analysis_material_total"]
        assert operation.counts["analysis_request_limit"] == 5
        response = client.post("/api/operations", json={"action": "resume", "account_id": "acct-1", "operation_id": operation.id})
        assert response.status_code == 202
        monkeypatch.setattr(runtime, "ExecutionBudget", ExecutionBudget)
        with closing(open_existing_db(client.app.state.database_path)) as conn:
            operation = await run_next(conn, client.app.state.services)
    assert operation.state == "succeeded", (operation.error_code, sent)
    assert originals <= verified
    assert operation.counts["analysis_material_completed"] == operation.counts["analysis_material_total"]
    if not pause_at_limit:
        assert sum(size > 12 for size, _ in sent) == 2
        assert sent[2][1] >= sent[0][1]
        assert len(sent) <= 20


@pytest.mark.asyncio
async def test_elapsed_budget_reports_time_limit_without_a_dispatch(flow, monkeypatch):
    from wechat_agent.analysis import runtime
    from wechat_agent.analysis.execution import ExecutionBudget

    client, calls, _ = flow
    review(client)
    monkeypatch.setattr(runtime, "ExecutionBudget", lambda: ExecutionBudget(max_elapsed_seconds=0))
    operation = await organize(client, "elapsed-limit")
    assert operation.error_code == "analysis_budget_paused" and not calls
    assert operation.counts["analysis_time_limit_seconds"] == 0
    assert "analysis_request_limit" not in operation.counts


@pytest.mark.asyncio
async def test_resume_with_one_remaining_original_can_return_a_detailed_result(flow):
    client, _, _ = flow
    review(client)
    attempts = []

    def transport(request):
        wire = json.loads(request.content)
        payload = json.loads(wire["messages"][-1]["content"])
        ids = [row["id"] for row in payload["messages"]]
        attempts.append(ids)
        if len(attempts) == 1:
            assert len(ids) > 1
            ids = ids[:-1]
        elif wire["max_tokens"] < 640:
            return httpx.Response(200, json={"model":"synthetic", "choices":[
                {"finish_reason":"length","message":{"content":"{"}}]})
        result = {"work":payload["work"], "items":[
            {"id":identifier,"status":"no_fact","reason":"无可发布事实"} for identifier in ids]}
        return httpx.Response(200, json={"model":"synthetic","choices":[
            {"finish_reason":"stop","message":{"content":json.dumps(result)}}]})

    client.app.state.services.model_transport = httpx.MockTransport(transport)
    partial = await organize(client, "last-original")
    assert "resume" in partial.available_actions
    response = client.post("/api/operations", json={"action":"resume","account_id":"acct-1","operation_id":partial.id})
    assert response.status_code == 202
    with closing(open_existing_db(client.app.state.database_path)) as conn:
        final = await run_next(conn, client.app.state.services)
    assert final.state == "succeeded", final.error_code
    assert attempts[1:] == [[attempts[0][-1]]]
