/* dsone 协同作战室（swarm）前端逻辑。
 * 独立页面，不依赖 app-core/app-chat（避免顶层 DOM 初始化报错），
 * 自带轻量工具函数。SSE 消费沿用 fetch stream + \n\n 切块模式。
 */
"use strict";

// ---------- 轻量工具 ----------
function $(id) { return document.getElementById(id); }
function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text != null) e.textContent = text;
  return e;
}
function esc(s) {
  return String(s == null ? "" : s)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}
function toast(msg, level) {
  level = level || "ok";
  const t = el("div", "toast toast-" + level, msg);
  document.body.appendChild(t);
  setTimeout(() => t.remove(), level === "err" ? 5000 : 2500);
}
async function api(path, body) {
  const opt = body == null ? {} : {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  };
  const r = await fetch(path, opt);
  const j = await r.json().catch(() => ({}));
  if (r.status === 401) {
    // token 缺失/失效：app-core 的 token 门会弹出，这里只给明确提示
    throw new Error("访问 token 无效或缺失（401），请在弹出的 token 门中输入后重试");
  }
  if (!r.ok || j.ok === false) throw new Error(j.error || ("HTTP " + r.status));
  return j;
}

// ---------- 全局状态 ----------
let currentGroup = null;      // 当前打开的群详情
let agentCache = [];          // 智能体注册表缓存
let esReader = null;          // 当前 SSE reader（切群/停止时取消）
const agentColorByName = {};  // 名字 -> 颜色

// ---------- 智能体管理 ----------
async function loadAgents() {
  try {
    const j = await api("/api/swarm/agents");
    agentCache = j.agents || [];
    agentCache.forEach(a => { agentColorByName[a.name] = a.color; });
    renderAgentList();
    renderMemberCheckboxes();
  } catch (e) { toast("加载智能体失败：" + e.message, "err"); }
}

function renderAgentList() {
  const box = $("agentList");
  box.innerHTML = "";
  if (!agentCache.length) {
    box.appendChild(el("div", "empty-hint", "还没有智能体，下面新增一个"));
    return;
  }
  agentCache.forEach(a => {
    const row = el("div", "swarm-list-row");
    const dot = el("span", "member-dot");
    dot.style.background = a.color;
    row.appendChild(dot);
    row.appendChild(el("span", null, a.name));
    const sp = el("span", "sp");
    row.appendChild(sp);
    const edit = el("button", "btn mini", "编辑");
    edit.onclick = () => {
      $("agName").value = a.name;
      $("agPersona").value = a.persona || "";
      $("agModel").value = a.model_id || "";
      $("agName").dataset.editId = a.id;
    };
    const del = el("button", "btn mini danger", "删除");
    del.onclick = async () => {
      if (!confirm("删除智能体「" + a.name + "」？")) return;
      try { await api("/api/swarm/agent/delete", { id: a.id });
            toast("已删除"); loadAgents(); }
      catch (e) { toast(e.message, "err"); }
    };
    row.appendChild(edit); row.appendChild(del);
    box.appendChild(row);
  });
}

function renderMemberCheckboxes() {
  const box = $("memberCheckboxes");
  box.innerHTML = "";
  if (!agentCache.length) {
    const hint = el("div", "empty-hint",
      "还没有智能体。先关闭本窗口，点「👥 智能体管理」创建至少一个智能体，再回来建群。");
    const go = el("button", "btn mini", "去创建智能体");
    go.style.marginTop = "8px";
    go.onclick = () => {
      $("groupModal").classList.remove("show");
      $("agentsModal").classList.add("show");
    };
    const wrap = el("div");
    wrap.appendChild(hint);
    wrap.appendChild(document.createElement("br"));
    wrap.appendChild(go);
    box.appendChild(wrap);
    return;
  }
  agentCache.forEach(a => {
    const lab = el("label", "agent-check");
    const cb = el("input");
    cb.type = "checkbox"; cb.value = a.id;
    lab.appendChild(cb);
    const dot = el("span", "member-dot");
    dot.style.background = a.color;
    lab.appendChild(dot);
    lab.appendChild(el("span", null, a.name));
    // 辩论模式分边下拉（默认隐藏，切到辩论时显示）
    const sel = el("select", "side-select");
    sel.dataset.agentId = a.id;
    sel.style.display = "none";
    const oAuto = el("option"); oAuto.value = ""; oAuto.textContent = "自动分边";
    const oPro = el("option"); oPro.value = "正方"; oPro.textContent = "正方";
    const oCon = el("option"); oCon.value = "反方"; oCon.textContent = "反方";
    sel.appendChild(oAuto); sel.appendChild(oPro); sel.appendChild(oCon);
    sel.onchange = () => { sel.style.display = selectedMode() === "debate" ? "" : "none"; };
    lab.appendChild(sel);
    box.appendChild(lab);
  });
}

