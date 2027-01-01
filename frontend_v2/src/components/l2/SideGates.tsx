import { useState } from "react";
import type {
  AdjudicationOption,
  EngineCatalogItem,
  L2State,
  SliceInspectMode,
  TaskGraphNode,
} from "../../api/types";
import { ADJUDICATION_TRIGGER_LABELS, NODE_KIND_LABELS } from "../../utils/labels";
import { AdjudicationDecision } from "./AdjudicationDecision";
import {
  engineLabel,
  formatMin,
  l2StatusLabelOf,
} from "./l2Helpers";

interface SideGatesProps {
  l2State: L2State;
  engines: EngineCatalogItem[];
  chosenEngine: string;
  onChangeEngine: (engineId: string) => void;
  gate2Mode: SliceInspectMode;
  onChangeGate2Mode: (mode: SliceInspectMode) => void;
  gate2AutoApprove: boolean;
  onChangeGate2AutoApprove: (checked: boolean) => void;
  gate2PreviewOpen: boolean;
  onToggleGate2Preview: () => void;
  busy: boolean;
  onSelectEngine: () => void;
  onGeneratePlan: () => void;
  onApprovePlan: () => void;
  onRejectPlan: () => void;
  onInspect: (
    nodeId: string,
    action: "approve" | "skip" | "switch_direct" | "micro_tweak" | "reject",
    tweak?: string
  ) => Promise<boolean>;
  onDecideCase: (
    caseId: string,
    optionId: AdjudicationOption["option_id"],
    decisionNote: string,
    directorName: string,
    extra?: { authorized_extra_minutes?: number | null; unlimited?: boolean }
  ) => Promise<string | null>;
  onGoL3: () => void;
  onOpenAdjudication: () => void;
  onPause: () => void;
  onResume: () => void;
  onToggleMode: () => void;
}

interface SliceInspectCardProps {
  node: TaskGraphNode;
  busy: boolean;
  onInspect: SideGatesProps["onInspect"];
}

function SliceInspectCard({ node, busy, onInspect }: SliceInspectCardProps) {
  const [tweak, setTweak] = useState("");

  const run = async (
    action: "approve" | "skip" | "switch_direct" | "micro_tweak" | "reject"
  ) => {
    const isTweak = action === "micro_tweak";
    if (isTweak && !tweak.trim()) return;
    const ok = await onInspect(node.node_id, action, isTweak ? tweak.trim() : undefined);
    if (ok && isTweak) setTweak("");
  };

  return (
    <div className="gate-card">
      <h4>★ 亮点切片检验 · {node.title}</h4>
      <div className="gov-chip-row" style={{ marginBottom: 6 }}>
        <span className="gov-chip">切片 {node.node_id}</span>
        <span className="gov-pill is-warn">停靠检验中</span>
        <span className="gov-chip">{NODE_KIND_LABELS[node.kind]}</span>
        <span className="gov-chip">预计 {formatMin(node.est_minutes)}</span>
        {node.is_pilot_slice && <span className="gov-chip">最小可玩闸门</span>}
        {node.is_critical && <span className="gov-chip">关键路径</span>}
      </div>
      {node.highlight_anchor_title && (
        <div className="gov-note">
          亮点锚点：<strong>{node.highlight_anchor_title}</strong>
        </div>
      )}
      {node.player_check_hint && (
        <div className="gov-note">检验要点：{node.player_check_hint}</div>
      )}
      <div className="form-row">
        <label>单切片限域微调诉求（Scope Guard 自动判断是否越界）</label>
        <input
          value={tweak}
          placeholder="可选：填写微调诉求，如调整数值 / 配色 / 提示文案……"
          onChange={(e) => setTweak(e.target.value)}
        />
      </div>
      <div className="btn-row">
        <button
          type="button"
          className="primary-btn"
          disabled={busy}
          onClick={() => void run("approve")}
        >
          ✦ 通过
        </button>
        <button
          type="button"
          className="quiet-btn"
          disabled={busy}
          onClick={() => void run("skip")}
        >
          跳过
        </button>
        <button
          type="button"
          className="quiet-btn"
          disabled={busy}
          onClick={() => void run("switch_direct")}
        >
          切免检直通
        </button>
        <button
          type="button"
          className="quiet-btn danger-outline"
          disabled={busy}
          onClick={() => void run("reject")}
        >
          退回重做
        </button>
        <button
          type="button"
          className="quiet-btn gold-outline"
          disabled={busy || !tweak.trim()}
          onClick={() => void run("micro_tweak")}
        >
          提交微调
        </button>
      </div>
    </div>
  );
}

