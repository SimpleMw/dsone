// ==== app-tasks.js (split from app.js, lines 6344-7800) ====
// ===================== 目录：工作空间权限设置区 =====================
// 对齐 Claude Code：工作空间根 + 子树自动可写，只有工作空间之外的目录才需要
// 显式授权（additionalDirectories）；读写分离、规则优先级与权限模式在全局
// permissions 段。保存时分别写 .dsone/settings.json 与 config.json。
async function loadWorkspaceSettings() {
  const wrap = document.getElementById("grp-ws-settings");
  const hint = document.getElementById("wsSettingsHint");
  if (hint) hint.remove();
  if (!wrap) return;
  if (!currentProject) {
    wrap.appendChild(el("p", "hint", "尚未选择工作空间，无法加载设置"));
    return;
  }
  let settings = {}, perm = {};
  try {
    const [a, b] = await Promise.all([
      fetch("/api/workspace_settings?path=" + encodeURIComponent(currentProject.path))
        .then(r => r.json()),
      fetch("/api/config").then(r => r.json()),
    ]);
    settings = (a && a.settings) || {};
    perm = (b && b.permissions) || {};
  } catch (e) {
    wrap.appendChild(el("p", "hint", "加载失败：" + e.message));
    return;
  }
  wrap.querySelectorAll(".ws-settings-card").forEach((n) => n.remove());

  const card = el("div", "ws-settings-card cfg-card");
  const head = el("div", "tool-cfg-head cfg-card-toggle");
  head.appendChild(el("span", "cfg-card-chev", "▸"));
  head.appendChild(el("span", "tool-cfg-name", "目录权限（工作空间边界）"));
  const status = el("span", "tool-cfg-status");
  const saveBtn = el("button", "btn primary tool-cfg-save", "保存");
  head.appendChild(status);
  head.appendChild(saveBtn);
  card.appendChild(head);

  const body = el("div", "cfg-card-body");
  body.appendChild(el("p", "hint",
    "对齐 Claude Code：当前工作空间及其所有子文件夹自动可写，不需要逐层添加。" +
    "只有工作空间之外的目录才需在下方显式授权，授权父目录即覆盖其所有子目录。" +
    "只读引用（JDK、Maven、命令参数）不再被当成写目标连坐拒绝。"));
  body.appendChild(el("div", "hint", "自动可写：" + (currentProject.path || "当前工作空间")));

  const lines = (v) => (Array.isArray(v) ? v : []).map(String);
  const mkArea = (label, value, rows) => {
    const box = el("div", "perm-field");
    box.appendChild(el("div", "hint", label));
    const ta = document.createElement("textarea");
    ta.className = "tool-param-input tool-param-area";
    ta.rows = rows || 3;
    ta.value = value.join("\n");
    box.appendChild(ta);
    body.appendChild(box);
    return ta;
  };

  const extra = [...new Set([
    ...lines(settings.additionalDirectories), ...lines(settings.allowed_roots),
  ])].filter(Boolean);
  const extraArea = mkArea("额外可写目录（每行一个绝对路径，保存在本工作空间）", extra, 4);

  const modeBox = el("div", "perm-field");
  modeBox.appendChild(el("div", "hint", "权限模式（全局，对应 permissions.defaultMode）"));
  const modeSel = document.createElement("select");
  modeSel.className = "tool-param-input";
  [["acceptEdits", "acceptEdits（推荐）：工作空间内写自动放行，越界先询问"],
   ["manual", "manual：所有写操作都先询问"],
   ["dontAsk", "dontAsk：需要询问的一律直接拒绝"],
   ["bypassPermissions", "bypassPermissions：除 deny 外全部放行（慎用）"]]
    .forEach(([v, label]) => {
      const o = document.createElement("option");
      o.value = v; o.textContent = label;
      modeSel.appendChild(o);
    });
  modeSel.value = perm.defaultMode || "acceptEdits";
  modeBox.appendChild(modeSel);
  body.appendChild(modeBox);

  const fs = perm.filesystem || {};
  const mkSelect = (label, value, options) => {
    const box = el("div", "perm-field");
    box.appendChild(el("div", "hint", label));
    const sel = document.createElement("select");
    sel.className = "tool-param-input";
    options.forEach(([v, text]) => {
      const o = document.createElement("option");
      o.value = v; o.textContent = text;
      sel.appendChild(o);
    });
    sel.value = value || options[0][0];
    box.appendChild(sel);
    body.appendChild(box);
    return sel;
  };
  const secOpts = [
    ["log", "log（推荐）：只记审计日志，不改行为"],
    ["off", "off：不检查"],
    ["ask", "ask：命中时先询问"],
    ["deny", "deny：命中即拒绝"],
  ];
  const readModeSel = mkSelect("工作空间外的读取（filesystem.readMode）",
    fs.readMode || "log", secOpts);
  const opaqueSel = mkSelect(
    "不透明命令：python -c / pip / curl / git 等（opaqueCommands.mode）",
    (perm.opaqueCommands || {}).mode || "log", secOpts);
  const readRootsArea = mkArea("严格读模式额外可读根（readRoots，每行一条）", lines(fs.readRoots), 2);
  const allowArea = mkArea("allow 规则（每行一条，如 Bash(git status:*)）", lines(perm.allow), 2);
  const askArea = mkArea("ask 规则（命中时先询问）", lines(perm.ask), 2);
  const denyArea = mkArea("deny 规则（优先级最高，命中即拒绝）", lines(perm.deny), 2);
  const denyWriteArea = mkArea("禁止写入的路径 / glob（denyWrite）", lines(fs.denyWrite), 2);
  const denyReadArea = mkArea("禁止读取的路径 / glob（denyRead）", lines(fs.denyRead), 2);
  body.appendChild(el("div", "hint",
    "规则优先级：deny > ask > allow。另有不可配置的危险动词硬拒绝（format / diskpart / del /s / icacls 等）作为纵深防御；以上均为应用层预检，不是 OS 级沙箱。配置写入全局 config.json。"));
  card.appendChild(body);

  if (_cfgOpenCards.wssettings.has("main")) card.classList.add("expanded");
  head.addEventListener("click", () => {
    if (card.classList.toggle("expanded")) _cfgOpenCards.wssettings.add("main");
    else _cfgOpenCards.wssettings.delete("main");
  });

  // 保存：工作空间级额外目录 + 全局权限模式/规则，两处都成功才算成功
  saveBtn.addEventListener("click", async (e) => {
    e.stopPropagation();
    saveBtn.disabled = true;
    status.textContent = "保存中…";
    status.className = "tool-cfg-status";
    const vals = (ta) => ta.value.split("\n").map(s => s.trim()).filter(Boolean);
    try {
      const r1 = await fetch("/api/workspace_settings", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          workspace: currentProject.path,
          settings: { additionalDirectories: vals(extraArea) },
        }),
      });
      const d1 = await r1.json().catch(() => ({}));
      if (!r1.ok || d1.ok === false) throw new Error(d1.error || "工作空间设置保存失败");
      const r2 = await fetch("/api/permissions", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ permissions: {
          defaultMode: modeSel.value,
          allow: vals(allowArea), ask: vals(askArea), deny: vals(denyArea),
          filesystem: {
            denyWrite: vals(denyWriteArea), denyRead: vals(denyReadArea),
            readMode: readModeSel.value, readRoots: vals(readRootsArea),
          },
          opaqueCommands: { mode: opaqueSel.value },
        } }),
      });
      const d2 = await r2.json().catch(() => ({}));
      if (!r2.ok || d2.ok === false) throw new Error(d2.error || "权限配置保存失败");
      status.textContent = "✓ 已保存（本工作空间 + 全局权限）";
      status.className = "tool-cfg-status ok";
    } catch (err) {
      status.textContent = "✗ " + err.message;
      status.className = "tool-cfg-status bad";
    } finally {
      saveBtn.disabled = false;
    }
  });

  wrap.appendChild(card);
}

// ===================== 上下文：逐条开关的持久化 =====================
// 例行持久化一律走 merge=true（按 message id 与磁盘去重合并追加）：
// 同会话并行任务各自只追加自己的新消息，不会把并发对方的消息覆盖丢失。
async function persistContext() {
  if (!currentProject) return;
  try {
    await fetch("/api/context", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ workspace: currentProject.path,
        session: currentSession ? currentSession.id : null,
        messages, merge: true }),
    });
  } catch (e) {
    // 落盘失败必须可见：静默吞错时刷新丢回复完全无感知
    console.warn("[persistContext] 上下文落盘失败:", e);
  }
}
// 主动“写入/清空”类操作走覆盖写（merge=false）：用户清空后旧消息不得残留
async function persistContextOverwrite() {
  if (!currentProject) return;
  try {
    await fetch("/api/context", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ workspace: currentProject.path,
        session: currentSession ? currentSession.id : null,
        messages, merge: false }),
    });
  } catch (e) {
    console.warn("[persistContextOverwrite] 上下文落盘失败:", e);
  }
}
// 刷新/关页不在这里补发：后端 turn 与连接解耦（worker 线程 finally 兜底落盘），
// 且 send() 收尾已主动 persistContext（merge=true 按 id 幂等）。旧的 pagehide
// beacon 是死代码——已完成的 acc 在 send() finally 里先被 tasks.delete，进行中的
// 又被守卫跳过；且部分回复反而可能覆盖后端完整回复，故移除。

