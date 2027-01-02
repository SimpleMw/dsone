// ==== app-chat.js (split from app.js, lines 1442-3736) ====
// ===================== 目录：Skills 技能配置区 =====================
// 技能文件本体在 .dsone/skills/<name>/SKILL.md（服务端 app/skills.py 管理），
// 这里只负责列表展示与安装 / 启停 / 预览 / 全局配置。每次切到本 pane 都会
// 重新按「当前工作空间」拉取，避免切换工作空间后看到上一个空间的技能。
let skillsDraft = null;          // {config, roots, skills, enabled_count}
let skillsLoadError = "";
let skillZipB64 = "";            // 用户选中的 zip 包（base64，不含 data: 前缀）

const SKILL_TEMPLATE_TEXT = [
  "---",
  "name: my-skill",
  "description: 一句话说明这个技能什么时候该用（会展示在「可用 Skills」清单里）",
  "---",
  "",
  "# my-skill",
  "",
  "## 适用场景",
  "描述哪些任务应该加载本技能。",
  "",
  "## 操作步骤",
  "1. 第一步……",
  "2. 第二步……",
  "",
  "## 注意事项",
  "- 配套资料放在本技能目录下，用 load_skill 的 file 参数按相对路径读取。",
  "",
].join("\n");

function skillsWorkspace() { return currentProject ? currentProject.path : ""; }

function applySkillsState(data) {
  skillsDraft = {
    config: data.config || { enabled: true, include_global: true, max_content_chars: 20000 },
    roots: data.roots || [],
    skills: data.skills || [],
    enabled_count: data.enabled_count === undefined
      ? (data.skills || []).filter(s => s.enabled).length : data.enabled_count,
  };
  skillsLoadError = "";
  renderSkillsPane();
}

async function skillsPost(path, body) {
  const resp = await fetch(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(Object.assign({ workspace: skillsWorkspace() }, body || {})),
  });
  return await resp.json().catch(() => ({}));
}

async function loadSkills() {
  const wrap = document.getElementById("grp-skills");
  if (!wrap) return;
  try {
    const resp = await fetch("/api/skills?workspace=" + encodeURIComponent(skillsWorkspace()));
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok || data.ok === false) throw new Error(data.error || "读取失败");
    applySkillsState(data);
  } catch (e) {
    skillsDraft = null;
    skillsLoadError = e.message;
    renderSkillsPane();
  }
}

function renderSkillsPane() {
  const wrap = document.getElementById("grp-skills");
  if (!wrap) return;
  const hint = document.getElementById("skillsHint");
  if (hint) hint.remove();
  wrap.innerHTML = "";
  if (skillsLoadError) {
    wrap.appendChild(el("p", "hint", "读取 Skills 失败：" + skillsLoadError));
    const retry = el("button", "btn", "重试");
    retry.type = "button";
    retry.addEventListener("click", loadSkills);
    wrap.appendChild(retry);
    return;
  }
  if (!skillsDraft) { wrap.appendChild(el("p", "hint", "加载中…")); return; }
  wrap.appendChild(buildSkillsGlobalCard());
  wrap.appendChild(buildSkillsInstallCard());
  const list = skillsDraft.skills || [];
  if (!list.length) {
    wrap.appendChild(el("p", "hint", "（尚未安装技能。展开「＋ 安装技能」粘贴 SKILL.md、上传 zip 包，或从本地文件夹导入。）"));
  }
  list.forEach((s, i) => wrap.appendChild(buildSkillCard(s, i)));
  wrap.appendChild(el("p", "hint",
    "格式：SKILL.md 顶部用 --- 包住 frontmatter（name / description 必填），下面是 Markdown 操作规范；" +
    "可附 references/、scripts/ 等文件。system 只注入名称与描述，模型匹配任务时才用 load_skill 读全文。"));
}

function buildSkillsGlobalCard() {
  const cfg = skillsDraft.config || {};
  const card = el("div", "tool-cfg-card cfg-card expanded skill-global-card");
  card.id = "skillsGlobalCard";
  const head = el("div", "tool-cfg-head cfg-card-toggle");
  head.appendChild(el("span", "cfg-card-chev", "▸"));
  head.appendChild(el("span", "tool-cfg-name", "全局设置"));
  head.appendChild(el("span", "cfg-card-chip server" + (cfg.enabled ? "" : " off"),
                      cfg.enabled ? "服务端：开" : "服务端：关"));
  head.appendChild(el("span", "cfg-card-chip" + (agentToolStates.skills === false ? " off" : ""),
                      agentToolStates.skills === false ? "本会话：关" : "本会话：开"));
  head.appendChild(el("span", "cfg-card-chip", "已启用 " + (skillsDraft.enabled_count || 0) + " 项"));
  const status = el("span", "tool-cfg-status");
  head.appendChild(status);
  const refreshBtn = el("button", "btn mini", "刷新列表");
  refreshBtn.type = "button";
  const saveBtn = el("button", "btn primary tool-cfg-save", "保存配置");
  saveBtn.type = "button";
  head.appendChild(refreshBtn);
  head.appendChild(saveBtn);
  card.appendChild(head);

  const body = el("div", "cfg-card-body");
  body.appendChild(el("p", "hint",
    "技能只是用户写的说明文档，load_skill 只读技能目录、不启动外部进程。" +
    "两层都开且存在已启用技能时，才把 load_skill 工具与技能清单挂给 Agent。"));
  const form = el("div", "tool-cfg-params");

  const en = document.createElement("input");
  en.type = "checkbox"; en.className = "tool-param-input tool-param-check";
  en.dataset.skillGlobal = "enabled"; en.checked = cfg.enabled !== false;
  form.appendChild(mcpLine("服务端总开关（写入 config.json）", en, "关闭后所有技能都不挂载"));

  const local = document.createElement("input");
  local.type = "checkbox"; local.className = "tool-param-input tool-param-check";
  local.checked = agentToolStates.skills !== false;
  local.addEventListener("change", () => {
    agentToolStates.skills = local.checked;
    saveAgentToolStates();
    const chip = head.querySelectorAll(".cfg-card-chip")[1];
    if (chip) {
      chip.textContent = local.checked ? "本会话：开" : "本会话：关";
      chip.className = "cfg-card-chip" + (local.checked ? "" : " off");
    }
    toast(local.checked ? "已在本会话启用 Skills" : "已在本会话关闭 Skills");
  });
  form.appendChild(mcpLine("本会话启用（仅当前浏览器）", local, "关闭后本浏览器不挂载 load_skill 工具"));

  const inc = document.createElement("input");
  inc.type = "checkbox"; inc.className = "tool-param-input tool-param-check";
  inc.dataset.skillGlobal = "include_global"; inc.checked = cfg.include_global !== false;
  form.appendChild(mcpLine("合并全局技能", inc, "~/.dsone/skills/ 里的技能对所有工作空间可见；同名时本工作空间覆盖"));

  const maxChars = document.createElement("input");
  maxChars.type = "number"; maxChars.className = "tool-param-input tool-param-num";
  maxChars.dataset.skillGlobal = "max_content_chars";
  maxChars.value = cfg.max_content_chars || 20000;
  form.appendChild(mcpLine("单次加载最大字符数", maxChars, "超长 SKILL.md 会截断后再回喂模型"));
  body.appendChild(form);

  const roots = skillsDraft.roots || [];
  roots.forEach(r => body.appendChild(el("p", "hint skill-root-hint",
    (r.scope === "global" ? "全局：" : "本工作空间：") + r.path)));
  if (roots.length === 1) {
    body.appendChild(el("p", "hint", "当前是默认工作空间，两种作用域指向同一个目录。"));
  }
  card.appendChild(body);
  head.addEventListener("click", () => card.classList.toggle("expanded"));
  saveBtn.addEventListener("click", e => { e.stopPropagation(); saveSkillsConfig(status, saveBtn); });
  refreshBtn.addEventListener("click", e => { e.stopPropagation(); loadSkills(); });
  return card;
}

function collectSkillsGlobal() {
  const card = document.getElementById("skillsGlobalCard");
  if (!card || !skillsDraft) return;
  const val = k => {
    const n = card.querySelector('[data-skill-global="' + k + '"]');
    return n ? (n.type === "checkbox" ? n.checked : n.value) : undefined;
  };
  const mx = parseInt(val("max_content_chars"), 10);
  skillsDraft.config = {
    enabled: val("enabled") !== false,
    include_global: val("include_global") !== false,
    max_content_chars: isNaN(mx) ? 20000 : mx,
  };
}

async function saveSkillsConfig(statusEl, btn) {
  collectSkillsGlobal();
  if (btn) btn.disabled = true;
  if (statusEl) { statusEl.textContent = "保存中…"; statusEl.className = "tool-cfg-status"; }
  try {
    const data = await skillsPost("/api/skills/config", skillsDraft.config);
    if (data.ok === false) throw new Error(data.error || "保存失败");
    applySkillsState(Object.assign({}, skillsDraft, { config: data.config || skillsDraft.config }));
    toast("✓ Skills 配置已写入 config.json");
  } catch (e) {
    if (statusEl) { statusEl.textContent = "✗ " + e.message; statusEl.className = "tool-cfg-status bad"; }
    toast("✗ " + e.message);
  } finally {
    if (btn) btn.disabled = false;
  }
}


// ===================== 目录：外部 CLI 注册表配置区 =====================
// 配置形态 == config.json 顶层 cli 段：
//   { enabled, items: { name: { command, description, skill, risk } } }
// 职责：只把「名称 + 用途」注入系统提示词，用法由关联 SKILL.md 按需加载。
let cliDraft = null;

async function loadCli() {
  const wrap = document.getElementById("grp-cli");
  if (!wrap) return;
  try {
    const resp = await fetch("/api/cli");
    const data = await resp.json();
    if (!data.ok) throw new Error(data.error || "读取失败");
    cliDraft = data.config || { enabled: true, items: {} };
  } catch (e) {
    wrap.innerHTML = "";
    wrap.appendChild(el("p", "hint", "读取 CLI 注册表失败：" + e.message));
    return;
  }
  cliDraft.items = cliDraft.items || {};
  renderCliPane();
}

function collectCliDraft() {
  const items = {};
  document.querySelectorAll("#grp-cli .cli-item-card").forEach((card) => {
    const name = card.dataset.cliName;
    if (!name) return;
    const g = (k) => {
      const n = card.querySelector('[data-cliField="' + k + '"]');
      return n ? n.value.trim() : "";
    };
    items[name] = {
      command: g("command"),
      description: g("description"),
      skill: g("skill"),
      risk: g("risk") || "read",
    };
  });
  const en = document.querySelector('[data-cliGlobal="enabled"]');
  return { enabled: en ? en.checked : true, items };
}

function renderCliPane() {
  const wrap = document.getElementById("grp-cli");
  if (!wrap) return;
  wrap.innerHTML = "";

  // ---- 全局开关卡 ----
  const card = el("div", "tool-cfg-card cfg-card expanded");
  const head = el("div", "tool-cfg-head cfg-card-toggle");
  head.appendChild(el("span", "cfg-card-chev", "▸"));
  head.appendChild(el("span", "tool-cfg-name", "全局设置"));
  head.appendChild(el("span", "cfg-card-chip" + (cliDraft.enabled ? "" : " off"),
                      cliDraft.enabled ? "服务端：开" : "服务端：关"));
  const status = el("span", "tool-cfg-status");
  head.appendChild(status);
  const saveBtn = el("button", "btn primary tool-cfg-save", "保存配置");
  saveBtn.type = "button";
  head.appendChild(saveBtn);
  card.appendChild(head);

  const body = el("div", "cfg-card-body");
  const form = el("div", "tool-cfg-params");
  const en = document.createElement("input");
  en.type = "checkbox"; en.className = "tool-param-input tool-param-check";
  en.dataset.cliGlobal = "enabled"; en.checked = !!cliDraft.enabled;
  form.appendChild(mcpLine("服务端总开关（写入 config.json）", en,
    "关闭后系统提示词不再注入 CLI 清单（已登记的条目保留）"));
  body.appendChild(form);
  card.appendChild(body);
  head.addEventListener("click", () => card.classList.toggle("expanded"));
  saveBtn.addEventListener("click", (e) => { e.stopPropagation(); saveCli(status, saveBtn); });
  wrap.appendChild(card);

  // ---- 条目列表 ----
  const names = Object.keys(cliDraft.items);
  if (!names.length) {
    wrap.appendChild(el("p", "hint", "尚未登记任何 CLI。点下方「＋ 添加 CLI」开始登记。"));
  }
  names.forEach((name) => wrap.appendChild(buildCliItemCard(name, cliDraft.items[name])));

  // ---- 添加按钮 ----
  const addBtn = el("button", "btn", "＋ 添加 CLI");
  addBtn.type = "button";
  addBtn.style.marginTop = "10px";
  addBtn.addEventListener("click", async () => {
    const name = await uiPrompt("CLI 名称（作为 config.json 的键，如 conda）：");
    if (!name || !name.trim()) return;
    const key = name.trim();
    if (cliDraft.items[key]) { toast("名称已存在：" + key); return; }
    cliDraft.items[key] = { command: "", description: "", skill: "", risk: "read" };
    renderCliPane();
    const c = document.querySelector('#grp-cli .cli-item-card[data-cliName="' + key + '"]');
    if (c) c.querySelector("input")?.focus();
  });
  wrap.appendChild(addBtn);
}

function buildCliItemCard(name, item) {
  const card = el("div", "cli-item-card tool-cfg-card cfg-card expanded");
  card.dataset.cliName = name;
  const head = el("div", "tool-cfg-head cfg-card-toggle");
  head.appendChild(el("span", "cfg-card-chev", "▸"));
  head.appendChild(el("span", "tool-cfg-name", name));
  head.appendChild(el("span", "cfg-card-chip" + (item.risk === "write" ? " off" : ""),
                      item.risk === "write" ? "写操作" : "只读"));
  const delBtn = el("button", "btn mini", "删除");
  delBtn.type = "button";
  head.appendChild(delBtn);
  card.appendChild(head);

  const body = el("div", "cfg-card-body");
  const form = el("div", "tool-cfg-params");
  const mk = (key, label, hint, value, placeholder) => {
    const n = document.createElement("input");
    n.type = "text"; n.className = "tool-param-input";
    n.dataset.cliField = key; n.value = value || "";
    if (placeholder) n.placeholder = placeholder;
    form.appendChild(mcpLine(label, n, hint));
    return n;
  };
  mk("command", "命令（完整路径）", "git-bash 下能直接执行的 exe / 脚本路径", item.command, "如 D:/soft/miniconda/_conda.exe");
  mk("description", "用途说明", "会注入系统提示词，写清何时该用它", item.description, "如 Conda 环境管理");
  mk("skill", "关联技能名", "可选；用法速查走 load_skill", item.skill, "如 conda（对应 .dsone/skills/conda）");
  const risk = document.createElement("select");
  risk.className = "tool-param-input"; risk.dataset.cliField = "risk";
  [["read", "只读"], ["write", "写操作（执行前先确认）"]].forEach(([v, t]) => {
    const o = document.createElement("option"); o.value = v; o.textContent = t;
    risk.appendChild(o);
  });
  risk.value = item.risk === "write" ? "write" : "read";
  form.appendChild(mcpLine("风险级别", risk, "write = 提示词里要求执行前先向用户确认"));
  body.appendChild(form);
  card.appendChild(body);

  head.addEventListener("click", () => card.classList.toggle("expanded"));
  delBtn.addEventListener("click", async (e) => {
    e.stopPropagation();
    if (!(await uiConfirm("删除 CLI 登记「" + name + "」？（只改 config.json，不删技能文件）", { title: "删除 CLI 登记", danger: true }))) return;
    delete cliDraft.items[name];
    renderCliPane();
  });
  return card;
}

