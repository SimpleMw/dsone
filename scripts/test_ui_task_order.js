// CDP 验证：run_tasks 拆分时，会话流顺序必须是
//   用户提问 → ⚡ run_tasks 工具卡片 → ⚡ 子任务明细 → 🤖 汇总答案
// 覆盖两条渲染路径（实时 SSE / 刷新后的历史回放）与「tool_call 晚于 tasks_plan」
// 的异常事件顺序。纯前端模拟，不发真实模型请求、不写会话文件、不污染工作空间。
//
//   DSONE_UI_URL=http://127.0.0.1:8099 node scripts/test_ui_task_order.js
const { execFile } = require("child_process");
const os = require("os");
const path = require("path");

const EDGE = "C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe";
const PROFILE = path.join(os.tmpdir(), "dsone_cdp_task_order_" + Date.now());
const URL = process.env.DSONE_UI_URL || "http://127.0.0.1:4466";
const PORT = 9232;
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

let fail = 0;
const check = (name, got, want) => {
  const pass = got === want;
  if (!pass) fail++;
  console.log((pass ? "PASS" : "FAIL") + "  " + name + " = " + got +
    (pass ? "" : "（期望 " + want + "）"));
};
const ok = (name, cond) => check(name, !!cond, true);

// 在父汇总行内读取三个关键块的相对位置（用 index 而非视觉坐标，稳定可重复）
const ORDER_EXPR = `(() => {
  const row = document.querySelector('.msg.final-answer');
  if (!row) return JSON.stringify({ err: 'no final-answer row' });
  const col = row.querySelector('.col');
  if (!col) return JSON.stringify({ err: 'no col' });
  const kids = [...col.children];
  const idx = (cls) => kids.findIndex(e => e.classList && e.classList.contains(cls));
  const tools = col.querySelector('.tool-calls');
  const holder = col.querySelector('.tasks-holder');
  const bubble = col.querySelector('.bubble');
  return JSON.stringify({
    kids: kids.map(e => e.className),
    toolIdx: idx('tool-calls'),
    holderIdx: idx('tasks-holder'),
    bubbleIdx: idx('bubble'),
    topLevelHolder: !!document.querySelector('#log > .tasks-holder'),
    runTasksCard: !!(tools && tools.querySelector('.tool-card') &&
      /run_tasks|拆分/.test(tools.textContent)),
    holderHasGroups: !!(holder && holder.querySelector('.msg.tasks-group')),
    toolsBeforeHolder: !!(tools && holder && (tools.compareDocumentPosition(holder) & 4)),
    holderBeforeBubble: !!(holder && bubble && (holder.compareDocumentPosition(bubble) & 4)),
  });
})()`;

const NEW_ROW_EXPR = `(() => {
  // 清掉页面初始化时可能回放出的历史消息，避免 querySelector 取错行
  document.getElementById('log').innerHTML = '';
  const bubble = addAssistantMessage('汇总答案占位', () => '汇总答案占位',
    { id: 'sim-final', role: 'assistant', content: '汇总答案占位', include_in_context: true });
  return !!bubble;
})()`;

const TOOL_CALL = `{ type: 'tool_call', name: 'run_tasks', call_id: 'sim-call-1',
  arguments: { tasks: [{ title: 'A', instruction: 'a' }, { title: 'B', instruction: 'b' }] } }`;
const TASKS_PLAN = `{ type: 'tasks_plan', prompt: '模拟需求', request_id: 'sim-req-1',
  tasks: [{ title: 'A', instruction: 'a', group: 1 }, { title: 'B', instruction: 'b', group: 1 }] }`;

