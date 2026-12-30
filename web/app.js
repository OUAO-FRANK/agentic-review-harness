import { $, $$, api, post, action, setToken, signedIn, setButtonBusy, escapeHtml,
  formatJson, formatTime, toast, labels, badge, empty, facts, eventKey } from "./ui.js";
import { openReport, leaveReport } from "./reports.js";
import { loadInbox, loadOperations, windowName } from "./operations.js";

const titles = {overview:"工作台", tasks:"审查记录", review:"发起审查", inbox:"人工复核",
  operations:"运行监控", skills:"审查技能", evolution:"演进实验室"};
const roles = {admin:"管理员", developer:"开发者", maintainer:"维护者", auditor:"审计员"};
let viewer;
let navigation = 0;
let taskList = [];
let activeTask;

function runState(task) {
  const state = task.state === "SUCCESS" ? task.coverage || "unknown" : task.state;
  const tone = state === "FAILED" ? "alert" : state === "complete" ? "ok"
    : ["partial","excluded","unknown"].includes(state) ? "warn" : "";
  return {state, tone};
}

function taskRow(task) {
  const {state, tone} = runState(task);
  const number = task.pull_request ? `PR #${task.pull_request}` : "手动";
  const count = task.findings == null || !task.coverage || state === "expired" ? "" : ` · ${task.findings} 项发现`;
  return `<a class="task-row ${activeTask === task.id ? "current" : ""}" href="#tasks/${escapeHtml(task.id)}">
    <span class="task-copy"><strong>${escapeHtml(task.repository)}</strong>
      <small><span>${escapeHtml(number)} · ${formatTime(task.created_at)}</span><span>${count}</span></small></span>${badge(state,tone)}</a>`;
}

function dashboard(data) {
  const { tasks, inbox, operations: ops } = data;
  const strip = [...tasks].reverse().map(task => {
    const {state, tone} = runState(task);
    const number = task.pull_request ? "#"+task.pull_request : task.id.slice(0,5);
    const caption = `${task.repository} · ${number} · ${labels[state] || state}`;
    return `<a class="commit ${tone}" href="#tasks/${escapeHtml(task.id)}"
      title="${escapeHtml(caption)}" aria-label="${escapeHtml(caption)}">
      <i></i><code>${escapeHtml(number)}</code></a>`;
  }).join("");
  $("#run-strip").innerHTML = tasks.length ? `
    <div class="change-stream">${strip}</div>
    <div class="legend"><span>从旧到新 · 最近 ${tasks.length} 条</span>
      <span class="ok">完整覆盖</span><span class="warn">需补查</span>
      <span class="alert">失败</span><span>其他状态</span></div>` : empty("还没有审查记录", "从一份统一格式的 diff 开始。");
  const stream = $(".change-stream");
  if (stream) stream.scrollLeft = stream.scrollWidth;
  $("#recent-tasks").innerHTML = tasks.slice(0, 7).map(taskRow).join("") || empty("等待首次提交");
  const failed = tasks.filter(row => row.state === "FAILED").length;
  const todo = [[inbox.active, "待核实问题", "#inbox"], [inbox.pending, "待审核反馈", "#inbox/labels"],
                [failed, "近期失败任务", "#tasks"]];
  $("#next-actions").innerHTML = `<h2>待处理</h2>` + todo.filter(([count]) => count != null)
    .map(([count, title, url]) => `<a class="todo" href="${url}"><span>${title}</span><b>${count}　→</b></a>`).join("");
  $("#window-summary").innerHTML = `<div class="panel-head"><h2>执行情况</h2><small>${windowName(ops.window_seconds)}</small></div>`
    + facts([["排队中",ops.queued],["执行中",ops.running],["待发布",ops.pending_publications],
             ["已结束",ops.tasks_total],["部分覆盖或排除",ops.usage.degraded]])
    + (viewer.permissions.includes("manage") ? '<a href="#operations">查看队列与费用 →</a>' : "");
}

