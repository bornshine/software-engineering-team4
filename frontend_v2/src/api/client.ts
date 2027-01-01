import { ROUTES } from "./contract";
import type {
  BuildVerifyResult,
  CandidateCheckRequest,
  CandidateCheckResponse,
  DeleteProjectResponse,
  EngineListResponse,
  EngineScaffoldRequest,
  EngineScaffoldResponse,
  EnvDetectionResult,
  ErrorCatalogResponse,
  ErrorEnvelope,
  EventListResponse,
  HealthResponse,
  HumanDecisionListResponse,
  ImpactPreview,
  ImpactPreviewRequest,
  L1ApplyRevisionRequest,
  L1AuditRepairRequest,
  L1BoundaryRequest,
  L1DealRequest,
  L1FreezeRequest,
  L1FuseRequest,
  L1LockPillarRequest,
  L1NoteCreateRequest,
  L1ResolveReviewRequest,
  L1State,
  L1TrayUpdateRequest,
  L1UnlockPillarRequest,
  L2AdjudicationDecideRequest,
  L2ControlRequest,
  L2GateEngineRequest,
  L2GatePlanRequest,
  L2OpenAdjudicationRequest,
  L2SliceInspectRequest,
  L2State,
  L3ArtifactContentResponse,
  L3ArtifactListResponse,
  L3GateReleaseRequest,
  L3ManualReviewRequest,
  L3RerunGroupRequest,
  L3RollbackTaskRequest,
  L3RunWaveRequest,
  L3State,
  JobListResponse,
  ModelDeleteResponse,
  ModelEntryUpsertRequest,
  ModelPoolConfig,
  ModelPoolUpdateRequest,
  ModelProbeRequest,
  ModelProbeResponse,
  ModelScanRequest,
  ModelScanResponse,
  ModelStatsResponse,
  ProjectCreateRequest,
  ProjectListResponse,
  ProjectOverview,
  RecoveryActionRequest,
  RetryModelAttentionRequest,
  RetryModelAttentionResponse,
  RoutingStrategyRequest,
  ScreenSnapshotResponse,
  TaskCandidateResponse,
} from "./types";

export class ApiError extends Error {
  public readonly status: number;
  public readonly envelope: ErrorEnvelope;

  constructor(status: number, envelope: ErrorEnvelope) {
    super(`[${envelope.code}] ${envelope.title}: ${envelope.meaning}`);
    this.name = "ApiError";
    this.status = status;
    this.envelope = envelope;
  }
}

export class JobConflictTakeover extends Error {
  public readonly active_job_id: string;
  public readonly envelope: ErrorEnvelope;

  constructor(activeJobId: string, envelope: ErrorEnvelope) {
    super(`已接管正在进行的后台作业 ${activeJobId}`);
    this.name = "JobConflictTakeover";
    this.active_job_id = activeJobId;
    this.envelope = envelope;
  }
}

export function isJobConflictTakeover(err: unknown): err is JobConflictTakeover {
  return err instanceof JobConflictTakeover;
}

export function isApiError(err: unknown): err is ApiError {
  return err instanceof ApiError;
}

function isErrorEnvelope(obj: unknown): obj is ErrorEnvelope {
  if (!obj || typeof obj !== "object") return false;
  const candidate = obj as Record<string, unknown>;
  return (
    typeof candidate.code === "string" &&
    typeof candidate.title === "string" &&
    typeof candidate.meaning === "string" &&
    typeof candidate.action === "string"
  );
}

function parseErrorEnvelope(status: number, body: unknown): ErrorEnvelope {
  if (isErrorEnvelope(body)) {
    return {
      code: body.code,
      title: body.title,
      meaning: body.meaning,
      action: body.action,
      layer: typeof body.layer === "string" ? body.layer : "system",
      retryable: Boolean(body.retryable),
      details:
        body.details && typeof body.details === "object"
          ? (body.details as Record<string, unknown>)
          : {},
    };
  }
  if (body && typeof body === "object" && isErrorEnvelope((body as Record<string, unknown>).detail)) {
    return parseErrorEnvelope(status, (body as Record<string, unknown>).detail);
  }
  return {
    code: `HTTP_${status}`,
    title: status >= 500 ? "服务响应异常" : "请求未完成",
    meaning:
      typeof body === "string" && body.trim()
        ? body.slice(0, 240)
        : `服务端返回状态码 ${status}，未附带结构化说明。`,
    action: "请检查服务状态后重试，或查看实况室协作日志。",
    layer: "system",
    retryable: status >= 500 || status === 429,
    details: {},
  };
}

