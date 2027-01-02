import { useEffect, useId, useState } from "react";
import { apiClient } from "../api/client";
import type {
  AdjudicationCase,
  AdjudicationOption,
  CandidateCheckResponse,
  EngineCatalogItem,
  SliceInspectMode,
  TaskCandidateResponse,
} from "../api/types";
import { useWorkspace } from "../state/WorkspaceContext";
import { useImpactConfirm } from "./ImpactConfirm";
import { formatAdjudicationError } from "./l2/l2Helpers";
import {
  autoQaLabel,
  candidateReviewLabel,
  verifyTaskCandidate,
} from "./l3/candidateGate";
import {
  ADJUDICATION_TRIGGER_LABELS,
  formatMinutes,
} from "../utils/labels";

function isEditingOutsideAttention(active: EventTarget | null): boolean {
  if (!(active instanceof HTMLElement) || active.closest("[data-attention-dialog]")) return false;
  const tag = active.tagName.toLowerCase();
  return (
    tag === "input" ||
    tag === "textarea" ||
    tag === "select" ||
    active.isContentEditable
  );
}

/**
 * Single global centered blocking modal for project attention items.
 * Strictly obeys anti-interrupt discipline: never steals focus while
 * Model/Engine panel is open or user is actively typing in an input/textarea.
 */
