import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import vm from "node:vm";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(__dirname, "..");

function loadAgentChat() {
  const code = fs.readFileSync(path.join(repoRoot, "studio_frontend", "agent_chat.js"), "utf8");
  const context = {
    globalThis: null,
    console,
    Date,
    Map,
    Set,
    Array,
    Object,
    Number,
    String,
    Boolean,
    Math,
    RegExp,
    JSON,
  };
  context.globalThis = context;
  vm.runInNewContext(code, context, { filename: "agent_chat.js" });
  return context.__studioAgentChat__;
}

const api = loadAgentChat();
assert.ok(api, "agent_chat.js must export globalThis.__studioAgentChat__");

const FORBIDDEN_PATTERNS = [
  /PENDING_GOD/,
  /TECH_REJECTED/,
  /SCREEN_REJECTED/,
  /MILESTONE_ACTIVE/,
  /NO_VERDICT/,
  /TG-BOOTSTRAP-TECH/,
  /exec-protocol\/v2/i,
  /ERR_[A-Z0-9_]+/,
  /Traceback/i,
  /[0-9a-f]{32,64}/i,
  /\bSYS-002\b/,
];

function assertNoRawCodes(text, label) {
  for (const re of FORBIDDEN_PATTERNS) {
    assert.ok(!re.test(text), `[${label}] leaked raw internal token ${re} in: ${text}`);
  }
}

const taskTitleMap = new Map([
  ["SYS-002", "铸币工位核心状态机"],
  ["ART-001", "主界面牌桌插画"],
  ["AUD-001", "翻牌与结算音效"],
  ["XINTEG-STATIC-01", "核心接口静态联调"],
]);
const groupTitleMap = new Map([
  ["TG-BOOTSTRAP-TECH", "技术底座初始化"],
  ["TG-COIN-CORE", "铸币核心模块"],
]);
const ctx = { taskTitleMap, groupTitleMap };

// 1. Visibility rules
assert.equal(
  api.shouldShowChatShell({ activeLayer: "deliberation", activeProjectId: "p1", modelsOverlayOpen: false, pluginsOverlayOpen: false }),
  false,
  "Must hide on L1 deliberation layer"
);
assert.equal(
  api.shouldShowChatShell({ activeLayer: "orchestrator", activeProjectId: "", modelsOverlayOpen: false, pluginsOverlayOpen: false }),
  false,
  "Must hide when no active projectId"
);
assert.equal(
  api.shouldShowChatShell({ activeLayer: "execution", activeProjectId: "p1", modelsOverlayOpen: true, pluginsOverlayOpen: false }),
  false,
  "Must hide when model center overlay is open"
);
assert.equal(
  api.shouldShowChatShell({ activeLayer: "orchestrator", activeProjectId: "p1", modelsOverlayOpen: false, pluginsOverlayOpen: true }),
  false,
  "Must hide when plugin center overlay is open"
);
assert.equal(
  api.shouldShowChatShell({ activeLayer: "orchestrator", activeProjectId: "p1", modelsOverlayOpen: false, pluginsOverlayOpen: false }),
  true,
  "Must show on L2 orchestrator with active project"
);
assert.equal(
  api.shouldShowChatShell({ activeLayer: "execution", activeProjectId: "p1", modelsOverlayOpen: false, pluginsOverlayOpen: false }),
  true,
  "Must show on L3 execution with active project"
);

// 2. L3 event translation & noisy event filtering
assert.equal(api.translateL3Event({ event_type: "item_authorized", payload: { task_id: "SYS-002" } }, ctx), null);
assert.equal(api.translateL3Event({ event_type: "exec_status", payload: {} }, ctx), null);
assert.equal(api.translateL3Event({ event_type: "repair_round", payload: { task_id: "SYS-002", outcome: "not_needed" } }, ctx), null);