async function requestJson<T>(
  url: string,
  init?: RequestInit
): Promise<T> {
  const headers: Record<string, string> = {
    Accept: "application/json",
    ...(init?.headers as Record<string, string> | undefined),
  };
  if (init?.body !== undefined && !headers["Content-Type"]) {
    headers["Content-Type"] = "application/json";
  }

  let res: Response;
  try {
    res = await fetch(url, { ...init, headers });
  } catch (networkErr) {
    throw new ApiError(0, {
      code: "NETWORK_ERROR",
      title: "无法连接到后端服务",
      meaning:
        networkErr instanceof Error
          ? networkErr.message
          : "本地后端服务未响应或网络已断开。",
      action: "请确认单后端服务（默认端口 8000）正在运行后重试。",
      layer: "system",
      retryable: true,
      details: {},
    });
  }

  const contentType = res.headers.get("content-type") ?? "";
  let parsed: unknown = null;
  if (contentType.includes("application/json")) {
    parsed = await res.json().catch(() => null);
  } else {
    parsed = await res.text().catch(() => "");
  }

  if (!res.ok) {
    const envelope = parseErrorEnvelope(res.status, parsed);
    if (res.status === 409 && envelope.code === "JOB_CONFLICT") {
      const activeJobId =
        typeof envelope.details.active_job_id === "string"
          ? envelope.details.active_job_id
          : "";
      throw new JobConflictTakeover(activeJobId, envelope);
    }
    throw new ApiError(res.status, envelope);
  }

  return parsed as T;
}

