const executionSettings = (() => {
  const panel = document.getElementById("execution-settings");
  const content = document.getElementById("execution-settings-content");
  const checkPanel = document.getElementById("execution-checks");
  const checkContent = document.getElementById("execution-checks-content");
  const disciplines = { system: "程序", narrative: "叙事", art: "美术", audio: "音频" };
  const providers = { openai: "OpenAI", deepseek: "DeepSeek", google: "Gemini", anthropic: "Anthropic", compatible: "OpenAI 兼容" };
  let project, settings, busy, message = "";

  const endpoint = () => `/api/projects/${encodeURIComponent(project)}/execution/ai-settings`;
  const options = (choices, current) => Object.entries(choices).map(([key, label]) =>
    `<option value="${key}" ${key === current ? "selected" : ""}>${label}</option>`).join("");
  const input = (name, label, value, type = "text") =>
    `<label>${label}<input type="${type}" data-model-field="${name}" value="${esc(value)}" spellcheck="false"></label>`;

  function modelCard(label, key, model, production = false) {
    return `<fieldset class="exec-ai-card" data-ai-role="${esc(key)}"><legend>${esc(label)}</legend>
      ${production ? input("id", "实例 ID", model.id) + `<label>工种<select data-model-field="discipline">${options(disciplines, model.discipline)}</select></label>` : ""}
      <label>提供商<select data-model-field="provider">${options(providers, model.provider)}</select></label>
      ${input("model", "模型", model.model)}
      ${input("api_base", "API Base URL", model.api_base)}
      ${input("api_key_env", "密钥环境变量", model.api_key_env)}
      ${production && settings.roster.producers.length > 4 ? '<button class="btn btn-sm" type="button" data-ai-action="remove">移除</button>' : ""}
    </fieldset>`;
  }

  function render() {
    const feedback = `<p class="exec-note" role="status">${esc(message)}</p>`;
    if (!settings) {
      content.innerHTML = feedback + (project ? '<button class="btn btn-sm" data-ai-action="reload">重新读取</button>' : '<p>请选择项目。</p>');
      return;
    }
    const { roster, revision, effective_mode: mode, force_mock: forced } = settings;
    content.innerHTML = `<p class="exec-note">配置来源 ${revision ? "项目配置" : "系统默认"} · r${revision} · 当前生效 ${mode === "api" ? "真实 API" : "离线 Mock"}</p>
      <p class="exec-note">每工种至少 1 个执行 AI，共 4 至 10 个。保存后用于下一次操作，进行中的调用继续使用原配置。密钥由服务端环境提供。</p>
      ${forced ? '<p class="exec-note">服务以固定 Mock 模式启动。切换真实 API 请用普通模式启动 Studio。</p>' : ""}
      ${feedback}
      <fieldset class="exec-ai-config" ${forced || busy ? "disabled" : ""}>
        <label>工作模式<select data-ai-mode>${options({mock: "离线 Mock", api: "真实 API"}, roster.mode)}</select></label>
        <h3>执行 AI（${roster.producers.length} / 10）</h3>
        <div class="exec-ai-grid">${roster.producers.map((model, i) => modelCard("执行 AI", `producer:${i}`, model, true)).join("")}</div>
        <button class="btn btn-sm" type="button" data-ai-action="add" ${roster.producers.length >= 10 ? "disabled" : ""}>添加执行 AI</button>
        <h3>验收 AI</h3>
        <div class="exec-ai-grid">${Object.entries(roster.reviewers).map(([kind, model]) => modelCard(disciplines[kind], `reviewer:${kind}`, model)).join("")}</div>
        <h3>分派与合流</h3>
        <div class="exec-ai-grid">${modelCard("项目分派", "dispatch", roster.dispatch)}${modelCard("项目合流", "merge", roster.merge)}</div>
        <button class="btn btn-sm btn-emerald" type="button" data-ai-action="save">保存并生效</button>
        <button class="btn btn-sm" type="button" data-ai-action="reload">重新读取</button>
      </fieldset>`;
  }

  async function load() {
    const target = project;
    if (!target) { render(); return; }
    message = "正在读取配置…";
    render();
    try {
      const result = await apiGet(endpoint());
      if (project !== target) return;
      settings = result;
      message = "";
    } catch (error) {
      if (project !== target) return;
      message = error.message;
    }
    render();
  }

  function sync(projectId) {
    if (document.getElementById("execution-tools").hidden || project === projectId) return;
    project = projectId;
    settings = null;
    busy = false;
    message = "";
    if (panel.open) void load();
    if (checkPanel.open) void loadChecks();
  }

  async function loadChecks() {
    const target = project;
    checkContent.textContent = target ? "正在读取检查索引…" : "请选择项目。";
    if (!target) return;
    try {
      const { production, config } = await apiGet(`/api/projects/${encodeURIComponent(target)}/execution/checks`);
      if (project !== target) return;
      checkContent.innerHTML = `<p class="exec-note">${production ? "正式 E8" : "试点 E8"} · ${esc(config.check_version)} · 来源为编排服务配置，变更后需重启。</p>
        <ul class="exec-evidence">${config.checks.map((check) => `<li><code>${esc(check.id)}</code> · ${esc(check.stages.join(" / "))}
          · ${check.applicable ? "适用" : esc(check.applicability_reason)}</li>`).join("")}</ul>`;
    } catch (error) {
      if (project === target) checkContent.textContent = error.message;
    }
  }

  panel.addEventListener("toggle", () => { if (panel.open && !settings) void load(); });
  checkPanel.addEventListener("toggle", () => { if (checkPanel.open) void loadChecks(); });
  content.addEventListener("input", (event) => {
    if (event.target.matches("[data-ai-mode]")) {
      settings.roster.mode = event.target.value;
      return;
    }
    const field = event.target.dataset.modelField;
    if (!field) return;
    const [role, key] = event.target.closest("[data-ai-role]").dataset.aiRole.split(":");
    const roster = settings.roster;
    const model = role === "producer" ? roster.producers[Number(key)] : role === "reviewer" ? roster.reviewers[key] : roster[role];
    model[field] = event.target.value;
  });
  content.addEventListener("click", async (event) => {
    const button = event.target.closest("[data-ai-action]");
    if (!button) return;
    const action = button.dataset.aiAction;
    if (action === "reload") { await load(); return; }
    if (!settings || busy || settings.force_mock) return;
    const roster = settings.roster;
    if (action === "add" && roster.producers.length < 10) {
      let index = 2;
      while (roster.producers.some(({ id }) => id === `worker-${index}`)) index++;
      roster.producers.push({ ...roster.producers[0], id: `worker-${index}` });
      render();
    } else if (action === "remove" && roster.producers.length > 4) {
      const key = Number(button.closest("[data-ai-role]").dataset.aiRole.split(":")[1]);
      roster.producers.splice(key, 1);
      render();
    } else if (action === "save") {
      const target = project;
      busy = true;
      message = "正在保存…";
      render();
      try {
        const result = await apiPost(endpoint(), { revision: settings.revision, roster });
        if (project !== target) return;
        settings = result;
        message = "配置已保存并生效。";
        await executionBoard.refresh();
      } catch (error) {
        if (project !== target) return;
        message = error.message;
      } finally {
        if (project === target) { busy = false; render(); }
      }
    }
  });
  return { sync };
})();
