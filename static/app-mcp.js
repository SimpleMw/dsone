// ==== app-mcp.js (split from app.js, lines 429-1441) ====
// ===================== 目录：动态 Agent 工具配置区 =====================
// 配置卡（Agent 工具 / 提示词）默认收起，只留标题行；展开过的卡记在内存 Set 里，
// 保存成功后 load* 会重建卡片，靠这份记录保持用户当前展开的那张不被合上。
const _cfgOpenCards = { tools: new Set(), prompts: new Set(), wssettings: new Set(),
                        mcp: new Set(), skills: new Set() };

// 显示「当前到底读的是哪一份配置」：项目根 config.json 在首次保存后变成
// 只读兜底，不写清楚的话用户会一直去改一份根本不生效的文件。
function renderToolsConfigSource(cfg) {
  const src = document.getElementById("toolsConfigSource");
  if (!src) return;
  const path = String((cfg && cfg.config_path) || "").replace(/\\/g, "/");
  const fromUser = !!(cfg && cfg.config_source === "user");
  const where = path || (fromUser ? "~/.dsone/config.json" : "项目根 config.json");
  src.textContent = fromUser
    ? "当前生效配置：" + where + " ｜ 项目根 config.json 已只读，删掉这份文件即可回落。"
    : "当前生效配置：" + where + "（项目根）；首次保存会自动复制到 ~/.dsone/config.json。";
  src.className = "hint";
  if (cfg && cfg.load_error) {
    src.textContent += " ｜ ⚠ " + cfg.load_error;
    src.className = "hint warn";
  }
}

// 「纯对话降级」可见性：服务端在**一个工具都没挂**时静默回退纯对话
//（agent_mode = use_tools 且至少挂一个 schema），不提示的话用户会以为
// 工具还在工作。两层开关（本会话 localStorage × 服务端 config.json）
// 任一全关、或 MCP / Skills 全关时，给出明确状态而不是隐式降级。
function updatePureChatNote(cfg) {
  const note = document.getElementById("toolsPureChatNote");
  if (!note) return;
  const tools = (cfg && cfg.tools) || {};
  const sessionAgent = getUseTools();
  const srvAgent = Object.keys(tools).some((k) =>
      TOOL_META[k] && TOOL_META[k].drivesAgent && tools[k] && tools[k].enabled === true)
    || (cfg && cfg.mcp && cfg.mcp.enabled
        && (cfg.mcp.servers || []).length > 0 && agentToolStates.mcp !== false)
    || (cfg && cfg.skills && cfg.skills.enabled === true
        && agentToolStates.skills !== false);
  if (!sessionAgent) {
    note.textContent = "⚠ 本会话已关闭全部 Agent 工具：新消息走纯对话模式（无工具调用、不支持回合内补充）。";
    note.className = "hint warn";
  } else if (!srvAgent) {
    note.textContent = "⚠ 服务端未启用任何 Agent 工具（config.json）：本会话实际为纯对话模式，请在用户级配置中开启。";
    note.className = "hint warn";
  } else {
    note.textContent = "";
    note.className = "hint";
  }
}

