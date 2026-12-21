// 审批框（approval-box）展示回归测试：showApprovalIn / resolveApprovalIn 的挂载、
// 去重、resolve 查找范围。抽取 app.js 真实函数体，用轻量 DOM shim 驱动。
//   node scripts/test_ui_approval.js
const fs = require("fs");
const src = fs.readFileSync("D:/project/dsone/static/app.js", "utf8");

class El {
  constructor(tag, cls) {
    this.tag = tag; this.cls = cls || ""; this.children = []; this.parent = null;
    this.dataset = {}; this.attrs = {}; this._text = ""; this.listeners = {};
    const self = this;
    this.classList = {
      contains(name) { return self.cls.split(" ").includes(name); },
      add(name) { if (!self.cls.split(" ").includes(name)) self.cls = (self.cls + " " + name).trim(); },
      remove(name) { self.cls = self.cls.split(" ").filter(x => x && x !== name).join(" "); },
      toggle(name, force) {
        const has = self.classList.contains(name);
        const want = force === undefined ? !has : !!force;
        if (want && !has) self.classList.add(name);
        else if (!want && has) self.classList.remove(name);
      },
    };
  }
  get parentElement() { return this.parent; }
  appendChild(c) { c.parent = this; this.children.push(c); return c; }
  insertBefore(c, ref) {
    if (c.parent) c.remove();
    c.parent = this; this.children.splice(this.children.indexOf(ref), 0, c); return c;
  }
  remove() {
    if (this.parent) { const i = this.parent.children.indexOf(this); if (i >= 0) this.parent.children.splice(i, 1); }
    // resolve 用 setTimeout 延迟 remove，测试里同步检查，这里不真正调度
  }
  addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); }
  querySelectorAll(sel) {
    if (sel.startsWith(":scope > ")) {
      const inner = sel.slice(":scope > ".length);
      return this.children.filter(c => match(c, inner));
    }
    const out = [];
    const walk = (n) => { for (const c of n.children) { if (match(c, sel)) out.push(c); walk(c); } };
    walk(this); return out;
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  closest(sel) {
    let n = this;
    while (n) { if (match(n, sel)) return n; n = n.parent; }
    return null;
  }
  setAttribute(k, v) { this.attrs[k] = v; }
  get textContent() { return this._text; }
  set textContent(v) { this._text = v; }
  set innerHTML(v) { if (v === "") { for (const c of this.children) c.parent = null; this.children = []; } this._text = v; }
  get innerHTML() { return this._text; }
}
function match(n, sel) {
  const s = sel.replace(":scope > ", "");
  if (s.startsWith(".")) {
    const m = s.match(/^\.([a-zA-Z-]+)\[data-([a-zA-Z]+)=(?:"|')?([^"'\]]+)(?:"|')?\]$/);
    if (m) return n.cls.split(" ").includes(m[1]) && n.dataset && String(n.dataset[m[2]]) === m[3];
    const m2 = s.match(/^\.([a-zA-Z-]+)\[data-([a-zA-Z]+)\]$/);
    if (m2) return n.cls.split(" ").includes(m2[1]) && n.dataset && n.dataset[m2[2]] != null;
    return n.cls.split(" ").includes(s.slice(1));
  }
  const m = s.match(/^([a-zA-Z]+)\[data-([a-zA-Z]+)\]$/);
  if (m) return n.tag === m[1] && n.dataset && n.dataset[m[2]] != null;
  return n.tag === s;
}

const el = (tag, cls) => new El(tag, cls);
const noop = () => {};
const scrollToBottom = noop, revealApproval = noop, toast = noop;
const APPROVAL_REASONS = {
  outside: { title: "需要授权：写目标超出工作空间", label: "越界路径", always: "永久允许该目录" },
  opaque: { title: "需要授权：含不透明命令", label: "涉及命令", always: "永久允许该命令" },
  network: { title: "需要授权：访问内网 / 本机地址", label: "目标主机", always: "永久允许该主机" },
  read_outside: { title: "需要授权：只读目标超出可读范围", label: "只读路径", always: "永久允许读取该目录" },
  rule_ask: { title: "需要授权：命中 ask 规则", label: "相关路径", always: "" },
  manual: { title: "需要授权：写操作需确认", label: "写入路径", always: "" },
};
function approvalDetail(obj, kind) {
  const vs = obj.violations || [];
  if (kind === "outside") return vs.filter(v => v.kind === "outside").map(v => v.path).filter(Boolean);
  if (kind === "opaque") return obj.opaque_hits || [];
  if (kind === "network") return (obj.network_hosts || []).length ? obj.network_hosts
    : vs.filter(v => v.kind === "network").map(v => v.path).filter(Boolean);
  if (kind === "read_outside") return obj.out_of_scope_reads || [];
  return (obj.write_targets || vs.map(v => v.path) || []).filter(Boolean);
}

