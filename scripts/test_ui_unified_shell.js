// CDP 端到端验证：单一 shell 收敛后的「Agent 工具 / 提示词」设置面板
//   1) 命令执行卡只留启动期平台状态，不再有手工路径框 / 自动探测 / 发现环境
//   2) 代码执行卡保留运行时列表与「根据地址发现运行时」
//   3) 工具卡片标题只显示工具名：run_bash / python / java，不附加环境徽标
//   4) 提示词面板 6 张卡（含网页抓取指南），全程无 JS 运行时异常
//   5) 网页抓取卡：标题 / 测试抓取按钮 / 证书校验开关
// 注意：本脚本**不点保存**，不改 config.json；发现按钮只做只读交互验证。
//   env -u HTTP_PROXY -u HTTPS_PROXY node scripts/test_ui_unified_shell.js
const { execFile } = require("child_process");
const fs = require("fs");
const os = require("os");
const path = require("path");

const LOG = path.join(os.tmpdir(), "dsone_ui_unified_shell_out.txt");
fs.writeFileSync(LOG, "");
const say = (s) => { console.log(s); fs.appendFileSync(LOG, s + "\n"); };
const EDGE = "C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe";
const PROFILE = path.join(os.tmpdir(), "dsone_cdp_shell_" + Date.now());
const UI_URL = process.env.DSONE_UI_URL || "http://127.0.0.1:8080";
const PORT = 9228;
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const watchdog = setTimeout(() => { say("FAIL  全局超时（90s）"); process.exit(1); }, 90000);
watchdog.ref();

let fail = 0;
const check = (name, got, want) => {
  const ok = JSON.stringify(got) === JSON.stringify(want);
  if (!ok) fail++;
  say((ok ? "PASS" : "FAIL") + "  " + name + " = " + JSON.stringify(got)
      + (ok ? "" : "（期望 " + JSON.stringify(want) + "）"));
};
const BASH = '#grp-tools .tool-cfg-card[data-tool-key="bash"]';
const CODE = '#grp-tools .tool-cfg-card[data-tool-key="code"]';
const WEBFETCH = '#grp-tools .tool-cfg-card[data-tool-key="webfetch"]';

