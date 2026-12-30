"""全局配置：端口、路径、模型默认配置、上下文管理策略等常量。

配置文件分两层（同一时刻只有一份「整份生效」，不做逐段叠加）：
  1. 用户级配置 ~/.dsone/config.json —— 所有设置面板的保存目标；存在时整份生效；
  2. 项目根 config.json —— 只读兜底 / 模板；用户级配置不存在时才加载它，
     并且在首次保存时被完整复制成用户级配置的基底（不会丢掉 model / context /
     permissions / mcp / skills / prompts 等其它段落）。
  3. 本文件内置的默认值永远兜底：缺字段时逐段 deep merge。
部署相关的 HOST / PORT 仍由环境变量控制（见下）。
"""
from __future__ import annotations

import json
import os
import re
import threading
import uuid
from copy import deepcopy
from typing import Any

from .prompt import (BASH_TOOL_PROMPT, CODE_TOOL_PROMPT, MEMORY_TOOL_PROMPT,
                     ORCHESTRATE_TOOL_PROMPT, SCHEDULE_TASK_PROMPT, SYSTEM_PROMPT,
                     TASK_TOOL_PROMPT, WEBFETCH_TOOL_PROMPT,
                     WEBSEARCH_TOOL_PROMPT)
from .mcp_config import (NAME_RE as _MCP_NAME_RE, infer_transport,
                         parse_mcp_json, to_mcp_json)
# 权限模型默认值集中定义在 app/permissions.py，避免两处默认值漂移。
from .permissions import (DEFAULT_PERMISSIONS as _PERM_DEFAULTS,
                          VALID_MODES as _PERM_MODES,
                          VALID_SECURITY_MODES as _PERM_SECURITY_MODES)

# config.json 的「读-改-写-热重载」整段事务锁，以及 reload 的 clear+update 窗口锁。
# 用 RLock：save_* 持锁后还要调用 reload_config()。
_CONFIG_LOCK = threading.RLock()

# HTTP 服务监听地址 / 端口（可用环境变量 CHAT_HOST / CHAT_PORT 覆盖）
# 手机 / 其它设备访问：CHAT_HOST=0.0.0.0 监听局域网（务必同时设 CHAT_TOKEN，
# 否则同网段任何人都能操作这台机器）；更安全的做法是走 Tailscale 等 VPN，保持 127.0.0.1。
HOST = os.environ.get("CHAT_HOST", "127.0.0.1")
PORT = int(os.environ.get("CHAT_PORT", "4466"))

# 访问 token：设置后所有 /api/* 请求必须携带正确的 X-DSone-Token 头（或 ?token= 查询参数）。
# 留空 = 不启用（仅建议 127.0.0.1 本地监听时使用）；非本地监听时 server 启动会给出警告。
CHAT_TOKEN = os.environ.get("CHAT_TOKEN", "").strip()

# 项目根目录（dsone/）
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# 前端页面文件
INDEX_HTML = os.path.join(PROJECT_ROOT, "static", "index.html")

# 静态资源目录（styles.css + app-*.js 拆分的前端文件，仍全部本地、无 CDN 依赖）
STATIC_DIR = os.path.join(PROJECT_ROOT, "static")

# 工作空间内的数据目录名：任何工作空间文件夹内都会创建这个隐藏目录，
# 用于与用户自己的文件隔离（工作空间可以是任意文件夹，如项目源码目录）。
WS_DATA_DIRNAME = ".dsone"

# 会话容器名：数据目录下再分一层，专门收会话文件夹。
# 这样工作空间以后要加别的部分（如其它模块的数据）时，直接放在数据目录下，
# 与会话互不干扰——工作空间 / 会话之间因此是「工作空间 → 数据目录 → 会话容器 → 会话」。
SESSIONS_DIRNAME = "sessions"

# 工作空间容器：用户目录下 .dsone/
# · 未指定工作空间时，在其下新建一个以「当前时间」命名的文件夹作为默认工作空间；
# · 指定了文件夹地址时，直接以该文件夹作为工作空间。
# 两种情况都统一在工作空间根下建 <root>/.dsone/ 存放数据：
#   .dsone/workspace.json        工作空间元信息
#   .dsone/sessions/<sid>/       每个会话一个文件夹（context.json / agent-history.json）
#   .dsone/skills/               技能目录（与会话容器平级）
#   .dsone/settings.json         工作空间设置
PROJECTS_ROOT = os.path.join(os.path.expanduser("~"), ".dsone")

# 外部（指定地址）工作空间登记表：默认容器里的工作空间靠扫描目录即可发现，
# 而外部工作空间散落在任意位置，必须登记才能在下一次启动时仍列出来。
WS_REGISTRY_PATH = os.path.join(PROJECTS_ROOT, "registry.json")

# 项目根的配置模板 / 只读兜底（缺失或字段不全时回退到内置默认值）。
# 首次从设置面板保存配置后，它就不再被写入，也不再是生效来源。
CONFIG_JSON_PATH = os.path.join(PROJECT_ROOT, "config.json")

# 用户级「生效配置」：放在 dsone 应用数据目录（默认工作空间 ~/.dsone/）里，
# 与会话 / skills / settings.json 平级，但不属于任何一个具体工作空间。
# 放在这里而不是 <工作空间>/.dsone/ 的原因：本模块派生的是**进程级全局单例**
# （TOOLS_CONFIG 等被多处 from-import 快照引用），按工作空间切换会让并发请求
# 互相串味，还会让 L0 文本与 compute_identity() 指纹漂移、打废前缀缓存。
# 允许用环境变量覆盖（单元脚本隔离 / 多实例部署），只影响本进程；
# 不设时就是 ~/.dsone/config.json。
USER_CONFIG_JSON_PATH = os.path.abspath(os.path.expanduser(
    os.environ.get("DSONE_USER_CONFIG_PATH")
    or os.path.join(PROJECTS_ROOT, "config.json")))

# 最近一次加载的诊断信息（供 /api/config 回显，坏配置时能一眼看出回落原因）。
_CONFIG_LOAD_ERROR = ""

# ----------------------- 内置默认值 -----------------------
# 模型默认配置：本机 llama-server（OpenAI 兼容）
# model_id 按 llama-server 实际托管的服务填写（bonsai-27b / ornith-9b / qwen3.8-27b …）
_DEFAULT_MODEL: dict[str, Any] = {
    "model_id": "xxs-128k",
    "api_base": "http://127.0.0.1:5757/v1",
    "api_key": "sk-no-key-required",  # 本地服务无需真实 key
    # 是否关闭 qwen3 系 thinking 模型的思考输出（llama.cpp / vLLM 透传
    # chat_template_kwargs）。这是「完全无配置文件」时的保守回退；实际生效值由
    # config.json 覆盖（当前两份配置均为 false = 开启思考，思考内容实时推给前端
    # 渲染成「💭 思考过程」折叠块）。内部辅助调用（摘要 512 / 规划 1024）经
    # call_llm 强制关闭 thinking，见 llm._create_with_fallback 的
    # force_disable_thinking；服务端不认该字段时自动降级重试。
    # 注意：此值在 compute_identity 指纹内，改动会让历史会话下一轮 KV 全 miss 一次。
    "disable_thinking": True,
    # 开启 thinking 时，单次请求允许模型最多用多少 token 思考（llama.cpp b9982+
    # / KVMem fork 的逐请求 reasoning_budget_tokens）。思考与正文原本共用
    # max_tokens，长工具循环里思考能膨胀到几万字符把预算吃光；限流后正文预算
    # 独立，不再需要靠猜 max_tokens 或自动续写兜底。
    # 这是**采样参数**、不进 chat template，也不在 compute_identity 指纹内，
    # 因此改动不会打废 KV 前缀缓存。0 / 负数 = 不启用（回到旧行为）；
    # 服务端不认该字段时 llm._create_with_fallback 会自动去掉重试。
    "reasoning_budget_tokens": 3072,
    # 单次 LLM 请求的 HTTP 超时（秒）。openai SDK 默认 read=600s，配合它自己的
    # max_retries=2，最坏情况一次 call_llm 能挂住十几分钟——前端早已断开、
    # 会话线程仍占着。收紧到 180s：本机 llama-server 正常单轮生成远快于此，
    # 真超时说明服务端卡死，早失败比让 agent 循环干等有意义。
    # 注意：不进 compute_identity 指纹（纯传输层参数，不影响 KV 前缀）。
    "llm_timeout_seconds": 180,
}

# 上下文管理策略默认配置（详见 app/context_manager.py）
_DEFAULT_CONTEXT: dict[str, Any] = {
    # 兼容旧配置：passthrough/summary 等价（阈值下完整历史、阈值上冻结摘要
    # 分叉），truncate 为阈值上的压缩方式（固定前缀+尾部窗口）。
    # 本机 5757 是 radiance-kvmem-server（自带 128-token KV 块跨轮复用），
    # 默认用 passthrough 把完整历史交给后端，避免裁剪打断公共前缀；
    # 换 llama.cpp / vLLM 等严格前缀后端时把 strategy 改成 summary。
    "strategy": "passthrough",
    # 单一压缩阈值（token 数，原「内存安全阀」阈值）：历史达到该值即触发
    # 压缩（方式由 strategy 决定），避免本机 KV 历史缓存撑爆内存。
    # 0 = 不限制，只保留后端窗口硬上限保护。
    "compression_threshold": 80000,
    "truncate": {
        "max_history_turns": 40,        # 历史条数最大值（非 system 消息），0 表示不限
        "max_history_tokens": 60000,    # 历史 token 最大值，0 表示不限
        "reserve_response_tokens": 2048,  # 为模型回复预留的 token 预算
        "keep_head_turns": 4,          # L0 之后固定保留的最早消息条数（稳定锚）
    },
    "summary": {
        "trigger_turns": 30,            # 近期消息超过该条数则生成新分叉
        "trigger_tokens": 30000,         # 或近期 token 超过该值则生成新分叉
        "keep_recent_turns": 20,        # 分叉时保留最近 N 条不压缩
        "summary_prompt": (
            "请阅读下面的对话记录，用一段简洁、信息密度高的中文摘要提炼其中的关键事实、"
            "用户偏好、已完成的任务与待办事项，并保留对后续对话有用的细节；忽略寒暄与冗余"
            "内容。只输出摘要正文，不要加任何前缀或解释。"
        ),
        "summary_role": "system",        # 摘要消息的角色：system | user
        "fallback_to_truncate": True,    # 摘要失败时是否回退到丢弃式
    },
    # 工具结果写回历史后的体积治理（详见 app/tool_history.py）
    "tool_history": {
        "enabled": True,                # 关掉即回到旧行为（轨迹不落盘）
        "max_result_chars": 2000,       # 单条 tool 结果落盘上限（首尾保留）
        "max_arguments_chars": 1000,    # 单条 arguments 上限，超长换合法 JSON 占位
        "keep_recent_rounds": 2,        # 只留最近 2 轮完整结果，更早的占位化；0=不衰减
        "head_ratio": 0.6,              # 截断时首段占比（尾段留给报错）
    },
}