const bExec = api.translateL3Event(
  {
    seq: 10,
    event_type: "artifact_state_changed",
    emitted_at: "2026-12-27T10:00:00Z",
    payload: { group_id: "TG-COIN-CORE", task_id: "SYS-002", to_state: "EXECUTING", discipline: "system" },
  },
  ctx
);
assert.equal(bExec.speaker_name, "系统程序 AI");
assert.equal(bExec.category, "produce");
assert.ok(bExec.text.includes("铸币工位核心状态机"));
assertNoRawCodes(bExec.text, "L3 EXECUTING");

const bPendingGod = api.translateL3Event(
  {
    seq: 11,
    event_type: "artifact_state_changed",
    payload: { task_id: "ART-001", to_state: "PENDING_GOD", discipline: "art" },
  },
  ctx
);
assert.equal(bPendingGod.speaker_name, "异构审校 AI");
assert.equal(bPendingGod.category, "review");
assert.ok(bPendingGod.text.includes("主界面牌桌插画"));
assertNoRawCodes(bPendingGod.text, "L3 PENDING_GOD");

const bHumanApprove = api.translateL3Event(
  {
    seq: 12,
    event_type: "artifact_state_changed",
    emitted_by: "human_director",
    payload: { task_id: "AUD-001", to_state: "APPROVED", discipline: "audio" },
  },
  ctx
);
assert.equal(bHumanApprove.speaker_name, "人类导演");
assert.ok(bHumanApprove.text.includes("翻牌与结算音效"));
assertNoRawCodes(bHumanApprove.text, "L3 human APPROVED");

const bAiErr = api.translateL3Event(
  {
    seq: 13,
    event_type: "ai_call_failed",
    payload: {
      error_code: "ERR_HTTP_429",
      message: "HTTP 429 rate limit exceeded\nTraceback (most recent call last): File \"ai.py\", line 42",
      task_id: "SYS-002",
    },
  },
  ctx
);
assert.equal(bAiErr.speaker_name, "模型池调度");
assert.ok(bAiErr.text.includes("模型池自动切换备用健康模型"));
assertNoRawCodes(bAiErr.text, "L3 ai_call_failed");

const bMerged = api.translateL3Event(
  {
    seq: 14,
    event_type: "total_package_merged",
    payload: { group_id: "TG-COIN-CORE" },
  },
  ctx
);
assert.equal(bMerged.speaker_name, "总合流 QA");
assert.equal(bMerged.kind, "phase");
assert.ok(bMerged.text.includes("铸币核心模块"));
assertNoRawCodes(bMerged.text, "L3 merged");

const bRepair = api.translateL3Event(
  {
    seq: 15,
    event_type: "repair_round",
    payload: { task_id: "SYS-002", outcome: "repaired", rounds: [{}, {}] },
  },
  ctx
);
assert.equal(bRepair.speaker_name, "自动修复 Agent");
assert.ok(bRepair.text.includes("2 轮"));
assertNoRawCodes(bRepair.text, "L3 repair_round");

// 2b. Item 27: qa_final_stage real-time progress bubble (total_qa role, zero raw tokens)
const bQaStage = api.translateL3Event(
  {
    seq: 16,
    event_type: "qa_final_stage",
    payload: {
      stage: "backfill",
      label: "正在复验回填历史合流包",
      current: 3,
      total: 8,
      group_id: "TG-COIN-CORE",
      status: "running",
    },
  },
  ctx
);
assert.ok(bQaStage, "qa_final_stage must translate to a visible bubble");
assert.equal(bQaStage.speaker_name, "总合流 QA");
assert.equal(bQaStage.tag, "终检进度");
assert.ok(bQaStage.text.includes("正在复验回填历史合流包"), bQaStage.text);
assert.ok(bQaStage.text.includes("3/8"), bQaStage.text);
assert.ok(bQaStage.text.includes("铸币核心模块"), bQaStage.text);
assertNoRawCodes(bQaStage.text, "L3 qa_final_stage");

