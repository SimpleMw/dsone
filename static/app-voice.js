// ==== app-voice.js (split from app.js, lines 7801-9378) ====
// ===================== 启动 =====================
// 服务健康检查：未就绪（正在重启/未启动）时显示顶部横幅，每 3s 重试，
// 就绪后自动消失并重新初始化。
async function checkServerHealth() {
  let banner = null;
  const showBanner = () => {
    if (banner) return;
    banner = document.createElement("div");
    banner.style.cssText = "position:fixed;top:0;left:0;right:0;z-index:9999;" +
      "background:#b45309;color:#fff;text-align:center;padding:6px 0;font-size:13px;";
    banner.textContent = "⏳ dsone 服务未就绪（可能正在重启），正在自动重连…";
    document.body.appendChild(banner);
  };
  const hideBanner = () => { if (banner) { banner.remove(); banner = null; } };
  try {
    const r = await fetch("/api/health", { cache: "no-store" });
    if (r.ok) {
      const d = await r.json().catch(() => ({}));
      const inst = String(d.instance_id || "");
      if (inst) _serverInstanceId = inst;
      hideBanner(); return true;
    }
  } catch (e) {}
  showBanner();
  return false;
}

async function initApp() {
  if (!(await checkServerHealth())) {
    // 服务未就绪：每 3s 重试，就绪后重新初始化
    const timer = setInterval(async () => {
      if (await checkServerHealth()) {
        clearInterval(timer);
        initApp();
      }
    }, 3000);
    return;
  }
  try {
    const data = await (await fetch("/api/prompt")).json();
    if (data.system_prompt) SYSTEM_PROMPT = data.system_prompt;
  } catch (e) {}
  await loadContextConfig();
  await initProviderSelect();
  loadModelConfig();
  loadSampling();
  loadTaskConfirm();
  await loadAgentTools();
  await loadMcpServers();
  await loadSkills();
  await loadCli();
  await loadPrompts();
  await loadWorkspaceSettings();
  loadTree();
  startHealthPolling();
  initSysNotifyToggle();
}

// C：浏览器系统通知开关（持久化到 localStorage；默认关，需用户主动开启
// 并允许本站通知权限）
function initSysNotifyToggle() {
  const el = document.getElementById("sysNotifyToggle");
  if (!el) return;
  const on = localStorage.getItem("dsone_sys_notify") === "1";
  _paintSysNotify(el, on);
  el.addEventListener("click", async () => {
    const cur = localStorage.getItem("dsone_sys_notify") === "1";
    if (!cur) {
      if (!("Notification" in window)) {
        toast("当前浏览器不支持系统通知");
        return;
      }
      const perm = await Notification.requestPermission();
      if (perm !== "granted") {
        toast("未获得通知权限，请在浏览器地址栏允许本站通知后重试");
        return;
      }
      localStorage.setItem("dsone_sys_notify", "1");
      _paintSysNotify(el, true);
      toast("🔔 系统通知已开启（服务重启完成时会弹通知）");
    } else {
      localStorage.setItem("dsone_sys_notify", "0");
      _paintSysNotify(el, false);
      toast("系统通知已关闭");
    }
  });
}
function _paintSysNotify(el, on) {
  el.style.background = on ? "#1d4ed8" : "";
  el.style.color = on ? "#fff" : "";
  el.title = on
    ? "系统通知已开启（服务重启完成时弹浏览器通知）；点击关闭"
    : "开启后，服务重启完成时弹浏览器系统通知（需先允许本站通知）";
}

// 任务执行开关：是否执行前先弹面板确认（默认开启）
function loadTaskConfirm() {
  const cb = document.getElementById("taskConfirm");
  if (!cb) return;
  const saved = localStorage.getItem("task_confirm_before_run");
  if (saved !== null) cb.checked = saved === "1";
  cb.addEventListener("change", () => {
    localStorage.setItem("task_confirm_before_run", cb.checked ? "1" : "0");
  });
}

// 采样参数（max_tokens / temperature）：刷新页面后保留上次设定，但「页面当前输入」始终优先。
// 监听 input/change 实时落盘；发送时由 readNum 以页面输入框的值为准。
function loadSampling() {
  const tb = document.getElementById("thinkingBudget");
  const cb = document.getElementById("contentBudget");
  const tp = document.getElementById("temperature");
  if (!tb || !cb || !tp) return;
  const persist = () => {
    try {
      localStorage.setItem(SAMPLING_KEY, JSON.stringify({
        _v: SAMPLING_VERSION,
        thinking_budget: readBudget("thinkingBudget"),
        content_budget: readBudget("contentBudget"),
        temperature: readNum("temperature", 0.7),
      }));
    } catch (e) {}
  };
  let migrated = false;
  try {
    const saved = JSON.parse(localStorage.getItem(SAMPLING_KEY) || "null");
    if (saved && typeof saved === "object") {
      if (saved._v !== SAMPLING_VERSION) {
        // v1/v2 → v3：旧 max_tokens 是「总预算」，迁移到正文预算；
        // 思考预算留空（回落服务端 config 默认，与改造前行为一致）。
        if (saved.max_tokens != null) cb.value = saved.max_tokens;
        migrated = true;
      } else {
        if (saved.thinking_budget != null) tb.value = saved.thinking_budget;
        if (saved.content_budget != null) cb.value = saved.content_budget;
      }
      if (saved.temperature != null) tp.value = saved.temperature;
    }
  } catch (e) {}
  if (migrated) persist();   // 立刻写入新版本，刷新后不再重复判断
  tb.addEventListener("input", persist);
  cb.addEventListener("input", persist);
  tp.addEventListener("input", persist);
  tb.addEventListener("change", persist);
  cb.addEventListener("change", persist);
}

// ===================== 设置：定时任务（/api/jobs） =====================
// 工作空间级任务列表：到点自动触发目标会话跑一轮 agent 回合。
// 数据来自 <工作空间>/.dsone/jobs.json，经服务端 scheduler 单例管理。
let _jobsTimer = null;

function jobsWs() { return currentProject ? currentProject.path : ""; }

async function _jobsFetch(body) {
  const r = await fetch("/api/jobs", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(Object.assign({ workspace: jobsWs() }, body)),
  });
  return r.json();
}

// ---- 任务通知配置（字段表复用设置页的 NOTIFY_CHANNEL_FIELDS，单一事实源） ----
const JOB_NOTIFY_PROVIDERS = NOTIFY_CHANNEL_FIELDS;

function _jobNotifyValue(notify, k) {
  const sub = (notify && notify.feishu) || {};
  return sub[k] || "";
}

function _jobNotifyBits(notify) {
  const sub = (notify && notify.feishu) || {};
  if (!sub.enabled) return [];
  return ["通知: 飞书" + (sub.open_id ? "（" + sub.open_id.slice(0, 12) + "…）" : "")];
}

function _notifyFieldsHtml(notify, placeholder) {
  const sub = (notify && notify.feishu) || {};
  return JOB_NOTIFY_PROVIDERS.feishu.map(([k, type, label]) => {
    const val = sub[k] || "";
    if (type === "checkbox") {
      return '<label class="job-notify-row"><input type="checkbox" data-k="' + k + '"' +
        (val ? " checked" : "") + ' disabled> ' + label + "</label>";
    }
    return '<label class="job-notify-row">' + label +
      '<input type="text" data-k="' + k + '" value="' + escapeHtml(val) +
      '" placeholder="' + placeholder + '" disabled></label>';
  }).join("");
}

function _notifyButtonsHtml() {
  return '<div class="skill-actions" style="margin-top:6px">' +
    '<button class="btn mini" data-act="notify-edit">编辑</button>' +
    '<button class="btn mini" data-act="notify-save" style="display:none">保存</button>' +
    '<button class="btn mini" data-act="notify-cancel" style="display:none">取消</button>' +
    "</div>";
}

function _jobNotifyHtml(notify) {
  const sub = (notify && notify.feishu) || {};
  const hasCfg = Object.keys(sub).length > 0;
  return '<div class="job-notify" style="margin-top:8px">' +
    '<p class="hint">通知（任务完成时推送；留空回落工作空间默认 / 全局 config.json）：' +
    (hasCfg ? "已配置" : "未配置") + "</p>" +
    _notifyFieldsHtml(notify, "留空 = 用工作空间默认 / 全局") +
    _notifyButtonsHtml() +
    "</div>";
}

