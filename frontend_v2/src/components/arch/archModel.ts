import type {
  NodeKind,
  NodeStatus,
  TaskGraphEdge,
  TaskGraphNode,
} from "../../api/types";
import { DISCIPLINE_LABELS, NODE_KIND_LABELS, NODE_STATUS_LABELS } from "../../utils/labels";
import {
  archEdgeKindOfReason,
  archEdgeLabelOfReason,
  legacyStateLabelOf,
  legacyStateOf,
  type ArchEdgeKind,
  type LegacyState,
} from "../l2/l2Helpers";

export type ArchModuleState = "DONE" | "ACTIVE" | "PARTIAL" | "PENDING" | "EMPTY";

export interface ArchTaskView {
  task_id: string;
  title: string;
  discipline: string;
  disciplineLabel: string;
  state: LegacyState;
  stateZh: string;
  estMinutes: number;
  writeScopes: string[];
  requirementSummary: string;
  acceptanceClauses: string[];
  reqIds: string[];
  assetIds: string[];
}

export interface ArchNodeView {
  id: string;
  title: string;
  kind: NodeKind;
  kindLabel: string;
  wave: number;
  order: number;
  state: ArchModuleState;
  stateZh: string;
  status: NodeStatus;
  core: boolean;
  pilot: boolean;
  isCritical: boolean;
  isInspectAnchor: boolean;
  highlightTitle: string;
  checkHint: string;
  estMinutes: number;
  actualMinutes: number;
  earliestStart: number;
  earliestEnd: number;
  slackMinutes: number;
  tasks: ArchTaskView[];
  totalTasks: number;
  doneTasks: number;
  progressPct: number;
  dependsOn: string[];
  moduleIds: string[];
  reqIds: string[];
  assetIds: string[];
  exportedInterfaces: {
    module_id: string;
    file_path: string;
    exports: string[];
    events: string[];
  }[];
}

export interface ArchEdgeView {
  id: string;
  from: string;
  to: string;
  kind: ArchEdgeKind;
  label: string;
  reason: string;
}

export interface ArchRect {
  id: string;
  x: number;
  y: number;
  w: number;
  h: number;
  kind: "module" | "xintegr";
  wave: number;
}

export interface ArchBand {
  wave: number;
  label: string;
  desc: string;
  x: number;
  y: number;
  w: number;
  h: number;
}

export interface ArchBounds {
  minX: number;
  minY: number;
  width: number;
  height: number;
}

export interface ArchLayout {
  rects: Map<string, ArchRect>;
  bands: ArchBand[];
  width: number;
  height: number;
  bounds: ArchBounds;
  nodeRects: Map<string, ArchRect>;
}

export interface ArchRoutedEdge extends ArchEdgeView {
  path: string;
  midX: number;
  midY: number;
  isX: boolean;
  fromTitle: string;
  toTitle: string;
}

export interface ArchStats {
  modulesTotal: number;
  modulesDone: number;
  tasksTotal: number;
  tasksDone: number;
  edgesTotal: number;
  xTotal: number;
  xDone: number;
}

export const ARCH_LAYOUT = {
  cardW: 344,
  cardBaseH: 136,
  taskRowH: 37,
  collapsedH: 46,
  gapX: 124,
  gapY: 56,
  waveGapY: 132,
  wavePadX: 28,
  waveHeadH: 52,
  wavePadBottom: 24,
  padX: 90,
  padY: 84,
  xW: 344,
  xH: 102,
  zoomMin: 0.3,
  zoomMax: 2.2,
};

export function clamp(v: number, lo: number, hi: number): number {
  return Math.max(lo, Math.min(hi, v));
}

export function r1(v: number): number {
  return Math.round(v * 10) / 10;
}

export function archStateOfNode(status: NodeStatus): ArchModuleState {
  switch (status) {
    case "merged":
      return "DONE";
    case "running":
    case "awaiting_inspect":
      return "ACTIVE";
    case "dirty":
    case "blocked":
      return "PARTIAL";
    case "cut":
      return "EMPTY";
    default:
      return "PENDING";
  }
}

function progressOfNode(status: NodeStatus): number {
  switch (status) {
    case "merged":
    case "cut":
    case "awaiting_inspect":
      return 100;
    case "running":
      return 55;
    case "dirty":
      return 35;
    case "blocked":
      return 20;
    case "ready":
      return 10;
    default:
      return 0;
  }
}

