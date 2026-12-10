import { useState } from "react";
import {
  CalendarClock,
  ChevronRight,
  Plus,
  Sparkles,
  X,
} from "lucide-react";
import type {
  V2EvidenceSnippet,
  V2MerchantTodo,
} from "../../api/types";
import { beijingOffsetDate } from "./beijingTime";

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
  onUpdateTodo: (
    todoId: string,
    patch: {
      status?: "open" | "done" | "dismissed";
      due_date?: string;
      completion_note?: string;
    },
  ) => Promise<void>;
  onJumpToMessage: (snippet: V2EvidenceSnippet) => void;
}) {
  const [newTitle, setNewTitle] = useState("");
  const [newDueDate, setNewDueDate] = useState("");
  const [composerOpen, setComposerOpen] = useState(false);
  const [creating, setCreating] = useState(false);
  const [completingId, setCompletingId] = useState<string | null>(null);
  const [completionNote, setCompletionNote] = useState("");
  const [busyTodoId, setBusyTodoId] = useState<string | null>(null);

  const todayStr = beijingOffsetDate(0);

  const quickDates = [
    { label: "尽快", value: "" },
    { label: "今天", value: todayStr },
    { label: "明天", value: beijingOffsetDate(1) },
    { label: "3天后", value: beijingOffsetDate(3) },
    { label: "下周", value: beijingOffsetDate(7) },
  ];

  const suggestedTodos = todos.filter((t) => t.status === "suggested");
  const openTodos = todos.filter((t) => t.status === "open");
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

  const handleAction = async (
    todoId: string,
    patch: {
      status?: "open" | "done" | "dismissed";
      due_date?: string;
      completion_note?: string;
    },
  ) => {
    setBusyTodoId(todoId);
    try {
      await onUpdateTodo(todoId, patch);
      if (completingId === todoId) {
        setCompletingId(null);
        setCompletionNote("");
      }
    } finally {
      setBusyTodoId(null);
    }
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

      {suggestedTodos.length > 0 && (
        <div className="ag-todo-section suggested">
          <div className="ag-todo-section-head">
            <strong>
              <Sparkles size={14} />
              待确认建议（{suggestedTodos.length}）
            </strong>
          </div>
          <div className="ag-todo-list">
            {suggestedTodos.map((t) => {
              const busy = busyTodoId === t.todo_id;
              return (
                <div key={t.todo_id} className="ag-todo-item">
                  <div className="ag-todo-item-main">
                    <div className="ag-todo-item-left">
                      <div>
                        <div className="ag-todo-title">{t.title}</div>
                        <div className="ag-todo-meta">
                          <span className="ag-todo-ai-tag">AI 建议</span>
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
                        className="ag-btn solid"
                        disabled={busy}
                        onClick={() => void handleAction(t.todo_id, { status: "open" })}
                      >
                        确认执行
                      </button>
                      <button
                        type="button"
                        className="ag-btn ghost"
                        disabled={busy}
                        onClick={() => {
                          setCompletingId(t.todo_id);
                          setCompletionNote("");
                        }}
                      >
                        已完成
                      </button>
                      <button
                        type="button"
                        className="ag-icon-del"
                        disabled={busy}
                        title="忽略此建议"
                        onClick={() => void handleAction(t.todo_id, { status: "dismissed" })}
                      >
                        <X size={14} />
                      </button>
                    </div>
                  </div>
                  {completingId === t.todo_id && (
                    <div className="ag-todo-note-box">
                      <input
                        type="text"
                        value={completionNote}
                        onChange={(e) => setCompletionNote(e.target.value)}
                        onKeyDown={(e) => {
                          if (e.key === "Enter") {
                            e.preventDefault();
                            void handleAction(t.todo_id, {
                              status: "done",
                              completion_note: completionNote,
                            });
                          }
                        }}
                        placeholder="补充跟进结果（可选，直接回车或点确认完成）…"
                      />
                      <button
                        type="button"
                        className="ag-btn solid"
                        disabled={busy}
                        onClick={() =>
                          void handleAction(t.todo_id, {
                            status: "done",
                            completion_note: completionNote,
                          })
                        }
                      >
                        确认完成
                      </button>
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        </div>
      )}

      <div className="ag-todo-section">
        <div className="ag-todo-section-head">
          <strong>待执行清单（{openTodos.length}）</strong>
        </div>
        {todosBusy && !todos.length ? (
          <div className="ag-empty">正在读取待办清单…</div>
        ) : !openTodos.length ? (
          <div className="ag-empty compact">暂无待执行事项，可在上方输入添加。</div>
        ) : (
          <div className="ag-todo-list">
            {openTodos.map((t) => {
              const busy = busyTodoId === t.todo_id;
              const isCompleting = completingId === t.todo_id;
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
                        onClick={() => {
                          if (isCompleting) {
                            setCompletingId(null);
                          } else {
                            setCompletingId(t.todo_id);
                            setCompletionNote("");
                          }
                        }}
                      />
                      <div>
                        <div className="ag-todo-title">{t.title}</div>
                        <div className="ag-todo-meta">
                          <span className={dueClass(t.due_date)}>
                            <CalendarClock size={10} />
                            {dueLabel(t.due_date)}
                          </span>
                          {t.source === "ai" && <span className="ag-todo-ai-tag">AI 确认</span>}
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
                        title="移除此待办"
                        onClick={() => void handleAction(t.todo_id, { status: "dismissed" })}
                      >
                        <X size={14} />
                      </button>
                    </div>
                  </div>
                  {isCompleting && (
                    <div className="ag-todo-note-box">
                      <input
                        type="text"
                        value={completionNote}
                        onChange={(e) => setCompletionNote(e.target.value)}
                        onKeyDown={(e) => {
                          if (e.key === "Enter") {
                            e.preventDefault();
                            void handleAction(t.todo_id, {
                              status: "done",
                              completion_note: completionNote,
                            });
                          }
                        }}
                        placeholder="补充跟进结果（可选，直接回车或点确认完成）…"
                      />
                      <button
                        type="button"
                        className="ag-btn solid"
                        disabled={busy}
                        onClick={() =>
                          void handleAction(t.todo_id, {
                            status: "done",
                            completion_note: completionNote,
                          })
                        }
                      >
                        确认完成
                      </button>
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
