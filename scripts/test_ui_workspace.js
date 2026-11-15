// CDP 端到端验证：工作空间树（工作空间作组头，会话列在其下，对标 WorkBuddy）
//   1) 页面零控制台错误
//   2) 树中列出工作空间（.ws-head 组头）
//   3) 树中列出会话（.sess-item）
//   4) 点组头上的「＋」→ 会话数 +1
//   5) 点组头上的「⚙」→ 设置面板被填充
//   6) 改工作空间名称并保存 → 通过真实 /api/project 回环校验已落盘
//   7) ➕ 工作空间（prompt 返回文件夹地址）→ 树中工作空间数 +1（外部）
//   8) 设置面板地址输入 + 打开 → 同样成为外部工作空间
//   9) 面板显示当前工作空间的文件夹地址
// 复用 test_ui_task_panel.js 的 CDP + 对话框 + 控制台错误捕获骨架。
const { execFile } = require("child_process");
const fs = require("fs");
const os = require("os");
const path = require("path");

const LOG = path.join(os.tmpdir(), "dsone_ui_workspace_out.txt");
fs.writeFileSync(LOG, "");
const say = (s) => { console.log(s); fs.appendFileSync(LOG, s + "\n"); };

const EDGE = "C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe";
const PROFILE = path.join(os.tmpdir(), "dsone_ws_cdp_" + Date.now());
const URL = "http://127.0.0.1:8080";
const PORT = 9225;

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
let fail = 0;
const check = (name, got, want) => {
  const ok = got === want;
  if (!ok) fail++;
  say((ok ? "PASS" : "FAIL") + "  " + name + " = " + JSON.stringify(got) + (ok ? "" : "（期望 " + JSON.stringify(want) + "）"));
};

