import type { TaskGraphNode, TimeScheduleSummary } from "../../api/types";
import { legacyStateLabelOf, legacyStateOf } from "./l2Helpers";

interface GanttViewProps {
  nodes: TaskGraphNode[];
  schedule: TimeScheduleSummary | null;
  onSelectNode: (nodeId: string) => void;
}

function pct(value: number, total: number): number {
  if (!Number.isFinite(value) || !Number.isFinite(total) || total <= 0) return 0;
  return Math.max(0, Math.min(100, (value / total) * 100));
}

export function GanttView({ nodes, schedule, onSelectNode }: GanttViewProps) {
  if (nodes.length === 0) {
    return (
      <>
        <div className="gantt-legend">
          <span className="gl-item">
            <i className="gl-box gl-base"></i>计划周期
          </span>
          <span className="gl-item">
            <i className="gl-box gl-cp"></i>核心主线
          </span>
          <span className="gl-item">
            <i className="gl-box gl-delay"></i>返工延期
          </span>
        </div>
        <div className="gantt-wrap">
          <div className="empty-tip">暂无任务数据。</div>
        </div>
      </>
    );
  }

  const sorted = [...nodes].sort(
    (a, b) =>
      a.earliest_start - b.earliest_start ||
      a.priority_rank - b.priority_rank ||
      a.node_id.localeCompare(b.node_id)
  );
  const maxSpan = Math.max(
    1,
    schedule?.estimated_total_minutes ?? 0,
    schedule?.time_budget_minutes ?? 0,
    ...sorted.map(
      (n) =>
        Math.max(n.earliest_end, n.earliest_start + n.est_minutes, n.actual_minutes) +
        Math.max(0, n.slack_minutes)
    )
  );

  return (
    <>
      <div className="gantt-legend">
        <span className="gl-item">
          <i className="gl-box gl-base"></i>计划周期
        </span>
        <span className="gl-item">
          <i className="gl-box gl-cp"></i>核心主线
        </span>
        <span className="gl-item">
          <i className="gl-box gl-delay"></i>返工延期
        </span>
      </div>
      <div className="gantt-wrap">
        {sorted.map((node) => {
          const start = Math.max(0, node.earliest_start);
          const end = Math.max(node.earliest_end, start + Math.max(0.1, node.est_minutes));
          const duration = Math.max(0.1, end - start);
          const leftPct = pct(start, maxSpan);
          const basePct = Math.max(0.8, pct(duration, maxSpan));
          const delay = Math.max(0, node.actual_minutes - node.est_minutes);
          const delayPct = pct(delay, maxSpan);
          const slack = Math.max(0, node.slack_minutes);
          const slackLeftPct = pct(end, maxSpan);
          const slackPct = pct(slack, maxSpan);
          const barCls = node.is_critical ? "gantt-bar-cp" : "gantt-bar-base";
          return (
            <div
              key={node.node_id}
              className="gantt-row"
              data-node-id={node.node_id}
              title={`${node.node_id} · ${node.title}`}
              onClick={() => onSelectNode(node.node_id)}
            >
              <div className="gantt-id-cell">
                <strong>{node.node_id}</strong>
                <span className={`state-pill st-${legacyStateOf(node.status)}`}>
                  {legacyStateLabelOf(node.status)}
                </span>
              </div>
              <div className="gantt-track">
                {slack > 0 && (
                  <div
                    className="gantt-slack"
                    style={{ left: `${slackLeftPct}%`, width: `${slackPct}%` }}
                    title={`浮动缓冲 ${slack.toFixed(1)}m`}
                  />
                )}
                <div
                  className={`gantt-bar ${barCls}`}
                  style={{ left: `${leftPct}%`, width: `${basePct}%` }}
                  title={`${node.title} · 计划 ${node.est_minutes.toFixed(1)}m`}
                />
                {delay > 0 && (
                  <div
                    className="gantt-bar gantt-bar-delay"
                    style={{
                      left: `${Math.min(99, leftPct + basePct)}%`,
                      width: `${Math.max(0.5, delayPct)}%`,
                    }}
                    title={`返工延期 ${delay.toFixed(1)}m`}
                  />
                )}
              </div>
              <div className="gantt-meta">
                计划 {node.est_minutes.toFixed(1)}m · 第 {start.toFixed(1)}–{end.toFixed(1)}m
                {slack > 0 ? ` · 缓冲 ${slack.toFixed(1)}m` : ""}
                {node.actual_minutes > 0 ? ` · 实测 ${node.actual_minutes.toFixed(1)}m` : ""}
              </div>
            </div>
          );
        })}
      </div>
    </>
  );
}