// “清空上下文”：将全部历史标记为“不带入下次上下文”（保留显示与存档）
async function clearContextFlags() {
  if (!(await uiConfirm("将全部历史对话标记为“不带入下次上下文”（仍保留显示与存档）。继续？"))) return;
  for (const m of messages) {
    if (m.role !== "system") m.include_in_context = false;
  }
  renderMessages(messages);
  // 时间轴清空（renderMessages 内部也会重建，这里显式清一次更稳）
  if (typeof rebuildTurnRail === "function") rebuildTurnRail();
  await persistContextOverwrite();
  toast("已标记全部历史不带入上下文");
}

// “清空”（会话窗清空按钮）：归档当前上下文为 context-history-时间戳，并新建对话
async function clearConversation() {
  if (!(await uiConfirm("将当前对话归档为新文件（context-history-时间戳）并新建对话。继续？"))) return;
  abortActiveStreams();   // 归档即新会话，旧流不得继续写页面或落盘
  if (currentProject) {
    try {
      const data = await (await fetch("/api/context/archive", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ workspace: currentProject.path,
          session: currentSession ? currentSession.id : null }),
      })).json();
      if (data.error) { toast(data.error); return; }
      currentSessionId = data.session_id;
      toast("已归档：" + data.archived_to);
    } catch (e) { toast("归档失败：" + e.message); }
  }
  messages = [{ id: SYSTEM_MSG_ID, role: "system", content: SYSTEM_PROMPT, include_in_context: true }];
  logEl.innerHTML = "";
  typingEl.textContent = "";
  typingEl.title = "";
  // 归档 / 清空会话：空闲时一并清掉上一个会话的命中率与速度，避免残留
  if (tasks.size === 0 && !taskBusy) { lastUsage = null; resetLive(); }
  renderMessages(messages);
}

// ===================== 任务分解执行（拆分成任务执行） =====================
function setTaskStatus(t) {
  const s = document.getElementById("taskStatus");
  if (s) s.textContent = t || "";
}

// ---------- 任务执行状态：两条路径共用的单一数据源 ----------
// Agent 自动拆分（run_tasks → /api/chat）
// 的事件最终都汇入 handleTaskChunk 消费 task_start / task_done / error——
// 用这一份统计派生任务抽屉的状态行，避免两条路径各写一套收尾文案、
// 互相覆盖或漏更新（实测漏更新：agent 路径曾永远停在"执行中…"，
// 模式徽标也被 applyTaskModeUI 覆盖回"待规划"）。
const taskRunStats = { total: 0, done: 0, stopped: 0, failed: 0, truncated: 0 };
const taskRunCounted = new Set();  // 已计入终态的 task_index（error + 兜底 task_done 不重复计）

function resetTaskRunStats(total) {
  taskRunStats.total = total || 0;
  taskRunStats.done = 0; taskRunStats.stopped = 0;
  taskRunStats.failed = 0; taskRunStats.truncated = 0;
  taskRunCounted.clear();
}

// 汇总文案：未完成 → 进度；全部进入终态 → 分类计数
function taskRunSummary(interrupted) {
  const t = taskRunStats;
  if (!t.total) return "";
  const finished = t.done + t.stopped + t.failed;
  if (interrupted && finished < t.total) return "⏸ 已中断（" + finished + "/" + t.total + "）";
  if (finished < t.total) return "执行中…（" + finished + "/" + t.total + "）";
  const parts = [];
  if (t.done) parts.push("✓ " + t.done + " 个完成");
  if (t.truncated) parts.push("⚠ " + t.truncated + " 个截断");
  if (t.stopped) parts.push("⏸ " + t.stopped + " 个停止");
  if (t.failed) parts.push("✗ " + t.failed + " 个失败");
  return parts.join(" · ") || "✓ 全部完成";
}

// task_done / error 收尾时调用：计入终态并刷新状态行（同索引只计一次）
function countTaskFinish(i, kind, truncated) {
  if (i == null || taskRunCounted.has(i)) return;
  taskRunCounted.add(i);
  if (kind === "stopped") taskRunStats.stopped++;
  else if (kind === "failed") taskRunStats.failed++;
  else taskRunStats.done++;
  if (truncated) taskRunStats.truncated++;
  setTaskStatus(taskRunSummary());
  updateSubtaskBar();
}
// 右侧抽屉：显示 / 隐藏 / 切换
function showTaskDrawer() { document.getElementById("taskDrawer").classList.add("open"); }
function hideTaskDrawer() { document.getElementById("taskDrawer").classList.remove("open"); }
function toggleTaskDrawer() { document.getElementById("taskDrawer").classList.toggle("open"); }

// 按开关调整抽屉形态：
//   confirmBefore=true  → 显示勾选/执行操作条（用户先在面板里选任务）
//   confirmBefore=false → 隐藏操作条（全自动，面板仅展示任务链与完成状态）
function applyTaskModeUI() {
  const mode = document.getElementById("taskMode");
  // 具体是串行还是含并行批次，由 renderTaskList 根据 group 分布实时标注
  if (mode) mode.textContent = "待规划";
}

// 渲染任务链：任务卡之间用“↓ 串行”连接器表示依次执行；每张卡右上角为完成状态徽标。
// 构建单个任务节点卡（右上角为完成状态徽标）
function buildTaskCard(t, i) {
  const card = el("div", "task-card nocb");
  const hr = el("div", "task-head-row");
  hr.appendChild(el("span", "task-title", (i + 1) + ". " + (t.title || "")));
  hr.appendChild(el("span", "task-status", "待执行"));
  card.appendChild(hr);
  card.appendChild(el("div", "task-desc", t.instruction || ""));
  return card;
}

// 刷新顶部“执行方式”徽标：有并行批次就显示并行批数量
function updateModeLabel(lanes) {
  const modeEl = document.getElementById("taskMode");
  if (!modeEl) return;
  const pc = lanes.filter(l => l.items.length > 1).length;
  modeEl.textContent = pc ? ("并行批 ×" + pc) : "全串行";
}

// 渲染成流程图：按 group（执行批次）分层，
// 单任务批次 = 串行链（上下箭头相连）；多任务批次 = 并行分支（左右并排，之后汇聚继续）。
function renderTaskList(tasks) {
  const list = document.getElementById("taskList");
  list.innerHTML = "";
  taskCards = {}; // 按“整体任务清单索引”建立映射，供状态更新定位节点

  // 聚成批次（后端已按 group 升序排好，相邻同 group 即同一批）
  const lanes = [];
  tasks.forEach((t, i) => {
    const g = t.group || 1;
    if (!lanes.length || lanes[lanes.length - 1].group !== g) lanes.push({ group: g, items: [] });
    lanes[lanes.length - 1].items.push({ t, i });
  });

  lanes.forEach((lane, li) => {
    if (li > 0) {
      const prevParallel = lanes[li - 1].items.length > 1;
      const arrow = el("div", "flow-arrow");
      arrow.appendChild(el("span", "flow-arrow-icon", "↓"));
      arrow.appendChild(el("span", null, prevParallel ? "汇聚后继续" : "下一步"));
      list.appendChild(arrow);
    }
    const laneEl = el("div", "flow-lane" + (lane.items.length > 1 ? " parallel" : ""));
    const head = el("div", "lane-head");
    head.appendChild(el("span", "lane-idx", "第 " + lane.group + " 批"));
    head.appendChild(el("span", "lane-tag",
      lane.items.length > 1 ? ("并行 ×" + lane.items.length) : "串行"));
    laneEl.appendChild(head);

    const row = el("div", "lane-nodes");
    lane.items.forEach(({ t, i }) => {
      const card = buildTaskCard(t, i);
      row.appendChild(card);
      taskCards[i] = card; // 全自动模式下后端下发整体任务索引，可直接命中节点
    });
    laneEl.appendChild(row);
    list.appendChild(laneEl);
  });

  updateModeLabel(lanes);
}

