import { useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { apiClient } from "../api/client";
import type {
  AdjudicationOption,
  BuildVerifyResult,
  EngineCatalogItem,
  L2OpenAdjudicationRequest,
  SliceInspectMode,
  TaskGraphNode,
} from "../api/types";
import { AdjudicationForm } from "../components/l2/AdjudicationForm";
import { DeltaView } from "../components/l2/DeltaView";
import { GanttView } from "../components/l2/GanttView";
import { GovernanceView } from "../components/l2/GovernanceView";
import { SideGates } from "../components/l2/SideGates";
import { TaskDetailPanel } from "../components/l2/TaskDetailPanel";
import { WorkflowDag } from "../components/l2/WorkflowDag";
import { useImpactConfirm } from "../components/ImpactConfirm";
import {
  engineLabel,
  formatAdjudicationError,
  formatDeltaMinutes,
  formatHours,
  formatMin,
  l2StatusLabelOf,
} from "../components/l2/l2Helpers";
import { useWorkspace } from "../state/WorkspaceContext";
import {
  ADJUDICATION_TRIGGER_LABELS,
  L1_STAGE_LABELS,
} from "../utils/labels";

type MainTab = "dag" | "gantt" | "delta" | "governance";
type SideTab = "task" | "gates";

const MAIN_TABS: [MainTab, string][] = [
  ["dag", "制作流程"],
  ["gantt", "排期进度"],
  ["delta", "版本变更"],
  ["governance", "契约与治理"],
];

export function L2View() {
  const {
    selectedProjectId,
    projects,
    selectProject,
    overview,
    l1State,
    l2State,
    l3State,
    setL2State,
    setActiveLayer,
    refreshOverview,
    refreshL2,
    refreshL3,
    runAction,
    pushToast,
    isBusy,
  } = useWorkspace();

  const [engines, setEngines] = useState<EngineCatalogItem[]>([]);
  const [chosenEngine, setChosenEngine] = useState("");
  const [activeTab, setActiveTab] = useState<MainTab>("dag");
  const [sideTab, setSideTab] = useState<SideTab>("task");
  const [selectedNodeId, setSelectedNodeId] = useState("");
  const [warningsOpen, setWarningsOpen] = useState(false);
  const [gate2Mode, setGate2Mode] = useState<SliceInspectMode>("dock_on_highlight");
  const [gate2AutoApprove, setGate2AutoApprove] = useState(false);
  const [gate2PreviewOpen, setGate2PreviewOpen] = useState(false);
  const [smokeResult, setSmokeResult] = useState<BuildVerifyResult | null>(null);
  const [adjModalOpen, setAdjModalOpen] = useState(false);
  const { confirmImpact, dialog: impactDialog } = useImpactConfirm(selectedProjectId);

  const kpiStripRef = useRef<HTMLElement | null>(null);
  const busy = isBusy;

  // In-studio legacy CSS hides .kpi-strip with !important; the customized L2 screen
  // keeps the three KPI cards visible, so override with an inline important rule.
  useEffect(() => {
    const el = kpiStripRef.current;
    if (el) el.style.setProperty("display", "grid", "important");
  }, []);

  useEffect(() => {
    let cancelled = false;
    apiClient
      .listEngines()
      .then((res) => {
        if (!cancelled) setEngines(res.engines);
      })
      .catch(() => {});
    return () => {
      cancelled = true;
    };
  }, []);

  useEffect(() => {
    if (l2State?.selected_engine) {
      setChosenEngine(l2State.selected_engine);
      return;
    }
    setChosenEngine((prev) => prev || engines[0]?.manifest.plugin_id || "");
  }, [engines, l2State?.selected_engine]);

  // Reset view-local state when switching project
  useEffect(() => {
    setActiveTab("dag");
    setSideTab("task");
    setSelectedNodeId("");
    setWarningsOpen(false);
    setGate2PreviewOpen(false);
    setGate2AutoApprove(false);
    setSmokeResult(null);
    setAdjModalOpen(false);
  }, [selectedProjectId]);

  // Keep gate-2 controls in sync with backend inspect mode / status transitions
  useEffect(() => {
    if (l2State) setGate2Mode(l2State.slice_inspect_mode);
    setGate2AutoApprove(false);
    setGate2PreviewOpen(false);
  }, [l2State?.status, l2State?.slice_inspect_mode, selectedProjectId]);

  useEffect(() => {
    if (
      selectedNodeId &&
      l2State &&
      !l2State.nodes.some((n) => n.node_id === selectedNodeId)
    ) {
      setSelectedNodeId("");
    }
  }, [l2State, selectedNodeId]);

  const status = l2State?.status ?? "IDLE";
  const executionRunning = overview?.active_job?.layer === "l3";
  const executionBlocked = !executionRunning && (overview?.l3_status ?? l3State?.status) === "BLOCKED";
  const taskStatus = executionRunning ? "running" : executionBlocked ? "blocked" : null;
  const nodes = useMemo<TaskGraphNode[]>(() => {
    const planned = l2State?.nodes ?? [];
    if (!taskStatus) return planned;
    const affected = new Set(
      Object.values(l3State?.tasks ?? {})
        .filter((task) => task.status === taskStatus)
        .map((task) => task.group_id)
    );
    return planned.map((node) =>
      (node.status === "ready" || node.status === "dirty") && affected.has(node.node_id)
        ? { ...node, status: taskStatus }
        : node
    );
  }, [l2State?.nodes, l3State?.tasks, taskStatus]);
  const edges = useMemo(() => l2State?.edges ?? [], [l2State]);
  const schedule = l2State?.schedule ?? null;
  const openCases = useMemo(
    () => (l2State?.adjudication_cases ?? []).filter((c) => c.status === "open"),
    [l2State]
  );
  const awaitingSlices = useMemo(
    () => nodes.filter((n) => n.status === "awaiting_inspect"),
    [nodes]
  );
  const scenarios = l2State?.acceptance_scenarios ?? [];
  const scenariosLength = scenarios.length;

  const activeNodes = nodes.filter((n) => n.status !== "cut");
  const mergedCount = activeNodes.filter((n) => n.status === "merged").length;
  const totalNodes = activeNodes.length;
  const overallPct =
    status === "RELEASED"
      ? 100
      : totalNodes > 0
        ? Math.round((mergedCount / totalNodes) * 100)
        : 0;
  const criticalNodes = activeNodes.filter((n) => n.is_critical);
  const cpTarget = criticalNodes.length > 0 ? criticalNodes : activeNodes;
  const cpMerged = cpTarget.filter((n) => n.status === "merged").length;
  const cpPct =
    status === "RELEASED"
      ? 100
      : cpTarget.length > 0
        ? Math.round((cpMerged / cpTarget.length) * 100)
        : overallPct;
  const totalWorkMinutes = nodes.reduce((sum, n) => sum + n.est_minutes, 0);

  const gate1Open = status === "AWAITING_ENGINE";
  const gate2Open = status === "AWAITING_PLAN_APPROVAL";
  const gate4Open = status === "AWAITING_RELEASE";
  const pendingGates =
    (gate1Open ? 1 : 0) +
    (gate2Open ? 1 : 0) +
    awaitingSlices.length +
    openCases.length +
    (gate4Open ? 1 : 0);
  const govPendingCount =
    openCases.length +
    awaitingSlices.length +
    (schedule?.over_budget ? 1 : 0) +
    (smokeResult && !smokeResult.passed ? 1 : 0);

  const projectName =
    overview?.project_name ||
    projects.find((p) => p.project_id === selectedProjectId)?.project_name ||
    selectedProjectId ||
    "未选择项目";
  const specVersion = l2State?.spec_version || "—";
  const engineText = engineLabel(l2State?.selected_engine || chosenEngine, engines);
  const modeLabel =
    (l2State?.slice_inspect_mode ?? "dock_on_highlight") === "dock_on_highlight"
      ? "亮点切片停靠"
      : "免检直通";
  const technicalBlock = overview?.attention_items.some((item) => item.kind === "l3_technical_block");
  const executionLabel = executionRunning ? "执行中" : technicalBlock ? "技术阻塞" : executionBlocked ? "执行已中断" : "待执行";
  const statePillLabel = status === "RUNNING"
    ? executionLabel
    : l2State ? l2StatusLabelOf(status) : "待启动";

  const warnings = useMemo(() => {
    const list: string[] = [];
    if (!l2State) return list;
    if (l2State.engine_detection_note) list.push(l2State.engine_detection_note);
    for (const n of l2State.handshake_notes) list.push(n);
    if (l2State.schedule) {
      for (const n of l2State.schedule.calibration_notes) list.push(n);
      if (l2State.schedule.over_budget) {
        list.push(
          `⚠ 预计总耗时超出时间预算 ${Math.abs(
            l2State.schedule.budget_margin_minutes
          ).toFixed(1)} 分钟`
        );
      }
    }
    if (awaitingSlices.length > 0) {
      list.push(`有 ${awaitingSlices.length} 个亮点切片停靠等待人工检验`);
    }
    if (openCases.length > 0) {
      list.push(`有 ${openCases.length} 个紧急裁决案件等待拍板`);
    }
    return list;
  }, [l2State, awaitingSlices.length, openCases.length]);

  const afterSync = async () => {
    if (!selectedProjectId) return;
    await Promise.all([
      refreshOverview(selectedProjectId),
      refreshL2(selectedProjectId),
      refreshL3(selectedProjectId),
    ]);
  };

  const handleHandshake = async () => {
    if (!selectedProjectId) return;
    const next = await runAction(
      () => apiClient.handshakeL2(selectedProjectId),
      "接收 L1 冻结策划包失败"
    );
    if (next) {
      setL2State(next);
      pushToast("交接安检通过，请前往门禁 1 选定交付引擎", "ok");
      await afterSync();
    }
  };

  const handleSelectEngine = async () => {
    if (!selectedProjectId || !chosenEngine) return;
    const next = await runAction(
      () => apiClient.selectL2Engine(selectedProjectId, { engine_id: chosenEngine }),
      "选定交付引擎失败"
    );
    if (next) {
      setL2State(next);
      pushToast(
        `已选定交付引擎：${engineLabel(next.selected_engine, engines)}，正在自动拆解垂直切片排期与验收考卷…`,
        "ok"
      );
      const planned = await runAction(
        () => apiClient.generateL2Plan(selectedProjectId),
        "生成垂直切片排期失败"
      );
      if (planned) {
        setL2State(planned);
        if (planned.status === "AWAITING_ADJUDICATION") {
          pushToast("预计总耗时超出预算，已自动开启紧急裁决室，请拍板方案", "warn");
        } else {
          pushToast("垂直切片排期与验收场景考卷已就绪，请核对批准", "ok");
        }
      }
      await afterSync();
    }
  };

  const handleGeneratePlan = async () => {
    if (!selectedProjectId) return;
    const next = await runAction(
      () => apiClient.generateL2Plan(selectedProjectId),
      "生成垂直切片排期失败"
    );
    if (next) {
      setL2State(next);
      if (next.status === "AWAITING_ADJUDICATION") {
        pushToast("预计总耗时超出预算，已自动开启紧急裁决室，请拍板方案", "warn");
      } else {
        pushToast("垂直切片排期与验收场景考卷已生成，请审批", "ok");
      }
      await afterSync();
    }
  };

  const handleApprovePlan = async () => {
    if (!selectedProjectId) return;
    const next = await runAction(
      () =>
        apiClient.approveL2Plan(selectedProjectId, {
          approved: true,
          slice_inspect_mode: gate2Mode,
          auto_approve_audit: gate2AutoApprove,
        }),
      "批准排期与验收场景失败"
    );
    if (next) {
      setL2State(next);
      pushToast(
        `排期已批准，已启用${
          gate2Mode === "dock_on_highlight" ? "亮点切片停靠模式" : "免检直通模式"
        }`,
        "ok"
      );
      await afterSync();
    }
  };

  const handleRejectPlan = async () => {
    if (!selectedProjectId) return;
    const next = await runAction(
      () =>
        apiClient.approveL2Plan(selectedProjectId, {
          approved: false,
          slice_inspect_mode: gate2Mode,
        }),
      "退回排期调整失败"
    );
    if (next) {
      setL2State(next);
      pushToast("已退回排期调整，项目保持在待审批状态", "warn");
      await afterSync();
    }
  };

  const handlePause = async () => {
    if (!selectedProjectId) return;
    const next = await runAction(
      () => apiClient.controlL2(selectedProjectId, { action: "pause" }),
      "暂停 L2 调度失败"
    );
    if (next) {
      setL2State(next);
      pushToast("已暂停 L2 波次调度", "warn");
      await afterSync();
    }
  };

  const handleResume = async () => {
    if (!selectedProjectId) return;
    const next = await runAction(
      () => apiClient.controlL2(selectedProjectId, { action: "resume" }),
      "恢复 L2 调度失败"
    );
    if (next) {
      setL2State(next);
      pushToast("已恢复 L2 波次调度", "ok");
      await afterSync();
    }
  };

  const handleSetMode = async (mode: SliceInspectMode) => {
    if (!selectedProjectId) return;
    const next = await runAction(
      () =>
        apiClient.controlL2(selectedProjectId, {
          action: "set_inspect_mode",
          slice_inspect_mode: mode,
        }),
      "切换切片检验模式失败"
    );
    if (next) {
      setL2State(next);
      pushToast(
        `切片检验模式已切换为：${
          mode === "dock_on_highlight" ? "亮点切片停靠" : "免检直通"
        }`,
        "ok"
      );
      await afterSync();
    }
  };

  const handleToggleMode = () => {
    const cur = l2State?.slice_inspect_mode ?? "dock_on_highlight";
    void handleSetMode(cur === "dock_on_highlight" ? "direct_passthrough" : "dock_on_highlight");
  };

  const handleSmoke = async () => {
    if (!selectedProjectId) return;
    const res = await runAction(
      () => apiClient.smokeVerifyL2(selectedProjectId),
      "运行构建冒烟校验失败"
    );
    if (res) {
      setSmokeResult(res);
      setActiveTab("governance");
      pushToast(
        res.passed
          ? `构建冒烟校验通过（${res.mode}）`
          : `构建冒烟校验存在待修项（${res.mode}）`,
        res.passed ? "ok" : "warn"
      );
    }
  };

  const handleInspect = async (
    nodeId: string,
    action: "approve" | "skip" | "switch_direct" | "micro_tweak" | "reject",
    tweak?: string
  ): Promise<boolean> => {
    if (!selectedProjectId) return false;
    if (action === "micro_tweak" || action === "reject") {
      const ok = await confirmImpact(
        { action: action === "reject" ? "manual_reject" : "micro_tweak", group_id: nodeId },
        action === "reject" ? `切片退回重做 · ${nodeId}` : `提交限域微调 · ${nodeId}`
      );
      if (!ok) return false;
    }
    const snapshotFields = {
      ...(typeof l3State?.artifact_version === "number"
        ? { snapshot_version: l3State.artifact_version }
        : {}),
      ...(l3State?.workspace_fingerprint
        ? { snapshot_fingerprint: l3State.workspace_fingerprint }
        : {}),
    };
    const next = await runAction(
      () =>
        apiClient.inspectL2Slice(
          selectedProjectId,
          nodeId,
          action === "micro_tweak"
            ? { action, tweak_request: tweak ?? "", ...snapshotFields }
            : { action, ...snapshotFields }
        ),
      "切片人工检验失败"
    );
    if (!next) return false;
    setL2State(next);
    if (action === "micro_tweak" && next.status === "AWAITING_ADJUDICATION") {
      pushToast("微调请求被 Scope Guard 判定越界，已转入紧急裁决室", "warn");
    } else {
      const labels: Record<typeof action, string> = {
        approve: "已通过切片检验并放行后续波次",
        skip: "已跳过该切片检验",
        switch_direct: "已切换为免检直通并放行停靠切片",
        micro_tweak: "微调请求已通过 Scope Guard，转入局部返工",
        reject: "已退回该切片重做",
      };
      pushToast(labels[action], action === "switch_direct" ? "ok" : "info");
    }
    await afterSync();
    return true;
  };

  const handleDecideCase = async (
    caseId: string,
    optionId: AdjudicationOption["option_id"],
    decisionNote: string,
    directorName: string,
    extra?: { authorized_extra_minutes?: number | null; unlimited?: boolean }
  ): Promise<string | null> => {
    if (!selectedProjectId) return null;
    if (optionId === "B_revise_spec" || optionId === "C_scope_tradeoff") {
      const caseData = l2State?.adjudication_cases.find((item) => item.case_id === caseId);
      const target = l2State?.nodes.find((node) => node.node_id === caseData?.target_group_id);
      const previewGroup = optionId === "B_revise_spec" && target?.req_ids.length ? target.node_id : undefined;
      const ok = await confirmImpact(
        { action: "revision", group_id: previewGroup },
        `${optionId === "C_scope_tradeoff" ? "受控改案并裁剪支线（方案 C）" : "受控改案（方案 B）"} · ${caseId}`
      );
      if (!ok) return null;
    }
    const next = await runAction(
      async () => {
        try {
          return await apiClient.decideL2Adjudication(selectedProjectId, caseId, {
            option_id: optionId,
            decision_note: decisionNote,
            director_name: directorName || "人类导演",
            ...(extra ?? {}),
          });
        } catch (error) {
          const message = formatAdjudicationError(error);
          if (message) return message;
          throw error;
        }
      },
      "执行紧急裁决失败"
    );
    if (typeof next === "string") return next;
    if (next) {
      setL2State(next);
      pushToast(
        `裁决已拍板：${optionId}${
          optionId === "B_revise_spec" || optionId === "C_scope_tradeoff" ? `（版本 ${next.spec_version}）` : ""
        }`,
        "ok"
      );
      await afterSync();
    }
    return null;
  };

  const handleOpenAdjudication = async (
    payload: L2OpenAdjudicationRequest
  ): Promise<boolean> => {
    if (!selectedProjectId) return false;
    const next = await runAction(
      () => apiClient.openL2Adjudication(selectedProjectId, payload),
      "发起紧急裁决失败"
    );
    if (!next) return false;
    setL2State(next);
    setAdjModalOpen(false);
    setSideTab("gates");
    pushToast("已冻结派发并生成 3 套带时间账单的裁决方案", "warn");
    await afterSync();
    return true;
  };

  const handleRefresh = async () => {
    if (!selectedProjectId) return;
    await Promise.all([
      refreshOverview(selectedProjectId),
      refreshL2(selectedProjectId),
      refreshL3(selectedProjectId),
    ]);
    pushToast("已刷新项目总览与 L2/L3 状态", "ok");
  };

  const handleSelectNode = (nodeId: string) => {
    setSelectedNodeId(nodeId);
    if (nodeId) setSideTab("task");
  };

  // ---------- Action Bar Cards ----------
  const actionCards: ReactNode[] = [];
  if (!l2State) {
    actionCards.push(
      <div key="loading" className="l2-ab-card is-idle">
        <div className="l2-ab-main">
          <div className="l2-ab-title">
            <span className="l2-ab-badge idle">正在连接</span>
            <span>正在读取项目与 L2 制作排程状态…</span>
          </div>
          <div className="l2-ab-sub">
            单后端 /api/v1 与单项目 SSE 正在握手，请稍候。
          </div>
        </div>
      </div>
    );
  } else {
    if (status === "IDLE") {
      actionCards.push(
        <div key="idle" className="l2-ab-card is-idle">
          <div className="l2-ab-main">
            <div className="l2-ab-title">
              <span className="l2-ab-badge idle">待接收冻结策划包</span>
              <span>当前项目尚未进入 L2 制作排程</span>
            </div>
            <div className="l2-ab-sub">
              L1 策划构思定稿并由人类导演签字冻结后，点击接收冻结策划包通过交接安检，即可进入 L2
              制作排程。
              {l1State ? ` 当前 L1 阶段：${L1_STAGE_LABELS[l1State.stage]}` : ""}
            </div>
          </div>
          <div className="l2-ab-actions">
            <button
              type="button"
              className="primary-btn"
              disabled={busy}
              onClick={() => void handleHandshake()}
            >
              ✦ 接收冻结 L1 策划包
            </button>
            <button
              type="button"
              className="quiet-btn"
              onClick={() => setActiveLayer("l1")}
            >
              ← 返回 01 策划构思
            </button>
          </div>
        </div>
      );
    } else if (status === "AWAITING_ENGINE") {
      const selectedMeta =
        engines.find((e) => e.manifest.plugin_id === chosenEngine) ?? null;
      actionCards.push(
        <div key="gate1" className="l2-ab-card is-gold">
          <div className="l2-ab-main">
            <div className="l2-ab-title">
              <span className="l2-ab-badge gold">待你选技术栈</span>
              <span>
                {l2State.selected_engine
                  ? "先决定用什么引擎做这款游戏"
                  : "请先选定技术栈（HTML5 Web / Godot 4）后再开始"}
              </span>
            </div>
            <div className="l2-ab-sub">
              当前已选：<strong>{engineLabel(chosenEngine, engines) || "尚未选定"}</strong>
              {selectedMeta
                ? ` · ${selectedMeta.manifest.platform} / ${selectedMeta.manifest.language} / ${selectedMeta.manifest.renderer}`
                : ""}
              {selectedMeta && !selectedMeta.detection.ready
                ? ` · 环境提示：${selectedMeta.detection.issues.join("；") || "未就绪"}`
                : ""}
              {l2State.engine_detection_note ? ` · ${l2State.engine_detection_note}` : ""}
            </div>
            <div className="l2-eng-row">
              {engines.length === 0 && (
                <span className="gov-note">正在读取引擎插件目录…</span>
              )}
              {engines.map(({ manifest, detection }) => {
                const active = chosenEngine === manifest.plugin_id;
                return (
                  <button
                    key={manifest.plugin_id}
                    type="button"
                    className={`l2-eng-chip${active ? " active" : ""}`}
                    title={`${manifest.description}｜平台：${manifest.platform} · 语言：${manifest.language} · 渲染：${manifest.renderer}${
                      detection.ready
                        ? "｜环境就绪"
                        : `｜${detection.issues.join("；") || "环境未就绪"}`
                    }`}
                    onClick={() => setChosenEngine(manifest.plugin_id)}
                  >
                    {active ? "✓ " : ""}
                    {manifest.display_name}
                    {detection.ready ? "" : "（环境待检查）"}
                  </button>
                );
              })}
            </div>
          </div>
          <div className="l2-ab-actions">
            <button
              type="button"
              className="primary-btn"
              disabled={!chosenEngine || busy}
              onClick={() => void handleSelectEngine()}
            >
              ✦ 确认技术栈并准备开工
            </button>
          </div>
        </div>
      );
    } else if (status === "PLANNING") {
      actionCards.push(
        <div key="planning" className="l2-ab-card is-gold">
          <div className="l2-ab-main">
            <div className="l2-ab-title">
              <span className="l2-ab-badge live">
                <span className="l2-pulse-dot"></span>待生成排期
              </span>
              <span>
                {engineText} 已确认，下一步拆解垂直切片任务图、真实时间排期与验收场景考卷
              </span>
            </div>
            <div className="l2-ab-sub">
              工程栈：<strong>{engineText}</strong>
              {l2State.engine_detection_note ? ` · ${l2State.engine_detection_note}` : ""}
            </div>
          </div>
          <div className="l2-ab-actions">
            <button
              type="button"
              className="primary-btn"
              disabled={busy}
              onClick={() => void handleGeneratePlan()}
            >
              {nodes.length > 0
                ? "✦ 重新生成垂直切片排期"
                : "✦ 生成垂直切片排期与验收考卷"}
            </button>
          </div>
        </div>
      );
    } else if (status === "AWAITING_PLAN_APPROVAL") {
      actionCards.push(
        <div key="gate2" className="l2-ab-card is-gold">
          <div className="l2-ab-main">
            <div className="l2-ab-title">
              <span className="l2-ab-badge gold">待你批准验收标准</span>
              <span>
                已生成 {scenariosLength} 份玩法验收标准与 {nodes.length} 个垂直切片，批准后立刻派发执行层写代码
              </span>
            </div>
            <div className="l2-ab-sub">
              工程栈：<strong>{engineText}</strong>
              {schedule
                ? ` · 预计总耗时 ${formatMin(
                    schedule.estimated_total_minutes
                  )} · 预算余量 ${formatMin(schedule.budget_margin_minutes)}`
                : ""}
              {" · 请确认切片检验模式："}
            </div>
            <div className="l2-eng-row">
              <button
                type="button"
                className={`l2-eng-chip${gate2Mode === "dock_on_highlight" ? " active" : ""}`}
                onClick={() => setGate2Mode("dock_on_highlight")}
              >
                ★ 亮点切片停靠（默认 · 人工检验大粒度切片）
              </button>
              <button
                type="button"
                className={`l2-eng-chip${gate2Mode === "direct_passthrough" ? " active" : ""}`}
                onClick={() => setGate2Mode("direct_passthrough")}
              >
                ⚡ 免检直通（自动放行全部切片）
              </button>
            </div>
            <label className="gov-check-row" style={{ marginTop: 4 }}>
              <input
                type="checkbox"
                checked={gate2AutoApprove}
                onChange={(e) => setGate2AutoApprove(e.target.checked)}
              />
              记录为自动放行审计（auto_approve_audit）
            </label>
          </div>
          <div className="l2-ab-actions">
            <button
              type="button"
              className="primary-btn"
              disabled={busy}
              onClick={() => void handleApprovePlan()}
            >
              ✦ 一键批准并立即开工
            </button>
            <button
              type="button"
              className="quiet-btn"
              disabled={busy}
              onClick={() => void handleRejectPlan()}
            >
              退回调整
            </button>
            <button
              type="button"
              className="quiet-btn"
              onClick={() => setSideTab("gates")}
            >
              查看考卷详情
            </button>
          </div>
        </div>
      );
    } else if (status === "PAUSED") {
      actionCards.push(
        <div key="paused" className="l2-ab-card is-warn">
          <div className="l2-ab-main">
            <div className="l2-ab-title">
              <span className="l2-ab-badge warn">已暂停</span>
              <span>当前制作已暂停，恢复后可继续派发与执行</span>
            </div>
            <div className="l2-ab-sub">
              工程栈：<strong>{engineText}</strong>
              {schedule
                ? ` · 已耗时 ${formatHours(schedule.elapsed_minutes)} / 预计 ${formatHours(
                    schedule.estimated_total_minutes
                  )}`
                : ""}
            </div>
          </div>
          <div className="l2-ab-actions">
            <button
              type="button"
              className="primary-btn"
              disabled={busy}
              onClick={() => void handleResume()}
            >
              ▶ 恢复制作
            </button>
            <button
              type="button"
              className="quiet-btn"
              onClick={() => setActiveLayer("l3")}
            >
              前往 03 执行产出 →
            </button>
          </div>
        </div>
      );
    } else if (status === "AWAITING_RELEASE") {
      actionCards.push(
        <div key="gate4" className="l2-ab-card is-gold">
          <div className="l2-ab-main">
            <div className="l2-ab-title">
              <span className="l2-ab-badge gold">待发布封版</span>
              <span>产物验收已就绪，请核对是否允许发布</span>
            </div>
            <div className="l2-ab-sub">
              工程栈：<strong>{engineText}</strong> ·
              全部活跃切片已合流，最终封版确认在「03 执行产出」完成。
            </div>
          </div>
          <div className="l2-ab-actions">
            <button
              type="button"
              className="primary-btn"
              onClick={() => setActiveLayer("l3")}
            >
              前往 03 执行产出确认封版 →
            </button>
          </div>
        </div>
      );
    } else if (status === "RELEASED") {
      actionCards.push(
        <div key="released" className="l2-ab-card is-live">
          <div className="l2-ab-main">
            <div className="l2-ab-title">
              <span className="l2-ab-badge live">已正式封版交付</span>
              <span>
                {projectName} · 版本 {specVersion}
              </span>
            </div>
            <div className="l2-ab-sub">
              L2 制作排程与验收契约已全部闭环，最终产物验收回执见「03 执行产出」。
            </div>
          </div>
          <div className="l2-ab-actions">
            <button
              type="button"
              className="primary-btn"
              onClick={() => setActiveLayer("l3")}
            >
              查看 03 执行产出 →
            </button>
          </div>
        </div>
      );
    } else if (status === "RUNNING") {
      actionCards.push(
        <div key="running" className={`l2-ab-card ${executionRunning ? "is-live" : executionBlocked ? "is-warn" : "is-gold"}`}>
          <div className="l2-ab-main">
            <div className="l2-ab-title">
              <span className={`l2-ab-badge ${executionRunning ? "live" : executionBlocked ? "warn" : "idle"}`}>
                {executionRunning && <span className="l2-pulse-dot"></span>}{executionLabel}
              </span>
              <span>
                已合流 {mergedCount} / {totalNodes} 个切片
              </span>
              {schedule && (
                <span className="l2-ab-badge idle">
                  ⏱ 规定工期 {formatHours(schedule.time_budget_minutes)}
                </span>
              )}
            </div>
            <div className="l2-ab-sub">
              {schedule
                ? `已耗时 ${formatHours(schedule.elapsed_minutes)} / 预计总耗时 ${formatHours(
                    schedule.estimated_total_minutes
                  )} · 预算余量 ${formatHours(schedule.budget_margin_minutes)}${
                    schedule.over_budget ? " · ⚠ 超时间预算预警" : ""
                  }`
                : "尚未生成排期"}
              {l2State.engine_detection_note ? ` · ${l2State.engine_detection_note}` : ""}
            </div>
          </div>
          <div className="l2-ab-actions">
            <button
              type="button"
              className="quiet-btn warn-outline"
              disabled={busy}
              onClick={() => void handlePause()}
            >
              ⏸ 暂停制作
            </button>
            {awaitingSlices.length > 0 && (
              <button
                type="button"
                className="quiet-btn"
                onClick={() => setSideTab("gates")}
              >
                检验切片 ({awaitingSlices.length})
              </button>
            )}
            <button
              type="button"
              className="primary-btn"
              onClick={() => setActiveLayer("l3")}
            >
              前往 03 执行产出 →
            </button>
          </div>
        </div>
      );
    } else if (status === "AWAITING_SLICE_INSPECT") {
      actionCards.push(
        <div key="slice-status" className="l2-ab-card is-gold">
          <div className="l2-ab-main">
            <div className="l2-ab-title">
              <span className="l2-ab-badge warn">亮点切片待检验</span>
              <span>
                有 {awaitingSlices.length} 个大粒度亮点切片停靠在检验站，等待你试玩并决定放行
              </span>
            </div>
            <div className="l2-ab-sub">
              {awaitingSlices
                .map((n) => `★ ${n.title}`)
                .join(" · ") || "请前往待你确认查看检验项"}
            </div>
          </div>
          <div className="l2-ab-actions">
            <button
              type="button"
              className="primary-btn"
              onClick={() => setSideTab("gates")}
            >
              前往检验 →
            </button>
            <button
              type="button"
              className="quiet-btn"
              onClick={() => setActiveLayer("l3")}
            >
              前往 03 执行产出 →
            </button>
          </div>
        </div>
      );
    }

    // Open adjudication cases always surface prominently
    if (openCases.length > 0) {
      const firstCase = openCases[0];
      actionCards.length = 0;
      actionCards.push(
        <div key="adjudication" className="l2-ab-card is-warn" role="alert">
          <div className="l2-ab-main">
            <div className="l2-ab-title">
              <span className="l2-ab-badge warn">⚠ 紧急裁决室待拍板</span>
              <span>
                有 {openCases.length} 个紧急裁决案件等待你拍板，新波次派发已自动冻结止损
              </span>
            </div>
            <div className="l2-ab-sub">
              <strong>{firstCase.title}</strong>
              （{ADJUDICATION_TRIGGER_LABELS[firstCase.trigger]}）：
              {firstCase.problem_statement}
            </div>
            <div className="l2-eng-row">
              {firstCase.options.map((opt) => (
                <span key={opt.option_id} className="gov-chip">
                  {opt.title} · 时间账单 {formatDeltaMinutes(opt.delta_minutes)}
                </span>
              ))}
            </div>
          </div>
          <div className="l2-ab-actions">
            <button
              type="button"
              className="primary-btn"
              onClick={() => setSideTab("gates")}
            >
              查看 {firstCase.options.length} 套方案并拍板 →
            </button>
            <button
              type="button"
              className="quiet-btn"
              onClick={() => setActiveTab("governance")}
            >
              打开契约与治理
            </button>
          </div>
        </div>
      );
    }

    if (status === "AWAITING_ADJUDICATION" && openCases.length === 0) {
      actionCards.push(
        <div key="adjudication-empty" className="l2-ab-card is-gold">
          <div className="l2-ab-main">
            <div className="l2-ab-title">
              <span className="l2-ab-badge gold">紧急裁决室</span>
              <span>当前处于紧急裁决状态，暂无待拍板案件</span>
            </div>
            <div className="l2-ab-sub">
              请前往「待你确认」或「契约与治理」刷新项目状态，确认是否已有裁决结果待同步。
            </div>
          </div>
          <div className="l2-ab-actions">
            <button
              type="button"
              className="quiet-btn"
              onClick={() => void handleRefresh()}
            >
              ↻ 刷新状态
            </button>
            <button
              type="button"
              className="quiet-btn"
              onClick={() => setSideTab("gates")}
            >
              查看待你确认
            </button>
          </div>
        </div>
      );
    }

    // Awaiting slices card when not already the primary status card
    if (awaitingSlices.length > 0 && status !== "AWAITING_SLICE_INSPECT") {
      const firstSlice = awaitingSlices[0];
      actionCards.push(
        <div key="inspect" className="l2-ab-card is-gold">
          <div className="l2-ab-main">
            <div className="l2-ab-title">
              <span className="l2-ab-badge gold">★ 亮点切片待检验</span>
              <span>
                有 {awaitingSlices.length} 个大粒度亮点切片停靠在检验站，等待你试玩并决定放行
              </span>
            </div>
            <div className="l2-ab-sub">
              {firstSlice.title}
              {firstSlice.player_check_hint
                ? ` · 检验要点：${firstSlice.player_check_hint}`
                : ""}
            </div>
          </div>
          <div className="l2-ab-actions">
            <button
              type="button"
              className="primary-btn"
              onClick={() => setSideTab("gates")}
            >
              前往检验 →
            </button>
            {status === "RUNNING" && (
              <button
                type="button"
                className="quiet-btn warn-outline"
                disabled={busy}
                onClick={() => void handlePause()}
              >
                ⏸ 暂停制作
              </button>
            )}
          </div>
        </div>
      );
    }
  }

  // ---------- DAG / empty state ----------
  const renderDagEmpty = () => {
    if (!l2State) {
      return (
        <div className="l2-empty-card" role="status">
          <span className="l2-empty-badge">正在连接</span>
          <h3 className="l2-empty-title">正在读取项目与 L2 排程状态…</h3>
          <p className="l2-empty-desc">
            单后端 /api/v1 与单项目 SSE 正在握手；若刚创建项目，请稍候片刻。
          </p>
        </div>
      );
    }
    if (status === "IDLE") {
      return (
        <div className="l2-empty-card" role="status">
          <span className="l2-empty-badge">未送入制作</span>
          <h3 className="l2-empty-title">项目「{projectName}」尚在策划构思阶段</h3>
          <p className="l2-empty-desc">
            完成 L1 策划定稿并由导演签字冻结后，点击下方按钮接收冻结策划包，通过交接安检即可在此查看模块流程图与排程。
            {l1State ? ` 当前 L1 阶段：${L1_STAGE_LABELS[l1State.stage]}。` : ""}
          </p>
          <div className="l2-empty-actions">
            <button
              type="button"
              className="primary-btn"
              disabled={busy}
              onClick={() => void handleHandshake()}
            >
              ✦ 接收冻结 L1 策划包
            </button>
            <button
              type="button"
              className="quiet-btn"
              onClick={() => setActiveLayer("l1")}
            >
              ← 返回 01 策划构思继续定稿
            </button>
          </div>
        </div>
      );
    }
    if (status === "AWAITING_ENGINE") {
      return (
        <div className="l2-empty-card" role="status">
          <span className="l2-empty-badge">门禁 1 · 待选引擎</span>
          <h3 className="l2-empty-title">请先选定交付引擎载体</h3>
          <p className="l2-empty-desc">
            在顶部操作条或右侧「待你确认」中选择 HTML5 Web / Godot 4
            等引擎载体并通过门禁 1，随后即可生成垂直切片排期与验收考卷。
          </p>
          <div className="l2-empty-actions">
            <button
              type="button"
              className="primary-btn"
              onClick={() => setSideTab("gates")}
            >
              前往选择引擎 →
            </button>
          </div>
        </div>
      );
    }
    if (status === "PLANNING") {
      return (
        <div className="l2-empty-card" role="status">
          <span className="l2-empty-badge">正在拆解排期</span>
          <h3 className="l2-empty-title">尚未生成垂直切片任务图</h3>
          <p className="l2-empty-desc">
            引擎 {engineText} 已确认。点击生成后系统将拆解垂直切片任务图、校准真实时间
            CPM 排期并自检验收场景考卷。
          </p>
          <div className="l2-empty-actions">
            <button
              type="button"
              className="primary-btn"
              disabled={busy}
              onClick={() => void handleGeneratePlan()}
            >
              ✦ 生成垂直切片排期与验收考卷
            </button>
          </div>
        </div>
      );
    }
    return (
      <div className="l2-empty-card" role="status">
        <span className="l2-empty-badge">暂无任务图</span>
        <h3 className="l2-empty-title">尚未生成垂直切片任务图</h3>
        <p className="l2-empty-desc">
          {l2State.selected_engine
            ? "可在「契约与治理」或右侧「待你确认」中重新生成垂直切片排期与验收考卷。"
            : "请先通过门禁 1 选定交付引擎载体，再生成垂直切片排期。"}
        </p>
        <div className="l2-empty-actions">
          {l2State.selected_engine &&
            ["PLANNING", "AWAITING_PLAN_APPROVAL", "AWAITING_ADJUDICATION"].includes(
              status
            ) && (
              <button
                type="button"
                className="primary-btn"
                disabled={busy}
                onClick={() => void handleGeneratePlan()}
              >
                ✦ 生成垂直切片排期与验收考卷
              </button>
            )}
          <button
            type="button"
            className="quiet-btn"
            onClick={() => setSideTab("gates")}
          >
            查看待你确认 →
          </button>
        </div>
      </div>
    );
  };

  const topbarControls = (
    <div className="ctrl-group">
      {l2State && status === "IDLE" && (
        <button
          type="button"
          className="primary-btn btn-compact"
          disabled={busy}
          onClick={() => void handleHandshake()}
        >
          开始制作
        </button>
      )}
      {l2State && status === "AWAITING_ENGINE" && (
        <button
          type="button"
          className="primary-btn btn-compact"
          disabled={busy || !chosenEngine}
          title="确认当前选中的引擎并通过门禁 1"
          onClick={() => void handleSelectEngine()}
        >
          开始制作
        </button>
      )}
      {l2State && status === "PLANNING" && (
        <button
          type="button"
          className="primary-btn btn-compact"
          disabled={busy}
          title="生成垂直切片排期与验收场景"
          onClick={() => void handleGeneratePlan()}
        >
          开始制作
        </button>
      )}
      {l2State && status === "RUNNING" && (
        <button
          id="btn-pause"
          type="button"
          className="quiet-btn warn-outline"
          disabled={busy}
          onClick={() => void handlePause()}
        >
          暂停
        </button>
      )}
      {l2State && status === "PAUSED" && (
        <button
          id="btn-auto-run"
          type="button"
          className="primary-btn btn-compact"
          disabled={busy}
          onClick={() => void handleResume()}
        >
          恢复制作
        </button>
      )}
      {l2State && status !== "IDLE" && (
        <button
          type="button"
          className="quiet-btn"
          disabled={busy}
          title="切换切片检验模式"
          onClick={handleToggleMode}
        >
          模式：{modeLabel}
        </button>
      )}
      {l2State?.selected_engine && (
        <button
          type="button"
          className="quiet-btn"
          disabled={busy}
          title="运行构建冒烟校验"
          onClick={() => void handleSmoke()}
        >
          构建冒烟
        </button>
      )}
      {l2State && (
        <button
          type="button"
          className="quiet-btn"
          title="刷新项目总览与 L2/L3 状态"
          onClick={() => void handleRefresh()}
        >
          刷新
        </button>
      )}
      {l2State && (
        <button
          type="button"
          className="primary-btn btn-compact"
          onClick={() => setActiveLayer("l3")}
        >
          前往 03 执行产出 →
        </button>
      )}
    </div>
  );

  return (
    <div className="app-shell">
      {impactDialog}
      <div className="table-corners" aria-hidden="true">
        <span className="tc tl"></span>
        <span className="tc tr"></span>
        <span className="tc bl"></span>
        <span className="tc br"></span>
      </div>

      <header className="topbar">
        <div className="top-row">
          <div className="top-left">
            <span className="brand-suit" aria-hidden="true">
              ✦
            </span>
            <select
              className="quiet-select"
              title="切换项目"
              value={selectedProjectId}
              onChange={(e) => selectProject(e.target.value)}
            >
              {projects.length === 0 && (
                <option value={selectedProjectId}>
                  {selectedProjectId || "暂无项目"}
                </option>
              )}
              {projects.map((p) => (
                <option key={p.project_id} value={p.project_id}>
                  {p.project_name || p.project_id}
                </option>
              ))}
            </select>
            <span id="hdr-spec-version" className="meta-sub">
              {specVersion}
            </span>
            <span className="meta-sep" aria-hidden="true">
              ·
            </span>
            <span className="brand-title">制作排程</span>
            <span id="hdr-project-state" className="pill pill-state">
              {statePillLabel}
            </span>
            <button
              id="btn-warnings"
              type="button"
              className={`pill pill-warn${warnings.length > 0 ? "" : " hidden"}`}
              title="展开或收起告警与提示"
              onClick={() => setWarningsOpen((v) => !v)}
            >
              <span className="status-dot warn"></span>
              <span id="hdr-warnings-count">{warnings.length}</span> 条提示
            </button>
          </div>
          <div className="top-right">{topbarControls}</div>
        </div>
      </header>

      <div
        id="warnings-drawer"
        className={`warnings-banner${warningsOpen ? "" : " hidden"}`}
      >
        {warnings.map((w, i) => (
          <div key={i}>• {w}</div>
        ))}
      </div>

      <section id="l2-action-bar" className="l2-action-bar" aria-live="polite">
        {actionCards}
      </section>

      <section className="kpi-strip" ref={kpiStripRef}>
        <div className="kpi-card game-card gold-card">
          <div className="kpi-head">
            <span>核心进度</span>
            <strong id="kpi-cp-pct" className="num">
              {cpPct}%
            </strong>
          </div>
          <div className="track">
            <div
              id="kpi-cp-bar"
              className="fill fill-gold"
              style={{ width: `${Math.min(100, Math.max(0, cpPct))}%` }}
            />
          </div>
          <div className="kpi-sub num" id="kpi-cp-detail">
            {schedule
              ? `预计总耗时：${formatMin(schedule.estimated_total_minutes)} · 已耗时：${formatMin(
                  schedule.elapsed_minutes
                )}${schedule.over_budget ? " · ⚠ 超出预算" : ""}`
              : "预计总耗时：—"}
          </div>
        </div>

        <div className="kpi-card game-card">
          <div className="kpi-head">
            <span>整体完成度</span>
            <strong id="kpi-all-pct" className="num">
              {overallPct}%
            </strong>
          </div>
          <div className="track">
            <div
              id="kpi-all-bar"
              className="fill fill-steel"
              style={{ width: `${Math.min(100, Math.max(0, overallPct))}%` }}
            />
          </div>
          <div className="kpi-sub num" id="kpi-all-detail">
            已完成 {mergedCount} / {totalNodes} 个切片
            {totalNodes > 0 ? ` · 总工作量：${formatHours(totalWorkMinutes)}` : ""}
          </div>
        </div>

        <div className={`kpi-card game-card kpi-gates${pendingGates > 0 ? " gold-card" : ""}`}>
          <div className="kpi-head">
            <span>待你确认</span>
            <strong id="kpi-gate-count" className="num">
              {pendingGates} 项
            </strong>
          </div>
          <div className="kpi-gate-actions">
            {gate1Open && (
              <button
                id="btn-quick-g1"
                type="button"
                className="primary-btn btn-xs"
                onClick={() => setSideTab("gates")}
              >
                确认技术方案
              </button>
            )}
            {gate2Open && (
              <button
                id="btn-quick-g2-scenarios"
                type="button"
                className="primary-btn btn-xs"
                onClick={() => setSideTab("gates")}
              >
                审批验收场景
              </button>
            )}
            {awaitingSlices.length > 0 && (
              <button
                type="button"
                className="primary-btn btn-xs"
                onClick={() => setSideTab("gates")}
              >
                检验切片 ({awaitingSlices.length})
              </button>
            )}
            {openCases.length > 0 && (
              <button
                type="button"
                className="primary-btn btn-xs"
                onClick={() => setSideTab("gates")}
              >
                紧急裁决 ({openCases.length})
              </button>
            )}
            {gate4Open && (
              <button
                id="btn-quick-g4"
                type="button"
                className="primary-btn btn-xs"
                onClick={() => setActiveLayer("l3")}
              >
                确认发布封版
              </button>
            )}
            <button
              id="btn-open-cr-modal"
              type="button"
              className="quiet-btn btn-xs"
              disabled={!l2State}
              onClick={() => setAdjModalOpen(true)}
            >
              + 提出修改
            </button>
          </div>
        </div>
      </section>

      <main className="main-layout">
        <section className="center-panel game-card">
          <div className="tab-bar">
            <div className="seg-switch tabs" role="tablist">
              {MAIN_TABS.map(([key, label]) => (
                <button
                  key={key}
                  type="button"
                  role="tab"
                  aria-selected={activeTab === key}
                  className={`seg-btn tab-btn${activeTab === key ? " active" : ""}`}
                  data-tab={key}
                  onClick={() => setActiveTab(key)}
                >
                  {label}
                  {key === "governance" && (
                    <span
                      id="tab-gov-badge"
                      className={`tab-badge${govPendingCount > 0 ? "" : " hidden"}`}
                    >
                      {govPendingCount}
                    </span>
                  )}
                </button>
              ))}
            </div>
            <div className="edge-controls" id="dag-toolbar">
              <a
                id="btn-open-arch-standalone"
                className="arch-open-standalone-btn"
                href={`/architecture?project=${encodeURIComponent(selectedProjectId)}`}
                target="_blank"
                rel="noopener"
                title="在独立全屏画布中打开制作工作流 DAG 与岗位工作位实时看板"
              >
                全屏画布 ↗
              </a>
            </div>
          </div>

          <div id="tab-dag" className={`tab-content${activeTab === "dag" ? " active" : ""}`}>
            <div
              id="dag-canvas-wrap"
              className={`dag-wrap${nodes.length > 0 ? " wf-wrap" : ""}`}
            >
              {nodes.length > 0 ? (
                <WorkflowDag
                  key={selectedProjectId}
                  nodes={nodes}
                  edges={edges}
                  taskRecords={l3State?.tasks}
                  selectedNodeId={selectedNodeId}
                  onSelectNode={handleSelectNode}
                />
              ) : (
                renderDagEmpty()
              )}
            </div>
          </div>

          <div id="tab-gantt" className={`tab-content${activeTab === "gantt" ? " active" : ""}`}>
            <GanttView nodes={nodes} schedule={schedule} onSelectNode={handleSelectNode} />
          </div>

          <div id="tab-delta" className={`tab-content${activeTab === "delta" ? " active" : ""}`}>
            <div id="delta-container" className="delta-wrap">
              {l2State ? (
                <DeltaView
                  l2State={l2State}
                  onOpenAdjudication={() => setAdjModalOpen(true)}
                  onSelectNode={handleSelectNode}
                />
              ) : (
                <div className="empty-tip">正在读取 L2 排程状态…</div>
              )}
            </div>
          </div>

          <div
            id="tab-governance"
            className={`tab-content${activeTab === "governance" ? " active" : ""}`}
          >
            {l2State ? (
              <GovernanceView
                l2State={l2State}
                l1State={l1State}
                smokeResult={smokeResult}
                warnings={warnings}
                busy={busy}
                onSmoke={() => void handleSmoke()}
                onSetMode={(mode) => void handleSetMode(mode)}
                onToggleMode={handleToggleMode}
                onPause={() => void handlePause()}
                onResume={() => void handleResume()}
                onGeneratePlan={() => void handleGeneratePlan()}
                onRefresh={() => void handleRefresh()}
                onOpenAdjudication={() => setAdjModalOpen(true)}
                onDecideCase={handleDecideCase}
              />
            ) : (
              <div className="gov-wrap">
                <div className="empty-tip">正在读取 L2 排程状态…</div>
              </div>
            )}
          </div>
        </section>

        <aside className="side-panel game-card">
          <div className="side-tabs">
            <div className="seg-switch seg-full">
              <button
                type="button"
                className={`seg-btn side-tab-btn${sideTab === "task" ? " active" : ""}`}
                data-side="task"
                onClick={() => setSideTab("task")}
              >
                任务详情
              </button>
              <button
                type="button"
                className={`seg-btn side-tab-btn${sideTab === "gates" ? " active" : ""}`}
                data-side="gates"
                onClick={() => setSideTab("gates")}
              >
                待你确认 (<span id="side-gate-badge">{pendingGates}</span>)
              </button>
            </div>
          </div>

          <div id="side-task" className={`side-content${sideTab === "task" ? " active" : ""}`}>
            <TaskDetailPanel
              l2State={l2State}
              selectedNodeId={selectedNodeId}
              onSelectNode={handleSelectNode}
              onOpenGates={() => setSideTab("gates")}
            />
          </div>

          <div id="side-gates" className={`side-content${sideTab === "gates" ? " active" : ""}`}>
            {l2State ? (
              <SideGates
                l2State={l2State}
                engines={engines}
                chosenEngine={chosenEngine}
                onChangeEngine={setChosenEngine}
                gate2Mode={gate2Mode}
                onChangeGate2Mode={setGate2Mode}
                gate2AutoApprove={gate2AutoApprove}
                onChangeGate2AutoApprove={setGate2AutoApprove}
                gate2PreviewOpen={gate2PreviewOpen}
                onToggleGate2Preview={() => setGate2PreviewOpen((v) => !v)}
                busy={busy}
                onSelectEngine={() => void handleSelectEngine()}
                onGeneratePlan={() => void handleGeneratePlan()}
                onApprovePlan={() => void handleApprovePlan()}
                onRejectPlan={() => void handleRejectPlan()}
                onInspect={handleInspect}
                onDecideCase={handleDecideCase}
                onGoL3={() => setActiveLayer("l3")}
                onOpenAdjudication={() => setAdjModalOpen(true)}
                onPause={() => void handlePause()}
                onResume={() => void handleResume()}
                onToggleMode={handleToggleMode}
              />
            ) : (
              <div id="gates-todo-box" className="gates-box">
                <div className="empty-tip">正在读取 L2 状态…</div>
              </div>
            )}
          </div>
        </aside>
      </main>

      <div id="toast-container" className="toast-root" />

      {adjModalOpen && (
        <div
          id="modal-backdrop"
          className="modal-backdrop"
          onClick={(e) => {
            if (e.target === e.currentTarget) setAdjModalOpen(false);
          }}
        >
          <div className="modal-card" role="dialog" aria-modal="true">
            <div className="modal-header">
              <h3 id="modal-title">紧急裁决室 · 提出修改 / 回流 L1</h3>
              <button
                id="modal-close"
                className="icon-close"
                type="button"
                aria-label="关闭"
                onClick={() => setAdjModalOpen(false)}
              >
                ×
              </button>
            </div>
            <div id="modal-body" className="modal-body">
              <div style={{ fontSize: 12, color: "var(--text-muted)", lineHeight: 1.6 }}>
                提交后将立即冻结新波次派发并进入紧急裁决状态，系统会生成 3
                套带真实时间账单的方案（不改策划案绕行 / 受控修订升版 / 置换减重保总期）。
              </div>
              <AdjudicationForm
                nodes={nodes}
                busy={busy}
                onSubmit={handleOpenAdjudication}
                onCancel={() => setAdjModalOpen(false)}
              />
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
