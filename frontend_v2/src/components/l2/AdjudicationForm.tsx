import { useState } from "react";
import type {
  AdjudicationTrigger,
  L2OpenAdjudicationRequest,
  TaskGraphNode,
} from "../../api/types";
import { ADJUDICATION_TRIGGER_LABELS } from "../../utils/labels";

interface AdjudicationFormProps {
  nodes: TaskGraphNode[];
  busy: boolean;
  onSubmit: (payload: L2OpenAdjudicationRequest) => Promise<boolean>;
  onCancel?: () => void;
}

const TRIGGERS: AdjudicationTrigger[] = [
  "player_revision_request",
  "scope_guard_violation",
  "time_budget_overrun",
  "l3_circuit_breaker",
];

export function AdjudicationForm({
  nodes,
  busy,
  onSubmit,
  onCancel,
}: AdjudicationFormProps) {
  const [trigger, setTrigger] = useState<AdjudicationTrigger>("player_revision_request");
  const [title, setTitle] = useState("");
  const [problem, setProblem] = useState("");
  const [targetGroupId, setTargetGroupId] = useState("");

  const canSubmit = title.trim().length >= 2 && problem.trim().length >= 2 && !busy;

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!canSubmit) return;
    const ok = await onSubmit({
      trigger,
      title: title.trim(),
      problem_statement: problem.trim(),
      target_group_id: targetGroupId,
    });
    if (ok) {
      setTrigger("player_revision_request");
      setTitle("");
      setProblem("");
      setTargetGroupId("");
    }
  };

  return (
    <form className="section-stack" style={{ gap: 8 }} onSubmit={handleSubmit}>
      <div className="form-row">
        <label>触发类型</label>
        <select
          value={trigger}
          onChange={(e) => setTrigger(e.target.value as AdjudicationTrigger)}
        >
          {TRIGGERS.map((t) => (
            <option key={t} value={t}>
              {ADJUDICATION_TRIGGER_LABELS[t]}
            </option>
          ))}
        </select>
      </div>

      <div className="form-row">
        <label>案件标题（2–120 字）</label>
        <input
          value={title}
          maxLength={120}
          placeholder="如：玩家提出新增无尽模式 / 切片微调越界"
          onChange={(e) => setTitle(e.target.value)}
        />
      </div>

      <div className="form-row">
        <label>关联切片（可选，留空由系统自动选择目标切片）</label>
        <select value={targetGroupId} onChange={(e) => setTargetGroupId(e.target.value)}>
          <option value="">自动选择目标切片</option>
          {nodes.map((n) => (
            <option key={n.node_id} value={n.node_id}>
              {n.node_id} · {n.title}
            </option>
          ))}
        </select>
      </div>

      <div className="form-row">
        <label>问题描述</label>
        <textarea
          rows={4}
          value={problem}
          placeholder="描述需求变更或异常问题，系统将自动止损并生成 3 套带时间账单方案……"
          onChange={(e) => setProblem(e.target.value)}
        />
      </div>

      <div className="btn-row">
        <button type="submit" className="primary-btn" disabled={!canSubmit}>
          {busy ? "正在生成 3 套时间账单方案…" : "静默止损并生成 3 套方案"}
        </button>
        {onCancel && (
          <button type="button" className="quiet-btn" disabled={busy} onClick={onCancel}>
            取消
          </button>
        )}
      </div>
    </form>
  );
}
