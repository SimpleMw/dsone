// ==== app-core.js (split from app.js, lines 1-428) ====
// ---- 访问 token（手机 / 局域网访问）：后端启用 CHAT_TOKEN 时，所有 /api/* 请求必须携带 ----
// 优先级：URL ?token=*** 一次性，随后从地址栏移除）> localStorage > 门内手动输入。
// 门在 /api/config 探测返回 401 时显示；输入成功后整页重载，本地 127.0.0.1 无 token 时零感知。
(function () {
  const LS_KEY = "dsone_token";
  const gate = document.getElementById("tokenGate");
  const input = document.getElementById("tokenInput");
  const err = document.getElementById("tokenErr");
  const okBtn = document.getElementById("tokenOkBtn");
  // 注意：即使页面没有 token 门（如 swarm.html 旧版），fetch/XHR 注入与
  // ?token=*** 逻辑也必须生效——否则独立页面所有 /api/* 请求 401。

  // 给所有 fetch / XHR 请求统一注入 token（本前端无其它请求通道）
  const origFetch = window.fetch;
  window.fetch = function (input, init) {
    const t = localStorage.getItem(LS_KEY);
    if (t) {
      init = init || {};
      const headers = new Headers(init.headers || (input && input.headers) || {});
      if (!headers.has("X-DSone-Token")) headers.set("X-DSone-Token", t);
      init.headers = headers;
    }
    return origFetch.call(this, input, init);
  };
  const origOpen = XMLHttpRequest.prototype.open;
  XMLHttpRequest.prototype.open = function () {
    this._dsoneToken = localStorage.getItem(LS_KEY);
    return origOpen.apply(this, arguments);
  };
  const origSend = XMLHttpRequest.prototype.send;
  XMLHttpRequest.prototype.send = function () {
    if (this._dsoneToken) this.setRequestHeader("X-DSone-Token", this._dsoneToken);
    return origSend.apply(this, arguments);
  };

  // URL ?token=*** 一次性，随后从地址栏移除
  try {
    const q = new URLSearchParams(location.search);
    if (q.has("token")) {
      const t = q.get("token");
      if (t) localStorage.setItem(LS_KEY, t);
      q.delete("token");
      const qs = q.toString();
      history.replaceState(null, "", location.pathname + (qs ? "?" + qs : ""));
    }
  } catch (e) { /* ignore */ }

  function showGate(msg) {
    if (gate) {
      gate.style.display = "flex";
      if (msg && err) err.textContent = msg;
      try { input.focus(); } catch (e) { /* ignore */ }
    } else if (msg) {
      // 无门页面（如 swarm.html）：退化为 toast 提示
      try { if (typeof toast === "function") toast(msg, "err"); } catch (e) { /* ignore */ }
    }
  }
  function submit() {
    if (!input) return;
    const t = (input.value || "").trim();
    if (!t) { if (err) err.textContent = "请输入 token"; return; }
    localStorage.setItem(LS_KEY, t);
    location.reload();
  }
  if (okBtn) okBtn.addEventListener("click", submit);
  if (input) input.addEventListener("keydown", (e) => { if (e.key === "Enter") submit(); });

  // 探测：401 = token 无效/缺失 → 显示门；其它情况不拦截（页面自身请求会自行报错）。
  // 必须走包装后的 fetch（自动注入 localStorage 里的 X-DSone-Token）：
  // 若直接用 origFetch，服务端启用 CHAT_TOKEN 后探测永远 401，每次刷新页面
  // 都会重新弹 token 门，表现为"输入正确 token 也一直 401"。
  (async function probe() {
    try {
      const r = await fetch("/api/config", { cache: "no-store" });
      if (r.status === 401) showGate("访问 token 无效或缺失（401）");
    } catch (e) { /* 网络不可达：不拦截 */ }
  })();
})();

let SYSTEM_PROMPT = "你是一个简洁、友好、专业的中文助手。"; // 启动后从后端 /api/prompt 拉取真实提示词覆盖
const SYSTEM_MSG_ID = "sys"; // 系统消息固定 id：保证后端按 id 去重合并时不会把 system 堆叠成多条
const logEl = document.getElementById("log");
const inputEl = document.getElementById("input");
const sendBtn = document.getElementById("sendBtn");
const stopBtn = document.getElementById("stopBtn");
const steerBtn = document.getElementById("steerBtn");
const typingEl = document.getElementById("typing");
const toastEl = document.getElementById("toast");
let messages = [{ id: SYSTEM_MSG_ID, role: "system", content: SYSTEM_PROMPT, include_in_context: true }];
let lastUsage = null;    // 最近一次 token 用量（对话/任务共用显示）

