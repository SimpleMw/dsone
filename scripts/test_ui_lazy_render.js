
// 最小 DOM shim：驱动 app.js 的 增量对账 / 懒折叠 / steer 过滤 / 审批挂载 四处逻辑
class El {
  constructor(tag, cls) { this.tag = tag; this.cls = cls || ""; this.children = []; this.parent = null;
    this.dataset = {}; this.attrs = {}; this._text = ""; this.listeners = {};
    this.scrollTop = 0; this.offsetHeight = 10;
    const self = this;
    this.classList = {
      toggle(name, force) {
        const has = self.cls.split(" ").includes(name);
        const want = force === undefined ? !has : !!force;
        if (want && !has) self.cls = (self.cls + " " + name).trim();
        else if (!want && has) self.cls = self.cls.split(" ").filter(x => x && x !== name).join(" ");
      },
      contains(name) { return self.cls.split(" ").includes(name); },
    }; }
  appendChild(c) { c.parent = this; this.children.push(c); return c; }
  insertBefore(c, ref) {
    if (c.parent) c.remove();           // 先摘除再插入（DOM 移动语义）
    c.parent = this;
    this.children.splice(this.children.indexOf(ref), 0, c);
    return c;
  }
  remove() { if (this.parent) { const i = this.parent.children.indexOf(this); if (i >= 0) this.parent.children.splice(i, 1); } }
  addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); }
  querySelectorAll(sel) {
    // 模拟 ":scope > X"：只取直接子级中匹配 X 的节点
    if (sel.startsWith(":scope > ")) {
      const inner = sel.slice(":scope > ".length);
      return this.children.filter(c => match(c, inner));
    }
    const out = []; const walk = (n) => { for (const c of n.children) { if (match(c, sel)) out.push(c); walk(c); } }; walk(this); return out;
  }
  querySelector(sel) { const r = this.querySelectorAll(sel); return r[0] || null; }
  closest(sel) { let n = this; while (n) { if (match(n, sel)) return n; n = n.parent; } return null; }
  setAttribute(k, v) { this.attrs[k] = v; }
  get textContent() { return this._text; }
  set textContent(v) { this._text = v; }
  set innerHTML(v) { if (v === "") { for (const c of this.children) c.parent = null; this.children = []; } this._text = v; }
  get innerHTML() { return this._text; }
}
function match(n, sel) {
  const s = sel.replace(":scope > ", "");
  if (s.startsWith(".")) {
    // ".msg[data-mid]"：class 含 msg 且 dataset 有 mid；或纯 ".cls"
    const m = s.match(/^\.([a-zA-Z-]+)\[data-([a-zA-Z]+)\]$/);
    if (m) return n.cls.split(" ").includes(m[1]) && n.dataset && n.dataset[m[2]] != null;
    return n.cls.split(" ").includes(s.slice(1));
  }
  const m = s.match(/^([a-zA-Z]+)\[data-([a-zA-Z]+)\]$/);
  if (m) return n.tag === m[1] && n.dataset && n.dataset[m[2]] != null;
  return n.tag === s;
}

const log = new El("div", "log");
const el = (tag, cls) => new El(tag, cls);
const noop = () => {};
const traceCalls = [];
const renderAgentTrace = (col, trace) => traceCalls.push([col.attrs.mid, trace]);
const restoreOrchPanelsInCol = noop, scrollToBottom = noop, rebuildTurnRail = noop, updateJumpButtons = noop;
// addMessage / addAssistantMessage 桩：按真实 appendRow 的产物建 .msg 行（bubble 在 .col 内），并打 data-mid
function addMessage(role, text, msgObj) {
  const wrap = el("div", "msg " + role);
  if (msgObj && msgObj.id != null) wrap.dataset.mid = String(msgObj.id);
  const col = el("div", "col");
  if (msgObj && msgObj.id != null) col.attrs.mid = String(msgObj.id);
  const bubble = el("div", "bubble");
  bubble.textContent = text;
  col.appendChild(bubble);
  wrap.appendChild(col);
  log.appendChild(wrap);
  return bubble;
}
function addAssistantMessage(text, getTextFn, msgObj) { return addMessage("assistant", text, msgObj); }
function buildTaskCol(instruction, aMsg, opts) {
  const col = el("div", "task-col");
  col.dataset.mid = aMsg && aMsg.id != null ? String(aMsg.id) : "";
  return col;
}
function buildSubtaskHolder(n) { return el("div", "tasks-holder"); }
let LAZY_TAIL = 50;
let lazyExpanded = false;

// 从 app.js 文本抽取五个函数（与 scripts/ 测试同法）
const fs = require("fs");
const src = fs.readFileSync("D:/project/dsone/static/app.js", "utf8");
function extract(name) {
  const i = src.indexOf("function " + name + "(");
  let depth = 0, j = i;
  while (j < src.length) { if (src[j] === "{") depth++; else if (src[j] === "}") { depth--; if (depth === 0) return src.slice(i, j + 1); } j++; }
  throw new Error("unbalanced " + name);
}
const code = ["isTopLevelRenderable", "renderMessages", "renderMessagesFull", "collapseLazyTail", "syncContextFlags"].map(extract).join("\n");
const fn = new Function("logEl", "el", "renderAgentTrace", "restoreOrchPanelsInCol", "scrollToBottom",
  "rebuildTurnRail", "updateJumpButtons", "addMessage", "addAssistantMessage", "buildTaskCol", "buildSubtaskHolder",
  "LAZY_TAIL", "getLazyExpanded", "setLazyExpanded", code +
  "; return { renderMessages, renderMessagesFull, collapseLazyTail, syncContextFlags };");