// 构造一个“并行任务分栏列”：标题 + 状态 + 用户指令 + AI 回答 + 操作（保存 / 带入上下文）。
// opts: { title, status, statusClass, stop }
// 返回 column DOM，并挂 col._body（AI 回答气泡）/ col._status（状态徽标）便于后续更新。
// 整列可折叠：点列头 = 收起/展开（只留一行标题+状态），点「详情」按钮 = 弹层看全文。
function buildTaskCol(instruction, aMsg, opts = {}) {
  const col = el("div", "task-col");
  const head = el("div", "task-col-head");
  // 折叠箭头：整列收起时只剩这一行，箭头指示当前状态
  const caret = el("span", "task-col-caret", "▾");
  caret.setAttribute("aria-hidden", "true");
  head.appendChild(caret);
  head.appendChild(el("span", "task-col-title", opts.title || "任务"));
  const status = el("span", "task-col-status", opts.status || "");
  if (opts.statusClass) status.className = "task-col-status " + opts.statusClass;
  head.appendChild(status);
  // 详情按钮：与「点列头折叠」分开两个手势，避免想看全文时误触折叠
  const detailBtn = el("button", "mini task-col-detail", "详情 ⧉");
  detailBtn.type = "button";
  detailBtn.title = "查看该任务的指令全文与执行结果";
  const openDetail = (e) => {
    if (e) e.stopPropagation();
    openTaskModal({
      title: opts.title || "任务",
      status: (col._status ? col._status.textContent : "") || (opts.status || ""),
      instruction: instruction || "",
      content: (col._body && col._body._msg && col._body._msg.content) || "",
    });
  };
  detailBtn.addEventListener("click", openDetail);
  head.appendChild(detailBtn);
  if (opts.stop) {
    const sb = el("button", "mini stop-task", "⏹ 停止");
    sb.addEventListener("click", opts.stop);
    head.appendChild(sb);
  }
  // 列头可点：折叠/展开整列（指令、结果、操作全部隐藏，只留标题行）
  head.style.cursor = "pointer";
  head.title = "点击折叠 / 展开该任务";
  const setColCollapsed = (collapsed) => {
    col.classList.toggle("col-collapsed", collapsed);
    caret.textContent = collapsed ? "▸" : "▾";
    head.title = collapsed ? "点击展开该任务" : "点击折叠该任务";
  };
  head.addEventListener("click", (e) => {
    if (e.target.closest("button")) return;  // 停止 / 详情按钮不触发折叠
    // 只在用户**手动展开**时记录意图：手动折叠的不干预，任务完成后仍自动收起
    col._userOpened = !col.classList.contains("col-collapsed");
    setColCollapsed(!col.classList.contains("col-collapsed"));
  });
  col.appendChild(head);
  col._setCollapsed = setColCollapsed;
  // 指令默认折叠成一行「📋 指令 · N 字」，全文进弹层；需要时点开看
  if (instruction) {
    const iw = el("details", "task-col-instr-wrap");
    const isum = el("summary", "task-col-instr-sum");
    isum.appendChild(el("span", "task-col-instr-label", "📋 指令 · " + instruction.length + " 字"));
    iw.appendChild(isum);
    iw.appendChild(el("div", "task-col-instr", instruction));
    col.appendChild(iw);
  }
  // 执行结果默认折叠成一条「📄 执行结果 · 展开 ▾」，点开看正文（可再收起）；
  // 执行中（opts.statusClass === "running"）保持展开，实时跟随流式输出。
  const resultWrap = el("details", "task-col-result");
  const rSum = el("summary", "task-col-result-sum");
  const rLabel = el("span", "task-col-result-label", "执行结果");
  const rBtn = el("button", "task-col-result-toggle", "展开 ▾");
  rBtn.type = "button";
  rBtn.addEventListener("click", (e) => {
    e.preventDefault();  // 用 class 控制显隐，不用原生 details 折叠（避免高度跳变）
    const collapsed = resultWrap.classList.toggle("collapsed");
    rBtn.textContent = collapsed ? "展开 ▾" : "收起 ▴";
  });
  rSum.appendChild(rLabel);
  rSum.appendChild(rBtn);
  resultWrap.appendChild(rSum);
  const body = el("div", "bubble task-col-body", "");
  setBubble(body, aMsg.content || "");
  resultWrap.appendChild(body);
  if (opts.statusClass !== "running") resultWrap.classList.add("collapsed");
  col.appendChild(resultWrap);
  const acts = el("div", "actions");
  const saveBtn = el("button", "mini", "⤓ 保存");
  saveBtn.addEventListener("click", () => saveProduct(aMsg.content, "产物_" + tsName() + ".md"));
  acts.appendChild(saveBtn);
  acts.appendChild(includeToggle(aMsg));
  col.appendChild(acts);
  col._body = body; col._status = status;
  col._resultWrap = resultWrap; col._resultLabel = rLabel; col._resultBtn = rBtn;
  return col;
}

// ---------- 会话流里的「子任务明细」区 ----------
// 一个容器包住本次拆分产生的全部分栏块，顶部标题条可整体折叠。
// **默认收起**：执行期间会话流只占一行「⚡ 子任务明细 0/3 · 展开 ▾」，
// 想看每个任务的实时分栏输出再点开（右侧抽屉里的任务链/分栏始终在看）。
// 完成后同样保持收起，避免长会话被历史明细刷屏。
function buildSubtaskHolder(taskCount) {
  const holder = el("div", "tasks-holder collapsed");
  const total = Number(taskCount) || 0;
  const bar = el("div", "tasks-holder-bar");
  bar.appendChild(el("span", "tasks-holder-title", "⚡ 子任务明细"));
  bar.appendChild(el("span", "tasks-holder-count", total ? "0/" + total : ""));
  const btn = el("button", "tasks-holder-toggle", "展开 ▾");
  btn.type = "button";
  bar.appendChild(btn);
  // 整条可点（标题条本身），按钮点击不冒泡即可，避免和内部滚动冲突
  bar.addEventListener("click", () => {
    const collapsed = holder.classList.toggle("collapsed");
    btn.textContent = collapsed ? "展开 ▾" : "收起 ▴";
    holder._userToggled = true;   // 用户开合过，后续不再自动收起
  });
  holder.appendChild(bar);
  return holder;
}

// 整块明细全部进入终态后自动收起：跑完就不再占会话流的高度，
// 标题条上的「N/N」计数仍能看出这批任务的结果。用户手动展开过则不干预。
function collapseSubtaskHolderIfDone() {
  const holder = taskGroupHolder;
  if (!holder) return;
  if (holder._userToggled) return;
  if (holder.dataset.replay === "1") return;   // 回放产物：不自动开合
  const t = taskRunStats;
  if (!t.total || (t.done + t.stopped + t.failed) < t.total) return;
  if (holder.classList.contains("collapsed")) return;   // 已收起，无需重复
  holder.classList.add("collapsed");
  const btn = holder.querySelector(".tasks-holder-toggle");
  if (btn) btn.textContent = "展开 ▾";
}

// 刷新标题条右侧计数（完成 / 停止 / 失败都算进入终态），与抽屉状态行同源
function updateSubtaskBar() {
  const holder = taskGroupHolder;
  if (!holder) return;
  const cnt = holder.querySelector(".tasks-holder-count");
  const bar = holder.querySelector(".tasks-holder-bar");
  if (!cnt || !bar) return;
  const t = taskRunStats;
  const finished = t.done + t.stopped + t.failed;
  cnt.textContent = t.total ? (finished + "/" + t.total) : "";
  bar.classList.toggle("all-done", t.total > 0 && finished >= t.total);
}

// Agent 自动拆分（run_tasks 工具）：模型判断需求可拆成多个子任务后，
// 后端先下发本事件——前端据此在抽屉里画任务链、在会话里准备分栏执行环境，
// 随后的 task_start/delta/task_done 等事件即按 task_index 分栏渲染。
function handleTasksPlan(obj, bubble, acc) {
  const tasks = (obj.tasks || []).map(t => ({
    title: t.title || "任务",
    instruction: t.instruction || "",
    group: (typeof t.group === "number" && t.group > 0) ? t.group : 1,
  }));
  if (!tasks.length) return;
  // 初始化分栏执行环境（Agent 自主判断拆分，无手动触发入口）
  currentExecTasks = tasks;
  taskBubbles = {}; taskAcc = {}; taskGroupBlocks = {}; taskCols = {};
  document.getElementById("taskReq").textContent = obj.prompt || "";
  // 顺序有讲究：先 applyTaskModeUI（含把模式徽标复位），再 renderTaskList——
  // 后者末尾的 updateModeLabel 会用真实的并行/串行批次覆盖徽标。若顺序反了
  // （历史 bug），徽标会永远停在"待规划"。
  applyTaskModeUI(false);
  renderTaskList(tasks);  // 抽屉任务链（Agent 已决定执行全部）
  showTaskDrawer();
  resetTaskRunStats(tasks.length);
  setTaskStatus("Agent 已拆分 " + tasks.length + " 个子任务，执行中…");
  // 子任务执行态归属到发起拆分的会话：会话 A 跑 run_tasks 时会话 B 仍可发送
  setTaskBusy(acc && acc._sessionId !== undefined ? acc._sessionId
    : (currentSession ? currentSession.id : null), true);
  agentSplitReqId = obj.request_id || null;  // 分栏列单任务停止用

  // —— 会话流里的顺序定位（在这一刻一次性定死，后续不再移动）——
  // run_tasks 的 tool_call 事件早于本事件到达，工具卡片已插在父气泡行的 .col 里、
  // 汇总气泡之前。把「过程区」容器插进同一个 .col、紧跟工具卡片之后（bubble 之前），
  // 此后所有分栏块一律 append 进容器（见 handleTaskChunk），阅读顺序恒为：
  //   用户提问 → ⚡ run_tasks 拆分卡片 → ⚡ 子任务明细 → 🤖 汇总答案
  // 旧做法是把容器 append 到 logEl 顶层、再把父行整体挪到它之后 —— 明细区因此
  // 排在 run_tasks 卡片**上方**（用户反馈的顺序问题），已修正。
  const holder = buildSubtaskHolder(tasks.length);
  // 本次拆分调用的序号（后端 tasks_plan 下发）：与落盘消息的 _seq 同源，
  // 刷新回放时据此把明细切块挂回各自轮次位置
  holder.dataset.seq = (typeof obj.seq === "number") ? obj.seq : 0;
  taskGroupHolder = holder;
  const parentRow = bubble && bubble.closest(".msg");
  const col = bubble && bubble.parentElement;
  if (col) {
    col.insertBefore(holder, bubble);
    if (parentRow) parentRow.classList.add("final-answer");
  } else {
    // 兜底：DOM 结构异常时仍退回顶层容器 + 父行置后，保证明细不丢
    logEl.appendChild(holder);
    if (parentRow) {
      parentRow.classList.add("final-answer");
      logEl.appendChild(parentRow);
    }
  }
  scrollToBottom();
}