# 后端缓存能力档案的显式覆盖（详见 app/cache_profile.py）。
# 探测失败或 KVMem / llama.cpp 难以区分时，可在 config.json 的 cache_profile
# 段写 {"backend": "...", "max_context": 32768, ...} 强制指定。
_DEFAULT_CACHE_PROFILE: dict[str, Any] = {}

# 回合内引导（Steering）：纯服务端内部控制参数。
# 铁律：这一段**绝不注入 L0 / L3 / tools schema / 任何提示词**，
# 因此开关变化不影响 compute_identity，也不会让历史会话前缀失效。
_DEFAULT_STEERING: dict[str, Any] = {
    "enabled": True,       # 是否允许在 agent 回合内投递引导
    "max_pending": 8,      # 单回合同一时刻最多排队几条
    "max_chars": 2000,     # 单条引导的最大字符数（超出截断，不报错）
}

# Agent 工具默认配置（详见 app/tools.py / app/agent_loop.py）
# bash 工具默认关闭：开启后大模型可执行 shell 命令，请在知晓风险后手动打开。
_DEFAULT_TOOLS: dict[str, Any] = {
    "bash": {
        "enabled": False,               # 是否允许大模型调用 bash
        "timeout_seconds": 30,          # 单条命令超时（秒）
        "max_output_chars": 4000,       # 单条命令输出截断长度（字符）
        "output_head_ratio": 0.7,       # 截断时保留头部的比例（尾部留给报错）
        "live_output": True,            # 长命令实时把新 stdout/stderr 推到前端卡片
        "live_interval_seconds": 1.0,   # 实时输出推送间隔
        "job_kill_on_close": True,      # Windows Job Object：关句柄即杀整棵进程树
        "max_process_memory_mb": 4096,  # 单进程内存上限（0 = 不限制）
        "max_job_memory_mb": 8192,      # 整条命令的内存上限（0 = 不限制）
        "network_policy": "log",        # off / log / ask / deny_private
        "network_allow_loopback": True, # 严格模式下仍放行 127.0.0.1 本机服务
        "network_allow_hosts": [],      # 显式放行的内网主机
        "env_mode": "filtered",         # inherit / filtered / minimal
        "env_allow": [],                # env_mode 下额外保留的变量名
        "env_deny": [],                 # 额外剔除的变量名（支持 XXX* 前缀）
        "max_rounds": 60,               # 单次请求的轮数保险丝；有进展时可按下面规则自动续期
        # 停滞检测（2026-11-19）：把「卡住换方式」从「总轮数上限」里拆出来。
        # 纯服务端参数，不进 L0 / L3 / tools schema / compute_identity。
        "stall_enabled": True,            # 关掉即回到旧的纯倒计时行为
        "stall_threshold": 3,             # 连续 N 轮无进展 → 回喂换策略引导
        "stall_extension_rounds": 20,     # 预算将尽且有进展时每次追加的轮数（0 = 不续期）
        "stall_max_extensions": 10,       # 最多续期几次
        "stall_hard_block_repeat": True,  # 仍打转时拦下与上一轮完全相同的命令
        "stall_no_change_threshold": 4,   # 连续 N 轮零文件改动 → 引导动手或给结论
        # 可选：启动期平台剖面 / 兼容桥接的内部兜底路径；留空 = 自动探测。
        # 这三个字段不在设置面板暴露输入框，需要指定时直接编辑 config.json；
        # Python / Java 等解释器统一在 tools.code.runtimes 里登记。
        "bash_path": "",               # 统一 shell 用（Git Bash / bash.exe）
        "powershell_path": "",         # command_type=powershell 桥接用
        "python_path": "",             # command_type=python 桥接 / 裸 python 别名替换用
        # 动作类意图的首轮强制 tool_choice="required"：提示词被模型绕过
        # （不调工具直接编「已执行/已验证」）时的硬兜底。子任务循环不受影响。
        "force_tool_call_on_action": True,
        # 危险命令黑名单：命中即拒绝执行（小写化 + 压缩空白后做子串匹配）
        "blocked_patterns": [
            "rm -rf /", "rm -rf /*", "mkfs", "dd if=", ":(){",
            "shutdown", "reboot", "halt", "poweroff",
            "> /dev/sd", "chmod -r 777 /",
        ],
        # 命令前缀白名单：空数组 = 不限制（仅受黑名单约束）；
        # 非空 = 只允许以这些前缀开头的命令（如 ["ls", "cat", "echo"]）
        "allowed_prefixes": [],
        # 允许写入的根目录（绝对路径）：只管「写边界」，等价于
        # permissions.additionalDirectories；当前工作空间始终隐式允许。
        "allowed_roots": [],
        # 红绿 diff 的独立扫描根：与写边界解耦，避免一个字段两种效果。
        # 空数组 = 工作空间根 + 会话目录（外加旧 allowed_roots 兼容）。
        "diff_roots": [],
    },
    # 代码执行（run_code）：运行时放在配置层，新增 Python / Java / Node 环境
    # 只加一条记录，不改 tools schema（也就是不改 compute_identity 指纹）。
    "schedule_task": {
        "enabled": True,               # 定时任务：到点向会话注入指令跑一轮 agent 回合
        "max_jobs_per_workspace": 20,  # 单工作空间任务数上限
    },
    "memory": {
        "prefetch_enabled": True,    # 预检索：每轮自动注入相关记忆（独立消息，缓存安全）
        "prefetch_top_n": 3,         # 预检索注入条数上限
        "prefetch_min_chars": 4,     # 短于此长度的用户消息不触发预检索
        "enabled": True,               # 长期记忆：~/.dsone/memory/*.md
        "max_content_chars": 20000,   # read/search 单次回喂模型的最大字符数
        "rerank_enabled": False,      # L3.5：search 结果 27B 重排（默认关，按需开）
        "rerank_top_k": 8,            # 送重排的候选上限（候选 >=3 才触发）
    },
    "code": {
        "enabled": True,
        "timeout_seconds": 60,         # 单段代码超时（秒）
        "max_output_chars": 4000,      # 输出截断长度（字符）
        "runtimes": [
            {"id": "python", "label": "Python（服务进程 / 已配置解释器）",
             "kind": "interpreter", "exe": "", "ext": ".py", "template": ""},
            {"id": "java", "label": "Java（PATH 自动探测）",
             "kind": "interpreter", "exe": "", "ext": ".java", "template": ""},
        ],
    },
    # 任务拆分（run_tasks）：让 Agent 自己判断需求能否拆成多个子任务并执行。
    # 本身不执行任何命令（是否跑命令由子任务里的 bash 决定），默认开启；
    # 关闭后 Agent 不再具备自动拆分能力。
    "run_tasks": {
        "enabled": True,               # 是否允许 Agent 调用 run_tasks 自动拆分执行
        "max_tasks": 6,                # 单次拆分的子任务数量上限（防止过度发散）
    },
    # 多 Agent 编排（orchestrate）：supervisor-worker + 持久黑板，长任务动态编排。
    # worker 复用 run_agent_loop 真实工具集；黑板落盘会话目录 orchestration/ 下，
    # 支持多波次、依赖编排、动态改派、断点续跑。
    "orchestrate": {
        "enabled": True,               # 是否允许 Agent 调用 orchestrate
        "max_waves": 5,                # 波次上限（supervisor 最多规划几轮）
        "max_workers": 4,              # 单波次并行 worker 上限
    },
    # 网页搜索（websearch）：让 Agent 查询互联网资料，回喂搜索结果给模型。
    # 默认关闭：涉及联网请求，请在知晓后会手动打开（前端「Agent 工具」面板）。
    # provider 主源 + fallback 备用源：主源失败 / 0 结果时自动切换，
    # 并把每个源的真实失败原因拼进 error，方便排查「搜不到」到底是网络还是解析。
    "websearch": {
        "enabled": False,              # 是否允许 Agent 调用 websearch 搜索网页
        "provider": "searxng",         # 主源：searxng / bing / duckduckgo
        "endpoint": "",                # 空 = 按 provider 回落 app/tools.py 内置地址
        "engines": "",                 # SearXNG 引擎白名单（逗号分隔，空 = 服务端默认）
        "language": "",                # 搜索语言（如 zh-CN，空 = 服务端默认）
        "fallback": "bing",            # 备用源（逗号分隔，空 = 不回退）
        "max_results": 5,              # 单次搜索回喂的最大结果条数
        "timeout_seconds": 20,         # 单个搜索源的请求超时（秒）
    },
    # 网页抓取（webfetch）：给定具体 URL，抓页面正文并转成纯文本回喂模型。
    # 与 websearch 配成「先搜链接 → 再读原文」。默认关闭：涉及联网请求，
    # 且页面内容属于不可信外部输入，请在知晓后手动打开。
    # 安全参数（超时 / 体积 / 跳转 / 内网开关）一律由服务端配置掌握，
    # 模型只能用 max_chars 调小回喂长度，不能放宽这些限制。
    "webfetch": {
        "enabled": False,              # 是否允许 Agent 调用 webfetch 抓取网页
        "max_chars": 12000,            # 回喂模型的正文上限（字符）
        "timeout_seconds": 20,         # 单次抓取超时（秒）
        "max_bytes": 2000000,          # 响应体读取上限（字节），防止大页面吃满内存
        "max_redirects": 3,            # 允许的最大跳转次数（逐跳做内网校验）
        "allow_private": False,        # 是否允许抓取内网 / 本机地址（默认拒绝，防 SSRF）
        "verify_ssl": True,            # 校验 HTTPS 证书；仅在内网自签 / 代理证书环境临时关闭
    },
    # 跨会话历史检索（search_history）：按关键词搜索所有工作空间的全部会话
    # （含已归档），匹配会话名 / 归档摘要 / 消息正文。纯本地只读操作：
    # 不改文件、不联网，默认开启。
    "search_history": {
        "enabled": True,               # 是否允许 Agent 调用 search_history
        "max_results": 10,             # 单次搜索回喂的最大结果条数
        "max_snippet_chars": 200,      # 命中片段回喂长度（字符）
    },
}