// ---- 流式实时指标（输出速度 / 缓存命中率）----
// 后端只在整个流结束时才发 usage（含 timings），所以生成过程中的实时速度
// 由前端按 delta 估算；命中率先显示上一轮，本轮 usage 一到达立刻切成实测值。
let live = null;         // { startedAt, firstDeltaAt, lastAt, estTokens, chars, hitReady, frozen }
let lastSpeed = null;    // 上一轮的平均输出速度 tok/s（前端估算，无服务端 timings 时兜底）
let liveTimer = null;    // 定时刷新：模型停顿时速度也要跟着降下来
const LIVE_TICK_MS = 250;
const LIVE_CJK = /[\u3040-\u30FF\u3400-\u4DBF\u4E00-\u9FFF\uF900-\uFAFF\uAC00-\uD7AF]/g;

let controller = null;   // 当前请求的 AbortController
let currentReqId = null; // 当前请求 ID
const tasks = new Map(); // reqId -> { controller, acc, bubble }：支持同会话并行多个对话任务

// 会话代次：切换 / 新建 / 清空会话时递增并中断在途流。
// 旧流的 SSE 事件、usage、workspace 事件与 finally 落盘一律丢弃，
// 否则会把上一个会话的回复和指标带进新会话甚至写脏新工作空间。
let generationToken = 0;
// 硬中断：终止在途流（用户点停止 / 刷新前的兜底）。abort 会让后端把
// 已生成部分当最终答案落盘，只用于"确实要停"的场景。
function abortActiveStreams() {
  generationToken++;
  try {
    for (const t of tasks.values()) {
      try { t.controller.abort(); } catch (e) { /* 可能已结束 */ }
    }
    tasks.clear();
  } catch (e) { /* ignore */ }
  try { if (controller) controller.abort(); } catch (e) { /* ignore */ }
  controller = null;
  taskBusySessions.clear();
  taskBusy = false;
  try { stopLiveTimer(); } catch (e) { /* ignore */ }
  try { resetLive(); } catch (e) { /* ignore */ }
  lastUsage = null;
  try { syncSendBtn(); } catch (e) { /* ignore */ }
}
// 软挂起：切换会话时只用。递增 generationToken 让旧流的事件不再写当前
// 页面 UI（handleChunk / 收尾分支都按 token 判），但**不 abort 连接**——
// 后端继续生成并照常落盘到原会话，切回去时读到的是完整回答。
function suspendActiveStreams() {
  generationToken++;
  // 只软挂起 UI：不清 tasks / 不 abort 连接，也不清其它会话的子任务执行态
  // （taskBusySessions 按会话记录，切走后原会话仍在后台跑）
  try { stopLiveTimer(); } catch (e) { /* ignore */ }
  try { syncSendBtn(); } catch (e) { /* ignore */ }
  // 注意：tasks 不 clear、controller 不 abort——流在后台保活
}
// currentWs 已移除：工作空间根由 currentProject 持有，会话由 currentSession 持有
let currentSessionId = null; // 当前上下文会话 id（归档后换新，由后端返回）
// 工作空间树 / 会话（工作空间=文件夹地址，会话=容器里按时间命名的文件夹）
let currentProject = null;  // {path, name, external, ...}
let currentSession = null;   // {id, name}
let treeData = [];           // [{path, name, external, sessions:[...]}]

