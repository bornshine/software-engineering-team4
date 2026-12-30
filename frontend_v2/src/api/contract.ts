import apiContractJson from "../../../contracts/api_contract.json";
import type { CapabilitySlot, RoutingStrategy, SseFrameType } from "./types";

export interface ContractRouteDef {
  group: string;
  method: "GET" | "POST" | "PUT" | "DELETE";
  path: string;
  summary: string;
}

export interface ApiContractSchema {
  version: string;
  api_prefix: string;
  sse_frame_types: SseFrameType[];
  capability_slots: CapabilitySlot[];
  reserved_slots: string[];
  routing_strategies: RoutingStrategy[];
  routes: ContractRouteDef[];
}

export const API_CONTRACT = apiContractJson as ApiContractSchema;

export const SSE_FRAME_TYPES: readonly SseFrameType[] = API_CONTRACT.sse_frame_types;
export const CAPABILITY_SLOTS: readonly CapabilitySlot[] = API_CONTRACT.capability_slots;
export const ROUTING_STRATEGIES: readonly RoutingStrategy[] = API_CONTRACT.routing_strategies;

const ROUTE_INDEX = new Map<string, ContractRouteDef>();
for (const route of API_CONTRACT.routes) {
  ROUTE_INDEX.set(`${route.method.toUpperCase()} ${route.path}`, route);
}

/**
 * Verifies a (method, template) pair against contracts/api_contract.json
 * and interpolates path & query parameters safely.
 */
export function buildContractUrl(
  method: ContractRouteDef["method"],
  template: string,
  params?: Record<string, string>,
  query?: Record<string, string | number | boolean | undefined>
): string {
  const key = `${method.toUpperCase()} ${template}`;
  if (!ROUTE_INDEX.has(key)) {
    throw new Error(`Contract violation: route "${key}" is not declared in contracts/api_contract.json`);
  }

  let resolved = template;
  if (params) {
    for (const [paramKey, paramValue] of Object.entries(params)) {
      const pathToken = `{${paramKey}:path}`;
      const stdToken = `{${paramKey}}`;
      if (resolved.includes(pathToken)) {
        const encodedPath = paramValue
          .split("/")
          .map((seg) => encodeURIComponent(seg))
          .join("/");
        resolved = resolved.replace(pathToken, encodedPath);
      } else if (resolved.includes(stdToken)) {
        resolved = resolved.replace(stdToken, encodeURIComponent(paramValue));
      }
    }
  }

  if (resolved.includes("{") && resolved.includes("}")) {
    throw new Error(`Contract URL unresolved placeholder in "${resolved}"`);
  }

  if (query) {
    const sp = new URLSearchParams();
    for (const [qKey, qVal] of Object.entries(query)) {
      if (qVal !== undefined && qVal !== "") {
        sp.set(qKey, String(qVal));
      }
    }
    const qs = sp.toString();
    if (qs) {
      resolved = `${resolved}?${qs}`;
    }
  }

  return resolved;
}

