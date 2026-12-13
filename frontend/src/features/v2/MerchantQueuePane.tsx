import { useState } from "react";
import { ChevronDown, FileText, Megaphone, RefreshCw } from "lucide-react";
import type {
  V2CampaignSummary,
  V2MerchantCard,
  V2Stage,
  V2StatusFilter,
} from "../../api/types";
import { beijingOffsetDate } from "./beijingTime";
import {
  UNCONVERTED_STAGES,
  formatCompactScheduleTag,
  formatStageLabel,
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
  stageFilter = "all",
  stageCounts,
  campaignSummary,
  items,
  activeId,
  pinnedOutOfFilter,
  busy,
  hasData,
  onSelect,
  onChangeStageFilter,
  onOpenCampaignDialog,
}: {
  heading: string;
  statusFilter: V2StatusFilter;
  stageFilter?: V2Stage | "all";
  stageCounts?: { total: number; byStage: Record<V2Stage, number> };
  campaignSummary?: V2CampaignSummary;
  items: V2MerchantCard[];
  activeId: string | null;
  pinnedOutOfFilter: boolean;
  busy: boolean;
  hasData: boolean;
  onSelect: (contactId: string) => void;
  onChangeStageFilter?: (next: V2Stage | "all") => void;
  onOpenCampaignDialog?: () => void;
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
      m.stage === "已下单"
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
          <span
            className={`ag-time-tag ${isPinnedOut ? "muted" : tag.tone}`}
            title={
              isPinnedOut
                ? "该商家已移出当前筛选列表，切换至其他商家或筛选条件后自动收起"
                : undefined
            }
          >
            {isPinnedOut ? "当前查看" : tag.text}
          </span>
        </div>
        <p className="ag-queue-preview">{previewText}</p>
      </button>
    );
  };

  const pinnedItem =
    pinnedOutOfFilter && items.length > 0 && items[0].contact_id === activeId
      ? items[0]
      : null;
  const groupableItems = pinnedItem ? items.slice(1) : items;
  const scheduleGroups =
    statusFilter === "todo" ? groupTodoMerchantsBySchedule(groupableItems, todayStr) : null;

  return (
    <aside className="ag-queue-pane" aria-label="商家跟进队列">
      <div className="ag-pane-caption">
        <span className="ag-pane-caption-main">
          <span>{heading}</span>
          <em>{groupableItems.length}</em>
        </span>
        {statusFilter === "unconverted" && onOpenCampaignDialog && (
          <button
            type="button"
            className={`ag-wave-trigger-btn${campaignSummary?.cycle_due ? " is-due" : ""}`}
            onClick={onOpenCampaignDialog}
            title={
              campaignSummary?.cycle_due
                ? `距上一轮价卡触达已 ${campaignSummary.days_since_last_wave} 天，建议发起新一轮触达`
                : "按半月节奏一键向未转化商家发起新价卡或海报跟进"
            }
          >
            {campaignSummary?.cycle_due && <span className="ag-wave-due-dot" aria-hidden="true" />}
            <Megaphone size={12.5} />
            <span>发起价卡触达</span>
          </button>
        )}
      </div>

      {statusFilter === "unconverted" && onChangeStageFilter && (
        <div className="ag-unconverted-subbar" aria-label="未转化阶段细分">
          <button
            type="button"
            className={`ag-substage-pill${stageFilter === "all" ? " active" : ""}`}
            onClick={() => onChangeStageFilter("all")}
          >
            全部 <em>{stageCounts?.total ?? items.length}</em>
          </button>
          {UNCONVERTED_STAGES.map((st) => (
            <button
              key={st}
              type="button"
              className={`ag-substage-pill${stageFilter === st ? " active" : ""}`}
              onClick={() => onChangeStageFilter(st)}
            >
              {formatStageLabel(st)} <em>{stageCounts?.byStage[st] ?? 0}</em>
            </button>
          ))}
        </div>
      )}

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
          {pinnedItem && renderCard(pinnedItem)}
          {scheduleGroups.map((group) => {
            const isCollapsed = !!collapsedGroups[group.key];
            return (
              <div
                key={group.key}
                className={`ag-schedule-group${group.key === "campaign" ? " is-campaign" : ""}${isCollapsed ? " is-collapsed" : ""}`}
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
