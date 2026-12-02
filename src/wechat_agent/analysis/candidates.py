"""Validate individual model dispositions. Dropped candidates never settle an input."""
import re
from collections import Counter
from ..profiles.contracts import Goods, Logistics, Fact, SourceRef
from ..profiles.validator import _numbers, _units

FIELDS = {*(f'goods.{k}' for k in Goods.model_fields), *(f'logistics.{k}' for k in Logistics.model_fields),
          'communication.summary', 'shipments'}


def parse_items(payload, work, materials, extra=()):
    if payload.get('work') != work or not isinstance(payload.get('items'), list):
        return {}
    items = [i for i in payload['items'] if isinstance(i, dict) and isinstance(i.get('id'), str)]
    counts = Counter(i['id'] for i in items)
    allowed = {m.row['message_id']: m for m in materials}
    result = {}
    for item in items:
        identifier = item['id']
        material = allowed.get(identifier)
        if not material or counts[identifier] != 1:
            continue
        facts = item.get('facts', [])
        if item.get('status') == 'no_fact' and facts == [] and isinstance(item.get('reason'), str) and item['reason'].strip():
            result[identifier] = ('no_fact', [])
            continue
        if item.get('status') != 'extracted' or not isinstance(facts, list) or not 0 < len(facts) <= 32:
            continue
        valid = []
        rows = [material.row, *({'message_id':c['id'], **c} for c in material.context)]
        primary = {r['message_id']:r for r in rows}
        evidence = {**{r['id']:{**r,'message_id':r['id']} for r in extra}, **primary}
        for fact in facts:
            if not isinstance(fact, dict) or not isinstance(fact.get('field'), str) or fact['field'] not in FIELDS:
                break
            value = fact.get('value')
            if not isinstance(value, str) or not value.strip() or len(value)>1000:
                break
            ids = fact.get('sources', list(primary))
            if (not isinstance(ids,list) or identifier not in ids or
                    any(not isinstance(i,str) or i not in evidence for i in ids)):
                break
            support = [evidence[i] for i in dict.fromkeys(ids)]
            text = '\n'.join(r['body'] for r in support)
            quote = fact.get('quote')
            if value not in text and not (isinstance(quote,str) and quote.strip() and quote in text):
                break
            if not _numbers(value) <= _numbers(text) or not _units(value) <= _units(text):
                break
            refs = [SourceRef(message_id=r['message_id'], revision=r['revision']) for r in support]
            if fact['field'] == 'shipments':
                from ..profiles.contracts import ShipmentCandidate
                stage = fact.get('stage')
                if (not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9-]{4,63}',value) or
                        value not in text or not isinstance(stage,str) or stage not in text or
                        stage not in {'沟通','询价','方案对接','备货','已走货','已结束','暂缓'}):
                    break
                lot = fact.get('lot')
                if lot is not None and (not isinstance(lot,str) or not 1 <= len(lot.strip()) <= 64 or lot not in text):
                    break
                batch_key = 'order:'+value if lot is None else 'order:'+value+':lot:'+lot
                batch = ShipmentCandidate(candidate_key=batch_key,stage=stage,sources=refs)
                valid.append(('shipments', batch.model_dump(mode='json')))
                continue
            valid.append((fact['field'], Fact(state='known', value=value, sources=refs).model_dump(mode='json')))
        else:
            result[identifier] = ('extracted', valid)
    return result