function filterTasks() {
  const filter = $("#task-filter").value.trim().toLowerCase();
  const rows = taskList.filter(row => `${row.repository} #${row.pull_request || ""} ${row.id}`.toLowerCase().includes(filter));
  $("#task-count").textContent = `${rows.length} / ${taskList.length}`;
  $("#all-tasks").innerHTML = rows.length ? rows.map(taskRow).join("") : empty("没有匹配的记录");
}

async function refreshTasks(current) {
  const data = await api("/api/tasks?limit=200");
  if (!current()) return;
  taskList = data.tasks;
  activeTask ||= taskList[0]?.id;
  filterTasks();
  const row = $("#all-tasks .current");
  if (row) row.scrollIntoView({block:"nearest"});
}

function runtime(llm, local) {
  const detail = local ? "本地规则与静态证据，无模型调用" :
    llm.enabled ? `${llm.provider} · ${llm.model}` : "模型未配置，审查暂不可用";
  $("#review-mode").textContent = detail;
  $("#review-form button").disabled = !(local || llm.enabled);
  $("#llm-runtime-status").textContent = local ? "本地" : llm.enabled ? "已启用" : "未启用";
  $("#llm-capability-detail").textContent = detail;
  $("#llm-runtime-model").textContent = local ? "local" : llm.model || "—";
  $("#system-status").textContent = local ? "本地模式" : llm.enabled ? "模型已配置" : "模型待配置";
}

function identity(data) {
  viewer = data.viewer;
  const user = viewer;
  const n = data.inbox.active;
  $("#operator").textContent = user.username;
  $("#workspace").textContent = `${user.tenant} · ${roles[user.role]}`;
  $("#logout").hidden = !signedIn();
  $$("[data-permission]").forEach(element => element.hidden = !user.permissions.includes(element.dataset.permission));
  $("#inbox-count").hidden = !n;
  $("#inbox-count").textContent = n;
  $("#connect").hidden = true;
  $("#login-overlay").hidden = true;
  $(".app-shell").hidden = false;
}

async function show() {
  const serial = ++navigation;
  const current = () => serial === navigation;
  leaveReport();
  const [view="overview", key] = (location.hash.slice(1) || "overview").split("/");
  try {
    const data = await api("/api/dashboard");
    if (!current()) return;
    identity(data);
    const route = $$(".nav-item").find(el => el.dataset.view === view && !el.hidden);
    if (!route) {
      location.replace("#overview");
      return;
    }
    $$(".view").forEach(el => el.hidden = el.id !== "view-"+view);
    $$(".nav-item").forEach(el => el.setAttribute("aria-current", el === route ? "page" : "false"));
    $("#page-title").textContent = titles[view];
    document.title = titles[view] + " · DiffLedger";
    window.scrollTo(0,0);
    runtime(data.llm, data.run_mode.effective === "local");
    activeTask = key && /^[a-f0-9-]+$/.test(key) ? key : undefined;
    if (view === "overview") dashboard(data);
    if (view === "operations") await loadOperations(data,current);
    if (view === "inbox") {
      const filter = key === "labels" && viewer.permissions.includes("manage") ? key :
        key === "all" || activeTask ? "all" : "active";
      await loadInbox(filter,activeTask,viewer,current);
    }
    if (view === "skills") await loadSkills();
    if (view === "evolution") await loadFailures();
    if (view === "tasks") {
      if (!key) $("#task-filter").value = "";
      await refreshTasks(current);
      if (!current()) return;
      await openReport(activeTask, () => refreshTasks(current).catch(error => toast(error.message)));
      if (current() && key && window.matchMedia("(max-width: 850px)").matches) {
        $("#task-detail").scrollIntoView({block:"start"});
      }
    }
  } catch (error) {
    if (!current()) return;
    $("#connect").textContent = error.message;
    toast(error.message);
  }
}

