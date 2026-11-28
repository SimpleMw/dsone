"""痕迹与任务看板：agent_history / events / jobs。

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
from ..config import CHAT_TOKEN, HOST, PORT, INDEX_HTML, STATIC_DIR, PROJECTS_ROOT, DEFAULT_CONFIG, CONTEXT_CONFIG, TOOLS_CONFIG, reload_config, save_tools_config, save_prompts_config, save_mcp_config, save_skills_config, save_permissions_config, get_tools_config, get_prompts_config, get_prompts_overridden, get_cache_profile_config, get_mcp_config, get_skills_config, get_permissions_config, get_steering_config, active_config_path, config_status, get_cli_config, save_cli_config, NOTIFY_CONFIG, get_voice_config, save_voice_config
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
from ..tasks import plan_tasks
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
    from ..tools import run_schedule_task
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
