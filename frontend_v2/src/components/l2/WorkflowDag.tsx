import { useEffect, useMemo, useRef, useState } from "react";
import type { TaskExecutionRecord, TaskGraphEdge, TaskGraphNode } from "../../api/types";
import { DISCIPLINE_LABELS, TASK_STATUS_LABELS } from "../../utils/labels";
import {
  WF_RELATION_COLOR,
  legacyStateLabelOf,
  wfBucketOf,
  wfQueuedKindOf,
  wfRelationLabelOf,
  wfRelationOfReason,
  type QueuedKind,
  type WfBucket,
  type WfRelation,
} from "./l2Helpers";

interface WorkflowDagProps {
  nodes: TaskGraphNode[];
  edges: TaskGraphEdge[];
  taskRecords?: Record<string, TaskExecutionRecord>;
  selectedNodeId: string;
  onSelectNode: (nodeId: string) => void;
}

type StatusFilter = "all" | "resolved" | "running" | "queued" | "blocked";

interface WfTaskView {
  taskId: string;
  title: string;
  discipline: string;
  disciplineLabel: string;
  statusLabel: string;
}

interface WfCombineView {
  id: string;
  title: string;
  relation: WfRelation;
  bucket: WfBucket;
}

interface WfNodeView {
  id: string;
  title: string;
  subtitle: string;
  kind: string;
  status: "pending" | "ready" | "running" | "merged" | "awaiting_inspect" | "dirty" | "cut" | "blocked";
  bucket: WfBucket;
  queuedKind: QueuedKind;
  statusLabel: string;
  core: boolean;
  pilot: boolean;
  isCritical: boolean;
  wave: number;
  priority: number;
  estMinutes: number;
  actualMinutes: number;
  tasks: WfTaskView[];
  combinesFrom: WfCombineView[];
  progressPct: number;
  doneTasks: number;
  totalTasks: number;
}

interface WfEdgeView {
  key: string;
  from: string;
  to: string;
  relation: WfRelation;
  label: string;
  reason: string;
}

interface WfRect {
  x: number;
  y: number;
  w: number;
  h: number;
  rank: number;
}

interface WfRoutedEdge extends WfEdgeView {
  path: string;
  midX: number;
  midY: number;
  fromTitle: string;
  toTitle: string;
}

const WF_PAD_X = 52;
const WF_PAD_Y = 44;
const WF_RANK_GAP = 110;
const WF_NODE_GAP = 26;
const WF_NODE_W = 294;
const WF_TOP_BASE_Y = WF_PAD_Y + 26;
const WF_MAX_VISIBLE_TASKS = 5;
const WF_TASK_ROW_H = 29;
const WF_ZOOM_MIN = 0.28;
const WF_ZOOM_MAX = 1.9;

function clamp(v: number, lo: number, hi: number): number {
  return Math.max(lo, Math.min(hi, v));
}

function r1(v: number): number {
  return Math.round(v * 10) / 10;
}