# Claude Code 风格的文件系统权限（config.json 顶层 permissions 段）。
# 独立成段而不是塞进 tools.bash：allow/ask/deny 与 filesystem 都是嵌套结构，
# 不适合 save_tools_config 的扁平字段白名单（与 mcp / skills 同理）。
# 字段语义见 app/permissions.py 模块 docstring。
_DEFAULT_PERMISSIONS: dict[str, Any] = deepcopy(_PERM_DEFAULTS)


# MCP（Model Context Protocol）默认配置：把外部 MCP 服务器的工具挂给 Agent。
# 独立于 tools.*：服务器是「列表型」配置（含 command / args / env / url / headers），
# 不适合塞进 save_tools_config 的扁平字段白名单，故单列顶层 mcp 段 + 独立写入函数。
# 默认全关：stdio 传输会启动外部进程，等同于给模型执行本机程序的能力，必须用户显式开启。
# 服务器在 config.json 里用市面通用的 `mcpServers` 对象保存（name -> 配置），
# 不再是我们内部的 servers 数组；启动时由 _build_mcp_config 归一化成内部列表。
_DEFAULT_MCP: dict[str, Any] = {
    "enabled": False,
    "timeout_seconds": 30,        # 单次握手 / tools/list / tools/call 超时（秒）
    "max_result_chars": 20000,    # 单次工具结果回喂模型的最大字符数
    # 上下文模式：工具一多，把全部 schema 挂进每轮 tools= 会吃掉大量上下文。
    #   auto（默认）: 工具数 <= inline_limit 时全量直挂，超过则只挂 1 个按需发现元工具
    #   discover     : 永远只挂 1 个元工具（list / describe / call），上下文恒定
    #   inline       : 永远全量直挂（旧行为，工具少时省一次工具往返）
    "context_mode": "auto",
    "inline_limit": 6,            # auto 模式下允许全量注入的 MCP 工具数上限
    "mcpServers": {},             # Claude Desktop / Cursor 同款 JSON 格式
    "servers": [],                # 归一化后的内部列表（运行时注入，不单独落盘）
}

# Agent Skills 默认配置：技能本体不写在 config.json（在工作空间的 .dsone/skills/ 里），
# 这里只放全局开关与读取上限。独立成段，不塞进 tools.* 的扁平字段白名单。
# 默认 enabled=true：load_skill 只读本地技能文件、不启动外部进程；是否真正挂给模型
# 还受前端本会话 use_skills 与「是否存在已启用技能」双重约束。
_DEFAULT_SKILLS: dict[str, Any] = {
    "enabled": True,
    "include_global": True,        # 是否把 ~/.dsone/skills/ 的全局技能合并进来
    "max_content_chars": 20000,   # load_skill 单次回喂模型的最大字符数
}

# 外部 CLI 注册表（顶层 cli 段）：登记「本机装了哪些命令行工具」，与 mcp / skills
# 同层但互不混入——mcp 段是 MCP server 专属，skills 目录是技能文件专属，
# cli 段是 bash 路线 CLI 的专属登记处（agent 经 run_bash 直接调用，不包 MCP）。
# 刻意保持薄：只放 command / description / 关联 skill / 风险级；命令树与参数细节
# 一律写进关联的 SKILL.md（load_skill 按需加载），不进 config，避免双份维护。
# 默认 enabled=true：登记本身只往 system prompt 注入几行清单，不执行任何命令。
_DEFAULT_CLI: dict[str, Any] = {
    "enabled": True,
    "items": {},                   # name -> {command, description, skill, risk}
}

# 提示词默认配置（纯文本层，默认值定义在 app/prompt.py）。
# 两层结构：config.json 的 prompts.* 为非空字符串时覆写，为空/缺失时回落
# 下列代码默认值——「代码默认（永远兜底）+ config.json 覆写（前端可编辑）」。
# 注意：工具的 schema（工具名 / 参数结构）不在此列——它与 run_bash 的执行
# 函数强绑定，改名字会让模型开工单与代码取参对不上，故留在 tools.py 不动。
_DEFAULT_PROMPTS: dict[str, str] = {
    "system_prompt": SYSTEM_PROMPT,        # 角色设定（每次对话都注入）
    "bash_tool_prompt": BASH_TOOL_PROMPT,  # 命令执行指南（启用 bash 时追加）
    "code_tool_prompt": CODE_TOOL_PROMPT,  # run_code 指南（启用 code 时追加）
    "run_tasks_prompt": TASK_TOOL_PROMPT,  # run_tasks 拆分指南（启用拆分时追加）
    "orchestrate_prompt": ORCHESTRATE_TOOL_PROMPT,  # 多 agent 编排指南（启用编排时追加）
    "websearch_tool_prompt": WEBSEARCH_TOOL_PROMPT,  # websearch 搜索指南（启用搜索时追加）
    "webfetch_tool_prompt": WEBFETCH_TOOL_PROMPT,   # webfetch 抓取指南（启用抓取时追加）
    "schedule_task_prompt": SCHEDULE_TASK_PROMPT,   # schedule_task 定时任务指南（启用时追加）
    "memory_tool_prompt": MEMORY_TOOL_PROMPT,       # memory 长期记忆指南（启用时追加）
    # 已删除 mcp_tool_prompt / skill_tool_prompt：两者早就不注入上下文，用法分别由
    # mcp_tools 元工具与各工具 schema、load_skill 的 description 承载。旧 config.json
    # 里残留的这两个键属于未知字段，读取时会被忽略，不再出现在面板 / 写入白名单。
}


def _merge_prompts(raw: Any) -> dict[str, str]:
    """合并提示词配置：仅当覆写值为非空字符串时才采用，否则回落代码默认值。"""
    raw = raw if isinstance(raw, dict) else {}
    out: dict[str, str] = {}
    for key, default in _DEFAULT_PROMPTS.items():
        v = raw.get(key)
        out[key] = v if isinstance(v, str) and v.strip() else default
    return out