async function saveAgent() {
  const name = $("agName").value.trim();
  if (!name) { toast("名字不能为空", "warn"); return; }
  try {
    await api("/api/swarm/agent/save", {
      id: $("agName").dataset.editId || "",
      name, persona: $("agPersona").value, model_id: $("agModel").value.trim(),
    });
    $("agName").dataset.editId = "";
    $("agName").value = ""; $("agPersona").value = ""; $("agModel").value = "";
    toast("智能体已保存");
    loadAgents();
  } catch (e) { toast(e.message, "err"); }
}

// ---------- 群列表 ----------
const GROUP_STATUS_TEXT = { idle: "待启动", running: "协同中", done: "已完成",
  aborted: "已停止", exhausted: "轮次用尽", error: "出错" };

async function loadGroups() {
  try {
    const j = await api("/api/swarm/groups");
    renderGroupList(j.groups || []);
  } catch (e) { toast("加载群列表失败：" + e.message, "err"); }
}

function renderGroupList(groups) {
  // 辩论群名称前加 ⚔️ 便于区分
  const box = $("groupList");
  box.innerHTML = "";
  if (!groups.length) {
    box.appendChild(el("div", "empty-hint", "还没有群，点右上「＋ 新建群」"));
    return;
  }
  groups.sort((a, b) => (b.created_at || 0) - (a.created_at || 0));
  groups.forEach(g => {
    const row = el("div", "group-row");
    if (currentGroup && g.id === currentGroup.id) row.classList.add("active");
    row.appendChild(el("span", "g-name",
      (g.mode === "debate" ? "⚔️ " : "🐝 ") + (g.name || "协同群")));
    row.appendChild(el("span", "g-status",
      GROUP_STATUS_TEXT[g.status] || g.status || ""));
    const del = el("span", "g-del", "✕");
    del.title = "删除此群";
    del.onclick = (ev) => { ev.stopPropagation(); deleteGroup(g); };
    row.appendChild(del);
    row.onclick = () => openGroup(g.id);
    box.appendChild(row);
  });
}

async function deleteGroup(g) {
  if (!confirm("确定删除群「" + (g.name || "") + "」？消息记录会一并删除。")) return;
  try {
    await api("/api/swarm/group/delete", { id: g.id });
    if (currentGroup && currentGroup.id === g.id) {
      currentGroup = null;
      stopStream();
      $("swarmTitle").textContent = "🐝 协同作战室";
      setStatus("idle");
      $("memberBox").innerHTML = "";
      $("timeline").innerHTML = '<div class="empty-hint">选择或新建一个协同群，发布需求后智能体们会在这里协同作战。</div>';
    }
    toast("群已删除");
    loadGroups();
  } catch (e) { toast("删除失败：" + e.message, "err"); }
}

// ---------- 群 ----------
async function createGroup() {
  const name = $("gName").value.trim();
  const goal = $("gGoal").value.trim();
  const ids = Array.from(document.querySelectorAll("#memberCheckboxes input:checked"))
    .map(x => x.value);
  if (!agentCache.length) {
    toast("还没有智能体：请先关闭本窗口，点「👥 智能体管理」创建至少一个智能体，再回来建群", "warn");
    return;
  }
  if (!ids.length) { toast("至少勾选一个成员", "warn"); return; }
  if (!goal && selectedMode() !== "debate") {
    toast("需求不能为空", "warn"); return;
  }
  const isolation = $("gIsolation") && $("gIsolation").checked;
  const mode = selectedMode();
  const body = { name, member_ids: ids, goal, file_isolation: isolation,
                 mode };
  if (mode === "debate") {
    const notes = {};
    document.querySelectorAll(".side-select").forEach(sel => {
      if (sel.value && sel.closest("label").querySelector("input:checked")) {
        notes[sel.dataset.agentId] = "[" + sel.value + "]";
      }
    });
    if (Object.keys(notes).length) body.member_notes = notes;
  }
  if (mode === "debate") {
    const topic = ($("gTopic") && $("gTopic").value.trim()) || "";
    if (!topic) { toast("辩论模式需要填写辩题", "warn"); return; }
    // 辩题作为群目标，补充要求拼在后面
    body.goal = goal ? topic + "\n\n【补充要求】" + goal : topic;
    body.rounds = Math.max(2, Math.min(20,
      parseInt(($("gRounds") && $("gRounds").value) || "6", 10) || 6));
  }
  try {
    const j = await api("/api/swarm/group/create", body);
    $("groupModal").classList.remove("show");
    toast("群已创建，启动协同…");
    openGroup(j.group.id, { autoRun: true });
  } catch (e) { toast(e.message, "err"); }
}

