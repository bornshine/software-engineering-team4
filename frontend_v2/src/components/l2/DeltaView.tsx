import type { L2State } from "../../api/types";
import {
  formatMin,
  isoShort,
  legacyStateLabelOf,
} from "./l2Helpers";

interface DeltaViewProps {
  l2State: L2State;
  onOpenAdjudication: () => void;
  onSelectNode: (nodeId: string) => void;
}

export function DeltaView({ l2State, onOpenAdjudication, onSelectNode }: DeltaViewProps) {
  const ledger = l2State.reuse_ledger;
  const latest = ledger.length > 0 ? ledger[ledger.length - 1] : null;
  const latestCase = latest
    ? l2State.adjudication_cases.find((c) => c.case_id === latest.adjudication_case_id)
    : null;
  const prevVersion =
    latestCase?.revision_order?.base_spec_version ||
    (ledger.length > 1 ? ledger[ledger.length - 2].spec_version : "首版");

  return (
    <>
      <div style={{ display: "flex", justifyContent: "flex-end", marginBottom: 8 }}>
        <button type="button" className="quiet-btn btn-xs" onClick={onOpenAdjudication}>
          + 提出修改 / 回流 L1
        </button>
      </div>

      <div className="card-grid">
        <div className="info-card">
          <h4>当前版本基线：{l2State.spec_version || "—"}</h4>
          <div>
            规范哈希：
            <code title={l2State.spec_sha256}>
              {l2State.spec_sha256 ? `${l2State.spec_sha256.slice(0, 16)}…` : "—"}
            </code>
          </div>
          <div>
            交接安检：
            <strong>{l2State.handshake_passed ? "已通过" : "未通过"}</strong> · 受控升版{" "}
            <strong>{ledger.length}</strong> 次
          </div>
          <div>
            当前切片检验模式：
            <strong>
              {l2State.slice_inspect_mode === "dock_on_highlight"
                ? "亮点切片停靠"
                : "免检直通"}
            </strong>
          </div>
        </div>

        {latest ? (
          <div className="info-card">
            <h4>
              最近版本更新：{prevVersion} → {latest.spec_version}
            </h4>
            <div>
              直接复用：<strong>{latest.reused_node_ids.length}</strong> 项切片
            </div>
            <div>
              需要重做：<strong>{latest.dirty_node_ids.length}</strong> 项切片
            </div>
            <div>
              关联案件：<code>{latest.adjudication_case_id || "—"}</code> · 记录于{" "}
              {isoShort(latest.created_at)}
            </div>
            <div className="saved-hours">
              节省预计工时：<strong className="num">{formatMin(latest.saved_minutes)}</strong>
            </div>
          </div>
        ) : (
          <div className="info-card">
            <h4>当前为首个版本</h4>
            <div style={{ color: "var(--text-muted)" }}>
              如需对局部玩法、文案或美术进行调整，可点击顶部「提出修改」发起定向改动，系统会自动复用未受影响的任务。
            </div>
          </div>
        )}

        <div className="info-card">
          <h4>受控升版台账 ({ledger.length})</h4>
          {ledger.length === 0 ? (
            <div style={{ color: "var(--text-muted)" }}>暂无受控升版记录</div>
          ) : (
            ledger.map((item, idx) => (
              <div key={`${item.adjudication_case_id}-${idx}`}>
                • <code>{item.spec_version || "—"}</code> · 复用{" "}
                <strong>{item.reused_node_ids.length}</strong> / 标脏{" "}
                <strong>{item.dirty_node_ids.length}</strong> · 节省{" "}
                <strong className="num">{formatMin(item.saved_minutes)}</strong>
                {item.adjudication_case_id ? ` · 案件 ${item.adjudication_case_id}` : ""} ·{" "}
                {isoShort(item.created_at)}
              </div>
            ))
          )}
        </div>
      </div>

      <table className="data-table">
        <thead>
          <tr>
            <th>切片</th>
            <th>状态</th>
            <th>版本变更标记</th>
            <th>所属版本</th>
          </tr>
        </thead>
        <tbody>
          {l2State.nodes.length === 0 ? (
            <tr>
              <td colSpan={4} style={{ color: "var(--text-muted)" }}>
                尚未生成垂直切片任务图。
              </td>
            </tr>
          ) : (
            l2State.nodes.map((node) => {
              const isReused = Boolean(latest?.reused_node_ids.includes(node.node_id));
              const isDirty = Boolean(latest?.dirty_node_ids.includes(node.node_id));
              let tag = <span style={{ color: "var(--text-muted)" }}>—</span>;
              if (isReused) {
                tag = <span className="tag-delta tag-REUSED">复用</span>;
              } else if (isDirty) {
                tag = <span className="tag-delta tag-DIRTY_RERUN">标脏重做</span>;
              } else if (node.status === "cut") {
                tag = <span className="tag-delta tag-RETAINED">已裁减</span>;
              } else if (node.status === "merged") {
                tag = <span className="tag-delta tag-RETAINED">保留</span>;
              }
              return (
                <tr
                  key={node.node_id}
                  style={{ cursor: "pointer" }}
                  onClick={() => onSelectNode(node.node_id)}
                >
                  <td>
                    <strong>{node.node_id}</strong> {node.title}
                  </td>
                  <td>{legacyStateLabelOf(node.status)}</td>
                  <td>{tag}</td>
                  <td className="mono">{latest ? latest.spec_version : l2State.spec_version || "—"}</td>
                </tr>
              );
            })
          )}
        </tbody>
      </table>
    </>
  );
}
