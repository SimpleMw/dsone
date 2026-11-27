// CDP 冒烟：设置弹框新增的「Skills」面板（纯前端，不写任何技能文件）
//   1) tab / pane 切换与刷新钩子
//   2) 全局卡（服务端 / 本会话双保险、两个 .dsone 作用域路径）
//   3) 安装卡三种来源切换 + 载入模板
//   4) 技能卡片：查看编辑（mock 接口）、启停（mock 接口）、提示词卡
//   5) 全程无 JS 运行时异常
// 页面内 fetch 被 mock 成假 /api/skills* 响应，不触碰 config.json 与 ~/.dsone。
//   DSONE_UI_URL=http://127.0.0.1:8099 node scripts/test_ui_skills_panel.js
const { execFile } = require("child_process");
const fs = require("fs");
const os = require("os");
const path = require("path");

const LOG = path.join(os.tmpdir(), "dsone_ui_skills_panel_out.txt");
fs.writeFileSync(LOG, "");
const say = (s) => { console.log(s); fs.appendFileSync(LOG, s + "\n"); };

const EDGE = "C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe";
const PROFILE = path.join(os.tmpdir(), "dsone_cdp_skills_" + Date.now());
const URL = process.env.DSONE_UI_URL || "http://127.0.0.1:4466";
const PORT = 9229;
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

const FAKE = {
  ok: true,
  config: { enabled: true, include_global: true, max_content_chars: 20000 },
  roots: [
    { scope: "global", path: "C:/fake-home/.dsone/skills" },
    { scope: "workspace", path: "C:/fake-ws/.dsone/skills" },
  ],
  skills: [
    { name: "pdf-report", description: "生成结构化 PDF 报告", scope: "global",
      enabled: true, dir: "C:/fake-home/.dsone/skills/pdf-report",
      path: "C:/fake-home/.dsone/skills/pdf-report/SKILL.md",
      files: ["references/style.md"], size: 320, error: "" },
    { name: "alpha", description: "另一项技能", scope: "workspace",
      enabled: false, dir: "C:/fake-ws/.dsone/skills/alpha",
      path: "C:/fake-ws/.dsone/skills/alpha/SKILL.md",
      files: [], size: 88, error: "" },
  ],
  enabled_count: 1,
};

