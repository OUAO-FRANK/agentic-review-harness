export const $ = (selector, root = document) => root.querySelector(selector);
export const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];

export const escapeHtml = (value) => String(value ?? "").replace(/[&<>"']/g, (char) => ({
  "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
})[char]);

export const formatJson = (value) => JSON.stringify(value, null, 2);
export const labels = {
  local: "本地规则", classic: "多角色", evidence: "证据审查", shadow: "影子任务",
  PENDING: "等待中", PLANNING: "规划中", EXECUTING: "执行中", REVIEWING: "汇总中",
  CANCELLED: "已取消", FAILED: "执行失败", SUCCESS: "已完成",
  complete: "完整覆盖", partial: "部分覆盖", excluded: "策略排除", empty: "无变更", unknown: "覆盖未知",
  expired: "正文已过期", false_positive: "误报", missed_issue: "漏报", bad_fix: "修复有误",
  accepted: "已确认", fixed: "已修复", approved: "已通过", rejected: "已驳回", pending: "待审核",
  open: "待领取", claimed: "处理中", deferred: "已延期", claim: "领取", accept: "确认", reject: "驳回",
  defer: "延期", failed: "失败", queued: "排队中", published: "已发布", PUBLISHED: "已发布",
  SENDING: "发送中", LEASED: "已领取", stale: "版本已更新", blocked: "已阻止", skipped: "已跳过",
  UNCERTAIN: "待核对回执", uncertain: "待核对回执", SKIPPED: "已跳过", leased: "已领取", sending: "发送中",
  neutral: "需查看报告", success: "检查通过", failure: "检查失败", in_progress: "检查中",
  critical: "严重", high: "高", medium: "中", low: "低", behavior: "行为验证", ci: "CI 诊断",
  confirmed: "证据成立", refuted: "已有反证", "needs-review": "待人工确认",
  "source-mismatch":"变更与源码不符", "source-unavailable":"无法读取该版本",
  "deletion-needs-context":"删除内容需要调用方证据", "metadata-only":"只有文件头或元数据",
  "binary-or-generated":"二进制文件或生成文件", "human-review-required":"等待人工确认",
  "new-exception":"相同输入触发了新的异常", "assertion-no-longer-holds":"已有断言不再成立",
  "malformed-diff":"变更格式不完整", "not-reviewed":"尚未审查", "policy":"策略排除",
  "caller_line":"调用方行号", "query-budget":"证据查询已达上限", "worker-failed":"部分分组失败",
};
export const label = (key) => escapeHtml(Object.hasOwn(labels, key) ? labels[key] : key || "未记录");
export const money = (value) => value == null ? "未知" : "$" + Number(value).toFixed(5);
export const short = (sha) => escapeHtml(sha ? sha.slice(0, 10) : "未指定");
export const formatTime = (value) => {
  const date = new Date(typeof value === "number" ? value * 1000 : value);
  return Number.isNaN(date.getTime()) ? "时间未知" : new Intl.DateTimeFormat("zh-CN", {
    month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit",
  }).format(date);
};

export function badge(value, tone = "") {
  return `<span class="status ${tone}">${label(value)}</span>`;
}

export function empty(title, hint = "") {
  return `<div class="empty-state"><b>${escapeHtml(title)}</b>${escapeHtml(hint)}</div>`;
}

export function facts(items) {
  return `<dl class="facts">${items.map(([name, value]) =>
    `<div><dt>${escapeHtml(name)}</dt><dd>${escapeHtml(value ?? "未记录")}</dd></div>`).join("")}</dl>`;
}

let timer;
export function toast(message) {
  const root = $("#toast");
  root.textContent = message;
  root.classList.add("show");
  clearTimeout(timer);
  timer = setTimeout(() => root.classList.remove("show"), 3400);
}

export function setButtonBusy(button, busy, text) {
  if (!button) return;
  if (busy) button.dataset.caption = button.textContent;
  button.disabled = busy;
  button.setAttribute("aria-busy", String(busy));
  button.textContent = busy ? text : button.dataset.caption;
}

export async function action(button, label, run) {
  if (button.disabled) return;
  setButtonBusy(button, true, label);
  try {
    await run();
  } catch (error) {
    toast(error.message);
  } finally {
    setButtonBusy(button, false);
  }
}

let token = localStorage.getItem("evoagent_token") || "";
export const signedIn = () => Boolean(token);
export function setToken(value) {
  token = value;
  if (value) localStorage.setItem("evoagent_token", value);
  else localStorage.removeItem("evoagent_token");
}

export async function api(path, options = {}) {
  const requestedBy = token;
  const headers = { ...options.headers };
  if (token) headers.Authorization = `Bearer ${token}`;
  const response = await fetch(path, { ...options, headers, cache: "no-store" });
  const data = response.headers.get("content-type")?.includes("json")
    ? await response.json() : await response.text();
  if (token !== requestedBy) throw new Error("登录状态已变化，请刷新页面");
  if (response.status === 401 && path !== "/v1/auth/login") {
    setToken("");
    window.dispatchEvent(new Event("login-required"));
  }
  if (response.status === 503 && path.startsWith("/v1/reviews")) {
    throw new Error("审查服务繁忙，请稍后保留原输入重新提交。");
  }
  if (!response.ok) throw new Error(data.error || `请求失败 (${response.status})`);
  return data;
}

export const post = (path, body = {}, headers = {}) => api(path, {
  method: "POST", headers: {"Content-Type": "application/json", ...headers}, body: JSON.stringify(body),
});

export function eventKey() {
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), n => n.toString(16).padStart(2, "0")).join("");
}