// ---- 任务分解执行（run_tasks 自动拆分）----
let taskBubbles = {};        // 执行序号 -> 该任务的助手气泡
let taskAcc = {};            // 执行序号 -> 该任务已累积的文本
let taskCards = {};          // 执行序号 -> 面板中的任务卡片（用于更新状态）
let taskStopBtns = {};       // 执行序号 -> 该任务专属“停止”按钮（仅并行/进行中任务有）
let taskGroupBlocks = {};    // group 编号 -> 分栏对话块 DOM（同一批次的任务左右并排）
let taskCols = {};           // 执行序号 -> 该任务所属分栏列 DOM（含 _body / _status）
let currentExecTasks = [];   // 本次执行的任务清单（前端自己的分组依据：index -> task，含 group）
// 子任务分栏块的容器（会话流内的“过程区”）。收到 tasks_plan 时插进**父气泡行的
// .col 内**、紧跟 run_tasks 工具卡片之后、汇总气泡之前 —— 位置在这一刻就定死，
// 保证阅读顺序恒为
//   用户提问 → ⚡ run_tasks 拆分卡片 → ⚡ 子任务明细 → 🤖 汇总答案
// 旧版把容器 append 到会话流顶层再挪动父行，导致明细区跑到 run_tasks 卡片上面；
// 直接 append 分栏块到父气泡之下则会出现“汇总在上、明细在下”的倒序（另一个历史 bug）。
let taskGroupHolder = null;
let taskBusy = false;        // 是否有会话在执行子任务（run_tasks 自动拆分路径）；聚合展示用
// 子任务执行态按会话维度记录：会话 A 跑 run_tasks 时，会话 B 仍可正常发送
const taskBusySessions = new Set();
function setTaskBusy(sid, busy) {
  if (busy) taskBusySessions.add(sid);
  else taskBusySessions.delete(sid);
  taskBusy = taskBusySessions.size > 0;
}
function isSessionTaskBusy(sid) {
  return sid != null ? taskBusySessions.has(sid) : taskBusySessions.size > 0;
}
// 取指定会话的在途流；sid == null 时返回全部在途流（全局视图用）
function sessionLiveTasks(sid) {
  return Array.from(tasks.values()).filter((t) =>
    t && t.acc && !t.acc.completed && !t.acc.stopped && !t.acc.errored &&
    (sid == null || t.acc._sessionId === sid));
}
let agentSplitReqId = null;   // 本次拆分的请求 id（tasks_plan 下发）：分栏列「停止」按钮单任务取消用
// 多 Agent 编排（orchestrate）黑板面板状态：
// orchPanel = 面板 DOM（未创建为 null）；orchTidByIndex = task_index → 黑板任务 id
let orchPanel = null;
let orchTidByIndex = {};

// 带 task_index 的 SSE 事件属于“并行子任务”（run_tasks 拆分执行），
// 统一走 handleTaskChunk 的分栏渲染；无 task_index 的同名事件属于父任务本身。
const TASK_EVENT_TYPES = new Set([
  "task_start", "task_done", "task_continue", "agent_continue", "delta", "delta_retract",
  "reasoning", "tool_call", "tool_result", "tool_progress", "file_diff", "error",
  "approval_required", "approval_resolved", "stall_warning", "budget_extended",
  "context", "steering_applied",
]);

// ---- 模型配置（model_id / api_base / api_key）----
const CONFIG_KEY = "chat_model_config";
let modelConfig = null;  // {model_id, api_base, api_key, disable_thinking}，随每次 /api/chat 发送

