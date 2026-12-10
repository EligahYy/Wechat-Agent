import {useEffect,useRef,useState} from 'react';
import {ReadCache} from './ReadCache';
import {CalendarDays} from 'lucide-react';
import {request,messageFor} from '../../api/client';
import type {ContactKey} from '../../api/types';
import {MessageCalendar,beijingToday,type CalendarData} from './MessageCalendar';
import {MessageTimeline} from './MessageTimeline';
export type MessageJumpTarget={day:string;messageId:string;seq:number};
export function MessageBrowser({contact,revision,visible=true,jumpTarget=null}:{contact:ContactKey;revision:number;visible?:boolean;jumpTarget?:MessageJumpTarget|null}){
 const [month,setMonth]=useState(beijingToday().slice(0,7)),[day,setDay]=useState<string|null>(null),[source,setSource]=useState(''),[data,setData]=useState<CalendarData|null>(null),[busy,setBusy]=useState(false),[error,setError]=useState(''),[refresh,setRefresh]=useState(0),[latest,setLatest]=useState(0),[calendarOpen,setCalendarOpen]=useState(false);
 const [focusTarget,setFocusTarget]=useState<{messageId:string;seq:number}|null>(null);
 const initialized=useRef(false),version=useRef(0),cache=useRef(new ReadCache<CalendarData>()),lastJumpSeq=useRef(0);
 useEffect(()=>{cache.current.clear();},[revision,refresh]);
 useEffect(()=>{
  if(!jumpTarget||jumpTarget.seq===lastJumpSeq.current)return;
  lastJumpSeq.current=jumpTarget.seq;
  initialized.current=true;
  setDay(jumpTarget.day);
  setMonth(jumpTarget.day.slice(0,7));
  setLatest(0);
  setCalendarOpen(false);
  setFocusTarget({messageId:jumpTarget.messageId,seq:jumpTarget.seq});
 },[jumpTarget]);
 useEffect(()=>{
  const id=++version.current,controller=new AbortController();if(!visible)return;
  const key=JSON.stringify([contact.account_id,contact.contact_id,month,source,revision,refresh]);
  const accept=(result:CalendarData)=>{if(id!==version.current)return;
   if(!initialized.current){
    initialized.current=true;
    const initial=Object.keys(result.days).sort().at(-1)||result.latest_day||beijingToday();
    const initialMonth=initial.slice(0,7);
    setDay(initial);setLatest(1);
    if(initialMonth!==month){setMonth(initialMonth);return;}
   }
   setData(result);setBusy(false);
  };
  setError('');const cached=cache.current.get(key);if(cached){accept(cached);return;}
  setBusy(true);
  request<CalendarData>(`/api/contacts/${encodeURIComponent(contact.contact_id)}/message-calendar?${new URLSearchParams({account_id:contact.account_id,month,...(source?{conversation_id:source}:{})})}`,{signal:controller.signal})
   .then(result=>{if(id===version.current){cache.current.set(key,result);accept(result);}})
   .catch(reason=>{if(!controller.signal.aborted&&id===version.current){setError(messageFor(reason));setBusy(false);}});
  return()=>controller.abort();
 },[contact.account_id,contact.contact_id,month,source,revision,refresh,visible]);
 const select=(value:string)=>{setDay(value);setLatest(0);setFocusTarget(null);setCalendarOpen(false);};
 const goLatest=()=>{if(data?.latest_day){setDay(data.latest_day);setMonth(data.latest_day.slice(0,7));setLatest(value=>value+1);setFocusTarget(null);setCalendarOpen(false);}};
 return <section className={`message-browser has-details${calendarOpen?' calendar-open':''}`} aria-label="聊天记录浏览">
  {error&&<div className="error-banner" role="alert">{error}<button className="text-button" onClick={()=>setRefresh(value=>value+1)}>重试日历</button></div>}
  <aside className="message-calendar-column"><MessageCalendar month={month} selected={day} data={data} busy={busy} onMonth={setMonth} onSelect={select} onLatest={goLatest}/></aside>
  {day?<section className="message-details" aria-label="当天消息详情"><header className="message-details-heading"><button className="text-button calendar-toggle" onClick={()=>setCalendarOpen(value=>!value)} aria-expanded={calendarOpen}><CalendarDays size={16}/>选择日期</button><h3>{day.replaceAll('-',' / ')}</h3><button className="text-button" disabled={busy||!data?.latest_day} onClick={goLatest}>回到最新</button></header><MessageTimeline contact={contact} revision={revision} visible={visible} day={day} latestVersion={latest} focusTarget={focusTarget} onSourceChange={setSource}/></section>:<section className="message-details empty-state" aria-label="当天消息详情"><span role="status">{error?"最新消息读取失败，请重试":"正在读取最新消息…"}</span></section>}
 </section>;
}
