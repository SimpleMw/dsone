// 纯 Node 单元自测：diff 卡片的词级高亮 / 语法着色 / 展开完整改动。
// 不需要浏览器、不启服务、不连模型；直接从 static/app.js 抽出渲染纯函数跑。
//
//   node scripts/test_ui_diff_render.js
//
// 覆盖：语言识别、token LCS 分段、成对 +/- 行配对、渲染管线（mark 在外、
// 着色 span 在内）、XSS 用 textContent、长行退回、展开接口的成功 / 过期 / 失败。
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const APP_JS = path.join(__dirname, "..", "static", "app.js");
const src = fs.readFileSync(APP_JS, "utf8");
const start = src.indexOf("// ---------- 轻量语法着色");
const end = src.indexOf("function buildDiffCard(ch, round) {");
if (start < 0 || end < 0 || end <= start) {
  console.error("FAIL  未能从 app.js 抽出 diff 渲染函数块（起止锚点变了？）");
  process.exit(1);
}
const block = src.slice(start, end);

let fail = 0;
const check = (name, got, want) => {
  const pass = got === want;
  if (!pass) fail++;
  console.log((pass ? "PASS  " : "FAIL  ") + name + " = " + got +
    (pass ? "" : "（期望 " + want + "）"));
};
const ok = (name, cond) => check(name, !!cond, true);

// ---- 极简 DOM stub：只实现渲染管线真正用到的 API ----
class N {
  constructor(tag, cls, text) {
    this.tag = tag;
    this.className = cls || "";
    this.children = [];
    this._text = text == null ? "" : String(text);
    this.disabled = false;
    this.removed = false;
    this.listeners = {};
  }
  appendChild(c) { this.children.push(c); return c; }
  addEventListener(t, fn) { this.listeners[t] = fn; }
  remove() { this.removed = true; }
  set textContent(v) {
    this._text = String(v);
    if (v === "") this.children = [];   // renderDiffLines 用它清空旧正文
  }
  get textContent() {
    return this._text + this.children.map(c => c.textContent).join("");
  }
  find(pred, out = []) {
    if (pred(this)) out.push(this);
    for (const c of this.children) c.find(pred, out);
    return out;
  }
}
const el = (tag, cls, text) => new N(tag, cls, text);
const document = { createTextNode: t => new N("#text", "", t) };

let fetchImpl = async () => ({ json: async () => ({ ok: false, error: "expired" }) });
const ctx = {
  el, document, console,
  fetch: (...args) => fetchImpl(...args),
};
const expose = "\n;globalThis.__api = { diffLang, diffTokenRegex, diffInlineSegments," +
  " diffPairMap, renderDiffLines, loadFullDiff };";
vm.runInNewContext(block + expose, ctx);
const api = ctx.__api;
const segText = s => s.tokens.map(t => t.text).join("");

// ---------------------------------------------------------------- 语言识别
check("diffLang .py", api.diffLang("app/foo.py"), "py");
check("diffLang .tsx", api.diffLang("ui/Comp.tsx"), "js");
check("diffLang .json", api.diffLang("cfg.json"), "json");
check("diffLang 未知后缀不着色", api.diffLang("notes.txt"), "plain");

// ---------------------------------------------------------------- 词级分段
const seg = api.diffInlineSegments("value_1 = 1", "value_1 = 2", "plain");
ok("词级分段：只标变化的数字", seg &&
  seg.oldSegs.some(s => s.changed && segText(s) === "1") &&
  seg.newSegs.some(s => s.changed && segText(s) === "2") &&
  !seg.oldSegs.some(s => s.changed && segText(s).includes("value_1")));
const cn = api.diffInlineSegments("结果 = 通过", "结果 = 不通过", "plain");
ok("中文按字切分也能标出变化", cn &&
  cn.newSegs.some(s => s.changed && segText(s).includes("不")));
check("超长行退回整行（不算 LCS）",
  api.diffInlineSegments("x".repeat(500), "y".repeat(500), "plain"), null);

// ---------------------------------------------------------------- 行配对
const rows = [
  { t: "hunk", s: "@@ -1,2 +1,2 @@" },
  { t: "ctx", s: "import os" },
  { t: "del", s: "OLD = 1" },
  { t: "add", s: "NEW = 2" },
  { t: "add", s: "extra = 3" },
];
const pairs = api.diffPairMap(rows);
check("del 配到紧随的 add", pairs.get(2), "NEW = 2");
check("add 配回 del", pairs.get(3), "OLD = 1");
check("多出来的 add 不硬凑配对", pairs.has(4), false);

// ---------------------------------------------------------------- 渲染管线
const body = el("div", "diff-body");
api.renderDiffLines(body, [
  { t: "del", o: 2, n: null, s: "return 1  # old" },
  { t: "add", o: null, n: 2, s: "return 2  # new" },
], "demo.py");
const marks = body.find(n => n.tag === "mark" && n.className === "diff-add-mark");
const toks = body.find(n => n.tag === "span" && n.className === "tok-kw");
ok("add 行有词级 <mark>", marks.length > 0);
ok("着色 span 存在（关键字）", toks.some(n => n._text === "return"));
ok("mark 在外、着色 span 在内",
  marks.some(m => m.find(n => n.tag === "span" &&
    n.className === "tok-num" && n._text === "2").length > 0));
ok("注释也被着色",
  body.find(n => n.tag === "span" && n.className === "tok-com").length > 0);
ok("关键字没被误标成改动", marks.every(m => !m.find(n =>
  n.tag === "span" && n.className === "tok-kw").length));

const xss = "<img src=x onerror=alert(1)>";
const body2 = el("div", "diff-body");
api.renderDiffLines(body2, [{ t: "add", n: 1, s: xss }], "payload.txt");
ok("原文按 textContent 落地", body2.textContent.includes(xss));
check("未创建任何 img 节点", body2.find(n => n.tag === "img").length, 0);

// ---------------------------------------------------------------- 展开完整改动
async function testExpand() {
  const long = [];
  for (let i = 0; i < 5; i++) long.push({ t: "add", n: i + 1, s: "full line " + i });
  const stub = { full_key: "fd_" + "a".repeat(24), path: "demo.py", lines: [] };
  const bd = el("div", "diff-body");
  const btn = el("button", "diff-more", "展开完整改动");

  fetchImpl = async () => ({ json: async () => ({ ok: false, error: "expired" }) });
  await api.loadFullDiff(stub, bd, btn);
  ok("过期时明确提示", btn.textContent.includes("已过期"));

  fetchImpl = async () => ({ json: async () => ({ ok: true, lines: long, truncated: false }) });
  const bd2 = el("div", "diff-body");
  const btn2 = el("button", "diff-more", "展开完整改动");
  await api.loadFullDiff(stub, bd2, btn2);
  ok("成功后按钮移除", btn2.removed);
  ok("成功后正文换成完整行", bd2.textContent.includes("full line 4"));
  ok("带上「已展开」提示", bd2.textContent.includes("已展开完整改动"));

  fetchImpl = async () => { throw new Error("network down"); };
  const bd3 = el("div", "diff-body");
  const btn3 = el("button", "diff-more", "展开完整改动");
  await api.loadFullDiff(stub, bd3, btn3);
  ok("网络失败可重试", btn3.disabled === false && btn3.textContent.includes("重试"));

  console.log(fail ? "\nFAILED: " + fail : "\nALL PASS");
  process.exit(fail ? 1 : 0);
}
testExpand();
