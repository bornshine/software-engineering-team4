import { memo, useEffect, useMemo, useRef, useState } from "react";
import { apiClient } from "../api/client";
import type { ArtifactEntry, TaskExecutionRecord } from "../api/types";
import { useWorkspace } from "../state/WorkspaceContext";

type HeightPreset = "small" | "medium" | "large" | "collapsed";
type GalleryTab = "svg" | "audio" | "code" | "history";

const HEIGHT_PX: Record<Exclude<HeightPreset, "collapsed">, string> = {
  small: "360px",
  medium: "500px",
  large: "640px",
};

const HEIGHT_LABELS: Record<HeightPreset, string> = {
  small: "小屏",
  medium: "适中",
  large: "大屏",
  collapsed: "收起",
};

const HEIGHT_PRESETS: HeightPreset[] = ["small", "medium", "large", "collapsed"];

interface PlayableIframeProps {
  previewUrl: string;
  previewKey: string;
  height: string;
  refreshNonce: number;
}

/**
 * Memo-stabilized sandbox iframe keyed strictly by preview_key + refreshNonce.
 * Unrelated SSE overview/event updates will NEVER reload the running game.
 */
const PlayableIframe = memo(
  function PlayableIframe({
    previewUrl,
    previewKey,
    height,
    refreshNonce,
  }: PlayableIframeProps) {
    const src =
      refreshNonce > 0
        ? `${previewUrl}${previewUrl.includes("?") ? "&" : "?"}r=${refreshNonce}`
        : previewUrl;
    return (
      <iframe
        key={`${previewKey}:${refreshNonce}`}
        title="游戏实时试玩窗"
        src={src}
        sandbox="allow-scripts allow-same-origin"
        allow="fullscreen; gamepad"
        style={{
          width: "100%",
          height,
          border: 0,
          display: "block",
          background: "#0e1013",
        }}
      />
    );
  },
  (prev, next) =>
    prev.previewUrl === next.previewUrl &&
    prev.previewKey === next.previewKey &&
    prev.height === next.height &&
    prev.refreshNonce === next.refreshNonce
);

interface PreviewDockProps {
  projectId: string;
  previewReady: boolean;
  previewUrl: string;
  previewKey: string;
  tasks: Record<string, TaskExecutionRecord>;
}

