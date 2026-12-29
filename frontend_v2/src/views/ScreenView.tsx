import { useEffect, useState } from "react";
import { apiClient } from "../api/client";
import type { EventRecord, ScreenSnapshotResponse, TaskGraphNode } from "../api/types";
import { useWorkspace } from "../state/WorkspaceContext";
import {
  HIGHLIGHT_KIND_LABELS,
  L3_STATUS_LABELS,
  NODE_KIND_LABELS,
  NODE_STATUS_LABELS,
  formatTimeShort,
} from "../utils/labels";

interface ScreenViewProps {
  onNavigate: (path: string) => void;
}

export function ScreenView({ onNavigate }: ScreenViewProps) {
  const { projects, selectedProjectId, selectProject, overview, events } = useWorkspace();
  const [snapshot, setSnapshot] = useState<ScreenSnapshotResponse | null>(null);
  const [error, setError] = useState("");

  useEffect(() => {
    if (!selectedProjectId) {
      setSnapshot(null);
      setError("");
      return;
    }
    let cancelled = false;
    const load = async () => {
      try {
        const res = await apiClient.getProjectScreen(selectedProjectId);
        if (cancelled) return;
        setSnapshot(res);
        setError("");
      } catch (err) {
        if (cancelled) return;
        setError(err instanceof Error ? err.message : "实时大屏数据同步失败");
      }
    };
    void load();
    const timer = window.setInterval(() => {
      void load();
    }, 3000);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [
    selectedProjectId,
    overview?.updated_at,
    overview?.l2_revision,
    overview?.l3_revision,
    events.length,
  ]);

  const activeSnapshot =
    snapshot && snapshot.overview.project_id === selectedProjectId ? snapshot : null;
  const liveOverview = overview ?? activeSnapshot?.overview ?? null;
  const nodes = activeSnapshot?.dag_nodes ?? [];
  const edges = activeSnapshot?.dag_edges ?? [];
  const anchors = activeSnapshot?.highlight_anchors ?? [];
  const attentionItems = liveOverview?.attention_items ?? [];
  const runningNodes = nodes.filter((node) => node.status === "running");
  const mergedNodes = nodes.filter((node) => node.status === "merged");

  const waveMap = new Map<number, TaskGraphNode[]>();
  for (const node of nodes) {
    const bucket = waveMap.get(node.wave_index);
    if (bucket) bucket.push(node);
    else waveMap.set(node.wave_index, [node]);
  }
  const waveGroups = Array.from(waveMap.entries()).sort((a, b) => a[0] - b[0]);

  const eventMap = new Map<number, EventRecord>();
  for (const ev of events) eventMap.set(ev.event_id, ev);
  for (const ev of activeSnapshot?.recent_events ?? []) {
    if (!eventMap.has(ev.event_id)) eventMap.set(ev.event_id, ev);
  }
  const recentEvents = Array.from(eventMap.values())
    .sort((a, b) => b.event_id - a.event_id)
    .slice(0, 24);

  const mergedGroupCount = activeSnapshot?.merged_group_count ?? 0;
  const totalGroupCount = activeSnapshot?.total_group_count ?? 0;
  const groupPct =
    totalGroupCount > 0
      ? Math.min(100, Math.round((mergedGroupCount / totalGroupCount) * 100))
      : 0;
  const artifactCount = activeSnapshot?.artifact_count ?? 0;

  const versionText = liveOverview
    ? `${liveOverview.project_name} · ${
        liveOverview.execution_mode === "real" ? "实机 AI" : "Mock 仿真"
      } · ${
        L3_STATUS_LABELS[liveOverview.l3_status as keyof typeof L3_STATUS_LABELS] ??
        liveOverview.l3_status
      } · 计划 r${liveOverview.l2_revision} · 执行 r${liveOverview.l3_revision} · 更新 ${formatTimeShort(
        liveOverview.updated_at
      )}`
    : selectedProjectId
      ? "正在连接执行层…"
      : "当前没有已加载的项目。";

  const statusMessage =
    error || (!selectedProjectId && projects.length === 0 ? "当前没有已加载的项目。" : "");

  const projectOptions = projects.some((p) => p.project_id === selectedProjectId)
    ? projects
    : selectedProjectId
      ? [
          {
            project_id: selectedProjectId,
            project_name: liveOverview?.project_name || selectedProjectId,
          },
          ...projects,
        ]
      : projects;

  return (
    <div
      className="legacy-screen screen-route"
      style={{ height: "100vh", overflowY: "auto", boxSizing: "border-box" }}
    >
      <main>
        <header className="screen-header">
          <div className="screen-brand">
            <span className="screen-suit" aria-hidden="true">
              ✦
            </span>
            <div>
              <h1>执行层实时大屏</h1>
              <div className="sub" id="screen-version">
                {versionText}
              </div>
            </div>
          </div>
          <div className="screen-controls" style={{ flexWrap: "wrap" }}>
            <span className="live-pill">
              <span className="live-dot" aria-hidden="true" />
              每 3 秒自动同步
            </span>
            <label className="project-picker">
              项目
              <select
                id="screen-project"
                value={selectedProjectId}
                onChange={(e) => selectProject(e.target.value)}
              >
                {projectOptions.length === 0 && <option value="">（暂无项目）</option>}
                {projectOptions.map((p) => (
                  <option
                    key={p.project_id}
                    value={p.project_id}
                    title={`项目标识：${p.project_id}`}
                  >
                    {p.project_name || p.project_id}
                  </option>
                ))}
              </select>
            </label>
            <a
              href="/"
              onClick={(e) => {
                e.preventDefault();
                onNavigate("/");
              }}
              style={{
                display: "inline-flex",
                alignItems: "center",
                padding: "7px 14px",
                borderRadius: 9,
                border: "1px solid var(--border-strong)",
                background: "var(--surface-well)",
                color: "var(--text-dim)",
                fontSize: 12.5,
                fontFamily: "var(--font-mono)",
                textDecoration: "none",
                whiteSpace: "nowrap",
              }}
            >
              ← 返回工作台
            </a>
          </div>
        </header>

        <p id="screen-status" className="sub" role="alert">
          {statusMessage}
        </p>

        <div className="stats" id="stats">
          <div className="stat">
            <b>{Math.round(liveOverview?.progress_percent ?? 0)}%</b>
            <span>实时总进度</span>
          </div>
          <div className="stat">
            <b>
              {mergedGroupCount} / {totalGroupCount}
            </b>
            <span>已合流组 / 计划组</span>
          </div>
          <div className="stat">
            <b>{nodes.length}</b>
            <span>DAG 任务节点数</span>
          </div>
          <div className="stat">
            <b>{artifactCount}</b>
            <span>工作区实物件数</span>
          </div>
          <div className="stat">
            <b>{attentionItems.length}</b>
            <span>待处理事项数</span>
          </div>
        </div>

        <section id="screen-integration" className="screen-card">
          <h2>
            <span>总工程进度</span>
            <small>
              {activeSnapshot
                ? `${mergedGroupCount} / ${totalGroupCount} 组已合流 · ${groupPct}%`
                : "等待快照同步"}
            </small>
          </h2>
          {activeSnapshot ? (
            <>
              <div className={`bar${groupPct === 100 && totalGroupCount > 0 ? " is-ok" : ""}`}>
                <i style={{ width: `${groupPct}%` }} />
              </div>
              <div className="chips">
                <span className="chip done">已合流 {mergedGroupCount}</span>
                <span className="chip exec">制作中 {runningNodes.length}</span>
                <span className="chip">总节点 {nodes.length}</span>
                <span className="chip">实物 {artifactCount} 件</span>
                <span className="chip">亮点锚点 {anchors.length}</span>
              </div>
              {waveGroups.length > 0 && (
                <div className="sub" style={{ marginTop: 10 }}>
                  执行波次：
                  {waveGroups
                    .map(([wave, items]) => `Wave ${wave}（${items.length} 节点）`)
                    .join(" · ")}
                </div>
              )}
            </>
          ) : (
            <div className="empty">总工程状态尚未同步</div>
          )}
        </section>

        <div className="cols">
          <section className="screen-card">
            <h2>
              正在制作 <small>{runningNodes.length} 项</small>
            </h2>
            <div id="working">
              {runningNodes.length === 0 ? (
                <div className="empty">暂无正在制作的任务</div>
              ) : (
                runningNodes.map((node) => (
                  <div key={node.node_id} className="row">
                    <div>
                      <span>{node.title}</span>
                      <span className="row-meta">
                        {node.node_id} · {NODE_KIND_LABELS[node.kind]} · Wave {node.wave_index}
                      </span>
                    </div>
                    <span className="tag">制作中</span>
                  </div>
                ))
              )}
            </div>
          </section>

          <section className="screen-card">
            <h2>
              待人工审批 <small>{attentionItems.length} 项</small>
            </h2>
            <div id="pending">
              {attentionItems.length === 0 ? (
                <div className="empty">暂无待批，当前无需人工介入</div>
              ) : (
                attentionItems.map((item) => (
                  <div key={item.item_id} className="row">
                    <div>
                      <span>{item.title}</span>
                      <span className="row-meta">
                        {item.kind} · {item.summary}
                      </span>
                    </div>
                    <span className="tag hot">{item.blocking ? "阻塞必批" : "待处理"}</span>
                  </div>
                ))
              )}
            </div>
          </section>

          <section className="screen-card">
            <h2>
              自动校验通道 <small>{mergedNodes.length} 节点已合流</small>
            </h2>
            <div id="auto">
              {mergedNodes.length === 0 && anchors.length === 0 ? (
                <div className="empty">暂无已合流节点或亮点锚点</div>
              ) : (
                <>
                  {mergedNodes.map((node) => (
                    <div key={node.node_id} className="row">
                      <div>
                        <span>{node.title}</span>
                        <span className="row-meta">
                          {node.node_id} · {NODE_KIND_LABELS[node.kind]} · Wave {node.wave_index}
                        </span>
                      </div>
                      <span className="tag ok">已合流</span>
                    </div>
                  ))}
                  {anchors.map((anchor) => (
                    <div key={anchor.anchor_id} className="row">
                      <div>
                        <span>★ {anchor.title}</span>
                        <span className="row-meta">
                          {HIGHLIGHT_KIND_LABELS[anchor.kind]} ·{" "}
                          {anchor.player_check_hint || anchor.description}
                        </span>
                      </div>
                      <span className="tag">亮点锚点</span>
                    </div>
                  ))}
                </>
              )}
            </div>
          </section>
        </div>

        <div className="groups" id="screen-groups">
          {waveGroups.length === 0 ? (
            <section className="screen-card">
              <h2>
                <span>执行波次任务组</span>
                <small>0 组</small>
              </h2>
              <div className="empty">尚无执行任务组节点</div>
            </section>
          ) : (
            waveGroups.map(([wave, waveNodes]) => {
              const done = waveNodes.filter((n) => n.status === "merged").length;
              const pct =
                waveNodes.length > 0 ? Math.round((done / waveNodes.length) * 100) : 0;
              const nodeIds = new Set(waveNodes.map((n) => n.node_id));
              const deps = Array.from(
                new Set(
                  edges.filter((edge) => nodeIds.has(edge.target)).map((edge) => edge.source)
                )
              );
              return (
                <section key={wave} className="screen-card">
                  <h2>
                    <span>第 {wave} 波执行组</span>
                    <small>
                      节点 {done}/{waveNodes.length} 已合流
                    </small>
                  </h2>
                  <div className="sub">
                    Wave {wave} · 已合流 {done}/{waveNodes.length}（{pct}%）
                    {deps.length > 0 ? ` · 前置 ${deps.join("、")}` : ""}
                  </div>
                  <div className={`bar${pct === 100 ? " is-ok" : ""}`}>
                    <i style={{ width: `${pct}%` }} />
                  </div>
                  <div className="chips">
                    {waveNodes.map((node) => {
                      const chipCls =
                        node.status === "running"
                          ? "exec"
                          : node.status === "merged"
                            ? "done"
                            : ["blocked", "dirty", "awaiting_inspect"].includes(node.status)
                              ? "pend"
                              : "";
                      return (
                        <span
                          key={node.node_id}
                          className={`chip ${chipCls}`.trim()}
                          title={`${NODE_KIND_LABELS[node.kind]} · ${node.node_id}`}
                        >
                          {node.title} · {NODE_STATUS_LABELS[node.status]}
                        </span>
                      );
                    })}
                  </div>
                </section>
              );
            })
          )}
        </div>

        <section className="screen-card">
          <h2>
            <span>最近动态</span>
            <small>{recentEvents.length} 条</small>
          </h2>
          <div id="events">
            {recentEvents.length === 0 ? (
              <div className="empty">暂无动态</div>
            ) : (
              recentEvents.map((ev) => (
                <div key={ev.event_id} className="ev">
                  <div>
                    <span className="ev-seq">#{ev.event_id}</span>
                    <span>{ev.title}</span>
                    {ev.message && (
                      <span className="row-meta" style={{ display: "inline", marginLeft: 6 }}>
                        {ev.message.length > 72 ? `${ev.message.slice(0, 72)}…` : ev.message}
                      </span>
                    )}
                  </div>
                  <span className="ev-group">
                    {ev.actor || ev.layer.toUpperCase()} · {formatTimeShort(ev.created_at)}
                  </span>
                </div>
              ))
            )}
          </div>
        </section>
      </main>
    </div>
  );
}