function selectedMode() {
  const box = $("gMode");
  const act = box && box.querySelector(".mode-opt.active");
  return (act && act.dataset.mode) || "coordinate";
}

function switchMode(mode) {
  const box = $("gMode");
  if (!box) return;
  box.querySelectorAll(".mode-opt").forEach(o =>
    o.classList.toggle("active", o.dataset.mode === mode));
  const radio = box.querySelector('input[value="' + mode + '"]');
  if (radio) radio.checked = true;
  const opts = $("debateOpts");
  if (opts) opts.style.display = mode === "debate" ? "" : "none";
  // 同步分边下拉可见性
  document.querySelectorAll(".side-select").forEach(sel => {
    sel.style.display = mode === "debate" ? "" : "none";
    if (mode !== "debate") sel.value = "";
  });
  // 辩论模式：需求框改当补充说明用，标签跟着变
  const goalLabel = $("gGoal") && $("gGoal").closest("label");
  if (goalLabel) {
    goalLabel.textContent = mode === "debate"
      ? "补充要求（可空，如「要求引用具体数据」）"
      : "需求（发布给智能体的任务）";
  }
  const goalInput = $("gGoal");
  if (goalInput) {
    goalInput.placeholder = mode === "debate"
      ? "可空：对辩论的额外要求"
      : "描述你要智能体们协同完成的需求";
  }
}

async function openGroup(gid, opts) {
  stopStream();
  opts = opts || {};
  try {
    const j = await api("/api/swarm/group?id=" + encodeURIComponent(gid));
    currentGroup = j.group;
    renderGroup();
    loadGroups();
    // 从群列表打开 = 只读查看历史；opts.autoRun 仅新建群时用
    if (opts.autoRun) runGroup(gid);
  } catch (e) { toast("打开群失败：" + e.message, "err"); }
}

function renderGroup() {
  const g = currentGroup;
  if (!g) return;
  $("swarmTitle").textContent =
    (isDebateGroup(g) ? "⚔️ " : "🐝 ") + (g.name || "协同群");
  setStatus(g.status);
  // 成员栏
  const ml = $("memberList");
  let memBox = $("memberBox");
  if (!memBox) {
    memBox = el("div");
    memBox.id = "memberBox";
    ml.appendChild(memBox);
  }
  memBox.innerHTML = "";
  (g.members || []).forEach(m => {
    const row = el("div", "member-row");
    const dot = el("span", "member-dot idle");
    dot.style.background = agentColorByName[m.name] || "#888";
    dot.dataset.agent = m.name;
    row.appendChild(dot);
    row.appendChild(el("span", null, m.name));
    ml.appendChild(row);
  });
  // 时间线
  const tl = $("timeline");
  tl.innerHTML = "";
  if (g.goal) tl.appendChild(el("div", "swarm-goal", g.goal));
  (g.messages || []).forEach(m => tl.appendChild(renderMsg(m)));
  tl.scrollTop = tl.scrollHeight;
}

function isDebateGroup(g) {
  return !!(g && g.mode === "debate");
}