export function buildArchModel(
  nodes: TaskGraphNode[],
  edges: TaskGraphEdge[]
): { nodeViews: ArchNodeView[]; edgeViews: ArchEdgeView[] } {
  const edgeViews: ArchEdgeView[] = edges
    .filter((e) => e.source !== e.target)
    .map((e, idx) => ({
      id: `${e.source}->${e.target}:${idx}`,
      from: e.source,
      to: e.target,
      kind: archEdgeKindOfReason(e.reason),
      label: archEdgeLabelOfReason(e.reason),
      reason: e.reason,
    }));

  const incoming = new Map<string, string[]>();
  for (const e of edgeViews) {
    const list = incoming.get(e.to) ?? [];
    list.push(e.from);
    incoming.set(e.to, list);
  }

  const nodeViews: ArchNodeView[] = nodes.map((n, idx) => {
    const state = archStateOfNode(n.status);
    const pct = progressOfNode(n.status);
    const legacyState = legacyStateOf(n.status);
    const tasks: ArchTaskView[] = n.tasks.map((t) => ({
      task_id: t.task_id,
      title: t.title,
      discipline: t.discipline,
      disciplineLabel: DISCIPLINE_LABELS[t.discipline] ?? t.discipline,
      state: legacyState,
      stateZh: legacyStateLabelOf(n.status),
      estMinutes: t.est_minutes,
      writeScopes: t.write_scopes,
      requirementSummary: t.requirement_summary,
      acceptanceClauses: t.acceptance_clauses,
      reqIds: t.req_ids,
      assetIds: t.asset_ids,
    }));
    const totalTasks = Math.max(1, tasks.length);
    const doneTasks = Math.round((pct / 100) * totalTasks);
    return {
      id: n.node_id,
      title: n.title,
      kind: n.kind,
      kindLabel: NODE_KIND_LABELS[n.kind] ?? n.kind,
      wave: Number.isFinite(n.wave_index) ? n.wave_index : 0,
      order: idx,
      state,
      stateZh: NODE_STATUS_LABELS[n.status] ?? n.status,
      status: n.status,
      core: n.is_core,
      pilot: n.is_pilot_slice,
      isCritical: n.is_critical,
      isInspectAnchor: n.is_human_inspect_anchor,
      highlightTitle: n.highlight_anchor_title,
      checkHint: n.player_check_hint,
      estMinutes: n.est_minutes,
      actualMinutes: n.actual_minutes,
      earliestStart: n.earliest_start,
      earliestEnd: n.earliest_end,
      slackMinutes: n.slack_minutes,
      tasks,
      totalTasks,
      doneTasks,
      progressPct: pct,
      dependsOn: incoming.get(n.node_id) ?? [],
      moduleIds: n.module_ids,
      reqIds: n.req_ids,
      assetIds: n.asset_ids,
      exportedInterfaces: n.exported_interfaces.map((iface) => ({
        module_id: iface.module_id,
        file_path: iface.file_path,
        exports: iface.exports,
        events: iface.events,
      })),
    };
  });

  return { nodeViews, edgeViews };
}

function roundedOrthoPath(raw: { x: number; y: number }[], radius = 11): string {
  const pts: { x: number; y: number }[] = [];
  for (const p of raw) {
    const last = pts[pts.length - 1];
    if (!last || Math.hypot(p.x - last.x, p.y - last.y) > 0.6) {
      pts.push({ x: r1(p.x), y: r1(p.y) });
    }
  }
  const clean: { x: number; y: number }[] = [];
  for (let i = 0; i < pts.length; i++) {
    if (i > 0 && i < pts.length - 1) {
      const a = clean[clean.length - 1];
      const b = pts[i];
      const c = pts[i + 1];
      if (
        (Math.abs(a.x - b.x) < 0.8 && Math.abs(b.x - c.x) < 0.8) ||
        (Math.abs(a.y - b.y) < 0.8 && Math.abs(b.y - c.y) < 0.8)
      ) {
        continue;
      }
    }
    clean.push(pts[i]);
  }
  if (clean.length < 2) return "";
  let d = `M ${clean[0].x} ${clean[0].y}`;
  for (let i = 1; i < clean.length - 1; i++) {
    const prev = clean[i - 1];
    const cur = clean[i];
    const next = clean[i + 1];
    const v1x = prev.x - cur.x;
    const v1y = prev.y - cur.y;
    const v2x = next.x - cur.x;
    const v2y = next.y - cur.y;
    const l1 = Math.hypot(v1x, v1y);
    const l2 = Math.hypot(v2x, v2y);
    if (l1 < 0.01 || l2 < 0.01) {
      d += ` L ${cur.x} ${cur.y}`;
      continue;
    }
    const rr = Math.min(radius, l1 / 2, l2 / 2);
    if (rr < 0.5) {
      d += ` L ${cur.x} ${cur.y}`;
      continue;
    }
    const p1 = { x: cur.x + (v1x / l1) * rr, y: cur.y + (v1y / l1) * rr };
    const p2 = { x: cur.x + (v2x / l2) * rr, y: cur.y + (v2y / l2) * rr };
    d += ` L ${r1(p1.x)} ${r1(p1.y)} Q ${cur.x} ${cur.y} ${r1(p2.x)} ${r1(p2.y)}`;
  }
  const last = clean[clean.length - 1];
  d += ` L ${last.x} ${last.y}`;
  return d;
}