// 2c. Item 27 F2 (BUG-4): group_id="__total__" or empty group_id must NEVER append "「当前任务组」"
for (const sentinelGid of ["__total__", ""]) {
  const bQaSentinel = api.translateL3Event(
    {
      seq: 17,
      event_type: "qa_final_stage",
      payload: {
        stage: "l2_qa",
        label: "正在运行独立总 QA 模型终审",
        current: 4,
        total: 4,
        group_id: sentinelGid,
        status: "running",
      },
    },
    ctx
  );
  assert.ok(bQaSentinel, `qa_final_stage with group_id=${sentinelGid} must translate`);
  assert.ok(bQaSentinel.text.includes("正在运行独立总 QA 模型终审"), bQaSentinel.text);
  assert.ok(!bQaSentinel.text.includes("当前任务组"), `group_id=${sentinelGid} 不得追加「当前任务组」尾缀：${bQaSentinel.text}`);
  assert.ok(!bQaSentinel.text.includes("__total__"), bQaSentinel.text);
  assertNoRawCodes(bQaSentinel.text, `L3 qa_final_stage sentinel=${sentinelGid}`);
}

// 3. L2 event translation & noisy event skipping
assert.equal(api.translateL2Event({ seq: 1, event_type: "L3_PROJECTION_ISSUE_DETECTED", payload: {} }, ctx), null);
assert.equal(api.translateL2Event({ seq: 2, event_type: "PROJECT_STATE_CHANGED", payload: {} }, ctx), null);

const l2Arch = api.translateL2Event(
  { seq: 3, event_type: "ARCHITECTURE_PLANNED", payload: { fallback_reason: "deterministic_fallback" } },
  ctx
);
assert.equal(l2Arch.speaker_name, "DAG 架构师");
assert.equal(l2Arch.tag, "规则兜底");
assertNoRawCodes(l2Arch.text, "L2 ARCHITECTURE_PLANNED");

const l2Disp = api.translateL2Event(
  { seq: 4, event_type: "E1_GROUP_DISPATCHED", payload: { group_id: "TG-BOOTSTRAP-TECH" } },
  ctx
);
assert.equal(l2Disp.speaker_name, "编排调度官");
assert.ok(l2Disp.text.includes("技术底座初始化"));
assertNoRawCodes(l2Disp.text, "L2 E1_GROUP_DISPATCHED");

const l2Qa = api.translateL2Event(
  { seq: 5, event_type: "XINTEG_VERIFIED", task_id: "XINTEG-STATIC-01", payload: {} },
  ctx
);
assert.equal(l2Qa.speaker_name, "L2 独立 QA");
assert.ok(l2Qa.text.includes("核心接口静态联调"));
assertNoRawCodes(l2Qa.text, "L2 XINTEG_VERIFIED");

// 4. Raw text sanitizer strips hashes, enums, stack traces, and task codes
const sanitized = api.sanitizeHumanText(
  "PENDING_GOD in TG-BOOTSTRAP-TECH sha=0123456789abcdef0123456789abcdef0123456789abcdef exec-protocol/v2 SYS-002"
);
assertNoRawCodes(sanitized, "sanitizeHumanText");
assert.ok(sanitized.includes("待人工复核"));

// 5. Dynamic roster & live typing bubbles
const executingList = [
  { group_id: "G1", task_id: "SYS-002", title: "铸币工位核心状态机", discipline: "system" },
  { group_id: "G2", task_id: "ART-001", title: "主界面牌桌插画", discipline: "art" },
  { group_id: "G3", task_id: "AUD-001", title: "翻牌与结算音效", discipline: "audio" },
];
const typing = api.buildTypingBubbles(executingList, taskTitleMap);
assert.equal(typing.length, 3);
assert.equal(typing[0].speaker_name, "系统程序 AI");
assert.equal(typing[1].speaker_name, "2D 美术 AI");
assert.equal(typing[2].speaker_name, "音频声景 AI");
assert.ok(typing.every((t) => t.text.startsWith("正在制作「") && t.text.endsWith("…")));

