const projectSelect = document.getElementById("screen-project");
const groupList = document.getElementById("screen-groups");
const banner = document.getElementById("screen-version");
const statusLine = document.getElementById("screen-status");
const statuses = { READY: "可派发", DISPATCHED: "已派发", BLOCKED: "等待前置", OWNERSHIP_BLOCKED: "编排已接管",
  WAITING_AUTHORIZATION: "待授权", DELIVERED: "已交付", TECH_ACCEPTED: "技术接收", TECH_REJECTED: "技术拒收",
  MILESTONE_ACTIVE: "已生效", FROZEN: "已冻结", ABANDONED: "已放弃" };

async function read(url) {
  const response = await fetch(url);
  if (!response.ok) throw new Error(`无法读取执行状态（${response.status}）`);
  return response.json();
}

function element(tag, value) {
  const node = document.createElement(tag);
  node.textContent = value;
  return node;
}

let request = 0;
async function refresh() {
  const id = ++request;
  try {
    const projects = await read("api/projects");
    if (id !== request) return;
    const current = projectSelect.value;
    projectSelect.replaceChildren(...projects.map((project) => new Option(project, project)));
    if (projects.includes(current)) projectSelect.value = current;
    const target = projectSelect.value;
    if (!target) {
      statusLine.textContent = "当前没有项目。";
      banner.textContent = "";
      groupList.replaceChildren();
      return;
    }
    const snapshot = await read(`api/projects/${encodeURIComponent(target)}`);
    if (id !== request) return;
    banner.textContent = `${snapshot.spec_version} · 计划 r${snapshot.plan_revision} · 事件 ${snapshot.last_event_seq}`;
    statusLine.textContent = snapshot.groups.length ? "" : "当前项目没有执行组。";
    groupList.replaceChildren(...snapshot.groups.map((group) => {
      const card = element("article", "");
      card.className = "exec-group";
      const approved = group.progress.reduce((sum, row) => sum + row.approved, 0);
      const pending = group.progress.reduce((sum, row) => sum + row.pending, 0);
      const missing = group.progress.length ? group.progress.reduce((sum, row) => sum + row.missing, 0) : group.total;
      const bar = element("progress", "");
      bar.max = group.total;
      bar.value = approved;
      bar.setAttribute("aria-label", "审批进度");
      card.append(element("h2", group.group_id), element("p", statuses[group.status] || group.status), bar,
        element("p", `已批 ${approved} / ${group.total} · 待批 ${pending} · 缺件 ${missing}`));
      if (group.depends_on.length) card.append(element("p", `前置 ${group.depends_on.join("、")}`));
      return card;
    }));
  } catch (error) {
    if (id === request) statusLine.textContent = error.message;
  }
}

projectSelect.addEventListener("change", refresh);
void refresh();
setInterval(refresh, 5000);