function handleTaskChunk(obj) {
  // 对话日志：/api/tasks（拆分执行）路径的模型调用同样收入面板
  if (obj.type === "llm_log") { applyLlmLogEntry(obj.entry, obj.task_index); return; }
  if (obj.type === "steering_applied") {
    // orchestrate worker 在轮边界收到同波互发消息：纯 UI 旁路，只在它的
    // 分栏列里留一条提示。绝不弹全局 toast / 清父流 steer 标记 —— 后端
    // 现在给这类事件补了 task_index，才会走到这里而不是主气泡分支。
    const col = taskCols[obj.task_index];
    const host = col && (col._body || col);
    const wmId = String(obj.id || "");
    if (host && wmId
        && !host.querySelector('.trace-worker-msg[data-wm-id="' + wmId + '"]')) {
      const chip = el("div", "trace-worker-msg");
      chip.dataset.wmId = wmId;
      chip.textContent = "📨 " + String(obj.content || "引导消息已生效");
      host.appendChild(chip);
    }
    return;
  }
  // 子任务的停滞 / 续期提醒也是纯 UI 旁路，只在状态区轻提示，不打断分栏渲染
  if (obj.type === "stall_warning" || obj.type === "budget_extended") {
    setTaskStatusSafe(obj.type === "stall_warning"
      ? "⚠ 子任务连续无进展，已提示换策略"
      : "子任务进展正常，自动续期");
    return;
  }
  if (obj.type === "workspace") {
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
  } else if (obj.type === "task_start") {
    const i = obj.index;
    const t = obj.task || {};
    if (obj.tid) {
      orchTidByIndex[i] = obj.tid;  // orchestrate worker：分栏列 ↔ 黑板任务 id
      if (orchPanel) {
        // 统一走 orchSetTask：行已由 orch_wave 建好（dataset.tid 正确），
        // 这里补执行中状态与指令/依赖全文，弹层才不会缺内容。
        const patch = { id: obj.tid, status: "running" };
        if (t.instruction) patch.instruction = t.instruction;
        if (t.depends_on) patch.depends_on = t.depends_on;
        orchSetTask(obj.tid, patch);
      }
    }
    // 分组依据优先级：① 前端本次执行清单 currentExecTasks[i].group（最可靠，客户端自选分组）；
    // ② 后端 task_start 回显的 group；③ 退化为 i+1（每任务独占一块，绝不串块）。
    // 同一 group 的任务分栏并排展示；不同 group 各成一块（按批次先后出现）。
    const _t = currentExecTasks[i];
    const _gv = (_t && _t.group != null) ? _t.group : (t && t.group != null ? t.group : null);
    const g = (typeof _gv === "number" && _gv > 0) ? _gv : (i + 1);
    const card = taskCards[i];
    if (card) {
      card.classList.add("running");
      const st = card.querySelector(".task-status");
      if (st) { st.textContent = "执行中…"; st.className = "task-status running"; }
    }
    // 持久化用的消息仍按“用户指令 + AI 回答”成对写入 messages（保证上下文延续），
    // 但渲染不走单列 .msg，而是按 group 汇总到同一个“分栏对话块”里左右并排（而非上下堆叠）。
    // 消息 id 优先用后端下发的（user_msg_id / msg_id）：后端按同一批 id 落盘，
    // 前端事后 persist 时按 id 合并去重，两边不会重复；子任务痕迹也按 msg_id 回放。
    const uMsg = { id: obj.user_msg_id || newId(), role: "user", content: t.instruction || "", include_in_context: true, _group: g };
    const aMsg = { id: obj.msg_id || newId(), role: "assistant", content: "", include_in_context: true, _group: g, _title: t.title };
    messages.push(uMsg, aMsg);

    // —— 渲染：按 group 归属到同一个分栏块 ——
    let block = taskGroupBlocks[g];
    if (!block) {
      block = el("div", "msg tasks-group");
      block.dataset.group = g;
      block.appendChild(el("div", "avatar", "⚡"));
      const colWrap = el("div", "col");
      colWrap.style.flex = "1";
      const split = el("div", "task-split");
      colWrap.appendChild(split);
      block.appendChild(colWrap);
      // 放进「过程区」容器：它挂在父气泡行的 .col 内、run_tasks 卡片之后、
      // 汇总气泡之前。直接 appendChild 到 logEl 会落到汇总之后（历史倒序 bug）。
      (taskGroupHolder || logEl).appendChild(block);
      taskGroupBlocks[g] = block;
    }
    const split = block.querySelector(".task-split");
    const col = buildTaskCol(t.instruction || "", aMsg, {
      title: t.title || ("任务 " + (i + 1)),
      status: "执行中…", statusClass: "running",
      // 该任务专属的「停止」按钮：只中断这一条任务（并行批次里其余任务不受影响）。
      // 点击调 /api/cancel 带 task_index，后端仅置位该任务的停止信号。
      // request_id 用 tasks_plan 下发的（本次 SSE 连接自己的）：并发多条对话时不会指错。
      stop: () => {
        fetch("/api/cancel", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ request_id: agentSplitReqId || currentReqId, task_index: i }),
        }).then(() => {
          // 该列内的后台化 bash 已被 kill_bash_by_task 杀掉，但不会有 tool_result
          // 收尾，这里兜底把列内仍在运行态的 bash 卡片标成「已停止」
          if (col && col._body) finalizeRunningBashCards(col._body);
        }).catch(() => {});
      },
    });
    split.appendChild(col);
    taskBubbles[i] = col._body; taskAcc[i] = ""; col._body._msg = aMsg;
    taskStopBtns[i] = col.querySelector(".stop-task");
    taskCols[i] = col;
    if (col._resultWrap) {  // 执行中展开结果区，实时跟随流式输出
      col._resultWrap.classList.remove("collapsed");
      col._resultBtn.textContent = "收起 ▴";
      // 整列同样展开（能看到流式输出）。task_start 时 _userOpened 必为空
      // （taskCols 在 handleTasksPlan 里已重置），无需判断手动意图。
      if (col._setCollapsed) col._setCollapsed(false);
    }
    scrollToBottom();
  } else if (obj.type === "delta") {
    const i = obj.task_index;
    taskAcc[i] = (taskAcc[i] || "") + obj.content;
    noteDelta(obj.content);  // 子任务输出同样计入实时速度
    const b = taskBubbles[i];
    if (b) { setBubble(b, taskAcc[i]); if (b._msg) b._msg.content = taskAcc[i]; }
    scrollToBottom();
  } else if (obj.type === "delta_retract") {
    // 子任务流式期间误按"答案"推送的文本（本轮实际发起了工具调用）：
    // 从该分栏列的答案区撤回到列内思考块的「计划」段
    const i = obj.task_index;
    const c = obj.content || "";
    const cur = taskAcc[i] || "";
    if (c && cur.endsWith(c)) {
      taskAcc[i] = cur.slice(0, cur.length - c.length);
      const b = taskBubbles[i];
      if (b) { setBubble(b, taskAcc[i]); if (b._msg) b._msg.content = taskAcc[i]; }
    }
    if (c) {
      const col = taskCols[i];
      if (col) {
        const r = normalizeRound(obj.round);
        if (obj.unfinished) {
          // 同上：半成品原文进折叠思考块，不进默认展开的计划卡片
          col._roundReasoning = col._roundReasoning || {};
          col._roundReasoning[r] = (col._roundReasoning[r] || "") + c;
          updateReasoningBoxIn(col, col._roundReasoning[r], r,
            col._roundPlan && col._roundPlan[r]);
        } else {
          col._roundPlan = col._roundPlan || {};
          col._roundPlan[r] = (col._roundPlan[r] || "") + c;
          updateReasoningBoxIn(col,
            (col._roundReasoning && col._roundReasoning[r]) || "", r, col._roundPlan[r]);
        }
      }
    }
    scrollToBottom();
  } else if (obj.type === "task_done") {
    const i = obj.index;
    const b = taskBubbles[i];
    // orchestrate worker：把终态同步回黑板面板（run_tasks 无 tid，此分支为 no-op）
    // worker 可能是 done / unfinished（半成品）/ error / aborted，一律按
    // 服务端真实 status 渲染，旧实现无条件标 done 会谎报完成。
    const finalStatus = obj.status || (obj.stopped === true ? "aborted" : "done");
    const abnormal = finalStatus === "error" || finalStatus === "unfinished";
    const stopped = obj.stopped === true || finalStatus === "aborted";
    {
      const _tid = obj.tid || orchTidByIndex[i];
      if (_tid) orchSetTask(_tid, {
        status: finalStatus,
        result: (b && b._msg && b._msg.content) || obj.content || "",
        error: obj.error || "",
      });
    }
    if (b && b._msg) { b._msg.content = obj.content || taskAcc[i] || ""; setBubble(b, b._msg.content); }
    const colR = taskCols[i];
    if (colR && colR._resultLabel) {
      const txt = (b && b._msg && b._msg.content) || "";
      colR._resultLabel.textContent = "📄 执行结果 · " + txt.length + " 字";
    }
    const card = taskCards[i];
    if (card) {
      card.classList.remove("running");
      card.classList.add(stopped ? "stopped" : abnormal ? "failed" : "done");
      const st = card.querySelector(".task-status");
      if (st) {
        st.textContent = stopped ? "⏸ 已停止"
          : abnormal ? (ORCH_STATUS_LABEL[finalStatus] || "✗ 失败") : "✓ 完成";
        st.className = "task-status " + (stopped ? "stopped" : abnormal ? "failed" : "done");
      }
    }
    // 同步更新分栏列状态
    const col = taskCols[i];
    if (col) {
      const truncated = obj.truncated === true;
      col.classList.remove("running");
      col.classList.add(stopped ? "stopped" : abnormal ? "failed" : truncated ? "truncated" : "done");
      // 这里不看 agent_end.detail：task_done 上没有该字段，worker 空收尾时
      // 服务端已把 status 映射成 unfinished，上面的 abnormal 分支就能标出来。
      const label = stopped ? "⏸ 已停止"
        : abnormal ? (ORCH_STATUS_LABEL[finalStatus] || "✗ 失败")
        : truncated ? "⚠️ 已截断" : "✓ 完成";
      const cls = stopped ? "stopped" : abnormal ? "failed" : truncated ? "truncated" : "done";
      if (col._status) { col._status.textContent = label; col._status.className = "task-col-status " + cls; }
      if (col._resultWrap) {  // 完成后默认收起结果，标题条显示字数
        const txt = (b && b._msg && b._msg.content) || "";
        if (col._resultLabel) col._resultLabel.textContent =
          "📄 执行结果 · " + txt.length + " 字";
        col._resultWrap.classList.add("collapsed");
        if (col._resultBtn) col._resultBtn.textContent = "展开 ▾";
      }
      // 跑完自动收起整列：会话流只留一行「标题 + ✓ 完成」，长会话不被刷屏。
      // 用户手动展开过（_userOpened）则保持他的选择。
      if (col._setCollapsed && !col._userOpened) col._setCollapsed(true);
      // 被 max_tokens 截断：给列内加一条可见提示，避免用户误以为输出完整。
      // 服务端默认不做自动续写，由用户发送「继续」显式接续。
      if (truncated && !col.querySelector(".task-trunc-note")) {
        const note = el("div", "task-trunc-note",
          "⚠️ 回答达到单次生成长度上限，内容可能不完整。发送“继续”可接续，或在「采样参数」调大正文预算 后重试。");
        col.appendChild(note);
      }
    }
    // 该任务完成后移除其专属停止按钮（并行批次里其余任务仍可单独停）
    if (taskStopBtns[i]) { taskStopBtns[i].remove(); delete taskStopBtns[i]; }
    // 状态行统计（两条路径共用）：完成 / 停止 / 失败 / 截断分类计数
    countTaskFinish(i, stopped ? "stopped" : abnormal ? "failed" : "done",
                    obj.truncated === true);
    collapseSubtaskHolderIfDone();   // 全部跑完 → 整块明细自动收起
  } else if (obj.type === "task_continue") {
    // 默认关闭自动续写，正常不会收到；仅服务端把 TASK_MAX_CONTINUE 改回 >0 时生效。
    // 列状态改为“续写中”，让用户知道还在继续
    const col = taskCols[obj.task_index];
    if (col && col._status) {
      col.classList.remove("done", "truncated"); col.classList.add("running");
      col._status.textContent = "续写中…（第 " + (obj.round || 1) + " 轮）";
      col._status.className = "task-col-status running";
    }
  } else if (obj.type === "agent_continue") {
    // 子任务内部（agent loop）最终答案被截断后的自动续写：与 task_continue 同效
    const col = taskCols[obj.task_index];
    if (col && col._status) {
      col.classList.remove("done", "truncated"); col.classList.add("running");
      col._status.textContent = "续写中…（第 " + (obj.round || 1) + " 轮）";
      col._status.className = "task-col-status running";
    }
  } else if (obj.type === "reasoning") {
    // 子任务的内部思考：折叠块展示在该分栏列内（与父任务气泡相互独立）
    noteDelta(obj.content);  // 子任务思考同样计入实时速度
    const col = taskCols[obj.task_index];
    if (col) {
      const r = normalizeRound(obj.round);
      col._roundReasoning = col._roundReasoning || {};
      col._roundReasoning[r] = (col._roundReasoning[r] || "") + (obj.content || "");
      updateReasoningBoxIn(col, col._roundReasoning[r], r,
        col._roundPlan && col._roundPlan[r]);
    }
  } else if (obj.type === "tool_call") {
    // 子任务内部的工具调用（如子任务自己跑 run_bash）：卡片渲染在分栏列内
    addToolCallCardIn(taskCols[obj.task_index], obj);
  } else if (obj.type === "tool_progress") {
    updateToolProgressIn(taskCols[obj.task_index], obj);
  } else if (obj.type === "approval_required") {
    showApprovalIn(taskCols[obj.task_index], obj);
  } else if (obj.type === "approval_resolved") {
    resolveApprovalIn(taskCols[obj.task_index], obj);
  } else if (obj.type === "tool_result") {
    updateToolCallCardIn(taskCols[obj.task_index], obj);
  } else if (obj.type === "file_diff") {
    // 子任务内的文件改动：带 task_index，渲染进对应分栏列
    addDiffCardIn(taskCols[obj.task_index], obj);
  } else if (obj.type === "context") {
    updateCtxBadge(obj);
    const col = taskCols[obj.task_index];
    if (col) renderContextChips(col, obj);
  } else if (obj.type === "usage") {
    lastUsage = Object.assign({}, obj.usage || {});
    if (live) live.hitReady = true;
    renderLiveStatus();
  } else if (obj.type === "error") {
    typingEl.textContent = "⚠️ 出错"; setTaskStatus("⚠️ " + obj.message);
    toast("执行出错：" + obj.message);
    // 仅标记仍处于“执行中”的任务卡为失败；若带了 task_index 则只标那一条，
    // 避免并行批次里正常的任务被误伤。
    const list = obj.task_index != null ? [taskCards[obj.task_index]] : Object.values(taskCards);
    list.forEach(c => {
      if (!c || !c.classList.contains("running")) return;
      c.classList.remove("running"); c.classList.add("failed");
      const st = c.querySelector(".task-status");
      if (st) { st.textContent = "⚠️ 失败"; st.className = "task-status failed"; }
    });
    // 同步标记分栏列（仅标仍处于“执行中”的，避免误伤并行批次里正常的任务）
    const cols = obj.task_index != null ? [taskCols[obj.task_index]] : Object.values(taskCols);
    cols.forEach(col => {
      if (!col || !col.classList.contains("running")) return;
      col.classList.remove("running"); col.classList.add("failed");
      if (col._status) { col._status.textContent = "⚠️ 失败"; col._status.className = "task-col-status failed"; }
    });
    // 状态行统计：带 task_index 的错误只计这一条（未计过才计；
    // agent 路径随后兜底补发的 task_done 不会重复计数）
    if (obj.task_index != null) countTaskFinish(obj.task_index, "failed", false);
  }
  // type === "done" 由 finally 统一收尾
}