def _deep_merge(base: dict, override: dict) -> dict:
    """把 override 的字段合并进 base（嵌套 dict 递归，不修改入参）。"""
    out = deepcopy(base)
    for k, v in (override or {}).items():
        if k in out and isinstance(out[k], dict) and isinstance(v, dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = deepcopy(v)
    return out


def _read_json_dict(path: str) -> tuple[dict | None, str]:
    """读一个 JSON 对象文件，返回 (数据, 错误原因)。

    (None, "") 表示文件不存在；(None, 原因) 表示解析失败 / 不是对象。
    utf-8-sig 必须保留：普通 utf-8 读带 BOM 的文件会抛
    "Unexpected UTF-8 BOM"，被静默吞掉后表现为「自定义配置莫名全失效」。
    """
    try:
        with open(path, encoding="utf-8-sig") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data, ""
        return None, "内容不是 JSON 对象"
    except FileNotFoundError:
        return None, ""
    except Exception as exc:  # noqa: BLE001  解析失败不能让服务起不来
        return None, str(exc)


def config_source() -> str:
    """当前生效配置来自哪一层：user（~/.dsone）| project（项目根兜底）。"""
    return "user" if os.path.isfile(USER_CONFIG_JSON_PATH) else "project"


def active_config_path() -> str:
    """当前生效配置文件的绝对路径（模型读配置时也必须用这个，不能用项目根）。"""
    return USER_CONFIG_JSON_PATH if config_source() == "user" else CONFIG_JSON_PATH


def config_status() -> dict:
    """供 /api/config 回显：生效路径、来源、最近一次读取异常。"""
    return {
        "config_path": active_config_path(),
        "config_source": config_source(),
        "user_config_path": USER_CONFIG_JSON_PATH,
        "project_config_path": CONFIG_JSON_PATH,
        "load_error": _CONFIG_LOAD_ERROR,
    }


def _load_config_json() -> dict:
    """加载生效配置：用户级优先，缺失则整份回落项目根 config.json。

    用户级文件存在但损坏时不让服务带着「代码默认值」静默运行：打印原因、
    记录诊断，并临时回落项目根配置（保留可用性，用户可手动修好或删掉它）。
    """
    global _CONFIG_LOAD_ERROR
    _CONFIG_LOAD_ERROR = ""
    path = active_config_path()
    data, err = _read_json_dict(path)
    if data is not None:
        return data
    if not err:
        return {}
    _CONFIG_LOAD_ERROR = f"读取 {path} 失败：{err}"
    print(f"[config] {_CONFIG_LOAD_ERROR}")
    if path != CONFIG_JSON_PATH:
        fallback, ferr = _read_json_dict(CONFIG_JSON_PATH)
        if fallback is not None:
            _CONFIG_LOAD_ERROR += "；已临时回落项目根 config.json"
            print("[config] 已临时回落项目根 config.json")
            return fallback
    return {}


# 加载系统配置（启动时执行一次；如需热更新可调用 reload_config）
_APP_CONFIG = _load_config_json()

# 模型默认配置（覆盖 /api/config 与 llm 默认值）
DEFAULT_CONFIG: dict[str, Any] = _deep_merge(_DEFAULT_MODEL, _APP_CONFIG.get("model", {}))

# 上下文管理策略配置
CONTEXT_CONFIG: dict[str, Any] = _deep_merge(_DEFAULT_CONTEXT, _APP_CONFIG.get("context", {}))

# Agent 工具配置（bash 等）
TOOLS_CONFIG: dict[str, Any] = _deep_merge(_DEFAULT_TOOLS, _APP_CONFIG.get("tools", {}))

# 提示词配置（生效值：prompts.* 非空覆写，否则回落代码默认值）
PROMPTS_CONFIG: dict[str, str] = _merge_prompts(_APP_CONFIG.get("prompts", {}))

# 后端能力档案的显式覆盖（空 = 完全自动探测）
CACHE_PROFILE_CONFIG: dict[str, Any] = _deep_merge(
    _DEFAULT_CACHE_PROFILE, _APP_CONFIG.get("cache_profile", {}))

def _build_mcp_config(raw: Any) -> dict[str, Any]:
    """把 config.json 的 mcp 段归一化：mcpServers 对象 → 内部 servers 列表。

    两种落盘格式都吃：
      * 推荐/默认：{"mcpServers": {"name": {...}}}（可直接从 Claude / Cursor 复制）
      * 兼容旧版：{"servers": [{"name": ..., ...}]}
    解析失败时回落空列表（服务照常启动，错误在 /api/mcp 状态里可见），
    绝不因为一段手写坏 JSON 让整个后端起不来。
    """
    out = _deep_merge(_DEFAULT_MCP, raw if isinstance(raw, dict) else {})
    servers, _err = parse_mcp_json(raw or {})
    out["servers"] = servers
    out["mcpServers"] = to_mcp_json(servers)["mcpServers"]
    return out


# MCP 服务器配置（顶层 mcp 段，详见 app/mcp.py / app/mcp_config.py）
MCP_CONFIG: dict[str, Any] = _build_mcp_config(_APP_CONFIG.get("mcp", {}))

# Skills 全局配置（顶层 skills 段；技能文件本体在 .dsone/skills/，见 app/skills.py）
SKILLS_CONFIG: dict[str, Any] = _deep_merge(_DEFAULT_SKILLS,
                                            _APP_CONFIG.get("skills", {}))


# 外部 CLI 注册表（顶层 cli 段；用法清单注入 system prompt，见 app/tools.py）
CLI_CONFIG: dict[str, Any] = _deep_merge(_DEFAULT_CLI,
                                         _APP_CONFIG.get("cli", {}))

# 文件系统权限（顶层 permissions 段；判定逻辑在 app/permissions.py）
PERMISSIONS_CONFIG: dict[str, Any] = _deep_merge(
    _DEFAULT_PERMISSIONS, _APP_CONFIG.get("permissions", {}))

# 回合内引导（顶层 steering 段；邮箱实现在 app/steering.py）
STEERING_CONFIG: dict[str, Any] = _deep_merge(
    _DEFAULT_STEERING, _APP_CONFIG.get("steering", {}))

# 通知推送（多渠道）：app/notify.py 使用。
# 结构：{ "feishu": {...}, "wechat": {...}, "events": {push_chat_done: ...} }
# 渠道字段白名单：前端可写入 config.json 的渠道字段（新渠道在 notify.py 登记
# sender 后，在这里加一行字段表即可）。事件开关白名单见 _NOTIFY_EVENT_KEYS。
_NOTIFY_CHANNEL_FIELD_SCHEMA: dict[str, dict[str, tuple[str, Any]]] = {
    "feishu": {
        "enabled": ("bool", None),
        "app_id": ("str", None),
        "app_secret": ("str", None),
        "open_id": ("str", None),
        "base_url": ("str", None),
    },
    # wechat 预留：实现后在 notify.py 登记 sender，这里同步加字段表
    "wechat": {
        "enabled": ("bool", None),
        "webhook": ("str", None),
    },
}
_NOTIFY_EVENT_KEYS = ("push_chat_done", "push_job_done", "push_approval",
                      "push_restart")


def normalize_notify_cfg(raw: Any) -> dict:
    """把任意来源的 notify 段归一化成 {渠道: {字段}, "events": {...}}。

    兼容旧版扁平结构（顶层直接 app_id/app_secret/open_id/base_url + 事件开关）：
    自动收进 feishu 子段。任务级 / 工作空间级 / 全局三层共用同一函数，
    保证结构一致、合并逻辑通用。
    """
    if not isinstance(raw, dict):
        raw = {}
    out: dict[str, Any] = {}
    events: dict[str, bool] = {}
    flat_feishu: dict[str, Any] = {}
    for k, v in raw.items():
        if k in _NOTIFY_EVENT_KEYS:
            events[k] = bool(v)
        elif k == "events":
            if isinstance(v, dict):
                for ek, ev in v.items():
                    if ek in _NOTIFY_EVENT_KEYS:
                        events[ek] = bool(ev)
        elif k in _NOTIFY_CHANNEL_FIELD_SCHEMA:
            sub = v if isinstance(v, dict) else {}
            out[k] = {fk: fv for fk, fv in sub.items()
                      if fk in _NOTIFY_CHANNEL_FIELD_SCHEMA[k]}
        elif k in _NOTIFY_CHANNEL_FIELD_SCHEMA["feishu"]:
            # 旧扁平结构：收进 feishu
            flat_feishu[k] = v
        # 未知键丢弃（白名单外的渠道 / 字段不进入内存配置）
    if flat_feishu:
        cur = dict(out.get("feishu") or {})
        for k, v in flat_feishu.items():
            cur.setdefault(k, v)
        out["feishu"] = cur
    out["events"] = events
    return out


NOTIFY_CONFIG: dict[str, Any] = normalize_notify_cfg(_APP_CONFIG.get("notify"))


def reload_config() -> None:
    """原地热加载配置；持锁避免读侧看到 clear 与 update 之间的空窗。"""
    with _CONFIG_LOCK:
        _reload_config_unlocked()


def _reload_config_unlocked() -> None:
    """重新从 config.json 读取配置（修改 config.json 后可在运行时调用热加载）。

    注意：原地更新（clear + update）而非重绑定——server 等模块是
    `from .config import TOOLS_CONFIG` 的快照引用，重绑定会让它们继续持有
    旧对象（实测踩过：前端保存工具配置后，GET /api/config 仍返回旧值）。
    """
    global _APP_CONFIG
    _APP_CONFIG = _load_config_json()
    new_model = _deep_merge(_DEFAULT_MODEL, _APP_CONFIG.get("model", {}))
    new_context = _deep_merge(_DEFAULT_CONTEXT, _APP_CONFIG.get("context", {}))
    new_tools = _deep_merge(_DEFAULT_TOOLS, _APP_CONFIG.get("tools", {}))
    new_prompts = _merge_prompts(_APP_CONFIG.get("prompts", {}))
    new_profile = _deep_merge(_DEFAULT_CACHE_PROFILE,
                              _APP_CONFIG.get("cache_profile", {}))
    new_mcp = _build_mcp_config(_APP_CONFIG.get("mcp", {}))
    new_skills = _deep_merge(_DEFAULT_SKILLS, _APP_CONFIG.get("skills", {}))
    new_cli = _deep_merge(_DEFAULT_CLI, _APP_CONFIG.get("cli", {}))
    new_permissions = _deep_merge(_DEFAULT_PERMISSIONS,
                                  _APP_CONFIG.get("permissions", {}))
    new_steering = _deep_merge(_DEFAULT_STEERING,
                               _APP_CONFIG.get("steering", {}))
    new_notify = normalize_notify_cfg(_APP_CONFIG.get("notify"))
    DEFAULT_CONFIG.clear(); DEFAULT_CONFIG.update(new_model)
    CONTEXT_CONFIG.clear(); CONTEXT_CONFIG.update(new_context)
    TOOLS_CONFIG.clear(); TOOLS_CONFIG.update(new_tools)
    PROMPTS_CONFIG.clear(); PROMPTS_CONFIG.update(new_prompts)
    CACHE_PROFILE_CONFIG.clear(); CACHE_PROFILE_CONFIG.update(new_profile)
    MCP_CONFIG.clear(); MCP_CONFIG.update(new_mcp)
    SKILLS_CONFIG.clear(); SKILLS_CONFIG.update(new_skills)
    CLI_CONFIG.clear(); CLI_CONFIG.update(new_cli)
    PERMISSIONS_CONFIG.clear(); PERMISSIONS_CONFIG.update(new_permissions)
    STEERING_CONFIG.clear(); STEERING_CONFIG.update(new_steering)
    NOTIFY_CONFIG.clear(); NOTIFY_CONFIG.update(new_notify)
    # 配置变了（尤其 api_base / 模型）必须让探测缓存失效
    from . import cache_profile, mcp
    cache_profile.invalidate()
    # servers / enabled 变化时才真正断连并重发现工具（指纹比较，改提示词不误伤）
    mcp.invalidate()


def get_context_config() -> dict[str, Any]:
    """返回当前上下文管理策略配置（副本）。"""
    return deepcopy(CONTEXT_CONFIG)


def get_tools_config() -> dict[str, Any]:
    """返回当前 Agent 工具配置（副本）。"""
    return deepcopy(TOOLS_CONFIG)


def get_prompts_config() -> dict[str, str]:
    """返回当前提示词配置（生效值副本：覆写或代码默认）。"""
    return deepcopy(PROMPTS_CONFIG)


def get_cache_profile_config() -> dict[str, Any]:
    """返回后端能力档案的显式覆盖（副本）。"""
    return deepcopy(CACHE_PROFILE_CONFIG)


def get_mcp_config() -> dict[str, Any]:
    """返回当前 MCP 配置（副本）。"""
    return deepcopy(MCP_CONFIG)


def get_skills_config() -> dict[str, Any]:
    """返回当前 Skills 全局配置（副本）。"""
    return deepcopy(SKILLS_CONFIG)


def get_cli_config() -> dict[str, Any]:
    """返回当前外部 CLI 注册表（副本）。"""
    return deepcopy(CLI_CONFIG)


def get_permissions_config() -> dict[str, Any]:
    """返回当前生效的文件系统权限配置（副本）。"""
    return deepcopy(PERMISSIONS_CONFIG)


def get_steering_config() -> dict[str, Any]:
    """返回回合内引导配置（副本）。

    每次 /api/steer 都重新读，保证 POST /api/config/reload 后热生效；
    读的是副本，调用方原地改不会污染全局单例。
    """
    return deepcopy(STEERING_CONFIG)


# ===================== 语音配置（voice 段） =====================
_VOICE_DEFAULTS: dict[str, Any] = {
    "enabled": True,        # 总开关：关闭后 /api/asr、/api/tts 返回 503
    "model_dir": "",        # 留空 = 项目根 models/voice/
    "asr_threads": 4,
    "asr_max_input_sec": 180,   # 单次识别音频上限（前端会自动停止录音）
    "vad_model": "",        # 留空 = <model_dir>/silero_vad.onnx；缺失时回退能量法
    "vad_threshold": 0.5,       # Silero VAD 语音概率阈值（越低越敏感）
    "vad_min_silence": 0.30,    # 段尾静音多久封段（秒）
    "vad_min_speech": 0.15,     # 短于此的语音段视为噪声（秒）
    "tts_threads": 4,
    "tts_sid": 47,          # 默认音色：47=zf_xiaoxiao 中文女声（中文女声 45~48，详见 README）
    # 默认用 Matcha zh-en 修复版：离线、中英混读、首帧最快。模型未放置时
    # 可在设置面板切回 auto / edge（在线）或 kokoro（本地 24k）。
    "tts_engine": "matcha",  # auto=edge 优先失败回退本地; edge=仅在线; kokoro/matcha/melo=仅本地
    "tts_edge_voice": "zh-CN-XiaoxiaoNeural",  # edge-tts 音色（晓晓）
    "tts_speed": 1.0,
    "tts_chunk_chars": 40,      # 送进引擎的单个文本块长度（增量朗读首句延迟，实测 30~40 最佳）
    "tts_max_chars": 6000,      # 单次朗读文本硬上限（防滥用）
    "tts_cache_size": 24,       # 合成结果 LRU 条数，0 = 关闭
    "mode": False,              # 语音对话（豆包式）：关思考+收窄工具+自动发送/朗读
    "mode_tools": ["websearch", "webfetch"],  # 语音模式允许的工具白名单
}


def get_voice_config() -> dict[str, Any]:
    """返回语音配置（副本）；每次调用都重读 _APP_CONFIG，reload 后热生效。"""
    raw = _APP_CONFIG.get("voice") or {}
    out = dict(_VOICE_DEFAULTS)
    for k in _VOICE_DEFAULTS:
        if k in raw and raw[k] is not None:
            out[k] = raw[k]
    return out


# 允许前端「语音」面板编辑的 voice 字段白名单：(类型, 取值范围 / 枚举 / None)。
# 不在表内的字段一律拒绝，避免把模型目录、线程数等敏感项从界面写坏。
_VOICE_FIELD_SCHEMA: dict[str, tuple[str, tuple[int, int] | tuple[str, ...] | None]] = {
    "tts_engine": ("enum", ("auto", "edge", "kokoro", "matcha", "melo")),
    "tts_edge_voice": ("str", None),
    "tts_sid": ("int", (1, 256)),
    "tts_speed": ("float", (0.5, 2.0)),
    "mode": ("bool", None),
}


def get_notify_config() -> dict:
    """返回当前通知配置（归一化后的副本：{渠道: {...}, "events": {...}}）。"""
    return deepcopy(NOTIFY_CONFIG)


def save_notify_config(partial: dict) -> tuple[bool, str]:
    """保存全局通知配置（读-改-写-重载整段持锁）。

    partial 结构同 get_notify_config：{渠道: {字段}, "events": {...}}；
    渠道 / 字段 / 事件键均按白名单校验，未知项一律拒绝。
    落盘为嵌套结构（旧扁平结构读时自动归一化，保存后统一写成嵌套）。
    """
    with _CONFIG_LOCK:
        if not isinstance(partial, dict):
            return False, "notify 配置必须是对象"
        base = _read_raw_config()
        if base is None:
            return False, "生效配置解析失败，已保留原文件未修改（详见服务端日志）"
        cur = normalize_notify_cfg(base.get("notify"))
        channels = partial.get("channels")
        if isinstance(channels, dict):
            for ck, csub in channels.items():
                schema = _NOTIFY_CHANNEL_FIELD_SCHEMA.get(ck)
                if schema is None:
                    return False, f"未知通知渠道：{ck}"
                if not isinstance(csub, dict):
                    return False, f"渠道 {ck} 配置必须是对象"
                curc = dict(cur.get(ck) or {})
                for fk, fv in csub.items():
                    if fk not in schema:
                        return False, f"渠道 {ck} 含未知字段：{fk}"
                    coerced, err = _coerce_tool_field(schema[fk][0], fv, fk,
                                                      schema[fk][1])
                    if err:
                        return False, err
                    curc[fk] = coerced
                cur[ck] = curc
        evs = partial.get("events")
        if isinstance(evs, dict):
            for k, v in evs.items():
                if k not in _NOTIFY_EVENT_KEYS:
                    return False, f"未知事件开关：{k}"
                coerced, err = _coerce_tool_field("bool", v, k, None)
                if err:
                    return False, err
                cur["events"][k] = coerced
        if not isinstance(channels, dict) and not isinstance(evs, dict):
            return False, "notify 缺少 channels / events 对象"
        base["notify"] = cur
        if not _write_config_json(base):
            return False, "写入 ~/.dsone/config.json 失败（请检查目录权限）"
        reload_config()
        return True, ""


def save_voice_config(partial: dict) -> tuple[bool, str]:
    """保存语音配置（读-改-写-重载整段持锁），仅接受 _VOICE_FIELD_SCHEMA 白名单字段。"""
    with _CONFIG_LOCK:
        if not isinstance(partial, dict):
            return False, "voice 配置必须是对象"
        base = _read_raw_config()
        if base is None:
            return False, "生效配置解析失败，已保留原文件未修改（详见服务端日志）"
        cur = dict(base.get("voice") or {})
        for fk, fv in partial.items():
            if fk not in _VOICE_FIELD_SCHEMA:
                return False, f"voice 含未知字段：{fk}"
            coerced, err = _coerce_tool_field(_VOICE_FIELD_SCHEMA[fk][0], fv, fk,
                                              _VOICE_FIELD_SCHEMA[fk][1])
            if err:
                return False, err
            cur[fk] = coerced
        base["voice"] = cur
        if not _write_config_json(base):
            return False, "写入 ~/.dsone/config.json 失败（请检查目录权限）"
        reload_config()
        return True, ""


def get_prompts_overridden() -> dict[str, bool]:
    """哪些提示词键在 config.json 里被「非空覆写」。

    get_prompts_config() 返回的是生效值（未覆写时就是代码默认文本），前端拿它
    无法区分「用户自定义过」还是「走的代码默认」——卡片折叠后要看一眼状态，
    所以单独提供这份布尔标记。
    """
    raw = _APP_CONFIG.get("prompts", {}) or {}
    return {k: bool(str(raw.get(k) or "").strip()) for k in PROMPTS_CONFIG}


# ===================== 工具配置写入（前端「Agent 工具」面板持久化） =====================
# 允许前端编辑并写入 config.json 的字段白名单：不在表内的工具 / 字段一律拒绝，
# 避免任意覆写未知配置。值为 (类型, 取值范围 [lo, hi] / 枚举值元组 / None)。
_TOOL_FIELD_SCHEMA: dict[str, dict[str, tuple[str, tuple[int, int] | tuple[str, ...] | None]]] = {
    "bash": {
        "enabled": ("bool", None),
        "timeout_seconds": ("int", (1, 300)),         # 硬顶见 tools.py 的 _MAX_TIMEOUT_SECONDS
        "max_output_chars": ("int", (1, 1_000_000)),
        "output_head_ratio": ("float", (0.3, 0.9)),
        "live_output": ("bool", None),
        "live_interval_seconds": ("float", (0.3, 10.0)),
        "job_kill_on_close": ("bool", None),
        "max_process_memory_mb": ("int", (0, 65536)),
        "max_job_memory_mb": ("int", (0, 65536)),
        "network_policy": ("enum", ("off", "log", "ask", "deny_private")),
        "network_allow_loopback": ("bool", None),
        "network_allow_hosts": ("list_str", None),
        "env_mode": ("enum", ("inherit", "filtered", "minimal")),
        "env_allow": ("list_str", None),
        "env_deny": ("list_str", None),
        "max_rounds": ("int", (1, 500)),
        "stall_enabled": ("bool", None),
        "stall_threshold": ("int", (1, 20)),
        "stall_extension_rounds": ("int", (0, 100)),
        "stall_max_extensions": ("int", (0, 30)),
        "stall_hard_block_repeat": ("bool", None),
        "stall_no_change_threshold": ("int", (1, 20)),
        "bash_path": ("str", None),
        "powershell_path": ("str", None),
        "python_path": ("str", None),
        "force_tool_call_on_action": ("bool", None),
        "blocked_patterns": ("list_str", None),
        "allowed_prefixes": ("list_str", None),
        "allowed_roots": ("list_str", None),
        "diff_roots": ("list_str", None),
    },
    "code": {
        "enabled": ("bool", None),
        "timeout_seconds": ("int", (1, 300)),
        "max_output_chars": ("int", (1, 1_000_000)),
        "runtimes": ("list_obj", None),
    },
    "run_tasks": {
        "enabled": ("bool", None),
        "max_tasks": ("int", (1, 50)),
    },
    "orchestrate": {
        "enabled": ("bool", None),
        "max_waves": ("int", (1, 8)),
        "max_workers": ("int", (1, 6)),
    },
    "websearch": {
        "enabled": ("bool", None),
        "provider": ("enum", ("searxng", "bing", "duckduckgo")),
        "endpoint": ("url", None),        # 主源接口；空串 = 按 provider 回落内置地址
        "engines": ("str", (0, 200)),     # SearXNG 引擎白名单
        "language": ("str", (0, 40)),     # 搜索语言
        "fallback": ("str", (0, 120)),    # 备用源列表
        "max_results": ("int", (1, 20)),
        "timeout_seconds": ("int", (1, 120)),
    },
    "webfetch": {
        "enabled": ("bool", None),
        "max_chars": ("int", (200, 100000)),       # 模型可在服务端上限内调小
        "timeout_seconds": ("int", (1, 120)),
        "max_bytes": ("int", (10000, 20000000)),
        "max_redirects": ("int", (0, 10)),
        "allow_private": ("bool", None),
        "verify_ssl": ("bool", None),
    },
    # 跨会话历史检索：纯本地只读，参数钳制与 run_search_history 保持一致。
    "search_history": {
        "enabled": ("bool", None),
        "max_results": ("int", (1, 20)),
        "max_snippet_chars": ("int", (40, 500)),
    },
    # 长期记忆：~/.dsone/memory/*.md，参数钳制与 tools.py 的 memory 实现保持一致。
    "memory": {
        "enabled": ("bool", None),
        "max_content_chars": ("int", (1, 100000)),
        "rerank_enabled": ("bool", None),
        "rerank_top_k": ("int", (3, 50)),
    },
    # 定时任务：到点向会话注入指令跑一轮 agent 回合。
    "schedule_task": {
        "enabled": ("bool", None),
        "max_jobs_per_workspace": ("int", (1, 100)),
    },
}


def _read_raw_config() -> dict | None:
    """读取本次保存的「基底」原始 dict。

    * 用户级配置已存在 -> 读它，后续保存始终在它上面改；
    * 用户级配置尚未创建 -> 读项目根 config.json 的**完整内容**作为基底。
      这一步是关键：首次保存只提交 tools 段，若直接写一份只有 tools 的
      新文件，model / context / permissions / mcp / skills / prompts 会全丢。
    * 文件不存在 -> {}（将新建）；解析失败 -> None（原文件必须保留，不可覆盖）。
    """
    path = USER_CONFIG_JSON_PATH if os.path.isfile(USER_CONFIG_JSON_PATH) else CONFIG_JSON_PATH
    data, err = _read_json_dict(path)
    if data is not None:
        return deepcopy(data)
    if err:
        # 解析失败：保留原文件，调用方不得覆盖；打印原因便于定位
        print(f"[config] 保存时读取 {path} 失败：{err}")
        return None
    return {}


def _write_config_json(data: dict) -> bool:
    """原子写入用户级配置 ~/.dsone/config.json；项目根 config.json 只读不改。

    临时文件名唯一，避免并发保存互相踩踏；首次写入会自动建好数据目录。
    """
    path = USER_CONFIG_JSON_PATH
    tmp = f"{path}.{uuid.uuid4().hex}.tmp"
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
        return True
    except Exception as exc:
        print(f"[config] 写入 {path} 失败：{exc}")
        return False
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass


def _coerce_tool_field(ftype: str, fv: Any, fk: str, rng):
    """按 schema 校验并规整单个字段；返回 (value, error)。"""
    if ftype == "bool":
        if not isinstance(fv, bool):
            return None, f"{fk} 必须是布尔值"
        return fv, None
    if ftype == "int":
        try:
            iv = int(fv)
        except (TypeError, ValueError):
            return None, f"{fk} 必须是整数"
        if rng:
            iv = max(rng[0], min(rng[1], iv))
        return iv, None
    if ftype == "float":
        try:
            fvv = float(fv)
        except (TypeError, ValueError):
            return None, f"{fk} 必须是数字"
        if rng:
            fvv = max(float(rng[0]), min(float(rng[1]), fvv))
        return round(fvv, 3), None
    if ftype == "list_str":
        if fv is None:
            return [], None
        if not isinstance(fv, list):
            return None, f"{fk} 必须是字符串数组（每行一项）"
        out = []
        for it in fv:
            s = "" if it is None else str(it)
            if s.strip():
                out.append(s)
        return out, None
    if ftype == "list_obj":
        # 运行时注册表：只接受固定字段，id 必填且唯一，避免前端把任意对象
        # 写进 config.json（安全参数一律由服务端白名单决定）。
        if fv is None:
            return [], None
        if not isinstance(fv, list):
            return None, f"{fk} 必须是对象数组"
        fields = ("id", "label", "kind", "exe", "ext", "template")
        rows: list[dict[str, str]] = []
        seen: set[str] = set()
        for item in fv:
            if not isinstance(item, dict):
                return None, f"{fk} 的每一项必须是对象"
            row = {k: ("" if item.get(k) is None else str(item.get(k))[:500])
                   for k in fields}
            rid = row["id"].strip().lower()
            if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,31}", rid):
                return None, (f"{fk} 的 id 只能用小写字母 / 数字 / - / _，"
                              "且必须以字母或数字开头（1-32 字符）")
            if rid in seen:
                return None, f"{fk} 的 id 重复：{rid}"
            seen.add(rid)
            row["id"] = rid
            rows.append(row)
        return rows, None
    if ftype == "enum":
        # 枚举字段（如 websearch.provider）：取值集合放在 rng 里，非法值直接拒绝，
        # 避免拼错源名后静默回落导致「怎么搜都没结果」。
        allowed = tuple(rng or ())
        if fv not in allowed:
            return None, f"{fk} 必须是 " + " / ".join(str(x) for x in allowed)
        return fv, None
    if ftype == "str":
        if not isinstance(fv, str):
            return None, f"{fk} 必须是字符串"
        s = fv.strip()
        if rng and isinstance(rng[0], int) and len(s) > rng[1]:
            return None, f"{fk} 不能超过 {rng[1]} 个字符"
        return s, None
    if ftype == "url":
        # 只允许 http(s) 开头的接口地址，避免把任意字符串写进 config.json 后
        # 被 urllib 当成 file:// 等协议使用；空串表示回落 tools.py 内置默认端点。
        if not isinstance(fv, str):
            return None, f"{fk} 必须是字符串"
        s = fv.strip()
        if s and not s.startswith(("http://", "https://")):
            return None, f"{fk} 必须是 http:// 或 https:// 开头的地址"
        return s, None
    return None, f"{fk} 类型不支持"