// 通知区编辑/保存/取消 接线（任务卡、工作空间默认卡共用）
function _wireNotifyBox(box, getSaved, onSave) {
  const btnEdit = box.querySelector('[data-act="notify-edit"]');
  const btnSave = box.querySelector('[data-act="notify-save"]');
  const btnCancel = box.querySelector('[data-act="notify-cancel"]');
  btnEdit.onclick = () => {
    box.classList.add("editing");
    box.querySelectorAll("input").forEach(i => { i.disabled = false; });
    btnEdit.style.display = "none";
    btnSave.style.display = "";
    btnCancel.style.display = "";
  };
  btnCancel.onclick = () => {
    const saved = getSaved();
    box.querySelectorAll("input").forEach(i => {
      const v = saved[i.dataset.k] || "";
      if (i.type === "checkbox") i.checked = v === "true" || v === true;
      else i.value = v;
    });
    box.classList.remove("editing");
    box.querySelectorAll("input").forEach(i => { i.disabled = true; });
    btnEdit.style.display = "";
    btnSave.style.display = "none";
    btnCancel.style.display = "none";
  };
  btnSave.onclick = async () => {
    const prov = {};
    box.querySelectorAll("input").forEach(i => {
      const k = i.dataset.k;
      if (i.type === "checkbox") { if (i.checked) prov[k] = true; }
      else if (i.value.trim()) prov[k] = i.value.trim();
    });
    const notify = Object.keys(prov).length ? { feishu: prov } : {};
    const r = await onSave(notify);
    if (!r.ok) { toast("保存通知配置失败：" + (r.error || "")); return; }
    toast("通知配置已保存到工作空间");
    loadJobs();
  };
}

// 工作空间默认通知卡：定时任务面板顶部常驻（无任务也可见），存 .dsone/jobs.json 顶层 notify
function renderWsNotifyCard(notify) {
  const div = document.createElement("div");
  div.className = "tool-cfg-card cfg-card ws-notify-card";
  const sub = (notify && notify.feishu) || {};
  const on = sub.enabled && (sub.app_id || sub.app_secret || sub.open_id);
  const head = document.createElement("div");
  head.className = "tool-cfg-head";
  head.innerHTML =
    '<span class="tool-cfg-name">工作空间默认通知</span>' +
    (on ? '<span class="cfg-card-chip">飞书已启用</span>' : '<span class="cfg-card-chip off">未配置</span>') +
    '<span class="hint" style="margin-left:auto">回落顺序：任务级 &gt; 工作空间默认 &gt; 全局 config.json</span>';
  const body = document.createElement("div");
  body.className = "cfg-card-body";
  body.innerHTML =
    '<p class="hint">任务完成时推送飞书（微信预留）。保存在本工作空间 <code>.dsone/jobs.json</code>；留空回落全局 <code>config.json</code> 的 notify 段。</p>' +
    _notifyFieldsHtml(notify, "留空 = 用全局 config.json") +
    _notifyButtonsHtml();
  div.appendChild(head);
  div.appendChild(body);
  _wireNotifyBox(body,
    () => sub,
    (notifyCfg) => _jobsFetch({ action: "ws_notify", notify: notifyCfg }));
  return div;
}

async function loadJobs() {
  const box = document.getElementById("grp-jobs");
  const hint = document.getElementById("jobsHint");
  if (!box) return;
  const ws = jobsWs();
  if (!ws) { hint.textContent = "未选择工作空间。"; return; }
  try {
    const r = await fetch("/api/jobs?workspace=" + encodeURIComponent(ws), { cache: "no-store" });
    const d = await r.json();
    if (!d.ok) { hint.textContent = "加载失败：" + (d.error || "未知错误"); return; }
    hint.textContent = d.count ? (d.count + " 个任务（工作空间 " + ws + "，通知配置存于 .dsone/jobs.json）") : "暂无任务。";
    // 重渲染卡片（保留 hint）：工作空间默认通知卡常驻顶部，无任务也可见
    box.querySelectorAll(".job-card, .ws-notify-card").forEach(el => el.remove());
    box.appendChild(renderWsNotifyCard(d.ws_notify || {}));
    (d.jobs || []).forEach(j => box.appendChild(renderJobCard(j)));
  } catch (e) {
    hint.textContent = "加载失败：" + e;
  }
}

function renderJobCard(j) {
  const div = document.createElement("div");
  div.className = "tool-cfg-card cfg-card job-card";
  const sched = j.type === "cron"
    ? "cron " + escapeHtml(j.cron || "")
    : "每 " + j.every_seconds + " 秒";
  // 状态徽标：复用 cfg-card-chip（off = 灰）
  const badge = j.running
    ? '<span class="cfg-card-chip">运行中</span>'
    : j.enabled
      ? '<span class="cfg-card-chip">已启用</span>'
      : '<span class="cfg-card-chip off">已停用</span>';
  const subBits = [sched];
  if (j.session_name) subBits.push("会话: " + escapeHtml(j.session_name));
  subBits.push(..._jobNotifyBits(j.notify));
  if (j.next_run) subBits.push("下次: " + escapeHtml(j.next_run));
  const last = (j.last_result || j.last_error)
    ? '<p class="hint job-last">' + (j.last_error ? "✗ 上次出错" : "✓ 上次结果") + "：" +
        escapeHtml(String(j.last_error || j.last_result).slice(0, 200)) +
        (j.last_run ? "（" + escapeHtml(j.last_run) + "）" : "") + "</p>"
    : "";
  const head = document.createElement("div");
  head.className = "tool-cfg-head";
  head.innerHTML =
    '<span class="tool-cfg-name">' + escapeHtml(j.name) + "</span>" +
    badge +
    '<span class="hint" style="margin-left:auto">' + escapeHtml(subBits.join(" · ")) + "</span>";
  const body = document.createElement("div");
  body.className = "cfg-card-body";
  body.innerHTML =
    '<p class="hint">' + escapeHtml(j.prompt || "") + "</p>" +
    last +
    _jobNotifyHtml(j.notify) +
    '<div class="skill-actions">' +
      '<button class="btn mini" data-act="toggle">' + (j.enabled ? "停用" : "启用") + "</button>" +
      '<button class="btn mini danger" data-act="del">删除</button>' +
    "</div>";
  div.appendChild(head);
  div.appendChild(body);
  body.querySelector('[data-act="toggle"]').onclick = async () => {
    await _jobsFetch({ action: "update", job_id: j.job_id, enabled: !j.enabled });
    loadJobs();
  };
  // ---- 通知配置（飞书；微信预留）：编辑后随任务一起存进 .dsone/jobs.json ----
  const notifyBox = body.querySelector(".job-notify");
  if (notifyBox) {
    _wireNotifyBox(notifyBox,
      () => (j.notify && j.notify.feishu) || {},
      (notifyCfg) => _jobsFetch({ action: "update", job_id: j.job_id, notify: notifyCfg }));
  }
  body.querySelector('[data-act="del"]').onclick = async () => {
    if (!confirm("删除任务「" + j.name + "」？")) return;
    await _jobsFetch({ action: "remove", job_id: j.job_id });
    loadJobs();
  };
  return div;
}

function startJobsPoll() {
  stopJobsPoll();
  _jobsTimer = setInterval(() => {
    const ov = document.getElementById("settingsOverlay");
    if (ov && ov.classList.contains("open") && settingsPane === "jobs") loadJobs();
  }, 5000);
}
function stopJobsPoll() {
  if (_jobsTimer) { clearInterval(_jobsTimer); _jobsTimer = null; }
}
// 设置弹框打开时轮询，关闭时停
(function hookJobsPoll() {
  const ov = document.getElementById("settingsOverlay");
  if (!ov) return;
  const origOpen = openSettings;
  window.openSettings = function (paneId) {
    origOpen(paneId);
    startJobsPoll();
  };
  const origClose = closeSettings;
  window.closeSettings = function () {
    origClose();
    stopJobsPoll();
  };
})();

initApp();


