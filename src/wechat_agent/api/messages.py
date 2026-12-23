"""Read-only contact timelines with scoped, revision-bound keyset pagination."""
import base64
from contextlib import closing
import json
import hashlib
import math
import sqlite3

from fastapi import APIRouter, Query, Request

from .archive_access import authorize_archive
from ..cloud.auth import require_cloud_user
from ..v2.business_agent import load_operator_wxids
from ..contacts.names import load_catalog, resolve_name
from ..operations.service import OperationError
from ..source.wx_cli import parse_wx_cli_media_attachment_id
from ..storage.db import open_existing_db
from ..messages.presentation import display_body
from ..messages.queries import resolve_scope_contacts,timeline_sources,message_scope,ORDER
from ..messages.calendar import day_bounds,read_calendar

router=APIRouter()


def extract_message_media_filename(kind: str, body: str | None, raw_json: str | None) -> str:
    """Extract safe human-readable filename for file/media messages."""
    clean = ""
    if kind == "file":
        candidate = (body or "").strip()
        if candidate and not candidate.startswith(("{", "[", "<")) and candidate != "[文件]":
            clean = candidate
        elif raw_json:
            try:
                raw_obj = json.loads(raw_json)
                content = raw_obj.get("content") if isinstance(raw_obj, dict) else None
                if isinstance(content, dict) and isinstance(content.get("File"), dict):
                    clean = str(content["File"].get("title") or "").strip()
            except (ValueError, TypeError):
                clean = ""
    if clean:
        sanitized = "".join(ch for ch in clean if ch.isprintable() and ch not in {"/", "\\"})[:120].strip()
        if sanitized:
            return sanitized
    return {
        "image": "wechat-image.jpg",
        "voice": "wechat-voice.mp3",
        "video": "wechat-video.mp4",
        "file": "attachment",
    }.get(kind, "attachment")


def _serialize_attachment(row, attachment) -> dict:
    has_local = attachment["state"] in ("original", "thumbnail") and bool(attachment["local_path"])
    msg_id = str(row["message_id"] or "")
    att_id = str(attachment["attachment_id"] or "")
    is_live_wx_cli = (
        not msg_id.startswith("import:")
        and att_id == f"media:{msg_id}"
        and parse_wx_cli_media_attachment_id(att_id) is not None
    )
    downloadable = bool(has_local or is_live_wx_cli)
    kind = str(row["kind"] or "")
    media_kind = kind if kind in {"image", "file", "voice", "video"} else "other"
    mime = attachment["mime"]
    previewable = downloadable and (
        media_kind in {"image", "voice", "video"}
        or (isinstance(mime, str) and mime.startswith(("image/", "audio/", "video/")))
    )
    filename = extract_message_media_filename(kind, row["body"], row["raw_json"])
    return {
        "id": att_id,
        "state": attachment["state"],
        "mime": mime,
        "reason": attachment["reason"],
        "downloadable": downloadable,
        "previewable": previewable,
        "media_kind": media_kind,
        "filename": filename,
    }


def _cursor(value,scope,marker):
    try:
        data=json.loads(base64.urlsafe_b64decode(value+'='*(-len(value)%4)))
        if not isinstance(data,dict) or set(data)!={'scope','marker','last'} or data['scope']!=scope:
            raise ValueError()
        last=data['last']
        if (not isinstance(last,list) or len(last)!=2 or type(last[0]) not in (int,float)
                or not math.isfinite(last[0]) or not isinstance(last[1],str) or len(last[1])>2048
                or not isinstance(data['marker'],str) or len(data['marker'])!=64):
            raise ValueError()
    except (ValueError,TypeError,UnicodeError):
        raise OperationError('message_cursor_invalid',422) from None
    if data['marker']!=marker:
        raise OperationError('message_cursor_stale',409)
    return last