// ===================== 对话日志面板（查看实际与大模型的交互） =====================
// 数据来源：
//   1) SSE 实时事件 {"type":"llm_log","entry":{...}}（对话进行中，随流推送）；
//   2) GET /api/llm_log（打开面板 / 点「刷新」时从服务端内存拉取，刷新页面后可回看）。
// 仅存内存、不持久化。展示规则：最新请求在最上方；请求内按执行顺序
// （第 1 轮 → 第 N 轮）画时间轴，🔁 = 本轮发起工具调用、带着结果进入下一轮。
const llmLog = {
  groups: new Map(),      // requestKey -> 请求组 {at, model, mode, prompt, status, context, rounds}
  openCards: new Set(),   // 展开着的请求卡 key（重渲染后保持展开/收起）
  openRounds: new Set(),  // 展开着的轮次 id（重渲染后保持展开/收起）
  builtRounds: new Set(), // 已惰性构建过内容的轮次 id（重渲染时按最新数据重建）
  max: 300,               // 服务端环形缓冲上限（GET /api/llm_log 返回）
  loaded: false,
};
let llmLogSuppress = false;   // 批量加载快照时暂停逐条重渲染
const LOG_PRE_MAX = 2400;     // 单个文本块默认展示长度，超出折叠 + “展开全文”
const LOG_GROUPS_RENDER = 40; // 单次渲染的请求组上限，更早的折叠为一行提示

function llmGroup(key) {
  let g = llmLog.groups.get(key);
  if (!g) {
    g = { key: key, at: "", model: "", mode: "", prompt: "", status: "running",
          context: null, tools: [], temperature: null, max_tokens: null,
          rounds: [], roundById: new Map() };
    llmLog.groups.set(key, g);
  }
  return g;
}

function llmRoundOf(g, entry, taskIndex) {
  // 优先按 round_id 精确匹配；失败按“轮次号 + 任务号”找；再失败落到最后一轮兜底
  let r = entry.round_id ? g.roundById.get(entry.round_id) : null;
  if (!r && entry.round != null) {
    for (let i = g.rounds.length - 1; i >= 0; i--) {
      const x = g.rounds[i];
      if (x.round === entry.round
          && (x.taskIndex == null || x.taskIndex === taskIndex)) { r = x; break; }
    }
  }
  if (!r) r = g.rounds[g.rounds.length - 1] || null;
  if (!r) {
    r = { id: "stub-" + (g.rounds.length + 1), round: entry.round || 1, taskIndex: taskIndex,
          model: entry.model || g.model, params: {}, messages: [], response: null,
          tools: [], at: entry.at || "", status: "running" };
    g.rounds.push(r);
    g.roundById.set(r.id, r);
  }
  return r;
}