async function loadAgentTools() {
  // 每次都从服务端拉最新配置：手动改生效配置并重启服务后，展开本面板
  // 立即反映最新值，避免复用一次性缓存造成"改了却没生效"的错觉。
  _serverConfigCache = null;
  const cfg = await getServerConfig();
  renderToolsConfigSource(cfg);
  const tools = (cfg && cfg.tools) || {};
  const wrap = document.getElementById("grp-tools");
  const hint = document.getElementById("toolsHint");
  if (hint) hint.remove();
  // 重建前先清理已有卡片（保存成功后会再次调用本函数刷新界面）
  wrap.querySelectorAll(".tool-cfg-card").forEach((n) => n.remove());
  const keys = Object.keys(tools);
  if (!keys.length) {
    wrap.appendChild(el("p", "hint", "（服务端未配置任何 Agent 工具）"));
    updatePureChatNote(cfg);
    return;
  }
  loadAgentToolStates();
  keys.forEach((key) => {
    const tcfg = tools[key] || {};
    const meta = TOOL_META[key] || { label: key, desc: "Agent 工具，详见服务端 config.json 的 tools." + key + "。", drivesAgent: false, fieldLabels: {} };
    wrap.appendChild(buildToolCfgCard(key, tcfg, meta, cfg && cfg.platform));
  });
  updatePureChatNote(cfg);
}
// 启动期平台剖面 / 兼容桥接的内部兜底路径：仍读 config.json 生效，
// 但不再作为「自动探测」输入框出现在面板上（解释器统一走运行时注册表）。
const BASH_INTERNAL_PATH_FIELDS = new Set([
  "bash_path", "powershell_path", "python_path",
]);
function buildToolCfgCard(key, tcfg, meta, platformInfo) {
  const card = el("div", "tool-cfg-card cfg-card");
  card.dataset.toolKey = key;

  // 头部：折叠箭头 + 工具名 + 服务端总开关徽标 + 本会话状态 + 保存状态 + 保存按钮
  // （点头部空白处展开/收起）。两个徽标分列「服务端 config.json」与「本会话 localStorage」
  // 两层开关，折叠态也能一眼看出工具到底能不能被调用。
  const head = el("div", "tool-cfg-head cfg-card-toggle");
  head.appendChild(el("span", "cfg-card-chev", "▸"));
  head.appendChild(el("span", "tool-cfg-name", meta.label));
  const srvOn = tcfg.enabled === true;
  const serverChip = el("span", "cfg-card-chip server" + (srvOn ? "" : " off"),
                        srvOn ? "服务端：开" : "服务端：关");
  const chip = el("span", "cfg-card-chip" + (agentToolStates[key] === true ? "" : " off"),
                  toolChipText(key, srvOn));
  chip.title = srvOn
    ? "服务端总开关已开；本会话开关打开后，本轮会把该工具挂载给模型"
    : "服务端 config.json 里该工具的总开关未开；本会话开关打开也不会生效";
  const status = el("span", "tool-cfg-status");
  const saveBtn = el("button", "btn primary tool-cfg-save", "保存");
  head.appendChild(serverChip);
  head.appendChild(chip);
  head.appendChild(status);
  head.appendChild(saveBtn);
  card.appendChild(head);

  // 折叠体：说明 + 本会话开关 + 服务端参数（默认隐藏）
  const body = el("div", "cfg-card-body");
  body.appendChild(el("p", "hint", meta.desc));

  // 启动期平台剖面是只读状态（不是提示词），放在命令执行卡片里方便核对：
  // Windows 用 Git Bash、Linux 用 /bin/bash，降级时明确告警。
  if (key === "bash" && platformInfo) {
    const p = platformInfo;
    const text = "启动期平台：" + (p.os === "windows" ? "Windows" : "Linux")
      + " · 统一 shell：" + (p.shell_label || "?")
      + "（" + (p.shell_exe || "未找到") + "）"
      + (p.degraded ? " · 已降级：" + (p.reason || "") : "");
    body.appendChild(el("div", "tool-platform-note" + (p.degraded ? " warn" : ""), text));
  }

  // 【命令环境】清单是注入模型的提示词，按用户要求不在 Agent 工具面板展示。

  // 本会话启用开关（localStorage 持久；服务端未开启时无效）
  const srow = el("label", "switch-row");
  const scb = document.createElement("input");
  scb.type = "checkbox";
  scb.checked = agentToolStates[key] === true;
  scb.addEventListener("change", () => {
    agentToolStates[key] = scb.checked;
    saveAgentToolStates();
    chip.textContent = toolChipText(key, srvOn);
    chip.className = "cfg-card-chip" + (scb.checked ? "" : " off");
    chip.title = !srvOn ? "服务端 config.json 总开关未开，本会话开关打开也不会生效"
      : scb.checked ? "本轮会把该工具挂载给模型"
      : "本轮不会把该工具挂载给模型";
    updatePureChatNote(cfg);
    if (meta.drivesAgent) {
      toast(scb.checked
        ? (srvOn ? "已在本会话启用「" + meta.label + "」，下轮对话生效"
                 : "已在本会话启用「" + meta.label + "」，但服务端总开关未开，仍不会生效")
        : "已在本会话关闭「" + meta.label + "」，下轮不再挂载该工具");
    } else {
      toast("已" + (scb.checked ? "启用" : "关闭") + "「" + meta.label + "」（本会话）");
    }
  });
  srow.appendChild(scb);
  srow.appendChild(el("span", null,
    "本会话启用（仅当前浏览器，下次打开记忆；关闭后本轮不再把该工具挂载给模型，需服务端总开关同时开启）"));
  body.appendChild(srow);

  // 服务端配置：可编辑输入框，点「保存」写入 config.json
  const form = el("div", "tool-cfg-params");
  for (const [fk, fv] of Object.entries(tcfg)) {
    // runtimes 是对象数组，不能用普通 textarea 按行编辑，下面单独渲染。
    if (key === "code" && fk === "runtimes") continue;
    if (key === "bash" && BASH_INTERNAL_PATH_FIELDS.has(fk)) continue;
    const flabel = ((meta.fieldLabels && meta.fieldLabels[fk]) || fk);
    form.appendChild(buildToolField(key, fk, fv, flabel, meta));
  }
  // 「代码执行」的运行时注册表：每行一条可增删；「根据地址发现」调用只读
  // /api/tools/discover，把 conda / JDK / Node 目录里的解释器追加进来。
  if (key === "code") {
    const rtWrap = el("div", "tool-runtimes");
    rtWrap.dataset.field = "runtimes";
    rtWrap.appendChild(el("div", "tool-env-discover-title",
      "运行时列表（id / 名称 / 可执行文件 / 扩展名）"));
    const list = el("div", "tool-runtime-list");
    rtWrap.appendChild(list);
    const mkInput = (cls, val, placeholder) => {
      const i = document.createElement("input");
      i.type = "text";
      i.className = "tool-param-input " + cls;
      i.value = val == null ? "" : String(val);
      i.placeholder = placeholder;
      return i;
    };
    const addRow = (row) => {
      const line = el("div", "tool-runtime-row");
      line.appendChild(mkInput("tool-runtime-id", row.id, "id（小写）"));
      line.appendChild(mkInput("tool-runtime-label", row.label, "显示名"));
      line.appendChild(mkInput("tool-runtime-exe", row.exe, "留空 = 自动探测"));
      line.appendChild(mkInput("tool-runtime-ext", row.ext || ".py", "扩展名"));
      const del = el("button", "btn tool-runtime-del", "删除");
      del.type = "button";
      del.addEventListener("click", (e) => { e.stopPropagation(); line.remove(); });
      line.appendChild(del);
      list.appendChild(line);
    };
    (Array.isArray(tcfg.runtimes) ? tcfg.runtimes : []).forEach(addRow);

    const disc = el("div", "tool-env-discover");
    disc.appendChild(el("div", "tool-env-discover-title", "根据地址发现运行时"));
    const drow = el("div", "tool-env-discover-row");
    const addr = document.createElement("input");
    addr.type = "text";
    addr.className = "tool-param-input tool-param-text";
    addr.placeholder = "例如 D:\\soft\\miniconda\\envs\\myenv 或 C:\\Program Files\\Java\\jdk-21";
    const discoverBtn = el("button", "btn", "添加运行时");
    discoverBtn.type = "button";
    drow.appendChild(addr);
    drow.appendChild(discoverBtn);
    disc.appendChild(drow);
    const discOut = el("div", "hint tool-env-discover-out");
    disc.appendChild(discOut);
    discoverBtn.addEventListener("click", async (e) => {
      e.stopPropagation();
      const val = addr.value.trim();
      if (!val) { discOut.textContent = "请先填一个安装目录或可执行文件"; return; }
      discoverBtn.disabled = true;
      discOut.textContent = "正在发现…";
      try {
        const resp = await fetch("/api/tools/discover", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ path: val }),
        });
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok || data.error) {
          discOut.textContent = "✗ " + (data.error || "发现失败");
          return;
        }
        const hits = Array.isArray(data.runtimes) ? data.runtimes : [];
        if (!hits.length) { discOut.textContent = "该地址下未发现可用运行时"; return; }
        const exist = new Set(Array.from(list.querySelectorAll(".tool-runtime-id"))
          .map((i) => i.value.trim().toLowerCase()));
        let added = 0;
        hits.forEach((r) => {
          const id = String(r.id || "").trim().toLowerCase();
          if (!id || exist.has(id)) return;
          exist.add(id);
          addRow({ id, label: r.label || id, exe: r.exe || "", ext: r.ext || ".py" });
          added += 1;
        });
        const versions = data.versions || {};
        const vtext = hits.filter((r) => versions[r.exe])
          .map((r) => versions[r.exe]).join(" / ");
        discOut.textContent = added
          ? "✓ 已追加 " + added + " 条运行时" + (vtext ? "（" + vtext + "）" : "") + "，点「保存」生效。"
          : "这些运行时已在列表中，无需重复添加。";
      } catch (err) {
        discOut.textContent = "✗ 请求失败：" + err.message;
      } finally {
        discoverBtn.disabled = false;
      }
    });
    rtWrap.appendChild(disc);
    form.appendChild(rtWrap);
  }
  body.appendChild(form);

  // 环境「发现」统一收在「代码执行（运行时）」卡片里（按安装目录登记
  // python / java / node），命令执行卡不再重复提供路径探测入口。

  // 网页搜索：一键自检。用当前「已保存」的服务端配置真实跑一次搜索，
  // 把每个源的结果 / 失败原因直接摊开，省得每次靠对话里的模型反馈猜。
  if (key === "websearch") {
    const testWrap = el("div", "tool-cfg-test");
    const testRow = el("div", "tool-test-row");
    const testInput = document.createElement("input");
    testInput.type = "text";
    testInput.value = "llama.cpp ROCm";
    testInput.className = "tool-test-query";
    const testBtn = el("button", "btn", "测试搜索");
    testRow.appendChild(testInput);
    testRow.appendChild(testBtn);
    testWrap.appendChild(testRow);
    const testOut = el("pre", "hint tool-test-out");
    testOut.style.whiteSpace = "pre-wrap";
    testOut.style.maxHeight = "240px";
    testOut.style.overflow = "auto";
    testOut.style.margin = "6px 0 0";
    testBtn.addEventListener("click", async (e) => {
      e.stopPropagation();
      const q = testInput.value.trim();
      if (!q) { testOut.textContent = "请先填一个搜索关键词"; return; }
      testBtn.disabled = true;
      testOut.textContent = "正在测试当前已保存的配置…";
      try {
        const resp = await fetch("/api/websearch/test", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ query: q }),
        });
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok) {
          testOut.textContent = "✗ 请求失败：" + (data.error || resp.status);
        } else if (data.ok === true) {
          testOut.textContent = "✓ 来源 " + (data.provider || "?")
            + "，命中 " + (data.count || 0) + " 条（" + (data.duration_ms || 0) + " ms）\n"
            + (data.stdout || "");
        } else {
          testOut.textContent = "✗ 所有搜索源均失败\n" + (data.error || "未知错误");
        }
      } catch (err) {
        testOut.textContent = "✗ 请求失败：" + err.message;
      } finally {
        testBtn.disabled = false;
      }
    });
    testWrap.appendChild(testOut);
    body.appendChild(testWrap);
  }

  // 网页抓取：一键自检。用当前「已保存」的服务端配置真实抓一个网址，
  // 直接摊开正文头部 / 命中字符数 / 失败原因，省得靠对话里的模型反馈猜。
  if (key === "webfetch") {
    const fetchWrap = el("div", "tool-cfg-test");
    const fetchRow = el("div", "tool-test-row");
    const urlInput = document.createElement("input");
    urlInput.type = "text";
    urlInput.value = "https://example.com";
    urlInput.className = "tool-test-query";
    const fetchBtn = el("button", "btn", "测试抓取");
    fetchRow.appendChild(urlInput);
    fetchRow.appendChild(fetchBtn);
    fetchWrap.appendChild(fetchRow);
    const fetchOut = el("pre", "hint tool-test-out");
    fetchOut.style.whiteSpace = "pre-wrap";
    fetchOut.style.maxHeight = "240px";
    fetchOut.style.overflow = "auto";
    fetchOut.style.margin = "6px 0 0";
    fetchBtn.addEventListener("click", async (e) => {
      e.stopPropagation();
      const u = urlInput.value.trim();
      if (!u) { fetchOut.textContent = "请先填一个完整网址"; return; }
      fetchBtn.disabled = true;
      fetchOut.textContent = "正在测试当前已保存的配置…";
      try {
        const resp = await fetch("/api/webfetch/test", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ url: u }),
        });
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok) {
          fetchOut.textContent = "✗ 请求失败：" + (data.error || resp.status);
        } else if (data.ok === true) {
          const status = (data.status === 0 || data.status) ? data.status : "?";
          const head = "✓ 状态 " + status + " · 标题 " + (data.title || "(无)")
            + " · 正文 " + (data.chars || 0) + " 字符"
            + (data.truncated ? "（已截断）" : "")
            + (data.redirects ? " · 跳转 " + data.redirects + " 次" : "")
            + "（" + (data.duration_ms || 0) + " ms）\n";
          const bodyText = String(data.stdout || "");
          fetchOut.textContent = head + (bodyText.length > 4000
            ? bodyText.slice(0, 4000) + "\n…（自检只展示前 4000 字符）" : bodyText);
        } else {
          fetchOut.textContent = "✗ 抓取失败\n" + (data.error || "未知错误");
        }
      } catch (err) {
        fetchOut.textContent = "✗ 请求失败：" + err.message;
      } finally {
        fetchBtn.disabled = false;
      }
    });
    fetchWrap.appendChild(fetchOut);
    body.appendChild(fetchWrap);
  }
  card.appendChild(body);

  // 默认收起；展开状态记在内存，保存后重建卡片时保持
  if (_cfgOpenCards.tools.has(key)) card.classList.add("expanded");
  head.addEventListener("click", () => {
    if (card.classList.toggle("expanded")) _cfgOpenCards.tools.add(key);
    else _cfgOpenCards.tools.delete(key);
  });

  // 保存：收集本卡字段 -> POST /api/config -> 写回 config.json 并刷新界面
  // stopPropagation：保存按钮在可点击的头部里，别顺带把卡片折叠了
  saveBtn.addEventListener("click", async (e) => {
    e.stopPropagation();
    const values = collectToolCardValues(form);
    if (key === "code") values.runtimes = collectRuntimeRows(form);
    saveBtn.disabled = true;
    status.textContent = "保存中…";
    status.className = "tool-cfg-status";
    try {
      const resp = await fetch("/api/config", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ tools: { [key]: values } }),
      });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok || data.ok === false) {
        status.textContent = "✗ " + (data.error || "保存失败");
        status.className = "tool-cfg-status bad";
      } else {
        const savedPath = String(data.config_path || "").replace(/\\/g, "/");
        // 只显示文件名：完整路径可能被环境变量改到别处，写死 ~/.dsone 会误导；
        // 全路径放在 title 和面板顶部的「配置来源」行里。
        status.textContent = "✓ 已写入 " + (savedPath.split("/").pop() || "config.json");
        status.title = savedPath ? "已写入 " + savedPath : "";
        status.className = "tool-cfg-status ok";
        // 首次保存后生效来源从项目根切到 ~/.dsone，来源行要立刻跟着变
        renderToolsConfigSource(data);
        // 刷新缓存并重建卡片以反映服务端最新值（本会话开关不受影响）
        if (_serverConfigCache) _serverConfigCache.tools = data.tools || _serverConfigCache.tools;
        setTimeout(() => loadAgentTools(), 600);
      }
    } catch (e) {
      status.textContent = "✗ 网络错误：" + e.message;
      status.className = "tool-cfg-status bad";
    } finally {
      saveBtn.disabled = false;
    }
  });

  return card;
}

