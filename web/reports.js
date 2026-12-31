import { $, api, post, escapeHtml as esc, label, badge, short, formatTime, formatJson,
  money, facts, empty, action, eventKey, toast } from "./ui.js";

let selected;
let timer;
let generation = 0;
const running = new Set(["PENDING", "PLANNING", "EXECUTING", "REVIEWING"]);

function coverage(scope, expired) {
  if (expired) return empty("正文已过期", "仅保留版本和审查统计。");
  if (!scope?.status) return empty("未记录覆盖范围", "请查看下方的原始报告。");
  const gaps = (scope.files || []).filter(file => file.status !== "reviewed");
  const reasons = (scope.reasons || []).map(reason => `<li>${label(reason)}</li>`);
  const rows = gaps.map(file => `<li><code>${esc(file.path)}</code> · ${label(file.reason)}</li>`);
  return `<div class="coverage">
    <div class="panel-head">${badge(scope.status, scope.status === "complete" ? "ok" : "warn")}
      <strong>${scope.reviewed} / ${scope.total} 个文件</strong></div>
    <meter aria-label="文件审查比例" min="0" max="${Math.max(scope.total,1)}" value="${scope.reviewed}"></meter>
    <small>未审 ${scope.unreviewed} · 策略排除 ${scope.excluded}</small>
    ${rows.length + reasons.length ? `<details open><summary>覆盖缺口</summary><ul>${reasons.join("")}${rows.join("")}</ul></details>` : ""}
  </div>`;
}

function witness(decision) {
  const w = decision.witness || {};
  const location = ref => ref ? `${esc(ref.path)}:${esc(ref.line)}` : "未知";
  const result = ref => ref?.error || (ref && "value" in ref ? JSON.stringify(ref.value) : "未确认");
  return `<div class="proof">
    <div class="panel-head"><b>${esc(w.symbol)}(${esc((w.args || []).map(v => JSON.stringify(v)).join(", "))})</b>
      ${badge(decision.status, decision.status === "confirmed" ? "alert" : "warn")}</div>
    <code>${[w.caller, ...(w.via || []), w.change].map(location).join(" → ")}</code>
    <div class="pair">
      <div><small>变更前 · ${short(w.before?.sha)}</small><strong>${esc(result(w.before))}</strong></div>
      <div><small>变更后 · ${short(w.after?.sha)}</small><strong>${esc(result(w.after))}</strong></div>
    </div>
    <small>${label(decision.reason)}${w.blocker ? " · " + location(w.blocker) : ""}</small>
  </div>`;
}

function findingRow(f, ids) {
  const key = f.gate?.finding_id;
  const tone = ["critical","high"].includes(f.severity) ? "alert" : "warn";
  return `<li class="finding">
    <div class="line">${badge(f.severity, tone)}<code>${esc(f.path)}:${esc(f.line)}</code>
      <small>${f.gate?.side === "base" ? "旧版本 · " : ""}${label(f.source)} · ${esc(f.rule_id)}</small></div>
    <h3>${esc(f.title)}</h3><p>${esc(f.explanation)}</p>
    ${f.evidence ? `<pre>${esc(f.evidence)}</pre>` : ""}
    ${f.fix ? `<p>${esc(f.fix)}</p>` : ""}
    ${ids.includes(key) ? `<button class="secondary" data-preview="${esc(key)}">预览修复补丁</button>` : ""}
  </li>`;
}

