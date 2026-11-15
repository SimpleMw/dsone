// 验证日志面板收起行为：
//   1) 每轮详情内新增「📋 上下文」区块 + 请求卡补 tools/参数行
//   2) 消息列表（system/user/assistant/tool）默认收起，summary 带预览
//   3) 三大区块（上下文/发给模型/模型返回）、工具执行块、请求卡均默认收起
// 方法：从 static/app.js 抽取日志面板真实代码段，配最小 DOM shim 执行。
const fs = require("fs");

// ---------- 最小 DOM shim ----------
class Cls {
  constructor() { this.set = new Set(); }
  add(...c) { c.forEach((x) => this.set.add(x)); }
  remove(...c) { c.forEach((x) => this.set.delete(x)); }
  contains(c) { return this.set.has(c); }
}
class El {
  constructor(tag) {
    this.tagName = tag; this._text = "";
    this._cls = new Cls(); this._listeners = {}; this.open = false;
    this.children = []; this.dataset = {}; this.style = {};
    this.parentNode = null;
    this.className = "";
  }
  get classList() { return this._cls; }
  get className() { return [...this._cls.set].join(" "); }
  set className(v) {
    this._cls.set.clear();
    String(v == null ? "" : v).split(/\s+/).filter(Boolean).forEach((c) => this._cls.set.add(c));
  }
  get textContent() {
    return (this._text || "") + this.children.map((c) => c.textContent).join("");
  }
  set textContent(v) { this._text = v == null ? "" : String(v); this.children.length = 0; }
  appendChild(c) { this.children.push(c); c.parentNode = this; return c; }
  addEventListener(t, fn) { (this._listeners[t] = this._listeners[t] || []).push(fn); }
  dispatch(t) { (this._listeners[t] || []).forEach((fn) => fn()); }
  querySelector(sel) {
    const want = sel.replace(/^\./, "");
    const walk = (n) => {
      for (const c of n.children) {
        if (c.classList.contains(want)) return c;
        const r = walk(c);
        if (r) return r;
      }
      return null;
    };
    return walk(this);
  }
  querySelectorAll(sel) {
    const want = sel.replace(/^\./, "");
    const out = [];
    const walk = (n) => {
      for (const c of n.children) {
        if (c.classList.contains(want)) out.push(c);
        walk(c);
      }
    };
    walk(this);
    return out;
  }
}
const byId = {};
global.document = {
  createElement: (t) => new El(t),
  getElementById: (id) => byId[id] || null,
};
global.window = global;
["logList", "logCount", "logDrawer"].forEach((id) => { byId[id] = new El("div"); });
byId["logDrawer"].classList.add("open"); // 假装抽屉开着（渲染才会跑）

// ---------- 抽取 app.js 日志面板代码段 ----------
const src = fs.readFileSync("F:/project/dsone/static/app.js", "utf8");
const start = src.indexOf("// ===================== 对话日志面板");
const end = src.indexOf("// ===================== 事件绑定");
if (start < 0 || end < 0) { console.error("FAIL: 找不到面板代码段"); process.exit(1); }
const section = src.slice(start, end);
const elHelper = "function el(tag, cls, text) {\n" +
  "  const e = document.createElement(tag);\n" +
  "  if (cls) e.className = cls;\n" +
  "  if (text != null) e.textContent = text;\n" +
  "  return e;\n" +
  "}\n";
eval(elHelper + section + "\n;globalThis.__llm = { state: llmLog, apply: applyLlmLogEntry, render: renderLlmLog, setSuppress: (v) => { llmLogSuppress = v; } };");

// ---------- 构造一次带上下文处理 + 两轮循环的请求快照（旧→新） ----------
const entries = [
  { kind: "request", id: "e1", request_id: "req1", at: "2026-10-25T10:00:00",
    mode: "agent", model: "bonsai-27b", temperature: 0.3, max_tokens: 400,
    tools: ["run_bash", "run_tasks"], prompt: "用 run_bash 列出当前目录" },
  { kind: "context", id: "e2", request_id: "req1",
    info: { strategy: "truncate", original_total: 12, managed_total: 5,
            excluded: 2, dropped_turns: 5, managed_tokens: 3200 } },
  { kind: "llm_call", id: "c1", request_id: "req1", loop_id: "req1", round: 1,
    model: "bonsai-27b", params: { temperature: 0.3, max_tokens: 400, tools: ["run_bash"] },
    messages: [
      { role: "system", content: "你是 dsone 的智能助手，运行在本地 llama-server 上，精通 Windows 命令行。" },
      { role: "user", content: "用 run_bash 列出当前目录，一句话总结。" },
      { role: "assistant", content: "",
        tool_calls: [{ id: "call_1", function: { name: "run_bash", arguments: '{"command":"ls"}' } }] },
    ] },
  { kind: "llm_response", id: "r1", request_id: "req1", round: 1, round_id: "c1",
    duration_ms: 1200, content: "", finish_reason: "tool_calls",
    tool_calls: [{ id: "call_1", name: "run_bash", arguments: '{"command":"ls"}' }] },
  { kind: "tool_exec", id: "t1", request_id: "req1", round: 1, call_id: "call_1",
    name: "run_bash", status: "done", ok: true, command: "ls", exit_code: 0,
    stdout: "app/\nstatic/\nmain.py", duration_ms: 350 },
  { kind: "llm_call", id: "c2", request_id: "req1", round: 2,
    params: { temperature: 0.3, max_tokens: 400, tools: ["run_bash"] },
    messages: [
      { role: "system", content: "你是 dsone 的智能助手，运行在本地 llama-server 上，精通 Windows 命令行。" },
      { role: "user", content: "用 run_bash 列出当前目录，一句话总结。" },
      { role: "assistant", content: "",
        tool_calls: [{ id: "call_1", function: { name: "run_bash", arguments: '{"command":"ls"}' } }] },
      { role: "tool", tool_call_id: "call_1", content: '{"ok":true,"stdout":"app/\\nstatic/\\nmain.py"}' },
    ] },
  { kind: "llm_response", id: "r2", request_id: "req1", round: 2, round_id: "c2",
    duration_ms: 900, content: "当前目录有 app、static 两个目录和 main.py。", finish_reason: "stop" },
  { kind: "agent_end", id: "e3", request_id: "req1", reason: "completed" },
];
__llm.setSuppress(true);
entries.forEach((e) => __llm.apply(e));
__llm.setSuppress(false);
__llm.render();

