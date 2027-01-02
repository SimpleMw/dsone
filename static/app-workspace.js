// ==== app-workspace.js (split from app.js, lines 5162-6343) ====
// ===================== 工作空间树 / 会话 =====================
// 排版对标 WorkBuddy：工作空间作为分组头（📁 名称），会话列在其下。
// 会话 = 工作空间数据目录下 sessions/ 容器里一个按「当前时间」命名的文件夹
// （内含 .workspace.json / context.json / agent-history.json / 会话产物）。
// currentProject 持有工作空间根目录，供 /api/context /api/agent_history /
// /api/save_product 复用；会话容器由后端解析，前端只传工作空间路径 + sid。

const WS_COLLAPSE_KEY = "dsone_ws_collapsed";
let wsCollapsed = (() => {
  try { return new Set(JSON.parse(localStorage.getItem(WS_COLLAPSE_KEY) || "[]")); }
  catch (e) { return new Set(); }
})();

function relTime(ts) {
  if (!ts) return "";
  const t = new Date(String(ts).replace(" ", "T"));
  const diff = (Date.now() - t.getTime()) / 1000;
  if (isNaN(diff)) return String(ts);
  if (diff < 60) return "刚刚";
  if (diff < 3600) return Math.floor(diff / 60) + " 分钟前";
  if (diff < 86400) return Math.floor(diff / 3600) + " 小时前";
  if (diff < 86400 * 7) return Math.floor(diff / 86400) + " 天前";
  return String(ts).slice(0, 10);
}

function updateSessionUI() {
  document.querySelectorAll("#wsTree .sess-item").forEach((e) => {
    e.classList.toggle("active",
      e.dataset.id === (currentSession ? currentSession.id : "") &&
      e.dataset.ws === (currentProject ? currentProject.path : ""));
  });
}

// 「已归档」分组的展开状态（按工作空间路径）。只存内存：刷新页面默认收起，
// 归档会话不占常规列表；搜索命中归档会话时会自动展开，方便就地找回。
const archivedOpen = new Set();

// —— 会话批量删除模式：勾选框逐条选择，工作空间组头提供「全选 / 删除所选」 ——
// 只存内存：刷新页面即退出批量模式，避免误删残留勾选。
let batchMode = false;
const batchSel = new Set();   // 勾选的会话键：ws.path + "\u0000" + sid

function batchKey(wsPath, sid) { return wsPath + "\u0000" + sid; }
function batchClear() { batchMode = false; batchSel.clear(); }

// 当前工作空间里已勾选、且此刻仍可见（未被搜索过滤掉）的会话键
function batchSelectedKeys(wsPath, visible) {
  const keys = [];
  for (const s of visible) {
    const k = batchKey(wsPath, s.id);
    if (batchSel.has(k)) keys.push(k);
  }
  return keys;
}

function sessionMatches(s, q) {
  if (!q) return true;
  return (s.name || "").toLowerCase().includes(q) ||
         (s.summary || "").toLowerCase().includes(q);
}

// —— 轻量右键菜单：items = [{label, icon, danger?, onClick}] ——
let _ctxMenuEl = null;
function showCtxMenu(x, y, items) {
  closeCtxMenu();
  const m = el("div", "ctx-menu");
  for (const it of items) {
    const b = el("div", "ctx-item" + (it.danger ? " danger" : ""));
    if (it.icon) b.appendChild(el("span", "ctx-ico", it.icon));
    b.appendChild(el("span", "ctx-label", it.label));
    b.addEventListener("click", () => { closeCtxMenu(); it.onClick(); });
    m.appendChild(b);
  }
  document.body.appendChild(m);
  _ctxMenuEl = m;
  // 防止超出视口
  const r = m.getBoundingClientRect();
  if (x + r.width > window.innerWidth - 4) x = window.innerWidth - r.width - 4;
  if (y + r.height > window.innerHeight - 4) y = window.innerHeight - r.height - 4;
  m.style.left = x + "px";
  m.style.top = y + "px";
  setTimeout(() => {
    document.addEventListener("click", closeCtxMenu, { once: true });
    document.addEventListener("contextmenu", closeCtxMenu, { once: true });
    window.addEventListener("resize", closeCtxMenu, { once: true });
  }, 0);
}
function closeCtxMenu() {
  if (_ctxMenuEl) { _ctxMenuEl.remove(); _ctxMenuEl = null; }
}
// 在系统文件管理器中打开工作空间 / 会话文件夹
async function revealPath(project, session) {
  try {
    const data = await (await fetch("/api/reveal", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(session ? { project, session } : { project }),
    })).json();
    if (data.error) toast(data.error);
    else toast("已在文件管理器中打开：" + data.path);
  } catch (e) { toast("打开文件夹失败：" + e.message); }
}

function renderTree() {
  const box = document.getElementById("wsTree");
  box.innerHTML = "";
  const q = (document.getElementById("sessSearch").value || "").trim().toLowerCase();
  for (const ws of treeData) {
    const all = ws.sessions || [];
    const live = all.filter((s) => !s.archived);
    const liveHit = live.filter((s) => sessionMatches(s, q));
    const archHit = all.filter((s) => s.archived && sessionMatches(s, q));
    if (q && !liveHit.length && !archHit.length) continue;  // 搜索时隐藏无匹配的工作空间
    // —— 工作空间组头 ——
    const head = el("div", "ws-head");
    head.dataset.ws = ws.path;
    head.classList.toggle("collapsed", wsCollapsed.has(ws.path));
    head.appendChild(el("span", "ws-chev", "▾"));
    head.appendChild(el("span", "ws-ico", "📁"));
    const nm = el("span", "ws-name", ws.name || "(未命名)");
    nm.title = ws.path;
    head.appendChild(nm);
    head.appendChild(el("span", "ws-cnt", String(live.length)));
    const acts = el("span", "ws-acts");
    const add = el("button", "mini ws-add", "➕");
    add.title = "在此工作空间新建会话";
    add.addEventListener("click", (e) => { e.stopPropagation(); newSession(ws.path); });
    const cfg = el("button", "mini ws-cfg", "⚙");
    cfg.title = "工作空间设置（重命名 / 删除 / 文件夹地址）";
    cfg.addEventListener("click", (e) => { e.stopPropagation(); openProjectConfig(ws.path); });
    acts.appendChild(add); acts.appendChild(cfg);
    // 批量模式：组头内追加「全选 / 删除所选 / 完成」
    if (batchMode) {
      const batchBtns = el("span", "ws-batch");
      const selAll = el("button", "mini", "全选");
      selAll.title = "勾选当前显示的全部会话";
      selAll.addEventListener("click", (e) => {
        e.stopPropagation();
        for (const s of [...liveHit, ...archHit]) batchSel.add(batchKey(ws.path, s.id));
        renderTree();
      });
      const delSel = el("button", "mini danger", "删除所选");
      delSel.title = "删除已勾选的会话";
      delSel.addEventListener("click", (e) => { e.stopPropagation(); batchDelete(ws.path, liveHit, archHit); });
      const done = el("button", "mini", "完成");
      done.title = "退出批量删除模式";
      done.addEventListener("click", (e) => { e.stopPropagation(); batchClear(); renderTree(); });
      batchBtns.appendChild(selAll); batchBtns.appendChild(delSel); batchBtns.appendChild(done);
      head.appendChild(batchBtns);
    }
    head.appendChild(acts);
    head.addEventListener("click", () => {
      if (wsCollapsed.has(ws.path)) wsCollapsed.delete(ws.path);
      else wsCollapsed.add(ws.path);
      localStorage.setItem(WS_COLLAPSE_KEY, JSON.stringify([...wsCollapsed]));
      renderTree();
    });
    head.addEventListener("contextmenu", (e) => {
      e.preventDefault(); e.stopPropagation();
      showCtxMenu(e.clientX, e.clientY, [
        { icon: "📂", label: "打开文件位置", onClick: () => revealPath(ws.path) },
        { icon: "➕", label: "新建会话", onClick: () => newSession(ws.path) },
        { icon: "☑", label: "批量删除会话", onClick: () => { batchMode = true; batchSel.clear(); renderTree(); } },
        { icon: "⚙", label: "工作空间设置", onClick: () => openProjectConfig(ws.path) },
      ]);
    });
    box.appendChild(head);
    if (wsCollapsed.has(ws.path)) continue;
    // —— 常规会话行（已归档的不在这里） ——
    if (!liveHit.length && !q) {
      box.appendChild(el("div", "sess-empty", "（暂无会话，点 ＋ 新建）"));
    }
    for (const s of liveHit) box.appendChild(renderSessionRow(ws, s, false));
    // —— 已归档分组：默认折叠，点开可恢复 / 查看摘要 ——
    if (archHit.length) {
      const open = !!q || archivedOpen.has(ws.path);
      const grp = el("div", "sess-arch-head");
      grp.appendChild(el("span", "arch-ico", "📦"));
      grp.appendChild(el("span", "arch-label", "已归档"));
      grp.appendChild(el("span", "arch-cnt", String(archHit.length)));
      grp.appendChild(el("span", "arch-chevron" + (open ? "" : " closed"), "▾"));
      grp.title = "归档会话的文件仍保存在磁盘上，可被历史检索找到";
      grp.addEventListener("click", () => {
        if (archivedOpen.has(ws.path)) archivedOpen.delete(ws.path);
        else archivedOpen.add(ws.path);
        renderTree();
      });
      box.appendChild(grp);
      if (open) {
        for (const s of archHit) box.appendChild(renderSessionRow(ws, s, true));
      }
    }
  }
}

