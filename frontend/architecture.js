/* ============================================================================
 * 独立架构关系画布（全中文、可自由拖动模块、光标锚定缩放、正交圆角规整走线）
 * ============================================================================ */
(function (root) {
  "use strict";

  const MODULE_STATE_ZH = {
    DONE: "已完成",
    ACTIVE: "进行中",
    PARTIAL: "部分完成",
    PENDING: "未开始",
    EMPTY: "无任务",
  };

  const TASK_STATE_ZH = {
    PENDING: "待执行",
    READY: "就绪待派",
    RUNNING: "制作中",
    WAITING_VERIFY: "待验收",
    WAITING_DECISION: "待人工确认",
    SUCCEEDED: "已完成",
    FAILED: "需重做",
    BLOCKED: "等待前置",
    SKIPPED: "已跳过",
    CANCELLED: "已取消",
    MISSING: "记录缺失",
  };

  const TASK_STATE_EXPLAIN = {
    PENDING: "尚未满足前置条件或等待编排层排期派发。",
    READY: "前置依赖已满足，处于可执行队列，等待派单授权。",
    RUNNING: "执行层正在生产或审校该任务产物。",
    WAITING_VERIFY: "产物已提交，等待编排层确定性校验与独立质检复核。",
    WAITING_DECISION: "需要人类导演确认审批（门禁、抽检或异常裁决）。",
    SUCCEEDED: "已通过全部验收标准并合入当前基线。",
    FAILED: "本轮验收未通过，需要查看原因并返工修复。",
    BLOCKED: "被上游前置任务或依赖模块阻塞，暂无法开工。",
    SKIPPED: "已通过人类豁免或裁剪跳过。",
    CANCELLED: "当前版本中已取消执行。",
    MISSING: "架构计划中引用了该任务，但运行态记录尚未找到。",
  };

  const KIND_ZH = {
    dependency: "硬依赖",
    contract: "接口契约",
    arbitration: "仲裁约束",
    other: "其他关联",
  };

  const LINK_STATUS_ZH = {
    satisfied: "已对齐",
    pending: "待联调",
    blocked: "已受阻",
    unknown: "状态待定",
  };

  const DISCIPLINE_ZH = {
    TECH: "基础工程",
    SYS: "程序",
    NAR: "叙事",
    ART: "美术",
    AUD: "音频",
    INTEG: "联调",
    XINTEG: "跨模块联调",
    QA_FINAL: "终验",
    QA: "质检",
    system: "程序",
    narrative: "叙事",
    art: "美术",
    audio: "音频",
    tech: "基础工程",
    integ: "联调",
  };

  const PRIORITY_ZH = {
    P0: "核心优先",
    P1: "重要优先",
    P2: "常规优先",
  };

  const TIER_ZH = {
    Q3: "完整交付",
    Q2: "轻度减重",
    Q1: "大幅减重",
    Q0: "延后裁剪",
  };

  const STAGE_ZH = {
    DEV_STAGE_1: "阶段一 · 基础工程",
    DEV_STAGE_2: "阶段二 · 并行生产",
    DEV_STAGE_3: "阶段三 · 模块联调",
    DEV_STAGE_4: "阶段四 · 终验发布",
  };

  const GROUP_STATUS_ZH = {
    PENDING: "待派发",
    READY: "可派发",
    DISPATCHED: "已派发执行中",
    BLOCKED: "等待前置",
    WAITING_AUTHORIZATION: "待编排授权",
    DELIVERED: "已交总合流",
    TECH_ACCEPTED: "合流验过",
    TECH_REJECTED: "合流退回",
    MILESTONE_ACTIVE: "已生效合入",
    FROZEN: "已冻结",
    ABANDONED: "已放弃",
    RELEASED: "已发布",
  };

  const SOURCE_ZH = {
    llm: "智能架构师规划",
    deterministic: "确定性规则规划",
    legacy_backfill: "旧项目只读回填",
    mock: "仿真规划",
    unknown: "架构视图",
  };

  const PROPOSAL_STATUS_ZH = {
    pending: "待人工审批",
    approved: "已批准",
    rejected: "已驳回",
  };

  const ACTIVE_GROUP_STATES = new Set(["DISPATCHED", "DELIVERED", "TECH_ACCEPTED", "MILESTONE_ACTIVE"]);

  const LAYOUT_CFG = {
    cardW: 344,
    cardBaseH: 136,
    taskRowH: 37,
    collapsedH: 46,
    gapX: 124,
    gapY: 56,
    waveGapY: 132,
    wavePadX: 28,
    waveHeadH: 52,
    wavePadBottom: 24,
    padX: 90,
    padY: 84,
    xW: 284,
    xH: 102,
    xGapX: 56,
    xGapY: 36,
    uW: 248,
    uH: 82,
    uGapX: 36,
    uGapY: 28,
    bandGapY: 116,
    zoomMin: 0.3,
    zoomMax: 2.2,
  };

  function arr(v) { return Array.isArray(v) ? v : []; }
  function str(v, fb) { return v === null || v === undefined || v === "" ? (fb === undefined ? "" : fb) : String(v); }
  function clamp(v, lo, hi) { return Math.max(lo, Math.min(hi, v)); }
  function round1(v) { return Math.round(v * 10) / 10; }
  function esc(s) {
    return String(s === null || s === undefined ? "" : s).replace(/[&<>"]/g, (c) => (
      { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]
    ));
  }

  function stateKey(v) {
    return str(v, "PENDING").toUpperCase().replace(/[^A-Z0-9_]/g, "") || "PENDING";
  }

  function taskStateZh(v, fallbackZh) {
    const k = stateKey(v);
    if (TASK_STATE_ZH[k]) return TASK_STATE_ZH[k];
    if (fallbackZh && !/^[A-Z0-9_]+$/.test(String(fallbackZh))) return String(fallbackZh);
    return k;
  }

  function moduleStateZh(v) {
    const k = stateKey(v);
    return MODULE_STATE_ZH[k] || k;
  }

  function kindKey(v) {
    const k = str(v, "dependency").toLowerCase();
    return ["dependency", "contract", "arbitration"].includes(k) ? k : "other";
  }

  function kindZh(v) {
    return KIND_ZH[kindKey(v)] || "其他关联";
  }

  function disciplineZh(task) {
    const k = str(task && task.kind, "").toUpperCase();
    if (DISCIPLINE_ZH[k]) return DISCIPLINE_ZH[k];
    const r = str(task && task.role, "").toLowerCase();
    if (DISCIPLINE_ZH[r]) return DISCIPLINE_ZH[r];
    return "任务";
  }

  function priorityZh(p) {
    const k = str(p, "").toUpperCase();
    return PRIORITY_ZH[k] || k;
  }

  function tierZh(t) {
    const k = str(t, "Q3").toUpperCase();
    return TIER_ZH[k] || "完整交付";
  }

  function groupStatusZh(s) {
    const k = str(s, "").toUpperCase();
    return GROUP_STATUS_ZH[k] || (s ? String(s) : "");
  }

  function formatRisk(item) {
    if (item && typeof item === "object") {
      const summary = str(item.summary || item.risk || item.title || item.description || item.text, "").trim();
      const mitigation = str(item.mitigation || item.action || item.workaround, "").trim();
      if (summary && mitigation) return `${summary}（缓解：${mitigation}）`;
      return summary || mitigation || "";
    }
    const s = str(item, "").trim();
    if (s.startsWith("{") && s.endsWith("}")) {
      const mSum = s.match(/['"](?:summary|risk|title|description)['"]\s*:\s*['"]([^'"]+)['"]/);
      const mMit = s.match(/['"](?:mitigation|action|workaround)['"]\s*:\s*['"]([^'"]+)['"]/);
      if (mSum && mMit) return `${mSum[1]}（缓解：${mMit[1]}）`;
      if (mSum) return mSum[1];
    }
    return s;
  }

  function textWidth(text, fontSize) {
    let w = 0;
    for (const ch of String(text || "")) w += ch.charCodeAt(0) > 255 ? 1 : 0.58;
    return w * (fontSize || 11);
  }

  // ==================== 数据归一化 ====================
  function normalizeArchPayload(topologyMeta, sessionObj) {
    const raw = topologyMeta && topologyMeta.architecture ? topologyMeta.architecture : null;
    if (!raw || typeof raw !== "object" || !Array.isArray(raw.modules) || !raw.modules.length) return null;

    const liveTasks = (sessionObj && sessionObj.tasks && typeof sessionObj.tasks === "object") ? sessionObj.tasks : {};
    const modules = raw.modules.map((rm, idx) => {
      const mid = str(rm.module_id, `M${String(idx + 1).padStart(2, "0")}`);
      const rawTasks = arr(rm.tasks);
      const byId = new Map(rawTasks.map((t) => [str(t.task_id), t]));
      const ids = arr(rm.task_ids).length ? arr(rm.task_ids).map(String) : rawTasks.map((t) => str(t.task_id));
      const seen = new Set();
      const tasks = [];
      for (const tid of ids) {
        if (!tid || seen.has(tid)) continue;
        seen.add(tid);
        const t = byId.get(tid) || { task_id: tid, title: tid, state: "MISSING" };
        const live = liveTasks[tid] || {};
        const st = stateKey(live.state || t.state);
        const skip = (t.skip && typeof t.skip === "object") ? t.skip : (live.skip || {});
        const done = t.done === true || st === "SUCCEEDED" || skip.waiver === true;
        tasks.push({
          task_id: tid,
          title: str(t.title || live.title, tid),
          kind: str(t.kind || live.kind, ""),
          role: str(t.role || live.role, ""),
          priority: str(t.priority || live.priority, ""),
          state: st,
          state_zh: taskStateZh(st, t.state_zh || t.state_label),
          done,
          quality_tier: str(t.quality_tier || live.quality_tier, "Q3").toUpperCase(),
          descoped: t.descoped === true || (str(t.quality_tier, "Q3").toUpperCase() !== "Q3"),
          group_id: t.group_id || live.group_id || null,
          group_status: str(t.group_status, ""),
          depends_on: arr(t.depends_on || live.depends_on).map(String),
          blocked_by: arr(t.blocked_by).map(String),
          estimate_hours: Number.isFinite(Number(t.estimate_hours)) ? Number(t.estimate_hours) : null,
          gdd_ref: str(t.gdd_ref || live.gdd_ref, ""),
          dev_stage: str(t.dev_stage || live.dev_stage, ""),
          seq: Number.isFinite(Number(t.seq)) && Number(t.seq) > 0 ? Math.floor(Number(t.seq)) : null,
          micro_steps: arr(t.micro_steps).map(String),
          substeps: arr(t.substeps).map(String),
          acceptance_focus: arr(t.acceptance_focus).map(String),
          rationale: str(t.rationale, ""),
          skip_waiver: skip.waiver === true,
          skip_reason: str(skip.reason, ""),
          module_id: mid,
          live,
        });
      }
      const done = tasks.filter((t) => t.done).length;
      const total = tasks.length;
      const running = tasks.filter((t) => ["RUNNING", "WAITING_VERIFY", "WAITING_DECISION"].includes(t.state)).length;
      const failed = tasks.filter((t) => t.state === "FAILED").length;
      const blocked = tasks.filter((t) => t.state === "BLOCKED").length;
      const st = ["DONE", "ACTIVE", "PARTIAL", "PENDING", "EMPTY"].includes(stateKey(rm.state))
        ? stateKey(rm.state)
        : (!total ? "EMPTY" : done >= total ? "DONE" : running > 0 ? "ACTIVE" : (done > 0 || failed > 0) ? "PARTIAL" : "PENDING");
      const progress_pct = Number.isFinite(Number(rm.progress_pct)) ? clamp(Math.round(Number(rm.progress_pct)), 0, 100) : (total ? Math.round((done / total) * 100) : 0);
      const groupStatusMap = (rm.group_status && typeof rm.group_status === "object" && !Array.isArray(rm.group_status)) ? rm.group_status : {};
      const groupIds = Array.from(new Set([
        ...arr(rm.group_ids).map(String),
        ...arr(rm.groups).map((g) => (typeof g === "string" ? g : str(g && g.group_id, ""))),
        ...tasks.map((t) => t.group_id).filter(Boolean),
      ].filter(Boolean)));
      return {
        module_id: mid,
        title: str(rm.title, mid),
        gdd_ref: str(rm.gdd_ref, ""),
        pillar: str(rm.pillar, ""),
        priority: str(rm.priority, ""),
        core: rm.core === true,
        summary: str(rm.summary, ""),
        state: st,
        total,
        done,
        running,
        failed,
        blocked,
        progress_pct,
        tasks,
        task_ids: tasks.map((t) => t.task_id),
        group_ids: groupIds,
        group_status_map: groupStatusMap,
        live_groups: groupIds.filter((g) => ACTIVE_GROUP_STATES.has(str(groupStatusMap[g], "").toUpperCase())),
        wave: Number.isFinite(Number(rm.wave)) ? Math.max(0, Math.floor(Number(rm.wave))) : null,
        wave_label: str(rm.wave_label, ""),
        order: Number.isFinite(Number(rm.order)) ? Math.floor(Number(rm.order)) : idx + 1,
        module_depends_on: arr(rm.module_depends_on).map(String),
        module_blocks: arr(rm.module_blocks).map(String),
        cyclic: rm.cyclic === true,
        xintegr_ids: arr(rm.xintegr_ids).map(String),
        pilot_role: str(rm.pilot_role, ""),
        pilot: rm.pilot === true,
      };
    });

    const taskToMod = new Map();
    modules.forEach((m) => m.tasks.forEach((t) => taskToMod.set(t.task_id, m.module_id)));
    const resolveMod = (ref) => {
      const s = str(ref, "");
      if (!s) return "";
      const hit = modules.find((m) => m.module_id === s || (m.gdd_ref && m.gdd_ref === s));
      return hit ? hit.module_id : "";
    };

    const cross_links = arr(raw.cross_links).map((l, i) => {
      const kind = kindKey(l.kind);
      const status = ["satisfied", "pending", "blocked", "unknown"].includes(str(l.status)) ? str(l.status) : "unknown";
      const from_task = str(l.from_task, "");
      const to_task = str(l.to_task, "");
      const from_module = resolveMod(l.from_module) || taskToMod.get(from_task) || "";
      const to_module = resolveMod(l.to_module) || taskToMod.get(to_task) || "";
      return {
        link_id: str(l.link_id, `XL-${i + 1}`),
        from_task,
        to_task,
        from_module,
        to_module,
        kind,
        kind_zh: kindZh(kind),
        symbols: arr(l.symbols).map(String),
        rationale: str(l.rationale, ""),
        hard: l.hard === true || (l.hard !== false && kind === "dependency"),
        status,
        status_zh: LINK_STATUS_ZH[status] || "状态待定",
        from_state: stateKey((liveTasks[from_task] && liveTasks[from_task].state) || l.from_state || "PENDING"),
        to_state: stateKey((liveTasks[to_task] && liveTasks[to_task].state) || l.to_state || "PENDING"),
      };
    });

    // 聚合模块对之间的跨模块连线
    const aggMap = new Map();
    for (const l of cross_links) {
      if (!l.from_module || !l.to_module || l.from_module === l.to_module) continue;
      const key = `${l.from_module}→${l.to_module}`;
      if (!aggMap.has(key)) {
        aggMap.set(key, {
          id: `edge-${aggMap.size + 1}`,
          from_module: l.from_module,
          to_module: l.to_module,
          kinds: [],
          links: [],
          symbols: [],
          hard: false,
          status: "unknown",
        });
      }
      const g = aggMap.get(key);
      g.links.push(l);
      if (!g.kinds.includes(l.kind)) g.kinds.push(l.kind);
      if (l.hard) g.hard = true;
      for (const sym of l.symbols) if (sym && !g.symbols.includes(sym)) g.symbols.push(sym);
    }

    // 补全由 module_depends_on 推导但未出现在 cross_links 中的硬依赖边
    for (const m of modules) {
      for (const depId of m.module_depends_on) {
        const fromId = resolveMod(depId);
        if (!fromId || fromId === m.module_id) continue;
        const key = `${fromId}→${m.module_id}`;
        if (!aggMap.has(key)) {
          aggMap.set(key, {
            id: `edge-${aggMap.size + 1}`,
            from_module: fromId,
            to_module: m.module_id,
            kinds: ["dependency"],
            links: [{
              link_id: `DEP-${fromId}-${m.module_id}`,
              from_task: "",
              to_task: "",
              from_module: fromId,
              to_module: m.module_id,
              kind: "dependency",
              kind_zh: "硬依赖",
              symbols: [],
              rationale: "由模块内任务跨模块前置依赖自动推导。",
              hard: true,
              status: "pending",
              status_zh: "待联调",
              from_state: "PENDING",
              to_state: "PENDING",
            }],
            symbols: [],
            hard: true,
            status: "pending",
          });
        }
      }
    }

    const aggEdges = [...aggMap.values()].map((g) => {
      const sts = g.links.map((x) => x.status);
      const status = sts.includes("blocked") ? "blocked" : sts.includes("pending") ? "pending" : sts.every((s) => s === "satisfied") ? "satisfied" : "unknown";
      const primaryKind = g.kinds.includes("dependency") ? "dependency" : g.kinds[0] || "other";
      const labelZh = g.kinds.map(kindZh).join(" · ") + (g.links.length > 1 ? ` (${g.links.length})` : "");
      return {
        ...g,
        count: g.links.length,
        primaryKind,
        status,
        status_zh: LINK_STATUS_ZH[status] || "状态待定",
        label_zh: labelZh,
      };
    });

    const xintegr = arr(raw.xintegr).map((x, i) => {
      const nid = str(x.node_id, `XINTEG-${i + 1}`);
      const triggers = arr(x.trigger_task_ids).map(String).filter(Boolean);
      const triggerRows = arr(x.triggers).length
        ? arr(x.triggers).map((tr) => {
            const tid = str(tr && tr.task_id, "");
            const live = liveTasks[tid] || {};
            const stRow = stateKey(live.state || (tr && tr.state));
            return {
              task_id: tid,
              title: str((tr && tr.title) || live.title, tid),
              state: stRow,
              done: Boolean((tr && tr.done === true) || stRow === "SUCCEEDED" || (live.skip && live.skip.waiver === true)),
            };
          })
        : triggers.map((tid) => {
            const live = liveTasks[tid] || {};
            const stRow = stateKey(live.state || "PENDING");
            return {
              task_id: tid,
              title: str(live.title, tid),
              state: stRow,
              done: Boolean(stRow === "SUCCEEDED" || (live.skip && live.skip.waiver === true)),
            };
          });
      const mids = Array.from(new Set([
        ...arr(x.module_ids).map(resolveMod),
        ...triggers.map((tid) => taskToMod.get(tid) || ""),
      ].filter(Boolean)));
      const st = stateKey(x.state);
      const computedDone = triggerRows.filter((tr) => tr.done).length;
      const done = (x.done !== undefined && x.done !== null && Number.isFinite(Number(x.done)))
        ? Number(x.done)
        : computedDone;
      const total = (x.total !== undefined && x.total !== null && Number(x.total) > 0)
        ? Number(x.total)
        : triggers.length;
      return {
        node_id: nid,
        title: str(x.title, nid),
        module_ids: mids,
        trigger_task_ids: triggers,
        triggers: triggerRows,
        state: st,
        state_zh: taskStateZh(st, x.status_zh || x.state_zh),
        symbols: arr(x.symbols).map(String),
        checks: arr(x.checks).map(String),
        rationale: str(x.rationale, ""),
        done,
        total,
        seam_receipt: x.seam_receipt || null,
        receipt_status: str(x.receipt_status || (x.seam_receipt && x.seam_receipt.status) || "", ""),
        head_tree_sha256: str(x.head_tree_sha256 || (x.seam_receipt && x.seam_receipt.head_tree_sha256) || "", ""),
        seam_runner_code_digest: str(x.seam_runner_code_digest || (x.seam_receipt && x.seam_receipt.seam_runner_code_digest) || "", ""),
        check_records: arr(x.check_records || (x.seam_receipt && x.seam_receipt.check_records)),
        diagnosis: x.diagnosis || null,
      };
    });

    const xIds = new Set(xintegr.map((x) => x.node_id));
    const unassigned = arr(raw.unassigned)
      .filter((t) => t && !xIds.has(str(t.task_id)))
      .map((t) => {
        const tid = str(t.task_id);
        const live = liveTasks[tid] || {};
        const st = stateKey(live.state || t.state);
        return {
          task_id: tid,
          title: str(t.title || live.title, tid),
          kind: str(t.kind || live.kind, ""),
          role: str(t.role || live.role, ""),
          priority: str(t.priority || live.priority, ""),
          state: st,
          state_zh: taskStateZh(st, t.state_zh || t.state_label),
          done: t.done === true || st === "SUCCEEDED",
          quality_tier: str(t.quality_tier, "Q3").toUpperCase(),
          descoped: t.descoped === true,
          group_id: t.group_id || live.group_id || null,
          group_status: str(t.group_status, ""),
          depends_on: arr(t.depends_on || live.depends_on).map(String),
          blocked_by: arr(t.blocked_by).map(String),
          estimate_hours: Number.isFinite(Number(t.estimate_hours)) ? Number(t.estimate_hours) : null,
          gdd_ref: str(t.gdd_ref, ""),
          dev_stage: str(t.dev_stage, ""),
          micro_steps: arr(t.micro_steps).map(String),
          substeps: arr(t.substeps).map(String),
          acceptance_focus: arr(t.acceptance_focus).map(String),
          rationale: str(t.rationale, ""),
          module_id: null,
          live,
        };
      });

    // 若缺少 wave，用硬依赖做拓扑分层
    const needWave = modules.some((m) => m.wave === null);
    if (needWave) {
      const waveMap = new Map(modules.map((m) => [m.module_id, 0]));
      for (let step = 0; step < modules.length; step++) {
        let changed = false;
        for (const e of aggEdges) {
          if (!e.hard && !e.kinds.includes("dependency")) continue;
          const wa = waveMap.get(e.from_module) || 0;
          const wb = waveMap.get(e.to_module) || 0;
          if (wb < wa + 1) {
            waveMap.set(e.to_module, wa + 1);
            changed = true;
          }
        }
        if (!changed) break;
      }
      modules.forEach((m) => { if (m.wave === null) m.wave = waveMap.get(m.module_id) || 0; });
    }

    const descoping = raw.descoping && typeof raw.descoping === "object" ? raw.descoping : { proposals: [], pending_count: 0 };
    const isBackfill = raw.backfill === true || raw.executable === false || raw.backfill_mode === "visual_only";

    return {
      project_id: str(raw.project_id, ""),
      spec_version: str(raw.spec_version, ""),
      source: str(raw.source, "unknown"),
      source_zh: SOURCE_ZH[str(raw.source, "unknown")] || "架构视图",
      readonly: isBackfill,
      strategy_summary: str(raw.strategy_summary, ""),
      fallback_reason: raw.fallback_reason ? str(raw.fallback_reason) : null,
      risks: arr(raw.risks).map(formatRisk).filter(Boolean),
      modules,
      aggEdges,
      cross_links,
      xintegr,
      unassigned,
      arbitration: arr(raw.arbitration),
      proposals: arr(descoping.proposals),
      descoping,
      pilot: raw.pilot && typeof raw.pilot === "object" ? raw.pilot : null,
      stats: raw.stats || {
        modules_total: modules.length,
        modules_done: modules.filter((m) => m.state === "DONE").length,
        tasks_total: modules.reduce((s, m) => s + m.total, 0),
        tasks_done: modules.reduce((s, m) => s + m.done, 0),
        tasks_running: modules.reduce((s, m) => s + m.running, 0),
        tasks_failed: modules.reduce((s, m) => s + m.failed, 0),
        xintegr_total: xintegr.length,
        xintegr_done: xintegr.filter((x) => x.state === "SUCCEEDED").length,
      },
    };
  }

  // ==================== 自动分层排布（含交叉最小化排序） ====================
  function computeCardHeight(mod, collapsed) {
    const C = LAYOUT_CFG;
    if (collapsed || !mod.tasks.length) return C.cardBaseH + C.collapsedH;
    return C.cardBaseH + mod.tasks.length * C.taskRowH + 14;
  }

  function computeAutoLayout(arch, opts) {
    const o = opts || {};
    const collapsed = o.collapsed || {};
    const customPos = o.customPos || {};
    const showXintegr = o.showXintegr !== false;
    const C = LAYOUT_CFG;

    const waveGroups = new Map();
    for (const m of arch.modules) {
      const w = Number.isFinite(m.wave) ? m.wave : 0;
      if (!waveGroups.has(w)) waveGroups.set(w, []);
      waveGroups.get(w).push(m);
    }
    const waveKeys = [...waveGroups.keys()].sort((a, b) => a - b);

    // 简单重心法排序：降低相邻波次之间连线交叉
    const orderPos = new Map();
    waveKeys.forEach((w, wi) => {
      const group = waveGroups.get(w);
      if (wi === 0) {
        group.sort((a, b) => (a.order || 0) - (b.order || 0));
      } else {
        const score = (m) => {
          const parents = arch.aggEdges.filter((e) => e.to_module === m.module_id && orderPos.has(e.from_module));
          if (!parents.length) return (m.order || 0) + 1000;
          return parents.reduce((s, e) => s + orderPos.get(e.from_module), 0) / parents.length;
        };
        group.sort((a, b) => score(a) - score(b) || (a.order || 0) - (b.order || 0));
      }
      group.forEach((m, i) => orderPos.set(m.module_id, i));
    });

    const maxCols = Math.max(1, ...waveKeys.map((w) => Math.min(4, waveGroups.get(w).length)));
    const contentW = maxCols * C.cardW + (maxCols - 1) * C.gapX;
    const worldMinW = C.padX * 2 + contentW + C.wavePadX * 2;

    const nodeRects = new Map();
    const bands = [];
    let cursorY = C.padY;

    waveKeys.forEach((w) => {
      const group = waveGroups.get(w);
      const cols = Math.min(4, Math.max(1, group.length));
      const rows = Math.ceil(group.length / cols);
      const bandTop = cursorY;
      let rowY = bandTop + C.waveHeadH;

      for (let r = 0; r < rows; r++) {
        const slice = group.slice(r * cols, (r + 1) * cols);
        const rowW = slice.length * C.cardW + (slice.length - 1) * C.gapX;
        const startX = (worldMinW - rowW) / 2;
        let maxH = 0;
        slice.forEach((m, ci) => {
          const h = computeCardHeight(m, Boolean(collapsed[m.module_id]));
          maxH = Math.max(maxH, h);
          const autoX = round1(startX + ci * (C.cardW + C.gapX));
          const autoY = round1(rowY);
          const ov = customPos[m.module_id];
          nodeRects.set(m.module_id, {
            id: m.module_id,
            kind: "module",
            wave: w,
            row: r,
            col: ci,
            x: ov && Number.isFinite(ov.x) ? ov.x : autoX,
            y: ov && Number.isFinite(ov.y) ? ov.y : autoY,
            w: C.cardW,
            h,
          });
        });
        rowY += maxH + (r < rows - 1 ? C.gapY : 0);
      }

      const bandBottom = rowY + C.wavePadBottom;
      const doneMods = group.filter((m) => m.state === "DONE").length;
      bands.push({
        kind: "wave",
        wave: w,
        label: `第 ${w + 1} 波执行层`,
        desc: `${group.length} 个模块${group.length > 1 ? " · 同波可并行" : " · 顺序依赖"} · 已完成 ${doneMods}/${group.length}`,
        x: C.padX,
        y: bandTop,
        w: worldMinW - C.padX * 2,
        h: bandBottom - bandTop,
      });
      cursorY = bandBottom + C.waveGapY;
    });

    if (showXintegr && arch.xintegr.length) {
      const bandTop = cursorY - 24;
      const rowY = bandTop + C.waveHeadH;
      // 按所关联模块的水平重心对齐联调检查点，极大减少垂直通道交叉
      const desired = arch.xintegr.map((x, idx) => {
        const linked = x.module_ids.map((id) => nodeRects.get(id)).filter(Boolean);
        const centerX = linked.length
          ? linked.reduce((s, r) => s + r.x + r.w / 2, 0) / linked.length
          : (C.padX + C.wavePadX + C.xW / 2 + idx * (C.xW + C.xGapX));
        return { x, desiredX: round1(centerX - C.xW / 2), idx };
      });
      desired.sort((a, b) => a.desiredX - b.desiredX || a.idx - b.idx);
      const minLeft = C.padX + C.wavePadX;
      let prevRight = minLeft - C.xGapX;
      desired.forEach((item) => {
        const placedX = round1(Math.max(minLeft, item.desiredX, prevRight + C.xGapX));
        prevRight = placedX + C.xW;
        const ov = customPos[item.x.node_id];
        nodeRects.set(item.x.node_id, {
          id: item.x.node_id,
          kind: "xintegr",
          x: ov && Number.isFinite(ov.x) ? ov.x : placedX,
          y: ov && Number.isFinite(ov.y) ? ov.y : round1(rowY),
          w: C.xW,
          h: C.xH,
        });
      });
      const bandBottom = rowY + C.xH + C.wavePadBottom;
      bands.push({
        kind: "xintegr",
        label: "跨模块联调检查点",
        desc: `共 ${arch.xintegr.length} 项 · 触发任务完成后激活联调核验`,
        x: C.padX,
        y: bandTop,
        w: Math.max(worldMinW - C.padX * 2, prevRight + C.wavePadX - C.padX),
        h: bandBottom - bandTop,
      });
      cursorY = bandBottom + C.bandGapY;
    }

    if (arch.unassigned.length) {
      const uCols = Math.min(5, Math.max(1, arch.unassigned.length));
      const uRows = Math.ceil(arch.unassigned.length / uCols);
      const bandTop = cursorY - 24;
      let rowY = bandTop + C.waveHeadH;
      for (let r = 0; r < uRows; r++) {
        const slice = arch.unassigned.slice(r * uCols, (r + 1) * uCols);
        const rowW = slice.length * C.uW + (slice.length - 1) * C.uGapX;
        const startX = (worldMinW - rowW) / 2;
        slice.forEach((t, ci) => {
          const autoX = round1(startX + ci * (C.uW + C.uGapX));
          const autoY = round1(rowY);
          const ov = customPos[t.task_id];
          nodeRects.set(t.task_id, {
            id: t.task_id,
            kind: "unassigned",
            x: ov && Number.isFinite(ov.x) ? ov.x : autoX,
            y: ov && Number.isFinite(ov.y) ? ov.y : autoY,
            w: C.uW,
            h: C.uH,
          });
        });
        rowY += C.uH + (r < uRows - 1 ? C.uGapY : 0);
      }
      const bandBottom = rowY + C.wavePadBottom;
      bands.push({
        kind: "legacy",
        label: "全局与工程节点",
        desc: `基础工程 / 全局联调 / 终验节点（共 ${arch.unassigned.length} 项）`,
        x: C.padX,
        y: bandTop,
        w: worldMinW - C.padX * 2,
        h: bandBottom - bandTop,
      });
      cursorY = bandBottom + C.padY;
    }

    // 计算真实包围盒（兼容用户把模块拖到任意位置）
    let minX = C.padX;
    let minY = C.padY;
    let maxX = worldMinW;
    let maxY = Math.max(600, cursorY);
    for (const r of nodeRects.values()) {
      minX = Math.min(minX, r.x - 60);
      minY = Math.min(minY, r.y - 60);
      maxX = Math.max(maxX, r.x + r.w + 90);
      maxY = Math.max(maxY, r.y + r.h + 90);
    }

    return {
      nodeRects,
      bands,
      bounds: { minX, minY, maxX, maxY, width: maxX - minX, height: maxY - minY },
    };
  }

  // ==================== 正交圆角规整走线引擎 ====================
  function rectCenter(r) {
    return { x: r.x + r.w / 2, y: r.y + r.h / 2 };
  }

  function hasBlockerBetweenHoriz(ra, rb, allRects) {
    const left = Math.min(ra.x + ra.w, rb.x + rb.w);
    const right = Math.max(ra.x, rb.x);
    if (right - left < 8) return false;
    const top = Math.min(ra.y, rb.y);
    const bottom = Math.max(ra.y + ra.h, rb.y + rb.h);
    for (const r of allRects) {
      if (r.id === ra.id || r.id === rb.id) continue;
      if (r.x + r.w > left + 6 && r.x < right - 6 && r.y + r.h > top + 10 && r.y < bottom - 10) {
        return true;
      }
    }
    return false;
  }

  function chooseOrthogonalSides(ra, rb, allRects) {
    const ca = rectCenter(ra);
    const cb = rectCenter(rb);
    // 目标明确在下方 → 底出顶进
    if (rb.y >= ra.y + ra.h + 20) return ["bottom", "top", "down"];
    // 目标明确在上方 → 顶出底进（或反向通道）
    if (ra.y >= rb.y + rb.h + 20) return ["top", "bottom", "up"];
    // 同水平带：若中间被其他卡片挡住，走上方/下方总线绕行，绝不穿卡片
    if (hasBlockerBetweenHoriz(ra, rb, allRects)) {
      return ca.x < cb.x ? ["bottom", "bottom", "bypass_bottom"] : ["top", "top", "bypass_top"];
    }
    // 同行相邻：水平直连
    return cb.x >= ca.x ? ["right", "left", "right"] : ["left", "right", "left"];
  }

  function portPoint(rect, side, idx, total) {
    const t = (idx + 1) / (Math.max(1, total) + 1);
    const span = 0.16 + 0.68 * t;
    if (side === "top") return { x: round1(rect.x + rect.w * span), y: round1(rect.y) };
    if (side === "bottom") return { x: round1(rect.x + rect.w * span), y: round1(rect.y + rect.h) };
    if (side === "left") return { x: round1(rect.x), y: round1(rect.y + rect.h * span) };
    return { x: round1(rect.x + rect.w), y: round1(rect.y + rect.h * span) };
  }

  function buildRoundedOrthogonalPath(rawPts, radius) {
    // 去重与合并共线点
    const pts = [];
    for (const p of rawPts) {
      if (!pts.length || Math.hypot(p.x - pts[pts.length - 1].x, p.y - pts[pts.length - 1].y) > 0.8) {
        pts.push({ x: round1(p.x), y: round1(p.y) });
      }
    }
    const clean = [];
    for (let i = 0; i < pts.length; i++) {
      if (i > 0 && i < pts.length - 1) {
        const a = clean[clean.length - 1];
        const b = pts[i];
        const c = pts[i + 1];
        const sameX = Math.abs(a.x - b.x) < 0.8 && Math.abs(b.x - c.x) < 0.8;
        const sameY = Math.abs(a.y - b.y) < 0.8 && Math.abs(b.y - c.y) < 0.8;
        if (sameX || sameY) continue;
      }
      clean.push(pts[i]);
    }
    if (clean.length < 2) return { path: "", mid: { x: 0, y: 0 } };

    const rMax = radius || 11;
    let d = `M ${clean[0].x} ${clean[0].y}`;
    for (let i = 1; i < clean.length - 1; i++) {
      const prev = clean[i - 1];
      const cur = clean[i];
      const next = clean[i + 1];
      const v1x = cur.x - prev.x;
      const v1y = cur.y - prev.y;
      const len1 = Math.hypot(v1x, v1y);
      const v2x = next.x - cur.x;
      const v2y = next.y - cur.y;
      const len2 = Math.hypot(v2x, v2y);
      const r = Math.min(rMax, len1 * 0.42, len2 * 0.42);
      if (r < 1) {
        d += ` L ${cur.x} ${cur.y}`;
        continue;
      }
      const pBefore = { x: round1(cur.x - (v1x / len1) * r), y: round1(cur.y - (v1y / len1) * r) };
      const pAfter = { x: round1(cur.x + (v2x / len2) * r), y: round1(cur.y + (v2y / len2) * r) };
      d += ` L ${pBefore.x} ${pBefore.y} Q ${cur.x} ${cur.y} ${pAfter.x} ${pAfter.y}`;
    }
    const last = clean[clean.length - 1];
    d += ` L ${last.x} ${last.y}`;

    // 在最长直线段中点放标签，避免撞拐角与卡片
    let bestSeg = 0;
    let bestLen = -1;
    for (let i = 0; i < clean.length - 1; i++) {
      const len = Math.hypot(clean[i + 1].x - clean[i].x, clean[i + 1].y - clean[i].y);
      // 优先选择中间横/竖总线（避免首尾贴边段）
      const bonus = (i > 0 && i < clean.length - 2) ? 1.25 : 1;
      if (len * bonus > bestLen) {
        bestLen = len * bonus;
        bestSeg = i;
      }
    }
    const mid = {
      x: round1((clean[bestSeg].x + clean[bestSeg + 1].x) / 2),
      y: round1((clean[bestSeg].y + clean[bestSeg + 1].y) / 2),
    };
    return { path: d, mid };
  }

  function routeAllEdges(arch, layout, showXintegr) {
    const rects = layout.nodeRects;
    const allRectList = [...rects.values()];
    const rawPlans = [];

    for (const agg of arch.aggEdges) {
      const ra = rects.get(agg.from_module);
      const rb = rects.get(agg.to_module);
      if (!ra || !rb) continue;
      const [s0, s1, mode] = chooseOrthogonalSides(ra, rb, allRectList);
      rawPlans.push({ isX: false, id: agg.id, agg, fromId: agg.from_module, toId: agg.to_module, ra, rb, s0, s1, mode });
    }

    if (showXintegr) {
      for (const x of arch.xintegr) {
        const rb = rects.get(x.node_id);
        if (!rb) continue;
        for (const mid of x.module_ids) {
          const ra = rects.get(mid);
          if (!ra) continue;
          const [s0, s1, mode] = chooseOrthogonalSides(ra, rb, allRectList);
          rawPlans.push({ isX: true, id: `xedge-${mid}-${x.node_id}`, x, fromId: mid, toId: x.node_id, ra, rb, s0, s1, mode });
        }
      }
    }

    // 统计每条卡片边上的连接并按对端坐标排序，消除出口打结
    const portBuckets = new Map();
    const pushPort = (cardId, side, plan, isStart) => {
      const k = `${cardId}|${side}`;
      if (!portBuckets.has(k)) portBuckets.set(k, []);
      const other = rectCenter(isStart ? plan.rb : plan.ra);
      const sortKey = (side === "top" || side === "bottom") ? other.x : other.y;
      portBuckets.get(k).push({ plan, isStart, sortKey });
    };
    rawPlans.forEach((p) => {
      pushPort(p.fromId, p.s0, p, true);
      pushPort(p.toId, p.s1, p, false);
    });
    for (const list of portBuckets.values()) {
      list.sort((a, b) => a.sortKey - b.sortKey);
      list.forEach((item, idx) => {
        if (item.isStart) { item.plan.i0 = idx; item.plan.n0 = list.length; }
        else { item.plan.i1 = idx; item.plan.n1 = list.length; }
      });
    }

    // 给共用走廊的边分配错位车道，避免重合
    const corridorBuckets = new Map();
    rawPlans.forEach((p) => {
      const ck = p.mode === "down" || p.mode === "up"
        ? `${p.mode}|${Math.round((p.ra.y + p.rb.y) / 140)}`
        : p.mode === "right" || p.mode === "left"
          ? `${p.mode}|${Math.round((p.ra.x + p.rb.x) / 160)}`
          : `${p.mode}|${Math.round(p.ra.y / 120)}`;
      if (!corridorBuckets.has(ck)) corridorBuckets.set(ck, []);
      corridorBuckets.get(ck).push(p);
    });
    for (const group of corridorBuckets.values()) {
      group.forEach((p, idx) => {
        p.laneIdx = idx;
        p.laneCount = group.length;
      });
    }

    return rawPlans.map((p) => {
      const p0 = portPoint(p.ra, p.s0, p.i0, p.n0);
      const p1 = portPoint(p.rb, p.s1, p.i1, p.n1);
      const laneOffset = (p.laneIdx - (p.laneCount - 1) / 2) * 14;
      let pts;
      if (p.mode === "down") {
        const minMid = p0.y + 24;
        const maxMid = p1.y - 24;
        const midY = minMid <= maxMid ? clamp((p0.y + p1.y) / 2 + laneOffset, minMid, maxMid) : (p0.y + p1.y) / 2;
        pts = [p0, { x: p0.x, y: midY }, { x: p1.x, y: midY }, p1];
      } else if (p.mode === "up") {
        const minMid = p1.y + 24;
        const maxMid = p0.y - 24;
        const midY = minMid <= maxMid ? clamp((p0.y + p1.y) / 2 + laneOffset, minMid, maxMid) : (p0.y + p1.y) / 2;
        pts = [p0, { x: p0.x, y: midY }, { x: p1.x, y: midY }, p1];
      } else if (p.mode === "right") {
        const minMid = p0.x + 24;
        const maxMid = p1.x - 24;
        const midX = minMid <= maxMid ? clamp((p0.x + p1.x) / 2 + laneOffset, minMid, maxMid) : (p0.x + p1.x) / 2;
        pts = [p0, { x: midX, y: p0.y }, { x: midX, y: p1.y }, p1];
      } else if (p.mode === "left") {
        const minMid = p1.x + 24;
        const maxMid = p0.x - 24;
        const midX = minMid <= maxMid ? clamp((p0.x + p1.x) / 2 + laneOffset, minMid, maxMid) : (p0.x + p1.x) / 2;
        pts = [p0, { x: midX, y: p0.y }, { x: midX, y: p1.y }, p1];
      } else if (p.mode === "bypass_bottom") {
        const busY = Math.max(p.ra.y + p.ra.h, p.rb.y + p.rb.h) + 28 + p.laneIdx * 14;
        pts = [p0, { x: p0.x, y: busY }, { x: p1.x, y: busY }, p1];
      } else {
        const busY = Math.min(p.ra.y, p.rb.y) - 28 - p.laneIdx * 14;
        pts = [p0, { x: p0.x, y: busY }, { x: p1.x, y: busY }, p1];
      }
      const geo = buildRoundedOrthogonalPath(pts, 11);
      return { ...p, p0, p1, path: geo.path, mid: geo.mid };
    });
  }

  // Node 单测导出（无 DOM 时提前返回）
  if (typeof module !== "undefined" && module.exports) {
    module.exports = {
      normalizeArchPayload,
      computeAutoLayout,
      routeAllEdges,
      buildRoundedOrthogonalPath,
      taskStateZh,
      moduleStateZh,
      kindZh,
      disciplineZh,
      formatRisk,
    };
  }
  if (typeof document === "undefined") return;

  // ==================== 浏览器运行态 ====================
  function computeApiBase() {
    const p = window.location.pathname || "/";
    if (p.includes("/orchestrator/")) return "/orchestrator";
    return "";
  }
  const API_BASE = computeApiBase();

  const state = {
    projects: [],
    projectId: "",
    topology: null,
    session: null,
    l3Snapshot: null,
    workflowModel: null,
    wfUi: {
      zoom: 1,
      autoFit: true,
      statusFilter: "all",
      showFineXintegr: false,
      showCombineEdges: true,
      stationsCollapsed: false,
      collapsed: {},
      expandedLists: {},
      focus: null,
    },
    arch: null,
    layout: null,
    routedEdges: [],
    collapsed: {},
    customPos: {},
    edgeFilter: "all", // all | dependency | contract | arbitration | focus_only
    showLabels: false,
    showXintegr: true,
    focus: null, // null | { type: "module"|"task"|"xintegr"|"edge"|"overview", id?: string }
    hover: null,
    zoom: 1,
    panX: 0,
    panY: 0,
    hasFitted: false,
    liveTaskCache: {},
  };

  const els = {
    app: document.getElementById("arch-app"),
    subtitle: document.getElementById("arch-subtitle"),
    projectSelect: document.getElementById("arch-project-select"),
    sourcePill: document.getElementById("arch-source-pill"),
    banner: document.getElementById("arch-banner"),
    viewport: document.getElementById("arch-viewport"),
    gridBg: document.getElementById("arch-grid-bg"),
    world: document.getElementById("arch-world"),
    bandsLayer: document.getElementById("arch-bands-layer"),
    edgesSvg: document.getElementById("arch-edges-svg"),
    nodesLayer: document.getElementById("arch-nodes-layer"),
    emptyState: document.getElementById("arch-empty-state"),
    hudStats: document.getElementById("arch-hud-stats"),
    drawer: document.getElementById("arch-drawer"),
    drawerBody: document.getElementById("arch-drawer-body"),
    zoomVal: document.getElementById("btn-zoom-100"),
    btnToggleLabels: document.getElementById("btn-toggle-labels"),
    btnToggleXintegr: document.getElementById("btn-toggle-xintegr"),
    btnToggleAllTasks: document.getElementById("btn-toggle-all-tasks"),
    btnBackOrch: document.getElementById("btn-back-orch"),
  };

  function posStorageKey(pid) {
    return `arch_canvas_pos_v1:${pid || "default"}`;
  }
  function loadSavedPos(pid) {
    try {
      const raw = window.localStorage.getItem(posStorageKey(pid));
      const parsed = raw ? JSON.parse(raw) : {};
      return parsed && typeof parsed === "object" ? parsed : {};
    } catch {
      return {};
    }
  }
  function savePos(pid, map) {
    try {
      window.localStorage.setItem(posStorageKey(pid), JSON.stringify(map || {}));
    } catch {
      // ignore quota
    }
  }

  function applyWorldTransform() {
    els.world.style.transform = `translate(${round1(state.panX)}px, ${round1(state.panY)}px) scale(${state.zoom})`;
    const gridStep = Math.max(12, Math.round(28 * state.zoom));
    els.gridBg.style.backgroundSize = `${gridStep}px ${gridStep}px`;
    els.gridBg.style.backgroundPosition = `${Math.round(state.panX)}px ${Math.round(state.panY)}px`;
    if (els.zoomVal) els.zoomVal.textContent = `${Math.round(state.zoom * 100)}%`;
  }

  function fitToView() {
    if (!state.layout) return;
    const vw = els.viewport.clientWidth || 1200;
    const vh = els.viewport.clientHeight || 720;
    const b = state.layout.bounds;
    const pad = 48;
    const scaleX = (vw - pad * 2) / Math.max(200, b.width);
    const scaleY = (vh - pad * 2 - 64) / Math.max(200, b.height);
    const z = clamp(Math.min(scaleX, scaleY, 1.05), LAYOUT_CFG.zoomMin, 1.25);
    state.zoom = Math.round(z * 100) / 100;
    state.panX = (vw - b.width * state.zoom) / 2 - b.minX * state.zoom;
    state.panY = (vh - 44 - b.height * state.zoom) / 2 - b.minY * state.zoom + 16;
    state.hasFitted = true;
    applyWorldTransform();
  }

  function zoomAt(factor, clientX, clientY) {
    const rect = els.viewport.getBoundingClientRect();
    const cx = (clientX !== undefined ? clientX - rect.left : rect.width / 2);
    const cy = (clientY !== undefined ? clientY - rect.top : rect.height / 2);
    const oldZ = state.zoom;
    const newZ = clamp(Math.round(oldZ * factor * 100) / 100, LAYOUT_CFG.zoomMin, LAYOUT_CFG.zoomMax);
    if (Math.abs(newZ - oldZ) < 0.001) return;
    const worldX = (cx - state.panX) / oldZ;
    const worldY = (cy - state.panY) / oldZ;
    state.zoom = newZ;
    state.panX = cx - worldX * newZ;
    state.panY = cy - worldY * newZ;
    applyWorldTransform();
  }

  function findModule(mid) {
    return state.arch ? state.arch.modules.find((m) => m.module_id === mid) || null : null;
  }
  function findTask(tid) {
    if (!state.arch) return null;
    for (const m of state.arch.modules) {
      const hit = m.tasks.find((t) => t.task_id === tid);
      if (hit) return hit;
    }
    return state.arch.unassigned.find((t) => t.task_id === tid) || null;
  }
  function findXintegr(nid) {
    return state.arch ? state.arch.xintegr.find((x) => x.node_id === nid) || null : null;
  }
  function findEdge(eid) {
    return state.arch ? state.arch.aggEdges.find((e) => e.id === eid) || null : null;
  }

  function computeFocusSets() {
    const f = state.focus;
    if (!f || f.type === "overview" || !state.arch) return null;
    const mods = new Set();
    const edges = new Set();
    const xids = new Set();
    const tasks = new Set();

    const addModuleNeighbors = (mid) => {
      mods.add(mid);
      for (const e of state.arch.aggEdges) {
        if (e.from_module === mid || e.to_module === mid) {
          edges.add(e.id);
          mods.add(e.from_module);
          mods.add(e.to_module);
        }
      }
      for (const x of state.arch.xintegr) {
        if (x.module_ids.includes(mid)) {
          xids.add(x.node_id);
          x.module_ids.forEach((m) => mods.add(m));
        }
      }
    };

    if (f.type === "module") {
      addModuleNeighbors(f.id);
    } else if (f.type === "task") {
      tasks.add(f.id);
      const t = findTask(f.id);
      if (t && t.module_id) addModuleNeighbors(t.module_id);
      for (const e of state.arch.aggEdges) {
        if (e.links.some((l) => l.from_task === f.id || l.to_task === f.id)) {
          edges.add(e.id);
          mods.add(e.from_module);
          mods.add(e.to_module);
        }
      }
      for (const x of state.arch.xintegr) {
        if (x.trigger_task_ids.includes(f.id)) {
          xids.add(x.node_id);
          x.module_ids.forEach((m) => mods.add(m));
        }
      }
    } else if (f.type === "xintegr") {
      xids.add(f.id);
      const x = findXintegr(f.id);
      if (x) {
        x.module_ids.forEach((m) => mods.add(m));
        x.trigger_task_ids.forEach((tid) => tasks.add(tid));
      }
    } else if (f.type === "edge") {
      edges.add(f.id);
      const e = findEdge(f.id);
      if (e) {
        mods.add(e.from_module);
        mods.add(e.to_module);
        e.links.forEach((l) => {
          if (l.from_task) tasks.add(l.from_task);
          if (l.to_task) tasks.add(l.to_task);
        });
      }
    }
    return { mods, edges, xids, tasks };
  }

  // ==================== 渲染连线 SVG（支持拖拽期间实时重绘） ====================
  function renderEdgesOnly() {
    if (!state.arch || !state.layout) return;
    state.routedEdges = routeAllEdges(state.arch, state.layout, state.showXintegr);
    const focusSets = computeFocusSets();
    const filter = state.edgeFilter;

    const arrowColors = {
      dependency: "#7ba6c2",
      contract: "#d4b475",
      arbitration: "#b792c2",
      other: "#8d939e",
      blocked: "#cf624d",
      xedge: "#64ada2",
    };
    const defs = `<defs>${Object.entries(arrowColors).map(([k, color]) =>
      `<marker id="arrow-${k}" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="6.5" markerHeight="6.5" orient="auto-start-reverse"><path d="M 0 1.2 L 9 5 L 0 8.8 z" fill="${color}"></path></marker>`
    ).join("")}</defs>`;

    const parts = [];
    for (const e of state.routedEdges) {
      if (e.isX) {
        const isRel = Boolean(focusSets && (focusSets.xids.has(e.toId) || focusSets.mods.has(e.fromId)));
        const isSel = Boolean(state.focus && state.focus.type === "xintegr" && state.focus.id === e.toId);
        const hidden = filter === "focus_only" && !isRel;
        const dimmed = Boolean(focusSets && !isRel);
        const cls = ["edge-group is-xedge", isSel ? "is-selected" : "", isRel ? "is-related" : "", dimmed ? "is-dimmed" : "", hidden ? "is-hidden" : ""].filter(Boolean).join(" ");
        parts.push(`<g class="${cls}" data-xedge-from="${esc(e.fromId)}" data-xedge-to="${esc(e.toId)}">
          <title>联调关联：${esc(findModule(e.fromId)?.title || e.fromId)} → ${esc(e.x.title)}</title>
          <path class="edge-hit" d="${e.path}"></path>
          <path class="edge-line" d="${e.path}" marker-end="url(#arrow-xedge)"></path>
        </g>`);
        continue;
      }

      const agg = e.agg;
      const typeMatch = filter === "all" || filter === "focus_only" || agg.kinds.includes(filter);
      if (!typeMatch) continue;
      const isSel = Boolean(state.focus && state.focus.type === "edge" && state.focus.id === agg.id);
      const isRel = Boolean(focusSets && focusSets.edges.has(agg.id));
      const hidden = filter === "focus_only" && !isRel;
      const dimmed = Boolean(focusSets && !isRel);
      const marker = agg.status === "blocked" ? "blocked" : agg.primaryKind;
      const lw = clamp(Math.round(textWidth(agg.label_zh, 11) + 18), 54, 176);
      const cls = [
        "edge-group",
        `kind-${agg.primaryKind}`,
        `status-${agg.status}`,
        isSel ? "is-selected" : "",
        isRel ? "is-related" : "",
        dimmed ? "is-dimmed" : "",
        hidden ? "is-hidden" : "",
      ].filter(Boolean).join(" ");

      const fromMod = findModule(agg.from_module);
      const toMod = findModule(agg.to_module);
      const tip = `${fromMod ? fromMod.title : agg.from_module} → ${toMod ? toMod.title : agg.to_module}（${agg.label_zh} · ${agg.status_zh}）`;
      parts.push(`<g class="${cls}" data-edge-id="${esc(agg.id)}" data-from="${esc(agg.from_module)}" data-to="${esc(agg.to_module)}">
        <title>${esc(tip)}</title>
        <path class="edge-hit" d="${e.path}"></path>
        <path class="edge-line" d="${e.path}" marker-end="url(#arrow-${marker})"></path>
        <g class="edge-label-pill" transform="translate(${e.mid.x}, ${e.mid.y})">
          <rect class="edge-label-bg" x="${-lw / 2}" y="-11" width="${lw}" height="22" rx="11"></rect>
          <text class="edge-label-text" text-anchor="middle" y="4">${esc(agg.label_zh)}</text>
        </g>
      </g>`);
    }

    els.edgesSvg.innerHTML = defs + parts.join("");
  }

  // ==================== 渲染画布与卡片 ====================
  function renderCanvas() {
    if (!state.arch) {
      els.bandsLayer.innerHTML = "";
      els.edgesSvg.innerHTML = "";
      els.nodesLayer.innerHTML = "";
      els.hudStats.innerHTML = "";
      return;
    }

    state.layout = computeAutoLayout(state.arch, {
      collapsed: state.collapsed,
      customPos: state.customPos,
      showXintegr: state.showXintegr,
    });

    const focusSets = computeFocusSets();
    const s = state.arch.stats;

    els.hudStats.innerHTML = `
      <span class="hud-stat-chip">已完成模块 <strong>${s.modules_done}/${s.modules_total}</strong></span>
      <span class="hud-stat-chip">任务进度 <strong>${s.tasks_done}/${s.tasks_total}</strong></span>
      <span class="hud-stat-chip">跨模块连线 <strong>${state.arch.aggEdges.length}</strong></span>
      ${state.arch.xintegr.length ? `<span class="hud-stat-chip">联调检查点 <strong>${s.xintegr_done}/${s.xintegr_total}</strong></span>` : ""}
    `;

    // 波次背景带（仅当用户未大幅自定义位置时作为视觉参考）
    els.bandsLayer.innerHTML = state.layout.bands.map((b) => `
      <div class="wave-band ${b.kind === "xintegr" ? "is-xintegr" : b.kind === "legacy" ? "is-legacy" : ""}" style="left:${b.x}px;top:${b.y}px;width:${b.w}px;height:${b.h}px">
        <div class="wave-band-head">
          <span class="wave-band-tag">${esc(b.label)}</span>
          <span class="wave-band-desc">${esc(b.desc)}</span>
        </div>
      </div>
    `).join("");

    // 模块卡片 + 联调卡片 + 全局节点卡片
    const nodeHtml = [];
    for (const mod of state.arch.modules) {
      const rect = state.layout.nodeRects.get(mod.module_id);
      if (!rect) continue;
      const isCol = Boolean(state.collapsed[mod.module_id]);
      const isSel = Boolean(state.focus && (
        (state.focus.type === "module" && state.focus.id === mod.module_id) ||
        (state.focus.type === "task" && mod.task_ids.includes(state.focus.id))
      ));
      const isRel = Boolean(focusSets && focusSets.mods.has(mod.module_id) && !isSel);
      const isDim = Boolean(focusSets && !focusSets.mods.has(mod.module_id));

      const tasksHtml = isCol
        ? `<div class="mod-collapsed-note">已收起 ${mod.total} 项任务 · 已完成 ${mod.done}/${mod.total}</div>`
        : mod.tasks.length
          ? mod.tasks.map((t) => {
            const tSel = Boolean(state.focus && state.focus.type === "task" && state.focus.id === t.task_id);
            return `<button type="button" class="task-item${tSel ? " is-selected" : ""}" data-task-id="${esc(t.task_id)}" title="${esc(t.title)}（${esc(t.task_id)} · ${esc(t.state_zh)}）">
              <span class="st-dot st-${esc(t.state)}"></span>
              <span class="task-disc">${esc(disciplineZh(t))}</span>
              <span class="task-name">${esc(t.title)}</span>
              <span class="task-status-badge st-${esc(t.state)}">${esc(t.state_zh)}</span>
            </button>`;
          }).join("")
          : `<div class="mod-collapsed-note">该模块暂未拆解小任务</div>`;

      const depText = mod.module_depends_on.length ? `前置 ${mod.module_depends_on.length} 个` : "起始模块";
      const cls = ["mod-card", `state-${mod.state}`, isSel ? "is-selected" : "", isRel ? "is-related" : "", isDim ? "is-dimmed" : ""].filter(Boolean).join(" ");
      nodeHtml.push(`<article class="${cls}" data-drag-id="${esc(mod.module_id)}" data-module-id="${esc(mod.module_id)}" style="left:${rect.x}px;top:${rect.y}px;width:${rect.w}px;min-height:${rect.h}px">
        <header class="mod-head">
          <div class="mod-top">
            <span class="drag-grip" title="按住拖动调整模块位置">⋮⋮</span>
            <span class="mod-wave-tag">第 ${(mod.wave || 0) + 1} 波</span>
            <span class="mod-state-pill st-${esc(mod.state)}">${esc(moduleStateZh(mod.state))}</span>
            ${mod.core ? `<span class="mod-core-tag">核心</span>` : ""}
            ${mod.pilot_role === "pilot" ? `<span class="mod-pilot-tag is-pilot" title="R-02 垂直切片试点模块">试点切片</span>` : mod.pilot_role === "expansion" ? `<span class="mod-pilot-tag is-expansion" title="R-02 扩面模块（需试点通过后解锁）">扩面</span>` : ""}
            <button type="button" class="mod-collapse-btn" data-collapse-mod="${esc(mod.module_id)}" title="${isCol ? "展开小任务" : "收起小任务"}">${isCol ? "▸" : "▾"}</button>
          </div>
          <div class="mod-title" title="${esc(mod.title)}（${esc(mod.module_id)}）">${esc(mod.title)}</div>
          <div class="mod-meta">
            <span>${esc(depText)}${mod.running ? ` · 进行中 ${mod.running}` : ""}${mod.failed ? ` · 失败 ${mod.failed}` : ""}</span>
            <span>已完成 ${mod.done}/${mod.total}</span>
          </div>
          <div class="mod-track"><i style="width:${mod.progress_pct}%"></i></div>
        </header>
        <div class="mod-tasks">${tasksHtml}</div>
        <footer class="mod-foot">
          <span>${mod.live_groups.length ? "执行组运行中" : mod.group_ids.length ? `已分配 ${mod.group_ids.length} 个执行组` : "暂未分配执行组"}</span>
          <span class="mod-foot-cta">点击看详情 ›</span>
        </footer>
      </article>`);
    }

    if (state.showXintegr) {
      for (const x of state.arch.xintegr) {
        const rect = state.layout.nodeRects.get(x.node_id);
        if (!rect) continue;
        const isSel = Boolean(state.focus && state.focus.type === "xintegr" && state.focus.id === x.node_id);
        const isDim = Boolean(focusSets && !focusSets.xids.has(x.node_id));
        const cls = ["x-card", isSel ? "is-selected" : "", isDim ? "is-dimmed" : ""].filter(Boolean).join(" ");
        nodeHtml.push(`<article class="${cls}" data-drag-id="${esc(x.node_id)}" data-xintegr-id="${esc(x.node_id)}" style="left:${rect.x}px;top:${rect.y}px;width:${rect.w}px;height:${rect.h}px">
          <div class="x-top">
            <span class="x-kind-tag">跨模块联调</span>
            <span class="task-status-badge st-${esc(x.state)}">${esc(x.state_zh)}</span>
          </div>
          <div class="x-title" title="${esc(x.title)}（${esc(x.node_id)}）">${esc(x.title)}</div>
          <div class="x-meta">
            <span>触发任务 ${x.done}/${x.total}</span>
            <span>检查项 ${x.checks.length} 条</span>
          </div>
        </article>`);
      }
    }

    for (const u of state.arch.unassigned) {
      const rect = state.layout.nodeRects.get(u.task_id);
      if (!rect) continue;
      const isSel = Boolean(state.focus && state.focus.type === "task" && state.focus.id === u.task_id);
      const isDim = Boolean(focusSets && !focusSets.tasks.has(u.task_id));
      const cls = ["u-card", isSel ? "is-selected" : "", isDim ? "is-dimmed" : ""].filter(Boolean).join(" ");
      nodeHtml.push(`<article class="${cls}" data-drag-id="${esc(u.task_id)}" data-task-id="${esc(u.task_id)}" style="left:${rect.x}px;top:${rect.y}px;width:${rect.w}px;height:${rect.h}px">
        <div class="u-top">
          <span class="task-disc">${esc(disciplineZh(u))}</span>
          <span class="task-status-badge st-${esc(u.state)}">${esc(u.state_zh)}</span>
        </div>
        <div class="u-title" title="${esc(u.title)}（${esc(u.task_id)}）">${esc(u.title)}</div>
      </article>`);
    }

    els.nodesLayer.innerHTML = nodeHtml.join("");
    renderEdgesOnly();

    if (!state.hasFitted) fitToView();
    else applyWorldTransform();
  }

  // ==================== 右侧详情抽屉渲染（100% 中文） ====================
  function modChip(mid) {
    const m = findModule(mid);
    const label = m ? m.title : mid;
    return `<button type="button" class="d-chip d-chip-btn" data-jump-module="${esc(mid)}">${esc(label)}</button>`;
  }

  function taskChip(tid) {
    const t = findTask(tid);
    const label = t ? t.title : tid;
    const st = t ? t.state : "PENDING";
    return `<button type="button" class="d-chip d-chip-btn" data-jump-task="${esc(tid)}"><span class="st-dot st-${esc(st)}"></span>${esc(label)}</button>`;
  }

  function renderLinkCard(l) {
    const fm = findModule(l.from_module);
    const tm = findModule(l.to_module);
    const ft = l.from_task ? findTask(l.from_task) : null;
    const tt = l.to_task ? findTask(l.to_task) : null;
    return `<div class="d-link-card">
      <div class="d-link-head">
        <span class="drawer-kind">${esc(l.kind_zh)}</span>
        <span class="d-chip">${l.hard ? "硬约束（决定顺序）" : "软关联（联调对齐）"}</span>
        <span class="d-chip">${esc(l.status_zh)}</span>
      </div>
      <div class="d-link-route">
        <span>${esc(ft ? ft.title : (fm ? fm.title : l.from_module))}</span>
        <span style="color:var(--gold)">→</span>
        <span>${esc(tt ? tt.title : (tm ? tm.title : l.to_module))}</span>
      </div>
      ${l.symbols.length ? `<div class="chip-wrap">${l.symbols.map((s) => `<span class="d-sym">${esc(s)}</span>`).join("")}</div>` : ""}
      ${l.rationale ? `<div class="d-muted">${esc(l.rationale)}</div>` : ""}
    </div>`;
  }

  function renderDrawer() {
    const f = state.focus;
    if (!f || !state.arch) {
      els.drawer.classList.remove("is-open");
      els.drawer.setAttribute("aria-hidden", "true");
      return;
    }

    let html = "";
    if (f.type === "module") {
      const m = findModule(f.id);
      if (!m) { state.focus = null; renderDrawer(); return; }
      const links = state.arch.cross_links.filter((l) => l.from_module === m.module_id || l.to_module === m.module_id);
      const xs = state.arch.xintegr.filter((x) => x.module_ids.includes(m.module_id));
      const arbs = state.arch.arbitration.filter((a) => arr(a.module_ids).includes(m.module_id) || arr(a.participants).some((p) => m.task_ids.includes(p)));

      html = `
        <div class="drawer-head">
          <div class="drawer-head-row">
            <div class="drawer-tags">
              <span class="drawer-kind">功能模块</span>
              <span class="mod-state-pill st-${esc(m.state)}">${esc(moduleStateZh(m.state))}</span>
              ${m.core ? `<span class="mod-core-tag">核心模块</span>` : ""}
              ${m.priority ? `<span class="d-chip">${esc(priorityZh(m.priority))}</span>` : ""}
            </div>
            <button type="button" class="drawer-close" data-close-drawer="1">关闭 ×</button>
          </div>
          <h2 class="drawer-title">${esc(m.title)}</h2>
          <div class="drawer-code-sub">模块编号：${esc(m.module_id)}${m.gdd_ref ? ` · 策划章节：${esc(m.gdd_ref)}` : ""} · 第 ${(m.wave || 0) + 1} 波</div>
        </div>
        ${m.summary ? `<div class="drawer-summary">${esc(m.summary)}</div>` : ""}
        <div class="chip-wrap">
          <span class="d-chip">任务完成 ${m.done}/${m.total}（${m.progress_pct}%）</span>
          ${m.running ? `<span class="d-chip">进行中 ${m.running} 项</span>` : ""}
          ${m.failed ? `<span class="d-chip">需重做 ${m.failed} 项</span>` : ""}
          ${m.blocked ? `<span class="d-chip">等待前置 ${m.blocked} 项</span>` : ""}
        </div>
        <div class="drawer-section">
          <div class="drawer-sec-title">上下游依赖关系</div>
          <div class="d-muted">前置模块：</div>
          <div class="chip-wrap">${m.module_depends_on.length ? m.module_depends_on.map(modChip).join("") : `<span class="d-chip">无前置（可直接启动）</span>`}</div>
          <div class="d-muted" style="margin-top:4px">下游影响模块：</div>
          <div class="chip-wrap">${m.module_blocks.length ? m.module_blocks.map(modChip).join("") : `<span class="d-chip">无下游阻塞</span>`}</div>
        </div>
        <div class="drawer-section">
          <div class="drawer-sec-title"><span>模块内小任务（点击查看详情与当前状态）</span><span class="drawer-sec-count">${m.tasks.length} 项</span></div>
          ${m.tasks.length ? m.tasks.map((t) => `
            <button type="button" class="task-item" data-jump-task="${esc(t.task_id)}">
              <span class="st-dot st-${esc(t.state)}"></span>
              <span class="task-disc">${esc(disciplineZh(t))}</span>
              <span class="task-name">${esc(t.title)}</span>
              <span class="task-status-badge st-${esc(t.state)}">${esc(t.state_zh)}</span>
            </button>
          `).join("") : `<div class="d-muted">该模块暂未拆解任务。</div>`}
        </div>
        ${m.group_ids.length ? `<div class="drawer-section">
          <div class="drawer-sec-title"><span>所属执行组</span><span class="drawer-sec-count">${m.group_ids.length} 组</span></div>
          <div class="chip-wrap">${m.group_ids.map((gid) => {
            const gs = groupStatusZh(m.group_status_map[gid]);
            return `<span class="d-chip">${esc(gid)}${gs ? ` · ${esc(gs)}` : ""}</span>`;
          }).join("")}</div>
        </div>` : ""}
        ${xs.length ? `<div class="drawer-section">
          <div class="drawer-sec-title"><span>关联联调检查点</span><span class="drawer-sec-count">${xs.length} 项</span></div>
          <div class="chip-wrap">${xs.map((x) => `<button type="button" class="d-chip d-chip-btn" data-jump-xintegr="${esc(x.node_id)}">${esc(x.title)}（${esc(x.state_zh)}）</button>`).join("")}</div>
        </div>` : ""}
        ${links.length ? `<div class="drawer-section">
          <div class="drawer-sec-title"><span>跨模块连线明细</span><span class="drawer-sec-count">${links.length} 条</span></div>
          ${links.map(renderLinkCard).join("")}
        </div>` : ""}
        ${arbs.length ? `<div class="drawer-section">
          <div class="drawer-sec-title"><span>仲裁约束</span><span class="drawer-sec-count">${arbs.length} 条</span></div>
          <ul class="d-list">${arbs.map((a) => `<li>${esc(a.constraint || "")}</li>`).join("")}</ul>
        </div>` : ""}
      `;
    } else if (f.type === "task") {
      const t = findTask(f.id);
      if (!t) { state.focus = null; renderDrawer(); return; }
      const mod = t.module_id ? findModule(t.module_id) : null;
      const liveDetail = state.liveTaskCache[t.task_id] || {};
      const liveTask = liveDetail.task || t.live || {};
      const attemptsFailed = Number(liveTask.attempts_failed ?? liveTask.attempts ?? liveTask.attempt ?? 0);
      const attemptEpoch = Number(liveTask.attempt_epoch || 0);
      const lastError = str(liveTask.last_error || liveDetail.last_error || liveDetail.latest_report, "");
      const writeScope = arr(
        (liveTask.writable_paths && liveTask.writable_paths.length ? liveTask.writable_paths : null)
        || (liveDetail.trace && liveDetail.trace.writable_paths && liveDetail.trace.writable_paths.length ? liveDetail.trace.writable_paths : null)
        || liveTask.write_scope
        || liveDetail.write_scope
      );
      const links = state.arch.cross_links.filter((l) => l.from_task === t.task_id || l.to_task === t.task_id);
      const downstreamTasks = state.arch.modules.flatMap((m) => m.tasks)
        .concat(state.arch.unassigned)
        .filter((other) => other.depends_on.includes(t.task_id));

      html = `
        <div class="drawer-head">
          <div class="drawer-head-row">
            <div class="drawer-tags">
              <span class="drawer-kind">小任务详情</span>
              <span class="task-disc">${esc(disciplineZh(t))}</span>
              ${t.priority ? `<span class="d-chip">${esc(priorityZh(t.priority))}</span>` : ""}
            </div>
            <button type="button" class="drawer-close" data-close-drawer="1">关闭 ×</button>
          </div>
          ${mod ? `<button type="button" class="drawer-back-btn" data-jump-module="${esc(mod.module_id)}">← 返回所属模块「${esc(mod.title)}」</button>` : ""}
          <h2 class="drawer-title">${esc(t.title)}</h2>
          <div class="drawer-code-sub">任务编号：${esc(t.task_id)}${t.gdd_ref ? ` · 策划章节：${esc(t.gdd_ref)}` : ""}</div>
        </div>

        <div class="status-hero st-${esc(t.state)}">
          <div class="status-hero-top">
            <span class="st-dot st-${esc(t.state)}"></span>
            <span>当前状态：${esc(t.state_zh)}</span>
          </div>
          <div class="status-hero-desc">${esc(TASK_STATE_EXPLAIN[t.state] || "任务处于当前编排状态。")}</div>
          ${attemptsFailed > 0 || attemptEpoch > 0 ? `<div class="d-muted">失败重试：${attemptsFailed} 次${attemptEpoch > 0 ? ` · 代次 #${attemptEpoch}` : ""}</div>` : ""}
          ${t.skip_waiver ? `<div class="d-note-warn">已通过豁免跳过${t.skip_reason ? `：${esc(t.skip_reason)}` : ""}</div>` : ""}
          ${lastError ? `<div class="d-note-warn">最近异常：${esc(lastError)}</div>` : ""}
        </div>

        <div class="chip-wrap">
          <span class="d-chip">质量档位：${esc(tierZh(t.quality_tier))}${t.descoped ? "（已减重）" : ""}</span>
          ${t.estimate_hours !== null ? `<span class="d-chip">预估工时：${esc(t.estimate_hours)} 小时</span>` : ""}
          ${t.dev_stage ? `<span class="d-chip">${esc(STAGE_ZH[t.dev_stage] || t.dev_stage)}</span>` : ""}
          ${t.group_id ? `<span class="d-chip">执行组：${esc(t.group_id)}${t.group_status ? ` · ${esc(groupStatusZh(t.group_status))}` : ""}</span>` : `<span class="d-chip">暂未归入执行组</span>`}
        </div>

        ${t.rationale ? `<div class="drawer-summary">${esc(t.rationale)}</div>` : ""}

        ${t.blocked_by.length ? `<div class="drawer-section">
          <div class="drawer-sec-title">当前阻塞来源</div>
          <div class="chip-wrap">${t.blocked_by.map(taskChip).join("")}</div>
        </div>` : ""}

        <div class="drawer-section">
          <div class="drawer-sec-title"><span>前置依赖任务</span><span class="drawer-sec-count">${t.depends_on.length} 项</span></div>
          <div class="chip-wrap">${t.depends_on.length ? t.depends_on.map(taskChip).join("") : `<span class="d-chip">无前置依赖</span>`}</div>
        </div>

        ${downstreamTasks.length ? `<div class="drawer-section">
          <div class="drawer-sec-title"><span>下游后续任务</span><span class="drawer-sec-count">${downstreamTasks.length} 项</span></div>
          <div class="chip-wrap">${downstreamTasks.map((dt) => taskChip(dt.task_id)).join("")}</div>
        </div>` : ""}

        ${(t.micro_steps.length || t.substeps.length) ? `<div class="drawer-section">
          <div class="drawer-sec-title"><span>执行微步骤</span><span class="drawer-sec-count">${(t.micro_steps.length ? t.micro_steps : t.substeps).length} 步</span></div>
          <ol class="d-ordered">${(t.micro_steps.length ? t.micro_steps : t.substeps).map((s) => `<li>${esc(s)}</li>`).join("")}</ol>
        </div>` : ""}

        ${t.acceptance_focus.length ? `<div class="drawer-section">
          <div class="drawer-sec-title"><span>验收关注点</span><span class="drawer-sec-count">${t.acceptance_focus.length} 项</span></div>
          <ul class="d-list">${t.acceptance_focus.map((a) => `<li>${esc(a)}</li>`).join("")}</ul>
        </div>` : ""}

        ${writeScope.length ? `<div class="drawer-section">
          <div class="drawer-sec-title">独占写入目录</div>
          <div class="chip-wrap">${writeScope.map((w) => `<span class="d-sym">${esc(w)}</span>`).join("")}</div>
        </div>` : ""}

        ${links.length ? `<div class="drawer-section">
          <div class="drawer-sec-title"><span>涉及的跨模块连线</span><span class="drawer-sec-count">${links.length} 条</span></div>
          ${links.map(renderLinkCard).join("")}
        </div>` : ""}
      `;
    } else if (f.type === "xintegr") {
      const x = findXintegr(f.id);
      if (!x) { state.focus = null; renderDrawer(); return; }
      html = `
        <div class="drawer-head">
          <div class="drawer-head-row">
            <div class="drawer-tags">
              <span class="drawer-kind">跨模块联调检查点</span>
              <span class="task-status-badge st-${esc(x.state)}">${esc(x.state_zh)}</span>
            </div>
            <button type="button" class="drawer-close" data-close-drawer="1">关闭 ×</button>
          </div>
          <h2 class="drawer-title">${esc(x.title)}</h2>
          <div class="drawer-code-sub">节点编号：${esc(x.node_id)} · 触发进度 ${x.done}/${x.total}</div>
        </div>
        ${x.rationale ? `<div class="drawer-summary">${esc(x.rationale)}</div>` : ""}
        <div class="drawer-section">
          <div class="drawer-sec-title">涉及模块</div>
          <div class="chip-wrap">${x.module_ids.length ? x.module_ids.map(modChip).join("") : `<span class="d-muted">暂无关联模块</span>`}</div>
        </div>
        <div class="drawer-section">
          <div class="drawer-sec-title"><span>触发任务</span><span class="drawer-sec-count">${x.trigger_task_ids.length} 项</span></div>
          <div class="chip-wrap">${x.trigger_task_ids.length ? x.trigger_task_ids.map(taskChip).join("") : `<span class="d-muted">无</span>`}</div>
        </div>
        ${x.symbols.length ? `<div class="drawer-section">
          <div class="drawer-sec-title">共享联调信号</div>
          <div class="chip-wrap">${x.symbols.map((s) => `<span class="d-sym">${esc(s)}</span>`).join("")}</div>
        </div>` : ""}
        <div class="drawer-section">
          <div class="drawer-sec-title"><span>联调核验检查项</span><span class="drawer-sec-count">${x.checks.length} 条</span></div>
          ${x.checks.length ? `<ol class="d-ordered">${x.checks.map((c) => `<li>${esc(c)}</li>`).join("")}</ol>` : `<div class="d-muted">暂未列出具体检查项。</div>`}
        </div>
        ${(() => {
          const sr = state.seamReceipts && state.seamReceipts.receipts && state.seamReceipts.receipts[x.node_id] || x.seam_receipt;
          const dg = state.seamReceipts && state.seamReceipts.diagnoses && state.seamReceipts.diagnoses[x.node_id] || x.diagnosis;
          if (!sr && !dg) return "";
          const st = sr ? String(sr.status || sr.verdict || "PENDING").toUpperCase() : "";
          const stLabel = { PASS: "已通过", PASSED: "已通过", FAILED: "未通过", FAIL: "未通过", PENDING: "待核验", SUPERSEDED: "已过期" }[st] || st;
          const recs = sr && Array.isArray(sr.check_records) ? sr.check_records : [];
          const fmtEvidence = (ev) => {
            if (!ev || typeof ev !== "object") return ev ? String(ev) : "";
            const bits = [];
            if (Array.isArray(ev.pending) && ev.pending.length) bits.push(`待合流符号(${ev.pending.length})：${ev.pending.slice(0, 6).join("、")}${ev.pending.length > 6 ? "…" : ""}`);
            if (Array.isArray(ev.missing_symbols) && ev.missing_symbols.length) bits.push(`缺失符号：${ev.missing_symbols.slice(0, 6).join("、")}`);
            if (Array.isArray(ev.missing_files) && ev.missing_files.length) bits.push(`缺失文件：${ev.missing_files.slice(0, 4).join("、")}`);
            if (Array.isArray(ev.failed_checks) && ev.failed_checks.length) bits.push(`失败项：${ev.failed_checks.slice(0, 4).join("；")}`);
            if (ev.reason) bits.push(String(ev.reason));
            if (ev.summary) bits.push(String(ev.summary));
            return bits.join(" · ");
          };
          const soloPassed = dg && Array.isArray(dg.solo_passed_tasks) ? dg.solo_passed_tasks : [];
          const culprits = dg && Array.isArray(dg.culprit_tasks) ? dg.culprit_tasks : [];
          const suspects = dg && Array.isArray(dg.suspect_tasks) ? dg.suspect_tasks : [];
          const impactedReqs = Array.from(new Set([
            ...culprits,
            ...suspects,
            ...x.trigger_task_ids,
          ].filter((id) => /^(SYS|NAR|ART|AUD)-/i.test(String(id)))));
          const exportReqs = impactedReqs.length ? impactedReqs : x.trigger_task_ids;
          return `
            <div class="drawer-section">
              <div class="drawer-sec-title"><span>接缝回执（真实执行证据）</span>${st ? `<span class="d-chip">${esc(stLabel)}</span>` : ""}</div>
              ${sr && sr.head_tree_sha256 ? `<div class="drawer-code-sub">树摘要：${esc(String(sr.head_tree_sha256).slice(0, 16))}…</div>` : ""}
              ${sr && sr.seam_runner_code_digest ? `<div class="drawer-code-sub">执行器摘要：${esc(String(sr.seam_runner_code_digest).slice(0, 16))}…</div>` : ""}
              ${recs.length ? `<ol class="d-ordered">${recs.map((r) => {
                const evText = fmtEvidence(r.evidence);
                return `<li><strong>${esc(r.check_id || "")}</strong> · ${esc(r.result || "")} (${esc(r.run_mode || "")})${r.detail ? `<div class="d-muted">${esc(r.detail)}</div>` : ""}${evText ? `<div class="d-muted">${esc(evText)}</div>` : ""}</li>`;
              }).join("")}</ol>` : ""}
            </div>
            ${dg ? `<div class="drawer-section">
              <div class="drawer-sec-title"><span>故障归因诊断</span><span class="d-chip">${esc(dg.attribution_confidence || "LOW")}</span>${dg.failure_category ? `<span class="d-chip">${esc(dg.failure_category)}</span>` : ""}</div>
              <div class="drawer-summary">${esc(dg.reason || "")}</div>
              ${culprits.length ? `<div class="d-muted">高置信责任任务：</div><div class="chip-wrap">${culprits.map(taskChip).join("")}</div>` : ""}
              ${suspects.length ? `<div class="d-muted">疑似受影响集合：</div><div class="chip-wrap">${suspects.map(taskChip).join("")}</div>` : ""}
              ${soloPassed.length ? `<div class="d-muted">仅单测通过（不替集成免责）：</div><div class="chip-wrap">${soloPassed.map(taskChip).join("")}</div>` : ""}
              ${Array.isArray(dg.seam_pair) && dg.seam_pair.length ? `<div class="drawer-code-sub">接缝组合：${esc(dg.seam_pair.join(" × "))}</div>` : ""}
              ${(st === "FAILED" || st === "FAIL") ? `<div class="chip-wrap" style="margin-top:8px"><button type="button" class="tb-btn gold-outline" id="btn-export-crv2" data-cp="${esc(x.node_id)}" data-reqs="${esc(exportReqs.join(","))}">导出 change_request/v2</button><span id="crv2-export-status" class="d-muted"></span></div>` : ""}
            </div>` : ""}
          `;
        })()}
      `;
    } else if (f.type === "edge") {
      const agg = findEdge(f.id);
      if (!agg) { state.focus = null; renderDrawer(); return; }
      html = `
        <div class="drawer-head">
          <div class="drawer-head-row">
            <div class="drawer-tags">
              <span class="drawer-kind">跨模块关联</span>
              <span class="d-chip">${esc(agg.status_zh)}</span>
              <span class="d-chip">${agg.hard ? "硬约束" : "软关联"}</span>
            </div>
            <button type="button" class="drawer-close" data-close-drawer="1">关闭 ×</button>
          </div>
          <div class="d-link-route" style="margin-top:4px">${modChip(agg.from_module)} <span style="color:var(--gold)">→</span> ${modChip(agg.to_module)}</div>
          <div class="drawer-code-sub">关联类型：${esc(agg.label_zh)}</div>
        </div>
        ${agg.symbols.length ? `<div class="drawer-section">
          <div class="drawer-sec-title">共享契约信号</div>
          <div class="chip-wrap">${agg.symbols.map((s) => `<span class="d-sym">${esc(s)}</span>`).join("")}</div>
        </div>` : ""}
        <div class="drawer-section">
          <div class="drawer-sec-title"><span>包含的详细链路</span><span class="drawer-sec-count">${agg.links.length} 条</span></div>
          ${agg.links.map(renderLinkCard).join("")}
        </div>
      `;
    } else {
      // 架构概览
      const a = state.arch;
      html = `
        <div class="drawer-head">
          <div class="drawer-head-row">
            <div class="drawer-tags">
              <span class="drawer-kind">架构概览</span>
              <span class="d-chip">${esc(a.source_zh)}</span>
            </div>
            <button type="button" class="drawer-close" data-close-drawer="1">关闭 ×</button>
          </div>
          <h2 class="drawer-title">模块拆解策略与快速导航</h2>
        </div>
        ${a.strategy_summary ? `<div class="drawer-summary">${esc(a.strategy_summary)}</div>` : ""}
        ${a.fallback_reason ? `<div class="d-note-warn">规划回退说明：${esc(a.fallback_reason)}</div>` : ""}
        ${a.pilot ? `<div class="drawer-section">
          <div class="drawer-sec-title"><span>R-02 垂直切片闸门</span><span class="d-chip">${a.pilot.gate_passed ? "已通过 · 扩面解锁" : a.pilot.gate_active ? "待切片通过" : "已关闭"}</span></div>
          <div class="d-muted">试点模块：${esc((a.pilot.pilot_module_ids || []).join("、") || "—")} · 试点组：${esc((a.pilot.pilot_group_ids || []).join("、") || "—")}</div>
          ${a.pilot.reason ? `<div class="d-muted">${esc(a.pilot.reason)}</div>` : ""}
        </div>` : ""}
        ${a.proposals && a.proposals.length ? `<div class="drawer-section">
          <div class="drawer-sec-title"><span>减重提案状态</span><span class="drawer-sec-count">${a.proposals.length} 条</span></div>
          <ul class="d-list">${a.proposals.map((p) => `<li><strong>${esc(p.proposal_id || "")}</strong> · ${esc(PROPOSAL_STATUS_ZH[p.status] || p.status || "")}（${arr(p.changes).length} 项变更）${p.rationale ? ` — ${esc(p.rationale)}` : ""}</li>`).join("")}</ul>
        </div>` : ""}
        ${a.risks.length ? `<div class="drawer-section">
          <div class="drawer-sec-title"><span>规划风险与缓解措施</span><span class="drawer-sec-count">${a.risks.length} 条</span></div>
          <ul class="d-list">${a.risks.map((r) => `<li>${esc(r)}</li>`).join("")}</ul>
        </div>` : ""}
        <div class="drawer-section">
          <div class="drawer-sec-title"><span>全部模块快速定位</span><span class="drawer-sec-count">${a.modules.length} 个</span></div>
          <div class="chip-wrap">${a.modules.map((m) => modChip(m.module_id)).join("")}</div>
        </div>
        <div class="drawer-section">
          <div class="drawer-sec-title">画布操作指南</div>
          <ul class="d-list">
            <li>按住任意模块卡片拖动，可自由调整模块位置，所有连线会实时规整重排。</li>
            <li>直接滚动鼠标滚轮可围绕光标位置放大或缩小；按住画布空白处可平移视野。</li>
            <li>点击模块卡片或卡片内的任意小任务，右侧即刻展示完整介绍与当前实时状态。</li>
            <li>顶部可按「硬依赖 / 接口契约 / 仲裁约束 / 仅看选中」过滤连线，让复杂依赖一目了然。</li>
          </ul>
        </div>
      `;
    }

    els.drawerBody.innerHTML = html;
    const exportBtn = document.getElementById("btn-export-crv2");
    if (exportBtn) {
      exportBtn.addEventListener("click", async () => {
        const cp = exportBtn.getAttribute("data-cp") || "";
        const reqs = (exportBtn.getAttribute("data-reqs") || "").split(",").map((s) => s.trim()).filter(Boolean);
        const statusEl = document.getElementById("crv2-export-status");
        exportBtn.disabled = true;
        exportBtn.textContent = "导出中…";
        try {
          const r = await fetch(`${API_BASE}/api/projects/${encodeURIComponent(state.projectId)}/change-requests/v2`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              trigger_source: "verification_escalation",
              impacted_req_ids: reqs,
              problem_statement: `接缝检查点 ${cp} 回执失败，需人工/L1 审阅能力边界。`,
              requested_delta: `请审阅 ${cp} 失败证据并决定最小修订方案。`,
            }),
          });
          const data = await r.json().catch(() => ({}));
          if (r.ok && data.change_request) {
            const crObj = data.change_request;
            exportBtn.textContent = `已导出 ${crObj.request_id || "change_request/v2"}`;
            if (statusEl) {
              statusEl.innerHTML = `<button type="button" class="d-chip d-chip-btn" id="btn-copy-crv2">复制 JSON</button>`;
              const copyBtn = document.getElementById("btn-copy-crv2");
              if (copyBtn) {
                copyBtn.addEventListener("click", () => {
                  navigator.clipboard?.writeText(JSON.stringify(crObj, null, 2)).then(() => {
                    copyBtn.textContent = "已复制 ✓";
                  }).catch(() => {});
                });
              }
            }
          } else {
            exportBtn.disabled = false;
            exportBtn.textContent = "重试导出 change_request/v2";
            if (statusEl) statusEl.textContent = data.message || `导出失败 (HTTP ${r.status})`;
          }
        } catch (err) {
          exportBtn.disabled = false;
          exportBtn.textContent = "重试导出 change_request/v2";
          if (statusEl) statusEl.textContent = err && err.message ? err.message : "网络错误";
        }
      });
    }
    els.drawer.classList.add("is-open");
    els.drawer.setAttribute("aria-hidden", "false");
  }

  async function fetchLiveTaskDetail(tid) {
    if (!state.projectId || !tid || state.liveTaskCache[tid]) return;
    try {
      const resp = await fetch(`${API_BASE}/api/projects/${encodeURIComponent(state.projectId)}/tasks/${encodeURIComponent(tid)}`);
      if (!resp.ok) return;
      const data = await resp.json();
      state.liveTaskCache[tid] = data;
      if (state.focus && state.focus.type === "task" && state.focus.id === tid) {
        renderDrawer();
      }
    } catch {
      // ignore optional detail enrichment failure
    }
  }

  function setFocus(nextFocus) {
    state.focus = nextFocus;
    if (state.workflowModel && renderUnifiedStandaloneCanvas()) {
      renderDrawer();
    } else {
      renderCanvas();
      renderDrawer();
    }
    if (nextFocus && nextFocus.type === "task" && nextFocus.id) {
      void fetchLiveTaskDetail(nextFocus.id);
    }
  }

  // ==================== 数据加载 ====================
  async function loadProjectList() {
    const resp = await fetch(`${API_BASE}/api/projects`);
    if (!resp.ok) throw new Error(`加载项目列表失败（HTTP ${resp.status}）`);
    const raw = await resp.json();
    const list = Array.isArray(raw) ? raw : arr(raw.projects);
    state.projects = list;
    els.projectSelect.replaceChildren(...list.map((p) => {
      const pid = typeof p === "string" ? p : str(p.project_id);
      const name = typeof p === "string" ? p : str(p.project_name || p.title || pid);
      const opt = new Option(name, pid);
      opt.title = `项目标识：${pid}`;
      return opt;
    }));
    const urlPid = new URLSearchParams(window.location.search).get("project") || "";
    const pids = list.map((p) => (typeof p === "string" ? p : str(p.project_id)));
    if (urlPid && pids.includes(urlPid)) state.projectId = urlPid;
    else if (state.projectId && pids.includes(state.projectId)) { /* keep */ }
    else state.projectId = pids[0] || "";
    if (state.projectId) els.projectSelect.value = state.projectId;
  }

  function showEmpty(title, desc, showRetry) {
    els.emptyState.innerHTML = `<div class="empty-card">
      <h2>${esc(title)}</h2>
      <p>${esc(desc)}</p>
      ${showRetry ? `<button type="button" class="tb-btn gold-outline" id="btn-empty-retry">重新加载</button>` : ""}
    </div>`;
    els.emptyState.classList.remove("hidden");
    const btn = document.getElementById("btn-empty-retry");
    if (btn) btn.addEventListener("click", () => void loadProject(state.projectId, true));
  }

  async function loadProject(pid, preserveView) {
    if (!pid) {
      state.arch = null;
      els.subtitle.textContent = "暂无已加载项目";
      renderCanvas();
      showEmpty("当前没有可展示的项目", "请先在编排工程台中加载项目交接包，然后打开架构关系画布。", false);
      return;
    }
    state.projectId = pid;
    state.liveTaskCache = {};
    if (!preserveView) {
      state.customPos = loadSavedPos(pid);
      state.focus = null;
      state.hasFitted = false;
    }

    // 同步地址栏参数，便于刷新或分享
    try {
      const u = new URL(window.location.href);
      u.searchParams.set("project", pid);
      window.history.replaceState(null, "", u.toString());
    } catch { /* ignore */ }

    els.subtitle.textContent = "正在同步架构与实时状态…";
    try {
      const l3Url = API_BASE === "/orchestrator"
        ? `/execution/api/projects/${encodeURIComponent(pid)}/execution`
        : "";
      const [topoResp, sessResp, seamResp] = await Promise.all([
        fetch(`${API_BASE}/api/projects/${encodeURIComponent(pid)}/topology`),
        fetch(`${API_BASE}/api/projects/${encodeURIComponent(pid)}/session`).catch(() => null),
        fetch(`${API_BASE}/api/projects/${encodeURIComponent(pid)}/seam-receipts`).catch(() => null),
      ]);
      if (state.projectId !== pid) return;
      if (!topoResp.ok) throw new Error(`获取项目拓扑失败（HTTP ${topoResp.status}）`);
      state.topology = await topoResp.json();
      if (state.projectId !== pid) return;
      if (sessResp && sessResp.ok) {
        const sr = await sessResp.json();
        state.session = sr.session || sr;
      } else {
        state.session = null;
      }
      if (seamResp && seamResp.ok) {
        state.seamReceipts = await seamResp.json().catch(() => null);
      } else {
        state.seamReceipts = null;
      }
      if (l3SnapshotPid !== pid) {
        state.l3Snapshot = null;
        l3SnapshotPid = pid;
      }

      const displayName = str(
        (state.topology && state.topology.project_name) ||
        (state.session && state.session.project_name) ||
        pid
      );
      els.projectSelect.title = `当前项目标识：${pid}`;
      document.title = `${displayName} · 制作工作流全屏画布`;
      state.arch = normalizeArchPayload(state.topology, state.session);
      if (typeof window !== "undefined" && window.WorkflowDag && state.topology && state.topology.workflow_dag) {
        state.workflowModel = window.WorkflowDag.buildWorkflowModel(state.topology, state.session, state.l3Snapshot);
      } else {
        state.workflowModel = null;
      }
      if (!state.arch && !state.workflowModel) {
        const plan = state.topology && state.topology.planning ? state.topology.planning : {};
        els.subtitle.textContent = `${displayName} · 架构方案尚未就绪`;
        els.sourcePill.classList.add("hidden");
        els.banner.classList.add("hidden");
        renderCanvas();
        renderDrawer();
        showEmpty(
          plan.status === "planning" ? "智能架构师正在规划模块…" : "该项目尚未生成模块化架构视图",
          plan.error || "请在编排工作台确认项目已完成架构拆解后刷新本页。",
          true
        );
        if (plan.status === "planning" || plan.planning) {
          scheduleArchPlanPoll(pid);
        } else {
          stopArchPlanPoll();
        }
        connectArchSse(pid);
        return;
      }
      stopArchPlanPoll();
      connectArchSse(pid);

      els.emptyState.classList.add("hidden");
      const spec = (state.arch && state.arch.spec_version) || (state.session && state.session.spec_version) || "";
      const modCount = state.arch ? state.arch.modules.length : ((state.workflowModel && state.workflowModel.counts && state.workflowModel.counts.modules_total) || 0);
      const taskCount = state.arch ? state.arch.stats.tasks_total : ((state.workflowModel && state.workflowModel.live_counts && state.workflowModel.live_counts.total_tasks) || 0);
      els.subtitle.textContent = `${displayName}${spec ? ` · ${spec}` : ""} · ${modCount} 模块 · ${taskCount} 任务`;
      if (state.arch) {
        els.sourcePill.textContent = state.arch.source_zh;
        els.sourcePill.classList.remove("hidden");
      } else {
        els.sourcePill.classList.add("hidden");
      }

      if (state.arch && state.arch.readonly) {
        els.banner.textContent = "提示：当前展示的是旧项目只读回填架构视图，仅用于关系诊断，不影响底层执行计划。";
        els.banner.classList.remove("hidden");
      } else {
        els.banner.classList.add("hidden");
      }

      if (state.workflowModel && renderUnifiedStandaloneCanvas()) {
        renderDrawer();
      } else {
        renderCanvas();
        renderDrawer();
      }

      // 异步补充 L3 执行态徽章，不阻塞首屏架构画布渲染
      if (l3Url) {
        const reqSeq = ++l3FetchSeq;
        fetch(l3Url)
          .then((resp) => (resp && resp.ok ? resp.json() : null))
          .then((l3Snap) => {
            if (reqSeq !== l3FetchSeq || state.projectId !== pid || !l3Snap) return;
            state.l3Snapshot = l3Snap;
            l3SnapshotPid = pid;
            if (typeof window !== "undefined" && window.WorkflowDag && state.topology && state.topology.workflow_dag) {
              state.workflowModel = window.WorkflowDag.buildWorkflowModel(state.topology, state.session, state.l3Snapshot);
            }
            const nextModCount = state.arch ? state.arch.modules.length : ((state.workflowModel && state.workflowModel.counts && state.workflowModel.counts.modules_total) || 0);
            const nextTaskCount = state.arch ? state.arch.stats.tasks_total : ((state.workflowModel && state.workflowModel.live_counts && state.workflowModel.live_counts.total_tasks) || 0);
            els.subtitle.textContent = `${displayName}${spec ? ` · ${spec}` : ""} · ${nextModCount} 模块 · ${nextTaskCount} 任务`;
            if (state.workflowModel && renderUnifiedStandaloneCanvas()) {
              renderDrawer();
            } else {
              renderCanvas();
              renderDrawer();
            }
          })
          .catch(() => { /* ignore background L3 enrichment failure */ });
      }
    } catch (err) {
      els.subtitle.textContent = "加载失败";
      showEmpty("架构数据加载失败", err && err.message ? err.message : String(err), true);
    }
  }

  function renderUnifiedStandaloneCanvas() {
    if (!state.workflowModel || typeof window === "undefined" || !window.WorkflowDag) return false;
    const WFD = window.WorkflowDag;
    let host = document.getElementById("arch-unified-host");
    if (!host) {
      host = document.createElement("div");
      host.id = "arch-unified-host";
      host.className = "arch-unified-host";
      els.viewport.appendChild(host);
    }
    els.viewport.classList.add("is-unified-mode");
    if (els.app) els.app.classList.add("is-unified-mode");
    const prevVp = host.querySelector("[data-wf-viewport]");
    const keepScroll = prevVp ? { left: prevVp.scrollLeft, top: prevVp.scrollTop } : null;
    state.wfUi.focus = state.focus
      ? (state.focus.type === "task"
        ? { type: "task", id: state.focus.id }
        : { type: "node", id: state.focus.id })
      : null;
    host.innerHTML = WFD.renderWorkflowDagHtml(state.workflowModel, state.wfUi);
    const applyZ = () => {
      const world = host.querySelector("[data-wf-world]");
      const sizer = host.querySelector("[data-wf-sizer]");
      if (!world) return;
      const w = Number(world.getAttribute("data-world-w")) || 0;
      const h = Number(world.getAttribute("data-world-h")) || 0;
      const z = clamp(Number(state.wfUi.zoom) || 1, WFD.LAYOUT.zoomMin, WFD.LAYOUT.zoomMax);
      world.style.transform = `scale(${z})`;
      if (sizer) {
        sizer.style.width = `${Math.round(w * z)}px`;
        sizer.style.height = `${Math.round(h * z)}px`;
      }
      const lbl = host.querySelector("[data-wf-zoom-label]");
      if (lbl) lbl.textContent = `${Math.round(z * 100)}%`;
      if (els.zoomVal) els.zoomVal.textContent = `${Math.round(z * 100)}%`;
    };
    const computeFit = () => {
      const vp = host.querySelector("[data-wf-viewport]");
      const world = host.querySelector("[data-wf-world]");
      if (!vp || !world) return 1;
      const w = Number(world.getAttribute("data-world-w")) || 0;
      const avail = vp.clientWidth - 24;
      if (!w || avail <= 120) return 1;
      return clamp(Math.min(1, avail / w), WFD.LAYOUT.zoomMin, 1);
    };
    if (state.wfUi.autoFit) {
      state.wfUi.zoom = computeFit();
    }
    applyZ();
    if (keepScroll) {
      const vp = host.querySelector("[data-wf-viewport]");
      if (vp) {
        vp.scrollLeft = keepScroll.left;
        vp.scrollTop = keepScroll.top;
      }
    }
    const rootEl = host.querySelector("[data-wf-root]");
    if (rootEl) {
      rootEl.addEventListener("click", (ev) => {
        const t = ev.target;
        if (!t || typeof t.closest !== "function") return;
        if (t.closest("[data-wf-toggle-stations]")) {
          state.wfUi.stationsCollapsed = !state.wfUi.stationsCollapsed;
          renderUnifiedStandaloneCanvas();
          return;
        }
        const fBtn = t.closest("[data-wf-filter]");
        if (fBtn) {
          state.wfUi.statusFilter = fBtn.getAttribute("data-wf-filter") || "all";
          renderUnifiedStandaloneCanvas();
          return;
        }
        if (t.closest("[data-wf-toggle-fine]")) {
          state.wfUi.showFineXintegr = !state.wfUi.showFineXintegr;
          renderUnifiedStandaloneCanvas();
          return;
        }
        if (t.closest("[data-wf-toggle-soft]")) {
          state.wfUi.showCombineEdges = state.wfUi.showCombineEdges === false;
          renderUnifiedStandaloneCanvas();
          return;
        }
        if (t.closest("[data-wf-clear-focus]")) {
          state.focus = null;
          renderUnifiedStandaloneCanvas();
          renderDrawer();
          return;
        }
        const zBtn = t.closest("[data-wf-zoom]");
        if (zBtn) {
          const act = zBtn.getAttribute("data-wf-zoom");
          if (act === "in") { state.wfUi.autoFit = false; state.wfUi.zoom = clamp(state.wfUi.zoom * 1.15, WFD.LAYOUT.zoomMin, WFD.LAYOUT.zoomMax); applyZ(); }
          else if (act === "out") { state.wfUi.autoFit = false; state.wfUi.zoom = clamp(state.wfUi.zoom / 1.15, WFD.LAYOUT.zoomMin, WFD.LAYOUT.zoomMax); applyZ(); }
          else if (act === "fit") { state.wfUi.autoFit = true; state.wfUi.zoom = computeFit(); applyZ(); }
          return;
        }
        if (t.closest("[data-wf-toggle-all-tasks]")) {
          const modIds = (state.workflowModel.nodes || []).filter((n) => n.node_type === "module").map((n) => n.id);
          const anyExp = modIds.some((id) => !state.wfUi.collapsed[id]);
          modIds.forEach((id) => { state.wfUi.collapsed[id] = anyExp; });
          renderUnifiedStandaloneCanvas();
          return;
        }
        const colBtn = t.closest("[data-wf-collapse]");
        if (colBtn) {
          ev.stopPropagation();
          const mid = colBtn.getAttribute("data-wf-collapse");
          state.wfUi.collapsed[mid] = !state.wfUi.collapsed[mid];
          renderUnifiedStandaloneCanvas();
          return;
        }
        const expBtn = t.closest("[data-wf-expand-tasks]");
        if (expBtn) {
          ev.stopPropagation();
          const mid = expBtn.getAttribute("data-wf-expand-tasks");
          state.wfUi.expandedLists[mid] = !state.wfUi.expandedLists[mid];
          renderUnifiedStandaloneCanvas();
          return;
        }
        const jumpNodeBtn = t.closest("[data-wf-jump-node]");
        if (jumpNodeBtn) {
          ev.stopPropagation();
          const nid = jumpNodeBtn.getAttribute("data-wf-jump-node");
          if (nid) {
            const obj = state.workflowModel.nodeById && state.workflowModel.nodeById.get(nid);
            const ntype = obj && (obj.node_type || obj.kind);
            if (ntype === "module") state.focus = { type: "module", id: nid };
            else if (ntype === "xintegr") state.focus = { type: "xintegr", id: nid };
            else {
              const tid = (obj && obj.task_id) || nid;
              state.focus = { type: "task", id: tid };
              void fetchLiveTaskDetail(tid);
            }
            renderUnifiedStandaloneCanvas();
            renderDrawer();
          }
          return;
        }
        const jumpBtn = t.closest("[data-wf-jump-task]");
        if (jumpBtn) {
          const tid = jumpBtn.getAttribute("data-wf-jump-task");
          const nid = (state.workflowModel.taskToNodeId && state.workflowModel.taskToNodeId.get(tid)) || tid;
          if (state.wfUi.collapsed[nid]) state.wfUi.collapsed[nid] = false;
          state.focus = { type: "task", id: tid };
          renderUnifiedStandaloneCanvas();
          renderDrawer();
          void fetchLiveTaskDetail(tid);
          return;
        }
        const taskBtn = t.closest("[data-wf-task]");
        if (taskBtn) {
          ev.stopPropagation();
          const tid = taskBtn.getAttribute("data-wf-task");
          const same = state.focus && state.focus.type === "task" && state.focus.id === tid;
          state.focus = same ? null : { type: "task", id: tid };
          renderUnifiedStandaloneCanvas();
          renderDrawer();
          if (!same) void fetchLiveTaskDetail(tid);
          return;
        }
        const nodeEl = t.closest("[data-wf-node]");
        if (nodeEl) {
          const nid = nodeEl.getAttribute("data-wf-node");
          const ntype = nodeEl.getAttribute("data-wf-type");
          const same = state.focus && state.focus.id === nid;
          if (same) {
            state.focus = null;
          } else if (ntype === "module") {
            state.focus = { type: "module", id: nid };
          } else if (ntype === "xintegr") {
            state.focus = { type: "xintegr", id: nid };
          } else {
            const obj = state.workflowModel.nodeById && state.workflowModel.nodeById.get(nid);
            const tid = (obj && obj.task_id) || nid;
            state.focus = { type: "task", id: tid };
            void fetchLiveTaskDetail(tid);
          }
          renderUnifiedStandaloneCanvas();
          renderDrawer();
          return;
        }
      });
    }
    return true;
  }

  // ==================== 交互：拖拽模块 / 平移画布 / 光标缩放 / 点击选中 ====================
  let dragState = null; // { mode: "pan"|"card", pointerId, startX, startY, origPanX, origPanY, cardId, origX, origY, moved, cardEl, rafId }

  els.viewport.addEventListener("pointerdown", (ev) => {
    if (ev.button !== 0) return;
    // 忽略 HUD、按钮、收起按钮上的按下
    if (ev.target.closest(".hud-bottom-left, .hud-stats, .mod-collapse-btn, .arch-empty-state")) return;

    const cardEl = ev.target.closest("[data-drag-id]");
    if (cardEl && !ev.target.closest(".task-item")) {
      const cardId = cardEl.getAttribute("data-drag-id");
      const rect = state.layout && state.layout.nodeRects.get(cardId);
      if (!rect) return;
      dragState = {
        mode: "card",
        pointerId: ev.pointerId,
        startX: ev.clientX,
        startY: ev.clientY,
        cardId,
        origX: rect.x,
        origY: rect.y,
        moved: false,
        captured: false,
        cardEl,
        rafId: 0,
      };
      return;
    }

    // 在空白处或连线上按下 → 准备平移画布
    if (!ev.target.closest(".task-item")) {
      dragState = {
        mode: "pan",
        pointerId: ev.pointerId,
        startX: ev.clientX,
        startY: ev.clientY,
        origPanX: state.panX,
        origPanY: state.panY,
        moved: false,
        captured: false,
      };
    }
  });

  els.viewport.addEventListener("pointermove", (ev) => {
    if (!dragState || dragState.pointerId !== ev.pointerId) return;
    const dx = ev.clientX - dragState.startX;
    const dy = ev.clientY - dragState.startY;
    if (!dragState.moved && Math.hypot(dx, dy) > 5) {
      dragState.moved = true;
      if (!dragState.captured) {
        dragState.captured = true;
        try { els.viewport.setPointerCapture(ev.pointerId); } catch { /* ignore */ }
      }
      if (dragState.mode === "pan") els.viewport.classList.add("is-panning");
      else if (dragState.cardEl) dragState.cardEl.classList.add("is-dragging");
    }
    if (!dragState.moved) return;

    if (dragState.mode === "pan") {
      state.panX = dragState.origPanX + dx;
      state.panY = dragState.origPanY + dy;
      applyWorldTransform();
    } else if (dragState.mode === "card") {
      const rect = state.layout && state.layout.nodeRects.get(dragState.cardId);
      if (!rect) return;
      rect.x = round1(dragState.origX + dx / state.zoom);
      rect.y = round1(dragState.origY + dy / state.zoom);
      dragState.cardEl.style.left = `${rect.x}px`;
      dragState.cardEl.style.top = `${rect.y}px`;
      if (!dragState.rafId) {
        dragState.rafId = window.requestAnimationFrame(() => {
          if (dragState) dragState.rafId = 0;
          renderEdgesOnly();
        });
      }
    }
  });

  function finishDrag(ev) {
    if (!dragState || (ev && dragState.pointerId !== ev.pointerId)) return;
    const ds = dragState;
    dragState = null;
    if (ds.rafId) window.cancelAnimationFrame(ds.rafId);
    try { els.viewport.releasePointerCapture(ds.pointerId); } catch { /* ignore */ }
    els.viewport.classList.remove("is-panning");
    if (ds.cardEl) ds.cardEl.classList.remove("is-dragging");

    if (ds.moved && ds.mode === "card") {
      const rect = state.layout && state.layout.nodeRects.get(ds.cardId);
      if (rect) {
        state.customPos[ds.cardId] = { x: rect.x, y: rect.y };
        savePos(state.projectId, state.customPos);
        renderEdgesOnly();
      }
      // 阻止紧随其后的 click 误打开抽屉
      els.viewport.__suppressClickUntil = Date.now() + 120;
    }
  }
  els.viewport.addEventListener("pointerup", finishDrag);
  els.viewport.addEventListener("pointercancel", finishDrag);

  // 直接滚轮缩放（围绕光标位置）
  els.viewport.addEventListener("wheel", (ev) => {
    ev.preventDefault();
    const factor = ev.deltaY < 0 ? 1.12 : 1 / 1.12;
    zoomAt(factor, ev.clientX, ev.clientY);
  }, { passive: false });

  // 悬停高亮连线
  els.viewport.addEventListener("pointerover", (ev) => {
    if (dragState && dragState.moved) return;
    const edgeEl = ev.target.closest("[data-edge-id]");
    const modEl = ev.target.closest("[data-module-id]");
    els.edgesSvg.querySelectorAll(".edge-group.is-hover").forEach((g) => g.classList.remove("is-hover"));
    if (edgeEl) {
      edgeEl.classList.add("is-hover");
    } else if (modEl) {
      const mid = modEl.getAttribute("data-module-id");
      els.edgesSvg.querySelectorAll(`.edge-group[data-from="${mid}"], .edge-group[data-to="${mid}"], .edge-group[data-xedge-from="${mid}"]`)
        .forEach((g) => g.classList.add("is-hover"));
    }
  });
  els.viewport.addEventListener("pointerleave", () => {
    els.edgesSvg.querySelectorAll(".edge-group.is-hover").forEach((g) => g.classList.remove("is-hover"));
  });

  // 画布内点击交互
  els.viewport.addEventListener("click", (ev) => {
    if (Date.now() < (els.viewport.__suppressClickUntil || 0)) return;
    if (ev.target.closest(".hud-bottom-left, .hud-stats, .arch-empty-state")) return;

    const colBtn = ev.target.closest("[data-collapse-mod]");
    if (colBtn) {
      ev.stopPropagation();
      const mid = colBtn.getAttribute("data-collapse-mod");
      state.collapsed[mid] = !state.collapsed[mid];
      renderCanvas();
      return;
    }

    const taskEl = ev.target.closest("[data-task-id]");
    if (taskEl) {
      ev.stopPropagation();
      setFocus({ type: "task", id: taskEl.getAttribute("data-task-id") });
      return;
    }

    const xEl = ev.target.closest("[data-xintegr-id]");
    if (xEl) {
      ev.stopPropagation();
      setFocus({ type: "xintegr", id: xEl.getAttribute("data-xintegr-id") });
      return;
    }

    const modEl = ev.target.closest("[data-module-id]");
    if (modEl) {
      ev.stopPropagation();
      const mid = modEl.getAttribute("data-module-id");
      const same = state.focus && state.focus.type === "module" && state.focus.id === mid;
      setFocus(same ? null : { type: "module", id: mid });
      return;
    }

    const edgeEl = ev.target.closest("[data-edge-id]");
    if (edgeEl) {
      ev.stopPropagation();
      setFocus({ type: "edge", id: edgeEl.getAttribute("data-edge-id") });
      return;
    }

    // 点空白画布关闭抽屉并取消聚焦
    if (state.focus) setFocus(null);
  });

  // 抽屉内点击跳转
  els.drawerBody.addEventListener("click", (ev) => {
    if (ev.target.closest("[data-close-drawer]")) {
      setFocus(null);
      return;
    }
    const jm = ev.target.closest("[data-jump-module]");
    if (jm) {
      const mid = jm.getAttribute("data-jump-module");
      setFocus({ type: "module", id: mid });
      return;
    }
    const jt = ev.target.closest("[data-jump-task]");
    if (jt) {
      setFocus({ type: "task", id: jt.getAttribute("data-jump-task") });
      return;
    }
    const jx = ev.target.closest("[data-jump-xintegr]");
    if (jx) {
      setFocus({ type: "xintegr", id: jx.getAttribute("data-jump-xintegr") });
      return;
    }
  });

  // 顶部与 HUD 按钮绑定
  document.getElementById("arch-edge-filters").addEventListener("click", (ev) => {
    const btn = ev.target.closest("[data-filter]");
    if (!btn) return;
    state.edgeFilter = btn.getAttribute("data-filter");
    document.querySelectorAll("#arch-edge-filters .seg-item").forEach((b) => {
      b.classList.toggle("active", b === btn);
    });
    renderEdgesOnly();
  });

  els.btnToggleLabels.addEventListener("click", () => {
    state.showLabels = !state.showLabels;
    els.btnToggleLabels.classList.toggle("active", state.showLabels);
    els.btnToggleLabels.setAttribute("aria-pressed", String(state.showLabels));
    els.app.classList.toggle("show-edge-labels", state.showLabels);
  });

  els.btnToggleXintegr.addEventListener("click", () => {
    state.showXintegr = !state.showXintegr;
    els.btnToggleXintegr.classList.toggle("active", state.showXintegr);
    els.btnToggleXintegr.setAttribute("aria-pressed", String(state.showXintegr));
    renderCanvas();
  });

  document.getElementById("btn-reset-layout").addEventListener("click", () => {
    state.customPos = {};
    savePos(state.projectId, {});
    state.hasFitted = false;
    renderCanvas();
  });

  document.getElementById("btn-fit-view").addEventListener("click", () => {
    if (state.workflowModel && els.viewport.classList.contains("is-unified-mode")) {
      state.wfUi.autoFit = true;
      renderUnifiedStandaloneCanvas();
      return;
    }
    fitToView();
  });
  document.getElementById("btn-hud-fit").addEventListener("click", fitToView);
  document.getElementById("btn-zoom-in").addEventListener("click", () => zoomAt(1.18));
  document.getElementById("btn-zoom-out").addEventListener("click", () => zoomAt(1 / 1.18));
  els.zoomVal.addEventListener("click", () => {
    if (!state.layout) return;
    const vw = els.viewport.clientWidth || 1200;
    const vh = els.viewport.clientHeight || 720;
    const b = state.layout.bounds;
    state.zoom = 1;
    state.panX = (vw - b.width) / 2 - b.minX;
    state.panY = (vh - b.height) / 2 - b.minY;
    applyWorldTransform();
  });

  els.btnToggleAllTasks.addEventListener("click", () => {
    if (!state.arch) return;
    const anyExpanded = state.arch.modules.some((m) => !state.collapsed[m.module_id]);
    state.arch.modules.forEach((m) => { state.collapsed[m.module_id] = anyExpanded; });
    els.btnToggleAllTasks.textContent = anyExpanded ? "展开任务" : "收起任务";
    renderCanvas();
  });

  document.getElementById("btn-refresh").addEventListener("click", () => {
    void loadProject(state.projectId, true);
  });

  document.getElementById("btn-open-overview").addEventListener("click", () => {
    if (state.focus && state.focus.type === "overview") setFocus(null);
    else setFocus({ type: "overview" });
  });

  els.projectSelect.addEventListener("change", () => {
    void loadProject(els.projectSelect.value, false);
  });

  window.addEventListener("keydown", (ev) => {
    if (ev.target && ["INPUT", "TEXTAREA", "SELECT"].includes(ev.target.tagName)) return;
    if (ev.key === "=" || ev.key === "+") { ev.preventDefault(); zoomAt(1.15); }
    else if (ev.key === "-") { ev.preventDefault(); zoomAt(1 / 1.15); }
    else if (ev.key === "0") { ev.preventDefault(); fitToView(); }
    else if (ev.key === "Escape" && state.focus) { setFocus(null); }
  });

  window.addEventListener("resize", () => {
    if (state.arch && !state.hasFitted) fitToView();
  });

  if (els.btnBackOrch) {
    els.btnBackOrch.href = API_BASE ? `${API_BASE}/` : "./";
  }

  let archEventSource = null;
  let archSsePid = "";
  let archSseDebounce = null;
  let archPlanPollTimer = null;
  let l3FetchSeq = 0;
  let l3SnapshotPid = "";

  function disconnectArchSse() {
    if (archSseDebounce) {
      clearTimeout(archSseDebounce);
      archSseDebounce = null;
    }
    if (archEventSource) {
      archEventSource.close();
      archEventSource = null;
    }
    archSsePid = "";
  }

  function stopArchPlanPoll() {
    if (archPlanPollTimer) {
      clearTimeout(archPlanPollTimer);
      archPlanPollTimer = null;
    }
  }

  function scheduleArchPlanPoll(pid) {
    stopArchPlanPoll();
    archPlanPollTimer = setTimeout(() => {
      archPlanPollTimer = null;
      if (state.projectId === pid) void loadProject(pid, true);
    }, 3000);
  }

  function connectArchSse(pid) {
    if (!pid || typeof EventSource === "undefined") return;
    if (typeof document !== "undefined" && document.hidden) return;
    if (archEventSource && archSsePid === pid) return;
    disconnectArchSse();
    archSsePid = pid;
    const since = Number(state.session && state.session.last_event_seq) || 0;
    archEventSource = new EventSource(`${API_BASE}/api/projects/${encodeURIComponent(pid)}/events/stream?since_seq=${since}`);
    const onEv = () => {
      if (state.projectId !== pid) return;
      if (archSseDebounce) clearTimeout(archSseDebounce);
      archSseDebounce = setTimeout(() => {
        archSseDebounce = null;
        if (state.projectId === pid) void loadProject(pid, true);
      }, 450);
    };
    [
      "PROJECT_STATE_CHANGED", "GATE_G1_CONFIRMED", "GATE_G2_DECIDED", "GATE_G4_RELEASED",
      "E1_GROUP_DISPATCHED", "E8_TECH_ACCEPTED", "E8_TECH_REJECTED", "E8_MILESTONE_ACTIVE",
      "XINTEG_VERIFIED", "SEAM_RECEIPT_VERIFIED", "SEAM_RECEIPT_REJECTED",
      "DESCOPING_PROPOSED", "DESCOPING_APPROVED", "DESCOPING_REJECTED",
      "ACCEPTANCE_SCENARIOS_APPROVED", "CCR_SUBMITTED", "CCR_DECIDED",
      "ARCHITECTURE_PLANNED", "DELTA_UPGRADE_APPLIED", "QA_FINAL_COMPLETED",
    ].forEach((evName) => archEventSource.addEventListener(evName, onEv));
  }

  if (typeof window !== "undefined" && typeof window.addEventListener === "function") {
    const cleanupArchConnections = () => {
      disconnectArchSse();
      stopArchPlanPoll();
    };
    window.addEventListener("pagehide", cleanupArchConnections);
    window.addEventListener("beforeunload", cleanupArchConnections);
  }
  if (typeof document !== "undefined" && typeof document.addEventListener === "function") {
    document.addEventListener("visibilitychange", () => {
      if (document.hidden) {
        disconnectArchSse();
      } else if (state.projectId) {
        connectArchSse(state.projectId);
      }
    });
  }

  // 启动加载
  (async function boot() {
    try {
      await loadProjectList();
      await loadProject(state.projectId, false);
    } catch (err) {
      showEmpty("初始化失败", err && err.message ? err.message : String(err), true);
    }
  })();
})(typeof window !== "undefined" ? window : globalThis);
