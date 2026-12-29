import type { L2State } from "../../api/types";
import { DISCIPLINE_LABELS, NODE_KIND_LABELS } from "../../utils/labels";
import {
  formatMin,
  legacyStateLabelOf,
  legacyStateOf,
} from "./l2Helpers";

interface TaskDetailPanelProps {
  l2State: L2State | null;
  selectedNodeId: string;
  onSelectNode: (nodeId: string) => void;
  onOpenGates: () => void;
}

export function TaskDetailPanel({
  l2State,
  selectedNodeId,
  onSelectNode,
  onOpenGates,
}: TaskDetailPanelProps) {
  const node = l2State?.nodes.find((n) => n.node_id === selectedNodeId) ?? null;

  if (!node || !l2State) {
    return (
      <div id="task-detail-box" className="detail-box">
        <div style={{ color: "var(--text-muted)", fontSize: "12.5px" }}>
          点击上方流程图中的任意任务或模块，即可在此查看它的状态、排期与依赖信息。
        </div>
      </div>
    );
  }

  const incoming = l2State.edges.filter((e) => e.target === node.node_id);
  const outgoing = l2State.edges.filter((e) => e.source === node.node_id);

  return (
    <div id="task-detail-box" className="detail-box">
      <div className="l2-detail-compact">
        <div className="detail-section">
          <div
            style={{
              display: "flex",
              alignItems: "center",
              gap: 8,
              flexWrap: "wrap",
              marginBottom: 6,
            }}
          >
            <strong style={{ fontSize: "13.5px", color: "var(--text)" }}>{node.title}</strong>
            <span className={`state-pill st-${legacyStateOf(node.status)}`}>
              {legacyStateLabelOf(node.status)}
            </span>
            {node.is_critical && <span className="pill pill-gold">关键路径</span>}
            {node.is_pilot_slice && <span className="pill">最小可玩闸门</span>}
            {node.is_human_inspect_anchor && <span className="pill pill-gold">★ 亮点检验锚点</span>}
          </div>
          <div
            style={{
              fontSize: 12,
              color: "var(--text-muted)",
              display: "flex",
              gap: 12,
              flexWrap: "wrap",
            }}
          >
            <span>
              编号：<code>{node.node_id}</code>
            </span>
            <span>类型：{NODE_KIND_LABELS[node.kind]}</span>
            <span>Wave {node.wave_index}</span>
            <span>预计：{formatMin(node.est_minutes)}</span>
            <span>实测：{formatMin(node.actual_minutes)}</span>
          </div>
          <div
            style={{
              fontSize: 12,
              color: "var(--text-muted)",
              display: "flex",
              gap: 12,
              flexWrap: "wrap",
              marginTop: 5,
            }}
          >
            <span>
              CPM：最早 {node.earliest_start.toFixed(1)}m → {node.earliest_end.toFixed(1)}m
            </span>
            <span>浮动：{node.slack_minutes.toFixed(1)}m</span>
            <span>优先级：{node.priority_rank}</span>
            <span>核心切片：{node.is_core ? "是" : "否"}</span>
          </div>
        </div>

        {(node.is_human_inspect_anchor || node.highlight_anchor_title || node.player_check_hint) && (
          <div className="detail-section">
            <h4>★ 亮点人工检验锚点</h4>
            <div>
              锚点：<strong>{node.highlight_anchor_title || node.highlight_anchor_id || "—"}</strong>
            </div>
            <div>检验要点：{node.player_check_hint || "—"}</div>
            {node.status === "awaiting_inspect" && (
              <div style={{ marginTop: 8 }}>
                <button
                  type="button"
                  className="quiet-btn btn-xs gold-outline"
                  onClick={onOpenGates}
                >
                  前往「待你确认」检验 →
                </button>
              </div>
            )}
          </div>
        )}

        <div className="detail-section">
          <h4>上下游依赖关系</h4>
          <div style={{ marginBottom: 6 }}>
            上游依赖：{" "}
            {incoming.length > 0
              ? incoming.map((e) => (
                  <button
                    key={`${e.source}->${e.target}`}
                    type="button"
                    className="dep-link"
                    data-task-id={e.source}
                    title={`点击查看 ${e.source}（${e.reason}）`}
                    onClick={() => onSelectNode(e.source)}
                  >
                    {e.source}
                  </button>
                ))
              : "无（起点）"}
          </div>
          <div>
            下游切片：{" "}
            {outgoing.length > 0
              ? outgoing.map((e) => (
                  <button
                    key={`${e.source}->${e.target}`}
                    type="button"
                    className="dep-link"
                    data-task-id={e.target}
                    title={`点击查看 ${e.target}（${e.reason}）`}
                    onClick={() => onSelectNode(e.target)}
                  >
                    {e.target}
                  </button>
                ))
              : "无（终端）"}
          </div>
        </div>

        <div className="detail-section" style={{ gridColumn: "1 / -1" }}>
          <h4>组内任务（{node.tasks.length} 项 · 写域白名单与验收口径）</h4>
          {node.tasks.length === 0 ? (
            <div style={{ color: "var(--text-muted)", fontSize: 12 }}>
              纯确定性核验节点，无 LLM 生产任务。
            </div>
          ) : (
            <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
              {node.tasks.map((t) => (
                <div key={t.task_id} className="gov-item">
                  <div className="gov-item-head">
                    <strong>
                      [{DISCIPLINE_LABELS[t.discipline] ?? t.discipline}] {t.title}
                    </strong>
                    <span className="gov-mono">{t.task_id}</span>
                    <span className="gov-chip">预计 {formatMin(t.est_minutes)}</span>
                    <span className="gov-chip">槽位 {t.slot}</span>
                  </div>
                  {t.requirement_summary && (
                    <div className="gov-note">要求：{t.requirement_summary}</div>
                  )}
                  <div className="gov-note">
                    写域：<code>{t.write_scopes.join("、") || "无"}</code>
                  </div>
                  {t.acceptance_clauses.length > 0 && (
                    <div className="gov-note">验收条款：{t.acceptance_clauses.join("；")}</div>
                  )}
                  {t.req_ids.length > 0 && (
                    <div className="gov-note">
                      关联需求：<code>{t.req_ids.join("、")}</code>
                    </div>
                  )}
                  {t.asset_ids.length > 0 && (
                    <div className="gov-note">
                      资产：<code>{t.asset_ids.join("、")}</code>
                    </div>
                  )}
                </div>
              ))}
            </div>
          )}
        </div>

        <div className="detail-section" style={{ gridColumn: "1 / -1" }}>
          <h4>导出接口表与逻辑资产 ID</h4>
          <div className="gov-note">
            关联模块：<code>{node.module_ids.join("、") || "—"}</code> · 需求：
            <code>{node.req_ids.join("、") || "—"}</code>
          </div>
          {node.exported_interfaces.length > 0 ? (
            node.exported_interfaces.map((iface) => (
              <div key={`${iface.module_id}:${iface.file_path}`} className="gov-note">
                <code>{iface.module_id}</code> → <code>{iface.file_path}</code>：
                {iface.exports.join(", ") || "—"}
                {iface.events.length > 0 ? `（事件：${iface.events.join(", ")}）` : ""}
              </div>
            ))
          ) : (
            <div className="gov-note">尚无导出接口记录。</div>
          )}
          <div className="gov-note" style={{ marginTop: 4 }}>
            逻辑资产 ID：<code>{node.asset_ids.join("、") || "—"}</code>
          </div>
        </div>
      </div>
    </div>
  );
}
