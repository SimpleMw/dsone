// ---- 访问 token（手机 / 局域网访问）：后端启用 CHAT_TOKEN 时，所有 /api/* 请求必须携带 ----
// 优先级：URL ?token=*** 一次性，随后从地址栏移除）> localStorage > 门内手动输入。
// 门在 /api/config 探测返回 401 时显示；输入成功后整页重载，本地 127.0.0.1 无 token 时零感知。
(function () {
  const LS_KEY = "dsone_token";
  const gate = document.getElementById("tokenGate");
  const input = document.getElementById("tokenInput");
  const err = document.getElementById("tokenErr");
  const okBtn = document.getElementById("tokenOkBtn");
  if (!gate) return; // 页面结构变化时静默跳过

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
    gate.style.display = "flex";
    if (msg) err.textContent = msg;
    try { input.focus(); } catch (e) { /* ignore */ }
  }
  function submit() {
    const t = (input.value || "").trim();
    if (!t) { err.textContent = "请输入 token"; return; }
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
  taskBusy = false;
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
let taskBusy = false;        // 是否正在执行子任务（run_tasks 自动拆分路径）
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

async function send() {
  const text = inputEl.value.trim();
  if (!text) return;
  // 同一会话一次只跑一条对话。之前刻意放开并发「支持并行发送多个任务」，
  // 但两条流会基于同一份历史各自生成、各自 finally 落盘：user 消息与工具
  // 轨迹交错、前缀缓存分叉，且后完成的会把对方的顺序打乱。run_tasks 的
  // 并行子任务是在**单条请求内部**跑的，不受这里影响。
  // 判定按**会话维度**：tasks / taskBusy 是全局的（切会话时刻意挂起保活，
  // 见 suspendActiveStreams），若只看全局非空，会把「新会话的首条消息」
  // 误当成旧会话在途回合的引导投出去（历史 bug：新会话发消息=补充）。
  const curSid = currentSession ? currentSession.id : null;
  const liveEntries = () => Array.from(tasks.values())
    .filter((t) => t.acc && !t.acc.completed && !t.acc.stopped && !t.acc.errored);
  const inFlight = liveEntries().filter((t) => t.acc._sessionId === curSid);
  if (inFlight.length > 0) {
    // 回合内引导：当前会话有在途 /api/chat 时，输入不再被丢弃，也不新建请求
    // （服务端同会话互斥会 409，且新建请求会让历史分叉、打废 KV 前缀）。
    // 走独立 POST /api/steer 投进当前回合的邮箱，Agent 在轮边界注入。
    await sendSteering(text, inFlight[inFlight.length - 1]);
    return;
  }
  if (taskBusy || liveEntries().length > 0) {
    // 任务执行 / 规划中（含其它会话的在途流，挂起保活中）：输入不丢弃，
    // 保留在输入框里，空闲后再发送即可。
    toast("上一条正在执行，内容已保留，完成后再点发送即可", "warn");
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
        // MCP / Skills 各自的本会话独立开关：显式关掉时不挂对应工具（未设置 = 开）
        use_mcp: agentToolStates.mcp !== false,
        use_skills: agentToolStates.skills !== false,
      }),
      signal: controller.signal,
    });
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
      taskBusy = false;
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
//   · _voice.autoSend  输入区「⚡ 自动发送」：ASR 断句后直接发送，不发 voice_mode，
//                      Agent 模式（工具/思考）完整保留；
//   · _voice.autoRead  顶栏「🔊 自动朗读」：回复完成自动朗读（任何来源的回复都读）；
//   · _voice.auto      原「🎧 语音对话模式」保留：三件事一起开（含 voice_mode 降级）。
// 两个独立开关持久化到 localStorage（刷新后保留，默认关）；🎧 是本会话总模式，
// 不落盘，开启时两个独立开关视为「生效中」一起高亮，退出后恢复各自偏好。
// 注意：initVoiceAutoToggles() 必须在文件末尾 const _voice 定义之后调用；_voice 是
// const，提前访问会触发暂时性死区（TDZ）报错，直接中断整个 app.js 的顶层执行。
function _paintVoiceToggle(b, on) {
  if (!b) return;
  b.classList.toggle("on", on);
  b.style.background = on ? "#1d4ed8" : "";
  b.style.color = on ? "#fff" : "";
}
function _voicePref(k, on) {
  try { localStorage.setItem("dsone_voice_" + k, on ? "1" : "0"); } catch (e) {}
}
function _readVoicePref(k) {
  try { return localStorage.getItem("dsone_voice_" + k) === "1"; } catch (e) { return false; }
}
// 三个按钮统一绘制：🎧 开启时两个独立开关按「生效中」高亮，避免显示与实际行为矛盾。
// 只读 _voice，不改 localStorage 里的独立偏好。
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
  _paintVoiceToggles();
}
const _voiceAutoBtn = document.getElementById("voiceAutoBtn");
if (_voiceAutoBtn) _voiceAutoBtn.addEventListener("click", () => setVoiceAuto(!_voice.auto));
// initVoiceAutoToggles() 的调用放在 const _voice 定义之后（本文件语音段），见上方说明。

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
  if (!sessId || tasks.size > 0) return;   // 本页面已有在途流，无需重连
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
    handleTasksPlan(obj, bubble);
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
    if (obj.reason === "max_rounds") {
      setTaskStatusSafe(obj.stalled
        ? "⚠ 反复没有新进展，已基于已执行步骤收尾"
        : "⚠️ 已达轮数保险丝，以下为基于已执行步骤的总结");
    }
    // 最终答案的长度截断状态：服务端默认不做自动续写，只提示用户显式发送「继续」
    if (obj.unfinished === true) {
      showTruncNote(bubble,
        "⚠️ 本轮未形成结论，完整输出已移到上方思考块——发送“继续”可接续");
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
          if (_inp && !_voice.recording && tasks.size === 0 && !taskBusy) {
            _inp.value = _nxt;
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
  const locked = tasks.size > 0 || taskBusy;
  // 忙时不禁用发送按钮：Agent 回合点击会走补充引导（steer），任务/规划回合
  // 点击则保留输入并提示等待。禁用只会让用户误以为输入被丢弃。
  sendBtn.disabled = false;
  sendBtn.classList.toggle("send-pending", locked);
  sendBtn.title = locked ? "上一条对话正在执行：Agent 回合可点补充引导；任务执行中请等完成后再发送" : "";
  if (steerBtn) {
    // 补充按钮：仅在有在途 Agent 回合时出现（chat 模式无轮边界，服务端不注册邮箱）
    steerBtn.style.display = tasks.size > 0 ? "inline-block" : "none";
    const t = Array.from(tasks.values()).pop();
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
  if (tasks.size > 0 || taskBusy) { renderLiveStatus(); return; }
  let s = "✓ 就绪";
  if (lastUsage && lastUsage.input_tokens != null) {
    s += " · 输入 " + lastUsage.input_tokens +
      " · 输出 " + (lastUsage.output_tokens ?? 0) + " tokens";
  }
  s += statusMetricsSuffix();
  typingEl.textContent = s;
  typingEl.title = liveStatusTitle();
}

// ===================== 工具调用卡片（Agent 模式） =====================
// 以下 *_In(root, ...) 系列以“容器元素”为渲染目标：
//   - 对话场景 root = 助手气泡的父列（.msg .col）；
//   - 并行子任务场景 root = 分栏列（.task-col）。
// 这样同一套渲染逻辑既能服务父任务，也能服务 run_tasks 拆分出的子任务。
// 注意：「子任务明细」容器现在也嵌在父汇总行的 .col 内，里面同样有
// .bubble / .tool-calls / .reasoning-box / .actions。父级渲染一律只认直接子元素，
// 否则 querySelector 会把工具卡片 / 思考块插进子任务列里。
function directChild(root, cls) {
  if (!root) return null;
  return Array.from(root.children || [])
    .find(e => e.classList && e.classList.contains(cls)) || null;
}
// 执行类工具共用同一套卡片渲染、徽标与「停止」逻辑：run_bash（统一 POSIX
// shell）与 run_code（运行时执行器）返回的结果结构完全相同。
function isExecTool(name) {
  return name === "run_bash" || name === "run_code";
}

// ---- 执行类工具的标题：只显示工具名 ----
// 单一收敛后 shell 由启动期固定，「实际环境 / 是否自动识别」属于内部细节，
// 不再往摘要行塞说明文字。run_code 直接显示本次用的运行时（python / java …），
// 一眼看得出跑的是哪个执行工具；没传 runtime 时回落成 run_code。
function execToolTitle(name, runtime) {
  const n = String(name || "run_bash");
  const r = String(runtime || "").trim();
  if (n === "run_code") return "◇ " + (r || "run_code");
  return "⌸ " + n;
}

// ---- 命令意图标签（读取 / 修改 / 执行）：只是 UI 分类，不影响工具协议 ----
function buildKindBadge(name, kind) {
  const map = {
    read:  ["📖", "读取", "read"],
    write: ["✏️", "修改", "write"],
    exec:  ["▶", "执行", "exec"],
  };
  const n = String(name || "run_bash");
  // run_code 的标题已显示运行时名（python / java），不再重复挂「代码」标签。
  if (n === "run_code") return null;
  if (isExecTool(n)) {
    const m = map[kind] || ["⌸", "命令", "other"];
    return el("span", "tool-kind kind-" + m[2], m[0] + " " + m[1]);
  }
  if (n === "websearch") return el("span", "tool-kind kind-read", "🔎 搜索");
  if (n === "webfetch") return el("span", "tool-kind kind-read", "🌐 抓取");
  if (n === "run_tasks") return el("span", "tool-kind kind-exec", "⚡ 拆分");
  if (n.startsWith("mcp__")) return el("span", "tool-kind kind-exec", "🔌 外部");
  if (n === "load_skill") return el("span", "tool-kind kind-read", "📚 技能");
  return null;
}

// ===================== 文件改动红绿 diff 卡片 =====================
// 后端按「整轮 dispatch」做一次前后快照，用独立 SSE 事件 file_diff 下发；
// 它不进模型上下文，纯粹是给人看的。文件内容一律用 textContent 写入，
// 绝不拼 innerHTML（命令输出 / 用户文件都可能含 <script>）。
const DIFF_STATUS = {
  added:    ["A", "新增", "added"],
  modified: ["M", "修改", "modified"],
  deleted:  ["D", "删除", "deleted"],
};
// opaque = 检测到了改动但拿不到正文。原因由后端细分，别再一律说成
// "二进制或超过大小上限"——最常见的其实是扫描预算被大目录吃光。
const DIFF_OPAQUE_TEXT = {
  binary:     "二进制文件，不展示正文（文件确实发生了改动）",
  too_large:  "文件超过 200 KB，不展示正文（文件确实发生了改动）",
  budget:     "本轮扫描文件较多、读盘预算用尽，未取到正文（文件确实发生了改动）",
  read_error: "文件读取失败，不展示正文（文件确实发生了改动）",
  unknown:    "有改动，但未取到文件正文",
};

// ---------- 轻量语法着色（自写正则，无第三方库 / 无 CDN） ----------
// 只做关键字 / 字符串 / 注释 / 数字 / 函数名五类，按行独立 token 化：
// 跨行字符串状态不保留，但 diff 卡片本来就是逐行看的，够用且不会误伤性能。
// 未知后缀一律不着色（宁可朴素，也不要把普通文本涂得花里胡哨）。
const DIFF_COMMENTS = {
  py: "#[^\\n]*", sh: "#[^\\n]*",
  js: "//[^\\n]*|/\\*[\\s\\S]*?\\*/", css: "/\\*[\\s\\S]*?\\*/",
  html: "<!--[\\s\\S]*?-->",
};
const DIFF_KEYWORDS = {
  py: "def|class|return|if|elif|else|for|while|in|not|and|or|is|import|from|as|with|try|except|finally|raise|yield|lambda|pass|break|continue|None|True|False|self|async|await|global|nonlocal|assert|del|print",
  js: "const|let|var|function|return|if|else|for|while|of|in|new|class|extends|this|async|await|try|catch|finally|throw|typeof|instanceof|null|true|false|undefined|import|export|from|default|break|continue|switch|case|do",
  sh: "if|then|else|elif|fi|for|in|do|done|while|case|esac|function|return|local|export|source|echo|cd|set",
  css: "important|inherit|none|auto|flex|grid|solid|absolute|relative",
  json: "true|false|null",
  html: "html|head|body|div|span|script|style|link|meta|title",
};
const DIFF_TOKEN_RES = {};

function diffLang(path) {
  const ext = String(path || "").toLowerCase().split(".").pop();
  if (ext === "py") return "py";
  if (["js", "mjs", "cjs", "jsx", "ts", "tsx"].includes(ext)) return "js";
  if (ext === "json") return "json";
  if (ext === "css") return "css";
  if (["html", "htm", "xml", "svg"].includes(ext)) return "html";
  if (["sh", "bash", "zsh"].includes(ext)) return "sh";
  return "plain";
}

function diffTokenRegex(lang) {
  if (DIFF_TOKEN_RES[lang]) return DIFF_TOKEN_RES[lang];
  const parts = [];
  if (DIFF_COMMENTS[lang]) parts.push("(?<com>" + DIFF_COMMENTS[lang] + ")");
  parts.push("(?<str>\"(?:\\\\.|[^\"\\\\])*\"|'(?:\\\\.|[^'\\\\])*'|`(?:\\\\.|[^`\\\\])*`)");
  parts.push("(?<num>\\b\\d+(?:\\.\\d+)?\\b)");
  if (DIFF_KEYWORDS[lang]) parts.push("(?<kw>\\b(?:" + DIFF_KEYWORDS[lang] + ")\\b)");
  parts.push("(?<fn>[A-Za-z_$][\\w$]*)(?=\\s*\\()");
  const re = new RegExp(parts.join("|"), "g");
  DIFF_TOKEN_RES[lang] = re;
  return re;
}

// 整行先 token 化：返回 [{type, text}]，type=plain 时是普通文本节点。
// 顺序很关键——必须先 token 化再叠 diff 的 <mark>，否则字符串 / 注释会被
// 词级分段从中间切断，高亮就花了。超长行返回 null，调用方退回整行渲染。
const DIFF_WORD_RE = /[\w$]+|\s+|[^\s]/g;
const DIFF_TOKEN_LIMIT = 120;

function diffHighlightTokens(text, lang) {
  if (!text) return [];
  if (text.length > 400) return null;
  if (lang === "plain") {
    const parts = text.match(DIFF_WORD_RE) || [];
    return parts.length <= DIFF_TOKEN_LIMIT
      ? parts.map(t => ({ type: "plain", text: t })) : null;
  }
  const re = diffTokenRegex(lang);
  re.lastIndex = 0;
  const out = [];
  let pos = 0, m;
  while ((m = re.exec(text)) !== null) {
    if (!m[0].length) { re.lastIndex++; continue; }   // 防呆：空匹配不推进
    if (m.index > pos) out.push({ type: "plain", text: text.slice(pos, m.index) });
    const g = m.groups || {};
    out.push({ type: g.com ? "com" : g.str ? "str" : g.num ? "num"
      : g.kw ? "kw" : "fn", text: m[0] });
    pos = m.index + m[0].length;
    if (out.length > DIFF_TOKEN_LIMIT) return null;
  }
  if (pos < text.length) out.push({ type: "plain", text: text.slice(pos) });
  return out.length <= DIFF_TOKEN_LIMIT ? out : null;
}

function appendDiffToken(parent, tok) {
  if (tok.type === "plain") parent.appendChild(document.createTextNode(tok.text));
  else parent.appendChild(el("span", "tok-" + tok.type, tok.text));
}

// 把一段文本按 token 着色后追加到 parent；全程 textContent / createTextNode。
function appendDiffTokens(parent, text, lang) {
  const toks = diffHighlightTokens(text, lang);
  if (!toks) {
    parent.appendChild(document.createTextNode(text));
    return;
  }
  for (const tok of toks) appendDiffToken(parent, tok);
}

// ---------- 词级 diff（成对 +/- 行的行内 <mark> 高亮） ----------
// 对整行的 token 序列做 LCS，只把变化的整 token 包进 mark：改一个变量名
// 时只高亮那几个字符，字符串 / 注释也不会被切碎。
function diffMergeTokenSegments(tokens, changed) {
  const segs = [];
  for (let i = 0; i < tokens.length; i++) {
    if (segs.length && segs[segs.length - 1].changed === changed[i]) {
      segs[segs.length - 1].tokens.push(tokens[i]);
    } else {
      segs.push({ changed: changed[i], tokens: [tokens[i]] });
    }
  }
  return segs;
}

function diffInlineSegments(oldText, newText, lang) {
  const a = diffHighlightTokens(oldText, lang);
  const b = diffHighlightTokens(newText, lang);
  if (!a || !b || !a.length || !b.length) return null;
  const n = a.length, m = b.length;
  const dp = [];
  for (let i = 0; i <= n; i++) dp.push(new Uint16Array(m + 1));
  for (let i = n - 1; i >= 0; i--) {
    for (let j = m - 1; j >= 0; j--) {
      dp[i][j] = (a[i].type === b[j].type && a[i].text === b[j].text)
        ? dp[i + 1][j + 1] + 1 : Math.max(dp[i + 1][j], dp[i][j + 1]);
    }
  }
  const ca = new Array(n).fill(false), cb = new Array(m).fill(false);
  let i = 0, j = 0;
  while (i < n && j < m) {
    if (a[i].type === b[j].type && a[i].text === b[j].text) { i++; j++; }
    else if (dp[i + 1][j] >= dp[i][j + 1]) { ca[i++] = true; }
    else { cb[j++] = true; }
  }
  while (i < n) ca[i++] = true;
  while (j < m) cb[j++] = true;
  return { oldSegs: diffMergeTokenSegments(a, ca),
           newSegs: diffMergeTokenSegments(b, cb) };
}

// unified_diff 里一组连续 del 后紧跟一组连续 add，按顺序一一配对。
// 只给配对上的行做词级高亮；整块新增 / 删除不硬凑（那会涂得满屏都是）。
function diffPairMap(rows) {
  const map = new Map();
  let i = 0;
  while (i < rows.length) {
    if (rows[i].t !== "del") { i++; continue; }
    let ds = i;
    while (ds < rows.length && rows[ds].t === "del") ds++;
    let as = ds;
    while (as < rows.length && rows[as].t === "add") as++;
    const dels = rows.slice(i, ds), adds = rows.slice(ds, as);
    const n = Math.min(dels.length, adds.length);
    for (let k = 0; k < n; k++) {
      map.set(i + k, adds[k].s == null ? "" : String(adds[k].s));
      map.set(ds + k, dels[k].s == null ? "" : String(dels[k].s));
    }
    i = as > i ? as : i + 1;
  }
  return map;
}

// 渲染一组 diff 行：卡片首屏、回放、"展开完整改动" 三条路径共用。
function renderDiffLines(body, rows, path) {
  body.textContent = "";
  const lang = diffLang(path);
  const pairs = diffPairMap(rows);
  rows.forEach((row, idx) => {
    if (row.t === "hunk") {
      body.appendChild(el("div", "diff-line diff-hunk", row.s || ""));
      return;
    }
    const line = el("div", "diff-line diff-" + (row.t === "add" ? "add"
      : row.t === "del" ? "del" : "ctx"));
    line.appendChild(el("span", "diff-ln", row.o == null ? "" : String(row.o)));
    line.appendChild(el("span", "diff-ln", row.n == null ? "" : String(row.n)));
    line.appendChild(el("span", "diff-sign",
      row.t === "add" ? "+" : row.t === "del" ? "−" : " "));
    const src = el("span", "diff-src");
    const text = row.s == null ? "" : String(row.s);
    let segs = null;
    const partner = pairs.get(idx);
    if (partner != null && (row.t === "add" || row.t === "del")) {
      // 先算词级分段，再对每一段做语法着色：颜色 span 在里、mark 在外，
      // 顺序反了会把 token 从中间切断，高亮就花了。
      const r = row.t === "del" ? diffInlineSegments(text, partner, lang)
        : diffInlineSegments(partner, text, lang);
      segs = r ? (row.t === "del" ? r.oldSegs : r.newSegs) : null;
    }
    if (!segs) {
      appendDiffTokens(src, text, lang);
    } else {
      for (const seg of segs) {
        const holder = seg.changed
          ? el("mark", row.t === "add" ? "diff-add-mark" : "diff-del-mark")
          : src;
        for (const tok of seg.tokens) appendDiffToken(holder, tok);
        if (seg.changed) src.appendChild(holder);
      }
    }
    line.appendChild(src);
    body.appendChild(line);
  });
}

// 「展开完整改动」：只凭后端给的随机 key 取，服务端不会按路径读任意文件。
async function loadFullDiff(ch, body, btn) {
  if (!ch.full_key) return;
  btn.disabled = true;
  btn.textContent = "加载中…";
  try {
    const res = await fetch("/api/file_diff/full?key=" + encodeURIComponent(ch.full_key));
    const data = await res.json();
    if (!data.ok) {
      btn.textContent = data.error === "expired"
        ? "完整改动已过期（服务重启或超过 30 分钟）"
        : "完整改动不可用";
      return;
    }
    // 先清空再重绘：按钮本身在 body 内，会随旧正文一起消失（展开后不再需要）。
    renderDiffLines(body, data.lines || [], ch.path);
    if (data.truncated) {
      body.appendChild(el("div", "diff-empty", "（完整改动仍超过显示上限，已再次截断）"));
    }
    body.appendChild(el("div", "diff-empty", "已展开完整改动"));
    btn.remove();   // 已脱离 DOM 时是 no-op，两种顺序都安全
  } catch (e) {
    btn.disabled = false;
    btn.textContent = "加载失败，点击重试";
  }
}

function buildDiffCard(ch, round) {
  const meta = DIFF_STATUS[ch.status] || DIFF_STATUS.modified;
  const card = el("details", "diff-card diff-" + meta[2]);
  // 改动本身就是要看的东西 → 默认展开；正文有 max-height，不会撑满页面。
  card.open = (ch.lines || []).length <= 40;
  const summary = el("summary", "diff-summary");
  summary.appendChild(el("span", "diff-badge", meta[0]));
  summary.appendChild(el("span", "diff-path", ch.path || "（未知路径）"));
  summary.appendChild(el("span", "diff-stat",
                         "+" + (ch.added || 0) + " −" + (ch.removed || 0)));
  if (round) summary.appendChild(el("span", "diff-round", "第 " + round + " 轮"));
  card.appendChild(summary);

  const body = el("div", "diff-body");
  const lines = ch.lines || [];
  if (!lines.length) {
    const emptyText = ch.opaque
      ? (DIFF_OPAQUE_TEXT[ch.opaque_reason] || DIFF_OPAQUE_TEXT.unknown)
      : "内容无可见差异";
    body.appendChild(el("div", "diff-empty", emptyText));
  } else {
    renderDiffLines(body, lines, ch.path);
  }
  if (ch.truncated) {
    body.appendChild(el("div", "diff-empty", ch.full_key
      ? "（改动过长，已截断显示）"
      : "（改动过长，已截断显示；本条记录没有完整改动快照）"));
    // 老会话 / 回放里的旧记录没有 full_key，不给点了也没用的按钮。
    if (ch.full_key) {
      const more = el("button", "diff-more", "展开完整改动");
      more.type = "button";
      more.addEventListener("click", () => loadFullDiff(ch, body, more));
      body.appendChild(more);
    }
  }
  card.appendChild(body);
  return card;
}

// 把本轮改动挂进 .col：工具卡片之后、子任务明细 / 最终气泡之前。
// 父会话走 handleChunk，run_tasks 子任务走 handleTaskChunk，两个入口共用此函数。
function addDiffCardIn(root, obj) {
  if (!root || !obj || !(obj.changes || []).length) return;
  let wrap;
  // 有轮号时放到对应 .trace-round 内（工具卡片之后），与思考过程紧邻
  if (obj.round) {
    const host = ensureTraceRound(root, obj.round);
    if (host) {
      wrap = directChild(host, "diff-cards");
      if (!wrap) {
        wrap = el("div", "diff-cards");
        const tools = directChild(host, "tool-calls");
        if (tools) host.insertBefore(wrap, tools.nextSibling);
        else host.appendChild(wrap);
      }
    }
  }
  // 无轮号或找不到对应轮：回落到消息级容器（老数据兼容）
  if (!wrap) {
    wrap = directChild(root, "diff-cards");
    if (!wrap) {
      wrap = el("div", "diff-cards");
      const holder = directChild(root, "tasks-holder");
      const bubble = directChild(root, "bubble");
      if (holder) root.insertBefore(wrap, holder);
      else if (bubble) root.insertBefore(wrap, bubble);
      else root.appendChild(wrap);
    }
  }
  (obj.changes || []).forEach(ch => wrap.appendChild(buildDiffCard(ch, obj.round)));
  scrollToBottom();
}
function addDiffCard(bubble, obj) {
  addDiffCardIn(bubble.parentElement, obj);
}

// tool_call：在容器内插入一张卡片（命令 + 执行中状态）
function addToolCallCardIn(root, obj) {
  const wrap = ensureRoundTools(root, obj && obj.round);
  if (!wrap) return;
  const card = el("details", "tool-card");
  card.dataset.call = obj.call_id || "";
  // summary：工具名 + 状态 + 命令预览（折叠态也能看到跑的是什么）
  const summary = el("summary", "tool-summary");
  const args = obj.arguments || {};
  let cmd, prefix = "$ ";
  if (obj.name === "run_tasks") {
    // 任务拆分：预览为“子任务标题列表”，避免把整份 JSON 堆在摘要行
    const titles = (args.tasks || []).map(t => t.title || "").filter(Boolean);
    cmd = "拆分 " + (args.tasks || []).length + " 个子任务"
      + (titles.length ? "：" + titles.join(" / ") : "");
  } else if (obj.name === "websearch") {
    // 网页搜索：预览成搜索关键词，别把 {"query": ...} 当命令显示
    cmd = String(args.query || "")
      + (args.max_results ? "（最多 " + args.max_results + " 条）" : "");
    prefix = "🔍 ";
  } else if (obj.name === "webfetch") {
    // 网页抓取：预览成网址，别把 {"url": ...} 当命令显示
    cmd = String(args.url || "")
      + (args.max_chars ? "（最多 " + args.max_chars + " 字符）" : "");
    prefix = "🌐 ";
  } else if (obj.name === "load_skill") {
    // 技能加载：摘要显示技能名 + 可选附件，别把整份参数 JSON 摊开
    cmd = String(args.name || "") + (args.file ? " / " + args.file : "");
    prefix = "📚 ";
  } else if (String(obj.name || "").startsWith("mcp__")) {
    // MCP 外部工具：名字已含服务器与工具，摘要只放参数的短预览
    const raw = JSON.stringify(args);
    cmd = raw.length > 160 ? raw.slice(0, 160) + "…" : raw;
    prefix = "🔌 ";
  } else {
    cmd = typeof args.command === "string" ? args.command : JSON.stringify(args);
  }
  const isMcp = String(obj.name || "").startsWith("mcp__");
  const isSkill = obj.name === "load_skill";
  const nameText = isExecTool(obj.name)
    ? execToolTitle(obj.name, args.runtime)
    : (obj.name === "websearch" ? "🔎 "
        : (obj.name === "webfetch" ? "🌐 "
          : (isMcp ? "🔌 " : (isSkill ? "📚 " : "⌸ "))))
      + (obj.name || "run_bash");
  summary.appendChild(el("span", "tool-name", nameText));
  const kb = buildKindBadge(obj.name, obj.command_kind);
  if (kb) summary.appendChild(kb);
  summary.appendChild(el("span", "tool-state running", "执行中…"));
  summary.appendChild(el("span", "tool-cmd-prev", prefix + cmd));
  // 运行中的 run_bash 直接提供“停止”按钮：用户可随时杀掉这条命令
  // （比如启动了一个常驻服务想中途关掉它）。父任务与 run_tasks 子任务分栏
  // 内都加——子任务的 bash 会用其自身 call_id 精确登记，点这个按钮只杀那一条
  // bash（比整列“停止”更精细）；整列“停止”则连带按 req_id+task_index 杀掉
  // 该子任务的全部 bash。run_tasks 本身不是 bash，自然不会加。
  if (isExecTool(obj.name)) {
    const stopBtn = el("button", "tool-stop", "■ 停止");
    stopBtn.type = "button";
    stopBtn.dataset.call = obj.call_id || "";
    stopBtn.addEventListener("click", (e) => {
      e.stopPropagation();  // 别触发卡片折叠
      stopToolCall(card, obj.call_id || "");
    });
    summary.appendChild(stopBtn);
  }
  card.appendChild(summary);
  card.appendChild(el("div", "tool-cmd", prefix + cmd));
  card.appendChild(el("div", "tool-out", ""));
  // 默认收起：摘要行已经能看到「工具名 + 执行中… + 命令预览」，正文（stdout）
  // 点开再看。执行多个子任务时若全部自动展开，页面会被一屏卡片撑满。
  card.open = false;
  card.addEventListener("toggle", () => {
    if (card.open) card.dataset.pinned = "1";
  });
  wrap.appendChild(card);
  scrollToBottom();
}
function addToolCallCard(bubble, obj) {
  addToolCallCardIn(bubble.parentElement, obj);
}

// ===================== 按需授权（按 ask_reasons 分类渲染） =====================
// 服务端在 run_bash 执行前发现需要确认，会推 approval_required 并阻塞在那条
// 命令上等决定；这里把用户的选择 POST /api/approval 唤醒 Agent 线程。
// 旧版把标题 / 路径行 / 按钮全写死成「写目标超出工作空间 / 永久允许该目录」，
// 于是不透明命令、内网访问、只读越界的弹窗文案全错，且「永久允许」记不住东西。
// 父消息传 bubble.parentElement，子任务传对应分栏列，两处复用同一套渲染。
const APPROVAL_REASONS = {
  outside:      { title: "需要授权：写目标超出工作空间", label: "越界路径", always: "永久允许该目录" },
  opaque:       { title: "需要授权：含不透明命令", label: "涉及命令", always: "永久允许该命令" },
  network:      { title: "需要授权：访问内网 / 本机地址", label: "目标主机", always: "永久允许该主机" },
  read_outside: { title: "需要授权：只读目标超出可读范围", label: "只读路径", always: "永久允许读取该目录" },
  rule_ask:     { title: "需要授权：命中 ask 规则", label: "相关路径", always: "" },
  manual:       { title: "需要授权：写操作需确认", label: "写入路径", always: "" },
};
function approvalDetail(obj, kind) {
  const vs = obj.violations || [];
  if (kind === "outside") return vs.filter(v => v.kind === "outside").map(v => v.path).filter(Boolean);
  if (kind === "opaque") return obj.opaque_hits || [];
  if (kind === "network") {
    return (obj.network_hosts || []).length ? obj.network_hosts
      : vs.filter(v => v.kind === "network").map(v => v.path).filter(Boolean);
  }
  if (kind === "read_outside") return obj.out_of_scope_reads || [];
  return (obj.write_targets || vs.map(v => v.path) || []).filter(Boolean);
}
// 子任务分栏 / 编排面板默认收起：worker 的授权框如果渲染在里面，用户根本
// 看不到按钮，只能等 300 秒超时自动拒绝（2026-11-27 实测编排因此卡了 8 分钟）。
// 授权框出现时主动展开所有收起的祖先容器，并把它滚到视口中间。
function revealApproval(root, box) {
  let n = root || null;
  let expanded = false;
  while (n && n !== document.body && n.parentElement) {
    if (n.classList && n.classList.contains("tasks-holder")
        && n.classList.contains("collapsed")) {
      const bar = n.querySelector(".tasks-holder-bar");
      if (bar) bar.click(); else n.classList.remove("collapsed");
      expanded = true;
    }
    if (n.tagName === "DETAILS" && !n.open) {
      n.open = true;
      expanded = true;
    }
    n = n.parentElement;
  }
  if (box && box.scrollIntoView) box.scrollIntoView({ block: "center" });
  if (expanded) toast("有子任务命令等待授权，已展开明细面板");
}

function showApprovalIn(root, obj) {
  if (!root) return;
  let card = null;
  for (const c of root.querySelectorAll(".tool-card")) {
    if (c.dataset.call === (obj.call_id || "")) { card = c; break; }
  }
  // 事件乱序（tool_call 还没渲染）时退化为独立提示块，绝不能让用户看不到按钮。
  // 挂到消息行（.msg）而非 .col：行级重建（懒展开/切会话）后按 data-mid 找回行即可重挂。
  const host = (card && card.closest(".msg")) || root;
  // 去重要看两个范围：同一 token 的框可能上次挂在 .msg 行、这次补画 host 是 .col
  // （或反之，事件流与 renderPendingApprovals 补画同时到达）。只在 host 内查会漏掉
  // 另一个范围的旧框，导致同一审批画出两个授权块。
  const msgRow = host.closest ? host.closest(".msg") : null;
  const dupScopes = msgRow && msgRow !== host ? [host, msgRow] : [host];
  let existing = null;
  const dupSeen = new Set();
  for (const scope of dupScopes) {
    for (const b of scope.querySelectorAll(".approval-box")) {
      if (dupSeen.has(b)) continue;
      dupSeen.add(b);
      if (b.dataset.token === obj.token) { existing = b; break; }
    }
    if (existing) break;
  }
  if (existing) return;
  // 清掉 host 内其它 token 的旧框（沿用原行为：一个 host 只留一个审批框）
  const stale = host.querySelector(".approval-box");
  if (stale) stale.remove();
  const box = el("div", "approval-box");
  box.dataset.token = obj.token || "";
  // 兼容旧服务端没有 ask_reasons 的 payload：退回按 violations 猜一次。
  let reasons = (obj.ask_reasons || []).filter(r => APPROVAL_REASONS[r]);
  if (!reasons.length) {
    const vs = obj.violations || [];
    reasons = [vs.some(v => v.kind === "network") ? "network"
      : vs.some(v => v.kind === "outside") ? "outside"
      : obj.mode === "manual" ? "manual" : "outside"];
  }
  const primary = APPROVAL_REASONS[reasons[0]];
  const title = primary.title + (reasons.length > 1 ? "（另有 " + (reasons.length - 1) + " 项原因）" : "");
  box.appendChild(el("div", "approval-title", title));
  box.appendChild(el("div", "approval-reason", String(obj.reason || "")));
  const paths = approvalDetail(obj, reasons[0]);
  if (paths.length) {
    box.appendChild(el("div", "approval-paths", primary.label + "：" + paths.join("、")));
  }
  const alwaysBits = reasons.map(r => APPROVAL_REASONS[r].always).filter(Boolean);
  const alwaysLabel = alwaysBits.length === 0 ? ""
    : alwaysBits.length === 1 ? alwaysBits[0] : "永久允许（记住本次全部对象）";
  const row = el("div", "approval-actions");
  const actions = [["allow_once", "允许本次"]];
  if (alwaysLabel) actions.push(["allow_always", alwaysLabel]);
  actions.push(["deny", "拒绝"]);
  actions.forEach(([action, label]) => {
      const b = el("button", "btn " + (action === "deny" ? "" : "primary"), label);
      b.type = "button";
      b.addEventListener("click", async (e) => {
        e.stopPropagation();  // 别触发工具卡片折叠
        row.querySelectorAll("button").forEach(x => { x.disabled = true; });
        b.textContent = "提交中…";
        try {
          const resp = await fetch("/api/approval", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ token: obj.token, action }),
          });
          const data = await resp.json().catch(() => ({}));
          if (!resp.ok || data.ok === false) {
            b.textContent = "提交失败";
            toast("授权失败：" + (data.error || resp.status));
            row.querySelectorAll("button").forEach(x => { x.disabled = false; });
          } else {
            const hint = box.querySelector(".approval-hint");
            const msg = String(data.message || "");
            // /api/approval 的 message 里带「永久允许记住了什么」；
            // 持久化失败时服务端不带这段，就只说本次已授权，不谎称已永久保存。
            if (hint) hint.textContent = action === "deny" ? "已拒绝本次执行"
              : action === "allow_always" ? (msg || "已授权，命令继续执行")
              : "已授权，命令继续执行";
          }
        } catch (err) {
          b.textContent = "提交失败";
          toast("授权失败：" + err.message);
          row.querySelectorAll("button").forEach(x => { x.disabled = false; });
        }
      });
      row.appendChild(b);
    });
  box.appendChild(row);
  const hintText = alwaysLabel
    ? "「" + alwaysLabel + "」会写入配置并立即对本轮后续命令生效；"
      + "「允许本次」只放行这一条。等待选择…（" + (obj.timeout_seconds || 60) + " 秒后自动拒绝）"
    : "该原因没有可永久记住的对象（来自权限规则 / 权限模式），请到「设置 → 目录权限」调整。"
      + "等待选择…（" + (obj.timeout_seconds || 60) + " 秒后自动拒绝）";
  box.appendChild(el("div", "approval-hint", hintText));
  host.appendChild(box);
  if (card) {
    const st = card.querySelector(".tool-state");
    if (st) { st.textContent = "等待授权…"; st.className = "tool-state waiting"; }
    card.open = true;   // 授权按钮必须可见，不能被默认收起
  }
  scrollToBottom();
  revealApproval(root, box);
}

