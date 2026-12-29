import { useState } from "react";
import type { AdjudicationCase, AdjudicationOption } from "../../api/types";
import { formatDeltaMinutes, formatMin } from "./l2Helpers";

interface AdjudicationDecisionProps {
  data: AdjudicationCase;
  busy: boolean;
  onDecide: (
    caseId: string,
    optionId: AdjudicationOption["option_id"],
    decisionNote: string,
    directorName: string
  ) => void | Promise<void>;
}

export function AdjudicationDecision({ data, busy, onDecide }: AdjudicationDecisionProps) {
  const [note, setNote] = useState("");
  const [directorName, setDirectorName] = useState("人类导演");
  const [pendingOption, setPendingOption] = useState<string>("");

  const snapshot = data.snapshot;

  const handleAdopt = async (optionId: AdjudicationOption["option_id"]) => {
    if (busy || pendingOption) return;
    setPendingOption(optionId);
    try {
      await onDecide(
        data.case_id,
        optionId,
        note.trim(),
        directorName.trim() || "人类导演"
      );
    } finally {
      setPendingOption("");
    }
  };

  return (
    <>
      <div className="gov-chip-row" style={{ marginBottom: 6 }}>
        <span className="gov-chip">
          已完成 {snapshot.completed_slices}/{snapshot.total_slices} 切片
        </span>
        <span className="gov-chip">已耗时 {formatMin(snapshot.elapsed_minutes)}</span>
        <span className="gov-chip">
          剩余关键路径 {formatMin(snapshot.remaining_critical_minutes)}
        </span>
        <span className="gov-chip">预算余量 {formatMin(snapshot.budget_margin_minutes)}</span>
        <span className="gov-chip">
          可复用切片 {snapshot.reusable_merged_slices.length}
        </span>
        {snapshot.blocked_group_id && (
          <span className="gov-chip">受阻切片 {snapshot.blocked_group_id}</span>
        )}
      </div>

      <div className="gov-form-grid" style={{ marginTop: 0, marginBottom: 8 }}>
        <label>
          裁决备注（可选）
          <input
            value={note}
            placeholder="填写裁决说明；方案 B 将作为受控改案要求"
            onChange={(e) => setNote(e.target.value)}
          />
        </label>
        <label>
          签收导演（director_name）
          <input
            value={directorName}
            placeholder="人类导演"
            onChange={(e) => setDirectorName(e.target.value)}
          />
        </label>
      </div>

      <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
        {data.options.map((opt) => (
          <div key={opt.option_id} className="gov-item">
            <div className="gov-item-head">
              <strong>{opt.title}</strong>
              <span className="gov-pill is-warn">{opt.option_id}</span>
              <span className="gov-chip">时间账单 {formatDeltaMinutes(opt.delta_minutes)}</span>
              <span className="gov-chip">标脏 {opt.dirty_node_ids.length}</span>
              <span className="gov-chip">复用 {opt.reusable_node_ids.length}</span>
              {opt.cut_node_ids.length > 0 && (
                <span className="gov-chip">裁减 {opt.cut_node_ids.length}</span>
              )}
            </div>
            <div className="gov-note">{opt.description}</div>
            <div className="gov-note">取舍说明：{opt.tradeoff_note}</div>
            {opt.dirty_node_ids.length > 0 && (
              <div className="gov-note">
                标脏切片：<code>{opt.dirty_node_ids.join("、")}</code>
              </div>
            )}
            {opt.reusable_node_ids.length > 0 && (
              <div className="gov-note">
                复用切片：<code>{opt.reusable_node_ids.join("、")}</code>
              </div>
            )}
            {opt.cut_node_ids.length > 0 && (
              <div className="gov-note">
                裁减切片：<code>{opt.cut_node_ids.join("、")}</code>
              </div>
            )}
            <div className="btn-row">
              <button
                type="button"
                className="primary-btn btn-xs"
                disabled={busy || Boolean(pendingOption)}
                onClick={() => void handleAdopt(opt.option_id)}
              >
                {pendingOption === opt.option_id
                  ? "正在执行裁决…"
                  : `采纳 ${opt.option_id.split("_")[0]} 方案`}
              </button>
            </div>
          </div>
        ))}
      </div>
    </>
  );
}
