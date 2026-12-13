import { useEffect, useState } from "react";
import { Megaphone, RefreshCw, Sparkles } from "lucide-react";
import { messageFor, request } from "../../api/client";
import type { V2CampaignSummary, V2Stage } from "../../api/types";
import { Dialog } from "../../components/Dialog";
import { beijingOffsetDate } from "./beijingTime";
import { UNCONVERTED_STAGES, formatStageLabel } from "./workspaceState";

type WaveLaunchResponse = {
  preview_only: boolean;
  wave_id: string | null;
  title: string;
  stages: V2Stage[];
  min_silent_days: number;
  target_count: number;
  contact_ids: string[];
  summary: V2CampaignSummary;
};

const SILENT_DAY_OPTIONS = [
  { value: 15, label: "满 15 天（标准半月）" },
  { value: 10, label: "满 10 天（推荐）" },
  { value: 7, label: "满 7 天" },
  { value: 0, label: "不限天数（全部未转化）" },
];

function defaultWaveTitle(): string {
  const [, monthStr, dayStr] = beijingOffsetDate(0).split("-");
  const month = Number(monthStr) || new Date().getMonth() + 1;
  const day = Number(dayStr) || new Date().getDate();
  const half = day <= 15 ? "上半月" : "下半月";
  return `${month}月${half}欧区头程新价卡与船期`;
}

export function CampaignWaveDialog({
  open,
  accountId,
  summary,
  onClose,
  onLaunched,
  onSummaryChange,
}: {
  open: boolean;
  accountId: string;
  summary?: V2CampaignSummary;
  onClose: () => void;
  onLaunched: (result: WaveLaunchResponse) => void;
  onSummaryChange?: (next: V2CampaignSummary) => void;
}) {
  const [title, setTitle] = useState(defaultWaveTitle);
  const [liveSummary, setLiveSummary] = useState<V2CampaignSummary | undefined>(summary);

  useEffect(() => {
    setLiveSummary(summary);
  }, [summary]);
  const [selectedStages, setSelectedStages] = useState<V2Stage[]>(() => [
    ...UNCONVERTED_STAGES,
  ]);
  const [minSilentDays, setMinSilentDays] = useState<number>(10);
  const [previewCount, setPreviewCount] = useState<number | null>(null);
  const [previewing, setPreviewing] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    if (!open || !accountId) return;
    if (selectedStages.length === 0) {
      setPreviewCount(0);
      return;
    }
    let cancelled = false;
    setPreviewing(true);
    setError("");
    void request<WaveLaunchResponse>("/api/v2/campaigns/waves", {
      method: "POST",
      body: JSON.stringify({
        account_id: accountId,
        title: title.trim() || defaultWaveTitle(),
        stages: selectedStages,
        min_silent_days: minSilentDays,
        preview_only: true,
      }),
    })
      .then((res) => {
        if (!cancelled) {
          setPreviewCount(res.target_count);
          if (res.summary) {
            setLiveSummary(res.summary);
            onSummaryChange?.(res.summary);
          }
        }
      })
      .catch((reason) => {
        if (!cancelled) {
          setError(messageFor(reason));
        }
      })
      .finally(() => {
        if (!cancelled) {
          setPreviewing(false);
        }
      });
    return () => {
      cancelled = true;
    };
  }, [open, accountId, selectedStages, minSilentDays]);

  const toggleStage = (stage: V2Stage) => {
    setSelectedStages((prev) =>
      prev.includes(stage) ? prev.filter((s) => s !== stage) : [...prev, stage],
    );
  };

  const handleLaunch = async () => {
    if (!accountId || submitting || !title.trim() || selectedStages.length === 0) return;
    setSubmitting(true);
    setError("");
    try {
      const res = await request<WaveLaunchResponse>("/api/v2/campaigns/waves", {
        method: "POST",
        body: JSON.stringify({
          account_id: accountId,
          title: title.trim(),
          stages: selectedStages,
          min_silent_days: minSilentDays,
          preview_only: false,
        }),
      });
      onLaunched(res);
    } catch (reason) {
      setError(messageFor(reason));
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <Dialog open={open} title="发起新一轮价卡 / 海报触达" onClose={onClose}>
      <div className="ag-wave-dialog">
        {liveSummary?.wave_id && (
          <div className="ag-wave-prev-banner">
            <Sparkles size={14} />
            <span>
              上一轮「{liveSummary.title}」
              {typeof liveSummary.days_since_last_wave === "number"
                ? `（${liveSummary.days_since_last_wave} 天前）`
                : ""}
              已完成 {liveSummary.done_count}/{liveSummary.target_count} 家；发起新波次会自动替换上一轮未发完的旧价卡待办。
            </span>
          </div>
        )}

        <label className="field" htmlFor="ag-campaign-title-input">
          <span>本轮价卡或海报主题</span>
          <input
            id="ag-campaign-title-input"
            aria-label="本轮价卡或海报主题"
            type="text"
            value={title}
            maxLength={160}
            onChange={(ev) => setTitle(ev.target.value)}
            placeholder="例如：12月下半月欧区海运/卡航最新价卡"
          />
        </label>

        <div className="field">
          <span>覆盖未转化阶段</span>
          <div className="ag-wave-stage-pills" role="group" aria-label="覆盖未转化阶段">
            {UNCONVERTED_STAGES.map((st) => {
              const checked = selectedStages.includes(st);
              return (
                <button
                  key={st}
                  type="button"
                  aria-pressed={checked}
                  className={`ag-wave-pill${checked ? " active" : ""}`}
                  onClick={() => toggleStage(st)}
                >
                  {formatStageLabel(st)}
                </button>
              );
            })}
          </div>
        </div>

        <label className="field" htmlFor="ag-campaign-silent-select">
          <span>距上次跟进与客户发言静默门槛</span>
          <select
            id="ag-campaign-silent-select"
            className="ag-inline-select"
            value={String(minSilentDays)}
            onChange={(ev) => setMinSilentDays(Number(ev.target.value))}
          >
            {SILENT_DAY_OPTIONS.map((opt) => (
              <option key={opt.value} value={opt.value}>
                {opt.label}
              </option>
            ))}
          </select>
        </label>

        <div className="ag-wave-preview-box" role="status">
          {previewing ? (
            <>
              <RefreshCw size={14} className="spin" />
              <span>正在计算符合条件的未转化商家…</span>
            </>
          ) : (
            <>
              <Megaphone size={14} />
              <span>
                预计推入 <strong>{previewCount ?? summary?.default_eligible_count ?? 0}</strong> 家未转化商家（归入「待跟进 → 本轮价卡触达」折叠组，不影响紧急询价，已下单与已暂缓 100% 排除）
              </span>
            </>
          )}
        </div>

        {error && (
          <p className="field-message" role="alert">
            {error}
          </p>
        )}

        <div className="dialog-actions">
          <button type="button" className="button secondary ag-settings-btn" onClick={onClose}>
            取消
          </button>
          <button
            type="button"
            className="button primary ag-settings-btn"
            disabled={
              submitting ||
              !title.trim() ||
              selectedStages.length === 0 ||
              previewCount === 0
            }
            onClick={() => void handleLaunch()}
          >
            {submitting ? "正在生成…" : "一键推入待跟进"}
          </button>
        </div>
      </div>
    </Dialog>
  );
}
