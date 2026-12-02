import { useCallback, useEffect, useRef, useState } from "react";
import { request, ApiError, messageFor } from "../api/client";
import type { ContactKey, Operation } from "../api/types";
import {reportTitle} from './operationOutcome';
export const active = (job: Operation | null) =>
  !!job && ["queued", "running", "stop_requested"].includes(job.state);
export const operationTitle = (job: Operation | null) => {
  if (!job) return "尚无整理记录";
  const title=reportTitle(job);if(title)return title;
  if (job.action === "refresh_contacts")
    return {queued:"联系人刷新已排队", running:"正在刷新联系人资料", stop_requested:"正在停止联系人刷新", stopped:"联系人刷新已停止", failed:"联系人资料刷新未完成", succeeded:"联系人资料已刷新"}[job.state];
  if (job.state === "queued") return "任务已排队";
  if (job.state === "running")
    return job.phase === "source" ? "正在同步微信原文" : "正在整理资料";
  if (job.state === "stop_requested") return "正在停止本次任务";
  if (job.state === "stopped") return "任务已停止";
  if (job.error_code === "capability_not_ready")
    return "原文已同步，档案整理尚未接入";
  if (job.error_code === "model_budget_unverified") return "原文已同步，请核对模型文本预算";
  if (job.error_code === "model_connection_unverified") return "原文已同步，请检查模型连接";
  if (job.error_code === "analysis_incomplete") return "资料已更新，仍有整理缺口";
  if (job.state === "failed" && job.phase === "analysis") return "原文已同步，资料整理未完成";
  if (job.state === "succeeded" && job.action === "sync_and_organize") {
    if (job.counts.analysis_completed) return "同步与资料整理已完成";
    if (job.counts.analysis_skipped) return "原文已同步，资料无需更新";
  }
  if (job.state === "failed")
    return job.error_code === "source_incomplete"
      ? "来源同步不完整"
      : "来源同步未完成";
  return "本次来源同步已完成";
};
// Keep records observed through submission/detail/polling even while a list request
// is in flight. updated_at prevents an older summary from replacing a final report.
function mergeHistory(account: string, previous: Operation[], incoming: Operation[]) {
  const records = new Map<string, Operation>();
  for (const item of [...previous, ...incoming]) {
    if (item.scope.account_id !== account) continue;
    const existing = records.get(item.id);
    if (!existing || Date.parse(item.updated_at) >= Date.parse(existing.updated_at)) {
      records.set(item.id, {...existing, ...item, items: item.items ?? existing?.items});
    }
  }
  // Legacy summaries can lack created_at: preserve their server order rather
  // than moving rows whenever a progress timestamp changes.
  return [...records.values()].sort((a, b) =>
    a.created_at && b.created_at ? Date.parse(b.created_at) - Date.parse(a.created_at)
      : a.created_at ? -1 : b.created_at ? 1 : 0);
}
export function useOperations(account: string | null, onDone: () => void) {
  const [job, setJob] = useState<Operation | null>(null),
    [history, setHistory] = useState<Operation[]>([]),
    [submitting, setSubmitting] = useState(false),
    [error, setError] = useState("");
  const lock = useRef(false);
  const currentAccount = useRef(account);
  currentAccount.current = account;
  const remember = useCallback((operation: Operation) => {
    if (!account || currentAccount.current !== account || operation.scope.account_id !== account) return;
    setHistory(previous => mergeHistory(account, previous, [operation]));
  }, [account]);
  useEffect(() => { if (job) remember(job); }, [job, remember]);
  const [errorScope,setErrorScope]=useState<ContactKey|null>(null);
  const loadHistory = useCallback(async () => {
    if (!account) return;
    const result = await request<{ items: Operation[] }>(
      `/api/operations?${new URLSearchParams({ account_id: account })}`,
    );
    if (currentAccount.current === account)
      setHistory(previous => mergeHistory(account, previous, result.items));
    return result.items;
  }, [account]);
  const read = useCallback(
    async (id: string, signal?: AbortSignal) => {
      const operation = await request<Operation>(
        `/api/operations/${encodeURIComponent(id)}?${new URLSearchParams({ account_id: account || "" })}`,
        { signal },
      );
      if (!signal?.aborted) remember(operation);
      return operation;
    },
    [account, remember],
  );
  useEffect(() => {
    let cancelled = false;
    setJob(null);
    setHistory([]);
    setError("");setErrorScope(null);
    if (account)
      loadHistory()
        .then((items) => {
          if (!cancelled)
            setJob(items?.find((item) => active(item)) || items?.[0] || null);
        })
        .catch((reason) => {
          if (!cancelled) setError(messageFor(reason));
        });
    return () => {
      cancelled = true;
    };
  }, [account, loadHistory]);
  useEffect(() => {
    if (!account || !active(job)) return;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    let delay = 750;
    let lastProgress = "";
    const poll = async () => {
      try {
        const next = await read(job!.id, controller.signal);
        if (controller.signal.aborted) return;
        setJob(next);
        setError("");
        setErrorScope(null);
        const progress = JSON.stringify([next.phase, next.remaining, next.counts]);
        delay = next.phase === "analysis" && progress === lastProgress ? Math.min(6000, delay * 2) : 750;
        lastProgress = progress;
        if (!active(next)) {
          onDone();
          return;
        }
      } catch (reason) {
        if (controller.signal.aborted) return;
        setError(messageFor(reason));
        setErrorScope(job?.scope.contact_id ? {account_id:account,contact_id:job.scope.contact_id}:null);
      }
      timer = setTimeout(() => void poll(), delay);
    };
    timer = setTimeout(() => void poll(), 250);
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
  }, [account, job?.id, job?.state, read, onDone]);
  const start = async (contactId?: string, action?: "refresh_contacts" | "relevance", reviewRefs?: {message_id:string; revision:number}[]) => {
    if (!account || lock.current) return;
    lock.current = true;
    setSubmitting(true);
    setError("");
    setErrorScope(null);
    try {
      const result = await request<Operation>("/api/operations", {
        method: "POST",
        body: JSON.stringify({
          action: action === "refresh_contacts" ? action : "sync_and_organize",
          ...(action === "relevance" ? {options: {text_strategy: "relevance", relevance_review_refs: reviewRefs ?? []}} : action === "refresh_contacts" ? {} : {options: {text_strategy: "agent"}}),
          scope: {
            account_id: account,
            ...(contactId ? { contact_id: contactId } : {}),
          },
          idempotency_key: crypto.randomUUID(),
        }),
      });
      setJob(result);
    } catch (reason) {
      if (
        reason instanceof ApiError &&
        reason.code === "operation_already_active" &&
        typeof reason.details.operation_id === "string"
      ) {
        try {
          setJob(await read(reason.details.operation_id));
        } catch {
          setError(messageFor(reason));
          setErrorScope(contactId?{account_id:account,contact_id:contactId}:null);
        }
      } else {setError(messageFor(reason));setErrorScope(contactId?{account_id:account,contact_id:contactId}:null);}
    } finally {
      lock.current = false;
      setSubmitting(false);
    }
  };
  const stop = async () => {
    if (
      !account ||
      !job ||
      lock.current ||
      !job.available_actions.includes("stop")
    )
      return;
    lock.current = true;
    setSubmitting(true);
    try {
      setJob(
        await request<Operation>("/api/operations", {
          method: "POST",
          body: JSON.stringify({
            action: "stop",
            account_id: account,
            operation_id: job.id,
          }),
        }),
      );
    } catch (reason) {
      setError(messageFor(reason));
      setErrorScope(job.scope.contact_id?{account_id:account,contact_id:job.scope.contact_id}:null);
    } finally {
      lock.current = false;
      setSubmitting(false);
    }
  };
  const resume = async (previous: Operation) => {
    if (!account || lock.current || previous.scope.account_id !== account) return;
    lock.current = true;
    setSubmitting(true);
    setError("");
    try {
      const result = await request<Operation>("/api/operations", {
        method: "POST",
        body: JSON.stringify({action:"resume", account_id:account, operation_id:previous.id}),
      });
      if (currentAccount.current === account) setJob(result);
    } catch (reason) {
      if (currentAccount.current === account) setError(messageFor(reason));
    } finally {
      lock.current = false;
      setSubmitting(false);
    }
  };
  return { job, history, submitting, error, errorScope, start, stop, resume, read, loadHistory, remember };
}