def read_timeline(conn,account_id,contact_id,*,q='',conversation_id=None,page_size=50,cursor=None,before_cursor=None,focus_id=None,focus_latest=False,day=None,date_latest=False,allowed_collector_wxids=None):
    is_company,cids=resolve_scope_contacts(conn,account_id,contact_id)
    if sum(bool(value) for value in (cursor,before_cursor,focus_id,focus_latest,date_latest))>1:raise OperationError('message_navigation_invalid',422)
    if day:day_bounds(day)
    if is_company and not cids:
        if conversation_id is not None:raise OperationError('messages_not_found',404)
        return {'items':[],'total':0,'sources':[],'next_cursor':None,'previous_cursor':None,'speech':{'total':0,'current_id':None,'index':0,'previous_id':None,'next_id':None,'positions':[]},'has_more':False,'timezone':'Asia/Shanghai'}
    cset=set(cids)
    cph=','.join('?' for _ in cids)
    sources=timeline_sources(conn,account_id,contact_id,conversation_id,allowed_collector_wxids=allowed_collector_wxids)
    preserve_rooms:set[str]=set()
    if day and focus_id and conversation_id is None:
        focus_row=conn.execute(
            "SELECT m.conversation_id, v.kind, v.title FROM messages m "
            "JOIN conversations v ON v.account_id=m.account_id AND v.conversation_id=m.conversation_id "
            "WHERE m.account_id=? AND m.message_id=? AND m.kind NOT IN ('system','revoke')",
            (account_id,focus_id),
        ).fetchone()
        if focus_row is not None:
            fcid=focus_row['conversation_id']
            known_ids={row['conversation_id'] for row in sources}
            if fcid in known_ids:
                preserve_rooms.add(fcid)
            elif focus_row['kind']=='group':
                is_mem=conn.execute(
                    f"SELECT 1 FROM members WHERE account_id=? AND conversation_id=? AND contact_id IN ({cph})",
                    [account_id,fcid,*cids],
                ).fetchone()
                if is_mem is not None:
                    from ..contacts.names import fallback_group_titles,present_source_title
                    title=present_source_title(focus_row['title'],fcid)
                    if not title:
                        title=fallback_group_titles(conn,account_id,[fcid]).get(fcid,'')
                    sources=sorted([*sources,{'conversation_id':fcid,'kind':'group','title':title}],key=lambda r:(r['kind'],r['conversation_id']))
                    preserve_rooms.add(fcid)
    q=q.strip()
    scope=[account_id,contact_id,q,conversation_id,page_size]+([day] if day else [])
    revision=conn.execute('SELECT COALESCE(MAX(rowid),0) FROM message_revisions WHERE account_id=?',(account_id,)).fetchone()[0]
    marker=hashlib.sha256(json.dumps(['daily-author-v2',revision,[source['conversation_id'] for source in sources]],ensure_ascii=False).encode()).hexdigest()
    last=_cursor(cursor,scope,marker) if cursor else _cursor(before_cursor,[*scope,'before'],marker) if before_cursor else None
    bounds=day_bounds(day) if day else None
    scope_where,params=message_scope(conn,account_id,contact_id,sources=sources,conversation_id=conversation_id,bounds=bounds,preserve_rooms=preserve_rooms)
    clauses=[scope_where]
    if q:
        if len(q)>=3 and any(char.isalnum() for char in q):
            clauses.append('m.rowid IN (SELECT rowid FROM message_search WHERE message_search MATCH ?)')
            params.append('"'+q.replace('"','""')+'"')
        else:
            clauses.append("m.body LIKE ? ESCAPE '\\'")
            params.append('%'+q.replace('\\','\\\\').replace('%','\\%').replace('_','\\_')+'%')
    where=' AND '.join(clauses)
    total=conn.execute('SELECT COUNT(*) FROM messages m WHERE '+where,params).fetchone()[0]
    base_where=where;base_params=list(params)
    def encode(row,before=False):
        return base64.urlsafe_b64encode(json.dumps({'scope':[*scope,'before'] if before else scope,'marker':marker,'last':[row['order_time'],row['message_id']]}).encode()).decode().rstrip('=')
    def select(extra='',values=(),descending=False,limit=page_size):
        direction='DESC' if descending else 'ASC'
        return conn.execute(f"SELECT m.*,{ORDER} AS order_time,v.title AS source_title,v.kind AS source_kind FROM messages m JOIN conversations v ON v.account_id=m.account_id AND v.conversation_id=m.conversation_id WHERE {base_where} {extra} ORDER BY order_time {direction},m.message_id {direction} LIMIT ?",[*base_params,*values,limit]).fetchall()
    def boundary(row,operator):
        return f" AND ({ORDER}{operator}? OR ({ORDER}=? AND m.message_id{operator}?))",[row['order_time'],row['order_time'],row['message_id']]
    target=None
    if focus_id or focus_latest or date_latest:
        only_contact_sender=not (date_latest or (day and focus_id))
        candidates=select(('' if not only_contact_sender else f' AND m.sender_id IN ({cph})')+(' AND m.message_id=?' if focus_id else ''),([] if not only_contact_sender else list(cids))+([focus_id] if focus_id else []),descending=True,limit=1)
        if focus_id and not candidates:raise OperationError('message_focus_not_found',404)
        target=candidates[0] if candidates else None
    if target:
        extra,values=boundary(target,'<');before=select(extra,values,descending=True,limit=page_size//2)
        extra,values=boundary(target,'>');after=select(extra,values,limit=page_size-len(before)-1)
        rows=[*reversed(before),target,*after]
    elif last:
        extra=f" AND ({ORDER}{'<' if before_cursor else '>'}? OR ({ORDER}=? AND m.message_id{'<' if before_cursor else '>'}?))"
        rows=select(extra,[last[0],last[0],last[1]],descending=bool(before_cursor))
        if before_cursor:rows=list(reversed(rows))
    else:rows=select()
    next_cursor=previous_cursor=None
    if rows:
        extra,values=boundary(rows[-1],'>')
        if select(extra,values,limit=1):next_cursor=encode(rows[-1])
        extra,values=boundary(rows[0],'<')
        if select(extra,values,limit=1):previous_cursor=encode(rows[0],True)
    own_where=base_where+f' AND m.sender_id IN ({cph})';own_params=[*base_params,*cids]
    own_total=conn.execute('SELECT COUNT(*) FROM messages m WHERE '+own_where,own_params).fetchone()[0]
    own_rows=[row for row in rows if row['sender_id'] in cset]
    positions=[]
    if own_rows:
        extra,values=boundary(own_rows[0],'<')
        first_index=1+conn.execute('SELECT COUNT(*) FROM messages m WHERE '+own_where+extra,[*own_params,*values]).fetchone()[0]
        before=select(f' AND m.sender_id IN ({cph})'+extra,[*cids,*values],descending=True,limit=1)
        extra,values=boundary(own_rows[-1],'>')
        after=select(f' AND m.sender_id IN ({cph})'+extra,[*cids,*values],limit=1)
        for index,row in enumerate(own_rows):
            positions.append({'current_id':row['message_id'],'index':first_index+index,
                'previous_id':own_rows[index-1]['message_id'] if index else before[0]['message_id'] if before else None,
                'next_id':own_rows[index+1]['message_id'] if index+1<len(own_rows) else after[0]['message_id'] if after else None})
    speech={'total':own_total,'current_id':None,'index':0,'previous_id':None,'next_id':None,'positions':positions}
    chosen=next((item for item in positions if target is not None and item['current_id']==target['message_id']),None)
    if chosen is None and positions:chosen=positions[-1] if date_latest else positions[0]
    if chosen:speech.update(chosen)
    elif own_total:
        first=select(f' AND m.sender_id IN ({cph})',list(cids),descending=date_latest,limit=1)
        if first:speech['previous_id' if date_latest else 'next_id']=first[0]['message_id']
    senders={row['sender_id'] for row in rows if row['sender_id'] is not None}
    people={}
    if senders:
        placeholders=','.join('?' for _ in senders)
        people={row['contact_id']:row for row in conn.execute(f'SELECT * FROM contacts WHERE account_id=? AND contact_id IN ({placeholders})',[account_id,*senders])}
    catalog=load_catalog(conn,account_id,contact_ids=senders)
    source_map={source['conversation_id']:source for source in sources}
    attachment_map={}
    if rows:
        placeholders=','.join('?' for _ in rows)
        for attachment in conn.execute(f'SELECT * FROM attachments WHERE account_id=? AND message_id IN ({placeholders}) ORDER BY attachment_id',[account_id,*[row['message_id'] for row in rows]]):
            attachment_map.setdefault(attachment['message_id'],[]).append(attachment)
    operator_map=load_operator_wxids(conn)
    items=[]
    for row in rows:
        sid_str=str(row['sender_id'] or '')
        person=people.get(row['sender_id'])
        if row['sender_id'] is None:
            sender={'contact_id':None,'display_name':'系统消息','role':None,'is_self':False,'identity_state':'unassigned'}
        elif sid_str in operator_map:
            op_disp=operator_map[sid_str]
            sender={'contact_id':sid_str,'display_name':f'我方（{op_disp}）' if op_disp else '我方','role':None,'is_self':True,'identity_state':'active','name_status':'resolved'}
        elif person is None or person['identity_state']!='active':
            sender={'contact_id':None,'display_name':'归属待核实','role':None,'is_self':False,'identity_state':'quarantined'}
        else:
            is_self=bool(person['is_self']) or row['sender_id']==account_id
            name=resolve_name(person,catalog[row['sender_id']])
            sender={'contact_id':row['sender_id'],'display_name':'我方' if is_self else name['display_name'],
                    'role':None if is_self else person['role'],'is_self':is_self,'identity_state':'active','name_status':name['name_status']}
        attachments=[_serialize_attachment(row, a) for a in attachment_map.get(row['message_id'],[])]
        source=source_map[row['conversation_id']]
        items.append({'message_id':row['message_id'],'conversation_id':row['conversation_id'],'source_title':source['title'],
            'source_kind':source['kind'],'sender':sender,'sent_at':row['sent_at'],'kind':row['kind'],
            'body':display_body(row['kind'],row['body']),'revision':row['revision'],'reply_to':row['reply_to'],'attachments':attachments,
            'origin':'import' if row['message_id'].startswith('import:') else 'archive'})
    return {'items':items,'total':total,'sources':sources,'next_cursor':next_cursor,'previous_cursor':previous_cursor,'speech':speech,'has_more':bool(next_cursor),'timezone':'Asia/Shanghai'}




def _authorize_cloud_timeline_scope(conn, request: Request, account_id: str, contact_id: str) -> None:
    if not getattr(request.app.state.settings, "is_cloud_mode", False):
        return
    user = require_cloud_user(request)
    if user.role == "admin":
        return
    regs = [r for r in user.allowed_regions if r in ("eu", "us")] or ["eu"]
    if isinstance(contact_id, str) and contact_id.startswith("company:"):
        co_id = contact_id[len("company:") :].strip()
        row = conn.execute(
            "SELECT region FROM companies WHERE account_id = ? AND company_id = ?",
            (account_id, co_id),
        ).fetchone()
        if row is None:
            raise OperationError("messages_not_found", 404)
        if str(row["region"] or "eu") not in regs:
            raise OperationError("forbidden_company_access", 403)
        return
    rph = ",".join("?" for _ in regs)
    in_allowed_co = conn.execute(
        f"""
        SELECT 1
        FROM company_contacts cc
        JOIN companies co ON co.account_id = cc.account_id AND co.company_id = cc.company_id
        WHERE cc.account_id = ? AND cc.contact_id = ? AND co.region IN ({rph})
        LIMIT 1
        """,
        [account_id, contact_id, *regs],
    ).fetchone()
    if in_allowed_co is not None:
        return
    in_allowed_col = conn.execute(
        f"""
        SELECT 1
        FROM collector_accounts ca
        WHERE (ca.owner_user_id = ? OR ca.default_region IN ({rph}))
          AND (
            EXISTS (SELECT 1 FROM contact_collector_remarks r WHERE r.collector_wxid = ca.collector_wxid AND r.contact_id = ?)
            OR EXISTS (SELECT 1 FROM conversations cv WHERE cv.account_id = ? AND cv.collector_wxid = ca.collector_wxid AND cv.peer_contact_id = ?)
            OR EXISTS (
              SELECT 1 FROM conversation_collectors cc2
              JOIN members m ON m.account_id = cc2.account_id AND m.conversation_id = cc2.conversation_id
              WHERE cc2.account_id = ? AND cc2.collector_wxid = ca.collector_wxid AND m.contact_id = ?
            )
          )
        LIMIT 1
        """,
        [user.user_id, *regs, contact_id, account_id, contact_id, account_id, contact_id],
    ).fetchone()
    if in_allowed_col is None:
        raise OperationError("forbidden_company_access", 403)


def _resolve_allowed_collector_wxids_for_request(conn, request: Request) -> set[str] | None:
    if not getattr(request.app.state.settings, "is_cloud_mode", False):
        return None
    user = require_cloud_user(request)
    if user.role == "admin":
        return None
    regs = [r for r in user.allowed_regions if r in ("eu", "us")] or ["eu"]
    rph = ",".join("?" for _ in regs)
    return {
        str(r[0])
        for r in conn.execute(
            f"SELECT collector_wxid FROM collector_accounts WHERE owner_user_id = ? OR default_region IN ({rph})",
            [user.user_id, *regs],
        ).fetchall()
        if r[0]
    }


@router.get('/api/contacts/{contact_id}/messages')
def messages(request:Request,contact_id:str,account_id:str=Query(min_length=1,max_length=512),q:str=Query(default='',max_length=256),
             conversation_id:str|None=Query(default=None,min_length=1,max_length=512),page_size:int=Query(default=50,ge=1,le=50),
             cursor:str|None=Query(default=None,max_length=4096),before_cursor:str|None=Query(default=None,max_length=4096),
             focus_id:str|None=Query(default=None,max_length=2048),focus_latest:bool=False,day:str|None=Query(default=None,max_length=10),date_latest:bool=False):
    try:
        with closing(open_existing_db(request.app.state.database_path,readonly=True)) as conn,conn:
            conn.execute('BEGIN');authorize_archive(conn,request,account_id);_authorize_cloud_timeline_scope(conn,request,account_id,contact_id)
            allowed_cols=_resolve_allowed_collector_wxids_for_request(conn,request)
            return read_timeline(conn,account_id,contact_id,q=q,conversation_id=conversation_id,page_size=page_size,cursor=cursor,before_cursor=before_cursor,focus_id=focus_id,focus_latest=focus_latest,day=day,date_latest=date_latest,allowed_collector_wxids=allowed_cols)
    except sqlite3.Error:
        raise OperationError('database_unavailable',503) from None

@router.get('/api/contacts/{contact_id}/message-calendar')
def calendar(request:Request,contact_id:str,account_id:str=Query(min_length=1,max_length=512),month:str=Query(pattern=r'^\d{4}-\d{2}$'),conversation_id:str|None=Query(default=None,min_length=1,max_length=512)):
    try:
        with closing(open_existing_db(request.app.state.database_path,readonly=True)) as conn,conn:
            conn.execute('BEGIN');authorize_archive(conn,request,account_id);_authorize_cloud_timeline_scope(conn,request,account_id,contact_id)
            allowed_cols=_resolve_allowed_collector_wxids_for_request(conn,request)
            return read_calendar(conn,account_id,contact_id,month,conversation_id=conversation_id,allowed_collector_wxids=allowed_cols)
    except sqlite3.Error:raise OperationError('database_unavailable',503) from None
