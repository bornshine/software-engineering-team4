(() => {
  const $ = (id) => document.getElementById(id);

  const STAGE_SHORT = {
    STEP0_BOUNDARY: "写灵感",
    STEP1_CARD_PICK: "选点子",
    STEP1_FUSION_CONFIRM: "选点子",
    STEP2_SKELETON_REVIEW: "评审方案",
    STEP2_HUMAN_CHOICE: "待拍板",
    STEP2_FROZEN: "展开设计",
    STEP3_FILLED: "质量体检",
    STEP4_AUDITED: "待定稿",
    STEP5_AWAITING_SIGNOFF: "待定稿",
    FROZEN: "已定稿",
  };

  const PROD_STATE_ZH = {
    LOADED: "待启动",
    AWAITING_TECH_CONFIRM: "待确认方案",
    RUNNING: "制作中",
    PAUSED: "已暂停",
    QA_FAILED: "终检失败",
    BLOCKED: "返工受阻",
    AWAITING_RELEASE: "待封版",
    RELEASED: "已发布",
    APPLYING_DELTA: "更新中",
  };

  const SYNC_LABEL = {
    ALIGNED: "制作同步中",
    READY_TO_PUSH: "可送入制作",
    UPGRADE_AVAILABLE: "有新版可同步",
    L1_IN_PROGRESS: "策划中",
    L2_ONLY: "制作中",
    L3_ONLY: "仅执行层",
  };

  const VENDOR_ZH = {
    stepfun: "阶跃",
    deepseek: "DeepSeek",
    minimax: "MiniMax",
    zhipu: "智谱",
    qwen: "通义",
    xiaomi: "小米",
    moonshot: "月之暗面",
    tencent: "混元",
    bytedance: "豆包",
    anthropic: "Anthropic",
    openai: "OpenAI",
    google: "Google",
    meta: "Meta",
    mistral: "Mistral",
    microsoft: "Microsoft",
    xai: "xAI",
    custom: "自定义",
  };

  const STUDIO_PROJECT_KEY = "rjgc_studio_active_project_v1";
  const STUDIO_LAYER_KEY = "rjgc_studio_active_layer_v1";

  function safeReadStorage(key) {
    try {
      return typeof window !== "undefined" && window.localStorage ? window.localStorage.getItem(key) || "" : "";
    } catch (_) {
      return "";
    }
  }

  function safeWriteStorage(key, val) {
    try {
      if (typeof window !== "undefined" && window.localStorage) {
        if (val) window.localStorage.setItem(key, String(val));
        else window.localStorage.removeItem(key);
      }
    } catch (_) {
      /* ignore storage errors */
    }
  }

  const state = {
    activeLayer: "deliberation",
    activeProjectId: "",
    activeOverlay: null, // null | "models" | "plugins"
    l1: null,
    l2: null,
    l3: null,
    studioStatus: null,
    linksOpen: false,
    deletingProjects: {},
    // 项目验收真实性摘要（从 L2 /evidence 与 /session 读取，接口缺省时优雅降级为“未知”）
    projectEvidence: {},
    evidenceInFlight: {},
    lastTruthView: null,
    blockerModalOpen: false,
    // 动态模型中心状态
    poolData: null,
    poolProjectId: "",
    poolModelLibrary: null,
    poolVisualCraftBusy: false,
    poolModels: [],
    poolStrategy: "free_diverse",
    poolSingleId: "",
    poolOverrides: {},
    poolEndpoints: [],
    poolLayerFilter: "all",
    poolAllowCli: true,
    poolExcludeExpensive: false,
    poolAllowNonMagpie: true,
    poolBusy: false,
    poolDirty: false,
    poolSearch: "",
    poolFilterTab: "enabled", // "enabled" | "all" | "cli" | "manual"
    poolLastNotice: [],
    // 引擎插件中心状态
    pluginData: null,
    pluginBusy: false,
    scaffoldOpen: false,
    // 跨层统一实时状态 + 全局停机/人工审核大弹窗
    liveStatus: null,
    liveStatusPid: "",
    continuousRunPid: "",
    attentionOpen: false,
    attentionDismissedKey: "",
    attentionRenderedSig: "",
    attentionBusy: false,
    attentionBusyAction: "",
    attentionBusyGroup: "",
    optimisticBusy: null, // { group_id, label, startedAt, jobId?, handoff? }
    _backendBusySince: 0,
    _slsElapsedTimer: null,
    _studioStatusReqSeq: 0,
    _studioStatusAppliedSeq: 0,
    _livePollReqSeq: 0,
    _livePollAppliedSeq: 0,
    _liveAppliedClock: 0,
    _liveAppliedEventSeq: -1,
    _busyHold: null, // { pid, lastBusyAt, missCount, label }
    attentionFeedbacks: {},
  };

  function esc(val) {
    return String(val ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  /* ==========================================================================
     界面真实性（UI Truth）：三层有效模式、RELEASED 验收警示、QA-FINAL 摘要
     ========================================================================== */
  const MODE_ZH = { live: "实时", mock: "仿真", mixed: "混合", unknown: "未知" };
  const VERIFICATION_TRUTH_ZH = { real: "真实验收", non_real: "非真实验收", unknown: "缺少终检报告" };
  const BLOCKING_REASON_ZH = {
    mock_mode_not_release_eligible: "仿真模式不可正式发布",
    mock_mode_skipped_real_build_smoke: "仿真模式跳过真实构建冒烟",
    l2_qa_not_passed: "独立终检未通过",
    real_entry_failed: "真实入口运行未通过",
    build_smoke_failed: "构建冒烟失败",
    build_command_failed: "构建命令执行失败",
    RELEASE_CONTRACT_REQUIRED: "缺少终检发布合同（需确认发布契约与批准场景）",
    SCENARIO_APPROVAL_REQUIRED: "尚有验收场景未获 G2 审批",
    SEAM_RECEIPTS_MISSING_OR_FAILED: "跨模块接缝核验未通过",
    DIRTY_PACKAGES: "存在待重新合流的脏任务包",
    MISSING_EXPECTED_GROUPS: "尚有必需执行组未合流",
    REJECTED_PACKAGES: "存在已退回的任务包",
    SUSPENDED_REQ_DEFECT: "存在需求缺陷挂起的任务包",
    UPSTREAM_MOCK_GROUPS: "上游存在仿真（Mock）产出的任务组",
    TOTAL_NOT_COMPLETE: "总工程尚未满足完成/终检条件",
    TOTAL_STATE_CONFLICT: "总工程前置条件未满足",
    TOTAL_MOCK_NOT_RELEASABLE: "Mock 证据不可直接发布",
    E8_BUILD_OVERWROTE_CANDIDATE: "构建脚本覆写了候选产物文件",
  };

  function formatBlockingReasonZh(raw) {
    const s = String(raw || "").trim();
    if (!s) return "";
    if (BLOCKING_REASON_ZH[s]) return BLOCKING_REASON_ZH[s];
    if (s.startsWith("build_smoke_not_real")) return "未执行真实构建冒烟";
    if (s.startsWith("seam_failed")) return `接缝核验失败（${s.split("=")[1] || "存在失败项"}）`;
    if (s.startsWith("real_entry")) return "真实入口验收未通过";
    return s;
  }

  function formatQaErrorValue(errVal) {
    if (!errVal) return "";
    if (typeof errVal === "string") return errVal.trim();
    if (typeof errVal === "object") {
      const code = String(errVal.error_code || errVal.reason || errVal.code || "").trim();
      const msg = String(errVal.message || errVal.detail || errVal.error || "").trim();
      return `${code ? `[${code}] ` : ""}${msg}`.trim();
    }
    return String(errVal).trim();
  }

  function describeReleaseBlocker(raw, source = "") {
    const code = String(raw || "").trim();
    if (!code) return null;
    const title = formatBlockingReasonZh(code);
    if (code === "mock_mode_not_release_eligible" || code === "TOTAL_MOCK_NOT_RELEASABLE" || code === "UPSTREAM_MOCK_GROUPS") {
      return {
        code,
        title,
        source: source || "真实验收模式",
        action: "请前往「模型中心」配置并启用真实 API 模型，然后在 03 执行产出重新运行终检（QA-FINAL）。",
      };
    }
    if (code === "mock_mode_skipped_real_build_smoke" || code.startsWith("build_smoke_not_real") || code === "build_smoke_failed" || code === "build_command_failed") {
      return {
        code,
        title,
        source: source || "构建冒烟",
        action: "请前往 03 执行产出查看构建冒烟详情，修复工程构建或启动异常后重新运行终检。",
      };
    }
    if (code === "l2_qa_not_passed" || code === "l2_error") {
      return {
        code,
        title,
        source: source || "独立终检（L2 QA）",
        action: "请前往 03 执行产出查看独立终检评审结论与报错，修复缺陷组后重跑终检。",
      };
    }
    if (code === "real_entry_failed" || code.startsWith("real_entry")) {
      return {
        code,
        title,
        source: source || "真实入口验收",
        action: "请前往 03 执行产出排查真实入口运行/试玩异常，修复后重新运行终检。",
      };
    }
    if (code === "SEAM_RECEIPTS_MISSING_OR_FAILED" || code.startsWith("seam_failed")) {
      return {
        code,
        title,
        source: source || "跨模块接缝核验",
        action: "请前往 03 执行产出查看失败的接缝检查点，修复跨模块契约问题并重新合流。",
      };
    }
    if (code === "RELEASE_CONTRACT_REQUIRED" || code === "SCENARIO_APPROVAL_REQUIRED") {
      return {
        code,
        title,
        source: source || "终检前置门禁",
        action: "请前往 02 制作排程确认验收场景已获 G2 审批且发布契约完整，再回 03 运行终检。",
      };
    }
    if (code === "DIRTY_PACKAGES") {
      return {
        code,
        title,
        source: source || "总合流器",
        action: "请前往 03 执行产出总工程进度区，对标脏（DIRTY）执行组点击「复验清脏」后再运行终检。",
      };
    }
    if (code === "MISSING_EXPECTED_GROUPS") {
      return {
        code,
        title,
        source: source || "总合流器",
        action: "请前往 03 执行产出推进剩余任务组完成合流，或核对总任务清单。",
      };
    }
    if (code === "SUSPENDED_REQ_DEFECT") {
      return {
        code,
        title,
        source: source || "需求缺陷挂起",
        action: "存在需求冲突，无法自动返工；请前往 02 制作排程发起需求变更回流 01 修改策划。",
      };
    }
    if (code === "REJECTED_PACKAGES") {
      return {
        code,
        title,
        source: source || "总合流器",
        action: "请前往 03 执行产出查看被退回的任务包并触发返工修复，合流通过后再运行终检。",
      };
    }
    if (code === "E8_BUILD_OVERWROTE_CANDIDATE") {
      return {
        code,
        title,
        source: source || "构建冒烟覆写保护",
        action: "构建脚本覆写了候选包提交的产物文件；请前往 03 查看被覆写路径并同步修复构建脚本或写域。",
      };
    }
    return {
      code,
      title,
      source: source || "发布门禁",
      action: "请前往 03 执行产出「总工程进度」区核对阻断详情，处理完毕后重新运行终检。",
    };
  }

  function extractCompletionBlockersList(l3Integration) {
    if (!l3Integration || typeof l3Integration !== "object") return [];
    const expectedTotal = Number(l3Integration.expected_total || 0);
    const countsMerged = Number(l3Integration.counts?.merged ?? l3Integration.expected_merged ?? 0);
    const allExpectedAlreadyMerged = expectedTotal > 0 && countsMerged >= expectedTotal;
    const raw = l3Integration.completion_blockers;
    const keys = Array.isArray(raw)
      ? raw.map((x) => String(x || "").trim()).filter(Boolean)
      : raw && typeof raw === "object"
        ? Object.keys(raw).map((k) => String(k || "").trim()).filter(Boolean)
        : [];
    return keys.filter((k) => !(k === "MISSING_EXPECTED_GROUPS" && allExpectedAlreadyMerged));
  }

  function formatBuildSmokeZh(result, runMode, reason) {
    const r = String(result || "").toUpperCase();
    const base =
      r === "PASS"
        ? "构建冒烟通过"
        : r === "FAIL"
          ? "构建冒烟失败"
          : r === "NOT_RUN"
            ? "构建冒烟未运行"
            : "";
    if (!base) return "";
    const modeSuffix = runMode === "MOCK" ? "（仿真）" : "";
    const reasonZh = reason ? formatBlockingReasonZh(reason) : "";
    return reasonZh ? `${base}${modeSuffix} · ${reasonZh}` : `${base}${modeSuffix}`;
  }

  function resolveProjectDisplayName(pid, link, session, execution, evidence) {
    const cleanPid = String(pid || "").trim();
    const foundLink = link || (state.studioStatus?.links || []).find((x) => x.project_id === cleanPid) || null;
    const raw = firstPresent(
      foundLink?.project_name,
      session?.project_name,
      execution?.project_name,
      evidence?.project_name,
      cleanPid
    );
    return String(raw || cleanPid || "");
  }

  function modeZh(mode) {
    return MODE_ZH[String(mode || "").toLowerCase()] || "未知";
  }

  function modeTone(mode) {
    const key = String(mode || "").toLowerCase();
    if (key === "live") {
      return { color: "var(--ok, #6fbf95)", border: "rgba(108,184,140,0.45)", bg: "rgba(108,184,140,0.12)" };
    }
    if (key === "mock") {
      return { color: "var(--gold-bright, #e0b35c)", border: "rgba(212,180,117,0.55)", bg: "rgba(212,180,117,0.14)" };
    }
    if (key === "mixed") {
      return { color: "#f0b3a6", border: "rgba(196,90,69,0.55)", bg: "rgba(196,90,69,0.14)" };
    }
    return { color: "var(--text-muted, #8a8f98)", border: "var(--border, rgba(255,255,255,0.14))", bg: "rgba(255,255,255,0.04)" };
  }

  function resolveLayerMode(status, name) {
    const s = status && typeof status === "object" ? status : {};
    const nested =
      (s.modes && typeof s.modes === "object" && s.modes) ||
      (s.layers && typeof s.layers === "object" && s.layers) ||
      {};
    const node = nested[name];
    const candidates = [
      s[`${name}_mock`],
      node && typeof node === "object" ? node.mock : node,
      node && typeof node === "object" ? node.force_mock : undefined,
      s[`${name}_mode`],
      s[`${name}_effective_mode`],
      node && typeof node === "object" ? node.mode : undefined,
    ];
    for (const candidate of candidates) {
      if (typeof candidate === "boolean") return { mock: candidate, mode: candidate ? "mock" : "live" };
      if (typeof candidate === "string") {
        const low = candidate.toLowerCase();
        if (low === "mock" || low === "simulation") return { mock: true, mode: "mock" };
        if (low === "live" || low === "real" || low === "api") return { mock: false, mode: "live" };
        if (low === "mixed") return { mock: null, mode: "mixed" };
      }
    }
    return { mock: null, mode: "unknown" };
  }

  function resolveEffectiveModes(status) {
    const s = status && typeof status === "object" ? status : {};
    const rawMode = String(s.mode || s.overall_mode || "").toLowerCase();
    const layers = {};
    for (const name of ["deliberation", "orchestrator", "execution"]) {
      const resolved = resolveLayerMode(s, name);
      layers[name] = { mock: resolved.mock, mode: resolved.mode, label: modeZh(resolved.mode) };
    }
    const knownModes = Object.values(layers)
      .map((l) => l.mode)
      .filter((m) => m !== "unknown");
    let overall = "unknown";
    if (knownModes.includes("mixed")) {
      overall = "mixed";
    } else if (knownModes.length === 3) {
      if (knownModes.every((m) => m === "mock")) overall = "mock";
      else if (knownModes.every((m) => m === "live")) overall = "live";
      else overall = "mixed";
    } else if (knownModes.includes("mock")) {
      overall = "mixed";
    } else if (["live", "mock", "mixed"].includes(rawMode)) {
      overall = rawMode;
    }
    return { overall, overallLabel: modeZh(overall), layers, rawMode };
  }

  function renderModeIndicatorHtml(status) {
    const modes = resolveEffectiveModes(status);
    const tone = modeTone(modes.overall);
    const layerHtml = [
      ["L1", "deliberation"],
      ["L2", "orchestrator"],
      ["L3", "execution"],
    ]
      .map(([short, name]) => {
        const layer = modes.layers[name];
        const t = modeTone(layer.mode);
        return `<span class="studio-mode-layer" data-layer="${name}" data-mode="${esc(layer.mode)}" style="color:${t.color}; margin-left:5px;">${short} ${esc(layer.label)}</span>`;
      })
      .join("");
    return `<span class="studio-mode-overall" data-mode="${esc(modes.overall)}" style="font-weight:600; color:${tone.color};">模式：${esc(modes.overallLabel)}</span>${layerHtml}`;
  }

  function modeIndicatorTitle(status) {
    const modes = resolveEffectiveModes(status);
    return `平台有效模式：${modes.overallLabel}（L1 策划 ${modes.layers.deliberation.label} · L2 编排 ${modes.layers.orchestrator.label} · L3 执行 ${modes.layers.execution.label}）`;
  }

  function ensureModeIndicator() {
    if (typeof document === "undefined") return null;
    const host = document.querySelector(".studio-left");
    if (!host) return null;
    let el = document.getElementById("studio-mode-pill");
    if (!el) {
      el = document.createElement("span");
      el.id = "studio-mode-pill";
      el.className = "studio-mode-pill";
      el.style.cssText =
        "display:inline-flex; align-items:center; gap:2px; font-size:11px; padding:2px 9px; border-radius:999px; border:1px solid var(--border); background:rgba(255,255,255,0.04); white-space:nowrap;";
      host.appendChild(el);
    }
    return el;
  }

  function updateModeIndicator(status) {
    const el = ensureModeIndicator();
    if (!el) return;
    const modes = resolveEffectiveModes(status);
    const tone = modeTone(modes.overall);
    el.dataset.mode = modes.overall;
    el.style.borderColor = tone.border;
    el.style.background = tone.bg;
    el.innerHTML = renderModeIndicatorHtml(status);
    el.title = modeIndicatorTitle(status);
  }

  function firstPresent(...values) {
    for (const v of values) {
      if (v !== undefined && v !== null && v !== "") return v;
    }
    return undefined;
  }

  function normalizeVerificationMode(...values) {
    for (const v of values) {
      if (typeof v === "string") {
        const low = v.toLowerCase();
        if (low === "real" || low === "live" || low === "api") return "real";
        if (low === "mock" || low === "simulation") return "mock";
      }
    }
    return "unknown";
  }

  function projectStateLabel(stateKey, truth) {
    const base = PROD_STATE_ZH[stateKey] || stateKey || "待启动";
    if (stateKey === "RELEASED") {
      if (truth === "non_real") return `${base}（未经真实验收）`;
      if (truth === "unknown") return `${base}（缺少终检报告）`;
    }
    return base;
  }

  function collectVerificationExtra(session, link) {
    const s = session && typeof session === "object" ? session : {};
    const l = link && typeof link === "object" ? link : {};
    const merged = {};
    const sources = [
      s.last_qa_summary,
      s.qa_final_summary,
      s.verification_summary,
      s.release_verification,
      s.last_verification,
      l.verification_summary,
      l.last_qa_summary,
      l.verification,
      l.qa_final_summary,
      l.last_verification,
    ];
    for (const src of sources) {
      if (src && typeof src === "object" && !Array.isArray(src)) Object.assign(merged, src);
    }
    return merged;
  }

  function buildProjectTruthView(pid, stateName, evidence, session, link, execution = null) {
    const ev = evidence && typeof evidence === "object" ? evidence : {};
    const sessRaw =
      session && typeof session === "object"
        ? session.session && typeof session.session === "object"
          ? session.session
          : session
        : {};
    const l = link && typeof link === "object" ? link : {};
    const execRaw = execution && typeof execution === "object" ? execution : {};
    const l3Integration =
      execRaw.integration && typeof execRaw.integration === "object"
        ? execRaw.integration
        : sessRaw.integration && typeof sessRaw.integration === "object"
          ? sessRaw.integration
          : null;
    const l3Qa = l3Integration && l3Integration.qa_final && typeof l3Integration.qa_final === "object" ? l3Integration.qa_final : null;
    let report = ev.qa_final_report && typeof ev.qa_final_report === "object" ? ev.qa_final_report : null;
    if (!report && (ev.verification_mode !== undefined || ev.build_smoke !== undefined || ev.l2_report !== undefined)) {
      report = ev;
    }
    if (!report && l3Qa) {
      report = l3Qa;
    }
    const extra = collectVerificationExtra(sessRaw, l);
    const r = report || {};
    const bs =
      r.build_smoke && typeof r.build_smoke === "object"
        ? r.build_smoke
        : l3Qa && l3Qa.build_smoke && typeof l3Qa.build_smoke === "object"
          ? l3Qa.build_smoke
          : extra.build_smoke && typeof extra.build_smoke === "object"
            ? extra.build_smoke
            : {};
    const l2 =
      r.l2_report && typeof r.l2_report === "object"
        ? r.l2_report
        : extra.l2_report && typeof extra.l2_report === "object"
          ? extra.l2_report
          : {};

    const modeRaw = firstPresent(
      r.verification_mode,
      l3Qa ? l3Qa.verification_mode : undefined,
      extra.verification_mode,
      sessRaw.verification_mode,
      l.verification_mode,
      l.l2_verification_mode,
      l.verification_real === true ? "real" : l.verification_real === false ? "mock" : undefined,
      l.verified_real === true ? "real" : l.verified_real === false ? "mock" : undefined
    );
    const verification_mode = normalizeVerificationMode(modeRaw);
    const build_smoke_result = String(firstPresent(r.build_smoke_result, bs.result, extra.build_smoke_result) || "").toUpperCase();
    const build_smoke_run_mode = String(
      firstPresent(bs.run_mode, r.build_smoke_run_mode, extra.build_smoke_run_mode) || ""
    ).toUpperCase();
    const build_smoke_reason = String(
      firstPresent(
        bs.evidence && typeof bs.evidence === "object" ? bs.evidence.reason : undefined,
        bs.reason,
        r.build_smoke_reason,
        extra.build_smoke_reason
      ) || ""
    );
    const l2_decision = String(
      firstPresent(r.l2_decision, l2.decision, r.verdict, l3Qa ? l3Qa.verdict : undefined, extra.l2_decision) || ""
    ).toUpperCase();
    const l2_reviewer = String(
      firstPresent(r.l2_reviewer, r.reviewer_model, l2.reviewer_model, l2.reviewer, l3Qa ? l3Qa.reviewer_model : undefined, extra.l2_reviewer) || ""
    );
    const l2_summary = String(firstPresent(r.l2_summary, l3Qa ? l3Qa.l2_summary : undefined, l2.summary, extra.l2_summary) || "").trim();
    const l2NotesRaw = firstPresent(r.l2_notes, l3Qa ? l3Qa.l2_notes : undefined, l2.notes, extra.l2_notes);
    const l2_notes = Array.isArray(l2NotesRaw)
      ? l2NotesRaw.map((x) => String(x || "").trim()).filter(Boolean)
      : typeof l2NotesRaw === "string" && l2NotesRaw.trim()
        ? [l2NotesRaw.trim()]
        : [];
    const l2FindingsRaw = firstPresent(r.l2_findings, l3Qa ? l3Qa.l2_findings : undefined, l2.findings, extra.l2_findings);
    const l2_findings = Array.isArray(l2FindingsRaw)
      ? l2FindingsRaw.filter((f) => f && typeof f === "object")
      : [];
    const suggestedGroupsRaw = firstPresent(
      r.suggested_reject_groups,
      l3Qa ? l3Qa.suggested_reject_groups : undefined,
      extra.suggested_reject_groups
    );
    const suggested_reject_groups = Array.isArray(suggestedGroupsRaw) && suggestedGroupsRaw.length
      ? Array.from(new Set(suggestedGroupsRaw.map((g) => String(g || "").trim()).filter(Boolean)))
      : Array.from(new Set(l2_findings.map((f) => String(f.group_id || "").trim()).filter(Boolean)));
    const reviewedRaw = firstPresent(
      r.l2_reviewed_files_count,
      r.reviewed_files_count,
      l3Qa ? l3Qa.l2_reviewed_files_count : undefined,
      l3Qa ? l3Qa.reviewed_files_count : undefined,
      extra.l2_reviewed_files_count,
      extra.reviewed_files_count
    );
    const reviewedNum = reviewedRaw === undefined || reviewedRaw === null ? NaN : Number(reviewedRaw);
    const l2_reviewed_files = Number.isFinite(reviewedNum) ? reviewedNum : null;
    const blockingRaw = firstPresent(
      r.blocking_reasons,
      l3Qa ? l3Qa.blocking_reasons : undefined,
      l3Integration ? l3Integration.release_blockers : undefined,
      extra.blocking_reasons,
      sessRaw.blocking_reasons,
      l.blocking_reasons
    );
    const blocking_reasons = Array.isArray(blockingRaw) ? blockingRaw.map((x) => String(x)).filter(Boolean) : [];
    const releaseBlockersRaw = firstPresent(
      r.release_blockers,
      l3Qa ? l3Qa.release_blockers : undefined,
      l3Integration ? l3Integration.release_blockers : undefined,
      extra.release_blockers
    );
    const release_blockers = Array.isArray(releaseBlockersRaw)
      ? releaseBlockersRaw.map((x) => String(x)).filter(Boolean)
      : [];
    const completion_blockers = extractCompletionBlockersList(l3Integration);
    const qa_l2_error = formatQaErrorValue(firstPresent(r.l2_error, l3Qa ? l3Qa.l2_error : undefined, extra.l2_error));
    const qa_release_gate_error = formatQaErrorValue(
      firstPresent(r.release_gate_error, l3Qa ? l3Qa.release_gate_error : undefined, extra.release_gate_error)
    );
    const l3_state = String(firstPresent(l3Integration ? l3Integration.state : undefined, l.l3_state) || "").toUpperCase();
    const qaStaleRaw = firstPresent(r.stale, l3Qa ? l3Qa.stale : undefined, extra.stale);
    const qa_stale = qaStaleRaw === true;
    const passedRaw = firstPresent(r.passed, l3Qa ? l3Qa.passed : undefined, extra.passed);
    const qa_passed = typeof passedRaw === "boolean" ? passedRaw : null;
    const eligibleRaw = firstPresent(r.release_eligible, l3Qa ? l3Qa.release_eligible : undefined, extra.release_eligible);
    const release_eligible = typeof eligibleRaw === "boolean" ? eligibleRaw : null;
    const realEntryRaw = firstPresent(r.real_entry, l3Qa ? l3Qa.real_entry : undefined, l3Integration ? l3Integration.real_entry : undefined);
    const real_entry = realEntryRaw && typeof realEntryRaw === "object" ? realEntryRaw : null;
    const seamReceiptsRaw =
      (Array.isArray(l3Integration?.seam_receipts) && l3Integration.seam_receipts) ||
      (Array.isArray(sessRaw?.seam_receipts) && sessRaw.seam_receipts) ||
      [];
    const seam_summary = seamReceiptsRaw.length
      ? {
          total: seamReceiptsRaw.length,
          passed: seamReceiptsRaw.filter((sr) => String(sr.status || "").toUpperCase() === "PASS").length,
          failed: seamReceiptsRaw.filter((sr) => ["FAIL", "FAILED"].includes(String(sr.status || "").toUpperCase())).length,
        }
      : null;
    // 证据目录索引：/evidence 会列出已归档报告文件，即使报告正文未随接口返回
    const evidenceIndex =
      (ev.evidence && typeof ev.evidence === "object" && ev.evidence) ||
      (ev.artifacts && typeof ev.artifacts === "object" && ev.artifacts) ||
      {};
    const qaReportFilesRaw = evidenceIndex.QA_FINAL_REPORT;
    const qa_report_files = Array.isArray(qaReportFilesRaw) ? qaReportFilesRaw.map((x) => String(x)) : [];
    const report_ref = String(
      firstPresent(
        ev.qa_final_report_ref,
        sessRaw.qa_final_report_ref,
        r.report_ref,
        extra.report_ref,
        qa_report_files[0]
      ) || ""
    );
    const verified_at = String(firstPresent(r.verified_at, l3Qa ? l3Qa.verified_at : undefined, extra.verified_at) || "");

    const negatives = [];
    if (verification_mode === "mock") negatives.push("verification_mode=mock");
    if (build_smoke_result === "NOT_RUN") negatives.push("build_smoke=NOT_RUN");
    if (build_smoke_result === "FAIL") negatives.push("build_smoke=FAIL");
    if (build_smoke_run_mode === "MOCK") negatives.push("build_smoke.run_mode=MOCK");
    if (l2_reviewer && /mock/i.test(l2_reviewer)) negatives.push("l2_reviewer=mock");
    if (l2_reviewed_files === 0) negatives.push("l2_reviewed_files=0");
    if (l2_decision === "NO_VERDICT") negatives.push("l2_decision=NO_VERDICT");
    if (real_entry && real_entry.passed === false) negatives.push("real_entry=FAIL");
    if (seam_summary && seam_summary.failed > 0) negatives.push(`seam_failed=${seam_summary.failed}`);
    if (blocking_reasons.length) negatives.push("blocking_reasons");
    if (release_blockers.length) negatives.push("release_blockers");
    if (completion_blockers.length) negatives.push("completion_blockers");
    if (qa_l2_error) negatives.push("l2_error");
    if (qa_release_gate_error) negatives.push("release_gate_error");
    if (qa_passed === false) negatives.push("qa_passed=false");
    if (release_eligible === false) negatives.push("release_eligible=false");
    let truth = "unknown";
    if (negatives.length) truth = "non_real";
    else if (verification_mode === "real") truth = "real";

    const stateKey = stateName || sessRaw.project_state || l.l2_state || "";
    const resolvedPid = pid || sessRaw.project_id || l.project_id || "";
    const resolvedName = resolveProjectDisplayName(resolvedPid, l, sessRaw, execRaw, ev);
    const countsObj = l3Integration?.counts && typeof l3Integration.counts === "object" ? l3Integration.counts : {};
    const hasActiveReworkWork = Boolean(
      l3_state === "REWORK" ||
      (l3_state === "COLLECTING" && (
        Number(countsObj.dirty || 0) > 0 ||
        Number(countsObj.queued || 0) > 0 ||
        Number(countsObj.verifying || 0) > 0 ||
        execRaw.busy === true ||
        l.l3_busy === true ||
        Number(l.l3_executing || 0) > 0 ||
        (Array.isArray(execRaw.executing) && execRaw.executing.length > 0) ||
        (Array.isArray(execRaw.active_autoruns) && execRaw.active_autoruns.length > 0) ||
        (Number(l3Integration?.expected_total || 0) > 0 && Number(l3Integration?.expected_merged ?? countsObj.merged ?? 0) < Number(l3Integration?.expected_total || 0)) ||
        (Number(l.l3_total_groups || 0) > 0 && Number(l.l3_merged_groups || 0) < Number(l.l3_total_groups || 0)) ||
        (Array.isArray(l3Integration?.packages) && l3Integration.packages.some((p) => p && ["DIRTY", "QUEUED", "VERIFYING"].includes(String(p.status || "").toUpperCase()))) ||
        Object.values(execRaw.groups || {}).some((g) =>
          g && Object.values(g.items || {}).some((it) => it && ["QUEUED", "EXECUTING", "SCREEN_REJECTED", "REJECTED_BY_GOD"].includes(String(it.state || "").toUpperCase()))
        ) ||
        qa_stale
      ))
    );
    const stale_qa_in_rework = Boolean(
      qa_stale &&
      stateKey !== "RELEASED" &&
      stateKey !== "AWAITING_RELEASE" &&
      hasActiveReworkWork
    );
    const has_non_qa_blocker = Boolean(
      completion_blockers.length > 0 ||
      (seam_summary && seam_summary.failed > 0)
    );
    const has_blocker = stale_qa_in_rework
      ? has_non_qa_blocker
      : Boolean(
          stateKey === "QA_FAILED" ||
            qa_passed === false ||
            blocking_reasons.length > 0 ||
            release_blockers.length > 0 ||
            completion_blockers.length > 0 ||
            Boolean(qa_l2_error) ||
            Boolean(qa_release_gate_error) ||
            (seam_summary && seam_summary.failed > 0) ||
            (real_entry && real_entry.passed === false)
        );
    const blocker_details = [];
    const seenBlockerKeys = new Set();
    const pushBlockerDetail = (entry) => {
      if (!entry || !entry.title) return;
      const dedupKey = `${entry.code || ""}::${entry.title}`;
      if (seenBlockerKeys.has(dedupKey)) return;
      seenBlockerKeys.add(dedupKey);
      blocker_details.push(entry);
    };
    for (const raw of blocking_reasons) pushBlockerDetail(describeReleaseBlocker(raw, "终检阻断"));
    for (const raw of release_blockers) pushBlockerDetail(describeReleaseBlocker(raw, "发布阻断"));
    for (const raw of completion_blockers) pushBlockerDetail(describeReleaseBlocker(raw, "终检前置"));
    if (qa_l2_error) {
      pushBlockerDetail({
        code: "l2_error",
        title: `独立终检报错：${qa_l2_error}`,
        source: "独立终检（L2 QA）",
        action: "请前往 03 执行产出查看独立终检报错，确认独立 QA 模型可用后重跑终检。",
      });
    }
    if (qa_release_gate_error) {
      pushBlockerDetail({
        code: "release_gate_error",
        title: `发布门禁阻断：${qa_release_gate_error}`,
        source: "发布门禁",
        action: "请前往 03 执行产出总工程进度区补齐发布前置条件后重跑终检。",
      });
    }
    if (real_entry && real_entry.passed === false) {
      const reReason = String(real_entry.reason || real_entry.summary || "").trim();
      pushBlockerDetail({
        code: "real_entry_failed",
        title: reReason ? `真实入口验收未通过：${reReason}` : "真实入口验收未通过",
        source: "真实入口验收",
        action: "请前往 03 执行产出检查试玩入口报错并修复，之后重新运行终检。",
      });
    }
    if (seam_summary && seam_summary.failed > 0) {
      pushBlockerDetail({
        code: `seam_failed=${seam_summary.failed}`,
        title: `跨模块接缝核验失败 ${seam_summary.failed} 项`,
        source: "跨模块接缝核验",
        action: "请前往 03 执行产出查看失败的接缝回执，修复跨模块契约问题并重新合流。",
      });
    }
    if (verification_mode === "mock" && !blocker_details.some((d) => d.code === "mock_mode_not_release_eligible")) {
      pushBlockerDetail(describeReleaseBlocker("mock_mode_not_release_eligible", "真实验收模式"));
    }
    if (
      (build_smoke_result === "FAIL" || build_smoke_result === "NOT_RUN") &&
      !blocker_details.some((d) => String(d.code || "").includes("build_smoke"))
    ) {
      pushBlockerDetail(
        describeReleaseBlocker(
          build_smoke_result === "FAIL" ? "build_smoke_failed" : "build_smoke_not_real",
          "构建冒烟"
        )
      );
    }

    // 区分“真正的终检/验收数据”与“仅前置接缝全部 PASS 且尚无终检报告”：
    // 接缝 XINTEG-STATIC-01 全通过不应在制作中/待运行终检阶段把横幅推入红色“存在发布阻塞项”。
    const has_qa_data = Boolean(
      report ||
        verification_mode !== "unknown" ||
        build_smoke_result ||
        l2_reviewer ||
        l2_reviewed_files !== null ||
        qa_passed !== null ||
        real_entry ||
        has_blocker
    );
    const seam_only_passed = Boolean(
      !has_qa_data &&
        !has_blocker &&
        seam_summary &&
        seam_summary.total > 0 &&
        seam_summary.failed === 0
    );
    const has_data = has_qa_data;
    const truthTone = truth === "real" ? modeTone("live") : truth === "non_real" || has_blocker ? modeTone("mixed") : modeTone("unknown");
    return {
      project_id: resolvedPid,
      project_name: resolvedName,
      state: stateKey,
      l3_state,
      stateLabel: projectStateLabel(stateKey, truth),
      truth,
      truthLabel: VERIFICATION_TRUTH_ZH[truth],
      truthColor: truthTone.color,
      verification_mode,
      verification_mode_label:
        verification_mode === "mock" ? "仿真模式" : verification_mode === "real" ? "真实验收" : "",
      build_smoke_result: build_smoke_result || "",
      build_smoke_run_mode,
      build_smoke_reason,
      l2_decision: l2_decision || "",
      l2_reviewer: l2_reviewer || "",
      reviewer_model: l2_reviewer || "",
      l2_summary,
      l2_notes,
      l2_findings,
      suggested_reject_groups,
      l2_reviewed_files,
      blocking_reasons,
      release_blockers,
      completion_blockers,
      qa_l2_error,
      qa_release_gate_error,
      blocker_details,
      qa_passed,
      qa_stale,
      stale_qa_in_rework,
      release_eligible,
      real_entry,
      seam_summary,
      seam_only_passed,
      report_ref,
      qa_report_files,
      verified_at,
      has_qa_report: Boolean(report),
      has_qa_data,
      has_data,
      has_blocker,
      is_released_unverified: stateKey === "RELEASED" && truth !== "real",
      negatives,
    };
  }

  function shouldShowVerificationBanner(view) {
    const v = view || {};
    if (!v.project_id) return false;
    if (v.has_blocker) return true;
    if (v.state === "RELEASED" || v.state === "AWAITING_RELEASE" || v.state === "QA_FAILED") return true;
    return Boolean(v.has_data);
  }

  function renderProjectTruthBanner(view) {
    const v = view || {};
    if (!shouldShowVerificationBanner(v)) return "";
    const displayName = v.project_name || v.project_id;
    const chipStyle =
      "padding:1px 8px; border-radius:999px; border:1px solid var(--border); background:rgba(255,255,255,0.04); color:var(--text-sub); white-space:nowrap;";
    const warnChipStyle =
      "padding:1px 8px; border-radius:999px; border:1px solid rgba(196,90,69,0.45); background:rgba(196,90,69,0.12); color:#f0b3a6; white-space:nowrap;";
    const okChipStyle =
      "padding:1px 8px; border-radius:999px; border:1px solid rgba(108,184,140,0.4); background:rgba(108,184,140,0.1); color:var(--ok, #6fbf95); white-space:nowrap;";

    const chips = [];
    const detailItems = Array.isArray(v.blocker_details) ? v.blocker_details : [];
    const readableBlockers = detailItems.length
      ? detailItems.map((d) => d.title).filter(Boolean)
      : (v.blocking_reasons || []).map(formatBlockingReasonZh).filter(Boolean);
    if (!detailItems.length) {
      if (v.real_entry && v.real_entry.passed === false && !readableBlockers.some((b) => b.includes("真实入口"))) {
        readableBlockers.unshift("真实入口验收未通过");
      }
      if (v.seam_summary && v.seam_summary.failed > 0) {
        readableBlockers.unshift(`接缝核验失败 ${v.seam_summary.failed} 项`);
      }
    }

    // 状态 1：真实验收通过（极简绿色信任条，绝不输出“未知”或英文内部键）
    if (v.truth === "real" && !v.has_blocker) {
      if (v.real_entry && v.real_entry.passed === true) {
        chips.push(
          `<span class="studio-truth-chip" data-field="real_entry" style="${okChipStyle}">真实入口通过${
            v.real_entry.engine ? `（${esc(v.real_entry.engine)}）` : ""
          }</span>`
        );
      } else if (v.build_smoke_result === "PASS") {
        chips.push(`<span class="studio-truth-chip" data-field="build_smoke" style="${okChipStyle}">构建冒烟通过</span>`);
      }
      if (v.l2_reviewed_files !== null && v.l2_reviewed_files !== undefined) {
        chips.push(
          `<span class="studio-truth-chip" data-field="l2_qa" style="${chipStyle}">独立审校 ${esc(v.l2_reviewed_files)} 份文件</span>`
        );
      }
      if (v.seam_summary && v.seam_summary.total > 0) {
        chips.push(
          `<span class="studio-truth-chip" data-field="seam_receipts" style="${chipStyle}">接缝 ${v.seam_summary.passed}/${v.seam_summary.total} 通过</span>`
        );
      }
      return `<div class="studio-truth-inner" data-truth="real" style="display:flex; align-items:center; flex-wrap:wrap; gap:8px; max-width:100%;">
        <span class="studio-truth-title" title="项目标识：${esc(v.project_id)}" style="font-weight:600; color:var(--text);">${esc(displayName)}</span>
        <span class="studio-truth-verdict" style="font-weight:600; color:${esc(v.truthColor || "var(--ok, #6fbf95)")};">✓ 真实验收通过</span>
        ${chips.join("")}
      </div>`;
    }

    // 状态 2：待封版/已发布但缺少终检报告（单行轻量提示，零“未知”刷屏胶囊）
    if (!v.has_data && !v.has_blocker) {
      const note =
        v.qa_report_files && v.qa_report_files.length
          ? `已归档报告 ${v.qa_report_files[0]}，但未读取到正文`
          : "尚无终检报告，无法确认真实验收";
      const headWarn =
        v.state === "RELEASED" ? "⚠ 已发布（缺少终检报告）" : "⚠ 待封版（缺少终检报告）";
      return `<div class="studio-truth-inner" data-truth="unknown" style="display:flex; align-items:center; flex-wrap:wrap; gap:8px; max-width:100%;">
        <span class="studio-truth-title" title="项目标识：${esc(v.project_id)}" style="font-weight:600; color:var(--text);">${esc(displayName)}</span>
        <span class="studio-truth-warning" style="font-weight:600; color:var(--gold-bright, #e0b35c);">${headWarn}</span>
        <span class="studio-truth-unknown" style="color:var(--text-muted, #8a8f98);">${esc(note)}</span>
      </div>`;
    }

    // 状态 2b：已过期（stale）旧终检报告且当前正在返工推进（温和中性提示，不报吓人的红色“终检未通过”）
    if (v.stale_qa_in_rework && !v.has_blocker) {
      return `<div class="studio-truth-inner" data-truth="rework" data-qa-stale="true" style="display:flex; align-items:center; flex-wrap:wrap; gap:8px; max-width:100%;">
        <span class="studio-truth-title" title="项目标识：${esc(v.project_id)}" style="font-weight:600; color:var(--text);">${esc(displayName)}</span>
        <span class="studio-truth-rework" style="font-weight:600; color:var(--gold-bright, #e0b35c);">↻ 返工推进中</span>
        <span class="studio-truth-unknown" style="color:var(--text-muted, #8a8f98);">旧终检报告已过期，待返工合流后重跑终检</span>
      </div>`;
    }

    // 状态 3 & 4：非真实验收（Mock/跳检）或存在真实阻塞/终检失败
    // 铁律：无真实阻塞且非 non_real 时绝不得误落“存在发布阻塞项”兜底！
    const isReleasedFake = v.state === "RELEASED" && v.truth === "non_real";
    const isQaFailed = v.state === "QA_FAILED" || v.qa_passed === false;
    if (!isReleasedFake && !isQaFailed && v.truth !== "non_real" && !v.has_blocker) {
      return "";
    }
    const headline = isReleasedFake
      ? "⚠ 已发布但未经真实验收"
      : isQaFailed
        ? "⚠ 终检未通过"
        : v.truth === "non_real" && !v.has_blocker
          ? "⚠ 非真实验收（不可正式发布）"
          : v.has_blocker && v.truth === "non_real" && v.verification_mode === "mock"
            ? "⚠ 非真实验收（不可正式发布）"
            : "⚠ 存在发布阻塞项";

    if (v.verification_mode === "mock") {
      chips.push(`<span class="studio-truth-chip" data-field="verification_mode" style="${warnChipStyle}">仿真模式（Mock）</span>`);
    }
    const bsText = formatBuildSmokeZh(v.build_smoke_result, v.build_smoke_run_mode, v.build_smoke_reason);
    if (bsText && v.build_smoke_result !== "PASS") {
      chips.push(`<span class="studio-truth-chip" data-field="build_smoke" style="${warnChipStyle}">${esc(bsText)}</span>`);
    }
    if (v.l2_reviewed_files !== null && v.l2_reviewed_files !== undefined) {
      const reviewerHint = v.l2_reviewer && /mock/i.test(v.l2_reviewer) ? "仿真审校" : "独立审校";
      chips.push(
        `<span class="studio-truth-chip" data-field="l2_qa" style="${chipStyle}">${reviewerHint} ${esc(v.l2_reviewed_files)} 份文件</span>`
      );
    }
    const fullTip = readableBlockers.length
      ? `${readableBlockers.join("；")}（点击查看阻塞详情与处理建议）`
      : `${headline}（点击查看详情与处理建议）`;
    if (readableBlockers.length) {
      const shown = readableBlockers.slice(0, 2);
      const extraCount = readableBlockers.length - shown.length;
      chips.push(
        `<span class="studio-truth-chip" data-field="blocking_reasons" title="${esc(fullTip)}" style="${warnChipStyle}">阻塞：${esc(
          shown.join(" · ")
        )}${extraCount > 0 ? ` 等 ${readableBlockers.length} 项` : ""}</span>`
      );
    }
    chips.push(
      `<button type="button" class="studio-truth-detail-btn" data-truth-act="open-blocker-modal" title="${esc(fullTip)}">查看阻塞详情${
        readableBlockers.length ? `（${readableBlockers.length}）` : ""
      }</button>`
    );
    return `<div class="studio-truth-inner" data-truth="${esc(v.truth || "non_real")}" style="display:flex; align-items:center; flex-wrap:wrap; gap:8px; max-width:100%;">
      <span class="studio-truth-title" title="项目标识：${esc(v.project_id)}" style="font-weight:600; color:var(--text);">${esc(displayName)}</span>
      <button type="button" class="studio-truth-warning studio-truth-warning-btn" data-truth-act="open-blocker-modal" title="${esc(fullTip)}" style="font-weight:600; color:#f0b3a6;">${esc(headline)}</button>
      ${chips.join("")}
    </div>`;
  }

  function ensureBlockerDetailsModal() {
    if (typeof document === "undefined") return null;
    let el = document.getElementById("studio-blocker-modal");
    if (el) return el;
    const shell = document.querySelector(".studio-shell") || document.body;
    if (!shell) return null;
    el = document.createElement("div");
    el.id = "studio-blocker-modal";
    el.className = "studio-attn-backdrop hidden";
    el.setAttribute("role", "dialog");
    el.setAttribute("aria-modal", "true");
    el.setAttribute("aria-labelledby", "studio-blocker-title");
    shell.appendChild(el);
    return el;
  }

  function renderBlockerDetailsModal(view) {
    const v = view || state.lastTruthView || {};
    const displayName = v.project_name || v.project_id || "当前项目";
    const items = Array.isArray(v.blocker_details) && v.blocker_details.length
      ? v.blocker_details
      : (v.blocking_reasons || []).map((raw) => describeReleaseBlocker(raw, "发布阻断")).filter(Boolean);
    const listHtml = items.length
      ? items
          .map(
            (d, idx) => `<div class="studio-blocker-row">
              <div class="studio-blocker-meta">
                <span class="studio-blocker-idx">${idx + 1}</span>
                <span class="studio-blocker-src">${esc(d.source || "发布门禁")}</span>
                ${d.code ? `<code class="studio-blocker-code">${esc(d.code)}</code>` : ""}
              </div>
              <div class="studio-blocker-title">${esc(d.title || d.code || "未满足发布条件")}</div>
              <div class="studio-blocker-action"><strong>建议处理：</strong>${esc(d.action || "请前往 03 执行产出总工程进度区核对并处理后重跑终检。")}</div>
            </div>`
          )
          .join("")
      : `<div class="studio-blocker-row">
          <div class="studio-blocker-title">当前验收状态尚未达到正式发布条件。</div>
          <div class="studio-blocker-action"><strong>建议处理：</strong>请前往 03 执行产出「总工程进度」查看终检报告并重新运行真实模式终检。</div>
        </div>`;
    const l2Findings = Array.isArray(v.l2_findings) ? v.l2_findings.filter((f) => f && typeof f === "object") : [];
    const suggestedGroups = Array.isArray(v.suggested_reject_groups)
      ? v.suggested_reject_groups.filter(Boolean)
      : Array.from(new Set(l2Findings.map((f) => String(f.group_id || "").trim()).filter(Boolean)));
    const findingsHtml = l2Findings.length
      ? `<div class="studio-blocker-findings" data-blocker-section="qa-findings" style="margin-top:12px;">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;margin-bottom:8px;">
            <strong style="font-size:13px;color:#ffb4a4;">独立总 QA 审出问题明细（${l2Findings.length} 条）${v.l2_reviewer ? ` · ${esc(v.l2_reviewer)}` : ""}</strong>
            ${suggestedGroups.length ? `<span style="font-size:11.5px;color:var(--gold-bright, #e0b35c);">建议打回涉事组：${suggestedGroups.map((g) => `<code class="studio-blocker-code">${esc(g)}</code>`).join(" ")}</span>` : ""}
          </div>
          ${v.l2_summary ? `<div style="font-size:12px;color:var(--text-sub);margin-bottom:8px;">总评：${esc(v.l2_summary)}</div>` : ""}
          <div class="studio-blocker-list">
            ${l2Findings
              .map((f, idx) => {
                const sev = String(f.severity || "MAJOR").toUpperCase();
                const owner = String(f.group_id || f.suspect_upstream_task_id || "").trim();
                const detailTxt = String(f.detail || f.evidence || f.message || "").trim();
                const fixTxt = String(f.suggested_fix || "").trim();
                return `<div class="studio-blocker-row" data-finding-idx="${idx}">
                  <div class="studio-blocker-meta">
                    <span class="studio-blocker-idx">${idx + 1}</span>
                    <span class="studio-blocker-src">${esc(sev)}</span>
                    ${f.ac_id ? `<code class="studio-blocker-code">${esc(f.ac_id)}</code>` : ""}
                    ${f.category ? `<span class="studio-blocker-src">${esc(f.category)}</span>` : ""}
                    ${owner ? `<code class="studio-blocker-code">归属：${esc(owner)}</code>` : ""}
                    ${f.path ? `<code class="studio-blocker-code">${esc(f.path)}</code>` : ""}
                  </div>
                  <div class="studio-blocker-title">${esc(detailTxt || "存在待修质量问题")}</div>
                  ${fixTxt ? `<div class="studio-blocker-action"><strong>修复建议：</strong>${esc(fixTxt)}</div>` : ""}
                </div>`;
              })
              .join("")}
          </div>
        </div>`
      : "";
    return `<div class="studio-attn-card is-danger">
      <div class="studio-attn-head">
        <div>
          <h3 id="studio-blocker-title">⚠ ${esc(displayName)} · 发布阻塞与验收详情${items.length || l2Findings.length ? `（${items.length + l2Findings.length} 项）` : ""}</h3>
          <div style="font-size:12px;color:var(--text-muted);margin-top:4px;">以下为当前未通过或未满足正式发布条件的真实原因与处理指引：</div>
        </div>
        <button type="button" class="studio-btn" data-blocker-act="close" aria-label="关闭弹窗">✕ 关闭</button>
      </div>
      <div class="studio-attn-body">
        <div class="studio-blocker-list">${listHtml}</div>
        ${findingsHtml}
      </div>
      <div class="studio-attn-foot">
        <span style="font-size:12px;color:var(--text-muted);">处理完成后在 03 执行产出重新运行终检即可清除阻塞项。</span>
        <div style="display:flex;gap:8px;flex-wrap:wrap;">
          <button type="button" class="studio-btn" data-blocker-act="close">稍后处理</button>
          <button type="button" class="sls-cta-attn" data-blocker-act="goto-exec-total">✦ 前往 03 执行产出处理 →</button>
        </div>
      </div>
    </div>`;
  }

  function openBlockerDetailsModal(viewOverride = null) {
    const v = viewOverride || state.lastTruthView;
    const modal = ensureBlockerDetailsModal();
    if (!modal || !v) return modal;
    state.lastTruthView = v;
    state.blockerModalOpen = true;
    modal.innerHTML = renderBlockerDetailsModal(v);
    modal.classList.remove("hidden");
    return modal;
  }

  function closeBlockerDetailsModal() {
    state.blockerModalOpen = false;
    const modal = typeof document !== "undefined" ? document.getElementById("studio-blocker-modal") : null;
    if (modal) {
      modal.classList.add("hidden");
      modal.innerHTML = "";
    }
  }

  function ensureVerificationBanner() {
    if (typeof document === "undefined") return null;
    let el = document.getElementById("studio-verification-banner");
    if (el) return el;
    const shell = document.querySelector(".studio-shell");
    const bar = document.querySelector(".studio-bar");
    if (!shell) return null;
    el = document.createElement("div");
    el.id = "studio-verification-banner";
    el.className = "studio-verification-banner hidden";
    el.style.cssText =
      "flex:0 0 auto; padding:6px 18px; font-size:11.5px; border-bottom:1px solid var(--border); background:rgba(12,13,15,0.78);";
    if (bar && bar.parentNode === shell) shell.insertBefore(el, bar.nextSibling);
    else shell.insertBefore(el, shell.firstChild);
    return el;
  }

  function findActiveProjectId() {
    return (
      state.activeProjectId ||
      state.l1?.project_id ||
      state.l2?.project_id ||
      state.l3?.project_id ||
      (state.studioStatus?.links || [])[0]?.project_id ||
      ""
    );
  }

  function updateStudioHash(layer, projectId) {
    if (typeof window === "undefined" || typeof history === "undefined") return;
    const params = new URLSearchParams();
    params.set("layer", layer || state.activeLayer || "deliberation");
    if (projectId) params.set("project", projectId);
    const nextHash = `#${params.toString()}`;
    if (window.location.hash !== nextHash) {
      history.replaceState(null, "", nextHash);
    }
  }

  function frameHasSrc(frame) {
    if (!frame) return false;
    if (typeof frame.getAttribute === "function") {
      return Boolean(frame.getAttribute("src") || frame.src);
    }
    return Boolean(frame.src);
  }

  function appendProjectParam(basePath, projectId) {
    const clean = String(basePath || "").trim();
    if (!projectId) return clean;
    const urlObj = new URL(clean, window.location.origin || "http://127.0.0.1");
    urlObj.searchParams.set("project", projectId);
    return `${urlObj.pathname}${urlObj.search}${urlObj.hash}`;
  }

  function setActiveProject(projectId, { sourceLayer = null, broadcast = true, persist = true } = {}) {
    const pid = String(projectId || "").trim();
    if (!pid) return;
    state.activeProjectId = pid;
    if (state.optimisticBusy && state.optimisticBusy.projectId && state.optimisticBusy.projectId !== pid) {
      state.optimisticBusy = null;
    }
    if (state.liveStatus && state.liveStatus.project_id !== pid) {
      state.liveStatus = null;
      state.liveStatusPid = "";
      state._liveAppliedClock = 0;
      state._liveAppliedEventSeq = -1;
      state._busyHold = null;
      state._backendBusySince = 0;
    }
    if (state.continuousRunPid && state.continuousRunPid !== pid) {
      state.continuousRunPid = "";
    }
    if (persist) {
      safeWriteStorage(STUDIO_PROJECT_KEY, pid);
      updateStudioHash(state.activeLayer, pid);
    }
    if (broadcast) {
      const originLayer = sourceLayer || "studio";
      if (originLayer !== "deliberation") {
        postToFrame("frame-deliberation", { type: "studio:select-project", project_id: pid, source_layer: originLayer });
      }
      if (originLayer !== "orchestrator") {
        postToFrame("frame-orchestrator", { type: "studio:select-project", project_id: pid, source_layer: originLayer });
      }
      if (originLayer !== "execution" && frameHasSrc($("frame-execution"))) {
        postToFrame("frame-execution", { type: "studio:select-project", project_id: pid, source_layer: originLayer });
      }
    }
    renderHeader();
    refreshActiveProjectEvidence(false);
    renderVerificationBanner();
    void pollActiveProjectLive();
    if (state.activeOverlay === "models") void openModelsPanel({ refresh: false });
  }

  function clearActiveProject({ broadcast = true, persist = true, switchToDeliberation = true } = {}) {
    state.activeProjectId = "";
    state.l1 = null;
    state.l2 = null;
    state.l3 = null;
    state.liveStatus = null;
    state.liveStatusPid = "";
    state._liveDagSigPid = "";
    state._liveDagSig = "";
    state._liveAppliedClock = 0;
    state._liveAppliedEventSeq = -1;
    state._busyHold = null;
    state._backendBusySince = 0;
    state.optimisticBusy = null;
    cancelStudioJobPoller();
    state.continuousRunPid = "";
    state.poolProjectId = "";
    state.lastTruthView = null;
    if (state.blockerModalOpen) closeBlockerDetailsModal();
    if (state.attentionOpen) {
      state.attentionOpen = false;
      renderAttentionModal();
    }
    if (persist) {
      safeWriteStorage(STUDIO_PROJECT_KEY, "");
    }
    if (switchToDeliberation) {
      switchLayer("deliberation", { silentHash: !persist });
    } else if (persist) {
      updateStudioHash(state.activeLayer, "");
    }
    if (broadcast) {
      postToFrame("frame-deliberation", { type: "studio:new-project" });
    }
    renderHeader();
    renderVerificationBanner();
    renderStudioLiveStrip();
    if (state.linksOpen) renderLinksPopover();
  }

  function truthForLink(item) {
    const pid = item?.project_id || "";
    if (!pid) return buildProjectTruthView("", "", null, null, null, null);
    const cached = state.projectEvidence[pid] || {};
    const session = cached.session || (state.l2?.project_id === pid ? state.l2 : null);
    return buildProjectTruthView(pid, item?.l2_state || session?.project_state || "", cached.evidence, session, item, cached.execution);
  }

  function applyVerificationBanner(view, noteHtml = "") {
    const el = ensureVerificationBanner();
    if (!el) return null;
    state.lastTruthView = view || null;
    const html = renderProjectTruthBanner(view);
    if (!html) {
      el.classList.add("hidden");
      el.innerHTML = "";
      return el;
    }
    el.classList.remove("hidden");
    el.innerHTML = `${html}${noteHtml}`;
    return el;
  }

  function renderVerificationBanner() {
    const el = ensureVerificationBanner();
    if (!el) return;
    const pid = findActiveProjectId();
    if (!pid) {
      el.classList.add("hidden");
      el.innerHTML = "";
      return;
    }
    const cached = state.projectEvidence[pid] || {};
    const link = (state.studioStatus?.links || []).find((x) => x.project_id === pid) || null;
    const session = cached.session || (state.l2?.project_id === pid ? state.l2 : null);
    const stateName = cached.session?.project_state || state.l2?.project_state || link?.l2_state || "";
    if (!cached.loaded && !cached.error) {
      el.classList.add("hidden");
      el.innerHTML = "";
      return;
    }
    const view = buildProjectTruthView(pid, stateName, cached.evidence, session, link, cached.execution);
    if (!shouldShowVerificationBanner(view)) {
      el.classList.add("hidden");
      el.innerHTML = "";
      return;
    }
    applyVerificationBanner(view);
  }

  function shouldPollL2ForProject(pid) {
    if (!pid || state.deletingProjects[pid]) return false;
    const links = Array.isArray(state.studioStatus?.links) ? state.studioStatus.links : null;
    const link = links ? links.find((x) => x && x.project_id === pid) || null : null;
    if (link) {
      return Boolean(link.in_l2 || link.l2_state || (state.l2 && state.l2.project_id === pid));
    }
    if (state.l2 && state.l2.project_id === pid) return true;
    // 刚在 L1 新建、尚未同步到 L2 时不盲打 /orchestrator 接口（避免 404 噪声）
    if (state.l1 && state.l1.project_id === pid) return false;
    return true;
  }

  function shouldPollL3ForProject(pid) {
    if (!pid || state.deletingProjects[pid]) return false;
    const links = Array.isArray(state.studioStatus?.links) ? state.studioStatus.links : null;
    const link = links ? links.find((x) => x && x.project_id === pid) || null : null;
    const execProjects = Array.isArray(state.studioStatus?.execution?.projects)
      ? state.studioStatus.execution.projects.map((p) => (typeof p === "string" ? p : p?.project_id)).filter(Boolean)
      : [];
    const inExecList = execProjects.includes(pid);
    const hasActiveOp = Boolean(
      (state.optimisticBusy && state.optimisticBusy.projectId === pid) ||
        (state.liveStatus && state.liveStatus.project_id === pid) ||
        (state.l3 && state.l3.project_id === pid) ||
        state.continuousRunPid === pid
    );
    if (hasActiveOp || inExecList) return true;
    if (link) {
      return Boolean(link.in_l3 || link.l3_present || link.l3_state);
    }
    if (state.l1 && state.l1.project_id === pid) return false;
    return true;
  }

  async function fetchProjectEvidence(pid, { force = false } = {}) {
    if (!pid) return null;
    const now = Date.now();
    const cached = state.projectEvidence[pid];
    const link = (state.studioStatus?.links || []).find((x) => x.project_id === pid) || null;
    const pollL2 = shouldPollL2ForProject(pid);
    const pollL3 = shouldPollL3ForProject(pid);
    const key = [
      pid,
      state.l2?.project_id === pid ? state.l2?.project_state || "" : "",
      state.l2?.project_id === pid ? state.l2?.spec_version || "" : "",
      link?.l2_state || "",
      link?.l3_state || "",
      link?.verification_mode || "",
      pollL2 ? "1" : "0",
      pollL3 ? "1" : "0",
    ].join("|");
    if (!pollL2 && !pollL3) {
      state.projectEvidence[pid] = {
        key,
        at: now,
        loaded: true,
        loading: false,
        evidence: null,
        session: null,
        execution: null,
        error: "",
      };
      if (pid === findActiveProjectId()) renderVerificationBanner();
      return state.projectEvidence[pid];
    }
    if (!force && cached && cached.key === key && cached.loaded && now - (cached.at || 0) < 20000) return cached;
    if (cached && cached.loading && cached.key === key) return cached;
    state.projectEvidence[pid] = { ...(cached || {}), loading: true, key };
    renderVerificationBanner();
    const base = `/orchestrator/api/projects/${encodeURIComponent(pid)}`;
    const execUrl = `/execution/api/projects/${encodeURIComponent(pid)}/execution`;
    let evidenceRaw = null;
    let sessionRaw = null;
    let execRaw = null;
    try {
      const [evResp, seResp, exResp] = await Promise.all([
        pollL2 ? fetch(`${base}/evidence`).then((r) => (r.ok ? r.json() : null)).catch(() => null) : Promise.resolve(null),
        pollL2 ? fetch(`${base}/session`).then((r) => (r.ok ? r.json() : null)).catch(() => null) : Promise.resolve(null),
        pollL3 ? fetch(execUrl).then((r) => (r.ok ? r.json() : null)).catch(() => null) : Promise.resolve(null),
      ]);
      evidenceRaw = evResp && typeof evResp === "object" ? evResp : null;
      sessionRaw = seResp && seResp.session && typeof seResp.session === "object" ? seResp.session : null;
      execRaw = exResp && typeof exResp === "object" ? exResp : null;
    } catch (_) {
      evidenceRaw = null;
      sessionRaw = null;
      execRaw = null;
    }
    const failed = !evidenceRaw && !sessionRaw && !execRaw;
    if (state.projectEvidence[pid]?.key !== key) {
      return state.projectEvidence[pid] || null;
    }
    state.projectEvidence[pid] = {
      key,
      at: Date.now(),
      loaded: true,
      loading: false,
      evidence: evidenceRaw,
      session: sessionRaw,
      execution: execRaw,
      error: failed ? "接口未返回验收证据" : "",
    };
    const isActive = pid === findActiveProjectId();
    if (isActive) {
      renderVerificationBanner();
      renderHeader();
    }
    if (state.linksOpen) renderLinksPopover();
    return state.projectEvidence[pid];
  }

  function refreshActiveProjectEvidence(force = false) {
    const pid = findActiveProjectId();
    if (!pid) {
      renderVerificationBanner();
      return;
    }
    void fetchProjectEvidence(pid, { force });
  }

  function loadLinkEvidenceForLinks() {
    const links = state.studioStatus?.links || [];
    const activePid = findActiveProjectId();
    for (const item of links) {
      // 只为当前项目与“已发布”项目拉取验收证据，避免项目列表很多时刷屏式请求
      const worthLoading = item?.project_id && (item.project_id === activePid || item.l2_state === "RELEASED");
      if (worthLoading) {
        void fetchProjectEvidence(item.project_id, { force: false });
      }
    }
  }

  /* Batch 4（日志 #7d）：Toast 去重合并 ×N + 同屏上限 3 条 + 一键全部关闭 */
  const STUDIO_TOAST_MAX = 3;
  const STUDIO_TOAST_TTL_MS = 4200;
  const studioToastItems = [];
  let studioToastAllBtn = null;

  function _studioToastIsErr(kind) {
    const k = String(kind || "").toLowerCase();
    return k === "err" || k === "error";
  }

  function _removeStudioToastItem(item) {
    const idx = studioToastItems.indexOf(item);
    if (idx < 0) return;
    studioToastItems.splice(idx, 1);
    if (item.timer) {
      clearTimeout(item.timer);
      item.timer = null;
    }
    try {
      item.el?.remove?.();
    } catch (_) {
      /* ignore */
    }
  }

  function _refreshStudioToastItem(item) {
    if (item.badgeEl) item.badgeEl.textContent = item.count >= 2 ? `×${item.count}` : "";
    if (item.timer) clearTimeout(item.timer);
    const ttl = _studioToastIsErr(item.kind) ? 6000 : STUDIO_TOAST_TTL_MS;
    item.timer = setTimeout(() => {
      _removeStudioToastItem(item);
      _syncStudioToastAllBtn();
    }, ttl);
  }

  function _syncStudioToastAllBtn() {
    if (typeof document === "undefined") return;
    const root = $("studio-toast-root");
    if (!root) return;
    const need = studioToastItems.length >= 2 || studioToastItems.some((x) => _studioToastIsErr(x.kind));
    if (!studioToastAllBtn && need) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.id = "studio-toast-all-close";
      btn.className = "studio-toast-all";
      btn.textContent = "全部关闭";
      try {
        btn.style.pointerEvents = "auto";
        btn.style.alignSelf = "flex-end";
        btn.style.padding = "4px 10px";
        btn.style.borderRadius = "999px";
        btn.style.border = "1px solid rgba(255,255,255,0.22)";
        btn.style.background = "rgba(20,22,27,0.92)";
        btn.style.color = "var(--text, #f2efe8)";
        btn.style.fontSize = "11.5px";
        btn.style.cursor = "pointer";
      } catch (_) {
        /* ignore */
      }
      btn.onclick = () => dismissAllStudioToasts();
      studioToastAllBtn = btn;
    }
    if (!studioToastAllBtn) return;
    if (need) {
      if (studioToastAllBtn.parentNode !== root) root.appendChild(studioToastAllBtn);
      studioToastAllBtn.classList?.remove?.("hidden");
    } else {
      try {
        studioToastAllBtn.remove?.();
      } catch (_) {
        /* ignore */
      }
    }
  }

  function dismissAllStudioToasts() {
    for (const item of [...studioToastItems]) _removeStudioToastItem(item);
    _syncStudioToastAllBtn();
  }

  function getStudioToastSnapshot() {
    return studioToastItems.map((it) => ({ key: it.key, kind: it.kind, msg: it.msg, count: it.count }));
  }

  function toast(msg, kind = "ok") {
    if (typeof document === "undefined") return null;
    const root = $("studio-toast-root");
    if (!root) return null;
    try {
      // 定位兜底在右下角，绝不遮挡顶部核心操作按钮区
      if (root.style) {
        root.style.top = "auto";
        if (!root.style.bottom) root.style.bottom = "72px";
      }
    } catch (_) {
      /* ignore */
    }
    const text = String(msg ?? "");
    const k = String(kind || "ok");
    const key = `${k}::${text}`;
    const existing = studioToastItems.find((x) => x.key === key);
    if (existing) {
      existing.count += 1;
      _refreshStudioToastItem(existing);
      _syncStudioToastAllBtn();
      return existing;
    }
    const el = document.createElement("div");
    el.className = `studio-toast ${k}`;
    el.setAttribute("role", _studioToastIsErr(k) ? "alert" : "status");
    try {
      if (el.style) el.style.pointerEvents = "auto";
    } catch (_) {
      /* ignore */
    }
    const msgEl = document.createElement("span");
    msgEl.className = "studio-toast-msg";
    msgEl.textContent = text;
    const badgeEl = document.createElement("span");
    badgeEl.className = "studio-toast-count";
    badgeEl.textContent = "";
    const closeBtn = document.createElement("button");
    closeBtn.type = "button";
    closeBtn.className = "studio-toast-close";
    closeBtn.textContent = "×";
    closeBtn.setAttribute("aria-label", "关闭提示");
    let created = null;
    closeBtn.onclick = () => {
      if (created) _removeStudioToastItem(created);
      _syncStudioToastAllBtn();
    };
    el.appendChild(msgEl);
    el.appendChild(badgeEl);
    el.appendChild(closeBtn);
    created = { key, kind: k, msg: text, count: 1, el, msgEl, badgeEl, timer: null };
    while (studioToastItems.length >= STUDIO_TOAST_MAX) {
      _removeStudioToastItem(studioToastItems[0]);
    }
    studioToastItems.push(created);
    root.appendChild(el);
    _refreshStudioToastItem(created);
    _syncStudioToastAllBtn();
    return created;
  }

  async function apiGet(url) {
    const res = await fetch(url);
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.message || `请求失败 (${res.status})`);
    return data;
  }

  async function apiPost(url, payload = {}) {
    const res = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      const err = new Error(data.message || `请求失败 (${res.status})`);
      err.status = res.status;
      err.code = data.error_code || data.code || "";
      err.data = data;
      throw err;
    }
    return data;
  }

  async function apiDelete(url) {
    const res = await fetch(url, {
      method: "DELETE",
      headers: { "Content-Type": "application/json" },
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      const err = new Error(data.message || `请求失败 (${res.status})`);
      err.status = res.status;
      err.code = data.error_code || data.code || "";
      err.data = data;
      throw err;
    }
    return data;
  }

  function postToFrame(frameId, msg) {
    const frame = $(frameId);
    if (!frame || !frame.contentWindow) return;
    try {
      frame.contentWindow.postMessage(msg, window.location.origin);
    } catch (_) {
      /* ignore before frame ready */
    }
  }

  function setOverlay(overlay) {
    state.activeOverlay = overlay;
    $("panel-models").classList.toggle("hidden", overlay !== "models");
    $("panel-plugins").classList.toggle("hidden", overlay !== "plugins");
    $("btn-studio-models").classList.toggle("gold-outline", overlay === "models");
    $("btn-studio-plugins").classList.toggle("gold-outline", overlay === "plugins");
    $("btn-layer-delib").classList.toggle("active", !overlay && state.activeLayer === "deliberation");
    $("btn-layer-orch").classList.toggle("active", !overlay && state.activeLayer === "orchestrator");
    $("btn-layer-exec").classList.toggle("active", !overlay && state.activeLayer === "execution");
    renderAttentionModal();
  }

  function broadcastLayerActive(activeLayer) {
    const mapping = {
      deliberation: "frame-deliberation",
      orchestrator: "frame-orchestrator",
      execution: "frame-execution",
    };
    for (const [layerName, frameId] of Object.entries(mapping)) {
      postToFrame(frameId, {
        type: "studio:layer-active",
        layer: layerName,
        active: layerName === activeLayer,
      });
    }
  }

  function switchLayer(layer, { projectId = null, groupId = "", taskId = "", reqId = "", silentHash = false } = {}) {
    const target = ["orchestrator", "execution"].includes(layer) ? layer : "deliberation";
    const focusGid = String(groupId || "").trim();
    const focusTid = String(taskId || "").trim();
    const focusReq = String(reqId || "").trim();
    state.activeLayer = target;
    safeWriteStorage(STUDIO_LAYER_KEY, target);
    setOverlay(null);

    if (projectId) {
      setActiveProject(projectId, { sourceLayer: "studio", broadcast: true, persist: true });
    }
    const effectivePid =
      projectId || state.activeProjectId || state.l1?.project_id || state.l2?.project_id || state.l3?.project_id || "";

    $("frame-deliberation").classList.toggle("active", target === "deliberation");
    $("frame-orchestrator").classList.toggle("active", target === "orchestrator");
    $("frame-execution").classList.toggle("active", target === "execution");
    broadcastLayerActive(target);

    if (!silentHash) {
      updateStudioHash(target, effectivePid);
    }
    renderStudioLiveStrip();

    if (target === "execution") {
      const frame = $("frame-execution");
      if (!frameHasSrc(frame)) {
        const params = new URLSearchParams();
        if (effectivePid) params.set("project", effectivePid);
        if (focusGid) params.set("group_id", focusGid);
        const qs = params.toString();
        frame.src = `/execution/${qs ? `?${qs}` : ""}`;
      } else {
        if (effectivePid) postToFrame("frame-execution", { type: "studio:select-project", project_id: effectivePid, source_layer: "studio" });
        postToFrame("frame-execution", { type: "studio:shown" });
        if (focusGid) postToFrame("frame-execution", { type: "studio:focus-group", group_id: focusGid });
      }
    } else if (target === "orchestrator") {
      if (effectivePid && state.l2?.project_id !== effectivePid) {
        postToFrame("frame-orchestrator", { type: "studio:select-project", project_id: effectivePid, source_layer: "studio" });
      }
      setTimeout(() => {
        postToFrame("frame-orchestrator", { type: "studio:shown" });
        if (focusTid || focusReq || focusGid) {
          postToFrame("frame-orchestrator", {
            type: "studio:focus-task",
            project_id: effectivePid,
            group_id: focusGid,
            task_id: focusTid,
            req_id: focusReq,
          });
        }
      }, 40);
    } else if (projectId || (effectivePid && state.l1?.project_id !== effectivePid && state.l1?.view_step !== "step0")) {
      postToFrame("frame-deliberation", { type: "studio:select-project", project_id: effectivePid, source_layer: "studio" });
    }
  }

  function getActivePushCandidate() {
    const links = state.studioStatus?.links || [];
    const curL1Pid = state.l1?.project_id;
    const preferred = links.find(
      (x) => x.project_id === curL1Pid && (x.sync_status === "READY_TO_PUSH" || x.sync_status === "UPGRADE_AVAILABLE")
    );
    if (preferred) return preferred;
    return links.find((x) => x.sync_status === "READY_TO_PUSH" || x.sync_status === "UPGRADE_AVAILABLE") || null;
  }

  function renderHeader() {
    const status = state.studioStatus;
    updateModeIndicator(status);
    if (status) {
      $("links-count-pill").textContent = String((status.links || []).length);
      $("models-count-pill").textContent = String(status.models_summary?.enabled_count ?? 0);
      $("plugins-count-pill").textContent = String(status.engine_plugins_summary?.enabled_count ?? 1);
    }

    // 统一项目徽章
    const activePid = state.activeProjectId || state.l1?.project_id || state.l2?.project_id || state.l3?.project_id || "";
    const activeLink = (status?.links || []).find((x) => x.project_id === activePid) || null;
    const activeLive = (state.liveStatus && state.liveStatus.project_id === activePid) ? state.liveStatus : null;
    const projPill = $("studio-active-project");
    if (activePid) {
      const displayLabel = activeLink?.project_name || activePid;
      projPill.textContent = displayLabel;
      projPill.title = `点击切换项目（当前：${displayLabel}）`;
      projPill.classList.remove("hidden");
    } else {
      projPill.classList.add("hidden");
    }

    // L1 策划徽章（严格绑定 activePid）
    const l1Badge = $("l1-status-badge");
    if (activePid) {
      const l1Stage = (state.l1 && state.l1.project_id === activePid)
        ? state.l1.stage
        : (activeLink?.l1_stage || "");
      if (l1Stage) {
        l1Badge.textContent = STAGE_SHORT[l1Stage] || "进行中";
      } else {
        l1Badge.textContent = "无策划档";
      }
    } else {
      l1Badge.textContent = "新建项目";
    }

    // L2 制作徽章（严格绑定 activePid，并与 L3 组进度对齐）
    const l2Badge = $("l2-status-badge");
    if (activePid) {
      const hasL2 = Boolean(activeLink?.in_l2 || activeLink?.l2_state || (state.l2 && state.l2.project_id === activePid));
      if (!hasL2) {
        l2Badge.textContent = "未送入";
        l2Badge.title = "该项目尚未送入制作排程";
      } else {
        const l2Matches = Boolean(state.l2 && state.l2.project_id === activePid);
        const l2State = (l2Matches && state.l2.project_state) || activeLink?.l2_state || "";
        const l2PendingGates = l2Matches ? Number(state.l2.pending_gates || 0) : 0;
        const l2ProgressCp = l2Matches && typeof state.l2.progress_cp === "number"
          ? state.l2.progress_cp
          : Number(activeLink?.l2_progress_cp ?? 0);
        const gateStr = l2PendingGates > 0 ? ` · ${l2PendingGates} 待确认` : "";
        const l2TotalG = Number(activeLive?.total_groups ?? activeLink?.l3_total_groups ?? 0);
        const l2MergedG = Number(activeLive?.merged_groups ?? activeLink?.l3_merged_groups ?? 0);
        const hasL3Groups = Boolean((activeLive && l2TotalG > 0) || (activeLink?.l3_present && l2TotalG > 0));
        if (hasL3Groups) {
          l2Badge.textContent = `${l2MergedG}/${l2TotalG} 组${gateStr}`;
        } else if (Math.round(l2ProgressCp) === 0 && l2State && ["AWAITING_TECH_CONFIRM", "AWAITING_RELEASE", "PAUSED", "BLOCKED", "QA_FAILED"].includes(l2State)) {
          l2Badge.textContent = `${projectStateLabel(l2State)}${gateStr}`;
        } else {
          l2Badge.textContent = `${Math.round(l2ProgressCp)}%${gateStr}`;
        }
        const l2Link = activeLink || { project_id: activePid, l2_state: l2State };
        const l2Truth = truthForLink(l2Link);
        l2Badge.title = projectStateLabel(l2State || l2Link.l2_state || "", l2Truth.truth);
      }
    } else {
      l2Badge.textContent = "等待定稿";
      l2Badge.title = "";
    }

    // L3 执行徽章（严格绑定 activePid，绝不显示全局项目数）
    const l3 = state.l3;
    const l3Badge = $("l3-status-badge");
    const execInfo = status?.execution;
    const execProjectIds = Array.isArray(execInfo?.projects)
      ? execInfo.projects.map((p) => (typeof p === "string" ? p : p?.project_id)).filter(Boolean)
      : null;
    if (!execInfo?.connected) {
      l3Badge.textContent = "未连接";
    } else if (activePid) {
      const ls = activeLive;
      const l3MatchesActive = Boolean(l3 && l3.project_id === activePid);
      const inL3 = Boolean(ls || activeLink?.l3_present || activeLink?.in_l3 || (execProjectIds && execProjectIds.includes(activePid)));
      if (!inL3) {
        l3Badge.textContent = "待派发";
      } else {
        const totalG = Number(ls?.total_groups ?? activeLink?.l3_total_groups ?? 0);
        const mergedG = Number(ls?.merged_groups ?? activeLink?.l3_merged_groups ?? 0);
        const totalT = Number(ls?.total_tasks ?? activeLink?.l3_total_tasks ?? (l3MatchesActive ? l3?.total : 0) ?? 0);
        const approvedT = Number(ls?.approved_tasks ?? activeLink?.l3_approved_tasks ?? (l3MatchesActive ? l3?.approved : 0) ?? 0);
        const l3State = String(ls?.project_state ?? ls?.l3_state ?? activeLink?.l3_state ?? "").toUpperCase();
        if (l3State === "RELEASED") {
          l3Badge.textContent = "已发布";
        } else if (totalG > 0) {
          l3Badge.textContent = `${mergedG}/${totalG} 组`;
        } else if (totalT > 0) {
          l3Badge.textContent = `${approvedT}/${totalT} 通过`;
        } else {
          l3Badge.textContent = "已就绪";
        }
      }
    } else {
      l3Badge.textContent = "待选择";
    }

    // L1 -> L2 桥接按钮
    const btn = $("btn-bridge-push");
    const txt = $("bridge-arrow-text");
    const candidate = getActivePushCandidate();
    btn.classList.remove("ready", "aligned");

    if (candidate) {
      btn.classList.add("ready");
      txt.textContent = candidate.sync_status === "UPGRADE_AVAILABLE" ? "同步新版 →" : "送入制作 →";
      btn.title = `将「${candidate.project_name || candidate.project_id}」送入制作排程并启动编排`;
      btn.dataset.pushProject = candidate.project_id;
      btn.dataset.pushDir = candidate.l1_frozen_dir || "";
    } else {
      delete btn.dataset.pushProject;
      delete btn.dataset.pushDir;
      const curPid = state.l1?.project_id || state.l2?.project_id;
      const aligned = (status?.links || []).find((x) => x.project_id === curPid && x.sync_status === "ALIGNED");
      if (aligned) {
        btn.classList.add("aligned");
        txt.textContent = "✓";
        btn.title = "策划方案与制作版本已同步";
      } else {
        txt.textContent = "→";
        btn.title = "策划定稿后可在此一键送入制作";
      }
    }
  }

  function renderLinksPopover() {
    renderExecutionLink();
    const listEl = $("links-list");
    const links = state.studioStatus?.links || [];
    if (!links.length) {
      listEl.innerHTML = `<div style="color:var(--text-muted); padding:14px 0; text-align:center;">还没有项目，在策划构思页写下灵感即可开始。</div>`;
      return;
    }

    const modes = resolveEffectiveModes(state.studioStatus);
    const modeLineHtml = `<div class="popover-mode-line" data-mode="${esc(modes.overall)}" style="font-size:11px; color:var(--text-sub); padding:0 2px 8px; border-bottom:1px solid var(--border); margin-bottom:2px;">
      平台有效模式：<strong>${esc(modes.overallLabel)}</strong> · L1 策划 ${esc(modes.layers.deliberation.label)} · L2 编排 ${esc(modes.layers.orchestrator.label)} · L3 执行 ${esc(modes.layers.execution.label)}
    </div>`;

    const activePid = state.activeProjectId || state.l1?.project_id || state.l2?.project_id || state.l3?.project_id || "";
    const execInfo = state.studioStatus?.execution;
    const execProjectIds = Array.isArray(execInfo?.projects)
      ? execInfo.projects.map((p) => (typeof p === "string" ? p : p?.project_id)).filter(Boolean)
      : [];

    listEl.innerHTML = modeLineHtml + links
      .map((item) => {
        const isActive = item.project_id === activePid;
        const truth = truthForLink(item);
        const l2StateLabel = item.l2_state ? projectStateLabel(item.l2_state, truth.truth) : "";
        const l1Text = item.l1_stage
          ? `策划：${STAGE_SHORT[item.l1_stage] || "进行中"}`
          : (item.in_l1 === false ? "策划：无策划档" : "策划：—");
        const l2Text = item.l2_state
          ? `排程：${l2StateLabel}${typeof item.l2_progress_cp === "number" ? ` (${Math.round(item.l2_progress_cp)}%)` : ""}`
          : (item.in_l2 === false ? "排程：未送入" : "排程：未开始");
        const itemInL3 = Boolean(item.l3_present || item.in_l3 || execProjectIds.includes(item.project_id));
        const itemL3TotalG = Number(item.l3_total_groups ?? 0);
        const itemL3MergedG = Number(item.l3_merged_groups ?? 0);
        const itemL3TotalT = Number(item.l3_total_tasks ?? 0);
        const itemL3ApprovedT = Number(item.l3_approved_tasks ?? 0);
        const itemL3State = String(item.l3_state || "").toUpperCase();
        const l3Text = !itemInL3
          ? "执行：待派发"
          : itemL3State === "RELEASED"
            ? "执行：已发布"
            : itemL3TotalG > 0
              ? `执行：${itemL3MergedG}/${itemL3TotalG} 组`
              : itemL3TotalT > 0
                ? `执行：${itemL3ApprovedT}/${itemL3TotalT} 通过`
                : "执行：已就绪";
        const unifiedProg = item.unified_progress_label
          ? `<span class="link-unified-prog">${esc(item.unified_progress_label)}</span>`
          : (typeof item.unified_progress_pct === "number" ? `<span class="link-unified-prog">${Math.round(item.unified_progress_pct)}%</span>` : "");
        const canPush = item.l1_has_frozen_bundle && item.l1_frozen_dir;
        const pushLabel = item.l2_state
          ? item.l1_version !== item.l2_version
            ? "同步新版 →"
            : "重新同步"
          : "送入制作并启动 →";
        const warningTag = item.l2_state === "RELEASED" && truth.truth !== "real"
          ? `<span class="truth-tag" style="font-size:11px; padding:1px 7px; border-radius:999px; border:1px solid ${
              truth.truth === "non_real" ? "rgba(196,90,69,0.55)" : "var(--border)"
            }; color:${truth.truth === "non_real" ? "#f0b3a6" : "var(--text-muted)"};">${
              truth.truth === "non_real" ? "⚠ 未经真实验收" : "缺少终检报告"
            }</span>`
          : "";
        const bsPart = formatBuildSmokeZh(truth.build_smoke_result, truth.build_smoke_run_mode, "");
        const verifyParts = [
          truth.truthLabel,
          truth.verification_mode_label && truth.verification_mode_label !== truth.truthLabel ? truth.verification_mode_label : "",
          bsPart,
          truth.l2_reviewed_files === null ? "" : `审校 ${truth.l2_reviewed_files} 份`,
          truth.blocking_reasons.length ? `阻塞：${truth.blocking_reasons.slice(0, 2).map(formatBlockingReasonZh).join("、")}` : "",
        ].filter(Boolean);
        const verifyLine = truth.has_data
          ? `<div class="link-verification" style="font-size:11px; color:${truth.truth === "non_real" ? "#f0b3a6" : "var(--text-muted)"};">
              验收：${esc(verifyParts.join(" · "))}
            </div>`
          : item.l2_state === "RELEASED"
            ? `<div class="link-verification" style="font-size:11px; color:var(--text-muted);">尚未读取到终检报告</div>`
            : "";
        const isDeleting = Boolean(state.deletingProjects[item.project_id]);
        const isBusy = _isProjectKnownBusy(item, item.project_id);
        return `
          <div class="link-row${isActive ? " is-active" : ""}" data-project-row="${esc(item.project_id)}">
            <div class="link-row-top link-row-switch" role="button" tabindex="0" data-switch-project="${esc(item.project_id)}" title="点击切换到此项目（保持当前页面）">
              <div><span class="link-title">${isActive ? "● " : ""}${esc(item.project_name || item.project_id)}</span></div>
              <div style="display:flex; align-items:center; gap:6px;">
                ${warningTag}
                <span class="sync-tag ${esc(item.sync_status)}">${esc(SYNC_LABEL[item.sync_status] || "进行中")}</span>
              </div>
            </div>
            <div class="link-row-layers">
              <span>${esc(l1Text)}</span>
              <span>·</span>
              <span>${esc(l2Text)}</span>
              <span>·</span>
              <span>${esc(l3Text)}</span>
              ${unifiedProg}
            </div>
            ${verifyLine}
            <div class="link-actions">
              ${item.l1_stage ? `<button type="button" class="studio-btn btn-xs" data-open-l1="${esc(item.project_id)}">策划构思</button>` : ""}
              ${canPush ? `<button type="button" class="studio-btn btn-xs gold-outline" data-push-l2="${esc(item.project_id)}" data-push-dir="${esc(item.l1_frozen_dir)}">${pushLabel}</button>` : ""}
              ${item.l2_state ? `<button type="button" class="studio-btn btn-xs" data-open-l2="${esc(item.project_id)}">制作排程</button>` : ""}
              ${(item.l2_state || itemInL3) ? `<button type="button" class="studio-btn btn-xs" data-open-l3="${esc(item.project_id)}">执行产出</button>` : ""}
              <button type="button" class="studio-btn btn-xs link-delete-btn" data-project-delete="${esc(item.project_id)}" data-project-name="${esc(item.project_name || item.project_id)}"${isDeleting ? " disabled" : ""}${isBusy ? ' data-project-busy="1" title="该项目当前有任务运行中，请先停止或暂停后再删除"' : ' title="彻底删除该项目全部数据"'}>${isDeleting ? "删除中…" : "删除"}</button>
            </div>
          </div>`;
      })
      .join("");

    listEl.querySelectorAll("[data-switch-project]").forEach((rowHead) => {
      const pick = () => {
        const pid = rowHead.dataset.switchProject;
        if (!pid) return;
        setActiveProject(pid, { sourceLayer: "studio", broadcast: true, persist: true });
        setLinksOpen(false);
      };
      rowHead.onclick = pick;
      if (rowHead.addEventListener) {
        rowHead.addEventListener("keydown", (ev) => {
          if (ev.key === "Enter" || ev.key === " ") {
            ev.preventDefault();
            pick();
          }
        });
      }
    });
    listEl.querySelectorAll("[data-open-l1]").forEach((btn) => {
      btn.onclick = () => {
        setLinksOpen(false);
        switchLayer("deliberation", { projectId: btn.dataset.openL1 });
      };
    });
    listEl.querySelectorAll("[data-open-l2]").forEach((btn) => {
      btn.onclick = () => {
        setLinksOpen(false);
        switchLayer("orchestrator", { projectId: btn.dataset.openL2 });
      };
    });
    listEl.querySelectorAll("[data-open-l3]").forEach((btn) => {
      btn.onclick = () => {
        setLinksOpen(false);
        switchLayer("execution", { projectId: btn.dataset.openL3 });
      };
    });
    listEl.querySelectorAll("[data-push-l2]").forEach((btn) => {
      btn.onclick = async () => {
        await pushProjectToOrchestrator(btn.dataset.pushL2, btn.dataset.pushDir, { autoStart: true });
      };
    });
  }

  function renderExecutionLink() {
    const el = $("execution-link");
    if (!el) return;
    const link = state.studioStatus?.execution_link;
    if (!link) {
      el.innerHTML = `<div style="color:var(--text-muted); padding:8px 0;">暂无链路状态。</div>`;
      return;
    }
    const transport = link.event_transport || {};
    const l2 = transport.l2 || {};
    const l3 = transport.l3 || {};
    const errors = [...(l2.last_errors || []), ...(l3.last_errors || [])].filter(Boolean);
    const l2Projects = (l2.projects || []).map((p) => `<span title="项目标识：${esc(p.project_id)}">${esc(p.project_name || p.project_id)} @ ${esc(p.spec_version)} · 确认 ${esc(p.confirmed ?? 0)} · 待确认 ${esc(p.pending ?? 0)}</span>`).join("");
    const l3Projects = (l3.projects || []).map((p) => p.error
      ? `<span title="项目标识：${esc(p.project_id)}">${esc(p.project_name || p.project_id)} · 不可读：${esc(p.error)}</span>`
      : `<span title="项目标识：${esc(p.project_id)}">${esc(p.project_name || p.project_id)} @ ${esc(p.spec_version)} · 角色 ${esc(p.remote_role || "未配置")} · 模式 ${esc(p.channel_mode || "未配置")} · 确认 ${esc(p.confirmed ?? 0)} · 待确认 ${esc(p.pending ?? 0)}</span>`).join("");
    const modeText = transport.connected ? `已接通 · ${transport.mode}` : `未接通 · ${transport.mode || "unknown"}`;
    el.innerHTML = `
      <div class="link-row">
        <div class="link-row-top">
          <div><span class="link-title">事件通道</span><span class="link-id">${esc(modeText)}</span></div>
          <span class="sync-tag ${transport.connected ? "ALIGNED" : "L1_IN_PROGRESS"}">${esc(transport.connected ? (transport.mode === "http" ? "HTTP 桥" : "共享目录 Spool") : "仅代理/未接通")}</span>
        </div>
        <div class="link-meta">
          <span>HTTP 代理：${esc(link.proxy?.configured ? link.proxy.url : "未配置")}</span>
          <span>待确认 ${esc(transport.pending ?? 0)} · 已确认 ${esc(transport.confirmed ?? 0)}</span>
        </div>
        <div class="link-meta">${l2Projects || "<span>L2 未载入项目</span>"}</div>
        <div class="link-meta">${l3Projects || `<span>L3 ${l3.available ? "无项目" : "不可达" + (l3.error ? "：" + esc(l3.error) : "")}</span>`}</div>
        ${errors.length ? `<div class="link-meta"><span style="color:var(--danger,#d9534f)">最近错误：${esc(errors.join(" · "))}</span></div>` : ""}
        <div class="link-meta"><span>${esc(link.proxy?.note || "")}</span></div>
      </div>`;
  }

  function setLinksOpen(open) {
    state.linksOpen = Boolean(open);
    $("links-popover").classList.toggle("hidden", !state.linksOpen);
    $("btn-links-toggle").setAttribute("aria-expanded", String(state.linksOpen));
    const pill = $("studio-active-project");
    if (pill) pill.setAttribute("aria-expanded", String(state.linksOpen));
    if (state.linksOpen) {
      refreshStudioStatus();
      loadLinkEvidenceForLinks();
    }
  }

  async function refreshStudioStatus({ force = false, skipSidePolls = false, skipLivePoll = false } = {}) {
    if (!force && typeof document !== "undefined" && document.hidden) return false;
    const reqSeq = ++state._studioStatusReqSeq;
    try {
      const nextStatus = await apiGet("/api/studio/status");
      if (reqSeq < state._studioStatusAppliedSeq) return false;
      state._studioStatusAppliedSeq = reqSeq;
      state.studioStatus = nextStatus;
      const engEl = $("studio-active-engine");
      const ep = state.studioStatus?.engine_plugins_summary || state.studioStatus?.engine_plugins || state.pluginData || null;
      const defId = ep?.default_plugin_id || ep?.active_plugin_id || "";
      if (engEl && defId) {
        const pluginList = Array.isArray(state.pluginData?.plugins)
          ? state.pluginData.plugins
          : Array.isArray(ep?.plugins)
            ? ep.plugins
            : [];
        const activePlugin = pluginList.find((p) => p && (p.plugin_id === defId || p.is_default)) || null;
        const manifest = activePlugin?.manifest || activePlugin || null;
        engEl.textContent =
          ep?.default_plugin_short_label ||
          ep?.short_label ||
          ep?.default_plugin_display_name ||
          ep?.display_name ||
          ep?.default_plugin_name ||
          manifest?.short_label ||
          manifest?.display_name ||
          manifest?.name ||
          defId;
      }
      renderHeader();
      if (!skipSidePolls) {
        refreshActiveProjectEvidence(false);
        renderVerificationBanner();
        if (!skipLivePoll) void pollActiveProjectLive();
      }
      if (state.linksOpen) {
        renderLinksPopover();
        if (!skipSidePolls) loadLinkEvidenceForLinks();
      }
      return true;
    } catch (_) {
      /* ignore transient, but still surface "unknown" mode instead of stale/blank */
      updateModeIndicator(state.studioStatus);
      renderVerificationBanner();
      return false;
    }
  }

  function _isProjectKnownBusy(item, pid) {
    if (item && (item.l3_busy === true || Number(item.l3_executing || 0) > 0)) return true;
    if (state.optimisticBusy && state.optimisticBusy.projectId === pid) return true;
    if (
      state.liveStatus &&
      state.liveStatus.project_id === pid &&
      (state.liveStatus.busy === true ||
        (Array.isArray(state.liveStatus.active_autoruns) && state.liveStatus.active_autoruns.length > 0) ||
        (Array.isArray(state.liveStatus.executing) && state.liveStatus.executing.length > 0))
    ) {
      return true;
    }
    return false;
  }

  async function deleteProject(projectId, { projectName = "", triggerBtn = null } = {}) {
    const pid = String(projectId || "").trim();
    if (!pid) return { ok: false, cancelled: true };
    if (state.deletingProjects[pid]) return { ok: false, busy: true };

    const link = (state.studioStatus?.links || []).find((x) => x && x.project_id === pid) || null;
    const name = String(link?.project_name || projectName || pid).trim() || pid;
    const confirmMsg = `确认彻底删除项目「${name}」（${pid}）？\n将永久清除策划构思、制作排程、执行产出与交接包数据，且不可恢复。`;
    const confirmFn =
      typeof window !== "undefined" && typeof window.confirm === "function"
        ? (msg) => window.confirm(msg)
        : typeof globalThis !== "undefined" && typeof globalThis.confirm === "function"
          ? (msg) => globalThis.confirm(msg)
          : null;
    if (!confirmFn || !confirmFn(confirmMsg)) {
      return { ok: false, cancelled: true };
    }

    state.deletingProjects[pid] = true;
    if (triggerBtn) {
      triggerBtn.disabled = true;
      triggerBtn.textContent = "删除中…";
    }
    if (state.linksOpen) renderLinksPopover();

    let res;
    try {
      res = await apiDelete(`/api/studio/projects/${encodeURIComponent(pid)}`);
    } catch (err) {
      delete state.deletingProjects[pid];
      if (triggerBtn) {
        triggerBtn.disabled = false;
        triggerBtn.textContent = "删除";
      }
      if (state.linksOpen) renderLinksPopover();
      const fallbackMsg =
        err?.status === 409
          ? "该项目当前有任务正在运行，请先停止或暂停后再删除。"
          : "删除项目失败，请稍后重试。";
      toast(err?.message || fallbackMsg, "err");
      return { ok: false, error: err };
    }

    delete state.deletingProjects[pid];
    const wasActive = Boolean(state.activeProjectId === pid || findActiveProjectId() === pid);

    // 立即清理被删项目的本地缓存与运行态，避免刷新或轮询期间继续向已删除项目发 404 请求
    delete state.projectEvidence[pid];
    delete state.evidenceInFlight[pid];
    if (state.l1 && state.l1.project_id === pid) state.l1 = null;
    if (state.l2 && state.l2.project_id === pid) state.l2 = null;
    if (state.l3 && state.l3.project_id === pid) state.l3 = null;
    if (state.liveStatus && state.liveStatus.project_id === pid) state.liveStatus = null;
    if (state.liveStatusPid === pid) state.liveStatusPid = "";
    if (state._busyHold && state._busyHold.pid === pid) {
      state._busyHold = null;
      state._backendBusySince = 0;
    }
    if (state._liveDagSigPid === pid) {
      state._liveDagSigPid = "";
      state._liveDagSig = "";
    }
    if (state.optimisticBusy && state.optimisticBusy.projectId === pid) {
      state.optimisticBusy = null;
      cancelStudioJobPoller();
    }
    if (state.continuousRunPid === pid) state.continuousRunPid = "";
    if (state.poolProjectId === pid) state.poolProjectId = "";
    if (state.lastTruthView && state.lastTruthView.project_id === pid) {
      state.lastTruthView = null;
      if (state.blockerModalOpen) closeBlockerDetailsModal();
    }
    if (wasActive) {
      state.activeProjectId = "";
      safeWriteStorage(STUDIO_PROJECT_KEY, "");
      if (state.attentionOpen) {
        state.attentionOpen = false;
        renderAttentionModal();
      }
    }
    if (state.studioStatus && Array.isArray(state.studioStatus.links)) {
      state.studioStatus = {
        ...state.studioStatus,
        links: state.studioStatus.links.filter((x) => x && x.project_id !== pid),
      };
    }

    const warnings = Array.isArray(res?.warnings)
      ? res.warnings.map((w) => String(w || "").trim()).filter(Boolean)
      : [];
    const warnSuffix = warnings.length
      ? `（提示：${warnings.slice(0, 2).join("；")}${warnings.length > 2 ? ` 等 ${warnings.length} 项` : ""}）`
      : "";
    toast(`已删除项目「${name}」${warnSuffix}`, "ok");

    const refreshed = await refreshStudioStatus({ force: true, skipSidePolls: wasActive });
    if (!refreshed && !wasActive) {
      renderHeader();
      if (state.linksOpen) renderLinksPopover();
    }

    if (wasActive) {
      const remaining = (state.studioStatus?.links || []).filter((x) => x && x.project_id && x.project_id !== pid);
      if (remaining.length > 0) {
        setActiveProject(remaining[0].project_id, { sourceLayer: "studio", broadcast: true, persist: true });
        if (state.linksOpen) renderLinksPopover();
      } else {
        clearActiveProject({ broadcast: true, persist: true, switchToDeliberation: true });
      }
    }

    return { ok: true, project_id: pid, response: res };
  }

  async function pushProjectToOrchestrator(projectId, handoffDir, { autoStart = true } = {}) {
    try {
      const res = await apiPost("/api/studio/handoff-to-orchestrator", {
        project_id: projectId,
        handoff_dir: handoffDir || "",
        auto_start: Boolean(autoStart),
      });
      setLinksOpen(false);
      await refreshStudioStatus();
      switchLayer("orchestrator", { projectId: res.project_id });
      const disp = (res.dispatched_groups || []).length ? ` · 已派发 ${res.dispatched_groups.join("、")}` : "";
      toast(res.auto_started ? `已启动第二层编排（${res.spec_version}${disp}）` : `已送入制作排程（${res.spec_version}）`, "ok");
    } catch (err) {
      toast(err.message, "err");
    }
  }

  /* ==========================================================================
     统一动态模型中心（实时探测本机网关/CLI + 刷新扫描 + 三层 Agent 智能推荐）
     ========================================================================== */
  // 与 se_llm/http_client.py 的 DEFAULT_*_API_BASE / default_api_*_for_provider 对齐（前端内置同表）。
  const PROVIDER_DEFAULT_BASES = Object.freeze({
    magpie: "http://127.0.0.1:3425/v1",
    openai: "https://api.openai.com/v1",
    anthropic: "https://api.anthropic.com/v1",
    google: "https://generativelanguage.googleapis.com/v1beta",
    deepseek: "https://api.deepseek.com/v1",
    ollama: "http://127.0.0.1:11434/v1",
    lmstudio: "http://127.0.0.1:1234/v1",
  });

  function normalizeProvider(provider) {
    const p = String(provider || "").trim().toLowerCase();
    if (p === "gemini") return "google";
    if (p === "claude") return "anthropic";
    return p;
  }

  function defaultEnvFor(provider) {
    const p = normalizeProvider(provider);
    if (p === "magpie") return "MAGPIE_API_KEY";
    if (p === "google" || p === "gemini-cli" || p === "agy-cli") return "GEMINI_API_KEY";
    if (p === "anthropic" || p === "claude-cli") return "ANTHROPIC_API_KEY";
    if (p === "deepseek") return "DEEPSEEK_API_KEY";
    if (p === "ollama") return "OLLAMA_API_KEY";
    return "OPENAI_API_KEY";
  }

  function defaultBaseFor(provider) {
    const p = normalizeProvider(provider);
    return PROVIDER_DEFAULT_BASES[p] || "";
  }

  function normalizeBaseForCompare(base) {
    return String(base || "").trim().replace(/\/+$/, "").toLowerCase();
  }

  const KNOWN_DEFAULT_BASES = new Set([
    "",
    ...Object.values(PROVIDER_DEFAULT_BASES).map(normalizeBaseForCompare),
  ]);

  function resolveProviderSwitch({
    prevProvider = "",
    nextProvider = "",
    apiBase = "",
    apiKeyEnv = "",
    isCli = null,
  } = {}) {
    const prev = normalizeProvider(prevProvider);
    const next = normalizeProvider(nextProvider);
    const nextIsCli = isCli === null ? next.endsWith("-cli") : Boolean(isCli);
    const rawBase = String(apiBase || "").trim();
    const rawEnv = String(apiKeyEnv || "").trim();
    const nextBase = nextIsCli
      ? ""
      : !rawBase || KNOWN_DEFAULT_BASES.has(normalizeBaseForCompare(rawBase))
        ? defaultBaseFor(next)
        : rawBase;
    const prevDefaultEnv = defaultEnvFor(prev);
    const nextEnv = !rawEnv || rawEnv.toUpperCase() === prevDefaultEnv ? defaultEnvFor(next) : rawEnv;
    return { api_base: nextBase, api_key_env: nextEnv };
  }

  function buildModelPoolUrl({ refresh = false, projectId = "" } = {}) {
    const pid = String(projectId || resolveLiveProjectId() || "").trim();
    const params = [];
    if (refresh) params.push("refresh=1");
    if (pid) params.push(`project_id=${encodeURIComponent(pid)}`);
    return `/api/studio/model-pool${params.length ? `?${params.join("&")}` : ""}`;
  }

  function hydratePoolState(data) {
    state.poolData = data;
    if (data && data.model_library && typeof data.model_library === "object") {
      state.poolModelLibrary = data.model_library;
    }
    state.poolStrategy = data.strategy || "free_diverse";
    state.poolSingleId = data.single_model_id || "";
    state.poolOverrides = { ...(data.overrides || {}) };
    state.poolEndpoints = [...(data.custom_endpoints || [])];
    state.poolDirty = false;
    const df = data.discovery_filter || {};
    if (typeof df.allow_cli === "boolean") state.poolAllowCli = df.allow_cli;
    if (typeof df.exclude_expensive === "boolean") state.poolExcludeExpensive = df.exclude_expensive;
    if (typeof df.allow_non_magpie === "boolean") state.poolAllowNonMagpie = df.allow_non_magpie;
    state.poolModels = (data.models || []).map((m) => ({
      ...m,
      _expanded: false,
      _newKey: "",
      _testing: false,
      _testRes: null,
    }));
  }

  async function hydratePoolStateWithLive(data) {
    let merged = data || {};
    const activePid = resolveLiveProjectId();
    if (activePid) {
      try {
        const liveSnap = await apiGet(buildModelPoolUrl({ projectId: activePid }));
        if (liveSnap && liveSnap.live_applied) {
          merged = { ...merged, live_applied: liveSnap.live_applied };
        }
      } catch (_) {
        /* 保留调用方返回的 live_applied，避免额外快照失败覆盖主数据 */
      }
    }
    hydratePoolState(merged);
    state.poolProjectId = activePid;
  }

  function buildCleanPoolModels() {
    return state.poolModels
      .filter((m) => (m.model || "").trim() || m.adapter === "cli")
      .map((m) => ({
        id: m.id.startsWith("manual::") ? `${m.provider}::${(m.model || m.runtime).trim()}` : m.id,
        label: (m.label || "").trim() || (m.model || m.runtime).split("/").pop() || "模型",
        adapter: m.adapter,
        provider: m.provider,
        runtime: m.runtime,
        model: (m.model || "").trim(),
        api_base: m.api_base || "",
        api_key_env: m.api_key_env || defaultEnvFor(m.provider),
        enabled: Boolean(m.enabled),
        origin: m.origin || "manual",
        source_id: m.source_id || m.provider,
        source_kind: m.source_kind || (m.adapter === "cli" ? "cli" : "manual"),
        source_name: m.source_name || "手动添加",
        cli_path: m.cli_path || "",
        ...(m._newKey ? { api_key: m._newKey } : {}),
      }));
  }

  async function previewPoolRouting() {
    if (!state.poolData) return;
    try {
      const res = await apiPost("/api/studio/model-pool/preview", {
        strategy: state.poolStrategy,
        single_model_id: state.poolSingleId,
        overrides: state.poolOverrides,
        models: buildCleanPoolModels(),
      });
      if (state.poolData) {
        state.poolData = {
          ...state.poolData,
          strategy: res.strategy,
          single_model_id: res.single_model_id,
          overrides: res.overrides,
          all_routing: res.all_routing,
          routing_by_layer: res.routing_by_layer,
          diagnostics: res.diagnostics,
        };
      }
    } catch (_) {
      /* ignore preview errors */
    }
    renderModelsPanel();
  }

  async function applyPoolToAllLayers({ forceSingleModelId = "" } = {}) {
    state.poolBusy = true;
    renderModelsPanel();
    try {
      if (forceSingleModelId) {
        const hit = state.poolModels.find((m) => m.id === forceSingleModelId);
        if (hit) hit.enabled = true;
        state.poolStrategy = "single_model";
        state.poolSingleId = forceSingleModelId;
        state.poolOverrides = {};
      }
      const cleanModels = buildCleanPoolModels();
      const hasLive = cleanModels.some((m) => m.enabled);
      const res = await apiPost("/api/studio/model-pool/apply", {
        strategy: state.poolStrategy,
        single_model_id: state.poolSingleId,
        overrides: state.poolOverrides,
        custom_endpoints: state.poolEndpoints,
        force_mock: !hasLive,
        models: cleanModels,
      });
      await hydratePoolStateWithLive(res);
      await refreshStudioStatus();
      const ap = res.applied || {};
      const notices = [];
      if (ap.mode_notice && ap.mode_notice.message) notices.push(String(ap.mode_notice.message));
      if (ap.mode_mismatch) notices.push(String(ap.mode_mismatch));
      state.poolLastNotice = notices;
      if (forceSingleModelId) {
        const picked = (res.models || []).find((m) => m.id === forceSingleModelId);
        const name = picked ? (picked.label || picked.model || picked.runtime) : forceSingleModelId;
        toast(`已一键全员切换为单模型「${name}」，并热同步至三层（L1:${ap.deliberation || 0} / L2:${ap.orchestrator || 0} / L3:${ap.execution_mode || "api"}）`, "ok");
      } else {
        toast(
          hasLive
            ? `已同步生效到三层：L1(${ap.deliberation || 0}) · L2(${ap.orchestrator || 0}) · L3(${ap.execution_mode || "api"})`
            : "当前无已启用实机模型，已切换为 Mock 仿真模式",
          "ok"
        );
      }
      for (const n of notices) {
        toast(n, "warn");
      }
    } catch (err) {
      toast(err.message, "err");
    } finally {
      state.poolBusy = false;
      renderModelsPanel();
    }
  }

  async function openModelsPanel({ refresh = false } = {}) {
    setOverlay("models");
    const root = $("panel-models");
    const activePid = resolveLiveProjectId();
    const poolProjectChanged = activePid !== state.poolProjectId;
    if (!state.poolData || refresh || poolProjectChanged) {
      root.innerHTML = `<div class="panel-inner"><div class="sp-card"><p class="panel-sub">${refresh ? "正在刷新本机模型网关（Magpie / Ollama / LM Studio）与本地 CLI…" : "正在读取本地模型池配置…"}</p></div></div>`;
      try {
        if (refresh) {
          const data = await apiPost("/api/studio/model-pool/refresh", {
            custom_endpoints: state.poolEndpoints,
            allow_cli: state.poolAllowCli,
            exclude_expensive: state.poolExcludeExpensive,
            allow_non_magpie: state.poolAllowNonMagpie,
            project_id: activePid || undefined,
          });
          await hydratePoolStateWithLive(data);
        } else {
          // Load the persisted local pool as-is; re-scanning/probing only runs
          // when the operator explicitly clicks refresh/probe.
          const data = await apiGet(buildModelPoolUrl({ refresh: false, projectId: activePid }));
          hydratePoolState(data);
          state.poolProjectId = activePid;
        }
        await refreshStudioStatus();
      } catch (err) {
        root.innerHTML = `<div class="panel-inner"><div class="err-banner">扫描失败：${esc(err.message)}</div></div>`;
        return;
      }
    }
    renderModelsPanel();
  }

  function normalizeVisualCraftSelection(librarySnap, poolModels) {
    const lib = librarySnap && typeof librarySnap === "object" ? librarySnap : {};
    const override = lib.visual_craft && typeof lib.visual_craft === "object" ? lib.visual_craft : null;
    const resolved = lib.visual_craft_resolved && typeof lib.visual_craft_resolved === "object"
      ? lib.visual_craft_resolved
      : null;
    const rawPool = Array.isArray(poolModels) ? poolModels : [];
    const options = rawPool
      .filter((m) => {
        if (!m || typeof m !== "object") return false;
        if (m.adapter === "mock" || m.adapter === "cli") return false;
        if ((m.modality || "chat") !== "chat") return false;
        if (m.probe_status === "fail") return false;
        if (!String(m.model || "").trim()) return false;
        return Boolean(m.enabled);
      })
      .map((m) => ({
        id: String(m.id || ""),
        label: String(m.label || m.model || m.id || ""),
        provider: String(m.provider || ""),
        model: String(m.model || ""),
        adapter: String(m.adapter || "api"),
        api_base: String(m.api_base || ""),
        api_key_env: String(m.api_key_env || ""),
        source_name: String(m.source_name || m.provider || ""),
      }))
      .filter((opt) => opt.id);

    const fmtSpec = (spec) => {
      if (!spec || typeof spec !== "object") return "";
      const mod = String(spec.model || "").trim();
      const prov = String(spec.provider || "").trim();
      const slot = String(spec.resolved_from_slot || "").trim();
      const core = prov && mod ? `${prov} · ${mod}` : (mod || prov);
      return slot && slot !== "visual_craft" ? `${core}（${slot}）` : core;
    };

    let selectedId = "";
    if (override) {
      const ovModel = String(override.model || "").trim().toLowerCase();
      const ovProv = String(override.provider || "").trim().toLowerCase();
      const matched = options.find(
        (opt) => opt.model.toLowerCase() === ovModel && (!ovProv || opt.provider.toLowerCase() === ovProv)
      );
      if (matched) {
        selectedId = matched.id;
      } else if (ovModel) {
        selectedId = `__custom__:${ovProv}:${override.model}`;
      }
    }
    return {
      slotCount: Array.isArray(lib.slots) ? lib.slots.length : 5,
      isOverride: Boolean(override),
      selectedId,
      overrideLabel: fmtSpec(override),
      autoResolvedLabel: fmtSpec(resolved) || "高审美档（自动解析）",
      options,
    };
  }

  function buildVisualCraftOverridePayload(selectedModelId, poolModels) {
    const cleanId = String(selectedModelId || "").trim();
    if (!cleanId) {
      return { clear_visual_craft: true };
    }
    const rawPool = Array.isArray(poolModels) ? poolModels : [];
    const hit = rawPool.find((m) => m && String(m.id || "") === cleanId);
    if (!hit) {
      return { model_id: cleanId };
    }
    return {
      visual_craft: {
        adapter: hit.adapter || "api",
        provider: hit.provider || "",
        model: String(hit.model || "").trim(),
        api_base: hit.api_base || "",
        api_key_env: hit.api_key_env || defaultEnvFor(hit.provider),
      },
    };
  }

  function renderVisualCraftDetailsHtml(librarySnap, poolModels, { busy = false } = {}) {
    const view = normalizeVisualCraftSelection(librarySnap, poolModels);
    const statusText = view.isOverride
      ? `已手动覆写：${view.overrideLabel}`
      : `跟随高审美档自动路由（当前解析：${view.autoResolvedLabel}）`;
    const customOptHtml = view.selectedId.startsWith("__custom__:")
      ? `<option value="${esc(view.selectedId)}" selected>当前覆写：${esc(view.overrideLabel)}</option>`
      : "";
    return `<details class="sp-card" id="mp-visual-craft-details" data-visual-craft-panel="1" data-top-slot-count="${view.slotCount}">
      <summary style="cursor:pointer;display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;font-weight:600;font-size:13px;">
        <span>进阶选项：视觉表现打磨槽位（可选）</span>
        <span class="chip ${view.isOverride ? "gold" : ""}" data-visual-craft-status="1">${esc(statusText)}</span>
      </summary>
      <div style="margin-top:10px;display:flex;flex-direction:column;gap:8px;">
        <div class="panel-sub" style="margin:0;">保持顶层 5 档简洁模型库不变；默认跟随高审美档自动路由，仅当需要单独指定视觉表现打磨（VISUAL-POLISH）模型时才展开覆写。</div>
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
          <select id="mp-visual-craft-select" class="sp-select" style="min-width:280px;" ${busy ? "disabled" : ""}>
            <option value="" ${!view.isOverride ? "selected" : ""}>跟随高审美档自动路由（当前解析：${esc(view.autoResolvedLabel)}）</option>
            ${customOptHtml}
            ${view.options
              .map(
                (opt) =>
                  `<option value="${esc(opt.id)}" ${view.selectedId === opt.id ? "selected" : ""}>指定：${esc(opt.label)} (${esc(opt.source_name)})</option>`
              )
              .join("")}
          </select>
          <button type="button" class="studio-btn primary btn-xs" id="mp-visual-craft-save" ${busy ? "disabled" : ""}>${busy ? "保存中…" : "保存视觉覆写"}</button>
          ${
            view.isOverride
              ? `<button type="button" class="studio-btn btn-xs" id="mp-visual-craft-clear" ${busy ? "disabled" : ""}>恢复自动路由</button>`
              : ""
          }
        </div>
      </div>
    </details>`;
  }

  function renderModelsPanel() {
    const root = $("panel-models");
    const prevScroll = root.scrollTop;
    const prevRecScroll = root.querySelector(".rec-scroll-box")?.scrollTop || 0;
    const prevPoolScroll = root.querySelector(".model-list.scrollable-pool")?.scrollTop || 0;
    const prevFocusEl = document.activeElement;
    const keepSearchFocus = Boolean(prevFocusEl && prevFocusEl.id === "mp-model-search");
    const prevSelStart = keepSearchFocus ? prevFocusEl.selectionStart : null;
    const prevSelEnd = keepSearchFocus ? prevFocusEl.selectionEnd : null;

    const data = state.poolData || {};
    const discovery = data.discovery || data.local_env || {};
    const sources = discovery.sources || [];
    const tagLabels = data.tag_labels || {};
    const strategies = data.strategies || [];
    const diag = data.diagnostics || {};
    const allRouting = data.all_routing || [];

    const enabledChat = state.poolModels.filter((m) => m.enabled && m.available !== false && (m.modality || "chat") === "chat");
    const allChatModels = state.poolModels.filter((m) => m.available !== false && (m.modality || "chat") === "chat");
    const cliModels = state.poolModels.filter((m) => m.adapter === "cli");
    const manualModels = state.poolModels.filter((m) => m.origin === "manual");
    const cliCount = enabledChat.filter((m) => m.adapter === "cli").length;
    const activeSingleId = state.poolSingleId || (enabledChat[0]?.id || allChatModels[0]?.id || "");
    if (!state.poolSingleId && activeSingleId) state.poolSingleId = activeSingleId;

    // 默认看已启用；若当前没有任何已启用模型或刚点「手动添加」，自动展示全部
    let activeTab = state.poolFilterTab || "enabled";
    if (activeTab === "enabled" && !state.poolModels.some((m) => m.enabled)) activeTab = "all";
    const searchQ = (state.poolSearch || "").trim().toLowerCase();
    const visibleModels = state.poolModels
      .map((m, idx) => ({ m, idx }))
      .filter(({ m }) => {
        if (activeTab === "enabled" && !m.enabled) return false;
        if (activeTab === "cli" && m.adapter !== "cli") return false;
        if (activeTab === "manual" && m.origin !== "manual") return false;
        if (searchQ) {
          const hay = `${m.label || ""} ${m.model || ""} ${m.provider || ""} ${m.runtime || ""} ${m.vendor || ""} ${m.source_name || ""}`.toLowerCase();
          if (!hay.includes(searchQ)) return false;
        }
        return true;
      });

    const activeStratMeta = strategies.find((s) => s.id === state.poolStrategy) || null;
    const overrideCount = Object.keys(state.poolOverrides || {}).length;

    const sourcesHtml = sources
      .map((src) => {
        const online = Boolean(src.running || (src.kind === "cli" && src.installed));
        const countLabel = src.kind === "cli"
          ? (online ? "已安装 · 可直连" : "未安装")
          : (online ? `运行中 · ${src.model_count || 0} 个模型` : "未启动 / 不可达");
        return `
          <div class="source-pill ${online ? "online" : ""}">
            <div class="source-pill-top">
              <span class="source-name"><span class="status-dot ${online ? "ok" : "muted"}"></span>${esc(src.name)}</span>
              <span class="chip ${online ? (src.kind === "cli" ? "cli" : "ok") : ""}">${esc(countLabel)}</span>
            </div>
            <div class="source-meta" title="${esc(src.endpoint || src.path || src.error || "")}">
              ${esc(src.endpoint || src.path || (online ? "就绪" : src.error || "未开启"))}
            </div>
          </div>`;
      })
      .join("");

    const strategyBtns = strategies
      .map(
        (st) =>
          `<button type="button" class="studio-btn ${state.poolStrategy === st.id ? "gold-outline" : ""}" data-mp-strategy="${esc(st.id)}" title="${esc(st.desc)}">${esc(st.name)}</button>`
      )
      .join("");

    const warningsHtml = [
      ...(state.poolLastNotice || []),
      ...(diag.warnings || []),
    ]
      .map((w) => `<div class="warn-banner">⚠ ${esc(w)}</div>`)
      .join("");

    const modelsHtml = visibleModels.length
      ? visibleModels
          .map(({ m, idx }) => {
            const isCli = m.adapter === "cli";
            const pOpts = isCli
              ? ["agy-cli", "claude-cli", "codex-cli", "gemini-cli"]
              : ["magpie", "openai", "anthropic", "google", "deepseek", "ollama", "lmstudio", "compatible"];
            const curProv = pOpts.includes(isCli ? m.runtime : m.provider) ? (isCli ? m.runtime : m.provider) : pOpts[0];
            const tr = m._testRes;
            const ps = m.probe_status || "";
            const probeChip = ps === "ok"
              ? `<span class="chip ok" title="上次实测：${esc(m.probed_at || "")}">✓ 实测 ${m.probe_latency_sec ?? 0}s</span>`
              : ps === "fail"
                ? `<span class="chip bad" title="${esc(m.probe_error || "实测失败")}">✗ 实测失败</span>`
                : `<span class="chip">未测</span>`;
            const testHtml = tr
              ? `<div style="font-size:11.5px; color:${tr.ok ? "var(--ok)" : "#f0b3a6"}">${tr.ok ? `✓ 连通正常（${tr.latency_sec ?? 0}s）` : `✕ ${esc(tr.error_message || "连通失败")}`}</div>`
              : ps === "fail" && m.probe_error
                ? `<div style="font-size:11.5px; color:#f0b3a6">上次实测失败：${esc(m.probe_error)}</div>`
                : "";
            const tagsHtml = (m.tags || [])
              .slice(0, 4)
              .map((t) => `<span class="chip">${esc(tagLabels[t] || t)}</span>`)
              .join("");
            const isCurrentSingle = state.poolStrategy === "single_model" && state.poolSingleId === m.id;
            const isChat = (m.modality || "chat") === "chat";
            return `
              <div class="model-row ${m.enabled ? "is-enabled" : "is-unchecked"} ${isCurrentSingle ? "is-single-target" : ""}">
                <div class="model-row-main">
                  <label class="model-row-left model-toggle-hit" title="${m.enabled ? "点击移出自动推荐候选池" : "点击勾选加入多模型候选池"}">
                    <input type="checkbox" data-mp-toggle="${idx}" ${m.enabled ? "checked" : ""} />
                    <div style="min-width:0;">
                      <div class="model-title-line">
                        <span class="status-dot ${m.enabled ? "ok" : "muted"}"></span>
                        <strong>${esc(m.label || m.model || m.runtime)}</strong>
                        <span class="chip ${m.enabled ? "ok" : ""}">${m.enabled ? "已入池" : "未勾选"}</span>
                        ${probeChip}
                        <span class="chip ${isCli ? "cli" : "gold"}">${esc(isCli ? "本地 CLI" : m.source_name || m.provider)}</span>
                        <span class="chip">${esc(VENDOR_ZH[m.vendor] || m.vendor || "自定义")}</span>
                        ${m.origin === "manual" ? `<span class="chip">手动</span>` : ""}
                        ${isCurrentSingle ? `<span class="chip gold">★ 当前单模型</span>` : ""}
                      </div>
                      <div class="model-sub-line">
                        <code>${esc(isCli ? m.cli_path || m.runtime : m.model)}</code>
                        ${tagsHtml}
                      </div>
                    </div>
                  </label>
                  <div class="panel-actions">
                    <button type="button" class="studio-btn btn-xs" data-mp-test="${idx}" ${m._testing ? "disabled" : ""}>${m._testing ? "测通中…" : "测通"}</button>
                    <button type="button" class="studio-btn btn-xs" data-mp-expand="${idx}">${m._expanded ? "收起 ▴" : "编辑 ▾"}</button>
                    ${
                      isChat
                        ? `<button type="button" class="studio-btn btn-xs ${isCurrentSingle ? "gold-outline" : ""}" data-mp-use-single="${esc(m.id)}" ${state.poolBusy ? "disabled" : ""} title="将三层全部岗位切换为仅使用此单一模型并立即保存">${isCurrentSingle ? "✓ 全局单模型" : "设为单模型"}</button>`
                        : ""
                    }
                  </div>
                </div>
                ${testHtml}
                ${
                  m._expanded
                    ? `<div class="edit-grid">
                        <select class="sp-select" data-mp-field="adapter" data-mp-idx="${idx}">
                          <option value="api" ${m.adapter === "api" ? "selected" : ""}>API / 本地网关</option>
                          <option value="cli" ${m.adapter === "cli" ? "selected" : ""}>本地 CLI</option>
                        </select>
                        <select class="sp-select" data-mp-field="provider" data-mp-idx="${idx}">
                          ${pOpts.map((p) => `<option value="${p}" ${curProv === p ? "selected" : ""}>${p}</option>`).join("")}
                        </select>
                        <input class="sp-input" data-mp-field="model" data-mp-idx="${idx}" value="${esc(m.model || "")}" placeholder="${isCli ? "模型名（如 gemini-helium-high）" : "模型名（如 gemini-2.5-pro / qwen2.5:14b）"}" />
                        <input class="sp-input" data-mp-field="label" data-mp-idx="${idx}" value="${esc(m.label || "")}" placeholder="显示名称" />
                        <input class="sp-input" data-mp-field="api_base" data-mp-idx="${idx}" value="${esc(m.api_base || "")}" placeholder="${isCli ? "本地 CLI 无需填 API Base" : "API Base URL"}" ${isCli ? "disabled" : ""} />
                        <input class="sp-input" type="password" data-mp-field="_newKey" data-mp-idx="${idx}" value="${esc(m._newKey || "")}" placeholder="API Key（走环境变量或本地网关可留空）" />
                        <button type="button" class="studio-btn btn-xs danger-outline" data-mp-remove="${idx}">移出模型池</button>
                      </div>`
                    : ""
                }
              </div>`;
          })
          .join("")
      : state.poolModels.length
        ? `<div class="warn-banner">当前筛选条件下没有匹配的模型。可以清空搜索词，或切换到「全部 (${state.poolModels.length})」查看并勾选本机已发现模型。</div>`
        : `<div class="warn-banner">本机当前未扫描到任何运行中的本地模型网关或 CLI。请先启动 Magpie / Ollama / LM Studio 或安装 Claude / Codex / Gemini CLI 后点击右上角「↻ 刷新扫描」，或点击「+ 手动添加模型」。</div>`;

    // 三层 Agent 推荐列表（按层筛选）
    const filteredRouting = allRouting.filter(
      (r) => state.poolLayerFilter === "all" || r.layer === state.poolLayerFilter
    );
    const grouped = {};
    for (const r of filteredRouting) {
      (grouped[r.group] = grouped[r.group] || []).push(r);
    }
    const liveApplied = data.live_applied || {};
    const liveForRole = (r) => {
      if (r.layer === "deliberation") return (liveApplied.deliberation || {})[r.key] || "";
      if (r.layer === "orchestrator") {
        const byKey = (liveApplied.orchestrator || {})[r.key];
        if (byKey) return byKey;
        if (r.key === "orch::ROLE_DAG_ARCHITECT") return liveApplied.orchestrator_arch || "";
        return liveApplied.orchestrator_qa || "";
      }
      if (r.layer === "execution") return (liveApplied.execution || {})[r.key] || "";
      return "";
    };
    const recsHtml = Object.entries(grouped)
      .map(
        ([grp, rows]) => `
          <div class="rec-group">
            <div class="rec-group-title">${esc(grp)}</div>
            ${rows
              .map((r) => {
                const ovVal = state.poolOverrides[r.key] || "";
                const curLive = liveForRole(r);
                const candBtns = (r.recommendations || [])
                  .map(
                    (c, ci) => `
                      <button type="button" class="rec-cand-btn ${r.model_id === c.model_id ? "active" : ""}"
                        data-mp-pick-role="${esc(r.key)}" data-mp-pick-model="${esc(c.model_id)}"
                        title="${esc(c.reason)}（匹配分 ${c.score}）">
                        ${ci === 0 ? "★ " : ""}${esc(c.label)}${c.adapter === "cli" ? " [CLI]" : ""}
                      </button>`
                  )
                  .join("");
                return `
                  <div class="rec-row">
                    <div>
                      <div class="rec-role-name">${esc(r.label)}</div>
                      <div class="rec-reason">${esc(r.reason || "")}${curLive ? ` · <strong>运行中：${esc(curLive)}</strong>` : ""}</div>
                    </div>
                    <div class="rec-candidates">
                      ${candBtns || `<span class="chip">暂无可推荐本地模型</span>`}
                    </div>
                    <select class="sp-select" data-mp-override="${esc(r.key)}">
                      <option value="" ${!ovVal ? "selected" : ""}>自动推荐（${esc(r.model_label)}）</option>
                      ${allChatModels
                        .map(
                          (m) =>
                            `<option value="${esc(m.id)}" ${ovVal === m.id ? "selected" : ""}>指定：${esc(m.label || m.model || m.runtime)}${m.adapter === "cli" ? " [CLI]" : ""} (${esc(m.source_name || m.provider)})</option>`
                        )
                        .join("")}
                    </select>
                  </div>`;
              })
              .join("")}
          </div>`
      )
      .join("");

    const singleModelBarHtml =
      state.poolStrategy === "single_model"
        ? `<div class="single-model-bar is-active">
            <span class="single-model-label">🎯 指定单模型一键全托管：</span>
            <select id="mp-single-select" class="sp-select" ${!allChatModels.length || state.poolBusy ? "disabled" : ""}>
              ${
                allChatModels.length
                  ? allChatModels
                      .map(
                        (m) =>
                          `<option value="${esc(m.id)}" ${activeSingleId === m.id ? "selected" : ""}>${esc(m.label || m.model || m.runtime)} · ${esc(m.adapter === "cli" ? "本地 CLI" : m.source_name || m.provider)}${m.enabled ? "" : "（未勾选，点击将自动启用）"}</option>`
                      )
                      .join("")
                  : `<option value="">暂无可用模型，请先刷新扫描</option>`
              }
            </select>
            <button type="button" class="studio-btn primary btn-xs" id="mp-apply-single" ${!allChatModels.length || state.poolBusy ? "disabled" : ""}>⚡ 一键全员使用此模型（同步三层）</button>
          </div>`
        : "";

    const dirtyBannerHtml = state.poolDirty
      ? `<div class="dirty-apply-bar">
          <span>当前为 <strong>${esc(activeStratMeta ? activeStratMeta.name : state.poolStrategy)}</strong> 预览，尚未同步到三层服务；可继续调整下方任意岗位，或直接点右侧按钮生效。</span>
          <button type="button" class="studio-btn primary btn-xs" id="mp-apply-inline" ${state.poolBusy ? "disabled" : ""}>✦ 立即应用到三层</button>
        </div>`
      : "";

    root.innerHTML = `
      <div class="panel-inner">
        <div class="panel-header sticky-head">
          <div>
            <h2>动态模型中心 · 三层 Agent 岗位配置</h2>
            <p class="panel-sub">先选策略并在下方直接为 L1 / L2 / L3 岗位指定模型，再点右侧「保存并同步」生效 · 当前已入池 ${enabledChat.length} / 共 ${state.poolModels.length} 个模型</p>
          </div>
          <div class="panel-actions">
            ${state.poolDirty ? `<span class="chip gold">● 待保存</span>` : ""}
            <button type="button" class="studio-btn" id="mp-refresh" ${state.poolBusy ? "disabled" : ""}>${state.poolBusy ? "扫描中…" : "↻ 刷新扫描"}</button>
            <button type="button" class="studio-btn" id="mp-add-manual">+ 手动添加模型</button>
            <button type="button" class="studio-btn primary" id="mp-apply-all" ${state.poolBusy ? "disabled" : ""}>✦ 保存并同步应用到三层</button>
            <button type="button" class="studio-btn" id="mp-close">返回工作台</button>
          </div>
        </div>

        <div class="sp-card gold">
          <div class="sp-card-head">
            <div>
              <span class="sp-card-title">① 选择调度策略 & 直接配置三层岗位模型</span>
              <div class="panel-sub">${esc(activeStratMeta ? activeStratMeta.desc : "点击策略按钮即时重算三层推荐；点击任意岗位胶囊或下拉即可单独指定并立即保存。")}</div>
            </div>
            <div class="panel-actions">${strategyBtns}</div>
          </div>
          ${singleModelBarHtml}
          ${dirtyBannerHtml}
          ${warningsHtml}
          <div class="sp-card-head" style="padding-top:6px; border-top:1px solid var(--border);">
            <div class="layer-filter-tabs">
              <button type="button" class="studio-btn btn-xs ${state.poolLayerFilter === "all" ? "gold-outline" : ""}" data-mp-lfilter="all">全部三层 (${allRouting.length})</button>
              <button type="button" class="studio-btn btn-xs ${state.poolLayerFilter === "deliberation" ? "gold-outline" : ""}" data-mp-lfilter="deliberation">L1 策划构思</button>
              <button type="button" class="studio-btn btn-xs ${state.poolLayerFilter === "orchestrator" ? "gold-outline" : ""}" data-mp-lfilter="orchestrator">L2 编排验收</button>
              <button type="button" class="studio-btn btn-xs ${state.poolLayerFilter === "execution" ? "gold-outline" : ""}" data-mp-lfilter="execution">L3 产出执行</button>
            </div>
            <div class="panel-actions">
              ${overrideCount ? `<button type="button" class="studio-btn btn-xs" id="mp-clear-overrides" ${state.poolBusy ? "disabled" : ""}>恢复自动推荐（清除 ${overrideCount} 项手动指定）</button>` : ""}
              <button type="button" class="studio-btn btn-xs" id="mp-jump-pool">管理候选模型池 (${enabledChat.length}/${state.poolModels.length}) ↓</button>
            </div>
          </div>
          <div class="rec-scroll-box">${recsHtml}</div>
        </div>

        ${renderVisualCraftDetailsHtml(state.poolModelLibrary || data.model_library, state.poolModels, { busy: state.poolBusy || state.poolVisualCraftBusy })}

        <div class="sp-card" id="mp-pool-card">
          <div class="sp-card-head">
            <div>
              <span class="sp-card-title">② 候选模型池（决定哪些模型可参与自动推荐与下拉选择）</span>
              <div class="panel-sub">勾选复选框即可加入/移出多模型候选池；点击「编辑 ▾」修改型号或填 API Key；点击「测通」验证连通性。</div>
            </div>
            <div class="panel-actions">
              <button type="button" class="studio-btn btn-xs gold-outline" id="mp-probe-visible" ${!visibleModels.length || state.poolBusy ? "disabled" : ""}>${state.poolBusy ? "实测中…" : "⚡ 测通当前列表"}</button>
              <button type="button" class="studio-btn btn-xs" id="mp-keep-ok-only" ${!state.poolModels.some((m) => m.probe_status === "fail" && m.enabled) || state.poolBusy ? "disabled" : ""}>停用失败模型</button>
              <button type="button" class="studio-btn btn-xs" id="mp-add-manual-2">+ 手动添加模型</button>
              <button type="button" class="studio-btn btn-xs" id="mp-enable-visible" ${!visibleModels.length ? "disabled" : ""}>勾选当前列表</button>
              <button type="button" class="studio-btn btn-xs" id="mp-disable-visible" ${!visibleModels.length ? "disabled" : ""}>取消当前列表</button>
            </div>
          </div>
          <div class="pool-toolbar">
            <div class="layer-filter-tabs">
              <button type="button" class="studio-btn btn-xs ${activeTab === "enabled" ? "gold-outline" : ""}" data-mp-ftab="enabled">已入池 (${state.poolModels.filter((m) => m.enabled).length})</button>
              <button type="button" class="studio-btn btn-xs ${activeTab === "all" ? "gold-outline" : ""}" data-mp-ftab="all">全部 (${state.poolModels.length})</button>
              <button type="button" class="studio-btn btn-xs ${activeTab === "cli" ? "gold-outline" : ""}" data-mp-ftab="cli">本地 CLI (${cliModels.length})</button>
              <button type="button" class="studio-btn btn-xs ${activeTab === "manual" ? "gold-outline" : ""}" data-mp-ftab="manual">手动添加 (${manualModels.length})</button>
            </div>
            <input id="mp-model-search" class="sp-input pool-search-input" value="${esc(state.poolSearch || "")}" placeholder="搜索模型名 / 厂商 / 来源（共 ${state.poolModels.length} 个）…" />
          </div>
          <div class="model-list scrollable-pool">${modelsHtml}</div>
        </div>

        <div class="sp-card">
          <div class="sp-card-head">
            <span class="sp-card-title">③ 本机模型来源与扫描设置（${enabledChat.length} 可用对话模型 · 其中 ${cliCount} 个本地 CLI · 上次扫描：${esc(discovery.scanned_at || "刚刚")}）</span>
            <div class="sp-inline-form">
              <input id="mp-custom-ep" class="sp-input" placeholder="添加自定义本地反代地址，如 http://127.0.0.1:8045/v1" />
              <button type="button" class="studio-btn btn-xs" id="mp-add-ep">添加并扫描</button>
            </div>
          </div>
          <div class="source-grid">${sourcesHtml}</div>
          <div class="filter-toggle-bar">
            <span class="panel-sub" style="margin:0;">扫描来源（已取消白名单限制，完整扫描本机可用模型）：</span>
            <label class="filter-toggle-item"><input type="checkbox" id="mp-opt-cli" ${state.poolAllowCli ? "checked" : ""} ${state.poolBusy ? "disabled" : ""} /> 包含本地 CLI（如 agy-cli / codex-cli）</label>
            <label class="filter-toggle-item"><input type="checkbox" id="mp-opt-nonmagpie" ${state.poolAllowNonMagpie ? "checked" : ""} ${state.poolBusy ? "disabled" : ""} /> 包含 Ollama / LM Studio / 自定义网关</label>
            <label class="filter-toggle-item"><input type="checkbox" id="mp-opt-exclude-expensive" ${state.poolExcludeExpensive ? "checked" : ""} ${state.poolBusy ? "disabled" : ""} /> 排除高价模型</label>
          </div>
          ${
            state.poolEndpoints.length
              ? `<div style="display:flex; gap:6px; flex-wrap:wrap; align-items:center;">
                  <span class="panel-sub" style="margin:0;">已登记自定义网关：</span>
                  ${state.poolEndpoints
                    .map(
                      (ep, i) =>
                        `<span class="chip">${esc(ep)} <button type="button" data-mp-del-ep="${i}" style="background:none;border:0;color:var(--text-muted);cursor:pointer;">×</button></span>`
                    )
                    .join("")}
                </div>`
              : ""
          }
        </div>
      </div>`;

    root.scrollTop = prevScroll;
    const recBoxEl = root.querySelector(".rec-scroll-box");
    if (recBoxEl) recBoxEl.scrollTop = prevRecScroll;
    const poolBoxEl = root.querySelector(".model-list.scrollable-pool");
    if (poolBoxEl) poolBoxEl.scrollTop = prevPoolScroll;
    if (keepSearchFocus && $("mp-model-search")) {
      const sEl = $("mp-model-search");
      sEl.focus();
      if (prevSelStart !== null && prevSelEnd !== null) {
        try { sEl.setSelectionRange(prevSelStart, prevSelEnd); } catch (_) { /* ignore */ }
      }
    }

    $("mp-close").onclick = () => setOverlay(null);
    const doRefresh = async () => {
      state.poolBusy = true;
      renderModelsPanel();
      try {
        const res = await apiPost("/api/studio/model-pool/refresh", {
          custom_endpoints: state.poolEndpoints,
          allow_cli: state.poolAllowCli,
          exclude_expensive: state.poolExcludeExpensive,
          allow_non_magpie: state.poolAllowNonMagpie,
          project_id: resolveLiveProjectId() || undefined,
        });
        await hydratePoolStateWithLive(res);
        await refreshStudioStatus();
        const cnt = (res.models || []).filter((m) => m.origin === "discovered").length;
        const cliCnt = (res.models || []).filter((m) => m.adapter === "cli").length;
        toast(`扫描完成：发现 ${cnt} 个本机模型（含 ${cliCnt} 个本地 CLI）`, "ok");
      } catch (err) {
        toast(err.message, "err");
      } finally {
        state.poolBusy = false;
        renderModelsPanel();
      }
    };
    $("mp-refresh").onclick = doRefresh;

    if ($("mp-opt-cli")) {
      $("mp-opt-cli").onchange = (e) => {
        state.poolAllowCli = e.target.checked;
        void doRefresh();
      };
    }
    if ($("mp-opt-nonmagpie")) {
      $("mp-opt-nonmagpie").onchange = (e) => {
        state.poolAllowNonMagpie = e.target.checked;
        void doRefresh();
      };
    }
    if ($("mp-opt-exclude-expensive")) {
      $("mp-opt-exclude-expensive").onchange = (e) => {
        state.poolExcludeExpensive = e.target.checked;
        void doRefresh();
      };
    }

    if ($("mp-single-select")) {
      $("mp-single-select").onchange = (e) => {
        state.poolSingleId = e.target.value;
        state.poolDirty = true;
        if (state.poolStrategy === "single_model") {
          void previewPoolRouting();
        }
      };
    }

    if ($("mp-apply-single")) {
      $("mp-apply-single").onclick = () => {
        const chosen = $("mp-single-select")?.value || state.poolSingleId;
        if (!chosen) {
          toast("请先选择一个模型", "err");
          return;
        }
        void applyPoolToAllLayers({ forceSingleModelId: chosen });
      };
    }

    if ($("mp-apply-inline")) {
      $("mp-apply-inline").onclick = () => void applyPoolToAllLayers();
    }

    if ($("mp-clear-overrides")) {
      $("mp-clear-overrides").onclick = async () => {
        state.poolOverrides = {};
        state.poolDirty = true;
        await previewPoolRouting();
        toast("已清除手动指定，下方已恢复策略自动推荐；点击「立即应用到三层」生效", "ok");
      };
    }

    if ($("mp-jump-pool")) {
      $("mp-jump-pool").onclick = () => {
        $("mp-pool-card")?.scrollIntoView({ behavior: "smooth", block: "start" });
      };
    }

    const saveVisualCraft = async (payload, okMsg) => {
      state.poolVisualCraftBusy = true;
      renderModelsPanel();
      try {
        const res = await apiPost("/api/studio/model-library/visual-craft", payload);
        if (res && res.library) {
          state.poolModelLibrary = res.library;
          if (state.poolData) state.poolData.model_library = res.library;
        }
        toast(okMsg, "ok");
      } catch (err) {
        toast(err.message || "保存视觉打磨模型覆写失败", "err");
      } finally {
        state.poolVisualCraftBusy = false;
        renderModelsPanel();
      }
    };

    const vcSaveBtn = $("mp-visual-craft-save");
    if (vcSaveBtn) {
      vcSaveBtn.onclick = () => {
        const selEl = $("mp-visual-craft-select");
        const chosen = selEl ? String(selEl.value || "").trim() : "";
        if (chosen.startsWith("__custom__:")) {
          toast("当前覆写已是已保存配置，未做变更。", "ok");
          return;
        }
        const payload = buildVisualCraftOverridePayload(chosen, state.poolModels);
        const okMsg = chosen
          ? "已保存进阶视觉表现打磨槽位覆写（API Key 保持脱敏隔离）。"
          : "已恢复视觉表现打磨槽位为「跟随高审美档自动路由」。";
        void saveVisualCraft(payload, okMsg);
      };
    }

    const vcClearBtn = $("mp-visual-craft-clear");
    if (vcClearBtn) {
      vcClearBtn.onclick = () => {
        void saveVisualCraft(
          { clear_visual_craft: true },
          "已清除视觉打磨覆写，恢复为「跟随高审美档自动路由」。"
        );
      };
    }

    root.querySelectorAll("[data-mp-use-single]").forEach((btn) => {
      btn.onclick = () => {
        const targetId = btn.dataset.mpUseSingle;
        if (!targetId) return;
        void applyPoolToAllLayers({ forceSingleModelId: targetId });
      };
    });

    const addEpBtn = $("mp-add-ep");
    if (addEpBtn) {
      addEpBtn.onclick = async () => {
        const val = ($("mp-custom-ep")?.value || "").trim();
        if (!val) return;
        if (!state.poolEndpoints.includes(val)) state.poolEndpoints.push(val);
        $("mp-refresh")?.click();
      };
    }

    root.querySelectorAll("[data-mp-del-ep]").forEach((btn) => {
      btn.onclick = () => {
        state.poolEndpoints.splice(Number(btn.dataset.mpDelEp), 1);
        $("mp-refresh")?.click();
      };
    });

    root.querySelectorAll("[data-mp-strategy]").forEach((btn) => {
      btn.onclick = async () => {
        state.poolStrategy = btn.dataset.mpStrategy;
        state.poolDirty = true;
        if (state.poolStrategy === "single_model" && !state.poolSingleId) {
          const first = state.poolModels.find((m) => m.enabled && (m.modality || "chat") === "chat");
          if (first) state.poolSingleId = first.id;
        }
        await previewPoolRouting();
        const stMeta = strategies.find((s) => s.id === state.poolStrategy);
        toast(`已切换预览「${stMeta ? stMeta.name : state.poolStrategy}」，下方三层岗位分配已重算；点击「立即应用到三层」生效`, "ok");
      };
    });

    root.querySelectorAll("[data-mp-lfilter]").forEach((btn) => {
      btn.onclick = () => {
        state.poolLayerFilter = btn.dataset.mpLfilter;
        renderModelsPanel();
      };
    });

    root.querySelectorAll("[data-mp-ftab]").forEach((btn) => {
      btn.onclick = () => {
        state.poolFilterTab = btn.dataset.mpFtab;
        renderModelsPanel();
      };
    });

    if ($("mp-model-search")) {
      $("mp-model-search").oninput = (e) => {
        state.poolSearch = e.target.value;
        renderModelsPanel();
      };
    }

    if ($("mp-probe-visible")) {
      $("mp-probe-visible").onclick = async () => {
        const ids = visibleModels.map(({ m }) => m.id).filter(Boolean);
        if (!ids.length) return;
        state.poolBusy = true;
        renderModelsPanel();
        try {
          const res = await apiPost("/api/studio/model-pool/probe", {
            model_ids: ids,
            disable_failed: false,
            project_id: resolveLiveProjectId() || undefined,
          });
          await hydratePoolStateWithLive(res);
          const sum = res.probe_summary || {};
          toast(`实测完成：通过 ${sum.ok || 0} / 失败 ${sum.fail || 0}（失败模型将在自动推荐中被优先跳过）`, sum.fail ? "warn" : "ok");
        } catch (err) {
          toast(`批量测通失败：${err.message}`, "err");
        } finally {
          state.poolBusy = false;
          renderModelsPanel();
        }
      };
    }

    if ($("mp-keep-ok-only")) {
      $("mp-keep-ok-only").onclick = () => {
        let count = 0;
        for (const m of state.poolModels) {
          if (m.enabled && m.probe_status === "fail") {
            m.enabled = false;
            count += 1;
          }
        }
        state.poolDirty = true;
        void previewPoolRouting();
        toast(`已取消勾选 ${count} 个实测失败的模型；点击「立即应用到三层」生效`, "ok");
      };
    }

    if ($("mp-enable-visible")) {
      $("mp-enable-visible").onclick = () => {
        for (const { idx } of visibleModels) state.poolModels[idx].enabled = true;
        state.poolDirty = true;
        void previewPoolRouting();
      };
    }

    if ($("mp-disable-visible")) {
      $("mp-disable-visible").onclick = () => {
        for (const { idx } of visibleModels) state.poolModels[idx].enabled = false;
        state.poolDirty = true;
        void previewPoolRouting();
      };
    }

    const addManualModel = () => {
      state.poolModels.unshift({
        id: `manual::${Date.now()}`,
        label: "自定义模型",
        adapter: "api",
        provider: "openai",
        runtime: "codex-cli",
        model: "",
        api_base: defaultBaseFor("openai"),
        api_key_env: defaultEnvFor("openai"),
        vendor: "custom",
        modality: "chat",
        tags: ["fast", "creative"],
        free_priority: false,
        enabled: true,
        origin: "manual",
        source_kind: "manual",
        source_name: "手动添加",
        available: true,
        _expanded: true,
        _newKey: "",
        _testing: false,
        _testRes: null,
      });
      state.poolFilterTab = "manual";
      state.poolSearch = "";
      state.poolDirty = true;
      renderModelsPanel();
      $("mp-pool-card")?.scrollIntoView({ behavior: "smooth", block: "start" });
    };
    $("mp-add-manual").onclick = addManualModel;
    if ($("mp-add-manual-2")) $("mp-add-manual-2").onclick = addManualModel;

    root.querySelectorAll("[data-mp-toggle]").forEach((cb) => {
      cb.onchange = () => {
        state.poolModels[Number(cb.dataset.mpToggle)].enabled = cb.checked;
        state.poolDirty = true;
        void previewPoolRouting();
      };
    });

    root.querySelectorAll("[data-mp-expand]").forEach((btn) => {
      btn.onclick = () => {
        const i = Number(btn.dataset.mpExpand);
        state.poolModels[i]._expanded = !state.poolModels[i]._expanded;
        renderModelsPanel();
      };
    });

    root.querySelectorAll("[data-mp-remove]").forEach((btn) => {
      btn.onclick = () => {
        state.poolModels.splice(Number(btn.dataset.mpRemove), 1);
        state.poolDirty = true;
        renderModelsPanel();
      };
    });

    root.querySelectorAll("[data-mp-field]").forEach((el) => {
      const i = Number(el.dataset.mpIdx);
      const field = el.dataset.mpField;
      const onChange = () => {
        state.poolDirty = true;
        if (field === "adapter") {
          const m = state.poolModels[i];
          const prevProvider = m.adapter === "cli" ? m.runtime || m.provider : m.provider;
          const nextP = el.value === "cli" ? "agy-cli" : "openai";
          const patch = resolveProviderSwitch({
            prevProvider,
            nextProvider: nextP,
            apiBase: m.api_base,
            apiKeyEnv: m.api_key_env,
            isCli: el.value === "cli",
          });
          m.adapter = el.value;
          m.provider = nextP;
          m.runtime = nextP;
          m.api_key_env = patch.api_key_env;
          m.api_base = patch.api_base;
          renderModelsPanel();
        } else if (field === "provider") {
          const m = state.poolModels[i];
          const prevProvider = m.adapter === "cli" ? m.runtime || m.provider : m.provider;
          const patch = resolveProviderSwitch({
            prevProvider,
            nextProvider: el.value,
            apiBase: m.api_base,
            apiKeyEnv: m.api_key_env,
            isCli: m.adapter === "cli",
          });
          m.provider = el.value;
          if (m.adapter === "cli") {
            m.runtime = el.value;
          }
          m.api_base = patch.api_base;
          m.api_key_env = patch.api_key_env;
          renderModelsPanel();
        } else {
          state.poolModels[i][field] = el.value;
        }
      };
      el.addEventListener(el.tagName === "SELECT" ? "change" : "input", onChange);
    });

    root.querySelectorAll("[data-mp-test]").forEach((btn) => {
      btn.onclick = async () => {
        const i = Number(btn.dataset.mpTest);
        const m = state.poolModels[i];
        m._testing = true;
        m._testRes = null;
        renderModelsPanel();
        try {
          m._testRes = await apiPost("/api/studio/model-pool/test", {
            adapter: m.adapter,
            provider: m.provider,
            runtime: m.runtime,
            model: (m.model || "").trim() || "default",
            api_base: m.api_base || "",
            api_key_env: m.api_key_env || defaultEnvFor(m.provider),
            project_id: resolveLiveProjectId() || undefined,
            ...(m._newKey ? { api_key: m._newKey } : {}),
          });
          m.probe_status = m._testRes.ok ? "ok" : "fail";
          m.probe_latency_sec = m._testRes.latency_sec ?? null;
          m.probe_error = m._testRes.ok ? "" : (m._testRes.error_message || "");
        } catch (err) {
          m._testRes = { ok: false, error_message: err.message };
        } finally {
          m._testing = false;
          renderModelsPanel();
        }
      };
    });

    root.querySelectorAll("[data-mp-pick-role]").forEach((btn) => {
      btn.onclick = () => {
        const mid = btn.dataset.mpPickModel;
        const hit = state.poolModels.find((m) => m.id === mid);
        if (hit && !hit.enabled) hit.enabled = true;
        state.poolOverrides[btn.dataset.mpPickRole] = mid;
        void applyPoolToAllLayers();
      };
    });

    root.querySelectorAll("[data-mp-override]").forEach((sel) => {
      sel.onchange = () => {
        const rk = sel.dataset.mpOverride;
        if (sel.value) {
          const hit = state.poolModels.find((m) => m.id === sel.value);
          if (hit && !hit.enabled) hit.enabled = true;
          state.poolOverrides[rk] = sel.value;
        } else {
          delete state.poolOverrides[rk];
        }
        void applyPoolToAllLayers();
      };
    });

    $("mp-apply-all").onclick = () => {
      void applyPoolToAllLayers();
    };
  }

  /* ==========================================================================
     游戏引擎插件管理面板（热扫描、启停、默认引擎切换、一键生成外部插件脚手架）
     ========================================================================== */
  async function openPluginsPanel({ reload = false } = {}) {
    setOverlay("plugins");
    const root = $("panel-plugins");
    if (!state.pluginData || reload) {
      root.innerHTML = `<div class="panel-inner"><div class="sp-card"><p class="panel-sub">正在扫描游戏引擎插件与本机引擎工具链…</p></div></div>`;
      try {
        state.pluginData = reload
          ? await apiPost("/api/studio/engine-plugins/reload", {})
          : await apiGet("/api/studio/engine-plugins?probe=1");
        await refreshStudioStatus();
      } catch (err) {
        root.innerHTML = `<div class="panel-inner"><div class="err-banner">加载引擎插件失败：${esc(err.message)}</div></div>`;
        return;
      }
    }
    renderPluginsPanel();
  }

  function renderPluginsPanel() {
    const root = $("panel-plugins");
    const data = state.pluginData || { plugins: [], load_errors: [], plugin_dirs: [] };
    const plugins = data.plugins || [];
    const loadErrors = data.load_errors || [];

    const cardsHtml = plugins
      .map((p) => {
        const m = p.manifest || {};
        const env = p.environment || {};
        const caps = m.capabilities || {};
        const mcpRequired = m.mcp_required === true || env.mcp_required === true;
        const engineDetected = env.detected === true || Boolean(env.executable_path);
        const mcpConnected = Boolean(env.mcp_installed && env.mcp_server_running && env.mcp_editor_connected);
        const mcpSummary = !env.mcp_installed
          ? "未安装 / 未检测到（无法控制 Godot；本插件不会代替用户安装或配置 MCP）"
          : !env.mcp_server_running
            ? "已安装但 MCP 服务未运行（请在 Godot 编辑器中启用 Godot AI 插件）"
            : !env.mcp_editor_connected
              ? "MCP 服务运行中，但当前未连接 Godot 编辑器（请用已安装并启用 Godot AI 插件的项目打开 Godot）"
              : `已连接 ${Number(env.mcp_sessions || 0)} 个 Godot 编辑器会话，可通过 MCP 控制 Godot`;
        const engineHtml = mcpRequired
          ? `<div class="plugin-env-box">
              <span class="status-dot ${engineDetected ? "ok" : "warn"}"></span>
              <strong>Godot 4 引擎</strong>：${engineDetected ? `已检测到 ${esc(env.version || "")} (<code>${esc(env.executable_path)}</code>)` : "未检测到（请安装 Godot 4 或设置 GODOT_BIN）"}
            </div>
            <div class="plugin-env-box">
              <span class="status-dot ${mcpConnected ? "ok" : "warn"}"></span>
              <strong>Godot AI MCP 插件（必需）</strong>：${esc(mcpSummary)}${env.mcp_endpoint ? ` · <code>${esc(env.mcp_endpoint)}</code>` : ""}
              <div style="margin-top:4px; color:var(--text-sub); font-size:12px; line-height:1.5;">${esc(env.mcp_note || m.mcp_note || "Godot 插件必须经用户自行安装的 Godot AI MCP 插件才能控制 Godot 编辑器。")}</div>
            </div>`
          : `<div class="plugin-env-box">
              <span class="status-dot ${env.detected ? "ok" : "warn"}"></span>
              <strong>${esc(env.tool_name || m.engine_family || "引擎环境")}</strong>：
              ${env.detected ? `已检测到本机工具链 ${esc(env.version || "")} (<code>${esc(env.executable_path)}</code>)` : `未检测到本机 CLI（${esc(env.install_hint || env.notes || "仅使用代码/资产模板生成")}）`}
            </div>`;
        return `
          <article class="plugin-card ${p.is_default ? "is-default" : ""}">
            <div class="sp-card-head">
              <div>
                <div class="sp-card-title">${esc(m.name || p.plugin_id)}</div>
                <div class="panel-sub" style="font-family:var(--font-mono);">${esc(p.plugin_id)} · v${esc(m.version || "0.1.0")} · ${esc(m.author || "community")}</div>
              </div>
              <div style="display:flex; gap:6px; align-items:center;">
                ${p.is_default ? `<span class="chip gold">当前技术栈</span>` : ""}
                <span class="chip ${p.source === "builtin" ? "ok" : "cli"}">${p.source === "builtin" ? "内置参考" : "外部插件"}</span>
              </div>
            </div>
            <p style="font-size:12.5px; color:var(--text-sub); line-height:1.55;">${esc(m.description || "无描述")}</p>
            <div class="plugin-meta-line">
              <span class="chip">平台: ${esc(m.default_platform)}</span>
              <span class="chip">语言: ${esc(m.default_language)}</span>
              <span class="chip">渲染: ${esc(m.default_render)}</span>
              ${(caps.dimensions || []).map((d) => `<span class="chip">${esc(d.toUpperCase())}</span>`).join("")}
              ${caps.headless_replay ? `<span class="chip ok">支持无头回放</span>` : ""}
              ${caps.auto_build ? `<span class="chip ok">支持自动构建</span>` : ""}
              ${mcpRequired ? `<span class="chip ok">经 Godot AI MCP 控制</span><span class="chip">不代装 MCP</span>` : ""}
            </div>
            ${engineHtml}
            <div class="panel-sub" style="margin:2px 0 0;">
              状态：${p.enabled ? (p.is_default ? "已启用 · 当前自动选用的技术栈（新项目未指定引擎时直接使用它开始制作）" : "已启用 · 可在需要时点击「设为当前技术栈」切换") : "未启用 · 启用后系统会自动选用该技术栈"}
            </div>
            <div class="panel-actions" style="justify-content:flex-end;">
              ${
                !p.is_default && p.enabled
                  ? `<button type="button" class="studio-btn btn-xs gold-outline" data-ep-default="${esc(p.plugin_id)}">设为当前技术栈</button>`
                  : ""
              }
              ${
                p.plugin_id !== "web-canvas-ts"
                  ? `<button type="button" class="studio-btn btn-xs" data-ep-toggle="${esc(p.plugin_id)}" data-ep-next="${p.enabled ? "0" : "1"}">${p.enabled ? "停用插件" : "启用并选用"}</button>`
                  : ""
              }
            </div>
          </article>`;
      })
      .join("");

    const errHtml = loadErrors.length
      ? `<div class="err-banner"><strong>检测到 ${loadErrors.length} 个损坏的外部插件（已自动隔离，不影响系统运行）：</strong><br/>${loadErrors
          .map((e) => `• <code>${esc(e.folder || e.location)}</code>：${esc(e.error)}`)
          .join("<br/>")}</div>`
      : "";

    const scaffoldHtml = state.scaffoldOpen
      ? `<div class="sp-card gold">
          <div class="sp-card-head">
            <span class="sp-card-title">生成外部游戏引擎插件脚手架（写入 plugins/engines/&lt;plugin_id&gt;/）</span>
            <button type="button" class="studio-btn btn-xs" id="ep-scaffold-cancel">收起</button>
          </div>
          <div class="scaffold-grid">
            <div class="scaffold-field"><label>插件 ID（小写字母/数字/连字符）</label><input id="sc-id" class="sp-input" placeholder="例如 godot4-2d 或 unity-urp" /></div>
            <div class="scaffold-field"><label>显示名称</label><input id="sc-name" class="sp-input" placeholder="例如 Godot 4 (2D / GDScript)" /></div>
            <div class="scaffold-field"><label>引擎家族</label><input id="sc-family" class="sp-input" placeholder="godot / unity / unreal / cocos" value="godot" /></div>
            <div class="scaffold-field"><label>默认目标平台</label><input id="sc-platform" class="sp-input" value="desktop" /></div>
            <div class="scaffold-field"><label>开发语言</label><input id="sc-lang" class="sp-input" value="gdscript" /></div>
            <div class="scaffold-field"><label>渲染后端</label><input id="sc-render" class="sp-input" value="godot_2d" /></div>
          </div>
          <div class="panel-actions" style="justify-content:flex-end;">
            <button type="button" class="studio-btn primary" id="ep-scaffold-submit" ${state.pluginBusy ? "disabled" : ""}>生成插件目录并立即热加载</button>
          </div>
        </div>`
      : "";

    root.innerHTML = `
      <div class="panel-inner">
        <div class="panel-header">
          <div>
            <h2>游戏引擎插件模块（可扩展热插拔架构）</h2>
            <p class="panel-sub">引擎插件是<strong>执行层的引擎适配器</strong>。其中 Godot 插件用于让本系统控制 Godot 软件，<strong>必须经用户自行安装并启用的 Godot AI MCP 插件（addons/godot_ai）才能操作 Godot 编辑器</strong>：本平台不会代为安装、启用或配置 MCP；未安装或未连接编辑器时面板会如实显示为不可操作。其他开发者只需将具体引擎插件放入 <code>plugins/engines/&lt;plugin-id&gt;/</code>（包含 <code>plugin.yaml</code> 与 <code>plugin.py</code>），点击刷新即可接入。<strong>启用任一引擎插件后，系统会自动把它设为当前技术栈</strong>。开发文档：<code>${esc(data.sdk_doc || "docs/ENGINE_PLUGIN_SDK.md")}</code></p>
          </div>
          <div class="panel-actions">
            <button type="button" class="studio-btn" id="ep-reload" ${state.pluginBusy ? "disabled" : ""}>↻ 刷新扫描插件</button>
            <button type="button" class="studio-btn gold-outline" id="ep-toggle-scaffold">+ 生成插件脚手架</button>
            <button type="button" class="studio-btn" id="ep-close">返回工作台</button>
          </div>
        </div>

        ${errHtml}
        ${scaffoldHtml}

        <div class="sp-card">
          <div class="sp-card-head">
            <span class="sp-card-title">已注册游戏引擎插件（${plugins.length}）</span>
            <span class="panel-sub" style="margin:0;">扫描目录：<code>${esc((data.plugin_dirs || []).join(" ; "))}</code></span>
          </div>
          <div class="plugin-grid">${cardsHtml}</div>
        </div>
      </div>`;

    $("ep-close").onclick = () => setOverlay(null);
    $("ep-toggle-scaffold").onclick = () => {
      state.scaffoldOpen = !state.scaffoldOpen;
      renderPluginsPanel();
    };
    const cancelBtn = $("ep-scaffold-cancel");
    if (cancelBtn) {
      cancelBtn.onclick = () => {
        state.scaffoldOpen = false;
        renderPluginsPanel();
      };
    }

    const notifyFramesPluginsChanged = () => {
      postToFrame("frame-orchestrator", { type: "studio:plugins-updated" });
      postToFrame("frame-deliberation", { type: "studio:plugins-updated" });
    };

    $("ep-reload").onclick = async () => {
      state.pluginBusy = true;
      renderPluginsPanel();
      try {
        state.pluginData = await apiPost("/api/studio/engine-plugins/reload", {});
        await refreshStudioStatus();
        notifyFramesPluginsChanged();
        toast(`插件扫描完成：当前共 ${(state.pluginData.plugins || []).length} 个引擎插件`, "ok");
      } catch (err) {
        toast(err.message, "err");
      } finally {
        state.pluginBusy = false;
        renderPluginsPanel();
      }
    };

    const submitSc = $("ep-scaffold-submit");
    if (submitSc) {
      submitSc.onclick = async () => {
        // 先快照全部未受控表单字段，再触发 renderPluginsPanel()，避免重渲染清空用户输入
        const pid = ($("sc-id")?.value || "").trim();
        if (!pid) {
          toast("请先填写插件 ID（如 godot4-2d）", "err");
          return;
        }
        const scaffoldPayload = {
          plugin_id: pid,
          name: ($("sc-name")?.value || "").trim(),
          engine_family: ($("sc-family")?.value || "custom").trim(),
          default_platform: ($("sc-platform")?.value || "desktop").trim(),
          default_language: ($("sc-lang")?.value || "gdscript").trim(),
          default_render: ($("sc-render")?.value || "2d").trim(),
        };
        state.pluginBusy = true;
        renderPluginsPanel();
        try {
          const res = await apiPost("/api/studio/engine-plugins/scaffold", scaffoldPayload);
          state.pluginData = res.snapshot;
          state.scaffoldOpen = false;
          await refreshStudioStatus();
          notifyFramesPluginsChanged();
          toast(`已生成并热加载插件 ${res.plugin_id}`, "ok");
        } catch (err) {
          toast(err.message, "err");
        } finally {
          state.pluginBusy = false;
          renderPluginsPanel();
        }
      };
    }

    root.querySelectorAll("[data-ep-default]").forEach((btn) => {
      btn.onclick = async () => {
        try {
          state.pluginData = await apiPost("/api/studio/engine-plugins/configure", {
            action: "set_default",
            plugin_id: btn.dataset.epDefault,
          });
          await refreshStudioStatus();
          notifyFramesPluginsChanged();
          toast(`已将 ${btn.dataset.epDefault} 设为当前游戏技术栈`, "ok");
          renderPluginsPanel();
        } catch (err) {
          toast(err.message, "err");
        }
      };
    });

    root.querySelectorAll("[data-ep-toggle]").forEach((btn) => {
      btn.onclick = async () => {
        try {
          const enabling = btn.dataset.epNext === "1";
          state.pluginData = await apiPost("/api/studio/engine-plugins/configure", {
            action: "set_enabled",
            plugin_id: btn.dataset.epToggle,
            enabled: enabling,
          });
          await refreshStudioStatus();
          notifyFramesPluginsChanged();
          toast(enabling ? `已启用并自动选用 ${btn.dataset.epToggle} 技术栈，新项目将直接用它开始制作` : `已停用 ${btn.dataset.epToggle}`, "ok");
          renderPluginsPanel();
        } catch (err) {
          toast(err.message, "err");
        }
      };
    });
  }

  function bindEvents() {
    $("btn-layer-delib").addEventListener("click", () => switchLayer("deliberation"));
    $("btn-layer-orch").addEventListener("click", () => switchLayer("orchestrator"));
    $("btn-layer-exec").addEventListener("click", () => switchLayer("execution"));

    $("btn-bridge-push").addEventListener("click", async () => {
      const btn = $("btn-bridge-push");
      const pid = btn.dataset.pushProject;
      if (!pid) {
        switchLayer(state.activeLayer === "deliberation" ? "orchestrator" : "deliberation");
        return;
      }
      await pushProjectToOrchestrator(pid, btn.dataset.pushDir || "", { autoStart: true });
    });

    $("studio-active-project").addEventListener("click", (e) => {
      e.stopPropagation();
      setLinksOpen(!state.linksOpen);
    });
    $("btn-links-toggle").addEventListener("click", (e) => {
      e.stopPropagation();
      setLinksOpen(!state.linksOpen);
    });
    $("btn-links-refresh").addEventListener("click", () => refreshStudioStatus());
    const popNewBtn = $("btn-popover-new-project");
    if (popNewBtn) {
      popNewBtn.addEventListener("click", () => {
        setLinksOpen(false);
        switchLayer("deliberation");
        postToFrame("frame-deliberation", { type: "studio:new-project" });
      });
    }
    const linksListEl = $("links-list");
    if (linksListEl) {
      linksListEl.addEventListener("click", (ev) => {
        const target = ev?.target;
        const btn =
          target && typeof target.closest === "function"
            ? target.closest("[data-project-delete]")
            : target && (target.dataset?.projectDelete || target.getAttribute?.("data-project-delete"))
              ? target
              : null;
        if (!btn) return;
        if (ev && typeof ev.stopPropagation === "function") ev.stopPropagation();
        if (btn.disabled) return;
        const pid = btn.dataset?.projectDelete || btn.getAttribute?.("data-project-delete") || "";
        const pname = btn.dataset?.projectName || btn.getAttribute?.("data-project-name") || "";
        if (!pid) return;
        void deleteProject(pid, { projectName: pname, triggerBtn: btn });
      });
    }

    $("btn-studio-models").addEventListener("click", () => {
      if (state.activeOverlay === "models") {
        setOverlay(null);
      } else {
        openModelsPanel({ refresh: false });
      }
    });

    $("btn-studio-plugins").addEventListener("click", () => {
      if (state.activeOverlay === "plugins") {
        setOverlay(null);
      } else {
        openPluginsPanel({ reload: false });
      }
    });

    document.addEventListener("click", (e) => {
      if (!state.linksOpen) return;
      const wrap = document.querySelector(".links-wrap");
      const pill = $("studio-active-project");
      if (wrap && !wrap.contains(e.target) && !(pill && pill.contains(e.target))) setLinksOpen(false);
    });
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") {
        if (state.linksOpen) setLinksOpen(false);
        else if (state.activeOverlay) setOverlay(null);
      }
    });

    $("frame-deliberation").addEventListener("load", () => {
      if (state.activeProjectId) {
        postToFrame("frame-deliberation", { type: "studio:select-project", project_id: state.activeProjectId, source_layer: "studio" });
      }
      postToFrame("frame-deliberation", { type: "studio:layer-active", layer: "deliberation", active: state.activeLayer === "deliberation" });
      postToFrame("frame-deliberation", { type: "studio:request-state" });
    });
    $("frame-orchestrator").addEventListener("load", () => {
      if (state.activeProjectId) {
        postToFrame("frame-orchestrator", { type: "studio:select-project", project_id: state.activeProjectId, source_layer: "studio" });
      }
      postToFrame("frame-orchestrator", { type: "studio:layer-active", layer: "orchestrator", active: state.activeLayer === "orchestrator" });
      postToFrame("frame-orchestrator", { type: "studio:request-state" });
    });
    $("frame-execution").addEventListener("load", () => {
      if (state.activeProjectId) {
        postToFrame("frame-execution", { type: "studio:select-project", project_id: state.activeProjectId, source_layer: "studio" });
      }
      postToFrame("frame-execution", { type: "studio:layer-active", layer: "execution", active: state.activeLayer === "execution" });
      postToFrame("frame-execution", { type: "studio:request-state" });
    });

    window.addEventListener("message", async (ev) => {
      if (ev.origin !== window.location.origin) return;
      const msg = ev.data || {};
      if (msg.type === "studio:l1-state") {
        state.l1 = msg;
        if (
          msg.project_id &&
          (msg.user_selected === true ||
            !state.activeProjectId ||
            (state.activeLayer === "deliberation" && msg.project_id !== state.activeProjectId && msg.from_studio !== true))
        ) {
          setActiveProject(msg.project_id, { sourceLayer: "deliberation", broadcast: true, persist: true });
        }
        await refreshStudioStatus();
        refreshActiveProjectEvidence(false);
      } else if (msg.type === "studio:l2-state") {
        state.l2 = msg;
        if (msg.project_id && (msg.user_selected === true || !state.activeProjectId)) {
          setActiveProject(msg.project_id, { sourceLayer: "orchestrator", broadcast: true, persist: true });
        }
        await refreshStudioStatus();
        refreshActiveProjectEvidence(false);
      } else if (msg.type === "studio:l3-state") {
        state.l3 = msg;
        if (msg.project_id && (msg.user_selected === true || !state.activeProjectId)) {
          setActiveProject(msg.project_id, { sourceLayer: "execution", broadcast: true, persist: true });
        }
        renderHeader();
        refreshActiveProjectEvidence(false);
        renderVerificationBanner();
      } else if (msg.type === "studio:pushed-to-orchestrator") {
        if (msg.project_id) {
          setActiveProject(msg.project_id, { sourceLayer: "deliberation", broadcast: false, persist: true });
        }
        await refreshStudioStatus();
        switchLayer("orchestrator", { projectId: msg.project_id });
        const disp = (msg.dispatched_groups || []).length ? ` · 已派发 ${msg.dispatched_groups.join("、")}` : "";
        const blockers = Array.isArray(msg.dispatch_blockers)
          ? msg.dispatch_blockers
              .map((b) => (typeof b === "string" ? b : (b?.message || b?.reason || b?.code || JSON.stringify(b))))
              .filter(Boolean)
          : (msg.dispatch_blockers && typeof msg.dispatch_blockers === "object"
              ? Object.entries(msg.dispatch_blockers).map(([k, v]) => `${k}: ${typeof v === "string" ? v : (v?.message || JSON.stringify(v))}`)
              : []);
        if (msg.l3_loaded === false && msg.l3_configured !== false) {
          toast(
            `已送入第二层（${msg.spec_version || ""}），但执行层尚未加载该项目：${msg.l3_error || "执行层尚未加载该项目"}`,
            "err"
          );
        } else if (msg.scenario_approval_required) {
          const blkText = blockers.length ? `（阻塞项：${blockers.slice(0, 2).join("；")}）` : "";
          toast(
            `已送入第二层（${msg.spec_version || ""}），需先在制作排程完成 G2 验收场景审批后才会开始生产${blkText}`,
            "warn"
          );
        } else if (blockers.length > 0) {
          toast(`已送入第二层（${msg.spec_version || ""}），但派发受阻：${blockers.slice(0, 3).join("；")}`, "warn");
        } else if (msg.dispatch_job_id) {
          toast(`已提交编排派发任务（${String(msg.dispatch_job_id).slice(0, 8)}），正在后台准备...`, "ok");
        } else {
          toast(
            msg.auto_started
              ? `已送入制作并启动编排（${msg.spec_version}${disp}）`
              : `已送入制作排程（${msg.spec_version}）`,
            "ok"
          );
        }
      } else if (msg.type === "studio:cr-to-deliberation") {
        await refreshStudioStatus();
        switchLayer("deliberation");
        postToFrame("frame-deliberation", {
          type: "studio:open-delta-rfc",
          project_id: msg.project_id,
          submitted: Boolean(msg.submitted),
          prefill: msg.prefill_rfc || msg.change_request || null,
          change_request: msg.change_request || null,
        });
        toast(
          msg.submitted ? "修改需求已同步回策划方案，请确认新版定稿" : "修改需求已转入策划构思页",
          "ok"
        );
      } else if (msg.type === "studio:l2-started-execution") {
        const pid = String(msg.project_id || state.activeProjectId || "").trim();
        if (pid && msg.job_id) {
          setOptimisticBusy(pid, String(msg.label || "并行推进"), { jobId: String(msg.job_id) });
          startStudioJobPoller(pid, String(msg.job_id), String(msg.label || "并行推进"));
        }
        postToFrame("frame-execution", { type: "studio:refresh-execution" });
        void pollActiveProjectLive();
      } else if (msg.type === "studio:open-cr-modal") {
        dismissAttentionModal();
        switchLayer("orchestrator", { projectId: msg.project_id || null });
        setTimeout(() => {
          postToFrame("frame-orchestrator", {
            type: "studio:open-cr-modal",
            project_id: msg.project_id || state.activeProjectId || "",
            group_id: msg.group_id || "",
            prefill: msg.prefill || null,
          });
        }, 80);
      } else if (msg.type === "studio:switch-layer") {
        const gid = String(msg.group_id || msg.groupId || msg.group || "").trim();
        const tid = String(msg.task_id || msg.taskId || "").trim();
        const rid = String(msg.req_id || msg.reqId || "").trim();
        if (msg.layer === "orchestrator" || msg.layer === "execution") {
          dismissAttentionModal();
        }
        switchLayer(msg.layer, { projectId: msg.project_id || null, groupId: gid, taskId: tid, reqId: rid });
      } else if (msg.type === "studio:focus-group") {
        const gid = String(msg.group_id || msg.groupId || msg.group || "").trim();
        if (gid) {
          dismissAttentionModal();
          if (state.activeLayer === "execution") {
            postToFrame("frame-execution", { type: "studio:focus-group", group_id: gid });
          } else {
            switchLayer("execution", { projectId: msg.project_id || null, groupId: gid });
          }
        }
      } else if (msg.type === "studio:open-models") {
        openModelsPanel({ refresh: false });
      } else if (msg.type === "studio:open-plugins") {
        openPluginsPanel({ reload: false });
      }
    });
  }

  // ============================================================================
  // 跨三层常驻实时状态条（2/3层完全一致）+ 任务停下即弹出全局处理大弹窗
  // ============================================================================
  const ATTN_DISMISS_STORAGE_KEY = "rjgc_studio_attn_dismissed_v1";
  const DISC_ZH = { tech: "基础工程", system: "程序", narrative: "叙事", art: "美术", audio: "音频" };

  function readDismissedAttnKey() {
    try {
      return typeof window !== "undefined" && window.sessionStorage
        ? window.sessionStorage.getItem(ATTN_DISMISS_STORAGE_KEY) || ""
        : state.attentionDismissedKey || "";
    } catch (_) {
      return state.attentionDismissedKey || "";
    }
  }

  function writeDismissedAttnKey(val) {
    state.attentionDismissedKey = val || "";
    try {
      if (typeof window !== "undefined" && window.sessionStorage) {
        if (val) window.sessionStorage.setItem(ATTN_DISMISS_STORAGE_KEY, val);
        else window.sessionStorage.removeItem(ATTN_DISMISS_STORAGE_KEY);
      }
    } catch (_) { /* ignore */ }
  }

  function dismissAttentionModal() {
    const b = buildAttentionBundle();
    if (b && b.key) writeDismissedAttnKey(b.key);
    state.attentionOpen = false;
    renderAttentionModal();
  }

  function resolveLiveProjectId() {
    if (state.activeProjectId) return state.activeProjectId;
    const links = state.studioStatus?.links || [];
    const withL2 = links.find((x) => x && x.l2_state) || links[0];
    return withL2 ? withL2.project_id : "";
  }

  function _attnArtifactUrl(pid, groupId, taskId, relPath, version) {
    const qs = new URLSearchParams({ group_id: groupId, task_id: taskId, path: relPath });
    if (version != null) qs.set("version", String(version));
    return `/execution/api/projects/${encodeURIComponent(pid)}/execution/artifact-file?${qs.toString()}`;
  }

  function buildAttentionBundle() {
    const pid = resolveLiveProjectId();
    if (!pid) return { pid: "", items: [], key: "", urgent: false };
    const ls = state.liveStatus && state.liveStatus.project_id === pid ? state.liveStatus : null;
    const link = (state.studioStatus?.links || []).find((x) => x && x.project_id === pid) || null;
    const items = [];

    // 1) 最高优先级：L3 停在 PENDING_GOD 的人工审美审核（美术/音频）
    for (const r of ls?.pending_reviews || []) {
      items.push({
        kind: "human_review",
        id: `rev:${r.group_id}:${r.task_id}:v${r.version || 0}`,
        priority: 1,
        data: r,
      });
    }

    // 1b) 最高优先级：L3 停在 WAITING_DISPOSITION 的人工裁决项
    for (const wd of ls?.waiting_dispositions || []) {
      items.push({
        kind: "waiting_disposition",
        id: `wd:${wd.group_id}:${wd.task_id}:${wd.block_id || wd.kind || ""}`,
        priority: 1,
        data: wd,
      });
    }

    // 2) L2 关键关口（G1 选技术栈 / G4 封版 / BLOCKED / QA_FAILED / 其他待确认抽检或决策项）
    if (link?.l2_state === "AWAITING_TECH_CONFIRM") {
      items.push({ kind: "l2_gate", id: `gate:G1:${pid}`, priority: 2, gate: "G1", title: "请确认游戏技术栈（HTML5 Web / Godot 4）" });
    } else if (link?.l2_state === "AWAITING_RELEASE") {
      items.push({ kind: "l2_gate", id: `gate:G4:${pid}`, priority: 2, gate: "G4", title: "终检已就绪，请确认是否封版发布" });
    } else if (link?.l2_state === "BLOCKED") {
      items.push({
        kind: "l2_blocked",
        id: `blocked:${pid}`,
        priority: 2,
        title: "制作排程已阻断（BLOCKED）：返工收敛耗尽或前置阻塞，需要人工处置后恢复",
      });
    } else if (Number(link?.l2_pending_gates || 0) > 0) {
      items.push({
        kind: "l2_gate",
        id: `gate:G2:${pid}:${link.l2_pending_gates}`,
        priority: 2,
        gate: "G2",
        title: `制作排程有 ${link.l2_pending_gates} 项待确认/抽检放行，放行后即可解锁下一波`,
      });
    }

    // 2b) 预算锁死告警（消费 /live-status capacity.budget）
    const budgetObj = ls?.capacity?.budget && typeof ls.capacity.budget === "object" ? ls.capacity.budget : null;
    if (budgetObj?.blocked) {
      items.push({
        kind: "budget_blocked",
        id: `budget:${pid}:${String(budgetObj.reason || "").slice(0, 40)}`,
        priority: 2,
        data: budgetObj,
      });
    }

    // 2c) QA-FINAL 终检失败 / 待总验收（消费 /live-status integration.qa_final）
    const integObj = ls?.integration && typeof ls.integration === "object" ? ls.integration : null;
    const qaFinalObj = integObj?.qa_final && typeof integObj.qa_final === "object" ? integObj.qa_final : null;
    const qaBlockers = Array.isArray(qaFinalObj?.blocking_reasons) ? qaFinalObj.blocking_reasons.filter(Boolean) : [];
    const qaReleaseBlockers = Array.isArray(qaFinalObj?.release_blockers) ? qaFinalObj.release_blockers.filter(Boolean) : [];
    const qaL2Err = qaFinalObj?.l2_error ? String(qaFinalObj.l2_error) : "";
    const qaGateErr = qaFinalObj?.release_gate_error ? String(qaFinalObj.release_gate_error) : "";
    const qaFindings = Array.isArray(qaFinalObj?.l2_findings)
      ? qaFinalObj.l2_findings.filter((f) => f && typeof f === "object")
      : [];
    const qaSuggestedGroups = Array.isArray(qaFinalObj?.suggested_reject_groups) && qaFinalObj.suggested_reject_groups.length
      ? Array.from(new Set(qaFinalObj.suggested_reject_groups.map((g) => String(g || "").trim()).filter(Boolean)))
      : Array.from(new Set(qaFindings.map((f) => String(f.group_id || "").trim()).filter(Boolean)));
    const qaSummary = String(qaFinalObj?.l2_summary || "").trim();
    const qaReviewer = String(qaFinalObj?.reviewer_model || "").trim();
    const qaIsStale = Boolean(qaFinalObj && qaFinalObj.stale === true);
    const qaVerdict = String(qaFinalObj?.verdict || "").trim().toUpperCase();
    const qaHasFailureDetail = Boolean(
      qaBlockers.length || qaReleaseBlockers.length || qaL2Err || qaGateErr || qaFindings.length
    );
    // Item 36：任何状态下过期终检报告都不生成 qa_failed 弹窗；仅当有效终检
    // 结论为 REJECT（或旧快照缺 verdict 但 passed=false 且有失败明细）时告警。
    const qaActiveReject = Boolean(
      qaFinalObj &&
      !qaIsStale &&
      (qaVerdict === "REJECT" || (!qaVerdict && qaFinalObj.passed === false && qaHasFailureDetail))
    );
    if (
      !qaIsStale && (
        link?.l2_state === "QA_FAILED" ||
        (qaActiveReject && (qaFinalObj.passed === false || qaVerdict === "REJECT"))
      )
    ) {
      items.push({
        kind: "qa_failed",
        id: `qafail:${pid}:${qaBlockers.join(",")}:${qaFindings.length}:${qaL2Err.slice(0, 24)}:${qaGateErr.slice(0, 24)}`,
        priority: 2,
        data: {
          blocking_reasons: qaBlockers,
          release_blockers: qaReleaseBlockers,
          l2_error: qaL2Err,
          release_gate_error: qaGateErr,
          verdict_reason: String(qaFinalObj?.verdict_reason || ""),
          l2_findings: qaFindings,
          l2_summary: qaSummary,
          suggested_reject_groups: qaSuggestedGroups,
          reviewer_model: qaReviewer,
        },
      });
    } else if (integObj?.state === "AWAITING_TOTAL_ACCEPTANCE" && link?.l2_state !== "AWAITING_RELEASE") {
      items.push({
        kind: "l3_total_acceptance",
        id: `totalacc:${pid}`,
        priority: 2,
        data: {
          release_eligible: qaFinalObj?.release_eligible,
          verification_mode: qaFinalObj?.verification_mode,
          release_blockers: qaReleaseBlockers,
        },
      });
    }

    // 3) L3 组级人工裁决（pending_review）
    for (const pg of ls?.pending_group_reviews || []) {
      items.push({
        kind: "group_review",
        id: `pg:${pg.group_id}:${pg.stage}`,
        priority: 3,
        data: pg,
      });
    }

    const executingGroupIds = new Set((ls?.executing || []).map((e) => e && e.group_id).filter(Boolean));

    // 4) 模型调用失败卡住（401 / 429 / 空内容；正在重跑中的组忽略历史旧报错，避免边跑边报红）
    for (const ae of ls?.ai_errors || []) {
      if (executingGroupIds.has(ae.group_id)) continue;
      items.push({
        kind: "ai_error",
        id: `aierr:${ae.group_id}:${ae.task_id}:${ae.model}`,
        priority: 4,
        data: ae,
      });
    }

    // 5) 总合流退回 / 需求冲突（正在返工重跑中的组同样忽略旧退回记录）
    for (const rp of ls?.rejected_packages || []) {
      if (executingGroupIds.has(rp.group_id)) continue;
      items.push({
        kind: "rejected_pkg",
        id: `rej:${rp.group_id}:${rp.code}:${rp.status}`,
        priority: 5,
        data: rp,
      });
    }

    const key = items.length ? `${pid}|${items.map((x) => x.id).join(",")}` : "";
    const urgent = items.some((x) => x.kind === "human_review" || x.kind === "waiting_disposition" || x.kind === "l2_gate" || x.kind === "ai_error");
    return { pid, ls, link, items, key, urgent };
  }

  function _hasActiveAutoruns(val) {
    if (Array.isArray(val)) return val.length > 0;
    return Number(val || 0) > 0;
  }

  const OPTIMISTIC_BUSY_MAX_MS = 20000;
  const BUSY_IDLE_HYSTERESIS_MS = 2500;
  const BUSY_IDLE_CONFIRM_POLLS = 2;

  function setOptimisticBusy(projectId, label, extra = {}) {
    const pid = String(projectId || resolveLiveProjectId() || "");
    const prev = state.optimisticBusy;
    state.optimisticBusy = {
      projectId: pid,
      jobId: String(extra.jobId || ""),
      group_id: String(extra.group_id || ""),
      handoff: Boolean(extra.handoff),
      label: String(label || "AI 正在执行任务…"),
      startedAt: prev && prev.projectId === pid ? Number(prev.startedAt || Date.now()) : Date.now(),
    };
    return state.optimisticBusy;
  }

  function releaseOptimisticBusyForJob(projectId, jobId) {
    const cur = state.optimisticBusy;
    if (!cur) return false;
    if (projectId && cur.projectId && cur.projectId !== projectId) return false;
    if (jobId && cur.jobId && cur.jobId !== jobId) return false;
    state.optimisticBusy = null;
    return true;
  }

  function syncOptimisticBusyWithLive(pid, payload) {
    const cur = state.optimisticBusy;
    if (!cur) return false;
    if (cur.projectId && pid && cur.projectId !== pid) return false;
    if (payload && typeof payload === "object" && payload.paused === true) {
      state.optimisticBusy = null;
      return true;
    }
    const age = Date.now() - Number(cur.startedAt || 0);
    if (age > OPTIMISTIC_BUSY_MAX_MS) {
      state.optimisticBusy = null;
      return true;
    }
    const payloadBusy = Boolean(
      payload
      && typeof payload === "object"
      && (
        payload.busy === true
        || _hasActiveAutoruns(payload.active_autoruns)
        || (Array.isArray(payload.executing) && payload.executing.length > 0)
      )
    );
    if (payloadBusy) {
      state.optimisticBusy = null;
      return true;
    }
    return false;
  }

  function _isPayloadImmediatelyIdle(payload) {
    if (!payload || typeof payload !== "object") return true;
    if (payload.paused === true) return true;
    if (payload.authorization_revoked === true) return true;
    const integState = String(payload.integration?.state || "").toUpperCase();
    if (["RELEASED", "AWAITING_TOTAL_ACCEPTANCE", "QA_FAILED"].includes(integState)) return true;
    const totG = Number(payload.total_groups || 0);
    const mrgG = Number(payload.merged_groups || 0);
    if (totG > 0 && mrgG >= totG && integState !== "QA_FINAL_RUNNING") return true;
    if (
      (Array.isArray(payload.pending_reviews) && payload.pending_reviews.length > 0)
      || (Array.isArray(payload.waiting_dispositions) && payload.waiting_dispositions.length > 0)
      || (Array.isArray(payload.pending_group_reviews) && payload.pending_group_reviews.length > 0)
      || (Array.isArray(payload.rejected_packages) && payload.rejected_packages.length > 0)
      || (Array.isArray(payload.ai_errors) && payload.ai_errors.length > 0)
      || Boolean(payload.capacity?.budget?.blocked)
    ) {
      return true;
    }
    return false;
  }

  function _deriveAutorunStartedAt(activeRuns, fallbackNow) {
    const now = Number(fallbackNow || Date.now());
    const list = Array.isArray(activeRuns) ? activeRuns : [];
    for (const r of list) {
      if (!r || typeof r !== "object") continue;
      if (typeof r.elapsed_sec === "number" && Number.isFinite(r.elapsed_sec) && r.elapsed_sec >= 0) {
        return now - Math.round(r.elapsed_sec * 1000);
      }
      if (r.started_at) {
        const ts = Date.parse(String(r.started_at));
        if (Number.isFinite(ts) && ts > 0 && ts <= now + 5000) return ts;
      }
    }
    return now;
  }

  function _extractPrimaryAutorunDisplay(activeRuns) {
    const list = Array.isArray(activeRuns) ? activeRuns : [];
    const primary = list.find(
      (r) => r && typeof r === "object" && (r.stage_label || r.current_task_title)
    ) || list[0] || null;
    if (!primary || typeof primary !== "object") {
      const hint = typeof primary === "string" ? primary : "";
      return { raw: primary, label: hint, stageLabel: "", taskTitle: "", groupId: "", elapsedSec: null };
    }
    const stageLabel = String(primary.stage_label || "").trim();
    const taskTitle = String(primary.current_task_title || "").trim();
    const groupId = String(primary.current_group_id || primary.group_id || "").trim();
    const label = String(primary.label || "").trim();
    const elapsedSec = (typeof primary.elapsed_sec === "number" && Number.isFinite(primary.elapsed_sec) && primary.elapsed_sec >= 0)
      ? primary.elapsed_sec
      : null;
    return { raw: primary, label, stageLabel, taskTitle, groupId, elapsedSec };
  }

  function _updateBusyHoldFromLive(pid, payload) {
    if (!pid || !payload || typeof payload !== "object") {
      state._busyHold = null;
      return;
    }
    const execList = Array.isArray(payload.executing) ? payload.executing : [];
    const activeRuns = Array.isArray(payload.active_autoruns) ? payload.active_autoruns : [];
    const rawBusy = Boolean(payload.busy) || _hasActiveAutoruns(activeRuns) || execList.length > 0;
    const now = Date.now();
    if (rawBusy && !payload.paused) {
      const arDisp = _extractPrimaryAutorunDisplay(activeRuns);
      const hintLabel = arDisp.taskTitle
        ? (arDisp.stageLabel ? `${arDisp.taskTitle} · ${arDisp.stageLabel}` : arDisp.taskTitle)
        : (arDisp.stageLabel || arDisp.label || execList[0]?.title || "正在切换下一子项…");
      const anchoredSince = _deriveAutorunStartedAt(activeRuns, now);
      if (!state._backendBusySince || (arDisp.elapsedSec != null && Math.abs((now - state._backendBusySince) - arDisp.elapsedSec * 1000) > 4000)) {
        state._backendBusySince = anchoredSince;
      }
      state._busyHold = {
        pid,
        lastBusyAt: now,
        missCount: 0,
        label: hintLabel,
      };
      return;
    }
    if (_isPayloadImmediatelyIdle(payload)) {
      state._busyHold = null;
      return;
    }
    if (state._busyHold && state._busyHold.pid === pid) {
      state._busyHold.missCount = Number(state._busyHold.missCount || 0) + 1;
      const elapsedSinceBusy = now - Number(state._busyHold.lastBusyAt || 0);
      if (state._busyHold.missCount >= BUSY_IDLE_CONFIRM_POLLS || elapsedSinceBusy >= BUSY_IDLE_HYSTERESIS_MS) {
        state._busyHold = null;
      }
    } else {
      state._busyHold = null;
    }
  }

  function _extractWaitingDispositionInfo(res) {
    if (!res || typeof res !== "object") return { groups: [], items: [] };
    const rawGroups = Array.isArray(res.waiting_disposition_groups)
      ? res.waiting_disposition_groups.filter(Boolean).map(String)
      : [];
    const rawItems = Array.isArray(res.waiting_disposition_items)
      ? res.waiting_disposition_items.filter((x) => x && typeof x === "object")
      : [];
    const groupSet = new Set(rawGroups);
    for (const it of rawItems) {
      if (it.group_id) groupSet.add(String(it.group_id));
    }
    return { groups: Array.from(groupSet), items: rawItems };
  }

  function isHumanPauseResult(res) {
    if (!res || typeof res !== "object") return false;
    if (res.paused_for_human === true) return true;
    const cat = String(res.stop_category || "").toLowerCase();
    if (["human_review", "human_disposition", "retry_exhausted"].includes(cat)) return true;
    const wd = _extractWaitingDispositionInfo(res);
    if (wd.groups.length > 0 || wd.items.length > 0) return true;
    const sr = String(res.stopped_reason || res.stop_detail || "");
    return /(待人工审批|待人工处置|待人工裁决|待人工审核|等待人工)/.test(sr);
  }

  function classifyStudioJobOutcome(job, label = "后台执行") {
    const res = job && typeof job === "object" && job.result && typeof job.result === "object" ? job.result : {};
    const stopCategory = String(res.stop_category || job?.stop_category || "").toLowerCase();
    const stoppedReason = String(res.stop_detail || res.stopped_reason || "").trim();
    const wd = _extractWaitingDispositionInfo(res);
    const hasWaitingDisp = wd.groups.length > 0 || wd.items.length > 0;
    const pausedForHuman = Boolean(
      res.paused_for_human === true
      || job?.paused_for_human === true
      || ["human_review", "human_disposition", "retry_exhausted"].includes(stopCategory)
      || hasWaitingDisp
      || /(待人工审批|待人工处置|待人工裁决|待人工审核|等待人工)/.test(stoppedReason)
    );
    if (pausedForHuman) {
      const catLabel = stopCategory === "retry_exhausted"
        ? "自动重试耗尽，待人工处置"
        : (stopCategory === "human_disposition" || hasWaitingDisp)
          ? "待人工裁决"
          : "待人工审批/审核";
      if (hasWaitingDisp && (!stoppedReason || stoppedReason === "no_runnable_groups" || stopCategory === "noop")) {
        const grpList = wd.groups.length ? `（${wd.groups.slice(0, 3).join("、")}${wd.groups.length > 3 ? " 等" : ""}）` : "";
        const itemCount = wd.items.length;
        const countDesc = wd.groups.length
          ? `有 ${wd.groups.length} 组${grpList}${itemCount ? `共 ${itemCount} 项任务` : ""}等待人工裁决`
          : `有 ${itemCount} 项任务等待人工裁决`;
        return {
          pausedForHuman: true,
          stopCategory: stopCategory && stopCategory !== "noop" ? stopCategory : "human_disposition",
          waitingDispositionGroups: wd.groups,
          waitingDispositionItems: wd.items,
          detail: countDesc,
          message: `${label}已暂停：${countDesc}，请先处理待裁决项后再继续（已为你打开人工待处理入口）`,
        };
      }
      const detail = stoppedReason || formatStudioJobError(job);
      return {
        pausedForHuman: true,
        stopCategory: stopCategory || (/(待人工审批|待人工处置)/.test(stoppedReason) ? "human_review" : ""),
        waitingDispositionGroups: wd.groups,
        waitingDispositionItems: wd.items,
        detail,
        message: `${label}已暂停，${catLabel}：${detail || "请在人工待处理入口继续处理"}（已为你打开人工待处理入口）`,
      };
    }
    return {
      pausedForHuman: false,
      stopCategory,
      waitingDispositionGroups: [],
      waitingDispositionItems: [],
      detail: stoppedReason || formatStudioJobError(job),
      message: "",
    };
  }

  function openHumanAttentionAfterPause(pid) {
    if (pid && resolveLiveProjectId() && resolveLiveProjectId() !== pid) return;
    state.attentionOpen = true;
    state.attentionRenderedSig = "";
    renderAttentionModal(true);
    void pollActiveProjectLive();
  }

  function _formatElapsed(startedAt) {
    const ms = Math.max(0, Date.now() - Number(startedAt || Date.now()));
    const sec = Math.max(1, Math.floor(ms / 1000));
    if (sec < 60) return `${sec}s`;
    const m = Math.floor(sec / 60);
    const s = sec % 60;
    return `${m}m${s < 10 ? "0" : ""}${s}s`;
  }

  function _syncStudioElapsedTimer(active, startedAt) {
    if (!active || !startedAt) {
      if (state._slsElapsedTimer) {
        clearInterval(state._slsElapsedTimer);
        state._slsElapsedTimer = null;
      }
      return;
    }
    if (state._slsElapsedTimer) return;
    state._slsElapsedTimer = setInterval(() => {
      const els = typeof document !== "undefined" ? document.querySelectorAll?.("[data-sls-elapsed]") : null;
      if (!els || !els.length) {
        if (!state.optimisticBusy && !state._backendBusySince) {
          clearInterval(state._slsElapsedTimer);
          state._slsElapsedTimer = null;
        }
        return;
      }
      const base = state.optimisticBusy?.startedAt || state._backendBusySince || Date.now();
      const label = `已运行 ${_formatElapsed(base)}`;
      for (const el of els) el.textContent = label;
    }, 1000);
  }

  function renderStudioLiveStrip() {
    const strip = $("studio-live-strip");
    if (!strip) return;
    const bundle = buildAttentionBundle();
    const { pid, ls, link, items } = bundle;
    if (!pid || (!ls && !link?.l2_state)) {
      _syncStudioElapsedTimer(false, 0);
      strip.classList.add("hidden");
      return;
    }
    strip.classList.remove("hidden");

    const totalGroups = Number(ls?.total_groups || 0);
    const mergedGroups = Number(ls?.merged_groups || 0);
    const totalTasks = Number(ls?.total_tasks || 0);
    const approvedTasks = Number(ls?.approved_tasks || 0);
    const pct = totalGroups > 0
      ? Math.min(100, Math.round((mergedGroups / totalGroups) * 100))
      : totalTasks > 0
      ? Math.min(100, Math.round((approvedTasks / totalTasks) * 100))
      : Math.round(Number(link?.l2_progress_cp || 0));

    const execList = Array.isArray(ls?.executing) ? ls.executing : [];
    const execGroupCnt = new Set(execList.map((e) => e?.group_id).filter(Boolean)).size;
    const rawBackendBusy = Boolean(ls?.busy) || _hasActiveAutoruns(ls?.active_autoruns) || execList.length > 0;
    const isL3Paused = Boolean(ls && ls.paused);
    const pauseReason = String(ls?.pause_reason || "").trim();
    const pausedByCancelInflight = Boolean(
      isL3Paused &&
      (ls?.paused_by_cancel_inflight === true || /取消所有在途执行任务|取消当前在途/.test(pauseReason))
    );
    const canHoldBusy = Boolean(
      !rawBackendBusy &&
      !isL3Paused &&
      items.length === 0 &&
      !_isPayloadImmediatelyIdle(ls) &&
      state._busyHold &&
      state._busyHold.pid === pid &&
      Number(state._busyHold.missCount || 0) < BUSY_IDLE_CONFIRM_POLLS &&
      (Date.now() - Number(state._busyHold.lastBusyAt || 0)) < BUSY_IDLE_HYSTERESIS_MS
    );
    const backendBusy = Boolean(rawBackendBusy || canHoldBusy);
    const optBusy = state.optimisticBusy && (!state.optimisticBusy.projectId || !pid || state.optimisticBusy.projectId === pid)
      ? state.optimisticBusy
      : null;
    const isWorking = Boolean(optBusy || backendBusy);
    const activeRuns = Array.isArray(ls?.active_autoruns) ? ls.active_autoruns : [];
    const primaryAr = _extractPrimaryAutorunDisplay(activeRuns);
    if (backendBusy) {
      if (!state._backendBusySince) {
        state._backendBusySince = _deriveAutorunStartedAt(activeRuns, Date.now());
      } else if (rawBackendBusy && primaryAr.elapsedSec != null) {
        const expectedSince = Date.now() - Math.round(primaryAr.elapsedSec * 1000);
        if (Math.abs(state._backendBusySince - expectedSince) > 4000) {
          state._backendBusySince = expectedSince;
        }
      }
    } else if (!isWorking) {
      state._backendBusySince = 0;
      if (state._busyHold && state._busyHold.pid === pid) state._busyHold = null;
    }
    const workStartedAt = optBusy?.startedAt || state._backendBusySince || 0;
    const elapsedText = isWorking && workStartedAt ? `已运行 ${_formatElapsed(workStartedAt)}` : "";
    _syncStudioElapsedTimer(isWorking, workStartedAt);

    const humanRevCnt = items.filter((x) => x.kind === "human_review").length;
    const wdCnt = items.filter((x) => x.kind === "waiting_disposition").length;
    const budgetItem = items.find((x) => x.kind === "budget_blocked") || null;
    const qaFailedItem = items.find((x) => x.kind === "qa_failed") || null;
    const l2BlockedItem = items.find((x) => x.kind === "l2_blocked") || null;
    const totalAccItem = items.find((x) => x.kind === "l3_total_acceptance") || null;
    const errCnt = items.filter((x) => ["ai_error", "rejected_pkg", "group_review", "budget_blocked", "qa_failed", "l2_blocked"].includes(x.kind)).length;
    const gateCnt = items.filter((x) => x.kind === "l2_gate" || x.kind === "l3_total_acceptance").length;
    const readyForQaFinal = Boolean(
      !isWorking &&
      totalGroups > 0 &&
      mergedGroups >= totalGroups &&
      ls?.integration?.state === "QA_FINAL_RUNNING" &&
      !ls?.integration?.qa_final &&
      items.length === 0
    );
    const allGroupsMergedCollecting = Boolean(
      !isWorking &&
      totalGroups > 0 &&
      mergedGroups >= totalGroups &&
      ls?.integration?.state === "COLLECTING" &&
      items.length === 0
    );
    const upgradeAvailable = link?.sync_status === "UPGRADE_AVAILABLE";

    const qaRun = activeRuns.find(
      (r) => r && typeof r === "object" && (
        r.action === "run_qa_final" ||
        r.group_id === "__total__" ||
        Boolean(r.stage_label && /终检|qa[_-]?final/i.test(`${r.action || ""} ${r.label || ""} ${r.stage || ""} ${r.stage_label || ""}`))
      )
    ) || null;
    const hasQaExecItem = execList.some((e) => e && String(e.task_id || "") === "run_qa_final");
    const isQaFinalRunning = Boolean(qaRun || hasQaExecItem);

    let stripCls = "";
    let pillCls = "idle";
    let pillText =
      !ls && link?.l2_state && ["LOADED", "AWAITING_TECH_CONFIRM"].includes(link.l2_state)
        ? "◎ 制作排程准备中（尚未派发到执行层）"
        : "⚪ 当前空闲（无正在执行的任务）";
    if (isL3Paused) {
      // 暂停是编排/执行层的一等状态：绝不能在暂停时继续显示「当前空闲（无正在执行的任务）」。
      stripCls = "is-attention";
      pillCls = "attention";
      if (pausedByCancelInflight) {
        pillText = "⏸ 已停止在途任务 · 执行已暂停";
      } else {
        const briefReason = pauseReason.length > 36 ? `${pauseReason.slice(0, 36)}…` : pauseReason;
        pillText = briefReason
          ? `⏸ 编排层已暂停 · ${esc(briefReason)}`
          : "⏸ 编排层已暂停";
      }
    } else if (optBusy) {
      stripCls = "is-working";
      pillCls = "working";
      pillText = `<span class="sls-pulse"></span><span class="sls-spinner-sm" aria-hidden="true"></span>${esc(optBusy.label || "AI 正在执行任务…")}<span class="sls-elapsed" data-sls-elapsed>${esc(elapsedText)}</span>`;
    } else if (isQaFinalRunning) {
      stripCls = "is-working";
      pillCls = "working";
      const qaSrc = qaRun || execList.find((e) => e && String(e.task_id || "") === "run_qa_final") || {};
      const baseLbl = String(qaSrc.label || qaSrc.title || "正在运行终检（QA-FINAL）").trim();
      const stageLbl = String(qaSrc.stage_label || "").trim();
      const curNum = Number(qaSrc.current || 0);
      const totNum = Number(qaSrc.total || 0);
      const progressPart = curNum > 0 && totNum > 0 && !stageLbl.includes(`${curNum}/${totNum}`) && !baseLbl.includes(`${curNum}/${totNum}`)
        ? ` (${curNum}/${totNum})`
        : "";
      const combined = stageLbl && !baseLbl.includes(stageLbl)
        ? `${baseLbl} · ${stageLbl}${progressPart}`
        : `${baseLbl}${progressPart}`;
      pillText = `<span class="sls-pulse"></span><span class="sls-spinner-sm" aria-hidden="true"></span>${esc(combined)}<span class="sls-elapsed" data-sls-elapsed>${esc(elapsedText)}</span>`;
    } else if (execList.length > 0) {
      stripCls = "is-working";
      pillCls = "working";
      const first = execList[0];
      const disc = DISC_ZH[first.discipline] || first.discipline || "";
      const stageSuffix = primaryAr.stageLabel && !String(first.title || "").includes(primaryAr.stageLabel)
        ? ` · ${esc(primaryAr.stageLabel)}`
        : "";
      const displayTaskTitle = primaryAr.taskTitle || first.title || "";
      if (execGroupCnt > 1) {
        pillText = `<span class="sls-pulse"></span><span class="sls-spinner-sm" aria-hidden="true"></span>AI 正在并行推进 ${execGroupCnt} 组（${execList.length} 项）：${esc(displayTaskTitle)}${disc ? `（${esc(disc)}）` : ""} 等${stageSuffix}<span class="sls-elapsed" data-sls-elapsed>${esc(elapsedText)}</span>`;
      } else {
        pillText = `<span class="sls-pulse"></span><span class="sls-spinner-sm" aria-hidden="true"></span>AI 正在做：${esc(displayTaskTitle)}${disc ? `（${esc(disc)}）` : ""}${execList.length > 1 ? ` 等 ${execList.length} 项` : ""}${stageSuffix}<span class="sls-elapsed" data-sls-elapsed>${esc(elapsedText)}</span>`;
      }
    } else if (backendBusy) {
      stripCls = "is-working";
      pillCls = "working";
      const holdHint = canHoldBusy && state._busyHold?.label ? state._busyHold.label : "";
      const stageParts = [];
      if (primaryAr.taskTitle) stageParts.push(primaryAr.taskTitle);
      if (primaryAr.stageLabel && !stageParts.some((p) => p.includes(primaryAr.stageLabel))) {
        stageParts.push(primaryAr.stageLabel);
      }
      if (!stageParts.length) {
        const fallbackHint = primaryAr.label
          || (primaryAr.groupId && primaryAr.groupId !== "__total__" ? primaryAr.groupId : "")
          || holdHint;
        if (fallbackHint) stageParts.push(fallbackHint);
      }
      const runHint = stageParts.join(" · ");
      pillText = `<span class="sls-pulse"></span><span class="sls-spinner-sm" aria-hidden="true"></span>AI 正在后台执行${runHint ? `：${esc(runHint)}` : "任务…"}<span class="sls-elapsed" data-sls-elapsed>${esc(elapsedText)}</span>`;
    } else if (budgetItem) {
      stripCls = "is-blocked";
      pillCls = "blocked";
      pillText = `⛔ 预算已锁死：${esc(String(budgetItem.data?.reason || "费用或调用次数达上限").slice(0, 60))}`;
    } else if (qaFailedItem) {
      stripCls = "is-blocked";
      pillCls = "blocked";
      pillText = `⚠ 终检未通过（QA_FAILED）：点「立即处理」查看阻塞原因`;
    } else if (l2BlockedItem) {
      stripCls = "is-blocked";
      pillCls = "blocked";
      pillText = `⚠ 制作排程已阻断（BLOCKED）：需要人工处置后恢复`;
    } else if (wdCnt > 0) {
      stripCls = "is-blocked";
      pillCls = "blocked";
      pillText = `⚠ 待人工裁决 ${wdCnt} 项${humanRevCnt > 0 ? ` · 待审核 ${humanRevCnt} 项` : ""}`;
    } else if (totalAccItem) {
      stripCls = "is-attention";
      pillCls = "attention";
      pillText = `✦ 终检已就绪，待你前往 03 执行产出确认总验收发布`;
    } else if (humanRevCnt > 0 || gateCnt > 0) {
      stripCls = "is-attention";
      pillCls = "attention";
      pillText = `◈ 已暂停：${humanRevCnt > 0 ? `${humanRevCnt} 项美术/音频等你审核` : `${gateCnt} 项关口等你拍板`}`;
    } else if (errCnt > 0) {
      stripCls = "is-blocked";
      pillCls = "blocked";
      pillText = `⚠ 已暂停：${errCnt} 项异常待处理`;
    } else if (readyForQaFinal) {
      stripCls = "is-attention";
      pillCls = "attention";
      pillText = `✦ 全部 ${mergedGroups}/${totalGroups} 组已合流，等待运行终检（QA-FINAL）`;
    } else if (allGroupsMergedCollecting) {
      stripCls = "is-attention";
      pillCls = "attention";
      pillText = `✦ 全部 ${mergedGroups}/${totalGroups} 组已合流，可前往 03 宣布交完并运行终检（QA-FINAL）`;
    }
    if (upgradeAvailable && !isWorking) {
      pillText = `${pillText} · <strong style="color:var(--gold-bright);">有新版策划待同步</strong>`;
    }

    strip.className = `studio-live-strip ${stripCls}`;
    const nextRun = ls?.next_runnable || null;
    const runnableGroups = Array.isArray(ls?.runnable_groups) ? ls.runnable_groups : [];
    const needsL2WaveUnlock = Boolean(
      !isWorking &&
      !isL3Paused &&
      totalGroups > 0 &&
      mergedGroups > 0 &&
      mergedGroups < totalGroups &&
      runnableGroups.length === 0 &&
      !nextRun &&
      items.length === 0 &&
      ls?.integration?.state !== "RELEASED" &&
      link?.l2_state === "RUNNING"
    );
    if (needsL2WaveUnlock) {
      pillCls = "idle";
      pillText = `◎ 已合流 ${mergedGroups}/${totalGroups} 组，待同步解锁下一波任务`;
    }
    const progressLabel = totalGroups > 0
      ? `已完成 ${mergedGroups} / ${totalGroups} 组（${pct}%）${totalTasks ? ` · 任务 ${approvedTasks}/${totalTasks}` : ""}`
      : `核心进度 ${pct}%`;

    const isWaveBusy = state.attentionBusy && state.attentionBusyAction === "run-wave";
    const isNextBusy = state.attentionBusy && state.attentionBusyAction === "run-next";
    const isUnlockBusy = state.attentionBusy && state.attentionBusyAction === "sync-next-wave";
    const isResumeBusy = state.attentionBusy && state.attentionBusyAction === "resume-execution";
    const remainingGroups = Math.max(0, totalGroups - mergedGroups);
    const isContinuousActive = Boolean(state.continuousRunPid && state.continuousRunPid === pid);
    const isL2RunningUnpaused = Boolean(
      link?.l2_state === "RUNNING" &&
      !isL3Paused &&
      ls?.integration?.state !== "RELEASED"
    );
    const brakeControlsHtml = [
      (isWorking || isContinuousActive)
        ? `<button type="button" class="sls-cta-stop" data-studio-live-act="l2-cancel-running" ${state.attentionBusy && state.attentionBusyAction === "l2-cancel-running" ? "disabled" : ""} title="撤回所有在途执行任务并停止持续自动制作">■ 停止当前</button>`
        : "",
      isL2RunningUnpaused
        ? `<button type="button" class="studio-btn" data-studio-live-act="l2-pause" ${state.attentionBusy && state.attentionBusyAction === "l2-pause" ? "disabled" : ""} title="暂停第二层编排与执行层生产">⏸ 暂停制作</button>`
        : "",
    ].filter(Boolean).join("");
    const resumeActionHtml = isL3Paused
      ? `<button type="button" class="sls-cta-attn ${isResumeBusy ? "is-busy-btn" : ""}" data-studio-live-act="resume-execution" data-live-action="resume-execution" ${state.attentionBusy ? "disabled" : ""} title="恢复编排层与执行层继续制作">${isResumeBusy ? `<span class="sls-btn-spinner" aria-hidden="true"></span>正在恢复执行…` : `▶ 恢复执行`}</button>`
      : "";
    const runActionHtml = isL3Paused
      ? resumeActionHtml
      : !isWorking
      ? budgetItem
        ? ""
        : readyForQaFinal
        ? `<button type="button" class="sls-cta-attn" data-studio-live-act="goto-exec-total">▶ 前往 03 运行终检 →</button>`
        : allGroupsMergedCollecting
        ? `<button type="button" class="sls-cta-attn" data-studio-live-act="goto-exec-total">✦ 前往 03 宣布交完 / 运行终检 →</button>`
        : runnableGroups.length >= 2
        ? `<button type="button" class="sls-cta-run ${isWaveBusy ? "is-busy-btn" : ""}" data-studio-live-act="run-wave" ${state.attentionBusy ? "disabled" : ""}>${isWaveBusy ? `<span class="sls-btn-spinner" aria-hidden="true"></span>正在启动自动制作…` : `▶ 持续自动制作（并行 ${Math.min(4, runnableGroups.length)} 组 · 遇中断自动停）`}</button>`
        : nextRun
        ? `<button type="button" class="sls-cta-run ${isNextBusy ? "is-busy-btn" : ""}" data-studio-live-act="run-next" data-group="${esc(nextRun.group_id)}" ${state.attentionBusy ? "disabled" : ""}>${isNextBusy ? `<span class="sls-btn-spinner" aria-hidden="true"></span>正在启动自动制作…` : `▶ 持续自动制作：${esc(nextRun.title.slice(0, 14))}（遇中断自动停）`}</button>`
        : needsL2WaveUnlock
        ? `<button type="button" class="sls-cta-run ${isUnlockBusy ? "is-busy-btn" : ""}" data-studio-live-act="sync-next-wave" ${state.attentionBusy ? "disabled" : ""}>${isUnlockBusy ? `<span class="sls-btn-spinner" aria-hidden="true"></span>正在解锁并继续…` : `▶ 解锁并继续自动制作（剩 ${remainingGroups} 组）`}</button>`
        : ""
      : isContinuousActive
      ? `<button type="button" class="sls-cta-stop" data-studio-live-act="stop-continuous" title="本波完成后停下，不再自动启动下一波">⏸ 跑完本波停下</button>`
      : "";

    strip.innerHTML = `
      <div class="sls-left">
        <div class="sls-progress-wrap">
          <span class="sls-progress-text">${esc(progressLabel)}</span>
          <div class="sls-track"><div class="sls-fill" style="width:${pct}%"></div></div>
        </div>
        <span class="sls-state-pill ${pillCls}">${pillText}</span>
      </div>
      <div class="sls-actions">
        ${items.length > 0 ? `<button type="button" class="sls-cta-attn ${(errCnt > 0 || wdCnt > 0) && humanRevCnt === 0 ? "is-danger" : ""}" data-studio-live-act="open-modal">⚡ 立即处理（${items.length} 项）</button>` : ""}
        ${runActionHtml}
        ${brakeControlsHtml}
        ${ls?.live_preview_available && state.activeLayer !== "execution" ? `<button type="button" class="studio-btn" data-studio-live-act="goto-exec">🎮 看试玩窗</button>` : ""}
      </div>`;
  }

  function renderAttentionModal(force = false) {
    const modal = $("studio-attention-modal");
    if (!modal) return;
    const bundle = buildAttentionBundle();
    const { pid, ls, items } = bundle;
    if (!state.attentionOpen || !items.length || state.activeOverlay) {
      modal.classList.add("hidden");
      state.attentionRenderedSig = "";
      return;
    }
    const isPaused = Boolean(ls?.paused);
    const pauseReason = String(ls?.pause_reason || "").trim();
    const pausedByCancel = Boolean(
      isPaused &&
      (ls?.paused_by_cancel_inflight === true || /取消所有在途执行任务|取消当前在途/.test(pauseReason))
    );
    const isResumeBusy = state.attentionBusy && state.attentionBusyAction === "resume-execution";
    const sig = `${bundle.key}|paused=${isPaused ? 1 : 0}|pr=${pauseReason}|open=${state.attentionOpen ? 1 : 0}|busy=${state.attentionBusy ? 1 : 0}|ba=${state.attentionBusyAction}|bg=${state.attentionBusyGroup}|ov=${state.activeOverlay ? 1 : 0}`;
    if (!force && state.attentionRenderedSig === sig && !modal.classList.contains("hidden")) {
      return;
    }
    state.attentionRenderedSig = sig;
    const humanCnt = items.filter((x) => x.kind === "human_review").length;
    const wdCnt = items.filter((x) => x.kind === "waiting_disposition").length;
    const hasHuman = humanCnt > 0;
    const hasWd = wdCnt > 0;
    const hasDanger = !hasHuman && (hasWd || items.some((x) => x.kind === "ai_error" || x.kind === "rejected_pkg"));
    const headline = isPaused
      ? (hasHuman && hasWd
        ? `⏸ 当前项目处于暂停态（需先恢复执行）· 另有 ${humanCnt} 项等待人工审核 · ${wdCnt} 项待人工裁决`
        : hasHuman
        ? `⏸ 当前项目处于暂停态（需先恢复执行）· 另有 ${humanCnt} 项等待人工审核`
        : hasWd
        ? `⏸ 当前项目处于暂停态（需先恢复执行）· 另有 ${wdCnt} 项待人工裁决`
        : `⏸ 当前项目处于暂停态（需先恢复执行）· 有 ${items.length} 项待处理`)
      : (hasHuman && hasWd
        ? `◈ 生产已暂停：${humanCnt} 项待你审核 · ${wdCnt} 项待人工裁决`
        : hasWd
        ? `⚠ 生产已暂停：有 ${wdCnt} 项任务待人工裁决`
        : hasHuman
        ? `◈ 生产已暂停：有 ${humanCnt} 项内容需要你审核`
        : items.some((x) => x.kind === "l2_gate")
        ? `✦ 流程已暂停：需要你拍板确认`
        : `⚠ 任务已暂停：有 ${items.length} 项问题需要你处理`);

    const pauseBannerHtml = isPaused
      ? `<div class="studio-attn-item studio-attn-pause-banner" data-attn-pause-banner="1" style="border:1px solid rgba(224,179,92,0.72);background:rgba(224,179,92,0.12);">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;">
            <div>
              <strong style="font-size:14px;color:var(--gold-bright,#e0b35c);">⏸ ${pausedByCancel ? "已停止在途任务 · 当前项目处于暂停态（需先恢复执行）" : "当前项目处于暂停态（需先恢复执行）"}</strong>
              <div style="font-size:12.5px;color:var(--text-sub);margin-top:4px;line-height:1.5;">${esc(
                pauseReason
                  ? `暂停原因：${pauseReason}。恢复执行前，自动返工与换模继续操作已暂停锁定。`
                  : "编排层与执行层已暂停；恢复执行前，自动返工与换模继续操作已暂停锁定。"
              )}</div>
            </div>
            <button type="button" class="sls-cta-attn ${isResumeBusy ? "is-busy-btn" : ""}" data-attn-act="resume-execution" ${state.attentionBusy ? "disabled" : ""} title="恢复编排层与执行层继续制作">${isResumeBusy ? `<span class="sls-btn-spinner" aria-hidden="true"></span>正在恢复执行…` : `▶ 恢复执行`}</button>
          </div>
        </div>`
      : "";
    const pausedAutorunHintHtml = isPaused
      ? `<span class="studio-attn-paused-hint" data-attn-paused-hint="1" style="font-size:12px;color:var(--gold-bright,#e0b35c);">请先点击上方「▶ 恢复执行」再继续</span>`
      : "";

    const bodyHtml = items.map((entry) => {
      if (entry.kind === "human_review") {
        const r = entry.data;
        const files = Array.isArray(r.files) ? r.files : [];
        const imgs = files.filter((f) => /\.(svg|png|jpe?g|webp|gif)$/i.test(String(f.path || "")));
        const auds = files.filter((f) => /\.(wav|mp3|ogg|flac|m4a)$/i.test(String(f.path || "")));
        const acs = Array.isArray(r.acceptance_criteria) ? r.acceptance_criteria : [];
        const fbVal = state.attentionFeedbacks[r.task_id] || "";
        return `<div class="studio-attn-item">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;">
            <div>
              <strong style="font-size:15px;color:var(--text);">${esc(r.title)}</strong>
              <span style="margin-left:8px;font-size:12px;color:var(--text-muted);">${esc(DISC_ZH[r.discipline] || r.discipline)} · 共 ${files.length} 个文件</span>
            </div>
          </div>
          ${acs.length ? `<div class="studio-attn-checklist">
            <div style="font-size:12px;font-weight:700;color:var(--gold-bright);">这次请你检查什么？（看图/听音后逐条核对）</div>
            ${acs.map((ac) => {
              const hard = String(ac.strength || "").toUpperCase() === "HARD";
              return `<label class="studio-attn-check-row"><input type="checkbox" style="margin-top:3px;" /><span><strong style="color:${hard ? "#ffb4a4" : "var(--text-muted)"};">[${hard ? "必看" : "建议"}]</strong> ${esc(ac.text || ac.ac_id || "")}</span></label>`;
            }).join("")}
          </div>` : ""}
          ${r.ai_review_summary ? `<div style="font-size:12px;color:var(--ok);">AI 预检通过：${esc(r.ai_review_summary)}</div>` : ""}
          ${auds.length ? `<div style="display:flex;flex-direction:column;gap:8px;">${auds.map((f) => {
            const url = _attnArtifactUrl(pid, r.group_id, r.task_id, f.path, r.version);
            return `<div style="display:flex;align-items:center;gap:10px;background:#0e1015;padding:8px 10px;border-radius:8px;border:1px solid rgba(255,255,255,0.08);">
              <span style="font-size:12px;">♪ ${esc(String(f.path || "").split("/").pop())}</span>
              <audio controls preload="metadata" src="${esc(url)}" style="height:34px;flex:1;"></audio>
            </div>`;
          }).join("")}</div>` : ""}
          ${imgs.length ? `<div class="studio-attn-media-grid">${imgs.map((f) => {
            const url = _attnArtifactUrl(pid, r.group_id, r.task_id, f.path, r.version);
            const fname = String(f.path || "").split("/").pop();
            return `<a class="studio-attn-media-card" href="${esc(url)}" target="_blank" rel="noopener">
              <img src="${esc(url)}" alt="${esc(fname)}" style="min-height:72px;max-height:150px;object-fit:contain;background-color:rgba(242,239,232,0.42);background-image:repeating-conic-gradient(rgba(242,239,232,0.48) 0% 25%, rgba(214,211,203,0.34) 0% 50%);background-size:12px 12px;" />
              <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${esc(fname)}</span>
            </a>`;
          }).join("")}</div>` : ""}
          <div class="studio-attn-actions">
            <input class="studio-attn-input" type="text" data-attn-fb="${esc(r.task_id)}" value="${esc(fbVal)}" placeholder="如果不满意，写下修改意见后点「退回重做」…" />
            <button type="button" class="sls-cta-attn" data-attn-act="approve" data-group="${esc(r.group_id)}" data-task="${esc(r.task_id)}" ${state.attentionBusy ? "disabled" : ""}>✓ 批准通过（继续）</button>
            <button type="button" class="studio-btn" data-attn-act="reject" data-group="${esc(r.group_id)}" data-task="${esc(r.task_id)}" ${state.attentionBusy ? "disabled" : ""}>↻ 退回重做</button>
          </div>
        </div>`;
      }
      if (entry.kind === "waiting_disposition") {
        const wd = entry.data;
        const rawKind = String(wd.kind || "").trim();
        const dispKind = String(wd.disposition_kind || (rawKind === "retry_exhausted" ? "retry_exhausted" : "waiting_disposition")).trim();
        const kindKey = rawKind || dispKind;
        const kindZh = kindKey === "convergence_gate"
          ? "重复失败已暂停"
          : kindKey === "no_verdict"
          ? "模型连续未响应"
          : (kindKey === "retry_exhausted" || dispKind === "retry_exhausted")
          ? "自动重试已耗尽"
          : "多次返工待处理";
        const diag = wd.diagnostic_summary && typeof wd.diagnostic_summary === "object" ? wd.diagnostic_summary : null;
        const rawReason = String(wd.reason || "").trim();
        const headlineZh = String(diag?.headline_zh || "").trim()
          || (/same_failure_fingerprint/i.test(rawReason)
            ? "AI 连续多次修补仍触发相同错误，已暂停等待你的指引"
            : rawReason);
        const highlights = Array.isArray(diag?.failed_highlights) ? diag.failed_highlights.filter(Boolean).slice(0, 3) : [];
        return `<div class="studio-attn-item" data-disposition-kind="${esc(dispKind || "waiting_disposition")}">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;">
            <strong style="font-size:14px;color:#ffb4a4;">待人工裁决：${esc(wd.title || wd.task_id)}</strong>
            <span style="font-size:11.5px;color:#ffd3c9;padding:1px 7px;border-radius:999px;border:1px solid rgba(224,108,85,0.55);background:rgba(196,90,69,0.16);">${esc(kindZh)}</span>
          </div>
          <div style="font-size:12px;color:var(--text-muted);">${esc(DISC_ZH[wd.discipline] || wd.discipline || "")}${wd.group_id ? ` · ${esc(wd.group_id)}` : ""}${wd.task_id ? ` · ${esc(wd.task_id)}` : ""}</div>
          ${headlineZh ? `<div style="font-size:12.5px;color:var(--text-sub);line-height:1.5;">${esc(headlineZh)}</div>` : ""}
          ${highlights.length ? `<ul style="margin:4px 0 6px 18px;padding:0;font-size:12px;color:#ffd3c9;line-height:1.45;">${highlights.map((h) => `<li>${esc(String(h).slice(0, 200))}</li>`).join("")}</ul>` : ""}
          <div class="studio-attn-actions">
            <button type="button" class="sls-cta-attn is-danger" data-attn-act="goto-exec" data-group="${esc(wd.group_id || "")}" data-task="${esc(wd.task_id || "")}">前往 03 执行产出进行人工裁决 →</button>
          </div>
        </div>`;
      }
      if (entry.kind === "l2_gate") {
        return `<div class="studio-attn-item">
          <strong style="font-size:14.5px;color:var(--gold-bright);">${esc(entry.title)}</strong>
          <div class="studio-attn-actions">
            <button type="button" class="sls-cta-attn" data-attn-act="goto-l2">前往制作排程确认 →</button>
          </div>
        </div>`;
      }
      if (entry.kind === "l2_blocked") {
        return `<div class="studio-attn-item">
          <strong style="font-size:14.5px;color:#ffb4a4;">${esc(entry.title)}</strong>
          <div style="font-size:12.5px;color:var(--text-sub);line-height:1.5;">请前往 02 制作排程查看受阻任务并人工裁决返工或恢复。</div>
          <div class="studio-attn-actions">
            <button type="button" class="sls-cta-attn is-danger" data-attn-act="goto-l2">前往 02 制作排程处置 →</button>
          </div>
        </div>`;
      }
      if (entry.kind === "budget_blocked") {
        const b = entry.data || {};
        const costInfo = b.cost_cap ? `费用 $${Number(b.cost_used || 0).toFixed(2)} / $${Number(b.cost_cap || 0).toFixed(2)}` : "";
        const callsInfo = b.calls_cap ? `调用 ${Number(b.calls_used || 0)} / ${Number(b.calls_cap || 0)} 次` : "";
        const usageStr = [costInfo, callsInfo].filter(Boolean).join(" · ");
        return `<div class="studio-attn-item">
          <div style="font-size:14px;font-weight:600;color:#ffb4a4;">⛔ 预算守卫已暂停执行</div>
          <div style="font-size:12.5px;color:var(--text-sub);line-height:1.5;">${esc(b.reason || "当前费用或调用次数已达预算上限。")}${usageStr ? `（${esc(usageStr)}）` : ""}</div>
          <div class="studio-attn-actions">
            <button type="button" class="sls-cta-attn" data-attn-act="goto-l2">前往 02 查看预算与恢复 →</button>
          </div>
        </div>`;
      }
      if (entry.kind === "qa_failed") {
        const q = entry.data || {};
        const reasonList = [
          ...(Array.isArray(q.blocking_reasons) ? q.blocking_reasons : []),
          ...(Array.isArray(q.release_blockers) ? q.release_blockers.filter((x) => !(q.blocking_reasons || []).includes(x)) : []),
        ].slice(0, 6);
        const qaFindings = Array.isArray(q.l2_findings) ? q.l2_findings.filter((f) => f && typeof f === "object") : [];
        const suggestedGroups = Array.isArray(q.suggested_reject_groups) && q.suggested_reject_groups.length
          ? q.suggested_reject_groups.filter(Boolean)
          : Array.from(new Set(qaFindings.map((f) => String(f.group_id || "").trim()).filter(Boolean)));
        const findingsPreviewHtml = qaFindings.length
          ? `<div style="margin:6px 0 8px;padding:8px 10px;border-radius:8px;border:1px solid rgba(224,108,85,0.45);background:rgba(196,90,69,0.12);" data-attn-qa-findings="${qaFindings.length}">
              <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;font-size:12px;margin-bottom:5px;">
                <strong style="color:#ffb4a4;">独立总 QA 审出问题（共 ${qaFindings.length} 条）${q.reviewer_model ? ` · ${esc(q.reviewer_model)}` : ""}</strong>
                ${suggestedGroups.length ? `<span style="color:var(--gold-bright,#e0b35c);">建议打回涉事组：${suggestedGroups.map((g) => `<code>${esc(g)}</code>`).join(" ")}</span>` : ""}
              </div>
              ${q.l2_summary ? `<div style="font-size:12px;color:var(--text-sub);margin-bottom:5px;">${esc(q.l2_summary)}</div>` : ""}
              <ul style="margin:0;padding-left:18px;font-size:12px;color:#ffd3c9;line-height:1.45;">
                ${qaFindings.slice(0, 3).map((f) => {
                  const sev = String(f.severity || "MAJOR").toUpperCase();
                  const owner = String(f.group_id || f.suspect_upstream_task_id || "").trim();
                  const loc = [owner, f.path].filter(Boolean).map((x) => `<code>${esc(x)}</code>`).join(" · ");
                  const det = String(f.detail || f.evidence || f.message || "存在待修质量问题").trim();
                  const fix = String(f.suggested_fix || "").trim();
                  return `<li><strong>[${esc(sev)}]</strong> ${loc ? `${loc}：` : ""}${esc(det.slice(0, 180))}${fix ? `（建议：${esc(fix.slice(0, 120))}）` : ""}</li>`;
                }).join("")}
              </ul>
              ${qaFindings.length > 3 ? `<div style="margin-top:4px;font-size:11.5px;color:var(--text-muted);">另有 ${qaFindings.length - 3} 条问题，前往 03 执行产出查看完整明细并一键打回返工。</div>` : ""}
            </div>`
          : "";
        return `<div class="studio-attn-item">
          <div style="font-size:14px;font-weight:600;color:#ffb4a4;">⚠ 终检未通过（QA-FINAL）</div>
          ${q.verdict_reason ? `<div style="font-size:12.5px;color:var(--text-sub);">${esc(q.verdict_reason)}</div>` : ""}
          ${q.l2_error ? `<div style="font-size:12px;color:#ffd3c9;">QA 评审报错：${esc(q.l2_error)}</div>` : ""}
          ${q.release_gate_error ? `<div style="font-size:12px;color:#ffd3c9;">发布硬门阻断：${esc(q.release_gate_error)}</div>` : ""}
          ${findingsPreviewHtml}
          ${reasonList.length ? `<ul style="margin:4px 0 6px 18px;padding:0;font-size:12px;color:#ffd3c9;line-height:1.45;">${reasonList.map((r) => `<li>${esc(formatBlockingReasonZh(r))}</li>`).join("")}</ul>` : ""}
          <div class="studio-attn-actions">
            <button type="button" class="sls-cta-attn is-danger" data-attn-act="goto-exec-total">前往 03 查看终检详情并打回返工 →</button>
            <button type="button" class="studio-btn" data-attn-act="goto-l2">前往 02 契约与治理</button>
          </div>
        </div>`;
      }
      if (entry.kind === "l3_total_acceptance") {
        const ta = entry.data || {};
        const notEligible = ta.release_eligible === false || (Array.isArray(ta.release_blockers) && ta.release_blockers.length > 0);
        return `<div class="studio-attn-item">
          <strong style="font-size:14.5px;color:var(--gold-bright);">✦ 总工程终检已就绪（待总验收）</strong>
          <div style="font-size:12.5px;color:var(--text-sub);line-height:1.5;">${notEligible ? "当前存在发布阻断项或非真实模式证据，请前往 03 核对后重跑终检或打回。" : "终检已通过，请前往 03 执行产出确认总验收发布（accept_total）。"}</div>
          <div class="studio-attn-actions">
            <button type="button" class="sls-cta-attn" data-attn-act="goto-exec">前往 03 总验收发布 →</button>
          </div>
        </div>`;
      }
      if (entry.kind === "ai_error") {
        const ae = entry.data;
        return `<div class="studio-attn-item">
          <div style="font-size:14px;font-weight:600;color:#ffb4a4;">模型调用失败：${esc(ae.title)}</div>
          <div style="font-size:12.5px;color:var(--text-sub);line-height:1.5;">${esc(ae.message)}${ae.model ? `（当前模型：<code>${esc(ae.model)}</code>）` : ""}</div>
          <div class="studio-attn-actions">
            <button type="button" class="sls-cta-attn" data-attn-act="failover-model" data-group="${esc(ae.group_id)}" data-task="${esc(ae.task_id)}" data-disc="${esc(ae.discipline || "")}" data-model="${esc(ae.model || "")}" data-err="${esc(ae.message || "")}" ${state.attentionBusy || isPaused ? "disabled" : ""} ${isPaused ? 'title="请先点击上方「▶ 恢复执行」再继续"' : ""}>⚡ 自动换池内下一个模型并继续</button>
            ${pausedAutorunHintHtml}
            <button type="button" class="studio-btn" data-attn-act="open-models">查看模型池</button>
          </div>
        </div>`;
      }
      if (entry.kind === "rejected_pkg") {
        const rp = entry.data;
        const isReq = rp.status === "SUSPENDED_REQ_DEFECT";
        const isReworkingThis = state.attentionBusy && state.attentionBusyAction === "rework-group" && state.attentionBusyGroup === rp.group_id;
        const pkgGuidanceKey = `pkg:${rp.group_id}`;
        const pkgGuidance = state.attentionFeedbacks[pkgGuidanceKey] || "";
        const reqDefects = Array.isArray(rp.requirement_defects) ? rp.requirement_defects.filter(Boolean) : [];
        const reqDefectsHtml = isReq && reqDefects.length
          ? `<ul style="margin:6px 0;padding-left:18px;font-size:12px;color:#ffd3c9;line-height:1.5;">${reqDefects.slice(0, 5).map((d) => {
              const acTag = d.ac_id ? `<code>${esc(d.ac_id)}</code> ` : "";
              const sym = d.failing_symbol_or_path ? `（${esc(d.failing_symbol_or_path)}）` : "";
              const ev = d.evidence || d.requirement_quote || "";
              const hint = d.fix_hint ? ` · 建议：${esc(String(d.fix_hint).slice(0, 180))}` : "";
              return `<li>${acTag}${esc(String(ev || d.defect_type || "需求冲突").slice(0, 200))}${sym}${hint}</li>`;
            }).join("")}</ul>`
          : "";
        const msg = isReq
          ? "自动检查发现需求描述本身有冲突（SUSPENDED_REQ_DEFECT），后端禁止盲目自动返工，请发起需求变更回流 01 策划修改后再重跑。"
          : rp.code === "E8_L2_QA_FAILED"
          ? "AI 写的代码/测试未通过自动验收，不需要你逐行查代码，点下方按钮直接让 AI 按意见自动返工即可。"
          : "自动构建或接口检查未通过，点下方按钮直接让 AI 返工修复。";
        const actionHtml = isReq
          ? `<button type="button" class="sls-cta-attn" data-attn-act="open-req-defect-cr" data-group="${esc(rp.group_id)}">✦ 前往需求变更（回流 01 改策划）→</button>
             <button type="button" class="studio-btn" data-attn-act="goto-l2">查看 02 制作排程</button>`
          : `<button type="button" class="sls-cta-attn ${isReworkingThis ? "is-busy-btn" : ""}" data-attn-act="rework-group" data-group="${esc(rp.group_id)}" ${state.attentionBusy || isPaused ? "disabled" : ""} ${isPaused ? 'title="请先点击上方「▶ 恢复执行」再继续"' : ""}>${isReworkingThis ? `<span class="sls-btn-spinner" aria-hidden="true"></span>正在返工执行中…` : `↻ 让 AI 自动返工重修`}</button><button type="button" class="studio-btn" data-attn-act="goto-exec" data-group="${esc(rp.group_id)}">前往 03 查看日志/换模 →</button>${pausedAutorunHintHtml}`;
        return `<div class="studio-attn-item" data-pkg-status="${esc(rp.status || "")}">
          <div style="font-size:14px;font-weight:600;color:${isReq ? "#ffb4a4" : "var(--gold-bright)"};">${isReq ? "需求缺陷挂起" : "自动检查未通过"}：${esc(rp.title)}</div>
          <div style="font-size:12.5px;color:var(--text-sub);line-height:1.5;">${esc(msg)}${rp.finding_count ? `（共 ${rp.finding_count} 条机器意见）` : ""}</div>
          ${reqDefectsHtml}
          ${rp.raw_detail ? `<details style="font-size:11.5px;color:var(--text-muted);"><summary style="cursor:pointer;">查看技术细节（仅工程排查用）</summary><pre style="white-space:pre-wrap;max-height:150px;overflow:auto;margin-top:6px;padding:8px;border-radius:6px;background:rgba(0,0,0,0.35);font-size:11px;">${esc(rp.raw_detail)}</pre></details>` : ""}
          ${!isReq ? `<div style="margin:6px 0 2px;">
            <label style="display:block;font-size:12px;color:var(--text-muted);margin-bottom:3px;">补充指导（选填，将随「让 AI 自动返工重修」带给 AI）</label>
            <input class="studio-attn-input" type="text" data-attn-fb="${esc(pkgGuidanceKey)}" data-attn-pkg-guidance="1" maxlength="2000" value="${esc(pkgGuidance)}" placeholder="选填：告诉 AI 这轮返工重点修什么…" ${state.attentionBusy || isPaused ? "disabled" : ""} />
          </div>` : ""}
          <div class="studio-attn-actions">${actionHtml}</div>
        </div>`;
      }
      if (entry.kind === "group_review") {
        const pg = entry.data;
        const isReworkingThis = state.attentionBusy && state.attentionBusyAction === "rework-group" && state.attentionBusyGroup === pg.group_id;
        return `<div class="studio-attn-item">
          <div style="font-size:14px;font-weight:600;color:var(--gold-bright);">需要处理：${esc(pg.title)}</div>
          <div style="font-size:12.5px;color:var(--text-sub);">${esc(pg.reason)}</div>
          <div class="studio-attn-actions">
            <button type="button" class="sls-cta-attn ${isReworkingThis ? "is-busy-btn" : ""}" data-attn-act="rework-group" data-group="${esc(pg.group_id)}" ${state.attentionBusy || isPaused ? "disabled" : ""} ${isPaused ? 'title="请先点击上方「▶ 恢复执行」再继续"' : ""}>${isReworkingThis ? `<span class="sls-btn-spinner" aria-hidden="true"></span>正在返工执行中…` : `↻ 自动返工继续`}</button>
            ${pausedAutorunHintHtml}
          </div>
        </div>`;
      }
      return "";
    }).join("");

    modal.innerHTML = `
      <div class="studio-attn-card ${hasDanger ? "is-danger" : ""}">
        <div class="studio-attn-head">
          <div class="studio-attn-title" id="studio-attn-title">${esc(headline)}</div>
          <button type="button" class="studio-btn" data-attn-act="dismiss">稍后处理 ✕</button>
        </div>
        <div class="studio-attn-body">${pauseBannerHtml}${bodyHtml}</div>
        <div class="studio-attn-foot">
          <span style="font-size:11.5px;color:var(--text-muted);">${isPaused ? "当前处于暂停态，收起后不会反复自动弹出；顶部状态条保留「▶ 恢复执行」与「⚡ 立即处理」入口。" : "收起后顶部状态条仍会保留「⚡ 立即处理」入口；有新任务暂停时会自动再弹出。"}</span>
          <button type="button" class="studio-btn" data-attn-act="dismiss">稍后处理（收起到顶部）</button>
        </div>
      </div>`;
    modal.classList.remove("hidden");
  }

  let _studioJobPollTimer = null;
  let _studioJobPollSeq = 0;

  function cancelStudioJobPoller() {
    _studioJobPollSeq += 1;
    if (_studioJobPollTimer) {
      clearTimeout(_studioJobPollTimer);
      _studioJobPollTimer = null;
    }
  }

  function formatStudioJobError(job) {
    const code = String(job?.error_code || "").trim();
    const stopDetail = String(job?.result?.stop_detail || job?.result?.stopped_reason || "").trim();
    const firstErr = Array.isArray(job?.result?.errors) && job.result.errors[0]
      ? String(job.result.errors[0].message || job.result.errors[0].error_code || "").trim()
      : "";
    const detail = stopDetail || firstErr || String(job?.error || job?.message || "").trim();
    const codeLabel = code === "ERR_AUTORUN_FAILED"
      ? "后台执行失败"
      : (code && BLOCKING_REASON_ZH[code] ? BLOCKING_REASON_ZH[code] : code);
    if (detail && codeLabel && !detail.includes(codeLabel)) {
      return `${codeLabel}：${detail}`;
    }
    return detail || codeLabel || "后台执行任务失败，请查看执行层详情";
  }

  async function syncL2AndUnlockNextWave(pid, { quiet = false, preserveOptimistic = false } = {}) {
    if (!pid) return null;
    if (state.attentionBusy && state.attentionBusyAction === "sync-next-wave") return null;
    const prevBusy = state.attentionBusy;
    if (!quiet) {
      state.attentionBusy = true;
      state.attentionBusyAction = "sync-next-wave";
      setOptimisticBusy(pid, "正在同步合流回执并解锁下一波…", { handoff: preserveOptimistic });
      renderStudioLiveStrip();
    } else if (preserveOptimistic) {
      setOptimisticBusy(pid, "波次已完成，正在同步合流回执并解锁下一波…", { handoff: true });
      renderStudioLiveStrip();
    }
    try {
      const submitResp = await fetch(`/orchestrator/api/projects/${encodeURIComponent(pid)}/control-jobs/step`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({}),
      });
      const submitData = await submitResp.json().catch(() => ({}));
      if (!submitResp.ok) {
        if (!quiet) toast(submitData.message || `同步失败 (${submitResp.status})`, "err");
        return null;
      }
      let result = submitData?.result || null;
      const jobId = submitData?.job_id;
      let stepJobTerminal = false;
      if (jobId && !["SUCCEEDED", "FAILED"].includes(String(submitData?.status || "").toUpperCase())) {
        state.optimisticBusy = {
          projectId: pid,
          jobId: String(jobId),
          group_id: "",
          handoff: Boolean(preserveOptimistic),
          label: preserveOptimistic ? "波次已完成，正在同步合流回执并解锁下一波…" : "正在同步合流回执并解锁下一波…",
          startedAt: state.optimisticBusy?.startedAt || Date.now(),
        };
        renderStudioLiveStrip();
        for (let i = 0; i < 60; i += 1) {
          await new Promise((r) => setTimeout(r, 800));
          const jr = await fetch(`/orchestrator/api/projects/${encodeURIComponent(pid)}/control-jobs/${encodeURIComponent(jobId)}`);
          if (!jr.ok) break;
          const jd = await jr.json().catch(() => ({}));
          const st = String(jd?.status || "").toUpperCase();
          if (st === "SUCCEEDED") {
            stepJobTerminal = true;
            result = jd?.result || {};
            break;
          }
          if (st === "FAILED") {
            stepJobTerminal = true;
            if (!preserveOptimistic) releaseOptimisticBusyForJob(pid, jobId);
            if (!quiet) toast(`同步解锁失败：${jd?.error || "未知错误"}`, "err");
            return null;
          }
        }
        if (stepJobTerminal && !preserveOptimistic) releaseOptimisticBusyForJob(pid, jobId);
      }
      const disp = result?.dispatched || {};
      const dispGroups = Array.isArray(disp.dispatched_groups) ? disp.dispatched_groups : [];
      const activated = Array.isArray(result?.settled?.activated_groups) ? result.settled.activated_groups : [];
      const settleErrors = Array.isArray(result?.settled?.errors) ? result.settled.errors : [];
      const pendingSpot = Array.isArray(result?.settled?.pending_spot_check) ? result.settled.pending_spot_check : [];
      if (settleErrors.length > 0) {
        const firstErr = settleErrors[0];
        toast(`同步结算 ${firstErr?.group_id || ""} 失败：${firstErr?.error || "未知错误"}`, "err");
      } else if (pendingSpot.length > 0) {
        toast(`执行组 ${pendingSpot.join("、")} 在制作排程存在待人工放行项，请前往「02 制作排程 → 待你确认」放行。`, "warn");
      } else if (disp.scenario_approval_required) {
        toast("已解锁下一波，请前往「02 制作排程」审批新增验收场景后继续。", "warn");
      } else if (dispGroups.length > 0) {
        toast(`已解锁并派发下一波：${dispGroups.join("、")}，可直接点击继续推进！`, "ok");
      } else if (!quiet) {
        if (activated.length > 0) {
          toast(`已激活 ${activated.join("、")}，暂无更多可立即派发组（请查看排程依赖）。`, "ok");
        } else if (disp.reason) {
          toast(disp.reason, "warn");
        } else {
          toast("已完成同步检查。", "ok");
        }
      }
      return result;
    } catch (err) {
      if (!quiet) toast(err?.message || "同步解锁失败", "err");
      return null;
    } finally {
      if (!quiet) {
        if (!preserveOptimistic && state.optimisticBusy && !state.optimisticBusy.jobId) state.optimisticBusy = null;
        state.attentionBusy = prevBusy;
        state.attentionBusyAction = "";
      }
      postToFrame("frame-execution", { type: "studio:refresh-execution" });
      postToFrame("frame-orchestrator", { type: "studio:shown" });
      await refreshStudioStatus({ skipLivePoll: true });
      await pollActiveProjectLive();
    }
  }

  function _isPausedApiError(err) {
    if (!err) return false;
    const code = String(err.code || err.error_code || err.data?.error_code || err.data?.code || "").trim().toUpperCase();
    const msg = String(err.message || "");
    return code === "ERR_EXEC_PAUSED" || (Number(err.status) === 409 && /paused|暂停|ERR_EXEC_PAUSED/i.test(`${code} ${msg}`));
  }

  function _isPausedJobResult(job) {
    if (!job || typeof job !== "object") return false;
    const res = job.result && typeof job.result === "object" ? job.result : {};
    const stoppedReason = String(res.stopped_reason || job.stopped_reason || "").trim().toLowerCase();
    const errCode = String(job.error_code || res.error_code || "").trim().toUpperCase();
    const firstErrCode = Array.isArray(res.errors) && res.errors[0]
      ? String(res.errors[0].error_code || res.errors[0].code || "").trim().toUpperCase()
      : "";
    return stoppedReason === "paused" || errCode === "ERR_EXEC_PAUSED" || firstErrCode === "ERR_EXEC_PAUSED";
  }

  function startStudioJobPoller(pid, jobId, label = "后台执行") {
    if (!pid || !jobId) return;
    cancelStudioJobPoller();
    const mySeq = _studioJobPollSeq;
    let attempts = 0;
    const maxAttempts = 600;
    const intervalMs = 2500;

    const tick = async () => {
      if (mySeq !== _studioJobPollSeq) return;
      if (resolveLiveProjectId() !== pid) {
        cancelStudioJobPoller();
        return;
      }
      attempts += 1;
      try {
        const resp = await fetch(`/execution/api/projects/${encodeURIComponent(pid)}/execution/jobs/${encodeURIComponent(jobId)}`);
        if (mySeq !== _studioJobPollSeq || resolveLiveProjectId() !== pid) return;
        if (!resp.ok) {
          if (resp.status === 409) {
            const errData = await resp.json().catch(() => ({}));
            const errCode = String(errData?.error_code || errData?.code || "").trim().toUpperCase();
            if (errCode === "ERR_EXEC_PAUSED" || /paused|暂停/i.test(String(errData?.message || errData?.stop_detail || ""))) {
              cancelStudioJobPoller();
              releaseOptimisticBusyForJob(pid, jobId);
              if (state.continuousRunPid === pid) state.continuousRunPid = "";
              const pauseMsg = String(errData?.stop_detail || errData?.message || "").trim()
                || `${label}已暂停：执行层处于暂停态，请先点击「▶ 恢复执行」再继续。`;
              toast(pauseMsg, "warn");
              postToFrame("frame-execution", { type: "studio:refresh-execution" });
              void pollActiveProjectLive();
              renderStudioLiveStrip();
              return;
            }
          }
          if (resp.status === 404 || attempts >= maxAttempts) {
            cancelStudioJobPoller();
            releaseOptimisticBusyForJob(pid, jobId);
            renderStudioLiveStrip();
            return;
          }
        } else {
          const job = await resp.json().catch(() => ({}));
          if (mySeq !== _studioJobPollSeq || resolveLiveProjectId() !== pid) return;
          if (job?.status === "failed") {
            cancelStudioJobPoller();
            releaseOptimisticBusyForJob(pid, jobId);
            if (state.continuousRunPid === pid) state.continuousRunPid = "";
            if (_isPausedJobResult(job)) {
              const pauseDetail = String(job?.result?.stop_detail || job?.message || job?.error || "").trim()
                || `${label}已暂停：当前项目处于暂停态，请先点击「▶ 恢复执行」再继续。`;
              toast(pauseDetail, "warn");
              postToFrame("frame-execution", { type: "studio:refresh-execution" });
              void pollActiveProjectLive();
              renderStudioLiveStrip();
              return;
            }
            const outcome = classifyStudioJobOutcome(job, label);
            if (outcome.pausedForHuman) {
              // 优雅承接人工审批/裁决/重试耗尽：温和醒目提示而非红框错误，并打开人工待处理入口
              toast(outcome.message, "warn");
              openHumanAttentionAfterPause(pid);
            } else {
              toast(`${label}失败：${formatStudioJobError(job)}`, "err");
            }
            postToFrame("frame-execution", { type: "studio:refresh-execution" });
            void pollActiveProjectLive();
            return;
          }
          if (job?.status === "succeeded") {
            cancelStudioJobPoller();
            if (_isPausedJobResult(job)) {
              releaseOptimisticBusyForJob(pid, jobId);
              if (state.continuousRunPid === pid) state.continuousRunPid = "";
              const pauseDetail = String(job?.result?.stop_detail || job?.message || "").trim()
                || `${label}已暂停：当前项目处于暂停态，请先点击「▶ 恢复执行」再继续。`;
              toast(pauseDetail, "warn");
              postToFrame("frame-execution", { type: "studio:refresh-execution" });
              void pollActiveProjectLive();
              renderStudioLiveStrip();
              return;
            }
            const outcome = classifyStudioJobOutcome(job, label);
            if (outcome.pausedForHuman) {
              releaseOptimisticBusyForJob(pid, jobId);
              if (state.continuousRunPid === pid) state.continuousRunPid = "";
              toast(outcome.message, "warn");
              openHumanAttentionAfterPause(pid);
              postToFrame("frame-execution", { type: "studio:refresh-execution" });
              void (async () => {
                await syncL2AndUnlockNextWave(pid, { quiet: true });
                if (resolveLiveProjectId() !== pid) return;
                openHumanAttentionAfterPause(pid);
              })();
              return;
            }
            const note = String(job?.result?.stop_detail || "").trim();
            if (note) {
              toast(`${label}完成：${note}`, "ok");
            }
            const isContinuousHandoff = Boolean(state.continuousRunPid && state.continuousRunPid === pid);
            if (isContinuousHandoff) {
              setOptimisticBusy(pid, "波次已完成，正在同步合流回执并解锁下一波…", {
                jobId: `handoff:${jobId}`,
                handoff: true,
              });
              renderStudioLiveStrip();
            } else {
              releaseOptimisticBusyForJob(pid, jobId);
            }
            // L3 组/波次完成后，自动触发 L2 同步接收回执并解锁下一波；若无中断且持续模式开启则默认自动续跑！
            void (async () => {
              const clearHandoffBusy = () => {
                if (state.optimisticBusy && state.optimisticBusy.projectId === pid && state.optimisticBusy.handoff) {
                  state.optimisticBusy = null;
                }
              };
              const stepRes = await syncL2AndUnlockNextWave(pid, {
                quiet: true,
                preserveOptimistic: isContinuousHandoff,
              });
              if (resolveLiveProjectId() !== pid) {
                clearHandoffBusy();
                return;
              }
              const nextBundle = buildAttentionBundle();
              if (nextBundle.items.length > 0) {
                state.continuousRunPid = "";
                clearHandoffBusy();
                renderStudioLiveStrip();
                return;
              }
              const lsNow = state.liveStatus && state.liveStatus.project_id === pid ? state.liveStatus : null;
              const totG = Number(lsNow?.total_groups || 0);
              const mrgG = Number(lsNow?.merged_groups || 0);
              if (totG > 0 && mrgG >= totG) {
                state.continuousRunPid = "";
                clearHandoffBusy();
                toast("🎉 全部制作组已合流完成！可前往检查试玩或终检封版。", "ok");
                renderStudioLiveStrip();
                return;
              }
              const settleErrs = Array.isArray(stepRes?.settled?.errors) ? stepRes.settled.errors : [];
              if (settleErrs.length > 0 || stepRes?.dispatched?.scenario_approval_required) {
                state.continuousRunPid = "";
                clearHandoffBusy();
                renderStudioLiveStrip();
                return;
              }
              const nextRunnable = Array.isArray(lsNow?.runnable_groups) ? lsNow.runnable_groups : [];
              const nowBusy = Boolean(lsNow?.busy) || _hasActiveAutoruns(lsNow?.active_autoruns);
              if (state.continuousRunPid === pid && !lsNow?.paused && !nowBusy && nextRunnable.length > 0) {
                if (nextRunnable.length >= 2) {
                  void handleStudioLiveAction("run-wave", "", "");
                } else {
                  void handleStudioLiveAction("run-next", nextRunnable[0].group_id || "", "");
                }
              } else {
                clearHandoffBusy();
                renderStudioLiveStrip();
              }
            })();
            return;
          }
        }
      } catch (_) {
        /* ignore transient fetch errors while polling */
      }
      if (attempts >= maxAttempts || mySeq !== _studioJobPollSeq) {
        cancelStudioJobPoller();
        releaseOptimisticBusyForJob(pid, jobId);
        renderStudioLiveStrip();
        return;
      }
      _studioJobPollTimer = setTimeout(tick, intervalMs);
    };
    _studioJobPollTimer = setTimeout(tick, intervalMs);
  }

  async function pollActiveProjectLive() {
    if (typeof document !== "undefined" && document.hidden) return;
    const pid = resolveLiveProjectId();
    if (!pid || state.deletingProjects[pid]) {
      renderStudioLiveStrip();
      return;
    }
    const reqSeq = ++state._livePollReqSeq;
    let livePayload = null;
    if (shouldPollL3ForProject(pid)) {
      try {
        const resp = await fetch(`/execution/api/projects/${encodeURIComponent(pid)}/live-status`);
        if (pid !== resolveLiveProjectId()) return;
        if (reqSeq < state._livePollAppliedSeq) return;
        if (resp.ok) {
          const payload = await resp.json();
          if (pid !== resolveLiveProjectId()) return;
          if (reqSeq < state._livePollAppliedSeq) return;
          const inClock = Number(payload?.state_clock || 0);
          const inEvSeq = Number(payload?.last_event_seq ?? -1);
          if (
            state.liveStatus &&
            state.liveStatus.project_id === pid &&
            inClock > 0 &&
            state._liveAppliedClock > 0 &&
            inClock < state._liveAppliedClock
          ) {
            return;
          }
          state._livePollAppliedSeq = reqSeq;
          if (inClock > 0) state._liveAppliedClock = Math.max(state._liveAppliedClock, inClock);
          if (inEvSeq >= 0) state._liveAppliedEventSeq = Math.max(state._liveAppliedEventSeq, inEvSeq);
          livePayload = payload;
          state.liveStatus = payload;
          state.liveStatusPid = pid;
          _updateBusyHoldFromLive(pid, payload);
        } else if (resp.status === 404) {
          if (pid !== resolveLiveProjectId()) return;
          if (reqSeq < state._livePollAppliedSeq) return;
          state._livePollAppliedSeq = reqSeq;
          if (state.liveStatusPid === pid || (state.liveStatus && state.liveStatus.project_id === pid)) {
            state.liveStatus = null;
          }
          state.liveStatusPid = pid;
          state._busyHold = null;
        }
      } catch (_) {
        /* ignore transient */
      }
    } else {
      if (reqSeq < state._livePollAppliedSeq) return;
      state._livePollAppliedSeq = reqSeq;
      if (state.liveStatus && state.liveStatus.project_id === pid) {
        state.liveStatus = null;
      }
      state.liveStatusPid = pid;
      state._busyHold = null;
    }
    if (pid !== resolveLiveProjectId()) return;
    if (reqSeq < state._livePollAppliedSeq) return;
    // 202 异步提交后的乐观忙碌态：看到后端真实 busy===true 才释放（或 20s 兜底自动过期）
    syncOptimisticBusyWithLive(pid, livePayload);
    if (livePayload) {
      const liveSig = _liveStatusDagSignature(livePayload);
      const changed = state._liveDagSigPid !== pid || state._liveDagSig !== liveSig;
      state._liveDagSigPid = pid;
      state._liveDagSig = liveSig;
      if (changed && state.activeLayer === "orchestrator") {
        postToFrame("frame-orchestrator", {
          type: "studio:live-status-changed",
          project_id: pid,
          live_status: livePayload,
        });
      }
    }
    renderStudioLiveStrip();
    const bundle = buildAttentionBundle();
    const dismissed = readDismissedAttnKey();
    const isProjectPaused = Boolean(bundle.ls?.paused);
    if (!isProjectPaused && bundle.items.length > 0 && bundle.key && bundle.key !== dismissed && !state.activeOverlay && !state.attentionOpen) {
      state.attentionOpen = true;
    }
    if (bundle.items.length === 0 && state.attentionOpen) {
      state.attentionOpen = false;
    }
    // 避免用户在输入框打字时重绘丢焦点
    const activeEl = typeof document !== "undefined" ? document.activeElement : null;
    const typingInModal = Boolean(activeEl && activeEl.closest && activeEl.closest("#studio-attention-modal"));
    if (!typingInModal) {
      renderAttentionModal();
    }
  }

  function _liveStatusDagSignature(payload) {
    const p = payload && typeof payload === "object" ? payload : {};
    const listSig = (list, mapFn) =>
      Array.isArray(list) ? list.map(mapFn).filter(Boolean).sort().join(",") : "";
    const itemStateSig = p.item_states && typeof p.item_states === "object"
      ? Object.keys(p.item_states).sort().map((gid) => {
          const taskMap = p.item_states[gid] && typeof p.item_states[gid] === "object" ? p.item_states[gid] : {};
          return `${gid}:${Object.keys(taskMap).sort().map((tid) => {
            const raw = taskMap[tid];
            const state = typeof raw === "string" ? raw : (raw && typeof raw === "object" ? raw.state : "");
            return `${tid}=${String(state || "")}`;
          }).join(",")}`;
        }).join("|")
      : "";
    return [
      String(p.project_id || ""),
      p.paused ? "paused" : "running",
      p.paused_by_cancel_inflight ? "cancel" : "normal",
      String(p.pause_reason || ""),
      String(p.busy ? 1 : 0),
      String(p.merged_groups ?? ""),
      String(p.total_groups ?? ""),
      String(p.total_tasks ?? ""),
      String(p.approved_tasks ?? ""),
      String(p.integration?.state || ""),
      String(p.integration?.counts?.merged ?? ""),
      listSig(p.executing, (e) => `${e?.group_id || ""}:${e?.task_id || ""}:${e?.title || ""}`),
      itemStateSig,
      listSig(p.pending_reviews, (e) => `${e?.group_id || ""}:${e?.task_id || ""}`),
      listSig(p.waiting_dispositions, (e) => `${e?.group_id || ""}:${e?.task_id || ""}:${e?.kind || ""}`),
      listSig(p.pending_group_reviews, (e) => `${e?.group_id || ""}`),
      listSig(p.ai_errors, (e) => `${e?.group_id || ""}:${e?.task_id || ""}`),
      listSig(p.rejected_packages, (e) => `${e?.group_id || ""}:${e?.status || ""}`),
    ].join("~");
  }

  async function handleStudioLiveAction(action, groupId, taskId, extra = {}) {
    const pid = resolveLiveProjectId();
    if (!pid) return;
    const isCurrentPaused = Boolean(state.liveStatus && state.liveStatus.project_id === pid && state.liveStatus.paused);
    if (action === "failover-model") {
      if (state.attentionBusy) return;
      if (isCurrentPaused) {
        toast("当前项目处于暂停态，请先点击上方「▶ 恢复执行」再继续。", "warn");
        return;
      }
      state.attentionBusy = true;
      renderStudioLiveStrip();
      renderAttentionModal();
      try {
        const res = await apiPost("/api/studio/model-pool/failover", {
          project_id: pid,
          failed_model: extra.model || "",
          role_key: extra.disc ? `exec::producer:${extra.disc}` : "",
          error_message: extra.err || "",
          retry_group_id: groupId || "",
          approve_pending: false,
          max_workers: 2,
        });
        const fo = res?.failover || {};
        const ar = res?.autorun && typeof res.autorun === "object" ? res.autorun : null;
        if (res?.ok && fo.new_model) {
          if (ar?.job_id && ar.accepted !== false) {
            const label = `换模后继续执行 ${groupId || ""}`.trim();
            setOptimisticBusy(pid, label, { jobId: String(ar.job_id), group_id: groupId || "" });
            startStudioJobPoller(pid, String(ar.job_id), label);
            toast(
              `已切至健康模型 ${fo.new_model}，后台任务（${String(ar.job_id).slice(0, 8)}）已启动…`,
              "ok"
            );
            state.attentionOpen = false;
            renderAttentionModal();
          } else if (ar && ar.accepted === false) {
            const rejReason = String(ar.error || ar.message || ar.error_code || ar.status || "请手动重试").trim();
            toast(
              `已切至健康模型 ${fo.new_model}，但自动重跑未受理（${rejReason}），请手动重试。`,
              "warn"
            );
          } else {
            toast(
              `已自动从 ${fo.failed_model || "失效模型"} 切至池内下一个健康模型 ${fo.new_model} 并继续执行！`,
              "ok"
            );
            state.attentionOpen = false;
            renderAttentionModal();
          }
        } else {
          toast("模型池内暂无可自动切换的备用健康模型，请先打开模型中心扫描/测通。", "err");
        }
      } catch (err) {
        toast(err.message || "自动切换模型失败", "err");
      } finally {
        state.attentionBusy = false;
        void pollActiveProjectLive();
      }
      return;
    }
    if (action === "open-req-defect-cr") {
      const ls = state.liveStatus && state.liveStatus.project_id === pid ? state.liveStatus : null;
      const rp = (ls?.rejected_packages || []).find((p) => p && p.group_id === groupId && p.status === "SUSPENDED_REQ_DEFECT") || null;
      const defects = Array.isArray(rp?.requirement_defects) ? rp.requirement_defects.filter(Boolean) : [];
      const probLines = defects.length
        ? defects.map((d) => `[${d.ac_id || d.defect_type || "REQ"}] ${d.evidence || d.requirement_quote || ""}${d.failing_symbol_or_path ? ` (${d.failing_symbol_or_path})` : ""}`).join("\n")
        : String(rp?.raw_detail || `执行组 ${groupId || ""} 因需求缺陷挂起（SUSPENDED_REQ_DEFECT），需调整需求定义。`).slice(0, 800);
      const hintLines = defects.map((d) => d.fix_hint).filter(Boolean).join("；");
      dismissAttentionModal();
      switchLayer("orchestrator", { projectId: pid });
      setTimeout(() => {
        postToFrame("frame-orchestrator", {
          type: "studio:open-cr-modal",
          project_id: pid,
          group_id: groupId || "",
          prefill: {
            trigger_source: "verification_escalation",
            use_v2: true,
            problem_statement: probLines,
            requested_delta: hintLines || `请针对 ${groupId || "受阻组"} 的需求冲突修订策划并生成新版本。`,
          },
        });
      }, 80);
      return;
    }
    if (action === "open-modal") {
      state.attentionOpen = true;
      renderAttentionModal();
      return;
    }
    if (action === "dismiss") {
      dismissAttentionModal();
      return;
    }
    if (action === "goto-exec-total") {
      dismissAttentionModal();
      closeBlockerDetailsModal();
      switchLayer("execution", { projectId: pid });
      setTimeout(() => {
        postToFrame("frame-execution", { type: "studio:focus-total", project_id: pid });
      }, 80);
      return;
    }
    if (action === "goto-exec") {
      dismissAttentionModal();
      switchLayer("execution", { projectId: pid, groupId: groupId || "" });
      return;
    }
    if (action === "goto-l2") {
      dismissAttentionModal();
      switchLayer("orchestrator", { projectId: pid });
      return;
    }
    if (action === "open-models") {
      dismissAttentionModal();
      openModelsPanel({ refresh: false });
      return;
    }
    if (action === "stop-continuous") {
      state.continuousRunPid = "";
      toast("已设为本波完成后暂停，不再自动启动下一波。", "ok");
      renderStudioLiveStrip();
      return;
    }
    if (action === "l2-pause") {
      if (state.attentionBusy) return;
      state.attentionBusy = true;
      state.attentionBusyAction = "l2-pause";
      renderStudioLiveStrip();
      try {
        await apiPost(`/orchestrator/api/projects/${encodeURIComponent(pid)}/control/pause`, {});
        toast("已暂停当前项目制作（编排层与执行层已暂停）。", "ok");
      } catch (err) {
        toast(err.message || "暂停制作失败", "err");
      } finally {
        state.attentionBusy = false;
        state.attentionBusyAction = "";
        postToFrame("frame-execution", { type: "studio:refresh-execution" });
        postToFrame("frame-orchestrator", { type: "studio:shown" });
        await refreshStudioStatus();
        await pollActiveProjectLive();
      }
      return;
    }
    if (action === "resume-execution") {
      if (state.attentionBusy) return;
      state.attentionBusy = true;
      state.attentionBusyAction = "resume-execution";
      renderStudioLiveStrip();
      renderAttentionModal(true);
      let resumed = false;
      try {
        await apiPost(`/orchestrator/api/projects/${encodeURIComponent(pid)}/control/resume`, {});
        resumed = true;
        toast("已恢复执行，编排层与执行层将继续推进后续制作任务。", "ok");
      } catch (err) {
        toast(`恢复执行失败：${err?.message || "请求未成功，请稍后重试"}`, "err");
      } finally {
        state.attentionBusy = false;
        state.attentionBusyAction = "";
        if (resumed) {
          // 立即刷新 live-status 与当前层 iframe，避免界面停留在旧的暂停态。
          postToFrame("frame-execution", { type: "studio:refresh-execution" });
          postToFrame("frame-orchestrator", { type: "studio:shown" });
          await refreshStudioStatus();
          await pollActiveProjectLive();
        }
        renderStudioLiveStrip();
        renderAttentionModal(true);
      }
      return;
    }
    if (action === "l2-cancel-running") {
      if (state.attentionBusy) return;
      state.attentionBusy = true;
      state.attentionBusyAction = "l2-cancel-running";
      renderStudioLiveStrip();
      try {
        await apiPost(`/orchestrator/api/projects/${encodeURIComponent(pid)}/control/cancel_running`, {});
        if (state.continuousRunPid === pid) state.continuousRunPid = "";
        cancelStudioJobPoller();
        state.optimisticBusy = null;
        toast("已停止当前在途执行任务，并关闭持续自动制作。", "ok");
      } catch (err) {
        toast(err.message || "停止当前任务失败", "err");
      } finally {
        state.attentionBusy = false;
        state.attentionBusyAction = "";
        postToFrame("frame-execution", { type: "studio:refresh-execution" });
        postToFrame("frame-orchestrator", { type: "studio:shown" });
        await refreshStudioStatus();
        await pollActiveProjectLive();
      }
      return;
    }
    if (action === "sync-next-wave") {
      state.continuousRunPid = pid;
      const stepRes = await syncL2AndUnlockNextWave(pid, { quiet: false });
      const nextBundle = buildAttentionBundle();
      const lsNow = state.liveStatus && state.liveStatus.project_id === pid ? state.liveStatus : null;
      const nextRunnable = Array.isArray(lsNow?.runnable_groups) ? lsNow.runnable_groups : [];
      const nowBusy = Boolean(lsNow?.busy) || _hasActiveAutoruns(lsNow?.active_autoruns);
      if (
        state.continuousRunPid === pid &&
        nextBundle.items.length === 0 &&
        !(stepRes?.settled?.errors?.length) &&
        !stepRes?.dispatched?.scenario_approval_required &&
        !nowBusy &&
        nextRunnable.length > 0
      ) {
        if (nextRunnable.length >= 2) {
          void handleStudioLiveAction("run-wave", "", "");
        } else {
          void handleStudioLiveAction("run-next", nextRunnable[0].group_id || "", "");
        }
      }
      return;
    }
    if (action === "run-wave" || action === "run-next") {
      if (isCurrentPaused) {
        if (state.continuousRunPid === pid) state.continuousRunPid = "";
        toast("当前项目处于暂停态，请先点击「▶ 恢复执行」再继续。", "warn");
        return;
      }
      state.continuousRunPid = pid;
      const modes = resolveEffectiveModes(state.studioStatus);
      const activeLink = (state.studioStatus?.links || []).find((x) => x && x.project_id === pid) || null;
      if (activeLink?.l2_state === "AWAITING_TECH_CONFIRM") {
        toast("请先前往「制作排程」选择并确认技术栈（HTML5 Web / Godot 4），再开始执行。", "warn");
        return;
      }
      const execMode = modes.layers?.execution?.mode || modes.overall;
      const ms = state.studioStatus?.models_summary;
      const isLiveExec = execMode === "live" || (execMode === "mixed" && modes.rawMode !== "mock");
      if (isLiveExec && ms && (Number(ms.enabled_count || 0) <= 0 || ms.has_live_models === false)) {
        toast("当前处于真实模型模式，但尚未启用可用的健康模型。请先打开「模型中心」配置并测通模型后再开始。", "warn");
        return;
      }
    }
    if (action === "run-wave") {
      if (state.attentionBusy) return;
      const runnableCnt = Math.min(4, Math.max(2, (state.liveStatus?.runnable_groups || []).length));
      state.attentionBusy = true;
      state.attentionBusyAction = "run-wave";
      state.attentionBusyGroup = "";
      const waveLabel = `正在并行推进 ${runnableCnt} 组任务…`;
      setOptimisticBusy(pid, waveLabel);
      let keepOptimisticOnExit = false;
      renderStudioLiveStrip();
      renderAttentionModal(true);
      try {
        const res = await apiPost(`/execution/api/projects/${encodeURIComponent(pid)}/execution/autorun_wave`, {
          max_parallel_groups: 4,
          approve_pending: false,
          max_workers_per_group: 2,
        });
        const errs = Array.isArray(res?.errors) ? res.errors : [];
        const steps = Array.isArray(res?.steps) ? res.steps : [];
        const deliv = Array.isArray(res?.delivered_groups) ? res.delivered_groups : [];
        const pend = Array.isArray(res?.pending_review_groups) ? res.pending_review_groups : [];
        const failed = Array.isArray(res?.failed_groups) ? res.failed_groups : [];
        const wdInfo = _extractWaitingDispositionInfo(res);
        const stopReason = String(res?.stopped_reason || "").trim();
        const isAsyncJob = res?.status === "queued" || res?.status === "running" || Boolean(res?.job_id && res?.status !== "succeeded" && res?.status !== "failed");
        if (isAsyncJob) {
          // 202 异步作业：保持乐观忙碌态，直到后端真实 busy===true / 该 jobId 终态 / 20s 兜底
          keepOptimisticOnExit = true;
          if (res?.job_id) {
            const jobId = String(res.job_id);
            state.optimisticBusy = {
              projectId: pid,
              jobId,
              group_id: "",
              label: waveLabel,
              startedAt: state.optimisticBusy?.startedAt || Date.now(),
            };
          }
          toast(`已提交并行波次（最多 ${runnableCnt} 组），AI 正在后台同步推进…`, "ok");
          if (res?.job_id) startStudioJobPoller(pid, res.job_id, "并行波次推进");
          state.attentionOpen = false;
          renderAttentionModal(true);
        } else if (wdInfo.groups.length > 0 && errs.length === 0 && deliv.length === 0 && pend.length === 0) {
          const grpTxt = wdInfo.groups.slice(0, 3).join("、") + (wdInfo.groups.length > 3 ? " 等" : "");
          const itemTxt = wdInfo.items.length ? `共 ${wdInfo.items.length} 项任务` : "";
          toast(`当前有 ${wdInfo.groups.length} 组（${grpTxt}）${itemTxt}等待人工裁决，请先处理待裁决项后再继续。`, "warn");
          openHumanAttentionAfterPause(pid);
        } else if (stopReason === "paused") {
          if (state.continuousRunPid === pid) state.continuousRunPid = "";
          toast(String(res?.stop_detail || "").trim() || "执行已暂停，请先点击「▶ 恢复执行」再继续。", "warn");
        } else if (errs.length > 0 || (stopReason && steps.length === 0 && deliv.length === 0 && pend.length === 0)) {
          const readableStop = stopReason === "no_runnable_groups"
            ? "当前暂无可直接推进的制作组，请检查排程或待处理项"
            : stopReason;
          const msg = readableStop || errs[0]?.message || errs[0]?.error_code || "并行推进未完成，请查看详情";
          toast(msg, errs.length > 0 || failed.length > 0 ? "err" : "warn");
        } else {
          const parts = [];
          if (deliv.length) parts.push(`已交付 ${deliv.length} 组`);
          if (pend.length) parts.push(`${pend.length} 组待审核`);
          if (wdInfo.groups.length) parts.push(`${wdInfo.groups.length} 组等待人工裁决`);
          if (failed.length) parts.push(`${failed.length} 组需处理`);
          toast(parts.length ? `并行波次推进完成：${parts.join(" · ")}` : "已触发并行波次并推进", (failed.length || wdInfo.groups.length) ? "warn" : "ok");
          if (wdInfo.groups.length > 0) {
            openHumanAttentionAfterPause(pid);
          } else if (!failed.length) {
            state.attentionOpen = false;
            renderAttentionModal(true);
          }
        }
      } catch (err) {
        if (_isPausedApiError(err)) {
          if (state.continuousRunPid === pid) state.continuousRunPid = "";
          toast(err.message || "当前项目处于暂停态，请先点击「▶ 恢复执行」再继续。", "warn");
        } else {
          toast(err.message || "启动并行推进失败", "err");
        }
      } finally {
        if (!keepOptimisticOnExit) state.optimisticBusy = null;
        state.attentionBusy = false;
        state.attentionBusyAction = "";
        state.attentionBusyGroup = "";
        postToFrame("frame-execution", { type: "studio:refresh-execution" });
        void pollActiveProjectLive();
      }
      return;
    }
    if (action === "run-next" || action === "rework-group") {
      if (state.attentionBusy || !groupId) return;
      if (isCurrentPaused) {
        if (state.continuousRunPid === pid) state.continuousRunPid = "";
        toast("当前项目处于暂停态，请先点击上方「▶ 恢复执行」再继续。", "warn");
        return;
      }
      const isRework = action === "rework-group";
      const reworkGuidance = isRework
        ? String(state.attentionFeedbacks[`pkg:${groupId}`] || "").trim().slice(0, 2000)
        : "";
      state.attentionBusy = true;
      state.attentionBusyAction = action;
      state.attentionBusyGroup = groupId;
      const nextLabel = isRework ? `正在让 AI 自动返工 ${groupId}…` : `正在推进 ${groupId}…`;
      setOptimisticBusy(pid, nextLabel, { group_id: groupId });
      let keepOptimisticOnExit = false;
      renderStudioLiveStrip();
      renderAttentionModal(true);
      try {
        const payload = isRework
          ? {
              group_id: groupId,
              approve_pending: false,
              force_rework_pending: true,
              reset_retries: true,
              max_workers: 2,
              ...(reworkGuidance ? { guidance: reworkGuidance } : {}),
            }
          : {
              group_id: groupId,
              approve_pending: false,
              max_workers: 2,
            };
        const res = await apiPost(`/execution/api/projects/${encodeURIComponent(pid)}/execution/autorun`, payload);
        const errs = Array.isArray(res?.errors) ? res.errors : [];
        const steps = Array.isArray(res?.steps) ? res.steps : [];
        const stopReason = String(res?.stopped_reason || "").trim();
        const isAsyncJob = res?.status === "queued" || res?.status === "running" || Boolean(res?.job_id && res?.status !== "succeeded" && res?.status !== "failed");
        if (isAsyncJob) {
          keepOptimisticOnExit = true;
          if (res?.job_id) {
            const jobId = String(res.job_id);
            state.optimisticBusy = {
              projectId: pid,
              jobId,
              group_id: groupId,
              label: nextLabel,
              startedAt: state.optimisticBusy?.startedAt || Date.now(),
            };
          }
          toast(isRework ? `已触发返工并在后台执行 ${groupId}…` : `已启动 ${groupId}，AI 正在后台执行…`, "ok");
          if (res?.job_id) startStudioJobPoller(pid, res.job_id, isRework ? `自动返工 ${groupId}` : `推进 ${groupId}`);
          state.attentionOpen = false;
          renderAttentionModal(true);
        } else if (stopReason === "paused") {
          if (state.continuousRunPid === pid) state.continuousRunPid = "";
          toast(String(res?.stop_detail || "").trim() || "执行已暂停，请先点击「▶ 恢复执行」再继续。", "warn");
        } else if (errs.length > 0 || (stopReason && steps.length === 0)) {
          const fallbackMsg = isRework ? "返工未推进，请查看详情" : "未推进任务，请查看详情";
          const msg = stopReason || errs[0]?.message || errs[0]?.error_code || fallbackMsg;
          toast(msg, errs.length > 0 ? "err" : "warn");
        } else {
          toast(
            isRework
              ? (steps.length > 0 ? `已完成返工推进（${steps.length} 步）` : "已触发返工并推进")
              : (steps.length > 0 ? `已推进 ${groupId}（${steps.length} 步）` : `已启动 ${groupId} 并推进`),
            "ok"
          );
          state.attentionOpen = false;
          renderAttentionModal(true);
        }
      } catch (err) {
        if (_isPausedApiError(err)) {
          if (state.continuousRunPid === pid) state.continuousRunPid = "";
          toast(err.message || "当前项目处于暂停态，请先点击上方「▶ 恢复执行」再继续。", "warn");
        } else {
          toast(err.message || (isRework ? "自动返工失败" : "启动失败"), "err");
        }
      } finally {
        if (!keepOptimisticOnExit) state.optimisticBusy = null;
        state.attentionBusy = false;
        state.attentionBusyAction = "";
        state.attentionBusyGroup = "";
        postToFrame("frame-execution", { type: "studio:refresh-execution" });
        void pollActiveProjectLive();
      }
      return;
    }
    if (action === "approve" || action === "reject") {
      const ls = state.liveStatus;
      const rev = (ls?.pending_reviews || []).find((r) => r.group_id === groupId && r.task_id === taskId);
      if (!rev) {
        toast("该审核项状态已变化，正在刷新…", "err");
        void pollActiveProjectLive();
        return;
      }
      const reason = String(state.attentionFeedbacks[taskId] || "").trim();
      if (action === "reject" && !reason) {
        toast("请先填写修改意见再点「退回重做」", "err");
        return;
      }
      state.attentionBusy = true;
      renderAttentionModal();
      try {
        await apiPost(`/execution/api/projects/${encodeURIComponent(pid)}/execution/${action}`, {
          spec_version: rev.spec_version || ls.spec_version,
          group_id: rev.group_id,
          authorization_id: rev.authorization_id,
          task_id: rev.task_id,
          expected_revision: rev.state_revision,
          artifact_version: rev.version,
          sha256: rev.artifact_sha256,
          reason,
          command_id: (globalThis.crypto?.randomUUID?.() || `studio-${Date.now()}`),
        });
        delete state.attentionFeedbacks[taskId];
        toast(action === "approve" ? `已批准 ${rev.title}！` : `已退回 ${rev.title}，等待重做`, "ok");
        await pollActiveProjectLive();
      } catch (err) {
        toast(err.message || "提交审核失败", "err");
      } finally {
        state.attentionBusy = false;
        renderAttentionModal();
      }
    }
  }

  function bindAttentionEvents() {
    const verifBanner = ensureVerificationBanner();
    if (verifBanner && !verifBanner._truthBound) {
      verifBanner._truthBound = true;
      verifBanner.addEventListener("click", (ev) => {
        const trigger = ev.target?.closest?.("[data-truth-act]");
        if (!trigger) return;
        if (trigger.dataset?.truthAct === "open-blocker-modal") {
          openBlockerDetailsModal();
        }
      });
    }
    const blockerModal = ensureBlockerDetailsModal();
    if (blockerModal && !blockerModal._blockerBound) {
      blockerModal._blockerBound = true;
      blockerModal.addEventListener("click", (ev) => {
        if (ev.target === blockerModal) {
          closeBlockerDetailsModal();
          return;
        }
        const btn = ev.target?.closest?.("[data-blocker-act]");
        if (!btn) return;
        const act = btn.dataset?.blockerAct;
        if (act === "close") {
          closeBlockerDetailsModal();
        } else if (act === "goto-exec-total") {
          void handleStudioLiveAction("goto-exec-total", "", "");
        }
      });
    }
    if (typeof document !== "undefined" && typeof document.addEventListener === "function") {
      document.addEventListener("keydown", (ev) => {
        if (ev?.key === "Escape" && state.blockerModalOpen) {
          closeBlockerDetailsModal();
        }
      });
    }
    const strip = $("studio-live-strip");
    if (strip) {
      strip.addEventListener("click", (ev) => {
        const btn = ev.target.closest?.("[data-studio-live-act]");
        if (!btn) return;
        void handleStudioLiveAction(btn.dataset.studioLiveAct, btn.dataset.group || "", btn.dataset.task || "");
      });
    }
    const modal = $("studio-attention-modal");
    if (modal) {
      modal.addEventListener("input", (ev) => {
        const inp = ev.target.closest?.("[data-attn-fb]");
        if (inp) state.attentionFeedbacks[inp.dataset.attnFb] = inp.value;
      });
      modal.addEventListener("click", (ev) => {
        if (ev.target === modal) {
          void handleStudioLiveAction("dismiss", "", "");
          return;
        }
        const btn = ev.target.closest?.("[data-attn-act]");
        if (!btn) return;
        void handleStudioLiveAction(btn.dataset.attnAct, btn.dataset.group || "", btn.dataset.task || "", {
          disc: btn.dataset.disc || "",
          model: btn.dataset.model || "",
          err: btn.dataset.err || "",
        });
      });
    }
  }

  function boot() {
    bindEvents();
    bindAttentionEvents();
    const hashParams = new URLSearchParams(window.location.hash.slice(1));
    const searchParams = new URLSearchParams(window.location.search);
    const initLayer =
      hashParams.get("layer") || searchParams.get("layer") || safeReadStorage(STUDIO_LAYER_KEY) || "deliberation";
    const initProject =
      hashParams.get("project") ||
      hashParams.get("project_id") ||
      searchParams.get("project") ||
      searchParams.get("project_id") ||
      safeReadStorage(STUDIO_PROJECT_KEY) ||
      "";
    if (initProject) {
      state.activeProjectId = initProject;
      for (const [fid, basePath] of [
        ["frame-deliberation", "/deliberation/"],
        ["frame-orchestrator", "/orchestrator/"],
      ]) {
        const frame = $(fid);
        if (!frame) continue;
        const curSrc = (typeof frame.getAttribute === "function" ? frame.getAttribute("src") : frame.src) || basePath;
        const nextSrc = appendProjectParam(curSrc, initProject);
        if (nextSrc !== curSrc) {
          if (typeof frame.setAttribute === "function") frame.setAttribute("src", nextSrc);
          frame.src = nextSrc;
        }
      }
    }
    switchLayer(initLayer, { silentHash: true });
    updateStudioHash(state.activeLayer, state.activeProjectId);
    updateModeIndicator(null);
    renderVerificationBanner();
    refreshStudioStatus({ skipLivePoll: true });
    void pollActiveProjectLive();
    setInterval(() => {
      if (typeof document !== "undefined" && document.hidden) return;
      void refreshStudioStatus({ skipLivePoll: true });
    }, 10000);
    setInterval(() => {
      if (typeof document !== "undefined" && document.hidden) return;
      void pollActiveProjectLive();
    }, 3500);
    if (typeof document !== "undefined" && typeof document.addEventListener === "function") {
      document.addEventListener("visibilitychange", () => {
        if (!document.hidden) {
          void refreshStudioStatus({ skipLivePoll: true });
          void pollActiveProjectLive();
        }
      });
    }
  }

  const uiTruthApi = {
    PROD_STATE_ZH,
    modeZh,
    resolveEffectiveModes,
    renderModeIndicatorHtml,
    modeIndicatorTitle,
    updateModeIndicator,
    projectStateLabel,
    buildProjectTruthView,
    shouldShowVerificationBanner,
    formatBlockingReasonZh,
    describeReleaseBlocker,
    renderProjectTruthBanner,
    applyVerificationBanner,
    renderBlockerDetailsModal,
    openBlockerDetailsModal,
    closeBlockerDetailsModal,
    renderStudioLiveStrip,
    liveStatusDagSignature: _liveStatusDagSignature,
    collectVerificationExtra,
    setActiveProject,
    clearActiveProject,
    deleteProject,
    renderLinksPopover,
    refreshStudioStatus,
    setLinksOpen,
    switchLayer,
    toast,
    dismissAllToasts: dismissAllStudioToasts,
    getToastSnapshot: getStudioToastSnapshot,
    handleStudioLiveAction,
    startStudioJobPoller,
    cancelStudioJobPoller,
    classifyStudioJobOutcome,
    isHumanPauseResult,
    shouldPollL2ForProject,
    shouldPollL3ForProject,
    fetchProjectEvidence,
    pollActiveProjectLive,
    setOptimisticBusy,
    releaseOptimisticBusyForJob,
    syncOptimisticBusyWithLive,
    defaultEnvFor,
    defaultBaseFor,
    resolveProviderSwitch,
    buildModelPoolUrl,
    normalizeVisualCraftSelection,
    buildVisualCraftOverridePayload,
    renderVisualCraftDetailsHtml,
    syncL2AndUnlockNextWave,
    getStudioState: () => ({
      activeLayer: state.activeLayer,
      activeProjectId: state.activeProjectId,
      l1: state.l1,
      l2: state.l2,
      l3: state.l3,
      optimisticBusy: state.optimisticBusy ? { ...state.optimisticBusy } : null,
      liveStatus: state.liveStatus,
      attentionOpen: state.attentionOpen,
      continuousRunPid: state.continuousRunPid,
      busyHold: state._busyHold ? { ...state._busyHold } : null,
      backendBusySince: state._backendBusySince,
    }),
    setStudioStatusForTest: (statusPayload) => {
      state.studioStatus = statusPayload || null;
    },
    setLiveStatusForTest: (payload) => {
      state.liveStatus = payload || null;
      state.liveStatusPid = payload?.project_id || "";
      state._liveAppliedClock = Number(payload?.state_clock || 0);
      state._liveAppliedEventSeq = Number(payload?.last_event_seq ?? -1);
      state._busyHold = null;
      state._backendBusySince = 0;
    },
    readDismissedAttnKey,
    dismissAttentionModal,
    buildAttentionBundle,
    renderAttentionModal,
  };
  if (typeof globalThis !== "undefined") globalThis.__studioUiTruth__ = uiTruthApi;
  if (typeof document !== "undefined" && typeof window !== "undefined") boot();
})();