export const apiClient = {
  // System
  getHealth: () => requestJson<HealthResponse>(ROUTES.health()),
  getErrorCatalog: () => requestJson<ErrorCatalogResponse>(ROUTES.errorCatalog()),

  // Models
  getModelPool: () => requestJson<ModelPoolConfig>(ROUTES.modelsPoolGet()),
  updateModelPool: (body: ModelPoolUpdateRequest) =>
    requestJson<ModelPoolConfig>(ROUTES.modelsPoolPut(), {
      method: "PUT",
      body: JSON.stringify(body),
    }),
  upsertModelEntry: (body: ModelEntryUpsertRequest) =>
    requestJson<ModelPoolConfig>(ROUTES.modelsEntryUpsert(), {
      method: "POST",
      body: JSON.stringify(body),
    }),
  deleteModelEntry: (modelId: string) =>
    requestJson<ModelDeleteResponse>(ROUTES.modelsEntryDelete(modelId), {
      method: "DELETE",
    }),
  applyRoutingStrategy: (body: RoutingStrategyRequest) =>
    requestJson<ModelPoolConfig>(ROUTES.modelsStrategy(), {
      method: "POST",
      body: JSON.stringify(body),
    }),
  scanModels: (body: ModelScanRequest = {}) =>
    requestJson<ModelScanResponse>(ROUTES.modelsScan(), {
      method: "POST",
      body: JSON.stringify(body),
    }),
  probeModels: (body: ModelProbeRequest = {}) =>
    requestJson<ModelProbeResponse>(ROUTES.modelsProbe(), {
      method: "POST",
      body: JSON.stringify(body),
    }),
  getModelStats: () => requestJson<ModelStatsResponse>(ROUTES.modelsStats()),

  // Engines
  listEngines: () => requestJson<EngineListResponse>(ROUTES.enginesList()),
  reloadEngines: () =>
    requestJson<EngineListResponse>(ROUTES.enginesReload(), { method: "POST" }),
  scaffoldEngine: (body: EngineScaffoldRequest) =>
    requestJson<EngineScaffoldResponse>(ROUTES.enginesScaffold(), {
      method: "POST",
      body: JSON.stringify(body),
    }),
  detectEngine: (pluginId: string) =>
    requestJson<EnvDetectionResult>(ROUTES.engineDetect(pluginId)),

  // Projects
  listProjects: () => requestJson<ProjectListResponse>(ROUTES.projectsList()),
  createProject: (body: ProjectCreateRequest) =>
    requestJson<ProjectOverview>(ROUTES.projectsCreate(), {
      method: "POST",
      body: JSON.stringify(body),
    }),
  getProjectOverview: (projectId: string) =>
    requestJson<ProjectOverview>(ROUTES.projectOverview(projectId), {
      cache: "no-store",
      signal: AbortSignal.timeout(5000),
    }),
  deleteProject: (projectId: string) =>
    requestJson<DeleteProjectResponse>(ROUTES.projectDelete(projectId), {
      method: "DELETE",
    }),
  listProjectEvents: (projectId: string, limit = 120) =>
    requestJson<EventListResponse>(ROUTES.projectEvents(projectId, limit)),
  getProjectScreen: (projectId: string) =>
    requestJson<ScreenSnapshotResponse>(ROUTES.projectScreen(projectId)),
  retryModelAttention: (
    projectId: string,
    itemId: string,
    body: RetryModelAttentionRequest = {}
  ) =>
    requestJson<RetryModelAttentionResponse>(
      ROUTES.projectRetryModelAttention(projectId, itemId),
      {
        method: "POST",
        body: JSON.stringify(body),
      }
    ),

  // L1
  getL1State: (projectId: string) =>
    requestJson<L1State>(ROUTES.l1State(projectId), { cache: "no-store", signal: AbortSignal.timeout(5000) }),
  submitL1Boundary: (projectId: string, body: L1BoundaryRequest) =>
    requestJson<L1State>(ROUTES.l1Boundary(projectId), {
      method: "POST",
      body: JSON.stringify(body),
    }),
  createL1Note: (projectId: string, body: L1NoteCreateRequest) =>
    requestJson<L1State>(ROUTES.l1Notes(projectId), {
      method: "POST",
      body: JSON.stringify(body),
    }),
  dealL1Cards: (projectId: string, body: L1DealRequest = {}) =>
    requestJson<L1State>(ROUTES.l1Deal(projectId), {
      method: "POST",
      body: JSON.stringify(body),
    }),
  updateL1Tray: (projectId: string, body: L1TrayUpdateRequest) =>
    requestJson<L1State>(ROUTES.l1Tray(projectId), {
      method: "POST",
      body: JSON.stringify(body),
    }),
  fuseL1Tray: (projectId: string, body: L1FuseRequest) =>
    requestJson<L1State>(ROUTES.l1Fuse(projectId), {
      method: "POST",
      body: JSON.stringify(body),
    }),
  lockL1Pillar: (projectId: string, body: L1LockPillarRequest) =>
    requestJson<L1State>(ROUTES.l1Lock(projectId), {
      method: "POST",
      body: JSON.stringify(body),
    }),
  unlockL1Pillar: (projectId: string, body: L1UnlockPillarRequest) =>
    requestJson<L1State>(ROUTES.l1Unlock(projectId), {
      method: "POST",
      body: JSON.stringify(body),
    }),
  draftL1Skeleton: (projectId: string) =>
    requestJson<L1State>(ROUTES.l1SkeletonDraft(projectId), { method: "POST" }),
  reviewL1Skeleton: (projectId: string) =>
    requestJson<L1State>(ROUTES.l1SkeletonReview(projectId), { method: "POST" }),
  resolveL1Skeleton: (projectId: string, body: L1ResolveReviewRequest) =>
    requestJson<L1State>(ROUTES.l1SkeletonResolve(projectId), {
      method: "POST",
      body: JSON.stringify(body),
    }),
  mergeL1Skeleton: (projectId: string) =>
    requestJson<L1State>(ROUTES.l1SkeletonMerge(projectId), { method: "POST" }),
  fillL1Detail: (projectId: string) =>
    requestJson<L1State>(ROUTES.l1DetailFill(projectId), { method: "POST" }),
  runL1Audit: (projectId: string) =>
    requestJson<L1State>(ROUTES.l1AuditRun(projectId), { method: "POST" }),
  repairL1Audit: (projectId: string, body: L1AuditRepairRequest) =>
    requestJson<L1State>(ROUTES.l1AuditRepair(projectId), {
      method: "POST",
      body: JSON.stringify(body),
    }),
  freezeL1Plan: (projectId: string, body: L1FreezeRequest) =>
    requestJson<L1State>(ROUTES.l1Freeze(projectId), {
      method: "POST",
      body: JSON.stringify(body),
    }),
  applyL1Revision: (projectId: string, body: L1ApplyRevisionRequest) =>
    requestJson<L1State>(ROUTES.l1ApplyRevision(projectId), {
      method: "POST",
      body: JSON.stringify(body),
    }),

  // L2
  getL2State: (projectId: string) =>
    requestJson<L2State>(ROUTES.l2State(projectId), { cache: "no-store", signal: AbortSignal.timeout(5000) }),
  handshakeL2: (projectId: string) =>
    requestJson<L2State>(ROUTES.l2Handshake(projectId), { method: "POST" }),
  selectL2Engine: (projectId: string, body: L2GateEngineRequest) =>
    requestJson<L2State>(ROUTES.l2GateEngine(projectId), {
      method: "POST",
      body: JSON.stringify(body),
    }),
  generateL2Plan: (projectId: string) =>
    requestJson<L2State>(ROUTES.l2Plan(projectId), { method: "POST" }),
  approveL2Plan: (projectId: string, body: L2GatePlanRequest) =>
    requestJson<L2State>(ROUTES.l2GatePlan(projectId), {
      method: "POST",
      body: JSON.stringify(body),
    }),
  controlL2: (projectId: string, body: L2ControlRequest) =>
    requestJson<L2State>(ROUTES.l2Control(projectId), {
      method: "POST",
      body: JSON.stringify(body),
    }),
  inspectL2Slice: (
    projectId: string,
    groupId: string,
    body: L2SliceInspectRequest
  ) =>
    requestJson<L2State>(ROUTES.l2SliceInspect(projectId, groupId), {
      method: "POST",
      body: JSON.stringify(body),
    }),
  openL2Adjudication: (projectId: string, body: L2OpenAdjudicationRequest) =>
    requestJson<L2State>(ROUTES.l2AdjudicationOpen(projectId), {
      method: "POST",
      body: JSON.stringify(body),
    }),
  decideL2Adjudication: (
    projectId: string,
    caseId: string,
    body: L2AdjudicationDecideRequest
  ) =>
    requestJson<L2State>(ROUTES.l2AdjudicationDecide(projectId, caseId), {
      method: "POST",
      body: JSON.stringify(body),
    }),
  smokeVerifyL2: (projectId: string) =>
    requestJson<BuildVerifyResult>(ROUTES.l2SmokeVerify(projectId), {
      method: "POST",
    }),

  // Governance (HUM-07 / CON-02 / ST-07) — frozen routes, GO_WORKSTREAMS 2.1
  listDecisions: (projectId: string) =>
    requestJson<HumanDecisionListResponse>(ROUTES.governanceDecisions(projectId)),
  listJobs: (projectId: string) =>
    requestJson<JobListResponse>(ROUTES.governanceJobs(projectId)),
  previewImpact: (projectId: string, body: ImpactPreviewRequest) =>
    requestJson<ImpactPreview>(ROUTES.governanceImpact(projectId), {
      method: "POST",
      body: JSON.stringify(body),
    }),

  // L3
  getL3State: (projectId: string) =>
    requestJson<L3State>(ROUTES.l3State(projectId), { cache: "no-store", signal: AbortSignal.timeout(5000) }),
  runL3Waves: (projectId: string, body: L3RunWaveRequest = {}) =>
    requestJson<L3State>(ROUTES.l3WavesRun(projectId), {
      method: "POST",
      body: JSON.stringify(body),
    }),
  rerunL3Group: (
    projectId: string,
    groupId: string,
    body: L3RerunGroupRequest = {}
  ) =>
    requestJson<L3State>(ROUTES.l3GroupRerun(projectId, groupId), {
      method: "POST",
      body: JSON.stringify(body),
    }),
  reviewL3Task: (
    projectId: string,
    taskId: string,
    body: L3ManualReviewRequest
  ) =>
    requestJson<L3State>(ROUTES.l3TaskReview(projectId, taskId), {
      method: "POST",
      body: JSON.stringify(body),
    }),
  rollbackL3Task: (
    projectId: string,
    taskId: string,
    body: L3RollbackTaskRequest
  ) =>
    requestJson<L3State>(ROUTES.l3TaskRollback(projectId, taskId), {
      method: "POST",
      body: JSON.stringify(body),
    }),
  listL3Artifacts: (projectId: string) =>
    requestJson<L3ArtifactListResponse>(ROUTES.l3Artifacts(projectId)),
  getL3ArtifactContent: (projectId: string, relPath: string) =>
    requestJson<L3ArtifactContentResponse>(
      ROUTES.l3ArtifactContent(projectId, relPath)
    ),
  runL3FinalVerify: (projectId: string) =>
    requestJson<L3State>(ROUTES.l3FinalVerify(projectId), { method: "POST" }),
  decideL3Release: (projectId: string, body: L3GateReleaseRequest) =>
    requestJson<L3State>(ROUTES.l3GateRelease(projectId), {
      method: "POST",
      body: JSON.stringify(body),
    }),
  applyRecovery: (projectId: string, body: RecoveryActionRequest) =>
    requestJson<L3State>(ROUTES.l3Recovery(projectId), {
      method: "POST",
      body: JSON.stringify(body),
    }),
  getTaskCandidate: (projectId: string, taskId: string) =>
    requestJson<TaskCandidateResponse>(ROUTES.l3TaskCandidate(projectId, taskId)),
  checkTaskCandidate: (
    projectId: string,
    taskId: string,
    body: CandidateCheckRequest = {}
  ) =>
    requestJson<CandidateCheckResponse>(ROUTES.l3TaskCandidateCheck(projectId, taskId), {
      method: "POST",
      body: JSON.stringify(body),
    }),
  getPreviewAssetUrl: (projectId: string, filePath: string) =>
    ROUTES.l3PreviewFile(projectId, filePath),
};