function renderSessionRow(ws, s, archived) {
  const active = currentSession && currentSession.id === s.id &&
    currentProject && currentProject.path === ws.path;
  const item = el("div", "sess-item" + (active ? " active" : "") +
    (archived ? " archived" : ""));
  item.dataset.id = s.id;
  item.dataset.ws = ws.path;
  if (batchMode) {
    const key = batchKey(ws.path, s.id);
    const cb = el("input", "sess-check");
    cb.type = "checkbox";
    cb.checked = batchSel.has(key);
    cb.addEventListener("click", (e) => e.stopPropagation());
    cb.addEventListener("change", () => {
      if (cb.checked) batchSel.add(key); else batchSel.delete(key);
      renderTree();
    });
    item.appendChild(cb);
    item.classList.add("batch");
  }
  const line1 = el("div", "sess-line1");
  const name = el("span", "sess-name", s.name || "新会话");
  name.title = s.name || "新会话";
  line1.appendChild(name);
  const dot = el("span", "sess-dot", "●");
  // 运行中标记：全局在途会话集合里有这个会话就加 .running
  if (window._runningSessions && window._runningSessions.has(s.id)) {
    dot.classList.add("running");
    dot.title = "有回合正在运行";
  }
  line1.appendChild(dot);
  line1.appendChild(el("span", "sess-time", relTime(s.updated_at || s.created_at)));
  item.appendChild(line1);
  if (archived && s.summary) {
    const sum = el("div", "sess-summary", s.summary);
    sum.title = s.summary;
    item.appendChild(sum);
  }
  const acts = el("span", "sess-acts");
  const del = el("button", "mini danger", "🗑"); del.title = "删除";
  del.addEventListener("click", (e) => { e.stopPropagation(); deleteSession(ws.path, s.id); });
  acts.appendChild(del);
  if (!batchMode) item.appendChild(acts);
  item.addEventListener("click", () => {
    if (batchMode) {
      const key = batchKey(ws.path, s.id);
      if (batchSel.has(key)) batchSel.delete(key); else batchSel.add(key);
      renderTree();
      return;
    }
    selectSession(ws.path, s.id);
  });
  item.addEventListener("contextmenu", (e) => {
    e.preventDefault(); e.stopPropagation();
    if (batchMode) return;   // 批量模式下屏蔽单会话右键菜单
    showCtxMenu(e.clientX, e.clientY, [
      { icon: "🔗", label: "复制会话引用", onClick: () => copySessionRef(ws, s) },
      { icon: "📋", label: "复制引用并插入输入框",
        onClick: () => copySessionRef(ws, s, true) },
      { icon: "📂", label: "打开文件位置", onClick: () => revealPath(ws.path, s.id) },
      { icon: "✎", label: "重命名", onClick: () => renameSession(ws.path, s.id) },
      { icon: archived ? "↩" : "📦", label: archived ? "取消归档" : "归档",
        onClick: () => setSessionArchived(ws.path, s.id, !archived) },
      { icon: "🗑", label: "删除", danger: true, onClick: () => deleteSession(ws.path, s.id) },
    ]);
  });
  return item;
}

// ---- 会话引用：跨会话定位（右键复制 -> 在别的会话里粘贴给模型） ----
// 引用串格式与后端 app/workspace.py 的 REF_PREFIX / find_session_by_ref 一致：
//   @会话:<工作空间名>/<会话id>
// 模型收到后按 <工作空间数据目录>/sessions/<会话id>/ 读 context.json 等文件。
const SESSION_REF_PREFIX = "@会话:";

function sessionRefOf(ws, s) {
  return SESSION_REF_PREFIX + (ws.name || "") + "/" + s.id;
}

async function copySessionRef(ws, s, insert) {
  const ref = sessionRefOf(ws, s);
  if (insert) insertRefToInput(ref + " ");
  await copyText(ref);
  toast("已复制会话引用：" + ref, "ok");
}

// 把引用插到输入框末尾（不覆盖已有内容，方便「引用 A + 追问 B」一起发）
function insertRefToInput(text) {
  const box = (typeof inputEl !== "undefined" && inputEl) || document.getElementById("input");
  if (!box) return;
  const cur = box.value || "";
  const gap = cur && !/\s$/.test(cur) ? " " : "";
  box.value = cur + gap + text;
  box.focus();
  const n = box.value.length;
  try { box.setSelectionRange(n, n); } catch (e) {}
  box.dispatchEvent(new Event("input", { bubbles: true }));
}

// 归档 / 取消归档：只改 .workspace.json 的标记，后端不移动、不删除任何会话文件。
// 归档当前正在看的会话时切到别的未归档会话（没有就新建），避免继续往隐藏会话里聊。
async function setSessionArchived(wsPath, sid, doArchive) {
  let data;
  try {
    data = await (await fetch("/api/session/" + (doArchive ? "archive" : "unarchive"), {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ project: wsPath, id: sid }),
    })).json();
  } catch (e) { toast("归档操作失败：" + e.message); return; }
  if (data.error) { toast(data.error); return; }
  if (!data.ok) { toast("会话不存在或归档失败"); return; }
  if (doArchive && currentSession && currentSession.id === sid &&
      currentProject && currentProject.path === wsPath) {
    currentSession = null;
    await loadTree();
  } else {
    await refreshTree();
  }
  toast(doArchive ? "已归档：文件保留，可用历史检索找回" : "已取消归档");
}

// 拉取整棵树（工作空间 + 各自会话），并尽量恢复上次的选中状态
async function loadTree() {
  try {
    const data = await (await fetch("/api/tree")).json();
    treeData = data.tree || [];
    renderTree();
    // 飞书「打开会话」按钮直达：?ws=<工作空间>&sid=<会话id> 优先于本地记忆，
    // 消费后从地址栏移除，刷新不会重复跳转
    let savedWs = localStorage.getItem("chat_project_path");
    let savedSess = localStorage.getItem("chat_session_id");
    try {
      const q = new URLSearchParams(location.search);
      const qWs = q.get("ws"), qSid = q.get("sid");
      if (qWs || qSid) {
        if (qWs) savedWs = qWs;
        if (qSid) savedSess = qSid;
        const rest = new URLSearchParams(q);
        rest.delete("ws"); rest.delete("sid");
        const qs = rest.toString();
        history.replaceState(null, "", location.pathname + (qs ? "?" + qs : ""));
      }
    } catch (e) {}
    if (savedWs) {
      const ws = treeData.find((p) => p.path === savedWs);
      if (ws) {
        // 归档会话不再自动选中：刷新页面 / 归档当前会话后，落到最近的常规会话
        const live = (ws.sessions || []).filter((s) => !s.archived);
        if (live.some((s) => s.id === savedSess)) {
          await selectSession(ws.path, savedSess);
          return;
        }
        if (live.length) { await selectSession(ws.path, live[0].id); return; }
      }
    }
    // 无有效存档：选最近有会话的工作空间的第一个**未归档**会话；否则新建
    for (const ws of treeData) {
      const live = (ws.sessions || []).filter((s) => !s.archived);
      if (live.length) { await selectSession(ws.path, live[0].id); return; }
    }
    const dft = treeData.find((p) => !p.external) || treeData[0];
    if (dft) await newSession(dft.path);
  } catch (e) { toast("加载工作空间失败：" + e.message); }
}

