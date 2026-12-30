import { useEffect, useState } from "react";
import { apiClient } from "../api/client";
import type {
  AdjudicationCase,
  EngineCatalogItem,
  SliceInspectMode,
} from "../api/types";
import { useWorkspace } from "../state/WorkspaceContext";
import {
  ADJUDICATION_TRIGGER_LABELS,
  formatMinutes,
} from "../utils/labels";

function isUserTyping(): boolean {
  const active = document.activeElement;
  if (!active) return false;
  const tag = active.tagName.toLowerCase();
  return (
    tag === "input" ||
    tag === "textarea" ||
    tag === "select" ||
    (active as HTMLElement).isContentEditable
  );
}

/**
 * Single global centered blocking modal handling all 7 attention kinds.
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

  useEffect(() => {
    const check = () => setTypingPaused(isUserTyping());
    window.addEventListener("focusin", check);
    window.addEventListener("focusout", check);
    return () => {
      window.removeEventListener("focusin", check);
      window.removeEventListener("focusout", check);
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
      if (relPath.endsWith(".svg")) {
        apiClient
          .getL3ArtifactContent(selectedProjectId, relPath)
          .then((res) => setManualSvg(res.content))
          .catch(() => setManualSvg(""));
      } else {
        setManualSvg("");
      }
    }
  }, [activeAttentionItem, selectedProjectId, l2State?.selected_engine]);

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
  const isDanger = item.kind === "model_failure" || item.kind === "l2_adjudication";

  const afterAction = async () => {
    await Promise.all([
      refreshOverview(selectedProjectId),
      refreshL1(selectedProjectId),
      refreshL2(selectedProjectId),
      refreshL3(selectedProjectId),
    ]);
  };

  const adjCaseId = typeof payload.case_id === "string" ? payload.case_id : "";
  const adjCase: AdjudicationCase | undefined =
    l2State?.adjudication_cases.find((c) => c.case_id === adjCaseId) ??
    l2State?.adjudication_cases.find((c) => c.status === "open");

  const sliceGroupId = typeof payload.group_id === "string" ? payload.group_id : "";
  const taskId = typeof payload.task_id === "string" ? payload.task_id : "";
  const relPath = typeof payload.rel_path === "string" ? payload.rel_path : "";
  const modelSlot = typeof payload.slot === "string" ? payload.slot : undefined;

  return (
    <div className="studio-attn-backdrop">
      <div
        className={`studio-attn-card${isDanger ? " is-danger" : ""}`}
        role="dialog"
        aria-modal="true"
        aria-label={item.title}
      >
        <div className="studio-attn-head">
          <div className="studio-attn-title">
            <span className="chip gold">关键决策截断</span>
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
                      ⚠ 当前排期已超出时间预算，系统将交紧急裁决室生成带时间账单方案。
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
                      () => apiClient.inspectL2Slice(selectedProjectId, sliceGroupId, { action: "skip" }),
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
                      () => apiClient.inspectL2Slice(selectedProjectId, sliceGroupId, { action: "switch_direct" }),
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
                  className="studio-btn gold-outline"
                  disabled={!tweakText.trim()}
                  onClick={async () => {
                    const next = await runAction(
                      () =>
                        apiClient.inspectL2Slice(selectedProjectId, sliceGroupId, {
                          action: "micro_tweak",
                          tweak_request: tweakText.trim(),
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
                      () => apiClient.inspectL2Slice(selectedProjectId, sliceGroupId, { action: "approve" }),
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
              <div className="studio-form-field">
                <span>裁决批注（可选）</span>
                <input
                  className="studio-attn-input"
                  placeholder="补充你的拍板说明……"
                  value={decisionNote}
                  onChange={(e) => setDecisionNote(e.target.value)}
                />
              </div>
              <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(220px, 1fr))", gap: 10 }}>
                {adjCase.options.map((opt) => (
                  <div key={opt.option_id} className="studio-attn-item" style={{ margin: 0 }}>
                    <div style={{ display: "flex", justifyContent: "space-between", gap: 8, alignItems: "center" }}>
                      <strong>{opt.title}</strong>
                      <span className={`chip ${opt.delta_minutes <= 0 ? "ok" : "gold"}`}>
                        {opt.delta_minutes >= 0 ? "+" : ""}
                        {opt.delta_minutes.toFixed(1)}m
                      </span>
                    </div>
                    <div style={{ color: "var(--text-sub)", fontSize: 12.5, lineHeight: 1.6 }}>{opt.description}</div>
                    <div className="panel-sub" style={{ margin: 0 }}>
                      可复用 {opt.reusable_node_ids.length} 组 · 标脏 {opt.dirty_node_ids.length} 组 · 裁减 {opt.cut_node_ids.length} 组
                    </div>
                    <div className="panel-sub" style={{ margin: 0 }}>{opt.tradeoff_note}</div>
                    <button
                      type="button"
                      className="studio-btn primary btn-xs"
                      onClick={async () => {
                        const next = await runAction(
                          () =>
                            apiClient.decideL2Adjudication(selectedProjectId, adjCase.case_id, {
                              option_id: opt.option_id,
                              decision_note: decisionNote.trim(),
                            }),
                          "裁决执行失败"
                        );
                        if (next) {
                          setL2State(next);
                          setDecisionNote("");
                          await afterAction();
                        }
                      }}
                    >
                      采纳此方案
                    </button>
                  </div>
                ))}
              </div>
            </div>
          )}

          {/* 5. model_failure */}
          {item.kind === "model_failure" && (
            <div className="studio-attn-item">
              <div className="err-banner">
                模型调用失败且池内自动探活切模已耗尽。你可以先补充环境变量或新增备用模型，或一键再次探活切模重试。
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
                      "探活切模重试失败"
                    );
                    if (res) {
                      await afterAction();
                      pushToast(
                        `已切换槽位 ${res.switched_slot} → ${res.new_model_id}：${res.message}`,
                        res.probe_ok ? "ok" : "warn"
                      );
                    }
                  }}
                >
                  一键探活切模重试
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
                    const next = await runAction(
                      () => apiClient.reviewL3Task(selectedProjectId, taskId, { approved: false, note: reviewNote.trim() }),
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
                    const next = await runAction(
                      () => apiClient.reviewL3Task(selectedProjectId, taskId, { approved: true, note: reviewNote.trim() }),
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
                    const next = await runAction(
                      () =>
                        apiClient.decideL3Release(selectedProjectId, {
                          approved: false,
                          rework_group_ids: reworkGroups,
                          note: releaseNote.trim(),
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
  );
}