// ===================== 多 Agent 编排（orchestrate）黑板面板 =====================
// 后端 orchestrator.py 推 orch_start / orch_wave / orch_done（父流，见 handleChunk）；
// worker 子任务复用 task_start / task_done 分栏渲染（带 tid 映射回黑板任务）。
// 面板实时显示：波次进度、各任务状态与依赖、事件流、最终汇总。
const ORCH_STATUS_LABEL = {
  pending: "⏳ 等待", running: "🏃 执行中", done: "✓ 完成",
  unfinished: "⚠ 半成品", error: "✗ 失败", aborted: "⏸ 已停止",
};
// 刷新回放：从一列的工具痕迹里找 orchestrate 调用（tool 结果 JSON 带
// goal / status / tasks / summary），还原一块只读的编排黑板面板。
// 面板插在工具卡片之后（.tool-calls 后、结果气泡前），与实时顺序一致。
function restoreOrchPanelsInCol(col, trace) {
  if (!col) return;
  // 重连/切回会话可能重复触发回放：同一列只还原一次，避免面板叠罗汉
  if (col.querySelector(".orch-restored")) return;
  // 黑板快照由 orch_done 旁路落进 agent-history 的 orchestration 段
  // （纯展示、不回喂模型），刷新后用它还原事件流与互发消息。
  const orch = trace && trace.orchestration;
  const calls = [];
  for (const card of col.querySelectorAll(".tool-card")) {
    const name = card.querySelector(".tool-name");
    if (!name || name.textContent.indexOf("orchestrate") === -1) continue;
    const out = card.querySelector(".tool-out");
    let res = null;
    try { res = JSON.parse(out ? out.textContent : ""); } catch (e) {
      // 落盘 tool 结果可能被 compact_result 截断：容错提取 tasks 数组
      const txt = out ? out.textContent : "";
      const m = txt.match(/"tasks"\s*:\s*(\[.*?\])\s*[,}\]]/s);
      if (m) {
        try {
          const tasks = JSON.parse(m[1]);
          const gm = txt.match(/"goal"\s*:\s*"((?:[^"\\]|\\.)*)"/s);
          if (Array.isArray(tasks) && tasks.length) {
            res = { goal: gm ? JSON.parse('"' + gm[1] + '"') : "",
                    status: "done", tasks: tasks };
          }
        } catch (e2) { /* 放弃 */ }
      }
    }
    // 回喂模型的 tool_result 只有 ok/waves/status/tasks/summary/note，
    // 不含 goal；按 res.goal 过滤会让刷新后整块黑板面板消失。
    if (res && (res.goal || res.status || res.summary || res.waves
                || Array.isArray(res.tasks))) calls.push(res);
  }
  if (!calls.length && !(orch && orch.events)) return;
  const anchor = col.querySelector(".tool-calls");
  const bubble = directChild(col, "bubble");
  const wrap = el("div", "orch-restored");
  for (const res of (calls.length ? calls : [{}])) {
    const goalText = (orch && orch.goal) || res.goal || "编排任务";
    const status = (orch && orch.status) || res.status;
    const summary = (orch && orch.summary) || res.summary || "";
    const panel = buildOrchPanel({
      goal: goalText, max_waves: (orch && orch.waves) || 1, max_workers: 1 });
    panel.classList.add("orch-restored-panel");
    const card = panel.querySelector(".orch-card");
    const st = panel.querySelector(".tool-state");
    const done = status === "done";
    if (st) {
      st.textContent = done ? "✓ 完成" : (status === "aborted" ? "⏸ 已停止" : "⚠ 波次用尽");
      st.className = "tool-state " + (done ? "done" : "failed");
    }
    if (card) {
      card.open = false;  // 回放默认收起，点开可看
      const goal = card.querySelector(".orch-goal");
      if (goal) goal.textContent = "回放 · " + String(goalText);
      const wave = panel.querySelector(".orch-wave");
      if (wave) wave.textContent = "（刷新回放：以下为落盘黑板快照）";
      const tasks = panel.querySelector(".orch-tasks");
      if (tasks) for (const t of (res.tasks || [])) orchSetTaskInto(tasks, t);
      const evs = panel.querySelector(".orch-events");
      if (evs) {
        while (evs.firstChild) evs.removeChild(evs.firstChild);
        const evList = orch && Array.isArray(orch.events) ? orch.events : [];
        if (evList.length) {
          // 复用实时渲染（含 worker-msg 的 A → B 气泡），回放与实时一致
          for (const e of evList) orchAppendEventInto(panel, e.agent, e.kind, e.detail);
        } else {
          const row = el("div", "orch-event orch-ev-file");
          row.textContent = "worker 执行明细见下方分栏；完整黑板文件见会话落盘记录";
          evs.appendChild(row);
        }
        if (orch && orch.bb_path) {
          const row = el("div", "orch-event orch-ev-file");
          row.textContent = "黑板落盘：" + String(orch.bb_path);
          evs.appendChild(row);
        }
      }
      const bbBox = panel.querySelector(".orch-bb-box");
      const bbData = orch && orch.blackboard;
      if (bbBox && bbData && Object.keys(bbData).length) {
        const bbList = bbBox.querySelector(".orch-bb-list");
        while (bbList.firstChild) bbList.removeChild(bbList.firstChild);
        for (const k of Object.keys(bbData)) {
          const item = el("div", "orch-bb-item");
          item.appendChild(el("div", "orch-bb-key", k));
          item.appendChild(el("div", "orch-bb-val", String(bbData[k])));
          bbList.appendChild(item);
        }
        bbBox.classList.add("show");
      }
      const box = panel.querySelector(".orch-summary-box");
      if (box && summary) {
        box.classList.add("show");
        const head = box.querySelector(".orch-sum-head");
        const body = box.querySelector(".orch-sum-body");
        const btn = box.querySelector(".orch-sum-toggle");
        if (head) head.querySelector("span").textContent =
          "编排结论 · " + String(summary).length + " 字";
        if (body) body.textContent = String(summary);
        if (btn) btn.textContent = "展开";
      }
    }
    wrap.appendChild(panel);
  }
  if (anchor) anchor.after(wrap);
  else if (bubble) col.insertBefore(wrap, bubble);
  else col.appendChild(wrap);
}
// 黑板任务行统一构建：行上挂 _task 数据，点击打开详情弹层
function orchTaskRow(t) {
  const row = el("div", "orch-task orch-st-" + (t.status || "pending"));
  row.dataset.tid = t.id;
  row.appendChild(el("span", "orch-task-badge", ORCH_STATUS_LABEL[t.status || "pending"] || t.status));
  row.appendChild(el("span", "orch-task-title", t.title || t.id));
  const deps = t.depends_on || [];
  if (deps.length) row.appendChild(el("span", "orch-task-deps", "依赖 " + deps.join(", ")));
  row._task = Object.assign({ id: t.id }, t);
  row.title = "点击查看该 agent 的任务详情";
  row.addEventListener("click", () => openTaskModal({
    title: row._task.title || row._task.id,
    status: (ORCH_STATUS_LABEL[row._task.status] || row._task.status || "") +
      (row._task.status === "done" ? " ✓" : row._task.status === "error" ? " ✗" : ""),
    instruction: row._task.instruction || "",
    content: row._task.result || row._task.error ||
      (row._task.status === "unfinished"
        ? "该 worker 未形成结论（只有思考占位或输出被截断），需重做。" : ""),
    deps: row._task.depends_on || [],
  }));
  return row;
}
// 回放专用：直接向任务列表塞一条（不走 orchPanel 全局状态）
function orchSetTaskInto(list, t) {
  list.appendChild(orchTaskRow(t));
}
function buildOrchPanel(obj) {
  const panel = el("div", "msg orch-panel");
  panel.dataset.group = "orch";
  panel.appendChild(el("div", "avatar", "🎛"));
  const col = el("div", "col");
  col.style.flex = "1";
  const card = el("details", "orch-card");
  card.open = true;
  const sum = el("summary", "orch-summary");
  sum.appendChild(el("span", "tool-name", "🎛 orchestrate 编排黑板"));
  sum.appendChild(el("span", "tool-state running", "进行中…"));
  sum.appendChild(el("span", "orch-goal", String(obj.goal || "")));
  card.appendChild(sum);
  const body = el("div", "orch-body");
  body.appendChild(el("div", "orch-wave",
    "波次 0 / " + (obj.max_waves || 5) + " · 每波最多 " + (obj.max_workers || 4) + " 个 worker"));
  body.appendChild(el("div", "orch-tasks"));
  const evTitle = el("div", "orch-ev-title");
  evTitle.appendChild(el("span", "orch-ev-title-text", "事件流"));
  const evToggle = el("button", "orch-ev-toggle", "收起");
  evToggle.type = "button";
  evToggle.addEventListener("click", (e) => {
    e.stopPropagation();
    const box = evTitle.nextElementSibling;
    const collapsed = box.classList.toggle("collapsed");
    evToggle.textContent = collapsed ? "展开" : "收起";
  });
  evTitle.appendChild(evToggle);
  body.appendChild(evTitle);
  body.appendChild(el("div", "orch-events"));
  const sumBox = el("div", "orch-summary-box");
  sumBox.appendChild(el("div", "orch-sum-head"));
  const sumTitle = el("span", null, "编排结论");
  const sumBtn = el("button", "orch-sum-toggle", "展开");
  sumBtn.type = "button";
  sumBtn.addEventListener("click", (e) => {
    e.stopPropagation();
    const b = sumBox.querySelector(".orch-sum-body");
    const collapsed = b.classList.toggle("show");
    sumBtn.textContent = collapsed ? "收起" : "展开";
  });
  sumBox.querySelector(".orch-sum-head").appendChild(sumTitle);
  sumBox.querySelector(".orch-sum-head").appendChild(sumBtn);
  sumBox.appendChild(el("div", "orch-sum-body"));
  body.appendChild(sumBox);
  const bbBox = el("div", "orch-bb-box");
  bbBox.appendChild(el("div", "orch-bb-head", "📋 黑板数据（worker 写入的键值 + 互发消息）"));
  bbBox.appendChild(el("div", "orch-bb-list"));
  body.appendChild(bbBox);
  card.appendChild(body);
  col.appendChild(card);
  panel.appendChild(col);
  panel._maxWaves = obj.max_waves || 5;
  return panel;
}
function placeOrchPanel(panel, bubble) {
  // 与分栏块同一条「过程区」路径：挂在父气泡行的 .col 内、工具卡片之后、汇总气泡之前
  const holder = taskGroupHolder;
  if (holder) {
    holder.insertBefore(panel, holder.firstChild);
  } else {
    // 无明细容器（异常路径）：面板自己带上 seq，回放时才能与子任务明细同口径切块
    if (panel._seq != null) panel.dataset.seq = panel._seq;
    const col = bubble && bubble.parentElement;
    const parentRow = bubble && bubble.closest(".msg");
    if (col) {
      col.insertBefore(panel, bubble);
    } else {
      logEl.appendChild(panel);
      if (parentRow) logEl.appendChild(parentRow);
    }
  }
  scrollToBottom();
}
function orchSetTask(tid, t) {
  if (!orchPanel) return;
  const list = orchPanel.querySelector(".orch-tasks");
  if (!list) return;
  let row = null;
  for (const r of list.children) { if (r.dataset.tid === tid) { row = r; break; } }
  if (!row) {
    // 必须补 id：orchTaskRow 用 t.id 写 dataset.tid，缺了会变成
    // "undefined"，后续 task_start / task_done 按 tid 找不到行就再插一条，
    // 每个任务出现「⏳ 等待」+「✓ 完成」两行（CDP 实测 3 任务 6 行）。
    row = orchTaskRow(Object.assign({ id: tid }, t));
    list.appendChild(row);
  } else if (row._task) {
    Object.assign(row._task, t);  // 弹层详情随事件更新（instruction / result 等）
  }
  if (t.title) row.querySelector(".orch-task-title").textContent = t.title;
  const status = t.status || "pending";
  row.className = "orch-task orch-st-" + status;
  row.querySelector(".orch-task-badge").textContent = ORCH_STATUS_LABEL[status] || status;
  const deps = t.depends_on || [];
  let d = row.querySelector(".orch-task-deps");
  if (deps.length) {
    if (!d) { d = el("span", "orch-task-deps", ""); row.appendChild(d); }
    d.textContent = "依赖 " + deps.join(", ");
  } else if (d) { d.remove(); }
}
function orchAppendEventInto(panel, agent, kind, detail) {
  if (!panel) return;
  const box = panel.querySelector(".orch-events");
  if (!box) return;
  const raw = String(detail || "");
  const isMsg = kind === "worker-msg" && /^worker:/.test(String(agent || ""));
  const row = el("div", "orch-event orch-ev-" + kind + (isMsg ? " orch-ev-msg" : ""));
  // 收尾全量回放按 (agent, kind, detail) 去重追加，不清空实时流
  row.dataset.key = [agent, kind, raw].join("|");
  if (isMsg) {
    // 互发消息渲染成 A → B 气泡：detail 形如「→ t2（排队待启动）：内容」。
    // 只做字符串解析，不引入 innerHTML；解析失败时完整原文兜底显示。
    const m = raw.match(/^→\s*([^：:]+?)\s*[：:]\s*([\s\S]*)$/);
    const to = m ? m[1].replace(/（[^）]*）/g, "").trim() : "";
    row.appendChild(el("span", "orch-msg-from",
      String(agent).replace(/^worker:/, "") || "?"));
    row.appendChild(el("span", "orch-msg-arrow", "→"));
    row.appendChild(el("span", "orch-msg-to", to || "?"));
    if (/排队待启动/.test(raw)) {
      row.appendChild(el("span", "orch-msg-tag", "待投递"));
    }
    row.appendChild(el("span", "orch-ev-detail", m ? m[2] : raw));
  } else {
    const who = agent === "supervisor" ? "🧠 编排者"
      : "👷 " + String(agent || "").replace(/^worker:/, "");
    row.appendChild(el("span", "orch-ev-who", who));
    row.appendChild(el("span", "orch-ev-kind", kind));
    row.appendChild(el("span", "orch-ev-detail", raw));
  }
  box.appendChild(row);
  while (box.children.length > 200) box.removeChild(box.firstChild);
  // 只让事件流自身滚到底，不拽整个会话流（避免每次事件都抢滚动位置）
  if (!box.classList.contains("collapsed")) box.scrollTop = box.scrollHeight;
}
function orchAppendEvent(agent, kind, detail) {
  orchAppendEventInto(orchPanel, agent, kind, detail);
}
function orchSetWave(wave, note) {
  if (!orchPanel) return;
  const w = orchPanel.querySelector(".orch-wave");
  if (w) w.textContent = "波次 " + wave + " / " + orchPanel._maxWaves
    + (note ? " · " + note : "");
}
// ---------- 任务详情弹层（master-detail 交互的核心） ----------
// run_tasks 分栏列头 / orchestrate 黑板任务行 点击后都走这里：
// 指令全文 + 执行结果 + 依赖 + 保存/纳入上下文，列表区只留紧凑行。
let taskModalEl = null;
function openTaskModal(opts) {
  closeTaskModal();
  const ov = el("div", "task-modal-ov");
  const box = el("div", "task-modal");
  const head = el("div", "task-modal-head");
  const title = el("span", "task-modal-title", opts.title || "任务");
  head.appendChild(title);
  if (opts.status) head.appendChild(el("span", "task-modal-status", opts.status));
  const x = el("button", "task-modal-x", "✕");
  x.type = "button";
  x.addEventListener("click", closeTaskModal);
  head.appendChild(x);
  box.appendChild(head);
  const body = el("div", "task-modal-body");
  // 每块都是可折叠的 <details>：默认只展开「执行结果」（用户主要看它），
  // 指令 / 依赖收起成一行标题，点开再看 —— 旧实现三块全平铺，长结果时
  // 弹框一屏塞满、找不到重点（用户反馈）。
  const mk = (label, text, cls, open) => {
    if (!text) return;
    const sec = el("details", "task-modal-sec" + (cls ? " " + cls : ""));
    if (open) sec.open = true;
    const sum = el("summary", "task-modal-sec-label");
    sum.appendChild(el("span", "task-modal-sec-name", label));
    const meta = el("span", "task-modal-sec-meta", text.length + " 字");
    sum.appendChild(meta);
    sec.appendChild(sum);
    sec.appendChild(el("div", "task-modal-sec-body", text));
    body.appendChild(sec);
  };
  mk("📋 指令", opts.instruction || "", "", false);
  if (opts.deps && opts.deps.length) mk("🔗 依赖", opts.deps.join(", "), "", false);
  mk("📄 执行结果", opts.content || "", "", true);
  if (body.children.length === 0) body.appendChild(el("div", "task-modal-empty", "暂无详情"));
  const acts = el("div", "task-modal-actions");
  if (opts.content) {
    const sb = el("button", "mini", "⤓ 保存结果");
    sb.addEventListener("click", () => saveProduct(opts.content, "产物_" + tsName() + ".md"));
    acts.appendChild(sb);
    acts.appendChild(includeToggle({ content: opts.content }));
  }
  box.appendChild(body);
  if (acts.children.length) box.appendChild(acts);
  ov.appendChild(box);
  ov.addEventListener("click", (e) => { if (e.target === ov) closeTaskModal(); });
  document.body.appendChild(ov);
  taskModalEl = ov;
}
function closeTaskModal() {
  if (taskModalEl) { taskModalEl.remove(); taskModalEl = null; }
}