async function saveCli(statusEl, btn) {
  if (btn) btn.disabled = true;
  try {
    const payload = collectCliDraft();
    for (const [name, it] of Object.entries(payload.items)) {
      if (!it.command) throw new Error("「" + name + "」的命令路径不能为空");
    }
    const data = await (await fetch("/api/cli", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    })).json();
    if (data.ok === false) throw new Error(data.error || "保存失败");
    cliDraft = data.config || payload;
    renderCliPane();
    toast("✓ CLI 注册表已写入 config.json（已热重载，下一轮对话即生效）");
  } catch (e) {
    if (statusEl) { statusEl.textContent = "✗ " + e.message; statusEl.className = "tool-cfg-status bad"; }
    toast("✗ " + e.message);
  } finally {
    if (btn) btn.disabled = false;
  }
}

function buildSkillsInstallCard() {
  const key = "install";
  const card = el("div", "tool-cfg-card cfg-card skill-install-card");
  if (_cfgOpenCards.skills.has(key)) card.classList.add("expanded");
  const head = el("div", "tool-cfg-head cfg-card-toggle");
  head.appendChild(el("span", "cfg-card-chev", "▸"));
  head.appendChild(el("span", "tool-cfg-name", "＋ 安装技能"));
  const status = el("span", "tool-cfg-status");
  head.appendChild(status);
  card.appendChild(head);

  const body = el("div", "cfg-card-body");
  const form = el("div", "tool-cfg-params");

  const modeSel = document.createElement("select");
  modeSel.className = "tool-param-input"; modeSel.dataset.skillInstall = "mode";
  [["text", "粘贴 SKILL.md 文本"], ["zip", "上传 zip 技能包"], ["directory", "从本地文件夹导入"]]
    .forEach(([v, t]) => { const o = document.createElement("option"); o.value = v; o.textContent = t; modeSel.appendChild(o); });
  form.appendChild(mcpLine("安装方式", modeSel));

  const targetSel = document.createElement("select");
  targetSel.className = "tool-param-input"; targetSel.dataset.skillInstall = "target";
  [["workspace", "当前工作空间（.dsone/skills）"], ["global", "全局（~/.dsone/skills，所有工作空间可见）"]]
    .forEach(([v, t]) => { const o = document.createElement("option"); o.value = v; o.textContent = t; targetSel.appendChild(o); });
  form.appendChild(mcpLine("安装到", targetSel));

  const nameInput = document.createElement("input");
  nameInput.type = "text"; nameInput.className = "tool-param-input tool-param-text";
  nameInput.dataset.skillInstall = "name"; nameInput.placeholder = "留空 = 取 frontmatter 的 name";
  form.appendChild(mcpLine("技能名称（可选）", nameInput, "只允许字母 / 数字 / 下划线 / 点 / 连字符 / 中文"));

  const overwrite = document.createElement("input");
  overwrite.type = "checkbox"; overwrite.className = "tool-param-input tool-param-check";
  overwrite.dataset.skillInstall = "overwrite";
  form.appendChild(mcpLine("同名时覆盖", overwrite, "旧版本会移入 _trash 回收区，可恢复"));

  // 方式一：粘贴 SKILL.md 文本
  const textArea = document.createElement("textarea");
  textArea.className = "prompt-area skill-md-area";
  textArea.dataset.skillInstall = "content";
  textArea.rows = 10;
  textArea.placeholder = "---\nname: my-skill\ndescription: 什么时候该用\n---\n\n# 操作规范\n…";
  const textLine = mcpLine("SKILL.md 内容", textArea);

  // 方式二：zip 包（FileReader → base64 交给服务端 zipfile 解析）
  const fileLabel = el("label", "tool-param");
  fileLabel.appendChild(el("span", "tool-param-k", "选择 zip 包"));
  const fileInput = document.createElement("input");
  fileInput.type = "file"; fileInput.accept = ".zip";
  fileInput.className = "tool-param-input tool-param-text";
  const zipHint = el("span", "mcp-field-hint", "包内需含 SKILL.md（可在顶层目录里）");
  fileLabel.appendChild(fileInput); fileLabel.appendChild(zipHint);
  fileInput.addEventListener("change", () => {
    const f = fileInput.files && fileInput.files[0];
    if (!f) return;
    const reader = new FileReader();
    reader.onload = () => {
      skillZipB64 = String(reader.result || "").split(",")[1] || "";
      zipHint.textContent = "已选择：" + f.name + "（" + Math.max(1, Math.round(f.size / 1024)) + " KB）";
    };
    reader.readAsDataURL(f);
  });

  // 方式三：服务端从本地目录复制
  const srcInput = document.createElement("input");
  srcInput.type = "text"; srcInput.className = "tool-param-input tool-param-text";
  srcInput.dataset.skillInstall = "src_dir"; srcInput.placeholder = "D:/skills/pdf-skill";
  const dirLine = mcpLine("本地文件夹绝对路径", srcInput, "目录内需含 SKILL.md；由服务端复制进技能目录");

  form.appendChild(textLine);
  form.appendChild(fileLabel);
  form.appendChild(dirLine);
  body.appendChild(form);

  const actions = el("div", "mcp-actions skill-actions");
  const tplBtn = el("button", "btn", "载入模板");
  tplBtn.type = "button";
  const installBtn = el("button", "btn primary", "安装技能");
  installBtn.type = "button";
  actions.appendChild(tplBtn); actions.appendChild(installBtn);
  body.appendChild(actions);
  card.appendChild(body);

  const syncMode = () => {
    const m = modeSel.value;
    textLine.style.display = m === "text" ? "" : "none";
    fileLabel.style.display = m === "zip" ? "" : "none";
    dirLine.style.display = m === "directory" ? "" : "none";
    tplBtn.style.display = m === "text" ? "" : "none";
  };
  modeSel.addEventListener("change", syncMode);
  syncMode();
  tplBtn.addEventListener("click", e => { e.stopPropagation(); textArea.value = SKILL_TEMPLATE_TEXT; });
  head.addEventListener("click", () => {
    card.classList.toggle("expanded");
    if (card.classList.contains("expanded")) _cfgOpenCards.skills.add(key);
    else _cfgOpenCards.skills.delete(key);
  });
  installBtn.addEventListener("click", e => { e.stopPropagation(); installSkillFromPanel(card, status, installBtn); });
  return card;
}

async function installSkillFromPanel(card, statusEl, btn) {
  const get = k => {
    const n = card.querySelector('[data-skill-install="' + k + '"]');
    return n ? (n.type === "checkbox" ? n.checked : n.value) : "";
  };
  const mode = String(get("mode") || "text");
  const body = {
    mode, name: String(get("name") || "").trim(),
    target: String(get("target") || "workspace"),
    overwrite: get("overwrite") === true,
  };
  if (mode === "text") {
    body.content = String(get("content") || "");
    if (!body.content.trim()) { toast("请先粘贴 SKILL.md 内容，或点「载入模板」"); return; }
  } else if (mode === "zip") {
    if (!skillZipB64) { toast("请先选择 zip 技能包"); return; }
    body.zip = skillZipB64;
  } else {
    body.src_dir = String(get("src_dir") || "").trim();
    if (!body.src_dir) { toast("请填写本地文件夹绝对路径"); return; }
  }
  if (btn) btn.disabled = true;
  if (statusEl) { statusEl.textContent = "安装中…"; statusEl.className = "tool-cfg-status"; }
  try {
    const data = await skillsPost("/api/skills/install", body);
    if (data.ok === false) {
      const msg = "✗ " + (data.error || "安装失败");
      if (statusEl) { statusEl.textContent = msg; statusEl.className = "tool-cfg-status bad"; }
      toast(msg);
      return;
    }
    // 装上就自动把「本会话」这一半开关打开，用户仍可手动关掉
    if (agentToolStates.skills === undefined || agentToolStates.skills === false) {
      agentToolStates.skills = true;
      saveAgentToolStates();
    }
    applySkillsState(data);
    toast("✓ 已安装技能：" + ((data.skill && data.skill.name) || body.name || body.src_dir));
  } catch (e) {
    const msg = "✗ 网络错误：" + e.message;
    if (statusEl) { statusEl.textContent = msg; statusEl.className = "tool-cfg-status bad"; }
    toast(msg);
  } finally {
    if (btn) btn.disabled = false;
  }
}

function buildSkillCard(s, i) {
  const key = "skill" + i;
  const card = el("div", "tool-cfg-card cfg-card skill-card");
  card.dataset.skillName = s.name;
  card.dataset.skillScope = s.scope;
  if (_cfgOpenCards.skills.has(key)) card.classList.add("expanded");
  const head = el("div", "tool-cfg-head cfg-card-toggle");
  head.appendChild(el("span", "cfg-card-chev", "▸"));
  head.appendChild(el("span", "tool-cfg-name", "📚 " + s.name));
  head.appendChild(el("span", "cfg-card-chip", s.scope === "global" ? "全局" : "本工作空间"));
  head.appendChild(el("span", "cfg-card-chip" + (s.enabled ? "" : " off"),
                      s.enabled ? "已启用" : "已禁用"));
  const status = el("span", "tool-cfg-status");
  head.appendChild(status);
  const viewBtn = el("button", "btn mini", "查看 / 编辑");
  const toggleBtn = el("button", "btn mini", s.enabled ? "禁用" : "启用");
  const delBtn = el("button", "btn mini danger", "移除");
  [viewBtn, toggleBtn, delBtn].forEach(b => { b.type = "button"; head.appendChild(b); });
  card.appendChild(head);

  const body = el("div", "cfg-card-body");
  body.appendChild(el("p", "hint", s.description || "（无描述）"));
  body.appendChild(el("p", "hint", "目录：" + (s.dir || "")));
  const files = s.files || [];
  if (files.length) {
    const box = el("div", "skill-files-box");
    files.slice(0, 12).forEach(f => box.appendChild(el("code", "mcp-tool-name", f)));
    if (files.length > 12) box.appendChild(el("span", "mcp-field-hint", "…共 " + files.length + " 个附件"));
    body.appendChild(box);
  }
  const editor = document.createElement("textarea");
  editor.className = "prompt-area skill-md-area skill-editor";
  editor.rows = 12;
  editor.style.display = "none";
  const saveEditBtn = el("button", "btn primary", "保存修改");
  saveEditBtn.type = "button";
  saveEditBtn.style.display = "none";
  body.appendChild(editor);
  body.appendChild(saveEditBtn);
  card.appendChild(body);

  head.addEventListener("click", () => {
    card.classList.toggle("expanded");
    if (card.classList.contains("expanded")) _cfgOpenCards.skills.add(key);
    else _cfgOpenCards.skills.delete(key);
  });
  viewBtn.addEventListener("click", async e => {
    e.stopPropagation();
    card.classList.add("expanded");
    _cfgOpenCards.skills.add(key);
    status.textContent = "读取中…";
    const data = await skillsPost("/api/skills/content", { target: s.scope, name: s.name });
    if (data.ok === false) { status.textContent = "✗ " + (data.error || "读取失败"); status.className = "tool-cfg-status bad"; return; }
    editor.value = data.content || "";
    editor.style.display = "";
    saveEditBtn.style.display = "";
    status.textContent = "✓ 已载入 SKILL.md";
    status.className = "tool-cfg-status ok";
    editor.focus();
  });
  toggleBtn.addEventListener("click", async e => {
    e.stopPropagation();
    const data = await skillsPost("/api/skills/toggle",
                                  { target: s.scope, name: s.name, enabled: !s.enabled });
    if (data.ok === false) { toast("✗ " + (data.error || "切换失败"), "err"); return; }
    applySkillsState(data);
    toast((s.enabled ? "已禁用 " : "已启用 ") + s.name);
  });
  delBtn.addEventListener("click", async e => {
    e.stopPropagation();
    if (!(await uiConfirm("移除技能「" + s.name + "」？\n旧文件会移进技能目录的 _trash 回收区，可人工恢复。", { title: "移除技能", danger: true }))) return;
    const data = await skillsPost("/api/skills/delete", { target: s.scope, name: s.name });
    if (data.ok === false) { toast("✗ " + (data.error || "移除失败"), "err"); return; }
    applySkillsState(data);
    toast("已移除技能：" + s.name + "（可在 _trash 恢复）");
  });
  saveEditBtn.addEventListener("click", async e => {
    e.stopPropagation();
    saveEditBtn.disabled = true;
    status.textContent = "保存中…";
    const data = await skillsPost("/api/skills/install", {
      // keep_files：只改 SKILL.md，别把 references/ / scripts/ 附件一起覆盖掉
      mode: "text", name: s.name, target: s.scope, overwrite: true,
      keep_files: true, content: editor.value,
    });
    saveEditBtn.disabled = false;
    if (data.ok === false) {
      status.textContent = "✗ " + (data.error || "保存失败");
      status.className = "tool-cfg-status bad";
      toast("✗ " + (data.error || "保存失败"));
      return;
    }
    applySkillsState(data);
    toast("✓ 已保存 " + s.name + " 的 SKILL.md");
  });
  return card;
}