function rectHeight(node: ArchNodeView, collapsed: Record<string, boolean>): number {
  if (node.kind === "integration_check") return ARCH_LAYOUT.xH;
  const isCollapsed = Boolean(collapsed[node.id]);
  if (isCollapsed || node.tasks.length === 0) {
    return ARCH_LAYOUT.cardBaseH + ARCH_LAYOUT.collapsedH;
  }
  return ARCH_LAYOUT.cardBaseH + node.tasks.length * ARCH_LAYOUT.taskRowH + 14;
}

export function computeArchLayout(
  nodeViews: ArchNodeView[],
  options: {
    collapsed: Record<string, boolean>;
    customPos: Record<string, { x: number; y: number }>;
    showIntegNodes: boolean;
  }
): ArchLayout {
  const C = ARCH_LAYOUT;
  const visible = nodeViews.filter(
    (n) => options.showIntegNodes || n.kind !== "integration_check"
  );
  const waveMap = new Map<number, ArchNodeView[]>();
  for (const n of visible) {
    const list = waveMap.get(n.wave) ?? [];
    list.push(n);
    waveMap.set(n.wave, list);
  }
  const waveKeys = [...waveMap.keys()].sort((a, b) => a - b);
  waveKeys.forEach((w, wi) => {
    const list = waveMap.get(w) ?? [];
    if (wi === 0) {
      list.sort((a, b) => a.order - b.order);
    } else {
      list.sort((a, b) => {
        const pa = a.dependsOn.length
          ? a.dependsOn.reduce((s, id) => s + (visible.findIndex((x) => x.id === id) + 1), 0) /
            a.dependsOn.length
          : 9999;
        const pb = b.dependsOn.length
          ? b.dependsOn.reduce((s, id) => s + (visible.findIndex((x) => x.id === id) + 1), 0) /
            b.dependsOn.length
          : 9999;
        return pa - pb || a.order - b.order;
      });
    }
  });

  const maxCols = Math.max(1, ...waveKeys.map((w) => Math.min(4, waveMap.get(w)?.length ?? 0)));
  const contentW = maxCols * C.cardW + (maxCols - 1) * C.gapX;
  const worldMinW = C.padX * 2 + contentW + C.wavePadX * 2;

  const rects = new Map<string, ArchRect>();
  const bands: ArchBand[] = [];
  let cursorY = C.padY;

  waveKeys.forEach((w) => {
    const group = waveMap.get(w) ?? [];
    const cols = Math.min(4, Math.max(1, group.length));
    const rows = Math.ceil(group.length / cols);
    const bandTop = cursorY;
    let rowY = bandTop + C.waveHeadH;
    for (let r = 0; r < rows; r++) {
      const slice = group.slice(r * cols, (r + 1) * cols);
      const rowW = slice.length * C.cardW + (slice.length - 1) * C.gapX;
      const startX = (worldMinW - rowW) / 2;
      let maxH = 0;
      slice.forEach((n, ci) => {
        const h = rectHeight(n, options.collapsed);
        maxH = Math.max(maxH, h);
        const autoX = r1(startX + ci * (C.cardW + C.gapX));
        const autoY = r1(rowY);
        const ov = options.customPos[n.id];
        rects.set(n.id, {
          id: n.id,
          kind: n.kind === "integration_check" ? "xintegr" : "module",
          wave: w,
          x: ov && Number.isFinite(ov.x) ? ov.x : autoX,
          y: ov && Number.isFinite(ov.y) ? ov.y : autoY,
          w: C.cardW,
          h,
        });
      });
      rowY += maxH + (r < rows - 1 ? C.gapY : 0);
    }
    const bandBottom = rowY + C.wavePadBottom;
    const doneCount = group.filter((n) => n.state === "DONE").length;
    bands.push({
      wave: w,
      label: `第 ${w + 1} 波执行层`,
      desc: `${group.length} 个切片${group.length > 1 ? " · 同波可并行" : " · 顺序依赖"} · 已完成 ${doneCount}/${group.length}`,
      x: C.padX,
      y: bandTop,
      w: worldMinW - C.padX * 2,
      h: bandBottom - bandTop,
    });
    cursorY = bandBottom + C.waveGapY;
  });

  let maxX = worldMinW - C.padX;
  let maxY = C.padY + 400;
  for (const r of rects.values()) {
    maxX = Math.max(maxX, r.x + r.w);
    maxY = Math.max(maxY, r.y + r.h);
  }
  for (const b of bands) {
    maxX = Math.max(maxX, b.x + b.w);
    maxY = Math.max(maxY, b.y + b.h);
  }
  const width = r1(maxX + C.padX);
  const height = r1(maxY + C.padY);
  const minX = Math.max(0, C.padX);
  const minY = Math.max(0, C.padY);
  const bounds: ArchBounds = {
    minX,
    minY,
    width: Math.max(200, maxX - minX + C.padX),
    height: Math.max(200, maxY - minY + C.padY),
  };

  return {
    rects,
    bands,
    width,
    height,
    bounds,
    nodeRects: rects,
  };
}