function resolveApprovalIn(root, obj) {
  if (!root) return;
  // showApprovalIn 找到 tool-card 时把框挂到 card.closest(".msg") 行，找不到时
  // 才挂到 root（.col）。而调用方传进来的 root 恒为 bubble.parentElement（.col）
  // 或子任务分栏列——从 .col 往下 querySelectorAll 根本看不到挂在父级 .msg 上的框，
  // 于是用户点了「允许 / 拒绝」后框残留、工具卡片的「等待授权…」也不更新。
  // 两个范围都查：root 自身（覆盖挂 .col 的旧路径）+ root 所在的 .msg 行（新路径）。
  const msgRow = root.closest ? root.closest(".msg") : null;
  const scopes = msgRow && msgRow !== root ? [root, msgRow] : [root];
  const seen = new Set();
  for (const scope of scopes) {
    for (const b of scope.querySelectorAll(".approval-box")) {
      if (seen.has(b) || b.dataset.token !== (obj.token || "")) continue;
      seen.add(b);
      const remembered = String(obj.remembered || "");
      if (remembered) {
        // 留一小会儿让用户看见「到底记住了什么」，这是排查「为什么还弹窗」的关键。
        const hint = b.querySelector(".approval-hint");
        if (hint) hint.textContent = remembered;
        b.classList.add("approval-remembered");
        setTimeout(() => b.remove(), 6000);
      } else {
        b.remove();
      }
    }
  }
  for (const scope of scopes) {
    let hit = false;
    for (const c of scope.querySelectorAll(".tool-card")) {
      if (c.dataset.call !== (obj.call_id || "")) continue;
      const st = c.querySelector(".tool-state");
      if (st && st.classList.contains("waiting")) {
        st.textContent = obj.action === "deny" ? "已拒绝" : "执行中…";
        st.className = "tool-state " + (obj.action === "deny" ? "failed" : "running");
      }
      hit = true;
      break;
    }
    if (hit) break;
  }
}
// tool_progress：长命令心跳 + 实时输出 tail（旁路展示，绝不回喂模型）
function updateToolProgressIn(root, obj) {
  if (!root) return;
  const cards = root.querySelectorAll(".tool-card");
  let card = null;
  for (const c of cards) {
    if (c.dataset.call === (obj.call_id || "")) { card = c; break; }
  }
  if (!card) return;
  // 正在被用户手动终止的卡片：心跳不要再把它刷回“执行中”
  if (card.dataset && card.dataset.stopping) return;
  const state = card.querySelector(".tool-state");
  if (state && state.classList.contains("running")) {
    const sec = obj.elapsed || 0;
    state.textContent = "执行中 " + sec + "s…"
      + (sec >= 30 ? " · 可点「停止」终止" : "");
  }
  if (!obj.live) return;
  let box = card.querySelector(".tool-live");
  if (!box) {
    box = document.createElement("pre");
    box.className = "tool-live";
    if (obj.stream === "stderr") box.classList.add("tool-live-err");
    card.appendChild(box);
  }
  // 只留最近 4000 字符，避免长构建把 DOM 撑爆；一律 textContent，防注入。
  const MAX_LIVE = 4000;
  box.textContent = (box.textContent + obj.live).slice(-MAX_LIVE);
  box.scrollTop = box.scrollHeight;
}
function updateToolProgress(bubble, obj) {
  updateToolProgressIn(bubble.parentElement, obj);
}
// 用户点 bash 卡片上的“停止”：乐观更新为“终止中…”，并通知后端杀掉该进程树。
// 后端杀掉进程后，run_bash 会正常返回 killed_by_user 结果，由 updateToolCallCardIn
// 把卡片最终标成“已停止”——这样“执行中计时”不会再残留。对于后台启动的命令
// （父 shell 已退、run_bash 早已返回），不会有后续 tool_result 事件，所以这里在
// 请求成功返回后直接收尾卡片。
function stopToolCall(card, callId) {
  if (!card) return;
  const btn = card.querySelector(".tool-stop");
  if (btn) { btn.disabled = true; btn.textContent = "终止中…"; }
  const state = card.querySelector(".tool-state");
  if (state && !state.classList.contains("stopped")) {
    state.classList.remove("running");
    state.textContent = "⏹ 终止中…";
  }
  card.dataset.stopping = "1";
  if (!callId) return;
  fetch("/api/bash/stop", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ call_id: callId }),
  }).then((r) => {
    // 成功杀掉（含已后台脱离、run_bash 不会再回传结果的进程）→ 直接收尾卡片，
    // 避免一直停在“终止中…”。tool_result 随后到达时会再次幂等收尾。
    if (r && r.ok) {
      const st = card.querySelector(".tool-state");
      if (st) { st.textContent = "⏹ 已停止"; st.className = "tool-state stopped"; }
      card.classList.remove("failed");
      const sb = card.querySelector(".tool-stop");
      if (sb) sb.remove();
      if (card.dataset) delete card.dataset.stopping;
      if (card.dataset) delete card.dataset.background;
      scrollToBottom();
    }
  }).catch(() => {});
}
// 范围型停止（列「⏹ 停止」/ 全局「停止」）杀掉了后台化 bash 时，这类卡片因
// run_bash 早已返回、不会有后续 tool_result 事件来自行收尾，这里统一兜底：
// 把 root 内所有仍处于运行态（仍带「停止」按钮）的 run_bash 卡片标成「已停止」
// 并移除按钮。已是终态（按钮已被移除）的卡片会被自动跳过，故对点过单卡片停止
// 或正常完成的卡片无副作用；对确实被本范围停止杀掉的前台 bash 也幂等（随后
// 到达的 tool_result 会再次收尾，结论一致）。
function finalizeRunningBashCards(root) {
  if (!root) return;
  root.querySelectorAll(".tool-card").forEach((card) => {
    const sb = card.querySelector(".tool-stop");
    if (!sb) return;  // 已收尾（含单卡片停止 / 正常完成），跳过
    const st = card.querySelector(".tool-state");
    if (st) { st.textContent = "⏹ 已停止"; st.className = "tool-state stopped"; }
    card.classList.remove("failed");
    sb.remove();
    if (card.dataset) { delete card.dataset.stopping; delete card.dataset.background; }
  });
  scrollToBottom();
}
// tool_result：按 call_id 找到对应卡片，更新状态与输出
function updateToolCallCardIn(root, obj) {
  if (!root) return;
  const cards = root.querySelectorAll(".tool-card");
  let card = null;
  for (const c of cards) {
    if (c.dataset.call === (obj.call_id || "")) { card = c; break; }
  }
  if (!card) card = cards[cards.length - 1]; // 兜底：最近一张
  if (!card) return;
  // run_tasks 的结果是子任务清单汇总，不按 bash 输出渲染
  if (obj.name === "run_tasks") {
    let result = {};
    try { result = JSON.parse(obj.result || "{}"); } catch (e) {}
    const state = card.querySelector(".tool-state");
    const n = (result.tasks || []).length;
    if (state) {
      const ok = obj.ok === true;
      state.textContent = ok ? ("✓ 已拆分 " + n + " 个子任务") : "⚠️ 拆分无效";
      state.className = "tool-state " + (ok ? "done" : "failed");
    }
    card.classList.toggle("failed", obj.ok !== true);
    const out = card.querySelector(".tool-out");
    if (out) {
      out.textContent = (result.tasks || [])
        .map(t => "· " + (t.title || "") + (t.ok ? "" : "（无结果）")).join("\n")
        || (result.error || "（无子任务）");
    }
    if (!card.dataset.pinned) card.open = false;
    scrollToBottom();
    return;
  }
  let result = {};
  try { result = JSON.parse(obj.result || "{}"); } catch (e) {}
  // 收尾时移除执行中的实时输出盒：完整输出已写入 tool-out，留着会重复显示
  card.querySelectorAll(".tool-live").forEach(el => el.remove());
  // env / command_type 只随 tool_result 回喂模型，不再显示在卡片标题上。
  const state = card.querySelector(".tool-state");
  // 后台启动的命令（如 `nohup xxx &`）：父 shell 已退出但子进程（服务）仍
  // 在跑。保持“运行中”并保留“停止”按钮，让用户随时能杀掉它；不标完成。
  if (result.background) {
    if (state) { state.textContent = "⏳ 后台运行"; state.className = "tool-state running"; }
    const out = card.querySelector(".tool-out");
    if (out) {
      const head = (result.stdout ? String(result.stdout).trim() + "\n" : "");
      out.textContent = head + "（已在后台启动，进程仍在运行；点「停止」可关闭）";
    }
    if (card.dataset) card.dataset.background = "1";
    // 仍然默认收起：摘要行的「⏳ 后台运行」+ 命令预览已足够提示，正文点开再看
    scrollToBottom();
    return;
  }
  if (result.killed_by_user) {
    // 用户手动终止（点卡片“停止”或全局“停止”连带杀掉）：明确标成“已停止”
    if (state) { state.textContent = "⏹ 已停止"; state.className = "tool-state stopped"; }
    card.classList.remove("failed");
  } else {
    const ok = obj.ok === true || result.ok === true;
    if (state) {
      let label = ok ? "✓ 完成" : "⚠️ 失败";
      // 网页搜索：直接显示命中条数，比笼统的「完成」更有用；stdout 里是
      // 标题 / 链接 / 摘要的格式化列表，仍由下面通用分支原样展示。
      if (obj.name === "websearch") {
        const n = (result.count !== undefined && result.count !== null) ? result.count : 0;
        label = ok ? ("✓ 找到 " + n + " 条结果") : "⚠️ 搜索失败";
      } else if (obj.name === "webfetch") {
        const n = (result.chars !== undefined && result.chars !== null) ? result.chars : 0;
        label = ok ? ("✓ 抓取 " + n + " 字符") : "⚠️ 抓取失败";
      } else if (String(obj.name || "").startsWith("mcp__")) {
        label = ok ? "✓ MCP 工具完成" : "⚠️ MCP 调用失败";
      } else if (obj.name === "load_skill") {
        label = ok ? "✓ 技能已加载" : "⚠️ 技能加载失败";
      }
      state.textContent = label;
      state.className = "tool-state " + (ok ? "done" : "failed");
    }
    card.classList.toggle("failed", !ok);
  }
  const out = card.querySelector(".tool-out");
  if (out) {
    const parts = [];
    // exit 0 且命令有输出时，退出码是噪音，不占正文；失败或非零退出、无输出时照常显示
    const hasOut = !!(result.stdout || result.stderr || (result.error && !result.stderr) || result.hint);
    if (result.exit_code !== null && result.exit_code !== undefined && !result.killed_by_user
        && !(result.exit_code === 0 && hasOut)) {
      parts.push("exit " + result.exit_code);
    }
    if (result.stdout) parts.push(String(result.stdout).trim());
    if (result.stderr) parts.push(String(result.stderr).trim());
    if (result.error && !result.stderr) parts.push(String(result.error));
    // 服务端对「语法与 shell 不匹配」给的可操作改法，之前前端没展示，
    // 用户在页面上完全看不到，只会在模型的下一轮里被消耗掉。
    if (result.hint) parts.push("提示：" + String(result.hint).trim());
    out.textContent = parts.join("\n") || (result.killed_by_user ? "（已手动停止）" : "（无输出）");
  }
  // 收尾：移除“停止”按钮、清除“终止中”标记，避免执行中计时残留
  const sb = card.querySelector(".tool-stop");
  if (sb) sb.remove();
  if (card.dataset) delete card.dataset.stopping;
  // 完成后默认收起整个卡片（仅当前执行中的保持展开）；用户手动展开的卡片保留展开态
  if (!card.dataset.pinned) card.open = false;
  scrollToBottom();
}
function updateToolCallCard(bubble, obj) {
  updateToolCallCardIn(bubble.parentElement, obj);
}

