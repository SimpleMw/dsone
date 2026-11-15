// CDP 验证：流式状态栏在回答过程中实时显示输出速度与缓存命中率。
//
// 纯前端模拟 SSE 事件（直接调 handleChunk），不发真实请求、不写会话文件、
// 不污染默认工作空间，也不依赖模型响应快慢，结果稳定可重复。
//
//   DSONE_UI_URL=http://127.0.0.1:8099 node scripts/test_ui_live_metrics.js
const { execFile } = require("child_process");
const os = require("os");
const path = require("path");

const EDGE = "C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe";
const PROFILE = path.join(os.tmpdir(), "dsone_cdp_live_" + Date.now());
const URL = process.env.DSONE_UI_URL || "http://127.0.0.1:8080";
const PORT = 9228;
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

let fail = 0;
const check = (name, got, want) => {
  const pass = got === want;
  if (!pass) fail++;
  console.log((pass ? "PASS" : "FAIL") + "  " + name + " = " + got +
    (pass ? "" : "（期望 " + want + "）"));
};
const ok = (name, cond) => check(name, !!cond, true);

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
    ready = await safeJs("!!document.getElementById('sendBtn')", false);
    if (ready) break;
    await sleep(500);
  }
  check("页面加载完成", ready, true);
  if (!ready) { ws.close(); edge.kill(); process.exit(1); }
  await sleep(1200);

  const globals = await safeJs(
    "typeof tasks + '|' + typeof handleChunk + '|' + typeof resetLive + '|' + typeof updateGlobalStatus",
    "");
  check("全局指标函数可访问", globals, "object|function|function|function");

  // 模拟一轮完整 SSE：等待首 token → 两片 delta → 本轮 usage → 收尾
  const result = await safeJs(`(async () => {
    const t = document.getElementById('typing');
    const samples = [];
    const snap = () => samples.push(t.textContent);
    const mo = new MutationObserver(() => samples.push(t.textContent));
    mo.observe(t, { childList: true, characterData: true, subtree: true });
    const bubble = document.createElement('div');
    document.body.appendChild(bubble);
    const acc = { text: '', started: false, msg: { content: '' }, reasoning: '',
                  endReason: '', completed: false, stopped: false,
                  controller: null, reqId: 'live-metrics-test' };

    // 上一轮命中统计：生成过程中应显示「上轮缓存命中 80%」
    lastUsage = { input_tokens: 100, output_tokens: 8,
      cache: { hit_tokens: 80, miss_tokens: 20, hit_ratio: 0.8,
               source: 'usage.prompt_cache_*', confidence: 'exact' } };
    stopLiveTimer();
    tasks.set('live-metrics-test', { controller: { abort() {} }, acc, bubble });
    resetLive();
    updateGlobalStatus(); snap();
    handleChunk({ type: 'delta', content: '这是一段用于测试实时速度的中文文本' }, bubble, acc); snap();
    await new Promise(r => setTimeout(r, 80));   // 模拟真实 token 间隔
    handleChunk({ type: 'delta', content: '继续输出第二片内容 ABCDEFG' }, bubble, acc); snap();
    handleChunk({ type: 'usage', usage: {
      input_tokens: 143, output_tokens: 12,
      cache: { hit_tokens: 125, miss_tokens: 18, hit_ratio: 0.874,
               source: 'usage.prompt_cache_*', confidence: 'exact' },
      perf: { gen_tokens_per_second: 19.75, gen_tokens: 12, gen_ms: 607.6,
              prefill_tokens_per_second: 3042.5, prefill_tokens: 143, prefill_ms: 47 }
    } }, bubble, acc); snap();
    tasks.delete('live-metrics-test');
    updateGlobalStatus(); snap();
    mo.disconnect();
    bubble.remove();
    return { samples, finalText: t.textContent, finalTitle: t.title,
             timerStopped: liveTimer === null };
  })()`, null);

  if (!result) {
    console.log("FAIL  模拟脚本未返回结果");
    ws.close(); edge.kill(); process.exit(1);
  }
  const s = result.samples || [];
  console.log("[3] 状态栏采样:", JSON.stringify(s));
  console.log("    就绪态:", JSON.stringify(result.finalText));

  ok("初始显示等待首 token", s.some(x => x.includes("等待首 token")));
  ok("流式期间显示「生成中」", s.some(x => x.includes("● 生成中")));
  ok("流式期间显示实时速度", s.some(x => x.includes("tok/s") && x.includes("⚡")));
  ok("首片 delta 显示测速中（不闪虚假高速）", s.some(x => x.includes("测速中")));
  const speeds = s.map(x => {
    const tail = x.split("⚡ ")[1];
    return tail ? Number(tail.split(" tok/s")[0]) : NaN;
  }).filter(n => !isNaN(n) && n > 0);
  ok("实时速度数值合理（无分母≈0 爆表）",
     speeds.length > 0 && speeds.every(v => v > 0 && v < 1000));
  ok("流式期间显示已输出 token", s.some(x => x.includes("已输出")));
  ok("生成中显示上轮命中率", s.some(x => x.includes("上轮缓存命中 80%")));
  ok("usage 到达后切成本轮命中率",
     s.some(x => x.includes("缓存命中 87%") && !x.includes("上轮")));
  ok("就绪态保留本轮命中率", result.finalText.includes("缓存命中 87%"));
  ok("就绪态显示服务端生成速度", result.finalText.includes("19.8 tok/s"));
  ok("悬停详情含服务端生成速度", result.finalTitle.includes("服务端生成 19.8 tok/s"));
  ok("悬停详情含 prefill 速度", result.finalTitle.includes("服务端 prefill"));
  ok("结束后刷新定时器已停止", result.timerStopped);
  check("控制台零错误", consoleErrors.length, 0);

  ws.close(); edge.kill();
  console.log(fail === 0 ? "\n全部通过 ✓" : "\n失败 " + fail + " 项");
  process.exit(fail === 0 ? 0 : 1);
}

main().catch((e) => { console.error(e); process.exit(1); });