export function routeArchEdges(
  edgeViews: ArchEdgeView[],
  nodeViews: ArchNodeView[],
  rects: Map<string, ArchRect>,
  showIntegNodes: boolean
): ArchRoutedEdge[] {
  type Side = "left" | "right" | "top" | "bottom";
  type Mode = "down" | "up" | "right" | "left";
  interface Plan {
    edge: ArchEdgeView;
    src: ArchRect;
    tgt: ArchRect;
    s0: Side;
    s1: Side;
    mode: Mode;
    i0: number;
    n0: number;
    i1: number;
    n1: number;
    laneIdx: number;
    laneCount: number;
  }

  const byId = new Map(nodeViews.map((n) => [n.id, n]));
  const plans: Plan[] = [];
  for (const edge of edgeViews) {
    const src = rects.get(edge.from);
    const tgt = rects.get(edge.to);
    if (!src || !tgt) continue;
    const srcNode = byId.get(edge.from);
    const tgtNode = byId.get(edge.to);
    if (!showIntegNodes && (srcNode?.kind === "integration_check" || tgtNode?.kind === "integration_check")) {
      continue;
    }
    let s0: Side;
    let s1: Side;
    let mode: Mode;
    if (tgt.y >= src.y + src.h + 10) {
      s0 = "bottom";
      s1 = "top";
      mode = "down";
    } else if (src.y >= tgt.y + tgt.h + 10) {
      s0 = "top";
      s1 = "bottom";
      mode = "up";
    } else if (tgt.x >= src.x + src.w) {
      s0 = "right";
      s1 = "left";
      mode = "right";
    } else {
      s0 = "left";
      s1 = "right";
      mode = "left";
    }
    plans.push({
      edge,
      src,
      tgt,
      s0,
      s1,
      mode,
      i0: 0,
      n0: 1,
      i1: 0,
      n1: 1,
      laneIdx: 0,
      laneCount: 1,
    });
  }

  const buckets = new Map<string, { plan: Plan; isStart: boolean; sortKey: number }[]>();
  const addPort = (plan: Plan, isStart: boolean) => {
    const side = isStart ? plan.s0 : plan.s1;
    const cardId = isStart ? plan.src.id : plan.tgt.id;
    const other = isStart ? plan.tgt : plan.src;
    const key = `${cardId}|${side}`;
    const sortKey = side === "top" || side === "bottom" ? other.x + other.w / 2 : other.y + other.h / 2;
    const list = buckets.get(key) ?? [];
    list.push({ plan, isStart, sortKey });
    buckets.set(key, list);
  };
  for (const p of plans) {
    addPort(p, true);
    addPort(p, false);
  }
  for (const list of buckets.values()) {
    list.sort((a, b) => a.sortKey - b.sortKey);
    list.forEach((item, idx) => {
      if (item.isStart) {
        item.plan.i0 = idx;
        item.plan.n0 = list.length;
      } else {
        item.plan.i1 = idx;
        item.plan.n1 = list.length;
      }
    });
  }

  const corridors = new Map<string, Plan[]>();
  for (const p of plans) {
    const ck =
      p.mode === "down" || p.mode === "up"
        ? `${p.mode}|${Math.round((p.src.y + p.tgt.y) / 140)}`
        : `${p.mode}|${Math.round((p.src.x + p.tgt.x) / 160)}`;
    const list = corridors.get(ck) ?? [];
    list.push(p);
    corridors.set(ck, list);
  }
  for (const list of corridors.values()) {
    list.forEach((p, idx) => {
      p.laneIdx = idx;
      p.laneCount = list.length;
    });
  }

  const portPoint = (rect: ArchRect, side: Side, i: number, n: number): { x: number; y: number } => {
    const frac = (i + 1) / (n + 1);
    if (side === "top") return { x: r1(rect.x + rect.w * frac), y: rect.y };
    if (side === "bottom") return { x: r1(rect.x + rect.w * frac), y: r1(rect.y + rect.h) };
    if (side === "left") return { x: rect.x, y: r1(rect.y + rect.h * frac) };
    return { x: r1(rect.x + rect.w), y: r1(rect.y + rect.h * frac) };
  };

  return plans.map((p) => {
    const p0 = portPoint(p.src, p.s0, p.i0, p.n0);
    const p1 = portPoint(p.tgt, p.s1, p.i1, p.n1);
    const laneOffset = (p.laneIdx - (p.laneCount - 1) / 2) * 14;
    let pts: { x: number; y: number }[];
    let midX = (p0.x + p1.x) / 2;
    let midY = (p0.y + p1.y) / 2;
    if (p.mode === "down") {
      const minMid = p0.y + 24;
      const maxMid = p1.y - 24;
      const my = minMid <= maxMid ? clamp((p0.y + p1.y) / 2 + laneOffset, minMid, maxMid) : (p0.y + p1.y) / 2;
      pts = [p0, { x: p0.x, y: my }, { x: p1.x, y: my }, p1];
      midX = (p0.x + p1.x) / 2;
      midY = my;
    } else if (p.mode === "up") {
      const minMid = p1.y + 24;
      const maxMid = p0.y - 24;
      const my = minMid <= maxMid ? clamp((p0.y + p1.y) / 2 + laneOffset, minMid, maxMid) : (p0.y + p1.y) / 2;
      pts = [p0, { x: p0.x, y: my }, { x: p1.x, y: my }, p1];
      midX = (p0.x + p1.x) / 2;
      midY = my;
    } else if (p.mode === "right") {
      const minMid = p0.x + 24;
      const maxMid = p1.x - 24;
      const mx = minMid <= maxMid ? clamp((p0.x + p1.x) / 2 + laneOffset, minMid, maxMid) : (p0.x + p1.x) / 2;
      pts = [p0, { x: mx, y: p0.y }, { x: mx, y: p1.y }, p1];
      midX = mx;
      midY = (p0.y + p1.y) / 2;
    } else {
      const minMid = p1.x + 24;
      const maxMid = p0.x - 24;
      const mx = minMid <= maxMid ? clamp((p0.x + p1.x) / 2 + laneOffset, minMid, maxMid) : (p0.x + p1.x) / 2;
      pts = [p0, { x: mx, y: p0.y }, { x: mx, y: p1.y }, p1];
      midX = mx;
      midY = (p0.y + p1.y) / 2;
    }
    return {
      ...p.edge,
      path: roundedOrthoPath(pts, 11),
      midX,
      midY,
      isX: p.src.kind === "xintegr" || p.tgt.kind === "xintegr",
      fromTitle: byId.get(p.edge.from)?.title ?? p.edge.from,
      toTitle: byId.get(p.edge.to)?.title ?? p.edge.to,
    };
  });
}

export function computeArchStats(
  nodeViews: ArchNodeView[],
  edgeViews: ArchEdgeView[],
  showIntegNodes: boolean
): ArchStats {
  const visible = nodeViews.filter(
    (n) => showIntegNodes || n.kind !== "integration_check"
  );
  const xNodes = nodeViews.filter((n) => n.kind === "integration_check");
  return {
    modulesTotal: visible.length,
    modulesDone: visible.filter((n) => n.state === "DONE").length,
    tasksTotal: visible.reduce((s, n) => s + n.totalTasks, 0),
    tasksDone: visible.reduce((s, n) => s + n.doneTasks, 0),
    edgesTotal: edgeViews.length,
    xTotal: xNodes.length,
    xDone: xNodes.filter((n) => n.state === "DONE").length,
  };
}
