// CDP 端到端验证：Agent 自动拆分后的三项行为
//   1) 会话流顺序 —— run_tasks 工具卡片 → 「子任务明细」→ 父气泡（汇总答案）
//   2) 明细区可折叠 —— 点标题条收起 / 再点展开
//   3) 任务状态收尾 —— 抽屉任务卡 ✓ 完成、状态行 ✓ N 个完成、模式徽标非"待规划"
// 日志实时落盘（避免重定向缓冲导致看不到进度）。
const { execFile } = require("child_process");
const fs = require("fs");
const os = require("os");
const path = require("path");

// 输出写到系统临时目录（避免污染项目根），同时打印到 stdout
const LOG = path.join(os.tmpdir(), "dsone_ui_task_panel_out.txt");
fs.writeFileSync(LOG, "");
const say = (s) => { console.log(s); fs.appendFileSync(LOG, s + "\n"); };

const EDGE = "C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe";
// 每次用系统临时目录下的全新 profile（不去 Extra 清理，避免大批量删除）
const PROFILE = path.join(os.tmpdir(), "dsone_cdp_" + Date.now());
const URL = "http://127.0.0.1:4466";
const PORT = 9224;
// 提示词可覆盖：node scripts/test_ui_task_panel.js "你的提问"
const PROMPT = process.argv[2] || "介绍下你自己，同时介绍下什么是小孔成像，拆任务执行";

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
let fail = 0;
const check = (name, got, want) => {
  const ok = got === want;
  if (!ok) fail++;
  say((ok ? "PASS" : "FAIL") + "  " + name + " = " + got + (ok ? "" : "（期望 " + want + "）"));
};