function formatArtifactSize(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

export function PreviewDock({
  projectId,
  previewReady,
  previewUrl,
  previewKey,
  tasks,
}: PreviewDockProps) {
  const { runAction, setL3State, pushToast } = useWorkspace();
  const [heightPreset, setHeightPreset] = useState<HeightPreset>("medium");
  const [refreshNonce, setRefreshNonce] = useState(0);
  const [galleryTab, setGalleryTab] = useState<GalleryTab>("svg");
  const [artifacts, setArtifacts] = useState<ArtifactEntry[]>([]);
  const [svgContents, setSvgContents] = useState<Record<string, string>>({});
  const [selectedCodePath, setSelectedCodePath] = useState("");
  const [codeContent, setCodeContent] = useState("");
  const svgRequestedRef = useRef<Set<string>>(new Set());

  // Reset strictly when project changes so previews NEVER bleed across projects
  useEffect(() => {
    setArtifacts([]);
    setSvgContents({});
    svgRequestedRef.current.clear();
    setSelectedCodePath("");
    setCodeContent("");
    setRefreshNonce(0);
  }, [projectId]);

  // Same project, new merged build / rollback: drop stale SVG & code caches
  useEffect(() => {
    setSvgContents({});
    svgRequestedRef.current.clear();
    setSelectedCodePath("");
    setCodeContent("");
  }, [projectId, previewKey]);

  useEffect(() => {
    if (!projectId) return;
    let cancelled = false;
    apiClient
      .listL3Artifacts(projectId)
      .then((res) => {
        if (cancelled) return;
        setArtifacts(res.items);
      })
      .catch(() => {
        if (!cancelled) setArtifacts([]);
      });
    return () => {
      cancelled = true;
    };
  }, [projectId, previewKey]);

  const svgItems = useMemo(
    () => artifacts.filter((item) => item.kind === "svg"),
    [artifacts]
  );
  const audioItems = useMemo(
    () => artifacts.filter((item) => item.kind === "wav"),
    [artifacts]
  );
  const codeItems = useMemo(
    () =>
      artifacts.filter(
        (item) => item.kind === "code" || item.kind === "json" || item.kind === "html"
      ),
    [artifacts]
  );
  const taskList = useMemo(
    () => Object.values(tasks).filter((task) => task.history_versions.length > 0),
    [tasks]
  );

  useEffect(() => {
    if (galleryTab !== "svg" || !projectId || svgItems.length === 0) return;
    let cancelled = false;
    const pendingKeys = new Set<string>();
    for (const item of svgItems.slice(0, 24)) {
      if (svgRequestedRef.current.has(item.rel_path)) continue;
      svgRequestedRef.current.add(item.rel_path);
      pendingKeys.add(item.rel_path);
      apiClient
        .getL3ArtifactContent(projectId, item.rel_path)
        .then((res) => {
          pendingKeys.delete(item.rel_path);
          if (!cancelled) {
            setSvgContents((prev) => ({ ...prev, [item.rel_path]: res.content }));
          }
        })
        .catch(() => {
          pendingKeys.delete(item.rel_path);
          if (!cancelled) svgRequestedRef.current.delete(item.rel_path);
        });
    }
    return () => {
      cancelled = true;
      for (const relPath of pendingKeys) {
        svgRequestedRef.current.delete(relPath);
      }
    };
  }, [galleryTab, projectId, previewKey, svgItems]);

  const openCodePreview = async (relPath: string) => {
    setSelectedCodePath(relPath);
    setCodeContent("");
    const res = await runAction(
      () => apiClient.getL3ArtifactContent(projectId, relPath),
      "读取代码产物失败"
    );
    if (res) setCodeContent(res.content);
  };

  const handleRollback = async (taskId: string, title: string, version: number) => {
    const nextL3 = await runAction(
      () => apiClient.rollbackL3Task(projectId, taskId, { version }),
      "版本回滚失败"
    );
    if (nextL3) {
      setL3State(nextL3);
      pushToast(`任务「${title}」已无损恢复至 v${version}`, "ok");
    }
  };

  const svgPreviewSrc = (item: ArtifactEntry): string => {
    const markup = svgContents[item.rel_path];
    if (markup) {
      return `data:image/svg+xml;charset=utf-8,${encodeURIComponent(markup)}`;
    }
    return item.preview_url || apiClient.getPreviewAssetUrl(projectId, item.rel_path);
  };

  const tabs: Array<{ key: GalleryTab; label: string }> = [
    { key: "svg", label: `SVG 美术（${svgItems.length}）` },
    { key: "audio", label: `音频 WAV（${audioItems.length}）` },
    { key: "code", label: `代码与配置（${codeItems.length}）` },
    { key: "history", label: `版本回滚（${taskList.length}）` },
  ];

  return (
    <div className="section-stack" style={{ gap: 14 }}>
      {/* Live Playable Window */}
      <section className="game-card exec-section" aria-label="实时游戏试玩窗">
        <div className="exec-section-head">
          <div>
            <h2>实时游戏试玩窗</h2>
            <p className="exec-note">
              仅在预览键变化或手动刷新时重载画面，后台概览与事件更新不会打断正在运行的游戏。
            </p>
          </div>
          <div className="exec-actions" style={{ marginTop: 0 }}>
            {previewReady ? (
              <span className="exec-state-pill st-MILESTONE_ACTIVE">可试玩</span>
            ) : (
              <span className="exec-state-pill">暂无可玩包</span>
            )}
            {previewKey && (
              <span className="exec-badge-mono">预览键 {previewKey.slice(0, 12)}</span>
            )}
          </div>
        </div>

        <div className="exec-actions" style={{ marginTop: 0, marginBottom: 10 }}>
          {HEIGHT_PRESETS.map((preset) => (
            <button
              key={preset}
              type="button"
              className={`quiet-btn btn-xs${heightPreset === preset ? " is-active-filter" : ""}`}
              onClick={() => setHeightPreset(preset)}
            >
              {HEIGHT_LABELS[preset]}
            </button>
          ))}
          <span style={{ opacity: 0.3 }}>|</span>
          <button
            type="button"
            className="quiet-btn btn-xs"
            disabled={!previewReady}
            onClick={() => setRefreshNonce((n) => n + 1)}
          >
            刷新试玩画面
          </button>
          <button
            type="button"
            className="quiet-btn btn-xs"
            disabled={!previewReady || !previewUrl}
            onClick={() => window.open(previewUrl, "_blank", "noopener,noreferrer")}
          >
            新窗口全屏 ↗
          </button>
        </div>

        {heightPreset !== "collapsed" ? (
          previewReady && previewUrl ? (
            <div
              style={{
                position: "relative",
                width: "100%",
                height: HEIGHT_PX[heightPreset],
                background: "#0e1013",
                border: "1px solid var(--border)",
                borderRadius: 10,
                overflow: "hidden",
              }}
            >
              <PlayableIframe
                previewUrl={previewUrl}
                previewKey={previewKey}
                height="100%"
                refreshNonce={refreshNonce}
              />
            </div>
          ) : (
            <div className="exec-empty" style={{ minHeight: 160 }}>
              <div>
                <strong>当前项目尚未产出可试玩包</strong>
                <p className="exec-note" style={{ marginTop: 6 }}>
                  L3 完成技术底座与首个切片原子合流后，此处将即时加载该项目的专属试玩入口，绝不串显其他项目。
                </p>
              </div>
            </div>
          )
        ) : (
          <p className="exec-note">试玩窗已收起，点击上方「小屏 / 适中 / 大屏」重新展开。</p>
        )}
      </section>

      {/* Artifact Gallery & Version History */}
      <section className="game-card exec-section" aria-label="实物画廊与版本历史">
        <div className="exec-section-head">
          <div>
            <h2>实物画廊与版本历史</h2>
            <p className="exec-note">
              主工作区 SVG 美术、WAV 音频与代码配置实物 · 同源 Range-206 播放与版本回滚
            </p>
          </div>
          <div className="seg-switch seg-compact" style={{ flexWrap: "wrap" }}>
            {tabs.map((tab) => (
              <button
                key={tab.key}
                type="button"
                className={`seg-btn${galleryTab === tab.key ? " active" : ""}`}
                onClick={() => setGalleryTab(tab.key)}
              >
                {tab.label}
              </button>
            ))}
          </div>
        </div>

        {galleryTab === "svg" &&
          (svgItems.length === 0 ? (
            <p className="exec-note">暂无 SVG 美术产物。</p>
          ) : (
            <div className="exec-preview-grid">
              {svgItems.map((item) => {
                const name = item.asset_id || item.rel_path.split("/").pop() || item.rel_path;
                const rawUrl = apiClient.getPreviewAssetUrl(projectId, item.rel_path);
                return (
                  <div key={item.rel_path} className="exec-preview-card kind-image">
                    <div className="exec-preview-stage is-checker">
                      <img
                        src={svgPreviewSrc(item)}
                        alt={name}
                        loading="lazy"
                      />
                    </div>
                    <div className="exec-preview-name" title={item.rel_path}>
                      ◈ {name} <small>{formatArtifactSize(item.size_bytes)}</small>
                    </div>
                    <div className="exec-preview-foot">
                      <span className="exec-note" style={{ marginTop: 0, fontSize: 10.5 }}>
                        {item.rel_path}
                      </span>
                      <a
                        className="quiet-btn btn-xs"
                        href={rawUrl}
                        target="_blank"
                        rel="noopener noreferrer"
                      >
                        原图 ↗
                      </a>
                    </div>
                  </div>
                );
              })}
            </div>
          ))}

        {galleryTab === "audio" &&
          (audioItems.length === 0 ? (
            <p className="exec-note">暂无 WAV 音频产物。</p>
          ) : (
            <div className="exec-preview-grid">
              {audioItems.map((item) => {
                const name = item.asset_id || item.rel_path.split("/").pop() || item.rel_path;
                const audioUrl = apiClient.getPreviewAssetUrl(projectId, item.rel_path);
                return (
                  <div key={item.rel_path} className="exec-preview-card kind-audio">
                    <div className="exec-preview-audio-box">
                      <div className="exec-preview-name" title={item.rel_path}>
                        ♪ {name} <small>{formatArtifactSize(item.size_bytes)}</small>
                      </div>
                      <audio controls preload="metadata" src={audioUrl} />
                    </div>
                    <div className="exec-preview-foot">
                      <span className="exec-note" style={{ marginTop: 0, fontSize: 10.5 }}>
                        {item.rel_path}
                      </span>
                      <a
                        className="quiet-btn btn-xs"
                        href={audioUrl}
                        target="_blank"
                        rel="noopener noreferrer"
                      >
                        新窗口打开 ↗
                      </a>
                    </div>
                  </div>
                );
              })}
            </div>
          ))}

        {galleryTab === "code" &&
          (codeItems.length === 0 ? (
            <p className="exec-note">暂无代码与配置产物。</p>
          ) : (
            <>
              <div className="exec-preview-grid">
                {codeItems.map((item) => {
                  const name = item.rel_path.split("/").pop() || item.rel_path;
                  const active = selectedCodePath === item.rel_path;
                  const fileUrl = apiClient.getPreviewAssetUrl(projectId, item.rel_path);
                  return (
                    <div
                      key={item.rel_path}
                      className="exec-preview-card kind-code"
                      style={active ? { borderColor: "var(--gold-border)" } : undefined}
                    >
                      <div className="exec-preview-name" title={item.rel_path}>
                        ⬡ {name} <small>{formatArtifactSize(item.size_bytes)}</small>
                      </div>
                      <div
                        className="exec-note"
                        style={{
                          marginTop: 0,
                          fontSize: 10.5,
                          wordBreak: "break-all",
                        }}
                      >
                        {item.rel_path}
                      </div>
                      <pre className="exec-preview-snippet">
                        {item.asset_id ? `asset_id: ${item.asset_id}` : item.rel_path}
                      </pre>
                      <div className="exec-preview-foot">
                        <button
                          type="button"
                          className={`quiet-btn btn-xs${active ? " is-active-filter" : ""}`}
                          onClick={() => void openCodePreview(item.rel_path)}
                        >
                          {active ? "重新读取" : "读取预览"}
                        </button>
                        <a
                          className="quiet-btn btn-xs"
                          href={fileUrl}
                          target="_blank"
                          rel="noopener noreferrer"
                        >
                          原文件 ↗
                        </a>
                      </div>
                    </div>
                  );
                })}
              </div>
              <pre className="exec-modal-code" style={{ marginTop: 10 }}>
                {selectedCodePath
                  ? codeContent || "（文件为空）"
                  : "点击任意代码/配置产物的「读取预览」查看内容"}
              </pre>
            </>
          ))}

        {galleryTab === "history" &&
          (taskList.length === 0 ? (
            <p className="exec-note">尚无已合流任务的版本备份。</p>
          ) : (
            <div className="exec-preview-grid">
              {taskList.map((task) => (
                <div key={task.task_id} className="exec-preview-card">
                  <div
                    className="exec-preview-foot"
                    style={{ marginTop: 0, alignItems: "flex-start" }}
                  >
                    <div className="exec-preview-name" title={task.title}>
                      {task.title}
                    </div>
                    <span className="exec-badge-mono">当前 v{task.current_version}</span>
                  </div>
                  <div className="exec-note" style={{ marginTop: 0, fontSize: 10.5 }}>
                    {task.task_id} · 组 {task.group_id} · 历史{" "}
                    {task.history_versions.map((ver) => `v${ver}`).join(" / ")}
                  </div>
                  <div className="exec-preview-foot" style={{ flexWrap: "wrap" }}>
                    {task.history_versions.map((ver) => (
                      <button
                        key={ver}
                        type="button"
                        className={`quiet-btn btn-xs${
                          ver === task.current_version ? " is-active-filter" : ""
                        }`}
                        disabled={ver === task.current_version}
                        onClick={() => void handleRollback(task.task_id, task.title, ver)}
                      >
                        {ver === task.current_version ? `当前 v${ver}` : `回滚 v${ver}`}
                      </button>
                    ))}
                  </div>
                </div>
              ))}
            </div>
          ))}
      </section>
    </div>
  );
}
