"""配置域：config / tools / permissions / MCP / CLI / Skills / workspace_settings。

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
from ..config import CHAT_TOKEN, HOST, PORT, INDEX_HTML, STATIC_DIR, PROJECTS_ROOT, DEFAULT_CONFIG, CONTEXT_CONFIG, TOOLS_CONFIG, reload_config, save_tools_config, save_model_config, save_prompts_config, save_mcp_config, save_skills_config, save_permissions_config, get_tools_config, get_prompts_config, get_prompts_overridden, get_cache_profile_config, get_mcp_config, get_skills_config, get_permissions_config, get_steering_config, active_config_path, config_status, get_cli_config, save_cli_config, NOTIFY_CONFIG, get_voice_config, save_voice_config, get_notify_config, save_notify_config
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

def _handle_config_save(self):
    payload = self._read_json()
    if "_parse_error" in payload:
        self._json_error(400, f"JSON 解析失败：{payload['_parse_error']}")
        return
    tools = payload.get("tools")
    prompts = payload.get("prompts")
    voice = payload.get("voice")
    model = payload.get("model")
    notify = payload.get("notify")
    if (tools is None and prompts is None and voice is None
            and model is None and notify is None):
        self._json_error(400, "缺少 tools / prompts / voice / model / notify 对象")
        return
    if isinstance(model, dict):
        ok, err = save_model_config(model)
        if not ok:
            self._json_error(400, err)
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
    if isinstance(notify, dict):
        ok, err = save_notify_config(notify)
        if not ok:
            self._json_error(400, err)
            return
    # 返回写入后的最新配置，供前端刷新缓存；config_path 用于回显实际落盘位置
    self._json(200, {"ok": True, "model": DEFAULT_CONFIG,
                     "tools": get_tools_config(),
                     "prompts": get_prompts_config(),
                     "prompts_overridden": get_prompts_overridden(),
                     "voice": get_voice_config(),
                     "notify": get_notify_config(),
                     **config_status()})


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
    from ..tools import run_websearch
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
    from ..tools import run_webfetch
    cfg = dict(TOOLS_CONFIG.get("webfetch") or {})
    self._json(200, run_webfetch(url, cfg=cfg))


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
    # 会话归属校验（防御性）：前端误投 / 旧版页面把引导投进别的会话的在途
    # 回合时，明确拒绝而不是静默注入。payload 不带 session 时跳过（兼容）。
    sess_arg = payload.get("session")
    if sess_arg:
        turn = next((t for t in _active_turns.values()
                     if t.get("req_id") == req_id), None)
        cur = (turn or {}).get("cur_session") or {}
        if str(cur.get("id") or "") != str(sess_arg):
            self._json_error(400, "引导目标回合不属于该会话，已拒绝投递")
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
    from ..workspace import ws_data_dir
    if os.path.isdir(ws_data_dir(p)):
        return p, ""
    return None, "工作空间未登记且未初始化 .dsone 容器，拒绝在此写入技能"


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
