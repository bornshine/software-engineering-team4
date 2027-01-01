import type {
  AdjudicationOption,
  BuildVerifyResult,
  L1State,
  L2State,
  SliceInspectMode,
} from "../../api/types";
import { ADJUDICATION_TRIGGER_LABELS, HIGHLIGHT_KIND_LABELS } from "../../utils/labels";
import { AdjudicationDecision } from "./AdjudicationDecision";
import { GovernanceRecords } from "./GovernanceRecords";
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
    directorName: string,
    extra?: { authorized_extra_minutes?: number | null; unlimited?: boolean }
  ) => Promise<string | null>;
}

const INSPECT_ACTION_LABELS: Record<string, string> = {
  approve: "通过",
  skip: "跳过",
  switch_direct: "切免检直通",
  micro_tweak: "限域微调",
  reject: "退回重做",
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
  const budget = l2State.budget;
  const budgetUnlimited = Boolean(budget?.unlimited_authorized);
  const authorizedTotal =
    budget?.authorized_minutes ?? budget?.original_budget_minutes ?? 0;
  const authorizedLabel = budgetUnlimited ? "不限时" : formatMin(authorizedTotal);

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
            <h4>预算台账（未经批准不改账）</h4>
            <div className="gov-note">
              原预算 / 当前授权总额 / 实际已耗 / 剩余预计 / 预计总耗 / 未批准超期；系统不会因超支自动改写授权金额，只有人工授权或受控改案才会变更。
            </div>
          </div>
          <div className="gov-head-actions">
            <span
              className={`gov-pill ${
                (budget?.unapproved_overrun_minutes ?? 0) > 0 || budget?.overrun_visible
                  ? "is-warn"
                  : "is-ok"
              }`}
            >
              {(budget?.unapproved_overrun_minutes ?? 0) > 0
                ? `未批准超期 ${formatMin(budget?.unapproved_overrun_minutes)}`
                : "无未批准超期"}
            </span>
            {budget?.deadline_at && (
              <span className={`gov-chip ${budget?.deadline_overdue ? "is-warn" : ""}`}>
                截止 {isoShort(budget?.deadline_at)}
                {budget?.deadline_overdue ? "（已逾期）" : ""}
              </span>
            )}
          </div>
        </div>
        {budget ? (
          <>
            <div className="gov-chip-row">
              <span className="gov-chip">
                原预算 {formatMin(budget.original_budget_minutes)}
              </span>
              <span className="gov-chip">当前授权总额 {authorizedLabel}</span>
              <span className="gov-chip">实际已耗 {formatMin(budget.actual_minutes)}</span>
              <span className="gov-chip">
                剩余预计 {formatMin(budget.remaining_estimated_minutes)}
              </span>
              <span className="gov-chip">
                预计总耗 {formatMin(budget.estimated_total_minutes)}
              </span>
              <span className="gov-chip">
                未批准超期 {formatMin(budget.unapproved_overrun_minutes)}
              </span>
              {budget.last_evaluated_at && (
                <span className="gov-mono">最近核算 {isoShort(budget.last_evaluated_at)}</span>
              )}
            </div>
            {(budget.authorizations?.length ?? 0) > 0 && (
              <div className="gov-subblock">
                <div className="gov-subtitle">人工授权记录 ({budget.authorizations?.length})</div>
                {budget.authorizations?.map((auth) => (
                  <div key={auth.authorization_id} className="gov-item">
                    <div className="gov-item-head">
                      <strong>
                        {auth.unlimited ? "不限时授权" : formatMin(auth.minutes)}
                      </strong>
                      <span className="gov-chip">范围 {auth.scope || "project"}</span>
                      {auth.option_id && (
                        <span className="gov-chip">裁决方案 {auth.option_id}</span>
                      )}
                      {auth.authorized_total_minutes !== null &&
                        auth.authorized_total_minutes !== undefined && (
                          <span className="gov-chip">
                            授权后总额 {formatMin(auth.authorized_total_minutes)}
                          </span>
                        )}
                      <span className="gov-mono">{isoShort(auth.created_at)}</span>
                    </div>
                    {auth.note && <div className="gov-note">备注：{auth.note}</div>}
                  </div>
                ))}
              </div>
            )}
            {(budget.events?.length ?? 0) > 0 && (
              <div className="gov-subblock">
                <div className="gov-subtitle">预算流水（最近 8 条）</div>
                <ul className="gov-list">
                  {[...(budget.events ?? [])].slice(-8).reverse().map((ev) => (
                    <li key={ev.event_id}>
                      <strong>{ev.kind}</strong> · 实际 {formatMin(ev.actual_minutes)} / 预计总耗{" "}
                      {formatMin(ev.estimated_total_minutes)} · 剩余预计{" "}
                      {formatMin(ev.remaining_estimated_minutes)} · 超期{" "}
                      {formatMin(ev.overrun_minutes)}
                      {ev.source ? ` · 来源 ${ev.source}` : ""}
                      {ev.note ? ` · ${ev.note}` : ""}
                      {ev.created_at ? ` · ${isoShort(ev.created_at)}` : ""}
                    </li>
                  ))}
                </ul>
              </div>
            )}
          </>
        ) : (
          <div className="gov-note">后端暂未返回预算台账（旧项目数据无此字段）。</div>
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
              四合一紧急裁决：玩家改案 / 切片微调越界 / 时间超支 / L3 熔断，逐案给出带真实时间与预算账单的处置方案（绕行 / 受控改案 / 范围取舍 / 追加授权 / 暂停或停止）。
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
                      : rec.action === "reject"
                      ? "is-fail"
                      : ""
                  }`}
                >
                  {INSPECT_ACTION_LABELS[rec.action] ?? rec.action}
                </span>
                {rec.stale && (
                  <span className="gov-pill is-fail">已失效</span>
                )}
                <span className="gov-mono">{isoShort(rec.created_at)}</span>
                {rec.anchor_id && <span className="gov-chip">锚点 {rec.anchor_id}</span>}
                {rec.actor && <span className="gov-chip">签收 {rec.actor}</span>}
                {(rec.snapshot_version ?? 0) > 0 && (
                  <span className="gov-chip">快照版本 {rec.snapshot_version}</span>
                )}
              </div>
              {rec.snapshot_fingerprint && (
                <div className="gov-note">
                  快照指纹：<code title={rec.snapshot_fingerprint}>{rec.snapshot_fingerprint.slice(0, 24)}…</code>
                </div>
              )}
              {rec.stale && rec.invalidated_reason && (
                <div className="gov-note">失效原因：{rec.invalidated_reason}</div>
              )}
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

      <GovernanceRecords />
    </div>
  );
}
