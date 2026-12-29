import { $, $$, api, badge, empty, escapeHtml as esc, facts, label, formatTime,
  post, money, short, action, eventKey, toast } from "./ui.js";

function decisionForm(row, feedback, viewer) {
  if (feedback && row.state !== "pending") return "";
  if (!feedback && !["open","claimed","deferred"].includes(row.state)) return "";
  if (row.owner && row.owner !== viewer.username) return "";
  const buttons = feedback ? [["approve","通过反馈"],["reject","驳回反馈"]]
    : [["accept","确认问题"],["reject","驳回问题"],["defer","延期"]];
  return `<form class="decision">
    <label>处理理由<input name="reason" placeholder="填写核实结果或尚缺的证据" maxlength="2000" required></label>
    <div class="actions">
      ${!feedback && !row.owner ? '<button type="submit" value="claim" formnovalidate>领取</button>' : ""}
      ${buttons.map(([value, title]) => `<button class="secondary" type="submit" value="${value}">${title}</button>`).join("")}
    </div>
  </form>`;
}

function caseCard(row, feedback, viewer) {
  const issue = (feedback ? row.detail?.finding : row.candidate?.raw) || {};
  const title = feedback ? label(row.category) : esc(issue.title || row.reason);
  const who = row.actor || row.owner || "未领取";
  const state = row.state;
  const log = row.history || [];
  return `<article class="panel case" data-item="${esc(row.id)}">
    <div class="panel-head">
      <div class="line">${badge(state, ["open","pending","deferred"].includes(state) ? "warn" : "")}
        <b>${title}</b></div>
      <a href="#tasks/${esc(row.task_id)}">查看审查 →</a>
    </div>
    <div class="line compact">
      <code>${esc(row.repository || issue.path || "反馈")}${row.pull_request ? " #"+esc(row.pull_request) : ""}</code>
      <code>${short(row.head_sha)}</code> · ${esc(who)} · ${formatTime(row.created)}
    </div>
    ${issue.path ? `<code>${esc(issue.path)}:${esc(issue.line)}</code>` : ""}
    ${feedback ? `<p>${esc(row.detail?.note || "未附说明")}</p>` :
        `<p>还需核实　${(row.missing || []).map(label).join(" · ")}</p>`}
    ${log.map(x => `<p class="history"><strong>${esc(x.actor)}</strong> ${label(x.action)}
      · ${formatTime(x.created)}　${esc(x.reason)}</p>`).join("")}
    ${decisionForm(row, feedback, viewer)}
  </article>`;
}

export async function loadInbox(filter, taskId, viewer, current) {
  const feedback = filter === "labels";
  const query = new URLSearchParams();
  if (taskId) query.set("task_id",taskId);
  if (feedback) query.set("pending","true");
  if (filter === "active") query.set("active","true");
  const root = $("#inbox-list");
  const kind = feedback ? "labels" : "cases";
  $$("#case-tabs button").forEach(b => b.setAttribute("aria-pressed", String(b.dataset.filter === filter)));
  root.textContent = "正在读取…";
  const data = await api(`/v1/${kind}?${query}`);
  if (!current()) return;
  const rows = data[kind];
  $("#case-count").textContent = `显示 ${rows.length} 项`;
  const back = taskId ? '<a href="#inbox">取消任务筛选</a>' : "";
  root.innerHTML = back + (rows.length ? rows.map(row => caseCard(row, feedback, viewer)).join("")
    : empty(feedback ? "当前没有待审核的反馈" : "当前没有匹配的复核记录",
            feedback ? "开发者提交的反馈会列在这里。" : "证据不足的判断会在这里等待人工核实。"));
  const byId = new Map(rows.map(row => [row.id, row]));
  $$("form",root).forEach(form => form.addEventListener("submit", event => {
    event.preventDefault();
    const row = byId.get(form.closest("[data-item]").dataset.item);
    const button = event.submitter;
    const reason = new FormData(form).get("reason").trim();
    const decision = button.value;
    action(button, "保存中…", async () => {
      if (feedback) {
        await post(`/v1/labels/${row.id}/decision`, {approve:decision === "approve", reason});
      } else {
        await post(`/v1/cases/${row.id}/actions`, {
          action:decision, reason, head_sha:row.head_sha, event_key:eventKey(),
        });
      }
      toast("处理记录已保存");
      if (current()) window.dispatchEvent(new Event("refresh-view"));
    });
  }));
}

