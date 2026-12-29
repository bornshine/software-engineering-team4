import { useState } from "react";
import { apiClient } from "../api/client";
import type { ExecutionMode } from "../api/types";
import { useWorkspace } from "../state/WorkspaceContext";

const EMPTY_FORM = {
  projectName: "",
  ideaText: "",
  executionMode: "real" as ExecutionMode,
  timeBudget: 45,
  artStyleLock: "",
  sessionDuration: "3-5 分钟",
  references: "",
  taboos: "",
};

export function CreateProjectModal() {
  const {
    createProjectOpen,
    setCreateProjectOpen,
    refreshProjects,
    selectProject,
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
    setSubmitting(true);
    const created = await runAction(
      () =>
        apiClient.createProject({
          project_name: form.projectName.trim(),
          idea_text: form.ideaText.trim(),
          execution_mode: form.executionMode,
          time_budget_minutes: Number(form.timeBudget) || 45,
          art_style_lock: form.artStyleLock.trim(),
          session_duration: form.sessionDuration.trim(),
          reference_works: form.references
            .split(/[,，、\n]/)
            .map((s) => s.trim())
            .filter(Boolean),
          taboos: form.taboos
            .split(/[,，、\n]/)
            .map((s) => s.trim())
            .filter(Boolean),
        }),
      "创建项目失败"
    );
    setSubmitting(false);
    if (created) {
      await refreshProjects();
      selectProject(created.project_id);
      setActiveLayer("l1");
      setForm(EMPTY_FORM);
      setCreateProjectOpen(false);
      pushToast(`已创建项目「${created.project_name}」，进入 L1 Step 0 灵感定界`, "ok");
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
            <div className="studio-form-hint">
              项目创建后进入 L1 Step 0 灵感定界；切到制作排程 / 执行产出若尚未到达，将展示沉静引导空态而不是报错。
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
