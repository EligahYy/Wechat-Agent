"""Account-authorized profile composition and human override writes."""
from contextlib import closing
import sqlite3
from fastapi import APIRouter,Query,Request
from pydantic import BaseModel,Field,StrictInt
from .archive_access import authorize_archive
from ..profiles.manual import ManualPatch,read_profile,save_manual,MAX_VERSION,contact_key
from ..storage.db import open_existing_db
from ..operations.service import OperationError

router=APIRouter()

class ManualUpdate(ManualPatch):
    account_id:str=Field(min_length=1,max_length=512)
    expected_version:StrictInt=Field(ge=0,le=MAX_VERSION)


@router.get('/api/contacts/{contact_id}/profile')
def get_profile(request:Request,contact_id:str,account_id:str=Query(min_length=1,max_length=512)):
    try:
        with closing(open_existing_db(request.app.state.database_path,readonly=True)) as conn,conn:
            conn.execute('BEGIN');authorize_archive(conn,request,account_id)
            key=contact_key(account_id,contact_id)
            profile=read_profile(conn,key)
            if profile['applicable'] and not profile['model_version']:
                from ..profiles.status import material_rows
                profile['archived_message_count']=material_rows(conn,key,'count(*)').fetchone()[0]
            return profile
    except sqlite3.Error:raise OperationError('database_unavailable',503) from None


@router.patch('/api/contacts/{contact_id}/manual')
def update_manual(request:Request,contact_id:str,body:ManualUpdate):
    try:
        with closing(open_existing_db(request.app.state.database_path)) as conn:
            authorize_archive(conn,request,body.account_id)
            version=save_manual(conn,contact_key(body.account_id,contact_id),body.model_dump(exclude={'account_id','expected_version'}),body.expected_version)
            return {'account_id':body.account_id,'contact_id':contact_id,'manual_version':version,'origin':'manual'}
    except sqlite3.Error:raise OperationError('manual_write_failed',503) from None


