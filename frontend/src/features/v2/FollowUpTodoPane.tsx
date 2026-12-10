import { useState } from "react";
import {
  CalendarClock,
  ChevronRight,
  Pencil,
  Plus,
  X,
} from "lucide-react";
import type {
  V2EvidenceSnippet,
  V2MerchantTodo,
} from "../../api/types";
import { beijingOffsetDate } from "./beijingTime";

export type V2TodoPatchInput = {
  status?: "open" | "done" | "dismissed";
  title?: string;
  due_date?: string | null;
  completion_note?: string;
  next_todo_title?: string;
  next_due_date?: string | null;
};

export function FollowUpTodoPane({
  todos,
  todosBusy,
  onCreateTodo,
  onUpdateTodo,
  onJumpToMessage,
}: {
  todos: V2MerchantTodo[];
  todosBusy: boolean;
  onCreateTodo: (title: string, dueDate: string) => Promise<boolean>;
  onUpdateTodo: (todoId: string, patch: V2TodoPatchInput) => Promise<void>;
  onJumpToMessage: (snippet: V2EvidenceSnippet) => void;
}) {
  const [newTitle, setNewTitle] = useState("");
  const [newDueDate, setNewDueDate] = useState("");
  const [composerOpen, setComposerOpen] = useState(false);
  const [creating, setCreating] = useState(false);

  const [editingId, setEditingId] = useState<string | null>(null);
  const [editTitle, setEditTitle] = useState("");
  const [editDueDate, setEditDueDate] = useState("");

  const [completingId, setCompletingId] = useState<string | null>(null);
  const [completionNote, setCompletionNote] = useState("");
  const [nextTodoTitle, setNextTodoTitle] = useState("");
  const [nextDueDate, setNextDueDate] = useState("");

  const [busyTodoId, setBusyTodoId] = useState<string | null>(null);

  const todayStr = beijingOffsetDate(0);

  const quickDates = [
    { label: "尽快", value: "" },
    { label: "今天", value: todayStr },
    { label: "明天", value: beijingOffsetDate(1) },
    { label: "3天后", value: beijingOffsetDate(3) },
    { label: "下周", value: beijingOffsetDate(7) },
  ];

  const nextFollowUpDates = [
    { label: "不设下次", value: "" },
    { label: "明天", value: beijingOffsetDate(1) },
    { label: "3天后", value: beijingOffsetDate(3) },
    { label: "下周", value: beijingOffsetDate(7) },
  ];

  const activeTodos = todos.filter((t) => t.status === "open" || t.status === "suggested");
  const showScheduleBar = composerOpen || newTitle.trim().length > 0 || Boolean(newDueDate);

  const handleCreate = async () => {
    const trimmed = newTitle.trim();
    if (!trimmed || creating) return;
    setCreating(true);
    try {
      const ok = await onCreateTodo(trimmed, newDueDate);
      if (ok) {
        setNewTitle("");
        setNewDueDate("");
        setComposerOpen(false);
      }
    } finally {
      setCreating(false);
    }
  };

  const openEdit = (t: V2MerchantTodo) => {
    setCompletingId(null);
    setEditingId(t.todo_id);
    setEditTitle(t.title);
    setEditDueDate(t.due_date || "");
  };

  const toggleComplete = (t: V2MerchantTodo) => {
    if (completingId === t.todo_id) {
      setCompletingId(null);
      return;
    }
    setEditingId(null);
    setCompletingId(t.todo_id);
    setCompletionNote("");
    setNextTodoTitle("");
    setNextDueDate("");
  };

  const handleAction = async (todoId: string, patch: V2TodoPatchInput) => {
    setBusyTodoId(todoId);
    try {
      await onUpdateTodo(todoId, patch);
      if (completingId === todoId) {
        setCompletingId(null);
        setCompletionNote("");
        setNextTodoTitle("");
        setNextDueDate("");
      }
      if (editingId === todoId) {
        setEditingId(null);
      }
    } finally {
      setBusyTodoId(null);
    }
  };

  const submitEdit = (todoId: string) => {
    const trimmed = editTitle.trim();
    if (!trimmed) return;
    void handleAction(todoId, {
      title: trimmed,
      due_date: editDueDate || null,
    });
  };

  const submitComplete = (todoId: string) => {
    const patch: V2TodoPatchInput = {
      status: "done",
      completion_note: completionNote,
    };
    if (nextTodoTitle.trim()) {
      patch.next_todo_title = nextTodoTitle.trim();
    }
    if (nextDueDate) {
      patch.next_due_date = nextDueDate;
    }
    void handleAction(todoId, patch);
  };

  const dueClass = (due: string | null) => {
    if (!due) return "ag-todo-due";
    if (due < todayStr) return "ag-todo-due overdue";
    if (due === todayStr) return "ag-todo-due today";
    return "ag-todo-due";
  };

  const dueLabel = (due: string | null) => {
    if (!due) return "尽快处理";
    if (due < todayStr) return `已逾期 · ${due.slice(5)}`;
    if (due === todayStr) return "今天到期";
    return `${due.slice(5)} 到期`;
  };

  return (
    <>
      <div
        className={`ag-todo-composer minimal${showScheduleBar ? " expanded" : ""}`}
        onFocus={() => setComposerOpen(true)}
        onBlur={(e) => {
          if (!e.currentTarget.contains(e.relatedTarget as Node | null) && !newTitle.trim() && !newDueDate) {
            setComposerOpen(false);
          }
        }}
      >
        <div className="ag-todo-composer-row">
          <Plus size={16} className="ag-composer-plus" aria-hidden="true" />
          <input
            type="text"
            value={newTitle}
            onChange={(e) => setNewTitle(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter") {
                e.preventDefault();
                void handleCreate();
              } else if (e.key === "Escape" && !newTitle.trim()) {
                setComposerOpen(false);
              }
            }}
            placeholder="添加跟进事项（如：发德国海运/班列报价、确认卡航时效）…"
            aria-label="新增跟进待办"
          />
          {showScheduleBar && (
            <button
              type="button"
              className="ag-btn solid"
              disabled={!newTitle.trim() || creating}
              onClick={() => void handleCreate()}
            >
              {creating ? "添加中…" : "添加"}
            </button>
          )}
        </div>
        {showScheduleBar && (
          <div className="ag-schedule-row">
            <div className="ag-quick-dates" role="group" aria-label="待办截止日期">
              {quickDates.map((q) => (
                <button
                  key={q.label}
                  type="button"
                  className={`ag-date-pill${newDueDate === q.value ? " active" : ""}`}
                  onClick={() => setNewDueDate(q.value)}
                >
                  {q.label}
                </button>
              ))}
            </div>
            <input
              type="date"
              className="ag-date-input"
              aria-label="自定义待办日期"
              value={newDueDate}
              onChange={(e) => setNewDueDate(e.target.value)}
            />
          </div>
        )}
      </div>

      <div className="ag-todo-section">
        <div className="ag-todo-section-head">
          <strong>待办列表（{activeTodos.length}）</strong>
        </div>
        {todosBusy && !todos.length ? (
          <div className="ag-empty">正在读取待办清单…</div>
        ) : !activeTodos.length ? (
          <div className="ag-empty compact">暂无待执行事项，可在上方输入添加。</div>
        ) : (
          <div className="ag-todo-list">
            {activeTodos.map((t) => {
              const busy = busyTodoId === t.todo_id;
              const isEditing = editingId === t.todo_id;
              const isCompleting = completingId === t.todo_id;
              const isAi = t.source === "ai";
              return (
                <div key={t.todo_id} className="ag-todo-item">
                  <div className="ag-todo-item-main">
                    <div className="ag-todo-item-left">
                      <button
                        type="button"
                        className="ag-todo-check"
                        disabled={busy}
                        title="勾选完成并补充跟进情况"
                        aria-label={`完成待办：${t.title}`}
                        onClick={() => toggleComplete(t)}
                      />
                      <div>
                        <div
                          className="ag-todo-title ag-todo-title-clickable"
                          title="点击直接修改待办内容或排期"
                          onClick={() => {
                            if (!busy && !isEditing) openEdit(t);
                          }}
                        >
                          {t.title}
                        </div>
                        <div className="ag-todo-meta">
                          {isAi && <span className="ag-todo-ai-tag">AI</span>}
                          <span className={dueClass(t.due_date)}>
                            <CalendarClock size={10} />
                            {dueLabel(t.due_date)}
                          </span>
                          {t.evidence_snippet && (
                            <button
                              type="button"
                              className="ag-btn ghost"
                              onClick={() => onJumpToMessage(t.evidence_snippet!)}
                            >
                              看原文
                              <ChevronRight size={11} />
                            </button>
                          )}
                        </div>
                      </div>
                    </div>
                    <div className="ag-todo-actions">
                      <button
                        type="button"
                        className="ag-icon-del"
                        disabled={busy}
                        title="修改待办内容或截止时间"
                        aria-label={`修改待办：${t.title}`}
                        onClick={() => {
                          if (isEditing) setEditingId(null);
                          else openEdit(t);
                        }}
                      >
                        <Pencil size={13} />
                      </button>
                      <button
                        type="button"
                        className="ag-icon-del"
                        disabled={busy}
                        title={isAi ? "拒绝此 AI 待办（后续不再重复生成）" : "移除此待办"}
                        aria-label={isAi ? "拒绝此 AI 待办" : "移除此待办"}
                        onClick={() => void handleAction(t.todo_id, { status: "dismissed" })}
                      >
                        <X size={14} />
                      </button>
                    </div>
                  </div>

                  {isEditing && (
                    <div className="ag-todo-edit-box">
                      <div className="ag-todo-note-box">
                        <input
                          type="text"
                          aria-label="编辑待办内容"
                          value={editTitle}
                          onChange={(e) => setEditTitle(e.target.value)}
                          onKeyDown={(e) => {
                            if (e.key === "Enter") {
                              e.preventDefault();
                              submitEdit(t.todo_id);
                            } else if (e.key === "Escape") {
                              setEditingId(null);
                            }
                          }}
                        />
                        <button
                          type="button"
                          className="ag-btn solid"
                          disabled={busy || !editTitle.trim()}
                          onClick={() => submitEdit(t.todo_id)}
                        >
                          保存修改
                        </button>
                        <button
                          type="button"
                          className="ag-btn ghost"
                          disabled={busy}
                          onClick={() => setEditingId(null)}
                        >
                          取消
                        </button>
                      </div>
                      <div className="ag-schedule-row">
                        <div className="ag-quick-dates" role="group" aria-label="修改截止日期">
                          {quickDates.map((q) => (
                            <button
                              key={q.label}
                              type="button"
                              className={`ag-date-pill${editDueDate === q.value ? " active" : ""}`}
                              onClick={() => setEditDueDate(q.value)}
                            >
                              {q.label}
                            </button>
                          ))}
                        </div>
                        <input
                          type="date"
                          className="ag-date-input"
                          aria-label="编辑待办截止日期"
                          value={editDueDate}
                          onChange={(e) => setEditDueDate(e.target.value)}
                        />
                      </div>
                    </div>
                  )}

                  {isCompleting && (
                    <div className="ag-todo-complete-panel">
                      <div className="ag-todo-note-box">
                        <input
                          type="text"
                          value={completionNote}
                          onChange={(e) => setCompletionNote(e.target.value)}
                          onKeyDown={(e) => {
                            if (e.key === "Enter") {
                              e.preventDefault();
                              submitComplete(t.todo_id);
                            } else if (e.key === "Escape") {
                              setCompletingId(null);
                            }
                          }}
                          placeholder="补充本次跟进结果（可选，直接回车快速完成）…"
                        />
                        <button
                          type="button"
                          className="ag-btn solid"
                          disabled={busy}
                          onClick={() => submitComplete(t.todo_id)}
                        >
                          确认完成
                        </button>
                      </div>
                      <div className="ag-todo-complete-next">
                        <input
                          type="text"
                          value={nextTodoTitle}
                          onChange={(e) => setNextTodoTitle(e.target.value)}
                          onKeyDown={(e) => {
                            if (e.key === "Enter") {
                              e.preventDefault();
                              submitComplete(t.todo_id);
                            } else if (e.key === "Escape") {
                              setCompletingId(null);
                            }
                          }}
                          placeholder="下次跟进事项（可选，仅选日期则默认建「跟进回访」）…"
                        />
                        <div className="ag-quick-dates" role="group" aria-label="下次跟进时间">
                          {nextFollowUpDates.map((q) => (
                            <button
                              key={q.label}
                              type="button"
                              className={`ag-date-pill${nextDueDate === q.value ? " active" : ""}`}
                              onClick={() => setNextDueDate(q.value)}
                            >
                              {q.label}
                            </button>
                          ))}
                        </div>
                        <input
                          type="date"
                          className="ag-date-input"
                          aria-label="下次跟进日期"
                          value={nextDueDate}
                          onChange={(e) => setNextDueDate(e.target.value)}
                        />
                      </div>
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        )}
      </div>
    </>
  );
}