function renderMsg(m) {
  const wrap = el("div", "swarm-msg");
  const av = el("div", "swarm-avatar", (m.sender || "?").slice(0, 1));
  av.style.background = agentColorByName[m.sender] || "#666";
  wrap.appendChild(av);
  const bub = el("div", "swarm-bubble");
  if (m.kind === "mention") bub.classList.add("mention");
  if (m.kind === "result") bub.classList.add("result");
  if (m.kind === "summary") bub.classList.add("summary");
  bub.appendChild(el("div", "sender", m.sender + " · " + kindLabel(m.kind)));
  let content = esc(m.content);
  // @提及高亮
  (m.mentions || []).forEach(n => {
    content = content.replace(new RegExp("@" + esc(n), "g"),
      '<span class="mention-tag">@' + esc(n) + "</span>");
  });
  const body = el("div");
  body.innerHTML = content;
  bub.appendChild(body);
  wrap.appendChild(bub);
  return wrap;
}

function kindLabel(k) {
  return ({ status: "状态", result: "成果", mention: "@提及",
            dispatch: "派发", speech: "发言", summary: "总结",
            user: "用户插话", error: "错误" })[k] || k;
}

function setStatus(st) {
  const s = $("swarmStatus");
  if (!st || st === "idle") { s.style.display = "none"; return; }
  s.style.display = "";
  s.className = "swarm-status " + (st === "running" ? "running"
    : (st === "done" ? "done" : ""));
  s.textContent = ({ running: "协同中", done: "已完成", aborted: "已停止",
                     exhausted: "轮次用尽", error: "出错" })[st] || st;
  $("btnStop").style.display = st === "running" ? "" : "none";
}

function setMemberBusy(name, busy) {
  const dot = document.querySelector('.member-dot[data-agent="' + name + '"]');
  if (dot) dot.className = "member-dot " + (busy ? "busy" : "idle");
}

// ---------- SSE 流 ----------
function stopStream() {
  if (esReader) { try { esReader.cancel(); } catch (e) {} esReader = null; }
}

async function runGroup(gid) {
  stopStream();
  setStatus("running");
  let resp;
  try {
    resp = await fetch("/api/swarm/group/run", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ id: gid }),
    });
  } catch (e) { toast("连接失败：" + e.message, "err"); return; }
  if (!resp.ok || !resp.body) { toast("启动失败 HTTP " + resp.status, "err");
    setStatus("error"); return; }
  esReader = resp.body.getReader();
  const dec = new TextDecoder();
  let buf = "";
  try {
    while (true) {
      const { done, value } = await esReader.read();
      if (done) break;
      buf += dec.decode(value, { stream: true });
      let idx;
      while ((idx = buf.indexOf("\n\n")) >= 0) {
        const chunk = buf.slice(0, idx); buf = buf.slice(idx + 2);
        const line = chunk.split("\n").find(l => l.startsWith("data:"));
        if (!line) continue;
        let obj;
        try { obj = JSON.parse(line.slice(5)); } catch (e) { continue; }
        handleSwarmEvent(obj);
      }
    }
  } catch (e) { /* 连接断开 */ }
  finally { esReader = null; }
}

function handleSwarmEvent(o) {
  const tl = $("timeline");
  switch (o.type) {
    case "swarm_start":
      (o.members || []).forEach(n => setMemberBusy(n, false));
      break;
    case "swarm_dispatch":
      setMemberBusy(o.assignee, true);
      pushMsg({ sender: isDebateGroup(currentGroup) ? "主持人"
                : (currentGroup ? currentGroup.coordinator : "协调者"),
                kind: "dispatch", content: "派发任务给 " + o.assignee + "："
                + o.instruction, mentions: [o.assignee] });
      break;
    case "swarm_member_start":
      setMemberBusy(o.agent, true);
      break;
    case "swarm_member_done":
      setMemberBusy(o.agent, false);
      pushMsg({ sender: o.agent, kind: o.kind || "result", content: o.content });
      refreshPanel();
      break;
    case "swarm_member_error":
      setMemberBusy(o.agent, false);
      pushMsg({ sender: o.agent, kind: "error", content: o.error });
      break;
    case "swarm_message":
      if (o.message) pushMsg(o.message);
      break;
    case "swarm_done":
      setStatus(o.status);
      if (o.summary) pushMsg({ sender: currentGroup ? currentGroup.coordinator
                : "协调者", kind: "summary", content: o.summary });
      refreshPanel();
      break;
    case "swarm_error":
      toast("协同出错：" + o.error, "err");
      break;
  }
}

function pushMsg(m) {
  if (!currentGroup) return;
  currentGroup.messages = currentGroup.messages || [];
  currentGroup.messages.push(m);
  const tl = $("timeline");
  tl.appendChild(renderMsg(m));
  tl.scrollTop = tl.scrollHeight;
}

