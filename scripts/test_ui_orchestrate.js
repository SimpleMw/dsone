// CDP 验证：orchestrate 黑板面板的页面展示（真实前端代码 + 模拟 SSE 事件流）
//   1) 实时面板：波次 / 任务行状态 / 事件流 / 结论 / 黑板数据 / 自动收起
//   2) 任务行点击 → 详情弹层（指令 / 结果 / 依赖）
//   3) 刷新回放：tool 结果无 goal 也能还原面板，orchestration 段落盘后
//      事件流 / worker-msg 气泡 / 黑板数据键都能回来
//   4) 窄屏 390px 是否横向溢出；控制台异常
// 所有 POST 均被拦截（不污染真实工作空间），/api/chat 返回构造好的 SSE。
// 运行：node scripts/test_ui_orchestrate.js [base_url]
const { execFile } = require("child_process");
const fs = require("fs");
const os = require("os");
const path = require("path");

const EDGE = "C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe";
const PROFILE = path.join(os.tmpdir(), "dsone_orch_ui_" + Date.now());
const BASE = process.argv[2] || "http://127.0.0.1:4466";
const TOKEN = process.env.DSONE_CHAT_TOKEN || "1111";
const NAV_URL = BASE.replace(/\/$/, "") + (BASE.includes("?") ? "&" : "?")
  + "token=" + encodeURIComponent(TOKEN);
const PORT = 9231;
const SHOTS = path.join(os.tmpdir(), "dsone_orch_ui_shots");
fs.mkdirSync(SHOTS, { recursive: true });

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
let fail = 0, findings = 0;
const say = (s) => console.log(s);
const check = (name, got, want) => {
  const ok = JSON.stringify(got) === JSON.stringify(want);
  if (!ok) fail++;
  say((ok ? "PASS  " : "FAIL  ") + name + " = " + JSON.stringify(got)
      + (ok ? "" : "（期望 " + JSON.stringify(want) + "）"));
};
const finding = (name, isProblem, detail) => {
  if (isProblem) { findings++; say("⚠ FINDING  " + name + (detail ? "  <- " + detail : "")); }
  else say("OK    " + name + "（已不存在）");
};

const GOAL = "两阶段报告：先调研本地模型性能，再据此写一份优化建议";
// 真实服务里已有历史会话，刷新回放修好后页面会额外出现 .orch-restored-panel；
// 实时断言一律限定到本轮面板，避免抓到回放面板的元素。
const LIVE = ".orch-panel:not(.orch-restored-panel)";
const SUMMARY = "已完成调研与成文：建议把 supervisor 预算提到 2048，并把超出上限的任务留到下一波。";
const BB_PATH = "C:/tmp/dsone/orchestration/orch-ui.json";
const ev = (o) => "data: " + JSON.stringify(o) + "\n\n";
const SSE = [
  { type: "assistant_id", id: "orch-ui-assistant" },
  { type: "delta", content: "我来用多 agent 编排处理。" },
  { type: "orch_start", goal: GOAL, max_waves: 5, max_workers: 4, bb_path: BB_PATH },
  { type: "orch_wave", wave: 1, action: "plan", dispatch: [
      { id: "t1", title: "调研", instruction: "", depends_on: [], queued: false },
      { id: "t2", title: "取数", instruction: "", depends_on: [], queued: false }],
    running: ["t1", "t2"] },
  { type: "orch_event", agent: "supervisor", kind: "plan", detail: "派出 t1, t2" },
  { type: "task_start", index: 0, task_index: 0, tid: "t1", group: 1,
    msg_id: "m1", user_msg_id: "u1",
    task: { title: "调研", instruction: "指令A：调研本地模型性能", depends_on: [] } },
  { type: "task_start", index: 1, task_index: 1, tid: "t2", group: 1,
    msg_id: "m2", user_msg_id: "u2",
    task: { title: "取数", instruction: "指令B：取 benchmark 数据", depends_on: [] } },
  { type: "orch_event", agent: "worker:t1", kind: "start", detail: "开始调研" },
  { type: "orch_event", agent: "worker:t1", kind: "blackboard_write", detail: "facts（12 字）" },
  { type: "orch_event", agent: "worker:t1", kind: "worker-msg", detail: "→ t2：关键数据 42" },
  { type: "delta", task_index: 0, content: "调研结果A" },
  { type: "task_done", index: 0, task_index: 0, tid: "t1", content: "调研结果A", stopped: false },
  { type: "delta", task_index: 1, content: "取数结果B" },
  { type: "task_done", index: 1, task_index: 1, tid: "t2", content: "取数结果B", stopped: false },
  { type: "orch_wave", wave: 2, action: "plan", dispatch: [{
      id: "t3", title: "成文", instruction: "指令C：写优化建议",
      depends_on: ["t1", "t2"], queued: false }], running: ["t3"] },
  { type: "task_start", index: 2, task_index: 2, tid: "t3", group: 2,
    msg_id: "m3", user_msg_id: "u3",
    task: { title: "成文", instruction: "指令C：写优化建议", depends_on: ["t1", "t2"] } },
  { type: "delta", task_index: 2, content: "成文结果C" },
  { type: "task_done", index: 2, task_index: 2, tid: "t3", content: "成文结果C", stopped: false },
  { type: "orch_wave", wave: 3, action: "finish", summary: SUMMARY },
  { type: "orch_done", status: "done", waves: 3, summary: SUMMARY, bb_path: BB_PATH,
    blackboard: { facts: "FACT-42", "agent-communications": "[worker-t1 → t2] 关键数据 42" },
    events: [
      { agent: "supervisor", kind: "plan", detail: "派出 t1, t2" },
      { agent: "worker:t1", kind: "done", detail: "调研结果A" },
      { agent: "worker:t2", kind: "done", detail: "取数结果B" },
      { agent: "worker:t1", kind: "worker-msg", detail: "→ t2：关键数据 42" },
      { agent: "supervisor", kind: "worker-msg-undelivered",
        detail: "→ t9：1 条消息未送达（目标未启动）" },
      { agent: "supervisor", kind: "finish", detail: "收尾" }] },
  { type: "tool_result", name: "orchestrate", ok: true,
    result: JSON.stringify({ ok: true, waves: 3, status: "done", summary: SUMMARY,
      tasks: [{ id: "t1", title: "调研", status: "done", result: "调研结果A" }] }) },
  { type: "done", content: "编排完成", finish_reason: "stop" },
].map(ev).join("");

