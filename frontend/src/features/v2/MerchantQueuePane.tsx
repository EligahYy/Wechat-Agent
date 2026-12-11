import { useState } from "react";
import { ChevronDown, FileText, RefreshCw } from "lucide-react";
import type { V2MerchantCard, V2StatusFilter } from "../../api/types";
import { beijingOffsetDate } from "./beijingTime";
import {
  formatCompactScheduleTag,
  groupTodoMerchantsBySchedule,
  isSuspectedNonMerchant,
} from "./workspaceState";

function dotClass(priority: number): string {
  if (priority === 0) return "ag-dot p0";
  if (priority === 1) return "ag-dot p1";
  if (priority === 2) return "ag-dot p2";
  return "ag-dot p3";
}

export function MerchantQueuePane({
  heading,
  statusFilter,
  items,
  activeId,
  pinnedOutOfFilter,
  busy,
  hasData,
  onSelect,
}: {
  heading: string;
  statusFilter: V2StatusFilter;
  items: V2MerchantCard[];
  activeId: string | null;
  pinnedOutOfFilter: boolean;
  busy: boolean;
  hasData: boolean;
  onSelect: (contactId: string) => void;
}) {
  const todayStr = beijingOffsetDate(0);
  const [collapsedGroups, setCollapsedGroups] = useState<Record<string, boolean>>({});
  const toggleGroup = (key: string) => {
    setCollapsedGroups((prev) => ({ ...prev, [key]: !prev[key] }));
  };

  const renderCard = (m: V2MerchantCard) => {
    const isSelected = activeId === m.contact_id;
    const isPinnedOut = isSelected && pinnedOutOfFilter;
    const tag = formatCompactScheduleTag(m, todayStr);
    const previewText =
      m.stage === "备货中"
        ? m.next_todo_title ||
          m.next_action ||
          ((m.unverified_intent_count ?? 0) > 0
            ? "有新备货意向待核实单号，点击查看备货档案"
            : m.goods_summary || m.route_quote || m.summary || "点击查看备货档案与下单记录")
        : m.next_todo_title
          ? m.next_todo_title
          : m.next_action
            ? m.next_action
            : m.blocker
              ? `卡点：${m.blocker}`
              : m.summary || m.goods_summary || "点击查看沟通详情";

    return (
      <button
        key={m.contact_id}
        type="button"
        role="option"
        aria-selected={isSelected}
        className={`ag-queue-card minimal${isSelected ? " selected" : ""}${isPinnedOut ? " pinned-out" : ""}`}
        onClick={() => onSelect(m.contact_id)}
      >
        <div className="ag-queue-top">
          <span className={dotClass(m.follow_up_priority)} />
          <strong className="ag-queue-name">{m.display_name}</strong>
          {(m.linked_members?.length ?? 0) > 0 && (
            <span
              className="ag-queue-company-tag"
              title={`同公司已合并 ${(m.linked_members?.length ?? 0) + 1} 位联系人`}
            >
              共{(m.linked_members?.length ?? 0) + 1}人
            </span>
          )}
          {isSuspectedNonMerchant(m) && (
            <span className="ag-suspect-dot" title="AI 提示疑似非商家" aria-label="疑似非商家" />
          )}
          <span className={`ag-time-tag ${tag.tone}`}>
            {isPinnedOut ? "已处理" : tag.text}
          </span>
        </div>
        <p className="ag-queue-preview">{previewText}</p>
      </button>
    );
  };

  const scheduleGroups =
    statusFilter === "todo" ? groupTodoMerchantsBySchedule(items, todayStr) : null;

  return (
    <aside className="ag-queue-pane" aria-label="商家跟进队列">
      <div className="ag-pane-caption">
        <span>{heading}</span>
        <em>{items.length}</em>
      </div>

      {busy && !hasData ? (
        <div className="ag-empty">
          <RefreshCw size={20} className="spin" />
          <span>正在加载队列…</span>
        </div>
      ) : !items.length ? (
        <div className="ag-empty">
          <FileText size={22} />
          <strong>暂无符合条件的商家</strong>
          <p>切换顶部状态或搜索词即可查看其他商家。</p>
        </div>
      ) : scheduleGroups ? (
        <div className="ag-queue-list" role="listbox" aria-label="按时间分组的待跟进商家">
          {scheduleGroups.map((group) => {
            const isCollapsed = !!collapsedGroups[group.key];
            return (
              <div
                key={group.key}
                className={`ag-schedule-group${isCollapsed ? " is-collapsed" : ""}`}
              >
                <button
                  type="button"
                  className="ag-schedule-group-head"
                  aria-expanded={!isCollapsed}
                  onClick={() => toggleGroup(group.key)}
                >
                  <span className="ag-schedule-group-title">
                    <ChevronDown size={14} className="ag-schedule-group-chevron" aria-hidden="true" />
                    <span>{group.label}</span>
                  </span>
                  <em>{group.items.length}</em>
                </button>
                {!isCollapsed && (
                  <div className="ag-schedule-group-body">
                    {group.items.map(renderCard)}
                  </div>
                )}
              </div>
            );
          })}
        </div>
      ) : (
        <div className="ag-queue-list" role="listbox" aria-label="商家列表">
          {items.map(renderCard)}
        </div>
      )}
    </aside>
  );
}
