import { ArrowRight, Clock } from "lucide-react";
import type { V2FollowUpLog } from "../../api/types";
import { formatBeijingShortTime } from "./beijingTime";
import { formatStageLabel } from "./workspaceState";

export function FollowUpTimeline({
  logs,
  busy,
}: {
  logs: V2FollowUpLog[];
  busy: boolean;
}) {
  return (
    <div className="ag-timeline-card">
      <div className="ag-timeline-head">
        <Clock size={14} />
        <strong>跟进记录时间轴</strong>
        <span className="ag-hint">{logs.length} 条记录</span>
      </div>

      {busy && !logs.length ? (
        <p className="ag-timeline-empty">正在加载跟进记录…</p>
      ) : !logs.length ? (
        <p className="ag-timeline-empty">
          暂无跟进记录。推进阶段或点击上方“完成本次跟进”后，这里会自动沉淀完整轨迹。
        </p>
      ) : (
        <ol className="ag-timeline-list">
          {logs.map((log) => (
            <li key={log.id} className="ag-timeline-item">
              <div className="ag-timeline-meta">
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
                <time className="ag-log-time">
                  {formatBeijingShortTime(log.created_at)}
                </time>
              </div>
              {log.note && <p className="ag-timeline-note">{log.note}</p>}
            </li>
          ))}
        </ol>
      )}
    </div>
  );
}
