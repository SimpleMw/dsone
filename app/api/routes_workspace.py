"""工作空间域：context / save_product / llm_test / models。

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