// 刷新整棵树；若当前选中仍存在则保持选中
async function refreshTree() {
  const keepWs = currentProject ? currentProject.path : null;
  const keepSess = currentSession ? currentSession.id : null;
  const data = await (await fetch("/api/tree")).json();
  treeData = data.tree || [];
  const stillThere = keepWs && treeData.some((p) => p.path === keepWs) &&
    keepSess && (treeData.find((p) => p.path === keepWs).sessions || [])
      .some((s) => s.id === keepSess);
  renderTree();
  if (stillThere) { updateSessionUI(); fillProjectConfig(); }
}

// ➕ 新建工作空间：输入文件夹地址，留空用默认 ~/.dsone
async function newProject() {
  const root = await uiPrompt("工作空间文件夹地址（留空则使用默认 ~/.dsone）：", "");
  if (root === null) return;
  try {
    const body = root.trim() ? { root: root.trim() } : {};
    const data = await (await fetch("/api/projects", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    })).json();
    if (data.error) { toast(data.error); return; }
    await refreshTree();
    wsCollapsed.delete(data.path);
    localStorage.setItem(WS_COLLAPSE_KEY, JSON.stringify([...wsCollapsed]));
    renderTree();
    toast("已打开工作空间：" + (data.name || ""));
  } catch (e) { toast("新建工作空间失败：" + e.message, "err"); }
}

// 设置面板里指定文件夹地址打开：不存在则创建，并在其中初始化 .dsone/
async function openWorkspaceRoot() {
  const raw = (document.getElementById("wsRootInput").value || "").trim();
  if (!raw) { toast("请先填写工作空间文件夹地址"); return; }
  try {
    const data = await (await fetch("/api/projects", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ root: raw }),
    })).json();
    if (data.error) { toast(data.error); return; }
    await refreshTree();
    wsCollapsed.delete(data.path);
    localStorage.setItem(WS_COLLAPSE_KEY, JSON.stringify([...wsCollapsed]));
    renderTree();
    configTarget = data.path;
    fillProjectConfig(data);
    document.getElementById("wsRootInput").value = "";
    toast("已打开工作空间：" + (data.name || raw));
  } catch (e) { toast("打开工作空间失败：" + e.message); }
}

// 选中某个工作空间下的某个会话（树形排版的统一入口）
// ---------- 会话级 SSE：实时接收 job_done / chat_done，不用手动刷新 ----------
// 只订阅当前会话（后端 event_bus 按会话广播；多浏览器同开会话都能收到）。
// 事件只覆盖「连接之后」发生的；历史消息由 GET /api/session 拉全量对齐。
let _eventsSource = null;
function detachEvents() {
  if (_eventsSource) { try { _eventsSource.close(); } catch (e) {} _eventsSource = null; }
}
function attachEvents(sid) {
  detachEvents();
  if (!sid) return;
  let url = "/api/events?session=" + encodeURIComponent(sid);
  const t = localStorage.getItem("dsone_token");
  if (t) url += "&token=" + encodeURIComponent(t);
  const es = new EventSource(url);
  es.onmessage = (e) => {
    try {
      const ev = JSON.parse(e.data);
      if (!ev || ev.session !== sid) return;
      if (ev.type === "job_done") {
        toast("⏰ 定时任务「" + (ev.job_name || "") + "」完成");
        refreshCurrentSessionMessages();
      } else if (ev.type === "chat_done") {
        // 回合完成：无在途流时静默对齐一次（正在看的流已实时渲染，不重复）
        if (tasks.size === 0) refreshCurrentSessionMessages();
      }
    } catch (err) { console.warn("events parse failed", err); }
  };
  // EventSource 断线自动重连，无需手动处理
  _eventsSource = es;
}
// 重新拉取当前会话的消息与痕迹并渲染（后端已落盘）
async function refreshCurrentSessionMessages() {
  if (!currentProject || !currentSession) return;
  const data = await (await fetch("/api/session?project=" +
    encodeURIComponent(currentProject.path) +
    "&id=" + encodeURIComponent(currentSession.id))).json();
  if (data.error) return;
  const sess = data.session;
  messages = sess.messages && sess.messages.length ? sess.messages
    : [{ id: SYSTEM_MSG_ID, role: "system", content: SYSTEM_PROMPT, include_in_context: true }];
  currentSessionId = sess.session_id || null;
  let traceByMsg = null;
  try {
    const h = await (await fetch("/api/agent_history?workspace=" +
      encodeURIComponent(currentProject.path) +
      "&id=" + encodeURIComponent(currentSession.id))).json();
    if (h && h.history && h.history.by_message) traceByMsg = h.history.by_message;
  } catch (e) {}
  renderMessages(messages, traceByMsg);
}
async function selectSession(wsPath, sid) {
  // 切会话只"挂起"在途流（token 隔离 UI），不断连接：后端继续生成并落盘
  // 到原会话，切回来时回答是完整的。若用 abort，后端会把流当成停止，
  // 已生成部分被截断落盘，切回后回答不完整。
  suspendActiveStreams();
  const ws = treeData.find((p) => p.path === wsPath);
  if (!ws) { toast("工作空间不存在"); return; }
  const data = await (await fetch("/api/session?project=" + encodeURIComponent(wsPath) +
    "&id=" + encodeURIComponent(sid))).json();
  if (data.error) { toast(data.error); return; }
  const sess = data.session;
  currentProject = ws;
  currentSession = { id: sess.id, name: sess.name };
  attachEvents(sess.id);
  loadWorkspaceSettings();
  localStorage.setItem("chat_project_path", wsPath);
  localStorage.setItem("chat_session_id", sess.id);
  const msgs = sess.messages && sess.messages.length ? sess.messages
    : [{ id: SYSTEM_MSG_ID, role: "system", content: SYSTEM_PROMPT, include_in_context: true }];
  currentSessionId = sess.session_id || null;
  messages = msgs;
  let traceByMsg = null;
  try {
    const h = await (await fetch(
  "/api/agent_history?workspace=" + encodeURIComponent(currentProject.path) +
  "&id=" + encodeURIComponent(sess.id)
)).json();
    if (h && h.history && h.history.by_message) traceByMsg = h.history.by_message;
  } catch (e) { console.warn('agent_history fetch failed', e); }
  renderMessages(messages, traceByMsg);
  // 切回时有在途流（思考/执行中）：重建助手行并回放已落盘的轨迹，
  // 后续 SSE 事件继续往新行里渲染（_isLive 恢复为 true）
  for (const [reqId, entry] of tasks) {
    const acc = entry.acc;
    if (acc._sessionId !== sess.id || acc.completed || acc.stopped || acc.errored) continue;
    if (!acc.msg) {
      acc.msg = { id: newId(), role: "assistant", content: "", include_in_context: true };
      messages.push(acc.msg);
    }
    const newBubble = addAssistantMessage(acc.text, () => acc.msg.content, acc.msg);
    entry.bubble = newBubble;
    const col = newBubble.parentElement;
    const row = newBubble.closest(".msg");
    if (acc.msg.id && traceByMsg && traceByMsg[acc.msg.id]) {
      renderAgentTrace(col, traceByMsg[acc.msg.id]);
      restoreOrchPanelsInCol(col, traceByMsg[acc.msg.id]);
    }
    // 切走再切回：挂起审批框同样丢失（reconnectActiveTurn 因 tasks 非空会跳过），
    // 这里补画一次，token 去重保证不会与流事件重复（挂到行级，懒渲染重建后仍可找回）
    renderPendingApprovals(sess.id, row || col);
    if (acc.roundReasoning) {
      for (const [rk, rt] of Object.entries(acc.roundReasoning)) {
        updateReasoningBoxIn(col, rt, Number(rk),
          acc.roundPlan && acc.roundPlan[Number(rk)]);
      }
    }
    if (acc.text) setBubble(newBubble, acc.text);
  }
  // 刷新 / 切会话后重连续看：该会话若有在途回合（worker 还在跑），
  // 建气泡并带 from_seq 订阅 /api/chat/stream 回放 + 实时跟随（fire-and-forget）
  reconnectActiveTurn(sess.id);
  wsCollapsed.delete(wsPath);   // 选中会话时自动展开其工作空间
  if (isMobile.matches) closeSidebar();   // 手机上选中会话后收起侧栏
  localStorage.setItem(WS_COLLAPSE_KEY, JSON.stringify([...wsCollapsed]));
  renderTree();
  updateSessionUI();
}