async function main() {
  console.log("[1] 启动 Edge headless");
  const edge = execFile(EDGE, [
    "--headless=new", "--remote-debugging-port=" + PORT,
    "--user-data-dir=" + PROFILE, "--no-first-run", "--no-default-browser-check",
    "--no-proxy-server", "--disable-gpu", "about:blank",
  ], () => {});
  edge.unref();

  let target = null;
  for (let i = 0; i < 40 && !target; i++) {
    try {
      const r = await fetch("http://127.0.0.1:" + PORT + "/json/list");
      target = (await r.json()).find((t) => t.type === "page");
    } catch (e) {}
    if (!target) await sleep(500);
  }
  if (!target) { console.log("FAIL  CDP 目标未就绪"); process.exit(1); }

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
    const r = await cdp("Runtime.evaluate",
      { expression: expr, returnByValue: true, awaitPromise: true });
    if (r.exceptionDetails) throw new Error("JS 异常: " + r.exceptionDetails.text);
    return r.result.value;
  };
  const safeJs = async (expr, def) => {
    try { const v = await evalJs(expr); return v === undefined ? def : v; }
    catch (e) { console.log("    (evalJs 失败: " + e.message.slice(0, 160) + ")"); return def; }
  };
  const waitReady = async () => {
    for (let i = 0; i < 60; i++) {
      if (await safeJs("!!document.getElementById('sendBtn') && !!document.getElementById('log')", false)) {
        await sleep(700);
        return true;
      }
      await sleep(500);
    }
    return false;
  };
  const reload = async () => {
    await cdp("Page.reload", { ignoreCache: true });
    return await waitReady();
  };
  const parseOrder = async () => {
    let o = {};
    try { o = JSON.parse(await safeJs(ORDER_EXPR, "{}")); } catch (e) {}
    return o;
  };
  const assertOrder = async (tag) => {
    const o = await parseOrder();
    console.log("  " + tag + " DOM: " + JSON.stringify(o.kids || o.err));
    ok(tag + " 有 run_tasks 卡片", o.runTasksCard);
    ok(tag + " 明细区在汇总行内", o.holderIdx >= 0);
    ok(tag + " 明细区不在会话流顶层", !o.topLevelHolder);
    ok(tag + " run_tasks 卡片在明细之前", o.toolsBeforeHolder);
    ok(tag + " 明细在汇总气泡之前", o.holderBeforeBubble);
    ok(tag + " 索引顺序 tool-calls < tasks-holder < bubble",
       o.toolIdx >= 0 && o.holderIdx > o.toolIdx && o.bubbleIdx > o.holderIdx);
  };

  await cdp("Page.enable");
  await cdp("Runtime.enable");
  console.log("[2] 导航到 " + URL);
  await cdp("Page.navigate", { url: URL });
  if (!await waitReady()) { console.log("FAIL  页面未加载"); ws.close(); edge.kill(); process.exit(1); }

  console.log("[3] 实时路径：tool_call → tasks_plan（后端正常顺序）");
  await safeJs(NEW_ROW_EXPR, false);
  await safeJs(`(() => {
    const bubble = [...document.querySelectorAll('.msg.assistant .bubble')].pop();
    handleChunk(${TOOL_CALL}, bubble, {});
    handleChunk(${TASKS_PLAN}, bubble, {});
    handleTaskChunk({ type: 'task_start', index: 0, task_index: 0, group: 1,
      task: { title: 'A', instruction: 'a' }, msg_id: 'sim-a', user_msg_id: 'sim-u' });
    // 明细区已在同一 .col 内：后续工具卡片 / 截断提示必须落回父级，不能插进子任务列
    handleChunk({ type: 'tool_call', name: 'run_bash', call_id: 'sim-call-2',
      arguments: { command: 'echo ok' } }, bubble, {});
    showTruncNote(bubble, '测试提示');
    return true;
  })()`, false);
  const live = await parseOrder();
  ok("实时 明细区含分栏块", live.holderHasGroups);
  await assertOrder("实时");
  const nested = await safeJs(`(() => {
    const row = document.querySelector('.msg.final-answer');
    const col = [...row.children].find(e => e.classList.contains('col'));
    const tools = [...col.children].find(e => e.classList.contains('tool-calls'));
    const holder = [...col.children].find(e => e.classList.contains('tasks-holder'));
    const actions = [...col.children].find(e => e.classList.contains('actions'));
    return JSON.stringify({
      colTools: [...col.children].filter(e => e.classList.contains('tool-calls')).length,
      cards: tools ? [...tools.children].filter(e => e.classList.contains('tool-card')).length : -1,
      holderTools: holder ? holder.querySelectorAll('.tool-calls').length : -1,
      holderBubbles: holder ? holder.querySelectorAll('.bubble').length : -1,
      noteInParent: !!(actions && actions.querySelector('.trunc-note')),
      noteInHolder: !!(holder && holder.querySelector('.trunc-note')),
    });
  })()`, "{}");
  let n = {}; try { n = JSON.parse(nested); } catch (e) {}
  console.log("  嵌套隔离: " + nested);
  check("父级只有 1 个 tool-calls 容器", n.colTools, 1);
  check("后续 bash 卡片落在父级容器", n.cards, 2);
  ok("明细区内有子任务气泡", n.holderBubbles > 0);
  check("父级卡片未插进明细区", n.holderTools, 0);
  ok("截断提示落在汇总行操作区", n.noteInParent);
  ok("截断提示未落到明细区", !n.noteInHolder);

  console.log("[3b] 默认收起：明细区 / 工具卡片 / 思考块");
  const collapsedInfo = await safeJs(`(() => {
    const holder = document.querySelector('.tasks-holder');
    const bar = holder && holder.querySelector('.tasks-holder-bar');
    const btn = holder && holder.querySelector('.tasks-holder-toggle');
    const groups = holder ? [...holder.querySelectorAll('.msg.tasks-group')] : [];
    const col = document.querySelector('.msg.final-answer > .col');
    const cards = [...col.querySelectorAll(':scope > .tool-calls > .tool-card')];
    updateReasoningBoxIn(col, '模型的一段思考过程，用于验证折叠块默认不展开');
    const box = col.querySelector(':scope > .reasoning-box');
    return JSON.stringify({
      holderCollapsed: !!(holder && holder.classList.contains('collapsed')),
      btnText: btn ? btn.textContent : '',
      visibleGroups: groups.filter(e => e.offsetParent !== null).length,
      barHeight: bar ? Math.round(bar.getBoundingClientRect().height) : 0,
      cards: cards.length,
      openCards: cards.filter(e => e.open).length,
      cardState: cards.length ? (cards[0].querySelector('.tool-state') || {}).textContent : '',
      boxOpen: box ? box.open : null,
      boxSummary: box ? ((box.querySelector('summary') || {}).textContent || '') : '',
    });
  })()`, "{}");
  console.log("  默认态: " + collapsedInfo);
  let dflt = {}; try { dflt = JSON.parse(collapsedInfo); } catch (e) {}
  ok("明细区默认收起", dflt.holderCollapsed);
  ok("收起后分栏块不可见", dflt.visibleGroups === 0);
  ok("标题条仍占一行（可见）", dflt.barHeight > 0);
  ok("按钮文案为展开", /展开/.test(dflt.btnText || ""));
  check("工具卡片默认收起", dflt.openCards, 0);
  ok("工具卡片摘要仍显示执行状态", /执行中|完成|失败/.test(dflt.cardState || ""));
  check("思考块默认不展开", dflt.boxOpen, false);
  ok("思考块摘要显示字数", /字/.test(dflt.boxSummary || ""));

  await safeJs("document.querySelector('.tasks-holder-bar').click()");
  await sleep(300);
  const expanded = await safeJs(`(() => {
    const h = document.querySelector('.tasks-holder');
    const btn = h.querySelector('.tasks-holder-toggle');
    return JSON.stringify({
      collapsed: h.classList.contains('collapsed'),
      btnText: btn ? btn.textContent : '',
      visibleGroups: [...h.querySelectorAll('.msg.tasks-group')].filter(e => e.offsetParent !== null).length,
    });
  })()`, "{}");
  let ex = {}; try { ex = JSON.parse(expanded); } catch (e) {}
  ok("点标题条可展开", ex.collapsed === false && ex.visibleGroups > 0);
  ok("展开后按钮文案为收起", /收起/.test(ex.btnText || ""));
  await safeJs("document.querySelector('.tasks-holder-bar').click()");
  await sleep(200);

  console.log("[4] 实时路径防御：tasks_plan 先于 tool_call 到达");
  await reload();
  await safeJs(NEW_ROW_EXPR, false);
  await safeJs(`(() => {
    const bubble = [...document.querySelectorAll('.msg.assistant .bubble')].pop();
    handleChunk(${TASKS_PLAN}, bubble, {});
    handleChunk(${TOOL_CALL}, bubble, {});
    return true;
  })()`, false);
  await assertOrder("乱序");

  console.log("[5] 历史回放：renderMessages（子任务项在前、父汇总在后）");
  await reload();
  const replayed = await safeJs(`(() => {
    const list = [
      { id: 'u0', role: 'user', content: '模拟需求', include_in_context: true },
      { id: 'gu1', role: 'user', content: '指令A', _group: 1, include_in_context: true },
      { id: 'ga1', role: 'assistant', content: '结果A', _group: 1, include_in_context: true },
      { id: 'gu2', role: 'user', content: '指令B', _group: 1, include_in_context: true },
      { id: 'ga2', role: 'assistant', content: '结果B', _group: 1, include_in_context: true },
      { id: 'final', role: 'assistant', content: '这是最终汇总答案', include_in_context: true },
    ];
    const traces = { final: { tools: [{ name: 'run_tasks', ok: true, duration_ms: 1200 }] } };
    renderMessages(list, traces);
    return true;
  })()`, false);
  ok("回放渲染已执行", replayed);
  const replay = await parseOrder();
  ok("回放 明细区含分栏块", replay.holderHasGroups);
  await assertOrder("回放");
  // 明细区现在嵌在汇总行内部，必须用直接子元素选择器，否则会取到分栏里的子任务气泡
  check("回放 汇总答案文本保留",
    await safeJs("(document.querySelector('.msg.final-answer > .col > .bubble') || {}).textContent || ''", ""),
    "这是最终汇总答案");

  check("控制台零错误", consoleErrors.length, 0);
  if (consoleErrors.length) console.log("  " + consoleErrors.slice(0, 5).join("\n  "));

  ws.close(); edge.kill();
  console.log(fail === 0 ? "\n全部通过 ✓" : ("\n有 " + fail + " 项失败"));
  process.exit(fail === 0 ? 0 : 1);
}
main().catch((e) => { console.log("FAIL  脚本异常: " + e.message); process.exit(1); });