// ===================== 按轮分组（思考 + 该轮工具卡片） =====================
// 旧实现一条助手消息只有一个 .reasoning-box 和一个 .tool-calls：多轮时思考
// 全堆在顶部、bash 全堆在下面，无法看出哪段思考对应哪批命令。现在每轮一个
// .trace-round 容器，两者同组。后端 SSE 事件带 round；缺省 1 兼容普通 chat
// 和旧服务端（此时行为与旧版一致，只是多一个分组外壳）。
function normalizeRound(v) {
  const n = Number(v);
  return Number.isFinite(n) && n > 0 ? Math.floor(n) : 1;
}
function ensureTraceRound(root, round) {
  if (!root) return null;
  const r = normalizeRound(round);
  let last = null;
  for (const c of root.children || []) {
    if (!c.classList || !c.classList.contains("trace-round")) continue;
    if (normalizeRound(c.dataset.round) === r) return c;
    last = c;
  }
  const node = el("div", "trace-round");
  node.dataset.round = String(r);
  node.appendChild(el("div", "trace-round-label", "第 " + r + " 轮"));
  // 已有分组就接在最后一组之后（轮号递增）；否则排在明细 / diff / 答案之前
  const anchor = last ? last.nextSibling
    : (directChild(root, "tasks-holder") || directChild(root, "diff-cards")
       || directChild(root, "bubble"));
  if (anchor) root.insertBefore(node, anchor);
  else root.appendChild(node);
  return node;
}
function ensureRoundTools(root, round) {
  const host = ensureTraceRound(root, round);
  if (!host) return null;
  let wrap = directChild(host, "tool-calls");
  if (!wrap) {
    wrap = el("div", "tool-calls");
    host.appendChild(wrap);
  }
  return wrap;
}
function buildReasoningBox(text, round) {
  const box = el("details", "reasoning-box");
  box.dataset.round = String(normalizeRound(round));
  box.appendChild(el("summary", null, "💭 思考过程"));
  box.appendChild(el("div", "reasoning-body", text || ""));
  box.open = false;
  return box;
}
// 计划/结论卡片：模型显式输出的计划（delta_retract），独立于思考折叠块，
// 放在同轮「思考块之后、工具卡片之前」，默认直接可见。
function ensurePlanCard(host, round, plan) {
  if (!host) return null;
  let card = directChild(host, "reasoning-plan");
  if (!plan) { if (card) card.remove(); return null; }
  if (!card) {
    card = el("div", "reasoning-plan");
    const box = directChild(host, "reasoning-box");
    const tools = directChild(host, "tool-calls");
    const anchor = tools || (box && box.nextSibling) || null;
    if (anchor && anchor !== card) host.insertBefore(card, anchor);
    else host.appendChild(card);
  }
  card.textContent = "📋 " + plan;
  return card;
}
function updateReasoningBoxBody(box, text, round) {
  const r = normalizeRound(round);
  const body = box.querySelector(".reasoning-body");
  if (body) body.textContent = text;
  // 不自动展开：执行期间 reasoning 动辄上千字，自动展开会把页面撑满。
  // 折叠态在摘要行显示轮号 + 字数，点开即看全文，之后不再动它的开合。
  const sum = box.querySelector("summary");
  if (sum) sum.textContent = box.open ? "💭 第 " + r + " 轮思考"
    : "💭 第 " + r + " 轮思考 · " + text.length + " 字";
}

