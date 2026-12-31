/**
 * Item 41 轨道 2 前端回归：「我的项目」安全删除项目交互。
 *
 * 验证：
 *  1. 「我的项目」抽屉卡片渲染包含每个项目的删除按钮（data-project-delete，无 inline onclick，XSS 转义安全）；
 *  2. 用户取消 confirm 时不触发任何 DELETE 请求，且确认文案包含项目名与项目 ID；
 *  3. 用户确认删除非当前项目时：按钮禁用防双击 -> 发送 DELETE /api/studio/projects/{pid} -> 刷新列表与计数 -> 保持当前激活项目不变 -> 成功 toast（含 warnings 简短提示）；
 *  4. 用户确认删除当前激活项目且仍有剩余项目时：自动切换到第一个剩余项目、同步 localStorage / hash / iframe，且不向已删项目发 404 轮询；
 *  5. 用户确认删除最后一个激活项目时：安全清空 activeProjectId / localStorage / hash、切回策划新建态并发送 studio:new-project、隐藏项目徽章，后续轮询不再向已删项目发 404；
 *  6. 后端返回 409 运行中冲突时：展示后端中文错误 toast、恢复按钮可用态且不从列表误删；
 *  7. 静态资源缓存版本号递增与删除按钮样式存在。
 *
 * 运行：node tests/test_item41_delete_project_ui.mjs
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
  const listeners = new Map();
  const attrs = new Map();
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
    disabled: false,
    src: "",
    parentNode: null,
    _id: "",
    _listeners: listeners,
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
      attrs.set(name, String(value));
      this[name] = String(value);
    },
    getAttribute(name) {
      return attrs.has(name) ? attrs.get(name) : null;
    },
    hasAttribute(name) {
      return attrs.has(name);
    },
    removeAttribute(name) {
      attrs.delete(name);
      delete this[name];
    },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    removeEventListener(type, fn) {
      const arr = listeners.get(type);
      if (!arr) return;
      const idx = arr.indexOf(fn);
      if (idx >= 0) arr.splice(idx, 1);
    },
    dispatchEvent(ev) {
      const arr = listeners.get(ev.type) || [];
      for (const fn of [...arr]) fn(ev);
    },
    querySelector() {
      return null;
    },
    querySelectorAll() {
      return [];
    },
    contains() {
      return false;
    },
    remove() {},
    focus() {},
    click() {},
    onclick: null,
  };
  Object.defineProperty(el, "id", {
    configurable: true,
    get() {
      return this._id;
    },
    set(value) {
      this._id = String(value);
      if (registry) registry.set(this._id, el);
    },
  });
  return el;
}

function makeDocument() {
  const registry = new Map();
  const shell = makeEl("div", registry);
  shell.className = "studio-shell";
  const bar = makeEl("header", registry);
  bar.className = "studio-bar";
  bar.parentNode = shell;
  shell.children.push(bar);
  const left = makeEl("div", registry);
  left.className = "studio-left";
  left.parentNode = bar;
  bar.children.push(left);
  const linksWrap = makeEl("div", registry);
  linksWrap.className = "links-wrap";
  linksWrap.parentNode = bar;
  bar.children.push(linksWrap);

  const html = fs.readFileSync(path.join(REPO_ROOT, "studio_frontend", "index.html"), "utf8");
  for (const m of html.matchAll(/\bid="([^"]+)"/g)) {
    const id = m[1];
    if (!registry.has(id)) {
      const el = makeEl("div", registry);
      el.id = id;
      el.parentNode = shell;
      shell.children.push(el);
    }
  }
  return {
    _registry: registry,
    getElementById: (id) => registry.get(id) || null,
    querySelector: (sel) => {
      if (sel === ".studio-shell") return shell;
      if (sel === ".studio-bar") return bar;
      if (sel === ".studio-left") return left;
      if (sel === ".links-wrap") return linksWrap;
      return null;
    },
    querySelectorAll: () => [],
    createElement: (tag) => makeEl(tag, registry),
    addEventListener() {},
    removeEventListener() {},
    hidden: false,
    activeElement: null,
    body: makeEl("body", registry),
  };
}

function jsonResponse(body, status = 200) {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => body,
  };
}

function createStudioHarness({ fetchHandler, confirmHandler } = {}) {
  const document = makeDocument();
  const localStorageMap = new Map();
  const sessionStorageMap = new Map();
  const postedToFrames = [];
  const fetchCalls = [];
  const confirmCalls = [];
  const hashHistory = [];

  for (const fid of ["frame-deliberation", "frame-orchestrator", "frame-execution"]) {
    const frame = document.getElementById(fid);
    if (frame) {
      if (fid !== "frame-execution") frame.src = `/${fid.replace("frame-", "")}/`;
      frame.contentWindow = {
        postMessage(msg, origin) {
          postedToFrames.push({ frame: fid, msg, origin });
        },
      };
    }
  }

  const locationObj = { hash: "", search: "", origin: "http://127.0.0.1:8090", pathname: "/" };
  const sandbox = {
    document,
    window: {
      location: locationObj,
      addEventListener() {},
      parent: null,
      confirm(msg) {
        confirmCalls.push(String(msg));
        return confirmHandler ? confirmHandler(String(msg)) : true;
      },
      localStorage: {
        getItem: (k) => (localStorageMap.has(k) ? localStorageMap.get(k) : ""),
        setItem: (k, v) => localStorageMap.set(k, String(v)),
        removeItem: (k) => localStorageMap.delete(k),
      },
      sessionStorage: {
        getItem: (k) => (sessionStorageMap.has(k) ? sessionStorageMap.get(k) : ""),
        setItem: (k, v) => sessionStorageMap.set(k, String(v)),
        removeItem: (k) => sessionStorageMap.delete(k),
      },
    },
    history: {
      replaceState(_state, _title, url) {
        locationObj.hash = String(url || "");
        hashHistory.push(String(url || ""));
      },
    },
    URLSearchParams: NodeURLSearchParams,
    URL,
    setTimeout: () => 0,
    clearTimeout: () => {},
    setInterval: () => 0,
    clearInterval: () => {},
    fetch: async (url, opts = {}) => {
      fetchCalls.push({ url: String(url), method: String(opts?.method || "GET").toUpperCase(), opts });
      if (fetchHandler) return fetchHandler(String(url), opts);
      return jsonResponse({}, 404);
    },
    console,
  };
  sandbox.window.parent = sandbox.window;
  sandbox.globalThis = sandbox;
  const context = vm.createContext(sandbox);
  const code = fs.readFileSync(path.join(REPO_ROOT, "studio_frontend", "app.js"), "utf8");
  vm.runInContext(code, context, { filename: "studio_frontend/app.js" });

  // 清空 boot 阶段产生的初始 fetch / postMessage 记录，便于测试聚焦目标交互
  fetchCalls.length = 0;
  postedToFrames.length = 0;
  hashHistory.length = 0;

  return {
    ui: sandbox.__studioUiTruth__,
    document,
    localStorageMap,
    postedToFrames,
    fetchCalls,
    confirmCalls,
    hashHistory,
    locationObj,
  };
}

function makeStatus(links) {
  return {
    mode: "live",
    execution: { connected: true, projects: links.filter((l) => l.in_l3).map((l) => l.project_id) },
    links,
  };
}

/* ================================================================== *
 * 1. 抽屉卡片渲染：每个项目包含删除按钮、无 inline onclick、XSS 转义安全
 * ================================================================== */
{
  const h = createStudioHarness();
  const xssName = `月港<script>alert("x")</script>&测试`;
  const xssPid = `proj-"bad"&1`;
  h.ui.setStudioStatusForTest(
    makeStatus([
      {
        project_id: "proj-alpha",
        project_name: "星际矿工",
        l1_stage: "FROZEN",
        l2_state: "RUNNING",
        in_l2: true,
        in_l3: true,
        l3_busy: true,
        sync_status: "ALIGNED",
      },
      {
        project_id: xssPid,
        project_name: xssName,
        l1_stage: "STEP1_CARD_PICK",
        in_l1: true,
        in_l2: false,
        in_l3: false,
        sync_status: "L1_IN_PROGRESS",
      },
    ])
  );
  h.ui.setActiveProject("proj-alpha", { broadcast: false, persist: false });
  h.ui.renderLinksPopover();

  const html = h.document.getElementById("links-list").innerHTML;
  assert.ok(html.includes('data-project-delete="proj-alpha"'), "应为 proj-alpha 渲染删除按钮");
  assert.ok(
    html.includes('data-project-delete="proj-&quot;bad&quot;&amp;1"'),
    "应安全转义含特殊字符的 project_id"
  );
  assert.ok(!html.includes("<script>"), "项目名称中的 <script> 必须转义，不得原样注入 HTML");
  assert.ok(!/\bonclick\s*=/i.test(html), "渲染卡片不得包含任何 inline onclick 属性");
  assert.ok(html.includes('data-project-busy="1"'), "运行中的项目应标记 data-project-busy 提示");
  const deleteMatches = html.match(/data-project-delete="/g) || [];
  assert.equal(deleteMatches.length, 2, "每个项目卡片均应恰好有一个删除按钮");
}

/* ================================================================== *
 * 2. 取消 confirm：确认文案包含项目名与 ID，且不发任何 DELETE 请求
 * ================================================================== */
{
  const h = createStudioHarness({
    confirmHandler: () => false,
    fetchHandler: async () => {
      throw new Error("取消删除时绝不能发起网络请求");
    },
  });
  h.ui.setStudioStatusForTest(
    makeStatus([
      { project_id: "proj-keep", project_name: "月港引航", l1_stage: "FROZEN", in_l1: true, sync_status: "ALIGNED" },
    ])
  );
  h.ui.setActiveProject("proj-keep", { broadcast: false, persist: false });
  h.fetchCalls.length = 0;

  const res = await h.ui.deleteProject("proj-keep");
  assert.equal(res.ok, false);
  assert.equal(res.cancelled, true);
  assert.equal(h.confirmCalls.length, 1, "点击删除应触发一次 confirm 二次确认");
  assert.ok(h.confirmCalls[0].includes("月港引航"), "确认文案必须包含项目名称");
  assert.ok(h.confirmCalls[0].includes("proj-keep"), "确认文案必须包含项目 ID");
  assert.ok(h.confirmCalls[0].includes("不可恢复"), "确认文案必须提示不可恢复");
  assert.equal(h.fetchCalls.length, 0, "取消 confirm 时不得触发任何 fetch/DELETE 请求");
  assert.equal(h.ui.getStudioState().activeProjectId, "proj-keep", "取消后当前激活项目保持不变");
}

/* ================================================================== *
 * 3. 确认删除非当前项目：委托点击 + 防双击 + 刷新列表 + 保留当前项目 + warnings toast
 * ================================================================== */
{
  let releaseDelete = null;
  let serverLinks = [
    { project_id: "proj-active", project_name: "保留主项目", l1_stage: "FROZEN", in_l1: true, in_l2: false, in_l3: false, sync_status: "L1_IN_PROGRESS" },
    { project_id: "proj-other", project_name: "待删旧草稿", l1_stage: "STEP0_BOUNDARY", in_l1: true, in_l2: false, in_l3: false, sync_status: "L1_IN_PROGRESS" },
  ];

  const h = createStudioHarness({
    confirmHandler: () => true,
    fetchHandler: async (url, opts) => {
      const method = String(opts?.method || "GET").toUpperCase();
      if (method === "DELETE" && url === "/api/studio/projects/proj-other") {
        assert.equal(opts?.headers?.["Content-Type"], "application/json", "DELETE 请求必须携带 JSON Content-Type 头");
        await new Promise((resolve) => {
          releaseDelete = resolve;
        });
        serverLinks = serverLinks.filter((x) => x.project_id !== "proj-other");
        return jsonResponse(
          {
            ok: true,
            project_id: "proj-other",
            deleted: { deliberation: true, orchestrator: false, execution: false, handoff: false },
            warnings: ["历史快照目录已不存在"],
          },
          200
        );
      }
      if (method === "GET" && url === "/api/studio/status") {
        return jsonResponse(makeStatus(serverLinks), 200);
      }
      return jsonResponse({}, 404);
    },
  });

  h.ui.setStudioStatusForTest(makeStatus(serverLinks));
  h.ui.setActiveProject("proj-active", { broadcast: false, persist: true });
  h.ui.setLinksOpen(false);
  h.ui.renderLinksPopover();
  h.fetchCalls.length = 0;

  // 通过 #links-list 事件委托触发点击，同时验证 stopPropagation 与按钮禁用防双击
  let stopped = false;
  const fakeBtn = {
    disabled: false,
    textContent: "删除",
    dataset: { projectDelete: "proj-other", projectName: "待删旧草稿" },
    closest(sel) {
      return sel === "[data-project-delete]" ? this : null;
    },
  };
  const linksList = h.document.getElementById("links-list");
  linksList.dispatchEvent({
    type: "click",
    target: fakeBtn,
    stopPropagation() {
      stopped = true;
    },
  });

  assert.equal(stopped, true, "点击删除按钮应阻止冒泡，避免误关闭抽屉");
  assert.equal(fakeBtn.disabled, true, "请求进行中按钮必须进入禁用态");
  assert.equal(fakeBtn.textContent, "删除中…", "请求进行中按钮应显示删除中状态");

  // 模拟双击：请求未完成前再次点击不会重复发 DELETE
  linksList.dispatchEvent({ type: "click", target: fakeBtn, stopPropagation() {} });
  const deleteCallsInFlight = h.fetchCalls.filter((c) => c.method === "DELETE");
  assert.equal(deleteCallsInFlight.length, 1, "双击防抖应保证仅发出一次 DELETE 请求");

  // 放行后端响应并等待刷新完成
  releaseDelete();
  await new Promise((r) => setTimeout(r, 15));

  assert.equal(
    h.fetchCalls.some((c) => c.method === "GET" && c.url === "/api/studio/status"),
    true,
    "删除成功后必须重新拉取 /api/studio/status"
  );
  assert.equal(h.ui.getStudioState().activeProjectId, "proj-active", "删除非当前项目后，当前激活项目必须保持不变");
  assert.equal(h.localStorageMap.get("rjgc_studio_active_project_v1"), "proj-active");
  assert.equal(h.document.getElementById("links-count-pill").textContent, "1", "顶部全部项目计数应刷新为 1");

  const toasts = h.ui.getToastSnapshot();
  const okToast = toasts.find((t) => t.kind === "ok");
  assert.ok(okToast, "删除成功应弹出 ok toast");
  assert.ok(okToast.msg.includes("已删除项目「待删旧草稿」"), `成功 toast 应包含项目名，实际：${okToast.msg}`);
  assert.ok(okToast.msg.includes("历史快照目录已不存在"), `非空 warnings 应简短附带在 toast 中，实际：${okToast.msg}`);
}

/* ================================================================== *
 * 4. 删除当前激活项目（仍有剩余项目）：自动切换至第一个剩余项目，不向已删项目发 404
 * ================================================================== */
{
  let serverLinks = [
    { project_id: "proj-cur", project_name: "当前项目", l1_stage: "FROZEN", l2_state: "RUNNING", in_l1: true, in_l2: true, in_l3: true, sync_status: "ALIGNED" },
    { project_id: "proj-next", project_name: "顺位项目", l1_stage: "STEP2_FROZEN", in_l1: true, in_l2: false, in_l3: false, sync_status: "L1_IN_PROGRESS" },
  ];

  const h = createStudioHarness({
    confirmHandler: () => true,
    fetchHandler: async (url, opts) => {
      const method = String(opts?.method || "GET").toUpperCase();
      if (method === "DELETE" && url === "/api/studio/projects/proj-cur") {
        serverLinks = serverLinks.filter((x) => x.project_id !== "proj-cur");
        return jsonResponse({ ok: true, project_id: "proj-cur", deleted: { deliberation: true, orchestrator: true, execution: true, handoff: true }, warnings: [] }, 200);
      }
      if (method === "GET" && url === "/api/studio/status") {
        return jsonResponse(makeStatus(serverLinks), 200);
      }
      return jsonResponse({}, 404);
    },
  });

  h.ui.setStudioStatusForTest(makeStatus(serverLinks));
  h.ui.setActiveProject("proj-cur", { broadcast: false, persist: true });
  h.ui.setLiveStatusForTest({ project_id: "proj-cur", busy: false, total_groups: 2, merged_groups: 1 });
  h.fetchCalls.length = 0;
  h.postedToFrames.length = 0;

  const res = await h.ui.deleteProject("proj-cur");
  assert.equal(res.ok, true);
  assert.equal(h.ui.getStudioState().activeProjectId, "proj-next", "删除当前激活项目后应自动切换到剩余第一个项目");
  assert.equal(h.localStorageMap.get("rjgc_studio_active_project_v1"), "proj-next");
  assert.ok(h.locationObj.hash.includes("project=proj-next"), `URL hash 应更新为新项目，实际：${h.locationObj.hash}`);
  assert.equal(
    h.postedToFrames.some((p) => p.msg?.type === "studio:select-project" && p.msg?.project_id === "proj-next"),
    true,
    "切换至剩余项目后应广播 studio:select-project 给子 iframe"
  );
  const deadPolls = h.fetchCalls.filter((c) => c.method === "GET" && c.url.includes("proj-cur"));
  assert.deepEqual(deadPolls, [], `删除当前项目后绝不能再向已删项目发 GET 轮询，实际：${JSON.stringify(deadPolls)}`);
}

/* ================================================================== *
 * 5. 删除最后一个激活项目：彻底清空状态，切回策划新建态，不再发 404 轮询
 * ================================================================== */
{
  let serverLinks = [
    { project_id: "proj-last", project_name: "唯一项目", l1_stage: "FROZEN", l2_state: "LOADED", in_l1: true, in_l2: true, in_l3: true, sync_status: "ALIGNED" },
  ];

  const h = createStudioHarness({
    confirmHandler: () => true,
    fetchHandler: async (url, opts) => {
      const method = String(opts?.method || "GET").toUpperCase();
      if (method === "DELETE" && url === "/api/studio/projects/proj-last") {
        serverLinks = [];
        return jsonResponse({ ok: true, project_id: "proj-last", deleted: { deliberation: true, orchestrator: true, execution: true, handoff: true }, warnings: [] }, 200);
      }
      if (method === "GET" && url === "/api/studio/status") {
        return jsonResponse(makeStatus(serverLinks), 200);
      }
      return jsonResponse({}, 404);
    },
  });

  h.ui.setStudioStatusForTest(makeStatus(serverLinks));
  h.ui.switchLayer("orchestrator", { projectId: "proj-last" });
  h.ui.setLiveStatusForTest({ project_id: "proj-last", busy: false, total_groups: 1, merged_groups: 0 });
  h.fetchCalls.length = 0;
  h.postedToFrames.length = 0;

  const res = await h.ui.deleteProject("proj-last");
  assert.equal(res.ok, true);

  const st = h.ui.getStudioState();
  assert.equal(st.activeProjectId, "", "无剩余项目时 activeProjectId 必须置空");
  assert.equal(st.activeLayer, "deliberation", "无剩余项目时应切回策划构思页新建态");
  assert.equal(st.liveStatus, null, "无剩余项目时 liveStatus 必须清空");
  assert.equal(h.localStorageMap.has("rjgc_studio_active_project_v1"), false, "localStorage 不得残留已删项目 ID");
  assert.equal(h.locationObj.hash, "#layer=deliberation", `hash 不得残留已删 project 参数，实际：${h.locationObj.hash}`);
  assert.equal(h.document.getElementById("links-count-pill").textContent, "0");
  assert.equal(h.document.getElementById("studio-active-project").classList.contains("hidden"), true, "项目徽章应隐藏");
  assert.equal(
    h.postedToFrames.some((p) => p.frame === "frame-deliberation" && p.msg?.type === "studio:new-project"),
    true,
    "清空项目后应通知策划构思页进入干净新建态"
  );

  // 触发后续轮询，验证绝不向已删 proj-last 发 404 请求
  h.fetchCalls.length = 0;
  await h.ui.pollActiveProjectLive();
  assert.deepEqual(h.fetchCalls, [], "置空后轮询不得再发出任何指向已删项目的请求");
}

/* ================================================================== *
 * 6. 后端返回 409 运行中冲突：弹出中文错误 toast、恢复按钮、不从列表误删
 * ================================================================== */
{
  const initialLinks = [
    { project_id: "proj-busy", project_name: "正在构建的游戏", l1_stage: "FROZEN", l2_state: "RUNNING", in_l1: true, in_l2: true, in_l3: true, l3_busy: true, sync_status: "ALIGNED" },
  ];
  const conflictMsg = "该项目当前有任务正在运行，请先停止或暂停后再删除。";

  const h = createStudioHarness({
    confirmHandler: () => true,
    fetchHandler: async (url, opts) => {
      const method = String(opts?.method || "GET").toUpperCase();
      if (method === "DELETE" && url === "/api/studio/projects/proj-busy") {
        return jsonResponse({ error_code: "ERR_EXEC_CONFLICT", message: conflictMsg }, 409);
      }
      return jsonResponse({}, 404);
    },
  });

  h.ui.setStudioStatusForTest(makeStatus(initialLinks));
  h.ui.setActiveProject("proj-busy", { broadcast: false, persist: true });
  h.ui.renderLinksPopover();
  h.fetchCalls.length = 0;

  const triggerBtn = { disabled: false, textContent: "删除" };
  const res = await h.ui.deleteProject("proj-busy", { triggerBtn });

  assert.equal(res.ok, false);
  assert.equal(res.error?.status, 409);
  assert.equal(triggerBtn.disabled, false, "409 冲突后按钮必须恢复可点状态");
  assert.equal(triggerBtn.textContent, "删除", "409 冲突后按钮文案必须恢复为「删除」");
  assert.equal(h.ui.getStudioState().activeProjectId, "proj-busy", "409 冲突后不得清空当前激活项目");

  h.ui.renderLinksPopover();
  const listHtml = h.document.getElementById("links-list").innerHTML;
  assert.ok(listHtml.includes('data-project-row="proj-busy"'), "409 冲突后不得把项目从列表误删");

  const toasts = h.ui.getToastSnapshot();
  const errToast = toasts.find((t) => t.kind === "err");
  assert.ok(errToast, "409 冲突必须弹出 err toast");
  assert.equal(errToast.msg, conflictMsg, "错误 toast 应优先展示后端返回的中文 message");
}

/* ================================================================== *
 * 7. 静态资源版本号与微弱危险态样式检查
 * ================================================================== */
{
  const studioHtml = fs.readFileSync(path.join(REPO_ROOT, "studio_frontend", "index.html"), "utf8");
  const appVer = studioHtml.match(/app\.js\?v=(\d+)\.(\d+)\.(\d+)/);
  const cssVer = studioHtml.match(/styles\.css\?v=(\d+)\.(\d+)\.(\d+)/);
  assert.ok(appVer, "studio_frontend/index.html 必须保留 app.js 版本号");
  assert.ok(cssVer, "studio_frontend/index.html 必须保留 styles.css 版本号");
  assert.ok(
    Number(appVer[1]) > 7 || Number(appVer[2]) > 6 || Number(appVer[3]) >= 27,
    `studio_frontend/index.html app.js 版本号应递增至 >= 7.6.27，当前：${appVer[0]}`
  );
  assert.ok(
    Number(cssVer[1]) > 7 || Number(cssVer[2]) > 6 || Number(cssVer[3]) >= 10,
    `studio_frontend/index.html styles.css 版本号应递增至 >= 7.6.10，当前：${cssVer[0]}`
  );

  const cssText = fs.readFileSync(path.join(REPO_ROOT, "studio_frontend", "styles.css"), "utf8");
  assert.ok(cssText.includes(".studio-btn.link-delete-btn"), "studio_frontend/styles.css 应定义克制的删除按钮危险态样式");
}

console.log("PASS test_item41_delete_project_ui.mjs");