// 主流服务商预设（全部为 OpenAI 兼容 /v1 协议，端点来自各家官方文档）：
// 选中后自动填入 api_base + 推荐 model_id，api_key 仍需手动填写。
// 注意：Anthropic 原生 Messages API 不兼容本协议，未列入；需要 Claude 时
// 走兼容层（如百炼的 Anthropic 兼容端点）或自行适配。
const PROVIDER_PRESETS = [
  // ---- 国内 ----
  { name: "智谱 GLM（bigmodel）", base: "https://open.bigmodel.cn/api/paas/v4", model: "glm-5.4",
    note: "思考内容在 message.reasoning_content（流式 delta 同字段），与本地 qwen 系一致" },
  { name: "DeepSeek", base: "https://api.deepseek.com/v1", model: "deepseek-chat",
    note: "deepseek-chat=V3 对话 / deepseek-reasoner=R1 推理；思考内容走 reasoning_content" },
  { name: "通义千问 Qwen（百炼 DashScope）", base: "https://dashscope.aliyuncs.com/compatible-mode/v1", model: "qwen-max",
    note: "qwen-max / qwen-plus / qwen-turbo / qwen3 系；思考走 extra_body.enable_thinking（本端暂未透传）" },
  { name: "Kimi（Moonshot）", base: "https://api.moonshot.cn/v1", model: "moonshot-v1-128k",
    note: "moonshot-v1-8k/32k/128k 为稳定 ID；kimi-k2 系新模型建议「获取列表」查看" },
  { name: "百度千帆（文心）", base: "https://qianfan.baidubce.com/v2", model: "ernie-4.0-turbo-8k",
    note: "OpenAI 兼容端点 /v2；ernie-4.5 / ernie-4.0 系 ID 建议「获取列表」确认" },
  { name: "腾讯混元 Hunyuan", base: "https://api.hunyuan.cloud.tencent.com/v1", model: "hunyuan-turbo",
    note: "hunyuan-turbo / hunyuan-large / hunyuan-standard；ID 建议「获取列表」确认" },
  { name: "火山方舟（豆包 / DeepSeek）", base: "https://ark.cn-beijing.volces.com/api/v3", model: "",
    note: "model_id 是控制台里的接入点 ID（如 deepseek-v3-xxx），必须「获取列表」选" },
  { name: "讯飞星火 Spark", base: "https://spark-api-open.xf-yun.com/v1", model: "generalv4.0",
    note: "generalv4.0=4.0 Ultra / generalv3.5 / pro-128k；api_key 用 AppId:ApiKey:ApiSecret" },
  { name: "阶跃 StepFun", base: "https://api.stepfun.com/v1", model: "step-2-16k",
    note: "step 系 ID 建议「获取列表」确认" },
  { name: "零一万物 Yi", base: "https://api.lingyiwanwu.com/v1", model: "yi-lightning",
    note: "yi-lightning / yi-medium / yi-large；ID 建议「获取列表」确认" },
  { name: "MiniMax", base: "https://api.minimaxi.com/v1", model: "MiniMax-Text-01",
    note: "旧 abab 系已下线；新模型 ID 建议「获取列表」确认" },
  { name: "硅基流动 SiliconFlow", base: "https://api.siliconflow.cn/v1", model: "deepseek-ai/DeepSeek-V3",
    note: "聚合托管开源模型，ID 带厂商前缀" },
  // ---- 国际 ----
  { name: "OpenAI", base: "https://api.openai.com/v1", model: "gpt-4o", note: "" },
  { name: "Google Gemini（OpenAI 兼容端点）", base: "https://generativelanguage.googleapis.com/v1beta/openai", model: "gemini-2.0-flash",
    note: "走 /v1beta/openai 兼容层；gemini-1.5 / 2.0 系 ID 建议「获取列表」确认" },
  { name: "Groq", base: "https://api.groq.com/openai/v1", model: "llama-3.3-70b-versatile", note: "" },
  { name: "Mistral", base: "https://api.mistral.ai/v1", model: "mistral-large-latest", note: "" },
  { name: "OpenRouter（聚合）", base: "https://openrouter.ai/api/v1", model: "deepseek/deepseek-chat",
    note: "一个 key 调多家模型，ID 格式 厂商/模型" },
  // ---- 本地 ----
  { name: "Ollama（本地）", base: "http://127.0.0.1:11434/v1", model: "", note: "本地 Ollama，model_id 从「获取列表」选" },
  { name: "LM Studio（本地）", base: "http://127.0.0.1:1234/v1", model: "", note: "LM Studio 内置服务器默认端口 1234" },
  { name: "vLLM / llama.cpp（本地）", base: "http://127.0.0.1:8000/v1", model: "", note: "自部署服务，端口按实际改" },
];

// ---- 上下文策略配置（与 config.json 的 context 结构一致）----
const CTX_KEY = "chat_context_config";
let contextConfig = null; // {strategy, truncate:{...}, summary:{...}}

// ---- 采样参数（思考预算 / 正文预算 / temperature）----
// 注意：必须随每次请求发送（见 send）。本地持久化仅用于跨刷新保留，
// 不覆盖「页面即时输入」——页面输入始终优先（readBudget 以页面值为准）。
// 留空 = 不发送（null），由模型 / 服务端配置自适应；仅 temperature 有页面默认值。
const SAMPLING_KEY = "dsone_sampling";
const LEGACY_MAX_TOKENS = 1024;     // 2026-11-08 之前的写死默认值
const SAMPLING_VERSION = 3;         // v3: max_tokens → 思考/正文双预算；v2: 默认 10240

// ---- 服务端配置（/api/config）缓存：model / context / tools 共用，仅拉取一次 ----
let _serverConfigCache = null;
async function getServerConfig() {
  if (_serverConfigCache) return _serverConfigCache;
  try { _serverConfigCache = await (await fetch("/api/config")).json(); }
  catch (e) { _serverConfigCache = {}; }
  return _serverConfigCache;
}