// ===================== 思考过程块（Agent 模式） =====================
// reasoning：模型在工具轮中的思考/计划，折叠展示在**同轮**工具卡片上方
function updateReasoningBoxIn(root, text, round, plan) {
  if (!root || (!text && !plan)) return;
  const r = normalizeRound(round);
  const host = ensureTraceRound(root, r);
  if (!host) return;
  if (text) {
    let box = directChild(host, "reasoning-box");
    if (!box) {
      box = buildReasoningBox(text, r);
      // 插到该轮工具卡片之前，保持「思考 → 计划 → 工具 → 答案」的阅读顺序
      const tools = directChild(host, "tool-calls");
      if (tools) host.insertBefore(box, tools);
      else host.appendChild(box);
    }
    updateReasoningBoxBody(box, text, r);
  }
  ensurePlanCard(host, r, plan);
  scrollToBottom();
}
function updateReasoningBox(bubble, text, round, plan) {
  updateReasoningBoxIn(bubble.parentElement, text, round, plan);
}

// 回放：把 agent-history.json 里某条消息的思考 + 工具轨迹渲染进助手行
function renderAgentTrace(col, trace) {
  if (!col || !trace) return;
  // 上下文压缩事件：消息顶部回放「什么时候压缩过」（agent-history.json 落盘）
  renderContextChips(col, trace);
  // 结束状态落盘回放：truncated / unfinished 以前只存在于 SSE 事件里，
  // 刷新后查不到；现在由 completion 段还原一条可见提示（showTruncNote 自带去重）。
  const comp = trace.completion;
  if (comp && (comp.truncated || comp.unfinished)) {
    const b = directChild(col, "bubble");
    if (b) showTruncNote(b, comp.unfinished
      ? "⚠️ 本轮未形成结论，完整输出已移到上方思考块——发送“继续”可接续"
      : "⚠️ 本轮回复被生成长度上限截断——发送“继续”可接续");
  }
  // 新结构按轮分组：每段思考与它产生的那批工具卡片放进同一个 .trace-round。
  // 老会话的 agent-history.json 没有 rounds，退回单块思考 + 平铺工具卡片。
  const groups = Array.isArray(trace.rounds) && trace.rounds.length
    ? trace.rounds : null;
  const allTools = [];
  if (groups) {
    for (const g of groups) {
      const r = normalizeRound(g.round);
      const host = ensureTraceRound(col, r);
      if (g.reasoning && host && !directChild(host, "reasoning-box")) {
        const box = buildReasoningBox(g.reasoning, r);
        updateReasoningBoxBody(box, g.reasoning, r);
        const tools = directChild(host, "tool-calls");
        if (tools) host.insertBefore(box, tools);
        else host.appendChild(box);
      }
      if (g.plan && host) ensurePlanCard(host, r, g.plan);
      // worker 互发消息（send_message 在轮边界注入）落盘回放：纯展示，
      // 按发生顺序排在对应轮的工具卡片之前，重连重复渲染用 id 去重。
      if (host && Array.isArray(g.worker_msgs) && g.worker_msgs.length) {
        const wmTools = directChild(host, "tool-calls");
        const wmBubble = directChild(host, "bubble");
        const wmSeen = new Set(Array.from(host.querySelectorAll(".trace-worker-msg"))
          .map(x => x.dataset.wmId || ""));
        for (const m of g.worker_msgs) {
          const wmId = String((m && m.id) || "");
          if (wmId && wmSeen.has(wmId)) continue;
          const chip = el("div", "trace-worker-msg");
          chip.dataset.wmId = wmId;
          chip.textContent = "📨 " + String((m && m.content) || "");
          if (wmTools) host.insertBefore(chip, wmTools);
          else if (wmBubble) host.insertBefore(chip, wmBubble);
          else host.appendChild(chip);
          wmSeen.add(wmId);
        }
      }
      for (const t of (g.tools || [])) {
        allTools.push(Object.assign({}, t, { round: r }));
      }
    }
  } else {
    if (trace.reasoning) {
      const box = el("details", "reasoning-box");
      const summary = el("summary", null, "💭 思考过程");
      box.appendChild(summary);
      box.appendChild(el("div", "reasoning-body", trace.reasoning));
      box.open = false; // 回放默认收起，避免刷屏；点开可看
      col.insertBefore(box, directChild(col, "bubble"));
    }
    for (const t of (trace.tools || [])) allTools.push(t);
  }
  for (const t of allTools) {
    let wrap;
    if (groups) {
      wrap = ensureRoundTools(col, t.round);
    } else {
      wrap = directChild(col, "tool-calls");
      if (!wrap) {
        wrap = el("div", "tool-calls");
        // 若明细区已在同一列（异常顺序 / 提前安置），工具卡片仍要排在它之前
        const holder = directChild(col, "tasks-holder");
        const bubble = directChild(col, "bubble");
        if (holder) col.insertBefore(wrap, holder);
        else if (bubble) col.insertBefore(wrap, bubble);
        else col.appendChild(wrap);
      }
    }
    if (!wrap) continue;
    const card = el("details", "tool-card" + (t.ok ? "" : " failed"));
    const summary = el("summary", "tool-summary");
    const ok = t.ok === true;
    const isRt = (t.name || "") === "run_tasks";
    const tName = t.name || "run_bash";
    const tArgs = t.arguments || {};
    // 与实时卡片一致：搜索预览关键词、抓取预览网址，别把空 command 显示成 "$ "。
    const prevPrefix = tName === "websearch" ? "🔍 "
      : (tName === "webfetch" ? "🌐 " : (isRt ? "⚡ " : "$ "));
    const cmd = isRt ? "任务拆分执行（run_tasks）"
      : (tName === "websearch" ? String(tArgs.query || "")
        : (tName === "webfetch" ? String(tArgs.url || "") : (t.command || "")));
    // 老会话没有 runtime 字段时回落成 run_code，回放保持兼容；
    // env / command_type 是内部细节，标题上不展示。
    const tPrefix = tName === "websearch" ? "🔎 "
      : (tName === "webfetch" ? "🌐 "
        : (String(tName).startsWith("mcp__") ? "🔌 "
          : (tName === "load_skill" ? "📚 " : "⌸ ")));
    summary.appendChild(el("span", "tool-name",
      isExecTool(tName) ? execToolTitle(tName, t.runtime) : tPrefix + tName));
    const kb = buildKindBadge(tName, t.command_kind);
    if (kb) summary.appendChild(kb);
    const state = el("span", "tool-state " + (ok ? "done" : "failed"),
                     ok ? "✓ 完成" : "⚠️ 失败");
    if (t.duration_ms) state.textContent += " · " + (t.duration_ms / 1000).toFixed(1) + "s";
    summary.appendChild(state);
    summary.appendChild(el("span", "tool-cmd-prev", prevPrefix + cmd));
    card.appendChild(summary);
    card.appendChild(el("div", "tool-cmd", prevPrefix + cmd));
    const parts = [];
    if (isRt) {
      parts.push(ok ? "已拆分并执行子任务，结果已综合进最终回答（详见下方分栏）"
                    : "拆分未生效或无效");
    } else {
      const hasOut = !!(t.stdout || t.stderr || t.error || t.hint);
      if (t.exit_code !== null && t.exit_code !== undefined
          && !(t.exit_code === 0 && hasOut)) parts.push("exit " + t.exit_code);
      if (t.stdout) parts.push(String(t.stdout).trim());
      if (t.stderr) parts.push(String(t.stderr).trim());
      if (t.error) parts.push(String(t.error).trim());
      if (t.hint) parts.push("提示：" + String(t.hint).trim());
    }
    card.appendChild(el("div", "tool-out", parts.join("\n") || "（无输出）"));
    card.open = false; // 回放默认收起，点开可看
    wrap.appendChild(card);
  }
  // 刷新回放：把 agent-history.json 里存的文件改动重新画成红绿卡片。
  // 按轮分组：有轮号的放到对应思考轮后面，没有的（老数据）放底部。
  if (trace.diffs && trace.diffs.length) {
    const byRound = {};
    for (const ch of trace.diffs) {
      const dr = ch.round || 0;
      if (!byRound[dr]) byRound[dr] = [];
      byRound[dr].push(ch);
    }
    for (const dr of Object.keys(byRound).sort((a, b) => a - b)) {
      addDiffCardIn(col, { changes: byRound[dr], round: Number(dr) || undefined });
    }
  }
}