const alerts = {
  "unavailable-database":"数据库不可用", "unavailable-queue":"队列不可用",
  "queue-delay":"队列等待超时", "review-failure-rate":"近期失败率偏高",
  "publication-delay":"发布积压", "publication-failure":"发布失败", "publication-uncertain":"有回执需要人工核对",
};

export function windowName(seconds) {
  return seconds % 60 ? `近 ${seconds} 秒` : `近 ${seconds / 60} 分钟`;
}

export async function loadOperations(data, current) {
  const root = $("#operations");
  const ops = data.operations;
  const usage = ops.usage;
  const messages = ops.active_alerts.map(key => esc(alerts[key] || key)).join(" · ");
  root.innerHTML = `<div class="panel-head"><h2>${windowName(ops.window_seconds)}的运行情况</h2>
    ${badge(messages ? "需要处理" : "无活跃告警", messages ? "alert" : "ok")}</div>
    ${messages ? `<div class="error">${messages}</div>` : ""}
    <div class="two-up">
      <article class="panel"><h3>投递与执行</h3>${facts([
        ["队列等待", ops.queued],["最长等待", Math.round(ops.oldest_queue_seconds)+" 秒"],
        ["执行中",ops.running],["待发布审查",ops.pending_publications],["待发检查或回复",ops.pending_github_updates],
        ["待核对回执",ops.awaiting_receipts],["最长发布等待",Math.round(ops.oldest_publication_seconds)+" 秒"],
        ["已发布",ops.published_window],["发布失败",ops.failed_publications_window],["结果不确定",ops.uncertain_window],
        ["已结束", ops.tasks_total],["执行失败",ops.tasks_failed],["部分覆盖或排除",usage.degraded],
      ])}</article>
      <article class="panel"><h3>模型与费用</h3>${facts([
        ["请求次数", usage.calls],["请求失败",usage.failed],["重试次数",usage.retries],
        ["累计调用耗时",usage.duration_ms == null ? "—" : usage.duration_ms+" ms"],["已知 Token 数",usage.known_tokens],
        ["用量未知",usage.unknown],["已有估算合计",usage.calls ? money(usage.estimated_usd) : "无调用"],["未估价请求",usage.unestimated],
        ["已报告费用合计",usage.calls ? money(usage.reported_usd) : "无调用"],["未返回费用的请求",usage.unbilled],
      ])}</article>
    </div>
    <article class="panel">
      <div class="panel-head"><h3>投递失败记录</h3><a href="#tasks">查看任务 →</a></div>
      <div id="dead-letters">正在读取队列…</div>
    </article>
    <article class="panel">
      <div class="panel-head"><h3>数据留存</h3><button class="secondary" id="retention-preview">预览到期数据</button></div>
      <p id="retention-status">预览只统计符合清理条件的任务，保留所有数据。</p>
    </article>`;
  $("#retention-preview").onclick = event => action(event.currentTarget, "核对中…", async () => {
    const result = await post("/v1/retention");
    if (current()) $("#retention-status").textContent =
      `本批有 ${result.eligible} 条符合条件，每批上限 ${result.limit} 条。尚未清理。`;
  });
  const {messages: jobs} = await api("/api/queue/dead-letters");
  if (!current()) return;
  const list = $("#dead-letters");
  list.innerHTML = jobs.length ? jobs.map((job,index) => `<div class="dispatch-item">
    <div><a href="#tasks/${esc(job.payload.task_id)}"><code>${short(job.payload.task_id)}</code></a>
      · 第 ${esc(job.attempt)} 次 · ${formatTime(job.failed_at)}<p>${esc(job.error)}</p></div>
    <button data-index="${index}" class="secondary">重新投递</button></div>`).join("")
    : empty("暂无投递失败记录");
  $$("button",list).forEach(button => button.onclick = () => action(button, "正在投递…", async () => {
    await post("/v1/queue/dead-letters/replay", {message_id:jobs[button.dataset.index].message_id});
    toast("任务已重新投递");
    if (current()) window.dispatchEvent(new Event("refresh-view"));
  }));
}