function handleOrchStart(obj, bubble) {
  orchPanel = null;
  orchTidByIndex = {};
  orchPanel = buildOrchPanel(obj);
  orchPanel._seq = (typeof obj.seq === "number") ? obj.seq : null;
  placeOrchPanel(orchPanel, bubble);
  // 用户手动开合过卡片后，不再自动开合（尊重手动状态）
  const card = orchPanel.querySelector(".orch-card");
  card.addEventListener("toggle", () => { orchPanel._userToggled = true; });
}
function handleOrchWave(obj) {
  if (!orchPanel) return;
  if (obj.action === "plan") {
    orchSetWave(obj.wave, obj.note);
    const ds = obj.dispatch || [];
    ds.forEach(d => orchSetTask(d.id, {
      id: d.id, title: d.title,
      instruction: d.instruction || "", depends_on: d.depends_on || [],
      status: "pending", queued: !!d.queued,
    }));
    orchAppendEvent("supervisor", "plan",
      ds.length ? "派出 " + ds.map(d => d.id).join(", ")
        + (obj.note ? "（" + obj.note + "）" : "")
        : (obj.note || "无可派任务"));
  } else if (obj.action === "finish") {
    orchSetWave(obj.wave, "收尾");
    orchAppendEvent("supervisor", "finish", obj.summary || "");
  }
}
function handleOrchEvent(obj) {
  // 后端 Blackboard.event() 旁路推送：worker 启动/完成/写黑板/互发消息
  orchAppendEvent(obj.agent, obj.kind, obj.detail);
}
function handleOrchDone(obj) {
  if (!orchPanel) return;
  const st = orchPanel.querySelector(".tool-state");
  if (st) {
    const done = obj.status === "done";
    st.textContent = done ? "✓ 完成" : (obj.status === "aborted" ? "⏸ 已停止" : "⚠ 波次用尽");
    st.className = "tool-state " + (done ? "done" : "failed");
  }
  const box = orchPanel.querySelector(".orch-summary-box");
  if (box) {
    box.classList.add("show");
    const head = box.querySelector(".orch-sum-head");
    const body = box.querySelector(".orch-sum-body");
    const btn = box.querySelector(".orch-sum-toggle");
    if (head) head.querySelector("span").textContent =
      "编排结论 · " + String(obj.summary || "").length + " 字";
    if (body) body.textContent = String(obj.summary || "");
    if (btn) btn.textContent = "展开";  // 默认收起，点「展开」查看全文
  }
  const evs = orchPanel.querySelector(".orch-events");
  // 收尾：以落盘黑板事件流为准补齐缺失行。旧实现 innerHTML="" 清空后
  // 重放，会把 SSE 实时推到但没落盘的事件（含文件行）一并抹掉；改为按
  // (agent, kind, detail) 去重增量追加，实时流与落盘流取并集。
  if (evs && Array.isArray(obj.events) && obj.events.length) {
    const seen = new Set(Array.from(evs.querySelectorAll(".orch-event"))
      .map(r => r.dataset.key || ""));
    for (const e of obj.events) {
      const key = [e.agent, e.kind, String(e.detail || "")].join("|");
      if (seen.has(key)) continue;
      seen.add(key);
      orchAppendEventInto(orchPanel, e.agent, e.kind, e.detail);
    }
  }
  if (evs && obj.bb_path) {
    const row = el("div", "orch-event orch-ev-file");
    row.textContent = "黑板落盘：" + obj.bb_path;
    evs.appendChild(row);
  }
  // 黑板数据段：worker 用 bb_write 写的键值 + agent-communications（互发消息）
  if (obj.blackboard && Object.keys(obj.blackboard).length) {
    const bbBox = orchPanel.querySelector(".orch-bb-box");
    if (bbBox) {
      const list = bbBox.querySelector(".orch-bb-list");
      while (list.firstChild) list.removeChild(list.firstChild);
      for (const k of Object.keys(obj.blackboard)) {
        const item = el("div", "orch-bb-item");
        item.appendChild(el("div", "orch-bb-key", k));
        item.appendChild(el("div", "orch-bb-val", String(obj.blackboard[k])));
        list.appendChild(item);
      }
      bbBox.classList.add("show");
    }
  }
  const card = orchPanel.querySelector(".orch-card");
  if (card && !orchPanel._userToggled) card.open = false;  // 收尾后默认收起（手动开合过则保持）
  scrollToBottom();
}


