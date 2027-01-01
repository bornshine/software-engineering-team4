import { useState } from "react";
import { apiClient } from "../api/client";
import type {
  MergeAndVerifyReceipt,
  TaskExecutionRecord,
  TaskGraphNode,
} from "../api/types";
import { PreviewDock } from "../components/PreviewDock";
import { L3ReviewControls } from "../components/l3/L3ReviewControls";
import { L3RollbackControls } from "../components/l3/L3RollbackControls";
import { useImpactConfirm } from "../components/ImpactConfirm";
import {
  autoQaLabel,
  candidateReviewLabel,
  verifyTaskCandidate,
} from "../components/l3/candidateGate";
import { useWorkspace } from "../state/WorkspaceContext";
import {
  DISCIPLINE_LABELS,
  L3_STATUS_LABELS,
  NODE_KIND_LABELS,
  NODE_STATUS_LABELS,
  TASK_STATUS_LABELS,
  VERDICT_TRUTH_LABELS,
  formatTimeShort,
} from "../utils/labels";

interface ExecutionGroup {
  groupId: string;
  title: string;
  waveIndex: number;
  node: TaskGraphNode | null;
  tasks: TaskExecutionRecord[];
  receipts: MergeAndVerifyReceipt[];
}

const RERUN_DISCIPLINE_OPTIONS = [
  "foundation",
  "system",
  "art",
  "audio",
  "narrative",
] as const;

function taskChipClass(status: TaskExecutionRecord["status"]): string {
  if (status === "running") return "exec";
  if (status === "passed" || status === "merged") return "done";
  if (
    status === "rework" ||
    status === "awaiting_manual_review" ||
    status === "blocked"
  ) {
    return "pend";
  }
  return "";
}

function taskTagClass(status: TaskExecutionRecord["status"]): string {
  if (status === "passed" || status === "merged") return "ok";
  if (
    status === "rework" ||
    status === "awaiting_manual_review" ||
    status === "blocked"
  ) {
    return "hot";
  }
  if (status === "pending") return "dim";
  return "";
}

function taskPassed(status: TaskExecutionRecord["status"]): boolean {
  return status === "passed" || status === "merged";
}

function CandidateSnapshotInfo({ task }: { task: TaskExecutionRecord }) {
  const review = task.review_status ?? "none";
  const hasCandidate = Boolean(
    task.candidate_id || task.candidate_version || task.candidate_fingerprint
  );
  const reviewTone =
    review === "approved"
      ? "done"
      : review === "awaiting" || review === "rejected" || review === "stale"
      ? "pend"
      : "";
  return (
    <div className="chips" style={{ marginTop: 0 }}>
      <span className={`chip ${reviewTone}`.trim()}>{candidateReviewLabel(review)}</span>
      <span
        className={`chip ${
          task.auto_qa_passed === true ? "done" : task.auto_qa_passed === false ? "pend" : ""
        }`.trim()}
      >
        {autoQaLabel(task.auto_qa_passed)}
      </span>
      {hasCandidate ? (
        <>
          <span className="chip" title={task.candidate_id || ""}>
            候选 {task.candidate_id || "缺失"}
          </span>
          <span className="chip">候选版本 v{task.candidate_version ?? "—"}</span>
          <span className="chip" title={task.candidate_fingerprint || ""}>
            指纹{" "}
            {task.candidate_fingerprint
              ? `${task.candidate_fingerprint.slice(0, 12)}…`
              : "缺失"}
          </span>
        </>
      ) : (
        <span className="chip pend">候选快照未记录（提交复核前将从后端核对）</span>
      )}
      {task.stale && (
        <span className="chip pend">
          候选已失效{task.stale_reason ? `：${task.stale_reason}` : ""}
        </span>
      )}
    </div>
  );
}

