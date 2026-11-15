// CDP 端到端验证：设置弹框「Agent 工具」/「提示词」面板里的配置卡默认收起
//   0) 布局 —— 左侧只放会话；左下角「⚙ 设置」打开弹框，分类标签切换面板
//   1) 默认收起 —— 每张卡只有标题行可见，折叠体 display:none
//   2) 点标题行展开 / 再点收起
//   3) 点卡内「保存」按钮不会顺带折叠（头部可点击，按钮 stopPropagation）
//   4) 保存后卡片重建，展开状态保持（_cfgOpenCards 记忆）
// 注意：第 3/4 步会真实 POST /api/config，脚本先备份 config.json，结束再还原。
const { execFile } = require("child_process");
const fs = require("fs");
const os = require("os");
const path = require("path");

const LOG = path.join(os.tmpdir(), "dsone_ui_cfg_collapse_out.txt");
fs.writeFileSync(LOG, "");
const say = (s) => { console.log(s); fs.appendFileSync(LOG, s + "\n"); };

const ROOT = path.join(__dirname, "..");
const CONFIG = path.join(ROOT, "config.json");
const BACKUP = path.join(os.tmpdir(), "dsone_config_backup_" + Date.now() + ".json");

const EDGE = "C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe";
const PROFILE = path.join(os.tmpdir(), "dsone_cdp_" + Date.now());
const URL = process.env.DSONE_UI_URL || "http://127.0.0.1:8080";
const PORT = 9226;

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
// 全局看门狗：CDP / Edge 任一环节卡死都要带日志退出，并还原 config.json
const watchdog = setTimeout(() => {
  say("FAIL  全局超时（120s）");
  try { fs.copyFileSync(BACKUP, CONFIG); } catch (e) {}
  process.exit(1);
}, 120000);
watchdog.ref();
let fail = 0;
const check = (name, got, want) => {
  const ok = got === want;
  if (!ok) fail++;
  say((ok ? "PASS" : "FAIL") + "  " + name + " = " + got + (ok ? "" : "（期望 " + want + "）"));
};

