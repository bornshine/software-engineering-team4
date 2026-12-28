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
assert.ok(/app\.js\?v=\d+\.\d+\.\d+/.test(indexHtml), "index.html must keep versioned app.js intact");
assert.ok(/styles\.css\?v=\d+\.\d+\.\d+/.test(indexHtml), "index.html must keep versioned styles.css intact");

console.log("test_agent_chat_frontend.mjs: ALL PASS");
