import { useEffect, useState } from "react";
import type { AdjudicationCase, AdjudicationOption } from "../../api/types";
import { formatDeltaMinutes, formatMin } from "./l2Helpers";

interface AdjudicationDecisionProps {
  data: AdjudicationCase;
  busy: boolean;
  onDecide: (
    caseId: string,
    optionId: AdjudicationOption["option_id"],
    decisionNote: string,
    directorName: string,
    extra?: { authorized_extra_minutes?: number | null; unlimited?: boolean }
  ) => Promise<string | null>;
}

export function AdjudicationDecision({ data, busy, onDecide }: AdjudicationDecisionProps) {
  const [note, setNote] = useState("");
  const [directorName, setDirectorName] = useState("人类导演");
  const [pendingOption, setPendingOption] = useState<string>("");
  const [selectedOption, setSelectedOption] = useState<string>("");
  const [extraMinutes, setExtraMinutes] = useState("");
  const [unlimited, setUnlimited] = useState(false);
  const [error, setError] = useState("");
  const disabled = busy || Boolean(pendingOption);
  const hasBudgetOption = data.options.some((option) => option.option_id === "D_add_budget");

  useEffect(() => {
    setNote("");
    setSelectedOption("");
    setExtraMinutes("");
    setUnlimited(false);
    setError("");
  }, [data.case_id]);

  const handleSelect = (optionId: string) => {
    if (disabled) return;
    setSelectedOption(optionId);
    setError("");
  };

  const snapshot = data.snapshot;
  const budget = data.budget;
  const revisionChoices = data.options.filter((option) => option.option_id === "B_revise_spec" || option.option_id === "C_scope_tradeoff");
  const revisionSelected = revisionChoices.some((option) => option.option_id === selectedOption);
  const budgetUnlimited = Boolean(budget?.unlimited);
  const authorizedTotal =
    budget?.authorized_minutes ?? budget?.original_budget_minutes ?? null;

  const handleAdopt = async (optionId: AdjudicationOption["option_id"]) => {
    if (disabled || selectedOption !== optionId) return;
    setError("");
    const minutes = Number(extraMinutes);
    if (optionId === "D_add_budget" && !unlimited && (!Number.isFinite(minutes) || minutes <= 0)) {
      setError("方案 D 需要填写大于 0 的授权分钟，或勾选不限时授权。");
      return;
    }
    if ((optionId === "B_revise_spec" || optionId === "C_scope_tradeoff") && !note.trim()) {
      setError("请在裁决备注中填写具体改法和改完后的验收标准。");
      return;
    }
    setPendingOption(optionId);
    try {
      const extra =
        optionId === "D_add_budget"
          ? {
              authorized_extra_minutes: unlimited ? null : minutes,
              unlimited,
            }
          : undefined;
      const rejection = await onDecide(
        data.case_id,
        optionId,
        note.trim(),
        directorName.trim() || "人类导演",
        extra
      );
      if (rejection) setError(rejection);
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

      {budget && (
        <div className="gov-chip-row" style={{ marginBottom: 6 }}>
          <span className="gov-chip">原预算 {formatMin(budget.original_budget_minutes)}</span>
          <span className="gov-chip">
            当前授权总额{" "}
            {budgetUnlimited
              ? "不限时"
              : authorizedTotal !== null && authorizedTotal !== undefined
              ? formatMin(authorizedTotal)
              : "—"}
          </span>
          <span className="gov-chip">实际已耗 {formatMin(budget.actual_minutes)}</span>
          <span className="gov-chip">
            剩余预计 {formatMin(budget.remaining_estimated_minutes)}
          </span>
          <span className="gov-chip">
            预计总耗 {formatMin(budget.projected_total_minutes)}
          </span>
          <span
            className={`gov-pill ${
              budget.unapproved && (budget.overrun_minutes ?? 0) > 0 ? "is-warn" : ""
            }`}
          >
            {budget.unapproved
              ? `未批准超期 ${formatMin(budget.overrun_minutes)}`
              : "无未批准超期"}
          </span>
          {budget.note && <span className="gov-note">{budget.note}</span>}
        </div>
      )}

      <div className="gov-form-grid" style={{ marginTop: 0, marginBottom: 8 }}>
        <label>
          {revisionChoices.length ? "裁决备注（受控改案必填）" : "裁决备注"}
          <input
            value={note}
            placeholder={revisionSelected ? "填写具体改法和改完后的验收标准" : "填写本次裁决的说明"}
            onChange={(e) => {
              setNote(e.target.value);
              setError("");
            }}
            disabled={disabled}
          />
        </label>
        <label>
          签收导演（director_name）
          <input
            value={directorName}
            placeholder="人类导演"
            onChange={(e) => setDirectorName(e.target.value)}
            disabled={disabled}
          />
        </label>
        {hasBudgetOption && <label>
          新增授权分钟（仅方案 D）
          <input
            type="number"
            min={0}
            step="any"
            value={extraMinutes}
            placeholder="例如 30"
            disabled={disabled || unlimited}
            onChange={(e) => {
              setExtraMinutes(e.target.value);
              handleSelect("D_add_budget");
            }}
          />
        </label>}
        {hasBudgetOption && <label className="gov-budget-checkbox">
          <input
            type="checkbox"
            checked={unlimited}
            disabled={disabled}
            onChange={(e) => {
              setUnlimited(e.target.checked);
              handleSelect("D_add_budget");
            }}
          />
          不限时授权（仅方案 D，勾选后无需填写分钟）
        </label>}
      </div>

      <div className="gov-note" style={{ marginBottom: 6 }}>
        请先点击方案卡片选中（金色高亮），再点击该卡片底部「采纳 X 方案」按钮提交裁决；提交后不可撤销。
      </div>
      <div
        role="radiogroup"
        aria-label="紧急裁决方案"
        style={{ display: "flex", flexDirection: "column", gap: 8 }}
      >
        {data.options.map((opt) => {
          const selected = selectedOption === opt.option_id;
          const newAuthUnlimited = Boolean(opt.new_unlimited);
          const newAuth =
            newAuthUnlimited
              ? "不限时"
              : opt.new_authorized_minutes !== null && opt.new_authorized_minutes !== undefined
              ? formatMin(opt.new_authorized_minutes)
              : "不新增授权";
          const projected =
            opt.projected_total_minutes && opt.projected_total_minutes > 0
              ? formatMin(opt.projected_total_minutes)
              : "—";
          return (
            <div
              key={opt.option_id}
              className={`gov-item is-selectable${selected ? " is-selected" : ""}`}
              role="radio"
              aria-checked={selected}
              tabIndex={disabled ? -1 : 0}
              onClick={() => handleSelect(opt.option_id)}
              onKeyDown={(e) => {
                if (e.target !== e.currentTarget) return;
                if (e.key === "Enter" || e.key === " ") {
                  e.preventDefault();
                  handleSelect(opt.option_id);
                }
              }}
            >
              <div className="gov-item-head">
                <strong>{opt.title}</strong>
                <span className="gov-pill is-warn">{opt.option_id}</span>
                {selected && <span className="gov-pill is-ok">已选中</span>}
                <span className="gov-chip">时间账单 {formatDeltaMinutes(opt.delta_minutes)}</span>
                <span className="gov-chip">预计总耗 {projected}</span>
                <span className="gov-chip">新增授权 {newAuth}</span>
                <span className={`gov-pill ${opt.requires_reacceptance ? "is-warn" : "is-ok"}`}>
                  {opt.requires_reacceptance ? "需重新验收" : "无需重新验收"}
                </span>
                <span className="gov-chip">标脏 {opt.dirty_node_ids.length}</span>
                <span className="gov-chip">复用 {opt.reusable_node_ids.length}</span>
                {opt.cut_node_ids.length > 0 && (
                  <span className="gov-chip">裁减 {opt.cut_node_ids.length}</span>
                )}
              </div>
              <div className="gov-note">{opt.description}</div>
              <div className="gov-note">取舍说明：{opt.tradeoff_note}</div>
              {opt.keeps && (
                <div className="gov-note">
                  <strong>保留：</strong>
                  {opt.keeps}
                </div>
              )}
              {opt.loses && (
                <div className="gov-note">
                  <strong>失去 / 放弃：</strong>
                  {opt.loses}
                </div>
              )}
              {opt.workaround_mode && (
                <div className="gov-note">
                  临时绕行模式：只保证当前阻塞点可用，后续仍可能需要返工。
                </div>
              )}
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
                  disabled={disabled || !selected}
                  onClick={(e) => {
                    e.stopPropagation();
                    void handleAdopt(opt.option_id);
                  }}
                  onKeyDown={(e) => e.stopPropagation()}
                >
                  {pendingOption === opt.option_id
                    ? "正在执行裁决…"
                    : `采纳 ${opt.option_id.split("_")[0]} 方案`}
                </button>
              </div>
              {selected && error && <div className="gov-alert" role="alert">{error}</div>}
            </div>
          );
        })}
      </div>
    </>
  );
}
