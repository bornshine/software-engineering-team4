import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  ARCH_LAYOUT,
  buildArchModel,
  clamp,
  computeArchLayout,
  computeArchStats,
  routeArchEdges,
  type ArchNodeView,
} from "../components/arch/archModel";
import {
  formatMin,
  l2StatusLabelOf,
  legacyStateOf,
} from "../components/l2/l2Helpers";
import { useWorkspace } from "../state/WorkspaceContext";

interface ArchitectureViewProps {
  onNavigate: (path: string) => void;
}

type EdgeFilter = "all" | "dependency" | "contract" | "arbitration" | "focus_only";
type ArchFocus =
  | { type: "module"; id: string }
  | { type: "task"; id: string }
  | { type: "edge"; id: string }
  | { type: "overview" }
  | null;

interface DragState {
  mode: "pan" | "card";
  pointerId: number;
  startX: number;
  startY: number;
  origPanX: number;
  origPanY: number;
  cardId?: string;
  origX?: number;
  origY?: number;
  moved: boolean;
}

const EDGE_FILTERS: [EdgeFilter, string][] = [
  ["all", "全部连线"],
  ["dependency", "硬依赖"],
  ["contract", "接口契约"],
  ["arbitration", "仲裁约束"],
  ["focus_only", "仅看选中"],
];

const EDGE_MARKER_COLORS: Record<string, string> = {
  dependency: "#7ba6c2",
  contract: "#d4b475",
  arbitration: "#b792c2",
  blocked: "#cf624d",
  xedge: "#64ada2",
};

function storageKey(pid: string): string {
  return `arch_canvas_pos_v1:${pid || "default"}`;
}

function loadSavedPos(pid: string): Record<string, { x: number; y: number }> {
  try {
    const raw = window.localStorage.getItem(storageKey(pid));
    const parsed: unknown = raw ? JSON.parse(raw) : {};
    if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
      const out: Record<string, { x: number; y: number }> = {};
      for (const [k, v] of Object.entries(parsed as Record<string, unknown>)) {
        const val = v as { x?: unknown; y?: unknown };
        if (val && Number.isFinite(Number(val.x)) && Number.isFinite(Number(val.y))) {
          out[k] = { x: Number(val.x), y: Number(val.y) };
        }
      }
      return out;
    }
    return {};
  } catch {
    return {};
  }
}

function savePos(pid: string, map: Record<string, { x: number; y: number }>): void {
  try {
    window.localStorage.setItem(storageKey(pid), JSON.stringify(map || {}));
  } catch {
    // ignore quota
  }
}