// ===================== 语音：输入（ASR）/ 输出（TTS） =====================
// 设计（2026-11-28 重构）：
//   · 采集走 AudioWorklet（16k 直采，不占主线程）；不支持时回退 ScriptProcessor，
//     两种路径都经 0 增益节点连到 destination，绝不把麦克风声音回放出去。
//   · 前端 VAD 自动断句，逐段 POST /api/asr，文本按请求顺序追加进输入框
//     （边说边出字），不再等整段录完才识别；服务端再用 Silero VAD 精切。
//   · 朗读走 /api/tts stream=1 的分帧流，Web Audio 队列逐句播放，首句到即出声。
//   · 同一时刻只有一路朗读；停止 / 切消息时按钮状态与 AudioContext 统一复位。

// ---------- 语音纯函数（scripts/test_ui_voice.js 抽取这一段做 Node 自测） ----------
const MIC_SR = 16000;
const VOICE_MAX_SEC = 180;
const VOICE_SEG_CLOSE_MS = 900;
const VOICE_SEG_MAX_MS = 20000;
const VOICE_ERR_MAGIC = 0xFFFFFFFF;

// 朗读前清洗：代码块 / 图片 / 链接 / URL / emoji / markdown 标记都不该被念出来
function cleanSpeechText(src) {
  let t = String(src == null ? "" : src);
  t = t.replace(/```[\s\S]*?```/g, " ");
  t = t.replace(/`([^`]*)`/g, "$1");
  t = t.replace(/!\[[^\]]*\]\([^)]*\)/g, " ");
  t = t.replace(/\[([^\]]*)\]\([^)]*\)/g, "$1");
  t = t.replace(/<[^>]{1,200}>/g, " ");
  t = t.replace(/https?:\/\/\S+|www\.\S+/gi, " ");
  t = t.replace(/[\u{1F000}-\u{1FAFF}\u2600-\u27BF\uFE0F]/gu, "");
  t = t.replace(/^\s{0,3}#{1,6}\s*/gm, "");
  t = t.replace(/^\s{0,3}>\s*/gm, "");
  t = t.replace(/\*\*|__/g, "");
  t = t.replace(/[`*_~|]/g, " ");
  t = t.replace(/^\s*[-+•]\s+/gm, "");
  t = t.replace(/\s+/g, " ");
  return t.trim();
}

// 浏览器采样率（44.1k/48k）→ 16k Int16：盒式平均先低通抗混叠，再取点
function downsampleTo16k(buf, inRate) {
  const rate = inRate == null ? MIC_SR : Number(inRate);
  if (!Number.isFinite(rate) || !(rate > 0)) return new Int16Array(0);
  const ratio = rate / MIC_SR;
  const outLen = Math.floor(buf.length / ratio);
  const out = new Int16Array(outLen);
  const half = Math.max(1, Math.floor(ratio / 2));
  for (let i = 0; i < outLen; i++) {
    const c = i * ratio;
    const i0 = Math.floor(c);
    let sum = 0, n = 0;
    for (let k = -half; k <= half; k++) {
      const j = i0 + k;
      if (j >= 0 && j < buf.length) { sum += buf[j]; n++; }
    }
    const v = n ? sum / n : 0;
    out[i] = Math.max(-32768, Math.min(32767, Math.round(v * 32767)));
  }
  return out;
}

// Int16 PCM 的 RMS（归一化到 0~1）；隔点采样，够做 VAD 且省 CPU
function voiceRms(ints) {
  if (!ints || !ints.length) return 0;
  let sum = 0, n = 0;
  for (let i = 0; i < ints.length; i += 2) {
    const v = ints[i] / 32768;
    sum += v * v; n++;
  }
  return n ? Math.sqrt(sum / n) : 0;
}

// 一帧音频后的 VAD 状态推进（纯函数，返回新状态 + 是否起段 / 是否封段）
function voiceVadStep(state, rms, dtMs, floor) {
  const open = Math.max(0.006, Math.min(0.08, (floor || 0) * 3));
  const close = open * 0.6;
  const s = {
    speaking: !!state.speaking,
    silenceMs: state.silenceMs || 0,
    segMs: state.segMs || 0,
    floor: state.floor || 0,
  };
  let start = false, cut = false;
  if (!s.speaking) {
    if (rms > open) {
      s.speaking = true; s.segMs = 0; s.silenceMs = 0; start = true;
    }
  } else {
    s.segMs += dtMs;
    if (rms > close) s.silenceMs = 0;
    else s.silenceMs += dtMs;
    if (s.silenceMs >= VOICE_SEG_CLOSE_MS || s.segMs >= VOICE_SEG_MAX_MS) {
      cut = true;
      s.speaking = false; s.silenceMs = 0; s.segMs = 0;
    }
  }
  return { state: s, start: start, cut: cut };
}

// 解析 /api/tts 分帧流： [u32 长度][完整 WAV] ... ；0xFFFFFFFF = 错误帧
function parseVoiceFrames(chunk, rest) {
  const add = chunk instanceof Uint8Array ? chunk : new Uint8Array(chunk || []);
  const prev = rest instanceof Uint8Array ? rest : new Uint8Array(rest || []);
  let buf = add;
  if (prev.length) {
    buf = new Uint8Array(prev.length + add.length);
    buf.set(prev, 0);
    buf.set(add, prev.length);
  }
  const u32 = (b, p) => ((b[p] * 0x1000000) + (b[p + 1] << 16)
    + (b[p + 2] << 8) + b[p + 3]) >>> 0;
  const frames = [];
  let off = 0, error = "";
  while (buf.length - off >= 4) {
    const len = u32(buf, off);
    if (len === VOICE_ERR_MAGIC) {
      if (buf.length - off < 8) break;
      const elen = u32(buf, off + 4);
      if (buf.length - off < 8 + elen) break;
      let msg = "";
      try {
        const raw = buf.subarray(off + 8, off + 8 + elen);
        msg = JSON.parse(new TextDecoder().decode(raw)).error || "";
      } catch (e) { /* 错误帧解析不出来就给通用文案 */ }
      error = msg || "服务端合成失败";
      off += 8 + elen;
      break;
    }
    if (len <= 0 || len > 20 * 1024 * 1024) {
      error = "音频帧长度非法"; off = buf.length; break;
    }
    if (buf.length - off < 4 + len) break;   // 等下一批字节
    frames.push(buf.slice(off + 4, off + 4 + len));
    off += 4 + len;
  }
  return { frames: frames, rest: buf.slice(off), error: error };
}

