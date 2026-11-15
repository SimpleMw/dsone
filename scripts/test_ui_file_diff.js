// CDP 验证：文件改动红绿 diff 卡片的实时渲染与刷新回放。
// 纯前端模拟 SSE，不发真实模型请求、不写会话文件、不污染工作空间。
//
//   DSONE_UI_URL=http://127.0.0.1:8099 node scripts/test_ui_file_diff.js
const { execFile } = require("child_process");
const os = require("os");
const path = require("path");

const EDGE = "C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe";
const PROFILE = path.join(os.tmpdir(), "dsone_cdp_diff_" + Date.now());
const URL = process.env.DSONE_UI_URL || "http://127.0.0.1:8099";
const PORT = 9233;
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

let fail = 0;
const check = (name, got, want) => {
  const pass = got === want;
  if (!pass) fail++;
  console.log((pass ? "PASS  " : "FAIL  ") + name + " = " + got +
    (pass ? "" : "（期望 " + want + "）"));
};
const ok = (name, cond) => check(name, !!cond, true);

// 全局看门狗：CDP / Edge 卡住时不能让脚本永远挂着
const guard = setTimeout(() => {
  console.log("FAIL  全局超时（90s）");
  process.exit(1);
}, 90000);

const DIFF = `{
  type: 'file_diff', round: 2, call_ids: ['c1'],
  changes: [
    { path: 'app/demo.py', status: 'modified', added: 1, removed: 1,
      truncated: false, opaque: false, lines: [
        { t: 'hunk', o: null, n: null, s: '@@ -1,2 +1,2 @@' },
        { t: 'ctx', o: 1, n: 1, s: 'import os' },
        { t: 'del', o: 2, n: null, s: 'OLD = 1' },
        { t: 'add', o: null, n: 2, s: 'NEW = 2' }
      ] },
    { path: 'new.txt', status: 'added', added: 1, removed: 0,
      truncated: false, opaque: false, lines: [
        { t: 'add', o: null, n: 1, s: '<img src=x onerror=alert(1)>' }
      ] },
    { path: 'D:/project/新年好.txt', status: 'modified', added: 0, removed: 0,
      truncated: false, opaque: true, opaque_reason: 'budget', lines: [] }
  ]
}`;

const SETUP = `(() => {
  document.getElementById('log').innerHTML = '';
  const bubble = addAssistantMessage('占位', () => '占位',
    { id: 'sim-diff', role: 'assistant', content: '占位', include_in_context: true });
  handleChunk({ type: 'tool_call', name: 'run_bash', call_id: 'c1',
    command: "sed -i 's/a/b/' app/demo.py", command_kind: 'write',
    arguments: { command: "sed -i 's/a/b/' app/demo.py" } }, bubble, {});
  handleChunk(${DIFF}, bubble, {});
  return !!bubble;
})()`;

const INSPECT = `(() => {
  const col = document.querySelector('.msg.assistant .col');
  if (!col) return JSON.stringify({ err: 'no col' });
  const kids = [...col.children];
  const idx = (c) => kids.findIndex(e => e.classList && e.classList.contains(c));
  const wrap = col.querySelector('.diff-cards');
  const cards = wrap ? [...wrap.children].filter(e => e.classList.contains('diff-card')) : [];
  const first = cards[0];
  const del = first && first.querySelector('.diff-del');
  const add = first && first.querySelector('.diff-add');
  const src = cards[1] && cards[1].querySelector('.diff-src');
  const kind = col.querySelector('.tool-kind');
  return JSON.stringify({
    cards: cards.length,
    toolIdx: idx('tool-calls'), diffIdx: idx('diff-cards'), bubbleIdx: idx('bubble'),
    open: first ? first.open : false,
    path: first && first.querySelector('.diff-path') && first.querySelector('.diff-path').textContent,
    stat: first && first.querySelector('.diff-stat') && first.querySelector('.diff-stat').textContent,
    badge: first && first.querySelector('.diff-badge') && first.querySelector('.diff-badge').textContent,
    delText: del && del.querySelector('.diff-src').textContent,
    delOldNo: del && del.querySelectorAll('.diff-ln')[0].textContent,
    addText: add && add.querySelector('.diff-src').textContent,
    addNewNo: add && add.querySelectorAll('.diff-ln')[1].textContent,
    hunk: !!(first && first.querySelector('.diff-hunk')),
    xssText: src && src.textContent,
    xssHtmlSafe: src ? !/<img/i.test(src.innerHTML) : false,
    kindClass: kind && kind.className,
    kindText: kind && kind.textContent,
    addedCard: !!(cards[1] && cards[1].classList.contains('diff-added')),
    opaqueText: cards[2] && cards[2].querySelector('.diff-empty') &&
      cards[2].querySelector('.diff-empty').textContent,
  });
})()`;