export function ArchitectureView({ onNavigate }: ArchitectureViewProps) {
  const {
    selectedProjectId,
    projects,
    selectProject,
    overview,
    l2State,
    refreshOverview,
    refreshL2,
    refreshL3,
    setActiveLayer,
    pushToast,
    isBusy,
  } = useWorkspace();

  const [zoom, setZoom] = useState(1);
  const [pan, setPan] = useState({ x: 0, y: 0 });
  const [collapsed, setCollapsed] = useState<Record<string, boolean>>({});
  const [customPos, setCustomPos] = useState<Record<string, { x: number; y: number }>>({});
  const [edgeFilter, setEdgeFilter] = useState<EdgeFilter>("all");
  const [showLabels, setShowLabels] = useState(false);
  const [showIntegNodes, setShowIntegNodes] = useState(true);
  const [focus, setFocus] = useState<ArchFocus>(null);
  const [hover, setHover] = useState<{ type: "edge" | "node"; id: string } | null>(null);
  const [panning, setPanning] = useState(false);
  const [draggingCardId, setDraggingCardId] = useState<string | null>(null);

  const viewportRef = useRef<HTMLElement | null>(null);
  const zoomRef = useRef(1);
  const panRef = useRef({ x: 0, y: 0 });
  const layoutRef = useRef<ReturnType<typeof computeArchLayout> | null>(null);
  const customPosRef = useRef<Record<string, { x: number; y: number }>>({});
  const dragRef = useRef<DragState | null>(null);
  const suppressClickUntilRef = useRef(0);
  const hasFittedRef = useRef(false);

  const nodes = useMemo(() => l2State?.nodes ?? [], [l2State]);
  const edges = useMemo(() => l2State?.edges ?? [], [l2State]);
  const model = useMemo(() => buildArchModel(nodes, edges), [nodes, edges]);
  const { nodeViews, edgeViews } = model;

  const hasNodes = nodes.length > 0;
  const loaded = Boolean(overview || l2State);

  const layout = useMemo(
    () =>
      computeArchLayout(nodeViews, {
        collapsed,
        customPos,
        showIntegNodes,
      }),
    [nodeViews, collapsed, customPos, showIntegNodes]
  );
  layoutRef.current = layout;
  zoomRef.current = zoom;
  panRef.current = pan;
  customPosRef.current = customPos;

  const routedEdges = useMemo(
    () => routeArchEdges(edgeViews, nodeViews, layout.rects, showIntegNodes),
    [edgeViews, nodeViews, layout.rects, showIntegNodes]
  );

  const stats = useMemo(
    () => computeArchStats(nodeViews, edgeViews, showIntegNodes),
    [nodeViews, edgeViews, showIntegNodes]
  );

  const nodeById = useMemo(() => new Map(nodeViews.map((n) => [n.id, n])), [nodeViews]);

  const focusSets = useMemo(() => {
    if (!focus || focus.type === "overview") return null;
    const mods = new Set<string>();
    const edgesSet = new Set<string>();
    const tasks = new Set<string>();
    const addNeighbors = (nid: string) => {
      mods.add(nid);
      for (const e of edgeViews) {
        if (e.from === nid || e.to === nid) {
          edgesSet.add(e.id);
          mods.add(e.from);
          mods.add(e.to);
        }
      }
    };
    if (focus.type === "module") {
      addNeighbors(focus.id);
    } else if (focus.type === "task") {
      tasks.add(focus.id);
      const owner = nodeViews.find((n) => n.tasks.some((t) => t.task_id === focus.id));
      if (owner) addNeighbors(owner.id);
    } else if (focus.type === "edge") {
      edgesSet.add(focus.id);
      const e = edgeViews.find((x) => x.id === focus.id);
      if (e) {
        mods.add(e.from);
        mods.add(e.to);
      }
    }
    return { mods, edges: edgesSet, tasks };
  }, [focus, edgeViews, nodeViews]);

  // reset view-local state when project changes
  useEffect(() => {
    setFocus(null);
    setCollapsed({});
    setEdgeFilter("all");
    setHover(null);
    hasFittedRef.current = false;
    const saved = loadSavedPos(selectedProjectId);
    customPosRef.current = saved;
    setCustomPos(saved);
  }, [selectedProjectId]);

  const zoomAt = useCallback((factor: number, clientX?: number, clientY?: number) => {
    const vp = viewportRef.current;
    const oldZ = zoomRef.current;
    const newZ = clamp(
      Math.round(oldZ * factor * 100) / 100,
      ARCH_LAYOUT.zoomMin,
      ARCH_LAYOUT.zoomMax
    );
    if (Math.abs(newZ - oldZ) < 0.001) return;
    let cx = vp ? (vp.clientWidth || 1200) / 2 : 600;
    let cy = vp ? (vp.clientHeight || 720) / 2 : 360;
    if (vp && clientX !== undefined && clientY !== undefined) {
      const rect = vp.getBoundingClientRect();
      cx = clientX - rect.left;
      cy = clientY - rect.top;
    }
    const curPan = panRef.current;
    const worldX = (cx - curPan.x) / oldZ;
    const worldY = (cy - curPan.y) / oldZ;
    const newPan = { x: cx - worldX * newZ, y: cy - worldY * newZ };
    zoomRef.current = newZ;
    panRef.current = newPan;
    setZoom(newZ);
    setPan(newPan);
  }, []);

  const fitToView = useCallback(() => {
    const vp = viewportRef.current;
    const lay = layoutRef.current;
    if (!vp || !lay) return;
    const vw = vp.clientWidth || 1200;
    const vh = vp.clientHeight || 720;
    const b = lay.bounds;
    const pad = 48;
    const scaleX = (vw - pad * 2) / Math.max(200, b.width);
    const scaleY = (vh - pad * 2 - 64) / Math.max(200, b.height);
    const z = clamp(Math.min(scaleX, scaleY, 1.05), ARCH_LAYOUT.zoomMin, 1.25);
    const nz = Math.round(z * 100) / 100;
    const np = {
      x: (vw - b.width * nz) / 2 - b.minX * nz,
      y: (vh - 44 - b.height * nz) / 2 - b.minY * nz + 16,
    };
    zoomRef.current = nz;
    panRef.current = np;
    setZoom(nz);
    setPan(np);
  }, []);

  // Auto-fit once when nodes first become available / project changes
  useEffect(() => {
    if (!hasNodes || !loaded) return;
    if (hasFittedRef.current) return;
    hasFittedRef.current = true;
    const raf = window.requestAnimationFrame(() => fitToView());
    return () => window.cancelAnimationFrame(raf);
  }, [hasNodes, loaded, selectedProjectId, fitToView]);

  // Native non-passive wheel zoom around cursor
  useEffect(() => {
    const vp = viewportRef.current;
    if (!vp) return;
    const onWheel = (ev: WheelEvent) => {
      ev.preventDefault();
      const factor = ev.deltaY < 0 ? 1.12 : 1 / 1.12;
      zoomAt(factor, ev.clientX, ev.clientY);
    };
    vp.addEventListener("wheel", onWheel, { passive: false });
    return () => vp.removeEventListener("wheel", onWheel);
  }, [zoomAt]);

  // Keyboard shortcuts
  useEffect(() => {
    const onKey = (ev: KeyboardEvent) => {
      const target = ev.target as HTMLElement | null;
      if (target && ["INPUT", "TEXTAREA", "SELECT"].includes(target.tagName)) return;
      if (ev.key === "+" || ev.key === "=") {
        ev.preventDefault();
        zoomAt(1.15);
      } else if (ev.key === "-") {
        ev.preventDefault();
        zoomAt(1 / 1.15);
      } else if (ev.key === "0") {
        ev.preventDefault();
        fitToView();
      } else if (ev.key === "Escape") {
        setFocus(null);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [zoomAt, fitToView]);

  const resetLayout = () => {
    const empty: Record<string, { x: number; y: number }> = {};
    customPosRef.current = empty;
    setCustomPos(empty);
    savePos(selectedProjectId, empty);
    window.requestAnimationFrame(() => fitToView());
  };

  const resetZoom100 = () => {
    const vp = viewportRef.current;
    const lay = layoutRef.current;
    if (!vp || !lay) return;
    const vw = vp.clientWidth || 1200;
    const vh = vp.clientHeight || 720;
    const b = lay.bounds;
    const np = { x: (vw - b.width) / 2 - b.minX, y: (vh - b.height) / 2 - b.minY };
    zoomRef.current = 1;
    panRef.current = np;
    setZoom(1);
    setPan(np);
  };

  const toggleCollapse = (nodeId: string) => {
    setCollapsed((prev) => ({ ...prev, [nodeId]: !prev[nodeId] }));
  };

  const modNodes = nodeViews.filter((n) => n.kind !== "integration_check");
  const anyExpanded = modNodes.some((n) => !collapsed[n.id]);
  const toggleAllTasks = () => {
    const next: Record<string, boolean> = {};
    modNodes.forEach((n) => {
      next[n.id] = anyExpanded;
    });
    setCollapsed(next);
  };

  const handleRefresh = async () => {
    if (!selectedProjectId) return;
    await Promise.all([
      refreshOverview(selectedProjectId),
      refreshL2(selectedProjectId),
      refreshL3(selectedProjectId),
    ]);
    pushToast("已刷新架构与项目实时状态", "ok");
  };

  const handleGoL2 = () => {
    setActiveLayer("l2");
    onNavigate("/");
  };

  // ---------- Pointer interactions (pan / card drag) ----------
  const handlePointerDown = (ev: React.PointerEvent<HTMLElement>) => {
    if (ev.button !== 0) return;
    const target = ev.target as HTMLElement;
    if (target.closest(".hud-bottom-left, .hud-stats, .arch-empty-state")) return;
    const cardEl = target.closest("[data-drag-card]") as HTMLElement | null;
    if (cardEl && !target.closest(".task-item, button")) {
      const cardId = cardEl.getAttribute("data-drag-card") || "";
      const rect = layout.rects.get(cardId);
      if (!rect) return;
      dragRef.current = {
        mode: "card",
        pointerId: ev.pointerId,
        startX: ev.clientX,
        startY: ev.clientY,
        origPanX: 0,
        origPanY: 0,
        cardId,
        origX: rect.x,
        origY: rect.y,
        moved: false,
      };
      setDraggingCardId(cardId);
      try {
        ev.currentTarget.setPointerCapture(ev.pointerId);
      } catch {
        // ignore
      }
      return;
    }
    if (target.closest(".task-item, button")) return;
    dragRef.current = {
      mode: "pan",
      pointerId: ev.pointerId,
      startX: ev.clientX,
      startY: ev.clientY,
      origPanX: pan.x,
      origPanY: pan.y,
      moved: false,
    };
    try {
      ev.currentTarget.setPointerCapture(ev.pointerId);
    } catch {
      // ignore
    }
  };

  const handlePointerMove = (ev: React.PointerEvent<HTMLElement>) => {
    const ds = dragRef.current;
    if (!ds || ds.pointerId !== ev.pointerId) return;
    const dx = ev.clientX - ds.startX;
    const dy = ev.clientY - ds.startY;
    if (!ds.moved && Math.hypot(dx, dy) > 5) {
      ds.moved = true;
      if (ds.mode === "pan") setPanning(true);
    }
    if (!ds.moved) return;
    if (ds.mode === "pan") {
      const next = { x: ds.origPanX + dx, y: ds.origPanY + dy };
      panRef.current = next;
      setPan(next);
    } else if (ds.mode === "card" && ds.cardId) {
      const z = zoomRef.current;
      const nx = Math.round(((ds.origX ?? 0) + dx / z) * 10) / 10;
      const ny = Math.round(((ds.origY ?? 0) + dy / z) * 10) / 10;
      const next = { ...customPosRef.current, [ds.cardId]: { x: nx, y: ny } };
      customPosRef.current = next;
      setCustomPos(next);
    }
  };

  const endDrag = (ev: React.PointerEvent<HTMLElement>) => {
    const ds = dragRef.current;
    if (!ds || ds.pointerId !== ev.pointerId) return;
    dragRef.current = null;
    setPanning(false);
    setDraggingCardId(null);
    try {
      ev.currentTarget.releasePointerCapture(ds.pointerId);
    } catch {
      // ignore
    }
    if (ds.moved) {
      suppressClickUntilRef.current = Date.now() + 140;
      if (ds.mode === "card") {
        savePos(selectedProjectId, customPosRef.current);
      }
    }
  };

  const handleViewportClick = (ev: React.MouseEvent<HTMLElement>) => {
    if (Date.now() < suppressClickUntilRef.current) return;
    const target = ev.target as HTMLElement;
    if (
      target.closest(
        ".hud-bottom-left, .hud-stats, .arch-empty-state, .mod-card, .x-card, .edge-group"
      )
    ) {
      return;
    }
    if (focus) setFocus(null);
  };

  const renderEdges = routedEdges.filter((e) => {
    if (e.isX && !showIntegNodes) return false;
    const typeMatch =
      edgeFilter === "all" || edgeFilter === "focus_only" || e.kind === edgeFilter;
    if (!typeMatch) return false;
    const isRel = Boolean(focusSets && focusSets.edges.has(e.id));
    if (edgeFilter === "focus_only" && !isRel) return false;
    return true;
  });

  const subtitle = !selectedProjectId
    ? "暂无已加载项目"
    : !loaded
    ? "正在同步架构与实时状态…"
    : !l2State
    ? "正在同步 L2 排程状态…"
    : nodeViews.length === 0
    ? `${overview?.project_name || selectedProjectId} · ${l2StatusLabelOf(l2State.status)} · 尚未生成排期`
    : `${overview?.project_name || selectedProjectId} · ${l2StatusLabelOf(l2State.status)} · ${
        nodeViews.length
      } 节点 / ${edgeViews.length} 连线 · ${l2State.spec_version || "—"}`;

  const bannerText =
    l2State && l2State.schedule?.over_budget
      ? `⚠ 当前排期预计超出时间预算 ${Math.abs(
          l2State.schedule.budget_margin_minutes
        ).toFixed(1)} 分钟，可能存在待拍板的紧急裁决案件。`
      : "";

  const hasArch = Boolean(selectedProjectId) && hasNodes;
  const showEmpty = !hasArch;
  let emptyTitle = "";
  let emptyDesc = "";
  if (!selectedProjectId) {
    emptyTitle = "当前没有可展示的项目";
    emptyDesc =
      "请先在工作台新建或选择一个项目，完成 L1 策划冻结并进入 L2 制作排程后，再来查看全屏架构关系画布。";
  } else if (!loaded) {
    emptyTitle = "正在同步项目架构数据…";
    emptyDesc =
      "正在从后端 /api/v1 读取项目总览与 L2 排程状态，请稍候；若长时间无响应可点击刷新数据。";
  } else if (!l2State) {
    emptyTitle = "正在同步 L2 排程状态…";
    emptyDesc =
      "项目总览已读取，正在等待 L2 制作排程状态；若长时间未更新，请返回工作台确认 L2 状态或点击刷新数据。";
  } else {
    emptyTitle = "尚未生成制作工作流架构";
    emptyDesc =
      "项目已进入 L2，但尚未生成垂直切片排期。请先在制作排程完成门禁 1 选定引擎并生成垂直切片排期，随后即可在此查看模块卡片、依赖连线与详情抽屉。";
  }

  const findTaskOwner = (taskId: string): ArchNodeView | null =>
    nodeViews.find((n) => n.tasks.some((t) => t.task_id === taskId)) ?? null;

  const renderDrawerContent = () => {
    if (!focus) return null;
    if (focus.type === "overview") {
      const openCases =
        l2State?.adjudication_cases.filter((c) => c.status === "open") ?? [];
      return (
        <>
          <div className="drawer-head">
            <div className="drawer-head-row">
              <div className="drawer-tags">
                <span className="drawer-kind">架构概览</span>
                <span className="d-chip">
                  {l2State ? l2StatusLabelOf(l2State.status) : "—"}
                </span>
                <span className="d-chip">{l2State?.spec_version || "—"}</span>
              </div>
              <button
                type="button"
                className="drawer-close"
                data-close-drawer="1"
                onClick={() => setFocus(null)}
              >
                关闭 ×
              </button>
            </div>
            <h2 className="drawer-title">模块拆解策略与快速导航</h2>
          </div>
          <div className="drawer-summary">
            {overview?.project_name || selectedProjectId || "当前项目"} · {nodeViews.length}{" "}
            个垂直切片节点 · {edgeViews.length} 条跨模块连线
            {l2State?.schedule
              ? ` · 预计总耗时 ${formatMin(
                  l2State.schedule.estimated_total_minutes
                )}（预算 ${formatMin(l2State.schedule.time_budget_minutes)}，余量 ${formatMin(
                  l2State.schedule.budget_margin_minutes
                )}）`
              : ""}
            {overview?.idea_text ? ` · 创意：${overview.idea_text}` : ""}
          </div>
          {l2State?.schedule?.over_budget && (
            <div className="d-note-warn">
              当前排期预计超出时间预算{" "}
              {Math.abs(l2State.schedule.budget_margin_minutes).toFixed(1)}{" "}
              分钟，可能已转入紧急裁决室。
            </div>
          )}
          {openCases.length > 0 && (
            <div className="d-note-warn">
              有 {openCases.length} 个紧急裁决案件待拍板：
              {openCases.map((c) => c.title).join("；")}
            </div>
          )}
          <div className="drawer-section">
            <div className="drawer-sec-title">当前统计</div>
            <div className="chip-wrap">
              <span className="d-chip">
                已完成模块 {stats.modulesDone}/{stats.modulesTotal}
              </span>
              <span className="d-chip">
                任务进度 {stats.tasksDone}/{stats.tasksTotal}
              </span>
              <span className="d-chip">跨模块连线 {stats.edgesTotal}</span>
              {stats.xTotal > 0 && (
                <span className="d-chip">
                  联调检查点 {stats.xDone}/{stats.xTotal}
                </span>
              )}
              <span className="d-chip">
                验收场景 {l2State?.acceptance_scenarios.length ?? 0}
              </span>
              <span className="d-chip">
                裁决案件 {l2State?.adjudication_cases.length ?? 0}
              </span>
            </div>
          </div>
          {l2State?.schedule && l2State.schedule.calibration_notes.length > 0 && (
            <div className="drawer-section">
              <div className="drawer-sec-title">排期校准说明</div>
              <ul className="d-list">
                {l2State.schedule.calibration_notes.map((n, i) => (
                  <li key={i}>{n}</li>
                ))}
              </ul>
            </div>
          )}
          <div className="drawer-section">
            <div className="drawer-sec-title">
              <span>全部模块快速定位</span>
              <span className="drawer-sec-count">{nodeViews.length} 个</span>
            </div>
            <div className="chip-wrap">
              {nodeViews.map((n) => (
                <button
                  key={n.id}
                  type="button"
                  className="d-chip d-chip-btn"
                  onClick={() => setFocus({ type: "module", id: n.id })}
                >
                  {n.title}
                </button>
              ))}
            </div>
          </div>
          <div className="drawer-section">
            <div className="drawer-sec-title">画布操作指南</div>
            <ul className="d-list">
              <li>按住任意模块卡片拖动，可自由调整模块位置，所有连线会实时规整重排。</li>
              <li>直接滚动鼠标滚轮可围绕光标位置放大或缩小；按住画布空白处可平移视野。</li>
              <li>点击模块卡片或卡片内的任意小任务，右侧即刻展示完整介绍与当前实时状态。</li>
              <li>
                顶部可按「硬依赖 / 接口契约 / 仲裁约束 / 仅看选中」过滤连线，让复杂依赖一目了然。
              </li>
            </ul>
          </div>
        </>
      );
    }

    if (focus.type === "module") {
      const node = nodeById.get(focus.id);
      if (!node) return null;
      const upstream = nodeViews.filter((n) =>
        edgeViews.some((e) => e.from === n.id && e.to === node.id)
      );
      const downstream = nodeViews.filter((n) =>
        edgeViews.some((e) => e.from === node.id && e.to === n.id)
      );
      return (
        <>
          <div className="drawer-head">
            <div className="drawer-head-row">
              <div className="drawer-tags">
                <span className="drawer-kind">{node.kindLabel}</span>
                <span className={`mod-state-pill st-${node.state}`}>{node.stateZh}</span>
                {node.core && <span className="mod-core-tag">核心模块</span>}
                {node.pilot && <span className="mod-pilot-tag is-pilot">试点切片</span>}
                {node.isInspectAnchor && <span className="mod-core-tag">★ 亮点检验</span>}
              </div>
              <button
                type="button"
                className="drawer-close"
                data-close-drawer="1"
                onClick={() => setFocus(null)}
              >
                关闭 ×
              </button>
            </div>
            <h2 className="drawer-title">{node.title}</h2>
            <div className="drawer-code-sub">
              节点编号：{node.id} · Wave {node.wave + 1} · 预计 {formatMin(node.estMinutes)} ·
              实测 {formatMin(node.actualMinutes)}
            </div>
          </div>
          {node.checkHint && (
            <div className="drawer-summary">
              <strong>检验要点：</strong>
              {node.checkHint}
            </div>
          )}
          <div className="drawer-section">
            <div className="drawer-sec-title">上下游依赖关系</div>
            <div className="d-muted">上游依赖：</div>
            <div className="chip-wrap">
              {upstream.length === 0 && <span className="d-muted">无（起点）</span>}
              {upstream.map((u) => (
                <button
                  key={u.id}
                  type="button"
                  className="d-chip d-chip-btn"
                  onClick={() => setFocus({ type: "module", id: u.id })}
                >
                  {u.title}
                </button>
              ))}
            </div>
            <div className="d-muted" style={{ marginTop: 6 }}>
              下游模块：
            </div>
            <div className="chip-wrap">
              {downstream.length === 0 && <span className="d-muted">无（终端）</span>}
              {downstream.map((d) => (
                <button
                  key={d.id}
                  type="button"
                  className="d-chip d-chip-btn"
                  onClick={() => setFocus({ type: "module", id: d.id })}
                >
                  {d.title}
                </button>
              ))}
            </div>
          </div>
          <div className="drawer-section">
            <div className="drawer-sec-title">
              <span>节点内小任务（点击查看详情与当前状态）</span>
              <span className="drawer-sec-count">{node.tasks.length} 项</span>
            </div>
            {node.tasks.length === 0 ? (
              <div className="d-muted">该节点暂无拆解小任务。</div>
            ) : (
              <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
                {node.tasks.map((t) => (
                  <button
                    key={t.task_id}
                    type="button"
                    className="task-item"
                    onClick={() => setFocus({ type: "task", id: t.task_id })}
                  >
                    <span className={`st-dot st-${t.state}`}></span>
                    <span className="task-disc">{t.disciplineLabel}</span>
                    <span className="task-name">{t.title}</span>
                    <span className={`task-status-badge st-${t.state}`}>{t.stateZh}</span>
                  </button>
                ))}
              </div>
            )}
          </div>
          <div className="drawer-section">
            <div className="drawer-sec-title">排期与关键路径</div>
            <div className="d-muted">
              CPM：最早 {node.earliestStart.toFixed(1)}m → {node.earliestEnd.toFixed(1)}m ·
              浮动 {node.slackMinutes.toFixed(1)}m
              {node.isCritical ? " · 关键路径" : ""}
            </div>
            <div className="chip-wrap" style={{ marginTop: 6 }}>
              <span className="d-chip">Wave {node.wave + 1}</span>
              <span className="d-chip">预计 {formatMin(node.estMinutes)}</span>
              <span className="d-chip">实测 {formatMin(node.actualMinutes)}</span>
              {node.isInspectAnchor && (
                <span className="d-chip">★ {node.highlightTitle || "亮点检验锚点"}</span>
              )}
            </div>
          </div>
          {node.exportedInterfaces.length > 0 && (
            <div className="drawer-section">
              <div className="drawer-sec-title">
                <span>导出接口表</span>
                <span className="drawer-sec-count">{node.exportedInterfaces.length} 条</span>
              </div>
              {node.exportedInterfaces.map((iface) => (
                <div key={`${iface.module_id}:${iface.file_path}`} className="d-muted">
                  <code>{iface.module_id}</code> · {iface.file_path} →{" "}
                  {iface.exports.join(", ") || "—"}
                  {iface.events.length > 0 ? `（事件：${iface.events.join(", ")}）` : ""}
                </div>
              ))}
            </div>
          )}
          <div className="drawer-section">
            <div className="drawer-sec-title">关联 ID</div>
            <div className="d-muted">模块：{node.moduleIds.join("、") || "—"}</div>
            <div className="d-muted">需求：{node.reqIds.join("、") || "—"}</div>
            <div className="d-muted">资产：{node.assetIds.join("、") || "—"}</div>
          </div>
        </>
      );
    }

    if (focus.type === "task") {
      const owner = findTaskOwner(focus.id);
      const task = owner?.tasks.find((t) => t.task_id === focus.id) ?? null;
      if (!owner || !task) return null;
      return (
        <>
          <div className="drawer-head">
            <div className="drawer-head-row">
              <div className="drawer-tags">
                <span className="drawer-kind">小任务详情</span>
                <span className={`task-status-badge st-${task.state}`}>{task.stateZh}</span>
              </div>
              <button
                type="button"
                className="drawer-close"
                data-close-drawer="1"
                onClick={() => setFocus(null)}
              >
                关闭 ×
              </button>
            </div>
            <button
              type="button"
              className="drawer-back-btn"
              data-jump-module={owner.id}
              onClick={() => setFocus({ type: "module", id: owner.id })}
            >
              ← 返回所属模块「{owner.title}」
            </button>
            <h2 className="drawer-title">{task.title}</h2>
            <div className="drawer-code-sub">
              任务编号：{task.task_id} · 所属节点：{owner.id}
            </div>
          </div>
          <div className="drawer-summary">{task.requirementSummary || "暂无任务说明"}</div>
          <div className="drawer-section">
            <div className="drawer-sec-title">任务属性</div>
            <div className="chip-wrap">
              <span className="d-chip">工种 {task.disciplineLabel}</span>
              <span className="d-chip">预计 {formatMin(task.estMinutes)}</span>
              <span className="d-chip">状态 {task.stateZh}</span>
              <span className="d-chip">所属波次 Wave {owner.wave + 1}</span>
              <span className="d-chip">节点 {owner.title}</span>
            </div>
          </div>
          <div className="drawer-section">
            <div className="drawer-sec-title">
              <span>独占写入目录</span>
              <span className="drawer-sec-count">{task.writeScopes.length} 项</span>
            </div>
            <div className="chip-wrap">
              {task.writeScopes.length > 0 ? (
                task.writeScopes.map((w, i) => (
                  <span key={i} className="d-chip">
                    {w}
                  </span>
                ))
              ) : (
                <span className="d-muted">无</span>
              )}
            </div>
          </div>
          <div className="drawer-section">
            <div className="drawer-sec-title">验收条款</div>
            {task.acceptanceClauses.length > 0 ? (
              <ul className="d-list">
                {task.acceptanceClauses.map((c, i) => (
                  <li key={i}>{c}</li>
                ))}
              </ul>
            ) : (
              <div className="d-muted">暂无验收条款。</div>
            )}
          </div>
          <div className="drawer-section">
            <div className="drawer-sec-title">关联需求与资产</div>
            <div className="d-muted">需求：{task.reqIds.join("、") || "—"}</div>
            <div className="d-muted">资产：{task.assetIds.join("、") || "—"}</div>
          </div>
        </>
      );
    }

    if (focus.type === "edge") {
      const edge = edgeViews.find((e) => e.id === focus.id);
      if (!edge) return null;
      const src = nodeById.get(edge.from);
      const tgt = nodeById.get(edge.to);
      return (
        <>
          <div className="drawer-head">
            <div className="drawer-head-row">
              <div className="drawer-tags">
                <span className="drawer-kind">跨模块关联</span>
                <span className="d-chip">
                  {edge.kind === "dependency"
                    ? "硬依赖"
                    : edge.kind === "contract"
                    ? "接口契约"
                    : "仲裁约束"}
                </span>
              </div>
              <button
                type="button"
                className="drawer-close"
                data-close-drawer="1"
                onClick={() => setFocus(null)}
              >
                关闭 ×
              </button>
            </div>
            <h2 className="drawer-title">
              {src?.title || edge.from} → {tgt?.title || edge.to}
            </h2>
            <div className="drawer-code-sub">关联类型：{edge.label}</div>
          </div>
          <div className="drawer-summary">原始依赖原因：{edge.reason || "—"}</div>
          <div className="drawer-section">
            <div className="drawer-sec-title">关联模块</div>
            <div className="chip-wrap">
              {src && (
                <button
                  type="button"
                  className="d-chip d-chip-btn"
                  onClick={() => setFocus({ type: "module", id: src.id })}
                >
                  {src.title}
                </button>
              )}
              {tgt && (
                <button
                  type="button"
                  className="d-chip d-chip-btn"
                  onClick={() => setFocus({ type: "module", id: tgt.id })}
                >
                  {tgt.title}
                </button>
              )}
            </div>
          </div>
        </>
      );
    }

    return null;
  };

  const drawerOpen = Boolean(focus);

  return (
    <div className="legacy-arch">
      <div id="arch-app" className={`arch-studio${showLabels ? " show-edge-labels" : ""}`}>
        <header className="arch-topbar">
          <div className="tb-left">
            <span className="tb-suit" aria-hidden="true">
              ✦
            </span>
            <div className="tb-title-group">
              <h1>制作工作流全屏画布</h1>
              <span id="arch-subtitle" className="tb-subtitle">
                {subtitle}
              </span>
            </div>
            <label className="tb-project-wrap" title="切换查看的项目">
              <span className="sr-only">当前项目</span>
              <select
                id="arch-project-select"
                className="tb-select"
                value={selectedProjectId}
                onChange={(e) => selectProject(e.target.value)}
              >
                {projects.length === 0 && <option value="">暂无项目</option>}
                {selectedProjectId &&
                  !projects.some((p) => p.project_id === selectedProjectId) && (
                    <option value={selectedProjectId}>
                      {overview?.project_name || selectedProjectId}
                    </option>
                  )}
                {projects.map((p) => (
                  <option key={p.project_id} value={p.project_id}>
                    {p.project_name || p.project_id}
                  </option>
                ))}
              </select>
            </label>
            <span id="arch-source-pill" className="tb-pill">
              {l2State?.selected_engine ? `引擎：${l2State.selected_engine}` : "L2 实时架构"}
            </span>
          </div>

          <div className="tb-center" role="toolbar" aria-label="连线筛选与显示选项">
            <div className="seg-group" id="arch-edge-filters" role="group" aria-label="关联类型筛选">
              {EDGE_FILTERS.map(([key, label]) => (
                <button
                  key={key}
                  type="button"
                  className={`seg-item${edgeFilter === key ? " active" : ""}`}
                  data-filter={key}
                  onClick={() => setEdgeFilter(key)}
                >
                  {key === "dependency" && <i className="sw sw-dep"></i>}
                  {key === "contract" && <i className="sw sw-con"></i>}
                  {key === "arbitration" && <i className="sw sw-arb"></i>}
                  {label}
                </button>
              ))}
            </div>
            <button
              type="button"
              id="btn-toggle-labels"
              className={`tb-toggle${showLabels ? " active" : ""}`}
              aria-pressed={showLabels}
              title="常驻显示连线上的中文关系标签（默认悬停或选中时显示）"
              onClick={() => setShowLabels((v) => !v)}
            >
              连线文字
            </button>
            <button
              type="button"
              id="btn-toggle-xintegr"
              className={`tb-toggle${showIntegNodes ? " active" : ""}`}
              aria-pressed={showIntegNodes}
              title="显示或隐藏跨模块联调检查点"
              onClick={() => setShowIntegNodes((v) => !v)}
            >
              联调节点
            </button>
          </div>

          <div className="tb-right">
            <button
              type="button"
              id="btn-reset-layout"
              className="tb-btn"
              title="清除手动拖动位置，恢复整齐自动排布"
              onClick={resetLayout}
            >
              重置排布
            </button>
            <button
              type="button"
              id="btn-fit-view"
              className="tb-btn"
              title="自动缩放并居中显示全部模块"
              onClick={fitToView}
            >
              适应全图
            </button>
            <button
              type="button"
              id="btn-refresh"
              className="tb-btn"
              title="刷新最新项目状态与架构数据"
              disabled={!selectedProjectId || isBusy}
              onClick={() => void handleRefresh()}
            >
              刷新
            </button>
            <button
              type="button"
              id="btn-open-overview"
              className="tb-btn gold-outline"
              title="展开或收起右侧详情栏"
              onClick={() =>
                setFocus((prev) => (prev && prev.type === "overview" ? null : { type: "overview" }))
              }
            >
              架构概览
            </button>
            <a
              id="btn-back-orch"
              className="tb-btn"
              href="/"
              title="返回第二层编排工程台"
              onClick={(e) => {
                e.preventDefault();
                onNavigate("/");
              }}
            >
              返回工作台
            </a>
          </div>
        </header>

        {bannerText && (
          <div id="arch-banner" className="arch-banner" role="status">
            {bannerText}
          </div>
        )}

        <main className="arch-stage">
          <section
            ref={viewportRef}
            className={`arch-viewport${panning ? " is-panning" : ""}`}
            id="arch-viewport"
            tabIndex={0}
            aria-label="交互式架构关系画布"
            onPointerDown={handlePointerDown}
            onPointerMove={handlePointerMove}
            onPointerUp={endDrag}
            onPointerCancel={endDrag}
            onPointerLeave={() => setHover(null)}
            onClick={handleViewportClick}
          >
            <div
              className="arch-grid-bg"
              id="arch-grid-bg"
              aria-hidden="true"
              style={{
                backgroundSize: `${Math.max(12, Math.round(28 * zoom))}px ${Math.max(
                  12,
                  Math.round(28 * zoom)
                )}px`,
                backgroundPosition: `${Math.round(pan.x)}px ${Math.round(pan.y)}px`,
              }}
            />

            <div
              className="arch-world"
              id="arch-world"
              style={{
                width: layout.width,
                height: layout.height,
                transform: `translate(${Math.round(pan.x * 10) / 10}px, ${
                  Math.round(pan.y * 10) / 10
                }px) scale(${zoom})`,
              }}
            >
              <div className="arch-bands-layer" id="arch-bands-layer">
                {layout.bands.map((b) => (
                  <div
                    key={b.wave}
                    className="wave-band"
                    style={{ left: b.x, top: b.y, width: b.w, height: b.h }}
                  >
                    <div className="wave-band-head">
                      <span className="wave-band-tag">{b.label}</span>
                      <span className="wave-band-desc">{b.desc}</span>
                    </div>
                  </div>
                ))}
              </div>

              <svg
                className="arch-edges-svg"
                id="arch-edges-svg"
                xmlns="http://www.w3.org/2000/svg"
                width={layout.width}
                height={layout.height}
                aria-hidden="true"
              >
                <defs>
                  {Object.entries(EDGE_MARKER_COLORS).map(([k, color]) => (
                    <marker
                      key={k}
                      id={`arrow-${k}`}
                      viewBox="0 0 10 10"
                      refX="8.5"
                      refY="5"
                      markerWidth="6.5"
                      markerHeight="6.5"
                      orient="auto-start-reverse"
                    >
                      <path d="M 0 1.2 L 9 5 L 0 8.8 z" fill={color} />
                    </marker>
                  ))}
                </defs>
                {renderEdges.map((e) => {
                  const isSel = focus?.type === "edge" && focus.id === e.id;
                  const isRel = Boolean(focusSets && focusSets.edges.has(e.id));
                  const dimmed = Boolean(focusSets) && !isRel;
                  const isHover =
                    (hover?.type === "edge" && hover.id === e.id) ||
                    (hover?.type === "node" && (hover.id === e.from || hover.id === e.to));
                  const tgtNode = nodeById.get(e.to);
                  const blocked = tgtNode?.status === "blocked";
                  const marker = e.isX ? "xedge" : blocked ? "blocked" : e.kind;
                  const lw = clamp(e.label.length * 12 + 18, 54, 176);
                  const cls = [
                    "edge-group",
                    `kind-${e.kind}`,
                    `status-${blocked ? "blocked" : "normal"}`,
                    e.isX ? "is-xedge" : "",
                    isSel ? "is-selected" : "",
                    isRel ? "is-related" : "",
                    isHover ? "is-hover" : "",
                    dimmed ? "is-dimmed" : "",
                  ]
                    .filter(Boolean)
                    .join(" ");
                  return (
                    <g
                      key={e.id}
                      className={cls}
                      data-edge-id={e.id}
                      data-from={e.from}
                      data-to={e.to}
                      onPointerEnter={() => setHover({ type: "edge", id: e.id })}
                      onClick={(ev) => {
                        ev.stopPropagation();
                        if (Date.now() < suppressClickUntilRef.current) return;
                        setFocus((prev) =>
                          prev && prev.type === "edge" && prev.id === e.id
                            ? null
                            : { type: "edge", id: e.id }
                        );
                      }}
                    >
                      <title>
                        {e.isX ? "联调关联：" : ""}
                        {e.fromTitle} → {e.toTitle}（{e.label}）
                      </title>
                      <path className="edge-hit" d={e.path} />
                      <path
                        className="edge-line"
                        d={e.path}
                        markerEnd={`url(#arrow-${marker})`}
                      />
                      <g
                        className="edge-label-pill"
                        transform={`translate(${Math.round(e.midX * 10) / 10}, ${
                          Math.round(e.midY * 10) / 10
                        })`}
                      >
                        <rect
                          className="edge-label-bg"
                          x={-lw / 2}
                          y={-11}
                          width={lw}
                          height={22}
                          rx={11}
                        />
                        <text className="edge-label-text" textAnchor="middle" y={4}>
                          {e.label}
                        </text>
                      </g>
                    </g>
                  );
                })}
              </svg>

              <div className="arch-nodes-layer" id="arch-nodes-layer">
                {nodeViews.map((node) => {
                  const rect = layout.rects.get(node.id);
                  if (!rect) return null;
                  const isSel = Boolean(
                    (focus?.type === "module" && focus.id === node.id) ||
                      (focus?.type === "task" &&
                        node.tasks.some((t) => t.task_id === focus.id))
                  );
                  const isRel = Boolean(focusSets && focusSets.mods.has(node.id) && !isSel);
                  const isDim = Boolean(focusSets && !focusSets.mods.has(node.id));
                  const isDragging = draggingCardId === node.id;

                  if (node.kind === "integration_check") {
                    const cls = [
                      "x-card",
                      isSel ? "is-selected" : "",
                      isRel ? "is-related" : "",
                      isDim ? "is-dimmed" : "",
                      isDragging ? "is-dragging" : "",
                    ]
                      .filter(Boolean)
                      .join(" ");
                    return (
                      <article
                        key={node.id}
                        className={cls}
                        data-drag-card={node.id}
                        data-drag-id={node.id}
                        data-xintegr-id={node.id}
                        style={{
                          left: rect.x,
                          top: rect.y,
                          width: rect.w,
                          height: rect.h,
                          borderRadius: 14,
                        }}
                        onClick={(ev) => {
                          ev.stopPropagation();
                          if (Date.now() < suppressClickUntilRef.current) return;
                          setFocus((prev) =>
                            prev && prev.type === "module" && prev.id === node.id
                              ? null
                              : { type: "module", id: node.id }
                          );
                        }}
                        onPointerEnter={() => setHover({ type: "node", id: node.id })}
                        onPointerLeave={() => setHover(null)}
                      >
                        <div className="x-top">
                          <span className="x-kind-tag">跨模块联调</span>
                          <span
                            className={`task-status-badge st-${legacyStateOf(node.status)}`}
                          >
                            {node.stateZh}
                          </span>
                        </div>
                        <div className="x-title" title={`${node.title}（${node.id}）`}>
                          {node.title}
                        </div>
                        <div className="x-meta">
                          <span>预计 {formatMin(node.estMinutes)}</span>
                          <span>Wave {node.wave + 1}</span>
                          <span>{node.core ? "核心" : "非核心"}</span>
                        </div>
                      </article>
                    );
                  }

                  const isCollapsed = Boolean(collapsed[node.id]);
                  const cls = [
                    "mod-card",
                    `state-${node.state}`,
                    isSel ? "is-selected" : "",
                    isRel ? "is-related" : "",
                    isDim ? "is-dimmed" : "",
                    isDragging ? "is-dragging" : "",
                  ]
                    .filter(Boolean)
                    .join(" ");
                  return (
                    <article
                      key={node.id}
                      className={cls}
                      data-drag-card={node.id}
                      data-drag-id={node.id}
                      data-module-id={node.id}
                      style={{
                        left: rect.x,
                        top: rect.y,
                        width: rect.w,
                        minHeight: rect.h,
                      }}
                      onClick={(ev) => {
                        ev.stopPropagation();
                        if (Date.now() < suppressClickUntilRef.current) return;
                        setFocus((prev) =>
                          prev && prev.type === "module" && prev.id === node.id
                            ? null
                            : { type: "module", id: node.id }
                        );
                      }}
                      onPointerEnter={() => setHover({ type: "node", id: node.id })}
                      onPointerLeave={() => setHover(null)}
                    >
                      <header className="mod-head">
                        <div className="mod-top">
                          <span className="drag-grip" title="按住拖动调整模块位置">
                            ⋮⋮
                          </span>
                          <span className="mod-wave-tag">第 {node.wave + 1} 波</span>
                          <span className={`mod-state-pill st-${node.state}`}>
                            {node.stateZh}
                          </span>
                          {node.core && <span className="mod-core-tag">核心</span>}
                          {node.pilot && (
                            <span
                              className="mod-pilot-tag is-pilot"
                              title="最小可玩切片试点模块"
                            >
                              试点切片
                            </span>
                          )}
                          <button
                            type="button"
                            className="mod-collapse-btn"
                            data-collapse-mod={node.id}
                            title={isCollapsed ? "展开小任务" : "收起小任务"}
                            onClick={(ev) => {
                              ev.stopPropagation();
                              toggleCollapse(node.id);
                            }}
                          >
                            {isCollapsed ? "▸" : "▾"}
                          </button>
                        </div>
                        <div className="mod-title" title={`${node.title}（${node.id}）`}>
                          {node.title}
                        </div>
                        <div className="mod-meta">
                          <span>
                            {node.dependsOn.length > 0
                              ? `前置 ${node.dependsOn.length} 个`
                              : "起始模块"}
                            {node.isCritical ? " · 关键路径" : ""}
                            {node.status === "running" ? " · 进行中" : ""}
                          </span>
                          <span>
                            已完成 {node.doneTasks}/{node.totalTasks}
                          </span>
                        </div>
                        <div className="mod-track">
                          <i style={{ width: `${clamp(node.progressPct, 0, 100)}%` }} />
                        </div>
                      </header>
                      <div className="mod-tasks">
                        {isCollapsed ? (
                          <div className="mod-collapsed-note">
                            已收起 {node.totalTasks} 项任务 · 已完成 {node.doneTasks}/
                            {node.totalTasks}
                          </div>
                        ) : node.tasks.length > 0 ? (
                          node.tasks.map((t) => {
                            const tSel = focus?.type === "task" && focus.id === t.task_id;
                            return (
                              <button
                                key={t.task_id}
                                type="button"
                                className={`task-item${tSel ? " is-selected" : ""}`}
                                data-task-id={t.task_id}
                                title={`${t.title}（${t.task_id} · ${t.stateZh}）`}
                                onClick={(ev) => {
                                  ev.stopPropagation();
                                  if (Date.now() < suppressClickUntilRef.current) return;
                                  setFocus((prev) =>
                                    prev && prev.type === "task" && prev.id === t.task_id
                                      ? null
                                      : { type: "task", id: t.task_id }
                                  );
                                }}
                              >
                                <span className={`st-dot st-${t.state}`}></span>
                                <span className="task-disc">{t.disciplineLabel}</span>
                                <span className="task-name">{t.title}</span>
                                <span className={`task-status-badge st-${t.state}`}>
                                  {t.stateZh}
                                </span>
                              </button>
                            );
                          })
                        ) : (
                          <div className="mod-collapsed-note">该模块暂未拆解小任务</div>
                        )}
                      </div>
                      <footer className="mod-foot">
                        <span>
                          {node.kind === "final_release"
                            ? "总终验交付节点"
                            : `预计 ${formatMin(node.estMinutes)}`}
                        </span>
                        <span className="mod-foot-cta">点击看详情 ›</span>
                      </footer>
                    </article>
                  );
                })}
              </div>
            </div>

            {showEmpty && (
              <div id="arch-empty-state" className="arch-empty-state">
                <div className="empty-card">
                  <h2>{emptyTitle}</h2>
                  <p>{emptyDesc}</p>
                  <div
                    className="row"
                    style={{ justifyContent: "center", flexWrap: "wrap", gap: 8 }}
                  >
                    <button
                      type="button"
                      className="tb-btn gold-outline"
                      disabled={!selectedProjectId}
                      onClick={handleGoL2}
                    >
                      前往 L2 制作排程
                    </button>
                    <button
                      type="button"
                      className="tb-btn"
                      onClick={() => onNavigate("/")}
                    >
                      返回工作台
                    </button>
                    <button
                      type="button"
                      className="tb-btn"
                      disabled={!selectedProjectId || isBusy}
                      onClick={() => void handleRefresh()}
                    >
                      刷新数据
                    </button>
                  </div>
                </div>
              </div>
            )}

            <div className="hud-stats" id="arch-hud-stats" aria-label="架构统计">
              <span className="hud-stat-chip">
                已完成模块{" "}
                <strong>
                  {stats.modulesDone}/{stats.modulesTotal}
                </strong>
              </span>
              <span className="hud-stat-chip">
                任务进度{" "}
                <strong>
                  {stats.tasksDone}/{stats.tasksTotal}
                </strong>
              </span>
              <span className="hud-stat-chip">
                跨模块连线 <strong>{stats.edgesTotal}</strong>
              </span>
              {stats.xTotal > 0 && (
                <span className="hud-stat-chip">
                  联调检查点{" "}
                  <strong>
                    {stats.xDone}/{stats.xTotal}
                  </strong>
                </span>
              )}
            </div>

            <div className="hud-bottom-left">
              <div className="hud-zoom" role="group" aria-label="画布缩放控制">
                <button
                  type="button"
                  className="hud-icon-btn"
                  id="btn-zoom-out"
                  title="缩小画布（快捷键 -）"
                  aria-label="缩小"
                  onClick={() => zoomAt(1 / 1.18)}
                >
                  −
                </button>
                <button
                  type="button"
                  className="hud-zoom-val"
                  id="btn-zoom-100"
                  title="重置为 100% 比例"
                  onClick={resetZoom100}
                >
                  {Math.round(zoom * 100)}%
                </button>
                <button
                  type="button"
                  className="hud-icon-btn"
                  id="btn-zoom-in"
                  title="放大画布（快捷键 +）"
                  aria-label="放大"
                  onClick={() => zoomAt(1.18)}
                >
                  ＋
                </button>
                <span className="hud-sep" aria-hidden="true"></span>
                <button
                  type="button"
                  className="hud-text-btn"
                  id="btn-hud-fit"
                  title="缩放至完整展示全部模块（快捷键 0）"
                  onClick={fitToView}
                >
                  适应全图
                </button>
                <button
                  type="button"
                  className="hud-text-btn"
                  id="btn-toggle-all-tasks"
                  title="一键展开或收起所有模块内的任务列表"
                  onClick={toggleAllTasks}
                >
                  {anyExpanded ? "收起任务" : "展开任务"}
                </button>
              </div>
              <div className="hud-legend" aria-label="连线与状态图例">
                <span>
                  <i className="leg-line dep"></i>硬依赖
                </span>
                <span>
                  <i className="leg-line con"></i>接口契约
                </span>
                <span>
                  <i className="leg-line arb"></i>仲裁约束
                </span>
                <span>
                  <i className="leg-line xint"></i>联调关联
                </span>
                <span className="hud-sep" aria-hidden="true"></span>
                <span className="hud-tip">
                  滚轮缩放 · 拖空白平移 · 拖模块自由移动 · 点击模块或小任务看详情
                </span>
              </div>
            </div>
          </section>

          <aside
            className={`arch-drawer${drawerOpen ? " is-open" : ""}`}
            id="arch-drawer"
            aria-label="详细信息面板"
            aria-hidden={!drawerOpen}
          >
            <div className="drawer-inner" id="arch-drawer-body">
              {drawerOpen && renderDrawerContent()}
            </div>
          </aside>
        </main>
      </div>
    </div>
  );
}