// 根据后端 context 事件更新顶栏“上下文”徽标
function updateCtxBadge(info) {
  const badge = document.getElementById("ctxBadge");
  const names = {
    passthrough: "完整历史（前缀缓存）",
    truncate: "固定前缀 + 尾部窗口",
    summary: "冻结摘要分叉",
  };
  const summaryRequested = info.requested_strategy === "summary" || info.strategy === "summary";
  const strat = (summaryRequested && info.strategy === "passthrough")
    ? "完整历史（压缩未触发）"
    : (names[info.strategy] || info.strategy || "未知");
  let detail = "";
  if (info.strategy === "summary") {
    detail = info.summarized
      ? "新建分叉 · 压缩 " + (info.compressed_turns || 0) + " 条 → " + (info.summary_tokens || 0) + " token"
      : (info.frozen ? "复用冻结摘要 · 未重算" : "未触发分叉（完整历史）");
    if (info.segments) detail += "（累计 " + info.segments + " 段）";
  } else if (info.strategy === "truncate" && info.dropped_turns > 0) {
    detail = "丢弃中间 " + info.dropped_turns + " 条 · 头部锚 " + (info.head_kept || 0) + " 条";
  } else if (info.strategy === "passthrough") {
    detail = "前缀稳定 · 未裁剪";
  } else {
    detail = "未触发裁剪";
  }
  if (info.guard) detail = "⚠ 窗口保护强制裁剪 · " + detail;
  if (info.excluded) detail += " · 排除 " + info.excluded + " 条";
  badge.textContent = "上下文：" + strat + " · " + detail;
  const p = info.profile || {};
  const tips = [
    "原始 " + info.original_total + " 条 → 发送 " + info.managed_total + " 条",
    "估算历史 " + (info.history_tokens || 0) + " token",
    "后端 " + (p.label || p.backend || "unknown") + "（" + (p.match_mode || "?") + "）",
    "窗口 " + (p.max_context ? p.max_context + " token" : "未知"),
    "身份指纹 " + (info.identity || "—"),
    "选择理由：" + (info.strategy_reason || "—"),
  ];
  badge.title = tips.join("\n");
}