const REPLAY = `(() => {
  document.getElementById('log').innerHTML = '';
  const bubble = addAssistantMessage('回放占位', () => '回放占位',
    { id: 'sim-replay', role: 'assistant', content: '回放占位', include_in_context: true });
  const col = bubble.parentElement;
  renderAgentTrace(col, {
    tools: [{ name: 'run_bash', command_kind: 'read', command: 'cat a.txt', ok: true }],
    diffs: [{ path: 'replay.py', status: 'deleted', added: 0, removed: 1,
      lines: [{ t: 'del', o: 1, n: null, s: 'gone' }] }]
  });
  const wrap = col.querySelector('.diff-cards');
  const kids = [...col.children];
  return JSON.stringify({
    cards: wrap ? wrap.querySelectorAll('.diff-card').length : 0,
    path: wrap && wrap.querySelector('.diff-path') && wrap.querySelector('.diff-path').textContent,
    badge: wrap && wrap.querySelector('.diff-badge') && wrap.querySelector('.diff-badge').textContent,
    kindText: col.querySelector('.tool-kind') && col.querySelector('.tool-kind').textContent,
    diffIdx: kids.findIndex(e => e.classList.contains('diff-cards')),
    bubbleIdx: kids.findIndex(e => e.classList.contains('bubble')),
  });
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
  console.log("[2] 导航到 " + URL);
  await cdp("Page.navigate", { url: URL });
  if (!await waitReady()) { console.log("FAIL  页面未加载"); ws.close(); edge.kill(); process.exit(1); }

  console.log("[3] 实时路径：tool_call（write 标签）→ file_diff");
  await safeJs(SETUP, false);
  let o = {};
  try { o = JSON.parse(await safeJs(INSPECT, "{}")); } catch (e) {}
  console.log("  DOM: " + JSON.stringify(o));
  check("渲染 3 张 diff 卡片", o.cards, 3);
  ok("卡片默认展开", o.open);
  check("显示文件路径", o.path, "app/demo.py");
  check("统计 +N −M", o.stat, "+1 −1");
  check("修改标记 M", o.badge, "M");
  check("删除行内容", o.delText, "OLD = 1");
  check("删除行旧行号", o.delOldNo, "2");
  check("新增行内容", o.addText, "NEW = 2");
  check("新增行新行号", o.addNewNo, "2");
  ok("显示 hunk 头", o.hunk);
  check("命令类型标签", o.kindText, "✏️ 修改");
  ok("标签是 write 样式", /kind-write/.test(o.kindClass || ""));
  ok("新增文件用 added 样式", o.addedCard);
  ok("DOM 顺序 tool-calls < diff-cards < bubble",
     o.toolIdx >= 0 && o.diffIdx > o.toolIdx && o.bubbleIdx > o.diffIdx);
  check("预算耗尽文案按原因细分", o.opaqueText,
    "本轮扫描文件较多、读盘预算用尽，未取到正文（文件确实发生了改动）");
  ok("不再笼统说成二进制或大文件", !/二进制|超过大小上限/.test(o.opaqueText || ""));

  console.log("[4] XSS：文件内容不得被当成 HTML 执行");
  check("尖括号按文本保留", o.xssText, "<img src=x onerror=alert(1)>");
  ok("未注入 img 元素", o.xssHtmlSafe);

  console.log("[5] 刷新回放：agent-history.json 的 diffs");
  let r = {};
  try { r = JSON.parse(await safeJs(REPLAY, "{}")); } catch (e) {}
  console.log("  回放: " + JSON.stringify(r));
  check("回放渲染 diff 卡片", r.cards, 1);
  check("回放路径", r.path, "replay.py");
  check("回放删除标记", r.badge, "D");
  check("回放工具类型标签", r.kindText, "📖 读取");
  ok("回放 diff 在气泡之前", r.diffIdx >= 0 && r.bubbleIdx > r.diffIdx);

  ws.close();
  edge.kill();
  clearTimeout(guard);
  console.log(`\n== 合计：FAIL ${fail} ==`);
  process.exit(fail ? 1 : 0);
}

main().catch((e) => { console.log("FAIL  脚本异常: " + e.message); process.exit(1); });