// 单个可编辑字段：按类型渲染为 下拉 / 复选框 / 数字框 / 文本框 / 多行文本（数组）
function buildToolField(key, fk, fv, flabel, meta) {
  const line = el("label", "tool-param");
  line.dataset.field = fk;
  line.appendChild(el("span", "tool-param-k", flabel));
  let input;
  const options = meta && meta.fieldOptions && meta.fieldOptions[fk];
  if (options) {
    // 枚举字段（如 websearch.provider）用下拉，避免手输拼错源名；
    // select 的 value 会被 collectToolCardValues 的 else 分支原样收集。
    input = document.createElement("select");
    input.className = "tool-param-input tool-param-select";
    options.forEach((pair) => {
      const opt = document.createElement("option");
      opt.value = pair[0];
      opt.textContent = pair[1];
      input.appendChild(opt);
    });
    input.value = (fv == null ? "" : String(fv));
  } else if (Array.isArray(fv)) {
    input = document.createElement("textarea");
    input.rows = Math.min(Math.max(fv.length, 2), 14);
    input.value = fv.join("\n");
    input.className = "tool-param-input tool-param-area";
  } else if (typeof fv === "boolean") {
    input = document.createElement("input");
    input.type = "checkbox";
    input.checked = fv;
    input.className = "tool-param-input tool-param-check";
  } else if (typeof fv === "number") {
    input = document.createElement("input");
    input.type = "number";
    input.value = fv;
    input.className = "tool-param-input tool-param-num";
  } else {
    input = document.createElement("input");
    input.type = "text";
    input.value = (fv == null ? "" : String(fv));
    input.className = "tool-param-input tool-param-text";
  }
  line.appendChild(input);
  return line;
}

