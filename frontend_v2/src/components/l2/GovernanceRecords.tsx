import { useCallback, useEffect, useState } from "react";
import { apiClient } from "../../api/client";
import type { HumanDecision, JobRecord } from "../../api/types";
import { useWorkspace } from "../../state/WorkspaceContext";
import { isoShort } from "./l2Helpers";

const GATE_LABELS: Record<string, string> = {
  plan_approval: "排期批准",
  slice_inspect: "切片检验",
  manual_review: "人工复核",
  rollback: "任务回滚",
  gate_release: "封版放行",
  rework: "打回返工",
  revision: "受控改案",
  adjudication: "紧急裁决",
  recovery: "中断恢复",
  budget_authorization: "预算授权",
  control: "运行控制",
};

const DECISION_ACTION_LABELS: Record<string, string> = {
  approved: "批准",
  rejected: "退回",
  skipped: "跳过",
  direct: "免检直通",
  micro_tweak: "限域微调",
  rework: "返工",
  rollback: "回滚",
  revision: "改案",
  released: "封版",
  authorized: "授权",
  paused: "暂停",
  resumed: "恢复",
  recovered: "已恢复",
};

const JOB_STATUS_LABELS: Record<string, string> = {
  running: "运行中",
  completed: "已完成",
  failed: "失败",
  interrupted: "已中断",
  recovering: "恢复中",
};

function errText(err: unknown): string {
  if (err instanceof Error) return err.message;
  return String(err);
}

/**
 * HUM-07 / CON-02: real human-decision and job records read from
 * GET /governance/decisions and GET /governance/jobs. Failures are shown
 * explicitly — never replaced by fabricated sample rows.
 */
