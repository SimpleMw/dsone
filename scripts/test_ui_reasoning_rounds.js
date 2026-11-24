/* 按轮分组 DOM 回归（纯 Node，无浏览器 / CDP 依赖）。
 * 从 app.js 抠出「按轮分组 + 思考块」函数区，配一套最小 DOM stub 真实执行，
 * 验证每轮一个容器、思考与工具卡片同组、跨轮不串台、老路径不重复建组。
 *
 * 跑法：node scripts/test_ui_reasoning_rounds.js
 */
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const root = path.resolve(__dirname, "..");
const src = fs.readFileSync(path.join(root, "static/app.js"), "utf8");
const a = src.indexOf("function normalizeRound(");
const b = src.indexOf("// 回放：把 agent-history.json", a);
const c = src.indexOf("function renderAgentTrace(col, trace) {", b);
const d = src.indexOf("// 根据后端 context 事件更新顶栏", c);
if (a < 0 || b < 0 || c < 0 || d < 0) throw new Error("未找到按轮分组 / 回放函数区");

function Node(tag) {
  this.tag = tag; this.children = []; this.dataset = {};
  this._cls = ""; this.textContent = ""; this.open = false;
  const self = this;
  this.classList = { contains: c => (self._cls || "").split(/\s+/).includes(c) };
}
function attach(parent, child) {
  Object.defineProperty(child, "_parent", {
    value: parent, enumerable: false, writable: true, configurable: true,
  });
}
Node.prototype.appendChild = function (c) {
  this.children.push(c); attach(this, c); return c;
};
Node.prototype.insertBefore = function (c, ref) {
  const i = ref ? this.children.indexOf(ref) : -1;
  if (i >= 0) this.children.splice(i, 0, c); else this.children.push(c);
  attach(this, c); return c;
};
Object.defineProperty(Node.prototype, "nextSibling", {
  get() {
    const p = this._parent;
    if (!p) return null;
    const i = p.children.indexOf(this);
    return i >= 0 && i + 1 < p.children.length ? p.children[i + 1] : null;
  },
});
Node.prototype.querySelector = function (sel) {
  const cls = sel.startsWith(".") ? sel.slice(1) : null;
  const tag = cls ? null : sel;
  const walk = n => {
    for (const c of n.children || []) {
      if ((cls && c.classList.contains(cls)) || (tag && c.tag === tag)) return c;
      const hit = walk(c);
      if (hit) return hit;
    }
    return null;
  };
  return walk(this);
};
function el(tag, cls, text) {
  const n = new Node(tag);
  n._cls = cls || "";
  if (text !== undefined && text !== null) n.textContent = String(text);
  return n;
}
function directChild(r, cls) {
  if (!r) return null;
  return (r.children || []).find(c => c.classList && c.classList.contains(cls)) || null;
}
const ctx = {
  el, directChild, scrollToBottom() {}, console,
  // renderAgentTrace 卡片构造需要的轻量替身（与本次分组逻辑无关）
  buildKindBadge: () => null,
  execToolTitle: n => n,
  isExecTool: n => n === "run_bash" || n === "run_code",
  addDiffCardIn: () => {},
};
vm.createContext(ctx);
vm.runInContext(src.slice(a, b) + "\n" + src.slice(c, d), ctx);

let pass = 0, fail = 0;
function eq(name, got, want) {
  if (JSON.stringify(got) === JSON.stringify(want)) pass++;
  else { fail++; console.log("FAIL: " + name + " | got " + JSON.stringify(got) + " want " + JSON.stringify(want)); }
}
function ok(name, cond) { eq(name, !!cond, true); }
const rounds = c => (c.children || []).filter(x => x.classList.contains("trace-round"));
const clsOf = c => c._cls || c.tag;

eq("normalizeRound(undefined)", ctx.normalizeRound(undefined), 1);
eq("normalizeRound(0)", ctx.normalizeRound(0), 1);
eq("normalizeRound('3')", ctx.normalizeRound("3"), 3);
eq("normalizeRound(2.9)", ctx.normalizeRound(2.9), 2);

const col = el("div", "col");
col.appendChild(el("div", "bubble"));
ctx.updateReasoningBoxIn(col, "想A", 1);
// 实时路径传的是该轮累积全文（handleChunk 的 acc.roundReasoning[r]），不是增量
ctx.updateReasoningBoxIn(col, "想A-续", 1);
const w1 = ctx.ensureRoundTools(col, 1);
w1.appendChild(el("details", "tool-card"));
ctx.updateReasoningBoxIn(col, "想B", 2);
const w2 = ctx.ensureRoundTools(col, 2);
w2.appendChild(el("details", "tool-card"));
w2.appendChild(el("details", "tool-card"));
const w3 = ctx.ensureRoundTools(col, 3);
w3.appendChild(el("details", "tool-card"));