function applyLlmLogEntry(entry, taskIndex) {
  if (!entry || !entry.kind) return;
  const ti = (taskIndex != null) ? taskIndex : entry.task_index;
  if (entry.kind === "request") {
    const g = llmGroup(entry.request_id || entry.id);
    g.at = entry.at || g.at;
    if (entry.model) g.model = entry.model;
    if (entry.mode) g.mode = entry.mode;
    if (entry.prompt) g.prompt = entry.prompt;
    if (entry.tools) g.tools = entry.tools;
    if (entry.temperature != null) g.temperature = entry.temperature;
    if (entry.max_tokens != null) g.max_tokens = entry.max_tokens;
    if (entry.cache_profile) g.cacheProfile = entry.cache_profile;
    if (entry.identity) g.identity = entry.identity;
    if (entry.strategy) g.strategyChosen = entry.strategy;
    if (entry.strategy_reason) g.strategyReason = entry.strategy_reason;
    g.status = "running";
  } else if (entry.kind === "llm_call") {
    const g = llmGroup(entry.request_id || entry.id);
    const r = { id: entry.id, round: entry.round || 1, taskIndex: ti,
                model: entry.model || g.model, params: entry.params || {},
                messages: entry.messages || [], response: null, tools: [],
                at: entry.at || "", status: "running" };
    g.rounds.push(r);
    g.roundById.set(entry.id, r);
    g.status = "running";
    // 实时对话中自动展开“正在跑”的最新一轮，便于直接看循环；用户收起后不打扰
    if (!llmLogSuppress) llmLog.openRounds.add(r.id);
  } else if (entry.kind === "llm_response") {
    const g = llmGroup(entry.request_id || entry.id);
    const r = llmRoundOf(g, entry, ti);
    r.response = { content: entry.content || "", tool_calls: entry.tool_calls || [],
                   finish_reason: entry.finish_reason || "",
                   duration_ms: entry.duration_ms || 0, error: entry.error || "",
                   note: (entry.extra && entry.extra.note) || "",
                   cache: entry.cache || (entry.extra && entry.extra.cache) || null };
    r.status = entry.error ? "failed" : "done";
  } else if (entry.kind === "tool_exec") {
    const g = llmGroup(entry.request_id || entry.id);
    const r = llmRoundOf(g, entry, ti);
    let t = null;
    for (const x of r.tools) { if (x.call_id === entry.call_id) { t = x; break; } }
    if (!t) { t = { call_id: entry.call_id }; r.tools.push(t); }
    Object.assign(t, entry);  // running → done/failed 都是整条覆盖，字段最全
  } else if (entry.kind === "context") {
    llmGroup(entry.request_id || entry.id).context = entry.info || null;
  } else if (entry.kind === "agent_end") {
    const g = llmGroup(entry.request_id || entry.id);
    g.status = entry.reason || "completed";
    // detail 是 reason=completed 的细分（answer / answer_empty / model_error），
    // 旧会话没有这个字段，渲染时按空处理即可
    g.detail = entry.detail || "";
  }
  if (!llmLogSuppress && logDrawerOpen()) renderLlmLog();
}

// ---------- 日志面板：渲染 ----------
function logDrawerOpen() {
  const d = document.getElementById("logDrawer");
  return !!(d && d.classList.contains("open"));
}

function fmtLogTime(at) {
  if (!at) return "";
  const s = String(at);
  return s.length >= 19 ? s.slice(5, 19).replace("T", " ") : s;
}
function fmtDur(ms) {
  ms = Number(ms) || 0;
  return ms >= 1000 ? (ms / 1000).toFixed(1) + "s" : ms + "ms";
}
function fmtChars(n) {
  n = Number(n) || 0;
  if (n >= 10000) return (n / 1000).toFixed(0) + "k";
  if (n >= 1000) return (n / 1000).toFixed(1) + "k";
  return String(n);
}
function logModeLabel(m) {
  if (m === "agent") return "Agent 工具循环";
  if (m === "tasks") return "任务拆分执行";
  if (m === "plan") return "任务规划";
  return "普通对话";
}
// detail：reason=completed 的细分。answer_empty / model_error 虽然 reason 是
// completed，但并没有真给出答案，必须标出来，否则日志面板会谎报完成。
function logStatusLabel(s, detail) {
  if (s === "running") return "执行中…";
  if (s === "completed") {
    if (detail === "answer_empty") return "⚠️ 空收尾";
    if (detail === "model_error") return "✗ 模型出错";
    return "✓ 完成";
  }
  if (s === "max_rounds") return "⚠ 轮数上限";
  if (s === "stopped") return "⏸ 已停止";
  return s || "…";
}
function logStatusClass(s, detail) {
  if (s === "completed") return detail === "answer_empty" || detail === "model_error" ? "warn" : "ok";
  if (s === "max_rounds" || s === "stopped") return "warn";
  return "";
}
function fmtCtxInfo(c) {
  if (!c) return "";
  const parts = ["上下文：" +
    + (c.strategy || "truncate")];
  if (c.original_total != null && c.managed_total != null) {
    parts.push("原始 " + c.original_total + " 条 → 实际发出 " + c.managed_total + " 条");
  }
  if (c.excluded) parts.push("排除 " + c.excluded + " 条（未勾选带入上下文）");
  if (c.dropped_turns) parts.push("丢弃中间 " + c.dropped_turns + " 条");
  if (c.summarized) parts.push("摘要分叉 " + (c.compressed_turns || 0) + " 条");
  if (c.frozen && !c.summarized) parts.push("复用冻结摘要");
  if (c.fallback) parts.push("摘要失败，回退裁剪");
  if (c.guard) parts.push("⚠ 窗口保护强制裁剪");
  if (c.managed_tokens != null) parts.push("约 " + c.managed_tokens + " tokens");
  return parts.join(" · ");
}

// 可折叠长文本块：超出 LOG_PRE_MAX 只展示开头，“展开全文”后替换为完整内容
function logPreBox(text, max) {
  const t = text == null ? "" : String(text);
  const box = el("div", "log-pre-box");
  const pre = el("pre", "log-pre");
  const short = t.length > max;
  const shortText = short ? (t.slice(0, max) + "\n…[已折叠，共 " + t.length + " 字符]") : t;
  pre.textContent = shortText;
  box.appendChild(pre);
  if (short) {
    const btn = el("button", "mini", "展开全文");
    btn.addEventListener("click", () => {
      const expand = btn.textContent === "展开全文";
      btn.textContent = expand ? "收起" : "展开全文";
      pre.textContent = expand ? t : shortText;
    });
    box.appendChild(btn);
  }
  return box;
}

// 📤 发给模型的消息列表（每条默认收起：角色徽标 + 字数 + 预览，点开看全文）
// system 提示词 / 历史 user / assistant 往往很长，平铺会把轮次详情撑爆；
// 收起后先看结构（几条、各多少字、开头是什么），需要哪条点哪条。
function renderLogMessages(messages) {
  const wrap = el("div", "log-msgs");
  (messages || []).forEach((m) => {
    const content = m.content == null ? "" : String(m.content);
    const d = el("details", "log-msg");
    const head = el("summary", "log-msg-head");
    head.appendChild(el("span", "log-role role-" + (m.role || "?"), m.role || "?"));
    head.appendChild(el("span", "log-msg-len", content.length + " 字"));
    if (m.tool_calls && m.tool_calls.length) {
      head.appendChild(el("span", "log-chip warn", "🔧 tool_calls ×" + m.tool_calls.length));
    }
    head.appendChild(el("span", "log-msg-preview",
      content.slice(0, 90).replace(/\s+/g, " ") || "(空)"));
    d.appendChild(head);
    const body = el("div", "log-msg-body");
    if (m.tool_calls && m.tool_calls.length) {
      const tc = el("div", "log-msg-tc");
      tc.textContent = m.tool_calls.map((t) =>
        "🔧 " + ((t.function && t.function.name) || "?") + "  " + ((t.function && t.function.arguments) || "")
      ).join("\n");
      body.appendChild(tc);
    }
    body.appendChild(logPreBox(content, LOG_PRE_MAX));
    d.appendChild(body);
    wrap.appendChild(d);
  });
  return wrap;
}

// 🔧 工具执行块（默认收起：summary 上有名称 + 状态/耗时/exit 徽标，
// 点开才看命令与输出；running → done/failed 整条更新）
function renderLogTool(t) {
  const box = el("details", "log-tool" + (t.status === "failed" ? " failed" : ""));
  const head = el("summary", "log-tool-head");
  head.appendChild(el("span", "log-tool-name", "🔧 " + (t.name || "tool")));
  const st = t.status === "running" ? "执行中…" : (t.ok ? "✓ 成功" : "✗ 失败");
  head.appendChild(el("span", "log-chip " + (t.status === "running" ? "" : (t.ok ? "ok" : "bad")), st));
  if (t.status !== "running" && t.duration_ms != null) head.appendChild(el("span", "log-chip", fmtDur(t.duration_ms)));
  if (t.exit_code != null) head.appendChild(el("span", "log-chip", "exit " + t.exit_code));
  if (t.truncated) head.appendChild(el("span", "log-chip warn", "输出已截断"));
  box.appendChild(head);
  if (t.command) box.appendChild(logPreBox("$ " + t.command, LOG_PRE_MAX));
  if (t.stdout) box.appendChild(logPreBox(t.stdout, LOG_PRE_MAX));
  if (t.stderr) {
    const e = logPreBox(t.stderr, LOG_PRE_MAX);
    const p = e.querySelector(".log-pre");
    if (p) p.style.color = "var(--err)";
    box.appendChild(e);
  }
  if (!t.command && !t.stdout && !t.stderr && t.result) {
    box.appendChild(logPreBox(JSON.stringify(t.result, null, 2), LOG_PRE_MAX));
  }
  return box;
}

