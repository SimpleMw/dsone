"""项目与会话域：projects / sessions / reveal / archive。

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
from ..prompt import build_project_system_prompt, build_session_ref_block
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
    find_session_by_ref,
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


def _handle_session_ref(self, parsed_path):
    """按引用串定位会话（前端「引用会话」与模型侧共用同一套解析规则）。

    GET /api/session/ref?ref=@会话:工作空间名/会话id
    命中返回 {ok, session}（含 folder / workspace / workspace_path，
    以及重名时的 matches）；未命中返回 404，前端据此提示「未找到」。
    """
    qs = parse_qs(parsed_path.query or "")
    ref = (qs.get("ref") or [None])[0]
    if not ref:
        self._json_error(400, "ref 必填")
        return
    hit = find_session_by_ref(ref)
    if hit is None:
        self._json_error(404, "未找到该会话引用")
        return
    self._json(200, {"ok": True, "session": hit})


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
