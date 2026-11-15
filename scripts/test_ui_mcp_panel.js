// CDP 端到端验证：设置弹框新增的「MCP 服务器」面板
//   1) 新 tab / pane 能被 switchSettingsPane 正确切换（tab 绑定是 data-pane 驱动的）
//   2) 全局设置卡 + 市面通用 mcpServers JSON 编辑卡渲染
//   3) 粘贴标准 JSON → 解析并填入表单 → 生成服务器卡片
//   4) 「＋ 添加服务器」生成服务器卡，字段随 transport 切换
//   5) 提示词面板不再列出已停用的 mcp_tool_prompt；全程无 JS 运行时异常
// 纯前端冒烟：不点「保存配置」，不会写 config.json、不会启动 MCP 进程。
//   DSONE_UI_URL=http://127.0.0.1:8099 node scripts/test_ui_mcp_panel.js
const { execFile } = require("child_process");
const fs = require("fs");
const os = require("os");
const path = require("path");

const LOG = path.join(os.tmpdir(), "dsone_ui_mcp_panel_out.txt");
fs.writeFileSync(LOG, "");
const say = (s) => { console.log(s); fs.appendFileSync(LOG, s + "\n"); };

const EDGE = "C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe";
const PROFILE = path.join(os.tmpdir(), "dsone_cdp_mcp_" + Date.now());
const URL = process.env.DSONE_UI_URL || "http://127.0.0.1:8080";
const PORT = 9227;
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// 全局看门狗：CDP / Edge 任一环节卡死都要带日志退出，不能静默挂住
const watchdog = setTimeout(() => { say("FAIL  全局超时（90s）"); process.exit(1); }, 90000);
watchdog.ref();

let fail = 0;
const check = (name, got, want) => {
  const ok = JSON.stringify(got) === JSON.stringify(want);
  if (!ok) fail++;
  say((ok ? "PASS" : "FAIL") + "  " + name + " = " + JSON.stringify(got)
      + (ok ? "" : "（期望 " + JSON.stringify(want) + "）"));
};

