// CDP 验证：词级 <mark> / 语法着色 / 「展开完整改动」按钮在真实浏览器里的行为。
// 不发模型请求、不写会话文件；只模拟一条 file_diff SSE 事件 + 一次 GET 路由。
//
//   DSONE_UI_URL=http://127.0.0.1:8099 node scripts/test_ui_diff_full.js
const { execFile } = require("child_process");
const os = require("os");
const path = require("path");

const EDGE = "C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe";
const PROFILE = path.join(os.tmpdir(), "dsone_cdp_diff_full_" + Date.now());
const UI_URL = process.env.DSONE_UI_URL || "http://127.0.0.1:8099";
const PORT = 9234;
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

let fail = 0;
const check = (name, got, want) => {
  const pass = got === want;
  if (!pass) fail++;
  console.log((pass ? "PASS  " : "FAIL  ") + name + " = " + got +
    (pass ? "" : "（期望 " + want + "）"));
};
const ok = (name, cond) => check(name, !!cond, true);
const guard = setTimeout(() => {
  console.log("FAIL  全局超时（90s）");
  process.exit(1);
}, 90000);

const SETUP = `(() => {
  document.getElementById('log').innerHTML = '';
  const bubble = addAssistantMessage('占位', () => '占位',
    { id: 'sim-diff-full', role: 'assistant', content: '占位', include_in_context: true });
  handleChunk({
    type: 'file_diff', round: 1, call_ids: ['c1'],
    changes: [
      { path: 'demo.py', status: 'modified', added: 1, removed: 1,
        truncated: false, opaque: false, lines: [
          { t: 'del', o: 2, n: null, s: 'return 1  # old' },
          { t: 'add', o: null, n: 2, s: 'return 2  # new' }
        ] },
      { path: 'big1.py', status: 'modified', added: 200, removed: 200,
        truncated: true, opaque: false,
        full_key: 'fd_000000000000000000000000',
        lines: [{ t: 'add', o: null, n: 1, s: 'first line' }] },
      { path: 'big2.py', status: 'modified', added: 200, removed: 200,
        truncated: true, opaque: false,
        full_key: 'fd_111111111111111111111111',
        lines: [{ t: 'add', o: null, n: 1, s: 'first line' }] },
      { path: 'legacy.py', status: 'modified', added: 200, removed: 200,
        truncated: true, opaque: false,
        lines: [{ t: 'add', o: null, n: 1, s: 'first line' }] }
    ]
  }, bubble, {});
  return true;
})()`;

const INSPECT = `(() => {
  const cards = [...document.querySelectorAll('.diff-card')];
  const first = cards[0];
  const mark = first && first.querySelector('mark.diff-add-mark');
  const kw = first && first.querySelector('.tok-kw');
  const com = first && first.querySelector('.tok-com');
  const delMark = first && first.querySelector('mark.diff-del-mark');
  return JSON.stringify({
    cards: cards.length,
    addMark: !!mark,
    addMarkText: mark && mark.textContent,
    markInsideTokNum: mark ? !!mark.querySelector('.tok-num') : false,
    delMark: !!delMark,
    kwText: kw && kw.textContent,
    kwColor: kw && getComputedStyle(kw).color,
    comText: com && com.textContent,
    markBg: mark && getComputedStyle(mark).backgroundColor,
    more1: !!(cards[1] && cards[1].querySelector('.diff-more')),
    more2: !!(cards[2] && cards[2].querySelector('.diff-more')),
    moreLegacy: !!(cards[3] && cards[3].querySelector('.diff-more')),
    srcIntact: first && first.querySelector('.diff-add .diff-src').textContent
  });
})()`;

// 真实点击 → 走真实 GET /api/file_diff/full?key=...（假 key 应得到 expired）
const CLICK_EXPIRED = `(async () => {
  const cards = [...document.querySelectorAll('.diff-card')];
  const btn = cards[1].querySelector('.diff-more');
  btn.click();
  await new Promise(r => setTimeout(r, 900));
  return JSON.stringify({ text: btn.textContent, disabled: btn.disabled });
})()`;

