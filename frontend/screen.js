const $ = (id) => document.getElementById(id);
const DISC = { tech: "基础工程", system: "程序", narrative: "叙事", art: "美术", audio: "音频" };
const STATE = {
  QUEUED: "排队", EXECUTING: "制作中", PENDING_GOD: "待人批", APPROVED: "已通过",
  SCREEN_REJECTED: "待修正", REJECTED_BY_GOD: "已退回", WAITING: "等授权", WAITING_DISPOSITION: "等裁决",
};
const GSTATE = {
  READY: "可派发", DISPATCHED: "已派发执行中", BLOCKED: "等待前置", WAITING_AUTHORIZATION: "等待编排层授权",
  DELIVERED: "已提交总合流器", TECH_ACCEPTED: "总合流验证通过", TECH_REJECTED: "总合流退回",
  MILESTONE_ACTIVE: "已合入总工程", FROZEN: "已冻结", ABANDONED: "已放弃",
};
const EVENT = {
  exec_status: "执行状态更新", part_completed: "子项完成", artifact_state_changed: "产物状态变化",
  item_authorized: "子项已授权领取", group_dispatched: "任务组已派发", candidate_ready: "合流候选已生成",
  task_package_delivered: "任务包已交付编排层", task_package_tech_result: "编排层技术验收结果",
  project_review_result: "项目评审结果", delivery_receipt: "生效回执", group_activated: "任务组已生效",
  total_package_submitted: "已提交总合流器", total_merge_verified: "总合流验证通过",
  total_merge_rejected: "总合流退回", total_package_merged: "已合入总工程",
  total_package_superseded: "改版替代", total_completion_declared: "已宣布全部交完",
  qa_final_completed: "终检完成", total_accepted: "总验收通过", total_rejected: "总验收打回",
};
const TSTATE = {
  COLLECTING: "收集小任务包", QA_FINAL_RUNNING: "终检中",
  AWAITING_TOTAL_ACCEPTANCE: "待总验收", RELEASED: "已发布", REWORK: "返工中",
};
const TCOUNT = [
  ["queued", "排队"], ["verifying", "合流验证中"], ["merged", "已合入"],
  ["rejected", "已退回"], ["suspended_req_defect", "需求缺陷挂起"],
  ["superseded", "已被改版替代"], ["dirty", "待复验"],
];
const GNAME = (g) => {
  if (!g) return "";
  if (g.includes("BOOTSTRAP")) return "基础工程组";
  if (g.includes("INTEG-RUNTIME")) return "运行时联调组";
  if (g.includes("M01-CORE")) return "模块一 · 核心";
  if (g.includes("M01-MEDIA")) return "模块一 · 视听";
  if (g.includes("M02-CORE")) return "模块二 · 核心";
  if (g.includes("M02-MEDIA")) return "模块二 · 视听";
  if (g.includes("M01")) return "第一模块组";
  if (g.includes("M02")) return "第二模块组";
  return g;
};
const esc = (s) => String(s ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));