// 在指定工作空间新建会话（时间命名的文件夹），并切换过去
async function newSession(wsPath, name) {
  const p = wsPath || (currentProject ? currentProject.path : null);
  if (!p) { toast("请先选择或新建工作空间"); return; }
  const body = { project: p };
  if (name) body.name = name;
  const data = await (await fetch("/api/sessions", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  })).json();
  if (data.error) { toast(data.error); return; }
  await refreshTree();
  await selectSession(p, data.id);
  toast("已新建会话：" + (data.name || ""));
}

async function renameSession(wsPath, sid) {
  const ws = treeData.find((x) => x.path === wsPath);
  const s = ws ? (ws.sessions || []).find((x) => x.id === sid) : null;
  const name = await uiPrompt("重命名会话：", s ? s.name : "");
  if (name === null) return;
  await (await fetch("/api/session/rename", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ project: wsPath, id: sid, name }),
  })).json();
  if (currentSession && currentSession.id === sid &&
      currentProject && currentProject.path === wsPath) {
    currentSession.name = name;
  }
  await refreshTree();
  updateSessionUI();
}

async function deleteSession(wsPath, sid) {
  if (!(await uiConfirm("删除该会话（含其全部消息与产物文件）？此操作不可恢复。", { title: "删除会话", danger: true }))) return;
  await (await fetch("/api/session/delete", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ project: wsPath, id: sid }),
  })).json();
  if (currentSession && currentSession.id === sid &&
      currentProject && currentProject.path === wsPath) {
    currentSession = null;
    await loadTree();     // 重新选择一个会话（必要时自动新建）
  } else {
    await refreshTree();
  }
}

// 批量删除：一次确认全部所选，逐个调用 /api/session/delete（复用单删接口，
// 后端无需改动）；当前正在查看的会话若被删掉，最后统一走 loadTree 重新选择。
async function batchDelete(wsPath, liveHit, archHit) {
  const visible = [...liveHit, ...archHit];
  const keys = batchSelectedKeys(wsPath, visible);
  if (!keys.length) { toast("请先勾选要删除的会话"); return; }
  const names = visible.filter((s) => keys.includes(batchKey(wsPath, s.id)))
    .map((s) => s.name || "新会话");
  const preview = names.length <= 5 ? names.join("、") :
    names.slice(0, 5).join("、") + " 等 " + names.length + " 个";
  if (!(await uiConfirm("删除所选 " + keys.length + " 个会话（含各自全部消息与产物文件）？此操作不可恢复。\n" + preview,
      { title: "批量删除会话", danger: true }))) return;
  let okCnt = 0, failCnt = 0;
  const failedKeys = [];
  const curDeleted = currentSession && currentProject && currentProject.path === wsPath;
  for (const k of keys) {
    const sid = k.slice(wsPath.length + 1);
    if (curDeleted && currentSession.id === sid) currentSession = null;
    try {
      const data = await (await fetch("/api/session/delete", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ project: wsPath, id: sid }),
      })).json();
      if (data.ok) okCnt++; else { failCnt++; failedKeys.push(k); }
    } catch (e) { failCnt++; failedKeys.push(k); }
    batchSel.delete(k);
  }
  await loadTree();   // 统一刷新（当前会话可能已被删，需要重新选择）
  // 刷新后核对磁盘真实状态：接口报成功但目录仍在的（文件被占用等），
  // 计入失败并保留勾选，方便直接重试。
  const remain = new Set();
  for (const ws of treeData) {
    if (ws.path !== wsPath) continue;
    for (const s of (ws.sessions || [])) remain.add(batchKey(wsPath, s.id));
  }
  const ghost = failedKeys.filter((k) => !remain.has(k));
  const stillThere = failedKeys.filter((k) => remain.has(k));
  for (const k of stillThere) batchSel.add(k);   // 没删掉的保留勾选，便于重试
  let msg = failCnt ? ("批量删除完成：成功 " + okCnt + " 个，失败 " + failCnt + " 个")
                    : ("已删除 " + okCnt + " 个会话");
  if (ghost.length) msg += "；其中 " + ghost.length + " 个报成功但实际未删除（文件可能被占用），请关闭相关窗口后重试";
  toast(msg);
}

// ---- 工作空间设置面板（容器 = 文件夹地址；重命名 / 删除 / 指定地址打开） ----
let configTarget = null;   // 设置面板当前编辑的工作空间 path（由会话行的 ⚙ 设定）
function fillProjectConfig(ws) {
  const p = ws || treeData.find((x) => x.path === configTarget) || currentProject;
  if (!p) return;
  configTarget = p.path;
  document.getElementById("projName").value = p.name || "";
  const tag = p.external ? "📁 外部文件夹" : "🏠 默认位置";
  document.getElementById("wsPathText").textContent =
    tag + "：" + (p.path || "—");
  document.getElementById("wsPathText").title = p.path || "";
}
function setProjStatus(text, ok) {
  const s = document.getElementById("projStatus");
  s.textContent = text || "";
  s.className = "status" + (ok === true ? " ok" : ok === false ? " bad" : "");
}
async function saveProjectConfig() {
  if (!configTarget) { setProjStatus("请先在会话列表点工作空间行的 ⚙", false); return; }
  const name = document.getElementById("projName").value;
  const data = await (await fetch("/api/project/update", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ path: configTarget, name }),
  })).json();
  if (data.ok) {
    await refreshTree();
    if (currentProject && currentProject.path === configTarget) {
      currentProject.name = data.project.name;
    }
    fillProjectConfig();
    setProjStatus("✓ 已保存工作空间名称", true);
  } else setProjStatus(data.error || "保存失败", false);
}
async function deleteProject() {
  if (!configTarget) { setProjStatus("请先在会话列表点工作空间行的 ⚙", false); return; }
  const p = treeData.find((x) => x.path === configTarget) || currentProject;
  if (!p) return;
  const external = !!p.external;
  const where = "\n\n路径：" + p.path;
  const msg = external
    ? "将只删除该工作空间的 .dsone 数据目录（含全部会话），文件夹内其它文件会保留。" + where + "\n\n确认删除？"
    : "这是默认工作空间（~/.dsone），将清空其中全部会话，此操作不可恢复。" + where + "\n\n确认清空？";
  if (!(await uiConfirm(msg, { title: "删除工作空间", danger: true }))) return;
  await (await fetch("/api/project/delete", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ path: p.path }),
  })).json();
  if (currentProject && currentProject.path === p.path) {
    currentProject = null; currentSession = null;
    localStorage.removeItem("chat_project_path");
    localStorage.removeItem("chat_session_id");
    detachEvents();
  }
  configTarget = null;
  await loadTree();
}
function openProjectConfig(wsPath) {
  configTarget = wsPath || (currentProject ? currentProject.path : null);
  // 工作空间配置已移到左下角设置弹框（会话 → 工作空间）
  openSettings("workspace");
  fillProjectConfig();
}

// ===================== 保存 / 导出 =====================
async function saveProduct(content, defaultName) {
  if (!currentProject) { toast("尚未选择工作空间"); return; }
  const fn = await uiPrompt("保存到当前工作空间，文件名：", defaultName);
  if (!fn) return;
  try {
    const data = await (await fetch("/api/save_product", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ workspace: currentProject.path, filename: fn, content }),
    })).json();
    if (data.error) { await alertError(data.error); return; }
    toast("已保存：" + data.path);
  } catch (e) { await alertError("保存失败：" + e.message); }
}
async function exportConversation() {
  if (!currentProject) { toast("尚未选择工作空间"); return; }
  const projName = currentProject ? currentProject.name : "未命名工作空间";
  const sessName = currentSession ? currentSession.name : "";
  let md = "# 对话记录（工作空间：" + projName + " / 会话：" + sessName + "）\n\n";
  md += "> 导出时间：" + new Date().toLocaleString() + "\n\n---\n\n";
  for (const m of messages) {
    if (m.role === "system") md += "**系统提示**\n\n" + m.content + "\n\n";
    else if (m.role === "user") md += "**用户**\n\n" + m.content + "\n\n";
    else if (m.role === "tool") {
      md += "> 工具输出（call_id=" + (m.tool_call_id || "?") + "）\n\n```\n"
          + (m.content || "") + "\n```\n\n";
    } else if (m.role === "assistant" && m.tool_calls && m.tool_calls.length) {
      const names = m.tool_calls.map(tc => (tc.function && tc.function.name) || "?").join("、");
      md += "**工具调用：" + names + "**\n\n" + (m.content || "") + "\n\n";
    } else if (m.role === "assistant") md += "**助手**\n\n" + m.content + "\n\n";
  }
  await saveProduct(md, "对话记录_" + tsName() + ".md");
}