// 成功路径：stub fetch，验证完整行替换首屏正文、按钮移除
const CLICK_SUCCESS = `(async () => {
  window.fetch = async () => ({ json: async () => ({ ok: true, truncated: false,
    lines: [{ t: 'add', o: null, n: 99, s: 'FULL LINE 99' }] }) });
  const cards = [...document.querySelectorAll('.diff-card')];
  const btn = cards[2].querySelector('.diff-more');
  btn.click();
  await new Promise(r => setTimeout(r, 300));
  const body = cards[2].querySelector('.diff-body');
  return JSON.stringify({ text: body.textContent, btnRemoved: !btn.isConnected });
})()`;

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
  await Promise.race([
    new Promise((res, rej) => { ws.onopen = res; ws.onerror = rej; }),
    new Promise((_, rej) => setTimeout(() => rej(new Error("WebSocket 连接超时")), 10000)),
  ]);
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
  const cdp = (method, params) => Promise.race([
    new Promise((resolve, reject) => {
      const id = ++msgId;
      pending.set(id, { resolve, reject });
      ws.send(JSON.stringify({ id, method, params: params || {} }));
    }),
    new Promise((_, reject) => setTimeout(() => reject(new Error(method + " 超时")), 15000)),
  ]);
  const evalJs = async (expr) => {
    const r = await cdp("Runtime.evaluate",
      { expression: expr, returnByValue: true, awaitPromise: true });
    if (r.exceptionDetails) throw new Error("JS 异常: " + r.exceptionDetails.text);
    return r.result.value;
  };
  const safeJs = async (expr, def) => {
    try { const v = await evalJs(expr); return v === undefined ? def : v; }
    catch (e) { console.log("    (evalJs 失败: " + e.message.slice(0, 200) + ")"); return def; }
  };
  const waitReady = async () => {
    for (let i = 0; i < 60; i++) {
      if (await safeJs("!!document.getElementById('sendBtn') && !!document.getElementById('log')", false)) {
        await sleep(500);
        return true;
      }
      await sleep(500);
    }
    return false;
  };

  await cdp("Page.enable");
  await cdp("Runtime.enable");
  console.log("[2] 导航到 " + UI_URL);
  await cdp("Page.navigate", { url: UI_URL });
  if (!await waitReady()) { console.log("FAIL  页面未加载"); ws.close(); edge.kill(); process.exit(1); }

  console.log("[3] 词级高亮 + 语法着色 + 展开按钮");
  await safeJs(SETUP, false);
  let o = {};
  try { o = JSON.parse(await safeJs(INSPECT, "{}")); } catch (e) {}
  console.log("  DOM: " + JSON.stringify(o));
  check("渲染 4 张卡片", o.cards, 4);
  ok("add 行有词级 mark", o.addMark);
  check("只高亮变化的 token", o.addMarkText, "2");
  ok("mark 内含着色 span（未切断 token）", o.markInsideTokNum);
  ok("del 行也有词级 mark", o.delMark);
  check("关键字着色", o.kwText, "return");
  ok("注释着色", /#/.test(o.comText || ""));
  ok("语法颜色已生效", /rgb\(/.test(o.kwColor || ""));
  ok("mark 背景色已生效", /rgb\(/.test(o.markBg || ""));
  check("正文文本未被着色破坏", o.srcIntact, "return 2  # new");
  ok("截断卡片有展开按钮", o.more1 && o.more2);
  check("旧记录（无 full_key）不给无效按钮", o.moreLegacy, false);

  console.log("[4] 点击展开：真实 GET 路由 + 过期提示");
  let e = {};
  try { e = JSON.parse(await safeJs(CLICK_EXPIRED, "{}")); } catch (err) {}
  console.log("  按钮: " + JSON.stringify(e));
  ok("过期按钮文案明确", /已过期/.test(e.text || ""));
  ok("过期按钮不可再点", e.disabled);

  console.log("[5] 点击展开：完整行替换首屏正文");
  let s = {};
  try { s = JSON.parse(await safeJs(CLICK_SUCCESS, "{}")); } catch (err) {}
  console.log("  正文: " + JSON.stringify(s));
  ok("完整行已渲染", /FULL LINE 99/.test(s.text || ""));
  ok("展开后按钮移除", s.btnRemoved);
  ok("展开后带提示", /已展开完整改动/.test(s.text || ""));

  ws.close();
  edge.kill();
  clearTimeout(guard);
  console.log(`\n== 合计：FAIL ${fail} ==`);
  process.exit(fail ? 1 : 0);
}

main().catch((e) => { console.log("FAIL  脚本异常: " + e.message); process.exit(1); });