export function SideGates({
  l2State,
  engines,
  chosenEngine,
  onChangeEngine,
  gate2Mode,
  onChangeGate2Mode,
  gate2AutoApprove,
  onChangeGate2AutoApprove,
  gate2PreviewOpen,
  onToggleGate2Preview,
  busy,
  onSelectEngine,
  onGeneratePlan,
  onApprovePlan,
  onRejectPlan,
  onInspect,
  onDecideCase,
  onGoL3,
  onOpenAdjudication,
  onPause,
  onResume,
  onToggleMode,
}: SideGatesProps) {
  const status = l2State.status;
  const selectedMeta = engines.find((e) => e.manifest.plugin_id === chosenEngine) ?? null;
  const awaitingSlices = l2State.nodes.filter((n) => n.status === "awaiting_inspect");
  const openCases = l2State.adjudication_cases.filter((c) => c.status === "open");
  const scenarios = l2State.acceptance_scenarios;
  const schedule = l2State.schedule;

  const gate1 = status === "AWAITING_ENGINE";
  const planning = status === "PLANNING";
  const gate2 = status === "AWAITING_PLAN_APPROVAL";
  const gate4 = status === "AWAITING_RELEASE";
  const released = status === "RELEASED";
  const hasGateItems =
    gate1 ||
    planning ||
    gate2 ||
    gate4 ||
    released ||
    awaitingSlices.length > 0 ||
    openCases.length > 0;

  const modeLabel =
    l2State.slice_inspect_mode === "dock_on_highlight" ? "亮点切片停靠" : "免检直通";

  return (
    <div id="gates-todo-box" className="gates-box">
      {gate1 && (
        <div className="gate-card">
          <h4>G1 · 游戏引擎与技术方案确认</h4>
          <div className="form-row">
            <label>游戏引擎插件</label>
            <select
              value={chosenEngine}
              onChange={(e) => onChangeEngine(e.target.value)}
            >
              {engines.length === 0 && (
                <option value="">正在读取引擎插件目录…</option>
              )}
              {engines.map(({ manifest, detection }) => (
                <option key={manifest.plugin_id} value={manifest.plugin_id}>
                  {manifest.display_name}
                  {detection.ready ? " · 环境就绪" : " · 环境待检查"}
                </option>
              ))}
            </select>
          </div>
          {selectedMeta && (
            <div className="gov-note" style={{ marginTop: 6 }}>
              目标平台：{selectedMeta.manifest.platform} · 语言：{selectedMeta.manifest.language} ·
              渲染方式：{selectedMeta.manifest.renderer}
              <br />
              环境探测：
              {selectedMeta.detection.ready ? "环境就绪" : "未就绪"}
              {selectedMeta.detection.issues.length > 0
                ? `（${selectedMeta.detection.issues.join("；")}）`
                : ""}
              {selectedMeta.detection.mcp_note ? ` · ${selectedMeta.detection.mcp_note}` : ""}
            </div>
          )}
          {l2State.engine_detection_note && (
            <div className="gov-note">当前引擎说明：{l2State.engine_detection_note}</div>
          )}
          <div className="btn-row">
            <button
              type="button"
              className="primary-btn"
              disabled={!chosenEngine || busy}
              onClick={onSelectEngine}
            >
              ✦ 确认方案并启动编排
            </button>
          </div>
        </div>
      )}

      {planning && (
        <div className="gate-card">
          <h4>垂直切片排期待生成</h4>
          <div style={{ color: "var(--text-sub)" }}>
            引擎已确认：{engineLabel(l2State.selected_engine, engines)}。请生成垂直切片任务图、CPM
            时间排期与验收场景考卷。
          </div>
          <div className="btn-row">
            <button type="button" className="primary-btn" disabled={busy} onClick={onGeneratePlan}>
              ✦ 生成垂直切片排期与验收考卷
            </button>
          </div>
        </div>
      )}

      {gate2 && (
        <div className="gate-card">
          <h4>G2 · 验收场景审批与冻结</h4>
          <div style={{ color: "var(--text-sub)" }}>
            正式派发前需人类导演确认排期方案、验收场景考卷与切片检验模式。
          </div>
          {schedule && (
            <div className="gov-note" style={{ marginTop: 4 }}>
              预计总耗时 {formatMin(schedule.estimated_total_minutes)} · 预算{" "}
              {formatMin(schedule.time_budget_minutes)} · 余量{" "}
              {formatMin(schedule.budget_margin_minutes)}
              {schedule.over_budget ? " · ⚠ 预计超支" : ""}
            </div>
          )}
          <div className="gov-chip-row" style={{ marginTop: 6 }}>
            <span className="gov-chip">切片 {l2State.nodes.length}</span>
            <span className="gov-chip">验收场景 {scenarios.length}</span>
            <span className="gov-chip">
              关键路径 {l2State.nodes.filter((n) => n.is_critical).length}
            </span>
          </div>
          {scenarios.length > 0 && (
            <ul className="gov-list">
              {scenarios.map((sc) => (
                <li key={sc.scenario_id}>
                  <strong>{sc.title}</strong>{" "}
                  <span className={`gov-pill ${sc.self_check_passed ? "is-ok" : "is-warn"}`}>
                    {sc.self_check_passed ? "自检通过" : "有提醒"}
                  </span>
                </li>
              ))}
            </ul>
          )}
          <div className="form-row">
            <label>切片检验模式</label>
            <div className="l2-eng-row" style={{ marginTop: 0 }}>
              <button
                type="button"
                className={`l2-eng-chip${gate2Mode === "dock_on_highlight" ? " active" : ""}`}
                onClick={() => onChangeGate2Mode("dock_on_highlight")}
              >
                ★ 亮点切片停靠
              </button>
              <button
                type="button"
                className={`l2-eng-chip${gate2Mode === "direct_passthrough" ? " active" : ""}`}
                onClick={() => onChangeGate2Mode("direct_passthrough")}
              >
                ⚡ 免检直通
              </button>
            </div>
          </div>
          <label className="gov-check-row" style={{ marginTop: 8 }}>
            <input
              type="checkbox"
              checked={gate2AutoApprove}
              onChange={(e) => onChangeGate2AutoApprove(e.target.checked)}
            />
            记录为自动放行审计（auto_approve_audit）
          </label>

          {gate2PreviewOpen && (
            <div className="gov-subblock" style={{ marginTop: 8 }}>
              {scenarios.map((sc) => (
                <div key={sc.scenario_id} className="gov-item">
                  <div className="gov-item-head">
                    <strong>{sc.title}</strong>
                    <span className="gov-mono">{sc.scenario_id}</span>
                    <span
                      className={`gov-pill ${sc.self_check_passed ? "is-ok" : "is-warn"}`}
                    >
                      {sc.self_check_passed ? "自检通过" : "有提醒"}
                    </span>
                  </div>
                  <div className="gov-note">步骤：{sc.steps.join(" → ") || "—"}</div>
                  <div className="gov-note">断言：{sc.assertions.join("；") || "—"}</div>
                  {sc.forbidden_events.length > 0 && (
                    <div className="gov-note">
                      禁止事件：{sc.forbidden_events.join("；")}
                    </div>
                  )}
                  {sc.self_check_notes.length > 0 && (
                    <div className="gov-note">
                      自检备注：{sc.self_check_notes.join("；")}
                    </div>
                  )}
                </div>
              ))}
            </div>
          )}

          <div className="btn-row">
            <button type="button" className="primary-btn" disabled={busy} onClick={onApprovePlan}>
              ✦ 批准并冻结验收场景
            </button>
            <button type="button" className="quiet-btn" disabled={busy} onClick={onRejectPlan}>
              退回调整
            </button>
            <button type="button" className="quiet-btn" onClick={onToggleGate2Preview}>
              {gate2PreviewOpen ? "收起考卷正文" : "👁 预览考卷正文"}
            </button>
          </div>
        </div>
      )}

      {awaitingSlices.map((node) => (
        <SliceInspectCard key={node.node_id} node={node} busy={busy} onInspect={onInspect} />
      ))}

      {openCases.map((c) => (
        <div key={c.case_id} className="gate-card">
          <h4>紧急裁决室 · {c.title}</h4>
          <div className="gov-chip-row" style={{ marginBottom: 6 }}>
            <span className="gov-pill is-warn">待拍板</span>
            <span className="gov-chip">{ADJUDICATION_TRIGGER_LABELS[c.trigger]}</span>
            <span className="gov-chip">案件 {c.case_id}</span>
            {c.target_group_id && (
              <span className="gov-chip">目标切片 {c.target_group_id}</span>
            )}
          </div>
          <div style={{ color: "var(--text-sub)", marginBottom: 6 }}>{c.problem_statement}</div>
          <AdjudicationDecision data={c} busy={busy} onDecide={onDecideCase} />
        </div>
      ))}

      {gate4 && (
        <div className="gate-card">
          <h4>G4 · 最终发布确认</h4>
          <div style={{ color: "var(--text-sub)" }}>
            产物验收已就绪，请前往「03 执行产出」核对终验并确认发布封版。
          </div>
          <div className="btn-row">
            <button type="button" className="primary-btn" onClick={onGoL3}>
              前往 03 执行产出进行封版确认 →
            </button>
          </div>
        </div>
      )}

      {released && (
        <div className="gate-card">
          <h4>已正式封版交付</h4>
          <div style={{ color: "var(--text-sub)" }}>
            项目已完成 L2 制作排程并交付执行层封版。
          </div>
          <div className="btn-row">
            <button type="button" className="quiet-btn" onClick={onGoL3}>
              前往 03 执行产出查看成果 →
            </button>
          </div>
        </div>
      )}

      {!hasGateItems && (
        <div style={{ color: "var(--text-muted)" }}>当前没有需要你确认的事项。</div>
      )}

      {status !== "IDLE" && (
        <div className="gate-card">
          <h4>运行时控制</h4>
          <div className="gov-note">
            当前状态：{l2StatusLabelOf(status)} · 切片检验模式：{modeLabel}
          </div>
          <div className="btn-row">
            {status === "RUNNING" && (
              <button
                type="button"
                className="quiet-btn warn-outline"
                disabled={busy}
                onClick={onPause}
              >
                ⏸ 暂停调度
              </button>
            )}
            {status === "PAUSED" && (
              <button
                type="button"
                className="primary-btn"
                disabled={busy}
                onClick={onResume}
              >
                ▶ 恢复调度
              </button>
            )}
            <button type="button" className="quiet-btn" disabled={busy} onClick={onToggleMode}>
              切换为{modeLabel === "亮点切片停靠" ? "免检直通" : "亮点切片停靠"}
            </button>
            <button
              type="button"
              className="quiet-btn gold-outline"
              onClick={onOpenAdjudication}
            >
              + 发起紧急裁决 / 提出修改
            </button>
          </div>
        </div>
      )}
    </div>
  );
}
