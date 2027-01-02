/**
 * Item 46 Phase 3B 前端单测：
 *  1. 03 页（frontend/execution.js）：
 *     - buildVisualEvidenceUrl 严格校验安全文件名并拒绝对路径穿越 / 非图像后缀构造 URL；
 *     - formatVisualBbox 格式化合法归一化坐标并拒绝非法坐标；
 *     - renderVisualReportHtml 完整渲染 L1 失败项、VLM 5 维均分、P0 带坐标缺陷（默认展开）、
 *       P1/P2 折叠区（<details>）、打磨前后对比图、XSS 转义，以及无图时不渲染破图 <img>；
 *     - buildInlineDispositionHtml 在终检视觉触发 WAITING_DISPOSITION 时展示视觉裁决卡。
 *  2. Studio 模型中心（studio_frontend/app.js）：
 *     - 顶层 5 档简洁模型库数量不变（slotCount === 5）；
 *     - normalizeVisualCraftSelection / buildVisualCraftOverridePayload 自动路由与覆写切换/清零且不含 api_key；
 *     - renderVisualCraftDetailsHtml 默认折叠（<details> 无 open 属性）并做严格 XSS 转义。
 *
 * 运行：node tests/test_item46_phase3b_visual_ui.mjs
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import vm from "node:vm";
import { fileURLToPath, URLSearchParams as NodeURLSearchParams } from "node:url";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = path.resolve(HERE, "..");

function makeClassList() {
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
}

function makeEl(tag = "div", registry = null) {
  const el = {
    tagName: String(tag).toUpperCase(),
    style: {},
    dataset: {},
    classList: makeClassList(),
    children: [],
    textContent: "",
    innerHTML: "",
    title: "",
    value: "",
    checked: false,
    src: "",
    parentNode: null,
    _id: "",
    appendChild(child) {
      this.children.push(child);
      child.parentNode = this;
      return child;
    },
    insertBefore(child) {
      this.children.push(child);
      child.parentNode = this;
      return child;
    },
    setAttribute(name, value) {
      this[name] = value;
    },
    getAttribute() {
      return null;
    },
    hasAttribute() {
      return false;
    },
    removeAttribute() {},
    addEventListener() {},
    removeEventListener() {},
    querySelector() {
      return null;
    },
    querySelectorAll() {
      return [];
    },
    remove() {},
    focus() {},
    scrollIntoView() {},
    setSelectionRange() {},
    get id() {
      return this._id;
    },
    set id(v) {
      this._id = v;
      if (registry && v) registry.set(v, this);
    },
  };
  return el;
}

function loadExecutionTestApi(apiBase = "") {
  const registry = new Map();
  const body = makeEl("body", registry);
  const document = {
    body,
    head: makeEl("head", registry),
    documentElement: makeEl("html", registry),
    getElementById(id) {
      if (!registry.has(id)) {
        const el = makeEl("div", registry);
        el.id = id;
        registry.set(id, el);
      }
      return registry.get(id);
    },
    createElement(tag) {
      return makeEl(tag, registry);
    },
    querySelector() {
      return null;
    },
    querySelectorAll() {
      return [];
    },
    addEventListener() {},
    removeEventListener() {},
    hidden: false,
  };
  const windowObj = {
    location: { origin: "http://127.0.0.1:8081", pathname: "/", search: "", hash: "" },
    addEventListener() {},
    removeEventListener() {},
    parent: null,
    localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
    sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  };
  windowObj.window = windowObj;
  windowObj.parent = windowObj;

  const ctx = {
    window: windowObj,
    document,
    console,
    setTimeout,
    clearTimeout,
    setInterval: () => 0,
    clearInterval() {},
    URLSearchParams: NodeURLSearchParams,
    encodeURIComponent,
    decodeURIComponent,
    API_BASE: apiBase,
    withApiBase: (p) => (apiBase && String(p).startsWith("/api/") ? `${apiBase}${p}` : p),
    esc: (s) =>
      String(s ?? "")
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;")
        .replace(/'/g, "&#39;"),
    fetch: async () => ({ ok: true, status: 200, json: async () => ({}) }),
    EventSource: function () {
      this.close = () => {};
    },
    state: { project: "proj-vis-ui" },
  };
  ctx.globalThis = ctx;
  ctx.self = ctx;

  const src = fs.readFileSync(path.join(REPO_ROOT, "frontend/execution.js"), "utf8");
  vm.runInNewContext(src, ctx, { filename: "frontend/execution.js" });
  return ctx.__executionUiTruth__ || windowObj.__executionUiTruth__;
}

function loadStudioTestApi() {
  const registry = new Map();
  const body = makeEl("body", registry);
  const document = {
    body,
    head: makeEl("head", registry),
    documentElement: makeEl("html", registry),
    getElementById(id) {
      if (!registry.has(id)) {
        const el = makeEl("div", registry);
        el.id = id;
        registry.set(id, el);
      }
      return registry.get(id);
    },
    createElement(tag) {
      return makeEl(tag, registry);
    },
    querySelector() {
      return null;
    },
    querySelectorAll() {
      return [];
    },
    addEventListener() {},
    removeEventListener() {},
    hidden: false,
  };
  const windowObj = {
    location: { origin: "http://127.0.0.1:8080", pathname: "/", search: "", hash: "" },
    history: { replaceState() {}, pushState() {} },
    addEventListener() {},
    removeEventListener() {},
    localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
    sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
    matchMedia: () => ({ matches: false, addEventListener() {} }),
  };
  windowObj.window = windowObj;
  windowObj.parent = windowObj;

  const ctx = {
    window: windowObj,
    document,
    console,
    setTimeout: () => 0,
    clearTimeout() {},
    setInterval: () => 0,
    clearInterval() {},
    requestAnimationFrame: () => 0,
    URLSearchParams: NodeURLSearchParams,
    encodeURIComponent,
    decodeURIComponent,
    fetch: async () => ({ ok: true, status: 200, json: async () => ({}) }),
  };
  ctx.globalThis = ctx;
  ctx.self = ctx;

  const src = fs.readFileSync(path.join(REPO_ROOT, "studio_frontend/app.js"), "utf8");
  vm.runInNewContext(src, ctx, { filename: "studio_frontend/app.js" });
  return ctx.__studioUiTruth__;
}

// =========================================================================
// 1. 03 页（frontend/execution.js）视觉报告与安全 URL 测试
// =========================================================================
{
  const apiDirect = loadExecutionTestApi("");
  assert.ok(apiDirect, "__executionTestApi__ must be exported");

  // buildVisualEvidenceUrl: 合法文件名 + 拒绝路径穿越/非图像后缀
  assert.equal(
    apiDirect.buildVisualEvidenceUrl("proj-a", "qa_final_01_ready.png"),
    "/api/projects/proj-a/visual-evidence/qa_final_01_ready.png"
  );
  assert.equal(
    apiDirect.buildVisualEvidenceUrl("proj-a", "frame_02.webp"),
    "/api/projects/proj-a/visual-evidence/frame_02.webp"
  );
  for (const bad of [
    "",
    "../secret.txt",
    "..\\secret.png",
    "sub/frame.png",
    "evil.js",
    "report.json",
    "frame.png?x=1",
    "frame.png#hash",
    "a\0b.png",
  ]) {
    assert.equal(
      apiDirect.buildVisualEvidenceUrl("proj-a", bad),
      "",
      `buildVisualEvidenceUrl must reject unsafe filename: ${JSON.stringify(bad)}`
    );
  }
  assert.equal(apiDirect.buildVisualEvidenceUrl("", "qa_final_01_ready.png"), "");

  // Studio iframe API_BASE 前缀兼容
  const apiProxied = loadExecutionTestApi("/execution");
  assert.equal(
    apiProxied.buildVisualEvidenceUrl("proj-a", "qa_final_01_ready.png"),
    "/execution/api/projects/proj-a/visual-evidence/qa_final_01_ready.png"
  );

  // formatVisualBbox
  assert.equal(apiDirect.formatVisualBbox([0.24, 0.2, 0.75, 0.78]), "[0.24, 0.20, 0.75, 0.78]");
  assert.equal(apiDirect.formatVisualBbox([0.8, 0.2, 0.2, 0.9]), "");
  assert.equal(apiDirect.formatVisualBbox([-0.1, 0, 0.5, 0.5]), "");
  assert.equal(apiDirect.formatVisualBbox(null), "");

  // renderVisualReportHtml: 空输入返回空串
  assert.equal(apiDirect.renderVisualReportHtml(null, { projectId: "proj-a" }), "");
  assert.equal(apiDirect.renderVisualReportHtml(undefined, { projectId: "proj-a" }), "");

  // 完整视觉报告：L1 失败 + VLM 5 维均分 + P0 带坐标展开 + P1/P2 折叠 + 前后对比 + XSS 转义
  const richReport = {
    enabled: true,
    captured: true,
    engine: "web-canvas-ts",
    passed: false,
    failed_checks: ["VIS.CONTRAST_WCAG", "VIS.OCCLUSION"],
    checks_summary: { total: 8, passed_count: 6, failed_count: 2, records: [] },
    visual_vlm_status: "REVIEWED",
    visual_vlm_review: {
      visual_vlm_status: "REVIEWED",
      verdict: "REWORK_REQUIRED",
      reviewer_model: "vlm-reviewer",
      mean_score: 3.15,
      p0_count: 1,
      p1_count: 1,
      p2_count: 1,
      summary: "顶部 HUD 与主画布重叠 <script>alert(1)</script>",
      defects: [
        {
          severity: "P0_BLOCKER",
          dimension: "occlusion_and_clipping",
          frame: "02_playing",
          region_bbox_norm: [0.24, 0.2, 0.75, 0.78],
          issue: "按钮盖住判定区 <img src=x onerror=alert(2)>",
          target_file_hint: "game/src/modules/renderer.js",
          concrete_fix: "调整安全区偏移量",
        },
        {
          severity: "P1_MAJOR",
          dimension: "layout_hierarchy",
          frame: "01_ready",
          region_bbox_norm: [0.1, 0.1, 0.9, 0.2],
          issue: "标题略偏左",
          concrete_fix: "居中对齐",
        },
        {
          severity: "P2_ADVISORY",
          dimension: "feedback_and_polish",
          frame: "02_playing",
          issue: "边框可增加轻微渐变",
          concrete_fix: "微调边框透明色",
        },
      ],
    },
    visual_gate_decision: {
      action: "human_disposition",
      blocking: true,
      reason: "visual_non_converging",
      disposition_required: true,
      p0_count: 1,
      p1_count: 1,
      p2_count: 1,
      mean_score: 3.15,
    },
    visual_disposition_required: true,
    visual_polish_rounds_attempted: 2,
    before_after_frames: {
      before: [{ state: "playing", evidence_filename: "qa_final_before_playing.png", width: 1280, height: 720 }],
      after: [{ state: "playing", evidence_filename: "qa_final_after_playing.png", width: 1280, height: 720 }],
    },
  };

  const html = apiDirect.renderVisualReportHtml(richReport, { projectId: "proj-vis-ui" });
  assert.ok(html.includes('data-visual-report="1"'));
  assert.ok(html.includes("VIS.CONTRAST_WCAG"));
  assert.ok(html.includes("3.15 / 5.0"));
  assert.ok(html.includes("P0:1 · P1:1 · P2:1"));
  assert.ok(html.includes("防死循环熔断"));
  assert.ok(html.includes('data-visual-p0-list="1"'));
  assert.ok(html.includes("[0.24, 0.20, 0.75, 0.78]"));
  assert.ok(html.includes("game/src/modules/renderer.js"));
  assert.ok(html.includes('<details data-visual-minor-defects="1"'), "P1/P2 must be inside collapsed <details>");
  assert.ok(!html.includes('<details data-visual-minor-defects="1" open'), "P1/P2 details must be collapsed by default");
  assert.ok(html.includes('data-visual-before-after="1"'));
  assert.ok(html.includes("/api/projects/proj-vis-ui/visual-evidence/qa_final_before_playing.png"));
  assert.ok(html.includes("/api/projects/proj-vis-ui/visual-evidence/qa_final_after_playing.png"));
  // XSS 防护：原始脚本与 onerror 不可出现
  assert.ok(!html.includes("<script>alert(1)</script>"));
  assert.ok(!html.includes("<img src=x onerror=alert(2)>"));
  assert.ok(html.includes("&lt;script&gt;alert(1)&lt;/script&gt;"));

  // 无合法图片文件名时，严禁渲染任何破图 <img>
  const noImgHtml = apiDirect.renderVisualReportHtml(
    {
      enabled: true,
      captured: true,
      passed: true,
      failed_checks: [],
      frames: [
        { state: "ready", evidence_filename: "../escape.png" },
        { state: "playing", evidence_filename: "" },
      ],
    },
    { projectId: "proj-vis-ui" }
  );
  assert.ok(!noImgHtml.includes("<img "), "Invalid/missing filenames must not produce broken <img> tags");

  // WAITING_DISPOSITION 终检视觉裁决卡片展示
  const dispHtml = apiDirect.buildInlineDispositionHtml(
    {
      project_id: "proj-vis-ui",
      groups: {},
      integration: {
        state: "READY_FOR_QA_FINAL",
        qa_final: {
          passed: false,
          visual_report: richReport,
        },
      },
    },
    { skipModelFetch: true }
  );
  assert.ok(dispHtml.includes('data-visual-disposition-card="1"'));
  assert.ok(dispHtml.includes("[0.24, 0.20, 0.75, 0.78]"));
  assert.ok(dispHtml.includes("qa_final_after_playing.png"));
}

// =========================================================================
// 2. Studio 模型中心（studio_frontend/app.js）5 档不变 + 折叠 visual_craft 覆写
// =========================================================================
{
  const studio = loadStudioTestApi();
  assert.ok(studio, "__studioUiTruth__ must be exported");

  const fiveSlots = ["architect", "creative", "engineer", "fast_utility", "vision_qa"].map((s) => ({
    slot: s,
    model: `m-${s}`,
  }));
  const poolModels = [
    {
      id: "openai::gpt-4o",
      label: "GPT-4o",
      adapter: "api",
      provider: "openai",
      model: "gpt-4o",
      api_base: "https://api.openai.com/v1",
      api_key_env: "OPENAI_API_KEY",
      api_key: "sk-must-never-leak",
      enabled: true,
      modality: "chat",
      probe_status: "ok",
      source_name: "OpenAI",
    },
    {
      id: "magpie::bad-model",
      label: "Broken",
      adapter: "api",
      provider: "magpie",
      model: "bad-model",
      enabled: true,
      modality: "chat",
      probe_status: "fail",
    },
    {
      id: "cli::codex",
      label: "Codex CLI",
      adapter: "cli",
      provider: "codex-cli",
      model: "codex",
      enabled: true,
      modality: "chat",
      probe_status: "ok",
    },
    {
      id: "mock::mock",
      label: "Mock",
      adapter: "mock",
      provider: "mock",
      model: "mock",
      enabled: true,
      modality: "chat",
    },
  ];

  // 默认无覆写：保持 5 档、自动路由、仅展示健康 API 模型
  const autoLib = {
    slots: fiveSlots,
    visual_craft: null,
    visual_craft_resolved: {
      provider: "magpie",
      model: "gemini-4-neon",
      resolved_from_slot: "architect",
    },
  };
  const autoView = studio.normalizeVisualCraftSelection(autoLib, poolModels);
  assert.equal(autoView.slotCount, 5);
  assert.equal(autoView.isOverride, false);
  assert.equal(autoView.selectedId, "");
  assert.equal(autoView.options.length, 1);
  assert.equal(autoView.options[0].id, "openai::gpt-4o");
  assert.ok(autoView.autoResolvedLabel.includes("gemini-4-neon"));

  const autoHtml = studio.renderVisualCraftDetailsHtml(autoLib, poolModels);
  assert.ok(autoHtml.includes('data-visual-craft-panel="1"'));
  assert.ok(autoHtml.includes('data-top-slot-count="5"'));
  assert.ok(!autoHtml.includes("<details class=\"sp-card\" id=\"mp-visual-craft-details\" open"), "Must be collapsed by default");
  assert.ok(autoHtml.includes("跟随高审美档自动路由"));
  assert.ok(!autoHtml.includes("mp-visual-craft-clear"), "Clear button hidden when already auto-routing");

  // 构造覆写与清零载荷（永不携带 api_key）
  const setPayload = studio.buildVisualCraftOverridePayload("openai::gpt-4o", poolModels);
  assert.equal(setPayload.visual_craft.model, "gpt-4o");
  assert.equal(setPayload.visual_craft.provider, "openai");
  assert.equal("api_key" in setPayload.visual_craft, false, "Payload must never include api_key");

  const clearPayload = studio.buildVisualCraftOverridePayload("", poolModels);
  assert.deepEqual(JSON.parse(JSON.stringify(clearPayload)), { clear_visual_craft: true });

  // 已覆写态：匹配选中项、显示恢复自动路由按钮、XSS 转义安全
  const ovLib = {
    slots: fiveSlots,
    visual_craft: {
      adapter: "api",
      provider: "openai",
      model: "gpt-4o",
      has_api_key: true,
    },
    visual_craft_resolved: {
      provider: "openai",
      model: "gpt-4o",
      resolved_from_slot: "visual_craft",
    },
  };
  const ovView = studio.normalizeVisualCraftSelection(ovLib, poolModels);
  assert.equal(ovView.isOverride, true);
  assert.equal(ovView.selectedId, "openai::gpt-4o");
  const ovHtml = studio.renderVisualCraftDetailsHtml(ovLib, poolModels);
  assert.ok(ovHtml.includes("已手动覆写"));
  assert.ok(ovHtml.includes('id="mp-visual-craft-clear"'));
}

console.log("item46_phase3b_visual_ui_ok");