// 收集一张工具卡内所有可编辑字段的当前值
function collectToolCardValues(form) {
  const out = {};
  form.querySelectorAll(".tool-param").forEach((line) => {
    const fk = line.dataset.field;
    const input = line.querySelector(".tool-param-input");
    if (!input) return;
    if (input.type === "checkbox") {
      out[fk] = input.checked;
    } else if (input.classList.contains("tool-param-area")) {
      out[fk] = input.value.split("\n").map((s) => s.trim()).filter(Boolean);
    } else if (input.classList.contains("tool-param-num")) {
      const n = Number(input.value);
      out[fk] = Number.isFinite(n) ? n : 0;
    } else {
      out[fk] = input.value;
    }
  });
  return out;
}

// 运行时注册表是对象数组，单独从自定义行编辑器收集（不走 textarea 按行分割）。
function collectRuntimeRows(form) {
  const out = [];
  form.querySelectorAll(".tool-runtime-row").forEach((line) => {
    const get = (cls) => {
      const i = line.querySelector("." + cls);
      return i ? i.value.trim() : "";
    };
    const id = get("tool-runtime-id").toLowerCase();
    if (!id) return;
    out.push({ id, label: get("tool-runtime-label"), kind: "interpreter",
               exe: get("tool-runtime-exe"), ext: get("tool-runtime-ext") || ".py",
               template: "" });
  });
  return out;
}

// ===================== 目录：MCP 服务器配置区 =====================
// 配置形态 == config.json 顶层 mcp 段：
//   { enabled, timeout_seconds, max_result_chars, servers: [{name, transport, ...}] }
// 双保险：服务端总开关（config.json）+ 本会话开关（localStorage 的 agentToolStates.mcp）。
// 所有卡片字段先 collectMcpDraft() 收进内存对象，最后统一 POST /api/mcp 保存，
// 成功后再 POST /api/mcp/refresh 重新握手发现工具（连接状态即时可见）。
let mcpDraft = null;
let mcpStatus = [];
let mcpCachedTools = [];
let mcpJsonDirty = false;   // 用户手工改过 JSON 文本时，重渲染不要覆盖输入
let mcpJsonText = "";