// ===================== 模型配置 =====================
function setCfgStatus(text, ok) {
  const s = document.getElementById("cfgStatus");
  s.textContent = text || "";
  s.className = "status" + (ok === true ? " ok" : ok === false ? " bad" : "");
}
async function loadModelConfig() {
  // 生效来源：服务端 config.json 的 model 段（全局持久，换浏览器不丢）。
  // localStorage 里的旧值仅在「与服务端不同」时做一次迁移（POST 回服务端），
  // 迁移成功即清除；迁移失败则静默回落服务端值。
  const def = await getServerConfig();
  let saved = null;
  try { saved = JSON.parse(localStorage.getItem(CONFIG_KEY)); } catch (e) {}
  const cfg = { model_id: def.model_id, api_base: def.api_base, api_key: def.api_key,
                disable_thinking: def.disable_thinking === true };
  if (saved && saved.model_id && saved.model_id !== (def.model_id || "")) {
    try {
      const r = await fetch("/api/config", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ model: { model_id: saved.model_id, api_base: saved.api_base, api_key: saved.api_key } }),
      });
      if (r.ok) {
        const d = await r.json();
        if (d.model_id) cfg.model_id = d.model_id;
        if (d.api_base !== undefined) cfg.api_base = d.api_base;
        if (d.api_key !== undefined) cfg.api_key = d.api_key;
        localStorage.removeItem(CONFIG_KEY);
      }
    } catch (e) { /* 迁移失败：沿用服务端配置 */ }
  } else if (saved) {
    localStorage.removeItem(CONFIG_KEY); // 与服务端一致，直接清掉旧值
  }
  modelConfig = cfg;
  document.getElementById("modelId").value = cfg.model_id || "";
  document.getElementById("apiBase").value = cfg.api_base || "";
  document.getElementById("apiKey").value = cfg.api_key || "";
  document.getElementById("disableThinking").checked = cfg.disable_thinking === true;
  setCfgStatus("");
  syncProviderSelect(cfg.api_base);
  // 已配置 api_base 时后台静默拉取模型列表，实现"打开就在下拉里可选"
  if ((cfg.api_base || "").trim()) fetchModelList(true);
}

// 初始化「服务商快捷选择」下拉
function initProviderSelect() {
  const sel = document.getElementById("providerSelect");
  if (!sel) return;
  sel.innerHTML = "";
  const ph = document.createElement("option");
  ph.value = ""; ph.textContent = "（自定义 / 手动填写）";
  sel.appendChild(ph);
  PROVIDER_PRESETS.forEach((p, i) => {
    const op = document.createElement("option");
    op.value = String(i); op.textContent = p.name;
    sel.appendChild(op);
  });
  sel.addEventListener("change", () => {
    const i = parseInt(sel.value, 10);
    if (isNaN(i) || i < 0 || i >= PROVIDER_PRESETS.length) return;
    const p = PROVIDER_PRESETS[i];
    document.getElementById("apiBase").value = p.base;
    document.getElementById("modelId").value = p.model;
    saveModelConfig();
    setCfgStatus(p.note
      ? "✓ 已填入 " + p.name + "（" + p.base + "）· " + p.note
      : "✓ 已填入 " + p.name + "（" + p.base + "），请补 api_key 后测试连接", true);
    fetchModelList(true); // 拉该厂商真实模型列表，方便精确选 model_id
  });
}
// 当前 api_base 命中预设时同步选中，未命中则显示"自定义"
function syncProviderSelect(apiBase) {
  const sel = document.getElementById("providerSelect");
  if (!sel) return;
  const idx = PROVIDER_PRESETS.findIndex(p => p.base === (apiBase || "").trim());
  sel.value = idx >= 0 ? String(idx) : "";
}

// 一键设置模型：从 api_base 拉取服务端可用模型，填充下拉框
async function fetchModelList(silent) {
  const btn = document.getElementById("cfgFetchModels");
  const sel = document.getElementById("modelSelect");
  if (!silent) setCfgStatus("正在获取模型列表…");
  btn.disabled = true;
  try {
    const data = await (await fetch("/api/models", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        api_base: document.getElementById("apiBase").value.trim(),
        api_key: document.getElementById("apiKey").value.trim(),
      }),
    })).json();
    if (!data.ok) throw new Error(data.error || "获取失败");
    const models = (data.models || []).filter(Boolean);
    sel.innerHTML = "";
    const ph = document.createElement("option");
    ph.value = "";
    ph.textContent = models.length ? "选择模型（共 " + models.length + " 个）…" : "（服务未返回模型）";
    sel.appendChild(ph);
    models.forEach(m => {
      const op = document.createElement("option");
      op.value = m; op.textContent = m;
      sel.appendChild(op);
    });
    const cur = document.getElementById("modelId").value.trim();
    if (cur && models.indexOf(cur) !== -1) sel.value = cur;
    if (!silent) {
      setCfgStatus(models.length
        ? "✓ 已获取 " + models.length + " 个模型，选中即一键设置"
        : "服务可达但未返回模型", !!models.length);
    }
  } catch (e) {
    sel.innerHTML = "";
    const op = document.createElement("option");
    op.value = ""; op.textContent = "（获取失败，请检查 api_base）";
    sel.appendChild(op);
    if (!silent) setCfgStatus("✗ " + e.message, false);
  } finally {
    btn.disabled = false;
  }
}
// 下拉选中即填入 model_id 并保存
function applySelectedModel() {
  const v = document.getElementById("modelSelect").value;
  if (!v) return;
  document.getElementById("modelId").value = v;
  saveModelConfig();
  setCfgStatus("✓ 已切换模型：" + v, true);
}
function readCfgInputs() {
  return {
    model_id: document.getElementById("modelId").value.trim(),
    api_base: document.getElementById("apiBase").value.trim(),
    api_key: document.getElementById("apiKey").value.trim(),
    // 思考模式开关：勾选 = 关闭思考（config 里 disable_thinking=true）
    disable_thinking: document.getElementById("disableThinking").checked,
  };
}
async function saveModelConfig() {
  modelConfig = readCfgInputs();
  setCfgStatus("保存中…");
  try {
    const resp = await fetch("/api/config", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ model: modelConfig }),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok || data.ok === false) {
      setCfgStatus("✗ " + (data.error || "保存失败"), false);
      return;
    }
    // 以服务端回显的生效值为准（model 段与默认字段合并后的完整配置）
    if (data.model) {
      modelConfig = { model_id: data.model.model_id, api_base: data.model.api_base, api_key: data.model.api_key,
                      disable_thinking: data.model.disable_thinking === true };
      document.getElementById("modelId").value = modelConfig.model_id;
      document.getElementById("apiBase").value = modelConfig.api_base;
      document.getElementById("apiKey").value = modelConfig.api_key;
      document.getElementById("disableThinking").checked = modelConfig.disable_thinking === true;
    }
    localStorage.removeItem(CONFIG_KEY); // 不再存浏览器，服务端 config.json 为唯一事实源
    _serverConfigCache = null;           // 失效缓存，下次 getServerConfig 重新拉取
    const savedPath = String(data.config_path || "").replace(/\\/g, "/");
    setCfgStatus("✓ 已写入 " + (savedPath.split("/").pop() || "config.json") + "（全局生效）", true);
  } catch (e) {
    setCfgStatus("✗ " + e.message, false);
  }
}
async function resetModelConfig() {
  let def = {};
  try { def = await (await fetch("/api/config")).json(); } catch (e) {}
  const defaults = { model_id: def.model_id || "", api_base: def.api_base || "", api_key: def.api_key || "",
                     disable_thinking: def.disable_thinking === true };
  // 默认值同样持久化到服务端 config.json（与其余设置行为一致）
  try {
    const resp = await fetch("/api/config", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ model: defaults }),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok || data.ok === false) throw new Error(data.error || "保存失败");
  } catch (e) {
    setCfgStatus("✗ 恢复默认失败：" + e.message, false);
    return;
  }
  modelConfig = defaults;
  localStorage.removeItem(CONFIG_KEY);
  _serverConfigCache = null;
  document.getElementById("modelId").value = modelConfig.model_id;
  document.getElementById("apiBase").value = modelConfig.api_base;
  document.getElementById("apiKey").value = modelConfig.api_key;
  document.getElementById("disableThinking").checked = modelConfig.disable_thinking === true;
  setCfgStatus("✓ 已恢复默认（已写入 config.json）", true);
  fetchModelList(true); // 刷新下拉，尽量选中默认模型
}
async function testModelConfig() {
  setCfgStatus("测试中…");
  try {
    const data = await (await fetch("/api/llm_test", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(readCfgInputs()),
    })).json();
    if (data.ok) {
      const n = (data.models || []).length;
      setCfgStatus("✓ 连接成功" + (n ? "（共 " + n + " 个模型）" : ""), true);
    } else {
      setCfgStatus("✗ " + (data.error || "连接失败"), false);
    }
  } catch (e) { setCfgStatus("✗ " + e.message, false); }
}