const rosterEmpty = api.buildRoster([], []);
assert.equal(rosterEmpty.length, 0, "Roster must stay empty when no real events or executing tasks exist");

const roster = api.buildRoster([bMerged, l2Arch], executingList);
assert.equal(roster.length, 5, "Roster must only include real speakers and executing roles");
assert.equal(roster[0].isTyping, true, "Active working roles sort first");
assert.equal(roster.filter((r) => r.isTyping).length, 3);
assert.equal(roster.filter((r) => r.hasSpoken).length, 2);

// 6. Pill badge & filter
assert.equal(api.formatPillBadge(executingList, 10), "3 组并行中");
assert.equal(
  api.formatPillBadge(
    [
      { group_id: "G1", task_id: "SYS-1" },
      { group_id: "G1", task_id: "ART-1" },
    ],
    10
  ),
  "1 组 · 2 项并行"
);
assert.equal(api.formatPillBadge([], 12), "12");
assert.equal(api.formatPillBadge([], 0), "待命");

assert.equal(api.filterMessages([bExec, bPendingGod, bMerged], "produce").length, 1);
assert.equal(api.filterMessages([bExec, bPendingGod, bMerged], "review").length, 2);
assert.equal(api.filterMessages([bExec, bPendingGod, bMerged], "all").length, 3);

// 7. Static integrity checks on index.html & styles.css
const indexHtml = fs.readFileSync(path.join(repoRoot, "studio_frontend", "index.html"), "utf8");
assert.ok(indexHtml.includes('id="agent-chat-shell"'), "index.html must mount #agent-chat-shell");
assert.ok(/agent_chat\.js\?v=\d+\.\d+\.\d+/.test(indexHtml), "index.html must load versioned agent_chat.js");
const acVerMatch = indexHtml.match(/agent_chat\.js\?v=(\d+)\.(\d+)\.(\d+)/);
assert.ok(acVerMatch, "agent_chat.js version query param must exist");
const acVer = [Number(acVerMatch[1]), Number(acVerMatch[2]), Number(acVerMatch[3])];
assert.ok(
  acVer[0] > 7 || (acVer[0] === 7 && (acVer[1] > 6 || (acVer[1] === 6 && acVer[2] >= 2))),
  `agent_chat.js cache version must be bumped >= 7.6.2, got ${acVer.join(".")}`
);
assert.ok(/app\.js\?v=\d+\.\d+\.\d+/.test(indexHtml), "index.html must keep versioned app.js intact");
assert.ok(/styles\.css\?v=\d+\.\d+\.\d+/.test(indexHtml), "index.html must keep versioned styles.css intact");