eq("分组数量", rounds(col).length, 3);
eq("DOM 顺序：分组都在答案气泡之前",
   col.children.map(c => c.classList.contains("trace-round") ? "R" + c.dataset.round : clsOf(c)),
   ["R1", "R2", "R3", "bubble"]);
const [r1, r2, r3] = rounds(col);
eq("R1 子元素顺序：标签 → 思考 → 工具", r1.children.map(clsOf),
   ["trace-round-label", "reasoning-box", "tool-calls"]);
eq("R2 子元素顺序", r2.children.map(clsOf),
   ["trace-round-label", "reasoning-box", "tool-calls"]);
eq("R3 只有工具也成组", r3.children.map(clsOf),
   ["trace-round-label", "tool-calls"]);
eq("R1 思考按轮累积", r1.querySelector(".reasoning-body").textContent, "想A-续");
eq("R2 思考不串台", r2.querySelector(".reasoning-body").textContent, "想B");
eq("R1 工具卡片数", directChild(r1, "tool-calls").children.length, 1);
eq("R2 工具卡片数", directChild(r2, "tool-calls").children.length, 2);
eq("R1 摘要带轮号与字数", r1.querySelector("summary").textContent, "💭 第 1 轮思考 · 4 字");
eq("R2 摘要带轮号", r2.querySelector("summary").textContent, "💭 第 2 轮思考 · 2 字");
ok("同轮复用容器不重建", ctx.ensureTraceRound(col, 1) === r1);
ok("同轮复用工具容器", ctx.ensureRoundTools(col, 2) === w2);

// 工具先于思考到达（模型不输出 reasoning 时常见）：思考仍要插到工具之前
const col2 = el("div", "col");
col2.appendChild(el("div", "bubble"));
ctx.ensureRoundTools(col2, 5).appendChild(el("details", "tool-card"));
ctx.updateReasoningBoxIn(col2, "补到的思考", 5);
eq("工具先到时思考仍在工具之前", rounds(col2)[0].children.map(clsOf),
   ["trace-round-label", "reasoning-box", "tool-calls"]);
eq("工具先到时只有一个思考块",
   rounds(col2)[0].children.filter(c => c.classList.contains("reasoning-box")).length, 1);

// 无 round（普通 chat / 老服务端）全部归一到第 1 组
const col3 = el("div", "col");
col3.appendChild(el("div", "bubble"));
ctx.updateReasoningBoxIn(col3, "老格式", undefined);
ctx.ensureRoundTools(col3, undefined).appendChild(el("details", "tool-card"));
eq("无 round 时只有一组", rounds(col3).length, 1);
eq("无 round 归一为第 1 轮", rounds(col3)[0].dataset.round, "1");

// ---- 刷新回放：agent-history.json 的 rounds 结构 ----
const col4 = el("div", "col");
col4.appendChild(el("div", "bubble"));
ctx.renderAgentTrace(col4, {
  rounds: [
    { round: 1, reasoning: "想A",
      tools: [{ name: "run_bash", command: "ls", ok: true, call_id: "c1" }] },
    { round: 2, reasoning: "想B",
      tools: [{ name: "run_bash", command: "pwd", ok: false, call_id: "c2" }] },
  ],
});
eq("回放按轮分组数", rounds(col4).length, 2);
eq("回放轮号顺序", rounds(col4).map(r => r.dataset.round), ["1", "2"]);
eq("回放每组思考 + 工具同组", rounds(col4).map(r => r.children.map(clsOf)),
   [["trace-round-label", "reasoning-box", "tool-calls"],
    ["trace-round-label", "reasoning-box", "tool-calls"]]);
eq("回放思考正文不串台",
   rounds(col4).map(r => r.querySelector(".reasoning-body").textContent),
   ["想A", "想B"]);
eq("回放工具卡片各归各组",
   rounds(col4).map(r => directChild(r, "tool-calls").children.length), [1, 1]);
eq("回放分组都在气泡前",
   col4.children.map(c2 => c2.classList.contains("trace-round") ? "R" + c2.dataset.round : clsOf(c2)),
   ["R1", "R2", "bubble"]);

// ---- 老会话兜底：没有 rounds 时退回单块 + 平铺 ----
const col5 = el("div", "col");
col5.appendChild(el("div", "bubble"));
ctx.renderAgentTrace(col5, {
  reasoning: "老思考", tools: [{ name: "run_bash", command: "ls", ok: true }],
});
eq("老数据不建分组", rounds(col5).length, 0);
ok("老数据有单块思考", !!directChild(col5, "reasoning-box"));
ok("老数据有平铺工具容器", !!directChild(col5, "tool-calls"));
eq("老数据单块思考正文", directChild(col5, "reasoning-box").querySelector(".reasoning-body").textContent,
   "老思考");

console.log("按轮分组 DOM 回归：" + pass + " 通过 / " + fail + " 失败");
process.exit(fail ? 1 : 0);
