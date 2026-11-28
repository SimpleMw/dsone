"""
本地大模型对话 Web 服务。

- GET  /                      返回 static/index.html（自包含前端）
- GET  /<static 资源>          提供 static/ 下的本地资源（styles.css / app.js 等，无 CDN 依赖）
- GET  /api/tree              工作空间树（每个工作空间连同会话列表一次取回）
- GET  /api/projects          列出全部工作空间（默认 ~/.dsone + 登记的外部地址）
- POST /api/context           写入/清空上下文（workspace / session / messages / merge）
- POST /api/context/archive   归档当前上下文为 context-history-<时间戳>.json，并新建空 context.json
- POST /api/save_product      把“文件产物”保存到指定目录（workspace / filename / content）
- POST /api/chat              接收 {"messages":[...], "project":<路径>, "session":<sid>, ...}
                               以 SSE 逐段返回模型输出；未指定项目 / 会话时统一用默认
                               工作空间 ~/.dsone/ 并新建会话，数据落 .dsone/sessions/<sid>/。
- POST /api/cancel            主动中断当前生成（前端点“停止”）
- POST /api/steer             回合内引导：把用户追加指令投进在途请求，Agent 在轮边界注入
- POST /api/config            把前端编辑的 Agent 工具配置（tools）与提示词（prompts）写入用户级配置并热重载
                               （~/.dsone/config.json 优先；首次保存以项目根 config.json 为基底，之后项目根只读）
- POST /api/config/reload     从磁盘重新加载生效配置（手改配置后免重启），不写文件，返回来源诊断
- POST /api/websearch/test    按当前 websearch 配置真实跑一次搜索，返回各源结果 / 失败原因（不改配置）
- POST /api/webfetch/test     按当前 webfetch 配置真实抓一个网址，返回正文 / 失败原因（不改配置）
- GET  /api/mcp               读取 MCP 配置 + 各服务器连接状态 / 已发现工具
- POST /api/mcp               保存 MCP 配置（生效配置顶层 mcp 段，mcpServers 格式）并热重载
- POST /api/mcp/parse         解析粘贴的 mcpServers JSON（不改配置，返回规范化结果）
- POST /api/mcp/test          测试单台 MCP 服务器（临时握手 + tools/list，不改配置）
- POST /api/mcp/refresh       断开所有 MCP 连接并重新发现工具
- GET  /api/cli               读取外部 CLI 注册表（config.json 顶层 cli 段）
- POST /api/cli               保存 CLI 注册表（enabled + items）并热重载
- GET  /api/skills            列出当前工作空间可见的 Skills（全局 ~/.dsone/skills + <root>/.dsone/skills）
- POST /api/skills/install    安装技能（粘贴 SKILL.md / zip base64 / 本地目录）
- POST /api/skills/delete     移除技能（软删除到 _trash，可恢复）
- POST /api/skills/toggle     启用 / 禁用单个技能
- POST /api/skills/content    读取 SKILL.md 或附件原文（面板预览）
- POST /api/skills/config     保存 Skills 全局配置到生效配置并热重载
- GET  /api/bash/orphans      列出服务重启后遗留的后台命令登记（只列不杀）
- GET  /api/llm_log           读取内存中的 LLM 对话日志（环形缓冲，不持久化，?limit= 默认 300）
- POST /api/llm_log/clear     清空 LLM 对话日志
- GET  /api/file_diff/full    按 ?key= 取回被截断改动的完整 diff（进程内原文缓存，
                              纯 UI 旁路：不进上下文、不落盘、重启后明确回 expired）

依赖：仅标准库 + smolagents（见 app/llm.py）。

启动（见根目录 main.py）：
    python main.py
默认监听 http://127.0.0.1:4466
"""
from __future__ import annotations

import hmac
import json
import os
import queue
import secrets
import socket
import struct
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

# 关键：访问本机 127.0.0.1:5757 必须绕开代理，否则请求会被送进代理而失败
for _k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy",
           "ALL_PROXY", "all_proxy"):
    os.environ.pop(_k, None)

from .config import CHAT_TOKEN, HOST, PORT, INDEX_HTML, STATIC_DIR, PROJECTS_ROOT, DEFAULT_CONFIG, CONTEXT_CONFIG, TOOLS_CONFIG, reload_config, save_tools_config, save_prompts_config, save_mcp_config, save_skills_config, save_permissions_config, get_tools_config, get_prompts_config, get_prompts_overridden, get_cache_profile_config, get_mcp_config, get_skills_config, get_permissions_config, get_steering_config, active_config_path, config_status, get_cli_config, save_cli_config, NOTIFY_CONFIG, get_voice_config, save_voice_config
from . import llm_log, cache_profile, file_diff
from . import restart_coordinator as restart_rc
from . import steering as steer_mod
from . import tool_history as tool_hist
from . import permissions as perms
from . import bash_sandbox as sandbox
from . import mcp as mcp_client
from . import skills as skills_mod
from . import voice as voice_mod
from .mcp_config import format_mcp_json, parse_mcp_json, to_mcp_json
from .llm import (stream_llm, _build_model, call_llm, sanitize_messages,
                  UNFINISHED_ANSWER_PLACEHOLDER, content_text)
from .context_manager import (
    apply_context_strategy, append_runtime_context, compute_identity,
)
from .tasks import plan_tasks
from .agent_loop import run_agent_loop
from .tools import (bash_tool_schema, code_tool_schema, orchestrate_tool_schema,
                    run_tasks_tool_schema, webfetch_tool_schema, websearch_tool_schema,
                    search_history_tool_schema, describe_shell_env, describe_cli_registry,
                    resolved_shell_paths, discover_env_paths,
                    platform_profile_for_api,
                    kill_bash, kill_bash_by_request, kill_bash_by_task,
                    schedule_task_tool_schema, memory_tool_schema)
from . import scheduler as sched_mod
from . import event_bus
from . import notify
from .prompt import build_project_system_prompt
from .workspace import (
    is_valid_workspace_root,
    load_workspace_settings,
    save_workspace_settings,
    load_context,
    save_context,
    archive_context,
    load_agent_history,
    save_agent_history,
    list_projects,
    create_project,
    get_project,
    update_project,
    delete_project,
    list_sessions,
    create_session,
    get_session,
    rename_session,
    reveal_path,
    delete_session,
    archive_session,
    unarchive_session,
    build_archive_summary,
    resolve_session,
    persist_incoming_user,
)

# 进行中的对话请求登记表：request_id -> threading.Event
# 前端点“停止”时调用 /api/cancel 设置对应 Event，后端生成循环据此立即中断
_active_requests: dict[str, threading.Event] = {}
# 任务分解执行时，单个请求内“正在跑”的并行批次任务登记表：
#   request_id -> {task_index -> threading.Event}
# 前端可带 task_index 调 /api/cancel，只中断该并行批次里的某一条任务，
# 其余并行任务不受影响；不带 task_index 则中断整个请求。
_task_stop_registry: dict[str, dict[int, threading.Event]] = {}
# 同一会话的对话互斥兜底：session_folder -> {"req_id", "at"}。
# 前端已拦截在途发送，这里挡住多标签页 / 直接调 API 的并发写入 ——
# 两个 /api/chat 同时基于同一份历史生成、各自 finally 落盘，会让 user 消息
# 与工具轨迹交错、前缀缓存分叉。不同会话、run_tasks 单请求内的并行子任务不受影响。
_session_chat_active: dict[str, dict] = {}
_active_lock = threading.Lock()

# 优雅重启：/api/restart 置位 _restart_pending（记录请求）；
# 在途回合结束（或超时）后 _wait_and_exit 置位 _restart_exit，
# main() 的 serve 循环检测到即退出，finally 照常清理（不留孤儿进程）。
_restart_pending = threading.Event()
_restart_exit = threading.Event()
_restart_started_at = time.time()
# 实例身份：每次进程启动唯一生成。重启成功 = pid 变 + instance_id 变，
# 只比 pid 会在端口复用 / 多实例并存时误判。
INSTANCE_ID = restart_rc.new_instance_id()
# 回合内引导邮箱：req_id -> SteeringMailbox，与 _active_requests 同生命周期。
# 独立于 tools / prompts，纯服务端内部控制，不进 L0 / L3 / tools schema，
# 因此开关变化不影响 compute_identity 与任何历史会话的 KV 前缀。
_steer_registry = steer_mod.SteeringRegistry()

# ---- 在途回合注册表（2026-11-25）：回合与 SSE 连接解耦 ----
# _active_turns: session_key -> 回合 dict。生成循环在独立 worker 线程
# （_run_turn）里跑；SSE 连接只是"观看者"（_stream_turn 回放+跟随）。
# 页面刷新 / 关闭浏览器不再中断回合，唯一停止入口是 /api/cancel。
_turn_lock = threading.Lock()
_active_turns: dict[str, dict] = {}
_TURN_MAX_SECONDS = 1800     # 在途回合看门狗：超过 30 分钟强制停止
_APPROVAL_STALL_SECONDS = 30  # 审批宽限：有观看者但挂起超过此时长仍无人
                              # 处理，就无条件补推飞书（防手机熄屏/浏览器
                              # 挂起时 SSE 连接半开、viewers 假活吞掉通知）
_TURN_MAX_EVENTS = 4096      # 事件缓冲上限（超出丢最旧；只影响回放完整性）

# 任务执行时“达到 max_tokens 上限自动续写”的最大轮数。
# 默认 0 = 关闭自动续写：只标记 truncated，由前端提示用户显式发送「继续」。
# 与 agent_loop.AGENT_MAX_CONTINUE 同策（2026-11-19 实测续写在 thinking 开启
# 时容易连续空转）。代码路径保留，改回 3 即可恢复旧行为：每轮把已生成内容
# 追加进上下文再要模型接着写，达到上限仍被截断则标记 truncated。
TASK_MAX_CONTINUE = 0

# 工具 schema 的固定顺序：顺序属于「计算身份」，重排会让 chat template 渲染
# 结果变化、所有后端的前缀缓存全部失效。故新增工具一律追加、顺序一次定死。
# 2026-11-15 单一收敛这次一次性加入 run_code（执行类，紧跟 bash）；同日新增
# webfetch（联网读取类，紧跟 websearch）；2026-11-21 加入 search_history
# （只读的跨会话历史检索，工具函数早已存在但未挂给模型）。每次新增工具
# 都会让历史会话的 KV 前缀集体失效一次，故既有工具顺序一律不动。
# **load_skill 恒为最后一个**：它由 skills_ctx 单独驱动（不在 TOOLS_CONFIG 里），
# compute_identity 里也是最后 append 的，新内置工具必须插在它之前，否则
# 「身份指纹的工具名顺序」会和「实际 tools= schema 顺序」错位。
# 子任务 _build_sub_tools 的顺序与之保持一致；MCP 仍排在所有内置工具之后。
_TOOL_ORDER: tuple[str, ...] = (
    "bash", "code", "run_tasks", "orchestrate", "websearch", "webfetch",
    "search_history", "schedule_task", "memory", "load_skill")


def ensure_stable_system(messages: list) -> list:
    """L0 固定前缀：保证有一条 system，但**绝不改写历史里已有的 system**。

    旧实现把项目级设定 / 挂载文件清单原地追加进 messages 的 system content，
    而存盘用的正是同一批 dict —— 下一轮历史里的 system 已经带上这段内容，
    于是又被追加一次，system 每轮变长、前缀每轮归零。现在动态信息一律走
    L3（append_runtime_context）——冻结在 system 末尾，但只改浅拷贝、不写回
    存盘历史，所以不会累加。这里只在完全没有 system 时补一条代码默认。
    """
    for m in messages:
        if isinstance(m, dict) and m.get("role") == "system":
            return messages
    return [{"role": "system",
             "content": get_prompts_config()["system_prompt"]}] + list(messages)


# ----------------------- 冻结摘要状态（按会话目录持久化） -----------------------
def _summary_state_path(folder: str) -> str:
    return os.path.join(folder, "context-summary.json")