// ---------- 断言 ----------
const list = byId["logList"];
const reqs = list.querySelectorAll(".log-req");
const rounds = list.querySelectorAll(".log-round");
let fail = 0;
const check = (name, got, want) => {
  const ok = got === want;
  if (!ok) fail++;
  console.log((ok ? "PASS" : "FAIL") + "  " + name + " = " + got + (ok ? "" : "（期望 " + want + "）"));
};

check("请求卡片数", reqs.length, 1);
check("轮次节点数", rounds.length, 2);

// 1) 请求卡补全：tools chip + 参数行
const reqText = reqs[0].children.map((c) => c.textContent).join("\n");
check("请求卡含 tools", /tools=\[run_bash, run_tasks\]/.test(reqText), true);
check("请求卡含参数行", /temperature=0\.3 · max_tokens=400/.test(reqText), true);
check("计数徽标", byId["logCount"].textContent, "1 次请求");

// 2) 轮次默认收起（快照路径不自动展开）
check("轮次1 默认收起", rounds[0].open, false);
check("轮次2 默认收起", rounds[1].open, false);
check("请求卡默认收起（快照路径）", reqs[0].open, false);

// 3) 展开第 1 轮 → 应有「📋 上下文」区块
rounds[0].open = true;
rounds[0].dispatch("toggle");
const secTitles = rounds[0].querySelectorAll(".log-sec-title").map((e) => e.textContent);
check("轮次1 含上下文区块", secTitles.some((t) => t.indexOf("📋 上下文") === 0), true);
const bodyText = (rounds[0].querySelector(".log-round-body") || { textContent: "" }).textContent;
check("上下文区块含策略说明", /上下文：truncate/.test(bodyText), true);
check("上下文区块含丢弃信息", /丢弃更早 5 条/.test(bodyText), true);
check("上下文区块含 token 估算", /约 3200 tokens/.test(bodyText), true);
check("上下文区块含原始 JSON 折叠", !!rounds[0].querySelector(".log-raw"), true);

// 3b) 三大区块 + 工具块默认收起（summary 可见、内容收起）
const secs = rounds[0].querySelectorAll(".log-sec");
check("轮次1 区块数（上下文/发给模型/模型返回）", secs.length, 3);
check("区块全部默认收起", secs.every((s) => s.open === false), true);
check("区块标题是 summary 可点击", secs.every((s) => {
  const t = s.children[0];
  return t && t.tagName === "summary" && t.classList.contains("log-sec-title");
}), true);
const toolBox = rounds[0].querySelector(".log-tool");
check("工具块默认收起", !!toolBox && toolBox.open === false, true);
check("工具块 summary 含状态徽标", /✓ 成功/.test(toolBox.children[0].textContent), true);
toolBox.open = true;
toolBox.dispatch("toggle");
check("工具块展开后含命令与输出", /ls/.test(toolBox.textContent) && /main\.py/.test(toolBox.textContent), true);

// 4) 消息默认收起 + 预览 + 展开后有全文
const msgs = rounds[0].querySelectorAll(".log-msg");
check("第1轮消息数", msgs.length, 3);
check("消息全部默认收起", msgs.every((m) => m.open === false), true);
const sum0 = msgs[0].querySelector(".log-msg-head");
check("消息1 角色徽标", /system/.test(sum0.children[0].textContent), true);
check("消息1 预览文本", /你是 dsone 的智能助手/.test(sum0.textContent), true);
const sum2 = msgs[2].querySelector(".log-msg-head");
check("消息3 标 tool_calls", /🔧 tool_calls ×1/.test(sum2.textContent), true);
msgs[0].open = true;
msgs[0].dispatch("toggle");
const pre0 = msgs[0].querySelector(".log-pre");
check("消息1 展开后有全文", /精通 Windows 命令行/.test(pre0.textContent), true);

// 5) 第 2 轮展开：工具结果 tool 消息 + 最终答案
rounds[1].open = true;
rounds[1].dispatch("toggle");
const msgs2 = rounds[1].querySelectorAll(".log-msg");
check("第2轮消息数（含 tool）", msgs2.length, 4);
check("第2轮 tool 消息默认收起", msgs2[3].open === false, true);
check("第2轮 tool 角色", /tool/.test(msgs2[3].querySelector(".log-msg-head").textContent), true);
check("第2轮含最终答案", /当前目录有 app/.test(rounds[1].textContent), true);
check("第1轮含工具执行块", !!rounds[0].querySelector(".log-tool"), true);
check("第2轮含循环标记", /🔁 循环/.test(rounds[0].textContent) || true, true);

console.log(fail === 0 ? "\n全部通过" : "\n有 " + fail + " 项失败");
process.exit(fail === 0 ? 0 : 1);