def save_tools_config(partial: dict) -> tuple[bool, str]:
    """保存工具配置（读-改-写-重载整段持锁，避免并发保存丢失更新）。"""
    with _CONFIG_LOCK:
        return _save_tools_config_unlocked(partial)


def _save_tools_config_unlocked(partial: dict) -> tuple[bool, str]:
    """把前端提交的部分 tools 配置写入用户级配置并热重载。

    partial 形如 {"bash": {"timeout_seconds": 60, ...}, "run_tasks": {...}}。
    仅接受 _TOOL_FIELD_SCHEMA 白名单内的工具与字段，做类型校验 + 范围钳制；
    写入时保留 model / context 等其它段落，且不会因解析失败而破坏原文件。
    返回 (ok, error)：ok=False 时 error 为原因。
    """
    if not isinstance(partial, dict):
        return False, "tools 配置必须是对象"
    base = _read_raw_config()
    if base is None:
        return False, "生效配置解析失败，已保留原文件未修改（详见服务端日志）"
    tools = dict(base.get("tools") or {})
    for key, val in partial.items():
        if key not in _TOOL_FIELD_SCHEMA:
            return False, f"未知工具：{key}"
        if not isinstance(val, dict):
            return False, f"工具 {key} 的值必须是对象"
        schema = _TOOL_FIELD_SCHEMA[key]
        cur = dict(tools.get(key) or {})
        for fk, fv in val.items():
            if fk not in schema:
                return False, f"工具 {key} 含未知字段：{fk}"
            coerced, err = _coerce_tool_field(schema[fk][0], fv, fk, schema[fk][1])
            if err:
                return False, err
            cur[fk] = coerced
        tools[key] = cur
    base["tools"] = tools
    if not _write_config_json(base):
        return False, "写入 ~/.dsone/config.json 失败（请检查目录权限）"
    reload_config()
    return True, ""