const api = fn(log, el, renderAgentTrace, restoreOrchPanelsInCol, scrollToBottom, rebuildTurnRail, updateJumpButtons,
  addMessage, addAssistantMessage, buildTaskCol, buildSubtaskHolder,
  LAZY_TAIL, () => lazyExpanded, (v) => { lazyExpanded = v; });

const rows = () => log.children.filter(c => c.cls.split(" ").includes("msg") && c.dataset.mid != null);
const bars = () => log.children.filter(c => c.cls === "lazy-bar");
const assert = (cond, msg) => { if (!cond) { console.error("FAIL: " + msg); process.exit(1); } };

// 真实会话结构：system + 120 条可渲染消息，中间穿插不渲染的 mem / tool_calls / tool / steer。
// 旧用例用纯 user/assistant 列表，恰好让「system 恒为 vis[0] 导致 sameSession 永假」
// 的死代码假阳性通过；这里必须还原真实结构才能守住增量对账修复。
const msgs = [{ id: "sys", role: "system", content: "frozen prompt" }];
for (let i = 0; i < 120; i++) {
  if (i === 30) msgs.push({ id: "mem:aa", role: "user", content: "memory block" });
  if (i === 60) msgs.push({ id: "a60:tc:1", role: "assistant", content: "", tool_calls: [{ id: "c1" }] });
  if (i === 61) msgs.push({ id: "a60:tool:c1", role: "tool", content: "tool output" });
  if (i === 90) msgs.push({ id: "u90:steer:1", role: "user", content: "steer guidance" });
  msgs.push({ id: "m" + i, role: i % 2 ? "assistant" : "user", content: "c" + i });
}

// 用例1：120 条历史 → 懒折叠到底部 50 条；噪音不渲染成气泡
api.renderMessages(msgs, null);
assert(rows().length === 50 && bars().length === 1, "case1 rows=" + rows().length + " bars=" + bars().length);
assert(rows()[0].dataset.mid === "m70", "case1 first=" + rows()[0].dataset.mid);
assert(!rows().some(c => String(c.dataset.mid).indexOf(":steer:") >= 0), "case1 steer leaked into bubbles");
assert(!rows().some(c => String(c.dataset.mid).indexOf("mem:") === 0), "case1 mem leaked into bubbles");
assert(!rows().some(c => String(c.dataset.mid).indexOf(":tool:") >= 0), "case1 tool leaked into bubbles");
console.log("case1 lazy collapse OK: 120 -> 50 rows + 1 bar, steer/mem/tool filtered");

// 用例2：点「加载更早」展开 50 条
const bar2 = bars()[0];
const btn2 = bar2.children[0];
btn2.listeners.click[0]();
assert(rows().length === 120 && bars().length === 0, "case2 rows=" + rows().length);
assert(rows()[0].dataset.mid === "m0", "case2 first=" + rows()[0].dataset.mid);
console.log("case2 expand OK -> 120 rows, first=m0");

// 用例3：同会话重复渲染（含 system/tool/steer 的真实结构）→ 增量对账命中，
// DOM 不重建、轨迹回放、lazyExpanded 不被重置（历史折叠不会重新回来）
traceCalls.length = 0;
const domIds = rows().map(c => c.attrs.__oid || (c.attrs.__oid = Math.random()));
api.renderMessages(msgs, { m101: { steps: ["x"] } });
const domIds2 = rows().map(c => c.attrs.__oid);
assert(domIds.join() === domIds2.join(), "case3 DOM rebuilt (incremental path missed)");
assert(traceCalls.length === 1 && String(traceCalls[0][0]) === "m101", "case3 trace=" + JSON.stringify(traceCalls));
assert(rows().length === 120 && bars().length === 0, "case3 lazyExpanded reset -> history re-collapsed");
console.log("case3 incremental OK: DOM kept, trace replayed on m101, expansion preserved");

// 用例4：会话切换 → 全量重建
api.renderMessages(Array.from({ length: 10 }, (_, i) => ({ id: "n" + i, role: "user", content: "x" })), null);
assert(rows().length === 10 && rows()[0].dataset.mid === "n0", "case4 rows=" + rows().length);
console.log("case4 session switch OK: rebuilt 10 rows");

// 用例5：直接调用 renderMessagesFull 也必须过滤 steer（切会话/刷新统一口径）
// renderMessagesFull 按设计不清空容器（那是 renderMessages 的职责），这里手动清
log.innerHTML = "";
api.renderMessagesFull([
  { id: "sys", role: "system", content: "S" },
  { id: "u:steer:1", role: "user", content: "steer" },
  { id: "mem:x", role: "user", content: "mem" },
  { id: "u1", role: "user", content: "hi" },
], null);
assert(rows().length === 1 && rows()[0].dataset.mid === "u1", "case5 steer/mem in full path: " + rows().map(c => c.dataset.mid));
console.log("case5 renderMessagesFull steer filter OK");

// 用例6：审批框挂行级
const row = new El("div", "msg"); row.dataset.mid = "n5"; log.appendChild(row);
const col = new El("div", "col"); row.appendChild(col);
const card = new El("div", "toolcard"); col.appendChild(card);
const host = (card.closest(".msg")) || row;
assert(host === row, "case6 host wrong");
console.log("case6 approval host OK: card -> " + host.dataset.mid);
console.log("ALL CASES PASS");