function render(task) {
  const {report, actions, publication} = task;
  const run = report?.execution || {};
  const rev = run.revision || {};
  const proofs = run.behavior?.decisions || [];
  const findings = report?.findings || [];
  const cases = run.case_ids || [];
  const version = rev.head_sha || task.input.head_sha || task.input.github_revision?.[1];
  const cost = run.llm_calls === 0 ? "无调用" : money(run.estimated_cost_usd);
  const updates = (task.updates || []).map(x => `${esc(x.kind)} · ${label(x.status)}`);
  const uncertain = publication?.status === "UNCERTAIN" || task.updates?.some(x => x.status === "uncertain");
  const evidence = findings.length ? `<ol>${findings.map(f => findingRow(f, actions.repairable)).join("")}</ol>`
    : empty(run.coverage?.status === "complete" ? "本次未发现问题" : "本次没有已确认的发现", "结论仅适用于已覆盖的变更。");
  $("#report-view").innerHTML = `
    <div class="panel-head"><h2>${esc(task.repository)} ${task.pull_request ? "#"+esc(task.pull_request) : ""}</h2>
      ${badge(task.state, task.state === "FAILED" ? "alert" : "")}</div>
    <div class="line compact"><code>${version ? short(rev.base_sha) + " → " + short(version) : "diff " + short(rev.diff_sha256 || task.input.diff_sha256)}</code>
      <span>${label(run.profile)} · ${esc(formatTime(task.created_at))}</span></div>
    <div class="actions">
      ${actions.resume ? '<button data-task-action="resume">重试任务</button>' : ""}
      ${actions.cancel ? '<button class="secondary" data-task-action="cancel">取消任务</button>' : ""}
      ${actions.export ? '<button class="secondary" data-task-action="export">导出元数据</button>' : ""}
      ${cases.length && actions.feedback ? `<a href="#inbox/${esc(task.id)}">查看 ${cases.length} 项复核 →</a>` : ""}
    </div>
    ${task.error ? `<p class="error">${esc(task.error)}</p>` : ""}
    ${uncertain ? '<p role="status">GitHub 发布结果待核对。请先检查 PR 上的回执，避免重复发布。</p>' : ""}
    ${!report ? `<p>${running.has(task.state) ? "正在处理，页面会自动刷新。" : "没有生成审查报告。"}</p>` :
      coverage(run.coverage, run.expired) + (run.expired ? "" : `
        <div class="line compact">${run.llm_calls === 0 ? "未调用模型" : `${run.llm_calls ?? "未知"} 次模型调用 · 估算费用 ${cost}`}
          · ${esc(run.snapshot?.mode || "未绑定源码")}</div>
        ${proofs.length ? `<h3>行为证据</h3>${proofs.map(witness).join("")}` : ""}
        <h3>审查发现 · ${findings.length}</h3>${evidence}
        <details><summary>覆盖摘要与发布状态</summary>
          <p>${publication ? label(publication.status) : "未安排发布"} ${updates.join(" · ")}</p>
          <pre>${esc(task.check_preview.output.summary)}</pre>
          ${facts([["审查版本",rev.version],["用量",run.total_tokens],["已报告费用",money(run.reported_cost_usd)]])}
        </details>`)}
  `;
  $("#task-report").textContent = formatJson(task);
  $("#report-raw").hidden = false;
}

function feedbackFields() {
  const missed = $("#feedback-category").value === "missed_issue";
  $("#feedback-missed-fields").classList.toggle("hidden", !missed);
  $("#feedback-finding").disabled = missed;
  $("#feedback-finding").required = !missed;
}

async function feedbackHistory(id) {
  const data = await api(`/v1/tasks/${id}/feedback`);
  if (id !== selected?.id) return;
  $("#task-feedback-history").innerHTML = data.cases.map(row =>
    `<div class="feedback-case"><b>${label(row.category)}</b><span>${esc(row.payload?.note)}</span>
       ${badge(row.label_status || (row.resolved ? "已处理" : "待处理"))}</div>`
  ).join("");
}

function setupFeedback(task) {
  const list = task.report.findings || [];
  $("#feedback-form").reset();
  $("#feedback-result").textContent = "";
  $("#task-feedback-history").replaceChildren();
  $("#feedback-finding").innerHTML = list.map((item,i) =>
    `<option value="${i}">${esc(item.path)}:${esc(item.line)} · ${esc(item.rule_id)}</option>`).join("");
  $("#feedback-category").value = list.length ? "false_positive" : "missed_issue";
  feedbackFields();
  $("#feedback-panel").hidden = false;
  feedbackHistory(task.id).catch(error => toast(error.message));
}

