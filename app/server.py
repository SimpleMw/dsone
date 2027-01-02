"""
本地大模型对话 Web 服务。

- GET  /                      返回 static/index.html（自包含前端）
- GET  /<static 资源>          提供 static/ 下的本地资源（styles.css + app-*.js，无 CDN 依赖）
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
from . import diag, llm_log, cache_profile, file_diff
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
from .agent_loop import run_agent_loop
from .tools import (bash_tool_schema, code_tool_schema, orchestrate_tool_schema,
                    run_tasks_tool_schema, webfetch_tool_schema, websearch_tool_schema,
                    search_history_tool_schema, describe_shell_env, describe_cli_registry,
                    resolved_shell_paths, discover_env_paths,
                    platform_profile_for_api,
                    kill_bash, kill_bash_by_request, kill_bash_by_task,
                    schedule_task_tool_schema, memory_tool_schema,
                    session_tool_schema)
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


# 优雅重启：/api/restart 置位 _restart_pending（记录请求）；
# 在途回合结束（或超时）后 _wait_and_exit 置位 _restart_exit，
# main() 的 serve 循环检测到即退出，finally 照常清理（不留孤儿进程）。
_restart_pending = threading.Event()
_restart_exit = threading.Event()
_restart_started_at = time.time()
# 实例身份：每次进程启动唯一生成。重启成功 = pid 变 + instance_id 变，
# 只比 pid 会在端口复用 / 多实例并存时误判。
INSTANCE_ID = restart_rc.new_instance_id()


# ---- 回合子系统 re-export（2026-11-28 结构改造 B1：已迁至 app/api/turn.py）----
# 保留这些名字在 app.server 命名空间，兼容 `from app.server import X` 的外部引用。
from .api import turn as api_turn  # noqa: E402
from .api.turn import (  # noqa: E402
    _APPROVAL_STALL_SECONDS, _TURN_MAX_EVENTS, _TURN_MAX_SECONDS, _active_lock, _active_requests,
    _active_turns, _as_pos_int, _budget_from_payload, _current_profile, _persist_context_event, _runtime_header,
    _session_chat_active, _session_url, _steer_registry, _summary_state_path, _task_stop_registry, _turn_lock,
    build_context_event, discard_summary_state, ensure_stable_system, load_summary_state, save_summary_state
)
from .agent_loop import TASK_MAX_CONTINUE  # noqa: E402
from .tools import _TOOL_ORDER  # noqa: E402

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
        ".mjs": "application/javascript; charset=utf-8",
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
        """提供 static/ 下的本地资源（styles.css + app-*.js 等），无 CDN 依赖。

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
        from .api import routes_core
        return routes_core.do_GET(self)

    def do_POST(self):
        from .api import routes_core
        return routes_core.do_POST(self)

    # ---------- 语音：ASR / TTS ----------
    # 分帧流协议（stream=1）：[u32 长度][完整 WAV 帧] 重复；
    # 0xFFFFFFFF 是错误帧，后面再跟 [u32 长度][UTF-8 JSON]。
    _VOICE_ERR_MAGIC = 0xFFFFFFFF

    def _handle_asr(self):
        from .api import routes_voice
        return routes_voice._handle_asr(self)

    def _handle_tts(self):
        from .api import routes_voice
        return routes_voice._handle_tts(self)

    # ---------- Swarm 多智能体协同群聊 ----------
    def _handle_swarm_agents_get(self):
        from .api import routes_swarm
        return routes_swarm._handle_agents_get(self)

    def _handle_swarm_agent_save(self):
        from .api import routes_swarm
        return routes_swarm._handle_agent_save(self)

    def _handle_swarm_agent_delete(self):
        from .api import routes_swarm
        return routes_swarm._handle_agent_delete(self)

    def _handle_swarm_groups_get(self):
        from .api import routes_swarm
        return routes_swarm._handle_groups_get(self)

    def _handle_swarm_group_create(self):
        from .api import routes_swarm
        return routes_swarm._handle_group_create(self)

    def _handle_swarm_group_delete(self):
        from .api import routes_swarm
        return routes_swarm._handle_group_delete(self)

    def _handle_swarm_group_get(self, parsed_path):
        from .api import routes_swarm
        return routes_swarm._handle_group_get(self)

    def _handle_swarm_group_run(self):
        from .api import routes_swarm
        return routes_swarm._handle_group_run(self)

    def _handle_swarm_group_stop(self):
        from .api import routes_swarm
        return routes_swarm._handle_group_stop(self)

    def _handle_swarm_member_control(self):
        from .api import routes_swarm
        return routes_swarm._handle_member_control(self)

    def _handle_swarm_group_join(self):
        from .api import routes_swarm
        return routes_swarm._handle_group_join(self)

    def _handle_swarm_group_blackboard(self, parsed_path):
        from .api import routes_swarm
        return routes_swarm._handle_group_blackboard(self)

    # ---------- Agent 痕迹：读取（供前端刷新后回放） ----------
    def _handle_agent_history_get(self, parsed_path):
        from .api import routes_history
        return routes_history._handle_agent_history_get(self, parsed_path)

    # ---------- 定时任务：列表 / 增删改（scheduler 面板用） ----------
    def _jobs_ctx(self, payload: dict) -> dict | None:
        from .api import routes_history
        return routes_history._jobs_ctx(self, payload)

    def _handle_events(self, parsed_path) -> None:
        from .api import routes_history
        return routes_history._handle_events(self, parsed_path)

    def _handle_jobs_get(self):
        from .api import routes_history
        return routes_history._handle_jobs_get(self)

    def _handle_jobs_post(self):
        from .api import routes_history
        return routes_history._handle_jobs_post(self)

    # ---------- Agent 工具 / 提示词配置：写入（持久化到 config.json） ----------
    def _handle_config_save(self):
        from .api import routes_config
        return routes_config._handle_config_save(self)

    # ---------- 从磁盘重新加载生效配置（前端「刷新配置」按钮） ----------
    def _handle_config_reload(self):
        from .api import routes_config
        return routes_config._handle_config_reload(self)

    # ---------- 网页搜索自检（前端「Agent 工具 → 网页搜索」卡片） ----------
    def _handle_tools_discover(self):
        from .api import routes_config
        return routes_config._handle_tools_discover(self)

    def _handle_websearch_test(self):
        from .api import routes_config
        return routes_config._handle_websearch_test(self)

    def _handle_webfetch_test(self):
        from .api import routes_config
        return routes_config._handle_webfetch_test(self)

    # ---------- 文件系统权限：配置保存 / 越界审批 ----------
    def _handle_permissions_save(self):
        from .api import routes_config
        return routes_config._handle_permissions_save(self)

    def _handle_approval(self):
        from .api import routes_config
        return routes_config._handle_approval(self)

    def _handle_steer(self):
        from .api import routes_config
        return routes_config._handle_steer(self)

    # ---------- MCP 服务器：保存 / 测试 / 刷新 ----------
    def _handle_mcp_save(self):
        from .api import routes_config
        return routes_config._handle_mcp_save(self)

    def _handle_cli_save(self):
        from .api import routes_config
        return routes_config._handle_cli_save(self)

    def _handle_mcp_parse(self):
        from .api import routes_config
        return routes_config._handle_mcp_parse(self)

    def _handle_mcp_test(self):
        from .api import routes_config
        return routes_config._handle_mcp_test(self)

    def _handle_mcp_refresh(self):
        from .api import routes_config
        return routes_config._handle_mcp_refresh(self)

    # ================= Skills：发现 / 安装 / 启停 / 预览 / 全局配置 =================
    # 技能一律写在 .dsone 容器内：全局 ~/.dsone/skills/，工作空间 <root>/.dsone/skills/。
    # 所有写操作前先校验工作空间身份，防止接口被用来往任意目录写文件。
    @staticmethod
    def _resolve_skills_root(src: dict) -> tuple[str | None, str]:
        from .api import routes_config
        return routes_config._resolve_skills_root(src)

    @staticmethod
    def _skills_state(ws_root: str) -> dict:
        from .api import routes_config
        return routes_config._skills_state(ws_root)

    def _skills_request(self) -> tuple[dict | None, str | None, str | None]:
        from .api import routes_config
        return routes_config._skills_request(self)

    def _handle_skills_get(self, parsed_path):
        from .api import routes_config
        return routes_config._handle_skills_get(self, parsed_path)

    def _handle_skills_install(self):
        from .api import routes_config
        return routes_config._handle_skills_install(self)

    def _handle_skills_delete(self):
        from .api import routes_config
        return routes_config._handle_skills_delete(self)

    def _handle_skills_toggle(self):
        from .api import routes_config
        return routes_config._handle_skills_toggle(self)

    def _handle_skills_content(self):
        from .api import routes_config
        return routes_config._handle_skills_content(self)

    def _handle_skills_config(self):
        from .api import routes_config
        return routes_config._handle_skills_config(self)

    # ---------- 工作空间级 settings.json：读取（追加进沙箱白名单） ----------
    def _handle_workspace_settings_get(self, parsed_path):
        from .api import routes_config
        return routes_config._handle_workspace_settings_get(self, parsed_path)

    def _handle_workspace_settings_save(self):
        from .api import routes_config
        return routes_config._handle_workspace_settings_save(self)

    # ---------- 工作空间：写入/清空上下文 ----------
    def _handle_context(self):
        from .api import routes_workspace
        return routes_workspace._handle_context(self)

    # ---------- 工作空间：归档当前上下文并新建 ----------
    def _handle_context_archive(self):
        from .api import routes_workspace
        return routes_workspace._handle_context_archive(self)

    # ---------- 工作空间：保存文件产物 ----------
    def _handle_save_product(self):
        from .api import routes_workspace
        return routes_workspace._handle_save_product(self)

    # ---------- 连通性检查：前端「测试连接」按钮 ----------
    def _handle_llm_test(self):
        from .api import routes_workspace
        return routes_workspace._handle_llm_test(self)

    # ---------- 模型清单：前端「一键设置模型」拉取可用模型 ----------
    def _handle_models(self):
        from .api import routes_workspace
        return routes_workspace._handle_models(self)

    # ---------- 任务分解：逐任务执行（SSE） ----------

    def _handle_tasks(self):
        from .api import routes_chat
        return routes_chat._handle_tasks(self)

    # ---------- 对话（SSE） ----------
    def _handle_chat(self):
        from .api import routes_chat
        return routes_chat._handle_chat(self)

    # ---------- 回合状态查询 / 重连续看 ----------
    def _handle_chat_status(self, parsed_path) -> None:
        from .api import routes_chat
        return routes_chat._handle_chat_status(self, parsed_path)

    def _handle_chat_stream(self, parsed_path) -> None:
        from .api import routes_chat
        return routes_chat._handle_chat_stream(self, parsed_path)

    def _write_sse(self, obj: dict) -> None:
        from .api import routes_chat
        return routes_chat._write_sse(self, obj)

    def _stream_turn(self, turn: dict, from_seq: int) -> None:
        from .api import routes_chat
        return routes_chat._stream_turn(self, turn, from_seq)

    def _stream_turn_body(self, turn: dict, from_seq: int) -> None:
        from .api import routes_chat
        return routes_chat._stream_turn_body(self, turn, from_seq)
    # ---------- 终止某条正在执行的 bash ----------
    def _handle_bash_stop(self):
        from .api import routes_chat
        return routes_chat._handle_bash_stop(self)

    # ---------- 优雅重启 ----------
    def _handle_restart(self):
        from .api import routes_chat
        return routes_chat._handle_restart(self)

    # ---------- 中断当前生成 ----------
    def _handle_cancel(self):
        from .api import routes_chat
        return routes_chat._handle_cancel(self)

    # ---------- 项目 / 会话：列表/详情 ----------
    def _handle_project_get(self, parsed_path):
        from .api import routes_session
        return routes_session._handle_project_get(self, parsed_path)

    def _handle_sessions_list(self, parsed_path):
        from .api import routes_session
        return routes_session._handle_sessions_list(self, parsed_path)

    def _handle_session_get(self, parsed_path):
        from .api import routes_session
        return routes_session._handle_session_get(self, parsed_path)

    # ---------- 项目 / 会话：创建/更新/删除 ----------
    def _handle_project_create(self):
        from .api import routes_session
        return routes_session._handle_project_create(self)

    def _handle_project_update(self):
        from .api import routes_session
        return routes_session._handle_project_update(self)

    def _handle_project_delete(self):
        from .api import routes_session
        return routes_session._handle_project_delete(self)

    def _handle_session_create(self):
        from .api import routes_session
        return routes_session._handle_session_create(self)

    def _handle_session_rename(self):
        from .api import routes_session
        return routes_session._handle_session_rename(self)

    def _handle_session_delete(self):
        from .api import routes_session
        return routes_session._handle_session_delete(self)

    def _handle_reveal(self):
        from .api import routes_session
        return routes_session._handle_reveal(self)

    def _handle_session_archive(self):
        from .api import routes_session
        return routes_session._handle_session_archive(self)

    def _handle_session_unarchive(self):
        from .api import routes_session
        return routes_session._handle_session_unarchive(self)

    # 静默日志
    def log_message(self, *args):  # noqa: D401, ANN001, ARG002
        pass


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
    except Exception as e:
        diag.warn_exc("job", "定时任务：落盘 user 消息失败", e)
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
    bash_cfg["_session_ctx"] = {
        "ws_root": ws_root,
        "session": smeta.get("id") or "",
        "session_name": smeta.get("name") or "",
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
        "session": session_tool_schema,
    }
    orch_cfg = TOOLS_CONFIG.get("orchestrate") or {}
    cfg_by_name = {"bash": bash_cfg, "code": code_cfg,
                   "run_tasks": rt_cfg, "orchestrate": orch_cfg, "websearch": ws_cfg,
                   "webfetch": wf_cfg,
                   "load_skill": {"enabled": bool(skills_ctx)},
                   "search_history": TOOLS_CONFIG.get("search_history") or {},
                   "schedule_task": TOOLS_CONFIG.get("schedule_task") or {},
                   "memory": TOOLS_CONFIG.get("memory") or {},
                   "session": {"enabled": True}}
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
    ref_block = build_session_ref_block(smeta, pmeta)
    if ref_block:
        runtime_blocks.append(ref_block)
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

    # ---- 记忆预检索（2026-11-28）：与主对话回合同一套纪律 ----
    mem_block_msg = None
    try:
        from . import memory_prefetch as _mp
        mem_block_msg = _mp.build_memory_block(prompt, TOOLS_CONFIG.get("memory") or {}, managed)
        if mem_block_msg is not None:
            managed = _mp.inject_memory_block(managed, mem_block_msg)
    except Exception:
        mem_block_msg = None

    # ---- 落盘（与 chat finally 一致：工具轨迹紧凑化 + 最终 assistant 消息）----
    at = text or ""
    full = list(messages)
    if mem_block_msg is not None:
        _mp.append_for_persist(full, mem_block_msg)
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
    except Exception as e:
        diag.warn_exc("job", "定时任务：落盘上下文失败", e)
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
    # 诊断日志：全仓 96 处「吞异常」现在都会落到 dsone.* logger 上，
    # 但没人配 handler 时 logging 会静默丢弃（WARNING 及以上只报
    # "No handlers could be found" 一次）。这里统一装一个 stderr handler，
    # 级别由 DSONE_LOG_LEVEL 控制（默认 WARNING = 正常路径零输出）。
    diag.setup_logging()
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
    # 避免 PID 复用误杀）。前端/接口可用 GET /api/bash/orphans?workspace=<folder> 复查。
    # 登记按工作空间隔离（2026-12-30）：默认工作空间用 DATA_DIR_NAME 下的文件，
    # 外部工作空间各自在 <ws>/.dsone/ 下；启动时逐个扫描，避免其它 ws 的
    # 遗留进程只在首次跑 bash 时才被发现。
    sandbox.set_persist_path(os.path.join(
        os.path.expanduser("~"), sandbox.DATA_DIR_NAME, "active_bash.jsonl"))
    try:
        _orphan_ws_list = [p.get("path") for p in list_projects()]
    except Exception:      # noqa: BLE001  # 登记表损坏等不阻塞启动
        _orphan_ws_list = []
    for _ows in _orphan_ws_list:
        if not _ows or os.path.normcase(os.path.abspath(_ows)) == os.path.normcase(
                os.path.abspath(sandbox.default_ws())):
            continue       # 默认工作空间已在上面 set_persist_path，单独扫
        _orphan_ws = os.path.join(_ows, sandbox.DATA_DIR_NAME, "active_bash.jsonl")
        sandbox.set_persist_path(_orphan_ws, _ows)
        _orphans_ws = sandbox.scan_orphans(_ows)
        if _orphans_ws:
            print(f"[bash] 工作空间 {_ows} 上次运行遗留 {len(_orphans_ws)} 条进程登记"
                  "（只列不杀，PID 可能已被复用）：")
            if _verbose:
                for _rec in _orphans_ws[:5]:
                    print(f"  - call_id={_rec.get('call_id')} pid={_rec.get('pid')} "
                          f"alive={_rec.get('alive')} cmd={str(_rec.get('command'))[:80]!r}")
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
        except Exception as e:
            diag.warn_exc("server", "关闭 HTTP 服务失败", e)

    threading.Thread(target=_shutdown_on_restart, daemon=True,
                     name="restart-shutdown").start()

    # P1 记忆固化巡检：每 6h 检查一次（首次延迟 5 分钟），异常只打日志
    def _memory_consolidate_loop() -> None:
        try:
            from .memory_consolidate import _daemon_loop
            _daemon_loop()
        except Exception as e:
            print("[memory-consolidate] 线程异常退出: %s" % e, flush=True)

    threading.Thread(target=_memory_consolidate_loop, daemon=True,
                     name="memory-consolidate").start()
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
                except Exception as e:
                    diag.warn_exc("server", "重启清理：停调度器 / 关 MCP 失败", e)
                try:
                    server.server_close()
                except Exception as e:
                    diag.warn_exc("server", "重启清理：关闭 socket 失败", e)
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