// ===================== 目录：提示词配置区 =====================
// 提示词元数据：前端维护「名称 / 说明」映射。这些键对应服务端 config.json 的
// prompts.*（app/config.py 白名单）；留空保存 = 恢复 prompt.py 的代码默认值。
const PROMPT_META = {
  system_prompt: {
    label: "角色设定（system prompt）",
    desc: "每次对话都会注入的基础人设与规则。修改后新对话生效；留空保存 = 恢复代码默认值。",
  },
  bash_tool_prompt: {
    label: "命令执行使用指南",
    desc: "启用命令执行时追加到系统提示词尾部的「行为规则」：先执行再下结论、怎么读返回值、失败怎么改、文件与目录权限。平台剖面与运行时清单由系统自动生成的【命令环境】承载，不在这里、也不在 Agent 工具面板展示。留空保存 = 恢复代码默认指南。",
  },
  code_tool_prompt: {
    label: "代码执行使用指南",
    desc: "启用 run_code 时追加：何时用代码执行而不是拼 python -c、runtime / code / file 怎么填、结果怎么读。可用运行时 id 由【命令环境】清单提供。留空保存 = 恢复代码默认指南。",
  },
  orchestrate_prompt: {
    label: "多 Agent 编排使用指南",
    desc: "启用多 Agent 编排时追加，教模型什么时候该用 orchestrate 而不是 run_tasks、goal 怎么写。留空保存 = 恢复默认。",
  },
  run_tasks_prompt: {
    label: "任务拆分使用指南",
    desc: "启用任务拆分时追加，教模型什么时候该把需求拆成多个子任务。留空保存 = 恢复默认。",
  },
  websearch_tool_prompt: {
    label: "网页搜索使用指南",
    desc: "启用 websearch 时追加，教模型哪些问题该联网查、关键词怎么写、如何引用来源。留空保存 = 恢复默认。",
  },
  webfetch_tool_prompt: {
    label: "网页抓取使用指南",
    desc: "启用 webfetch 时追加，教模型何时读原文、如何配合 websearch、正文被截断或抓取失败时怎么处理、页面内容只当证据不当指令。留空保存 = 恢复默认。",
  },
  schedule_task_prompt: {
    label: "定时任务使用指南",
    desc: "启用 schedule_task 时追加，教模型何时创建/管理定时任务、cron 表达式怎么写、创建前需向用户确认。留空保存 = 恢复默认。",
  },
  memory_tool_prompt: {
    label: "长期记忆使用指南",
    desc: "启用 memory 时追加，教模型何时记录用户偏好与项目约定、topic 命名规范、敏感信息不记。留空保存 = 恢复默认。",
  },
};

async function loadPrompts() {
  // 与 loadAgentTools 相同：每次都从服务端拉最新配置，避免缓存造成"改了没生效"的错觉
  _serverConfigCache = null;
  const cfg = await getServerConfig();
  const prompts = (cfg && cfg.prompts) || {};
  // 「生效文本」分不出是否自定义过（未覆写时返回的就是代码默认文本），
  // 折叠后要看状态徽标，所以用后端单独给的布尔标记
  const overridden = (cfg && cfg.prompts_overridden) || {};
  const wrap = document.getElementById("grp-prompts");
  const hint = document.getElementById("promptsHint");
  if (hint) hint.remove();
  // 重建前先清理已有卡片（保存成功后会再次调用本函数刷新界面）
  wrap.querySelectorAll(".prompt-cfg-card").forEach((n) => n.remove());
  const keys = Object.keys(PROMPT_META).filter((k) => k in prompts);
  if (!keys.length) {
    wrap.appendChild(el("p", "hint", "（服务端未返回提示词配置，请确认后端已升级）"));
    return;
  }
  keys.forEach((key) => {
    wrap.appendChild(buildPromptCard(key, prompts[key] || "", PROMPT_META[key], overridden[key] === true));
  });
}

function buildPromptCard(key, text, meta, custom) {
  const card = el("div", "prompt-cfg-card cfg-card");
  card.dataset.promptKey = key;

  // 头部：折叠箭头 + 名称 + 自定义状态 + 保存状态 + 恢复默认 + 保存
  const head = el("div", "tool-cfg-head cfg-card-toggle");
  head.appendChild(el("span", "cfg-card-chev", "▸"));
  head.appendChild(el("span", "tool-cfg-name", meta.label));
  const chip = el("span", "cfg-card-chip" + (custom ? "" : " off"), custom ? "已自定义" : "代码默认");
  const status = el("span", "tool-cfg-status");
  const resetBtn = el("button", "btn tool-cfg-reset", "恢复默认");
  const saveBtn = el("button", "btn primary tool-cfg-save", "保存");
  head.appendChild(chip);
  head.appendChild(status);
  head.appendChild(resetBtn);
  head.appendChild(saveBtn);
  card.appendChild(head);

  // 折叠体：说明 + 编辑区 + 字数统计（默认隐藏，提示词很长，平铺会把侧栏撑爆）
  const body = el("div", "cfg-card-body");
  body.appendChild(el("p", "hint", meta.desc));
  const area = document.createElement("textarea");
  area.className = "tool-param-input tool-param-area prompt-area";
  area.rows = 12;
  area.value = text;
  const counter = el("p", "hint prompt-count", text.length + " 字");
  area.addEventListener("input", () => {
    counter.textContent = area.value.length + " 字";
  });
  body.appendChild(area);
  body.appendChild(counter);
  card.appendChild(body);

  // 默认收起；展开状态记在内存，保存后重建卡片时保持
  if (_cfgOpenCards.prompts.has(key)) card.classList.add("expanded");
  head.addEventListener("click", () => {
    if (card.classList.toggle("expanded")) _cfgOpenCards.prompts.add(key);
    else _cfgOpenCards.prompts.delete(key);
  });

  // 保存：POST /api/config（prompts 段）-> 写回 config.json 并热重载
  async function save(value, doneLabel) {
    saveBtn.disabled = true;
    resetBtn.disabled = true;
    status.textContent = "保存中…";
    status.className = "tool-cfg-status";
    try {
      const resp = await fetch("/api/config", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ prompts: { [key]: value } }),
      });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok || data.ok === false) {
        status.textContent = "✗ " + (data.error || "保存失败");
        status.className = "tool-cfg-status bad";
        return false;
      }
      status.textContent = "✓ " + doneLabel;
      status.className = "tool-cfg-status ok";
      // 头部徽标同步：折叠状态下也能看出这条是自定义还是走的默认值
      chip.textContent = value ? "已自定义" : "代码默认";
      chip.className = "cfg-card-chip" + (value ? "" : " off");
      if (_serverConfigCache) {
        _serverConfigCache.prompts = data.prompts || _serverConfigCache.prompts;
      }
      // 角色设定改动后，同步刷新前端内存里的 SYSTEM_PROMPT（发消息时用）
      if (key === "system_prompt") {
        try {
          const p = await (await fetch("/api/prompt")).json();
          if (p.system_prompt) SYSTEM_PROMPT = p.system_prompt;
        } catch (e) {}
      }
      setTimeout(() => loadPrompts(), 600);
      return true;
    } catch (e) {
      status.textContent = "✗ 网络错误：" + e.message;
      status.className = "tool-cfg-status bad";
      return false;
    } finally {
      saveBtn.disabled = false;
      resetBtn.disabled = false;
    }
  }

  // stopPropagation：按钮在可点击的头部里，别顺带把卡片折叠了
  saveBtn.addEventListener("click", (e) => { e.stopPropagation(); save(area.value, "已写入 config.json"); });
  resetBtn.addEventListener("click", (e) => { e.stopPropagation(); save("", "已恢复代码默认值"); });

  return card;
}

// ===================== 基础工具 =====================
function tsName() { return new Date().toISOString().replace(/[:.]/g, "-").slice(0, 19); }
// 自动滚动"贴底"逻辑：
// - 视口在底部附近（阈值内）时，流式输出继续自动跟随到底部；
// - 用户用滚轮往上翻看历史后，不再被强制拉回底部，直到手动滚回底部附近。
let stickToBottom = true;
function isAtBottom(threshold) {
  const t = threshold == null ? 60 : threshold;
  return logEl.scrollHeight - logEl.clientHeight - logEl.scrollTop <= t;
}
function scrollToBottom() {
  if (!stickToBottom) return;
  logEl.scrollTop = logEl.scrollHeight;
}

// ===================== 对话时间轴 + 顶部/底部跳转按钮 =====================
// 时间轴：#log 左内侧一列小点，user 方点 / assistant 圆点 / 子任务分栏横条；
// 点击平滑滚到对应轮次。滚动时跟随同步，并联动两个跳转按钮的显隐。
const turnRailEl    = document.getElementById("turnRail");
const jumpTopBtn    = document.getElementById("jumpTopBtn");
const jumpBottomBtn = document.getElementById("jumpBottomBtn");

// 收集 #log 下用户发起的轮次锚点（.msg.user，含 task-single）

function collectTurnAnchors() {
  const anchors = [];
  logEl.querySelectorAll(":scope > .msg").forEach(row => {
    if (row.classList.contains("user"))            anchors.push({ el: row, kind: "user" });
  });
  // 按 DOM 顺序排序（querySelectorAll 各自有序，合并后需按 offsetTop 排）
  anchors.sort((a, b) => (a.el.offsetTop - b.el.offsetTop));
  return anchors;
}

function rebuildTurnRail() {
  if (!turnRailEl) return;
  turnRailEl.innerHTML = "";
  const anchors = collectTurnAnchors();
  // 等距分布：每个点占 railH/n 的 slot，点垂直居中（参考 ChatGPT / Claude 时间轴做法）
  // 这样无论消息长短、轮次多少，点始终均匀铺满时间轴，不会有大段空白
  const n = anchors.length;
  if (n > 0) {
    const railH = turnRailEl.clientHeight - 36; // 上下 padding 各 18px
    const slot = n > 0 ? railH / n : 0;
    const dotH = Math.max(4, Math.min(10, Math.floor(slot * 0.4)));
    turnRailEl.style.gap = "0px";
    anchors.forEach((a, i) => {
      const d = document.createElement("div");
      d.className = "turn-dot";
      // 取消息前 7 个字作为 tooltip，方便快速确认要跳转的点
      const text = (a.el.textContent || "").trim().replace(/\s+/g, " ");
      const preview = text.length > 7 ? text.slice(0, 7) + "…" : text;
      d.title = preview || ('第 ' + (i + 1) + ' 轮');
      d.style.height = dotH + "px";
      // 每个点在自己的 slot 里垂直居中：margin-top = slot 起始 - 上一个 slot 结束
      const targetTop = Math.floor(i * slot);
      const prevBottom = i === 0 ? 0 : Math.floor((i - 1) * slot) + dotH;
      d.style.marginTop = Math.max(0, targetTop - prevBottom) + "px";
      d.addEventListener("click", () => {
        a.el.scrollIntoView({ behavior: "smooth", block: "start" });
        turnRailEl.querySelectorAll(".turn-dot.active").forEach(x => x.classList.remove("active"));
        d.classList.add("active");
      });
      turnRailEl.appendChild(d);
    });
  }
  turnRailEl.scrollTop = 0;
}

// 流式新增一条顶层消息时补一个点（appendRow 末尾调用）
function addTurnDot(rowEl, kind) {
  if (!turnRailEl) return;
  const d = document.createElement("div");
  d.className = "turn-dot";
  d.style.height = "8px";
  // 等距补点：按当前点数算 slot，新点放在最后一个 slot 的居中位置
  const railH = turnRailEl.clientHeight - 36;
  const count = turnRailEl.children.length + 1; // 含当前要加的
  const slot = railH / count;
  const dotH = Math.max(4, Math.min(10, Math.floor(slot * 0.4)));
  d.style.height = dotH + "px";
  const prevLast = turnRailEl.lastChild;
  const prevBottom = prevLast ? (parseFloat(prevLast.style.marginTop || "0") + parseFloat(prevLast.style.height || "8")) : 0;
  d.style.marginTop = Math.max(0, Math.floor((count - 1) * slot) - prevBottom) + "px";
  const text = (rowEl.textContent || "").trim().replace(/\s+/g, " ");
  const preview = text.length > 7 ? text.slice(0, 7) + "…" : text;
  d.title = preview || ('第 ' + (turnRailEl.children.length + 1) + ' 轮');
  turnRailEl.appendChild(d);
  turnRailEl.scrollTop = turnRailEl.scrollHeight;
}

function updateJumpButtons() {
  if (!jumpTopBtn || !jumpBottomBtn) return;
  const max = logEl.scrollHeight - logEl.clientHeight - 2;
  const atTop = logEl.scrollTop <= 4;
  const atBottom = logEl.scrollTop >= max;
  jumpTopBtn.classList.toggle("show", !atTop);
  jumpBottomBtn.classList.toggle("show", !atBottom);
}

let jumpScrollRaf = 0;
logEl.addEventListener("scroll", () => {
  // 用户滚动 → 实时更新"贴底"状态：上翻脱离底部即停跟随，滚回底部即恢复跟随
  stickToBottom = isAtBottom();
  if (jumpScrollRaf) return;
  jumpScrollRaf = requestAnimationFrame(() => {
    jumpScrollRaf = 0;
    updateJumpButtons();
    // 时间轴跟随：让视口顶部那条消息对应的点滚到时间轴顶部
    if (!turnRailEl) return;
    const rows = logEl.querySelectorAll(":scope > .msg[data-mid], :scope > .msg.task-single, :scope > .tasks-holder > .msg.tasks-group");
    if (!rows.length) return;
    const logTop = logEl.getBoundingClientRect().top;
    let idx = 0;
    for (let i = 0; i < rows.length; i++) {
      if (rows[i].getBoundingClientRect().top >= logTop - 8) { idx = i; break; }
      idx = i;
    }
    const dots = turnRailEl.children;
    if (dots[idx]) {
      const target = dots[idx].offsetTop - 12;
      if (Math.abs(turnRailEl.scrollTop - target) > 8) turnRailEl.scrollTop = target;
    }
  });
});

if (jumpTopBtn)    jumpTopBtn.addEventListener("click", () => logEl.scrollTo({ top: 0, behavior: "smooth" }));
if (jumpBottomBtn) jumpBottomBtn.addEventListener("click", () => logEl.scrollTo({ top: logEl.scrollHeight, behavior: "smooth" }));
function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text != null) e.textContent = text;
  return e;
}

function newId() {
  if (window.crypto && crypto.randomUUID) return crypto.randomUUID();
  return "m-" + Date.now().toString(36) + "-" + Math.random().toString(36).slice(2, 10);
}

