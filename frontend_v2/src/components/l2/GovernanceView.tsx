import type {
  AdjudicationOption,
  BuildVerifyResult,
  L1State,
  L2State,
  SliceInspectMode,
} from "../../api/types";
import { ADJUDICATION_TRIGGER_LABELS, HIGHLIGHT_KIND_LABELS } from "../../utils/labels";
import { AdjudicationDecision } from "./AdjudicationDecision";
import { formatMin, isoShort, l2StatusLabelOf } from "./l2Helpers";

interface GovernanceViewProps {
  l2State: L2State;
  l1State: L1State | null;
  smokeResult: BuildVerifyResult | null;
  warnings: string[];
  busy: boolean;
  onSmoke: () => void;
  onSetMode: (mode: SliceInspectMode) => void;
  onToggleMode: () => void;
  onPause: () => void;
  onResume: () => void;
  onGeneratePlan: () => void;
  onRefresh: () => void;
  onOpenAdjudication: () => void;
  onDecideCase: (
    caseId: string,
    optionId: AdjudicationOption["option_id"],
    decisionNote: string,
    directorName: string
  ) => Promise<void>;
}

const INSPECT_ACTION_LABELS: Record<string, string> = {
  approve: "通过",
  skip: "跳过",
  switch_direct: "切免检直通",
  micro_tweak: "限域微调",
};