async function main() {
  // 看门狗：任何原因挂起都在 100s 硬退出，避免污染 CDP 端口、堆积僵尸 Edge
  const watchdog = setTimeout(() => { say("WATCHDOG TIMEOUT 100s"); process.exit(2); }, 100000);
  watchdog.unref();

  say("[1] 启动 Edge headless");
  const edge = execFile(EDGE, [
    "--headless=new", "--remote-debugging-port=" + PORT,
    "--user-data-dir=" + PROFILE, "--no-first-run", "--no-default-browser-check",
    "--no-proxy-server", "--disable-gpu",
    "about:blank",
  ], () => {});
  edge.unref();

  let target = null;
  for (let i = 0; i < 40 && !target; i++) {
    try {
      const r = await fetch("http://127.0.0.1:" + PORT + "/json/list");
      const arr = await r.json();
      // 跳过内部页（edge://、chrome-extension:// 等的 WS 可能挂起），优先普通页面/about:blank
      const pages = arr.filter((t) => t.type === "page"
        && !String(t.url).startsWith("edge://")
        && !String(t.url).startsWith("chrome-extension://"));
      target = pages[0] || arr.find((t) => t.type === "page");
    } catch (e) { /* 端口未起 */ }
    if (!target) await sleep(500);
  }
  if (!target) { say("FAIL  CDP 目标未就绪"); process.exit(1); }

  // WebSocket 连接带超时：连不上就换下一个候选页面，避免无限挂起
  async function connectCDP(tgt) {
    return new Promise((resolve, reject) => {
      const s = new WebSocket(tgt.webSocketDebuggerUrl);
      const to = setTimeout(() => { s.close(); reject(new Error("ws timeout")); }, 5000);
      s.onopen = () => { clearTimeout(to); say("  [CDP] WebSocket 已连接 -> " + tgt.url); resolve(s); };
      s.onerror = (e) => { clearTimeout(to); reject(new Error("ws error")); };
    });
  }
  const r2 = await fetch("http://127.0.0.1:" + PORT + "/json/list");
  const candidates = (await r2.json()).filter((t) => t.type === "page"
    && !String(t.url).startsWith("edge://")
    && !String(t.url).startsWith("chrome-extension://"));
  let ws = null;
  for (const c of candidates) {
    try { ws = await connectCDP(c); break; } catch (e) { say("    (候选 " + c.url + " 连接失败: " + e.message + ")"); }
  }
  if (!ws) { say("FAIL  CDP WebSocket 无法连接"); process.exit(1); }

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
  const safeJs = async (expr, def) => {
    try { const v = await evalJs(expr); return v === undefined ? def : v; }
    catch (e) { say("    (evalJs 失败: " + e.message.slice(0, 80) + ")"); return def; }
  };

  say("  [t] Page.enable..."); await cdp("Page.enable"); say("  [t] Runtime.enable...");
  await cdp("Runtime.enable"); say("  [t] enabled");
  // 关键：无头下 window.prompt() 会阻塞主线程，导致后续 Runtime.evaluate 卡死。
  // 注入脚本把 prompt 覆写成直接返回空串，从根本上消除模态阻塞（新建项目/会话不再弹窗）。
  await cdp("Page.addScriptToEvaluateOnNewDocument", {
    source: "window.prompt = function(){ return ''; }; window.confirm = function(){ return true; };",
  }); say("  [t] prompt override injected");
  // headless 下 prompt() 会阻塞页面 JS：一律接受，否则新建项目/会话会永久卡住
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

  say("[2] 导航到 " + URL + "（首次加载）");
  await cdp("Page.navigate", { url: URL }); say("  [t] navigate#1 sent");
  await Promise.race([loaded, sleep(10000)]); say("  [t] loaded#1");
  const initialIds = await safeJs(`(async () => {
    try {
      const d = await (await fetch('/api/projects')).json();
      // 快照：{工作空间path: {name, sessions:[会话id]}}，收尾时据此还原现场
      const snap = {};
      for (const p of (d.projects || [])) {
        const s = await (await fetch('/api/sessions?project=' + encodeURIComponent(p.path))).json();
        snap[p.path] = { name: p.name, sessions: (s.sessions || []).map(x => x.id) };
      }
      return snap;
    } catch (e) { return {}; }
  })()`, {});
  say("  [t] initialIds=" + JSON.stringify(initialIds));
  await safeJs("localStorage.clear()", 0); say("  [t] localStorage cleared");
  await cdp("Page.navigate", { url: URL }); say("  [t] navigate#2 sent");
  await Promise.race([loaded, sleep(10000)]); say("  [t] loaded#2");

  let ready = false;
  for (let i = 0; i < 60; i++) {
    ready = await safeJs("!!document.getElementById('sendBtn') && !!document.getElementById('wsTree')", false);
    if (ready) break;
    await sleep(500);
  }
  check("页面加载完成（含侧栏）", ready, true);
  if (!ready) { ws.close(); edge.kill(); say("\n页面不可用，终止"); process.exit(1); }
  // 等待 loadTree（工作空间树 + 会话恢复 / 自动新建）自动跑完
  await sleep(2500);

  // 1) 控制台零错误
  check("控制台零错误", consoleErrors.length, 0);
  if (consoleErrors.length) consoleErrors.slice(0, 5).forEach((e) => say("    错误: " + e.slice(0, 120)));

  // 2) 树中列出工作空间（.ws-head 组头）
  const wsHeads = await safeJs("document.querySelectorAll('#wsTree .ws-head').length", 0);
  check("树中列出工作空间（.ws-head 组头）", wsHeads >= 1, true);

  // 3) 树中列出会话（.sess-item）
  const sessBefore = await safeJs("document.querySelectorAll('#wsTree .sess-item').length", 0);
  check("树中列出会话（.sess-item 有条目）", sessBefore >= 1, true);

  // 4) 点组头上的「＋」→ 会话数 +1
  await safeJs("document.querySelector('#wsTree .ws-add').click()", 0);
  await sleep(1500);
  const sessAfter = await safeJs("document.querySelectorAll('#wsTree .sess-item').length", 0);
  check("点组头「＋」后会话数 +1", sessAfter, sessBefore + 1);

  // 5) 点组头上的「⚙」→ 设置面板被填充（projName 非空）
  await safeJs("document.querySelector('#wsTree .ws-cfg').click()", 0);
  await sleep(400);
  const projNameVal = await safeJs("document.getElementById('projName').value", "");
  check("工作空间设置面板已填充（projName 非空）", projNameVal.length > 0, true);

  // 6) 改工作空间名称并保存 → 通过真实 /api/project 回环校验已落盘
  const newName = "冒烟改名_" + Date.now();
  await safeJs("document.getElementById('projName').value = " + JSON.stringify(newName), 0);
  await safeJs("document.getElementById('projSave').click()", 0);
  await sleep(800);
  // 用页面上下文调用同域 API 做回环校验（面板当前编辑的就是刚点 ⚙ 的那个工作空间）
  const saved = await safeJs(`(async () => {
    const wsPath = document.getElementById('wsPathText').title;
    if (!wsPath) return { found: false };
    const d = await (await fetch('/api/project?path=' + encodeURIComponent(wsPath))).json();
    return { found: !!d.project, name: (d.project || {}).name };
  })()`, {});
  check("工作空间名称已通过 API 落盘", saved.found && saved.name === newName, true);

  // 7) ➕ 工作空间（prompt 返回文件夹地址）→ 树中工作空间数 +1
  const extPath2 = path.join(os.tmpdir(), "dsone_ui_ws2_" + Date.now()).replace(/\\/g, "/");
  const headsBefore = await safeJs("document.querySelectorAll('#wsTree .ws-head').length", 0);
  await safeJs("window.prompt = function(){ return " + JSON.stringify(extPath2) + "; }", 0);
  await safeJs("document.getElementById('projNew').click()", 0);
  await safeJs("window.prompt = function(){ return ''; };", 0);
  await sleep(1500);
  const headsAfter = await safeJs("document.querySelectorAll('#wsTree .ws-head').length", 0);
  check("➕ 工作空间后树中组头数 +1", headsAfter, headsBefore + 1);

  // 8) 指定文件夹地址（设置面板输入 + 打开）→ 成为外部工作空间
  const extPath = path.join(os.tmpdir(), "dsone_ui_ws_" + Date.now()).replace(/\\/g, "/");
  await safeJs("document.getElementById('wsRootInput').value = " + JSON.stringify(extPath), 0);
  await safeJs("document.getElementById('wsOpen').click()", 0);
  await sleep(1500);
  const opened = await safeJs(`(async () => {
    const want = ${JSON.stringify(extPath)};
    const d = await (await fetch('/api/projects')).json();
    const p = (d.projects || []).find(x => x.external &&
      String(x.path).replace(/\\\\/g, '/').toLowerCase() === want.toLowerCase());
    return { has: !!p, path: p ? String(p.path).replace(/\\\\/g, '/') : '' };
  })()`, { has: false, path: "" });
  check("指定文件夹地址后成为外部工作空间", opened.has, true);
  check("外部工作空间路径与输入一致", opened.path, extPath);

  // 9) 面板显示当前工作空间的文件夹地址
  const pathText = await safeJs("document.getElementById('wsPathText').textContent", "");
  check("面板显示了工作空间文件夹地址", pathText.includes("dsone_ui_ws_"), true);

  // 收尾：还原现场——删除本测试新建的工作空间与工作空间里新建的会话，
  // 并把被改名的工作空间名恢复为测试前的名字（绝不误删用户已有数据）。
  const initSet = JSON.stringify(initialIds);
  await safeJs(`(async () => {
    const initial = ${initSet};
    const list = await (await fetch('/api/projects')).json();
    for (const p of (list.projects || [])) {
      const before = initial[p.path];
      if (!before) {   // 测试期间新建的工作空间 -> 整个删除
        await fetch('/api/project/delete', { method:'POST', headers:{'Content-Type':'application/json'},
          body: JSON.stringify({ path: p.path }) });
        continue;
      }
      if (p.name !== before.name) {   // 被改名 -> 恢复
        await fetch('/api/project/update', { method:'POST', headers:{'Content-Type':'application/json'},
          body: JSON.stringify({ path: p.path, name: before.name }) });
      }
      const s = await (await fetch('/api/sessions?project=' + encodeURIComponent(p.path))).json();
      for (const x of (s.sessions || [])) {
        if (before.sessions.includes(x.id)) continue;   // 测试前就有的会话保留
        await fetch('/api/session/delete', { method:'POST', headers:{'Content-Type':'application/json'},
          body: JSON.stringify({ project: p.path, id: x.id }) });
      }
    }
  })()`, 0);
  await sleep(500);
  // 外部工作空间被删时只移除了 .dsone，文件夹本体由本测试负责清掉
  try { fs.rmSync(extPath, { recursive: true, force: true }); } catch (e) { /* 已不存在 */ }
  try { fs.rmSync(extPath2, { recursive: true, force: true }); } catch (e) { /* 已不存在 */ }

  check("收尾后控制台仍零错误", consoleErrors.length, 0);

  ws.close();
  edge.kill();
  say("\n" + (fail ? ("有 " + fail + " 项失败") : "全部通过") + "（详细日志: " + LOG + "）");
  process.exit(fail ? 1 : 0);
}
main().catch((e) => { say("FATAL " + e.message); process.exit(1); });
