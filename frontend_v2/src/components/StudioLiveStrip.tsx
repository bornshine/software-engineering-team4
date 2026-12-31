import { useWorkspace } from "../state/WorkspaceContext";
import { formatMinutes } from "../utils/labels";

export function StudioLiveStrip() {
  const {
    selectedProjectId,
    overview,
    l2State,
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
  const technicalBlock = overview.attention_items.some((item) => item.kind === "l3_technical_block");
  const isRunning = overview.is_running === true;
  const interrupted = !isRunning && overview.l3_status === "BLOCKED";
  const groups = (l2State?.nodes ?? []).filter((node) => node.status !== "cut");
  // 老版 Studio：跨层实时条只在 02 制作排程 / 03 执行产出 或存在待处理阻断时显示
  if (activeLayer === "l1" && attentionCount === 0 && !isRunning && !interrupted) return null;

  const stateCls = attentionCount > 0 || interrupted ? "attention" : isRunning ? "working" : "idle";
  const stateLabel = technicalBlock ? "技术阻塞" : interrupted ? "执行已中断" : attentionCount > 0 ? "待处理" : isRunning ? "运行中" : "空闲待命";
  const pct = Math.min(100, Math.max(0, overview.progress_percent));

  return (
    <section
      id="studio-live-strip"
      className={`studio-live-strip${stateCls === "attention" ? " is-attention" : isRunning ? " is-working" : ""}`}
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
        <span className="sls-progress-text">项目 {Math.round(pct)}%</span>
        <div className="sls-track">
          <div className="sls-fill" style={{ width: `${pct}%` }} />
        </div>
        <span className="panel-sub" style={{ margin: 0 }}>
          {groups.length > 0 && `已合流 ${groups.filter((node) => node.status === "merged").length}/${groups.length} · `}
          实测 {formatMinutes(overview.elapsed_minutes)} / 预计剩余 {formatMinutes(overview.estimated_remaining_minutes)}
        </span>
      </div>

      <div className="sls-actions">
        {attentionCount > 0 && (
          <button type="button" className="sls-cta-attn" onClick={reopenAllAttentionItems}>
            {technicalBlock ? "查看阻塞与重试" : "处理待办"}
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