@router.get('/api/contacts/{contact_id}/profile/evidence')
def get_evidence(request:Request,contact_id:str,account_id:str=Query(min_length=1,max_length=512),message_id:str=Query(min_length=1,max_length=512),revision:int=Query(gt=0)):
    import json
    from ..profiles.manual import _contact
    from ..messages.presentation import display_body
    try:
        with closing(open_existing_db(request.app.state.database_path,readonly=True)) as conn,conn:
            conn.execute('BEGIN');authorize_archive(conn,request,account_id)
            key=contact_key(account_id,contact_id);_contact(conn,key)
            row=conn.execute('''SELECT v.result_json,s.payload_json,v.snapshot_id FROM profile_heads h JOIN profile_versions v
                ON v.account_id=h.account_id AND v.contact_id=h.contact_id AND v.version=h.version
                JOIN resolved_snapshots s ON s.account_id=v.account_id AND s.snapshot_id=v.snapshot_id
                WHERE h.account_id=? AND h.contact_id=?''',(account_id,contact_id)).fetchone()
            if not row:raise OperationError('profile_evidence_not_found',404)
            def cited(value):
                if isinstance(value,dict):
                    if value.get('message_id')==message_id and value.get('revision')==revision:return True
                    return any(cited(child) for child in value.values())
                return isinstance(value,list) and any(cited(child) for child in value)
            current=json.loads(row['result_json'])
            rebuilt = conn.execute('SELECT 1 FROM agent_outcomes WHERE account_id=? AND contact_id=? AND snapshot_id=?',
                                   (account_id,contact_id,row['snapshot_id'])).fetchone()
            if rebuilt:
                from ..profiles.projection import visible_model
                current = visible_model(conn,key,current)
                if not cited(current):raise OperationError('profile_evidence_not_found',404)
            if cited(current):
                payload=json.loads(row['payload_json'])
            else:
                # Retained batches can outlive the current overview. Authorize
                # against visible batch payloads, then resolve their exact last
                # published payload, never an arbitrary historical reference.
                batches=[json.loads(batch[0]) for batch in conn.execute(
                    'SELECT payload_json FROM shipments WHERE account_id=? AND contact_id=?',
                    (account_id,contact_id)) if cited(json.loads(batch[0]))]
                if not batches:raise OperationError('profile_evidence_not_found',404)
                payload=None
                for previous in conn.execute('''SELECT v.result_json,s.payload_json FROM profile_versions v
                    JOIN resolved_snapshots s ON s.account_id=v.account_id AND s.snapshot_id=v.snapshot_id
                    WHERE v.account_id=? AND v.contact_id=? ORDER BY v.version DESC''',(account_id,contact_id)):
                    published=json.loads(previous['result_json'])
                    if any(batch in published.get('shipments',[]) for batch in batches):
                        payload=json.loads(previous['payload_json']);break
                if payload is None:raise OperationError('profile_evidence_not_found',404)
            messages=payload['messages']
            if rebuilt:
                # The rebuilt evidence panel follows the visible joint evidence groups.
                sources=set()
                def collect(value):
                    if isinstance(value,list):
                        for child in value:collect(child)
                    elif isinstance(value,dict):
                        if 'message_id' in value and 'revision' in value:
                            sources.add((value['message_id'],value['revision']))
                        for child in value.values():collect(child)
                collect(current)
                messages=[m for m in messages if (m['message_id'],m['revision']) in sources]
            target=next((item for item in messages if item['message_id']==message_id and item['revision']==revision),None)
            if not target:raise OperationError('profile_evidence_not_found',404)
            conversation=[item for item in messages if item['conversation_id']==target['conversation_id']]
            index=conversation.index(target);items=[]
            for item in conversation[max(0,index-2):index+3]:
                actor=payload['actors'].get(item['sender_id'],{})
                current=conn.execute('SELECT revision FROM messages WHERE account_id=? AND message_id=?',(account_id,item['message_id'])).fetchone()
                source=payload['conversations'].get(item['conversation_id'],{})
                items.append({**item,'body':display_body(item['kind'],item['body']),'sender_name':actor.get('name') or ('我方' if actor.get('is_self') else '名称缺失'),
                    'source_title':source.get('title') or ('私聊' if source.get('kind')=='private' else '群名称缺失'),
                    'is_evidence':item['message_id']==message_id,'is_historical':not current or current[0]!=item['revision']})
            return {'items':items,'timezone':'Asia/Shanghai'}
    except sqlite3.Error:raise OperationError('database_unavailable',503) from None


class FieldReversal(BaseModel):
    account_id: str = Field(min_length=1,max_length=512)
    version: StrictInt = Field(gt=0,le=MAX_VERSION)
    manual_version: StrictInt = Field(ge=0,le=MAX_VERSION)


@router.post('/api/contacts/{contact_id}/profile/changes/{path}/revert')
def revert_field(request:Request,contact_id:str,path:str,body:FieldReversal):
    from ..profiles.field_changes import revert
    from ..profiles.manual import FIELD_PATHS
    if path not in FIELD_PATHS:
        raise OperationError('manual_field_unknown',422)
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        authorize_archive(conn,request,body.account_id)
        key=contact_key(body.account_id,contact_id)
        revert(conn,key,path,body.version,body.manual_version)
        return read_profile(conn,key)


@router.get('/api/contacts/{contact_id}/profile/changes')
def get_field_changes(request:Request,contact_id:str,account_id:str=Query(min_length=1,max_length=512)):
    from ..profiles.manual import _contact
    with closing(open_existing_db(request.app.state.database_path,readonly=True)) as conn,conn:
        conn.execute('BEGIN')
        authorize_archive(conn,request,account_id)
        _contact(conn,contact_key(account_id,contact_id))
        rows=conn.execute("""SELECT path,version,manual_version,reverted FROM agent_field_changes
            WHERE account_id=? AND contact_id=? ORDER BY version DESC,path LIMIT 200""",(account_id,contact_id))
        return {'items':[dict(row) for row in rows]}