async function loadMcpServers() {
  const wrap = document.getElementById("grp-mcp");
  if (!wrap) return;
  try {
    const resp = await fetch("/api/mcp");
    const data = await resp.json();
    mcpDraft = data.config || { enabled: false, timeout_seconds: 30, max_result_chars: 20000, servers: [] };
    mcpStatus = data.status || [];
    mcpCachedTools = data.tools || [];
  } catch (e) {
    wrap.innerHTML = "";
    wrap.appendChild(el("p", "hint", "读取 MCP 配置失败：" + e.message));
    return;
  }
  mcpDraft.servers = mcpDraft.servers || [];
  // 服务端配置已刷新，JSON 文本域回到规范化内容，避免展示过期草稿
  mcpJsonDirty = false;
  mcpJsonText = "";
  renderMcpPane();
}

function mcpLine(label, input, hint) {
  const line = el("label", "tool-param");
  line.appendChild(el("span", "tool-param-k", label));
  line.appendChild(input);
  if (hint) line.appendChild(el("span", "mcp-field-hint", hint));
  return line;
}
function mcpInput(tag, key, value, extraCls) {
  const n = document.createElement(tag);
  n.dataset.mcpField = key;
  n.className = "tool-param-input " + (extraCls || "");
  if (tag === "input") n.type = extraCls === "tool-param-check" ? "checkbox" : "text";
  if (n.type === "checkbox") n.checked = !!value;
  else n.value = value == null ? "" : String(value);
  return n;
}
// env 用 KEY=VALUE、headers 用 Key: Value，一行一项（与工具的数组字段同一交互习惯）
function mcpPairs(text, sep) {
  const out = {};
  String(text || "").split("\n").forEach((raw) => {
    const t = raw.trim();
    if (!t) return;
    const p = t.indexOf(sep);
    if (p < 1) return;
    out[t.slice(0, p).trim()] = t.slice(p + 1).trim();
  });
  return out;
}
function mcpFormatPairs(obj, sep) {
  return Object.entries(obj || {}).map(([k, v]) => k + sep + v).join("\n");
}
function mcpVal(card, key) {
  const n = card.querySelector('[data-mcp-field="' + key + '"]');
  if (!n) return undefined;
  return n.type === "checkbox" ? n.checked : n.value;
}

function renderMcpPane() {
  const wrap = document.getElementById("grp-mcp");
  if (!wrap || !mcpDraft) return;
  wrap.innerHTML = "";
  wrap.appendChild(buildMcpGlobalCard());
  wrap.appendChild(buildMcpJsonCard());
  const servers = mcpDraft.servers || [];
  if (!servers.length) {
    wrap.appendChild(el("p", "hint", "（尚未配置服务器。点下方「＋ 添加服务器」，或用顶部模板快速填入一个本地 stdio 服务器。）"));
  }
  servers.forEach((s, i) => wrap.appendChild(buildMcpServerCard(s, i)));

  const actions = el("div", "mcp-actions");
  const addBtn = el("button", "btn", "＋ 添加服务器");
  addBtn.type = "button";
  addBtn.addEventListener("click", () => {
    collectMcpDraft();
    let n = 1;
    const names = new Set(mcpDraft.servers.map((s) => s.name));
    while (names.has("server" + n)) n++;
    mcpDraft.servers.push({ name: "server" + n, transport: "stdio", enabled: true,
                            command: "", args: [], env: {}, cwd: "", url: "",
                            headers: {}, description: "" });
    _cfgOpenCards.mcp.add("srv" + (mcpDraft.servers.length - 1));
    renderMcpPane();
    toast("已添加服务器，填完记得点「保存配置」");
  });
  actions.appendChild(addBtn);
  wrap.appendChild(actions);

  // 已发现的工具清单（只读，来自缓存；点「刷新工具」才会重新握手）
  const box = el("div", "mcp-tools-box");
  box.appendChild(el("div", "mcp-tools-title", "已发现的 MCP 工具（" + mcpCachedTools.length + "）"));
  if (mcpCachedTools.length) {
    mcpCachedTools.forEach((t) => box.appendChild(el("code", "mcp-tool-name", t)));
  } else {
    box.appendChild(el("p", "hint", "暂无。启用服务器并保存后点「刷新工具」进行握手与 tools/list 发现。"));
  }
  wrap.appendChild(box);
}

// 市面通用格式（Claude Desktop / Cursor / Cline 的 mcpServers 块）。
// 从表单实时生成，粘贴后由后端 /api/mcp/parse 归一化回表单，两份编辑方式互通。
function mcpJsonFromDraft() {
  const obj = { mcpServers: {} };
  (mcpDraft.servers || []).forEach((s) => {
    const t = s.transport || "stdio";
    const e = { type: t };
    if (t === "stdio") {
      e.command = s.command || "";
      if (s.args && s.args.length) e.args = s.args;
      if (s.env && Object.keys(s.env).length) e.env = s.env;
      if (s.cwd) e.cwd = s.cwd;
    } else {
      e.url = s.url || "";
      if (s.headers && Object.keys(s.headers).length) e.headers = s.headers;
    }
    if (s.timeout_seconds) e.timeout_seconds = s.timeout_seconds;
    if (s.description) e.description = s.description;
    if (s.enabled === false) e.disabled = true;
    obj.mcpServers[s.name || "server"] = e;
  });
  return JSON.stringify(obj, null, 2);
}

