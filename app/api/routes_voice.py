"""语音接口：/api/asr、/api/tts。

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

    gen = voice_mod.tts_stream(text, sid=sid, speed=speed, incremental=True)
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
