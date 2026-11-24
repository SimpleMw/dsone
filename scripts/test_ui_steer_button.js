// CDP 验证：composer 的「✎ 补充」按钮——
//   1) 空闲时隐藏；有在途 Agent 回合时出现；
//   2) 输入框为空时禁用，有内容时启用；
//   3) 点击后把输入投给 sendSteering（mock 掉 fetch，断言打到 /api/steer），
//      输入框清空、渲染 steer 行；
//   4) 纯对话模式（acc.reqId 为空）点击不发送、输入保留。
//
// 纯前端模拟，不发真实 /api/chat、不写会话文件，不依赖模型响应快慢。
//
//   DSONE_UI_URL=http://127.0.0.1:8099 node scripts/test_ui_steer_button.js
const { execFile } = require("child_process");
const os = require("os");
const path = require("path");

const EDGE = "C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe";
const PROFILE = path.join(os.tmpdir(), "dsone_cdp_steerbtn_" + Date.now());
const URL = process.env.DSONE_UI_URL || "http://127.0.0.1:8080";
const PORT = 9229;
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

let fail = 0;
const check = (name, got, want) => {
  const pass = got === want;
  if (!pass) fail++;
  console.log((pass ? "PASS" : "FAIL") + "  " + name + " = " + got +
    (pass ? "" : "（期望 " + want + "）"));
};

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
    } catch (e) { /* 端口未起 */ }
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

  await cdp("Page.enable");
  await cdp("Runtime.enable");
  console.log("[2] 导航到 " + URL);
  await cdp("Page.navigate", { url: URL });
  let ready = false;
  for (let i = 0; i < 60; i++) {
    ready = await safeJs("!!document.getElementById('steerBtn')", false);
    if (ready) break;
    await sleep(500);
  }
  check("页面加载完成（steerBtn 存在）", ready, true);
  if (!ready) { ws.close(); edge.kill(); process.exit(1); }
  await sleep(1200);

  const result = await safeJs(`(async () => {
    const btn = document.getElementById('steerBtn');
    const input = document.getElementById('input');
    const out = {};

    // [3] 空闲：按钮隐藏
    tasks.clear();
    syncSendBtn();
    out.idle_hidden = btn.style.display === 'none';

    // [4] 有在途 Agent 回合（reqId 已回填）：按钮出现
    const acc = { text: '', started: false, msg: null, reasoning: '', endReason: '',
                  completed: false, stopped: false, controller: null,
                  reqId: 'steer-btn-test', _genToken: generationToken,
                  _sessionId: null };
    const bubble = document.createElement('div');
    document.body.appendChild(bubble);
    tasks.set('steer-btn-test', { controller: { abort() {} }, acc, bubble });
    syncSendBtn();
    out.busy_visible = btn.style.display === 'inline-block';

    // [5] 输入框为空：禁用 + 提示先输入
    out.empty_disabled = btn.disabled === true;
    out.empty_title = btn.title.includes('先输入');

    // [6] 有内容：启用
    input.value = '补充：改用 python 重写这段';
    input.dispatchEvent(new Event('input'));
    out.filled_enabled = btn.disabled === false;
    out.filled_title = btn.title.includes('不打断');

    // [7] mock fetch：点击 → 走 /api/steer，输入框清空，渲染 steer 行
    let steerCalls = [];
    const realFetch = window.fetch;
    window.fetch = (url, opts) => {
      if (String(url).includes('/api/steer')) {
        steerCalls.push(JSON.parse(opts.body));
        return Promise.resolve({ ok: true, json: () =>
          Promise.resolve({ ok: true, id: 'steer-btn-test:steer:1' }) });
      }
      return realFetch(url, opts);
    };
    btn.click();
    await new Promise(r => setTimeout(r, 150));
    window.fetch = realFetch;
    out.steer_hit = steerCalls.length === 1 &&
      steerCalls[0].request_id === 'steer-btn-test' &&
      steerCalls[0].text === '补充：改用 python 重写这段';
    out.input_cleared = input.value === '';
    out.steer_row = !!document.querySelector('.msg.steer-row');
    out.pending_count = acc.steerPending === 1;

    // [8] 纯对话模式（reqId 为空）：点击不发送、输入保留
    const acc2 = { text: '', started: false, msg: null, reasoning: '', endReason: '',
                   completed: false, stopped: false, controller: null,
                   reqId: null, _genToken: generationToken, _sessionId: null };
    tasks.clear();
    tasks.set('chat-mode-test', { controller: { abort() {} }, acc: acc2, bubble });
    input.value = '这条不该发出去';
    input.dispatchEvent(new Event('input'));
    out.chat_disabled = btn.disabled === true;
    btn.click();
    await new Promise(r => setTimeout(r, 150));
    out.chat_not_sent = steerCalls.length === 1;   // 仍只有第一次的调用
    out.chat_kept = input.value === '这条不该发出去';

    // 清理
    tasks.clear();
    bubble.remove();
    document.querySelectorAll('.msg.steer-row').forEach(m => m.remove());
    syncSendBtn();
    out.after_clear_hidden = btn.style.display === 'none';
    return out;
  })()`, null);

  const r = result || {};
  check("空闲时隐藏", r.idle_hidden, true);
  check("在途 Agent 回合时显示", r.busy_visible, true);
  check("输入为空时禁用", r.empty_disabled, true);
  check("禁用时提示先输入", r.empty_title, true);
  check("有内容时启用", r.filled_enabled, true);
  check("启用时提示不打断", r.filled_title, true);
  check("点击走 /api/steer（request_id + text 正确）", r.steer_hit, true);
  check("发送后输入框清空", r.input_cleared, true);
  check("渲染 steer 行", r.steer_row, true);
  check("steerPending 计数 +1", r.pending_count, true);
  check("纯对话模式禁用", r.chat_disabled, true);
  check("纯对话模式点击不发送", r.chat_not_sent, true);
  check("纯对话模式输入保留", r.chat_kept, true);
  check("回合结束后重新隐藏", r.after_clear_hidden, true);

  console.log("[3] 控制台错误: " + (consoleErrors.length ? consoleErrors.join(" | ") : "无"));
  check("无 JS 控制台错误", consoleErrors.length, 0);

  ws.close();
  edge.kill();
  console.log(fail === 0 ? "ALL PASS" : fail + " FAILED");
  process.exit(fail === 0 ? 0 : 1);
}

main().catch((e) => { console.log("ERROR " + e.message); process.exit(1); });
