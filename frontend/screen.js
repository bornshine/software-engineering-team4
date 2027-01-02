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
  seam_verify_passed: "接缝核验通过", seam_verify_failed: "接缝核验失败",
  seam_rework_limit_reached: "接缝返工达上限", autorun_retries_reset: "已重置自动重试计数",
  baseline_rebound: "已重绑基线", criteria_change_request: "已提交验收标准变更",
  version_restored: "已回退历史版本",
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
  const m = String(g).match(/(?:^|[-_])(M\d+)(?:-(CORE|MEDIA|AUDIO|ART|SYS|NAR))?/i);
  if (m) {
    const suffixMap = { CORE: "核心", MEDIA: "视听", AUDIO: "音频", ART: "美术", SYS: "程序", NAR: "叙事" };
    const suf = m[2] ? ` · ${suffixMap[m[2].toUpperCase()] || m[2]}` : "";
    return `模块 ${m[1].toUpperCase()}${suf}`;
  }
  return g;
};
const WORKER_MODE_ZH = (mode) => {
  const m = String(mode || "").toLowerCase();
  if (m === "api" || m === "live") return "实机 AI";
  if (m === "cli") return "本地 CLI";
  if (m === "mock") return "Mock 仿真";
  return mode || "未知";
};
const esc = (s) => String(s ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));

const _urlParams = new URLSearchParams(window.location.search || "");
const _preferredProject = (_urlParams.get("project") || "").trim();
const _embedMode = _urlParams.get("embed") === "1";
if (_embedMode && document.body) {
  document.documentElement.classList.add("is-embed");
  const mainEl = document.querySelector("main");
  if (mainEl) mainEl.style.padding = "10px 12px 18px";
  const hdr = document.querySelector("header.screen-header");
  if (hdr) hdr.style.padding = "10px 14px";
}