function formatVoiceClock(sec) {
  const s = Math.max(0, Math.floor(Number(sec) || 0));
  return String(Math.floor(s / 60)).padStart(2, "0")
    + ":" + String(s % 60).padStart(2, "0");
}

// 增量朗读切句：把流式追加的文本切成可以立刻送去合成的短块。
// 第一块尽量短（早出声），后续把短句合并到约 20 字，减少请求数与句间空隙；
// 没有标点且超过 60 字时在靠后的逗号 / 顿号处硬切。
// 返回 { chunks, rest }：rest 是还没成句或太短的尾部，留给下一次 delta。
function splitSpeechChunks(buf, first) {
  const MAX = 60;
  const MIN = first ? 6 : 20;
  const STOPS = "。！？!?；;…\n";
  const SOFT = "，,、：: ";
  const src = String(buf == null ? "" : buf);
  const chunks = [];
  let pos = 0, carry = "";
  while (pos < src.length) {
    const limit = Math.min(src.length, pos + MAX);
    let end = -1;
    for (let i = pos; i < limit; i++) {
      if (STOPS.indexOf(src[i]) >= 0) { end = i + 1; break; }
    }
    if (end < 0 && limit === pos + MAX) {
      let cut = -1;
      for (let j = limit - 1; j > pos + Math.floor(MAX / 2); j--) {
        if (SOFT.indexOf(src[j]) >= 0) { cut = j + 1; break; }
      }
      end = cut > 0 ? cut : limit;
    }
    if (end < 0) break;
    carry += src.slice(pos, end);
    pos = end;
    if (carry.trim().length >= MIN) { chunks.push(carry.trim()); carry = ""; }
  }
  return { chunks: chunks, rest: carry + src.slice(pos) };
}
// ---------- 语音纯函数结束 ----------

const _voice = {
  speed: 1.0, engine: "auto", edgeVoice: "",
  ready: false, loading: false,
  recording: false, stream: null, ctx: null, srcNode: null, node: null, mute: null,
  startedAt: 0, hudTimer: null, level: 0,
  preRoll: [], seg: [], vad: null, noiseFrames: 0, noiseSum: 0,
  asrQueue: Promise.resolve(), pending: 0, done: 0, hadText: false,
  auto: false, autoQueue: [], autoSend: false, autoRead: false,
  play: null, cache: new Map(), token: 0,
};
// 三个语音开关的初始化必须等 _voice 初始化完成（const 的 TDZ，见上方开关区注释）。
// app.js 在 body 末尾加载，此处 DOM 已就绪；loadVoiceState() 随后按 voice.enabled 控制显隐。
initVoiceAutoToggles();
if (typeof _voiceInitEdgeMore === "function") _voiceInitEdgeMore();
window.__voiceEnabled = false;

async function loadVoiceState(attempt) {
  attempt = attempt || 0;
  try {
    const r = await fetch("/api/voice", { cache: "no-store" });
    const d = await r.json();
    window.__voiceEnabled = !!d.enabled;
    _voice.ready = !!d.ready;
    _voice.loading = !!d.loading;
    if (Number.isFinite(Number(d.tts_speed))) _voice.speed = Number(d.tts_speed) || 1.0;
    _voice.engine = d.tts_engine || "auto";
    _voice.edgeVoice = d.tts_edge_voice || "";
    syncVoiceButtons();
    if (d.loading && attempt < 20) {
      setTimeout(() => loadVoiceState(attempt + 1), 1500);  // 预热完成后刷新提示
    }
  } catch (e) {
    if (attempt < 2) setTimeout(() => loadVoiceState(attempt + 1), 1200);
  }
}

function syncVoiceButtons() {
  const mic = document.getElementById("micBtn");
  if (mic) mic.style.display = window.__voiceEnabled ? "" : "none";
  const va = document.getElementById("voiceAutoBtn");
  if (va) va.style.display = window.__voiceEnabled ? "" : "none";
  const vs = document.getElementById("voiceAutoSendBtn");
  if (vs) vs.style.display = window.__voiceEnabled ? "" : "none";
  const vr = document.getElementById("voiceAutoReadBtn");
  if (vr) vr.style.display = window.__voiceEnabled ? "" : "none";
  const title = (_voice.loading && !_voice.ready)
    ? "语音模型加载中，首次朗读可能稍慢；再点一次停止"
    : "朗读这条回复（流式合成；再点一次停止）";
  document.querySelectorAll(".tts-btn").forEach((b) => {
    b.style.display = window.__voiceEnabled ? "" : "none";
    if (!_voice.play || _voice.play.btn !== b) b.title = title;
  });
}
loadVoiceState();

// --------------------------- 录音 / 识别 ---------------------------
function toggleMic() {
  if (_voice.recording) stopMic();
  else startMic();
}

async function startMic() {
  const btn = document.getElementById("micBtn");
  if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
    toast("语音输入需要 https 或 localhost 打开页面（当前不是安全上下文）");
    return;
  }
  let stream = null;
  try {
    stream = await navigator.mediaDevices.getUserMedia({
      audio: {
        channelCount: 1, echoCancellation: true,
        noiseSuppression: true, autoGainControl: true,
      },
    });
  } catch (e) {
    toast("无法打开麦克风：" + (e && e.message ? e.message : e));
    return;
  }
  const AC = window.AudioContext || window.webkitAudioContext;
  let ctx = null;
  try { ctx = new AC({ sampleRate: MIC_SR, latencyHint: "interactive" }); }
  catch (e) { try { ctx = new AC(); } catch (e2) { /* 无音频设备 */ } }
  if (!ctx) {
    toast("无法创建音频上下文");
    stream.getTracks().forEach((t) => t.stop());
    return;
  }
  try { await ctx.resume(); } catch (e) { /* 某些浏览器需用户手势，点击已满足 */ }

  _voice.stream = stream;
  _voice.ctx = ctx;
  _voice.recording = true;
  _voice.startedAt = Date.now();
  _voice.preRoll = []; _voice.seg = []; _voice.level = 0;
  _voice.pending = 0; _voice.done = 0; _voice.hadText = false;
  _voice.noiseFrames = 0; _voice.noiseSum = 0;
  _voice.vad = { speaking: false, silenceMs: 0, segMs: 0, floor: 0 };

  let worklet = false;
  if (ctx.sampleRate === MIC_SR && ctx.audioWorklet) {
    try {
      await ctx.audioWorklet.addModule("/voice-worklet.js");
      const node = new AudioWorkletNode(ctx, "dsone-pcm16", {
        numberOfInputs: 1, numberOfOutputs: 1, outputChannelCount: [1],
        processorOptions: { frameSize: 1024 },
      });
      node.port.onmessage = (e) => onPcmFrame(new Int16Array(e.data));
      _voice.node = node;
      worklet = true;
    } catch (e) { worklet = false; }  // 回退到 ScriptProcessor
  }
  try {
    _voice.srcNode = ctx.createMediaStreamSource(stream);
    if (!worklet) {
      const node = ctx.createScriptProcessor(4096, 1, 1);
      node.onaudioprocess = (e) => onPcmFrame(downsampleTo16k(
        e.inputBuffer.getChannelData(0), e.inputBuffer.sampleRate));
      _voice.node = node;
    }
    // AudioWorklet / ScriptProcessor 都必须连到 destination 才会被驱动；
    // 中间接 0 增益节点，避免把麦克风原声回放进扬声器造成回声。
    const mute = ctx.createGain();
    mute.gain.value = 0;
    _voice.mute = mute;
    _voice.srcNode.connect(_voice.node);
    _voice.node.connect(mute);
    mute.connect(ctx.destination);
  } catch (e) {
    toast("录音初始化失败：" + (e.message || e));
    stopMic(true);
    return;
  }
  if (btn) {
    btn.classList.add("rec");
    btn.textContent = "⏹";
    btn.title = "录音中，停顿自动出字，再点一下停止并识别剩余内容";
  }
  _updateVoiceHud();
  _voice.hudTimer = setInterval(_updateVoiceHud, 120);
}

function onPcmFrame(ints) {
  if (!_voice.recording || !ints || !ints.length) return;
  const dtMs = ints.length / MIC_SR * 1000;
  const rms = voiceRms(ints);
  _voice.level = rms;
  // 开头 8 帧估计环境噪声底，之后固定（避免把说话声算进噪声里）
  if (_voice.noiseFrames < 8) {
    _voice.noiseSum += rms;
    _voice.noiseFrames++;
    _voice.vad.floor = _voice.noiseSum / _voice.noiseFrames;
  }
  const wasSpeaking = _voice.vad.speaking;
  const step = voiceVadStep(_voice.vad, rms, dtMs, _voice.vad.floor);
  _voice.vad = step.state;
  if (!step.state.speaking && !wasSpeaking) {
    // 未说话：保留最近约 0.35s 前置音频，起段时并进去，防丢首字
    _voice.preRoll.push(ints);
    let n = 0;
    _voice.preRoll.forEach((c) => (n += c.length));
    while (_voice.preRoll.length > 1
           && n - _voice.preRoll[0].length > MIC_SR * 0.35) {
      n -= _voice.preRoll.shift().length;
    }
  } else {
    if (step.start) {
      _voice.seg = _voice.preRoll.slice();
      _voice.preRoll = [];
    }
    _voice.seg.push(ints);
    if (step.cut) flushVoiceSegment();
  }
  if (Date.now() - _voice.startedAt >= VOICE_MAX_SEC * 1000) {
    toast("已到 " + VOICE_MAX_SEC + " 秒上限，自动停止录音");
    stopMic();
  }
}