// ---- Agent 工具：本会话“启用”开关（按工具名存储，localStorage 持久）----
// 面板随服务端 tools.* 动态生成（bash / code / run_tasks / websearch / webfetch，未来新增工具自动出现）：
// 服务端参数（enabled / 超时 / 黑名单 / 根目录 / 搜索接口等）可直接编辑，
// 点「保存」即写入服务端 config.json 并热重载；本会话开关仍是 localStorage 持久，
// 仅对当前浏览器生效。两层都开，工具才会真正挂给模型。
const AGENT_TOOLS_KEY = "agent_tool_states";
let agentToolStates = {}; // { bash: true, ... }

// 工具展示元数据：前端维护「名称 / 说明 / 字段中文标签」映射，未知工具走通用兜底。
// 未来新增 java / maven 等工具，只要服务端 config.json 的 tools.* 出现该 key，
// 面板就会自动列出（label 取元数据，无则回退为 key 本身）。
const TOOL_META = {
  bash: {
    label: "命令执行",
    desc: "项目启动时判定平台并固定一套 POSIX shell：Windows 用 Git Bash、Linux 用 /bin/bash，两端语法一致（ls / cat / grep / 管道 / 重定向），部署到 Linux 时提示词无需改动。执行环境由启动期自动判定，无需手工填写路径；找不到 Git Bash 会明确降级并在系统提示里告知模型。Python / Java 等解释器统一在「代码执行（运行时）」里登记与发现，写 Windows 原生命令或 PowerShell 代码时服务端会在同一个 shell 内桥接。需服务端 tools.bash.enabled 同时为 true 才生效。",
    drivesAgent: true,
    fieldLabels: {
      timeout_seconds: "单条命令超时（秒）",
      max_output_chars: "单条输出截断长度（字符）",
      output_head_ratio: "截断时保留头部比例（尾部留给报错）",
      live_output: "长命令实时输出（推到工具卡片，不回喂模型）",
      live_interval_seconds: "实时输出推送间隔（秒）",
      job_kill_on_close: "关闭 Job 句柄即杀整棵进程树（Windows）",
      max_process_memory_mb: "单进程内存上限 MB（0 = 不限）",
      max_job_memory_mb: "整条命令内存上限 MB（0 = 不限）",
      network_policy: "bash 网络出口策略",
      network_allow_loopback: "严格网络策略下仍放行本机 127.0.0.1",
      network_allow_hosts: "网络白名单主机（每行一条）",
      env_mode: "子进程环境变量模式",
      env_allow: "额外保留的环境变量（每行一条）",
      env_deny: "额外剔除的环境变量（每行一条，支持 XXX*）",
      max_rounds: "单次请求的轮数保险丝（有进展时可自动续期）",
      stall_enabled: "停滞检测总开关（卡住才干预，正常改动不设天花板）",
      stall_threshold: "连续几轮无进展 → 提示模型换策略",
      stall_extension_rounds: "预算将尽且有进展时每次追加轮数（0 = 不续期）",
      stall_max_extensions: "最多自动续期几次",
      stall_hard_block_repeat: "仍打转时拦下与上一轮完全相同的命令",
      blocked_patterns: "命令黑名单（可配置；另有不可配置的危险动词硬拒绝）",
      allowed_prefixes: "命令前缀白名单（空 = 不限）",
      allowed_roots: "允许写入根目录（空 = 仅工作空间，只管写边界）",
      diff_roots: "红绿 diff 独立扫描根（空 = 工作空间 + 会话目录）",
    },
    fieldOptions: {
      network_policy: [
        ["log", "log：只记审计日志（默认）"],
        ["off", "off：不检查"],
        ["ask", "ask：访问内网前先询问"],
        ["deny_private", "deny_private：直接拒绝私网 / 元数据地址"],
      ],
      env_mode: [
        ["filtered", "filtered：剔除密钥类变量（默认）"],
        ["inherit", "inherit：完全继承服务进程环境"],
        ["minimal", "minimal：只保留运行必需白名单"],
      ],
    },
  },
  code: {
    label: "代码执行（运行时）",
    desc: "按运行时 id 执行一段代码或已有脚本，结果与命令执行同结构。运行时放在配置层：新增 Python / Java / Node 环境只加一条记录，不改变工具协议，也不会破坏历史会话的前缀缓存。点「根据地址发现」输入 conda / JDK / Node 安装目录可自动探测可执行文件与版本并追加一条运行时，点「保存」才落盘。需要 shell 管道、Maven 构建等仍用「命令执行」。需服务端 tools.code.enabled 同时为 true 才生效。",
    drivesAgent: true,
    fieldLabels: {
      timeout_seconds: "单段代码超时（秒）",
      max_output_chars: "单段输出截断长度（字符）",
    },
  },
  orchestrate: {
    label: "多 Agent 编排",
    desc: "长任务动态编排：supervisor 循环读黑板→再规划→派 worker，支持多波次依赖、动态改派/纠偏、断点续跑（黑板落盘会话目录）。worker 用真实工具集（bash/code/websearch 等），子任务分栏展示。适合跨阶段、一次拆不完、需共享中间产物的任务；一次性可拆完的并行任务用「任务拆分执行」更省。需服务端 config.json 的 tools.orchestrate.enabled 同时为 true 才生效。",
    drivesAgent: true,
    fieldLabels: {
      max_waves: "波次上限（1~8）",
      max_workers: "单波次并行上限（1~6）",
    },
  },
  run_tasks: {
    label: "任务拆分执行",
    desc: "让 Agent 根据需求自行判断能否拆成多个子任务：能拆则自动并行/分批执行，各子任务分栏展示，完成后综合回答；单一诉求会直接回答、不拆分。需服务端 config.json 的 tools.run_tasks.enabled 同时为 true 才生效。",
    drivesAgent: true, // 与 bash 一样驱动 agent 模式（开启后对话走工具调用循环）
    fieldLabels: {
      max_tasks: "单次拆分任务数上限",
    },
  },
  websearch: {
    label: "网页搜索",
    desc: "让 Agent 联网查资料：主源默认走自建 SearXNG（/search?format=json，JSON 被禁用时自动解析 HTML 结果页），主源失败或 0 结果时按「备用源」自动回退到 Bing / DuckDuckGo 直连。只返回标题 / 链接 / 摘要，不改本机文件；失败时会把每个源的真实原因（上游引擎超时 / 连接失败 / 解析不到结果）回喂模型。需服务端 config.json 的 tools.websearch.enabled 与本会话开关同时为 true 才生效。展开后点「测试搜索」可一键自检当前配置。",
    drivesAgent: true, // 只开搜索也要进入 agent loop，否则模型拿不到工具
    fieldOptions: {
      provider: [
        ["searxng", "SearXNG（自建，推荐）"],
        ["bing", "Bing 直连（免 key，国内可达）"],
        ["duckduckgo", "DuckDuckGo lite（旧版）"],
      ],
    },
    fieldLabels: {
      enabled: "服务端总开关",
      provider: "主搜索源",
      endpoint: "主源服务地址（SearXNG 填 http://IP:端口，留空用内置）",
      engines: "SearXNG 引擎白名单（逗号分隔，留空用服务端默认）",
      language: "搜索语言（如 zh-CN，留空用默认）",
      fallback: "备用源（逗号分隔：bing / duckduckgo，留空不回退）",
      max_results: "单次搜索结果数上限",
      timeout_seconds: "单源请求超时（秒）",
    },
  },
  webfetch: {
    label: "网页抓取",
    desc: "让 Agent 读取已知网址的正文：websearch 找链接，webfetch 打开选中的 url，把 HTML 转成纯文本（保留标题、段落、列表与链接）回喂模型。默认拒绝 127.0.0.1 / 192.168.x 等内网与本机地址（防 SSRF），需要抓自建服务时把「允许内网地址」打开；响应体与正文都有上限，不会把超长页面灌满上下文。只支持网页 / 文本 / JSON 等文本类型，PDF 与图片会明确报错。需服务端 config.json 的 tools.webfetch.enabled 与本会话开关同时为 true 才生效。HTTPS 证书校验默认开启，遇到代理 / 内网网关自签证书报错时可临时关闭 verify_ssl（仅限可信网络）。展开后点「测试抓取」可一键自检当前配置。",
    drivesAgent: true,
    fieldLabels: {
      enabled: "服务端总开关",
      max_chars: "回喂正文上限（字符）",
      timeout_seconds: "单次抓取超时（秒）",
      max_bytes: "响应体读取上限（字节）",
      max_redirects: "最大跳转次数（逐跳校验内网）",
      allow_private: "允许抓取内网 / 本机地址（关闭更安全）",
      verify_ssl: "校验 HTTPS 证书（仅代理 / 自签环境临时关）",
    },
  },
  memory: {
    label: "长期记忆",
    desc: "跨会话长期记忆：读写 ~/.dsone/memory/ 下的主题笔记（markdown）。用户表达稳定偏好 / 项目约定时写入，回答涉及偏好或历史约定前先查。纯本地文件，不联网。需服务端 tools.memory.enabled 与本会话开关同时为 true 才生效。",
    drivesAgent: false,
    fieldLabels: {
      enabled: "服务端总开关",
      max_content_chars: "read/search 单次回喂模型的最大字符数",
    },
  },
  schedule_task: {
    label: "定时任务",
    desc: "管理定时任务：创建到点自动执行的 agent 任务（cron 表达式或固定间隔），也可修改 / 启停 / 删除 / 列出。到点在目标会话自动触发一轮完整 agent 回合，结果经前端任务面板送达。用户说\"每天提醒我 / 每隔 X 做某事\"时用。需服务端 tools.schedule_task.enabled 与本会话开关同时为 true 才生效。",
    drivesAgent: false,
    fieldLabels: {
      enabled: "服务端总开关",
      max_jobs_per_workspace: "单工作空间任务数上限",
    },
  },
  search_history: {
    label: "历史会话检索",
    desc: "让 Agent 按关键词翻找所有工作空间的历史会话（含已归档）：匹配会话名、归档摘要与消息正文，返回会话名、所在工作空间、是否已归档、摘要与命中片段。纯本地只读，不联网、不改文件。归档后的会话文件仍留在磁盘上，用户问「以前聊过什么 / 之前那个结论」时用它找回，不必重做。需服务端 tools.search_history.enabled 与本会话开关同时为 true 才生效。",
    drivesAgent: true,
    fieldLabels: {
      enabled: "服务端总开关",
      max_results: "单次搜索回喂的最大结果数",
      max_snippet_chars: "命中片段回喂长度（字符）",
    },
  },
};

