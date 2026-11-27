// CDP 验证：主对话区 #log 的滚动条样式与滑块自适应。
//
// 背景：用户反馈「对话框右边的上下拉滑块不能自适应」——#log 之前没有任何
// 滚动条样式，走浏览器默认（Windows 上 17px 宽、灰色轨道、滑块观感固定），
// 修复后应统一为细滚动条（scrollbar-width: thin / 自定义 webkit 样式），
// 滑块长度由浏览器按 clientHeight/scrollHeight 自动计算。
//
// 纯前端：注入 40 条模拟消息制造溢出，读取 #log 计算样式并截图留证。
// 不发起真实请求、不写会话文件。
//
//   DSONE_UI_URL=http://127.0.0.1:4466 EXPECT=custom node scripts/test_ui_scrollbar.js
//   EXPECT=native 用于修复前复现；EXPECT=custom 用于修复后验证。
const { execFile } = require("child_process");
const os = require("os");
const path = require("path");
const fs = require("fs");

const EDGE = "C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe";
const PROFILE = path.join(os.tmpdir(), "dsone_cdp_scrollbar_" + Date.now());
const URL = process.env.DSONE_UI_URL || "http://127.0.0.1:4466";
const EXPECT = process.env.EXPECT || "custom";   // native | custom
const PORT = 9229;
const SHOT = path.join(__dirname, "_scrollbar_" + EXPECT + ".png");
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

let fail = 0;
const check = (name, got, want) => {
  const pass = got === want;
  if (!pass) fail++;
  console.log((pass ? "PASS" : "FAIL") + "  " + name + " = " + JSON.stringify(got) +
    (pass ? "" : "（期望 " + JSON.stringify(want) + "）"));
};
const ok = (name, cond) => check(name, !!cond, true);

async function main() {
  console.log("[1] 启动 Edge headless (EXPECT=" + EXPECT + ")");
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
  ws.onmessage = (ev) => {
    const m = JSON.parse(ev.data);
    if (m.id && pending.has(m.id)) {
      const { resolve, reject } = pending.get(m.id);
      pending.delete(m.id);
      m.error ? reject(new Error(JSON.stringify(m.error))) : resolve(m.result);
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
    ready = await safeJs("!!document.getElementById('log')", false);
    if (ready) break;
    await sleep(500);
  }
  ok("页面加载完成", ready);
  if (!ready) { ws.close(); edge.kill(); process.exit(1); }
  await sleep(1000);

  console.log("[3] 注入 40 条模拟消息，制造超出可视区的内容");
  const before = await safeJs(`document.getElementById('log').querySelectorAll(':scope > .msg').length`, 0);
  await safeJs(`(() => {
    for (let i = 1; i <= 40; i++) {
      addMessage(i % 2 ? 'user' : 'assistant',
        '第 ' + i + ' 轮模拟消息：' + '内容填充。'.repeat(6), null);
    }
  })()`, 0);
  const after = await safeJs(`document.getElementById('log').querySelectorAll(':scope > .msg').length`, 0);
  ok("注入消息数 = 40（前后差值）", (after - before) === 40);
  await sleep(400);

  console.log("[4] 读取 #log 溢出状态与滚动条计算样式");
  const info = await safeJs(`(() => {
    const log = document.getElementById('log');
    const cs = getComputedStyle(log);
    return {
      clientHeight: log.clientHeight,
      scrollHeight: log.scrollHeight,
      overflows: log.scrollHeight - log.clientHeight,
      scrollbarWidth: cs.scrollbarWidth,
      scrollbarColor: cs.scrollbarColor,
      thumbRatio: +(log.clientHeight / log.scrollHeight).toFixed(3),
    };
  })()`, {});
  console.log("    " + JSON.stringify(info));
  ok("内容溢出可视区（> 1 页）", info.overflows > info.clientHeight);

  if (EXPECT === "native") {
    check("修复前：scrollbar-width 为默认 auto", info.scrollbarWidth, "auto");
    check("修复前：scrollbar-color 为默认 auto", info.scrollbarColor, "auto");
  } else {
    check("修复后：scrollbar-width = thin", info.scrollbarWidth, "thin");
    ok("修复后：scrollbar-color 已自定义",
      String(info.scrollbarColor).trim() !== "auto" && String(info.scrollbarColor).length > 0);
    ok("修复后：滑块比例 ≈ clientHeight/scrollHeight（浏览器自动计算）",
      info.thumbRatio > 0 && info.thumbRatio < 1);
  }

  console.log("[5] 截图留证 → " + SHOT);
  const shot = await cdp("Page.captureScreenshot", { format: "png" });
  fs.writeFileSync(SHOT, Buffer.from(shot.data, "base64"));

  console.log(fail === 0 ? "ALL PASS（EXPECT=" + EXPECT + "）" : "共 " + fail + " 项失败");
  ws.close();
  edge.kill();
  process.exit(fail === 0 ? 0 : 1);
}
main().catch((e) => { console.error("ERROR", e); process.exit(1); });