let req = 0;
let _appliedPreferred = false;
async function refresh() {
  const id = ++req;
  try {
    const raw = await (await fetch("api/projects")).json();
    const projectItems = Array.isArray(raw?.project_items)
      ? raw.project_items
      : (Array.isArray(raw) ? raw : (raw.projects || [])).map((p) =>
          typeof p === "string"
            ? { project_id: p, project_name: p }
            : { project_id: p.project_id, project_name: p.project_name || p.project_id }
        );
    const projects = projectItems.map((p) => p.project_id);
    if (id !== req) return;
    const cur = $("screen-project").value;
    $("screen-project").replaceChildren(
      ...projectItems.map((p) => {
        const opt = new Option(p.project_name || p.project_id, p.project_id);
        opt.title = `项目标识：${p.project_id}`;
        return opt;
      })
    );
    if (!_appliedPreferred && _preferredProject && projects.includes(_preferredProject)) {
      $("screen-project").value = _preferredProject;
      _appliedPreferred = true;
    } else if (projects.includes(cur)) {
      $("screen-project").value = cur;
    }
    const target = $("screen-project").value;
    if (!target) {
      $("screen-status").textContent = "当前没有已加载的项目。";
      return;
    }
    const snap = await (await fetch(`api/projects/${encodeURIComponent(target)}`)).json();
    if (id !== req) return;
    $("screen-version").textContent = `${snap.spec_version} · 计划 r${snap.plan_revision} · ${WORKER_MODE_ZH(snap.worker_mode)} · 事件 #${snap.last_event_seq}`;
    const items = snap.groups.flatMap((g) => g.items.map((i) => ({ ...i, group_id: g.group_id })));
    const working = items.filter((i) => i.state === "EXECUTING");
    const pending = items.filter((i) => i.state === "PENDING_GOD");
    const auto = items.filter((i) => !i.human_review);
    const approved = items.filter((i) => i.state === "APPROVED");
    const activeAutoruns = Array.isArray(snap.active_autoruns) ? snap.active_autoruns : [];
    const verifyingCnt = Number(snap.integration?.counts?.verifying || 0);
    const integState = String(snap.integration?.state || "").toUpperCase();
    const hasBackendStage = Boolean(
      working.length === 0 && (activeAutoruns.length > 0 || verifyingCnt > 0 || integState === "QA_FINAL_RUNNING" || snap.busy)
    );
    const workingStatVal = working.length > 0
      ? working.length
      : (hasBackendStage ? (verifyingCnt || activeAutoruns.length || 1) : 0);
    const workingStatLabel = working.length > 0
      ? "正在制作"
      : (verifyingCnt > 0
          ? "合流验证中"
          : (integState === "QA_FINAL_RUNNING" ? "终检验收中" : (hasBackendStage ? "后台推进中" : "正在制作")));
    const stat = (v, l) => `<div class="stat"><b>${v}</b><span>${l}</span></div>`;
    $("stats").innerHTML =
      stat(`${approved.length} / ${items.length}`, "已通过 / 总任务")
      + stat(workingStatVal, workingStatLabel)
      + stat(pending.length, "待人工审批")
      + stat(auto.filter((i) => i.state === "APPROVED").length, "自动校验已生效")
      + stat(items.filter((i) => ["QUEUED", "WAITING"].includes(i.state)).length, "排队 / 等授权");

    const formatSec = (sec) => {
      const s = Math.max(1, Math.floor(Number(sec || 0)));
      if (s < 60) return `${s}s`;
      const m = Math.floor(s / 60);
      const r = s % 60;
      return `${m}m${r < 10 ? "0" : ""}${r}s`;
    };
    const row = (i, tag, cls) => {
      const meta = [i.task_id, DISC[String(i.discipline || "").toLowerCase()], GNAME(i.group_id)]
        .filter(Boolean)
        .join(" · ");
      return `<div class="row"><div><span>${esc(i.title || i.task_id)}</span><span class="row-meta">${esc(meta)}</span></div><span class="tag ${cls}">${tag}</span></div>`;
    };
    const stageRow = (title, meta, tag) =>
      `<div class="row"><div><span>${esc(title)}</span>${meta ? `<span class="row-meta">${esc(meta)}</span>` : ""}</div><span class="tag">${esc(tag)}</span></div>`;
    let workingHtml = "";
    if (working.length) {
      workingHtml = working.map((i) => row(i, "制作中", "")).join("");
    } else if (hasBackendStage) {
      const rows = [];
      for (const ar of activeAutoruns) {
        if (!ar || typeof ar !== "object") continue;
        const title = String(ar.current_task_title || ar.label || "后台自动推进中").trim();
        const metaParts = [
          ar.stage_label ? String(ar.stage_label).trim() : "",
          GNAME(ar.current_group_id || ar.group_id || ""),
          typeof ar.elapsed_sec === "number" && ar.elapsed_sec >= 1 ? `已运行 ${formatSec(ar.elapsed_sec)}` : "",
        ].filter(Boolean);
        rows.push(stageRow(title, metaParts.join(" · "), ar.action === "run_qa_final" ? "终检中" : "推进中"));
      }
      if (!rows.length && verifyingCnt > 0) {
        rows.push(stageRow("总合流器正在验证并合入任务包", `${verifyingCnt} 个任务包构建冒烟与接缝核验中`, "合流验证中"));
      }
      if (!rows.length && integState === "QA_FINAL_RUNNING") {
        rows.push(stageRow("终检（QA-FINAL）运行中", "正在执行构建冒烟与独立总 QA 终审", "终检中"));
      }
      if (!rows.length) {
        rows.push(stageRow("后台自动推进任务中", "正在调度下一子项与校验", "推进中"));
      }
      workingHtml = rows.join("");
    } else {
      workingHtml = '<div class="empty">暂无正在制作的任务</div>';
    }
    $("working").innerHTML = workingHtml;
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
      const taskPct = items.length ? Math.round((approved.length / items.length) * 100) : 0;
      const pct = expTotal ? Math.min(100, Math.round((expMerged / expTotal) * 100)) : taskPct;
      const qa = integ.qa_final;
      const seamList = Array.isArray(integ.seam_receipts) ? integ.seam_receipts : [];
      const seamPass = seamList.filter((r) => String(r.status || "").toUpperCase() === "PASS").length;
      const seamFail = seamList.filter((r) => ["FAIL", "FAILED"].includes(String(r.status || "").toUpperCase())).length;
      const qaModeText = !qa
        ? ""
        : qa.verification_mode === "real"
          ? (qa.release_eligible ? "真实证据 · 可发布" : "真实证据 · 不可发布")
          : qa.verification_mode === "mock"
            ? "Mock 证据（不可发布）"
            : "模式未知（不可发布）";
      const qaVerdictText = qa?.verdict === "NO_VERDICT"
        ? "未裁定 (NO_VERDICT)"
        : qa?.passed ? "通过" : "未通过";
      integEl.innerHTML =
        `<h2><span>总工程进度 · ${esc(TSTATE[integ.state] || integ.state || "—")}</span><small>${expTotal ? `${expMerged} / ${expTotal} 组已合流` : `已完成 ${approved.length} / ${items.length} 任务（已合流 ${merged} 组）`} · ${pct}%</small></h2>`
        + `<div class="bar is-ok"><i style="width:${pct}%"></i></div>`
        + `<div class="chips">${TCOUNT.map(([k, l]) => `<span class="chip ${k === "merged" && counts[k] ? "done" : ["rejected", "suspended_req_defect", "dirty"].includes(k) && counts[k] ? "pend" : ""}">${l} ${Number(counts[k] || 0)}</span>`).join("")}${seamList.length ? `<span class="chip ${seamFail ? "pend" : "done"}">接缝回执 ${seamPass}/${seamList.length}${seamFail ? `（失败 ${seamFail}）` : ""}</span>` : ""}</div>`
        + (qa ? `<div class="sub" style="margin-top:10px">终检（QA-FINAL）：${esc(qaVerdictText)} · ${esc(qaModeText)}${qa.stale ? " · 已过期" : ""}</div>` : "");
    } else {
      integEl.innerHTML = `<h2>总工程进度</h2><div class="empty">总合流器状态尚未接入</div>`;
    }

    $("screen-groups").innerHTML = snap.groups.map((g) => {
      const done = g.items.filter((i) => i.state === "APPROVED").length;
      const pct = g.items.length ? Math.round((done / g.items.length) * 100) : 0;
      const chips = g.items.map((i) => `<span class="chip ${i.state === "EXECUTING" ? "exec" : i.state === "PENDING_GOD" ? "pend" : i.state === "APPROVED" ? "done" : ""}">${esc(i.title || i.task_id)} · ${STATE[i.state] || i.state}</span>`).join("");
      return `<section class="screen-card"><h2><span>${esc(GNAME(g.group_id))}</span><small>${esc(g.group_id)}</small></h2><div class="sub">${GSTATE[g.status] || g.status}${g.depends_on?.length ? " · 前置 " + esc(g.depends_on.join("、")) : ""} · 已通过 ${done}/${g.items.length} (${pct}%)</div><div class="bar ${pct === 100 ? "is-ok" : ""}"><i style="width:${pct}%"></i></div><div class="chips">${chips}</div></section>`;
    }).join("");

    const meaningfulEvents = (snap.events || []).filter((e) => e && e.type !== "exec_status");
    $("events").innerHTML = meaningfulEvents.length
      ? meaningfulEvents.map((e) => `<div class="ev"><div><span class="ev-seq">#${e.seq ?? ""}</span><span>${esc(EVENT[e.type] || e.type || "")}</span>${e.task_id ? ` <span class="row-meta" style="display:inline;margin-left:6px">${esc(e.task_id)}</span>` : ""}</div><span class="ev-group">${esc(GNAME(e.group_id || ""))}</span></div>`).join("")
      : '<div class="empty">暂无动态</div>';
    $("screen-status").textContent = "";
  } catch (e) {
    if (id === req) $("screen-status").textContent = e.message;
  }
}

$("screen-project").addEventListener("change", refresh);
void refresh();
setInterval(refresh, 3000);
