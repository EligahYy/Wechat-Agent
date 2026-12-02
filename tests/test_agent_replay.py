from types import SimpleNamespace
from datetime import datetime, timezone
import pytest
from tests.test_single_customer_flow import flow

from wechat_agent.analysis.planner import Material, plan
from wechat_agent.analysis.profile_agent import pack, project
from wechat_agent.analysis.candidates import parse_items
from wechat_agent.context.contracts import ContextSnapshot
from wechat_agent.operations.contracts import CancellationToken
from wechat_agent.source.contracts import ContactKey


def snapshot():
    return ContextSnapshot(id='s',key=ContactKey(account_id='account',contact_id='merchant'),
        cutoff=datetime.now(timezone.utc),material_refs=(),role_version=1,manual_version=0,
        versions={'model_config':'cfg'},gaps=())


def test_thousand_rows_bound_work_and_recall_high_value():
    rows = [dict(message_id=str(i),revision=1,sender_id='merchant',sent_at='2026-11-20T10:00:00Z',
                 conversation_id='room',author_state='active',kind='text',reply_to=None,
                 body='货量 55 kg' if i<135 else '早安') for i in range(1000)]
    reader = SimpleNamespace(messages=lambda:rows,conversations=lambda:{'room':{'kind':'group'}},
                             actors=lambda:{'merchant':{'role':'merchant'}})
    snap=snapshot()
    selected = plan(snap,reader)
    assert [m.row['message_id'] for m in selected] == [str(i) for i in range(135)]
    config=SimpleNamespace(version='cfg',model_id='synthetic',endpoint='https://test.invalid/chat/completions',
                           response_mode='json_object',capabilities=SimpleNamespace(context_tokens=128000,max_output_tokens=8192))
    batches=list(pack(snap,CancellationToken(operation_id='op',generation=1),selected,config))
    assert 1 <= len(batches) <= 4
    assert sum(map(len,batches)) == 135


@pytest.mark.parametrize(('body','field','value','valid'),[
    ('货品鞋子','goods.products','鞋子',True),('货品塑料','goods.category','塑料',True),
    ('带电池','goods.special_attributes','带电池',True),('货量 20 kg','goods.volume','20 kg',True),
    ('货量 20 kg','goods.volume','20吨',False),('15方','goods.volume','51方',False),
    ('德国仓','logistics.destinations','德国仓',True),('广东提货','logistics.origins','广东',True),
    ('邮编 21423','logistics.warehouse_postcode','21423',True),('邮编 21423','logistics.warehouse_postcode','91234',False),
    ('报价 12 元','logistics.price','12 元',True),('报价 12 元','logistics.price','12 美元',False),
    ('包税','logistics.clearance_tax','包税',True),('走铁路','logistics.transport','铁路',True),
    ('6天','logistics.timing','6天',True),('送到仓库','logistics.pickup_lastmile','送到仓库',True),
    ('关注时效','logistics.concerns','关注时效',True),('取消订单','communication.summary','取消订单',True),
    ('订单 ABC12345 备货','shipments','ABC12345',True),('订单 ABC12345 备货','shipments','DEF12345',False),
])
def test_labeled_fact_validation(body,field,value,valid):
    material=Material('k',{'message_id':'m','revision':1,'body':body},(), 'high',(field,))
    fact={'field':field,'value':value,'stage':'备货'}
    items=parse_items({'work':'w','items':[{'id':'m','status':'extracted','facts':[fact]}]},'w',[material])
    assert ('m' in items)==valid
    if valid and field!='shipments':
        result=project('merchant',[material],{'k':items['m'][1]},None)
        group,name=field.split('.')
        assert getattr(getattr(result,group),name).value==value


def test_long_original_is_partitioned_losslessly_with_distinct_work_keys():
    from wechat_agent.analysis.profile_agent import fragments
    from wechat_agent.context.tokens import request_budget
    from wechat_agent.analysis.profile_agent import build_request
    body = '货量 12 kg，报价见附件。' * 4500
    row = dict(message_id='long', revision=1, sender_id='merchant', sent_at='2026-11-20T10:00:00Z',
               conversation_id='room', body=body)
    config = SimpleNamespace(version='cfg', model_id='synthetic', endpoint='https://test.invalid/chat/completions',
                             response_mode='json_object', capabilities=SimpleNamespace(context_tokens=32000,max_output_tokens=4096))
    token = CancellationToken(operation_id='op',generation=1)
    snap = snapshot()
    parts = fragments(snap, token, Material('long-v1',row,(),'high',()),config)
    assert len(parts)>1 and len({m.key for m in parts})==len(parts)
    assert ''.join(m.row['body'] for m in parts)==body
    for group in pack(snap,token,parts,config):
        assert len(group)==1 and request_budget(build_request(snap,token,group,config)[0],config).fits