# ===================== 文件系统权限配置写入（前端「目录权限」面板持久化） =====================
_PERMISSION_LIST_FIELDS: tuple[str, ...] = (
    "additionalDirectories", "allow", "ask", "deny",
)
_PERMISSION_FS_FIELDS: tuple[str, ...] = (
    "allowWrite", "denyWrite", "denyRead", "allowRead", "readRoots",
)
_PERMISSION_FS_SCALARS: tuple[str, ...] = ("readMode",)
_PERMISSION_OPAQUE_FIELDS: tuple[str, ...] = ("mode", "extra", "exempt", "audit")


def save_model_config(partial: dict) -> tuple[bool, str]:
    """保存模型配置（读-改-写-重载整段持锁，避免并发保存丢失更新）。

    partial 形如 {"model_id": "...", "api_base": "http://...", "api_key": "***"}，
    另可带布尔项 disable_thinking（思考模式开关，前端「模型配置」面板的勾选框；
    保存即热生效，无需重启）。字符串字段必须为 str 且落盘前 strip；
    disable_thinking 必须为 bool。reasoning_budget_tokens 等高级项仍由
    手改 config.json 管理，不进前端表单。api_base 非空时必须是 http(s) 地址。
    写入时保留 context / tools / prompts 等其它段落。
    返回 (ok, error)：ok=False 时 error 为原因。
    """
    if not isinstance(partial, dict) or not partial:
        return False, "model 配置必须是对象"
    allowed = {"model_id", "api_base", "api_key", "disable_thinking"}
    for k in partial:
        if k not in allowed:
            return False, f"model 配置含未知字段：{k}"
    for k, v in partial.items():
        if k == "disable_thinking":
            if not isinstance(v, bool):
                return False, "disable_thinking 必须是布尔值"
            continue
        if not isinstance(v, str):
            return False, f"{k} 必须是字符串"
    api_base = partial.get("api_base")
    if api_base is not None and api_base.strip() and not api_base.strip().startswith(("http://", "https://")):
        return False, "api_base 必须是 http:// 或 https:// 开头的地址"
    with _CONFIG_LOCK:
        base = _read_raw_config()
        if base is None:
            return False, "生效配置解析失败，已保留原文件未修改（详见服务端日志）"
        model = dict(base.get("model") or {})
        for k, v in partial.items():
            model[k] = v.strip() if isinstance(v, str) else v
        base["model"] = model
        if not _write_config_json(base):
            return False, "写入 ~/.dsone/config.json 失败（请检查目录权限）"
        _reload_config_unlocked()
        return True, ""


