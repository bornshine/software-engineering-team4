import { Fragment, useState } from "react";
import { apiClient } from "../api/client";
import type { ExecutionMode, IdeationMode, PillarName } from "../api/types";
import { useWorkspace } from "../state/WorkspaceContext";
import { PILLAR_LABELS } from "../utils/labels";

const BUDGET_PRESETS: { minutes: number; label: string; sub: string }[] = [
  { minutes: 30, label: "30m", sub: "极速原型" },
  { minutes: 45, label: "45m", sub: "默认预算" },
  { minutes: 90, label: "90m", sub: "完整小游戏" },
  { minutes: 180, label: "3h", sub: "精雕细琢" },
];

const ALL_PILLARS: PillarName[] = ["gameplay", "narrative", "art", "audio"];
const PILLAR_SUIT: Record<PillarName, string> = {
  gameplay: "◆",
  narrative: "✦",
  art: "◈",
  audio: "♪",
};

function parseList(value: string): string[] {
  return value
    .split(/[,，、\n；;]+/)
    .map((s) => s.trim())
    .filter(Boolean);
}

/**
 * 老版 Step 0「你的游戏想法」首屏：1:1 复刻 deliberation_frontend 的极简单步入口。
 * 点击「生成创意牌 →」后一次性完成建项、定界与首柱发牌，直接进入 Step 1 选牌牌桌，
 * 不在 Step 0 过早展示白板设计图/HUD 线框图。
 */