function buildMcpJsonCard() {
  const card = el("div", "tool-cfg-card cfg-card expanded mcp-json-card");
  const head = el("div", "tool-cfg-head cfg-card-toggle");
  head.appendChild(el("span", "cfg-card-chev", "▸"));
  head.appendChild(el("span", "tool-cfg-name", "JSON 配置（Claude / Cursor 格式）"));
  head.appendChild(el("span", "cfg-card-chip", "mcpServers"));
  card.appendChild(head);

  const body = el("div", "cfg-card-body");
  body.appendChild(el("p", "hint",
    "可直接粘贴其它 Agent 客户端的 mcpServers JSON（支持 type / command / args / env / url / headers / disabled，多余字段自动忽略）；点「解析并填入表单」转成可视化卡片，或点「保存这段 JSON」直接写回 config.json。"));
  const area = document.createElement("textarea");
  area.className = "prompt-area mcp-json-area";
  area.rows = 12;
  area.spellcheck = false;
  area.value = mcpJsonDirty ? mcpJsonText : mcpJsonFromDraft();
  area.addEventListener("input", () => { mcpJsonDirty = true; mcpJsonText = area.value; });
  body.appendChild(area);

  const status = el("div", "tool-cfg-status");
  const row = el("div", "mcp-actions");
  const parseBtn = el("button", "btn primary", "解析并填入表单");
  const genBtn = el("button", "btn", "从表单生成");
  const copyBtn = el("button", "btn", "复制 JSON");
  const saveBtn = el("button", "btn", "保存这段 JSON");
  [parseBtn, genBtn, copyBtn, saveBtn].forEach((b) => { b.type = "button"; row.appendChild(b); });
  body.appendChild(row);
  body.appendChild(status);
  card.appendChild(body);
  head.addEventListener("click", () => card.classList.toggle("expanded"));

  const setStatus = (text, cls) => { status.textContent = text; status.className = "tool-cfg-status " + (cls || ""); };
  const postParse = async (payload) => {
    const resp = await fetch("/api/mcp/parse", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    return await resp.json().catch(() => ({}));
  };

  parseBtn.addEventListener("click", async () => {
    parseBtn.disabled = true; setStatus("解析中…", "");
    try {
      const data = await postParse({ text: area.value });
      if (!data.ok) { setStatus("✗ " + (data.error || "解析失败"), "bad"); return; }
      collectMcpDraft();                 // 保留全局开关 / 超时等编辑
      mcpDraft.servers = data.servers || [];
      mcpJsonDirty = false; mcpJsonText = "";
      renderMcpPane();
      toast("已解析 " + mcpDraft.servers.length + " 台服务器，记得点「保存配置」");
    } catch (e) { setStatus("✗ 网络错误：" + e.message, "bad"); }
    finally { parseBtn.disabled = false; }
  });

  genBtn.addEventListener("click", async () => {
    collectMcpDraft();
    const data = await postParse({ servers: mcpDraft.servers });
    area.value = data.ok ? data.text : mcpJsonFromDraft();
    mcpJsonDirty = false; mcpJsonText = "";
    setStatus(data.ok ? "✓ 已按表单重新生成" : "⚠ 已用本地格式生成", data.ok ? "ok" : "");
  });

  copyBtn.addEventListener("click", async () => {
    try { await navigator.clipboard.writeText(area.value); toast("已复制 mcpServers JSON"); }
    catch (e) { area.select(); toast("复制失败，已选中文本，请手动 Ctrl+C"); }
  });

  saveBtn.addEventListener("click", async () => {
    collectMcpDraft();
    saveBtn.disabled = true; setStatus("保存中…", "");
    try {
      const resp = await fetch("/api/mcp", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          enabled: mcpDraft.enabled,
          timeout_seconds: mcpDraft.timeout_seconds,
          max_result_chars: mcpDraft.max_result_chars,
          mcp_json: area.value,
        }),
      });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok || data.ok === false) {
        setStatus("✗ " + (data.error || "保存失败"), "bad");
        toast(data.error || "保存失败");
        return;
      }
      if (mcpDraft.enabled && agentToolStates.mcp === undefined) {
        agentToolStates.mcp = true; saveAgentToolStates();
      }
      mcpJsonDirty = false; mcpJsonText = "";
      await refreshMcpServers(status, null);
      toast("mcpServers JSON 已写入 config.json");
    } catch (e) { setStatus("✗ 网络错误：" + e.message, "bad"); }
    finally { saveBtn.disabled = false; }
  });
  return card;
}

function buildMcpGlobalCard() {
  const card = el("div", "tool-cfg-card cfg-card expanded mcp-global-card");
  card.id = "mcpGlobalCard";
  const head = el("div", "tool-cfg-head cfg-card-toggle");
  head.appendChild(el("span", "cfg-card-chev", "▸"));
  head.appendChild(el("span", "tool-cfg-name", "全局设置"));
  head.appendChild(el("span", "cfg-card-chip server" + (mcpDraft.enabled ? "" : " off"),
                      mcpDraft.enabled ? "服务端：开" : "服务端：关"));
  head.appendChild(el("span", "cfg-card-chip" + (agentToolStates.mcp === false ? " off" : ""),
                      agentToolStates.mcp === false ? "本会话：关" : "本会话：开"));
  const status = el("span", "tool-cfg-status");
  head.appendChild(status);
  const refreshBtn = el("button", "btn mini", "刷新工具");
  refreshBtn.type = "button";
  const saveBtn = el("button", "btn primary tool-cfg-save", "保存配置");
  saveBtn.type = "button";
  head.appendChild(refreshBtn);
  head.appendChild(saveBtn);
  card.appendChild(head);

  const body = el("div", "cfg-card-body");
  body.appendChild(el("p", "hint", "MCP 工具会追加在内置工具之后挂给 Agent。启用 stdio 服务器 = 允许服务端启动外部进程，请只填可信的命令；http/sse 的 headers 常含令牌，仅保存在本机 config.json。"));
  const form = el("div", "tool-cfg-params");

  const en = document.createElement("input");
  en.type = "checkbox"; en.className = "tool-param-input tool-param-check";
  en.dataset.mcpGlobal = "enabled"; en.checked = !!mcpDraft.enabled;
  form.appendChild(mcpLine("服务端总开关（写入 config.json）", en, "关闭后所有 MCP 工具都不挂载，连接会断开"));

  const local = document.createElement("input");
  local.type = "checkbox"; local.className = "tool-param-input tool-param-check";
  local.checked = agentToolStates.mcp !== false;
  local.addEventListener("change", () => {
    agentToolStates.mcp = local.checked;
    saveAgentToolStates();
    const chip = head.querySelectorAll(".cfg-card-chip")[1];
    if (chip) {
      chip.textContent = local.checked ? "本会话：开" : "本会话：关";
      chip.className = "cfg-card-chip" + (local.checked ? "" : " off");
    }
    toast(local.checked ? "已在本会话启用 MCP 工具（需服务端同时开启）" : "已在本会话关闭 MCP 工具");
  });
  form.appendChild(mcpLine("本会话启用（仅当前浏览器）", local, "关闭后本浏览器不挂载 MCP 工具，并停止驱动 Agent 模式"));

  const timeout = document.createElement("input");
  timeout.type = "number"; timeout.className = "tool-param-input tool-param-num";
  timeout.dataset.mcpGlobal = "timeout_seconds";
  timeout.value = mcpDraft.timeout_seconds || 30;
  form.appendChild(mcpLine("单次调用 / 握手超时（秒）", timeout));

  const maxChars = document.createElement("input");
  maxChars.type = "number"; maxChars.className = "tool-param-input tool-param-num";
  maxChars.dataset.mcpGlobal = "max_result_chars";
  maxChars.value = mcpDraft.max_result_chars || 20000;
  form.appendChild(mcpLine("单次结果最大字符数", maxChars, "超长结果会截断后再回喂模型，避免撑爆上下文"));
  body.appendChild(form);
  card.appendChild(body);

  head.addEventListener("click", () => card.classList.toggle("expanded"));
  saveBtn.addEventListener("click", (e) => { e.stopPropagation(); saveMcpServers(status, saveBtn); });
  refreshBtn.addEventListener("click", (e) => { e.stopPropagation(); refreshMcpServers(status, refreshBtn); });
  return card;
}

