import { useWorkspace } from "../state/WorkspaceContext";
import { formatMinutes } from "../utils/labels";

export function StudioLiveStrip() {
  const {
    selectedProjectId,
    overview,
    activeLayer,
    setActiveLayer,
    reopenAllAttentionItems,
    refreshOverview,
    refreshL1,
    refreshL2,
    refreshL3,
  } = useWorkspace();

  if (!selectedProjectId || !overview) return null;

  const attentionCount = overview.attention_items.length;
  const isRunning = overview.is_running === true;
  // 老版 Studio：跨层实时条只在 02 制作排程 / 03 执行产出 或存在待处理阻断时显示
  if (activeLayer === "l1" && attentionCount === 0 && !isRunning) return null;

  const stateCls = attentionCount > 0 ? "attention" : isRunning ? "working" : "idle";
  const stateLabel = attentionCount > 0 ? "待处理" : isRunning ? "运行中" : "空闲待命";
  const pct = Math.min(100, Math.max(0, overview.progress_percent));

  return (
    <section
      id="studio-live-strip"
      className={`studio-live-strip${attentionCount > 0 ? " is-attention" : isRunning ? " is-working" : ""}`}
      aria-live="polite"
    >
      <div className="sls-left">
        <span className={`sls-state-pill ${stateCls}`}>
          {isRunning && <span className="sls-pulse" aria-hidden="true" />}
          {stateLabel}
        </span>
        <span className="sls-progress-text">{overview.project_name}</span>
        {isRunning && overview.active_actor && (
          <span className="panel-sub" style={{ margin: 0 }}>
            {overview.active_actor}
            {overview.active_operation ? ` · ${overview.active_operation}` : ""}
          </span>
        )}
        {attentionCount > 0 && (
          <button type="button" className="chip gold" style={{ cursor: "pointer" }} onClick={reopenAllAttentionItems}>
            待处理 {attentionCount} 项
          </button>
        )}
      </div>

      <div className="sls-progress-wrap">
        <span className="sls-progress-text">{Math.round(pct)}%</span>
        <div className="sls-track">
          <div className="sls-fill" style={{ width: `${pct}%` }} />
        </div>
        <span className="panel-sub" style={{ margin: 0 }}>
          已耗时 {formatMinutes(overview.elapsed_minutes)} / 剩余 {formatMinutes(overview.estimated_remaining_minutes)}
        </span>
      </div>

      <div className="sls-actions">
        {attentionCount > 0 && (
          <button type="button" className="sls-cta-attn" onClick={reopenAllAttentionItems}>
            处理待办
          </button>
        )}
        {activeLayer === "l1" && (
          <button type="button" className="studio-btn btn-xs" onClick={() => setActiveLayer("l2")}>
            前往 02 制作排程 →
          </button>
        )}
        {activeLayer === "l2" && (
          <button type="button" className="studio-btn btn-xs" onClick={() => setActiveLayer("l3")}>
            前往 03 执行产出 →
          </button>
        )}
        <button
          type="button"
          className="studio-btn btn-xs"
          onClick={() => {
            void refreshOverview();
            void refreshL1();
            void refreshL2();
            void refreshL3();
          }}
        >
          ↻ 刷新
        </button>
      </div>
    </section>
  );
}
