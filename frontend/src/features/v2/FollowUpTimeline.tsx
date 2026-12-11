import { useState } from "react";
import { ArrowRight, Clock, Pencil, Plus, Trash2 } from "lucide-react";
import type { V2FollowUpLog } from "../../api/types";
import { formatBeijingShortTime } from "./beijingTime";
import { formatStageLabel } from "./workspaceState";

export function FollowUpTimeline({
  logs,
  busy,
  onCreateLog,
  onUpdateLog,
  onDeleteLog,
}: {
  logs: V2FollowUpLog[];
  busy: boolean;
  onCreateLog?: (payload: {
    note: string;
    next_follow_up_at: string | null;
  }) => Promise<boolean>;
  onUpdateLog?: (
    logId: number,
    patch: { note?: string; next_follow_up_at?: string | null },
  ) => Promise<boolean>;
  onDeleteLog?: (logId: number) => Promise<void>;
}) {
  const [addingOpen, setAddingOpen] = useState(false);
  const [newNote, setNewNote] = useState("");
  const [newNextDate, setNewNextDate] = useState("");
  const [creating, setCreating] = useState(false);

  const [editingId, setEditingId] = useState<number | null>(null);
  const [editNote, setEditNote] = useState("");
  const [editNextDate, setEditNextDate] = useState("");
  const [busyLogId, setBusyLogId] = useState<number | null>(null);

  const handleCreate = async () => {
    const trimmed = newNote.trim();
    if (!onCreateLog || !trimmed || creating) return;
    setCreating(true);
    try {
      const ok = await onCreateLog({
        note: trimmed,
        next_follow_up_at: newNextDate || null,
      });
      if (ok) {
        setNewNote("");
        setNewNextDate("");
        setAddingOpen(false);
      }
    } finally {
      setCreating(false);
    }
  };

  const openEdit = (log: V2FollowUpLog) => {
    setEditingId(log.id);
    setEditNote(log.note || "");
    setEditNextDate(log.next_follow_up_at || "");
  };

  const handleSaveEdit = async (logId: number) => {
    if (!onUpdateLog || busyLogId !== null) return;
    setBusyLogId(logId);
    try {
      const ok = await onUpdateLog(logId, {
        note: editNote.trim(),
        next_follow_up_at: editNextDate || null,
      });
      if (ok) {
        setEditingId(null);
      }
    } finally {
      setBusyLogId(null);
    }
  };

  const handleDelete = async (logId: number) => {
    if (!onDeleteLog || busyLogId !== null) return;
    setBusyLogId(logId);
    try {
      await onDeleteLog(logId);
      if (editingId === logId) {
        setEditingId(null);
      }
    } finally {
      setBusyLogId(null);
    }
  };

  return (
    <div className="ag-timeline-card">
      <div className="ag-timeline-head">
        <div className="ag-timeline-head-left">
          <Clock size={14} />
          <strong>跟进记录时间轴</strong>
          <span className="ag-hint">{logs.length} 条记录</span>
        </div>
        {onCreateLog && (
          <button
            type="button"
            className="ag-btn ghost"
            onClick={() => setAddingOpen((v) => !v)}
          >
            <Plus size={13} />
            {addingOpen ? "收起" : "记一条"}
          </button>
        )}
      </div>

      {addingOpen && onCreateLog && (
        <div className="ag-log-edit-row">
          <input
            type="text"
            aria-label="新增跟进记录内容"
            value={newNote}
            onChange={(e) => setNewNote(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter") {
                e.preventDefault();
                void handleCreate();
              } else if (e.key === "Escape") {
                setAddingOpen(false);
              }
            }}
            placeholder="补记一次电话/微信沟通结论…"
          />
          <input
            type="date"
            className="ag-date-input"
            aria-label="新增跟进下次日期"
            value={newNextDate}
            onChange={(e) => setNewNextDate(e.target.value)}
          />
          <button
            type="button"
            className="ag-btn solid"
            disabled={creating || !newNote.trim()}
            onClick={() => void handleCreate()}
          >
            {creating ? "保存中…" : "保存记录"}
          </button>
        </div>
      )}

      {busy && !logs.length ? (
        <p className="ag-timeline-empty">正在加载跟进记录…</p>
      ) : !logs.length ? (
        <p className="ag-timeline-empty">
          暂无跟进记录。完成待办、推进阶段或点击右上角“记一条”后，这里会自动沉淀完整轨迹。
        </p>
      ) : (
        <ol className="ag-timeline-list">
          {logs.map((log) => {
            const isEditing = editingId === log.id;
            const rowBusy = busyLogId === log.id;
            return (
              <li key={log.id} className="ag-timeline-item">
                <div className="ag-timeline-meta">
                  <div className="ag-timeline-meta-left">
                    <time className="ag-log-time">
                      {formatBeijingShortTime(log.created_at)}
                    </time>
                    <span
                      className={`ag-log-tag ${log.action_type === "stage_change" ? "stage" : "checkin"}`}
                    >
                      {log.action_type === "stage_change"
                        ? "阶段变更"
                        : log.action_type === "note"
                          ? "人工备注"
                          : "跟进打卡"}
                    </span>
                    {log.stage_before &&
                      log.stage_after &&
                      log.stage_before !== log.stage_after && (
                        <span className="ag-log-transition">
                          {formatStageLabel(log.stage_before)}
                          <ArrowRight size={11} />
                          {formatStageLabel(log.stage_after)}
                        </span>
                      )}
                    {log.next_follow_up_at && (
                      <span className="ag-log-next">
                        下次：{log.next_follow_up_at}
                      </span>
                    )}
                  </div>
                  {(onUpdateLog || onDeleteLog) && (
                    <span className="ag-log-actions">
                      {onUpdateLog && (
                        <button
                          type="button"
                          className="ag-icon-del"
                          disabled={rowBusy}
                          title="修改这条跟进记录"
                          aria-label={`修改跟进记录 #${log.id}`}
                          onClick={() => {
                            if (isEditing) setEditingId(null);
                            else openEdit(log);
                          }}
                        >
                          <Pencil size={12} />
                        </button>
                      )}
                      {onDeleteLog && (
                        <button
                          type="button"
                          className="ag-icon-del"
                          disabled={rowBusy}
                          title="删除这条跟进记录"
                          aria-label={`删除跟进记录 #${log.id}`}
                          onClick={() => void handleDelete(log.id)}
                        >
                          <Trash2 size={12} />
                        </button>
                      )}
                    </span>
                  )}
                </div>

                {isEditing ? (
                  <div className="ag-log-edit-row">
                    <input
                      type="text"
                      aria-label="编辑跟进记录内容"
                      value={editNote}
                      onChange={(e) => setEditNote(e.target.value)}
                      onKeyDown={(e) => {
                        if (e.key === "Enter") {
                          e.preventDefault();
                          void handleSaveEdit(log.id);
                        } else if (e.key === "Escape") {
                          setEditingId(null);
                        }
                      }}
                      placeholder="填写跟进记录说明…"
                    />
                    <input
                      type="date"
                      className="ag-date-input"
                      aria-label="编辑下次跟进日期"
                      value={editNextDate}
                      onChange={(e) => setEditNextDate(e.target.value)}
                    />
                    <button
                      type="button"
                      className="ag-btn solid"
                      disabled={rowBusy}
                      onClick={() => void handleSaveEdit(log.id)}
                    >
                      保存记录修改
                    </button>
                    <button
                      type="button"
                      className="ag-btn ghost"
                      disabled={rowBusy}
                      onClick={() => setEditingId(null)}
                    >
                      取消
                    </button>
                  </div>
                ) : (
                  log.note && <p className="ag-timeline-note">{log.note}</p>
                )}
              </li>
            );
          })}
        </ol>
      )}
    </div>
  );
}
