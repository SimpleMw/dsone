// 静态断言：「纯对话降级」可见性（最小改法：不暴露 chat 模式概念，
// 只让全关工具时的静默降级在 Agent 工具面板里可见）。
//   1) index.html 有提示位 #toolsPureChatNote；
//   2) app.js 的 updatePureChatNote 覆盖三种状态：
//      本会话全关 / 服务端全关 / 正常；
//   3) 提示位被 loadAgentTools 的两条出口（无工具、有工具）与
//      本会话开关 change 事件共同驱动；
//   4) styles.css 有 .warn 样式。
const fs = require("fs");
const path = require("path");

const root = path.join(__dirname, "..");
const html = fs.readFileSync(path.join(root, "static", "index.html"), "utf8");
const js = fs.readFileSync(path.join(root, "static", "app.js"), "utf8");
const css = fs.readFileSync(path.join(root, "static", "styles.css"), "utf8");

let fail = 0;
const check = (name, got, want) => {
  const pass = got === want;
  if (!pass) fail++;
  console.log((pass ? "PASS" : "FAIL") + "  " + name + " = " + got +
    (pass ? "" : "（期望 " + want + "）"));
};

check("index.html 有提示位", /id="toolsPureChatNote"/.test(html), true);
check("app.js 定义 updatePureChatNote",
  /function updatePureChatNote\(cfg\)/.test(js), true);
check("本会话全关 → warn 文案",
  /本会话已关闭全部 Agent 工具[\s\S]{0,80}纯对话模式/.test(js), true);
check("服务端全关 → warn 文案",
  /服务端未启用任何 Agent 工具[\s\S]{0,80}纯对话模式/.test(js), true);
check("正常时清空提示",
  /note\.textContent = ""/.test(js), true);
check("判定用 getUseTools（本会话）",
  /const sessionAgent = getUseTools\(\)/.test(js), true);
check("判定用服务端 tools.*.enabled",
  /tools\[k\] && tools\[k\]\.enabled === true/.test(js), true);
check("判定含 mcp.enabled + servers 非空",
  /cfg\.mcp\.enabled[\s\S]{0,60}servers/.test(js), true);
check("判定含 skills.enabled",
  /cfg\.skills\.enabled === true/.test(js), true);
check("loadAgentTools 无工具出口调用",
  /（服务端未配置任何 Agent 工具）"\)\);\n    updatePureChatNote\(cfg\);/.test(js), true);
check("loadAgentTools 有工具出口调用",
  /buildToolCfgCard\(key, tcfg, meta, cfg && cfg\.platform\)\);\n  \}\);\n  updatePureChatNote\(cfg\);\n\}/.test(js), true);
check("本会话开关 change 时刷新",
  /updatePureChatNote\(cfg\);\n    if \(meta\.drivesAgent\) \{/.test(js), true);
check("styles.css 有 warn 样式",
  /#toolsPureChatNote\.warn \{ color: #c0392b; \}/.test(css), true);

console.log(fail === 0 ? "ALL PASS" : fail + " FAILED");
process.exit(fail === 0 ? 0 : 1);