async function main() {
  say("[1] 启动 Edge headless");
  const edge = execFile(EDGE, [
    "--headless=new", "--remote-debugging-port=" + PORT,
    "--user-data-dir=" + PROFILE, "--no-first-run", "--no-default-browser-check",
    "--no-proxy-server", "--disable-gpu",   // 本机 127.0.0.1 必须绕开系统代理
    "about:blank",
  ], () => {});
  edge.unref();

  let target = null;
  for (let i = 0; i < 40 && !target; i++) {
    try {
      const r = await fetch("http://127.0.0.1:" + PORT + "/json/list");
      target = (await r.json()).find((t) => t.type === "page");
    } catch (e) { /* 端口未起 */ }
    if (!target) await sleep(500);
  }
  if (!target) { say("FAIL  CDP 目标未就绪"); process.exit(1); }

  const ws = new WebSocket(target.webSocketDebuggerUrl);
  await new Promise((res, rej) => { ws.onopen = res; ws.onerror = rej; });

  let msgId = 0;
  const pending = new Map();
  const consoleErrors = [];
  ws.onmessage = (ev) => {
    const m = JSON.parse(ev.data);
    if (m.id && pending.has(m.id)) {
      const { resolve, reject } = pending.get(m.id);
      pending.delete(m.id);
      m.error ? reject(new Error(JSON.stringify(m.error))) : resolve(m.result);
    } else if (m.method === "Runtime.consoleAPICalled" && m.params.type === "error") {
      consoleErrors.push((m.params.args || []).map((a) => a.value || a.description || "").join(" "));
    } else if (m.method === "Runtime.exceptionThrown") {
      consoleErrors.push(m.params.exceptionDetails.text);
    }
  };
  const cdp = (method, params) => new Promise((resolve, reject) => {
    const id = ++msgId;
    pending.set(id, { resolve, reject });
    ws.send(JSON.stringify({ id, method, params: params || {} }));
  });
  const evalJs = async (expr) => {
    const r = await cdp("Runtime.evaluate", { expression: expr, returnByValue: true, awaitPromise: true });
    if (r.exceptionDetails) throw new Error("JS 异常: " + r.exceptionDetails.text);
    return r.result.value;
  };
  // 容错版：任何异常都返回默认值，避免单步失败中断整轮验证
  const safeJs = async (expr, def) => {
    try { const v = await evalJs(expr); return v === undefined ? def : v; }
    catch (e) { say("    (evalJs 失败: " + e.message.slice(0, 80) + ")"); return def; }
  };

  await cdp("Page.enable");
  await cdp("Runtime.enable");
  // headless 下 window.confirm 会阻塞页面 JS：一律接受，否则点「清空」会永久卡住
  ws.addEventListener("message", (ev) => {
    try {
      const m = JSON.parse(ev.data);
      if (m.method === "Page.javascriptDialogOpening") {
        cdp("Page.handleJavaScriptDialog", { accept: true }).catch(() => {});
      }
    } catch (e) { /* */ }
  });
  const loaded = new Promise((res) => {
    ws.addEventListener("message", (ev) => {
      try { if (JSON.parse(ev.data).method === "Page.loadEventFired") res(); } catch (e) { /* */ }
    });
  });
  say("[2] 导航到 " + URL);
  await cdp("Page.navigate", { url: URL });
  await Promise.race([loaded, sleep(10000)]);
  let ready = false;
  for (let i = 0; i < 60; i++) {
    ready = await safeJs("!!document.getElementById('sendBtn')", false);
    if (ready) break;
    await sleep(500);
  }
  check("页面加载完成", ready, true);
  if (!ready) { ws.close(); edge.kill(); say("\n页面不可用，终止"); process.exit(1); }
  await sleep(1200);
  await safeJs("document.getElementById('clearBtn').click()", 0);
  await sleep(600);
  say("[3] 页面就绪，发送指令");

  await safeJs(`(() => {
    const inp = document.getElementById('input');
    inp.value = ${JSON.stringify(PROMPT)};
    inp.dispatchEvent(new Event('input', { bubbles: true }));
    document.getElementById('sendBtn').click();
  })()`);

  // 等 tasks_plan → 明细区容器出现
  let holderFound = false;
  for (let i = 0; i < 90; i++) {
    holderFound = await safeJs("!!document.querySelector('.tasks-holder')", false);
    if (holderFound) break;
    if (i > 0 && i % 12 === 0) {
      const snap = await safeJs(`JSON.stringify({
        typing: (document.getElementById('typing') || {}).textContent || '',
        msgs: document.querySelectorAll('#log .msg').length,
        blocks: document.querySelectorAll('#log .tasks-group').length,
        last: (() => { const b = document.querySelectorAll('#log .msg.assistant .bubble'); return b.length ? b[b.length-1].textContent.trim().slice(-40) : ''; })(),
      })`, "{}");
      say("  [" + (i / 2) + "s] 未出现明细区: " + snap);
    }
    await sleep(500);
  }
  check("「子任务明细」区已创建", holderFound, true);

  // 顺序：run_tasks 卡片 → 明细区 → 汇总气泡（三者同在 .final-answer 行的 .col 内）
  const order = await safeJs(`(() => {
    const row = document.querySelector('.msg.final-answer');
    const h = document.querySelector('.tasks-holder');
    const col = row && [...row.children].find(e => e.classList.contains('col'));
    const tools = col && [...col.children].find(e => e.classList.contains('tool-calls'));
    const bubble = col && [...col.children].find(e => e.classList.contains('bubble'));
    if (!row || !h || !tools || !bubble) {
      return JSON.stringify({ row: !!row, h: !!h, tools: !!tools, bubble: !!bubble });
    }
    return JSON.stringify({
      row: true, h: true, tools: true, bubble: true,
      toolsBeforeHolder: !!(tools.compareDocumentPosition(h) & 4),
      holderBeforeBubble: !!(h.compareDocumentPosition(bubble) & 4),
      insideRow: h.closest('.msg.final-answer') === row,
    });
  })()`).catch(() => "{}");
  say("  顺序检查: " + order);
  let o = {}; try { o = JSON.parse(order); } catch (e) { /* */ }
  check("父气泡已标记 final-answer", !!o.row, true);
  check("明细区挂在汇总行内", o.insideRow, true);
  check("run_tasks 卡片在明细区之前", o.toolsBeforeHolder, true);
  check("汇总答案排在明细区之后", o.holderBeforeBubble, true);

  // 等所有抽屉任务卡进入终态
  let cardCount = await safeJs("document.querySelectorAll('.task-card').length", 0);
  say("  任务卡数量: " + cardCount);
  let allDone = false, lastState = "";
  for (let i = 0; i < 150; i++) {
    const st = await safeJs(`(() => {
      const cards = [...document.querySelectorAll('.task-card')];
      return JSON.stringify(cards.map(c => (c.querySelector('.task-status') ? c.querySelector('.task-status').textContent : '?')
        + (c.classList.contains('done') ? '[done]' : c.classList.contains('running') ? '[running]' : c.classList.contains('failed') ? '[failed]' : '[idle]')));
    })()`).catch(() => "[]");
    if (st !== lastState) { say("  [" + (i * 2) + "s] " + st); lastState = st; }
    const doneN = await safeJs("document.querySelectorAll('.task-card.done, .task-card.failed, .task-card.stopped').length", 0);
    const n = await safeJs("document.querySelectorAll('.task-card').length", cardCount);
    if (n > 0 && doneN >= n) { allDone = true; cardCount = n; break; }
    await sleep(2000);
  }
  check("全部任务卡进入终态", allDone, true);

  // 明细区计数必须达到 全部完成
  const barInfo = await safeJs(`(() => {
    const h = document.querySelector('.tasks-holder');
    if (!h) return "{}";
    const c = h.querySelector('.tasks-holder-count');
    const bar = h.querySelector('.tasks-holder-bar');
    return JSON.stringify({ count: c ? c.textContent : "", allDone: bar ? bar.classList.contains('all-done') : false });
  })()`).catch(() => "{}");
  say("  明细条: " + barInfo);
  let b = {}; try { b = JSON.parse(barInfo); } catch (e) { /* */ }
  check("明细条计数为 x/x", /^\d+\/\d+$/.test(b.count || ""), true);
  check("明细条标记全部完成", b.allDone, true);

  // 状态行 + 模式徽标
  const statusLine = await safeJs("(document.getElementById('taskStatus') || {}).textContent || ''").catch(() => "");
  const modeBadge = await safeJs("(document.getElementById('taskMode') || {}).textContent || ''").catch(() => "");
  say("  状态行: " + JSON.stringify(statusLine) + "  模式徽标: " + JSON.stringify(modeBadge));
  check("状态行已收尾（非执行中）", /执行中…$/.test(statusLine), false);
  check("状态行含完成汇总", /✓ \d+ 个完成/.test(statusLine), true);
  check("模式徽标非'待规划'", modeBadge === "待规划", false);
  check("模式徽标为并行批/全串行", /^(并行批 ×\d+|全串行)$/.test(modeBadge), true);

  // 折叠：默认就是收起的（执行期间会话流只留一行摘要），点标题条 → 展开；再点 → 收起
  const initInfo = await safeJs(`(() => {
    const h = document.querySelector('.tasks-holder');
    const btn = h.querySelector('.tasks-holder-toggle');
    return JSON.stringify({
      collapsed: h.classList.contains('collapsed'),
      btnText: btn ? btn.textContent : '',
      visible: [...h.querySelectorAll('.msg.tasks-group')].filter(e => e.offsetParent !== null).length,
    });
  })()`).catch(() => "{}");
  say("  默认态: " + initInfo);
  let c0 = {}; try { c0 = JSON.parse(initInfo); } catch (e) { /* */ }
  check("明细区默认收起", c0.collapsed, true);
  check("默认收起时分栏块不可见", c0.visible, 0);
  check("默认按钮文案为展开", /展开/.test(c0.btnText || ""), true);

  await safeJs("document.querySelector('.tasks-holder-bar').click()");
  await sleep(400);
  const expandedInfo = await safeJs(`(() => {
    const h = document.querySelector('.tasks-holder');
    const btn = h.querySelector('.tasks-holder-toggle');
    return JSON.stringify({
      collapsed: h.classList.contains('collapsed'),
      btnText: btn ? btn.textContent : '',
      visible: [...h.querySelectorAll('.msg.tasks-group')].filter(e => e.offsetParent !== null).length,
    });
  })()`).catch(() => "{}");
  say("  展开后: " + expandedInfo);
  let c2 = {}; try { c2 = JSON.parse(expandedInfo); } catch (e) { /* */ }
  check("明细区可展开", c2.collapsed, false);
  check("展开后分栏块可见", (c2.visible || 0) > 0, true);

  await safeJs("document.querySelector('.tasks-holder-bar').click()");
  await sleep(400);
  const collapsedInfo = await safeJs(`(() => {
    const h = document.querySelector('.tasks-holder');
    return JSON.stringify({
      collapsed: h.classList.contains('collapsed'),
      visible: [...h.querySelectorAll('.msg.tasks-group')].filter(e => e.offsetParent !== null).length,
    });
  })()`).catch(() => "{}");
  say("  再收起: " + collapsedInfo);
  let c1 = {}; try { c1 = JSON.parse(collapsedInfo); } catch (e) { /* */ }
  check("明细区可再次收起", c1.collapsed, true);
  check("收起后分栏块不可见", c1.visible, 0);

  // 父气泡有汇总答案（need_summary=true 时父循环还要再跑一轮模型，需轮询等待）
  let finalLen = 0;
  for (let i = 0; i < 90; i++) {
    finalLen = await safeJs(`(() => {
      // 明细区现在嵌在汇总行内，必须用直接子元素选择器，否则会取到分栏里的子任务气泡
      const f = document.querySelector('.msg.final-answer > .col > .bubble');
      return f ? f.textContent.trim().length : 0;
    })()`, 0);
    if (finalLen > 50) break;
    await sleep(2000);
  }
  say("  汇总答案长度: " + finalLen);
  check("父气泡有汇总答案", finalLen > 50, true);

  check("console 零错误", consoleErrors.length, 0);
  if (consoleErrors.length) say("  console 错误: " + consoleErrors.slice(0, 3).join(" | "));

  ws.close();
  edge.kill();
  say(fail === 0 ? "\n全部通过" : "\n有 " + fail + " 项失败");
  process.exit(fail === 0 ? 0 : 1);
}
main().catch((e) => { say("FAIL  脚本异常: " + e.message); process.exit(1); });