$("#task-filter").addEventListener("input", filterTasks);
$("#case-tabs").addEventListener("click", event => {
  const tab = event.target.closest("button");
  if (tab) location.hash = tab.dataset.filter === "active" ? "inbox" : "inbox/"+tab.dataset.filter;
});

// Keep a lost response retryable in this tab without persisting the diff.
let pendingReview;
$("#review-form").addEventListener("submit", event => {
  event.preventDefault();
  const form = new FormData(event.currentTarget);
  const body = {repository:form.get("repository").trim(), diff:form.get("diff")};
  if (form.get("pull_request")) body.pull_request = Number(form.get("pull_request"));
  if (form.get("base_sha") || form.get("head_sha")) {
    body.base_sha = form.get("base_sha");
    body.head_sha = form.get("head_sha");
  }
  const output = $("#review-result");
  action(event.submitter, "提交中…", async () => {
    output.textContent = "";
    try {
      const input = JSON.stringify(body);
      if (pendingReview?.input !== input) pendingReview = {input, key: eventKey()};
      const path = "/v1/reviews" + (form.get("async") ? "?async=true" : "");
      const result = await post(path, body, {"Idempotency-Key": pendingReview.key});
      pendingReview = undefined;
      $("#review-form").reset();
      updateDiffStats();
      location.hash = "tasks/" + result.task_id;
    } catch (error) {
      output.textContent = error instanceof TypeError || error instanceof SyntaxError
        ? "未收到完整响应。保留此页和原输入，连接恢复后重新提交，已受理的任务会自动复用。"
        : error.message;
    }
  });
});

function loginScreen() {
  pendingReview = undefined;
  navigation++;
  viewer = undefined;
  taskList = [];
  leaveReport();
  $("#login-overlay").hidden = false;
  $(".app-shell").hidden = true;
  $("#connect").hidden = true;
  $("#login-error").textContent = "";
  $("#login-form input").focus();
}

$("#login-form").addEventListener("submit", event => {
  event.preventDefault();
  const form = event.currentTarget;
  action(event.submitter, "登录中…", async () => {
    try {
      const result = await post("/v1/auth/login", Object.fromEntries(new FormData(form)));
      setToken(result.access_token);
      form.reset();
      await show();
    } catch (error) {
      $("#login-error").textContent = error.message;
    }
  });
});

$("#logout").onclick = () => {
  setToken("");
  location.replace(location.pathname);
};
$("#refresh").onclick = show;
window.addEventListener("login-required", loginScreen);
window.addEventListener("refresh-view", show);
window.addEventListener("hashchange", () => { if (viewer) show(); });

async function loadSkills() {
  const root = $("#skill-list");
  root.innerHTML = '<div class="skill-card loading"></div><div class="skill-card loading"></div>';
  try {
    const data = await api("/api/skills");
    const skills = (data.skills || []).filter((skill) => skill.name !== "llm-review");
    root.innerHTML = skills.length ? skills.map((skill) => `
      <article class="skill-card">
        <span class="skill-label">${skill.sandboxed ? "SANDBOXED SKILL" : "ACTIVE SKILL"}</span>
        <h3>${escapeHtml(skill.name)}</h3>
        <p>${escapeHtml(skill.description || "暂无能力描述")}</p>
        <span class="skill-meta">v${escapeHtml(skill.version)} · ${escapeHtml(skill.source)}</span>
      </article>`).join("") : '<div class="empty-state"><span><b>尚未加载 Skill</b>扫描目录以加载可用能力</span></div>';
  } catch (error) {
    root.innerHTML = '<div class="empty-state"><span>Skills 加载失败</span></div>';
    toast(error.message);
  }
}