function extract(name) {
  const i = src.indexOf("function " + name + "(");
  let depth = 0, j = i;
  while (j < src.length) { if (src[j] === "{") depth++; else if (src[j] === "}") { depth--; if (depth === 0) return src.slice(i, j + 1); } j++; }
  throw new Error("unbalanced " + name);
}
const code = ["showApprovalIn", "resolveApprovalIn"].map(extract).join("\n");
const fn = new Function("el", "scrollToBottom", "revealApproval", "toast", "APPROVAL_REASONS", "approvalDetail", "fetch",
  code + "; return { showApprovalIn, resolveApprovalIn };");
const api = fn(el, scrollToBottom, revealApproval, toast, APPROVAL_REASONS, approvalDetail, noop);

const assert = (cond, msg) => { if (!cond) { console.error("FAIL: " + msg); process.exit(1); } };
const countBoxes = (root, token) => root.querySelectorAll(".approval-box").filter(b => b.dataset.token === token).length;

const payload = {
  token: "T1", call_id: "C1", timeout_seconds: 60,
  ask_reasons: ["outside"], reason: "越界写入",
  violations: [{ path: "D:\\tmp\\out.txt", kind: "outside" }],
  write_targets: ["D:\\tmp\\out.txt"], mode: "acceptEdits",
};

// 场景1：有 tool-card → 框挂到 .msg 行；resolve 从 .col 传 root 也能移除（本次修复）
{
  const row = el("div", "msg assistant");
  const col = el("div", "col"); row.appendChild(col);
  const card = el("div", "tool-card"); card.dataset.call = "C1";
  const st = el("div", "tool-state"); st.classList.add("waiting"); card.appendChild(st);
  col.appendChild(card);
  api.showApprovalIn(col, payload);
  const box = row.querySelector(".approval-box");
  assert(box && box.parentElement === row, "case1 框应挂到 .msg 行");
  assert(countBoxes(row, "T1") === 1, "case1 框数量=1");
  // 关键：root 传 .col（与 handleChunk 一致），必须能找到父级 .msg 上的框
  api.resolveApprovalIn(col, { token: "T1", call_id: "C1", action: "allow_once", remembered: "" });
  assert(countBoxes(row, "T1") === 0, "case1 resolve 从 .col 应移除 .msg 行上的框");
  assert(st.textContent === "执行中…", "case1 工具卡状态应更新为执行中");
  console.log("case1 挂载 .msg + 从 .col resolve 移除 OK");
}

// 场景2：无 tool-card → 框挂到 root(.col)；resolve 正常移除（回归旧路径）
{
  const col = el("div", "col");
  api.showApprovalIn(col, Object.assign({}, payload, { token: "T2", call_id: "C2" }));
  assert(countBoxes(col, "T2") === 1, "case2 框应挂到 .col");
  api.resolveApprovalIn(col, { token: "T2", call_id: "C2", action: "deny", remembered: "" });
  assert(countBoxes(col, "T2") === 0, "case2 resolve 应移除 .col 上的框");
  console.log("case2 挂载 .col + resolve 移除 OK");
}

// 场景3：同一 token 从不同 root 补画 → 不重复（本次修复）
{
  const row = el("div", "msg assistant");
  const col = el("div", "col"); row.appendChild(col);
  const p = Object.assign({}, payload, { token: "T3", call_id: "C3" });
  api.showApprovalIn(col, p);   // 挂 .col
  api.showApprovalIn(row, p);   // 从 .msg 行补画
  assert(countBoxes(row, "T3") === 1, "case3 跨 root 补画不重复，实际=" + countBoxes(row, "T3"));
  console.log("case3 同一 token 跨 root 补画去重 OK");
}

// 场景4：remembered → 保留框并标记（延迟 remove 在 shim 里不调度，检查标记）
{
  const row = el("div", "msg assistant");
  api.showApprovalIn(row, Object.assign({}, payload, { token: "T4", call_id: "C4" }));
  api.resolveApprovalIn(row, { token: "T4", call_id: "C4", action: "allow_always", remembered: "已记住 D:\\tmp" });
  const box = row.querySelector(".approval-box");
  assert(box && box.classList.contains("approval-remembered"), "case4 remembered 应标记 approval-remembered");
  console.log("case4 remembered 回显标记 OK");
}

console.log("ALL CASES PASS");