function loadAgentToolStates() {
  try { agentToolStates = JSON.parse(localStorage.getItem(AGENT_TOOLS_KEY)) || {}; }
  catch (e) { agentToolStates = {}; }
  // 兼容旧版的 toolBash 开关记忆
  if (localStorage.getItem("tool_bash_enabled") !== null && agentToolStates.bash === undefined) {
    agentToolStates.bash = localStorage.getItem("tool_bash_enabled") === "1";
  }
  // 所有 Agent 工具默认开启（首次使用）：未手动切换过的 key 一律置 true
  const DEFAULT_ON = ["bash", "code", "run_tasks", "orchestrate", "websearch", "webfetch",
    "search_history", "memory", "schedule_task"];
  let changed = false;
  DEFAULT_ON.forEach(k => {
    if (agentToolStates[k] === undefined) {
      agentToolStates[k] = true;
      changed = true;
    }
  });
  if (changed) saveAgentToolStates();

}
function saveAgentToolStates() {
  localStorage.setItem(AGENT_TOOLS_KEY, JSON.stringify(agentToolStates));
}
// 是否走 Agent 工具调用循环：只看 TOOL_META 里标记 drivesAgent 的**内置工具**。
// 旧实现遍历整张 agentToolStates 表，把 mcp / skills 这类非工具项也算进去，
// 且 run_tasks 默认开 —— 结果关掉任意一个工具，agent 模式照样进，
// 开关看起来完全不起作用。
function getUseTools() {
  return Object.keys(TOOL_META).some(
    k => TOOL_META[k].drivesAgent && agentToolStates[k] === true);
}
// 逐工具本会话状态，随 /api/chat 发给服务端。服务端据此与 config.json 的
// 总开关做 AND，真正决定本轮挂哪些 schema（旧版前端根本没传，卡片开关只是装饰）。
function getToolStates() {
  const out = {};
  Object.keys(TOOL_META).forEach(k => { out[k] = agentToolStates[k] === true; });
  return out;
}
// 徽标不只说「本会话：开」，还要说清最终是否真的生效。
function toolChipText(key, srvOn) {
  if (agentToolStates[key] !== true) return "本会话：关";
  return srvOn ? "本会话：开 · 生效中" : "本会话：开 · 未生效（服务端关）";
}