function flushVoiceSegment() {
  const chunks = _voice.seg;
  _voice.seg = [];
  if (!chunks || !chunks.length) return;
  let total = 0;
  chunks.forEach((c) => (total += c.length));
  if (total < MIC_SR * 0.30) return;   // 太短，多半是咳嗽 / 键盘声
  const pcm = new Int16Array(total);
  let off = 0;
  for (const c of chunks) { pcm.set(c, off); off += c.length; }
  _voice.pending++;
  _updateVoiceHud();
  // 串行提交：多段识别结果必须按说话顺序进输入框
  _voice.asrQueue = _voice.asrQueue
    .then(() => asrSegment(pcm.buffer))
    .catch((e) => toast("识别失败：" + (e && e.message ? e.message : e)))
    .finally(() => {
      _voice.pending = Math.max(0, _voice.pending - 1);
      _voice.done++;
      _updateVoiceHud();
    });
}

async function asrSegment(buffer) {
  const r = await fetch("/api/asr", {
    method: "POST",
    headers: { "Content-Type": "application/octet-stream" },
    body: buffer,
  });
  const d = await r.json().catch(() => ({}));
  if (!r.ok || !d.ok) throw new Error(d.error || ("HTTP " + r.status));
  if (d.text) {
    _voice.hadText = true;
    const input = document.getElementById("input");
    if ((_voice.auto || _voice.autoSend) && d.text.trim()) {
      // 自动发送（独立开关或语音对话模式）：直接发送（在途则排队），不留在输入框
      const txt = d.text.trim();
      // 语音来源标记：随本轮请求携带 voice_from_voice，服务端据此注入
      // 「同音错别字按上下文纠正」指引（⚡ 自动发送不降级 Agent 模式）
      _voice.lastFromVoice = true;
      const _sid = typeof currentSession !== "undefined" && currentSession ? currentSession.id : null;
      if (sessionLiveTasks(_sid).length > 0 || isSessionTaskBusy(_sid)) {
        _voice.autoQueue.push(txt);
        toast("处理中，已排队：" + txt);
      } else if (input) {
        input.value = txt;
        if (typeof autoGrow === "function") autoGrow(input);
        send();
      }
    } else if (input) {
      const sep = input.value && /[A-Za-z0-9]$/.test(input.value)
        && /^[A-Za-z0-9]/.test(d.text) ? " " : "";
      input.value += sep + d.text;
      if (typeof autoGrow === "function") autoGrow(input);
    }
  }
}

function stopMic(silent) {
  const btn = document.getElementById("micBtn");
  const wasRecording = _voice.recording;
  _voice.recording = false;
  if (_voice.hudTimer) { clearInterval(_voice.hudTimer); _voice.hudTimer = null; }
  try { _voice.node && _voice.node.disconnect(); } catch (e) {}
  try { _voice.srcNode && _voice.srcNode.disconnect(); } catch (e) {}
  try { _voice.mute && _voice.mute.disconnect(); } catch (e) {}
  if (_voice.node && _voice.node.port) {
    try { _voice.node.port.onmessage = null; } catch (e) {}
  }
  try { _voice.ctx && _voice.ctx.close(); } catch (e) {}
  if (_voice.stream) _voice.stream.getTracks().forEach((t) => t.stop());
  _voice.node = _voice.srcNode = _voice.mute = _voice.ctx = _voice.stream = null;
  if (btn) {
    btn.classList.remove("rec");
    btn.textContent = "🎤";
    btn.title = "语音输入：点一下开始，停顿自动出字，再点一下停止（结果填入输入框）";
  }
  if (!wasRecording) return;
  if (_voice.seg.length) flushVoiceSegment();   // 收尾：最后一段还没等到静音
  _voice.preRoll = [];
  _updateVoiceHud();
  _voice.asrQueue.then(() => {
    if (_voice.recording) return;             // 用户又开了新一轮
    if (!silent && !_voice.hadText) toast("未识别到语音内容");
    setTimeout(() => { if (!_voice.recording) _updateVoiceHud(); }, 900);
  });
}

function _updateVoiceHud() {
  const hud = document.getElementById("voiceHud");
  if (!hud) return;
  const active = _voice.recording || _voice.pending > 0;
  hud.style.display = active ? "flex" : "none";
  if (!active) return;
  const sec = Math.floor((Date.now() - _voice.startedAt) / 1000);
  const txt = document.getElementById("voiceHudText");
  if (txt) {
    txt.textContent = _voice.recording
      ? "录音 " + formatVoiceClock(sec) + " · 已送出 "
        + (_voice.done + _voice.pending) + " 段"
        + (_voice.pending ? " · 识别中 " + _voice.pending : "")
      : "识别中 " + _voice.pending + " 段 · 已出字 " + _voice.done + " 段";
  }
  const bar = document.getElementById("voiceLevelBar");
  if (bar) bar.style.width = Math.min(100, Math.round(_voice.level / 0.12 * 100)) + "%";
}

const _micBtn = document.getElementById("micBtn");
if (_micBtn) _micBtn.addEventListener("click", toggleMic);
const _voiceHudStop = document.getElementById("voiceHudStop");
if (_voiceHudStop) _voiceHudStop.addEventListener("click", () => stopMic());

// --------------------------- 朗读 / 播放 ---------------------------
function _resetSpeechButton(btn) {
  if (!btn) return;
  btn.textContent = "🔊 朗读";
  btn.title = "朗读这条回复（流式合成；再点一次停止）";
}

function stopSpeech() {
  const play = _voice.play;
  if (!play) return;
  play.done = true;
  _wakeLiveSpeech(play);   // 唤醒增量朗读的帧队列 / 句子泵，别留悬挂 Promise
  if (play.timer) clearTimeout(play.timer);
  try { play.abort && play.abort.abort(); } catch (e) {}
  (play.sources || []).forEach((s) => { try { s.stop(); } catch (e) {} });
  try { play.ctx && play.ctx.close(); } catch (e) {}
  _resetSpeechButton(play.btn);
  if (_voice.play === play) _voice.play = null;
}

function finishSpeech(play) {
  if (!play || play.done) return;
  play.done = true;
  _wakeLiveSpeech(play);
  if (play.timer) clearTimeout(play.timer);
  try { play.ctx && play.ctx.close(); } catch (e) {}
  _resetSpeechButton(play.btn);
  if (_voice.play === play) _voice.play = null;
}

async function* streamVoiceFrames(body) {
  const reader = body.getReader();
  let rest = new Uint8Array(0);
  try {
    for (;;) {
      const part = await reader.read();
      if (part.done) break;
      const parsed = parseVoiceFrames(part.value, rest);
      rest = parsed.rest;
      if (parsed.error) throw new Error(parsed.error);
      for (const f of parsed.frames) yield f;
    }
  } finally {
    try { reader.releaseLock(); } catch (e) {}
  }
}

// 逐帧解码并按时间轴排队：句与句之间不留空隙，首帧到就开始出声
async function playSpeechFrames(play, frames) {
  const AC = window.AudioContext || window.webkitAudioContext;
  if (!AC) throw new Error("浏览器不支持 Web Audio");
  const ctx = new AC();
  play.ctx = ctx;
  try { await ctx.resume(); } catch (e) {}
  let nextStart = ctx.currentTime + 0.02;
  let count = 0;
  for await (const frame of frames) {
    if (play.done || _voice.play !== play) return;
    const ab = frame.buffer.slice(frame.byteOffset,
                                  frame.byteOffset + frame.byteLength);
    play.frames.push(ab);
    let buf = null;
    // decodeAudioData 会 detach 传入的 buffer，必须传副本，原件留作缓存
    try { buf = await ctx.decodeAudioData(ab.slice(0)); }
    catch (e) { continue; }
    if (play.done || _voice.play !== play) return;
    const src = ctx.createBufferSource();
    src.buffer = buf;
    src.connect(ctx.destination);
    const at = Math.max(ctx.currentTime + 0.01, nextStart);
    try { src.start(at); } catch (e) { continue; }
    nextStart = at + buf.duration;
    play.sources.push(src);
    count++;
    play.btn.title = "正在朗读（第 " + count + " 句，点一下停止）";
  }
  if (play.done || _voice.play !== play) return;
  if (!count) throw new Error("没有可播放的音频");
  // 增量朗读按句请求、文本随生成变化，整段缓存 key 不成立，不能污染本地 LRU
  if (play.frames.length && play.key && !play.live) {
    _voice.cache.set(play.key, play.frames.slice());
    while (_voice.cache.size > 12) {
      _voice.cache.delete(_voice.cache.keys().next().value);
    }
  }
  const waitMs = Math.max(0, (nextStart - ctx.currentTime) * 1000 + 150);
  await new Promise((res) => { play.timer = setTimeout(res, waitMs); });
  if (!play.done) finishSpeech(play);
}