function buildMcpServerCard(s, i) {
  const key = "srv" + i;
  const card = el("div", "mcp-server-card tool-cfg-card cfg-card");
  card.dataset.index = String(i);
  const st = (mcpStatus || []).find((x) => x.name === s.name) || {};
  const head = el("div", "tool-cfg-head cfg-card-toggle");
  head.appendChild(el("span", "cfg-card-chev", "▸"));
  head.appendChild(el("span", "tool-cfg-name", s.name || "(未命名)"));
  head.appendChild(el("span", "cfg-card-chip", s.transport || "stdio"));
  const connChip = el("span", "cfg-card-chip" + (st.connected ? "" : " off"),
                      st.connected ? ("已连接 · " + (st.tool_count || 0) + " 工具") : (st.error ? "连接失败" : "未连接"));
  head.appendChild(connChip);
  const status = el("span", "tool-cfg-status");
  head.appendChild(status);
  const testBtn = el("button", "btn mini", "测试");
  testBtn.type = "button";
  const delBtn = el("button", "btn mini danger", "删除");
  delBtn.type = "button";
  const saveBtn = el("button", "btn primary tool-cfg-save", "保存");
  saveBtn.type = "button";
  head.appendChild(testBtn); head.appendChild(delBtn); head.appendChild(saveBtn);
  card.appendChild(head);

  const body = el("div", "cfg-card-body");
  const form = el("div", "tool-cfg-params");
  form.appendChild(mcpLine("服务器名称", mcpInput("input", "name", s.name, "tool-param-text"),
                           "只用字母 / 数字 / _ / -，工具名会变成 mcp__<名称>__<工具>"));
  const sel = document.createElement("select");
  sel.dataset.mcpField = "transport";
  sel.className = "tool-param-input";
  [["stdio", "stdio（本地进程）"], ["http", "http（Streamable HTTP）"], ["sse", "sse（旧版 HTTP+SSE）"]]
    .forEach(([v, label]) => {
      const op = document.createElement("option");
      op.value = v; op.textContent = label;
      if ((s.transport || "stdio") === v) op.selected = true;
      sel.appendChild(op);
    });
  sel.addEventListener("change", () => {
    collectMcpDraft();
    _cfgOpenCards.mcp.add(key);
    renderMcpPane();
  });
  form.appendChild(mcpLine("传输方式", sel));
  const en = mcpInput("input", "enabled", s.enabled !== false, "tool-param-check");
  form.appendChild(mcpLine("启用这台服务器", en));
  form.appendChild(mcpLine("备注（可选）", mcpInput("input", "description", s.description, "tool-param-text")));

  const isStdio = (s.transport || "stdio") === "stdio";
  if (isStdio) {
    form.appendChild(mcpLine("启动命令", mcpInput("input", "command", s.command, "tool-param-text"),
                             "如 npx / uvx / python；会由服务端启动并长期保持"));
    const args = mcpInput("textarea", "args", (s.args || []).join("\n"), "tool-param-area");
    args.rows = 3;
    form.appendChild(mcpLine("命令参数（一行一项）", args));
    const env = mcpInput("textarea", "env", mcpFormatPairs(s.env, "="), "tool-param-area");
    env.rows = 3;
    form.appendChild(mcpLine("环境变量（KEY=VALUE，一行一项）", env));
    form.appendChild(mcpLine("工作目录（可选）", mcpInput("input", "cwd", s.cwd, "tool-param-text")));
  } else {
    form.appendChild(mcpLine("服务地址", mcpInput("input", "url", s.url, "tool-param-text"),
                             "http 填 Streamable HTTP 端点；sse 填 /sse 事件流地址"));
    const headers = mcpInput("textarea", "headers", mcpFormatPairs(s.headers, ":"), "tool-param-area");
    headers.rows = 3;
    form.appendChild(mcpLine("请求头（Key: Value，一行一项）", headers,
                             "如 Authorization: Bearer <token>；仅保存在本机 config.json"));
  }
  const to = mcpInput("input", "timeout_seconds",
                      s.timeout_seconds == null ? "" : s.timeout_seconds, "tool-param-num");
  to.type = "number";
  form.appendChild(mcpLine("单台超时（秒，留空用全局）", to));
  body.appendChild(form);

  const state = el("div", "mcp-server-state");
  if (st.error) state.appendChild(el("p", "hint", "✗ " + st.error));
  if (st.tools && st.tools.length) {
    state.appendChild(el("p", "hint", "工具：" + st.tools.join("、")));
  }
  if (!st.connected && !st.error) {
    state.appendChild(el("p", "hint", "保存后点「保存配置」即会重新连接并发现工具；也可单独点「测试」验证配置。"));
  }
  body.appendChild(state);
  card.appendChild(body);

  if (_cfgOpenCards.mcp.has(key)) card.classList.add("expanded");
  head.addEventListener("click", () => {
    if (card.classList.toggle("expanded")) _cfgOpenCards.mcp.add(key);
    else _cfgOpenCards.mcp.delete(key);
  });
  testBtn.addEventListener("click", (e) => { e.stopPropagation(); testMcpServer(i, status, testBtn); });
  delBtn.addEventListener("click", async (e) => {
    e.stopPropagation();
    if (!(await uiConfirm("移除服务器「" + (s.name || "未命名") + "」？保存配置后才会真正写入 config.json。", { title: "移除服务器", danger: true }))) return;
    collectMcpDraft();
    mcpDraft.servers.splice(i, 1);
    renderMcpPane();
    toast("已移除，记得点「保存配置」");
  });
  saveBtn.addEventListener("click", (e) => { e.stopPropagation(); saveMcpServers(status, saveBtn); });
  return card;
}