async function main() {
  say("[1] 启动 Edge headless → " + URL);
  const edge = execFile(EDGE, [
    "--headless=new", "--remote-debugging-port=" + PORT,
    "--user-data-dir=" + PROFILE, "--no-first-run", "--no-default-browser-check",
    "--no-proxy-server", "--disable-gpu", "about:blank",
  ], (err) => { if (err) say("    Edge 退出：" + err.message.slice(0, 120)); });
  edge.unref();

  let target = null;
  for (let i = 0; i < 30 && !target; i++) {
    try {
      const r = await fetch("http://127.0.0.1:" + PORT + "/json/list");
      target = (await r.json()).find((t) => t.type === "page");
    } catch (e) { /* 端口未起 */ }
    if (!target) await sleep(400);
  }
  if (!target) { say("FAIL  CDP 目标未就绪（Edge 未启动）"); process.exit(1); }

  const ws = new WebSocket(target.webSocketDebuggerUrl);
  await Promise.race([
    new Promise((res, rej) => { ws.onopen = res; ws.onerror = rej; }),
    new Promise((_, rej) => setTimeout(() => rej(new Error("CDP WebSocket 连接超时")), 10000)),
  ]);

  let msgId = 0;
  const pending = new Map();
  const errors = [];
  ws.onmessage = (ev) => {
    const m = JSON.parse(ev.data);
    if (m.id && pending.has(m.id)) {
      const { resolve, reject } = pending.get(m.id);
      pending.delete(m.id);
      m.error ? reject(new Error(JSON.stringify(m.error))) : resolve(m.result);
    } else if (m.method === "Runtime.exceptionThrown") {
      errors.push(m.params.exceptionDetails.text);
    } else if (m.method === "Runtime.consoleAPICalled" && m.params.type === "error") {
      errors.push((m.params.args || []).map((a) => a.value || a.description || "").join(" "));
    }
  };
  const cdp = (method, params) => Promise.race([
    new Promise((resolve, reject) => {
      const id = ++msgId;
      pending.set(id, { resolve, reject });
      ws.send(JSON.stringify({ id, method, params: params || {} }));
    }),
    new Promise((_, reject) => setTimeout(() => reject(new Error("CDP 超时: " + method)), 12000)),
  ]);
  const evalJs = async (expr) => {
    const r = await cdp("Runtime.evaluate",
                        { expression: expr, returnByValue: true, awaitPromise: true });
    if (r.exceptionDetails) throw new Error("JS 异常: " + r.exceptionDetails.text);
    return r.result.value;
  };

  await cdp("Page.enable");
  await cdp("Runtime.enable");
  await cdp("Page.navigate", { url: URL });
  for (let i = 0; i < 30; i++) {
    const ready = await evalJs("typeof loadMcpServers === 'function' && !!document.getElementById('grp-mcp')")
      .catch(() => false);
    if (ready) break;
    await sleep(300);
  }

  say("[2] 打开设置 → 切到 MCP 服务器");
  await evalJs("openSettings('mcp'); true");
  await sleep(500);
  check("MCP tab 存在", await evalJs("!!document.querySelector('.settings-tab[data-pane=\"mcp\"]')"), true);
  check("MCP pane 激活", await evalJs("document.getElementById('pane-mcp').classList.contains('active')"), true);
  check("其它 pane 未激活", await evalJs("document.getElementById('pane-tools').classList.contains('active')"), false);
  check("全局设置卡已渲染", await evalJs("!!document.getElementById('mcpGlobalCard')"), true);
  check("服务端总开关存在", await evalJs("!!document.querySelector('#mcpGlobalCard [data-mcp-global=\"enabled\"]')"), true);
  check("本会话开关存在", await evalJs("document.querySelectorAll('#mcpGlobalCard .cfg-card-chip').length"), 2);
  check("保存 / 刷新按钮", await evalJs("document.querySelectorAll('#mcpGlobalCard .tool-cfg-head button').length"), 2);

  say("[3] 市面通用 mcpServers JSON 编辑卡");
  check("JSON 卡已渲染", await evalJs("!!document.querySelector('.mcp-json-card')"), true);
  check("JSON 默认展开", await evalJs("document.querySelector('.mcp-json-card').classList.contains('expanded')"), true);
  check("文本域含 mcpServers", await evalJs("document.querySelector('.mcp-json-area').value.includes('mcpServers')"), true);
  check("四个操作按钮", await evalJs("document.querySelectorAll('.mcp-json-card .mcp-actions button').length"), 4);

  const market = JSON.stringify({ mcpServers: {
    filesystem: { command: "npx", args: ["-y", "pkg"], env: { TOKEN: "x" }, alwaysAllow: ["read"] },
    remote: { type: "sse", url: "https://example.com/sse", disabled: true },
  } });
  await evalJs(`(()=>{const a=document.querySelector('.mcp-json-area');a.value=${JSON.stringify(market)};a.dispatchEvent(new Event('input',{bubbles:true}));return true})()`);
  await evalJs("Array.from(document.querySelectorAll('.mcp-json-card .mcp-actions button')).find(b=>b.textContent.includes('解析并填入表单')).click(); true");
  await sleep(700);
  check("粘贴 JSON 解析成 2 张卡", await evalJs("document.querySelectorAll('.mcp-server-card').length"), 2);
  check("生成卡含 stdio 服务器", await evalJs("document.body.textContent.includes('filesystem')"), true);
  check("未知字段解析不报错", errors.length, 0);

  say("[4] 添加服务器 → 切换传输方式");
  await evalJs("Array.from(document.querySelectorAll('.mcp-actions .btn')).find(b=>b.textContent.includes('添加服务器')).click(); true");
  await sleep(300);
  check("卡片数变为 3", await evalJs("document.querySelectorAll('.mcp-server-card').length"), 3);
  // 只看新添加的第 3 张卡（前两张是粘贴 JSON 解析出来的 stdio / sse 服务器）
  const C = '.mcp-server-card[data-index="2"]';
  check("新卡默认展开", await evalJs(`document.querySelector('${C}').classList.contains('expanded')`), true);
  check("新卡 stdio 显示 command", await evalJs(`!!document.querySelector('${C} [data-mcp-field="command"]')`), true);
  check("新卡 stdio 不显示 url", await evalJs(`!!document.querySelector('${C} [data-mcp-field="url"]')`), false);
  check("args 多行输入", await evalJs(`document.querySelector('${C} [data-mcp-field="args"]').tagName`), "TEXTAREA");

  await evalJs(`(()=>{const s=document.querySelector('${C} [data-mcp-field="transport"]');s.value='http';s.dispatchEvent(new Event('change',{bubbles:true}));return true})()`);
  await sleep(300);
  check("新卡 http 显示 url", await evalJs(`!!document.querySelector('${C} [data-mcp-field="url"]')`), true);
  check("新卡 http 隐藏 command", await evalJs(`!!document.querySelector('${C} [data-mcp-field="command"]')`), false);
  check("新卡 http 显示 headers", await evalJs(`!!document.querySelector('${C} [data-mcp-field="headers"]')`), true);

  say("[5] 提示词面板 / 无运行时异常");
  await evalJs("switchSettingsPane('prompts'); true");
  await sleep(400);
  check("停用的 MCP 提示词卡已删除", await evalJs("Array.from(document.querySelectorAll('.prompt-cfg-card')).every(n=>!n.textContent.includes('MCP'))"), true);
  check("无 JS 运行时异常", errors.length, 0);
  if (errors.length) errors.slice(0, 5).forEach((e) => say("    " + e));

  clearTimeout(watchdog);
  try { ws.close(); } catch (e) {}
  try { process.kill(edge.pid); } catch (e) {}
  say(fail === 0 ? "\n✅ MCP 面板 UI 全部通过" : `\n❌ 失败 ${fail} 项`);
  process.exit(fail === 0 ? 0 : 1);
}

main().catch((e) => { say("测试异常：" + (e && e.stack ? e.stack.slice(0, 500) : e)); process.exit(1); });