export function GovernanceRecords() {
  const { selectedProjectId, l2State, l3State } = useWorkspace();
  const [decisions, setDecisions] = useState<HumanDecision[]>([]);
  const [jobs, setJobs] = useState<JobRecord[]>([]);
  const [decisionsLoaded, setDecisionsLoaded] = useState(false);
  const [jobsLoaded, setJobsLoaded] = useState(false);
  const [decisionsError, setDecisionsError] = useState("");
  const [jobsError, setJobsError] = useState("");
  const [loading, setLoading] = useState(false);

  const reload = useCallback(async () => {
    if (!selectedProjectId) return;
    setLoading(true);
    setDecisionsError("");
    setJobsError("");
    try {
      const res = await apiClient.listDecisions(selectedProjectId);
      setDecisions(res.items ?? []);
      setDecisionsLoaded(true);
    } catch (err) {
      setDecisionsError(errText(err));
    }
    try {
      const res = await apiClient.listJobs(selectedProjectId);
      setJobs(res.items ?? []);
      setJobsLoaded(true);
    } catch (err) {
      setJobsError(errText(err));
    }
    setLoading(false);
  }, [selectedProjectId]);

  useEffect(() => {
    setDecisionsLoaded(false);
    setJobsLoaded(false);
    void reload();
  }, [reload, l2State?.revision, l3State?.revision]);

  return (
    <>
      <section className="gov-card">
        <div className="gov-card-head">
          <div>
            <h4>人工决定记录 ({decisions.length})</h4>
            <div className="gov-note">
              可归属到具体门禁、对象版本与指纹的人类拍板记录；被后续回滚或改案作废的决定保留原记录并标注失效原因。
            </div>
          </div>
          <div className="gov-head-actions">
            <button
              type="button"
              className="quiet-btn btn-xs"
              disabled={loading || !selectedProjectId}
              onClick={() => void reload()}
            >
              ↻ 刷新记录
            </button>
          </div>
        </div>
        {decisionsError ? (
          <div className="gov-alert">读取人工决定记录失败：{decisionsError}</div>
        ) : !decisionsLoaded ? (
          <div className="gov-note">正在读取人工决定记录…</div>
        ) : decisions.length === 0 ? (
          <div className="gov-note">尚无人工决定记录：当前项目还没有经人工批准、退回、授权或恢复的操作。</div>
        ) : (
          decisions.map((d) => (
            <div key={d.decision_id} className={`gov-item ${d.invalidated ? "" : "is-ok"}`}>
              <div className="gov-item-head">
                <strong>{GATE_LABELS[d.gate] ?? d.gate}</strong>
                <span className={`gov-pill ${d.invalidated ? "is-warn" : "is-ok"}`}>
                  {DECISION_ACTION_LABELS[d.action] ?? d.action}
                </span>
                <span className="gov-chip">对象 {d.target_kind}:{d.target_id || "—"}</span>
                {d.object_version && <span className="gov-chip">版本 {d.object_version}</span>}
                {d.actor && <span className="gov-chip">签收 {d.actor}</span>}
                {d.invalidated && <span className="gov-pill is-fail">已失效</span>}
                <span className="gov-mono">{isoShort(d.created_at)}</span>
              </div>
              {d.object_fingerprint && (
                <div className="gov-note">
                  指纹：<code title={d.object_fingerprint}>{d.object_fingerprint.slice(0, 24)}…</code>
                </div>
              )}
              {d.spec_version && <div className="gov-note">规范版本：{d.spec_version}</div>}
              {d.note && <div className="gov-note">备注：{d.note}</div>}
              {d.invalidated && (
                <div className="gov-note">
                  失效原因：{d.invalidated_reason || "—"}
                  {d.invalidated_at ? ` · ${isoShort(d.invalidated_at)}` : ""}
                </div>
              )}
              <div className="gov-note">决定编号：<code>{d.decision_id}</code></div>
            </div>
          ))
        )}
      </section>

      <section className="gov-card">
        <div className="gov-card-head">
          <div>
            <h4>作业记录 ({jobs.length})</h4>
            <div className="gov-note">
              后台作业的真实运行 / 完成 / 失败 / 中断 / 恢复状态；仅 running 表示作业确实在执行中。
            </div>
          </div>
          <div className="gov-head-actions">
            <span className="gov-chip">运行中 {jobs.filter((j) => j.status === "running").length}</span>
            <span className="gov-chip">已中断 {jobs.filter((j) => j.status === "interrupted").length}</span>
          </div>
        </div>
        {jobsError ? (
          <div className="gov-alert">读取作业记录失败：{jobsError}</div>
        ) : !jobsLoaded ? (
          <div className="gov-note">正在读取作业记录…</div>
        ) : jobs.length === 0 ? (
          <div className="gov-note">尚无作业记录。</div>
        ) : (
          [...jobs].reverse().map((j) => {
            const status = j.status ?? "running";
            return (
              <div key={j.job_id} className="gov-item">
                <div className="gov-item-head">
                  <strong>{j.operation}</strong>
                  <span
                    className={`gov-pill ${
                      status === "completed"
                        ? "is-ok"
                        : status === "failed" || status === "interrupted"
                        ? "is-fail"
                        : "is-warn"
                    }`}
                  >
                    {JOB_STATUS_LABELS[status] ?? status}
                  </span>
                  <span className="gov-chip">层级 {j.layer}</span>
                  {j.actor && <span className="gov-chip">执行者 {j.actor}</span>}
                  {j.target && <span className="gov-chip">目标 {j.target}</span>}
                  <span className="gov-mono">开始 {isoShort(j.started_at)}</span>
                  {j.finished_at && <span className="gov-mono">结束 {isoShort(j.finished_at)}</span>}
                </div>
                {(j.current_step || status === "recovering") && (
                  <div className="gov-note">
                    当前步骤：{j.current_step || "—"}
                    {status === "recovering" ? "（恢复中）" : ""}
                  </div>
                )}
                {j.result_summary && <div className="gov-note">结果：{j.result_summary}</div>}
                {j.error && <div className="gov-alert">错误：{j.error}</div>}
                <div className="gov-note">作业编号：<code>{j.job_id}</code></div>
              </div>
            );
          })
        )}
      </section>
    </>
  );
}
