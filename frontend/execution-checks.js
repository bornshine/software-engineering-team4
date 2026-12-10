const executionChecks = (() => {
  const panel = document.getElementById("execution-checks");
  const content = document.getElementById("execution-checks-content");
  let project;

  async function load() {
    const target = project;
    content.textContent = target ? "正在读取检查索引…" : "请选择项目。";
    if (!target) return;
    try {
      const { production, config } = await apiGet(`/api/projects/${encodeURIComponent(target)}/execution/checks`);
      if (project !== target) return;
      content.innerHTML = `<p class="exec-note">${production ? "正式 E8" : "试点 E8"} · ${esc(config.check_version)} · 来源为编排服务配置，变更后需重启。</p>
        <ul class="exec-evidence">${config.checks.map((check) => `<li><code>${esc(check.id)}</code> · ${esc(check.stages.join(" / "))}
          · ${check.applicable ? "适用" : esc(check.applicability_reason)}</li>`).join("")}</ul>`;
    } catch (error) {
      if (project === target) content.textContent = error.message;
    }
  }

  panel.addEventListener("toggle", () => { if (panel.open) void load(); });
  return { sync(projectId) {
    if (projectId === project) return;
    project = projectId;
    if (panel.open) void load();
  } };
})();