def test_supplementary_fact_requires_cited_evidence():
    mat = Material('k',{'message_id':'m','revision':1,'body':'上次的报价请确认'},(), 'high',())
    extra = [{'id':'support','revision':2,'body':'报价 35 元'}]
    fact = {'field':'logistics.price','value':'35 元'}
    payload = {'work':'w','items':[{'id':'m','status':'extracted','facts':[fact]}]}
    assert not parse_items(payload,'w',[mat],extra)
    fact['sources']=['m','support']
    certified = parse_items(payload,'w',[mat],extra)
    assert certified['m'][1][0][1]['sources'][-1]['revision']==2


@pytest.mark.asyncio
@pytest.mark.parametrize('strategy',['full','agent'])
async def test_paired_short_history_replay(flow,monkeypatch,strategy):
    """Same account fixture and expected field across both provider contracts, cold and warm."""
    import json
    from time import perf_counter
    import httpx
    from tests.test_agent_flow import organize
    from tests.test_single_customer_flow import review, sync
    from wechat_agent.profiles import publisher
    client,_,fixture=flow
    review(client)
    durations=[]
    calls=[]
    def response(req):
        data=json.loads(json.loads(req.content)['messages'][-1]['content'])
        calls.append(1)
        if 'work' in data:
            items=[]
            for row in data['messages']:
                if row['id']=='fixture:dm-a:1':
                    items.append({'id':row['id'],'status':'extracted','facts':[{
                        'field':'goods.volume','value':'约12方','quote':row['body']} ]})
                else:
                    items.append({'id':row['id'],'status':'no_fact','reason':'无货量资料'})
            result={'work':data['work'],'items':items}
        else:
            result={'contact_id':'merchant-a','goods':fixture['goods']}
        return httpx.Response(200,json={'model':'synthetic','choices':[{'finish_reason':'stop','message':{'content':json.dumps(result)}}]})
    original=publisher._publish
    def measure(*args):
        published=original(*args)
        if published.version:
            durations.append(perf_counter()-started)
        return published
    monkeypatch.setattr(publisher,'_publish',measure)
    client.app.state.services.model_transport=httpx.MockTransport(response)
    run = organize if strategy=='agent' else sync
    started=perf_counter()
    cold=await run(client,'cold')
    elapsed=perf_counter()-started
    assert cold.state=='succeeded' and len(calls)==1 and durations
    profile=client.get('/api/contacts/merchant-a/profile?account_id=acct-1').json()
    assert profile['effective']['goods']['volume']['value']=='约12方'
    warm=await run(client,'warm')
    assert warm.state=='succeeded' and len(calls)==1
    print(f'{strategy} cold_calls=1 warm_calls=0 first_field_ms={durations[0]*1000:.1f} total_ms={elapsed*1000:.1f}')


def test_split_output_allowance_respects_remaining_window_and_provider_limit():
    from wechat_agent.analysis.profile_agent import build_request
    from wechat_agent.context.tokens import request_budget

    config = SimpleNamespace(version='cfg', model_id='synthetic', endpoint='https://test.invalid/chat/completions',
                             response_mode='json_object', capabilities=SimpleNamespace(context_tokens=5000, max_output_tokens=4000))
    material = Material('k', dict(message_id='m', conversation_id='r', sender_id='merchant',
                                  sent_at='2026-12-02', body='询价'), (), 'high', ())
    def allowance():
        req, _ = build_request(snapshot(), CancellationToken(operation_id='op', generation=1),
                               [material], config, output_floor=4096)
        assert request_budget(req, config).fits
        return req.output_tokens
    assert 480 < allowance() < 4000
    config.capabilities.max_output_tokens = 500
    assert allowance() == 500
