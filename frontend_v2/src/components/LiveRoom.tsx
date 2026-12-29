import { useState } from "react";
import { useWorkspace } from "../state/WorkspaceContext";
import { formatTimeShort } from "../utils/labels";

export function LiveRoom() {
  const { selectedProjectId, overview, events, streamDeltas } = useWorkspace();
  const [open, setOpen] = useState(false);

  if (!selectedProjectId) return null;

  const deltaList = Object.values(streamDeltas).sort((a, b) => a.track.localeCompare(b.track));
  const recentEvents = [...events].reverse().slice(0, 40);
  const isRunning = overview?.is_running === true;

  return (
    <div id="chat-shell" className="chat-shell" aria-live="polite">
      {!open ? (
        <button
          type="button"
          id="chat-pill"
          className={`chat-pill${isRunning ? " is-live" : ""}`}
          onClick={() => setOpen(true)}
        >
          <span className="chat-pill-dot" aria-hidden="true" />
          <span>协作实况</span>
          <span className="chat-pill-count">{events.length}</span>
        </button>
      ) : (
        <section id="chat-window" className="chat-window" aria-label="多 Agent 实时协作实况室">
          <header className="chat-head">
            <div className="chat-head-left">
              <span className="chat-head-suit" aria-hidden="true">✦</span>
              <div>
                <strong>多 Agent 协作实况</strong>
                <span className="chat-head-sub">
                  {isRunning && overview?.active_actor
                    ? `${overview.active_actor}${overview.active_operation ? ` · ${overview.active_operation}` : ""}`
                    : "实时发言与协作记录复现"}
                </span>
              </div>
            </div>
            <div className="chat-head-tools">
              <button type="button" className="quiet-btn btn-xs" onClick={() => setOpen(false)}>
                收起
              </button>
            </div>
          </header>

          <div id="chat-roster" className="chat-roster">
            <span className="chat-model-chip">{overview?.execution_mode === "real" ? "真实 API 模式" : "离线演示模式"}</span>
            <span className="chat-model-chip">单项目 SSE</span>
            {isRunning && overview?.active_actor && (
              <span className="chat-model-chip is-live">● {overview.active_actor}</span>
            )}
          </div>

          <div id="chat-feed" className="chat-feed">
            {deltaList.length > 0 && (
              <div className="chat-step-divider">实时流式进度</div>
            )}
            {deltaList.map((d) => (
              <div key={`${d.layer}:${d.track}`} className="chat-bubble-row">
                <div className="chat-bubble-avatar">✧</div>
                <div className="chat-bubble">
                  <div className="chat-bubble-meta">
                    <strong>{d.label || d.track}</strong>
                    <span>{Math.round(d.progress)}%</span>
                  </div>
                  <div className="chat-bubble-text">
                    {(d.active_actor ? `[${d.active_actor}] ` : "") + (d.detail || "正在推进…")}
                  </div>
                </div>
              </div>
            ))}

            {recentEvents.length === 0 ? (
              <div className="agent-chat-empty">暂无协作事件日志。L1 发牌、L2 排程、L3 执行开始时，这里会实时显示 Agent 发言与状态。</div>
            ) : (
              recentEvents.map((ev) => (
                <div key={ev.event_id} className="chat-bubble-row">
                  <div className="chat-bubble-avatar">{(ev.actor || ev.layer || "✦").slice(0, 1)}</div>
                  <div className="chat-bubble">
                    <div className="chat-bubble-meta">
                      <strong>{ev.actor || ev.layer.toUpperCase()}</strong>
                      <span>{ev.layer.toUpperCase()} · {formatTimeShort(ev.created_at)}</span>
                    </div>
                    <div className="chat-bubble-text">
                      <strong>{ev.title}</strong>
                      {ev.message ? `：${ev.message}` : ""}
                    </div>
                  </div>
                </div>
              ))
            )}
          </div>
        </section>
      )}
    </div>
  );
}