// ===================== 上下文策略配置 =====================
function setCtxStatus(text, ok) {
  const s = document.getElementById("ctxStatus");
  s.textContent = text || "";
  s.className = "status" + (ok === true ? " ok" : ok === false ? " bad" : "");
}
function mergeCtx(base, over) {
  const out = JSON.parse(JSON.stringify(base || {}));
  if (over) {
    // 旧 strategy 键不再读写，localStorage 里的旧值直接忽略
    if (over.compression_threshold !== undefined) out.compression_threshold = over.compression_threshold;
    for (const k of ["truncate", "summary"]) {
      if (over[k] !== undefined) out[k] = Object.assign({}, base && base[k], over[k]);
    }
  }
  return out;
}
async function loadContextConfig() {
  const def = await getServerConfig();
  const srvCtx = def.context || { compression_threshold: 22000, truncate: {}, summary: {} };
  let saved = null;
  try { saved = JSON.parse(localStorage.getItem(CTX_KEY)); } catch (e) {}
  contextConfig = saved ? mergeCtx(srvCtx, saved) : JSON.parse(JSON.stringify(srvCtx));
  document.getElementById("ctxThreshold").value = contextConfig.compression_threshold ?? 22000;
  const t = contextConfig.truncate || {};
  const s = contextConfig.summary || {};
  document.getElementById("ctxMaxTurns").value = t.max_history_turns ?? "";
  document.getElementById("ctxMaxTokens").value = t.max_history_tokens ?? "";
  document.getElementById("ctxReserve").value = t.reserve_response_tokens ?? "";
  document.getElementById("ctxKeepHead").value = t.keep_head_turns ?? 4;
  document.getElementById("ctxTrigTurns").value = s.trigger_turns ?? "";
  document.getElementById("ctxTrigTokens").value = s.trigger_tokens ?? "";
  document.getElementById("ctxKeepRecent").value = s.keep_recent_turns ?? "";
  document.getElementById("ctxSumRole").value = s.summary_role || "system";
  setCtxStatus("");
}
function readCtxInputs() {
  const num = (id) => {
    const el = document.getElementById(id);
    if (!el) return 0;
    const v = el.value.trim();
    const n = Number(v);
    return v === "" || isNaN(n) ? 0 : n;
  };
  return {
    compression_threshold: num("ctxThreshold"),
    truncate: {
      max_history_turns: num("ctxMaxTurns"),
      max_history_tokens: num("ctxMaxTokens"),
      reserve_response_tokens: num("ctxReserve"),
      keep_head_turns: num("ctxKeepHead"),
    },
    summary: {
      trigger_turns: num("ctxTrigTurns"),
      trigger_tokens: num("ctxTrigTokens"),
      keep_recent_turns: num("ctxKeepRecent"),
      summary_role: document.getElementById("ctxSumRole").value,
    },
  };
}
function saveContextConfig() {
  contextConfig = readCtxInputs();
  localStorage.setItem(CTX_KEY, JSON.stringify(contextConfig));
  setCtxStatus("✓ 已保存（本浏览器生效，下次对话起生效）", true);
}
async function resetContextConfig() {
  const def = await getServerConfig();
  const srvCtx = def.context || { compression_threshold: 22000, truncate: {}, summary: {} };
  contextConfig = JSON.parse(JSON.stringify(srvCtx));
  localStorage.removeItem(CTX_KEY);
  await loadContextConfig();
  setCtxStatus("✓ 已恢复服务端默认", true);
}

// ===================== 侧边栏（移动端抽屉） =====================
function openSidebar() {
  document.getElementById("sidebar").classList.add("open");
  // 横屏浮层是右侧抽屉、宽度固定，对话仍可读，不必再压一层遮罩
  if (typeof isLandscape !== "undefined" && isLandscape.matches) return;
  document.getElementById("mask").classList.add("show");
}
function closeSidebar() {
  document.getElementById("sidebar").classList.remove("open");
  document.getElementById("mask").classList.remove("show");
}

// ===================== 设置弹框（左下角「⚙ 设置」打开） =====================
// 左侧目录只保留会话；所有配置项集中在弹框内，按左侧分类标签切换右侧面板。
// 各面板内部容器 id（grp-*）保持不变，原有表单逻辑与事件绑定无需改动。
let settingsPane = "model";

function switchSettingsPane(paneId) {
  const panes = document.querySelectorAll(".settings-pane");
  let found = false;
  panes.forEach(p => {
    const on = p.dataset.pane === paneId;
    if (on) found = true;
    p.classList.toggle("active", on);
  });
  if (!found) return;
  settingsPane = paneId;
  document.querySelectorAll(".settings-tab").forEach(t => {
    t.classList.toggle("active", t.dataset.pane === paneId);
  });
  const box = document.getElementById("settingsPanes");
  if (box) box.scrollTop = 0;
  // Skills 跟工作空间走：每次切进该 pane 都按 currentProject 重新拉一次，
  // 避免切换工作空间后还显示上一个空间的技能（其它 pane 是启动时预加载的）。
  if (paneId === "skills" && typeof loadSkills === "function") loadSkills();
  if (paneId === "cli" && typeof loadCli === "function") loadCli();
  if (paneId === "jobs" && typeof loadJobs === "function") loadJobs();
  if (paneId === "voice" && typeof loadVoice === "function") loadVoice();
  if (paneId === "notify" && typeof loadNotify === "function") loadNotify();
  // Agent 工具不在这里自动重建卡片：切 tab 只清前端缓存意义有限（服务端内存
  // 配置才是真值），还会和异步重建竞争、冲掉未保存的编辑。统一走右上角
  // 「刷新配置」按钮：它会先让服务端从磁盘重载，再清缓存重建卡片。
}

function openSettings(paneId) {
  closeSidebar();  // 移动端先收起会话抽屉，避免两层遮罩叠加
  const overlay = document.getElementById("settingsOverlay");
  if (!overlay) return;
  switchSettingsPane(paneId || settingsPane);  // 不带参数打开时停留在上次的分类
  overlay.classList.add("open");
  const btn = document.getElementById("settingsClose");
  if (btn) btn.focus();
}

function closeSettings() {
  const overlay = document.getElementById("settingsOverlay");
  if (overlay) overlay.classList.remove("open");
}

// ---- 语音面板：TTS 引擎 / 音色 / 语速（config.json 的 voice 段） ----
const _VOICE_EDGE_OPTIONS = [
  ["zh-CN-XiaoxiaoNeural", "晓晓（女 · 默认）"],
  ["zh-CN-XiaoyiNeural", "晓伊（女 · 活泼）"],
  ["zh-CN-YunxiNeural", "云希（男 · 阳光）"],
  ["zh-CN-YunjianNeural", "云健（男 · 沉稳）"],
  ["zh-CN-YunxiaNeural", "云夏（男 · 磁性）"],
  ["zh-CN-YunyangNeural", "云扬（男 · 新闻播报）"],
  ["zh-CN-liaoning-XiaobeiNeural", "晓北（女 · 东北口音）"],
  ["zh-CN-shaanxi-XiaoniNeural", "晓妮（女 · 陕西口音）"],
];
let _voiceLoaded = false;