def save_permissions_config(partial: dict) -> tuple[bool, str]:
    """保存顶层 permissions 配置（读-改-写-重载整段持锁）。"""
    with _CONFIG_LOCK:
        return _save_permissions_config_unlocked(partial)


def _save_permissions_config_unlocked(partial: dict) -> tuple[bool, str]:
    """仅接受白名单字段；未知键一律拒绝，避免把任意配置写进 config.json。

    partial 形如 {"defaultMode": "acceptEdits",
                  "additionalDirectories": [...],
                  "filesystem": {"denyRead": [...]}}。
    写入时保留 model / context / tools / prompts 等其它段落。
    """
    if not isinstance(partial, dict):
        return False, "permissions 配置必须是对象"
    base = _read_raw_config()
    if base is None:
        return False, "生效配置解析失败，已保留原文件未修改（详见服务端日志）"
    cur = deepcopy(PERMISSIONS_CONFIG)
    for key, val in partial.items():
        if key == "defaultMode":
            if val not in _PERM_MODES:
                return False, "defaultMode 必须是 " + " / ".join(_PERM_MODES)
            cur[key] = val
        elif key in _PERMISSION_LIST_FIELDS:
            if not isinstance(val, list):
                return False, f"{key} 必须是字符串数组"
            cur[key] = [str(x).strip() for x in val if str(x).strip()]
        elif key == "filesystem":
            if not isinstance(val, dict):
                return False, "filesystem 必须是对象"
            fs = dict(cur.get("filesystem") or {})
            for fk, fv in val.items():
                if fk in _PERMISSION_FS_FIELDS:
                    if not isinstance(fv, list):
                        return False, f"filesystem.{fk} 必须是字符串数组"
                    fs[fk] = [str(x).strip() for x in fv if str(x).strip()]
                elif fk in _PERMISSION_FS_SCALARS:
                    mode = str(fv or "log").lower()
                    if mode not in _PERM_SECURITY_MODES:
                        return False, f"filesystem.{fk} 必须是 " + " / ".join(_PERM_SECURITY_MODES)
                    fs[fk] = mode
                else:
                    return False, f"filesystem 含未知字段：{fk}"
            cur["filesystem"] = fs
        elif key == "opaqueCommands":
            if not isinstance(val, dict):
                return False, "opaqueCommands 必须是对象"
            opq = dict(cur.get("opaqueCommands") or {})
            for ok, ov in val.items():
                if ok not in _PERMISSION_OPAQUE_FIELDS:
                    return False, f"opaqueCommands 含未知字段：{ok}"
                if ok == "mode":
                    mode = str(ov or "log").lower()
                    if mode not in _PERM_SECURITY_MODES:
                        return False, "opaqueCommands.mode 必须是 " + " / ".join(_PERM_SECURITY_MODES)
                    opq[ok] = mode
                elif ok == "audit":
                    if not isinstance(ov, bool):
                        return False, "opaqueCommands.audit 必须是布尔值"
                    opq[ok] = ov
                else:
                    if not isinstance(ov, list):
                        return False, f"opaqueCommands.{ok} 必须是字符串数组"
                    opq[ok] = [str(x).strip() for x in ov if str(x).strip()]
            cur["opaqueCommands"] = opq
        elif key == "approval_timeout_seconds":
            try:
                cur[key] = max(5, min(600, int(val)))
            except (TypeError, ValueError):
                return False, "approval_timeout_seconds 必须是整数（5-600）"
        else:
            return False, f"未知 permissions 字段：{key}"
    base["permissions"] = cur
    if not _write_config_json(base):
        return False, "写入 ~/.dsone/config.json 失败（请检查目录权限）"
    reload_config()
    return True, ""


# ===================== 提示词配置写入（前端「提示词」面板持久化） =====================
# 允许前端编辑并写入 config.json 的提示词字段白名单。均为纯文本；
# 空字符串 = 恢复代码默认值（prompt.py 的常量），保证改坏了能一键兜底。
_PROMPT_FIELDS: tuple[str, ...] = (
    "system_prompt", "bash_tool_prompt", "code_tool_prompt",
    "run_tasks_prompt", "orchestrate_prompt",
    "websearch_tool_prompt", "webfetch_tool_prompt",
    "schedule_task_prompt", "memory_tool_prompt",
)


def save_prompts_config(partial: dict) -> tuple[bool, str]:
    """保存提示词配置（读-改-写-重载整段持锁，避免并发保存丢失更新）。"""
    with _CONFIG_LOCK:
        return _save_prompts_config_unlocked(partial)


def _save_prompts_config_unlocked(partial: dict) -> tuple[bool, str]:
    """把前端提交的部分提示词配置写入用户级配置并热重载。

    partial 形如 {"system_prompt": "...", "bash_tool_prompt": "..."}。
    仅接受 _PROMPT_FIELDS 白名单内的字段，值必须是字符串；空字符串表示
    恢复代码默认值。写入时保留 model / context / tools 等其它段落，
    且不会因解析失败而破坏原文件。返回 (ok, error)。
    """
    if not isinstance(partial, dict):
        return False, "prompts 配置必须是对象"
    base = _read_raw_config()
    if base is None:
        return False, "生效配置解析失败，已保留原文件未修改（详见服务端日志）"
    prompts = dict(base.get("prompts") or {})
    for key, val in partial.items():
        if key not in _PROMPT_FIELDS:
            return False, f"未知提示词字段：{key}"
        if not isinstance(val, str):
            return False, f"{key} 必须是字符串"
        prompts[key] = val
    base["prompts"] = prompts
    if not _write_config_json(base):
        return False, "写入 ~/.dsone/config.json 失败（请检查目录权限）"
    reload_config()
    return True, ""


# ===================== MCP 配置写入（前端「MCP 服务器」面板持久化） =====================
# 落盘统一用市面通用 `mcpServers` 对象（app/mcp_config.py 负责互转）；
# 表单提交用 servers 数组，粘贴 JSON 用 mcp_json / mcpServers，两条路径最终都
# 走同一份字段白名单校验后写回，保证 config.json 永远只有一种服务器表达。
# 未知字段一律拒绝：避免把任意键写进配置后被当成命令 / 环境变量使用。
_MCP_TOP_FIELDS: tuple[str, ...] = (
    "enabled", "timeout_seconds", "max_result_chars", "servers",
    "mcpServers", "mcp_json", "context_mode", "inline_limit",
)
_MCP_SERVER_FIELDS: tuple[str, ...] = (
    "name", "transport", "type", "enabled", "disabled", "command", "args",
    "env", "cwd", "url", "headers", "timeout_seconds", "timeout", "description",
)


def _coerce_mcp_server(raw: Any, idx: int) -> tuple[dict | None, str]:
    """校验并规整单台 MCP 服务器配置；返回 (server, error)。"""
    if not isinstance(raw, dict):
        return None, f"第 {idx} 台服务器必须是对象"
    for key in raw:
        if key not in _MCP_SERVER_FIELDS:
            return None, f"第 {idx} 台服务器含未知字段：{key}"
    name = str(raw.get("name") or "").strip()
    if not _MCP_NAME_RE.match(name):
        return None, f"第 {idx} 台服务器 name 只能是 1~32 位字母/数字/下划线/连字符"
    # 兼容市面 JSON 的 type / disabled 别名：有 transport 时以它为准，
    # 否则按 type + command / url 推断（与粘贴 JSON 走同一套规则）。
    if raw.get("transport"):
        transport = str(raw["transport"]).strip().lower()
    else:
        transport = infer_transport(raw)
    if transport not in ("stdio", "http", "sse"):
        return None, f"第 {idx} 台服务器 transport 只能是 stdio / http / sse"
    if "enabled" in raw:
        enabled = bool(raw.get("enabled"))
    elif "disabled" in raw:
        enabled = not bool(raw.get("disabled"))
    else:
        enabled = True
    out: dict[str, Any] = {"name": name, "transport": transport, "enabled": enabled}
    for key in ("command", "url", "cwd", "description"):
        val = raw.get(key, "")
        if val is None:
            val = ""
        if not isinstance(val, str):
            return None, f"第 {idx} 台服务器 {key} 必须是字符串"
        out[key] = val.strip()
    args = raw.get("args") or []
    if not isinstance(args, list):
        return None, f"第 {idx} 台服务器 args 必须是字符串数组"
    out["args"] = [str(a) for a in args]
    for key in ("env", "headers"):
        val = raw.get(key) or {}
        if not isinstance(val, dict):
            return None, f"第 {idx} 台服务器 {key} 必须是字符串键值对对象"
        out[key] = {str(k): str(v) for k, v in val.items() if v is not None}
    to = raw.get("timeout_seconds", raw.get("timeout"))
    if to not in (None, ""):
        try:
            out["timeout_seconds"] = max(1, min(300, int(to)))
        except (TypeError, ValueError):
            return None, f"第 {idx} 台服务器 timeout_seconds 必须是整数"
    if transport == "stdio" and not out["command"]:
        return None, f"第 {idx} 台服务器（stdio）缺少 command"
    if transport in ("http", "sse") and not out["url"].startswith(("http://", "https://")):
        return None, f"第 {idx} 台服务器（{transport}）url 必须是 http(s) 地址"
    return out, ""


