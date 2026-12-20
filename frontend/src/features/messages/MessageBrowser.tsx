import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { CalendarDays, ChevronLeft, ChevronRight, Layers, X } from "lucide-react";
import { messageFor, request } from "../../api/client";
import type { ContactKey } from "../../api/types";
import { beijingToday, MessageCalendar, type CalendarData } from "./MessageCalendar";
import { MessageTimeline } from "./MessageTimeline";
import { ReadCache } from "./ReadCache";

export type MessageJumpTarget = {
  day: string;
  messageId: string;
  seq: number;
};

const WEEKDAYS_ZH = ["周日", "周一", "周二", "周三", "周四", "周五", "周六"] as const;

function formatWeekdayZh(isoDay: string): string {
  const parts = isoDay.split("-").map(Number);
  if (parts.length !== 3 || parts.some((n) => Number.isNaN(n))) return "";
  const d = new Date(Date.UTC(parts[0], parts[1] - 1, parts[2], 12, 0, 0));
  return WEEKDAYS_ZH[d.getUTCDay()] || "";
}

export function MessageBrowser({
  contact,
  revision,
  visible = true,
  jumpTarget = null,
  compact = false,
}: {
  contact: ContactKey;
  revision: number;
  visible?: boolean;
  jumpTarget?: MessageJumpTarget | null;
  compact?: boolean;
}) {
  const [month, setMonth] = useState(beijingToday().slice(0, 7));
  const [source, setSource] = useState("");
  const [day, setDay] = useState<string | null>(null);
  const [continuous, setContinuous] = useState(false);
  const [latest, setLatest] = useState(0);
  const [calendarOpen, setCalendarOpen] = useState(false);
  const [data, setData] = useState<CalendarData | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [refresh, setRefresh] = useState(0);
  const [focusTarget, setFocusTarget] = useState<{
    messageId: string;
    seq: number;
    preserveFilters?: boolean;
  } | null>(null);
  const [popoverStyle, setPopoverStyle] = useState<{ top: number; left: number }>({
    top: 72,
    left: 24,
  });

  const version = useRef(0);
  const previous = useRef(contact.contact_id);
  const initialized = useRef(false);
  const cache = useRef(new ReadCache<CalendarData>());
  const lastJumpSeq = useRef(0);
  const internalFocusSeq = useRef(100000);
  const speechAnchorRef = useRef<string | null>(null);
  const pendingSourceSyncRef = useRef(false);
  const calendarToggleRef = useRef<HTMLButtonElement | null>(null);
  const calendarPopoverRef = useRef<HTMLDivElement | null>(null);
  const wasCalendarOpenRef = useRef(false);

  useEffect(() => {
    if (previous.current !== contact.contact_id) {
      previous.current = contact.contact_id;
      initialized.current = false;
      speechAnchorRef.current = null;
      pendingSourceSyncRef.current = false;
      setSource("");
      setDay(null);
      setContinuous(false);
      setFocusTarget(null);
      setCalendarOpen(false);
    }
  }, [contact.contact_id]);

  useEffect(() => {
    cache.current.clear();
  }, [revision, refresh]);

  useLayoutEffect(() => {
    if (!compact || !calendarOpen) return;
    const updatePosition = () => {
      const rect = calendarToggleRef.current?.getBoundingClientRect();
      if (!rect) return;
      const popWidth = 356;
      const popHeight = calendarPopoverRef.current?.offsetHeight || 368;
      const vw = window.innerWidth || 1280;
      const vh = window.innerHeight || 800;
      const left = Math.max(12, Math.min(rect.left, vw - popWidth - 12));
      const spaceBelow = vh - rect.bottom - 12;
      const top =
        spaceBelow >= popHeight || rect.top < popHeight
          ? Math.min(rect.bottom + 6, Math.max(12, vh - popHeight - 12))
          : Math.max(12, rect.top - popHeight - 6);
      setPopoverStyle({ top, left });
    };
    updatePosition();
    window.addEventListener("resize", updatePosition);
    window.addEventListener("scroll", updatePosition, true);
    return () => {
      window.removeEventListener("resize", updatePosition);
      window.removeEventListener("scroll", updatePosition, true);
    };
  }, [calendarOpen, compact]);

  useEffect(() => {
    if (!compact) return;
    if (calendarOpen) {
      wasCalendarOpenRef.current = true;
      if (
        calendarPopoverRef.current &&
        !calendarPopoverRef.current.contains(document.activeElement)
      ) {
        calendarPopoverRef.current.focus();
      }
    } else if (wasCalendarOpenRef.current) {
      wasCalendarOpenRef.current = false;
      calendarToggleRef.current?.focus();
    }
  }, [calendarOpen, compact]);

  useEffect(() => {
    if (!calendarOpen || !compact) return;
    const onPointerDown = (ev: PointerEvent) => {
      const target = ev.target as HTMLElement | null;
      if (!target) return;
      if (calendarPopoverRef.current?.contains(target)) return;
      if (calendarToggleRef.current?.contains(target)) return;
      if (target.closest(".select-menu")) return;
      if (document.querySelector('.crm-calendar-popover [role="combobox"][aria-expanded="true"]')) {
        return;
      }
      setCalendarOpen(false);
    };
    const onEsc = (ev: KeyboardEvent) => {
      if (ev.key !== "Escape") return;
      if (document.querySelector('.crm-calendar-popover [role="combobox"][aria-expanded="true"]')) {
        return;
      }
      ev.preventDefault();
      ev.stopPropagation();
      setCalendarOpen(false);
    };
    document.addEventListener("pointerdown", onPointerDown, true);
    window.addEventListener("keydown", onEsc, true);
    return () => {
      document.removeEventListener("pointerdown", onPointerDown, true);
      window.removeEventListener("keydown", onEsc, true);
    };
  }, [calendarOpen, compact]);

  useEffect(() => {
    if (!jumpTarget || jumpTarget.seq === lastJumpSeq.current) return;
    lastJumpSeq.current = jumpTarget.seq;
    initialized.current = true;
    pendingSourceSyncRef.current = false;
    setSource("");
    setContinuous(false);
    setDay(jumpTarget.day);
    setMonth(jumpTarget.day.slice(0, 7));
    setLatest(0);
    setCalendarOpen(false);
    setFocusTarget({
      messageId: jumpTarget.messageId,
      seq: jumpTarget.seq,
      preserveFilters: false,
    });
  }, [jumpTarget]);

  useEffect(() => {
    const id = ++version.current;
    const controller = new AbortController();
    if (!visible) return;
    const key = JSON.stringify([
      contact.account_id,
      contact.contact_id,
      month,
      source,
      revision,
      refresh,
    ]);
    const accept = (result: CalendarData) => {
      if (id !== version.current) return;
      if (!initialized.current) {
        initialized.current = true;
        const lf = result.latest_focus;
        const initial =
          lf?.day ||
          Object.keys(result.days).sort().at(-1) ||
          result.latest_day ||
          beijingToday();
        const initialMonth = initial.slice(0, 7);
        setDay(initial);
        if (lf?.message_id) {
          setLatest(0);
          setFocusTarget({
            messageId: lf.message_id,
            seq: ++internalFocusSeq.current,
            preserveFilters: true,
          });
        } else {
          setLatest(1);
        }
        if (initialMonth !== month) {
          setMonth(initialMonth);
          setData(result);
          setBusy(false);
          return;
        }
      } else if (pendingSourceSyncRef.current) {
        pendingSourceSyncRef.current = false;
        if (!continuous && (!day || !result.days[day])) {
          const lf = result.latest_focus;
          const nextDay =
            lf?.day ||
            Object.keys(result.days).sort().at(-1) ||
            result.latest_day;
          if (nextDay) {
            setDay(nextDay);
            if (nextDay.slice(0, 7) !== month) {
              setMonth(nextDay.slice(0, 7));
            }
            if (lf?.message_id) {
              setLatest(0);
              setFocusTarget({
                messageId: lf.message_id,
                seq: ++internalFocusSeq.current,
                preserveFilters: true,
              });
            } else {
              setLatest((v) => v + 1);
              setFocusTarget(null);
            }
          }
        }
      }
      setData(result);
      setBusy(false);
    };
    setError("");
    const cached = cache.current.get(key);
    if (cached) {
      accept(cached);
      return;
    }
    setBusy(true);
    request<CalendarData>(
      `/api/contacts/${encodeURIComponent(contact.contact_id)}/message-calendar?${new URLSearchParams(
        {
          account_id: contact.account_id,
          month,
          ...(source ? { conversation_id: source } : {}),
        },
      )}`,
      { signal: controller.signal },
    )
      .then((result) => {
        if (id === version.current) {
          cache.current.set(key, result);
          accept(result);
        }
      })
      .catch((reason) => {
        if (!controller.signal.aborted && id === version.current) {
          setError(messageFor(reason));
          setBusy(false);
        }
      });
    return () => controller.abort();
  }, [contact.account_id, contact.contact_id, month, source, revision, refresh, visible]);

  const sortedActiveDays = useMemo(() => {
    const set = new Set<string>(data?.active_days || []);
    Object.keys(data?.days || {}).forEach((d) => set.add(d));
    return Array.from(set).sort();
  }, [data]);

  const prevActiveDay = useMemo(() => {
    if (!day) return null;
    for (let i = sortedActiveDays.length - 1; i >= 0; i -= 1) {
      if (sortedActiveDays[i] < day) return sortedActiveDays[i];
    }
    return null;
  }, [day, sortedActiveDays]);

  const nextActiveDay = useMemo(() => {
    if (!day) return null;
    for (let i = 0; i < sortedActiveDays.length; i += 1) {
      if (sortedActiveDays[i] > day) return sortedActiveDays[i];
    }
    return null;
  }, [day, sortedActiveDays]);

  const recentQuickDays = useMemo(() => {
    if (sortedActiveDays.length <= 1) return [];
    if (!day) return sortedActiveDays.slice(-6);
    const idx = sortedActiveDays.findIndex((d) => d >= day);
    if (idx === -1) return sortedActiveDays.slice(-6);
    const start = Math.max(0, Math.min(idx - 3, sortedActiveDays.length - 6));
    return sortedActiveDays.slice(start, start + 6);
  }, [day, sortedActiveDays]);

  const select = (value: string) => {
    setContinuous(false);
    setDay(value);
    if (value.slice(0, 7) !== month) {
      setMonth(value.slice(0, 7));
    }
    setLatest(0);
    setFocusTarget(null);
    setCalendarOpen(false);
  };

  const goLatest = () => {
    const lf = data?.latest_focus;
    const targetDay = lf?.day || data?.latest_day;
    if (targetDay) {
      setContinuous(false);
      setDay(targetDay);
      setMonth(targetDay.slice(0, 7));
      if (lf?.message_id) {
        setLatest(0);
        setFocusTarget({
          messageId: lf.message_id,
          seq: ++internalFocusSeq.current,
          preserveFilters: true,
        });
      } else {
        setLatest((value) => value + 1);
        setFocusTarget(null);
      }
      setCalendarOpen(false);
    }
  };

  const handleSourceChange = (nextSource: string) => {
    setFocusTarget(null);
    pendingSourceSyncRef.current = Boolean(nextSource);
    setSource(nextSource);
  };

  return (
    <section
      className={`message-browser has-details${compact ? " is-compact" : ""}${!compact && calendarOpen ? " calendar-open" : ""}`}
      aria-label="聊天记录浏览"
    >
      {error && (
        <div className="error-banner" role="alert">
          {error}
          <button className="text-button" onClick={() => setRefresh((value) => value + 1)}>
            重试日历
          </button>
        </div>
      )}

      {!compact && (
        <aside className="message-calendar-column">
          <MessageCalendar
            month={month}
            selected={continuous ? null : day}
            data={data}
            busy={busy}
            onMonth={setMonth}
            onSelect={select}
            onLatest={goLatest}
          />
        </aside>
      )}

      {day ? (
        <section className="message-details" aria-label="当天消息详情">
          <header className="message-details-heading crm-date-nav-bar">
            <div className="crm-date-nav-left">
              <button
                ref={calendarToggleRef}
                type="button"
                className="text-button calendar-toggle crm-date-picker-btn"
                onClick={() => setCalendarOpen((value) => !value)}
                aria-expanded={calendarOpen}
              >
                <CalendarDays size={15} />
                选择日期
              </button>
              <button
                type="button"
                className={`crm-crossday-btn${continuous ? " is-active" : ""}`}
                aria-pressed={continuous}
                title="开启后上下滚动可直接跨天连续浏览聊天记录，不受单日截断"
                onClick={() => {
                  if (!continuous) {
                    if (speechAnchorRef.current) {
                      setFocusTarget({
                        messageId: speechAnchorRef.current,
                        seq: ++internalFocusSeq.current,
                        preserveFilters: true,
                      });
                    }
                    setContinuous(true);
                  } else {
                    setFocusTarget(null);
                    setContinuous(false);
                  }
                }}
              >
                <Layers size={13} />
                <span>跨天连续</span>
              </button>
            </div>

            <div className="crm-date-stepper">
              <button
                type="button"
                className="crm-day-step-btn"
                aria-label="上一活跃日"
                title={prevActiveDay ? `上一沟通日：${prevActiveDay}` : "已是更早沟通日"}
                disabled={!prevActiveDay}
                onClick={() => prevActiveDay && select(prevActiveDay)}
              >
                <ChevronLeft size={15} />
              </button>
              <div className={`crm-current-date-pill${continuous ? " is-continuous" : ""}`}>
                <h3>{continuous ? "跨天连续浏览" : day.replaceAll("-", " / ")}</h3>
                {!continuous && (
                  <span className="crm-date-weekday">{formatWeekdayZh(day)}</span>
                )}
              </div>
              <button
                type="button"
                className="crm-day-step-btn"
                aria-label="下一活跃日"
                title={nextActiveDay ? `下一沟通日：${nextActiveDay}` : "已是最新沟通日"}
                disabled={!nextActiveDay}
                onClick={() => nextActiveDay && select(nextActiveDay)}
              >
                <ChevronRight size={15} />
              </button>
            </div>

            <button
              type="button"
              className="text-button crm-go-latest-btn"
              disabled={busy || (!data?.latest_day && !data?.latest_focus)}
              title="直接定位到该联系人（或公司主沟通人）的最新一条消息"
              onClick={goLatest}
            >
              回到最新
            </button>
          </header>

          {recentQuickDays.length > 1 && (
            <div className="crm-active-days-strip" role="group" aria-label="近期有消息日期快捷切换">
              <span className="crm-active-days-label">沟通日：</span>
              {recentQuickDays.map((d) => {
                const isCur = !continuous && d === day;
                return (
                  <button
                    key={d}
                    type="button"
                    className={`crm-day-chip${isCur ? " is-active" : ""}`}
                    aria-pressed={isCur}
                    onClick={() => select(d)}
                  >
                    {d.slice(5)}
                  </button>
                );
              })}
            </div>
          )}

          <MessageTimeline
            contact={contact}
            revision={revision}
            visible={visible}
            day={continuous ? undefined : day}
            latestVersion={latest}
            focusTarget={focusTarget}
            onSourceChange={handleSourceChange}
            onClearFocus={() => setFocusTarget(null)}
            onSpeechAnchorChange={(msgId) => {
              speechAnchorRef.current = msgId;
            }}
          />
        </section>
      ) : (
        <section className="message-details empty-state" aria-label="当天消息详情">
          <span role="status">
            {error ? "最新消息读取失败，请重试" : "正在读取最新消息…"}
          </span>
        </section>
      )}

      {compact &&
        calendarOpen &&
        createPortal(
          <div
            ref={calendarPopoverRef}
            tabIndex={-1}
            className="crm-calendar-popover"
            style={{ top: `${popoverStyle.top}px`, left: `${popoverStyle.left}px` }}
            role="dialog"
            aria-label="选择消息日期"
          >
            <header className="crm-calendar-popover-head">
              <strong>选择消息日期</strong>
              <button
                type="button"
                className="bento-icon-btn"
                aria-label="关闭日历浮层"
                onClick={() => setCalendarOpen(false)}
              >
                <X size={15} />
              </button>
            </header>
            <div className="crm-calendar-popover-body">
              <MessageCalendar
                month={month}
                selected={continuous ? null : day}
                data={data}
                busy={busy}
                onMonth={setMonth}
                onSelect={select}
                onLatest={goLatest}
              />
            </div>
          </div>,
          document.body,
        )}
    </section>
  );
}
