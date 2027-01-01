import { isApiError, isJobConflictTakeover } from "../../api/client";
import type {
  EngineCatalogItem,
  L2Status,
  NodeStatus,
  TaskGraphNode,
} from "../../api/types";
import { L2_STATUS_LABELS, NODE_STATUS_LABELS } from "../../utils/labels";

export function formatAdjudicationError(error: unknown): string | null {
  if (!isApiError(error) || isJobConflictTakeover(error)) return null;
  return `${error.envelope.meaning} ${error.envelope.action}`.trim();
}

export type LegacyState =
  | "PENDING"
  | "READY"
  | "RUNNING"
  | "WAITING_VERIFY"
  | "WAITING_DECISION"
  | "SUCCEEDED"
  | "FAILED"
  | "BLOCKED"
  | "SKIPPED";

export type WfBucket = "resolved" | "running" | "queued" | "blocked";
export type QueuedKind = "" | "is-ready-todo" | "is-untouched";
export type WfRelation =
  | "dispatch"
  | "dependency"
  | "contract"
  | "arbitration"
  | "merge"
  | "deliver";
export type ArchEdgeKind = "dependency" | "contract" | "arbitration";

export const WF_RELATION_COLOR: Record<WfRelation, string> = {
  dispatch: "#7ba1b7",
  dependency: "#d4b475",
  contract: "#5ec2b7",
  arbitration: "#c292d6",
  merge: "#6cb88c",
  deliver: "#e5ca93",
};

export const WF_RELATION_LABEL: Record<WfRelation, string> = {
  dispatch: "启动分发",
  dependency: "硬依赖",
  contract: "契约关联",
  arbitration: "仲裁结合",
  merge: "模块合并",
  deliver: "终验交付",
};

const LEGACY_STATE_MAP: Record<NodeStatus, LegacyState> = {
  pending: "PENDING",
  ready: "READY",
  running: "RUNNING",
  merged: "SUCCEEDED",
  awaiting_inspect: "WAITING_VERIFY",
  dirty: "WAITING_DECISION",
  cut: "SKIPPED",
  blocked: "BLOCKED",
};

const WF_BUCKET_MAP: Record<NodeStatus, WfBucket> = {
  pending: "queued",
  ready: "queued",
  running: "running",
  merged: "resolved",
  awaiting_inspect: "blocked",
  dirty: "blocked",
  cut: "resolved",
  blocked: "blocked",
};

export function legacyStateOf(status: NodeStatus): LegacyState {
  return LEGACY_STATE_MAP[status] ?? "PENDING";
}

export function legacyStateLabelOf(status: NodeStatus): string {
  return NODE_STATUS_LABELS[status] ?? status;
}

export function wfBucketOf(status: NodeStatus): WfBucket {
  return WF_BUCKET_MAP[status] ?? "queued";
}

export function wfQueuedKindOf(status: NodeStatus): QueuedKind {
  if (status === "ready") return "is-ready-todo";
  if (status === "pending") return "is-untouched";
  return "";
}

export function wfRelationOfReason(reason: string): WfRelation {
  const r = (reason || "").toLowerCase();
  if (r.includes("foundation_to_pilot")) return "dispatch";
  if (r.includes("slice_to_integration")) return "contract";
  if (r.includes("integration_to_final")) return "deliver";
  if (r.includes("contract") || r.includes("interface") || r.includes("契约")) {
    return "contract";
  }
  if (r.includes("arb") || r.includes("adjud") || r.includes("仲裁")) {
    return "arbitration";
  }
  if (r.includes("merge")) return "merge";
  return "dependency";
}

export function wfRelationLabelOf(reason: string): string {
  return WF_RELATION_LABEL[wfRelationOfReason(reason)];
}

export function archEdgeKindOfReason(reason: string): ArchEdgeKind {
  const r = (reason || "").toLowerCase();
  if (
    r.includes("integration") ||
    r.includes("slice_to_integration") ||
    r.includes("contract") ||
    r.includes("interface") ||
    r.includes("契约") ||
    r.includes("seam")
  ) {
    return "contract";
  }
  if (r.includes("arb") || r.includes("adjud") || r.includes("仲裁") || r.includes("scope")) {
    return "arbitration";
  }
  return "dependency";
}

const ARCH_EDGE_LABEL_MAP: Record<string, string> = {
  foundation_to_pilot: "底座 → 试点切片",
  pilot_gate: "试点闸门",
  auto_split_sequence: "拆分顺序",
  slice_to_integration: "切片汇入联调",
  integration_to_final: "联调 → 终验",
};

export function archEdgeLabelOfReason(reason: string): string {
  const r = (reason || "").trim();
  return ARCH_EDGE_LABEL_MAP[r] || r || "硬依赖";
}

export function formatHours(minutes: number | null | undefined): string {
  if (minutes === null || minutes === undefined || Number.isNaN(minutes)) return "0.0h";
  return `${(minutes / 60).toFixed(1)}h`;
}

export function formatMin(value: number | null | undefined): string {
  if (value === null || value === undefined || Number.isNaN(value)) return "0.0m";
  return `${value.toFixed(1)}m`;
}

export function formatDeltaMinutes(delta: number): string {
  return `${delta >= 0 ? "+" : ""}${delta.toFixed(1)}m`;
}

export function isoShort(iso: string | null | undefined): string {
  if (!iso) return "—";
  return iso.replace("T", " ").slice(0, 19);
}

export function engineLabel(engineId: string, engines: EngineCatalogItem[]): string {
  if (!engineId) return "尚未选定";
  const hit = engines.find((e) => e.manifest.plugin_id === engineId);
  if (hit) return hit.manifest.display_name;
  if (engineId === "html5_canvas" || engineId === "html5-web") return "HTML5 Web (Canvas 2D)";
  if (engineId === "godot4_2d" || engineId === "godot4-2d") return "Godot 4 (2D)";
  return engineId;
}

export function l2StatusLabelOf(status: L2Status): string {
  return L2_STATUS_LABELS[status] ?? status;
}

export function nodeName(nodeId: string, nodeMap: Map<string, TaskGraphNode>): string {
  const node = nodeMap.get(nodeId);
  return node ? `${node.node_id} · ${node.title}` : nodeId;
}