export function leaveReport() {
  clearTimeout(timer);
  generation++;
  selected = null;
  $("#report-raw").hidden = true;
  $("#report-raw").open = false;
  $("#task-report").textContent = "";
  $("#feedback-panel").hidden = true;
  $("#feedback-form").reset();
  $("#repair-panel").replaceChildren();
  $("#report-view").replaceChildren();
}

export async function openReport(id, refreshList) {
  leaveReport();
  if (!id) {
    $("#report-view").innerHTML = empty("还没有可查看的报告", "提交一份变更后再回来查看。");
    return;
  }
  const current = generation;
  $("#report-view").textContent = "正在读取报告…";
  async function update() {
    const task = await api(`/v1/tasks/${id}`);
    if (generation !== current) return;
    const previous = selected;
    selected = task;
    render(task);
    if (previous && previous.state !== task.state) refreshList();
    if (task.actions.feedback) setupFeedback(task);
    if (running.has(task.state)) timer = setTimeout(() => update().catch(error => toast(error.message)), 1800);
  }
  try {
    await update();
  } catch (error) {
    if (generation === current) $("#report-view").textContent = error.message;
  }
}

$("#feedback-category").addEventListener("change", feedbackFields);
$("#feedback-form").addEventListener("submit", event => {
  event.preventDefault();
  const form = event.currentTarget;
  const task = selected;
  const fields = new FormData(form);
  const category = fields.get("category");
  const note = fields.get("note").trim();
  const finding = category === "missed_issue" ? {
    rule_id: fields.get("rule_id"), path: fields.get("path"), line: Number(fields.get("line")) || null,
  } : task.report.findings[Number(fields.get("finding_index"))];
  action(event.submitter, "保存中…", async () => {
    await post(`/v1/tasks/${task.id}/feedback`, {category, note, finding, event_key: eventKey()});
    if (selected !== task) return;
    setupFeedback(task);
    $("#feedback-result").textContent = "反馈已保存，等待审核。";
  });
});

function download(task, data) {
  const file = new Blob([formatJson(data)], {type:"application/json"});
  const link = document.createElement("a");
  link.href = URL.createObjectURL(file);
  link.download = `review-${task.id}.json`;
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 1500);
}

function displayPatch(preview, task) {
  const root = $("#repair-panel");
  const state = {preview:"待审批", verified:"已验证", failed:"验证未通过"}[preview.state];
  root.innerHTML = `<h3>修复补丁 · ${state}</h3>
    <small>提交 ${short(preview.head_sha)} · 摘要 ${short(preview.digest)}</small>
    <pre>${esc(preview.patch)}</pre>
    <p>仅检查语法和复现输入的行为，不执行仓库脚本，不写入 GitHub。</p>
    ${preview.state === "preview" ? `<form><label>审批理由<input required maxlength="1000" name="reason"></label>
      <button type="submit">批准并验证</button></form>` :
      `<p role="status">${esc(preview.checks.reason || "已恢复原有行为，补丁未写入仓库。")}</p>`}`;
  root.scrollIntoView({block:"nearest"});
  $("form", root)?.addEventListener("submit", event => {
    event.preventDefault();
    const reason = new FormData(event.currentTarget).get("reason");
    action(event.submitter, "验证中…", async () => {
      const outcome = await post(`/v1/repairs/${preview.id}/approve`,
        {digest:preview.digest, head_sha:preview.head_sha, reason});
      if (task === selected) displayPatch(outcome, task);
    });
  });
}

$("#report-view").addEventListener("click", event => {
  const button = event.target.closest("button");
  if (!button || !selected) return;
  const task = selected;
  const job = button.dataset.taskAction;
  action(button, "处理中…", async () => {
    const url = `/v1/tasks/${task.id}`;
    if (button.dataset.preview) {
      const result = await post(url + "/fix", {finding_id:button.dataset.preview});
      if (task === selected) displayPatch(result, task);
    } else if (job === "export") {
      download(task, await post(url + "/export"));
    } else if (job === "cancel" || job === "resume") {
      await post(`${url}/${job}`);
      if (task === selected) window.dispatchEvent(new Event("refresh-view"));
    }
  });
});