// ---------- 上下文压缩事件提示条（实时 + 回放共用） ----------
// 后端只在「真的发生压缩」时推送/落盘：summary 分叉 / 摘要失败兜底裁剪 /
// 窗口保护强制裁剪 / truncate 实际丢条。其余轮次不打扰。
// 数据一律走 SSE 旁路 + agent-history.json（sidecar），不进 context.json 的消息。
function contextEventList(info) {
  if (!info) return [];
  if (Array.isArray(info)) return info.filter(Boolean);
  // 回放优先用累加列表（一轮可能发生多次压缩，例如并行子任务）
  if (Array.isArray(info.context_events) && info.context_events.length) {
    return info.context_events;
  }
  if (info.context_event) return [info.context_event];  // 实时 SSE 的标准事件
  if (info.context) return [info.context];              // 旧数据：单值
  return [info];                                       // 实时 SSE：整体作为候选
}

function ctxEventTime(ev) {
  const s = String((ev && ev.time) || "");
  // "2026-11-19T16:52:03" → "11-19 16:52:03"：回放时一眼看到压缩发生时刻
  return s.length >= 19 ? s.slice(5, 19).replace("T", " ") : s;
}

function buildContextChip(info) {
  if (!info) return null;
  // 实时 SSE 事件携带标准 context_event 时优先用它，保证与落盘内容一致
  const ev = info.context_event || info;
  const kind = ev.kind || (ev.summarized ? "summary"
    : ev.fallback ? "fallback_truncate"
    : ev.guard ? "guard_truncate"
    : (ev.dropped_turns ? "truncate" : ""));
  let label = "";
  if (kind === "summary") {
    label = "上下文压缩 " + (ev.compressed_turns || 0) + " 条 → 1 条摘要"
      + (ev.summary_tokens ? "（" + ev.summary_tokens + " token）" : "")
      + (ev.segments ? " · 累计 " + ev.segments + " 段" : "");
  } else if (kind === "fallback_truncate") {
    label = "上下文压缩：摘要失败，兜底裁剪丢弃中间 " + (ev.dropped_turns || 0) + " 条";
  } else if (kind === "guard_truncate") {
    label = "上下文压缩：后端窗口保护强制裁剪"
      + (ev.dropped_turns ? "，丢弃中间 " + ev.dropped_turns + " 条" : "（未丢条）");
  } else if (kind === "truncate") {
    label = "上下文压缩：丢弃中间 " + (ev.dropped_turns || 0) + " 条"
      + (ev.head_kept ? " · 头部锚 " + ev.head_kept + " 条" : "");
  } else {
    return null;  // 未发生压缩，不显示
  }
  const when = ctxEventTime(ev);
  let text = "🗜 " + (when ? when + " · " : "") + label;
  if (ev.task_index != null) text += " · 子任务 #" + ev.task_index;
  const chip = el("div", "ctx-event-chip", text);
  // 稳定 key：实时用后端生成的 key，回放用落盘里的同一个 key；
  // 老数据没有 key 时退回「时间 + 类型 + 子任务编号」。
  chip.dataset.ctxKey = String(ev.key
    || (String(ev.time || "") + "|" + kind + "|"
        + (ev.task_index == null ? "" : ev.task_index)));
  const tips = [];
  if (ev.time) tips.push("发生时间：" + ev.time);
  if (ev.strategy) tips.push("策略：" + ev.strategy);
  if (ev.note) tips.push(ev.note);
  if (ev.fallback_reason) tips.push("原因：" + ev.fallback_reason);
  if (ev.history_tokens || ev.managed_tokens) {
    tips.push("历史 " + (ev.history_tokens || 0) + " token → 发送 "
      + (ev.managed_tokens || 0) + " token");
  }
  chip.title = tips.join("\n");
  return chip;
}

