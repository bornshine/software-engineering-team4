const STAGES = [
  { id: "DEV_STAGE_1", title: "阶段 1 · 工程搭建", sub: "基础架构" },
  { id: "DEV_STAGE_2", title: "阶段 2 · 并行制作", sub: "分项生产" },
  { id: "DEV_STAGE_3", title: "阶段 3 · 模块整合", sub: "联合测试" },
  { id: "DEV_STAGE_4", title: "阶段 4 · 终验发布", sub: "验收封版" },
];

const ROLES = [
  { id: "ROLE_TECH_LEAD", label: "技术架构", sub: "工程与整合", suit: "★" },
  { id: "ROLE_SYS_DEV", label: "系统程序", sub: "玩法逻辑", suit: "⬡" },
  { id: "ROLE_NARRATIVE", label: "剧情叙事", sub: "文案与对白", suit: "✦" },
  { id: "ROLE_ART_2D", label: "2D 美术", sub: "视觉与素材", suit: "◈" },
  { id: "ROLE_AUDIO", label: "音频音效", sub: "音乐与音效", suit: "♪" },
  { id: "ROLE_QA_INTEG", label: "质量验收", sub: "测试与把关", suit: "◎" },
];

const PROJECT_STATE_ZH = {
  LOADED: "待启动",
  AWAITING_TECH_CONFIRM: "待确认方案",
  RUNNING: "制作中",
  PAUSED: "已暂停",
  QA_FAILED: "终检失败",
  BLOCKED: "返工受阻",
  AWAITING_RELEASE: "待发布封版",
  RELEASED: "已完成",
  APPLYING_DELTA: "更新版本中",
};

const TASK_STATE_ZH = {
  PENDING: "排队中",
  READY: "就绪",
  RUNNING: "制作中",
  WAITING_VERIFY: "审核中",
  VERIFYING: "验收中",
  SUCCEEDED: "已完成",
  FAILED: "失败",
  WAITING_DECISION: "待确认",
  SKIPPED: "已跳过",
  BLOCKED: "受阻",
  CANCELLED: "已取消",
};

const DECISION_KIND_ZH = {
  REQUIREMENT_DEFECT: "需求偏差",
  SPOT_CHECK: "人工抽检",
  SCENARIO_DISPUTE: "验收标准存在分歧",
  RETRY_EXHAUSTED: "多次尝试未通过",
  WRITE_VIOLATION: "文件修改超出范围",
  UPSTREAM_SUSPECT: "疑似上游模块问题",
};

const DELTA_TAG_ZH = {
  REUSED: "已复用",
  RETAINED: "保留复用",
  DIRTY: "需更新",
  DIRTY_RERUN: "需重跑",
  ADDED: "新增",
  NEW: "新增",
  DEPRECATED: "已移除",
};

const ROLE_LABEL_ZH = Object.fromEntries(ROLES.map((r) => [r.id, r.label]));
const STAGE_LABEL_ZH = Object.fromEntries(STAGES.map((s) => [s.id, s.title]));
const ROLE_ORDER = {
  ROLE_TECH_LEAD: 0,
  ROLE_SYS_DEV: 1,
  ROLE_NARRATIVE: 2,
  ROLE_ART_2D: 3,
  ROLE_AUDIO: 4,
  ROLE_QA_INTEG: 5,
};
const ROLE_SUIT_MAP = Object.fromEntries(ROLES.map((r) => [r.id, r.suit || "◆"]));
const GROUP_STATUS_ZH = {
  PENDING: "未派发",
  DISPATCHED: "执行中",
  TECH_ACCEPTED: "已验收待合入",
  MILESTONE_ACTIVE: "里程碑已生效",
  TECH_REJECTED: "验收退回",
  REWORK_REQUESTED: "待返工",
};

function taskStateLabel(state) {
  return TASK_STATE_ZH[state] || state;
}

const PROJECT_STATES = [
  "LOADED",
  "AWAITING_TECH_CONFIRM",
  "RUNNING",
  "PAUSED",
  "QA_FAILED",
  "BLOCKED",
  "AWAITING_RELEASE",
  "RELEASED",
  "APPLYING_DELTA",
];

// 与 se_llm/http_client.py 的 DEFAULT_*_API_BASE / default_api_*_for_provider 对齐。
const L2_PROVIDER_DEFAULT_BASES = Object.freeze({
  magpie: "http://127.0.0.1:3425/v1",
  openai: "https://api.openai.com/v1",
  anthropic: "https://api.anthropic.com/v1",
  google: "https://generativelanguage.googleapis.com/v1beta",
  deepseek: "https://api.deepseek.com/v1",
  ollama: "http://127.0.0.1:11434/v1",
  lmstudio: "http://127.0.0.1:1234/v1",
});

function normalizeHttpProvider(provider) {
  const p = String(provider || "").trim().toLowerCase();
  if (p === "gemini") return "google";
  if (p === "claude") return "anthropic";
  return p;
}

function defaultBaseForProvider(provider) {
  return L2_PROVIDER_DEFAULT_BASES[normalizeHttpProvider(provider)] || "";
}

function defaultEnvForProvider(provider) {
  const p = normalizeHttpProvider(provider);
  if (p === "magpie") return "MAGPIE_API_KEY";
  if (p === "google" || p === "gemini-cli" || p === "agy-cli") return "GEMINI_API_KEY";
  if (p === "anthropic" || p === "claude-cli") return "ANTHROPIC_API_KEY";
  if (p === "deepseek") return "DEEPSEEK_API_KEY";
  if (p === "ollama") return "OLLAMA_API_KEY";
  return "OPENAI_API_KEY";
}

function normalizeProviderBaseForCompare(base) {
  return String(base || "").trim().replace(/\/+$/, "").toLowerCase();
}

const KNOWN_PROVIDER_DEFAULT_BASES = new Set([
  "",
  ...Object.values(L2_PROVIDER_DEFAULT_BASES).map(normalizeProviderBaseForCompare),
]);

function resolveProviderSwitch({
  prevProvider = "",
  nextProvider = "",
  apiBase = "",
  apiKeyEnv = "",
  isCli = null,
} = {}) {
  const prev = normalizeHttpProvider(prevProvider);
  const next = normalizeHttpProvider(nextProvider);
  const nextIsCli = isCli === null ? next.endsWith("-cli") : Boolean(isCli);
  const rawBase = String(apiBase || "").trim();
  const rawEnv = String(apiKeyEnv || "").trim();
  const normalizedBase = normalizeProviderBaseForCompare(rawBase);
  const prevDefaultBase = normalizeProviderBaseForCompare(defaultBaseForProvider(prev));
  const baseIsDefault =
    !rawBase ||
    KNOWN_PROVIDER_DEFAULT_BASES.has(normalizedBase) ||
    (Boolean(prevDefaultBase) && normalizedBase === prevDefaultBase);
  const nextBase = nextIsCli
    ? ""
    : baseIsDefault
      ? defaultBaseForProvider(next)
      : rawBase;
  const prevDefaultEnv = defaultEnvForProvider(prev);
  const nextEnv = !rawEnv || rawEnv.toUpperCase() === prevDefaultEnv ? defaultEnvForProvider(next) : rawEnv;
  return { api_base: nextBase, api_key_env: nextEnv };
}

function l2ProviderBasePlaceholder(provider) {
  const prov = normalizeHttpProvider(provider);
  const base = defaultBaseForProvider(prov);
  if (prov === "compatible" || prov === "custom") {
    return "自定义兼容接口地址（如 https://example.com/v1）";
  }
  return base ? `留空使用默认：${base}` : "留空由后端决定默认地址";
}

let projectsMeta = [];
let fixturesMeta = [];
let enginePluginsMeta = [];
let executionOverview = null;
let qaEvidence = null;
let layerMode = null;
let evidenceProjectId = null;
let evidenceStateKey = null;
let currentProjectId = null;
let sessionData = null;
let concurrencyMap = {};
let isMockMode = true;
let selectedTaskId = null;
let selectedTaskDetail = null;
let edgeMode = "all"; // all | focus | critical
let dagViewMode = "architecture"; // architecture | topology | swimlane
let selectedGroupId = null;
let topologyMeta = null;
let topologyModel = null;
const _l3TaskArtifactCache = new Map();
const _l3TaskArtifactInFlight = new Set();

function _hydrateL3ItemArtifact(pid, gid, tid, state) {
  if (!pid || !gid || !tid) return;
  if (!(IN_STUDIO || API_BASE === "/orchestrator")) return;
  const key = `${pid}:${tid}:${state || ""}`;
  if (_l3TaskArtifactCache.has(key) || _l3TaskArtifactInFlight.has(key)) return;
  _l3TaskArtifactInFlight.add(key);
  fetch(`/execution/api/projects/${encodeURIComponent(pid)}/execution`)
    .then((r) => (r.ok ? r.json() : null))
    .then((full) => {
      if (full && full.groups && typeof full.groups === "object") {
        for (const [fgid, fgrp] of Object.entries(full.groups)) {
          if (!fgrp || !fgrp.items || typeof fgrp.items !== "object") continue;
          for (const [ftid, fitem] of Object.entries(fgrp.items)) {
            if (!fitem || typeof fitem !== "object") continue;
            const fkey = `${pid}:${ftid}:${fitem.state || ""}`;
            const art = fitem.artifact && typeof fitem.artifact === "object" ? fitem.artifact : null;
            _l3TaskArtifactCache.set(fkey, art);
            const liveTarget = l3LiveSnapshot?.groups?.[fgid]?.items?.[ftid];
            if (liveTarget) {
              if (art && !liveTarget.artifact) liveTarget.artifact = art;
              for (const k of ["autorun_retry_count", "machine_failure_streak", "last_ai_error", "blocking", "title", "discipline"]) {
                if (liveTarget[k] === undefined && fitem[k] !== undefined) liveTarget[k] = fitem[k];
              }
            }
          }
        }
      }
      if (!_l3TaskArtifactCache.has(key)) {
        _l3TaskArtifactCache.set(key, null);
      }
      if (currentProjectId === pid && selectedTaskId === tid) {
        renderTaskDetail();
      }
    })
    .catch(() => {
      _l3TaskArtifactCache.set(key, null);
    })
    .finally(() => {
      _l3TaskArtifactInFlight.delete(key);
    });
}

function _adaptL3LiveStatus(raw) {
  if (!raw || typeof raw !== "object") return null;
  if (raw.groups && typeof raw.groups === "object") return raw;
  const groups = {};
  const ensureGroup = (gid) => {
    if (!groups[gid]) groups[gid] = { group_id: gid, items: {} };
    return groups[gid];
  };
  const mergeItem = (gid, tid, patch) => {
    if (!gid || !tid) return;
    const g = ensureGroup(gid);
    const prev = g.items[tid] && typeof g.items[tid] === "object" ? g.items[tid] : {};
    g.items[tid] = {
      ...prev,
      ...patch,
      task_id: tid,
    };
  };
  // 1. 先灌入 item_states，保留 APPROVED / REJECTED / SCREEN_REJECTED / WAITING_DISPOSITION 等真实态
  if (raw.item_states && typeof raw.item_states === "object") {
    for (const [gid, taskMap] of Object.entries(raw.item_states)) {
      if (!gid || !taskMap || typeof taskMap !== "object") continue;
      for (const [tid, st] of Object.entries(taskMap)) {
        if (!tid) continue;
        const stateStr = typeof st === "string" ? st : (st && typeof st === "object" ? st.state : "");
        if (!stateStr) continue;
        mergeItem(gid, tid, {
          ...(st && typeof st === "object" ? st : {}),
          state: stateStr,
        });
      }
    }
  }
  // 2. 合并 executing（保留组内子项；项目级 group_id="" 保留在顶层 raw.executing 与 active_autoruns）
  for (const ex of Array.isArray(raw.executing) ? raw.executing : []) {
    if (ex && ex.group_id && ex.task_id) {
      mergeItem(ex.group_id, ex.task_id, {
        title: ex.title || ex.task_id,
        discipline: ex.discipline || "",
        state: "EXECUTING",
      });
    }
  }
  const normalizedActiveAutoruns = Array.isArray(raw.active_autoruns)
    ? raw.active_autoruns.filter((ar) => ar != null)
    : [];
  for (const ar of normalizedActiveAutoruns) {
    if (!ar || typeof ar !== "object") continue;
    const arGroupIds = [];
    if (ar.group_id && ar.group_id !== "__total__") arGroupIds.push(String(ar.group_id));
    if (ar.current_group_id && ar.current_group_id !== "__total__") arGroupIds.push(String(ar.current_group_id));
    if (Array.isArray(ar.active_group_ids)) {
      for (const ag of ar.active_group_ids) {
        if (ag && ag !== "__total__") arGroupIds.push(String(ag));
      }
    }
    for (const gid of arGroupIds) {
      const g = ensureGroup(gid);
      if (ar.stage_label) g.active_stage_label = String(ar.stage_label);
      if (ar.stage) g.active_stage = String(ar.stage);
    }
  }
  // 3. 合并 pending_reviews，保留 files / version / artifact_sha256 到 item.artifact
  for (const pr of Array.isArray(raw.pending_reviews) ? raw.pending_reviews : []) {
    if (pr && pr.group_id && pr.task_id) {
      const files = Array.isArray(pr.files) ? pr.files : (Array.isArray(pr.artifact?.files) ? pr.artifact.files : []);
      const version = pr.version ?? pr.artifact?.version ?? null;
      const sha = pr.artifact_sha256 || pr.artifact?.artifact_sha256 || "";
      const artifact = { files, version, artifact_sha256: sha };
      mergeItem(pr.group_id, pr.task_id, {
        title: pr.title || pr.task_id,
        discipline: pr.discipline || "",
        state: "PENDING_GOD",
        version,
        artifact_sha256: sha,
        files,
        artifact,
      });
    }
  }
  const merged = Number(raw.merged_groups || 0);
  const total = Number(raw.total_groups || 0);
  const rejected = Array.isArray(raw.rejected_packages) ? raw.rejected_packages.length : 0;
  const rawInteg = raw.integration && typeof raw.integration === "object" ? raw.integration : null;
  const rawCounts = rawInteg && rawInteg.counts && typeof rawInteg.counts === "object" ? rawInteg.counts : {};
  const finalDelivery = rawInteg?.final_delivery || raw.final_delivery || (
    rawInteg?.release_tag ? { release_tag: rawInteg.release_tag } : undefined
  );
  const qaFinal = rawInteg?.qa_final || raw.qa_final || undefined;
  const headCommitShort = rawInteg?.head_commit_short || raw.head_commit_short || undefined;
  const integration = {
    ...(rawInteg || {}),
    expected_merged: typeof rawInteg?.expected_merged === "number" ? rawInteg.expected_merged : merged,
    expected_total: typeof rawInteg?.expected_total === "number" ? rawInteg.expected_total : total,
    counts: {
      ...rawCounts,
      merged: typeof rawCounts.merged === "number" ? rawCounts.merged : merged,
      rejected: typeof rawCounts.rejected === "number" ? rawCounts.rejected : rejected,
    },
    state: rawInteg?.state || (raw.busy ? "RUNNING" : undefined),
    ...(headCommitShort ? { head_commit_short: headCommitShort } : {}),
    ...(rawInteg?.release_tag ? { release_tag: rawInteg.release_tag } : {}),
    ...(qaFinal ? { qa_final: qaFinal } : {}),
    ...(finalDelivery ? { final_delivery: finalDelivery } : {}),
  };
  return {
    ...raw,
    is_live_status: true,
    busy: Boolean(raw.busy || normalizedActiveAutoruns.length > 0 || (Array.isArray(raw.executing) && raw.executing.length > 0)),
    active_autoruns: normalizedActiveAutoruns,
    ...(raw.state_clock !== undefined ? { state_clock: Number(raw.state_clock) } : {}),
    ...(raw.active_autorun_rev !== undefined ? { active_autorun_rev: Number(raw.active_autorun_rev) } : {}),
    groups,
    integration,
    ...(qaFinal ? { qa_final: qaFinal } : {}),
    ...(finalDelivery ? { final_delivery: finalDelivery } : {}),
    ...(headCommitShort ? { head_commit_short: headCommitShort } : {}),
  };
}

/* ------------------------------------------------------------------ *
 * Batch 4（日志 #7b）：L3 人工关注项单一聚合 helper
 * 统一统计：待人工裁决（含存量重试耗尽 SCREEN_REJECTED）、待你审核(PENDING_GOD)、
 * 待人工处理组(pending_review)、总合流退回包(rejected_packages)。
 * ------------------------------------------------------------------ */
function _normalizeL3AttentionMaxRetries(raw) {
  if (raw === undefined || raw === null || raw === "") return 3;
  const n = Number(raw);
  return Number.isFinite(n) && n >= 0 ? Math.floor(n) : 3;
}

function isL3RetryExhaustedItem(it, maxRetries) {
  if (!it || typeof it !== "object") return false;
  const state = String(it.state || "");
  if (!["SCREEN_REJECTED", "QUEUED", "REJECTED_BY_GOD"].includes(state)) return false;
  const retryCnt = Number(it.autorun_retry_count || 0);
  const tid = String(it.task_id || "");
  const isNonLndSys = tid.startsWith("SYS-") && !tid.startsWith("SYS-LND-");
  const base = _normalizeL3AttentionMaxRetries(maxRetries);
  const threshold = isNonLndSys ? base + 1 : base;
  return retryCnt >= threshold;
}

function countL3HumanAttention(l3Snapshot) {
  const out = {
    waitingDispositions: 0,
    pendingReviews: 0,
    pendingGroupReviews: 0,
    rejectedPackages: 0,
    total: 0,
    items: [],
  };
  const snap = l3Snapshot && typeof l3Snapshot === "object" ? l3Snapshot : null;
  if (!snap) return out;
  const maxRetries = _normalizeL3AttentionMaxRetries(snap.autorun_max_item_retries ?? 3);
  const seen = new Set();
  const add = (kind, entry) => {
    const key = entry.key || `${kind}:${entry.group_id || ""}:${entry.task_id || ""}`;
    if (seen.has(key)) return;
    seen.add(key);
    out.items.push({ kind, ...entry });
    if (kind === "waiting_disposition" || kind === "retry_exhausted") out.waitingDispositions += 1;
    else if (kind === "pending_review") out.pendingReviews += 1;
    else if (kind === "group_review") out.pendingGroupReviews += 1;
    else if (kind === "rejected_package") out.rejectedPackages += 1;
  };

  const groups = snap.groups && typeof snap.groups === "object" ? snap.groups : null;
  if (groups && Object.keys(groups).length > 0) {
    for (const [gid, gObj] of Object.entries(groups)) {
      if (!gObj || typeof gObj !== "object") continue;
      const items = gObj.items && typeof gObj.items === "object" ? gObj.items : {};
      const pr = gObj.pending_review;
      if (pr) {
        const prReason = typeof pr === "object" && pr ? (pr.reason || "需要人工裁决") : (typeof pr === "string" ? pr : "需要人工裁决");
        const prStage = typeof pr === "object" && pr ? (pr.stage || "") : "";
        add("group_review", {
          group_id: gid,
          task_id: "",
          title: gObj.title || gid,
          reason: prReason,
          stage: prStage,
          key: `group_review:${gid}`,
        });
      }
      if (gObj.delivery || pr) continue;
      for (const [tid, it] of Object.entries(items)) {
        if (!it || typeof it !== "object") continue;
        const state = String(it.state || "");
        const title = it.title || tid;
        if (state === "WAITING_DISPOSITION") {
          const block = it.blocking && typeof it.blocking === "object" ? it.blocking : {};
          add("waiting_disposition", {
            group_id: gid,
            task_id: tid,
            title,
            discipline: it.discipline || "",
            reason: block.reason || "",
            block_kind: block.kind || "",
            state,
            retry_count: Number(it.autorun_retry_count || 0),
            key: `waiting_disposition:${gid}:${tid}`,
          });
        } else if (isL3RetryExhaustedItem({ ...it, task_id: it.task_id || tid }, maxRetries)) {
          add("retry_exhausted", {
            group_id: gid,
            task_id: tid,
            title,
            discipline: it.discipline || "",
            reason: `自动重试已达上限（已重试 ${Number(it.autorun_retry_count || 0)} 次），等待人工处理`,
            state,
            retry_count: Number(it.autorun_retry_count || 0),
            key: `retry_exhausted:${gid}:${tid}`,
          });
        } else if (state === "PENDING_GOD") {
          add("pending_review", {
            group_id: gid,
            task_id: tid,
            title,
            discipline: it.discipline || "",
            reason: "画面/音频待你审核",
            state,
            key: `pending_review:${gid}:${tid}`,
          });
        }
      }
    }
  } else {
    for (const wd of Array.isArray(snap.waiting_dispositions) ? snap.waiting_dispositions : []) {
      if (!wd || typeof wd !== "object") continue;
      const gid = wd.group_id || "";
      const tid = wd.task_id || "";
      const isRetry = String(wd.kind || "") === "retry_exhausted";
      add(isRetry ? "retry_exhausted" : "waiting_disposition", {
        group_id: gid,
        task_id: tid,
        title: wd.title || tid || gid,
        discipline: wd.discipline || "",
        reason: wd.reason || "",
        block_kind: wd.kind || "",
        state: "WAITING_DISPOSITION",
        retry_count: Number(wd.autorun_retry_count || 0),
        key: `${isRetry ? "retry_exhausted" : "waiting_disposition"}:${gid}:${tid}`,
      });
    }
    for (const pr of Array.isArray(snap.pending_reviews) ? snap.pending_reviews : []) {
      if (!pr || typeof pr !== "object") continue;
      add("pending_review", {
        group_id: pr.group_id || "",
        task_id: pr.task_id || "",
        title: pr.title || pr.task_id || "",
        discipline: pr.discipline || "",
        reason: "画面/音频待你审核",
        state: "PENDING_GOD",
        key: `pending_review:${pr.group_id || ""}:${pr.task_id || ""}`,
      });
    }
  }
  for (const pg of Array.isArray(snap.pending_group_reviews) ? snap.pending_group_reviews : []) {
    if (!pg || typeof pg !== "object") continue;
    add("group_review", {
      group_id: pg.group_id || "",
      task_id: "",
      title: pg.title || pg.group_id || "",
      reason: pg.reason || "需要人工裁决",
      stage: pg.stage || "",
      key: `group_review:${pg.group_id || pg.title || ""}`,
    });
  }
  for (const rp of Array.isArray(snap.rejected_packages) ? snap.rejected_packages : []) {
    if (!rp || typeof rp !== "object") continue;
    add("rejected_package", {
      group_id: rp.group_id || "",
      task_id: "",
      title: rp.title || rp.group_id || "",
      reason: `${rp.code || rp.status || "REJECTED"}${rp.raw_detail ? `：${String(rp.raw_detail).slice(0, 160)}` : ""}`,
      status: rp.status || "",
      code: rp.code || "",
      key: `rejected_package:${rp.group_id || ""}:${rp.code || rp.status || ""}`,
    });
  }
  out.total = out.waitingDispositions + out.pendingReviews + out.pendingGroupReviews + out.rejectedPackages;
  return out;
}

let l3LiveSnapshot = null;
let l3LiveAppliedClock = 0;
let l3LiveAppliedEventSeq = -1;
let l3LiveAppliedPid = "";
let sessionReqSeq = 0;
let sessionAppliedSeq = 0;

function _resetL3LiveTrackers() {
  l3LiveAppliedClock = 0;
  l3LiveAppliedEventSeq = -1;
  l3LiveAppliedPid = "";
}

function _shouldAcceptL3LiveSnapshot(raw, expectedPid = "") {
  const pid = String(expectedPid || raw?.project_id || currentProjectId || "").trim();
  if (!raw || typeof raw !== "object") return false;
  const targetPid = String(raw.project_id || pid || "").trim();
  if (pid && targetPid && targetPid !== pid) return false;
  const inClock = Number(raw.state_clock || 0);
  const inSeq = Number(raw.last_event_seq ?? -1);
  if (l3LiveSnapshot && targetPid && l3LiveSnapshot.project_id === targetPid) {
    if (inClock > 0 && l3LiveAppliedClock > 0 && inClock < l3LiveAppliedClock) {
      return false;
    }
    if (inClock === 0 && l3LiveAppliedClock === 0 && inSeq >= 0 && l3LiveAppliedEventSeq >= 0 && inSeq < l3LiveAppliedEventSeq) {
      return false;
    }
  }
  return true;
}

function _recordL3LiveAccepted(adapted, expectedPid = "") {
  if (!adapted || typeof adapted !== "object") return;
  const targetPid = String(adapted.project_id || expectedPid || currentProjectId || "").trim();
  if (targetPid && l3LiveAppliedPid && l3LiveAppliedPid !== targetPid) {
    _resetL3LiveTrackers();
  }
  adapted._stale = false;
  const inClock = Number(adapted.state_clock || 0);
  const inSeq = Number(adapted.last_event_seq ?? -1);
  if (targetPid) l3LiveAppliedPid = targetPid;
  if (inClock > 0) l3LiveAppliedClock = Math.max(l3LiveAppliedClock, inClock);
  if (inSeq >= 0) l3LiveAppliedEventSeq = Math.max(l3LiveAppliedEventSeq, inSeq);
}

function _applyL3LiveSnapshot(raw, expectedPid = "") {
  const pid = String(expectedPid || raw?.project_id || currentProjectId || "").trim();
  if (!raw || typeof raw !== "object") {
    // 瞬时超时/拉取失败返回 null 时，绝不清空当前同项目已有有效 L3 快照，仅标 stale
    if (l3LiveSnapshot && (!pid || l3LiveSnapshot.project_id === pid)) {
      l3LiveSnapshot._stale = true;
    }
    return false;
  }
  if (!_shouldAcceptL3LiveSnapshot(raw, pid)) return false;
  const adapted = _adaptL3LiveStatus(raw);
  if (!adapted) return false;
  l3LiveSnapshot = adapted;
  _recordL3LiveAccepted(adapted, pid);
  return true;
}

function _formatL2ElapsedSec(sec) {
  const n = Math.max(1, Math.floor(Number(sec || 0)));
  if (n < 60) return `${n}s`;
  const m = Math.floor(n / 60);
  const s = n % 60;
  return `${m}m${s < 10 ? "0" : ""}${s}s`;
}

function _describeL3LiveActivity(snap, l3ExecutingTitles = []) {
  const activeRuns = Array.isArray(snap?.active_autoruns) ? snap.active_autoruns : [];
  const primary = activeRuns.find((r) => r && typeof r === "object" && (r.stage_label || r.current_task_title))
    || activeRuns[0]
    || null;
  const stageLabel = primary && typeof primary === "object" ? String(primary.stage_label || "").trim() : "";
  const taskTitle = primary && typeof primary === "object" ? String(primary.current_task_title || "").trim() : "";
  const arLabel = primary && typeof primary === "object"
    ? String(primary.label || "").trim()
    : (typeof primary === "string" ? primary.trim() : "");
  const elapsedSec = primary && typeof primary === "object" && typeof primary.elapsed_sec === "number" && Number.isFinite(primary.elapsed_sec) && primary.elapsed_sec >= 0
    ? primary.elapsed_sec
    : null;
  const parts = [];
  if (taskTitle) {
    parts.push(taskTitle);
  } else if (Array.isArray(l3ExecutingTitles) && l3ExecutingTitles.length > 0) {
    parts.push(l3ExecutingTitles.slice(0, 2).join("、") + (l3ExecutingTitles.length > 2 ? ` 等 ${l3ExecutingTitles.length} 项` : ""));
  }
  if (stageLabel && !parts.some((p) => p.includes(stageLabel))) {
    parts.push(stageLabel);
  } else if (!parts.length && arLabel) {
    parts.push(arLabel);
  }
  if (!parts.length) {
    const rawExec = Array.isArray(snap?.executing) ? snap.executing : [];
    const firstRaw = rawExec.find((e) => e && e.title);
    if (firstRaw?.title) parts.push(String(firstRaw.title));
  }
  if (elapsedSec != null && elapsedSec >= 1) {
    parts.push(`已运行 ${_formatL2ElapsedSec(elapsedSec)}`);
  }
  return parts.join(" · ");
}
let workflowUiState = {
  zoom: 0.9,
  autoFit: false,
  statusFilter: "all",
  showFineXintegr: false,
  showCombineEdges: true,
  stationsCollapsed: false,
  collapsed: {},
  expandedLists: {},
  focus: null,
};
let topologyEndpointSupported = true;
let loadedTopologyProjectId = null;
let eventSource = null;
let studioLayerActive = (() => {
  if (typeof window === "undefined" || window.parent === window) return true;
  try {
    return Boolean(window.frameElement?.classList?.contains("active"));
  } catch {
    return true;
  }
})();
let sseEvents = [];
let sseLastSeq = 0;
let sseRefreshTimer = null;
let autoRunBusy = false;
let acceptanceContractData = null;
let seamReceiptsData = null;
let l3CriteriaRequestsData = null;
let l3CriteriaMetaData = null;
let runtimeStatusData = null;
let descopingData = null;
let pendingScenarioApproval = null;
let pendingScenarioPreviewState = { projectId: "", open: false, loading: false, files: [], error: "" };
let activeControlJob = null;
let controlJobAttachToken = 0;
let prepareG2Busy = false;
const EXCLUSIVE_CONTROL_ACTIONS = new Set(["step", "dispatch", "sync", "e8_receive", "activate"]);

function normalizeDispatchBlockers(dispatchBlockers, scenarioAuthoringErrors) {
  const out = [];
  const seen = new Set();
  const pushText = (text) => {
    const clean = String(text || "").trim();
    if (!clean || seen.has(clean)) return;
    seen.add(clean);
    out.push(clean);
  };
  const formatFailure = (f, fallbackGroup = "") => {
    if (typeof f === "string") return fallbackGroup ? `${fallbackGroup}：${f}` : f;
    if (!f || typeof f !== "object") return "";
    const gid = f.group_id || fallbackGroup || "";
    const tid = f.task_id || f.req_id || "";
    const head = [gid, tid].filter(Boolean).join(" / ");
    const code = f.code ? `[${f.code}] ` : "";
    const msg = f.message || f.reason || "";
    const firstSub = Array.isArray(f.errors) && f.errors.length ? String(f.errors[0]).trim() : "";
    const msgText = msg || firstSub || "条件尚未满足";
    const body = `${code}${msgText}`;
    const tail = firstSub && msg && !msg.includes(firstSub) ? `（根因：${firstSub}）` : "";
    return `${head ? `${head}：` : ""}${body}${tail}`;
  };
  if (Array.isArray(dispatchBlockers)) {
    for (const item of dispatchBlockers) {
      pushText(formatFailure(item));
    }
  } else if (dispatchBlockers && typeof dispatchBlockers === "object") {
    for (const [gid, entry] of Object.entries(dispatchBlockers)) {
      if (typeof entry === "string") {
        pushText(`${gid}：${entry}`);
      } else if (Array.isArray(entry)) {
        for (const sub of entry) pushText(formatFailure(sub, gid));
      } else if (entry && typeof entry === "object") {
        if (Array.isArray(entry.failures) && entry.failures.length) {
          for (const f of entry.failures) pushText(formatFailure(f, gid));
        } else {
          pushText(formatFailure(entry, gid));
        }
      }
    }
  }
  if (Array.isArray(scenarioAuthoringErrors)) {
    for (const errItem of scenarioAuthoringErrors) {
      pushText(formatFailure(errItem));
    }
  }
  return out;
}

function applyDispatchOutcomeToG2State(projectId, disp, { switchToGates = false, toastOnResult = false } = {}) {
  const payload = disp && typeof disp === "object" ? disp : {};
  const blockers = normalizeDispatchBlockers(payload.dispatch_blockers, payload.scenario_authoring_errors);
  if (payload.scenario_approval_required || payload.manifest_sha256) {
    pendingScenarioApproval = {
      project_id: projectId,
      manifest_sha256: payload.manifest_sha256 || "",
      scenario_files: payload.scenario_files || {},
      dispatch_blockers: payload.dispatch_blockers || {},
      scenario_authoring_errors: payload.scenario_authoring_errors || [],
    };
    if (switchToGates) {
      document.querySelector('[data-side="gates"]')?.click();
    }
    if (toastOnResult) {
      if (payload.manifest_sha256) {
        showToast("验收场景清单已就绪，请在右侧 G2 核对并批准冻结！");
      } else if (blockers.length) {
        showToast(`G2 场景编写受阻：${blockers[0]}`, "error");
      } else {
        showToast("需先在右侧准备并批准 G2 验收场景清单。");
      }
    }
  } else if (Array.isArray(payload.dispatched_groups) && payload.dispatched_groups.length) {
    pendingScenarioApproval = null;
    if (toastOnResult) {
      showToast(`已派发制作组至产出验收层：${payload.dispatched_groups.join("、")}`);
    }
  }
  return blockers;
}

function syncControlActionButtons() {
  const btnEl = document.getElementById("btn-auto-run");
  if (!btnEl) return;
  const hasProj = Boolean(currentProjectId);
  const hasActiveJob = Boolean(activeControlJob && activeControlJob.project_id === currentProjectId);
  const busy = Boolean(!hasProj || autoRunBusy || prepareG2Busy || hasActiveJob);
  btnEl.disabled = busy;
  const pauseBtn = document.getElementById("btn-pause");
  if (pauseBtn) pauseBtn.disabled = !hasProj;
  const cancelBtn = document.getElementById("btn-cancel-running");
  if (cancelBtn) cancelBtn.disabled = !hasProj;
  if (hasActiveJob) {
    btnEl.textContent = "后台推进中…";
  } else if (autoRunBusy) {
    btnEl.textContent = "推进中…";
  } else if (prepareG2Busy) {
    btnEl.textContent = "准备场景中…";
  } else {
    btnEl.textContent = "开始制作";
  }
}

function getDispatchedRunningGroups() {
  const map = executionOverview?.dispatched || {};
  return Object.entries(map)
    .filter(([, rec]) => rec && rec.status === "DISPATCHED")
    .map(([gid]) => gid);
}

function presentDispatchResult(disp, blockers, { recv = [], allowGenericSync = false } = {}) {
  const payload = disp && typeof disp === "object" ? disp : {};
  const groups = Array.isArray(payload.dispatched_groups) ? payload.dispatched_groups : [];
  const pg = payload.pilot_gate && typeof payload.pilot_gate === "object" ? payload.pilot_gate : null;
  const pgStatus = String(pg?.status || payload.status || "").toLowerCase();
  const isWaitingPilot = Boolean(pg && pg.blocked && (!pgStatus || pgStatus === "waiting_pilot"));
  const runningGroups = getDispatchedRunningGroups();
  const hasRealErrors =
    (Array.isArray(payload.scenario_authoring_errors) && payload.scenario_authoring_errors.length > 0) ||
    (Array.isArray(payload.dispatch_errors) && payload.dispatch_errors.length > 0);

  if (groups.length) {
    pendingScenarioApproval = null;
    const suffix = isWaitingPilot
      ? "（请前往「03 执行产出」推进；扩面组将待试点切片闭环后自动解锁）"
      : "（请前往「03 执行产出」推进）";
    showToast(`已派发制作组至产出验收层：${groups.join("、")}${suffix}`);
    return;
  }
  if (Array.isArray(payload.scenario_authoring_errors) && payload.scenario_authoring_errors.length) {
    showToast(`场景编写异常：${blockers[0] || payload.scenario_authoring_errors.map((e) => e.message || e).join("；")}`, "error");
    return;
  }
  if (Array.isArray(payload.dispatch_errors) && payload.dispatch_errors.length) {
    showToast(`派发失败：${payload.dispatch_errors.map((e) => e.message || e.group_id || e).join("；")}`, "error");
    return;
  }
  if (recv.length) {
    showToast(`已接收第三层交付包：${recv.join("、")}`);
    document.querySelector('[data-side="gates"]')?.click();
    return;
  }
  if (pg && pg.blocked && !isWaitingPilot) {
    showToast(`垂直切片闸门阻断：${pg.reason || "请先检查试点切片状态"}`, "error");
    return;
  }
  if (!hasRealErrors && (runningGroups.length || isWaitingPilot)) {
    const runText = runningGroups.length
      ? `${runningGroups.join("、")} 正在第三层执行中，请前往「03 执行产出」推进；`
      : "";
    const pilotText = isWaitingPilot
      ? "扩面组将待试点切片闭环后自动解锁。"
      : "";
    showToast(`${runText}${pilotText}`.trim() || "已同步编排与执行状态");
    return;
  }
  if (blockers.length) {
    showToast(`当前无可派发组：${blockers[0]}`, "error");
    return;
  }
  if (allowGenericSync) {
    showToast("已同步编排与执行状态");
  } else {
    showToast("当前没有可启动的制作分组");
  }
}

function attachActiveControlJob(projectId, jobId, action = "dispatch") {
  if (!projectId || !jobId) return;
  if (activeControlJob && activeControlJob.project_id === projectId && activeControlJob.job_id === jobId) {
    syncControlActionButtons();
    return;
  }
  activeControlJob = { project_id: projectId, job_id: jobId, action: action || "dispatch", status: "RUNNING" };
  const token = ++controlJobAttachToken;
  syncControlActionButtons();
  try {
    renderSideGates();
  } catch {
    // 页面尚未完成首轮渲染时跳过
  }
  waitControlJob(projectId, jobId)
    .then(async (res) => {
      if (token !== controlJobAttachToken || currentProjectId !== projectId) return;
      const disp = res?.dispatched || res || {};
      const blockers = applyDispatchOutcomeToG2State(projectId, disp, {
        switchToGates: Boolean(disp?.scenario_approval_required),
        toastOnResult: true,
      });
      if (!disp?.scenario_approval_required && !(disp?.dispatched_groups || []).length) {
        presentDispatchResult(disp, blockers, { recv: res?.synced?.received_deliveries || [], allowGenericSync: true });
      } else if (disp?.dispatched_groups?.length && disp?.pilot_gate?.blocked) {
        presentDispatchResult(disp, blockers, { recv: res?.synced?.received_deliveries || [], allowGenericSync: true });
      }
      activeControlJob = null;
      syncControlActionButtons();
      await refreshSession();
    })
    .catch((err) => {
      if (token !== controlJobAttachToken || currentProjectId !== projectId) return;
      activeControlJob = null;
      syncControlActionButtons();
      showToast(err.message || "后台控制任务失败", "error");
      try {
        renderSideGates();
      } catch {}
    });
}

/* ---------------- v6 架构规划（planning）状态：旧项目按需补齐模块化 DAG ----------------
 * 数据来源：GET /api/projects/{pid}/topology 的兄弟键 planning（不在 architecture 里）。
 * 旧项目（无 architecture）时按 planning.status 显示占位 UI；missing + can_generate 时
 * 自动触发一次 POST /api/projects/{pid}/architecture/plan，并轮询 topology 直到 ready/failed。
 * 仅前端状态，不写 session、不直接调用除 planning 契约以外的接口。 */
const ARCH_PLAN_POLL_MS = 2500;
const ARCH_PLAN_POLL_MAX_TICKS = 240; // ~10 分钟安全上限：后台异常时不无限轮询
const ARCH_PLAN_TEXT = {
  auto: "正在为旧项目生成模块化 DAG…",
  retrigger: "正在重新规划模块化 DAG…",
  planning: "LLM 架构师正在分析策划案并绘制模块化 DAG…",
  planningSub: "可继续浏览旧拓扑或稍后切回「架构视图」，规划完成后会自动展示模块卡片、跨模块关联与联调节点。",
  loading: "架构规划已完成，正在加载模块化 DAG…",
  failedTitle: "模块化架构规划失败",
  failedFallback: "架构规划失败（未返回具体原因）",
  timeout: "架构规划等待超时，请点击重试",
  disabled: "模块化架构规划未启用（dag_architect.mode=off）",
  readonly:
    "旧项目在途：模块化 DAG 为只读诊断视图；模块/任务进度取自真实状态，联调检查点尚未接入执行链",
};
const archPlanState = {
  pid: null, // planning/error 归属的项目；切项目时清空旧值，定时器按代数失效
  planning: null, // 最近一次 topology.planning 或 POST 响应的规范化结果
  inflight: new Set(), // 正在 POST /architecture/plan 的 pid（防重）
  autoAttempted: new Set(), // 已自动触发过规划 POST 的 pid（防 render 循环反复 POST）
  pollPid: null,
  pollTimer: null,
  pollGen: 0,
  pollRunning: false,
  pollTicks: 0,
  error: null, // 仅记录前端 POST / 等待超时错误；后端规划失败原因在 planning.error
};
// 依赖可注入：浏览器默认走 refreshSession / apiPost / setTimeout；node 单测替换以验证状态机。
const archPlanDeps = {
  refresh: () => refreshSession(),
  post: (url, body) => apiPost(url, body),
  setTimer: (fn, ms) => setTimeout(fn, ms),
  clearTimer: (id) => clearTimeout(id),
};

function esc(val) {
  return String(val ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

/* Batch 4（日志 #7d）：Toast 去重合并 ×N + 同屏上限 3 条 + 错误常驻与一键全部关闭 */
const TOAST_MAX_VISIBLE = 3;
const toastItems = [];
let toastAllBtn = null;

function _toastIsErrorKind(kind) {
  const k = String(kind || "").toLowerCase();
  return k === "error" || k === "err";
}

function _toastIsPersistent(kind) {
  const k = String(kind || "").toLowerCase();
  return k === "error" || k === "err" || k === "warn";
}

function _removeToastItem(item) {
  const idx = toastItems.indexOf(item);
  if (idx < 0) return;
  toastItems.splice(idx, 1);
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

function _refreshToastItem(item) {
  if (item.badgeEl) item.badgeEl.textContent = item.count >= 2 ? `×${item.count}` : "";
  if (item.timer) {
    clearTimeout(item.timer);
    item.timer = null;
  }
  if (!item.persistent) {
    item.timer = setTimeout(() => {
      _removeToastItem(item);
      _syncToastAllBtn();
    }, 4500);
  }
}

function _syncToastAllBtn() {
  if (typeof document === "undefined") return;
  const box = document.getElementById("toast-container");
  if (!box) return;
  const need = toastItems.length >= 2 || toastItems.some((x) => _toastIsErrorKind(x.kind));
  if (!toastAllBtn && need) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.id = "toast-all-close";
    btn.className = "quiet-btn btn-xs toast-all-close";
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
    btn.onclick = () => dismissAllToasts();
    toastAllBtn = btn;
  }
  if (!toastAllBtn) return;
  if (need) {
    if (toastAllBtn.parentNode !== box) box.appendChild(toastAllBtn);
    toastAllBtn.classList?.remove?.("hidden");
  } else {
    try {
      toastAllBtn.remove?.();
    } catch (_) {
      /* ignore */
    }
  }
}

function dismissAllToasts() {
  for (const item of [...toastItems]) _removeToastItem(item);
  _syncToastAllBtn();
}

function getToastSnapshot() {
  return toastItems.map((it) => ({ key: it.key, kind: it.kind, msg: it.msg, count: it.count, persistent: it.persistent }));
}

function showToast(msg, kind = "ok") {
  if (typeof document === "undefined") return null;
  const box = document.getElementById("toast-container");
  if (!box) return null;
  try {
    // 容器固定右下角，避免占用/遮挡顶部核心操作按钮区
    if (box.style) {
      box.style.top = "auto";
      if (!box.style.bottom) box.style.bottom = "24px";
    }
  } catch (_) {
    /* ignore */
  }
  const text = String(msg ?? "");
  const k = String(kind || "ok");
  const key = `${k}::${text}`;
  const existing = toastItems.find((x) => x.key === key);
  if (existing) {
    existing.count += 1;
    _refreshToastItem(existing);
    _syncToastAllBtn();
    return existing;
  }
  const persistent = _toastIsPersistent(k);
  const el = document.createElement("div");
  el.className = `toast toast-${k}`;
  el.setAttribute("role", persistent ? "alert" : "status");
  try {
    if (el.style) el.style.pointerEvents = "auto";
  } catch (_) {
    /* ignore */
  }
  const span = document.createElement("span");
  span.className = "toast-msg";
  span.textContent = text;
  const badgeEl = document.createElement("span");
  badgeEl.className = "toast-count";
  badgeEl.textContent = "";
  try {
    if (badgeEl.style) badgeEl.style.marginLeft = "6px";
  } catch (_) {
    /* ignore */
  }
  const closeBtn = document.createElement("button");
  closeBtn.type = "button";
  closeBtn.className = "quiet-btn btn-xs toast-close";
  closeBtn.textContent = "×";
  closeBtn.setAttribute("aria-label", "关闭提示");
  try {
    if (closeBtn.style) closeBtn.style.marginLeft = "8px";
  } catch (_) {
    /* ignore */
  }
  let created = null;
  closeBtn.onclick = () => {
    if (created) _removeToastItem(created);
    _syncToastAllBtn();
  };
  el.appendChild(span);
  el.appendChild(badgeEl);
  el.appendChild(closeBtn);
  created = { key, kind: k, msg: text, count: 1, persistent, el, span, badgeEl, timer: null };
  while (toastItems.length >= TOAST_MAX_VISIBLE) {
    _removeToastItem(toastItems[0]);
  }
  toastItems.push(created);
  box.appendChild(el);
  _refreshToastItem(created);
  _syncToastAllBtn();
  return created;
}

function gotoL3Group(groupId) {
  const gid = String(groupId || "").trim();
  const pid = sessionData?.project_id || currentProjectId || "";
  if (IN_STUDIO) {
    notifyStudio("studio:switch-layer", { layer: "execution", project_id: pid, group_id: gid });
    return;
  }
  showToast(gid ? `请前往 03 执行产出查看组 ${gid}` : "请前往 03 执行产出查看", "warn");
}
window.gotoL3Group = gotoL3Group;

function buildL3AttentionCardsHtml(l3Snapshot) {
  const attn = countL3HumanAttention(l3Snapshot);
  if (!attn.total) return "";
  const kindZh = {
    waiting_disposition: "待人工裁决",
    retry_exhausted: "自动重试耗尽",
    pending_review: "待你审核",
    group_review: "执行组待人工处理",
    rejected_package: "总合流退回",
  };
  const summaryParts = [];
  if (attn.waitingDispositions) summaryParts.push(`${attn.waitingDispositions} 项待人工裁决/重试耗尽`);
  if (attn.pendingReviews) summaryParts.push(`${attn.pendingReviews} 项待你审核`);
  if (attn.pendingGroupReviews) summaryParts.push(`${attn.pendingGroupReviews} 组待人工处理`);
  if (attn.rejectedPackages) summaryParts.push(`${attn.rejectedPackages} 组总合流退回`);
  return `<div class="gate-card l3-attention-card" data-l3-attention-total="${attn.total}">
    <h4>第三层执行产出 · 待你处理 (${attn.total})</h4>
    <div style="color:var(--text-sub)">${esc(summaryParts.join(" · "))}</div>
    <div class="l3-attn-list" style="display:flex;flex-direction:column;gap:8px;margin-top:8px;">
      ${attn.items.slice(0, 8).map((it) => {
        const gid = it.group_id || "";
        return `<div class="l3-attn-item" data-l3-kind="${esc(it.kind)}" data-l3-group="${esc(gid)}" style="padding:8px 10px;border-radius:8px;border:1px solid rgba(255,255,255,0.12);background:rgba(255,255,255,0.03);display:flex;flex-direction:column;gap:6px;">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;">
            <strong style="font-size:12.5px;color:var(--text);">${esc(it.title || it.task_id || gid)}</strong>
            <span class="gov-chip" style="font-size:11px;">${esc(kindZh[it.kind] || it.kind)}</span>
          </div>
          <div style="font-size:11.5px;color:var(--text-muted);">${esc([gid, it.task_id, it.discipline].filter(Boolean).join(" · "))}${it.reason ? ` · ${esc(it.reason)}` : ""}</div>
          <div>
            <button type="button" class="quiet-btn btn-xs" data-goto-l3-group="${esc(gid)}" onclick="gotoL3Group('${esc(gid)}')">前往 03 处理 →</button>
          </div>
        </div>`;
      }).join("")}
      ${attn.items.length > 8 ? `<div class="gov-note">另有 ${attn.items.length - 8} 项，请前往 03 执行产出查看。</div>` : ""}
    </div>
  </div>`;
}

const EXECUTION_ENTRY = window.location.pathname.startsWith("/execution/");
const API_BASE = EXECUTION_ENTRY ? "/execution" : window.location.pathname.startsWith("/orchestrator/") ? "/orchestrator" : "";
const IN_STUDIO = window.parent !== window && Boolean(API_BASE);
const EXECUTION_SUMMARY = IN_STUDIO && !EXECUTION_ENTRY;

function withApiBase(url) {
  if (API_BASE && url.startsWith("/api/")) return `${API_BASE}${url}`;
  return url;
}

let ERROR_CATALOG = {};
const ERROR_CATALOG_FALLBACK = {
  ERR_ARCH_PLAN_FAILED: {
    title: "DAG 建图失败",
    meaning: "AI 架构师多次尝试后仍没能生成可用的模块计划；系统已禁止静默回退到机械碎图。",
    action: "请在制作排程页确认模型可用后点击「重新建图」；仍失败请把错误反馈给维护者。",
  },
  ERR_EXEC_CONFLICT: {
    title: "执行层状态冲突",
    meaning: "L2 与 L3 的项目、计划摘要或消息状态不一致，当前操作被拒绝。",
    action: "请先在制作排程页重新同步/刷新项目状态；若提示计划变更，请重新派发。",
  },
  ERR_GATE_NOT_READY: {
    title: "前置条件还没满足",
    meaning: "例如 QA-FINAL 还没通过时，不能进行 G4 封版签字。",
    action: "请先完成并等待前置验收/联调通过，再回来做最终确认。",
  },
  E8_BUILD_OVERWROTE_CANDIDATE: {
    title: "构建脚本覆写了候选产物文件",
    meaning: "构建冒烟脚本（如 tools/build.mjs）用旧源码覆盖了当前候选包修改过的目标文件，导致合流内容失效。",
    action: "请检查构建脚本与联调写域（如 src/main.ts 与 src/main.js）是否一致，修复后重新合流。",
  },
};

const TOTAL_BLOCKER_LABELS_ZH = {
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

const INTEGRATION_CODE_TITLES_ZH = {
  // se_contracts/integration.py 真实 wire 值（无 ERR_ 前缀）
  TOTAL_NOT_COMPLETE: "总工程尚未满足完成/终检条件",
  TOTAL_STATE_CONFLICT: "总工程前置条件未满足",
  TOTAL_MOCK_NOT_RELEASABLE: "Mock 证据不可直接发布",
  TOTAL_DIRTY_PACKAGES: "存在待重新合流的脏任务包",
  TOTAL_QA_FINAL_STALE: "终检报告已过期（需重跑 QA-FINAL）",
  TOTAL_QA_FINAL_NOT_PASSED: "终检（QA-FINAL）尚未通过",
  TOTAL_QA_CONFIG_UNAVAILABLE: "终检 QA 模型配置不可用",
  TOTAL_PACKAGE_NOT_FOUND: "总工程中未找到对应任务包",
  INTEGRATION_OWNER_DISABLED: "当前集成所有权未启用该操作",
  REQUIREMENT_DEFECT: "检测到需求缺陷（需回流策划修改）",
  E8_BUILD_OVERWROTE_CANDIDATE: "构建脚本覆写了候选产物文件",
  // se_contracts/seam_governance.py & _merger_helpers.py 真实 wire 值（带 ERR_ 前缀）
  ERR_SEAM_RECEIPTS_MISSING_OR_FAILED: "跨模块接缝验证未通过",
  ERR_SEAM_RUNNER_DIGEST_UNTRUSTED: "接缝检验器校验摘要不受信任",
  ERR_SEAM_RECEIPT_INCOMPLETE: "接缝验证回执不完整",
  ERR_SEAM_SCENARIO_DIGEST_MISMATCH: "接缝场景摘要与冻结计划不一致",
  ERR_L2_SEAM_RERUN_DISAGREEMENT: "L2 独立复跑接缝结果与执行层不一致",
  ERR_SEAM_REWORK_LIMIT_REACHED: "接缝返工已达上限",
  ERR_TOTAL_QA_PREREQUISITES: "终检前置条件未满足",
};

function lookupIntegrationCodeTitle(code) {
  const raw = String(code || "").trim();
  if (!raw) return "";
  if (INTEGRATION_CODE_TITLES_ZH[raw]) return INTEGRATION_CODE_TITLES_ZH[raw];
  const stripped = raw.replace(/^ERR_/, "");
  if (stripped && INTEGRATION_CODE_TITLES_ZH[stripped]) return INTEGRATION_CODE_TITLES_ZH[stripped];
  const prefixed = raw.startsWith("ERR_") ? raw : `ERR_${raw}`;
  if (INTEGRATION_CODE_TITLES_ZH[prefixed]) return INTEGRATION_CODE_TITLES_ZH[prefixed];
  return "";
}

function formatTotalBlockerText(code, items = []) {
  const key = String(code || "").trim();
  if (!key) return "";
  const zh = TOTAL_BLOCKER_LABELS_ZH[key] || "";
  const list = Array.isArray(items) ? items.map((x) => String(x || "").trim()).filter(Boolean) : [];
  const base = zh ? `${zh}（${key}）` : key;
  return list.length ? `${base}：${list.join("、")}` : base;
}

function extractStructuredBlockersFromDetails(details) {
  if (!details || typeof details !== "object") return [];
  const sources = [details.blockers, details.evidence?.blockers];
  const out = [];
  const seen = new Set();
  for (const src of sources) {
    if (!src) continue;
    if (Array.isArray(src)) {
      for (const item of src) {
        const txt = formatTotalBlockerText(item);
        if (txt && !seen.has(txt)) {
          seen.add(txt);
          out.push(txt);
        }
      }
    } else if (typeof src === "object") {
      for (const [k, v] of Object.entries(src)) {
        const arr = Array.isArray(v) ? v : v && v !== true ? [v] : [];
        const txt = formatTotalBlockerText(k, arr);
        if (txt && !seen.has(txt)) {
          seen.add(txt);
          out.push(txt);
        }
      }
    }
  }
  return out;
}

function _isGenericExecConflictText(msg) {
  const s = String(msg || "").trim();
  if (!s) return true;
  if (/^(?:请求失败|操作请求失败|HTTP\s*\d+(?:\s*操作请求失败)?|执行层状态冲突)$/i.test(s)) return true;
  if (s.includes("L2 与 L3 的项目、计划摘要或消息状态不一致")) return true;
  return false;
}

function _annotateKnownBlockerCodes(text) {
  let out = String(text || "").trim();
  if (!out) return "";
  const matched = [];
  for (const [code, zh] of Object.entries(TOTAL_BLOCKER_LABELS_ZH)) {
    if (out.includes(code) && !out.includes(zh)) {
      matched.push(`${zh}（${code}）`);
    }
  }
  if (matched.length) {
    return `${matched.join("；")} — ${out}`;
  }
  return out;
}

function extractErrorCode(text) {
  const m = String(text || "").match(/ERR_[A-Z0-9_]+/);
  return m ? m[0] : "";
}

function errorEntry(code) {
  if (!code) return null;
  return ERROR_CATALOG[code] || ERROR_CATALOG_FALLBACK[code] || null;
}

function humanizeErrorText(raw, details = null) {
  const text = String(raw || "").trim();
  const code = extractErrorCode(text);
  const cleaned = text
    .replace(/^\[?(?:ERR_[A-Z0-9_]+|\d{3})\]?\s*:?\s*/i, "")
    .replace(/Traceback[\s\S]*$/i, "")
    .trim();

  // 优先透出后端结构化阻断原因（integration_code / blockers），绝不覆盖成笼统“状态不一致”
  if (details && typeof details === "object") {
    const integCode = String(details.integration_code || details.code || "").trim();
    const integTitle = lookupIntegrationCodeTitle(integCode);
    const blockerTexts = extractStructuredBlockersFromDetails(details);
    if (blockerTexts.length || integTitle) {
      const title = integTitle || "前置条件未满足";
      const parts = [];
      if (blockerTexts.length) parts.push(blockerTexts.join("；"));
      if (cleaned && !_isGenericExecConflictText(cleaned)) {
        const alreadyCovered = blockerTexts.some((b) => cleaned.includes(b));
        if (!alreadyCovered) parts.push(cleaned);
      }
      return parts.length ? `${title}：${parts.join(" · ")}` : `${title}（${integCode}）`;
    }
  }

  // ERR_EXEC_CONFLICT 携带具体业务原因时，必须原样保留并补充阻断码中文解释，仅无具体原因时回退通用兜底
  if (code === "ERR_EXEC_CONFLICT" && cleaned && !_isGenericExecConflictText(cleaned)) {
    return _annotateKnownBlockerCodes(cleaned);
  }

  const entry = errorEntry(code);
  if (!entry) {
    return _annotateKnownBlockerCodes(cleaned) || text || "操作没有完成，请稍后重试。";
  }
  let out = `${entry.title}：${entry.meaning}`;
  if (entry.action) out += ` 你可以：${entry.action}`;
  return out;
}

function formatApiError(data, fallbackStatus = 0) {
  const obj = data && typeof data === "object" ? data : {};
  const details = obj.details && typeof obj.details === "object" ? obj.details : null;
  const fields = Array.isArray(details?.fields)
    ? details.fields.map(({ loc, msg }) => `${Array.isArray(loc) ? loc.join(".") : loc} ${msg}`).join(" · ")
    : "";
  const code = String(obj.error_code || extractErrorCode(obj.message || "") || "").trim();
  const rawMsg = String(obj.message || "").trim();
  const raw = `[${code || fallbackStatus || "ERR"}] ${rawMsg || "请求失败"}${fields ? ` ${fields}` : ""}`;

  // 结构化阻断详情优先于后端通用 error_catalog 模板（防止 user_message 用笼统状态冲突盖掉真实阻断）
  const integCode = String(details?.integration_code || details?.code || "").trim();
  const structuredBlockers = extractStructuredBlockersFromDetails(details);
  if (structuredBlockers.length || lookupIntegrationCodeTitle(integCode)) {
    return humanizeErrorText(raw, details);
  }
  if (code === "ERR_EXEC_CONFLICT" && rawMsg && !_isGenericExecConflictText(rawMsg)) {
    return humanizeErrorText(raw, details);
  }
  const userMsg = String(obj.user_message || "").trim();
  if (userMsg) return userMsg;
  return humanizeErrorText(raw, details);
}

async function loadErrorCatalog() {
  try {
    const resp = await fetch(withApiBase("/api/error-catalog"), { headers: { Accept: "application/json" } });
    if (!resp.ok) return;
    const data = await resp.json();
    const map = {};
    for (const entry of data.entries || []) {
      if (entry && entry.code) map[entry.code] = entry;
    }
    ERROR_CATALOG = map;
  } catch (_) {
    /* 字典加载失败时继续用本地兜底与后端中文提示 */
  }
}

function notifyStudio(type, payload = {}) {
  if (!IN_STUDIO) return;
  try {
    window.parent.postMessage({ type, ...payload }, window.location.origin);
  } catch (_) {
    /* ignore */
  }
}

const STUDIO_PROJECT_KEY = "rjgc_studio_active_project_v1";
const L2_VIEW_PREFS_KEY = "rjgc_l2_view_prefs_v1";
let studioExpectedProjectId = "";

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
    /* ignore */
  }
}

function saveL2ViewPrefs() {
  if (EXECUTION_ENTRY) return;
  const activeTab = document.querySelector(".tab-btn.active")?.getAttribute?.("data-tab") || "dag";
  const activeSide = document.querySelector(".side-tab-btn.active")?.getAttribute?.("data-side") || "task";
  safeWriteStorage(L2_VIEW_PREFS_KEY, JSON.stringify({
    tab: activeTab,
    side: activeSide,
    dag_view: dagViewMode || "architecture",
  }));
}

function restoreL2ViewPrefs() {
  if (EXECUTION_ENTRY) return;
  try {
    const raw = safeReadStorage(L2_VIEW_PREFS_KEY);
    if (!raw) return;
    const prefs = JSON.parse(raw);
    if (prefs && typeof prefs === "object") {
      if (prefs.dag_view === "swimlane" || prefs.dag_view === "architecture") {
        // 统一收口为唯一制作工作流视图（旧偏好自动迁移）
        dagViewMode = "architecture";
      }
      if (prefs.tab && prefs.tab !== "dag") {
        const btn = document.querySelector(`.tab-btn[data-tab="${prefs.tab}"]`);
        if (btn && typeof btn.click === "function") btn.click();
      }
      if (prefs.side && prefs.side !== "task") {
        const sBtn = document.querySelector(`.side-tab-btn[data-side="${prefs.side}"]`);
        if (sBtn && typeof sBtn.click === "function") sBtn.click();
      }
    }
  } catch (_) {
    /* ignore */
  }
}

function pickPreferredProjectId(list, preferredIds = []) {
  const arr = Array.isArray(list) ? list : [];
  for (const id of preferredIds) {
    if (id && arr.some((p) => p.project_id === id)) return id;
  }
  if (!arr.length) return "";
  const sorted = [...arr].sort((a, b) => {
    const ta = String(a?.updated_at || a?.last_updated || a?.created_at || "");
    const tb = String(b?.updated_at || b?.last_updated || b?.created_at || "");
    return tb.localeCompare(ta);
  });
  return sorted[0]?.project_id || arr[0]?.project_id || "";
}

function renderL2SyncNotice(missingProjectId) {
  if (typeof document === "undefined") return;
  let el = document.getElementById("l2-sync-notice");
  if (!missingProjectId) {
    if (el) el.remove();
    return;
  }
  if (!el) {
    el = document.createElement("div");
    el.id = "l2-sync-notice";
    el.className = "gov-alert";
    el.style.cssText = "margin:8px 16px 0; padding:8px 12px; font-size:12px;";
    const host = document.querySelector(".main-layout") || document.body;
    if (host && host.parentNode && host !== document.body) {
      host.parentNode.insertBefore(el, host);
    } else if (host && host.insertBefore) {
      host.insertBefore(el, host.firstChild || null);
    }
  }
  el.textContent = `当前在工作台选中的项目「${missingProjectId}」尚未送入制作排程，请先在「01 策划构思」完成定稿并点击「送入制作」。`;
}

function clearL2StaleProjectView(missingPid) {
  disconnectSSE();
  archPlanStopPoll();
  archPlanState.pid = null;
  archPlanState.planning = null;
  archPlanState.error = null;
  currentProjectId = "";
  sessionData = null;
  topologyMeta = null;
  topologyModel = null;
  executionOverview = null;
  l3LiveSnapshot = null;
  _resetL3LiveTrackers();
  selectedTaskId = null;
  selectedGroupId = null;
  selectedTaskDetail = null;
  pendingScenarioApproval = null;
  pendingScenarioPreviewState = { projectId: "", open: false, loading: false, files: [], error: "" };
  activeControlJob = null;
  controlJobAttachToken += 1;
  prepareG2Busy = false;
  loadedTopologyProjectId = null;
  evidenceProjectId = null;
  evidenceStateKey = null;
  qaEvidence = null;
  sseEvents = [];
  sseLastSeq = 0;
  acceptanceContractData = null;
  seamReceiptsData = null;
  l3CriteriaRequestsData = null;
  l3CriteriaMetaData = null;
  runtimeStatusData = null;
  descopingData = null;
  renderL2SyncNotice("");
  if (typeof document === "undefined") return;
  const label = missingPid ? String(missingPid) : "当前项目";
  const hdrName = document.getElementById("hdr-project-name");
  if (hdrName) {
    hdrName.textContent = label;
    hdrName.title = `项目标识：${label}`;
    hdrName.classList.remove("hidden");
  }
  const specEl = document.getElementById("hdr-spec-version");
  if (specEl) specEl.textContent = "—";
  const statePill = document.getElementById("hdr-project-state");
  if (statePill) {
    statePill.textContent = "未送入制作";
    statePill.title = "";
    statePill.classList.remove("pill-warn");
  }
  const wBtn = document.getElementById("btn-warnings");
  if (wBtn) wBtn.classList.add("hidden");
  const wDrawer = document.getElementById("warnings-drawer");
  if (wDrawer) {
    wDrawer.classList.add("hidden");
    wDrawer.innerHTML = "";
  }
  const actionBar = document.getElementById("l2-action-bar");
  if (actionBar) {
    actionBar.classList.add("hidden");
    actionBar.innerHTML = "";
  }
  for (const id of ["btn-auto-run", "btn-pause", "btn-cancel-running"]) {
    const btn = document.getElementById(id);
    if (btn) btn.disabled = true;
  }
  const autoBtn = document.getElementById("btn-auto-run");
  if (autoBtn) autoBtn.textContent = "开始制作";
  const cpPct = document.getElementById("kpi-cp-pct");
  if (cpPct) cpPct.textContent = "—";
  const cpBar = document.getElementById("kpi-cp-bar");
  if (cpBar) cpBar.style.width = "0%";
  const cpDet = document.getElementById("kpi-cp-detail");
  if (cpDet) cpDet.textContent = "未送入制作";
  const allPct = document.getElementById("kpi-all-pct");
  if (allPct) allPct.textContent = "—";
  const allBar = document.getElementById("kpi-all-bar");
  if (allBar) allBar.style.width = "0%";
  const allDet = document.getElementById("kpi-all-detail");
  if (allDet) allDet.textContent = "尚无任务";
  const gateCnt = document.getElementById("kpi-gate-count");
  if (gateCnt) gateCnt.textContent = "0 项";
  const sideBadge = document.getElementById("side-gate-badge");
  if (sideBadge) sideBadge.textContent = "0";
  document.querySelector(".kpi-gates")?.classList.remove("gold-card");
  for (const id of ["btn-quick-g1", "btn-quick-g2-scenarios", "btn-quick-g4", "tab-gov-badge"]) {
    const el = document.getElementById(id);
    if (el) el.classList.add("hidden");
  }
  const dagWrap = document.getElementById("dag-canvas-wrap");
  if (dagWrap) {
    dagWrap.innerHTML = `
      <div class="l2-empty-card" role="status">
        <span class="l2-empty-badge">未送入制作</span>
        <h3 class="l2-empty-title">项目「${esc(label)}」尚在策划构思阶段</h3>
        <p class="l2-empty-desc">项目「${esc(label)}」尚在策划构思阶段，还没有送入制作排程。完成策划定稿后点击「送入制作」，即可在此查看模块流程图与排程。</p>
        <div class="l2-empty-actions">
          <button type="button" class="primary-btn" id="btn-l2-empty-back-l1">← 返回策划构思继续定稿</button>
        </div>
      </div>`;
    const backBtn = document.getElementById("btn-l2-empty-back-l1");
    if (backBtn) {
      backBtn.onclick = () => {
        if (IN_STUDIO) {
          notifyStudio("studio:switch-layer", { layer: "deliberation", project_id: missingPid || "" });
        } else {
          showToast("请在工作台顶栏切回「01 策划构思」继续定稿");
        }
      };
    }
  }
  const detailBox = document.getElementById("task-detail-box");
  if (detailBox) detailBox.innerHTML = `<div class="empty-tip">项目尚未送入制作排程，暂无任务详情。</div>`;
  const gatesBox = document.getElementById("gates-todo-box");
  if (gatesBox) gatesBox.innerHTML = `<div class="empty-tip">暂无待确认事项。</div>`;
  for (const id of ["gantt-container", "delta-container", "governance-container"]) {
    const box = document.getElementById(id);
    if (box) box.innerHTML = `<div class="empty-tip">项目尚未送入制作排程。</div>`;
  }
}

function emitL2State(opts = {}) {
  if (!IN_STUDIO) return;
  const userSelected = Boolean(opts.userSelected);
  const fromStudio = Boolean(opts.fromStudio);
  if (studioExpectedProjectId && studioExpectedProjectId !== currentProjectId && !userSelected) {
    return;
  }
  if (EXECUTION_ENTRY) {
    notifyStudio("studio:l3-state", {
      project_id: sessionData?.project_id || currentProjectId,
      user_selected: userSelected,
      from_studio: fromStudio,
    });
    return;
  }
  const s = sessionData;
  const tasks = Object.values(s?.tasks || {});
  const waitingTasks = tasks.filter((t) => t.state === "WAITING_DECISION").length;
  const projGate = s && (s.project_state === "AWAITING_TECH_CONFIRM" || s.project_state === "AWAITING_RELEASE") ? 1 : 0;
  const l3Attn = countL3HumanAttention(l3LiveSnapshot);
  notifyStudio("studio:l2-state", {
    project_id: s?.project_id || currentProjectId || null,
    spec_version: s?.spec_version || null,
    project_state: s?.project_state || null,
    progress_cp: s?.cpm?.progress_cp ?? 0,
    pending_gates: waitingTasks + projGate + l3Attn.total,
    l3_human_attention_total: l3Attn.total,
    l3_waiting_dispositions: l3Attn.waitingDispositions,
    l3_pending_reviews: l3Attn.pendingReviews,
    l3_pending_group_reviews: l3Attn.pendingGroupReviews,
    l3_rejected_packages: l3Attn.rejectedPackages,
    change_requests_count: (s?.change_requests || []).length,
    projects_count: projectsMeta.length,
    user_selected: userSelected,
    from_studio: fromStudio,
  });
}

async function apiGet(url) {
  const resp = await fetch(withApiBase(url));
  const data = await resp.json();
  if (!resp.ok) {
    const code = data.error_code || extractErrorCode(data.message || "");
    const err = new Error(formatApiError(data, resp.status));
    err.errorCode = code;
    err.rawMessage = data.message || "";
    err.status = resp.status;
    err.data = data;
    throw err;
  }
  return data;
}

async function apiPost(url, payload = {}) {
  const resp = await fetch(withApiBase(url), {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  const data = await resp.json();
  if (!resp.ok) {
    const code = data.error_code || extractErrorCode(data.message || "");
    const err = new Error(formatApiError(data, resp.status));
    err.errorCode = code;
    err.rawMessage = data.message || "";
    err.status = resp.status;
    err.data = data;
    throw err;
  }
  return data;
}

// Async control jobs: dispatch/step/sync/etc. return 202 + job_id and run in the background.
// Poll GET .../control-jobs/<job_id> until terminal, then resolve with the job result payload.
async function waitControlJob(projectId, jobOrId, { timeoutMs = 10 * 60 * 1000, intervalMs = 900 } = {}) {
  const jobId = typeof jobOrId === "string" ? jobOrId : jobOrId?.job_id;
  if (!jobId) return jobOrId || {};
  const started = Date.now();
  let lastStatus = null;
  for (;;) {
    const job = await apiGet(`/api/projects/${encodeURIComponent(projectId)}/control-jobs/${encodeURIComponent(jobId)}`);
    if (job.status === "SUCCEEDED") return job.result || {};
    if (job.status === "FAILED") {
      const err = job.error || {};
      throw new Error(formatApiError(err, "ERR_JOB_FAILED"));
    }
    if (job.status !== lastStatus) {
      lastStatus = job.status;
      showToast(job.status === "PENDING" ? "后台任务排队中，完成后会自动刷新…" : "后台任务执行中，请稍候…");
    }
    if (Date.now() - started > timeoutMs) {
      throw new Error(`[ERR_JOB_TIMEOUT] 后台任务 ${jobId} 仍在运行，请稍后刷新查看结果`);
    }
    await new Promise((resolve) => setTimeout(resolve, intervalMs));
  }
}

async function runExclusiveControlJob(url, payload = {}, fallbackSyncUrl = null) {
  const pid = currentProjectId;
  const setActive = (jobId, action) => {
    activeControlJob = { project_id: pid, job_id: jobId, action: action || "control", status: "RUNNING" };
    controlJobAttachToken += 1;
    syncControlActionButtons();
    try { renderSideGates(); } catch {}
  };
  const clearActive = () => {
    if (activeControlJob && activeControlJob.project_id === pid) {
      activeControlJob = null;
    }
    syncControlActionButtons();
  };
  try {
    const job = await apiPost(url, payload);
    // New contract: 202 + job_id. Fall back transparently for an older synchronous server.
    if (job && job.job_id && job.status) {
      setActive(job.job_id, job.action || "control");
      try {
        return await waitControlJob(pid, job);
      } finally {
        clearActive();
      }
    }
    return job || {};
  } catch (err) {
    if (
      err &&
      err.status === 409 &&
      err.data?.error_code === "ERR_JOB_CONFLICT" &&
      err.data?.details?.active_job_id
    ) {
      const actJobId = err.data.details.active_job_id;
      const actName = err.data.details.active_action || "control";
      showToast(`检测到已有进行中的后台控制任务（${actName}），已自动接入等待完成…`);
      setActive(actJobId, actName);
      try {
        return await waitControlJob(pid, actJobId);
      } finally {
        clearActive();
      }
    }
    if (fallbackSyncUrl && err && err.status === 404) {
      return await apiPost(fallbackSyncUrl, payload);
    }
    throw err;
  }
}

async function runExecutionDispatch(payload = {}) {
  return await runExclusiveControlJob(
    `/api/projects/${encodeURIComponent(currentProjectId)}/execution/dispatch`,
    payload
  );
}

async function studioPost(url, payload = {}) {
  const resp = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    throw new Error(formatApiError(data, resp.status));
  }
  return data;
}

async function loadEnginePlugins() {
  try {
    const res = await fetch(IN_STUDIO ? "/api/studio/engine-plugins?probe=0" : withApiBase("/api/engine-plugins"));
    if (!res.ok) return;
    const data = await res.json();
    enginePluginsMeta = (data.plugins || []).filter((p) => p.enabled !== false);
  } catch {
    enginePluginsMeta = [];
  }
}

async function bootstrap() {
  if (IN_STUDIO) document.body.classList.add("in-studio");
  const qParams = new URLSearchParams(window.location.search);
  const urlPid = qParams.get("project") || qParams.get("project_id") || "";
  const storedPid = safeReadStorage(STUDIO_PROJECT_KEY);
  const preferredPid = urlPid || storedPid;
  if (EXECUTION_ENTRY) {
    document.body.classList.add("execution-only");
    document.title = "产出验收 · 游策工作台";
    const bt = document.querySelector(".brand-title");
    if (bt) bt.textContent = "产出验收";
    const execToolsEl = document.getElementById("execution-tools");
    if (execToolsEl) {
      execToolsEl.classList.remove("hidden");
      execToolsEl.hidden = false;
    }
    bindStaticEvents();
    document.querySelector('[data-tab="execution"]')?.click();
    if (preferredPid) {
      currentProjectId = preferredPid;
      studioExpectedProjectId = preferredPid;
      const hdrNameFast = document.getElementById("hdr-project-name");
      if (hdrNameFast) {
        hdrNameFast.textContent = projectDisplayName(currentProjectId);
        hdrNameFast.title = `项目标识：${currentProjectId}`;
        hdrNameFast.classList.remove("hidden");
      }
      // 极速首屏：直接开启执行层拉取与加载态，不阻塞在 error-catalog / project-list / engine-plugins 上
      executionBoard.open(currentProjectId, null);
      executionChecks.sync(currentProjectId);
      emitL2State({ userSelected: false, fromStudio: Boolean(urlPid) });
    }
    void loadErrorCatalog();
    await refreshProjectsList().catch(() => {});
    const pSel = document.getElementById("project-select");
    if (preferredPid) {
      if (pSel && projectsMeta.some(({ project_id }) => project_id === preferredPid)) {
        pSel.value = preferredPid;
      }
      const hdrNameRef = document.getElementById("hdr-project-name");
      if (hdrNameRef) {
        hdrNameRef.textContent = projectDisplayName(preferredPid);
        hdrNameRef.title = `项目标识：${preferredPid}`;
        hdrNameRef.classList.remove("hidden");
      }
      return;
    }
    if (!currentProjectId) {
      currentProjectId = pickPreferredProjectId(projectsMeta, []);
    }
    if (currentProjectId) {
      if (pSel && projectsMeta.some(({ project_id }) => project_id === currentProjectId)) {
        pSel.value = currentProjectId;
      }
      const hdrName = document.getElementById("hdr-project-name");
      if (hdrName) {
        hdrName.textContent = projectDisplayName(currentProjectId);
        hdrName.title = `项目标识：${currentProjectId}`;
        hdrName.classList.remove("hidden");
      }
      executionBoard.open(currentProjectId, null);
      executionChecks.sync(currentProjectId);
    }
    emitL2State({ userSelected: false, fromStudio: Boolean(urlPid) });
    return;
  }
  await loadErrorCatalog();
  bindStaticEvents();
  await Promise.all([refreshProjectsList(), loadEnginePlugins()]);
  const l2ModelsBtn = document.getElementById("btn-l2-models");
  if (l2ModelsBtn && !IN_STUDIO) l2ModelsBtn.classList.remove("hidden");
  if (preferredPid && projectsMeta.some((p) => p.project_id === preferredPid)) {
    currentProjectId = preferredPid;
    studioExpectedProjectId = preferredPid;
    renderL2SyncNotice("");
  } else if (preferredPid) {
    studioExpectedProjectId = preferredPid;
    clearL2StaleProjectView(preferredPid);
  } else if (!currentProjectId) {
    currentProjectId = pickPreferredProjectId(projectsMeta, []);
  }
  restoreL2ViewPrefs();
  if (currentProjectId) {
    const pSel = document.getElementById("project-select");
    if (pSel) pSel.value = currentProjectId;
    await refreshSession();
    connectSSE(currentProjectId);
    const urlTaskId = qParams.get("task_id") || "";
    const urlReqId = qParams.get("req_id") || "";
    const urlGroupId = qParams.get("group_id") || qParams.get("group") || "";
    if (urlTaskId || urlReqId || urlGroupId) {
      await focusTaskAndScenarioFromL3({
        task_id: urlTaskId,
        req_id: urlReqId,
        group_id: urlGroupId,
      });
    }
  }
  startL2FallbackPolling();
}

function setL2LoadingBar(active) {
  const el = document.getElementById("l2-top-loading-bar");
  if (el) el.classList.toggle("active", Boolean(active));
}

let l2FallbackPollTimer = null;
function startL2FallbackPolling() {
  if (l2FallbackPollTimer) clearInterval(l2FallbackPollTimer);
  l2FallbackPollTimer = setInterval(async () => {
    if (typeof document !== "undefined" && document.hidden) return;
    if (EXECUTION_ENTRY) return;
    const activeEl = typeof document !== "undefined" ? document.activeElement : null;
    if (activeEl && ["INPUT", "TEXTAREA", "SELECT"].includes(activeEl.tagName)) return;
    try {
      await refreshProjectsList();
      if (studioExpectedProjectId && !currentProjectId && projectsMeta.some((p) => p.project_id === studioExpectedProjectId)) {
        currentProjectId = studioExpectedProjectId;
        renderL2SyncNotice("");
        const pSel = document.getElementById("project-select");
        if (pSel) pSel.value = currentProjectId;
        await refreshSession();
        connectSSE(currentProjectId);
        return;
      }
      if (currentProjectId) {
        await refreshSession();
      }
    } catch {
      /* ignore transient poll error */
    }
  }, 15000);
}

function projectDisplayName(pid) {
  const clean = String(pid || "").trim();
  if (!clean) return "";
  if (sessionData && sessionData.project_id === clean && sessionData.project_name) {
    return sessionData.project_name;
  }
  const hit = (projectsMeta || []).find((p) => p && p.project_id === clean);
  if (hit && hit.project_name) return hit.project_name;
  if (l3LiveSnapshot && l3LiveSnapshot.project_id === clean && l3LiveSnapshot.project_name) {
    return l3LiveSnapshot.project_name;
  }
  return clean;
}

async function refreshProjectsList() {
  const res = await apiGet("/api/projects");
  projectsMeta = res.projects || [];
  fixturesMeta = res.fixtures || [];
  concurrencyMap = res.concurrency || {};
  isMockMode = Boolean(res.mock_mode);

  const pSel = document.getElementById("project-select");
  pSel.innerHTML = projectsMeta
    .map((p) => {
      const label = p.project_name || p.project_id;
      return `<option value="${esc(p.project_id)}" title="项目标识：${esc(p.project_id)}">${esc(label)}</option>`;
    })
    .join("");
  if (currentProjectId) {
    pSel.value = currentProjectId;
    pSel.title = `切换项目（当前标识：${currentProjectId}）`;
  }

  const fSel = document.getElementById("fixture-select");
  fSel.innerHTML = fixturesMeta
    .map((f) => `<option value="${esc(f.path)}">${esc(f.label)}</option>`)
    .join("");
  if (fixturesMeta.length > 1) {
    fSel.value = fixturesMeta[fixturesMeta.length - 1].path;
  }
}

async function refreshSession() {
  if (!currentProjectId) return;
  if (EXECUTION_ENTRY) {
    executionBoard.open(currentProjectId, null);
    executionChecks.sync(currentProjectId);
    emitL2State();
    return;
  }
  const reqPid = currentProjectId;
  const mySessionSeq = ++sessionReqSeq;
  if (l3LiveSnapshot && l3LiveSnapshot.project_id && l3LiveSnapshot.project_id !== reqPid) {
    l3LiveSnapshot = null;
    _resetL3LiveTrackers();
  }
  archPlanActivateProject(reqPid);
  setL2LoadingBar(true);
  try {
    const res = await apiGet(`/api/projects/${encodeURIComponent(reqPid)}/session`);
    if (reqPid !== currentProjectId || mySessionSeq < sessionAppliedSeq) return; // 请求期间已切换项目或有更新请求已生效：丢弃旧响应
    sessionAppliedSeq = Math.max(sessionAppliedSeq, mySessionSeq);
    sessionData = res.session;
    concurrencyMap = res.concurrency || concurrencyMap;
    if (typeof res.mock_mode === "boolean") {
      isMockMode = res.mock_mode;
    }
    if (Array.isArray(res.events_tail)) {
      sseEvents = res.events_tail;
    }
    const sessSeq = Number(sessionData?.last_event_seq || 0);
    if (sessSeq > sseLastSeq) sseLastSeq = sessSeq;

    // 阶段 1（~15ms）：先立刻画出项目标题、状态、进度百分比与顶部行动条，杜绝白屏/假 0%
    if (loadedTopologyProjectId !== reqPid) {
      loadedTopologyProjectId = reqPid;
      selectedGroupId = null;
      resetArchViewState();
    }
    const taskIdsFast = Object.keys(sessionData.tasks || {});
    if (!selectedTaskId || !sessionData.tasks[selectedTaskId]) {
      const waitingFast = taskIdsFast.find((tid) => sessionData.tasks[tid].state === "WAITING_DECISION");
      selectedTaskId = waitingFast || taskIdsFast[0] || null;
    }
    topologyModel = deriveTopology(sessionData, executionOverview, topologyMeta);
    renderHeader();
    renderKpis();
    renderL2ActionBar();

    // 阶段 2（~100ms）：并行拉取 execution 与 topology，立刻渲染流程图与侧栏
    const encPid = encodeURIComponent(reqPid);
    const [execRes, topoRes] = await Promise.all([
      apiGet(`/api/projects/${encPid}/execution`).catch(() => null),
      topologyEndpointSupported
        ? apiGet(`/api/projects/${encPid}/topology`).catch((err) => {
            if (err?.errorCode === "ERR_NOT_FOUND" || String((err && err.message) || "").includes("ERR_NOT_FOUND")) {
              topologyEndpointSupported = false;
            }
            return null;
          })
        : Promise.resolve(null),
    ]);
    if (reqPid !== currentProjectId || mySessionSeq < sessionAppliedSeq) return;
    sessionAppliedSeq = Math.max(sessionAppliedSeq, mySessionSeq);
    executionOverview = execRes;
    topologyMeta = topoRes;
    archPlanSyncTopology(topologyMeta);
    topologyModel = deriveTopology(sessionData, executionOverview, topologyMeta);
    renderAll();
    executionBoard.sync(reqPid, sessionData.spec_version);
    executionChecks.sync(reqPid);

    // 阶段 3（非阻塞）：并行拉取慢接口（优先使用轻量 L3 live-status 避免每轮拉取 13MB 全量快照）
    const fetchL3Snap = (IN_STUDIO || API_BASE === "/orchestrator")
      ? fetch(`/execution/api/projects/${encPid}/live-status`)
          .then((r) => (r.ok ? r.json() : null))
          .catch(() => null)
      : Promise.resolve(null);
    const [acRes, srRes, l3CcrRes, rtRes, descRes, jobsRes, l3SnapRes, taskDetailRes] = await Promise.all([
      apiGet(`/api/projects/${encPid}/acceptance-contract`).catch(() => null),
      apiGet(`/api/projects/${encPid}/seam-receipts`).catch(() => null),
      apiGet(`/api/projects/${encPid}/execution/criteria-change-requests`).catch(() => null),
      apiGet(`/api/projects/${encPid}/runtime-status`).catch(() => null),
      apiGet(`/api/projects/${encPid}/descoping`).catch(() => null),
      apiGet(`/api/projects/${encPid}/control-jobs`).catch(() => null),
      fetchL3Snap,
      selectedTaskId
        ? apiGet(`/api/projects/${encPid}/tasks/${encodeURIComponent(selectedTaskId)}`).catch(() => null)
        : Promise.resolve(null),
      refreshModeAndEvidence().catch(() => null),
    ]);
    if (reqPid !== currentProjectId || mySessionSeq < sessionAppliedSeq) return;
    sessionAppliedSeq = Math.max(sessionAppliedSeq, mySessionSeq);
    _applyL3LiveSnapshot(l3SnapRes, reqPid);
    acceptanceContractData = acRes;
    seamReceiptsData = srRes;
    l3CriteriaMetaData = l3CcrRes && typeof l3CcrRes === "object" ? l3CcrRes : null;
    l3CriteriaRequestsData = l3CriteriaMetaData ? (l3CriteriaMetaData.requests || {}) : null;
    runtimeStatusData = rtRes;
    descopingData = descRes;
    if (taskDetailRes !== null || selectedTaskId) selectedTaskDetail = taskDetailRes;
    const controlJobs = Array.isArray(jobsRes?.jobs) ? jobsRes.jobs : [];
    const runningJob = controlJobs.find(
      (j) => j && EXCLUSIVE_CONTROL_ACTIONS.has(j.action) && (j.status === "PENDING" || j.status === "RUNNING")
    );
    if (runningJob) {
      if (!activeControlJob || activeControlJob.project_id !== reqPid || activeControlJob.job_id !== runningJob.job_id) {
        attachActiveControlJob(reqPid, runningJob.job_id, runningJob.action);
      }
    } else if (activeControlJob && activeControlJob.project_id === reqPid && !autoRunBusy && !prepareG2Busy) {
      activeControlJob = null;
    }
    syncControlActionButtons();
    if (sseEvents.length === 0 && sessSeq > 0) {
      const evResp = await apiGet(`/api/projects/${encPid}/events?since_seq=${Math.max(0, sessSeq - 80)}`).catch(() => null);
      if (reqPid === currentProjectId && evResp && Array.isArray(evResp.events)) {
        sseEvents = evResp.events.slice(-80);
        if (sseEvents.length) sseLastSeq = Math.max(sseLastSeq, Number(sseEvents[sseEvents.length - 1].seq || 0));
      }
    }
    const pubApproval = executionOverview?.plan?.published_plan?.acceptance?.acceptance_basis?.scenario_approval;
    if (pendingScenarioApproval && pendingScenarioApproval.project_id === reqPid) {
      if (pubApproval && pubApproval.manifest_sha256 === pendingScenarioApproval.manifest_sha256 && !acceptanceContractData?.g2_reapproval_required) {
        pendingScenarioApproval = null;
      }
    }
    if (!runningJob && (!pendingScenarioApproval || pendingScenarioApproval.project_id !== reqPid)) {
      const lastDispJob = controlJobs.find(
        (j) => j && j.status === "SUCCEEDED" && (j.action === "dispatch" || j.action === "step")
      );
      if (lastDispJob) {
        const disp = lastDispJob.action === "step" ? (lastDispJob.result?.dispatched || {}) : (lastDispJob.result || {});
        const alreadyApprovedAfter = Boolean(
          pubApproval &&
          !acceptanceContractData?.g2_reapproval_required &&
          (
            (disp.manifest_sha256 && pubApproval.manifest_sha256 === disp.manifest_sha256) ||
            (pubApproval.approved_at && lastDispJob.finished_at && String(pubApproval.approved_at) >= String(lastDispJob.finished_at))
          )
        );
        const dispatchedCount = Object.keys(executionOverview?.dispatched || {}).length;
        if (disp.scenario_approval_required && !alreadyApprovedAfter && (dispatchedCount === 0 || acceptanceContractData?.g2_reapproval_required)) {
          pendingScenarioApproval = {
            project_id: reqPid,
            manifest_sha256: disp.manifest_sha256 || "",
            scenario_files: disp.scenario_files || {},
            dispatch_blockers: disp.dispatch_blockers || {},
            scenario_authoring_errors: disp.scenario_authoring_errors || [],
          };
        }
      }
    }
    if (reqPid !== currentProjectId || mySessionSeq < sessionAppliedSeq) return;
    topologyModel = deriveTopology(sessionData, executionOverview, topologyMeta);
    renderAll();
    // 旧项目（无 architecture）：按 planning 自动触发一次规划 POST 并轮询；ready 后自动展示架构视图。
    archPlanAfterRefresh(reqPid);
  } finally {
    setL2LoadingBar(false);
  }
}

async function refreshModeAndEvidence() {
  // 三层有效模式：优先读 Studio 汇总（同时含 L1/L2/L3 mock 标记），
  // 单层直连时退化为本层 QA 配置；绝不只凭 L2 mock 标记就显示「实时」。
  let mode = null;
  // API_BASE === "/orchestrator" 表示本页挂在 Studio 单端口下（iframe 或直接访问 /orchestrator/），
  // 此时可读到跨三层汇总的 /api/studio/status；独立部署的编排器则只能退化到本层配置。
  if (IN_STUDIO || API_BASE === "/orchestrator") {
    try {
      const studio = await fetch("/api/studio/status").then((r) => (r.ok ? r.json() : null));
      if (studio) {
        mode = buildModeSummary({ ...studio, source: "studio_status" });
      }
    } catch {
      mode = null;
    }
  }
  if (!mode) {
    let qaMock = null;
    try {
      const settings = await apiGet("/api/settings/qa-model");
      qaMock = Boolean(settings && settings.force_mock);
    } catch {
      qaMock = null;
    }
    mode = buildModeSummary({
      orchestrator_mock: qaMock == null ? isMockMode : qaMock,
      execution_mock: null,
      source: "orchestrator_local",
    });
  }
  // 证据报告体积可达数百 KB：仅在项目切换或状态/事件推进时重取，避免 SSE 触发的高频刷新。
  // 隐藏 iframe 或切至「+ 新建项目」时 currentProjectId 可能为空，直接跳过避免发出 /projects//evidence 404。
  const evPid = String(currentProjectId || "").trim();
  if (!evPid) {
    qaEvidence = null;
    evidenceProjectId = "";
    evidenceStateKey = "";
    layerMode = mode;
    return;
  }
  const stateKey = [
    evPid,
    sessionData && sessionData.project_state,
    sessionData && sessionData.qa_final_report_ref,
    sessionData && sessionData.last_event_seq,
  ].join("|");
  if (evidenceProjectId !== evPid || evidenceStateKey !== stateKey) {
    try {
      qaEvidence = await apiGet(`/api/projects/${encodeURIComponent(evPid)}/evidence`);
    } catch {
      qaEvidence = null;
    }
    evidenceProjectId = evPid;
    evidenceStateKey = stateKey;
  }
  const qaSummary = resolveQaSummary(qaEvidence);
  if (qaSummary) mode.qaVerification = qaSummary.verificationMode;
  layerMode = mode;
}

function disconnectSSE() {
  if (eventSource) {
    eventSource.close();
    eventSource = null;
  }
  if (sseRefreshTimer) {
    clearTimeout(sseRefreshTimer);
    sseRefreshTimer = null;
  }
}

function connectSSE(projectId) {
  if (EXECUTION_ENTRY) return;
  disconnectSSE();
  if (!projectId) return;
  if (!studioLayerActive || (typeof document !== "undefined" && document.hidden)) return;
  const tailSeq = sseEvents.length ? Number(sseEvents[sseEvents.length - 1].seq || 0) : 0;
  const lastSeq = Math.max(sseLastSeq, Number(sessionData?.last_event_seq || 0), tailSeq);
  sseLastSeq = lastSeq;
  eventSource = new EventSource(
    withApiBase(`/api/projects/${encodeURIComponent(projectId)}/events/stream?since_seq=${lastSeq}`)
  );
  const onAnyEvent = (ev) => {
    try {
      const obj = JSON.parse(ev.data);
      const seq = Number(obj.seq || 0);
      if (seq > 0 && seq <= sseLastSeq) return;
      if (seq > sseLastSeq) sseLastSeq = seq;
      sseEvents.push(obj);
      if (sseEvents.length > 80) sseEvents.shift();
      if (sseRefreshTimer) clearTimeout(sseRefreshTimer);
      sseRefreshTimer = setTimeout(() => {
        sseRefreshTimer = null;
        if (currentProjectId === projectId) void refreshSession();
      }, 350);
    } catch {
      /* ignore keepalive */
    }
  };
  [
    "PROJECT_LOADED",
    "SESSION_RECOVERED",
    "DELTA_UPGRADE_APPLIED",
    "ARCHITECTURE_PLANNED",
    "GATE_G1_CONFIRMED",
    "GATE_G2_DECIDED",
    "GATE_G3_CR_EXPORTED",
    "GATE_G4_RELEASED",
    "GATE_G4_REJECTED",
    "SCENARIO_AUTHORED",
    "SCENARIO_AUTHOR_FALLBACK",
    "ACCEPTANCE_SCENARIOS_APPROVED",
    "ACCEPTANCE_CONTRACT_MIGRATED",
    "E1_GROUP_DISPATCHED",
    "E1_GROUP_DISPATCH_FAILED",
    "E8_DELIVERY_RECEIVED",
    "E8_TECH_ACCEPTED",
    "E8_TECH_REJECTED",
    "E8_PACKAGE_ACCEPTED",
    "E8_PACKAGE_REJECTED",
    "E8_MILESTONE_ACTIVE",
    "XINTEG_VERIFIED",
    "SEAM_RECEIPT_VERIFIED",
    "SEAM_RECEIPT_REJECTED",
    "SEAM_FAULT_DIAGNOSED",
    "CRITERIA_CHANGE_RECEIVED",
    "CRITERIA_CHANGE_ADJUDICATED",
    "CRITERIA_CHANGE_REVIEWED",
    "CRITERIA_CHANGE_REJECTED",
    "CRITERIA_CHANGE_WITHDRAWN",
    "CRITERIA_CHANGE_RESOLVED_BY_DELTA_RFC",
    "CRITERIA_CHANGE_REJECTED_BY_DELTA_RFC",
    "CHANGE_REQUEST_EXPORTED",
    "DESCOPING_PROPOSED",
    "DESCOPING_APPROVED",
    "DESCOPING_REJECTED",
    "TASK_REWORK_STOPPED",
    "EXECUTION_ESCALATED",
    "PILOT_GATE_PASSED",
    "QA_FINAL_COMPLETED",
    "PROJECT_STATE_CHANGED",
    "RUNNING_TASKS_CANCELLED",
    "BUDGET_EXHAUSTED",
    "ORCHESTRATOR_ERROR",
  ].forEach((name) => eventSource.addEventListener(name, onAnyEvent));
}

function getIntegrationOwner() {
  return runtimeStatusData?.integration_owner
    || executionOverview?.integration_owner
    || (executionOverview?.l3_integration ? "execution" : "execution");
}

function hasPendingG2ScenarioApproval() {
  if (pendingScenarioApproval && pendingScenarioApproval.project_id === currentProjectId) return true;
  if (acceptanceContractData?.g2_reapproval_required) return true;
  const l3Reqs = Object.values(l3CriteriaRequestsData || {});
  if (l3Reqs.some((r) => r && r.status === "APPROVED_PENDING_SCENARIO_G2")) return true;
  return false;
}

function countGovernancePending() {
  const l3Reqs = Object.values(l3CriteriaRequestsData || {});
  const pendingL3Ccrs = l3Reqs.filter((r) => r && (r.status === "AWAITING_DECISION" || r.status === "APPROVED_PENDING_SCENARIO_G2")).length;
  const pendingDesc = Array.isArray(descopingData?.pending_proposals)
    ? descopingData.pending_proposals.length
    : Number(executionOverview?.descoping?.pending_count || 0);
  const seamMap = seamReceiptsData?.receipts || executionOverview?.seam_receipts || {};
  const failedSeams = Object.values(seamMap).filter((r) => r && ["FAILED", "FAIL"].includes(String(r.status || "").toUpperCase())).length;
  return { pendingL3Ccrs, pendingDesc, failedSeams, total: pendingL3Ccrs + pendingDesc + failedSeams };
}

function renderAll() {
  if (!sessionData) return;
  renderHeader();
  renderKpis();
  renderL2ActionBar();
  renderDagView();
  renderGantt();
  renderDeltaView();
  renderGovernanceView();
  renderInternalsView();
  renderSideGates();
  renderTaskDetail();
  emitL2State();
}

function renderHeader() {
  const s = sessionData;
  const qaSummary = resolveQaSummary(qaEvidence);
  const mode = layerMode || buildModeSummary({ orchestrator_mock: isMockMode, source: "fallback" });
  const modePill = document.getElementById("mode-pill");
  modePill.textContent = modeSummaryLabel(mode);
  modePill.title = modeSummaryTip(mode);
  modePill.setAttribute("data-mode-overall", mode.overall || "unknown");
  modePill.classList.toggle("pill-warn", mode.overall !== "live");
  modePill.classList.toggle("pill-ok", mode.overall === "live");
  modePill.classList.remove("hidden");
  const displayName = s.project_name || projectDisplayName(s.project_id) || s.project_id;
  const hdrPid = document.getElementById("hdr-project-id");
  hdrPid.textContent = displayName;
  hdrPid.dataset.projectId = s.project_id;
  hdrPid.title = `项目标识：${s.project_id}`;
  const hdrName = document.getElementById("hdr-project-name");
  if (hdrName) {
    hdrName.textContent = displayName;
    hdrName.title = `项目标识：${s.project_id}`;
    hdrName.classList.remove("hidden");
  }
  for (const id of ["btn-pause", "btn-cancel-running"]) {
    const btn = document.getElementById(id);
    if (btn) btn.disabled = false;
  }
  const pSel = document.getElementById("project-select");
  if (pSel) {
    pSel.title = `切换项目（当前标识：${s.project_id}）`;
    const activeOpt = [...pSel.options].find((o) => o.value === s.project_id);
    if (activeOpt && displayName && activeOpt.textContent !== displayName) {
      activeOpt.textContent = displayName;
    }
  }
  if (!EXECUTION_ENTRY && typeof document !== "undefined") {
    document.title = `${displayName} · 制作排程`;
  }
  document.getElementById("hdr-spec-version").textContent = s.spec_version;
  document.getElementById("hdr-parent-version").textContent = s.parent_version || "首版";
  document.getElementById("hdr-scope-tier").textContent = s.scope_tier;
  document.getElementById("hdr-lead-pillars").textContent = (s.lead_pillars || []).join(" · ");
  const statePill = document.getElementById("hdr-project-state");
  statePill.textContent = projectStateLabel(s.project_state, qaSummary);
  statePill.title =
    s.project_state === "RELEASED"
      ? qaSummary && qaSummary.isReal
        ? "已通过真实 QA-FINAL 验收并封版发布"
        : "项目已标记完成，但最近一次 QA-FINAL 不是真实验收（mock / build_smoke 未真实通过 / 存在阻塞项），不能等同于真实发布"
      : "";
  statePill.classList.toggle("pill-warn", s.project_state === "RELEASED" && !(qaSummary && qaSummary.isReal));

  const wBtn = document.getElementById("btn-warnings");
  const warns = s.warnings || [];
  if (warns.length > 0) {
    wBtn.classList.remove("hidden");
    document.getElementById("hdr-warnings-count").textContent = String(warns.length);
  } else {
    wBtn.classList.add("hidden");
  }
  document.getElementById("warnings-drawer").innerHTML = warns.map((w) => `<div>• ${esc(w)}</div>`).join("");
  const standaloneBtn = document.getElementById("btn-open-arch-standalone");
  if (standaloneBtn && s.project_id) {
    standaloneBtn.href = `architecture.html?project=${encodeURIComponent(s.project_id)}`;
  }
}

function getPrestartReadiness() {
  const raw =
    executionOverview?.prestart_readiness
    || runtimeStatusData?.prestart_readiness
    || sessionData?.prestart_readiness
    || null;
  const s = sessionData || {};
  const engId = String(s.tech_profile?.engine_plugin_id || raw?.engine_plugin_id || "").trim() || null;
  const engineSelected =
    raw && typeof raw.engine_selected === "boolean"
      ? raw.engine_selected
      : Boolean(s.project_state !== "AWAITING_TECH_CONFIRM" && engId);
  const effectiveMock = Boolean(isMockMode || (layerMode && layerMode.overall === "mock") || raw?.mock_mode);
  const modelConfigured =
    effectiveMock
      ? true
      : raw && typeof raw.model_configured === "boolean"
        ? raw.model_configured
        : false;
  const blockingReasons = Array.isArray(raw?.blocking_reasons) ? raw.blocking_reasons.filter(Boolean) : [];
  if (!engineSelected && !blockingReasons.length) {
    blockingReasons.push("请先选定技术栈（HTML5 Web / Godot 4）后再开始");
  }
  if (!modelConfigured && !blockingReasons.some((r) => String(r).includes("模型"))) {
    blockingReasons.push("尚未配置可用的 AI 模型，请先在「模型中心」完成配置并测通后再开始。");
  }
  return {
    ready: Boolean(engineSelected && modelConfigured),
    engine_selected: engineSelected,
    engine_plugin_id: engId,
    model_configured: modelConfigured,
    mock_mode: effectiveMock,
    blocking_reasons: blockingReasons,
  };
}

function getProjectTargetDevHours() {
  const raw =
    sessionData?.target_dev_hours
    ?? executionOverview?.target_dev_hours
    ?? runtimeStatusData?.target_dev_hours
    ?? null;
  const n = Number(raw);
  return Number.isFinite(n) && n >= 1 && n <= 2000 ? n : null;
}

function formatTargetDevHoursBadge(hours) {
  if (!hours) return "";
  const label = Number.isInteger(hours) ? String(hours) : String(Number(hours.toFixed(1)));
  return `<span class="l2-ab-badge idle" title="立项时设定的项目规定工期">⏱ 规定工期 ${esc(label)}h</span>`;
}

function checkPrestartAllowedForAction({ requireTechConfirmed = true } = {}) {
  const ps = getPrestartReadiness();
  if (!ps.mock_mode && !ps.model_configured) {
    showToast("尚未配置可用的 AI 模型，请先在顶栏「模型中心」完成模型配置与连通性测通后再开始。", "error");
    return false;
  }
  if (requireTechConfirmed && !ps.engine_selected) {
    showToast("请先选定技术栈（HTML5 Web / Godot 4）后再开始。", "error");
    return false;
  }
  return true;
}

function renderL2ActionBar() {
  const bar = document.getElementById("l2-action-bar");
  if (!bar || !sessionData) return;
  try {
    const s = sessionData;
    const tp = s.tech_profile || {};
    const engId = String(tp.engine_plugin_id || "").trim();
    const engLabel =
      !engId ? "尚未选定"
      : engId === "html5-web" ? "HTML5 Web（浏览器秒开）"
      : engId === "godot4-2d" ? "Godot 4 (2D · 需 MCP)"
      : engId === "web-canvas-ts" ? "Web Canvas / TypeScript"
      : engId;
    const prestart = getPrestartReadiness();
    const modelBlocked = !prestart.mock_mode && !prestart.model_configured;
    const isL3Paused = Boolean(l3LiveSnapshot && l3LiveSnapshot.paused === true);
    const isPausedByControl = Boolean(
      s.project_state === "PAUSED" || runtimeStatusData?.paused_by_control || isL3Paused
    );
    const devHoursPill = formatTargetDevHoursBadge(getProjectTargetDevHours());
    const dispatchedEntries = Object.entries(executionOverview?.dispatched || {});
    const dispatchedKeys = dispatchedEntries.map(([k]) => k);
    const pendingDispatchEntries = dispatchedEntries.filter(
      ([, r]) => r && String(r.status || "").toUpperCase() === "DISPATCH_PENDING"
    );
    const pendingDispatchCount = pendingDispatchEntries.length;
    const confirmedDispatchedCount = Math.max(0, dispatchedKeys.length - pendingDispatchCount);
    const firstPendingErrorObj =
      pendingDispatchEntries
        .map(([, r]) => r?.last_dispatch_error)
        .find((e) => e && typeof e === "object") ||
      (executionOverview?.last_dispatch_error && typeof executionOverview.last_dispatch_error === "object"
        ? executionOverview.last_dispatch_error
        : null);
    const rawPendingErrMsg = String(firstPendingErrorObj?.message || firstPendingErrorObj?.code || "").trim();
    const pendingErrSummary =
      rawPendingErrMsg.length > 180 ? `${rawPendingErrMsg.slice(0, 177)}…` : rawPendingErrMsg;
    const completedGrpCount = dispatchedEntries.filter(([, r]) => r && ["MILESTONE_ACTIVE", "MERGED"].includes(String(r.status || ""))).length;
    const totalGrpPlanCount = Number(executionOverview?.expected_groups?.length || (topologyModel?.groups?.length) || (Array.isArray(s.task_groups) ? s.task_groups.length : 0) || dispatchedKeys.length || 0);
    const pendingReviewGrpCount = dispatchedEntries.filter(([, r]) => r && ["TECH_REJECTED", "TECH_ACCEPTED"].includes(String(r.status || ""))).length;
    const activeJobForProj = activeControlJob && activeControlJob.project_id === currentProjectId ? activeControlJob : null;
    const needG2 = hasPendingG2ScenarioApproval();
    const pend = pendingScenarioApproval && pendingScenarioApproval.project_id === currentProjectId ? pendingScenarioApproval : null;
    const manifestSha = pend?.manifest_sha256 || "";
    const scFiles = pend?.scenario_files ? Object.entries(pend.scenario_files) : [];
    const archMeta = s.architecture_meta || topologyMeta?.architecture?.meta || topologyModel?.architecture?.meta || null;
    const archFallback = archMeta && archMeta.source === "deterministic_fallback";

    let html = "";

    // 0) 模型未配置常驻阻断提示（live 模式下绝不允许盲开）
    if (modelBlocked) {
      html += `
        <div class="l2-ab-card is-warn" role="alert">
          <div class="l2-ab-main">
            <div class="l2-ab-title"><span class="l2-ab-badge warn">⚠ 未配置可用模型</span><span>尚未配置可用的 AI 模型，暂时无法启动制作</span>${devHoursPill}</div>
            <div class="l2-ab-sub">${esc(prestart.blocking_reasons.find((r) => String(r).includes("模型")) || "请先在顶栏「模型中心」完成模型配置与连通性测通后再开始。")}</div>
          </div>
          <div class="l2-ab-actions">
            <button type="button" class="quiet-btn" onclick="if(window.parent!==window){window.parent.postMessage({type:'studio:open-models'},window.location.origin);}else{showToast('请前往工作台顶栏「模型中心」配置可用模型。','warn');}">前往模型中心 →</button>
          </div>
        </div>`;
    }

    // 1) 唯一首要行动卡片（置顶全宽，不再藏进右侧「待你确认」tab）
    if (s.project_state === "AWAITING_TECH_CONFIRM") {
      const pluginsArr = Array.isArray(enginePluginsMeta) && enginePluginsMeta.length
        ? enginePluginsMeta
        : [
            { plugin_id: "html5-web", manifest: { name: "HTML5 Web（浏览器秒开，推荐小游戏）" } },
            { plugin_id: "godot4-2d", manifest: { name: "Godot 4（桌面工程，需 MCP）" } },
          ];
      const pluginOpts = pluginsArr.map((p) => {
        const pid = p.plugin_id;
        const pname = p.manifest?.name || pid;
        const active = Boolean(engId && pid === engId);
        const needPickCls = !engId ? " gold-outline" : "";
        return `<button type="button" class="l2-eng-chip ${active ? "active" : ""}${needPickCls}" onclick="pickL2ActionEngine('${esc(pid)}')">${active ? "✓ " : ""}${esc(pname)}</button>`;
      }).join("");
      const g1Disabled = !engId || modelBlocked;
      const g1Sub = !engId
        ? `<strong style="color:var(--gold-bright)">请先选定技术栈（HTML5 Web / Godot 4）后再开始。</strong>`
        : `当前已选：<strong>${esc(engLabel)}</strong>。点下方卡片可直接切换，确认后立即准备验收场景并启动制作。`;
      html += `
        <div class="l2-ab-card is-gold">
          <div class="l2-ab-main">
            <div class="l2-ab-title"><span class="l2-ab-badge gold">待你选技术栈</span><span>${!engId ? "请先选定技术栈（HTML5 Web / Godot 4）后再开始" : "先决定用什么引擎做这款游戏"}</span>${devHoursPill}</div>
            <div class="l2-ab-sub">${g1Sub}</div>
            <div class="l2-eng-row">${pluginOpts}</div>
          </div>
          <div class="l2-ab-actions">
            <button type="button" class="primary-btn" onclick="submitG1FromBar()" ${g1Disabled ? "disabled" : ""}>✦ 确认技术栈并准备开工</button>
          </div>
        </div>`;
    } else if (needG2) {
      const startBlocked = Boolean(activeJobForProj || modelBlocked || !prestart.engine_selected);
      const g2Blockers = normalizeDispatchBlockers(pend?.dispatch_blockers, pend?.scenario_authoring_errors);
      const hasManifest = Boolean(manifestSha);
      const g2PrepBlocked = g2Blockers.length > 0 && (!hasManifest || scFiles.length === 0);
      const previewOpen = Boolean(pendingScenarioPreviewState.open && pendingScenarioPreviewState.projectId === currentProjectId);
      const previewBtnHtml = `<button type="button" class="quiet-btn" onclick="togglePendingScenarioPreview()">${previewOpen ? "收起场景正文" : "👁 预览场景正文"}</button>`;
      const previewBodyHtml = renderPendingScenarioPreviewHtml();
      if (g2PrepBlocked) {
        const readyLabel = scFiles.length > 0 ? `已就绪 ${scFiles.length} 份` : "尚未生成完整清单";
        const firstBlocker = g2Blockers[0] || "";
        html += `
          <div class="l2-ab-card is-warn" role="alert">
            <div class="l2-ab-main">
              <div class="l2-ab-title"><span class="l2-ab-badge warn">验收场景准备受阻（${g2Blockers.length} 项待重试）</span><span>${esc(readyLabel)}，暂不可批准开工</span>${devHoursPill}</div>
              <div class="l2-ab-sub">工程栈：<strong>${esc(engLabel)}</strong>${firstBlocker ? ` · 首条阻断：${esc(firstBlocker)}` : ""}</div>
            </div>
            <div class="l2-ab-actions">
              <button type="button" class="primary-btn" onclick="prepareG2Scenarios()" ${startBlocked ? "disabled" : ""}>重新准备验收场景</button>
              ${previewBtnHtml}
              <button type="button" class="quiet-btn" onclick="document.querySelector('[data-side=gates]')?.click()">查看阻断详情</button>
            </div>
          </div>${previewBodyHtml}`;
      } else {
        const countText = scFiles.length > 0 ? String(scFiles.length) : "多";
        html += `
          <div class="l2-ab-card is-gold">
            <div class="l2-ab-main">
              <div class="l2-ab-title"><span class="l2-ab-badge gold">待你批准验收标准</span><span>已生成 ${countText} 份玩法验收标准，批准后立刻派发执行层写代码</span>${devHoursPill}</div>
              <div class="l2-ab-sub">工程栈：<strong>${esc(engLabel)}</strong> · 这些标准用于确保赢输规则不被修改（底层依赖等待项已自动折叠）。</div>
            </div>
            <div class="l2-ab-actions">
              ${hasManifest
                ? `<button type="button" class="primary-btn" onclick="submitG2ApproveScenarios('${esc(manifestSha)}')" ${startBlocked ? "disabled" : ""}>✦ 一键批准并立即开工</button>`
                : `<button type="button" class="primary-btn" onclick="prepareG2Scenarios()" ${startBlocked ? "disabled" : ""}>准备待审批场景清单</button>`}
              ${previewBtnHtml}
              <button type="button" class="quiet-btn" onclick="document.querySelector('[data-side=gates]')?.click()">查看考卷详情</button>
            </div>
          </div>${previewBodyHtml}`;
      }
    } else if (s.project_state === "AWAITING_RELEASE") {
      html += `
        <div class="l2-ab-card is-gold">
          <div class="l2-ab-main">
            <div class="l2-ab-title"><span class="l2-ab-badge gold">待发布封版</span><span>产物验收已就绪，请核对是否允许发布</span>${devHoursPill}</div>
            <div class="l2-ab-sub">工程栈：<strong>${esc(engLabel)}</strong></div>
          </div>
          <div class="l2-ab-actions">
            <button type="button" class="primary-btn" onclick="openG4GatePanel()">前往封版确认 →</button>
          </div>
        </div>`;
    } else if (isPausedByControl) {
      html += `
        <div class="l2-ab-card is-warn">
          <div class="l2-ab-main">
            <div class="l2-ab-title"><span class="l2-ab-badge warn">已暂停</span><span>${isL3Paused || runtimeStatusData?.paused_by_control ? "执行层已暂停，恢复后可继续派发与执行" : "当前制作已暂停，恢复后可继续派发与执行"}</span>${devHoursPill}</div>
            <div class="l2-ab-sub">工程栈：<strong>${esc(engLabel)}</strong></div>
          </div>
          <div class="l2-ab-actions">
            <button type="button" class="primary-btn" onclick="resumeL2FromBar()">▶ 恢复制作</button>
          </div>
        </div>`;
    } else if (s.project_state === "BLOCKED") {
      html += `
        <div class="l2-ab-card is-warn" role="alert">
          <div class="l2-ab-main">
            <div class="l2-ab-title"><span class="l2-ab-badge warn">⚠ 制作已阻断（BLOCKED）</span><span>存在返工收敛耗尽或受阻任务，需人工处置后恢复</span>${devHoursPill}</div>
            <div class="l2-ab-sub">工程栈：<strong>${esc(engLabel)}</strong> · 请在右侧「待你确认」或「契约与治理」处置受阻项，也可点击恢复授予新一轮返工预算。</div>
          </div>
          <div class="l2-ab-actions">
            <button type="button" class="primary-btn" onclick="document.querySelector('[data-side=gates]')?.click()">查看待确认处置</button>
            <button type="button" class="quiet-btn" onclick="resumeL2FromBar()">▶ 解阻并恢复制作</button>
          </div>
        </div>`;
    } else if (s.project_state === "QA_FAILED") {
      const qaFailMsg = typeof runtimeStatusData?.qa_final_failure === "string"
        ? runtimeStatusData.qa_final_failure
        : (runtimeStatusData?.qa_final_failure?.reason || runtimeStatusData?.qa_final_failure?.message || "");
      html += `
        <div class="l2-ab-card is-warn" role="alert">
          <div class="l2-ab-main">
            <div class="l2-ab-title"><span class="l2-ab-badge warn">⚠ 终检未通过（QA_FAILED）</span><span>QA-FINAL 存在阻塞项，修复后可重新终检</span>${devHoursPill}</div>
            <div class="l2-ab-sub">工程栈：<strong>${esc(engLabel)}</strong>${qaFailMsg ? ` · ${esc(String(qaFailMsg).slice(0, 180))}` : " · 请打开「契约与治理」查看失败证据并处置。"}</div>
          </div>
          <div class="l2-ab-actions">
            <button type="button" class="primary-btn" onclick="document.querySelector('[data-tab=governance]')?.click()">查看终检与治理 →</button>
            <button type="button" class="quiet-btn" onclick="resumeL2FromBar()">▶ 确认并恢复继续</button>
          </div>
        </div>`;
    } else if (activeJobForProj || dispatchedKeys.length > 0) {
      const l3Groups = l3LiveSnapshot?.groups && typeof l3LiveSnapshot.groups === "object" ? Object.values(l3LiveSnapshot.groups) : [];
      const l3Attn = countL3HumanAttention(l3LiveSnapshot);
      const l3Executing = [];
      const l3PendingHuman = l3Attn.pendingReviews;
      const l3WaitingDisposition = l3Attn.waitingDispositions;
      const l3PendingGroupReviews = l3Attn.pendingGroupReviews;
      let l3QueuedOrRunnable = 0;
      for (const gObj of l3Groups) {
        for (const it of Object.values(gObj?.items || {})) {
          if (!it) continue;
          if (it.state === "EXECUTING") l3Executing.push(it.title || it.task_id);
          else if (it.state === "QUEUED" || it.state === "RUNNABLE") l3QueuedOrRunnable += 1;
        }
      }
      const l3ActiveAutoruns = Array.isArray(l3LiveSnapshot?.active_autoruns) ? l3LiveSnapshot.active_autoruns : [];
      const l3RawExecuting = Array.isArray(l3LiveSnapshot?.executing) ? l3LiveSnapshot.executing : [];
      const l3IsBusy = Boolean(
        l3LiveSnapshot?.busy === true
        || l3ActiveAutoruns.length > 0
        || l3Executing.length > 0
        || l3RawExecuting.length > 0
      );
      const l3ActivityDetail = l3IsBusy ? _describeL3LiveActivity(l3LiveSnapshot, l3Executing) : "";
      const l3Merged = Number(l3LiveSnapshot?.integration?.counts?.merged || 0);
      const l3Rejected = Math.max(Number(l3LiveSnapshot?.integration?.counts?.rejected || 0), l3Attn.rejectedPackages);
      const realCompletedGrp = Math.max(completedGrpCount, l3Merged);
      const l2StateUpper = String(s.project_state || "").toUpperCase();
      const isNonTerminalL2 = !["RELEASED", "PAUSED"].includes(l2StateUpper);
      const brakeBtnsHtml = isPausedByControl
        ? `<button type="button" class="primary-btn" onclick="resumeL2FromBar()">▶ 恢复制作</button>`
        : isNonTerminalL2
        ? `${activeJobForProj ? `<button type="button" class="quiet-btn danger-outline" onclick="cancelRunningL2FromBar()">■ 停止当前</button>` : ""}<button type="button" class="quiet-btn warn-outline" onclick="pauseL2FromBar()">⏸ 暂停制作</button>`
        : "";
      if (pendingDispatchCount > 0) {
        const subParts = [];
        if (pendingErrSummary) {
          subParts.push(`原因：${pendingErrSummary}`);
        } else {
          subParts.push("待发事件尚未收到执行层确认，点击右侧按钮原样重发。");
        }
        if (confirmedDispatchedCount > 0) {
          subParts.push(`其余 ${confirmedDispatchedCount} 组已派发`);
        }
        const retryDisabled = Boolean(activeJobForProj || retryDispatchBusy);
        const switchExecBtn =
          IN_STUDIO && confirmedDispatchedCount > 0
            ? `<button type="button" class="quiet-btn" onclick="if(window.parent!==window){window.parent.postMessage({type:'studio:switch-layer',layer:'execution',project_id:'${esc(s.project_id)}'},window.location.origin);}">查看执行层 →</button>`
            : "";
        html += `
          <div class="l2-ab-card is-warn" role="alert">
            <div class="l2-ab-main">
              <div class="l2-ab-title"><span class="l2-ab-badge warn">派单受阻</span><span>⚠ 有 ${esc(pendingDispatchCount)} 组待派发/派单受阻</span>${devHoursPill}</div>
              <div class="l2-ab-sub">${esc(subParts.join(" · "))}</div>
            </div>
            <div class="l2-ab-actions">
              <button type="button" class="primary-btn" onclick="retryPendingDispatch()" ${retryDisabled ? "disabled" : ""}>${retryDispatchBusy ? "正在重发…" : "↻ 重发待发组"}</button>
              ${brakeBtnsHtml}
              ${switchExecBtn}
            </div>
          </div>`;
      } else if (IN_STUDIO) {
        const l3StateRaw = String(l3LiveSnapshot?.project_state || s.project_state || "").toUpperCase();
        const notFinished = l3StateRaw !== "RELEASED" && (totalGrpPlanCount === 0 || realCompletedGrp < totalGrpPlanCount || l3QueuedOrRunnable > 0 || l3IsBusy || l3WaitingDisposition > 0 || l3PendingHuman > 0);
        if (dispatchedKeys.length > 0 && notFinished) {
          const totalLabel = totalGrpPlanCount > 0 ? String(totalGrpPlanCount) : String(dispatchedKeys.length);
          const hasHumanAlert = l3WaitingDisposition > 0 || l3PendingHuman > 0 || l3PendingGroupReviews > 0;
          const handoffCardCls = hasHumanAlert ? "is-warn" : (l3IsBusy ? "is-live" : "is-gold");
          const handoffBadge = l3WaitingDisposition > 0
            ? `<span class="l2-ab-badge warn">⚠ 待人工裁决 ${esc(l3WaitingDisposition)} 项</span>`
            : l3PendingHuman > 0
              ? `<span class="l2-ab-badge warn">◈ 待你审核 ${esc(l3PendingHuman)} 项</span>`
              : l3PendingGroupReviews > 0
                ? `<span class="l2-ab-badge warn">⚠ ${esc(l3PendingGroupReviews)} 组待人工处理</span>`
              : l3IsBusy
                ? `<span class="l2-ab-badge live"><span class="l2-pulse-dot"></span>执行中</span>`
                : `<span class="l2-ab-badge gold">已派发</span>`;
          const handoffBtnText = l3WaitingDisposition > 0
            ? "前往「03 执行产出」进行人工裁决 →"
            : l3PendingHuman > 0
              ? "前往「03 执行产出」审核 →"
              : "前往「03 执行产出」推进与试玩 →";
          html += `
            <div class="l2-ab-card ${handoffCardCls}">
              <div class="l2-ab-main">
                <div class="l2-ab-title">${handoffBadge}<span>已向执行层派发 ${esc(dispatchedKeys.length)} 组（当前已完成 ${esc(realCompletedGrp)} / ${esc(totalLabel)} 组）</span>${devHoursPill}</div>
                ${l3ActivityDetail && !hasHumanAlert ? `<div class="l2-ab-sub">${esc(l3ActivityDetail)}</div>` : ""}
              </div>
              <div class="l2-ab-actions">
                ${brakeBtnsHtml}
                <button type="button" class="primary-btn" onclick="if(window.parent!==window){window.parent.postMessage({type:'studio:switch-layer',layer:'execution',project_id:'${esc(s.project_id)}'},window.location.origin);}">${handoffBtnText}</button>
              </div>
            </div>`;
        } else if (activeJobForProj && isNonTerminalL2) {
          html += `
            <div class="l2-ab-card is-live">
              <div class="l2-ab-main">
                <div class="l2-ab-title"><span class="l2-ab-badge live"><span class="l2-pulse-dot"></span>执行中</span><span>编排后台正在处理：${esc(activeJobForProj.action || "任务")}</span>${devHoursPill}</div>
              </div>
              <div class="l2-ab-actions">
                ${brakeBtnsHtml}
              </div>
            </div>`;
        }
      } else {
        // 以 L3 实时快照为唯一事实源：绝不把 L2 已派发但实际空闲的 47 个任务假标成绿灯“正在工作”！
        const progressText = totalGrpPlanCount > 0 ? `已完成 ${realCompletedGrp} / ${totalGrpPlanCount} 组` : `已派发 ${dispatchedKeys.length} 组`;
        const isTrulyWorking = Boolean(activeJobForProj || l3IsBusy);
        const whoWorking = activeJobForProj
          ? `编排后台正在处理：${activeJobForProj.action}`
          : l3IsBusy
            ? `执行层正在做：${l3ActivityDetail || (l3Executing.length > 0 ? `${l3Executing.slice(0, 2).join("、")}${l3Executing.length > 2 ? ` 等 ${l3Executing.length} 项` : ""}` : "正在推进后台任务…")}`
            : "当前空闲（执行层没有正在跑的任务）";
        const alertParts = [];
        if (l3WaitingDisposition > 0) alertParts.push(`⚠ 待人工裁决 ${l3WaitingDisposition} 项`);
        if (l3PendingHuman > 0) alertParts.push(`◈ 待你审核 ${l3PendingHuman} 项`);
        if (l3PendingGroupReviews > 0) alertParts.push(`⚠ ${l3PendingGroupReviews} 组待人工处理`);
        if (l3Rejected > 0) alertParts.push(`↻ ${l3Rejected} 组待返工`);
        else if (pendingReviewGrpCount > 0) alertParts.push(`⚠ ${pendingReviewGrpCount} 组待核验`);
        const alertBit = alertParts.length ? ` · ${alertParts.join(" · ")}` : "";
        const cardCls = (l3WaitingDisposition > 0 || l3PendingHuman > 0 || l3PendingGroupReviews > 0 || l3Rejected > 0 || pendingReviewGrpCount > 0) ? "is-warn" : isTrulyWorking ? "is-live" : "is-idle";
        const badgeCls = (l3WaitingDisposition > 0 || l3PendingHuman > 0 || l3PendingGroupReviews > 0 || l3Rejected > 0 || pendingReviewGrpCount > 0) ? "warn" : isTrulyWorking ? "live" : "idle";
        html += `
          <div class="l2-ab-card ${cardCls}">
            <div class="l2-ab-main">
              <div class="l2-ab-title"><span class="l2-ab-badge ${badgeCls}">${isTrulyWorking ? `<span class="l2-pulse-dot"></span>` : ""}${esc(progressText)}</span><span>${esc(whoWorking)}${esc(alertBit)}</span>${devHoursPill}</div>
              <div class="l2-ab-sub">工程栈：<strong>${esc(engLabel)}</strong> · 拖动下方流程图可左右查看全部阶段；滚轮上下看同层节点，点「适应」看全图。</div>
            </div>
            <div class="l2-ab-actions">
              ${brakeBtnsHtml}
              <button type="button" class="quiet-btn" onclick="${
                API_BASE === "/orchestrator"
                  ? `window.open('/execution/?project=${encodeURIComponent(s.project_id)}', '_blank', 'noopener')`
                  : `document.querySelector('[data-tab=execution]')?.click()`
              }">去执行层看试玩窗与待审 →</button>
            </div>
          </div>`;
      }
    } else if (s.project_state === "RUNNING" && executionOverview !== null) {
      const startBlocked = Boolean(activeJobForProj || modelBlocked || !prestart.engine_selected);
      html += `
        <div class="l2-ab-card is-idle">
          <div class="l2-ab-main">
            <div class="l2-ab-title"><span class="l2-ab-badge idle">空闲待开工</span><span>当前尚未向执行层派发任何任务</span>${devHoursPill}</div>
            <div class="l2-ab-sub">工程栈：<strong>${esc(engLabel)}</strong> · 点击右侧按钮才会真正开始准备场景与派发制作。</div>
          </div>
          <div class="l2-ab-actions">
            <button type="button" class="primary-btn" onclick="prepareG2Scenarios()" ${startBlocked ? "disabled" : ""}>✦ 立即准备并启动制作</button>
          </div>
        </div>`;
    }

    // 2) 架构建图降级常驻告警条（绝不静默吞掉 401/502；已派发锁定项目改为温和提示）
    if (archFallback) {
      const canReplan = topologyMeta?.planning?.can_replan !== false && dispatchedKeys.length === 0;
      const rawReason = String(archMeta.fallback_reason || "");
      const friendlyReason = rawReason.includes("401")
        ? "当前模型密钥无效或已过期，已临时切回规则建图。"
        : rawReason.includes("429")
          ? "当前模型请求太频繁被限流，已临时切回规则建图。"
          : rawReason.toLowerCase().includes("timeout")
            ? "模型响应超时，已临时切回规则建图。"
            : "模型调用未成功，已临时切回规则拆分。";
      if (canReplan) {
        html += `
          <div class="l2-ab-card is-warn">
            <div class="l2-ab-main">
              <div class="l2-ab-title"><span class="l2-ab-badge warn">⚠ 架构图已降级</span><span>本次使用了规则建图方案，未走 AI 架构师</span></div>
              <div class="l2-ab-sub">${esc(friendlyReason)}${rawReason ? ` <details style="display:inline-block;margin-left:6px"><summary style="cursor:pointer;color:var(--text-muted)">查看工程细节</summary><span style="font-family:var(--font-mono);font-size:11px">${esc(rawReason)}</span></details>` : ""}</div>
            </div>
            <div class="l2-ab-actions">
              <button type="button" class="quiet-btn" onclick="replanL2Architecture()">换健康模型重新建图</button>
              <button type="button" class="quiet-btn" onclick="if(window.parent!==window){window.parent.postMessage({type:'studio:open-models'},window.location.origin);}else{showToast('请前往工作台顶栏「模型中心」切换健康模型。','warn');}">去模型中心换模型</button>
            </div>
          </div>`;
      } else {
        html += `
          <div class="l2-ab-card is-idle">
            <div class="l2-ab-main">
              <div class="l2-ab-title"><span class="l2-ab-badge idle">规则建图</span><span>当前使用规则拆分的模块图（已锁定并派发至执行层，不影响正常制作）</span></div>
            </div>
          </div>`;
      }
    }

    html += `<div class="l2-ab-secondary" style="display:flex;justify-content:flex-end;gap:8px;padding:4px 2px 0;">
      <button type="button" class="quiet-btn btn-xs" onclick="openCrModal()">+ 提出修改 / 回流 L1</button>
    </div>`;
    bar.innerHTML = html;
    bar.classList.toggle("hidden", !html);
  } catch (err) {
    console.error("renderL2ActionBar failed:", err);
    bar.classList.add("hidden");
  }
}

window.pickL2ActionEngine = (pluginId) => {
  const sel = document.getElementById("g1-engine-plugin");
  if (sel) sel.value = pluginId;
  if (sessionData && sessionData.tech_profile) {
    sessionData.tech_profile.engine_plugin_id = pluginId;
  }
  renderL2ActionBar();
};

window.submitG1FromBar = async () => {
  const engId = String(sessionData?.tech_profile?.engine_plugin_id || document.getElementById("g1-engine-plugin")?.value || "").trim();
  if (!engId) {
    showToast("请先选定技术栈（HTML5 Web / Godot 4）后再开始。", "error");
    return;
  }
  if (!checkPrestartAllowedForAction({ requireTechConfirmed: false })) return;
  try {
    await apiPost(`/api/projects/${encodeURIComponent(currentProjectId)}/gates/G1/decision`, {
      decision: "APPROVE",
      actor: "human_director",
      engine_plugin_id: engId,
    });
    showToast(`已确认技术栈 ${engId}，正在准备验收场景…`);
    await refreshSession();
    if (typeof prepareG2Scenarios === "function") await prepareG2Scenarios();
  } catch (err) {
    showToast(err.message, "error");
  }
};

let retryDispatchBusy = false;

window.retryPendingDispatch = async () => {
  if (retryDispatchBusy || !currentProjectId) return;
  if (!checkPrestartAllowedForAction({ requireTechConfirmed: true })) return;
  retryDispatchBusy = true;
  try {
    renderL2ActionBar();
    const res = await runExecutionDispatch({});
    const dispatched = Array.isArray(res?.dispatched_groups) ? res.dispatched_groups : [];
    const dispatchErrors = Array.isArray(res?.dispatch_errors) ? res.dispatch_errors : [];
    if (dispatchErrors.length > 0) {
      const firstErr = dispatchErrors[0] || {};
      const msg = String(firstErr.message || firstErr.code || "未知错误").trim();
      const shortMsg = msg.length > 140 ? `${msg.slice(0, 137)}…` : msg;
      showToast(`重发待发组仍有受阻（${dispatchErrors.length} 项）：${shortMsg}`, "error");
    } else if (dispatched.length > 0) {
      showToast(`已成功重发 ${dispatched.length} 个待发组：${dispatched.join("、")}`);
    } else if (res?.paused && res?.reason) {
      showToast(`当前已暂停，暂未重发：${res.reason}`, "warn");
    } else {
      showToast("已执行重发请求，请查看最新派发状态。");
    }
    await refreshSession();
  } catch (err) {
    showToast(`重发待发组失败：${err?.message || "未知错误"}`, "error");
  } finally {
    retryDispatchBusy = false;
    try { renderL2ActionBar(); } catch {}
  }
};

window.resumeL2FromBar = async () => {
  try {
    await apiPost(`/api/projects/${encodeURIComponent(currentProjectId)}/control/resume`, {});
    showToast("已恢复制作");
    await refreshSession();
  } catch (err) {
    showToast(err.message, "error");
  }
};

window.pauseL2FromBar = async () => {
  if (!currentProjectId) return;
  try {
    await apiPost(`/api/projects/${encodeURIComponent(currentProjectId)}/control/pause`, {});
    showToast("已暂停制作");
    await refreshSession();
  } catch (err) {
    showToast(err.message, "error");
  }
};

window.cancelRunningL2FromBar = async () => {
  if (!currentProjectId) return;
  try {
    await apiPost(`/api/projects/${encodeURIComponent(currentProjectId)}/control/cancel_running`, {});
    showToast("已停止当前任务");
    await refreshSession();
  } catch (err) {
    showToast(err.message, "error");
  }
};

function renderPendingScenarioPreviewHtml() {
  if (!pendingScenarioPreviewState.open || pendingScenarioPreviewState.projectId !== currentProjectId) {
    return "";
  }
  if (pendingScenarioPreviewState.loading) {
    return `<div class="gov-note" style="margin-top:8px;">正在加载待冻结场景正文…</div>`;
  }
  if (pendingScenarioPreviewState.error) {
    return `<div class="gov-alert" style="margin-top:8px;">加载场景正文失败：${esc(pendingScenarioPreviewState.error)}</div>`;
  }
  const files = Array.isArray(pendingScenarioPreviewState.files) ? pendingScenarioPreviewState.files : [];
  if (!files.length) {
    return `<div class="gov-note" style="margin-top:8px;">当前工作区暂无可预览的场景文件（<code>game/tests/scenarios/</code>）。</div>`;
  }
  return `<div class="scenario-preview-list" style="margin-top:8px;display:flex;flex-direction:column;gap:6px;">
    ${files.map((f) => `<details class="gov-details" style="margin:0;">
      <summary style="cursor:pointer;"><code>${esc(f.path || "")}</code>${f.sha256 ? ` · <code>${esc(String(f.sha256).slice(0, 10))}</code>` : ""}${f.truncated ? ` <span class="gov-chip">已截断</span>` : ""}</summary>
      <pre class="code-box" style="margin-top:6px;max-height:360px;overflow:auto;white-space:pre-wrap;word-break:break-word;">${esc(f.content || "")}</pre>
    </details>`).join("")}
  </div>`;
}

window.togglePendingScenarioPreview = async () => {
  if (!currentProjectId) return;
  const sameProj = pendingScenarioPreviewState.projectId === currentProjectId;
  if (sameProj && pendingScenarioPreviewState.open) {
    pendingScenarioPreviewState.open = false;
    try { renderL2ActionBar(); } catch {}
    try { renderSideGates(); } catch {}
    return;
  }
  pendingScenarioPreviewState = {
    projectId: currentProjectId,
    open: true,
    loading: true,
    files: [],
    error: "",
  };
  try { renderL2ActionBar(); } catch {}
  try { renderSideGates(); } catch {}
  const reqPid = currentProjectId;
  try {
    const data = await apiGet(`/api/projects/${encodeURIComponent(reqPid)}/scenarios/pending`);
    if (pendingScenarioPreviewState.projectId !== reqPid) return;
    pendingScenarioPreviewState.files = Array.isArray(data?.files) ? data.files : [];
    pendingScenarioPreviewState.loading = false;
  } catch (err) {
    if (pendingScenarioPreviewState.projectId !== reqPid) return;
    pendingScenarioPreviewState.error = err?.message || "请求失败";
    pendingScenarioPreviewState.loading = false;
  }
  try { renderL2ActionBar(); } catch {}
  try { renderSideGates(); } catch {}
};

window.openG4GatePanel = () => {
  document.querySelector('[data-side="gates"]')?.click();
};

window.openCrModal = (prefill = null) => {
  const body = document.getElementById("modal-body");
  const titleEl = document.getElementById("modal-title");
  const backdrop = document.getElementById("modal-backdrop");
  if (!body || !titleEl || !backdrop) return;
  const pf = prefill && typeof prefill === "object" ? prefill : {};
  titleEl.textContent = "提出修改需求（支持 change_request/v2）";
  const taskIds = Object.keys(sessionData?.tasks || {}).filter((tid) => /^(SYS|NAR|ART|AUD)-/.test(tid));
  const prefillReqs = Array.isArray(pf.impacted_req_ids)
    ? pf.impacted_req_ids.filter(Boolean).join(", ")
    : String(pf.impacted_req_ids || "").trim();
  const defaultReqs = prefillReqs || (selectedTaskId && taskIds.includes(selectedTaskId) ? selectedTaskId : taskIds.slice(0, 2).join(", "));
  const initSource = String(pf.trigger_source || "playtest_feedback");
  const initUseV2 = Boolean(pf.use_v2 || initSource === "verification_escalation" || initSource === "l1_contradiction_ccr");
  const initProb = String(pf.problem_statement || "");
  const initDelta = String(pf.requested_delta || "");
  body.innerHTML = `
    <div class="form-row"><label>反馈来源</label>
      <select id="cr-source">
        <option value="playtest_feedback" ${initSource === "playtest_feedback" ? "selected" : ""}>试玩体验反馈</option>
        <option value="visual_first_frame" ${initSource === "visual_first_frame" ? "selected" : ""}>画面视觉调整</option>
        <option value="scope_cut" ${initSource === "scope_cut" ? "selected" : ""}>精简内容范围</option>
        <option value="new_chapter" ${initSource === "new_chapter" ? "selected" : ""}>新增内容扩展</option>
        <option value="verification_escalation" ${initSource === "verification_escalation" ? "selected" : ""}>验收升级（含能力边界与失败证据）</option>
        <option value="l1_contradiction_ccr" ${initSource === "l1_contradiction_ccr" ? "selected" : ""}>L1 需求矛盾（来自 CCR 升级）</option>
      </select>
    </div>
    <div class="form-row">
      <label style="display:flex;align-items:center;gap:6px;cursor:pointer;">
        <input type="checkbox" id="cr-use-v2" ${initUseV2 ? "checked" : ""} />
        导出为 change_request/v2（自动附带已证实能力清单与接缝失败证据）
      </label>
    </div>
    ${
      IN_STUDIO
        ? `<div class="form-row"><label>修改范围</label>
            <select id="cr-tier">
              <option value="TIER_A_LOCAL_TUNING">局部微调（自动修改并出新版）</option>
              <option value="TIER_B_CHAPTER_EXTEND">新增章节/内容扩展</option>
              <option value="TIER_C_CORE_PIVOT">大改核心方向</option>
            </select>
          </div>`
        : ""
    }
    <div class="form-row"><label>涉及的任务编号（逗号分隔）</label><input id="cr-reqs" value="${esc(defaultReqs)}" placeholder="如 SYS-001, NAR-001" /></div>
    <div class="form-row"><label>发现了什么问题</label><textarea id="cr-prob" rows="2" placeholder="描述具体问题、失败现象或体验卡点">${esc(initProb)}</textarea></div>
    <div class="form-row"><label>希望如何修改</label><textarea id="cr-delta" rows="2" placeholder="描述期望的最小修改方向或备选方案">${esc(initDelta)}</textarea></div>
    <div class="btn-row">
      <button id="cr-submit" class="${IN_STUDIO ? "quiet-btn" : "primary-btn"}">保存修改记录</button>
      ${IN_STUDIO ? `<button id="cr-push-delib" class="primary-btn">✦ 提交修改并回策划定稿 →</button>` : `<span style="font-size:12px;color:var(--text-muted);align-self:center;">请通过 Studio 统一工作台访问以跨层回退定稿</span>`}
    </div>`;
  backdrop.classList.remove("hidden");
  const srcEl = document.getElementById("cr-source");
  const v2El = document.getElementById("cr-use-v2");
  if (srcEl && v2El) {
    srcEl.addEventListener("change", () => {
      if (srcEl.value === "verification_escalation" || srcEl.value === "l1_contradiction_ccr") {
        v2El.checked = true;
      }
    });
  }
  const crSubmitBtn = document.getElementById("cr-submit");
  if (crSubmitBtn) {
    crSubmitBtn.addEventListener("click", async () => {
      try {
        const reqs = (document.getElementById("cr-reqs")?.value || "").split(/[，,\s]+/).map((s) => s.trim()).filter(Boolean);
        const prob = (document.getElementById("cr-prob")?.value || "").trim();
        const delta = (document.getElementById("cr-delta")?.value || "").trim();
        if (!prob || !delta) {
          showToast("请填写问题描述与希望如何修改。", "error");
          return;
        }
        const useV2 = Boolean(v2El?.checked);
        const endpoint = useV2
          ? `/api/projects/${encodeURIComponent(currentProjectId)}/change-requests/v2`
          : `/api/projects/${encodeURIComponent(currentProjectId)}/change-requests`;
        const res = await apiPost(endpoint, {
          ...(useV2 ? { schema_version: "change_request/v2" } : {}),
          trigger_source: srcEl?.value || "playtest_feedback",
          impacted_req_ids: reqs,
          problem_statement: prob,
          requested_delta: delta,
        });
        backdrop.classList.add("hidden");
        showToast(`已保存修改记录：${res.change_request.request_id}`);
        await refreshSession();
      } catch (err) {
        showToast(err.message, "error");
      }
    });
  }
  const pushDelibBtn = document.getElementById("cr-push-delib");
  if (pushDelibBtn) {
    pushDelibBtn.addEventListener("click", async () => {
      if (!IN_STUDIO) {
        showToast("请通过 Studio 统一工作台访问以跨层回退定稿", "error");
        return;
      }
      const reqs = (document.getElementById("cr-reqs")?.value || "").split(/[，,\s]+/).map((s) => s.trim()).filter(Boolean);
      const prob = (document.getElementById("cr-prob")?.value || "").trim();
      const delta = (document.getElementById("cr-delta")?.value || "").trim();
      const tier = document.getElementById("cr-tier")?.value || "TIER_A_LOCAL_TUNING";
      const useV2 = Boolean(v2El?.checked);
      const sourceVal = srcEl?.value || "playtest_feedback";
      if (!prob || !delta) {
        showToast("请填写问题描述与希望如何修改。", "error");
        return;
      }
      pushDelibBtn.disabled = true;
      pushDelibBtn.textContent = "正在提交至策划构思…";
      try {
        const res = await studioPost("/api/studio/cr-to-deliberation", {
          project_id: currentProjectId,
          ...(useV2 ? { schema_version: "change_request/v2" } : {}),
          trigger_source: sourceVal,
          impacted_req_ids: reqs,
          problem_statement: prob,
          requested_delta: delta,
          delta_tier: tier,
          auto_submit: tier === "TIER_A_LOCAL_TUNING",
        });
        backdrop.classList.add("hidden");
        await refreshSession();
        notifyStudio("studio:cr-to-deliberation", {
          project_id: currentProjectId,
          change_request: res.change_request,
          submitted: res.submitted,
          has_deliberation_snapshot: res.has_deliberation_snapshot,
          prefill_rfc: res.prefill_rfc,
        });
        showToast(
          res.submitted
            ? "已提交修改并生成新版本，即将前往策划构思确认"
            : `已创建修改申请 ${res.change_request.request_id}，即将前往策划构思`
        );
      } catch (err) {
        if (pushDelibBtn.isConnected) {
          pushDelibBtn.disabled = false;
          pushDelibBtn.textContent = "✦ 提交修改并回策划定稿 →";
        }
        showToast(err.message, "error");
      }
    });
  }
};

window.replanL2Architecture = async () => {
  try {
    showToast("正在重新调用架构师建图…");
    const resp = await apiPost(`/api/projects/${encodeURIComponent(currentProjectId)}/architecture/plan`, { force: true });
    if (resp?.replan_blocked) {
      showToast(resp.replan_blocked_reason || "项目已派发执行，无法中途改写任务图", "warn");
      await refreshSession();
      return;
    }
    if (resp?.status === "planning" || resp?.planning) {
      showToast("AI 架构师正在后台重新绘制 DAG，请稍候…");
      archPlanEnsurePoll(currentProjectId);
      return;
    }
    if (resp?.status === "failed" || resp?.error) {
      showToast("重新建图失败：" + (resp.error || "未知错误"), "error");
      await refreshSession();
      return;
    }
    if (resp?.source === "deterministic_fallback") {
      showToast("AI 架构师调用未成功，仍保持规则建图：" + (resp.fallback_reason || "请先在模型中心切换健康的 API 模型"), "error");
      await refreshSession();
      return;
    }
    showToast("AI 架构师重新建图成功！", "ok");
    await refreshSession();
  } catch (err) {
    showToast(err.message, "error");
  }
};

function renderKpis() {
  const cpm = sessionData.cpm || {};
  const b = sessionData.budget || {};
  const tasks = Object.values(sessionData.tasks || {});
  const waitingTasks = tasks.filter((t) => t.state === "WAITING_DECISION");
  const pendingProjectGates =
    sessionData.project_state === "AWAITING_TECH_CONFIRM" || sessionData.project_state === "AWAITING_RELEASE" ? 1 : 0;
  const needScenarioApproval = hasPendingG2ScenarioApproval();
  const govPending = countGovernancePending();
  const legacyOwner = getIntegrationOwner() !== "execution";
  const legacyPending = legacyOwner
    ? (executionOverview?.pending_deliveries || []).length
      + Object.values(executionOverview?.dispatched || {}).filter((r) => r && r.status === "TECH_ACCEPTED").length
    : 0;
  const l3Attn = countL3HumanAttention(l3LiveSnapshot);
  const totalGates =
    waitingTasks.length
    + pendingProjectGates
    + (needScenarioApproval ? 1 : 0)
    + govPending.pendingL3Ccrs
    + govPending.pendingDesc
    + legacyPending
    + l3Attn.total;

  document.getElementById("kpi-cp-pct").textContent = `${cpm.progress_cp ?? 0}%`;
  document.getElementById("kpi-cp-bar").style.width = `${Math.min(100, cpm.progress_cp ?? 0)}%`;
  document.getElementById("kpi-cp-detail").textContent = `预计耗时：${cpm.cp_length_hours ?? 0}h`;

  document.getElementById("kpi-all-pct").textContent = `${cpm.progress_all ?? 0}%`;
  document.getElementById("kpi-all-bar").style.width = `${Math.min(100, cpm.progress_all ?? 0)}%`;
  const doneCount = tasks.filter((t) => t.state === "SUCCEEDED").length;
  document.getElementById("kpi-all-detail").textContent = `已完成 ${doneCount} / ${tasks.length} 项任务`;

  const costUsed = Number(b.cost_used || 0);
  const costReserved = Number(b.cost_reserved || 0);
  const callsUsed = Number(b.calls_used || 0);
  const callsReserved = Number(b.calls_reserved || 0);
  const costPct = b.cost_cap > 0 ? Math.min(100, ((costUsed + costReserved) / b.cost_cap) * 100) : 0;
  const costEl = document.getElementById("kpi-budget-cost");
  if (costEl) costEl.textContent = costReserved > 0 ? `$${costUsed.toFixed(2)}（在途预留 $${costReserved.toFixed(2)}）` : `$${costUsed.toFixed(2)}`;
  const costBarEl = document.getElementById("kpi-budget-bar");
  if (costBarEl) costBarEl.style.width = `${costPct}%`;
  const callsEl = document.getElementById("kpi-budget-calls");
  if (callsEl) callsEl.textContent = callsReserved > 0 ? `已调用 ${callsUsed} 次（在途预留 ${callsReserved} 次）` : `已调用 ${callsUsed} 次`;

  document.getElementById("kpi-gate-count").textContent = `${totalGates} 项`;
  document.querySelector(".kpi-gates")?.classList.toggle("gold-card", totalGates > 0);
  document.getElementById("side-gate-badge").textContent = String(totalGates);
  document.getElementById("btn-quick-g1").classList.toggle("hidden", sessionData.project_state !== "AWAITING_TECH_CONFIRM");
  document.getElementById("btn-quick-g2-scenarios")?.classList.toggle("hidden", !needScenarioApproval);
  document.getElementById("btn-quick-g4").classList.toggle("hidden", sessionData.project_state !== "AWAITING_RELEASE");
  const govBadge = document.getElementById("tab-gov-badge");
  if (govBadge) {
    govBadge.textContent = String(govPending.total);
    govBadge.classList.toggle("hidden", govPending.total === 0);
  }
}

/* ---------------- 模块组 / 检查点 / 合流拓扑（只读派生） ---------------- */

function safeArr(v) {
  return Array.isArray(v) ? v : [];
}

function roleLabel(role) {
  return ROLE_LABEL_ZH[role] || role || "";
}

function roleSuit(role) {
  return ROLE_SUIT_MAP[role] || "◆";
}

function groupStatusLabel(status) {
  return GROUP_STATUS_ZH[status] || status || "未派发";
}

function normalizeScenePath(raw) {
  const m = String(raw || "").match(/SCN-?(\d+)/i);
  return m ? `SCN-${String(Number(m[1])).padStart(3, "0")}` : "";
}

/* ---------------- 三层有效模式 + QA-FINAL 验收摘要（supervisor P1-9） ---------------- */

function modeFlagText(flag) {
  if (flag === true) return "仿真";
  if (flag === false) return "实时";
  return "未知";
}

function buildModeSummary(raw) {
  const src = raw && typeof raw === "object" ? raw : {};
  const mode = {
    deliberation: typeof src.deliberation_mock === "boolean" ? src.deliberation_mock : null,
    orchestrator: typeof src.orchestrator_mock === "boolean" ? src.orchestrator_mock : null,
    execution: typeof src.execution_mock === "boolean" ? src.execution_mock : null,
    overall: typeof src.mode === "string" ? src.mode : null,
    executionConnected:
      src.execution && typeof src.execution.connected === "boolean" ? src.execution.connected : null,
    qaVerification: typeof src.qaVerification === "string" ? src.qaVerification : null,
    source: typeof src.source === "string" ? src.source : "",
  };
  const known = [mode.deliberation, mode.orchestrator, mode.execution].filter((x) => typeof x === "boolean");
  // 以逐层标记为准重算整体模式：任一层仿真即「混合」，任一层未知就不宣称「真实」。
  // （不直接信任上游 mode 字段，避免旧版 Studio 把 L2 仿真报成 live。）
  if (known.length) {
    if (known.every(Boolean)) mode.overall = "mock";
    else if (known.some(Boolean)) mode.overall = "mixed";
    else if (known.length < 3) mode.overall = "mixed";
    else mode.overall = "live";
  } else if (!mode.overall) {
    mode.overall = "unknown";
  }
  return mode;
}

function modeSummaryLabel(mode) {
  const m = mode && typeof mode === "object" ? mode : {};
  const parts = [];
  if (typeof m.deliberation === "boolean") parts.push(`L1 ${modeFlagText(m.deliberation)}`);
  parts.push(`L2 ${modeFlagText(typeof m.orchestrator === "boolean" ? m.orchestrator : null)}`);
  parts.push(`L3 ${modeFlagText(typeof m.execution === "boolean" ? m.execution : null)}`);
  return parts.join(" · ");
}

function modeSummaryTip(mode) {
  const m = mode && typeof mode === "object" ? mode : {};
  const overallText =
    m.overall === "mock" ? "全仿真" : m.overall === "mixed" ? "混合（部分层仿真）" : m.overall === "live" ? "真实" : "未知";
  const lines = [
    `L1 策划构思：${modeFlagText(m.deliberation)}`,
    `L2 制作排程 / 独立验收：${modeFlagText(typeof m.orchestrator === "boolean" ? m.orchestrator : null)}`,
    `L3 执行产出：${modeFlagText(typeof m.execution === "boolean" ? m.execution : null)}${
      m.executionConnected === false ? "（未连接）" : ""
    }`,
    `整体有效模式：${overallText}`,
  ];
  if (m.qaVerification) {
    lines.push(
      `最近 QA-FINAL 验收：${m.qaVerification === "real" ? "真实" : m.qaVerification === "mock" ? "仿真" : "未知/缺失"}`
    );
  }
  lines.push("模式取自各层运行配置，不再只按 L2 QA mock 标记显示「实时」。");
  return lines.join("\n");
}

function firstNumber(...values) {
  for (const value of values) {
    const n = Number(value);
    if (Number.isFinite(n)) return n;
  }
  return null;
}

function countOf(list) {
  return Array.isArray(list) ? list.length : null;
}

function summarizeQaReport(evidence) {
  const rep = evidence && typeof evidence === "object" ? evidence.qa_final_report : null;
  if (!rep || typeof rep !== "object") return null;
  const l2 = rep.l2_report && typeof rep.l2_report === "object" ? rep.l2_report : {};
  const bs = rep.build_smoke && typeof rep.build_smoke === "object" ? rep.build_smoke : {};
  const reviewedFiles = firstNumber(
    rep.l2_reviewed_files_count,
    l2.reviewed_files_count,
    countOf(l2.reviewed_files),
    countOf(rep.reviewed_files)
  );
  const changedFiles = firstNumber(
    rep.l2_changed_files_count,
    l2.changed_files_count,
    countOf(l2.changed_files),
    countOf(rep.changed_files)
  );
  const declaredBlocking = Array.isArray(rep.blocking_reasons)
    ? rep.blocking_reasons
    : Array.isArray(l2.blocking_reasons)
    ? l2.blocking_reasons
    : [];
  const modeRaw = String(rep.verification_mode || l2.verification_mode || "").toLowerCase();
  const verificationMode = modeRaw || "unknown";
  const buildSmokeResult = bs.result ? String(bs.result) : "UNKNOWN";
  const buildSmokeReason = bs.evidence && bs.evidence.reason ? String(bs.evidence.reason) : "";
  const releaseEligible = typeof rep.release_eligible === "boolean" ? rep.release_eligible : null;
  const blockingReasons = declaredBlocking.map((x) => String(x));
  if (!blockingReasons.length) {
    if (verificationMode !== "real") {
      blockingReasons.push(`verification_mode=${verificationMode === "unknown" ? "缺失" : verificationMode}`);
    }
    if (buildSmokeResult !== "PASS") {
      blockingReasons.push(`build_smoke=${buildSmokeResult}${buildSmokeReason ? `（${buildSmokeReason}）` : ""}`);
    }
    if (releaseEligible === false) blockingReasons.push("release_eligible=false");
    if (reviewedFiles === 0) blockingReasons.push("l2_qa_reviewed_zero_files");
  }
  const isReal =
    verificationMode === "real" && buildSmokeResult === "PASS" && releaseEligible !== false && blockingReasons.length === 0;
  return {
    hasReport: true,
    schemaVersion: rep.schema_version || "",
    projectId: rep.project_id || "",
    specVersion: rep.spec_version || "",
    passed: rep.passed === true,
    verificationMode,
    isReal,
    buildSmokeResult,
    buildSmokeReason,
    buildSmokeLogPath: rep.build_smoke_log_path || null,
    l2Decision: l2.decision || "",
    l2Reviewer: l2.reviewer_model || "",
    reviewedFiles,
    changedFiles,
    blockingReasons,
    releaseEligible,
    verifiedAt: rep.verified_at || "",
    headCommit: rep.head_commit || "",
    degradeNote:
      verificationMode === "unknown"
        ? "验收报告缺少 verification_mode 字段（旧版报告），按「未经真实验收」处理。"
        : "",
  };
}

function missingQaSummary(evidence) {
  // 证据接口可读、但会话未绑定 qa_final_report_ref（报告被作废或尚未生成）时，
  // 不能静默不显示：用户会把「没有摘要」误读成「验收通过」。
  if (!evidence || typeof evidence !== "object") return null;
  const files = (evidence.evidence && evidence.evidence.QA_FINAL_REPORT) || [];
  const ref = evidence.qa_final_report_ref || (Array.isArray(files) && files.length ? files[files.length - 1] : null);
  return {
    hasReport: false,
    schemaVersion: "",
    projectId: evidence.project_id || "",
    specVersion: evidence.spec_version || "",
    passed: false,
    verificationMode: "missing",
    isReal: false,
    buildSmokeResult: "UNKNOWN",
    buildSmokeReason: "",
    buildSmokeLogPath: null,
    l2Decision: "",
    l2Reviewer: "",
    reviewedFiles: null,
    changedFiles: null,
    blockingReasons: ["qa_final_report_missing：当前会话未绑定 QA-FINAL 验收报告"],
    releaseEligible: null,
    verifiedAt: "",
    headCommit: "",
    reportRef: ref || null,
    degradeNote: ref
      ? `磁盘上存在验收报告文件 ${ref}，但当前会话未将其绑定为有效验收依据，按「未经真实验收」处理。`
      : "未找到任何 QA-FINAL 验收报告，按「未经真实验收」处理。",
  };
}

function resolveQaSummary(evidence) {
  return summarizeQaReport(evidence) || missingQaSummary(evidence);
}

function projectStateLabel(state, qaSummary) {
  if (state === "RELEASED") {
    if (qaSummary && qaSummary.isReal) return "已发布";
    if (qaSummary) return "已完成（未经真实验收）";
    return "已完成（验收记录缺失）";
  }
  return PROJECT_STATE_ZH[state] || state || "";
}

function qaSummaryHtml(summary) {
  if (!summary) return "";
  const modeText =
    summary.verificationMode === "real"
      ? "真实验收"
      : summary.verificationMode === "mock"
      ? "仿真验收（mock）"
      : summary.verificationMode === "missing"
      ? "未知（报告缺失/未绑定）"
      : "未知/缺失";
  const reviewedText = summary.reviewedFiles == null ? "—" : String(summary.reviewedFiles);
  const changedText = summary.changedFiles == null ? "—" : String(summary.changedFiles);
  const blockingHtml = summary.blockingReasons.length
    ? `<ul class="qa-blocking">${summary.blockingReasons
        .slice(0, 8)
        .map((x) => `<li>${esc(x)}</li>`)
        .join("")}</ul>`
    : `<div class="qa-ok">无阻塞项</div>`;
  return `<div class="gate-card qa-summary" data-qa-verification="${esc(summary.verificationMode)}">
    <h4>最近 QA-FINAL 验收摘要 ${summary.isReal ? "" : "· ⚠ 非真实验收"}</h4>
    <div class="qa-summary-row"><span>验收模式</span><strong class="${summary.isReal ? "qa-real" : "qa-warn"}">${esc(
      modeText
    )}</strong></div>
    <div class="qa-summary-row"><span>构建冒烟</span><strong class="${
      summary.buildSmokeResult === "PASS" ? "qa-real" : "qa-warn"
    }">${esc(summary.buildSmokeResult)}${summary.buildSmokeReason ? ` · ${esc(summary.buildSmokeReason)}` : ""}</strong></div>
    <div class="qa-summary-row"><span>独立终检</span><strong>${esc(summary.l2Reviewer || "—")} / ${esc(
      summary.l2Decision || "—"
    )} · 核查 ${esc(reviewedText)} 个文件（变更 ${esc(changedText)}）</strong></div>
    <div class="qa-summary-row"><span>验收结论</span><strong>${summary.passed ? "通过" : "未通过"}${
      summary.releaseEligible === false ? " · 不可发布" : ""
    }${summary.verifiedAt ? ` · ${esc(summary.verifiedAt)}` : ""}</strong></div>
    ${
      summary.headCommit
        ? `<div class="qa-summary-row"><span>绑定提交</span><code>${esc(String(summary.headCommit).slice(0, 12))}</code></div>`
        : ""
    }
    <div class="qa-summary-block"><span>阻塞原因</span>${blockingHtml}</div>
    ${summary.degradeNote ? `<div class="qa-degrade">${esc(summary.degradeNote)}</div>` : ""}
  </div>`;
}


function deriveTopology(session, overview, serverTopology) {
  const tasksRaw = (session && session.tasks) || {};
  const tasks = {};
  Object.keys(tasksRaw).forEach((tid) => {
    const t = tasksRaw[tid] || {};
    tasks[tid] = {
      task_id: t.task_id || tid,
      title: t.title || tid,
      kind: t.kind || "",
      dev_stage: t.dev_stage || "",
      role: t.role || "",
      req_id: t.req_id || null,
      gdd_ref: t.gdd_ref || null,
      priority: t.priority || "",
      reuse_group: t.reuse_group || null,
      depends_on: safeArr(t.depends_on),
      state: t.state || "PENDING",
      estimate_hours: Number(t.estimate_hours || 0),
      on_main_critical_path: Boolean(t.on_main_critical_path),
      is_critical: Boolean(t.is_critical),
      delta_tag: t.delta_tag || null,
    };
  });
  const edgesRaw = safeArr(session && session.edges).filter((e) => Array.isArray(e) && e.length === 2);
  const mainPath = safeArr(session && session.cpm && session.cpm.main_path);
  const planGroupsRaw = (overview && overview.plan && overview.plan.groups) || {};
  const dispatched = (overview && overview.dispatched) || {};
  const serverTopo = serverTopology && typeof serverTopology === "object" ? serverTopology : {};
  const serverGroups = {};
  safeArr(serverTopo.groups).forEach((g) => {
    if (g && g.group_id) serverGroups[g.group_id] = g;
  });
  const serverModules = {};
  safeArr(serverTopo.modules).forEach((m) => {
    if (m && m.module_id) serverModules[m.module_id] = m;
  });
  const serverTasks = {};
  safeArr(serverTopo.groups).forEach((g) => {
    safeArr(g.tasks).forEach((t) => {
      if (t && t.task_id) serverTasks[t.task_id] = t;
    });
  });

  // 1. Group entries: E1 plan authoritative; fall back to deriving from the L2 DAG
  //    when the endpoint/plan is unavailable (keeps old servers working).
  const groupEntries = {};
  Object.keys(planGroupsRaw).forEach((key) => {
    const raw = planGroupsRaw[key] || {};
    const gid = raw.group_id || key;
    const kind = raw.group_kind || (raw.gdd_ref === "BOOTSTRAP" ? "bootstrap" : "production");
    let tids = safeArr(raw.task_ids).map(String);
    if (!tids.length) tids = Object.keys(raw.item_policies || {});
    groupEntries[gid] = {
      group_id: gid,
      group_kind: kind,
      gdd_ref: raw.gdd_ref || (kind === "bootstrap" ? "BOOTSTRAP" : ""),
      task_ids: tids,
      depends_on: safeArr(raw.depends_on).map(String),
      checkpoint: raw.checkpoint || "",
      business_milestones: safeArr(raw.business_milestones),
      item_policies: raw.item_policies || {},
      reuse_groups: safeArr(raw.reuse_groups),
      derived_fallback: false,
    };
  });
  const owner = {};
  Object.keys(groupEntries).forEach((gid) => {
    groupEntries[gid].task_ids.forEach((tid) => {
      owner[tid] = gid;
    });
  });
  let bootGid = Object.keys(groupEntries).find((gid) => groupEntries[gid].group_kind === "bootstrap") || null;
  Object.keys(tasks)
    .sort()
    .forEach((tid) => {
      if (owner[tid]) return;
      const t = tasks[tid];
      if (["SYS", "NAR", "ART", "AUD"].includes(t.kind) && t.gdd_ref) {
        const gid = `TG-${t.gdd_ref}`;
        if (!groupEntries[gid]) {
          groupEntries[gid] = {
            group_id: gid,
            group_kind: "production",
            gdd_ref: t.gdd_ref,
            task_ids: [],
            depends_on: [],
            checkpoint: `${gid}-M1`,
            business_milestones: [],
            item_policies: {},
            reuse_groups: [],
            derived_fallback: true,
          };
        }
        groupEntries[gid].task_ids.push(tid);
        owner[tid] = gid;
      } else if (t.kind === "TECH") {
        const gid = bootGid || "TG-BOOTSTRAP-TECH";
        if (!groupEntries[gid]) {
          groupEntries[gid] = {
            group_id: gid,
            group_kind: "bootstrap",
            gdd_ref: "BOOTSTRAP",
            task_ids: [],
            depends_on: [],
            checkpoint: `${gid}-M0`,
            business_milestones: [],
            item_policies: {},
            reuse_groups: [],
            derived_fallback: true,
          };
          bootGid = gid;
        }
        groupEntries[gid].task_ids.push(tid);
        owner[tid] = gid;
      }
    });
  Object.keys(groupEntries).forEach((gid) => {
    groupEntries[gid].task_ids = [...new Set(groupEntries[gid].task_ids)];
  });

  const integTasks = {};
  const qaTasks = {};
  Object.keys(tasks).forEach((tid) => {
    const t = tasks[tid];
    if (t.kind === "INTEG" || tid.startsWith("INTEG-")) integTasks[tid] = t;
    if (t.kind === "QA_FINAL" || tid === "QA-FINAL") qaTasks[tid] = t;
  });

  // 2. Group dependencies = E1 plan depends_on ∪ cross-group edges from the L2 DAG.
  Object.keys(groupEntries).forEach((gid) => {
    const entry = groupEntries[gid];
    const deps = new Set();
    entry.depends_on.forEach((d) => {
      if (groupEntries[d] && d !== gid) deps.add(d);
    });
    entry.task_ids.forEach((tid) => {
      const t = tasks[tid];
      if (!t) return;
      t.depends_on.forEach((dep) => {
        const o = owner[dep];
        if (o && o !== gid) deps.add(o);
      });
    });
    edgesRaw.forEach(([up, down]) => {
      if (!entry.task_ids.includes(down)) return;
      const o = owner[up];
      if (o && o !== gid) deps.add(o);
    });
    entry.depends_on = [...deps].sort();
  });

  // 3. Group records with grouped tasks, landing/reuse/checkpoint/lineage.
  const groups = Object.keys(groupEntries)
    .sort((a, b) => {
      const ea = groupEntries[a];
      const eb = groupEntries[b];
      const ka = ea.group_kind === "bootstrap" ? 0 : 1;
      const kb = eb.group_kind === "bootstrap" ? 0 : 1;
      return ka - kb || String(ea.gdd_ref || "").localeCompare(String(eb.gdd_ref || "")) || a.localeCompare(b);
    })
    .map((gid) => {
      const entry = groupEntries[gid];
      const kind = entry.group_kind;
      const moduleId = entry.gdd_ref || (kind === "bootstrap" ? "BOOTSTRAP" : gid);
      const sg = serverGroups[gid] || {};
      const modMeta = serverModules[moduleId] || {};
      const policies = entry.item_policies || {};
      const taskIds = entry.task_ids.filter((tid) => tasks[tid]);
      const missing = entry.task_ids.filter((tid) => !tasks[tid]);
      const hasSys = taskIds.some((tid) => tasks[tid].kind === "SYS");
      const integTask =
        integTasks[`INTEG-${moduleId}`] || Object.values(integTasks).find((x) => x.gdd_ref === moduleId) || null;
      const taskRows = taskIds.map((tid) => {
        const t = tasks[tid];
        const policy = policies[tid] || {};
        const st = serverTasks[tid] || {};
        let landing = typeof st.landing === "boolean" ? st.landing : policy.landing === "required";
        if (typeof st.landing !== "boolean" && policy.landing == null) landing = hasSys && t.kind === "NAR";
        return {
          ...t,
          landing: Boolean(landing),
          landing_item_id: landing ? st.landing_item_id || `SYS-LND-${tid}` : null,
          intra_depends_on: safeArr(st.intra_depends_on).length
            ? safeArr(st.intra_depends_on)
            : safeArr(policy.depends_on),
          lineage: st.lineage || null,
        };
      });
      missing.forEach((tid) => {
        taskRows.push({
          task_id: tid,
          title: tid,
          kind: "",
          role: "",
          state: "MISSING",
          depends_on: [],
          landing: false,
          landing_item_id: null,
          intra_depends_on: [],
          lineage: null,
        });
      });
      taskRows.sort(
        (a, b) =>
          (ROLE_ORDER[a.role] ?? 9) - (ROLE_ORDER[b.role] ?? 9) || String(a.task_id).localeCompare(String(b.task_id))
      );
      const done = taskRows.filter((t) => t.state === "SUCCEEDED").length;
      const total = taskRows.length;
      const roleCounts = {};
      const roleGroups = {};
      taskRows.forEach((t) => {
        if (!t.role) return;
        roleCounts[t.role] = (roleCounts[t.role] || 0) + 1;
        (roleGroups[t.role] = roleGroups[t.role] || []).push(t);
      });
      const rec = dispatched[gid] || null;
      const status = (rec && rec.status) || sg.status || "PENDING";
      let title = sg.module_title || sg.title || modMeta.title || "";
      if (!title && integTask) title = String(integTask.title || "").replace(/\s*·\s*模块联调\s*$/, "").trim();
      if (!title) title = kind === "bootstrap" ? "基础工程技术定型" : moduleId || gid;
      const checkpoint = entry.checkpoint || sg.checkpoint || (kind === "bootstrap" ? `${gid}-M0` : `${gid}-M1`);
      let treePaths = safeArr(sg.lineage && sg.lineage.tree_paths).slice();
      if (!treePaths.length) {
        taskRows.forEach((t) => {
          if (t.lineage && t.lineage.tree_path) treePaths.push(t.lineage.tree_path);
        });
      }
      treePaths = [...new Set(treePaths)].sort();
      const scenes = [...new Set(treePaths.map(normalizeScenePath).filter(Boolean))].sort();
      const landings = taskRows
        .filter((t) => t.landing)
        .map((t) => ({
          task_id: t.task_id,
          landing_item_id: t.landing_item_id,
          title: t.title,
          state: t.state,
          depends_on: [...taskIds.filter((id) => tasks[id] && tasks[id].kind === "SYS"), t.task_id],
        }));
      const reuseGroups = [
        ...new Set([
          ...safeArr(entry.reuse_groups),
          ...taskRows.map((t) => t.reuse_group).filter(Boolean),
          ...safeArr(sg.reuse_groups),
        ]),
      ].sort();
      const businessMilestones = (safeArr(sg.business_milestones).length
        ? safeArr(sg.business_milestones)
        : entry.business_milestones
      ).filter(Boolean);
      return {
        group_id: gid,
        group_kind: kind,
        module_id: moduleId,
        module_title: title,
        title,
        gdd_ref: moduleId,
        priority: modMeta.priority || sg.priority || (taskRows[0] && taskRows[0].priority) || "P0",
        focus_tier: modMeta.focus_tier || sg.focus_tier || null,
        pillar_origin: modMeta.pillar_origin || sg.pillar_origin || null,
        summary: modMeta.summary || sg.summary || "",
        checkpoint,
        checkpoint_label: sg.checkpoint_label || (kind === "bootstrap" ? "基础工程里程碑" : "模块生产检查点"),
        depends_on: entry.depends_on,
        status,
        status_label: GROUP_STATUS_ZH[status] || sg.status_label || status,
        dispatched: rec,
        task_ids: taskRows.map((t) => t.task_id),
        tasks: taskRows,
        role_counts: roleCounts,
        role_groups: roleGroups,
        task_count: total,
        done_count: done,
        progress_pct: total ? Math.round((done / total) * 1000) / 10 : 0,
        landings,
        landing_count: landings.length,
        reuse_groups: reuseGroups,
        business_milestones: businessMilestones,
        integration_id: integTask ? integTask.task_id : sg.integration_id || null,
        lineage: {
          requirement_count:
            (sg.lineage && sg.lineage.requirement_count) || taskRows.filter((t) => t.lineage || t.req_id).length,
          tree_paths: treePaths,
          scenes,
          regions: safeArr(sg.lineage && sg.lineage.regions),
          interactions: safeArr(modMeta.interactions),
        },
        module_meta: modMeta,
      };
    });
  const groupMap = Object.fromEntries(groups.map((g) => [g.group_id, g]));
  const taskRowsMap = {};
  groups.forEach((g) => g.tasks.forEach((t) => (taskRowsMap[t.task_id] = t)));
  const moduleGroups = {};
  groups.forEach((g) => {
    (moduleGroups[g.module_id] = moduleGroups[g.module_id] || []).push(g.group_id);
  });

  // 4. Module integration (INTEG-GDD-*) nodes from the L2 DAG.
  const serverIntegrations = safeArr(serverTopo.integrations);
  const integrations = Object.keys(integTasks)
    .sort()
    .map((tid) => {
      const t = integTasks[tid];
      const moduleId = t.gdd_ref || (tid.startsWith("INTEG-") ? tid.slice("INTEG-".length) : "");
      const waitingFromDeps = [...new Set(t.depends_on.map((d) => owner[d]).filter(Boolean))];
      const waitingGroups = waitingFromDeps.length ? waitingFromDeps : moduleGroups[moduleId] || [];
      const modRow = groups.find((g) => g.module_id === moduleId);
      const srv = serverIntegrations.find((i) => i.task_id === tid) || {};
      const depsInModule = t.depends_on.filter((d) => owner[d]);
      return {
        task_id: tid,
        title: t.title || tid,
        module_id: moduleId,
        module_title: (modRow && modRow.module_title) || srv.module_title || moduleId,
        state: t.state || "PENDING",
        priority: t.priority || "",
        depends_on: t.depends_on,
        waiting_groups: waitingGroups,
        module_checkpoints: waitingGroups.map((gid) => groupMap[gid] && groupMap[gid].checkpoint).filter(Boolean),
        upstream_task_count: depsInModule.length,
        upstream_done_count: depsInModule.filter((d) => tasks[d] && tasks[d].state === "SUCCEEDED").length,
        external_depends_on: t.depends_on.filter((d) => !owner[d]),
      };
    });
  const integMap = Object.fromEntries(integrations.map((i) => [i.task_id, i]));

  // 5. QA-FINAL convergence node(s).
  const qaNodes = Object.keys(qaTasks)
    .sort()
    .map((tid) => {
      const t = qaTasks[tid];
      const waitingIntegrations = t.depends_on.filter((d) => integMap[d]);
      const allInteg = Object.keys(integMap).sort();
      return {
        task_id: tid,
        title: t.title || tid,
        state: t.state || "PENDING",
        depends_on: t.depends_on,
        waiting_integrations: waitingIntegrations.length ? waitingIntegrations : allInteg,
        waiting_groups: t.depends_on.filter((d) => owner[d]),
        integration_count: allInteg.length,
        integration_done_count: allInteg.filter((d) => integTasks[d] && integTasks[d].state === "SUCCEEDED").length,
        checkpoint: tid,
        checkpoint_label: "终验封版检查点",
      };
    });
  const qaMap = Object.fromEntries(qaNodes.map((q) => [q.task_id, q]));

  // 6. Group-level edges: bootstrap unlock + cross-group deps + merge + QA.
  const edges = [];
  const edgeSeen = new Set();
  const addEdge = (from, to, kind, label) => {
    if (!from || !to || from === to) return;
    const key = `${from}->${to}:${kind}`;
    if (edgeSeen.has(key)) return;
    edgeSeen.add(key);
    edges.push({ id: `topo-edge-${edges.length + 1}`, from, to, kind, label, critical: false });
  };
  groups.forEach((g) => {
    g.depends_on.forEach((dep) => {
      const up = groupMap[dep];
      addEdge(
        dep,
        g.group_id,
        "dependency",
        `组前置：${dep} 检查点 ${up ? up.checkpoint : dep} 生效后解锁 ${g.group_id}`
      );
    });
  });
  integrations.forEach((it) => {
    it.waiting_groups.forEach((gid) => {
      const up = groupMap[gid];
      addEdge(
        gid,
        it.task_id,
        "merge",
        `${gid} 任务汇入模块联调节点 ${it.task_id}${up ? `（检查点 ${up.checkpoint} → ${it.task_id}）` : ""}`
      );
    });
    it.external_depends_on.forEach((ext) => {
      addEdge(ext, it.task_id, "merge", `外部任务 ${ext} 汇入 ${it.task_id}`);
    });
  });
  qaNodes.forEach((qa) => {
    qa.waiting_integrations.forEach((iid) => {
      addEdge(iid, qa.task_id, "qa", `模块联调 ${iid} 通过 → 进入终验 ${qa.task_id}`);
    });
    qa.waiting_groups.forEach((gid) => {
      addEdge(gid, qa.task_id, "qa", `${gid} → 终验 ${qa.task_id}`);
    });
  });

  // 7. Critical path highlight (CPM main_path mapped onto group/integ/QA nodes).
  const nodeForTask = {};
  Object.keys(tasks).forEach((tid) => {
    // Mirror orchestrator/topology.py: integration nodes (including
    // INTEG-RUNTIME inside TG-INTEG-RUNTIME) stay task nodes so the QA edge
    // they emit is part of the highlighted critical path.
    if (integMap[tid]) nodeForTask[tid] = tid;
    else if (owner[tid]) nodeForTask[tid] = owner[tid];
    else if (qaMap[tid]) nodeForTask[tid] = tid;
  });
  const criticalNodes = [];
  mainPath.forEach((tid) => {
    const n = nodeForTask[tid];
    if (n && !criticalNodes.includes(n)) criticalNodes.push(n);
  });
  const criticalPairs = new Set();
  for (let i = 0; i < mainPath.length - 1; i++) {
    const a = nodeForTask[mainPath[i]];
    const b = nodeForTask[mainPath[i + 1]];
    if (a && b && a !== b) criticalPairs.add(`${a}->${b}`);
  }
  edges.forEach((e) => {
    e.critical = criticalPairs.has(`${e.from}->${e.to}`);
  });

  // 8. Summary / insight.
  // v6.5/L2-1: TG-INTEG-RUNTIME has group_kind="integration"; only real
  // production groups are module groups (runtime is shown via integrations).
  const prodGroups = groups.filter((g) => g.group_kind === "production");
  const bootIds = groups.filter((g) => g.group_kind === "bootstrap").map((g) => g.group_id);
  const prodIds = prodGroups.map((g) => g.group_id);
  const parallelGroupIds = prodGroups
    .filter((g) => g.depends_on.every((d) => bootIds.includes(d)))
    .map((g) => g.group_id);
  const bootstrapUnlockCount = edges.filter(
    (e) => e.kind === "dependency" && bootIds.includes(e.from) && prodIds.includes(e.to)
  ).length;
  const interGroupDeps = edges.filter(
    (e) => e.kind === "dependency" && !(bootIds.includes(e.from) && prodIds.includes(e.to))
  );
  const landingCount = groups.reduce((s, g) => s + g.landing_count, 0);
  const checkpointCount = new Set(groups.map((g) => g.checkpoint)).size;
  const interactionRuleCount = Number((serverTopo.summary && serverTopo.summary.integration_rule_count) || 0);
  const crossInteractionCount = Number((serverTopo.summary && serverTopo.summary.cross_module_interaction_count) || 0);
  let insight;
  if (prodGroups.length) {
    const fanoutText =
      parallelGroupIds.length === prodGroups.length
        ? `${prodGroups.length} 个模块组在基础工程完成后并行扇出（模块组之间无串行依赖）`
        : `${prodGroups.length} 个模块组中 ${parallelGroupIds.length} 个在基础工程后并行，其余存在跨组前置依赖`;
    insight = `${fanoutText}；每组任务汇入各自的模块联调节点（INTEG-GDD-*），全部联调完成后汇聚到 ${
      qaNodes.map((q) => q.task_id).join("、") || "QA-FINAL"
    } 终验。当前结构是「基础工程 → 模块组并行 → 模块联调 → 全域终验」，并非无序平铺。`;
    if (interGroupDeps.length) insight += ` 另检测到 ${interGroupDeps.length} 条模块组间前置依赖。`;
  } else {
    insight = "当前项目尚未生成生产组，基础工程完成后将按 GDD 模块分组派发。";
  }
  if (landingCount) insight += ` 其中 ${landingCount} 个叙事需求带内容落地项（执行层派生 SYS-LND-*）。`;
  if (crossInteractionCount) {
    insight += ` 需求层另有 ${interactionRuleCount} 条系统并发交互约定（${crossInteractionCount} 条跨模块），属于软约定而非硬依赖。`;
  }
  const summary = {
    task_count: Object.keys(tasks).length,
    edge_count: edges.length,
    session_edge_count: edgesRaw.length,
    group_count: groups.length,
    production_group_count: prodGroups.length,
    bootstrap_group_count: bootIds.length,
    module_count: new Set(prodGroups.map((g) => g.module_id)).size,
    integration_count: integrations.length,
    qa_count: qaNodes.length,
    landing_count: landingCount,
    checkpoint_count: checkpointCount,
    reuse_group_count: new Set(groups.flatMap((g) => g.reuse_groups)).size,
    bootstrap_unlock_count: bootstrapUnlockCount,
    inter_group_dependency_count: interGroupDeps.length,
    parallel_group_ids: parallelGroupIds,
    parallel_module_count: parallelGroupIds.length,
    integration_rule_count: interactionRuleCount,
    cross_module_interaction_count: crossInteractionCount,
    insight,
  };

  // 9. Module metadata rollup.
  const moduleMap = {};
  groups.forEach((g) => {
    if (g.group_kind === "bootstrap") return;
    if (!moduleMap[g.module_id]) {
      moduleMap[g.module_id] = {
        module_id: g.module_id,
        title: g.module_title,
        priority: g.priority,
        focus_tier: g.focus_tier,
        group_ids: [],
        integration_id: g.integration_id,
        scenes: [],
        tree_paths: [],
        interactions: [],
        landing_count: 0,
        requirement_count: 0,
        reuse_groups: [],
      };
    }
    const m = moduleMap[g.module_id];
    m.group_ids.push(g.group_id);
    m.scenes = [...new Set([...m.scenes, ...g.lineage.scenes])].sort();
    m.tree_paths = [...new Set([...m.tree_paths, ...g.lineage.tree_paths])].sort();
    m.interactions = g.lineage.interactions.length ? g.lineage.interactions : m.interactions;
    m.landing_count += g.landing_count;
    m.requirement_count += g.lineage.requirement_count;
    m.reuse_groups = [...new Set([...m.reuse_groups, ...g.reuse_groups])].sort();
  });

  return {
    project_id: (session && session.project_id) || "",
    spec_version: (session && session.spec_version) || "",
    project_state: (session && session.project_state) || "",
    groups,
    groupMap,
    modules: Object.values(moduleMap),
    integrations,
    integMap,
    qaNodes,
    qaMap,
    edges,
    owner,
    taskOwner: owner,
    taskById: tasks,
    taskRows: taskRowsMap,
    nodeForTask,
    criticalNodes,
    criticalPath: {
      main_path: mainPath,
      nodes: criticalNodes,
      edges: edges.filter((e) => e.critical).map((e) => [e.from, e.to]),
    },
    summary,
    hasServerLineage: Boolean(serverTopo && serverTopo.schema_version),
  };
}

function resolveTopologyFocusNode(model, selectedTaskId, selectedGroupId) {
  if (!model) return null;
  if (selectedGroupId && model.groupMap[selectedGroupId]) return selectedGroupId;
  if (selectedTaskId) {
    if (model.taskOwner[selectedTaskId]) return model.taskOwner[selectedTaskId];
    if (model.integMap[selectedTaskId]) return selectedTaskId;
    if (model.qaMap[selectedTaskId]) return selectedTaskId;
  }
  return null;
}

function taskModuleBadge(t) {
  if (t.gdd_ref) return String(t.gdd_ref).replace(/^GDD-M/i, "M");
  if (t.kind === "TECH") return "基础";
  if (t.kind === "INTEG") return "联调";
  if (t.kind === "QA_FINAL") return "终验";
  return "";
}

function taskChipHtml(t, opts, model) {
  const selected = t.task_id === opts.selectedTaskId;
  const nodeId = model.taskOwner[t.task_id] || t.task_id;
  const critical = model.criticalNodes.includes(nodeId);
  const cls = [
    "topo-task-chip",
    `state-${t.state}`,
    selected ? "selected" : "",
    critical ? "critical" : "",
    t.landing ? "has-landing" : "",
  ]
    .filter(Boolean)
    .join(" ");
  const tip = [
    `${t.task_id} · ${t.title}`,
    `状态：${taskStateLabel(t.state)}`,
    `工种：${roleLabel(t.role)}`,
    `上游依赖：${(t.depends_on || []).join("、") || "无"}`,
    t.req_id ? `需求：${t.req_id}` : "",
    t.landing ? `落地项：${t.landing_item_id}` : "",
    t.reuse_group ? `复用组：${t.reuse_group}` : "",
    t.intra_depends_on && t.intra_depends_on.length ? `组内前置：${t.intra_depends_on.join("、")}` : "",
  ]
    .filter(Boolean)
    .join("\n");
  return `<button type="button" class="${cls}" data-task-id="${esc(t.task_id)}" title="${esc(tip)}">
    <i class="dot st-${esc(t.state)}"></i>
    <code class="topo-task-id">${esc(t.task_id)}</code>
    <span class="topo-task-name">${esc(t.title)}</span>
    ${t.landing ? `<span class="topo-mini-tag is-landing" title="叙事内容落地项 ${esc(t.landing_item_id)}">落地↳</span>` : ""}
    ${t.reuse_group ? `<span class="topo-mini-tag is-reuse" title="复用组 ${esc(t.reuse_group)}">复用</span>` : ""}
  </button>`;
}

function groupCardHtml(g, model, opts, placementStyle = "") {
  const isBootstrap = g.group_kind === "bootstrap";
  const selected = opts.selectedGroupId === g.group_id;
  const critical = model.criticalNodes.includes(g.group_id);
  const cls = [
    "topo-node",
    "topo-group",
    isBootstrap ? "topo-bootstrap" : "topo-module",
    selected ? "is-selected" : "",
    critical ? "is-critical" : "",
    g.status === "MILESTONE_ACTIVE" ? "is-active" : "",
  ]
    .filter(Boolean)
    .join(" ");
  const rolesHtml = Object.keys(g.role_groups)
    .map((role) => {
      const roleTasks = g.role_groups[role];
      return `<div class="topo-role-block">
        <div class="topo-role-head">
          <span class="topo-role-suit">${esc(roleSuit(role))}</span>
          <span>${esc(roleLabel(role))}</span>
          <span class="topo-role-count">${roleTasks.length}</span>
        </div>
        <div class="topo-task-list">${roleTasks.map((t) => taskChipHtml(t, opts, model)).join("")}</div>
      </div>`;
    })
    .join("");
  const depChips = g.depends_on.length
    ? g.depends_on
        .map(
          (d) =>
            `<span class="topo-link-chip" title="等待 ${esc(d)} 的检查点/里程碑生效">前置 → ${esc(d)}</span>`
        )
        .join("")
    : `<span class="topo-link-chip is-muted">无前置组（起点）</span>`;
  let mergeChip = "";
  if (isBootstrap) {
    if (model.summary.production_group_count) {
      mergeChip = `<span class="topo-link-chip is-merge" title="检查点生效后解锁全部生产组">解锁 → ${model.summary.production_group_count} 个模块组</span>`;
    }
  } else if (g.integration_id) {
    mergeChip = `<span class="topo-link-chip is-merge" title="本组全部任务完成后汇入模块联调节点">合流 → ${esc(g.integration_id)}</span>`;
  }
  const landingChip = g.landing_count
    ? `<span class="topo-link-chip is-landing" title="这些叙事需求需要执行层派生 SYS-LND-* 落地项">落地项 ×${g.landing_count}</span>`
    : "";
  const reuseChip = g.reuse_groups.length
    ? `<span class="topo-link-chip is-reuse" title="复用组：${esc(g.reuse_groups.join("、"))}">复用组 ×${g.reuse_groups.length}</span>`
    : "";
  const lineage = g.lineage || {};
  const taskLineageHtml = g.tasks
    .filter((t) => t.lineage)
    .map(
      (t) => `<div class="topo-lineage-row">
        <code>${esc(t.task_id)}</code>
        ${t.lineage.tree_path ? `<span class="topo-tree-path">${esc(t.lineage.tree_path)}</span>` : ""}
        ${t.landing ? `<span class="topo-mini-tag is-landing">落地 ${esc(t.landing_item_id)}</span>` : ""}
        ${t.reuse_group ? `<span class="topo-mini-tag is-reuse">复用组 ${esc(t.reuse_group)}</span>` : ""}
        ${
          (t.lineage.trigger_event_ids || []).length
            ? `<span class="topo-lineage-sub">事件 ${esc((t.lineage.trigger_event_ids || []).slice(0, 4).join("、"))}${
                (t.lineage.trigger_event_ids || []).length > 4 ? "…" : ""
              }</span>`
            : ""
        }
      </div>`
    )
    .join("");
  const fallbackReqRows = g.tasks
    .filter((t) => !t.lineage && t.req_id)
    .map(
      (t) => `<div class="topo-lineage-row">
        <code>${esc(t.task_id)}</code>
        <span class="topo-tree-path">需求 ${esc(t.req_id)}</span>
        ${t.landing ? `<span class="topo-mini-tag is-landing">落地 ${esc(t.landing_item_id)}</span>` : ""}
        ${t.reuse_group ? `<span class="topo-mini-tag is-reuse">复用组 ${esc(t.reuse_group)}</span>` : ""}
      </div>`
    )
    .join("");
  const lineageListHtml = taskLineageHtml || fallbackReqRows;
  const interactions = safeArr(lineage.interactions);
  const interactionsHtml = interactions.length
    ? `<div class="topo-lineage-sub">跨模块系统交互约定（并发软约定，非硬依赖）：${interactions
        .slice(0, 3)
        .map((x) => `<span title="${esc(x.summary || "")}">${esc((x.pair || []).join(" ↔ "))}</span>`)
        .join("、")}${interactions.length > 3 ? ` 等 ${interactions.length} 条` : ""}</div>`
    : "";
  const milestone = g.business_milestones.length
    ? `<div class="topo-milestone" title="${esc(g.business_milestones.join("\n"))}">🎯 业务里程碑：${esc(
        g.business_milestones[0]
      )}</div>`
    : "";
  const hasLineage =
    lineage.requirement_count || (lineage.tree_paths && lineage.tree_paths.length) || lineageListHtml || interactionsHtml;
  const lineageHtml = hasLineage
    ? `<details class="topo-lineage">
        <summary>需求 / 场景血缘：${lineage.requirement_count || 0} 项需求${
          lineage.scenes && lineage.scenes.length ? ` · ${lineage.scenes.length} 个场景（${esc(lineage.scenes.join("、"))}）` : ""
        }</summary>
        ${
          lineage.tree_paths && lineage.tree_paths.length
            ? `<div class="topo-tree-paths">${lineage.tree_paths.map((p) => `<span>${esc(p)}</span>`).join("")}</div>`
            : ""
        }
        ${lineageListHtml ? `<div class="topo-lineage-list">${lineageListHtml}</div>` : ""}
        ${interactionsHtml}
      </details>`
    : "";
  return `<article class="${cls}" data-topo-node="${esc(g.group_id)}" data-group-id="${esc(g.group_id)}" data-module-id="${esc(
    g.module_id
  )}" tabindex="0" title="点击选中该组并高亮组间关系"${placementStyle ? ` style="${esc(placementStyle)}"` : ""}>
    <header class="topo-node-head">
      <div class="topo-node-heading">
        <div class="topo-tags">
          <span class="topo-gdd-pill">${isBootstrap ? "基础工程" : esc(g.module_id)}</span>
          ${g.focus_tier ? `<span class="topo-tier-pill">${esc(g.focus_tier)}</span>` : ""}
          <span class="topo-priority-pill">${esc(g.priority || "P0")}</span>
        </div>
        <strong class="topo-title">${esc(g.module_title)}</strong>
        <span class="topo-group-id">${esc(g.group_id)}</span>
      </div>
      <span class="node-pill st-${esc(g.status)}" title="${esc(g.status_label)}">${esc(groupStatusLabel(g.status))}</span>
    </header>
    <div class="topo-checkpoint" title="检查点/里程碑：${esc(g.checkpoint)}">◆ ${esc(g.checkpoint_label)} <code>${esc(
      g.checkpoint
    )}</code></div>
    <div class="topo-meta-row">
      <span class="num">任务 ${g.done_count}/${g.task_count} 完成</span>
      <span class="num">${g.progress_pct}%</span>
      ${
        g.dispatched && g.dispatched.activated_at
          ? `<span title="激活时间 ${esc(g.dispatched.activated_at)}">生效 ${esc(String(g.dispatched.activated_at).slice(0, 10))}</span>`
          : ""
      }
    </div>
    <div class="track topo-track"><div class="fill fill-gold" style="width:${Math.max(
      0,
      Math.min(100, g.progress_pct)
    )}%"></div></div>
    <div class="topo-roles">${rolesHtml || `<div class="empty-tip">暂无任务</div>`}</div>
    <div class="topo-links">${depChips}${mergeChip}${landingChip}${reuseChip}</div>
    ${milestone}
    ${lineageHtml}
  </article>`;
}

function integCardHtml(it, model, opts, placementStyle = "") {
  const selected = opts.selectedTaskId === it.task_id;
  const critical = model.criticalNodes.includes(it.task_id);
  const cls = [
    "topo-node",
    "topo-integ",
    selected ? "is-selected" : "",
    critical ? "is-critical" : "",
    it.state === "SUCCEEDED" ? "is-active" : "",
  ]
    .filter(Boolean)
    .join(" ");
  const upstream = it.upstream_task_count
    ? `上游任务 ${it.upstream_done_count}/${it.upstream_task_count} 完成`
    : "上游任务就绪";
  return `<article class="${cls}" data-topo-node="${esc(it.task_id)}" data-task-id="${esc(
    it.task_id
  )}" data-integ-id="${esc(it.task_id)}" data-module-id="${esc(it.module_id)}" tabindex="0" title="点击查看 ${esc(
    it.task_id
  )} 任务详情"${placementStyle ? ` style="${esc(placementStyle)}"` : ""}>
    <div class="topo-integ-head">
      <span class="topo-merge-mark" aria-hidden="true">⇥</span>
      <div class="topo-integ-heading">
        <strong class="topo-integ-id">${esc(it.task_id)}</strong>
        <div class="topo-integ-module">${esc(it.module_title)}</div>
      </div>
      <span class="node-pill st-${esc(it.state)}">${esc(taskStateLabel(it.state))}</span>
    </div>
    <div class="topo-integ-title">${esc(it.title)}</div>
    <div class="topo-meta-row"><span>合流组：${it.waiting_groups.map(esc).join(" + ") || "—"}</span></div>
    <div class="topo-meta-row"><span class="num">${upstream}</span></div>
    <div class="topo-checkpoint topo-checkpoint-compact">检查点链 <code>${esc(
      it.module_checkpoints[0] || "—"
    )}</code> → <code>${esc(it.task_id)}</code></div>
  </article>`;
}

function qaCardHtml(qa, model, opts) {
  const selected = opts.selectedTaskId === qa.task_id;
  const critical = model.criticalNodes.includes(qa.task_id);
  const cls = [
    "topo-node",
    "topo-qa",
    selected ? "is-selected" : "",
    critical ? "is-critical" : "",
    qa.state === "SUCCEEDED" ? "is-active" : "",
  ]
    .filter(Boolean)
    .join(" ");
  const ready = qa.integration_count > 0 && qa.integration_done_count === qa.integration_count;
  return `<article class="${cls}" data-topo-node="${esc(qa.task_id)}" data-task-id="${esc(
    qa.task_id
  )}" data-qa-id="${esc(qa.task_id)}" tabindex="0" title="点击查看 ${esc(qa.task_id)} 任务详情">
    <div class="topo-qa-head">
      <span class="topo-qa-suit" aria-hidden="true">◎</span>
      <strong class="topo-qa-id">${esc(qa.task_id)}</strong>
      <span class="node-pill st-${esc(qa.state)}">${esc(taskStateLabel(qa.state))}</span>
    </div>
    <div class="topo-title">${esc(qa.title)}</div>
    <div class="topo-checkpoint">◆ ${esc(qa.checkpoint_label)} <code>${esc(qa.checkpoint)}</code></div>
    <div class="topo-meta-row"><span>汇入：${qa.integration_count} 个模块联调节点</span></div>
    <div class="topo-meta-row"><span class="num">联调完成 ${qa.integration_done_count}/${qa.integration_count}</span></div>
    <div class="topo-qa-note">${ready ? "全部模块联调已完成，进入全链路封版终验" : "等待全部模块联调节点通过后进入终验"}</div>
  </article>`;
}

function checkpointChainHtml(model) {
  const bootGroups = model.groups.filter((g) => g.group_kind === "bootstrap");
  const prodGroups = model.groups.filter((g) => g.group_kind === "production");
  const chip = (label, extraClass, title) =>
    `<span class="topo-chain-chip ${extraClass}" title="${esc(title || "")}">${esc(label)}</span>`;
  const arrow = `<span class="topo-chain-arrow" aria-hidden="true">→</span>`;
  const bootChips = bootGroups
    .map((g) => chip(g.checkpoint, "is-checkpoint", `基础工程检查点 ${g.checkpoint}（组 ${g.group_id}）`))
    .join(arrow);
  const prodChips = prodGroups
    .map((g) =>
      chip(
        g.checkpoint,
        g.status === "MILESTONE_ACTIVE" ? "is-checkpoint is-done" : "is-checkpoint",
        `模块检查组 ${g.checkpoint}（组 ${g.group_id} · ${g.done_count}/${g.task_count} 完成）`
      )
    )
    .join("");
  const integChips = model.integrations
    .map((it) => chip(it.task_id, it.state === "SUCCEEDED" ? "is-merge is-done" : "is-merge", `模块联调合流 ${it.task_id}`))
    .join("");
  const qaChips = model.qaNodes
    .map((qa) => chip(qa.checkpoint, qa.state === "SUCCEEDED" ? "is-qa is-done" : "is-qa", `全域终验 ${qa.task_id}`))
    .join("");
  if (!bootGroups.length && !prodGroups.length && !model.integrations.length && !model.qaNodes.length) return "";
  return `<div class="topo-chain" data-topo-chain="checkpoint">
    <div class="topo-chain-head"><strong>检查点链</strong><small>基础工程里程碑 → 各模块检查组 → 模块联调 → 全域终验</small></div>
    <div class="topo-chain-flow">
      ${bootChips || chip("无基础工程检查点", "is-muted")}
      ${bootChips && prodGroups.length ? arrow : ""}
      <span class="topo-chain-group">${prodChips || chip("暂无模块检查组", "is-muted")}</span>
      ${(prodGroups.length || model.integrations.length) && integChips ? arrow : ""}
      <span class="topo-chain-group">${integChips}</span>
      ${(integChips || prodGroups.length) && qaChips ? arrow : ""}
      ${qaChips}
    </div>
  </div>`;
}

function interGroupChainHtml(model) {
  const groupIds = new Set(model.groups.map((g) => g.group_id));
  const depEdges = model.edges.filter((e) => e.kind === "dependency" && groupIds.has(e.from) && groupIds.has(e.to));
  const bootIds = new Set(model.groups.filter((g) => g.group_kind === "bootstrap").map((g) => g.group_id));
  const bootUnlock = depEdges.filter((e) => bootIds.has(e.from));
  const cross = depEdges.filter((e) => !bootIds.has(e.from));
  const chip = (label, cls, title) =>
    `<span class="topo-chain-chip ${cls}" title="${esc(title || "")}">${esc(label)}</span>`;
  const bootText = bootUnlock.length
    ? `<span class="topo-chain-note">基础工程检查点生效后一次性解锁 <strong>${new Set(bootUnlock.map((e) => e.to)).size}</strong> 个模块组（并行扇出）</span>`
    : `<span class="topo-chain-note is-muted">未检测到基础工程解锁边</span>`;
  const crossHtml = cross.length
    ? `<div class="topo-chain-edges">${cross
        .map((e) => `${chip(e.from, "is-group")}<span class="topo-chain-arrow">→</span>${chip(e.to, "is-group")}`)
        .join("")}</div>`
    : `<span class="topo-chain-note">无跨组串行依赖：各模块组彼此独立，只受基础工程检查点约束</span>`;
  return `<div class="topo-chain" data-topo-chain="intergroup">
    <div class="topo-chain-head"><strong>组间依赖</strong><small>${depEdges.length} 条组级依赖边（${bootUnlock.length} 条解锁边 / ${cross.length} 条跨组边）</small></div>
    <div class="topo-chain-flow">${bootText}</div>
    ${crossHtml}
  </div>`;
}

function mergeChainHtml(model) {
  if (!model.integrations.length && !model.qaNodes.length) return "";
  const rows = model.integrations.map((it) => {
    const groups = it.waiting_groups.length
      ? it.waiting_groups
          .map((gid) => {
            const g = model.groupMap[gid];
            return `<span class="topo-chain-chip is-group" title="组内任务全部完成后汇入">${esc(gid)}${
              g ? ` · ${g.done_count}/${g.task_count}` : ""
            }</span>`;
          })
          .join("")
      : `<span class="topo-chain-chip is-muted">无上游组</span>`;
    return `<div class="topo-merge-row" data-merge-row="${esc(it.task_id)}">
      <span class="topo-merge-groups">${groups}</span>
      <span class="topo-chain-arrow" aria-hidden="true">⇥</span>
      <span class="topo-chain-chip is-merge">${esc(it.task_id)}</span>
      <span class="topo-merge-meta">上游 ${it.upstream_done_count}/${it.upstream_task_count} · 检查点 ${
      it.module_checkpoints.length ? esc(it.module_checkpoints.join("、")) : "—"
    }</span>
    </div>`;
  });
  const qaRows = model.qaNodes.map((qa) => {
    const from = (qa.waiting_integrations || []).length
      ? qa.waiting_integrations.map((iid) => `<span class="topo-chain-chip is-merge">${esc(iid)}</span>`).join("")
      : `<span class="topo-chain-chip is-muted">无联调节点</span>`;
    return `<div class="topo-merge-row" data-merge-row="${esc(qa.task_id)}">
      <span class="topo-merge-groups">${from}</span>
      <span class="topo-chain-arrow" aria-hidden="true">⇥</span>
      <span class="topo-chain-chip is-qa">${esc(qa.task_id)}</span>
      <span class="topo-merge-meta">联调完成 ${qa.integration_done_count}/${qa.integration_count} · 检查点 ${esc(
      qa.checkpoint
    )}</span>
    </div>`;
  });
  return `<div class="topo-chain" data-topo-chain="merge">
    <div class="topo-chain-head"><strong>合流与终验</strong><small>模块组任务汇入各自 INTEG 联调节点，再汇聚到 QA-FINAL 终验</small></div>
    <div class="topo-merge-list">${rows.join("")}${qaRows.join("")}</div>
  </div>`;
}

function buildTopologyHtml(model, opts) {
  if (!model || !model.groups.length) {
    return `<div class="topo-empty"><div class="empty-tip">暂无任务与分组数据。</div></div>`;
  }
  const summary = model.summary;
  const bootGroups = model.groups.filter((g) => g.group_kind === "bootstrap");
  const prodGroups = model.groups.filter((g) => g.group_kind === "production");
  const statChips = [
    `<span class="topo-stat"><strong>${summary.module_count}</strong> 个 GDD 模块</span>`,
    `<span class="topo-stat"><strong>${summary.production_group_count}</strong> 个生产组</span>`,
    `<span class="topo-stat"><strong>${summary.checkpoint_count}</strong> 个检查组/检查点</span>`,
    `<span class="topo-stat"><strong>${summary.landing_count}</strong> 个落地项</span>`,
    `<span class="topo-stat"><strong>${summary.integration_count}</strong> 个合流联调节点</span>`,
    `<span class="topo-stat"><strong>${summary.qa_count}</strong> 个终验节点</span>`,
    summary.cross_module_interaction_count
      ? `<span class="topo-stat"><strong>${summary.integration_rule_count}</strong> 条软交互约定（${summary.cross_module_interaction_count} 跨模块）</span>`
      : "",
  ].join("");
  const legend = `<div class="topo-legend">
    <span><i class="topo-lg topo-lg-group"></i>模块组/工作包</span>
    <span><i class="topo-lg topo-lg-checkpoint"></i>检查点/里程碑</span>
    <span><i class="topo-lg topo-lg-landing"></i>内容落地项（SYS-LND-*）</span>
    <span><i class="topo-lg topo-lg-merge"></i>模块合流（任务 → INTEG）</span>
    <span><i class="topo-lg topo-lg-qa"></i>全域终验（QA-FINAL）</span>
    <span><i class="topo-lg topo-lg-critical"></i>核心主线</span>
    <span class="topo-legend-tip">点击组/任务可高亮并追踪依赖；连线模式：全部 / 当前相关 / 核心主线</span>
  </div>`;
  const rowCount = Math.max(1, prodGroups.length);
  const bootHtml = bootGroups.map((g) => groupCardHtml(g, model, opts)).join("");
  const groupRowsHtml = prodGroups
    .map((g, idx) => groupCardHtml(g, model, opts, `grid-column: 2; grid-row: ${idx + 2}; align-self: start;`))
    .join("");
  const moduleFirstRow = {};
  const moduleRowSpan = {};
  prodGroups.forEach((g, idx) => {
    if (moduleFirstRow[g.module_id] == null) moduleFirstRow[g.module_id] = idx + 2;
    moduleRowSpan[g.module_id] = (moduleRowSpan[g.module_id] || 0) + 1;
  });
  const integHtml = model.integrations
    .map((it) => {
      const row = moduleFirstRow[it.module_id] || 2;
      const span = moduleRowSpan[it.module_id] || 1;
      return integCardHtml(
        it,
        model,
        opts,
        `grid-column: 3; grid-row: ${row} / span ${span}; align-self: start;`
      );
    })
    .join("");
  const qaHtml = model.qaNodes.map((qa) => qaCardHtml(qa, model, opts)).join("");
  const headSmall =
    summary.production_group_count && summary.parallel_module_count === summary.production_group_count
      ? `${summary.production_group_count} 个模块组 · 并行扇出`
      : `${summary.production_group_count} 个模块组`;
  return `<div class="topo-wrap" id="topo-wrap">
    <div class="topo-summary">
      <div class="topo-summary-head">
        <div>
          <strong>编排结构脉络</strong>
          <span class="topo-summary-sub">基础工程 → 模块组并行生产 → 模块联调合流 → 全域终验</span>
        </div>
        <div class="topo-stats">${statChips}</div>
      </div>
      <p class="topo-insight">${esc(summary.insight)}</p>
      ${legend}
      ${checkpointChainHtml(model)}
      ${interGroupChainHtml(model)}
      ${mergeChainHtml(model)}
    </div>
    <div class="topo-board" id="topo-board">
      <svg class="topo-svg" id="topo-svg" aria-hidden="true"></svg>
      <div class="topo-grid">
        <div class="topo-stage-hdr"><span>① 基础工程</span><small>技术定型 · 里程碑 M0</small></div>
        <div class="topo-stage-hdr"><span>② 模块组并行生产</span><small>${esc(headSmall)}</small></div>
        <div class="topo-stage-hdr"><span>③ 模块联调合流</span><small>${summary.integration_count} 个 INTEG 节点</small></div>
        <div class="topo-stage-hdr"><span>④ 终验发布</span><small>QA-FINAL · 全域封版</small></div>
        <div class="topo-col topo-col-start" style="grid-column: 1; grid-row: 2 / span ${rowCount};">
          ${bootHtml || `<div class="topo-empty-col">暂无基础工程组</div>`}
          <div class="topo-col-note">完成后按检查点解锁 ${summary.production_group_count} 个模块组</div>
        </div>
        ${
          groupRowsHtml ||
          `<div class="topo-empty-col" style="grid-column: 2; grid-row: 2;">暂无生产组（确认技术方案并派发后生成）</div>`
        }
        ${
          integHtml ||
          `<div class="topo-empty-col" style="grid-column: 3; grid-row: 2;">暂无模块联调节点</div>`
        }
        <div class="topo-col topo-col-qa" style="grid-column: 4; grid-row: 2 / span ${rowCount};">
          ${qaHtml || `<div class="topo-empty-col">暂无终验节点</div>`}
        </div>
      </div>
    </div>
  </div>`;
}

function applyTopologyFocusClasses(model, focusNode, edgeMode) {
  const board = document.getElementById("topo-board");
  if (!board) return;
  board.querySelectorAll(".topo-node").forEach((el) => {
    const nid = el.getAttribute("data-topo-node");
    el.classList.toggle("is-focus", Boolean(focusNode && nid === focusNode));
    const related =
      !focusNode ||
      nid === focusNode ||
      model.edges.some((e) => (e.from === focusNode && e.to === nid) || (e.to === focusNode && e.from === nid));
    el.classList.toggle("is-dimmed", edgeMode === "focus" && Boolean(focusNode) && !related);
  });
  board.querySelectorAll(".topo-edge-group").forEach((el) => {
    const from = el.getAttribute("data-from");
    const to = el.getAttribute("data-to");
    const related = !focusNode || from === focusNode || to === focusNode;
    const isCritical = el.classList.contains("is-critical");
    el.classList.toggle("is-focus-edge", Boolean(focusNode) && related);
    el.classList.toggle(
      "is-dimmed",
      (edgeMode === "focus" && Boolean(focusNode) && !related) || (edgeMode === "critical" && !isCritical)
    );
  });
}

function drawTopologyEdges(model, opts) {
  const board = document.getElementById("topo-board");
  const svg = document.getElementById("topo-svg");
  if (!board || !svg || !model) return;
  const bRect = board.getBoundingClientRect();
  const width = Math.max(board.scrollWidth, Math.ceil(bRect.width));
  const height = Math.max(board.scrollHeight, Math.ceil(bRect.height));
  svg.setAttribute("width", String(width));
  svg.setAttribute("height", String(height));
  svg.setAttribute("viewBox", `0 0 ${width} ${height}`);
  const coords = {};
  board.querySelectorAll("[data-topo-node]").forEach((el) => {
    const r = el.getBoundingClientRect();
    coords[el.getAttribute("data-topo-node")] = {
      left: r.left - bRect.left,
      right: r.right - bRect.left,
      top: r.top - bRect.top,
      bottom: r.bottom - bRect.top,
      width: r.width,
      height: r.height,
    };
  });
  const edgeModeValue = (opts && opts.edgeMode) || "all";
  const focusNode = resolveTopologyFocusNode(model, opts && opts.selectedTaskId, opts && opts.selectedGroupId);
  const drawable = model.edges.filter((e) => coords[e.from] && coords[e.to]);
  const outCount = {};
  const inCount = {};
  const outIdx = {};
  const inIdx = {};
  drawable.forEach((e) => {
    outCount[e.from] = (outCount[e.from] || 0) + 1;
    inCount[e.to] = (inCount[e.to] || 0) + 1;
  });
  let html = `<defs>
    <marker id="topo-arrow" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path d="M 0 1 L 9 5 L 0 9 z" fill="rgba(234,231,223,0.42)"></path></marker>
    <marker id="topo-arrow-critical" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path d="M 0 1 L 9 5 L 0 9 z" fill="#d4b475"></path></marker>
  </defs>`;
  drawable.forEach((e) => {
    const s = coords[e.from];
    const t = coords[e.to];
    const oi = outIdx[e.from] || 0;
    outIdx[e.from] = oi + 1;
    const ii = inIdx[e.to] || 0;
    inIdx[e.to] = ii + 1;
    const syBase = s.top + ((oi + 1) / (outCount[e.from] + 1)) * s.height;
    const tyBase = t.top + ((ii + 1) / (inCount[e.to] + 1)) * t.height;
    let d;
    if (t.left >= s.right - 4) {
      const sx = s.right;
      const tx = t.left;
      const dx = Math.max(36, (tx - sx) * 0.48);
      d = `M ${sx.toFixed(1)} ${syBase.toFixed(1)} C ${(sx + dx).toFixed(1)} ${syBase.toFixed(1)}, ${(
        tx - dx
      ).toFixed(1)} ${tyBase.toFixed(1)}, ${tx.toFixed(1)} ${tyBase.toFixed(1)}`;
    } else if (t.right <= s.left + 4) {
      const sx = s.left;
      const tx = t.right;
      const dx = Math.max(36, (sx - tx) * 0.48);
      d = `M ${sx.toFixed(1)} ${syBase.toFixed(1)} C ${(sx - dx).toFixed(1)} ${syBase.toFixed(1)}, ${(
        tx + dx
      ).toFixed(1)} ${tyBase.toFixed(1)}, ${tx.toFixed(1)} ${tyBase.toFixed(1)}`;
    } else {
      // Same-column dependency: loop around the left side to keep direction visible.
      const sx = s.left;
      const tx = t.left;
      const loop = 42 + (oi % 4) * 10;
      d = `M ${sx.toFixed(1)} ${syBase.toFixed(1)} C ${(sx - loop).toFixed(1)} ${syBase.toFixed(1)}, ${(
        tx - loop
      ).toFixed(1)} ${tyBase.toFixed(1)}, ${tx.toFixed(1)} ${tyBase.toFixed(1)}`;
    }
    const cls = ["topo-edge-group", `edge-${e.kind}`, e.critical ? "is-critical" : ""]
      .filter(Boolean)
      .join(" ");
    const marker = e.critical ? "url(#topo-arrow-critical)" : "url(#topo-arrow)";
    html += `<g class="${cls}" data-from="${esc(e.from)}" data-to="${esc(e.to)}" data-edge-kind="${esc(
      e.kind
    )}"><title>${esc(e.label)}</title><path class="topo-edge-hit" d="${d}"></path><path class="topo-edge-line ${
      e.critical ? "is-critical" : ""
    }" d="${d}" marker-end="${marker}"></path></g>`;
  });
  svg.innerHTML = html;
  applyTopologyFocusClasses(model, focusNode, edgeModeValue);
}

function hoverTopologyNode(nodeId) {
  const board = document.getElementById("topo-board");
  if (!board) return;
  board.classList.toggle("has-hover", Boolean(nodeId));
  const relatedNodes = new Set();
  board.querySelectorAll(".topo-edge-group").forEach((el) => {
    const from = el.getAttribute("data-from");
    const to = el.getAttribute("data-to");
    const hit = Boolean(nodeId) && (from === nodeId || to === nodeId);
    el.classList.toggle("is-hover", hit);
    if (hit) {
      relatedNodes.add(from);
      relatedNodes.add(to);
    }
  });
  board.querySelectorAll(".topo-node").forEach((el) => {
    const nid = el.getAttribute("data-topo-node");
    el.classList.toggle("is-hover", Boolean(nodeId) && nid === nodeId);
    el.classList.toggle("is-hover-related", Boolean(nodeId) && nid !== nodeId && relatedNodes.has(nid));
  });
}

function renderTopology() {
  const wrap = document.getElementById("dag-canvas-wrap");
  if (!wrap) return;
  wrap.classList.remove("arch-wrap", "phase-wrap");
  const model = deriveTopology(sessionData, executionOverview, topologyMeta);
  topologyModel = model;
  wrap.innerHTML = buildTopologyHtml(model, {
    selectedTaskId,
    selectedGroupId,
    edgeMode,
  });
  wrap.querySelectorAll(".topo-lineage").forEach((el) => {
    el.addEventListener("click", (ev) => ev.stopPropagation());
    el.addEventListener("keydown", (ev) => ev.stopPropagation());
  });
  wrap.querySelectorAll(".topo-task-chip").forEach((el) => {
    el.addEventListener("click", (ev) => {
      ev.stopPropagation();
      selectTask(el.getAttribute("data-task-id"));
    });
  });
  wrap.querySelectorAll(".topo-integ, .topo-qa").forEach((el) => {
    const tid = el.getAttribute("data-task-id");
    const nid = el.getAttribute("data-topo-node");
    el.addEventListener("click", () => selectTask(tid));
    el.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter" || ev.key === " ") {
        ev.preventDefault();
        selectTask(tid);
      }
    });
    el.addEventListener("mouseenter", () => hoverTopologyNode(nid));
    el.addEventListener("mouseleave", () => hoverTopologyNode(null));
  });
  wrap.querySelectorAll(".topo-group").forEach((el) => {
    const gid = el.getAttribute("data-group-id");
    el.addEventListener("click", () => {
      selectedGroupId = selectedGroupId === gid ? null : gid;
      renderTopology();
    });
    el.addEventListener("keydown", (ev) => {
      if (ev.target !== el) return;
      if (ev.key === "Enter" || ev.key === " ") {
        ev.preventDefault();
        selectedGroupId = selectedGroupId === gid ? null : gid;
        renderTopology();
      }
    });
    el.addEventListener("mouseenter", () => hoverTopologyNode(gid));
    el.addEventListener("mouseleave", () => hoverTopologyNode(null));
  });
  requestAnimationFrame(() => drawTopologyEdges(model, { edgeMode, selectedTaskId, selectedGroupId }));
}

function renderDagView() {
  if (!sessionData) return;
  if (dagViewMode === "architecture") {
    const legacyEdgeCtrl = typeof document !== "undefined" ? document.getElementById("dag-legacy-edge-controls") : null;
    if (legacyEdgeCtrl) legacyEdgeCtrl.classList.add("hidden");
    // 统一工作流视图（从左到右 DAG + 实时岗位工作位看板）
    if (typeof WorkflowDag !== "undefined" && topologyMeta && topologyMeta.workflow_dag) {
      if (renderUnifiedWorkflowDag()) return;
    }
    const { ui } = archPlanCurrentUi();
    if (ui.kind === "architecture") {
      if (renderArchitecture()) {
        setDagViewButtons("architecture");
        return;
      }
      // 理论上不会走到（normalizeArchitecture 已成功）；兜底回退旧拓扑。
      if (legacyEdgeCtrl) legacyEdgeCtrl.classList.remove("hidden");
      setDagViewButtons("topology");
      renderTopology();
      return;
    }
    if (ui.kind === "legacy") {
      // 旧后端（/topology 响应没有 planning 键）：与历史行为一致，静默回退旧拓扑。
      if (legacyEdgeCtrl) legacyEdgeCtrl.classList.remove("hidden");
      setDagViewButtons("architecture");
      renderTopology();
      return;
    }
    if (ui.kind === "disabled") {
      // 架构规划被关闭（dag_architect.mode=off）：回退旧拓扑，并在 DAG 区域顶部说明原因。
      if (legacyEdgeCtrl) legacyEdgeCtrl.classList.remove("hidden");
      setDagViewButtons("architecture");
      renderTopology();
      const wrap = typeof document !== "undefined" ? document.getElementById("dag-canvas-wrap") : null;
      if (wrap) wrap.innerHTML = buildArchPlanNoticeHtml(ui) + wrap.innerHTML;
      return;
    }
    // triggering / planning / auto / loading / failed：渲染规划状态占位（不渲染空图，也不再静默回退旧界面）。
    if (renderArchitecture()) {
      setDagViewButtons("architecture");
      return;
    }
    if (legacyEdgeCtrl) legacyEdgeCtrl.classList.remove("hidden");
    setDagViewButtons("architecture");
    renderTopology();
    return;
  }
  if (dagViewMode === "swimlane") {
    const legacyEdgeCtrl = typeof document !== "undefined" ? document.getElementById("dag-legacy-edge-controls") : null;
    if (legacyEdgeCtrl) legacyEdgeCtrl.classList.add("hidden");
    setDagViewButtons("swimlane");
    const { arch, ui } = archPlanCurrentUi();
    if (arch && renderPhaseSwimlane(arch, ui)) return;
    // 无模块化架构时：规划中/失败/待触发仍显示规划占位，而不是退回旧 6 角色泳道；
    // 仅旧后端（legacy）或明确关闭时回退旧版泳道。
    if (ui && ["triggering", "planning", "auto", "loading", "failed"].includes(ui.kind)) {
      if (renderArchitecture()) { setDagViewButtons("swimlane"); return; }
    }
    if (legacyEdgeCtrl) legacyEdgeCtrl.classList.remove("hidden");
    renderDag();
    return;
  }
  const legacyEdgeCtrl = typeof document !== "undefined" ? document.getElementById("dag-legacy-edge-controls") : null;
  if (legacyEdgeCtrl) legacyEdgeCtrl.classList.remove("hidden");
  setDagViewButtons("topology");
  renderTopology();
}

function redrawActiveDagEdges() {
  if (!sessionData) return;
  const wrap = typeof document !== "undefined" ? document.getElementById("dag-canvas-wrap") : null;
  if (wrap && wrap.classList.contains("wf-wrap") && typeof WorkflowDag !== "undefined") {
    if (workflowUiState.autoFit) {
      const fit = wfComputeFitZoom(wrap);
      if (Math.abs(fit - workflowUiState.zoom) > 0.001) {
        workflowUiState.zoom = fit;
        wfApplyZoom(wrap);
      }
    }
    return;
  }
  if (dagViewMode === "architecture") {
    // v6.1: 架构视图在 Studio iframe 首次渲染时仍处于 display:none（宽度 0），auto-fit 只能回落到 100%；
    // 当 iframe 可见（studio:shown / resize）时重新按当前容器宽度适配一次，避免默认画布被裁切。
    if (archViewState.autoFit && document.getElementById("arch-world")) {
      const fit = archFitZoom();
      if (Math.abs(fit - archViewState.zoom) > 0.001) { archViewState.zoom = fit; archApplyZoom(); }
    }
    return; // 架构视图用 SVG 自身 viewBox 自适应，无需重绘
  }
  if (dagViewMode === "topology") {
    if (topologyModel) {
      drawTopologyEdges(topologyModel, { edgeMode, selectedTaskId, selectedGroupId });
    }
    return;
  }
  if (dagViewMode === "swimlane" && (typeof document !== "undefined" && document.getElementById("phase-board-scroll"))) {
    return; // 四阶段泳道为 DOM 网格，无需重绘旧 SVG 边
  }
  const mainSet = new Set((sessionData.cpm && sessionData.cpm.main_path) || []);
  drawDagEdges(sessionData.edges || [], mainSet);
}

function renderDag() {
  const wrap = document.getElementById("dag-canvas-wrap");
  if (wrap) wrap.classList.remove("arch-wrap", "phase-wrap");
  const tasks = Object.values(sessionData.tasks || {});
  const edges = sessionData.edges || [];
  const mainSet = new Set((sessionData.cpm && sessionData.cpm.main_path) || []);
  const model = topologyModel || deriveTopology(sessionData, executionOverview, topologyMeta);
  topologyModel = model;

  let html = `<div class="dag-board" id="dag-board"><svg class="dag-svg" id="dag-svg"></svg><div class="dag-grid">`;
  html += `<div class="stage-hdr">负责模块<small>分工方向</small></div>`;
  for (const st of STAGES) {
    html += `<div class="stage-hdr">${esc(st.title)}<small>${esc(st.sub)}</small></div>`;
  }

  for (const role of ROLES) {
    html += `<div class="lane-hdr"><div class="lane-title-row"><span class="lane-suit" aria-hidden="true">${esc(role.suit || "◆")}</span><span>${esc(role.label)}</span></div><small>${esc(role.sub)}</small></div>`;
    for (const st of STAGES) {
      const cellTasks = tasks
        .filter((t) => t.role === role.id && t.dev_stage === st.id)
        .sort((a, b) => {
          const ga = a.gdd_ref || (a.kind === "TECH" ? "BOOTSTRAP" : "ZZ");
          const gb = b.gdd_ref || (b.kind === "TECH" ? "BOOTSTRAP" : "ZZ");
          return ga.localeCompare(gb) || a.task_id.localeCompare(b.task_id);
        });
      html += `<div class="lane-cell">`;
      for (const t of cellTasks) {
        const isSel = t.task_id === selectedTaskId;
        const isCp = mainSet.has(t.task_id);
        const cls = ["task-node", isSel ? "selected" : "", isCp ? "critical" : ""].join(" ");
        const badge = taskModuleBadge(t);
        const ownerGid = model.taskOwner[t.task_id] || null;
        const ownerGroup = ownerGid ? model.groupMap[ownerGid] : null;
        const badgeTip = ownerGroup
          ? `所属模块：${ownerGroup.module_id} ${ownerGroup.module_title}\n执行组：${ownerGroup.group_id}\n检查点：${ownerGroup.checkpoint}`
          : t.gdd_ref
          ? `所属模块：${t.gdd_ref}`
          : "未归入模块组";
        const deltaHtml = t.delta_tag ? `<span class="tag-delta tag-${esc(t.delta_tag)}">${esc(DELTA_TAG_ZH[t.delta_tag] || t.delta_tag)}</span>` : "";
        const skipHtml = t.state === "SKIPPED" ? `<span>${t.skip?.waiver ? "已跳过" : "已阻断"}</span>` : "";
        html += `
          <div class="${cls}" data-task-id="${esc(t.task_id)}" data-module="${esc(ownerGroup ? ownerGroup.module_id : t.gdd_ref || "")}">
            <div class="node-top">
              <span class="node-id-wrap">
                ${badge ? `<span class="node-group-badge" title="${esc(badgeTip)}">${esc(badge)}</span>` : ""}
                <span class="node-id">${esc(t.task_id)}</span>
              </span>
              <span class="node-pill st-${esc(t.state)}">${esc(taskStateLabel(t.state))}</span>
            </div>
            <div class="node-title" title="${esc(t.title)}">${esc(t.title)}</div>
            <div class="node-foot">
              <span>${esc(t.priority)} · 约 ${t.estimate_hours}${t.delay_hours > 0 ? `+${t.delay_hours}` : ""}h</span>
              ${deltaHtml}${skipHtml}
            </div>
          </div>`;
      }
      html += `</div>`;
    }
  }
  html += `</div></div>`;
  wrap.innerHTML = html;

  wrap.querySelectorAll(".task-node").forEach((el) => {
    el.addEventListener("click", () => selectTask(el.getAttribute("data-task-id")));
    el.addEventListener("pointermove", (ev) => {
      const rect = el.getBoundingClientRect();
      const x = ((ev.clientX - rect.left) / Math.max(1, rect.width)) * 100;
      const y = ((ev.clientY - rect.top) / Math.max(1, rect.height)) * 100;
      el.style.setProperty("--mx", `${x.toFixed(1)}%`);
      el.style.setProperty("--my", `${y.toFixed(1)}%`);
    });
  });

  requestAnimationFrame(() => drawDagEdges(edges, mainSet));
}

function drawDagEdges(edges, mainSet) {
  const board = document.getElementById("dag-board");
  const svg = document.getElementById("dag-svg");
  if (!board || !svg) return;

  const bRect = board.getBoundingClientRect();
  svg.setAttribute("width", String(board.scrollWidth));
  svg.setAttribute("height", String(board.scrollHeight));

  const nodeCoords = {};
  board.querySelectorAll(".task-node").forEach((el) => {
    const r = el.getBoundingClientRect();
    nodeCoords[el.getAttribute("data-task-id")] = {
      left: r.left - bRect.left,
      right: r.right - bRect.left,
      top: r.top - bRect.top,
      height: r.height,
    };
  });

  const filtered = edges.filter(([u, v]) => {
    if (edgeMode === "focus" && selectedTaskId) return u === selectedTaskId || v === selectedTaskId;
    if (edgeMode === "critical") return mainSet.has(u) && mainSet.has(v);
    return true;
  });

  const outCount = {};
  const outIdx = {};
  const inCount = {};
  const inIdx = {};
  for (const [u, v] of filtered) {
    outCount[u] = (outCount[u] || 0) + 1;
    inCount[v] = (inCount[v] || 0) + 1;
  }

  let pathsHtml = "";
  filtered.forEach(([u, v], idx) => {
    const a = nodeCoords[u];
    const b = nodeCoords[v];
    if (!a || !b) return;

    const oi = outIdx[u] || 0;
    outIdx[u] = oi + 1;
    const ii = inIdx[v] || 0;
    inIdx[v] = ii + 1;

    const sy = a.top + ((oi + 1) / (outCount[u] + 1)) * a.height;
    const ty = b.top + ((ii + 1) / (inCount[v] + 1)) * b.height;
    const sx = a.right;
    const tx = b.left;
    const laneOffset = ((idx % 5) - 2) * 8;
    const midX = sx + Math.max(20, (tx - sx) * 0.5) + laneOffset;
    const d = `M ${sx} ${sy} L ${midX} ${sy} L ${midX} ${ty} L ${tx} ${ty}`;
    const isCp = mainSet.has(u) && mainSet.has(v);

    pathsHtml += `
      <g class="dag-edge-group">
        <title>${esc(u)} → ${esc(v)}</title>
        <path class="dag-edge-hit" d="${d}"></path>
        <path class="dag-edge-line ${isCp ? "is-critical" : ""}" d="${d}"></path>
      </g>`;
  });
  svg.innerHTML = pathsHtml;
}

function renderGantt() {
  const box = document.getElementById("gantt-container");
  const tasks = Object.values(sessionData.tasks || {}).sort((a, b) => a.es - b.es || a.task_id.localeCompare(b.task_id));
  const maxSpan = Math.max(1, sessionData.cpm?.cp_length_hours || 1, ...tasks.map((t) => t.ef + t.slack + t.resource_wait_hours));

  let html = "";
  for (const t of tasks) {
    const leftPct = (t.es / maxSpan) * 100;
    const basePct = (t.estimate_hours / maxSpan) * 100;
    const delayPct = (t.delay_hours / maxSpan) * 100;
    const slackLeftPct = (t.ef / maxSpan) * 100;
    const slackPct = (t.slack / maxSpan) * 100;
    const waitLeftPct = Math.max(0, leftPct - (t.resource_wait_hours / maxSpan) * 100);
    const waitPct = (t.resource_wait_hours / maxSpan) * 100;
    const barCls = t.on_main_critical_path ? "gantt-bar-cp" : "gantt-bar-base";

    html += `
      <div class="gantt-row" data-task-id="${esc(t.task_id)}">
        <div class="gantt-id-cell"><strong>${esc(t.task_id)}</strong><span class="state-pill st-${esc(t.state)}">${esc(taskStateLabel(t.state))}</span></div>
        <div class="gantt-track">
          ${t.resource_wait_hours > 0 ? `<div class="gantt-wait" style="left:${waitLeftPct}%;width:${waitPct}%" title="排队等待 ${t.resource_wait_hours}h"></div>` : ""}
          <div class="gantt-bar ${barCls}" style="left:${leftPct}%;width:${basePct}%"></div>
          ${t.delay_hours > 0 ? `<div class="gantt-bar gantt-bar-delay" style="left:${leftPct + basePct}%;width:${delayPct}%"></div>` : ""}
          ${t.slack > 0 ? `<div class="gantt-slack" style="left:${slackLeftPct}%;width:${slackPct}%"></div>` : ""}
        </div>
        <div class="gantt-meta">第 ${t.es}–${t.ef}h${t.slack > 0 ? ` · 缓冲 ${t.slack}h` : ""}${t.resource_wait_hours > 0 ? ` · 等待 ${t.resource_wait_hours}h` : ""}</div>
      </div>`;
  }
  box.innerHTML = html || `<div class="empty-tip">暂无任务数据。</div>`;
  box.querySelectorAll(".gantt-row").forEach((el) => {
    el.addEventListener("click", () => selectTask(el.getAttribute("data-task-id")));
  });
}

function renderDeltaView() {
  const box = document.getElementById("delta-container");
  const hist = sessionData.delta_history || [];
  const crs = sessionData.change_requests || [];
  const tombs = sessionData.tombstones || [];

  let html = `<div style="display:flex;justify-content:flex-end;margin-bottom:8px;">
    <button type="button" class="quiet-btn btn-xs" onclick="openCrModal()">+ 提出修改 / 回流 L1</button>
  </div><div class="card-grid">`;
  if (hist.length > 0) {
    const latest = hist[hist.length - 1];
    html += `
      <div class="info-card">
        <h4>最近版本更新：${esc(latest.from_version)} → ${esc(latest.to_version)}</h4>
        <div>直接复用：<strong>${latest.reused_ids.length}</strong> 项任务</div>
        <div>需要重做：<strong>${latest.dirty_ids.length}</strong> 项任务</div>
        <div>新增：<strong>${latest.added_ids.length}</strong> | 移除：<strong>${latest.deprecated_ids.length}</strong></div>
        <div class="saved-hours">节省预计工时：<strong class="num">${latest.saved_estimate_hours} h</strong></div>
      </div>`;
  } else {
    html += `
      <div class="info-card">
        <h4>当前为首个版本</h4>
        <div style="color:var(--text-muted)">如需对局部玩法、文案或美术进行调整，可点击顶部「提出修改」发起定向改动，系统会自动复用未受影响的任务。</div>
      </div>`;
  }
  html += `
    <div class="info-card">
      <h4>修改申请 (${crs.length})</h4>
      ${crs.map((c) => `<div>• <code>${esc(c.request_id)}</code> → ${esc(c.impacted_req_ids.join("、"))}</div>`).join("") || `<div style="color:var(--text-muted)">暂无修改记录</div>`}
    </div>
    <div class="info-card">
      <h4>已移除内容 (${tombs.length})</h4>
      ${tombs.map((tb) => `<div>• <code>${esc(tb.req_id)}</code>（于 ${esc(tb.deprecated_in)} 移除）</div>`).join("") || `<div style="color:var(--text-muted)">暂无移除内容</div>`}
    </div>
  </div>`;

  const tasks = Object.values(sessionData.tasks || {});
  html += `<table class="data-table"><thead><tr><th>任务</th><th>状态</th><th>变更标记</th><th>所属版本</th></tr></thead><tbody>`;
  for (const t of tasks) {
    html += `<tr><td><strong>${esc(t.task_id)}</strong> ${esc(t.title)}</td><td>${esc(taskStateLabel(t.state))}</td><td>${esc(DELTA_TAG_ZH[t.delta_tag] || t.delta_tag || "—")}</td><td>${esc(t.produced_in_version || "—")}</td></tr>`;
  }
  html += `</tbody></table>`;
  box.innerHTML = html;
}

function getCcrUiPermissions(entry) {
  const e = entry && typeof entry === "object" ? entry : {};
  const req = e.request && typeof e.request === "object" ? e.request : {};
  const st = String(e.status || "AWAITING_DECISION");
  const envCheck = String(e.envelope_check || "");
  const isAwaiting = st === "AWAITING_DECISION";
  const isPendingG2 = st === "APPROVED_PENDING_SCENARIO_G2";
  const isL1Change = String(req.change_type || "") === "L1_CHANGE";
  return {
    status: st,
    isAwaiting,
    isPendingG2,
    isL1Change,
    canAdjudicateApprove: isAwaiting && !isL1Change,
    canReject: isAwaiting,
    canReview: isAwaiting && envCheck === "requires_independent_review",
    canWithdraw: st === "APPROVED" && !e.withdrawal,
    canOpenDeltaRfc: isAwaiting && isL1Change,
  };
}

function buildDescopingPayload({ available_hours, estimated_remaining_hours, note = "" }) {
  return {
    available_hours: Number(available_hours),
    estimated_remaining_hours: Number(estimated_remaining_hours),
    note: String(note || "").trim(),
  };
}

function formatBuildSmokeResult(res) {
  const ok = Boolean(res && res.ok === true);
  const rec = res && typeof res.record === "object" && res.record ? res.record : {};
  const resultTag = String(rec.result || res?.result || res?.status || (ok ? "PASS" : "FAIL")).toUpperCase();
  const isPass = ok && resultTag !== "FAIL" && resultTag !== "ERROR";
  const detail = String(rec.detail || res?.message || "").trim();
  return {
    ok: isPass,
    result: resultTag,
    level: isPass ? "ok" : "error",
    message: isPass
      ? `构建冒烟通过：${resultTag}`
      : `构建冒烟失败：${resultTag}${detail ? `（${detail.slice(0, 140)}）` : ""}`,
  };
}

function canRewriteScenarioInG2(owner, dispatchedMap) {
  const dispatchedCount = dispatchedMap && typeof dispatchedMap === "object" ? Object.keys(dispatchedMap).length : 0;
  return !(String(owner || "") === "execution" && dispatchedCount > 0);
}

function renderGovernanceView() {
  const box = document.getElementById("governance-container");
  if (!box || !sessionData) return;
  const ac = acceptanceContractData || {};
  const contract = ac.acceptance_contract || null;
  const basisVer = ac.basis_schema_version || executionOverview?.plan?.published_plan?.acceptance?.acceptance_basis?.schema_version || "acceptance-basis/v2";
  const g2Reapprove = Boolean(ac.g2_reapproval_required);
  const seamMap = seamReceiptsData?.receipts || executionOverview?.seam_receipts || {};
  const seamDiags = seamReceiptsData?.diagnoses || executionOverview?.seam_diagnoses || {};
  const seamEntries = Object.entries(seamMap);
  const fidelity = l3CriteriaMetaData?.fidelity_summary || ac.fidelity_summary || {};
  const changeLog = Array.isArray(l3CriteriaMetaData?.change_log) ? l3CriteriaMetaData.change_log : [];
  const l3Ccrs = Object.entries(l3CriteriaRequestsData || {});
  const descState = descopingData?.state || {};
  const descProposals = Array.isArray(descState.proposals) ? descState.proposals : [];
  const rt = runtimeStatusData || {};
  const conv = rt.rework_convergence || executionOverview?.rework_convergence || {};
  const escalations = Array.isArray(rt.escalations) ? rt.escalations : (Array.isArray(executionOverview?.escalations) ? executionOverview.escalations : []);
  const owner = getIntegrationOwner();
  const chanMode = rt.channel_mode || executionOverview?.channel_mode || "spool";

  const fmtSeamEv = (ev) => {
    if (!ev || typeof ev !== "object") return ev ? String(ev) : "";
    const parts = [];
    if (Array.isArray(ev.pending) && ev.pending.length) parts.push(`待合流符号(${ev.pending.length})：${ev.pending.slice(0, 8).join("、")}${ev.pending.length > 8 ? "…" : ""}`);
    if (Array.isArray(ev.missing_symbols) && ev.missing_symbols.length) parts.push(`缺失符号：${ev.missing_symbols.slice(0, 8).join("、")}`);
    if (Array.isArray(ev.missing_files) && ev.missing_files.length) parts.push(`缺失文件：${ev.missing_files.slice(0, 5).join("、")}`);
    if (Array.isArray(ev.failed_checks) && ev.failed_checks.length) parts.push(`失败项：${ev.failed_checks.slice(0, 5).join("；")}`);
    if (ev.reason) parts.push(String(ev.reason));
    if (ev.summary) parts.push(String(ev.summary));
    return parts.join(" · ");
  };

  // 1. 验收契约与版本基线
  const taskClauseCount = Array.isArray(contract?.task_clauses) ? contract.task_clauses.length : Object.keys(contract?.tasks || {}).length;
  const seamClauseCount = Array.isArray(contract?.seam_clauses) ? contract.seam_clauses.length : 0;
  const seamCpCount = Array.isArray(contract?.seam_checkpoints) ? contract.seam_checkpoints.length : 0;
  const isV2 = String(basisVer).includes("v2");

  const contractHtml = `
    <div style="display:flex;justify-content:flex-end;margin-bottom:8px;">
      <button type="button" class="quiet-btn btn-xs" onclick="openCrModal()">+ 提出修改 / 回流 L1</button>
    </div>
    <section class="gov-card">
      <div class="gov-card-head">
        <div>
          <h4>验收契约与版本基线</h4>
          <div class="gov-note">当前依据 <code>${esc(basisVer)}</code>${contract ? ` · 修订 r${esc(contract.contract_revision ?? 1)} · 单任务条款 ${taskClauseCount} · 接缝条款 ${seamClauseCount} · 检查点 ${seamCpCount}` : " · 尚未编译 acceptance_contract/v1"}</div>
        </div>
        <div class="gov-head-actions">
          ${isV2 ? `<span class="gov-chip">旧版 v2（新项目默认 v3）</span>` : `<span class="gov-pill is-ok">v3 已启用</span>`}
          ${g2Reapprove ? `<button type="button" class="primary-btn btn-xs" onclick="document.querySelector('[data-side=gates]')?.click()">⚠ 前往 G2 重新冻结场景</button>` : ""}
        </div>
      </div>
      ${g2Reapprove ? `<div class="gov-alert">契约升版或迁移后需要经 G2 重新审批并冻结验收场景，之后才可继续派发。</div>` : ""}
    </section>`;

  // 2. 接缝验证回执与故障归因
  const seamsHtml = `
    <section class="gov-card">
      <div class="gov-card-head">
        <div>
          <h4>接缝验证回执与故障归因 (${seamEntries.length})</h4>
          <div class="gov-note">涵盖全量接缝（<code>XINTEG-*</code>）与入口预检（<code>XINTEG-STATIC-PREVIEW</code>，未合流符号记 pending）。</div>
        </div>
      </div>
      ${
        seamEntries.length
          ? seamEntries.map(([cpId, rec]) => {
              const st = String(rec.status || rec.verdict || "PENDING").toUpperCase();
              const isFail = st === "FAILED" || st === "FAIL";
              const isPass = st === "PASS" || st === "PASSED";
              const recs = Array.isArray(rec.check_records) ? rec.check_records : [];
              const dg = seamDiags[cpId] || null;
              const culprits = Array.isArray(dg?.culprit_tasks) ? dg.culprit_tasks : [];
              const suspects = Array.isArray(dg?.suspect_tasks) ? dg.suspect_tasks : [];
              const soloPassed = Array.isArray(dg?.solo_passed_tasks) ? dg.solo_passed_tasks : [];
              const exportReqs = Array.from(new Set([...culprits, ...suspects].filter((x) => /^(SYS|NAR|ART|AUD)-/i.test(String(x)))));
              return `<div class="gov-item ${isFail ? "is-fail" : isPass ? "is-ok" : ""}">
                <div class="gov-item-head">
                  <strong><code>${esc(cpId)}</code></strong>
                  <span class="gov-pill ${isFail ? "is-fail" : isPass ? "is-ok" : ""}">${esc(st)}</span>
                  ${rec.head_tree_sha256 ? `<span class="gov-mono">tree ${esc(String(rec.head_tree_sha256).slice(0, 12))}</span>` : ""}
                  ${rec.seam_runner_code_digest ? `<span class="gov-mono">runner ${esc(String(rec.seam_runner_code_digest).slice(0, 10))}</span>` : ""}
                </div>
                ${recs.length ? `<ul class="gov-list">${recs.map((cr) => {
                  const evText = fmtSeamEv(cr.evidence);
                  return `<li><code>${esc(cr.check_id || "")}</code> · <strong>${esc(cr.result || "")}</strong>${cr.run_mode ? ` [${esc(cr.run_mode)}]` : ""}${cr.detail ? ` — ${esc(cr.detail)}` : ""}${evText ? `<div class="gov-note">${esc(evText)}</div>` : ""}</li>`;
                }).join("")}</ul>` : `<div class="gov-note">暂无检查记录明细。</div>`}
                ${dg ? `<div class="gov-subblock">
                  <div class="gov-item-head">
                    <span class="gov-subtitle">故障归因</span>
                    <span class="gov-pill">${esc(dg.attribution_confidence || "LOW")}</span>
                    ${dg.failure_category ? `<span class="gov-chip">${esc(dg.failure_category)}</span>` : ""}
                  </div>
                  <div class="gov-note">${esc(dg.reason || "")}</div>
                  ${culprits.length ? `<div class="gov-note">责任任务：<code>${esc(culprits.join("、"))}</code></div>` : ""}
                  ${suspects.length ? `<div class="gov-note">疑似集合：<code>${esc(suspects.join("、"))}</code></div>` : ""}
                  ${soloPassed.length ? `<div class="gov-note">仅单测通过（不替集成免责）：<code>${esc(soloPassed.join("、"))}</code></div>` : ""}
                  ${isFail ? `<div class="btn-row" style="margin-top:6px"><button type="button" class="quiet-btn btn-xs" onclick="exportSeamCrV2('${esc(cpId)}','${esc(exportReqs.join(","))}')">导出 change_request/v2</button></div>` : ""}
                </div>` : ""}
              </div>`;
            }).join("")
          : `<div class="gov-note">尚无接缝回执记录；当触发组在第三层总合流器合入并运行接缝检查后，结果将自动同步至此。</div>`
      }
    </section>`;

  // 3. 统一验收标准变更请求（CCR）与 L1 裁决回填
  const crsList = sessionData.change_requests || [];
  const ccrHtml = `
    <section class="gov-card">
      <div class="gov-card-head">
        <div>
          <h4>验收标准变更请求（CCR）(${l3Ccrs.length})</h4>
          <div class="gov-note">单一权威入口（<code>/execution/criteria-change-requests</code>）· 人工审批裁决与签名撤回</div>
        </div>
      </div>
      <div class="gov-chip-row" style="margin-bottom:8px">
        <span class="gov-chip">待裁决 ${Number(fidelity.pending_requests ?? l3Ccrs.filter(([, e]) => ["AWAITING_DECISION", "APPROVED_PENDING_SCENARIO_G2"].includes(String(e?.status || ""))).length)}</span>
        <span class="gov-chip">已批准 ${Number(fidelity.approved_requests ?? 0)}</span>
        <span class="gov-chip">已撤回 ${Number(fidelity.withdrawn_requests ?? 0)}</span>
        <span class="gov-chip">已驳回 ${Number(fidelity.rejected_requests ?? 0)}</span>
        <span class="gov-chip">变更记录 ${Number(fidelity.change_log_count ?? changeLog.length)}</span>
      </div>
      ${l3Ccrs.length ? l3Ccrs.map(([rid, entry]) => {
        const req = entry.request || {};
        const perms = getCcrUiPermissions(entry);
        const st = perms.status;
        const { isAwaiting, isPendingG2, isL1Change, canAdjudicateApprove, canReject, canReview, canWithdraw, canOpenDeltaRfc } = perms;
        const dec = entry.decision || null;
        const wd = entry.withdrawal || null;
        const rv = entry.review || null;
        const envCheckRaw = String(entry.envelope_check || "");
        const envCheckLabel = envCheckRaw === "policy_disabled"
          ? "未开启自动调标（需人工审批）"
          : envCheckRaw;
        return `<div class="gov-item" data-ccr-status="${esc(st)}" data-ccr-type="${esc(req.change_type || "")}">
          <div class="gov-item-head">
            <strong><code>${esc(rid)}</code> · ${esc(req.task_id || entry.group_id || "")}${req.ac_id ? ` / ${esc(req.ac_id)}` : ""}</strong>
            <span class="gov-pill ${isAwaiting || isPendingG2 ? "is-warn" : st === "APPROVED" ? "is-ok" : ""}">${esc(st)}</span>
            ${req.change_type ? `<span class="gov-chip">${esc(req.change_type)}</span>` : ""}
            ${envCheckRaw ? `<span class="gov-chip" title="${esc(envCheckRaw)}">${esc(envCheckLabel)}</span>` : ""}
          </div>
          <div class="gov-note">原因：${esc(req.reason || req.rationale || req.reproduction || "—")}${entry.group_id ? ` · 组 ${esc(entry.group_id)}` : ""}</div>
          ${req.proposed_standard ? `<div class="gov-note">提议标准：${esc(req.proposed_standard)}</div>` : ""}
          ${dec?.reason ? `<div class="gov-note">裁决备注（${esc(dec.actor || "")}）：${esc(dec.reason)}</div>` : ""}
          ${rv?.reason ? `<div class="gov-note">独立复核（${esc(rv.reviewer || "")} · ${esc(rv.decision || "")}）：${esc(rv.reason)}</div>` : ""}
          ${wd?.reason ? `<div class="gov-note">已撤回（${esc(wd.actor || "")}）：${esc(wd.reason)}</div>` : ""}
          ${isPendingG2 ? `<div class="gov-note">已批准但需经 G2 重新冻结验收场景后生效（已有批准决议，不能直接驳回）。<button type="button" class="quiet-btn btn-xs" style="margin-left:6px" onclick="document.querySelector('[data-side=gates]')?.click()">前往 G2 →</button></div>` : ""}
          ${isAwaiting ? `<div class="gov-inline-form">
            <input id="l3ccr-actor-${esc(rid)}" value="human_director" placeholder="裁决人 actor" />
            ${canAdjudicateApprove ? `<input id="l3ccr-sig-${esc(rid)}" placeholder="审批签名（批准必填）" />` : ""}
            <input id="l3ccr-reason-${esc(rid)}" placeholder="裁决理由（必填）" />
            ${canAdjudicateApprove ? `<button type="button" class="primary-btn btn-xs" onclick="actL3CriteriaChange('${esc(rid)}','adjudicate')">批准裁决</button>` : ""}
            ${canOpenDeltaRfc ? `<button type="button" class="primary-btn btn-xs" onclick="openCrModal({ trigger_source: 'l1_contradiction_ccr', use_v2: true, impacted_req_ids: ['${esc(req.source_req_id || req.task_id || "")}'], problem_statement: 'CCR ${esc(rid)}（L1_CHANGE）需要修改 L1 策划需求', requested_delta: '${esc(String(req.proposed_standard || "").replace(/'/g, ""))}' })">✦ 发起 Delta RFC 升版 L1 →</button>` : ""}
            ${canReject ? `<button type="button" class="quiet-btn btn-xs danger-outline" onclick="actL3CriteriaChange('${esc(rid)}','reject')">驳回</button>` : ""}
          </div>` : ""}
          ${canReview ? `<div class="gov-inline-form" style="margin-top:4px">
            <select id="l3ccr-role-${esc(rid)}">
              <option value="human_director">human_director</option>
              <option value="independent_qa">independent_qa</option>
            </select>
            <input id="l3ccr-evpath-${esc(rid)}" placeholder="复核证据路径（通过时必填，如 evidence/check.json）" />
            <input id="l3ccr-evsha-${esc(rid)}" placeholder="证据 sha256（通过时必填 64 位十六进制）" />
            <button type="button" class="quiet-btn btn-xs" onclick="actL3CriteriaChange('${esc(rid)}','review')">独立复核通过</button>
            <button type="button" class="quiet-btn btn-xs danger-outline" onclick="actL3CriteriaChange('${esc(rid)}','review','REJECT')">独立复核驳回</button>
          </div>` : ""}
          ${canWithdraw ? `<div class="gov-inline-form" style="margin-top:4px">
            <input id="l3ccr-actor-${esc(rid)}" value="human_director" placeholder="撤回人 actor" />
            <input id="l3ccr-sig-${esc(rid)}" placeholder="人工签名（必填）" />
            <input id="l3ccr-reason-${esc(rid)}" placeholder="撤回理由（必填）" />
            <button type="button" class="quiet-btn btn-xs danger-outline" onclick="actL3CriteriaChange('${esc(rid)}','withdraw')">人工签名撤回</button>
          </div>` : ""}
        </div>`;
      }).join("") : `<div class="gov-note">暂无验收标准变更请求（CCR）。</div>`}
      ${changeLog.length ? `<div class="gov-subblock">
        <div class="gov-subtitle">已生效验收契约变更记录 (${changeLog.length})</div>
        <ul class="gov-list">${changeLog.slice(-10).reverse().map((cl) => `<li><code>${esc(cl.kind || cl.change_type || "change")}</code> · ${esc(cl.request_id || cl.change_id || "")}${cl.actor ? ` · ${esc(cl.actor)}` : ""}${cl.reason ? ` — ${esc(cl.reason)}` : ""}</li>`).join("")}</ul>
      </div>` : ""}
      ${crsList.length ? `<div class="gov-subblock">
        <div class="gov-subtitle">记录 L1 Delta RFC 裁决结果 (${crsList.length})</div>
        ${crsList.slice(-6).reverse().map((cr) => `
          <div class="gov-inline-form" style="margin-top:4px">
            <code>${esc(cr.request_id)}</code>
            <input id="cr-out-ver-${esc(cr.request_id)}" placeholder="新版本号（批准时，如 v1.1.0）" />
            <input id="cr-out-reason-${esc(cr.request_id)}" placeholder="L1 裁决说明" />
            <button type="button" class="quiet-btn btn-xs" onclick="recordCrOutcome('${esc(cr.request_id)}','APPROVE')">记为 L1 批准</button>
            <button type="button" class="quiet-btn btn-xs danger-outline" onclick="recordCrOutcome('${esc(cr.request_id)}','REJECT')">记为 L1 驳回</button>
          </div>`).join("")}
      </div>` : ""}
    </section>`;

  // 5. 交互式减重治理（Descoping）
  const descHtml = `
    <section class="gov-card">
      <div class="gov-card-head">
        <div>
          <h4>工期减重治理 (${descProposals.length} 份提案)</h4>
          <div class="gov-note">${descopingData?.architecture_enabled ? "支持提交工期压力报告并逐项人工审批 Q3→Q2→Q1→Q0（核心任务受保护，Q0 恒须人工）。" : "该项目未启用模块化架构计划，减重提案不可用。"}</div>
        </div>
      </div>
      ${descProposals.length ? descProposals.map((p) => {
        const pid = p.proposal_id || "";
        const isPending = p.status === "pending";
        const changes = Array.isArray(p.changes) ? p.changes : [];
        return `<div class="gov-item">
          <div class="gov-item-head">
            <strong><code>${esc(pid)}</code></strong>
            <span class="gov-pill ${isPending ? "is-warn" : ""}">${esc(ARCH_PROPOSAL_STATUS_LABEL[p.status] || p.status || "")}</span>
            ${p.authorization ? `<span class="gov-chip">${esc(p.authorization)}</span>` : ""}
          </div>
          ${changes.map((c) => `<label class="gov-check-row">
            ${isPending ? `<input type="checkbox" data-desc-prop="${esc(pid)}" value="${esc(c.task_id || "")}" checked />` : ""}
            <code>${esc(c.task_id || "")}</code> ${esc(c.from_tier || "")} → ${esc(c.to_tier || "")}${c.reason ? ` · ${esc(c.reason)}` : ""}
          </label>`).join("")}
          ${isPending ? `<div class="btn-row" style="margin-top:6px">
            <button type="button" class="primary-btn btn-xs" onclick="decideDescopingProposal('${esc(pid)}', true)">批准所选减重</button>
            <button type="button" class="quiet-btn btn-xs danger-outline" onclick="decideDescopingProposal('${esc(pid)}', false)">驳回提案</button>
          </div>` : ""}
        </div>`;
      }).join("") : `<div class="gov-note">暂无减重提案。</div>`}
      ${descopingData?.architecture_enabled ? `<details class="gov-details">
        <summary>+ 提交工期压力报告并生成减重评估</summary>
        <div class="gov-inline-form">
          <input id="desc-avail-hours" type="number" min="1" step="1" placeholder="可用剩余工时（available_hours，如 16）" />
          <input id="desc-est-hours" type="number" min="0" step="1" value="${esc(String(sessionData?.cpm?.remaining_hours ?? sessionData?.cpm?.cp_length_hours ?? ""))}" placeholder="预计剩余工时（estimated_remaining_hours，必填）" />
          <input id="desc-note" placeholder="说明（可选）" />
          <button type="button" class="quiet-btn btn-xs" onclick="submitDescopingReport()">评估减重方案</button>
        </div>
      </details>` : ""}
    </section>`;

  // 6. 运行态监控、返工收敛与手工恢复
  const convGroups = conv && typeof conv.groups === "object" && conv.groups ? Object.entries(conv.groups) : [];
  const runtimeHtml = `
    <section class="gov-card">
      <div class="gov-card-head">
        <div>
          <h4>运行态、返工收敛与通道诊断</h4>
          <div class="gov-note">合流权责：<code>${esc(owner)}</code> · 协议通道：<code>${esc(chanMode)}</code> · 运行中后台作业：${(rt.active_jobs || []).length} · 累计错误：${rt.error_count || 0}</div>
        </div>
        <div class="gov-head-actions">
          <button type="button" class="quiet-btn btn-xs" onclick="triggerManualSync()">↻ 同步执行层</button>
          <button type="button" class="quiet-btn btn-xs" onclick="triggerBuildSmoke()">运行构建冒烟</button>
          ${owner !== "execution" ? `<button type="button" class="quiet-btn btn-xs" onclick="triggerLegacyQaFinal()">运行 L2 QA-FINAL</button>` : ""}
        </div>
      </div>
      ${rt.last_error ? `<div class="gov-alert">最近运行错误：${esc(humanizeErrorText(typeof rt.last_error === "string" ? rt.last_error : (rt.last_error.message || "发生未知运行错误")))}</div>` : ""}
      ${rt.qa_final_failure ? `<div class="gov-alert">最近终检失败：${esc(typeof rt.qa_final_failure === "string" ? rt.qa_final_failure : (rt.qa_final_failure.reason || rt.qa_final_failure.message || "终检未通过"))}</div>` : ""}
      ${convGroups.length ? `<div class="gov-subblock">
        <div class="gov-subtitle">返工收敛状态 (${convGroups.length} 组)</div>
        <ul class="gov-list">${convGroups.map(([gid, info]) => `<li><code>${esc(gid)}</code> · 返工 ${info.rounds ?? info.rework_rounds ?? 0} 轮${info.stopped ? ` · <strong style="color:var(--danger)">已停机（${esc(info.stop_reason || "达上限")}）</strong>` : ""}</li>`).join("")}</ul>
      </div>` : ""}
      ${escalations.length ? `<div class="gov-subblock">
        <div class="gov-subtitle">最近升级记录 (${escalations.length})</div>
        <ul class="gov-list">${escalations.slice(-5).reverse().map((e) => `<li><code>${esc(e.group_id || e.task_id || "")}</code> · ${esc(e.reason || e.kind || "需人工复核")}</li>`).join("")}</ul>
      </div>` : ""}
    </section>`;

  box.innerHTML = contractHtml + seamsHtml + ccrHtml + descHtml + runtimeHtml;
}

function renderInternalsView() {
  const box = document.getElementById("internals-container");
  const tasks = Object.values(sessionData.tasks || {});
  const runningByRole = {};
  for (const t of tasks) {
    if (t.state === "RUNNING") runningByRole[t.role] = (runningByRole[t.role] || 0) + 1;
  }

  let html = `<div class="info-card" style="margin-bottom:10px">
    <h4>项目级状态机 (§3.2)</h4>
    <div class="fsm-strip">`;
  for (const st of PROJECT_STATES) {
    html += `<div class="fsm-node ${sessionData.project_state === st ? "active" : ""}">${esc(st)}</div>`;
  }
  html += `</div></div>`;

  html += `<div class="card-grid">`;
  html += `<div class="info-card"><h4>工种并发槽占用</h4>`;
  for (const r of ROLES) {
    const cap = concurrencyMap[r.id] || 1;
    const used = runningByRole[r.id] || 0;
    html += `<div class="slot-row"><span>${esc(r.suit || "◆")} ${esc(r.label)}</span><strong>${used} / ${cap}</strong></div>`;
  }
  html += `</div>`;

  const commits = [...(sessionData.git_commits || [])].reverse().slice(0, 12);
  html += `<div class="info-card"><h4>沙箱 Git 审计提交 (${sessionData.git_sync_pending ? "待同步" : "已同步"})</h4>`;
  html += commits.map((c) => `<div style="margin:3px 0"><code>${esc(c.commit_hash)}</code> ${esc(c.message)}</div>`).join("") || "暂无提交";
  html += `</div></div>`;

  const recentEvents = [...sseEvents].reverse().slice(0, 25);
  html += `<div class="info-card"><h4>实时 SSE 审计事件流 (最新 ${recentEvents.length} 条)</h4>
    <table class="data-table"><thead><tr><th>Seq</th><th>事件类型</th><th>任务</th><th>时间</th></tr></thead><tbody>`;
  for (const ev of recentEvents) {
    html += `<tr><td>#${ev.seq}</td><td><code>${esc(ev.event_type)}</code></td><td>${esc(ev.task_id || "-")}</td><td>${esc(ev.occurred_at)}</td></tr>`;
  }
  html += `</tbody></table></div>`;
  box.innerHTML = html;
}

function renderSideGates() {
  const box = document.getElementById("gates-todo-box");
  let html = "";
  const qaSummary = resolveQaSummary(qaEvidence);
  let qaSummaryRendered = false;
  const owner = getIntegrationOwner();
  const chanMode = runtimeStatusData?.channel_mode || executionOverview?.channel_mode || "spool";

  if (sessionData.project_state === "AWAITING_TECH_CONFIRM") {
    const tp = sessionData.tech_profile || {};
    const curPlugin = tp.engine_plugin_id || "";
    const pluginsList = enginePluginsMeta.length
      ? enginePluginsMeta
      : [{ plugin_id: "web-canvas-ts", manifest: { name: "Web HTML5 / TypeScript (内置)", default_platform: "web", default_language: "typescript", default_render: "canvas2d" } }];
    const emptyOpt = !curPlugin ? `<option value="" selected disabled>请显式选择游戏引擎插件…</option>` : "";
    const pluginOpts = emptyOpt + pluginsList
      .map(
        (p) =>
          `<option value="${esc(p.plugin_id)}" ${p.plugin_id === curPlugin ? "selected" : ""}>${esc(p.manifest?.name || p.plugin_id)}</option>`
      )
      .join("");
    html += `
      <div class="gate-card">
        <h4>G1 · 游戏引擎与技术方案确认</h4>
        <div class="form-row">
          <label>游戏引擎插件</label>
          <select id="g1-engine-plugin" onchange="onG1PluginChange(this.value)">${pluginOpts}</select>
        </div>
        <div class="form-row"><label>目标平台 / 语言 / 渲染方式</label>
          <input id="g1-platform" value="${esc(tp.platform || "")}" placeholder="如 web / desktop" />
          <input id="g1-lang" value="${esc(tp.language || "")}" placeholder="如 typescript / gdscript" />
          <input id="g1-render" value="${esc(tp.render || "")}" placeholder="如 canvas2d / godot2d" />
        </div>
        <div class="btn-row">
          <button class="primary-btn" onclick="submitG1()">✦ 确认方案并启动编排</button>
        </div>
      </div>`;
  }

  // G2 · 正式验收场景审批与冻结（Formal 模式首次派发 / v2->v3 迁移 / CCR 场景重冻结）
  if (hasPendingG2ScenarioApproval()) {
    const pend = pendingScenarioApproval && pendingScenarioApproval.project_id === currentProjectId ? pendingScenarioApproval : null;
    const scFiles = pend?.scenario_files ? Object.entries(pend.scenario_files) : [];
    const manifestSha = pend?.manifest_sha256 || "";
    const blockers = normalizeDispatchBlockers(pend?.dispatch_blockers, pend?.scenario_authoring_errors);
    const activeJobForProj = activeControlJob && activeControlJob.project_id === currentProjectId ? activeControlJob : null;
    const jobBusy = Boolean(prepareG2Busy || activeJobForProj);
    html += `
      <div class="gate-card">
        <h4>G2 · 验收场景审批与冻结</h4>
        <div style="color:var(--text-sub)">${acceptanceContractData?.g2_reapproval_required ? "契约已升版/迁移，需重新确认并冻结当前验收场景后才可派发。" : "正式派发前需人类导演确认并冻结已编写的验收场景文件。"}</div>
        ${activeJobForProj ? `<div class="gov-note" style="margin-top:4px">后台任务运行中：<code>${esc(activeJobForProj.action)}</code>（${esc(String(activeJobForProj.job_id || "").slice(0, 8))}…），完成后会自动更新状态。</div>` : ""}
        ${manifestSha ? `<div class="gov-note" style="margin-top:4px">场景清单摘要：<code title="${esc(manifestSha)}">${esc(manifestSha.slice(0, 16))}…</code>（${scFiles.length} 份文件）</div>` : ""}
        ${scFiles.length ? `<ul class="gov-list">${scFiles.slice(0, 8).map(([fp, sha]) => `<li><code>${esc(fp)}</code> · ${esc(String(sha).slice(0, 10))}</li>`).join("")}${scFiles.length > 8 ? `<li>…共 ${scFiles.length} 份</li>` : ""}</ul>` : ""}
        ${blockers.length ? `<div class="gov-alert"><strong>当前派发阻断（${blockers.length}）：</strong><ul class="gov-list" style="margin-top:4px">${blockers.map((b) => `<li>${esc(b)}</li>`).join("")}</ul></div>` : ""}
        <div class="form-row"><label>批准人（actor）</label><input id="g2-sc-actor" value="human_director" /></div>
        <div class="form-row"><label>审批备注</label><input id="g2-sc-note" placeholder="已核对场景覆盖核心玩法与终局判定" /></div>
        <div class="btn-row">
          ${manifestSha
            ? `<button class="primary-btn" onclick="submitG2ApproveScenarios('${esc(manifestSha)}')" ${jobBusy ? "disabled" : ""}>✦ 批准并冻结验收场景</button>`
            : `<button class="primary-btn" onclick="prepareG2Scenarios()" ${jobBusy ? "disabled" : ""}>${jobBusy ? "后台场景编写中，请稍候…" : "准备待审批场景清单"}</button>`}
          <button type="button" class="quiet-btn" onclick="togglePendingScenarioPreview()">${pendingScenarioPreviewState.open && pendingScenarioPreviewState.projectId === currentProjectId ? "收起场景正文" : "👁 预览场景正文"}</button>
        </div>
        ${renderPendingScenarioPreviewHtml()}
      </div>`;
  }

  // 待接收 / 待激活的第三层 E8 交付包（仅 legacy integration_owner=orchestrator 显示操作按钮）
  const dispatchedMap = executionOverview?.dispatched || {};
  const pendingDeliveries = executionOverview?.pending_deliveries || [];
  if (owner !== "execution") {
    for (const gid of pendingDeliveries) {
      html += `
        <div class="gate-card">
          <h4>E8 交付待独立验收 · ${esc(gid)}</h4>
          <div style="color:var(--text-sub)">第三层已完成该组产物打包交付，点击下方运行 L1 + 场景回放 + L2 独立 QA 验收。</div>
          <div class="btn-row">
            <button class="primary-btn btn-xs" onclick="receiveE8Group('${esc(gid)}')">运行独立验收</button>
          </div>
        </div>`;
    }
    for (const [gid, rec] of Object.entries(dispatchedMap)) {
      if (rec.status === "TECH_ACCEPTED") {
        html += `
          <div class="gate-card">
            <h4>里程碑待批准合入主分支 · ${esc(gid)}</h4>
            <div style="color:var(--ok)">独立验收已通过，批准后将激活该里程碑并解锁下游制作组。</div>
            <div class="btn-row">
              <button class="primary-btn btn-xs" onclick="activateMilestoneGroup('${esc(gid)}')">批准合入并解锁下游</button>
            </div>
          </div>`;
      }
    }
  } else if (pendingDeliveries.length) {
    html += `<div class="gate-card">
      <h4>总合流交由第三层总合流器</h4>
      <div style="color:var(--text-sub)">当前 <code>integration_owner=execution</code>，组包验证与合入在第三层总合流器完成（${esc(pendingDeliveries.join("、"))}）。</div>
      ${IN_STUDIO ? `<div class="btn-row"><button class="quiet-btn btn-xs" onclick="notifyStudio('studio:switch-layer', { layer: 'execution', project_id: currentProjectId })">前往第三层总合流 →</button></div>` : ""}
    </div>`;
  }

  // 治理待办汇总入口（CCR / L3 签名 CCR / 减重提案 / 失败接缝）
  const govP = countGovernancePending();
  if (govP.total > 0) {
    const bits = [];
    if (govP.pendingL3Ccrs) bits.push(`待裁决 CCR ${govP.pendingL3Ccrs} 条`);
    if (govP.pendingDesc) bits.push(`减重提案 ${govP.pendingDesc} 条`);
    if (govP.failedSeams) bits.push(`失败接缝 ${govP.failedSeams} 项`);
    html += `<div class="gate-card">
      <h4>契约与治理待办 (${govP.total})</h4>
      <div style="color:var(--text-sub)">${esc(bits.join(" · "))}</div>
      <div class="btn-row">
        <button class="primary-btn btn-xs" onclick="document.querySelector('[data-tab=governance]')?.click()">打开「契约与治理」面板 →</button>
      </div>
    </div>`;
  }

  if (sessionData.project_state === "AWAITING_RELEASE") {
    const manuals = sessionData.manual_required_items || [];
    const waived = sessionData.cpm?.waived_tasks || [];
    const warns = sessionData.warnings || [];
    const spoolBlocked = owner === "execution" && chanMode === "spool";
    const nonRealWarning = qaSummary
      ? qaSummary.isReal
        ? ""
        : `<div class="qa-g4-warning" data-non-real="1">⚠ 最近 QA-FINAL 不是真实验收（模式：${esc(
            qaSummary.verificationMode === "real" ? "real" : qaSummary.verificationMode === "mock" ? "mock" : "缺失"
          )}，build_smoke：${esc(qaSummary.buildSmokeResult)}${
            qaSummary.blockingReasons.length ? `，阻塞项 ${qaSummary.blockingReasons.length} 条` : ""
          }）。此时封版只代表「流程走完」，不代表真实产出已验证，请谨慎确认。</div>`
      : `<div class="qa-g4-warning" data-non-real="1">⚠ 未找到 QA-FINAL 验收报告，无法确认真实验收状态，请先运行验收再封版。</div>`;
    html += qaSummaryHtml(qaSummary);
    qaSummaryRendered = true;
    html += `
      <div class="gate-card">
        <h4>G4 · 最终发布确认</h4>
        ${nonRealWarning}
        ${spoolBlocked ? `<div class="gov-alert">当前为 <code>integration_owner=execution</code> + <code>spool</code> 模式，G4 终验签收与打回请在第三层「总工程进度」直接操作。</div>` : ""}
        <div>人工核查项：${manuals.length ? manuals.map(esc).join("；") : "无"}</div>
        <div>已跳过任务：${waived.length ? waived.map(esc).join("、") : "无"}</div>
        <div>待关注提示：${warns.length} 条</div>
        <div class="form-row"><label>批准人 / 签收人（actor）</label><input id="g4-actor" value="human_director" /></div>
        <div class="form-row"><label>审计编号（audit_id，留空自动生成）</label><input id="g4-audit-id" placeholder="如 g4-release-20261223" /></div>
        <div class="form-row"><label>备注或退回说明</label><input id="g4-note" placeholder="签收或退回原因" /></div>
        <div class="form-row"><label>如需退回修改，填写任务编号（逗号分隔）</label><input id="g4-reject-ids" placeholder="如 SYS-002" /></div>
        <div class="btn-row">
          ${spoolBlocked && IN_STUDIO
            ? `<button class="primary-btn" onclick="notifyStudio('studio:switch-layer', { layer: 'execution', project_id: currentProjectId })">前往第三层执行总验收 →</button>`
            : `<button class="primary-btn" onclick="submitG4('sign_release')" ${spoolBlocked ? "disabled" : ""}>确认发布封版</button>
               <button class="btn btn-warn" onclick="submitG4('reject_tasks')" ${spoolBlocked ? "disabled" : ""}>退回指定任务</button>`}
        </div>
      </div>`;
  } else if (sessionData.project_state === "RELEASED") {
    html += qaSummaryHtml(qaSummary);
    qaSummaryRendered = true;
    html += `<div class="gate-card">
      <h4>${esc(projectStateLabel("RELEASED", qaSummary))}</h4>
      <div class="qa-summary-row"><span>发布语义</span><strong class="${qaSummary && qaSummary.isReal ? "qa-real" : "qa-warn"}">${
        qaSummary && qaSummary.isReal
          ? "已通过真实 QA-FINAL 验收，可视为真实发布"
          : "流程已完成，但验收非真实/记录缺失，请按「未经验收的完成」理解"
      }</strong></div>
    </div>`;
  }

  // 非封版阶段（制作中 / 待确认方案 / 已暂停等）也要能看到最近一次 QA-FINAL 验收摘要：
  // 它是判断「已完成是否等于真实发布」的唯一依据，不能只藏在 G4 面板里。
  if (qaSummary && !qaSummaryRendered) {
    html += `<div class="qa-history-note">当前项目尚未进入 G4 封版阶段，以下为最近一次 QA-FINAL 验收摘要（历史记录）。</div>`;
    html += qaSummaryHtml(qaSummary);
  }

  const waiting = Object.values(sessionData.tasks || {}).filter((t) => t.state === "WAITING_DECISION");
  for (const t of waiting) {
    const suspects = Array.isArray(t.suspect_upstream_ids) ? t.suspect_upstream_ids : [];
    const canBounceUpstream =
      t.kind === "INTEG" || t.kind === "QA_FINAL" || suspects.length > 0;
    const defaultUpstreams = suspects.length
      ? suspects
      : (t.depends_on || []).filter((d) => d.startsWith("SYS-") || d.startsWith("TECH-"));

    html += `<div class="gate-card">
      <h4>${t.decision_kind === "REQUIREMENT_DEFECT" ? "需求调整确认" : "任务异常处理"} · ${esc(t.task_id)}</h4>
      <div>触发原因：<strong>${esc(DECISION_KIND_ZH[t.decision_kind] || t.decision_kind || "需要确认")}</strong></div>
      ${suspects.length ? `<div style="margin-top:4px;color:var(--warn)">疑似受上游影响：<code>${esc(suspects.join("、"))}</code></div>` : ""}
      <div class="form-row"><label>处理说明或修改建议</label><input id="gate-note-${esc(t.task_id)}" placeholder="填写补充说明或指导意见" /></div>`;

    if (canBounceUpstream && t.decision_kind !== "REQUIREMENT_DEFECT") {
      html += `<div class="form-row"><label>需返工的上游任务（逗号分隔）</label><input id="gate-upstream-${esc(t.task_id)}" value="${esc(defaultUpstreams.join(", "))}" placeholder="如 SYS-001" /></div>`;
    }

    html += `<div class="btn-row">`;

    if (t.decision_kind === "REQUIREMENT_DEFECT") {
      html += `
        <button class="btn btn-purple btn-sm" onclick="openCrModal({ trigger_source: 'verification_escalation', use_v2: true, impacted_req_ids: ['${esc(t.req_id || t.task_id)}'], problem_statement: '任务 ${esc(t.task_id)} 验收触发需求缺陷（REQUIREMENT_DEFECT）', requested_delta: document.getElementById('gate-note-${esc(t.task_id)}')?.value || '' })">✦ 发起需求变更并回流 L1</button>
        <button class="btn btn-secondary btn-sm" onclick="submitG3('${esc(t.task_id)}','submit_cr')">仅导出 G3 记录</button>
        <button class="btn btn-secondary btn-sm" onclick="submitG3('${esc(t.task_id)}','reject_defect')">维持原需求重做</button>`;
    } else if (t.decision_kind === "SPOT_CHECK") {
      html += `
        <button class="btn btn-emerald btn-sm" onclick="submitG2('${esc(t.task_id)}','approve')">确认通过</button>
        <button class="btn btn-danger btn-sm" onclick="submitG2('${esc(t.task_id)}','reject')">退回重做</button>`;
    } else if (t.decision_kind === "SCENARIO_DISPUTE") {
      if (canRewriteScenarioInG2(owner, dispatchedMap)) {
        html += `
          <button class="btn btn-primary btn-sm" onclick="submitG2('${esc(t.task_id)}','rewrite_scenario')">调整验收标准</button>
          <button class="btn btn-warn btn-sm" onclick="submitG2('${esc(t.task_id)}','reject_dispute')">按原标准重做</button>`;
      } else {
        html += `
          <div class="gov-note" style="width:100%;margin-bottom:4px;">正式执行批次已冻结场景，后端禁止中途原地重写（ERR_ACCEPTANCE_BATCH_ACTIVE）；请按原标准重做或发起新版本需求变更。</div>
          <button class="btn btn-warn btn-sm" onclick="submitG2('${esc(t.task_id)}','reject_dispute')">按原标准重做</button>
          <button class="btn btn-purple btn-sm" onclick="openCrModal({ trigger_source: 'verification_escalation', use_v2: true, impacted_req_ids: ['${esc(t.req_id || t.task_id)}'], problem_statement: '任务 ${esc(t.task_id)} 存在场景争议，需通过新 spec_version 重新冻结验收场景', requested_delta: document.getElementById('gate-note-${esc(t.task_id)}')?.value || '' })">发起新版本变更 →</button>`;
      }
    } else {
      html += `
        <button class="btn btn-primary btn-sm" onclick="submitG2('${esc(t.task_id)}','retry_with_guidance')">补充意见并重做</button>
        <button class="btn btn-warn btn-sm" onclick="submitG2('${esc(t.task_id)}','skip_with_waiver')">跳过并继续</button>
        <button class="btn btn-danger btn-sm" onclick="submitG2('${esc(t.task_id)}','skip_and_block')">跳过并暂停后续</button>`;
    }

    if (canBounceUpstream && t.decision_kind !== "REQUIREMENT_DEFECT") {
      html += `<button class="btn btn-warn btn-sm" onclick="submitG2Upstream('${esc(t.task_id)}')">退回上游重做</button>`;
    }
    html += `</div></div>`;
  }

  const skipped = Object.values(sessionData.tasks || {}).filter((t) => t.state === "SKIPPED");
  for (const t of skipped) {
    html += `<div class="gate-card">
      <h4>已跳过 · ${esc(t.task_id)}（${t.skip?.waiver ? "继续推进" : "暂停后续"}）</h4>
      <button class="btn btn-secondary btn-sm" onclick="submitG2('${esc(t.task_id)}','undo_skip')">恢复任务</button>
    </div>`;
  }

  // 第三层执行产出 · 待人工裁决/审核/重试耗尽卡片（单一聚合 helper，与 KPI/L2 行动条/L3 徽章同源）
  html += buildL3AttentionCardsHtml(l3LiveSnapshot);

  if (!html) {
    html = `<div style="color:var(--text-muted)">当前没有需要你确认的事项。</div>`;
  }
  box.innerHTML = html;
}

function _l2ArtifactUrl(projectId, groupId, taskId, relPath, version) {
  const qs = new URLSearchParams({ group_id: groupId, task_id: taskId, path: relPath });
  if (version != null) qs.set("version", String(version));
  return `/execution/api/projects/${encodeURIComponent(projectId)}/execution/artifact-file?${qs.toString()}`;
}

const L3_TASK_STATE_ZH = {
  QUEUED: "待开始",
  READY: "可开始",
  WAITING_DEPS: "等待前置",
  PENDING: "待开始",
  EXECUTING: "制作中",
  CLAIMED: "已认领",
  SUBMITTED: "已提交",
  SCREENING: "审核中",
  SCREEN_REJECTED: "待修正",
  PENDING_GOD: "待你审核",
  APPROVED: "已通过",
  REJECTED_BY_GOD: "已退回",
  BLOCKED: "等待前置",
  FROZEN: "已暂停",
  WAITING_DISPOSITION: "待人工处置",
  ABANDONED: "已放弃",
};

function _extractL3CheckFailureSummary(c) {
  if (!c || typeof c !== "object") return "";
  const ev = c.evidence && typeof c.evidence === "object" ? c.evidence : {};
  const sysReplay = ev.details && typeof ev.details === "object" && ev.details.sys_replay && typeof ev.details.sys_replay === "object"
    ? ev.details.sys_replay
    : (Array.isArray(ev.per_scenario_results) ? ev : null);
  const perScen = Array.isArray(sysReplay?.per_scenario_results) ? sysReplay.per_scenario_results : [];
  if (perScen.length > 0) {
    const failed = perScen.filter((r) => r && r.passed === false);
    if (failed.length > 0) {
      const ids = failed.map((r) => String(r.scenario_id || r.id || "未知场景").trim());
      const firstErrs = Array.isArray(failed[0].errors) ? failed[0].errors.filter(Boolean) : [];
      const firstReason = String(firstErrs[0] || failed[0].reason || failed[0].error || "").trim();
      return `${perScen.length} 条验收场景中 ${failed.length} 条未通过：${ids.join("、")}${firstReason ? `（${firstReason.slice(0, 120)}）` : ""}`;
    }
  }
  const rawDetail = String(c.detail || c.message || "").trim();
  const isBoilerplate = !rawDetail || /^(共享编排\s*L1\s*确定性检查|L1\s*确定性检查)([（(][^）)]*[）)])?$/.test(rawDetail);
  if (isBoilerplate) {
    for (const key of ["failed_checks", "violations", "errors", "manual_required", "sub_reasons"]) {
      const arr = ev[key];
      if (Array.isArray(arr) && arr.length > 0) {
        const first = typeof arr[0] === "string"
          ? arr[0]
          : (arr[0]?.reason || arr[0]?.message || arr[0]?.detail || "");
        if (String(first || "").trim()) return String(first).trim().slice(0, 220);
      }
    }
  }
  return rawDetail.slice(0, 220);
}

function buildL3TaskLiveSummaryHtml(l3Item, groupId) {
  const gid = String(groupId || "").trim();
  const actionBtn = gid
    ? `<button type="button" class="quiet-btn btn-xs" data-l3-goto-group="${esc(gid)}" onclick="gotoL3Group('${esc(gid)}')">前往 03 处理此组 →</button>`
    : "";
  if (!l3Item || typeof l3Item !== "object") {
    return `<div class="detail-section" data-l3-live-summary="1" style="grid-column:1 / -1;">
      <h4>执行层实时状态</h4>
      <div style="font-size:12px;color:var(--text-muted);">尚未获取到该任务在执行层的实时状态。</div>
      ${actionBtn ? `<div style="margin-top:8px;">${actionBtn}</div>` : ""}
    </div>`;
  }
  const state = String(l3Item.state || "");
  const stateZh = L3_TASK_STATE_ZH[state] || state || "未知";
  const retryCnt = Number(l3Item.autorun_retry_count || 0);
  const maxRetries = l3LiveSnapshot?.autorun_max_item_retries ?? 3;
  const exhausted = isL3RetryExhaustedItem({ ...l3Item, task_id: l3Item.task_id || selectedTaskId || "" }, maxRetries);
  const checks = Array.isArray(l3Item.artifact?.checks) ? l3Item.artifact.checks : [];
  const failedChecks = checks.filter((c) => c && String(c.result || "").toUpperCase() === "FAIL").slice(0, 3);
  const lastAiErr = l3Item.last_ai_error && typeof l3Item.last_ai_error === "object" ? l3Item.last_ai_error : null;
  const block = l3Item.blocking && typeof l3Item.blocking === "object" && !l3Item.blocking.resolved_at ? l3Item.blocking : null;
  return `<div class="detail-section" data-l3-live-summary="1" data-l3-state="${esc(state)}" data-route-count="${exhausted ? "retry-exhausted" : "normal"}" style="grid-column:1 / -1;">
    <h4>执行层实时状态</h4>
    <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
      <span class="state-pill st-${esc(state)}">${esc(stateZh)}${state ? `（${esc(state)}）` : ""}</span>
      ${retryCnt > 0 ? `<span style="font-size:11.5px;color:var(--warn);">自动重试计数：${retryCnt} 次</span>` : ""}
      ${exhausted ? `<span style="font-size:11.5px;color:#ffb4a4;">自动重试已耗尽，等待人工处理</span>` : ""}
    </div>
    ${block?.reason ? `<div style="margin-top:6px;font-size:12px;color:#ffd3c9;">${esc(block.reason)}</div>` : ""}
    ${failedChecks.length ? `<div style="margin-top:6px;font-size:12px;color:var(--text-sub);">
      <strong>最近失败检查（前 3 条）：</strong>
      <ul style="margin:4px 0 0 18px;padding:0;line-height:1.5;">
        ${failedChecks.map((c) => `<li><strong>${esc(c.check_id || "CHECK")}</strong>：${esc(_extractL3CheckFailureSummary(c))}</li>`).join("")}
      </ul>
    </div>` : ""}
    ${lastAiErr ? `<div class="exec-banner-warn" style="margin-top:6px;">最近 AI 调用异常：${esc(humanizeErrorText(`[${lastAiErr.error_code || lastAiErr.code || "AI_ERROR"}] ${lastAiErr.message || lastAiErr.detail || ""}`))}</div>` : ""}
    ${actionBtn ? `<div style="margin-top:8px;">${actionBtn}</div>` : ""}
  </div>`;
}

function renderTaskDetail() {
  const box = document.getElementById("task-detail-box");
  if (!selectedTaskId || !sessionData.tasks[selectedTaskId]) {
    box.innerHTML = `<div style="color:var(--text-muted);font-size:12.5px;">点击上方流程图中的任意任务或模块，即可在此查看它的美术图片 / 音频试听 / 状态与简明信息。</div>`;
    return;
  }
  const t = sessionData.tasks[selectedTaskId];
  const det = selectedTaskDetail || {};
  const model = topologyModel || deriveTopology(sessionData, executionOverview, topologyMeta);
  const ownerGid = model.taskOwner[selectedTaskId] || null;
  const ownerGroup = ownerGid ? model.groupMap[ownerGid] : null;
  const upstream = (t.depends_on || []).length
    ? t.depends_on
    : (sessionData.edges || []).filter(([u, v]) => v === selectedTaskId).map(([u]) => u);
  const downstream = (sessionData.edges || []).filter(([u, v]) => u === selectedTaskId).map(([, v]) => v);
  const depLink = (id) => `<button type="button" class="dep-link" data-task-id="${esc(id)}" title="点击查看 ${esc(id)}">${esc(id)}</button>`;

  // 从 L3 实时快照提取该任务真实产出的图片 / 音频 / HTML 画面
  const l3Item = ownerGid ? l3LiveSnapshot?.groups?.[ownerGid]?.items?.[selectedTaskId] : null;
  const _l3ArtKey = `${currentProjectId}:${selectedTaskId}:${l3Item?.state || ""}`;
  let l3Art = l3Item?.artifact || null;
  if (!l3Art && l3Item && _l3TaskArtifactCache.has(_l3ArtKey)) {
    l3Art = _l3TaskArtifactCache.get(_l3ArtKey);
    if (l3Art) l3Item.artifact = l3Art;
  } else if (!l3Art && l3Item && !Array.isArray(l3Item?.artifact?.files)) {
    const stUpper = String(l3Item.state || "").toUpperCase();
    if (stUpper && stUpper !== "READY" && stUpper !== "WAITING_DEPS" && stUpper !== "PENDING" && stUpper !== "EXECUTING") {
      _hydrateL3ItemArtifact(currentProjectId, ownerGid, selectedTaskId, l3Item.state);
    }
  }
  const l3Files = Array.isArray(l3Art?.files) ? l3Art.files : [];
  const imgFiles = l3Files.filter((f) => /\.(svg|png|jpe?g|webp|gif)$/i.test(String(f.path || "")));
  const audioFiles = l3Files.filter((f) => /\.(wav|mp3|ogg|flac|m4a)$/i.test(String(f.path || "")));
  const otherFiles = l3Files.filter((f) => !/\.(svg|png|jpe?g|webp|gif|wav|mp3|ogg|flac|m4a)$/i.test(String(f.path || "")));
  const l3LiveHtml = buildL3TaskLiveSummaryHtml(l3Item, ownerGid);

  let mediaHtml = "";
  if (l3Art && (imgFiles.length || audioFiles.length)) {
    const imgGrid = imgFiles.length
      ? `<div class="l2-media-grid">${imgFiles.map((f) => {
          const url = _l2ArtifactUrl(currentProjectId, ownerGid, selectedTaskId, f.path, l3Art.version);
          const name = String(f.path || "").split("/").pop();
          return `<a class="l2-media-card" href="${esc(url)}" target="_blank" rel="noopener" title="点击放大查看 ${esc(f.path)}">
            <img src="${esc(url)}" alt="${esc(name)}" loading="lazy" />
            <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${esc(name)}</span>
          </a>`;
        }).join("")}</div>`
      : "";
    const audioList = audioFiles.length
      ? `<div style="display:flex;flex-direction:column;gap:8px;margin-top:8px;">${audioFiles.map((f) => {
          const url = _l2ArtifactUrl(currentProjectId, ownerGid, selectedTaskId, f.path, l3Art.version);
          const name = String(f.path || "").split("/").pop();
          return `<div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;background:#101216;padding:6px 10px;border-radius:8px;border:1px solid rgba(255,255,255,0.08);">
            <span style="font-size:12px;color:var(--text);">♪ ${esc(name)}</span>
            <audio controls preload="metadata" src="${esc(url)}" style="height:32px;flex:1;min-width:200px;"></audio>
          </div>`;
        }).join("")}</div>`
      : "";
    mediaHtml = `<div class="detail-section" style="grid-column:1 / -1;">
      <h4>实物预览（图 ${imgFiles.length} · 音 ${audioFiles.length}）</h4>
      ${imgGrid}${audioList}
    </div>`;
  } else {
    const isMedia = ["art", "audio"].includes(String(t.role || "").toLowerCase());
    const hydrating = _l3TaskArtifactInFlight.has(_l3ArtKey);
    mediaHtml = `<div class="detail-section">
      <h4>实物预览</h4>
      <div style="color:var(--text-muted);font-size:12px;">${hydrating ? "正在读取产出预览…" : (isMedia ? "该美术/音频任务尚未产出可预览文件，产出后会直接在这里看图听音。" : "暂无可视图片或音频文件（代码/数据见下方折叠详情）。")}</div>
      ${IN_STUDIO ? `<div style="margin-top:8px;"><button type="button" class="quiet-btn btn-xs" onclick="notifyStudio('studio:switch-layer', { layer: 'execution', project_id: currentProjectId })">去执行层看大屏与全部产出 →</button></div>` : ""}
    </div>`;
  }

  const headHtml = `<div class="detail-section">
    <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:6px;">
      <strong style="font-size:13.5px;color:var(--text);">${esc(t.title)}</strong>
      <span class="state-pill st-${esc(t.state)}">${esc(taskStateLabel(t.state))}</span>
    </div>
    <div style="font-size:12px;color:var(--text-muted);display:flex;gap:12px;flex-wrap:wrap;">
      <span>分工：${esc(ROLE_LABEL_ZH[t.role] || t.role)}</span>
      ${ownerGroup ? `<span>所属模块：${esc(ownerGroup.module_title || ownerGroup.group_id)}（${ownerGroup.done_count}/${ownerGroup.task_count}）</span>` : ""}
      ${t.attempts_failed > 0 ? `<span style="color:var(--warn)">已重试 ${t.attempts_failed} 次</span>` : ""}
    </div>
    ${otherFiles.length ? `<div style="margin-top:8px;font-size:11.5px;color:var(--text-muted);">已产出文件：${otherFiles.length} 个（${esc(otherFiles.slice(0, 3).map((f) => String(f.path || "").split("/").pop()).join("、"))}${otherFiles.length > 3 ? "…" : ""}）</div>` : ""}
  </div>`;

  const techDetailsHtml = `<details style="grid-column:1 / -1;font-size:11.5px;color:var(--text-muted);padding-top:4px;">
    <summary style="cursor:pointer;">展开工程详情与依赖（${esc(t.task_id)} · 上游 ${upstream.length} / 下游 ${downstream.length}）</summary>
    <div style="margin-top:8px;display:flex;flex-direction:column;gap:6px;">
      <div>上游依赖：${upstream.length ? upstream.map(depLink).join(" ") : "无（起点）"}</div>
      <div>下游任务：${downstream.length ? downstream.map(depLink).join(" ") : "无（终端）"}</div>
      ${ownerGroup ? `<div>执行组：<code>${esc(ownerGroup.group_id)}</code> · 组状态：${esc(groupStatusLabel(ownerGroup.status))} · 预计 ${t.estimate_hours}h</div>` : ""}
      ${det.latest_report ? `<pre class="code-box" style="margin-top:6px;">${esc(det.latest_report)}</pre>` : ""}
    </div>
  </details>`;

  box.innerHTML = `<div class="l2-detail-compact">${headHtml}${l3LiveHtml}${mediaHtml}${techDetailsHtml}</div>`;
  box.querySelectorAll(".dep-link").forEach((el) => {
    const tid = el.getAttribute("data-task-id");
    el.addEventListener("click", () => selectTask(tid));
  });
}

async function selectTask(taskId) {
  selectedTaskId = taskId;
  loadedTopologyProjectId = currentProjectId;
  const model = topologyModel || deriveTopology(sessionData, executionOverview, topologyMeta);
  selectedGroupId = model.taskOwner[taskId] || null;
  renderDagView();
  if (currentProjectId && taskId) {
    try {
      selectedTaskDetail = await apiGet(
        `/api/projects/${encodeURIComponent(currentProjectId)}/tasks/${encodeURIComponent(taskId)}`
      );
    } catch {
      selectedTaskDetail = null;
    }
    renderTaskDetail();
  }
}

window.onG1PluginChange = (pluginId) => {
  const hit = enginePluginsMeta.find((p) => p.plugin_id === pluginId);
  if (!hit || !hit.manifest) return;
  const plat = document.getElementById("g1-platform");
  const lang = document.getElementById("g1-lang");
  const rend = document.getElementById("g1-render");
  if (plat && hit.manifest.default_platform) plat.value = hit.manifest.default_platform;
  if (lang && hit.manifest.default_language) lang.value = hit.manifest.default_language;
  if (rend && hit.manifest.default_render) rend.value = hit.manifest.default_render;
};

window.submitG1 = async () => {
  try {
    const enginePluginId = (document.getElementById("g1-engine-plugin")?.value || sessionData.tech_profile?.engine_plugin_id || "").trim();
    if (!enginePluginId) {
      showToast("请先选定技术栈（HTML5 Web / Godot 4）后再开始。", "error");
      return;
    }
    if (!checkPrestartAllowedForAction({ requireTechConfirmed: false })) return;
    const techProfile = {
      ...sessionData.tech_profile,
      engine_plugin_id: enginePluginId,
      platform: document.getElementById("g1-platform")?.value || sessionData.tech_profile?.platform || "",
      language: document.getElementById("g1-lang")?.value || sessionData.tech_profile?.language || "",
      render: document.getElementById("g1-render")?.value || sessionData.tech_profile?.render || "",
    };
    await apiPost(`/api/projects/${encodeURIComponent(currentProjectId)}/gates/G1/decision`, {
      option: "APPROVE_TECH_PROFILE",
      engine_plugin_id: enginePluginId,
      tech_profile: techProfile,
      auto_dispatch: true,
    });
    await refreshSession();
    const dispatchedCnt = Object.keys(executionOverview?.dispatched || {}).length;
    if (dispatchedCnt > 0) {
      showToast(`技术方案已确认，已自动派发 ${dispatchedCnt} 个制作组。`);
    } else {
      showToast("技术方案已确认！如为正式模式，请点击「开始制作」准备并审批 G2 验收场景后再派发。");
    }
  } catch (err) {
    showToast(err.message, "error");
  }
};

window.prepareG2Scenarios = async () => {
  if (prepareG2Busy || !currentProjectId) return;
  if (!checkPrestartAllowedForAction({ requireTechConfirmed: true })) return;
  prepareG2Busy = true;
  syncControlActionButtons();
  try { renderSideGates(); } catch {}
  try {
    const res = await runExecutionDispatch({});
    const blockers = applyDispatchOutcomeToG2State(currentProjectId, res, {
      switchToGates: false,
      toastOnResult: true,
    });
    if (!(res && (res.scenario_approval_required || res.manifest_sha256)) && !(res?.dispatched_groups?.length)) {
      if (blockers.length) {
        showToast(`准备场景清单受阻：${blockers[0]}`, "error");
      } else {
        showToast("未发现待审批的新场景清单。");
      }
    }
    await refreshSession();
  } catch (err) {
    showToast(err.message, "error");
  } finally {
    prepareG2Busy = false;
    syncControlActionButtons();
    try { renderSideGates(); } catch {}
  }
};

window.submitG2ApproveScenarios = async (manifestSha) => {
  if (!checkPrestartAllowedForAction({ requireTechConfirmed: true })) return;
  try {
    const actor = (document.getElementById("g2-sc-actor")?.value || "human_director").trim() || "human_director";
    const note = (document.getElementById("g2-sc-note")?.value || "").trim();
    await apiPost(`/api/projects/${encodeURIComponent(currentProjectId)}/gates/G2/decision`, {
      action: "approve_scenarios",
      manifest_sha256: manifestSha,
      actor,
      note,
    });
    pendingScenarioApproval = null;
    showToast("G2 验收场景已批准冻结！点击「开始制作」即可启动正式派发。");
    await refreshSession();
  } catch (err) {
    showToast(err.message, "error");
  }
};

window.receiveE8Group = async (groupId) => {
  try {
    const res = await apiPost(`/api/projects/${encodeURIComponent(currentProjectId)}/execution/receive`, { group_id: groupId });
    showToast(res.verdict === "TECH_ACCEPTED" ? `${groupId} 独立验收通过，请批准合入主分支` : `${groupId} 验收未通过，已退回执行层`, res.verdict === "TECH_ACCEPTED" ? "ok" : "error");
    await refreshSession();
  } catch (err) {
    showToast(err.message, "error");
  }
};

window.activateMilestoneGroup = async (groupId) => {
  try {
    await apiPost(`/api/projects/${encodeURIComponent(currentProjectId)}/execution/activate`, { group_id: groupId });
    const disp = await runExecutionDispatch({}).catch(() => ({ dispatched_groups: [] }));
    const nextG = disp.dispatched_groups || [];
    showToast(nextG.length ? `${groupId} 已合入，自动派发下一批：${nextG.join("、")}` : `${groupId} 已合入主分支`);
    await refreshSession();
  } catch (err) {
    showToast(err.message, "error");
  }
};

window.submitG2 = async (taskId, option) => {
  try {
    const note = document.getElementById(`gate-note-${taskId}`)?.value || "";
    const actionMap = {
      retry_with_guidance: "rework",
      reject: "rework",
      reject_dispute: "rework",
      undo_skip: "rework",
      approve: "approve_spot_check",
      skip_with_waiver: "skip_waive",
      skip_and_block: "skip_block",
    };
    await apiPost(`/api/projects/${encodeURIComponent(currentProjectId)}/gates/G2/decision`, {
      task_id: taskId,
      action: actionMap[option] || option,
      guidance: note,
      note,
    });
    showToast(`已提交 ${taskId} 的处理决定`);
    await refreshSession();
  } catch (err) {
    showToast(err.message, "error");
  }
};

window.submitG2Upstream = async (taskId) => {
  try {
    const note = document.getElementById(`gate-note-${taskId}`)?.value || "";
    const raw = document.getElementById(`gate-upstream-${taskId}`)?.value || "";
    const upstream_task_ids = raw
      .split(",")
      .map((s) => s.trim())
      .filter(Boolean);
    if (!upstream_task_ids.length) {
      showToast("请先填写至少一个上游任务编号（如 SYS-001）", "error");
      return;
    }
    for (const upId of upstream_task_ids) {
      await apiPost(`/api/projects/${encodeURIComponent(currentProjectId)}/gates/G2/decision`, {
        task_id: upId,
        action: "rework",
        guidance: note || `由下游 ${taskId} 退回返工`,
        note,
      });
    }
    showToast(`已退回上游任务（${upstream_task_ids.join("、")}）重新制作`);
    await refreshSession();
  } catch (err) {
    showToast(err.message, "error");
  }
};

window.submitG3 = async (taskId, option) => {
  try {
    const note = document.getElementById(`gate-note-${taskId}`)?.value || "";
    if (option === "reject_defect") {
      // 后端 G3 始终导出 CR；「维持原需求重做」必须路由到 G2 rework
      await apiPost(`/api/projects/${encodeURIComponent(currentProjectId)}/gates/G2/decision`, {
        task_id: taskId,
        action: "rework",
        guidance: note || "导演裁定维持原需求重做",
        note,
      });
      showToast(`已裁定 ${taskId} 维持原需求返工重做`);
      await refreshSession();
      return;
    }
    await apiPost(`/api/projects/${encodeURIComponent(currentProjectId)}/gates/G3/decision`, {
      task_id: taskId,
      option,
      trigger_source: "playtest_feedback",
      summary: note || "验收发现需求问题",
      requested_delta: note || "请调整需求描述",
      note,
    });
    showToast("已导出需求变更请求（G3）");
    await refreshSession();
  } catch (err) {
    showToast(err.message, "error");
  }
};

window.submitG4 = async (option) => {
  try {
    const raw = document.getElementById("g4-reject-ids")?.value || "";
    const ids = raw.split(/[，,\s]+/).map((s) => s.trim()).filter(Boolean);
    const action = option === "sign_release" ? "approve_release" : option;
    if (action === "reject_tasks" && !ids.length) {
      showToast("退回修改时请先填写至少一个任务编号（如 SYS-002）。", "error");
      return;
    }
    const actor = (document.getElementById("g4-actor")?.value || "human_director").trim() || "human_director";
    const auditId = (document.getElementById("g4-audit-id")?.value || "").trim()
      || `g4-${action}-${new Date().toISOString().replace(/[:.]/g, "-")}`;
    const note = (document.getElementById("g4-note")?.value || "").trim();
    await apiPost(`/api/projects/${encodeURIComponent(currentProjectId)}/gates/G4/decision`, {
      action,
      actor,
      audit_id: auditId,
      note,
      task_ids: action === "reject_tasks" ? ids : [],
    });
    showToast(action === "approve_release" ? "版本已确认发布封版！" : "已退回指定任务重新制作");
    await refreshSession();
  } catch (err) {
    showToast(err.message, "error");
  }
};

/* ---------------- 治理面板交互动作（L3 签名 CCR / 减重 / 接缝 / 运行态） ---------------- */
window.exportSeamCrV2 = async (cpId, reqsCsv) => {
  if (!currentProjectId) return;
  const reqs = String(reqsCsv || "").split(/[，,\s]+/).map((s) => s.trim()).filter(Boolean);
  try {
    const res = await apiPost(`/api/projects/${encodeURIComponent(currentProjectId)}/change-requests/v2`, {
      trigger_source: "verification_escalation",
      impacted_req_ids: reqs,
      problem_statement: `接缝检查点 ${cpId} 连续核验失败，需审阅能力边界与最小修订。`,
      requested_delta: `请依据 ${cpId} 失败证据与已证实能力边界决定最小修改方案。`,
    });
    showToast(`已导出 ${res?.change_request?.request_id || "change_request/v2"}`);
    await refreshSession();
  } catch (err) {
    showToast(err.message, "error");
  }
};

window.actL3CriteriaChange = async (reqId, op, decisionOverride = "") => {
  if (!currentProjectId) return;
  const actor = (document.getElementById(`l3ccr-actor-${reqId}`)?.value || "human_director").trim() || "human_director";
  const signature = (document.getElementById(`l3ccr-sig-${reqId}`)?.value || "").trim();
  const reason = (document.getElementById(`l3ccr-reason-${reqId}`)?.value || "").trim();
  const entry = (l3CriteriaRequestsData || {})[reqId] || {};
  const req = entry.request || {};
  const pubPlan = executionOverview?.plan?.published_plan || {};
  const expected_plan_sha256 = pubPlan.plan_sha256 || entry.plan_sha256_after || entry.plan_sha256 || "";
  const expected_acceptance_basis_sha256 =
    pubPlan.acceptance?.acceptance_basis_sha256
    || entry.acceptance_basis_sha256_after
    || entry.acceptance_basis_sha256
    || "";
  try {
    let payload;
    if (op === "review") {
      const decision = decisionOverride === "REJECT" ? "REJECT" : "APPROVE";
      const reviewerRole = (document.getElementById(`l3ccr-role-${reqId}`)?.value || "human_director").trim();
      const evPath = (document.getElementById(`l3ccr-evpath-${reqId}`)?.value || "").trim();
      const evSha = (document.getElementById(`l3ccr-evsha-${reqId}`)?.value || "").trim().toLowerCase();
      if (decision !== "REJECT") {
        if (!evPath) {
          showToast("独立复核通过需要填写证据路径（evidence path）。", "error");
          return;
        }
        if (!/^[0-9a-f]{64}$/.test(evSha)) {
          showToast("独立复核通过必须填写有效的 64 位十六进制证据 sha256。", "error");
          return;
        }
      }
      const evidenceList = [];
      if (evPath) {
        const evRef = { path: evPath };
        if (evSha) evRef.sha256 = evSha;
        evidenceList.push(evRef);
      }
      payload = {
        reviewer: actor,
        reviewer_role: reviewerRole,
        decision,
        reason: reason || (decision === "REJECT" ? "独立复核驳回" : "独立复核通过"),
        scope: {
          task_id: req.task_id || "",
          group_id: entry.group_id || "",
          ac_id: req.ac_id || "",
        },
        evidence: evidenceList,
        plan_sha256: expected_plan_sha256,
        acceptance_basis_sha256: expected_acceptance_basis_sha256,
      };
    } else if (op === "reject") {
      const rejectReason = reason || "人工驳回";
      payload = {
        actor,
        reason: rejectReason,
      };
    } else {
      if (!signature) {
        showToast("请先填写审批签名（signature）。", "error");
        return;
      }
      payload = {
        actor,
        signature,
        reason: reason || (op === "withdraw" ? "人工版本化撤回" : "人工裁决通过"),
        request_sha256: entry.request_sha256 || "",
        group_id: entry.group_id || "",
        authorization_id: entry.authorization_id || "",
        expected_plan_sha256,
        expected_acceptance_basis_sha256,
      };
      if (op === "adjudicate") payload.decision = "APPROVE";
    }
    await apiPost(
      `/api/projects/${encodeURIComponent(currentProjectId)}/execution/criteria-change-requests/${encodeURIComponent(reqId)}/${op}`,
      payload
    );
    showToast(`已提交 ${reqId} 的 ${op} 操作`);
    await refreshSession();
  } catch (err) {
    showToast(err.message, "error");
  }
};

window.recordCrOutcome = async (crId, decision) => {
  if (!currentProjectId) return;
  const newVer = (document.getElementById(`cr-out-ver-${crId}`)?.value || "").trim();
  const reason = (document.getElementById(`cr-out-reason-${crId}`)?.value || "").trim();
  try {
    await apiPost(`/api/projects/${encodeURIComponent(currentProjectId)}/change-requests/${encodeURIComponent(crId)}/outcome`, {
      decision,
      new_spec_version: newVer,
      actor: "human_director",
      reason: reason || (decision === "APPROVE" ? "L1 已批准并出新版" : "L1 驳回该变更请求"),
    });
    showToast(`已记录 ${crId} 的 L1 裁决结果（${decision}）`);
    await refreshSession();
  } catch (err) {
    showToast(err.message, "error");
  }
};

window.decideDescopingProposal = async (proposalId, approve) => {
  if (!currentProjectId) return;
  const checked = [...document.querySelectorAll(`input[data-desc-prop="${CSS.escape ? CSS.escape(proposalId) : proposalId}"]:checked`)]
    .map((el) => el.value)
    .filter(Boolean);
  try {
    await apiPost(`/api/projects/${encodeURIComponent(currentProjectId)}/descoping/decide`, {
      proposal_id: proposalId,
      approve: Boolean(approve),
      task_ids: approve ? checked : null,
      reviewer: "human_director",
    });
    showToast(approve ? `已批准减重提案 ${proposalId}` : `已驳回减重提案 ${proposalId}`);
    await refreshSession();
  } catch (err) {
    showToast(err.message, "error");
  }
};

window.submitDescopingReport = async () => {
  if (!currentProjectId) return;
  const hrs = Number(document.getElementById("desc-avail-hours")?.value || 0);
  const rawEst = document.getElementById("desc-est-hours")?.value;
  const fallbackEst = sessionData?.cpm?.remaining_hours ?? sessionData?.cpm?.cp_length_hours;
  const estHrs = rawEst !== undefined && String(rawEst).trim() !== "" ? Number(rawEst) : Number(fallbackEst);
  const note = (document.getElementById("desc-note")?.value || "").trim();
  if (!Number.isFinite(hrs) || hrs <= 0) {
    showToast("请输入大于 0 的可用剩余工时（available_hours）。", "error");
    return;
  }
  if (!Number.isFinite(estHrs) || estHrs < 0) {
    showToast("请输入大于等于 0 的预计剩余工时（estimated_remaining_hours）。", "error");
    return;
  }
  try {
    const payload = buildDescopingPayload({
      available_hours: hrs,
      estimated_remaining_hours: estHrs,
      note,
    });
    const res = await apiPost(`/api/projects/${encodeURIComponent(currentProjectId)}/descoping`, payload);
    const out = res?.outcome || res || {};
    const st = String(out?.status || "").toLowerCase();
    if (st === "invalid_report" || res?.ok === false) {
      const errs = Array.isArray(out?.errors) ? out.errors.join("；") : (out?.reason || out?.message || "工期报告校验未通过");
      showToast(`减重评估未生成：${errs}`, "error");
    } else if (st === "within_budget") {
      showToast("当前工期仍在预算内，无需减重。");
    } else {
      showToast("已提交工期压力报告并生成减重评估");
    }
    await refreshSession();
  } catch (err) {
    showToast(err.message, "error");
  }
};

window.triggerManualSync = async () => {
  if (!currentProjectId) return;
  try {
    await apiPost(`/api/projects/${encodeURIComponent(currentProjectId)}/execution/sync`, {});
    showToast("已同步编排与执行层状态");
    await refreshSession();
  } catch (err) {
    showToast(err.message, "error");
  }
};

window.triggerBuildSmoke = async () => {
  if (!currentProjectId) return;
  try {
    const res = await apiPost(`/api/projects/${encodeURIComponent(currentProjectId)}/checks/build-smoke`, { force_run: true });
    const formatted = formatBuildSmokeResult(res);
    showToast(formatted.message, formatted.level);
    await refreshSession();
  } catch (err) {
    showToast(err.message, "error");
  }
};

window.triggerLegacyQaFinal = async () => {
  if (!currentProjectId) return;
  try {
    await apiPost(`/api/projects/${encodeURIComponent(currentProjectId)}/qa-final`, {});
    showToast("已运行编排层 QA-FINAL");
    await refreshSession();
  } catch (err) {
    showToast(err.message, "error");
  }
};

async function openL2ModelsModal() {
  const body = document.getElementById("modal-body");
  document.getElementById("modal-title").textContent = "编排层模型配置（独立 QA 与 DAG 架构师）";
  body.innerHTML = `<div class="gov-note">正在读取当前模型配置…</div>`;
  document.getElementById("modal-backdrop").classList.remove("hidden");
  try {
    const [qaRes, archRes] = await Promise.all([
      apiGet("/api/settings/qa-model"),
      apiGet("/api/settings/architect-model"),
    ]);
    const qa = qaRes.settings || qaRes.qa_spec || qaRes || {};
    const ar = archRes.settings || archRes.arch_spec || archRes || {};
    const qaProvider = String(qa.provider || "magpie").trim() || "magpie";
    const arProvider = String(ar.provider || "magpie").trim() || "magpie";
    body.innerHTML = `
      <div class="gov-card" style="margin-bottom:10px">
        <h4>独立 QA 验收官（ROLE_QA_INTEG）</h4>
        <div class="gov-form-grid">
          <label>模式 <select id="m-qa-mode"><option value="api" ${qa.mode === "api" ? "selected" : ""}>API</option><option value="cli" ${qa.mode === "cli" ? "selected" : ""}>CLI</option><option value="mock" ${qa.mode === "mock" ? "selected" : ""}>Mock</option></select></label>
          <label>Provider <input id="m-qa-provider" value="${esc(qaProvider)}" /></label>
          <label>模型 <input id="m-qa-model" value="${esc(qa.model || "")}" /></label>
          <label>Fallback 模型 <input id="m-qa-fallback" value="${esc(qa.fallback_model || "")}" /></label>
          <label>API Base <input id="m-qa-base" value="${esc(qa.api_base || "")}" placeholder="${esc(l2ProviderBasePlaceholder(qaProvider))}" /></label>
          <label>API Key Env <input id="m-qa-keyenv" value="${esc(qa.api_key_env || defaultEnvForProvider(qaProvider))}" placeholder="${esc(defaultEnvForProvider(qaProvider))}" /></label>
        </div>
        <div class="btn-row" style="margin-top:8px">
          <button type="button" class="primary-btn btn-xs" id="btn-save-qa-model">保存 QA 配置</button>
          <button type="button" class="quiet-btn btn-xs" id="btn-test-qa-model">测试连通</button>
        </div>
      </div>
      <div class="gov-card">
        <h4>DAG 架构师（ROLE_DAG_ARCHITECT）</h4>
        <div class="gov-form-grid">
          <label>模式 <select id="m-ar-mode"><option value="api" ${ar.mode === "api" ? "selected" : ""}>API</option><option value="cli" ${ar.mode === "cli" ? "selected" : ""}>CLI</option><option value="mock" ${ar.mode === "mock" ? "selected" : ""}>Mock</option><option value="off" ${ar.mode === "off" ? "selected" : ""}>关闭</option></select></label>
          <label>Provider <input id="m-ar-provider" value="${esc(arProvider)}" /></label>
          <label>模型 <input id="m-ar-model" value="${esc(ar.model || "")}" /></label>
          <label>API Base <input id="m-ar-base" value="${esc(ar.api_base || "")}" placeholder="${esc(l2ProviderBasePlaceholder(arProvider))}" /></label>
          <label>API Key Env <input id="m-ar-keyenv" value="${esc(ar.api_key_env || defaultEnvForProvider(arProvider))}" placeholder="${esc(defaultEnvForProvider(arProvider))}" /></label>
        </div>
        <div class="btn-row" style="margin-top:8px">
          <button type="button" class="primary-btn btn-xs" id="btn-save-ar-model">保存架构师配置</button>
          <button type="button" class="quiet-btn btn-xs" id="btn-test-ar-model">测试连通</button>
        </div>
      </div>`;
    const bindProviderDraft = ({ providerId, baseId, envId, initialProvider }) => {
      const providerEl = document.getElementById(providerId);
      const baseEl = document.getElementById(baseId);
      const envEl = document.getElementById(envId);
      let lastProvider = String(initialProvider || "").trim() || "magpie";
      const syncPlaceholders = () => {
        const prov = String(providerEl.value || "").trim() || "magpie";
        baseEl.placeholder = l2ProviderBasePlaceholder(prov);
        envEl.placeholder = defaultEnvForProvider(prov);
      };
      const applyProviderChange = () => {
        const nextProvider = String(providerEl.value || "").trim() || "magpie";
        if (nextProvider === lastProvider) {
          syncPlaceholders();
          return;
        }
        const patch = resolveProviderSwitch({
          prevProvider: lastProvider,
          nextProvider,
          apiBase: baseEl.value,
          apiKeyEnv: envEl.value,
        });
        baseEl.value = patch.api_base;
        envEl.value = patch.api_key_env;
        lastProvider = nextProvider;
        syncPlaceholders();
      };
      providerEl.addEventListener("change", applyProviderChange);
      providerEl.addEventListener("blur", applyProviderChange);
      syncPlaceholders();
      return {
        read() {
          // 即使 provider 输入框被脚本/自动填充改写而未触发 change，提交与测通前也按当前 provider 修正旧默认值
          if ((String(providerEl.value || "").trim() || "magpie") !== lastProvider) applyProviderChange();
          return {
            provider: String(providerEl.value || "").trim(),
            api_base: String(baseEl.value || "").trim(),
            api_key_env: String(envEl.value || "").trim(),
          };
        },
      };
    };
    const qaDraft = bindProviderDraft({
      providerId: "m-qa-provider",
      baseId: "m-qa-base",
      envId: "m-qa-keyenv",
      initialProvider: qaProvider,
    });
    const arDraft = bindProviderDraft({
      providerId: "m-ar-provider",
      baseId: "m-ar-base",
      envId: "m-ar-keyenv",
      initialProvider: arProvider,
    });
    const readQa = () => ({
      mode: document.getElementById("m-qa-mode")?.value || "api",
      ...qaDraft.read(),
      model: (document.getElementById("m-qa-model")?.value || "").trim(),
      fallback_model: (document.getElementById("m-qa-fallback")?.value || "").trim(),
    });
    const readAr = () => ({
      mode: document.getElementById("m-ar-mode")?.value || "api",
      ...arDraft.read(),
      model: (document.getElementById("m-ar-model")?.value || "").trim(),
    });
    const saveQaBtn = document.getElementById("btn-save-qa-model");
    if (saveQaBtn) {
      saveQaBtn.onclick = async () => {
        try { await apiPost("/api/settings/qa-model", readQa()); showToast("已保存独立 QA 模型配置"); await refreshSession(); } catch (e) { showToast(e.message, "error"); }
      };
    }
    const testQaBtn = document.getElementById("btn-test-qa-model");
    if (testQaBtn) {
      testQaBtn.onclick = async () => {
        try { const r = await apiPost("/api/settings/qa-model/test", readQa()); showToast(r.ok ? `QA 连通成功（${r.latency_sec ?? 0}s）` : (r.error_message || "连通失败"), r.ok ? "ok" : "error"); } catch (e) { showToast(e.message, "error"); }
      };
    }
    const saveArBtn = document.getElementById("btn-save-ar-model");
    if (saveArBtn) {
      saveArBtn.onclick = async () => {
        try { await apiPost("/api/settings/architect-model", readAr()); showToast("已保存 DAG 架构师配置"); await refreshSession(); } catch (e) { showToast(e.message, "error"); }
      };
    }
    const testArBtn = document.getElementById("btn-test-ar-model");
    if (testArBtn) {
      testArBtn.onclick = async () => {
        try { const r = await apiPost("/api/settings/architect-model/test", readAr()); showToast(r.ok ? `架构师连通成功（${r.latency_sec ?? 0}s）` : (r.error_message || "连通失败"), r.ok ? "ok" : "error"); } catch (e) { showToast(e.message, "error"); }
      };
    }
  } catch (err) {
    body.innerHTML = `<div class="gov-alert">读取配置失败：${esc(err.message)}</div>`;
  }
}

function bindStaticEvents() {
  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const target = btn.getAttribute("data-tab");
      document.querySelectorAll(".tab-btn").forEach((b) => b.classList.toggle("active", b === btn));
      document.querySelectorAll(".tab-content").forEach((c) => c.classList.toggle("active", c.id === `tab-${target}`));
      if (target === "dag") renderDagView();
      const executionOpen = target === "execution";
      document.querySelector(".main-layout")?.classList.toggle("execution-open", executionOpen);
      if (executionOpen) {
        executionBoard.open(currentProjectId, sessionData?.spec_version);
      } else {
        executionBoard.close();
      }
      saveL2ViewPrefs();
    });
  });

  document.querySelectorAll(".side-tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const target = btn.getAttribute("data-side");
      document.querySelectorAll(".side-tab-btn").forEach((b) => b.classList.toggle("active", b === btn));
      document.querySelectorAll(".side-content").forEach((c) => c.classList.toggle("active", c.id === `side-${target}`));
      saveL2ViewPrefs();
    });
  });

  document.querySelectorAll(".edge-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      edgeMode = btn.getAttribute("data-edge-mode");
      document.querySelectorAll(".edge-btn").forEach((b) => b.classList.toggle("active", b === btn));
      renderDagView();
    });
  });

  document.getElementById("btn-warnings").addEventListener("click", () => {
    document.getElementById("warnings-drawer").classList.toggle("hidden");
  });

  document.getElementById("project-select").addEventListener("change", async (e) => {
    currentProjectId = e.target.value;
    studioExpectedProjectId = "";
    safeWriteStorage(STUDIO_PROJECT_KEY, currentProjectId);
    renderL2SyncNotice("");
    archPlanActivateProject(currentProjectId); // 立即停掉旧项目的规划轮询并清空 planning/error
    selectedGroupId = null;
    topologyMeta = null;
    topologyModel = null;
    loadedTopologyProjectId = null;
    evidenceProjectId = null;
    evidenceStateKey = null;
    qaEvidence = null;
    sseEvents = [];
    sseLastSeq = 0;
    pendingScenarioApproval = null;
    activeControlJob = null;
    controlJobAttachToken += 1;
    prepareG2Busy = false;
    acceptanceContractData = null;
    seamReceiptsData = null;
    l3CriteriaRequestsData = null;
    l3CriteriaMetaData = null;
    runtimeStatusData = null;
    descopingData = null;
    syncControlActionButtons();
    await refreshSession();
    emitL2State({ userSelected: true });
    connectSSE(currentProjectId);
  });

  document.getElementById("btn-load-fixture").addEventListener("click", async () => {
    try {
      const handoffDir = document.getElementById("fixture-select").value;
      const res = await apiPost("/api/projects/load", { handoff_dir: handoffDir });
      currentProjectId = res.session.project_id;
      studioExpectedProjectId = "";
      safeWriteStorage(STUDIO_PROJECT_KEY, currentProjectId);
      renderL2SyncNotice("");
      archPlanActivateProject(currentProjectId);
      sseEvents = [];
      sseLastSeq = 0;
      pendingScenarioApproval = null;
      activeControlJob = null;
      controlJobAttachToken += 1;
      prepareG2Busy = false;
      syncControlActionButtons();
      showToast(`加载成功 (${res.load_mode})：${res.session.spec_version}`);
      await refreshProjectsList();
      await refreshSession();
      emitL2State({ userSelected: true });
      connectSSE(currentProjectId);
    } catch (err) {
      showToast(err.message, "error");
    }
  });

  document.getElementById("btn-reset-v1").addEventListener("click", async () => {
    try {
      const v1 =
        fixturesMeta.find((f) => f.project_id === currentProjectId && f.spec_version === "v1.0.0") ||
        fixturesMeta.find((f) => f.source === "fixture" && f.spec_version === "v1.0.0") ||
        fixturesMeta.find((f) => f.spec_version === "v1.0.0") ||
        fixturesMeta[0];
      if (!v1 || !v1.path) {
        showToast("当前没有可重置的 v1.0.0 交接包。", "error");
        return;
      }
      if (!window.confirm(`确认以全新项目重置 ${v1.label || v1.path}？此操作将清空当前项目运行进度。`)) return;
      const res = await apiPost("/api/projects/load", { handoff_dir: v1.path, force_new_project: true });
      currentProjectId = res.session.project_id;
      studioExpectedProjectId = "";
      safeWriteStorage(STUDIO_PROJECT_KEY, currentProjectId);
      renderL2SyncNotice("");
      archPlanActivateProject(currentProjectId);
      sseEvents = [];
      sseLastSeq = 0;
      pendingScenarioApproval = null;
      activeControlJob = null;
      controlJobAttachToken += 1;
      prepareG2Busy = false;
      syncControlActionButtons();
      showToast("已全新初始化 v1.0.0");
      await refreshProjectsList();
      await refreshSession();
      emitL2State({ userSelected: true });
      connectSSE(currentProjectId);
    } catch (err) {
      showToast(err.message, "error");
    }
  });

  async function runAsyncStep() {
    return await runExclusiveControlJob(
      `/api/projects/${encodeURIComponent(currentProjectId)}/control-jobs/step`,
      {},
      `/api/projects/${encodeURIComponent(currentProjectId)}/control/step`
    );
  }

  document.getElementById("btn-auto-run").addEventListener("click", async () => {
    if (autoRunBusy || prepareG2Busy || !currentProjectId) return;
    if (activeControlJob && activeControlJob.project_id === currentProjectId) {
      showToast(`后台任务 ${activeControlJob.action} 正在运行，请等待完成…`);
      return;
    }
    try {
      if (sessionData?.project_state === "AWAITING_TECH_CONFIRM") {
        document.querySelector('[data-side="gates"]')?.click();
        showToast("请先在右侧确认游戏引擎与技术方案（G1），确认后即自动派发制作任务");
        return;
      }
      if (sessionData?.project_state === "BLOCKED") {
        document.querySelector('[data-side="gates"]')?.click();
        showToast("当前项目处于返工受阻（BLOCKED），请先在右侧「待你确认」或「契约与治理」中处置受阻任务。", "error");
        return;
      }
      if (sessionData?.project_state === "QA_FAILED") {
        document.querySelector('[data-tab="governance"]')?.click();
        showToast("当前项目终检失败（QA_FAILED），请先查看失败证据并处置后再继续。", "error");
        return;
      }
      autoRunBusy = true;
      syncControlActionButtons();
      const l2PausedByControl = Boolean(
        sessionData?.project_state === "PAUSED" ||
        runtimeStatusData?.paused_by_control ||
        l3LiveSnapshot?.paused
      );
      if (l2PausedByControl) {
        await apiPost(`/api/projects/${encodeURIComponent(currentProjectId)}/control/resume`, {});
      }
      const res = await runAsyncStep();
      const disp = res.dispatched || res || {};
      const recv = (res.synced && res.synced.received_deliveries) || [];
      const blockers = normalizeDispatchBlockers(disp.dispatch_blockers, disp.scenario_authoring_errors);
      if (disp.scenario_approval_required) {
        applyDispatchOutcomeToG2State(currentProjectId, disp, { switchToGates: true, toastOnResult: true });
      } else {
        // 如果已派发任务正躺在执行层队列里等待开工，点击「开始制作」应直接拉起执行层开干，
        // 避免 L2 反复提示「费用被在途预留占满」而 L3 纹丝不动。
        let triggeredL3 = false;
        if ((IN_STUDIO || API_BASE === "/orchestrator") && currentProjectId) {
          try {
            const lsResp = await fetch(`/execution/api/projects/${encodeURIComponent(currentProjectId)}/live-status`);
            if (lsResp.ok) {
              const ls = await lsResp.json().catch(() => null);
              const runnable = Array.isArray(ls?.runnable_groups) ? ls.runnable_groups : [];
              const l3Busy = Boolean(ls?.busy) || (Array.isArray(ls?.active_autoruns) && ls.active_autoruns.length > 0);
              if (l3Busy) {
                triggeredL3 = true;
                showToast("执行层 AI 正在制作中，可切到「03 执行产出」查看实时进度与试玩窗。", "ok");
              } else if (runnable.length > 0) {
                const waveResp = await fetch(`/execution/api/projects/${encodeURIComponent(currentProjectId)}/execution/autorun_wave`, {
                  method: "POST",
                  headers: { "Content-Type": "application/json" },
                  body: JSON.stringify({
                    max_parallel_groups: 4,
                    approve_pending: false,
                    max_workers_per_group: 2,
                  }),
                });
                const waveData = await waveResp.json().catch(() => ({}));
                if (waveResp.ok || waveResp.status === 202) {
                  triggeredL3 = true;
                  const gNames = runnable.slice(0, 3).map((g) => g.title || g.group_id).join("、");
                  showToast(`已启动执行层开始制作（${gNames}${runnable.length > 3 ? ` 等 ${runnable.length} 组` : ""}）！`, "ok");
                  notifyStudio("studio:l2-started-execution", {
                    project_id: currentProjectId,
                    job_id: waveData?.job_id || "",
                    label: `开始制作（${gNames}）`,
                  });
                } else if (waveResp.status === 409) {
                  triggeredL3 = true;
                  showToast("执行层已有任务在后台推进中，请稍候查看进度。", "ok");
                } else {
                  const errMsg = waveData?.message || waveData?.error || `HTTP ${waveResp.status}`;
                  showToast(`执行层启动失败：${errMsg}`, "error");
                  triggeredL3 = true;
                }
              }
            }
          } catch (_) {
            /* fallback to standard L2 toast */
          }
        }
        if (!triggeredL3) {
          presentDispatchResult(disp, blockers, { recv, allowGenericSync: true });
        }
      }
      await refreshSession();
    } catch (err) {
      showToast(err.message, "error");
    } finally {
      autoRunBusy = false;
      syncControlActionButtons();
    }
  });

  document.getElementById("btn-run-wave").addEventListener("click", async () => {
    try {
      const res = await runExecutionDispatch({});
      const blockers = applyDispatchOutcomeToG2State(currentProjectId, res, {
        switchToGates: Boolean(res && res.scenario_approval_required),
        toastOnResult: Boolean(res && res.scenario_approval_required),
      });
      if (!(res && res.scenario_approval_required)) {
        presentDispatchResult(res, blockers, { allowGenericSync: false });
      }
      await refreshSession();
    } catch (err) {
      showToast(err.message, "error");
    }
  });

  const CONTROL_ACTION_ZH = {
    pause: "已暂停制作",
    cancel_running: "已停止当前任务",
    step: "已执行单步推进",
  };
  ["pause", "cancel_running", "step"].forEach((act) => {
    const btnId = act === "pause" ? "btn-pause" : act === "cancel_running" ? "btn-cancel-running" : "btn-step";
    document.getElementById(btnId)?.addEventListener("click", async () => {
      try {
        if (act === "step") {
          await runAsyncStep();
        } else {
          await apiPost(`/api/projects/${encodeURIComponent(currentProjectId)}/control/${act}`);
        }
        showToast(CONTROL_ACTION_ZH[act] || "操作已执行");
        await refreshSession();
      } catch (err) {
        showToast(err.message, "error");
      }
    });
  });

  document.getElementById("btn-l2-models")?.addEventListener("click", () => {
    void openL2ModelsModal();
  });

  document.getElementById("btn-quick-g1")?.addEventListener("click", () => {
    document.querySelector('[data-side="gates"]')?.click();
  });
  document.getElementById("btn-quick-g2-scenarios")?.addEventListener("click", () => {
    document.querySelector('[data-side="gates"]')?.click();
  });
  document.getElementById("btn-quick-g4")?.addEventListener("click", () => {
    window.openG4GatePanel();
  });

  document.getElementById("modal-close").addEventListener("click", () => {
    document.getElementById("modal-backdrop").classList.add("hidden");
  });
  document.getElementById("modal-backdrop").addEventListener("click", (ev) => {
    if (ev.target === ev.currentTarget) {
      ev.currentTarget.classList.add("hidden");
    }
  });
  window.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape") {
      document.getElementById("modal-backdrop").classList.add("hidden");
    }
  });
  window.addEventListener("resize", () => {
    if (sessionData && document.getElementById("tab-dag")?.classList.contains("active")) {
      requestAnimationFrame(() => redrawActiveDagEdges());
    }
  });

  const backDelibBtn = document.getElementById("btn-back-deliberation");
  if (backDelibBtn) {
    backDelibBtn.addEventListener("click", () => {
      notifyStudio("studio:switch-layer", { layer: "deliberation", project_id: currentProjectId });
    });
  }

  document.getElementById("btn-open-cr-modal")?.addEventListener("click", () => {
    window.openCrModal();
  });

  if (typeof window !== "undefined" && typeof window.addEventListener === "function") {
    window.addEventListener("pagehide", disconnectSSE);
    window.addEventListener("beforeunload", disconnectSSE);
  }
  if (typeof document !== "undefined" && typeof document.addEventListener === "function") {
    document.addEventListener("visibilitychange", () => {
      if (document.hidden) {
        disconnectSSE();
      } else if (studioLayerActive && !EXECUTION_ENTRY && currentProjectId) {
        connectSSE(currentProjectId);
        void refreshSession().catch(() => {});
      }
    });
  }

async function focusTaskAndScenarioFromL3(params = {}) {
  if (EXECUTION_ENTRY || !sessionData || !sessionData.tasks) return false;
  const tasks = sessionData.tasks;
  const cleanTid = String(params.taskId ?? params.task_id ?? "").trim();
  const cleanReq = String(params.reqId ?? params.req_id ?? "").trim();
  const cleanGid = String(params.groupId ?? params.group_id ?? "").trim();
  let resolvedTid = "";
  if (cleanTid && tasks[cleanTid]) {
    resolvedTid = cleanTid;
  } else if (cleanReq) {
    const byReq = Object.values(tasks).find(
      (t) => t && (t.task_id === cleanReq || t.req_id === cleanReq)
    );
    if (byReq) resolvedTid = byReq.task_id;
  }
  if (!resolvedTid && cleanGid) {
    const model = topologyModel || deriveTopology(sessionData, executionOverview, topologyMeta);
    const grp = model?.groupMap?.[cleanGid];
    const firstSys = (grp?.task_ids || []).find((id) => String(id || "").startsWith("SYS-") && tasks[id]);
    resolvedTid = firstSys || (grp?.task_ids || []).find((id) => tasks[id]) || "";
  }
  if (!resolvedTid) return false;
  document.querySelector('[data-side="task"]')?.click?.();
  await selectTask(resolvedTid);
  const box = document.getElementById("task-detail-box");
  if (box) {
    const techDet = box.querySelector?.("details");
    if (techDet) techDet.open = true;
    try { box.scrollIntoView?.({ behavior: "smooth", block: "start" }); } catch (_) { /* ignore */ }
  }
  if (pendingScenarioApproval && typeof window.togglePendingScenarioPreview === "function") {
    if (!(pendingScenarioPreviewState.open && pendingScenarioPreviewState.projectId === currentProjectId)) {
      void window.togglePendingScenarioPreview();
    }
  }
  showToast(`已定位到 ${resolvedTid}${cleanReq && cleanReq !== resolvedTid ? `（${cleanReq}）` : ""}，可在右侧核对任务详情与验收场景`);
  return true;
}

if (typeof window !== "undefined") {
  window.focusTaskAndScenarioFromL3 = focusTaskAndScenarioFromL3;
}

  if (IN_STUDIO) {
    window.addEventListener("message", async (ev) => {
      if (ev.origin !== window.location.origin) return;
      const msg = ev.data || {};
      if (msg.type === "studio:layer-active") {
        const nextActive = Boolean(msg.active);
        const becameActive = nextActive && !studioLayerActive;
        studioLayerActive = nextActive;
        if (!studioLayerActive) {
          if (!EXECUTION_ENTRY) disconnectSSE();
        } else if (becameActive && !EXECUTION_ENTRY && currentProjectId) {
          await refreshSession().catch(() => {});
          connectSSE(currentProjectId);
        }
      } else if (msg.type === "studio:select-project") {
        try {
          if (!msg.project_id) return;
          studioExpectedProjectId = msg.project_id;
          await refreshProjectsList();
          if (EXECUTION_ENTRY) {
            currentProjectId = msg.project_id;
            const pSel = document.getElementById("project-select");
            if (pSel && projectsMeta.some((p) => p.project_id === msg.project_id)) {
              pSel.value = currentProjectId;
            }
            const hdrName = document.getElementById("hdr-project-name");
            if (hdrName) {
              hdrName.textContent = projectDisplayName(currentProjectId);
              hdrName.title = `项目标识：${currentProjectId}`;
              hdrName.classList.remove("hidden");
            }
            executionBoard.open(currentProjectId, null);
            executionChecks.sync(currentProjectId);
            emitL2State({ userSelected: false, fromStudio: true });
          } else if (projectsMeta.some((p) => p.project_id === msg.project_id)) {
            renderL2SyncNotice("");
            if (currentProjectId === msg.project_id && sessionData?.project_id === msg.project_id) {
              await refreshSession();
            } else {
              currentProjectId = msg.project_id;
              archPlanActivateProject(currentProjectId);
              const pSel = document.getElementById("project-select");
              if (pSel) pSel.value = currentProjectId;
              selectedGroupId = null;
              topologyMeta = null;
              topologyModel = null;
              loadedTopologyProjectId = null;
              evidenceProjectId = null;
              evidenceStateKey = null;
              qaEvidence = null;
              sseEvents = [];
              sseLastSeq = 0;
              pendingScenarioApproval = null;
              activeControlJob = null;
              controlJobAttachToken += 1;
              prepareG2Busy = false;
              acceptanceContractData = null;
              seamReceiptsData = null;
              l3CriteriaRequestsData = null;
              l3CriteriaMetaData = null;
              runtimeStatusData = null;
              descopingData = null;
              syncControlActionButtons();
              await refreshSession();
              connectSSE(currentProjectId);
            }
          } else {
            clearL2StaleProjectView(msg.project_id);
          }
        } catch (err) {
          showToast(err.message, "error");
        }
      } else if (msg.type === "studio:shown") {
        studioLayerActive = true;
        await Promise.all([refreshProjectsList().catch(() => {}), loadEnginePlugins().catch(() => {})]);
        if (EXECUTION_ENTRY) {
          if (currentProjectId) executionBoard.open(currentProjectId, null);
        } else {
          if (currentProjectId) {
            await refreshSession().catch(() => {});
            connectSSE(currentProjectId);
          }
          if (sessionData && document.getElementById("tab-dag")?.classList.contains("active")) {
            requestAnimationFrame(() => redrawActiveDagEdges());
          }
        }
        emitL2State();
      } else if (msg.type === "studio:live-status-changed") {
        if (EXECUTION_ENTRY) return;
        if (!currentProjectId || (msg.project_id && msg.project_id !== currentProjectId)) return;
        if (!msg.live_status || typeof msg.live_status !== "object") return;
        studioLayerActive = true;
        if (!_shouldAcceptL3LiveSnapshot(msg.live_status, currentProjectId)) return;
        l3LiveSnapshot = _adaptL3LiveStatus(msg.live_status);
        _recordL3LiveAccepted(l3LiveSnapshot, currentProjectId);
        try { renderKpis(); } catch {}
        try { renderL2ActionBar(); } catch {}
        try { renderDagView(); } catch {}
        try { renderSideGates(); } catch {}
      } else if (msg.type === "studio:open-cr-modal") {
        if (!EXECUTION_ENTRY) {
          studioLayerActive = true;
          if (msg.project_id && msg.project_id !== currentProjectId && projectsMeta.some((p) => p.project_id === msg.project_id)) {
            currentProjectId = msg.project_id;
            await refreshSession().catch(() => {});
          } else if (currentProjectId && !sessionData) {
            await refreshSession().catch(() => {});
          }
          window.openCrModal(msg.prefill || null);
        }
      } else if (msg.type === "studio:focus-task") {
        if (!EXECUTION_ENTRY) {
          studioLayerActive = true;
          if (msg.project_id && msg.project_id !== currentProjectId && projectsMeta.some((p) => p.project_id === msg.project_id)) {
            currentProjectId = msg.project_id;
            await refreshSession().catch(() => {});
          } else if (currentProjectId && !sessionData) {
            await refreshSession().catch(() => {});
          }
          await focusTaskAndScenarioFromL3({
            taskId: msg.task_id || "",
            reqId: msg.req_id || "",
            groupId: msg.group_id || "",
          });
        }
      } else if (msg.type === "studio:plugins-updated") {
        await loadEnginePlugins().catch(() => {});
        if (!EXECUTION_ENTRY && sessionData) renderSideGates();
      } else if (msg.type === "studio:request-state") {
        emitL2State();
      }
    });
  }
}

// ======================================================================
// v6 架构视图（模块化 DAG 地图）：模块卡片 + 卡片内任务 + 跨模块关联边 + 联调节点
// 纯原生 JS / SVG，无外部依赖；数据来自 topology.architecture（arch-view/v1）。
// 旧项目没有 architecture 字段时由 renderDagView 自动回退到旧拓扑渲染。
// ======================================================================
const ARCH_TIER_ORDER = ["Q3", "Q2", "Q1", "Q0"];
const ARCH_TIER_LABEL = { Q3: "完整交付", Q2: "轻度减重", Q1: "大幅减重", Q0: "延后/裁剪" };
const ARCH_MODULE_STATE_LABEL = { DONE: "已完成", ACTIVE: "进行中", PARTIAL: "部分完成", PENDING: "未开始", EMPTY: "无任务" };
const ARCH_LINK_STATUS_LABEL = { satisfied: "已满足", pending: "待联调", blocked: "受阻", unknown: "未知" };
const ARCH_PROPOSAL_STATUS_LABEL = { pending: "待审批", approved: "已批准", rejected: "已驳回" };
const ARCH_LINK_KINDS = ["contract", "arbitration", "dependency"];
const ARCH_KIND_ZH = { contract: "契约", arbitration: "仲裁", dependency: "依赖" };
const ARCH_IN_FLIGHT = new Set(["RUNNING", "WAITING_VERIFY", "WAITING_DECISION"]);
const ARCH_ACTIVE_GROUP_STATUS = new Set(["DISPATCHED", "TECH_ACCEPTED", "MILESTONE_ACTIVE"]);
const ARCH_SOURCE_LABEL = {
  llm: "LLM 规划",
  llm_repaired: "LLM 规划（已修复）",
  deterministic: "确定性规划",
  mock: "Mock 规划",
  shadow_fallback: "影子回退规划",
  unknown: "未知来源",
};
const ARCH_LAYOUT = {
  cardW: 300, gapX: 28, gapY: 30, padX: 24, padY: 18,
  headH: 84, headGap: 6, rowH: 30, collapsedH: 22, cardPadV: 20, footGap: 4, footH: 24,
  xW: 248, xH: 118, xGapX: 20, xGapY: 18, bandTitleH: 28, bandGap: 30,
  waveTitleH: 30, waveGapY: 24,
  uW: 152, uH: 56, uGapX: 12, uGapY: 10,
  zoomMin: 0.5, zoomMax: 1.6, zoomStep: 0.1,
};
const ARCH_CARD_BASE_H = ARCH_LAYOUT.cardPadV + ARCH_LAYOUT.headH + ARCH_LAYOUT.headGap + ARCH_LAYOUT.footGap + ARCH_LAYOUT.footH; // 138

let archViewState = { focus: null, collapsed: {}, edgeKind: "all", zoom: 1, autoFit: true };

function resetArchViewState() {
  archViewState = { focus: null, collapsed: {}, edgeKind: "all", zoom: 1, autoFit: true };
}

function archArr(v) { return Array.isArray(v) ? v : []; }
function archStr(v, fallback) {
  if (v === null || v === undefined || v === "") return fallback === undefined ? "" : fallback;
  return String(v);
}
function archNum(v, fallback) { const n = Number(v); return Number.isFinite(n) ? n : (fallback || 0); }
function archTier(v) {
  const t = String(v === null || v === undefined ? "" : v).trim().toUpperCase();
  return ARCH_TIER_ORDER.includes(t) ? t : "Q3";
}
function archStateKey(v) {
  const s = String(v === null || v === undefined ? "" : v).toUpperCase().replace(/[^A-Z0-9_]/g, "");
  return s || "PENDING";
}
function archKindKey(kind) {
  const k = String(kind === null || kind === undefined ? "" : kind).toLowerCase();
  return ARCH_LINK_KINDS.includes(k) ? k : "other";
}
function archKindClass(kind) { return archKindKey(kind); }
function archToneClass(state) { return "tone-" + archStateKey(state); }
function archRound(v) { return Math.round(v * 10) / 10; }
function archClamp(v, lo, hi) { return Math.max(lo, Math.min(hi, v)); }
function archShortId(id, maxLen) {
  const s = String(id === null || id === undefined ? "" : id);
  const m = maxLen || 14;
  return s.length > m ? s.slice(0, m - 1) + "…" : s;
}
function archTextWidth(text, size) {
  // 估算像素宽度（中文按 1em、ASCII 按 0.6em），仅用于标签底框。
  const s = String(text === null || text === undefined ? "" : text);
  let w = 0;
  for (const ch of s) w += ch.charCodeAt(0) > 255 ? 1 : 0.6;
  return w * size;
}

// ---------- 归一化：后端 arch-view/v1 → 前端容错模型 ----------

function normalizeArchTask(raw, moduleId) {
  const r = raw && typeof raw === "object" ? raw : {};
  const tid = archStr(r.task_id, "");
  const state = archStateKey(r.state);
  const tier = archTier(r.quality_tier);
  const skip = r.skip && typeof r.skip === "object" ? r.skip : {};
  const done = r.done === true || state === "SUCCEEDED" || skip.waiver === true;
  return {
    task_id: tid,
    title: archStr(r.title, tid),
    kind: archStr(r.kind, ""),
    role: archStr(r.role, ""),
    priority: archStr(r.priority, ""),
    state,
    state_zh: archStr(r.state_zh, state),
    quality_tier: tier,
    quality_tier_label: ARCH_TIER_LABEL[tier],
    descoped: r.descoped === true || tier !== "Q3",
    group_id: r.group_id === null || r.group_id === undefined || r.group_id === "" ? null : String(r.group_id),
    group_status: archStr(r.group_status, ""),
    in_flight: r.in_flight === true || ARCH_IN_FLIGHT.has(state),
    done,
    failed: r.failed === true || state === "FAILED",
    blocked: r.blocked === true || state === "BLOCKED",
    blocked_by: archArr(r.blocked_by).map(String),
    depends_on: archArr(r.depends_on).map(String),
    estimate_hours: Number.isFinite(Number(r.estimate_hours)) ? Number(r.estimate_hours) : null,
    gdd_ref: archStr(r.gdd_ref, ""),
    dev_stage: archStr(r.dev_stage, ""),
    is_xintegr: r.is_xintegr === true,
    // v6.2 只读顺序投影：seq=模块内依赖批次（同批可并行），order=模块内展示全序。
    seq: Number.isFinite(Number(r.seq)) && Number(r.seq) > 0 ? Math.floor(Number(r.seq)) : null,
    order: Number.isFinite(Number(r.order)) && Number(r.order) > 0 ? Math.floor(Number(r.order)) : null,
    intra_depends_on: archArr(r.intra_depends_on).map(String),
    cross_depends_on: archArr(r.cross_depends_on).filter((x) => x && typeof x === "object").map((x) => ({ task_id: archStr(x.task_id, ""), module_id: archStr(x.module_id, "") })),
    skip_waiver: skip.waiver === true,
    skip_reason: archStr(skip.reason, ""),
    micro_steps: archArr(r.micro_steps).map(String),
    substeps: archArr(r.substeps).map(String),
    acceptance_focus: archArr(r.acceptance_focus).map(String),
    rationale: archStr(r.rationale, ""),
    module_id: moduleId || null,
    raw: r,
  };
}

function archDeriveModuleState(total, done, running, failed, activeGroup) {
  if (!total) return "EMPTY";
  if (done >= total) return "DONE";
  if (running > 0 || activeGroup > 0 || (done > 0 && failed === 0)) return "ACTIVE";
  if (done > 0 || failed > 0) return "PARTIAL";
  return "PENDING";
}

function normalizeArchModule(raw, index) {
  const r = raw && typeof raw === "object" ? raw : {};
  const rawTasks = archArr(r.tasks).filter((t) => t && typeof t === "object");
  const byId = new Map(rawTasks.map((t) => [String(t.task_id), t]));
  const ids = archArr(r.task_ids).map(String).filter(Boolean);
  if (!ids.length) for (const t of rawTasks) if (t.task_id) ids.push(String(t.task_id));
  const seen = new Set();
  const tasks = [];
  for (const tid of ids) {
    if (seen.has(tid)) continue;
    seen.add(tid);
    const t = byId.get(tid);
    if (t) tasks.push(normalizeArchTask(t, archStr(r.module_id, "")));
    else {
      tasks.push(normalizeArchTask({ task_id: tid, title: tid, state: "MISSING", state_zh: "未找到" }, archStr(r.module_id, "")));
    }
  }
  const total = tasks.length;
  const done = tasks.filter((t) => t.done).length;
  const running = tasks.filter((t) => t.in_flight).length;
  const failed = tasks.filter((t) => t.failed).length;
  const blocked = tasks.filter((t) => t.blocked).length;
  const descoped = tasks.filter((t) => t.descoped).length;
  let state = archStateKey(r.state);
  if (!["DONE", "ACTIVE", "PARTIAL", "PENDING", "EMPTY"].includes(state)) {
    state = archDeriveModuleState(total, done, running, failed, 0);
  }
  let progress = Number(r.progress_pct);
  if (!Number.isFinite(progress)) progress = total ? Math.round((done / total) * 100) : 0;
  const module_id = archStr(r.module_id, `M${String(index + 1).padStart(2, "0")}`);
  // 后端 architecture 视图给 group_ids:[...] + group_status:{gid: status}；旧/手写数据可能给 groups:[{group_id}]。
  // 两者都兼容，并在缺失时从任务自身的 group_id 兜底，保证模块卡片能显示真实执行组而不是误报「未入执行组」。
  const rawGroups = archArr(r.groups).map((g) => (typeof g === "string" ? g : archStr(g && g.group_id, ""))).filter(Boolean);
  const rawGroupIds = archArr(r.group_ids).map(String).filter(Boolean);
  const taskGroups = tasks.map((t) => t.group_id).filter(Boolean);
  const groupIds = Array.from(new Set([...rawGroups, ...rawGroupIds, ...taskGroups]));
  const gsMap = r.group_status && typeof r.group_status === "object" && !Array.isArray(r.group_status) ? r.group_status : {};
  const liveGroups = groupIds.filter((gid) => ARCH_ACTIVE_GROUP_STATUS.has(String(gsMap[gid] || "").toUpperCase()));
  const groupStatusText = typeof r.group_status === "string" ? r.group_status : "";
  const xintegrIds = archArr(r.xintegr_ids).map(String).filter(Boolean);
  return {
    module_id,
    title: archStr(r.title, module_id),
    gdd_ref: archStr(r.gdd_ref, ""),
    pillar: archStr(r.pillar, ""),
    priority: archStr(r.priority, ""),
    core: r.core === true,
    summary: archStr(r.summary, ""),
    state,
    total,
    done,
    running,
    failed,
    blocked,
    descoped,
    progress_pct: archClamp(Math.round(progress), 0, 100),
    task_ids: tasks.map((t) => t.task_id),
    tasks,
    groups: groupIds,
    group_ids: groupIds,
    live_groups: liveGroups,
    group_status: groupStatusText,
    group_status_map: gsMap,
    xintegr_ids: xintegrIds,
    // v6.2 模块顺序/波次（只读投影；旧后端缺失时由前端按依赖兜底推导）。
    plan_index: Number.isFinite(Number(r.plan_index)) ? Number(r.plan_index) : index,
    wave: Number.isFinite(Number(r.wave)) ? Math.max(0, Math.floor(Number(r.wave))) : null,
    wave_label: archStr(r.wave_label, ""),
    order: Number.isFinite(Number(r.order)) && Number(r.order) > 0 ? Math.floor(Number(r.order)) : null,
    module_depends_on: archArr(r.module_depends_on).map(String).filter(Boolean),
    module_blocks: archArr(r.module_blocks).map(String).filter(Boolean),
    cyclic: r.cyclic === true,
    task_order: archArr(r.task_order).map(String).filter(Boolean),
    task_batches: archArr(r.task_batches).filter((b) => b && typeof b === "object").map((b) => ({ seq: Number(b.seq) || 1, label: archStr(b.label, ""), task_ids: archArr(b.task_ids).map(String), parallel: b.parallel === true })),
    pilot_role: archStr(r.pilot_role, ""),
    pilot: r.pilot === true,
    raw: r,
  };
}

function normalizeArchXintegr(raw, index) {
  const r = raw && typeof raw === "object" ? raw : {};
  const node_id = archStr(r.node_id, `XINTEG-${index + 1}`);
  const triggers = archArr(r.triggers).filter((t) => t && typeof t === "object").map((t) => ({
    task_id: archStr(t.task_id, ""),
    title: archStr(t.title, ""),
    state: archStateKey(t.state),
    done: t.done === true || archStateKey(t.state) === "SUCCEEDED",
  }));
  const state = archStateKey(r.state);
  return {
    node_id,
    title: archStr(r.title, node_id),
    module_ids: archArr(r.module_ids).map(String).filter(Boolean),
    canonical_module_ids: [],
    trigger_task_ids: archArr(r.trigger_task_ids).map(String).filter(Boolean),
    triggers,
    state,
    state_zh: archStr(r.state_zh, state),
    status_zh: archStr(r.status_zh, state),
    symbols: archArr(r.symbols).map(String),
    checks: archArr(r.checks).map(String),
    rationale: archStr(r.rationale, ""),
    depends_on: archArr(r.depends_on).map(String),
    group_id: r.group_id === null || r.group_id === undefined || r.group_id === "" ? null : String(r.group_id),
    gdd_refs: archArr(r.gdd_refs).map(String),
    total: archNum(r.total, 0),
    done: archNum(r.done, 0),
    running: archNum(r.running, 0),
    failed: archNum(r.failed, 0),
    seam_receipt: r.seam_receipt || null,
    receipt_status: archStr(r.receipt_status || (r.seam_receipt && r.seam_receipt.status) || "", ""),
    head_tree_sha256: archStr(r.head_tree_sha256 || (r.seam_receipt && r.seam_receipt.head_tree_sha256) || "", ""),
    seam_runner_code_digest: archStr(r.seam_runner_code_digest || (r.seam_receipt && r.seam_receipt.seam_runner_code_digest) || "", ""),
    check_records: archArr(r.check_records || (r.seam_receipt && r.seam_receipt.check_records)),
    diagnosis: r.diagnosis || null,
    raw: r,
  };
}

function normalizeArchLink(raw, index) {
  const r = raw && typeof raw === "object" ? raw : {};
  const kind = archStr(r.kind, "dependency").toLowerCase() || "dependency";
  const status = ["satisfied", "pending", "blocked", "unknown"].includes(String(r.status || "")) ? String(r.status) : "unknown";
  return {
    link_id: archStr(r.link_id, `XL-${String(index + 1).padStart(3, "0")}`),
    from_task: archStr(r.from_task, ""),
    to_task: archStr(r.to_task, ""),
    from_module: archStr(r.from_module, ""),
    to_module: archStr(r.to_module, ""),
    kind,
    symbols: archArr(r.symbols).map(String),
    rationale: archStr(r.rationale, ""),
    hard: r.hard === true || (r.hard !== false && kind === "dependency"),
    status,
    status_zh: archStr(r.status_zh, ARCH_LINK_STATUS_LABEL[status] || status),
    from_state: archStr(r.from_state, "MISSING"),
    to_state: archStr(r.to_state, "MISSING"),
  };
}

function normalizeArchProposal(raw, index) {
  const r = raw && typeof raw === "object" ? raw : {};
  const status = ["pending", "approved", "rejected"].includes(String(r.status || "")) ? String(r.status) : "pending";
  const changes = archArr(r.changes).filter((c) => c && typeof c === "object").map((c) => ({
    task_id: archStr(c.task_id, ""),
    from_tier: archTier(c.from_tier),
    to_tier: archTier(c.to_tier),
    reason: archStr(c.reason || c.note || c.rationale || c.detail, ""),
    hours_factor: c.hours_factor === null || c.hours_factor === undefined ? null : c.hours_factor,
  }));
  const taskIds = Array.from(new Set([...archArr(r.task_ids).map(String), ...changes.map((c) => c.task_id)].filter(Boolean)));
  return {
    proposal_id: archStr(r.proposal_id, `PROP-${String(index + 1).padStart(3, "0")}`),
    status,
    status_zh: archStr(r.status_zh, ARCH_PROPOSAL_STATUS_LABEL[status] || status),
    changes,
    task_ids: taskIds,
    change_count: changes.length,
    authorization: archStr(r.authorization, ""),
    rationale: archStr(r.rationale || r.reason || r.summary || "", ""),
  };
}

function resolveArchModuleId(arch, ref) {
  const s = archStr(ref, "");
  if (!s || !arch || !Array.isArray(arch.modules)) return "";
  const hit = arch.modules.find((m) => m.module_id === s || (m.gdd_ref && m.gdd_ref === s));
  return hit ? hit.module_id : "";
}

function archXintegrModuleIds(arch, x) {
  const out = [];
  const push = (id) => { if (id && !out.includes(id)) out.push(id); };
  for (const ref of archArr(x.module_ids)) push(resolveArchModuleId(arch, ref));
  for (const ref of archArr(x.canonical_module_ids)) push(resolveArchModuleId(arch, ref));
  if (arch && Array.isArray(arch.modules)) {
    for (const tid of archArr(x.trigger_task_ids)) {
      const mod = arch.modules.find((m) => m.task_ids.includes(tid));
      if (mod) push(mod.module_id);
    }
  }
  return out;
}

function archLegacyNodes(arch) {
  const xIds = new Set(archArr(arch.xintegr).map((x) => x.node_id));
  return archArr(arch.unassigned).filter((t) => !xIds.has(t.task_id));
}

/* ======================================================================
 * v6 架构规划（planning）占位 / 自动触发 / 轮询状态机
 * ----------------------------------------------------------------------
 * 后端契约：GET /api/projects/{pid}/topology 响应新增兄弟键 planning（不在 architecture 内）：
 *   { status: "ready"|"planning"|"missing"|"failed", planning: bool, architecture_enabled: bool,
 *     can_generate: bool, error: string|null, backfill_mode: "full"|"visual_only"|null,
 *     source, fallback_reason, model, provider, mode, started_at, finished_at }
 * 触发：POST /api/projects/{pid}/architecture/plan，body {} 或 {force:true}，返回同形状 planning。
 * 行为：
 *   ready + architecture       → 正常渲染模块化 DAG；backfill_mode=visual_only 时顶部只读横幅。
 *   missing + can_generate     → 自动 POST 一次（按 pid 去重）→ 轮询 topology（2.5s）→ ready/failed。
 *   planning                   → 加载占位 + 轮询。
 *   failed                     → 错误信息 + 「重试规划」（POST {force:true}）。
 *   missing + !can_generate    → 回退旧拓扑 + 提示“模块化架构规划未启用（dag_architect.mode=off）”。
 *   旧后端没有 planning 键      → 保持原行为，静默回退旧拓扑（legacy）。
 * 只读前端状态，不写 session；不调用除 planning 契约以外的接口。
 * ====================================================================== */

function normalizePlanning(raw) {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  const statusRaw = archStr(raw.status, "missing");
  const status = ["ready", "planning", "missing", "failed"].includes(statusRaw) ? statusRaw : "missing";
  const backfill = archStr(raw.backfill_mode, "");
  const optStr = (v) => (v == null || v === "" ? null : String(v));
  return {
    status,
    planning: raw.planning === true || status === "planning",
    architecture_enabled: raw.architecture_enabled !== false,
    can_generate: raw.can_generate === true,
    can_replan: typeof raw.can_replan === "boolean" ? raw.can_replan : null,
    replan_blocked: raw.replan_blocked === true,
    replan_blocked_reason: optStr(raw.replan_blocked_reason),
    error: optStr(raw.error),
    backfill_mode: backfill === "full" || backfill === "visual_only" ? backfill : null,
    source: optStr(raw.source),
    fallback_reason: optStr(raw.fallback_reason),
    model: optStr(raw.model),
    provider: optStr(raw.provider),
    mode: optStr(raw.mode),
    started_at: optStr(raw.started_at),
    finished_at: optStr(raw.finished_at),
  };
}

function archIsVisualOnly(arch, planning) {
  return Boolean(
    (planning && planning.backfill_mode === "visual_only") ||
      (arch && (arch.backfill_mode === "visual_only" || arch.backfill === "visual_only" || arch.backfill === true || arch.executable === false))
  );
}

// 纯函数：决定架构视图此刻应显示什么。返回 { kind, title, detail, error?, readonly, planning }。
// kind: architecture | legacy | disabled | auto | triggering | planning | loading | failed
function resolveArchPlanUi(arch, planning, opts) {
  const o = opts || {};
  const inflight = Boolean(o.inflight);
  const error = o.error ? String(o.error) : "";
  const autoAttempted = Boolean(o.autoAttempted);
  const readonly = archIsVisualOnly(arch, planning);
  if (arch) return { kind: "architecture", readonly, planning: planning || null };
  if (!planning) return { kind: "legacy", planning: null };
  const status = planning.status;
  if (error) {
    return {
      kind: "failed",
      title: ARCH_PLAN_TEXT.failedTitle,
      detail: "规划请求未成功；可点击「重试规划」再次尝试，或等待页面自动重试。",
      error,
      readonly: false,
      planning,
      canRetry: true,
      autoAttempted,
    };
  }
  if (inflight) {
    return {
      kind: "triggering",
      title: status === "failed" ? ARCH_PLAN_TEXT.retrigger : ARCH_PLAN_TEXT.auto,
      detail: ARCH_PLAN_TEXT.planningSub,
      readonly: false,
      planning,
    };
  }
  if (planning.planning || status === "planning") {
    return { kind: "planning", title: ARCH_PLAN_TEXT.planning, detail: ARCH_PLAN_TEXT.planningSub, readonly: false, planning };
  }
  if (status === "failed") {
    const errText = planning.error || ARCH_PLAN_TEXT.failedFallback;
    return {
      kind: "failed",
      title: ARCH_PLAN_TEXT.failedTitle,
      detail: "LLM 架构规划未产出可用结果；可查看错误后点击「重试规划」。",
      error: errText,
      readonly: false,
      planning,
      canRetry: true,
      autoAttempted,
    };
  }
  if (status === "ready") {
    return {
      kind: "loading",
      title: ARCH_PLAN_TEXT.loading,
      detail: "规划已完成，architecture 字段可能稍后随 /topology 返回；正在等待下一次刷新。",
      readonly: false,
      planning,
    };
  }
  if (status === "missing" && planning.can_generate) {
    return {
      kind: "auto",
      title: autoAttempted ? ARCH_PLAN_TEXT.retrigger : ARCH_PLAN_TEXT.auto,
      detail: autoAttempted
        ? "已触发过自动规划；若长时间无结果，可点击「重新触发规划」再次请求。"
        : ARCH_PLAN_TEXT.planningSub,
      readonly: false,
      planning,
      autoAttempted,
    };
  }
  // missing && !can_generate：架构规划被关闭（dag_architect.mode=off）。
  return {
    kind: "disabled",
    title: ARCH_PLAN_TEXT.disabled,
    detail: "当前项目没有 architecture_plan，且架构规划被关闭；已回退旧版拓扑视图。",
    readonly: false,
    planning,
  };
}

function archPlanMetaHtml(planning) {
  const p = planning || {};
  const bits = [];
  if (p.model) bits.push(`模型 <b>${esc(p.model)}</b>`);
  if (p.provider) bits.push(`提供方 <b>${esc(p.provider)}</b>`);
  if (p.mode) bits.push(`模式 <b>${esc(p.mode)}</b>`);
  if (p.source) bits.push(`来源 <b>${esc(p.source)}</b>`);
  if (p.started_at) bits.push(`开始 <b>${esc(p.started_at)}</b>`);
  if (!bits.length) return "";
  return `<div class="arch-plan-meta" data-arch-plan-meta>${bits.join('<span class="arch-plan-meta-sep">·</span>')}</div>`;
}

// 旧项目规划中 / 失败 / 待触发的 DAG 区域占位卡片。
function buildArchPlanStateHtml(ui) {
  if (!ui || typeof ui !== "object") return "";
  const kind = ui.kind || "legacy";
  const planning = ui.planning || {};
  const busy = kind === "triggering" || kind === "planning" || kind === "loading" || kind === "auto";
  const cls = kind === "failed" ? "is-failed" : busy ? "is-busy" : "";
  let html = `<div class="arch-plan-state arch-plan-${esc(kind)} ${cls}" data-arch-plan-state="${esc(kind)}" role="status" aria-live="polite">`;
  html += `<div class="arch-plan-card">`;
  html += `<div class="arch-plan-icon" aria-hidden="true">${kind === "failed" ? "!" : '<span class="arch-plan-spinner"></span>'}</div>`;
  html += `<div class="arch-plan-body">`;
  html += `<div class="arch-plan-title">${esc(ui.title || "")}</div>`;
  if (ui.detail) html += `<div class="arch-plan-detail">${esc(ui.detail)}</div>`;
  html += archPlanMetaHtml(planning);
  if (kind === "failed") {
    html += `<div class="arch-plan-error" data-arch-plan-error>${esc(ui.error || ui.detail || ARCH_PLAN_TEXT.failedFallback)}</div>`;
    html += `<div class="arch-plan-actions"><button type="button" class="arch-plan-retry" data-arch-plan-retry="force" title="重新请求 LLM 架构规划">重试规划</button><span class="arch-plan-action-tip">将携带 {"force": true} 重新请求 POST /architecture/plan</span></div>`;
  } else if (kind === "auto" && ui.autoAttempted) {
    html += `<div class="arch-plan-actions"><button type="button" class="arch-plan-retry" data-arch-plan-retry="auto" title="再次触发架构规划（force:false）">重新触发规划</button><span class="arch-plan-action-tip">将再次请求 POST /architecture/plan</span></div>`;
  }
  if (kind === "auto" || kind === "triggering" || kind === "planning") {
    html += `<div class="arch-plan-wait">正在等待架构规划返回：页面每 ${Math.round(ARCH_PLAN_POLL_MS / 1000)} 秒自动刷新一次 topology，就绪后自动切换到模块化 DAG。</div>`;
  }
  html += `</div></div></div>`;
  return html;
}

// 架构规划被关闭（mode=off）时的回退提示，拼接在旧拓扑 HTML 之前。
function buildArchPlanNoticeHtml(ui) {
  const planning = (ui && ui.planning) || {};
  const mode = planning.mode ? `（当前 mode=${esc(planning.mode)}）` : "";
  return `<div class="arch-plan-notice" data-arch-plan-state="disabled" role="status">
    <span class="arch-plan-notice-badge">提示</span>
    <span class="arch-plan-notice-text"><b>${esc(ARCH_PLAN_TEXT.disabled)}</b><span class="arch-plan-notice-sub">当前项目没有 architecture_plan${mode}，架构视图已回退旧版拓扑；如需模块化 DAG，请在配置中启用 LLM 架构规划后重新加载。</span></span>
  </div>`;
}

// 旧项目在途补齐（backfill_mode=visual_only）时的只读诊断横幅，插入架构视图顶部。
function buildArchReadonlyBannerHtml() {
  return `<div class="arch-readonly-banner" role="status" data-arch-readonly="visual_only"><span class="arch-readonly-badge">只读诊断视图</span><span class="arch-readonly-text">${esc(ARCH_PLAN_TEXT.readonly)}</span></div>`;
}

// 切换项目时调用：停掉旧项目的轮询并清空归属旧项目的 planning/error（autoAttempted / inflight 按 pid 保留）。
function archPlanActivateProject(pid) {
  const next = pid || null;
  if (archPlanState.pid === next) return;
  archPlanStopPoll();
  archPlanState.pid = next;
  archPlanState.planning = null;
  archPlanState.error = null;
}

// refreshSession 拉到 topology 后调用：把兄弟键 planning 同步进前端状态（没有该键 → null → legacy 回退）。
function archPlanSyncTopology(topo) {
  const raw = topo && typeof topo === "object" ? topo.planning : null;
  const planning = normalizePlanning(raw);
  archPlanState.planning = planning;
  if (planning && (planning.planning || planning.status === "ready" || planning.status === "failed")) {
    archPlanState.error = null;
  }
}

function archPlanCurrentUi() {
  const planning = archPlanState.planning;
  const arch = normalizeArchitecture(topologyMeta, sessionData);
  const pid = currentProjectId;
  const ui = resolveArchPlanUi(arch, planning, {
    inflight: pid ? archPlanState.inflight.has(pid) : false,
    error: archPlanState.error,
    autoAttempted: pid ? archPlanState.autoAttempted.has(pid) : false,
  });
  return { arch, ui, planning };
}

function archPlanRenderCurrent() {
  if (typeof document === "undefined" || !sessionData) return;
  if (dagViewMode !== "architecture") return;
  renderDagView();
}

function archPlanStopPoll() {
  if (archPlanState.pollTimer != null) {
    try {
      archPlanDeps.clearTimer(archPlanState.pollTimer);
    } catch {
      /* ignore */
    }
  }
  archPlanState.pollTimer = null;
  archPlanState.pollRunning = false;
  archPlanState.pollPid = null;
  archPlanState.pollTicks = 0;
  archPlanState.pollGen += 1;
}

// 每 ARCH_PLAN_POLL_MS 调一次 refresh()（浏览器里是 refreshSession），直到 architecture 出现 / failed / 超时。
// 轮询用代数（pollGen）失效：切项目、手动停止后旧定时器回调直接返回，不会串项目。
function archPlanEnsurePoll(pid) {
  if (!pid || pid !== currentProjectId || archPlanState.pid !== pid) return;
  if (archPlanState.pollPid === pid && (archPlanState.pollTimer != null || archPlanState.pollRunning)) return;
  archPlanStopPoll();
  archPlanState.pollPid = pid;
  archPlanState.pollTicks = 0;
  const gen = archPlanState.pollGen;
  const tick = async () => {
    archPlanState.pollTimer = null;
    if (gen !== archPlanState.pollGen || currentProjectId !== pid) return;
    archPlanState.pollTicks += 1;
    if (archPlanState.pollTicks > ARCH_PLAN_POLL_MAX_TICKS) {
      archPlanState.pollRunning = false;
      archPlanState.pollPid = null;
      archPlanState.error = ARCH_PLAN_TEXT.timeout;
      archPlanRenderCurrent();
      return;
    }
    archPlanState.pollRunning = true;
    try {
      await archPlanDeps.refresh();
    } catch {
      // 轮询失败不立刻报错：后台规划可能仍在进行，下一拍继续；占位由 render 驱动。
    }
    if (gen !== archPlanState.pollGen || currentProjectId !== pid) return;
    archPlanState.pollRunning = false;
    const planning = archPlanState.planning;
    const arch = normalizeArchitecture(topologyMeta, sessionData);
    const keep =
      !arch &&
      !archPlanState.error &&
      Boolean(planning) &&
      (planning.planning ||
        planning.status === "planning" ||
        planning.status === "ready" ||
        (planning.status === "missing" && planning.can_generate && archPlanState.autoAttempted.has(pid)));
    if (keep) {
      archPlanState.pollTimer = archPlanDeps.setTimer(tick, ARCH_PLAN_POLL_MS);
    } else {
      archPlanState.pollPid = null;
      archPlanState.pollTicks = 0;
    }
    archPlanRenderCurrent();
  };
  archPlanState.pollTimer = archPlanDeps.setTimer(tick, ARCH_PLAN_POLL_MS);
}

// refreshSession 末尾调用：按最新 planning 决定是否自动触发、继续轮询或停止。
function archPlanAfterRefresh(pid) {
  if (!pid || pid !== currentProjectId) return;
  if (archPlanState.pid !== pid) return;
  const planning = archPlanState.planning;
  const arch = normalizeArchitecture(topologyMeta, sessionData);
  if (arch || !planning || archPlanState.error) {
    archPlanStopPoll();
    return;
  }
  if (planning.planning || planning.status === "planning") {
    archPlanEnsurePoll(pid);
    return;
  }
  if (planning.status === "failed") {
    archPlanStopPoll();
    return;
  }
  if (planning.status === "ready") {
    // 规划已完成但 architecture 尚未随本次 topology 返回：下一拍 topology 应带上。
    archPlanEnsurePoll(pid);
    return;
  }
  if (planning.status === "missing" && planning.can_generate) {
    if (!archPlanState.autoAttempted.has(pid) && !archPlanState.inflight.has(pid)) {
      archPlanState.autoAttempted.add(pid);
      archPlanTrigger(pid, { force: false });
    } else {
      archPlanEnsurePoll(pid);
    }
    return;
  }
  archPlanStopPoll();
}

// POST /api/projects/{pid}/architecture/plan。同一 pid 只允许一个在途请求。
async function archPlanTrigger(pid, opts) {
  const o = opts || {};
  if (!pid || pid !== currentProjectId || archPlanState.pid !== pid) return null;
  if (archPlanState.inflight.has(pid)) return null;
  archPlanState.inflight.add(pid);
  archPlanState.error = null;
  archPlanRenderCurrent();
  let resp = null;
  try {
    resp = await archPlanDeps.post(`/api/projects/${encodeURIComponent(pid)}/architecture/plan`, { force: Boolean(o.force) });
    if (pid !== currentProjectId) return resp;
    const next = normalizePlanning(resp);
    if (next) {
      archPlanState.planning = next;
      if (topologyMeta && typeof topologyMeta === "object") topologyMeta.planning = resp;
    }
    if (!next || next.planning || next.status === "planning") {
      archPlanEnsurePoll(pid);
    } else if (next.status === "ready") {
      // 规划非常快：POST 直接返回 ready，立刻刷新 topology 取 architecture。
      archPlanState.inflight.delete(pid);
      try {
        await archPlanDeps.refresh();
      } catch {
        /* 下一次轮询/刷新再取 */
      }
      if (pid !== currentProjectId) return resp;
      if (!normalizeArchitecture(topologyMeta, sessionData)) archPlanEnsurePoll(pid);
      return resp;
    } else if (next.status === "missing" && next.can_generate) {
      archPlanEnsurePoll(pid);
    } else {
      archPlanStopPoll();
    }
  } catch (err) {
    if (pid === currentProjectId && archPlanState.pid === pid) {
      archPlanState.error = String((err && err.message) || "架构规划请求失败");
      archPlanStopPoll();
    }
  } finally {
    archPlanState.inflight.delete(pid);
    if (pid === currentProjectId) archPlanRenderCurrent();
  }
  return resp;
}

// 「重试规划」按钮：force=true → POST {force:true}；auto=true → POST {force:false}。
function archPlanRetry(pid, force) {
  if (!pid || pid !== currentProjectId || archPlanState.pid !== pid) return null;
  if (archPlanState.inflight.has(pid)) return null;
  if (force) archPlanState.autoAttempted.add(pid);
  archPlanState.error = null;
  return archPlanTrigger(pid, { force: Boolean(force) });
}

function bindArchPlanActions(root) {
  if (!root || typeof root.querySelectorAll !== "function") return;
  root.querySelectorAll("[data-arch-plan-retry]").forEach((btn) => {
    if (btn.__archPlanBound) return;
    btn.__archPlanBound = true;
    btn.addEventListener("click", () => {
      const mode = btn.getAttribute("data-arch-plan-retry") === "force" ? "force" : "auto";
      const pid = currentProjectId;
      if (!pid) return;
      archPlanRetry(pid, mode === "force");
    });
  });
}

// node 单测用：注入当前项目/拓扑/session/视图模式与状态（浏览器不使用）。
function archPlanTestSetContext(patch) {
  const p = patch || {};
  if (p.resetTimers) archPlanStopPoll();
  if ("projectId" in p) currentProjectId = p.projectId;
  if ("topologyMeta" in p) topologyMeta = p.topologyMeta;
  if ("sessionData" in p) sessionData = p.sessionData;
  if ("dagViewMode" in p) dagViewMode = p.dagViewMode;
  if ("planning" in p) archPlanState.planning = normalizePlanning(p.planning);
  if ("pid" in p) archPlanState.pid = p.pid;
  if ("error" in p) archPlanState.error = p.error;
  if ("autoAttempted" in p) archPlanState.autoAttempted = new Set(p.autoAttempted || []);
  if ("inflight" in p) archPlanState.inflight = new Set(p.inflight || []);
}

// 数据来源：GET /api/projects/{pid}/topology 响应体——本项目读取 topologyMeta.architecture
// （即接口返回的 data.architecture，arch-view/v1）；旧项目没有该字段时返回 null 回退旧视图。
function normalizeArchitecture(topologyMeta, sessionData) {
  const raw = topologyMeta && typeof topologyMeta === "object" ? topologyMeta.architecture : null;
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  const rawModules = archArr(raw.modules).filter((m) => m && typeof m === "object");
  if (!rawModules.length) return null;

  const modules = [];
  const usedIds = new Set();
  rawModules.forEach((rm, i) => {
    const mod = normalizeArchModule(rm, i);
    let mid = mod.module_id;
    let n = 2;
    while (usedIds.has(mid)) { mid = `${mod.module_id}-${n}`; n += 1; }
    usedIds.add(mid);
    mod.module_id = mid;
    mod.tasks.forEach((t) => { t.module_id = mid; });
    modules.push(mod);
  });

  const xintegr = archArr(raw.xintegr).filter((x) => x && typeof x === "object").map(normalizeArchXintegr).filter((x) => x.node_id);
  const crossLinks = archArr(raw.cross_links).filter((l) => l && typeof l === "object").map(normalizeArchLink).filter((l) => l.from_task || l.to_task);
  const unassigned = archArr(raw.unassigned).filter((t) => t && typeof t === "object").map((t) => normalizeArchTask(t, null));

  // 防御：实时 session 里存在、但视图任何位置都没放的任务，补进兼容节点，绝不丢任务。
  if (sessionData && sessionData.tasks && typeof sessionData.tasks === "object") {
    const seen = new Set();
    for (const m of modules) for (const t of m.tasks) seen.add(t.task_id);
    for (const t of unassigned) seen.add(t.task_id);
    for (const x of xintegr) seen.add(x.node_id);
    for (const tid of Object.keys(sessionData.tasks)) {
      if (seen.has(tid)) continue;
      const live = sessionData.tasks[tid] || {};
      const isX = String(tid).toUpperCase().startsWith("XINTEG") || String(live.kind || "").toUpperCase() === "XINTEG";
      unassigned.push(normalizeArchTask({
        task_id: tid, title: live.title || tid, kind: live.kind || "", role: live.role || "",
        priority: live.priority || "", state: live.state || "PENDING", depends_on: live.depends_on || [],
        estimate_hours: live.estimate_hours, gdd_ref: live.gdd_ref, dev_stage: live.dev_stage,
        is_xintegr: isX,
        group_id: live.group_id || null, quality_tier: live.quality_tier || "Q3",
      }, null));
    }
  }

  // 联调节点 → 规范模块（module_id 或 gdd_ref 引用都能解析；再按触发器任务归属补充）
  for (const x of xintegr) {
    x.canonical_module_ids = archXintegrModuleIds({ modules }, x);
    if (!x.triggers.length) {
      x.triggers = x.trigger_task_ids.map((tid) => {
        const live = sessionData && sessionData.tasks ? sessionData.tasks[tid] : null;
        return {
          task_id: tid, title: live ? String(live.title || "") : "",
          state: live ? archStateKey(live.state) : "MISSING",
          done: Boolean(live && (archStateKey(live.state) === "SUCCEEDED" || (live.skip && live.skip.waiver === true))),
        };
      });
    }
    x.total = x.trigger_task_ids.length;
    x.done = x.triggers.filter((t) => t.done).length;
    x.running = x.triggers.filter((t) => ARCH_IN_FLIGHT.has(t.state)).length;
    x.failed = x.triggers.filter((t) => t.state === "FAILED").length;
  }
  for (const m of modules) {
    const hit = xintegr
      .filter((x) => x.canonical_module_ids.includes(m.module_id) || x.trigger_task_ids.some((tid) => m.task_ids.includes(tid)))
      .map((x) => x.node_id);
    m.xintegr_ids = Array.from(new Set([...m.xintegr_ids, ...hit]));
  }

  // v6.2：只读顺序投影（波次/模块内批次）。后端 /topology 已给 ordering 时直接沿用；
  // 旧后端或手工 fixture 缺失时按「任务跨模块 depends_on + 硬 dependency 关联」兜底推导。
  const ordering = applyArchOrdering(modules, crossLinks, raw.ordering || null);

  const allTasks = [...modules.flatMap((m) => m.tasks), ...unassigned];

  // 质量档：后端给出 tiers；缺失时按任务 quality_tier 反推。
  const rawTiers = raw.tiers && typeof raw.tiers === "object" ? raw.tiers : {};
  const tiers = {};
  for (const tier of ARCH_TIER_ORDER) {
    const pool = allTasks.filter((t) => t.quality_tier === tier).map((t) => t.task_id);
    const rt = rawTiers[tier] && typeof rawTiers[tier] === "object" ? rawTiers[tier] : null;
    const rawIds = rt ? archArr(rt.task_ids).map(String) : [];
    const rawCount = rt && Number.isFinite(Number(rt.count)) ? Number(rt.count) : null;
    const count = rawCount === null ? pool.length : rawCount;
    const ids = Array.from(new Set([...pool, ...rawIds]));
    // 借 tiers.task_ids 修正任务上的档位标记（弱数据兜底）
    for (const tid of ids) {
      const t = allTasks.find((x) => x.task_id === tid);
      if (t && t.quality_tier === "Q3" && tier !== "Q3") {
        t.quality_tier = tier;
        t.quality_tier_label = ARCH_TIER_LABEL[tier];
        t.descoped = true;
      }
    }
    tiers[tier] = {
      tier,
      label: (rt && archStr(rt.label, ARCH_TIER_LABEL[tier])) || ARCH_TIER_LABEL[tier],
      count,
      task_ids: ids,
    };
  }

  const rawDesc = raw.descoping && typeof raw.descoping === "object" ? raw.descoping : {};
  const proposals = archArr(rawDesc.proposals).map(normalizeArchProposal);
  const pendingProposals = proposals.filter((p) => p.status === "pending");
  const descopedTasks = allTasks.filter((t) => t.descoped);
  const descopedCountRaw = Number(rawDesc.descoped_count);
  const descopedCount = Number.isFinite(descopedCountRaw) ? descopedCountRaw : descopedTasks.length;
  const pendingRaw = Number(rawDesc.pending_count);
  const pendingCount = Number.isFinite(pendingRaw) ? pendingRaw : pendingProposals.length;
  const descoping = {
    active: rawDesc.active === true || descopedCount > 0 || proposals.length > 0 || Object.keys(rawDesc).length > 0,
    descoped_count: descopedCount,
    pending_count: pendingCount,
    proposals,
    summary: rawDesc.summary && typeof rawDesc.summary === "object" ? rawDesc.summary : {},
    tiers: rawDesc.tiers && typeof rawDesc.tiers === "object" ? rawDesc.tiers : {},
  };

  const arbitration = archArr(raw.arbitration).filter((a) => a && typeof a === "object").map((a) => ({
    participants: archArr(a.participants).map(String),
    module_ids: archArr(a.module_ids).map(String),
    constraint: archStr(a.constraint, ""),
    source: archStr(a.source, ""),
  }));

  const xintegrDone = xintegr.filter((x) => x.state === "SUCCEEDED").length;
  const stats = {
    modules_total: modules.length,
    modules_done: modules.filter((m) => m.state === "DONE").length,
    modules_active: modules.filter((m) => m.state === "ACTIVE").length,
    modules_partial: modules.filter((m) => m.state === "PARTIAL").length,
    modules_pending: modules.filter((m) => m.state === "PENDING").length,
    modules_empty: modules.filter((m) => m.state === "EMPTY").length,
    tasks_total: allTasks.length,
    tasks_done: allTasks.filter((t) => t.done).length,
    tasks_running: allTasks.filter((t) => t.in_flight).length,
    tasks_failed: allTasks.filter((t) => t.failed).length,
    xintegr_total: xintegr.length,
    xintegr_done: xintegrDone,
    descoped_tasks: descopedCount,
    unassigned_total: unassigned.length,
    missing_tasks: [...modules.flatMap((m) => m.tasks), ...unassigned].filter((t) => t.state === "MISSING").length,
    cross_link_count: crossLinks.length,
    arbitration_count: arbitration.length,
  };

  return {
    schema_version: archStr(raw.schema_version, "arch-view/v1"),
    source: archStr(raw.source, "unknown"),
    arch_schema_version: archStr(raw.arch_schema_version, ""),
    // 后端拓扑投影：legacy 回填视图 executable=False（只读诊断）；真实/LLM 规划 True。
    executable: typeof raw.executable === "boolean" ? raw.executable : null,
    backfill: raw.backfill === true || raw.backfill === "visual_only" || archStr(raw.backfill_mode, "") === "visual_only",
    // 旧项目在途补齐标记来自 /topology 的兄弟键 planning.backfill_mode（architecture 自身同名字段兼容优先）。
    backfill_mode:
      archStr(raw.backfill_mode, "") ||
      (typeof raw.backfill === "string" ? raw.backfill : "") ||
      (topologyMeta && typeof topologyMeta.planning === "object" && topologyMeta.planning
        ? archStr(topologyMeta.planning.backfill_mode, "")
        : ""),
    strategy_summary: archStr(raw.strategy_summary, ""),
    project_id: archStr(raw.project_id, ""),
    spec_version: archStr(raw.spec_version, ""),
    fallback_reason: raw.fallback_reason ? String(raw.fallback_reason) : null,
    risks: archArr(raw.risks)
      .map((item) => {
        if (item && typeof item === "object") {
          const summary = String(item.summary || item.risk || item.title || item.description || item.text || "").trim();
          const mitigation = String(item.mitigation || item.action || item.workaround || "").trim();
          if (summary && mitigation) return `${summary}（缓解：${mitigation}）`;
          if (summary) return summary;
          if (mitigation) return `缓解：${mitigation}`;
          return Object.entries(item)
            .filter(([, v]) => v !== null && v !== undefined && String(v).trim() !== "")
            .map(([k, v]) => `${k}: ${v}`)
            .join(" · ");
        }
        const s = String(item ?? "").trim();
        if (s.startsWith("{") && s.endsWith("}")) {
          const mSum = s.match(/['"](?:summary|risk|title|description)['"]\s*:\s*['"]([^'"]+)['"]/);
          const mMit = s.match(/['"](?:mitigation|action|workaround)['"]\s*:\s*['"]([^'"]+)['"]/);
          if (mSum && mMit) return `${mSum[1]}（缓解：${mMit[1]}）`;
          if (mSum) return mSum[1];
        }
        return s;
      })
      .filter(Boolean),
    modules,
    unassigned,
    xintegr,
    cross_links: crossLinks,
    arbitration,
    tiers,
    descoping,
    pilot: raw.pilot && typeof raw.pilot === "object" ? raw.pilot : null,
    stats,
    ordering,
  };
}

// ---------- 跨模块关联聚合 + 分层布局 + 边几何 ----------

function applyArchOrdering(modules, crossLinks, rawOrdering) {
  const mods = archArr(modules);
  const raw = rawOrdering && typeof rawOrdering === "object" ? rawOrdering : {};
  const planPos = new Map(mods.map((m, i) => [m.module_id, i]));
  const taskToMod = new Map();
  mods.forEach((m) => m.tasks.forEach((t) => taskToMod.set(t.task_id, m.module_id)));
  const depMap = new Map();
  const addDep = (fm, tm) => {
    if (!fm || !tm || fm === tm || !planPos.has(fm) || !planPos.has(tm)) return;
    depMap.set(fm + "\u0001" + tm, [fm, tm]);
  };
  mods.forEach((m) => m.tasks.forEach((t) => archArr(t.depends_on).forEach((d) => {
    const dm = taskToMod.get(String(d));
    if (dm) addDep(dm, m.module_id);
  })));
  for (const l of archArr(crossLinks)) {
    // 只有硬依赖决定波次；contract / arbitration 等软关联永不参与分层。
    if (archKindKey(l.kind) !== "dependency" || l.hard === false) continue;
    const fm = resolveArchModuleId({ modules: mods }, l.from_module) || taskToMod.get(l.from_task);
    const tm = resolveArchModuleId({ modules: mods }, l.to_module) || taskToMod.get(l.to_task);
    addDep(fm, tm);
  }
  const deps = [...depMap.values()];
  const cyclic = new Set(archArr(raw.cyclic_modules).map(String));
  const rawWaves = archArr(raw.waves);
  let waveOf = new Map();
  for (const w of rawWaves) {
    if (!w || typeof w !== "object") continue;
    const wn = Number.isFinite(Number(w.wave)) ? Math.max(0, Number(w.wave)) : 0;
    for (const mid of archArr(w.module_ids)) {
      const rm = resolveArchModuleId({ modules: mods }, mid);
      if (rm) waveOf.set(rm, wn);
    }
  }
  if (!waveOf.size || mods.some((m) => !waveOf.has(m.module_id))) {
    mods.forEach((m) => { if (Number.isFinite(m.wave)) waveOf.set(m.module_id, m.wave); });
  }
  if (!waveOf.size || mods.some((m) => !waveOf.has(m.module_id))) {
    // 前端兜底：Kahn 最长路分层；剩余节点视为循环成员，回落第 0 波（有限、不挂起）。
    waveOf = new Map();
    const adj = new Map(mods.map((m) => [m.module_id, []]));
    const indeg = new Map(mods.map((m) => [m.module_id, 0]));
    for (const [fm, tm] of deps) {
      adj.get(fm).push(tm);
      indeg.set(tm, (indeg.get(tm) || 0) + 1);
    }
    const queue = mods.filter((m) => (indeg.get(m.module_id) || 0) === 0).map((m) => m.module_id);
    queue.sort((a, b) => planPos.get(a) - planPos.get(b));
    const seen = new Set();
    while (queue.length) {
      const u = queue.shift();
      if (seen.has(u)) continue;
      seen.add(u);
      for (const v of adj.get(u) || []) {
        waveOf.set(v, Math.max(waveOf.get(v) || 0, (waveOf.get(u) || 0) + 1));
        indeg.set(v, (indeg.get(v) || 1) - 1);
        if (indeg.get(v) === 0) queue.push(v);
      }
      queue.sort((a, b) => planPos.get(a) - planPos.get(b));
    }
    for (const m of mods) {
      if (!seen.has(m.module_id)) { cyclic.add(m.module_id); waveOf.set(m.module_id, 0); }
    }
  }
  for (const m of mods) {
    if (Number.isFinite(m.wave)) waveOf.set(m.module_id, m.wave);
    if (!waveOf.has(m.module_id)) waveOf.set(m.module_id, 0);
  }
  const ordered = [...mods].sort((a, b) => (waveOf.get(a.module_id) || 0) - (waveOf.get(b.module_id) || 0)
    || (planPos.get(a.module_id) - planPos.get(b.module_id)));
  const depsIn = new Map(mods.map((m) => [m.module_id, []]));
  const depsOut = new Map(mods.map((m) => [m.module_id, []]));
  for (const [fm, tm] of deps) {
    depsOut.get(fm).push(tm);
    depsIn.get(tm).push(fm);
  }
  const orderRank = new Map(ordered.map((m, i) => [m.module_id, i]));
  const sortByOrder = (a, b) => (orderRank.get(a) || 0) - (orderRank.get(b) || 0);
  ordered.forEach((m, i) => {
    const wave = waveOf.get(m.module_id) || 0;
    m.plan_index = Number.isFinite(m.plan_index) ? m.plan_index : planPos.get(m.module_id);
    m.wave = wave;
    m.wave_label = `第 ${wave + 1} 波`;
    m.order = Number.isFinite(m.order) && m.order > 0 ? m.order : i + 1;
    m.cyclic = Boolean(m.cyclic || cyclic.has(m.module_id));
    m.module_depends_on = Array.from(new Set([...archArr(m.module_depends_on), ...depsIn.get(m.module_id)].map(String).filter(Boolean))).sort(sortByOrder);
    m.module_blocks = Array.from(new Set([...archArr(m.module_blocks), ...depsOut.get(m.module_id)].map(String).filter(Boolean))).sort(sortByOrder);
  });
  for (const m of mods) {
    const local = m.tasks;
    const localIdx = new Map(local.map((t, i) => [t.task_id, i]));
    const levels = new Map(local.map((t) => [t.task_id, 1]));
    for (let pass = 0; pass < local.length; pass++) {
      let changed = false;
      for (const t of local) {
        for (const d of archArr(t.depends_on)) {
          if (!localIdx.has(String(d))) continue;
          const cand = Math.min(local.length + 1, (levels.get(String(d)) || 1) + 1);
          if (cand > (levels.get(t.task_id) || 1)) { levels.set(t.task_id, cand); changed = true; }
        }
      }
      if (!changed) break;
    }
    local.forEach((t, i) => {
      const deps2 = archArr(t.depends_on).map(String);
      t.intra_depends_on = deps2.filter((d) => localIdx.has(d));
      t.cross_depends_on = deps2.filter((d) => taskToMod.has(d) && taskToMod.get(d) !== m.module_id).map((d) => ({ task_id: d, module_id: taskToMod.get(d) }));
      if (!Number.isFinite(t.seq) || t.seq <= 0) t.seq = levels.get(t.task_id) || 1;
      if (!Number.isFinite(t.order) || t.order <= 0) t.order = i + 1;
    });
    const sortedTasks = [...local].sort((a, b) => (a.seq || 1) - (b.seq || 1) || (a.order || 0) - (b.order || 0) || (localIdx.get(a.task_id) - localIdx.get(b.task_id)));
    m.task_order = sortedTasks.map((t) => t.task_id);
    const batches = [];
    for (const t of sortedTasks) {
      let b = batches.find((x) => x.seq === (t.seq || 1));
      if (!b) { b = { seq: t.seq || 1, label: `第 ${t.seq || 1} 批`, task_ids: [], parallel: false }; batches.push(b); }
      b.task_ids.push(t.task_id);
      if (b.task_ids.length > 1) b.parallel = true;
    }
    m.task_batches = batches;
  }
  const waveNums = [...new Set(mods.map((m) => m.wave))].sort((a, b) => a - b);
  const waves = waveNums.map((w) => {
    const list = ordered.filter((m) => m.wave === w);
    return { wave: w, label: `第 ${w + 1} 波`, module_ids: list.map((m) => m.module_id), count: list.length };
  });
  return {
    schema_version: archStr(raw.schema_version, "arch-order/v1"),
    method: archStr(raw.method, rawWaves.length ? "dependency_waves" : "frontend_dependency_waves"),
    source: archStr(raw.source, rawWaves.length ? "session_task_depends_on" : "task_depends_on+hard_dependency_links"),
    waves,
    wave_count: waves.length,
    cyclic_modules: Array.from(cyclic).filter((id) => planPos.has(id)).sort(sortByOrder),
    soft_links_ignored: raw.soft_links_ignored !== false,
    note: archStr(raw.note, "波次仅由硬依赖推导；contract/arbitration 为横向关联，不改变顺序；同波模块可并行，任务批次 #n 为模块内依赖层级。"),
  };
}

function aggregateArchLinks(arch) {
  const groups = [];
  const index = new Map();
  for (const link of archArr(arch.cross_links)) {
    const fm = resolveArchModuleId(arch, link.from_module) || resolveArchModuleId(arch, (arch.modules.find((m) => m.task_ids.includes(link.from_task)) || {}).module_id);
    const tm = resolveArchModuleId(arch, link.to_module) || resolveArchModuleId(arch, (arch.modules.find((m) => m.task_ids.includes(link.to_task)) || {}).module_id);
    if (!fm || !tm || fm === tm) continue;
    const key = `${fm}→${tm}`;
    let agg = index.get(key);
    if (!agg) {
      agg = {
        id: `arch-link-${index.size + 1}`, from_module: fm, to_module: tm, links: [],
        kinds: [], symbols: [], hard: false, count: 0, label: "", status: "unknown", status_zh: ARCH_LINK_STATUS_LABEL.unknown,
      };
      index.set(key, agg);
      groups.push(agg);
    }
    agg.links.push(link);
    const k = archKindKey(link.kind);
    if (!agg.kinds.includes(k)) agg.kinds.push(k);
    for (const s of link.symbols) if (!agg.symbols.includes(s)) agg.symbols.push(s);
    if (link.hard) agg.hard = true;
  }
  for (const agg of groups) {
    agg.count = agg.links.length;
    agg.label = agg.kinds.join("/");
    if (agg.links.some((l) => l.status === "blocked")) agg.status = "blocked";
    else if (agg.links.some((l) => l.status === "pending")) agg.status = "pending";
    else if (agg.links.every((l) => l.status === "satisfied")) agg.status = "satisfied";
    else agg.status = "unknown";
    agg.status_zh = ARCH_LINK_STATUS_LABEL[agg.status] || agg.status;
  }
  return groups;
}

function computeArchLayers(modules, aggEdges) {
  const layers = new Map();
  modules.forEach((m) => layers.set(m.module_id, 0));
  const ids = new Set(modules.map((m) => m.module_id));
  // 仅按真实依赖（dependency）分层；contract / arbitration 是横向关联，不参与层级。
  const depEdges = archArr(aggEdges).filter((e) => e.kinds.includes("dependency") && ids.has(e.from_module) && ids.has(e.to_module) && e.from_module !== e.to_module);
  for (let pass = 0; pass < modules.length; pass++) {
    let changed = false;
    for (const e of depEdges) {
      const cand = Math.min(modules.length, (layers.get(e.from_module) || 0) + 1);
      if (cand > (layers.get(e.to_module) || 0)) { layers.set(e.to_module, cand); changed = true; }
    }
    if (!changed) break;
  }
  return layers;
}

function archColumnCount(n) {
  if (n <= 1) return 1;
  if (n <= 2) return n;
  if (n <= 4) return 2;
  if (n <= 9) return 3;
  return 4;
}

function archModuleHeight(mod, collapsed) {
  const rows = collapsed || !mod.tasks.length ? ARCH_LAYOUT.collapsedH : mod.tasks.length * ARCH_LAYOUT.rowH;
  return ARCH_CARD_BASE_H + rows;
}

function computeArchLayout(arch, opts) {
  const o = opts || {};
  const collapsed = o.collapsed || {};
  const L = ARCH_LAYOUT;
  const aggEdges = o.aggEdges || aggregateArchLinks(arch);
  const layers = computeArchLayers(arch.modules, aggEdges);
  const planIndex = new Map(arch.modules.map((m, i) => [m.module_id, i]));
  const pinned = o.order && o.order.length ? o.order : null;
  const sorted = [...arch.modules].sort((a, b) => {
    if (pinned) {
      const ia = pinned.indexOf(a.module_id); const ib = pinned.indexOf(b.module_id);
      if (ia !== ib) return (ia < 0 ? 1e9 : ia) - (ib < 0 ? 1e9 : ib);
    }
    const wa = Number.isFinite(a.wave) ? a.wave : (layers.get(a.module_id) || 0);
    const wb = Number.isFinite(b.wave) ? b.wave : (layers.get(b.module_id) || 0);
    return (wa - wb)
      || ((Number.isFinite(a.order) ? a.order : (planIndex.get(a.module_id) || 0) + 1) - (Number.isFinite(b.order) ? b.order : (planIndex.get(b.module_id) || 0) + 1))
      || ((planIndex.get(a.module_id) || 0) - (planIndex.get(b.module_id) || 0));
  });
  // v6.2：按硬依赖波次分带（每个 band 内最多 3/4 列），不再把全部模块平铺成网格；
  // 这样 BOOTSTRAP → 并行模块 → 终验/联调 的层次不会被列折行打乱。
  const waveGroups = new Map();
  sorted.forEach((m) => {
    const w = Number.isFinite(m.wave) ? m.wave : (layers.get(m.module_id) || 0);
    if (!waveGroups.has(w)) waveGroups.set(w, []);
    waveGroups.get(w).push(m);
  });
  const waveKeys = [...waveGroups.keys()].sort((a, b) => a - b);
  const maxWaveLen = waveKeys.reduce((mx, w) => Math.max(mx, waveGroups.get(w).length), 0);
  const cols = maxWaveLen ? archColumnCount(maxWaveLen) : 1;
  const worldW = L.padX * 2 + cols * L.cardW + (cols - 1) * L.gapX;
  const pos = new Map();
  const bands = [];
  let cursorY = L.padY;
  let modulesBottom = L.padY;
  waveKeys.forEach((w, wi) => {
    const group = waveGroups.get(w) || [];
    const bandTitleY = cursorY;
    const cardsY = bandTitleY + L.waveTitleH;
    const rowHeights = [];
    group.forEach((m, i) => {
      const r = Math.floor(i / cols);
      rowHeights[r] = Math.max(rowHeights[r] || 0, archModuleHeight(m, Boolean(collapsed[m.module_id])));
    });
    const rowY = [];
    let y = cardsY;
    for (let r = 0; r < rowHeights.length; r++) { rowY.push(y); y += rowHeights[r] + L.gapY; }
    const bottom = rowHeights.length ? rowY[rowHeights.length - 1] + rowHeights[rowHeights.length - 1] : cardsY;
    group.forEach((m, i) => {
      const col = i % cols; const row = Math.floor(i / cols);
      pos.set(m.module_id, {
        module_id: m.module_id, x: L.padX + col * (L.cardW + L.gapX), y: rowY[row], w: L.cardW,
        h: archModuleHeight(m, Boolean(collapsed[m.module_id])), layer: w, wave: w, col, row,
      });
    });
    bands.push({
      wave: w, label: archStr(group[0] && group[0].wave_label, `第 ${w + 1} 波`), y: bandTitleY, titleY: bandTitleY, cardsY, bottom,
      module_ids: group.map((m) => m.module_id), count: group.length, cyclic: group.some((m) => m.cyclic === true),
    });
    modulesBottom = bottom;
    if (wi < waveKeys.length - 1) cursorY = bottom + L.waveGapY;
  });

  let nextY = modulesBottom;
  let xBand = null;
  const xintegrRects = [];
  const xList = archArr(arch.xintegr);
  if (xList.length) {
    const xCols = Math.max(1, Math.floor((worldW - L.padX * 2 + L.xGapX) / (L.xW + L.xGapX)));
    const bandY = modulesBottom + L.bandGap;
    const cardsY = bandY + L.bandTitleH;
    const rows = Math.ceil(xList.length / xCols);
    xList.forEach((x, i) => {
      xintegrRects.push({
        node_id: x.node_id, x: L.padX + (i % xCols) * (L.xW + L.xGapX),
        y: cardsY + Math.floor(i / xCols) * (L.xH + L.xGapY), w: L.xW, h: L.xH,
      });
    });
    xBand = { y: bandY, titleY: bandY, cardsY, cols: xCols, rows };
    nextY = cardsY + rows * L.xH + (rows - 1) * L.xGapY;
  }

  let uBand = null;
  const uRects = [];
  const legacyNodes = archLegacyNodes(arch);
  if (legacyNodes.length) {
    const uCols = Math.max(1, Math.floor((worldW - L.padX * 2 + L.uGapX) / (L.uW + L.uGapX)));
    const bandY = nextY + L.bandGap;
    const cardsY = bandY + L.bandTitleH;
    const rows = Math.ceil(legacyNodes.length / uCols);
    legacyNodes.forEach((t, i) => {
      uRects.push({
        task_id: t.task_id, x: L.padX + (i % uCols) * (L.uW + L.uGapX),
        y: cardsY + Math.floor(i / uCols) * (L.uH + L.uGapY), w: L.uW, h: L.uH,
      });
    });
    uBand = { y: bandY, titleY: bandY, cardsY, cols: uCols, rows };
    nextY = cardsY + rows * L.uH + (rows - 1) * L.uGapY;
  }

  const worldH = Math.max(200, nextY + L.padY);
  return {
    cols, width: worldW, height: worldH, padX: L.padX, padY: L.padY,
    modules: arch.modules.map((m) => pos.get(m.module_id)),
    ordering: sorted.map((m) => m.module_id),
    xintegr: xintegrRects,
    unassigned: uRects,
    legacy_nodes: legacyNodes,
    bands: { xintegr: xBand, unassigned: uBand, waves: bands },
    waves: bands,
    modulesBottom, layers,
  };
}

function archChooseSides(a, b) {
  const dx = (b.x + b.w / 2) - (a.x + a.w / 2);
  const dy = (b.y + b.h / 2) - (a.y + a.h / 2);
  if (b.y >= a.y + a.h * 0.7 && Math.abs(dx) < Math.max(a.w, b.w) * 0.6) return ["bottom", "top"];
  if (a.y >= b.y + b.h * 0.7 && Math.abs(dx) < Math.max(a.w, b.w) * 0.6) return ["top", "bottom"];
  if (Math.abs(dx) >= Math.abs(dy) * 0.35) return dx >= 0 ? ["right", "left"] : ["left", "right"];
  return dy >= 0 ? ["bottom", "top"] : ["top", "bottom"];
}

function archAnchor(rect, side, idx, count) {
  const c = Math.max(1, count || 1);
  const f = (idx + 1) / (c + 1);
  if (side === "left") return { x: rect.x, y: rect.y + rect.h * f };
  if (side === "right") return { x: rect.x + rect.w, y: rect.y + rect.h * f };
  if (side === "top") return { x: rect.x + rect.w * f, y: rect.y };
  return { x: rect.x + rect.w * f, y: rect.y + rect.h };
}

function archEdgeGeometry(p0, s0, p1, s1) {
  const dx = p1.x - p0.x;
  const dy = p1.y - p0.y;
  const kx = archClamp(Math.abs(dx) * 0.45, 36, 130);
  const ky = archClamp(Math.abs(dy) * 0.5, 26, 96);
  const offX = (side, k) => (side === "right" ? k : side === "left" ? -k : 0);
  const offY = (side, k) => (side === "bottom" ? k : side === "top" ? -k : 0);
  const c1 = { x: p0.x + offX(s0, kx), y: p0.y + offY(s0, ky) };
  const c2 = { x: p1.x + offX(s1, kx), y: p1.y + offY(s1, ky) };
  const r = (v) => Math.round(v * 10) / 10;
  return {
    path: `M ${r(p0.x)} ${r(p0.y)} C ${r(c1.x)} ${r(c1.y)}, ${r(c2.x)} ${r(c2.y)}, ${r(p1.x)} ${r(p1.y)}`,
    mid: { x: r((p0.x + 3 * c1.x + 3 * c2.x + p1.x) / 8), y: r((p0.y + 3 * c1.y + 3 * c2.y + p1.y) / 8) },
  };
}

function buildArchEdges(arch, layout, aggEdges, opts) {
  const o = opts || {};
  const agg = aggEdges || aggregateArchLinks(arch);
  const moduleRects = new Map(layout.modules.map((r) => [r.module_id, r]));
  const plans = [];
  for (const a of agg) {
    const ra = moduleRects.get(a.from_module);
    const rb = moduleRects.get(a.to_module);
    if (!ra || !rb || ra === rb) continue;
    const sides = archChooseSides(ra, rb);
    plans.push({ agg: a, a: ra, b: rb, sides });
  }
  const usage = new Map();
  for (const p of plans) {
    for (const [rect, side] of [[p.a, p.sides[0]], [p.b, p.sides[1]]]) {
      const k = rect.module_id + "|" + side;
      usage.set(k, (usage.get(k) || 0) + 1);
    }
  }
  const seen = new Map();
  return plans.map((p) => {
    const k0 = p.a.module_id + "|" + p.sides[0];
    const i0 = seen.get(k0) || 0; seen.set(k0, i0 + 1);
    const k1 = p.b.module_id + "|" + p.sides[1];
    const i1 = seen.get(k1) || 0; seen.set(k1, i1 + 1);
    const p0 = archAnchor(p.a, p.sides[0], i0, usage.get(k0) || 1);
    const p1 = archAnchor(p.b, p.sides[1], i1, usage.get(k1) || 1);
    const geo = archEdgeGeometry(p0, p.sides[0], p1, p.sides[1]);
    return {
      id: p.agg.id, agg: p.agg, from: p.a.module_id, to: p.b.module_id,
      fromSide: p.sides[0], toSide: p.sides[1], p0, p1, path: geo.path, mid: geo.mid,
    };
  });
}

function buildArchXEdges(arch, layout) {
  const moduleRects = new Map(layout.modules.map((r) => [r.module_id, r]));
  const xRects = new Map(layout.xintegr.map((r) => [r.node_id, r]));
  const out = [];
  const modBottomUse = new Map();
  const xTopUse = new Map();
  const rows = [];
  for (const x of archArr(arch.xintegr)) {
    const xr = xRects.get(x.node_id);
    if (!xr) continue;
    const mids = archXintegrModuleIds(arch, x).filter((id) => moduleRects.has(id));
    for (const mid of mids) rows.push({ x, xr, mid, mr: moduleRects.get(mid) });
  }
  const xCounts = new Map();
  for (const row of rows) xCounts.set(row.x.node_id, (xCounts.get(row.x.node_id) || 0) + 1);
  const xSeen = new Map();
  for (const row of rows) {
    const mi = modBottomUse.get(row.mid) || 0; modBottomUse.set(row.mid, mi + 1);
    const xi = xSeen.get(row.x.node_id) || 0; xSeen.set(row.x.node_id, xi + 1);
    // 模块底边锚点：该模块所有联调边均分（先统计总数）
    const totalMod = rows.filter((r) => r.mid === row.mid).length;
    const totalX = xCounts.get(row.x.node_id) || 1;
    const a0 = archAnchor(row.mr, "bottom", mi, totalMod);
    const a1 = archAnchor(row.xr, "top", xi, totalX);
    const geo = archEdgeGeometry(a0, "bottom", a1, "top");
    out.push({ module_id: row.mid, node_id: row.x.node_id, path: geo.path, mid: geo.mid, p0: a0, p1: a1 });
  }
  return out;
}

// ---------- 查找与聚焦 ----------

function archFindModule(arch, mid) { return archArr(arch.modules).find((m) => m.module_id === mid) || null; }
function archFindXintegr(arch, nid) { return archArr(arch.xintegr).find((x) => x.node_id === nid) || null; }
function archFindTask(arch, tid) {
  if (!tid) return null;
  for (const m of archArr(arch.modules)) {
    const t = m.tasks.find((x) => x.task_id === tid);
    if (t) return t;
  }
  return archArr(arch.unassigned).find((t) => t.task_id === tid) || null;
}
function archTaskModuleId(arch, tid) {
  const m = archArr(arch.modules).find((mod) => mod.task_ids.includes(tid));
  return m ? m.module_id : "";
}
function archFocusModules(arch, aggEdges, xEdges, focus) {
  if (!focus || !focus.type || !focus.id) return null;
  const set = new Set();
  const addMod = (id) => { if (id) set.add(id); };
  const addForModule = (mid) => {
    if (!mid) return;
    addMod(mid);
    for (const e of archArr(aggEdges)) {
      if (e.from_module === mid) addMod(e.to_module);
      if (e.to_module === mid) addMod(e.from_module);
    }
    for (const x of archArr(arch.xintegr)) {
      const mids = archXintegrModuleIds(arch, x);
      if (mids.includes(mid)) mids.forEach(addMod);
    }
  };
  if (focus.type === "module") addForModule(focus.id);
  else if (focus.type === "task") {
    const modId = archTaskModuleId(arch, focus.id);
    if (modId) addForModule(modId);
    for (const x of archArr(arch.xintegr)) {
      if (x.node_id === focus.id || x.trigger_task_ids.includes(focus.id)) archXintegrModuleIds(arch, x).forEach(addMod);
    }
  } else if (focus.type === "xinteg") {
    const x = archFindXintegr(arch, focus.id);
    if (x) archXintegrModuleIds(arch, x).forEach(addForModule);
  } else if (focus.type === "link") {
    const e = archArr(aggEdges).find((a) => a.id === focus.id);
    if (e) { addForModule(e.from_module); addForModule(e.to_module); }
  }
  return set.size ? set : null;
}

// ---------- 详情面板 ----------

function archModuleChipHtml(arch, mid) {
  const m = archFindModule(arch, mid);
  if (!m) return `<span class="arch-chip arch-chip-ghost">${esc(mid || "?")}</span>`;
  return `<button type="button" class="arch-chip arch-mod-chip state-${m.state}" data-arch-focus-module="${esc(m.module_id)}" title="聚焦模块 ${esc(m.module_id)} ${esc(m.title)}">${esc(m.module_id)} · ${esc(m.title)}</button>`;
}

function archLinkRowHtml(link) {
  const k = archKindClass(link.kind);
  const syms = link.symbols.length
    ? link.symbols.map((s) => `<code class="arch-sym">${esc(s)}</code>`).join("")
    : `<span class="arch-muted">无 symbol</span>`;
  const st = ["satisfied", "pending", "blocked", "unknown"].includes(link.status) ? link.status : "unknown";
  const end = (tid, state) => `<span class="arch-link-end">${esc(tid || "?")}${state ? ` <em class="${archToneClass(state)}">${esc(state)}</em>` : ""}</span>`;
  return `<div class="arch-link-row kind-${k} status-${st}" data-arch-link-row="${esc(link.link_id)}">
    <div class="arch-link-row-head"><span class="arch-link-id">${esc(link.link_id)}</span><span class="arch-kind-tag kind-${k}">${esc(link.kind || "dependency")}</span><span class="arch-link-status status-${st}">${esc(link.status_zh || ARCH_LINK_STATUS_LABEL[st] || st)}</span><span class="arch-chip">${link.hard ? "hard 硬约束" : "soft 软关联"}</span></div>
    <div class="arch-link-route">${end(link.from_task, link.from_state)}<span class="arch-link-arrow">→</span>${end(link.to_task, link.to_state)}<span class="arch-link-mods">${esc(link.from_module || "?")} → ${esc(link.to_module || "?")}</span></div>
    <div class="arch-link-syms">${syms}</div>
    ${link.rationale ? `<div class="arch-link-rationale">${esc(link.rationale)}</div>` : ""}
  </div>`;
}

function archProposalRowHtml(p) {
  const st = ["pending", "approved", "rejected"].includes(p.status) ? p.status : "pending";
  const changes = p.changes.length
    ? p.changes.map((c) => {
        const live = null;
        return `<div class="arch-change-row"><span class="arch-change-id">${esc(c.task_id || "?")}</span><span class="arch-change-tiers">${esc(c.from_tier)} → ${esc(c.to_tier)}</span>${c.hours_factor !== null && c.hours_factor !== undefined ? `<span class="arch-chip">工时 ×${esc(c.hours_factor)}</span>` : ""}${c.reason ? `<span class="arch-change-reason">${esc(c.reason)}</span>` : ""}</div>`;
      }).join("")
    : `<div class="arch-muted">（无变更明细）</div>`;
  return `<div class="arch-proposal status-${st}" data-arch-proposal="${esc(p.proposal_id)}">
    <div class="arch-proposal-head"><span class="arch-proposal-id">${esc(p.proposal_id)}</span><span class="arch-proposal-status status-${st}">${esc(p.status_zh)}</span>${p.authorization ? `<span class="arch-chip">授权 ${esc(p.authorization)}</span>` : ""}<span class="arch-chip">${p.change_count} 项变更</span></div>
    ${changes}
    ${p.rationale ? `<div class="arch-proposal-why">${esc(p.rationale)}</div>` : ""}
  </div>`;
}

function archDetailTaskRowHtml(arch, t, selected) {
  const triggerNodes = archArr(arch.xintegr).filter((x) => x.trigger_task_ids.includes(t.task_id)).map((x) => x.node_id);
  return `<button type="button" class="arch-detail-task st-${t.state}${selected ? " is-selected" : ""}" data-arch-task="${esc(t.task_id)}" title="查看任务 ${esc(t.task_id)} 详情">
    <span class="dot st-${t.state}"></span>
    <span class="arch-task-id">${esc(t.task_id)}</span>
    <span class="arch-detail-task-title">${esc(t.title)}</span>
    ${t.priority ? `<span class="arch-prio arch-prio-sm prio-${esc(t.priority)}">${esc(t.priority)}</span>` : ""}
    ${triggerNodes.length ? `<span class="arch-trig-mark" title="触发联调节点 ${esc(triggerNodes.join("、"))}">联调</span>` : ""}
    <span class="arch-tier tier-${t.quality_tier}${t.descoped ? " is-descoped" : ""}" title="${esc(t.quality_tier_label)}${t.descoped ? "（已减重）" : ""}">${t.quality_tier}${t.descoped ? "·减" : ""}</span>
  </button>`;
}

function archListHtml(items, cls, ordered) {
  const list = archArr(items);
  if (!list.length) return "";
  const tag = ordered ? "ol" : "ul";
  return `<${tag} class="arch-step-list ${cls || ""}">${list.map((s) => `<li>${esc(s)}</li>`).join("")}</${tag}>`;
}

function archXintegrChecksHtml(x) {
  if (!x || !x.checks || !x.checks.length) return `<div class="arch-muted">（未定义联调检查项）</div>`;
  return `<ol class="arch-step-list arch-check-list">${x.checks.map((c) => `<li>${esc(c)}</li>`).join("")}</ol>`;
}

function archXintegrTriggerRowsHtml(arch, x, selectedId) {
  if (!x || !x.triggers.length) return `<div class="arch-muted">（无触发任务）</div>`;
  return x.triggers.map((tr) => {
    const live = archFindTask(arch, tr.task_id);
    if (live) return archDetailTaskRowHtml(arch, live, selectedId === live.task_id);
    return `<div class="arch-detail-task is-missing"><span class="dot st-MISSING"></span><span class="arch-task-id">${esc(tr.task_id)}</span><span class="arch-detail-task-title">${esc(tr.title || "（任务记录缺失）")}</span><span class="arch-chip">${esc(tr.state)}</span></div>`;
  }).join("");
}

function archDetailCloseHtml() {
  return `<button type="button" class="arch-detail-close" data-arch-focus-close="1" title="取消聚焦 / 关闭详情">× 关闭</button>`;
}

function buildArchModuleDetailHtml(arch, mod) {
  const links = archArr(arch.cross_links).filter((l) => {
    const fm = resolveArchModuleId(arch, l.from_module) || archTaskModuleId(arch, l.from_task);
    const tm = resolveArchModuleId(arch, l.to_module) || archTaskModuleId(arch, l.to_task);
    return fm === mod.module_id || tm === mod.module_id;
  });
  const xs = archArr(arch.xintegr).filter((x) => archXintegrModuleIds(arch, x).includes(mod.module_id) || x.trigger_task_ids.some((tid) => mod.task_ids.includes(tid)));
  const proposals = archArr(arch.descoping.proposals).filter((p) => p.changes.some((c) => mod.task_ids.includes(c.task_id)) || p.task_ids.some((tid) => mod.task_ids.includes(tid)));
  const arbs = archArr(arch.arbitration).filter((a) => a.module_ids.some((r) => resolveArchModuleId(arch, r) === mod.module_id) || a.participants.some((p) => mod.task_ids.includes(p)));
  return `<div class="arch-detail-inner" data-arch-detail="module" data-arch-detail-id="${esc(mod.module_id)}">
    <div class="arch-detail-head">
      <div class="arch-detail-title-row"><span class="arch-detail-kind">模块</span><span class="arch-mod-id">${esc(mod.module_id)}</span><span class="arch-state-badge m-${mod.state}">${esc(ARCH_MODULE_STATE_LABEL[mod.state] || mod.state)}</span>${mod.core ? `<span class="arch-chip arch-core-chip">核心</span>` : ""}${mod.priority ? `<span class="arch-prio prio-${esc(mod.priority)}">${esc(mod.priority)}</span>` : ""}${mod.gdd_ref ? `<span class="arch-chip">${esc(mod.gdd_ref)}</span>` : ""}</div>
      <h3 class="arch-detail-title">${esc(mod.title)}</h3>
      ${archDetailCloseHtml()}
    </div>
    ${mod.summary ? `<p class="arch-detail-summary">${esc(mod.summary)}</p>` : ""}
    <div class="arch-detail-meta">
      <span class="arch-chip">完成 ${mod.done}/${mod.total}</span>
      ${mod.running ? `<span class="arch-chip tone-RUNNING">进行中 ${mod.running}</span>` : ""}
      ${mod.failed ? `<span class="arch-chip tone-FAILED">失败 ${mod.failed}</span>` : ""}
      ${mod.blocked ? `<span class="arch-chip tone-BLOCKED">受阻 ${mod.blocked}</span>` : ""}
      ${mod.descoped ? `<span class="arch-chip arch-chip-warn">已减重 ${mod.descoped}</span>` : ""}
      ${mod.pillar ? `<span class="arch-chip">支柱 ${esc(mod.pillar)}</span>` : ""}
      ${mod.groups.length ? mod.groups.map((g) => `<span class="arch-chip arch-group-chip${archArr(mod.live_groups).includes(g) ? " is-live" : ""}">执行组 ${esc(g)}${archArr(mod.live_groups).includes(g) ? " · 执行中" : ""}</span>`).join("") : `<span class="arch-chip arch-chip-ghost">未入执行组</span>`}
    </div>
    <div class="arch-detail-section arch-order-section">
      <div class="arch-detail-section-title">执行顺序与模块关联</div>
      <div class="arch-detail-meta">
        ${Number.isFinite(mod.wave) ? `<span class="arch-chip">${esc(mod.wave_label || `第 ${mod.wave + 1} 波`)}</span>` : ""}
        ${Number.isFinite(mod.order) ? `<span class="arch-chip">全序 #${esc(String(mod.order))}</span>` : ""}
        ${archArr(mod.module_depends_on).length ? archArr(mod.module_depends_on).map((id) => `<button type="button" class="arch-chip arch-dep-chip" data-arch-focus-module="${esc(id)}" title="前置模块 ${esc(id)}（硬依赖）">前置 ${esc(id)}</button>`).join("") : `<span class="arch-chip arch-chip-ghost">前置：无（起点）</span>`}
        ${archArr(mod.module_blocks).length ? `<span class="arch-chip arch-chip-ghost" title="下游模块：${esc(archArr(mod.module_blocks).join("、"))}">下游 ${esc(archArr(mod.module_blocks).join("/"))}</span>` : ""}
        ${mod.cyclic ? `<span class="arch-chip arch-chip-warn">循环依赖成员</span>` : ""}
      </div>
      ${archArr(mod.task_batches).length ? `<div class="arch-batch-list">${archArr(mod.task_batches).map((b) => `<div class="arch-batch-row"><span class="arch-seq-chip">#${esc(String(b.seq))}</span><span class="arch-sub-label">${esc(b.label || `第 ${b.seq} 批`)}${b.parallel ? ` · 同批 ${archArr(b.task_ids).length} 项可并行` : " · 串行单任务"}</span><span class="arch-batch-ids">${archArr(b.task_ids).map((id) => `<code class="arch-sym">${esc(id)}</code>`).join(" ")}</span></div>`).join("")}</div>` : ""}
      <div class="arch-muted">顺序由任务跨模块 depends_on 与 hard dependency 边推导；contract / arbitration 为不决定排期的软关联，见下方“跨模块关联”。</div>
    </div>
    <div class="arch-detail-section">
      <div class="arch-detail-section-title">模块任务 <span class="arch-count">${mod.total}</span></div>
      <div class="arch-detail-task-list">${mod.tasks.length ? archOrderedTasks(mod).map((t) => archDetailTaskRowHtml(arch, t, false)).join("") : `<div class="arch-muted">该模块尚未拆解任务。</div>`}</div>
      ${mod.raw && archArr(mod.raw.missing_task_ids).length ? `<div class="arch-missing">计划中列出但任务记录缺失：${archArr(mod.raw.missing_task_ids).map((id) => `<code class="arch-sym">${esc(id)}</code>`).join("")}</div>` : ""}
    </div>
    ${xs.length ? `<div class="arch-detail-section"><div class="arch-detail-section-title">联调节点 <span class="arch-count">${xs.length}</span></div>${xs.map((x) => `<div class="arch-x-detail" data-arch-x-detail="${esc(x.node_id)}"><button type="button" class="arch-x-link" data-arch-focus-xinteg="${esc(x.node_id)}">${esc(x.node_id)} · ${esc(x.title)} <span class="arch-state-badge x-${x.state}">${esc(x.status_zh)}</span></button><div class="arch-x-meta">${x.symbols.length ? x.symbols.map((s) => `<code class="arch-sym">${esc(s)}</code>`).join("") : ""}</div><div class="arch-x-checks"><span class="arch-sub-label">联调检查项</span>${archXintegrChecksHtml(x)}</div>${x.rationale ? `<div class="arch-link-rationale">${esc(x.rationale)}</div>` : ""}</div>`).join("")}</div>` : ""}
    ${links.length ? `<div class="arch-detail-section"><div class="arch-detail-section-title">跨模块关联 <span class="arch-count">${links.length}</span></div>${links.map(archLinkRowHtml).join("")}</div>` : ""}
    ${arbs.length ? `<div class="arch-detail-section"><div class="arch-detail-section-title">仲裁约束 <span class="arch-count">${arbs.length}</span></div>${arbs.map((a) => `<div class="arch-arb-row"><div class="arch-arb-parts">${a.participants.map((p) => `<code class="arch-sym">${esc(p)}</code>`).join("")}</div><div class="arch-arb-constraint">${esc(a.constraint)}</div>${a.source ? `<div class="arch-muted">来源：${esc(a.source)}</div>` : ""}</div>`).join("")}</div>` : ""}
    ${proposals.length ? `<div class="arch-detail-section"><div class="arch-detail-section-title">减重提案 <span class="arch-count">${proposals.length}</span></div>${proposals.map(archProposalRowHtml).join("")}</div>` : ""}
  </div>`;
}

function buildArchTaskDetailHtml(arch, t) {
  const mod = t.module_id ? archFindModule(arch, t.module_id) : null;
  const links = archArr(arch.cross_links).filter((l) => l.from_task === t.task_id || l.to_task === t.task_id);
  const xs = archArr(arch.xintegr).filter((x) => x.node_id === t.task_id || x.trigger_task_ids.includes(t.task_id));
  const proposals = archArr(arch.descoping.proposals).filter((p) => p.task_ids.includes(t.task_id) || p.changes.some((c) => c.task_id === t.task_id));
  const steps = t.micro_steps;
  const subs = t.substeps;
  const sameSteps = steps.length && subs.length && steps.join("\u0001") === subs.join("\u0001");
  return `<div class="arch-detail-inner" data-arch-detail="task" data-arch-detail-id="${esc(t.task_id)}">
    <div class="arch-detail-head">
      <div class="arch-detail-title-row"><span class="arch-detail-kind">任务</span><span class="arch-task-id">${esc(t.task_id)}</span><span class="dot st-${t.state}"></span><span class="arch-detail-state ${archToneClass(t.state)}">${esc(t.state_zh || t.state)}</span>${t.kind ? `<span class="arch-chip">${esc(t.kind)}</span>` : ""}${t.priority ? `<span class="arch-prio prio-${esc(t.priority)}">${esc(t.priority)}</span>` : ""}<span class="arch-tier tier-${t.quality_tier}${t.descoped ? " is-descoped" : ""}">${t.quality_tier}${t.descoped ? "·减" : ""}</span>${t.is_xintegr ? `<span class="arch-chip arch-x-chip">联调节点</span>` : ""}</div>
      <h3 class="arch-detail-title">${esc(t.title)}</h3>
      ${archDetailCloseHtml()}
    </div>
    <div class="arch-detail-meta">
      ${mod ? archModuleChipHtml(arch, mod.module_id) : `<span class="arch-chip arch-chip-ghost">未归属策划模块</span>`}
      <span class="arch-chip">质量档 ${esc(t.quality_tier_label)}${t.descoped ? " · 已减重" : ""}</span>
      ${Number.isFinite(t.seq) ? `<span class="arch-chip" title="模块内第 ${t.seq} 批依赖层级，同批任务可并行">模块内第 ${t.seq} 批</span>` : ""}
      ${t.group_id ? `<span class="arch-chip arch-group-chip">执行组 ${esc(t.group_id)}${t.group_status ? ` · ${esc(t.group_status)}` : ""}</span>` : `<span class="arch-chip arch-chip-ghost">未入执行组</span>`}
      ${t.estimate_hours !== null ? `<span class="arch-chip">预估 ${esc(t.estimate_hours)}h</span>` : ""}
      ${t.gdd_ref ? `<span class="arch-chip">${esc(t.gdd_ref)}</span>` : ""}
      ${t.dev_stage ? `<span class="arch-chip">${esc(t.dev_stage)}</span>` : ""}
    </div>
    ${t.rationale ? `<p class="arch-detail-summary">${esc(t.rationale)}</p>` : ""}
    ${t.skip_waiver ? `<div class="arch-note">该任务已通过豁免跳过${t.skip_reason ? `：${esc(t.skip_reason)}` : ""}</div>` : ""}
    ${t.blocked_by.length ? `<div class="arch-note">受阻于：${t.blocked_by.map((id) => `<code class="arch-sym">${esc(id)}</code>`).join("")}</div>` : ""}
    ${t.depends_on.length ? `<div class="arch-detail-section"><div class="arch-detail-section-title">依赖任务 <span class="arch-count">${t.depends_on.length}</span></div><div class="arch-dep-chips">${t.depends_on.map((id) => `<button type="button" class="arch-chip arch-dep-chip" data-arch-task="${esc(id)}">${esc(id)}</button>`).join("")}</div></div>` : ""}
    ${steps.length ? `<div class="arch-detail-section"><div class="arch-detail-section-title">执行微步骤 <span class="arch-count">${steps.length}</span></div>${archListHtml(steps, "arch-micro-list", true)}</div>` : ""}
    ${subs.length && !sameSteps ? `<div class="arch-detail-section"><div class="arch-detail-section-title">规划子步骤 <span class="arch-count">${subs.length}</span></div>${archListHtml(subs, "arch-substep-list", true)}</div>` : ""}
    ${!steps.length && !subs.length ? `<div class="arch-detail-section"><div class="arch-detail-section-title">执行微步骤</div><div class="arch-muted">（规划未提供微步骤）</div></div>` : ""}
    ${t.acceptance_focus.length ? `<div class="arch-detail-section"><div class="arch-detail-section-title">验收关注点 <span class="arch-count">${t.acceptance_focus.length}</span></div><div class="arch-accept-list">${t.acceptance_focus.map((s) => `<span class="arch-chip arch-accept-chip">${esc(s)}</span>`).join("")}</div></div>` : ""}
    ${xs.length ? `<div class="arch-detail-section"><div class="arch-detail-section-title">关联联调节点 <span class="arch-count">${xs.length}</span></div>${xs.map((x) => `<div class="arch-x-detail" data-arch-x-detail="${esc(x.node_id)}"><button type="button" class="arch-x-link" data-arch-focus-xinteg="${esc(x.node_id)}">${esc(x.node_id)} · ${esc(x.title)} <span class="arch-state-badge x-${x.state}">${esc(x.status_zh)}</span></button>${x.symbols.length ? `<div class="arch-x-meta">${x.symbols.map((s) => `<code class="arch-sym">${esc(s)}</code>`).join("")}</div>` : ""}<div class="arch-x-checks"><span class="arch-sub-label">联调检查项</span>${archXintegrChecksHtml(x)}</div>${x.trigger_task_ids.includes(t.task_id) ? `<div class="arch-muted">该任务是此联调节点的触发器。</div>` : ""}</div>`).join("")}</div>` : ""}
    ${links.length ? `<div class="arch-detail-section"><div class="arch-detail-section-title">关联边 <span class="arch-count">${links.length}</span></div>${links.map(archLinkRowHtml).join("")}</div>` : ""}
    ${proposals.length ? `<div class="arch-detail-section"><div class="arch-detail-section-title">减重提案 <span class="arch-count">${proposals.length}</span></div>${proposals.map(archProposalRowHtml).join("")}</div>` : ""}
  </div>`;
}

function buildArchXintegDetailHtml(arch, x) {
  const mids = archXintegrModuleIds(arch, x);
  const links = archArr(arch.cross_links).filter((l) => x.trigger_task_ids.includes(l.from_task) || x.trigger_task_ids.includes(l.to_task));
  const proposals = archArr(arch.descoping.proposals).filter((p) => p.task_ids.some((tid) => x.trigger_task_ids.includes(tid)) || p.changes.some((c) => x.trigger_task_ids.includes(c.task_id)));
  const sr = (seamReceiptsData && seamReceiptsData.receipts && seamReceiptsData.receipts[x.node_id]) || x.seam_receipt || null;
  const dg = (seamReceiptsData && seamReceiptsData.diagnoses && seamReceiptsData.diagnoses[x.node_id]) || x.diagnosis || null;
  const srStatus = sr ? String(sr.status || sr.verdict || "PENDING").toUpperCase() : "";
  const srRecs = sr && Array.isArray(sr.check_records) ? sr.check_records : archArr(x.check_records);
  const seamHtml = (sr || dg) ? `
    <div class="arch-detail-section">
      <div class="arch-detail-section-title">接缝真实回执 ${srStatus ? `<span class="arch-chip">${esc(srStatus)}</span>` : ""}</div>
      ${sr && sr.head_tree_sha256 ? `<div class="arch-muted">树摘要：<code>${esc(String(sr.head_tree_sha256).slice(0, 16))}…</code></div>` : ""}
      ${srRecs.length ? `<ol class="arch-step-list">${srRecs.map((r) => `<li><code>${esc(r.check_id || "")}</code> · ${esc(r.result || "")}${r.run_mode ? ` [${esc(r.run_mode)}]` : ""}${r.detail ? ` · ${esc(r.detail)}` : ""}</li>`).join("")}</ol>` : `<div class="arch-muted">暂无回执检查记录。</div>`}
      ${dg ? `<div class="arch-note">归因置信度 <strong>${esc(dg.attribution_confidence || "LOW")}</strong>${dg.failure_category ? ` · ${esc(dg.failure_category)}` : ""}：${esc(dg.reason || "")}${Array.isArray(dg.solo_passed_tasks) && dg.solo_passed_tasks.length ? `（仅单测通过：${esc(dg.solo_passed_tasks.join("、"))}）` : ""}</div>` : ""}
    </div>` : "";
  return `<div class="arch-detail-inner" data-arch-detail="xinteg" data-arch-detail-id="${esc(x.node_id)}">
    <div class="arch-detail-head">
      <div class="arch-detail-title-row"><span class="arch-detail-kind">联调节点</span><span class="arch-x-id">${esc(x.node_id)}</span><span class="arch-state-badge x-${x.state}">${esc(x.status_zh)}</span>${x.group_id ? `<span class="arch-chip arch-group-chip">执行组 ${esc(x.group_id)}</span>` : ""}<span class="arch-chip">触发 ${x.done}/${x.total}</span></div>
      <h3 class="arch-detail-title">${esc(x.title)}</h3>
      ${archDetailCloseHtml()}
    </div>
    <div class="arch-detail-meta">${mids.length ? mids.map((m) => archModuleChipHtml(arch, m)).join("") : `<span class="arch-chip arch-chip-ghost">未关联到策划模块</span>`}${x.gdd_refs.length ? `<span class="arch-chip">${esc(x.gdd_refs.join(" / "))}</span>` : ""}</div>
    ${x.rationale ? `<p class="arch-detail-summary">${esc(x.rationale)}</p>` : ""}
    ${seamHtml}
    <div class="arch-detail-section"><div class="arch-detail-section-title">触发任务 <span class="arch-count">${x.trigger_task_ids.length}</span></div><div class="arch-detail-task-list">${archXintegrTriggerRowsHtml(arch, x, null)}</div></div>
    ${x.symbols.length ? `<div class="arch-detail-section"><div class="arch-detail-section-title">联调符号 <span class="arch-count">${x.symbols.length}</span></div><div class="arch-accept-list">${x.symbols.map((s) => `<code class="arch-sym">${esc(s)}</code>`).join("")}</div></div>` : ""}
    <div class="arch-detail-section"><div class="arch-detail-section-title">联调检查项 <span class="arch-count">${x.checks.length}</span></div>${archXintegrChecksHtml(x)}</div>
    ${x.depends_on.length ? `<div class="arch-detail-section"><div class="arch-detail-section-title">依赖 <span class="arch-count">${x.depends_on.length}</span></div><div class="arch-dep-chips">${x.depends_on.map((id) => `<code class="arch-sym">${esc(id)}</code>`).join("")}</div></div>` : ""}
    ${links.length ? `<div class="arch-detail-section"><div class="arch-detail-section-title">触发任务相关边 <span class="arch-count">${links.length}</span></div>${links.map(archLinkRowHtml).join("")}</div>` : ""}
    ${proposals.length ? `<div class="arch-detail-section"><div class="arch-detail-section-title">减重提案 <span class="arch-count">${proposals.length}</span></div>${proposals.map(archProposalRowHtml).join("")}</div>` : ""}
  </div>`;
}

function buildArchLinkDetailHtml(arch, agg) {
  const syms = agg.symbols.length ? agg.symbols.map((s) => `<code class="arch-sym">${esc(s)}</code>`).join("") : `<span class="arch-muted">无 symbol</span>`;
  const kindTags = agg.kinds.map((k) => `<span class="arch-kind-tag kind-${archKindClass(k)}">${esc(k)}</span>`).join("");
  return `<div class="arch-detail-inner" data-arch-detail="link" data-arch-detail-id="${esc(agg.id)}">
    <div class="arch-detail-head">
      <div class="arch-detail-title-row"><span class="arch-detail-kind">跨模块关联</span><span class="arch-link-status status-${esc(agg.status)}">${esc(agg.status_zh)}</span>${kindTags}<span class="arch-chip">${agg.hard ? "hard 硬约束" : "soft 软关联"}</span><span class="arch-chip">${agg.count} 条链路</span></div>
      <h3 class="arch-detail-title">${archModuleChipHtml(arch, agg.from_module)}<span class="arch-link-arrow">→</span>${archModuleChipHtml(arch, agg.to_module)}</h3>
      ${archDetailCloseHtml()}
    </div>
    <div class="arch-detail-section"><div class="arch-detail-section-title">联调符号 <span class="arch-count">${agg.symbols.length}</span></div><div class="arch-accept-list">${syms}</div></div>
    <div class="arch-detail-section"><div class="arch-detail-section-title">包含的链路 <span class="arch-count">${agg.links.length}</span></div>${agg.links.map(archLinkRowHtml).join("")}</div>
  </div>`;
}

function buildArchDetailHtml(arch, opts) {
  const o = opts || {};
  const focus = o.focus === undefined ? archViewState.focus : o.focus;
  if (focus && focus.type === "module") {
    const m = archFindModule(arch, focus.id);
    if (m) return buildArchModuleDetailHtml(arch, m);
  } else if (focus && focus.type === "task") {
    const t = archFindTask(arch, focus.id);
    if (t) return buildArchTaskDetailHtml(arch, t);
    const x = archFindXintegr(arch, focus.id);
    if (x) return buildArchXintegDetailHtml(arch, x);
  } else if (focus && focus.type === "xinteg") {
    const x = archFindXintegr(arch, focus.id);
    if (x) return buildArchXintegDetailHtml(arch, x);
  } else if (focus && focus.type === "link") {
    const agg = aggregateArchLinks(arch).find((a) => a.id === focus.id || a.links.some((l) => l.link_id === focus.id));
    if (agg) return buildArchLinkDetailHtml(arch, agg);
  }
  const strategy = arch.strategy_summary ? `<p class="arch-detail-summary">${esc(arch.strategy_summary)}</p>` : "";
  const pilotHtml = arch.pilot
    ? `<div class="arch-detail-section"><div class="arch-detail-section-title">R-02 垂直切片闸门 <span class="arch-chip">${arch.pilot.gate_passed ? "已通过 · 扩面解锁" : arch.pilot.gate_active ? "等待切片通过" : "已关闭"}</span></div><div class="arch-muted">试点模块：${esc((arch.pilot.pilot_module_ids || []).join("、") || "—")} · 试点组：${esc((arch.pilot.pilot_group_ids || []).join("、") || "—")}</div></div>`
    : "";
  const risks = arch.risks && arch.risks.length ? `<div class="arch-detail-section"><div class="arch-detail-section-title">规划风险 <span class="arch-count">${arch.risks.length}</span></div><ul class="arch-step-list arch-risk-list">${arch.risks.map((r) => `<li>${esc(r)}</li>`).join("")}</ul></div>` : "";
  const fb = arch.fallback_reason ? `<div class="arch-note">规划回退原因：${esc(arch.fallback_reason)}</div>` : "";
  return `<div class="arch-detail-inner arch-detail-empty" data-arch-detail="overview">
    <div class="arch-detail-head">
      <div class="arch-detail-title-row"><span class="arch-detail-kind">架构概览</span><span class="arch-chip">${esc(ARCH_SOURCE_LABEL[arch.source] || arch.source || "未知来源")}</span><span class="arch-chip">${esc(arch.schema_version)}</span></div>
      <h3 class="arch-detail-title">点击模块卡片 / 任务 / 联调节点 / 关联边查看详情</h3>
    </div>
    ${strategy}${pilotHtml}${fb}${risks}
    <div class="arch-detail-section arch-detail-help">
      <div class="arch-detail-section-title">操作说明</div>
      <ul class="arch-step-list">
        <li>点击<b>模块卡片</b>：查看模块任务、跨模块关联、联调节点检查项、仲裁约束与减重提案；再次点击取消聚焦。</li>
        <li>点击<b>任务行</b>：查看执行微步骤 / 规划子步骤、验收关注点、质量档与相关边；右侧任务详情同步打开。</li>
        <li>点击<b>联调节点卡片</b>：查看触发任务、联调符号与检查项；触发任务在模块卡片内带「联调」标记。</li>
        <li>点击<b>关联边</b>：查看该跨模块关联包含的所有链路与 symbol；悬停边或任务可高亮相关对象。</li>
        <li><b>Ctrl + 滚轮</b>缩放，拖拽空白处平移；顶部可筛选关联边类型、展开/收起模块内任务。</li>
      </ul>
    </div>
  </div>`;
}

// ---------- 关联边 SVG ----------

function buildArchitectureEdgesSvg(arch, layout, opts) {
  const o = opts || {};
  const aggEdges = o.aggEdges || aggregateArchLinks(arch);
  const edges = o.edges || buildArchEdges(arch, layout, aggEdges);
  const xEdges = o.xEdges || buildArchXEdges(arch, layout);
  const focus = o.focus === undefined ? archViewState.focus : o.focus;
  const edgeKind = o.edgeKind || "all";
  const focusMods = o.focusMods === undefined ? archFocusModules(arch, aggEdges, xEdges, focus) : o.focusMods;
  const focusTaskIds = new Set();
  let focusX = null;
  if (focus && focus.type === "task") focusTaskIds.add(focus.id);
  if (focus && focus.type === "xinteg") {
    focusX = focus.id;
    const x = archFindXintegr(arch, focus.id);
    if (x) x.trigger_task_ids.forEach((tid) => focusTaskIds.add(tid));
  }
  const arrowColors = { contract: "#d4b475", arbitration: "#b18eb8", dependency: "#7ba1b7", other: "#8a8d94", blocked: "#c45a45", unknown: "#8a8d94" };
  const defs = `<defs>${Object.keys(arrowColors).map((k) => `<marker id="arch-arrow-${k}" viewBox="0 0 10 10" refX="8.4" refY="5" markerWidth="6.5" markerHeight="6.5" orient="auto-start-reverse"><path d="M 0 1 L 9 5 L 0 9 z" fill="${arrowColors[k]}"></path></marker>`).join("")}<marker id="arch-arrow-x" viewBox="0 0 10 10" refX="8.4" refY="5" markerWidth="6.5" markerHeight="6.5" orient="auto-start-reverse"><path d="M 0 1 L 9 5 L 0 9 z" fill="#5fa79c"></path></marker></defs>`;
  const parts = [];

  for (const e of edges) {
    const agg = e.agg;
    if (edgeKind !== "all" && !agg.kinds.includes(edgeKind)) continue;
    const sel = Boolean(focus) && focus.type === "link" && focus.id === e.id;
    const related = Boolean(focus) && (
      sel
      || (focus.type === "module" && (e.from === focus.id || e.to === focus.id))
      || (focusMods && focusMods.has(e.from) && focusMods.has(e.to))
    );
    const dimmed = Boolean(focusMods) && !(focusMods.has(e.from) && focusMods.has(e.to));
    const taskHit = agg.links.some((l) => focusTaskIds.has(l.from_task) || focusTaskIds.has(l.to_task));
    const firstKind = archKindClass(agg.kinds[0] || "");
    const cls = ["arch-edge-group", "kind-" + firstKind, "kinds-" + agg.kinds.map(archKindClass).join("-"), "status-" + agg.status, agg.hard ? "is-hard" : "is-soft", sel ? "is-selected" : "", related ? "is-related" : "", taskHit ? "is-task-hit" : "", dimmed && !sel ? "is-dimmed" : ""].filter(Boolean).join(" ");
    const taskIds = Array.from(new Set(agg.links.flatMap((l) => [l.from_task, l.to_task]).filter(Boolean)));
    const marker = agg.status === "blocked" ? "blocked" : agg.status === "unknown" ? "unknown" : (ARCH_LINK_KINDS.includes(firstKind) ? firstKind : "other");
    const label = agg.label + (agg.count > 1 ? ` ×${agg.count}` : "");
    const lw = archClamp(Math.round(archTextWidth(label, 9) + 16), 40, 190);
    const lx = archClamp(e.mid.x, lw / 2 + 6, Math.max(lw / 2 + 6, layout.width - lw / 2 - 6));
    const ly = archClamp(e.mid.y - 4, 14, Math.max(14, layout.height - 46));
    let symHtml = "";
    if (agg.symbols.length) {
      const symText = agg.symbols.slice(0, 4).join(" · ") + (agg.symbols.length > 4 ? " …" : "");
      const sw = archClamp(Math.round(archTextWidth(symText, 9) + 16), 40, 220);
      symHtml = `<g class="arch-edge-sym-wrap" transform="translate(0, 20)"><rect class="arch-edge-sym-bg" x="${-sw / 2}" y="-8.5" width="${sw}" height="17" rx="8.5"></rect><text class="arch-edge-sym" text-anchor="middle" y="3.2">${esc(symText)}</text></g>`;
    }
    const titleText = `跨模块关联 ${agg.from_module} → ${agg.to_module} · ${agg.label} · ${agg.status_zh}${agg.symbols.length ? " · " + agg.symbols.join(", ") : ""}`;
    parts.push(`<g class="${cls}" data-arch-edge="${esc(e.id)}" data-from-module="${esc(e.from)}" data-to-module="${esc(e.to)}" data-arch-kind="${esc(agg.label)}" data-arch-status="${esc(agg.status)}" data-arch-tasks="${esc(taskIds.join(" "))}" data-arch-symbols="${esc(agg.symbols.join("|"))}" tabindex="0" role="button" aria-label="${esc(titleText)}">
      <title>${esc(titleText)}</title>
      <path class="arch-edge-hit" d="${e.path}"></path>
      <path class="arch-edge-line" d="${e.path}" marker-end="url(#arch-arrow-${marker})"></path>
      <g class="arch-edge-label" transform="translate(${archRound(lx)}, ${archRound(ly)})">
        <rect class="arch-edge-label-bg" x="${-lw / 2}" y="-9" width="${lw}" height="18" rx="9"></rect>
        <text class="arch-edge-label-text" text-anchor="middle" y="3.2">${esc(label)}</text>
        ${symHtml}
      </g>
    </g>`);
  }

  for (const xe of xEdges) {
    const x = archFindXintegr(arch, xe.node_id);
    const xm = archXintegrModuleIds(arch, x || { module_ids: [], trigger_task_ids: [] });
    const sel = Boolean(focus) && ((focus.type === "xinteg" && focus.id === xe.node_id) || (focus.type === "task" && x && x.trigger_task_ids.includes(focus.id)));
    const related = Boolean(focus) && (sel || (focus.type === "module" && xm.includes(focus.id)) || (focusMods && focusMods.has(xe.module_id) && xm.some((m) => focusMods.has(m))));
    const dimmed = Boolean(focusMods) && !(focusMods.has(xe.module_id) && xm.some((m) => focusMods.has(m)));
    const cls = ["arch-xedge-group", sel ? "is-selected" : "", related ? "is-related" : "", dimmed && !sel ? "is-dimmed" : ""].filter(Boolean).join(" ");
    parts.push(`<g class="${cls}" data-arch-xedge-from="${esc(xe.module_id)}" data-arch-xedge-to="${esc(xe.node_id)}"><title>联调关联：${esc(xe.module_id)} → ${esc(xe.node_id)}</title><path class="arch-xedge-line" d="${xe.path}" marker-end="url(#arch-arrow-x)"></path></g>`);
  }

  return `<svg class="arch-svg" xmlns="http://www.w3.org/2000/svg" width="${layout.width}" height="${layout.height}" viewBox="0 0 ${layout.width} ${layout.height}" aria-hidden="true">${defs}${parts.join("")}</svg>`;
}

// ---------- 架构视图 HTML（统计条 / 工具栏 / 模块卡片 / 联调节点 / 兼容节点 / 详情） ----------

function archModuleBadgeHtml(state) {
  const s = archStateKey(state);
  return `<span class="arch-state-badge m-${s}" title="模块状态：${esc(ARCH_MODULE_STATE_LABEL[s] || s)}">${esc(ARCH_MODULE_STATE_LABEL[s] || s)}</span>`;
}

function archPriorityHtml(priority, small) {
  if (!priority) return "";
  return `<span class="arch-prio${small ? " arch-prio-sm" : ""} prio-${esc(priority)}">${esc(priority)}</span>`;
}

function archTierChipHtml(tier, descoped) {
  const t = archTier(tier);
  return `<span class="arch-tier tier-${t}${descoped ? " is-descoped" : ""}" title="质量档 ${esc(t)} · ${esc(ARCH_TIER_LABEL[t])}${descoped ? " · 已减重" : ""}">${t}${descoped ? "·减" : ""}</span>`;
}

function archTaskRowHtml(arch, t, ctx) {
  const triggerNodes = archArr(arch.xintegr).filter((x) => x.trigger_task_ids.includes(t.task_id)).map((x) => x.node_id);
  const sel = ctx.selTaskIds.has(t.task_id);
  const seq = Number.isFinite(t.seq) && t.seq > 0 ? t.seq : null;
  const tip = `${t.task_id} · ${t.title} · ${t.state_zh || t.state} · ${t.quality_tier_label}${t.descoped ? "（已减重）" : ""}${seq ? ` · 模块内第 ${seq} 批（同批可并行）` : ""}${triggerNodes.length ? " · 触发联调节点 " + triggerNodes.join("、") : ""}`;
  return `<div class="arch-task-row st-${t.state}${sel ? " is-selected" : ""}" data-arch-task="${esc(t.task_id)}" data-arch-task-state="${esc(t.state)}" data-arch-tier="${esc(t.quality_tier)}"${t.descoped ? ` data-arch-descoped="1"` : ""}${triggerNodes.length ? ` data-arch-xintegr="${esc(triggerNodes.join(" "))}"` : ""} role="button" tabindex="0" title="${esc(tip)}">
      <span class="dot st-${t.state}"></span>
      ${seq ? `<span class="arch-seq-chip" title="模块内第 ${seq} 批依赖层级 · 同批任务可并行">#${seq}</span>` : ""}
      <span class="arch-task-id">${esc(t.task_id)}</span>
      <span class="arch-task-title">${esc(t.title)}</span>
      ${archPriorityHtml(t.priority, true)}
      ${triggerNodes.length ? `<span class="arch-trig-mark" title="联调节点触发器：${esc(triggerNodes.join("、"))}">联调</span>` : ""}
      ${archTierChipHtml(t.quality_tier, t.descoped)}
    </div>`;
}

function archOrderedTasks(mod) {
  const tasks = archArr(mod && mod.tasks);
  const taskOrder = archArr(mod && mod.task_order);
  const rank = new Map(taskOrder.map((id, i) => [id, i]));
  return [...tasks].sort((a, b) => {
    const sa = Number.isFinite(a.seq) ? a.seq : 1; const sb = Number.isFinite(b.seq) ? b.seq : 1;
    if (sa !== sb) return sa - sb;
    const ra = rank.has(a.task_id) ? rank.get(a.task_id) : 1e6; const rb = rank.has(b.task_id) ? rank.get(b.task_id) : 1e6;
    if (ra !== rb) return ra - rb;
    return (a.order || 0) - (b.order || 0);
  });
}

function archModuleCardHtml(arch, mod, rect, ctx) {
  const collapsed = Boolean(ctx.collapsed[mod.module_id]);
  const isSel = ctx.selModule === mod.module_id;
  const inFocus = ctx.focusMods ? ctx.focusMods.has(mod.module_id) : false;
  const cls = ["arch-mod-card", "state-" + mod.state, isSel ? "is-selected" : "", inFocus && !isSel ? "is-related" : "", ctx.focusMods && !inFocus ? "is-dimmed" : "", collapsed ? "is-collapsed" : ""].filter(Boolean).join(" ");
  const fillCls = mod.state === "DONE" ? "fill-ok" : mod.state === "ACTIVE" ? "fill-gold" : mod.state === "PARTIAL" ? "fill-warn" : mod.state === "EMPTY" ? "fill-empty" : "fill-steel";
  const liveGroups = archArr(mod.live_groups);
  const rowsHtml = collapsed
    ? `<div class="arch-row-collapsed">任务已收起 · 完成 ${mod.done}/${mod.total}</div>`
    : (mod.tasks.length ? archOrderedTasks(mod).map((t) => archTaskRowHtml(arch, t, ctx)).join("") : `<div class="arch-empty-hint">尚未拆解任务</div>`);
  const waveNo = Number.isFinite(mod.wave) ? mod.wave + 1 : null;
  const orderNo = Number.isFinite(mod.order) && mod.order > 0 ? mod.order : null;
  const deps = archArr(mod.module_depends_on);
  const orderTip = `模块执行顺序：${orderNo ? "第 " + orderNo + " 位" : "未定"}${waveNo ? " · 第 " + waveNo + " 波" : ""}${deps.length ? " · 前置模块：" + deps.join("、") : " · 无前置模块（起点）"}${mod.cyclic ? " · 位于循环依赖中，按强连通分量展示" : ""}`;
  const orderChip = (waveNo || orderNo) ? `<span class="arch-order-chip" title="${esc(orderTip)}">${waveNo ? `W${waveNo}` : ""}${waveNo && orderNo ? "·" : ""}${orderNo ? `#${orderNo}` : ""}</span>` : "";
  const depsMeta = `<span class="arch-mod-deps" title="${esc(orderTip)}">${deps.length ? `前置 ${esc(deps.join("/"))}` : "无前置模块"}${mod.cyclic ? " · 循环" : ""}</span>`;
  const meta = [
    depsMeta,
    `<span class="arch-mod-done">完成 ${mod.done}/${mod.total}</span>`,
    mod.running ? `<span class="arch-meta-run tone-RUNNING">进行中 ${mod.running}</span>` : "",
    mod.failed ? `<span class="arch-meta-fail tone-FAILED">失败 ${mod.failed}</span>` : "",
    mod.blocked ? `<span class="arch-meta-blocked tone-BLOCKED">受阻 ${mod.blocked}</span>` : "",
    mod.descoped ? `<span class="arch-meta-descoped">减重 ${mod.descoped}</span>` : "",
  ].join("");
  const foot = `<footer class="arch-mod-foot">
    ${mod.groups.length ? mod.groups.slice(0, 2).map((g) => `<span class="arch-chip arch-group-chip${liveGroups.includes(g) ? " is-live" : ""}" title="执行组 ${esc(g)}${liveGroups.includes(g) ? " · 执行中" : ""}">组 ${esc(archShortId(g, 12))}${liveGroups.includes(g) ? " · 执行中" : ""}</span>`).join("") + (mod.groups.length > 2 ? `<span class="arch-chip arch-chip-ghost" title="该模块共 ${mod.groups.length} 个执行组：${esc(mod.groups.join("、"))}">+${mod.groups.length - 2}</span>` : "") : `<span class="arch-chip arch-chip-ghost">未入执行组</span>`}
    ${mod.xintegr_ids.length ? `<span class="arch-chip arch-x-chip" title="关联联调节点：${esc(mod.xintegr_ids.join("、"))}">联调 ${mod.xintegr_ids.length}</span>` : ""}
    <span class="arch-card-cta">详情 ›</span>
  </footer>`;
  return `<article class="${cls}" data-arch-module="${esc(mod.module_id)}" data-module-state="${esc(mod.state)}" data-arch-progress="${mod.progress_pct}" tabindex="0" role="button" aria-label="模块 ${esc(mod.module_id)} ${esc(mod.title)}，${esc(ARCH_MODULE_STATE_LABEL[mod.state] || mod.state)}，完成 ${mod.done}/${mod.total}" style="left:${rect.x}px;top:${rect.y}px;width:${rect.w}px;height:${rect.h}px">
    <header class="arch-mod-head">
      <div class="arch-mod-top">
        <span class="arch-mod-id">${esc(mod.module_id)}</span>
        ${orderChip}
        ${mod.gdd_ref ? `<span class="arch-mod-ref" title="GDD 引用">${esc(mod.gdd_ref)}</span>` : ""}
        ${archModuleBadgeHtml(mod.state)}
        ${mod.core ? `<span class="arch-chip arch-core-chip" title="核心模块">核心</span>` : ""}
        ${mod.pilot_role === "pilot" ? `<span class="arch-chip arch-pilot-chip" title="R-02 垂直切片试点模块">试点</span>` : mod.pilot_role === "expansion" ? `<span class="arch-chip arch-chip-ghost" title="R-02 扩面模块">扩面</span>` : ""}
        ${archPriorityHtml(mod.priority, false)}
        <button type="button" class="arch-collapse-btn" data-arch-toggle="${esc(mod.module_id)}" title="${collapsed ? "展开任务" : "收起任务"}" aria-label="${collapsed ? "展开" : "收起"}模块 ${esc(mod.module_id)} 的任务">${collapsed ? "▸" : "▾"}</button>
      </div>
      <div class="arch-mod-title" title="${esc(mod.title)}">${esc(mod.title)}</div>
      <div class="arch-mod-meta">${meta}</div>
      <div class="track arch-mod-track" role="progressbar" aria-label="${esc(mod.module_id)} 进度" aria-valuenow="${mod.progress_pct}" aria-valuemin="0" aria-valuemax="100"><div class="fill ${fillCls}" style="width:${mod.progress_pct}%"></div></div>
    </header>
    <div class="arch-mod-body">${rowsHtml}</div>
    ${foot}
  </article>`;
}

function archXCardHtml(arch, x, rect, ctx) {
  const mids = archXintegrModuleIds(arch, x);
  const isSel = ctx.selX === x.node_id;
  const taskHit = Boolean(ctx.focus) && ctx.focus.type === "task" && x.trigger_task_ids.includes(ctx.focus.id);
  const inFocus = ctx.focusMods ? mids.some((m) => ctx.focusMods.has(m)) : true;
  const cls = ["arch-x-card", "st-" + x.state, isSel || taskHit ? "is-selected" : "", inFocus && !(isSel || taskHit) ? "is-related" : "", ctx.focusMods && !inFocus ? "is-dimmed" : ""].filter(Boolean).join(" ");
  const symText = x.symbols.length ? x.symbols.slice(0, 4).join(" · ") + (x.symbols.length > 4 ? " …" : "") : "无 symbol";
  return `<article class="${cls}" data-arch-xinteg-card="${esc(x.node_id)}" data-arch-x-state="${esc(x.state)}" data-arch-x-modules="${esc(mids.join(" "))}" data-arch-triggers="${esc(x.trigger_task_ids.join(" "))}" style="left:${rect.x}px;top:${rect.y}px;width:${rect.w}px;height:${rect.h}px" tabindex="0" role="button" aria-label="联调节点 ${esc(x.node_id)} ${esc(x.title)}，${esc(x.status_zh)}，触发任务 ${x.done}/${x.total}">
    <div class="arch-x-top"><span class="arch-x-id">${esc(x.node_id)}</span><span class="arch-state-badge x-${x.state}">${esc(x.status_zh)}</span></div>
    <div class="arch-x-title" title="${esc(x.title)}">${esc(x.title)}</div>
    <div class="arch-x-mods">${mids.length ? mids.map((m) => `<span class="arch-x-mod">${esc(m)}</span>`).join("") : `<span class="arch-muted">未关联模块</span>`}<span class="arch-x-trig">触发 ${x.done}/${x.total}</span>${x.checks.length ? `<span class="arch-x-check-count">检查 ${x.checks.length}</span>` : ""}</div>
    <div class="arch-x-syms" title="${esc(x.symbols.join(", ") || "无 symbol")}">${esc(symText)}</div>
  </article>`;
}

function archUnassignedCardHtml(arch, t, rect, ctx) {
  const isSel = ctx.selTaskIds.has(t.task_id) && Boolean(ctx.focus) && ctx.focus.type === "task";
  const triggerNodes = archArr(arch.xintegr).filter((x) => x.trigger_task_ids.includes(t.task_id)).map((x) => x.node_id);
  const cls = ["arch-u-card", "st-" + t.state, isSel ? "is-selected" : ""].filter(Boolean).join(" ");
  const tip = `${t.task_id} · ${t.title} · ${t.state_zh || t.state}${triggerNodes.length ? " · 触发联调节点 " + triggerNodes.join("、") : ""}`;
  return `<article class="${cls}" data-arch-unassigned="${esc(t.task_id)}" data-arch-u-state="${esc(t.state)}" style="left:${rect.x}px;top:${rect.y}px;width:${rect.w}px;height:${rect.h}px" tabindex="0" role="button" title="${esc(tip)}">
    <div class="arch-u-top"><span class="dot st-${t.state}"></span><span class="arch-u-id">${esc(t.task_id)}</span>${archPriorityHtml(t.priority, true)}</div>
    <div class="arch-u-title">${esc(t.title)}</div>
  </article>`;
}

function archLegendHtml(edgeKind) {
  const kinds = [{ k: "all", label: "全部关联" }, { k: "contract", label: "contract 契约" }, { k: "arbitration", label: "arbitration 仲裁" }, { k: "dependency", label: "dependency 依赖" }];
  const kindBtns = kinds.map(({ k, label }) => `<button type="button" class="arch-kind-filter kind-${k}${edgeKind === k ? " is-active" : ""}" data-arch-edge-kind="${k}" aria-pressed="${edgeKind === k ? "true" : "false"}" title="筛选 ${k === "all" ? "全部" : k} 类型的跨模块关联边"><span class="arch-kind-swatch kind-${k}"></span>${esc(label)}</button>`).join("");
  return `<div class="arch-legend">
    <div class="arch-legend-group"><span class="arch-legend-title">模块状态</span><span class="arch-legend-item"><span class="arch-swatch m-DONE"></span>已完成</span><span class="arch-legend-item"><span class="arch-swatch m-ACTIVE"></span>进行中</span><span class="arch-legend-item"><span class="arch-swatch m-PARTIAL"></span>部分完成</span><span class="arch-legend-item"><span class="arch-swatch m-PENDING"></span>未开始</span><span class="arch-legend-item"><span class="arch-swatch m-EMPTY"></span>无任务</span></div>
    <div class="arch-legend-group"><span class="arch-legend-title">关联边</span>${kindBtns}<span class="arch-legend-item"><span class="arch-xedge-swatch"></span>联调关联</span></div>
    <div class="arch-legend-group arch-legend-tiers"><span class="arch-legend-title">质量档</span><span class="arch-legend-item">${archTierChipHtml("Q3", false)} 完整交付</span><span class="arch-legend-item">${archTierChipHtml("Q2", true)} 轻度减重</span><span class="arch-legend-item">${archTierChipHtml("Q1", true)} 大幅减重</span><span class="arch-legend-item">${archTierChipHtml("Q0", true)} 延后/裁剪</span></div>
  </div>`;
}

function archStatsHtml(arch) {
  const s = arch.stats;
  const pending = arch.descoping.pending_count || 0;
  const src = ARCH_SOURCE_LABEL[arch.source] || arch.source || "未知来源";
  return `<section class="arch-stats" aria-label="架构视图统计">
    <div class="arch-stat"><span class="arch-stat-label">已完成模块</span><strong class="arch-stat-value" data-arch-stat="modules">${s.modules_done}/${s.modules_total}</strong></div>
    <div class="arch-stat"><span class="arch-stat-label">任务</span><strong class="arch-stat-value" data-arch-stat="tasks">${s.tasks_done}/${s.tasks_total}</strong><span class="arch-stat-sub">进行中 ${s.tasks_running} · 失败 ${s.tasks_failed}</span></div>
    <div class="arch-stat"><span class="arch-stat-label">联调节点</span><strong class="arch-stat-value" data-arch-stat="xintegr">${s.xintegr_done}/${s.xintegr_total}</strong></div>
    <div class="arch-stat${s.descoped_tasks || pending ? " has-descoping" : ""}"><span class="arch-stat-label">已减重</span><strong class="arch-stat-value" data-arch-stat="descoped">${s.descoped_tasks}</strong><span class="arch-stat-unit">个</span>${pending ? `<span class="arch-pending-chip" data-arch-pending="${pending}" title="存在待人工审批的减重提案">待审批提案 ${pending}</span>` : ""}</div>
    <div class="arch-stat arch-stat-source"><span class="arch-stat-label">规划来源</span><span class="arch-chip arch-source-chip">${esc(src)}</span><span class="arch-stat-sub">${esc(arch.schema_version)}</span></div>
  </section>`;
}

function buildArchitectureHtml(archOrTopology, opts) {
  const o = opts || {};
  let arch = archOrTopology;
  if (arch && arch.architecture) arch = normalizeArchitecture(arch, o.session || null);
  // 只接受架构视图（normalizeArchitecture 的产物，或带 .architecture 的 /topology 响应）。
  // 旧拓扑（project-topology/v1、deriveTopology 的回退结果）没有 descoping/stats/数组型 xintegr → 一律返回空串走旧渲染。
  if (!arch || typeof arch !== "object" || arch.schema_version === "project-topology/v1") return "";
  if (!Array.isArray(arch.modules) || !arch.modules.length || !arch.stats || !arch.descoping || !Array.isArray(arch.xintegr)) return "";
  const L = ARCH_LAYOUT;
  const focus = o.focus === undefined ? archViewState.focus : o.focus;
  const collapsed = o.collapsed === undefined ? archViewState.collapsed : o.collapsed;
  const edgeKind = ["all", "contract", "arbitration", "dependency"].includes(o.edgeKind) ? o.edgeKind : (o.edgeKind === undefined ? (archViewState.edgeKind || "all") : "all");
  const zoom = archClamp(Number(o.zoom === undefined ? archViewState.zoom : o.zoom) || 1, L.zoomMin, L.zoomMax);
  // 旧项目在途补齐（backfill_mode=visual_only）：顶部显示只读诊断横幅；可经 opts.readonly / arch.backfill_mode 触发。
  const readonly = o.readonly === true || o.backfillMode === "visual_only" || arch.backfill_mode === "visual_only" || arch.backfill === "visual_only" || arch.backfill === true || arch.executable === false;

  const aggEdges = aggregateArchLinks(arch);
  const layout = computeArchLayout(arch, { collapsed, aggEdges });
  const edges = buildArchEdges(arch, layout, aggEdges);
  const xEdges = buildArchXEdges(arch, layout);
  const focusMods = archFocusModules(arch, aggEdges, xEdges, focus);

  const selModule = focus && focus.type === "module" ? focus.id : (focus && focus.type === "task" ? archTaskModuleId(arch, focus.id) : "");
  const selX = focus && focus.type === "xinteg" ? focus.id : "";
  const selTaskIds = new Set();
  if (focus && focus.type === "task") selTaskIds.add(focus.id);
  if (focus && focus.type === "xinteg") {
    const fx = archFindXintegr(arch, focus.id);
    if (fx) fx.trigger_task_ids.forEach((tid) => selTaskIds.add(tid));
  }
  const ctx = { arch, aggEdges, edges, xEdges, focus, focusMods, selModule, selX, selTaskIds, collapsed, layout };

  const svg = buildArchitectureEdgesSvg(arch, layout, { aggEdges, edges, xEdges, focus, edgeKind, focusMods });

  let body = svg;
  // v6.2：波次横带——按硬依赖推导的执行波次分区展示；同波模块可并行，软关联不参与分层。
  for (const band of archArr(layout.waves)) {
    const wmods = band.module_ids.map((id) => archFindModule(arch, id)).filter(Boolean);
    const wTasks = wmods.reduce((n, m) => n + archArr(m.tasks).length, 0);
    const wDone = wmods.reduce((n, m) => n + archArr(m.tasks).filter((t) => t.done).length, 0);
    const wModDone = wmods.filter((m) => m.state === "DONE").length;
    body += `<div class="arch-wave-band-title" data-arch-wave="${esc(String(band.wave))}" style="left:${L.padX}px;top:${band.titleY}px;width:${layout.width - L.padX * 2}px">
      <span class="arch-band-name">${esc(band.label)}</span>
      <span class="arch-band-sub">${band.count} 个模块${band.count > 1 ? " · 同波可并行" : " · 串行等待上游"} · 模块完成 ${wModDone}/${band.count} · 任务 ${wDone}/${wTasks}${band.cyclic ? " · 含循环依赖（按强连通分量展示）" : ""}</span>
      <span class="arch-band-count">${band.count} 模块</span>
    </div>`;
    body += `<div class="arch-wave-band-rule" style="left:${L.padX}px;top:${band.titleY + 25}px;width:${layout.width - L.padX * 2}px"></div>`;
  }
  const xBand = layout.bands.xintegr;
  if (xBand) {
    const xDone = arch.xintegr.filter((x) => x.state === "SUCCEEDED").length;
    body += `<div class="arch-band-title arch-band-x" style="left:${L.padX}px;top:${xBand.titleY}px;width:${layout.width - L.padX * 2}px"><span class="arch-band-name">联调节点</span><span class="arch-band-sub">跨模块集成里程碑 · 触发任务在模块卡片内带「联调」标记</span><span class="arch-band-count">完成 ${xDone}/${arch.xintegr.length}</span></div>`;
  }
  const uBand = layout.bands.unassigned;
  if (uBand) {
    body += `<div class="arch-band-title arch-band-u" style="left:${L.padX}px;top:${uBand.titleY}px;width:${layout.width - L.padX * 2}px"><span class="arch-band-name">兼容节点</span><span class="arch-band-sub">基础工程 / 模块联调 / 终验（不属于策划模块）</span><span class="arch-band-count">${layout.legacy_nodes.length} 项</span></div>`;
  }
  for (const rect of layout.modules) {
    const mod = archFindModule(arch, rect.module_id);
    if (mod) body += archModuleCardHtml(arch, mod, rect, ctx);
  }
  for (const rect of layout.xintegr) {
    const x = archFindXintegr(arch, rect.node_id);
    if (x) body += archXCardHtml(arch, x, rect, ctx);
  }
  layout.unassigned.forEach((rect, i) => {
    const t = layout.legacy_nodes[i];
    if (t) body += archUnassignedCardHtml(arch, t, rect, ctx);
  });

  const focusKey = focus && focus.type && focus.id ? `${focus.type}:${focus.id}` : "";
  const detail = buildArchDetailHtml(arch, { focus });

  return `<div class="arch-root" data-arch-focus="${esc(focusKey)}" data-arch-edge-filter="${esc(edgeKind)}" data-arch-source="${esc(arch.source)}">
    ${readonly ? buildArchReadonlyBannerHtml() : ""}
    ${archStatsHtml(arch)}
    <div class="arch-toolbar">
      ${archLegendHtml(edgeKind)}
      <div class="arch-zoom" role="group" aria-label="缩放">
        <button type="button" class="arch-zoom-btn" data-arch-zoom="out" title="缩小" aria-label="缩小">−</button>
        <span id="arch-zoom-label" class="arch-zoom-label" title="当前缩放比例">${Math.round(zoom * 100)}%</span>
        <button type="button" class="arch-zoom-btn" data-arch-zoom="in" title="放大" aria-label="放大">＋</button>
        <button type="button" class="arch-zoom-btn arch-zoom-fit" data-arch-zoom="reset" title="适应宽度并重置缩放">适应</button>
      </div>
    </div>
    <div class="arch-hint">按硬依赖分波（W1、W2…）：同波模块可并行，软关联只提示不决定顺序；任务前 <span class="arch-seq-chip">#n</span> 表示模块内第 n 批依赖层级（同批可并行）。点击模块 / 任务 / 联调节点 / 关联边查看详情，再次点击取消聚焦；Ctrl + 滚轮缩放，拖拽空白处平移。</div>
    <div class="arch-main">
      <div class="arch-canvas-col">
        <div class="arch-canvas-scroll" id="arch-canvas-scroll" tabindex="-1">
          <div class="arch-canvas-sizer" id="arch-canvas-sizer" style="width:${Math.round(layout.width * zoom)}px;height:${Math.round(layout.height * zoom)}px">
            <div class="arch-world" id="arch-world" data-world-w="${layout.width}" data-world-h="${layout.height}" style="width:${layout.width}px;height:${layout.height}px;transform:scale(${zoom});transform-origin:0 0">
              ${body}
            </div>
          </div>
        </div>
      </div>
      <aside class="arch-detail-slot" id="arch-detail-slot" aria-live="polite">${detail}</aside>
    </div>
  </div>`;
}

// ---------- v6.2 四阶段泳道（模块 × 四阶段；无旧 6 角色行） ----------

function phaseModulesOrdered(arch) {
  const mods = archArr(arch && arch.modules);
  const idx = new Map(mods.map((m, i) => [m.module_id, i]));
  return [...mods].sort((a, b) => {
    const wa = Number.isFinite(a.wave) ? a.wave : 0; const wb = Number.isFinite(b.wave) ? b.wave : 0;
    if (wa !== wb) return wa - wb;
    const oa = Number.isFinite(a.order) ? a.order : idx.get(a.module_id) + 1; const ob = Number.isFinite(b.order) ? b.order : idx.get(b.module_id) + 1;
    if (oa !== ob) return oa - ob;
    return idx.get(a.module_id) - idx.get(b.module_id);
  });
}

function phaseStageOf(t) {
  const d = archStr(t && t.dev_stage, "");
  if (STAGES.some((s) => s.id === d)) return d;
  const kind = archStr(t && t.kind, "").toUpperCase();
  const id = archStr(t && t.task_id, "").toUpperCase();
  if (kind === "QA_FINAL" || id === "QA-FINAL" || id.startsWith("QA-")) return "DEV_STAGE_4";
  if (kind === "INTEG" || kind === "XINTEG" || id.startsWith("INTEG") || id.startsWith("XINTEG")) return "DEV_STAGE_3";
  if (kind === "TECH" || id.startsWith("TECH")) return "DEV_STAGE_1";
  return "DEV_STAGE_2";
}

// 模块对之间的关联计数：dependency 来自任务跨模块 depends_on（或 hard dependency 链路），
// arbitration / contract 来自 cross_links。矩阵与行头共用同一口径。
function phaseLinkIndex(arch) {
  const pairs = new Map();
  const key = (a, b) => `${a}→${b}`;
  const ensure = (fm, tm) => {
    const k = key(fm, tm);
    if (!pairs.has(k)) pairs.set(k, { dependency: 0, arbitration: 0, contract: 0 });
    return pairs.get(k);
  };
  const taskToMod = new Map();
  archArr(arch && arch.modules).forEach((m) => archArr(m.tasks).forEach((t) => taskToMod.set(t.task_id, m.module_id)));
  const taskDeps = new Map();
  archArr(arch && arch.modules).forEach((m) => archArr(m.tasks).forEach((t) => {
    archArr(t.depends_on).forEach((d) => {
      const dm = taskToMod.get(d);
      if (dm && dm !== m.module_id) taskDeps.set(key(dm, m.module_id), (taskDeps.get(key(dm, m.module_id)) || 0) + 1);
    });
  }));
  for (const l of archArr(arch && arch.cross_links)) {
    const fm = resolveArchModuleId(arch, l.from_module) || taskToMod.get(l.from_task);
    const tm = resolveArchModuleId(arch, l.to_module) || taskToMod.get(l.to_task);
    if (!fm || !tm || fm === tm) continue;
    const k = archKindKey(l.kind);
    if (k === "dependency" || k === "arbitration" || k === "contract") ensure(fm, tm)[k] += 1;
  }
  for (const [k, n] of taskDeps) {
    const [fm, tm] = k.split("→");
    const p = ensure(fm, tm);
    if (p.dependency === 0) p.dependency = n;
  }
  // 后端/推导出的 module_depends_on 作为兜底（极端情况下只有聚合依赖、没有明细链）。
  archArr(arch && arch.modules).forEach((m) => archArr(m.module_depends_on).forEach((fm) => {
    if (fm && fm !== m.module_id) { const p = ensure(fm, m.module_id); if (p.dependency === 0) p.dependency = 1; }
  }));
  return pairs;
}

function phasePairCodes(p, edgeKind) {
  if (!p) return [];
  const kinds = edgeKind && edgeKind !== "all" ? [edgeKind] : ["dependency", "arbitration", "contract"];
  const code = { dependency: "D", arbitration: "A", contract: "C" };
  return kinds.filter((k) => p[k] > 0).map((k) => ({ kind: k, code: code[k], count: p[k], text: `${code[k]}${p[k]}` }));
}

function phasePairTitle(fm, tm, p) {
  const bits = [];
  if (p.dependency) bits.push(`硬依赖 ${p.dependency}`);
  if (p.arbitration) bits.push(`仲裁 ${p.arbitration}`);
  if (p.contract) bits.push(`契约 ${p.contract}`);
  return `${fm} → ${tm}：${bits.length ? bits.join("，") : "无直接关联"}`;
}

function buildPhaseMatrixHtml(arch, edgeKind, open) {
  const mods = phaseModulesOrdered(arch);
  if (mods.length < 2) return "";
  const pairs = phaseLinkIndex(arch);
  const colHeads = mods.map((m) => `<th scope="col"><button type="button" class="phase-mx-mod" data-phase-module="${esc(m.module_id)}" title="${esc(m.module_id + " · " + m.title)}">${esc(m.module_id)}</button></th>`).join("");
  const rows = mods.map((fm) => {
    const cells = mods.map((tm) => {
      if (fm.module_id === tm.module_id) return `<td class="phase-mx-cell is-self" title="同一模块">·</td>`;
      const p = pairs.get(`${fm.module_id}→${tm.module_id}`);
      const codes = phasePairCodes(p, edgeKind);
      const title = phasePairTitle(fm.module_id, tm.module_id, p || { dependency: 0, arbitration: 0, contract: 0 });
      if (!codes.length) return `<td class="phase-mx-cell is-empty" title="${esc(title)}">·</td>`;
      return `<td class="phase-mx-cell has-link"><button type="button" class="phase-mx-btn" data-phase-matrix-from="${esc(fm.module_id)}" data-phase-matrix-to="${esc(tm.module_id)}" aria-label="${esc(title + "；点击查看关联详情")}" title="${esc(title + "；点击查看关联详情")}">${codes.map((c) => `<span class="phase-mx-code kind-${c.kind}">${esc(c.text)}</span>`).join("")}</button></td>`;
    }).join("");
    return `<tr><th scope="row"><button type="button" class="phase-mx-mod" data-phase-module="${esc(fm.module_id)}" title="${esc(fm.module_id + " · " + fm.title)}"><span class="phase-mx-wave">W${Number.isFinite(fm.wave) ? fm.wave + 1 : 1}</span>${esc(fm.module_id)}</button></th>${cells}</tr>`;
  }).join("");
  const totalLinks = [...pairs.values()].reduce((n, p) => n + p.dependency + p.arbitration + p.contract, 0);
  return `<details class="phase-matrix"${open === false ? "" : " open"} data-phase-matrix="1">
    <summary>模块关联矩阵 <span class="phase-matrix-sub">行 → 列（上游/来源 → 下游/接收） · D 硬依赖 · A 仲裁 · C 契约 · 共 ${totalLinks} 条关系 · 点击单元格查看该关联详情</span></summary>
    <div class="phase-matrix-scroll">
      <table class="phase-matrix-table" aria-label="模块关联矩阵">
        <thead><tr><th scope="col" class="phase-mx-corner">上游 ↓ / 下游 →</th>${colHeads}</tr></thead>
        <tbody>${rows}</tbody>
      </table>
    </div>
    <div class="phase-matrix-note">D 决定执行波次（硬依赖，必须等待）；A 仲裁与 C 契约是跨模块联调时必须对齐的软关联，不决定排期。空白格表示两模块无直接关联。</div>
  </details>`;
}

function buildPhaseLaneHtml(arch, mod, ctx) {
  const focus = ctx.focus;
  const tasks = archOrderedTasks(mod);
  const deps = archArr(mod.module_depends_on);
  const blocks = archArr(mod.module_blocks);
  const xs = archArr(mod.xintegr_ids);
  const pairs = ctx.pairs;
  let relCount = 0;
  for (const [k, p] of pairs) {
    const [a, b] = k.split("→");
    if (a === mod.module_id || b === mod.module_id) relCount += p.dependency + p.arbitration + p.contract;
  }
  const sel = Boolean(focus) && ((focus.type === "module" && focus.id === mod.module_id) || (focus.type === "task" && tasks.some((t) => t.task_id === focus.id)));
  const fillCls = mod.state === "DONE" ? "fill-ok" : mod.state === "ACTIVE" ? "fill-gold" : mod.state === "PARTIAL" ? "fill-warn" : mod.state === "EMPTY" ? "fill-empty" : "fill-steel";
  const waveNo = Number.isFinite(mod.wave) ? mod.wave + 1 : null;
  const orderNo = Number.isFinite(mod.order) ? mod.order : null;
  const depChips = deps.length ? deps.map((id) => `<span class="phase-rel-chip" data-phase-module="${esc(id)}" title="前置模块 ${esc(id)}（硬依赖）；点击查看">${esc(id)}</span>`).join("") : `<span class="phase-rel-empty">无（起点）</span>`;
  const blockChips = blocks.length ? blocks.map((id) => `<span class="phase-rel-chip phase-rel-chip-out" data-phase-module="${esc(id)}" title="下游模块 ${esc(id)}；点击查看">${esc(id)}</span>`).join("") : `<span class="phase-rel-empty">—</span>`;
  const head = `<div class="phase-lane-head${sel ? " is-selected" : ""}" data-phase-module="${esc(mod.module_id)}" role="button" tabindex="0" aria-label="模块 ${esc(mod.module_id)} ${esc(mod.title)}，${esc(ARCH_MODULE_STATE_LABEL[mod.state] || mod.state)}，第 ${waveNo || "?"} 波，全序第 ${orderNo || "?"} 位，完成 ${mod.done}/${mod.total}">
    <div class="phase-lane-top"><span class="arch-order-chip" title="执行顺序：第 ${waveNo || "?"} 波 · 全序 #${orderNo || "?"}">${waveNo ? `W${waveNo}` : ""}${waveNo && orderNo ? "·" : ""}${orderNo ? `#${orderNo}` : ""}</span><span class="arch-mod-id">${esc(mod.module_id)}</span>${archModuleBadgeHtml(mod.state)}${mod.core ? `<span class="arch-chip arch-core-chip">核心</span>` : ""}${mod.priority ? archPriorityHtml(mod.priority, false) : ""}</div>
    <div class="phase-lane-title" title="${esc(mod.title)}">${esc(mod.title)}</div>
    <div class="phase-lane-meta"><span class="phase-lane-done">完成 ${mod.done}/${mod.total}</span>${mod.running ? `<span class="phase-lane-run">进行中 ${mod.running}</span>` : ""}${mod.failed ? `<span class="phase-lane-fail">失败 ${mod.failed}</span>` : ""}${mod.descoped ? `<span class="phase-lane-descoped">减重 ${mod.descoped}</span>` : ""}<span class="phase-rel-count" title="该模块参与的全部跨模块关系（硬依赖 + 仲裁 + 契约）">关联 ${relCount}</span></div>
    <div class="track phase-lane-track" role="progressbar" aria-label="${esc(mod.module_id)} 进度" aria-valuenow="${mod.progress_pct}" aria-valuemin="0" aria-valuemax="100"><div class="fill ${fillCls}" style="width:${mod.progress_pct}%"></div></div>
    <div class="phase-lane-rel"><span class="phase-rel-label">前置</span>${depChips}<span class="phase-rel-label">下游</span>${blockChips}</div>
    ${xs.length ? `<div class="phase-lane-x" title="关联联调节点：${esc(xs.join("、"))}">联调检查点 ${xs.map((id) => `<code class="arch-sym">${esc(id)}</code>`).join(" ")}</div>` : ""}
  </div>`;
  const cells = STAGES.map((stage) => {
    const list = tasks.filter((t) => phaseStageOf(t) === stage.id);
    const cards = list.length ? list.map((t) => {
      const seq = Number.isFinite(t.seq) && t.seq > 0 ? t.seq : null;
      const triggerNodes = archArr(arch.xintegr).filter((x) => x.trigger_task_ids.includes(t.task_id)).map((x) => x.node_id);
      const isSel = Boolean(focus) && focus.type === "task" && focus.id === t.task_id;
      const tip = `${t.task_id} · ${t.title} · ${t.state_zh || t.state} · ${t.quality_tier_label}${t.descoped ? "（已减重）" : ""}${seq ? ` · 模块内第 ${seq} 批` : ""}${triggerNodes.length ? " · 触发联调节点 " + triggerNodes.join("、") : ""}`;
      return `<button type="button" class="phase-task st-${t.state}${isSel ? " is-selected" : ""}${t.descoped ? " is-descoped" : ""}" data-phase-task="${esc(t.task_id)}" data-phase-task-state="${esc(t.state)}" data-phase-task-stage="${esc(stage.id)}" title="${esc(tip)}" aria-label="${esc(tip)}">
        <span class="phase-task-top"><span class="dot st-${t.state}"></span>${seq ? `<span class="arch-seq-chip" title="模块内第 ${seq} 批依赖层级 · 同批可并行">#${seq}</span>` : ""}<span class="phase-task-id">${esc(t.task_id)}</span>${archPriorityHtml(t.priority, true)}${archTierChipHtml(t.quality_tier, t.descoped)}</span>
        <span class="phase-task-title" title="${esc(t.title)}">${esc(t.title)}</span>
        <span class="phase-task-foot"><span class="phase-task-state">${esc(t.state_zh || t.state)}</span>${triggerNodes.length ? `<span class="phase-task-trig">联调</span>` : ""}${t.kind ? `<span class="phase-task-kind">${esc(t.kind)}</span>` : ""}</span>
      </button>`;
    }).join("") : `<div class="phase-cell-empty">—</div>`;
    return `<div class="phase-cell" data-phase-stage="${esc(stage.id)}" data-phase-module="${esc(mod.module_id)}" data-phase-count="${list.length}">${cards}</div>`;
  }).join("");
  return `<section class="phase-lane${sel ? " is-selected" : ""}" data-phase-lane="${esc(mod.module_id)}" data-phase-wave="${esc(String(mod.wave))}" aria-label="模块泳道 ${esc(mod.module_id)}"><div class="phase-lane-grid">${head}${cells}</div></section>`;
}

function buildPhaseSideBandsHtml(arch, focus) {
  const xs = archArr(arch.xintegr);
  let html = "";
  if (xs.length) {
    html += `<section class="phase-side-band" data-phase-xband="1"><div class="phase-side-band-title"><span>跨模块联调检查点</span><span class="phase-side-band-sub">触发任务完成才会激活 · 点击查看检查项与触发任务（联调检查点不代表真实集成测试已通过）</span></div><div class="phase-side-grid">${xs.map((x) => {
      const mids = archXintegrModuleIds(arch, x);
      const sel = Boolean(focus) && focus.type === "xinteg" && focus.id === x.node_id;
      return `<button type="button" class="phase-x-card st-${x.state}${sel ? " is-selected" : ""}" data-phase-xinteg="${esc(x.node_id)}" title="${esc(x.node_id + " · " + x.title + " · " + x.status_zh)}">
        <span class="phase-x-top"><span class="phase-x-id">${esc(x.node_id)}</span><span class="arch-state-badge x-${x.state}">${esc(x.status_zh)}</span></span>
        <span class="phase-x-title">${esc(x.title)}</span>
        <span class="phase-x-meta">${mids.length ? mids.map((m) => `<span class="arch-x-mod">${esc(m)}</span>`).join("") : "未关联模块"}<span class="phase-x-trig">触发 ${x.done}/${x.total}</span>${x.checks.length ? `<span class="phase-x-check">检查 ${x.checks.length}</span>` : ""}</span>
      </button>`;
    }).join("")}</div></section>`;
  }
  const un = archLegacyNodes(arch);
  if (un.length) {
    html += `<section class="phase-side-band" data-phase-uband="1"><div class="phase-side-band-title"><span>基础工程 / 终验 / 兼容任务</span><span class="phase-side-band-sub">不属于策划模块但属于项目 DAG 的任务；点击查看详情</span></div><div class="phase-side-grid phase-side-grid-tasks">${un.map((t) => {
      const sel = Boolean(focus) && focus.type === "task" && focus.id === t.task_id;
      const tip = `${t.task_id} · ${t.title} · ${t.state_zh || t.state}`;
      return `<button type="button" class="phase-u-card st-${t.state}${sel ? " is-selected" : ""}" data-phase-unassigned="${esc(t.task_id)}" title="${esc(tip)}"><span class="dot st-${t.state}"></span><span class="phase-u-id">${esc(t.task_id)}</span><span class="phase-u-title">${esc(t.title)}</span><span class="phase-u-state">${esc(t.state_zh || t.state)}</span></button>`;
    }).join("")}</div></section>`;
  }
  return html;
}

function buildPhaseSwimlaneHtml(archOrTopology, opts) {
  const o = opts || {};
  let arch = archOrTopology;
  if (arch && arch.architecture) arch = normalizeArchitecture(arch, o.session || null);
  if (!arch || typeof arch !== "object" || arch.schema_version === "project-topology/v1") return "";
  if (!Array.isArray(arch.modules) || !arch.modules.length || !arch.stats || !arch.descoping || !Array.isArray(arch.xintegr)) return "";
  const focus = o.focus === undefined ? archViewState.focus : o.focus;
  const edgeKind = ["all", "contract", "arbitration", "dependency"].includes(o.edgeKind) ? o.edgeKind : (o.edgeKind === undefined ? (archViewState.edgeKind || "all") : "all");
  const readonly = o.readonly === true || o.backfillMode === "visual_only" || arch.backfill_mode === "visual_only" || arch.backfill === "visual_only" || arch.backfill === true || arch.executable === false;
  const mods = phaseModulesOrdered(arch);
  const pairs = phaseLinkIndex(arch);
  const lanes = mods.map((m) => buildPhaseLaneHtml(arch, m, { focus, pairs })).join("");
  const matrix = buildPhaseMatrixHtml(arch, edgeKind, o.matrixOpen);
  const sideBands = buildPhaseSideBandsHtml(arch, focus);
  const stageHead = `<div class="phase-grid-head"><div class="phase-grid-corner">模块 ↓ / 四阶段 →</div>${STAGES.map((s) => `<div class="phase-grid-stage" data-phase-stage-head="${esc(s.id)}"><span class="phase-grid-stage-title">${esc(s.title)}</span><span class="phase-grid-stage-sub">${esc(s.sub)}</span></div>`).join("")}</div>`;
  const focusKey = focus && focus.type && focus.id ? `${focus.type}:${focus.id}` : "";
  const detail = buildArchDetailHtml(arch, { focus });
  return `<div class="arch-root phase-root" data-phase-root="1" data-arch-focus="${esc(focusKey)}" data-arch-edge-filter="${esc(edgeKind)}" data-phase-edge-filter="${esc(edgeKind)}" data-arch-source="${esc(arch.source)}">
    ${readonly ? buildArchReadonlyBannerHtml() : ""}
    ${archStatsHtml(arch)}
    <div class="phase-toolbar">${archLegendHtml(edgeKind)}<span class="phase-toolbar-note">行 = 模块（按硬依赖波次与全序） · 列 = 四阶段 · 任务 #n = 模块内依赖批次（同批可并行）</span></div>
    <div class="arch-hint">按模块查看每个模块在四阶段里做了什么、还剩什么；行头显示波次/全序/前置与下游模块，顶部矩阵显示模块间硬依赖（D）、仲裁（A）与契约（C）。点击模块、任务、矩阵单元格或联调检查点查看详情；再次点击取消聚焦。</div>
    ${matrix}
    <div class="arch-main phase-main">
      <div class="phase-board-col">
        <div class="phase-board-scroll" id="phase-board-scroll" tabindex="-1">
          <div class="phase-board-inner">
            ${stageHead}
            <div class="phase-lanes">${lanes || `<div class="phase-empty-all">暂无可展示的模块。</div>`}</div>
            ${sideBands}
          </div>
        </div>
      </div>
      <aside class="arch-detail-slot phase-detail-slot" id="phase-detail-slot" aria-live="polite">${detail}</aside>
    </div>
  </div>`;
}

function renderPhaseSwimlane(arch, ui) {
  if (typeof document === "undefined" || !arch) return false;
  const wrap = document.getElementById("dag-canvas-wrap");
  if (!wrap) return false;
  let embedded = false;
  try { embedded = typeof window !== "undefined" && !!window.self && window.self !== window.top; } catch (_) { embedded = true; }
  const html = buildPhaseSwimlaneHtml(arch, { focus: archViewState.focus, edgeKind: archViewState.edgeKind, matrixOpen: !embedded });
  if (!html) return false;
  const prev = document.getElementById("phase-board-scroll");
  const keep = prev && prev.parentElement && typeof prev.scrollTop === "number" ? { top: prev.scrollTop, left: prev.scrollLeft } : null;
  wrap.classList.remove("arch-wrap", "arch-plan-wrap");
  wrap.classList.add("phase-wrap");
  wrap.innerHTML = html;
  bindPhaseEvents(wrap);
  const scroller = document.getElementById("phase-board-scroll");
  if (scroller) {
    if (keep) { scroller.scrollTop = keep.top; scroller.scrollLeft = keep.left; }
    else {
      const active = scroller.querySelector(".phase-task.is-selected, .phase-lane.is-selected, .phase-matrix .is-selected");
      if (active && typeof active.scrollIntoView === "function") {
        try { active.scrollIntoView({ block: "nearest", inline: "nearest" }); } catch { /* ignore */ }
      }
    }
  }
  return true;
}

function phaseFocusTask(tid) {
  if (!tid) return;
  archViewState.focus = { type: "task", id: tid };
  if (sessionData && sessionData.tasks && sessionData.tasks[tid] && typeof selectTask === "function") selectTask(tid);
  else renderDagView();
}

function phaseHandleClick(ev) {
  const root = ev.currentTarget;
  const target = ev.target;
  if (!root || !target || typeof target.closest !== "function") return;
  const kindBtn = target.closest("[data-arch-edge-kind]");
  if (kindBtn) {
    const k = kindBtn.getAttribute("data-arch-edge-kind");
    archViewState.edgeKind = ["all", "contract", "arbitration", "dependency"].includes(k) ? k : "all";
    renderDagView();
    return;
  }
  const closeBtn = target.closest("[data-arch-focus-close]");
  if (closeBtn) { archViewState.focus = null; renderDagView(); return; }
  const matrixBtn = target.closest("[data-phase-matrix-from]");
  if (matrixBtn) {
    const fm = matrixBtn.getAttribute("data-phase-matrix-from");
    const tm = matrixBtn.getAttribute("data-phase-matrix-to");
    const agg = aggregateArchLinks(normalizeArchitecture(topologyMeta, sessionData) || { modules: [], cross_links: [] }).find((a) => a.from_module === fm && a.to_module === tm);
    const cur = archViewState.focus;
    if (agg) archViewState.focus = cur && cur.type === "link" && cur.id === agg.id ? null : { type: "link", id: agg.id };
    else archViewState.focus = cur && cur.type === "module" && cur.id === fm ? null : { type: "module", id: fm };
    renderDagView();
    return;
  }
  const taskEl = target.closest("[data-phase-task]");
  if (taskEl) { phaseFocusTask(taskEl.getAttribute("data-phase-task")); return; }
  const uEl = target.closest("[data-phase-unassigned]");
  if (uEl) { phaseFocusTask(uEl.getAttribute("data-phase-unassigned")); return; }
  const detailTask = target.closest("[data-arch-task]");
  if (detailTask) { phaseFocusTask(detailTask.getAttribute("data-arch-task")); return; }
  const xCard = target.closest("[data-phase-xinteg], [data-arch-focus-xinteg]");
  if (xCard) {
    const id = xCard.getAttribute("data-phase-xinteg") || xCard.getAttribute("data-arch-focus-xinteg");
    const cur = archViewState.focus;
    archViewState.focus = cur && cur.type === "xinteg" && cur.id === id ? null : { type: "xinteg", id };
    renderDagView();
    return;
  }
  const modEl = target.closest("[data-phase-module], [data-arch-focus-module]");
  if (modEl) {
    const mid = modEl.getAttribute("data-phase-module") || modEl.getAttribute("data-arch-focus-module");
    const cur = archViewState.focus;
    archViewState.focus = cur && cur.type === "module" && cur.id === mid ? null : { type: "module", id: mid };
    renderDagView();
    return;
  }
}

function phaseHandleKeydown(ev) {
  if (ev.key !== "Enter" && ev.key !== " ") return;
  const target = ev.target;
  if (!target || typeof target.closest !== "function") return;
  const el = target.closest('[role="button"]');
  if (!el) return;
  const tag = (el.tagName || "").toLowerCase();
  if (tag === "button") return;
  ev.preventDefault();
  el.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true }));
}

function bindPhaseEvents(root) {
  if (!root || typeof root.addEventListener !== "function") return;
  root.addEventListener("click", phaseHandleClick);
  root.addEventListener("keydown", phaseHandleKeydown);
}

// ---------- DOM 渲染与交互 ----------

function archFindRoot() {
  const wrap = document.getElementById("dag-canvas-wrap");
  if (!wrap) return null;
  return wrap.querySelector(".arch-root");
}

function setDagViewButtons(mode) {
  document.querySelectorAll(".dag-view-btn").forEach((b) => {
    b.classList.toggle("active", b.getAttribute("data-dag-view") === (mode === "topology" ? "architecture" : mode));
  });
}

function archApplyZoom() {
  if (typeof document === "undefined") return;
  const world = document.getElementById("arch-world");
  if (!world) return;
  const w = Number(world.getAttribute("data-world-w")) || 0;
  const h = Number(world.getAttribute("data-world-h")) || 0;
  const zoom = archClamp(Number(archViewState.zoom) || 1, ARCH_LAYOUT.zoomMin, ARCH_LAYOUT.zoomMax);
  world.style.transform = `scale(${zoom})`;
  const sizer = document.getElementById("arch-canvas-sizer");
  if (sizer) { sizer.style.width = Math.round(w * zoom) + "px"; sizer.style.height = Math.round(h * zoom) + "px"; }
  const label = document.getElementById("arch-zoom-label");
  if (label) label.textContent = Math.round(zoom * 100) + "%";
  const fitBtn = document.querySelector('#dag-canvas-wrap [data-arch-zoom="reset"]');
  if (fitBtn) fitBtn.classList.toggle("is-active", Boolean(archViewState.autoFit));
}

function archFitZoom() {
  if (typeof document === "undefined") return 1;
  const scroller = document.getElementById("arch-canvas-scroll");
  const world = document.getElementById("arch-world");
  if (!scroller || !world) return 1;
  const w = Number(world.getAttribute("data-world-w")) || 0;
  const avail = scroller.clientWidth - 2;
  if (!w || avail <= 0) return 1;
  return archClamp(avail / w, ARCH_LAYOUT.zoomMin, 1);
}

function wfApplyZoom(wrap) {
  if (typeof document === "undefined" || !wrap) return;
  const world = wrap.querySelector("[data-wf-world]");
  const sizer = wrap.querySelector("[data-wf-sizer]");
  if (!world) return;
  const w = Number(world.getAttribute("data-world-w")) || 0;
  const h = Number(world.getAttribute("data-world-h")) || 0;
  const z = archClamp(Number(workflowUiState.zoom) || 1, WorkflowDag.LAYOUT.zoomMin, WorkflowDag.LAYOUT.zoomMax);
  world.style.transform = `scale(${z})`;
  if (sizer) {
    sizer.style.width = `${Math.round(w * z)}px`;
    sizer.style.height = `${Math.round(h * z)}px`;
  }
  const lbl = wrap.querySelector("[data-wf-zoom-label]");
  if (lbl) lbl.textContent = `${Math.round(z * 100)}%`;
}

function wfComputeFitZoom(wrap) {
  if (typeof document === "undefined" || !wrap) return 1;
  const vp = wrap.querySelector("[data-wf-viewport]");
  const world = wrap.querySelector("[data-wf-world]");
  if (!vp || !world) return 1;
  const w = Number(world.getAttribute("data-world-w")) || 0;
  const avail = vp.clientWidth - 20;
  if (!w || avail <= 120) return 1;
  return archClamp(Math.min(1, avail / w), WorkflowDag.LAYOUT.zoomMin, 1);
}

function wfScrollToNode(wrap, nodeId) {
  if (!wrap || !nodeId) return;
  const vp = wrap.querySelector("[data-wf-viewport]");
  const el = wrap.querySelector(`[data-wf-node="${CSS.escape ? CSS.escape(nodeId) : nodeId}"]`);
  if (!vp || !el) return;
  const z = Number(workflowUiState.zoom) || 1;
  const left = (parseFloat(el.style.left) || 0) * z;
  const top = (parseFloat(el.style.top) || 0) * z;
  const w = (parseFloat(el.style.width) || 260) * z;
  const h = (parseFloat(el.style.height) || 140) * z;
  vp.scrollTo({
    left: Math.max(0, left - (vp.clientWidth - w) / 2),
    top: Math.max(0, top - (vp.clientHeight - h) / 2),
    behavior: "smooth",
  });
}

const WORKFLOW_SUMMARY_NODE_TYPES = new Set(["module_merge", "xintegr", "runtime_merge", "deliverable"]);

function _workflowNodeTypeZh(nodeType) {
  if (nodeType === "module_merge") return "模块合并/联调节点";
  if (nodeType === "xintegr") return "跨模块联调检查点";
  if (nodeType === "runtime_merge") return "全局运行时总合流";
  if (nodeType === "deliverable") return "最终可玩交付产物";
  if (nodeType === "module") return "模块";
  if (nodeType === "bootstrap") return "基础工程";
  return nodeType || "节点";
}

function buildWorkflowNodeSummaryHtml(node) {
  if (!node || typeof node !== "object") {
    return `<div class="empty-tip">点击上方流程图中的合并/联调/交付节点查看结构化摘要。</div>`;
  }
  const nodeType = String(node.node_type || node.kind || "");
  const title = node.title || node.id || "节点";
  const stateLabel = node.state_label || node.status_bucket_label || node.state || "未知状态";
  const bucketLabel = node.status_bucket_label || "";
  const modules = [];
  const seen = new Set();
  const pushMod = (id, titleText) => {
    const cleanId = String(id || titleText || "").trim();
    if (!cleanId || seen.has(cleanId)) return;
    seen.add(cleanId);
    modules.push({ id: cleanId, title: String(titleText || cleanId) });
  };
  for (const c of Array.isArray(node.constituents) ? node.constituents : []) {
    if (typeof c === "string") pushMod(c, c);
    else if (c && typeof c === "object") pushMod(c.id || c.module_id, c.title || c.id || c.module_id);
  }
  for (const sm of Array.isArray(node.source_modules) ? node.source_modules : []) {
    if (typeof sm === "string") pushMod(sm, sm);
    else if (sm && typeof sm === "object") pushMod(sm.id || sm.module_id, sm.title || sm.id || sm.module_id);
  }
  for (const mid of Array.isArray(node.source_module_ids) ? node.source_module_ids : []) pushMod(mid, mid);
  for (const cf of Array.isArray(node.combines_from) ? node.combines_from : []) {
    if (typeof cf === "string") pushMod(cf, cf);
    else if (cf && typeof cf === "object") pushMod(cf.id || cf.module_id, cf.title || cf.id || cf.module_id);
  }
  for (const mid of Array.isArray(node.module_ids) ? node.module_ids : []) pushMod(mid, mid);
  const moduleChips = modules.length
    ? `<div style="margin-top:8px;font-size:12px;color:var(--text-sub);">
        <strong>来源/合并模块（${modules.length}）：</strong>
        <div style="display:flex;gap:6px;flex-wrap:wrap;margin-top:4px;">
          ${modules.map((m) => `<span class="gov-chip" style="font-size:11.5px;">${esc(m.title && m.title !== m.id ? `${m.id} · ${m.title}` : m.id)}</span>`).join("")}
        </div>
      </div>`
    : "";
  const detailRows = [];
  if (nodeType === "module_merge") {
    if (node.done_modules != null || node.total_modules != null) {
      detailRows.push(`来源模块完成：${node.done_modules ?? 0}/${node.total_modules ?? modules.length}`);
    }
  }
  if (nodeType === "runtime_merge") {
    if (node.merged_groups != null || node.total_groups != null) {
      detailRows.push(`已合流生产组：${node.merged_groups ?? 0}/${node.total_groups ?? 0}`);
    }
    if (node.head_commit_short) detailRows.push(`总工程提交：${node.head_commit_short}`);
  }
  if (nodeType === "xintegr") {
    const checks = Array.isArray(node.checks) ? node.checks.map((x) => String(x || "")).filter(Boolean) : [];
    if (checks.length) detailRows.push(`联调检查：${checks.join("、")}`);
    const symbols = Array.isArray(node.symbols) ? node.symbols.map((x) => String(x || "")).filter(Boolean) : [];
    if (symbols.length) detailRows.push(`涉及符号：${symbols.join("、")}`);
  }
  if (nodeType === "deliverable") {
    if (node.project_name) detailRows.push(`项目：${node.project_name}`);
    if (node.engine_label) detailRows.push(`引擎：${node.engine_label}`);
    if (node.artifact_summary) detailRows.push(`交付摘要：${node.artifact_summary}`);
    if (node.release_tag) detailRows.push(`发布标签：${node.release_tag}`);
    if (node.verification_mode) detailRows.push(`验收模式：${node.verification_mode}`);
    if (node.merged_groups != null || node.total_groups != null) {
      detailRows.push(`合流进度：${node.merged_groups ?? 0}/${node.total_groups ?? 0}`);
    }
  }
  const gid = nodeType === "deliverable"
    ? ""
    : String(node.group_id || node.id || node.task_id || "");
  const actionLabel = nodeType === "deliverable" ? "前往 03 终验/试玩 →" : "前往 03 处理此组 →";
  const actionBtn = `<button type="button" class="quiet-btn btn-xs" data-l3-goto-group="${esc(gid)}" onclick="gotoL3Group('${esc(gid)}')">${actionLabel}</button>`;
  const archHref = currentProjectId
    ? `architecture.html?project=${encodeURIComponent(currentProjectId)}`
    : "architecture.html";
  const hint = (nodeType === "module_merge" || nodeType === "xintegr")
    ? `<div style="font-size:11.5px;color:var(--text-muted);margin-top:6px;">该节点为合并/联调聚合节点（无单一任务映射），可前往 03 查看该组执行进度，或打开全屏画布查看完整依赖。</div>`
    : "";
  return `<div class="detail-section" data-wf-node-summary="${esc(node.id || "")}" data-wf-node-type="${esc(nodeType)}" style="grid-column:1 / -1;">
    <h4 style="margin-bottom:6px;">${esc(title)}</h4>
    <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;font-size:12px;color:var(--text-sub);">
      <span class="gov-chip">${esc(_workflowNodeTypeZh(nodeType))}</span>
      <span class="state-pill st-${esc(node.state || node.status_bucket || "")}">${esc(stateLabel)}${bucketLabel && bucketLabel !== stateLabel ? ` · ${esc(bucketLabel)}` : ""}</span>
    </div>
    ${moduleChips}
    ${detailRows.length ? `<div style="margin-top:8px;font-size:12px;color:var(--text-sub);line-height:1.55;">${detailRows.map((r) => `<div>${esc(r)}</div>`).join("")}</div>` : ""}
    ${hint}
    <div style="margin-top:10px;display:flex;gap:8px;flex-wrap:wrap;">
      ${actionBtn}
      <a class="quiet-btn btn-xs" href="${esc(archHref)}" target="_blank" rel="noopener">全屏画布 ↗</a>
    </div>
  </div>`;
}

function renderWorkflowNodeSummary(node) {
  const box = document.getElementById("task-detail-box");
  if (!box) return "";
  const html = buildWorkflowNodeSummaryHtml(node);
  box.innerHTML = html;
  return html;
}

function renderUnifiedWorkflowDag() {
  if (typeof document === "undefined" || typeof WorkflowDag === "undefined" || !sessionData || !topologyMeta) return false;
  const wrap = document.getElementById("dag-canvas-wrap");
  if (!wrap) return false;
  const model = WorkflowDag.buildWorkflowModel(topologyMeta, sessionData, l3LiveSnapshot);
  if (!model) return false;

  const standaloneBtn = document.getElementById("btn-open-arch-standalone");
  if (standaloneBtn && currentProjectId) {
    standaloneBtn.href = `architecture.html?project=${encodeURIComponent(currentProjectId)}`;
  }

  const prevVp = wrap.querySelector("[data-wf-viewport]");
  const keepScroll = prevVp ? { left: prevVp.scrollLeft, top: prevVp.scrollTop } : null;
  if (workflowUiState.autoFit && prevVp) {
    workflowUiState.zoom = wfComputeFitZoom(wrap);
  }
  const html = WorkflowDag.renderWorkflowDagHtml(model, workflowUiState);
  if (!html) return false;

  wrap.classList.remove("phase-wrap", "arch-plan-wrap", "arch-wrap");
  wrap.classList.add("wf-wrap");
  wrap.innerHTML = html;

  if (workflowUiState.autoFit) {
    const fitNow = wfComputeFitZoom(wrap);
    if (Math.abs(fitNow - workflowUiState.zoom) > 0.001) workflowUiState.zoom = fitNow;
  }
  wfApplyZoom(wrap);
  if (keepScroll) {
    const vp = wrap.querySelector("[data-wf-viewport]");
    if (vp) {
      vp.scrollLeft = keepScroll.left;
      vp.scrollTop = keepScroll.top;
    }
  }

  // Bind unified workflow interactions
  const rootEl = wrap.querySelector("[data-wf-root]");
  if (rootEl) {
    rootEl.addEventListener("click", (ev) => {
      const target = ev.target;
      if (!target || typeof target.closest !== "function") return;
      const toggleStations = target.closest("[data-wf-toggle-stations]");
      if (toggleStations) {
        workflowUiState.stationsCollapsed = !workflowUiState.stationsCollapsed;
        renderUnifiedWorkflowDag();
        return;
      }
      const filterBtn = target.closest("[data-wf-filter]");
      if (filterBtn) {
        workflowUiState.statusFilter = filterBtn.getAttribute("data-wf-filter") || "all";
        renderUnifiedWorkflowDag();
        return;
      }
      if (target.closest("[data-wf-toggle-fine]")) {
        workflowUiState.showFineXintegr = !workflowUiState.showFineXintegr;
        renderUnifiedWorkflowDag();
        return;
      }
      if (target.closest("[data-wf-toggle-soft]")) {
        workflowUiState.showCombineEdges = workflowUiState.showCombineEdges === false;
        renderUnifiedWorkflowDag();
        return;
      }
      if (target.closest("[data-wf-clear-focus]")) {
        workflowUiState.focus = null;
        renderUnifiedWorkflowDag();
        return;
      }
      const zoomBtn = target.closest("[data-wf-zoom]");
      if (zoomBtn) {
        const act = zoomBtn.getAttribute("data-wf-zoom");
        if (act === "in") {
          workflowUiState.autoFit = false;
          workflowUiState.zoom = archClamp(workflowUiState.zoom * 1.15, WorkflowDag.LAYOUT.zoomMin, WorkflowDag.LAYOUT.zoomMax);
          wfApplyZoom(wrap);
        } else if (act === "out") {
          workflowUiState.autoFit = false;
          workflowUiState.zoom = archClamp(workflowUiState.zoom / 1.15, WorkflowDag.LAYOUT.zoomMin, WorkflowDag.LAYOUT.zoomMax);
          wfApplyZoom(wrap);
        } else if (act === "fit") {
          workflowUiState.autoFit = true;
          workflowUiState.zoom = wfComputeFitZoom(wrap);
          wfApplyZoom(wrap);
        }
        return;
      }
      if (target.closest("[data-wf-toggle-all-tasks]")) {
        const modIds = (model.nodes || []).filter((n) => n.node_type === "module").map((n) => n.id);
        const anyExpanded = modIds.some((id) => !workflowUiState.collapsed[id]);
        modIds.forEach((id) => { workflowUiState.collapsed[id] = anyExpanded; });
        renderUnifiedWorkflowDag();
        return;
      }
      const colBtn = target.closest("[data-wf-collapse]");
      if (colBtn) {
        ev.stopPropagation();
        const mid = colBtn.getAttribute("data-wf-collapse");
        workflowUiState.collapsed[mid] = !workflowUiState.collapsed[mid];
        renderUnifiedWorkflowDag();
        return;
      }
      const expBtn = target.closest("[data-wf-expand-tasks]");
      if (expBtn) {
        ev.stopPropagation();
        const mid = expBtn.getAttribute("data-wf-expand-tasks");
        workflowUiState.expandedLists[mid] = !workflowUiState.expandedLists[mid];
        renderUnifiedWorkflowDag();
        return;
      }
      const jumpNodeBtn = target.closest("[data-wf-jump-node]");
      if (jumpNodeBtn) {
        ev.stopPropagation();
        const nid = jumpNodeBtn.getAttribute("data-wf-jump-node");
        if (nid) {
          workflowUiState.focus = { type: "node", id: nid };
          const nodeObj = model.nodeById && model.nodeById.get(nid);
          const targetTid = nodeObj && (nodeObj.task_id || (nodeObj.tasks && nodeObj.tasks[0] && nodeObj.tasks[0].task_id));
          const nt = nodeObj ? String(nodeObj.node_type || nodeObj.kind || "") : "";
          const hasTaskRows = Boolean(nodeObj && Array.isArray(nodeObj.tasks) && nodeObj.tasks.length > 0);
          if (nodeObj && ((WORKFLOW_SUMMARY_NODE_TYPES.has(nt) && !hasTaskRows) || !(targetTid && sessionData && sessionData.tasks && sessionData.tasks[targetTid]))) {
            selectedTaskId = null;
            selectedTaskDetail = null;
            renderWorkflowNodeSummary(nodeObj);
            renderUnifiedWorkflowDag();
          } else if (targetTid && sessionData && sessionData.tasks && sessionData.tasks[targetTid] && typeof selectTask === "function") {
            selectTask(targetTid);
          } else {
            renderUnifiedWorkflowDag();
          }
          requestAnimationFrame(() => wfScrollToNode(wrap, nid));
        }
        return;
      }
      const jumpTaskBtn = target.closest("[data-wf-jump-task]");
      if (jumpTaskBtn) {
        const tid = jumpTaskBtn.getAttribute("data-wf-jump-task");
        const nid = (model.taskToNodeId && model.taskToNodeId.get(tid)) || tid;
        workflowUiState.focus = { type: "task", id: tid };
        if (workflowUiState.collapsed[nid]) workflowUiState.collapsed[nid] = false;
        if (sessionData && sessionData.tasks && sessionData.tasks[tid] && typeof selectTask === "function") {
          selectTask(tid);
        } else {
          renderUnifiedWorkflowDag();
        }
        requestAnimationFrame(() => wfScrollToNode(wrap, nid));
        return;
      }
      const taskBtn = target.closest("[data-wf-task]");
      if (taskBtn) {
        ev.stopPropagation();
        const tid = taskBtn.getAttribute("data-wf-task");
        const same = workflowUiState.focus && workflowUiState.focus.type === "task" && workflowUiState.focus.id === tid;
        workflowUiState.focus = same ? null : { type: "task", id: tid };
        if (!same && sessionData && sessionData.tasks && sessionData.tasks[tid] && typeof selectTask === "function") {
          selectTask(tid);
        } else {
          renderUnifiedWorkflowDag();
        }
        return;
      }
      const nodeEl = target.closest("[data-wf-node]");
      if (nodeEl) {
        const nid = nodeEl.getAttribute("data-wf-node");
        const same = workflowUiState.focus && workflowUiState.focus.type === "node" && workflowUiState.focus.id === nid;
        workflowUiState.focus = same ? null : { type: "node", id: nid };
        const nodeObj = model.nodeById && model.nodeById.get(nid);
        if (!same && nodeObj) {
          const targetTid = nodeObj.task_id || (nodeObj.tasks && nodeObj.tasks[0] && nodeObj.tasks[0].task_id);
          const nt = String(nodeObj.node_type || nodeObj.kind || "");
          const hasTaskRows = Array.isArray(nodeObj.tasks) && nodeObj.tasks.length > 0;
          if (WORKFLOW_SUMMARY_NODE_TYPES.has(nt) && !hasTaskRows) {
            selectedTaskId = null;
            selectedTaskDetail = null;
            renderWorkflowNodeSummary(nodeObj);
            renderUnifiedWorkflowDag();
            return;
          }
          if (targetTid && sessionData && sessionData.tasks && sessionData.tasks[targetTid] && typeof selectTask === "function") {
            selectTask(targetTid);
            return;
          }
          selectedTaskId = null;
          selectedTaskDetail = null;
          renderWorkflowNodeSummary(nodeObj);
        }
        renderUnifiedWorkflowDag();
        return;
      }
    });

    // Drag to pan + Ctrl+Wheel zoom on canvas viewport
    const vp = rootEl.querySelector("[data-wf-viewport]");
    if (vp) {
      let pan = null;
      vp.addEventListener("pointerdown", (ev) => {
        if (ev.button !== 0 || ev.target.closest("[data-wf-node], button")) return;
        pan = { id: ev.pointerId, x: ev.clientX, y: ev.clientY, sl: vp.scrollLeft, st: vp.scrollTop };
        vp.classList.add("is-panning");
      });
      vp.addEventListener("pointermove", (ev) => {
        if (!pan || pan.id !== ev.pointerId) return;
        vp.scrollLeft = pan.sl - (ev.clientX - pan.x);
        vp.scrollTop = pan.st - (ev.clientY - pan.y);
      });
      const endPan = () => {
        if (!pan) return;
        pan = null;
        vp.classList.remove("is-panning");
      };
      vp.addEventListener("pointerup", endPan);
      vp.addEventListener("pointercancel", endPan);
      vp.addEventListener("wheel", (ev) => {
        if (!ev.ctrlKey && !ev.metaKey) return;
        ev.preventDefault();
        workflowUiState.autoFit = false;
        const factor = ev.deltaY < 0 ? 1.12 : 1 / 1.12;
        workflowUiState.zoom = archClamp(workflowUiState.zoom * factor, WorkflowDag.LAYOUT.zoomMin, WorkflowDag.LAYOUT.zoomMax);
        wfApplyZoom(wrap);
      }, { passive: false });
    }
  }
  return true;
}

function renderArchitecture() {
  if (typeof document === "undefined" || !sessionData) return false;
  const standaloneBtn = document.getElementById("btn-open-arch-standalone");
  if (standaloneBtn) {
    standaloneBtn.href = currentProjectId
      ? `architecture.html?project=${encodeURIComponent(currentProjectId)}`
      : "architecture.html";
  }
  const wrap = document.getElementById("dag-canvas-wrap");
  if (!wrap) return false;
  wrap.classList.remove("phase-wrap");
  const { arch, ui } = archPlanCurrentUi();
  if (!arch) {
    wrap.classList.remove("arch-wrap");
    wrap.classList.remove("arch-plan-wrap");
    if (ui.kind === "legacy" || ui.kind === "disabled") return false;
    // 旧项目规划中 / 失败 / 待触发：在 DAG 区域显示占位状态（不再静默回退旧界面）。
    wrap.classList.add("arch-plan-wrap");
    wrap.innerHTML = buildArchPlanStateHtml(ui);
    bindArchPlanActions(wrap);
    return true;
  }
  wrap.classList.remove("arch-plan-wrap");
  const prevScroll = document.getElementById("arch-canvas-scroll");
  const keepScroll = prevScroll ? { left: prevScroll.scrollLeft, top: prevScroll.scrollTop } : null;
  if (archViewState.autoFit) {
    const fit = archFitZoom();
    archViewState.zoom = fit;
  }
  const html = buildArchitectureHtml(arch, { focus: archViewState.focus, collapsed: archViewState.collapsed, edgeKind: archViewState.edgeKind, zoom: archViewState.zoom, readonly: ui.readonly });
  if (!html) { wrap.classList.remove("arch-wrap"); return false; }
  wrap.classList.add("arch-wrap");
  wrap.innerHTML = html;
  bindArchitectureEvents();
  // v6.1 fix: on the FIRST render there is no #arch-world in the DOM yet when the auto-fit
  // above runs, so archFitZoom() returned 1 and the canvas opened at 100% (clipped in the
  // embedded studio column) until some later refresh re-rendered it. Recompute the fit now
  // that the new world is mounted, and apply it in place.
  if (archViewState.autoFit) {
    const fitNow = archFitZoom();
    if (Math.abs(fitNow - archViewState.zoom) > 0.001) archViewState.zoom = fitNow;
  }
  archApplyZoom();
  if (keepScroll) {
    const scroller = document.getElementById("arch-canvas-scroll");
    if (scroller) { scroller.scrollLeft = keepScroll.left; scroller.scrollTop = keepScroll.top; }
  }
  return true;
}

function archSetFocus(focus) {
  archViewState.focus = focus || null;
  renderArchitecture();
}

function archActivateTask(tid) {
  if (!tid) return;
  const arch = normalizeArchitecture(topologyMeta, sessionData);
  if (!arch) return;
  if (archFindXintegr(arch, tid)) { archViewState.focus = { type: "xinteg", id: tid }; renderArchitecture(); return; }
  archViewState.focus = { type: "task", id: tid };
  if (sessionData && sessionData.tasks && sessionData.tasks[tid] && typeof selectTask === "function") {
    selectTask(tid);
  } else {
    renderArchitecture();
  }
}

function archClearHover(root) {
  const marks = ["is-hover", "is-link-hover", "is-task-hover"];
  root.querySelectorAll(".is-hover, .is-link-hover, .is-task-hover").forEach((el) => marks.forEach((c) => el.classList.remove(c)));
}

function archApplyHover(ev) {
  const root = ev.currentTarget;
  const target = ev.target;
  if (!root || !target || typeof target.closest !== "function") return;
  archClearHover(root);
  const taskEl = target.closest("[data-arch-task]");
  const edgeEl = target.closest("[data-arch-edge]");
  const xEdge = target.closest("[data-arch-xedge-from]");
  const xCard = target.closest("[data-arch-xinteg-card]");
  const modCard = target.closest("[data-arch-module]");
  if (taskEl) {
    const tid = taskEl.getAttribute("data-arch-task");
    root.querySelectorAll("[data-arch-edge]").forEach((g) => {
      const tids = (g.getAttribute("data-arch-tasks") || "").split(/\s+/);
      if (tids.includes(tid)) g.classList.add("is-hover");
    });
    root.querySelectorAll("[data-arch-xinteg-card]").forEach((c) => {
      const tr = (c.getAttribute("data-arch-triggers") || "").split(/\s+/);
      if (tr.includes(tid)) c.classList.add("is-hover");
    });
  } else if (edgeEl) {
    const from = edgeEl.getAttribute("data-from-module");
    const to = edgeEl.getAttribute("data-to-module");
    root.querySelectorAll("[data-arch-module]").forEach((c) => {
      const mid = c.getAttribute("data-arch-module");
      if (mid === from || mid === to) c.classList.add("is-link-hover");
    });
    const tids = (edgeEl.getAttribute("data-arch-tasks") || "").split(/\s+/);
    root.querySelectorAll("[data-arch-task]").forEach((r) => {
      if (tids.includes(r.getAttribute("data-arch-task"))) r.classList.add("is-task-hover");
    });
  } else if (xEdge) {
    const from = xEdge.getAttribute("data-arch-xedge-from");
    const to = xEdge.getAttribute("data-arch-xedge-to");
    root.querySelectorAll("[data-arch-module]").forEach((c) => {
      if (c.getAttribute("data-arch-module") === from) c.classList.add("is-link-hover");
    });
    root.querySelectorAll("[data-arch-xinteg-card]").forEach((c) => {
      if (c.getAttribute("data-arch-xinteg-card") === to) c.classList.add("is-link-hover");
    });
  } else if (xCard) {
    const nid = xCard.getAttribute("data-arch-xinteg-card");
    root.querySelectorAll("[data-arch-task]").forEach((r) => {
      const xids = (r.getAttribute("data-arch-xintegr") || "").split(/\s+/);
      if (xids.includes(nid)) r.classList.add("is-task-hover");
    });
    root.querySelectorAll("[data-arch-xedge-from]").forEach((g) => {
      if (g.getAttribute("data-arch-xedge-to") === nid) g.classList.add("is-hover");
    });
  } else if (modCard) {
    const mid = modCard.getAttribute("data-arch-module");
    root.querySelectorAll("[data-arch-edge]").forEach((g) => {
      if (g.getAttribute("data-from-module") === mid || g.getAttribute("data-to-module") === mid) g.classList.add("is-hover");
    });
    root.querySelectorAll("[data-arch-xedge-from]").forEach((g) => {
      if (g.getAttribute("data-arch-xedge-from") === mid) g.classList.add("is-hover");
    });
  }
}

function archHandleClick(ev) {
  const root = ev.currentTarget;
  const target = ev.target;
  if (!root || !target || typeof target.closest !== "function") return;
  const zoomBtn = target.closest("[data-arch-zoom]");
  if (zoomBtn) {
    const action = zoomBtn.getAttribute("data-arch-zoom");
    if (action === "reset") {
      archViewState.autoFit = true;
      archViewState.zoom = archFitZoom();
    } else {
      archViewState.autoFit = false;
      archViewState.zoom = archClamp((Number(archViewState.zoom) || 1) + (action === "in" ? ARCH_LAYOUT.zoomStep : -ARCH_LAYOUT.zoomStep), ARCH_LAYOUT.zoomMin, ARCH_LAYOUT.zoomMax);
    }
    renderArchitecture();
    return;
  }
  const kindBtn = target.closest("[data-arch-edge-kind]");
  if (kindBtn) {
    const k = kindBtn.getAttribute("data-arch-edge-kind");
    archViewState.edgeKind = ["all", "contract", "arbitration", "dependency"].includes(k) ? k : "all";
    renderArchitecture();
    return;
  }
  const closeBtn = target.closest("[data-arch-focus-close]");
  if (closeBtn) { archSetFocus(null); return; }
  const toggleBtn = target.closest("[data-arch-toggle]");
  if (toggleBtn) {
    const mid = toggleBtn.getAttribute("data-arch-toggle");
    archViewState.collapsed[mid] = !archViewState.collapsed[mid];
    renderArchitecture();
    return;
  }
  const taskEl = target.closest("[data-arch-task]");
  if (taskEl) { archActivateTask(taskEl.getAttribute("data-arch-task")); return; }
  const modChip = target.closest("[data-arch-focus-module]");
  if (modChip) {
    const mid = modChip.getAttribute("data-arch-focus-module");
    archViewState.focus = archViewState.focus && archViewState.focus.type === "module" && archViewState.focus.id === mid ? null : { type: "module", id: mid };
    renderArchitecture();
    return;
  }
  const xLink = target.closest("[data-arch-focus-xinteg]");
  if (xLink) { archActivateTask(xLink.getAttribute("data-arch-focus-xinteg")); return; }
  const edgeEl = target.closest("[data-arch-edge]");
  if (edgeEl) {
    const id = edgeEl.getAttribute("data-arch-edge");
    archViewState.focus = archViewState.focus && archViewState.focus.type === "link" && archViewState.focus.id === id ? null : { type: "link", id };
    renderArchitecture();
    return;
  }
  const xCard = target.closest("[data-arch-xinteg-card]");
  if (xCard) { archActivateTask(xCard.getAttribute("data-arch-xinteg-card")); return; }
  const uCard = target.closest("[data-arch-unassigned]");
  if (uCard) { archActivateTask(uCard.getAttribute("data-arch-unassigned")); return; }
  const modCard = target.closest("[data-arch-module]");
  if (modCard) {
    const mid = modCard.getAttribute("data-arch-module");
    archViewState.focus = archViewState.focus && archViewState.focus.type === "module" && archViewState.focus.id === mid ? null : { type: "module", id: mid };
    renderArchitecture();
    return;
  }
}

function archHandleKeydown(ev) {
  if (ev.key !== "Enter" && ev.key !== " ") return;
  const target = ev.target;
  if (!target || typeof target.closest !== "function") return;
  const el = target.closest('[role="button"], [data-arch-edge]');
  if (!el) return;
  const tag = (el.tagName || "").toLowerCase();
  if (tag === "button") return; // 原生按钮自行触发 click
  ev.preventDefault();
  el.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true }));
}

function archHandleWheel(ev) {
  if (!ev.ctrlKey && !ev.metaKey) return;
  const scroller = document.getElementById("arch-canvas-scroll");
  if (!scroller) return;
  if (typeof scroller.contains === "function" && ev.target && !scroller.contains(ev.target)) return;
  ev.preventDefault();
  const rect = scroller.getBoundingClientRect();
  const oldZoom = Number(archViewState.zoom) || 1;
  const wx = (scroller.scrollLeft + (ev.clientX - rect.left)) / oldZoom;
  const wy = (scroller.scrollTop + (ev.clientY - rect.top)) / oldZoom;
  archViewState.autoFit = false;
  archViewState.zoom = archClamp(oldZoom + (ev.deltaY < 0 ? ARCH_LAYOUT.zoomStep : -ARCH_LAYOUT.zoomStep), ARCH_LAYOUT.zoomMin, ARCH_LAYOUT.zoomMax);
  renderArchitecture();
  const sc2 = document.getElementById("arch-canvas-scroll");
  if (sc2) {
    sc2.scrollLeft = wx * archViewState.zoom - (ev.clientX - rect.left);
    sc2.scrollTop = wy * archViewState.zoom - (ev.clientY - rect.top);
  }
}

function bindArchitectureEvents() {
  const root = archFindRoot();
  if (!root) return;
  root.addEventListener("click", archHandleClick);
  root.addEventListener("keydown", archHandleKeydown);
  root.addEventListener("mouseover", archApplyHover);
  root.addEventListener("mouseleave", () => archClearHover(root));
  root.addEventListener("wheel", archHandleWheel, { passive: false });
  root.addEventListener("mousedown", (ev) => {
    if (ev.button !== 0) return;
    const target = ev.target;
    if (!target || typeof target.closest !== "function") return;
    const scroller = document.getElementById("arch-canvas-scroll");
    if (!scroller || !scroller.contains(target)) return;
    if (target.closest("[data-arch-task], [data-arch-edge], [data-arch-module], [data-arch-xinteg-card], [data-arch-unassigned], [data-arch-toggle], button")) return;
    ev.preventDefault();
    const start = { x: ev.clientX, y: ev.clientY, left: scroller.scrollLeft, top: scroller.scrollTop };
    scroller.classList.add("is-panning");
    const onMove = (e2) => {
      scroller.scrollLeft = start.left - (e2.clientX - start.x);
      scroller.scrollTop = start.top - (e2.clientY - start.y);
    };
    const onUp = () => {
      scroller.classList.remove("is-panning");
      document.removeEventListener("mousemove", onMove);
      document.removeEventListener("mouseup", onUp);
    };
    document.addEventListener("mousemove", onMove);
    document.addEventListener("mouseup", onUp);
  });
}

if (typeof module !== "undefined" && module.exports) {
  module.exports = {
    // Batch 4：Toast / L3 人工关注聚合 / 02 页节点摘要与 03 定位
    showToast,
    dismissAllToasts,
    getToastSnapshot,
    countL3HumanAttention,
    isL3RetryExhaustedItem,
    buildL3AttentionCardsHtml,
    gotoL3Group,
    buildL3TaskLiveSummaryHtml,
    buildWorkflowNodeSummaryHtml,
    renderWorkflowNodeSummary,
    renderL2ActionBar,
    renderUnifiedWorkflowDag,
    setL2ActionBarTestState: ({ session, runtimeStatus, l3Live, executionOverview: execOv, projectId } = {}) => {
      if (projectId !== undefined) currentProjectId = projectId;
      if (session !== undefined) {
        sessionData = session;
        if (projectId === undefined && session?.project_id) currentProjectId = session.project_id;
      }
      if (execOv !== undefined) executionOverview = execOv;
      if (runtimeStatus !== undefined) runtimeStatusData = runtimeStatus;
      if (l3Live !== undefined) {
        l3LiveSnapshot = l3Live;
        _resetL3LiveTrackers();
        if (l3Live && typeof l3Live === "object") {
          l3LiveAppliedPid = String(l3Live.project_id || currentProjectId || "");
          l3LiveAppliedClock = Number(l3Live.state_clock || 0);
          l3LiveAppliedEventSeq = Number(l3Live.last_event_seq ?? -1);
        }
      }
    },
    getL2LiveTestState: () => ({
      currentProjectId,
      l3LiveSnapshot,
      l3LiveAppliedClock,
      l3LiveAppliedEventSeq,
      sessionReqSeq,
      sessionAppliedSeq,
    }),
    _applyL3LiveSnapshot,
    defaultBaseForProvider,
    defaultEnvForProvider,
    resolveProviderSwitch,
    l2ProviderBasePlaceholder,
    _adaptL3LiveStatus,
    deriveTopology,
    buildTopologyHtml,
    resolveTopologyFocusNode,
    taskModuleBadge,
    buildModeSummary,
    modeSummaryLabel,
    modeSummaryTip,
    summarizeQaReport,
    resolveQaSummary,
    qaSummaryHtml,
    projectStateLabel,
    STAGES,
    ROLES,
    ROLE_ORDER,
    // v6 架构视图
    normalizeArchitecture,
    normalizeArchTask,
    aggregateArchLinks,
    computeArchLayers,
    computeArchLayout,
    archModuleHeight,
    archLegacyNodes,
    resolveArchModuleId,
    archXintegrModuleIds,
    buildArchEdges,
    buildArchXEdges,
    buildArchitectureEdgesSvg,
    buildArchitectureHtml,
    buildArchDetailHtml,
    buildArchModuleDetailHtml,
    buildArchTaskDetailHtml,
    buildArchXintegDetailHtml,
    buildArchLinkDetailHtml,
    archChooseSides,
    archEdgeGeometry,
    archFocusModules,
    archFindTask,
    ARCH_LAYOUT,
    ARCH_TIER_ORDER,
    ARCH_LINK_KINDS,
    // v6 架构规划（旧项目按需补齐模块化 DAG）：纯函数 + 状态机（单测用）
    normalizePlanning,
    archIsVisualOnly,
    resolveArchPlanUi,
    buildArchPlanStateHtml,
    buildArchPlanNoticeHtml,
    buildArchReadonlyBannerHtml,
    archPlanCurrentUi,
    archPlanRetry,
    archPlanTestSetContext,
    archPlanDeps,
    archPlanState,
    ARCH_PLAN_POLL_MS,
    ARCH_PLAN_POLL_MAX_TICKS,
    ARCH_PLAN_TEXT,
    archPlanActivateProject,
    archPlanAfterRefresh,
    archPlanTrigger,
    archPlanEnsurePoll,
    archPlanStopPoll,
    bindArchPlanActions,
    // v6.2 四阶段泳道（模块 × 四阶段）纯函数与构建器
    phaseModulesOrdered,
    phaseStageOf,
    phaseLinkIndex,
    phasePairCodes,
    buildPhaseMatrixHtml,
    buildPhaseLaneHtml,
    buildPhaseSideBandsHtml,
    buildPhaseSwimlaneHtml,
    // DOM 渲染入口（node 单测用假 DOM 驱动状态机；浏览器侧由 bootstrap/事件调用）
    renderDagView,
    renderTopology,
    refreshSession,
    refreshModeAndEvidence,
    // 前后端单一契约纯函数（Batch D & 错误透出对齐）
    getCcrUiPermissions,
    buildDescopingPayload,
    formatBuildSmokeResult,
    canRewriteScenarioInG2,
    humanizeErrorText,
    formatApiError,
    formatTotalBlockerText,
    lookupIntegrationCodeTitle,
    TOTAL_BLOCKER_LABELS_ZH,
    INTEGRATION_CODE_TITLES_ZH,
  };
} else if (typeof document !== "undefined") {
  bootstrap();
}
if (typeof globalThis !== "undefined") {
  globalThis.__l2UiContract__ = {
    getCcrUiPermissions,
    buildDescopingPayload,
    formatBuildSmokeResult,
    canRewriteScenarioInG2,
    humanizeErrorText,
    formatApiError,
    formatTotalBlockerText,
    lookupIntegrationCodeTitle,
    TOTAL_BLOCKER_LABELS_ZH,
    INTEGRATION_CODE_TITLES_ZH,
  };
}
