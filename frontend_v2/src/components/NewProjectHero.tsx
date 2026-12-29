import { useState } from "react";
import { apiClient } from "../api/client";
import type { ExecutionMode } from "../api/types";
import { useWorkspace } from "../state/WorkspaceContext";

const BUDGET_PRESETS: { minutes: number; label: string; sub: string }[] = [
  { minutes: 30, label: "30m", sub: "极速原型" },
  { minutes: 45, label: "45m", sub: "默认预算" },
  { minutes: 90, label: "90m", sub: "完整小游戏" },
  { minutes: 180, label: "3h", sub: "精雕细琢" },
];

/**
 * 老版 Step 0「你的游戏想法」首屏：没有项目时直接在工作台内创建，
 * 视觉完全复用 deliberation_frontend 的 `.step0-wrap / .hero-textarea / .game-card`。
 */
export function NewProjectHero() {
  const { refreshProjects, selectProject, setActiveLayer, runAction, pushToast } = useWorkspace();
  const [idea, setIdea] = useState("");
  const [name, setName] = useState("");
  const [budget, setBudget] = useState(45);
  const [executionMode, setExecutionMode] = useState<ExecutionMode>("real");
  const [artStyle, setArtStyle] = useState("");
  const [duration, setDuration] = useState("3-5 分钟");
  const [optOpen, setOptOpen] = useState(false);
  const [submitting, setSubmitting] = useState(false);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!idea.trim()) {
      pushToast("先随便写几句游戏想法吧", "err");
      return;
    }
    setSubmitting(true);
    const created = await runAction(
      () =>
        apiClient.createProject({
          project_name: name.trim() || idea.trim().slice(0, 18),
          idea_text: idea.trim(),
          execution_mode: executionMode,
          time_budget_minutes: budget,
          art_style_lock: artStyle.trim(),
          session_duration: duration.trim(),
        }),
      "创建项目失败"
    );
    setSubmitting(false);
    if (created) {
      await refreshProjects();
      selectProject(created.project_id);
      setActiveLayer("l1");
      pushToast(`已创建项目「${created.project_name}」，进入 L1 Step 0 灵感定界`, "ok");
    }
  };

  return (
    <div className="app-shell">
      <header className="topbar">
        <div className="top-left">
          <span className="meta-sub">新建项目 · 从一句想法开始</span>
        </div>
        <nav className="step-nav" aria-label="设计步骤">
          {["写灵感", "选点子", "评审方案", "展开设计", "质量体检", "确认定稿"].map((label, idx) => (
            <button
              key={label}
              type="button"
              className={`step-item${idx === 0 ? " active" : ""}`}
              disabled={idx > 0}
            >
              <span className="dot" />
              {label}
            </button>
          ))}
        </nav>
        <div className="top-right" />
      </header>

      <main id="stage" className="stage">
        <section className="step0-wrap">
          <div className="stage-bar">
            <div className="stage-bar-left">
              <h2>你的游戏想法</h2>
              <span className="stage-tag">Step 0 · 灵感定界与硬条件锁</span>
            </div>
          </div>

          <form className="game-card gold-card contract-card" onSubmit={handleSubmit}>
            <textarea
              id="s0-nl"
              className="hero-textarea"
              placeholder="例如：雨夜复古当铺，客人来典当记忆换情报，我每收下一段回忆都会忘掉一件自己的往事……"
              value={idea}
              onChange={(e) => setIdea(e.target.value)}
            />

            <div className="dev-time-bar" role="group" aria-label="项目总时间预算">
              <span className="dev-time-label">⏱ 总时间预算</span>
              <div className="dev-time-chips">
                {BUDGET_PRESETS.map((b) => (
                  <button
                    key={b.minutes}
                    type="button"
                    className={`dev-time-chip${budget === b.minutes ? " active" : ""}`}
                    onClick={() => setBudget(b.minutes)}
                  >
                    {b.label}
                    <span className="dtc-sub">{b.sub}</span>
                  </button>
                ))}
              </div>
            </div>

            <div className={`opt-panel${optOpen ? "" : " hidden"}`} id="s0-opt-panel">
              <div className="field-grid cols-3">
                <div className="field">
                  <label>项目名称</label>
                  <input
                    className="input"
                    placeholder="留空自动从想法中起名"
                    value={name}
                    onChange={(e) => setName(e.target.value)}
                  />
                </div>
                <div className="field">
                  <label>运行模式</label>
                  <select
                    className="select-box"
                    value={executionMode}
                    onChange={(e) => setExecutionMode(e.target.value as ExecutionMode)}
                  >
                    <option value="real">真实 API 模式（严禁假模板）</option>
                    <option value="mock">离线演示模式（仅流程演练）</option>
                  </select>
                </div>
                <div className="field">
                  <label>目标单局时长</label>
                  <input
                    className="input"
                    value={duration}
                    onChange={(e) => setDuration(e.target.value)}
                  />
                </div>
                <div className="field full">
                  <label>
                    画风锁 <span className="field-note">（可留空，进入策划后再定）</span>
                  </label>
                  <input
                    className="input"
                    placeholder="例如：手绘纸雕 / 雨夜霓虹 / 极简几何"
                    value={artStyle}
                    onChange={(e) => setArtStyle(e.target.value)}
                  />
                </div>
              </div>
            </div>

            <div className="form-footer">
              <button
                type="button"
                className="opt-toggle"
                onClick={() => setOptOpen((v) => !v)}
              >
                <span>{optOpen ? "▾" : "▸"}</span> 更多设置
              </button>
              <button type="submit" className="primary-btn" disabled={submitting}>
                {submitting ? "创建中…" : "生成创意牌 →"}
              </button>
            </div>
          </form>
        </section>
      </main>
    </div>
  );
}