function _voiceStatus(msg, cls) {
  const el = document.getElementById("voiceStatus");
  if (!el) return;
  el.textContent = msg;
  el.className = "status" + (cls ? " " + cls : "");
}

async function loadVoice() {
  if (_voiceLoaded) return;
  try {
    const d = await (await fetch("/api/config", { cache: "no-store" })).json();
    const v = d.voice || {};
    const eng = document.getElementById("voiceEngine");
    if (eng) eng.value = v.tts_engine || "auto";
    const sel = document.getElementById("voiceEdgeVoice");
    if (sel) {
      // 下拉没有的音色（用户手改过 config）：补一个选项
      const cur = v.tts_edge_voice || "zh-CN-XiaoxiaoNeural";
      if (![...sel.options].some(o => o.value === cur)) {
        sel.appendChild(new Option(cur, cur));
      }
      sel.value = cur;
    }
    const sp = document.getElementById("voiceSpeed");
    if (sp) sp.value = v.tts_speed ?? 1.0;
    _voiceSyncEngineVisibility();
    _voiceLoaded = true;
  } catch (e) {
    _voiceStatus("✗ 加载失败：" + e.message, "bad");
  }
}

// ---- edge 音色「更多音色」：按需从微软拉全量音色列表（约 500 个），
// 本地搜索后选中即写回主下拉。原来只有一个自由文本框，用户根本不知道能填什么。
let _edgeVoicesCache = null;   // [{short, gender, locale, sample}, ...]
let _edgeVoicesLoading = false;

function _voiceEdgeMoreStatus(msg, cls) {
  const el = document.getElementById("voiceEdgeMoreStatus");
  if (el) { el.textContent = msg || ""; el.className = "hint" + (cls ? " " + cls : ""); }
}

async function _voiceLoadEdgeVoices() {
  if (_edgeVoicesCache) return _edgeVoicesCache;
  if (_edgeVoicesLoading) return null;
  _edgeVoicesLoading = true;
  _voiceEdgeMoreStatus("正在拉取音色列表…");
  try {
    const r = await fetch("/api/voice/edge_voices", { cache: "no-store" });
    const d = await r.json();
    if (!r.ok || !Array.isArray(d.voices)) throw new Error(d.error || ("HTTP " + r.status));
    _edgeVoicesCache = d.voices;
    return _edgeVoicesCache;
  } catch (e) {
    _voiceEdgeMoreStatus("✗ 拉取失败：" + e.message, "bad");
    return null;
  } finally {
    _edgeVoicesLoading = false;
  }
}

function _voiceRenderEdgeList() {
  const sel = document.getElementById("voiceEdgeList");
  const q = (document.getElementById("voiceEdgeSearch").value || "").trim().toLowerCase();
  const cur = document.getElementById("voiceEdgeVoice").value;
  const all = _edgeVoicesCache || [];
  const hit = q ? all.filter(v =>
    v.short.toLowerCase().indexOf(q) >= 0 ||
    v.locale.toLowerCase().indexOf(q) >= 0 ||
    (v.sample || "").toLowerCase().indexOf(q) >= 0) : all;
  sel.innerHTML = "";
  hit.slice(0, 300).forEach(v => {
    const o = new Option(v.short + " · " + v.sample, v.short);
    if (v.short === cur) o.selected = true;
    sel.appendChild(o);
  });
  if (hit.length > 300) _voiceEdgeMoreStatus("匹配 " + hit.length + " 个，仅显示前 300，可再搜细一点");
  else _voiceEdgeMoreStatus(hit.length ? ("匹配 " + hit.length + " 个") : "没有匹配项");
}

function _voiceInitEdgeMore() {
  const btn = document.getElementById("voiceEdgeMore");
  const box = document.getElementById("voiceEdgeMoreBox");
  if (!btn || !box) return;
  btn.addEventListener("click", async () => {
    const show = box.classList.contains("hidden");
    box.classList.toggle("hidden", !show);
    if (!show) return;
    const list = await _voiceLoadEdgeVoices();
    if (list) _voiceRenderEdgeList();
  });
  document.getElementById("voiceEdgeSearch").addEventListener("input", () => {
    if (_edgeVoicesCache) _voiceRenderEdgeList();
  });
  document.getElementById("voiceEdgePick").addEventListener("click", () => {
    const sel = document.getElementById("voiceEdgeList");
    const v = sel.value;
    if (!v) { _voiceEdgeMoreStatus("先在列表里选一个音色", "bad"); return; }
    const main = document.getElementById("voiceEdgeVoice");
    if (![...main.options].some(o => o.value === v)) main.appendChild(new Option(v + "（更多）", v));
    main.value = v;
    _voiceEdgeMoreStatus("✓ 已选 " + v + "，点「保存」后生效", "ok");
  });
}

// 按所选引擎显隐音色选项：edge 音色只在 auto/edge 有意义（matcha/melo
// 是单音色模型，没有音色可选）。避免用户调了半天不生效的选项。
function _voiceSyncEngineVisibility() {
  const eng = document.getElementById("voiceEngine");
  const val = eng ? eng.value : "auto";
  document.querySelectorAll("#pane-voice .engine-only").forEach(el => {
    const list = (el.dataset.engines || "").split(",");
    el.classList.toggle("hidden", list.indexOf(val) < 0);
  });
}

function _voiceCollect() {
  const eng = document.getElementById("voiceEngine").value;
  const edgeVoice = document.getElementById("voiceEdgeVoice").value;
  const speedRaw = document.getElementById("voiceSpeed").value;
  const speed = parseFloat(speedRaw);
  if (!(speed >= 0.5 && speed <= 2.0))
    return { error: "语速必须在 0.5 ~ 2.0 之间" };
  if (!edgeVoice) return { error: "edge 音色不能为空" };
  const values = { tts_engine: eng, tts_edge_voice: edgeVoice, tts_speed: speed };
  // matcha / melo 是单音色模型：不发送 edge 音色，避免保存后
  // 面板里残留「看起来在用」的无效音色选择（用户切引擎时音色莫名变化的困惑来源）。
  if (eng === "matcha" || eng === "melo") {
    delete values.tts_edge_voice;
  }
  return { values };
}

function _voiceSave() {
  const btn = document.getElementById("voiceSave");
  const c = _voiceCollect();
  if (c.error) { _voiceStatus("✗ " + c.error, "bad"); return; }
  btn.disabled = true;
  _voiceStatus("保存中…");
  fetch("/api/config", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ voice: c.values }),
  })
    .then(async r => {
      const d = await r.json().catch(() => ({}));
      if (!r.ok || d.ok === false) _voiceStatus("✗ " + (d.error || "保存失败"), "bad");
      else {
        _voiceStatus("✓ 已保存，立即生效", "ok");
        if (d.voice) _voiceLoaded = false, loadVoice();  // 刷新回显
        loadVoiceState();                                // 刷新朗读按钮的 sid/speed/引擎
      }
    })
    .catch(e => _voiceStatus("✗ 网络错误：" + e.message, "bad"))
    .finally(() => { btn.disabled = false; });
}

function _voicePreviewStatus(msg, cls) {
  const el = document.getElementById("voicePreviewStatus");
  if (!el) return;
  el.textContent = msg;
  el.className = "status" + (cls ? " " + cls : "");
}

function _voicePreview() {
  const btn = document.getElementById("voicePreview");
  const c = _voiceCollect();
  if (c.error) { _voicePreviewStatus("✗ " + c.error, "bad"); return; }
  const v = c.values;
  btn.disabled = true;
  _voicePreviewStatus("合成中…");
  fetch("/api/tts", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      text: "你好，我是方块。这是按你当前设置合成的语音试听。",
      speed: v.tts_speed,
    }),
  })
    .then(async r => {
      if (!r.ok) {
        const d = await r.json().catch(() => ({}));
        throw new Error(d.error || "合成失败");
      }
      const blob = await r.blob();
      const a = new Audio(URL.createObjectURL(blob));
      a.onended = () => URL.revokeObjectURL(a.src);
      await a.play();
      _voicePreviewStatus("✓ 试听完成（未保存，点「保存」后生效）", "ok");
    })
    .catch(e => _voicePreviewStatus("✗ 试听失败：" + e.message, "bad"))
    .finally(() => { btn.disabled = false; });
}

