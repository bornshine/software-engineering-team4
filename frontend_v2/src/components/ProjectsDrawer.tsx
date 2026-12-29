import { useEffect } from "react";
import { apiClient } from "../api/client";
import type { LayerName, ProjectSummary } from "../api/types";
import { useWorkspace } from "../state/WorkspaceContext";

function l1Text(p: ProjectSummary): string {
  const map: Record<string, string> = {
    STEP0_BOUNDARY: "写灵感",
    STEP1_IDEATION: "选点子",
    STEP2_SKELETON: "评审方案",
    STEP3_FILL: "展开设计",
    STEP4_AUDIT: "质量体检",
    STEP5_REVIEW: "待定稿",
    FROZEN: "已定稿",
  };
  return `策划：${map[p.l1_stage] || (p.l1_stage ? "进行中" : "无策划档")}`;
}

function l2Text(p: ProjectSummary): string {
  if (!p.l2_status || p.l2_status === "IDLE") return "排程：未送入";
  const map: Record<string, string> = {
    AWAITING_ENGINE: "待选引擎",
    PLANNING: "拆解排程中",
    AWAITING_PLAN_APPROVAL: "待批排期",
    RUNNING: "制作中",
    PAUSED: "已暂停",
    AWAITING_SLICE_INSPECT: "待检验切片",
    AWAITING_ADJUDICATION: "待裁决",
    AWAITING_RELEASE: "待封版",
    RELEASED: "已封版",
  };
  return `排程：${map[p.l2_status] || p.l2_status}`;
}

function l3Text(p: ProjectSummary): string {
  if (!p.l3_status || p.l3_status === "IDLE") return "执行：待派发";
  const map: Record<string, string> = {
    READY: "已就绪",
    RUNNING: "执行中",
    AWAITING_MANUAL_REVIEW: "待审实物",
    AWAITING_RELEASE_GATE: "待封版",
    RELEASED: "已发布",
    BLOCKED: "已阻断",
  };
  return `执行：${map[p.l3_status] || p.l3_status}`;
}