export function L3View() {
  const {
    selectedProjectId,
    l2State,
    l3State,
    overview,
    events,
    setL3State,
    setActiveLayer,
    refreshOverview,
    refreshL2,
    refreshL3,
    reopenAllAttentionItems,
    runAction,
    isBusy,
    pushToast,
  } = useWorkspace();

  const [requireManual, setRequireManual] = useState(false);
  const [releaseNote, setReleaseNote] = useState("");
  const [reworkGroups, setReworkGroups] = useState<string[]>([]);
  const [reviewNotes, setReviewNotes] = useState<Record<string, string>>({});
  const [rerunNotes, setRerunNotes] = useState<Record<string, string>>({});
  const [rerunDisciplines, setRerunDisciplines] = useState<Record<string, string[]>>({});
  const [rollbackPick, setRollbackPick] = useState<Record<string, number>>({});
  const [recoveryNote, setRecoveryNote] = useState("");
  const { confirmImpact, dialog: impactDialog } = useImpactConfirm(selectedProjectId);

  if (!l3State || l3State.status === "IDLE") {
    return (
      <div className="app-shell">
        <section className="l2-empty-card" role="status">
          <span className="l2-empty-badge">✦ 正常流程提示 · 非系统报错</span>
          <h2 className="l2-empty-title">尚未进入执行产出</h2>
          <p className="l2-empty-desc">
            当前项目仍在「01 策划构思」或「02 制作排程」阶段，尚未派发任务到执行层。请先在「02
            制作排程」完成门禁 1（选引擎）与门禁 2（批排期与验收考卷）并启动派发，就绪波次会自动呈现在这里。
          </p>
          <div className="l2-empty-actions">
            <button
              type="button"
              className="primary-btn"
              onClick={() => setActiveLayer("l2")}
            >
              ← 去 02 制作排程
            </button>
          </div>
        </section>
      </div>
    );
  }

  const l2Nodes = l2State?.nodes ?? [];
  const taskList = Object.values(l3State.tasks);
  const awaitingTasks = taskList.filter(
    (task) => task.status === "awaiting_manual_review"
  );
  const runningTasks = taskList.filter((task) => task.status === "running");
  const finalReport = l3State.final_report;
  const doneTaskCount = taskList.filter((task) => taskPassed(task.status)).length;

  const nodeById = new Map(l2Nodes.map((node) => [node.node_id, node]));
  const groupIdSet = new Set<string>();
  for (const node of l2Nodes) {
    if (node.status !== "cut") groupIdSet.add(node.node_id);
  }
  for (const task of taskList) groupIdSet.add(task.group_id);
  for (const receipt of l3State.receipts) groupIdSet.add(receipt.group_id);

  const groups: ExecutionGroup[] = Array.from(groupIdSet)
    .map((groupId) => {
      const node = nodeById.get(groupId) ?? null;
      const receipts = l3State.receipts.filter((receipt) => receipt.group_id === groupId);
      const latestReceipt = receipts.length > 0 ? receipts[receipts.length - 1] : null;
      const waveIndex = node?.wave_index ?? latestReceipt?.wave_index ?? 0;
      return {
        groupId,
        title: node?.title || groupId,
        waveIndex,
        node,
        tasks: taskList.filter((task) => task.group_id === groupId),
        receipts,
      };
    })
    .sort((a, b) => a.waveIndex - b.waveIndex || a.groupId.localeCompare(b.groupId));

  const mergedGroupIds = new Set<string>();
  for (const receipt of l3State.receipts) {
    if (receipt.merged) mergedGroupIds.add(receipt.group_id);
  }
  for (const node of l2Nodes) {
    if (node.status === "merged") mergedGroupIds.add(node.node_id);
  }
  const mergedGroupCount = mergedGroupIds.size;
  const totalGroupCount =
    l2Nodes.filter((node) => node.status !== "cut").length || groups.length;
  const latestReceipts = [...l3State.receipts].reverse().slice(0, 4);
  const recentEvents = [...events].reverse().slice(0, 24);
  const projectName = overview?.project_name || selectedProjectId;
  const executionStatus = overview?.l3_status ?? l3State.status;
  const canRetry = executionStatus === "BLOCKED" && l2State?.status === "RUNNING";
  const technicalBlock = overview?.attention_items.some((item) => item.kind === "l3_technical_block");
  const interruption = canRetry ? recentEvents.find(
    (event) => event.layer === "l3" &&
      ["l3_group_interrupted", "model_failure", "l3_circuit_breaker"].includes(event.kind)
  ) : null;

  const gateStateText =
    l3State.status === "RELEASED"
      ? "已封版"
      : finalReport
        ? finalReport.hard_gate_passed
          ? finalReport.release_ready
            ? "可封版"
            : "硬门通过"
          : "未通过"
        : "待终验";

  const rollbackPickFor = (task: TaskExecutionRecord): number => {
    const pick = rollbackPick[task.task_id];
    if (pick !== undefined && task.history_versions.includes(pick)) return pick;
    if (task.history_versions.includes(task.current_version)) {
      return task.current_version;
    }
    return task.history_versions.length > 0
      ? task.history_versions[task.history_versions.length - 1]
      : task.current_version;
  };

  const afterSync = async () => {
    await Promise.all([
      refreshOverview(selectedProjectId),
      refreshL2(selectedProjectId),
    ]);
  };

  const handleRunWaves = async () => {
    const next = await runAction(
      () =>
        apiClient.runL3Waves(selectedProjectId, {
          // run_until_pause 固定 true：连续推进就绪波次直至人工停靠、总终验或阻断
          run_until_pause: true,
          require_manual_review: requireManual,
        }),
      "运行波次执行失败"
    );
    if (!next) return;
    setL3State(next);
    await afterSync();
    pushToast(
      next.status === "AWAITING_MANUAL_REVIEW"
        ? "波次已暂停，等待人工实物复核"
        : `波次执行完成 · ${L3_STATUS_LABELS[next.status]}`,
      next.status === "BLOCKED" ? "warn" : "ok"
    );
  };

  const handleFinalVerify = async () => {
    const next = await runAction(
      () => apiClient.runL3FinalVerify(selectedProjectId),
      "执行总终验失败"
    );
    if (!next) return;
    setL3State(next);
    await afterSync();
    const report = next.final_report;
    pushToast(
      report
        ? `总终验完成 · ${VERDICT_TRUTH_LABELS[report.verdict_truth]} · 硬门${
            report.hard_gate_passed ? "通过" : "未通过"
          }`
        : "总终验已完成",
      report?.release_ready ? "ok" : "warn"
    );
  };

  const handleRefresh = async () => {
    await Promise.all([
      refreshL3(selectedProjectId),
      refreshL2(selectedProjectId),
      refreshOverview(selectedProjectId),
    ]);
    pushToast("已刷新执行产出状态", "info");
  };

  const handleReviewTask = async (task: TaskExecutionRecord, approved: boolean) => {
    const note = (reviewNotes[task.task_id] ?? "").trim();
    const gate = await verifyTaskCandidate(selectedProjectId, task.task_id, {
      version: task.candidate_version,
      fingerprint: task.candidate_fingerprint,
    });
    if (!gate.ok || !gate.candidate) {
      pushToast(gate.message ?? "任务候选校验失败，禁止提交人工复核", "warn");
      return;
    }
    if (!approved) {
      const ok = await confirmImpact(
        { action: "manual_reject", task_id: task.task_id },
        `退回任务重做 · ${task.title}`
      );
      if (!ok) return;
    }
    const next = await runAction(
      () =>
        apiClient.reviewL3Task(selectedProjectId, task.task_id, {
          approved,
          note: note || (approved ? "人工复核通过" : "人工退回重做"),
          candidate_version: gate.candidate!.candidate_version,
          candidate_fingerprint: gate.candidate!.candidate_fingerprint,
        }),
      approved ? "人工复核批准失败" : "人工退回失败"
    );
    if (!next) return;
    setL3State(next);
    setReviewNotes((prev) => ({ ...prev, [task.task_id]: "" }));
    await afterSync();
    pushToast(
      approved ? `已批准通过：${task.title}` : `已退回重做：${task.title}`,
      approved ? "ok" : "warn"
    );
  };

  const handleRollbackTask = async (task: TaskExecutionRecord, version: number) => {
    const ok = await confirmImpact(
      { action: "rollback_task", task_id: task.task_id },
      `回滚任务「${task.title}」至 v${version}`
    );
    if (!ok) return;
    const next = await runAction(
      () =>
        apiClient.rollbackL3Task(selectedProjectId, task.task_id, { version }),
      "版本回滚失败"
    );
    if (!next) return;
    setL3State(next);
    await afterSync();
    pushToast(`任务「${task.title}」已回滚至 v${version}`, "ok");
  };

  const handleRerunGroup = async (groupId: string) => {
    const feedback = (rerunNotes[groupId] ?? "").trim();
    const targetDisciplines = rerunDisciplines[groupId] ?? [];
    const ok = await confirmImpact(
      { action: "rerun_group", group_id: groupId },
      `重跑任务组 · ${groupId}`
    );
    if (!ok) return;
    const next = await runAction(
      () =>
        apiClient.rerunL3Group(selectedProjectId, groupId, {
          feedback,
          target_disciplines: targetDisciplines,
        }),
      "重跑任务组失败"
    );
    if (!next) return;
    setL3State(next);
    setRerunNotes((prev) => ({ ...prev, [groupId]: "" }));
    setRerunDisciplines((prev) => ({ ...prev, [groupId]: [] }));
    await afterSync();
    pushToast(
      targetDisciplines.length > 0
        ? `已重跑任务组 ${groupId}（工种：${targetDisciplines.join("、")}）`
        : `已重跑任务组 ${groupId}`,
      "ok"
    );
  };

  const handleRelease = async (approved: boolean) => {
    if (!approved) {
      const ok = await confirmImpact(
        { action: "gate_reject", rework_group_ids: reworkGroups },
        `打回指定模块返工 · ${reworkGroups.join("、") || "默认切片组"}`
      );
      if (!ok) return;
    }
    const releaseFields = {
      ...(typeof l3State.artifact_version === "number"
        ? { artifact_version: l3State.artifact_version }
        : {}),
      ...(l3State.workspace_fingerprint
        ? { workspace_fingerprint: l3State.workspace_fingerprint }
        : {}),
      ...(finalReport?.evidence_digest
        ? { evidence_digest: finalReport.evidence_digest }
        : {}),
      ...(l3State.spec_version ? { spec_version: l3State.spec_version } : {}),
    };
    const next = await runAction(
      () =>
        apiClient.decideL3Release(
          selectedProjectId,
          approved
            ? { approved: true, note: releaseNote.trim(), ...releaseFields }
            : {
                approved: false,
                rework_group_ids: reworkGroups,
                note: releaseNote.trim(),
                ...releaseFields,
              }
        ),
      approved ? "正式封版失败" : "打回返工失败"
    );
    if (!next) return;
    setL3State(next);
    setReworkGroups([]);
    setReleaseNote("");
    await afterSync();
    pushToast(
      approved ? "游戏已正式封版交付（门禁 4）" : "已打回指定模块返工",
      approved ? "ok" : "info"
    );
  };

  const handleRecovery = async (action: "reverify" | "rerun") => {
    const next = await runAction(
      () =>
        apiClient.applyRecovery(selectedProjectId, {
          action,
          note: recoveryNote.trim() || undefined,
        }),
      action === "reverify" ? "恢复校验失败" : "恢复重跑失败"
    );
    if (!next) return;
    setL3State(next);
    setRecoveryNote("");
    await afterSync();
    pushToast(
      action === "reverify" ? "已按选择重新校验保留成果" : "已按选择重跑未完成步骤",
      "ok"
    );
  };

  return (
    <div className="legacy-screen" style={{ minHeight: "100%" }}>
      {impactDialog}
      <main>
        <header className="screen-header">
          <div className="screen-brand">
            <span className="screen-suit" aria-hidden="true">
              ✦
            </span>
            <div>
              <h1>执行产出</h1>
              <div className="sub">
                {projectName} · {technicalBlock ? "技术阻塞" : canRetry ? L3_STATUS_LABELS.BLOCKED : L3_STATUS_LABELS[l3State.status]}
                {l3State.engine_id ? ` · 引擎 ${l3State.engine_id}` : ""}
                {` · 修订 r${l3State.revision}`}
                {l3State.released_at
                  ? ` · 封版 ${formatTimeShort(l3State.released_at)}`
                  : ""}
              </div>
            </div>
          </div>
          <div className="screen-controls" style={{ flexWrap: "wrap" }}>
            <label
              title="run_until_pause 固定开启：连续推进就绪波次直至人工停靠、总终验或阻断"
              style={{
                display: "inline-flex",
                alignItems: "center",
                gap: 6,
                fontSize: 12,
                color: "var(--text-sub)",
                cursor: "pointer",
              }}
            >
              <input
                type="checkbox"
                checked={requireManual}
                onChange={(e) => setRequireManual(e.target.checked)}
                style={{
                  width: 14,
                  height: 14,
                  padding: 0,
                  margin: 0,
                  accentColor: "var(--gold)",
                  cursor: "pointer",
                }}
              />
              产出后人工复核实物
            </label>
            <button
              type="button"
              className="primary-btn btn-xs"
              disabled={isBusy}
              onClick={technicalBlock ? reopenAllAttentionItems : () => void handleRunWaves()}
            >
              {technicalBlock ? "查看阻塞与重试" : canRetry ? "重试未完成波次" : "运行就绪波次"}
            </button>
            <button
              type="button"
              className="quiet-btn btn-xs"
              disabled={isBusy}
              onClick={() => void handleFinalVerify()}
            >
              运行总终验硬门
            </button>
            <button
              type="button"
              className="quiet-btn btn-xs"
              disabled={isBusy}
              onClick={() => void handleRefresh()}
            >
              ↻ 刷新
            </button>
            <a
              className="quiet-btn btn-xs"
              href={`/screen?project=${encodeURIComponent(selectedProjectId)}`}
              target="_blank"
              rel="noopener noreferrer"
              style={{ textDecoration: "none" }}
            >
              进度大屏 ↗
            </a>
          </div>
        </header>

        {canRetry && (
          <div className="err-banner" role="status">
            {interruption?.message || "上一次执行已中断。"} 已合流切片可继续使用。
          </div>
        )}

        {l3State.stale_reason && (
          <div className="err-banner" role="status">
            当前产物已失效：{l3State.stale_reason}
          </div>
        )}

        {l3State.recovery && (
          <section className="screen-card" role="status" aria-label="执行恢复">
            <h2>
              <span>执行恢复</span>
              <small>
                {l3State.recovery.status === "interrupted"
                  ? "上次执行被中断"
                  : l3State.recovery.status === "recovering"
                  ? "正在恢复"
                  : "已恢复"}
              </small>
            </h2>
            <div className="chips" style={{ marginTop: 0 }}>
              <span
                className={`chip ${
                  l3State.recovery.status === "recovered" ? "done" : "pend"
                }`.trim()}
              >
                {l3State.recovery.status === "interrupted"
                  ? "中断待处理"
                  : l3State.recovery.status === "recovering"
                  ? "恢复中"
                  : "恢复完成"}
              </span>
              {l3State.recovery.requires_human_choice &&
                l3State.recovery.status !== "recovered" && (
                  <span className="chip pend">需人工选择恢复方式</span>
                )}
              {typeof l3State.recovery.kept_artifact_version === "number" && (
                <span className="chip">
                  保留版本 v{l3State.recovery.kept_artifact_version}
                </span>
              )}
              {l3State.recovery.resolved_action && (
                <span className="chip">
                  已选处理：
                  {l3State.recovery.resolved_action === "reverify"
                    ? "重新校验"
                    : l3State.recovery.resolved_action === "rerun"
                    ? "重跑"
                    : l3State.recovery.resolved_action}
                </span>
              )}
            </div>
            {l3State.recovery.reason && (
              <div className="sub">中断原因：{l3State.recovery.reason}</div>
            )}
            {l3State.recovery.incomplete_step && (
              <div className="sub">
                未完成步骤：{l3State.recovery.incomplete_step}
              </div>
            )}
            {l3State.recovery.preserved &&
              l3State.recovery.preserved.length > 0 && (
                <div className="sub">
                  保留成果：{l3State.recovery.preserved.join("、")}
                </div>
              )}
            {l3State.recovery.invalidated &&
              l3State.recovery.invalidated.length > 0 && (
                <div className="sub">
                  失效项：{l3State.recovery.invalidated.join("、")}
                </div>
              )}
            {l3State.recovery.resolved_at && (
              <div className="sub">
                恢复处理时间：{l3State.recovery.resolved_at}
              </div>
            )}
            {l3State.recovery.requires_human_choice &&
              l3State.recovery.status !== "recovered" && (
                <div className="exec-actions">
                  <div
                    className="exec-feedback"
                    style={{ flex: "1 1 100%", width: "auto" }}
                  >
                    <input
                      type="text"
                      value={recoveryNote}
                      onChange={(e) => setRecoveryNote(e.target.value)}
                      placeholder="恢复备注（可选）…"
                    />
                  </div>
                  <span>
                    重新校验：核对保留成果并补跑校验，不重做已完成产出；重跑：重跑未完成步骤。
                  </span>
                  <button
                    type="button"
                    className="quiet-btn btn-xs"
                    disabled={isBusy}
                    onClick={() => void handleRecovery("reverify")}
                  >
                    ↻ 重新校验保留成果（reverify）
                  </button>
                  <button
                    type="button"
                    className="quiet-btn danger-outline btn-xs"
                    disabled={isBusy}
                    onClick={() => void handleRecovery("rerun")}
                  >
                    ↻ 重跑未完成步骤（rerun）
                  </button>
                </div>
              )}
          </section>
        )}

        <div className="stats" id="stats">
          <div className="stat">
            <b>
              {doneTaskCount} / {taskList.length}
            </b>
            <span>已通过 / 总任务</span>
          </div>
          <div className="stat">
            <b>
              {mergedGroupCount} / {totalGroupCount}
            </b>
            <span>已合流组</span>
          </div>
          <div className="stat">
            <b>{awaitingTasks.length}</b>
            <span>待人工审阅</span>
          </div>
          <div className="stat">
            <b>{gateStateText}</b>
            <span>最终硬门 / 封版状态</span>
          </div>
          <div className="stat">
            <b>{(overview?.elapsed_minutes ?? 0).toFixed(1)}m</b>
            <span>
              已耗时 / 预算 {overview?.time_budget_minutes ?? "—"}m
            </span>
          </div>
        </div>

        {l3State.status === "READY" && l3State.receipts.length === 0 && (
          <section
            className="screen-card"
            style={{
              borderColor: "var(--gold-border)",
              display: "flex",
              alignItems: "center",
              justifyContent: "space-between",
              gap: 14,
              flexWrap: "wrap",
            }}
          >
            <div>
              <h2 style={{ marginBottom: 4 }}>
                ✦ 垂直切片排期已放行，随时可以开工产出
              </h2>
              <div className="sub">
                共 {totalGroupCount} 个切片组已就绪；点击右侧按钮启动连续波次执行（自动完成脚手架、核心逻辑、资产合成、接缝校验与无头运行硬门）。
              </div>
            </div>
            <button
              type="button"
              className="primary-btn"
              disabled={isBusy}
              onClick={() => void handleRunWaves()}
            >
              ▶ 立即运行就绪波次
            </button>
          </section>
        )}

        <PreviewDock
          key={selectedProjectId}
          projectId={selectedProjectId}
          previewReady={l3State.preview_ready}
          previewUrl={l3State.preview_url}
          previewKey={l3State.preview_key}
          tasks={l3State.tasks}
        />

        <div className="cols">
          <section className="screen-card">
            <h2>
              正在制作 <small>{runningTasks.length} 项</small>
            </h2>
            <div id="working">
              {runningTasks.length === 0 ? (
                <div className="empty">暂无正在制作的任务</div>
              ) : (
                runningTasks.map((task) => (
                  <div key={task.task_id} className="row">
                    <div>
                      <span>{task.title}</span>
                      <span className="row-meta">
                        {task.task_id} ·{" "}
                        {DISCIPLINE_LABELS[task.discipline] || task.discipline} · 组{" "}
                        {task.group_id} · 模型 {task.model_used || "0-Token"}
                      </span>
                    </div>
                    <span className="tag">制作中</span>
                  </div>
                ))
              )}
            </div>
          </section>

          <section className="screen-card">
            <h2>
              待人工审批 <small>{awaitingTasks.length} 项</small>
            </h2>
            <div id="pending">
              {awaitingTasks.length === 0 ? (
                <div className="empty">暂无待批，当前无需人工介入</div>
              ) : (
                awaitingTasks.map((task) => (
                  <div
                    key={task.task_id}
                    className="row"
                    style={{ flexDirection: "column", alignItems: "stretch", gap: 8 }}
                  >
                    <div
                      style={{
                        display: "flex",
                        justifyContent: "space-between",
                        alignItems: "center",
                        gap: 10,
                      }}
                    >
                      <div>
                        <span>{task.title}</span>
                        <span className="row-meta">
                          {task.task_id} ·{" "}
                          {DISCIPLINE_LABELS[task.discipline] || task.discipline} · 组{" "}
                          {task.group_id}
                        </span>
                      </div>
                      <span className="tag hot">待人工审阅</span>
                    </div>
                    {task.last_feedback && (
                      <div className="sub">反馈：{task.last_feedback}</div>
                    )}
                    <CandidateSnapshotInfo task={task} />
                    <L3ReviewControls
                      note={reviewNotes[task.task_id] ?? ""}
                      onNoteChange={(value) =>
                        setReviewNotes((prev) => ({ ...prev, [task.task_id]: value }))
                      }
                      onApprove={() => void handleReviewTask(task, true)}
                      onReject={() => void handleReviewTask(task, false)}
                      disabled={isBusy}
                    />
                  </div>
                ))
              )}
            </div>
          </section>

          <section className="screen-card">
            <h2>
              自动校验 / 最终报告摘要{" "}
              <small>{l3State.receipts.length} 份回执</small>
            </h2>
            <div id="auto">
              {latestReceipts.length === 0 && !finalReport ? (
                <div className="empty">尚无自动校验结果</div>
              ) : (
                <>
                  {finalReport && (
                    <>
                      <div className="row">
                        <div>
                          <span>
                            验收真相 · {VERDICT_TRUTH_LABELS[finalReport.verdict_truth]}
                          </span>
                          <span className="row-meta">
                            终验于 {formatTimeShort(finalReport.verified_at) || "—"}
                          </span>
                        </div>
                        <span
                          className={`tag ${
                            finalReport.verdict_truth === "real"
                              ? "ok"
                              : finalReport.verdict_truth === "mock"
                                ? "hot"
                                : "dim"
                          }`}
                        >
                          {finalReport.verdict_truth === "real"
                            ? "真实实测"
                            : finalReport.verdict_truth === "mock"
                              ? "Mock 模拟"
                              : "尚未验证"}
                        </span>
                      </div>
                      <div className="row">
                        <div>
                          <span>硬门 · 构建与真实运行检查</span>
                          <span className="row-meta">
                            通过{" "}
                            {finalReport.build_checks.filter((ck) => ck.passed).length}/
                            {finalReport.build_checks.length} 项
                          </span>
                        </div>
                        <span
                          className={`tag ${finalReport.hard_gate_passed ? "ok" : "hot"}`}
                        >
                          {finalReport.hard_gate_passed ? "已通过" : "未通过"}
                        </span>
                      </div>
                      <div className="row">
                        <div>
                          <span>独立终验 QA</span>
                          <span className="row-meta">
                            {finalReport.independent_qa_passed
                              ? "独立终验通过"
                              : "独立终验未通过"}{" "}
                            · {finalReport.release_ready ? "可试玩封版" : "暂不可封版"}
                          </span>
                        </div>
                        <span
                          className={`tag ${
                            finalReport.independent_qa_passed ? "ok" : "hot"
                          }`}
                        >
                          {finalReport.independent_qa_passed ? "通过" : "未通过"}
                        </span>
                      </div>
                    </>
                  )}
                  {latestReceipts.map((receipt) => {
                    const checkOk =
                      receipt.merged &&
                      !receipt.circuit_breaker_tripped &&
                      (receipt.seam_check ? receipt.seam_check.passed : true);
                    return (
                      <div
                        key={`${receipt.group_id}-${receipt.snapshot_version}`}
                        className="row"
                      >
                        <div>
                          <span>合流回执 · {receipt.group_id}</span>
                          <span className="row-meta">
                            Wave {receipt.wave_index} · 实测{" "}
                            {receipt.actual_minutes.toFixed(1)}m · 机械检查{" "}
                            {receipt.mechanical_checks.filter((ck) => ck.passed).length}/
                            {receipt.mechanical_checks.length}
                            {receipt.independent_qa
                              ? ` · 独立审校 ${
                                  receipt.independent_qa.passed ? "通过" : "未通过"
                                }`
                              : ""}
                          </span>
                        </div>
                        <span className={`tag ${checkOk ? "ok" : "hot"}`}>
                          {checkOk ? "自动校验通过" : "待修正"}
                        </span>
                      </div>
                    );
                  })}
                </>
              )}
            </div>
          </section>
        </div>

        <div className="groups" id="screen-groups">
          {groups.length === 0 ? (
            <section className="screen-card">
              <h2>
                <span>执行任务组</span>
                <small>0 组</small>
              </h2>
              <div className="empty">
                尚无执行组与任务记录。若项目已就绪，请点击顶部「运行就绪波次」开始产出。
              </div>
            </section>
          ) : (
            groups.map((group) => {
              const latestReceipt =
                group.receipts.length > 0
                  ? group.receipts[group.receipts.length - 1]
                  : null;
              const doneTasks = group.tasks.filter((task) =>
                taskPassed(task.status)
              ).length;
              const totalTasks = group.tasks.length;
              const pct = latestReceipt?.merged
                ? 100
                : totalTasks > 0
                  ? Math.round((doneTasks / totalTasks) * 100)
                  : group.node?.status === "merged"
                    ? 100
                    : 0;
              const running = group.tasks.some((task) => task.status === "running");
              const blocked = group.tasks.some((task) => task.status === "blocked");
              const statusLabel = running
                ? "制作中"
                : blocked
                ? "阻断"
                : latestReceipt?.merged
                ? "已原子合流"
                : group.node
                  ? NODE_STATUS_LABELS[group.node.status]
                  : latestReceipt
                    ? "已生成回执"
                    : "待执行";

              return (
                <section key={group.groupId} className="screen-card">
                  <h2>
                    <span>{group.title}</span>
                    <small>{group.groupId}</small>
                  </h2>
                  <div className="sub">
                    {statusLabel} · Wave {group.waveIndex}
                    {group.node ? ` · ${NODE_KIND_LABELS[group.node.kind]}` : ""}
                    {group.receipts.length > 1
                      ? ` · 回执 ${group.receipts.length} 次`
                      : ""}
                    {` · 已通过 ${doneTasks}/${totalTasks} (${pct}%)`}
                  </div>
                  <div className={`bar${pct === 100 ? " is-ok" : ""}`}>
                    <i style={{ width: `${pct}%` }} />
                  </div>
                  <div className="chips">
                    {group.tasks.length === 0 ? (
                      <span className="chip">
                        {group.node
                          ? `${NODE_KIND_LABELS[group.node.kind]} · ${
                              NODE_STATUS_LABELS[group.node.status]
                            }`
                          : "尚无任务记录"}
                      </span>
                    ) : (
                      group.tasks.map((task) => (
                        <span
                          key={task.task_id}
                          className={`chip ${taskChipClass(task.status)}`.trim()}
                          title={`${
                            DISCIPLINE_LABELS[task.discipline] || task.discipline
                          } · 模型 ${task.model_used || "0-Token"}`}
                        >
                          {task.title} · {TASK_STATUS_LABELS[task.status]}
                          {task.current_version > 0 ? ` v${task.current_version}` : ""}
                        </span>
                      ))
                    )}
                  </div>

                  {latestReceipt && (
                    <>
                      <div className="sub" style={{ marginTop: 10 }}>
                        实测 {latestReceipt.actual_minutes.toFixed(1)}m · 合流快照 v
                        {latestReceipt.snapshot_version} · 产出{" "}
                        {latestReceipt.produced_files.length} 文件
                        {latestReceipt.preview_ready ? " · 试玩已就绪" : ""}
                      </div>
                      <div className="chips">
                        <span
                          className={`chip ${
                            latestReceipt.seam_check
                              ? latestReceipt.seam_check.passed
                                ? "done"
                                : "pend"
                              : ""
                          }`.trim()}
                        >
                          接缝校验{" "}
                          {latestReceipt.seam_check
                            ? latestReceipt.seam_check.passed
                              ? "通过"
                              : "失配"
                            : "未记录"}
                          {latestReceipt.seam_check
                            ? ` · 检查 ${latestReceipt.seam_check.checked_exports} 项`
                            : ""}
                        </span>
                        <span
                          className={`chip ${
                            latestReceipt.mechanical_checks.length === 0
                              ? ""
                              : latestReceipt.mechanical_checks.every((ck) => ck.passed)
                                ? "done"
                                : "pend"
                          }`.trim()}
                        >
                          机械检查{" "}
                          {
                            latestReceipt.mechanical_checks.filter((ck) => ck.passed)
                              .length
                          }
                          /{latestReceipt.mechanical_checks.length}
                        </span>
                        {latestReceipt.independent_qa && (
                          <span
                            className={`chip ${
                              latestReceipt.independent_qa.passed ? "done" : "pend"
                            }`}
                          >
                            独立审校{" "}
                            {latestReceipt.independent_qa.passed ? "通过" : "未通过"}
                            {latestReceipt.independent_qa.cross_family_verified
                              ? " · 跨家族已校验"
                              : ""}
                          </span>
                        )}
                        {latestReceipt.circuit_breaker_tripped && (
                          <span className="chip pend">同错熔断</span>
                        )}
                        {latestReceipt.technical_block === "retry_exhausted" && (
                          <span className="chip pend">返工耗尽</span>
                        )}
                        {latestReceipt.technical_block === "acceptance_review_required" && (
                          <span className="chip pend">待复核</span>
                        )}
                        {latestReceipt.technical_block === "merge_rejected" && (
                          <span className="chip pend">合流前校验未通过</span>
                        )}
                      </div>
                      {latestReceipt.seam_check?.detail && (
                        <div className="sub">
                          接缝详情：{latestReceipt.seam_check.detail}
                        </div>
                      )}
                      {latestReceipt.independent_qa?.summary && (
                        <div className="sub" style={{ fontFamily: "var(--font-sans)" }}>
                          独立审校（{latestReceipt.independent_qa.reviewer_model_id} /{" "}
                          {latestReceipt.independent_qa.reviewer_family}）：
                          {latestReceipt.independent_qa.summary}
                        </div>
                      )}
                      {latestReceipt.error_summary && (
                        <div className="sub" style={{ color: "#efb1a3" }}>
                          合流错误：{latestReceipt.error_summary}
                        </div>
                      )}
                      {latestReceipt.independent_qa?.warnings?.map((warning, index) => (
                        <div className="sub" key={index}>审校提示 · {warning}</div>
                      ))}
                      {latestReceipt.failed_candidate_id && (
                        <div className="sub">已保存失败候选 {latestReceipt.failed_candidate_id}</div>
                      )}
                    </>
                  )}

                  {group.tasks.length > 0 && (
                    <div style={{ marginTop: 10 }}>
                      {group.tasks.map((task) => (
                        <div
                          key={task.task_id}
                          className="row"
                          style={{
                            flexDirection: "column",
                            alignItems: "stretch",
                            gap: 8,
                          }}
                        >
                          <div
                            style={{
                              display: "flex",
                              justifyContent: "space-between",
                              alignItems: "center",
                              gap: 10,
                            }}
                          >
                            <div>
                              <span>{task.title}</span>
                              <span className="row-meta">
                                {task.task_id} ·{" "}
                                {DISCIPLINE_LABELS[task.discipline] ||
                                  task.discipline}{" "}
                                · 模型 {task.model_used || "0-Token"} · v
                                {task.current_version}
                                {task.rework_count > 0
                                  ? ` · 返工 ${task.rework_count} 次`
                                  : ""}
                              </span>
                            </div>
                            <span className={`tag ${taskTagClass(task.status)}`.trim()}>
                              {TASK_STATUS_LABELS[task.status]}
                            </span>
                          </div>
                          {task.last_feedback && (
                            <div className="sub">反馈：{task.last_feedback}</div>
                          )}
                          {task.manual_review_note && (
                            <div className="sub">
                              人工复核备注：{task.manual_review_note}
                            </div>
                          )}
                          <CandidateSnapshotInfo task={task} />
                          {task.status === "awaiting_manual_review" && (
                            <L3ReviewControls
                              note={reviewNotes[task.task_id] ?? ""}
                              onNoteChange={(value) =>
                                setReviewNotes((prev) => ({
                                  ...prev,
                                  [task.task_id]: value,
                                }))
                              }
                              onApprove={() => void handleReviewTask(task, true)}
                              onReject={() => void handleReviewTask(task, false)}
                              disabled={isBusy}
                            />
                          )}
                          {task.history_versions.length > 0 && (
                            <L3RollbackControls
                              task={task}
                              selectedVersion={rollbackPickFor(task)}
                              onSelectVersion={(version) =>
                                setRollbackPick((prev) => ({
                                  ...prev,
                                  [task.task_id]: version,
                                }))
                              }
                              onRollback={() =>
                                void handleRollbackTask(task, rollbackPickFor(task))
                              }
                              disabled={isBusy}
                            />
                          )}
                        </div>
                      ))}
                    </div>
                  )}

                  <div className="exec-actions" style={{ marginTop: 10 }}>
                    <div
                      className="exec-feedback"
                      style={{ flex: "1 1 100%", width: "auto" }}
                    >
                      <input
                        type="text"
                        value={rerunNotes[group.groupId] ?? ""}
                        onChange={(e) =>
                          setRerunNotes((prev) => ({
                            ...prev,
                            [group.groupId]: e.target.value,
                          }))
                        }
                        placeholder="重跑本组反馈（可选）…"
                        aria-label={`重跑任务组 ${group.title} 的反馈`}
                      />
                    </div>
                    <span>目标工种（不选则整组重跑）：</span>
                    <div className="chips" style={{ marginTop: 0, width: "100%" }}>
                      {RERUN_DISCIPLINE_OPTIONS.map((discipline) => {
                        const selected = (rerunDisciplines[group.groupId] ?? []).includes(
                          discipline
                        );
                        return (
                          <label
                            key={discipline}
                            className="gov-check-row chip"
                            style={{ cursor: "pointer" }}
                          >
                            <input
                              type="checkbox"
                              checked={selected}
                              onChange={() =>
                                setRerunDisciplines((prev) => {
                                  const current = prev[group.groupId] ?? [];
                                  return {
                                    ...prev,
                                    [group.groupId]: selected
                                      ? current.filter((item) => item !== discipline)
                                      : [...current, discipline],
                                  };
                                })
                              }
                              style={{
                                width: 13,
                                height: 13,
                                padding: 0,
                                margin: 0,
                                accentColor: "var(--gold)",
                              }}
                            />
                            <span>
                              {DISCIPLINE_LABELS[discipline] || discipline}
                            </span>
                          </label>
                        );
                      })}
                    </div>
                    <button
                      type="button"
                      className="quiet-btn btn-xs"
                      disabled={isBusy}
                      onClick={() => void handleRerunGroup(group.groupId)}
                    >
                      ↻ 重跑本组
                    </button>
                  </div>
                </section>
              );
            })
          )}
        </div>

        <section className="screen-card" aria-label="总终验与诚实真相报告">
          <h2>
            <span>总终验与诚实真相报告</span>
            <small>
              {finalReport
                ? `终验时间 ${formatTimeShort(finalReport.verified_at) || "—"}`
                : "尚未执行总终验"}
            </small>
          </h2>
          {!finalReport ? (
            <div className="empty">
              尚未运行总终验硬门。点击顶部「运行总终验硬门」生成真实引擎实测报告。
            </div>
          ) : (
            <>
              <div className="chips" style={{ marginTop: 0 }}>
                <span
                  className={`chip ${
                    finalReport.verdict_truth === "real"
                      ? "done"
                      : finalReport.verdict_truth === "mock"
                        ? "pend"
                        : ""
                  }`.trim()}
                >
                  验收真相 · {VERDICT_TRUTH_LABELS[finalReport.verdict_truth]}
                </span>
                <span className={`chip ${finalReport.hard_gate_passed ? "done" : "pend"}`}>
                  硬门 {finalReport.hard_gate_passed ? "通过" : "未通过"}
                </span>
                <span
                  className={`chip ${
                    finalReport.independent_qa_passed ? "done" : "pend"
                  }`}
                >
                  独立终验 {finalReport.independent_qa_passed ? "通过" : "未通过"}
                </span>
                <span className={`chip ${finalReport.release_ready ? "done" : "pend"}`}>
                  {finalReport.release_ready ? "可试玩封版" : "暂不可封版"}
                </span>
              </div>
              {finalReport.qa_summary && (
                <p className="exec-note" style={{ marginTop: 10 }}>
                  {finalReport.qa_summary}
                </p>
              )}
              {finalReport.build_checks.length > 0 && (
                <div style={{ marginTop: 10 }}>
                  {finalReport.build_checks.map((ck) => (
                    <div key={ck.name} className="row">
                      <div>
                        <span>{ck.name}</span>
                        <span className="row-meta">{ck.detail}</span>
                      </div>
                      <span className={`tag ${ck.passed ? "ok" : "hot"}`}>
                        {ck.passed ? "✓ 通过" : "✕ 失败"}
                      </span>
                    </div>
                  ))}
                </div>
              )}
              {finalReport.blocking_issues.length > 0 ? (
                <div style={{ marginTop: 10 }}>
                  {finalReport.blocking_issues.map((issue, idx) => (
                    <div key={`${idx}-${issue}`} className="row">
                      <div>
                        <span>{issue}</span>
                        <span className="row-meta">阻断项</span>
                      </div>
                      <span className="tag hot">阻断</span>
                    </div>
                  ))}
                </div>
              ) : (
                <div className="sub" style={{ marginTop: 10 }}>
                  阻断项：无
                </div>
              )}
            </>
          )}
        </section>

        <section className="screen-card" aria-label="门禁 4 试玩封版与打回返工">
          <h2>
            <span>门禁 4 · 试玩确认与封版</span>
            <small>
              {l3State.status === "RELEASED"
                ? "已正式封版交付"
                : "人工试玩后可封版或打回指定模块"}
            </small>
          </h2>
          {l3State.status === "RELEASED" ? (
            <>
              <div className="chips" style={{ marginTop: 0 }}>
                <span className="chip done">已正式封版</span>
                {l3State.released_at && (
                  <span className="chip">
                    封版时间 {formatTimeShort(l3State.released_at)}
                  </span>
                )}
              </div>
              {l3State.release_note && (
                <div className="sub" style={{ marginTop: 10 }}>
                  封版备注：{l3State.release_note}
                </div>
              )}
            </>
          ) : (
            <>
              <div className="sub" style={{ marginTop: 0 }}>
                选择要打回返工的模块（留空则后端默认打回切片组），填写备注后执行门禁 4 决策。
              </div>
              {l2State && l2State.nodes.length > 0 && (
                <div className="chips">
                  {l2State.nodes.map((node) => {
                    const checked = reworkGroups.includes(node.node_id);
                    return (
                      <label
                        key={node.node_id}
                        className="gov-check-row chip"
                        style={{ cursor: "pointer" }}
                      >
                        <input
                          type="checkbox"
                          checked={checked}
                          onChange={() =>
                            setReworkGroups((prev) =>
                              checked
                                ? prev.filter((id) => id !== node.node_id)
                                : [...prev, node.node_id]
                            )
                          }
                          style={{
                            width: 13,
                            height: 13,
                            padding: 0,
                            margin: 0,
                            accentColor: "var(--gold)",
                          }}
                        />
                        <span>{node.title}</span>
                        <span
                          className="row-meta"
                          style={{ display: "inline", marginTop: 0 }}
                        >
                          {NODE_STATUS_LABELS[node.status]}
                        </span>
                      </label>
                    );
                  })}
                </div>
              )}
              <div
                style={{
                  display: "flex",
                  flexWrap: "wrap",
                  alignItems: "center",
                  gap: 10,
                  marginTop: 12,
                }}
              >
                <input
                  type="text"
                  value={releaseNote}
                  onChange={(e) => setReleaseNote(e.target.value)}
                  placeholder="门禁 4 试玩封版或打回返工备注…"
                  style={{ flex: "1 1 260px", minWidth: 220 }}
                />
                <button
                  type="button"
                  className="quiet-btn danger-outline btn-xs"
                  disabled={isBusy || reworkGroups.length === 0}
                  onClick={() => void handleRelease(false)}
                >
                  打回指定模块
                </button>
                <button
                  type="button"
                  className="primary-btn btn-xs"
                  disabled={isBusy}
                  onClick={() => void handleRelease(true)}
                >
                  试玩确认 · 正式封版
                </button>
              </div>
            </>
          )}
        </section>

        <section className="screen-card" aria-label="执行层最近动态">
          <h2>
            <span>最近动态</span>
            <small>{recentEvents.length} 条</small>
          </h2>
          <div id="events">
            {recentEvents.length === 0 ? (
              <div className="empty">暂无动态</div>
            ) : (
              recentEvents.map((ev) => (
                <div key={ev.event_id} className="ev">
                  <div>
                    <span className="ev-seq">#{ev.event_id}</span>
                    <span>{ev.title}</span>
                    {ev.message && (
                      <span
                        className="row-meta"
                        style={{ display: "inline", marginLeft: 6 }}
                      >
                        {ev.message.length > 80 ? `${ev.message.slice(0, 80)}…` : ev.message}
                      </span>
                    )}
                  </div>
                  <span className="ev-group">
                    {ev.actor || ev.layer.toUpperCase()} ·{" "}
                    {formatTimeShort(ev.created_at)}
                  </span>
                </div>
              ))
            )}
          </div>
        </section>
      </main>
    </div>
  );
}