export const ROUTES = {
  health: () => buildContractUrl("GET", "/api/v1/health"),
  errorCatalog: () => buildContractUrl("GET", "/api/v1/error-catalog"),

  modelsPoolGet: () => buildContractUrl("GET", "/api/v1/models/pool"),
  modelsPoolPut: () => buildContractUrl("PUT", "/api/v1/models/pool"),
  modelsEntryUpsert: () => buildContractUrl("POST", "/api/v1/models/entries"),
  modelsEntryDelete: (modelId: string) =>
    buildContractUrl("DELETE", "/api/v1/models/entries/{model_id}", { model_id: modelId }),
  modelsStrategy: () => buildContractUrl("POST", "/api/v1/models/strategy"),
  modelsScan: () => buildContractUrl("POST", "/api/v1/models/scan"),
  modelsProbe: () => buildContractUrl("POST", "/api/v1/models/probe"),
  modelsStats: () => buildContractUrl("GET", "/api/v1/models/stats"),

  enginesList: () => buildContractUrl("GET", "/api/v1/engines"),
  enginesReload: () => buildContractUrl("POST", "/api/v1/engines/reload"),
  enginesScaffold: () => buildContractUrl("POST", "/api/v1/engines/scaffold"),
  engineDetect: (pluginId: string) =>
    buildContractUrl("GET", "/api/v1/engines/{plugin_id}/detect", { plugin_id: pluginId }),

  projectsList: () => buildContractUrl("GET", "/api/v1/projects"),
  projectsCreate: () => buildContractUrl("POST", "/api/v1/projects"),
  projectOverview: (projectId: string) =>
    buildContractUrl("GET", "/api/v1/projects/{project_id}", { project_id: projectId }),
  projectDelete: (projectId: string) =>
    buildContractUrl("DELETE", "/api/v1/projects/{project_id}", { project_id: projectId }),
  projectEvents: (projectId: string, limit?: number) =>
    buildContractUrl(
      "GET",
      "/api/v1/projects/{project_id}/events",
      { project_id: projectId },
      limit !== undefined ? { limit } : undefined
    ),
  projectStream: (projectId: string) =>
    buildContractUrl("GET", "/api/v1/projects/{project_id}/stream", { project_id: projectId }),
  projectScreen: (projectId: string) =>
    buildContractUrl("GET", "/api/v1/projects/{project_id}/screen", { project_id: projectId }),
  projectRetryModelAttention: (projectId: string, itemId: string) =>
    buildContractUrl(
      "POST",
      "/api/v1/projects/{project_id}/attention/{item_id}/retry-model",
      { project_id: projectId, item_id: itemId }
    ),

  // --- Governance (HUM-07 / CON-02 / ST-07), frozen in GO_WORKSTREAMS 2.1 ---
  governanceDecisions: (projectId: string) =>
    buildContractUrl("GET", "/api/v1/projects/{project_id}/governance/decisions", { project_id: projectId }),
  governanceJobs: (projectId: string) =>
    buildContractUrl("GET", "/api/v1/projects/{project_id}/governance/jobs", { project_id: projectId }),
  governanceImpact: (projectId: string) =>
    buildContractUrl("POST", "/api/v1/projects/{project_id}/governance/impact", { project_id: projectId }),

  l1State: (projectId: string) =>
    buildContractUrl("GET", "/api/v1/projects/{project_id}/l1/state", { project_id: projectId }),
  l1Boundary: (projectId: string) =>
    buildContractUrl("POST", "/api/v1/projects/{project_id}/l1/boundary", { project_id: projectId }),
  l1Notes: (projectId: string) =>
    buildContractUrl("POST", "/api/v1/projects/{project_id}/l1/notes", { project_id: projectId }),
  l1Deal: (projectId: string) =>
    buildContractUrl("POST", "/api/v1/projects/{project_id}/l1/ideation/deal", { project_id: projectId }),
  l1Tray: (projectId: string) =>
    buildContractUrl("POST", "/api/v1/projects/{project_id}/l1/ideation/tray", { project_id: projectId }),
  l1Fuse: (projectId: string) =>
    buildContractUrl("POST", "/api/v1/projects/{project_id}/l1/ideation/fuse", { project_id: projectId }),
  l1Lock: (projectId: string) =>
    buildContractUrl("POST", "/api/v1/projects/{project_id}/l1/ideation/lock", { project_id: projectId }),
  l1Unlock: (projectId: string) =>
    buildContractUrl("POST", "/api/v1/projects/{project_id}/l1/ideation/unlock", { project_id: projectId }),
  l1SkeletonDraft: (projectId: string) =>
    buildContractUrl("POST", "/api/v1/projects/{project_id}/l1/skeleton/draft", { project_id: projectId }),
  l1SkeletonReview: (projectId: string) =>
    buildContractUrl("POST", "/api/v1/projects/{project_id}/l1/skeleton/review", { project_id: projectId }),
  l1SkeletonResolve: (projectId: string) =>
    buildContractUrl("POST", "/api/v1/projects/{project_id}/l1/skeleton/resolve", { project_id: projectId }),
  l1SkeletonMerge: (projectId: string) =>
    buildContractUrl("POST", "/api/v1/projects/{project_id}/l1/skeleton/merge", { project_id: projectId }),
  l1DetailFill: (projectId: string) =>
    buildContractUrl("POST", "/api/v1/projects/{project_id}/l1/detail/fill", { project_id: projectId }),
  l1AuditRun: (projectId: string) =>
    buildContractUrl("POST", "/api/v1/projects/{project_id}/l1/audit/run", { project_id: projectId }),
  l1AuditRepair: (projectId: string) =>
    buildContractUrl("POST", "/api/v1/projects/{project_id}/l1/audit/repair", { project_id: projectId }),
  l1Freeze: (projectId: string) =>
    buildContractUrl("POST", "/api/v1/projects/{project_id}/l1/freeze", { project_id: projectId }),
  l1ApplyRevision: (projectId: string) =>
    buildContractUrl("POST", "/api/v1/projects/{project_id}/l1/revisions/apply", { project_id: projectId }),

  l2State: (projectId: string) =>
    buildContractUrl("GET", "/api/v1/projects/{project_id}/l2/state", { project_id: projectId }),
  l2Handshake: (projectId: string) =>
    buildContractUrl("POST", "/api/v1/projects/{project_id}/l2/handshake", { project_id: projectId }),
  l2GateEngine: (projectId: string) =>
    buildContractUrl("POST", "/api/v1/projects/{project_id}/l2/gate/engine", { project_id: projectId }),
  l2Plan: (projectId: string) =>
    buildContractUrl("POST", "/api/v1/projects/{project_id}/l2/plan", { project_id: projectId }),
  l2GatePlan: (projectId: string) =>
    buildContractUrl("POST", "/api/v1/projects/{project_id}/l2/gate/plan", { project_id: projectId }),
  l2Control: (projectId: string) =>
    buildContractUrl("POST", "/api/v1/projects/{project_id}/l2/control", { project_id: projectId }),
  l2SliceInspect: (projectId: string, groupId: string) =>
    buildContractUrl(
      "POST",
      "/api/v1/projects/{project_id}/l2/slices/{group_id}/inspect",
      { project_id: projectId, group_id: groupId }
    ),
  l2AdjudicationOpen: (projectId: string) =>
    buildContractUrl("POST", "/api/v1/projects/{project_id}/l2/adjudication/open", { project_id: projectId }),
  l2AdjudicationDecide: (projectId: string, caseId: string) =>
    buildContractUrl(
      "POST",
      "/api/v1/projects/{project_id}/l2/adjudication/{case_id}/decide",
      { project_id: projectId, case_id: caseId }
    ),
  l2SmokeVerify: (projectId: string) =>
    buildContractUrl("POST", "/api/v1/projects/{project_id}/l2/smoke-verify", { project_id: projectId }),

  l3State: (projectId: string) =>
    buildContractUrl("GET", "/api/v1/projects/{project_id}/l3/state", { project_id: projectId }),
  l3WavesRun: (projectId: string) =>
    buildContractUrl("POST", "/api/v1/projects/{project_id}/l3/waves/run", { project_id: projectId }),
  l3GroupRerun: (projectId: string, groupId: string) =>
    buildContractUrl(
      "POST",
      "/api/v1/projects/{project_id}/l3/groups/{group_id}/rerun",
      { project_id: projectId, group_id: groupId }
    ),
  l3TaskReview: (projectId: string, taskId: string) =>
    buildContractUrl(
      "POST",
      "/api/v1/projects/{project_id}/l3/tasks/{task_id}/review",
      { project_id: projectId, task_id: taskId }
    ),
  l3TaskRollback: (projectId: string, taskId: string) =>
    buildContractUrl(
      "POST",
      "/api/v1/projects/{project_id}/l3/tasks/{task_id}/rollback",
      { project_id: projectId, task_id: taskId }
    ),
  l3Artifacts: (projectId: string) =>
    buildContractUrl("GET", "/api/v1/projects/{project_id}/l3/artifacts", { project_id: projectId }),
  l3ArtifactContent: (projectId: string, relPath: string) =>
    buildContractUrl(
      "GET",
      "/api/v1/projects/{project_id}/l3/artifacts/content",
      { project_id: projectId },
      { rel_path: relPath }
    ),
  l3FinalVerify: (projectId: string) =>
    buildContractUrl("POST", "/api/v1/projects/{project_id}/l3/final-verify", { project_id: projectId }),
  l3GateRelease: (projectId: string) =>
    buildContractUrl("POST", "/api/v1/projects/{project_id}/l3/gate/release", { project_id: projectId }),
  l3PreviewFile: (projectId: string, filePath: string) =>
    buildContractUrl(
      "GET",
      "/api/v1/projects/{project_id}/l3/preview/{file_path:path}",
      { project_id: projectId, file_path: filePath }
    ),

  // --- Recovery & task candidate (CON-07 / ST-08 / HUM-02/04/08) ---
  l3Recovery: (projectId: string) =>
    buildContractUrl("POST", "/api/v1/projects/{project_id}/l3/recovery", { project_id: projectId }),
  l3TaskCandidate: (projectId: string, taskId: string) =>
    buildContractUrl(
      "GET",
      "/api/v1/projects/{project_id}/l3/tasks/{task_id}/candidate",
      { project_id: projectId, task_id: taskId }
    ),
  l3TaskCandidateCheck: (projectId: string, taskId: string) =>
    buildContractUrl(
      "POST",
      "/api/v1/projects/{project_id}/l3/tasks/{task_id}/candidate/check",
      { project_id: projectId, task_id: taskId }
    ),
} as const;