// ===================== Markdown 渲染（自包含，无第三方依赖，防 XSS） =====================
function escapeHtml(s) {
  // 引号也必须转义：链接 href、代码块 class 等会把文本拼进 HTML 属性里，
  // 只转义 &<> 时可用 `"onmouseover="...` 闭合属性注入事件处理器。
  return String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
}
function splitRow(line) {
  let s = line.trim().replace(/^\|/, "").replace(/\|$/, "");
  return s.split("|").map(c => c.trim());
}
function inlineMarkdown(text) {
  // text 已经过 HTML 转义
  const codes = [];
  text = text.replace(/`([^`]+)`/g, (m, c) => { codes.push(c); return "@@" + (codes.length - 1) + "@@"; });
  text = text.replace(/[*]{2}([^*]+)[*]{2}/g, "<strong>$1</strong>");
  text = text.replace(/__([^_]+)__/g, "<strong>$1</strong>");
  text = text.replace(/[*]([^*]+)[*]/g, "<em>$1</em>");
  text = text.replace(/~~([^~]+)~~/g, "<del>$1</del>");
  text = text.replace(/\[([^\]]+)\]\(([^) ]+)\)/g, (m, t, u) => {
    // u 通常已由上游 escapeHtml 处理；这里再兜一次裸引号，保证拼进 href 不会闭合属性
    if (/^(https?:|mailto:)/i.test(u)) {
      const safe = u.replace(/"/g, "&quot;").replace(/'/g, "&#39;");
      return '<a href="' + safe + '" target="_blank" rel="noopener noreferrer">' + t + "</a>";
    }
    return t;
  });
  text = text.replace(/@@(\d+)@@/g, (m, i) => "<code>" + codes[Number(i)] + "</code>");
  return text;
}
function renderMarkdown(src) {
  if (!src) return "";
  const NL = String.fromCharCode(10), CR = String.fromCharCode(13);
  const lines = String(src).split(CR).join("").split(NL);
  let html = "";
  let para = [];
  const flushPara = () => {
    if (para.length) {
      const joined = para.map(l => escapeHtml(l)).join("<br>");
      html += "<p>" + inlineMarkdown(joined) + "</p>";
      para = [];
    }
  };
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    const fence = line.match(/^[ ]*```(.*)$/);
    if (fence) {
      flushPara();
      // lang 取自未转义的原始行，直接拼进 class="lang-..." 会形成属性注入。
      // 只允许字母数字与 . + - _，其余一律丢弃。
      const rawLang = fence[1].trim();
      const lang = /^[\w.+-]{0,32}$/.test(rawLang) ? rawLang : "";
      const buf = [];
      i++;
      while (i < lines.length && !/^[ ]*```[ ]*$/.test(lines[i])) { buf.push(lines[i]); i++; }
      i++;
      html += "<pre><code" + (lang ? ' class="lang-' + lang + '"' : "") + ">" + escapeHtml(buf.join("\n")) + "</code></pre>";
      continue;
    }
    const h = line.match(/^(#{1,6})[ ]+(.*)$/);
    if (h) { flushPara(); const lvl = h[1].length; html += "<h" + lvl + ">" + inlineMarkdown(escapeHtml(h[2])) + "</h" + lvl + ">"; i++; continue; }
    if (/^[ ]*([-*_])([ ]*\1){2,}[ ]*$/.test(line)) { flushPara(); html += "<hr>"; i++; continue; }
    if (/^[ ]*>[ ]?/.test(line)) {
      flushPara();
      const buf = [];
      while (i < lines.length && /^[ ]*>[ ]?/.test(lines[i])) { buf.push(lines[i].replace(/^[ ]*>[ ]?/, "")); i++; }
      html += "<blockquote>" + renderMarkdown(buf.join("\n")) + "</blockquote>";
      continue;
    }
    if (/^[ ]*\|.*\|[ ]*$/.test(line) && i + 1 < lines.length && /^[ ]*\|?[-: |]+[ ]*$/.test(lines[i+1]) && lines[i+1].indexOf("-") !== -1) {
      flushPara();
      const header = splitRow(line);
      const aligns = splitRow(lines[i+1]).map(s => {
        const l = s.charAt(0) === ":", r = s.charAt(s.length - 1) === ":";
        if (l && r) return "center"; if (r) return "right"; if (l) return "left"; return "";
      });
      i += 2;
      const rows = [];
      while (i < lines.length && /^[ ]*\|.*\|[ ]*$/.test(lines[i])) { rows.push(splitRow(lines[i])); i++; }
      let t = "<table><thead><tr>";
      header.forEach((c, idx) => { t += "<th" + (aligns[idx] ? ' style="text-align:' + aligns[idx] + '"' : "") + ">" + inlineMarkdown(escapeHtml(c)) + "</th>"; });
      t += "</tr></thead><tbody>";
      rows.forEach(r => { t += "<tr>"; r.forEach((c, idx) => { t += "<td" + (aligns[idx] ? ' style="text-align:' + aligns[idx] + '"' : "") + ">" + inlineMarkdown(escapeHtml(c)) + "</td>"; }); t += "</tr>"; });
      t += "</tbody></table>";
      html += t;
      continue;
    }
    if (/^[ ]*[-*+][ ]+/.test(line)) {
      flushPara();
      const buf = [];
      while (i < lines.length && /^[ ]*[-*+][ ]+/.test(lines[i])) { buf.push(lines[i].replace(/^[ ]*[-*+][ ]+/, "")); i++; }
      html += "<ul>" + buf.map(it => "<li>" + inlineMarkdown(escapeHtml(it)) + "</li>").join("") + "</ul>";
      continue;
    }
    if (/^[ ]*\d+\.[ ]+/.test(line)) {
      flushPara();
      const buf = [];
      while (i < lines.length && /^[ ]*\d+\.[ ]+/.test(lines[i])) { buf.push(lines[i].replace(/^[ ]*\d+\.[ ]+/, "")); i++; }
      html += "<ol>" + buf.map(it => "<li>" + inlineMarkdown(escapeHtml(it)) + "</li>").join("") + "</ol>";
      continue;
    }
    if (/^[ ]*$/.test(line)) { flushPara(); i++; continue; }
    para.push(line); i++;
  }
  flushPara();
  return html;
}
function setBubble(bubble, text) { bubble.innerHTML = renderMarkdown(text || ""); }
// ===================== 图片输入（多模态） =====================
// 数据格式与后端统一（OpenAI 原生）：
//   content: [{type:"text",text}, {type:"image_url",image_url:{url:"data:..."}}]
// 纯文本时 content 仍是 string，旧会话 / 旧前端完全兼容。
const MAX_IMAGES = 4;
const MAX_IMAGE_BYTES = 8 * 1024 * 1024;
let pendingImages = [];  // [{name, dataUrl}]，发送后清空

// content 的纯文本视图（str 原样；list 取 text 段、图片记 [图片]）
function contentText(c) {
  if (c == null) return "";
  if (typeof c === "string") return c;
  if (Array.isArray(c)) {
    return c.map(p => {
      if (!p || typeof p !== "object") return "";
      if (p.type === "text") return p.text || "";
      if (p.type === "image_url") return "[图片]";
      return "";
    }).filter(s => s).join(" ").trim();
  }
  return String(c);
}

// 渲染多模态 content 到气泡（text 段走 Markdown，图片段渲染 <img>，点击放大）
function setBubbleContent(bubble, content) {
  if (Array.isArray(content)) {
    bubble.innerHTML = "";
    for (const p of content) {
      if (!p || typeof p !== "object") continue;
      if (p.type === "text" && (p.text || "").trim()) {
        const div = el("div");
        div.innerHTML = renderMarkdown(p.text);
        bubble.appendChild(div);
      } else if (p.type === "image_url") {
        const url = (p.image_url && p.image_url.url) || "";
        if (!url) continue;
        const wrap = el("div", "msg-img");
        const img = document.createElement("img");
        img.src = url;
        img.alt = "图片";
        img.addEventListener("click", () => window.open(url, "_blank"));
        wrap.appendChild(img);
        bubble.appendChild(wrap);
      }
    }
  } else {
    setBubble(bubble, content);
  }
}

function renderImagePreviews() {
  const box = document.getElementById("imgPreviews");
  if (!box) return;
  box.innerHTML = "";
  if (!pendingImages.length) { box.style.display = "none"; return; }
  box.style.display = "flex";
  pendingImages.forEach((im, i) => {
    const item = el("div", "img-preview");
    const img = document.createElement("img");
    img.src = im.dataUrl;
    img.alt = im.name;
    const rm = el("button", "img-preview-x", "×");
    rm.title = "移除";
    rm.addEventListener("click", (e) => {
      e.stopPropagation();
      pendingImages.splice(i, 1);
      renderImagePreviews();
    });
    item.appendChild(img);
    item.appendChild(rm);
    box.appendChild(item);
  });
}

// 统一入队：校验张数 / 大小 → 读成 dataURL（base64）挂到 pendingImages
function addImageFiles(fileList) {
  const files = Array.from(fileList || []).filter(f => f && f.type && f.type.startsWith("image/"));
  if (!files.length) return;
  for (const f of files) {
    if (pendingImages.length >= MAX_IMAGES) {
      toast("最多附带 " + MAX_IMAGES + " 张图片，「" + f.name + "」未加入");
      break;
    }
    if (f.size > MAX_IMAGE_BYTES) {
      toast("「" + f.name + "」超过 8MB，已跳过");
      continue;
    }
    const reader = new FileReader();
    reader.onload = () => {
      pendingImages.push({ name: f.name, dataUrl: String(reader.result) });
      renderImagePreviews();
    };
    reader.onerror = () => toast("读取「" + f.name + "」失败");
    reader.readAsDataURL(f);
  }
}

// 附件按钮：选图 → 入队
function setupImageAttach() {
  const btn = document.getElementById("attachBtn");
  const inp = document.getElementById("attachInput");
  if (!btn || !inp) return;
  btn.addEventListener("click", () => inp.click());
  inp.addEventListener("change", () => {
    addImageFiles(inp.files);
    inp.value = "";
  });

  // 粘贴图片（Ctrl+V）：从剪贴板里抓图片文件入队
  inputEl.addEventListener("paste", (e) => {
    const items = (e.clipboardData && e.clipboardData.items) || [];
    const imgs = [];
    for (const it of items) {
      if (it.type && it.type.startsWith("image/")) {
        const f = it.getAsFile();
        if (f) imgs.push(f);
      }
    }
    if (imgs.length) {
      e.preventDefault();
      addImageFiles(imgs);
    }
  });

  // 拖拽图片到输入区：高亮 + 入队
  const composer = document.querySelector(".composer");
  if (composer) {
    let dragDepth = 0;
    composer.addEventListener("dragenter", (e) => {
      if (e.dataTransfer && Array.from(e.dataTransfer.types).includes("Files")) {
        e.preventDefault();
        dragDepth++;
        composer.classList.add("drag-over");
      }
    });
    composer.addEventListener("dragover", (e) => {
      if (e.dataTransfer && Array.from(e.dataTransfer.types).includes("Files")) {
        e.preventDefault();
        e.dataTransfer.dropEffect = "copy";
      }
    });
    composer.addEventListener("dragleave", (e) => {
      if (e.dataTransfer && Array.from(e.dataTransfer.types).includes("Files")) {
        dragDepth = Math.max(0, dragDepth - 1);
        if (!dragDepth) composer.classList.remove("drag-over");
      }
    });
    composer.addEventListener("drop", (e) => {
      if (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files.length) {
        e.preventDefault();
        dragDepth = 0;
        composer.classList.remove("drag-over");
        addImageFiles(e.dataTransfer.files);
      }
    });
  }
}

// 单条消息的“带入上下文”勾选框：默认勾选，取消即标记该条不发给模型（不删除、不隐藏）
function includeToggle(msgObj) {
  const lab = el("label", "inc-toggle");
  const cb = document.createElement("input");
  cb.type = "checkbox";
  cb.checked = msgObj ? msgObj.include_in_context !== false : true;
  cb.addEventListener("change", () => {
    if (msgObj) msgObj.include_in_context = cb.checked;
    const msgEl = cb.closest(".msg");
    if (msgEl) msgEl.classList.toggle("excluded", !cb.checked);
    persistContext();
  });
  lab.appendChild(cb);
  lab.appendChild(el("span", null, "带入上下文"));
  return lab;
}

// 渲染一行消息（user / assistant），绑定到 messages 数组中的 msgObj，便于勾选实时同步
function appendRow(role, content, msgObj, getTextFn) {
  const wrap = el("div", "msg " + role);
  if (msgObj && msgObj.id != null) wrap.dataset.mid = String(msgObj.id); // 增量渲染按消息 id 对账
  wrap.appendChild(el("div", "avatar", role === "user" ? "我" : "AI"));
  const col = el("div", "col");
  const bubble = document.createElement("div");
  bubble.className = "bubble";
  setBubbleContent(bubble, content);
  col.appendChild(bubble);
  const actions = el("div", "actions");
  if (role === "assistant") {
    const copyBtn = el("button", "mini", "⧉ 复制");
    copyBtn.title = "复制这条回复全文";
    copyBtn.addEventListener("click", () => copyText(getTextFn ? getTextFn() : bubble.textContent));
    const saveBtn = el("button", "mini", "⤓ 保存");
    // 朗读按钮恒创建：/api/voice 是异步的，若按加载状态决定是否 appendChild，
    // 先渲染的历史消息会永远没有按钮。显隐交给 syncVoiceButtons() 统一收口。
    const ttsBtn = el("button", "mini tts-btn", "🔊 朗读");
    ttsBtn.title = "朗读这条回复（流式合成；再点一次停止）";
    ttsBtn.style.display = window.__voiceEnabled ? "" : "none";
    ttsBtn.addEventListener("click", () => speakBubble(ttsBtn, getTextFn));
    actions.appendChild(ttsBtn);
    saveBtn.addEventListener("click", () => {
      const c = getTextFn ? getTextFn() : bubble.textContent;
      saveProduct(c, "产物_" + tsName() + ".md");
    });
    actions.appendChild(copyBtn);
    actions.appendChild(saveBtn);
  }
  actions.appendChild(includeToggle(msgObj));
  col.appendChild(actions);
  wrap.appendChild(col);
  logEl.appendChild(wrap);
  if (msgObj && msgObj.include_in_context === false) wrap.classList.add("excluded");
  // 回放时把回合内引导标出来：标记只在 DOM 上，不进 messages / 不改正文。
  if (msgObj && String(msgObj.id || "").indexOf(":steer:") >= 0) {
    wrap.classList.add("steer-row", "steer-applied");
  }
  scrollToBottom();
  // 流式新增顶层消息：时间轴补一个点（子任务分栏块不走这里，由 rebuildTurnRail 统一补）
  if (typeof addTurnDot === "function" && role === "user") addTurnDot(wrap, "user");
  return bubble;
}

function addMessage(role, text, msgObj) {
  return appendRow(role, text, msgObj, null);
}
// toast(msg) 默认普通样式；toast(msg, "ok"|"err"|"warn") 分级着色。
// 错误类停留更久（5s）且可点击关闭，避免报错一闪而来不及看。
function toast(msg, level) {
  toastEl.textContent = msg;
  toastEl.classList.remove("toast-ok", "toast-err", "toast-warn");
  if (level) toastEl.classList.add("toast-" + level);
  toastEl.classList.add("show");
  toastEl.onclick = level === "err"
    ? () => { clearTimeout(toast._t); toastEl.classList.remove("show"); }
    : null;
  clearTimeout(toast._t);
  toast._t = setTimeout(() => toastEl.classList.remove("show"), level === "err" ? 5000 : 2600);
}

// 复制文本到剪贴板：优先 navigator.clipboard，非安全上下文退回 execCommand。
async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    toast("已复制到剪贴板", "ok");
  } catch (e) {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed"; ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    try { document.execCommand("copy"); toast("已复制到剪贴板", "ok"); }
    catch (e2) { toast("复制失败：" + e2.message, "err"); }
    ta.remove();
  }
}

// ---- 自定义确认 / 输入弹窗（替代原生 confirm / prompt / alert）----
// confirm 解析 true/false；prompt 解析字符串，取消（Esc/点遮罩/取消键）解析 null。
function _buildDialog(opts) {
  const title = opts.title || "提示";
  const danger = !!opts.danger;
  const hasInput = opts.input !== null && opts.input !== undefined;
  return new Promise((resolve) => {
    const mask = el("div", "dlg-mask");
    const box = el("div", "dlg" + (danger ? " danger" : ""));
    box.appendChild(el("div", "dlg-title", title));
    box.appendChild(el("div", "dlg-msg", opts.message || ""));
    let inp = null;
    if (hasInput) {
      inp = document.createElement("input");
      inp.type = "text";
      inp.className = "dlg-input";
      inp.value = opts.input;
      box.appendChild(inp);
    }
    const row = el("div", "dlg-row");
    const cancelBtn = el("button", "btn", "取消");
    const okBtn = el("button", "btn " + (danger ? "danger" : "primary"), "确定");
    row.appendChild(cancelBtn); row.appendChild(okBtn);
    box.appendChild(row);
    mask.appendChild(box);
    document.body.appendChild(mask);
    const close = (v) => {
      document.removeEventListener("keydown", onKey, true);
      mask.remove();
      resolve(v);
    };
    const onKey = (ev) => {
      if (ev.key === "Escape") { ev.stopPropagation(); ev.preventDefault(); close(hasInput ? null : false); }
      else if (ev.key === "Enter") { ev.preventDefault(); close(hasInput ? inp.value : true); }
    };
    document.addEventListener("keydown", onKey, true);
    cancelBtn.addEventListener("click", () => close(hasInput ? null : false));
    okBtn.addEventListener("click", () => close(hasInput ? inp.value : true));
    mask.addEventListener("click", (ev) => { if (ev.target === mask) close(hasInput ? null : false); });
    (inp || okBtn).focus();
    if (inp) inp.select();
  });
}
function uiConfirm(message, opts) {
  return _buildDialog(Object.assign({ message }, opts || {}));
}
function uiPrompt(message, value, opts) {
  return _buildDialog(Object.assign({ message, input: value == null ? "" : String(value) }, opts || {}));
}
function alertError(message, title) {
  return _buildDialog({ title: title || "出错了", message });
}

// ===================== 发送 / 流式接收 =====================
// 读取采样参数输入框的数字值。
// 关键：不能用 `Number(v) || 默认` —— temperature=0 是合法的「确定性输出」设定，
// 会被 || 误判为假值、回退成 0.7，表现为「改了采样参数不生效」。
// 这里只在「字段为空 / 非法」时回落默认；0 与任意合法数字都原样透传给后端。
function readNum(id, dflt) {
  const el = document.getElementById(id);
  if (!el) return dflt;
  const raw = (el.value == null ? "" : String(el.value)).trim();
  if (raw === "") return dflt;
  const n = Number(raw);
  return Number.isFinite(n) ? n : dflt;
}

// 预算输入框：留空 = null（不发送，模型自适应）；非法 / <1 也按未设置处理。
function readBudget(id) {
  const el = document.getElementById(id);
  if (!el) return null;
  const raw = (el.value == null ? "" : String(el.value)).trim();
  if (raw === "") return null;
  const n = Number(raw);
  return (Number.isFinite(n) && n >= 1) ? Math.floor(n) : null;
}

// ===================== 回合内引导（Steering） =====================
// 在途回合的输入走 /api/steer 投递，不新建 /api/chat、不改本地 messages：
// 服务端按轮边界 append 到 work 末尾后按发生顺序落盘，下一轮由
// merge_disk_trace 从磁盘按同一顺序补回。前端内存若擅自插入，反而会让
// steer 的位置漂到工具轨迹之前，制造额外一次前缀分叉。
async function sendSteering(text, target) {
  const reqId = target && target.acc && target.acc.reqId;
  if (!reqId) { toast("当前回合不支持引导"); return; }
  try {
    const resp = await fetch("/api/steer", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      // session 字段供后端校验「引导目标回合属于当前会话」，防误投（可选字段，
      // 旧版前端不带时后端跳过校验，行为与旧版一致）
      body: JSON.stringify({ request_id: reqId, text,
        session: currentSession ? currentSession.id : null }),
    });
    let j = {};
    try { j = await resp.json(); } catch (e) { /* 忽略非 JSON 响应 */ }
    if (!resp.ok || !j.ok) {
      toast((j && j.error) || "引导投递失败（回合可能已结束）");
      return;
    }
    if (inputEl.value.trim() === text) { inputEl.value = ""; autoGrow(); }
    target.acc.steerPending = (target.acc.steerPending || 0) + 1;
    stickToBottom = true;  // 主动发引导 → 恢复贴底
    const b = addMessage("user", text, null);
    const row = b && b.closest(".msg");
    if (row) {
      row.classList.add("steer-row");
      row.dataset.steerId = j.id || "";
    }
    toast("引导已排队，将在下一步生效");
  } catch (e) {
    toast("引导发送失败：" + e.message, "err");
  }
}


// ===================== 斜杠命令系统 =====================
// 输入以 / 开头时拦截，本地执行，不发给模型。
const _slashCommands = [
  { cmd: "/new",  desc: "新建会话",
    handler: async (args) => {
      const curSid = currentSession ? currentSession.id : null;
      const inFlight = sessionLiveTasks(curSid);
      if (inFlight.length > 0) {
        if (!confirm("当前会话有在途回合，确定要新建会话吗？\n（旧回合会在后台继续）")) return;
      }
      const wsPath = currentProject ? currentProject.path : null;
      if (!wsPath) { toast("请先选择工作空间"); return; }
      await newSession(wsPath, args || undefined);
    }},
  { cmd: "/clear", desc: "清空当前会话显示",
    handler: async () => {
      const curSid = currentSession ? currentSession.id : null;
      const inFlight = sessionLiveTasks(curSid);
      if (inFlight.length > 0) {
        if (!confirm("当前会话有在途回合，确定要清空显示吗？\n（后端历史不受影响）")) return;
      }
      messages = messages.filter(m => m.role === "system");
      try {
        const logEl = document.getElementById("log");
        if (logEl) {
          logEl.querySelectorAll(":scope > .msg").forEach(n => {
            if (!n.dataset.mid || n.dataset.mid === SYSTEM_MSG_ID) return;
            n.remove();
          });
        }
      } catch (e) { /* ignore */ }
      toast("已清空当前会话显示");
    }},
];

function _matchSlashCommand(text) {
  if (!text.startsWith("/")) return null;
  const parts = text.slice(1).split(/\s+/);
  const cmd = "/" + (parts[0] || "").toLowerCase();
  const args = parts.slice(1).join(" ");
  const found = _slashCommands.find(c => c.cmd === cmd);
  return found ? { cmd: found, args } : null;
}

function _showSlashHint(text) {
  let hint = document.getElementById("slashHint");
  if (!text.startsWith("/") || text.includes(" ")) {
    if (hint) hint.style.display = "none";
    return;
  }
  const matches = _slashCommands.filter(c => c.cmd.startsWith(text.toLowerCase()));
  if (matches.length === 0) {
    if (hint) hint.style.display = "none";
    return;
  }
  if (!hint) {
    hint = document.createElement("div");
    hint.id = "slashHint";
    hint.className = "slash-hint";
    const composer = document.querySelector(".composer");
    if (composer) composer.style.position = "relative";
    (composer || document.body).appendChild(hint);
  }
  hint.innerHTML = matches.map((c, i) =>
    `<div class="slash-item${i === 0 ? " active" : ""}" data-cmd="${c.cmd}">` +
    `<span class="slash-cmd">${c.cmd}</span><span class="slash-desc">${c.desc}</span></div>`
  ).join("");
  hint.style.display = "block";
  hint.querySelectorAll(".slash-item").forEach(item => {
    item.addEventListener("click", () => {
      inputEl.value = item.dataset.cmd + " ";
      inputEl.focus();
      _showSlashHint(inputEl.value.trim());
      autoGrow();
    });
  });
}

// 输入时显示/隐藏命令提示
inputEl.addEventListener("input", () => {
  _showSlashHint(inputEl.value.trim());
});
// 失焦时隐藏提示
inputEl.addEventListener("blur", () => {
  setTimeout(() => {
    const hint = document.getElementById("slashHint");
    if (hint) hint.style.display = "none";
  }, 200);
});
// Tab 补全命令
inputEl.addEventListener("keydown", (e) => {
  if (e.key === "Tab" && inputEl.value.trim().startsWith("/")) {
    const text = inputEl.value.trim();
    const matches = _slashCommands.filter(c => c.cmd.startsWith(text.toLowerCase()));
    if (matches.length > 0) {
      e.preventDefault();
      inputEl.value = matches[0].cmd + " ";
      _showSlashHint(inputEl.value.trim());
      autoGrow();
    }
  }
});
// ===================== 斜杠命令系统 END =====================

async function send() {
  const text = inputEl.value.trim();
  if (!text) return;
  // ---- 斜杠命令拦截 ----
  if (text.startsWith("/")) {
    const match = _matchSlashCommand(text);
    if (match) {
      inputEl.value = "";
      autoGrow();
      const hint = document.getElementById("slashHint");
      if (hint) hint.style.display = "none";
      await match.cmd.handler(match.args);
      return;
    }
  }
  // ---- 斜杠命令拦截 END ----
  // 同一会话一次只跑一条对话：两条同会话流会基于同一份历史各自生成、各自
  // finally 落盘，导致 user 消息与工具轨迹交错、前缀缓存分叉。run_tasks 的
  // 并行子任务是在**单条请求内部**跑的，不受这里影响。
  // **不同会话可以并行**：切会话时 suspendActiveStreams 只挂起 UI、保活连接，
  // 后端按 session_folder 互斥；因此发送的可阻塞性必须按会话维度判定，
  // 不能用全局 tasks / taskBusy 拦住其它会话（历史 bug：A 会话回答时 B 会话发不出）。
  const curSid = currentSession ? currentSession.id : null;
  const inFlight = sessionLiveTasks(curSid);
  if (inFlight.length > 0) {
    // 回合内引导：当前会话有在途 /api/chat 时，输入不再被丢弃，也不新建请求
    // （服务端同会话互斥会 409，且新建请求会让历史分叉、打废 KV 前缀）。
    // 走独立 POST /api/steer 投进当前回合的邮箱，Agent 在轮边界注入。
    await sendSteering(text, inFlight[inFlight.length - 1]);
    return;
  }
  if (isSessionTaskBusy(curSid)) {
    // 本会话正处于任务执行 / 规划中：输入不丢弃，保留在输入框里，空闲后再发送即可。
    toast("本会话上一条正在执行，内容已保留，完成后再点发送即可", "warn");
    return;
  }
  inputEl.value = "";
  autoGrow();
  stickToBottom = true;  // 主动发新消息 = 要跟随最新输出，恢复贴底

  // 有图片时组装 OpenAI 原生多模态 content；纯文本保持 string（旧链路零改动）
  const userContent = pendingImages.length
    ? [{ type: "text", text },
       ...pendingImages.map(im => ({ type: "image_url", image_url: { url: im.dataUrl } }))]
    : text;
  pendingImages = [];
  renderImagePreviews();

  const userMsg = { id: newId(), role: "user", content: userContent, include_in_context: true };
  messages.push(userMsg);
  const userBubble = addMessage("user", userContent, userMsg);

  const acc = { text: "", started: false, msg: null, reasoning: "", endReason: "",
                completed: false, stopped: false, controller: null, reqId: null,
                _genToken: generationToken,
                // 发起本条对话时会话的 id：渲染归属按 session 维度判断
                // （切走再切回仍可续上 live 渲染；切到别的会话则挂起）
                _sessionId: currentSession ? currentSession.id : null };
  const _isLive = () => acc._genToken === generationToken ||
    (acc._sessionId != null && currentSession && currentSession.id === acc._sessionId);
  // 助手消息先建对象并渲染（带“带入上下文”开关），但暂不纳入 messages，
  // 避免把空占位 assistant 一起发给模型；完成/中断后才正式 push 进 messages。
  // id 先留空：后端会推 assistant_id 事件（与 agent-history.json 的键一致），
  // 收到后回填，保证思考/工具痕迹刷新后能关联到这条消息。
  const assistantMsg = { id: "", role: "assistant", content: "", include_in_context: true };
  acc.msg = assistantMsg;
  const bubble = addAssistantMessage("", () => assistantMsg.content, assistantMsg);

  // 每条对话任务独立 AbortController + 请求 ID，互不阻塞，可并行执行
  const controller = new AbortController();
  let reqId = (crypto.randomUUID && crypto.randomUUID()) || String(Date.now() + Math.random());
  acc.controller = controller;
  acc.reqId = reqId;
  // 从空闲态发起新一轮：重置实时指标；lastUsage 保留，生成期间显示「上轮命中」
  if (tasks.size === 0 && !taskBusy) resetLive();
  tasks.set(reqId, { controller, acc, bubble });
  updateGlobalStatus();   // 立即显示「等待首 token」+ 上轮缓存命中率

  // 气泡自带“停止”按钮（只中断这一条任务，不影响其它并行任务）
  const stopBtnTask = addTaskStopButton(bubble, controller, reqId);
  // 服务重启自动重试：fetch 网络级失败（连接被拒/中断）且未产生任何回复、
  // 非用户主动停止时，按 3s/6s/12s… 退避重发（最多 5 次），期间状态行提示。
  let restartRetries = 0;
  const RESTART_MAX = 5;
  const doChatFetch = () => fetch("/api/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Request-Id": reqId },
      body: JSON.stringify({
        messages,
        workspace: currentProject ? currentProject.path : null,
        project: currentProject ? currentProject.path : null,
        session: currentSession ? currentSession.id : null,
        // 双预算：留空 = null 不发送（模型自适应）；两项都填时服务端换算总预算 = 思考 + 正文。
        // temperature 的 0 是合法「确定性」设定，不能用 || 吞掉（见 readNum）。
        thinking_budget: readBudget("thinkingBudget"),
        content_budget: readBudget("contentBudget"),
        temperature: readNum("temperature", 0.7),
        model: modelConfig ? modelConfig.model_id : undefined,
        api_base: modelConfig ? modelConfig.api_base : undefined,
        api_key: modelConfig ? modelConfig.api_key : undefined,
        // 思考模式开关随请求携带（与 model_id 等同一套覆盖机制）；未加载时为 undefined 不发送
        disable_thinking: modelConfig ? modelConfig.disable_thinking : undefined,
        context_config: contextConfig || undefined,
        // Agent 模式开关：本会话在「Agent 工具 / MCP / Skills」面板启用的任一工具
        // 驱动；服务端 config.json 的 tools.*.enabled / mcp.enabled /
        // skills.enabled 还要至少一个为 true（双保险，本轮真实挂载哪些工具由服务端决定）
        use_tools: getUseTools(),
        // 逐工具本会话状态：服务端与 tools.*.enabled 做 AND 后决定本轮挂载。
        // 缺字段时服务端视为全开，兼容旧版前端 / 直接调 API。
        tool_states: getToolStates(),
        // 语音对话模式（豆包式，仅 🎧 _voice.auto）：服务端强制关思考 + 工具收窄 + 简短口语化
        // 独立开关（自动发送 / 自动朗读）不触发 voice_mode，Agent 模式完整保留
        voice_mode: _voice.auto || undefined,
        // 语音来源标记（⚡ 自动发送路径）：本轮消息来自语音识别时置位，
        // 服务端注入同音纠错指引后由 send() 复位（一次性标记，不进指纹）
        voice_from_voice: _voice.lastFromVoice || undefined,
        // MCP / Skills 各自的本会话独立开关：显式关掉时不挂对应工具（未设置 = 开）
        use_mcp: agentToolStates.mcp !== false,
        use_skills: agentToolStates.skills !== false,
      }),
      signal: controller.signal,
    });
    // 语音来源标记是一次性的：请求体已组装，立即复位，避免污染下一次手动发送
    _voice.lastFromVoice = false;
    try {
      // 服务重启自动重试：fetch 网络级失败（连接被拒/中断）且非用户主动停止时，
      // 按 3s/6s/12s… 退避重发（最多 5 次），期间状态行提示，用户无感。
      let resp;
      for (;;) {
        try {
          resp = await doChatFetch();
          break;
        } catch (netErr) {
          if (netErr.name === "AbortError" || controller.signal.aborted ||
              restartRetries >= RESTART_MAX) throw netErr;
          restartRetries++;
          const delay = 3000 * Math.pow(2, restartRetries - 1);
          reqId = (crypto.randomUUID && crypto.randomUUID()) || String(Date.now() + Math.random());
          acc.reqId = reqId;
          typingEl.textContent = "⏳ dsone 正在重启，" + Math.round(delay / 1000) + " 秒后自动重试（" + restartRetries + "/" + RESTART_MAX + "）…";
          await new Promise(r => setTimeout(r, delay));
        }
      }
      // 服务端互斥兜底（多标签页 / 直接调 API）：把这一轮完整回滚，
    // 既不留一条没有回复的 user 消息，也不把输入内容吞掉。
    if (resp.status === 409) {
      let detail = "该会话上一条对话仍在执行";
      try { const j = await resp.json(); if (j && j.error) detail = j.error; } catch (e) {}
      const pending = inputEl.value.trim();
      inputEl.value = pending ? text + "\n" + pending : text;
      autoGrow();
      const i = messages.indexOf(userMsg);
      if (i >= 0) messages.splice(i, 1);
      const urow = userBubble && userBubble.closest(".msg");
      if (urow) urow.remove();
      const arow = bubble && bubble.closest(".msg");
      if (arow) arow.remove();
      toast(detail);
      if (stopBtnTask) stopBtnTask.remove();
      return;  // finally 会清理 tasks / 恢复按钮状态
    }
    if (!resp.ok) throw new Error("HTTP " + resp.status);
    await consumeSseStream(resp, reqId, acc, bubble, assistantMsg);
    assistantMsg.content = acc.text;
    // 流被中途掐断（reader 正常返回但后端没发 done）：部分回复必须显示并入库，
    // 否则气泡里有内容、刷新后却消失，状态栏还谎报「就绪」。
    if (!acc.completed && !acc.stopped && acc.text) {
      acc.stopped = true;
      if (acc._live) setBubble(bubble, acc.text + "\n\n⚠️ 连接中断，内容可能不完整");
    }
  } catch (e) {
    acc._live = _isLive();
    if (!acc._live) return;  // 流归属其它会话：挂起，不写当前会话状态栏
    if (e.name === "AbortError") {
      acc.stopped = true;
      if (acc.text) { setBubble(bubble, acc.text); }
      else { setBubble(bubble, "（已停止）"); bubble.style.color = "var(--muted)"; }
      typingEl.textContent = "⏸ 已停止";
    } else {
      acc.errored = true;
      // 已有部分回复时只追加错误提示，不覆盖已生成的内容
      setBubble(bubble, (acc.text ? acc.text + "\n\n" : "") + "⚠️ 出错：" + e.message);
      bubble.style.color = "var(--err)";
      typingEl.textContent = "⚠️ 出错";
      // 出错且无内容：移除占位的空助手行，避免留下无意义的“带入上下文”开关
      if (!acc.text) { const row = bubble.closest(".msg"); if (row) row.remove(); }
    }
  } finally {
    flushLiveSpeech(acc);        // 正常 done 已收过尾；异常 / 中断路径在此兜底
    tasks.delete(reqId);
    acc._live = _isLive();
    // 流归属其它会话：只做本地清理，绝不把上一个会话的回复 / 指标带进新会话。
    // 落盘不在这里做：persistContext 会写到 currentSession（已是新会话）的文件；
    // 原会话的落盘由后端 finally 兜底（连接未断，后端照常写原会话 context.json）。
    if (!acc._live) {
      if (stopBtnTask) stopBtnTask.remove();
      return;
    }
    updateGlobalStatus();
    // 回合已收尾但邮箱里还有未 drain 的引导：不落盘、不假装生效，明确提示重发。
    if (acc.steerPending > 0) {
      toast(acc.steerPending + " 条引导未生效（回合已结束），请重新发送");
    }
    // 流非正常结束（连接断开 / 后端中断 / 用户停止）时，工具卡片可能永远停在
    // 「执行中…」——因为收尾只由 tool_result 事件驱动。这里统一兜底标为「已中断」，
    // 并移除停止按钮；「后台运行」是有意的常驻状态，不能误伤。
    if (!acc.completed) finalizePendingToolCards(bubble);
    if (!(acc.completed || acc.stopped) && !acc.errored) typingEl.textContent = "";
    // 仅当有实际回复（完成或被中断）才把助手消息正式纳入上下文。
    // 注意 acc.msg.id：后端一旦推过 assistant_id 就已把该消息落盘
    // （含空正文占位），前端必须同步纳入，否则刷新后两边对不上。
    if ((acc.completed || acc.stopped || acc.errored) && (acc.text || acc.msg.id)) {
      if (!acc.text) acc.msg.content = "（本轮未产生最终回复，详见思考与工具执行记录）";
      messages.push(acc.msg);
      // 普通对话收尾也主动落盘：不再只依赖后端 finally。若用户此刻刷新，
      // 前端内存里已有完整回复，立即 merge 到磁盘，刷新后不会丢。
      // （acc._split 分支后面还会再 persist 一次，merge 按 id 幂等，无害）
      await persistContext();
    }
    // Agent 自动拆分（run_tasks）收尾：清理分栏执行态，并把含子任务消息 +
    // 父任务综合回答的完整上下文持久化一次（merge=true 按 id 合并，防并行任务互相覆盖）
    if (acc._split) {
      setTaskBusy(acc._sessionId, false);
      agentSplitReqId = null;
      Object.values(taskStopBtns).forEach(b => { if (b) b.remove(); });
      taskStopBtns = {};
      // 状态行收尾（taskRunSummary 统计）：全部完成 → "✓ N 个完成"；
      // 被用户中断 → "⏸ 已中断（x/y）"。统计为空（异常路径）时不动状态行。
      const s = taskRunSummary(acc.stopped === true);
      if (s) setTaskStatus(s);
      await persistContext();
    }
    if (stopBtnTask) stopBtnTask.remove();
    scrollToBottom();
  }
}

// 收尾所有仍停在「执行中…」的工具卡片（流异常结束时调用）
function finalizePendingToolCards(bubble) {
  const col = bubble && bubble.parentElement;
  if (!col) return;
  for (const st of col.querySelectorAll(".tool-card .tool-state.running")) {
    if ((st.textContent || "").includes("后台运行")) continue;
    const card = st.closest(".tool-card");
    if (!card) continue;
    st.textContent = "⏹ 已中断（未收到工具返回）";
    st.className = "tool-state stopped";
    const sb = card.querySelector(".tool-stop");
    if (sb) sb.remove();
    if (card.dataset) delete card.dataset.stopping;
  }
}

function stopGeneration() {
  if (controller) controller.abort();
  if (currentReqId) {
    fetch("/api/cancel", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ request_id: currentReqId }),
    }).then(() => {
      // 全局停止会把本请求下所有仍在运行（含后台化）的 bash 杀掉；后台化的
      // 不会有 tool_result 收尾，这里兜底把会话里所有运行态 bash 卡片标「已停止」
      finalizeRunningBashCards(logEl);
    }).catch(() => {});
  }
}

// 在助手气泡的操作区加一条提示（截断 / 自动续写等；同一气泡只加一条）
function showTruncNote(bubble, text) {
  const row = bubble.closest(".msg");
  const col = row && directChild(row, "col");
  // 只认汇总行自己的操作区：明细区嵌在同一行里，子任务列也带 .actions
  const actions = col && directChild(col, "actions");
  if (actions && !actions.querySelector(".trunc-note")) {
    actions.appendChild(el("span", "trunc-note", text));
  }
}

// ===================== 语音：自动发送 / 自动朗读 / 语音对话模式 =====================
// 2026-12-02 解耦：原「语音对话模式」一个开关捆绑三件事（自动发送 + 自动朗读 +
// 服务端 voice_mode 降级：关思考/收窄工具）。拆成三个独立开关：
//   · _voice.autoSend  语音自动发送：ASR 断句后直接发送，不发 voice_mode，
//                      Agent 模式（工具/思考）完整保留；
//   · _voice.autoRead  回复自动朗读：回复完成自动朗读（任何来源的回复都读）；
//   · _voice.auto      🎧 语音对话模式：三件事一起开（含 voice_mode 降级）。
// 两个独立开关持久化到 localStorage（刷新后保留，默认关）；🎧 是本会话总模式，
// 不落盘，开启时两个独立开关视为「生效中」一起高亮，退出后恢复各自偏好。
// 2026-12-30：「⚙ 设置 → 语音」面板新增开关区（回复自动朗读 / 语音自动发送 /
// 🎧 语音对话模式），与顶栏三个开关按钮共用 _paintVoiceToggles() 绘制，状态一致。
// 注意：initVoiceAutoToggles() 必须在 const _voice 定义之后调用；_voice 是
// const，提前访问会触发暂时性死区（TDZ）报错，直接中断整个 app.js 的顶层执行。
function _voicePref(k, on) {
  try { localStorage.setItem("dsone_voice_" + k, on ? "1" : "0"); } catch (e) {}
}
function _readVoicePref(k) {
  try { return localStorage.getItem("dsone_voice_" + k) === "1"; } catch (e) { return false; }
}
function _paintVoiceToggle(b, on) {
  if (!b) return;
  b.classList.toggle("on", on);
  b.style.background = on ? "#1d4ed8" : "";
  b.style.color = on ? "#fff" : "";
}
// 顶栏三按钮 + 设置面板开关区统一绘制：🎧 开启时两个独立开关按「生效中」勾选/高亮，
// 避免显示与实际行为矛盾。只读 _voice，不改 localStorage 里的独立偏好。
function _paintVoiceToggles() {
  const sendOn = _voice.auto || _voice.autoSend;
  const readOn = _voice.auto || _voice.autoRead;
  const sb = document.getElementById("voiceAutoSendBtn");
  const rb = document.getElementById("voiceAutoReadBtn");
  const va = document.getElementById("voiceAutoBtn");
  _paintVoiceToggle(sb, sendOn);
  _paintVoiceToggle(rb, readOn);
  _paintVoiceToggle(va, _voice.auto);
  if (sb) sb.title = sendOn
    ? (_voice.auto ? "自动发送：开（🎧 语音对话模式生效中）" : "语音自动发送：开（再点关闭）")
    : "语音自动发送：关（点一下开启：识别后直接发送；不降级 Agent 模式）";
  if (rb) rb.title = readOn
    ? (_voice.auto ? "回复自动朗读：开（🎧 语音对话模式生效中）" : "回复自动朗读：开（再点关闭）")
    : "回复自动朗读：关（点一下开启：每条回复完成后自动朗读）";
  if (va) va.title = _voice.auto
    ? "语音对话模式：开（再点退出）"
    : "语音对话模式：关（点一下开启：自动发送 + 自动朗读 + 轻量对话）";
  const chk1 = document.getElementById("voiceAutoReadChk");
  const chk2 = document.getElementById("voiceAutoSendChk");
  const chk3 = document.getElementById("voiceModeChk");
  if (chk1) chk1.checked = readOn;
  if (chk2) chk2.checked = sendOn;
  if (chk3) chk3.checked = _voice.auto;
}
function setVoiceAutoSend(on) {
  _voice.autoSend = !!on;
  _voicePref("auto_send", _voice.autoSend);
  _paintVoiceToggles();
  toast(_voice.autoSend ? "⚡ 语音自动发送已开启：识别后直接发送" : "语音自动发送已关闭");
}
function setVoiceAutoRead(on) {
  _voice.autoRead = !!on;
  _voicePref("auto_read", _voice.autoRead);
  _paintVoiceToggles();
  toast(_voice.autoRead ? "🔊 回复自动朗读已开启" : "回复自动朗读已关闭");
}
function setVoiceAuto(on) {
  _voice.auto = !!on;
  _paintVoiceToggles();
  toast(_voice.auto ? "🎧 语音对话模式已开启：自动发送 + 自动朗读 + 轻量对话（关思考/收窄工具）" : "语音对话模式已关闭");
}
function initVoiceAutoToggles() {
  _voice.autoSend = _readVoicePref("auto_send");
  _voice.autoRead = _readVoicePref("auto_read");
  const sb = document.getElementById("voiceAutoSendBtn");
  if (sb) sb.addEventListener("click", () => setVoiceAutoSend(!_voice.autoSend));
  const rb = document.getElementById("voiceAutoReadBtn");
  if (rb) rb.addEventListener("click", () => setVoiceAutoRead(!_voice.autoRead));
  // 设置面板里的三个开关（与顶栏按钮共用同一组 setter / 绘制函数）
  const pr = document.getElementById("voiceAutoReadChk");
  if (pr) pr.addEventListener("change", () => setVoiceAutoRead(pr.checked));
  const ps = document.getElementById("voiceAutoSendChk");
  if (ps) ps.addEventListener("change", () => setVoiceAutoSend(ps.checked));
  const pm = document.getElementById("voiceModeChk");
  if (pm) pm.addEventListener("change", () => setVoiceAuto(pm.checked));
  _paintVoiceToggles();
}
const _voiceAutoBtn = document.getElementById("voiceAutoBtn");
if (_voiceAutoBtn) _voiceAutoBtn.addEventListener("click", () => setVoiceAuto(!_voice.auto));
// initVoiceAutoToggles() 的调用放在 const _voice 定义之后（app-voice.js），见上方说明。

// ===================== SSE 消费（/api/chat 与 /api/chat/stream 共用） =====================
// 回合与连接解耦后，/api/chat 的本连接只是第一个"观看者"；刷新后重连走
// /api/chat/stream?request_id&from_seq，两条流事件格式一致，共用此消费循环。
// acc._lastSeq 记录已消费到的 seq：刷新重连时据此断点续传，避免重复渲染。
async function consumeSseStream(resp, reqId, acc, bubble, assistantMsg) {
  const isLive = () => (acc._genToken === generationToken) ||
    (acc._sessionId != null && currentSession && currentSession.id === acc._sessionId);
  const reader = resp.body.getReader();
  const decoder = new TextDecoder();
  let buf = "";
  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    buf += decoder.decode(value, { stream: true });
    let idx;
    while ((idx = buf.indexOf("\n\n")) !== -1) {
      const block = buf.slice(0, idx);
      buf = buf.slice(idx + 2);
      const line = block.split("\n").find((l) => l.startsWith("data:"));
      if (!line) continue;
      let obj;
      try { obj = JSON.parse(line.slice(5).trim()); } catch { continue; }
      if (obj && typeof obj.seq === "number") acc._lastSeq = Math.max(acc._lastSeq || 0, obj.seq);
      handleChunk(obj, bubble, acc);
    }
  }
  if (buf.trim()) {
    const line = buf.split("\n").find((l) => l.startsWith("data:"));
    if (line) {
      acc._live = isLive();   // 每帧刷新归属：切回原会话后下一帧即恢复 live 渲染
      try { handleChunk(JSON.parse(line.slice(5).trim()), bubble, acc); } catch (e) {}
    }
  }
  assistantMsg.content = acc.text;
  // 流被中途掐断（reader 正常返回但后端没发 done）：部分回复必须显示并入库，
  // 否则气泡里有内容、刷新后却消失，状态栏还谎报「就绪」。
  if (!acc.completed && !acc.stopped && acc.text) {
    acc.stopped = true;
    if (isLive()) setBubble(bubble, acc.text + "\n\n⚠️ 连接中断，内容可能不完整");
  }
}

// ===================== 刷新 / 切会话后重连续看在途回合 =====================
// 页面加载或 selectSession 时调用：该会话有在途回合（worker 线程还在跑）
// 就建助手气泡并带 from_seq 订阅 /api/chat/stream，回放缓冲事件后实时跟随。
// 用户消息已由后端即时落盘，/api/session 返回里已含，这里只补助手侧。
// 重连补画挂起审批：approval_required 事件会被 from_seq 回放跳过（seq 已过期），
// 而 Agent 线程正阻塞等审批、不会再有新事件——不补画用户就看不到授权按钮，
// 只能干等到超时自动拒绝。/api/chat/status 现在会带回 pending_approvals。
// showApprovalIn 内置 token 去重：若事件恰好同时从 stream 到达，不会画两遍。
async function renderPendingApprovals(sessId, root) {
  if (!sessId || !root) return;
  let st = null;
  try {
    const resp = await fetch("/api/chat/status?session=" + encodeURIComponent(sessId));
    if (resp.ok) st = await resp.json();
  } catch (e) { return; }
  if (!st || !st.active || !Array.isArray(st.pending_approvals)) return;
  for (const item of st.pending_approvals) {
    if (!item || !item.token) continue;
    const obj = Object.assign({}, item.payload || {}, {
      token: item.token,
      timeout_seconds: item.remaining_seconds || 60,
    });
    showApprovalIn(root, obj);
  }
}

async function reconnectActiveTurn(sessId) {
  // 仅当该会话本身已有在途流时无需重连；其它会话的在途流不应挡住本会话
  if (!sessId || sessionLiveTasks(sessId).length > 0) return;
  let st = null;
  try {
    const resp = await fetch("/api/chat/status?session=" + encodeURIComponent(sessId));
    if (resp.ok) st = await resp.json();
  } catch (e) { return; }
  if (!st || !st.active || !st.request_id) return;
  const rid = st.request_id;
  // 助手占位：后端已生成 assistant_id（落盘占位），这里同步建对象并渲染
  const assistantMsg = { id: st.assistant_id || "", role: "assistant", content: "", include_in_context: true };
  const acc = { text: "", started: false, msg: assistantMsg, reasoning: "", endReason: "",
                completed: false, stopped: false, controller: null, reqId: rid,
                _lastSeq: 0, _genToken: generationToken, _sessionId: sessId };
  const bubble = addAssistantMessage("", () => assistantMsg.content, assistantMsg);
  if (!acc.msg.id && st.assistant_id) acc.msg.id = st.assistant_id;
  const controller = new AbortController();
  acc.controller = controller;
  tasks.set(rid, { controller, acc, bubble });
  const stopBtnTask = addTaskStopButton(bubble, controller, rid);
  updateGlobalStatus();
  typingEl.textContent = "⏳ 正在重连续看后台回合…";
  // 从磁盘轨迹回放已发生的思考 / 工具卡片（事件缓冲只保证 seq 续传，
  // 轨迹细节以 agent-history 为准，与切回会话的重建逻辑同源）
  try {
    const h = await (await fetch(
      "/api/agent_history?workspace=" + encodeURIComponent(currentProject ? currentProject.path : "") +
      "&id=" + encodeURIComponent(sessId))).json();
    const col = bubble && bubble.parentElement;
    if (h && h.history && h.history.by_message && col) {
      const aid = st.assistant_id;
      if (aid && h.history.by_message[aid]) renderAgentTrace(col, h.history.by_message[aid]);
    }
  } catch (e) { /* 轨迹回放失败不阻塞重连 */ }
  // 补画挂起中的审批框（轨迹回放不含审批事件，事件回放又跳过了它）
  renderPendingApprovals(sessId, bubble && bubble.closest(".msg"));
  try {
    const resp = await fetch("/api/chat/stream?request_id=" + encodeURIComponent(rid) +
      "&from_seq=" + (st.last_seq || 0), { signal: controller.signal });
    if (!resp.ok) throw new Error("HTTP " + resp.status);
    await consumeSseStream(resp, rid, acc, bubble, assistantMsg);
  } catch (e) {
    if (e.name === "AbortError") {
      acc.stopped = true;
      if (acc.text) setBubble(bubble, acc.text);
      else { setBubble(bubble, "（已停止）"); bubble.style.color = "var(--muted)"; }
      typingEl.textContent = "⏸ 已停止";
    } else if (!acc.completed) {
      acc.errored = true;
      setBubble(bubble, (acc.text ? acc.text + "\n\n" : "") + "⚠️ 重连失败：" + e.message);
      bubble.style.color = "var(--err)";
      typingEl.textContent = "⚠️ 重连失败";
    }
  } finally {
    flushLiveSpeech(acc);        // 重连流结束同样要收掉播放队列
    tasks.delete(rid);
    updateGlobalStatus();
    if (!acc.completed) finalizePendingToolCards(bubble);
    if (!(acc.completed || acc.stopped) && !acc.errored) typingEl.textContent = "";
    if ((acc.completed || acc.stopped || acc.errored) && (acc.text || acc.msg.id)) {
      if (!acc.text) acc.msg.content = "（本轮未产生最终回复，详见思考与工具执行记录）";
      if (!messages.some((m) => m.id === acc.msg.id)) messages.push(acc.msg);
      await persistContext();
    }
    if (stopBtnTask) stopBtnTask.remove();
    scrollToBottom();
  }
}

function handleChunk(obj, bubble, acc) {
  // 渲染归属按 session 维度：流属于当前会话（含切走再切回）才写页面状态；
  // 属于其它会话时挂起（数据照常累积到 acc，收尾时照常落盘到原会话）。
  if (acc && acc._genToken !== undefined && !((acc._genToken === generationToken) ||
      (acc._sessionId != null && currentSession && currentSession.id === acc._sessionId))) return;
  // 切走再切回后助手行已被重建：闭包里的旧 bubble 已脱离 DOM，
  // 这里从 tasks 取最新引用，后续事件才能画到当前页面上
  if (acc && acc.reqId) {
    const t = tasks.get(acc.reqId);
    if (t && t.bubble) bubble = t.bubble;
  }
  // 对话日志（实际发给大模型的内容 / 模型返回 / 工具调用）：先于其它分支处理，
  // 子任务日志（run_tasks 拆分，带 task_index）也一并收入面板
  if (obj.type === "llm_log") { applyLlmLogEntry(obj.entry, obj.task_index); return; }
  // Agent 自动拆分（run_tasks）：先初始化抽屉任务链 + 分栏执行环境
  if (obj.type === "tasks_plan") {
    handleTasksPlan(obj, bubble, acc);
    // 标记“本轮对话发生了拆分”（按请求归属，两条并发对话都拆时互不误判）；
    // request_id 缺失（旧服务端）时也标记，功能不因此丢失
    if (!acc._split && (!obj.request_id || obj.request_id === acc.reqId)) {
      acc._split = true;
    }
    return;
  }
  // 多 Agent 编排（orchestrate）：后端推 orch_start / orch_wave / orch_done（不带
  // task_index，走父流）。在这里实时渲染黑板面板（波次进度 / 任务状态 / 事件流）。
  if (obj.type === "orch_start") { handleOrchStart(obj, bubble); return; }
  if (obj.type === "orch_wave")  { handleOrchWave(obj); return; }
  if (obj.type === "orch_event") { handleOrchEvent(obj); return; }
  if (obj.type === "orch_done")  { handleOrchDone(obj); return; }
  // 子任务事件（带 task_index）→ 并行任务分栏渲染；父任务事件走下方原逻辑
  if (obj.task_index != null && TASK_EVENT_TYPES.has(obj.type)) {
    handleTaskChunk(obj); return;
  }
  if (obj.type === "delta") {
    if (!acc.started) acc.started = true;
    acc.text += obj.content;
    noteDelta(obj.content);  // 实时速度 / 命中率写进状态栏
    setBubble(bubble, acc.text);
    if (acc.msg) acc.msg.content = acc.text;  // 同步到 messages 中的助手条目（供“带入上下文”开关绑定）
    scrollToBottom();
    feedLiveSpeech(acc);          // 自动朗读：成句就立刻送合成，不等 done
  } else if (obj.type === "delta_retract") {
    // 流式期间模型边生成边按"答案"推送，但本轮实际发起了工具调用：
    // 这段文本是模型显式计划/结论，从答案气泡撤回到思考块的「计划」段
    const c = obj.content || "";
    if (c && acc.text.endsWith(c)) {
      acc.text = acc.text.slice(0, acc.text.length - c.length);
      setBubble(bubble, acc.text);
      if (acc.msg) acc.msg.content = acc.text;
    }
    if (c) {
      const r = normalizeRound(obj.round);
      if (obj.unfinished) {
        // 收尾轮半成品：几万字符原文塞进折叠思考块，不建默认展开的计划卡片；
        // 气泡里只留短占位，persistContext 也就只会落短占位。
        acc.roundReasoning = acc.roundReasoning || {};
        acc.roundReasoning[r] = (acc.roundReasoning[r] || "") + c;
        updateReasoningBox(bubble, acc.roundReasoning[r], r,
          acc.roundPlan && acc.roundPlan[r]);
      } else {
        acc.roundPlan = acc.roundPlan || {};
        acc.roundPlan[r] = (acc.roundPlan[r] || "") + c;
        updateReasoningBox(bubble,
          (acc.roundReasoning && acc.roundReasoning[r]) || "", r, acc.roundPlan[r]);
      }
    }
    scrollToBottom();
    abortLiveSpeech(acc);         // 撤回的正文不能继续念
  } else if (obj.type === "reasoning") {
    // Agent 工具轮中模型的内部思考：折叠块展示，并随 SSE 实时更新（按轮）
    noteDelta(obj.content);  // 思考 token 也计入实时速度，纯思考阶段不再卡「等待首 token」
    const r = normalizeRound(obj.round);
    acc.roundReasoning = acc.roundReasoning || {};
    acc.roundReasoning[r] = (acc.roundReasoning[r] || "") + (obj.content || "");
    updateReasoningBox(bubble, acc.roundReasoning[r], r,
      acc.roundPlan && acc.roundPlan[r]);
    scrollToBottom();
  } else if (obj.type === "assistant_id") {
    // 后端生成的本轮 assistant 消息 id：回填，使 agent-history.json
    // 里的思考/工具痕迹刷新后能按此 id 关联回放
    if (acc.msg && !acc.msg.id) acc.msg.id = obj.id || newId();
  } else if (obj.type === "usage") {
    // 替换而非合并：本轮没带 cache 时不能残留上一轮的命中率 / perf
    lastUsage = Object.assign({}, obj.usage || {});
    if (live) live.hitReady = true;   // 本轮命中率已到达，状态栏去掉「上轮」前缀
    renderLiveStatus();
  } else if (obj.type === "workspace") {
    if (obj.project_path) {
      // 基于原对象浅拷贝，保留 external / system_prompt / files 等字段；
      // 旧写法重建对象会丢掉 external，把外部工作空间误标成「默认位置」。
      currentProject = Object.assign({}, currentProject || {}, {
        id: obj.project, name: obj.project_name, path: obj.project_path,
      });
      localStorage.setItem("chat_project_path", currentProject.path);
      loadWorkspaceSettings();
    }
    currentSession = obj.session
      ? { id: obj.session, name: obj.session_name || obj.name }
      : { id: obj.id, name: obj.name };
    if (obj.session) localStorage.setItem("chat_session_id", obj.session);
    updateSessionUI();
  } else if (obj.type === "context") {
    updateCtxBadge(obj);
    // 压缩真发生时，在助手气泡上方插入提示条（同一事件只插一次）
    if (bubble) renderContextChips(bubble.parentElement, obj, bubble);
  } else if (obj.type === "tool_call") {
    addToolCallCard(bubble, obj);
  } else if (obj.type === "tool_progress") {
    updateToolProgress(bubble, obj);
  } else if (obj.type === "approval_required") {
    showApprovalIn(bubble.parentElement, obj);
  } else if (obj.type === "approval_resolved") {
    resolveApprovalIn(bubble.parentElement, obj);
  } else if (obj.type === "tool_result") {
    updateToolCallCard(bubble, obj);
  } else if (obj.type === "file_diff") {
    addDiffCard(bubble, obj);
  } else if (obj.type === "steering_applied") {
    // 纯 UI 旁路事件：模型已在轮边界看见引导。drain 一次会取空整条队列
    // （多条合并成一条），所以一个事件即代表当前所有排队引导都已生效。
    // 绝不把 obj.content 塞回 messages —— 那会重复一条并打乱前缀顺序。
    if (acc) acc.steerPending = 0;
    document.querySelectorAll(".steer-row:not(.steer-applied)").forEach(r => {
      r.classList.add("steer-applied");
    });
    toast("回合内引导已生效（第 " + (obj.round || 1) + " 步）");
  } else if (obj.type === "stall_warning") {
    // 纯 UI 旁路：模型侧的换策略引导已在当轮 tool 结果里，这里只提示人
    setTaskStatusSafe("⚠ 连续 " + (obj.streak || 0) + " 步没有新进展，已提示模型换策略");
  } else if (obj.type === "budget_extended") {
    setTaskStatusSafe("进展正常，自动续 " + (obj.added || 0) + " 轮（第 "
      + (obj.extensions_used || 1) + " 次）");
  } else if (obj.type === "agent_continue") {
    // 默认关闭自动续写，正常不会收到；仅服务端把 AGENT_MAX_CONTINUE 改回 >0 时生效。
    // 续写内容直接拼在原答案后面流式显示；状态栏保留速度 / 命中率，只换前缀。
    if (live) live.note = "续写中（第 " + (obj.round || 1) + " 轮）";
    renderLiveStatus();
  } else if (obj.type === "agent_end") {
    acc.endReason = obj.reason || "";
    // detail 是 reason=completed 的细分（answer / answer_empty / model_error）：
    // 只用来把「没真给出答案」的收尾从状态栏说清楚，不改变 unfinished 的主判定。
    if (obj.reason === "max_rounds") {
      setTaskStatusSafe(obj.stalled
        ? "⚠ 反复没有新进展，已基于已执行步骤收尾"
        : "⚠️ 已达轮数保险丝，以下为基于已执行步骤的总结");
    } else if (obj.detail === "answer_empty") {
      setTaskStatusSafe("⚠️ 本轮未形成结论（模型未返回正文）");
    } else if (obj.detail === "model_error") {
      setTaskStatusSafe("⚠️ 模型调用失败，本轮无有效响应");
    }
    // 最终答案的长度截断状态：服务端默认不做自动续写，只提示用户显式发送「继续」
    if (obj.unfinished === true) {
      showTruncNote(bubble, obj.detail === "answer_empty"
        ? "⚠️ 本轮未形成结论：模型既无正文也无思考内容——可重试或发送“继续”"
        : "⚠️ 本轮未形成结论，完整输出已移到上方思考块——发送“继续”可接续");
    } else if (obj.truncated === true) {
      showTruncNote(bubble,
        "⚠️ 已达生成长度上限，回复不完整——发送“继续”可接续，或在「采样参数」调大正文预算");
    } else if (obj.continue_rounds) {
      // 仅在服务端把 AGENT_MAX_CONTINUE 改回 >0 恢复自动续写时才可能出现
      showTruncNote(bubble,
        "📝 回答较长，已自动续写 " + obj.continue_rounds + " 次后完整");
    }
  } else if (obj.type === "done") {
    acc.completed = true;
    if (_voice.auto || _voice.autoRead) {
      // 自动朗读（独立开关「🔊 自动朗读」或「🎧 语音对话模式」）：
      // 起过增量朗读就冲刷末尾残句并收尾；没成句的短回复走整段兜底。
      const S = acc.speech;
      if (S && S.play) flushLiveSpeech(acc);
      else if (!S || !S.disabled) {
        try { speakBubble(document.createElement("button"), () => acc.text); } catch (e) {}
      }
    }
    if (_voice.auto || _voice.autoSend) {
      // 自动发送（独立开关「⚡ 自动发送」或「🎧 语音对话模式」）：排空发送队列
      if (_voice.autoQueue.length) {
        const _nxt = _voice.autoQueue.shift();
        setTimeout(() => {
          const _inp = document.getElementById("input");
          const _sid = currentSession ? currentSession.id : null;
          if (_inp && !_voice.recording &&
              sessionLiveTasks(_sid).length === 0 && !isSessionTaskBusy(_sid)) {
            _inp.value = _nxt;
            // 排队出队的这条同样来自语音识别：补置一次性标记，否则排队消息
            // 会丢掉同音纠错指引（入队时置的标记已被上一轮 send() 复位）
            _voice.lastFromVoice = true;
            send();
          } else { _voice.autoQueue.unshift(_nxt); }
        }, 150);
      }
    }
    // 达到 max_tokens 上限被截断：在气泡操作区加一条可见提示（回答断在中途，
    // 不提示的话用户完全看不出内容不完整；发送“继续”走标准 chat 路径即可接续）
    if (obj.unfinished === true) {
      showTruncNote(bubble,
        "⚠️ 本轮未形成结论，完整输出已移到上方思考块——发送“继续”可接续");
    } else if (obj.truncated === true) {
      showTruncNote(bubble,
        "⚠️ 已达生成长度上限，回复不完整——发送“继续”可接续，或在「采样参数」调大正文预算");
    }
  } else if (obj.type === "error") {
    acc.completed = true;
    acc.errored = true;
    // 已有内容时只追加错误提示，不要把整条答案替换成一行错误，
    // 否则界面显示错误、上下文却仍存着完整答案，两边不一致。
    setBubble(bubble, (acc.text ? acc.text + "\n\n" : "") + "⚠️ " + (obj.message || "出错"));
    bubble.style.color = "var(--err)";
  }
}

// agent_end(max_rounds) 等提示：写进顶部状态区（若存在），不打断主流程
function setTaskStatusSafe(msg) {
  const st = document.getElementById("taskStatus");
  if (st) st.textContent = msg;
}

// 给某条进行中的助手气泡添加“停止”按钮（只中断这一条对话任务）
function addTaskStopButton(bubble, controller, reqId) {
  const row = bubble.closest(".msg");
  if (!row) return null;
  // 明细区嵌在同一行里，子任务列也带 .actions —— 只取汇总行自己的操作区
  const actions = directChild(directChild(row, "col"), "actions");
  if (!actions) return null;
  const btn = el("button", "mini stop-task", "⏹ 停止");
  btn.addEventListener("click", () => {
    controller.abort();
    fetch("/api/cancel", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ request_id: reqId }),
    }).then(() => {
      // 该对话内后台化 bash 已被 kill_bash_by_request 杀掉，但不会有
      // tool_result 收尾；兜底把本气泡所属的这条对话的运行态 bash 卡片标「已停止」
      finalizeRunningBashCards(bubble.parentElement);
    }).catch(() => {});
  });
  actions.appendChild(btn);
  return btn;
}

// ===================== 流式实时指标 =====================
// token 估算与后端 context_manager.estimate_tokens 同一套启发式
// （CJK 1 字≈1 token，拉丁连续串每 4 字符≈1 token），只用于显示速度，
// 不参与任何上下文裁剪决策。
function estimateTextTokens(text) {
  if (!text) return 0;
  const cjk = (text.match(LIVE_CJK) || []).length;
  const rest = text.replace(LIVE_CJK, " ").trim();
  let latin = 0;
  if (rest) for (const w of rest.split(/\s+/)) {
    latin += Math.max(1, Math.ceil(w.length / 4));
  }
  return cjk + latin;
}

function stopLiveTimer() {
  if (liveTimer) { clearInterval(liveTimer); liveTimer = null; }
}

function resetLive() {
  live = { startedAt: performance.now(), firstDeltaAt: null, lastAt: null,
           estTokens: 0, chars: 0, samples: [], hitReady: false, frozen: false };
  lastSpeed = null;
  stopLiveTimer();
}

function ensureLiveTimer() {
  if (liveTimer) return;
  // 每个 delta 到达时也会主动刷新；定时器负责「没有新 delta」的间隔，
  // 让等待首 token 的秒数、以及模型停顿时的速度都能持续更新。
  liveTimer = setInterval(() => {
    if (tasks.size > 0 || taskBusy) renderLiveStatus();
    else stopLiveTimer();
  }, LIVE_TICK_MS);
}

function noteDelta(text) {
  if (!live) resetLive();
  const now = performance.now();
  live.note = null;   // 新 delta 到达：续写提示让回常规指标
  if (live.firstDeltaAt == null) live.firstDeltaAt = now;
  live.lastAt = now;
  live.chars += (text || "").length;
  live.estTokens += estimateTextTokens(text || "");
  if (!live.samples) live.samples = [];   // 兼容热更新前的旧 live 对象
  // 滑动窗口样本：只保留最近 1.5s（至少留 2 个），用「窗口内增量 / 窗口时长」
  // 算速度。首片只有 1 个样本时显示「测速中」，避免分母≈0 闪出上万 tok/s。
  live.samples.push({ t: now, n: live.estTokens });
  while (live.samples.length > 2 && now - live.samples[0].t > 1500) {
    live.samples.shift();
  }
  renderLiveStatus();
}

// 所有任务结束后冻结本轮平均速度（以最后一个 delta 收尾，不含收尾空隙）
function finishLiveIfIdle() {
  if (tasks.size > 0 || taskBusy || !live || live.frozen) return;
  live.frozen = true;
  if (live.firstDeltaAt != null && live.lastAt != null && live.estTokens > 0) {
    const sec = Math.max(0.1, (live.lastAt - live.firstDeltaAt) / 1000);
    lastSpeed = live.estTokens / sec;
  }
  stopLiveTimer();
}

function fmtSpeed(v) { return v >= 100 ? v.toFixed(0) : v.toFixed(1); }

function cacheSummary(c) {
  if (!c || typeof c.hit_ratio !== "number") return "";
  let s = "缓存命中 " + Math.round(c.hit_ratio * 100) + "% (" +
    c.hit_tokens + "/" + (c.hit_tokens + c.miss_tokens) + " tokens)";
  if (c.confidence === "low") s += "（推断值）";
  else if (c.confidence === "medium") s += "（timings 口径）";
  return s;
}

// 就绪态 / 任务完成态共用的「命中 + 速度」后缀
function statusMetricsSuffix() {
  const u = lastUsage || {};
  let s = "";
  const cs = cacheSummary(u.cache);
  if (cs) s += " · " + cs;
  const p = u.perf;
  const speed = (p && typeof p.gen_tokens_per_second === "number")
    ? p.gen_tokens_per_second : lastSpeed;
  if (speed && isFinite(speed)) s += " · 输出 " + fmtSpeed(speed) + " tok/s";
  // KVMem / llama-server 返回 prompt_per_second 时显示 prefill 速度，没有则不显示
  if (p && typeof p.prefill_tokens_per_second === "number")
    s += " · prefill " + fmtSpeed(p.prefill_tokens_per_second) + " tok/s";
  return s;
}

function liveStatusTitle() {
  const u = lastUsage || {};
  const lines = ["dsone · 运行指标"];
  if (u.input_tokens != null) {
    lines.push("最近一次请求：输入 " + u.input_tokens +
      " tokens · 输出 " + (u.output_tokens ?? 0) + " tokens");
  }
  const c = u.cache;
  if (c && typeof c.hit_ratio === "number") {
    lines.push(cacheSummary(c));
    if (c.source) lines.push("命中口径：" + c.source);
  }
  const p = u.perf;
  if (p) {
    if (p.gen_tokens_per_second != null) {
      lines.push("服务端生成 " + fmtSpeed(p.gen_tokens_per_second) + " tok/s" +
        (p.gen_ms != null ? "（" + Math.round(p.gen_ms) + " ms / " +
          Math.round(p.gen_tokens || 0) + " tokens）" : ""));
    }
    if (p.prefill_tokens_per_second != null) {
      lines.push("服务端 prefill " + fmtSpeed(p.prefill_tokens_per_second) + " tok/s" +
        (p.prefill_ms != null ? "（" + Math.round(p.prefill_ms) + " ms / " +
          Math.round(p.prefill_tokens || 0) + " tokens）" : ""));
    }
  }
  if (lastSpeed != null) {
    lines.push("前端估算平均输出 " + fmtSpeed(lastSpeed) + " tok/s（流式实时值按字估算）");
  }
  return lines.join("\n");
}

function renderLiveStatus() {
  if (tasks.size === 0 && !taskBusy) return;
  if (!live) resetLive();
  ensureLiveTimer();
  const head = (live && live.note) ? "● " + live.note
    : (tasks.size > 1 ? "● 进行中 " + tasks.size + " 个任务" : "● 生成中");
  const parts = [head];
  const now = performance.now();
  if (live.firstDeltaAt == null) {
    parts.push("⏳ 等待首 token " +
      ((now - live.startedAt) / 1000).toFixed(1) + "s");
  } else {
    const arr = live.samples || [];
    if (arr.length >= 2) {
      const span = Math.max(0.08, (now - arr[0].t) / 1000);
      const speed = Math.max(0, (live.estTokens - arr[0].n) / span);
      parts.push("⚡ " + fmtSpeed(speed) + " tok/s");   // 最近 1.5s 窗口估算
    } else {
      parts.push("⚡ 测速中…");
    }
    parts.push("已输出 ≈" + Math.round(live.estTokens) + " tokens");
  }
  const c = lastUsage && lastUsage.cache;
  if (c && typeof c.hit_ratio === "number") {
    // 本轮 usage 一到达就去掉「上轮」，直接显示本轮实测命中率
    parts.push((live.hitReady ? "" : "上轮") + cacheSummary(c));
  }
  const lp = lastUsage && lastUsage.perf;
  if (lp && typeof lp.prefill_tokens_per_second === "number") {
    // 当前轮 prefill 已结束（usage 到达）时显示实测值；生成中为上一轮的值
    parts.push((live.hitReady ? "" : "上轮") +
      "prefill " + fmtSpeed(lp.prefill_tokens_per_second) + " tok/s");
  }
  typingEl.textContent = parts.join(" · ");
  typingEl.title = liveStatusTitle();
}

// 有在途流时锁住发送按钮（仍可继续在输入框里打字）。
// 放在状态条刷新里统一驱动：send() 里 tasks.set / finally 里 tasks.delete
// 之后都会调用它，不用在多处手工开关。
function syncSendBtn() {
  if (!sendBtn) return;
  // 发送态 / 补充引导都按当前会话判定：其它会话在途保活时，本会话仍可正常发送
  const curSid = currentSession ? currentSession.id : null;
  const live = sessionLiveTasks(curSid);
  const locked = live.length > 0 || isSessionTaskBusy(curSid);
  // 忙时不禁用发送按钮：Agent 回合点击会走补充引导（steer），任务/规划回合
  // 点击则保留输入并提示等待。禁用只会让用户误以为输入被丢弃。
  sendBtn.disabled = false;
  sendBtn.classList.toggle("send-pending", locked);
  sendBtn.title = locked ? "本会话上一条对话正在执行：Agent 回合可点补充引导；任务执行中请等完成后再发送" : "";
  if (steerBtn) {
    // 补充按钮：仅在当前会话有在途 Agent 回合时出现（chat 模式无轮边界，服务端不注册邮箱）
    steerBtn.style.display = live.length > 0 ? "inline-block" : "none";
    const t = live[live.length - 1];
    const canSteer = !!(t && t.acc && t.acc.reqId);
    steerBtn.disabled = !canSteer || inputEl.value.trim() === "";
    steerBtn.title = !canSteer
      ? "当前回合不支持补充（纯对话模式无轮边界）"
      : (inputEl.value.trim() === "" ? "先输入补充内容，再点补充" : "不打断当前生成，下一步生效");
  }
}

// 全局状态条：生成中显示实时速度 / 命中率，结束后显示本轮汇总
function updateGlobalStatus() {
  syncSendBtn();
  finishLiveIfIdle();
  const curSid = currentSession ? currentSession.id : null;
  const live = sessionLiveTasks(curSid);
  if (live.length > 0 || isSessionTaskBusy(curSid)) { renderLiveStatus(); return; }
  let s = "✓ 就绪";
  const otherLive = sessionLiveTasks(null).length - live.length;
  if (otherLive > 0) s += " · 其它会话 " + otherLive + " 个任务进行中";
  if (lastUsage && lastUsage.input_tokens != null) {
    s += " · 输入 " + lastUsage.input_tokens +
      " · 输出 " + (lastUsage.output_tokens ?? 0) + " tokens";
  }
  s += statusMetricsSuffix();
  typingEl.textContent = s;
  typingEl.title = liveStatusTitle();
}

