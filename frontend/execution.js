const executionBoard = (() => {
  const board = document.getElementById("execution-board");
  const status = document.getElementById("execution-status");
  const labels = {
    QUEUED: "待领取", EXECUTING: "已领取", SUBMITTED: "已提交", SCREENING: "检查中",
    SCREEN_REJECTED: "检查阻塞", PENDING_GOD: "待人工审批", APPROVED: "已通过", REJECTED_BY_GOD: "人工打回",
    DELIVERED: "已交付", TECH_ACCEPTED: "技术接收", MILESTONE_ACTIVE: "里程碑生效",
    system: "程序", narrative: "叙事",
  };
  const actionLabels = {
    dispatch: "派发试点组", claim: "领取", submit: "生成并提交", approve: "批准本版", reject: "打回",
    revoke: "撤销批准", candidate: "生成合流候选", deliver: "终验通过并交付",
    receive: "运行技术接收检查", activate: "确认里程碑生效",
  };
  let visible = false;
  let selection;
  let snapshot;
  let stream;
  let live = false;
  let busy = false;
  let notice = "";
  let error = "";
  let lastCommand;
  let leaseTimer;
  const drafts = new Map();

  const selected = (project, version) => project && version
    ? { project, version, url: `/api/projects/${encodeURIComponent(project)}/execution` }
    : null;

  function close() {
    visible = false;
    stream?.close();
    stream = null;
    clearTimeout(leaseTimer);
  }

  function open(project, version) {
    visible = true;
    sync(project, version);
  }

  function sync(project, version) {
    if (!visible) return;
    const next = selected(project, version);
    if (next && selection?.project === project && selection.version === version) {
      if (!stream) connect();
      void refresh();
      return;
    }
    stream?.close();
    stream = null;
    selection = next;
    snapshot = null;
    live = busy = false;
    error = notice = "";
    lastCommand = null;
    drafts.clear();
    render();
    if (selection) void refresh();
  }

  function connect() {
    if (!snapshot || stream || !selection) return;
    const current = selection;
    const connection = new EventSource(`${current.url}/events/stream?since_seq=${snapshot.last_event_seq}`);
    stream = connection;
    connection.onopen = () => {
      if (stream !== connection) return;
      live = true;
      status.textContent = notice || "执行事件已连接";
    };
    connection.onerror = () => {
      if (stream !== connection) return;
      live = false;
      status.textContent = "执行事件流重连中…";
      void refresh();
    };
    connection.addEventListener("execution", (event) => {
      if (selection === current && Number(event.lastEventId) > (snapshot?.last_event_seq ?? 0)) void refresh();
    });
  }

  async function refresh(force = false) {
    const current = selection;
    if (!current) return;
    try {
      const data = await apiGet(current.url);
      if (current !== selection || !visible || data.spec_version !== current.version) return;
      if (force || !snapshot || data.last_event_seq > snapshot.last_event_seq
          || data.mutable !== snapshot.mutable || data.can_dispatch !== snapshot.can_dispatch
          || data.dispatch_blocker !== snapshot.dispatch_blocker
          || Boolean(data.group) !== Boolean(snapshot.group)) {
        snapshot = data;
        render();
      }
      connect();
    } catch (err) {
      if (current !== selection) return;
      error = err.message;
      render();
    }
  }

  const btn = (action, task = "", muted = false) =>
    `<button type="button" class="btn btn-sm ${muted ? "" : "btn-emerald"}" data-exec-action="${action}" data-task="${esc(task)}"
       ${busy || (!snapshot?.mutable && action !== "dispatch") ? "disabled" : ""}>${actionLabels[action]}</button>`;

  function render() {
    clearTimeout(leaseTimer);
    status.textContent = busy ? "正在保存操作…" : notice || (live ? "执行事件已连接" : "");
    const openDetails = new Set([...board.querySelectorAll("details[open]")].map((d) => d.dataset.details));
    const errorBox = error ? `<div class="exec-error" role="alert">${esc(error)}
      <button type="button" class="btn btn-sm" data-exec-action="refresh">重试读取</button></div>` : "";
    if (!snapshot) {
      board.innerHTML = errorBox || `<div class="exec-empty">${selection ? "正在读取执行层状态…" : "请选择项目。"}</div>`;
      return;
    }
    const group = snapshot.group;
    if (!group) {
      const intro = {
        tech_task: ["请先通过顶部的「推进一波」完成 TECH-001 技术任务。", "wave", "推进技术任务"],
        resume: ["项目当前暂停。恢复编排后即可继续。", "resume", "恢复编排"],
        project_gate: ["通过编排层 G1 技术定型后即可派发试点组。", "g1", "打开编排门禁"],
      }[snapshot.dispatch_blocker];
      board.innerHTML = `${errorBox}<section class="exec-empty">
        <h1>执行层工作台</h1>
        <p>${snapshot.can_dispatch ? "可派发一个含程序、叙事与落地的试点组。" : intro[0]}</p>
        ${snapshot.can_dispatch ? btn("dispatch") : `<button class="btn btn-sm" type="button" data-exec-action="${intro[1]}">${intro[2]}</button>`}
        </section>`;
      return;
    }
    const items = Object.values(group.items);
    const deadlines = items.filter((item) => item.claim && !item.can_claim)
      .map((item) => item.claim.expires_at * 1000).filter((deadline) => deadline > Date.now());
    if (deadlines.length) leaseTimer = setTimeout(() => void refresh(true), Math.min(...deadlines) - Date.now() + 250);
    const totals = group.progress.reduce((sum, row) => ({
      approved: sum.approved + row.approved, total: sum.total + row.total,
      pending: sum.pending + row.pending, missing: sum.missing + row.missing,
    }), { approved: 0, total: 0, pending: 0, missing: 0 });
    board.innerHTML = `${errorBox}
      <section class="exec-overview">
        <div>
          <p class="exec-id">${esc(group.group_id)} · ${esc(snapshot.spec_version)} · 清单 r${group.manifest.revision_seq}</p>
          <h1>执行层工作台</h1>
          <p class="exec-mode">确定性模拟 Worker · 本地持久化审批</p>
        </div>
        <dl class="exec-rollup">
          <div><dt>已批 / 应交</dt><dd>${totals.approved} <small>/ ${totals.total}</small></dd></div>
          <div><dt>待人工审批</dt><dd>${totals.pending}</dd></div>
          <div><dt>缺件</dt><dd>${totals.missing}</dd></div>
        </dl>
      </section>
      ${snapshot.mutable ? "" : '<p class="exec-error">当前编排状态或技术基线已变化，此执行组为只读。</p>'}
      <div class="exec-disciplines">${group.progress.map(renderProgress).join("")}</div>
      <div class="exec-layout">
        <section aria-labelledby="execution-items-title">
          <h2 id="execution-items-title">子项与证据</h2>
          ${items.map(renderItem).join("")}
        </section>
        <section aria-labelledby="execution-delivery-title">
          <h2 id="execution-delivery-title">任务包交付</h2>
          ${renderDelivery(group)}
          ${renderTimeline(group.timeline)}
        </section>
      </div>`;
    for (const detail of board.querySelectorAll("details")) detail.open = openDetails.has(detail.dataset.details);
  }

  function renderProgress(row) {
    return `<article class="exec-discipline">
      <div class="exec-between"><strong>${labels[row.discipline]}</strong><span>${row.approved} / ${row.total} 已批</span></div>
      <progress aria-label="${labels[row.discipline]}审批进度" max="${row.total}" value="${row.approved}"></progress>
      <p>客观通过 ${row.objective} · 待批 ${row.pending} · 缺件 ${row.missing} · 在做 ${row.executing} · 阻塞 ${row.blocked}</p>
      </article>`;
  }

  function renderItem(item) {
    const tid = item.task_id;
    const artifact = item.artifact;
    const enabled = snapshot.mutable && !snapshot.group.delivery;
    let actions = "";
    if (enabled && item.can_claim) {
      actions = btn("claim", tid);
    } else if (enabled && item.state === "EXECUTING") {
      actions = btn("submit", tid) + `<span>领取世代 ${item.generation}</span>`;
    } else if (enabled && item.state === "PENDING_GOD") {
      actions = `<label class="exec-feedback">审批说明（打回必填）
        <textarea data-feedback="${esc(tid)}" maxlength="2000" rows="2">${esc(drafts.get(tid) || "")}</textarea></label>
        ${btn("approve", tid)}${btn("reject", tid, true)}`;
    } else if (enabled && item.state === "APPROVED" && item.rigidity === "RIGID") {
      actions = btn("revoke", tid, true);
    }
    const waiting = item.depends_on.filter((dep) => snapshot.group.items[dep].state !== "APPROVED");
    return `<article class="exec-item" data-state="${item.state}">
      <div class="exec-between">
        <div><p class="exec-id">${esc(tid)} · ${labels[item.discipline]}</p><h3>${esc(item.title)}</h3></div>
        <span class="exec-state">${labels[item.state]}</span>
      </div>
      <div class="exec-meta">
        <span>${item.rigidity === "RIGID" ? "人工验收" : "客观验收"}</span>
        <span>${artifact ? `v${artifact.version} · SHA <code title="${esc(artifact.sha256)}">${esc(artifact.sha256.slice(0, 12))}</code>` : "待首件提交"}</span>
        ${waiting.length ? `<span>等待 ${esc(waiting.join("、"))}</span>` : ""}
      </div>
      ${item.feedback ? `<p class="exec-note">审批反馈 · ${esc(item.feedback)}</p>` : ""}
      <details data-details="${esc(tid)}"><summary>查看验收条款、写域与产物证据</summary>
        <ul class="exec-evidence">${item.acceptance_criteria.map((ac) =>
          `<li><code>${esc(ac.ac_id)}</code> ${esc(ac.text)}</li>`).join("")}</ul>
        <p class="exec-meta">${esc(item.write_scope.join(" · "))}</p>
        ${artifact ? renderEvidence(artifact) : ""}
      </details>
      ${actions ? `<div class="exec-actions">${actions}</div>` : ""}
    </article>`;
  }

  function renderEvidence(artifact) {
    return `<ul class="exec-evidence">${artifact.checks.map((check) =>
      `<li><strong>${check.result === "PASS" ? "通过" : "失败"}</strong> · ${esc(check.detail)}
        <code>${esc(check.check_id)}</code>
        ${check.evidence.failed_checks?.map((failure) => `<div>${esc(failure)}</div>`).join("") || ""}
      </li>`).join("")}</ul>
      ${artifact.files.map((file) => `<details data-details="${esc(file.path)}"><summary>${esc(file.path)}</summary>
        <code class="exec-digest">${esc(file.sha256)}</code><pre>${esc(file.preview)}</pre></details>`).join("")}`;
  }

  function renderDelivery(group) {
    const { candidate, delivery } = group;
    const stages = ["DELIVERED", "TECH_ACCEPTED", "MILESTONE_ACTIVE"];
    const position = stages.indexOf(delivery?.status);
    let action;
    if (!candidate) {
      action = group.blockers.length
        ? `<p class="exec-note">合流等待 ${esc(group.blockers.join("、"))}</p>`
        : btn("candidate");
    } else if (!delivery) {
      action = btn("deliver");
    } else if (position === 0) {
      action = btn("receive");
    } else if (position === 1) {
      action = btn("activate");
    } else {
      action = `<p class="exec-note">已批准 · ${esc(delivery.milestone_id)}</p>`;
    }
    return `<article class="exec-package">
      <ol class="exec-stages">${stages.map((stage, i) =>
        `<li class="${i <= position ? "done" : ""}"><span>${labels[stage]}</span><small>${i <= position ? "完成" : "待完成"}</small></li>`).join("")}</ol>
      ${candidate ? `<div class="exec-candidate">
        <strong>合流候选</strong>
        <code class="exec-digest">${esc(candidate.package_sha256)}</code>
        <ul class="exec-evidence">${Object.entries(candidate.items).map(([key, value]) =>
          `<li><code>${esc(key)}</code> <span>v${value.artifact_version} · ${Object.keys(value.files).length} 个文件</span></li>`).join("")}</ul>
        <p>已绑定的落地索引 ${candidate.bindings.length} 项</p>
      </div>` : ""}
      ${delivery?.verification ? `<ul class="exec-evidence">${delivery.verification.map((check) =>
        `<li class="${check.result === "NOT_RUN" ? "exec-unrun" : ""}">${check.result === "PASS" ? "通过" : "未运行"} · ${esc(check.detail)}</li>`).join("")}</ul>` : ""}
      <div class="exec-actions">${action}</div>
      </article>`;
  }

  function renderTimeline(events) {
    const eventNames = { group_dispatched: "派发试点组", candidate_ready: "生成合流候选",
      item_authorized: "授权子项领取", candidate_invalidated: "候选作废", task_package_delivered: "终验通过并交付",
      task_package_tech_result: "完成技术接收", project_review_result: "批准里程碑" };
    const shown = events.filter((event) => event.event_type !== "part_completed").slice(0, 8);
    return `<details class="exec-timeline" data-details="timeline"><summary>最近状态记录</summary><ol>
      ${shown.map((event) => `<li><span>${esc(event.event_type === "artifact_state_changed"
        ? `${event.payload.task_id} · ${labels[event.payload.to_state]}`
        : eventNames[event.event_type] || event.event_type)}</span>
        <time datetime="${esc(event.emitted_at)}">${esc(new Date(event.emitted_at).toLocaleTimeString())}</time></li>`).join("")}
      </ol></details>`;
  }

  async function apply(action, taskId) {
    if (busy || !selection || !snapshot) return;
    const current = selection;
    const group = snapshot.group;
    const body = { spec_version: snapshot.spec_version };
    if (group) body.authorization_id = group.manifest.authorization_id;
    const item = group?.items[taskId];
    if (item) {
      Object.assign(body, { task_id: taskId, expected_revision: item.state_revision });
      if (action === "submit") Object.assign(body, { generation: item.claim.generation, claim_token: item.claim.token });
      if (["approve", "reject", "revoke"].includes(action)) Object.assign(body, {
        artifact_version: item.artifact.version, sha256: item.artifact.sha256, reason: drafts.get(taskId) || "",
      });
      if (action === "reject" && !body.reason.trim()) {
        error = "请先填写打回原因。";
        render();
        board.querySelector("[data-feedback]")?.focus();
        return;
      }
    } else if (group) {
      body.expected_revision = group.state_revision;
      if (group.candidate) Object.assign(body, {
        candidate_id: group.candidate.candidate_id, package_sha256: group.candidate.package_sha256,
      });
    }
    const fingerprint = JSON.stringify([action, body]);
    if (lastCommand?.fingerprint !== fingerprint) lastCommand = {
      fingerprint, id: globalThis.crypto?.randomUUID?.() || `${Date.now()}-${Math.random().toString(36).slice(2)}`,
    };
    body.command_id = lastCommand.id;
    busy = true;
    error = "";
    render();
    try {
      const data = await apiPost(`${current.url}/${action}`, body);
      if (current !== selection) return;
      if (data.last_event_seq >= snapshot.last_event_seq) snapshot = data;
      drafts.delete(taskId);
      notice = data.replayed ? "操作已记录" : `${actionLabels[action]} · 已保存`;
      connect();
    } catch (err) {
      if (current !== selection) return;
      error = err.message;
      await refresh(true);
    } finally {
      if (current === selection) {
        busy = false;
        render();
      }
    }
  }

  board.addEventListener("input", (event) => {
    if (event.target.dataset.feedback) drafts.set(event.target.dataset.feedback, event.target.value);
  });
  board.addEventListener("click", (event) => {
    const button = event.target.closest("[data-exec-action]");
    if (!button) return;
    const action = button.dataset.execAction;
    if (action === "g1") {
      document.querySelector('[data-tab="dag"]').click();
      document.querySelector('[data-side="gates"]').click();
    } else if (action === "wave") {
      document.getElementById("btn-run-wave").click();
    } else if (action === "resume") {
      const target = selection;
      void apiPost(`/api/projects/${encodeURIComponent(target.project)}/control/resume`)
        .then(refreshSession).catch((err) => {
          if (selection === target) {
            error = err.message;
            render();
          }
        });
    } else if (action === "refresh") {
      error = "";
      void refresh(true);
    } else {
      void apply(action, button.dataset.task);
    }
  });
  return { open, close, sync };
})();