async function main() {
  fs.copyFileSync(CONFIG, BACKUP);
  say("config.json 已备份到 " + BACKUP);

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
      target = (await r.json()).find((t) => t.type === "page");
    } catch (e) { /* 端口未起 */ }
    if (!target) await sleep(500);
  }
  if (!target) { say("FAIL  CDP 目标未就绪"); process.exit(1); }

  const ws = new WebSocket(target.webSocketDebuggerUrl);
  await Promise.race([
    new Promise((res, rej) => { ws.onopen = res; ws.onerror = rej; }),
    new Promise((_, rej) => setTimeout(() => rej(new Error("CDP WebSocket 连接超时")), 10000)),
  ]);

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
  const cdp = (method, params) => Promise.race([
    new Promise((resolve, reject) => {
      const id = ++msgId;
      pending.set(id, { resolve, reject });
      ws.send(JSON.stringify({ id, method, params: params || {} }));
    }),
    new Promise((_, reject) => setTimeout(() => reject(new Error("CDP 超时: " + method)), 12000)),
  ]);
  const evalJs = async (expr) => {
    const r = await cdp("Runtime.evaluate", { expression: expr, returnByValue: true, awaitPromise: true });
    if (r.exceptionDetails) throw new Error("JS 异常: " + r.exceptionDetails.text);
    return r.result.value;
  };
  const safeJs = async (expr, def) => {
    try { const v = await evalJs(expr); return v === undefined ? def : v; }
    catch (e) { say("    (evalJs 失败: " + e.message.slice(0, 120) + ")"); return def; }
  };

  await cdp("Page.enable");
  await cdp("Runtime.enable");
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
  say("[2] 导航到 " + URL);
  await cdp("Page.navigate", { url: URL });
  await Promise.race([loaded, sleep(10000)]);
  let ready = false;
  for (let i = 0; i < 60; i++) {
    ready = await safeJs("!!document.getElementById('sendBtn')", false);
    if (ready) break;
    await sleep(500);
  }
  check("页面加载完成", ready, true);
  if (!ready) { ws.close(); edge.kill(); say("\n页面不可用，终止"); process.exit(1); }
  await sleep(1500);

  // ---- 0) 新布局：左侧只有会话，配置都在设置弹框 ----
  const layout = await safeJs(`(() => {
    const vis = (n) => !!(n && n.offsetParent !== null);
    const ov = document.getElementById('settingsOverlay');
    return JSON.stringify({
      fab: !!document.getElementById('settingsFab'),
      fabInFoot: !!document.querySelector('#sidebar .sidebar-foot #settingsFab'),
      fabInComposer: !!document.querySelector('.composer #settingsFab'),
      mobileFab: !!document.getElementById('settingsFabMobile'),
      overlay: !!ov,
      overlayOpen: ov ? ov.classList.contains('open') : null,
      sidebarCfg: document.querySelectorAll('#sidebar .cfg-body').length,
      sessionTree: !!document.getElementById('wsTree'),
      tabs: document.querySelectorAll('.settings-tab').length,
      panes: document.querySelectorAll('.settings-pane').length,
      modelVisible: vis(document.getElementById('grp-model')),
    });
  })()`, "{}");
  say("[2b] 布局快照 " + layout);
  const ly = JSON.parse(layout);
  check("左下角设置入口存在", ly.fab, true);
  check("设置入口位于侧栏底部", ly.fabInFoot, true);
  check("输入区不再放设置入口", ly.fabInComposer, false);
  check("窄屏左下角浮标存在", ly.mobileFab, true);
  check("设置弹框存在且默认关闭", ly.overlayOpen, false);
  check("侧栏不再含配置面板", ly.sidebarCfg, 0);
  check("侧栏保留会话树", ly.sessionTree, true);
  // 工作空间 / 模型 / 采样 / 上下文 / 工具 / MCP / Skills / 提示词 / 工作空间设置 = 9
  check("设置分类 9 项（含 MCP / Skills）", ly.tabs, 9);
  check("设置面板 9 项（含 MCP / Skills）", ly.panes, 9);
  check("分类与面板一一对应", ly.tabs, ly.panes);
  check("弹框关闭时配置不可见", ly.modelVisible, false);

  // 设置弹框：左侧分类标签切换右侧面板（一次只显示一个）
  const openPane = async (pane) => {
    await safeJs(`(() => {
      const ov = document.getElementById('settingsOverlay');
      if (!ov.classList.contains('open')) document.getElementById('settingsFab').click();
      const t = document.querySelector('.settings-tab[data-pane="${pane}"]');
      if (t) t.click();
    })()`);
    await sleep(800);
  };
  await openPane("tools");
  await sleep(600);

  const paneState = await safeJs(`(() => {
    const vis = (n) => !!(n && n.offsetParent !== null);
    return JSON.stringify({
      opened: document.getElementById('settingsOverlay').classList.contains('open'),
      activePanes: [...document.querySelectorAll('.settings-pane.active')].map(p => p.dataset.pane),
      toolsVisible: vis(document.getElementById('grp-tools')),
      modelVisible: vis(document.getElementById('grp-model')),
    });
  })()`, "{}");
  say("[2c] 弹框切换快照 " + paneState);
  const ps = JSON.parse(paneState);
  check("点设置按钮后弹框打开", ps.opened, true);
  check("一次只显示一个面板", ps.activePanes.length, 1);
  check("工具面板已切换为当前项", ps.activePanes[0], "tools");
  check("工具面板可见", ps.toolsVisible, true);
  check("模型面板已隐藏", ps.modelVisible, false);

  // ---- 1) 默认收起 ----
  const initial = await safeJs(`(() => {
    const vis = (n) => !!(n && n.offsetParent !== null);
    const tools = [...document.querySelectorAll('#grp-tools .tool-cfg-card')];
    const prompts = [...document.querySelectorAll('#grp-prompts .prompt-cfg-card')];
    return JSON.stringify({
      toolCards: tools.length,
      toolBodyVisible: tools.filter(c => vis(c.querySelector('.cfg-card-body'))).length,
      toolHeadVisible: tools.filter(c => vis(c.querySelector('.tool-cfg-head'))).length,
      // 头部现在有两个徽标：服务端总开关 + 本会话开关，全部收集后一起断言
      toolChips: tools.map(c => [...c.querySelectorAll('.cfg-card-chip')]
        .map(x => x.textContent || "").join("|")),
      toolChev: tools.map(c => (c.querySelector('.cfg-card-chev') || {}).textContent || ""),
      groupVisible: vis(document.getElementById('grp-tools')),
    });
  })()`, "{}");
  say("[3] 工具卡快照 " + initial);
  const st0 = JSON.parse(initial);
  check("Agent 工具分组已展开", st0.groupVisible, true);
  check("Agent 工具卡已渲染", st0.toolCards > 0, true);
  // 面板随 config.json 的 tools.* 动态生成；当前 5 张：
  // bash / run_tasks / websearch / code / webfetch（新增工具时同步此数）。
  check("工具卡覆盖 5 个服务端工具", st0.toolCards, 5);
  check("工具卡折叠体默认不可见", st0.toolBodyVisible, 0);
  check("工具卡标题行可见", st0.toolHeadVisible, st0.toolCards);
  check("工具卡有本会话状态徽标", st0.toolChips.every((c) => /本会话/.test(c)), true);
  check("工具卡有服务端总开关徽标", st0.toolChips.every((c) => /服务端/.test(c)), true);
  check("工具卡有折叠箭头", st0.toolChev.every((c) => c === "▸"), true);

  // 提示词组（切组后 tools 会被收起，故分开断言）
  const pSnap = await (async () => { await openPane("prompts"); return safeJs(`(() => {
    const vis = (n) => !!(n && n.offsetParent !== null);
    const prompts = [...document.querySelectorAll('#grp-prompts .prompt-cfg-card')];
    return JSON.stringify({
      promptCards: prompts.length,
      promptBodyVisible: prompts.filter(c => vis(c.querySelector('.cfg-card-body'))).length,
      promptHeadVisible: prompts.filter(c => vis(c.querySelector('.tool-cfg-head'))).length,
      promptChips: prompts.map(c => (c.querySelector('.cfg-card-chip') || {}).textContent || ""),
    });
  })()`, "{}"); })();
  say("[3b] 提示词卡快照 " + pSnap);
  const st1 = JSON.parse(pSnap);
  // 系统设定 + bash / run_tasks / websearch / MCP / Skills 五份指南 = 6 张卡；
  // 数量以服务端 PROMPT_META 为准，新增提示词时不必再手改这个断言
  const metaKeys = await safeJs("String(Object.keys(PROMPT_META).length)", "0");
  check("提示词卡数量与 PROMPT_META 一致", String(st1.promptCards), metaKeys);
  check("提示词卡已渲染（含网页抓取指南）", st1.promptCards >= 6, true);
  check("提示词折叠体默认不可见", st1.promptBodyVisible, 0);
  check("提示词标题行可见", st1.promptHeadVisible, st1.promptCards);
  check("提示词卡有自定义/默认徽标", st1.promptChips.every((c) => /已自定义|代码默认/.test(c)), true);

  // 回到工具组做交互测试
  await openPane("tools");

  // ---- 2) 点标题行展开 / 再点收起 ----
  const toggled = await safeJs(`(() => {
    const card = document.querySelector('#grp-tools .tool-cfg-card');
    const head = card.querySelector('.tool-cfg-head');
    const bodyVisible = () => !!(card.querySelector('.cfg-card-body').offsetParent !== null);
    head.click();
    const afterOpen = { expanded: card.classList.contains('expanded'), visible: bodyVisible() };
    head.click();
    const afterClose = { expanded: card.classList.contains('expanded'), visible: bodyVisible() };
    return JSON.stringify({ afterOpen, afterClose });
  })()`, "{}");
  say("[4] 折叠切换 " + toggled);
  const tg = JSON.parse(toggled);
  check("点标题行展开", tg.afterOpen && tg.afterOpen.expanded && tg.afterOpen.visible, true);
  check("再点标题行收起", tg.afterClose && !tg.afterClose.expanded && !tg.afterClose.visible, true);

  // ---- 3) 点「保存」不折叠 + 4) 重建后仍展开 ----
  const saved = await safeJs(`(async () => {
    const card = document.querySelector('#grp-tools .tool-cfg-card');
    const head = card.querySelector('.tool-cfg-head');
    head.click();                                  // 先展开
    card.querySelector('.tool-cfg-save').click();  // 点保存（值未改，写回等同原值）
    await new Promise(r => setTimeout(r, 400));
    const c1 = document.querySelector('#grp-tools .tool-cfg-card');
    // 重建前读状态：新建的卡片 status 是空的，所以必须在旧卡上读
    const beforeRebuild = c1.classList.contains('expanded');
    const status = (c1.querySelector('.tool-cfg-status') || {}).textContent || '';
    await new Promise(r => setTimeout(r, 1600));   // 保存 600ms 后重建卡片
    const c2 = document.querySelector('#grp-tools .tool-cfg-card');
    return JSON.stringify({
      beforeRebuild, status,
      afterRebuild: c2.classList.contains('expanded'),
    });
  })()`, "{}");
  say("[5] 保存行为 " + saved);
  const sv = JSON.parse(saved);
  check("点保存不会折叠卡片", sv.beforeRebuild, true);
  check("重建后展开状态保持", sv.afterRebuild, true);
  check("保存状态可见于标题行", /已写入/.test(sv.status || ""), true);

  // ---- 5) 设置弹框的三种关闭方式 + 工作空间面板直达 ----
  const modalCtl = await safeJs(`(() => {
    const ov = document.getElementById('settingsOverlay');
    const opened = () => ov.classList.contains('open');
    document.getElementById('settingsClose').click();
    const byBtn = opened();
    document.getElementById('settingsFab').click();
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
    const byEsc = opened();
    document.getElementById('settingsFab').click();
    ov.click();                       // 点遮罩空白处
    const byMask = opened();
    openSettings('workspace');        // 工作空间树组头 ⚙ 的目标面板
    const pane = document.querySelector('.settings-pane.active');
    return JSON.stringify({ byBtn, byEsc, byMask,
      workspacePane: pane && pane.dataset.pane, reopened: opened() });
  })()`, "{}");
  say("[6] 弹框开关 " + modalCtl);
  const mc = JSON.parse(modalCtl);
  check("关闭按钮可收起弹框", mc.byBtn, false);
  check("Esc 可收起弹框", mc.byEsc, false);
  check("点遮罩空白可收起弹框", mc.byMask, false);
  check("工作空间面板可直达", mc.workspacePane, "workspace");
  check("再次打开弹框成功", mc.reopened, true);

  // ---- 6) 工作空间树组头 ⚙ 的直达路径 ----
  const wsJump = await safeJs(`(() => {
    closeSettings();
    openProjectConfig();
    const ov = document.getElementById('settingsOverlay');
    const pane = document.querySelector('.settings-pane.active');
    return JSON.stringify({ opened: ov.classList.contains('open'), pane: pane && pane.dataset.pane });
  })()`, "{}");
  say("[7] 工作空间 ⚙ 直达 " + wsJump);
  const wj = JSON.parse(wsJump);
  check("⚙ 打开设置弹框", wj.opened, true);
  check("⚙ 定位到工作空间面板", wj.pane, "workspace");

  // ---- 7) 窄屏：左下角浮标 + 横向标签 + 弹框铺满 ----
  await cdp("Emulation.setDeviceMetricsOverride", {
    width: 420, height: 780, deviceScaleFactor: 1, mobile: true,
  });
  await sleep(700);
  const narrow = await safeJs(`(() => {
    // 弹框此刻仍是打开的，先量宽度，再收起弹框检查浮标
    const modalWidth = Math.round(document.querySelector('.settings-modal').getBoundingClientRect().width);
    closeSettings();
    // 注意：position:fixed 元素的 offsetParent 恒为 null，不能用它判断可见性
    const fab = document.getElementById('settingsFabMobile');
    const cs = getComputedStyle(fab);
    const r = fab.getBoundingClientRect();
    return JSON.stringify({
      mobileFab: cs.display !== 'none' && cs.visibility !== 'hidden' && r.width > 0 && r.height > 0,
      fabPosition: cs.position,
      fabLeft: Math.round(r.left),
      fabBottomGap: Math.round(window.innerHeight - r.bottom),
      sidebarFixed: getComputedStyle(document.getElementById('sidebar')).position,
      tabsDirection: getComputedStyle(document.getElementById('settingsTabs')).flexDirection,
      modalWidth,
      viewport: window.innerWidth,
    });
  })()`, "{}");
  say("[8] 窄屏快照 " + narrow);
  const nw = JSON.parse(narrow);
  check("窄屏左下角浮标可见", nw.mobileFab, true);
  check("窄屏浮标为固定定位", nw.fabPosition, "fixed");
  check("窄屏浮标贴左边缘", nw.fabLeft <= 20, true);
  check("窄屏浮标贴下边缘", nw.fabBottomGap <= 20, true);
  check("窄屏侧栏变抽屉", nw.sidebarFixed, "fixed");
  check("窄屏分类标签改为横向", nw.tabsDirection, "row");
  check("窄屏弹框铺满宽度", nw.modalWidth, nw.viewport);

  check("控制台零错误", consoleErrors.length, 0);
  if (consoleErrors.length) consoleErrors.slice(0, 5).forEach((e) => say("    ! " + e.slice(0, 160)));

  ws.close();
  edge.kill();

  // 还原 config.json（保存测试会把当前值原样写回，这里确保与测试前一致）
  fs.copyFileSync(BACKUP, CONFIG);
  say("\nconfig.json 已从备份还原");

  clearTimeout(watchdog);
  say(fail === 0 ? "\n全部通过 ✓" : "\n失败 " + fail + " 项 ✗");
  process.exit(fail === 0 ? 0 : 1);
}

main().catch(async (e) => {
  say("异常: " + e.stack);
  try { fs.copyFileSync(BACKUP, CONFIG); say("config.json 已从备份还原（异常路径）"); } catch (x) {}
  process.exit(1);
});
