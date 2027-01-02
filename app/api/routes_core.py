"""HTTP 路由分发：do_GET / do_POST 的路径表。

2026-11-28 结构改造 B2：从 app/server.py 的 Handler 按域抽出的方法体。
方法体逐行原样搬迁（仅 dedent），server.py 保留同名薄委托，
因此类方法归属 / 签名 / 装饰器不变，静态接线断言仍成立。
依赖与 server.py 同源；仅运行时加载 app.server 取实例级常量，无循环导入。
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
from ..config import CHAT_TOKEN, HOST, PORT, INDEX_HTML, STATIC_DIR, PROJECTS_ROOT, DEFAULT_CONFIG, CONTEXT_CONFIG, TOOLS_CONFIG, reload_config, save_tools_config, save_prompts_config, save_mcp_config, save_skills_config, save_permissions_config, get_tools_config, get_prompts_config, get_prompts_overridden, get_cache_profile_config, get_mcp_config, get_skills_config, get_permissions_config, get_steering_config, active_config_path, config_status, get_cli_config, save_cli_config, NOTIFY_CONFIG, get_voice_config, save_voice_config, get_notify_config, save_notify_config
from .. import llm_log, cache_profile, file_diff
from .. import restart_coordinator as restart_rc
from .. import steering as steer_mod
from .. import tool_history as tool_hist
from .. import permissions as perms
from .. import bash_sandbox as sandbox
from .. import mcp as mcp_client
from .. import skills as skills_mod
from .. import voice as voice_mod
from ..mcp_config import format_mcp_json, parse_mcp_json, to_mcp_json
from ..llm import (stream_llm, _build_model, call_llm, sanitize_messages,
                  UNFINISHED_ANSWER_PLACEHOLDER, content_text)
from ..context_manager import (
    apply_context_strategy, append_runtime_context, compute_identity,
)
from ..agent_loop import run_agent_loop
from ..tools import (bash_tool_schema, code_tool_schema, orchestrate_tool_schema,
                    run_tasks_tool_schema, webfetch_tool_schema, websearch_tool_schema,
                    search_history_tool_schema, describe_shell_env, describe_cli_registry,
                    resolved_shell_paths, discover_env_paths,
                    platform_profile_for_api,
                    kill_bash, kill_bash_by_request, kill_bash_by_task,
                    schedule_task_tool_schema, memory_tool_schema)
from .. import scheduler as sched_mod
from .. import event_bus
from .. import notify
from ..prompt import build_project_system_prompt
from ..workspace import (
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

from . import turn as api_turn
# B1 抽到 app/api/turn.py 的回合全局：routes 方法体原样搬迁，名字需就地可用。
# 这些是同一个 dict / Event / Lock 对象（非副本），互不干扰。
from .turn import (
    _APPROVAL_STALL_SECONDS, _TURN_MAX_EVENTS, _TURN_MAX_SECONDS, _active_lock,
    _active_requests, _active_turns, _as_pos_int, _budget_from_payload,
    _current_profile, _persist_context_event, _runtime_header,
    _session_chat_active, _session_url, _steer_registry, _summary_state_path,
    _task_stop_registry, _turn_lock, build_context_event, discard_summary_state,
    ensure_stable_system, load_summary_state, save_summary_state,
)
from typing import Any
from ..agent_loop import TASK_MAX_CONTINUE
from ..tools import _TOOL_ORDER
from .. import server as srv

# app/server.py 的进程级常量：绑定同一对象，方法体无需改写。
# routes 在首次请求时才被导入（server.py 顶层不 import routes），故无循环。
INSTANCE_ID = srv.INSTANCE_ID
_restart_started_at = srv._restart_started_at
_restart_pending = srv._restart_pending
_restart_exit = srv._restart_exit
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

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
    elif p.path == "/api/session/ref":
        # 会话引用解析：@会话:<工作空间名>/<会话id> -> 会话条目（跨会话定位用）
        self._handle_session_ref(p)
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
                         "notify": get_notify_config(),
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
        # 服务重启后遗留的后台命令登记（只列不杀；PID 可能已被系统复用）。
        # ?workspace=<folder> 只列该工作空间的记录；缺省列默认工作空间。
        # 登记按工作空间隔离（2026-12-30），不带参数时看不到其它 ws 的遗留。
        qs = parse_qs(p.query or "")
        ws = (qs.get("workspace") or [None])[0]
        if ws and not is_valid_workspace_root(ws):
            self._json(400, {"ok": False, "error": "workspace 无效"})
            return
        self._json(200, {"ok": True, "orphans": sandbox.scan_orphans(ws),
                         "persist_path": sandbox.get_persist_path(ws) or ""})
    elif p.path == "/api/skills":
        self._handle_skills_get(p)
    elif p.path == "/api/voice":
        # 语音能力状态：前端据此决定按钮显隐与「模型加载中」提示。
        # 必须是 elif：独立 if 会把前面的 /api/* 分支再走一遍 404，
        # 造成一次请求发两个 HTTP 响应（连接池被脏字节污染）。
        self._json(200, {"ok": True, **voice_mod.status()})
    elif p.path == "/api/voice/edge_voices":
        # edge-tts 全量音色列表（前端「更多音色」面板）；失败 500 带原因
        try:
            voices = voice_mod.edge_voice_list()
        except Exception as e:
            self._json(500, {"error": f"拉取 edge 音色列表失败：{e}"})
        else:
            self._json(200, {"ok": True, "voices": voices})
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
    elif p.path == "/api/swarm/agents":
        self._handle_swarm_agents_get()
    elif p.path == "/api/swarm/groups":
        self._handle_swarm_groups_get()
    elif p.path == "/api/swarm/group":
        self._handle_swarm_group_get(p)
    elif p.path == "/api/swarm/group/blackboard":
        self._handle_swarm_group_blackboard(p)
    elif p.path.startswith("/api/"):
        self.send_error(404, "Not Found")
    else:
        # 其余一律视为 static/ 下的静态资源（styles.css + app-*.js 等）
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
    elif path == "/api/swarm/agent/save":
        self._handle_swarm_agent_save()
    elif path == "/api/swarm/agent/delete":
        self._handle_swarm_agent_delete()
    elif path == "/api/swarm/group/create":
        self._handle_swarm_group_create()
    elif path == "/api/swarm/group/delete":
        self._handle_swarm_group_delete()
    elif path == "/api/swarm/group/run":
        self._handle_swarm_group_run()
    elif path == "/api/swarm/group/stop":
        self._handle_swarm_group_stop()
    elif path == "/api/swarm/group/join":
        self._handle_swarm_group_join()
    elif path == "/api/swarm/member/control":
        self._handle_swarm_member_control()
    else:
        self.send_error(404, "Not Found")