function roundedOrthoPath(raw: { x: number; y: number }[], radius = 12): string {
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

export function WorkflowDag({
  nodes,
  edges,
  taskRecords,
  selectedNodeId,
  onSelectNode,
}: WorkflowDagProps) {
  const [zoom, setZoom] = useState(0.9);
  const [autoFit, setAutoFit] = useState(false);
  const [collapsed, setCollapsed] = useState<Record<string, boolean>>({});
  const [expandedLists, setExpandedLists] = useState<Record<string, boolean>>({});
  const [statusFilter, setStatusFilter] = useState<StatusFilter>("all");
  const [showContractEdges, setShowContractEdges] = useState(true);
  const [panning, setPanning] = useState(false);

  const viewportRef = useRef<HTMLDivElement | null>(null);
  const panRef = useRef<{
    pointerId: number;
    x: number;
    y: number;
    sl: number;
    st: number;
  } | null>(null);

  const model = useMemo(() => {
    const edgeViews: WfEdgeView[] = edges
      .filter((e) => e.source !== e.target)
      .map((e, idx) => ({
        key: `${e.source}->${e.target}:${idx}`,
        from: e.source,
        to: e.target,
        relation: wfRelationOfReason(e.reason),
        label: wfRelationLabelOf(e.reason),
        reason: e.reason,
      }));

    const incoming = new Map<string, WfEdgeView[]>();
    for (const e of edgeViews) {
      const list = incoming.get(e.to) ?? [];
      list.push(e);
      incoming.set(e.to, list);
    }

    const viewNodes: WfNodeView[] = nodes.map((n) => {
      const bucket = wfBucketOf(n.status);
      const queuedKind = wfQueuedKindOf(n.status);
      const tasks: WfTaskView[] = n.tasks.map((t) => {
        const status = taskRecords?.[t.task_id]?.status;
        return {
          taskId: t.task_id,
          title: t.title,
          discipline: t.discipline,
          disciplineLabel: DISCIPLINE_LABELS[t.discipline] ?? t.discipline,
          statusLabel: status ? TASK_STATUS_LABELS[status] : legacyStateLabelOf(n.status),
        };
      });
      const totalTasks = Math.max(1, tasks.length);
      const doneTasks = n.status === "merged" || n.status === "awaiting_inspect"
        ? totalTasks
        : n.tasks.filter((task) => {
            const status = taskRecords?.[task.task_id]?.status;
            return status === "passed" || status === "merged";
          }).length;
      const combinesFrom: WfCombineView[] = (incoming.get(n.node_id) ?? []).map((e) => {
        const src = nodes.find((x) => x.node_id === e.from);
        return {
          id: e.from,
          title: src?.title ?? e.from,
          relation: e.relation,
          bucket: src ? wfBucketOf(src.status) : "queued",
        };
      });
      return {
        id: n.node_id,
        title: n.title,
        subtitle: `${n.kind} · Wave ${n.wave_index}`,
        kind: n.kind,
        status: n.status,
        bucket,
        queuedKind,
        statusLabel: legacyStateLabelOf(n.status),
        core: n.is_core,
        pilot: n.is_pilot_slice,
        isCritical: n.is_critical,
        wave: n.wave_index,
        priority: n.priority_rank,
        estMinutes: n.est_minutes,
        actualMinutes: n.actual_minutes,
        tasks,
        combinesFrom,
        progressPct: (doneTasks / totalTasks) * 100,
        doneTasks,
        totalTasks,
      };
    });

    return { viewNodes, edgeViews };
  }, [nodes, edges, taskRecords]);

  const { viewNodes, edgeViews } = model;

  const layout = useMemo(() => {
    const nodeById = new Map(viewNodes.map((n) => [n.id, n]));
    const heightOf = (n: WfNodeView): number => {
      const combH = n.combinesFrom.length > 0 ? (n.combinesFrom.length > 4 ? 46 : 26) : 0;
      const isCollapsed = Boolean(collapsed[n.id]);
      if (isCollapsed || n.tasks.length === 0) return 104 + combH;
      const expanded = Boolean(expandedLists[n.id]);
      const vis = expanded ? n.tasks.length : Math.min(n.tasks.length, WF_MAX_VISIBLE_TASKS);
      const hasMore = !expanded && n.tasks.length > WF_MAX_VISIBLE_TASKS;
      return 92 + combH + vis * WF_TASK_ROW_H + (hasMore ? 26 : 0) + 22;
    };

    const waveMap = new Map<number, WfNodeView[]>();
    for (const n of viewNodes) {
      const w = Number.isFinite(n.wave) ? n.wave : 0;
      const list = waveMap.get(w) ?? [];
      list.push(n);
      waveMap.set(w, list);
    }
    const sortedWaves = [...waveMap.keys()].sort((a, b) => a - b);
    const ranks = sortedWaves.map((w) => {
      const list = waveMap.get(w) ?? [];
      list.sort((a, b) => a.priority - b.priority || a.id.localeCompare(b.id));
      return list;
    });

    let curX = WF_PAD_X;
    const rankMeta = ranks.map((list, rank) => {
      const maxW = list.length ? WF_NODE_W : 260;
      const stackH =
        list.reduce((acc, n) => acc + heightOf(n), 0) + Math.max(0, list.length - 1) * WF_NODE_GAP;
      const meta = { rank, x: r1(curX), maxW, stackH, nodes: list };
      if (list.length) curX += maxW + WF_RANK_GAP;
      return meta;
    });

    const maxStackH = Math.max(240, ...rankMeta.map((r) => r.stackH));
    const rects = new Map<string, WfRect>();
    for (const rm of rankMeta) {
      if (!rm.nodes.length) continue;
      const idealStart =
        rm.stackH >= maxStackH * 0.78
          ? WF_TOP_BASE_Y
          : WF_TOP_BASE_Y + Math.min(140, Math.max(0, (maxStackH - rm.stackH) * 0.32));
      let y = r1(idealStart);
      for (const n of rm.nodes) {
        const h = heightOf(n);
        rects.set(n.id, { x: rm.x, y: r1(y), w: WF_NODE_W, h, rank: rm.rank });
        y += h + WF_NODE_GAP;
      }
    }

    const actualBottom = Math.max(
      WF_TOP_BASE_Y + 240,
      ...Array.from(rects.values()).map((r) => r.y + r.h)
    );
    const width = r1(Math.max(760, curX - WF_RANK_GAP + WF_PAD_X));
    const height = r1(actualBottom + WF_PAD_Y + 44);

    // route edges with port distribution
    interface RawPlan {
      edge: WfEdgeView;
      src: WfRect;
      tgt: WfRect;
      sideFrom: "left" | "right" | "top" | "bottom";
      sideTo: "left" | "right" | "top" | "bottom";
      mode: "lr" | "back" | "tb" | "bt";
      fromIdx: number;
      fromCount: number;
      toIdx: number;
      toCount: number;
      lane: number;
    }

    const plans: RawPlan[] = [];
    for (const edge of edgeViews) {
      if (!showContractEdges && (edge.relation === "contract" || edge.relation === "arbitration")) {
        continue;
      }
      const src = rects.get(edge.from);
      const tgt = rects.get(edge.to);
      if (!src || !tgt) continue;
      let sideFrom: RawPlan["sideFrom"] = "right";
      let sideTo: RawPlan["sideTo"] = "left";
      let mode: RawPlan["mode"] = "lr";
      if (tgt.x >= src.x + src.w + 10) {
        sideFrom = "right";
        sideTo = "left";
        mode = "lr";
      } else if (src.x >= tgt.x + tgt.w + 10) {
        sideFrom = "left";
        sideTo = "right";
        mode = "back";
      } else if (tgt.y >= src.y + src.h * 0.5) {
        sideFrom = "bottom";
        sideTo = "top";
        mode = "tb";
      } else {
        sideFrom = "top";
        sideTo = "bottom";
        mode = "bt";
      }
      plans.push({
        edge,
        src,
        tgt,
        sideFrom,
        sideTo,
        mode,
        fromIdx: 0,
        fromCount: 1,
        toIdx: 0,
        toCount: 1,
        lane: 0,
      });
    }

    // Group by card + side for proper port ordering
    const byCardSide = new Map<
      string,
      { plan: RawPlan; isFrom: boolean; sortKey: number }[]
    >();
    for (const plan of plans) {
      const cards: [string, RawPlan["sideFrom"], boolean, number][] = [
        [plan.edge.from, plan.sideFrom, true, plan.tgt.y + plan.tgt.h / 2],
        [plan.edge.to, plan.sideTo, false, plan.src.y + plan.src.h / 2],
      ];
      for (const [id, side, isFrom, otherCenter] of cards) {
        const key = `${id}|${side}`;
        const sortKey =
          side === "left" || side === "right"
            ? otherCenter
            : isFrom
            ? plan.tgt.x + plan.tgt.w / 2
            : plan.src.x + plan.src.w / 2;
        const list = byCardSide.get(key) ?? [];
        list.push({ plan, isFrom, sortKey });
        byCardSide.set(key, list);
      }
    }

    for (const list of byCardSide.values()) {
      list.sort((a, b) => a.sortKey - b.sortKey);
      list.forEach((item, idx) => {
        if (item.isFrom) {
          item.plan.fromIdx = idx;
          item.plan.fromCount = list.length;
        } else {
          item.plan.toIdx = idx;
          item.plan.toCount = list.length;
        }
      });
    }

    const portPoint = (
      rect: WfRect,
      side: RawPlan["sideFrom"],
      idx: number,
      count: number
    ): { x: number; y: number } => {
      const frac = (idx + 1) / (count + 1);
      if (side === "left") return { x: rect.x, y: r1(rect.y + rect.h * frac) };
      if (side === "right") return { x: r1(rect.x + rect.w), y: r1(rect.y + rect.h * frac) };
      if (side === "top") return { x: r1(rect.x + rect.w * frac), y: rect.y };
      return { x: r1(rect.x + rect.w * frac), y: r1(rect.y + rect.h) };
    };

    const nodeByIdView = new Map(viewNodes.map((n) => [n.id, n]));
    const routed: WfRoutedEdge[] = plans.map((plan, idx) => {
      plan.lane = (idx % 5) - 2;
      const p0 = portPoint(plan.src, plan.sideFrom, plan.fromIdx, plan.fromCount);
      const p1 = portPoint(plan.tgt, plan.sideTo, plan.toIdx, plan.toCount);
      let pts: { x: number; y: number }[];
      let midX = (p0.x + p1.x) / 2;
      let midY = (p0.y + p1.y) / 2;
      if (plan.mode === "lr") {
        const minMid = p0.x + 24;
        const maxMid = p1.x - 24;
        const mx =
          minMid <= maxMid
            ? clamp((p0.x + p1.x) / 2 + plan.lane * 8, minMid, maxMid)
            : (p0.x + p1.x) / 2;
        pts = [p0, { x: mx, y: p0.y }, { x: mx, y: p1.y }, p1];
        midX = mx;
        midY = (p0.y + p1.y) / 2;
      } else if (plan.mode === "back") {
        const busX = Math.max(8, Math.min(p0.x, p1.x) - 26 - Math.abs(plan.lane) * 10);
        pts = [p0, { x: busX, y: p0.y }, { x: busX, y: p1.y }, p1];
        midX = busX;
        midY = (p0.y + p1.y) / 2;
      } else {
        const minMid = Math.min(p0.y, p1.y) + 24;
        const maxMid = Math.max(p0.y, p1.y) - 24;
        const my =
          minMid <= maxMid
            ? clamp((p0.y + p1.y) / 2 + plan.lane * 6, minMid, maxMid)
            : (p0.y + p1.y) / 2;
        pts = [p0, { x: p0.x, y: my }, { x: p1.x, y: my }, p1];
        midX = (p0.x + p1.x) / 2;
        midY = my;
      }
      return {
        ...plan.edge,
        path: roundedOrthoPath(pts, 11),
        midX,
        midY,
        fromTitle: nodeByIdView.get(plan.edge.from)?.title ?? plan.edge.from,
        toTitle: nodeByIdView.get(plan.edge.to)?.title ?? plan.edge.to,
      };
    });

    return {
      rects,
      width,
      height,
      routedEdges: routed,
      waveCount: ranks.filter((r) => r.length > 0).length,
      nodeById,
    };
  }, [viewNodes, edgeViews, collapsed, expandedLists, showContractEdges]);

  // lineage computation
  const lineage = useMemo(() => {
    if (!selectedNodeId || !layout.nodeById.has(selectedNodeId)) return null;
    const up = new Map<string, string[]>();
    const down = new Map<string, string[]>();
    for (const e of edgeViews) {
      const d = down.get(e.from) ?? [];
      d.push(e.to);
      down.set(e.from, d);
      const u = up.get(e.to) ?? [];
      u.push(e.from);
      up.set(e.to, u);
    }
    const ancestors = new Set<string>();
    const stack = [selectedNodeId];
    while (stack.length) {
      const cur = stack.pop() as string;
      for (const p of up.get(cur) ?? []) {
        if (!ancestors.has(p)) {
          ancestors.add(p);
          stack.push(p);
        }
      }
    }
    const descendants = new Set<string>();
    const stack2 = [selectedNodeId];
    while (stack2.length) {
      const cur = stack2.pop() as string;
      for (const c of down.get(cur) ?? []) {
        if (!descendants.has(c)) {
          descendants.add(c);
          stack2.push(c);
        }
      }
    }
    const nodesSet = new Set<string>([selectedNodeId, ...ancestors, ...descendants]);
    return { ancestors, descendants, nodesSet, up, down };
  }, [selectedNodeId, edgeViews, layout.nodeById]);

  const counts = useMemo(() => {
    const c: Record<StatusFilter, number> = {
      all: viewNodes.length,
      resolved: 0,
      running: 0,
      queued: 0,
      blocked: 0,
    };
    for (const n of viewNodes) {
      c[n.bucket] += 1;
    }
    return c;
  }, [viewNodes]);

  const contractEdgeCount = useMemo(
    () =>
      edgeViews.filter((e) => e.relation === "contract" || e.relation === "arbitration").length,
    [edgeViews]
  );

  const computeFitZoom = (): number => {
    const vp = viewportRef.current;
    if (!vp || layout.width <= 0) return 1;
    const avail = vp.clientWidth - 20;
    if (avail <= 120) return 1;
    return clamp(Math.min(1, avail / layout.width), WF_ZOOM_MIN, WF_ZOOM_MAX);
  };

  useEffect(() => {
    if (!autoFit) return;
    const z = computeFitZoom();
    setZoom((prev) => (Math.abs(prev - z) > 0.005 ? z : prev));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [autoFit, layout.width]);

  useEffect(() => {
    const vp = viewportRef.current;
    if (!vp || typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(() => {
      if (!autoFit) return;
      const avail = vp.clientWidth - 20;
      if (avail <= 120) return;
      const z = clamp(Math.min(1, avail / layout.width), WF_ZOOM_MIN, WF_ZOOM_MAX);
      setZoom((prev) => (Math.abs(prev - z) > 0.005 ? z : prev));
    });
    observer.observe(vp);
    return () => observer.disconnect();
  }, [autoFit, layout.width]);

  useEffect(() => {
    const vp = viewportRef.current;
    if (!vp) return;
    const onWheel = (ev: WheelEvent) => {
      if (!ev.ctrlKey && !ev.metaKey) return;
      ev.preventDefault();
      const factor = ev.deltaY < 0 ? 1.12 : 1 / 1.12;
      setAutoFit(false);
      setZoom((prev) => clamp(prev * factor, WF_ZOOM_MIN, WF_ZOOM_MAX));
    };
    vp.addEventListener("wheel", onWheel, { passive: false });
    return () => vp.removeEventListener("wheel", onWheel);
  }, []);

  const zoomBy = (factor: number) => {
    setAutoFit(false);
    setZoom((prev) => clamp(prev * factor, WF_ZOOM_MIN, WF_ZOOM_MAX));
  };

  const fitNow = () => {
    setAutoFit(true);
    setZoom(computeFitZoom());
  };

  const handlePointerDown = (e: React.PointerEvent<HTMLDivElement>) => {
    if (e.button !== 0) return;
    const target = e.target as HTMLElement;
    if (target.closest(".wf-node, button")) return;
    const vp = viewportRef.current;
    if (!vp) return;
    panRef.current = {
      pointerId: e.pointerId,
      x: e.clientX,
      y: e.clientY,
      sl: vp.scrollLeft,
      st: vp.scrollTop,
    };
    try {
      vp.setPointerCapture(e.pointerId);
    } catch {
      // ignore
    }
    setPanning(true);
  };

  const handlePointerMove = (e: React.PointerEvent<HTMLDivElement>) => {
    const pan = panRef.current;
    if (!pan || pan.pointerId !== e.pointerId) return;
    const vp = viewportRef.current;
    if (!vp) return;
    vp.scrollLeft = pan.sl - (e.clientX - pan.x);
    vp.scrollTop = pan.st - (e.clientY - pan.y);
  };

  const endPan = (e: React.PointerEvent<HTMLDivElement>) => {
    if (!panRef.current || panRef.current.pointerId !== e.pointerId) return;
    panRef.current = null;
    setPanning(false);
  };

  const toggleCollapse = (nodeId: string) => {
    setCollapsed((prev) => ({ ...prev, [nodeId]: !prev[nodeId] }));
  };

  const toggleExpand = (nodeId: string) => {
    setExpandedLists((prev) => ({ ...prev, [nodeId]: !prev[nodeId] }));
  };

  const anyCollapsed = viewNodes.some((n) => Boolean(collapsed[n.id]));

  const toggleAllCollapsed = () => {
    const next: Record<string, boolean> = {};
    for (const n of viewNodes) next[n.id] = !anyCollapsed;
    setCollapsed(next);
  };

  const filterButtons: [StatusFilter, string][] = [
    ["all", `全部 ${counts.all}`],
    ["resolved", `已完成 ${counts.resolved}`],
    ["running", `正在制作 ${counts.running}`],
    ["queued", `待办 ${counts.queued}`],
    ["blocked", `异常/待审 ${counts.blocked}`],
  ];

  const focusNode = selectedNodeId ? layout.nodeById.get(selectedNodeId) : undefined;
  const upIds = lineage
    ? [...lineage.ancestors].filter((id) => id !== selectedNodeId)
    : [];
  const downIds = lineage ? [...lineage.descendants] : [];
  const upText =
    upIds.length > 0
      ? `上游依赖：${upIds.slice(0, 6).join("、")}${upIds.length > 6 ? "…" : ""}`
      : "起点节点（无上游切片）";
  const downText =
    downIds.length > 0
      ? `流向：${downIds.slice(0, 6).join(" → ")}${downIds.length > 6 ? "…" : ""}`
      : "终态节点";

  const visibleEdgeCount = layout.routedEdges.length;
  const sizerW = Math.round(layout.width * zoom);
  const sizerH = Math.round(layout.height * zoom);

  return (
    <div
      className="wf-root"
      data-wf-root="1"
      data-wf-active-filter={statusFilter}
      data-wf-depth={layout.waveCount}
    >
      <div className="wf-toolbar">
        <div className="wf-filter-group" role="group" aria-label="任务状态筛选">
          {filterButtons.map(([k, lbl]) => (
            <button
              key={k}
              type="button"
              className={`wf-filter-btn bk-${k}${statusFilter === k ? " is-active" : ""}`}
              data-wf-filter={k}
              onClick={() => setStatusFilter(k)}
            >
              {lbl}
            </button>
          ))}
        </div>
        <div className="wf-toggles-group">
          <span
            className="wf-dag-stat-pill"
            title="完全由图拓扑依赖自动推导的动态 DAG 层数与关联边数"
          >
            自由 DAG · {viewNodes.length} 节点 · {visibleEdgeCount} 关联 · {layout.waveCount} 层
          </span>
          {contractEdgeCount > 0 && (
            <button
              type="button"
              className={`wf-mini-btn${showContractEdges ? " is-active" : ""}`}
              data-wf-toggle-soft="1"
              title="显示或隐藏模块间契约结合与仲裁关联边"
              onClick={() => setShowContractEdges((v) => !v)}
            >
              契约结合边 ({contractEdgeCount})
            </button>
          )}
          {selectedNodeId && (
            <button
              type="button"
              className="wf-mini-btn"
              data-wf-clear-focus="1"
              onClick={() => onSelectNode("")}
            >
              取消链路高亮
            </button>
          )}
        </div>
        <div className="wf-zoom-group" role="group" aria-label="画布缩放">
          <button
            type="button"
            className="wf-mini-btn"
            data-wf-zoom="out"
            title="缩小"
            onClick={() => zoomBy(1 / 1.15)}
          >
            −
          </button>
          <span className="wf-zoom-val" data-wf-zoom-label="1">
            {Math.round(zoom * 100)}%
          </span>
          <button
            type="button"
            className="wf-mini-btn"
            data-wf-zoom="in"
            title="放大"
            onClick={() => zoomBy(1.15)}
          >
            ＋
          </button>
          <button
            type="button"
            className="wf-mini-btn"
            data-wf-zoom="fit"
            title="适应全图"
            onClick={fitNow}
          >
            适应
          </button>
          <button
            type="button"
            className="wf-mini-btn"
            data-wf-toggle-all-tasks="1"
            title="展开或收起全部模块任务"
            onClick={toggleAllCollapsed}
          >
            {anyCollapsed ? "展开任务" : "收起任务"}
          </button>
        </div>
      </div>

      {focusNode && lineage && (
        <div className="wf-focus-banner" data-wf-focus-banner="1">
          <span className="wf-focus-name">
            当前链路：<strong>{focusNode.id}</strong> · {focusNode.title}
          </span>
          <span className="wf-focus-rel">{upText}</span>
          <span className="wf-focus-sep">｜</span>
          <span className="wf-focus-rel">{downText}</span>
        </div>
      )}

      <div
        ref={viewportRef}
        className={`wf-canvas-viewport${panning ? " is-panning" : ""}`}
        data-wf-viewport="1"
        tabIndex={0}
        onPointerDown={handlePointerDown}
        onPointerMove={handlePointerMove}
        onPointerUp={endPan}
        onPointerCancel={endPan}
      >
        <div
          className="wf-canvas-sizer"
          data-wf-sizer="1"
          style={{ width: sizerW, height: sizerH }}
        >
          <div
            className="wf-world"
            data-wf-world="1"
            data-world-w={layout.width}
            data-world-h={layout.height}
            style={{
              width: layout.width,
              height: layout.height,
              transform: `scale(${zoom})`,
              transformOrigin: "0 0",
            }}
          >
            <svg
              className="wf-edges-svg"
              xmlns="http://www.w3.org/2000/svg"
              width={layout.width}
              height={layout.height}
              viewBox={`0 0 ${layout.width} ${layout.height}`}
              aria-hidden="true"
            >
              <defs>
                {(Object.keys(WF_RELATION_COLOR) as WfRelation[]).map((rel) => (
                  <marker
                    key={rel}
                    id={`wf-arrow-${rel}`}
                    viewBox="0 0 10 10"
                    refX="8.5"
                    refY="5"
                    markerWidth="6.5"
                    markerHeight="6.5"
                    orient="auto-start-reverse"
                  >
                    <path d="M 0 1.2 L 9 5 L 0 8.8 z" fill={WF_RELATION_COLOR[rel]} />
                  </marker>
                ))}
              </defs>
              {layout.routedEdges.map((e) => {
                const fromNode = layout.nodeById.get(e.from);
                const toNode = layout.nodeById.get(e.to);
                const inLin = lineage ? lineage.nodesSet.has(e.from) && lineage.nodesSet.has(e.to) : false;
                const touchesFocus = Boolean(
                  selectedNodeId && (e.from === selectedNodeId || e.to === selectedNodeId)
                );
                const dimmed = Boolean(lineage) && !inLin;
                const activeFlow = fromNode?.status === "running" || toNode?.status === "running";
                const untouched = Boolean(
                  fromNode &&
                    toNode &&
                    fromNode.queuedKind === "is-untouched" &&
                    toNode.queuedKind === "is-untouched"
                );
                const cls = [
                  "wf-edge",
                  `wf-edge-${e.relation}`,
                  "is-direct",
                  activeFlow ? "is-active-flow" : "",
                  untouched ? "is-untouched" : "",
                  inLin ? "is-lineage" : "",
                  touchesFocus ? "is-direct-focus" : "",
                  dimmed ? "is-dimmed" : "",
                ]
                  .filter(Boolean)
                  .join(" ");
                const tip = `${e.fromTitle} → ${e.toTitle}（${e.label}）`;
                return (
                  <g
                    key={e.key}
                    className={cls}
                    data-wf-edge={e.key}
                    data-wf-from={e.from}
                    data-wf-to={e.to}
                    data-wf-rel={e.relation}
                  >
                    <title>{tip}</title>
                    <path className="wf-edge-hit" d={e.path} />
                    <path
                      className="wf-edge-line"
                      d={e.path}
                      markerEnd={`url(#wf-arrow-${e.relation})`}
                    />
                  </g>
                );
              })}
            </svg>

            {viewNodes.map((node) => {
              const rect = layout.rects.get(node.id);
              if (!rect) return null;
              const isSelected = selectedNodeId === node.id;
              const inLineage = lineage ? lineage.nodesSet.has(node.id) : true;
              const statusMatch = statusFilter === "all" || node.bucket === statusFilter;
              const dimmed = (lineage ? !inLineage : false) || !statusMatch;
              const isCollapsed = Boolean(collapsed[node.id]);
              const isExpanded = Boolean(expandedLists[node.id]);
              const visTasks = isCollapsed
                ? []
                : isExpanded
                ? node.tasks
                : node.tasks.slice(0, WF_MAX_VISIBLE_TASKS);
              const hiddenCount = isCollapsed
                ? 0
                : Math.max(0, node.tasks.length - visTasks.length);
              const cls = [
                "wf-node",
                "wf-type-module",
                `bk-${node.bucket}`,
                node.queuedKind,
                isSelected ? "is-selected" : "",
                lineage && inLineage && !isSelected ? "is-lineage" : "",
                dimmed ? "is-dimmed" : "",
              ]
                .filter(Boolean)
                .join(" ");
              return (
                <article
                  key={node.id}
                  className={cls}
                  data-wf-node={node.id}
                  data-wf-type="module"
                  data-wf-rank={rect.rank}
                  style={{
                    left: rect.x,
                    top: rect.y,
                    width: rect.w,
                    height: rect.h,
                  }}
                  tabIndex={0}
                  role="button"
                  onClick={(ev) => {
                    ev.stopPropagation();
                    onSelectNode(isSelected ? "" : node.id);
                  }}
                  onKeyDown={(ev) => {
                    if (ev.key === "Enter" || ev.key === " ") {
                      ev.preventDefault();
                      onSelectNode(isSelected ? "" : node.id);
                    }
                  }}
                >
                  <header className="wf-node-head">
                    <span className="wf-node-code">{node.id}</span>
                    <div className="wf-head-tags">
                      {node.core && <span className="wf-tag-core">核心</span>}
                      {node.pilot && <span className="wf-tag-pilot">试点</span>}
                      <span
                        className={`wf-bk-badge bk-${node.bucket}${
                          node.queuedKind ? ` ${node.queuedKind}` : ""
                        }`}
                      >
                        {node.statusLabel}
                      </span>
                      <button
                        type="button"
                        className="wf-collapse-icon"
                        data-wf-collapse={node.id}
                        title={isCollapsed ? "展开任务" : "收起任务"}
                        onClick={(ev) => {
                          ev.stopPropagation();
                          toggleCollapse(node.id);
                        }}
                      >
                        {isCollapsed ? "▸" : "▾"}
                      </button>
                    </div>
                  </header>
                  <div className="wf-node-title" title={node.title}>
                    {node.title}
                  </div>

                  {node.combinesFrom.length > 0 && (
                    <div
                      className="wf-combine-row"
                      title="本模块结合了以下上游模块产出的状态/事件/契约"
                    >
                      <span className="wf-combine-lbl">结合</span>
                      {node.combinesFrom.slice(0, 5).map((c) => (
                        <button
                          key={c.id}
                          type="button"
                          className={`wf-combine-chip rel-${c.relation} bk-${c.bucket}`}
                          data-wf-jump-node={c.id}
                          title={`点击定位上游模块 ${c.id}（${c.title}）`}
                          onClick={(ev) => {
                            ev.stopPropagation();
                            onSelectNode(c.id);
                          }}
                        >
                          ← {c.id}
                        </button>
                      ))}
                      {node.combinesFrom.length > 5 && (
                        <span className="wf-combine-more">+{node.combinesFrom.length - 5}</span>
                      )}
                    </div>
                  )}

                  <div className="wf-node-prog">
                    <div className="wf-prog-bar">
                      <i
                        className={`bk-${node.bucket}${
                          node.queuedKind ? ` ${node.queuedKind}` : ""
                        }`}
                        style={{ width: `${clamp(node.progressPct, 0, 100)}%` }}
                      />
                    </div>
                    <span className="wf-prog-num">
                      {node.doneTasks}/{node.totalTasks}
                    </span>
                  </div>

                  <div className="wf-task-list">
                    {isCollapsed ? (
                      <div className="wf-collapsed-hint">
                        已收起 {node.tasks.length} 项小任务（已完成 {node.doneTasks}/
                        {node.totalTasks}）
                      </div>
                    ) : visTasks.length > 0 ? (
                      visTasks.map((t) => (
                        <button
                          key={t.taskId}
                          type="button"
                          className={`wf-task-row bk-${node.bucket}${
                            node.queuedKind ? ` ${node.queuedKind}` : ""
                          }${isSelected ? " is-selected" : ""}`}
                          data-wf-task={t.taskId}
                          title={`${t.taskId} · ${t.title} · ${t.disciplineLabel} · ${t.statusLabel}`}
                          onClick={(ev) => {
                            ev.stopPropagation();
                            onSelectNode(node.id);
                          }}
                        >
                          <span
                            className={`wf-bk-dot bk-${node.bucket}${
                              node.queuedKind ? ` ${node.queuedKind}` : ""
                            }`}
                          />
                          <span className={`wf-disc-tag disc-${t.discipline}`}>
                            {t.disciplineLabel}
                          </span>
                          <span className="wf-task-title">{t.title}</span>
                          <span
                            className={`wf-task-st bk-${node.bucket}${
                              node.queuedKind ? ` ${node.queuedKind}` : ""
                            }`}
                          >
                            {t.statusLabel}
                          </span>
                        </button>
                      ))
                    ) : (
                      <div className="wf-collapsed-hint">尚未拆解子任务</div>
                    )}
                    {!isCollapsed && hiddenCount > 0 && (
                      <button
                        type="button"
                        className="wf-more-tasks-btn"
                        data-wf-expand-tasks={node.id}
                        onClick={(ev) => {
                          ev.stopPropagation();
                          toggleExpand(node.id);
                        }}
                      >
                        + 展开其余 {hiddenCount} 项任务
                      </button>
                    )}
                  </div>
                </article>
              );
            })}
          </div>
        </div>

        <div className="wf-canvas-legend" aria-hidden="true">
          <span className="wf-leg-state">
            <i className="wf-leg-swatch bk-running"></i>正在制作
          </span>
          <span className="wf-leg-state">
            <i className="wf-leg-swatch bk-queued is-ready-todo"></i>待办
          </span>
          <span className="wf-leg-state">
            <i className="wf-leg-swatch bk-queued is-untouched"></i>未开始
          </span>
          <span className="wf-leg-state">
            <i className="wf-leg-swatch bk-resolved"></i>已完成
          </span>
          <span className="wf-leg-state">
            <i className="wf-leg-swatch bk-blocked"></i>异常/待审
          </span>
          <span className="wf-leg-sep">|</span>
          <span>
            <i className="wf-leg-line k-dispatch"></i>启动分发
          </span>
          <span>
            <i className="wf-leg-line k-dependency"></i>硬依赖
          </span>
          <span>
            <i className="wf-leg-line k-combine"></i>模块契约结合
          </span>
          <span>
            <i className="wf-leg-line k-arbitration"></i>仲裁结合
          </span>
          <span>
            <i className="wf-leg-line k-merge"></i>模块合并
          </span>
          <span>
            <i className="wf-leg-line k-deliver"></i>总合流与交付
          </span>
          <span className="wf-leg-sep">|</span>
          <span>
            按真实 DAG 依赖自动排布 · 点击任意模块/任务/「← 上游」高亮完整结合链路 · 拖拽平移 ·
            Ctrl+滚轮缩放
          </span>
        </div>
      </div>
    </div>
  );
}