async function loadFailures() {
  try {
    const [failuresData, status, runsData] = await Promise.all([
      api("/api/failures"),
      api("/v1/evolution/status"),
      api("/v1/evolution/runs?limit=5"),
    ]);
    $("#evolution-status").textContent = formatJson(status);
    const cases = failuresData.cases || [];
    const runs = runsData.runs || [];
    const failureHtml = cases.length
      ? cases.slice(0, 8).map((item) => `
          <div class="task-row">
            <span class="task-main"><span class="task-glyph">FC</span><span class="task-copy">
              <span class="task-name">${escapeHtml(labels[item.category] || item.category)}</span>
              <span class="task-meta"><span>${escapeHtml(item.task_id)}</span><span>${escapeHtml((item.payload || {}).note || "无说明")}</span></span>
            </span></span>
            <span class="status ${item.resolved ? "state-success" : "state-pending"}">${item.resolved ? "已解决" : "待处理"}</span>
          </div>`).join("")
      : '<div class="empty-state"><span><b>暂无失败反馈</b>系统当前没有未处理案例</span></div>';
    const historyHtml = runs.length
      ? `<p class="list-section-label">最近评测</p>${runs.map((run) => `
          <div class="task-row">
            <span class="task-main"><span class="task-glyph">V${escapeHtml(run.candidate_version)}</span><span class="task-copy">
              <span class="task-name">${escapeHtml(run.decision)}</span>
              <span class="task-meta">${Number(run.candidate_score).toFixed(3)} vs ${Number(run.baseline_score).toFixed(3)}</span>
            </span></span>
          </div>`).join("")}`
      : "";
    $("#failure-list").innerHTML = failureHtml + historyHtml;
  } catch (error) {
    $("#evolution-status").textContent = "暂时无法读取评测状态。";
    $("#failure-list").innerHTML = '<div class="empty-state"><span>反馈加载失败</span></div>';
    toast(error.message);
  }
}

$("#reload-skills").addEventListener("click", async () => {
  const button = $("#reload-skills");
  setButtonBusy(button, true, "正在扫描…");
  try {
    await api("/v1/skills/reload", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: "{}",
    });
    await loadSkills();
    toast("Skills 已重新加载");
  } catch (error) {
    toast(error.message);
  } finally {
    setButtonBusy(button, false);
  }
});

$("#evolution-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const button = $('button[type="submit"]', form);
  const values = new FormData(form);
  setButtonBusy(button, true, "正在评测…");
  try {
    const data = await api("/v1/evolution/propose", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ skill_name: values.get("skill_name"), prompt: values.get("prompt") }),
    });
    $("#evolution-result").classList.remove("empty");
    $("#evolution-result").textContent = formatJson(data);
    toast("新旧版本回放评测已完成");
    loadFailures();
  } catch (error) {
    toast(error.message);
  } finally {
    setButtonBusy(button, false);
  }
});

$("#auto-evolve").addEventListener("click", async () => {
  const button = $("#auto-evolve");
  setButtonBusy(button, true, "正在生成…");
  try {
    const data = await api("/v1/evolution/auto", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ skill_name: "llm-review" }),
    });
    $("#evolution-result").classList.remove("empty");
    $("#evolution-result").textContent = formatJson(data);
    toast("反馈候选评测已完成");
    loadFailures();
  } catch (error) {
    toast(error.message);
  } finally {
    setButtonBusy(button, false);
  }
});

const diffInput = $('textarea[name="diff"]', $("#review-form"));
const diffStats = $("#diff-stats");
function updateDiffStats() {
  const value = diffInput.value;
  const lines = value ? value.split(/\r?\n/).length : 0;
  diffStats.textContent = `${lines} 行，${value.length} 字符`;
}
diffInput.addEventListener("input", updateDiffStats);
updateDiffStats();


async function boot() {
  try {
    const health = await api("/health");
    if (health.auth_required && !signedIn()) loginScreen();
    else await show();
  } catch (error) {
    $("#connect").textContent = error.message + "，请检查服务后刷新页面。";
  }
}
boot();
