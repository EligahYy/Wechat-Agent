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
    second = await organize(client, 'agent2')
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
        assert conn.execute('SELECT COUNT(*) FROM agent_receipts').fetchone()[0] == 0


def test_order_numbers_sharing_postcode_remain_separate():
    from wechat_agent.analysis.candidates import parse_items
    from wechat_agent.analysis.planner import Material
    material = Material('k', {'message_id':'m','revision':1,'body':'订单 ABC12345、DEF67890 备货，同邮编 10001'}, (), 'high', ())
    result = parse_items({'work':'w','items':[{'id':'m','status':'extracted','facts':[
        {'field':'shipments','value':number,'stage':'备货'} for number in ('ABC12345','DEF67890')]}]},'w',[material])
    assert {f['candidate_key'] for _, f in result['m'][1]} == {'order:ABC12345','order:DEF67890'}
