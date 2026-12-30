import { apiClient } from "../api/client";
import type { L1Stage, LayerName } from "../api/types";
import { useWorkspace } from "../state/WorkspaceContext";
import { ProjectsDrawer } from "./ProjectsDrawer";

const L1_STAGE_SHORT: Record<L1Stage, string> = {
  STEP0_BOUNDARY: "写灵感",
  STEP1_IDEATION: "选点子",
  STEP2_SKELETON: "评审方案",
  STEP3_FILL: "展开设计",
  STEP4_AUDIT: "质量体检",
  STEP5_REVIEW: "待定稿",
  FROZEN: "已定稿",
};

export function TopBar() {
  const {
    projects,
    selectedProjectId,
    overview,
    l1State,
    l2State,
    l3State,
    activeLayer,
    setActiveLayer,
    modelCenterOpen,
    setModelCenterOpen,
    engineCenterOpen,
    setEngineCenterOpen,
    projectsDrawerOpen,
    setProjectsDrawerOpen,
    enabledModelCount,
    engineCount,
    activeEngineLabel,
    runAction,
    pushToast,
    refreshL2,
    refreshOverview,
  } = useWorkspace();

  const activeProject = projects.find((p) => p.project_id === selectedProjectId);
  const projectName = overview?.project_name || activeProject?.project_name || "";

  // L1 badge
  let l1Badge = "新建项目";
  let l1Title = "尚未创建项目";
  if (selectedProjectId) {
    const stage = l1State?.stage;
    l1Badge = stage ? L1_STAGE_SHORT[stage] || "进行中" : "加载中";
    l1Title = l1State ? `当前策划阶段：${l1Badge}` : "正在读取策划状态";
  }

  // L2 badge
  const l2Ready = Boolean(l2State && l2State.status !== "IDLE");
  let l2Badge = "未送入";
  let l2Title = "该项目尚未送入制作排程";
  if (l2Ready && l2State) {
    const nodes = l2State.nodes;
    const total = nodes.length;
    const done = nodes.filter((n) => n.status === "merged" || n.status === "cut").length;
    const pct = total > 0 ? Math.round((done / total) * 100) : 0;
    if (l2State.status === "AWAITING_ENGINE") {
      l2Badge = "待选引擎";
      l2Title = "门禁 1：等待选定引擎载体";
    } else if (l2State.status === "AWAITING_PLAN_APPROVAL") {
      l2Badge = "待批排期";
      l2Title = "门禁 2：等待批准排期与验收考卷";
    } else if (l2State.status === "AWAITING_SLICE_INSPECT") {
      l2Badge = "待检验切片";
      l2Title = "大粒度亮点切片等待人工检验";
    } else if (l2State.status === "AWAITING_ADJUDICATION") {
      l2Badge = "待裁决";
      l2Title = "紧急裁决室等待拍板";
    } else if (l2State.status === "AWAITING_RELEASE") {
      l2Badge = "待封版";
      l2Title = "等待最终试玩封版";
    } else if (l2State.status === "RELEASED") {
      l2Badge = "已封版";
      l2Title = "已通过门禁 4 封版交付";
    } else if (l2State.status === "PAUSED") {
      l2Badge = "已暂停";
      l2Title = "排程调度已暂停";
    } else if (total > 0) {
      l2Badge = `${pct}%`;
      l2Title = `垂直切片已合流 ${done}/${total} 组`;
    } else {
      l2Badge = "排程中";
      l2Title = "制作排程进行中";
    }
  }

  // L3 badge
  let l3Badge = "待派发";
  let l3Title = "等待制作排程派发执行任务";
  if (l3State && l3State.status !== "IDLE") {
    const merged = Object.values(l3State.tasks).filter((t) => t.status === "merged" || t.status === "passed").length;
    const total = Object.keys(l3State.tasks).length;
    if (l3State.status === "RELEASED") {
      l3Badge = "已发布";
      l3Title = "游戏已正式封版发布";
    } else if (l3State.status === "AWAITING_RELEASE_GATE") {
      l3Badge = "待封版";
      l3Title = "执行产出完成，等待人类试玩封版";
    } else if (l3State.status === "AWAITING_MANUAL_REVIEW") {
      l3Badge = "待审实物";
      l3Title = "存在待人工复核的实物产出";
    } else if (l3State.status === "BLOCKED") {
      l3Badge = "已阻断";
      l3Title = "执行层存在阻断项待处理";
    } else if (total > 0) {
      l3Badge = `${merged}/${total} 通过`;
      l3Title = `执行产出任务已通过 ${merged}/${total}`;
    } else if (l3State.status === "RUNNING") {
      l3Badge = "执行中";
      l3Title = "执行层波次运行中";
    } else {
      l3Badge = "已就绪";
      l3Title = "执行层已就绪";
    }
  }

  const frozenVersion = l1State?.frozen_bundle?.spec_version || "";
  const l2Version = l2Ready ? l2State?.spec_version || "" : "";
  const bridgeAligned = Boolean(frozenVersion && l2Version && frozenVersion === l2Version && l2State?.status !== "IDLE");
  const bridgeReady = Boolean(selectedProjectId && frozenVersion && !bridgeAligned);
  let bridgeText = "→";
  let bridgeTitle = "策划定稿后可在此一键送入制作";
  if (bridgeAligned) {
    bridgeText = "✓";
    bridgeTitle = "策划方案与制作版本已同步";
  } else if (bridgeReady) {
    bridgeText = l2Version ? "同步新版 →" : "送入制作 →";
    bridgeTitle = "将冻结策划包送入制作排程层";
  }

  const switchLayer = (layer: LayerName) => {
    setModelCenterOpen(false);
    setEngineCenterOpen(false);
    setProjectsDrawerOpen(false);
    setActiveLayer(layer);
  };

  const handleBridge = async () => {
    if (!selectedProjectId || !frozenVersion) return;
    if (bridgeAligned) {
      switchLayer("l2");
      return;
    }
    const res = await runAction(() => apiClient.handshakeL2(selectedProjectId), "送入制作排程失败");
    if (res) {
      await Promise.all([refreshL2(selectedProjectId), refreshOverview(selectedProjectId)]);
      pushToast("已送入制作排程并完成交接安检", "ok");
      switchLayer("l2");
    }
  };

  return (
    <header className="studio-bar">
      <div className="studio-left">
        <span className="studio-suit" aria-hidden="true">✦</span>
        <span className="studio-brand">游策工作台</span>
        <button
          id="studio-active-project"
          type="button"
          className={`studio-project-pill${selectedProjectId ? "" : " hidden"}`}
          title={projectName ? `点击切换项目（当前：${projectName}）` : "点击切换项目"}
          aria-haspopup="dialog"
          aria-expanded={projectsDrawerOpen}
          onClick={() => setProjectsDrawerOpen(!projectsDrawerOpen)}
        >
          {projectName || selectedProjectId}
        </button>
      </div>

      <nav className="pipeline-nav" aria-label="三层工作流切换">
        <button
          id="btn-layer-delib"
          type="button"
          className={`layer-tab${activeLayer === "l1" && !modelCenterOpen && !engineCenterOpen ? " active" : ""}`}
          onClick={() => switchLayer("l1")}
        >
          <span className="layer-idx">01</span>
          <span className="layer-name">策划构思</span>
          <span id="l1-status-badge" className="layer-badge" title={l1Title}>{l1Badge}</span>
        </button>

        <button
          id="btn-bridge-push"
          type="button"
          className={`bridge-connector${bridgeReady ? " ready" : ""}${bridgeAligned ? " aligned" : ""}`}
          title={bridgeTitle}
          disabled={!bridgeReady && !bridgeAligned}
          onClick={() => void handleBridge()}
        >
          <span className="bridge-arrow" id="bridge-arrow-text">{bridgeText}</span>
        </button>

        <button
          id="btn-layer-orch"
          type="button"
          className={`layer-tab${activeLayer === "l2" && !modelCenterOpen && !engineCenterOpen ? " active" : ""}`}
          onClick={() => switchLayer("l2")}
        >
          <span className="layer-idx">02</span>
          <span className="layer-name">制作排程</span>
          <span id="l2-status-badge" className="layer-badge" title={l2Title}>{l2Badge}</span>
        </button>

        <span className="bridge-sep" id="bridge-l2-l3" aria-hidden="true">→</span>

        <button
          id="btn-layer-exec"
          type="button"
          className={`layer-tab${activeLayer === "l3" && !modelCenterOpen && !engineCenterOpen ? " active" : ""}`}
          onClick={() => switchLayer("l3")}
        >
          <span className="layer-idx">03</span>
          <span className="layer-name">执行产出</span>
          <span id="l3-status-badge" className="layer-badge" title={l3Title}>{l3Badge}</span>
        </button>
      </nav>

      <div className="studio-right">
        <button
          id="btn-studio-models"
          type="button"
          className={`studio-btn${modelCenterOpen ? " gold-outline" : ""}`}
          title="扫描本机可用模型与 CLI，配置三层 Agent 能力槽位"
          onClick={() => setModelCenterOpen(!modelCenterOpen)}
        >
          <span>模型中心</span>
          <span id="models-count-pill" className="count-dot">{enabledModelCount}</span>
        </button>
        <button
          id="btn-studio-plugins"
          type="button"
          className={`studio-btn${engineCenterOpen ? " gold-outline" : ""}`}
          title="点击切换游戏引擎技术栈（HTML5 Web / Godot 4 等）"
          onClick={() => setEngineCenterOpen(!engineCenterOpen)}
        >
          <span>引擎</span>
          <span id="studio-active-engine" className="count-dot">{activeEngineLabel || "Web"}</span>
          <span id="plugins-count-pill" className="count-dot">{engineCount || 1}</span>
        </button>
        <div className="links-wrap">
          <button
            id="btn-links-toggle"
            type="button"
            className={`studio-btn${projectsDrawerOpen ? " gold-outline" : ""}`}
            aria-expanded={projectsDrawerOpen}
            onClick={() => setProjectsDrawerOpen(!projectsDrawerOpen)}
          >
            <span>全部项目</span>
            <span id="links-count-pill" className="count-dot">{projects.length}</span>
          </button>
          <ProjectsDrawer />
        </div>
      </div>
    </header>
  );
}
