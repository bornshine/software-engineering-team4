/* ============================================================================
 * 通用数据驱动 Left → Right DAG 工作流与实时岗位工作位看板引擎（workflow-dag/v2）
 * 纯原生 JS / SVG，零外部依赖，零固定阶段列框架；
 * 任意拓扑深度、跨层模块结合、合并后再派生均由图论布局自动展开。
 * 同时供 L2 嵌入式主视图（index.html）与全屏画布（architecture.html）复用。
 * ============================================================================ */
(function (root, factory) {
  const api = factory();
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
  if (root) {
    root.WorkflowDag = api;
  }
})(typeof window !== "undefined" ? window : globalThis, function () {
  "use strict";

  const BUCKET_META = {
    resolved: { label: "已完成", cls: "bk-resolved" },
    running: { label: "正在制作", cls: "bk-running" },
    queued: { label: "待办", cls: "bk-queued" },
    blocked: { label: "异常/待审", cls: "bk-blocked" },
  };

  const DISC_LABEL = {
    tech: "基础工程",
    system: "程序",
    narrative: "叙事",
    art: "美术",
    audio: "音频",
    integration_qa: "联调终检",
  };

  const L3_ITEM_STAGE = {
    EXECUTING: { bucket: "running", label: "生产中" },
    SUBMITTED: { bucket: "running", label: "已提交" },
    SCREENING: { bucket: "running", label: "审校中" },
    PENDING_GOD: { bucket: "blocked", label: "待你审批" },
    APPROVED: { bucket: "resolved", label: "已通过" },
    QUEUED: { bucket: "queued", label: "待办" },
    WAITING: { bucket: "queued", label: "未开始" },
    SCREEN_REJECTED: { bucket: "blocked", label: "需重做" },
    REJECTED_BY_GOD: { bucket: "blocked", label: "已退回" },
    BLOCKED: { bucket: "blocked", label: "前置受阻" },
    WAITING_DISPOSITION: { bucket: "blocked", label: "待裁决" },
  };

  const RELATION_META = {
    dispatch: { label: "启动分发", color: "#7ba1b7" },
    dependency: { label: "硬依赖", color: "#d4b475" },
    combine: { label: "结合前置契约", color: "#5ec2b7" },
    arbitration: { label: "结合与仲裁", color: "#c292d6" },
    merge: { label: "模块合并", color: "#6cb88c" },
    seam: { label: "跨模块联调", color: "#5fa79c" },
    converge: { label: "汇入总合流", color: "#cfa058" },
    deliver: { label: "终验交付", color: "#e5ca93" },
    contract: { label: "契约关联", color: "#5ec2b7" },
  };

  const LAYOUT = {
    padX: 52,
    padY: 44,
    rankGapX: 110, // 列间独占走线走廊（>=110px），物理杜绝连线压盖卡片
    nodeGapY: 26,
    nodeWidths: {
      bootstrap: 238,
      module: 294,
      module_merge: 274,
      xintegr: 270,
      runtime_merge: 252,
      deliverable: 282,
    },
    maxVisibleTasksDefault: 5,
    taskRowH: 29,
    zoomMin: 0.28,
    zoomMax: 1.9,
  };

  function arr(v) {
    return Array.isArray(v) ? v : [];
  }
  function str(v, fb) {
    return v === null || v === undefined || v === "" ? (fb === undefined ? "" : fb) : String(v);
  }
  function clamp(v, lo, hi) {
    return Math.max(lo, Math.min(hi, v));
  }
  function r1(v) {
    return Math.round(v * 10) / 10;
  }
  function esc(val) {
    return String(val === null || val === undefined ? "" : val).replace(/[&<>"]/g, (c) => (
      { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]
    ));
  }

  function statusBucket(state, done) {
    const st = str(state, "PENDING").toUpperCase();
    if (done === true || ["SUCCEEDED", "APPROVED", "DONE", "RELEASED", "MILESTONE_ACTIVE", "PASS"].includes(st)) {
      return "resolved";
    }
    if ([
      "FAILED", "FAIL", "BLOCKED", "WAITING_DECISION", "PENDING_GOD",
      "SCREEN_REJECTED", "REJECTED_BY_GOD", "TECH_REJECTED", "REWORK_REQUESTED", "QA_FAILED",
    ].includes(st)) {
      return "blocked";
    }
    if ([
      "RUNNING", "EXECUTING", "SCREENING", "SUBMITTED", "WAITING_VERIFY",
      "VERIFYING", "ACTIVE", "TECH_ACCEPTED", "QA_FINAL_RUNNING",
    ].includes(st)) {
      return "running";
    }
    return "queued";
  }

  function bucketLabel(bucket) {
    return (BUCKET_META[bucket] && BUCKET_META[bucket].label) || "待办";
  }

  function queuedVisualKindForTask(t) {
    if (!t || t.status_bucket !== "queued") return "";
    const l3St = str(t.l3_state, "").toUpperCase();
    if (l3St === "QUEUED") return "is-ready-todo";
    if (l3St === "WAITING") return "is-untouched";
    const st = str(t.state, "").toUpperCase();
    if (["QUEUED", "READY", "DISPATCHED"].includes(st)) return "is-ready-todo";
    return "is-untouched";
  }

  function queuedVisualKindForNode(node) {
    if (!node || node.status_bucket !== "queued") return "";
    const nt = node.node_type || node.kind || "module";
    if (["module_merge", "xintegr", "join", "runtime_merge", "deliverable"].includes(nt)) {
      const l3St = str(node.l3_state, "").toUpperCase();
      if (l3St === "QUEUED") return "is-ready-todo";
      const st = str(node.state, "").toUpperCase();
      if (["QUEUED", "READY", "DISPATCHED"].includes(st)) return "is-ready-todo";
      return "is-untouched";
    }
    const tasks = arr(node.tasks);
    if (tasks.length) {
      if (tasks.some((t) => queuedVisualKindForTask(t) === "is-ready-todo")) {
        return "is-ready-todo";
      }
      if (tasks.some((t) => t.status_bucket === "resolved")) {
        return "is-ready-todo";
      }
      return "is-untouched";
    }
    const l3St = str(node.l3_state, "").toUpperCase();
    if (l3St === "QUEUED") return "is-ready-todo";
    const st = str(node.state, "").toUpperCase();
    if (["QUEUED", "READY", "DISPATCHED"].includes(st)) return "is-ready-todo";
    return "is-untouched";
  }

  function inferDiscipline(t) {
    const d = str(t && t.discipline, "").toLowerCase();
    if (DISC_LABEL[d]) return d;
    const kind = str(t && t.kind, "").toUpperCase();
    if (kind === "TECH") return "tech";
    if (kind === "SYS") return "system";
    if (kind === "NAR") return "narrative";
    if (kind === "ART") return "art";
    if (kind === "AUD") return "audio";
    if (kind === "INTEG" || kind === "XINTEG" || kind === "QA_FINAL") return "integration_qa";
    const tid = str(t && t.task_id, "").toUpperCase();
    if (tid.startsWith("TECH")) return "tech";
    if (tid.startsWith("SYS")) return "system";
    if (tid.startsWith("NAR")) return "narrative";
    if (tid.startsWith("ART")) return "art";
    if (tid.startsWith("AUD")) return "audio";
    return "system";
  }

  function recomputeModuleBucket(tasks, fallbackBucket) {
    if (!tasks || !tasks.length) return fallbackBucket || "queued";
    const done = tasks.filter((t) => t.status_bucket === "resolved").length;
    const blocked = tasks.filter((t) => t.status_bucket === "blocked").length;
    const running = tasks.filter((t) => t.status_bucket === "running").length;
    if (done >= tasks.length) return "resolved";
    if (blocked > 0) return "blocked";
    if (running > 0) return "running";
    return "queued";
  }

  // ==================== 1. 统一通用图模型构建（v2 扁平图 + v1/arch 兼容） ====================

  function convertLegacyV1ToFlatGraph(raw) {
    const nodes = [];
    for (const col of arr(raw.columns)) {
      for (const n of arr(col.nodes)) {
        nodes.push({
          ...n,
          kind: n.kind || (n.node_type === "module" ? "module" : n.node_type === "bootstrap" ? "bootstrap" : n.node_type === "deliverable" ? "deliverable" : "join"),
          constituents: arr(n.constituents).length ? n.constituents : arr(n.source_modules),
          combines_from: arr(n.combines_from),
        });
      }
    }
    const edges = [];
    arr(raw.flow_edges).forEach((e, idx) => {
      const rel = e.relation || e.kind || "dependency";
      edges.push({
        id: e.id || `e-${idx + 1}`,
        from: e.from,
        to: e.to,
        relation: rel,
        kind: rel,
        label: e.label || `${e.from} → ${e.to}`,
        symbols: arr(e.symbols),
        rationale: e.rationale || "",
        directed: e.directed !== false,
        is_primary: e.is_primary !== false,
        is_cyclic_back: Boolean(e.is_cyclic_back),
      });
    });
    arr(raw.soft_links).forEach((sl, idx) => {
      if (!sl.from || !sl.to || sl.from === sl.to) return;
      const rel = sl.kind === "arbitration" ? "arbitration" : "combine";
      edges.push({
        id: sl.link_id || `sl-${idx + 1}`,
        from: sl.from,
        to: sl.to,
        relation: rel,
        kind: rel,
        label: sl.rationale || `${sl.from} → ${sl.to}`,
        symbols: arr(sl.symbols),
        rationale: sl.rationale || "",
        directed: true,
        is_primary: true,
        is_cyclic_back: false,
      });
    });
    return {
      schema_version: "workflow-dag/v2",
      project_id: raw.project_id || "",
      project_name: raw.project_name || raw.project_id || "",
      spec_version: raw.spec_version || "",
      nodes,
      edges,
      fine_xintegr: arr(raw.fine_xintegr),
      final_deliverable: raw.final_deliverable || null,
      station_fallback: raw.station_fallback || null,
      counts: raw.counts || null,
    };
  }

  function buildFallbackWorkflowFromArch(topology, session) {
    const arch = (topology && topology.architecture) || null;
    if (!arch || !Array.isArray(arch.modules) || !arch.modules.length) return null;
    const liveTasks = (session && session.tasks) || {};
    const nodes = [];
    const edges = [];
    const unassigned = arr(arch.unassigned);
    const bootTasks = unassigned.filter((t) => str(t.kind).toUpperCase() === "TECH" || str(t.task_id).startsWith("TECH-"));
    if (bootTasks.length) {
      const btRows = bootTasks.map((t) => {
        const st = str((liveTasks[t.task_id] && liveTasks[t.task_id].state) || t.state, "PENDING");
        const bk = statusBucket(st, t.done);
        return {
          ...t,
          discipline: "tech",
          discipline_label: "基础工程",
          state: st,
          status_bucket: bk,
          status_bucket_label: bucketLabel(bk),
          done: bk === "resolved",
        };
      });
      const bDone = btRows.filter((x) => x.done).length;
      const bBk = recomputeModuleBucket(btRows, "queued");
      nodes.push({
        id: "BOOTSTRAP",
        kind: "bootstrap",
        node_type: "bootstrap",
        task_id: btRows[0].task_id,
        title: "基础工程与技术定型",
        subtitle: "引擎骨架 · 共享契约 · 可运行基线",
        status_bucket: bBk,
        status_bucket_label: bucketLabel(bBk),
        done: bDone,
        total: btRows.length,
        progress_pct: btRows.length ? Math.round((bDone / btRows.length) * 100) : 0,
        tasks: btRows,
        constituents: [],
        combines_from: [],
      });
    }

    const modSet = new Set();
    for (const m of arch.modules) {
      modSet.add(m.module_id);
      const tRows = arr(m.tasks).map((t) => {
        const st = str((liveTasks[t.task_id] && liveTasks[t.task_id].state) || t.state, "PENDING");
        const bk = statusBucket(st, t.done);
        const disc = inferDiscipline(t);
        return {
          ...t,
          discipline: disc,
          discipline_label: DISC_LABEL[disc] || disc,
          state: st,
          status_bucket: bk,
          status_bucket_label: bucketLabel(bk),
          done: bk === "resolved",
        };
      });
      const done = tRows.filter((x) => x.done).length;
      const bk = recomputeModuleBucket(tRows, statusBucket(m.state));
      nodes.push({
        id: m.module_id,
        kind: "module",
        module_id: m.module_id,
        node_type: "module",
        title: m.title || m.module_id,
        gdd_ref: m.gdd_ref || "",
        core: Boolean(m.core),
        priority: m.priority || "",
        pilot_role: m.pilot_role || null,
        order: Number(m.order || 0),
        module_depends_on: arr(m.module_depends_on),
        status_bucket: bk,
        status_bucket_label: bucketLabel(bk),
        done,
        total: tRows.length,
        progress_pct: tRows.length ? Math.round((done / tRows.length) * 100) : 0,
        tasks: tRows,
        constituents: [],
        combines_from: [],
      });
    }

    const joinNodes = arr(arch.xintegr).map((x) => {
      const bk = statusBucket(x.state);
      const srcs = arr(x.module_ids).filter((mid) => modSet.has(mid));
      return {
        id: x.node_id,
        kind: "join",
        task_id: x.node_id,
        node_type: "xintegr",
        title: x.title || x.node_id,
        source_module_ids: srcs,
        source_modules: srcs.map((mid) => ({ id: mid, module_id: mid, title: mid })),
        constituents: srcs.map((mid) => ({ id: mid, module_id: mid, title: mid })),
        state: x.state || "PENDING",
        status_bucket: bk,
        status_bucket_label: bucketLabel(bk),
        checks: arr(x.checks),
        symbols: arr(x.symbols),
        tasks: [],
        combines_from: [],
      };
    });
    joinNodes.forEach((jn) => nodes.push(jn));

    const qaTask = unassigned.find((t) => str(t.kind).toUpperCase() === "QA_FINAL" || str(t.task_id) === "QA-FINAL");
    const qaBk = statusBucket(qaTask ? qaTask.state : "PENDING");
    const deliv = {
      id: "FINAL-DELIVERABLE",
      kind: "deliverable",
      task_id: qaTask ? qaTask.task_id : "QA-FINAL",
      node_type: "deliverable",
      title: "最终可玩交付产物",
      project_id: arch.project_id || "",
      project_name: arch.project_name || arch.project_id || "",
      spec_version: arch.spec_version || "",
      engine_label: "可玩构建产物",
      state: qaTask ? qaTask.state : "PENDING",
      state_label: qaBk === "resolved" ? "已产出最终交付包" : "等待上游合流",
      status_bucket: qaBk,
      status_bucket_label: bucketLabel(qaBk),
      artifact_summary: "终验交付产物",
      tasks: [],
      constituents: [],
      combines_from: [],
    };
    nodes.push(deliv);

    const seenPair = new Set();
    const pushEdge = (from, to, relation, label, symbols, rationale) => {
      if (!from || !to || from === to) return;
      const k = `${from}->${to}:${relation}`;
      if (seenPair.has(k)) return;
      seenPair.add(k);
      edges.push({
        id: `e-${edges.length + 1}`,
        from,
        to,
        relation,
        kind: relation,
        label: label || `${from} → ${to}`,
        symbols: arr(symbols),
        rationale: rationale || "",
        directed: true,
        is_primary: true,
        is_cyclic_back: false,
      });
    };

    const hasIncomingMod = new Set();
    for (const m of arch.modules) {
      for (const d of arr(m.module_depends_on)) {
        if (modSet.has(d)) {
          pushEdge(d, m.module_id, "dependency", `硬依赖：${d} → ${m.module_id}`);
          hasIncomingMod.add(m.module_id);
        }
      }
    }
    for (const cl of arr(arch.cross_links)) {
      if (!cl || !cl.from_module || !cl.to_module || cl.from_module === cl.to_module) continue;
      if (!modSet.has(cl.from_module) || !modSet.has(cl.to_module)) continue;
      const rel = cl.kind === "dependency" && cl.hard ? "dependency" : (cl.kind === "arbitration" ? "arbitration" : "combine");
      pushEdge(cl.from_module, cl.to_module, rel, cl.rationale || `${cl.from_module} → ${cl.to_module}`, cl.symbols, cl.rationale);
      hasIncomingMod.add(cl.to_module);
    }
    if (bootTasks.length) {
      const roots = arch.modules.filter((m) => !hasIncomingMod.has(m.module_id));
      (roots.length ? roots : arch.modules).forEach((m) => pushEdge("BOOTSTRAP", m.module_id, "dispatch", `启动 ${m.module_id}`));
    }
    const connectedOut = new Set();
    for (const jn of joinNodes) {
      for (const mid of jn.source_module_ids) {
        pushEdge(mid, jn.id, "seam", `${mid} → ${jn.title}`);
        connectedOut.add(mid);
      }
      pushEdge(jn.id, "FINAL-DELIVERABLE", "deliver", `${jn.title} → 终验交付`);
    }
    for (const m of arch.modules) {
      if (!connectedOut.has(m.module_id)) {
        pushEdge(m.module_id, "FINAL-DELIVERABLE", "deliver", `${m.module_id} → 终验交付`);
      }
    }

    return {
      schema_version: "workflow-dag/v2",
      project_id: arch.project_id || "",
      project_name: arch.project_name || arch.project_id || "",
      spec_version: arch.spec_version || "",
      nodes,
      edges,
      fine_xintegr: [],
      final_deliverable: deliv,
      station_fallback: null,
      counts: null,
    };
  }

  function buildWorkflowModel(topology, session, l3Snapshot) {
    let raw = (topology && topology.workflow_dag) || null;
    if (raw && !Array.isArray(raw.nodes) && Array.isArray(raw.columns)) {
      raw = convertLegacyV1ToFlatGraph(raw);
    }
    if (!raw) {
      raw = buildFallbackWorkflowFromArch(topology, session);
    }
    if (!raw || !Array.isArray(raw.nodes) || !raw.nodes.length) return null;

    const model = JSON.parse(JSON.stringify(raw));

    // ===== Uniform L3 live-state lookup =====
    // Accepts both adapted `groups[gid].items[tid]` snapshots and raw `/live-status`
    // payloads (`item_states` / `executing` / `pending_reviews` / `pending_group_reviews`
    // / `waiting_dispositions` / `ai_errors`). Everything is keyed by real task_id or
    // group_id so ANY DAG node (including 总合流 · RUNTIME / TG-INTEG-RUNTIME) can overlay it.
    const l3TaskLive = new Map();
    const l3GroupLive = new Map();
    const livePriority = (bucket) =>
      bucket === "running" ? 40 : bucket === "blocked" ? 30 : bucket === "resolved" ? 20 : 10;
    const setLiveEntry = (map, key, entry, bucket) => {
      const k = str(key, "").trim();
      if (!k || !entry || !bucket) return;
      const prio = livePriority(bucket);
      const prev = map.get(k);
      if (!prev || prio >= (prev._prio || 0)) {
        map.set(k, { ...entry, _prio: prio });
      }
    };
    const stageToLive = (rawState, extra) => {
      const u = str(rawState, "").toUpperCase();
      if (!u) return null;
      const mapped = L3_ITEM_STAGE[u];
      if (mapped) {
        return { state: u, bucket: mapped.bucket, label: mapped.label, ...(extra || {}) };
      }
      const bk = statusBucket(u);
      return { state: u, bucket: bk, label: bucketLabel(bk), ...(extra || {}) };
    };
    const registerGroupLive = (groupId, bucket, label, extra) => {
      const gid = str(groupId, "").trim();
      if (!gid || !bucket) return;
      setLiveEntry(
        l3GroupLive,
        gid,
        { state: str(extra && extra.state, bucket), bucket, label: label || bucketLabel(bucket), ...(extra || {}) },
        bucket
      );
    };
    const markBlockedList = (list, { label, withGroup = false } = {}) => {
      for (const entry of arr(list)) {
        if (!entry || typeof entry !== "object") continue;
        const tid = str(entry.task_id, "");
        const gid = str(entry.group_id, "");
        const info = {
          state: "BLOCKED",
          bucket: "blocked",
          label: label || "异常/待审",
          groupId: gid,
          title: str(entry.title, ""),
        };
        if (tid) setLiveEntry(l3TaskLive, tid, info, "blocked");
        if (withGroup && gid) setLiveEntry(l3GroupLive, gid, info, "blocked");
      }
    };

    const snapGroups = l3Snapshot && l3Snapshot.groups && typeof l3Snapshot.groups === "object"
      ? l3Snapshot.groups
      : null;
    if (snapGroups) {
      for (const [gid, grp] of Object.entries(snapGroups)) {
        if (!grp || grp.abandoned || !grp.items || typeof grp.items !== "object") continue;
        const groupId = str(grp.group_id, gid);
        let groupBest = null;
        let allResolved = true;
        let itemCount = 0;
        for (const [itemId, item] of Object.entries(grp.items)) {
          if (!item || typeof item !== "object") continue;
          itemCount += 1;
          const state = str(item.state, "").toUpperCase();
          if (!state || (state !== "APPROVED" && state !== "SUCCEEDED")) allResolved = false;
          const info = stageToLive(state, { groupId, title: str(item.title, "") });
          if (!info) continue;
          const keys = [str(item.source_task_id, ""), str(item.task_id, ""), str(itemId, "")].filter(Boolean);
          for (const k of keys) setLiveEntry(l3TaskLive, k, info, info.bucket);
          if (!groupBest || livePriority(info.bucket) > livePriority(groupBest.bucket)) groupBest = info;
        }
        if (itemCount > 0) {
          if (groupBest && groupBest.bucket === "blocked") {
            registerGroupLive(groupId, "blocked", groupBest.label, { state: groupBest.state });
          } else if (groupBest && groupBest.bucket === "running") {
            registerGroupLive(groupId, "running", groupBest.label, { state: groupBest.state });
          } else if (allResolved) {
            registerGroupLive(groupId, "resolved", "已完成", { state: "APPROVED" });
          } else {
            registerGroupLive(groupId, "queued", "待办", { state: "QUEUED" });
          }
        }
      }
    }
    if (l3Snapshot && l3Snapshot.item_states && typeof l3Snapshot.item_states === "object") {
      for (const [gid, taskMap] of Object.entries(l3Snapshot.item_states)) {
        if (!taskMap || typeof taskMap !== "object") continue;
        for (const [tid, st] of Object.entries(taskMap)) {
          const stateStr = typeof st === "string" ? st : (st && typeof st === "object" ? st.state : "");
          const info = stageToLive(stateStr, { groupId: gid });
          if (info && tid) setLiveEntry(l3TaskLive, tid, info, info.bucket);
        }
      }
    }
    if (l3Snapshot) {
      // Live execution always wins over stale L2 READY / resolved.
      for (const ex of arr(l3Snapshot.executing)) {
        if (!ex || typeof ex !== "object") continue;
        const gid = str(ex.group_id, "");
        const tid = str(ex.task_id, "");
        const info = {
          state: "EXECUTING",
          bucket: "running",
          label: L3_ITEM_STAGE.EXECUTING.label,
          groupId: gid,
          title: str(ex.title, ""),
        };
        if (tid) setLiveEntry(l3TaskLive, tid, info, "running");
        if (gid) setLiveEntry(l3GroupLive, gid, info, "running");
      }
      // Project/group active_autoruns keep active modules/tasks stably highlighted across claim/submit/merge gaps.
      for (const ar of arr(l3Snapshot.active_autoruns)) {
        if (!ar || typeof ar !== "object") continue;
        const arLabel = str(ar.stage_label || ar.label, L3_ITEM_STAGE.EXECUTING.label);
        const arGids = [];
        const addArGid = (v) => {
          const s = str(v, "").trim();
          if (s && s !== "__total__" && !arGids.includes(s)) arGids.push(s);
        };
        addArGid(ar.group_id);
        addArGid(ar.current_group_id);
        for (const ag of arr(ar.active_group_ids)) addArGid(ag);
        const arTid = str(ar.current_task_id, "").trim();
        const arTaskTitle = str(ar.current_task_title, "").trim();
        for (const gid of arGids) {
          setLiveEntry(
            l3GroupLive,
            gid,
            { state: "EXECUTING", bucket: "running", label: arLabel, groupId: gid, title: arTaskTitle },
            "running"
          );
        }
        if (arTid) {
          setLiveEntry(
            l3TaskLive,
            arTid,
            { state: "EXECUTING", bucket: "running", label: arLabel, groupId: arGids[0] || "", title: arTaskTitle },
            "running"
          );
        }
        if (ar.action === "run_qa_final" || ar.group_id === "__total__") {
          setLiveEntry(
            l3TaskLive,
            "QA-FINAL",
            { state: "QA_FINAL_RUNNING", bucket: "running", label: arLabel, groupId: "__total__", title: arLabel },
            "running"
          );
        }
      }
      markBlockedList(l3Snapshot.pending_reviews, { label: L3_ITEM_STAGE.PENDING_GOD.label, withGroup: true });
      markBlockedList(l3Snapshot.waiting_dispositions, { label: L3_ITEM_STAGE.WAITING_DISPOSITION.label, withGroup: true });
      markBlockedList(l3Snapshot.ai_errors, { label: "AI 模型异常", withGroup: true });
      for (const pg of arr(l3Snapshot.pending_group_reviews)) {
        if (!pg || typeof pg !== "object") continue;
        const gid = str(pg.group_id, "");
        if (!gid) continue;
        setLiveEntry(
          l3GroupLive,
          gid,
          { state: "PENDING_REVIEW", bucket: "blocked", label: "待人工处理", groupId: gid, title: str(pg.title, "") },
          "blocked"
        );
      }
    }

    const nodeById = new Map();
    const taskToNodeId = new Map();
    const bucketCounts = { resolved: 0, running: 0, queued: 0, blocked: 0, queued_ready: 0, queued_untouched: 0 };

    for (const node of arr(model.nodes)) {
      nodeById.set(node.id, node);
      if (node.task_id) taskToNodeId.set(node.task_id, node.id);
      if (!Array.isArray(node.constituents)) {
        node.constituents = arr(node.source_modules);
      }
      if (!Array.isArray(node.combines_from)) {
        node.combines_from = [];
      }
      if (Array.isArray(node.tasks) && node.tasks.length) {
        for (const t of node.tasks) {
          taskToNodeId.set(t.task_id, node.id);
          const rawTaskState = str(t.state, "").toUpperCase();
          let baseBk = t.status_bucket || statusBucket(t.state, t.done);
          // 纯 DISPATCHED 尚未经 L3 确认正在执行时，归类为 queued（已派发待执行），避免 L2 假标 running
          if (rawTaskState === "DISPATCHED" && baseBk === "running") {
            baseBk = "queued";
          }
          t.status_bucket = baseBk;
          const liveItem = l3TaskLive.get(t.task_id);
          if (liveItem) {
            if (liveItem.state) t.l3_state = liveItem.state;
            // 以 L3 实时状态为准：正在执行/异常待审优先于 L2 状态；仅 L2 已 resolved 且 L3 只是排队/已通过时保留 resolved。
            const keepL2Resolved = baseBk === "resolved" && liveItem.bucket !== "blocked" && liveItem.bucket !== "running";
            if (!keepL2Resolved) {
              t.status_bucket = liveItem.bucket;
              t.state_label = liveItem.label || bucketLabel(liveItem.bucket);
              t.done = liveItem.bucket === "resolved";
            }
            if (liveItem.groupId && !t.group_id) t.group_id = liveItem.groupId;
          }
        }
        node.done = node.tasks.filter((t) => t.status_bucket === "resolved").length;
        node.total = node.tasks.length;
        node.running = node.tasks.filter((t) => t.status_bucket === "running").length;
        node.blocked = node.tasks.filter((t) => t.status_bucket === "blocked").length;
        node.queued = Math.max(0, node.total - node.done - node.running - node.blocked);
        node.progress_pct = node.total ? Math.round((node.done / node.total) * 100) : 0;
        node.status_bucket = recomputeModuleBucket(node.tasks, node.status_bucket);
      } else {
        const rawNodeState = str(node.state, "").toUpperCase();
        let nodeBk = node.status_bucket || statusBucket(node.state);
        if (rawNodeState === "DISPATCHED" && nodeBk === "running") {
          nodeBk = "queued";
        }
        node.status_bucket = nodeBk;
      }
    }

    // Ensure combines_from is populated on nodes from edges if not already provided
    const hasAnyCombines = model.nodes.some((n) => arr(n.combines_from).length > 0);
    if (!hasAnyCombines) {
      for (const e of arr(model.edges)) {
        const rel = e.relation || e.kind || "";
        if (!["dependency", "combine", "arbitration"].includes(rel)) continue;
        const src = nodeById.get(e.from);
        const dst = nodeById.get(e.to);
        if (!src || !dst || src.node_type === "bootstrap") continue;
        if (!dst.combines_from.some((c) => c.id === src.id)) {
          dst.combines_from.push({
            id: src.id,
            title: src.title || src.id,
            relation: rel,
            symbols: arr(e.symbols),
            rationale: e.rationale || e.label || "",
          });
        }
      }
    }

    // Overlay L3 live total-integration progress
    const l3Integ = l3Snapshot && l3Snapshot.integration && typeof l3Snapshot.integration === "object"
      ? l3Snapshot.integration
      : null;
    if (l3Integ) {
      const rtNode = nodeById.get("INTEG-RUNTIME");
      if (rtNode) {
        if (typeof l3Integ.expected_merged === "number") rtNode.merged_groups = l3Integ.expected_merged;
        if (typeof l3Integ.expected_total === "number" && l3Integ.expected_total > 0) rtNode.total_groups = l3Integ.expected_total;
        if (l3Integ.head_commit_short) rtNode.head_commit_short = l3Integ.head_commit_short;
        if (l3Integ.state === "RELEASED" || l3Integ.state === "AWAITING_TOTAL_ACCEPTANCE") {
          rtNode.status_bucket = "resolved";
          rtNode.queued_kind = "";
          rtNode.status_bucket_label = bucketLabel("resolved");
        } else if (Number((l3Integ.counts || {}).verifying || 0) > 0) {
          rtNode.status_bucket = "running";
          rtNode.queued_kind = "";
          rtNode.status_bucket_label = bucketLabel("running");
        }
      }
      const delivNode = nodeById.get("FINAL-DELIVERABLE");
      if (delivNode) {
        if (typeof l3Integ.expected_merged === "number") delivNode.merged_groups = l3Integ.expected_merged;
        if (typeof l3Integ.expected_total === "number" && l3Integ.expected_total > 0) delivNode.total_groups = l3Integ.expected_total;
        if (l3Integ.head_commit_short) delivNode.head_commit_short = l3Integ.head_commit_short;
        if (l3Integ.state) delivNode.integration_state = l3Integ.state;
        const qa = l3Integ.qa_final;
        if (qa && typeof qa === "object") {
          delivNode.qa_passed = qa.passed;
          delivNode.release_eligible = qa.release_eligible;
          delivNode.verification_mode = qa.verification_mode || delivNode.verification_mode;
          if (qa.real_entry && typeof qa.real_entry === "object") {
            delivNode.real_entry_passed = qa.real_entry.passed;
          }
        }
        const fd = l3Integ.final_delivery;
        if (fd && fd.release_tag) delivNode.release_tag = fd.release_tag;
        if (l3Integ.state === "RELEASED") {
          delivNode.status_bucket = "resolved";
          delivNode.queued_kind = "";
          delivNode.state_label = "已产出最终交付包";
        } else if (l3Integ.state === "QA_FINAL_RUNNING") {
          delivNode.status_bucket = "running";
          delivNode.queued_kind = "";
          delivNode.state_label = "终检验收中";
        } else if (l3Integ.state === "AWAITING_TOTAL_ACCEPTANCE") {
          delivNode.status_bucket = "resolved";
          delivNode.queued_kind = "";
          delivNode.state_label = "终检通过 · 待封版";
        }
        delivNode.queued_kind = queuedVisualKindForNode(delivNode);
        delivNode.status_bucket_label = delivNode.status_bucket === "queued"
          ? (delivNode.queued_kind === "is-untouched" ? "未开始" : "待办")
          : bucketLabel(delivNode.status_bucket);
        if (delivNode.release_tag) {
          delivNode.artifact_summary = `已封版 ${delivNode.release_tag} · ${delivNode.engine_label}`;
        } else if (delivNode.total_groups) {
          delivNode.artifact_summary = `${delivNode.engine_label} · 已合流 ${delivNode.merged_groups || 0}/${delivNode.total_groups} 组`;
        }
      }
    }

    // ===== Overlay L3 real-time state on EVERY DAG node =====
    // Resolves task_id / node.id / group_ids / TG-<id> aliases against the live maps
    // above, so aggregate nodes without task rows (总合流 · RUNTIME, 模块合并, 终验)
    // receive the exact same live running / blocked semantics as module task rows.
    const findNodeLive = (node) => {
      const taskKeys = [];
      const groupKeys = [];
      const addKey = (list, val) => {
        const s = str(val, "").trim();
        if (s && !list.includes(s)) list.push(s);
      };
      addKey(taskKeys, node.task_id);
      addKey(taskKeys, node.id);
      if (Array.isArray(node.tasks)) {
        for (const t of node.tasks) {
          addKey(taskKeys, t.task_id);
          addKey(groupKeys, t.group_id);
        }
      }
      addKey(groupKeys, node.group_id);
      for (const g of arr(node.group_ids)) addKey(groupKeys, g);
      for (const tk of [...taskKeys]) addKey(groupKeys, `TG-${tk}`);

      let taskHit = null;
      for (const tk of taskKeys) {
        const hit = l3TaskLive.get(tk);
        if (hit && (!taskHit || livePriority(hit.bucket) > livePriority(taskHit.bucket))) taskHit = hit;
      }
      let groupHit = null;
      const takeGroup = (hit) => {
        if (hit && (!groupHit || livePriority(hit.bucket) > livePriority(groupHit.bucket))) groupHit = hit;
      };
      for (const gk of groupKeys) takeGroup(l3GroupLive.get(gk));
      if (!groupHit) {
        for (const [gid, hit] of l3GroupLive) {
          if (taskKeys.some((tk) => gid === tk || gid.endsWith(`-${tk}`))) takeGroup(hit);
        }
      }
      return { taskHit, groupHit };
    };

    for (const node of arr(model.nodes)) {
      const { taskHit, groupHit } = findNodeLive(node);
      const hasTasks = Array.isArray(node.tasks) && node.tasks.length;
      let live = null;
      if (hasTasks) {
        // Task-level states already overlaid; group-level can still surface fallback active autoruns / group review blocks.
        if (groupHit && (groupHit.bucket === "running" || groupHit.bucket === "blocked")) live = groupHit;
      } else {
        for (const cand of [taskHit, groupHit]) {
          if (cand && (!live || livePriority(cand.bucket) > livePriority(live.bucket))) live = cand;
        }
      }
      if (!live) continue;
      const lbk = live.bucket;
      if (hasTasks) {
        if (lbk === "blocked") {
          node.status_bucket = "blocked";
          node.state_label = live.label || bucketLabel("blocked");
          node.queued_kind = "";
          node._live_overlay = true;
        } else if (lbk === "running" && node.status_bucket !== "blocked") {
          node.status_bucket = "running";
          node.state_label = live.label || bucketLabel("running");
          node.queued_kind = "";
          node._live_overlay = true;
        }
      } else if (lbk === "running" || lbk === "blocked") {
        node.status_bucket = lbk;
        node.state_label = live.label || bucketLabel(lbk);
        node.status_bucket_label = bucketLabel(lbk);
        node.queued_kind = "";
        node._live_overlay = true;
      } else if (node.status_bucket === "queued" && (lbk === "resolved" || lbk === "queued")) {
        node.status_bucket = lbk;
        node.state_label = live.label || bucketLabel(lbk);
        node.queued_kind = "";
        node._live_overlay = true;
      }
    }

    // Refresh constituents & combines_from live status buckets
    for (const node of arr(model.nodes)) {
      if (Array.isArray(node.constituents) && node.constituents.length) {
        let doneC = 0;
        for (const c of node.constituents) {
          const ref = nodeById.get(c.id || c.module_id);
          if (ref) {
            c.status_bucket = ref.status_bucket;
            if (ref.status_bucket === "resolved") doneC += 1;
          }
        }
        node.done_modules = doneC;
        node.total_modules = node.constituents.length;
      }
      for (const cf of arr(node.combines_from)) {
        const ref = nodeById.get(cf.id);
        if (ref) cf.status_bucket = ref.status_bucket;
      }
    }

    // ===== Final pass: labels + unified DAG counts =====
    // One count = one status-bearing canvas unit: every task row inside module/bootstrap
    // nodes, plus every task-less node (module_merge / xintegr / runtime_merge / deliverable)
    // counted once by its own live bucket. This keeps 全部/已完成/正在制作/待办/异常待审
    // consistent with what the canvas actually shows and makes status filters include 总合流.
    for (const node of arr(model.nodes)) {
      const hasTasks = Array.isArray(node.tasks) && node.tasks.length;
      if (hasTasks) {
        for (const t of node.tasks) {
          const bk = t.status_bucket || statusBucket(t.state, t.done);
          t.status_bucket = bk;
          t.status_bucket_label = bucketLabel(bk);
          if (bk === "queued") {
            t.queued_kind = queuedVisualKindForTask(t);
            t.state_label = t.queued_kind === "is-untouched" ? "未开始" : "待办";
            t.status_bucket_label = t.state_label;
            if (t.queued_kind === "is-untouched") bucketCounts.queued_untouched += 1;
            else bucketCounts.queued_ready += 1;
          } else {
            t.queued_kind = "";
            if (!t.state_label) t.state_label = t.status_bucket_label;
          }
          bucketCounts[bk] = (bucketCounts[bk] || 0) + 1;
        }
        node.done = node.tasks.filter((t) => t.status_bucket === "resolved").length;
        node.total = node.tasks.length;
        node.running = node.tasks.filter((t) => t.status_bucket === "running").length;
        node.blocked = node.tasks.filter((t) => t.status_bucket === "blocked").length;
        node.queued = Math.max(0, node.total - node.done - node.running - node.blocked);
        node.progress_pct = node.total ? Math.round((node.done / node.total) * 100) : 0;
        if (!node._live_overlay) {
          node.status_bucket = recomputeModuleBucket(node.tasks, node.status_bucket);
        }
        node.queued_kind = queuedVisualKindForNode(node);
        node.status_bucket_label = node.status_bucket === "queued"
          ? (node.queued_kind === "is-untouched" ? "未开始" : "待办")
          : bucketLabel(node.status_bucket);
      } else {
        node.status_bucket = node.status_bucket || statusBucket(node.state);
        node.queued_kind = queuedVisualKindForNode(node);
        node.status_bucket_label = node.status_bucket === "queued"
          ? (node.queued_kind === "is-untouched" ? "未开始" : "待办")
          : bucketLabel(node.status_bucket);
        const nbk = node.status_bucket;
        if (nbk === "queued") {
          if (node.queued_kind === "is-untouched") bucketCounts.queued_untouched += 1;
          else bucketCounts.queued_ready += 1;
        }
        bucketCounts[nbk] = (bucketCounts[nbk] || 0) + 1;
      }
    }

    model.station_board = (l3Snapshot && l3Snapshot.station_board) || model.station_fallback || null;
    model.nodeById = nodeById;
    model.taskToNodeId = taskToNodeId;
    const totalCountedTasks = bucketCounts.resolved + bucketCounts.running + bucketCounts.queued + bucketCounts.blocked;
    model.live_counts = totalCountedTasks > 0
      ? { ...bucketCounts, total_tasks: totalCountedTasks }
      : (model.counts || { resolved: 0, running: 0, queued: 0, blocked: 0, queued_ready: 0, queued_untouched: 0, total_tasks: 0 });
    model.arch = (topology && topology.architecture) || null;
    return model;
  }

  // ==================== 2. 通用图论 Sugiyama 风格 Left→Right 排版引擎 ====================

  function estimateNodeWidth(node) {
    const nt = node.node_type || node.kind || "module";
    return LAYOUT.nodeWidths[nt] || 280;
  }

  function estimateNodeHeight(node, opts) {
    const collapsed = opts.collapsed || {};
    const expandedLists = opts.expandedLists || {};
    const nt = node.node_type || node.kind || "module";
    if (nt === "module") {
      const isCollapsed = Boolean(collapsed[node.id]);
      const tasks = arr(node.tasks);
      const combCount = arr(node.combines_from).length;
      const combH = combCount > 0 ? (combCount > 4 ? 46 : 26) : 0;
      if (isCollapsed || !tasks.length) {
        return 104 + combH;
      }
      const expanded = Boolean(expandedLists[node.id]);
      const vis = expanded ? tasks.length : Math.min(tasks.length, LAYOUT.maxVisibleTasksDefault);
      const hasMore = !expanded && tasks.length > LAYOUT.maxVisibleTasksDefault;
      return 92 + combH + vis * LAYOUT.taskRowH + (hasMore ? 26 : 0) + 22;
    }
    if (nt === "bootstrap") {
      const vis = Math.min(arr(node.tasks).length, 4);
      return 88 + Math.max(1, vis) * LAYOUT.taskRowH + 14;
    }
    if (nt === "module_merge" || nt === "xintegr" || nt === "join") {
      const srcCount = arr(node.constituents || node.source_modules || node.source_module_ids).length;
      const chipRows = Math.max(1, Math.ceil(srcCount / 4));
      return 92 + chipRows * 24 + (nt === "xintegr" && arr(node.checks).length ? 20 : 0);
    }
    if (nt === "runtime_merge") {
      return 132;
    }
    if (nt === "deliverable") {
      return 164;
    }
    return 112;
  }

  function canReachAdj(adj, start, target) {
    if (start === target) return true;
    const seen = new Set([start]);
    const stack = [start];
    while (stack.length) {
      const cur = stack.pop();
      for (const nxt of adj.get(cur) || []) {
        if (nxt === target) return true;
        if (!seen.has(nxt)) {
          seen.add(nxt);
          stack.push(nxt);
        }
      }
    }
    return false;
  }

  function computeGeneralDagLayout(model, opts) {
    const o = opts || {};
    const showFineXintegr = Boolean(o.showFineXintegr);
    const showCombineEdges = o.showCombineEdges !== false; // 默认展示模块间真实结合边！
    const L = LAYOUT;

    // Assemble active node list & edge list (100% data-driven, zero fixed column assumptions)
    const nodes = [...arr(model.nodes)];
    const activeNodeMap = new Map(nodes.map((n) => [n.id, n]));
    const rawEdges = [...arr(model.edges)];

    if (showFineXintegr && arr(model.fine_xintegr).length) {
      const sinkId = activeNodeMap.has("INTEG-RUNTIME")
        ? "INTEG-RUNTIME"
        : (activeNodeMap.has("FINAL-DELIVERABLE") ? "FINAL-DELIVERABLE" : null);
      for (const fx of model.fine_xintegr) {
        if (!activeNodeMap.has(fx.id)) {
          nodes.push(fx);
          activeNodeMap.set(fx.id, fx);
        }
        for (const mid of arr(fx.source_module_ids)) {
          if (activeNodeMap.has(mid)) {
            rawEdges.push({
              id: `fx-in-${mid}-${fx.id}`,
              from: mid,
              to: fx.id,
              relation: "seam",
              label: `${mid} → ${fx.title}`,
              directed: true,
              is_primary: true,
              fine: true,
            });
          }
        }
        if (sinkId && sinkId !== fx.id) {
          rawEdges.push({
            id: `fx-out-${fx.id}-${sinkId}`,
            from: fx.id,
            to: sinkId,
            relation: "converge",
            label: `${fx.title} → 汇入`,
            directed: true,
            is_primary: true,
            fine: true,
          });
        }
      }
    }

    // Filter edges to existing nodes & enforce strict acyclic layout spine
    const validEdges = [];
    const spineAdj = new Map(nodes.map((n) => [n.id, []]));
    const spineIn = new Map(nodes.map((n) => [n.id, []]));
    const inDeg = new Map(nodes.map((n) => [n.id, 0]));

    for (const e of rawEdges) {
      if (!e || !e.from || !e.to || e.from === e.to) continue;
      if (!activeNodeMap.has(e.from) || !activeNodeMap.has(e.to)) continue;
      const rel = e.relation || e.kind || "dependency";
      if (!showCombineEdges && (rel === "combine" || rel === "arbitration" || rel === "contract")) {
        continue;
      }
      const copy = { ...e, relation: rel };
      if (copy.directed !== false && !copy.is_cyclic_back && !canReachAdj(spineAdj, copy.to, copy.from)) {
        copy._layoutDirected = true;
        spineAdj.get(copy.from).push(copy.to);
        spineIn.get(copy.to).push(copy.from);
        inDeg.set(copy.to, (inDeg.get(copy.to) || 0) + 1);
      } else {
        copy._layoutDirected = false;
        copy.is_cyclic_back = true;
      }
      validEdges.push(copy);
    }

    // Step 1: Longest-path topological rank assignment (Kahn BFS, works for ANY depth!)
    const rankOf = new Map(nodes.map((n) => [n.id, 0]));
    const queue = [];
    for (const n of nodes) {
      if ((inDeg.get(n.id) || 0) === 0) queue.push(n.id);
    }
    const processed = new Set();
    while (queue.length) {
      const u = queue.shift();
      processed.add(u);
      const ru = rankOf.get(u) || 0;
      for (const v of spineAdj.get(u) || []) {
        if ((rankOf.get(v) || 0) < ru + 1) {
          rankOf.set(v, ru + 1);
        }
        const rem = (inDeg.get(v) || 1) - 1;
        inDeg.set(v, rem);
        if (rem === 0) queue.push(v);
      }
    }
    // Defensive placement for any unvisited nodes (should never happen after cycle check)
    for (const n of nodes) {
      if (!processed.has(n.id)) rankOf.set(n.id, 0);
    }

    // Ensure terminal deliverable node (when sink) sits cleanly at rightmost rank
    const delivNodes = nodes.filter((n) => (n.node_type || n.kind) === "deliverable" && (spineAdj.get(n.id) || []).length === 0);
    if (delivNodes.length) {
      const maxOtherRank = Math.max(
        0,
        ...nodes
          .filter((n) => !delivNodes.includes(n))
          .map((n) => rankOf.get(n.id) || 0)
      );
      for (const dn of delivNodes) {
        if ((rankOf.get(dn.id) || 0) <= maxOtherRank && nodes.length > 1) {
          rankOf.set(dn.id, maxOtherRank + 1);
        }
      }
    }

    const maxRank = Math.max(0, ...[...rankOf.values()]);
    const ranks = Array.from({ length: maxRank + 1 }, () => []);
    for (const n of nodes) {
      ranks[rankOf.get(n.id) || 0].push(n);
    }

    // Initial deterministic order inside each rank (grouping by merge_target_id / order / id)
    for (const rList of ranks) {
      rList.sort((a, b) => {
        const ma = str(a.merge_target_id || a.gdd_ref || "");
        const mb = str(b.merge_target_id || b.gdd_ref || "");
        if (ma !== mb) return ma.localeCompare(mb);
        const oa = Number(a.order || 0);
        const ob = Number(b.order || 0);
        if (oa !== ob) return oa - ob;
        return str(a.id).localeCompare(str(b.id));
      });
    }

    // Step 2: 4-pass Sugiyama barycenter crossing minimization
    const indexInRank = () => {
      const m = new Map();
      ranks.forEach((rList) => rList.forEach((n, idx) => m.set(n.id, idx)));
      return m;
    };
    for (let pass = 0; pass < 4; pass++) {
      const forward = pass % 2 === 0;
      const posMap = indexInRank();
      const start = forward ? 1 : maxRank - 1;
      const end = forward ? maxRank : 0;
      const step = forward ? 1 : -1;
      for (let r = start; forward ? r <= end : r >= end; r += step) {
        const list = ranks[r];
        if (list.length <= 1) continue;
        const scored = list.map((n, origIdx) => {
          const nbrs = forward ? (spineIn.get(n.id) || []) : (spineAdj.get(n.id) || []);
          const vals = nbrs
            .filter((nid) => posMap.has(nid))
            .map((nid) => {
              const nr = rankOf.get(nid) || 0;
              const len = Math.max(1, ranks[nr].length);
              return (posMap.get(nid) + 0.5) / len;
            });
          const score = vals.length
            ? vals.reduce((a, b) => a + b, 0) / vals.length
            : (origIdx + 0.5) / list.length;
          return { n, score, origIdx };
        });
        scored.sort((a, b) => a.score - b.score || a.origIdx - b.origIdx);
        ranks[r] = scored.map((s) => s.n);
        ranks[r].forEach((n, idx) => posMap.set(n.id, idx));
      }
    }

    // Step 3: Exact X per rank & Neighbor-Centered Zero-Overlap Y placement
    const sizeById = new Map();
    for (const n of nodes) {
      sizeById.set(n.id, { w: estimateNodeWidth(n), h: estimateNodeHeight(n, o) });
    }

    const rankMeta = [];
    let curX = L.padX;
    for (let r = 0; r <= maxRank; r++) {
      const list = ranks[r];
      const maxW = list.length ? Math.max(...list.map((n) => sizeById.get(n.id).w)) : 260;
      const stackH = list.reduce((acc, n) => acc + sizeById.get(n.id).h, 0) + Math.max(0, list.length - 1) * L.nodeGapY;
      rankMeta.push({ rank: r, x: r1(curX), w: maxW, stackH, nodes: list });
      if (list.length) curX += maxW + L.rankGapX;
    }

    const maxStackH = Math.max(240, ...rankMeta.map((rm) => rm.stackH));
    // Reserve clean top/bottom breathing space for any multi-rank bypass highways
    const topBaseY = L.padY + 26;
    const nodeRects = new Map();

    // First pass: place tallest rank(s) cleanly from topBaseY, others proportionally centered
    for (const rm of rankMeta) {
      const list = rm.nodes;
      if (!list.length) continue;
      // Place compact ranks near upper-middle (never buried at bottom of a tall column)
      const idealStart = rm.stackH >= maxStackH * 0.78
        ? topBaseY
        : topBaseY + Math.min(140, Math.max(0, (maxStackH - rm.stackH) * 0.32));
      let y = r1(idealStart);
      for (const n of list) {
        const sz = sizeById.get(n.id);
        nodeRects.set(n.id, {
          id: n.id,
          rank: rm.rank,
          node_type: n.node_type || n.kind || "module",
          x: rm.x,
          y: r1(y),
          w: sz.w,
          h: sz.h,
        });
        y += sz.h + L.nodeGapY;
      }
    }

    // Second pass: relax non-tall ranks toward average Y of their real upstream/downstream neighbors
    // while strictly enforcing zero overlap (>= nodeGapY)
    for (let iter = 0; iter < 2; iter++) {
      for (const rm of rankMeta) {
        const list = rm.nodes;
        if (!list.length || rm.stackH >= maxStackH * 0.85) continue;
        const desired = list.map((n) => {
          const rect = nodeRects.get(n.id);
          const nbrIds = [...(spineIn.get(n.id) || []), ...(spineAdj.get(n.id) || [])];
          const centers = nbrIds
            .map((id) => nodeRects.get(id))
            .filter(Boolean)
            .map((r) => r.y + r.h / 2);
          if (!centers.length) return rect.y;
          const avgCenter = centers.reduce((a, b) => a + b, 0) / centers.length;
          return r1(Math.max(topBaseY, avgCenter - rect.h / 2));
        });
        // Sweep down: guarantee strict non-overlap
        let minY = topBaseY;
        for (let i = 0; i < list.length; i++) {
          const rect = nodeRects.get(list[i].id);
          const y = r1(Math.max(minY, desired[i]));
          rect.y = y;
          minY = y + rect.h + L.nodeGapY;
        }
        // If pushed beyond bottom bound, pull back up while keeping non-overlap
        const maxBottom = topBaseY + maxStackH;
        const lastRect = nodeRects.get(list[list.length - 1].id);
        if (lastRect.y + lastRect.h > maxBottom) {
          let cursor = maxBottom;
          for (let i = list.length - 1; i >= 0; i--) {
            const rect = nodeRects.get(list[i].id);
            rect.y = r1(Math.min(rect.y, cursor - rect.h));
            cursor = rect.y - L.nodeGapY;
          }
          // Re-clamp from topBaseY downward if rank stack itself > maxStackH
          minY = topBaseY;
          for (let i = 0; i < list.length; i++) {
            const rect = nodeRects.get(list[i].id);
            if (rect.y < minY) rect.y = r1(minY);
            minY = rect.y + rect.h + L.nodeGapY;
          }
        }
      }
    }

    const actualBottom = Math.max(
      topBaseY + 240,
      ...[...nodeRects.values()].map((r) => r.y + r.h)
    );
    const totalW = r1(Math.max(760, curX - L.rankGapX + L.padX));
    const totalH = r1(actualBottom + L.padY + 44);

    return {
      ranks: rankMeta,
      rankOf,
      maxRank,
      nodeRects,
      activeEdges: validEdges,
      width: totalW,
      height: totalH,
      topBaseY,
      actualBottom,
    };
  }

  // ==================== 3. 零穿卡正交圆角 + 跨层通道走线引擎 ====================

  function buildRoundedPath(rawPts, radius) {
    const pts = [];
    for (const p of rawPts) {
      if (!pts.length || Math.hypot(p.x - pts[pts.length - 1].x, p.y - pts[pts.length - 1].y) > 0.6) {
        pts.push({ x: r1(p.x), y: r1(p.y) });
      }
    }
    const clean = [];
    for (let i = 0; i < pts.length; i++) {
      if (i > 0 && i < pts.length - 1) {
        const a = clean[clean.length - 1];
        const b = pts[i];
        const c = pts[i + 1];
        if ((Math.abs(a.x - b.x) < 0.8 && Math.abs(b.x - c.x) < 0.8)
          || (Math.abs(a.y - b.y) < 0.8 && Math.abs(b.y - c.y) < 0.8)) {
          continue;
        }
      }
      clean.push(pts[i]);
    }
    if (clean.length < 2) return "";
    const rMax = radius || 10;
    let d = `M ${clean[0].x} ${clean[0].y}`;
    for (let i = 1; i < clean.length - 1; i++) {
      const prev = clean[i - 1];
      const cur = clean[i];
      const next = clean[i + 1];
      const v1x = cur.x - prev.x;
      const v1y = cur.y - prev.y;
      const l1 = Math.hypot(v1x, v1y);
      const v2x = next.x - cur.x;
      const v2y = next.y - cur.y;
      const l2 = Math.hypot(v2x, v2y);
      const rad = Math.min(rMax, l1 * 0.42, l2 * 0.42);
      if (rad < 1) {
        d += ` L ${cur.x} ${cur.y}`;
        continue;
      }
      const p1 = { x: r1(cur.x - (v1x / l1) * rad), y: r1(cur.y - (v1y / l1) * rad) };
      const p2 = { x: r1(cur.x + (v2x / l2) * rad), y: r1(cur.y + (v2y / l2) * rad) };
      d += ` L ${p1.x} ${p1.y} Q ${cur.x} ${cur.y} ${p2.x} ${p2.y}`;
    }
    const last = clean[clean.length - 1];
    d += ` L ${last.x} ${last.y}`;
    return d;
  }

  function findOpenHorizontalChannel(intermediateRects, preferredY, minPad) {
    // Check if there is a clear horizontal line y that doesn't intersect ANY intermediate card
    // Candidate y positions: gaps between sorted intervals + preferredY itself
    const intervals = intermediateRects
      .map((r) => [r.y - minPad, r.y + r.h + minPad])
      .sort((a, b) => a[0] - b[0]);
    const merged = [];
    for (const iv of intervals) {
      if (!merged.length || iv[0] > merged[merged.length - 1][1]) {
        merged.push([iv[0], iv[1]]);
      } else {
        merged[merged.length - 1][1] = Math.max(merged[merged.length - 1][1], iv[1]);
      }
    }
    const candidates = [];
    // Is preferredY itself clear?
    const isClear = (y) => !merged.some(([lo, hi]) => y > lo && y < hi);
    if (isClear(preferredY)) candidates.push(preferredY);
    for (let i = 0; i < merged.length - 1; i++) {
      const gapLo = merged[i][1];
      const gapHi = merged[i + 1][0];
      if (gapHi - gapLo >= 4) {
        candidates.push((gapLo + gapHi) / 2);
      }
    }
    if (!candidates.length) return null;
    candidates.sort((a, b) => Math.abs(a - preferredY) - Math.abs(b - preferredY));
    return r1(candidates[0]);
  }

  function routeWorkflowEdges(model, layout, opts) {
    const rects = layout.nodeRects;
    const rawEdges = arr(layout.activeEdges).length ? layout.activeEdges : arr(model.edges);

    const outGroups = new Map();
    const inGroups = new Map();
    const corridorGroups = new Map();

    const plans = [];
    rawEdges.forEach((e, idx) => {
      const ra = rects.get(e.from);
      const rb = rects.get(e.to);
      if (!ra || !rb) return;
      const rankSpan = rb.rank - ra.rank;
      const plan = {
        ...e,
        id: e.id || `wf-e-${idx + 1}`,
        relation: e.relation || e.kind || "dependency",
        ra,
        rb,
        rankSpan,
      };
      plans.push(plan);
      if (!outGroups.has(e.from)) outGroups.set(e.from, []);
      if (!inGroups.has(e.to)) inGroups.set(e.to, []);
      outGroups.get(e.from).push(plan);
      inGroups.get(e.to).push(plan);
      const ck = `${ra.rank}->${rb.rank}`;
      if (!corridorGroups.has(ck)) corridorGroups.set(ck, []);
      corridorGroups.get(ck).push(plan);
    });

    for (const list of outGroups.values()) {
      list.sort((a, b) => (a.rb.y + a.rb.h / 2) - (b.rb.y + b.rb.h / 2));
      list.forEach((p, i) => { p.outIdx = i; p.outCount = list.length; });
    }
    for (const list of inGroups.values()) {
      list.sort((a, b) => (a.ra.y + a.ra.h / 2) - (b.ra.y + b.ra.h / 2));
      list.forEach((p, i) => { p.inIdx = i; p.inCount = list.length; });
    }
    for (const list of corridorGroups.values()) {
      list.sort((a, b) => (a.ra.y + a.rb.y) - (b.ra.y + b.rb.y));
      list.forEach((p, i) => { p.laneIdx = i; p.laneCount = list.length; });
    }

    function portY(rect, idx, total) {
      const span = 0.22 + 0.56 * ((idx + 1) / (Math.max(1, total) + 1));
      return r1(rect.y + rect.h * span);
    }

    const usedChannels = [];
    let topBypassIdx = 0;
    let botBypassIdx = 0;
    const allRectsList = [...rects.values()];
    const midCanvasY = (layout.topBaseY + layout.actualBottom) / 2;

    const routed = plans.map((p) => {
      const ra = p.ra;
      const rb = p.rb;
      const y0 = portY(ra, p.outIdx, p.outCount);
      const y1 = portY(rb, p.inIdx, p.inCount);

      if (p.rankSpan === 1) {
        // Adjacent Left -> Right corridor: clean staggered orthogonal bus
        const xStart = r1(ra.x + ra.w);
        const xEnd = r1(rb.x);
        const corridorMin = xStart + 20;
        const corridorMax = xEnd - 20;
        const t = p.laneCount <= 1 ? 0.5 : (p.laneIdx + 1) / (p.laneCount + 1);
        const midX = r1(corridorMin + (corridorMax - corridorMin) * t);
        const pts = [{ x: xStart, y: y0 }, { x: midX, y: y0 }, { x: midX, y: y1 }, { x: xEnd, y: y1 }];
        return { ...p, isSkip: false, path: buildRoundedPath(pts, 10) };
      }

      if (p.rankSpan > 1) {
        // Multi-rank skip edge: find open horizontal corridor between intermediate cards OR route via top/bottom highway
        const xStart = r1(ra.x + ra.w);
        const xEnd = r1(rb.x);
        const interRects = allRectsList.filter((r) => r.rank > ra.rank && r.rank < rb.rank);
        const prefY = (y0 + y1) / 2;
        let chanY = findOpenHorizontalChannel(interRects, prefY, 10);

        if (chanY !== null) {
          // Slight vertical stagger if multiple skip edges share the same channel
          let overlapCount = 0;
          for (const prev of usedChannels) {
            if (Math.abs(prev.y - chanY) < 4 && !(prev.rEnd <= ra.rank || prev.rStart >= rb.rank)) {
              overlapCount += 1;
            }
          }
          const offset = overlapCount === 0 ? 0 : (overlapCount % 2 === 1 ? 1 : -1) * Math.ceil(overlapCount / 2) * 5;
          const candidateY = r1(chanY + offset);
          const stillClear = !interRects.some((r) => candidateY > r.y - 6 && candidateY < r.y + r.h + 6);
          if (stillClear) chanY = candidateY;
          usedChannels.push({ y: chanY, rStart: ra.rank, rEnd: rb.rank });
        } else {
          // Route cleanly via top or bottom highway (whichever is closer)
          if (prefY <= midCanvasY) {
            chanY = r1(Math.max(14, layout.topBaseY - 16 - (topBypassIdx++ % 6) * 8));
          } else {
            chanY = r1(layout.actualBottom + 16 + (botBypassIdx++ % 6) * 8);
          }
        }

        const exitX = r1(xStart + 22 + (p.outIdx % 4) * 11);
        const enterX = r1(xEnd - 22 - (p.inIdx % 4) * 11);
        const pts = [
          { x: xStart, y: y0 },
          { x: exitX, y: y0 },
          { x: exitX, y: chanY },
          { x: enterX, y: chanY },
          { x: enterX, y: y1 },
          { x: xEnd, y: y1 },
        ];
        return { ...p, isSkip: true, path: buildRoundedPath(pts, 11) };
      }

      // Same-rank or cyclic back edge: clean non-overlapping outer arc
      if (p.rankSpan === 0) {
        const xStart = r1(ra.x);
        const xEnd = r1(rb.x);
        const busX = r1(Math.min(xStart, xEnd) - 22 - (p.laneIdx % 5) * 9);
        const pts = [{ x: xStart, y: y0 }, { x: busX, y: y0 }, { x: busX, y: y1 }, { x: xEnd, y: y1 }];
        return { ...p, isSkip: true, path: buildRoundedPath(pts, 9) };
      }

      // Back edge (rb.rank < ra.rank): route gently along top highway
      const xStart = r1(ra.x + ra.w);
      const xEnd = r1(rb.x);
      const exitX = r1(xStart + 24);
      const enterX = r1(xEnd - 24);
      const backY = r1(Math.max(12, layout.topBaseY - 18 - (topBypassIdx++ % 5) * 8));
      const pts = [
        { x: xStart, y: y0 },
        { x: exitX, y: y0 },
        { x: exitX, y: backY },
        { x: enterX, y: backY },
        { x: enterX, y: y1 },
        { x: xEnd, y: y1 },
      ];
      return { ...p, isSkip: true, isBack: true, path: buildRoundedPath(pts, 10) };
    });

    // Ensure canvas height covers any bottom bypass highways cleanly
    if (botBypassIdx > 0) {
      layout.height = r1(Math.max(layout.height, layout.actualBottom + 24 + Math.min(botBypassIdx, 6) * 9 + 34));
    }
    return routed;
  }

  // ==================== 4. 上下游完整结合链路高亮（BFS 祖先 + 后代） ====================

  function computeLineage(model, focus, edges) {
    if (!focus || !focus.id || focus.type === "overview") return null;
    let seedNodeId = focus.id;
    if (focus.type === "task") {
      seedNodeId = (model.taskToNodeId && model.taskToNodeId.get(focus.id)) || focus.id;
    }
    if (!model.nodeById || !model.nodeById.has(seedNodeId)) return null;

    const upAdj = new Map();
    const downAdj = new Map();
    const edgeList = edges || arr(model.edges);
    for (const e of edgeList) {
      if (!e || !e.from || !e.to) continue;
      if (!downAdj.has(e.from)) downAdj.set(e.from, []);
      if (!upAdj.has(e.to)) upAdj.set(e.to, []);
      downAdj.get(e.from).push(e.to);
      upAdj.get(e.to).push(e.from);
    }

    const upstream = new Set();
    const downstream = new Set();
    const walk = (adj, bucketSet) => {
      const q = [seedNodeId];
      while (q.length) {
        const cur = q.shift();
        for (const nxt of adj.get(cur) || []) {
          if (nxt !== seedNodeId && !bucketSet.has(nxt)) {
            bucketSet.add(nxt);
            q.push(nxt);
          }
        }
      }
    };
    walk(upAdj, upstream);
    walk(downAdj, downstream);
    const nodes = new Set([seedNodeId, ...upstream, ...downstream]);
    return { seedNodeId, nodes, upstream, downstream };
  }

  // ==================== 5. 实时岗位工作位看板 HTML ====================

  function renderSlotSquares(used, limit, projectUsed) {
    if (limit === null || limit === undefined || limit <= 0) return "";
    const capped = Math.min(limit, 12);
    const out = [];
    for (let i = 0; i < capped; i++) {
      if (i < projectUsed) {
        out.push(`<span class="wf-slot-cell is-active" title="当前项目正在使用此工位"></span>`);
      } else if (i < used) {
        out.push(`<span class="wf-slot-cell is-other" title="其他项目占用此工位"></span>`);
      } else {
        out.push(`<span class="wf-slot-cell is-free" title="空闲工位（可接新任务）"></span>`);
      }
    }
    return `<div class="wf-slot-bar" aria-hidden="true">${out.join("")}</div>`;
  }

  function renderStationBoardHtml(stationBoard, opts) {
    if (!stationBoard || !Array.isArray(stationBoard.stations) || !stationBoard.stations.length) {
      return "";
    }
    const o = opts || {};
    const collapsed = Boolean(o.stationsCollapsed);
    const total = stationBoard.total || { used: 0, limit: 10, free: 10, is_full: false };
    const sourceBadge =
      stationBoard.source === "execution_live"
        ? `<span class="wf-source-pill is-live" title="直接连接第三层执行层实时并发槽位与在研任务">● 执行层实时</span>`
        : stationBoard.source === "orchestrator_e12"
          ? `<span class="wf-source-pill" title="来自最近一次执行层 E12 容量回报">◉ 最近执行回报</span>`
          : `<span class="wf-source-pill" title="执行层未直连，当前基于编排层任务状态统计">○ 编排层视图</span>`;

    const totalText = total.limit != null
      ? (total.is_full
        ? `<span class="wf-cap-pill is-full" title="全局并发执行槽位上限 ${total.limit}，各岗位子上限共享全局预算">全局工位已满 ${total.used}/${total.limit}</span>`
        : `<span class="wf-cap-pill ${total.used > 0 ? "is-busy" : "is-free"}" title="全局并发执行槽位上限 ${total.limit}，各岗位子上限共享全局预算">全局工位 ${total.used}/${total.limit} · 空余 ${total.free} 位</span>`)
      : "";

    const producerStations = stationBoard.stations.filter((s) => s.kind === "producer");
    const observerStations = stationBoard.stations.filter((s) => s.kind !== "producer");

    const cardsHtml = producerStations.map((st) => {
      const limit = st.limit;
      const used = Number(st.used || 0);
      const free = st.free != null ? Number(st.free) : (limit != null ? Math.max(0, limit - used) : null);
      const isFull = Boolean(st.is_full);
      const badgeText = isFull
        ? `已满 ${used}/${limit}`
        : used > 0
          ? `占用 ${used}/${limit} · 空余 ${free}`
          : limit != null
            ? `空余 ${limit}/${limit}`
            : `运行 ${used}`;
      const badgeCls = isFull ? "is-full" : used > 0 ? "is-busy" : "is-free";
      const activeTasks = arr(st.active_tasks);
      const queuedTasks = arr(st.queued_tasks);
      const activeHtml = activeTasks.length
        ? `<ul class="wf-st-active-list">${activeTasks.slice(0, 4).map((t) => {
            const targetTid = t.task_id || t.item_id;
            return `<li><button type="button" class="wf-st-task-btn" data-wf-jump-task="${esc(targetTid)}" title="点击在下方 DAG 中高亮定位：${esc(t.title || targetTid)}（${esc(targetTid)}）">
              <span class="wf-pulse-dot"></span>
              <span class="wf-st-task-title">${esc(t.title || targetTid)}</span>
              <span class="wf-st-task-stage">${esc(t.stage_zh || "运行中")}</span>
            </button></li>`;
          }).join("")}</ul>`
        : `<div class="wf-st-idle">${st.other_projects_used > 0 ? `其他项目占用 ${st.other_projects_used} 位` : "当前空闲 · 有空余工作位"}</div>`;
      const queuedTip = queuedTasks.length
        ? queuedTasks.slice(0, 6).map((q) => `${q.title || q.task_id}（${q.wait_reason || "排队"}）`).join("\n")
        : "当前无排队任务";
      return `<article class="wf-station-card ${badgeCls}" data-wf-station="${esc(st.station_id)}" data-station-full="${isFull ? "1" : "0"}">
        <div class="wf-st-head">
          <span class="wf-st-name"><i class="wf-st-suit" aria-hidden="true">${esc(st.suit || "◆")}</i>${esc(st.label)}</span>
          <span class="wf-cap-pill ${badgeCls}">${esc(badgeText)}</span>
        </div>
        ${renderSlotSquares(used, limit, Number(st.project_used || 0))}
        <div class="wf-st-body">${activeHtml}</div>
        <div class="wf-st-foot">
          <span title="${esc(queuedTip)}">排队 ${queuedTasks.length}</span>
          <span>已解决 ${Number(st.done_count || 0)}</span>
          ${Number(st.failed_count || 0) > 0 ? `<span class="wf-st-err">异常 ${st.failed_count}</span>` : ""}
        </div>
      </article>`;
    }).join("");

    const observerHtml = observerStations.map((st) => {
      const act = arr(st.active_tasks);
      const extra = st.summary && st.summary.expected_total
        ? `已合流 ${st.summary.expected_merged || 0}/${st.summary.expected_total} 组`
        : (st.pending_review_count ? `待确认 ${st.pending_review_count} 项` : `运行中 ${st.used || 0}`);
      const activeBtns = act.slice(0, 3).map((t) =>
        `<button type="button" class="wf-obs-task-chip" data-wf-jump-task="${esc(t.task_id || t.item_id)}" title="点击定位任务">${esc(t.title || t.task_id)} · ${esc(t.stage_zh || "处理中")}</button>`
      ).join("");
      return `<div class="wf-observer-chip" data-wf-station="${esc(st.station_id)}">
        <span class="wf-obs-name">${esc(st.suit || "◎")} ${esc(st.label)}</span>
        <span class="wf-obs-meta">${esc(extra)}</span>
        ${activeBtns}
      </div>`;
    }).join("");

    return `<section class="wf-stations-panel${collapsed ? " is-collapsed" : ""}" data-wf-stations="1" aria-label="实时岗位工作位看板">
      <div class="wf-stations-head">
        <div class="wf-stations-title">
          <strong>岗位工作位实时监控</strong>
          ${totalText}
          ${sourceBadge}
          ${observerHtml ? `<div class="wf-observers-inline">${observerHtml}</div>` : ""}
        </div>
        <button type="button" class="wf-mini-btn" data-wf-toggle-stations="1">${collapsed ? "展开工作位 ▾" : "收起工作位 ▴"}</button>
      </div>
      ${collapsed ? "" : `<div class="wf-stations-grid">${cardsHtml}</div>`}
    </section>`;
  }

  // ==================== 6. 无框架自由 DAG 节点与画布渲染 ====================

  function renderNodeHtml(node, rect, ctx) {
    const nt = node.node_type || node.kind || "module";
    const isSelected = ctx.focusNodeId === node.id;
    const inLineage = ctx.lineage ? ctx.lineage.nodes.has(node.id) : true;
    const statusMatch = ctx.statusFilter === "all"
      || node.status_bucket === ctx.statusFilter
      || (Array.isArray(node.tasks) && node.tasks.some((t) => t.status_bucket === ctx.statusFilter));
    const dimmed = (ctx.lineage && !inLineage) || !statusMatch;
    const nodeBk = node.status_bucket || "queued";
    const nodeQueuedCls = nodeBk === "queued" ? (node.queued_kind || queuedVisualKindForNode(node)) : "";
    const nodeBadgeLabel = nodeBk === "queued"
      ? (nodeQueuedCls === "is-untouched" ? "未开始" : "待办")
      : (node.status_bucket_label || bucketLabel(nodeBk));
    const cls = [
      "wf-node",
      `wf-type-${nt}`,
      `bk-${nodeBk}`,
      nodeQueuedCls,
      isSelected ? "is-selected" : "",
      ctx.lineage && inLineage && !isSelected ? "is-lineage" : "",
      dimmed ? "is-dimmed" : "",
    ].filter(Boolean).join(" ");
    const style = `left:${rect.x}px;top:${rect.y}px;width:${rect.w}px;height:${rect.h}px;`;

    if (nt === "bootstrap") {
      const rows = arr(node.tasks).slice(0, 4).map((t) => {
        const tq = t.status_bucket === "queued" ? (t.queued_kind || queuedVisualKindForTask(t)) : "";
        const tLbl = t.status_bucket === "queued" ? (tq === "is-untouched" ? "未开始" : "待办") : (t.state_label || t.status_bucket_label);
        return `
        <button type="button" class="wf-task-row bk-${t.status_bucket}${tq ? ` ${tq}` : ""}${ctx.focusTaskId === t.task_id ? " is-selected" : ""}" data-wf-task="${esc(t.task_id)}" title="${esc(`${t.task_id} · ${t.title} · ${tLbl}`)}">
          <span class="wf-bk-dot bk-${t.status_bucket}${tq ? ` ${tq}` : ""}"></span>
          <span class="wf-task-title">${esc(t.title)}</span>
          <span class="wf-task-st bk-${t.status_bucket}${tq ? ` ${tq}` : ""}">${esc(tLbl)}</span>
        </button>`;
      }).join("");
      return `<article class="${cls}" data-wf-node="${esc(node.id)}" data-wf-type="bootstrap" data-wf-rank="${rect.rank}" style="${style}" tabindex="0" role="button">
        <header class="wf-node-head">
          <span class="wf-node-code">起点 · TECH</span>
          <span class="wf-bk-badge bk-${nodeBk}${nodeQueuedCls ? ` ${nodeQueuedCls}` : ""}">${esc(nodeBadgeLabel)}</span>
        </header>
        <div class="wf-node-title">${esc(node.title)}</div>
        <div class="wf-node-sub">${esc(node.subtitle || "")}</div>
        <div class="wf-task-list">${rows}</div>
      </article>`;
    }

    if (nt === "module") {
      const isCollapsed = Boolean(ctx.collapsed[node.id]);
      const tasks = arr(node.tasks);
      const isExpandedList = Boolean(ctx.expandedLists[node.id]);
      const visTasks = isCollapsed ? [] : (isExpandedList ? tasks : tasks.slice(0, LAYOUT.maxVisibleTasksDefault));
      const hiddenCount = isCollapsed ? 0 : Math.max(0, tasks.length - visTasks.length);
      const combines = arr(node.combines_from);
      const combineHtml = combines.length
        ? `<div class="wf-combine-row" title="本模块结合了以下上游模块产出的状态/事件/契约">
            <span class="wf-combine-lbl">结合</span>
            ${combines.slice(0, 5).map((c) =>
              `<button type="button" class="wf-combine-chip rel-${esc(c.relation || "combine")} bk-${esc(c.status_bucket || "queued")}" data-wf-jump-node="${esc(c.id)}" title="${esc(`点击定位上游模块 ${c.id}（${c.title || c.id}）：${c.rationale || ""}`)}">← ${esc(c.id)}</button>`
            ).join("")}
            ${combines.length > 5 ? `<span class="wf-combine-more">+${combines.length - 5}</span>` : ""}
          </div>`
        : "";
      const rows = isCollapsed
        ? `<div class="wf-collapsed-hint">已收起 ${tasks.length} 项小任务（已完成 ${node.done}/${node.total}）</div>`
        : (visTasks.length
          ? visTasks.map((t) => {
              const tDim = ctx.statusFilter !== "all" && t.status_bucket !== ctx.statusFilter;
              const tq = t.status_bucket === "queued" ? (t.queued_kind || queuedVisualKindForTask(t)) : "";
              const tLbl = t.status_bucket === "queued" ? (tq === "is-untouched" ? "未开始" : "待办") : (t.state_label || t.status_bucket_label);
              return `<button type="button" class="wf-task-row bk-${t.status_bucket}${tq ? ` ${tq}` : ""}${ctx.focusTaskId === t.task_id ? " is-selected" : ""}${tDim ? " is-dimmed" : ""}" data-wf-task="${esc(t.task_id)}" title="${esc(`${t.task_id} · ${t.title} · ${t.discipline_label || ""} · ${tLbl}`)}">
                <span class="wf-bk-dot bk-${t.status_bucket}${tq ? ` ${tq}` : ""}"></span>
                <span class="wf-disc-tag disc-${esc(t.discipline || "system")}">${esc(t.discipline_label || "")}</span>
                <span class="wf-task-title">${esc(t.title)}</span>
                <span class="wf-task-st bk-${t.status_bucket}${tq ? ` ${tq}` : ""}">${esc(tLbl)}</span>
              </button>`;
            }).join("")
          : `<div class="wf-collapsed-hint">尚未拆解子任务</div>`);
      const moreBtn = hiddenCount > 0
        ? `<button type="button" class="wf-more-tasks-btn" data-wf-expand-tasks="${esc(node.id)}">+ 展开其余 ${hiddenCount} 项任务</button>`
        : "";
      return `<article class="${cls}" data-wf-node="${esc(node.id)}" data-wf-type="module" data-wf-rank="${rect.rank}" style="${style}" tabindex="0" role="button">
        <header class="wf-node-head">
          <span class="wf-node-code">${esc(node.id)}</span>
          <div class="wf-head-tags">
            ${node.core ? `<span class="wf-tag-core">核心</span>` : ""}
            ${node.pilot_role === "pilot" ? `<span class="wf-tag-pilot">试点</span>` : ""}
            <span class="wf-bk-badge bk-${nodeBk}${nodeQueuedCls ? ` ${nodeQueuedCls}` : ""}">${esc(nodeBadgeLabel)}</span>
            <button type="button" class="wf-collapse-icon" data-wf-collapse="${esc(node.id)}" title="${isCollapsed ? "展开任务" : "收起任务"}">${isCollapsed ? "▸" : "▾"}</button>
          </div>
        </header>
        <div class="wf-node-title" title="${esc(node.title)}">${esc(node.title)}</div>
        ${combineHtml}
        <div class="wf-node-prog">
          <div class="wf-prog-bar"><i class="bk-${nodeBk}${nodeQueuedCls ? ` ${nodeQueuedCls}` : ""}" style="width:${clamp(Number(node.progress_pct || 0), 0, 100)}%"></i></div>
          <span class="wf-prog-num">${node.done || 0}/${node.total || 0}</span>
        </div>
        <div class="wf-task-list">${rows}${moreBtn}</div>
      </article>`;
    }

    if (nt === "module_merge" || nt === "xintegr" || nt === "join") {
      const sources = arr(node.constituents).length
        ? arr(node.constituents)
        : (arr(node.source_modules).length
          ? arr(node.source_modules)
          : arr(node.source_module_ids).map((mid) => ({ id: mid, module_id: mid, title: mid, status_bucket: "queued" })));
      const kindLabel = nt === "module_merge" ? "模块合并" : (nt === "xintegr" ? "跨模块联调" : "结合节点");
      const srcChips = sources.map((sm) => {
        const sid = sm.id || sm.module_id;
        return `<button type="button" class="wf-src-chip bk-${sm.status_bucket || "queued"}" data-wf-jump-node="${esc(sid)}" title="${esc(`点击定位：${sm.title || sid}`)}">${esc(sid)}</button>`;
      }).join(`<span class="wf-plus" aria-hidden="true">+</span>`);
      const subText = nt === "module_merge" || nt === "join"
        ? `结合 ${sources.length} 个上游模块（${node.done_modules || 0}/${sources.length} 已就绪）`
        : `${arr(node.checks).length ? `核验项 ${arr(node.checks).length} 条` : "跨模块联调核验"}`;
      return `<article class="${cls}" data-wf-node="${esc(node.id)}" data-wf-type="${esc(nt)}" data-wf-rank="${rect.rank}" style="${style}" tabindex="0" role="button">
        <header class="wf-node-head">
          <span class="wf-node-code">${esc(kindLabel)} · ${esc(node.id)}</span>
          <span class="wf-bk-badge bk-${nodeBk}${nodeQueuedCls ? ` ${nodeQueuedCls}` : ""}">${esc(nodeBadgeLabel)}</span>
        </header>
        <div class="wf-node-title" title="${esc(node.title)}">${esc(node.title)}</div>
        <div class="wf-merge-sources">${srcChips || `<span class="wf-node-sub">待关联模块</span>`}</div>
        <div class="wf-node-sub">${esc(subText)}</div>
      </article>`;
    }

    if (nt === "runtime_merge") {
      const pct = node.total_groups ? Math.round(((node.merged_groups || 0) / node.total_groups) * 100) : 0;
      return `<article class="${cls}" data-wf-node="${esc(node.id)}" data-wf-type="runtime_merge" data-wf-rank="${rect.rank}" style="${style}" tabindex="0" role="button">
        <header class="wf-node-head">
          <span class="wf-node-code">总合流 · RUNTIME</span>
          <span class="wf-bk-badge bk-${nodeBk}${nodeQueuedCls ? ` ${nodeQueuedCls}` : ""}">${esc(nodeBadgeLabel)}</span>
        </header>
        <div class="wf-node-title">${esc(node.title)}</div>
        <div class="wf-node-sub">${esc(node.subtitle || "")}</div>
        <div class="wf-node-prog">
          <div class="wf-prog-bar"><i class="bk-${nodeBk}${nodeQueuedCls ? ` ${nodeQueuedCls}` : ""}" style="width:${pct}%"></i></div>
          <span class="wf-prog-num">${node.merged_groups || 0}/${node.total_groups || 0} 组</span>
        </div>
        ${node.head_commit_short ? `<div class="wf-node-sub">基线提交 <code>${esc(node.head_commit_short)}</code></div>` : ""}
      </article>`;
    }

    // Deliverable terminal node
    const qaLine = node.qa_passed === true
      ? (node.verification_mode === "real" ? "✓ 真实验收通过" : "⚠ 非真实验收（Mock）")
      : node.qa_passed === false
        ? "✕ 终检未通过"
        : "等待全部上游合流后终检";
    const delivBadgeLabel = nodeBk === "queued"
      ? (nodeQueuedCls === "is-untouched" ? "未开始" : "待办")
      : (node.state_label || nodeBadgeLabel);
    return `<article class="${cls}" data-wf-node="${esc(node.id)}" data-wf-type="deliverable" data-wf-rank="${rect.rank}" style="${style}" tabindex="0" role="button">
      <header class="wf-node-head">
        <span class="wf-node-code">✦ 最终交付产物</span>
        <span class="wf-bk-badge bk-${nodeBk}${nodeQueuedCls ? ` ${nodeQueuedCls}` : ""}">${esc(delivBadgeLabel)}</span>
      </header>
      <div class="wf-node-title">${esc(node.project_name || node.title)}</div>
      <div class="wf-deliv-meta">
        <span>引擎：<strong>${esc(node.engine_label || "—")}</strong></span>
        <span>版本：<strong>${esc(node.spec_version || "v1.0.0")}</strong></span>
      </div>
      <div class="wf-deliv-summary">${esc(node.artifact_summary || "")}</div>
      <div class="wf-deliv-qa">${esc(qaLine)}${node.real_entry_passed === true ? " · 真实入口通过" : ""}</div>
    </article>`;
  }

  function renderEdgesSvgHtml(layout, edges, ctx) {
    const defs = `<defs>${Object.entries(RELATION_META).map(([k, meta]) =>
      `<marker id="wf-arrow-${k}" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="6.5" markerHeight="6.5" orient="auto-start-reverse"><path d="M 0 1.2 L 9 5 L 0 8.8 z" fill="${meta.color}"></path></marker>`
    ).join("")}</defs>`;
    const paths = edges.map((e) => {
      const inLin = ctx.lineage
        ? (ctx.lineage.nodes.has(e.from) && ctx.lineage.nodes.has(e.to))
        : false;
      const touchesFocus = ctx.focusNodeId && (e.from === ctx.focusNodeId || e.to === ctx.focusNodeId);
      const dimmed = Boolean(ctx.lineage) && !inLin;
      const rel = RELATION_META[e.relation] ? e.relation : "dependency";
      const nodeMap = ctx && ctx.model && ctx.model.nodeById;
      const fromNode = nodeMap ? nodeMap.get(e.from) : null;
      const toNode = nodeMap ? nodeMap.get(e.to) : null;
      const touchesRunning = Boolean(
        (fromNode && fromNode.status_bucket === "running")
        || (toNode && toNode.status_bucket === "running")
      );
      const isUntouchedEdge = Boolean(
        fromNode && toNode
        && fromNode.status_bucket === "queued" && fromNode.queued_kind === "is-untouched"
        && toNode.status_bucket === "queued" && toNode.queued_kind === "is-untouched"
      );
      const cls = [
        "wf-edge",
        `wf-edge-${rel}`,
        e.isSkip ? "is-skip" : "is-direct",
        e.isBack || e.is_cyclic_back ? "is-back" : "",
        touchesRunning ? "is-active-flow" : "",
        isUntouchedEdge ? "is-untouched" : "",
        inLin ? "is-lineage" : "",
        touchesFocus ? "is-direct-focus" : "",
        dimmed ? "is-dimmed" : "",
      ].filter(Boolean).join(" ");
      const tip = e.label || `${e.from} → ${e.to}`;
      return `<g class="${cls}" data-wf-edge="${esc(e.id)}" data-wf-from="${esc(e.from)}" data-wf-to="${esc(e.to)}" data-wf-rel="${esc(rel)}">
        <title>${esc(tip)}</title>
        <path class="wf-edge-hit" d="${e.path}"></path>
        <path class="wf-edge-line" d="${e.path}" marker-end="url(#wf-arrow-${rel})"></path>
      </g>`;
    }).join("");
    return `<svg class="wf-edges-svg" xmlns="http://www.w3.org/2000/svg" width="${layout.width}" height="${layout.height}" viewBox="0 0 ${layout.width} ${layout.height}" aria-hidden="true">${defs}${paths}</svg>`;
  }

  function renderFocusRelationBar(model, lineage, focusNodeId) {
    if (!focusNodeId || !lineage) return "";
    const node = model.nodeById && model.nodeById.get(focusNodeId);
    if (!node) return "";
    const upIds = [...lineage.upstream].filter((id) => id !== "BOOTSTRAP");
    const downIds = [...lineage.downstream];
    const directCombine = arr(node.combines_from);
    const upText = directCombine.length
      ? `直接结合：${directCombine.map((c) => c.id).join(" + ")}`
      : (upIds.length ? `上游依赖：${upIds.slice(0, 6).join("、")}${upIds.length > 6 ? "…" : ""}` : "起点节点（无上游模块）");
    const downText = downIds.length
      ? `流向：${downIds.slice(0, 6).join(" → ")}${downIds.length > 6 ? "…" : ""}`
      : "终态节点";
    return `<div class="wf-focus-banner" data-wf-focus-banner="1">
      <span class="wf-focus-name">当前链路：<strong>${esc(node.id)}</strong> · ${esc(node.title || "")}</span>
      <span class="wf-focus-rel">${esc(upText)}</span>
      <span class="wf-focus-sep">｜</span>
      <span class="wf-focus-rel">${esc(downText)}</span>
    </div>`;
  }

  function renderWorkflowDagHtml(model, opts) {
    if (!model) return "";
    const o = opts || {};
    const zoom = clamp(Number(o.zoom) || 1, LAYOUT.zoomMin, LAYOUT.zoomMax);
    const statusFilter = ["all", "resolved", "running", "queued", "blocked"].includes(o.statusFilter) ? o.statusFilter : "all";
    const showFineXintegr = Boolean(o.showFineXintegr);
    const showCombineEdges = o.showCombineEdges !== false; // 默认开启：模块间结合关联默认可见
    const collapsed = o.collapsed || {};
    const expandedLists = o.expandedLists || {};
    const focus = o.focus || null;

    const layout = computeGeneralDagLayout(model, { collapsed, expandedLists, showFineXintegr, showCombineEdges });
    const edges = routeWorkflowEdges(model, layout, { showFineXintegr, showCombineEdges });
    const lineage = computeLineage(model, focus, edges);
    const focusNodeId = focus ? (focus.type === "task" ? (model.taskToNodeId.get(focus.id) || focus.id) : focus.id) : "";
    const focusTaskId = focus && focus.type === "task" ? focus.id : "";
    const ctx = { model, collapsed, expandedLists, statusFilter, lineage, focusNodeId, focusTaskId };

    // Pure open DAG canvas: ZERO hardcoded column frames or fixed stage headers!
    const nodesHtml = layout.ranks.flatMap((rm) =>
      rm.nodes.map((n) => renderNodeHtml(n, layout.nodeRects.get(n.id), ctx))
    ).join("");
    const svgHtml = renderEdgesSvgHtml(layout, edges, ctx);

    const counts = model.live_counts || model.counts || { resolved: 0, running: 0, queued: 0, blocked: 0, queued_ready: 0, queued_untouched: 0, total_tasks: 0 };
    const queuedReady = Number(counts.queued_ready || 0);
    const queuedUntouched = Number(counts.queued_untouched || 0);
    const queuedBtnLabel = queuedReady > 0 && queuedUntouched > 0
      ? `待办 ${queuedReady} · 未开始 ${queuedUntouched}`
      : (queuedUntouched > 0 && queuedReady === 0
        ? `未开始 ${queuedUntouched}`
        : `待办 ${counts.queued || 0}`);
    const filterBtns = [
      ["all", `全部 ${counts.total_tasks || 0}`],
      ["resolved", `已完成 ${counts.resolved || 0}`],
      ["running", `正在制作 ${counts.running || 0}`],
      ["queued", queuedBtnLabel],
      ["blocked", `异常/待审 ${counts.blocked || 0}`],
    ].map(([k, lbl]) =>
      `<button type="button" class="wf-filter-btn bk-${k}${statusFilter === k ? " is-active" : ""}" data-wf-filter="${k}">${esc(lbl)}</button>`
    ).join("");

    const combineCount = arr(model.edges).filter((e) => ["combine", "arbitration", "contract"].includes(e.relation || e.kind)).length;
    const fineCount = arr(model.fine_xintegr).length;
    const depthCount = layout.maxRank + 1;
    const stationHtml = renderStationBoardHtml(model.station_board, { stationsCollapsed: o.stationsCollapsed });
    const focusBannerHtml = renderFocusRelationBar(model, lineage, focusNodeId);

    return `<div class="wf-root" data-wf-root="1" data-wf-active-filter="${esc(statusFilter)}" data-wf-depth="${depthCount}">
      ${stationHtml}
      <div class="wf-toolbar">
        <div class="wf-filter-group" role="group" aria-label="任务状态筛选">${filterBtns}</div>
        <div class="wf-toggles-group">
          <span class="wf-dag-stat-pill" title="完全由图拓扑依赖自动推导的动态 DAG 层数与关联边数">自由 DAG · ${layout.nodeRects.size} 节点 · ${edges.length} 关联 · ${depthCount} 层</span>
          ${combineCount > 0 ? `<button type="button" class="wf-mini-btn${showCombineEdges ? " is-active" : ""}" data-wf-toggle-soft="1" title="显示或隐藏模块间契约结合与仲裁关联边">模块结合边 (${combineCount})</button>` : ""}
          ${fineCount > 0 ? `<button type="button" class="wf-mini-btn${showFineXintegr ? " is-active" : ""}" data-wf-toggle-fine="1" title="展开/隐藏细粒度跨模块联调占位节点">联调细项 (${fineCount})</button>` : ""}
          ${focus ? `<button type="button" class="wf-mini-btn" data-wf-clear-focus="1">取消链路高亮</button>` : ""}
        </div>
        <div class="wf-zoom-group" role="group" aria-label="画布缩放">
          <button type="button" class="wf-mini-btn" data-wf-zoom="out" title="缩小">−</button>
          <span class="wf-zoom-val" data-wf-zoom-label="1">${Math.round(zoom * 100)}%</span>
          <button type="button" class="wf-mini-btn" data-wf-zoom="in" title="放大">＋</button>
          <button type="button" class="wf-mini-btn" data-wf-zoom="fit" title="适应全图">适应</button>
          <button type="button" class="wf-mini-btn" data-wf-toggle-all-tasks="1" title="展开或收起全部模块任务">${Object.values(collapsed).some(Boolean) ? "展开任务" : "收起任务"}</button>
        </div>
      </div>
      ${focusBannerHtml}
      <div class="wf-canvas-viewport" data-wf-viewport="1" tabindex="0">
        <div class="wf-canvas-sizer" data-wf-sizer="1" style="width:${Math.round(layout.width * zoom)}px;height:${Math.round(layout.height * zoom)}px;">
          <div class="wf-world" data-wf-world="1" data-world-w="${layout.width}" data-world-h="${layout.height}" style="width:${layout.width}px;height:${layout.height}px;transform:scale(${zoom});transform-origin:0 0;">
            ${svgHtml}
            ${nodesHtml}
          </div>
        </div>
        <div class="wf-canvas-legend" aria-hidden="true">
          <span class="wf-leg-state"><i class="wf-leg-swatch bk-running"></i>正在制作</span>
          <span class="wf-leg-state"><i class="wf-leg-swatch bk-queued is-ready-todo"></i>待办</span>
          <span class="wf-leg-state"><i class="wf-leg-swatch bk-queued is-untouched"></i>未开始</span>
          <span class="wf-leg-state"><i class="wf-leg-swatch bk-resolved"></i>已完成</span>
          <span class="wf-leg-state"><i class="wf-leg-swatch bk-blocked"></i>异常/待审</span>
          <span class="wf-leg-sep">|</span>
          <span><i class="wf-leg-line k-dispatch"></i>启动分发</span>
          <span><i class="wf-leg-line k-dependency"></i>硬依赖</span>
          <span><i class="wf-leg-line k-combine"></i>模块契约结合</span>
          <span><i class="wf-leg-line k-arbitration"></i>仲裁结合</span>
          <span><i class="wf-leg-line k-merge"></i>模块合并</span>
          <span><i class="wf-leg-line k-deliver"></i>总合流与交付</span>
          <span class="wf-leg-sep">|</span>
          <span>按真实 DAG 依赖自动排布 · 点击任意模块/任务/「← 上游」高亮完整结合链路 · 拖拽平移 · Ctrl+滚轮缩放</span>
        </div>
      </div>
    </div>`;
  }

  return {
    LAYOUT,
    BUCKET_META,
    RELATION_META,
    statusBucket,
    bucketLabel,
    buildWorkflowModel,
    computeGeneralDagLayout,
    computeLeftToRightLayout: computeGeneralDagLayout,
    routeWorkflowEdges,
    computeLineage,
    renderStationBoardHtml,
    renderWorkflowDagHtml,
  };
});
