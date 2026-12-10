const executionBoard = (() => {
  const board = document.getElementById("execution-board");
  const status = document.getElementById("execution-status");
  const labels = {
    QUEUED: "待领取", EXECUTING: "已领取", SUBMITTED: "已提交", SCREENING: "检查中",
    SCREEN_REJECTED: "检查阻塞", PENDING_GOD: "待人工审批", APPROVED: "已通过", REJECTED_BY_GOD: "人工打回",
    BLOCKED: "前置阻塞", FROZEN: "已冻结", WAITING_DISPOSITION: "等待处置", ABANDONED: "已放弃",
    READY: "可派发", DISPATCHED: "已派发", OWNERSHIP_BLOCKED: "原编排已接管", WAITING_AUTHORIZATION: "等待编排授权",
    DELIVERED: "已交付", TECH_ACCEPTED: "技术接收", TECH_REJECTED: "技术拒收", MILESTONE_ACTIVE: "里程碑生效",
    system: "程序", narrative: "叙事", art: "美术", audio: "音频",
  };
  const actionLabels = {
    dispatch: "派发执行组", claim: "领取", submit: "生成并提交", approve: "批准本版", reject: "打回",
    revoke: "撤销批准", candidate: "生成合流候选", deliver: "终验通过并交付",
    receive: "运行技术接收检查", activate: "确认里程碑生效",
    rejectpackage: "打回任务包", rejectmilestone: "打回里程碑", resolve: "确认判责",
    retryround: "按原标准开启新轮", abandongroup: "放弃整组",
    replan: "应用计划修订", sync: "同步 E1/E8",
  };
  let visible = false;
  let selection;
  let snapshot;
  let stream;
  let selectedGroupId;
  let live = false;
  let busy = false;
  let notice = "";
  let error = "";
  let lastCommand;
  let leaseTimer;
  let capacityTimer;
  const drafts = new Map();
  let discipline = "";
  let query = "";
  let pendingOnly = false;

  const selected = (project, version) => project && version
    ? { project, version, url: `/api/projects/${encodeURIComponent(project)}/execution` }
    : null;

  const activeGroup = () => snapshot?.groups[selectedGroupId];

  function close() {
    visible = false;
    stream?.close();
    stream = null;
    clearTimeout(leaseTimer);
    clearInterval(capacityTimer);
    capacityTimer = null;
  }

  function open(project, version) {
    visible = true;
    if (!capacityTimer) capacityTimer = setInterval(() => void refresh(), 5000);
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
    selectedGroupId = null;
    live = busy = false;
    error = notice = "";
    lastCommand = null;
    drafts.clear();
    discipline = query = "";
    pendingOnly = false;
    render();
    if (selection) void refresh();
  }

  function connect() {
    if (!snapshot || stream || !selection) return;
    const current = selection;
    const connection = new EventSource(`${withApiBase(current.url)}/events/stream?since_seq=${snapshot.last_event_seq}`);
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
      if (snapshot && data.last_event_seq < snapshot.last_event_seq) return;
      if (force || !snapshot || data.last_event_seq > snapshot.last_event_seq
          || data.mutable !== snapshot.mutable || data.can_dispatch !== snapshot.can_dispatch
          || data.dispatch_blocker !== snapshot.dispatch_blocker
          || data.worker_mode !== snapshot.worker_mode
          || data.plan.graph_sha256 !== snapshot.plan.graph_sha256
          || data.plan.error !== snapshot.plan.error
          || JSON.stringify(data.capacity.slots) !== JSON.stringify(snapshot.capacity.slots)
          || data.capacity.pending_review.count !== snapshot.capacity.pending_review.count
          || JSON.stringify(data.capacity.budget) !== JSON.stringify(snapshot.capacity.budget)
          || JSON.stringify(data.plan.groups) !== JSON.stringify(snapshot.plan.groups)) {
        snapshot = data;
        render();
      } else {
        const age = board.querySelector("[data-review-age]");
        if (age) age.textContent = reviewAge(data.capacity.pending_review);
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
       ${busy || (!["dispatch", "sync"].includes(action) && !activeGroup()?.mutable) ? "disabled" : ""}>${actionLabels[action]}</button>`;

  function reviewAge(queue) {
    const age = queue.oldest_seconds;
    if (age === null) return queue.count ? "历史待批年龄未记录" : "当前无待批件";
    const duration = age < 60 ? `${Math.floor(age)} 秒` : age < 3600 ? `${Math.floor(age / 60)} 分钟` : `${Math.floor(age / 3600)} 小时`;
    return `已记录最早等待 ${duration}${queue.unknown_age_count ? ` · ${queue.unknown_age_count} 件年龄未记录` : ""}`;
  }

  function renderCapacity() {
    const { slots, project_slots: projectSlots, project_pending_review: projectQueue,
      pending_review: queue, budget, mock_submissions: mock } = snapshot.capacity;
    const atLimit = queue.limit !== null && queue.count >= queue.limit;
    return `<section class="exec-capacity" aria-labelledby="execution-capacity-title">
      <h2 id="execution-capacity-title">执行容量</h2>
      <div class="exec-capacity-grid">
        ${Object.entries(slots).map(([id, slot]) => `<div><span>${id === "total" ? "全执行层" : labels[id]}领取</span>
          <strong>${slot.used} / ${slot.limit}</strong>${slot.used >= slot.limit ? '<small class="exec-unrun">等待领取槽位</small>' : ""}</div>`).join("")}
        <div><span>待人工审批</span><strong>${queue.count}${queue.limit === null ? "" : ` / ${queue.limit}`}</strong>
          <small data-review-age>${esc(reviewAge(queue))}</small>${atLimit ? '<small class="exec-unrun">新增派发与领取已暂停</small>' : ""}</div>
      </div>
      ${Object.keys(projectSlots).length || projectQueue.limit !== null ? `<p class="exec-note">项目容量 · ${[
        ...Object.entries(projectSlots).map(([id, slot]) => `${id === "total" ? "总领取" : labels[id]} ${slot.used} / ${slot.limit}`),
        ...(projectQueue.limit === null ? [] : [`待批 ${projectQueue.count} / ${projectQueue.limit}`]),
      ].join(" · ")}</p>` : ""}
      <p class="exec-note">编排预算账本（可能含编排模拟估算） · 调用 ${budget.calls_used} / ${budget.calls_cap || "不限"} · 费用 $${budget.cost_used} / ${budget.cost_cap || "不限"}</p>
      <p class="exec-note">执行层模拟提交 ${mock} 次 · 外部调用 ${budget.external_calls_from_execution_mock} 次 · 外部费用 $${budget.external_cost_from_execution_mock}</p>
      ${budget.blocked ? `<p class="exec-unrun">${esc(budget.reason)}</p>` : ""}
    </section>`;
  }

  function renderRevision(plan) {
    const change = plan.last_revision;
    const kinds = [ ["group", "组间依赖"], ["task", "组内任务依赖"] ];
    const nodes = [...new Set(plan.groups.flatMap((group) => [group.group_id, ...group.task_ids]))].sort();
    const value = (key) => drafts.get(`replan:${key}`) || "";
    const selector = (name, label, options) => `<label>${label}<select name="${name}" data-review-field="replan:${name}">
      ${options.map(([id, text]) => `<option value="${id}" ${id === value(name) ? "selected" : ""}>${text}</option>`).join("")}</select></label>`;
    const node = (name, label) => `<label>${label}<input name="${name}" list="exec-replan-nodes" maxlength="128"
      data-review-field="replan:${name}" value="${esc(value(name))}"></label>`;
    return `${change ? `<div class="exec-revision-result" aria-label="最近计划修订">
      <strong>最近修订 · ${change.from_spec_version ? `${esc(change.from_spec_version)} → ` : ""}r${change.from_revision} → r${change.to_revision}</strong>
      ${change.operation ? `<p>${change.operation === "add" ? "新增" : "移除"}${change.kind === "group" ? "组间" : "组内任务"}依赖 · ${esc(change.upstream)} → ${esc(change.downstream)}</p>` : ""}
      ${[["影响组", change.affected_groups], ["已批保留或复用", change.reused_ids], ["待重做", change.dirty_ids], ["撤销领取", change.revoked_claim_ids], ["保留领取", change.retained_claim_ids]]
        .filter(([, ids]) => ids?.length).map(([label, ids]) => `<p>${label} · ${esc(ids.join("、"))}</p>`).join("")}
    </div>` : ""}
    ${plan.can_replan ? `<details class="exec-review exec-replan" data-details="replan"><summary>修改运行期依赖</summary>
      <p class="exec-note">依赖方向是前置 → 后继。可移除运行期新增的依赖。基础任务图和 CPM 由编排器维护。</p>
      <div class="exec-replan-fields">
        ${selector("kind", "范围", kinds)}${selector("operation", "变更", [["add", "新增"], ["remove", "移除"]])}
        ${node("upstream", "前置 ID")}${node("downstream", "后继 ID")}
      </div>
      <datalist id="exec-replan-nodes">${nodes.map((id) => `<option value="${esc(id)}"></option>`).join("")}</datalist>
      <button type="button" class="btn btn-sm btn-emerald" data-exec-action="replan" ${busy ? "disabled" : ""}>${actionLabels.replan}</button>
    </details>` : ""}`;
  }

  function renderPlan() {
    const { plan, legacy } = snapshot;
    const intro = snapshot.remote_role !== "execution" && {
      tech_task: ["请先完成 TECH-001 技术任务。", "wave", "推进技术任务"],
      resume: ["项目当前暂停。", "resume", "恢复编排"],
      project_gate: ["请先在编排层确认 G1 技术定型。", "g1", "打开编排门禁"],
    }[snapshot.dispatch_blocker];
    return `<section class="exec-plan" aria-label="执行计划">
      <div class="exec-between">
        <h2>执行计划 <small>r${plan.revision_seq}${plan.demo ? " · 本地示例" : ""}</small></h2>
        ${intro && !plan.error ? `<button class="btn btn-sm" type="button" data-exec-action="${intro[1]}">${intro[2]}</button>` : ""}
        ${snapshot.remote_role ? btn("sync") : ""}
      </div>
      ${snapshot.remote_role ? `<p class="exec-note">共享目录试点 · ${snapshot.remote_role === "execution" ? "执行端" : "编排端"}</p>` : ""}
      <p class="exec-note">E8 验收 · ${snapshot.e8_mode === "real" ? "正式检查" : "试点检查"}
        ${snapshot.worker_mode === "api" && snapshot.can_dispatch ? `<span class="exec-ai-dispatch">${btn("dispatch")}</span>` : ""}</p>
      ${plan.error ? `<p class="exec-error" role="alert">${esc(plan.error)}</p>` : ""}
      ${plan.ownership_blocker ? `<p class="exec-note">${esc(plan.ownership_blocker.message)} 当前计划不能接管。</p>` : ""}
      ${legacy ? `<p class="exec-note">首版历史 · ${esc(legacy.group_id)} · ${esc(labels[legacy.delivery_status] || "处理中")} · 仅本地包</p>` : ""}
      ${plan.template ? `<p class="exec-note">模板 ${esc(plan.template.schema_version)} · <code title="${esc(plan.template.sha256)}">${esc(plan.template.sha256.slice(0, 12))}</code></p>` : ""}
      ${!plan.groups.length ? `<p class="exec-note">${esc(intro?.[0] || "当前项目没有执行模板授权的任务组。")}</p>` : ""}
      <div class="exec-group-list">${plan.groups.map((entry) => `<article class="exec-group" data-group-id="${esc(entry.group_id)}"
        data-group-state="${esc(entry.status)}">
        <div class="exec-between"><strong class="exec-id">${esc(entry.group_id)}</strong><span>${esc(labels[entry.status])}</span></div>
        <p>审批检查点 ${esc(entry.checkpoint)} · 源任务 ${entry.task_ids.length}</p>
        ${entry.depends_on.length ? `<p>依赖 ${entry.depends_on.map((gid) => `<button class="btn btn-sm" data-exec-action="jumpgroup" data-task="${esc(gid)}">${esc(gid)}</button>`).join(" ")} → ${esc(entry.group_id)}</p>` : ""}
        ${entry.blockers.length ? `<p class="exec-unrun">等待 ${esc(entry.blockers.join("、"))} 生效</p>` : ""}
        ${entry.capacity_wait?.length ? `<p class="exec-unrun">${esc(entry.capacity_wait.join("、"))}</p>` : ""}
        ${!plan.ownership_blocker && entry.ownership_blocker ? `<p class="exec-note">${esc(entry.ownership_blocker.message)}</p>` : ""}
        ${entry.freeze_causes?.map((cause) => `<p class="exec-unrun">冻结原因 · ${esc(cause.task_id)} 第 ${cause.round} 轮</p>`).join("") || ""}
        ${entry.can_dispatch ? btn("dispatch", entry.group_id) : ""}
        ${snapshot.groups[entry.group_id] ? `<button class="btn btn-sm" type="button" data-exec-action="select"
          data-task="${esc(entry.group_id)}" aria-pressed="${entry.group_id === selectedGroupId}">查看执行组</button>` : ""}
        ${snapshot.groups[entry.group_id]?.dispatch_ai ? `<p class="exec-note">分派 AI · ${esc(snapshot.groups[entry.group_id].dispatch_ai.reason)}</p>` : ""}
      </article>`).join("")}</div>
      ${renderRevision(plan)}
      <details class="exec-review" data-details="history"><summary>历史生效记录</summary>
        ${snapshot.historical_deliveries.map((row) => `<p class="exec-note">${esc(row.spec_version)} · ${esc(row.group_id)} · <code>${esc(row.candidate_commit)}</code>${row.revoked_at ? " · G4 已撤销资格" : ""}</p>`).join("") || '<p class="exec-note">历次生效和撤销回执会显示在这里。</p>'}</details>
    </section>`;
  }

  function overview() {
    const totals = { total: 0, approved: 0, missing: 0, pending: 0, frozen: 0 };
    for (const entry of snapshot.plan.groups) {
      const group = snapshot.groups[entry.group_id];
      totals.total += entry.expected_items;
      if (entry.status === "FROZEN") totals.frozen++;
      if (!group) totals.missing += entry.expected_items;
      for (const row of group?.progress || []) {
        for (const field of ["approved", "missing", "pending"]) totals[field] += row[field];
      }
    }
    return `<section class="exec-overview"><h2>项目执行总览</h2><dl class="exec-rollup">
      <div><dt>已批 / 应交</dt><dd>${totals.approved} / ${totals.total}</dd></div>
      <div><dt>待批</dt><dd>${totals.pending}</dd></div><div><dt>缺件</dt><dd>${totals.missing}</dd></div>
      <div><dt>冻结组</dt><dd>${totals.frozen}</dd></div></dl></section>`;
  }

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
    if (!activeGroup()) selectedGroupId = Object.keys(snapshot.groups)[0] || null;
    const group = activeGroup();
    if (EXECUTION_SUMMARY) {
      board.innerHTML = `${errorBox}${overview()}<div class="exec-plan"><button class="btn btn-emerald" data-exec-action="openexecution">打开第三层执行工作台</button>
        ${snapshot.plan.groups.map((entry) => `<p><strong>${esc(entry.group_id)}</strong> · ${labels[entry.status] || esc(entry.status)}</p>`).join("")}</div>`;
      return;
    }
    const plan = overview() + renderCapacity() + renderPlan();
    if (!group) {
      board.innerHTML = `${errorBox}${plan}`;
      for (const detail of board.querySelectorAll("details")) detail.open = openDetails.has(detail.dataset.details);
      return;
    }
    const matches = (item) => (!discipline || item.discipline === discipline) && (!pendingOnly || item.state === "PENDING_GOD")
      && (!query || `${item.task_id} ${item.title} ${item.req_id}`.toLowerCase().includes(query.toLowerCase()));
    const filtered = Boolean(query || pendingOnly || discipline);
    const items = Object.values(group.items).filter(matches);
    const deadlines = Object.values(snapshot.groups).flatMap((record) => Object.values(record.items)).flatMap((item) => [
      item.claim ? item.claim.expires_at * 1000 : 0,
      item.blocking && !item.blocking.resolved_at && !item.blocking.frozen_at ? item.blocking.freeze_due_at * 1000 : 0,
    ]).filter((deadline) => deadline > Date.now());
    if (deadlines.length) leaseTimer = setTimeout(() => void refresh(true),
      Math.min(2147483647, Math.max(0, Math.min(...deadlines) - Date.now() + 250)));
    const totals = group.progress.reduce((sum, row) => ({
      approved: sum.approved + row.approved, total: sum.total + row.total,
      pending: sum.pending + row.pending, missing: sum.missing + row.missing,
    }), { approved: 0, total: 0, pending: 0, missing: 0 });
    board.innerHTML = `${errorBox}${plan}
      <section class="exec-overview">
        <div>
          <p class="exec-id">${esc(group.group_id)} · ${esc(snapshot.spec_version)} · 清单 r${group.manifest.revision_seq}</p>
          <h1>执行层工作台</h1>
          <p class="exec-mode">${snapshot.worker_mode === "api" ? "真实 API Worker" : "确定性模拟 Worker"} · 本地持久化审批</p>
        </div>
        <dl class="exec-rollup">
          <div><dt>已批 / 应交</dt><dd>${totals.approved} <small>/ ${totals.total}</small></dd></div>
          <div><dt>待人工审批</dt><dd>${totals.pending}</dd></div>
          <div><dt>缺件</dt><dd>${totals.missing}</dd></div>
        </dl>
      </section>
      ${group.mutable ? "" : `<p class="exec-note">${group.abandoned ? "执行组已放弃，必需下游继续等待。" : "当前执行组为只读。"}</p>`}
      <div class="exec-disciplines">${group.progress.map(renderProgress).join("")}</div>
      <form class="exec-tools" data-exec-filter>
        <label>工种 <select name="discipline"><option value="">全部</option>${[...new Set(snapshot.plan.groups.flatMap((entry) => entry.disciplines_present || []))]
          .map((id) => `<option value="${esc(id)}" ${id === discipline ? "selected" : ""}>${labels[id]}</option>`).join("")}</select></label>
        <label>跨组搜索 <input name="query" value="${esc(query)}" placeholder="任务编号或标题"></label>
        <label><input name="pending" type="checkbox" ${pendingOnly ? "checked" : ""}> 仅待批</label>
        <button class="btn btn-sm" type="submit">筛选</button>
      </form>
      ${filtered ? `<div class="exec-tools" aria-label="跨组结果">${Object.values(snapshot.groups).filter((row) => Object.values(row.items).some(matches))
        .map((row) => `<button class="btn btn-sm" data-exec-action="select" data-task="${esc(row.group_id)}">${esc(row.group_id)} · ${Object.values(row.items).filter(matches).length} 件</button>`).join("") || "没有匹配的子项。"}</div>` : ""}
      <div class="exec-layout">
        <section aria-labelledby="execution-items-title">
          <h2 id="execution-items-title">子项与证据</h2>
          ${items.map(renderItem).join("") || '<p class="exec-note">当前执行组没有匹配的子项。</p>'}
        </section>
        <section aria-labelledby="execution-delivery-title">
          <h2 id="execution-delivery-title">任务包交付</h2>
          ${renderDelivery(group)}
          ${renderTimeline(group.timeline)}
        </section>
      </div>`;
    for (const detail of board.querySelectorAll("details")) {
      detail.open = detail.dataset.details === "resolve" || openDetails.has(detail.dataset.details);
    }
  }

  function renderProgress(row) {
    return `<article class="exec-discipline">
      <div class="exec-between"><strong>${labels[row.discipline]}</strong><span>${row.approved} / ${row.total} 已批</span></div>
      <progress aria-label="${labels[row.discipline]}审批进度" max="${row.total}" value="${row.approved}"></progress>
      <p>客观通过 ${row.objective} · 默认通过 ${row.auto_approved} · 待批 ${row.pending} · 缺件 ${row.missing} · 在做 ${row.executing} · 阻塞 ${row.blocked}</p>
      </article>`;
  }

  function renderItem(item) {
    const tid = item.task_id;
    const artifact = item.artifact;
    const group = activeGroup();
    const enabled = group.mutable && !group.delivery && !group.pending_review && snapshot.remote_role !== "orchestrator";
    const dispatchedTo = group.dispatch_ai?.assignments?.[tid];
    const block = item.blocking && !item.blocking.resolved_at ? item.blocking : null;
    let actions = "";
    if (enabled && item.can_claim) {
      actions = btn("claim", tid);
    } else if (enabled && item.state === "EXECUTING" && item.claim?.expires_at * 1000 > Date.now()) {
      actions = btn("submit", tid) + `<span>领取世代 ${item.generation}</span>`;
    } else if (enabled && item.state === "PENDING_GOD") {
      actions = `<label class="exec-feedback">审批说明（打回必填）
        <textarea data-feedback="${esc(tid)}" maxlength="2000" rows="2">${esc(drafts.get(tid) || "")}</textarea></label>
        ${btn("approve", tid)}${btn("reject", tid, true)}`;
    } else if (enabled && item.state === "APPROVED" && (item.rigidity === "RIGID" || item.sampled)) {
      actions = btn("revoke", tid, true);
    }
    const waiting = item.depends_on.filter((dep) => group.items[dep].state !== "APPROVED");
    return `<article class="exec-item" data-state="${item.state}">
      <div class="exec-between">
        <div><p class="exec-id">${esc(tid)} · ${labels[item.discipline]}</p><h3>${esc(item.title)}</h3></div>
        <span class="exec-state">${labels[item.state]}</span>
      </div>
      <div class="exec-meta">
        <span>人类打回 ${item.god_reject_count} · 机器缺口 ${item.machine_gap_count}</span>
        ${dispatchedTo ? `<span>分派建议 ${esc(dispatchedTo)}</span>` : ""}
        ${item.round_rejects !== undefined ? `<span>第 ${item.reject_round || 1} 轮 · 本轮打回 ${item.round_rejects}</span>` : ""}
        <span>${item.rigidity === "RIGID" ? "人工验收" : item.rigidity === "SAMPLE"
          ? (item.sampled ? "抽中 · 人工验收" : "未抽中 · 硬检查") : "硬检查"}</span>
        <span>${artifact ? `v${artifact.version} · SHA <code title="${esc(artifact.sha256)}">${esc(artifact.sha256.slice(0, 12))}</code>` : "待首件提交"}</span>
        ${waiting.length ? `<span>等待 ${esc(waiting.join("、"))}</span>` : ""}
        ${item.capacity_wait?.length ? `<span class="exec-unrun">${esc(item.capacity_wait.join("、"))}</span>` : ""}
      </div>
      ${item.feedback ? `<p class="exec-note">审批反馈 · ${esc(item.feedback)}</p>` : ""}
      ${block ? `<div class="exec-block">
        <p><strong>三级警告 · 第 ${block.round} 轮</strong> · ${block.frozen_at ? "已冻结受影响下游" : `冻结时间 ${esc(new Date(block.freeze_due_at * 1000).toLocaleString())}`}</p>
        ${group.mutable ? `<label class="exec-feedback">处置说明<textarea data-review-field="disposition:${esc(tid)}" rows="2" maxlength="2000">${esc(drafts.get(`disposition:${tid}`) || "")}</textarea></label>
          <div class="exec-actions">${btn("retryround", tid)}${btn("abandongroup", tid, true)}</div>` : ""}
      </div>` : ""}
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
    return `${artifact.worker_model ? `<p class="exec-note">执行 AI · ${esc(artifact.producer)} · ${esc(artifact.worker_model)}</p>` : ""}
      <ul class="exec-evidence">${artifact.checks.map((check) =>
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
    const rejected = delivery?.status === "TECH_REJECTED";
    const position = rejected ? 0 : stages.indexOf(delivery?.status);
    let action;
    if (group.abandoned) {
      action = `<p class="exec-note">放弃说明 · ${esc(group.abandoned.reason)}</p>`;
    } else if (group.pending_review) {
      action = renderReview(group, "resolve");
    } else if (!candidate) {
      action = snapshot.remote_role === "orchestrator" ? '<p class="exec-note">等待执行端交付。收到文件后同步 E1/E8。</p>'
        : group.blockers.length
        ? `<p class="exec-note">合流等待 ${esc(group.blockers.join("、"))}</p>`
        : btn("candidate");
    } else if (!delivery) {
      action = btn("deliver") + renderReview(group, "rejectpackage");
    } else if (position === 0) {
      action = snapshot.remote_role === "execution" ? '<p class="exec-note">等待编排端技术接收。</p>' : btn("receive");
    } else if (position === 1) {
      action = snapshot.remote_role === "execution" ? '<p class="exec-note">等待编排端人工批准并生效。</p>'
        : btn("activate") + renderReview(group, "rejectmilestone");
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
        ${candidate.merge_ai ? `<p class="exec-note">合流 AI · ${esc(candidate.merge_ai.model)} · ${esc(candidate.merge_ai.summary)}</p>
          <p class="exec-note">${esc(candidate.merge_ai.order.join(" → "))}</p>` : ""}
      </div>` : ""}
      ${delivery?.integration_base ? `<dl class="exec-integration">
        <dt>工程基线</dt><dd><code class="exec-digest">${esc(delivery.integration_base)}</code></dd>
        <dt>候选提交</dt><dd><code class="exec-digest">${esc(delivery.candidate_commit)}</code></dd>
      </dl>` : ""}
      ${rejected ? `<p class="exec-error" role="alert"><strong>技术拒收 · ${esc(delivery.failure.code)}</strong>
        <br>${esc(delivery.failure.detail)}</p>` : ""}
      ${rejected && Object.keys(delivery.failure.evidence).length ? `<details class="exec-timeline" data-details="integration-failure">
        <summary>查看拒收证据</summary>
        <pre>${esc(JSON.stringify(delivery.failure.evidence, null, 2))}</pre>
      </details>` : ""}
      ${delivery?.verification ? `${rejected ? '<p class="exec-note">下列检查属于已失效的候选。</p>' : ""}<ul class="exec-evidence">${delivery.verification.map((check) =>
        `<li class="${check.result === "NOT_RUN" ? "exec-unrun" : ""}">${check.result === "PASS" ? "通过" : "未运行"} · ${esc(check.detail)}
          ${check.evidence ? `<details data-details="${esc(check.check_id)}"><summary>查看检查证据</summary>
            <pre>${esc(JSON.stringify(check.evidence, null, 2))}</pre></details>` : ""}</li>`).join("")}</ul>` : ""}
      <div class="exec-actions">${action}</div>
      ${group.machine_gap_count ? `<p class="exec-note">工程机器缺口 ${group.machine_gap_count}</p>` : ""}
      <details class="exec-timeline" data-details="dispatch-orders"><summary>判责记录</summary>
        ${group.dispatch_orders?.length ? `<ol>${group.dispatch_orders.slice(-8).reverse().map((entry) =>
          `<li>${esc(entry.action)} · ${esc(entry.task_id || entry.scope || "待定位")} · ${esc(entry.resolution_reason || entry.reason)}</li>`).join("")}</ol>` : '<p class="exec-note">任务包或里程碑打回后显示判责记录。</p>'}</details>
      </article>`;
  }

  function renderReview(group, action) {
    if (snapshot.remote_role) return "";
    const field = (name) => `${group.group_id}:${action}:${name}`;
    const option = (name, value, label) => `<option value="${esc(value)}" ${drafts.get(field(name)) === value ? "selected" : ""}>${esc(label)}</option>`;
    const pending = group.pending_review;
    return `<details class="exec-review" data-details="${action}">
      <summary>${pending ? `等待人工确认 · 模拟置信度 ${pending.confidence}` : actionLabels[action]}</summary>
      ${pending ? `<p class="exec-note">${esc(pending.reason)}</p>` : ""}
      <label>责任范围<select name="target" data-review-field="${esc(field("target"))}">
        ${option("target", "", "待定位")}
        ${Object.keys(group.candidate.items).map((id) => option("target", `item:${id}`, id)).join("")}
        ${option("target", "merge_itself", "任务内合流")}
        ${option("target", "orchestrator_merge", "编排集成")}
      </select></label>
      <label>证据<select name="evidence" data-review-field="${esc(field("evidence"))}">
        ${option("evidence", "", "无匹配证据")}
        ${Object.keys(group.evidence_catalog).map((ref) => option("evidence", ref, ref)).join("")}
      </select></label>
      <label class="exec-feedback">说明<textarea name="reason" data-review-field="${esc(field("reason"))}" rows="2" maxlength="2000">${esc(drafts.get(field("reason")) || "")}</textarea></label>
      ${btn(action, "", true)}
    </details>`;
  }

  function renderTimeline(events) {
    const eventNames = { group_dispatched: "派发执行组", candidate_ready: "生成合流候选",
      item_authorized: "授权子项领取", candidate_invalidated: "候选作废", task_package_delivered: "终验通过并交付",
      task_package_tech_result: "技术接收回执", project_review_result: "批准里程碑", release_delivery_revoked: "G4 封版退回",
      delay_warning: "分级延期警告", downstream_frozen: "下游冻结状态变化",
      god_disposition: "人工处置", dispatch_order: "判责单", orchestrator_notice: "编排处理通知" };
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
    const group = ["dispatch", "replan", "sync"].includes(action) ? null : activeGroup();
    const body = { spec_version: snapshot.spec_version };
    if (action === "dispatch") Object.assign(body, { ...(taskId ? { group_id: taskId } : {}), plan_revision: snapshot.plan.revision_seq });
    if (action === "replan") {
      const form = board.querySelector('[data-details="replan"]');
      if (!form) return;
      Object.assign(body, { plan_revision: snapshot.plan.revision_seq, graph_sha256: snapshot.plan.graph_sha256 });
      for (const name of ["kind", "operation", "upstream", "downstream"]) body[name] = form.querySelector(`[name="${name}"]`).value.trim();
    }
    if (group) Object.assign(body, { group_id: group.group_id, authorization_id: group.manifest.authorization_id });
    const item = group?.items[taskId];
    if (item && ["retryround", "abandongroup"].includes(action)) {
      Object.assign(body, { task_id: taskId, expected_revision: group.state_revision,
        block_id: item.blocking.block_id, reason: drafts.get(`disposition:${taskId}`) || "" });
      if (!body.reason.trim()) {
        error = "请填写处置说明。";
        render();
        return;
      }
      if (action === "abandongroup" && !window.confirm(`确认放弃 ${group.group_id}？必需下游将继续阻塞。`)) return;
    } else if (item) {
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
      if (action === "activate" || action === "rejectmilestone") Object.assign(body, {
        integration_commit: group.delivery.candidate_commit, integration_base: group.delivery.integration_base,
      });
      if (["rejectpackage", "rejectmilestone", "resolve"].includes(action)) {
        const form = board.querySelector(`[data-details="${action}"]`);
        const field = (name) => form?.querySelector(`[name="${name}"]`)?.value || "";
        const [scope, target] = field("target").split(":");
        Object.assign(body, { scope, target_task_id: target, evidence: field("evidence"), reason: field("reason") });
        if (action === "resolve") body.review_id = group.pending_review.review_id;
      }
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
      if (action === "sync") {
        notice = `同步完成 · 接收 ${data.received} · 确认 ${data.confirmed} · 待确认 ${data.pending}`;
        error = data.errors.map(({ file, reason }) => file ? `${file} · ${reason}` : reason).join(" · ");
        await refresh(true);
        return;
      }
      if (data.last_event_seq >= snapshot.last_event_seq) snapshot = data;
      if (action === "dispatch" && snapshot.groups[taskId]) selectedGroupId = taskId;
      drafts.delete(taskId);
      drafts.delete(`disposition:${taskId}`);
      if (group) for (const field of ["target", "evidence", "reason"]) drafts.delete(`${group.group_id}:${action}:${field}`);
      notice = data.replayed ? "操作已记录" : `${actionLabels[action]} · 已保存`;
      if (action === "activate" || action === "receive") void refreshSession();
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

  function saveDraft(event) {
    if (event.target.dataset.feedback) drafts.set(event.target.dataset.feedback, event.target.value);
    if (event.target.dataset.reviewField) drafts.set(event.target.dataset.reviewField, event.target.value);
  }
  board.addEventListener("input", saveDraft);
  board.addEventListener("change", saveDraft);
  board.addEventListener("submit", (event) => {
    if (!event.target.matches("[data-exec-filter]")) return;
    event.preventDefault();
    const fields = new FormData(event.target);
    discipline = fields.get("discipline");
    query = fields.get("query").trim();
    pendingOnly = fields.has("pending");
    render();
  });
  board.addEventListener("click", (event) => {
    const button = event.target.closest("[data-exec-action]");
    if (!button) return;
    const action = button.dataset.execAction;
    if (action === "openexecution") {
      notifyStudio("studio:switch-layer", { layer: "execution", project_id: selection.project });
    } else if (action === "jumpgroup") {
      board.querySelector(`[data-group-id="${CSS.escape(button.dataset.task)}"]`)?.scrollIntoView({ block: "center" });
    } else if (action === "g1") {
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
    } else if (action === "select") {
      selectedGroupId = button.dataset.task;
      render();
    } else {
      void apply(action, button.dataset.task);
    }
  });
  return { open, close, sync, refresh: () => refresh(true) };
})();
