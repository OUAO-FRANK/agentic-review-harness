// Exercise the shipped report module with a fake clock and no server or browser.
import assert from "node:assert/strict";

const nodes = new Map();
globalThis.document = {
  querySelector(selector) {
    if (!nodes.has(selector)) nodes.set(selector, {
      addEventListener() {}, reset() {}, replaceChildren() { this.innerHTML = ""; },
    });
    return nodes.get(selector);
  },
};
Object.defineProperty(globalThis, "localStorage", {value: {getItem: () => null}});
let poll;
globalThis.setTimeout = callback => (poll = callback);
globalThis.clearTimeout = () => { poll = undefined; };
let task;
globalThis.fetch = async url => {
  assert.equal(url, "/v1/tasks/abc");
  return {ok: true, status: 200, headers: {get: () => "application/json"}, json: async () => task};
};

const {openReport, leaveReport} = await import("../web/reports.js");
const html = () => document.querySelector("#report-view").innerHTML;
const next = async state => {
  assert.ok(poll, "running tasks should schedule the next refresh");
  const callback = poll;
  poll = undefined;
  task = {...task, state};
  await callback();
};

let refreshes = 0;
task = {id:"abc", repository:"team/app", input:{}, actions:{cancel:false}, state:"PENDING"};
await openReport(task.id, () => refreshes++);
assert.match(html(), /页面会自动刷新/);
assert.doesNotMatch(html(), /取消任务|没有生成审查报告/);
for (const state of ["PLANNING", "EXECUTING", "REVIEWING"]) await next(state);
task = {...task, report:{execution:{}}, check_preview:{output:{summary:"done"}},
  publication:{status:"UNCERTAIN"}};
await next("SUCCESS");
assert.equal(refreshes, 4);
assert.equal(poll, undefined);
assert.match(html(), /已完成/);
assert.match(html(), /请先检查 PR 上的回执/);
assert.doesNotMatch(html(), /uncertain/i);
task = {...task, publication:null, updates:[{kind:"check", status:"uncertain"}]};
await openReport(task.id);
assert.match(html(), /请先检查 PR 上的回执/);
assert.doesNotMatch(html(), /uncertain/i);
assert.equal(poll, undefined);

for (const state of ["FAILED", "CANCELLED"]) {
  task = {id:"abc", repository:"team/app", input:{}, actions:{cancel:false}, state};
  await openReport(task.id);
  assert.match(html(), /没有生成审查报告/);
  assert.equal(poll, undefined);
}
task = {...task, state:"PENDING", actions:{cancel:true}};
await openReport(task.id);
assert.match(html(), /取消任务/);
assert.ok(poll);
leaveReport();
assert.equal(poll, undefined);