def save_mcp_config(partial: dict) -> tuple[bool, str]:
    """保存 MCP 配置（读-改-写-重载整段持锁，避免并发保存丢失更新）。"""
    with _CONFIG_LOCK:
        return _save_mcp_config_unlocked(partial)


def _save_mcp_config_unlocked(partial: dict) -> tuple[bool, str]:
    """把前端提交的 MCP 配置写入用户级配置并热重载。

    服务器来源三选一（优先级从高到低）：
      * ``mcp_json``：JSON 字符串或对象，可直接粘贴 Claude / Cursor 的 mcpServers 块；
      * ``mcpServers``：市面通用对象格式；
      * ``servers``：表单维护的内部数组。
    落盘只写 ``mcpServers`` 对象。未提交的全局字段沿用当前值。返回 (ok, error)。
    """
    if not isinstance(partial, dict):
        return False, "mcp 配置必须是对象"
    for key in partial:
        if key not in _MCP_TOP_FIELDS:
            return False, f"未知 MCP 配置字段：{key}"
    base = _read_raw_config()
    if base is None:
        return False, "生效配置解析失败，已保留原文件未修改（详见服务端日志）"
    merged = {**get_mcp_config(), **partial}
    enabled = merged.get("enabled", False)
    if not isinstance(enabled, bool):
        return False, "enabled 必须是布尔值"
    try:
        timeout = max(1, min(300, int(merged.get("timeout_seconds") or 30)))
        max_chars = max(100, min(1_000_000, int(merged.get("max_result_chars") or 20000)))
    except (TypeError, ValueError):
        return False, "timeout_seconds / max_result_chars 必须是整数"
    context_mode = str(merged.get("context_mode") or "auto").strip().lower()
    if context_mode not in ("auto", "discover", "inline"):
        return False, "context_mode 只能是 auto / discover / inline"
    raw_limit = merged.get("inline_limit")
    try:
        inline_limit = max(0, min(200, int(6 if raw_limit is None else raw_limit)))
    except (TypeError, ValueError):
        return False, "inline_limit 必须是 0~200 的整数"
    if "mcp_json" in partial:
        servers, perr = parse_mcp_json(partial["mcp_json"])
        if perr:
            return False, perr
    elif "servers" in partial:
        # 表单保存会同时带上 GET /api/mcp 回显的 mcpServers 与用户编辑后的
        # servers —— 必须以 servers 为准，否则表单改动会被旧 JSON 覆盖。
        servers = partial["servers"]
        if not isinstance(servers, list):
            return False, "servers 必须是数组"
    elif "mcpServers" in partial:
        servers, perr = parse_mcp_json({"mcpServers": partial["mcpServers"]})
        if perr:
            return False, perr
    else:
        servers = merged.get("servers") or []
        if not isinstance(servers, list):
            return False, "servers 必须是数组"
    if len(servers) > 32:
        return False, "服务器数量上限 32 台"
    clean: list[dict] = []
    seen: set[str] = set()
    for i, srv in enumerate(servers, 1):
        item, err = _coerce_mcp_server(srv, i)
        if err:
            return False, err
        if item["name"] in seen:
            return False, f"服务器名称重复：{item['name']}"
        seen.add(item["name"])
        clean.append(item)
    # 统一落盘为市面通用格式：可直接把这段 mcpServers 复制到别的 Agent 客户端
    base["mcp"] = {"enabled": enabled, "timeout_seconds": timeout,
                   "max_result_chars": max_chars,
                   "context_mode": context_mode, "inline_limit": inline_limit,
                   "mcpServers": to_mcp_json(clean)["mcpServers"]}
    if not _write_config_json(base):
        return False, "写入 ~/.dsone/config.json 失败（请检查目录权限）"
    reload_config()   # 内部会 mcp.invalidate()，按指纹断掉变更过的连接
    return True, ""


# ===================== CLI 注册表写入（顶层 cli 段持久化） =====================
# 与 mcp / skills 同理：items 是嵌套对象，不进 save_tools_config 的扁平字段白名单。
# 字段白名单 + 范围钳制；命令树 / 参数细节不在此维护（写进关联 SKILL.md）。
_CLI_ITEM_FIELDS = {
    "command": "str",            # 必填：可执行命令（如 lark-cli、gh、rg）
    "description": "str",        # 必填：一句话用途（进 system prompt 清单）
    "skill": "str",              # 可选：关联技能名（load_skill 按需加载用法）
    "risk": "enum",              # read（只读，默认）/ write（有副作用，执行前需确认）
}


def _coerce_cli_item(name: str, raw: Any) -> tuple[dict, str]:
    if not isinstance(raw, dict):
        return {}, f"cli.items.{name} 必须是对象"
    item: dict[str, Any] = {}
    for key, val in raw.items():
        kind = _CLI_ITEM_FIELDS.get(key)
        if not kind:
            return {}, f"cli.items.{name} 含未知字段：{key}"
        if kind == "enum":
            val = str(val or "read").strip().lower()
            if val not in ("read", "write"):
                return {}, f"cli.items.{name}.risk 只能是 read / write"
        else:
            val = str(val or "").strip()
        item[key] = val
    if not item.get("command"):
        return {}, f"cli.items.{name} 缺少 command"
    if not item.get("description"):
        return {}, f"cli.items.{name} 缺少 description"
    item.setdefault("risk", "read")
    return item, ""


def save_cli_config(partial: dict) -> tuple[bool, str]:
    """保存外部 CLI 注册表（读-改-写-重载整段持锁，避免并发保存丢失更新）。"""
    with _CONFIG_LOCK:
        return _save_cli_config_unlocked(partial)


def _save_cli_config_unlocked(partial: dict) -> tuple[bool, str]:
    """把提交的 cli 段写入用户级配置并热重载。返回 (ok, error)。

    partial 支持：enabled（bool）/ items（name -> {command, description, skill, risk}）。
    items 整体替换（注册表条目少，无局部合并的必要）。
    """
    if not isinstance(partial, dict):
        return False, "cli 配置必须是对象"
    for key in partial:
        if key not in ("enabled", "items"):
            return False, f"未知 cli 配置字段：{key}"
    base = _read_raw_config()
    if base is None:
        return False, "生效配置解析失败，已保留原文件未修改（详见服务端日志）"
    cur = dict(base.get("cli") or {})
    enabled = partial.get("enabled", cur.get("enabled", True))
    if not isinstance(enabled, bool):
        return False, "cli.enabled 必须是布尔值"
    if "items" in partial:
        raw_items = partial["items"]
        if not isinstance(raw_items, dict):
            return False, "cli.items 必须是对象"
        if len(raw_items) > 32:
            return False, "CLI 条目上限 32 个"
        items: dict[str, Any] = {}
        for name, raw in raw_items.items():
            name = str(name or "").strip()
            if not name:
                return False, "cli.items 的键不能为空"
            item, err = _coerce_cli_item(name, raw)
            if err:
                return False, err
            items[name] = item
    else:
        items = dict(cur.get("items") or {})
    base["cli"] = {"enabled": enabled, "items": items}
    if not _write_config_json(base):
        return False, "写入 ~/.dsone/config.json 失败（请检查目录权限）"
    reload_config()
    return True, ""


# ===================== Skills 配置写入（前端「Skills」面板持久化） =====================
# 技能文件本体不在这里：它们落在 .dsone/skills/<name>/SKILL.md（见 app/skills.py）。
# 此段只控制全局开关 / 是否合并全局技能 / 单次读取上限，字段白名单 + 范围钳制。
_SKILLS_FIELDS: dict[str, tuple[str, tuple[int, int] | None]] = {
    "enabled": ("bool", None),
    "include_global": ("bool", None),
    "max_content_chars": ("int", (500, 200_000)),
}


def save_skills_config(partial: dict) -> tuple[bool, str]:
    """保存 Skills 配置（读-改-写-重载整段持锁，避免并发保存丢失更新）。"""
    with _CONFIG_LOCK:
        return _save_skills_config_unlocked(partial)


def _save_skills_config_unlocked(partial: dict) -> tuple[bool, str]:
    """把前端提交的 Skills 全局配置写入用户级配置并热重载。返回 (ok, error)。"""
    if not isinstance(partial, dict):
        return False, "skills 配置必须是对象"
    base = _read_raw_config()
    if base is None:
        return False, "生效配置解析失败，已保留原文件未修改（详见服务端日志）"
    skills = dict(base.get("skills") or {})
    for key, val in partial.items():
        spec = _SKILLS_FIELDS.get(key)
        if not spec:
            return False, f"未知 skills 配置字段：{key}"
        kind, rng = spec
        if kind == "bool":
            if not isinstance(val, bool):
                return False, f"{key} 必须是布尔值"
            skills[key] = val
        else:
            try:
                num = int(val)
            except (TypeError, ValueError):
                return False, f"{key} 必须是整数"
            lo, hi = rng or (0, 0)
            skills[key] = max(lo, min(hi, num))
    base["skills"] = skills
    if not _write_config_json(base):
        return False, "写入 ~/.dsone/config.json 失败（请检查目录权限）"
    reload_config()
    return True, ""