// 把一条/多条压缩事件插到气泡上方（beforeNode）或容器顶部。
// 实时 SSE 与历史回放共用：同一 key 只渲染一次，刷新重建 DOM 后按落盘数据还原。
function renderContextChips(host, info, beforeNode) {
  if (!host) return;
  const anchor = beforeNode || host.firstChild;
  for (const ev of contextEventList(info)) {
    const chip = buildContextChip(ev);
    if (!chip) continue;
    const key = chip.dataset.ctxKey;
    const dup = Array.prototype.some.call(host.children, (n) =>
      n.classList && n.classList.contains("ctx-event-chip")
      && n.dataset && n.dataset.ctxKey === key);
    if (dup) continue;
    host.insertBefore(chip, anchor || null);
  }
}

// ===================== 助手消息（带保存按钮 + 带入开关） =====================
function addAssistantMessage(text, getTextFn, msgObj) {
  return appendRow("assistant", text, msgObj, getTextFn);
}

// 增量渲染：同一会话切回时不整表重建——已渲染且 id 序列一致的消息保留 DOM，
// 只回放轨迹变化；会话切换（id 对不上）才全量重建并滚到底。
// 懒渲染：历史只渲染底部 LAZY_TAIL 条，更早的折叠成「加载更早」条，点一下展开
// 50 条（长会话首屏 DOM 规模可控，滚动/时间轴逻辑不受影响）。
const LAZY_TAIL = 50;
let lazyExpanded = false;

// 真正会渲染成顶层 .msg[data-mid] 行的消息，口径必须与 renderMessagesFull 的
// 跳过规则完全一致：system 渲染成 .sysnote（无 mid），mem:/tool/tc/steer 不渲染，
// 带 _group 的并行/单任务消息走分栏路径、无法与顶层行一一对应。旧实现对账用的
// vis 含 system/mem/tool/tc，而 DOM 首行恒为第一条 user，导致 sameSession 永不成立、
// 增量分支从未命中（每次 renderMessages 全量重建，lazyExpanded 被重置）。
function isTopLevelRenderable(m) {
  if (!m) return false;
  const id = String(m.id || "");
  if (id.indexOf(":steer:") >= 0) return false;
  if (id.indexOf("mem:") === 0) return false;
  if (m.role === "system" || m.role === "tool") return false;
  if (m.role === "assistant" && m.tool_calls && m.tool_calls.length) return false;
  if (m._group != null) return false;
  return true;
}

function renderMessages(list, traceByMsg) {
  list = list || [];
  const topMsgs = list.filter(isTopLevelRenderable);
  const domRows = logEl.querySelectorAll(":scope > .msg[data-mid]");
  const domIds = Array.from(domRows).map((r) => r.dataset.mid);
  const sameSession = domIds.length > 0 && domIds.length === topMsgs.length &&
    domIds.every((id, i) => id === String(topMsgs[i].id));
  if (sameSession) {
    // 同会话且顶层消息序列一致（如切走又切回 / 后台刷新）：保留 DOM，只回放轨迹。
    // 关键：不在此分支重置 lazyExpanded —— 用户点过「加载更早」展开的历史，
    // 不能被任意一次 chat_done 刷新重新折叠。
    if (!lazyExpanded) collapseLazyTail(list, traceByMsg);
    for (let i = 0; i < topMsgs.length; i++) {
      const m = topMsgs[i];
      if (m.role === "assistant") {
        const trace = traceByMsg && (traceByMsg[m.id] || traceByMsg[String(m.id)]);
        if (trace) renderAgentTrace(domRows[i].querySelector(":scope > .col"), trace);
      }
    }
    syncContextFlags(topMsgs);
    scrollToBottom();
    if (typeof rebuildTurnRail === "function") rebuildTurnRail();
    return;
  }
  lazyExpanded = false;
  logEl.innerHTML = "";
  renderMessagesFull(list, traceByMsg);
}

function syncContextFlags(vis) {
  for (let i = 0; i < vis.length; i++) {
    const m = vis[i];
    const row = logEl.querySelectorAll(":scope > .msg[data-mid]")[i];
    if (row && m) row.classList.toggle("excluded", m.include_in_context === false);
  }
}

function collapseLazyTail(list, traceByMsg) {
  const rows = Array.from(logEl.querySelectorAll(":scope > .msg[data-mid]"));
  if (rows.length <= LAZY_TAIL) return;
  const vis = list.filter(isTopLevelRenderable);
  const keep = rows.slice(rows.length - LAZY_TAIL);
  const dropped = rows.slice(0, rows.length - LAZY_TAIL);
  // 移除前先量高：remove() 之后 offsetHeight 归零，展开时就拿不到补偿值
  const droppedHeight = dropped.reduce((s, r) => s + r.offsetHeight, 0);
  const bar = el("div", "lazy-bar");
  const btn = el("button", "mini", "⌃ 加载更早的 " + dropped.length + " 条消息");
  btn.type = "button";
  btn.addEventListener("click", () => {
    lazyExpanded = true;
    // 展开后 keep[0] 上方多了 droppedHeight、少了 barHeight，
    // scrollTop 补偿这个差值，视口内容才不动（点击时 bar 仍在文档里）
    const anchor = logEl.scrollTop + droppedHeight - bar.offsetHeight;
    for (const r of dropped) {
      const m = vis.find((x) => String(x.id) === r.dataset.mid);
      const trace = m && m.role === "assistant" && traceByMsg
        ? (traceByMsg[m.id] || traceByMsg[String(m.id)]) : null;
      logEl.insertBefore(r, keep[0]);
      if (trace) renderAgentTrace(r.querySelector(":scope > .col"), trace);
      if (m && m.role === "assistant") restoreOrchPanelsInCol(r.querySelector(":scope > .col"), trace);
    }
    bar.remove();
    logEl.scrollTop = anchor;
    if (typeof rebuildTurnRail === "function") rebuildTurnRail();
    updateJumpButtons();
  });
  bar.appendChild(btn);
  for (const r of dropped) r.remove();
  logEl.insertBefore(bar, keep[0]);
}