async function main() {
  say("[1] 启动 Edge headless → " + URL);
  const edge = execFile(EDGE, [
    "--headless=new", "--remote-debugging-port=" + PORT,
    "--user-data-dir=" + PROFILE, "--no-first-run", "--no-default-browser-check",
    "--no-proxy-server", "--disable-gpu", "about:blank",
  ], { stdio: "ignore", windowsHide: true, maxBuffer: 4 * 1024 * 1024 },
  (err) => { if (err) say("    Edge 退出：" + err.message.slice(0, 160)); });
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
    const ready = await evalJs("typeof loadSkills === 'function' && !!document.getElementById('grp-skills')")
      .catch(() => false);
    if (ready) break;
    await sleep(300);
  }
  check("loadSkills 已加载", await evalJs("typeof loadSkills"), "function");

  // mock 掉 /api/skills*，杜绝测试污染真实 .dsone/skills 与 config.json
  await evalJs(`(()=>{
    window.__realFetch = window.fetch.bind(window);
    window.__fake = ${JSON.stringify(FAKE)};
    window.fetch = async (url, opt) => {
      if (typeof url === 'string' && url.indexOf('/api/skills') === 0) {
        let body = window.__fake;
        if ((opt && opt.method === 'POST') && url.indexOf('/content') >= 0) {
          body = { ok: true, name: 'pdf-report', file: 'SKILL.md',
                   content: '---\\nname: pdf-report\\ndescription: 生成结构化 PDF 报告\\n---\\n# 正文' };
        } else if ((opt && opt.method === 'POST') && url.indexOf('/toggle') >= 0) {
          const s = window.__fake.skills.find(x => x.name === 'alpha');
          s.enabled = true;
          window.__fake.enabled_count = 2;
          body = window.__fake;
        }
        return { ok: true, json: async () => body };
      }
      return window.__realFetch(url, opt);
    };
    return true;
  })()`);

  say("[2] 打开设置 → 切到 Skills");
  await evalJs("openSettings('skills'); true");
  await sleep(600);
  check("Skills tab 存在", await evalJs("!!document.querySelector('.settings-tab[data-pane=\"skills\"]')"), true);
  check("Skills pane 激活", await evalJs("document.getElementById('pane-skills').classList.contains('active')"), true);
  check("其它 pane 未激活", await evalJs("document.getElementById('pane-mcp').classList.contains('active')"), false);
  check("加载中占位已移除", await evalJs("!!document.getElementById('skillsHint')"), false);

  say("[3] 全局设置卡");
  check("全局卡已渲染", await evalJs("!!document.getElementById('skillsGlobalCard')"), true);
  check("三个状态徽标", await evalJs("document.querySelectorAll('#skillsGlobalCard .cfg-card-chip').length"), 3);
  check("服务端总开关存在", await evalJs("!!document.querySelector('#skillsGlobalCard [data-skill-global=\"enabled\"]')"), true);
  check("本会话开关存在", await evalJs("document.querySelectorAll('#skillsGlobalCard input[type=checkbox]').length >= 3"), true);
  check("全局合并开关存在", await evalJs("!!document.querySelector('#skillsGlobalCard [data-skill-global=\"include_global\"]')"), true);
  check("两个 .dsone 路径提示", await evalJs("document.querySelectorAll('#skillsGlobalCard .skill-root-hint').length"), 2);
  check("路径指向 .dsone/skills", await evalJs("document.querySelector('#skillsGlobalCard .skill-root-hint').textContent.includes('.dsone')"), true);

  say("[4] 安装卡：三种来源与模板");
  check("安装卡已渲染", await evalJs("!!document.querySelector('.skill-install-card')"), true);
  check("来源下拉 3 项", await evalJs("document.querySelector('[data-skill-install=\"mode\"]').options.length"), 3);
  check("目标下拉 2 项", await evalJs("document.querySelector('[data-skill-install=\"target\"]').options.length"), 2);
  check("默认 text 显示文本域", await evalJs("getComputedStyle(document.querySelector('.skill-md-area').parentElement).display !== 'none'"), true);
  check("默认 zip 文件框隐藏", await evalJs("getComputedStyle(document.querySelector('input[type=file]').parentElement).display"), "none");

  await evalJs(`(()=>{const s=document.querySelector('[data-skill-install="mode"]');s.value='zip';s.dispatchEvent(new Event('change',{bubbles:true}));return true})()`);
  await sleep(200);
  check("切 zip 显示文件框", await evalJs("getComputedStyle(document.querySelector('input[type=file]').parentElement).display !== 'none'"), true);
  check("切 zip 隐藏文本域", await evalJs("getComputedStyle(document.querySelector('.skill-md-area').parentElement).display"), "none");
  await evalJs(`(()=>{const s=document.querySelector('[data-skill-install="mode"]');s.value='directory';s.dispatchEvent(new Event('change',{bubbles:true}));return true})()`);
  await sleep(200);
  check("切目录显示路径输入", await evalJs("getComputedStyle(document.querySelector('[data-skill-install=\"src_dir\"]').parentElement).display !== 'none'"), true);
  await evalJs(`(()=>{const s=document.querySelector('[data-skill-install="mode"]');s.value='text';s.dispatchEvent(new Event('change',{bubbles:true}));return true})()`);
  await evalJs("Array.from(document.querySelectorAll('.skill-install-card .skill-actions button')).find(b=>b.textContent.includes('载入模板')).click(); true");
  await sleep(100);
  check("载入模板填入 frontmatter", await evalJs("document.querySelector('[data-skill-install=\"content\"]').value.includes('name: my-skill')"), true);

  say("[5] 技能卡片与交互（mock 接口）");
  check("两张技能卡", await evalJs("document.querySelectorAll('.skill-card').length"), 2);
  check("技能名展示", await evalJs("document.querySelector('.skill-card .tool-cfg-name').textContent.includes('📚')"), true);
  check("作用域徽标", await evalJs("document.querySelector('.skill-card .cfg-card-chip').textContent"), "全局");
  check("每卡 3 个操作按钮", await evalJs("document.querySelectorAll('.skill-card .tool-cfg-head button').length"), 6);
  check("附件清单展示", await evalJs("document.querySelectorAll('.skill-card .skill-files-box code').length"), 1);

  await evalJs("document.querySelector('.skill-card .tool-cfg-head button').click(); true");
  await sleep(400);
  check("查看 / 编辑展开编辑器", await evalJs("getComputedStyle(document.querySelector('.skill-card .skill-editor')).display !== 'none'"), true);
  check("编辑器载入 SKILL.md", await evalJs("document.querySelector('.skill-card .skill-editor').value.includes('description:')"), true);
  check("保存修改按钮出现", await evalJs("Array.from(document.querySelectorAll('.skill-card .btn.primary')).some(b=>getComputedStyle(b).display!=='none')"), true);

  const second = "document.querySelectorAll('.skill-card')[1]";
  await evalJs(`${second}.querySelectorAll('.tool-cfg-head button')[1].click(); true`);
  await sleep(400);
  check("启停后列表刷新", await evalJs("document.querySelectorAll('.skill-card').length"), 2);
  check("启停后徽标变已启用", await evalJs(`Array.from(${second}.querySelectorAll('.cfg-card-chip')).some(c=>c.textContent==='已启用')`), true);

  say("[6] 提示词面板 / 无运行时异常");
  await evalJs("switchSettingsPane('prompts'); true");
  await sleep(400);
  check("新增 Skills 提示词卡", await evalJs("Array.from(document.querySelectorAll('.prompt-cfg-card')).some(n=>n.textContent.includes('Skills'))"), true);
  check("无 JS 运行时异常", errors.length, 0);
  if (errors.length) errors.slice(0, 5).forEach((e) => say("    " + e));

  clearTimeout(watchdog);
  try { ws.close(); } catch (e) {}
  try { process.kill(edge.pid); } catch (e) {}
  say(fail === 0 ? "\n✅ Skills 面板 UI 全部通过" : `\n❌ 失败 ${fail} 项`);
  process.exit(fail === 0 ? 0 : 1);
}

main().catch((e) => { say("测试异常：" + (e && e.stack ? e.stack.slice(0, 500) : e)); process.exit(1); });
