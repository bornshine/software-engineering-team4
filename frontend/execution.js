const executionBoard = (() => {
  const board = document.getElementById("execution-board");
  const status = document.getElementById("execution-status");
  const labels = {
    QUEUED: "待开始", EXECUTING: "制作中", SUBMITTED: "已提交", SCREENING: "审核中",
    SCREEN_REJECTED: "待修正", PENDING_GOD: "待你审核", APPROVED: "已通过", REJECTED_BY_GOD: "已退回",
    BLOCKED: "等待前置", FROZEN: "已暂停", WAITING_DISPOSITION: "待处理", ABANDONED: "已放弃",
    READY: "可开始", DISPATCHED: "执行中", OWNERSHIP_BLOCKED: "已由排程接管", WAITING_AUTHORIZATION: "等待编排授权",
    DELIVERED: "已提交总合流器", TECH_ACCEPTED: "总合流验证通过", TECH_REJECTED: "总合流退回", MILESTONE_ACTIVE: "已合入总工程",
    tech: "基础工程", system: "程序系统", narrative: "剧情叙事", art: "2D 美术", audio: "音频声景",
  };
  const DISC_SUIT = { tech: "★", system: "⬡", narrative: "✦", art: "◈", audio: "♪" };
  const actionLabels = {
    dispatch: "开始本组制作", autorunreview: "▸ 运行生产（画面/音频停在人工检验）", autorun_rework: "↻ 自动返工重修", autorun: "✦ 自动通过并提交总合流器",
    autorun_wave: "⚡ 并行推进本波", autorun_chain: "⛓ 链式自动推进（跨组）", claim: "认领制作", submit: "生成并提交", approve: "✓ 批准通过", reject: "✕ 退回修改",
    revoke: "撤销批准", candidate: "打包待交付", deliver: "提交总合流器",
    receive: "提交总合流器", activate: "确认合入总工程",
    declare_complete: "宣布全部交完", run_qa_final: "运行终检",
    accept_total: "总验收通过", reject_total: "总验收打回",
    set_expected_groups: "保存总任务清单",
    sync_l2_rework: "↻ 同步编排层并重派返工授权",
    rejectpackage: "退回任务包", rejectmilestone: "退回重验", resolve: "确认处理",
    retryround: "开启新一轮", abandongroup: "放弃本组",
    rebind_baseline: "确认重绑基线", reset_autorun_retries: "重置自动重试计数",
    reset_retries_and_run: "重置自动重试并继续运行", open_worktable: "展开工作台详情",
    restore_version: "回退历史版本", criteria_change_request: "提交验收标准变更 (CCR)",
    dead_letters: "检查死信箱", replay_dead_letter: "重放死信",
    replan: "保存依赖调整", sync: "同步通道",
    resume_execution: "▶ 恢复执行",
  };
  /* 总合流器（snapshot.integration，契约 se_contracts/integration.py） */
  const TOTAL_STATE_LABELS = {
    COLLECTING: "收集小任务包", QA_FINAL_RUNNING: "终检中",
    AWAITING_TOTAL_ACCEPTANCE: "待总验收", RELEASED: "已发布", REWORK: "返工中",
  };
  const TOTAL_PACKAGE_LABELS = {
    QUEUED: "排队", VERIFYING: "合流验证中", MERGED: "已合入", REJECTED: "已退回",
    SUSPENDED_REQ_DEFECT: "需求缺陷挂起", SUPERSEDED: "已被改版替代", DIRTY: "待复验",
  };
  const TOTAL_COUNT_KEYS = [
    ["queued", "QUEUED"], ["verifying", "VERIFYING"], ["merged", "MERGED"],
    ["rejected", "REJECTED"], ["suspended_req_defect", "SUSPENDED_REQ_DEFECT"],
    ["superseded", "SUPERSEDED"], ["dirty", "DIRTY"],
  ];
  /* 总工程级 command：不带 group/revision，body 只带冻结字段（+spec_version/command_id 通道字段） */
  const TOTAL_ACTIONS = ["declare_complete", "run_qa_final", "accept_total", "reject_total", "set_expected_groups"];
  let visible = false;
  let selection;
  let snapshot;
  let aiRoster = null;
  let aiSettingsMeta = null;
  let deadLettersList = null;
  let recentEvents = [];
  let lastAuxEventSeq = 0;
  let stream;
  let studioLayerActive = (() => {
    if (typeof window === "undefined" || window.parent === window) return true;
    try {
      return Boolean(window.frameElement?.classList?.contains("active"));
    } catch {
      return true;
    }
  })();
  let selectedGroupId;
  let pendingFocusGroupId = "";
  let pendingOpenWorktable = false;
  let live = false;
  let busy = false;
  let loadingInitial = false;
  let busyAction = null; // { key, action, taskId, label, startedAt }
  let qaFinalStageLabel = "";
  let backendBusySince = 0;
  let elapsedTimer = null;
  let refreshSeq = 0;
  let appliedRefreshSeq = 0;
  let appliedStateClock = 0;
  let topLoadingBar = null;
  let notice = "";
  let error = "";
  let errorCode = "";
  let lastCommand;
  let leaseTimer;
  let capacityTimer;
  const drafts = new Map();
  let lastQaFinalSig = "";
  const TOTAL_QA_DRAFT_KEYS = [
    "total:rejected_group_ids",
    "total:rejected_task_ids",
    "total:reject_reason",
  ];
  const modelOptionsCache = new Map(); // key: `${project}:${taskId}` -> { status, data, fetchedAt }
  const selectedOverrideModels = new Map(); // key: taskId -> model_id
  let discipline = "";
  let query = "";
  let pendingOnly = false;
  let producedOnly = false;
  let autorunMaxWorkers = 2;
  let autorunResetRetries = false;
  let chainMaxGroups = 4;
  let chainMaxDurationSec = 1800;
  let chainApprovePending = false;
  let liveWindowMode = "play"; // "screen" | "play"
  let liveWindowHeight = 480; // 0 (collapsed) | 340 | 480 | 640
  let liveHost = null;

  const EXEC_BLOCKER_LABELS_ZH = {
    RELEASE_CONTRACT_REQUIRED: "缺少终检发布合同（需确认发布契约与批准场景）",
    SCENARIO_APPROVAL_REQUIRED: "尚有验收场景未获 G2 审批",
    SEAM_RECEIPTS_MISSING_OR_FAILED: "跨模块接缝验证未通过",
    DIRTY_PACKAGES: "存在待重新合流的脏任务包",
    MISSING_EXPECTED_GROUPS: "尚有必需组未合流",
    REJECTED_PACKAGES: "存在被退回的任务包",
    SUSPENDED_REQ_DEFECT_PACKAGES: "存在需求缺陷挂起的任务包（需先回流修改策划）",
    IN_FLIGHT_PACKAGES: "仍有任务包正在合流/核验中",
    NO_MERGED_PACKAGES: "尚未有任何已合流任务包",
    COMPLETION_NOT_DECLARED: "尚未宣布全部交完（declare_complete）",
    E8_BUILD_OVERWROTE_CANDIDATE: "构建脚本覆写了候选产物文件",
  };

  function formatCompletionBlockerHtml(code, items = []) {
    const key = String(code || "").trim();
    if (!key) return "";
    const zh = EXEC_BLOCKER_LABELS_ZH[key] || "";
    const list = Array.isArray(items) ? items.map((x) => String(x || "").trim()).filter(Boolean) : [];
    const labelHtml = zh ? `${esc(zh)}（<code>${esc(key)}</code>）` : `<code>${esc(key)}</code>`;
    return list.length ? `${labelHtml}：${esc(list.join("、"))}` : labelHtml;
  }

  function plainError(raw, details = null) {
    return typeof humanizeErrorText === "function" ? humanizeErrorText(raw, details) : String(raw || "");
  }

  function _hasActiveAutoruns(val) {
    if (Array.isArray(val)) return val.length > 0;
    return Number(val || 0) > 0;
  }

  function _formatElapsed(startedAt) {
    const ms = Math.max(0, Date.now() - Number(startedAt || Date.now()));
    const sec = Math.max(1, Math.floor(ms / 1000));
    if (sec < 60) return `${sec}s`;
    const m = Math.floor(sec / 60);
    const s = sec % 60;
    return `${m}m${s < 10 ? "0" : ""}${s}s`;
  }

  function _isActiveItemState(st) {
    const u = String(st || "").toUpperCase();
    return u === "EXECUTING" || u === "CLAIMED" || u === "RUNNING";
  }

  /* 暂停态一等状态：区分「取消在途任务暂停」与「编排层暂停」，并提供单点恢复入口。 */
  function resolveExecutionPauseState(snap) {
    const src = snap && typeof snap === "object" ? snap : {};
    if (!src.paused) return { paused: false, byCancelInflight: false, reason: "" };
    const reason = String(src.pause_reason || "").trim();
    const byCancelInflight = Boolean(
      src.paused_by_cancel_inflight === true || /取消所有在途执行任务|取消当前在途/.test(reason)
    );
    return { paused: true, byCancelInflight, reason };
  }

  function renderPausedActionHint() {
    return `<span class="exec-note" data-paused-hint="1" style="font-size:11.5px;opacity:0.85;">⏸ 执行已暂停，请先点击上方「▶ 恢复执行」</span>`;
  }

  function renderExecutionPauseBanner(snap) {
    const pause = resolveExecutionPauseState(snap);
    if (!pause.paused) return "";
    const message = pause.byCancelInflight
      ? "已手动停止当前在途任务，执行层已暂停；恢复后可继续任务生产与交付。"
      : `编排层已暂停当前项目执行，恢复前新任务生产与交付受限。${pause.reason ? `（原因：${esc(pause.reason)}）` : ""}`;
    const isResumeBusy = _isBtnBusy("resume_execution", "");
    return `<div class="exec-banner-warn" role="status" data-exec-paused-banner="1" style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;">
      <span>⏸ ${message}</span>
      <button type="button" class="primary-btn btn-xs${isResumeBusy ? " exec-btn-loading" : ""}" data-exec-action="resume_execution" ${busy ? "disabled" : ""}>${isResumeBusy ? `<span class="exec-btn-spinner" aria-hidden="true"></span>正在恢复…` : "▶ 恢复执行"}</button>
    </div>`;
  }

  function _getGroupDisplayName(gid) {
    const gObj = snapshot?.groups?.[gid];
    const firstTitle = gObj ? Object.values(gObj.items || {}).find((it) => it && it.title)?.title : "";
    return firstTitle || gid || "";
  }

  function extractActiveQaFinalRun(activeAutoruns) {
    const arList = Array.isArray(activeAutoruns) ? activeAutoruns : [];
    const found = arList.find(
      (r) =>
        r &&
        typeof r === "object" &&
        (r.action === "run_qa_final" ||
          r.group_id === "__total__" ||
          /终检|qa[_-]?final/i.test(String(r.label || "")))
    );
    if (!found) return null;
    const label = String(found.label || "正在运行终检（QA-FINAL）").trim();
    const rawStageLabel = String(found.stage_label || "").trim();
    const current = Number(found.current || 0);
    const total = Number(found.total || 0);
    const suffix = current > 0 && total > 0 && rawStageLabel && !rawStageLabel.includes(`${current}/${total}`)
      ? ` (${current}/${total})`
      : "";
    return {
      entry: found,
      action: String(found.action || "run_qa_final"),
      stage: String(found.stage || "").trim(),
      label,
      stageLabel: rawStageLabel ? `${rawStageLabel}${suffix}` : "",
      current,
      total,
    };
  }

  function formatAsyncQaFinalError(errVal) {
    if (!errVal) return "";
    if (typeof errVal === "string") return plainError(errVal.trim());
    if (typeof errVal === "object") {
      if (typeof formatApiError === "function") {
        const formatted = String(formatApiError(errVal) || "").trim();
        if (formatted && formatted !== "[object Object]") return formatted;
      }
      const code = String(errVal.error_code || errVal.code || errVal.reason || "").trim();
      const msg = String(errVal.message || errVal.detail || errVal.error || "").trim();
      const combined = `${code ? `[${code}] ` : ""}${msg}`.trim();
      if (combined) return plainError(combined, errVal.details || null);
      try {
        return JSON.stringify(errVal);
      } catch {
        return "后台终检作业执行失败";
      }
    }
    return String(errVal).trim();
  }

  function resolveAsyncQaFinalOutcome(finalJob, currentSnapshot = null) {
    const job = finalJob && typeof finalJob === "object" ? finalJob : {};
    const jStatus = String(job.status || "").toLowerCase();
    const resPayload = job.result && typeof job.result === "object" ? job.result : null;
    const qaAct = resPayload?.integration_action || {};
    const qaRep = qaAct.qa_final || resPayload?.integration?.qa_final || currentSnapshot?.integration?.qa_final || {};
    const isJobFailed = jStatus === "failed" || jStatus === "error";
    const formattedJobErr = formatAsyncQaFinalError(job.error);
    if (isJobFailed) {
      if (formattedJobErr) {
        return { ok: false, error: `运行终检失败：${formattedJobErr}`, notice: "" };
      }
      const actErr = formatAsyncQaFinalError(qaAct.message || qaAct.error);
      if (actErr) {
        return { ok: false, error: `运行终检失败：${actErr}`, notice: "" };
      }
      const blockers = Array.isArray(qaRep.blocking_reasons) && qaRep.blocking_reasons.length
        ? qaRep.blocking_reasons.join("、")
        : "终检后台作业失败，请查看日志或稍后重试";
      return { ok: false, error: `运行终检失败：${blockers}`, notice: "" };
    }
    if (qaAct.status === "FAILED" || qaRep.passed === false) {
      const findingsCnt = Array.isArray(qaRep.l2_findings) ? qaRep.l2_findings.length : 0;
      const reasons = Array.isArray(qaRep.blocking_reasons) && qaRep.blocking_reasons.length
        ? qaRep.blocking_reasons.join("、")
        : (formatAsyncQaFinalError(qaAct.message) || "终检未通过，请查看下方问题明细并按组打回返工");
      return {
        ok: false,
        error: `运行终检未通过${findingsCnt ? `（审出 ${findingsCnt} 条问题）` : ""}：${reasons}`,
        notice: "",
      };
    }
    return { ok: true, error: "", notice: "终检（QA-FINAL）已完成，请查看验收结论。" };
  }

  function normalizeQaFinalJobUrl(jobUrl, currentUrl, jobId) {
    const raw = String(jobUrl || "").trim();
    if (raw) {
      if (raw.startsWith("/execution/api/")) return raw.slice("/execution".length);
      return raw;
    }
    return `${currentUrl}/jobs/${encodeURIComponent(String(jobId || ""))}`;
  }

  function _isReworkAuthBlocker(ab) {
    if (!ab) return false;
    if (typeof ab === "string") return ab.includes("rework_authorization_required");
    if (typeof ab === "object") {
      const code = String(ab.code || ab.reason || ab.error_code || ab.kind || "");
      return code.includes("rework_authorization_required");
    }
    return false;
  }

  function _isSyncableAuthBlocker(ab) {
    if (!ab) return false;
    const raw = typeof ab === "string"
      ? ab
      : [ab.code, ab.reason, ab.error_code, ab.kind, ab.message, ab.detail].filter(Boolean).join(" ");
    const low = String(raw || "").toLowerCase();
    return (
      low.includes("rework_authorization_required")
      || low.includes("auto_renewal_limit_exceeded")
      || low.includes("upstream_receipt_drift")
      || low.includes("authorization_expired")
      || raw.includes("授权过期")
      || raw.includes("上游生效回执")
      || raw.includes("重新授权")
      || raw.includes("重派")
    );
  }

  function collectReworkAuthBlockedGroups(snap) {
    if (!snap || typeof snap !== "object") {
      return { needsSync: false, blockedGroupIds: [], reason: "" };
    }
    const groupsObj = snap.groups && typeof snap.groups === "object" ? snap.groups : {};
    const blockedSet = new Set();
    let hasQueuedTask = false;
    let hasRunnableGroup = false;

    for (const [gid, g] of Object.entries(groupsObj)) {
      if (!g || typeof g !== "object") continue;
      const items = Object.values(g.items || {}).filter((it) => it && typeof it === "object");
      const groupHasQueued = items.some((it) => String(it.state || "").toUpperCase() === "QUEUED");
      const groupHasWorkable = items.some((it) =>
        ["QUEUED", "SCREEN_REJECTED", "REJECTED_BY_GOD"].includes(String(it.state || "").toUpperCase())
      );
      const groupStatusQueued = String(g.status || "").toUpperCase() === "QUEUED";
      if (groupHasQueued) hasQueuedTask = true;
      if (g.mutable !== false && groupHasWorkable && !g.delivery && !g.pending_review) {
        hasRunnableGroup = true;
      }
      if (_isReworkAuthBlocker(g.authorization_blocker)) {
        blockedSet.add(gid);
      } else if (g.mutable === false && (groupHasQueued || groupStatusQueued)) {
        blockedSet.add(gid);
      }
    }

    const integState = String(snap.integration?.state || "").toUpperCase();
    const explicitRunnable = Array.isArray(snap.runnable_groups) ? snap.runnable_groups : null;
    const noRunnable = explicitRunnable !== null ? explicitRunnable.length === 0 : !hasRunnableGroup;
    const reworkQueuedStalled = Boolean(
      integState === "REWORK" &&
      hasQueuedTask &&
      noRunnable &&
      !snap.busy
    );
    const blockedGroupIds = Array.from(blockedSet);
    const needsSync = blockedGroupIds.length > 0 || reworkQueuedStalled;
    const reason = blockedGroupIds.length > 0
      ? "rework_authorization_required"
      : (reworkQueuedStalled ? "rework_queued_no_runnable" : "");
    return { needsSync, blockedGroupIds, reason };
  }

  function _isQaFinalProgressNotice(text) {
    return /^终检(?:运行中|已转入后台异步运行)/.test(String(text || "").trim());
  }

  function isQaFinalActivelyRunning(snap, localInFlight = false) {
    if (localInFlight) return true;
    if (!snap || typeof snap !== "object") return false;
    if (extractActiveQaFinalRun(snap.active_autoruns)) return true;
    const integ = snap.integration && typeof snap.integration === "object" ? snap.integration : null;
    const integState = String(integ?.state || "").toUpperCase();
    return Boolean(snap.busy && integState === "QA_FINAL_RUNNING");
  }

  function resolveExecutionStatusText({
    isBusy = false,
    activeBusyAction = null,
    noticeText = "",
    snap = null,
    localQaFinalInFlight = false,
  } = {}) {
    if (activeBusyAction && activeBusyAction.label) return String(activeBusyAction.label);
    if (isBusy) return "正在执行操作…";
    const cleanNotice = String(noticeText || "");
    if (_isQaFinalProgressNotice(cleanNotice) && !isQaFinalActivelyRunning(snap, localQaFinalInFlight)) {
      return "";
    }
    return cleanNotice;
  }

  function _clearQaFinalProgressState({ clearNotice = false } = {}) {
    qaFinalStageLabel = "";
    if (clearNotice || _isQaFinalProgressNotice(notice)) {
      notice = "";
    }
  }

  function _formatDispatchBlockerZh(gid, blocker) {
    if (!blocker || typeof blocker !== "object") {
      return `${gid} 暂未满足派发条件`;
    }
    const missing = Array.isArray(blocker.missing_active_groups)
      ? blocker.missing_active_groups.map((x) => String(x || "").trim()).filter(Boolean)
      : [];
    const reason = String(blocker.reason || blocker.message || blocker.detail || "").trim();
    const stage = String(blocker.stage || "").trim();
    if (missing.length > 0) {
      return `${gid} 等待上游组完成（${missing.join("、")}）`;
    }
    const reasonZhMap = {
      dependencies_not_active: "等待上游依赖组合流完成",
      waiting_upstream: "等待上游组完成",
      scenario_approval_required: "等待验收场景获 G2 审批",
      project_not_running: "项目当前未处于制作中（RUNNING）状态",
      budget_exhausted: "项目预算已达上限",
      rework_authorization_required: "等待编排层签发新一轮返工授权",
    };
    if (reason) {
      const mapped = reasonZhMap[reason] || reason;
      return `${gid}：${mapped}`;
    }
    if (stage) {
      return `${gid}（${stage} 阶段暂缓派发）`;
    }
    return `${gid} 暂未满足派发条件`;
  }

  function _extractReworkSyncOutcome(data) {
    const dispatched = [];
    const pushDispatched = (list) => {
      if (!Array.isArray(list)) return;
      for (const item of list) {
        const gid = typeof item === "string" ? item.trim() : String(item?.group_id || "").trim();
        if (gid && !dispatched.includes(gid)) dispatched.push(gid);
      }
    };
    const blockedEntries = [];
    const blockedGroupSet = new Set();
    const errors = [];
    const pushError = (e) => {
      const txt = typeof e === "string"
        ? e.trim()
        : String(e?.message || e?.error || e?.reason || (e ? JSON.stringify(e) : "")).trim();
      if (txt && !errors.includes(txt)) errors.push(txt);
    };

    if (!data || typeof data !== "object") {
      return { dispatched_groups: [], blocked_entries: [], errors: [] };
    }

    const rr = data.rework_redispatched && typeof data.rework_redispatched === "object" && !Array.isArray(data.rework_redispatched)
      ? data.rework_redispatched
      : null;

    if (rr) {
      for (const [gid, entry] of Object.entries(rr)) {
        if (!entry || typeof entry !== "object") continue;
        const entryDispatched = Array.isArray(entry.dispatched_groups)
          ? entry.dispatched_groups.map((x) => String(x || "").trim()).filter(Boolean)
          : [];
        pushDispatched(entryDispatched);
        if (Array.isArray(entry.dispatch_errors)) {
          for (const de of entry.dispatch_errors) pushError(de);
        }
        if (entry.error || entry.message) {
          pushError(`${gid}: ${entry.message || entry.error}`);
        }
        if (entryDispatched.length === 0) {
          const blockersObj = entry.dispatch_blockers && typeof entry.dispatch_blockers === "object"
            ? entry.dispatch_blockers
            : null;
          if (blockersObj && Object.keys(blockersObj).length > 0) {
            const direct = blockersObj[gid] && typeof blockersObj[gid] === "object"
              ? blockersObj[gid]
              : (blockersObj.stage || blockersObj.reason || blockersObj.missing_active_groups ? blockersObj : null);
            const targetEntries = direct
              ? [[gid, direct]]
              : Object.entries(blockersObj).filter(([, v]) => v && typeof v === "object");
            for (const [bgid, bval] of targetEntries) {
              const bList = Array.isArray(bval) ? bval : [bval];
              for (const b of bList) {
                if (!b || typeof b !== "object") continue;
                const key = String(bgid || gid).trim();
                if (!key || blockedGroupSet.has(key)) continue;
                blockedGroupSet.add(key);
                blockedEntries.push({
                  group_id: key,
                  stage: String(b.stage || "").trim(),
                  reason: String(b.reason || b.message || "").trim(),
                  missing_active_groups: Array.isArray(b.missing_active_groups)
                    ? b.missing_active_groups.map((x) => String(x || "").trim()).filter(Boolean)
                    : [],
                  summary_zh: _formatDispatchBlockerZh(key, b),
                });
              }
            }
          }
        }
      }
    }

    // 兼容其他实际派发字段（严禁把未派发的 rework_groups 当成已派发组！）
    pushDispatched(data.dispatched_groups);
    pushDispatched(data.dispatched?.dispatched_groups);
    pushDispatched(data.reauthorized_groups);
    pushDispatched(data.groups_dispatched);
    pushDispatched(data.rework_dispatched);
    if (!rr && Array.isArray(data.recovery_redispatch_groups)) {
      for (const item of data.recovery_redispatch_groups) {
        if (item && typeof item === "object" && Array.isArray(item.dispatched_groups)) {
          pushDispatched(item.dispatched_groups);
        }
      }
    }

    const rawErrors = Array.isArray(data.errors)
      ? data.errors
      : (Array.isArray(data.settled?.errors) ? data.settled.errors : []);
    for (const e of rawErrors) pushError(e);

    return {
      dispatched_groups: dispatched,
      blocked_entries: blockedEntries,
      errors,
    };
  }

  function formatReworkSyncFeedback(syncRes, { afterRejectTotal = false } = {}) {
    const dispatched = Array.isArray(syncRes?.dispatched_groups) ? syncRes.dispatched_groups : [];
    const blocked = Array.isArray(syncRes?.blocked_entries) ? syncRes.blocked_entries : [];
    const errors = Array.isArray(syncRes?.errors) ? syncRes.errors : [];
    const waitingNames = blocked.map((b) => b.group_id).filter(Boolean);
    if (dispatched.length > 0) {
      const waitSuffix = waitingNames.length > 0
        ? `；${waitingNames.join("、")} 将在当前上游组合流后自动解锁`
        : "";
      const text = afterRejectTotal
        ? `已打回返工并成功重派授权（${dispatched.join("、")}），现在可直接开始制作！${waitSuffix}`
        : `已同步编排层并成功重派授权（${dispatched.join("、")}），现在可直接开始制作！${waitSuffix}`;
      return { level: errors.length ? "warn" : "ok", text };
    }
    if (blocked.length > 0) {
      const detail = blocked.map((b) => b.summary_zh || `${b.group_id} 暂未解锁`).join("；");
      const text = afterRejectTotal
        ? `已打回返工并同步编排层，但当前返工组暂未解锁：${detail}`
        : `编排层已同步，但当前返工组暂未解锁：${detail}`;
      return { level: "warn", text };
    }
    if (errors.length > 0) {
      const text = afterRejectTotal
        ? `已打回返工并同步编排层，但存在待处理提示：${errors[0]}`
        : `编排层同步返回阻断：${errors.join("；")}`;
      return { level: "err", text };
    }
    return { level: "info", text: "" };
  }

  async function syncOrchestratorExecutionForRework(projectId, opts = {}) {
    const pid = String(projectId || "").trim();
    if (!pid) {
      return { ok: false, skipped: true, reason: "missing_project_id", dispatched_groups: [], blocked_entries: [], errors: [], message: "", feedback_level: "info", feedback_text: "" };
    }
    const fetcher = typeof opts.fetchImpl === "function"
      ? opts.fetchImpl
      : (typeof fetch === "function" ? fetch : null);
    if (!fetcher) {
      return { ok: false, skipped: true, reason: "fetch_unavailable", dispatched_groups: [], blocked_entries: [], errors: [], message: "", feedback_level: "info", feedback_text: "" };
    }
    const hasStudioProxy = typeof opts.inStudio === "boolean"
      ? opts.inStudio
      : Boolean((typeof API_BASE !== "undefined" && API_BASE === "/execution") || (typeof IN_STUDIO !== "undefined" && IN_STUDIO));
    if (!hasStudioProxy) return { ok: false, skipped: true, reason: "standalone_no_orchestrator_proxy", dispatched_groups: [], blocked_entries: [], errors: [], message: "", feedback_level: "info", feedback_text: "" };
    const url = `/orchestrator/api/projects/${encodeURIComponent(pid)}/execution/sync`;
    try {
      const resp = await fetcher(url, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: "{}",
      });
      const data = resp && typeof resp.json === "function" ? await resp.json().catch(() => ({})) : {};
      if (!resp || !resp.ok) {
        const errMsg = String(data?.message || data?.error || (resp ? `HTTP ${resp.status}` : "同步失败")).trim();
        return {
          ok: false,
          skipped: false,
          status: resp?.status || 0,
          dispatched_groups: [],
          blocked_entries: [],
          errors: [errMsg],
          message: errMsg,
          feedback_level: "err",
          feedback_text: `同步编排层失败：${errMsg}`,
          raw: data,
        };
      }
      const parsed = _extractReworkSyncOutcome(data);
      const msg = String(data?.message || data?.reason || data?.dispatched?.reason || "").trim();
      const out = {
        ok: true,
        skipped: false,
        status: resp.status || 200,
        dispatched_groups: parsed.dispatched_groups,
        blocked_entries: parsed.blocked_entries,
        errors: parsed.errors,
        message: msg,
        raw: data,
      };
      const fb = formatReworkSyncFeedback(out, { afterRejectTotal: Boolean(opts.afterRejectTotal) });
      out.feedback_level = fb.level;
      out.feedback_text = fb.text;
      return out;
    } catch (err) {
      const errMsg = String(err?.message || err || "网络异常").trim();
      return {
        ok: false,
        skipped: false,
        status: 0,
        dispatched_groups: [],
        blocked_entries: [],
        errors: [errMsg],
        message: errMsg,
        feedback_level: "err",
        feedback_text: `同步编排层失败：${errMsg}`,
        raw: null,
      };
    }
  }

  async function resumeExecutionFromOrchestrator(projectId, opts = {}) {
    const pid = String(projectId || "").trim();
    if (!pid) {
      return { ok: false, skipped: true, reason: "missing_project_id", status: 0, error: "缺少项目标识，无法恢复执行。" };
    }
    const fetcher = typeof opts.fetchImpl === "function"
      ? opts.fetchImpl
      : (typeof fetch === "function" ? fetch : null);
    if (!fetcher) {
      return { ok: false, skipped: true, reason: "fetch_unavailable", status: 0, error: "当前环境无法发起网络请求，请刷新页面后重试。" };
    }
    const url = `/orchestrator/api/projects/${encodeURIComponent(pid)}/control/resume`;
    try {
      const resp = await fetcher(url, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: "{}",
      });
      const data = resp && typeof resp.json === "function" ? await resp.json().catch(() => ({})) : {};
      if (!resp || !resp.ok) {
        const status = Number(resp?.status || 0);
        if (status === 404) {
          return {
            ok: false,
            skipped: false,
            status,
            standalone_proxy_missing: true,
            error: "当前为独立执行层模式（无 Studio 编排代理），无法在此恢复执行；请前往 Studio 统一工作台（:8080）或 02 制作排程点击「▶ 恢复制作」。",
          };
        }
        const msg = String(data?.message || data?.error || (resp ? `HTTP ${resp.status}` : "请求失败")).trim();
        return { ok: false, skipped: false, status, error: `恢复执行失败：${msg}`, raw: data };
      }
      return { ok: true, skipped: false, status: resp.status || 200, raw: data };
    } catch (err) {
      const msg = String(err?.message || err || "网络异常").trim();
      const unreachable = /404|Failed to fetch|NetworkError|不可达|timed out|timeout/i.test(msg);
      const loc = typeof window !== "undefined" && window.location ? window.location : {};
      const isStandalone8081 = String(loc.port || "") === "8081" || /:8081\b/.test(String(loc.origin || ""));
      return {
        ok: false,
        skipped: false,
        status: 0,
        unreachable,
        error: unreachable && isStandalone8081
          ? "恢复执行失败：当前为独立执行层模式（:8081，无 Studio 编排代理），请前往 Studio 统一工作台（:8080）或 02 制作排程点击「▶ 恢复制作」。"
          : `恢复执行失败：无法连接编排层恢复接口（${msg}）。若为独立执行层模式，请前往 Studio 统一工作台或 02 制作排程执行恢复。`,
      };
    }
  }

  function _evidenceLogFilename(logPath) {
    const clean = String(logPath || "").trim().replace(/\\/g, "/");
    if (!clean) return "";
    const parts = clean.split("/").filter(Boolean);
    const name = parts.length ? parts[parts.length - 1] : "";
    return name && name !== "." && name !== ".." ? name : "";
  }

  function _withEvidenceApiBase(path) {
    try {
      if (typeof withApiBase === "function") return withApiBase(path);
    } catch (_) {
      /* ignore */
    }
    if (typeof API_BASE === "string" && API_BASE && path.startsWith("/api/")) {
      return `${API_BASE}${path}`;
    }
    return path;
  }

  function evidenceLogUrl(projectId, logPath, { raw = true } = {}) {
    const pid = String(projectId || "").trim();
    const name = _evidenceLogFilename(logPath);
    if (!pid || !name) return "";
    const path = `/api/projects/${encodeURIComponent(pid)}/evidence-logs/${encodeURIComponent(name)}${raw ? "?raw=1" : ""}`;
    return _withEvidenceApiBase(path);
  }

  const VISUAL_EVIDENCE_FILENAME_RE = /^[A-Za-z0-9._-]+\.(?:png|jpg|jpeg|webp)$/i;

  const VISUAL_VLM_STATUS_LABELS_ZH = {
    REVIEWED: "已完成多模态看图评审",
    SKIPPED_L1_FAILED: "L1 硬门未通过（已跳过 VLM 省费）",
    NO_VERDICT_UNAVAILABLE: "无可用视觉模型（建议人工目视抽检）",
    NO_VERDICT_TRANSPORT: "视觉评审传输异常（建议重试或目视抽检）",
    NOT_REVIEWED_AFTER_POLISH: "打磨后 L1 已通过",
  };

  const VISUAL_GATE_REASON_LABELS_ZH = {
    visual_vlm_p0_blocker: "存在 P0 视觉硬伤，需修复后复验",
    visual_non_converging: "视觉打磨未收敛，已触发防死循环熔断并转人工裁决",
    visual_polish_budget_exhausted: "视觉打磨预算已耗尽，已转人工裁决",
    visual_l1_failed: "L1 确定性像素/布局检查未通过",
    visual_vlm_pass: "视觉评审通过",
    visual_vlm_p2_only: "仅余主观审美建议（P2），不阻断发布",
    visual_vlm_p1_optional_polish: "存在可选视觉打磨项（P1），不硬阻断",
    visual_vlm_no_verdict: "未获 VLM 裁决（保留 L1 结论）",
  };

  function buildVisualEvidenceUrl(projectId, filename) {
    const pid = String(projectId || "").trim();
    const name = String(filename || "").trim();
    if (
      !pid
      || !name
      || name.length > 128
      || name.includes("/")
      || name.includes("\\")
      || name.includes("..")
      || name.includes("\0")
      || !VISUAL_EVIDENCE_FILENAME_RE.test(name)
    ) {
      return "";
    }
    const path = `/api/projects/${encodeURIComponent(pid)}/visual-evidence/${encodeURIComponent(name)}`;
    return _withEvidenceApiBase(path);
  }

  function formatVisualBbox(bbox) {
    if (!Array.isArray(bbox) || bbox.length !== 4) return "";
    const nums = bbox.map((x) => Number(x));
    if (nums.some((n) => !Number.isFinite(n))) return "";
    if (nums[0] < 0 || nums[1] < 0 || nums[2] > 1 || nums[3] > 1 || nums[0] >= nums[2] || nums[1] >= nums[3]) {
      return "";
    }
    return `[${nums.map((n) => n.toFixed(2)).join(", ")}]`;
  }

  function _renderVisualDefectItemHtml(defect, idx) {
    if (!defect || typeof defect !== "object") return "";
    const sev = String(defect.severity || "P2_ADVISORY").trim().toUpperCase();
    const isP0 = sev === "P0_BLOCKER";
    const isP1 = sev === "P1_MAJOR";
    const sevColor = isP0 ? "#ffb4a4" : isP1 ? "#f3dca8" : "var(--text-muted,#a8a69e)";
    const dim = String(defect.dimension || "").trim();
    const frame = String(defect.frame || "").trim();
    const bboxText = formatVisualBbox(defect.region_bbox_norm);
    const issue = String(defect.issue || "").trim();
    const fileHint = String(defect.target_file_hint || "").trim();
    const fixText = String(defect.concrete_fix || "").trim();
    const downgraded = String(defect.downgraded_from_p0_reason || "").trim();
    return `<li data-visual-defect-severity="${esc(sev)}" style="padding:6px 8px;border-radius:6px;border:1px solid rgba(255,255,255,0.08);background:rgba(12,14,18,0.45);">
      <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;font-size:11.5px;margin-bottom:3px;">
        <span class="exec-inspect-chip ${isP0 ? "is-alert" : ""}" style="padding:0 6px;color:${sevColor};">#${idx + 1} ${esc(sev)}</span>
        ${dim ? `<span class="exec-inspect-chip" style="padding:0 6px;">${esc(dim)}</span>` : ""}
        ${frame ? `<code>${esc(frame)}</code>` : ""}
        ${bboxText ? `<code data-visual-bbox="1">${esc(bboxText)}</code>` : ""}
        ${fileHint ? `<code>${esc(fileHint)}</code>` : ""}
        ${downgraded ? `<span class="exec-inspect-chip" style="padding:0 6px;">已自动降级</span>` : ""}
      </div>
      <div style="font-size:12px;line-height:1.45;color:var(--text,#f2efe8);">${esc(issue || "存在视觉表现待改进项")}</div>
      ${fixText ? `<div style="margin-top:2px;font-size:11.5px;color:var(--text-muted,#a8a69e);"><strong>修改建议：</strong>${esc(fixText)}</div>` : ""}
    </li>`;
  }

  function _renderVisualFrameThumbHtml(frame, projectId, labelPrefix = "") {
    if (!frame || typeof frame !== "object") return "";
    const url = buildVisualEvidenceUrl(projectId, frame.evidence_filename);
    if (!url) return "";
    const stateLabel = String(frame.state || frame.frame || "frame").trim();
    const caption = labelPrefix ? `${labelPrefix} · ${stateLabel}` : stateLabel;
    const dimLabel = frame.width && frame.height ? `${Number(frame.width)}×${Number(frame.height)}` : "";
    return `<figure data-visual-frame="${esc(stateLabel)}" style="margin:0;padding:6px;border-radius:7px;border:1px solid rgba(255,255,255,0.1);background:rgba(10,12,16,0.55);">
      <a href="${esc(url)}" target="_blank" rel="noopener noreferrer" title="点击新窗口查看原图：${esc(caption)}" style="display:block;line-height:0;">
        <img src="${esc(url)}" alt="${esc(caption)}" loading="lazy" style="width:100%;max-height:128px;object-fit:contain;border-radius:4px;background:#0d1015;" />
      </a>
      <figcaption style="margin-top:4px;font-size:11px;color:var(--text-muted,#a8a69e);display:flex;justify-content:space-between;gap:6px;">
        <span>${esc(caption)}</span>
        ${dimLabel ? `<span>${esc(dimLabel)}</span>` : ""}
      </figcaption>
    </figure>`;
  }

  function renderVisualReportHtml(visualReport, { projectId = "", compact = false } = {}) {
    if (!visualReport || typeof visualReport !== "object") return "";
    const pid = String(projectId || snapshot?.project_id || selection?.project || "").trim();
    const captured = Boolean(visualReport.captured);
    const l1Passed = visualReport.passed;
    const failedChecks = Array.isArray(visualReport.failed_checks)
      ? visualReport.failed_checks.map((x) => String(x || "").trim()).filter(Boolean)
      : [];
    const checksSummary = visualReport.checks_summary && typeof visualReport.checks_summary === "object"
      ? visualReport.checks_summary
      : null;
    const totalChecks = Number(checksSummary?.total || 0);
    const passedChecks = Number(checksSummary?.passed_count || 0);

    const vlm = visualReport.visual_vlm_review && typeof visualReport.visual_vlm_review === "object"
      ? visualReport.visual_vlm_review
      : null;
    const vlmStatus = String(
      visualReport.visual_vlm_status || vlm?.visual_vlm_status || ""
    ).trim().toUpperCase();
    const gate = visualReport.visual_gate_decision && typeof visualReport.visual_gate_decision === "object"
      ? visualReport.visual_gate_decision
      : null;
    const gateReason = String(gate?.reason || "").trim();
    const gateReasonZh = VISUAL_GATE_REASON_LABELS_ZH[gateReason] || gateReason;

    const rawDefects = Array.isArray(vlm?.defects) && vlm.defects.length
      ? vlm.defects
      : (Array.isArray(visualReport.visual_rework_guidance) ? visualReport.visual_rework_guidance : []);
    const p0Defects = rawDefects.filter((d) => String(d?.severity || "").toUpperCase() === "P0_BLOCKER");
    const minorDefects = rawDefects.filter((d) => String(d?.severity || "").toUpperCase() !== "P0_BLOCKER");
    const p0Count = Number(vlm?.p0_count ?? gate?.p0_count ?? p0Defects.length);
    const p1Count = Number(
      vlm?.p1_count
      ?? gate?.p1_count
      ?? minorDefects.filter((d) => String(d?.severity || "").toUpperCase() === "P1_MAJOR").length
    );
    const p2Count = Number(
      vlm?.p2_count
      ?? gate?.p2_count
      ?? minorDefects.filter((d) => String(d?.severity || "").toUpperCase() !== "P1_MAJOR").length
    );
    const meanScore = vlm?.mean_score ?? gate?.mean_score ?? null;
    const hasScore = typeof meanScore === "number" && Number.isFinite(meanScore);

    const l1BadgeHtml = !captured
      ? `<span class="exec-inspect-chip" style="padding:0 6px;">未采图${visualReport.skip_reason ? `（${esc(visualReport.skip_reason)}）` : ""}</span>`
      : l1Passed === true
        ? `<span class="exec-inspect-chip" style="padding:0 6px;border-color:rgba(116,198,157,0.55);color:#9be7bf;">L1 视觉硬门通过${totalChecks > 0 ? `（${passedChecks}/${totalChecks}）` : ""}</span>`
        : l1Passed === false
          ? `<span class="exec-inspect-chip is-alert" style="padding:0 6px;">L1 视觉硬门失败（${failedChecks.length || Number(checksSummary?.failed_count || 0)} 项）</span>`
          : `<span class="exec-inspect-chip" style="padding:0 6px;">L1 视觉已采集</span>`;

    const failedChipsHtml = failedChecks.length
      ? `<div style="display:flex;gap:5px;flex-wrap:wrap;margin-top:5px;">
          ${failedChecks.map((cid) => `<code style="font-size:11px;padding:1px 6px;border-radius:4px;background:rgba(224,108,85,0.18);color:#ffb4a4;">${esc(cid)}</code>`).join("")}
        </div>`
      : "";

    const vlmLineBits = [];
    if (vlmStatus) {
      vlmLineBits.push(VISUAL_VLM_STATUS_LABELS_ZH[vlmStatus] || vlmStatus);
    }
    if (hasScore) {
      vlmLineBits.push(`5 维均分 ${meanScore.toFixed(2)} / 5.0`);
    }
    if (vlmStatus === "REVIEWED" || p0Count || p1Count || p2Count) {
      vlmLineBits.push(`P0:${p0Count} · P1:${p1Count} · P2:${p2Count}`);
    }
    if (vlm?.reviewer_model) {
      vlmLineBits.push(`评审模型 ${vlm.reviewer_model}`);
    }
    const vlmSummaryHtml = vlmLineBits.length
      ? `<div style="margin-top:5px;font-size:12px;color:var(--text-sub,#d8d4ca);">
          <strong>VLM 看图评审：</strong>${esc(vlmLineBits.join(" · "))}
          ${gateReasonZh ? `<div style="margin-top:2px;font-size:11.5px;color:${gate?.blocking || gate?.disposition_required ? "#ffb4a4" : "var(--text-muted,#a8a69e)"};">裁决说明：${esc(gateReasonZh)}${gate?.disposition_required || visualReport.visual_disposition_required ? "（WAITING_DISPOSITION）" : ""}</div>` : ""}
          ${vlm?.summary ? `<div style="margin-top:2px;font-size:11.5px;color:var(--text-muted,#a8a69e);">${esc(vlm.summary)}</div>` : ""}
          ${vlm?.human_spot_check_recommended ? `<div style="margin-top:2px;font-size:11.5px;color:#f3dca8;">⚠ 当前未获得多模态 VLM 裁决，建议人工打开下方截图或试玩窗口目视抽检。</div>` : ""}
        </div>`
      : "";

    const p0ListHtml = p0Defects.length
      ? `<div style="margin-top:7px;" data-visual-p0-list="1">
          <div style="font-size:11.5px;font-weight:600;color:#ffb4a4;margin-bottom:4px;">阻断级视觉硬伤（P0 · ${p0Defects.length} 项）</div>
          <ul style="margin:0;padding:0;list-style:none;display:flex;flex-direction:column;gap:5px;">
            ${p0Defects.map((d, i) => _renderVisualDefectItemHtml(d, i)).join("")}
          </ul>
        </div>`
      : "";

    const minorListHtml = minorDefects.length
      ? `<details data-visual-minor-defects="1" style="margin-top:6px;font-size:11.5px;color:var(--text-muted,#a8a69e);">
          <summary style="cursor:pointer;">查看非阻断视觉建议（P1/P2 · ${minorDefects.length} 项，默认折叠）</summary>
          <ul style="margin:5px 0 0;padding:0;list-style:none;display:flex;flex-direction:column;gap:5px;">
            ${minorDefects.map((d, i) => _renderVisualDefectItemHtml(d, i)).join("")}
          </ul>
        </details>`
      : "";

    const ba = visualReport.before_after_frames && typeof visualReport.before_after_frames === "object"
      ? visualReport.before_after_frames
      : null;
    const beforeThumbs = Array.isArray(ba?.before)
      ? ba.before.map((f) => _renderVisualFrameThumbHtml(f, pid, "打磨前")).filter(Boolean)
      : [];
    const afterThumbs = Array.isArray(ba?.after)
      ? ba.after.map((f) => _renderVisualFrameThumbHtml(f, pid, "打磨后")).filter(Boolean)
      : [];
    const beforeAfterHtml = (beforeThumbs.length || afterThumbs.length)
      ? `<div data-visual-before-after="1" style="margin-top:8px;">
          <div style="font-size:11.5px;font-weight:600;color:var(--gold-bright,#e0b35c);margin-bottom:5px;">视觉打磨前后对比（点击图片可放大）${visualReport.visual_polish_rounds_attempted ? ` · 已尝试 ${Number(visualReport.visual_polish_rounds_attempted)} 轮` : ""}</div>
          <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:8px;">
            ${beforeThumbs.join("")}
            ${afterThumbs.join("")}
          </div>
        </div>`
      : "";

    const frameThumbs = Array.isArray(visualReport.frames)
      ? visualReport.frames.map((f) => _renderVisualFrameThumbHtml(f, pid, "")).filter(Boolean)
      : [];
    const framesGridHtml = !beforeAfterHtml && frameThumbs.length
      ? `<div data-visual-frames-grid="1" style="margin-top:8px;">
          <div style="font-size:11.5px;font-weight:600;color:var(--text-sub,#d8d4ca);margin-bottom:5px;">关键帧截图预览（${frameThumbs.length} 张 · 点击新窗口放大）</div>
          <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:8px;">
            ${frameThumbs.join("")}
          </div>
        </div>`
      : "";

    const borderTone = (l1Passed === false || gate?.blocking || visualReport.visual_disposition_required)
      ? "rgba(224,108,85,0.48)"
      : "rgba(116,198,157,0.35)";
    return `<div data-visual-report="1" style="margin-top:8px;padding:${compact ? "8px 10px" : "9px 11px"};border-radius:8px;border:1px solid ${borderTone};background:rgba(16,19,26,0.52);">
      <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;">
        <strong style="font-size:12.5px;color:var(--text,#f2efe8);">视觉质检与看图评审</strong>
        <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
          ${l1BadgeHtml}
          ${visualReport.engine ? `<span class="exec-inspect-chip" style="padding:0 6px;">${esc(visualReport.engine)}</span>` : ""}
        </div>
      </div>
      ${failedChipsHtml}
      ${vlmSummaryHtml}
      ${p0ListHtml}
      ${minorListHtml}
      ${beforeAfterHtml}
      ${framesGridHtml}
    </div>`;
  }

  function _collectRejectionLogPaths(rej) {
    const out = [];
    const push = (val) => {
      if (typeof val !== "string") return;
      const t = val.trim();
      if (!t) return;
      if (!/(?:\.log|\.txt)$/i.test(t) && !t.includes("evidence/logs/")) return;
      const name = _evidenceLogFilename(t);
      if (!name || out.some((x) => _evidenceLogFilename(x) === name)) return;
      out.push(t);
    };
    const walk = (obj, depth) => {
      if (!obj || typeof obj !== "object" || depth > 5) return;
      if (Array.isArray(obj)) {
        for (const item of obj.slice(0, 20)) walk(item, depth + 1);
        return;
      }
      for (const [k, v] of Object.entries(obj)) {
        if (typeof v === "string") {
          if (
            /(?:log_path|build_and_smoke_log|evidence_log|log_name|log_file)$/i.test(k)
            || /evidence\/logs\//.test(v)
          ) {
            push(v);
          }
        } else if (v && typeof v === "object") {
          walk(v, depth + 1);
        }
      }
    };
    walk(rej, 0);
    return out;
  }

  function renderLastTotalRejectionHtml(rej, opts = {}) {
    if (!rej || typeof rej !== "object") return "";
    const projectId = String(
      opts.projectId || snapshot?.project_id || selection?.project || ""
    ).trim();
    const failure = rej.failure && typeof rej.failure === "object" ? rej.failure : {};
    const evidence = failure.evidence && typeof failure.evidence === "object" ? failure.evidence : {};
    const rawCode = String(failure.code || rej.code || "").trim();
    const codeZh = rawCode ? (EXEC_BLOCKER_LABELS_ZH[rawCode] || plainError(rawCode)) : "";
    const headlineCode = rawCode
      ? (codeZh && codeZh !== rawCode ? `${esc(codeZh)}（<code>${esc(rawCode)}</code>）` : `<code>${esc(rawCode)}</code>`)
      : "";
    const rawDetail = String(rej.reason || failure.detail || "").trim();
    const overwritten = Array.isArray(evidence.overwritten_files) ? evidence.overwritten_files.filter(Boolean) : [];
    const overwrittenHtml = overwritten.length
      ? `<div style="margin-top:5px;font-size:12px;"><strong>被构建脚本覆写的文件（${overwritten.length} 个）：</strong><ul style="margin:3px 0 0 18px;padding:0;">${overwritten
          .slice(0, 6)
          .map((item) => {
            const p = typeof item === "string" ? item : String(item.path || "");
            const exp = typeof item === "object" && item.expected_sha256 ? String(item.expected_sha256).slice(0, 8) : "";
            const act = typeof item === "object" && item.actual_sha256 ? String(item.actual_sha256).slice(0, 8) : "";
            const diffTxt = exp && act ? `（期望 <code>${esc(exp)}</code> → 实际 <code>${esc(act)}</code>）` : "";
            return `<li><code>${esc(p)}</code>${diffTxt}</li>`;
          })
          .join("")}</ul></div>`
      : "";
    const bsErr = String(
      evidence.build_smoke?.evidence?.error ||
        evidence.build_smoke?.detail ||
        evidence.build_smoke?.error ||
        ""
    ).trim();
    const bsHtml = bsErr
      ? `<div style="margin-top:5px;font-size:12px;" data-build-smoke-output="1"><strong>构建冒烟报错：</strong>${esc(bsErr.slice(0, 1200))}</div>`
      : "";
    const logPaths = _collectRejectionLogPaths(rej);
    const logLinksHtml = logPaths.length
      ? `<div style="margin-top:5px;font-size:12px;display:flex;gap:6px;flex-wrap:wrap;align-items:center;" data-evidence-log-links="1"><strong>构建冒烟完整日志：</strong>${logPaths
          .slice(0, 3)
          .map((logPath) => {
            const name = _evidenceLogFilename(logPath);
            const url = evidenceLogUrl(projectId, logPath);
            if (!name || !url) return "";
            return `<a class="quiet-btn btn-xs" data-evidence-log-link="1" data-log-name="${esc(name)}" href="${esc(url)}" target="_blank" rel="noopener">查看完整日志：${esc(name)} ↗</a>`;
          })
          .filter(Boolean)
          .join("")}</div>`
      : "";
    const collectedFindings = [];
    if (Array.isArray(evidence.findings)) {
      for (const f of evidence.findings) {
        if (f && typeof f === "object") collectedFindings.push(f);
      }
    }
    if (evidence.l2_reports && typeof evidence.l2_reports === "object") {
      for (const [tid, rep] of Object.entries(evidence.l2_reports)) {
        const flist = Array.isArray(rep?.findings) ? rep.findings : [];
        for (const f of flist) {
          if (f && typeof f === "object") collectedFindings.push({ ...f, _task_id: f.task_id || tid });
        }
      }
    }
    const findingsHtml = collectedFindings.length
      ? `<div style="margin-top:5px;font-size:12px;"><strong>退回审出要点（前 ${Math.min(4, collectedFindings.length)}/${collectedFindings.length} 条）：</strong><ul style="margin:3px 0 0 18px;padding:0;">${collectedFindings
          .slice(0, 4)
          .map((f) => {
            const loc = [f.ac_id, f.group_id || f._task_id, f.path].filter(Boolean).map((x) => `<code>${esc(x)}</code>`).join(" · ");
            const msg = String(f.detail || f.message || f.evidence || f.category || "").trim();
            return `<li>${loc ? `${loc}：` : ""}${esc(msg.slice(0, 220))}</li>`;
          })
          .join("")}</ul></div>`
      : "";
    const summaryText = rawDetail ? esc(rawDetail.slice(0, 600)) : (headlineCode ? "" : "上一版总合流校验未通过，请查看明细并返工。");
    return `<div class="exec-banner-warn" data-total-rejection-code="${esc(rawCode)}">
        <strong>最近一次总合流未通过${headlineCode ? ` · ${headlineCode}` : ""}：</strong>${summaryText}${rej.rejected_by ? `（${esc(rej.rejected_by)}）` : ""}
        ${overwrittenHtml}${bsHtml}${logLinksHtml}${findingsHtml}
        <details style="margin-top:6px;"><summary style="cursor:pointer;font-size:11.5px;">展开原始排查记录</summary><pre style="white-space:pre-wrap;font-size:11px;max-height:180px;overflow:auto;margin-top:4px;">${esc(JSON.stringify(rej, null, 2))}</pre></details>
      </div>`;
  }

  function deriveSuggestedRejectGroups(qa) {
    if (!qa || typeof qa !== "object") return [];
    if (Array.isArray(qa.suggested_reject_groups) && qa.suggested_reject_groups.length) {
      return Array.from(new Set(qa.suggested_reject_groups.map((g) => String(g || "").trim()).filter(Boolean)));
    }
    const findings = Array.isArray(qa.l2_findings) ? qa.l2_findings : [];
    return Array.from(new Set(findings.map((f) => String(f?.group_id || "").trim()).filter(Boolean)));
  }

  function computeQaFinalSig(qa) {
    if (!qa || typeof qa !== "object") return "";
    const parts = [
      String(qa.head_commit || "").trim(),
      String(qa.verified_at || "").trim(),
      qa.rework_generation === undefined || qa.rework_generation === null
        ? ""
        : String(qa.rework_generation).trim(),
      String(qa.verdict || (qa.passed === true ? "PASS" : qa.passed === false ? "REJECT" : "")).trim(),
    ];
    return parts.some(Boolean) ? parts.join("|") : "";
  }

  function syncQaFinalDrafts(qa) {
    const nextSig = computeQaFinalSig(qa);
    if (nextSig !== lastQaFinalSig) {
      if (nextSig || lastQaFinalSig) {
        for (const k of TOTAL_QA_DRAFT_KEYS) drafts.delete(k);
      }
      lastQaFinalSig = nextSig;
      return true;
    }
    return false;
  }

  function buildSuggestedRejectReason(qa) {
    if (!qa || typeof qa !== "object") return "";
    const findings = Array.isArray(qa.l2_findings) ? qa.l2_findings.filter((f) => f && typeof f === "object") : [];
    if (findings.length) {
      const parts = findings.slice(0, 8).map((f, i) => {
        const tag = [f.group_id || f.suspect_upstream_task_id, f.path || f.ac_id].filter(Boolean).join("/");
        const d = String(f.detail || f.evidence || "").trim().slice(0, 220);
        return `${i + 1}) ${tag ? `[${tag}] ` : ""}${d}`;
      });
      return `终检未通过（共 ${findings.length} 项问题）：${parts.join("；")}`.slice(0, 1950);
    }
    if (qa.l2_summary) return `终检未通过：${String(qa.l2_summary).trim()}`.slice(0, 1950);
    if (qa.verdict_reason) return `终检未通过：${String(qa.verdict_reason).trim()}`.slice(0, 1950);
    if (Array.isArray(qa.blocking_reasons) && qa.blocking_reasons.length) {
      return `终检未通过（阻断：${qa.blocking_reasons.join("、")}），打回相关组修复。`.slice(0, 1950);
    }
    return "";
  }

  function _formatElapsedSec(sec) {
    const sTotal = Math.max(1, Math.floor(Number(sec || 0)));
    if (sTotal < 60) return `${sTotal}s`;
    const m = Math.floor(sTotal / 60);
    const s = sTotal % 60;
    return `${m}m${s < 10 ? "0" : ""}${s}s`;
  }

  function _detectBackendWork() {
    if (!snapshot) {
      return {
        active: false,
        label: "",
        detail: "",
        kind: "backend",
        stageLabel: "",
        currentTaskTitle: "",
        groupId: "",
        elapsedSec: null,
        verifyingCount: 0,
      };
    }
    const activeItems = [];
    const activeGids = new Set();
    for (const [gid, gObj] of Object.entries(snapshot.groups || {})) {
      for (const [tid, it] of Object.entries(gObj?.items || {})) {
        if (it && _isActiveItemState(it.state)) {
          activeItems.push({ gid, tid, title: it.title || tid, disc: it.discipline || "" });
          activeGids.add(gid);
        }
      }
    }
    const arList = Array.isArray(snapshot.active_autoruns) ? snapshot.active_autoruns : [];
    const qaRun = extractActiveQaFinalRun(arList);
    const hasAutoruns = _hasActiveAutoruns(arList);
    const isBusyFlag = Boolean(snapshot.busy);
    const verifyingCount = Number(snapshot?.integration?.counts?.verifying || 0);
    if (!isBusyFlag && !hasAutoruns && activeItems.length === 0 && verifyingCount <= 0) {
      return {
        active: false,
        label: "",
        detail: "",
        kind: "backend",
        stageLabel: "",
        currentTaskTitle: "",
        groupId: "",
        elapsedSec: null,
        verifyingCount: 0,
      };
    }
    const primaryAr = arList.find(
      (r) => r && typeof r === "object" && (r.stage_label || r.current_task_title)
    ) || arList[0] || null;
    const arObj = primaryAr && typeof primaryAr === "object" ? primaryAr : null;
    const stageLabel = String(arObj?.stage_label || "").trim();
    const curTaskTitle = String(arObj?.current_task_title || "").trim();
    const curGroupId = String(arObj?.current_group_id || arObj?.group_id || "").trim();
    const arLabel = String(arObj?.label || (typeof primaryAr === "string" ? primaryAr : "") || "").trim();
    const arElapsedSec = (typeof arObj?.elapsed_sec === "number" && Number.isFinite(arObj.elapsed_sec) && arObj.elapsed_sec >= 0)
      ? arObj.elapsed_sec
      : null;

    if (qaRun && activeItems.length === 0) {
      return {
        active: true,
        kind: "backend",
        label: qaRun.label || "正在运行终检（QA-FINAL）",
        detail: qaRun.stageLabel || "正在执行构建冒烟、历史合流包复验与独立总 QA 终审…",
        stageLabel: qaRun.stageLabel || "",
        currentTaskTitle: "",
        groupId: "__total__",
        elapsedSec: arElapsedSec,
        verifyingCount,
      };
    }
    if (curTaskTitle || activeItems.length > 0) {
      const first = activeItems[0] || null;
      const discZh = first ? (labels[first.disc] || first.disc || "") : "";
      const displayTitle = curTaskTitle || first?.title || "";
      const displayGid = curGroupId || first?.gid || "";
      if (activeGids.size > 1) {
        const detailParts = [];
        if (stageLabel) detailParts.push(stageLabel);
        detailParts.push(`${displayTitle}${discZh ? `（${discZh}）` : ""} 等 ${activeItems.length} 项进行中`);
        return {
          active: true,
          kind: "backend",
          label: `AI 正在并行执行 ${activeGids.size} 组任务`,
          detail: detailParts.join(" · "),
          stageLabel,
          currentTaskTitle: displayTitle,
          groupId: displayGid,
          elapsedSec: arElapsedSec,
          verifyingCount,
        };
      }
      const detailParts = [];
      if (stageLabel) detailParts.push(stageLabel);
      const locPart = `${discZh ? `${discZh} · ` : ""}${displayGid}${activeItems.length > 1 ? ` · 共 ${activeItems.length} 项` : ""}`.trim();
      if (locPart) detailParts.push(locPart);
      return {
        active: true,
        kind: "backend",
        label: `AI 正在执行：${displayTitle}`,
        detail: detailParts.join(" · "),
        stageLabel,
        currentTaskTitle: displayTitle,
        groupId: displayGid,
        elapsedSec: arElapsedSec,
        verifyingCount,
      };
    }
    if (verifyingCount > 0 && !stageLabel) {
      return {
        active: true,
        kind: "backend",
        label: arLabel || "正在执行总合流验证",
        detail: `${verifyingCount} 个任务包合流校验中（构建冒烟与接缝核验）`,
        stageLabel: `合流验证中（${verifyingCount} 包）`,
        currentTaskTitle: "",
        groupId: curGroupId,
        elapsedSec: arElapsedSec,
        verifyingCount,
      };
    }
    const arHint = curGroupId || arLabel || "";
    const arName = curGroupId && curGroupId !== "__total__" ? _getGroupDisplayName(curGroupId) : "";
    return {
      active: true,
      kind: "backend",
      label: arName ? `AI 正在执行：${arName}` : (arLabel || "AI 正在后台执行任务…"),
      detail: stageLabel || (arList.length > 1 ? `共 ${arList.length} 个后台任务推进中` : "正在等待模型返回与自动校验"),
      stageLabel,
      currentTaskTitle: "",
      groupId: curGroupId,
      elapsedSec: arElapsedSec,
      verifyingCount,
    };
  }

  function _ensureTopLoadingBar() {
    if (topLoadingBar) return topLoadingBar;
    if (typeof document === "undefined") return null;
    const existing = typeof document.getElementById === "function"
      ? document.getElementById("exec-top-loading-bar")
      : null;
    if (existing) {
      topLoadingBar = existing;
      return topLoadingBar;
    }
    if (typeof document.createElement !== "function") return null;
    const bar = document.createElement("div");
    bar.id = "exec-top-loading-bar";
    bar.className = "top-loading-bar";
    bar.setAttribute?.("aria-hidden", "true");
    if (document.body && typeof document.body.prepend === "function") {
      document.body.prepend(bar);
    } else if (board && typeof board.before === "function") {
      board.before(bar);
    } else if (board?.parentNode?.insertBefore) {
      board.parentNode.insertBefore(bar, board);
    }
    topLoadingBar = bar;
    return topLoadingBar;
  }

  function _syncElapsedTimer(active, startedAt) {
    if (!active || !startedAt) {
      if (elapsedTimer) {
        clearInterval(elapsedTimer);
        elapsedTimer = null;
      }
      return;
    }
    if (elapsedTimer) return;
    if (typeof setInterval !== "function") return;
    elapsedTimer = setInterval(() => {
      const el = typeof document !== "undefined" && typeof document.getElementById === "function"
        ? document.getElementById("exec-working-elapsed")
        : null;
      if (!el) {
        if (!busyAction && !backendBusySince) {
          clearInterval(elapsedTimer);
          elapsedTimer = null;
        }
        return;
      }
      const base = busyAction?.startedAt || backendBusySince || Date.now();
      el.textContent = `已运行 ${_formatElapsed(base)}`;
    }, 1000);
  }

  function _syncWorkingIndicators() {
    const backendWork = _detectBackendWork();
    if (backendWork.active) {
      const now = Date.now();
      if (backendWork.elapsedSec != null && backendWork.elapsedSec >= 0) {
        const expectedSince = now - Math.round(backendWork.elapsedSec * 1000);
        if (!backendBusySince || Math.abs(backendBusySince - expectedSince) > 4000) {
          backendBusySince = expectedSince;
        }
      } else if (!backendBusySince) {
        backendBusySince = now;
      }
    } else {
      backendBusySince = 0;
    }
    const barActive = Boolean(loadingInitial || busy || busyAction || backendWork.active);
    const bar = _ensureTopLoadingBar();
    if (bar && bar.classList) {
      bar.classList.toggle("active", barActive);
    }
    const bannerActive = Boolean(busyAction || backendWork.active);
    const startedAt = (backendWork.active && backendWork.elapsedSec != null && backendBusySince)
      ? backendBusySince
      : (busyAction?.startedAt || backendBusySince || 0);
    _syncElapsedTimer(bannerActive, startedAt);
    return { backendWork, bannerActive, startedAt };
  }

  function _renderWorkingBanner(stateInfo) {
    const info = stateInfo || _syncWorkingIndicators();
    if (!info.bannerActive) return "";
    const isLocal = Boolean(busyAction);
    const isRework = Boolean(busyAction && (busyAction.action === "autorun_rework" || busyAction.key.includes("rework")));
    const cls = isRework ? "is-rework" : (!isLocal ? "is-backend" : "");
    const bw = info.backendWork || {};
    const hasConcreteBackend = Boolean(
      bw.active && (
        bw.stageLabel
        || bw.currentTaskTitle
        || bw.verifyingCount > 0
        || (bw.label && bw.label !== "AI 正在后台执行任务…")
      )
    );
    const title = hasConcreteBackend
      ? bw.label
      : (isLocal ? busyAction.label : bw.label);
    const detail = hasConcreteBackend
      ? (bw.detail || (isLocal && busyAction.label !== title ? busyAction.label : ""))
      : (isLocal
          ? (notice && notice !== title ? notice : "请求正在处理中，请勿关闭页面")
          : bw.detail);
    const elapsedText = bw.active && bw.elapsedSec != null && bw.elapsedSec >= 1
      ? `已运行 ${_formatElapsedSec(bw.elapsedSec)}`
      : (info.startedAt ? `已运行 ${_formatElapsed(info.startedAt)}` : "已运行 1s");
    return `<div id="exec-working-banner" class="exec-working-banner ${cls}" role="status" aria-live="polite">
      <div class="exec-working-row">
        <div class="exec-working-main">
          <span class="exec-pulse-dot" aria-hidden="true"></span>
          <span class="exec-spinner-sm" aria-hidden="true"></span>
          <span class="exec-working-title">${esc(title)}</span>
          ${detail ? `<span class="exec-working-detail">${esc(detail)}</span>` : ""}
        </div>
        <span id="exec-working-elapsed" class="exec-elapsed-pill">${esc(elapsedText)}</span>
      </div>
      <div class="exec-indeterminate-rail" aria-hidden="true"></div>
    </div>`;
  }

  function _setBusyAction(action, taskId, label) {
    busyAction = {
      key: `${action}:${taskId || ""}`,
      action,
      taskId: taskId || "",
      label: label || `正在执行 ${actionLabels[action] || action}…`,
      startedAt: Date.now(),
    };
  }

  function _clearBusyAction() {
    busyAction = null;
  }

  function _isBtnBusy(action, taskId = "") {
    if (!busyAction) return false;
    return busyAction.action === action && String(busyAction.taskId || "") === String(taskId || "");
  }
  let liveTopSlot = null;
  let liveFrame = null;
  let liveEmpty = null;
  let liveCurrentSrc = "";
  let liveCurrentProject = "";
  let playPkgCache = { project: "", checkedAt: 0, url: "", label: "" };

  const selected = (project, version) => project
    ? { project, version: version || null, url: `/api/projects/${encodeURIComponent(project)}/execution` }
    : null;

  const activeGroup = () => snapshot?.groups[selectedGroupId];

  function artifactFileUrl(groupId, taskId, relPath, version) {
    if (!selection) return "";
    const qs = new URLSearchParams({
      group_id: groupId,
      task_id: taskId,
      path: relPath,
    });
    if (version != null) qs.set("version", String(version));
    return `${withApiBase(selection.url)}/artifact-file?${qs.toString()}`;
  }

  function formatBytes(n) {
    const num = Number(n || 0);
    if (num < 1024) return `${num} B`;
    if (num < 1024 * 1024) return `${(num / 1024).toFixed(1)} KB`;
    return `${(num / (1024 * 1024)).toFixed(2)} MB`;
  }

  function classifyFile(file) {
    if (file.kind) return file.kind;
    const low = String(file.path || "").toLowerCase();
    if (/\.(svg|png|jpg|jpeg|webp|gif)$/.test(low)) return "image";
    if (/\.(wav|mp3|ogg|flac|m4a)$/.test(low)) return "audio";
    if (/\.(html|htm)$/.test(low)) return "html";
    if (/\.(ts|tsx|js|jsx|py|cs|cpp|gd|css|json|yaml|yml)$/.test(low)) return "code";
    return "text";
  }

  function findLatestArtifactHtmlUrl() {
    if (!snapshot) return null;
    const entries = Object.values(snapshot.groups || {});
    for (const gObj of entries) {
      const items = Object.values(gObj?.items || {});
      for (const it of items) {
        const files = it?.artifact?.files || [];
        const htmlFile = files.find((f) => /(?:^|\/)index\.html?$/i.test(String(f.path || "")))
          || files.find((f) => /\.html?$/i.test(String(f.path || "")));
        if (htmlFile) {
          return {
            url: artifactFileUrl(gObj.group_id, it.task_id, htmlFile.path, it.artifact.version),
            label: `${it.task_id} · ${htmlFile.path}`,
          };
        }
      }
    }
    return null;
  }

  async function resolvePlayWindowUrl(projectId) {
    const cleanPid = String(projectId || "").trim();
    if (!cleanPid) return { project: "", checkedAt: Date.now(), url: "", label: "" };
    const now = Date.now();
    if (playPkgCache.project === cleanPid && now - playPkgCache.checkedAt < 8000 && playPkgCache.url) {
      return playPkgCache;
    }
    const prefix = "/execution";
    // 严格隔离：只允许加载当前项目自己的总工程实时预览或本项目制品 HTML，严禁跨项目回退到仓库归档示例包（如西游）
    try {
      const lpResp = await fetch(`${prefix}/api/projects/${encodeURIComponent(cleanPid)}/live-preview`);
      if (lpResp.ok) {
        const lp = await lpResp.json();
        if (lp && lp.available && lp.entry_url) {
          playPkgCache = {
            project: cleanPid,
            checkedAt: now,
            url: `${prefix}${lp.entry_url}`,
            label: `${snapshot?.project_name || cleanPid} · 当前总工程实时试玩`,
          };
          return playPkgCache;
        }
      }
    } catch (_) { /* ignore */ }
    const latestArt = snapshot?.project_id === cleanPid ? findLatestArtifactHtmlUrl() : null;
    if (latestArt && latestArt.url) {
      playPkgCache = {
        project: cleanPid,
        checkedAt: now,
        url: latestArt.url,
        label: `${snapshot?.project_name || cleanPid} · ${latestArt.label}`,
      };
      return playPkgCache;
    }
    playPkgCache = { project: cleanPid, checkedAt: now, url: "", label: "" };
    return playPkgCache;
  }

  function ensureLiveHost() {
    if (liveHost || !board || !board.parentNode || typeof document.createElement !== "function") return liveHost;
    const host = document.createElement("section");
    host.id = "exec-live-host";
    host.className = "game-card";
    host.style.cssText = "display:none;margin-bottom:12px;overflow:hidden;border:1px solid rgba(108,184,140,0.28);background:#121418;";
    host.innerHTML = `
      <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;padding:8px 14px;border-bottom:1px solid rgba(255,255,255,0.08);background:rgba(255,255,255,0.02);flex-wrap:wrap;">
        <div style="display:flex;align-items:center;gap:8px;font-size:12.5px;">
          <span style="display:inline-block;width:7px;height:7px;border-radius:50%;background:var(--ok,#6cb88c);box-shadow:0 0 0 3px rgba(108,184,140,0.2);"></span>
          <strong style="color:var(--text,#f2efe8);">实时游戏试玩窗</strong>
          <span id="exec-live-caption" style="color:var(--text-muted,#98968e);font-size:11.5px;">加载中…</span>
        </div>
        <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
          <button type="button" class="quiet-btn btn-xs" data-live-mode="play">刷新试玩画面</button>
          <span style="opacity:0.3">|</span>
          <button type="button" class="quiet-btn btn-xs" data-live-h="340">小屏</button>
          <button type="button" class="quiet-btn btn-xs" data-live-h="480">适中</button>
          <button type="button" class="quiet-btn btn-xs" data-live-h="640">大屏</button>
          <button type="button" class="quiet-btn btn-xs" data-live-h="0">收起</button>
        </div>
      </div>
      <div id="exec-live-body" style="position:relative;width:100%;height:480px;background:#0e1013;">
        <div id="exec-live-empty" style="display:none;padding:24px;text-align:center;color:var(--text-muted,#98968e);font-size:13px;"></div>
        <iframe id="exec-live-frame" title="实时运营与游戏调试台" style="width:100%;height:100%;border:0;display:block;background:#0e1013;" sandbox="allow-scripts allow-same-origin" allow="fullscreen; gamepad"></iframe>
      </div>`;
    host.addEventListener("click", (ev) => {
      const mBtn = ev.target.closest?.("[data-live-mode]");
      if (mBtn) {
        liveWindowMode = mBtn.dataset.liveMode === "play" ? "play" : "screen";
        liveWindowHeight = mBtn.dataset.liveMode === "play" ? Math.max(liveWindowHeight || 560, 560) : (liveWindowHeight || 560);
        void syncLiveWindow(true);
        return;
      }
      const hBtn = ev.target.closest?.("[data-live-h]");
      if (hBtn) {
        liveWindowHeight = Number(hBtn.dataset.liveH || 0);
        void syncLiveWindow(false);
      }
    });
    if (typeof board.before === "function") {
      const topSlot = document.createElement("div");
      topSlot.id = "exec-top-slot";
      topSlot.addEventListener("input", saveDraft);
      topSlot.addEventListener("change", saveDraft);
      topSlot.addEventListener("click", handleBoardClick);
      board.before(topSlot);
      board.before(host);
      liveTopSlot = topSlot;
    } else if (board.parentNode.insertBefore) {
      board.parentNode.insertBefore(host, board);
    }
    liveHost = host;
    liveFrame = host.querySelector?.("#exec-live-frame") || null;
    liveEmpty = host.querySelector?.("#exec-live-empty") || null;
    return liveHost;
  }

  async function syncLiveWindow(forceReload = false) {
    const host = ensureLiveHost();
    if (!host) return;
    const shouldShow = Boolean(visible && selection && snapshot && !EXECUTION_SUMMARY);
    host.style.display = shouldShow ? "block" : "none";
    if (!shouldShow) return;

    const proj = selection.project;
    if (liveCurrentProject !== proj) {
      liveCurrentProject = proj;
      playPkgCache = { project: "", checkedAt: 0, url: "", label: "" };
      liveCurrentSrc = "";
      if (liveFrame) {
        liveFrame.src = "about:blank";
        liveFrame.style.display = "none";
      }
      forceReload = true;
    }

    const bodyWrap = host.querySelector?.("#exec-live-body");
    if (bodyWrap) bodyWrap.style.display = liveWindowHeight > 0 ? "block" : "none";
    if (bodyWrap && liveWindowHeight > 0) bodyWrap.style.height = `${liveWindowHeight}px`;

    host.querySelectorAll?.("[data-live-mode]").forEach((b) => {
      const active = b.dataset.liveMode === liveWindowMode;
      b.classList?.toggle("primary-btn", active);
      b.classList?.toggle("quiet-btn", !active);
    });
    host.querySelectorAll?.("[data-live-h]").forEach((b) => {
      const active = Number(b.dataset.liveH) === liveWindowHeight;
      b.classList?.toggle("is-active-filter", active);
    });

    if (liveWindowHeight === 0) return;
    const capEl = host.querySelector?.("#exec-live-caption");
    let nextSrc = "";
    let captionText = "常驻运行中 · 无需另开页面";
    if (liveWindowMode === "screen") {
      nextSrc = `/screen/?project=${encodeURIComponent(proj)}&embed=1`;
      captionText = `实时运行状态 · ${proj}（每 3 秒自动同步）`;
    } else {
      const resolved = await resolvePlayWindowUrl(proj);
      if (resolved.url) {
        nextSrc = resolved.url;
        captionText = resolved.label || "游戏画面实时预览";
      } else {
        if (liveFrame) {
          liveFrame.style.display = "none";
          if (liveCurrentSrc) liveFrame.src = "about:blank";
        }
        if (liveEmpty) {
          liveEmpty.style.display = "block";
          const projLabel = snapshot?.project_name || proj;
          liveEmpty.textContent = `当前项目「${projLabel}」尚未生成可试玩的 HTML 画面。待本项目产出并合入 index.html 后，这里会自动显示本项目实时画面。`;
        }
        if (capEl) capEl.textContent = "等待本项目产出画面";
        liveCurrentSrc = "";
        return;
      }
    }
    if (capEl) capEl.textContent = captionText;
    if (liveEmpty) liveEmpty.style.display = "none";
    if (liveFrame) {
      liveFrame.style.display = "block";
      if (forceReload || liveCurrentSrc !== nextSrc) {
        liveCurrentSrc = nextSrc;
        liveFrame.src = nextSrc;
      }
    }
  }

  function disconnect() {
    stream?.close();
    stream = null;
    live = false;
  }

  function close() {
    visible = false;
    disconnect();
    clearTimeout(leaseTimer);
    clearInterval(capacityTimer);
    capacityTimer = null;
    _syncElapsedTimer(false, 0);
    if (topLoadingBar?.classList) topLoadingBar.classList.remove("active");
    if (liveHost) liveHost.style.display = "none";
    if (liveTopSlot) liveTopSlot.innerHTML = "";
  }

  function open(project, version) {
    visible = true;
    if (!capacityTimer) {
      capacityTimer = setInterval(() => {
        if (!visible || !studioLayerActive || (typeof document !== "undefined" && document.hidden)) return;
        void refresh();
      }, 5000);
    }
    sync(project, version);
  }

  function sync(project, version) {
    if (!visible) return;
    const next = selected(project, version);
    if (next && selection?.project === project && (!version || selection.version === version)) {
      if (!stream) connect();
      void refresh();
      return;
    }
    disconnect();
    selection = next;
    snapshot = null;
    aiRoster = null;
    aiSettingsMeta = null;
    deadLettersList = null;
    recentEvents = [];
    lastAuxEventSeq = 0;
    const locGroup = _readRequestedGroupIdFromLocation();
    if (locGroup) pendingFocusGroupId = locGroup;
    selectedGroupId = pendingFocusGroupId || null;
    live = busy = false;
    loadingInitial = Boolean(selection);
    busyAction = null;
    qaFinalStageLabel = "";
    backendBusySince = 0;
    appliedRefreshSeq = 0;
    appliedStateClock = 0;
    _syncElapsedTimer(false, 0);
    error = notice = "";
    lastCommand = null;
    drafts.clear();
    lastQaFinalSig = "";
    modelOptionsCache.clear();
    selectedOverrideModels.clear();
    discipline = query = "";
    pendingOnly = false;
    producedOnly = false;
    render();
    if (selection) void refresh(true);
  }

  function connect() {
    if (!snapshot || stream || !selection || !visible) return;
    if (!studioLayerActive || (typeof document !== "undefined" && document.hidden)) return;
    const current = selection;
    const connection = new EventSource(`${withApiBase(current.url)}/events/stream?since_seq=${snapshot.last_event_seq}`);
    stream = connection;
    connection.onopen = () => {
      if (stream !== connection) return;
      live = true;
      const localQaInFlight = Boolean(busyAction && busyAction.action === "run_qa_final");
      if (_isQaFinalProgressNotice(notice) && !isQaFinalActivelyRunning(snapshot, localQaInFlight)) {
        notice = "";
      }
      status.textContent = resolveExecutionStatusText({
        isBusy: busy,
        activeBusyAction: busyAction,
        noticeText: notice,
        snap: snapshot,
        localQaFinalInFlight: localQaInFlight,
      });
    };
    connection.onerror = () => {
      if (stream !== connection) return;
      live = false;
      void refresh();
    };
    connection.addEventListener("execution", (event) => {
      if (selection === current && Number(event.lastEventId) > (snapshot?.last_event_seq ?? 0)) void refresh(true);
    });
  }

  async function refreshAux(current) {
    try {
      const reqSince = Math.max(0, lastAuxEventSeq);
      const [aiData, evData] = await Promise.all([
        apiGet(`${current.url}/ai-settings`).catch(() => null),
        apiGet(`${current.url}/events?since_seq=${reqSince}`).catch(() => null),
      ]);
      if (current !== selection) return false;
      let auxChanged = false;
      if (aiData?.roster) {
        const nextRosterJson = JSON.stringify(aiData.roster);
        if (!aiRoster || JSON.stringify(aiRoster) !== nextRosterJson) auxChanged = true;
        aiRoster = aiData.roster;
        aiSettingsMeta = aiData;
      }
      if (Array.isArray(evData?.events)) {
        const prevTopSeq = recentEvents[0]?.seq ?? -1;
        const prevLen = recentEvents.length;
        const incoming = evData.events;
        let maxSeq = lastAuxEventSeq;
        for (const ev of incoming) {
          const seqNum = Number(ev?.seq ?? 0);
          if (seqNum > maxSeq) maxSeq = seqNum;
        }
        if (reqSince === 0) {
          recentEvents = incoming.slice(-24).reverse();
        } else if (incoming.length > 0) {
          const bySeq = new Map();
          for (const ev of recentEvents) {
            if (ev && ev.seq !== undefined) bySeq.set(Number(ev.seq), ev);
          }
          for (const ev of incoming) {
            if (ev && ev.seq !== undefined) bySeq.set(Number(ev.seq), ev);
          }
          recentEvents = Array.from(bySeq.values())
            .sort((a, b) => Number(b?.seq ?? 0) - Number(a?.seq ?? 0))
            .slice(0, 24);
        }
        if (maxSeq > lastAuxEventSeq) lastAuxEventSeq = maxSeq;
        const nextTopSeq = recentEvents[0]?.seq ?? -1;
        if (prevLen !== recentEvents.length || prevTopSeq !== nextTopSeq) auxChanged = true;
      }
      return auxChanged;
    } catch {
      /* ignore aux errors */
      return false;
    }
  }

  async function refresh(force = false) {
    const current = selection;
    if (!current) return;
    const myReqSeq = ++refreshSeq;
    const isInitial = !snapshot;
    if (isInitial) {
      loadingInitial = true;
      _syncWorkingIndicators();
    }
    try {
      const data = await apiGet(current.url);
      if (current !== selection || !visible || (current.version && data.spec_version !== current.version)) return;
      if (myReqSeq < appliedRefreshSeq) return;
      if (!current.version && data.spec_version) current.version = data.spec_version;
      if (snapshot && data.last_event_seq < snapshot.last_event_seq) return;
      const inClock = Number(data.state_clock || 0);
      if (
        snapshot
        && data.last_event_seq === snapshot.last_event_seq
        && inClock > 0
        && appliedStateClock > 0
        && inClock < appliedStateClock
      ) {
        return;
      }
      appliedRefreshSeq = myReqSeq;
      if (inClock > 0) appliedStateClock = Math.max(appliedStateClock, inClock);
      const clearedTransientError = Boolean(
        error &&
          (errorCode === "ERR_EXEC_UNAVAILABLE" ||
            errorCode === "ERR_EXEC_TIMEOUT" ||
            _isNotYetInL3Error(error, errorCode) ||
            !snapshot ||
            /ERR_EXEC_UNAVAILABLE|ERR_EXEC_TIMEOUT|Failed to fetch|NetworkError|不可达|响应超时/.test(error))
      );
      if (clearedTransientError) {
        error = "";
        errorCode = "";
      }
      const changed = force || clearedTransientError || !snapshot || data.last_event_seq > snapshot.last_event_seq
          || data.mutable !== snapshot.mutable || data.can_dispatch !== snapshot.can_dispatch
          || data.dispatch_blocker !== snapshot.dispatch_blocker
          || data.worker_mode !== snapshot.worker_mode
          || Boolean(data.paused) !== Boolean(snapshot.paused)
          || Boolean(data.authorization_revoked) !== Boolean(snapshot.authorization_revoked)
          || Boolean(data.busy) !== Boolean(snapshot.busy)
          || Number(data.active_autorun_rev || 0) !== Number(snapshot.active_autorun_rev || 0)
          || JSON.stringify(data.active_autoruns || null) !== JSON.stringify(snapshot.active_autoruns || null)
          || JSON.stringify(data.remote || null) !== JSON.stringify(snapshot.remote || null)
          || data.plan.graph_sha256 !== snapshot.plan.graph_sha256
          || data.plan.error !== snapshot.plan.error
          || JSON.stringify(data.capacity.slots) !== JSON.stringify(snapshot.capacity.slots)
          || data.capacity.pending_review.count !== snapshot.capacity.pending_review.count
          || JSON.stringify(data.capacity.budget) !== JSON.stringify(snapshot.capacity.budget)
          || JSON.stringify(data.plan.groups) !== JSON.stringify(snapshot.plan.groups)
          || JSON.stringify(data.integration || null) !== JSON.stringify(snapshot.integration || null);
      if (isInitial) loadingInitial = false;
      if (changed) {
        snapshot = data;
        syncQaFinalDrafts(snapshot?.integration?.qa_final);
        if (pendingFocusGroupId) {
          if (data.groups && data.groups[pendingFocusGroupId]) selectedGroupId = pendingFocusGroupId;
          pendingFocusGroupId = "";
        }
        render();
        emitL3Summary();
        // 辅助接口（AI 阵容与事件流）后台静默拉取，不再阻塞执行层首屏渲染
        void refreshAux(current).then((auxChanged) => {
          if (auxChanged && current === selection && visible) render();
        });
      } else {
        _syncWorkingIndicators();
      }
      connect();
    } catch (err) {
      if (current !== selection) return;
      loadingInitial = false;
      error = err.message;
      errorCode = err.errorCode || "";
      render();
    } finally {
      if (current === selection && isInitial && loadingInitial) {
        loadingInitial = false;
        _syncWorkingIndicators();
      }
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
      project_name: snapshot.project_name || selection?.project || null,
      spec_version: snapshot.spec_version,
      worker_mode: snapshot.worker_mode,
      approved,
      total,
      pending,
      groups_count: Object.keys(snapshot.groups || {}).length,
    });
    const verEl = document.getElementById("hdr-spec-version");
    if (verEl && snapshot.spec_version && typeof EXECUTION_ENTRY !== "undefined" && EXECUTION_ENTRY) {
      verEl.textContent = snapshot.spec_version;
    }
  }

  function isGroupDirty(groupId) {
    const pkgs = snapshot?.integration?.packages;
    if (Array.isArray(pkgs) && pkgs.length) {
      return pkgs.some((p) => p && p.group_id === groupId && p.status === "DIRTY");
    }
    const g = snapshot?.groups?.[groupId];
    return Boolean(Number(snapshot?.integration?.counts?.dirty || 0) > 0 && g?.delivery?.status === "MILESTONE_ACTIVE");
  }

  const ALWAYS_ALLOWED_ACTIONS = new Set([
    "dispatch", "sync", "autorun", "autorunreview", "autorun_chain",
    "dead_letters", "replay_dead_letter", "rebind_baseline",
    ...TOTAL_ACTIONS,
  ]);

  const btn = (action, task = "", muted = false, forceEnable = false) => {
    const grp = activeGroup();
    const allowDirtyReceive = action === "receive" && (forceEnable || (grp && isGroupDirty(grp.group_id)));
    const allowActivatePending = action === "activate" && grp?.delivery?.status === "TECH_ACCEPTED";
    const disabled = busy || (!forceEnable && !ALWAYS_ALLOWED_ACTIONS.has(action) && !allowDirtyReceive && !allowActivatePending && !grp?.mutable);
    const isLoading = _isBtnBusy(action, task);
    const label = isLoading
      ? `<span class="exec-btn-spinner" aria-hidden="true"></span>${esc(action === "autorun_rework" ? "返工执行中…" : "执行中…")}`
      : (actionLabels[action] || action);
    return `<button type="button" class="${muted ? "quiet-btn btn-xs" : "primary-btn btn-xs"}${isLoading ? " exec-btn-loading" : ""}" data-exec-action="${action}" data-task="${esc(task)}"
       ${disabled ? "disabled" : ""}>${label}</button>`;
  };

  function computeTotals() {
    const totals = { total: 0, approved: 0, missing: 0, pending: 0, executing: 0, authorized: 0, active: 0 };
    for (const entry of snapshot.plan.groups || []) {
      const group = snapshot.groups?.[entry.group_id];
      totals.total += entry.expected_items || 0;
      if (group) totals.authorized++;
      if (entry.status === "MILESTONE_ACTIVE") totals.active++;
      if (!group) totals.missing += entry.expected_items || 0;
      for (const row of group?.progress || []) {
        totals.approved += row.approved || 0;
        totals.missing += row.missing || 0;
        totals.pending += row.pending || 0;
        totals.executing += row.executing || 0;
      }
    }
    totals.pct = totals.total ? Math.round((totals.approved / totals.total) * 100) : 0;
    return totals;
  }

  /* 1. 顶部 4 格可视化 KPI（与第二层制作排程 1:1 对齐） */
  function renderKpiStrip(totals) {
    const cap = snapshot.capacity || {};
    const slots = cap.slots || {};
    const totalSlot = slots.total || { used: 0, limit: 10 };
    const slotPct = totalSlot.limit ? Math.round((totalSlot.used / totalSlot.limit) * 100) : 0;
    const budget = cap.budget || { cost_used: 0, cost_cap: 50, calls_used: 0, calls_cap: 2000 };
    const costPct = budget.cost_cap ? Math.min(100, Math.round((budget.cost_used / budget.cost_cap) * 100)) : 0;
    const hasRunnable = Object.values(snapshot.groups || {}).some((g) => g.mutable && !g.delivery);
    const waitingAuth = (snapshot.plan.groups || []).every((e) => !snapshot.groups?.[e.group_id]);
    const verifyingCount = Number(snapshot?.integration?.counts?.verifying || 0);
    const arList = Array.isArray(snapshot?.active_autoruns) ? snapshot.active_autoruns : [];
    const primaryAr = arList.find((r) => r && typeof r === "object" && (r.stage_label || r.label)) || arList[0] || null;
    const activePhaseLabel = verifyingCount > 0
      ? `合流验证中 ${verifyingCount}`
      : (primaryAr && typeof primaryAr === "object"
          ? String(primaryAr.stage_label || primaryAr.label || "自动推进中").trim()
          : (snapshot?.busy ? "自动推进中" : ""));
    const execProgressSub = totals.executing > 0
      ? `已通过 ${totals.approved} / ${totals.total} 项 · 制作中 ${totals.executing} · 待审核 ${totals.pending}`
      : activePhaseLabel
        ? `已通过 ${totals.approved} / ${totals.total} 项 · ${activePhaseLabel} · 待审核 ${totals.pending}`
        : `已通过 ${totals.approved} / ${totals.total} 项 · 制作中 0 · 待审核 ${totals.pending}`;
    const slotSubSuffix = (totalSlot.used === 0 && activePhaseLabel) ? ` · 后台：${activePhaseLabel}` : "";

    return `
      <section class="exec-kpi-strip" aria-label="执行层实时指标">
        <div class="kpi-card game-card gold-card">
          <div class="kpi-head">
            <span>执行产出进度</span>
            <strong class="num">${totals.pct}%</strong>
          </div>
          <div class="track"><div class="fill fill-gold" style="width:${totals.pct}%"></div></div>
          <div class="kpi-sub num">${esc(execProgressSub)}</div>
        </div>

        <div class="kpi-card game-card">
          <div class="kpi-head">
            <span>并发工位负载</span>
            <strong class="num">${totalSlot.used} / ${totalSlot.limit}</strong>
          </div>
          <div class="track"><div class="fill fill-steel" style="width:${slotPct}%"></div></div>
          <div class="kpi-sub num">技术 ${slots.tech?.used ?? 0}/${slots.tech?.limit ?? 2} · 程序 ${slots.system?.used ?? 0}/${slots.system?.limit ?? 4} · 叙事 ${slots.narrative?.used ?? 0}/${slots.narrative?.limit ?? 3} · 美术 ${slots.art?.used ?? 0}/${slots.art?.limit ?? 3} · 音频 ${slots.audio?.used ?? 0}/${slots.audio?.limit ?? 2}${esc(slotSubSuffix)}</div>
        </div>

        <div class="kpi-card game-card">
          <div class="kpi-head">
            <span>执行预算与调用</span>
            <strong class="num">$${Number(budget.cost_used || 0).toFixed(2)}</strong>
          </div>
          <div class="track"><div class="fill fill-ok" style="width:${costPct}%"></div></div>
          <div class="kpi-sub num">已调用 ${budget.calls_used || 0} / ${budget.calls_cap || 2000} 次 · 上限 $${Number(budget.cost_cap || 50).toFixed(0)}</div>
        </div>

        <div class="kpi-card game-card">
          <div class="kpi-head">
            <span>执行控制台 · ${snapshot.worker_mode === "api" ? "实机 AI" : snapshot.worker_mode === "cli" ? "本地 CLI" : "Mock 仿真"}</span>
            <strong class="num">${totals.authorized} / ${(snapshot.plan.groups || []).length} 组</strong>
          </div>
          <div class="kpi-gate-actions">
            ${hasRunnable ? (snapshot.paused ? renderPausedActionHint() : `${btn("autorunreview", "")}${btn("autorun", "", true)}${btn("autorun_chain", "", true)}`) : ""}
            ${waitingAuth ? `<button type="button" class="primary-btn btn-xs" data-exec-action="g1">← 去第二层确认并派单</button>` : ""}
            ${snapshot.remote_role === "execution" ? btn("sync", "", true) : ""}
            ${EXECUTION_ENTRY && !IN_STUDIO ? `<button type="button" class="quiet-btn btn-xs" data-exec-action="loadhandoff">+ 加载交接包</button>` : ""}
            <button type="button" class="quiet-btn btn-xs" data-exec-action="refresh">↻ 刷新</button>
            <a class="quiet-btn btn-xs" href="/screen/" target="_blank" rel="noopener">进度大屏 ↗</a>
          </div>
        </div>
      </section>
      ${renderExecutionPauseBanner(snapshot)}
      ${snapshot.authorization_revoked ? `<div class="exec-banner-alert" role="alert">⛔ 编排层已撤回执行授权（authorization_revoked=true），请前往第二层确认状态后再重新派发。</div>` : ""}
      ${Array.isArray(cap.freeze_reasons) && cap.freeze_reasons.length ? `<div class="exec-banner-warn">冻结原因：${esc(cap.freeze_reasons.join("；"))}</div>` : ""}
      ${Array.isArray(cap.capacity_wait) && cap.capacity_wait.length ? `<div class="exec-banner-warn">容量背压等待：${esc(cap.capacity_wait.join("；"))}</div>` : ""}
      ${budget.blocked ? `<div class="exec-error" role="alert">${esc(budget.reason)}</div>` : ""}
      ${hasRunnable && !snapshot.paused ? `<details class="exec-sub-panel" data-details="autorun-opts" style="margin-bottom:12px;">
        <summary>自动推进参数与 R-01 跨组链式推进配置（并发 ${autorunMaxWorkers} · ${autorunResetRetries ? "重置重试" : "保留重试计数"}）</summary>
        <div class="exec-inline-ctrl">
          <label>并发工位 max_workers <input type="number" min="1" max="8" value="${autorunMaxWorkers}" data-exec-opt="max_workers" style="width:64px" /></label>
          <label><input type="checkbox" data-exec-opt="reset_retries" ${autorunResetRetries ? "checked" : ""} /> 启动前重置重试计数（reset_retries）</label>
          <span style="opacity:0.4">|</span>
          <label>链式最大组数 <input type="number" min="1" max="20" value="${chainMaxGroups}" data-exec-opt="chain_max_groups" style="width:64px" /></label>
          <label>链式时长上限(秒) <input type="number" min="60" max="14400" step="60" value="${chainMaxDurationSec}" data-exec-opt="chain_max_duration" style="width:86px" /></label>
          <label><input type="checkbox" data-exec-opt="chain_approve_pending" ${chainApprovePending ? "checked" : ""} /> 链式自动批准待审项</label>
          ${btn("autorun_chain", "", false)}
        </div>
      </details>` : ""}`;
  }

  /* 2. 执行层拓扑管线可视化（即使未派单也完整呈现所有执行组、依赖流向与任务节点） */
  function renderPipelineGraph() {
    const groups = snapshot.plan.groups || [];
    if (!groups.length) {
      return `<section class="game-card exec-section"><p class="exec-note">当前项目暂无执行计划分组，请先在第二层确认技术方案并派单。</p></section>`;
    }

    // 按拓扑层级分列（第 0 列无前置依赖，后续列按最大前置层级 + 1）
    const levelMap = new Map();
    const byId = new Map(groups.map((g) => [g.group_id, g]));
    const getLevel = (gid, seen = new Set()) => {
      if (levelMap.has(gid)) return levelMap.get(gid);
      if (seen.has(gid)) return 0;
      seen.add(gid);
      const entry = byId.get(gid);
      const deps = (entry?.depends_on || []).filter((d) => byId.has(d));
      const lv = deps.length ? 1 + Math.max(...deps.map((d) => getLevel(d, seen))) : 0;
      levelMap.set(gid, lv);
      return lv;
    };
    groups.forEach((g) => getLevel(g.group_id));
    const maxLv = Math.max(0, ...levelMap.values());
    const cols = Array.from({ length: maxLv + 1 }, () => []);
    groups.forEach((g) => cols[levelMap.get(g.group_id) || 0].push(g));

    const stageNames = ["阶段 1 · 基础工程搭建", "阶段 2 · 分模块并行生产", "阶段 3 · 下游整合交付", "阶段 4 · 运行时联调与终检"];

    const colsHtml = cols
      .map(
        (colEntries, idx) => `
          <div class="exec-pipe-col">
            <div class="exec-pipe-col-head">
              <span>${esc(stageNames[idx] || `阶段 ${idx + 1}`)}</span>
              <span class="exec-pipe-count">${colEntries.length} 组</span>
            </div>
            <div class="exec-pipe-nodes">
              ${colEntries
                .map((entry) => {
                  const liveGroup = snapshot.groups?.[entry.group_id];
                  const isSelected = entry.group_id === selectedGroupId;
                  const approved = (liveGroup?.progress || []).reduce((s, r) => s + r.approved, 0);
                  const total = entry.expected_items || entry.task_ids.length || 1;
                  const pct = Math.round((approved / total) * 100);
                  const canAuto = Boolean(liveGroup && liveGroup.mutable && !liveGroup.delivery && !snapshot.paused);
                  return `
                    <article class="exec-pipe-node ${isSelected ? "is-selected" : ""}" data-group-id="${esc(entry.group_id)}" data-group-state="${esc(entry.status)}">
                      <div class="exec-between">
                        <strong class="exec-id">${esc(entry.group_id)}</strong>
                        <span class="exec-state-pill st-${esc(entry.status)}">${esc(labels[entry.status] || entry.status)}</span>
                      </div>
                      <div class="exec-pipe-meta">
                        <span>里程碑 <code>${esc(entry.checkpoint || "—")}</code></span>
                        <span class="num">${approved} / ${total} 通过</span>
                      </div>
                      <div class="track" style="margin:6px 0;"><div class="fill fill-gold" style="width:${pct}%"></div></div>
                      <div class="exec-task-chips">
                        ${(entry.task_ids || []).map((tid) => `<span class="exec-task-chip">${esc(tid)}</span>`).join("")}
                      </div>
                      ${entry.depends_on?.length ? `<div class="exec-pipe-dep">前置：${esc(entry.depends_on.join("、"))}</div>` : ""}
                      <div class="exec-actions">
                        ${canAuto ? `${btn("autorunreview", entry.group_id)}${btn("autorun", entry.group_id, true)}` : ""}
                        ${snapshot.paused && liveGroup && liveGroup.mutable && !liveGroup.delivery ? renderPausedActionHint() : ""}
                        ${entry.can_dispatch ? btn("dispatch", entry.group_id) : ""}
                        ${liveGroup ? `<button class="quiet-btn btn-xs" type="button" data-exec-action="select" data-task="${esc(entry.group_id)}">${isSelected ? "当前选中" : "查看与检验"}</button>` : `<button class="quiet-btn btn-xs" type="button" data-exec-action="g1">等待第二层派发 →</button>`}
                      </div>
                    </article>`;
                })
                .join("")}
            </div>
          </div>`
      )
      .join(`<div class="exec-pipe-arrow" aria-hidden="true">→</div>`);

    return `
      <section class="game-card exec-section" aria-label="执行层任务组流向图">
        <div class="exec-section-head">
          <div>
            <h2>执行层产线拓扑 · E1 授权与总合流流向</h2>
            <p class="exec-note">展示从第二层编排授权（E1）到第三层各执行组生产、审校、打包提交总合流器增量合入总工程的完整流水线。</p>
          </div>
          <span class="exec-badge-mono">协议 ${esc(snapshot.interface_version || "exec-v2")} · 事件 #${snapshot.last_event_seq || 0}</span>
        </div>
        ${snapshot.plan.error ? `<p class="exec-error" role="alert">${esc(snapshot.plan.error)}</p>` : ""}
        <div class="exec-pipe-board">${colsHtml}</div>
      </section>`;
  }

  /* 3. 四工种 AI 执行军团与槽位可视化看板 */
  function renderAiRosterPanel() {
    if (!aiRoster) return "";
    const prodByDisc = {};
    for (const p of aiRoster.producers || []) {
      (prodByDisc[p.discipline] = prodByDisc[p.discipline] || []).push(p);
    }
    const slots = snapshot.capacity?.slots || {};
    const discCards = ["system", "narrative", "art", "audio"]
      .map((disc) => {
        const prods = prodByDisc[disc] || [];
        const rev = (aiRoster.reviewers || {})[disc] || {};
        const sl = slots[disc] || { used: 0, limit: 3 };
        const prodText = prods
          .map((p) => `${p.provider === "mock" ? "Mock" : `${p.provider}${p.model ? ` · ${p.model}` : ""}`}`)
          .join(" / ");
        const revText = rev.provider === "mock" ? "Mock" : `${rev.provider || "—"}${rev.model ? ` · ${rev.model}` : ""}`;
        return `
          <article class="exec-roster-card">
            <div class="exec-between">
              <strong>${DISC_SUIT[disc] || "✦"} ${labels[disc]}</strong>
              <span class="exec-badge-mono">工位 ${sl.used}/${sl.limit}</span>
            </div>
            <div class="exec-roster-line"><span class="exec-roster-k">执行</span><code>${esc(prodText || "未配置")}</code></div>
            <div class="exec-roster-line"><span class="exec-roster-k">审校</span><code>${esc(revText)}</code></div>
          </article>`;
      })
      .join("");

    const disp = aiRoster.dispatch || {};
    const mrg = aiRoster.merge || {};
    const tqa = aiRoster.total_qa || {};
    const locked = Boolean(aiSettingsMeta?.roster_locked);
    return `
      <section class="game-card exec-section" aria-label="执行层 AI 阵容">
        <div class="exec-section-head">
          <div>
            <h2>执行层 AI 生产与异构审校阵容${locked ? " · 🔒 运行锁定中" : ""}</h2>
            <p class="exec-note">调度：<code>${esc(disp.provider || "mock")}${disp.model ? ` · ${esc(disp.model)}` : ""}</code> · 合流：<code>${esc(mrg.provider || "mock")}${mrg.model ? ` · ${esc(mrg.model)}` : ""}</code> · 总合流QA：<code>${esc(tqa.provider || "mock")}${tqa.model ? ` · ${esc(tqa.model)}` : ""}</code>${tqa.fallback_model ? `（降级 <code>${esc(tqa.fallback_model)}</code>）` : ""}</p>
          </div>
          <div class="exec-actions" style="margin:0;">
            <button type="button" class="quiet-btn btn-xs" data-exec-action="editl3roster">本层 11 角色配置</button>
            ${IN_STUDIO ? `<button type="button" class="quiet-btn btn-xs" data-exec-action="openmodels">Studio 模型中心 →</button>` : ""}
          </div>
        </div>
        <div class="exec-roster-grid">${discCards}</div>
      </section>`;
  }

  /* 4. 实时执行事件流可视化 */
  function renderLiveEventsCard() {
    const eventNames = {
      group_dispatched: "收到编排授权 · 开启分组",
      candidate_ready: "已生成待交付候选包",
      item_authorized: "子项开始制作",
      candidate_invalidated: "旧交付包已作废",
      task_package_delivered: "已提交交付包",
      task_package_tech_result: "技术验收结果",
      project_review_result: "合入生效结果",
      total_package_submitted: "已提交总合流器",
      total_merge_verified: "总合流验证通过",
      total_merge_rejected: "总合流退回",
      total_package_merged: "已合入总工程",
      total_package_superseded: "改版替代",
      total_completion_declared: "已宣布全部交完",
      qa_final_completed: "终检完成",
      total_accepted: "总验收通过",
      total_rejected: "总验收打回",
      seam_verify_passed: "接缝核验通过",
      seam_verify_failed: "接缝核验失败",
      seam_rework_limit_reached: "接缝返工达上限",
      autorun_retries_reset: "已重置自动重试计数",
      baseline_rebound: "已重绑技术基线",
      criteria_change_request: "已提交验收标准变更 (CCR)",
      version_restored: "已回退历史版本",
      authorization_auto_renewed: "上游授权自动续签",
      authorization_renewal_escalated: "上游授权续签升级人工",
      release_delivery_revoked: "已退回修改",
      artifact_state_changed: "产出状态更新",
      orchestrator_notice: "编排同步通知",
    };
    const cleanRows = recentEvents.filter((ev) => {
      const et = String(ev?.event_type || "").trim();
      if (!et || et === "exec_status") return false;
      if (et === snapshot?.project_id || et.startsWith("proj-")) return false;
      return true;
    });
    const rows = cleanRows.slice(0, 10);
    return `
      <section class="game-card exec-section" aria-label="实时执行事件流">
        <div class="exec-section-head">
          <h2>执行层实时动态（最近 ${rows.length} 条）</h2>
          <span class="exec-badge-mono">${live ? "● SSE 实时在线" : "○ 轮询同步中"}</span>
        </div>
        ${
          rows.length
            ? `<ol class="exec-event-list">${rows
                .map(
                  (ev) => `
                    <li>
                      <span class="exec-badge-mono">#${ev.seq}</span>
                      <span>${esc(
                        ev.event_type === "artifact_state_changed"
                          ? `${ev.payload?.task_id || ""} → ${labels[ev.payload?.to_state] || ev.payload?.to_state || ""}`
                          : eventNames[ev.event_type] || ev.event_type
                      )}</span>
                      <time>${esc(ev.emitted_at ? new Date(ev.emitted_at).toLocaleTimeString() : "")}</time>
                    </li>`
                )
                .join("")}</ol>`
            : `<p class="exec-note">尚无业务动态。任务开始执行、合流验证或触发退回时会实时显示在这里。</p>`
        }
      </section>`;
  }

  function _isNotYetInL3Error(msg, code) {
    const c = String(code || "").toUpperCase();
    if (c === "ERR_PROJECT_NOT_FOUND" || c === "ERR_NOT_FOUND") return true;
    const m = String(msg || "");
    return /未加载项目|项目不存在|尚未加载|not found|\b404\b/i.test(m);
  }

  function _renderPreL3GuideCard({ awaitingDispatch = false, totalGroups = 0 } = {}) {
    const pid = selection?.project || "";
    const step2Done = awaitingDispatch;
    const title = awaitingDispatch
      ? "执行层已就绪，等待制作排程派发首批任务"
      : "当前项目尚未进入执行产出阶段";
    const desc = awaitingDispatch
      ? `项目计划已同步至执行层${totalGroups > 0 ? `（共 ${totalGroups} 个计划任务组）` : ""}，尚未收到排程页的开工授权。请先在「制作排程」确认方案与验收场景并启动派发。`
      : "当前项目还在「策划构思」或「制作排程」阶段，尚未派发任务到执行层。待排程页确认技术方案并启动派发后，这里会自动接收并实时呈现游戏画面与产出。";
    const isRefreshBusy = _isBtnBusy("refresh", "");
    return `
      <section class="exec-prestage-card" role="status" aria-live="polite">
        <div class="exec-prestage-badge">✦ 正常流程提示 · 非系统报错</div>
        <div class="exec-prestage-steps" aria-label="三层制作阶段">
          <span class="exec-prestage-step is-done">01 策划构思</span>
          <span class="exec-prestage-arrow" aria-hidden="true">→</span>
          <span class="exec-prestage-step ${step2Done ? "is-active" : "is-active"}">02 制作排程${step2Done ? "（待派发）" : "（进行中）"}</span>
          <span class="exec-prestage-arrow" aria-hidden="true">→</span>
          <span class="exec-prestage-step is-waiting">03 产出验收（等待接棒）</span>
        </div>
        <h2 class="exec-prestage-title">${esc(title)}</h2>
        <p class="exec-prestage-desc">${esc(desc)}</p>
        ${pid ? `<p class="exec-prestage-meta">当前项目：<code>${esc(pid)}</code></p>` : ""}
        <div class="exec-prestage-actions">
          <button type="button" class="primary-btn" data-exec-action="goto_l2">← 前往制作排程启动派发</button>
          ${IN_STUDIO ? `<button type="button" class="quiet-btn" data-exec-action="goto_l1">查看策划构思</button>` : ""}
          <button type="button" class="quiet-btn${isRefreshBusy ? " exec-btn-loading" : ""}" data-exec-action="refresh" ${busy ? "disabled" : ""}>${isRefreshBusy ? `<span class="exec-btn-spinner" aria-hidden="true"></span>正在检查…` : `↻ 重新检查`}</button>
        </div>
      </section>`;
  }

  /* ------------------------------------------------------------------ *
   * Batch 4：统一人工处置入口（WAITING_DISPOSITION + 存量重试耗尽 SCREEN_REJECTED）
   * ------------------------------------------------------------------ */
  function normalizeAutorunMaxRetries(raw) {
    if (raw === undefined || raw === null || raw === "") return 3;
    const n = Number(raw);
    return Number.isFinite(n) && n >= 0 ? Math.floor(n) : 3;
  }

  function isRetryExhaustedItem(it, maxRetries) {
    if (!it || typeof it !== "object") return false;
    const state = String(it.state || "");
    if (!["SCREEN_REJECTED", "QUEUED", "REJECTED_BY_GOD"].includes(state)) return false;
    const retryCnt = Number(it.autorun_retry_count || 0);
    const tid = String(it.task_id || "");
    const isNonLndSys = tid.startsWith("SYS-") && !tid.startsWith("SYS-LND-");
    const base = normalizeAutorunMaxRetries(maxRetries);
    const threshold = isNonLndSys ? base + 1 : base;
    return retryCnt >= threshold;
  }

  const GENERIC_L1_DETAIL_RE = /^(共享编排\s*L1\s*确定性检查|L1\s*确定性检查)([（(][^）)]*[）)])?$/;

  function _stripScenarioIdPrefix(text, scId) {
    const raw = String(text || "").trim();
    if (!raw || !scId) return raw;
    const escaped = String(scId).replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
    return raw.replace(new RegExp(`^${escaped}\\s*[:：\\-—]\\s*`), "").trim() || raw;
  }

  function extractCheckFailureDetails(check) {
    const row = check && typeof check === "object" ? check : { detail: String(check ?? "") };
    const checkId = String(row.check_id || row.checkId || "").trim();
    const ev = row.evidence && typeof row.evidence === "object" ? row.evidence : {};
    const rawDetail = String(row.detail ?? row.summary ?? row.message ?? ev.note ?? "").trim();
    const isGenericDetail = !rawDetail || GENERIC_L1_DETAIL_RE.test(rawDetail);

    const sysReplay = ev.details && typeof ev.details === "object" && ev.details.sys_replay && typeof ev.details.sys_replay === "object"
      ? ev.details.sys_replay
      : (Array.isArray(ev.per_scenario_results) ? ev : null);
    const perScen = Array.isArray(sysReplay?.per_scenario_results) ? sysReplay.per_scenario_results : [];

    let scenarioStats = null;
    let scenarioSummaryZh = "";
    const failedScenarios = [];
    if (perScen.length > 0) {
      for (const entry of perScen) {
        if (!entry || typeof entry !== "object") continue;
        if (entry.passed === false) {
          const scId = String(entry.scenario_id || entry.id || "未知场景").trim();
          const errs = Array.isArray(entry.errors) ? entry.errors.filter(Boolean).map((x) => String(x).trim()) : [];
          const firstRaw = errs[0] || String(entry.reason || entry.error || entry.detail || entry.outcome || "断言未通过").trim();
          failedScenarios.push({
            scenario_id: scId,
            outcome: String(entry.outcome || "").trim(),
            reason: _stripScenarioIdPrefix(firstRaw, scId),
            errors: errs,
          });
        }
      }
      const total = perScen.length;
      const failed = failedScenarios.length;
      const failedIds = failedScenarios.map((s) => s.scenario_id);
      scenarioStats = {
        total,
        failed,
        passed: Math.max(0, total - failed),
        failedIds,
        failedScenarios,
      };
      if (failed > 0) {
        scenarioSummaryZh = `${total} 条验收场景中 ${failed} 条未通过：${failedIds.join("、")}`;
      }
    }

    const reasons = [];
    const seen = new Set();
    const pushReason = (val) => {
      const s = String(val || "").trim();
      if (!s || seen.has(s)) return;
      seen.add(s);
      reasons.push(s);
    };

    for (const sc of failedScenarios) {
      pushReason(`${sc.scenario_id}：${sc.reason}`);
    }

    const collectList = (arr) => {
      if (!Array.isArray(arr)) return;
      for (const entry of arr) {
        if (typeof entry === "string") {
          pushReason(entry);
        } else if (entry && typeof entry === "object") {
          pushReason(entry.reason || entry.message || entry.detail || entry.error || "");
        }
      }
    };
    collectList(ev.failed_checks);
    collectList(ev.violations);
    collectList(ev.errors);
    collectList(ev.manual_required);
    collectList(ev.sub_reasons);

    if (!isGenericDetail) {
      pushReason(rawDetail);
    }

    const headline = scenarioSummaryZh
      || reasons[0]
      || (!isGenericDetail ? rawDetail : "")
      || rawDetail
      || "检查未通过";

    const runLog = String(sysReplay?.run_log || ev.run_log || ev.last_detail || "").trim();
    const rounds = Array.isArray(ev.rounds)
      ? ev.rounds
      : (ev.details && Array.isArray(ev.details.rounds) ? ev.details.rounds : null);

    return {
      checkId,
      rawDetail,
      isGenericDetail,
      scenarioStats,
      scenarioSummaryZh,
      reasons,
      headline,
      runLog,
      rounds,
      techMeta: {
        outcome: ev.outcome || null,
        stop_reason: ev.stop_reason || null,
        run_mode: row.run_mode || sysReplay?.run_mode || null,
      },
    };
  }

  function failedChecksForItem(it) {
    const checks = Array.isArray(it?.artifact?.checks) ? it.artifact.checks : [];
    return checks.filter((c) => c && String(c.result || "").toUpperCase() === "FAIL");
  }

  function hasScenarioOrL1ScenarioFailure(it) {
    const re = /SYS\.SCENARIO\.REPLAY|SYS\.L1\.v1/i;
    return failedChecksForItem(it).some((c) => {
      if (re.test(`${c.check_id || ""} ${c.detail || ""} ${c.message || ""}`)) return true;
      const parsed = extractCheckFailureDetails(c);
      if (parsed.scenarioStats && parsed.scenarioStats.failed > 0) return true;
      return parsed.reasons.some((r) => /SCENARIO|SCN-|场景|回放/i.test(r));
    });
  }

  const BACKEND_DIAG_CATEGORIES = new Set([
    "scenario_replay",
    "contract_or_scope",
    "model_or_format",
    "repair_exhausted",
    "build_overwrite",
    "build_smoke",
    "other",
  ]);

  function _extractPendingModelOverrideLabel(it) {
    const raw = it?.next_round_model_override;
    if (typeof raw === "string") return raw.trim();
    if (raw && typeof raw === "object") {
      return String(raw.label || raw.model_id || raw.model || "").trim();
    }
    return "";
  }

  function _classifyDispositionFault(it, kind, parsedChecks) {
    const backendCat = String(it?.diagnostic_summary?.category || "").trim();
    if (backendCat && BACKEND_DIAG_CATEGORIES.has(backendCat)) {
      return backendCat;
    }
    const block = it?.blocking && !it.blocking.resolved_at ? it.blocking : null;
    const blockKind = String(block?.kind || "");
    const blockReason = String(block?.reason || "");
    const repairStop = String(it?.artifact?.repair?.stop_reason || it?.artifact?.repair?.escalation?.stop_reason || "");
    const lastAiErr = it?.last_ai_error || null;
    const allText = [
      blockReason,
      repairStop,
      lastAiErr ? `${lastAiErr.error_code || lastAiErr.code || ""} ${lastAiErr.message || lastAiErr.detail || ""}` : "",
      ...parsedChecks.flatMap((p) => [p.checkId, p.headline, ...p.reasons.slice(0, 3)]),
    ].join(" ");
    const hasScenario = parsedChecks.some((p) => p.scenarioStats && p.scenarioStats.failed > 0)
      || hasScenarioOrL1ScenarioFailure(it)
      || /SCENARIO|SCN-|场景|回放/i.test(blockReason);
    const hasContractOrScope = /INTEG\.RUNTIME\.STATIC|FILE\.MANIFEST|CONTRACT|SCOPE|LANDING\.REF|XINTEG|SEAM|写域|越界|契约|未声明/i.test(allText);
    const hasModelOrFormat = Boolean(lastAiErr)
      || blockKind === "no_verdict"
      || /truncat|max_tokens|\blength\b|429|401|502|503|timeout|超时|限流|格式/i.test(allText);
    const hasRepairExhausted = /REPAIR\.PATCH|repair_limit_reached|受限修复/i.test(allText);
    if (hasScenario) return "scenario_replay";
    if (hasContractOrScope) return "contract_or_scope";
    if (hasModelOrFormat) return "model_or_format";
    if (hasRepairExhausted) return "repair_exhausted";
    return "other";
  }

  function _humanBlockSummary(kind, blockKind, blockReason, category, parsedChecks, it = null) {
    const firstScen = parsedChecks.find((p) => p.scenarioSummaryZh);
    if (firstScen) {
      return `${firstScen.scenarioSummaryZh}。确认原因后可补充修改指导重做，或前往 02 核对冻结场景。`;
    }
    const diagHead = String(it?.diagnostic_summary?.headline_zh || "").trim();
    const diagRec = String(it?.diagnostic_summary?.recommended_action || "").trim();
    if (diagHead) {
      return diagRec ? `${diagHead}。${diagRec}` : diagHead;
    }
    if (blockKind === "no_verdict") {
      return "AI 模型连续未返回有效结果（可能超时、限流或接口异常），任务已暂停；建议切换健康备选模型或稍后重做。";
    }
    if (category === "build_smoke") {
      return "构建或冒烟测试未通过（产物存在确定性失败），请按下方失败测试/断言修复后重做。";
    }
    if (category === "contract_or_scope") {
      return "产物触发了契约或写域校验拦截（如修改了未授权路径或缺少声明符号），请核对下方失败明细后补充指导重做。";
    }
    if (category === "repair_exhausted") {
      return "自动受限修复已达最大轮次但仍有未通过检查，任务已暂停；建议补充关键修复方向或换模型开启新一轮重做。";
    }
    if (/same_failure_fingerprint/i.test(blockReason) || blockKind === "convergence_gate") {
      return category === "model_or_format"
        ? "AI 连续多次修补均触发相同格式或模型异常，已自动暂停；建议简化要求或换一个健康模型重做。"
        : "AI 连续多次修补仍触发相同检查错误，已自动暂停；建议查看下方失败明细并补充一条关键指导后重做。";
    }
    if (kind === "retry_exhausted" || blockKind === "retry_exhausted") {
      return "该子项自动重试已达上限，自动波次已暂停推进；确认下方失败原因后可直接重做或补充指导继续。";
    }
    return "该任务多次返工仍未通过检查，需要你决定直接开启新一轮重做、补充指导或放弃本组。";
  }

  function _quickGuidanceChips(category) {
    if (category === "scenario_replay") {
      return [
        "优先按失败场景断言修复核心状态转换，暂不改动无关逻辑",
        "核对输出事件名、触发条件与初始状态字段是否与契约完全一致",
        "简化实现逻辑，确保全部冻结验收场景一次通过",
      ];
    }
    if (category === "contract_or_scope") {
      return [
        "严格限制在授权写域内修改文件，不要改动越界或受管路径",
        "逐项核对暴露的状态/事件/输入符号与契约清单保持完全一致",
      ];
    }
    if (category === "model_or_format") {
      return [
        "简化实现结构，避免输出超长导致截断或补丁格式出错",
        "只针对失败检查做最小必要修改，不要重写无关文件",
      ];
    }
    if (category === "repair_exhausted") {
      return [
        "放弃局部微调，基于需求与失败明细重新梳理清晰实现",
        "优先修复核心阻塞检查，减少无关复杂逻辑",
      ];
    }
    if (category === "build_smoke") {
      return [
        "按失败测试/断言输出修复产物，不要改动无关文件",
        "确认构建脚本与测试入口均可正常执行后再重做",
      ];
    }
    return [
      "严格按上述失败明细逐条修复，不要遗漏必填字段或导出",
      "简化实现结构，优先保证构建与静态检查全部通过",
    ];
  }

  function _modelOptionsCacheKey(pid, tid) {
    return `${String(pid || "")}:${String(tid || "")}`;
  }

  function _executionApiPrefix() {
    if (typeof EXECUTION_ENTRY !== "undefined" && EXECUTION_ENTRY) {
      return typeof withApiBase === "function" ? withApiBase("") : (typeof API_BASE === "string" ? API_BASE : "");
    }
    if ((typeof IN_STUDIO !== "undefined" && IN_STUDIO) || (typeof API_BASE === "string" && API_BASE === "/orchestrator")) {
      return "/execution";
    }
    return "";
  }

  function _canReachExecutionItemApi() {
    if (typeof EXECUTION_ENTRY !== "undefined" && EXECUTION_ENTRY) return true;
    return Boolean((typeof IN_STUDIO !== "undefined" && IN_STUDIO) || (typeof API_BASE === "string" && API_BASE === "/orchestrator"));
  }

  function _ensureModelOptionsForEntries(snap, entries) {
    if (typeof apiGet !== "function" || !selection || !snap || !Array.isArray(entries) || !entries.length) return;
    if (!_canReachExecutionItemApi()) return;
    const pid = String(snap.project_id || selection.project || "").trim();
    if (!pid) return;
    const execPrefix = _executionApiPrefix();
    const now = Date.now();
    for (const { item } of entries) {
      const tid = String(item?.task_id || "").trim();
      if (!tid) continue;
      const cacheKey = _modelOptionsCacheKey(pid, tid);
      const cached = modelOptionsCache.get(cacheKey);
      if (cached && (cached.status === "loading" || now - Number(cached.fetchedAt || 0) < 30000)) {
        continue;
      }
      modelOptionsCache.set(cacheKey, { status: "loading", data: cached?.data || null, fetchedAt: now });
      const reqSel = selection;
      const optsUrl = `${execPrefix}/api/projects/${encodeURIComponent(pid)}/items/${encodeURIComponent(tid)}/model-options`;
      const fetchPromise = typeof EXECUTION_ENTRY !== "undefined" && EXECUTION_ENTRY
        ? apiGet(`/api/projects/${encodeURIComponent(pid)}/items/${encodeURIComponent(tid)}/model-options`)
        : fetch(optsUrl).then((r) => (r.ok ? r.json() : Promise.reject(new Error(`HTTP ${r.status}`))));
      void fetchPromise
        .then((data) => {
          modelOptionsCache.set(cacheKey, { status: "loaded", data: data || null, fetchedAt: Date.now() });
          if (selection === reqSel && visible && data && data.available && Array.isArray(data.options) && data.options.length > 0) {
            render();
          }
        })
        .catch(() => {
          modelOptionsCache.set(cacheKey, { status: "error", data: null, fetchedAt: Date.now() });
        });
    }
  }

  function _buildDiagnosticSummaryText(snap, group, item, parsedChecks) {
    const pid = snap?.project_id || selection?.project || "";
    const gid = group?.group_id || "";
    const tid = item?.task_id || "";
    const block = item?.blocking && !item.blocking.resolved_at ? item.blocking : null;
    const lines = [
      `[故障诊断摘要] 项目=${pid} | 执行组=${gid} | 任务=${tid} (${item?.title || tid})`,
      `状态=${item?.state || ""} | 工种=${item?.discipline || ""} | 重试=${Number(item?.autorun_retry_count || 0)} 次`,
    ];
    if (block) {
      lines.push(`阻断类型=${block.kind || "unknown"} | 原因=${String(block.reason || "").slice(0, 300)}`);
    }
    if (item?.last_ai_error) {
      const ae = item.last_ai_error;
      lines.push(`最近AI异常=[${ae.error_code || ae.code || "AI_ERROR"}] ${String(ae.message || ae.detail || "").slice(0, 300)}`);
    }
    for (const p of parsedChecks) {
      lines.push(`失败检查 ${p.checkId || "CHECK"}: ${p.headline}`);
      for (const r of p.reasons.slice(0, 5)) {
        lines.push(`  - ${r.slice(0, 260)}`);
      }
      if (p.runLog) {
        lines.push(`  run_log(前800字): ${p.runLog.slice(0, 800)}`);
      }
    }
    return lines.join("\n");
  }

  function _buildDiagnosticFallbackPayload(snap, group, item, parsedChecks) {
    const block = item?.blocking && !item.blocking.resolved_at ? item.blocking : null;
    const lastAiErr = item?.last_ai_error
      ? {
          error_code: item.last_ai_error.error_code || item.last_ai_error.code || "",
          message: String(item.last_ai_error.message || item.last_ai_error.detail || "").slice(0, 800),
          model: item.last_ai_error.model || "",
        }
      : null;
    return {
      schema_version: "item_diagnostic_fallback/v1",
      exported_at: new Date().toISOString(),
      project_id: snap?.project_id || selection?.project || "",
      spec_version: snap?.spec_version || "",
      group_id: group?.group_id || "",
      task_id: item?.task_id || "",
      req_id: item?.req_id || item?.source_task_id || "",
      title: item?.title || "",
      discipline: item?.discipline || "",
      state: item?.state || "",
      autorun_retry_count: Number(item?.autorun_retry_count || 0),
      machine_failure_streak: Number(item?.machine_failure_streak || 0),
      blocking: block ? { block_id: block.block_id || "", kind: block.kind || "", reason: block.reason || "" } : null,
      last_ai_error: lastAiErr,
      repair: item?.artifact?.repair || null,
      failed_checks: parsedChecks.map((p) => ({
        check_id: p.checkId,
        headline: p.headline,
        scenario_stats: p.scenarioStats,
        reasons: p.reasons.slice(0, 10),
        run_log: p.runLog.slice(0, 2000),
      })),
    };
  }

  function buildDispositionActionBody(action, taskId, item, group, opts = {}) {
    const getDraft = (key) => {
      if (opts.drafts && typeof opts.drafts.get === "function") return opts.drafts.get(key) || "";
      return drafts.get(key) || "";
    };
    const getOverride = (tid) => {
      if (opts.overrideModels && typeof opts.overrideModels.get === "function") return opts.overrideModels.get(tid) || "";
      return selectedOverrideModels.get(tid) || "";
    };
    const userGuidance = String(getDraft(`disposition:${taskId}`) || "").trim();
    const overrideModel = String(getOverride(taskId) || "").trim();

    if (action === "retryround") {
      return {
        task_id: taskId,
        item_id: taskId,
        expected_revision: group?.state_revision,
        block_id: item?.blocking?.block_id || "",
        reason: userGuidance ? "用户补充指导并开启新一轮重做" : "用户确认发起新一轮重做",
        guidance: userGuidance,
        ...(overrideModel ? { override_model: overrideModel } : {}),
      };
    }
    if (action === "abandongroup") {
      return {
        task_id: taskId,
        item_id: taskId,
        expected_revision: group?.state_revision,
        block_id: item?.blocking?.block_id || "",
        reason: userGuidance || "用户确认放弃本组",
      };
    }
    if (action === "reset_autorun_retries") {
      const resetText = String(getDraft(`resetretry:${taskId}`) || "").trim();
      const reason = resetText || (userGuidance ? "用户补充指导并重置自动重试计数" : "人工确认模型恢复并重置自动重试计数");
      return {
        task_id: taskId,
        item_id: taskId,
        expected_revision: group?.state_revision,
        reason,
        ...(userGuidance ? { guidance: userGuidance } : {}),
        ...(overrideModel ? { override_model: overrideModel } : {}),
      };
    }
    return {};
  }

  function collectDispositionEntries(snapArg) {
    const snap = snapArg && typeof snapArg === "object" ? snapArg : snapshot;
    const maxRetries = normalizeAutorunMaxRetries(snap?.autorun_max_item_retries ?? 3);
    const entries = [];
    for (const gObj of Object.values(snap?.groups || {})) {
      if (!gObj || gObj.delivery || gObj.pending_review) continue;
      for (const it of Object.values(gObj.items || {})) {
        if (!it || typeof it !== "object") continue;
        if (it.state === "WAITING_DISPOSITION") {
          entries.push({ group: gObj, item: it, kind: "waiting_disposition" });
        } else if (isRetryExhaustedItem(it, maxRetries)) {
          entries.push({ group: gObj, item: it, kind: "retry_exhausted" });
        }
      }
    }
    return { entries, maxRetries };
  }

  function _dispositionBtnHtml(action, taskId, label, { muted = false, disabled = false, group = "" } = {}) {
    const groupAttr = group ? ` data-group="${esc(group)}"` : "";
    return `<button type="button" class="${muted ? "quiet-btn" : "primary-btn"} btn-xs" data-exec-action="${esc(action)}" data-task="${esc(taskId)}"${groupAttr} ${disabled ? "disabled" : ""}>${esc(label)}</button>`;
  }

  function buildInlineDispositionHtml(snapArg, opts = {}) {
    const snap = snapArg && typeof snapArg === "object" ? snapArg : snapshot;
    if (!snap) return "";
    const { entries: waitingDispositionItems } = collectDispositionEntries(snap);
    const qaVisualReport = snap?.integration?.qa_final?.visual_report || null;
    const hasQaVisualDisposition = Boolean(
      qaVisualReport
      && typeof qaVisualReport === "object"
      && (
        qaVisualReport.visual_disposition_required
        || qaVisualReport.visual_gate_decision?.disposition_required
      )
    );
    if (!waitingDispositionItems.length && !hasQaVisualDisposition) return "";
    const projectIdForVisual = String(snap.project_id || selection?.project || "").trim();
    if (!waitingDispositionItems.length && hasQaVisualDisposition) {
      return `<section class="game-card" data-visual-disposition-card="1" style="padding:14px 16px;margin-bottom:12px;border:1px solid rgba(224,108,85,0.78);background:rgba(196,90,69,0.12);" aria-label="终检视觉评审待人工裁决">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;margin-bottom:8px;flex-wrap:wrap;">
          <strong style="font-size:14px;color:#ffb4a4;">⚠ 终检视觉评审待人工裁决（WAITING_DISPOSITION）— 请核对下方截图与带坐标视觉缺陷</strong>
          <span class="exec-note">防死循环护栏已暂停自动返工，可查看前后对比图后选择打回返工或继续处理</span>
        </div>
        ${renderVisualReportHtml(qaVisualReport, { projectId: projectIdForVisual })}
      </section>`;
    }
    if (!opts.skipModelFetch) {
      _ensureModelOptionsForEntries(snap, waitingDispositionItems);
    }
    const isBusyNow = opts.busy !== undefined ? Boolean(opts.busy) : Boolean(busy);
    const inStudioIframe = opts.inStudio !== undefined
      ? Boolean(opts.inStudio)
      : (typeof window !== "undefined" && Boolean(window.parent) && window.parent !== window);
    const draftFor = (key) => {
      if (opts.drafts && typeof opts.drafts.get === "function") return opts.drafts.get(key) || "";
      return drafts.get(key) || "";
    };
    const modelOptionsFor = (tid) => {
      if (opts.modelOptionsByTask && Object.prototype.hasOwnProperty.call(opts.modelOptionsByTask, tid)) {
        return opts.modelOptionsByTask[tid];
      }
      const pid = String(snap.project_id || selection?.project || "").trim();
      return modelOptionsCache.get(_modelOptionsCacheKey(pid, tid))?.data || null;
    };
    const _blockKindLabel = (kind) => {
      if (kind === "convergence_gate") return "重复失败已暂停";
      if (kind === "no_verdict") return "模型连续未响应";
      if (kind === "retry_exhausted") return "自动重试已耗尽";
      return "多次返工待处理";
    };
    const isPaused = Boolean(snap?.paused);
    const wdCount = waitingDispositionItems.filter((e) => e.kind === "waiting_disposition").length;
    const retryExhaustedCount = waitingDispositionItems.filter((e) => e.kind === "retry_exhausted").length;
    const headerBits = [];
    if (wdCount) headerBits.push(`待人工裁决 ${wdCount} 项`);
    if (retryExhaustedCount) headerBits.push(`自动重试耗尽待人工处理 ${retryExhaustedCount} 项`);
    return `<section class="game-card" style="padding:14px 16px;margin-bottom:12px;border:1px solid rgba(224,108,85,0.78);background:rgba(196,90,69,0.12);" aria-label="待人工裁决的任务">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;margin-bottom:10px;flex-wrap:wrap;">
            <strong style="font-size:14px;color:#ffb4a4;">⚠ 待人工处置（${waitingDispositionItems.length} 项：${esc(headerBits.join(" · "))}）— 查看失败摘要后可直接重做或补充指导</strong>
            <span class="exec-note">${isPaused ? "当前执行已暂停：可先仅重置自动重试计数，恢复执行后再继续自动运行" : "修改指导为选填，留空点「开启新一轮」或「重置自动重试并继续运行」会自动记录审计说明"}</span>
          </div>
          <div style="display:flex;flex-direction:column;gap:12px;">
            ${waitingDispositionItems.map(({ group: gObj, item: it, kind }) => {
              const tid = it.task_id;
              const gid = gObj.group_id || "";
              const reqId = String(it.req_id || it.source_task_id || tid || "");
              const allFailedChecks = failedChecksForItem(it);
              // 严格只序列化前 3 条失败检查（含折叠技术详情），绝不把第 4 条及以后写入置顶卡 HTML
              const failedChecks = allFailedChecks.slice(0, 3);
              const extraFailedCount = Math.max(0, allFailedChecks.length - failedChecks.length);
              const parsedChecks = failedChecks.map((c) => extractCheckFailureDetails(c));
              const lastAiErr = it.last_ai_error || null;
              const retryCnt = Number(it.autorun_retry_count || 0);
              const machineStreak = Number(it.machine_failure_streak || 0);
              const block = it.blocking && !it.blocking.resolved_at ? it.blocking : null;
              const blockKind = String(block?.kind || "");
              const blockReason = String(block?.reason || "");
              const category = _classifyDispositionFault(it, kind, parsedChecks);
              const plainSummary = _humanBlockSummary(kind, blockKind, blockReason, category, parsedChecks, it);
              const isRetryExhausted = kind === "retry_exhausted";
              const groupRejection = gObj?.last_total_rejection || it?.last_total_rejection || it?.group_rejection || null;
              const groupRejectionHtml = groupRejection
                ? renderLastTotalRejectionHtml(groupRejection, {
                    projectId: snap.project_id || selection?.project || "",
                    groupId: gid,
                  })
                : "";
              const itemVisualReport = it?.visual_report
                || groupRejection?.visual_report
                || (hasQaVisualDisposition ? qaVisualReport : null);
              const itemVisualHtml = itemVisualReport
                ? renderVisualReportHtml(itemVisualReport, {
                    projectId: projectIdForVisual,
                    compact: true,
                  })
                : "";
              const artifactVersion = Number(it?.artifact?.version || 0);
              const canRestoreHere = Boolean(
                gid && !gObj?.delivery && !gObj?.candidate && !it?.claim
                && (
                  artifactVersion > 1
                  || (Array.isArray(it?.version_history) && it.version_history.length > 0)
                  || (Array.isArray(it?.versions) && it.versions.length > 0)
                )
              );
              const canCcrHere = Boolean(
                gid && snap?.remote_role !== "orchestrator" && !it?.derived
                && (it?.artifact || groupRejection || allFailedChecks.length > 0 || it?.state === "WAITING_DISPOSITION")
              );
              const stateZh = labels[it.state] || it.state || "待修正";
              const pillText = isRetryExhausted
                ? `${stateZh} · 自动重试已耗尽（${retryCnt} 次）`
                : `${_blockKindLabel(blockKind)}`;
              const pillClass = isRetryExhausted ? `st-${esc(it.state || "SCREEN_REJECTED")}` : "st-WAITING_DISPOSITION";
              const scenarioRelated = category === "scenario_replay" || hasScenarioOrL1ScenarioFailure(it);
              const enabled = isRetryExhausted
                ? Boolean(gObj.mutable && snap.remote_role !== "orchestrator" && !isBusyNow)
                : Boolean(gObj.mutable && snap.remote_role !== "orchestrator");
              // 严格对齐后端 _reset_autorun_retries：WAITING_DISPOSITION 仅 no_verdict / retry_exhausted 允许重置，convergence_gate 走 retryround
              const canResetRetries = Boolean(!it.claim && (blockKind === "no_verdict" || blockKind === "retry_exhausted"));
              const pendingOverrideLabel = _extractPendingModelOverrideLabel(it);
              const quickChips = _quickGuidanceChips(category);

              // 条件渲染「换一个健康模型重做」下拉（仅在后端返回 available && options.length > 0 时渲染）
              const modelOpts = modelOptionsFor(tid);
              const validModelOptions = Boolean(modelOpts && modelOpts.available && Array.isArray(modelOpts.options) && modelOpts.options.length > 0)
                ? modelOpts.options
                : [];
              const curOverride = String(selectedOverrideModels.get(tid) || "");
              const modelSelectHtml = validModelOptions.length && enabled
                ? `<label class="exec-feedback" style="margin:6px 0;">换一个健康模型重做（可选${modelOpts.current_model ? ` · 当前：${esc(modelOpts.current_model)}` : ""}）
                    <select data-override-model="${esc(tid)}" data-task="${esc(tid)}" style="max-width:360px;">
                      <option value="">保持当前模型</option>
                      ${validModelOptions.map((opt) => {
                        const mid = String(opt.model_id || "");
                        const labelText = `${opt.is_recommended ? "★ 推荐 · " : ""}${opt.label || mid}${opt.provider ? ` (${opt.provider})` : ""}`;
                        return `<option value="${esc(mid)}" ${curOverride === mid ? "selected" : ""}>${esc(labelText)}</option>`;
                      }).join("")}
                    </select>
                  </label>`
                : "";

              // 共用失败检查明细列表（最多 3 条，直出场景未通过清单与真实失败原因）
              const failedListHtml = parsedChecks.length
                ? `<ul style="margin:6px 0 8px 18px;padding:0;font-size:12px;color:var(--text-sub);line-height:1.55;">
                    ${parsedChecks.map((p) => {
                      const subLines = p.scenarioStats && p.scenarioStats.failedScenarios.length
                        ? p.scenarioStats.failedScenarios.slice(0, 4).map(
                            (sc) => `<div style="margin-left:10px;color:#ffd3c9;">• <code>${esc(sc.scenario_id)}</code>：${esc(sc.reason.slice(0, 180))}</div>`
                          ).join("")
                        : p.reasons.slice(1, 3).map(
                            (r) => `<div style="margin-left:10px;color:var(--text-muted);">• ${esc(r.slice(0, 180))}</div>`
                          ).join("");
                      return `<li><strong>${esc(p.checkId || "CHECK")}</strong>：${esc(p.headline.slice(0, 260))}${subLines}</li>`;
                    }).join("")}
                  </ul>${extraFailedCount > 0 ? `<div class="exec-note" style="margin:-4px 0 8px;font-size:11.5px;">另有 ${extraFailedCount} 项失败检查，可点「展开工作台详情」或「导出诊断 JSON」查看完整清单。</div>` : ""}`
                : "";

              // 共用最近 AI 调用异常提示
              const aiErrHtml = lastAiErr
                ? `<div class="exec-banner-warn" style="margin:6px 0;">最近 AI 调用异常：${esc(plainError(`[${lastAiErr.error_code || lastAiErr.code || "AI_ERROR"}] ${lastAiErr.message || lastAiErr.detail || ""}`))}</div>`
                : "";

              // 共用折叠技术详情（仅包含 block.reason / blockKind / 前 3 条检查的 run_log，绝不泄漏第 4 条+）
              const techParts = [];
              if (blockKind) techParts.push(`阻断类型：${blockKind}`);
              if (blockReason) techParts.push(`原始阻断说明：${blockReason}`);
              if (it.artifact?.repair?.stop_reason) techParts.push(`修复停止原因：${it.artifact.repair.stop_reason}`);
              for (const p of parsedChecks) {
                if (p.runLog) techParts.push(`[${p.checkId || "CHECK"} run_log]\n${p.runLog.slice(0, 4000)}`);
              }
              const techDetailsHtml = techParts.length
                ? `<details class="exec-tech-details" style="margin:6px 0 8px;font-size:11.5px;color:var(--text-muted);">
                    <summary style="cursor:pointer;">查看技术详情</summary>
                    <pre style="white-space:pre-wrap;max-height:220px;overflow:auto;margin:6px 0 0;padding:8px;border-radius:6px;background:rgba(0,0,0,0.34);font-size:11px;color:var(--text-sub);">${esc(techParts.join("\n\n"))}</pre>
                  </details>`
                : "";

              // 快捷填充芯片 + 选填指导输入框
              const guidanceBoxHtml = enabled
                ? `<div style="margin-top:6px;">
                    <div style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:6px;align-items:center;">
                      <span class="exec-note" style="font-size:11px;">快捷填入：</span>
                      ${quickChips.map((chip) => `<button type="button" class="quiet-btn btn-xs" data-exec-action="fill_guidance" data-task="${esc(tid)}" data-chip-text="${esc(chip)}" style="font-size:11px;padding:2px 8px;">+ ${esc(chip.slice(0, 26))}${chip.length > 26 ? "…" : ""}</button>`).join("")}
                    </div>
                    <label class="exec-feedback">给 AI 的修改指导（选填）
                      <textarea data-review-field="disposition:${esc(tid)}" rows="2" maxlength="2000" placeholder="可选：写下给 AI 的修改提示（留空也可直接重做，系统会自动附审计说明）">${esc(draftFor(`disposition:${tid}`))}</textarea>
                    </label>
                  </div>`
                : "";

              const scenarioHintHtml = !isRetryExhausted && scenarioRelated
                ? `<div style="margin:6px 0 8px;padding:8px 10px;border-radius:7px;border:1px solid rgba(212,180,117,0.55);background:rgba(212,180,117,0.12);color:#f3dca8;font-size:12px;line-height:1.5;display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;">
                    <span>提示：该任务卡在冻结场景回放。若实现符合需求但与冻结场景冲突，请前往 02 制作排程核对场景，或走变更单/G2 人工审批重冻（本层不会擅自修改验收标准）。</span>
                    <button type="button" class="quiet-btn btn-xs" data-exec-action="goto_l2_scenario" data-group="${esc(gid)}" data-task="${esc(tid)}" data-req="${esc(reqId)}" style="border-color:rgba(212,180,117,0.65);color:#f7e4b8;white-space:nowrap;">前往 02 核对场景 →</button>
                  </div>`
                : "";

              const actionAreaHtml = isRetryExhausted
                ? `<div data-review-group="${esc(gid)}">
                    ${modelSelectHtml}
                    ${guidanceBoxHtml}
                    <div class="exec-actions">
                      ${isPaused
                        ? `<button type="button" class="quiet-btn btn-xs" data-exec-action="reset_autorun_retries" data-task="${esc(tid)}" data-group="${esc(gid)}" ${enabled ? "" : "disabled"}>↻ 仅重置自动重试计数</button>${renderPausedActionHint()}`
                        : `<button type="button" class="primary-btn btn-xs" data-exec-action="reset_retries_and_run" data-task="${esc(tid)}" data-group="${esc(gid)}" ${enabled ? "" : "disabled"}>↻ 重置自动重试并继续运行</button>`}
                      <button type="button" class="quiet-btn btn-xs" data-exec-action="open_worktable" data-task="${esc(tid)}" data-group="${esc(gid)}">展开工作台详情</button>
                      ${scenarioRelated ? `<button type="button" class="quiet-btn btn-xs" data-exec-action="goto_l2_scenario" data-group="${esc(gid)}" data-task="${esc(tid)}" data-req="${esc(reqId)}" style="border-color:rgba(212,180,117,0.65);color:#f7e4b8;white-space:nowrap;">前往 02 核对场景 →</button>` : ""}
                    </div>
                  </div>`
                : (enabled ? `<div data-review-group="${esc(gid)}">
                    ${modelSelectHtml}
                    ${guidanceBoxHtml}
                    <div class="exec-actions">
                      ${_dispositionBtnHtml("retryround", tid, actionLabels.retryround, { disabled: isBusyNow })}
                      ${_dispositionBtnHtml("abandongroup", tid, actionLabels.abandongroup, { muted: true, disabled: isBusyNow })}
                      ${canResetRetries ? _dispositionBtnHtml("reset_autorun_retries", tid, actionLabels.reset_autorun_retries, { muted: true, disabled: isBusyNow }) : ""}
                      <button type="button" class="quiet-btn btn-xs" data-exec-action="open_worktable" data-task="${esc(tid)}" data-group="${esc(gid)}">展开工作台详情</button>
                    </div>
                  </div>` : "");

              return `<article style="padding:12px 14px;border-radius:10px;border:1px solid rgba(224,108,85,0.45);background:rgba(14,16,20,0.94);" data-disposition-kind="${esc(kind)}" data-fault-category="${esc(category)}" data-review-group="${esc(gid)}">
                <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;margin-bottom:6px;">
                  <div>
                    <strong style="font-size:14px;color:var(--text);">${esc(it.title || tid)}</strong>
                    <span class="exec-note" style="margin-left:8px;">${esc(labels[it.discipline] || it.discipline || "")} · ${esc(tid)} · ${esc(gid)}</span>
                  </div>
                  <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
                    <span class="exec-state-pill ${pillClass}">${esc(pillText)}</span>
                    ${pendingOverrideLabel ? `<span class="exec-badge-mono" data-pending-model-override="1" style="border-color:rgba(212,180,117,0.65);color:var(--gold-bright,#e7c987);background:rgba(212,180,117,0.14);">下轮换模：${esc(pendingOverrideLabel)}</span>` : ""}
                    <button type="button" class="quiet-btn btn-xs" data-exec-action="copy_diagnostic" data-task="${esc(tid)}" data-group="${esc(gid)}" title="复制纯文本故障诊断摘要">复制诊断摘要</button>
                    <button type="button" class="quiet-btn btn-xs" data-exec-action="export_diagnostic" data-task="${esc(tid)}" data-group="${esc(gid)}" title="导出脱敏 JSON 诊断包">导出诊断 JSON</button>
                  </div>
                </div>
                <p class="exec-note" style="color:#ffd3c9;margin:4px 0 8px;">${esc(plainSummary)}</p>
                ${failedListHtml}
                ${groupRejectionHtml}
                ${itemVisualHtml}
                ${scenarioHintHtml}
                ${aiErrHtml}
                ${techDetailsHtml}
                ${(canRestoreHere || canCcrHere) ? `<div data-review-group="${esc(gid)}" style="margin:8px 0 4px;display:flex;flex-direction:column;gap:6px;">
                  ${canRestoreHere ? renderRestoreVersionHtml(snap, gObj, it, { disabled: isBusyNow || isPaused }) : ""}
                  ${canCcrHere ? renderCcrEntryHtml(snap, gObj, it, allFailedChecks.length) : ""}
                </div>` : ""}
                ${actionAreaHtml}
              </article>`;
            }).join("")}
          </div>
        </section>`;
  }

  function _extractGroupIdFromMsg(msg) {
    if (!msg || typeof msg !== "object") return "";
    const raw = msg.group_id !== undefined ? msg.group_id : (msg.groupId !== undefined ? msg.groupId : msg.group);
    return typeof raw === "string" ? raw.trim() : "";
  }

  function _readRequestedGroupIdFromLocation() {
    try {
      if (typeof window === "undefined" || !window.location) return "";
      const search = new URLSearchParams(window.location.search || "");
      const hash = new URLSearchParams(String(window.location.hash || "").replace(/^#/, ""));
      return String(
        hash.get("group_id") || hash.get("group") || search.get("group_id") || search.get("group") || ""
      ).trim();
    } catch (_) {
      return "";
    }
  }

  function _applyRequestedFocusGroup(gid, { allowDefer = true } = {}) {
    const clean = String(gid || "").trim();
    if (!clean) return false;
    if (snapshot && snapshot.groups && !snapshot.groups[clean]) return false;
    if (!snapshot && allowDefer) {
      pendingFocusGroupId = clean;
      return true;
    }
    selectedGroupId = clean;
    pendingFocusGroupId = "";
    if (snapshot && visible) render();
    return true;
  }

  function render() {
    clearTimeout(leaseTimer);
    const localQaInFlight = Boolean(busyAction && busyAction.action === "run_qa_final");
    if (!localQaInFlight && _isQaFinalProgressNotice(notice) && !isQaFinalActivelyRunning(snapshot, false)) {
      _clearQaFinalProgressState({ clearNotice: true });
    }
    const workInfo = _syncWorkingIndicators();
    const workingBannerHtml = _renderWorkingBanner(workInfo);
    status.textContent = resolveExecutionStatusText({
      isBusy: busy,
      activeBusyAction: busyAction,
      noticeText: notice,
      snap: snapshot,
      localQaFinalInFlight: localQaInFlight,
    });
    const openDetails = new Set([
      ...board.querySelectorAll("details[open]"),
      ...(liveTopSlot ? liveTopSlot.querySelectorAll("details[open]") : []),
    ].map((d) => d.dataset.details));
    const isNotYetInL3 = Boolean(!snapshot && error && _isNotYetInL3Error(error, errorCode));
    const errorBox = error && !isNotYetInL3
      ? `<div class="exec-error" role="alert">${esc(error)} <button type="button" class="quiet-btn btn-xs" data-exec-action="refresh">重试</button></div>`
      : "";
    if (!snapshot) {
      if (liveHost) liveHost.style.display = "none";
      if (liveTopSlot) liveTopSlot.innerHTML = "";
      if (isNotYetInL3) {
        board.innerHTML = _renderPreL3GuideCard({ awaitingDispatch: false });
      } else if (errorBox) {
        board.innerHTML = errorBox;
      } else if (selection) {
        board.innerHTML = `<div class="exec-loading-card" role="status" aria-live="polite">
          <div class="exec-loading-head">
            <span class="exec-spinner" aria-hidden="true"></span>
            <div>
              <div class="exec-loading-title">正在同步执行层任务与总工程状态…</div>
              <div class="exec-loading-sub">首次加载或切换项目可能需要数秒，请稍候</div>
            </div>
          </div>
          <div class="exec-shimmer-rows" aria-hidden="true">
            <div class="exec-shimmer-bar w-90"></div>
            <div class="exec-shimmer-bar w-72"></div>
            <div class="exec-shimmer-bar w-54"></div>
          </div>
        </div>`;
      } else {
        board.innerHTML = _renderPreL3GuideCard({ awaitingDispatch: false });
      }
      return;
    }
    if (!activeGroup()) selectedGroupId = Object.keys(snapshot.groups || {})[0] || null;
    const group = activeGroup();
    const totals = computeTotals();

    if (EXECUTION_SUMMARY) {
      board.innerHTML = `${errorBox}${workingBannerHtml}${renderKpiStrip(totals)}${renderPipelineGraph()}`;
      return;
    }

    const spoolDeadLettersHtml = snapshot.remote_role === "execution" && snapshot.remote?.mode !== "http"
      ? `<details class="exec-sub-panel" data-details="dead-letters" style="margin-bottom:12px;">
          <summary>协议通道死信箱管理（Spool 模式${Array.isArray(deadLettersList) ? ` · ${deadLettersList.length} 条` : ""}）</summary>
          <div class="exec-inline-ctrl">
            ${btn("dead_letters", "", true)}
          </div>
          ${Array.isArray(deadLettersList)
            ? (deadLettersList.length
              ? `<ul class="exec-evidence">${deadLettersList.map((dl) => `<li><code>${esc(dl.file)}</code> · ${esc(dl.reason || "")}（尝试 ${dl.attempts || 0} 次） <button type="button" class="quiet-btn btn-xs" data-exec-action="replay_dead_letter" data-task="${esc(dl.file)}">重放此消息</button></li>`).join("")}</ul>`
              : `<p class="exec-note">死信箱为空。</p>`)
            : `<p class="exec-note">点击「检查死信箱」查询当前卡滞的协议文件。</p>`}
        </details>`
      : "";

    const allPlanGroups = Array.isArray(snapshot.plan?.groups) ? snapshot.plan.groups : [];
    const totalGrpCount = allPlanGroups.length || Number(totals.totalGroups || 0);
    const mergedGrpCount = Number(snapshot.integration?.counts?.merged || 0);
    const pctGrp = totalGrpCount > 0 ? Math.min(100, Math.round((mergedGrpCount / totalGrpCount) * 100)) : 0;
    const activeItems = [];
    const activeGroupIds = new Set();
    for (const [gid, gObj] of Object.entries(snapshot.groups || {})) {
      for (const [tid, it] of Object.entries(gObj?.items || {})) {
        if (it && it.state === "EXECUTING") {
          activeItems.push(`${tid}(${gid})`);
          activeGroupIds.add(gid);
        }
      }
    }
    const reviewNeeded = Object.values(snapshot.groups || {}).filter(
      (gObj) => gObj && (gObj.pending_review || gObj.delivery?.status === "TECH_REJECTED")
    );
    const hasRunnable = Object.values(snapshot.groups || {}).some((g) => g.mutable && !g.delivery);
    const waitingAuth = allPlanGroups.length > 0 && allPlanGroups.every((e) => !snapshot.groups?.[e.group_id]);
    const cap = snapshot.capacity || {};
    const budget = cap.budget || {};
    const _friendlyFailTitle = (code) => {
      const c = String(code || "").toUpperCase();
      if (c === "E8_L2_QA_FAILED") return "自动验收未通过（AI 写的代码没满足测试条件，可自动返工）";
      if (c === "E8_BUILD_SMOKE_FAILED") return "构建/语法检查未通过（可自动打回重修）";
      if (c === "E8_SEAM_VERIFY_FAILED") return "跨模块连接检查未通过（可自动打回重修）";
      if (c === "SUSPENDED_REQ_DEFECT") return "发现需求本身有冲突（需要你确认需求）";
      return "自动检查未通过";
    };
    const _groupHumanName = (gid) => {
      const gObj = snapshot.groups?.[gid];
      const firstTitle = gObj ? Object.values(gObj.items || {}).find((it) => it && it.title)?.title : "";
      return firstTitle || gid;
    };
    const _extractReqDefects = (pkg, grp) => {
      const fromPkg = Array.isArray(pkg?.requirement_defects) ? pkg.requirement_defects : [];
      const fromEv = Array.isArray(pkg?.failure?.evidence?.requirement_defects) ? pkg.failure.evidence.requirement_defects : [];
      const fromDeliv = Array.isArray(grp?.delivery?.requirement_defects) ? grp.delivery.requirement_defects : [];
      const raw = fromPkg.length ? fromPkg : (fromEv.length ? fromEv : fromDeliv);
      return raw.filter((d) => d && typeof d === "object");
    };
    const _renderReqDefectsList = (defects) => {
      if (!defects.length) return "";
      return `<ul style="margin:6px 0 0 18px;padding:0;font-size:12px;color:#ffd3c9;line-height:1.5;">${defects.slice(0, 5).map((d) => {
        const acTag = d.ac_id ? `<code>${esc(d.ac_id)}</code> ` : "";
        const sym = d.failing_symbol_or_path ? `（${esc(d.failing_symbol_or_path)}）` : "";
        const ev = d.evidence || d.requirement_quote || d.defect_type || "需求冲突";
        const hint = d.fix_hint ? ` · 建议：${esc(String(d.fix_hint).slice(0, 180))}` : "";
        return `<li>${acTag}${esc(String(ev).slice(0, 200))}${sym}${hint}</li>`;
      }).join("")}</ul>`;
    };
    const pkgRowsTop = Array.isArray(snapshot.integration?.packages) ? snapshot.integration.packages : [];
    const codeRejectedPkgsTop = pkgRowsTop.filter((p) => p && p.status === "REJECTED");
    const reqDefectPkgsTop = pkgRowsTop.filter((p) => p && p.status === "SUSPENDED_REQ_DEFECT");
    const reqDefectAlertTopHtml = reqDefectPkgsTop.length
      ? `<div style="margin:0 0 10px;padding:12px 15px;border-radius:10px;border:1px solid rgba(224,108,85,0.75);background:rgba(196,90,69,0.14);color:#f8d9d2;" role="alert" data-pkg-status="SUSPENDED_REQ_DEFECT">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;">
            <div style="flex:1;min-width:240px;">
              <strong style="font-size:13.5px;color:#ffb4a4;">⚠ 有 ${reqDefectPkgsTop.length} 项需求缺陷挂起（SUSPENDED_REQ_DEFECT，不能盲目自动返工）</strong>
              ${reqDefectPkgsTop.map((p) => {
                const humanName = _groupHumanName(p.group_id);
                const defects = _extractReqDefects(p, snapshot.groups?.[p.group_id]);
                const rawDetail = String(p.failure?.detail || "").trim();
                return `<div style="margin-top:6px;font-size:12.5px;line-height:1.45;">
                  <strong>${esc(humanName)}</strong> — 发现需求本身有冲突，需发起需求变更回流 01 策划修改后重跑。
                  ${_renderReqDefectsList(defects)}
                  ${rawDetail ? `<details style="margin-top:4px;font-size:11.5px;color:var(--text-muted);">
                    <summary style="cursor:pointer;">查看技术细节（仅工程排查用）</summary>
                    <pre style="white-space:pre-wrap;max-height:160px;overflow:auto;margin:6px 0 0;padding:8px;border-radius:6px;background:rgba(0,0,0,0.28);font-size:11px;">${esc(rawDetail.slice(0, 1200))}</pre>
                  </details>` : ""}
                </div>`;
              }).join("")}
            </div>
            <div style="display:flex;gap:8px;flex-wrap:wrap;">
              ${reqDefectPkgsTop.slice(0, 2).map((p) =>
                `<button type="button" class="primary-btn btn-xs" data-exec-action="goto_l2_cr" data-task="${esc(p.group_id)}">✦ 前往需求变更（回流 01 改策划）→</button>`
              ).join("")}
            </div>
          </div>
        </div>`
      : "";
    const urgentAlertTopHtml = reqDefectAlertTopHtml + (codeRejectedPkgsTop.length
      ? `<div style="margin:0 0 10px;padding:12px 15px;border-radius:10px;border:1px solid rgba(207,160,88,0.62);background:rgba(207,160,88,0.1);color:#f2e6cf;" role="alert">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;">
            <div style="flex:1;min-width:240px;">
              <strong style="font-size:13.5px;color:var(--gold-bright);">↻ 有 ${codeRejectedPkgsTop.length} 项自动检查未通过（不需要你人工看代码）</strong>
              ${codeRejectedPkgsTop.map((p) => {
                const humanName = _groupHumanName(p.group_id);
                const reasonZh = _friendlyFailTitle(p.failure?.code || p.status);
                const rawDetail = String(p.failure?.detail || "").trim();
                const findingCount = Array.isArray(p.failure?.evidence?.findings) ? p.failure.evidence.findings.length : 0;
                return `<div style="margin-top:6px;font-size:12.5px;line-height:1.45;">
                  <strong>${esc(humanName)}</strong> — ${esc(reasonZh)}${findingCount ? `（共 ${findingCount} 条机器意见）` : ""}
                  ${rawDetail ? `<details style="margin-top:4px;font-size:11.5px;color:var(--text-muted);">
                    <summary style="cursor:pointer;">查看技术细节（仅工程排查用）</summary>
                    <pre style="white-space:pre-wrap;max-height:160px;overflow:auto;margin:6px 0 0;padding:8px;border-radius:6px;background:rgba(0,0,0,0.28);font-size:11px;">${esc(rawDetail.slice(0, 1200))}</pre>
                  </details>` : ""}
                </div>`;
              }).join("")}
            </div>
            <div style="display:flex;gap:8px;flex-wrap:wrap;">
              ${snapshot.paused ? renderPausedActionHint() : codeRejectedPkgsTop.slice(0, 2).map((p) => {
                const isRwBusy = _isBtnBusy("autorun_rework", p.group_id);
                return `<button type="button" class="primary-btn btn-xs${isRwBusy ? " exec-btn-loading" : ""}" data-exec-action="autorun_rework" data-task="${esc(p.group_id)}" ${busy ? "disabled" : ""}>${isRwBusy ? `<span class="exec-btn-spinner" aria-hidden="true"></span>正在返工执行中…` : `↻ 自动返工重修`}</button>`;
              }).join("")}
            </div>
          </div>
        </div>`
      : "");
    const aiErrorGroups = [];
    for (const gObj of Object.values(snapshot.groups || {})) {
      if (!gObj || gObj.delivery) continue;
      for (const it of Object.values(gObj.items || {})) {
        const ae = it?.last_ai_error;
        if (ae && !it.artifact) {
          aiErrorGroups.push({
            groupId: gObj.group_id,
            taskTitle: it.title || it.task_id,
            model: ae.model || ae.details?.model || "",
            msg: String(ae.message || ae.error_code || "模型调用失败").slice(0, 140),
          });
          break; // 每组只报一条摘要，不刷屏
        }
      }
    }
    const aiErrBannerHtml = aiErrorGroups.length
      ? `<div style="margin:0 0 10px;padding:10px 14px;border-radius:10px;border:1px solid rgba(196,90,69,0.75);background:rgba(196,90,69,0.14);color:#f8d9d2;font-size:12.5px;" role="alert">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;">
            <div>
              <strong style="color:#ffb4a4;">⚠ 有 ${aiErrorGroups.length} 个组因模型调用失败卡住了：</strong>
              ${aiErrorGroups.slice(0, 3).map((e) => `<div style="margin-top:4px;"><strong>${esc(e.taskTitle)}</strong> — ${esc(e.msg)}${e.model ? `（${esc(e.model)}）` : ""}</div>`).join("")}
            </div>
            <button type="button" class="quiet-btn btn-xs" data-exec-action="editl3roster">更换健康模型</button>
          </div>
        </div>`
      : "";
    const statusBannersHtml = [
      renderExecutionPauseBanner(snapshot),
      snapshot.authorization_revoked ? `<div class="exec-banner-alert" role="alert">⛔ 编排层已撤回执行授权，请前往第二层确认后再重新派发。</div>` : "",
      budget.blocked ? `<div class="exec-error" role="alert">${esc(budget.reason)}</div>` : "",
      urgentAlertTopHtml,
      aiErrBannerHtml,
    ].filter(Boolean).join("");

    const runnableGroups = (() => {
      const out = [];
      const seen = new Set();
      for (const [gid, g] of Object.entries(snapshot.groups || {})) {
        if (!g || !g.mutable || g.pending_review) continue;
        const delivStatus = String(g.delivery?.status || "");
        let ok = false;
        if (delivStatus) {
          ok = delivStatus === "DELIVERED";
        } else {
          const items = Object.values(g.items || {}).filter((it) => it && typeof it === "object");
          if (items.length > 0) {
            ok = items.some((it) => it.can_claim || it.state === "EXECUTING")
              || items.every((it) => it.state === "APPROVED");
          }
        }
        if (ok && !seen.has(gid)) {
          seen.add(gid);
          out.push(g);
        }
      }
      for (const entry of allPlanGroups) {
        if (!entry || !entry.can_dispatch) continue;
        const gid = entry.group_id;
        if (gid && !snapshot.groups?.[gid] && !seen.has(gid)) {
          seen.add(gid);
          out.push(entry);
        }
      }
      return out;
    })();
    const nextRunnable = Object.values(snapshot.groups || {}).find((g) => g && g.mutable && !g.delivery);
    const totalTasksAll = Object.values(snapshot.groups || {}).reduce((acc, g) => acc + Object.keys(g?.items || {}).length, 0);
    const approvedTasksAll = Object.values(snapshot.groups || {}).reduce((acc, g) => acc + Object.values(g?.items || {}).filter((it) => it && it.state === "APPROVED").length, 0);
    const pendingTasksAll = Object.values(snapshot.groups || {}).reduce((acc, g) => acc + Object.values(g?.items || {}).filter((it) => it && it.state === "PENDING_GOD").length, 0);
    const _maxItemRetriesAll = normalizeAutorunMaxRetries(snapshot?.autorun_max_item_retries ?? 3);
    const waitingDispositionAll = Object.values(snapshot.groups || {}).reduce((acc, g) => acc + Object.values(g?.items || {}).filter((it) => it && (it.state === "WAITING_DISPOSITION" || isRetryExhaustedItem(it, _maxItemRetriesAll))).length, 0);
    const activeStatusLabel = activeItems.length
      ? activeGroupIds.size > 1
        ? `🟢 并行推进 ${activeGroupIds.size} 组（${activeItems.length} 项）：${esc(activeItems.slice(0, 2).join("、"))}`
        : `🟢 正在做：${esc(activeItems.slice(0, 2).join("、"))}`
      : "⚪ 当前空闲";
    const runWaveOrNextBtn = snapshot.paused
      ? renderPausedActionHint()
      : runnableGroups.length >= 2
      ? (() => {
          const isWaveBusy = _isBtnBusy("autorun_wave", "");
          return `<button type="button" class="primary-btn btn-xs${isWaveBusy ? " exec-btn-loading" : ""}" data-exec-action="autorun_wave" ${busy ? "disabled" : ""}>${isWaveBusy ? `<span class="exec-btn-spinner" aria-hidden="true"></span>正在并行推进…` : `⚡ 并行推进 ${Math.min(4, runnableGroups.length)} 组（需人审项自动停）`}</button>`;
        })()
      : nextRunnable
      ? (() => {
          const isRunBusy = _isBtnBusy("autorunreview", nextRunnable.group_id);
          const hasRigid = Object.values(nextRunnable.items || {}).some((it) => it && (it.rigidity === "RIGID" || it.sampled));
          const label = hasRigid
            ? `▶ 运行 ${nextRunnable.group_id}（做好停在顶部等你审）`
            : `▶ 运行 ${nextRunnable.group_id}（自动校验，无需人审）`;
          return `<button type="button" class="primary-btn btn-xs${isRunBusy ? " exec-btn-loading" : ""}" data-exec-action="autorunreview" data-task="${esc(nextRunnable.group_id)}" ${busy ? "disabled" : ""}>${isRunBusy ? `<span class="exec-btn-spinner" aria-hidden="true"></span>执行中…` : esc(label)}</button>`;
        })()
      : "";
    const fourInfoBar = IN_STUDIO
      ? `${statusBannersHtml}`
      : `
      <section class="game-card" style="padding:12px 16px;margin-bottom:10px;border:1px solid rgba(212,180,117,0.34);background:linear-gradient(120deg,rgba(212,180,117,0.08),rgba(20,22,27,0.96) 55%);" aria-label="执行层极简大屏">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:14px;flex-wrap:wrap;">
          <div style="flex:1;min-width:220px;">
            <div style="display:flex;align-items:baseline;gap:10px;flex-wrap:wrap;">
              <strong style="font-size:15px;color:var(--text);">已完成 ${mergedGrpCount} / ${totalGrpCount || 1} 组</strong>
              <span style="font-size:12px;color:var(--gold-bright);">${pctGrp}% · 任务 ${approvedTasksAll}/${totalTasksAll}</span>
              <span style="font-size:12px;color:var(--text-muted);">${activeStatusLabel}</span>
              <span style="font-size:12px;color:${(waitingDispositionAll || pendingTasksAll || reviewNeeded.length) ? "var(--danger-text)" : "var(--ok)"};">${waitingDispositionAll ? `⚠ 待人工裁决 ${waitingDispositionAll} 项` : pendingTasksAll ? `◈ 待你审核 ${pendingTasksAll} 项` : reviewNeeded.length ? `⚠ ${reviewNeeded.length} 组待处理` : "✓ 暂无待审"}</span>
            </div>
            <div class="track" style="margin-top:6px;"><div class="fill fill-gold" style="width:${pctGrp}%"></div></div>
          </div>
          <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;">
            ${runWaveOrNextBtn}
            ${waitingAuth ? `<button type="button" class="primary-btn btn-xs" data-exec-action="g1">← 去编排层选栈派单</button>` : ""}
            <button type="button" class="quiet-btn btn-xs" data-exec-action="refresh">↻ 刷新</button>
          </div>
        </div>
      </section>
      ${statusBannersHtml}
    `;

    // 总合流台是否需要置顶直显（不藏在折叠区）
    const integObj = snapshot.integration || {};
    const integState = String(integObj.state || "");
    const integPkgs = Array.isArray(integObj.packages) ? integObj.packages : [];
    const hasDirtyOrRejectedPkg = integPkgs.some(
      (p) => p && (p.status === "DIRTY" || p.status === "REJECTED" || p.status === "SUSPENDED_REQ_DEFECT")
    );
    const allGroupsMergedAwaitingComplete = Boolean(
      totalGrpCount > 0 && mergedGrpCount >= totalGrpCount && integState === "COLLECTING"
    );
    const shouldPinTotalIntegration = Boolean(
      snapshot.integration && (
        integState === "AWAITING_TOTAL_ACCEPTANCE"
        || integState === "REWORK"
        || integState === "QA_FINAL_RUNNING"
        || hasDirtyOrRejectedPkg
        || allGroupsMergedAwaitingComplete
      )
    );
    const totalIntegrationHtml = renderTotalIntegration();

    // 轻量组切换 Pills（无需展开折叠面板即可随时切换 selectedGroupId）
    const dispatchedGroups = Object.values(snapshot.groups || {}).filter((gObj) => gObj && gObj.group_id);
    const groupPillsHtml = dispatchedGroups.length
      ? `<nav class="game-card" style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;padding:8px 12px;margin-bottom:10px;" aria-label="切换执行组">
          <span style="font-size:11.5px;color:var(--text-muted);margin-right:2px;">执行组：</span>
          ${dispatchedGroups.map((gObj) => {
            const gid = String(gObj.group_id || "");
            const isSel = gid === selectedGroupId;
            const gItems = Object.values(gObj.items || {}).filter((it) => it && typeof it === "object");
            const wdCnt = gItems.filter((it) => it.state === "WAITING_DISPOSITION" || isRetryExhaustedItem(it, normalizeAutorunMaxRetries(snapshot?.autorun_max_item_retries ?? 3))).length;
            const pgCnt = gItems.filter((it) => it.state === "PENDING_GOD").length;
            const execCnt = gItems.filter((it) => it.state === "EXECUTING").length;
            const delivStatus = String(gObj.delivery?.status || "");
            const isMerged = delivStatus === "MILESTONE_ACTIVE" || delivStatus === "MERGED";
            const hasGrpReview = Boolean(gObj.pending_review) || delivStatus === "TECH_REJECTED";
            const badgeText = wdCnt
              ? `⚠ ${wdCnt}`
              : hasGrpReview
              ? "⚠"
              : pgCnt
              ? `◈ ${pgCnt}`
              : execCnt
              ? "●"
              : isMerged
              ? "✓"
              : delivStatus === "DELIVERED"
              ? "↗"
              : "";
            const borderColor = isSel
              ? "rgba(212,180,117,0.85)"
              : (wdCnt || hasGrpReview)
              ? "rgba(224,108,85,0.65)"
              : pgCnt
              ? "rgba(212,180,117,0.5)"
              : isMerged
              ? "rgba(108,184,140,0.45)"
              : "rgba(255,255,255,0.12)";
            const bgColor = isSel
              ? "rgba(212,180,117,0.18)"
              : (wdCnt || hasGrpReview)
              ? "rgba(196,90,69,0.14)"
              : "rgba(255,255,255,0.03)";
            const textColor = isSel
              ? "var(--gold-bright,#e7c987)"
              : (wdCnt || hasGrpReview)
              ? "#ffb4a4"
              : isMerged
              ? "var(--ok,#6fbf95)"
              : "var(--text,#f2efe8)";
            const dotHtml = (wdCnt || pgCnt || hasGrpReview)
              ? `<span aria-hidden="true" style="display:inline-block;width:6px;height:6px;border-radius:50%;background:${(wdCnt || hasGrpReview) ? "#e06c55" : "#e0b35c"};"></span>`
              : "";
            const tipParts = [gid];
            if (isMerged) tipParts.push("已合入");
            else if (delivStatus) tipParts.push(labels[delivStatus] || delivStatus);
            if (wdCnt) tipParts.push(`待人工裁决 ${wdCnt} 项`);
            if (pgCnt) tipParts.push(`待审核 ${pgCnt} 项`);
            if (hasGrpReview && !wdCnt) tipParts.push("待处理");
            if (execCnt) tipParts.push(`执行中 ${execCnt} 项`);
            return `<button type="button" class="quiet-btn btn-xs${isSel ? " is-active-filter" : ""}" data-exec-action="select" data-task="${esc(gid)}" title="${esc(tipParts.join(" · "))}" aria-pressed="${isSel ? "true" : "false"}" style="display:inline-flex;align-items:center;gap:5px;border-color:${borderColor};background:${bgColor};color:${textColor};">${dotHtml}<span>${esc(gid)}</span>${badgeText ? `<small style="opacity:0.9;">${esc(badgeText)}</small>` : ""}</button>`;
          }).join("")}
        </nav>`
      : "";

    // 收纳所有次要工程面板到单个默认折叠区，默认主界面只保留用户指定的 4 类信息
    const advancedPanelHtml = `
      <details class="exec-sub-panel" data-details="exec-advanced" style="margin-top:14px;">
        <summary style="cursor:pointer;font-size:12.5px;color:var(--text-muted);">工程详情（高级 · 流水线 / 总合流台 / 角色阵容 / 实时动态）</summary>
        <div style="margin-top:12px;display:flex;flex-direction:column;gap:12px;">
          ${renderPipelineGraph()}
          ${shouldPinTotalIntegration
            ? `<div class="exec-note" style="padding:8px 12px;border-radius:8px;border:1px solid rgba(255,255,255,0.08);background:rgba(255,255,255,0.02);">↑ 总合流台当前处于待处理/终检/总验收状态，已置顶显示在页面上方，无需在此重复展开。</div>`
            : totalIntegrationHtml}
          ${renderAiRosterPanel()}
          ${spoolDeadLettersHtml}
          ${renderLiveEventsCard()}
        </div>
      </details>`;

    if (!group) {
      if (liveHost) liveHost.style.display = "none";
      if (liveTopSlot) liveTopSlot.innerHTML = "";
      const preCard = _renderPreL3GuideCard({ awaitingDispatch: true, totalGroups: totalGrpCount });
      board.innerHTML = `${errorBox}${statusBannersHtml}${workingBannerHtml}${preCard}`;
      return;
    }

    void syncLiveWindow(false);
    void syncPlaywindowButton(snapshot?.project_id || selection?.project || "");

    const allItems = Object.values(group.items);
    const pendingCount = allItems.filter((it) => it.state === "PENDING_GOD").length;
    const producedCount = allItems.filter((it) => Boolean(it.artifact)).length;
    const approvedCount = allItems.filter((it) => it.state === "APPROVED").length;

    const matches = (item) =>
      (!discipline || item.discipline === discipline)
      && (!pendingOnly || item.state === "PENDING_GOD")
      && (!producedOnly || Boolean(item.artifact))
      && (!query || `${item.task_id} ${item.title} ${item.req_id}`.toLowerCase().includes(query.toLowerCase()));
    const items = allItems.filter(matches);
    const deadlines = Object.values(snapshot.groups)
      .flatMap((record) => Object.values(record.items))
      .flatMap((item) => [
        item.claim ? item.claim.expires_at * 1000 : 0,
        item.blocking && !item.blocking.resolved_at && !item.blocking.frozen_at ? item.blocking.freeze_due_at * 1000 : 0,
      ])
      .filter((deadline) => deadline > Date.now());
    if (deadlines.length) {
      leaseTimer = setTimeout(
        () => void refresh(true),
        Math.min(2147483647, Math.max(0, Math.min(...deadlines) - Date.now() + 250))
      );
    }

    const groupBanners = [];
    if (group.authorization_blocker) {
      const ab = group.authorization_blocker;
      const abText = typeof ab === "string" ? ab : (ab.reason || ab.message || "当前执行组授权受阻，请展开排查详情。");
      const abRaw = typeof ab === "object" ? `<details style="margin-top:6px;"><summary style="cursor:pointer;font-size:11.5px;">展开排查详情</summary><pre style="white-space:pre-wrap;font-size:11px;max-height:160px;overflow:auto;margin-top:4px;">${esc(JSON.stringify(ab, null, 2))}</pre></details>` : "";
      const isSyncAuthBusy = _isBtnBusy("sync_l2_rework", "");
      const syncAuthBtnHtml = (_isSyncableAuthBlocker(ab) && snapshot.remote_role !== "orchestrator")
        ? `<div class="exec-actions" style="margin-top:8px;">
            <button type="button" class="primary-btn btn-xs${isSyncAuthBusy ? " exec-btn-loading" : ""}" data-exec-action="sync_l2_rework" data-auth-sync-btn="1" data-group="${esc(group.group_id)}" ${busy ? "disabled" : ""}>${isSyncAuthBusy ? `<span class="exec-btn-spinner" aria-hidden="true"></span>正在同步 L2 重派授权…` : "↻ 同步 L2 重派授权"}</button>
          </div>`
        : "";
      groupBanners.push(`<div class="exec-banner-alert" data-auth-blocker-banner="1">授权阻断：${esc(abText)}${syncAuthBtnHtml}${abRaw}</div>`);
    }
    if (group.rework_stop) {
      const rs = group.rework_stop;
      const rsText = typeof rs === "string" ? rs : (rs.reason || rs.message || "返工已达到上限停机，等待编排层重新授权。");
      const rsRaw = typeof rs === "object" ? `<details style="margin-top:6px;"><summary style="cursor:pointer;font-size:11.5px;">展开排查详情</summary><pre style="white-space:pre-wrap;font-size:11px;max-height:160px;overflow:auto;margin-top:4px;">${esc(JSON.stringify(rs, null, 2))}</pre></details>` : "";
      groupBanners.push(`<div class="exec-banner-alert">返工已停机：${esc(rsText)}（等待编排层重新授权派发）${rsRaw}</div>`);
    }
    const groupPassed = group.delivery?.status === "MILESTONE_ACTIVE" || group.delivery?.status === "MERGED";
    if (group.last_total_rejection && !groupPassed) {
      groupBanners.push(renderLastTotalRejectionHtml(group.last_total_rejection));
    }
    const baselineMismatch = Boolean(
      group.baseline_mismatch
      || (group.baseline && snapshot.baseline && JSON.stringify(group.baseline) !== JSON.stringify(snapshot.baseline))
      || (typeof group.authorization_blocker === "string" && group.authorization_blocker.includes("基线"))
    );
    if (baselineMismatch && !group.delivery && !group.pending_review) {
      groupBanners.push(`<div class="exec-banner-warn">
        <strong>技术契约或基线已变化，需运营确认后重绑基线</strong>
        <div class="exec-inline-ctrl">
          <input type="text" data-review-field="rebind:${esc(group.group_id)}:reason" value="${esc(drafts.get(`rebind:${group.group_id}:reason`) || "")}" placeholder="重绑原因（必填）" style="min-width:220px" />
          ${btn("rebind_baseline", group.group_id, false, true)}
        </div>
      </div>`);
    }

    const inlineDispositionHtml = buildInlineDispositionHtml(snapshot);

    const pendingReviewItems = [];
    for (const gObj of Object.values(snapshot.groups || {})) {
      if (!gObj || gObj.delivery || gObj.pending_review) continue;
      for (const it of Object.values(gObj.items || {})) {
        if (it && it.state === "PENDING_GOD") pendingReviewItems.push({ group: gObj, item: it });
      }
    }
    const inlineReviewHtml = pendingReviewItems.length
      ? `<section class="game-card" style="padding:14px 16px;margin-bottom:12px;border:1px solid rgba(212,180,117,0.72);background:rgba(212,180,117,0.08);" aria-label="待你审核的内容">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;margin-bottom:10px;flex-wrap:wrap;">
            <strong style="font-size:14px;color:var(--gold-bright);">◈ 待你审核（${pendingReviewItems.length} 项）— 对照清单看实物后决定通过或退回</strong>
            <span class="exec-note">批准后合入游戏；退回后会按你的意见自动重做</span>
          </div>
          <div style="display:flex;flex-direction:column;gap:12px;">
            ${pendingReviewItems.map(({ group: gObj, item: it }) => {
              const art = it.artifact;
              const files = Array.isArray(art?.files) ? art.files : [];
              const imgFiles = files.filter((f) => classifyFile(f) === "image");
              const audioFiles = files.filter((f) => classifyFile(f) === "audio");
              const htmlFiles = files.filter((f) => /\.html?$/i.test(String(f.path || "")));
              const acList = Array.isArray(it.acceptance_criteria) ? it.acceptance_criteria : [];
              const aiReview = (art?.checks || []).find((c) => c && c.check_id === "AI.REVIEW.v1");
              const aiNote = aiReview ? String(aiReview.detail || aiReview.message || "").slice(0, 180) : "";

              const acHtml = acList.length
                ? `<div style="padding:10px 12px;border-radius:8px;background:rgba(212,180,117,0.07);border:1px solid rgba(212,180,117,0.28);margin-bottom:10px;">
                    <div style="font-size:12px;font-weight:600;color:var(--gold-bright);margin-bottom:6px;">这次请你检查什么？（对照以下 ${acList.length} 条逐项确认）</div>
                    <div style="display:flex;flex-direction:column;gap:5px;">
                      ${acList.map((ac) => {
                        const isHard = String(ac.strength || "").toUpperCase() === "HARD";
                        return `<label style="display:flex;align-items:flex-start;gap:7px;font-size:12px;line-height:1.45;color:var(--text);cursor:pointer;">
                          <input type="checkbox" style="margin-top:3px;" />
                          <span><span style="display:inline-block;padding:0 5px;margin-right:5px;border-radius:4px;font-size:10.5px;background:${isHard ? "rgba(196,90,69,0.22)" : "rgba(255,255,255,0.08)"};color:${isHard ? "#ffb4a4" : "var(--text-muted)"};">${isHard ? "必看" : "建议"}</span>${esc(ac.text || ac.ac_id || "")}</span>
                        </label>`;
                      }).join("")}
                    </div>
                  </div>`
                : `<div style="padding:8px 10px;border-radius:8px;background:rgba(255,255,255,0.04);font-size:12px;color:var(--text-muted);margin-bottom:10px;">这次请你检查：画面/声音是否清楚、是否符合游戏主题风格、有没有破图或静音错位。</div>`;

              const allPreviewParts = [];
              if (audioFiles.length && art) {
                allPreviewParts.push(`<div style="display:flex;flex-direction:column;gap:6px;margin-bottom:8px;">${audioFiles.map((f) => {
                  const url = artifactFileUrl(gObj.group_id, it.task_id, f.path, art.version);
                  return `<div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;background:#101216;padding:6px 10px;border-radius:8px;border:1px solid rgba(255,255,255,0.08);">
                    <span style="font-size:12px;color:var(--text);">♪ ${esc(String(f.path || "").split("/").pop())}</span>
                    <audio controls preload="none" src="${esc(url)}" style="height:32px;flex:1;min-width:220px;"></audio>
                  </div>`;
                }).join("")}</div>`);
              }
              if (imgFiles.length && art) {
                allPreviewParts.push(`<div style="display:grid;grid-template-columns:repeat(auto-fill,minmax(160px,1fr));gap:8px;margin-bottom:8px;">${imgFiles.map((f) => {
                  const url = artifactFileUrl(gObj.group_id, it.task_id, f.path, art.version);
                  const fname = String(f.path || "").split("/").pop();
                  return `<a href="${esc(url)}" target="_blank" rel="noopener" style="display:flex;flex-direction:column;gap:4px;padding:6px;border-radius:8px;background:#0c0d11;border:1px solid rgba(255,255,255,0.12);text-decoration:none;color:var(--text-muted);font-size:11px;">
                    <img src="${esc(url)}" alt="${esc(fname)}" loading="lazy" style="width:100%;height:120px;object-fit:contain;background:#08090c;border-radius:5px;display:block;" />
                    <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${esc(fname)}</span>
                  </a>`;
                }).join("")}</div>`);
              }
              if (htmlFiles.length && art) {
                const hf = htmlFiles[0];
                const url = artifactFileUrl(gObj.group_id, it.task_id, hf.path, art.version);
                allPreviewParts.push(`<iframe src="${esc(url)}" title="${esc(it.title || it.task_id)}" sandbox="allow-scripts allow-same-origin" style="width:100%;height:340px;border:1px solid rgba(255,255,255,0.12);border-radius:8px;background:#0e1013;"></iframe>`);
              }
              const previewHtml = allPreviewParts.join("") || `<p class="exec-note">该任务暂无图片/音频/网页文件。</p>`;
              const enabled = gObj.mutable && snapshot.remote_role !== "orchestrator";
              return `<article style="padding:12px 14px;border-radius:10px;border:1px solid rgba(255,255,255,0.12);background:rgba(14,16,20,0.92);">
                <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;margin-bottom:8px;">
                  <div>
                    <strong style="font-size:14px;color:var(--text);">${esc(it.title || it.task_id)}</strong>
                    <span class="exec-note" style="margin-left:8px;">${esc(labels[it.discipline] || it.discipline)} · ${esc(gObj.group_id)} · 共 ${files.length} 个文件</span>
                  </div>
                  ${enabled ? `<div data-review-group="${esc(gObj.group_id)}" style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;">
                    <input type="text" data-feedback="${esc(it.task_id)}" value="${esc(drafts.get(it.task_id) || "")}" placeholder="退回原因（退回时必填）" style="min-width:200px;padding:5px 8px;border-radius:6px;border:1px solid rgba(255,255,255,0.16);background:#15181e;color:#f2efe8;" />
                    <button type="button" class="primary-btn btn-xs" data-exec-action="approve" data-task="${esc(it.task_id)}">✓ 批准通过</button>
                    <button type="button" class="quiet-btn btn-xs" data-exec-action="reject" data-task="${esc(it.task_id)}">↻ 退回重做</button>
                  </div>` : ""}
                </div>
                ${acHtml}
                ${aiNote ? `<div style="font-size:11.5px;color:var(--ok);margin-bottom:8px;">AI 预检摘要：${esc(aiNote)}${aiNote.length >= 180 ? "…" : ""}</div>` : ""}
                ${previewHtml}
              </article>`;
            }).join("")}
          </div>
        </section>`
      : "";

    const advancedGroupPanelHtml = `
      <details class="exec-sub-panel" data-details="exec-worktable"${pendingOpenWorktable ? " open" : ""} style="margin-top:10px;">
        <summary style="cursor:pointer;font-size:12px;color:var(--text-muted);">详细任务清单与人工工作台（${esc(group.group_id)} · ${allItems.length} 项）</summary>
        <section class="game-card exec-section" style="margin-top:10px;" aria-label="人工检验与产出工作台">
          <div class="exec-section-head">
            <div>
              <h2>人工检验与产出工作台 · ${esc(group.group_id)}（${esc(snapshot.spec_version)}）</h2>
              <p class="exec-note">${group.mutable ? "点击「运行生产（停在人工检验）」让 AI 跑出代码/图片/音频并停在待审核状态，逐项查看实物效果后再点「批准通过」或「退回修改」。" : (group.abandoned ? "本组已放弃。" : "本组已交付，下方可继续查看全部历史产出与检验记录。")}</p>
            </div>
            <div class="exec-actions" style="margin:0;">
              ${group.mutable && !group.delivery ? (snapshot.paused ? renderPausedActionHint() : `${btn("autorunreview", group.group_id)}${btn("autorun", group.group_id, true)}`) : ""}
            </div>
          </div>
          ${groupBanners.join("")}

          <div class="exec-inspect-bar">
            <div class="exec-inspect-stats">
              <span class="exec-inspect-chip ${pendingCount ? "is-alert" : ""}">待你检验 <strong>${pendingCount}</strong></span>
              <span class="exec-inspect-chip">已产出可预览 <strong>${producedCount}</strong> / ${allItems.length}</span>
              <span class="exec-inspect-chip is-ok">已批准通过 <strong>${approvedCount}</strong></span>
            </div>
            <div class="exec-inspect-filters">
              <button type="button" class="quiet-btn btn-xs ${!pendingOnly && !producedOnly ? "is-active-filter" : ""}" data-exec-action="filtermode" data-task="all">全部 (${allItems.length})</button>
              <button type="button" class="quiet-btn btn-xs ${pendingOnly ? "is-active-filter" : ""}" data-exec-action="filtermode" data-task="pending">◈ 仅看待你检验 (${pendingCount})</button>
              <button type="button" class="quiet-btn btn-xs ${producedOnly ? "is-active-filter" : ""}" data-exec-action="filtermode" data-task="produced">✦ 已有产出 (${producedCount})</button>
            </div>
          </div>

          <div class="exec-disciplines">${group.progress.map(renderProgress).join("")}</div>
          <form class="exec-tools" data-exec-filter style="margin-top:12px;">
            <label>分工 <select name="discipline"><option value="">全部</option>${[...new Set(snapshot.plan.groups.flatMap((entry) => entry.disciplines_present || []))]
              .map((id) => `<option value="${esc(id)}" ${id === discipline ? "selected" : ""}>${labels[id] || id}</option>`).join("")}</select></label>
            <label>搜索 <input name="query" value="${esc(query)}" placeholder="任务编号或名称"></label>
            <label><input name="pending" type="checkbox" ${pendingOnly ? "checked" : ""}> 仅看待检验</label>
            <button class="quiet-btn btn-xs" type="submit">筛选</button>
          </form>
          <div class="exec-layout">
            <section aria-labelledby="execution-items-title">
              <h2 id="execution-items-title">产出实物预览与人工检验</h2>
              ${items.map(renderItem).join("") || '<p class="exec-note">当前筛选条件下没有任务项。</p>'}
            </section>
            <section aria-labelledby="execution-delivery-title">
              <h2 id="execution-delivery-title">总合流器 · 增量合入总工程</h2>
              ${renderDelivery(group)}
            </section>
          </div>
        </section>
      </details>`;

    const mediaTaskGroups = [];
    for (const gObj of Object.values(snapshot.groups || {})) {
      for (const it of Object.values(gObj?.items || {})) {
        const art = it?.artifact;
        if (!art || !Array.isArray(art.files)) continue;
        const imgs = art.files.filter((f) => classifyFile(f) === "image");
        const auds = art.files.filter((f) => classifyFile(f) === "audio");
        if (imgs.length || auds.length) {
          mediaTaskGroups.push({
            groupId: gObj.group_id,
            taskId: it.task_id,
            title: it.title || it.task_id,
            discipline: it.discipline,
            state: it.state,
            version: art.version,
            imgs,
            auds,
            acList: Array.isArray(it.acceptance_criteria) ? it.acceptance_criteria : [],
          });
        }
      }
    }
    const totalImgCount = mediaTaskGroups.reduce((s, m) => s + m.imgs.length, 0);
    const totalAudCount = mediaTaskGroups.reduce((s, m) => s + m.auds.length, 0);
    const mediaGalleryHtml = mediaTaskGroups.length
      ? `<section class="game-card" style="padding:12px 14px;margin-top:10px;" aria-label="美术与音频实物直览">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:10px;flex-wrap:wrap;">
            <strong style="font-size:13px;color:var(--text);">🎨 已产出美术与音频（图 ${totalImgCount} · 音 ${totalAudCount}）</strong>
            <span class="exec-note">当前美术由文本 LLM 手写 SVG 几何图元生成（非生图模型）；点图可放大</span>
          </div>
          <div style="display:flex;flex-direction:column;gap:12px;">
            ${mediaTaskGroups.map((m) => `
              <div style="padding:10px 12px;border-radius:9px;background:rgba(255,255,255,0.025);border:1px solid rgba(255,255,255,0.08);">
                <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;margin-bottom:8px;">
                  <div>
                    <strong style="font-size:12.5px;color:var(--text);">${esc(m.title)}</strong>
                    <span class="exec-note" style="margin-left:8px;">${esc(labels[m.discipline] || m.discipline)} · ${esc(m.state === "APPROVED" ? "已通过" : m.state === "PENDING_GOD" ? "待你审核" : m.state)}</span>
                  </div>
                  ${m.acList.length ? `<details style="font-size:11.5px;color:var(--gold-bright);">
                    <summary style="cursor:pointer;">查看这份产出的检验标准（${m.acList.length} 条）</summary>
                    <ul style="margin:6px 0 0 18px;padding:0;color:var(--text-sub);line-height:1.5;max-width:720px;">
                      ${m.acList.map((ac) => `<li><strong>${String(ac.strength || "").toUpperCase() === "HARD" ? "[必看]" : "[建议]"}</strong> ${esc(ac.text || "")}</li>`).join("")}
                    </ul>
                  </details>` : ""}
                </div>
                ${m.auds.length ? `<div style="display:flex;flex-direction:column;gap:6px;margin-bottom:8px;">
                  ${m.auds.map((f) => {
                    const url = artifactFileUrl(m.groupId, m.taskId, f.path, m.version);
                    return `<div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;background:#101216;padding:6px 10px;border-radius:8px;border:1px solid rgba(255,255,255,0.08);">
                      <span style="font-size:12px;color:var(--text);">♪ ${esc(String(f.path || "").split("/").pop())}</span>
                      <audio controls preload="none" src="${esc(url)}" style="height:30px;flex:1;min-width:200px;"></audio>
                    </div>`;
                  }).join("")}
                </div>` : ""}
                ${m.imgs.length ? `<div style="display:grid;grid-template-columns:repeat(auto-fill,minmax(130px,1fr));gap:8px;">
                  ${m.imgs.map((f) => {
                    const url = artifactFileUrl(m.groupId, m.taskId, f.path, m.version);
                    const fname = String(f.path || "").split("/").pop();
                    return `<a href="${esc(url)}" target="_blank" rel="noopener" title="${esc(fname)}" style="display:flex;flex-direction:column;gap:4px;padding:6px;border-radius:8px;background:#101216;border:1px solid rgba(255,255,255,0.1);text-decoration:none;color:var(--text-muted);font-size:11px;">
                      <img src="${esc(url)}" alt="${esc(fname)}" loading="lazy" style="width:100%;height:84px;object-fit:contain;background:#0b0c0f;border-radius:5px;display:block;" />
                      <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${esc(fname)}</span>
                    </a>`;
                  }).join("")}
                </div>` : ""}
              </div>
            `).join("")}
          </div>
        </section>`
      : "";

    if (liveTopSlot) {
      liveTopSlot.innerHTML = `${errorBox}${fourInfoBar}${groupPillsHtml}${workingBannerHtml}${shouldPinTotalIntegration ? totalIntegrationHtml : ""}${inlineDispositionHtml}${inlineReviewHtml}`;
      board.innerHTML = `${mediaGalleryHtml}${advancedGroupPanelHtml}${advancedPanelHtml}`;
    } else {
      board.innerHTML = `${errorBox}${fourInfoBar}${groupPillsHtml}${workingBannerHtml}${shouldPinTotalIntegration ? totalIntegrationHtml : ""}${inlineDispositionHtml}${inlineReviewHtml}${mediaGalleryHtml}${advancedGroupPanelHtml}${advancedPanelHtml}`;
    }

    for (const root of [liveTopSlot, board].filter(Boolean)) {
      for (const detail of root.querySelectorAll("details")) {
        detail.open = detail.dataset.details === "resolve"
          || openDetails.has(detail.dataset.details)
          || (detail.dataset.details === "exec-worktable" && pendingOpenWorktable)
          || (detail.dataset.details === "total-pkgs" && detail.hasAttribute("open"));
      }
    }
    if (pendingOpenWorktable) {
      pendingOpenWorktable = false;
      const worktableEl = typeof board.querySelector === "function" ? board.querySelector('[data-details="exec-worktable"]') : null;
      if (worktableEl && typeof worktableEl.scrollIntoView === "function") {
        try {
          worktableEl.scrollIntoView({ behavior: "smooth", block: "start" });
        } catch (_) {
          /* ignore scroll errors in non-browser DOM */
        }
      }
    }
  }

  function renderProgress(row) {
    const pct = row.total ? Math.min(100, Math.round((row.approved / row.total) * 100)) : 0;
    return `<article class="exec-discipline">
      <div class="exec-between"><strong>${DISC_SUIT[row.discipline] || "✦"} ${labels[row.discipline] || row.discipline}</strong><span class="num">${row.approved} / ${row.total} 已通过</span></div>
      <div class="track" style="margin:8px 0;"><div class="fill ${pct === 100 ? "fill-ok" : "fill-gold"}" style="width:${pct}%"></div></div>
      <p class="num">待审核 ${row.pending} · 制作中 ${row.executing} · 待产出 ${row.missing}</p>
      </article>`;
  }

  function renderCcrEntryHtml(snap, group, item, failedChecksCount = 0) {
    const tid = String(item?.task_id || "").trim();
    if (!tid) return "";
    const compiledAcs = _compiledCcrAcceptanceItems(snap, group, item);
    const defaultAcId = compiledAcs[0]?.ac_id || (item.acceptance_criteria?.[0]?.ac_id) || `${tid}-AC1`;
    const curAcId = drafts.get(`ccr:${tid}:ac_id`) || defaultAcId;
    const curType = drafts.get(`ccr:${tid}:type`) || "CLARIFY";
    const failedCnt = Math.max(0, Number(failedChecksCount || 0));
    return `<details class="exec-sub-panel" data-details="ccr:${esc(tid)}">
        <summary>提交验收标准变更请求（CCR · ${failedCnt} 项失败检查）</summary>
        <div class="exec-inline-ctrl" style="flex-wrap:wrap;">
          <select data-review-field="ccr:${esc(tid)}:type">
            <option value="CLARIFY" ${curType === "CLARIFY" ? "selected" : ""}>CLARIFY（口径澄清）</option>
            <option value="TIGHTEN" ${curType === "TIGHTEN" ? "selected" : ""}>TIGHTEN（收紧标准）</option>
            <option value="EQUIVALENT_MEASUREMENT" ${curType === "EQUIVALENT_MEASUREMENT" ? "selected" : ""}>EQUIVALENT_MEASUREMENT（等价测量替换）</option>
            <option value="IN_ENVELOPE_TARGET" ${curType === "IN_ENVELOPE_TARGET" ? "selected" : ""}>IN_ENVELOPE_TARGET（包络内目标微调）</option>
            <option value="RELAX_OUT_OF_ENVELOPE" ${curType === "RELAX_OUT_OF_ENVELOPE" ? "selected" : ""}>RELAX_OUT_OF_ENVELOPE（超包络放宽·须人工）</option>
            <option value="L1_CHANGE" ${curType === "L1_CHANGE" ? "selected" : ""}>L1_CHANGE（需升级 L1 改策划）</option>
          </select>
          ${compiledAcs.length
            ? `<select data-review-field="ccr:${esc(tid)}:ac_id" style="max-width:220px;">${compiledAcs.map((ac) => `<option value="${esc(ac.ac_id)}" ${curAcId === ac.ac_id ? "selected" : ""}>${esc(ac.ac_id)}</option>`).join("")}</select>`
            : `<input type="text" data-review-field="ccr:${esc(tid)}:ac_id" value="${esc(curAcId)}" placeholder="ac_id" style="width:150px" />`}
          <input type="text" data-review-field="ccr:${esc(tid)}:proposed_standard" value="${esc(drafts.get(`ccr:${tid}:proposed_standard`) || "")}" placeholder="提议新标准（proposed_standard，必填）" style="min-width:220px" />
          <input type="text" data-review-field="ccr:${esc(tid)}:reproduction" value="${esc(drafts.get(`ccr:${tid}:reproduction`) || "")}" placeholder="复现与原因说明（reproduction，必填）" style="min-width:200px" />
          <input type="text" data-review-field="ccr:${esc(tid)}:replacement_verification" value="${esc(drafts.get(`ccr:${tid}:replacement_verification`) || "")}" placeholder="替代验证方式（可选，自动补默认）" style="min-width:180px" />
          <input type="text" data-review-field="ccr:${esc(tid)}:preserved_invariants" value="${esc(drafts.get(`ccr:${tid}:preserved_invariants`) || "")}" placeholder="保持不变的核心不变量（可选，自动补默认）" style="min-width:180px" />
          <input type="text" data-review-field="ccr:${esc(tid)}:risk_and_impact" value="${esc(drafts.get(`ccr:${tid}:risk_and_impact`) || "")}" placeholder="风险与影响评估（可选，自动补默认）" style="min-width:180px" />
          <input type="text" data-review-field="ccr:${esc(tid)}:attempted_solutions" value="${esc(drafts.get(`ccr:${tid}:attempted_solutions`) || "")}" placeholder="已尝试方案（分号分隔，可选）" style="min-width:180px" />
          ${btn("criteria_change_request", tid, true)}
        </div>
      </details>`;
  }

  function buildRestoreVersionOptions(item) {
    const rawList = Array.isArray(item?.version_history) && item.version_history.length
      ? item.version_history
      : (Array.isArray(item?.versions) ? item.versions : []);
    const options = [];
    for (const v of rawList) {
      if (!v || typeof v !== "object") continue;
      const ver = Number(v.version);
      if (!Number.isInteger(ver) || ver < 1) continue;
      const mode = String(v.verification_mode || "").trim();
      let reviewRes = String(v.ai_review_result || "").trim().toUpperCase();
      if (!reviewRes && Array.isArray(v.checks)) {
        const rev = v.checks.filter((c) => c && c.check_id === "AI.REVIEW.v1").pop();
        if (rev && rev.result) reviewRes = String(rev.result).trim().toUpperCase();
      }
      const restorable = typeof v.restorable === "boolean"
        ? v.restorable
        : (mode === "real" && reviewRes === "PASS");
      const fileCount = Number.isFinite(Number(v.file_count))
        ? Number(v.file_count)
        : (Array.isArray(v.files) ? v.files.length : 0);
      const filePaths = Array.isArray(v.file_paths)
        ? v.file_paths.map((p) => String(p || "").trim()).filter(Boolean)
        : (Array.isArray(v.files) ? v.files.map((f) => String(f?.path || "").trim()).filter(Boolean) : []);
      const createdRaw = String(v.created_at || "").trim();
      let timeText = "";
      if (createdRaw) {
        const dt = new Date(createdRaw);
        timeText = Number.isNaN(dt.getTime()) ? createdRaw.slice(0, 19) : dt.toLocaleTimeString();
      }
      const tag = restorable
        ? "★ 可回退 · real · AI.REVIEW PASS"
        : `${mode || "unknown"}${reviewRes ? ` · AI.REVIEW ${reviewRes}` : " · 未过审"}`;
      const parts = [`v${ver}`, tag, `${fileCount} 文件`];
      if (timeText) parts.push(timeText);
      options.push({
        version: ver,
        restorable,
        verification_mode: mode,
        ai_review_result: reviewRes,
        file_count: fileCount,
        file_paths: filePaths,
        created_at: createdRaw,
        label: parts.join(" · "),
      });
    }
    options.sort((a, b) => {
      if (a.restorable !== b.restorable) return a.restorable ? -1 : 1;
      return b.version - a.version;
    });
    return options;
  }

  function buildRestoreVersionPayload(group, item, opts = {}) {
    const taskId = String(item?.task_id || "").trim();
    const versionOptions = buildRestoreVersionOptions(item);
    const defaultVer = versionOptions.length ? versionOptions[0].version : 1;
    const rawVer = opts.ver !== undefined ? opts.ver : drafts.get(`restore:${taskId}:ver`);
    const ver = rawVer !== undefined && rawVer !== null && String(rawVer).trim() !== ""
      ? Number(rawVer)
      : defaultVer;
    const actor = String(
      opts.actor !== undefined ? opts.actor : (drafts.get(`restore:${taskId}:actor`) || "human_director")
    ).trim() || "human_director";
    const reason = String(
      opts.reason !== undefined ? opts.reason : (drafts.get(`restore:${taskId}:reason`) || "")
    ).trim();
    if (!Number.isInteger(ver) || ver < 1 || !reason) {
      return { ok: false, error: "回退版本请填写有效源版本号（>=1）与回退原因。" };
    }
    const payload = {
      task_id: taskId,
      expected_revision: group?.state_revision,
      source_version: ver,
      actor,
      audit_id: opts.audit_id || `restore-${taskId}-v${ver}-${Date.now()}`,
      reason,
    };
    const overridePath = String(
      opts.override_path !== undefined ? opts.override_path : (drafts.get(`restore:${taskId}:override_path`) || "")
    ).trim();
    const overrideContent = String(
      opts.override_content !== undefined ? opts.override_content : (drafts.get(`restore:${taskId}:override_content`) || "")
    );
    if (overridePath) {
      payload.file_overrides = { [overridePath]: overrideContent };
    }
    return { ok: true, payload };
  }

  function renderRestoreVersionHtml(snap, group, item, opts = {}) {
    const tid = String(item?.task_id || "").trim();
    if (!tid) return "";
    const disabled = Boolean(opts.disabled);
    const disabledAttr = disabled ? "disabled" : "";
    const versionOptions = buildRestoreVersionOptions(item);
    const draftVer = drafts.get(`restore:${tid}:ver`);
    const selectedVer = draftVer !== undefined && draftVer !== ""
      ? String(draftVer)
      : (versionOptions.length ? String(versionOptions[0].version) : "1");
    const knownPaths = Array.from(new Set(
      versionOptions.flatMap((o) => o.file_paths || [])
        .concat(Array.isArray(item?.artifact?.files) ? item.artifact.files.map((f) => String(f?.path || "").trim()).filter(Boolean) : [])
    ));
    const versionControlHtml = versionOptions.length
      ? `<select data-review-field="restore:${esc(tid)}:ver" data-restore-version-select="1" style="max-width:340px;" ${disabledAttr}>
          ${versionOptions.map((o) => `<option value="${esc(o.version)}" ${String(o.version) === selectedVer ? "selected" : ""}>${esc(o.label)}</option>`).join("")}
        </select>`
      : `<input type="number" min="1" data-review-field="restore:${esc(tid)}:ver" value="${esc(selectedVer)}" placeholder="源版本号" style="width:88px" ${disabledAttr} />`;
    const datalistId = `restore-files-${esc(tid)}`;
    const datalistHtml = knownPaths.length
      ? `<datalist id="${datalistId}">${knownPaths.map((p) => `<option value="${esc(p)}"></option>`).join("")}</datalist>`
      : "";
    const overridePathVal = String(drafts.get(`restore:${tid}:override_path`) || "");
    const overrideContentVal = String(drafts.get(`restore:${tid}:override_content`) || "");
    return `<details class="exec-sub-panel" data-details="restore:${esc(tid)}">
        <summary>回退历史版本（restore_version${versionOptions.length ? ` · ${versionOptions.length} 个历史版本` : ""}）</summary>
        <div class="exec-inline-ctrl">
          ${versionControlHtml}
          <input type="text" data-review-field="restore:${esc(tid)}:actor" value="${esc(drafts.get(`restore:${tid}:actor`) || "human_director")}" placeholder="操作人 actor" style="width:120px" ${disabledAttr} />
          <input type="text" data-review-field="restore:${esc(tid)}:reason" value="${esc(drafts.get(`restore:${tid}:reason`) || "")}" placeholder="回退原因（必填）" ${disabledAttr} />
          <button type="button" class="quiet-btn btn-xs" data-exec-action="restore_version" data-task="${esc(tid)}" ${disabledAttr}>回退版本</button>
        </div>
        <details class="exec-sub-panel" data-details="restore-override:${esc(tid)}" data-restore-overrides-panel="1" style="margin-top:6px;">
          <summary style="font-size:11.5px;">可选：单文件覆写（file_overrides，默认留空不改动原文件）</summary>
          <div style="display:flex;flex-direction:column;gap:6px;margin-top:6px;">
            <input type="text" data-review-field="restore:${esc(tid)}:override_path" value="${esc(overridePathVal)}" ${knownPaths.length ? `list="${datalistId}"` : ""} placeholder="相对路径（如 game/src/main.js，须为源版本已有文件）" ${disabledAttr} />
            ${datalistHtml}
            <textarea data-review-field="restore:${esc(tid)}:override_content" rows="3" placeholder="仅填写路径时生效：填入该文件的完整新内容" ${disabledAttr}>${esc(overrideContentVal)}</textarea>
          </div>
        </details>
      </details>`;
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
    const waiting = item.depends_on.filter((dep) => group.items[dep]?.state !== "APPROVED");
    const isPendingHuman = item.state === "PENDING_GOD";
    const retryCnt = Number(item.autorun_retry_count || 0);
    const machineStreak = Number(item.machine_failure_streak || 0);
    const resettableParked = Boolean(
      item.state === "WAITING_DISPOSITION"
      && (block?.kind === "no_verdict" || block?.kind === "retry_exhausted")
    );
    const canResetRetries = Boolean(
      enabled && !item.claim
      && (["QUEUED", "SCREEN_REJECTED", "REJECTED_BY_GOD"].includes(item.state) || resettableParked)
      && (retryCnt > 0 || machineStreak > 0 || resettableParked)
    );
    const canRestoreVersion = Boolean(
      enabled && !group.candidate && !item.claim
      && (item.state === "QUEUED" || item.state === "REJECTED_BY_GOD" || item.state === "WAITING_DISPOSITION")
      && (
        Number(artifact?.version || 0) > 1
        || (Array.isArray(item.version_history) && item.version_history.length > 0)
        || (Array.isArray(item.versions) && item.versions.length > 0)
      )
    );
    const failedChecks = (artifact?.checks || []).filter((c) => c.result === "FAIL");
    const canSubmitCcr = Boolean(
      snapshot.remote_role === "execution" && enabled && artifact && !item.derived
      && (failedChecks.length > 0 || item.state === "WAITING_DISPOSITION" || Boolean(group.last_total_rejection))
    );
    const modelEsc = artifact?.model_escalation || item.model_escalation || null;
    const pendingOverrideLabel = _extractPendingModelOverrideLabel(item);
    const repairInfo = artifact?.repair || null;
    const lastAiErr = item.last_ai_error || null;
    const freezeText = block?.freeze_due_at ? ` · 冻结截止 ${new Date(block.freeze_due_at * 1000).toLocaleString()}` : "";
    return `<article class="exec-item ${isPendingHuman ? "is-pending-human" : ""}" data-state="${item.state}">
      <div class="exec-between">
        <div><p class="exec-id">${DISC_SUIT[item.discipline] || "✦"} ${labels[item.discipline] || item.discipline} · ${esc(tid)}</p><h3>${esc(item.title)}</h3></div>
        <span class="exec-state-pill st-${esc(item.state)}">${labels[item.state] || item.state}</span>
      </div>
      <div class="exec-meta">
        <span>${artifact ? `第 ${artifact.version} 版 · ${(artifact.files || []).length} 个文件` : "尚未生成"}</span>
        <span>${item.rigidity === "RIGID" ? "主观人工检验（画面/音频）" : "自动校验通过"}</span>
        ${retryCnt > 0 ? `<span style="color:var(--warn)">自动重试 ${retryCnt} 次</span>` : ""}
        ${machineStreak > 0 ? `<span style="color:var(--warn)">连续机器异常 ${machineStreak} 次</span>` : ""}
        ${pendingOverrideLabel ? `<span class="exec-badge-mono" data-pending-model-override="1" style="border-color:rgba(212,180,117,0.65);color:var(--gold-bright,#e7c987);background:rgba(212,180,117,0.14);">下轮换模：${esc(pendingOverrideLabel)}</span>` : ""}
        ${modelEsc ? `<span style="color:var(--gold-bright)">模型升级：${esc(typeof modelEsc === "string" ? modelEsc : (modelEsc.to_model || modelEsc.model || JSON.stringify(modelEsc)))}</span>` : ""}
        ${waiting.length ? `<span>等待前置：${esc(waiting.join("、"))}</span>` : ""}
      </div>
      ${artifact ? renderRunTrace(artifact) : ""}
      ${repairInfo ? (() => {
        const roundsCnt = Array.isArray(repairInfo.rounds) ? repairInfo.rounds.length : Number(repairInfo.repair_round ?? 0);
        const outcome = String(repairInfo.outcome || "").trim();
        const escObj = repairInfo.escalation && typeof repairInfo.escalation === "object" ? repairInfo.escalation : null;
        const isEscalated = Boolean(escObj || outcome === "escalated" || repairInfo.escalated);
        const stopReason = String(repairInfo.stop_reason || escObj?.stop_reason || "").trim();
        const escDetail = String(escObj?.detail || "").trim();
        return `<div class="exec-note">自动修复：${esc(roundsCnt)} 轮${outcome ? `（${esc(outcome)}）` : ""}${isEscalated ? " · <strong>已升级</strong>" : ""}${stopReason ? ` · 停止原因：${esc(stopReason)}` : ""}${escDetail && escDetail !== stopReason ? `（${esc(escDetail)}）` : ""}</div>`;
      })() : ""}
      ${lastAiErr ? `<div class="exec-banner-warn" style="margin:6px 0;">最近 AI 调用异常：${esc(plainError(`[${lastAiErr.error_code || lastAiErr.code || "AI_ERROR"}] ${lastAiErr.message || lastAiErr.detail || ""}`))}</div>` : ""}
      ${artifact ? renderVisualPreview(group.group_id, tid, artifact) : ""}
      ${item.feedback ? `<p class="exec-note">修改意见：${esc(Array.isArray(item.feedback) ? item.feedback.join("；") : item.feedback)}</p>` : ""}
      ${block ? `<div class="exec-block">
        <p><strong>${block.kind === "no_verdict" ? "未裁定挂起（NO_VERDICT）" : "多次返工待处理"}</strong>${block.kind ? ` · <code>${esc(block.kind)}</code>` : ""}${freezeText}</p>
        ${block.reason ? `<p class="exec-note">${esc(block.reason)}</p>` : ""}
        ${group.mutable ? `<label class="exec-feedback">处理说明<textarea data-review-field="disposition:${esc(tid)}" rows="2" maxlength="2000">${esc(drafts.get(`disposition:${tid}`) || "")}</textarea></label>
          <div class="exec-actions">${btn("retryround", tid)}${btn("abandongroup", tid, true)}${canResetRetries ? btn("reset_autorun_retries", tid, true) : ""}</div>` : ""}
      </div>` : ""}
      ${canResetRetries && !block ? `<div class="exec-inline-ctrl">
        <input type="text" data-review-field="resetretry:${esc(tid)}" value="${esc(drafts.get(`resetretry:${tid}`) || "")}" placeholder="重置自动重试计数原因" />
        ${btn("reset_autorun_retries", tid, true)}
      </div>` : ""}
      ${canRestoreVersion ? renderRestoreVersionHtml(snapshot, group, item) : ""}
      ${canSubmitCcr ? renderCcrEntryHtml(snapshot, group, item, failedChecks.length) : ""}
      <details data-details="${esc(tid)}"><summary>查看验收标准与自动体检明细（${(item.acceptance_criteria || []).length} 条要求${artifact ? ` · ${(artifact.checks || []).length} 项体检` : ""}）</summary>
        <ul class="exec-evidence">${item.acceptance_criteria.map((ac) =>
          `<li>${esc(ac.text)}</li>`).join("")}</ul>
        ${artifact ? renderEvidence(artifact) : ""}
      </details>
      ${actions ? `<div class="exec-actions ${isPendingHuman ? "exec-human-verdict" : ""}">${actions}</div>` : ""}
    </article>`;
  }

  function renderRunTrace(artifact) {
    const checks = artifact.checks || [];
    const passed = checks.filter((c) => c.result === "PASS").length;
    const allOk = checks.length > 0 && passed === checks.length;
    const provider = artifact.worker_provider || (artifact.worker_mode === "mock" ? "mock" : "");
    const model = artifact.served_model || artifact.worker_model || artifact.producer || "未记录";
    const reqModel = artifact.requested_model && artifact.served_model && artifact.requested_model !== artifact.served_model
      ? ` (请求 ${artifact.requested_model})`
      : "";
    const runnerLabel = provider && provider !== "mock" ? `${provider} · ${model}${reqModel}` : `${model}`;
    const timeStr = artifact.created_at ? new Date(artifact.created_at).toLocaleTimeString() : "";
    return `
      <div class="exec-run-trace">
        <span class="exec-trace-pill">✦ 执行者：<code>${esc(runnerLabel)}</code></span>
        <span class="exec-trace-pill ${allOk ? "is-ok" : "is-warn"}">${allOk ? "✓" : "!"} 自动体检 ${passed}/${checks.length} 通过</span>
        ${timeStr ? `<span class="exec-trace-time">产出时间 ${esc(timeStr)}</span>` : ""}
      </div>
      ${artifact.summary ? `<p class="exec-trace-summary">${esc(artifact.summary)}</p>` : ""}`;
  }

  function renderVisualPreview(groupId, taskId, artifact) {
    const files = artifact.files || [];
    if (!files.length) return "";
    const cards = files
      .map((file) => {
        const kind = classifyFile(file);
        const url = artifactFileUrl(groupId, taskId, file.path, artifact.version);
        const shortName = file.path.split("/").pop() || file.path;
        const sizeLabel = formatBytes(file.bytes);
        const inspectBtn = `<button type="button" class="quiet-btn btn-xs" data-exec-action="preview" data-group="${esc(groupId)}" data-task="${esc(taskId)}" data-path="${esc(file.path)}" data-kind="${esc(kind)}" data-version="${esc(artifact.version)}">放大细看</button>`;

        if (kind === "image") {
          return `
            <div class="exec-preview-card kind-image">
              <div class="exec-preview-stage is-checker">
                <img src="${esc(url)}" alt="${esc(shortName)}" loading="lazy" />
              </div>
              <div class="exec-preview-foot">
                <div class="exec-preview-name" title="${esc(file.path)}">◈ ${esc(shortName)} <small>${esc(sizeLabel)}</small></div>
                ${inspectBtn}
              </div>
            </div>`;
        }
        if (kind === "audio") {
          return `
            <div class="exec-preview-card kind-audio">
              <div class="exec-preview-audio-box">
                <div class="exec-preview-name" title="${esc(file.path)}">♪ ${esc(shortName)} <small>${esc(sizeLabel)}</small></div>
                <audio controls preload="none" src="${esc(url)}"></audio>
              </div>
              <div class="exec-preview-foot">
                <a class="quiet-btn btn-xs" href="${esc(url)}" target="_blank" rel="noopener">新窗口打开 ↗</a>
              </div>
            </div>`;
        }
        if (kind === "html") {
          return `
            <div class="exec-preview-card kind-html">
              <div class="exec-preview-code-box">
                <div class="exec-preview-name" title="${esc(file.path)}">◇ ${esc(shortName)} <small>${esc(sizeLabel)}</small></div>
                <p class="exec-note" style="margin:4px 0 0;">可交互网页 / 画面原型，支持直接沙箱试看。</p>
              </div>
              <div class="exec-preview-foot">
                <button type="button" class="primary-btn btn-xs" data-exec-action="preview" data-group="${esc(groupId)}" data-task="${esc(taskId)}" data-path="${esc(file.path)}" data-kind="html" data-version="${esc(artifact.version)}">▸ 沙箱预览画面</button>
              </div>
            </div>`;
        }
        const snippet = String(file.preview || "").split(/\r?\n/).slice(0, 7).join("\n");
        return `
          <div class="exec-preview-card kind-code">
            <div class="exec-preview-name" title="${esc(file.path)}">⬡ ${esc(shortName)} <small>${esc(sizeLabel)}</small></div>
            <pre class="exec-preview-snippet">${esc(snippet || "（空文件）")}</pre>
            <div class="exec-preview-foot">
              ${inspectBtn}
              <a class="quiet-btn btn-xs" href="${esc(url)}" target="_blank" rel="noopener">原文件 ↗</a>
            </div>
          </div>`;
      })
      .join("");
    return `<div class="exec-preview-grid">${cards}</div>`;
  }

  let playwindowBtn = null;
  let playwindowBtnCache = { pid: "", checkedAt: 0, count: 0 };

  async function syncPlaywindowButton(projectId) {
    if (!playwindowBtn) return;
    const pid = String(projectId || "").trim();
    if (!pid || typeof fetch !== "function") {
      playwindowBtn.style.display = "none";
      return;
    }
    const now = Date.now();
    if (playwindowBtnCache.pid === pid && now - playwindowBtnCache.checkedAt < 8000) {
      playwindowBtn.style.display = playwindowBtnCache.count > 0 ? "" : "none";
      return;
    }
    try {
      const prefix = API_BASE || "/execution";
      const response = await fetch(`${prefix}/api/playwindow/packages?project_id=${encodeURIComponent(pid)}`);
      if (!response.ok) {
        playwindowBtnCache = { pid, checkedAt: now, count: 0 };
        playwindowBtn.style.display = "none";
        return;
      }
      const data = await response.json().catch(() => ({}));
      const rawPackages = Array.isArray(data?.packages) ? data.packages : [];
      const packages = rawPackages.filter((p) => p && p.project_id === pid);
      playwindowBtnCache = { pid, checkedAt: now, count: packages.length };
      playwindowBtn.style.display = packages.length > 0 ? "" : "none";
    } catch (_) {
      playwindowBtn.style.display = "none";
    }
  }

  if (status && globalThis.location?.pathname.startsWith("/execution/")) {
    const play = document.createElement("button");
    play.className = "quiet-btn";
    play.textContent = "试玩窗";
    play.style.display = "none";
    if (typeof status.before === "function") status.before(play);
    playwindowBtn = play;
    play.onclick = async () => {
      const pid = String(snapshot?.project_id || selection?.project || "").trim();
      const backdrop = document.getElementById("modal-backdrop");
      const body = document.getElementById("modal-body");
      const title = document.getElementById("modal-title");
      title.textContent = "试玩窗";
      const panel = document.createElement("div");
      panel.textContent = pid ? "正在查找当前项目游戏包…" : "当前尚未选择项目，无法加载整包试玩窗。";
      body.replaceChildren(panel);
      backdrop.classList.remove("hidden");
      if (!pid) return;
      const card = body.closest(".modal-card");
      const previous = card.style.width;
      card.style.width = "min(110vh, 94vw)";
      const observer = new MutationObserver(() => {
        if (!backdrop.classList.contains("hidden") && panel.isConnected) return;
        observer.disconnect();
        panel.remove();
        card.style.width = previous;
      });
      observer.observe(backdrop, { attributes: true, attributeFilter: ["class"] });
      observer.observe(body, { childList: true });
      try {
        // API_BASE is "/execution" on the execution entry both direct and
        // behind the Studio proxy; IN_STUDIO is false for a top-level
        // proxied page, which made the fetch 404 there.
        const prefix = API_BASE || "/execution";
        const response = await fetch(`${prefix}/api/playwindow/packages?project_id=${encodeURIComponent(pid)}`);
        if (!response.ok) throw new Error("HTTP " + response.status);
        const data = await response.json();
        const rawPackages = Array.isArray(data?.packages) ? data.packages : [];
        const packages = rawPackages.filter((p) => p && p.project_id === pid);
        if (!panel.isConnected) return;
        playwindowBtnCache = { pid, checkedAt: Date.now(), count: packages.length };
        play.style.display = packages.length > 0 ? "" : "none";
        if (!packages.length) {
          panel.textContent = "当前项目暂无可试玩的 HTML 或 Godot Web 整包。";
          return;
        }
        panel.innerHTML = '<select aria-label="游戏版本" style="max-width:100%"></select><div class="exec-modal-iframe-wrap"></div>';
        const select = panel.querySelector("select");
        if (!select) return;
        for (const p of packages) select.add(new Option(p.title + " · " + p.version_label, p.id));
        select.onchange = () => {
          const p = packages[select.selectedIndex];
          if (!p) return;
          title.textContent = "试玩窗 · " + p.title;
          const frame = document.createElement("iframe");
          frame.title = p.title + " · " + p.version_label;
          // Godot uses same-origin workers and IndexedDB, and the Studio
          // proxy drops CORS headers opaque-origin module imports need.
          // Only install trusted local packages.
          frame.sandbox = "allow-scripts allow-same-origin";
          frame.allow = "fullscreen; gamepad";
          frame.src = prefix + p.entry_url;
          panel.lastElementChild?.replaceChildren(frame);
        };
        select.onchange();
      } catch (error) {
        panel.textContent = "加载试玩包失败：" + error.message;
      }
    };
  }

  async function openPreviewModal(groupId, taskId, relPath, kind, version) {
    const backdrop = document.getElementById("modal-backdrop");
    const titleEl = document.getElementById("modal-title");
    const bodyEl = document.getElementById("modal-body");
    if (!backdrop || !titleEl || !bodyEl) return;
    const url = artifactFileUrl(groupId, taskId, relPath, version);
    titleEl.textContent = `产出预览 · ${taskId} · ${relPath}`;
    backdrop.classList.remove("hidden");

    if (kind === "image") {
      bodyEl.innerHTML = `
        <div class="exec-modal-stage is-checker">
          <img src="${esc(url)}" alt="${esc(relPath)}" />
        </div>
        <div class="btn-row" style="margin-top:12px;">
          <a class="quiet-btn btn-xs" href="${esc(url)}" target="_blank" rel="noopener">新窗口打开原图 ↗</a>
        </div>`;
      return;
    }
    if (kind === "html") {
      bodyEl.innerHTML = `
        <div class="exec-modal-iframe-wrap">
          <iframe sandbox="allow-scripts" src="${esc(url)}" title="${esc(relPath)}"></iframe>
        </div>
        <div class="btn-row" style="margin-top:12px;">
          <a class="quiet-btn btn-xs" href="${esc(url)}" target="_blank" rel="noopener">新窗口打开 ↗</a>
        </div>`;
      return;
    }
    bodyEl.innerHTML = `<p class="exec-note">正在读取完整文件内容…</p>`;
    try {
      const resp = await fetch(url);
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const text = await resp.text();
      bodyEl.innerHTML = `
        <pre class="exec-modal-code">${esc(text)}</pre>
        <div class="btn-row" style="margin-top:12px;">
          <a class="quiet-btn btn-xs" href="${esc(url)}" target="_blank" rel="noopener">新窗口打开原文件 ↗</a>
        </div>`;
    } catch (err) {
      bodyEl.innerHTML = `<p class="exec-error">加载文件内容失败：${esc(err.message)}</p>`;
    }
  }

  function normalizeVerificationResult(result) {
    const raw = String(result ?? "").trim().toUpperCase();
    if (raw === "PASS" || raw === "PASSED" || raw === "OK") return "PASS";
    if (raw === "FAIL" || raw === "FAILED" || raw === "ERROR") return "FAIL";
    if (raw === "NOT_RUN" || raw === "UNRUN" || raw === "SKIPPED" || raw === "NONE") return "NOT_RUN";
    return raw || "UNKNOWN";
  }

  function verificationCheckReason(check) {
    if (!check || typeof check !== "object") return "";
    const ev = check.evidence && typeof check.evidence === "object" ? check.evidence : {};
    const raw = check.reason ?? check.reason_code ?? check.message ?? ev.reason ?? ev.reason_code;
    return typeof raw === "string" ? raw.trim() : raw ? String(raw).trim() : "";
  }

  function verificationCheckDetail(check) {
    if (!check || typeof check !== "object") return "";
    const ev = check.evidence && typeof check.evidence === "object" ? check.evidence : {};
    const raw = check.detail ?? check.summary ?? ev.note ?? "";
    return typeof raw === "string" ? raw.trim() : raw ? String(raw).trim() : "";
  }

  const VERIFICATION_REASON_ZH = {
    mock_mode_skipped_real_build_smoke: "Mock 仿真模式跳过真实构建冒烟",
    build_command_failed: "构建命令执行失败",
    smoke_command_failed: "冒烟测试命令失败",
    not_run: "未执行",
  };

  function verificationReasonLabel(reason) {
    const key = String(reason || "").trim();
    if (!key) return "";
    const mapped = VERIFICATION_REASON_ZH[key] || VERIFICATION_REASON_ZH[key.toLowerCase()];
    return mapped ? `${mapped}（${key}）` : key;
  }

  function renderVerificationCheckRow(check) {
    const row = check && typeof check === "object" ? check : { detail: String(check ?? "") };
    const result = normalizeVerificationResult(row.result ?? row.status);
    const detailText = verificationCheckDetail(row);
    const reasonRaw = verificationCheckReason(row);
    const reasonText = verificationReasonLabel(reasonRaw);
    const detailShown = detailText && detailText.toUpperCase() !== result ? detailText : "";
    const reasonShown = reasonText && reasonText !== detailShown ? `原因：${reasonText}` : "";
    const parsedFail = result === "FAIL" ? extractCheckFailureDetails(row) : null;
    const primaryDetail = parsedFail && parsedFail.scenarioSummaryZh
      ? parsedFail.scenarioSummaryZh
      : (parsedFail && parsedFail.isGenericDetail && parsedFail.reasons.length ? parsedFail.reasons[0] : detailShown);
    const body = [primaryDetail, reasonShown].filter(Boolean).join(" · ");
    const checkId = row.check_id || row.checkId || "";
    const runMode = String(row.run_mode || row.runMode || "").toUpperCase();
    const meta = [];
    if (checkId) meta.push(`<code>${esc(checkId)}</code>`);
    if (runMode) meta.push(`<span class="exec-verify-run" style="font-size:11px; opacity:0.8;">[${esc(runMode)}]</span>`);
    let label;
    let cls = "";
    let style = "";
    if (result === "PASS") {
      label = "✓ 通过";
    } else if (result === "FAIL") {
      label = "✕ 未通过";
      cls = "exec-fail";
      style = "color:#f0b3a6;";
    } else if (result === "NOT_RUN") {
      label = "○ 未运行";
      cls = "exec-unrun";
    } else {
      label = `? 未知状态（${esc(result)}）`;
      cls = "exec-unrun";
    }
    const scenarioLines = parsedFail && parsedFail.scenarioStats && parsedFail.scenarioStats.failedScenarios.length
      ? parsedFail.scenarioStats.failedScenarios.slice(0, 4).map(
          (sc) => `<div><code>${esc(sc.scenario_id)}</code>：${esc(sc.reason.slice(0, 180))}</div>`
        ).join("")
      : "";
    const failedChecks = Array.isArray(row.evidence?.failed_checks)
      ? row.evidence.failed_checks
          .filter((failure) => !scenarioLines || !String(failure || "").trim().startsWith("SYS 场景回放"))
          .map((failure) => `<div>${esc(failure)}</div>`)
          .join("")
      : "";
    const detailHtml = body
      ? esc(body)
      : result === "NOT_RUN"
        ? "未运行（未提供原因）"
        : "—";
    return `<li class="${cls}" data-result="${esc(result)}"${style ? ` style="${style}"` : ""}>${label}${
      meta.length ? ` ${meta.join(" ")}` : ""
    } · ${detailHtml}${scenarioLines}${failedChecks}</li>`;
  }

  function verificationModeHint(delivery, verification) {
    const declared = String(delivery?.verification_mode || delivery?.verificationMode || "").toLowerCase();
    const rows = Array.isArray(verification) ? verification : [];
    const runModes = rows.map((c) => String(c?.run_mode || c?.runMode || "").toUpperCase());
    const hasMock =
      declared === "mock" ||
      runModes.includes("MOCK") ||
      rows.some((c) => /mock_mode_skipped|mock/i.test(verificationCheckReason(c)));
    const hasReal = declared === "real" || runModes.includes("REAL");
    if (hasMock) {
      return { mode: "mock", text: "⚠ 验收模式含 Mock 仿真（非全量真实验收）" };
    }
    if (declared === "real" || hasReal) {
      return { mode: "real", text: "验收模式：真实验收" };
    }
    return { mode: "unknown", text: "验收模式：未知" };
  }

  function renderVerificationChecks(verification, delivery) {
    if (!Array.isArray(verification) || !verification.length) return "";
    const hint = verificationModeHint(delivery, verification);
    const hintColor = hint.mode === "mock" ? "#f0b3a6" : hint.mode === "real" ? "var(--ok,#6fbf95)" : "var(--text-muted)";
    return `<ul class="exec-evidence exec-verification-checks">
      <li class="exec-verification-mode" data-verification-mode="${esc(hint.mode)}" style="list-style:none; margin-left:-18px; font-weight:600; color:${hintColor};">${esc(hint.text)}</li>
      ${verification.map(renderVerificationCheckRow).join("")}
    </ul>`;
  }

  function renderEvidence(artifact) {
    const checks = artifact && Array.isArray(artifact.checks) ? artifact.checks : [];
    return `<ul class="exec-evidence">${checks.map(renderVerificationCheckRow).join("")}</ul>`;
  }

  /* 总工程进度区：读 snapshot.integration（IntegrationSnapshot 投影），
     操作走同一 command 通道，body 字段按冻结表（见 apply 的 TOTAL_ACTIONS 分支）。 */
  function renderTotalIntegration(overrideSnapshot = null) {
    const snap = overrideSnapshot && typeof overrideSnapshot === "object" ? overrideSnapshot : snapshot;
    const integ = snap?.integration;
    if (!integ) {
      return `<section id="exec-total-integration" class="game-card exec-section" aria-label="总工程进度">
        <div class="exec-section-head"><h2>总工程进度</h2></div>
        <p class="exec-note">总合流器状态尚未接入（执行层未提供 snapshot.integration 投影）。</p>
      </section>`;
    }
    const counts = integ.counts || {};
    const merged = Number(counts.merged || 0);
    const expectedTotal = Number(integ.expected_total || 0);
    const expectedMerged = Number(integ.expected_merged || 0);
    const inFlight = TOTAL_COUNT_KEYS.reduce(
      (sum, [key]) => sum + (key === "superseded" ? 0 : Number(counts[key] || 0)), 0);
    const pct = expectedTotal
      ? Math.min(100, Math.round((expectedMerged / expectedTotal) * 100))
      : inFlight ? Math.round((merged / inFlight) * 100) : 0;
    const qa = integ.qa_final;
    syncQaFinalDrafts(qa);
    const qaFinalRun = extractActiveQaFinalRun(snap?.active_autoruns);
    const localQaFinalInFlight = Boolean(
      _isBtnBusy("run_qa_final", "") ||
      (busyAction && busyAction.action === "run_qa_final")
    );
    const snapBusy = Boolean(
      snap?.busy ||
      (Array.isArray(snap?.active_autoruns) && snap.active_autoruns.length > 0)
    );
    const isQaFinalRunningNow = Boolean(snapBusy || localQaFinalInFlight || qaFinalRun);
    const liveQaStageLabel = String(
      (localQaFinalInFlight ? qaFinalStageLabel : "") ||
      qaFinalRun?.stageLabel ||
      ""
    ).trim();
    const isQaFinalIdle = Boolean(
      integ.state === "QA_FINAL_RUNNING" &&
      (!qa || qa.stale) &&
      !isQaFinalRunningNow
    );
    const isQaFinalFailedIdle = Boolean(
      integ.state === "QA_FINAL_RUNNING" &&
      !isQaFinalRunningNow &&
      qa &&
      qa.passed === false &&
      !qa.stale
    );
    const stateLabel = isQaFinalIdle
      ? "待运行终检"
      : isQaFinalFailedIdle
        ? "终检未通过（待打回返工）"
        : (TOTAL_STATE_LABELS[integ.state] || integ.state || "—");
    const chips = TOTAL_COUNT_KEYS
      .map(([key, status]) => `<span class="exec-inspect-chip ${key === "merged" ? "is-ok" : ["rejected", "suspended_req_defect", "dirty"].includes(key) && counts[key] ? "is-alert" : ""}">${TOTAL_PACKAGE_LABELS[status]} <strong>${Number(counts[key] || 0)}</strong></span>`)
      .join("");
    const completion = integ.completion
      ? `<div class="exec-total-summary-item">完成信号：${integ.completion.mode === "declared" ? "已宣布全部交完" : "总任务清单已齐"} · ${esc(integ.completion.by || "")} · ${esc(integ.completion.at || "")}</div>`
      : "";
    const qaVerdict = qa?.verdict || (qa?.passed ? "PASS" : "REJECT");
    const qaModeLabel = !qa
      ? ""
      : qa.verification_mode === "real"
        ? (qa.release_eligible ? "真实证据 · 可发布" : "真实证据 · 不可发布")
        : qa.verification_mode === "mock"
          ? "Mock 证据（不可发布）"
          : "模式未知（不可发布）";
    const qaVerdictLabel = qaVerdict === "NO_VERDICT"
      ? `⚠ 未裁定 (NO_VERDICT${qa.retryable ? " · 可重试" : ""})`
      : qa?.passed ? "✓ 通过" : "✕ 未通过";
    const realEntry = qa?.real_entry && typeof qa.real_entry === "object" ? qa.real_entry : null;
    const realEntryText = realEntry
      ? `<br>真实入口验收（real-entry）：${realEntry.passed ? "✓ 通过" : "✕ 未通过"}${realEntry.engine ? ` · ${esc(realEntry.engine)}` : ""}${realEntry.reason || realEntry.summary ? ` · ${esc(realEntry.reason || realEntry.summary)}` : ""}`
      : "";
    const formatQaErrorText = (errObj) => {
      if (!errObj) return "";
      if (typeof errObj === "string") return errObj.trim();
      if (typeof errObj === "object") {
        const code = errObj.error_code || errObj.reason || errObj.code || "";
        const msg = errObj.message || errObj.detail || errObj.error || "";
        const prefix = code ? `[${code}] ` : "";
        return `${prefix}${msg}`.trim();
      }
      return String(errObj).trim();
    };
    const qaReleaseGateErrText = qa?.release_gate_error ? formatQaErrorText(qa.release_gate_error) : "";
    const qaL2ErrText = qa?.l2_error ? formatQaErrorText(qa.l2_error) : "";
    const qaFindings = Array.isArray(qa?.l2_findings) ? qa.l2_findings.filter((f) => f && typeof f === "object") : [];
    const qaNotes = Array.isArray(qa?.l2_notes)
      ? qa.l2_notes.map((n) => String(n || "").trim()).filter(Boolean)
      : (typeof qa?.l2_notes === "string" && qa.l2_notes.trim() ? [qa.l2_notes.trim()] : []);
    const qaSuggestedGroups = deriveSuggestedRejectGroups(qa);
    const qaFindingsHtml = qaFindings.length
      ? `<div class="exec-qa-findings" data-qa-findings-count="${qaFindings.length}" style="margin-top:8px;padding:10px 12px;border-radius:8px;border:1px solid rgba(224,108,85,0.45);background:rgba(196,90,69,0.1);">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;margin-bottom:6px;">
            <strong style="font-size:12.5px;color:#ffb4a4;">独立总 QA 审出问题明细（${qaFindings.length} 条）</strong>
            ${qaSuggestedGroups.length ? `<span style="font-size:11.5px;color:var(--gold-bright,#e0b35c);">建议打回返工组：${qaSuggestedGroups.map((g) => `<code>${esc(g)}</code>`).join(" ")}</span>` : ""}
          </div>
          <ul class="exec-evidence" style="margin:0;display:flex;flex-direction:column;gap:6px;list-style:none;padding:0;">
            ${qaFindings
              .map((f, idx) => {
                const sev = String(f.severity || "MAJOR").toUpperCase();
                const owner = String(f.group_id || f.suspect_upstream_task_id || "").trim();
                const detailTxt = String(f.detail || f.evidence || f.message || "").trim();
                const fixTxt = String(f.suggested_fix || "").trim();
                return `<li style="padding:7px 9px;border-radius:6px;border:1px solid rgba(255,255,255,0.08);background:rgba(12,14,18,0.45);">
                  <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;font-size:11.5px;margin-bottom:3px;">
                    <span class="exec-inspect-chip is-alert" style="padding:0 6px;">#${idx + 1} ${esc(sev)}</span>
                    ${f.ac_id ? `<code>${esc(f.ac_id)}</code>` : ""}
                    ${f.category ? `<span class="exec-inspect-chip" style="padding:0 6px;">${esc(f.category)}</span>` : ""}
                    ${owner ? `<span class="exec-inspect-chip" style="padding:0 6px;">归属：<code>${esc(owner)}</code></span>` : ""}
                    ${f.path ? `<code>${esc(f.path)}</code>` : ""}
                  </div>
                  <div style="font-size:12.5px;line-height:1.45;color:var(--text,#f2efe8);">${esc(detailTxt || "存在待修质量缺陷")}</div>
                  ${fixTxt ? `<div style="margin-top:3px;font-size:11.5px;color:var(--text-muted,#a8a69e);"><strong>修复建议：</strong>${esc(fixTxt)}</div>` : ""}
                </li>`;
              })
              .join("")}
          </ul>
        </div>`
      : "";
    const qaHtml = qa
      ? `<div class="exec-total-summary-item ${qa.passed && !qa.stale ? "is-ok" : "is-fail"}">
          终检（QA-FINAL）：${esc(qaVerdictLabel)} · ${esc(qaModeLabel)}${qa.reviewer_model ? ` · 评审模型 <code>${esc(qa.reviewer_model)}</code>` : ""}${qa.l2_decision ? ` · 裁决 <code>${esc(qa.l2_decision)}</code>` : ""}${qa.head_commit_short ? ` · 绑定总工程 <code>${esc(qa.head_commit_short)}</code>` : ""}
          ${qa.stale ? `<br><strong>⚠ 此为上一返工代次的过期终检记录（stale）</strong>：报告返工代次 #${esc(qa.rework_generation ?? 0)} ≠ 当前 #${esc(qa.current_rework_generation ?? integ.rework_generation ?? 0)}（已进入返工，完成后请重跑终检）` : ""}
          ${qa.l2_summary ? `<br>总 QA 评审摘要：${esc(qa.l2_summary)}` : ""}
          ${qa.verdict_reason ? `<br>判定说明：${esc(qa.verdict_reason)}` : ""}
          ${qaL2ErrText ? `<br>QA 评审报错：${esc(plainError(qaL2ErrText))}` : ""}
          ${qaReleaseGateErrText ? `<br>发布前置阻断：${esc(plainError(qaReleaseGateErrText))}` : ""}
          ${Array.isArray(qa.upstream_mock_groups) && qa.upstream_mock_groups.length ? `<br>含上游 Mock 组：<code>${esc(qa.upstream_mock_groups.join("、"))}</code>` : ""}
          ${qa.blocking_reasons?.length ? `<br>阻断原因：${esc(qa.blocking_reasons.join("、"))}` : ""}
          ${qa.release_blockers?.length ? `<br>发布阻断：${esc(qa.release_blockers.join("、"))}` : ""}
          ${qaNotes.length ? `<br>补充说明：${esc(qaNotes.join("；"))}` : ""}
          ${realEntryText}
          ${qaFindingsHtml}
          ${renderVisualReportHtml(qa.visual_report, { projectId: snap.project_id || selection?.project || "" })}
        </div>`
      : "";
    const fin = integ.final_delivery;
    const finHtml = fin
      ? `<div class="exec-total-summary-item is-ok">最终交付：总工程 <code>${esc(fin.head_commit_short || (fin.head_commit || "").slice(0, 12) || "—")}</code> · 已合流包回执 ${(fin.package_receipts || []).length} 份${fin.release_tag ? ` · 发布标记 <code>${esc(fin.release_tag)}</code>` : ""}${fin.tree_archive_ref ? ` · 树归档 <code>${esc(String(fin.tree_archive_ref).slice(0, 24))}</code>` : ""}</div>`
      : "";
    const pkgRows = Array.isArray(integ.packages) ? integ.packages : [];
    const mergedPkgIds = new Set(
      pkgRows
        .filter((p) => p && String(p.status || "").toUpperCase() === "MERGED" && p.group_id)
        .map((p) => String(p.group_id))
    );
    const allExpectedAlreadyMerged = expectedTotal > 0 && (Number(counts.merged ?? expectedMerged ?? 0) >= expectedTotal);
    const rawCompBlockers = Array.isArray(integ.completion_blockers)
      ? integ.completion_blockers.map((b) => [String(b), []])
      : integ.completion_blockers && typeof integ.completion_blockers === "object"
        ? Object.entries(integ.completion_blockers)
        : [];
    const compBlockers = rawCompBlockers
      .map(([k, v]) => {
        const key = String(k || "").trim();
        const arr = Array.isArray(v) ? v.map((x) => String(x || "").trim()).filter(Boolean) : [];
        if (key === "MISSING_EXPECTED_GROUPS") {
          if (allExpectedAlreadyMerged) return null;
          const remaining = arr.filter((gid) => !mergedPkgIds.has(gid));
          if (arr.length > 0 && remaining.length === 0) return null;
          return [key, remaining];
        }
        return [key, arr];
      })
      .filter(Boolean);
    const rawMissingExp = Array.isArray(integ.missing_expected_groups) ? integ.missing_expected_groups : [];
    const missingExp = allExpectedAlreadyMerged
      ? []
      : rawMissingExp.map((g) => String(g || "").trim()).filter((g) => g && !mergedPkgIds.has(g));
    const blockersHtml = (compBlockers.length || missingExp.length)
      ? `<div class="exec-total-summary-item is-fail">
          <strong>完成/终检前置阻断：</strong>
          ${compBlockers.map(([k, arr]) => formatCompletionBlockerHtml(k, arr)).join(" · ")}
          ${missingExp.length ? `${compBlockers.length ? " · " : ""}未合流必需组：<code>${esc(missingExp.join("、"))}</code>` : ""}
        </div>`
      : "";
    const seamReceipts = Array.isArray(integ.seam_receipts) ? integ.seam_receipts : [];
    const seamHtml = seamReceipts.length
      ? `<div class="exec-sub-panel">
          <div style="font-size:12px;font-weight:600;color:var(--text-sub);">接缝验证回执（${seamReceipts.length} 项）</div>
          <div class="exec-seam-grid">${seamReceipts.map((sr) => {
            const st = String(sr.status || sr.verdict || "PENDING").toUpperCase();
            const isPass = st === "PASS" || st === "PASSED";
            const isFail = st === "FAIL" || st === "FAILED";
            const recs = Array.isArray(sr.check_records) ? sr.check_records : [];
            return `<div class="exec-seam-card ${isPass ? "is-pass" : isFail ? "is-fail" : ""}">
              <div class="exec-between"><strong><code>${esc(sr.checkpoint_id || "")}</code></strong><span>${esc(st)}</span></div>
              ${sr.head_tree_sha256 ? `<div class="exec-note" style="margin:2px 0;">tree <code>${esc(String(sr.head_tree_sha256).slice(0, 12))}</code></div>` : ""}
              ${recs.length ? `<ul class="exec-evidence" style="margin:4px 0 0;">${recs.map((r) => {
                const pending = Array.isArray(r.evidence?.pending) && r.evidence.pending.length ? `（待合流符号 ${r.evidence.pending.length}）` : "";
                return `<li><code>${esc(r.check_id || "")}</code> · ${esc(r.result || "")}${pending}${r.detail ? ` · ${esc(r.detail)}` : ""}</li>`;
              }).join("")}</ul>` : ""}
            </div>`;
          }).join("")}</div>
        </div>`
      : "";
    const codeRejectedPkgs = pkgRows.filter((p) => p && p.status === "REJECTED");
    const reqDefectPkgs = pkgRows.filter((p) => p && p.status === "SUSPENDED_REQ_DEFECT");
    const rejectedPkgs = [...codeRejectedPkgs, ...reqDefectPkgs];
    const reqDefectAlertHtml = reqDefectPkgs.length
      ? `<div style="margin:10px 0 12px;padding:14px 16px;border-radius:12px;border:1px solid rgba(224,108,85,0.85);background:rgba(196,90,69,0.18);color:#f8d9d2;" role="alert" data-pkg-status="SUSPENDED_REQ_DEFECT">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;">
            <div>
              <strong style="font-size:14px;color:#ffb4a4;">⚠ 需求缺陷挂起：${reqDefectPkgs.length} 个任务包存在需求冲突（不能自动返工）</strong>
              ${reqDefectPkgs.map((p) => {
                const defs = Array.isArray(p.requirement_defects) && p.requirement_defects.length
                  ? p.requirement_defects
                  : (Array.isArray(p.failure?.evidence?.requirement_defects) ? p.failure.evidence.requirement_defects : []);
                return `<div style="margin-top:6px;font-size:12.5px;line-height:1.45;">
                  <code>${esc(p.group_id)}</code> · <strong>SUSPENDED_REQ_DEFECT</strong>：${esc(String(p.failure?.detail || "检测到需求描述存在冲突，需发起需求变更回流 01 修改策划。").slice(0, 260))}
                  ${defs.length ? `<ul style="margin:4px 0 0 18px;padding:0;font-size:12px;color:#ffd3c9;">${defs.slice(0, 4).map((d) => `<li>${d.ac_id ? `<code>${esc(d.ac_id)}</code> ` : ""}${esc(String(d.evidence || d.requirement_quote || d.defect_type || "需求冲突").slice(0, 180))}${d.fix_hint ? ` · 建议：${esc(String(d.fix_hint).slice(0, 140))}` : ""}</li>`).join("")}</ul>` : ""}
                </div>`;
              }).join("")}
            </div>
            <div style="display:flex;gap:8px;flex-wrap:wrap;">
              ${reqDefectPkgs.slice(0, 2).map((p) =>
                `<button type="button" class="primary-btn btn-xs" data-exec-action="goto_l2_cr" data-task="${esc(p.group_id)}">✦ 前往需求变更（回流 01 改策划）→</button>`
                + `<button type="button" class="quiet-btn btn-xs" data-exec-action="select" data-task="${esc(p.group_id)}">查看明细</button>`
              ).join("")}
            </div>
          </div>
        </div>`
      : "";
    const urgentAlertHtml = reqDefectAlertHtml + (codeRejectedPkgs.length
      ? `<div style="margin:10px 0 12px;padding:14px 16px;border-radius:12px;border:1px solid rgba(196,90,69,0.85);background:rgba(196,90,69,0.16);color:#f8d9d2;" role="alert">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;">
            <div>
              <strong style="font-size:14px;color:#ffb4a4;">⚠ 执行已暂停：${codeRejectedPkgs.length} 个任务包被总合流退回</strong>
              ${codeRejectedPkgs.map((p) => `<div style="margin-top:6px;font-size:12.5px;line-height:1.45;">
                <code>${esc(p.group_id)}</code> · <strong>${esc(p.failure?.code || TOTAL_PACKAGE_LABELS[p.status] || p.status)}</strong>：${esc(String(p.failure?.detail || "构建或检查未通过，点击右侧按钮直接定位返工。").slice(0, 260))}
              </div>`).join("")}
            </div>
            <div style="display:flex;gap:8px;flex-wrap:wrap;">
              ${snap?.paused ? renderPausedActionHint() : codeRejectedPkgs.slice(0, 2).map((p) => {
                const isRwBusy = _isBtnBusy("autorun_rework", p.group_id);
                return `<button type="button" class="primary-btn btn-xs${isRwBusy ? " exec-btn-loading" : ""}" data-exec-action="autorun_rework" data-task="${esc(p.group_id)}" ${busy ? "disabled" : ""}>${isRwBusy ? `<span class="exec-btn-spinner" aria-hidden="true"></span>正在返工执行中…` : `↻ 让 AI 自动返工重修`}</button>`
                  + `<button type="button" class="quiet-btn btn-xs" data-exec-action="select" data-task="${esc(p.group_id)}">查看明细</button>`;
              }).join("")}
            </div>
          </div>
        </div>`
      : "");
    const pkgTableHtml = pkgRows.length
      ? `<details class="exec-sub-panel" data-details="total-pkgs" ${pkgRows.some((p) => p.status === "DIRTY" || p.status === "REJECTED" || p.status === "SUSPENDED_REQ_DEFECT") ? "open" : ""}>
          <summary>总合流各组包状态（${pkgRows.length} 组${pkgRows.some((p) => p.status === "DIRTY") ? " · 含 DIRTY 待复验" : ""}${rejectedPkgs.length ? ` · 含 ${rejectedPkgs.length} 组已退回/挂起` : ""}）</summary>
          <table class="exec-pkg-table"><thead><tr><th>执行组</th><th>状态</th><th>修订</th><th>操作</th></tr></thead><tbody>
            ${pkgRows.map((p) => `<tr>
              <td><code>${esc(p.group_id)}</code>${p.failure?.detail ? `<div class="exec-note" style="color:#f0b3a6;margin-top:2px;">${esc(String(p.failure.detail).slice(0, 140))}</div>` : ""}</td>
              <td>${esc(TOTAL_PACKAGE_LABELS[p.status] || p.status)}${p.promotion_pending ? "（待批快进）" : ""}</td>
              <td>r${esc(p.merge_revision ?? 0)}</td>
              <td>${p.status === "DIRTY" && snap.remote_role !== "orchestrator"
                ? `<button type="button" class="primary-btn btn-xs" data-exec-action="dirty_reverify" data-task="${esc(p.group_id)}">复验清脏</button>`
                : p.status === "SUSPENDED_REQ_DEFECT"
                ? `<button type="button" class="primary-btn btn-xs" data-exec-action="goto_l2_cr" data-task="${esc(p.group_id)}">需求变更</button>`
                : `<button type="button" class="${p.status === "REJECTED" ? "primary-btn" : "quiet-btn"} btn-xs" data-exec-action="select" data-task="${esc(p.group_id)}">${p.status === "REJECTED" ? "去返工" : "查看"}</button>`}</td>
            </tr>`).join("")}
          </tbody></table>
        </details>`
      : "";
    const reworkAuthState = collectReworkAuthBlockedGroups(snap);
    const isSyncReworkBusy = _isBtnBusy("sync_l2_rework", "");
    const reworkAuthAlertHtml = reworkAuthState.needsSync && snap.remote_role !== "orchestrator"
      ? `<div style="margin:10px 0 12px;padding:12px 15px;border-radius:12px;border:1px solid rgba(212,180,117,0.75);background:rgba(212,180,117,0.12);color:var(--text,#f2efe8);" role="alert" data-rework-auth-sync="1">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;">
            <div>
              <strong style="font-size:13.5px;color:var(--gold-bright,#e0b35c);">↻ 返工组等待编排层重新授权${reworkAuthState.blockedGroupIds.length ? `（${esc(reworkAuthState.blockedGroupIds.join("、"))}）` : ""}</strong>
              <div class="exec-note" style="margin-top:4px;color:var(--text-sub,#d8d4ca);">打回返工后需要同步编排层重派新授权，点击右侧按钮一键同步解卡后即可直接开始制作。</div>
            </div>
            <div style="display:flex;gap:8px;flex-wrap:wrap;">
              <button type="button" class="primary-btn btn-xs${isSyncReworkBusy ? " exec-btn-loading" : ""}" data-exec-action="sync_l2_rework" data-total-action="sync_l2_rework" ${busy ? "disabled" : ""}>${isSyncReworkBusy ? `<span class="exec-btn-spinner" aria-hidden="true"></span>正在同步编排层并重派授权…` : `↻ 同步编排层并重派返工授权`}</button>
            </div>
          </div>
        </div>`
      : "";
    const summariesHtml = `${reworkAuthAlertHtml}${urgentAlertHtml}${(completion || qaHtml || finHtml || blockersHtml || seamHtml || pkgTableHtml)
      ? `<div class="exec-total-summary-list">${completion}${qaHtml}${finHtml}${blockersHtml}</div>${seamHtml}${pkgTableHtml}`
      : ""}`;
    const field = (name) => `total:${name}`;
    const input = (name, label, placeholder, defaultVal = "") => {
      const val = drafts.has(field(name)) ? drafts.get(field(name)) : defaultVal;
      return `<label class="exec-feedback">${label}<input type="text" data-review-field="${field(name)}" value="${esc(val || "")}" placeholder="${esc(placeholder)}" maxlength="500"></label>`;
    };
    const textarea = (name, label, placeholder, defaultVal = "", { maxlength = 2000, rows = 3, fullWidth = false } = {}) => {
      const val = drafts.has(field(name)) ? drafts.get(field(name)) : defaultVal;
      const labelStyle = fullWidth ? ' style="flex:1 1 100%;"' : "";
      return `<label class="exec-feedback"${labelStyle}>${label}<textarea data-review-field="${field(name)}" placeholder="${esc(placeholder)}" maxlength="${maxlength}" rows="${rows}">${esc(val || "")}</textarea></label>`;
    };
    const dispatchedGroupIds = Object.keys(snap.groups || {});
    const dispatchedTaskIds = Object.values(snap.groups || {}).flatMap((g) => Object.keys(g.items || {}));
    const rejectScope = drafts.get(field("reject_scope")) || "group";
    const defaultRejectGroupsVal = qaSuggestedGroups.join(", ");
    const defaultRejectReasonVal = buildSuggestedRejectReason(qa);
    const renderRejectTotalPanel = ({ primary = false, heading = "" } = {}) => `<div class="exec-total-reject-panel" data-total-reject-panel="1" style="${primary ? "margin-bottom:10px;padding:12px 14px;border-radius:10px;border:1px solid rgba(224,108,85,0.55);background:rgba(196,90,69,0.1);" : ""}">
        ${heading ? `<div style="margin-bottom:8px;font-size:12.5px;color:#ffd3c9;"><strong>${esc(heading)}</strong><div class="exec-note" style="margin-top:3px;">点击打回后，涉事组将重新进入制作队列，修复合流后再重新终检。</div></div>` : ""}
        <div class="exec-total-form-row">
          ${input("rejected_by", "打回人", "human_director")}
          <label class="exec-feedback">打回范围（v3 必选其一）
            <select data-review-field="${field("reject_scope")}">
              <option value="group" ${rejectScope === "group" ? "selected" : ""}>按执行组打回（rejected_group_ids）</option>
              <option value="task" ${rejectScope === "task" ? "selected" : ""}>按任务打回（rejected_task_ids）</option>
            </select>
          </label>
          ${rejectScope === "task"
            ? input("rejected_task_ids", "打回任务 ID（逗号/空格分隔）", dispatchedTaskIds.slice(0, 4).join(", "))
            : input("rejected_group_ids", "打回执行组 ID（逗号/空格分隔）", (qaSuggestedGroups.length ? qaSuggestedGroups : dispatchedGroupIds.slice(0, 3)).join(", "), defaultRejectGroupsVal)}
          ${textarea("reject_reason", "打回原因（必填）", "概括终检审出问题及修改要求", defaultRejectReasonVal, { maxlength: 2000, rows: 3, fullWidth: true })}
          ${input("reject_evidence", "判责证据引用（可选）", "如接缝回执或检查 ID")}
          ${input("reject_audit_id", "审计编号（可空，自动生成）", "")}
          <div class="exec-total-btns">${btn("reject_total", "", !primary)}</div>
        </div>
      </div>`;
    const qaFinalBlockers = getRunQaFinalBlockers(integ);
    let ops = "";
    if (snap.remote_role === "orchestrator") {
      ops = `<p class="exec-note">总合流操作在执行层本地进行，编排端只读。</p>`;
    } else if (integ.state === "COLLECTING" || integ.state === "REWORK") {
      const qaBtnHtml = qaFinalBlockers.length
        ? `<button type="button" class="quiet-btn btn-xs" data-exec-action="run_qa_final" disabled title="${esc(`终检前置未满足：${qaFinalBlockers.join("；")}`)}">${esc(actionLabels.run_qa_final)}</button>`
        : btn("run_qa_final", "", true);
      const collectingAfterQaFail = Boolean(integ.state === "COLLECTING" && qa && qa.passed === false && !qa.stale);
      const staleQaReworkNoteHtml = Boolean(qa && qa.passed === false && qa.stale)
        ? `<div class="exec-note" data-qa-stale-rework-note="1" style="margin-bottom:8px;color:var(--text-muted);">此为上一返工代次的过期终检记录（已进入返工，完成后请重跑终检），无需重复打回。</div>`
        : "";
      const rejectFromCollectingHtml = collectingAfterQaFail
        ? renderRejectTotalPanel({
            primary: true,
            heading: `终检未通过：按终检意见将问题组打回返工${qaSuggestedGroups.length ? `（已预填 ${qaSuggestedGroups.join("、")}）` : ""}`,
          })
        : staleQaReworkNoteHtml;
      ops = `<div class="exec-total-ops">
        ${rejectFromCollectingHtml}
        <div class="exec-total-form-row">
          ${input("declared_by", "宣布人", "human_director")}
          <div class="exec-total-btns">${btn("declare_complete", "", collectingAfterQaFail)}${qaBtnHtml}</div>
        </div>
        ${qaFinalBlockers.length ? `<div class="exec-note" style="margin-top:4px;color:var(--text-muted);">运行终检前需先满足：${esc(qaFinalBlockers.join("；"))}</div>` : ""}
        <div class="exec-total-form-row">
          ${input("expected_groups", "总任务清单（组 ID，空格/逗号分隔）", (integ.expected_groups || []).join(" "))}
          <div class="exec-total-btns">${btn("set_expected_groups", "", true)}</div>
        </div>
      </div>`;
    } else if (integ.state === "QA_FINAL_RUNNING") {
      const runningNote = liveQaStageLabel
        ? `终检正在运行中：${esc(liveQaStageLabel)}（完成后进入总验收，请耐心等待）。`
        : "终检正在运行中（含历史合流包复验与总 QA 终审），完成后进入总验收，请耐心等待。";
      if (isQaFinalFailedIdle) {
        ops = `<div class="exec-total-ops">
          ${renderRejectTotalPanel({
            primary: true,
            heading: `终检未通过：按终检意见将问题组打回返工${qaSuggestedGroups.length ? `（已预填 ${qaSuggestedGroups.join("、")}）` : ""}`,
          })}
          <p class="exec-note">上一轮终检未通过（当前无在途终检任务），请将问题组打回返工；若已完成前置修正，也可重新运行终检。</p>
          <div class="exec-actions">${btn("run_qa_final", "", true)}</div>
        </div>`;
      } else {
        ops = isQaFinalIdle
          ? `<div class="exec-total-ops"><p class="exec-note">全部任务组已合流，终检尚未启动；请点击下方「运行终检」开始历史包复验与最终质量验收。</p><div class="exec-actions">${btn("run_qa_final", "", false)}</div></div>`
          : `<div class="exec-total-ops"><p class="exec-note" data-qa-stage-note="1">${runningNote}</p><div class="exec-actions">${btn("run_qa_final", "", true)}</div></div>`;
      }
    } else if (integ.state === "AWAITING_TOTAL_ACCEPTANCE") {
      // Mock 证据不可发布：只有真 API QA-FINAL（real + release_eligible + non-stale）
      // 才给总验收通过入口；real 但不可发布或 mock 时清晰区分提示。
      const releasable = Boolean(qa && qa.passed && !qa.stale && qa.verification_mode === "real" && qa.release_eligible);
      const nonReleaseMsg = qa?.verification_mode === "real"
        ? `当前终检虽为真实模式但不可发布${qa.stale ? "（报告已过期）" : ""}${qa.release_blockers?.length ? `（阻断：${qa.release_blockers.join("、")}）` : ""}，请修复阻断项后重跑终检。`
        : "当前终检为 Mock 证据或模式未知（不可发布）：请配置真实 total_qa 并以真 API 重跑终检（QA-FINAL），真实证据通过后才能总验收发布。";
      ops = `<div class="exec-total-ops">` + (releasable ? `<div class="exec-total-form-row">
          ${input("approved_by", "总验收批准人", "human_director")}
          ${input("accept_audit_id", "审计编号（可空，自动生成）", "")}
          <div class="exec-total-btns">${btn("accept_total")}</div>
        </div>` : `<div class="exec-total-summary-item is-fail">${esc(nonReleaseMsg)}<div class="exec-actions">${btn("run_qa_final", "", true)}</div></div>`) +
        renderRejectTotalPanel({ primary: false }) + `
      </div>`;
    } else if (integ.state === "RELEASED") {
      ops = `<div class="exec-total-ops"><div class="exec-total-summary-item is-ok">总验收已通过，完整游戏已发布。</div></div>`;
    }
    return `<section id="exec-total-integration" class="game-card exec-section" aria-label="总工程进度">
      <div class="exec-section-head">
        <div>
          <h2>总工程进度 · ${esc(stateLabel)}</h2>
          <p class="exec-note">小任务包经总合流器增量合入总工程${integ.head_commit_short ? ` · 当前总工程 <code>${esc(integ.head_commit_short)}</code>` : ""}${expectedTotal ? ` · 清单进度 ${expectedMerged} / ${expectedTotal} 组已合流` : ` · 已合流 ${merged} 包`}</p>
        </div>
        <span class="exec-badge-mono">${esc(integ.check_version || "total-merger/v1")}</span>
      </div>
      <div class="track"><div class="fill fill-ok" style="width:${pct}%"></div></div>
      <div class="exec-inspect-stats" style="margin-top:10px;">${chips}</div>
      ${summariesHtml}${ops}
    </section>`;
  }

  function getRunQaFinalBlockers(integ) {
    if (!integ || typeof integ !== "object") return [];
    const blockers = [];
    const pkgs = Array.isArray(integ.packages) ? integ.packages : [];
    const dirtyGids = pkgs.filter((p) => p && p.status === "DIRTY").map((p) => p.group_id);
    if (dirtyGids.length) blockers.push(`下游组标脏待复验（${dirtyGids.join("、")}）`);
    const badGids = pkgs.filter((p) => p && (p.status === "REJECTED" || p.status === "SUSPENDED_REQ_DEFECT")).map((p) => p.group_id);
    if (badGids.length) blockers.push(`存在退回/挂起任务包（${badGids.join("、")}）`);
    const expTotal = Number(integ.expected_total ?? (integ.expected_groups || []).length ?? 0);
    const expMerged = Number(integ.expected_merged ?? 0);
    if (!integ.completion && expTotal > 0 && expMerged < expTotal) {
      blockers.push(`总清单尚有 ${expTotal - expMerged} 组未合流（需先合流全部组或宣布交完）`);
    } else if (!integ.completion && expTotal === 0) {
      blockers.push("尚未宣布全部交完（declare_complete）");
    }
    const seamList = Array.isArray(integ.seam_receipts) ? integ.seam_receipts : [];
    const failedSeams = seamList.filter((r) => r && ["FAIL", "FAILED"].includes(String(r.status || "").toUpperCase())).map((r) => r.checkpoint_id);
    if (failedSeams.length) blockers.push(`接缝检查点未通过（${failedSeams.join("、")}）`);
    return blockers;
  }

  function _generateUuidV4() {
    if (globalThis.crypto && typeof globalThis.crypto.randomUUID === "function") {
      return globalThis.crypto.randomUUID();
    }
    const hex = (n) => Math.floor(Math.random() * n).toString(16);
    return "xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx".replace(/[xy]/g, (c) => {
      const r = Math.floor(Math.random() * 16);
      const v = c === "x" ? r : ((r & 0x3) | 0x8);
      return v.toString(16);
    });
  }

  const VALID_CCR_CHANGE_TYPES = new Set([
    "CLARIFY",
    "TIGHTEN",
    "EQUIVALENT_MEASUREMENT",
    "IN_ENVELOPE_TARGET",
    "RELAX_OUT_OF_ENVELOPE",
    "L1_CHANGE",
  ]);

  function _compiledCcrAcceptanceItems(snap, group, item) {
    const tid = item?.task_id;
    const basis = snap?.plan?.published_plan?.acceptance?.acceptance_basis
      || group?.acceptance_basis
      || null;
    const tasksMap = basis?.acceptance_contract?.tasks || {};
    const entry = tid && tasksMap && typeof tasksMap === "object" ? tasksMap[tid] : null;
    if (Array.isArray(entry) && entry.length) {
      return entry;
    }
    if (Array.isArray(entry?.acceptance_items) && entry.acceptance_items.length) {
      return entry.acceptance_items;
    }
    if (Array.isArray(item?.acceptance_criteria)) {
      return item.acceptance_criteria.map((ac, idx) => ({
        ac_id: ac.ac_id || `${tid || "TASK"}-AC${idx + 1}`,
        source_req_id: ac.source_req_id || item.req_id || tid || "",
        source_ac_id: ac.source_ac_id || ac.ac_id || `AC${idx + 1}`,
        observable_statement: ac.observable_statement || ac.text || "",
      }));
    }
    return [];
  }

  function buildCcrRequestPayload(snap, group, item, formFields = {}) {
    const tid = String(item?.task_id || "").trim();
    const art = item?.artifact || {};
    const versions = Array.isArray(item?.versions) ? item.versions : [];
    const latestVer = versions.length ? versions[versions.length - 1] : art;
    const rawType = String(formFields.change_type || "CLARIFY").trim().toUpperCase();
    const changeType = VALID_CCR_CHANGE_TYPES.has(rawType) ? rawType : "CLARIFY";

    const published = snap?.plan?.published_plan || {};
    const basis = published?.acceptance?.acceptance_basis || group?.acceptance_basis || {};
    const binding = group?.acceptance_binding || {};
    const acceptance_basis_sha256 = String(
      formFields.acceptance_basis_sha256
      || binding.acceptance_basis_sha256
      || published?.acceptance?.acceptance_basis_sha256
      || basis.acceptance_basis_sha256
      || ""
    ).trim();
    const acceptance_contract_sha256 = String(
      formFields.acceptance_contract_sha256
      || binding.acceptance_contract_sha256
      || basis.acceptance_contract_sha256
      || ""
    ).trim();

    const compiledItems = _compiledCcrAcceptanceItems(snap, group, item);
    const requestedAcId = String(formFields.ac_id || "").trim();
    const matchedAc = compiledItems.find((a) => a && a.ac_id === requestedAcId) || compiledItems[0] || {};
    const ac_id = String(matchedAc.ac_id || requestedAcId || `${tid}-AC1`).trim();
    const source_req_id = String(formFields.source_req_id || matchedAc.source_req_id || item?.req_id || tid).trim();
    const source_ac_id = String(formFields.source_ac_id || matchedAc.source_ac_id || ac_id).trim();
    const original_standard = String(
      formFields.original_standard || matchedAc.observable_statement || matchedAc.text || ""
    ).trim();

    const reproduction = String(formFields.reproduction || formFields.reason || "").trim();
    const proposed_standard = String(formFields.proposed_standard || "").trim();
    const replacement_verification = String(
      formFields.replacement_verification || `按修订后条款 ${ac_id} 重新执行自动化检查与人工核验`
    ).trim();
    const preserved_invariants = String(
      formFields.preserved_invariants || `保持 ${source_req_id} 核心玩法规则、状态闭环与所有既有 HARD 验收条款不变`
    ).trim();
    const risk_and_impact = String(
      formFields.risk_and_impact || `仅影响 ${tid}（${ac_id}），变更生效后须重新生产并走完整验证`
    ).trim();

    const rawAttempted = String(formFields.attempted_solutions || "").trim();
    const attempted_solutions = rawAttempted
      ? rawAttempted.split(/[;；\n]+/).map((x) => x.trim()).filter(Boolean).slice(0, 20)
      : [`已按原条款完成第 ${Number(latestVer?.version || art.version || 1)} 版产出与自动修复，仍触发失败检查`];

    const filesList = Array.isArray(latestVer?.files) ? latestVer.files : (Array.isArray(art.files) ? art.files : []);
    const validFile = filesList.find((f) => f && typeof f.path === "string" && f.path.trim() && /^[0-9a-f]{64}$/.test(String(f.sha256 || ""))) || null;
    const checksList = Array.isArray(latestVer?.checks) ? latestVer.checks : (Array.isArray(art.checks) ? art.checks : []);
    const failedCheckIds = checksList
      .filter((c) => c && c.result === "FAIL" && typeof c.check_id === "string" && c.check_id.trim())
      .map((c) => c.check_id.trim());
    const evidence = validFile
      ? failedCheckIds.slice(0, 20).map((cid) => ({
          check_id: cid,
          path: validFile.path,
          sha256: validFile.sha256,
        }))
      : [];

    const verNum = Math.max(1, Math.floor(Number(latestVer?.version || art.version || 1)));
    const attemptCount = Math.max(1, Math.min(versions.length || verNum, verNum));

    return {
      request_id: String(formFields.request_id || _generateUuidV4()),
      task_id: tid,
      acceptance_basis_sha256,
      acceptance_contract_sha256,
      ac_id,
      source_req_id,
      source_ac_id,
      original_standard,
      change_type: changeType,
      proposed_standard,
      replacement_verification,
      preserved_invariants,
      risk_and_impact,
      reproduction,
      attempt: verNum,
      attempt_count: attemptCount,
      attempted_solutions,
      evidence,
    };
  }

  function renderDelivery(group) {
    const { candidate, delivery } = group;
    const stages = ["DELIVERED", "TECH_ACCEPTED", "MILESTONE_ACTIVE"];
    const isReqDefect = Boolean(
      delivery?.total_package_status === "SUSPENDED_REQ_DEFECT"
      || group.last_total_rejection?.status === "SUSPENDED_REQ_DEFECT"
    );
    const rejected = delivery?.status === "TECH_REJECTED";
    const position = rejected ? 0 : stages.indexOf(delivery?.status);
    let action;
    if (group.abandoned) {
      action = `<p class="exec-note">已放弃说明：${esc(group.abandoned.reason)}</p>`;
    } else if (isReqDefect) {
      const defs = Array.isArray(delivery?.requirement_defects) ? delivery.requirement_defects : [];
      action = `<div class="exec-banner-alert" style="width:100%;margin:0;" data-pkg-status="SUSPENDED_REQ_DEFECT">
        <strong>⚠ 需求缺陷挂起（SUSPENDED_REQ_DEFECT）</strong>：该组因需求冲突挂起，不能重跑合流或盲目自动返工，请发起需求变更回流 01 改策划。
        ${defs.length ? `<ul class="exec-evidence" style="margin:6px 0;">${defs.slice(0, 4).map((d) => `<li>${d.ac_id ? `<code>${esc(d.ac_id)}</code> ` : ""}${esc(String(d.evidence || d.requirement_quote || d.defect_type || "需求冲突").slice(0, 200))}${d.fix_hint ? ` · 建议：${esc(String(d.fix_hint).slice(0, 140))}` : ""}</li>`).join("")}</ul>` : ""}
        <div class="exec-actions"><button type="button" class="primary-btn btn-xs" data-exec-action="goto_l2_cr" data-task="${esc(group.group_id)}">✦ 前往需求变更（回流 01 改策划）→</button></div>
      </div>`;
    } else if (group.pending_review) {
      action = renderReview(group, "resolve");
    } else if (!candidate) {
      action = snapshot.remote_role === "orchestrator" ? '<p class="exec-note">等待当前分组打包并提交总合流器。</p>'
        : group.blockers.length
        ? `<p class="exec-note">等待完成前置项：${esc(group.blockers.join("、"))}</p>`
        : btn("candidate");
    } else if (!delivery) {
      /* 提交总合流器：deliver 后自动连跑 receive（总合流验证+合入） */
      action = btn("deliver") + renderReview(group, "rejectpackage");
    } else if (position === 0) {
      /* 已提交总合流器但尚未合入（含机器类失败重试）：本地总合流按钮，不再跳第二层 */
      action = btn("receive");
    } else if (position === 1) {
      /* 总合流验证通过：仅人工批准扣留（promotion_pending）时出现 activate（含显式批准人与审计编号）；
         非 promotion_pending 才允许 legacy rejectmilestone（匹配 service.py:6346）。 */
      const actActorField = `${group.group_id}:activate:approved_by`;
      const actAuditField = `${group.group_id}:activate:audit_id`;
      action = delivery.promotion_pending
        ? `<div class="exec-sub-panel" style="width:100%">
            <p class="exec-note" style="margin:0 0 6px;">总合流验证通过，等待人工批准快进合入总工程（promotion_pending）。</p>
            <div class="exec-inline-ctrl">
              <input type="text" data-review-field="${esc(actActorField)}" value="${esc(drafts.get(actActorField) || "human_director")}" placeholder="批准人 actor" />
              <input type="text" data-review-field="${esc(actAuditField)}" value="${esc(drafts.get(actAuditField) || "")}" placeholder="审计编号（可空自动生成）" />
              ${btn("activate", "", false, true)}
            </div>
          </div>`
        : `<p class="exec-note">总合流验证通过，正在合入总工程…</p>` + renderReview(group, "rejectmilestone");
    } else {
      const dirty = isGroupDirty(group.group_id);
      action = dirty
        ? `<div class="exec-banner-warn" style="width:100%;margin:0;">
            <strong>下游包已标脏（DIRTY）</strong>：上游改版已合入总工程，请重新运行总合流复验以清脏。
            <div class="exec-actions">${btn("receive", "", false, true)}</div>
          </div>`
        : `<p class="exec-note">已合入总工程${delivery.milestone_id ? ` · ${esc(delivery.milestone_id)}` : ""}</p>`;
    }
    return `<article class="exec-package">
      <ol class="exec-stages">${stages.map((stage, i) =>
        `<li class="${i <= position ? "done" : ""}"><span>${labels[stage]}</span><small>${i <= position ? "完成" : "待完成"}</small></li>`).join("")}</ol>
      ${candidate ? `<div class="exec-candidate">
        <strong>待提交总合流器的产出包</strong>
        <ul class="exec-evidence">${Object.entries(candidate.items).map(([key, value]) =>
          `<li><code>${esc(key)}</code> <span>第 ${value.artifact_version} 版 · ${Object.keys(value.files).length} 个文件</span></li>`).join("")}</ul>
        ${candidate.merge_ai?.summary ? `<p class="exec-note">整合摘要：${esc(candidate.merge_ai.summary)}</p>` : ""}
      </div>` : ""}
      ${rejected ? `<p class="exec-error" role="alert"><strong>总合流退回</strong><br>${esc(delivery.failure?.detail || "总合流验证未通过，详见下方检查明细。")}</p>` : ""}
      ${delivery?.verification ? renderVerificationChecks(delivery.verification, delivery) : ""}
      <div class="exec-actions">${action}</div>
    </article>`;
  }

  function renderReview(group, action) {
    if (snapshot.remote_role === "orchestrator") return "";
    const field = (name) => `${group.group_id}:${action}:${name}`;
    const option = (name, value, label) => `<option value="${esc(value)}" ${drafts.get(field(name)) === value ? "selected" : ""}>${esc(label)}</option>`;
    const pending = group.pending_review;
    const baselineNeedsConfirm = action === "resolve" && Boolean(
      group.baseline_mismatch || (group.baseline && snapshot.baseline && JSON.stringify(group.baseline) !== JSON.stringify(snapshot.baseline))
    );
    return `<details class="exec-review" data-details="${action}" ${pending ? "open" : ""}>
      <summary>${pending ? "⚠ 等待人工确认（裁决打回并返工）" : actionLabels[action]}</summary>
      ${pending ? `<p class="exec-note">${esc(pending.reason)}</p>` : ""}
      <label>涉及范围<select name="target" data-review-field="${esc(field("target"))}">
        ${option("target", "", "待定位")}
        ${Object.keys(group.candidate?.items || {}).map((id) => option("target", `item:${id}`, id)).join("")}
        ${option("target", "merge_itself", "包内整合")}
        ${option("target", "total_merge", "跨组集成（total_merge）")}
      </select></label>
      <label>参考记录<select name="evidence" data-review-field="${esc(field("evidence"))}">
        ${option("evidence", "", "无")}
        ${Object.keys(group.evidence_catalog || {}).map((ref) => option("evidence", ref, ref)).join("")}
      </select></label>
      <label class="exec-feedback">修改说明（必填）<textarea name="reason" data-review-field="${esc(field("reason"))}" rows="2" maxlength="2000">${esc(drafts.get(field("reason")) || "")}</textarea></label>
      ${baselineNeedsConfirm ? `<label class="gov-check-row"><input type="checkbox" data-review-field="${esc(field("confirm_rebind"))}" ${drafts.get(field("confirm_rebind")) === "1" ? "checked" : ""} /> 同步确认重绑最新技术基线（confirm_rebind）</label>` : ""}
      ${btn(action, "", true, action === "resolve")}
    </details>`;
  }

  async function apply(action, taskId, chained = false) {
    if ((busy && !chained) || !selection || !snapshot) return;
    const current = selection;
    const isProjectOnly = ["dispatch", "replan", "sync", "dead_letters", "replay_dead_letter", ...TOTAL_ACTIONS].includes(action);
    const group = isProjectOnly ? null : activeGroup();
    const body = { spec_version: snapshot.spec_version };
    if (action === "replay_dead_letter") {
      body.file = taskId;
    }
    if (TOTAL_ACTIONS.includes(action)) {
      const draft = (name) => (drafts.get(`total:${name}`) || "").trim();
      const auditId = (name, prefix) => draft(name) || `${prefix}-${new Date().toISOString()}`;
      if (action === "declare_complete") {
        body.declared_by = draft("declared_by") || "human_director";
      } else if (action === "run_qa_final") {
        body.async = true;
      } else if (action === "accept_total") {
        body.approved_by = draft("approved_by") || "human_director";
        body.audit_id = auditId("accept_audit_id", "total-accept");
      } else if (action === "reject_total") {
        const qaObj = snapshot?.integration?.qa_final || null;
        syncQaFinalDrafts(qaObj);
        body.rejected_by = draft("rejected_by") || "human_director";
        body.reason = draft("reject_reason") || buildSuggestedRejectReason(qaObj);
        body.audit_id = auditId("reject_audit_id", "total-reject");
        const scopeMode = draft("reject_scope") || "group";
        if (scopeMode === "task") {
          const tids = draft("rejected_task_ids").split(/[\s,，、]+/).filter(Boolean);
          if (!tids.length) {
            error = "请填写要打回返工的任务编号（rejected_task_ids），或切换为按执行组打回。";
            render();
            board.querySelector('[data-review-field="total:rejected_task_ids"]')?.focus();
            return;
          }
          body.rejected_task_ids = tids;
        } else {
          const rawGroupStr = drafts.has("total:rejected_group_ids")
            ? draft("rejected_group_ids")
            : deriveSuggestedRejectGroups(qaObj).join(", ");
          const gids = rawGroupStr.split(/[\s,，、]+/).filter(Boolean);
          if (!gids.length) {
            error = "请填写要打回返工的执行组 ID（rejected_group_ids），或切换为按任务打回。";
            render();
            board.querySelector('[data-review-field="total:rejected_group_ids"]')?.focus();
            return;
          }
          body.rejected_group_ids = gids;
        }
        const evRef = draft("reject_evidence");
        if (evRef) body.evidence = evRef;
        if (!body.reason) {
          error = "请填写总验收打回原因。";
          render();
          board.querySelector('[data-review-field="total:reject_reason"]')?.focus();
          return;
        }
        if (!window.confirm("确认总验收打回？将进入判责返工，改版包需重新总合流。")) return;
      } else if (action === "set_expected_groups") {
        body.expected_groups = draft("expected_groups").split(/[\s,，、]+/).filter(Boolean);
      }
    }
    if (action === "dispatch") Object.assign(body, { ...(taskId ? { group_id: taskId } : {}), plan_revision: snapshot.plan.revision_seq });
    if (group) Object.assign(body, { group_id: group.group_id, authorization_id: group.manifest.authorization_id });
    const item = group?.items[taskId];
    if (action === "rebind_baseline" && group) {
      const reason = (drafts.get(`rebind:${group.group_id}:reason`) || "").trim();
      if (!reason) {
        error = "请填写重绑基线原因。";
        render();
        return;
      }
      Object.assign(body, {
        expected_revision: group.state_revision,
        confirm_rebind: true,
        old_baseline: group.baseline,
        new_baseline: snapshot.baseline,
        reason,
      });
    } else if (item && action === "reset_autorun_retries") {
      Object.assign(body, buildDispositionActionBody("reset_autorun_retries", taskId, item, group));
    } else if (item && action === "restore_version") {
      const built = buildRestoreVersionPayload(group, item);
      if (!built.ok) {
        error = built.error;
        render();
        return;
      }
      Object.assign(body, built.payload);
    } else if (item && action === "criteria_change_request") {
      const ccrReq = buildCcrRequestPayload(snapshot, group, item, {
        change_type: drafts.get(`ccr:${taskId}:type`) || "CLARIFY",
        ac_id: drafts.get(`ccr:${taskId}:ac_id`) || "",
        proposed_standard: drafts.get(`ccr:${taskId}:proposed_standard`) || "",
        reproduction: drafts.get(`ccr:${taskId}:reproduction`) || drafts.get(`ccr:${taskId}:reason`) || "",
        replacement_verification: drafts.get(`ccr:${taskId}:replacement_verification`) || "",
        preserved_invariants: drafts.get(`ccr:${taskId}:preserved_invariants`) || "",
        risk_and_impact: drafts.get(`ccr:${taskId}:risk_and_impact`) || "",
        attempted_solutions: drafts.get(`ccr:${taskId}:attempted_solutions`) || "",
      });
      if (!ccrReq.proposed_standard || !ccrReq.reproduction) {
        error = "提交 CCR 请填写「提议新标准（proposed_standard）」与「复现与原因说明（reproduction）」。";
        render();
        return;
      }
      if (!ccrReq.acceptance_basis_sha256 || !ccrReq.acceptance_contract_sha256) {
        error = "当前执行组缺少编译验收依据摘要（acceptance_basis_sha256 / acceptance_contract_sha256），无法提交 CCR。";
        render();
        return;
      }
      if (!ccrReq.evidence.length) {
        error = "当前失败检查缺少对应真实产物的 64 位 SHA-256 证据，无法提交 CCR。";
        render();
        return;
      }
      Object.assign(body, {
        expected_revision: group.state_revision,
        request: ccrReq,
      });
    } else if (item && ["retryround", "abandongroup"].includes(action)) {
      if (action === "abandongroup" && !window.confirm(`确认放弃 ${group.group_id}？必需下游将继续阻塞。`)) return;
      Object.assign(body, buildDispositionActionBody(action, taskId, item, group));
    } else if (item) {
      Object.assign(body, { task_id: taskId, expected_revision: item.state_revision });
      if (action === "submit") Object.assign(body, { generation: item.claim.generation, claim_token: item.claim.token });
      if (["approve", "reject", "revoke"].includes(action)) {
        Object.assign(body, {
          artifact_version: item.artifact.version,
          sha256: item.artifact.sha256,
          reason: drafts.get(taskId) || "",
        });
      }
      if (action === "reject" && !body.reason.trim()) {
        error = "请先填写修改意见。";
        render();
        board.querySelector("[data-feedback]")?.focus();
        return;
      }
    } else if (group) {
      body.expected_revision = group.state_revision;
      if (group.candidate) Object.assign(body, {
        candidate_id: group.candidate.candidate_id,
        package_sha256: group.candidate.package_sha256,
      });
      if (action === "activate" || action === "rejectmilestone") {
        Object.assign(body, {
          integration_commit: group.delivery.candidate_commit,
          integration_base: group.delivery.integration_base,
        });
      }
      if (action === "activate") {
        const approver = (drafts.get(`${group.group_id}:activate:approved_by`) || "human_director").trim() || "human_director";
        const auditId = (drafts.get(`${group.group_id}:activate:audit_id`) || "").trim()
          || `activate-${group.group_id}-${new Date().toISOString().replace(/[:.]/g, "-")}`;
        Object.assign(body, { approved_by: approver, actor: approver, audit_id: auditId });
      }
      if (["resolve", "rejectpackage", "rejectmilestone"].includes(action)) {
        const rf = (name) => (drafts.get(`${group.group_id}:${action}:${name}`) || "").trim();
        const target = rf("target");
        const evRef = rf("evidence");
        const reason = rf("reason");
        if (!reason) {
          error = "请先填写打回或裁决修改说明。";
          render();
          return;
        }
        if (target.startsWith("item:")) {
          body.scope = "item";
          body.target_task_id = target.slice(5);
        } else if (target) {
          body.scope = target;
        }
        if (evRef) body.evidence = evRef;
        body.reason = reason;
        if (action === "resolve") {
          if (!body.scope) {
            error = "人工裁决（resolve）必须明确选择涉及范围。";
            render();
            return;
          }
          body.review_id = group.pending_review?.review_id;
          if (drafts.get(`${group.group_id}:resolve:confirm_rebind`) === "1") {
            body.confirm_rebind = true;
            body.old_baseline = group.baseline;
            body.new_baseline = snapshot.baseline;
          }
        }
      }
    }
    const fingerprint = JSON.stringify([action, body]);
    if (lastCommand?.fingerprint !== fingerprint) {
      lastCommand = {
        fingerprint,
        id: globalThis.crypto?.randomUUID?.() || `${Date.now()}-${Math.random().toString(36).slice(2)}`,
      };
    }
    body.command_id = lastCommand.id;
    busy = true;
    _setBusyAction(action, taskId, `正在执行：${actionLabels[action] || action}…`);
    error = "";
    errorCode = "";
    render();
    try {
      const data = await apiPost(`${current.url}/${action}`, body);
      if (current !== selection) return;
      if (
        action === "run_qa_final" &&
        data &&
        typeof data === "object" &&
        data.job_id &&
        (data.accepted === true || data.status === "queued" || data.status === "running")
      ) {
        const pollUrl = normalizeQaFinalJobUrl(data.job_url, current.url, data.job_id);
        qaFinalStageLabel = String(data.stage_label || "终检任务已入队，正在准备环境…").trim();
        notice = `终检已转入后台异步运行（${String(data.job_id).slice(0, 8)}）：${qaFinalStageLabel}`;
        _setBusyAction("run_qa_final", "", `正在运行终检（QA-FINAL）：${qaFinalStageLabel}`);
        render();
        const startedAt = Date.now();
        let finalJob = null;
        while (Date.now() - startedAt < 30 * 60 * 1000) {
          await new Promise((resolve) => setTimeout(resolve, 1500));
          if (current !== selection) return;
          const job = await apiGet(pollUrl);
          if (current !== selection) return;
          const jStatus = String(job?.status || "").toLowerCase();
          const stLabel = String(job?.stage_label || job?.label || job?.stage || "").trim();
          if (stLabel) {
            qaFinalStageLabel = stLabel;
            _setBusyAction("run_qa_final", "", `正在运行终检（QA-FINAL）：${stLabel}`);
          }
          if (jStatus === "queued" || jStatus === "running") {
            const elapsedSec = Math.max(1, Math.round((Date.now() - startedAt) / 1000));
            notice = `终检运行中（${elapsedSec}s）${qaFinalStageLabel ? ` · ${qaFinalStageLabel}` : "…"}`;
            void refresh();
            render();
            continue;
          }
          finalJob = job;
          break;
        }
        qaFinalStageLabel = "";
        if (!finalJob) {
          _clearQaFinalProgressState({ clearNotice: true });
          error = "等待终检后台作业超时，请刷新页面查看终检结果。";
          await refresh(true);
        } else {
          const resPayload = finalJob.result && typeof finalJob.result === "object" ? finalJob.result : null;
          if (resPayload && typeof resPayload.last_event_seq === "number" && resPayload.last_event_seq >= (snapshot?.last_event_seq || 0)) {
            snapshot = resPayload;
            syncQaFinalDrafts(snapshot?.integration?.qa_final);
          } else {
            await refresh(true);
          }
          const outcome = resolveAsyncQaFinalOutcome(finalJob, snapshot);
          if (!outcome.ok) {
            _clearQaFinalProgressState({ clearNotice: true });
            error = outcome.error;
          } else {
            qaFinalStageLabel = "";
            notice = outcome.notice;
          }
        }
      } else if (action === "dead_letters" && Array.isArray(data.dead_letters)) {
        deadLettersList = data.dead_letters;
        notice = `死信箱检查完成：共 ${deadLettersList.length} 条记录`;
      } else if (action === "replay_dead_letter") {
        notice = `死信重放完成：收到 ${data.received || 0} 条，错误 ${(data.errors || []).length} 条`;
        await refresh(true);
      } else {
        if (data.last_event_seq >= snapshot.last_event_seq) {
          snapshot = data;
          syncQaFinalDrafts(snapshot?.integration?.qa_final);
        }
        if (action === "dispatch" && snapshot.groups[taskId]) selectedGroupId = taskId;
        drafts.delete(taskId);
        drafts.delete(`disposition:${taskId}`);
        if (action === "reject_total") {
          drafts.delete("total:rejected_group_ids");
          drafts.delete("total:rejected_task_ids");
          drafts.delete("total:reject_reason");
        }
        selectedOverrideModels.delete(taskId);
        notice = data.replayed ? "操作已记录" : `${actionLabels[action] || action} · 已保存`;
        if (action === "reject_total" && !data.replayed) {
          notice = "已打回返工，正在自动同步编排层重派返工授权…";
          render();
          const syncRes = await syncOrchestratorExecutionForRework(current.project, { afterRejectTotal: true });
          if (current !== selection) return;
          if (syncRes.ok) {
            await refresh(true);
            if (current !== selection) return;
            const stillBlocked = collectReworkAuthBlockedGroups(snapshot);
            if (syncRes.feedback_text) {
              notice = syncRes.feedback_text;
              if (typeof showToast === "function") showToast(notice, syncRes.feedback_level === "err" ? "warn" : syncRes.feedback_level);
            } else if (stillBlocked.needsSync) {
              notice = "已打回返工并完成一次同步，仍有待授权返工组，请点击上方「↻ 同步编排层并重派返工授权」重试。";
              if (typeof showToast === "function") showToast(notice, "warn");
            } else {
              notice = "已打回返工并已同步编排层授权，可直接继续制作。";
              if (typeof showToast === "function") showToast(notice, "ok");
            }
          } else if (syncRes.skipped) {
            notice = "已打回返工（独立执行层模式，请前往编排层同步以重派返工授权）。";
            if (typeof showToast === "function") showToast(notice, "info");
          } else {
            notice = `已打回返工，但自动同步编排层未完成（${syncRes.message || `HTTP ${syncRes.status || "网络异常"}`}），请点击「↻ 同步编排层并重派返工授权」重试。`;
            if (typeof showToast === "function") showToast(notice, "warn");
          }
        }
      }
      await refreshAux(current);
      emitL3Summary();
      connect();
      if (action === "deliver" && !data.replayed) {
        notice = "已提交总合流器，正在运行总合流验证…";
        render();
        await apply("receive", taskId, true);
      }
    } catch (err) {
      if (current !== selection) return;
      if (action === "run_qa_final" || _isQaFinalProgressNotice(notice)) {
        _clearQaFinalProgressState({ clearNotice: true });
      }
      if (err && err.status === 422 && err.data && typeof err.data === "object") {
        // run_qa_final / degraded 返回 422 且携带完整快照与失败明细
        const d = err.data;
        if (typeof d.last_event_seq === "number" && d.last_event_seq >= (snapshot?.last_event_seq || 0)) {
          snapshot = d;
          syncQaFinalDrafts(snapshot?.integration?.qa_final);
        }
        const qaAct = d.integration_action || {};
        const qaRep = qaAct.qa_final || d.integration?.qa_final || {};
        const reasons = Array.isArray(qaRep.blocking_reasons) && qaRep.blocking_reasons.length
          ? qaRep.blocking_reasons.join("、")
          : (qaAct.message || d.message || err.message);
        error = `${actionLabels[action] || action}未通过（HTTP 422）：${reasons}`;
        errorCode = err.errorCode || "";
        await refreshAux(current);
        emitL3Summary();
      } else {
        error = err.message;
        errorCode = err.errorCode || "";
        await refresh(true);
      }
    } finally {
      if (current === selection) {
        busy = false;
        _clearQaFinalProgressState({ clearNotice: Boolean(error || action === "run_qa_final" && _isQaFinalProgressNotice(notice)) });
        _clearBusyAction();
        render();
      }
    }
  }

  function openL3RosterModal() {
    const backdrop = document.getElementById("modal-backdrop");
    const titleEl = document.getElementById("modal-title");
    const bodyEl = document.getElementById("modal-body");
    if (!backdrop || !titleEl || !bodyEl || !selection || !aiRoster) return;
    const locked = Boolean(aiSettingsMeta?.roster_locked);
    titleEl.textContent = `第三层 AI 阵容详细配置 · ${selection.project}${locked ? "（运行锁定中）" : ""}`;
    const roleSpecs = [
      ...(aiRoster.producers || []).map((p, idx) => ({ path: `producer:${idx}`, label: `生产 · ${labels[p.discipline] || p.discipline} (${p.id})`, spec: p })),
      ...["system", "narrative", "art", "audio"].map((d) => ({ path: `reviewer:${d}`, label: `审校 · ${labels[d] || d}`, spec: (aiRoster.reviewers || {})[d] || {} })),
      { path: "dispatch", label: "任务派发调度 (dispatch)", spec: aiRoster.dispatch || {} },
      { path: "merge", label: "产物合流整合 (merge)", spec: aiRoster.merge || {} },
      { path: "total_qa", label: "总合流独立 QA (total_qa · 须与生产/合流异构)", spec: aiRoster.total_qa || {} },
    ];
    bodyEl.innerHTML = `
      ${locked ? `<div class="exec-banner-warn">当前有运行中的执行任务，Roster 锁定（roster_locked=true），请等待任务结束后再保存修改。</div>` : ""}
      <div class="form-row">
        <label>执行池模式（mode）</label>
        <select id="l3r-mode" ${locked ? "disabled" : ""}>
          <option value="live" ${aiRoster.pool_mode === "live" || aiRoster.mode === "api" ? "selected" : ""}>live（实机 API / CLI）</option>
          <option value="mock" ${aiRoster.mode === "mock" ? "selected" : ""}>mock（仿真调试）</option>
        </select>
      </div>
      <div style="display:flex;flex-direction:column;gap:8px;max-height:52vh;overflow:auto;padding-right:4px;">
        ${roleSpecs.map(({ path, label, spec }) => `
          <div class="gov-item" data-l3r-row="${esc(path)}">
            <div class="gov-subtitle">${esc(label)}</div>
            <div class="gov-inline-form">
              <select data-l3r-f="adapter" ${locked ? "disabled" : ""} style="min-width:90px">
                <option value="api" ${spec.adapter === "api" ? "selected" : ""}>api</option>
                <option value="cli" ${spec.adapter === "cli" ? "selected" : ""}>cli</option>
                <option value="mock" ${spec.adapter === "mock" ? "selected" : ""}>mock</option>
              </select>
              <input data-l3r-f="provider" value="${esc(spec.provider || "")}" placeholder="provider" ${locked ? "disabled" : ""} style="min-width:95px" />
              <input data-l3r-f="model" value="${esc(spec.model || "")}" placeholder="model" ${locked ? "disabled" : ""} />
              <input data-l3r-f="api_base" value="${esc(spec.api_base || "")}" placeholder="api_base" ${locked ? "disabled" : ""} />
              <input data-l3r-f="api_key_env" value="${esc(spec.api_key_env || "")}" placeholder="api_key_env" ${locked ? "disabled" : ""} style="min-width:110px" />
              ${path === "total_qa" ? `<input data-l3r-f="fallback_model" value="${esc(spec.fallback_model || "")}" placeholder="fallback_model" ${locked ? "disabled" : ""} />` : ""}
              <button type="button" class="quiet-btn btn-xs" data-l3r-test="${esc(path)}">测通</button>
            </div>
          </div>`).join("")}
      </div>
      <div id="l3r-msg" class="gov-note" style="margin-top:8px;"></div>
      <div class="btn-row" style="margin-top:10px;">
        <button type="button" class="primary-btn" id="l3r-save" ${locked ? "disabled" : ""}>保存执行层 AI 阵容</button>
      </div>`;
    backdrop.classList.remove("hidden");

    const buildRosterFromForm = () => {
      const next = JSON.parse(JSON.stringify(aiRoster));
      const modeVal = document.getElementById("l3r-mode")?.value || "live";
      next.mode = modeVal === "mock" ? "mock" : "live";
      delete next.pool_mode;
      delete next.effective_mode;
      bodyEl.querySelectorAll("[data-l3r-row]").forEach((row) => {
        const p = row.getAttribute("data-l3r-row");
        const patch = {};
        row.querySelectorAll("[data-l3r-f]").forEach((inp) => {
          patch[inp.getAttribute("data-l3r-f")] = inp.value.trim();
        });
        if (p.startsWith("producer:")) {
          const idx = Number(p.split(":")[1]);
          if (next.producers && next.producers[idx]) Object.assign(next.producers[idx], patch);
        } else if (p.startsWith("reviewer:")) {
          const disc = p.split(":")[1];
          if (next.reviewers && next.reviewers[disc]) Object.assign(next.reviewers[disc], patch);
        } else {
          next[p] = { ...(next[p] || {}), ...patch };
        }
      });
      return next;
    };

    bodyEl.querySelectorAll("[data-l3r-test]").forEach((testBtn) => {
      testBtn.addEventListener("click", async () => {
        const msgEl = document.getElementById("l3r-msg");
        const row = testBtn.closest("[data-l3r-row]");
        if (!row) return;
        const rolePath = testBtn.getAttribute("data-l3r-test");
        const spec = {};
        row.querySelectorAll("[data-l3r-f]").forEach((inp) => {
          const k = inp.getAttribute("data-l3r-f");
          const v = inp.value.trim();
          if (!k) return;
          if (v === "" && (k === "api_key_env" || k === "fallback_model" || k === "api_base" || k === "model" || k === "provider")) return;
          spec[k] = v;
        });
        testBtn.disabled = true;
        try {
          const res = await apiPost(`${selection.url}/ai-settings/test`, spec);
          if (msgEl && msgEl.isConnected) {
            msgEl.textContent = res.ok ? `✓ ${rolePath} 连通正常` : `✕ ${rolePath} 连通失败：${res.error || res.message || JSON.stringify(res)}`;
          }
        } catch (err) {
          if (msgEl && msgEl.isConnected) msgEl.textContent = `✕ 测试失败：${err.message}`;
        } finally {
          if (testBtn.isConnected) testBtn.disabled = false;
        }
      });
    });

    const saveL3Btn = document.getElementById("l3r-save");
    if (saveL3Btn) {
      saveL3Btn.onclick = async () => {
        const msgEl = document.getElementById("l3r-msg");
        try {
          const updatedRoster = buildRosterFromForm();
          const res = await apiPost(`${selection.url}/ai-settings`, {
            revision: aiSettingsMeta?.revision ?? 0,
            roster: updatedRoster,
          });
          if (res?.roster) { aiRoster = res.roster; aiSettingsMeta = res; }
          backdrop.classList.add("hidden");
          notice = "已保存执行层 11 角色 AI 阵容";
          render();
        } catch (err) {
          if (msgEl && msgEl.isConnected) msgEl.textContent = `保存失败：${err.message}`;
        }
      };
    }
  }

  function openLoadHandoffModal() {
    const backdrop = document.getElementById("modal-backdrop");
    const titleEl = document.getElementById("modal-title");
    const bodyEl = document.getElementById("modal-body");
    if (!backdrop || !titleEl || !bodyEl) return;
    titleEl.textContent = "独立执行层 · 加载交接包";
    bodyEl.innerHTML = `
      <div class="form-row"><label>交接包目录（handoff_dir，相对项目根或绝对路径）</label><input id="l3-load-dir" placeholder="如 handoff/my-game/v1.0.0 或 fixtures/handoff/xiyou-nverguo/v1.0.0" /></div>
      <div class="form-row"><label>引擎插件 ID（可选）</label><input id="l3-load-engine" placeholder="如 html5-web / web-canvas-ts / godot4-2d" /></div>
      <div id="l3-load-msg" class="gov-note"></div>
      <div class="btn-row"><button type="button" class="primary-btn" id="l3-load-submit">加载项目</button></div>`;
    backdrop.classList.remove("hidden");
    const loadSubmitBtn = document.getElementById("l3-load-submit");
    if (loadSubmitBtn) {
      loadSubmitBtn.onclick = async () => {
        const hdir = (document.getElementById("l3-load-dir")?.value || "").trim();
        const eng = (document.getElementById("l3-load-engine")?.value || "").trim();
        const msgEl = document.getElementById("l3-load-msg");
        if (!hdir) { if (msgEl) msgEl.textContent = "请输入 handoff_dir。"; return; }
        try {
          const res = await apiPost("/api/projects/load", { handoff_dir: hdir, ...(eng ? { engine_plugin_id: eng } : {}) });
          backdrop.classList.add("hidden");
          if (typeof refreshProjectsList === "function") await refreshProjectsList();
          if (res?.project_id) {
            open(res.project_id, res.spec_version || null);
          }
        } catch (err) {
          if (msgEl && msgEl.isConnected) msgEl.textContent = `加载失败：${err.message}`;
        }
      };
    }
  }

  function saveDraft(event) {
    const t = event.target;
    if (t.dataset.feedback) drafts.set(t.dataset.feedback, t.value);
    if (t.dataset.overrideModel) {
      if (t.value) selectedOverrideModels.set(t.dataset.overrideModel, t.value);
      else selectedOverrideModels.delete(t.dataset.overrideModel);
    }
    if (t.dataset.reviewField) {
      if (t.type === "checkbox") {
        drafts.set(t.dataset.reviewField, t.checked ? "1" : "0");
      } else {
        drafts.set(t.dataset.reviewField, t.value);
      }
      if (t.dataset.reviewField === "total:reject_scope") render();
    }
    if (t.dataset.execOpt) {
      const k = t.dataset.execOpt;
      if (k === "max_workers") autorunMaxWorkers = Math.max(1, Math.min(8, Number(t.value) || 2));
      else if (k === "reset_retries") autorunResetRetries = Boolean(t.checked);
      else if (k === "chain_max_groups") chainMaxGroups = Math.max(1, Math.min(20, Number(t.value) || 4));
      else if (k === "chain_max_duration") chainMaxDurationSec = Math.max(60, Number(t.value) || 1800);
      else if (k === "chain_approve_pending") chainApprovePending = Boolean(t.checked);
    }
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
  board.addEventListener("click", handleBoardClick);
  function triggerBoardAction(action, taskId = "", groupId = "") {
    const fakeButton = {
      dataset: { execAction: action, task: String(taskId || ""), group: String(groupId || "") },
      closest(sel) {
        if (sel === "[data-review-group]") {
          return groupId ? { dataset: { reviewGroup: String(groupId) } } : null;
        }
        return null;
      },
    };
    handleBoardClick({
      target: {
        closest(sel) {
          return sel === "[data-exec-action]" ? fakeButton : null;
        },
      },
    });
  }
  function handleBoardClick(event) {
    const button = event.target.closest("[data-exec-action]");
    if (!button) return;
    const revGroupEl = button.closest("[data-review-group]");
    if (revGroupEl?.dataset?.reviewGroup) {
      selectedGroupId = revGroupEl.dataset.reviewGroup;
    }
    const action = button.dataset.execAction;
    if (action === "openexecution") {
      notifyStudio("studio:switch-layer", { layer: "execution", project_id: selection.project });
    } else if (action === "openmodels") {
      notifyStudio("studio:open-models", {});
    } else if (action === "editl3roster") {
      openL3RosterModal();
    } else if (action === "loadhandoff") {
      openLoadHandoffModal();
    } else if (action === "dirty_reverify") {
      selectedGroupId = button.dataset.task;
      void apply("receive", button.dataset.task);
    } else if (action === "sync_l2_rework") {
      if (busy || !selection) return;
      const currentSel = selection;
      busy = true;
      error = "";
      errorCode = "";
      notice = "正在同步编排层并重派返工授权…";
      _setBusyAction("sync_l2_rework", "", "正在同步编排层并重派返工授权…");
      render();
      void (async () => {
        try {
          const syncRes = await syncOrchestratorExecutionForRework(currentSel.project);
          if (selection !== currentSel) return;
          if (syncRes.ok) {
            await refresh(true);
            await refreshAux(currentSel);
            if (selection !== currentSel) return;
            const stillBlocked = collectReworkAuthBlockedGroups(snapshot);
            if (syncRes.dispatched_groups.length > 0) {
              notice = syncRes.feedback_text;
              if (typeof showToast === "function") showToast(notice, syncRes.feedback_level === "ok" ? "ok" : "warn");
            } else if (syncRes.blocked_entries && syncRes.blocked_entries.length > 0) {
              notice = syncRes.feedback_text;
              if (typeof showToast === "function") showToast(notice, "warn");
            } else if (syncRes.errors.length > 0) {
              error = syncRes.feedback_text || `编排层同步返回阻断：${syncRes.errors.join("；")}`;
              notice = "";
            } else if (stillBlocked.needsSync) {
              notice = syncRes.message
                ? `已完成编排层同步（${syncRes.message}），若仍未解卡请检查 02 制作排程待确认关口。`
                : "已完成编排层同步，当前仍有组等待返工授权，请检查 02 制作排程是否存在待处理关口。";
              if (typeof showToast === "function") showToast(notice, "warn");
            } else {
              notice = "已同步编排层，所有返工授权已就绪，可直接开始制作！";
              if (typeof showToast === "function") showToast(notice, "ok");
            }
          } else if (syncRes.skipped) {
            notice = syncRes.message || "独立执行层模式未连接编排层代理，请前往 02 制作排程点击同步。";
            if (typeof showToast === "function") showToast(notice, "info");
          } else {
            error = `同步编排层失败：${syncRes.message || `HTTP ${syncRes.status || "网络异常"}`}`;
            notice = "";
          }
          emitL3Summary();
        } catch (err) {
          if (selection === currentSel) {
            error = `同步编排层失败：${err?.message || err}`;
            notice = "";
          }
        } finally {
          if (selection === currentSel) {
            busy = false;
            _clearBusyAction();
            render();
          }
        }
      })();
    } else if (action === "g1" || action === "goto_l2") {
      if (IN_STUDIO) {
        notifyStudio("studio:switch-layer", { layer: "orchestrator", project_id: selection?.project || "" });
      } else {
        document.querySelector('[data-tab="dag"]')?.click();
        document.querySelector('[data-side="gates"]')?.click();
      }
    } else if (action === "goto_l2_cr") {
      const gid = button.dataset.task || selectedGroupId || "";
      const pid = snapshot?.project_id || selection?.project || "";
      const gObj = gid ? snapshot?.groups?.[gid] : null;
      const pkg = (snapshot?.integration?.packages || []).find((p) => p && p.group_id === gid) || null;
      const defs = (Array.isArray(pkg?.requirement_defects) && pkg.requirement_defects.length)
        ? pkg.requirement_defects
        : (Array.isArray(pkg?.failure?.evidence?.requirement_defects) && pkg.failure.evidence.requirement_defects.length)
          ? pkg.failure.evidence.requirement_defects
          : (Array.isArray(gObj?.delivery?.requirement_defects) ? gObj.delivery.requirement_defects : []);
      const probLines = defs.length
        ? defs.map((d) => `[${d.ac_id || d.defect_type || "REQ"}] ${d.evidence || d.requirement_quote || ""}${d.failing_symbol_or_path ? ` (${d.failing_symbol_or_path})` : ""}`).join("\n")
        : String(pkg?.failure?.detail || gObj?.delivery?.failure?.detail || `执行组 ${gid} 因需求缺陷挂起（SUSPENDED_REQ_DEFECT），需调整需求。`).slice(0, 800);
      const hintLines = defs.map((d) => d.fix_hint).filter(Boolean).join("；");
      const prefill = {
        trigger_source: "verification_escalation",
        use_v2: true,
        problem_statement: probLines,
        requested_delta: hintLines || `请针对 ${gid} 的需求冲突修改策划并生成新版本。`,
      };
      if (typeof window !== "undefined" && window.parent && window.parent !== window) {
        try {
          window.parent.postMessage(
            { type: "studio:open-cr-modal", project_id: pid, group_id: gid, prefill },
            window.location.origin
          );
        } catch (_) { /* ignore */ }
      } else if (typeof window !== "undefined" && typeof window.openCrModal === "function" && !(typeof EXECUTION_ENTRY !== "undefined" && EXECUTION_ENTRY)) {
        window.openCrModal(prefill);
      } else {
        notice = `组 ${gid} 因需求缺陷挂起（SUSPENDED_REQ_DEFECT），请通过 Studio 统一工作台或在 02 制作排程发起「提出修改（change_request/v2）」回流 01 策划修改需求。`;
        render();
      }
    } else if (action === "goto_l2_scenario") {
      const gid = button.dataset.group || "";
      const tid = button.dataset.task || "";
      const reqId = button.dataset.req || "";
      const pid = snapshot?.project_id || selection?.project || "";
      if (typeof window !== "undefined" && window.parent && window.parent !== window) {
        try {
          window.parent.postMessage(
            { type: "studio:switch-layer", layer: "orchestrator", project_id: pid, group_id: gid, task_id: tid, req_id: reqId },
            window.location.origin
          );
        } catch (_) {
          /* ignore */
        }
      } else if (!(typeof EXECUTION_ENTRY !== "undefined" && EXECUTION_ENTRY)) {
        document.querySelector('[data-tab="dag"]')?.click();
        document.querySelector('[data-side="gates"]')?.click();
      } else {
        notice = `独立执行层模式不托管编排层页面，请在编排层（02 制作排程）打开项目 ${pid} 核对任务 ${tid || reqId} 的冻结场景。`;
        render();
      }
    } else if (action === "fill_guidance") {
      const tid = button.dataset.task || "";
      const chip = button.dataset.chipText || "";
      if (!tid || !chip) return;
      const key = `disposition:${tid}`;
      const cur = String(drafts.get(key) || "").trim();
      const nextVal = cur && !cur.includes(chip) ? `${cur}；${chip}` : chip;
      drafts.set(key, nextVal);
      for (const root of [liveTopSlot, board].filter(Boolean)) {
        const ta = typeof root.querySelector === "function"
          ? root.querySelector(`textarea[data-review-field="disposition:${tid}"]`)
          : null;
        if (ta) {
          ta.value = nextVal;
          ta.focus?.();
        }
      }
    } else if (action === "copy_diagnostic") {
      const tid = button.dataset.task || "";
      const gid = button.dataset.group || selectedGroupId || "";
      const gObj = snapshot?.groups?.[gid];
      const it = gObj?.items?.[tid];
      if (!it) return;
      const parsed = failedChecksForItem(it).slice(0, 3).map((c) => extractCheckFailureDetails(c));
      const text = _buildDiagnosticSummaryText(snapshot, gObj, it, parsed);
      const onCopied = () => {
        notice = `已复制 ${tid} 的故障诊断摘要`;
        if (typeof showToast === "function") showToast(notice, "info");
        render();
      };
      if (typeof navigator !== "undefined" && navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
        void navigator.clipboard.writeText(text).then(onCopied).catch(() => {
          notice = "复制失败，请点击「导出诊断 JSON」获取完整排查信息";
          render();
        });
      } else {
        onCopied();
      }
    } else if (action === "export_diagnostic") {
      const tid = button.dataset.task || "";
      const gid = button.dataset.group || selectedGroupId || "";
      const pid = snapshot?.project_id || selection?.project || "";
      const gObj = snapshot?.groups?.[gid];
      const it = gObj?.items?.[tid];
      if (!pid || !tid) return;
      const triggerDownload = (payloadObj) => {
        if (typeof Blob === "undefined" || typeof URL === "undefined" || typeof document === "undefined") return;
        const blob = new Blob([JSON.stringify(payloadObj, null, 2)], { type: "application/json;charset=utf-8" });
        const href = URL.createObjectURL(blob);
        const a = document.createElement("a");
        a.href = href;
        a.download = `diagnostic-${pid}-${tid}.json`;
        document.body?.appendChild?.(a);
        a.click?.();
        a.remove?.();
        setTimeout(() => URL.revokeObjectURL?.(href), 1000);
      };
      const rawUrl = `/api/projects/${encodeURIComponent(pid)}/items/${encodeURIComponent(tid)}/diagnostic`;
      const url = _canReachExecutionItemApi()
        ? `${_executionApiPrefix()}${rawUrl}`
        : "";
      const fetchDiag = url
        ? fetch(url).then((resp) => (resp.ok ? resp.json() : Promise.reject(new Error(`HTTP ${resp.status}`))))
        : Promise.reject(new Error("standalone_no_exec_api"));
      void fetchDiag
        .then((data) => {
          triggerDownload(data);
          notice = `已导出 ${tid} 的脱敏诊断 JSON`;
          if (typeof showToast === "function") showToast(notice, "info");
          render();
        })
        .catch(() => {
          if (!it) return;
          const parsed = failedChecksForItem(it).map((c) => extractCheckFailureDetails(c));
          triggerDownload(_buildDiagnosticFallbackPayload(snapshot, gObj, it, parsed));
          notice = `已导出 ${tid} 的前端诊断 JSON`;
          if (typeof showToast === "function") showToast(notice, "info");
          render();
        });
    } else if (action === "goto_l1") {
      if (IN_STUDIO) {
        notifyStudio("studio:switch-layer", { layer: "deliberation", project_id: selection?.project || "" });
      }
    } else if (action === "refresh") {
      error = "";
      errorCode = "";
      _setBusyAction("refresh", "", "正在刷新执行层状态…");
      render();
      void refresh(true).finally(() => {
        if (busyAction?.action === "refresh") {
          _clearBusyAction();
          render();
        }
      });
    } else if (action === "resume_execution") {
      if (busy || !selection) return;
      const currentSel = selection;
      const pid = String(snapshot?.project_id || currentSel.project || "").trim();
      busy = true;
      error = "";
      errorCode = "";
      notice = "正在请求恢复执行…";
      _setBusyAction("resume_execution", "", "正在恢复执行…");
      render();
      void (async () => {
        try {
          const res = await resumeExecutionFromOrchestrator(pid);
          if (selection !== currentSel) return;
          if (!res.ok) {
            error = res.error || "恢复执行失败";
            notice = "";
            if (typeof showToast === "function") showToast(error, "err");
            return;
          }
          notice = "已恢复执行，正在刷新执行状态…";
          if (typeof showToast === "function") showToast("已恢复执行，可继续任务生产与交付。", "ok");
          await refresh(true);
          if (selection !== currentSel) return;
          await refreshAux(currentSel).catch(() => {});
          if (selection !== currentSel) return;
          emitL3Summary();
          error = "";
          notice = "已恢复执行，可继续任务生产与交付。";
        } catch (err) {
          if (selection === currentSel) {
            error = `恢复执行失败：${err?.message || err || "未知错误"}`;
            notice = "";
            if (typeof showToast === "function") showToast(error, "err");
          }
        } finally {
          if (selection === currentSel) {
            busy = false;
            _clearBusyAction();
            render();
          }
        }
      })();
    } else if (action === "preview") {
      void openPreviewModal(
        button.dataset.group,
        button.dataset.task,
        button.dataset.path,
        button.dataset.kind,
        button.dataset.version
      );
    } else if (action === "filtermode") {
      const mode = button.dataset.task;
      pendingOnly = mode === "pending";
      producedOnly = mode === "produced";
      render();
    } else if (action === "open_worktable") {
      const gid = button.dataset.group || selectedGroupId || "";
      if (gid && snapshot?.groups?.[gid]) selectedGroupId = gid;
      pendingOpenWorktable = true;
      render();
    } else if (action === "reset_retries_and_run") {
      if (busy || !selection || !snapshot) return;
      if (snapshot?.paused) {
        error = "";
        notice = "执行层已暂停，无法重置并继续运行；请先点击上方「▶ 恢复执行」，或使用「仅重置自动重试计数」。";
        if (typeof showToast === "function") showToast(notice, "warn");
        render();
        return;
      }
      const tid = button.dataset.task || "";
      const gid = button.dataset.group || selectedGroupId || "";
      void (async () => {
        await apply("reset_autorun_retries", tid);
        if (!selection || !snapshot || error) return;
        const targetGroup = gid || selectedGroupId || "";
        triggerBoardAction("autorunreview", targetGroup, targetGroup);
      })();
    } else if (action === "autorun" || action === "autorunreview" || action === "autorun_rework" || action === "autorun_chain" || action === "autorun_wave") {
      if (busy || !selection) return;
      if (snapshot?.paused) {
        error = "";
        notice = "执行层已暂停，请先点击上方暂停横幅中的「▶ 恢复执行」后再推进制作。";
        if (typeof showToast === "function") showToast(notice, "warn");
        render();
        return;
      }
      const currentSel = selection;
      const isChain = action === "autorun_chain";
      const isWave = action === "autorun_wave";
      const isReworkAction = action === "autorun_rework";
      const targetGroupId = button.dataset.task || selectedGroupId || undefined;
      const targetGroupObj = targetGroupId ? snapshot?.groups?.[targetGroupId] : null;
      const isTargetReqDefect = Boolean(
        (targetGroupObj?.delivery?.total_package_status === "SUSPENDED_REQ_DEFECT")
        || (targetGroupObj?.last_total_rejection?.status === "SUSPENDED_REQ_DEFECT")
        || (targetGroupId && Array.isArray(snapshot?.integration?.packages)
            && snapshot.integration.packages.some((p) => p && p.group_id === targetGroupId && p.status === "SUSPENDED_REQ_DEFECT"))
      );
      if (isReworkAction && isTargetReqDefect) {
        error = `组 ${targetGroupId || ""} 因需求缺陷挂起（SUSPENDED_REQ_DEFECT），不能盲目自动返工，请点击「前往需求变更」回流 01 策划修改需求。`;
        render();
        return;
      }
      const hasRejectedPkg = Boolean(
        targetGroupId && Array.isArray(snapshot?.integration?.packages)
        && snapshot.integration.packages.some((p) => p && p.group_id === targetGroupId && p.status === "REJECTED")
      );
      const shouldForceRework = isReworkAction || Boolean(
        !isTargetReqDefect && targetGroupObj && (targetGroupObj.pending_review || targetGroupObj.delivery?.status === "TECH_REJECTED" || hasRejectedPkg)
      );
      const approvePending = isWave ? false : (isChain ? chainApprovePending : (action === "autorun"));
      const targetName = targetGroupId ? _getGroupDisplayName(targetGroupId) : "";
      busy = true;
      error = "";
      errorCode = "";
      notice = isWave
        ? "正在启动多组并行推进波次（工程/代码自动校验，画面与音频停在人工审核）…"
        : isChain
        ? `正在执行 R-01 跨组链式自动推进（上限 ${chainMaxGroups} 组 / ${chainMaxDurationSec}s）…`
        : shouldForceRework
        ? `正在让 AI 自动返工重修${targetName ? `：${targetName}` : ""}…`
        : approvePending
        ? "正在自动执行当前产出组（通过全部校验并提交总合流器）…"
        : "正在驱动 AI 执行产出（工程/代码自动校验通过，画面与音频停在主观人工检验）…";
      _setBusyAction(
        action,
        isWave || isChain ? "" : (button.dataset.task || ""),
        isWave
          ? "正在并行推进波次…"
          : isChain
          ? "正在执行链式自动推进…"
          : shouldForceRework
          ? `正在让 AI 自动返工${targetName ? `：${targetName}` : "…"}`
          : `AI 正在执行${targetName ? `：${targetName}` : "当前任务组…"}`
      );
      render();
      const pollAutorunJob = async (ticket) => {
        if (!ticket || !ticket.job_id || (ticket.status !== "queued" && ticket.status !== "running")) {
          return ticket;
        }
        const jobId = ticket.job_id;
        notice = isWave
          ? `已提交并行推进波次（${jobId.slice(0, 8)}），多组正在后台同步推进…`
          : isChain
          ? `已提交 R-01 链式自动推进任务（${jobId.slice(0, 8)}），正在后台跨组执行…`
          : shouldForceRework
          ? `已提交自动返工任务（${jobId.slice(0, 8)}），AI 正在后台重修…`
          : approvePending
          ? `已提交自动执行任务（${jobId.slice(0, 8)}），正在后台推进生产与校验…`
          : `已提交执行产出任务（${jobId.slice(0, 8)}），正在后台运行中…`;
        render();
        const startedAt = Date.now();
        while (Date.now() - startedAt < 25 * 60 * 1000) {
          await new Promise((resolve) => setTimeout(resolve, 1200));
          if (selection !== currentSel) throw new Error("项目已切换，停止等待旧执行任务。");
          const job = await apiGet(`${currentSel.url}/jobs/${encodeURIComponent(jobId)}`);
          if (job.status === "queued" || job.status === "running") {
            await refresh();
            const curWork = _syncWorkingIndicators();
            if (status) {
              const liveText = curWork.backendWork?.active && curWork.backendWork?.label
                ? `${curWork.backendWork.label}${curWork.backendWork.detail ? `（${curWork.backendWork.detail}）` : ""}`
                : (busyAction?.label || "后台执行任务运行中…");
              status.textContent = liveText;
            }
            continue;
          }
          if (job.result && typeof job.result === "object") {
            if (job.status === "failed" && job.error_code && !job.result.stopped_reason && !(job.result.errors || []).length) {
              return { ...job.result, stopped_reason: job.error_code };
            }
            return job.result;
          }
          if (job.status === "failed") {
            throw new Error(plainError(`[${job.error_code || "ERR_AUTORUN_FAILED"}] 后台执行失败`));
          }
          return job;
        }
        throw new Error("等待后台执行任务超时，请刷新页面查看最新进度。");
      };
      const reqUrl = isWave
        ? `${currentSel.url}/autorun_wave`
        : isChain
        ? `${currentSel.url}/autorun_chain`
        : `${currentSel.url}/autorun`;
      const reqBody = isWave
        ? {
            max_parallel_groups: 4,
            approve_pending: false,
            max_workers_per_group: autorunMaxWorkers,
            reset_retries: autorunResetRetries,
          }
        : isChain
        ? {
            max_groups: chainMaxGroups,
            max_duration_sec: chainMaxDurationSec,
            approve_pending: approvePending,
            max_workers: autorunMaxWorkers,
            command_id: globalThis.crypto?.randomUUID?.() || `chain-${Date.now()}`,
          }
        : {
            group_id: targetGroupId,
            approve_pending: approvePending,
            max_workers: autorunMaxWorkers,
            reset_retries: shouldForceRework ? true : autorunResetRetries,
            ...(shouldForceRework ? { force_rework_pending: true } : {}),
          };
      void apiPost(reqUrl, reqBody)
        .then(pollAutorunJob)
        .then(async (res) => {
          if (res.snapshot) {
            snapshot = res.snapshot;
            syncQaFinalDrafts(snapshot?.integration?.qa_final);
          }
          else await refresh(true);
          if (res.group_id && snapshot?.groups?.[res.group_id]) selectedGroupId = res.group_id;
          await refreshAux(currentSel);
          const errs = Array.isArray(res.errors) ? res.errors : [];
          const errSummary = errs
            .map((e) => `${e.task_id ? `[${e.task_id}] ` : ""}${e.action || ""}: ${plainError(e.error_code ? `[${e.error_code}] ${e.message || ""}` : (e.message || e.error_code || "失败"))}`)
            .join("；");
          const stopMsg = String(res.stopped_reason || "").trim();
          const stepCount = (res.steps || []).length;

          if (isWave) {
            const waveSummary = summarizeAutorunWaveResult(res, errSummary);
            notice = waveSummary.notice;
            if (waveSummary.error) error = waveSummary.error;
            if (waveSummary.focusDisposition) {
              if (waveSummary.waitingDispositionGroups[0] && snapshot?.groups?.[waveSummary.waitingDispositionGroups[0]]) {
                selectedGroupId = waveSummary.waitingDispositionGroups[0];
              }
              setTimeout(() => {
                const dispCard = typeof document !== "undefined"
                  ? document.querySelector?.("[data-disposition-kind], .exec-disposition-panel")
                  : null;
                if (dispCard && typeof dispCard.scrollIntoView === "function") {
                  dispCard.scrollIntoView({ behavior: "smooth", block: "nearest" });
                }
              }, 30);
            }
          } else if (isChain) {
            const doneItems = Array.isArray(res.groups)
              ? res.groups.filter((g) => g && (g.outcome === "completed" || (!g.outcome && g.delivered === true)))
              : [];
            const completedCount = Array.isArray(res.groups)
              ? doneItems.length
              : (res.budget?.groups_driven ?? (Array.isArray(res.groups_completed) ? res.groups_completed.length : (res.groups_completed ?? 0)));
            const completedIds = Array.isArray(res.groups)
              ? doneItems.map((g) => g.group_id).filter(Boolean)
              : (Array.isArray(res.groups_completed) ? res.groups_completed : []);
            const chainStop = String(res.stop_detail || res.stopped_reason || "").trim();
            const chainCompleted = res.completed === true || res.stopped_reason === "completed";
            notice = `R-01 链式推进结束：完成 ${completedCount} 组${completedIds.length ? `（${completedIds.join("、")}）` : ""}${chainStop ? ` · ${chainCompleted ? "结果" : "停止原因"}：${chainStop}` : ""}`;
            if (errSummary || (!chainCompleted && chainStop && completedCount === 0 && stepCount === 0)) {
              error = [chainStop, errSummary].filter(Boolean).join(" | ");
            }
          } else if (res.delivered) {
            error = "";
            errorCode = "";
            if (typeof IN_STUDIO !== "undefined" && IN_STUDIO) {
              notice = `已完成 ${res.group_id} 自动产出并提交总合流器！正在同步至第二层…`;
              try {
                const syncResp = await fetch(`/orchestrator/api/projects/${encodeURIComponent(selection.project)}/execution/sync`, {
                  method: "POST",
                  headers: { "Content-Type": "application/json" },
                  body: "{}",
                });
                if (syncResp.ok) {
                  notice = `已完成 ${res.group_id} 自动产出、提交总合流器并已同步至第二层编排器！`;
                } else {
                  notice = `已完成 ${res.group_id} 自动产出并提交总合流器，但通知第二层同步返回 HTTP ${syncResp.status}，请到第二层手动点击同步。`;
                }
              } catch (_) {
                notice = `已完成 ${res.group_id} 自动产出并提交总合流器，请前往第二层点击同步！`;
              }
            } else {
              notice = `已完成 ${res.group_id} 自动产出并提交总合流器（独立执行层模式，请在编排层按需同步）。`;
            }
          } else if (errs.length > 0 || (stopMsg && stepCount === 0)) {
            notice = stepCount ? `已推进 ${stepCount} 步后中断，请查看下方具体原因。` : "";
            error = [stopMsg, errSummary].filter(Boolean).join(" | ") || "未能推进任务，请查看详情。";
          } else if (stopMsg) {
            notice = `已推进 ${stepCount} 步后停止：${stopMsg}`;
          } else if (!approvePending) {
            const curGrp = snapshot?.groups?.[res.group_id || selectedGroupId];
            const pendingList = Object.values(curGrp?.items || {}).filter((it) => it.state === "PENDING_GOD");
            if (pendingList.length) {
              notice = `已完成生产（共 ${stepCount} 步），当前有 ${pendingList.length} 项主观产出（美术/音频）停在「待你检验」，请在下方看图听音后批准或退回。`;
            } else if (stepCount === 0) {
              error = `本组当前无可推进步骤（可能存在未通过初审的子项，请展开下方子项查看详细体检/审校意见）。`;
              notice = "";
            } else {
              notice = `已完成本组生产与自动校验（共 ${stepCount} 步），无需人工审批项，可点击右侧「打包待交付 / 提交总合流器」或「⚡ 自动通过并提交总合流器」。`;
            }
          } else if (stepCount === 0) {
            error = `未能自动推进（共 0 步），请查看下方任务项的初审驳回原因或前置依赖。`;
            notice = "";
          } else {
            notice = `已推进 ${stepCount} 步执行操作`;
          }
          emitL3Summary();
        })
        .catch((err) => {
          notice = "";
          error = err.message;
          errorCode = err.errorCode || "";
        })
        .finally(() => {
          busy = false;
          _clearBusyAction();
          render();
        });
    } else if (action === "select") {
      selectedGroupId = button.dataset.task;
      render();
    } else {
      void apply(action, button.dataset.task);
    }
  }
  if (typeof window !== "undefined" && typeof window.addEventListener === "function") {
    window.addEventListener("pagehide", disconnect);
    window.addEventListener("beforeunload", disconnect);
    window.addEventListener("message", (ev) => {
      if (ev.origin !== window.location.origin) return;
      const msg = ev.data || {};
      if (msg.type === "studio:layer-active") {
        const nextActive = Boolean(msg.active);
        const becameActive = nextActive && !studioLayerActive;
        studioLayerActive = nextActive;
        if (!studioLayerActive) {
          disconnect();
        } else if (becameActive && visible && selection && !(typeof document !== "undefined" && document.hidden)) {
          connect();
          void refresh();
        }
      } else if (msg.type === "studio:shown") {
        studioLayerActive = true;
        if (visible && selection && !(typeof document !== "undefined" && document.hidden)) {
          connect();
          void refresh();
        }
      } else if (msg.type === "studio:refresh-execution") {
        if (visible && selection) {
          void refresh(true);
        }
      } else if (msg.type === "studio:focus-total") {
        studioLayerActive = true;
        const focusTotalSection = () => {
          const sec = typeof document !== "undefined" ? document.getElementById("exec-total-integration") : null;
          if (sec && typeof sec.scrollIntoView === "function") {
            sec.scrollIntoView({ behavior: "smooth", block: "center" });
          }
          const targetBtn =
            sec?.querySelector?.('[data-total-reject-panel="1"] [data-exec-action="reject_total"]') ||
            sec?.querySelector?.('[data-exec-action="run_qa_final"]');
          if (targetBtn && !targetBtn.disabled && typeof targetBtn.focus === "function") {
            targetBtn.focus();
          }
        };
        if (visible && selection && !snapshot) {
          void refresh(true).then(() => setTimeout(focusTotalSection, 60));
        } else {
          setTimeout(focusTotalSection, 40);
        }
      } else if (msg.type === "studio:focus-group") {
        const gid = _extractGroupIdFromMsg(msg);
        if (gid) {
          studioLayerActive = true;
          pendingFocusGroupId = gid;
          const applied = _applyRequestedFocusGroup(gid);
          if (!applied) pendingFocusGroupId = "";
          if (visible && selection && !snapshot) void refresh(true);
        }
      } else if (msg.type === "studio:switch-layer") {
        const gid = _extractGroupIdFromMsg(msg);
        if (gid) {
          studioLayerActive = true;
          pendingFocusGroupId = gid;
          const applied = _applyRequestedFocusGroup(gid);
          if (!applied) pendingFocusGroupId = "";
          if (visible && selection && !snapshot) void refresh(true);
        }
      }
    });
  }
  if (typeof document !== "undefined" && typeof document.addEventListener === "function") {
    document.addEventListener("visibilitychange", () => {
      if (document.hidden) {
        disconnect();
      } else if (visible && selection && studioLayerActive) {
        connect();
        void refresh();
      }
    });
  }
  function summarizeAutorunWaveResult(res, errSummary = "") {
    const r = res && typeof res === "object" ? res : {};
    const delivG = Array.isArray(r.delivered_groups) ? r.delivered_groups : [];
    const pendG = Array.isArray(r.pending_review_groups) ? r.pending_review_groups : [];
    const failG = Array.isArray(r.failed_groups) ? r.failed_groups : [];
    const wdItems = Array.isArray(r.waiting_disposition_items)
      ? r.waiting_disposition_items.filter((x) => x && typeof x === "object")
      : [];
    const wdGroupSet = new Set(
      (Array.isArray(r.waiting_disposition_groups) ? r.waiting_disposition_groups : []).filter(Boolean).map(String)
    );
    for (const it of wdItems) {
      if (it.group_id) wdGroupSet.add(String(it.group_id));
    }
    const wdGroups = Array.from(wdGroupSet);
    const stopMsg = String(r.stopped_reason || "").trim();
    const stepCount = Array.isArray(r.steps) ? r.steps.length : 0;

    const parts = [];
    if (delivG.length) parts.push(`已交付 ${delivG.length} 组`);
    if (pendG.length) parts.push(`${pendG.length} 组停在待你审核`);
    if (wdGroups.length) parts.push(`${wdGroups.length} 组等待人工裁决`);
    if (failG.length) parts.push(`${failG.length} 组需处理`);

    let noticeText = `并行波次结束：${parts.length ? parts.join(" · ") : "本轮无新推进"}`;
    let errorText = "";
    const focusDisposition = wdGroups.length > 0;

    if (wdGroups.length > 0 && !errSummary && stepCount === 0 && delivG.length === 0 && pendG.length === 0) {
      const grpTxt = wdGroups.slice(0, 3).join("、") + (wdGroups.length > 3 ? " 等" : "");
      const itemTxt = wdItems.length ? `（共 ${wdItems.length} 项任务）` : "";
      noticeText = `并行波次暂停：有 ${wdGroups.length} 组（${grpTxt}）${itemTxt}等待人工裁决，请在上方「待人工处置」区处理后再继续。`;
    } else if (errSummary || (stopMsg && stepCount === 0 && delivG.length === 0 && pendG.length === 0)) {
      errorText = [stopMsg, errSummary].filter(Boolean).join(" | ");
    }

    return {
      notice: noticeText,
      error: errorText,
      focusDisposition,
      waitingDispositionGroups: wdGroups,
      waitingDispositionItems: wdItems,
    };
  }

  if (typeof globalThis !== "undefined") {
    globalThis.__executionUiTruth__ = {
      normalizeVerificationResult,
      renderVerificationCheckRow,
      renderVerificationChecks,
      verificationModeHint,
      renderEvidence,
      renderTotalIntegration,
      TOTAL_STATE_LABELS,
      TOTAL_PACKAGE_LABELS,
      normalizeAutorunMaxRetries,
      isRetryExhaustedItem,
      extractCheckFailureDetails,
      buildDispositionActionBody,
      failedChecksForItem,
      hasScenarioOrL1ScenarioFailure,
      collectDispositionEntries,
      buildInlineDispositionHtml,
      buildCcrRequestPayload,
      getRunQaFinalBlockers,
      summarizeAutorunWaveResult,
      formatCompletionBlockerHtml,
      EXEC_BLOCKER_LABELS_ZH,
      VALID_CCR_CHANGE_TYPES,
      renderLastTotalRejectionHtml,
      _collectRejectionLogPaths,
      _evidenceLogFilename,
      evidenceLogUrl,
      renderCcrEntryHtml,
      renderRestoreVersionHtml,
      buildRestoreVersionOptions,
      buildRestoreVersionPayload,
      _isSyncableAuthBlocker,
      deriveSuggestedRejectGroups,
      buildSuggestedRejectReason,
      buildVisualEvidenceUrl,
      formatVisualBbox,
      renderVisualReportHtml,
      computeQaFinalSig,
      syncQaFinalDrafts,
      getTotalDraftStateForTest: () => ({
        lastQaFinalSig,
        rejected_group_ids: drafts.get("total:rejected_group_ids"),
        rejected_task_ids: drafts.get("total:rejected_task_ids"),
        reject_reason: drafts.get("total:reject_reason"),
        rejected_by: drafts.get("total:rejected_by"),
      }),
      setDraftForTest: (k, v) => drafts.set(k, v),
      clearDraftsForTest: () => {
        drafts.clear();
        lastQaFinalSig = "";
      },
      extractActiveQaFinalRun,
      normalizeQaFinalJobUrl,
      formatAsyncQaFinalError,
      resolveAsyncQaFinalOutcome,
      isQaFinalActivelyRunning,
      resolveExecutionStatusText,
      collectReworkAuthBlockedGroups,
      syncOrchestratorExecutionForRework,
      resumeExecutionFromOrchestrator,
      resolveExecutionPauseState,
      renderExecutionPauseBanner,
      renderPausedActionHint,
      formatReworkSyncFeedback,
      renderSnapshotHtmlForTest: (snap) => {
        const prev = snapshot;
        snapshot = snap;
        try {
          render();
          return board ? String(board.innerHTML || "") : "";
        } finally {
          snapshot = prev;
        }
      },
      detectBackendWorkForSnapshot: (snap) => {
        const prev = snapshot;
        snapshot = snap;
        try {
          return _detectBackendWork();
        } finally {
          snapshot = prev;
        }
      },
      renderWorkingBannerForTest: (snap, localAction = null) => {
        const prevSnap = snapshot;
        const prevAction = busyAction;
        const prevSince = backendBusySince;
        snapshot = snap;
        busyAction = localAction;
        backendBusySince = 0;
        try {
          return _renderWorkingBanner(_syncWorkingIndicators());
        } finally {
          snapshot = prevSnap;
          busyAction = prevAction;
          backendBusySince = prevSince;
        }
      },
      prepareRefreshTest: (projectId, initialSnap = null) => {
        visible = true;
        selection = selected(projectId, initialSnap?.spec_version || null);
        snapshot = initialSnap;
        refreshSeq = 0;
        appliedRefreshSeq = 0;
        appliedStateClock = Number(initialSnap?.state_clock || 0);
      },
      runRefreshForTest: (force = false) => refresh(force),
      getSnapshotForTest: () => snapshot,
      triggerBoardActionForTest: (snap, action, taskId = "", groupId = "") => {
        const prevSnap = snapshot;
        const prevSel = selection;
        const prevNotice = notice;
        const prevError = error;
        snapshot = snap;
        selection = {
          project: snap?.project_id || "proj-test",
          url: `/api/projects/${encodeURIComponent(snap?.project_id || "proj-test")}/execution`,
        };
        notice = "";
        error = "";
        try {
          triggerBoardAction(action, taskId, groupId);
          return { notice, error };
        } finally {
          snapshot = prevSnap;
          selection = prevSel;
          notice = prevNotice;
          error = prevError;
        }
      },
    };
  }
  return { open, close, sync, refresh: () => refresh(true) };
})();