// 8. Anti-flicker incremental DOM reconciliation tests (same-poll node identity, append-only, scroll preservation, filters)
function loadAgentChatWithDom() {
  const byId = new Map();
  const makeClassList = () => {
    const set = new Set();
    return {
      add: (...names) => names.forEach((n) => set.add(n)),
      remove: (...names) => names.forEach((n) => set.delete(n)),
      toggle: (name, force) => {
        const on = force === undefined ? !set.has(name) : Boolean(force);
        if (on) set.add(name);
        else set.delete(name);
        return on;
      },
      contains: (name) => set.has(name),
    };
  };
  const makeNode = (tagName = "div") => {
    let _innerHTML = "";
    const attrs = new Map();
    const listeners = new Map();
    const node = {
      tagName: String(tagName).toUpperCase(),
      id: "",
      className: "",
      title: "",
      textContent: "",
      dataset: {},
      style: {
        setProperty(k, v) {
          this[k] = v;
        },
      },
      classList: makeClassList(),
      children: [],
      parentNode: null,
      scrollHeight: 600,
      clientHeight: 300,
      scrollTop: 0,
      _metrics: { innerHtmlWrites: 0, appendCalls: 0, insertCalls: 0, removeCalls: 0 },
      setAttribute(name, val) {
        attrs.set(String(name), String(val));
      },
      getAttribute(name) {
        return attrs.has(String(name)) ? attrs.get(String(name)) : null;
      },
      addEventListener(type, fn) {
        if (!listeners.has(type)) listeners.set(type, []);
        listeners.get(type).push(fn);
      },
      appendChild(child) {
        if (child.parentNode && child.parentNode !== this) {
          child.remove();
        } else {
          const idx = this.children.indexOf(child);
          if (idx >= 0) this.children.splice(idx, 1);
        }
        this.children.push(child);
        child.parentNode = this;
        this._metrics.appendCalls += 1;
        return child;
      },
      insertBefore(child, ref) {
        if (child.parentNode && child.parentNode !== this) {
          child.remove();
        } else {
          const oldIdx = this.children.indexOf(child);
          if (oldIdx >= 0) this.children.splice(oldIdx, 1);
        }
        const refIdx = ref ? this.children.indexOf(ref) : -1;
        if (refIdx >= 0) this.children.splice(refIdx, 0, child);
        else this.children.push(child);
        child.parentNode = this;
        this._metrics.insertCalls += 1;
        return child;
      },
      removeChild(child) {
        const idx = this.children.indexOf(child);
        if (idx >= 0) {
          this.children.splice(idx, 1);
          child.parentNode = null;
          this._metrics.removeCalls += 1;
        }
        return child;
      },
      remove() {
        if (this.parentNode) this.parentNode.removeChild(this);
      },
      querySelectorAll(sel) {
        if (sel === "[data-ac-filter]") return filterButtons;
        return [];
      },
    };
    Object.defineProperty(node, "innerHTML", {
      get() {
        return _innerHTML;
      },
      set(val) {
        _innerHTML = String(val ?? "");
        node._metrics.innerHtmlWrites += 1;
        if (node.id === "agent-chat-shell") {
          for (const cid of [
            "agent-chat-pill",
            "agent-chat-pill-count",
            "agent-chat-window",
            "agent-chat-head-sub",
            "agent-chat-minimize",
            "agent-chat-progress-hint",
            "agent-chat-roster",
            "agent-chat-feed",
          ]) {
            if (!byId.has(cid)) {
              const el = makeNode("div");
              el.id = cid;
              byId.set(cid, el);
            }
          }
        }
      },
    });
    return node;
  };

  const filterButtons = ["all", "produce", "review"].map((f) => {
    const b = makeNode("button");
    b.dataset.acFilter = f;
    return b;
  });

  const shell = makeNode("aside");
  shell.id = "agent-chat-shell";
  byId.set("agent-chat-shell", shell);
  for (const pid of ["panel-models", "panel-plugins"]) {
    const p = makeNode("section");
    p.id = pid;
    p.classList.add("hidden");
    byId.set(pid, p);
  }

  const document = {
    hidden: false,
    getElementById: (id) => byId.get(id) || null,
    querySelector: () => null,
    querySelectorAll: () => [],
    createElement: (tag) => makeNode(tag),
    addEventListener: () => {},
  };

  const windowObj = {
    location: { hash: "#layer=execution&project=proj-valve", search: "", pathname: "/" },
    sessionStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
    addEventListener: () => {},
  };

  const code = fs.readFileSync(path.join(repoRoot, "studio_frontend", "agent_chat.js"), "utf8");
  const context = {
    globalThis: null,
    console,
    Date,
    Map,
    Set,
    Array,
    Object,
    Number,
    String,
    Boolean,
    Math,
    RegExp,
    JSON,
    URLSearchParams,
    encodeURIComponent,
    document,
    window: windowObj,
    MutationObserver: class {
      observe() {}
    },
    setTimeout: () => 0,
    clearTimeout: () => {},
    setInterval: () => 0,
    clearInterval: () => {},
    fetch: () => Promise.resolve({ ok: false, status: 404, json: async () => ({}) }),
    __studioUiTruth__: {
      getStudioState: () => ({ activeLayer: "execution", activeProjectId: "proj-valve" }),
    },
  };
  context.globalThis = context;
  vm.runInNewContext(code, context, { filename: "agent_chat.js" });
  return {
    api: context.__studioAgentChat__,
    rt: context.__studioAgentChat__._runtime,
    byId,
  };
}