export function AttentionModal() {
  const {
    selectedProjectId,
    activeAttentionItem,
    dismissAttentionItem,
    modelCenterOpen,
    engineCenterOpen,
    setModelCenterOpen,
    l2State,
    l3State,
    setL2State,
    setL3State,
    refreshOverview,
    refreshL1,
    refreshL2,
    refreshL3,
    runAction,
    pushToast,
    isBusy,
  } = useWorkspace();

  const [typingPaused, setTypingPaused] = useState(false);
  const [engines, setEngines] = useState<EngineCatalogItem[]>([]);
  const [chosenEngine, setChosenEngine] = useState("html5_web");
  const [inspectMode, setInspectMode] = useState<SliceInspectMode>("dock_on_highlight");
  const [tweakText, setTweakText] = useState("");
  const [reviewNote, setReviewNote] = useState("");
  const [decisionNote, setDecisionNote] = useState("");
  const [releaseNote, setReleaseNote] = useState("");
  const [reworkGroups, setReworkGroups] = useState<string[]>([]);
  const [manualSvg, setManualSvg] = useState("");
  const [candidate, setCandidate] = useState<TaskCandidateResponse | null>(null);
  const [candidateError, setCandidateError] = useState("");
  const [candidateChecking, setCandidateChecking] = useState(false);
  const [candidateCheck, setCandidateCheck] = useState<CandidateCheckResponse | null>(null);
  const [reviewError, setReviewError] = useState("");
  const [extraMinutesText, setExtraMinutesText] = useState("");
  const [unlimited, setUnlimited] = useState(false);
  const [decisionError, setDecisionError] = useState("");
  const [selectedOption, setSelectedOption] = useState<AdjudicationOption["option_id"] | null>(null);
  const [submittingDecision, setSubmittingDecision] = useState(false);
  const optionGroupName = useId();
  const { confirmImpact, dialog: impactDialog } = useImpactConfirm(selectedProjectId);

  useEffect(() => {
    const onFocusIn = (event: FocusEvent) => setTypingPaused(isEditingOutsideAttention(event.target));
    const onFocusOut = (event: FocusEvent) => setTypingPaused(isEditingOutsideAttention(event.relatedTarget));
    setTypingPaused(isEditingOutsideAttention(document.activeElement));
    window.addEventListener("focusin", onFocusIn);
    window.addEventListener("focusout", onFocusOut);
    return () => {
      window.removeEventListener("focusin", onFocusIn);
      window.removeEventListener("focusout", onFocusOut);
    };
  }, []);

  useEffect(() => {
    if (!activeAttentionItem) return;
    if (activeAttentionItem.kind === "gate_engine") {
      apiClient
        .listEngines()
        .then((res) => {
          setEngines(res.engines);
          if (res.engines.length > 0) {
            setChosenEngine(
              l2State?.selected_engine || res.engines[0].manifest.plugin_id
            );
          }
        })
        .catch(() => {});
    }
    if (activeAttentionItem.kind === "l3_manual_review" && selectedProjectId) {
      const relPath =
        typeof activeAttentionItem.payload.rel_path === "string"
          ? activeAttentionItem.payload.rel_path
          : "";
      const reviewTaskId =
        typeof activeAttentionItem.payload.task_id === "string"
          ? activeAttentionItem.payload.task_id
          : "";
      let cancelled = false;
      setReviewError("");
      setCandidate(null);
      setCandidateError("");
      setCandidateCheck(null);
      setCandidateChecking(false);
      if (reviewTaskId) {
        apiClient
          .getTaskCandidate(selectedProjectId, reviewTaskId)
          .then((res) => {
            if (cancelled) return;
            setCandidate(res);
            setCandidateError("");
          })
          .catch((err) => {
            if (cancelled) return;
            setCandidateError(err instanceof Error ? err.message : String(err));
          });
      } else {
        setCandidateError("待复核项缺少 task_id，无法核对候选。");
      }
      if (relPath.endsWith(".svg")) {
        apiClient
          .getL3ArtifactContent(selectedProjectId, relPath)
          .then((res) => {
            if (!cancelled) setManualSvg(res.content);
          })
          .catch(() => {
            if (!cancelled) setManualSvg("");
          });
      } else {
        setManualSvg("");
      }
      return () => {
        cancelled = true;
      };
    }
  }, [activeAttentionItem, selectedProjectId, l2State?.selected_engine]);

  useEffect(() => {
    setDecisionNote("");
    setExtraMinutesText("");
    setUnlimited(false);
    setDecisionError("");
    setSelectedOption(null);
  }, [selectedProjectId, activeAttentionItem?.item_id]);

  if (
    !activeAttentionItem ||
    !selectedProjectId ||
    modelCenterOpen ||
    engineCenterOpen ||
    typingPaused
  ) {
    return null;
  }

  const item = activeAttentionItem;
  const payload = item.payload || {};
  const technicalBlock = item.kind === "l3_technical_block";
  const isDanger = item.kind === "model_failure" || item.kind === "l2_adjudication" || technicalBlock;
  const blockedGroup = technicalBlock && typeof payload.group_id === "string" ? payload.group_id : "";
  const failedChecks = Array.isArray(payload.failed_checks)
    ? payload.failed_checks.filter((check): check is string => typeof check === "string")
    : [];

  const afterAction = async () => {
    await Promise.all([
      refreshOverview(selectedProjectId),
      refreshL1(selectedProjectId),
      refreshL2(selectedProjectId),
      refreshL3(selectedProjectId),
    ]);
  };

  const adjCaseId = typeof payload.case_id === "string" ? payload.case_id : "";
  const adjCase: AdjudicationCase | undefined = l2State?.adjudication_cases.find(
    (c) => c.status === "open" && (!adjCaseId || c.case_id === adjCaseId)
  );
  const revisionTarget = adjCase && l2State?.nodes.find((node) => node.node_id === adjCase.target_group_id);
  const revisionChoices = adjCase?.options.filter((option) => option.option_id === "B_revise_spec" || option.option_id === "C_scope_tradeoff") ?? [];
  const revisionSelected = revisionChoices.some((option) => option.option_id === selectedOption);

  const selectDecision = (optionId: AdjudicationOption["option_id"]) => {
    if (submittingDecision) return;
    setSelectedOption(optionId);
    setDecisionError("");
  };

  const submitDecision = async (optionId: AdjudicationOption["option_id"]) => {
    if (!adjCase || submittingDecision || selectedOption !== optionId) return;
    setDecisionError("");
    const minutes = Number(extraMinutesText);
    const note = decisionNote.trim();
    const addBudget = optionId === "D_add_budget";
    if (addBudget && !unlimited && (!Number.isFinite(minutes) || minutes <= 0)) {
      setDecisionError("方案 D 需要填写大于 0 的授权分钟，或勾选不限时授权。");
      return;
    }
    if ((optionId === "B_revise_spec" || optionId === "C_scope_tradeoff") && !note) {
      setDecisionError("请在裁决批注中填写具体改法和改完后的验收标准。");
      return;
    }
    setSubmittingDecision(true);
    try {
      if (optionId === "B_revise_spec" || optionId === "C_scope_tradeoff") {
        const previewGroup = optionId === "B_revise_spec" && revisionTarget?.req_ids.length ? revisionTarget.node_id : undefined;
        const ok = await confirmImpact(
          { action: "revision", group_id: previewGroup },
          `${optionId === "C_scope_tradeoff" ? "受控改案并裁剪支线（方案 C）" : "受控改案（方案 B）"} · ${adjCase.case_id}`
        );
        if (!ok) return;
      }
      const next = await runAction(
        async () => {
          try {
            return await apiClient.decideL2Adjudication(selectedProjectId, adjCase.case_id, {
              option_id: optionId,
              decision_note: note,
              ...(addBudget ? { authorized_extra_minutes: unlimited ? null : minutes, unlimited } : {}),
            });
          } catch (error) {
            const message = formatAdjudicationError(error);
            if (!message) throw error;
            setDecisionError(message);
            return null;
          }
        },
        "裁决执行失败"
      );
      if (next) {
        setL2State(next);
        await afterAction();
      }
    } finally {
      setSubmittingDecision(false);
    }
  };

  const sliceGroupId = typeof payload.group_id === "string" ? payload.group_id : "";
  const taskId = typeof payload.task_id === "string" ? payload.task_id : "";
  const relPath = typeof payload.rel_path === "string" ? payload.rel_path : "";
  const modelSlot = typeof payload.slot === "string" ? payload.slot : undefined;
  const snapshotFields =
    l3State && typeof l3State.artifact_version === "number"
      ? {
          snapshot_version: l3State.artifact_version,
          snapshot_fingerprint: l3State.workspace_fingerprint ?? "",
        }
      : l3State?.workspace_fingerprint
      ? { snapshot_fingerprint: l3State.workspace_fingerprint }
      : {};
  const releaseFields = {
    ...(l3State && typeof l3State.artifact_version === "number"
      ? { artifact_version: l3State.artifact_version }
      : {}),
    ...(l3State?.workspace_fingerprint
      ? { workspace_fingerprint: l3State.workspace_fingerprint }
      : {}),
    ...(l3State?.final_report?.evidence_digest
      ? { evidence_digest: l3State.final_report.evidence_digest }
      : {}),
    ...(l3State?.spec_version ? { spec_version: l3State.spec_version } : {}),
  };
  const reviewTaskRecord = taskId ? l3State?.tasks[taskId] : undefined;

  return (
    <>
    <div className="studio-attn-backdrop" data-attention-dialog>
      <div
        className={`studio-attn-card${isDanger ? " is-danger" : ""}`}
        role="dialog"
        aria-modal="true"
        aria-label={item.title}
      >
        <div className="studio-attn-head">
          <div className="studio-attn-title">
            <span className="chip gold">{technicalBlock ? "技术阻塞" : "关键决策截断"}</span>
            <span className="chip">{item.layer.toUpperCase()}</span>
            <span>{item.title}</span>
          </div>
          <button
            type="button"
            className="studio-btn btn-xs"
            onClick={() => dismissAttentionItem(item.item_id)}
          >
            稍后处理
          </button>
        </div>

        <div className="studio-attn-body">
          <div className="studio-attn-item">
            <div style={{ color: "var(--text-sub)", lineHeight: 1.65 }}>{item.summary}</div>
          </div>

          {technicalBlock && (
            <div className="studio-attn-item">
              <div className="studio-attn-checklist">
                {(failedChecks.length ? failedChecks : [String(payload.error_summary ?? "")])
                  .filter(Boolean)
                  .map((check, index) => <div key={index} className="panel-sub">{check}</div>)}
              </div>
              {payload.retry_available !== true && (
                <p className="panel-sub">请先恢复排程或处理当前门禁，再重试此切片。</p>
              )}
              <div className="studio-attn-actions">
                <button
                  type="button"
                  className="studio-btn primary"
                  disabled={isBusy || !blockedGroup || payload.retry_available !== true}
                  onClick={async () => {
                    const next = await runAction(
                      async () => {
                        const current = await refreshOverview(selectedProjectId);
                        const pending = current?.attention_items.find((entry) => entry.item_id === item.item_id);
                        if (!current || pending?.payload.retry_available !== true) return null;
                        return apiClient.rerunL3Group(selectedProjectId, blockedGroup, {
                          expected_revision: current.l3_revision,
                        });
                      },
                      "重试切片失败",
                    );
                    if (next) setL3State(next);
                    await afterAction();
                  }}
                >
                  重试此切片
                </button>
              </div>
            </div>
          )}

          {/* 1. gate_engine */}
          {item.kind === "gate_engine" && (
            <div className="studio-attn-item">
              <div className="studio-attn-checklist">
                <strong>门禁 1 · 请选择目标游戏引擎载体</strong>
                {engines.length === 0 ? (
                  <div className="panel-sub">正在读取引擎列表…</div>
                ) : (
                  engines.map(({ manifest, detection }) => (
                    <label key={manifest.plugin_id} className="studio-attn-check-row">
                      <input
                        type="radio"
                        name="attn-engine"
                        checked={chosenEngine === manifest.plugin_id}
                        onChange={() => setChosenEngine(manifest.plugin_id)}
                        style={{ marginTop: 3 }}
                      />
                      <span>
                        <strong>{manifest.display_name}</strong>{" "}
                        <span className="panel-sub" style={{ display: "inline", margin: 0 }}>
                          {manifest.platform} · {manifest.language} · {manifest.renderer}
                        </span>{" "}
                        <span className={`chip ${detection.ready ? "ok" : ""}`}>
                          {detection.ready ? "环境就绪" : "有提示"}
                        </span>
                        {!detection.ready && detection.issues.length > 0 && (
                          <span style={{ display: "block", color: "var(--text-muted)", fontSize: 12, marginTop: 3 }}>
                            {detection.issues.join("；")}
                          </span>
                        )}
                      </span>
                    </label>
                  ))
                )}
              </div>
              <div className="studio-attn-actions" style={{ justifyContent: "flex-end" }}>
                <button
                  type="button"
                  className="studio-btn primary"
                  disabled={!chosenEngine}
                  onClick={async () => {
                    const next = await runAction(
                      () => apiClient.selectL2Engine(selectedProjectId, { engine_id: chosenEngine }),
                      "选定引擎失败"
                    );
                    if (next) {
                      setL2State(next);
                      pushToast(`已选定引擎：${chosenEngine}，正在自动生成垂直切片排期…`, "ok");
                      const planned = await runAction(
                        () => apiClient.generateL2Plan(selectedProjectId),
                        "生成垂直切片排期失败"
                      );
                      if (planned) setL2State(planned);
                      await afterAction();
                    }
                  }}
                >
                  确认引擎并通过门禁 1
                </button>
              </div>
            </div>
          )}

          {/* 2. gate_plan */}
          {item.kind === "gate_plan" && (
            <div className="studio-attn-item">
              {l2State?.schedule && (
                <div className="studio-attn-checklist">
                  <div className="studio-attn-check-row">
                    预计总耗时 <strong>{formatMinutes(l2State.schedule.estimated_total_minutes)}</strong>
                    {" · "}时间预算 <strong>{formatMinutes(l2State.schedule.time_budget_minutes)}</strong>
                    {" · "}余量 <strong>{formatMinutes(l2State.schedule.budget_margin_minutes)}</strong>
                  </div>
                  <div className="studio-attn-check-row">
                    共 {l2State.acceptance_scenarios.length} 条验收场景 · {l2State.nodes.length} 个垂直切片任务节点
                  </div>
                  {l2State.schedule.over_budget && (
                    <div className="warn-banner" style={{ marginTop: 4 }}>
                      ⚠ 当前排期仍超出时间预算，请确认预计耗时后决定是否放行。
                    </div>
                  )}
                </div>
              )}
              <div className="studio-form-field">
                <span>默认亮点切片检验模式</span>
                <div className="studio-attn-actions">
                  <button
                    type="button"
                    className={`studio-btn btn-xs${inspectMode === "dock_on_highlight" ? " gold-outline" : ""}`}
                    onClick={() => setInspectMode("dock_on_highlight")}
                  >
                    亮点切片停靠（推荐）
                  </button>
                  <button
                    type="button"
                    className={`studio-btn btn-xs${inspectMode === "direct_passthrough" ? " gold-outline" : ""}`}
                    onClick={() => setInspectMode("direct_passthrough")}
                  >
                    免检直通
                  </button>
                </div>
              </div>
              <div className="studio-attn-actions" style={{ justifyContent: "flex-end" }}>
                <button
                  type="button"
                  className="studio-btn primary"
                  onClick={async () => {
                    const next = await runAction(
                      () => apiClient.approveL2Plan(selectedProjectId, { approved: true, slice_inspect_mode: inspectMode }),
                      "批准排期失败"
                    );
                    if (next) {
                      setL2State(next);
                      await afterAction();
                    }
                  }}
                >
                  批准排期与考卷并放行（门禁 2）
                </button>
              </div>
            </div>
          )}

          {/* 3. highlight_slice_inspect */}
          {item.kind === "highlight_slice_inspect" && (
            <div className="studio-attn-item">
              <div className="warn-banner">
                大粒度亮点切片 <strong>{sliceGroupId}</strong> 已完成原子合流。
                {typeof payload.player_check_hint === "string" && payload.player_check_hint
                  ? ` 检验要点：${payload.player_check_hint}`
                  : ""}
              </div>
              <div className="studio-form-field">
                <span>如需局部限域微调（可选，自动经 Scope Guard 校验）</span>
                <textarea
                  className="studio-attn-input"
                  rows={3}
                  placeholder="例如：主角配色再温暖一点，打击反馈更明显一些……"
                  value={tweakText}
                  onChange={(e) => setTweakText(e.target.value)}
                />
              </div>
              <div className="studio-attn-actions" style={{ justifyContent: "flex-end" }}>
                <button
                  type="button"
                  className="studio-btn"
                  onClick={async () => {
                    const next = await runAction(
                      () =>
                        apiClient.inspectL2Slice(selectedProjectId, sliceGroupId, {
                          action: "skip",
                          ...snapshotFields,
                        }),
                      "跳过切片检验失败"
                    );
                    if (next) {
                      setL2State(next);
                      await afterAction();
                    }
                  }}
                >
                  跳过本点
                </button>
                <button
                  type="button"
                  className="studio-btn"
                  onClick={async () => {
                    const next = await runAction(
                      () =>
                        apiClient.inspectL2Slice(selectedProjectId, sliceGroupId, {
                          action: "switch_direct",
                          ...snapshotFields,
                        }),
                      "切换免检直通失败"
                    );
                    if (next) {
                      setL2State(next);
                      await afterAction();
                    }
                  }}
                >
                  切免检直通
                </button>
                <button
                  type="button"
                  className="studio-btn danger-outline"
                  onClick={async () => {
                    const ok = await confirmImpact(
                      { action: "manual_reject", group_id: sliceGroupId },
                      `切片退回重做 · ${sliceGroupId}`
                    );
                    if (!ok) return;
                    const next = await runAction(
                      () =>
                        apiClient.inspectL2Slice(selectedProjectId, sliceGroupId, {
                          action: "reject",
                          ...snapshotFields,
                        }),
                      "切片退回重做失败"
                    );
                    if (next) {
                      setL2State(next);
                      await afterAction();
                    }
                  }}
                >
                  退回重做
                </button>
                <button
                  type="button"
                  className="studio-btn gold-outline"
                  disabled={!tweakText.trim()}
                  onClick={async () => {
                    const ok = await confirmImpact(
                      { action: "micro_tweak", group_id: sliceGroupId },
                      `提交限域微调 · ${sliceGroupId}`
                    );
                    if (!ok) return;
                    const next = await runAction(
                      () =>
                        apiClient.inspectL2Slice(selectedProjectId, sliceGroupId, {
                          action: "micro_tweak",
                          tweak_request: tweakText.trim(),
                          ...snapshotFields,
                        }),
                      "提交切片微调失败"
                    );
                    if (next) {
                      setL2State(next);
                      setTweakText("");
                      await afterAction();
                    }
                  }}
                >
                  提限域微调
                </button>
                <button
                  type="button"
                  className="studio-btn primary"
                  onClick={async () => {
                    const next = await runAction(
                      () =>
                        apiClient.inspectL2Slice(selectedProjectId, sliceGroupId, {
                          action: "approve",
                          ...snapshotFields,
                        }),
                      "通过切片检验失败"
                    );
                    if (next) {
                      setL2State(next);
                      await afterAction();
                    }
                  }}
                >
                  通过检验
                </button>
              </div>
            </div>
          )}

          {/* 4. l2_adjudication */}
          {item.kind === "l2_adjudication" && adjCase && (
            <div className="studio-attn-item">
              <div className="warn-banner">
                <strong>触发来源：{ADJUDICATION_TRIGGER_LABELS[adjCase.trigger]}</strong>
                {" · "}已完成 {adjCase.snapshot.completed_slices}/{adjCase.snapshot.total_slices} 切片
                {" · "}已耗时 {formatMinutes(adjCase.snapshot.elapsed_minutes)}
                {" · "}剩余关键路径 {formatMinutes(adjCase.snapshot.remaining_critical_minutes)}
                {" · "}余量 {formatMinutes(adjCase.snapshot.budget_margin_minutes)}
              </div>
              {adjCase.problem_statement && (
                <div className="panel-sub" style={{ margin: 0 }}>{adjCase.problem_statement}</div>
              )}
              {adjCase.snapshot.error_summary && (
                <div className="panel-sub" style={{ margin: 0 }}>摘要：{adjCase.snapshot.error_summary}</div>
              )}
              <label className="studio-form-field">
                <span>{revisionChoices.length ? "裁决批注（受控改案必填）" : "裁决批注"}</span>
                <input
                  className="studio-attn-input"
                  placeholder={revisionSelected ? "填写具体改法和改完后的验收标准" : "填写本次裁决的说明"}
                  value={decisionNote}
                  disabled={submittingDecision}
                  onChange={(e) => {
                    setDecisionNote(e.target.value);
                    setDecisionError("");
                  }}
                />
              </label>
              {revisionSelected && !!revisionTarget?.req_ids.length && (
                <div className="panel-sub">可修订「{revisionTarget.title}」的需求（{revisionTarget.req_ids.join("、")}）。</div>
              )}
              {adjCase.budget && (
                <div className="gov-chip-row" style={{ marginBottom: 6 }}>
                  <span className="gov-chip">
                    原预算 {formatMinutes(adjCase.budget.original_budget_minutes)}
                  </span>
                  <span className="gov-chip">
                    当前授权总额{" "}
                    {adjCase.budget.unlimited
                      ? "不限时"
                      : adjCase.budget.authorized_minutes !== null &&
                        adjCase.budget.authorized_minutes !== undefined
                      ? formatMinutes(adjCase.budget.authorized_minutes)
                      : "—"}
                  </span>
                  <span className="gov-chip">
                    实际已耗 {formatMinutes(adjCase.budget.actual_minutes)}
                  </span>
                  <span className="gov-chip">
                    剩余预计 {formatMinutes(adjCase.budget.remaining_estimated_minutes)}
                  </span>
                  <span className="gov-chip">
                    预计总耗 {formatMinutes(adjCase.budget.projected_total_minutes)}
                  </span>
                  <span
                    className={`gov-pill ${
                      adjCase.budget.unapproved && (adjCase.budget.overrun_minutes ?? 0) > 0
                        ? "is-warn"
                        : ""
                    }`}
                  >
                    {adjCase.budget.unapproved
                      ? `未批准超期 ${formatMinutes(adjCase.budget.overrun_minutes)}`
                      : "无未批准超期"}
                  </span>
                </div>
              )}
              <div className="studio-attn-options" role="radiogroup" aria-label="紧急裁决方案">
                {adjCase.options.map((opt) => {
                  const selected = selectedOption === opt.option_id;
                  const newAuth = opt.new_unlimited
                    ? "不限时"
                    : opt.new_authorized_minutes !== null &&
                      opt.new_authorized_minutes !== undefined
                    ? formatMinutes(opt.new_authorized_minutes)
                    : "不新增授权";
                  return (
                    <div
                      key={opt.option_id}
                      className={`studio-attn-item studio-attn-option${selected ? " is-selected" : ""}`}
                      onClick={() => selectDecision(opt.option_id)}
                    >
                      <div style={{ display: "flex", justifyContent: "space-between", gap: 8, alignItems: "center" }}>
                        <label className="studio-attn-option-label">
                          <input
                            type="radio"
                            name={optionGroupName}
                            checked={selected}
                            disabled={submittingDecision}
                            onChange={() => selectDecision(opt.option_id)}
                          />
                          <strong>{opt.title}</strong>
                        </label>
                        <span className={`chip ${opt.delta_minutes <= 0 ? "ok" : "gold"}`}>
                          {opt.delta_minutes >= 0 ? "+" : ""}
                          {opt.delta_minutes.toFixed(1)}m
                        </span>
                      </div>
                      <div style={{ color: "var(--text-sub)", fontSize: 12.5, lineHeight: 1.6 }}>{opt.description}</div>
                      <div className="panel-sub" style={{ margin: 0 }}>
                        可复用 {opt.reusable_node_ids.length} 组 · 标脏 {opt.dirty_node_ids.length} 组 · 裁减 {opt.cut_node_ids.length} 组
                      </div>
                      <div className="panel-sub" style={{ margin: 0 }}>
                        预计总耗 {formatMinutes(opt.projected_total_minutes)} · 新增授权 {newAuth}
                        {typeof opt.requires_reacceptance === "boolean"
                          ? ` · ${opt.requires_reacceptance ? "需重新验收" : "无需重新验收"}`
                          : ""}
                      </div>
                      {opt.keeps && (
                        <div className="panel-sub" style={{ margin: 0 }}>保留：{opt.keeps}</div>
                      )}
                      {opt.loses && (
                        <div className="panel-sub" style={{ margin: 0 }}>失去 / 放弃：{opt.loses}</div>
                      )}
                      {opt.workaround_mode && (
                        <div className="panel-sub" style={{ margin: 0 }}>
                          临时绕行模式：只保证当前阻塞点可用，后续仍可能需要返工。
                        </div>
                      )}
                      <div className="panel-sub" style={{ margin: 0 }}>{opt.tradeoff_note}</div>
                      {opt.option_id === "D_add_budget" && (
                        <div className="studio-form-field" style={{ marginTop: 4 }}>
                          <label className="studio-form-field">
                            <span>新增授权分钟</span>
                            <input
                              className="studio-attn-input"
                              type="number"
                              min={0}
                              step="any"
                              value={extraMinutesText}
                              disabled={submittingDecision || unlimited}
                              onChange={(e) => {
                                setExtraMinutesText(e.target.value);
                                selectDecision(opt.option_id);
                              }}
                            />
                          </label>
                          <label className="studio-attn-option-label">
                            <input
                              type="checkbox"
                              checked={unlimited}
                              disabled={submittingDecision}
                              onChange={(e) => {
                                setUnlimited(e.target.checked);
                                selectDecision(opt.option_id);
                              }}
                            />
                            不限时授权（勾选后无需填写分钟）
                          </label>
                        </div>
                      )}
                      <button
                        type="button"
                        className="studio-btn primary btn-xs"
                        disabled={!selected || submittingDecision}
                        onClick={(event) => {
                          event.stopPropagation();
                          void submitDecision(opt.option_id);
                        }}
                      >
                        {submittingDecision && selected ? "正在执行裁决…" : `采纳 ${opt.option_id.split("_")[0]} 方案`}
                      </button>
                      {selected && decisionError && (
                        <div className="err-banner" role="alert">{decisionError}</div>
                      )}
                    </div>
                  );
                })}
              </div>
            </div>
          )}

          {/* 5. model_failure */}
          {item.kind === "model_failure" && (
            <div className="studio-attn-item">
              <div className="err-banner">
                模型调用失败且备用模型暂不可用。可配置备用模型或重新探活，测通后回到对应阶段重试任务。
              </div>
              <div className="studio-attn-actions" style={{ justifyContent: "flex-end" }}>
                <button type="button" className="studio-btn" onClick={() => setModelCenterOpen(true)}>
                  打开模型中心
                </button>
                <button
                  type="button"
                  className="studio-btn primary"
                  onClick={async () => {
                    const res = await runAction(
                      () => apiClient.retryModelAttention(selectedProjectId, item.item_id, { slot: modelSlot }),
                      "探活切模失败"
                    );
                    if (res) {
                      await afterAction();
                      pushToast(
                        res.probe_ok ? `槽位 ${res.switched_slot} 模型可用。请返回对应阶段重试任务。` : res.message,
                        res.probe_ok ? "ok" : "warn"
                      );
                    }
                  }}
                >
                  探活并切换模型
                </button>
              </div>
            </div>
          )}

          {/* 6. l3_manual_review */}
          {item.kind === "l3_manual_review" && (
            <div className="studio-attn-item">
              <div className="panel-sub" style={{ margin: 0, fontFamily: "var(--font-mono)" }}>
                任务：{taskId} · 文件：{relPath || "—"}
              </div>
              {candidateError ? (
                <div className="err-banner">
                  读取任务候选失败：{candidateError}。候选缺失或损坏时禁止批准/退回，请刷新后重新核对。
                </div>
              ) : !candidate ? (
                <div className="panel-sub" style={{ margin: 0 }}>
                  正在核对后端任务候选快照……
                </div>
              ) : (
                <div className="studio-attn-checklist">
                  <div className="studio-attn-check-row">
                    <span>
                      候选快照：<code>{candidate.candidate_id || "缺失"}</code> · 版本{" "}
                      <strong>v{candidate.candidate_version ?? "—"}</strong> · 指纹{" "}
                      <code>
                        {candidate.candidate_fingerprint
                          ? `${candidate.candidate_fingerprint.slice(0, 16)}…`
                          : "缺失"}
                      </code>
                    </span>
                  </div>
                  <div className="studio-attn-check-row">
                    <span className="gov-pill is-warn">
                      {candidateReviewLabel(candidate.review_status)}
                    </span>
                    <span
                      className={`chip ${
                        candidate.auto_qa_passed === true
                          ? "ok"
                          : candidate.auto_qa_passed === false
                          ? "gold"
                          : ""
                      }`}
                    >
                      {autoQaLabel(candidate.auto_qa_passed)}
                    </span>
                    {candidate.mock && <span className="chip gold">Mock 模拟候选</span>}
                    <button
                      type="button"
                      className="studio-btn btn-xs"
                      disabled={candidateChecking}
                      onClick={async () => {
                        setCandidateChecking(true);
                        setCandidateCheck(null);
                        try {
                          const res = await apiClient.checkTaskCandidate(
                            selectedProjectId,
                            taskId,
                            {}
                          );
                          setCandidateCheck(res);
                        } catch (err) {
                          setCandidateCheck({
                            project_id: selectedProjectId,
                            task_id: taskId,
                            candidate_id: "",
                            candidate_version: 0,
                            candidate_fingerprint: "",
                            passed: false,
                            issues: [err instanceof Error ? err.message : String(err)],
                            preview_index_html: "",
                            mock: false,
                          });
                        } finally {
                          setCandidateChecking(false);
                        }
                      }}
                    >
                      {candidateChecking ? "校验中…" : "重新校验候选预览"}
                    </button>
                  </div>
                  {candidateCheck && (
                    <div className="studio-attn-check-row">
                      <span>
                        {candidateCheck.passed ? "候选复核通过（自动检查）" : "候选复核未通过"}
                        ：
                        {candidateCheck.issues.length > 0
                          ? `问题 ${candidateCheck.issues.join("；")}`
                          : "无问题"}
                        {candidateCheck.mock ? " · 离线模拟" : ""}
                      </span>
                    </div>
                  )}
                </div>
              )}
              {reviewError && <div className="err-banner">{reviewError}</div>}
              {manualSvg && (
                <div
                  className="studio-svg-preview"
                  dangerouslySetInnerHTML={{ __html: manualSvg }}
                />
              )}
              {relPath.endsWith(".wav") && (
                <audio
                  controls
                  preload="metadata"
                  src={apiClient.getPreviewAssetUrl(selectedProjectId, relPath)}
                  style={{ width: "100%" }}
                />
              )}
              <div className="studio-form-field">
                <span>审阅意见</span>
                <input
                  className="studio-attn-input"
                  placeholder="批准或退回原因……"
                  value={reviewNote}
                  onChange={(e) => setReviewNote(e.target.value)}
                />
              </div>
              <div className="studio-attn-actions" style={{ justifyContent: "flex-end" }}>
                <button
                  type="button"
                  className="studio-btn danger-outline"
                  onClick={async () => {
                    setReviewError("");
                    const gate = await verifyTaskCandidate(selectedProjectId, taskId, {
                      version: reviewTaskRecord?.candidate_version,
                      fingerprint: reviewTaskRecord?.candidate_fingerprint,
                    });
                    if (!gate.ok || !gate.candidate) {
                      setReviewError(gate.message ?? "候选校验失败，禁止退回。");
                      return;
                    }
                    const ok = await confirmImpact(
                      { action: "manual_reject", task_id: taskId },
                      `退回任务重做 · ${taskId}`
                    );
                    if (!ok) return;
                    const next = await runAction(
                      () =>
                        apiClient.reviewL3Task(selectedProjectId, taskId, {
                          approved: false,
                          note: reviewNote.trim(),
                          candidate_version: gate.candidate!.candidate_version,
                          candidate_fingerprint: gate.candidate!.candidate_fingerprint,
                        }),
                      "退回重做失败"
                    );
                    if (next) {
                      setL3State(next);
                      setReviewNote("");
                      await afterAction();
                    }
                  }}
                >
                  退回重做
                </button>
                <button
                  type="button"
                  className="studio-btn primary"
                  onClick={async () => {
                    setReviewError("");
                    const gate = await verifyTaskCandidate(selectedProjectId, taskId, {
                      version: reviewTaskRecord?.candidate_version,
                      fingerprint: reviewTaskRecord?.candidate_fingerprint,
                    });
                    if (!gate.ok || !gate.candidate) {
                      setReviewError(gate.message ?? "候选校验失败，禁止批准。");
                      return;
                    }
                    const next = await runAction(
                      () =>
                        apiClient.reviewL3Task(selectedProjectId, taskId, {
                          approved: true,
                          note: reviewNote.trim(),
                          candidate_version: gate.candidate!.candidate_version,
                          candidate_fingerprint: gate.candidate!.candidate_fingerprint,
                        }),
                      "批准通过失败"
                    );
                    if (next) {
                      setL3State(next);
                      setReviewNote("");
                      await afterAction();
                    }
                  }}
                >
                  批准通过
                </button>
              </div>
            </div>
          )}

          {/* 7. gate_release */}
          {item.kind === "gate_release" && (
            <div className="studio-attn-item">
              <div className="studio-attn-checklist">
                <div className="studio-attn-check-row">
                  当前终验真相：
                  <strong>
                    {l3State?.final_report?.verdict_truth === "real"
                      ? "真实引擎实测通过"
                      : l3State?.final_report?.verdict_truth === "mock"
                      ? "离线演示模拟"
                      : "待核验"}
                  </strong>
                  。请试玩确认后决定正式封版或打回指定模块返工。
                </div>
              </div>

              {l2State && l2State.nodes.length > 0 && (
                <div className="studio-form-field">
                  <span>如需打回返工，请勾选目标模块</span>
                  <div className="studio-attn-checklist">
                    {l2State.nodes.map((node) => {
                      const checked = reworkGroups.includes(node.node_id);
                      return (
                        <label key={node.node_id} className="studio-attn-check-row">
                          <input
                            type="checkbox"
                            checked={checked}
                            onChange={() =>
                              setReworkGroups((prev) =>
                                checked ? prev.filter((id) => id !== node.node_id) : [...prev, node.node_id]
                              )
                            }
                            style={{ marginTop: 3 }}
                          />
                          <span>
                            <strong>{node.title}</strong>{" "}
                            <span className="panel-sub" style={{ display: "inline", margin: 0 }}>
                              {node.node_id} · Wave {node.wave_index}
                            </span>
                          </span>
                        </label>
                      );
                    })}
                  </div>
                </div>
              )}

              <div className="studio-form-field">
                <span>封版 / 返工备注</span>
                <input
                  className="studio-attn-input"
                  value={releaseNote}
                  onChange={(e) => setReleaseNote(e.target.value)}
                  placeholder="可选说明……"
                />
              </div>

              <div className="studio-attn-actions" style={{ justifyContent: "flex-end" }}>
                <button
                  type="button"
                  className="studio-btn danger-outline"
                  disabled={reworkGroups.length === 0}
                  onClick={async () => {
                    const ok = await confirmImpact(
                      { action: "gate_reject", rework_group_ids: reworkGroups },
                      `打回指定模块返工 · ${reworkGroups.join("、")}`
                    );
                    if (!ok) return;
                    const next = await runAction(
                      () =>
                        apiClient.decideL3Release(selectedProjectId, {
                          approved: false,
                          rework_group_ids: reworkGroups,
                          note: releaseNote.trim(),
                          ...releaseFields,
                        }),
                      "打回返工失败"
                    );
                    if (next) {
                      setL3State(next);
                      setReworkGroups([]);
                      setReleaseNote("");
                      await afterAction();
                    }
                  }}
                >
                  打回指定模块返工
                </button>
                <button
                  type="button"
                  className="studio-btn primary"
                  onClick={async () => {
                    const next = await runAction(
                      () =>
                        apiClient.decideL3Release(selectedProjectId, {
                          approved: true,
                          note: releaseNote.trim(),
                          ...releaseFields,
                        }),
                      "正式封版失败"
                    );
                    if (next) {
                      setL3State(next);
                      setReleaseNote("");
                      await afterAction();
                    }
                  }}
                >
                  试玩确认 · 正式封版（门禁 4）
                </button>
              </div>
            </div>
          )}
        </div>

        <div className="studio-attn-foot">
          <span className="panel-sub" style={{ margin: 0 }}>
            新项目待处理项出现时会再次弹出；也可在顶栏实时条随时唤回。
          </span>
          <div className="studio-attn-actions">
            <button
              type="button"
              className="studio-btn btn-xs"
              onClick={() => dismissAttentionItem(item.item_id)}
            >
              稍后处理
            </button>
          </div>
        </div>
      </div>
    </div>
      {impactDialog}
    </>
  );
}