function renderMessagesFull(list, traceByMsg) {
  // steer 引导消息只服务于发给模型的历史协议，不在对话流里显示：实时路径由
  // steering_applied 事件单独处理，这里必须与之同口径，否则切会话/刷新后会把
  // 引导消息渲染成普通用户气泡（renderMessages 的 vis 过滤了，旧版全量路径没过滤）。
  list = (list || []).filter((m) => !(m && String(m.id || "").indexOf(":steer:") >= 0));
  // 并行任务（带 _group）按组归并到同一个分栏块；其余消息按常规单行渲染。
  let pendingGroup = null;     // 当前正在累积的 group 编号
  let pendingCols = [];        // [{ user, assistant }]
  // 历史回放同样包进「过程区」容器：与实时渲染保持一致的顺序与折叠条。
  // 后端 messages 里子任务项排在父汇总之前，容器先建好，等渲染到父汇总消息时
  // 再挂进那一行的 .col（run_tasks 卡片之后、汇总气泡之前），顺序与实时一致。
  let pendingHolder = null;
  let orphanHolder = null;   // 明细区已 flush、还没遇到汇总行时暂存
  const ensureHolder = (n) => {
    if (pendingHolder) return pendingHolder;
    pendingHolder = buildSubtaskHolder(n);
    logEl.appendChild(pendingHolder);
    const cnt = pendingHolder.querySelector(".tasks-holder-count");
    const bar = pendingHolder.querySelector(".tasks-holder-bar");
    if (cnt) cnt.textContent = n + "/" + n;   // 历史任务都已结束，直接标记为完成
    if (bar) bar.classList.add("all-done");
    return pendingHolder;
  };
  const flushGroup = () => {
    if (!pendingGroup) return;
    if (pendingCols.length === 1) {
      // 单任务：仍按普通行渲染，保持简洁，但加宽到整行（与多任务分栏块对齐）
      const { user, assistant } = pendingCols[0];
      const uBubble = addMessage("user", user.content || "", user);
      if (uBubble) uBubble.closest(".msg")?.classList.add("task-single");
      const bubble = addAssistantMessage(assistant.content || "", () => assistant.content || "", assistant);
      const singleRow = bubble && bubble.closest(".msg");
      if (singleRow) singleRow.classList.add("task-single");
      const trace = traceByMsg && (traceByMsg[assistant.id] || traceByMsg[String(assistant.id)]);
      if (trace) renderAgentTrace(bubble.parentElement, trace);
      if (singleRow) restoreOrchPanelsInCol(bubble.parentElement, trace);
    } else {
      // 多任务并行：分栏并排（无停止按钮、无“执行中”态，纯展示）
      const block = el("div", "msg tasks-group");
      block.dataset.group = pendingGroup;
      block.appendChild(el("div", "avatar", "⚡"));
      const colWrap = el("div", "col"); colWrap.style.flex = "1";
      const split = el("div", "task-split");
      colWrap.appendChild(split);
      block.appendChild(colWrap);
      for (const { user, assistant } of pendingCols) {
        const col = buildTaskCol(user.content || "", assistant, { title: assistant._title || "任务" });
        split.appendChild(col);
        // 子任务的思考/工具痕迹按子消息 id 回放（与单条消息一致）
        const trace = traceByMsg && (traceByMsg[assistant.id] || traceByMsg[String(assistant.id)]);
        if (trace) renderAgentTrace(col, trace);
      }
      const holder = ensureHolder(pendingCols.length);
      holder.appendChild(block);
      // 编排 worker 列：按该列工具痕迹里的 orchestrate 调用还原黑板面板
      for (let k = 0; k < pendingCols.length; k++) {
        const a = pendingCols[k].assistant;
        const tr = traceByMsg && (traceByMsg[a.id] || traceByMsg[String(a.id)]);
        if (tr) restoreOrchPanelsInCol(split.children[k], tr);
      }
    }
    pendingGroup = null; pendingCols = [];
  };
  for (const m of list || []) {
    // 工具轨迹（assistant(tool_calls) / role=tool）只服务于「发给模型的历史协议」，
    // 不在对话流里渲染气泡：工具卡片与思考块已由 agent-history.json 的痕迹回放。
    // 必须放在最前面跳过，否则会误触发下面子任务分组的 flushGroup，打乱列顺序。
    if (m.role === "tool" ||
        (m.role === "assistant" && m.tool_calls && m.tool_calls.length)) continue;
    if (String(m.id || "").indexOf("mem:") === 0) continue;  // 记忆预检索块：不渲染成用户气泡
    if (m.role === "system") {
      flushGroup();
      pendingHolder = null; orphanHolder = null;   // 明细区结束，后续消息回到常规顺序
      const c = m.content || "";
      const shown = c.length > 80 ? c.slice(0, 80) + "…" : c;
      logEl.appendChild(el("div", "sysnote", "系统提示：" + shown));
      continue;
    }
    const g = m._group;
    if (g != null) {
      if (g !== pendingGroup) { flushGroup(); pendingGroup = g; }
      if (m.role === "user") pendingCols.push({ user: m, assistant: null });
      else if (m.role === "assistant") {
        // 同一 group 内按出现顺序成对：关联到最近一个尚未配对的 user
        const pair = pendingCols.find(p => p.assistant === null) || pendingCols[pendingCols.length - 1];
        if (pair) pair.assistant = m;
      }
    } else {
      flushGroup();
      const holderToPlace = pendingHolder || orphanHolder;
      pendingHolder = null; orphanHolder = null;   // 明细区结束，后续消息回到常规顺序
      if (m.role === "user") {
        addMessage("user", m.content || "", m);
        // 汇总行缺失（异常历史）时保留引用，等下一条 assistant 再安置
        if (holderToPlace) orphanHolder = holderToPlace;
      } else if (m.role === "assistant") {
        const bubble = addAssistantMessage(m.content || "", () => m.content || "", m);
        const trace = traceByMsg && (traceByMsg[m.id] || traceByMsg[String(m.id)]);
        // 先渲染工具痕迹（run_tasks 卡片插到 bubble 之前），再把明细区插到
        // bubble 之前 —— 于是顺序为 run_tasks 卡片 → 明细区 → 汇总答案。
        if (trace) renderAgentTrace(bubble.parentElement, trace);
        // 编排黑板面板按父消息的 orchestrate 工具痕迹还原（插在工具卡片之后）
        if (trace) restoreOrchPanelsInCol(bubble.parentElement, trace);
        if (holderToPlace) {
          const col = bubble.parentElement;
          col.insertBefore(holderToPlace, bubble);
          const row = bubble.closest(".msg");
          if (row) row.classList.add("final-answer");
        }
      }
    }
  }
  flushGroup();
  // 长会话首屏只渲染底部 LAZY_TAIL 条（历史回放路径专用；实时流式追加不受影响）
  if (!lazyExpanded) collapseLazyTail(list, traceByMsg);
  scrollToBottom();
  // 重放 / 切会话 / 清空后统一重建时间轴
  if (typeof rebuildTurnRail === "function") rebuildTurnRail();
}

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
  const line1 = el("div", "sess-line1");
  const name = el("span", "sess-name", s.name || "新会话");
  name.title = s.name || "新会话";
  line1.appendChild(name);
  line1.appendChild(el("span", "sess-dot", "●"));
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
  item.appendChild(acts);
  item.addEventListener("click", () => selectSession(ws.path, s.id));
  item.addEventListener("contextmenu", (e) => {
    e.preventDefault(); e.stopPropagation();
    showCtxMenu(e.clientX, e.clientY, [
      { icon: "📂", label: "打开文件位置", onClick: () => revealPath(ws.path, s.id) },
      { icon: "✎", label: "重命名", onClick: () => renameSession(ws.path, s.id) },
      { icon: archived ? "↩" : "📦", label: archived ? "取消归档" : "归档",
        onClick: () => setSessionArchived(ws.path, s.id, !archived) },
      { icon: "🗑", label: "删除", danger: true, onClick: () => deleteSession(ws.path, s.id) },
    ]);
  });
  return item;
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
async function newSession(wsPath) {
  const p = wsPath || (currentProject ? currentProject.path : null);
  if (!p) { toast("请先选择或新建工作空间"); return; }
  const data = await (await fetch("/api/sessions", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ project: p }),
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
    const custom = document.getElementById("voiceEdgeVoiceCustom");
    if (custom) custom.value = "";
    const sid = document.getElementById("voiceSid");
    if (sid) {
      const s = String(v.tts_sid ?? 47);
      if (![...sid.options].some(o => o.value === s)) sid.appendChild(new Option(s, s));
      sid.value = s;
    }
    const sp = document.getElementById("voiceSpeed");
    if (sp) sp.value = v.tts_speed ?? 1.0;
    _voiceLoaded = true;
  } catch (e) {
    _voiceStatus("✗ 加载失败：" + e.message, "bad");
  }
}

function _voiceCollect() {
  const eng = document.getElementById("voiceEngine").value;
  const custom = (document.getElementById("voiceEdgeVoiceCustom").value || "").trim();
  const edgeVoice = custom || document.getElementById("voiceEdgeVoice").value;
  const sidRaw = document.getElementById("voiceSid").value;
  const sid = parseInt(sidRaw, 10);
  const speedRaw = document.getElementById("voiceSpeed").value;
  const speed = parseFloat(speedRaw);
  if (!Number.isInteger(sid) || sid < 1 || sid > 256)
    return { error: "Kokoro 音色 sid 必须是 1~256 的整数" };
  if (!(speed >= 0.5 && speed <= 2.0))
    return { error: "语速必须在 0.5 ~ 2.0 之间" };
  if (!edgeVoice) return { error: "edge 音色不能为空" };
  return { values: { tts_engine: eng, tts_edge_voice: edgeVoice, tts_sid: sid, tts_speed: speed } };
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

function _voicePreview() {
  const btn = document.getElementById("voicePreview");
  const c = _voiceCollect();
  if (c.error) { _voiceStatus("✗ " + c.error, "bad"); return; }
  const v = c.values;
  btn.disabled = true;
  _voiceStatus("合成中…");
  fetch("/api/tts", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      text: "你好，我是方块。这是按你当前设置合成的语音试听。",
      sid: v.tts_sid, speed: v.tts_speed,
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
      _voiceStatus("✓ 试听完成", "ok");
    })
    .catch(e => _voiceStatus("✗ 试听失败：" + e.message, "bad"))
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
function buildTaskCol(instruction, aMsg, opts = {}) {
  const col = el("div", "task-col");
  const head = el("div", "task-col-head");
  head.appendChild(el("span", "task-col-title", opts.title || "任务"));
  const status = el("span", "task-col-status", opts.status || "");
  if (opts.statusClass) status.className = "task-col-status " + opts.statusClass;
  head.appendChild(status);
  if (opts.stop) {
    const sb = el("button", "mini stop-task", "⏹ 停止");
    sb.addEventListener("click", opts.stop);
    head.appendChild(sb);
  }
  // 列头可点：打开任务详情弹层（指令全文 + 结果 + 操作），列表区保持紧凑
  head.style.cursor = "pointer";
  head.title = "点击查看任务详情";
  head.addEventListener("click", (e) => {
    if (e.target.closest("button")) return;  // 停止按钮不触发弹层
    openTaskModal({
      title: opts.title || "任务",
      status: (col._status ? col._status.textContent : "") || (opts.status || ""),
      instruction: instruction || "",
      content: (col._body && col._body._msg && col._body._msg.content) || "",
    });
  });
  col.appendChild(head);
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
  });
  holder.appendChild(bar);
  return holder;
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
function handleTasksPlan(obj, bubble) {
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
  taskBusy = true;               // 标记子任务执行中
  agentSplitReqId = obj.request_id || null;  // 分栏列单任务停止用

  // —— 会话流里的顺序定位（在这一刻一次性定死，后续不再移动）——
  // run_tasks 的 tool_call 事件早于本事件到达，工具卡片已插在父气泡行的 .col 里、
  // 汇总气泡之前。把「过程区」容器插进同一个 .col、紧跟工具卡片之后（bubble 之前），
  // 此后所有分栏块一律 append 进容器（见 handleTaskChunk），阅读顺序恒为：
  //   用户提问 → ⚡ run_tasks 拆分卡片 → ⚡ 子任务明细 → 🤖 汇总答案
  // 旧做法是把容器 append 到 logEl 顶层、再把父行整体挪到它之后 —— 明细区因此
  // 排在 run_tasks 卡片**上方**（用户反馈的顺序问题），已修正。
  const holder = buildSubtaskHolder(tasks.length);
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
    llmGroup(entry.request_id || entry.id).status = entry.reason || "completed";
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
function logStatusLabel(s) {
  if (s === "running") return "执行中…";
  if (s === "completed") return "✓ 完成";
  if (s === "max_rounds") return "⚠ 轮数上限";
  if (s === "stopped") return "⏸ 已停止";
  return s || "…";
}
function logStatusClass(s) {
  if (s === "completed") return "ok";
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
  head.appendChild(el("span", "log-chip " + logStatusClass(g.status), logStatusLabel(g.status)));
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
  if (!text || tasks.size === 0) return;
  const t = Array.from(tasks.values()).pop();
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

document.getElementById("sidebarToggle").addEventListener("click", openSidebar);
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
  const mk = (label, text, cls) => {
    if (!text) return;
    const sec = el("div", "task-modal-sec" + (cls ? " " + cls : ""));
    sec.appendChild(el("div", "task-modal-sec-label", label));
    sec.appendChild(el("div", "task-modal-sec-body", text));
    body.appendChild(sec);
  };
  mk("📋 指令", opts.instruction || "");
  if (opts.deps && opts.deps.length) mk("🔗 依赖", opts.deps.join(", "));
  mk("📄 执行结果", opts.content || "");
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
  sid: 0, speed: 1.0, engine: "auto", edgeVoice: "",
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
window.__voiceEnabled = false;

async function loadVoiceState(attempt) {
  attempt = attempt || 0;
  try {
    const r = await fetch("/api/voice", { cache: "no-store" });
    const d = await r.json();
    window.__voiceEnabled = !!d.enabled;
    _voice.ready = !!d.ready;
    _voice.loading = !!d.loading;
    if (Number.isFinite(Number(d.tts_sid))) _voice.sid = Number(d.tts_sid);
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
      if (tasks.size > 0 || taskBusy) {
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
    + _voice.sid + "|" + _voice.speed + "|" + text;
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
      body: JSON.stringify({ text: text, sid: _voice.sid,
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
          body: JSON.stringify({ text: text, sid: _voice.sid,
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
    body: JSON.stringify({ text: body, sid: _voice.sid,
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