let req = 0;
async function refresh() {
  const id = ++req;
  try {
    const raw = await (await fetch("api/projects")).json();
    const projects = Array.isArray(raw) ? raw : (raw.projects || []);
    if (id !== req) return;
    const cur = $("screen-project").value;
    $("screen-project").replaceChildren(...projects.map((p) => new Option(p, p)));
    if (projects.includes(cur)) $("screen-project").value = cur;
    const target = $("screen-project").value;
    if (!target) {
      $("screen-status").textContent = "当前没有已加载的项目。";
      return;
    }
    const snap = await (await fetch(`api/projects/${encodeURIComponent(target)}`)).json();
    if (id !== req) return;
    $("screen-version").textContent = `${snap.spec_version} · 计划 r${snap.plan_revision} · ${snap.worker_mode === "api" ? "实机 AI" : "Mock 仿真"} · 事件 #${snap.last_event_seq}`;
    const items = snap.groups.flatMap((g) => g.items.map((i) => ({ ...i, group_id: g.group_id })));
    const working = items.filter((i) => i.state === "EXECUTING");
    const pending = items.filter((i) => i.state === "PENDING_GOD");
    const auto = items.filter((i) => !i.human_review);
    const approved = items.filter((i) => i.state === "APPROVED");
    const stat = (v, l) => `<div class="stat"><b>${v}</b><span>${l}</span></div>`;
    $("stats").innerHTML =
      stat(`${approved.length} / ${items.length}`, "已通过 / 总任务")
      + stat(working.length, "正在制作")
      + stat(pending.length, "待人工审批")
      + stat(auto.filter((i) => i.state === "APPROVED").length, "自动校验已生效")
      + stat(items.filter((i) => ["QUEUED", "WAITING"].includes(i.state)).length, "排队 / 等授权");

    const row = (i, tag, cls) => {
      const meta = [i.task_id, DISC[String(i.discipline || "").toLowerCase()], GNAME(i.group_id)]
        .filter(Boolean)
        .join(" · ");
      return `<div class="row"><div><span>${esc(i.title || i.task_id)}</span><span class="row-meta">${esc(meta)}</span></div><span class="tag ${cls}">${tag}</span></div>`;
    };
    $("working").innerHTML = working.length ? working.map((i) => row(i, "制作中", "")).join("") : '<div class="empty">暂无正在制作的任务</div>';
    $("pending").innerHTML = pending.length ? pending.map((i) => row(i, i.sampled ? "抽查必批" : "刚性必批", "hot")).join("") : '<div class="empty">暂无待批，当前无需人工介入</div>';
    $("auto").innerHTML = auto.length ? auto.map((i) => row(i, i.state === "APPROVED" ? "已自动通过" : (STATE[i.state] || i.state), i.state === "APPROVED" ? "ok" : "dim")).join("") : '<div class="empty">无自动校验任务</div>';

    /* 总工程摘要：只读 screen_snapshot.integration 白名单子集 */
    let integEl = $("screen-integration");
    if (!integEl) {
      integEl = document.createElement("section");
      integEl.id = "screen-integration";
      integEl.className = "screen-card";
      $("stats").after(integEl);
    }
    const integ = snap.integration;
    if (integ) {
      const counts = integ.counts || {};
      const merged = Number(counts.merged || 0);
      const expTotal = Number(integ.expected_total || 0);
      const expMerged = Number(integ.expected_merged || 0);
      const inFlight = TCOUNT.reduce((s, [k]) => s + (k === "superseded" ? 0 : Number(counts[k] || 0)), 0);
      const pct = expTotal ? Math.min(100, Math.round((expMerged / expTotal) * 100)) : inFlight ? Math.round((merged / inFlight) * 100) : 0;
      const qa = integ.qa_final;
      integEl.innerHTML =
        `<h2><span>总工程进度 · ${esc(TSTATE[integ.state] || integ.state || "—")}</span><small>${expTotal ? `${expMerged} / ${expTotal} 组已合流` : `已合流 ${merged} 包`} · ${pct}%</small></h2>`
        + `<div class="bar is-ok"><i style="width:${pct}%"></i></div>`
        + `<div class="chips">${TCOUNT.map(([k, l]) => `<span class="chip ${k === "merged" && counts[k] ? "done" : ["rejected", "suspended_req_defect", "dirty"].includes(k) && counts[k] ? "pend" : ""}">${l} ${Number(counts[k] || 0)}</span>`).join("")}</div>`
        + (qa ? `<div class="sub" style="margin-top:10px">终检（QA-FINAL）：${qa.passed ? "通过" : "未通过"}${qa.verification_mode === "mock" ? " · Mock 证据（不可发布）" : " · 真实证据"}${qa.release_eligible ? " · 可发布" : ""}</div>` : "");
    } else {
      integEl.innerHTML = `<h2>总工程进度</h2><div class="empty">总合流器状态尚未接入</div>`;
    }

    $("screen-groups").innerHTML = snap.groups.map((g) => {
      const done = g.items.filter((i) => i.state === "APPROVED").length;
      const pct = g.items.length ? Math.round((done / g.items.length) * 100) : 0;
      const chips = g.items.map((i) => `<span class="chip ${i.state === "EXECUTING" ? "exec" : i.state === "PENDING_GOD" ? "pend" : i.state === "APPROVED" ? "done" : ""}">${esc(i.title || i.task_id)} · ${STATE[i.state] || i.state}</span>`).join("");
      return `<section class="screen-card"><h2><span>${esc(GNAME(g.group_id))}</span><small>${esc(g.group_id)}</small></h2><div class="sub">${GSTATE[g.status] || g.status}${g.depends_on?.length ? " · 前置 " + esc(g.depends_on.join("、")) : ""} · 已通过 ${done}/${g.items.length} (${pct}%)</div><div class="bar ${pct === 100 ? "is-ok" : ""}"><i style="width:${pct}%"></i></div><div class="chips">${chips}</div></section>`;
    }).join("");

    $("events").innerHTML = (snap.events || []).length
      ? snap.events.map((e) => `<div class="ev"><div><span class="ev-seq">#${e.seq ?? ""}</span><span>${esc(EVENT[e.type] || e.type || "")}</span>${e.task_id ? ` <span class="row-meta" style="display:inline;margin-left:6px">${esc(e.task_id)}</span>` : ""}</div><span class="ev-group">${esc(GNAME(e.group_id || ""))}</span></div>`).join("")
      : '<div class="empty">暂无动态</div>';
    $("screen-status").textContent = "";
  } catch (e) {
    if (id === req) $("screen-status").textContent = e.message;
  }
}

$("screen-project").addEventListener("change", refresh);
void refresh();
setInterval(refresh, 3000);