async function main() {
  say("[1] 启动 Edge headless → " + UI_URL);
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
  if (!target) { say("FAIL  CDP 目标未就绪"); process.exit(1); }

  const ws = new WebSocket(target.webSocketDebuggerUrl);
  await Promise.race([
    new Promise((res, rej) => { ws.onopen = res; ws.onerror = rej; }),
    new Promise((_, rej) => setTimeout(() => rej(new Error("CDP WebSocket 超时")), 10000)),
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
  await cdp("Page.navigate", { url: UI_URL });
  for (let i = 0; i < 30; i++) {
    const ready = await evalJs("typeof openSettings === 'function' && !!document.getElementById('grp-tools')")
      .catch(() => false);
    if (ready) break;
    await sleep(300);
  }

  say("[2] 打开设置 → Agent 工具面板");
  await evalJs("openSettings('tools'); true");
  await sleep(700);
  check("工具卡数量", await evalJs("document.querySelectorAll('#grp-tools .tool-cfg-card').length"), 5);
  check("网页抓取卡存在", await evalJs(
    `!!document.querySelector('${WEBFETCH}')`), true);
  check("网页抓取卡标题", await evalJs(
    `document.querySelector('${WEBFETCH} .tool-cfg-name').textContent`), "网页抓取");
  check("测试抓取按钮存在", await evalJs(
    `Array.from(document.querySelectorAll('${WEBFETCH} button')).some(b=>b.textContent.includes('测试抓取'))`), true);
  check("证书校验开关可配置", await evalJs(
    `!!document.querySelector('${WEBFETCH} .tool-param[data-field="verify_ssl"] input[type="checkbox"]')`), true);
  check("命令执行卡标题不含附加内容", await evalJs(
    `document.querySelector('${BASH} .tool-cfg-name').textContent`), "命令执行");
  check("代码执行卡存在", await evalJs(
    "Array.from(document.querySelectorAll('#grp-tools .tool-cfg-name')).some(n=>n.textContent.includes('代码执行（运行时）'))"), true);
  check("启动期平台状态展示", await evalJs(
    "!!document.querySelector('#grp-tools .tool-platform-note')"), true);
  check("平台状态含统一 shell", await evalJs(
    "document.querySelector('#grp-tools .tool-platform-note').textContent.includes('统一 shell')"), true);

  // 三个内部桥接路径不再渲染成输入框；「自动探测」状态与「发现环境」按钮一并移除。
  check("命令执行卡无手工路径输入框", await evalJs(
    `document.querySelectorAll('${BASH} .tool-param[data-field="bash_path"], ${BASH} .tool-param[data-field="powershell_path"], ${BASH} .tool-param[data-field="python_path"]').length`), 0);
  check("命令执行卡无自动探测状态", await evalJs(
    `document.querySelector('${BASH}').textContent.includes('自动探测')`), false);
  check("命令执行卡无发现环境入口", await evalJs(
    `document.querySelector('${BASH}').textContent.includes('发现环境')`), false);
  check("运行时发现入口保留在代码执行卡", await evalJs(
    `document.querySelector('${CODE}').textContent.includes('根据地址发现运行时')`), true);
  check("运行时行不用 textarea", await evalJs(
    "document.querySelectorAll('#grp-tools .tool-runtime-row textarea').length"), 0);
  const rtRows = await evalJs("document.querySelectorAll('#grp-tools .tool-runtime-row').length");
  check("运行时注册表至少两行", rtRows >= 2, true);

  say("[3] 工具卡片标题只显示工具名");
  check("run_code 标题显示 python", await evalJs("execToolTitle('run_code','python')"), "◇ python");
  check("run_code 标题显示 java", await evalJs("execToolTitle('run_code','java')"), "◇ java");
  check("run_code 无 runtime 时回落", await evalJs("execToolTitle('run_code','')"), "◇ run_code");
  check("run_bash 标题只显示工具名", await evalJs("execToolTitle('run_bash','')"), "⌸ run_bash");
  const rendered = await evalJs(`(()=>{
    const mk = (obj) => {
      const root = document.createElement('div');
      root.className = 'col';
      document.body.appendChild(root);
      addToolCallCardIn(root, obj);
      const s = root.querySelector('.tool-card .tool-summary');
      const out = {
        title: s.querySelector('.tool-name').textContent,
        envBadge: s.querySelectorAll('.tool-env-badge').length,
        kindBadge: s.querySelectorAll('.tool-kind').length,
      };
      root.remove();
      return out;
    };
    return {
      code: mk({name:'run_code', call_id:'t-code', command:'print(1)', command_kind:'exec',
                arguments:{runtime:'python', code:'print(1)'}}),
      bash: mk({name:'run_bash', call_id:'t-bash', command:'ls', command_kind:'read',
                arguments:{command:'ls'}}),
    };
  })()`);
  check("run_code 卡片标题 = ◇ python", rendered.code.title, "◇ python");
  check("run_code 卡片无环境徽标", rendered.code.envBadge, 0);
  check("run_code 卡片不重复挂代码徽标", rendered.code.kindBadge, 0);
  check("run_bash 卡片标题 = ⌸ run_bash", rendered.bash.title, "⌸ run_bash");
  check("run_bash 卡片无环境徽标", rendered.bash.envBadge, 0);

  say("[4] 运行时发现按钮（只读，不保存）");
  const pyPath = await evalJs(
    "(async()=>{const r=await fetch('/api/config');const d=await r.json();return ((d.tools||{}).bash||{}).python_path||''})()");
  check("服务端仍返回 python_path", !!pyPath, true);
  await evalJs(`(()=>{const i=document.querySelector('${CODE} .tool-env-discover-row .tool-param-text');i.value=${JSON.stringify(pyPath)};return true})()`);
  await evalJs(`document.querySelector('${CODE} .tool-env-discover-row .btn').click(); true`);
  await sleep(1200);
  const discText = await evalJs(`document.querySelector('${CODE} .tool-env-discover-out').textContent`);
  check("发现接口有返回", /Python|已追加|已在列表|未发现/.test(discText), true);
  const savedRows = await evalJs(
    "(async()=>{const r=await fetch('/api/config');const d=await r.json();return ((d.tools||{}).code||{}).runtimes||[]})()");
  check("未点保存不写盘", savedRows.length, rtRows);

  say("[5] 提示词面板 / JS 异常");
  await evalJs("switchSettingsPane('prompts'); true");
  await sleep(600);
  check("提示词卡六张", await evalJs("document.querySelectorAll('#grp-prompts .prompt-cfg-card').length"), 6);
  check("含代码执行使用指南", await evalJs(
    "document.querySelector('#grp-prompts').textContent.includes('代码执行使用指南')"), true);
  check("无 JS 运行时异常", errors.length, 0);
  if (errors.length) errors.slice(0, 5).forEach((e) => say("    " + e));

  clearTimeout(watchdog);
  try { ws.close(); } catch (e) {}
  try { process.kill(edge.pid); } catch (e) {}
  say(fail === 0 ? "\n✅ 单一 shell 面板 UI 全部通过" : `\n❌ 失败 ${fail} 项`);
  process.exit(fail === 0 ? 0 : 1);
}

main().catch((e) => { say("测试异常：" + (e && e.stack ? e.stack.slice(0, 500) : e)); process.exit(1); });
