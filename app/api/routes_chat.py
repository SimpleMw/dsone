"""对话域：plan / tasks / chat / SSE 回放 / cancel / restart / bash_stop。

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
    threading.Thread(target=api_turn.run_turn, args=(self, turn), daemon=True,
                     name=f"turn-{req_id[:8]}").start()
    # 本请求线程转为观看通道：实时跟随（刷新后由前端走 stream 端点）
    self._stream_turn(turn, 0)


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


def _handle_bash_stop(self):
    payload = self._read_json()
    call_id = (payload.get("call_id") if isinstance(payload, dict) else None) or ""
    if not call_id:
        self._json_error(400, "call_id 必填")
        return
    ok = kill_bash(call_id)
    self._json(200, {"ok": ok, "call_id": call_id})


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
    # 重启感知 B：推「开始重启」卡片（daemon 线程，失败不影响重启流程）
    try:
        notify.notify_restart_starting(INSTANCE_ID, os.getpid())
    except Exception:
        pass

    base_dir = PROJECT_ROOT
    env = dict(os.environ)
    # 重启链上彻底丢弃 CHAT_HOST：本进程环境里可能带着历史污染值
    # （旧代码 setdefault 固化过 127.0.0.1），一律由 restart_watchdog
    # 按默认值（0.0.0.0）决定新实例监听地址。
    env.pop("CHAT_HOST", None)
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
        # 杀掉，run_turn 的 finally（save_context 落盘）永远没机会跑，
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