// ---------- 成果面板（黑板 + 任务） ----------
async function refreshPanel() {
  if (!currentGroup) return;
  try {
    const j = await api("/api/swarm/group/blackboard?id="
      + encodeURIComponent(currentGroup.id));
    renderPanel(j.blackboard || {});
  } catch (e) {
    // 群任务尚未运行时黑板不存在，静默回退到消息流成果
    renderPanelFromGroup();
  }
}

function renderPanel(bb) {
  renderBlackboard(bb.blackboard || {});
  renderTasks(bb.tasks || {});
}

function renderBlackboard(kv) {
  const box = $("bbList");
  box.innerHTML = "";
  const keys = Object.keys(kv).filter(k => kv[k]);
  if (!keys.length) {
    box.appendChild(el("div", "empty-hint", "暂无数据"));
    return;
  }
  keys.forEach(k => {
    const item = el("div", "bb-item");
    item.appendChild(el("div", "bb-key", k));
    item.appendChild(el("div", "bb-val", String(kv[k]).slice(0, 200)));
    box.appendChild(item);
  });
}

function renderTasks(tasks) {
  const taskList = $("taskList");
  taskList.innerHTML = "";
  const ids = Object.keys(tasks);
  if (!ids.length) {
    taskList.appendChild(el("div", "empty-hint", "暂无任务"));
    return;
  }
  ids.forEach(tid => {
    const t = tasks[tid] || {};
    const item = el("div", "task-item");
    const st = t.status || "pending";
    const badge = el("span", "st st-" + st, st);
    item.appendChild(badge);
    const title = t.title || t.instruction || tid;
    item.appendChild(el("span", null, " " + String(title).slice(0, 60)));
    if (t.assignee) item.appendChild(el("span", "task-assignee", " → " + t.assignee));
    taskList.appendChild(item);
    if (t.result) {
      item.appendChild(el("div", "task-result", String(t.result).slice(0, 300)));
    }
  });
}

function renderPanelFromGroup() {
  // 回退：黑板接口不可用时，从消息流提取成果
  const taskList = $("taskList");
  taskList.innerHTML = "";
  const results = (currentGroup.messages || []).filter(m =>
    m.kind === "result" || (isDebateGroup(currentGroup) && m.kind === "speech"));
  if (!results.length) {
    taskList.appendChild(el("div", "empty-hint", "暂无成果"));
    return;
  }
  results.forEach(m => {
    const item = el("div", "task-item");
    item.appendChild(el("span", "st st-done", m.sender));
    item.appendChild(document.createTextNode(" " + m.content.slice(0, 80)));
    taskList.appendChild(item);
  });
}

// ---------- 用户插话 ----------
async function joinGroup() {
  const text = $("joinInput").value.trim();
  if (!text || !currentGroup) return;
  $("joinInput").value = "";
  try {
    await api("/api/swarm/group/join", { id: currentGroup.id, content: text });
    pushMsg({ sender: "用户", kind: "user", content: text });
  } catch (e) { toast(e.message, "err"); }
}

async function stopGroup() {
  if (!currentGroup) return;
  try { await api("/api/swarm/group/stop", { id: currentGroup.id });
        toast("已发送停止"); }
  catch (e) { toast(e.message, "err"); }
}

// ---------- 初始化 ----------
function init() {
  $("btnAgents").onclick = () => { loadAgents();
    $("agentsModal").classList.add("show"); };
  $("btnCloseAgents").onclick = () => $("agentsModal").classList.remove("show");
  $("btnSaveAgent").onclick = saveAgent;
  $("btnNewGroup").onclick = () => { loadAgents();
    $("groupModal").classList.add("show"); };
  $("btnCloseGroup").onclick = () => $("groupModal").classList.remove("show");
  $("btnCreateGroup").onclick = createGroup;
  const modeBox = $("gMode");
  if (modeBox) {
    modeBox.querySelectorAll(".mode-opt").forEach(o => {
      o.onclick = () => switchMode(o.dataset.mode);
    });
  }
  $("btnJoin").onclick = joinGroup;
  $("btnStop").onclick = stopGroup;
  $("joinInput").addEventListener("keydown", e => {
    if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); joinGroup(); }
  });
  loadAgents();
  loadGroups();
}
document.addEventListener("DOMContentLoaded", init);