export function ProjectsDrawer() {
  const {
    projects,
    selectedProjectId,
    projectsDrawerOpen,
    setProjectsDrawerOpen,
    selectProject,
    refreshProjects,
    setActiveLayer,
    runAction,
    pushToast,
    setCreateProjectOpen,
  } = useWorkspace();

  useEffect(() => {
    if (!projectsDrawerOpen) return;
    void refreshProjects();
    const onDocClick = (e: MouseEvent) => {
      const target = e.target as HTMLElement | null;
      if (!target) return;
      if (target.closest(".links-wrap") || target.closest("#studio-active-project")) return;
      setProjectsDrawerOpen(false);
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setProjectsDrawerOpen(false);
    };
    document.addEventListener("mousedown", onDocClick);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("mousedown", onDocClick);
      document.removeEventListener("keydown", onKey);
    };
  }, [projectsDrawerOpen, refreshProjects, setProjectsDrawerOpen]);

  if (!projectsDrawerOpen) return null;

  const openProject = (pid: string, layer: LayerName) => {
    selectProject(pid);
    setActiveLayer(layer);
    setProjectsDrawerOpen(false);
  };

  const handleDelete = async (p: ProjectSummary) => {
    if (!window.confirm(`确认删除项目「${p.project_name}」及其全部本地记录？`)) return;
    const res = await runAction(() => apiClient.deleteProject(p.project_id), "删除项目失败");
    if (res?.deleted) {
      const next = await refreshProjects();
      if (selectedProjectId === p.project_id) {
        selectProject(next[0]?.project_id || "");
      }
      pushToast(`已删除项目「${p.project_name}」`, "ok");
    }
  };

  return (
    <div id="links-popover" className="links-popover" role="dialog" aria-label="项目进度总览">
      <div className="popover-head">
        <div>
          <strong>我的项目</strong>
          <span className="popover-sub">在策划、制作排程与产出验收间同步切换</span>
        </div>
        <div className="popover-head-actions">
          <button
            type="button"
            className="studio-btn btn-xs gold-outline"
            onClick={() => {
              setProjectsDrawerOpen(false);
              setCreateProjectOpen(true);
            }}
          >
            + 新建项目
          </button>
          <button
            type="button"
            className="studio-btn btn-xs"
            onClick={() => void refreshProjects()}
          >
            刷新
          </button>
        </div>
      </div>

      <div id="links-list" className="links-list">
        {projects.length === 0 ? (
          <div style={{ color: "var(--text-muted)", padding: "14px 0", textAlign: "center" }}>
            还没有项目，点击「+ 新建项目」或到策划构思页写下灵感即可开始。
          </div>
        ) : (
          projects.map((p) => {
            const isActive = p.project_id === selectedProjectId;
            const l2Ready = p.l2_status && p.l2_status !== "IDLE";
            const l3Ready = p.l3_status && p.l3_status !== "IDLE";
            const syncStatus = p.l2_status === "IDLE" && p.l1_stage === "FROZEN" ? "READY_TO_PUSH" : l2Ready ? "ALIGNED" : "L1_IN_PROGRESS";
            const syncLabel =
              syncStatus === "READY_TO_PUSH"
                ? "可送入制作"
                : syncStatus === "ALIGNED"
                ? "制作同步中"
                : "策划中";
            return (
              <div key={p.project_id} className={`link-row${isActive ? " is-active" : ""}`}>
                <div
                  className="link-row-top link-row-switch"
                  role="button"
                  tabIndex={0}
                  title="点击切换到此项目（保持当前页面）"
                  onClick={() => {
                    selectProject(p.project_id);
                    setProjectsDrawerOpen(false);
                  }}
                  onKeyDown={(e) => {
                    if (e.key === "Enter" || e.key === " ") {
                      e.preventDefault();
                      selectProject(p.project_id);
                      setProjectsDrawerOpen(false);
                    }
                  }}
                >
                  <div>
                    <span className="link-title">
                      {isActive ? "● " : ""}
                      {p.project_name || p.project_id}
                    </span>
                  </div>
                  <div style={{ display: "flex", alignItems: "center", gap: 6 }}>
                    {p.pending_attention_count > 0 && (
                      <span className="chip gold">待处理 {p.pending_attention_count}</span>
                    )}
                    <span className={`sync-tag ${syncStatus}`}>{syncLabel}</span>
                  </div>
                </div>
                <div className="link-row-layers">
                  <span>{l1Text(p)}</span>
                  <span>·</span>
                  <span>{l2Text(p)}</span>
                  <span>·</span>
                  <span>{l3Text(p)}</span>
                  <span className="link-unified-prog">{Math.round(p.progress_percent)}%</span>
                </div>
                <div className="link-actions">
                  <button
                    type="button"
                    className="studio-btn btn-xs"
                    onClick={() => openProject(p.project_id, "l1")}
                  >
                    策划构思
                  </button>
                  <button
                    type="button"
                    className="studio-btn btn-xs"
                    disabled={!l2Ready && p.l1_stage !== "FROZEN"}
                    onClick={() => openProject(p.project_id, "l2")}
                  >
                    制作排程
                  </button>
                  <button
                    type="button"
                    className="studio-btn btn-xs"
                    disabled={!l3Ready && !l2Ready}
                    onClick={() => openProject(p.project_id, "l3")}
                  >
                    执行产出
                  </button>
                  <button
                    type="button"
                    className="studio-btn btn-xs danger-outline"
                    style={{ marginLeft: "auto" }}
                    onClick={() => void handleDelete(p)}
                  >
                    删除
                  </button>
                </div>
              </div>
            );
          })
        )}
      </div>

      <div className="popover-head" style={{ marginTop: 12 }}>
        <div>
          <strong>实时协作通道</strong>
          <span className="popover-sub">单后端 /api/v1 契约 · 单项目唯一 SSE 实时流</span>
        </div>
      </div>
      <div id="execution-link" className="links-list">
        <div style={{ color: "var(--text-muted)", fontSize: 12, padding: "4px 2px" }}>
          所有层共享同一份项目状态与协作事件；切换项目后当前视图自动同步，不会产生陈旧副本。
        </div>
      </div>
    </div>
  );
}