async function speakBubble(btn, getTextFn) {
  if (_voice.play && _voice.play.btn === btn) { stopSpeech(); return; }
  if (_voice.play) stopSpeech();   // 切到另一条消息：旧按钮先复位
  let raw = "";
  try { raw = getTextFn ? getTextFn() : ""; } catch (e) {}
  const text = cleanSpeechText(raw);
  if (!text) { toast("没有可朗读的文本"); return; }
  const key = _voice.engine + "|" + _voice.edgeVoice + "|"
    + _voice.speed + "|" + text;
  const play = {
    btn: btn, key: key, token: ++_voice.token,
    abort: new AbortController(), ctx: null, sources: [], frames: [],
    timer: null, done: false,
  };
  _voice.play = play;
  btn.textContent = "⏹ 停止";
  btn.title = (_voice.loading && !_voice.ready)
    ? "语音模型加载中，请稍候…" : "正在合成，点一下停止";
  try {
    const cached = _voice.cache.get(key);
    if (cached && cached.length) {
      await playSpeechFrames(play, cached[Symbol.iterator]());
      return;
    }
    const r = await fetch("/api/tts", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text: text,
                             speed: _voice.speed, stream: 1 }),
      signal: play.abort.signal,
    });
    if (!r.ok) {
      const d = await r.json().catch(() => ({}));
      throw new Error(d.error || ("HTTP " + r.status));
    }
    const ctype = r.headers.get("Content-Type") || "";
    if (r.body && ctype.indexOf("octet-stream") >= 0) {
      await playSpeechFrames(play, streamVoiceFrames(r.body));
    } else {
      // 旧服务端忽略 stream 参数时返回整段 WAV，同样走播放队列
      const ab = await r.arrayBuffer();
      await playSpeechFrames(play, [new Uint8Array(ab)][Symbol.iterator]());
    }
  } catch (e) {
    if (play.done || play.abort.signal.aborted || _voice.play !== play) return;
    // 流式一帧都没到：退回整段合成（兼容老后端 / 代理截断流）
    if (!play.frames.length) {
      try {
        const r2 = await fetch("/api/tts", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ text: text,
                                 speed: _voice.speed }),
          signal: play.abort.signal,
        });
        if (r2.ok) {
          const ab = await r2.arrayBuffer();
          await playSpeechFrames(play, [new Uint8Array(ab)][Symbol.iterator]());
          return;
        }
      } catch (e2) { /* 落到统一报错 */ }
    }
    toast("朗读失败：" + (e && e.message ? e.message : e));
    finishSpeech(play);
  }
}

// --------------------------- 增量朗读：边生成边合成边播 ---------------------------
// 🔊 自动朗读 / 🎧 语音对话模式 打开时，delta 按句切块，每块立刻 POST
// /api/tts?stream=1；音频帧进同一个 play 的 Web Audio 时间轴，首句到即出声。
// 一个 play 贯穿整轮（单个 AudioContext，句间不留缝）；句子请求串行发送，
// 与服务端 _TTS_LOCK 保护的单引擎实例对齐，不做无意义的并发。
function _wakeLiveSpeech(play) {
  const L = play && play.live;
  if (!L) return;
  if (L.waitFrame) { const f = L.waitFrame; L.waitFrame = null; f(); }
  if (L.waitSentence) { const f = L.waitSentence; L.waitSentence = null; f(); }
}

function _liveSpeechFrames(play) {
  const L = play.live;
  return (async function* () {
    for (;;) {
      if (play.done || _voice.play !== play) return;
      if (L.frames.length) { yield L.frames.shift(); continue; }
      if (L.ended) return;
      await new Promise((res) => { L.waitFrame = res; });
    }
  })();
}

async function _fetchLiveSentence(play, text) {
  const body = cleanSpeechText(text);
  if (!body) return;
  const r = await fetch("/api/tts", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ text: body,
                           speed: _voice.speed, stream: 1 }),
    signal: play.abort.signal,
  });
  if (!r.ok) throw new Error("HTTP " + r.status);
  const ctype = r.headers.get("Content-Type") || "";
  if (r.body && ctype.indexOf("octet-stream") >= 0) {
    for await (const f of streamVoiceFrames(r.body)) {
      if (play.done || _voice.play !== play) return;
      play.live.frames.push(f);
      _wakeLiveSpeech(play);
    }
  } else {
    // 旧服务端忽略 stream 时返回整段 WAV
    const ab = await r.arrayBuffer();
    if (play.done || _voice.play !== play) return;
    play.live.frames.push(new Uint8Array(ab));
    _wakeLiveSpeech(play);
  }
}

async function _liveSpeechPump(play) {
  const L = play.live;
  let failed = 0;
  for (;;) {
    if (play.done || _voice.play !== play) return;
    if (L.sentences.length) {
      const s = L.sentences.shift();
      try { await _fetchLiveSentence(play, s); }
      catch (e) { if (!play.abort.signal.aborted) failed++; }
      continue;
    }
    if (L.flushed) break;
    await new Promise((res) => { L.waitSentence = res; });
  }
  L.ended = true;                 // 所有帧都已入队，播放队列可以正常收尾
  _wakeLiveSpeech(play);
  if (failed && !play.done) toast("朗读：" + failed + " 句合成失败已跳过");
}

function _startLiveSpeech(S) {
  if (_voice.play && !_voice.play.done) {
    if (_voice.play.live) stopSpeech();   // 上一条自动朗读：让位给最新回复
    else { S.disabled = true; return; }   // 用户手动点的朗读：不抢声音
  }
  const play = {
    btn: document.createElement("button"), key: null, token: ++_voice.token,
    abort: new AbortController(), ctx: null, sources: [], frames: [],
    timer: null, done: false,
    live: { frames: [], sentences: [], waitFrame: null, waitSentence: null,
            flushed: false, ended: false },
  };
  _voice.play = play;
  S.play = play;
  play.btn.title = "正在朗读（边生成边播，点一下停止）";
  playSpeechFrames(play, _liveSpeechFrames(play)).catch((e) => {
    if (!play.done && _voice.play === play) {
      toast("朗读失败：" + (e && e.message ? e.message : e));
      finishSpeech(play);
    }
  });
  _liveSpeechPump(play).catch(() => {
    play.live.ended = true;
    _wakeLiveSpeech(play);
  });
}

function feedLiveSpeech(acc) {
  if (!(_voice.auto || _voice.autoRead)) return;
  let S = acc.speech;
  if (!S) {
    S = acc.speech = { sentLen: 0, buf: "", first: true, play: null,
                       disabled: false, flushed: false };
  }
  if (S.disabled || S.flushed) return;
  // 以 acc.text（而非本次 delta）为准：切走会话期间累积的正文，切回后
  // 第一个 delta 会自动把差额补进队列，不会漏读。
  if (S.sentLen > acc.text.length) S.sentLen = acc.text.length;
  const added = acc.text.slice(S.sentLen);
  if (!added) return;
  S.sentLen = acc.text.length;
  S.buf += added;
  const cut = splitSpeechChunks(S.buf, S.first);
  S.buf = cut.rest;
  if (!cut.chunks.length) return;
  if (!S.play) _startLiveSpeech(S);
  if (!S.play || S.play.done) return;
  for (const c of cut.chunks) S.play.live.sentences.push(c);
  S.first = false;
  _wakeLiveSpeech(S.play);
}

function abortLiveSpeech(acc) {
  // delta_retract：工具轮里被撤回的「答案」不该继续念。停掉当前朗读，
  // 撤回后的前缀视为已处理，后续最终答案从新长度起算，不重读旧内容。
  const S = acc.speech;
  if (!S) return;
  if (S.play && _voice.play === S.play && !S.play.done) stopSpeech();
  acc.speech = { sentLen: acc.text.length, buf: "", first: true, play: null,
                 disabled: false, flushed: false };
}

function flushLiveSpeech(acc) {
  const S = acc.speech;
  if (!S || !S.play || S.flushed) return;
  S.flushed = true;
  if (S.sentLen < acc.text.length) {
    S.buf += acc.text.slice(S.sentLen);
    S.sentLen = acc.text.length;
    const cut = splitSpeechChunks(S.buf, S.first);
    S.buf = cut.rest;
    for (const c of cut.chunks) {
      if (S.play.done) break;
      S.play.live.sentences.push(c);
    }
  }
  if (cleanSpeechText(S.buf).trim() && !S.play.done) {
    S.play.live.sentences.push(S.buf);   // 末尾没有标点的残句也要读
  }
  S.buf = "";
  S.play.live.flushed = true;
  _wakeLiveSpeech(S.play);
}