function collectMcpDraft() {
  if (!mcpDraft) return;
  const wrap = document.getElementById("grp-mcp");
  if (!wrap) return;
  const g = (k) => wrap.querySelector('#mcpGlobalCard [data-mcp-global="' + k + '"]');
  const ge = g("enabled");
  if (ge) mcpDraft.enabled = ge.checked;
  const gt = g("timeout_seconds");
  if (gt) mcpDraft.timeout_seconds = Number(gt.value) || 30;
  const gm = g("max_result_chars");
  if (gm) mcpDraft.max_result_chars = Number(gm.value) || 20000;
  wrap.querySelectorAll(".mcp-server-card").forEach((card) => {
    const s = mcpDraft.servers[Number(card.dataset.index)];
    if (!s) return;
    const v = (k) => mcpVal(card, k);
    s.name = String(v("name") == null ? "" : v("name")).trim();
    s.transport = String(v("transport") || "stdio");
    s.enabled = v("enabled") === true;
    s.description = String(v("description") || "");
    const to = v("timeout_seconds");
    if (to !== undefined && String(to).trim() !== "") s.timeout_seconds = Number(to);
    else delete s.timeout_seconds;
    const isStdio = s.transport === "stdio";
    s.command = isStdio ? String(v("command") || "") : "";
    s.args = isStdio ? String(v("args") || "").split("\n").map((x) => x.trim()).filter(Boolean) : [];
    s.env = isStdio ? mcpPairs(v("env"), "=") : {};
    s.cwd = isStdio ? String(v("cwd") || "") : "";
    s.url = isStdio ? "" : String(v("url") || "");
    s.headers = isStdio ? {} : mcpPairs(v("headers"), ":");
  });
}

async function saveMcpServers(statusEl, btn) {
  collectMcpDraft();
  if (btn) btn.disabled = true;
  if (statusEl) { statusEl.textContent = "保存中…"; statusEl.className = "tool-cfg-status"; }
  try {
    const resp = await fetch("/api/mcp", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      // 只提交表单真正维护的字段：不带回显的 mcpServers，避免后端误判来源
      body: JSON.stringify({ enabled: mcpDraft.enabled,
                             timeout_seconds: mcpDraft.timeout_seconds,
                             max_result_chars: mcpDraft.max_result_chars,
                             servers: mcpDraft.servers || [] }),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok || data.ok === false) {
      const msg = "✗ " + (data.error || "保存失败");
      if (statusEl) { statusEl.textContent = msg; statusEl.className = "tool-cfg-status bad"; }
      toast(msg);
      return;
    }
    // 首次启用 MCP：自动把「本会话」这一半开关也打开（用户仍可手动关掉）
    if (mcpDraft.enabled && agentToolStates.mcp === undefined) {
      agentToolStates.mcp = true;
      saveAgentToolStates();
    }
    await refreshMcpServers(statusEl, null);
    toast("MCP 配置已写入 config.json，工具已重新发现");
  } catch (e) {
    const msg = "✗ 网络错误：" + e.message;
    if (statusEl) { statusEl.textContent = msg; statusEl.className = "tool-cfg-status bad"; }
    toast(msg);
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function refreshMcpServers(statusEl, btn) {
  if (btn) btn.disabled = true;
  if (statusEl) { statusEl.textContent = "正在握手发现工具…"; statusEl.className = "tool-cfg-status"; }
  try {
    const resp = await fetch("/api/mcp/refresh", { method: "POST" });
    const data = await resp.json().catch(() => ({}));
    await loadMcpServers();
    // loadMcpServers 会重建卡片，旧 statusEl 已脱离 DOM —— 取重建后的全局状态位
    const live = document.querySelector("#mcpGlobalCard .tool-cfg-status") || statusEl;
    const failed = (mcpStatus || []).filter((s) => s.error);
    if (live) {
      live.textContent = failed.length ? ("⚠ " + failed.length + " 台连接失败") : "✓ 工具已刷新";
      live.className = "tool-cfg-status " + (failed.length ? "bad" : "ok");
    }
    if (data.ok === false) toast("刷新失败：" + (data.error || "未知错误"));
  } catch (e) {
    if (statusEl) { statusEl.textContent = "✗ 刷新失败：" + e.message; statusEl.className = "tool-cfg-status bad"; }
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function testMcpServer(i, statusEl, btn) {
  collectMcpDraft();
  const srv = mcpDraft.servers[i];
  if (!srv) return;
  if (btn) btn.disabled = true;
  if (statusEl) { statusEl.textContent = "测试中…"; statusEl.className = "tool-cfg-status"; }
  try {
    const resp = await fetch("/api/mcp/test", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ server: srv }),
    });
    const data = await resp.json().catch(() => ({}));
    if (data.ok) {
      const msg = "✓ 连上，发现 " + (data.tools || []).length + " 个工具";
      if (statusEl) { statusEl.textContent = msg; statusEl.className = "tool-cfg-status ok"; }
      toast(msg + ((data.tools || []).length ? "：" + data.tools.slice(0, 5).join("、") : ""));
    } else {
      const msg = "✗ " + (data.error || "连接失败");
      if (statusEl) { statusEl.textContent = msg; statusEl.className = "tool-cfg-status bad"; }
      toast(msg);
    }
  } catch (e) {
    if (statusEl) { statusEl.textContent = "✗ 网络错误：" + e.message; statusEl.className = "tool-cfg-status bad"; }
  } finally {
    if (btn) btn.disabled = false;
  }
}

