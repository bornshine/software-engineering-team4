const executionBoard = (() => {
  const board = document.getElementById("execution-board");
  const status = document.getElementById("execution-status");
  const labels = {
    QUEUED: "待开始", EXECUTING: "制作中", SUBMITTED: "已提交", SCREENING: "审核中",
    SCREEN_REJECTED: "待修正", PENDING_GOD: "待你审核", APPROVED: "已通过", REJECTED_BY_GOD: "已退回",
    BLOCKED: "等待前置", FROZEN: "已暂停", WAITING_DISPOSITION: "待处理", ABANDONED: "已放弃",
    READY: "可开始", DISPATCHED: "进行中", OWNERSHIP_BLOCKED: "已由排程接管", WAITING_AUTHORIZATION: "等待前置完成",
    DELIVERED: "已提交交付", TECH_ACCEPTED: "检验通过", TECH_REJECTED: "检验未通过", MILESTONE_ACTIVE: "已交付完成",
    system: "程序", narrative: "叙事", art: "美术", audio: "音频",
  };
  const actionLabels = {
    dispatch: "开始本组制作", autorun: "✦ 一键执行并交付本组", claim: "开始制作", submit: "生成并提交", approve: "批准通过", reject: "退回修改",
    revoke: "撤销批准", candidate: "打包待交付", deliver: "确认交付",
    receive: "运行集成检查", activate: "确认完成生效",
    rejectpackage: "退回任务包", rejectmilestone: "退回重验", resolve: "确认处理",
    retryround: "开启新一轮", abandongroup: "放弃本组",
    replan: "保存依赖调整", sync: "同步状态",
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

  const selected = (project, version) => project
    ? { project, version: version || null, url: `/api/projects/${encodeURIComponent(project)}/execution` }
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
      status.textContent = notice || "";
    };
    connection.onerror = () => {
      if (stream !== connection) return;
      live = false;
      status.textContent = "状态同步重连中…";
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
      if (current !== selection || !visible || (current.version && data.spec_version !== current.version)) return;
      if (!current.version && data.spec_version) current.version = data.spec_version;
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
        emitL3Summary();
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

  function emitL3Summary() {
    if (!snapshot || typeof notifyStudio !== "function") return;
    let total = 0;
    let approved = 0;
    let pending = 0;
    for (const entry of snapshot.plan.groups || []) {
      total += entry.expected_items || 0;
      const g = snapshot.groups?.[entry.group_id];
      for (const row of g?.progress || []) {
        approved += row.approved || 0;
        pending += row.pending || 0;
      }
    }
    notifyStudio("studio:l3-state", {
      project_id: selection?.project || null,
      spec_version: snapshot.spec_version,
      worker_mode: snapshot.worker_mode,
      approved,
      total,
      pending,
      groups_count: Object.keys(snapshot.groups || {}).length,
    });
  }

  const btn = (action, task = "", muted = false) =>
    `<button type="button" class="${muted ? "quiet-btn btn-xs" : "primary-btn btn-xs"}" data-exec-action="${action}" data-task="${esc(task)}"
       ${busy || (!["dispatch", "sync", "autorun"].includes(action) && !activeGroup()?.mutable) ? "disabled" : ""}>${actionLabels[action]}</button>`;

  function reviewAge(queue) {
    const age = queue.oldest_seconds;
    if (age === null) return queue.count ? "历史待批年龄未记录" : "当前无待批件";
    const duration = age < 60 ? `${Math.floor(age)} 秒` : age < 3600 ? `${Math.floor(age / 60)} 分钟` : `${Math.floor(age / 3600)} 小时`;
    return `已记录最早等待 ${duration}${queue.unknown_age_count ? ` · ${queue.unknown_age_count} 件年龄未记录` : ""}`;
  }

  function renderCapacity() {
    const { budget } = snapshot.capacity;
    return budget.blocked ? `<div class="exec-error" role="alert">${esc(budget.reason)}</div>` : "";
  }

  function renderPlan() {
    const { plan } = snapshot;
    const intro = snapshot.remote_role !== "execution" && {
      tech_task: ["请先在「制作排程」完成基础工程搭建。", "wave", "启动工程搭建"],
      resume: ["当前制作已暂停。", "resume", "继续制作"],
      project_gate: ["请先在「制作排程」确认技术方案。", "g1", "前往确认"],
    }[snapshot.dispatch_blocker];
    return `<section class="exec-plan" aria-label="产出分组">
      <div class="exec-between">
        <h2>产出分组</h2>
        <div style="display:flex; gap:8px; align-items:center;">
          ${intro && !plan.error ? `<button class="btn btn-sm" type="button" data-exec-action="${intro[1]}">${intro[2]}</button>` : ""}
          ${snapshot.worker_mode === "api" && snapshot.can_dispatch ? btn("dispatch") : ""}
        </div>
      </div>
      ${plan.error ? `<p class="exec-error" role="alert">${esc(plan.error)}</p>` : ""}
      ${!plan.groups.length ? `<p class="exec-note">${esc(intro?.[0] || "当前项目暂无待验收的产出分组，请先在制作排程确认并启动。")}</p>` : ""}
      <div class="exec-group-list">${plan.groups.map((entry) => `<article class="exec-group" data-group-id="${esc(entry.group_id)}"
        data-group-state="${esc(entry.status)}">
        <div class="exec-between"><strong class="exec-id">${esc(entry.group_id)}</strong><span>${esc(labels[entry.status] || entry.status)}</span></div>
        <p>包含 ${entry.task_ids.length} 项产出任务</p>
        ${entry.blockers.length ? `<p class="exec-unrun">等待前置分组完成：${esc(entry.blockers.join("、"))}</p>` : ""}
        ${entry.can_dispatch ? btn("dispatch", entry.group_id) : ""}
        ${snapshot.groups[entry.group_id] && snapshot.groups[entry.group_id].mutable && !snapshot.groups[entry.group_id].delivery ? btn("autorun", entry.group_id) : ""}
        ${snapshot.groups[entry.group_id] ? `<button class="quiet-btn btn-xs" type="button" data-exec-action="select"
          data-task="${esc(entry.group_id)}" aria-pressed="${entry.group_id === selectedGroupId}">查看产出</button>` : ""}
      </article>`).join("")}</div>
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
    return `<section class="exec-overview"><h2>产出验收总览</h2><dl class="exec-rollup">
      <div><dt>已通过 / 总计</dt><dd>${totals.approved} / ${totals.total}</dd></div>
      <div><dt>待你审核</dt><dd>${totals.pending}</dd></div><div><dt>待产出</dt><dd>${totals.missing}</dd></div>
      </dl></section>`;
  }

  function render() {
    clearTimeout(leaseTimer);
    status.textContent = busy ? "正在处理…" : notice || "";
    const openDetails = new Set([...board.querySelectorAll("details[open]")].map((d) => d.dataset.details));
    const errorBox = error ? `<div class="exec-error" role="alert">${esc(error)}
      <button type="button" class="btn btn-sm" data-exec-action="refresh">重试</button></div>` : "";
    if (!snapshot) {
      board.innerHTML = errorBox || `<div class="exec-empty">${selection ? "正在加载产出内容…" : "请选择项目。"}</div>`;
      return;
    }
    if (!activeGroup()) selectedGroupId = Object.keys(snapshot.groups)[0] || null;
    const group = activeGroup();
    if (EXECUTION_SUMMARY) {
      board.innerHTML = `${errorBox}${overview()}<div class="exec-plan"><button class="btn btn-emerald" data-exec-action="openexecution">进入产出验收</button>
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
          <p class="exec-id">${esc(group.group_id)} · ${esc(snapshot.spec_version)}</p>
          <h1>当前分组产出</h1>
        </div>
        <dl class="exec-rollup">
          <div><dt>已通过 / 总计</dt><dd>${totals.approved} <small>/ ${totals.total}</small></dd></div>
          <div><dt>待你审核</dt><dd>${totals.pending}</dd></div>
          <div><dt>待产出</dt><dd>${totals.missing}</dd></div>
        </dl>
      </section>
      ${group.mutable ? "" : `<p class="exec-note">${group.abandoned ? "本组已放弃。" : "本组已完成，当前仅供查看。"}</p>`}
      <div class="exec-disciplines">${group.progress.map(renderProgress).join("")}</div>
      <form class="exec-tools" data-exec-filter>
        <label>分工 <select name="discipline"><option value="">全部</option>${[...new Set(snapshot.plan.groups.flatMap((entry) => entry.disciplines_present || []))]
          .map((id) => `<option value="${esc(id)}" ${id === discipline ? "selected" : ""}>${labels[id]}</option>`).join("")}</select></label>
        <label>搜索 <input name="query" value="${esc(query)}" placeholder="任务编号或名称"></label>
        <label><input name="pending" type="checkbox" ${pendingOnly ? "checked" : ""}> 仅看待审核</label>
        <button class="btn btn-sm" type="submit">筛选</button>
      </form>
      ${filtered ? `<div class="exec-tools" aria-label="筛选结果">${Object.values(snapshot.groups).filter((row) => Object.values(row.items).some(matches))
        .map((row) => `<button class="btn btn-sm" data-exec-action="select" data-task="${esc(row.group_id)}">${esc(row.group_id)} · ${Object.values(row.items).filter(matches).length} 项</button>`).join("") || "没有匹配的产出项。"}</div>` : ""}
      <div class="exec-layout">
        <section aria-labelledby="execution-items-title">
          <h2 id="execution-items-title">产出内容与审核</h2>
          ${items.map(renderItem).join("") || '<p class="exec-note">当前分组没有匹配的产出项。</p>'}
        </section>
        <section aria-labelledby="execution-delivery-title">
          <h2 id="execution-delivery-title">打包交付</h2>
          ${renderDelivery(group)}
        </section>
      </div>`;
    for (const detail of board.querySelectorAll("details")) {
      detail.open = detail.dataset.details === "resolve" || openDetails.has(detail.dataset.details);
    }
  }

  function renderProgress(row) {
    return `<article class="exec-discipline">
      <div class="exec-between"><strong>${labels[row.discipline]}</strong><span>${row.approved} / ${row.total} 已通过</span></div>
      <progress aria-label="${labels[row.discipline]}进度" max="${row.total}" value="${row.approved}"></progress>
      <p>待审核 ${row.pending} · 制作中 ${row.executing} · 待产出 ${row.missing}</p>
      </article>`;
  }

  function renderItem(item) {
    const tid = item.task_id;
    const artifact = item.artifact;
    const group = activeGroup();
    const enabled = group.mutable && !group.delivery && !group.pending_review && snapshot.remote_role !== "orchestrator";
    const block = item.blocking && !item.blocking.resolved_at ? item.blocking : null;
    let actions = "";
    if (enabled && item.can_claim) {
      actions = btn("claim", tid);
    } else if (enabled && item.state === "EXECUTING" && item.claim?.expires_at * 1000 > Date.now()) {
      actions = btn("submit", tid);
    } else if (enabled && item.state === "PENDING_GOD") {
      actions = `<label class="exec-feedback">审核意见（退回修改时必填）
        <textarea data-feedback="${esc(tid)}" maxlength="2000" rows="2">${esc(drafts.get(tid) || "")}</textarea></label>
        ${btn("approve", tid)}${btn("reject", tid, true)}`;
    } else if (enabled && item.state === "APPROVED" && (item.rigidity === "RIGID" || item.sampled)) {
      actions = btn("revoke", tid, true);
    }
    const waiting = item.depends_on.filter((dep) => group.items[dep].state !== "APPROVED");
    return `<article class="exec-item" data-state="${item.state}">
      <div class="exec-between">
        <div><p class="exec-id">${labels[item.discipline]} · ${esc(tid)}</p><h3>${esc(item.title)}</h3></div>
        <span class="exec-state">${labels[item.state] || item.state}</span>
      </div>
      <div class="exec-meta">
        <span>${artifact ? `第 ${artifact.version} 版` : "尚未生成"}</span>
        <span>${item.rigidity === "RIGID" ? "需人工审核" : "自动校验"}</span>
        ${waiting.length ? `<span>等待前置：${esc(waiting.join("、"))}</span>` : ""}
      </div>
      ${item.feedback ? `<p class="exec-note">修改意见：${esc(item.feedback)}</p>` : ""}
      ${block ? `<div class="exec-block">
        <p><strong>多次返工待处理</strong></p>
        ${group.mutable ? `<label class="exec-feedback">处理说明<textarea data-review-field="disposition:${esc(tid)}" rows="2" maxlength="2000">${esc(drafts.get(`disposition:${tid}`) || "")}</textarea></label>
          <div class="exec-actions">${btn("retryround", tid)}${btn("abandongroup", tid, true)}</div>` : ""}
      </div>` : ""}
      <details data-details="${esc(tid)}"><summary>查看验收要求与产出内容</summary>
        <ul class="exec-evidence">${item.acceptance_criteria.map((ac) =>
          `<li>${esc(ac.text)}</li>`).join("")}</ul>
        ${artifact ? renderEvidence(artifact) : ""}
      </details>
      ${actions ? `<div class="exec-actions">${actions}</div>` : ""}
    </article>`;
  }

  function renderEvidence(artifact) {
    return `<ul class="exec-evidence">${artifact.checks.map((check) =>
      `<li><strong>${check.result === "PASS" ? "✓ 通过" : "✕ 未通过"}</strong> · ${esc(check.detail)}
        ${check.evidence.failed_checks?.map((failure) => `<div>${esc(failure)}</div>`).join("") || ""}
      </li>`).join("")}</ul>
      ${artifact.files.map((file) => `<details data-details="${esc(file.path)}"><summary>${esc(file.path)}</summary>
        <pre>${esc(file.preview)}</pre></details>`).join("")}`;
  }

  function renderDelivery(group) {
    const { candidate, delivery } = group;
    const stages = ["DELIVERED", "TECH_ACCEPTED", "MILESTONE_ACTIVE"];
    const rejected = delivery?.status === "TECH_REJECTED";
    const position = rejected ? 0 : stages.indexOf(delivery?.status);
    let action;
    if (group.abandoned) {
      action = `<p class="exec-note">已放弃说明：${esc(group.abandoned.reason)}</p>`;
    } else if (group.pending_review) {
      action = renderReview(group, "resolve");
    } else if (!candidate) {
      action = snapshot.remote_role === "orchestrator" ? '<p class="exec-note">等待当前分组完成打包交付。</p>'
        : group.blockers.length
        ? `<p class="exec-note">等待完成前置项：${esc(group.blockers.join("、"))}</p>`
        : btn("candidate");
    } else if (!delivery) {
      action = btn("deliver") + renderReview(group, "rejectpackage");
    } else if (position === 0) {
      action = snapshot.remote_role === "execution" ? '<p class="exec-note">等待确认接收产出包。</p>' : btn("receive");
    } else if (position === 1) {
      action = snapshot.remote_role === "execution" ? '<p class="exec-note">等待最终批准生效。</p>'
        : btn("activate") + renderReview(group, "rejectmilestone");
    } else {
      action = `<p class="exec-note">已批准生效 · ${esc(delivery.milestone_id)}</p>`;
    }
    return `<article class="exec-package">
      <ol class="exec-stages">${stages.map((stage, i) =>
        `<li class="${i <= position ? "done" : ""}"><span>${labels[stage]}</span><small>${i <= position ? "完成" : "待完成"}</small></li>`).join("")}</ol>
      ${candidate ? `<div class="exec-candidate">
        <strong>待交付产出包</strong>
        <ul class="exec-evidence">${Object.entries(candidate.items).map(([key, value]) =>
          `<li><code>${esc(key)}</code> <span>第 ${value.artifact_version} 版 · ${Object.keys(value.files).length} 个文件</span></li>`).join("")}</ul>
        ${candidate.merge_ai?.summary ? `<p class="exec-note">整合摘要：${esc(candidate.merge_ai.summary)}</p>` : ""}
      </div>` : ""}
      ${rejected ? `<p class="exec-error" role="alert"><strong>接收未通过</strong>
        <br>${esc(delivery.failure.detail)}</p>` : ""}
      ${rejected && Object.keys(delivery.failure.evidence).length ? `<details class="exec-timeline" data-details="integration-failure">
        <summary>查看未通过详情</summary>
        <pre>${esc(JSON.stringify(delivery.failure.evidence, null, 2))}</pre>
      </details>` : ""}
      ${delivery?.verification ? `${rejected ? '<p class="exec-note">以下记录属于此前未通过的交付包。</p>' : ""}<ul class="exec-evidence">${delivery.verification.map((check) =>
        `<li class="${check.result === "NOT_RUN" ? "exec-unrun" : ""}">${check.result === "PASS" ? "✓ 通过" : "未运行"} · ${esc(check.detail)}
          ${check.evidence ? `<details data-details="${esc(check.check_id)}"><summary>查看详情</summary>
            <pre>${esc(JSON.stringify(check.evidence, null, 2))}</pre></details>` : ""}</li>`).join("")}</ul>` : ""}
      <div class="exec-actions">${action}</div>
      ${group.dispatch_orders?.length ? `<details class="exec-timeline" data-details="dispatch-orders"><summary>退回与处理记录</summary>
        <ol>${group.dispatch_orders.slice(-8).reverse().map((entry) =>
          `<li>${esc(entry.task_id || entry.scope || "待定位")} · ${esc(entry.resolution_reason || entry.reason)}</li>`).join("")}</ol></details>` : ""}
      </article>`;
  }

  function renderReview(group, action) {
    if (snapshot.remote_role) return "";
    const field = (name) => `${group.group_id}:${action}:${name}`;
    const option = (name, value, label) => `<option value="${esc(value)}" ${drafts.get(field(name)) === value ? "selected" : ""}>${esc(label)}</option>`;
    const pending = group.pending_review;
    return `<details class="exec-review" data-details="${action}">
      <summary>${pending ? "等待人工确认" : actionLabels[action]}</summary>
      ${pending ? `<p class="exec-note">${esc(pending.reason)}</p>` : ""}
      <label>涉及范围<select name="target" data-review-field="${esc(field("target"))}">
        ${option("target", "", "待定位")}
        ${Object.keys(group.candidate.items).map((id) => option("target", `item:${id}`, id)).join("")}
        ${option("target", "merge_itself", "包内整合")}
        ${option("target", "orchestrator_merge", "跨组集成")}
      </select></label>
      <label>参考记录<select name="evidence" data-review-field="${esc(field("evidence"))}">
        ${option("evidence", "", "无")}
        ${Object.keys(group.evidence_catalog).map((ref) => option("evidence", ref, ref)).join("")}
      </select></label>
      <label class="exec-feedback">修改说明<textarea name="reason" data-review-field="${esc(field("reason"))}" rows="2" maxlength="2000">${esc(drafts.get(field("reason")) || "")}</textarea></label>
      ${btn(action, "", true)}
    </details>`;
  }

  function renderTimeline(events) {
    const eventNames = { group_dispatched: "已开启分组制作", candidate_ready: "已生成待交付包",
      item_authorized: "开始制作子项", candidate_invalidated: "旧交付包已作废", task_package_delivered: "已提交交付包",
      task_package_tech_result: "已完成接收检查", project_review_result: "已批准里程碑", release_delivery_revoked: "已退回修改",
      delay_warning: "进度延期提醒", downstream_frozen: "下游状态更新",
      god_disposition: "人工处理", dispatch_order: "返工记录", orchestrator_notice: "进度同步通知" };
    const shown = events.filter((event) => event.event_type !== "part_completed").slice(0, 8);
    return `<details class="exec-timeline" data-details="timeline"><summary>最近动态</summary><ol>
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
        error = "请先填写修改意见。";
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
      if (EXECUTION_ENTRY && IN_STUDIO) {
        notifyStudio("studio:switch-layer", { layer: "orchestrator", project_id: selection.project });
      } else {
        document.querySelector('[data-tab="dag"]').click();
        document.querySelector('[data-side="gates"]').click();
      }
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
    } else if (action === "autorun") {
      if (busy || !selection) return;
      busy = true;
      error = "";
      notice = "正在自动执行当前产出组并打包交付…";
      render();
      void apiPost(`${selection.url}/autorun`, {
        group_id: button.dataset.task || selectedGroupId || undefined,
        approve_pending: true,
      })
        .then((res) => {
          if (res.snapshot) snapshot = res.snapshot;
          notice = res.delivered
            ? `已完成 ${res.group_id} 自动产出并交付给第二层编排验收！`
            : `已推进 ${res.steps?.length || 0} 步执行操作`;
          emitL3Summary();
        })
        .catch((err) => {
          error = err.message;
        })
        .finally(() => {
          busy = false;
          render();
        });
    } else if (action === "select") {
      selectedGroupId = button.dataset.task;
      render();
    } else {
      void apply(action, button.dataset.task);
    }
  });
  return { open, close, sync, refresh: () => refresh(true) };
})();