export function GovernanceView({
  l2State,
  l1State,
  smokeResult,
  warnings,
  busy,
  onSmoke,
  onSetMode,
  onToggleMode,
  onPause,
  onResume,
  onGeneratePlan,
  onRefresh,
  onOpenAdjudication,
  onDecideCase,
}: GovernanceViewProps) {
  const status = l2State.status;
  const schedule = l2State.schedule;
  const scenarios = l2State.acceptance_scenarios;
  const nodes = l2State.nodes;
  const cases = l2State.adjudication_cases;
  const openCases = cases.filter((c) => c.status === "open");
  const modeLabel =
    l2State.slice_inspect_mode === "dock_on_highlight" ? "亮点切片停靠" : "免检直通";
  const frozen = l1State?.frozen_bundle ?? null;
  const highlights = frozen?.highlight_anchors ?? l1State?.skeleton?.highlight_anchors ?? [];
  const canGenerate =
    Boolean(l2State.selected_engine) &&
    ["PLANNING", "AWAITING_PLAN_APPROVAL", "AWAITING_ADJUDICATION"].includes(status);
  const sortedCases = [...cases].sort((a, b) => {
    const ao = a.status === "open" ? 0 : 1;
    const bo = b.status === "open" ? 0 : 1;
    return ao - bo || b.created_at.localeCompare(a.created_at);
  });
  const records = [...l2State.slice_inspections].reverse();
  const scenarioPass = scenarios.filter((s) => s.self_check_passed).length;
  const scenarioWarn = scenarios.length - scenarioPass;

  return (
    <div id="governance-container" className="gov-wrap">
      <section className="gov-card">
        <div className="gov-card-head">
          <div>
            <h4>验收契约与版本基线</h4>
            <div className="gov-note">
              当前依据 <code>{l2State.spec_version || "—"}</code> · 规范哈希{" "}
              <code title={l2State.spec_sha256}>
                {l2State.spec_sha256 ? `${l2State.spec_sha256.slice(0, 16)}…` : "—"}
              </code>{" "}
              · 垂直切片 {nodes.length} 个 · 验收场景 {scenarios.length} 份
            </div>
          </div>
          <div className="gov-head-actions">
            <span className={`gov-pill ${l2State.handshake_passed ? "is-ok" : "is-warn"}`}>
              {l2State.handshake_passed ? "交接安检通过" : "待交接安检"}
            </span>
            <span className="gov-chip">状态 {l2StatusLabelOf(status)}</span>
            <span className="gov-chip">
              切片模式 {modeLabel}
            </span>
            <button type="button" className="quiet-btn btn-xs gold-outline" onClick={onOpenAdjudication}>
              + 提出修改 / 回流 L1
            </button>
          </div>
        </div>
        {l2State.handshake_notes.length > 0 && (
          <ul className="gov-list">
            {l2State.handshake_notes.map((n, i) => (
              <li key={i}>{n}</li>
            ))}
          </ul>
        )}
      </section>

      <section className="gov-card">
        <div className="gov-card-head">
          <div>
            <h4>真实时间成本排期 (CPM)</h4>
            <div className="gov-note">
              时间预算驱动排期 · 关键路径 {schedule?.critical_path_node_ids.length ?? 0} 个切片
            </div>
          </div>
          <div className="gov-head-actions">
            <button type="button" className="quiet-btn btn-xs" onClick={onRefresh}>
              ↻ 同步项目状态
            </button>
            {canGenerate && (
              <button
                type="button"
                className="quiet-btn btn-xs gold-outline"
                disabled={busy}
                onClick={onGeneratePlan}
              >
                重算排期与考卷
              </button>
            )}
          </div>
        </div>
        {schedule ? (
          <>
            <div className="gov-chip-row">
              <span className="gov-chip">预算 {formatMin(schedule.time_budget_minutes)}</span>
              <span className="gov-chip">已耗时 {formatMin(schedule.elapsed_minutes)}</span>
              <span className="gov-chip">
                预计总耗时 {formatMin(schedule.estimated_total_minutes)}
              </span>
              <span className="gov-chip">
                预计剩余 {formatMin(schedule.estimated_remaining_minutes)}
              </span>
              <span className="gov-chip">
                预算余量 {formatMin(schedule.budget_margin_minutes)}
              </span>
              <span className={`gov-pill ${schedule.over_budget ? "is-fail" : "is-ok"}`}>
                {schedule.over_budget ? "超时间预算预警" : "预算内"}
              </span>
            </div>
            {schedule.critical_path_node_ids.length > 0 && (
              <div className="gov-note">
                关键路径：<code>{schedule.critical_path_node_ids.join(" → ")}</code>
              </div>
            )}
            {schedule.calibration_notes.length > 0 && (
              <ul className="gov-list">
                {schedule.calibration_notes.map((n, i) => (
                  <li key={i}>{n}</li>
                ))}
              </ul>
            )}
          </>
        ) : (
          <div className="gov-note">尚未生成真实时间成本排期。</div>
        )}
      </section>

      <section className="gov-card">
        <div className="gov-card-head">
          <div>
            <h4>验收场景考卷 ({scenarios.length})</h4>
            <div className="gov-note">
              确保赢输规则、核心玩法闭环与终局判定不被改动；正式派发前由门禁 2 批准冻结。
            </div>
          </div>
          <div className="gov-head-actions">
            <span className="gov-chip">自检通过 {scenarioPass}</span>
            <span className="gov-chip">有提醒 {scenarioWarn}</span>
          </div>
        </div>
        {scenarios.length === 0 ? (
          <div className="gov-note">尚未生成验收场景考卷。</div>
        ) : (
          scenarios.map((sc) => (
            <div key={sc.scenario_id} className={`gov-item ${sc.self_check_passed ? "is-ok" : ""}`}>
              <div className="gov-item-head">
                <strong>{sc.title}</strong>
                <span className="gov-mono">{sc.scenario_id}</span>
                <span className={`gov-pill ${sc.self_check_passed ? "is-ok" : "is-warn"}`}>
                  {sc.self_check_passed ? "自检通过" : "有提醒"}
                </span>
                {sc.target_req_ids.length > 0 && (
                  <span className="gov-chip">目标需求 {sc.target_req_ids.length}</span>
                )}
              </div>
              <div className="gov-note">步骤：{sc.steps.join(" → ") || "—"}</div>
              <div className="gov-note">断言：{sc.assertions.join("；") || "—"}</div>
              {sc.forbidden_events.length > 0 && (
                <div className="gov-note">禁止事件：{sc.forbidden_events.join("；")}</div>
              )}
              {sc.self_check_notes.length > 0 && (
                <div className="gov-note">自检备注：{sc.self_check_notes.join("；")}</div>
              )}
              {sc.target_req_ids.length > 0 && (
                <div className="gov-note">
                  关联需求：<code>{sc.target_req_ids.join("、")}</code>
                </div>
              )}
            </div>
          ))
        )}
      </section>

      <section className="gov-card">
        <div className="gov-card-head">
          <div>
            <h4>L1 核心亮点锚点 ({highlights.length})</h4>
            <div className="gov-note">
              {frozen
                ? `来自 L1 冻结策划包 ${frozen.spec_version}（${frozen.signed_by} 签字），用于大粒度亮点切片人工检验。`
                : "来自 L1 策划骨架的亮点锚点，用于大粒度切片人工检验。"}
            </div>
          </div>
          {frozen && (
            <div className="gov-head-actions">
              <span className="gov-chip">冻结版本 {frozen.spec_version}</span>
              <span className="gov-chip">亮点锚点 {frozen.highlight_anchors.length}</span>
            </div>
          )}
        </div>
        {frozen?.pitch_10s && <div className="gov-note">10 秒卖点：{frozen.pitch_10s}</div>}
        {highlights.length === 0 ? (
          <div className="gov-note">尚未读取到 L1 核心亮点锚点。</div>
        ) : (
          highlights.map((h) => (
            <div key={h.anchor_id} className="gov-item">
              <div className="gov-item-head">
                <strong>{h.title}</strong>
                <span className="gov-chip">{HIGHLIGHT_KIND_LABELS[h.kind]}</span>
                <span className="gov-mono">{h.anchor_id}</span>
              </div>
              <div className="gov-note">{h.description}</div>
              {h.related_module_ids.length > 0 && (
                <div className="gov-note">
                  关联模块：<code>{h.related_module_ids.join("、")}</code>
                </div>
              )}
              {h.player_check_hint && (
                <div className="gov-note">检验要点：{h.player_check_hint}</div>
              )}
            </div>
          ))
        )}
      </section>

      <section className="gov-card">
        <div className="gov-card-head">
          <div>
            <h4>
              紧急裁决室（{openCases.length} 待拍板 / 共 {cases.length} 案件）
            </h4>
            <div className="gov-note">
              四合一紧急裁决：玩家改案 / 切片微调越界 / 时间超支 / L3 熔断，全部生成 3
              套带真实时间账单方案。
            </div>
          </div>
          <div className="gov-head-actions">
            <button
              type="button"
              className="quiet-btn btn-xs gold-outline"
              onClick={onOpenAdjudication}
            >
              + 发起紧急裁决 / 提出修改
            </button>
          </div>
        </div>
        {sortedCases.length === 0 ? (
          <div className="gov-note">暂无裁决案件。</div>
        ) : (
          sortedCases.map((c) => (
            <div key={c.case_id} className={`gov-item ${c.status === "resolved" ? "is-ok" : ""}`}>
              <div className="gov-item-head">
                <strong>{c.title}</strong>
                <span className={`gov-pill ${c.status === "open" ? "is-warn" : "is-ok"}`}>
                  {c.status === "open" ? "待拍板" : "已拍板"}
                </span>
                <span className="gov-chip">{ADJUDICATION_TRIGGER_LABELS[c.trigger]}</span>
                <span className="gov-mono">{c.case_id}</span>
                {c.target_group_id && (
                  <span className="gov-chip">目标切片 {c.target_group_id}</span>
                )}
              </div>
              <div className="gov-note">问题：{c.problem_statement}</div>
              {c.status === "open" ? (
                <AdjudicationDecision data={c} busy={busy} onDecide={onDecideCase} />
              ) : (
                <>
                  <div className="gov-note">
                    拍板方案：<code>{c.chosen_option_id || "—"}</code>
                    {c.resolved_at ? ` · 时间 ${isoShort(c.resolved_at)}` : ""}
                  </div>
                  {c.decision_note && (
                    <div className="gov-note">裁决备注：{c.decision_note}</div>
                  )}
                  {c.revision_order && (
                    <div className="gov-subblock">
                      <div className="gov-subtitle">受控改案单</div>
                      <div className="gov-note">
                        基线 {c.revision_order.base_spec_version}
                        {c.revision_order.affected_req_ids.length > 0 ? (
                          <>
                            {" "}
                            · 影响需求{" "}
                            <code>{c.revision_order.affected_req_ids.join("、")}</code>
                          </>
                        ) : null}
                      </div>
                      <div className="gov-note">
                        改案要求：{c.revision_order.revision_requirement}
                      </div>
                    </div>
                  )}
                </>
              )}
            </div>
          ))
        )}
      </section>

      <section className="gov-card">
        <div className="gov-card-head">
          <div>
            <h4>构建冒烟校验</h4>
            <div className="gov-note">
              触发当前工作区构建与冒烟校验，展示真实执行模式与逐项检查回执。
            </div>
          </div>
          <div className="gov-head-actions">
            <button
              type="button"
              className="quiet-btn btn-xs"
              disabled={busy || !l2State.selected_engine}
              title={l2State.selected_engine ? "运行构建冒烟校验" : "请先在门禁 1 选择引擎"}
              onClick={onSmoke}
            >
              运行构建冒烟
            </button>
          </div>
        </div>
        {smokeResult ? (
          <div className={`gov-item ${smokeResult.passed ? "is-ok" : "is-fail"}`}>
            <div className="gov-item-head">
              <strong>构建冒烟回执（{smokeResult.mode}）</strong>
              <span className={`gov-pill ${smokeResult.passed ? "is-ok" : "is-fail"}`}>
                {smokeResult.passed ? "通过" : "未通过"}
              </span>
              <span className="gov-mono">插件 {smokeResult.plugin_id}</span>
            </div>
            {smokeResult.checks.length > 0 && (
              <ul className="gov-list">
                {smokeResult.checks.map((ck) => (
                  <li key={ck.name}>
                    {ck.passed ? "✓" : "✕"} <strong>{ck.name}</strong>：{ck.detail}
                  </li>
                ))}
              </ul>
            )}
            {smokeResult.errors.length > 0 && (
              <div className="gov-alert">{smokeResult.errors.join("；")}</div>
            )}
          </div>
        ) : (
          <div className="gov-note">尚未运行构建冒烟校验。</div>
        )}
      </section>

      <section className="gov-card">
        <div className="gov-card-head">
          <div>
            <h4>运行控制与切片检验模式</h4>
            <div className="gov-note">
              当前状态：{l2StatusLabelOf(status)}
              {schedule ? ` · 预计剩余 ${formatMin(schedule.estimated_remaining_minutes)}` : ""}
            </div>
          </div>
          <div className="gov-head-actions">
            {status === "RUNNING" && (
              <button
                type="button"
                className="quiet-btn btn-xs warn-outline"
                disabled={busy}
                onClick={onPause}
              >
                ⏸ 暂停调度
              </button>
            )}
            {status === "PAUSED" && (
              <button
                type="button"
                className="quiet-btn btn-xs gold-outline"
                disabled={busy}
                onClick={onResume}
              >
                ▶ 恢复调度
              </button>
            )}
            <button type="button" className="quiet-btn btn-xs" disabled={busy} onClick={onToggleMode}>
              切换为{modeLabel === "亮点切片停靠" ? "免检直通" : "亮点切片停靠"}
            </button>
          </div>
        </div>
        <div className="gov-chip-row">
          <button
            type="button"
            className={`l2-eng-chip${l2State.slice_inspect_mode === "dock_on_highlight" ? " active" : ""}`}
            disabled={busy}
            onClick={() => onSetMode("dock_on_highlight")}
          >
            ★ 亮点切片停靠（dock_on_highlight）
          </button>
          <button
            type="button"
            className={`l2-eng-chip${l2State.slice_inspect_mode === "direct_passthrough" ? " active" : ""}`}
            disabled={busy}
            onClick={() => onSetMode("direct_passthrough")}
          >
            ⚡ 免检直通（direct_passthrough）
          </button>
        </div>
        <div className="gov-note">
          模式切换会直接调用控制接口；若当前有停靠切片，切换免检直通会自动放行全部停靠切片。
        </div>
      </section>

      <section className="gov-card">
        <div className="gov-card-head">
          <div>
            <h4>切片人工检验记录 ({records.length})</h4>
            <div className="gov-note">
              大粒度亮点切片的通过 / 跳过 / 切免检直通 / 限域微调历史与 Scope Guard 判定。
            </div>
          </div>
        </div>
        {records.length === 0 ? (
          <div className="gov-note">尚无切片人工检验记录。</div>
        ) : (
          records.map((rec) => (
            <div key={rec.record_id} className="gov-item">
              <div className="gov-item-head">
                <strong>{rec.group_id}</strong>
                <span
                  className={`gov-pill ${
                    rec.action === "approve" || rec.action === "skip"
                      ? "is-ok"
                      : rec.action === "micro_tweak"
                      ? "is-warn"
                      : ""
                  }`}
                >
                  {INSPECT_ACTION_LABELS[rec.action] ?? rec.action}
                </span>
                <span className="gov-mono">{isoShort(rec.created_at)}</span>
                {rec.anchor_id && <span className="gov-chip">锚点 {rec.anchor_id}</span>}
              </div>
              {rec.note && <div className="gov-note">说明：{rec.note}</div>}
              {rec.scope_guard && (
                <div className="gov-subblock">
                  <div className="gov-item-head">
                    <span className="gov-subtitle">Scope Guard 判定</span>
                    <span
                      className={`gov-pill ${rec.scope_guard.in_scope ? "is-ok" : "is-fail"}`}
                    >
                      {rec.scope_guard.in_scope ? "限域内放行" : "越界转裁决"}
                    </span>
                    <span className="gov-chip">
                      阶段 1 {rec.scope_guard.stage1_passed ? "通过" : "未通过"}
                    </span>
                    <span className="gov-chip">
                      阶段 2 {rec.scope_guard.stage2_passed ? "通过" : "未通过"}
                    </span>
                    <span className="gov-chip">
                      预计返工 +{formatMin(rec.scope_guard.est_rework_minutes)}
                    </span>
                  </div>
                  <div className="gov-note">原因：{rec.scope_guard.reason}</div>
                  {rec.scope_guard.target_disciplines.length > 0 && (
                    <div className="gov-note">
                      目标工种：<code>{rec.scope_guard.target_disciplines.join("、")}</code>
                    </div>
                  )}
                </div>
              )}
            </div>
          ))
        )}
      </section>

      <section className="gov-card">
        <div className="gov-card-head">
          <div>
            <h4>告警与提示 ({warnings.length})</h4>
            <div className="gov-note">交接安检、排期校准、超预算与待确认事项提示。</div>
          </div>
        </div>
        {warnings.length === 0 ? (
          <div className="gov-note">当前无告警与提示。</div>
        ) : (
          warnings.map((w, i) => (
            <div key={i} className="gov-alert" style={{ marginTop: i === 0 ? 0 : 4 }}>
              {w}
            </div>
          ))
        )}
      </section>
    </div>
  );
}