// ---- 通知推送面板：多渠道（config.json 的 notify 段） ----
// 渠道字段表 = 单一事实源：与后端 config._NOTIFY_CHANNEL_FIELD_SCHEMA /
// notify._CHANNEL_SENDERS 同步登记。新增渠道时三处各加一段，前端卡片自动渲染。
const NOTIFY_CHANNEL_FIELDS = {
  feishu: [
    ["enabled", "checkbox", "启用飞书推送"],
    ["app_id", "text", "App ID"],
    ["app_secret", "text", "App Secret"],
    ["open_id", "text", "Open ID（收件人）"],
    ["base_url", "text", "跳转地址（可空）"],
  ],
  // wechat 预留：实现后在 notify.py 登记 sender、config.py 加字段表，这里同步加
  wechat: [
    ["enabled", "checkbox", "启用微信推送（预留）"],
    ["webhook", "text", "Webhook"],
  ],
};
const NOTIFY_CHANNEL_NAMES = { feishu: "飞书", wechat: "微信" };
const NOTIFY_EVENTS = [
  ["push_chat_done", "回复完成时推送（默认关，需显式开启）"],
  ["push_job_done", "定时任务完成时推送（默认开）"],
  ["push_approval", "权限审批等待时推送（默认开）"],
  ["push_restart", "服务重启开始 / 完成时推送（默认开）"],
];
let _notifyLoaded = false;

function _notifyStatus(msg, cls) {
  const el = document.getElementById("notifyStatus");
  if (!el) return;
  el.textContent = msg;
  el.className = "status" + (cls ? " " + cls : "");
}

function _notifyCardHtml(title, bodyHtml) {
  return '<div class="tool-cfg-card cfg-card"><div class="cfg-card-head">' +
    title + '</div><div class="cfg-card-body">' + bodyHtml + '</div></div>';
}

async function loadNotify() {
  if (_notifyLoaded) return;
  const wrap = document.getElementById("grp-notify");
  if (!wrap) return;
  try {
    const d = await (await fetch("/api/config", { cache: "no-store" })).json();
    const n = d.notify || {};
    const evs = n.events || {};
    wrap.innerHTML = "";
    for (const [ck, fields] of Object.entries(NOTIFY_CHANNEL_FIELDS)) {
      const sub = n[ck] || {};
      let body = "";
      for (const [k, type, label] of fields) {
        const val = sub[k];
        if (type === "checkbox") {
          body += '<label class="job-notify-row"><input type="checkbox" data-ch="' +
            ck + '" data-k="' + k + '"' + (val ? " checked" : "") + '> ' + label + '</label>';
        } else {
          body += '<label>' + label +
            '<input type="text" data-ch="' + ck + '" data-k="' + k +
            '" value="' + String(val || "").replace(/"/g, "&quot;") +
            '" spellcheck="false" placeholder="留空" /></label>';
        }
      }
      wrap.insertAdjacentHTML("beforeend", _notifyCardHtml(NOTIFY_CHANNEL_NAMES[ck] || ck, body));
    }
    let evBody = "";
    for (const [k, label] of NOTIFY_EVENTS) {
      evBody += '<label class="job-notify-row"><input type="checkbox" data-ev="' +
        k + '"' + (evs[k] ? " checked" : "") + '> ' + label + '</label>';
    }
    wrap.insertAdjacentHTML("beforeend", _notifyCardHtml("事件开关", evBody));
    const row = document.createElement("div");
    row.className = "row";
    row.innerHTML = '<button class="btn primary" id="notifySave">保存</button>';
    wrap.appendChild(row);
    const st = document.createElement("div");
    st.className = "status";
    st.id = "notifyStatus";
    wrap.appendChild(st);
    const btn = document.getElementById("notifySave");
    if (btn) btn.onclick = _notifySave;
    _notifyLoaded = true;
  } catch (e) {
    _notifyStatus("✗ 加载失败：" + e.message, "bad");
  }
}

async function _notifySave() {
  const channels = {};
  document.querySelectorAll("#grp-notify input[data-ch]").forEach(i => {
    const ck = i.dataset.ch, k = i.dataset.k;
    if (!channels[ck]) channels[ck] = {};
    if (i.type === "checkbox") channels[ck][k] = i.checked;
    else if (i.value.trim()) channels[ck][k] = i.value.trim();
  });
  for (const ck of Object.keys(channels))
    if (!Object.keys(channels[ck]).length) delete channels[ck];
  // 事件开关全量写回：未勾选的默认开事件（job_done/approval/restart）必须
  // 显式写 false，否则后端沿用默认 true
  const events = {};
  for (const [k] of NOTIFY_EVENTS) events[k] = false;
  document.querySelectorAll("#grp-notify input[data-ev]").forEach(i => {
    if (i.checked) events[i.dataset.ev] = true;
  });
  try {
    const r = await fetch("/api/config", {
      method: "POST",
      headers: { "Content-Type": "application" + "/json" },
      body: JSON.stringify({ notify: { channels, events } }),
    });
    const d = await r.json();
    if (!d.ok) {
      _notifyStatus("✗ 保存失败：" + (d.error || r.status), "bad");
      return;
    }
    _notifyStatus("✓ 已保存到 " + (d.config_path || "config.json") + "，热生效", "ok");
    _notifyLoaded = false;
    loadNotify();
  } catch (e) {
    _notifyStatus("✗ 保存失败：" + e.message, "bad");
  }
}

document.querySelectorAll(".settings-tab").forEach(t => {
  t.addEventListener("click", () => switchSettingsPane(t.dataset.pane));
});
// 合成引擎切换时联动显隐音色选项
{
  const _engSel = document.getElementById("voiceEngine");
  if (_engSel) _engSel.addEventListener("change", _voiceSyncEngineVisibility);
}
// 桌面端在侧栏底部（左下角），窄屏另有左下角圆形浮标
["settingsFab", "settingsFabMobile"].forEach(id => {
  const btn = document.getElementById(id);
  if (btn) btn.addEventListener("click", () => openSettings());
});
document.getElementById("settingsClose").addEventListener("click", closeSettings);
// 语音面板按钮
["voiceSave", "voicePreview"].forEach(id => {
  const b = document.getElementById(id);
  if (b) b.addEventListener("click", id === "voiceSave" ? _voiceSave : _voicePreview);
});
document.getElementById("settingsOverlay").addEventListener("click", (e) => {
  if (e.target.id === "settingsOverlay") closeSettings();  // 只响应遮罩空白处
});
document.addEventListener("keydown", (e) => {
  const ov = document.getElementById("settingsOverlay");
  if (e.key === "Escape" && ov && ov.classList.contains("open")) closeSettings();
});



// ===================== 全局在途会话轮询 =====================
// 每 5 秒查一次 /api/chat/status（不带 session），更新侧栏运行中标记。
// 无在途会话时降频到 15 秒，减少无效请求。
let _runningPollTimer = null;
let _runningPollInterval = 5000;

function _updateRunningDots() {
  // 重渲染侧栏以刷新运行中标记
  try { if (typeof renderTree === "function") renderTree(); } catch (e) { /* ignore */ }
}

async function _pollRunningSessions() {
  try {
    const resp = await fetch("/api/chat/status", { cache: "no-store" });
    const data = await resp.json();
    const sessions = data.active_sessions || [];
    const newSet = new Set(sessions.map(s => s.session_id).filter(Boolean));
    const prev = window._runningSessions || new Set();
    // 只在集合变化时更新，避免无谓重渲染
    if (newSet.size !== prev.size || [...newSet].some(x => !prev.has(x))) {
      window._runningSessions = newSet;
      _updateRunningDots();
    }
    // 动态调频：有在途时 5 秒，无在途时 15 秒
    const newInterval = newSet.size > 0 ? 5000 : 15000;
    if (newInterval !== _runningPollInterval) {
      _runningPollInterval = newInterval;
      if (_runningPollTimer) clearInterval(_runningPollTimer);
      _runningPollTimer = setInterval(_pollRunningSessions, _runningPollInterval);
    }
  } catch (e) {
    // 网络错误时静默，下次重试
  }
}

function _startRunningPoll() {
  if (_runningPollTimer) return;
  window._runningSessions = window._runningSessions || new Set();
  _pollRunningSessions();
  _runningPollTimer = setInterval(_pollRunningSessions, _runningPollInterval);
}

// 页面加载后启动轮询
if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", _startRunningPoll);
} else {
  _startRunningPoll();
}
// ===================== 全局在途会话轮询 END =====================