const INJECT = `
(function () {
  const orig = window.fetch.bind(window);
  const SSE = ${JSON.stringify(SSE)};
  window.__ORCH_SSE__ = SSE;
  window.fetch = async function (input, init) {
    const url = (typeof input === "string" ? input : (input && input.url) || "");
    const method = ((init && init.method) || (input && input.method) || "GET").toUpperCase();
    if (url.indexOf("/api/chat/stream") !== -1) {
      return new Response("data: " + JSON.stringify({type:"done"}) + "\\n\\n",
        {status:200, headers:{"Content-Type":"text/event-stream"}});
    }
    if (url.indexOf("/api/chat") !== -1 && method === "POST") {
      return new Response(new ReadableStream({
        start(c) { c.enqueue(new TextEncoder().encode(SSE)); c.close(); }
      }), {status:200, headers:{"Content-Type":"text/event-stream"}});
    }
    if (method !== "GET") {  // 其余写接口一律挡掉，避免污染真实工作空间
      return new Response("{}", {status:200, headers:{"Content-Type":"application/json"}});
    }
    return orig(input, init);
  };
})();
`;

async function main() {
  say("[1] 启动 Edge headless");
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
    } catch (e) { /* 等 CDP 起来 */ }
    if (!target) await sleep(500);
  }
  if (!target) { say("FAIL  CDP 目标未就绪"); process.exit(1); }
  const ws = new WebSocket(target.webSocketDebuggerUrl);
  await new Promise((res, rej) => { ws.onopen = res; ws.onerror = rej; });
  let msgId = 0;
  const pending = new Map();
  const consoleErrors = [];
  ws.onmessage = (m) => {
    const d = JSON.parse(m.data);
    if (d.id && pending.has(d.id)) {
      const { resolve, reject } = pending.get(d.id);
      pending.delete(d.id);
      d.error ? reject(new Error(JSON.stringify(d.error))) : resolve(d.result);
    } else if (d.method === "Runtime.exceptionThrown") {
      consoleErrors.push(d.params.exceptionDetails.text);
    } else if (d.method === "Runtime.consoleAPICalled" && d.params.type === "error") {
      consoleErrors.push((d.params.args || []).map(a => a.value || a.description || "").join(" "));
    }
  };
  const cdp = (method, params) => new Promise((resolve, reject) => {
    const id = ++msgId;
    pending.set(id, { resolve, reject });
    ws.send(JSON.stringify({ id, method, params: params || {} }));
  });
  const js = async (expr, def) => {
    try {
      const r = await cdp("Runtime.evaluate", { expression: expr,
        returnByValue: true, awaitPromise: true });
      if (r.exceptionDetails) throw new Error(r.exceptionDetails.text);
      return r.result.value === undefined ? def : r.result.value;
    } catch (e) { say("    (eval 失败: " + e.message.slice(0, 120) + ")"); return def; }
  };
  await cdp("Page.enable");
  await cdp("Runtime.enable");
  await cdp("Page.addScriptToEvaluateOnNewDocument", { source: INJECT });
  await cdp("Emulation.setDeviceMetricsOverride",
    { width: 1280, height: 900, deviceScaleFactor: 1, mobile: false });
  await cdp("Page.navigate", { url: NAV_URL });
  await sleep(2500);

  say("[2] 发送一条消息，消费模拟编排 SSE");
  await js(`(() => {
    const i = document.getElementById("input");
    i.value = "请编排一个两阶段报告";
    i.dispatchEvent(new Event("input", {bubbles:true}));
    document.getElementById("sendBtn").click();
    return true;
  })()`, false);
  await sleep(1500);

  say("[3] 实时黑板面板断言");
  check("编排面板数量", await js(`document.querySelectorAll('${LIVE}').length`, -1), 1);
  check("goal 可见", await js(`(document.querySelector('${LIVE} .orch-goal')||{}).textContent || ''`, ""), GOAL);
  check("波次进度", await js(`(document.querySelector('${LIVE} .orch-wave')||{}).textContent || ''`, ""),
    "波次 3 / 5 · 收尾");
  // 修复后：orchSetTask 新建行补上 id，dataset.tid 正确，task_start /
  // task_done 都命中同一行，3 个任务恰好 3 行且全部 done。
  const rows = await js(`Array.from(document.querySelectorAll('${LIVE} .orch-task')).map(r=>r.className)`, []);
  check("任务行不重复（3 行全 done）",
    rows.length === 3 && rows.every(c => c.includes("orch-st-done")), true);
  check("任务行 dataset.tid 齐备",
    await js(`Array.from(document.querySelectorAll('${LIVE} .orch-task')).map(r=>r.dataset.tid).join(',')`, ""),
    "t1,t2,t3");
  const evCount = await js(`document.querySelectorAll('${LIVE} .orch-event').length`, -1);
  check("事件流为实时 + 落盘并集（12 条）", evCount, 12);
  check("收尾不再清空实时事件流",
    await js(`Array.from(document.querySelectorAll('${LIVE} .orch-event')).some(r=>r.dataset.key==='worker:t1|start|开始调研')`, false), true);
  check("落盘新增事件已补齐",
    await js(`Array.from(document.querySelectorAll('${LIVE} .orch-event')).some(r=>r.dataset.key==='worker:t1|done|调研结果A')`, false), true);
  check("worker-msg 渲染成 A → B 气泡",
    await js(`document.querySelectorAll('${LIVE} .orch-ev-msg').length`, -1), 1);
  check("气泡方向 from/to 正确",
    await js(`(() => { const r=document.querySelector('${LIVE} .orch-ev-msg'); if(!r) return 'none';
      return [r.querySelector('.orch-msg-from').textContent,
              r.querySelector('.orch-msg-to').textContent,
              r.querySelector('.orch-ev-detail').textContent].join('|'); })()`, ""),
    "t1|t2|关键数据 42");
  check("未送达事件有专门样式",
    await js(`document.querySelectorAll('${LIVE} .orch-ev-worker-msg-undelivered').length`, -1), 1);
  check("结论区展开且含汇总",
    await js(`(document.querySelector('${LIVE} .orch-summary-box')||{}).classList.contains('show') && (document.querySelector('${LIVE} .orch-sum-body')||{}).textContent.includes('supervisor')`, false),
    true);
  check("黑板数据 2 个键", await js(`document.querySelectorAll('${LIVE} .orch-bb-item').length`, -1), 2);
  check("状态徽标完成", await js(`(document.querySelector('${LIVE} .tool-state')||{}).textContent || ''`, ""), "✓ 完成");
  check("收尾后面板自动收起", await js(`(document.querySelector('${LIVE} .orch-card')||{}).open`, true), false);
  check("分栏列数（worker 明细）", await js(`document.querySelectorAll('.task-split .task-col').length`, -1), 3);

  say("[4] 任务行 → 详情弹层");
  await js(`document.querySelector('${LIVE} .orch-card').open = true; document.querySelectorAll('${LIVE} .orch-task')[2].click(); true`, false);
  await sleep(200);
  check("弹层出现", await js(`!!document.querySelector('.task-modal')`, false), true);
  const modalOk = await js(`(() => { const t=(document.querySelector('.task-modal')||{}).textContent||''; return t.includes('指令C') && t.includes('依赖'); })()`, false);
  check("弹层展示指令全文与依赖链（orch_wave 已带字段）", modalOk, true);
  await js(`(document.querySelector('.task-modal-x')||{}).click && document.querySelector('.task-modal-x').click(); true`, false);

  say("[5] 刷新回放（无 goal + orchestration 段落盘）");
  const replay = await js(`(() => {
    const GOAL = ${JSON.stringify(GOAL)};
    const SUMMARY = ${JSON.stringify(SUMMARY)};
    const BB_PATH = ${JSON.stringify(BB_PATH)};
    const make = (res, trace) => {
      const col = document.createElement('div');
      col.className = 'col orch-replay-probe';
      const tc = document.createElement('div'); tc.className = 'tool-calls';
      const card = document.createElement('div'); card.className = 'tool-card';
      const nm = document.createElement('span'); nm.className = 'tool-name';
      nm.textContent = '⚙ orchestrate';
      const out = document.createElement('div'); out.className = 'tool-out';
      out.textContent = JSON.stringify(res);
      card.appendChild(nm); card.appendChild(out); tc.appendChild(card);
      col.appendChild(tc); document.body.appendChild(col);
      restoreOrchPanelsInCol(col, trace);
      const p = col.querySelector('.orch-restored-panel');
      return { count: col.querySelectorAll('.orch-restored-panel').length,
               events: p ? p.querySelectorAll('.orch-event').length : 0,
               msgs: p ? p.querySelectorAll('.orch-ev-msg').length : 0,
               bb: p ? p.querySelectorAll('.orch-bb-item').length : 0,
               goal: p ? (p.querySelector('.orch-goal')||{}).textContent : '' };
    };
    const base = {ok:true, status:'done', summary:'S',
      tasks:[{id:'t1',title:'调研',status:'done',result:'R'}]};
    const noGoal = make(base);
    const withGoal = make(Object.assign({goal:'G'}, base));
    const withOrch = make(base, { orchestration: {
      goal: GOAL, status:'done', waves:3, summary: SUMMARY, bb_path: BB_PATH,
      blackboard: { facts:'FACT-42', 'agent-communications':'[worker-t1 → t2] 关键数据 42' },
      events: [{agent:'worker:t1', kind:'worker-msg', detail:'→ t2：关键数据 42'}] } });
    // 探针挂在 body 上会撑宽页面，窄屏溢出检测前先清掉（避免假阳性）
    document.querySelectorAll('.orch-replay-probe').forEach(c => c.remove());
    return {noGoal, withGoal, withOrch};
  })()`, { noGoal: {}, withGoal: {}, withOrch: {} });
  check("无 goal 也能回放（P0-5 已修）", replay.noGoal.count, 1);
  check("含 goal 时可回放", replay.withGoal.count, 1);
  check("orchestration 段还原事件流", replay.withOrch.events, 2);
  check("回放里 worker-msg 仍是气泡", replay.withOrch.msgs, 1);
  check("回放里黑板数据键", replay.withOrch.bb, 2);
  check("回放 goal 来自 orchestration", replay.withOrch.goal,
    "回放 · " + GOAL);
  check("后端 tool 结果无 goal 也能回放面板", replay.noGoal.count, 1);

  say("[5.5] worker 审批弹窗自动展开收起的分栏");
  const appr = await js(`(() => {
    const holder = buildSubtaskHolder(3);
    const details = document.createElement('details'); details.className = 'orch-card';
    const col = document.createElement('div'); col.className = 'col';
    const card = document.createElement('details'); card.className = 'tool-card';
    card.dataset.call = 'call-probe';
    col.appendChild(card); details.appendChild(col); holder.appendChild(details);
    document.body.appendChild(holder);
    showApprovalIn(col, { token: 'probe-token', call_id: 'call-probe',
      reason: '测试授权', ask_reasons: ['opaque'], opaque_hits: ['pip'],
      timeout_seconds: 60 });
    const r = {
      collapsed: holder.classList.contains('collapsed'),
      toggle: (holder.querySelector('.tasks-holder-toggle') || {}).textContent || '',
      box: !!col.querySelector('.approval-box'),
      btns: col.querySelectorAll('.approval-actions button').length,
      detailsOpen: details.open,
      cardOpen: card.open,
    };
    holder.remove();           // 探针不留在 DOM，免得污染窄屏溢出断言
    return r;
  })()`, {});
  check("授权时自动展开收起的子任务分栏", appr.collapsed === false, true);
  check("展开按钮文案同步", appr.toggle, "收起 ▴");
  check("授权框与操作按钮可见", appr.box && appr.btns >= 2, true);
  check("编排 details 也被打开", appr.detailsOpen === true && appr.cardOpen === true, true);

  say("[5.7] 真实任务状态：半成品 / 失败不再一律标完成");
  const stProbe = await js(`(() => {
    const live = document.querySelector('${LIVE}');
    if (!live) return null;
    // 只发 task_done（不建分栏列），验证服务端 status 被如实渲染
    handleTaskChunk({type:'task_done', index:9, task_index:9, tid:'u9',
      status:'unfinished', content:'', stopped:false});
    handleTaskChunk({type:'task_done', index:10, task_index:10, tid:'e9',
      status:'error', content:'', stopped:false, error:'boom'});
    const row = live.querySelector('.orch-task[data-tid="u9"]');
    const err = live.querySelector('.orch-task[data-tid="e9"]');
    return { cls: row ? row.className : '',
             badge: row ? row.querySelector('.orch-task-badge').textContent : '',
             errCls: err ? err.className : '' };
  })()`, null);
  check("半成品任务标 orch-st-unfinished",
    !!stProbe && stProbe.cls.includes('orch-st-unfinished'), true);
  check("半成品徽标文案正确",
    !!stProbe && stProbe.badge === '⚠ 半成品', true);
  check("失败任务标 orch-st-error",
    !!stProbe && stProbe.errCls.includes('orch-st-error'), true);
  // worker 轮边界引导事件：带 task_index 后走 handleTaskChunk 分栏，
  // 不再被父流 handleChunk 当成主会话引导弹全局 toast。
  check("steering_applied 已列入子任务事件白名单",
    await js(`TASK_EVENT_TYPES.has('steering_applied')`, false), true);
  const steerProbe = await js(`(() => {
    handleTaskChunk({type:'steering_applied', task_index:0,
      id:'worker:t1:steer:1', content:'【来自 worker-t1 的消息】关键数据 42',
      round:2});
    const col = document.querySelectorAll('.task-split .task-col')[0];
    const chip = col && col.querySelector('.trace-worker-msg[data-wm-id="worker:t1:steer:1"]');
    return { found: !!chip, text: chip ? chip.textContent : '' };
  })()`, null);
  check("worker 引导消息渲染进分栏列", !!steerProbe && steerProbe.found, true);
  check("分栏提示带消息正文",
    !!steerProbe && steerProbe.text.indexOf('关键数据 42') !== -1, true);

  say("[6] 控制台异常");
  finding("页面有 JS 异常 / console.error", consoleErrors.length > 0,
    consoleErrors.slice(0, 3).join(" | "));

  const shot = async (name) => {
    const r = await cdp("Page.captureScreenshot", { format: "png" });
    const p = path.join(SHOTS, name);
    fs.writeFileSync(p, Buffer.from(r.data, "base64"));
    say("    截图: " + p);
  };
  await js(`(() => {
    const g = document.getElementById("tokenGate");
    if (g) g.style.display = "none";       // 双保险：token 门不进截图
    const c = document.querySelector('${LIVE} .orch-card');
    if (c) c.open = true;
    const p = document.querySelector('${LIVE}');
    if (p) p.scrollIntoView({block: 'start'});   // 截图对准面板，别停在会话历史
    return true;
  })()`, false);
  await sleep(300);
  await shot("orch_desktop.png");
  await cdp("Emulation.setDeviceMetricsOverride",
    { width: 390, height: 844, deviceScaleFactor: 1, mobile: true });
  await sleep(400);
  await js(`(() => { const p=document.querySelector('${LIVE}');
    if (p) p.scrollIntoView({block:'start'}); return true; })()`, false);
  await sleep(300);
  const overflow = await js(`(() => {
    const c = document.querySelector('${LIVE} .orch-card');
    const doc = document.documentElement;
    return {card: c ? c.scrollWidth - c.clientWidth : 0,
            doc: doc.scrollWidth - doc.clientWidth};
  })()`, { card: -1, doc: -1 });
  finding("窄屏 390px 页面横向溢出", overflow.doc > 2 || overflow.card > 2,
    JSON.stringify(overflow));
  await shot("orch_mobile.png");

  say("\n" + "=".repeat(56));
  say("UI 回归：" + (fail ? "FAILED " + fail + " 项" : "ALL PASSED")
      + "；待优化发现：" + findings + " 项");
  ws.close();
  try { process.kill(edge.pid); } catch (e) { /* 已退出 */ }
  process.exit(fail ? 1 : 0);
}
main().catch((e) => { say("FAIL  脚本异常: " + (e.stack || e)); process.exit(1); });
