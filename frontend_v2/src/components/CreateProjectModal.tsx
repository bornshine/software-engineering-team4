import { Fragment, useState } from "react";
import { apiClient } from "../api/client";
import type { ExecutionMode, IdeationMode, PillarName } from "../api/types";
import { useWorkspace } from "../state/WorkspaceContext";
import { PILLAR_LABELS } from "../utils/labels";

const ALL_PILLARS: PillarName[] = ["gameplay", "narrative", "art", "audio"];
const PILLAR_SUIT: Record<PillarName, string> = {
  gameplay: "◆",
  narrative: "✦",
  art: "◈",
  audio: "♪",
};

const EMPTY_FORM = {
  projectName: "",
  ideaText: "",
  executionMode: "real" as ExecutionMode,
  ideationMode: "diverge" as IdeationMode,
  timeBudget: 45,
  artStyleLock: "",
  sessionDuration: "3-5 分钟",
  references: "",
  taboos: "",
  pickedPillars: ["gameplay", "narrative"] as PillarName[],
};

export function CreateProjectModal() {
  const {
    createProjectOpen,
    setCreateProjectOpen,
    refreshProjects,
    selectProject,
    setL1State,
    refreshOverview,
    setActiveLayer,
    runAction,
    pushToast,
  } = useWorkspace();
  const [form, setForm] = useState(EMPTY_FORM);
  const [submitting, setSubmitting] = useState(false);

  if (!createProjectOpen) return null;

  const close = () => {
    if (submitting) return;
    setCreateProjectOpen(false);
  };

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!form.projectName.trim() || !form.ideaText.trim()) {
      pushToast("请填写中文项目名称与核心游戏想法", "err");
      return;
    }
    const refList = form.references
      .split(/[,，、\n]/)
      .map((s) => s.trim())
      .filter(Boolean);
    const tabooList = form.taboos
      .split(/[,，、\n]/)
      .map((s) => s.trim())
      .filter(Boolean);
    const budgetMinutes = Number(form.timeBudget) || 45;
    setSubmitting(true);
    try {
      const created = await runAction(
        () =>
          apiClient.createProject({
            project_name: form.projectName.trim(),
            idea_text: form.ideaText.trim(),
            execution_mode: form.executionMode,
            time_budget_minutes: budgetMinutes,
            art_style_lock: form.artStyleLock.trim(),
            session_duration: form.sessionDuration.trim(),
            reference_works: refList,
            taboos: tabooList,
          }),
        "创建项目失败"
      );
      if (!created) return;

      // 同步老版单步体验：先完成定界与首柱发牌再切换选中项目，避免初始加载 GET 竞态覆盖已发好的卡牌
      const focusPillars: PillarName[] =
        form.pickedPillars.length > 0 ? form.pickedPillars : ["gameplay", "narrative"];
      const afterBoundary = await runAction(
        () =>
          apiClient.submitL1Boundary(created.project_id, {
            mode: form.ideationMode,
            reference_works: refList,
            session_duration: form.sessionDuration.trim() || "3-5 分钟",
            art_style_lock: form.artStyleLock.trim(),
            taboos: tabooList,
            pillar_order: focusPillars,
            time_budget_minutes: budgetMinutes,
          }),
        "锁定边界失败"
      );
      const firstPillar = focusPillars[0];
      const dealt = afterBoundary
        ? await runAction(
            () => apiClient.dealL1Cards(created.project_id, { pillar: firstPillar }),
            "首柱发牌失败"
          )
        : null;

      await refreshProjects();
      selectProject(created.project_id);
      setActiveLayer("l1");
      if (dealt ?? afterBoundary) {
        setL1State(dealt ?? afterBoundary);
      }
      setForm(EMPTY_FORM);
      setCreateProjectOpen(false);
      await refreshOverview(created.project_id);
      if (dealt) {
        pushToast(
          `已创建「${created.project_name}」并为「${PILLAR_LABELS[firstPillar]}」生成第一批创意牌`,
          "ok"
        );
      }
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div className="studio-attn-backdrop" role="presentation" onClick={close}>
      <div
        className="studio-attn-card"
        role="dialog"
        aria-modal="true"
        aria-label="新建游戏项目"
        onClick={(e) => e.stopPropagation()}
        style={{ width: "min(680px, 95vw)" }}
      >
        <div className="studio-attn-head">
          <div className="studio-attn-title">✦ 新建游戏项目</div>
          <button type="button" className="studio-btn btn-xs" onClick={close}>
            关闭
          </button>
        </div>
        <form onSubmit={handleSubmit} style={{ display: "flex", flexDirection: "column", minHeight: 0 }}>
          <div className="studio-attn-body">
            <div className="studio-form-grid two">
              <label className="studio-form-field">
                <span>中文项目名称 *</span>
                <input
                  className="sp-input"
                  autoFocus
                  placeholder="例如：雨夜记忆当铺"
                  value={form.projectName}
                  onChange={(e) => setForm({ ...form, projectName: e.target.value })}
                />
              </label>
              <label className="studio-form-field">
                <span>运行模式</span>
                <select
                  className="sp-select"
                  value={form.executionMode}
                  onChange={(e) => setForm({ ...form, executionMode: e.target.value as ExecutionMode })}
                >
                  <option value="real">真实 API 模式（严禁假模板）</option>
                  <option value="mock">离线演示模式（仅流程演练）</option>
                </select>
              </label>
            </div>
            <label className="studio-form-field">
              <span>核心游戏想法 *</span>
              <textarea
                className="sp-input"
                rows={4}
                placeholder="用一段话描述你想做的游戏体验、核心操作、反差亮点与结局……"
                value={form.ideaText}
                onChange={(e) => setForm({ ...form, ideaText: e.target.value })}
              />
            </label>
            <div className="studio-form-grid three">
              <label className="studio-form-field">
                <span>总时间预算（分钟）</span>
                <input
                  className="sp-input"
                  type="number"
                  min={5}
                  max={600}
                  value={form.timeBudget}
                  onChange={(e) => setForm({ ...form, timeBudget: Number(e.target.value) })}
                />
              </label>
              <label className="studio-form-field">
                <span>画风锁定</span>
                <input
                  className="sp-input"
                  placeholder="如：手绘纸雕 / 极简几何"
                  value={form.artStyleLock}
                  onChange={(e) => setForm({ ...form, artStyleLock: e.target.value })}
                />
              </label>
              <label className="studio-form-field">
                <span>目标单局时长</span>
                <input
                  className="sp-input"
                  placeholder="如：3-5 分钟"
                  value={form.sessionDuration}
                  onChange={(e) => setForm({ ...form, sessionDuration: e.target.value })}
                />
              </label>
            </div>
            <div className="studio-form-grid two">
              <label className="studio-form-field">
                <span>参考作品（逗号分隔）</span>
                <input
                  className="sp-input"
                  placeholder="如：杀戮尖塔, 迷你地铁"
                  value={form.references}
                  onChange={(e) => setForm({ ...form, references: e.target.value })}
                />
              </label>
              <label className="studio-form-field">
                <span>禁忌 / 不要出现（逗号分隔）</span>
                <input
                  className="sp-input"
                  placeholder="如：重度抽卡, 复杂数值养成"
                  value={form.taboos}
                  onChange={(e) => setForm({ ...form, taboos: e.target.value })}
                />
              </label>
            </div>
            <div className="studio-form-grid two">
              <label className="studio-form-field">
                <span>创意方式</span>
                <select
                  className="sp-select"
                  value={form.ideationMode}
                  onChange={(e) => setForm({ ...form, ideationMode: e.target.value as IdeationMode })}
                >
                  <option value="diverge">头脑风暴（每批 6 张 · 多 Flash 并发 + 预加载）</option>
                  <option value="refine">紧扣原设（每批 3 张 · 按原设细化）</option>
                </select>
              </label>
              <div className="studio-form-field">
                <span>重点选牌维度（默认 2 项，其余直出或顺延加选）</span>
                <div className="pillar-picker" style={{ marginTop: 4 }}>
                  {form.pickedPillars.map((p, idx) => (
                    <Fragment key={p}>
                      {idx > 0 && <span className="pillar-sep">&gt;</span>}
                      <button
                        type="button"
                        className="pillar-chip picked"
                        disabled={form.pickedPillars.length <= 1}
                        onClick={() =>
                          setForm({
                            ...form,
                            pickedPillars: form.pickedPillars.filter((x) => x !== p),
                          })
                        }
                      >
                        {idx + 1}. {PILLAR_SUIT[p]} {PILLAR_LABELS[p]}
                      </button>
                    </Fragment>
                  ))}
                  {ALL_PILLARS.filter((p) => !form.pickedPillars.includes(p)).length > 0 && (
                    <span className="pillar-sep">|</span>
                  )}
                  {ALL_PILLARS.filter((p) => !form.pickedPillars.includes(p)).map((p) => (
                    <button
                      key={p}
                      type="button"
                      className="pillar-chip"
                      onClick={() =>
                        setForm({ ...form, pickedPillars: [...form.pickedPillars, p] })
                      }
                    >
                      {PILLAR_SUIT[p]} {PILLAR_LABELS[p]}
                    </button>
                  ))}
                </div>
              </div>
            </div>
            <div className="studio-form-hint">
              创建后直接进入 Step 1 创意牌桌；重点维度锁完后，其余维度自动承接直出，也可随时在牌桌「+ 顺延加选」或「跳过此维」。
            </div>
          </div>
          <div className="studio-attn-foot">
            <span className="studio-form-hint">真实模式下不会静默退回写死模板</span>
            <div className="studio-attn-actions">
              <button type="button" className="studio-btn" onClick={close} disabled={submitting}>
                取消
              </button>
              <button type="submit" className="studio-btn primary" disabled={submitting}>
                {submitting ? "创建中…" : "✦ 创建并进入 L1 策划桌"}
              </button>
            </div>
          </div>
        </form>
      </div>
    </div>
  );
}