def load_summary_state(folder: str) -> dict:
    """读取本会话的冻结摘要分叉状态；不存在/损坏时返回空 dict。"""
    try:
        with open(_summary_state_path(folder), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def save_summary_state(folder: str, state: dict) -> None:
    """原子写入冻结摘要状态（失败不影响对话，下一轮最多重新生成一次摘要）。"""
    try:
        os.makedirs(folder, exist_ok=True)
        path = _summary_state_path(folder)
        tmp = path + ".tmp"
        payload = dict(state or {})
        payload["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except Exception:  # noqa: BLE001
        pass


def discard_summary_state(folder: str) -> None:
    """会话归档 / 清空时丢弃旧分叉点，避免摘要串到新对话。"""
    try:
        os.remove(_summary_state_path(folder))
    except OSError:
        pass


def _current_profile(api_base: str = "", model_id: str = "") -> dict:
    """取当前后端能力档案（带进程内 TTL 缓存 + config.json 显式覆盖）。"""
    base = api_base or DEFAULT_CONFIG.get("api_base") or ""
    mid = model_id or DEFAULT_CONFIG.get("model_id") or ""
    return cache_profile.detect_profile(base, mid, get_cache_profile_config())


def _runtime_header() -> str:
    return ("【本轮运行时信息】\n（以下为系统级运行说明，请与系统提示同等遵守；"
            "它们固定冻结在 system 末尾，位置不随轮次移动，只有内容真正变化时才会"
            "损失一次前缀缓存命中）")


def _as_pos_int(v) -> int | None:
    """前端预算字段 → 正整数；空 / 非法 / ≤0 一律视为未设置（None）。"""
    try:
        n = int(v)
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


def _budget_from_payload(payload: dict) -> tuple[int | None, int | None]:
    """前端双预算 → (max_tokens, reasoning_budget)。

    映射规则（留空 = 不发送，模型自适应）：
        思考 T + 正文 B → max_tokens=T+B, reasoning_budget=T
        仅思考 T        → 只发 reasoning_budget=T
        仅正文 B        → 只发 max_tokens=B
        均留空          → 都不发（thinking 预算回落 config 默认）

    兼容旧版前端 / 直接调 API 的 max_tokens（总预算）：新字段缺省时
    原样透传，思考预算回落 config 默认，行为与改造前一致。
    """
    t = _as_pos_int(payload.get("thinking_budget"))
    b = _as_pos_int(payload.get("content_budget"))
    if t is None and b is None:
        raw = payload.get("max_tokens")
        return (_as_pos_int(raw), None)
    if t is not None and b is not None:
        return t + b, t
    if t is not None:
        return None, t
    return b, None


# ---------- 上下文压缩事件（纯展示旁路：不进 messages / 不回喂模型） ----------
def build_context_event(info: dict) -> dict | None:
    """把本轮 ctx_info 归一成一条「压缩确实发生过」的事件，否则返回 None。

    事件只经 SSE `context.context_event` 旁路推给前端，并落到
    agent-history.json（sidecar）；绝不能写进 context.json 的消息序列，
    否则会改坏 KV 前缀缓存的共同分母。

    触发条件（任一）：
      - summarized:         summary 策略新建了冻结摘要分叉
      - fallback:           摘要失败，兜底改走 truncate
      - guard:              后端窗口硬上限保护，强制裁剪
      - dropped_turns > 0:  truncate 策略实际丢掉了中间历史
    未压缩的轮次返回 None：既不推送也不落盘，避免刷屏。
    """
    if not info:
        return None
    base = {
        # key 只用于落盘去重：一轮内多次写同一消息、或并行子任务同秒压缩时，
        # 靠它区分不同事件（time 只有秒级精度，不能单独作为判重依据）。
        "key": uuid.uuid4().hex[:10],
        "time": datetime.now().isoformat(timespec="seconds"),
        "strategy": info.get("strategy") or "",
        "history_tokens": info.get("history_tokens", 0),
        "managed_tokens": info.get("managed_tokens", 0),
        "note": info.get("note") or "",
    }
    if info.get("summarized"):
        return {**base, "kind": "summary",
                "compressed_turns": info.get("compressed_turns", 0),
                "fork_index": info.get("fork_index", 0),
                "segments": info.get("segments", 0),
                "summary_tokens": info.get("summary_tokens", 0)}
    if info.get("fallback"):
        return {**base, "kind": "fallback_truncate",
                "note": "摘要失败，兜底改用固定裁剪",
                "fallback_reason": info.get("fallback_reason", ""),
                "dropped_turns": info.get("dropped_turns", 0),
                "head_kept": info.get("head_kept", 0)}
    if info.get("guard"):
        return {**base, "kind": "guard_truncate",
                "note": "后端窗口硬上限保护，强制裁剪",
                "dropped_turns": info.get("dropped_turns", 0),
                "head_kept": info.get("head_kept", 0)}
    if info.get("dropped_turns"):
        return {**base, "kind": "truncate",
                "dropped_turns": info.get("dropped_turns", 0),
                "head_kept": info.get("head_kept", 0)}
    return None


def _persist_context_event(folder: str, message_id: str, event: dict,
                           *, task_index: int | None = None) -> None:
    """把一条压缩事件挂在指定消息 id 下（落盘 agent-history.json）。

    message_id 必须是前端那条 assistant 消息的 id：
      - 主 chat：后端生成的 assistant_id（SSE `assistant_id` 事件下发）；
      - /api/tasks：task_start 下发的 msg_id（前端已用它作子任务消息 id）。
    `context` 单值兼容旧回放；`context_events` 列表供一轮多次压缩累加。
    """
    if not folder or not message_id or not event:
        return
    ev = dict(event)
    if task_index is not None:
        ev["task_index"] = task_index
    save_agent_history(folder, message_id,
                       {"context": ev, "context_events": [ev]})


# ---------- HTTP 处理器 ----------
class Handler(BaseHTTPRequestHandler):
    # ---------- 基础工具 ----------
    def _serve_index(self) -> None:
        try:
            with open(INDEX_HTML, "rb") as f:
                data = f.read()
        except FileNotFoundError:
            self.send_error(404, "index.html not found")
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        # 与静态资源一致：禁止缓存，保证前端改版后用户刷新即可生效
        # （曾因浏览器缓存中间版本出现"功能在但行为旧"的排查困扰）
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)

    # 允许直接通过 HTTP 提供的静态资源扩展名 -> Content-Type
    _STATIC_TYPES = {
        ".css": "text/css; charset=utf-8",
        ".js": "application/javascript; charset=utf-8",
        ".html": "text/html; charset=utf-8",
        ".svg": "image/svg+xml",
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".gif": "image/gif",
        ".ico": "image/x-icon",
        ".json": "application/json; charset=utf-8",
        ".woff2": "font/woff2",
    }

    def _serve_static(self, rel_path: str) -> None:
        """提供 static/ 下的本地资源（styles.css / app.js 等），无 CDN 依赖。

        仅允许 STATIC_DIR 内、白名单扩展名的文件；严格禁止目录穿越。
        """
        # 去掉前导斜杠并归一化，禁止任何 .. 穿越
        rel = rel_path.lstrip("/").replace("\\", "/")
        safe = os.path.normpath(rel)
        if safe.startswith("..") or os.path.isabs(safe):
            self.send_error(403, "Forbidden")
            return
        full = os.path.join(STATIC_DIR, safe)
        if not os.path.isfile(full):
            self.send_error(404, "Not Found")
            return
        ext = os.path.splitext(full)[1].lower()
        ctype = self._STATIC_TYPES.get(ext, "application/octet-stream")
        try:
            with open(full, "rb") as f:
                data = f.read()
        except OSError:
            self.send_error(404, "Not Found")
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)

    def _json(self, code: int, obj: dict) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    MAX_BODY_BYTES = 32 * 1024 * 1024

    def _read_json(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length", 0) or 0)
        except (TypeError, ValueError):
            return {"_parse_error": "Content-Length 非法"}
        if length < 0 or length > self.MAX_BODY_BYTES:
            return {"_parse_error": f"请求体超过 {self.MAX_BODY_BYTES} 字节上限"}
        raw = self.rfile.read(length) if length else b"{}"
        try:
            data = json.loads(raw.decode("utf-8") or "{}")
            return data if isinstance(data, dict) else {"_parse_error": "JSON 顶层必须是对象"}
        except Exception as e:  # noqa: BLE001
            return {"_parse_error": str(e)}

    # ---------- 访问 token（手机 / 局域网访问用） ----------
    def _check_token(self) -> bool:
        """校验访问 token：仅当 CHAT_TOKEN 已设置时生效。

        合法来源：请求头 X-DSone-Token（前端所有 fetch 统一注入），
        或查询参数 ?token=*** 浏览器直接粘贴 URL 用）。
        未设置 CHAT_TOKEN 时一律放行（本地 127.0.0.1 场景零感知）。
        """
        if not CHAT_TOKEN:
            return True
        provided = (self.headers.get("X-DSone-Token") or "").strip()
        if not provided:
            # 从 self.path 提取 query string 再解析
            q = parse_qs(urlparse(self.path).query)
            provided = (q.get("token") or [""])[0].strip()
        if not provided or not secrets.compare_digest(
                provided.encode("utf-8"), CHAT_TOKEN.encode("utf-8")):
            self._json(401, {"error": "access token 无效或缺失"})
            return False
        return True

    def _check_request_origin(self) -> bool:
        """拦截跨站简单请求：恶意网页可用 text/plain 的 no-cors POST 打写接口。

        同源请求 Origin 与 Host 一致；curl / 本地工具无 Origin，放行。
        """
        origin = (self.headers.get("Origin") or "").strip()
        if not origin:
            return True
        try:
            o = urlparse(origin)
        except Exception:  # noqa: BLE001
            self._json_error(403, "跨站请求被拒绝")
            return False
        host = (self.headers.get("Host") or "").strip()
        if host.startswith("["):        # IPv6，如 [::1]:4466
            h_host = host.split("]", 1)[0].lstrip("[").lower()
        else:
            h_host = host.rsplit(":", 1)[0].lower() if ":" in host else host.lower()
        o_host = (o.hostname or "").lower()
        local = {"localhost", "127.0.0.1", "::1"}
        ok = o_host == h_host or (o_host in local and h_host in local)
        if not ok:
            self._json_error(403, "跨站请求被拒绝")
        return ok

    def _json_error(self, code: int, message: str) -> None:
        self._json(code, {"error": message})

    # ---------- 路由 ----------
    def do_GET(self):
        p = urlparse(self.path)
        # 访问 token 只拦 /api/*；静态页放行（token 门本身要能渲染出来）
        # /api/health 豁免 token：前端启动探活 / 重启看门狗轮询都不带令牌
        if (p.path.startswith("/api/") and p.path != "/api/health"
                and not self._check_token()):
            return
        if p.path in ("/", "/index.html"):
            self._serve_index()
        elif p.path == "/api/projects":
            self._json(200, {"projects": list_projects(), "root": PROJECTS_ROOT})
        elif p.path == "/api/tree":
            # 工作空间树：每个工作空间连同其会话列表一次取回（前端侧栏树形排版用）
            tree = []
            for pmeta in list_projects():
                pmeta = dict(pmeta)
                pmeta["sessions"] = list_sessions(pmeta["path"])
                tree.append(pmeta)
            self._json(200, {"ok": True, "tree": tree, "root": PROJECTS_ROOT})
        elif p.path == "/api/project":
            self._handle_project_get(p)
        elif p.path == "/api/sessions":
            self._handle_sessions_list(p)
        elif p.path == "/api/session":
            self._handle_session_get(p)
        elif p.path == "/api/workspace_settings":
            self._handle_workspace_settings_get(p)
        elif p.path == "/api/config":
            # 返回后端默认模型配置 + 上下文策略配置 + 工具配置 + 提示词配置，
            # 供前端预填配置面板
            # prompts = 生效文本（含代码默认）；prompts_overridden = 哪些键是用户自己写的
            # （前端卡片折叠后要靠它显示「已自定义 / 代码默认」）
            # 顺带预热后端能力档案（带 TTL 缓存，探测失败降级 unknown，不阻断前端）
            prof = _current_profile()
            # 【命令环境】属于注入模型的提示词，只在 L3 里生成，不回传前端、
            # 也不在设置面板展示（用户 2026-11-15 要求：Agent 工具卡片只放配置项）。
            # shell_paths 只是三个手工路径的解析结果（生效/无效），不是提示词。
            bash_cfg = TOOLS_CONFIG.get("bash") or {}
            self._json(200, {**DEFAULT_CONFIG, "context": CONTEXT_CONFIG,
                             "tools": TOOLS_CONFIG, "voice": get_voice_config(),
                             "prompts": get_prompts_config(),
                             "prompts_overridden": get_prompts_overridden(),
                             "shell_paths": resolved_shell_paths(
                                 bash_path=bash_cfg.get("bash_path"),
                                 powershell_path=bash_cfg.get("powershell_path"),
                                 python_path=bash_cfg.get("python_path")),
                             "platform": platform_profile_for_api(
                                 bash_cfg.get("bash_path")),
                             "cache_profile": get_cache_profile_config(),
                             "mcp": get_mcp_config(),
                             "skills": get_skills_config(),
                             "permissions": get_permissions_config(),
                             # 配置来源诊断：让面板明确显示「当前读的是哪一份」，
                             # 避免项目根 config.json 变成只读兜底后仍被误认为生效。
                             **config_status(),
                             "backend_profile": cache_profile.for_api(prof)})
        elif p.path == "/api/mcp":
            # 只读状态：不主动握手，GET 不能启动外部进程
            self._json(200, {"ok": True, "config": get_mcp_config(),
                             "status": mcp_client.status(),
                             "tools": mcp_client.cached_tool_names()})
        elif p.path == "/api/cli":
            # 外部 CLI 注册表（只读；保存走 POST）
            self._json(200, {"ok": True, "config": get_cli_config()})
        elif p.path == "/api/bash/orphans":
            # 服务重启后遗留的后台命令登记（只列不杀；PID 可能已被系统复用）
            self._json(200, {"ok": True, "orphans": sandbox.scan_orphans(),
                             "persist_path": sandbox.get_persist_path() or ""})
        elif p.path == "/api/skills":
            self._handle_skills_get(p)
        elif p.path == "/api/voice":
            # 语音能力状态：前端据此决定按钮显隐与「模型加载中」提示。
            # 必须是 elif：独立 if 会把前面的 /api/* 分支再走一遍 404，
            # 造成一次请求发两个 HTTP 响应（连接池被脏字节污染）。
            self._json(200, {"ok": True, **voice_mod.status()})
        elif p.path == "/api/health":
            # 健康检查（无需 token）：前端重启自动重试 / watchdog 探活用
            self._json(200, {"ok": True, "pid": os.getpid(),
                             "instance_id": INSTANCE_ID,
                             "uptime": round(time.time() - _restart_started_at, 1)})
        elif p.path == "/api/prompt":
            # 返回当前生效的系统提示词（config.json 覆写或代码默认），
            # 前端启动时拉取后作为 system 消息
            self._json(200, {"system_prompt": get_prompts_config()["system_prompt"]})
        elif p.path == "/api/agent_history":
            # 读取某个工作空间的 Agent 痕迹（思考 + 工具轨迹），
            # 供前端刷新页面后按消息 id 回放。?workspace=<folder>
            self._handle_agent_history_get(p)
        elif p.path == "/api/file_diff/full":
            # 被截断的 diff 卡片点「展开完整改动」时取回全文；只认随机 key，
            # 不接受路径参数，服务端不会因此去读任意文件。
            qs = parse_qs(p.query or "")
            key = (qs.get("key") or [""])[0]
            self._json(200, file_diff.full_diff(key))
        elif p.path == "/api/llm_log":
            # 读取内存中的 LLM 对话日志（实际发给模型的内容 + 真实返回），
            # 供前端「日志面板」刷新后回看（不持久化，重启即清空）
            qs = parse_qs(p.query or "")
            try:
                limit = int((qs.get("limit") or ["0"])[0])
            except (TypeError, ValueError):
                limit = 0
            self._json(200, {"ok": True, "max": llm_log.MAX_ENTRIES,
                             "entries": llm_log.snapshot(limit)})
        elif p.path == "/api/jobs":
            self._handle_jobs_get()
        elif p.path == "/api/chat/status":
            self._handle_chat_status(p)
        elif p.path == "/api/chat/stream":
            self._handle_chat_stream(p)
        elif p.path == "/api/events":
            self._handle_events(p)
        elif p.path.startswith("/api/"):
            self.send_error(404, "Not Found")
        else:
            # 其余一律视为 static/ 下的静态资源（styles.css / app.js 等）
            self._serve_static(p.path)

    def do_POST(self):
        if not self._check_token() or not self._check_request_origin():
            return
        path = urlparse(self.path).path
        if path == "/api/chat":
            self._handle_chat()
        elif path == "/api/cancel":
            self._handle_cancel()
        elif path == "/api/bash/stop":
            self._handle_bash_stop()
        elif path == "/api/projects":
            self._handle_project_create()
        elif path == "/api/project/update":
            self._handle_project_update()
        elif path == "/api/project/delete":
            self._handle_project_delete()
        elif path == "/api/sessions":
            self._handle_session_create()
        elif path == "/api/session/rename":
            self._handle_session_rename()
        elif path == "/api/session/delete":
            self._handle_session_delete()
        elif path == "/api/session/archive":
            self._handle_session_archive()
        elif path == "/api/session/unarchive":
            self._handle_session_unarchive()
        elif path == "/api/reveal":
            self._handle_reveal()
        elif path == "/api/context":
            self._handle_context()
        elif path == "/api/context/archive":
            self._handle_context_archive()
        elif path == "/api/save_product":
            self._handle_save_product()
        elif path == "/api/llm_test":
            self._handle_llm_test()
        elif path == "/api/models":
            self._handle_models()
        elif path == "/api/plan":
            self._handle_plan()
        elif path == "/api/tasks":
            self._handle_tasks()
        elif path == "/api/config":
            self._handle_config_save()
        elif path == "/api/config/reload":
            self._handle_config_reload()
        elif path == "/api/tools/discover":
            self._handle_tools_discover()
        elif path == "/api/websearch/test":
            self._handle_websearch_test()
        elif path == "/api/webfetch/test":
            self._handle_webfetch_test()
        elif path == "/api/permissions":
            self._handle_permissions_save()
        elif path == "/api/approval":
            self._handle_approval()
        elif path == "/api/steer":
            self._handle_steer()
        elif path == "/api/restart":
            self._handle_restart()
        elif path == "/api/mcp":
            self._handle_mcp_save()
        elif path == "/api/cli":
            self._handle_cli_save()
        elif path == "/api/mcp/parse":
            self._handle_mcp_parse()
        elif path == "/api/mcp/test":
            self._handle_mcp_test()
        elif path == "/api/mcp/refresh":
            self._handle_mcp_refresh()
        elif path == "/api/skills/install":
            self._handle_skills_install()
        elif path == "/api/skills/delete":
            self._handle_skills_delete()
        elif path == "/api/skills/toggle":
            self._handle_skills_toggle()
        elif path == "/api/skills/content":
            self._handle_skills_content()
        elif path == "/api/skills/config":
            self._handle_skills_config()
        elif path == "/api/workspace_settings":
            self._handle_workspace_settings_save()
        elif path == "/api/llm_log/clear":
            llm_log.clear()
            self._json(200, {"ok": True})
        elif path == "/api/jobs":
            self._handle_jobs_post()
        elif path == "/api/asr":
            self._handle_asr()
        elif path == "/api/tts":
            self._handle_tts()
        else:
            self.send_error(404, "Not Found")

    # ---------- 语音：ASR / TTS ----------
    # 分帧流协议（stream=1）：[u32 长度][完整 WAV 帧] 重复；
    # 0xFFFFFFFF 是错误帧，后面再跟 [u32 长度][UTF-8 JSON]。
    _VOICE_ERR_MAGIC = 0xFFFFFFFF

    def _handle_asr(self):
        """POST /api/asr：body 为 16kHz 16bit 单声道裸 PCM（application/octet-stream）。"""
        if not voice_mod.enabled():
            self._json(503, {"ok": False, "error": "语音能力已在设置中关闭（voice.enabled）"})
            return
        try:
            length = int(self.headers.get("Content-Length", 0) or 0)
        except (TypeError, ValueError):
            self._json(400, {"ok": False, "error": "Content-Length 非法"})
            return
        if length <= 0 or length > self.MAX_BODY_BYTES:
            self._json(400, {"ok": False, "error": "请求体大小非法"})
            return
        pcm = self.rfile.read(length)
        try:
            self._json(200, voice_mod.asr(pcm))
        except Exception as e:  # noqa: BLE001
            self._json(500, {"ok": False, "error": f"识别失败：{e}"})

    def _handle_tts(self):
        """POST /api/tts：{"text": ..., "sid": 47, "speed": 1.0, "stream": 1}。

        stream=0（默认）返回单个 WAV，兼容旧前端 / 外部调用；
        stream=1 返回逐句分帧流，合成一句发一句，前端边收边播。
        """
        if not voice_mod.enabled():
            self._json(503, {"ok": False, "error": "语音能力已在设置中关闭（voice.enabled）"})
            return
        data = self._read_json()
        if "_parse_error" in data:
            self._json(400, {"ok": False, "error": data["_parse_error"]})
            return
        text = str(data.get("text") or "")
        try:
            sid = int(data.get("sid", voice_mod.default_sid()))
            speed = float(data.get("speed", 1.0))
        except (TypeError, ValueError):
            self._json(400, {"ok": False, "error": "sid/speed 非法"})
            return
        stream = data.get("stream") in (1, True, "1", "true")
        if not stream:
            try:
                wav = voice_mod.tts(text, sid=sid, speed=speed)
            except Exception as e:  # noqa: BLE001
                self._json(500, {"ok": False, "error": f"合成失败：{e}"})
                return
            self.send_response(200)
            self.send_header("Content-Type", "audio/wav")
            self.send_header("Content-Length", str(len(wav)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(wav)
            return

        gen = voice_mod.tts_stream(text, sid=sid, speed=speed)
        # 先取第一帧再发响应头：模型缺失 / 空文本这类错误还能正常回 500 JSON，
        # 不用让前端去解析半截音频流。
        try:
            first = next(gen)
        except StopIteration:
            self._json(500, {"ok": False, "error": "合成失败：无音频输出"})
            return
        except Exception as e:  # noqa: BLE001
            self._json(500, {"ok": False, "error": f"合成失败：{e}"})
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self.end_headers()
        wav = first
        try:
            while True:
                self.wfile.write(struct.pack(">I", len(wav)))
                self.wfile.write(wav)
                self.wfile.flush()
                wav = next(gen)
        except StopIteration:
            pass
        except (BrokenPipeError, ConnectionResetError,
                ConnectionAbortedError, OSError):
            pass  # 用户点了停止 / 切会话，连接断开属正常
        except Exception as e:  # noqa: BLE001
            err = json.dumps({"error": f"合成失败：{e}"},
                             ensure_ascii=False).encode("utf-8")
            try:
                self.wfile.write(struct.pack(">II", self._VOICE_ERR_MAGIC,
                                            len(err)) + err)
                self.wfile.flush()
            except OSError:
                pass
        finally:
            try:
                gen.close()
            except Exception:  # noqa: BLE001
                pass

    # ---------- Agent 痕迹：读取（供前端刷新后回放） ----------
    def _handle_agent_history_get(self, parsed_path):
        qs = parse_qs(parsed_path.query or "")
        folder = (qs.get("workspace") or [None])[0]
        sid = (qs.get("id") or [None])[0]
        if not folder or not is_valid_workspace_root(folder):
            self._json(400, {"ok": False, "error": "workspace 无效"})
            return
        # 有 id 时读具体会话 folder 下的 agent-history.json；
        # 无 id 时保持旧行为（读工作空间根，兼容老前端）。
        if sid:
            sess = get_session(folder, sid)
            if sess is None:
                self._json(404, {"ok": False, "error": "会话不存在"})
                return
            target = sess.get("folder") or folder
        else:
            target = folder
        self._json(200, {"ok": True, "history": load_agent_history(target)})

    # ---------- 定时任务：列表 / 增删改（scheduler 面板用） ----------
    def _jobs_ctx(self, payload: dict) -> dict | None:
        """解析 POST /api/jobs 的公共上下文；workspace 无效时已回 400。"""
        ws_root = str(payload.get("workspace") or "").strip()
        if not ws_root or not is_valid_workspace_root(ws_root):
            self._json_error(400, "workspace 无效")
            return None
        session_id = str(payload.get("session") or "").strip()
        session_name = ""
        if session_id:
            sobj = get_session(ws_root, session_id)
            if sobj is not None:
                session_name = str(sobj.get("name") or "")
        return {
            "ws_root": ws_root,
            "session": session_id,
            "session_name": session_name,
            "max_jobs": int((TOOLS_CONFIG.get("schedule_task") or {})
                            .get("max_jobs_per_workspace") or 20),
        }

    def _handle_events(self, parsed_path) -> None:
        """会话级 SSE 总线：?session=<id> 订阅该会话的 job_done / chat_done。

        多浏览器 / 多设备可同时订阅同一会话（event_bus 广播）。
        事件只推「连接之后」发生的；历史消息靠 GET /api/session 拉全量对齐。
        token 走查询参数（EventSource 不能自定义请求头）。
        """
        q = parse_qs(parsed_path.query)
        session_id = (q.get("session") or [""])[0].strip()
        if not session_id:
            self._json(400, {"error": "缺少 session 参数"})
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self.end_headers()
        sub = event_bus.subscribe(session_id)
        try:
            self.wfile.write(b": connected\n\n")
            self.wfile.flush()
            while True:
                try:
                    ev = sub.get(timeout=15)
                    self.wfile.write(
                        ("data: " + json.dumps(ev, ensure_ascii=False)
                         + "\n\n").encode("utf-8"))
                    self.wfile.flush()
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")  # 心跳：防代理掐空闲连接
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError,
                ConnectionAbortedError, OSError):
            pass
        finally:
            event_bus.unsubscribe(session_id, sub)

    def _handle_jobs_get(self):
        qs = parse_qs(urlparse(self.path).query or "")
        ws_root = str((qs.get("workspace") or [""])[0]).strip()
        if not ws_root or not is_valid_workspace_root(ws_root):
            self._json_error(400, "workspace 无效")
            return
        jobs = sched_mod.load_jobs(ws_root)
        status = sched_mod.scheduler.status(ws_root)
        rows = []
        for j in jobs:
            st = status.get(j.get("id")) or {}
            rows.append({
                "job_id": j.get("id"),
                "name": j.get("name"),
                "prompt": j.get("prompt"),
                "type": j.get("type"),
                "cron": j.get("cron") or "",
                "every_seconds": j.get("every_seconds") or 0,
                "enabled": bool(j.get("enabled")),
                "session": j.get("session") or "",
                "session_name": j.get("session_name") or "",
                "created_at": j.get("created_at") or "",
                "last_run": j.get("last_run") or "",
                "last_result": j.get("last_result") or "",
                "last_error": j.get("last_error") or "",
                "next_run": st.get("next") or "",
                "running": st.get("running") or "",
                "notify": sched_mod.normalize_notify_cfg(j.get("notify")),
            })
        self._json(200, {"ok": True, "count": len(rows), "jobs": rows,
                         "ws_notify": sched_mod.load_ws_notify(ws_root)})

    def _handle_jobs_post(self):
        payload = self._read_json()
        if "_parse_error" in payload:
            self._json_error(400, f"JSON 解析失败：{payload['_parse_error']}")
            return
        ctx = self._jobs_ctx(payload)
        if ctx is None:
            return
        args = {
            "action": payload.get("action") or "list",
            "name": payload.get("name"),
            "prompt": payload.get("prompt"),
            "type": payload.get("type"),
            "cron": payload.get("cron"),
            "every_seconds": payload.get("every_seconds"),
            "enabled": payload.get("enabled"),
            "job_id": payload.get("job_id"),
            "notify": payload.get("notify"),
        }
        from .tools import run_schedule_task
        out = run_schedule_task(args, ctx)
        # 落盘成功后让调度器立即重排（create 时 run_schedule_task 已登记工作空间）
        if out.get("ok") and str(args["action"]) in ("create", "update"):
            sched_mod.scheduler.register_workspace(ctx["ws_root"])
            if args.get("job_id"):
                sched_mod.scheduler.refresh_job(ctx["ws_root"], str(args["job_id"]))
        if not out.get("ok"):
            self._json_error(400, str(out.get("error") or "操作失败"))
            return
        self._json(200, {"ok": True, **out})

    # ---------- Agent 工具 / 提示词配置：写入（持久化到 config.json） ----------
    def _handle_config_save(self):
        payload = self._read_json()
        if "_parse_error" in payload:
            self._json_error(400, f"JSON 解析失败：{payload['_parse_error']}")
            return
        tools = payload.get("tools")
        prompts = payload.get("prompts")
        voice = payload.get("voice")
        if tools is None and prompts is None and voice is None:
            self._json_error(400, "缺少 tools / prompts / voice 对象")
            return
        if isinstance(tools, dict):
            ok, err = save_tools_config(tools)
            if not ok:
                self._json_error(400, err)
                return
        if isinstance(prompts, dict):
            ok, err = save_prompts_config(prompts)
            if not ok:
                self._json_error(400, err)
                return
        if isinstance(voice, dict):
            ok, err = save_voice_config(voice)
            if not ok:
                self._json_error(400, err)
                return
        # 返回写入后的最新配置，供前端刷新缓存；config_path 用于回显实际落盘位置
        self._json(200, {"ok": True, "tools": get_tools_config(),
                         "prompts": get_prompts_config(),
                         "prompts_overridden": get_prompts_overridden(),
                         "voice": get_voice_config(),
                         **config_status()})

    # ---------- 从磁盘重新加载生效配置（前端「刷新配置」按钮） ----------
    def _handle_config_reload(self):
        """手改 ~/.dsone/config.json 后免重启生效。

        只做 reload_config()（原地 clear+update，各模块的快照引用仍有效），
        不写任何文件；返回回显用的来源诊断与最新 tools / prompts。
        """
        reload_config()
        self._json(200, {"ok": True, **config_status(),
                         "tools": get_tools_config(),
                         "prompts": get_prompts_config(),
                         "prompts_overridden": get_prompts_overridden()})

    # ---------- 网页搜索自检（前端「Agent 工具 → 网页搜索」卡片） ----------
    def _handle_tools_discover(self):
        """「根据地址发现」：只读扫描一个安装目录，返回可用运行时。

        不写 config.json、不执行用户提供的命令，也不进任何会话；前端把探测到的
        python / java / node 追加到「代码执行（运行时）」注册表，由用户点
        「保存」才落盘。命令执行卡不再暴露手工环境路径输入框。
        """
        payload = self._read_json()
        if "_parse_error" in payload:
            self._json_error(400, f"JSON 解析失败：{payload['_parse_error']}")
            return
        result = discover_env_paths(str(payload.get("path") or "")[:500])
        self._json(200, {"ok": not result.get("error"), **result})

    def _handle_websearch_test(self):
        """用当前已保存的 websearch 配置真实搜一次，返回各源结果 / 失败原因。

        只读配置、不写文件、不进任何会话；用来区分「服务不可达」「SearXNG
        上游引擎全超时」「页面解析不到结果」这三类完全不同的故障。
        """
        payload = self._read_json()
        if "_parse_error" in payload:
            self._json_error(400, f"JSON 解析失败：{payload['_parse_error']}")
            return
        query = str(payload.get("query") or "").strip()[:200]
        if not query:
            self._json_error(400, "搜索关键词不能为空")
            return
        from .tools import run_websearch
        cfg = dict(TOOLS_CONFIG.get("websearch") or {})
        self._json(200, run_websearch(query, cfg=cfg))

    def _handle_webfetch_test(self):
        """用当前已保存的 webfetch 配置真实抓一个网址，返回正文 / 失败原因。

        只读配置、不写文件、不进任何会话；用来区分「内网地址被拒绝」「HTTP 状态
        异常」「类型不是文本」「正文被截断」这几类情况。
        """
        payload = self._read_json()
        if "_parse_error" in payload:
            self._json_error(400, f"JSON 解析失败：{payload['_parse_error']}")
            return
        url = str(payload.get("url") or "").strip()[:2000]
        if not url:
            self._json_error(400, "抓取地址不能为空")
            return
        from .tools import run_webfetch
        cfg = dict(TOOLS_CONFIG.get("webfetch") or {})
        self._json(200, run_webfetch(url, cfg=cfg))

    # ---------- 文件系统权限：配置保存 / 越界审批 ----------
    def _handle_permissions_save(self):
        payload = self._read_json()
        if "_parse_error" in payload:
            self._json_error(400, f"JSON 解析失败：{payload['_parse_error']}")
            return
        ok, err = save_permissions_config(payload.get("permissions") or {})
        if not ok:
            self._json_error(400, err)
            return
        self._json(200, {"ok": True, "permissions": get_permissions_config()})

    def _handle_approval(self):
        """前端在 bash 卡片上点「允许本次 / 永久允许 / 拒绝」后调用。

        /api/chat 的 Agent 线程正阻塞在 broker.request() 的 Event.wait() 上；
        ThreadingHTTPServer 让本请求在另一条连接里执行，set() 后那边立即继续。
        """
        payload = self._read_json()
        if "_parse_error" in payload:
            self._json_error(400, f"JSON 解析失败：{payload['_parse_error']}")
            return
        ok, msg = perms.broker.resolve(
            str(payload.get("token") or ""), str(payload.get("action") or ""))
        if not ok:
            self._json_error(400, msg)
            return
        self._json(200, {"ok": True, "message": msg})

    def _handle_steer(self):
        """回合内引导：把用户追加的指令投进在途 /api/chat 的邮箱。

        与 /api/approval 一样依赖 ThreadingHTTPServer：SSE 流在一条连接上跑，
        本请求在另一条连接里只做「投递」，不打断流、不改 messages、不新建
        /api/chat（同会话互斥会 409）。Agent 线程在下一个轮边界 drain 后
        append 到 work 末尾，前缀逐位不变，KVMem 命中不归零。
        """
        payload = self._read_json()
        if "_parse_error" in payload:
            self._json_error(400, f"JSON 解析失败：{payload['_parse_error']}")
            return
        req_id = (str(payload.get("request_id") or "")
                  or self.headers.get("X-Request-Id") or "")
        if not req_id:
            self._json_error(400, "request_id 必填")
            return
        cfg = get_steering_config()
        if not cfg.get("enabled", True):
            self._json_error(403, "回合内引导已在配置中关闭")
            return
        with _active_lock:
            active = req_id in _active_requests
        if not active:
            self._json_error(404, "该回合不存在或已结束")
            return
        box = _steer_registry.get(req_id)
        if box is None:
            self._json_error(404, "该回合不支持引导（可能不是 Agent 回合）")
            return
        # 上限随 POST /api/config/reload 热生效；纯服务端参数，不进任何提示词。
        box.max_pending = max(1, int(cfg.get("max_pending") or 8))
        box.max_chars = max(1, int(cfg.get("max_chars") or 2000))
        ok, msg, rec = _steer_registry.post(req_id, str(payload.get("text") or ""))
        if not ok:
            self._json_error(400, msg)
            return
        self._json(200, {"ok": True, "id": rec["id"],
                         "seq": rec["seq"], "message": msg})

    # ---------- MCP 服务器：保存 / 测试 / 刷新 ----------
    def _handle_mcp_save(self):
        payload = self._read_json()
        if "_parse_error" in payload:
            self._json_error(400, f"JSON 解析失败：{payload['_parse_error']}")
            return
        ok, err = save_mcp_config(payload)
        if not ok:
            self._json_error(400, err)
            return
        # 保存会按配置指纹断掉旧连接；返回最新配置与状态，由前端决定是否刷新发现
        self._json(200, {"ok": True, "config": get_mcp_config(),
                         "status": mcp_client.status()})

    def _handle_cli_save(self):
        payload = self._read_json()
        if "_parse_error" in payload:
            self._json_error(400, f"JSON 解析失败：{payload['_parse_error']}")
            return
        ok, err = save_cli_config(payload)
        if not ok:
            self._json_error(400, err)
            return
        self._json(200, {"ok": True, "config": get_cli_config()})

    def _handle_mcp_parse(self):
        """解析前端粘贴的市面 MCP JSON；只回显规范化结果，不写配置、不连服务器。"""
        payload = self._read_json()
        if "_parse_error" in payload:
            self._json_error(400, f"JSON 解析失败：{payload['_parse_error']}")
            return
        raw = payload.get("text", payload.get("config", payload))
        servers, err = parse_mcp_json(raw)
        if err:
            self._json(200, {"ok": False, "error": err, "servers": []})
            return
        self._json(200, {"ok": True, "error": "", "servers": servers,
                         "mcpServers": to_mcp_json(servers)["mcpServers"],
                         "text": format_mcp_json(servers)})

    def _handle_mcp_test(self):
        """临时连一台服务器做握手 + tools/list，不改配置、不加入连接池。"""
        payload = self._read_json()
        if "_parse_error" in payload:
            self._json_error(400, f"JSON 解析失败：{payload['_parse_error']}")
            return
        server = payload.get("server") if isinstance(payload.get("server"), dict) else payload
        self._json(200, mcp_client.test_server(server))

    def _handle_mcp_refresh(self):
        """断开全部连接并重新发现工具（配置改动 / 服务器重启后手动刷新）。"""
        status = mcp_client.refresh()
        self._json(200, {"ok": True, "status": status,
                         "tools": mcp_client.cached_tool_names()})

    # ================= Skills：发现 / 安装 / 启停 / 预览 / 全局配置 =================
    # 技能一律写在 .dsone 容器内：全局 ~/.dsone/skills/，工作空间 <root>/.dsone/skills/。
    # 所有写操作前先校验工作空间身份，防止接口被用来往任意目录写文件。
    @staticmethod
    def _resolve_skills_root(src: dict) -> tuple[str | None, str]:
        raw = src.get("workspace") or src.get("project") or src.get("path")
        if not raw:
            return PROJECTS_ROOT, ""          # 未指定 = 默认工作空间
        try:
            p = os.path.abspath(os.path.expanduser(str(raw)))
        except (OSError, ValueError):
            return None, "工作空间路径非法"
        key = os.path.normcase(p)
        if key == os.path.normcase(os.path.abspath(PROJECTS_ROOT)):
            return PROJECTS_ROOT, ""
        for item in list_projects():
            if os.path.normcase(os.path.abspath(str(item.get("path") or ""))) == key:
                return item["path"], ""
        # 未登记但已初始化 .dsone 数据目录的地址也接受
        from .workspace import ws_data_dir
        if os.path.isdir(ws_data_dir(p)):
            return p, ""
        return None, "工作空间未登记且未初始化 .dsone 容器，拒绝在此写入技能"

    @staticmethod
    def _skills_state(ws_root: str) -> dict:
        cfg = get_skills_config()
        include_global = cfg.get("include_global", True) is not False
        found = skills_mod.list_skills(ws_root, include_global)
        return {"ok": True, "config": cfg,
                "roots": skills_mod.roots(ws_root, include_global),
                "skills": [skills_mod.public_entry(e) for e in found],
                "enabled_count": sum(1 for e in found if e["enabled"])}

    def _skills_request(self) -> tuple[dict | None, str | None, str | None]:
        """读取 POST 体并解析出 (payload, ws_root, 目标 skills 目录)。失败时已写好响应。"""
        payload = self._read_json()
        if "_parse_error" in payload:
            self._json_error(400, f"JSON 解析失败：{payload['_parse_error']}")
            return None, None, None
        root, err = self._resolve_skills_root(payload)
        if err:
            self._json(400, {"ok": False, "error": err})
            return None, None, None
        target = payload.get("target")
        if target not in ("global", "workspace"):
            target = "workspace"
        return payload, root, skills_mod.root_for_target(root, target)

    def _handle_skills_get(self, parsed_path):
        qs = parse_qs(parsed_path.query or "")
        src = {k: (v[0] if v else "") for k, v in qs.items()}
        root, err = self._resolve_skills_root(src)
        if err:
            self._json(400, {"ok": False, "error": err})
            return
        self._json(200, self._skills_state(root))

    def _handle_skills_install(self):
        payload, ws_root, root_dir = self._skills_request()
        if payload is None:
            return
        files = payload.get("files")
        result = skills_mod.install_skill(
            root_dir,
            mode=str(payload.get("mode") or "text"),
            name=str(payload.get("name") or ""),
            content=str(payload.get("content") or ""),
            files=files if isinstance(files, dict) else None,
            zip_b64=str(payload.get("zip") or ""),
            src_dir=str(payload.get("src_dir") or ""),
            overwrite=payload.get("overwrite") is True,
            keep_files=payload.get("keep_files") is True,
            scope="global" if payload.get("target") == "global" else "workspace",
        )
        # state 提供最新列表；result 的 ok/error 覆盖它（安装失败不能显示成成功）
        self._json(200, {**self._skills_state(ws_root), **result})

    def _handle_skills_delete(self):
        payload, ws_root, root_dir = self._skills_request()
        if payload is None:
            return
        result = skills_mod.delete_skill(root_dir, str(payload.get("name") or ""))
        # state 提供最新列表；result 的 ok/error 覆盖它（安装失败不能显示成成功）
        self._json(200, {**self._skills_state(ws_root), **result})

    def _handle_skills_toggle(self):
        payload, ws_root, root_dir = self._skills_request()
        if payload is None:
            return
        result = skills_mod.set_enabled(root_dir, str(payload.get("name") or ""),
                                        payload.get("enabled") is True)
        # state 提供最新列表；result 的 ok/error 覆盖它（安装失败不能显示成成功）
        self._json(200, {**self._skills_state(ws_root), **result})

    def _handle_skills_content(self):
        payload, _ws_root, root_dir = self._skills_request()
        if payload is None:
            return
        result = skills_mod.read_content(root_dir, str(payload.get("name") or ""),
                                         payload.get("file") or None)
        self._json(200, result)

    def _handle_skills_config(self):
        payload = self._read_json()
        if "_parse_error" in payload:
            self._json_error(400, f"JSON 解析失败：{payload['_parse_error']}")
            return
        part = {k: v for k, v in payload.items()
                if k in ("enabled", "include_global", "max_content_chars")}
        if not part:
            self._json_error(400, "缺少 skills 配置字段")
            return
        ok, err = save_skills_config(part)
        if not ok:
            self._json_error(400, err)
            return
        self._json(200, {"ok": True, "config": get_skills_config()})

    # ---------- 工作空间级 settings.json：读取（追加进沙箱白名单） ----------
    def _handle_workspace_settings_get(self, parsed_path):
        qs = parse_qs(parsed_path.query or "")
        folder = (qs.get("path") or [None])[0]
        if not folder or not is_valid_workspace_root(folder):
            self._json_error(400, "工作空间无效")
            return
        self._json(200, {"ok": True, "path": folder,
                         "settings": load_workspace_settings(folder)})

    def _handle_workspace_settings_save(self):
        payload = self._read_json()
        if "_parse_error" in payload:
            self._json_error(400, f"JSON 解析失败：{payload['_parse_error']}")
            return
        folder = payload.get("workspace")
        settings = payload.get("settings")
        if not folder or not is_valid_workspace_root(folder):
            self._json_error(400, "工作空间无效")
            return
        if not isinstance(settings, dict):
            self._json_error(400, "settings 必须是对象")
            return
        try:
            save_workspace_settings(folder, settings)
        except Exception as e:  # noqa: BLE001
            self._json_error(400, str(e))
            return
        self._json(200, {"ok": True, "settings": load_workspace_settings(folder)})

    # ---------- 工作空间：写入/清空上下文 ----------
    def _handle_context(self):
        payload = self._read_json()
        if "_parse_error" in payload:
            self._json_error(400, f"JSON 解析失败：{payload['_parse_error']}")
            return
        folder = payload.get("workspace")
        session_arg = payload.get("session")
        messages = payload.get("messages")
        # 只认已初始化的工作空间，挡住把任意目录当写入目标（含 ~/.ssh 等）。
        if not folder or not is_valid_workspace_root(folder):
            self._json_error(400, "workspace 无效")
            return
        if not isinstance(messages, list):
            self._json_error(400, "messages 必须是列表")
            return
        try:
            # 落盘到会话文件夹 sessions/<sid>/（与 /api/chat 的 finally 一致）；
            # 旧版不带 session 时写到工作空间根，会持续膨胀出孤儿 context.json。
            _, session_folder, _ = resolve_session(folder, session_arg)
            # merge=False（默认）：前端主动“写入/清空上下文”，用传入内容覆盖磁盘
            #   （避免用户清空后旧消息残留）；
            # merge=true：流式对话/任务执行后的例行持久化——按 message id 与磁盘
            #   去重合并追加，防止同会话并行任务互相覆盖丢失对方的消息。
            merge = payload.get("merge") is True
            save_context(session_folder, messages, merge=merge)
            if not merge:
                # 覆盖式写入（清空 / 手工编辑历史）：旧分叉点不再适用
                discard_summary_state(session_folder)
        except Exception as e:  # noqa: BLE001
            self._json_error(500, str(e))
            return
        self._json(200, {"ok": True})

    # ---------- 工作空间：归档当前上下文并新建 ----------
    def _handle_context_archive(self):
        payload = self._read_json()
        if "_parse_error" in payload:
            self._json_error(400, f"JSON 解析失败：{payload['_parse_error']}")
            return
        folder = payload.get("workspace")
        session_arg = payload.get("session")
        # 只认已初始化的工作空间，挡住把任意目录当写入目标（含 ~/.ssh 等）。
        if not folder or not is_valid_workspace_root(folder):
            self._json_error(400, "workspace 无效")
            return
        try:
            # 归档目标同样是会话文件夹（旧版不带 session 时归档的是工作空间根的孤儿文件）
            _, session_folder, _ = resolve_session(folder, session_arg)
            new_id, hist_name = archive_context(session_folder)
            # 新会话不能继承旧的冻结摘要分叉点
            discard_summary_state(session_folder)
        except Exception as e:  # noqa: BLE001
            self._json_error(500, str(e))
            return
        self._json(200, {"ok": True, "session_id": new_id, "archived_to": hist_name})

    # ---------- 工作空间：保存文件产物 ----------
    def _handle_save_product(self):
        payload = self._read_json()
        if "_parse_error" in payload:
            self._json_error(400, f"JSON 解析失败：{payload['_parse_error']}")
            return
        folder = payload.get("workspace")
        filename = payload.get("filename")
        content = payload.get("content", "")
        # 只认已初始化的工作空间，挡住把任意目录当写入目标（含 ~/.ssh 等）。
        if not folder or not is_valid_workspace_root(folder):
            self._json_error(400, "workspace 无效")
            return
        if not filename:
            self._json_error(400, "filename 不能为空")
            return
        # 仅取基名，禁止路径穿越；同时挡掉隐藏文件、非法字符与关键数据文件名
        fn = os.path.basename(str(filename))
        if (not fn or fn.startswith(".") or ".." in fn or len(fn) > 128
                or any(ch in fn for ch in '\\/:*?"<>|')):
            self._json_error(400, "filename 非法")
            return
        if fn.lower() in {"context.json", "registry.json", "workspace.json",
                          "settings.json", "agent-history.json"}:
            self._json_error(400, "filename 为保留数据文件，不允许覆盖")
            return
        target = os.path.join(folder, fn)
        # 二次校验：目标必须严格位于工作空间目录内
        if os.path.abspath(os.path.dirname(target)) != os.path.abspath(folder):
            self._json_error(400, "filename 非法（禁止路径穿越）")
            return
        try:
            with open(target, "w", encoding="utf-8") as f:
                f.write(content if isinstance(content, str)
                        else json.dumps(content, ensure_ascii=False, indent=2))
        except Exception as e:  # noqa: BLE001
            self._json_error(500, str(e))
            return
        self._json(200, {"path": target, "name": fn})

    # ---------- 连通性检查：前端「测试连接」按钮 ----------
    def _handle_llm_test(self):
        payload = self._read_json()
        if "_parse_error" in payload:
            self._json_error(400, f"JSON 解析失败：{payload['_parse_error']}")
            return
        cfg = {}
        if payload.get("model_id"):
            cfg["model_id"] = payload["model_id"]
        if payload.get("api_base"):
            cfg["api_base"] = payload["api_base"]
        if payload.get("api_key"):
            cfg["api_key"] = payload["api_key"]
        # 轻量检查：仅请求 {api_base}/models（无需真实对话），判断服务端点是否可达
        try:
            model = _build_model(cfg)
            models = model.client.models.list()
            names = [getattr(m, "id", "") for m in (models.data if hasattr(models, "data") else [])]
            self._json(200, {"ok": True, "models": names})
        except Exception as e:  # noqa: BLE001
            self._json(200, {"ok": False, "error": str(e)})

    # ---------- 模型清单：前端「一键设置模型」拉取可用模型 ----------
    def _handle_models(self):
        payload = self._read_json()
        if "_parse_error" in payload:
            self._json_error(400, f"JSON 解析失败：{payload['_parse_error']}")
            return
        cfg = {}
        if payload.get("api_base"):
            cfg["api_base"] = payload["api_base"]
        if payload.get("api_key"):
            cfg["api_key"] = payload["api_key"]
        if payload.get("model_id"):
            cfg["model_id"] = payload["model_id"]
        # 轻量请求 {api_base}/models（不发对话），仅枚举服务端可用模型
        try:
            model = _build_model(cfg)
            models = model.client.models.list()
            names = [getattr(m, "id", "") for m in (models.data if hasattr(models, "data") else [])]
            self._json(200, {"ok": True, "models": [n for n in names if n]})
        except Exception as e:  # noqa: BLE001
            self._json(200, {"ok": False, "error": str(e)})

    # ---------- 任务分解：规划（非流式，返回任务清单） ----------
    def _handle_plan(self):
        payload = self._read_json()
        if "_parse_error" in payload:
            self._json_error(400, f"JSON 解析失败：{payload['_parse_error']}")
            return
        prompt = (payload.get("prompt") or "").strip()
        if not prompt:
            self._json_error(400, "prompt 不能为空")
            return
        cfg = {}
        if payload.get("model"):
            cfg["model_id"] = payload["model"]
        if payload.get("api_base"):
            cfg["api_base"] = payload["api_base"]
        if payload.get("api_key"):
            cfg["api_key"] = payload["api_key"]
        conversation = payload.get("messages") if isinstance(payload.get("messages"), list) else []
        plan_id = "plan-" + uuid.uuid4().hex[:8]
        try:
            tasks = plan_tasks(prompt, config=cfg or None, conversation=conversation)
            # 对话日志：任务规划也是一次模型调用（非流式，仅入内存缓冲，
            # 面板刷新后可见——本条请求没有 SSE 流可推）
            llm_log.log_event(
                None, "request", request_id=plan_id, mode="plan",
                model=cfg.get("model_id") or DEFAULT_CONFIG.get("model_id") or "",
                tools=[], prompt=prompt)
            llm_log.log_event(None, "llm_response", request_id=plan_id, round=1,
                              round_id="", duration_ms=0,
                              content=json.dumps(tasks, ensure_ascii=False, indent=2),
                              finish_reason="stop",
                              extra={"note": "任务规划（/api/plan，非流式单次调用）"})
            self._json(200, {"ok": True, "tasks": tasks})
        except Exception as e:  # noqa: BLE001
            llm_log.log_event(None, "llm_response", request_id=plan_id, round=1,
                              round_id="", duration_ms=0, error=str(e),
                              extra={"note": "任务规划（/api/plan，非流式单次调用）"})
            self._json(200, {"ok": False, "error": str(e)})

    # ---------- 任务分解：逐任务执行（SSE） ----------

    def _handle_tasks(self):
        payload = self._read_json()
        if "_parse_error" in payload:
            self._json_error(400, f"JSON 解析失败：{payload['_parse_error']}")
            return

        prompt = (payload.get("prompt") or "").strip()
        tasks = payload.get("tasks")
        if not prompt or not isinstance(tasks, list) or not tasks:
            self._json_error(400, "prompt 与 tasks 均为必填")
            return

        config: dict = {}
        if payload.get("model"):
            config["model_id"] = payload["model"]
        if payload.get("api_base"):
            config["api_base"] = payload["api_base"]
        if payload.get("api_key"):
            config["api_key"] = payload["api_key"]
        # 日志面板用的模型名（请求未指定时取服务端默认）
        model_label = config.get("model_id") or DEFAULT_CONFIG.get("model_id") or ""
        # 双预算必须提前解包：下面的 llm_log request 事件就要用，旧代码
        # 直到函数后半段才解包，/api/tasks 首条日志会抛 UnboundLocalError
        # 并直接中断整条 SSE 流。
        max_tokens, reasoning_budget = _budget_from_payload(payload)

        # 统一解析「工作空间 → 会话」：未指定项目 / 会话时用默认工作空间新建会话
        project_arg = payload.get("project")
        session_arg = payload.get("session")
        pmeta, folder, smeta = resolve_session(project_arg, session_arg)
        meta = pmeta
        cur_session = smeta
        project_prompt_extra = build_project_system_prompt(None, pmeta)

        # 登记本次请求，供 /api/cancel 触发中断
        req_id = self.headers.get("X-Request-Id") or str(uuid.uuid4())
        stop_event = threading.Event()
        # 本次请求内“正在执行”的并行批次任务停止信号表（供单任务取消）
        task_stops: dict[int, threading.Event] = {}
        with _active_lock:
            _active_requests[req_id] = stop_event
            _task_stop_registry[req_id] = task_stops

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self.end_headers()

        # SSE 写锁：并行批次里多个任务线程会同时往同一条连接写，
        # 必须串行化 wfile 写入，否则并发写会把不同任务的数据字节交错、损坏流。
        sse_lock = threading.Lock()

        def sse(obj: dict) -> None:
            with sse_lock:
                try:
                    self.wfile.write(
                        f"data: {json.dumps(obj, ensure_ascii=False)}\n\n".encode("utf-8")
                    )
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    stop_event.set()  # 连接已断：通知所有生成循环尽快退出
                    # 并行批次的子任务用 task_stops[idx] 作为专属停止信号，
                    # 只置全局 stop_event 挡不住它们，会一直烧到 max_tokens。
                    with _active_lock:
                        for te in list(task_stops.values()):
                            te.set()

        # 先告知前端当前（可能刚新建的）工作空间 / 项目 / 会话信息
        sse({
            "type": "workspace",
            "project": (pmeta.get("id") if pmeta else meta.get("id")),
            "project_name": (pmeta.get("name") if pmeta else meta.get("name")),
            "project_path": (pmeta.get("path") if pmeta else folder),
            "session": (cur_session.get("id") if cur_session else None),
            "session_name": (cur_session.get("name") if cur_session else None),
            "path": (pmeta.get("path") if pmeta else folder),
            "name": (cur_session.get("name") if cur_session else meta.get("name")),
        })

        # 对话日志：任务执行请求开始（各子任务的模型调用按 task_index 归入本组）
        llm_log.log_event(
            sse, "request", request_id=req_id, mode="tasks",
            model=model_label,
            temperature=payload.get("temperature"),
            max_tokens=max_tokens,
            reasoning_budget=reasoning_budget,
            tools=[], prompt=prompt,
            cache_profile=cache_profile.for_api(_current_profile()),
            strategy=str((payload.get("context_config") or CONTEXT_CONFIG)
                         .get("strategy") or "passthrough"))

        # 构建执行“种子上下文” = 已有对话历史（前端传入的 priorMessages 已不含本次需求）。
        # ⚠️ 关键：绝不能把本次原始需求（prompt）再放进每个子任务的上下文——
        # 它已被拆解成各任务的 instruction，子任务只应看到“自己的指令”。
        # 否则像“介绍自己并介绍黑洞”这种复合需求，会让每个子任务都看到完整双重问题，
        # 导致每条回答都把所有子问题答一遍（任务1答里混黑洞、任务2答里混自我介绍）。
        seed = list(payload.get("messages")) if isinstance(payload.get("messages"), list) else []
        if not any(isinstance(m, dict) and m.get("role") == "system" for m in seed):
            seed = [{"role": "system",
                     "content": get_prompts_config()["system_prompt"]}, *seed]
        # 防御旧版前端（曾把本次需求也放进 messages）：仅当末条 user 消息正是本次
        # 原始需求时才剔除，避免误伤历史里内容相同的更早消息。
        if prompt and seed:
            _last = seed[-1]
            if (isinstance(_last, dict) and _last.get("role") == "user"
                    and str(_last.get("content") or "").strip() == prompt.strip()):
                seed.pop()
        # 项目级设定 / 挂载文件清单不写回存盘历史（否则 system 每轮变长），
        # 改为在每个子任务上下文里冻结到 L0 system 末尾（浅拷贝、不落盘）。
        task_runtime_blocks = [str(project_prompt_extra).strip()] if project_prompt_extra else []

        ctx_cfg = payload.get("context_config") or CONTEXT_CONFIG
        task_prof = _current_profile(config.get("api_base", ""),
                                     config.get("model_id", ""))
        # 每个子任务预先生成稳定的消息 id：随 task_start 下发给前端（前端用它
        # 作 user/assistant 消息的 id），后端压缩事件也按同一 id 落盘，
        # 刷新回放时才能把提示条还原到对应的分栏列。
        task_msg_ids = {i: str(uuid.uuid4()) for i in range(len(tasks))}
        task_user_msg_ids = {i: str(uuid.uuid4()) for i in range(len(tasks))}
        task_identity = compute_identity(
            model_id=model_label,
            api_base=config.get("api_base") or DEFAULT_CONFIG.get("api_base", ""),
            prompts=get_prompts_config(),
            tool_names=[n for n in _TOOL_ORDER
                        if (TOOLS_CONFIG.get(n) or {}).get("enabled")],
            disable_thinking=DEFAULT_CONFIG.get("disable_thinking", True),
        )
        sum_prompt = (ctx_cfg.get("summary") or {}).get("summary_prompt", "")
        model_cfg = config or None

        def summarize_fn(old_msgs):  # noqa: E301
            formatted = "\n".join(
                f"[{m.get('role', '?')}] {content_text(m.get('content'))}"
                for m in old_msgs
            )
            user_content = (sum_prompt or "请简洁总结下面的对话记录。") + "\n\n" + formatted
            # 对话日志：摘要压缩本身也是一次模型调用（round=0 表示辅助调用）
            sum_call = llm_log.log_event(
                sse, "llm_call", request_id=req_id, round=0,
                model=model_label, params={"note": "上下文摘要分叉（内部调用）"},
                messages=[{"role": "user", "content": user_content}])
            # 内部辅助调用：512 预算禁不起 thinking，强制关闭（不跟随全局开关）
            text = call_llm(
                [{"role": "user", "content": user_content}],
                config=model_cfg,
                temperature=0.2,
                max_tokens=512,
                force_disable_thinking=True,
            )
            llm_log.log_event(sse, "llm_response", request_id=req_id,
                              round=0, round_id=sum_call.get("id") or "",
                              duration_ms=0, content=text or "",
                              finish_reason="stop",
                              extra={"note": "上下文摘要分叉（内部调用）"})
            return text

        temperature = payload.get("temperature")
        accumulate = list(seed)
        total = len(tasks)

        # 按 group（执行批次）分组：相同 group = 互不依赖、可并行；
        # 不同 group = 必须按序号先后执行（后一批依赖前一批产出）。
        # （plan_tasks 已把“依赖关系”编码进 group，前端也据此画流程图）
        group_map: dict[int, list] = {}
        for idx, task in enumerate(tasks):
            g = 1
            if isinstance(task, dict):
                gv = task.get("group")
                if isinstance(gv, int) and gv > 0:
                    g = gv
            group_map.setdefault(g, []).append((idx, task))
        ordered_groups = sorted(group_map.keys())

        # 单任务执行闭包：在“当前累积上下文 + 本任务指令”上跑一遍流式生成，
        # 增量按 task_index 发回前端；返回最终文本。stop 用该任务专属事件（并行时）
        # 或整请求 stop_event（串行时，未单独登记）。
        #
        # 达到 max_tokens 上限（finish_reason=length）时如实标记 truncated，
        # 前端给可见提示，由用户显式发送「继续」。下方自动续写循环默认关闭
        # （TASK_MAX_CONTINUE=0），改回 3 可恢复：把已生成内容作为 assistant
        # 消息追加进上下文再要模型接着写，最多 TASK_MAX_CONTINUE 轮。
        def run_one_task(idx: int, instruction: str) -> str:
            acc_msgs = accumulate + [
                {"role": "user", "content": instruction, "include_in_context": True}
            ]
            try:
                managed, info = apply_context_strategy(
                    acc_msgs, config=ctx_cfg, summarize_fn=summarize_fn,
                    profile=task_prof, identity=task_identity,
                    summary_state=load_summary_state(folder) if folder else {},
                    save_summary_state=(lambda st: save_summary_state(folder, st))
                    if folder else None,
                )
                blocks = task_runtime_blocks + [
                    str(b) for b in (info.get("runtime_blocks") or []) if b
                ]
                if blocks:
                    managed = append_runtime_context(
                        managed, "\n\n".join(blocks), title=_runtime_header())
            except Exception as exc:  # noqa: BLE001
                try:
                    sse({"type": "error", "task_index": idx,
                         "message": f"上下文策略处理失败：{exc}"})
                except Exception:
                    pass
                return ""
            public = {k: v for k, v in info.items() if k != "runtime_blocks"}
            ctx_event = build_context_event(public)
            ctx_payload = {"type": "context", "task_index": idx, **public}
            if ctx_event:
                # 与落盘事件保持同一 key，只补子任务编号便于实时提示条标注来源
                ctx_payload["context_event"] = {**ctx_event, "task_index": idx}
            sse(ctx_payload)
            # 对话日志：上下文策略执行情况（按任务归属）
            llm_log.log_event(sse, "context", request_id=req_id,
                              task_index=idx, info=public)
            if ctx_event:
                # 挂在子任务自己的 assistant 消息 id 下（task_start 下发的
                # msg_id），而不是一个不存在的 assistant_id；回放时提示条会
                # 出现在该子任务的分栏列里，与实时显示位置一致。
                _persist_context_event(folder, task_msg_ids.get(idx), ctx_event,
                                       task_index=idx)
            local_stop = task_stops.get(idx) or stop_event
            parts: list[str] = []
            truncated = False
            # 对话日志：本任务实际发出的 messages（自动续写会追加，这里记首轮）
            task_started = time.monotonic()
            task_call = llm_log.log_event(
                sse, "llm_call", request_id=req_id, round=1, task_index=idx,
                model=model_label,
                params={"temperature": temperature, "max_tokens": max_tokens, "tools": []},
                messages=llm_log.safe_copy(managed))
            for attempt in range(TASK_MAX_CONTINUE + 1):
                gen = stream_llm(
                    managed,
                    config=config or None,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    stop_event=local_stop,
                    reasoning_budget=reasoning_budget,
                )
                finish_reason: str | None = None
                aborted = False
                try:
                    for chunk in gen:
                        if isinstance(chunk, dict) and chunk.get("type") == "delta":
                            parts.append(chunk.get("content", ""))
                            sse({"type": "delta", "task_index": idx,
                                 "content": chunk.get("content", "")})
                        elif isinstance(chunk, dict) and chunk.get("type") == "reasoning":
                            # 思考片段透传到分栏：handleTaskChunk 会累进该列的思考折叠块。
                            # 这条路径是单轮 stream_llm（无工具轮），固定第 1 轮即可。
                            sse({"type": "reasoning", "task_index": idx, "round": 1,
                                 "content": chunk.get("content", "")})
                        elif isinstance(chunk, dict) and chunk.get("type") == "usage":
                            sse({"type": "usage", "task_index": idx, "usage": chunk.get("usage")})
                        elif isinstance(chunk, dict) and chunk.get("type") == "finish":
                            finish_reason = chunk.get("reason")
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    try:
                        gen.close()
                    except Exception:
                        pass
                    llm_log.log_event(sse, "llm_response", request_id=req_id, round=1,
                                      task_index=idx, round_id=task_call.get("id") or "",
                                      duration_ms=(time.monotonic() - task_started) * 1000,
                                      content="".join(parts), error="客户端断开")
                    sse({"type": "task_done", "index": idx, "task_index": idx, "content": "".join(parts), "stopped": True})
                    return "".join(parts)
                except Exception as e:  # noqa: BLE001
                    try:
                        sse({"type": "error", "task_index": idx, "message": str(e)})
                    except Exception:
                        pass
                    llm_log.log_event(sse, "llm_response", request_id=req_id, round=1,
                                      task_index=idx, round_id=task_call.get("id") or "",
                                      duration_ms=(time.monotonic() - task_started) * 1000,
                                      content="".join(parts), error=str(e))
                    try:
                        gen.close()
                    except Exception:
                        pass
                    sse({"type": "task_done", "index": idx, "task_index": idx, "content": "".join(parts), "stopped": True})
                    return "".join(parts)
                # 自然结束 / 用户中断 → 收尾；达到上限且还有续写预算 → 续写一轮
                if finish_reason != "length" or local_stop.is_set() or attempt == TASK_MAX_CONTINUE:
                    truncated = (finish_reason == "length" and not local_stop.is_set())
                    break
                sse({"type": "task_continue", "task_index": idx, "round": attempt + 1})
                managed = managed + [
                    {"role": "assistant", "content": "".join(parts)},
                    {"role": "user", "content":
                        "上一条回答因长度上限被截断。请紧接上文剩余部分继续写完："
                        "不要重复已输出的任何内容，不要总结，不要解释，直接续写结尾；"
                        "若上文实际已完整则只输出一个空格。"},
                ]
            sse({"type": "task_done", "index": idx, "task_index": idx, "content": "".join(parts),
                 "stopped": bool(local_stop.is_set()), "truncated": truncated})
            # 对话日志：本任务的模型返回（续写只一轮 llm_call，内容为累计全文）
            llm_log.log_event(sse, "llm_response", request_id=req_id, round=1,
                              task_index=idx, round_id=task_call.get("id") or "",
                              duration_ms=(time.monotonic() - task_started) * 1000,
                              content="".join(parts),
                              finish_reason=finish_reason or "",
                              extra={"truncated": truncated})
            return "".join(parts)

        def run_task_label(idx: int, task: Any) -> tuple[str, str]:
            instruction = (task.get("instruction") if isinstance(task, dict) else str(task)) or ""
            title = (task.get("title") if isinstance(task, dict) else "") or instruction[:20]
            return instruction, title

        try:
            for g in ordered_groups:
                if stop_event.is_set():
                    break
                items = group_map[g]
                # 先批量发出本批次所有任务的“开始”事件：前端据此同时开出各自的回答块
                for (idx, task) in items:
                    instruction, title = run_task_label(idx, task)
                    sse({"type": "task_start", "index": idx, "task_index": idx, "total": total, "group": g,
                         "msg_id": task_msg_ids.get(idx) or str(uuid.uuid4()),
                         "user_msg_id": task_user_msg_ids.get(idx) or str(uuid.uuid4()),
                         "task": {"title": title, "instruction": instruction}})

                if len(items) == 1:
                    # 单任务批次：与旧逻辑一致，顺序执行
                    (idx, task) = items[0]
                    instruction, _ = run_task_label(idx, task)
                    content = run_one_task(idx, instruction)
                    if content:
                        accumulate = accumulate + [
                            {"role": "user", "content": instruction, "include_in_context": True},
                            {"role": "assistant", "content": content, "include_in_context": True},
                        ]
                else:
                    # 并行批次：同一 group 的多个任务同时开跑（各自独立上下文、互不依赖）。
                    # 每个任务持有专属停止信号，可单独中断其中某一条而不影响其余。
                    results: dict[int, str] = {}
                    rlock = threading.Lock()
                    threads = []
                    # 与 /api/cancel 的读侧共用 _active_lock，避免批次切换时
                    # cancel 读到被 clear 的空表或 set 到即将丢弃的旧 Event。
                    with _active_lock:
                        task_stops.clear()  # 仅登记“当前并行批次”的任务
                    for (idx, task) in items:
                        te = threading.Event()
                        with _active_lock:
                            task_stops[idx] = te
                        instruction, _ = run_task_label(idx, task)

                        def worker(i: int = idx, ins: str = instruction) -> None:  # noqa: E301
                            c = run_one_task(i, ins)
                            with rlock:
                                results[i] = c

                        t = threading.Thread(target=worker)
                        t.start()
                        threads.append(t)
                    for t in threads:
                        t.join()
                    # 按原始任务序号回填累积上下文（保持串行语义的可读顺序）
                    for (idx, task) in items:
                        c = results.get(idx, "")
                        instruction, _ = run_task_label(idx, task)
                        if c:
                            accumulate = accumulate + [
                                {"role": "user", "content": instruction, "include_in_context": True},
                                {"role": "assistant", "content": c, "include_in_context": True},
                            ]
            sse({"type": "done"})
        except Exception as overall:  # noqa: BLE001
            # 兜底：任何未预期异常（含客户端断开导致的写失败）都转成可读的错误事件，
            # 而不是让连接裸崩、前端只看到“出错”却没有原因。
            try:
                sse({"type": "error", "message": f"任务执行失败：{overall}"})
            except Exception:
                pass
        finally:
            # 任务执行的上下文由前端在 executeTasks 的 finally 统一持久化
            # （/api/context，merge=False 覆盖写，含分栏 _group 标记），
            # 此处不再重复落盘，避免并发覆盖/丢失分栏信息。
            # 对话日志：请求结束
            llm_log.log_event(sse, "agent_end", request_id=req_id,
                              reason="stopped" if stop_event.is_set() else "completed")
            with _active_lock:
                _active_requests.pop(req_id, None)
                _task_stop_registry.pop(req_id, None)

    # ---------- 对话（SSE） ----------
    def _handle_chat(self):
        payload = self._read_json()
        if "_parse_error" in payload:
            self._json_error(400, f"JSON 解析失败：{payload['_parse_error']}")
            return

        messages = payload.get("messages")
        if not isinstance(messages, list) or not messages:
            self._json_error(400, "messages 必须是非空列表")
            return

        # 本次用户需求（末条 user 消息）：传给 agent loop，
        # 用于 tasks_plan 回显与子任务上下文裁剪（子任务不看原始复合需求）
        request_prompt = ""
        for m in reversed(messages):
            if isinstance(m, dict) and m.get("role") == "user":
                # 多模态 content（list）抽纯文本，图片记 [图片]
                request_prompt = content_text(m.get("content"))
                break

        # 图片输入限制：单条 user 最多 4 张、单张 base64 不超过 8MB
        # （防止超大图打爆上下文预算 / 请求体；超限直接 400，不静默截断）
        for m in messages:
            if not (isinstance(m, dict) and m.get("role") == "user"):
                continue
            c = m.get("content")
            if not isinstance(c, list):
                continue
            imgs = [p for p in c if isinstance(p, dict)
                    and p.get("type") == "image_url"]
            if len(imgs) > 4:
                self._json_error(400, "单条消息最多附带 4 张图片")
                return
            for p in imgs:
                url = str((p.get("image_url") or {}).get("url") or "")
                if len(url) > 8 * 1024 * 1024:
                    self._json_error(400, "单张图片过大（base64 上限 8MB）")
                    return

        config: dict = {}
        if payload.get("model"):
            config["model_id"] = payload["model"]
        if payload.get("api_base"):
            config["api_base"] = payload["api_base"]
        if payload.get("api_key"):
            config["api_key"] = payload["api_key"]
        # 日志面板用的模型名（请求未指定时取服务端默认）
        model_label = config.get("model_id") or DEFAULT_CONFIG.get("model_id") or ""

        # 统一解析「工作空间 → 会话」：未指定项目 / 会话时用默认工作空间新建会话
        project_arg = payload.get("project")
        session_arg = payload.get("session")
        pmeta, folder, smeta = resolve_session(project_arg, session_arg)
        meta = pmeta
        cur_session = smeta
        project_prompt_extra = build_project_system_prompt(None, pmeta)

        # ---- 同会话对话互斥（前端已拦截，这里兜底多标签页 / 直接调 API）----
        # 必须在任何落盘之前判定：被拒绝的请求不能留下一条没有回复的 user 消息。
        # 登记本次请求，供 /api/cancel 触发中断
        req_id = self.headers.get("X-Request-Id") or str(uuid.uuid4())
        stop_event = threading.Event()
        # 本轮 assistant 消息 id 提前生成：引导消息 id 形如
        # <assistant_id>:steer:<seq>，compact_trace / merge_disk_trace 据此
        # 把引导挂进本轮协议组，保证磁盘与模型所见顺序一致。
        assistant_id = str(uuid.uuid4())
        steer_cfg = get_steering_config()
        steer_box = (steer_mod.SteeringMailbox(
            assistant_id,
            max_pending=steer_cfg.get("max_pending") or 8,
            max_chars=steer_cfg.get("max_chars") or 2000)
            if steer_cfg.get("enabled", True) else None)
        # 只在 agent 分支注册（普通 chat 没有轮边界，注入不了，明确 404 拒绝）。
        # Agent 任务拆分（run_tasks）执行时，单个请求内“正在跑”的并行子任务登记表：
        #   request_id -> {task_index -> threading.Event}
        # 前端可带 task_index 调 /api/cancel，只中断其中某一条子任务，
        # 其余并行子任务不受影响；不带 task_index 则中断整个请求。
        task_stops: dict[int, threading.Event] = {}
        session_key = os.path.normcase(os.path.abspath(folder))
        with _active_lock:
            _active_requests[req_id] = stop_event
            _task_stop_registry[req_id] = task_stops
            prev = _session_chat_active.get(session_key)
            prev_ev = _active_requests.get(prev["req_id"]) if prev else None
            # 旧请求已被用户停止 / 已收尾 / 超时 15 分钟 → 陈旧锁，允许立即接管，
            # 否则「点停止后马上重发」会被误挡 15 分钟。
            stale = (not prev or prev["req_id"] == req_id or prev_ev is None
                     or prev_ev.is_set()
                     or time.time() - float(prev.get("at") or 0) > 900)
            conflict = not stale
            if not conflict:
                _session_chat_active[session_key] = {
                    "req_id": req_id, "at": time.time()}
        if conflict:
            with _active_lock:
                _active_requests.pop(req_id, None)
                _task_stop_registry.pop(req_id, None)
            self._json_error(
                409, "该会话上一条对话仍在执行，请等待完成或点击该气泡的“停止”后再发送")
            return

        # ---- 用户消息即时落盘（不等工具执行完） ----
        # 旧行为只在 finally 写整批 full：bash 跑几分钟或流中途断开时，用户
        # 这条提问在磁盘上根本不存在，刷新页面就像没发过。这里在 SSE 响应
        # 之前先写盘，**只追加本轮新增的 user 消息**：绝不能整批 merge，
        # 因为前端带来的 system(id=sys) 与磁盘冻结的 L0 版本内容不同，
        # 按 id 覆盖会破坏缓存前缀。
        try:
            disk_ctx = load_context(folder)
            disk_msgs = (disk_ctx or {}).get("messages") or []
        except Exception:
            disk_msgs = []
        try:
            persist_incoming_user(folder, messages, disk_msgs)
        except Exception:
            pass

        # ---- 补回前端内存里缺失的工具轨迹 ----
        # 前端 messages 只含它自己渲染的 user/assistant，后端 finally 落盘的
        # assistant(tool_calls) / role=tool 它并不知道。同一页面连续对话时，
        # 下一轮请求会把这些轨迹丢掉（刷新页面才恢复），导致跨轮 stdout 不可见。
        # 这里以磁盘为准、按 assistant_id 精确补齐，不动其它消息与开关状态。
        try:
            if disk_msgs:
                messages = tool_hist.merge_disk_trace(messages, disk_msgs)
        except Exception:
            pass

        # 请求登记与会话独占已在上面完成（必须早于任何落盘）。

        # ---- 回合与连接解耦（2026-11-25）：生成循环移入 worker 线程 ----
        # 页面刷新 / 关闭浏览器不再中断回合：本连接只是第一个"观看者"，
        # 断开后回合继续跑并落盘；重开页面经 /api/chat/status +
        # /api/chat/stream 重连续看。唯一停止入口仍是 /api/cancel。
        turn: dict = {
            "req_id": req_id,
            "stop_event": stop_event,
            "assistant_id": assistant_id,
            "steer_box": steer_box,
            "task_stops": task_stops,
            "session_key": session_key,
            "cur_session": cur_session,
            "pmeta": pmeta,
            "meta": meta,
            "folder": folder,
            "smeta": smeta,
            "payload": payload,
            "messages": messages,
            "model_label": model_label,
            "config": config,
            "request_prompt": request_prompt,
            "project_prompt_extra": project_prompt_extra,
            "events": [],
            "ev_lock": threading.Lock(),
            "seq": [0],
            "done": False,
            "viewers": 0,
            "started_at": time.time(),
        }
        turn["ev_cond"] = threading.Condition(turn["ev_lock"])
        # 看门狗：在途回合最长 30 分钟，超时置位 stop_event（worker 在
        # 轮边界检查并收尾落盘），防止异常挂起永久占住会话锁。
        watchdog = threading.Timer(_TURN_MAX_SECONDS, stop_event.set)
        watchdog.daemon = True
        turn["watchdog"] = watchdog
        with _turn_lock:
            _active_turns[session_key] = turn
        watchdog.start()
        threading.Thread(target=self._run_turn, args=(turn,), daemon=True,
                         name=f"turn-{req_id[:8]}").start()
        # 本请求线程转为观看通道：实时跟随（刷新后由前端走 stream 端点）
        self._stream_turn(turn, 0)

    # ---------- 回合状态查询 / 重连续看 ----------
    def _handle_chat_status(self, parsed_path) -> None:
        """GET /api/chat/status?session=<sid>：该会话是否有在途回合。

        前端页面加载 / 切会话时调用：有在途回合就建气泡并带 from_seq
        重连 /api/chat/stream 回放已缓冲事件，实现"刷新后任务还在跑"。
        """
        qs = parse_qs(parsed_path.query or "")
        sid = (qs.get("session") or [""])[0]
        with _turn_lock:
            turns = list(_active_turns.values())
        for turn in turns:
            cs = turn.get("cur_session") or {}
            if cs.get("id") == sid and not turn.get("done"):
                with turn["ev_lock"]:
                    last_seq = turn["seq"][0]
                body = {"ok": True, "active": True,
                        "request_id": turn["req_id"],
                        "assistant_id": turn["assistant_id"],
                        "last_seq": last_seq,
                        "started_at": turn["started_at"]}
                # 挂起中的审批：approval_required 事件会被 from_seq 回放跳过，
                # 前端拿到这里补画授权框（飞书叫回 / 刷新 / 切会话场景）。
                try:
                    body["pending_approvals"] = perms.broker.pending_for(sid)
                except Exception:      # noqa: BLE001  查询失败不影响状态本身
                    body["pending_approvals"] = []
                self._json(200, body)
                return
        self._json(200, {"ok": True, "active": False})

    def _handle_chat_stream(self, parsed_path) -> None:
        """GET /api/chat/stream?request_id=<rid>&from_seq=<n>：重连续看。

        先回放 from_seq 之后的缓冲事件，再实时跟随到回合结束。连接断开
        只影响本观看者，不影响回合本身。
        """
        qs = parse_qs(parsed_path.query or "")
        rid = (qs.get("request_id") or [""])[0]
        try:
            from_seq = int((qs.get("from_seq") or ["0"])[0])
        except (TypeError, ValueError):
            from_seq = 0
        with _turn_lock:
            turn = next((t for t in _active_turns.values()
                         if t["req_id"] == rid), None)
        if turn is None or turn.get("done"):
            self._json_error(404, "回合不存在或已结束")
            return
        self._stream_turn(turn, from_seq)

    def _write_sse(self, obj: dict) -> None:
        self.wfile.write(
            f"data: {json.dumps(obj, ensure_ascii=False)}\n\n".encode("utf-8")
        )
        self.wfile.flush()

    def _stream_turn(self, turn: dict, from_seq: int) -> None:
        """SSE 订阅在途回合：回放 from_seq 之后的缓冲事件 + 实时跟随。

        原 /api/chat 请求连接（from_seq=0）与刷新后的重连（from_seq=
        已消费到的 seq）都走这里。回合结束（done 且缓冲消费完）后关闭
        连接；观看者断开只退出本方法，回合不受影响。
        """
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self.end_headers()
        turn["viewers"] = turn.get("viewers", 0) + 1
        try:
            self._stream_turn_body(turn, from_seq)
        finally:
            turn["viewers"] = max(0, turn.get("viewers", 1) - 1)

    def _stream_turn_body(self, turn: dict, from_seq: int) -> None:
        """_stream_turn 的实体：回放 + 实时跟随（观看者计数见外层）。"""
        events = turn["events"]
        ev_lock = turn["ev_lock"]
        ev_cond = turn["ev_cond"]
        last = from_seq
        while True:
            sent_any = False
            with ev_cond:
                # 等待新事件 / 回合结束（15s 上限：无事件时发心跳保活）
                if not turn.get("done"):
                    ev_cond.wait(timeout=15)
                fresh = [e for e in events if e.get("seq", 0) > last]
                drained = turn.get("done") and not fresh
            for e in fresh:
                self._write_sse(e)
                last = e.get("seq", last)
                sent_any = True
            if not sent_any:
                try:
                    self._write_sse({"type": "ping"})
                except (BrokenPipeError, ConnectionResetError,
                        ConnectionAbortedError, OSError):
                    return  # 观看者断开：只退订，回合继续
            if drained:
                return
    def _run_turn(self, turn: dict) -> None:
        """在途回合 worker：生成循环与 SSE 连接解耦（2026-11-25）。

        由 _handle_chat 在独立线程里调用。所有 SSE 事件写进
        turn["events"] 缓冲；请求连接（或重连的 stream 连接）只是观看者，
        断开不影响本循环。stop_event 只由 /api/cancel 与看门狗置位。
        """
        payload = turn["payload"]
        pmeta, folder, smeta = turn["pmeta"], turn["folder"], turn["smeta"]
        meta = turn["meta"]
        cur_session = turn["cur_session"]
        messages = turn["messages"]
        config = turn["config"]
        model_label = turn["model_label"]
        request_prompt = turn["request_prompt"]
        project_prompt_extra = turn["project_prompt_extra"]
        req_id = turn["req_id"]
        stop_event = turn["stop_event"]
        assistant_id = turn["assistant_id"]
        steer_box = turn["steer_box"]
        task_stops = turn["task_stops"]
        session_key = turn["session_key"]
        watchdog = turn["watchdog"]
        assistant_parts: list[str] = []
        agent_meta: dict = {}

        # ---- 回合事件缓冲：生成循环与 SSE 连接解耦（2026-11-25）----
        # 所有事件先写 turn["events"]（seq 单调递增）；连接只是"观看者"：
        # 原请求连接经 _stream_turn 实时跟随，刷新后前端走
        # /api/chat/stream?request_id=&from_seq= 重连续看。页面刷新 /
        # 关闭浏览器不再中断回合（唯一停止入口 /api/cancel）。
        events = turn["events"]
        ev_lock = turn["ev_lock"]
        seq_counter = turn["seq"]
        # 事件写锁：Agent 并行执行工具时多个工具线程同时写事件，必须串行
        # 化 append（streamer 回放/跟随读取也共用这把锁）。
        chat_sse_lock = ev_lock

        def _sse_put(obj: dict) -> None:
            """事件写入核心：调用方必须已持有 ev_lock。

            threading.Lock 不可重入——持锁期间再调用会取锁的包装（sse /
            sse_guarded 的旧写法 with chat_sse_lock: sse(obj)）会永久死锁，
            整个回合 + 该会话的 status/stream 端点全部挂起（2026-11-26 修复）。
            """
            ev = dict(obj)
            ev["seq"] = seq_counter[0]
            events.append(ev)
            if len(events) > _TURN_MAX_EVENTS:
                del events[: len(events) - _TURN_MAX_EVENTS]
            turn["ev_cond"].notify_all()

        def sse(obj: dict) -> None:
            with ev_lock:
                seq_counter[0] += 1
                _sse_put(obj)

        # 先告知前端当前（可能刚新建的）工作空间 / 项目 / 会话信息
        sse({
            "type": "workspace",
            "project": (pmeta.get("id") if pmeta else meta.get("id")),
            "project_name": (pmeta.get("name") if pmeta else meta.get("name")),
            "project_path": (pmeta.get("path") if pmeta else folder),
            "session": (cur_session.get("id") if cur_session else None),
            "session_name": (cur_session.get("name") if cur_session else None),
            "path": (pmeta.get("path") if pmeta else folder),
            "name": (cur_session.get("name") if cur_session else meta.get("name")),
        })

        # 本轮 assistant 消息的稳定 id：由后端生成并立即告知前端，
        # 前端渲染助手消息时复用同一 id——这样 agent-history.json 里按
        # 消息 id 关联的思考/工具痕迹，刷新后能与 context.json 里的消息对上。
        # （id 已在请求登记处提前生成，引导消息要用它做 id 前缀。）
        sse({"type": "assistant_id", "id": assistant_id})

        # 包装 sse：done 事件先落盘 + event_bus 广播（锁外，避免持锁做
        # 磁盘 IO）。事件本身只写缓冲、不再因连接断开抛异常——回合的
        # 生死与任何观看者的离开无关。

        # 编排黑板快照只走 SSE 旁路：按 assistant_id 落盘一份供刷新回放
        # （goal 来自 orch_start，快照来自 orch_done；纯展示，不回喂模型）。
        orch_goal_holder = {"goal": ""}

        def sse_guarded(obj: dict) -> None:
            _ev_type = obj.get("type")
            if _ev_type == "orch_start":
                orch_goal_holder["goal"] = str(obj.get("goal") or "")
            elif _ev_type == "orch_done":
                try:
                    save_agent_history(folder, assistant_id, {
                        "orchestration": {
                            "goal": orch_goal_holder["goal"],
                            "status": str(obj.get("status") or ""),
                            "waves": int(obj.get("waves") or 0),
                            "summary": str(obj.get("summary") or ""),
                            "bb_path": str(obj.get("bb_path") or ""),
                            "blackboard": obj.get("blackboard") or {},
                            "events": list(obj.get("events") or [])[-200:],
                        },
                    })
                except Exception:  # noqa: BLE001  回放数据落盘失败不阻断回合
                    pass
            if _ev_type == "done":
                # 结束状态落盘：truncated / finish_reason 以前只走 SSE 事件，
                # 刷新回放时 end_reason 仍是 completed，复盘查不出哪一轮被
                # max_tokens 截断、哪一轮只吐了半成品。写进 agent-history.json
                # 的 completion 段（纯展示旁路，绝不回喂模型）。
                # 放在 chat_sse_lock 之外，避免持 SSE 锁做磁盘 IO。
                save_agent_history(folder, assistant_id, {
                    "completion": {
                        "truncated": bool(obj.get("truncated")),
                        "unfinished": bool(obj.get("unfinished")),
                        "finish_reason": str(
                            obj.get("finish_reason")
                            or ("length" if obj.get("truncated") else "stop")),
                        "continue_rounds": int(obj.get("continue_rounds") or 0),
                    },
                })
                # 会话级总线：多浏览器 / 多设备实时收到「回合完成」
                try:
                    event_bus.publish(
                        str(cur_session.get("id") or ""),
                        {"type": "chat_done",
                         "session": cur_session.get("id"),
                         "session_name": cur_session.get("name") or "",
                         "assistant_id": assistant_id})
                    notify.notify_chat_done(
                        str(cur_session.get("name") or "未命名会话"),
                        "".join(assistant_parts),
                        session_url=_session_url(str(pmeta.get("path") if pmeta else folder),
                                                str(cur_session.get("id") or "")))
                except Exception:  # noqa: BLE001  推送旁路不影响主流程
                    pass
            with chat_sse_lock:
                seq_counter[0] += 1
                _sse_put(obj)

        # Agent 痕迹收集：思考文本 + 工具轨迹实时写入 agent-history.json
        reasoning_buf: list[str] = []
        tool_trace: list[dict] = []
        # 按轮分组的展示痕迹。rounds_buf 里 tools 存的是与 tool_trace 相同的
        # dict 引用：tool_result 回填 stdout / ok 时两处一起变，不用二次同步。
        # 它只进 agent-history.json（纯展示旁路），不进 context.json / 不回喂模型。
        rounds_buf: dict[int, dict] = {}

        def _round_of(obj: dict) -> int:
            try:
                return max(1, int(obj.get("round") or 1))
            except (TypeError, ValueError):
                return 1

        def _round_slot(r: int) -> dict:
            return rounds_buf.setdefault(
                r, {"round": r, "reasoning": "", "tools": []})

        def _rounds_snapshot() -> list[dict]:
            return [rounds_buf[k] for k in sorted(rounds_buf)]

        diff_trace: list[dict] = []   # 文件改动红绿 diff（刷新后按消息 id 回放）
        # run_tasks 拆分执行的子任务记录（子任务完成后由 agent_loop 追加）：
        # 最终把「用户指令 + 子任务回答」按同一批消息 id 落盘 context.json，
        # 与前端事后 persist 的内容按 id 合并去重，两边不会重复。
        split_records: list[dict] = []
        # 本轮真实工具轨迹：agent_loop 按发生顺序回填标准的
        # assistant(tool_calls) / role=tool 消息，finally 里紧凑化后写回存盘历史，
        # 让下一轮模型能看见真实 stdout（而不是只看见上一段文字结论）。
        loop_trace: list[dict] = []
        # 先用服务端默认兜底（早期异常路径的 finally 也要用），
        # 后面拿到前端 context_config 后再合并覆盖。
        tool_hist_cfg = tool_hist.effective_config(CONTEXT_CONFIG)
        end_reason_holder: list[str] = [""]  # 闭包内可变，避免 nonlocal
        end_logged: list[bool] = [False]     # agent_end 是否已记入对话日志（finally 兜底用）

        def record_tool(entry: dict) -> None:
            tool_trace.append(entry)
            save_agent_history(folder, assistant_id, {"tools": list(tool_trace)})

        def sse_agent(obj: dict) -> None:
            t = obj.get("type")
            if obj.get("task_index") is not None:
                # 子任务事件（run_tasks 拆分执行）：由 agent_loop.run_subtasks
                # 自行按子消息 id 落盘，父任务不记录——否则父消息的思考/工具
                # 痕迹会被子任务内容污染，刷新回放时重复展示。
                sse_guarded(obj)
                return
            if t in ("reasoning", "delta_retract"):
                # delta_retract 是流式工具轮被撤回进思考块的正文，与 reasoning
                # 同样属于本轮思考；两者都按轮号落进 rounds[r].reasoning，
                # 否则刷新回放时这段会凭空消失、且无法与对应工具卡片对上。
                text = obj.get("content") or ""
                r = _round_of(obj)
                _round_slot(r)["reasoning"] += text
                reasoning_buf.append(text)
                save_agent_history(folder, assistant_id, {
                    "reasoning_delta": text,   # 旧的单字段全量文本，兼容老前端
                    "rounds": _rounds_snapshot(),
                })
            elif t == "tool_call":
                call_id = obj.get("call_id") or ""
                # 占位：等 tool_result 到达时补全结果字段
                # command_type = 模型在 tool_call 里声明的命令类型（可能为空）；
                # 回放时与 tool_result 里的实际 env / command_type 对照，能看出
                # 这条是模型指定的还是服务端自动识别的。
                tc_args = obj.get("arguments")
                if not isinstance(tc_args, dict):
                    tc_args = {}
                # 与子任务共用构造函数：arguments / arguments_raw 必须真的落盘，
                # 否则历史占位符告诉模型「去 agent-history.json 读完整参数」
                # 是空头支票，模型被带偏后连查证都做不到。
                entry = tool_hist.tool_entry_from_event(obj)
                entry["declared_type"] = str(tc_args.get("command_type") or "")
                # run_code 的运行时 id（python / java…）：纯展示字段，
                # 回放时工具卡片标题直接显示它，不回喂模型。
                entry["runtime"] = str(tc_args.get("runtime") or "")
                # 归属轮次：前端按它把这张卡片放进对应轮的分组容器。
                entry["round"] = _round_of(obj)
                _round_slot(entry["round"])["tools"].append(entry)
                tool_trace.append(entry)
                save_agent_history(folder, assistant_id, {
                    "tools": list(tool_trace),
                    "rounds": _rounds_snapshot(),
                })
            elif t == "tool_result":
                call_id = obj.get("call_id") or ""
                try:
                    r = json.loads(obj.get("result") or "{}")
                except (TypeError, ValueError):
                    r = {}
                for item in reversed(tool_trace):
                    if item.get("call_id") == call_id:
                        item.update({
                            "ok": bool(obj.get("ok")),
                            "exit_code": r.get("exit_code"),
                            "stdout": r.get("stdout") or "",
                            "stderr": r.get("stderr") or "",
                            # 搜索 / 抓取类工具的失败原因在 error 里（stderr 为空），
                            # 不落盘的话刷新回放只剩「⚠️ 失败」四个字。
                            "error": r.get("error") or "",
                            "truncated": bool(r.get("truncated")),
                            "duration_ms": obj.get("duration_ms") or r.get("duration_ms") or 0,
                            # 本次实际执行环境 / 命令类型 / 失败改法：纯展示字段，
                            # 不回喂模型、不进 tools schema，回放时给人看。
                            "env": r.get("env") or "",
                            "command_type": r.get("command_type") or "",
                            "runtime": r.get("runtime") or item.get("runtime") or "",
                            "hint": r.get("hint") or "",
                        })
                        break
                save_agent_history(folder, assistant_id, {
                    "tools": list(tool_trace),
                    "rounds": _rounds_snapshot(),
                })
            elif t == "file_diff":
                # 独立的展示事件：只落痕迹供回放，不进 context.json / 不回喂模型
                # 每条 change 打上轮号，前端回放时按轮归位到对应思考块后面
                r = _round_of(obj)
                for ch in (obj.get("changes") or []):
                    ch["round"] = r
                    diff_trace.append(ch)
                save_agent_history(folder, assistant_id, {"diffs": list(diff_trace)})
            elif t == "agent_end":
                end_reason_holder[0] = obj.get("reason") or ""
                end_logged[0] = True
                # 对话日志：请求结束（面板据此把该请求标记为已完成/已停止）
                llm_log.log_event(sse_guarded, "agent_end", request_id=req_id,
                                  reason=end_reason_holder[0])
                save_agent_history(folder, assistant_id, {
                    "end_reason": end_reason_holder[0],
                    "reasoning": "".join(reasoning_buf),
                    "rounds": _rounds_snapshot(),
                })
            sse_guarded(obj)

        # ---- 分层上下文管线（L0 固定 system + 冻结 L3 / L1 append-only / L2 受控分叉）----
        # 优先使用前端在请求里带来的 context_config（配置面板实时调整），否则用服务端 CONTEXT_CONFIG。
        ctx_cfg = payload.get("context_config") or CONTEXT_CONFIG
        # 工具历史治理：服务端默认 + 前端面板覆盖（前端可能只传部分字段）
        tool_hist_cfg = tool_hist.effective_config(CONTEXT_CONFIG, ctx_cfg)
        # 发给模型前统一衰减旧工具结果（幂等：占位符逐 token 稳定）。
        # 前端收到 done 后会拿自己内存里的 messages 再 persist 一次，可能把
        # 磁盘上已衰减的旧结果覆盖回紧凑版，因此这里必须每轮都算一次 ——
        # 保证「真正发给模型」的形态不依赖磁盘当前存的是哪一种。
        if tool_hist_cfg["enabled"]:
            messages, _ = tool_hist.decay_old_tool_results(
                messages, cfg=tool_hist_cfg)

        # 当前工作空间根：技能目录与 settings.json 沙箱白名单共用，提前到此处算一次。
        ws_root = pmeta["path"] if pmeta else folder

        # ---- MCP / Skills：不主动灌进上下文（2026-11-15）----
        # 原则：每轮请求只放固定且必要的东西。MCP 工具一多，全量 schema 会吃掉
        # 上万 token；技能清单也随安装数量线性膨胀，还会让 system 前缀漂移。
        #   * 普通对话（use_tools=false）：不连 MCP、不扫技能目录；
        #   * Skills：清单不再进 system，模型用 load_skill（不传 name）按需取；
        #   * MCP：工具数 <= inline_limit 时仍可全量直挂，超过则只挂 1 个元工具；
        #   * 两者的使用指南都不再追加到 system，改由工具 description 承载。
        want_agent = bool(payload.get("use_tools"))
        # 前端「本会话启用」逐工具状态：旧实现只把 use_mcp / use_skills 传过来，
        # 内置工具的开关根本没到服务端，所以关掉某工具后模型照样拿得到它的
        # schema 并调用 —— 卡片上的开关只是个装饰。缺省（旧前端 / 新工具）视为开。
        raw_tool_states = payload.get("tool_states")
        tool_states = raw_tool_states if isinstance(raw_tool_states, dict) else {}

        def _session_on(name: str) -> bool:
            return tool_states.get(name, True) is not False

        skills_cfg = get_skills_config()
        skills_include_global = skills_cfg.get("include_global", True) is not False
        use_skills = payload.get("use_skills", True) is not False
        # 双保险：服务端 skills.enabled + 前端本会话 use_skills（旧前端不带 = 视为开）。
        skills_on = bool(skills_cfg.get("enabled") and use_skills and want_agent)
        skills_all = (skills_mod.list_skills(ws_root, skills_include_global)
                      if skills_on else [])
        skills_active = [e for e in skills_all if e["enabled"]]
        skills_ctx = None
        if skills_on and skills_active:
            skills_ctx = {"ws_root": ws_root,
                          "include_global": skills_include_global,
                          "max_chars": skills_cfg.get("max_content_chars") or 20000}

        # MCP 工具发现提前到这里：identity 与工具装配都要用，只连一次（进程内缓存）。
        # 双保险：服务端 mcp.enabled + 前端本会话 use_mcp；普通对话不启动外部进程。
        use_mcp = payload.get("use_mcp", True) is not False
        mcp_schemas = mcp_client.get_schemas() if (use_mcp and want_agent) else []

        # 上下文模式：auto（少工具全挂 / 多工具按需发现）、discover（恒挂 1 个元工具）、
        # inline（旧行为，永远全量）。判定集中在 mcp.resolve_context_mode，自测可覆盖。
        mcp_mode, mcp_inline, mcp_discovery = mcp_client.resolve_context_mode(
            get_mcp_config(), len(mcp_schemas))

        # 后端能力档案 + 计算身份：换 api_base 时 auto 策略据此选 L2，
        # identity 变化则意味着本轮前缀必然失效（便于从日志解释命中率骤降）。
        # 工具名顺序属于身份：内置工具按 _TOOL_ORDER，MCP 工具按其稳定排序追加在末尾。
        prof = _current_profile(config.get("api_base", ""), config.get("model_id", ""))
        active_tool_names = [name for name in _TOOL_ORDER
                             if (TOOLS_CONFIG.get(name) or {}).get("enabled")
                             and _session_on(name)]
        if skills_ctx:
            active_tool_names.append("load_skill")   # 固定追加在内置工具末尾
        if mcp_schemas:
            if mcp_inline:
                active_tool_names += [(s.get("function") or {}).get("name") or ""
                                     for s in mcp_schemas]
            else:
                # 按需发现：真正挂在 tools= 里的只有这一个固定 schema
                active_tool_names.append(mcp_client.DISCOVERY_TOOL_NAME)
        # 具体技能名不再参与身份：清单不进 system，安装 / 启停技能不再破坏前缀缓存。
        identity = compute_identity(
            model_id=model_label,
            api_base=config.get("api_base") or DEFAULT_CONFIG.get("api_base", ""),
            prompts=get_prompts_config(),
            tool_names=active_tool_names,
            disable_thinking=DEFAULT_CONFIG.get("disable_thinking", True),
        )

        # 摘要函数：无条件构造但只在真正发生分叉时才调用（auto 可能解析成 summary，
        # 所以不能再按 ctx_cfg.strategy 提前判断）。冻结后绝大多数轮次不会走到这里。
        sum_prompt = (ctx_cfg.get("summary") or {}).get("summary_prompt", "")
        model_cfg = config or None

        def summarize_fn(old_msgs):  # noqa: E301
            formatted = "\n".join(
                f"[{m.get('role', '?')}] {content_text(m.get('content'))}"
                for m in old_msgs
            )
            user_content = (sum_prompt or "请简洁总结下面的对话记录。") + "\n\n" + formatted
            # 对话日志：摘要压缩本身也是一次模型调用（round=0 表示辅助调用）
            sum_call = llm_log.log_event(
                sse_guarded, "llm_call", request_id=req_id, round=0,
                model=model_label, params={"note": "上下文摘要分叉（内部调用，生成后冻结）"},
                messages=[{"role": "user", "content": user_content}])
            # 内部辅助调用：512 预算禁不起 thinking，强制关闭（不跟随全局开关）
            text = call_llm(
                [{"role": "user", "content": user_content}],
                config=model_cfg,
                temperature=0.2,
                max_tokens=512,
                force_disable_thinking=True,
            )
            llm_log.log_event(sse_guarded, "llm_response", request_id=req_id,
                              round=0, round_id=sum_call.get("id") or "",
                              duration_ms=0, content=text or "",
                              finish_reason="stop",
                              extra={"note": "上下文摘要分叉（内部调用，生成后冻结）"})
            return text

        managed, ctx_info = apply_context_strategy(
            ensure_stable_system(messages),
            config=ctx_cfg,
            summarize_fn=summarize_fn,
            profile=prof,
            identity=identity,
            summary_state=load_summary_state(folder) if folder else {},
            save_summary_state=(lambda st: save_summary_state(folder, st)) if folder else None,
        )
        # runtime_blocks 是给 L3 用的内部文本，不下发前端；其余策略信息照常推送
        public_ctx = {k: v for k, v in ctx_info.items() if k != "runtime_blocks"}
        # 诊断：本轮真正生效的工具名（已按服务端总开关 + 本会话开关过滤），
        # 排查「开关不起作用」时可直接看这个值。
        public_ctx["tools_active"] = list(active_tool_names)
        # 诊断：本轮 MCP 实际注入了几个 schema（1 = 按需发现元工具）
        public_ctx["mcp_context"] = {
            "mode": mcp_mode, "tool_count": len(mcp_schemas),
            "injected": (len(mcp_schemas) if mcp_inline
                         else (1 if mcp_schemas else 0)),
            "discovery": mcp_discovery,
        }
        public_ctx["tool_history"] = {
            "enabled": tool_hist_cfg["enabled"],
            "max_result_chars": tool_hist_cfg["max_result_chars"],
            "keep_recent_rounds": tool_hist_cfg["keep_recent_rounds"],
            "history_rounds": len(tool_hist.tool_rounds(messages)),
        }
        # 压缩真发生时，实时提示条与落盘事件共用同一份数据：
        # SSE 旁路带 context_event（含发生时间/类型），agent-history.json 也存它，
        # 于是「对话框里看到的」和「以后回放看到的」逐字一致。
        ctx_event = build_context_event(public_ctx)
        ctx_payload = {"type": "context", **public_ctx}
        if ctx_event:
            ctx_payload["context_event"] = ctx_event
        sse_guarded(ctx_payload)
        llm_log.log_event(sse_guarded, "context", request_id=req_id, info=public_ctx)
        if ctx_event:
            # 挂在 assistant_id 下：前端回放按消息 id 取 trace 还原提示条
            _persist_context_event(folder, assistant_id, ctx_event)

        # ---- 执行：两种模式 ----
        # 1) Agent 模式：前端开关 use_tools 打开、且服务端 config.json 的
        #    tools.* 至少有一个启用（双保险，默认都关）时，走 ReAct
        #    工具调用循环（run_bash / run_tasks / websearch / webfetch …），系统提示词追加工具使用说明；
        # 2) 普通模式：直接流式对话（原逻辑）。
        # bash 的安全参数（超时 / 黑名单 / 白名单）一律以服务端配置为准，
        # 不接受前端覆盖，避免前端被注入后放宽约束。
        bash_cfg = dict(TOOLS_CONFIG.get("bash") or {})
        # schedule_task 的执行上下文：工作空间根 / 当前会话（缺省目标）/ 任务数上限
        bash_cfg["_schedule_ctx"] = {
            "ws_root": ws_root,
            "session": cur_session.get("id") or "",
            "session_name": cur_session.get("name") or "",
            "max_jobs": int((TOOLS_CONFIG.get("schedule_task") or {})
                            .get("max_jobs_per_workspace") or 20),
        }
        # ---- Claude Code 风格文件权限：工作空间根 + 子树自动可写 ----
        # 旧实现把 cwd（会话目录）当成唯一隐式根，工作空间根及子目录反而不可写；
        # 且把命令里的只读引用也算成写目标，导致整条命令被连坐拒绝。
        # 判定统一交给 app/permissions.py，这里只把三层配置合并成本轮生效快照。
        # 下划线前缀 = 内部字段，不写回 config.json，也不进 tools schema。
        ws_settings = load_workspace_settings(ws_root)
        perm_cfg = get_permissions_config()
        ws_extra: list[str] = []
        for key in ("additionalDirectories", "allowed_roots"):
            ws_extra += [str(r) for r in (ws_settings.get(key) or []) if r]
        # 全局旧字段 tools.bash.allowed_roots 继续兼容：现有 config.json 无需改动
        legacy_roots = [str(r) for r in (bash_cfg.get("allowed_roots") or []) if r]
        merged_extra: list[str] = []
        for r in ws_extra + legacy_roots:
            if r and r not in merged_extra:
                merged_extra.append(r)
        perm_cfg["additionalDirectories"] = perms.dedupe_roots(
            list(perm_cfg.get("additionalDirectories") or []) + merged_extra)
        bash_cfg["_workspace_root"] = ws_root
        bash_cfg["_permissions"] = perm_cfg

        approval_timeout = int(perm_cfg.get("approval_timeout_seconds") or 60)

        def _approval_cb(payload: dict) -> dict:
            """推 SSE 等用户决定；「永久允许」按 ask_reasons 分类持久化。

            旧实现只认 violations 里的 outside 路径，于是「含不透明命令 javac」、
            「访问内网地址」这类审批点「永久允许」什么也没存，下次照样弹。
            现在四类各自记住对应对象，并且**同时 mutate 本轮快照**：
            perm_cfg / bash_cfg 是请求开始时复制的，光写盘要等下一次 /api/chat
            才生效，同一轮里的后续工具调用仍会重复弹窗。
            """
            def _dirs_of(paths: list) -> list[str]:
                out: list[str] = []
                for t in paths:
                    p = str(t or "").strip()
                    if not p:
                        continue
                    d = p if os.path.isdir(p) else os.path.dirname(p)
                    if d and d not in out:
                        out.append(d)
                return out

            def _persist_always(p: dict) -> str:
                reasons = [str(x) for x in (p.get("ask_reasons") or [])]
                # 兼容老 payload（没有分类字段）：按越界写处理。
                if not reasons and any(v.get("kind") == "outside"
                                       for v in (p.get("violations") or [])):
                    reasons = ["outside"]
                remembered: list[str] = []

                # 1) 越界写目录 → 工作空间 settings.json
                if "outside" in reasons:
                    targets = [v.get("path") for v in (p.get("violations") or [])
                               if v.get("kind") == "outside" and v.get("path")]
                    roots, rejected = perms.sanitize_persist_roots(_dirs_of(targets))
                    if rejected:
                        remembered.append("已拦截可疑目录（未保存）：" + "、".join(rejected[:3]))
                    if roots:
                        cur = load_workspace_settings(ws_root)
                        saved = (list(cur.get("additionalDirectories") or [])
                                 + list(cur.get("allowed_roots") or []))
                        for r in roots:
                            if r not in saved:
                                saved.append(r)
                        try:
                            save_workspace_settings(
                                ws_root, {"additionalDirectories": saved})
                            label = "已永久允许目录"
                        except Exception:      # noqa: BLE001  写盘失败仍本轮生效
                            label = "本轮已放行目录（写盘失败，未永久保存）"
                        perm_cfg["additionalDirectories"] = perms.dedupe_roots(
                            list(perm_cfg.get("additionalDirectories") or []) + roots)
                        remembered.append(label + " " + "、".join(roots[:3]))

                # 2) 不透明命令 → permissions.opaqueCommands.exempt（按首词记忆）
                if "opaque" in reasons:
                    cmds = [str(x).strip() for x in (p.get("opaque_hits") or [])
                            if str(x).strip()]
                    if cmds:
                        cur_opq = dict(perm_cfg.get("opaqueCommands") or {})
                        exempt = list(cur_opq.get("exempt") or [])
                        for c in cmds:
                            if c not in exempt:
                                exempt.append(c)
                        ok, err = save_permissions_config(
                            {"opaqueCommands": {"exempt": exempt}})
                        cur_opq["exempt"] = exempt
                        perm_cfg["opaqueCommands"] = cur_opq
                        remembered.append(
                            ("已永久允许命令 " if ok else "本轮已放行命令（保存失败：" +
                             str(err) + "）") + "、".join(cmds))

                # 3) 网络目标 → tools.bash.network_allow_hosts
                if "network" in reasons:
                    hosts = [str(x).strip() for x in (p.get("network_hosts") or [])
                             if str(x).strip()]
                    if not hosts:
                        hosts = [str(v.get("path")) for v in (p.get("violations") or [])
                                 if v.get("kind") == "network" and v.get("path")]
                    if hosts:
                        cur_hosts = [str(x) for x in (bash_cfg.get("network_allow_hosts") or [])]
                        for h in hosts:
                            if h not in cur_hosts:
                                cur_hosts.append(h)
                        ok, err = save_tools_config(
                            {"bash": {"network_allow_hosts": cur_hosts}})
                        bash_cfg["network_allow_hosts"] = cur_hosts
                        remembered.append(
                            ("已永久允许主机 " if ok else "本轮已放行主机（保存失败：" +
                             str(err) + "）") + "、".join(hosts[:3]))

                # 4) 只读越界 → permissions.filesystem.readRoots
                if "read_outside" in reasons:
                    roots, rejected = perms.sanitize_persist_roots(
                        _dirs_of(list(p.get("out_of_scope_reads") or [])))
                    if rejected:
                        remembered.append("已拦截可疑目录（未保存）：" + "、".join(rejected[:3]))
                    if roots:
                        cur_fs = dict(perm_cfg.get("filesystem") or {})
                        rroots = list(cur_fs.get("readRoots") or [])
                        for r in roots:
                            if r not in rroots:
                                rroots.append(r)
                        ok, err = save_permissions_config(
                            {"filesystem": {"readRoots": rroots}})
                        cur_fs["readRoots"] = rroots
                        perm_cfg["filesystem"] = cur_fs
                        remembered.append(
                            ("已永久允许读取目录 " if ok else "本轮已放行读取（保存失败：" +
                             str(err) + "）") + "、".join(roots[:3]))

                return "；".join(remembered)

            # 飞书提醒把用户叫回来点审批；审批动作本身仍只能回会话页面做，
            # 超时按拒绝处理。
            # 旧实现只在「无前端观看者」时推，但手机熄屏恰恰相反：浏览器被
            # 系统挂起、SSE 连接半开仍算观看者，通知被屏蔽，用户看不到也点
            # 不了，审批被静默吞掉。现在：无观看者立即推（不重复推）；有
            # 观看者则等宽限（_APPROVAL_STALL_SECONDS），仍挂起就无条件补推
            # ——正在看页面的人会在宽限内点掉，不会被打扰。
            def _notify_stall() -> None:
                try:
                    sid = str((cur_session or {}).get("id") or "")
                    notify.notify_approval_required(
                        str((cur_session or {}).get("name") or "未命名会话"),
                        str(payload.get("command") or ""),
                        str(payload.get("reason") or ""),
                        session_url=_session_url(
                            str(pmeta.get("path") if pmeta else folder), sid),
                        timeout_seconds=approval_timeout)
                except Exception:  # noqa: BLE001  推送失败不影响审批等待
                    pass

            if not turn.get("viewers"):
                # 无观看者（浏览器关着/未打开）：立即推，不再重复推。
                _notify_stall()
                stall_after = 0
            else:
                # 有观看者但可能半开（手机熄屏/浏览器挂起）：宽限后补推。
                stall_after = _APPROVAL_STALL_SECONDS
            return perms.broker.request(
                payload, sse=sse_guarded, timeout=approval_timeout,
                on_allow_always=_persist_always,
                on_stall=_notify_stall,
                stall_after=stall_after,
                session_id=str((cur_session or {}).get("id") or ""))

        bash_cfg["_approval_cb"] = _approval_cb

        # 写边界只由 permissions.additionalDirectories 表达，allowed_roots 仍作
        # 旧字段兼容但不再被覆写成 diff 扫描根（一身二职容易配错）。
        # 红绿 diff 的扫描根走独立配置 tools.bash.diff_roots；未配置时
        # file_diff.resolve_roots 回落到旧 allowed_roots，保持向后兼容。
        diff_extra = [str(r) for r in (bash_cfg.get("diff_roots") or []) if r]
        bash_cfg["_diff_extra_roots"] = perms.dedupe_roots(diff_extra)
        # cwd=folder 是会话目录，用户真正改的文件多在工作空间根，两者都纳入。
        bash_cfg["_diff_roots"] = [ws_root, folder]
        rt_cfg = TOOLS_CONFIG.get("run_tasks") or {}
        ws_cfg = TOOLS_CONFIG.get("websearch") or {}
        wf_cfg = TOOLS_CONFIG.get("webfetch") or {}
        # 按服务端配置 + 固定顺序组装本轮可用工具（前端开关只决定是否走 agent 模式）
        # 内置三工具各产 1 个 schema；MCP 每台服务器可产 N 个，必须**展开追加**。
        # MCP 永远排在末尾，保证内置工具顺序不变（前缀缓存的计算身份）。
        schema_by_name = {
            "bash": bash_tool_schema,
            "code": code_tool_schema,
            "run_tasks": run_tasks_tool_schema,
            "orchestrate": orchestrate_tool_schema,
            "websearch": websearch_tool_schema,
            "webfetch": webfetch_tool_schema,
            "load_skill": skills_mod.load_skill_tool_schema,
            "search_history": search_history_tool_schema,
            "schedule_task": schedule_task_tool_schema,
            "memory": memory_tool_schema,
        }
        code_cfg = TOOLS_CONFIG.get("code") or {}
        orch_cfg = TOOLS_CONFIG.get("orchestrate") or {}
        cfg_by_name = {"bash": bash_cfg, "code": code_cfg,
                       "run_tasks": rt_cfg, "orchestrate": orch_cfg, "websearch": ws_cfg,
                       "webfetch": wf_cfg,
                       "load_skill": {"enabled": bool(skills_ctx)},
                       "search_history": TOOLS_CONFIG.get("search_history") or {},
                       "schedule_task": TOOLS_CONFIG.get("schedule_task") or {},
                       "memory": TOOLS_CONFIG.get("memory") or {}}
        # 有效挂载 = 服务端 config.json 总开关 && 前端本会话开关。
        # 两层都开才把 schema 交给模型；顺序仍严格按 _TOOL_ORDER，
        # 不因开关变化而重排（compute_identity 的计算身份需要稳定）。
        effective_tools = {
            name: bool(cfg_by_name[name].get("enabled")) and _session_on(name)
            for name in _TOOL_ORDER
        }
        # 执行侧二次校验用：模型若从历史里照抄已关闭的工具名，agent_loop
        # 会在真正分发前拦掉，而不是「schema 没挂但仍能执行」。
        bash_cfg["_tool_enabled"] = dict(effective_tools)
        agent_tools: list[dict] = [
            schema_by_name[name]() for name in _TOOL_ORDER
            if effective_tools[name]
        ]
        if mcp_schemas:
            # 工具多时只注入 1 个固定元工具，上下文不再随 MCP 接口数量增长
            agent_tools += (mcp_schemas if mcp_inline
                            else [mcp_client.discovery_tool_schema()])
        assistant_parts: list[str] = []
        agent_mode = bool(payload.get("use_tools") and agent_tools)
        # 双预算换算（思考 T + 正文 B → max_tokens=T+B / reasoning_budget=T；
        # 留空 = 不发送，模型自适应）。agent / 纯 chat 两条路径共用。
        chat_max_tokens, chat_reasoning_budget = _budget_from_payload(payload)

        # ---- L3 运行说明：冻结到 L0 system 末尾（位置固定，跨轮前缀逐位一致）----
        # 两个旧坑都要避开：① 追加进 system 且随 messages 一起落盘 → 下一轮又
        # 追加一次，system 每轮变长、前缀每轮全 miss；② 挂到最后一条 user 尾部 →
        # 下一轮该 user 变成历史时尾巴消失，相邻两轮在上一轮 user 中途分叉，同样
        # 每轮全 miss（会话 2026-11-08_15-53-43 实测每轮 0 命中）。
        # 现在只改浅拷贝、不写回存盘历史；内容不变时 system 逐 token 稳定，
        # 只有切工具开关 / 改挂载文件 / 新增排除声明才会损失一次命中。
        # ---- 环境段（先拼）----
        runtime_blocks = [str(b) for b in (ctx_info.get("runtime_blocks") or []) if b]
        if project_prompt_extra:
            runtime_blocks.append(str(project_prompt_extra).strip())
        # 执行环境清单：平台 + 已登记运行时（属于环境，提前到能力之前）
        if agent_mode and (effective_tools.get("bash") or effective_tools.get("code")):
            runtime_blocks.append(describe_shell_env(
                bash_path=bash_cfg.get("bash_path"),
                powershell_path=bash_cfg.get("powershell_path"),
                python_path=bash_cfg.get("python_path"),
                runtimes=code_cfg.get("runtimes"),
                config_path=active_config_path()))
        # 外部 CLI 注册表（cli.items 非空才生成文本；与 shell 环境同段、同缓存策略）
        if agent_mode and effective_tools.get("bash"):
            cli_cfg = get_cli_config()
            if cli_cfg.get("enabled"):
                cli_text = describe_cli_registry(
                    cli_cfg.get("items"), config_path=active_config_path())
                if cli_text:
                    runtime_blocks.append(cli_text)

        # ---- 能力段（后拼）----
        if agent_mode:
            prompts = get_prompts_config()
            # 只注入内置工具指南。MCP / Skills 一律不进 system：
            # MCP 的用法写在 mcp_tools 元工具（或各工具 schema）的 description 里，
            # Skills 清单改由 load_skill 不传 name 时按需返回 —— 这样 system 前缀
            # 既不随 MCP 工具数量膨胀，也不随技能安装 / 启停而漂移。
            guide_keys = {"bash": "bash_tool_prompt",
                          "code": "code_tool_prompt",
                          "run_tasks": "run_tasks_prompt",
                          "orchestrate": "orchestrate_prompt",
                          "websearch": "websearch_tool_prompt",
                          "webfetch": "webfetch_tool_prompt",
                          "schedule_task": "schedule_task_prompt",
                          "memory": "memory_tool_prompt"}
            guide = "".join(str(prompts.get(guide_keys[n]) or "")
                            for n in _TOOL_ORDER
                            if n in guide_keys and effective_tools[n])
            if guide.strip():
                runtime_blocks.append(guide.strip())
        if runtime_blocks:
            managed = append_runtime_context(
                managed, "\n\n".join(runtime_blocks), title=_runtime_header())

        # 对话日志：请求开始（面板按 request_id 分组；mode 决定渲染风格）
        llm_log.log_event(
            sse_guarded, "request", request_id=req_id,
            mode="agent" if agent_mode else "chat",
            model=model_label,
            temperature=payload.get("temperature"),
            max_tokens=chat_max_tokens,
            reasoning_budget=chat_reasoning_budget,
            tools=[(t.get("function") or {}).get("name") or "" for t in agent_tools] if agent_mode else [],
            prompt=request_prompt,
            cache_profile=cache_profile.for_api(prof), identity=identity,
            strategy=public_ctx.get("strategy"),
            strategy_reason=public_ctx.get("strategy_reason"))
        try:
            if agent_mode:
                if steer_box is not None:
                    _steer_registry.register(req_id, steer_box)
                # 动态信息已冻结在 L3（system 末尾），内容逐 token 稳定，不再二次注入
                agent_msgs = list(managed)
                agent_meta: dict = {}
                text = run_agent_loop(
                    agent_msgs,
                    config=config or None,
                    temperature=payload.get("temperature"),
                    max_tokens=chat_max_tokens,
                    reasoning_budget=chat_reasoning_budget,
                    stop_event=stop_event,
                    sse=sse_agent,
                    tools=agent_tools,
                    bash_cfg=bash_cfg,
                    skills_ctx=skills_ctx,   # load_skill 的工作空间/全局技能目录上下文
                    mcp_discovery=mcp_discovery,  # 子任务同样只挂 1 个 MCP 元工具
                    cwd=folder,  # 命令执行目录约束为当前工作空间
                    max_rounds=bash_cfg.get("max_rounds") or 8,
                    task_stops=task_stops,        # run_tasks 子任务停止信号登记表
                    request_prompt=request_prompt,  # 原始需求（回显 + 子任务上下文裁剪）
                    history_folder=folder,          # 子任务痕迹落盘目录
                    split_records=split_records,    # 子任务消息落盘记录
                    request_id=req_id,              # 随 tasks_plan 下发（单任务取消用）
                    # 回填"最终答案是否仍被 max_tokens 截断 / 自动续写几轮"：
                    # done 事件带 truncated（前端主气泡给可见提示；agent_end 事件也带）
                    result_meta=agent_meta,
                    trace_out=loop_trace,   # 本轮工具轨迹 → 写回存盘历史
                    steering=steer_box,     # 回合内引导：轮边界 append 到 work 末尾
                )
                if text:
                    assistant_parts.append(text)
                sse_guarded({"type": "done",
                             "truncated": bool(agent_meta.get("truncated")),
                             "unfinished": bool(agent_meta.get("unfinished")),
                             "finish_reason": str(agent_meta.get("finish_reason") or ""),
                             "continue_rounds": int(agent_meta.get("continue_rounds") or 0)})
            else:
                # 对话日志：普通流式对话同样记录"实际发出的 messages"
                chat_started = time.monotonic()
                chat_call = llm_log.log_event(
                    sse_guarded, "llm_call", request_id=req_id, round=1,
                    model=model_label,
                    params={"temperature": payload.get("temperature"),
                            "max_tokens": chat_max_tokens, "tools": [],
                            "reasoning_budget": chat_reasoning_budget},
                    # 记录「真正发出去」的形态：出口 sanitize 会剥离内部字段并
                    # 合并相邻同角色，日志与实际请求保持一致，便于排查前缀漂移
                    messages=llm_log.safe_copy(sanitize_messages(managed)))
                gen = stream_llm(
                    managed,
                    config=config or None,
                    temperature=payload.get("temperature"),
                    max_tokens=chat_max_tokens,
                    stop_event=stop_event,
                    reasoning_budget=chat_reasoning_budget,
                )
                finish_reason: str | None = None
                chat_cache = None
                try:
                    for chunk in gen:
                        if isinstance(chunk, dict) and chunk.get("type") == "delta":
                            assistant_parts.append(chunk.get("content", ""))
                        elif isinstance(chunk, dict) and chunk.get("type") == "finish":
                            # 结束原因透传：length = 达到 max_tokens 上限、回答被截断
                            finish_reason = chunk.get("reason")
                        elif isinstance(chunk, dict) and chunk.get("type") == "usage":
                            # 收集本轮 KV 前缀缓存命中统计，随日志面板展示
                            chat_cache = (chunk.get("usage") or {}).get("cache") or chat_cache
                        sse_guarded(chunk)
                        if stop_event.is_set():
                            # 用户停止 / 看门狗超时：显式关流，触发
                            # stream_llm 的 finally 关闭底层 OpenAI 流。
                            try:
                                gen.close()
                            except Exception:
                                pass
                            break
                    # 截断时在 done 事件带标记，前端据此提示用户“回复不完整，可发送继续续写”
                    if stop_event.is_set():
                        llm_log.log_event(sse_guarded, "llm_response", request_id=req_id,
                                          round=1, round_id=chat_call.get("id") or "",
                                          duration_ms=(time.monotonic() - chat_started) * 1000,
                                          content="".join(assistant_parts),
                                          error="客户端断开")
                    else:
                        sse_guarded({
                            "type": "done",
                            "truncated": finish_reason == "length",
                            "finish_reason": finish_reason or "",
                            # stream_llm 的「只有思考」兜底会推短占位，同样算半成品
                            "unfinished": ("".join(assistant_parts).strip()
                                           == UNFINISHED_ANSWER_PLACEHOLDER),
                        })
                        llm_log.log_event(sse_guarded, "llm_response", request_id=req_id,
                                          round=1, round_id=chat_call.get("id") or "",
                                          duration_ms=(time.monotonic() - chat_started) * 1000,
                                          content="".join(assistant_parts),
                                          finish_reason=finish_reason or "",
                                          cache=chat_cache)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    # 客户端主动断开（前端点“停止”/刷新页面）：显式关闭生成器，
                    # 触发 stream_llm 的 finally 关闭底层 OpenAI 流，真正停止模型生成
                    try:
                        gen.close()
                    except Exception:
                        pass
                    llm_log.log_event(sse_guarded, "llm_response", request_id=req_id,
                                      round=1, round_id=chat_call.get("id") or "",
                                      duration_ms=(time.monotonic() - chat_started) * 1000,
                                      content="".join(assistant_parts),
                                      error="客户端断开")
                except Exception as e:  # noqa: BLE001
                    try:
                        sse_guarded({"type": "error", "message": str(e)})
                    except Exception:
                        # 写错误事件时连接也已断开，忽略
                        pass
                    llm_log.log_event(sse_guarded, "llm_response", request_id=req_id,
                                      round=1, round_id=chat_call.get("id") or "",
                                      duration_ms=(time.monotonic() - chat_started) * 1000,
                                      content="".join(assistant_parts), error=str(e))
                    try:
                        gen.close()
                    except Exception:
                        pass
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            # Agent 模式下客户端断开：直接吞掉（连接已不在，写什么都会失败）
            pass
        except Exception as e:  # noqa: BLE001
            try:
                sse_guarded({"type": "error", "message": str(e)})
            except Exception:
                pass
        finally:
            # 把本轮完整上下文（含本次 assistant 回复，可能被打断为片段）写回工作空间。
            # assistant 消息带后端生成的 id——与 agent-history.json 的键一致，
            # 前端渲染/刷新回放都靠这个 id 关联思考与工具痕迹。
            at = "".join(assistant_parts)
            full = list(messages)
            # run_tasks 拆分执行的子任务消息（并行批次结束顺序不固定，按
            # (group, index) 排序，保持「原始需求 → 各子任务 Q&A → 综合回答」
            # 的可读顺序）。id 与前端渲染/持久化用的同一批（task_start 下发的
            # msg_id/user_msg_id），前端随后 persist 时按 id 合并，不会重复。
            for rec in sorted(split_records,
                              key=lambda r: (r.get("group", 1), r.get("index", 0))):
                full.append({
                    "id": rec["user_msg_id"], "role": "user",
                    "content": rec.get("instruction") or "",
                    "include_in_context": True,
                    "_group": rec.get("group", 1),
                })
                full.append({
                    "id": rec["msg_id"], "role": "assistant",
                    "content": rec.get("content")
                    or "（该子任务未产生内容，可能已被停止）",
                    "include_in_context": True,
                    "_group": rec.get("group", 1),
                    "_title": rec.get("title") or "",
                })
            # 本轮真实工具轨迹：标准 assistant(tool_calls) / role=tool 消息，
            # 紧凑化后带稳定 id 落盘。下一轮模型就能引用本轮 stdout，而不是
            # 只看见上一段（可能编造的）文字结论。子任务循环不导出轨迹。
            # 绝对路径统一成正斜杠：写进 JSON 不产生反斜杠转义，模型可直接
            # 复制 _history.file 去 run_bash 读取完整 stdout。
            history_file = os.path.join(folder, "agent-history.json").replace("\\", "/")
            trace_msgs = (tool_hist.compact_trace(
                loop_trace, assistant_id=assistant_id, cfg=tool_hist_cfg,
                history_file=history_file)
                if tool_hist_cfg["enabled"] else [])
            full.extend(trace_msgs)
            # 回合内引导落盘兜底：正常路径已由 compact_trace 按发生顺序写进
            # trace_msgs；tool_history.enabled=false 或异常路径时这里补齐，
            # 保证「模型看见的 == 磁盘里的」。同 id 在 _merge_messages 幂等去重。
            # 只落"已注入"的，排队未生效的一律不写盘，避免制造前缀分叉。
            if steer_box is not None and steer_box.applied:
                present_ids = {str(m.get("id") or "") for m in full
                               if isinstance(m, dict)}
                for rec in steer_box.applied:
                    if str(rec.get("id") or "") not in present_ids:
                        full.append(dict(rec))
            if at or tool_trace or reasoning_buf or trace_msgs:
                # 有痕迹但无正文（如超轮收尾失败 / 被中断）时，也要落一条
                # 带 id 的 assistant 消息，否则痕迹将失去关联目标
                final_msg = {
                    "id": assistant_id,
                    "role": "assistant",
                    "content": at or "（本轮未产生最终回复，详见思考与工具执行记录）",
                    "include_in_context": True,
                }
                # 顺序修正提示：前端可能先于本 finally 把最终 assistant 写盘，
                # merge 会把新 id 的轨迹追加到它后面，导致 tool_calls / tool
                # 配对错位。声明「最终答案排在本轮最后一条轨迹之后」即可纠正，
                # 且不影响并发 merge 的去重语义（该字段不落盘）。
                if trace_msgs:
                    final_msg["_insert_after"] = trace_msgs[-1]["id"]
                full.append(final_msg)
            # 落盘前的衰减窗口比入口多 1 轮：此时 full 里已追加了本轮轨迹，
            # 保持「落盘形态 == 本轮发给模型的历史形态」，不制造额外分叉。
            if tool_hist_cfg["enabled"] and tool_hist_cfg["keep_recent_rounds"] > 0:
                disk_cfg = dict(tool_hist_cfg)
                disk_cfg["keep_recent_rounds"] = tool_hist_cfg["keep_recent_rounds"] + 1
                full, _ = tool_hist.decay_old_tool_results(full, cfg=disk_cfg)
            try:
                save_context(folder, full)
            except Exception:
                pass
            # 痕迹兜底：循环未正常结束（异常路径）时也写入已收集的部分
            if tool_trace or reasoning_buf:
                save_agent_history(folder, assistant_id, {
                    "reasoning": "".join(reasoning_buf),
                    "tools": tool_trace,
                    "rounds": _rounds_snapshot(),
                    "end_reason": end_reason_holder[0] or "stopped",
                })
            if not end_logged[0]:
                # agent 循环未发 agent_end（异常路径）：补一条结束日志，
                # 避免面板里该请求永远显示"执行中"
                llm_log.log_event(sse_guarded, "agent_end", request_id=req_id,
                                  reason="completed")
            _steer_registry.unregister(req_id)
            with _active_lock:
                _active_requests.pop(req_id, None)
                _task_stop_registry.pop(req_id, None)
                # 只释放自己持有的那把锁：被后来者接管时不要误删新请求的登记
                if _session_chat_active.get(session_key, {}).get("req_id") == req_id:
                    _session_chat_active.pop(session_key, None)
            # 回合收尾：注销注册表并唤醒所有 streamer（缓冲已写完，它们
            # 消费完剩余事件后自行退出）。放在落盘之后，保证前端收到
            # done 时磁盘上已是完整内容。
            watchdog.cancel()
            with _turn_lock:
                if _active_turns.get(session_key) is turn:
                    _active_turns.pop(session_key, None)
            turn["done"] = True
            with turn["ev_cond"]:
                turn["ev_cond"].notify_all()

    # ---------- 终止某条正在执行的 bash ----------
    def _handle_bash_stop(self):
        payload = self._read_json()
        call_id = (payload.get("call_id") if isinstance(payload, dict) else None) or ""
        if not call_id:
            self._json_error(400, "call_id 必填")
            return
        ok = kill_bash(call_id)
        self._json(200, {"ok": ok, "call_id": call_id})

    # ---------- 优雅重启 ----------
    def _handle_restart(self):
        """POST /api/restart {force?: bool, wait_seconds?: int}

        拉起隐藏窗口的 restart_watchdog.py（继承 CHAT_HOST/PORT/TOKEN），
        默认等在途回合结束后再退出（最多 wait_seconds，默认 30s）；
        force=true 立即中断在途回合。返回 202 {ok, restarting, active_requests}。
        """
        payload = self._read_json()
        force = bool(payload.get("force"))
        try:
            wait_seconds = int(payload.get("wait_seconds", 30))
        except (TypeError, ValueError):
            wait_seconds = 30

        # 幂等闸门：同一时刻只允许一次重启。重复请求（用户连点 / agent
        # 叠加 / 桌面脚本重试）返回 409，绝不再拉第二个 watchdog——
        # 并发 watchdog 会在端口释放瞬间同时 spawn 多个 main.py，Windows
        # 的 SO_REUSEADDR 允许它们一起 LISTEN，请求随机落到旧实例。
        generation = restart_rc.new_instance_id()[:8]
        got_lock, info = restart_rc.acquire_restart_lock({
            "op": "restart", "generation": generation,
            "old_pid": os.getpid(), "old_instance": INSTANCE_ID,
            "force": force, "wait_seconds": wait_seconds,
        }, PORT)
        if not got_lock:
            self._json(409, {
                "ok": False, "restarting": True,
                "reason": "已有重启进行中，重复请求已忽略",
                "generation": info.get("generation"),
                "state": restart_rc.read_state(PORT),
            })
            return
        restart_rc.write_state("requested", PORT,
                               generation=generation, old_pid=os.getpid(),
                               old_instance=INSTANCE_ID)

        base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        env = dict(os.environ)
        env.setdefault("CHAT_HOST", HOST)
        env["CHAT_PORT"] = str(PORT)
        if CHAT_TOKEN:
            env["CHAT_TOKEN"] = CHAT_TOKEN
        flags = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW
        gen_log = os.path.join(restart_rc.LOG_DIR,
                               "restart_watchdog_%s.log" % generation)
        try:
            with open(gen_log, "a", encoding="utf-8") as lf:
                subprocess.Popen(
                    [sys.executable or "python",
                     os.path.join(base_dir, "restart_watchdog.py"),
                     "--old-pid", str(os.getpid()),
                     "--old-instance", INSTANCE_ID,
                     "--generation", generation,
                     "--port", str(PORT),
                     "--wait-seconds", str(wait_seconds)],
                    cwd=base_dir, env=env,
                    stdout=lf, stderr=subprocess.STDOUT,
                    creationflags=flags)
        except OSError as e:
            restart_rc.release_restart_lock(PORT)
            restart_rc.write_state("failed", PORT, generation=generation,
                                   error="拉起 watchdog 失败：%s" % e)
            self._json_error(500, f"拉起 watchdog 失败：{e}")
            return
        _restart_pending.set()
        active = 0
        with _active_lock:
            active = len(_active_requests)
            if force:
                for ev in _active_requests.values():
                    ev.set()

        def _wait_and_exit():
            restart_rc.write_state("waiting_turns", PORT,
                                   generation=generation, active_requests=active)
            # 等在途回合清空后置位退出标志。2026-11-28 修复：旧实现只在
            # wait_seconds 超时后置位，进程随即退出——daemon 回合线程被直接
            # 杀掉，_run_turn 的 finally（save_context 落盘）永远没机会跑，
            # 表现为"重启不落盘"。现在超时后先对每个在途回合置位 stop_event
            # 并杀掉其挂起的 bash，让 worker 走正常停止路径（finally 照常
            # 落盘、并从 _active_requests 注销自己）；再给 grace 秒收尾，
            # 仍不空则放弃等待强制退出（最坏丢最后几秒增量）。
            deadline = time.time() + max(1, min(wait_seconds, 300))
            while time.time() < deadline:
                with _active_lock:
                    if not _active_requests:
                        break
                time.sleep(0.2)
            with _active_lock:
                stuck = dict(_active_requests)
            if stuck:
                for _rid, _ev in stuck.items():
                    _ev.set()
                    try:
                        kill_bash_by_request(_rid)
                    except Exception:
                        pass
                grace = time.time() + 15
                while time.time() < grace:
                    with _active_lock:
                        if not _active_requests:
                            break
                    time.sleep(0.2)
            restart_rc.write_state("exiting", PORT, generation=generation)
            _restart_exit.set()

        threading.Thread(target=_wait_and_exit, daemon=True,
                         name="restart-waiter").start()
        self._json(202, {"ok": True, "restarting": True,
                         "active_requests": active,
                         "wait_seconds": wait_seconds,
                         "generation": generation})

    # ---------- 中断当前生成 ----------
    def _handle_cancel(self):
        payload = self._read_json()
        req_id = (payload.get("request_id") if isinstance(payload, dict) else None) \
            or self.headers.get("X-Request-Id")
        if not req_id:
            self._json(200, {"ok": True})
            return
        # task_index 存在 → 只中断该并行批次里的某一条任务；否则中断整个请求
        task_index = payload.get("task_index") if isinstance(payload, dict) else None
        with _active_lock:
            if task_index is not None:
                reg = _task_stop_registry.get(req_id)
                if reg and task_index in reg:
                    reg[task_index].set()  # 仅中断这一条并行任务，其余继续
                    # 连带杀掉该子任务内正在跑的 bash（如常驻服务）——子任务的
                    # run_bash 轮询只检查 is_bash_killed(call_id)，不读 stop 信号，
                    # 不主动杀的话服务会一直占着端口。按 req_id+task_index 精确杀，
                    # 不影响同请求下其余并行子任务。
                    kill_bash_by_task(req_id, int(task_index))
                    self._json(200, {"ok": True, "task_index": task_index})
                    return
            ev = _active_requests.get(req_id)
            if ev is not None:
                ev.set()  # 通知生成循环立即中断
                # 同时打断该请求内所有正在跑的并行任务
                reg = _task_stop_registry.get(req_id)
                if reg:
                    for e in reg.values():
                        e.set()
                # 连带杀掉该请求内挂起的 bash 进程（如常驻服务），避免“只能等
                # agent 自己关、且关了执行中计时还在走”的问题
                kill_bash_by_request(req_id)
        self._json(200, {"ok": True})

    # ---------- 项目 / 会话：列表/详情 ----------
    def _handle_project_get(self, parsed_path):
        qs = parse_qs(parsed_path.query or "")
        path = (qs.get("path") or [None])[0]
        if not path:
            self._json_error(400, "path 必填")
            return
        meta = get_project(path)
        if meta is None:
            self._json_error(404, "工作空间不存在")
            return
        self._json(200, {"ok": True, "project": meta})

    def _handle_sessions_list(self, parsed_path):
        qs = parse_qs(parsed_path.query or "")
        path = (qs.get("project") or [None])[0]
        if not path:
            self._json_error(400, "project 必填")
            return
        self._json(200, {"ok": True, "sessions": list_sessions(path)})

    def _handle_session_get(self, parsed_path):
        qs = parse_qs(parsed_path.query or "")
        path = (qs.get("project") or [None])[0]
        sid = (qs.get("id") or [None])[0]
        if not path or not sid:
            self._json_error(400, "project 与 id 必填")
            return
        obj = get_session(path, sid)
        if obj is None:
            self._json_error(404, "会话不存在")
            return
        self._json(200, {"ok": True, "session": obj})

    # ---------- 项目 / 会话：创建/更新/删除 ----------
    def _handle_project_create(self):
        """创建 / 打开工作空间。

        body:
          root 为空       -> 默认工作空间 ~/.dsone（容器即它本身）；
          root 为文件夹   -> 以该文件夹作为工作空间（不存在则创建，并在其内建 .dsone/）。
        """
        payload = self._read_json()
        if "_parse_error" in payload:
            self._json_error(400, f"JSON 解析失败：{payload['_parse_error']}")
            return
        root = payload.get("root")
        if root is not None and (not isinstance(root, str) or not root.strip()):
            self._json_error(400, "root 必须是非空的文件夹路径")
            return
        try:
            meta = create_project(payload.get("name"), root=root)
        except (OSError, ValueError) as e:      # noqa: BLE001  路径非法 / 无权限 / 与默认冲突
            self._json_error(400, f"工作空间路径不可用：{e}")
            return
        self._json(200, meta)

    def _handle_project_update(self):
        payload = self._read_json()
        if "_parse_error" in payload:
            self._json_error(400, f"JSON 解析失败：{payload['_parse_error']}")
            return
        path = payload.get("path")
        if not path:
            self._json_error(400, "path 必填")
            return
        meta = update_project(path,
                              name=payload.get("name"),
                              system_prompt=payload.get("system_prompt"),
                              files=payload.get("files"))
        if meta is None:
            self._json_error(404, "工作空间不存在")
            return
        self._json(200, {"ok": True, "project": meta})

    def _handle_project_delete(self):
        payload = self._read_json()
        if "_parse_error" in payload:
            self._json_error(400, f"JSON 解析失败：{payload['_parse_error']}")
            return
        path = payload.get("path")
        if not path:
            self._json_error(400, "path 必填")
            return
        ok = delete_project(path)
        self._json(200, {"ok": ok})

    def _handle_session_create(self):
        payload = self._read_json()
        if "_parse_error" in payload:
            self._json_error(400, f"JSON 解析失败：{payload['_parse_error']}")
            return
        path = payload.get("project")
        if not path:
            self._json_error(400, "project 必填")
            return
        self._json(200, create_session(path, payload.get("name")))

    def _handle_session_rename(self):
        payload = self._read_json()
        if "_parse_error" in payload:
            self._json_error(400, f"JSON 解析失败：{payload['_parse_error']}")
            return
        path = payload.get("project")
        sid = payload.get("id")
        name = payload.get("name")
        if not path or not sid or name is None:
            self._json_error(400, "project / id / name 必填")
            return
        ok = rename_session(path, sid, name)
        self._json(200, {"ok": ok})

    def _handle_session_delete(self):
        payload = self._read_json()
        if "_parse_error" in payload:
            self._json_error(400, f"JSON 解析失败：{payload['_parse_error']}")
            return
        path = payload.get("project")
        sid = payload.get("id")
        if not path or not sid:
            self._json_error(400, "project / id 必填")
            return
        ok = delete_session(path, sid)
        self._json(200, {"ok": ok})

    def _handle_reveal(self):
        """在系统文件管理器中打开工作空间 / 会话文件夹（纯本地动作，不读写文件内容）。"""
        payload = self._read_json()
        if "_parse_error" in payload:
            self._json_error(400, f"JSON 解析失败：{payload['_parse_error']}")
            return
        project = payload.get("project")
        sid = payload.get("session")
        if not project:
            self._json_error(400, "project 必填")
            return
        try:
            folder = reveal_path(project, sid)
        except ValueError as e:
            self._json_error(400, str(e))
            return
        if folder is None:
            self._json_error(404, "工作空间或会话不存在")
            return
        self._json(200, {"ok": True, "path": folder})

    def _handle_session_archive(self):
        """归档会话：标记 archived / archived_at，并写一份本地抽取式摘要。

        文件原样保留（context.json / agent-history.json 都不动），会话只是从
        常规列表隐藏；摘要同时作为 search_history 的可检索字段。
        摘要由 build_archive_summary 纯本地生成，**不额外调用大模型** ——
        长会话上下文动辄几十万字符，为 200 字摘要再跑一次推理不划算。
        """
        payload = self._read_json()
        if "_parse_error" in payload:
            self._json_error(400, f"JSON 解析失败：{payload['_parse_error']}")
            return
        path = payload.get("project")
        sid = payload.get("id")
        if not path or not sid:
            self._json_error(400, "project / id 必填")
            return
        sess = get_session(path, sid)
        if sess is None:
            self._json_error(404, "会话不存在")
            return
        summary = build_archive_summary(sess)
        ok = archive_session(path, sid, summary=summary or None)
        self._json(200, {"ok": ok, "summary": summary})

    def _handle_session_unarchive(self):
        """取消归档：清除标记、恢复显示，保留原 summary 供历史检索。"""
        payload = self._read_json()
        if "_parse_error" in payload:
            self._json_error(400, f"JSON 解析失败：{payload['_parse_error']}")
            return
        path = payload.get("project")
        sid = payload.get("id")
        if not path or not sid:
            self._json_error(400, "project / id 必填")
            return
        ok = unarchive_session(path, sid)
        self._json(200, {"ok": ok})

    # 静默日志
    def log_message(self, *args):  # noqa: D401, ANN001, ARG002
        pass


def _session_url(ws: str, session_id: str) -> str:
    """飞书「打开会话」按钮的直达链接：base_url/?ws=<工作空间>&sid=<会话id>。
    前端 initApp 解析这两个 query 参数自动选中对应会话。"""
    base = str(NOTIFY_CONFIG.get("base_url") or "").rstrip("/")
    if not base or not session_id:
        return ""
    from urllib.parse import quote
    return (f"{base}/?ws={quote(ws, safe='/:')}"
            f"&sid={quote(session_id, safe='')}")


def run_job(ws_root: str, job: dict) -> dict:
    """定时任务执行器（scheduler._fire 在后台线程调用）。

    装配链与 /api/chat 的 agent 分支逐字对齐（L0/L1/L2/L3 管线、工具装配、
    权限快照、痕迹落盘），差异只有三处，全部是「无人值守」语义：
      * 不注入 _approval_cb —— ask 级权限判定自动按拒绝处理，绝不挂起等人；
      * summarize_fn=None —— 不为摘要额外烧模型调用，复用已冻结摘要或全量跑；
      * 无 SSE / steering / 审批 / 前端会话开关 —— 工具开关只认服务端 config。
    结果落盘走 save_context(merge=True)（按 id 去重），与手动对话并发安全。
    异常向上抛，由 scheduler._fire 记入 job.last_error。
    """
    job_id = str(job.get("id") or "")
    prompt = str(job.get("prompt") or "").strip()
    if not prompt:
        raise ValueError("job 缺少 prompt")

    # ---- 会话解析（与 chat 一致：缺省目标会话则新建）----
    pmeta, folder, smeta = resolve_session(ws_root, job.get("session"))
    ws_root = pmeta["path"] if pmeta else ws_root
    # 未指定目标会话时首次触发会新建会话：回写绑定，后续触发复用同一会话，
    # 避免 interval 任务每次触发泄漏一个新会话目录。
    if not str(job.get("session") or "").strip():
        sched_mod.scheduler.bind_session(ws_root, job_id, smeta["id"])

    # ---- 触发消息：普通 role=user 消息，稳定 id（缓存铁律：不改写历史前缀）----
    job_msg = {
        "id": "job:" + job_id + ":" + str(int(time.time() * 1000)),
        "role": "user",
        "content": prompt,
        "include_in_context": True,
    }
    try:
        disk_ctx = load_context(folder)
        disk_msgs = (disk_ctx or {}).get("messages") or []
    except Exception:
        disk_msgs = []
    try:
        persist_incoming_user(folder, [job_msg], disk_msgs)
    except Exception:
        pass
    messages = list(disk_msgs) + [job_msg]

    # ---- 工具历史治理（与 chat 一致：发给模型前统一衰减旧工具结果）----
    tool_hist_cfg = tool_hist.effective_config(CONTEXT_CONFIG)
    if tool_hist_cfg["enabled"]:
        messages, _ = tool_hist.decay_old_tool_results(messages, cfg=tool_hist_cfg)

    # ---- Skills（服务端开关；无前端会话开关）----
    skills_cfg = get_skills_config()
    skills_include_global = skills_cfg.get("include_global", True) is not False
    skills_on = bool(skills_cfg.get("enabled"))
    skills_all = (skills_mod.list_skills(ws_root, skills_include_global)
                  if skills_on else [])
    skills_active = [e for e in skills_all if e["enabled"]]
    skills_ctx = None
    if skills_on and skills_active:
        skills_ctx = {"ws_root": ws_root,
                      "include_global": skills_include_global,
                      "max_chars": skills_cfg.get("max_content_chars") or 20000}

    # ---- MCP（服务端开关；进程内缓存，懒连接）----
    mcp_schemas = mcp_client.get_schemas()
    mcp_mode, mcp_inline, mcp_discovery = mcp_client.resolve_context_mode(
        get_mcp_config(), len(mcp_schemas))

    # ---- 计算身份（与 chat 一致：模型/后端/提示词/工具名顺序）----
    model_label = DEFAULT_CONFIG.get("model_id") or ""
    prof = _current_profile(DEFAULT_CONFIG.get("api_base", ""), model_label)
    active_tool_names = [name for name in _TOOL_ORDER
                         if (TOOLS_CONFIG.get(name) or {}).get("enabled")]
    if skills_ctx:
        active_tool_names.append("load_skill")
    if mcp_schemas:
        if mcp_inline:
            active_tool_names += [(s.get("function") or {}).get("name") or ""
                                  for s in mcp_schemas]
        else:
            active_tool_names.append(mcp_client.DISCOVERY_TOOL_NAME)
    identity = compute_identity(
        model_id=model_label,
        api_base=DEFAULT_CONFIG.get("api_base", ""),
        prompts=get_prompts_config(),
        tool_names=active_tool_names,
        disable_thinking=DEFAULT_CONFIG.get("disable_thinking", True),
    )

    # ---- L0/L1/L2 上下文管线（summarize_fn=None：无人值守不额外烧摘要调用）----
    managed, ctx_info = apply_context_strategy(
        ensure_stable_system(messages),
        config=CONTEXT_CONFIG,
        summarize_fn=None,
        profile=prof,
        identity=identity,
        summary_state=load_summary_state(folder) if folder else {},
        save_summary_state=(lambda st: save_summary_state(folder, st))
        if folder else None,
    )

    # ---- 工具装配（顺序严格按 _TOOL_ORDER；无前端会话开关）----
    bash_cfg = dict(TOOLS_CONFIG.get("bash") or {})
    bash_cfg["_schedule_ctx"] = {
        "ws_root": ws_root,
        "session": smeta.get("id") or "",
        "session_name": smeta.get("name") or "",
        "max_jobs": int((TOOLS_CONFIG.get("schedule_task") or {})
                        .get("max_jobs_per_workspace") or 20),
    }
    # 文件权限快照（与 chat 一致：全局 + 工作空间 additionalDirectories/allowed_roots）
    ws_settings = load_workspace_settings(ws_root)
    perm_cfg = get_permissions_config()
    ws_extra: list[str] = []
    for key in ("additionalDirectories", "allowed_roots"):
        ws_extra += [str(r) for r in (ws_settings.get(key) or []) if r]
    legacy_roots = [str(r) for r in (bash_cfg.get("allowed_roots") or []) if r]
    merged_extra: list[str] = []
    for r in ws_extra + legacy_roots:
        if r and r not in merged_extra:
            merged_extra.append(r)
    perm_cfg["additionalDirectories"] = perms.dedupe_roots(
        list(perm_cfg.get("additionalDirectories") or []) + merged_extra)
    bash_cfg["_workspace_root"] = ws_root
    bash_cfg["_permissions"] = perm_cfg
    # 注意：不注入 _approval_cb —— 无人值守时 ask 级命令按拒绝处理，不挂起。

    code_cfg = TOOLS_CONFIG.get("code") or {}
    rt_cfg = TOOLS_CONFIG.get("run_tasks") or {}
    ws_cfg = TOOLS_CONFIG.get("websearch") or {}
    wf_cfg = TOOLS_CONFIG.get("webfetch") or {}
    schema_by_name = {
        "bash": bash_tool_schema,
        "code": code_tool_schema,
        "run_tasks": run_tasks_tool_schema,
        "websearch": websearch_tool_schema,
        "webfetch": webfetch_tool_schema,
        "load_skill": skills_mod.load_skill_tool_schema,
        "search_history": search_history_tool_schema,
        "schedule_task": schedule_task_tool_schema,
        "memory": memory_tool_schema,
    }
    orch_cfg = TOOLS_CONFIG.get("orchestrate") or {}
    cfg_by_name = {"bash": bash_cfg, "code": code_cfg,
                   "run_tasks": rt_cfg, "orchestrate": orch_cfg, "websearch": ws_cfg,
                   "webfetch": wf_cfg,
                   "load_skill": {"enabled": bool(skills_ctx)},
                   "search_history": TOOLS_CONFIG.get("search_history") or {},
                   "schedule_task": TOOLS_CONFIG.get("schedule_task") or {},
                   "memory": TOOLS_CONFIG.get("memory") or {}}
    effective_tools = {
        name: bool(cfg_by_name[name].get("enabled"))
        for name in _TOOL_ORDER
    }
    bash_cfg["_tool_enabled"] = dict(effective_tools)
    agent_tools: list[dict] = [
        schema_by_name[name]() for name in _TOOL_ORDER
        if effective_tools[name]
    ]
    if mcp_schemas:
        agent_tools += (mcp_schemas if mcp_inline
                        else [mcp_client.discovery_tool_schema()])
    agent_mode = bool(agent_tools)

    # ---- L3 运行说明（与 chat 一致：环境段先拼、能力段后拼，冻结在 system 末尾）----
    runtime_blocks = [str(b) for b in (ctx_info.get("runtime_blocks") or []) if b]
    project_prompt_extra = build_project_system_prompt(None, pmeta)
    if project_prompt_extra:
        runtime_blocks.append(str(project_prompt_extra).strip())
    if agent_mode and (effective_tools.get("bash") or effective_tools.get("code")):
        runtime_blocks.append(describe_shell_env(
            bash_path=bash_cfg.get("bash_path"),
            powershell_path=bash_cfg.get("powershell_path"),
            python_path=bash_cfg.get("python_path"),
            runtimes=code_cfg.get("runtimes"),
            config_path=active_config_path(),
        ))
    if agent_mode and effective_tools.get("bash"):
        cli_cfg = get_cli_config()
        if cli_cfg.get("enabled"):
            cli_text = describe_cli_registry(
                cli_cfg.get("items"), config_path=active_config_path())
            if cli_text:
                runtime_blocks.append(cli_text)
    if agent_mode:
        prompts = get_prompts_config()
        guide_keys = {"bash": "bash_tool_prompt",
                      "code": "code_tool_prompt",
                      "run_tasks": "run_tasks_prompt",
                      "websearch": "websearch_tool_prompt",
                      "webfetch": "webfetch_tool_prompt",
                      "schedule_task": "schedule_task_prompt",
                      "memory": "memory_tool_prompt"}
        guide = "".join(str(prompts.get(guide_keys[n]) or "")
                        for n in _TOOL_ORDER
                        if n in guide_keys and effective_tools[n])
        if guide.strip():
            runtime_blocks.append(guide.strip())
    if runtime_blocks:
        managed = append_runtime_context(
            managed, "\n\n".join(runtime_blocks), title=_runtime_header())

    # ---- 执行（无 SSE / 无 steering / 无审批；异常上抛由 _fire 记录）----
    assistant_id = str(uuid.uuid4())
    loop_trace: list[dict] = []
    text = ""
    if agent_mode:
        text = run_agent_loop(
            list(managed),
            config=None,
            sse=None,
            tools=agent_tools,
            bash_cfg=bash_cfg,
            skills_ctx=skills_ctx,
            mcp_discovery=mcp_discovery,
            cwd=folder,
            request_prompt=prompt,
            history_folder=folder,
            request_id="job-" + job_id,
            trace_out=loop_trace,
        )

    # ---- 落盘（与 chat finally 一致：工具轨迹紧凑化 + 最终 assistant 消息）----
    at = text or ""
    full = list(messages)
    history_file = os.path.join(folder, "agent-history.json").replace("\\", "/")
    trace_msgs = (tool_hist.compact_trace(
        loop_trace, assistant_id=assistant_id, cfg=tool_hist_cfg,
        history_file=history_file)
        if tool_hist_cfg["enabled"] else [])
    full.extend(trace_msgs)
    if at or trace_msgs:
        final_msg = {
            "id": assistant_id,
            "role": "assistant",
            "content": at or "（本轮未产生最终回复，详见思考与工具执行记录）",
            "include_in_context": True,
        }
        if trace_msgs:
            # 与 chat 一致：声明最终答案排在本轮最后一条轨迹之后，纠正 merge 顺序
            final_msg["_insert_after"] = str(trace_msgs[-1].get("id") or "")
        full.append(final_msg)
    if tool_hist_cfg["enabled"]:
        disk_cfg = dict(tool_hist_cfg)
        disk_cfg["keep_recent_rounds"] = tool_hist_cfg["keep_recent_rounds"] + 1
        full, _ = tool_hist.decay_old_tool_results(full, cfg=disk_cfg)
    try:
        save_context(folder, full)
    except Exception:
        pass
    # 会话级总线 + 飞书推送（无人值守场景：浏览器可能根本没开着）
    try:
        _job_name = str(job.get("name") or job_id)
        event_bus.publish(
            str(smeta.get("id") or ""),
            {"type": "job_done", "session": smeta.get("id"),
             "session_name": smeta.get("name") or "",
             "job_id": job_id, "job_name": _job_name,
             "result": str(at or "")[:2000]})
        notify.notify_job_done(
            str(smeta.get("name") or "未命名会话"), _job_name, str(at or ""),
            session_url=_session_url(str(ws_root), str(smeta.get("id") or "")),
            # 通知配置回落链：全局 config.json < 工作空间默认（jobs.json 顶层）< 任务级
            override=sched_mod.merge_notify_layers(
                sched_mod.load_ws_notify(str(ws_root)),
                sched_mod.normalize_notify_cfg(job.get("notify"))))
    except Exception as e:  # noqa: BLE001
        import traceback
        print(f"[notify] job_done 推送失败: {type(e).__name__}: {e}", flush=True)
        traceback.print_exc()
    return {"result": at}


def run_server() -> None:
    # 单实例闸门：Windows 上 SO_REUSEADDR 允许多个 python main.py 同时
    # LISTEN 同一端口，请求会被随机分到旧实例（改完代码像没生效）。
    # 抢不到锁就立刻退出，不进到 bind 阶段。
    _lock_ok, _lock_info = restart_rc.acquire_server_lock(PORT, INSTANCE_ID)
    if not _lock_ok:
        print(f"[启动失败] 端口 {PORT} 已有实例在运行（PID={_lock_info.get('pid')}）。"
              "重复启动会产生多个同时 LISTEN 的服务，请求随机落到旧实例。",
              flush=True)
        sys.exit(2)
    if ":" in HOST:
        # IPv6 监听（"::" 为双栈，同时接受 IPv4；Python 的 TCPServer
        # 对 AF_INET6 自动设 V6ONLY=0）
        class _V6Server(ThreadingHTTPServer):
            address_family = socket.AF_INET6

            def server_bind(self):
                # 双栈：同时接受 IPv4（本 Python 的 socketserver 不会
                # 自动置 V6ONLY=0，必须显式设置，否则只听 IPv6）
                self.socket.setsockopt(
                    socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
                super().server_bind()
        server = _V6Server((HOST, PORT), Handler)
    else:
        server = ThreadingHTTPServer((HOST, PORT), Handler)
    _url = f"http://{HOST}:{PORT}/"
    if HOST in ("0.0.0.0", "::"):
        try:
            _ip = socket.gethostbyname(socket.gethostname())
        except OSError:
            _ip = "<本机局域网IP>"
        _url = f"http://{_ip}:{PORT}/"
    # 启动横幅分级：watchdog / 快速重启脚本拉起时 stdout 重定向进日志文件，
    # 若照旧打印【命令环境】等长文本，每次重启都会往日志里灌一大段。
    # 规则：CHAT_QUIET=1 强制精简；=0 强制完整；未设置时按 stdout 是否终端判定。
    _q = os.environ.get("CHAT_QUIET", "").strip().lower()
    if _q in ("0", "false", "no"):
        _verbose = True
    elif _q in ("1", "true", "yes"):
        _verbose = False
    else:
        try:
            _verbose = bool(sys.stdout.isatty())
        except Exception:
            _verbose = True
    restart_rc.write_instance(os.getpid(), PORT, INSTANCE_ID)
    print(f"聊天服务已启动： {_url}   （监听 {HOST}:{PORT}）")
    if CHAT_TOKEN:
        print("访问 token： 已启用（前端首次打开会提示输入；浏览器直接访问可加 ?token=***")
    elif HOST not in ("127.0.0.1", "localhost", "::1"):
        print("⚠️  警告： 正在非本地地址监听且未设置 CHAT_TOKEN——同网段任何人都可操作本机！")
        print("        建议：设置环境变量 CHAT_TOKEN 后再启动，或改回 127.0.0.1 / 走 Tailscale。")
    print(f"默认工作空间： {PROJECTS_ROOT}  （Ctrl+C 退出）")
    if _verbose:
        # 启动即判定平台剖面并打印【命令环境】——这段文本同时也是注入到 system
        # 里给模型看的清单，启动时核对一次即可发现 Git Bash 缺失 / 降级情况。
        _boot_bash = TOOLS_CONFIG.get("bash") or {}
        _boot_prof = platform_profile_for_api(_boot_bash.get("bash_path"))
        print(f"执行平台： {_boot_prof['os']} / {_boot_prof['shell_label']}"
              f"（{_boot_prof['shell_exe']}）"
              + ("  [已降级] " + _boot_prof["reason"] if _boot_prof["degraded"] else ""))
        print(describe_shell_env(
            bash_path=_boot_bash.get("bash_path"),
            powershell_path=_boot_bash.get("powershell_path"),
            python_path=_boot_bash.get("python_path"),
            runtimes=(TOOLS_CONFIG.get("code") or {}).get("runtimes"),
            config_path=active_config_path()))
        _boot_cli = get_cli_config()
        if _boot_cli.get("enabled"):
            _cli_text = describe_cli_registry(
                _boot_cli.get("items"), config_path=active_config_path())
            if _cli_text:
                print(_cli_text)
    # call_id→pid 持久化：重启后把上次遗留的后台命令列出来（只提示、不自动杀，
    # 避免 PID 复用误杀）。前端/接口可用 GET /api/bash/orphans 复查。
    sandbox.set_persist_path(os.path.join(
        os.path.expanduser("~"), sandbox.DATA_DIR_NAME, "active_bash.jsonl"))
    _orphans = sandbox.scan_orphans()
    if _orphans:
        print(f"[bash] 上次运行遗留 {len(_orphans)} 条进程登记"
              "（只列不杀，PID 可能已被复用）：")
        if _verbose:
            for _rec in _orphans[:5]:
                print(f"  - call_id={_rec.get('call_id')} pid={_rec.get('pid')} "
                      f"alive={_rec.get('alive')} cmd={str(_rec.get('command'))[:80]!r}")
    _mcp_servers = (get_mcp_config().get("servers") or [])
    _mcp_on = bool(get_mcp_config().get("enabled") and _mcp_servers)
    print(f"MCP 服务器：       {'已配置 ' + str(len(_mcp_servers)) + ' 台（首次调用工具时懒连接）' if _mcp_on else '未启用'}")
    # 定时任务：注入 runner 并启动扫描线程（进程级单例）
    sched_mod.scheduler.set_runner(run_job)
    sched_mod.scheduler.start()
    # 启动恢复：调度器只把"已登记"工作空间的 job 放在内存里，重启后登记清空，
    # 磁盘任务会一直休眠，直到有人操作任务面板（/api/jobs 的建/改）才重新排程。
    # 这里启动即恢复默认工作空间及其子项目下的磁盘任务。
    _boot_ws = [PROJECTS_ROOT]
    try:
        for _name in os.listdir(PROJECTS_ROOT):
            _sub = os.path.join(PROJECTS_ROOT, _name)
            if os.path.isdir(_sub) and os.path.isfile(
                    os.path.join(_sub, ".dsone", "jobs.json")):
                _boot_ws.append(_sub)
    except OSError:
        pass
    _boot_n = 0
    for _ws in _boot_ws:
        _boot_n += sched_mod.scheduler.register_workspace(_ws)
    print(f"[scheduler] 启动恢复：{len(_boot_ws)} 个工作空间，"
          f"{_boot_n} 个启用任务重新排程")
    # 向量记忆层：后台线程加载 ONNX embedding 模型（不阻塞服务启动）
    try:
        from . import embedding
        embedding.warmup()
    except Exception as _e:
        print(f"[embedding] 启动钩子异常（忽略，降级纯子串）: {_e}", flush=True)
    # 语音：后台线程预热 ASR/TTS 模型（首次 TTS 合成实测 ~50s，不预热则
    # 用户点朗读等不了会刷新页面 abort 请求 → 表现为没声音）
    try:
        voice_mod.prewarm()
    except Exception as _e:
        print(f"[voice] 启动预热钩子异常（忽略）: {_e}", flush=True)
    def _shutdown_on_restart() -> None:
        # serve_forever 会一直阻塞直到 shutdown()；由本线程等在
        # _restart_exit 置位（在途回合已清空 / 超时）后调用，
        # 让 serve_forever 返回 → 退出循环 → finally 照常清理。
        _restart_exit.wait()
        try:
            server.shutdown()
        except Exception:
            pass

    threading.Thread(target=_shutdown_on_restart, daemon=True,
                     name="restart-shutdown").start()
    try:
        # 优雅重启：/api/restart 置位 _restart_exit 后退出，
        # 不再盲等/强杀；finally 照常清理调度器 / MCP / stdio 子进程
        while not _restart_exit.is_set():
            server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        if _restart_exit.is_set():
            print("[restart] 在途回合已清空，退出进程（watchdog 将拉起新进程）",
                  flush=True)
            # 2026-11-28 修复：Windows 上 mcp_client.close_all() 可能永久挂死
            # （taskkill /T 杀掉 node 子进程后，proc.stdin.close() 要等管道
            # 全部写入端关闭，npx 派生的孙进程还活着就一直阻塞），进程卡在
            # finally 里到不了 server_close() → 端口永不释放 → watchdog 60s
            # 后放弃。此时落盘已完成（回合 finally 先于 _restart_exit 置位），
            # 故清理放后台线程限时 10s，超时直接 os._exit 强退，保证端口释放。
            def _cleanup() -> None:
                restart_rc.release_server_lock(PORT, os.getpid())
                try:
                    sched_mod.scheduler.stop()
                    mcp_client.close_all()
                except Exception:
                    pass
                try:
                    server.server_close()
                except Exception:
                    pass
            _ct = threading.Thread(target=_cleanup, daemon=True,
                                   name="restart-cleanup")
            _ct.start()
            _ct.join(10)
            if _ct.is_alive():
                print("[restart] 清理超时（>10s），os._exit 强退", flush=True)
            os._exit(0)
        # 非重启路径（Ctrl+C 等）：必须收掉 stdio 子进程 / SSE 长连接，
        # 否则 Ctrl+C 后会留下孤儿 node 进程
        restart_rc.release_server_lock(PORT, os.getpid())
        sched_mod.scheduler.stop()
        mcp_client.close_all()
        server.server_close()