export function NewProjectHero() {
  const {
    refreshProjects,
    selectProject,
    setL1State,
    setActiveLayer,
    refreshOverview,
    runAction,
    pushToast,
  } = useWorkspace();

  const [idea, setIdea] = useState("");
  const [name, setName] = useState("");
  const [budget, setBudget] = useState(45);
  const [executionMode, setExecutionMode] = useState<ExecutionMode>("real");
  const [ideationMode, setIdeationMode] = useState<IdeationMode>("diverge");
  const [artStyle, setArtStyle] = useState("");
  const [duration, setDuration] = useState("3-5 分钟");
  const [references, setReferences] = useState("");
  const [taboos, setTaboos] = useState("");
  const [pickedPillars, setPickedPillars] = useState<PillarName[]>([
    "gameplay",
    "narrative",
  ]);
  const [optOpen, setOptOpen] = useState(false);
  const [submitting, setSubmitting] = useState(false);

  const unselectedPillars = ALL_PILLARS.filter((p) => !pickedPillars.includes(p));
  const focusPillars: PillarName[] =
    pickedPillars.length > 0 ? pickedPillars : ["gameplay", "narrative"];

  const handleFillDemo = () => {
    setIdea(
      "想做一款雨夜复古当铺 2D 独立游戏《雨夜记忆当铺》，顾客拿珍贵回忆来典当换情报，但我每收下一段回忆就必须忘掉一件关于自己的真相。"
    );
    if (!name.trim()) setName("雨夜记忆当铺");
  };

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!idea.trim()) {
      pushToast("先随便写几句游戏想法吧", "err");
      return;
    }
    setSubmitting(true);
    try {
      const refList = parseList(references);
      const tabooList = parseList(taboos);
      const created = await runAction(
        () =>
          apiClient.createProject({
            project_name: name.trim() || idea.trim().slice(0, 18),
            idea_text: idea.trim(),
            execution_mode: executionMode,
            time_budget_minutes: budget,
            art_style_lock: artStyle.trim(),
            session_duration: duration.trim() || "3-5 分钟",
            reference_works: refList,
            taboos: tabooList,
          }),
        "创建项目失败"
      );
      if (!created) return;

      // 一步打通：先完成定界与首柱发牌，再切换激活项目，避免初始加载 GET 竞态覆盖已发好的卡牌
      const afterBoundary = await runAction(
        () =>
          apiClient.submitL1Boundary(created.project_id, {
            mode: ideationMode,
            reference_works: refList,
            session_duration: duration.trim() || "3-5 分钟",
            art_style_lock: artStyle.trim(),
            taboos: tabooList,
            pillar_order: focusPillars,
            time_budget_minutes: budget,
          }),
        "锁定边界失败"
      );
      if (!afterBoundary) {
        await refreshProjects();
        selectProject(created.project_id);
        setActiveLayer("l1");
        return;
      }

      const firstPillar = focusPillars[0];
      const dealt = await runAction(
        () => apiClient.dealL1Cards(created.project_id, { pillar: firstPillar }),
        "生成首柱创意牌失败"
      );
      await refreshProjects();
      selectProject(created.project_id);
      setActiveLayer("l1");
      setL1State(dealt ?? afterBoundary);
      await refreshOverview(created.project_id);
      if (dealt) {
        pushToast(
          `已创建「${created.project_name}」并为「${PILLAR_LABELS[firstPillar]}」发出第一批创意牌`,
          "ok"
        );
      }
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div className="app-shell">
      <header className="topbar">
        <div className="top-left">
          <span className="meta-sub">新建项目 · 从一句想法开始</span>
        </div>
        <nav className="step-nav" aria-label="设计步骤">
          {["写灵感", "选点子", "评审方案", "展开设计", "质量体检", "确认定稿"].map(
            (label, idx) => (
              <button
                key={label}
                type="button"
                className={`step-item${idx === 0 ? " active" : ""}`}
                disabled={idx > 0}
              >
                <span className="dot" />
                {label}
              </button>
            )
          )}
        </nav>
        <div className="top-right" />
      </header>

      <main id="stage" className="stage">
        <section className="step0-wrap">
          <div className="stage-bar">
            <div className="stage-bar-left">
              <h2>你的游戏想法</h2>
            </div>
            <div className="stage-bar-tools">
              <button
                type="button"
                className="quiet-btn"
                id="s0-fill-demo"
                onClick={handleFillDemo}
              >
                填入示例
              </button>
            </div>
          </div>

          <form
            className="game-card gold-card contract-card"
            onSubmit={handleSubmit}
          >
            <textarea
              id="s0-nl"
              className="hero-textarea"
              placeholder="例如：雨夜复古当铺，客人来典当记忆换情报，我每收下一段回忆都会忘掉一件自己的往事……"
              value={idea}
              onChange={(e) => setIdea(e.target.value)}
            />

            <div
              className="dev-time-bar"
              role="group"
              aria-label="项目总时间预算"
            >
              <span className="dev-time-label">⏱ 项目规定时间</span>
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

            <div
              className={`opt-panel${optOpen ? "" : " hidden"}`}
              id="s0-opt-panel"
            >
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
                  <label>创意方式</label>
                  <select
                    className="select-box"
                    value={ideationMode}
                    onChange={(e) =>
                      setIdeationMode(e.target.value as IdeationMode)
                    }
                  >
                    <option value="diverge">头脑风暴（每批 6 张 · 多 Flash 并发 + 预加载）</option>
                    <option value="refine">紧扣原设（每批 3 张 · 按原设细化）</option>
                  </select>
                </div>
                <div className="field">
                  <label>运行模式</label>
                  <select
                    className="select-box"
                    value={executionMode}
                    onChange={(e) =>
                      setExecutionMode(e.target.value as ExecutionMode)
                    }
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
                <div className="field">
                  <label>
                    画风锁 <span className="field-note">（可选）</span>
                  </label>
                  <input
                    className="input"
                    placeholder="例如：手绘纸雕 / 雨夜霓虹"
                    value={artStyle}
                    onChange={(e) => setArtStyle(e.target.value)}
                  />
                </div>
                <div className="field">
                  <label>
                    参考作品 <span className="field-note">（可选）</span>
                  </label>
                  <input
                    className="input"
                    placeholder="如：请出示证件、杀戮尖塔"
                    value={references}
                    onChange={(e) => setReferences(e.target.value)}
                  />
                </div>
                <div className="field full">
                  <label>
                    排雷禁忌 / 避坑要求
                    <span className="field-note">（逗号或换行分隔）</span>
                  </label>
                  <input
                    className="input"
                    placeholder="例如：不要数值养成、不要长对话树、不要平台跳跃"
                    value={taboos}
                    onChange={(e) => setTaboos(e.target.value)}
                  />
                </div>
                <div className="field full">
                  <label>
                    优先方向
                    <span className="field-note">
                      （默认选 1~2 个重点逐维定调，其余维度自动承接直出，也可在牌桌「+ 顺延加选」）
                    </span>
                  </label>
                  <div className="pillar-picker">
                    {pickedPillars.map((p, idx) => (
                      <Fragment key={p}>
                        {idx > 0 && <span className="pillar-sep">&gt;</span>}
                        <button
                          type="button"
                          className="pillar-chip picked"
                          disabled={pickedPillars.length <= 1}
                          onClick={() =>
                            setPickedPillars(
                              pickedPillars.filter((x) => x !== p)
                            )
                          }
                        >
                          {idx + 1}. {PILLAR_SUIT[p]} {PILLAR_LABELS[p]}
                        </button>
                      </Fragment>
                    ))}
                    {unselectedPillars.length > 0 && (
                      <span className="pillar-sep">|</span>
                    )}
                    {unselectedPillars.map((p) => (
                      <button
                        key={p}
                        type="button"
                        className="pillar-chip"
                        onClick={() => setPickedPillars([...pickedPillars, p])}
                      >
                        {PILLAR_SUIT[p]} {PILLAR_LABELS[p]}
                      </button>
                    ))}
                  </div>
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
              <button
                type="submit"
                className="primary-btn"
                disabled={submitting}
              >
                {submitting ? "AI 团队头脑风暴中…" : "生成创意牌 →"}
              </button>
            </div>
          </form>
        </section>
      </main>
    </div>
  );
}