// 轮次内容惰性构建：details 展开时才生成（messages 可能很大，全部预渲染会卡）
// 轮次内的三大区块（📋 上下文 / 📤 发给模型 / 📥 模型返回）均为默认收起的
// <details>：展开轮次先看结构概览，需要哪块点哪块；工具执行块保持可见——
// 命令与输出是循环里最关键的现场信息。
function materializeRoundBody(d, r, g) {
  const old = d.querySelector(".log-round-body");
  if (old) old.remove();
  const body = el("div", "log-round-body");
  // 📋 上下文（请求级信息：这一轮实际发出的 messages 是上下文策略处理后的结果，
  // 处理掉哪些 / 摘要替换情况在这里看；每轮详情都放一份，打开任一轮都能看到）
  if (g && g.context) {
    const sec0 = el("details", "log-sec");
    sec0.appendChild(el("summary", "log-sec-title", "📋 上下文（实际发出 " +
      ((g.context.managed_total != null) ? g.context.managed_total + " 条" : "?") + "）"));
    sec0.appendChild(logPreBox(fmtCtxInfo(g.context), LOG_PRE_MAX));
    const prof = (g.context && g.context.profile) || g.cacheProfile || {};
    if (prof.backend || g.identity) {
      const meta = [
        "后端档案：" + (prof.label || prof.backend || "unknown")
          + " · " + (prof.match_mode || "?") + " · "
          + (prof.max_context ? prof.max_context + " token" : "窗口未知"),
        "计算身份指纹：" + (g.identity || g.context.identity || "—"),
        "策略选择理由：" + (g.context.strategy_reason || "—"),
      ];
      sec0.appendChild(logPreBox(meta.join("\n"), LOG_PRE_MAX));
    }
    const raw = el("details", "log-raw");
    raw.appendChild(el("summary", null, "原始 context 信息（JSON）"));
    raw.appendChild(logPreBox(JSON.stringify(g.context, null, 2), LOG_PRE_MAX));
    sec0.appendChild(raw);
    body.appendChild(sec0);
  }
  const p = r.params || {};
  // 📤 发给模型（默认收起）
  const sec1 = el("details", "log-sec");
  const title1 = "📤 发给模型（" + (r.messages || []).length + " 条消息"
    + (p.temperature != null ? " · temperature=" + p.temperature : "")
    + (p.max_tokens != null ? " · max_tokens=" + p.max_tokens : "")
    + (p.reasoning_budget != null ? " · 思考预算=" + p.reasoning_budget : "")
    + ((p.tools && p.tools.length) ? " · tools=[" + p.tools.join(", ") + "]" : "")
    + (p.note ? " · " + p.note : "") + "）";
  sec1.appendChild(el("summary", "log-sec-title", title1));
  sec1.appendChild(renderLogMessages(r.messages));
  body.appendChild(sec1);
  // 📥 模型返回（默认收起）
  if (r.response) {
    const resp = r.response;
    const sec2 = el("details", "log-sec");
    const c = resp.cache;
    const cacheTxt = (c && typeof c.hit_ratio === "number")
      ? " · 缓存命中 " + Math.round(c.hit_ratio * 100) + "% (" +
        c.hit_tokens + "/" + (c.hit_tokens + c.miss_tokens) + " tokens)" : "";
    const title2 = "📥 模型返回（" + fmtDur(resp.duration_ms)
      + (resp.finish_reason ? " · finish_reason=" + resp.finish_reason : "")
      + cacheTxt
      + (resp.error ? " · ⚠️ 出错" : "") + (resp.note ? " · " + resp.note : "") + "）";
    sec2.appendChild(el("summary", "log-sec-title", title2));
    if (resp.error) {
      const e = el("pre", "log-pre");
      e.style.color = "var(--err)";
      e.textContent = resp.error;
      sec2.appendChild(e);
    }
    if (resp.content) sec2.appendChild(logPreBox(resp.content, LOG_PRE_MAX));
    (resp.tool_calls || []).forEach((tc) => {
      const line = el("div", "log-msg-tc");
      line.textContent = "🔧 " + (tc.name || "?") + "  " + (tc.arguments || "");
      sec2.appendChild(line);
    });
    body.appendChild(sec2);
  }
  // 🔧 工具执行
  (r.tools || []).forEach((t) => body.appendChild(renderLogTool(t)));
  d.appendChild(body);
}

function renderLlmRound(g, r, idx) {
  const d = el("details", "log-round " + (r.status || "running"));
  d.dataset.id = r.id;
  d.open = llmLog.openRounds.has(r.id);
  const sum = el("summary");
  sum.appendChild(el("span", "log-round-no",
    r.round === 0 ? "辅助调用" : ("第 " + (r.round || (idx + 1)) + " 轮")));
  if (r.taskIndex != null) sum.appendChild(el("span", "log-chip mode-tasks", "子任务 #" + (r.taskIndex + 1)));
  const chars = (r.messages || []).reduce(
    (s, m) => s + String((m && m.content) || "").length, 0);
  sum.appendChild(el("span", "log-chip", "📤 " + (r.messages || []).length + " 条 · " + fmtChars(chars) + " 字"));
  if (r.params && r.params.note) sum.appendChild(el("span", "log-chip", r.params.note));
  const resp = r.response;
  if (!resp) {
    sum.appendChild(el("span", "log-chip", "📥 等待返回…"));
  } else if (resp.error) {
    sum.appendChild(el("span", "log-chip bad", "📥 ⚠️ 出错"));
  } else {
    const tcN = (resp.tool_calls || []).length;
    if (tcN) sum.appendChild(el("span", "log-chip", "📥 tool_calls ×" + tcN + " · " + fmtDur(resp.duration_ms)));
    else sum.appendChild(el("span", "log-chip ok", "📥 最终答案 · " + fmtDur(resp.duration_ms)));
    if (resp.finish_reason === "length") sum.appendChild(el("span", "log-chip warn", "⚠ 生成长度截断"));
  }
  // 🔁 循环标记：本轮发起了工具调用 → 结果会进上下文，继续下一轮
  if (resp && !resp.error && (resp.tool_calls || []).length) {
    sum.appendChild(el("span", "log-chip loop", "🔁 循环"));
  }
  d.appendChild(sum);
  d.addEventListener("toggle", () => {
    if (d.open) {
      llmLog.openRounds.add(r.id);
      if (!llmLog.builtRounds.has(r.id)) {
        materializeRoundBody(d, r, g);
        llmLog.builtRounds.add(r.id);
      }
    } else {
      llmLog.openRounds.delete(r.id);
    }
  });
  if (d.open) {
    materializeRoundBody(d, r, g);   // 已构建过的也重建：响应/工具结果可能已更新
    llmLog.builtRounds.add(r.id);
  }
  return d;
}

function renderLlmGroup(g) {
  // 请求卡是最外层容器：默认收起只露摘要行（时间/模式/模型/轮数/状态）；
  // 执行中的请求自动展开，便于实时看循环；结束后回到默认收起；
  // 用户手动展开/收起记入 openCards，重渲染与刷新后保持
  const card = el("details", "log-req" + (g.status === "running" ? " running" : ""));
  card.dataset.id = g.key;
  card.open = g.status === "running" || llmLog.openCards.has(g.key);
  const head = el("summary", "log-req-head");
  head.appendChild(el("span", "log-time", fmtLogTime(g.at)));
  head.appendChild(el("span", "log-chip mode-" + (g.mode || "chat"), logModeLabel(g.mode)));
  if (g.model) head.appendChild(el("span", "log-chip", g.model));
  if (g.cacheProfile && g.cacheProfile.backend) {
    head.appendChild(el("span", "log-chip", "缓存=" + g.cacheProfile.backend));
  }
  head.appendChild(el("span", "log-chip", g.rounds.length + " 轮"));
  if (g.tools && g.tools.length) {
    head.appendChild(el("span", "log-chip", "tools=[" + g.tools.join(", ") + "]"));
  }
  head.appendChild(el("span", "log-chip " + logStatusClass(g.status, g.detail),
                       logStatusLabel(g.status, g.detail)));
  card.appendChild(head);
  const params = [];
  if (g.temperature != null) params.push("temperature=" + g.temperature);
  if (g.max_tokens != null) params.push("max_tokens=" + g.max_tokens);
  if (g.reasoning_budget != null) params.push("思考预算=" + g.reasoning_budget);
  if (params.length) card.appendChild(el("div", "log-req-params", params.join(" · ")));
  if (g.prompt) {
    const p = el("div", "log-req-prompt");
    p.textContent = "用户需求：" + g.prompt;
    card.appendChild(p);
  }
  if (g.context) card.appendChild(el("div", "log-req-ctx", fmtCtxInfo(g.context)));
  const tl = el("div", "log-timeline");
  g.rounds.forEach((r, i) => tl.appendChild(renderLlmRound(g, r, i)));
  card.appendChild(tl);
  card.addEventListener("toggle", () => {
    if (card.open) llmLog.openCards.add(g.key);
    else llmLog.openCards.delete(g.key);
  });
  return card;
}

function renderLlmLog() {
  const list = document.getElementById("logList");
  if (!list) return;
  const keepScroll = list.scrollTop;
  list.textContent = "";
  const groups = [...llmLog.groups.values()]
    .sort((a, b) => String(b.at || "").localeCompare(String(a.at || "")));
  const countEl = document.getElementById("logCount");
  if (countEl) countEl.textContent = groups.length + " 次请求";
  if (!groups.length) {
    list.appendChild(el("p", "hint",
      "暂无日志。发送一条对话后，这里会显示实际发给大模型的内容、模型返回与工具调用（含循环轮次）。"));
    return;
  }
  let shown = 0;
  for (const g of groups) {
    if (shown >= LOG_GROUPS_RENDER) {
      list.appendChild(el("div", "log-empty",
        "……还有 " + (groups.length - shown) + " 次更早的请求未展示（服务端内存缓冲上限 "
        + llmLog.max + " 条，点「刷新」可重新加载）"));
      break;
    }
    list.appendChild(renderLlmGroup(g));
    shown++;
  }
  list.scrollTop = keepScroll;
}

