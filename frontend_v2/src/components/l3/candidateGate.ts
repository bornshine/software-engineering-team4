import { apiClient } from "../../api/client";
import type { TaskCandidateResponse } from "../../api/types";

export interface ExpectedCandidate {
  version?: number | null;
  fingerprint?: string;
}

export interface CandidateGateResult {
  ok: boolean;
  message?: string;
  candidate?: TaskCandidateResponse;
}

function nonEmpty(value: string | null | undefined): value is string {
  return typeof value === "string" && value.trim().length > 0;
}

export function candidateReviewLabel(status: string | null | undefined): string {
  switch (status) {
    case "awaiting":
      return "待人工复核";
    case "approved":
      return "已人工复核通过";
    case "rejected":
      return "已人工退回";
    case "stale":
      return "候选已失效";
    case "none":
      return "尚无人工复核";
    default:
      return status ? status : "复核状态未知";
  }
}

export function autoQaLabel(passed: boolean | null | undefined): string {
  if (passed === true) return "自动 QA 通过（非人工批准）";
  if (passed === false) return "自动 QA 未通过";
  return "自动 QA 无结论";
}

/**
 * HUM-08: before approving / rejecting a manual-review task, fetch the
 * authoritative candidate snapshot from the backend and refuse to submit when
 * the candidate is missing, damaged, stale, or no longer matches the version /
 * fingerprint the human is looking at.
 */
export async function verifyTaskCandidate(
  projectId: string,
  taskId: string,
  expected?: ExpectedCandidate
): Promise<CandidateGateResult> {
  let candidate: TaskCandidateResponse;
  try {
    candidate = await apiClient.getTaskCandidate(projectId, taskId);
  } catch (err) {
    const message = err instanceof Error ? err.message : String(err);
    return { ok: false, message: `读取任务候选失败：${message}` };
  }
  if (nonEmpty(candidate.project_id) && candidate.project_id !== projectId) {
    return { ok: false, message: "候选归属项目不一致，禁止提交人工复核。" };
  }
  if (nonEmpty(candidate.task_id) && candidate.task_id !== taskId) {
    return { ok: false, message: "候选归属任务不一致，禁止提交人工复核。" };
  }
  if (!nonEmpty(candidate.candidate_id)) {
    return {
      ok: false,
      message: "候选缺失：后端未返回 candidate_id，禁止提交人工复核，请先让任务重新产出候选。",
    };
  }
  const version = candidate.candidate_version;
  if (typeof version !== "number" || !Number.isFinite(version) || version <= 0) {
    return { ok: false, message: "候选版本缺失或损坏，禁止提交人工复核。" };
  }
  const fingerprint = candidate.candidate_fingerprint;
  if (!nonEmpty(fingerprint)) {
    return { ok: false, message: "候选指纹缺失或损坏，禁止提交人工复核。" };
  }
  if (expected?.version !== null && expected?.version !== undefined && expected.version !== version) {
    return {
      ok: false,
      message: `候选版本不匹配：页面对应候选为 v${expected.version}，后端当前候选为 v${version}（可能已被重新产出），请刷新后重新核对。`,
    };
  }
  if (nonEmpty(expected?.fingerprint) && expected.fingerprint !== fingerprint) {
    return {
      ok: false,
      message: "候选指纹不匹配：页面所看的候选与后端当前候选不一致（可能已被重新产出），请刷新后重新核对。",
    };
  }
  if (candidate.review_status === "stale") {
    return { ok: false, message: "候选已失效（stale），请刷新后重新产出或重跑，再提交人工复核。" };
  }
  return { ok: true, candidate };
}