{
  const { rt, byId } = loadAgentChatWithDom();
  rt.state.projectId = "proj-valve";
  rt.state.open = true;
  rt.state.liveStatus = {
    project_id: "proj-valve",
    merged_groups: 7,
    total_groups: 8,
    executing: [
      { group_id: "TG-INTEG-RUNTIME", task_id: "INTEG-RUNTIME", title: "压力阀总装配联调", discipline: "system" },
    ],
  };
  rt.pushTranslated([l2Disp, bExec, bPendingGod]);
  rt.render(false);

  const feedEl = byId.get("agent-chat-feed");
  const rosterEl = byId.get("agent-chat-roster");
  assert.ok(feedEl && rosterEl, "Mounted feed and roster containers must exist");
  assert.equal(feedEl._metrics.innerHtmlWrites, 0, "Feed must NEVER overwrite innerHTML");
  assert.equal(rosterEl._metrics.innerHtmlWrites, 0, "Roster must NEVER overwrite innerHTML");

  const initialFeedNodes = [...feedEl.children];
  const initialRosterNodes = [...rosterEl.children];
  assert.ok(initialFeedNodes.length >= 5, `Expected dividers + 3 msgs + 1 typing bubble, got ${initialFeedNodes.length}`);
  assert.ok(initialRosterNodes.length >= 3, `Expected dynamic roster chips, got ${initialRosterNodes.length}`);

  const beforeAppend = feedEl._metrics.appendCalls;
  const beforeInsert = feedEl._metrics.insertCalls;
  const beforeRemove = feedEl._metrics.removeCalls;
  const beforeRosterAppend = rosterEl._metrics.appendCalls;

  // Simulate 5 consecutive 3.2s polling ticks with identical state
  for (let i = 0; i < 5; i++) {
    rt.render(false);
  }
  assert.equal(feedEl._metrics.innerHtmlWrites, 0, "Repeated polls must have 0 feed innerHTML writes");
  assert.equal(rosterEl._metrics.innerHtmlWrites, 0, "Repeated polls must have 0 roster innerHTML writes");
  assert.equal(feedEl._metrics.appendCalls, beforeAppend, "Repeated identical polls must not re-append feed nodes");
  assert.equal(feedEl._metrics.insertCalls, beforeInsert, "Repeated identical polls must not re-insert feed nodes");
  assert.equal(feedEl._metrics.removeCalls, beforeRemove, "Repeated identical polls must not remove feed nodes");
  assert.equal(rosterEl._metrics.appendCalls, beforeRosterAppend, "Repeated identical polls must not rebuild roster");
  assert.equal(feedEl.children.length, initialFeedNodes.length);
  for (let i = 0; i < initialFeedNodes.length; i++) {
    assert.strictEqual(feedEl.children[i], initialFeedNodes[i], `Feed DOM node #${i} must keep strict identity across polls`);
  }
  for (let i = 0; i < initialRosterNodes.length; i++) {
    assert.strictEqual(rosterEl.children[i], initialRosterNodes[i], `Roster DOM node #${i} must keep strict identity across polls`);
  }

  // Append 1 new message -> existing history & typing nodes keep strict identity, only 1 new node added
  const prevNodesByKey = new Map(feedEl.children.map((n) => [n.dataset.chatKey, n]));
  const beforeNewCount = feedEl.children.length;
  rt.pushTranslated([bMerged]);
  rt.render(false);
  assert.equal(feedEl.children.length, beforeNewCount + 1, "Adding 1 message must add exactly 1 DOM node");
  assert.equal(feedEl._metrics.innerHtmlWrites, 0, "Appending message must not use innerHTML");
  for (const [k, oldNode] of prevNodesByKey.entries()) {
    const curNode = feedEl.children.find((n) => n.dataset.chatKey === k);
    assert.strictEqual(curNode, oldNode, `Existing node ${k} must not be destroyed/recreated when new message arrives`);
  }

  // In-place update of typing bubble text (same group_id + task_id) keeps exact same DOM node
  const typingKey = "typing:typing:TG-INTEG-RUNTIME:INTEG-RUNTIME";
  const oldTypingNode = feedEl.children.find((n) => n.dataset.chatKey === typingKey);
  assert.ok(oldTypingNode, "Typing node must exist");
  rt.state.liveStatus = {
    ...rt.state.liveStatus,
    executing: [
      { group_id: "TG-INTEG-RUNTIME", task_id: "INTEG-RUNTIME", title: "压力阀最终打包校验", discipline: "system" },
    ],
  };
  rt.render(false);
  const sameTypingNode = feedEl.children.find((n) => n.dataset.chatKey === typingKey);
  assert.strictEqual(sameTypingNode, oldTypingNode, "In-place typing update must reuse exact DOM node");
  assert.ok(sameTypingNode.children[1].children[1].textContent.includes("压力阀最终打包校验"));

  // Preserve manual scroll position when user scrolled up to read history
  feedEl.scrollHeight = 1200;
  feedEl.clientHeight = 300;
  feedEl.scrollTop = 120; // far from bottom (1200 - 120 - 300 = 780 >= 64)
  rt.render(false);
  assert.equal(feedEl.scrollTop, 120, "Identical poll must not yank scrollTop when user scrolled up");
  rt.pushTranslated([bRepair]);
  rt.render(false);
  assert.equal(feedEl.scrollTop, 120, "New message arrival must not yank scrollTop when user is reading history");

  // Filter switching cleanly shows matching subsets and restores all
  rt.state.filter = "produce";
  rt.render(true);
  const produceKeys = feedEl.children.map((n) => n.dataset.chatKey);
  assert.ok(produceKeys.includes(`msg:${bExec.id}`), "Produce filter must include produce message");
  assert.ok(produceKeys.includes(typingKey), "Produce filter must keep typing bubble");
  assert.ok(!produceKeys.includes(`msg:${bPendingGod.id}`), "Produce filter must exclude review message");

  rt.state.filter = "review";
  rt.render(true);
  const reviewKeys = feedEl.children.map((n) => n.dataset.chatKey);
  assert.ok(reviewKeys.includes(`msg:${bPendingGod.id}`), "Review filter must include review message");
  assert.ok(!reviewKeys.includes(`msg:${bExec.id}`), "Review filter must exclude produce message");
  assert.ok(!reviewKeys.includes(typingKey), "Review filter must hide typing bubble");

  rt.state.filter = "all";
  rt.render(true);
  const allKeys = feedEl.children.map((n) => n.dataset.chatKey);
  assert.equal(allKeys.includes(`msg:${bExec.id}`) && allKeys.includes(`msg:${bPendingGod.id}`) && allKeys.includes(typingKey), true);
  assert.equal(feedEl._metrics.innerHtmlWrites, 0, "Filter switches must also never rewrite feed innerHTML");

  // Appending qa_final_stage preserves 100% existing DOM node identity (zero flicker)
  const beforeQaStageNodes = new Map(feedEl.children.map((n) => [n.dataset.chatKey, n]));
  rt.pushTranslated([bQaStage]);
  rt.render(false);
  assert.equal(feedEl._metrics.innerHtmlWrites, 0, "qa_final_stage must never rewrite feed innerHTML");
  for (const [k, oldNode] of beforeQaStageNodes.entries()) {
    const curNode = feedEl.children.find((n) => n.dataset.chatKey === k);
    assert.strictEqual(curNode, oldNode, `Existing node ${k} must remain identical when qa_final_stage arrives`);
  }
  assert.ok(feedEl.children.some((n) => n.dataset.chatKey === `msg:${bQaStage.id}`), "qa_final_stage bubble must be appended");
}

console.log("test_agent_chat_frontend.mjs: ALL PASS");