// ---------- 日志面板：拉取 / 清空 / 开关 ----------
async function loadLlmLog() {
  llmLogSuppress = true;
  try {
    const data = await (await fetch("/api/llm_log?limit=500")).json();
    llmLog.max = data.max || 300;
    llmLog.groups.clear();
    llmLog.builtRounds.clear();
    // 快照是“新的在前”，倒序应用成“旧的先建组”，保证组内时间轴顺序正确
    (data.entries || []).slice().reverse().forEach((e) => applyLlmLogEntry(e));
    llmLog.loaded = true;
  } catch (e) {
    toast("日志拉取失败：" + e.message);
  } finally {
    llmLogSuppress = false;
  }
  renderLlmLog();
}

async function clearLlmLog() {
  llmLog.groups.clear();
  llmLog.openCards.clear();
  llmLog.openRounds.clear();
  llmLog.builtRounds.clear();
  renderLlmLog();
  try {
    await fetch("/api/llm_log/clear", { method: "POST" });
  } catch (e) { /* 服务端不在也无所谓，前端已清 */ }
}

function showLogDrawer() {
  document.getElementById("logDrawer").classList.add("open");
  if (!llmLog.loaded) loadLlmLog();
  else renderLlmLog();
}
function hideLogDrawer() { document.getElementById("logDrawer").classList.remove("open"); }
function toggleLogDrawer() {
  if (logDrawerOpen()) hideLogDrawer();
  else showLogDrawer();
}

// ===================== 事件绑定 =====================
function autoGrow() {
  inputEl.style.height = "auto";
  inputEl.style.height = Math.min(inputEl.scrollHeight, 160) + "px";
}
inputEl.addEventListener("input", autoGrow);
inputEl.addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); send(); }
});
sendBtn.addEventListener("click", send);
stopBtn.addEventListener("click", stopGeneration);
steerBtn.addEventListener("click", () => {
  const text = inputEl.value.trim();
  const curSid = currentSession ? currentSession.id : null;
  const live = sessionLiveTasks(curSid);
  if (!text || live.length === 0) return;
  const t = live[live.length - 1];
  if (!t || !t.acc || !t.acc.reqId) { toast("当前回合不支持补充"); return; }
  // 先清空输入框，sendSteering 成功回执会再清一次（幂等）；
  // 失败时 sendSteering 不动输入框，用户可再点发送或补充重试
  inputEl.value = "";
  autoGrow();
  sendSteering(text, t);
});
inputEl.addEventListener("input", syncSendBtn);
setupImageAttach();
document.getElementById("clearBtn").addEventListener("click", clearConversation);
document.getElementById("clearCtxBtn").addEventListener("click", clearContextFlags);
document.getElementById("projNew").addEventListener("click", () => newProject());
document.getElementById("sessSearch").addEventListener("input", renderTree);
document.getElementById("projSave").addEventListener("click", saveProjectConfig);
document.getElementById("wsOpen").addEventListener("click", openWorkspaceRoot);
document.getElementById("wsRootInput").addEventListener("keydown", (e) => {
  if (e.key === "Enter") openWorkspaceRoot();
});
document.getElementById("projDelete").addEventListener("click", deleteProject);
document.getElementById("exportBtn").addEventListener("click", () => exportConversation());

document.getElementById("cfgSave").addEventListener("click", saveModelConfig);
document.getElementById("cfgReset").addEventListener("click", resetModelConfig);
document.getElementById("cfgTest").addEventListener("click", testModelConfig);
document.getElementById("cfgFetchModels").addEventListener("click", () => fetchModelList(false));
document.getElementById("modelSelect").addEventListener("change", applySelectedModel);

document.getElementById("ctxSave").addEventListener("click", saveContextConfig);
document.getElementById("ctxReset").addEventListener("click", resetContextConfig);
// 移动端检测（≤760px，与 CSS 断点一致）：控制行为差异，样式仍由 CSS 负责
const isMobile = window.matchMedia("(max-width: 760px)");
// 横屏手机（与 CSS 的 landscape 断点一致）：会话列表 / 任务 / 日志都是右侧浮层
// 横屏判定必须与 styles.css 的横屏 media 完全一致：按「高度矮 + 横向」判，
// 不能按宽度——手机横屏宽度从 667 到 1024+ 都有，用宽度会漏掉中间一段。
const isLandscape = window.matchMedia("(max-height: 560px) and (orientation: landscape)");

// 手机顶栏「⋯ 更多」菜单：收纳任务 / 日志 / 设置 / 清空上下文 / 清空
document.getElementById("moreBtn").addEventListener("click", (e) => {
  e.stopPropagation();
  const r = e.currentTarget.getBoundingClientRect();
  showCtxMenu(r.left, r.bottom + 6, [
    { label: "任务执行", icon: "📋", onClick: toggleTaskDrawer },
    { label: "对话日志", icon: "📜", onClick: toggleLogDrawer },
    { label: "设置", icon: "⚙", onClick: () => openSettings() },
    { label: "清空上下文", icon: "🧹", onClick: clearContextFlags },
    { label: "清空（归档并新建）", icon: "🗑", danger: true, onClick: () => document.getElementById("clearBtn").click() },
  ]);
});

document.getElementById("sidebarToggle").addEventListener("click", () => {
  // 横屏浮层是右侧抽屉：再次点击 ☰ 直接收起（竖屏抽屉没有这个手势）
  if (isLandscape.matches && document.getElementById("sidebar").classList.contains("open")) {
    closeSidebar();
    return;
  }
  openSidebar();
});
document.getElementById("sidebarClose").addEventListener("click", closeSidebar);
document.getElementById("mask").addEventListener("click", closeSidebar);

// 任务分解执行面板
document.getElementById("taskToggleBtn").addEventListener("click", toggleTaskDrawer);
document.getElementById("taskClose").addEventListener("click", hideTaskDrawer);


// 对话日志面板（实际与大模型的交互时间轴）
document.getElementById("logToggleBtn").addEventListener("click", toggleLogDrawer);
document.getElementById("logClose").addEventListener("click", hideLogDrawer);
document.getElementById("logRefresh").addEventListener("click", loadLlmLog);
document.getElementById("logClear").addEventListener("click", clearLlmLog);

// Agent 工具面板：手动重拉生效配置（跳过缓存、重建所有工具卡片）。
const _toolsRefreshBtn = document.getElementById("toolsRefresh");
if (_toolsRefreshBtn) {
  _toolsRefreshBtn.addEventListener("click", async () => {
    _toolsRefreshBtn.disabled = true;
    const label = _toolsRefreshBtn.textContent;
    _toolsRefreshBtn.textContent = "刷新中…";
    try {
      // 先让服务端从磁盘重载：手改 ~/.dsone/config.json 后只清前端缓存是不够的，
      // GET /api/config 回的是内存里的 TOOLS_CONFIG，不是文件本身。
      const resp = await fetch("/api/config/reload", { method: "POST" });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok || data.ok === false) {
        toast("配置重载失败：" + (data.error || resp.status));
      }
    } catch (e) { toast("配置重载失败：" + e.message); }
    try { await loadAgentTools(); }
    finally {
      _toolsRefreshBtn.textContent = label;
      _toolsRefreshBtn.disabled = false;
    }
  });
}


// ===================== 重启感知（A 轮询 / C 系统通知） =====================
// /api/health 返回 instance_id（每次启动随机 uuid）。页面常驻时服务重启 =
// 轮询失败（横幅提示）→ 恢复后 instance_id 变化 → toast + 浏览器系统通知。
let _serverInstanceId = null;
let _healthPollTimer = null;
let _healthUnhealthy = 0;

function _sysNotify(title, body) {
  if (!("Notification" in window)) return;
  if (Notification.permission !== "granted") return;
  if (localStorage.getItem("dsone_sys_notify") !== "1") return;
  try {
    const n = new Notification(title, {
      body: body,
      tag: "dsone-restart",
      icon: "/static/favicon.ico",
    });
    n.onclick = () => { window.focus(); n.close(); };
  } catch (e) {}
}

async function _healthTick() {
  try {
    const r = await fetch("/api/health", { cache: "no-store" });
    if (!r.ok) throw new Error("http " + r.status);
    const d = await r.json();
    const inst = String(d.instance_id || "");
    if (_healthUnhealthy > 0) {
      const prev = _serverInstanceId;
      _healthUnhealthy = 0;
      _hideRestartBanner();
      if (inst && prev && inst !== prev) {
        const msg = "✅ dsone 服务已重启完成（新实例 " + inst.slice(0, 8)
          + "，已运行 " + (d.uptime || 0) + "s）";
        toast(msg);
        _sysNotify("dsone 重启完成", "新实例 " + inst.slice(0, 8) + "，已运行 " + (d.uptime || 0) + "s");
        try { refreshCurrentSessionMessages(); } catch (e) {}
      } else if (!prev) {
        // 页面加载时服务尚未就绪、随后才恢复：无法判断是否换了实例
        toast("✅ dsone 服务已恢复连接");
      }
    }
    if (inst) _serverInstanceId = inst;
  } catch (e) {
    _healthUnhealthy++;
    if (_healthUnhealthy === 1) _showRestartBanner();
  }
}

function _showRestartBanner() {
  let b = document.getElementById("restartBanner");
  if (b) return;
  b = document.createElement("div");
  b.id = "restartBanner";
  b.style.cssText = "position:fixed;top:0;left:0;right:0;z-index:9999;" +
    "background:#b45309;color:#fff;text-align:center;padding:6px 0;font-size:13px;";
  b.textContent = "⏳ dsone 服务连接中断（可能正在重启），正在自动重连…";
  document.body.appendChild(b);
}
function _hideRestartBanner() {
  const b = document.getElementById("restartBanner");
  if (b) b.remove();
}

function startHealthPolling() {
  if (_healthPollTimer) return;
  _healthPollTimer = setInterval(_healthTick, 5000);
}

