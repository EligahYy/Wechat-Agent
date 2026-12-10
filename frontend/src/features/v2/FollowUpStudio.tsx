import { ArrowUpRight, CalendarClock, Check, FileText } from "lucide-react";
import type { V2EvidenceSnippet, V2MerchantCard, V2Stage } from "../../api/types";
import { beijingOffsetDate, formatBeijingShortTime } from "./beijingTime";
import { PIPELINE_STAGES } from "./workspaceState";

export function FollowUpStudio({
  selected,
  nextDateInput,
  nextActionInput,
  logNoteInput,
  savingPlan,
  submittingFollowUp,
  onChangeStage,
  onChangeNextDate,
  onChangeNextAction,
  onChangeLogNote,
  onSavePlan,
  onSubmitCheckIn,
  onJumpToMessage,
}: {
  selected: V2MerchantCard;
  nextDateInput: string;
  nextActionInput: string;
  logNoteInput: string;
  savingPlan: boolean;
  submittingFollowUp: boolean;
  onChangeStage: (stage: V2Stage) => void;
  onChangeNextDate: (value: string) => void;
  onChangeNextAction: (value: string) => void;
  onChangeLogNote: (value: string) => void;
  onSavePlan: () => void;
  onSubmitCheckIn: () => void;
  onJumpToMessage?: (snippet: V2EvidenceSnippet) => void;
}) {
  const pipelineIndex = PIPELINE_STAGES.indexOf(selected.stage);
  const quickDates = [
    { label: "今天", value: beijingOffsetDate(0) },
    { label: "明天", value: beijingOffsetDate(1) },
    { label: "3天后", value: beijingOffsetDate(3) },
    { label: "下周", value: beijingOffsetDate(7) },
    { label: "不设日期", value: "" },
  ];

  return (
    <>
      <div className="ag-stepper-card">
        <div className="ag-stepper-head">
          <strong>转化阶段推进</strong>
          <span className="ag-stepper-meta">
            {selected.stage === "暂缓" || selected.stage === "无效"
              ? `当前已归入「${selected.stage}」，点击下方任一阶段可重新激活`
              : selected.stage_locked
                ? "已人工锁定（AI 刷新不会覆盖）"
                : "点击任一阶段即可一键推进并锁定"}
          </span>
        </div>
        <div className="ag-stepper-track" role="group" aria-label="转化阶段">
          {PIPELINE_STAGES.map((s, idx) => {
            const isCurrent = selected.stage === s;
            const isPassed = pipelineIndex > idx;
            return (
              <button
                key={s}
                type="button"
                className={`ag-step-node${isCurrent ? " current" : ""}${isPassed ? " passed" : ""}`}
                onClick={() => onChangeStage(s)}
              >
                <span className="ag-step-idx">
                  {isPassed ? <Check size={11} /> : idx + 1}
                </span>
                <span>{s}</span>
              </button>
            );
          })}
        </div>
      </div>

      <div className="ag-bento-grid">
        <div className="ag-bento-card highlight">
          <span>当前最大卡点</span>
          <p>{selected.blocker || "暂无明显卡点"}</p>
        </div>
        <div className="ag-bento-card">
          <span>目的国 / 渠道与报价</span>
          <p>{selected.route_quote || "暂未提及"}</p>
        </div>
        <div className="ag-bento-card">
          <span>货品与货量</span>
          <p>{selected.goods_summary || "暂未提及"}</p>
        </div>
        <div className="ag-bento-card">
          <span>近期沟通摘要</span>
          <p>{selected.summary || "暂未生成摘要，点击右上角 AI 刷新"}</p>
        </div>
      </div>

      {selected.evidence_snippets && selected.evidence_snippets.length > 0 && (
        <div className="ag-evidence-card">
          <div className="ag-evidence-head">
            <FileText size={13} />
            <strong>AI 判断依据（原话溯源）</strong>
          </div>
          <ul className="ag-evidence-list">
            {selected.evidence_snippets.map((ev) => (
              <li key={ev.message_id}>
                <button
                  type="button"
                  className="ag-evidence-item ag-evidence-btn"
                  onClick={() => onJumpToMessage?.(ev)}
                  title="点击直达沟通原文并高亮此条消息"
                >
                  <span className="ag-evidence-who">{ev.sender_label}</span>
                  <span className="ag-evidence-text">{ev.text}</span>
                  <time className="ag-evidence-time">
                    {formatBeijingShortTime(ev.sent_at)}
                  </time>
                  <span className="ag-evidence-jump">
                    查看上下文
                    <ArrowUpRight size={11} />
                  </span>
                </button>
              </li>
            ))}
          </ul>
        </div>
      )}

      <div className="ag-followup-studio">
        <div className="ag-followup-head">
          <div className="ag-followup-title">
            <CalendarClock size={15} />
            <strong>跟进打卡与下次排期</strong>
          </div>
          <span className="ag-hint">
            {selected.last_followed_at
              ? `上次跟进：${formatBeijingShortTime(selected.last_followed_at)}`
              : "尚未记录人工跟进"}
          </span>
        </div>

        <div className="ag-schedule-row">
          <div className="ag-quick-dates">
            {quickDates.map((d) => (
              <button
                key={d.label}
                type="button"
                className={`ag-date-pill${nextDateInput === d.value ? " active" : ""}`}
                onClick={() => onChangeNextDate(d.value)}
              >
                {d.label}
              </button>
            ))}
          </div>
          <input
            type="date"
            className="ag-date-input"
            aria-label="自定义下次跟进日期"
            value={nextDateInput}
            onChange={(e) => onChangeNextDate(e.target.value)}
          />
        </div>

        <div className="ag-followup-fields">
          <input
            type="text"
            className="ag-field-input"
            value={nextActionInput}
            onChange={(e) => onChangeNextAction(e.target.value)}
            placeholder="下一步动作（如：周四核对装箱单与海派截单时间）"
          />
          <textarea
            className="ag-field-textarea"
            rows={2}
            value={logNoteInput}
            onChange={(e) => onChangeLogNote(e.target.value)}
            placeholder="本次跟进结果（如：已发德国海外仓报价，等老板内部对比后周三回复）"
          />
        </div>

        <div className="ag-followup-foot">
          <span className="ag-hint">
            设定未来日期后会自动归入「已排期」，到期日自动回到「待处理」
          </span>
          <div className="ag-followup-btns">
            <button
              type="button"
              className="ag-btn ghost"
              disabled={savingPlan || submittingFollowUp}
              onClick={onSavePlan}
            >
              {savingPlan ? "保存中…" : "仅保存排期"}
            </button>
            <button
              type="button"
              className="ag-btn solid"
              disabled={submittingFollowUp || savingPlan}
              onClick={onSubmitCheckIn}
            >
              <Check size={14} />
              {submittingFollowUp ? "提交中…" : "完成本次跟进"}
            </button>
          </div>
        </div>
      </div>
    </>
  );
}
