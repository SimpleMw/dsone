from __future__ import annotations

import json
import threading
from typing import Any, Callable

from . import llm_log
from .config import TOOLS_CONFIG
from . import mcp as mcp_client
from . import skills as skills_mod
from . import tool_history as tool_hist
from . import diag
from . import worker_msgs
from .agent_text_tools import _msg_field  # 兼容字段读取助手（拆分前与主循环同文件）
from .llm import _get_model, _create_with_fallback, cache_stats, \
                  cache_stats_from_response, perf_stats, response_field, \
                  usage_field, UNFINISHED_ANSWER_PLACEHOLDER, _merge_content
from .tools import (bash_tool_schema, code_tool_schema, run_bash, run_code,
                    run_tasks_tool_schema, webfetch_tool_schema,
                    websearch_tool_schema, get_shell_label,
                    search_history_tool_schema,
                    schedule_task_tool_schema, memory_tool_schema,
                    session_tool_schema)
from .tools import (run_webfetch, run_websearch, run_search_history,
                    run_schedule_task, run_memory, run_session)


# 本轮模型调用的 KV 前缀缓存命中统计（线程局部：并行子任务各跑在自己线程里，
# 互不串台）。_stream_model_call 解析到 usage chunk 时写入，_log_llm_response
# 自动附带到日志条目，避免 8 处日志调用点逐个传参；每轮调用前清空，防止残留。
_round_cache = threading.local()

# 最终答案分片长度（非流式拿到的完整文本按此长度切片推送，模拟流式渲染）
_CHUNK_CHARS = 12




def _normalize_tool_calls(msg: Any) -> list[dict]:
    """
    把模型消息里的 tool_calls 归一化为:
        [{"id": ..., "name": ..., "arguments": "<JSON 字符串>"}, ...]
    兼容 pydantic 对象与 dict 形态；解析不了 arguments 时保留原串。
    """
    raw = _msg_field(msg, "tool_calls") or []
    out: list[dict] = []
    for tc in raw:
        fn = _msg_field(tc, "function") or {}
        name = _msg_field(fn, "name") or ""
        arguments = _msg_field(fn, "arguments") or ""
        out.append({
            "id": _msg_field(tc, "id") or "",
            "name": name,
            "arguments": arguments,
        })
    return out


def _repair_json_text(raw: str) -> str:
    """轻量修复小模型常见的 JSON 笔误（修不好返回原文，交给上层报错）。

    只修三类高频问题：
      1) 字符串字面量里的裸控制字符（最常见是直接回车而非 \\n）→ 转义为 \\uXXXX；
      2) 对象 / 数组的尾逗号 → 删除；
      3) 单引号字符串（Python repr 风格）→ 转成双引号字符串。
    单趟扫描的状态机实现，不用正则（避免转义地狱，也更容易读）。
    """
    if not isinstance(raw, str) or not raw:
        return raw
    out: list[str] = []
    i, n = 0, len(raw)
    while i < n:
        ch = raw[i]
        if ch == "'":  # 单引号字符串 → 双引号字符串
            i += 1
            buf: list[str] = []
            while i < n:
                c = raw[i]
                if c == "\\" and i + 1 < n:
                    nxt = raw[i + 1]
                    buf.append("'" if nxt == "'" else raw[i:i + 2])
                    i += 2
                    continue
                if c == "'":
                    i += 1
                    break
                buf.append(c)
                i += 1
            out.append('"' + "".join(buf).replace('"', '\\"') + '"')
            continue
        if ch == '"':  # 双引号字符串：原样拷贝，裸控制字符转义
            out.append(ch)
            i += 1
            while i < n:
                c = raw[i]
                if c == "\\" and i + 1 < n:
                    out.append(raw[i:i + 2])
                    i += 2
                    continue
                if c == '"':
                    out.append(c)
                    i += 1
                    break
                if ord(c) < 0x20:
                    out.append("\\u%04x" % ord(c))
                    i += 1
                    continue
                out.append(c)
                i += 1
            continue
        if ch == ",":  # 尾逗号：向后跳过空白，遇到 } 或 ] 则丢弃该逗号
            j = i + 1
            while j < n and raw[j] in " \t\r\n":
                j += 1
            if j < n and raw[j] in "}]":
                i += 1
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def _parse_arguments(arguments: Any) -> dict:
    """把工具调用的 arguments（JSON 字符串）解析为 dict。

    小模型常写出不合法 JSON（字符串内裸换行 / 单引号 / 尾逗号），先做一次
    轻量修复再解析；仍失败则返回 {"__parse_error__": 原因}，让调用方把
    "参数不合法"如实告知模型——而不是静默丢成空 dict（那样模型只看到
    "空命令"，不知道错在自己的格式，容易原样重试到耗尽轮数）。
    """
    if isinstance(arguments, dict):
        return arguments
    text = (arguments if isinstance(arguments, str) else "").strip()
    if not text:
        return {}
    try:
        data = json.loads(text)
        return data if isinstance(data, dict) else {}
    except (TypeError, ValueError):
        pass
    try:
        data = json.loads(_repair_json_text(text))
        return data if isinstance(data, dict) else {}
    except (TypeError, ValueError) as e:
        return {"__parse_error__": f"工具参数不是合法 JSON（{e}）"}


def _parse_error_result(arguments: dict) -> dict | None:
    """参数带 __parse_error__ 时返回统一失败结果；参数正常返回 None。"""
    err = arguments.get("__parse_error__") if isinstance(arguments, dict) else None
    if not err:
        return None
    hint = ("请修正格式后重新调用：arguments 必须是合法 JSON 对象——键和值都用双引号，"
            "字符串内的换行写成 \\n（不要直接回车），不要用单引号，末尾不要多逗号。")
    msg = f"{err}。{hint}"
    return {"ok": False, "env": get_shell_label(), "exit_code": None,
            "stdout": "", "stderr": msg, "truncated": False, "error": msg}


# 各工具的正确参数示例，仅在模型抄了占位符时回喂一次（不进 tools schema、
# 不进 system 提示词，因此不影响 compute_identity / KV 前缀）。
_PLACEHOLDER_ARG_EXAMPLES = {
    "websearch": '{"query": "2026年11月 好看的电影 推荐", "max_results": 5}',
    "webfetch": '{"url": "https://example.com/docs"}',
    "run_bash": '{"command": "pwd"}',
    "run_code": '{"runtime": "python", "code": "print(1)"}',
    "run_tasks": '{"tasks": [{"title": "子任务", "prompt": "具体要做什么"}]}',
    "orchestrate": '{"goal": "总目标：要完成什么、产出什么"}',
    "load_skill": '{"name": "技能名"}',
    "mcp_tools": '{"action": "list"}',
}


def _placeholder_arguments_result(name: str, arguments: dict) -> dict | None:
    """模型把历史占位符当工具参数照抄时，返回点破根因的纠正结果。

    走与 _parse_error_result 相同的失败分支：ok=False、duration_ms=0、
    补发 tool_result，不真正执行工具（不联网 / 不跑命令 / 不拆任务），
    也不消耗搜索轮次预算。错误信息里直接点明「你抄了占位符」并给出该工具
    的真实参数示例，让模型一轮就能自我修正，而不是连错两轮才蒙对。
    """
    if not tool_hist.is_arguments_placeholder(arguments):
        return None
    example = _PLACEHOLDER_ARG_EXAMPLES.get(
        name, '{"<该工具的必填参数>": "<真实值>"}')
    msg = (f"你把历史记录里的占位对象 {{\"_note\": ...}} 当成 {name} 的参数原样输出了。"
           "它只是上下文压缩时替换旧参数的标记，不是有效参数，里面没有任何真实字段，"
           f"禁止照抄。请重新调用 {name} 并填写真实参数，例如传 {example}。")
    return {"ok": False, "env": get_shell_label(), "exit_code": None,
            "stdout": "", "stderr": msg, "truncated": False, "error": msg}


# 工具名 → 配置 key。执行侧再看一道「本轮有效挂载」，防止模型从历史里
# 照抄已关闭的工具名绕开 schema 过滤（服务端总开关 / 本会话开关都算）。
_TOOL_CFG_KEY = {
    "run_bash": "bash", "run_code": "code", "run_tasks": "run_tasks",
    "orchestrate": "orchestrate",
    "websearch": "websearch", "webfetch": "webfetch", "load_skill": "load_skill",
    "schedule_task": "schedule_task", "memory": "memory",
    "session": "session",
}


def _disabled_tool_result(name: str, bash_cfg: dict | None) -> dict | None:
    """工具本轮未启用时返回拒绝结果；启用或旧调用方未注入映射时返回 None。

    ``bash_cfg["_tool_enabled"]`` 由 server 在装配本轮 schema 时注入，是
    「服务端总开关 && 前端本会话开关」的结果。只在模型幻觉调已关闭工具时
    触发，正常路径不产生任何额外消息，不碰 tools schema / 前缀缓存。
    """
    eff = (bash_cfg or {}).get("_tool_enabled")
    if not isinstance(eff, dict):
        return None
    key = _TOOL_CFG_KEY.get(name)
    if key is None or eff.get(key) is not False:
        return None
    msg = (f"工具 {name} 本轮未启用（服务端总开关或本会话开关已关闭），已拒绝执行。"
           "请改用当前可用的工具，或直接基于已有信息回答用户。")
    return {"ok": False, "env": get_shell_label(), "exit_code": None,
            "stdout": "", "stderr": msg, "truncated": False, "error": msg}


def _truthy(v: Any, default: bool = True) -> bool:
    """把工具参数宽松地转成布尔：缺省/None 用默认；布尔原样；
    字符串 "false"/"0"/"no"/"off"/""（忽略大小写）算 False，其余算 True
    （小模型可能把布尔写成字符串，这里一并容错）。"""
    if v is None:
        return default
    if isinstance(v, bool):
        return v
    if isinstance(v, str):
        return v.strip().lower() not in ("false", "0", "no", "off", "")
    return bool(v)


def _join_subtask_results(full: list[dict]) -> str:
    """need_summary=False 时把完整子任务结果拼接为最终答案（markdown）。
    被 max_tokens 截断的子任务在块尾带可见标记（与分栏列提示一致）。"""
    parts: list[str] = []
    for item in sorted(full, key=lambda x: x.get("index", 0)):
        title = str(item.get("title") or "子任务").strip()
        content = str(item.get("content") or "").strip() or "（该子任务未产出内容）"
        block = f"## {title}\n\n{content}"
        if item.get("truncated"):
            block += ("\n\n> ⚠️ 该子任务结果因生成长度上限（max_tokens）被截断，"
                      "内容不完整——可调大 max_tokens 后重试，或发送“继续”")
        parts.append(block)
    return "\n\n".join(parts)


# ---------- LLM 对话日志（供前端「日志面板」查看实际发给模型的内容与真实返回） ----------


def _tool_names(tools: Any) -> list[str]:
    """从 OpenAI 工具 schema 列表里取工具名（兼容缺 function 包裹的形态）。"""
    out: list[str] = []
    for t in tools or []:
        if isinstance(t, dict):
            fn = t.get("function") or {}
            name = fn.get("name") or t.get("name") or ""
            if name:
                out.append(str(name))
    return out


def _log_llm_call(sse: Callable[[dict], None], request_id: str | None,
                  loop_id: str, round_no: int, model, kwargs: dict,
                  extra: dict | None = None) -> dict:
    """登记一轮模型调用：**实际发出的完整 messages** + 调用参数。返回日志条目。"""
    params = {
        "temperature": kwargs.get("temperature"),
        "max_tokens": kwargs.get("max_tokens"),
        "tools": _tool_names(kwargs.get("tools")),
    }
    if extra:
        params.update(extra)
    return llm_log.log_event(
        sse, "llm_call",
        request_id=request_id or "", loop_id=loop_id, round=round_no,
        model=getattr(model, "model_id", "") or "",
        params=params, messages=llm_log.safe_copy(kwargs.get("messages") or []),
    )


def _log_llm_response(sse: Callable[[dict], None], call_entry: dict | None,
                      request_id: str | None, loop_id: str, round_no: int, *,
                      duration_ms: float, content: str = "", tool_calls=None,
                      finish_reason: str = "", error=None,
                      extra: dict | None = None) -> dict:
    """登记一轮模型返回：content / tool_calls（原始 arguments 字符串）/ finish_reason / 耗时。"""
    fields = {
        "request_id": request_id or "", "loop_id": loop_id, "round": round_no,
        "round_id": (call_entry or {}).get("id") or "",
        "duration_ms": int(duration_ms or 0),
        "content": content or "",
        "tool_calls": [
            {"id": tc.get("id") or "", "name": tc.get("name") or "",
             "arguments": tc.get("arguments") or ""}
            for tc in (tool_calls or [])
        ],
        "finish_reason": finish_reason or "",
        "error": str(error) if error else "",
    }
    if extra:
        fields.update(extra)
    # 自动附带本轮 KV 前缀缓存命中情况（若后端提供了字段）
    cache = getattr(_round_cache, "value", None)
    if cache:
        fields["cache"] = cache
    return llm_log.log_event(sse, "llm_response", **fields)


def _log_tool_running(sse: Callable[[dict], None], request_id: str | None,
                      loop_id: str, round_no: int, *, call_id: str, name: str,
                      arguments: dict, command: str) -> dict:
    """登记一次工具执行开始（status=running），返回日志条目供结果回填。"""
    return llm_log.log_event(
        sse, "tool_exec",
        request_id=request_id or "", loop_id=loop_id, round=round_no,
        call_id=call_id or "", name=name or "",
        arguments=arguments if isinstance(arguments, dict) else {},
        command=command or "", status="running",
    )


def _log_tool_done(sse: Callable[[dict], None], entry: dict | None,
                   request_id: str | None, loop_id: str, round_no: int, *,
                   call_id: str, name: str, arguments: dict, command: str,
                   result: dict, duration_ms) -> dict:
    """把工具执行结果回填进日志条目（status=done/failed）并推送更新后的完整条目。"""
    result = result if isinstance(result, dict) else {}
    patch = {
        "status": "done" if result.get("ok") else "failed",
        "ok": bool(result.get("ok")),
        "duration_ms": int(duration_ms or 0),
        "exit_code": result.get("exit_code"),
        "stdout": result.get("stdout") or "",
        "stderr": result.get("stderr") or "",
        "truncated": bool(result.get("truncated")),
    }
    if name not in ("run_bash", "run_code"):
        # 非执行类工具（run_tasks 等）结果结构不同，保留原始 dict 供面板渲染；
        # run_code 与 run_bash 同形（ok / stdout / stderr …），走同一套字段。
        patch["result"] = result
    if entry is None:
        return llm_log.log_event(
            sse, "tool_exec",
            request_id=request_id or "", loop_id=loop_id, round=round_no,
            call_id=call_id or "", name=name or "",
            arguments=arguments if isinstance(arguments, dict) else {},
            command=command or "", **patch,
        )
    entry.update(patch)
    llm_log.emit(sse, entry)
    return entry



def _build_sub_tools(bash_cfg: dict | None,
                     skills_ctx: dict | None = None,
                     mcp_discovery: bool = False) -> list[dict] | None:
    """组装 run_tasks 子任务可用的工具 schema 列表。

    子任务继承顶层开启的 bash / websearch / webfetch / load_skill / MCP 工具，但**不含
    run_tasks**（防止递归拆分）。MCP 与父循环保持同一模式：按需发现时只挂
    1 个元工具，否则全量直挂（同源同序，走进程内缓存）。
    load_skill 与父循环共用同一份 skills_ctx（工作空间 + 全局技能目录）。
    都没有返回 None（子任务退回纯生成）。
    """
    subs: list[dict] = []
    if bash_cfg and bash_cfg.get("enabled"):
        subs.append(bash_tool_schema())
    if TOOLS_CONFIG.get("code", {}).get("enabled"):
        subs.append(code_tool_schema())
    if TOOLS_CONFIG.get("websearch", {}).get("enabled"):
        subs.append(websearch_tool_schema())
    if TOOLS_CONFIG.get("webfetch", {}).get("enabled"):
        subs.append(webfetch_tool_schema())
    if TOOLS_CONFIG.get("search_history", {}).get("enabled"):
        subs.append(search_history_tool_schema())
    if skills_ctx:
        subs.append(skills_mod.load_skill_tool_schema())
    if mcp_discovery:
        subs.append(mcp_client.discovery_tool_schema())
    else:
        subs += mcp_client.get_schemas()
    return subs or None


def _execute_tool(name: str, arguments: dict, bash_cfg: dict | None,
                  cwd: str | None,
                  on_progress: Callable[[float], None] | None = None,
                  on_live: Callable[[str, str], None] | None = None,
                  call_id: str | None = None,
                  req_id: str | None = None,
                  task_index: int | None = None,
                  skills_ctx: dict | None = None,
                  worker_sender: str | None = None,
                  worker_bb=None,
                  custom_handler=None) -> dict:
    """按名称分发执行工具（run_bash / websearch / webfetch / load_skill / MCP）。

    custom_handler: 可选 callable(name, arguments) -> dict | None。非 None 且
    返回非 None 时，优先于内置分发执行（swarm 的 swarm_plan / swarm_mention
    等专属工具走这里，不污染内置工具表）。返回 None 则继续走内置分发。
    """
    if custom_handler is not None:
        try:
            r = custom_handler(name, arguments)
        except Exception as e:  # noqa: BLE001
            r = {"ok": False, "error": "custom_handler 异常：" + str(e)}
        if r is not None:
            return r
    if mcp_client.is_discovery_tool(name):
        # 按需发现：list 列工具 / describe 查参数 / call 调真实 MCP 工具。
        # 无论元工具被父循环还是子任务调用，都走同一入口。
        args = arguments.get("arguments")
        return mcp_client.dispatch_discovery(
            str(arguments.get("action") or "list"),
            str(arguments.get("query") or ""),
            str(arguments.get("name") or ""),
            args if isinstance(args, dict) else {})
    if name == "send_message":
        # worker 间通信（orchestrate 专用）：直连目标 worker 的引导邮箱，
        # 不经 supervisor 中转；审计留痕写黑板 events。
        return worker_msgs.handle_send(
            str(arguments.get("target") or ""),
            str(arguments.get("content") or ""),
            sender_tid=worker_sender, bb=worker_bb)
    if name == "bb_write":
        # worker 写黑板键值对（orchestrate 专用；worker_bb 为空时工具报错）
        return worker_msgs.handle_bb_write(
            str(arguments.get("key") or ""),
            str(arguments.get("value") or ""), bb=worker_bb)
    if name == "load_skill":
        # 技能按需加载：读 SKILL.md 正文或附件，路径被 skills.py 锁死在技能目录内。
        # action=create 走 create_skill：模型自生成技能（L2 闭环最小入口），
        # 同名拒绝、名称与 frontmatter 必须一致，复用 install_skill 的安全限制。
        return skills_mod.call_tool(
            skills_ctx,
            str(arguments.get("name") or ""),
            arguments.get("file") or None,
            action=str(arguments.get("action") or "") or None,
            content=str(arguments.get("content") or ""),
            files=arguments.get("files") if isinstance(arguments.get("files"), dict) else None,
            scope=str(arguments.get("scope") or "global"))
    if mcp_client.is_mcp_tool(name):
        # 外部 MCP 工具：连接/发现已在 schema 装配阶段完成，这里只做 tools/call。
        # 失败一律转成带 ok=False 的 dict 回喂模型，绝不把异常抛到 SSE 外层。
        return mcp_client.call_tool(name, arguments)
    if name == "run_bash":
        command = str(arguments.get("command") or "")
        cfg = dict(bash_cfg or {})
        # 工作空间根（server 注入到 bash_cfg["_workspace_root"]）：决定进程登记
        # 写进哪个工作空间的持久化文件，多工作空间并发时互不串扰。
        ws_root = (bash_cfg or {}).get("_workspace_root")
        timeout = arguments.get("timeout")
        if isinstance(timeout, int) and timeout > 0:
            cfg["timeout_seconds"] = timeout
        # command_type 是模型对「这条命令属于哪种语法」的声明；不传时由
        # tools.infer_command_type() 自动识别并找对应执行环境。
        ctype = arguments.get("command_type")
        shell_alias = arguments.get("shell")
        return run_bash(command, cfg=cfg, cwd=cwd, on_progress=on_progress,
                        on_live=on_live,
                        call_id=call_id, req_id=req_id, task_index=task_index,
                        command_type=(str(ctype) if ctype else None),
                        shell=(str(shell_alias) if shell_alias else None),
                        workspace=ws_root)
    if name == "run_code":
        # 复用 bash_cfg（权限 / 黑名单 / diff 根 / 审批回调都在里面），只把
        # 代码工具自己的超时与输出上限覆盖上去；执行内核仍是 run_bash。
        cfg = dict(bash_cfg or {})
        code_cfg = TOOLS_CONFIG.get("code") or {}
        if code_cfg.get("timeout_seconds"):
            cfg["timeout_seconds"] = code_cfg["timeout_seconds"]
        if code_cfg.get("max_output_chars"):
            cfg["max_output_chars"] = code_cfg["max_output_chars"]
        return run_code(
            str(arguments.get("runtime") or ""),
            code=(str(arguments["code"]) if arguments.get("code") is not None
                  else None),
            file=(str(arguments["file"]) if arguments.get("file") else None),
            args=(str(arguments["args"]) if arguments.get("args") else None),
            cfg=cfg, cwd=cwd, on_progress=on_progress, on_live=on_live,
            call_id=call_id, req_id=req_id, task_index=task_index)
    if name == "websearch":
        # 网页搜索：安全参数以服务端 TOOLS_CONFIG 为准（不接受前端覆盖），
        # 仅允许模型用参数覆盖 max_results（且被 run_websearch 内部再夹取）。
        query = str(arguments.get("query") or "")
        cfg = dict(TOOLS_CONFIG.get("websearch") or {})
        max_results = arguments.get("max_results")
        if isinstance(max_results, int) and max_results > 0:
            cfg["max_results"] = max(1, min(max_results, 10))
        return run_websearch(query, cfg=cfg, on_progress=on_progress)
    if name == "webfetch":
        # 网页抓取：安全参数（超时 / 体积 / 跳转 / 内网开关）只认服务端配置；
        # 模型最多能把 max_chars 调小，不能放宽上限把长页面灌满上下文。
        url = str(arguments.get("url") or "")
        cfg = dict(TOOLS_CONFIG.get("webfetch") or {})
        max_chars = arguments.get("max_chars")
        if isinstance(max_chars, int) and max_chars > 0:
            cap = int(cfg.get("max_chars") or 12000)
            cfg["max_chars"] = max(200, min(max_chars, cap))
        return run_webfetch(url, cfg=cfg, on_progress=on_progress)
    if name == "search_history":
        # 跨会话历史检索：结果数上限以服务端配置为准，模型只能调小（夹取 1~20）。
        query = str(arguments.get("query") or "")
        cfg = dict(TOOLS_CONFIG.get("search_history") or {})
        max_results = arguments.get("max_results")
        if isinstance(max_results, int) and max_results > 0:
            cfg["max_results"] = max(1, min(max_results, 20))
        return run_search_history(query, cfg=cfg, on_progress=on_progress)
    if name == "schedule_task":
        # 定时任务管理：工作空间 / 当前会话 / 任务数上限由 server 注入 bash_cfg
        return run_schedule_task(arguments,
                                 ctx=bash_cfg.get("_schedule_ctx") or {})
    if name == "memory":
        # 长期记忆：参数上限以服务端配置为准（tools.py 内做钳制）
        return run_memory(arguments, cfg=dict(TOOLS_CONFIG.get("memory") or {}))
    if name == "session":
        # 会话管理：工作空间根由 server 注入 bash_cfg
        return run_session(arguments,
                           ctx=bash_cfg.get("_session_ctx") or {})
    return {"ok": False, "error": f"未知工具：{name}", "env": get_shell_label(),
            "exit_code": None, "stdout": "", "stderr": f"未知工具：{name}",
            "truncated": False}



def _assistant_message(msg: Any, content: str, tool_calls: list[dict]) -> dict:
    """构造 OpenAI 协议的 assistant 消息（带 tool_calls，供下一轮上下文使用）。"""
    return {
        "role": "assistant",
        "content": content,
        "tool_calls": [
            {
                "id": tc["id"],
                "type": "function",
                "function": {"name": tc["name"], "arguments": tc["arguments"]},
            }
            for tc in tool_calls
        ],
    }


def _push_text(sse: Callable[[dict], None], text: str,
               event_type: str = "delta") -> None:
    """
    把完整文本分片推送（前端渲染逻辑与流式一致）。

    event_type="delta"     → 最终答案（正常对话渲染）
    event_type="reasoning" → 工具轮中的模型思考（折叠块展示）

    仅用于**非流式降级路径**（流式失败重试、对象形态响应）；
    流式主路径下文本由 _stream_model_call 逐 chunk 实时推送，不走这里。
    """
    if not text:
        return
    for i in range(0, len(text), _CHUNK_CHARS):
        sse({"type": event_type, "content": text[i:i + _CHUNK_CHARS]})


def _accum_tool_call_frag(tc_frags: dict, tc: Any) -> None:
    """
    归集一条流式 tool_call 分片（OpenAI 流式协议）。

    分片规律（llama.cpp / OpenAI 一致）：
      首片  {"index":0, "id":"...", "type":"function",
             "function":{"name":"run_tasks","arguments":"{"}}
      后续  {"index":0, "function":{"arguments":"\"tasks\":"}}   # 只有参数片段
    归集策略：id/name 首片完整值优先（服务端若重复发送累积值则取最新），
    arguments 一律拼接。
    """
    idx = _msg_field(tc, "index")
    if not isinstance(idx, int):
        idx = len(tc_frags)  # 少数服务端不下发 index：按到达顺序归并
    frag = tc_frags.setdefault(idx, {"id": "", "name": "", "arguments": ""})
    tcid = _msg_field(tc, "id")
    if tcid:
        if not frag["id"] or tcid.startswith(frag["id"]):
            frag["id"] = tcid
        elif not frag["id"].startswith(tcid):
            frag["id"] += tcid
    fn = _msg_field(tc, "function") or {}
    fname = _msg_field(fn, "name")
    if fname:
        if not frag["name"] or fname.startswith(frag["name"]):
            frag["name"] = fname
        elif not frag["name"].startswith(fname):
            frag["name"] += fname
    fargs = _msg_field(fn, "arguments")
    if fargs:
        frag["arguments"] += fargs


def _stream_model_call(model, kwargs: dict, *,
                       sse: Callable[[dict], None],
                       stop_event=None,
                       reasoning_budget: int | None = None,
                       force_disable_thinking: bool = False,
                       disable_thinking_override: bool | None = None) -> dict:
    """
    流式调用模型：content 分片**实时**经 sse 以 delta 事件推送、
    reasoning_content 分片实时以 reasoning 事件推送（思考折叠块），
    前端边生成边显示；tool_calls 分片归集，流结束后统一返回。

    返回 dict:
        content       —— 本轮完整文本（可能为空，如纯工具轮）
        reasoning     —— 本轮完整思考文本（reasoning_content 累积，可能为空）
        tool_calls     —— [{"id","name","arguments"(JSON 字符串)}]，已归集
        finish_reason  —— "stop" / "tool_calls" / "length" 等（截断判断用）
        pushed         —— 是否已有文本推给前端（True 时调用方不可再降级
                          重试，否则前端会重复渲染同一段内容）
        error          —— 流式过程中的异常（不 raise，交给调用方决策）

    异常语义：创建流失败 / 迭代中断都收进 error；pushed=False 表示尚未推送
    任何内容，调用方可安全降级为非流式重试。
    """
    stream = None
    content_parts: list[str] = []
    reasoning_parts: list[str] = []
    tc_frags: dict[int, dict] = {}
    finish_reason = None
    pushed = False
    unfinished = False   # 本轮是否只产出了思考 / 半成品（主循环据此走旁路）
    err = None
    _round_cache.value = None  # 每轮先清空，避免沿用上一轮的命中数据
    # usage 与 timings 可能分处不同 chunk，收集完后统一发一次 usage 事件
    last_usage = None
    last_timings = None
    try:
        # include_usage：让最后一个 chunk 带上 usage（含 prompt_cache_hit_tokens /
        # prompt_cache_miss_tokens），用于统计 KV 前缀缓存命中率
        stream = _create_with_fallback(
            model.client,
            kwargs | {"stream": True, "stream_options": {"include_usage": True}},
            reasoning_budget=reasoning_budget,
            force_disable_thinking=force_disable_thinking,
            disable_thinking_override=disable_thinking_override,
        )
        for chunk in stream:
            if stop_event is not None and stop_event.is_set():
                break  # 用户停止：立即退出，finally 关闭底层流
            usage = _msg_field(chunk, "usage")
            if usage is not None:
                last_usage = usage
            timings = response_field(chunk, "timings")
            if timings is not None:
                last_timings = timings
            choices = _msg_field(chunk, "choices") or []
            if not choices:
                continue  # usage-only chunk（无 choices）
            choice = choices[0]
            fr = _msg_field(choice, "finish_reason")
            if fr:
                finish_reason = fr
            delta = _msg_field(choice, "delta")
            if delta is None:
                continue
            c = _msg_field(delta, "content")
            if c:
                content_parts.append(c)
                sse({"type": "delta", "content": c})
                pushed = True
            rc = _msg_field(delta, "reasoning_content")
            if rc:
                # thinking 开启：实时推 reasoning 事件（前端思考折叠块 + server 落盘）。
                # 不能只收集不推送——旧写法在有 tool_calls 时会把整段思考丢掉，
                # 用户只看到一串 bash 卡片和最后的结论。
                reasoning_parts.append(rc)
                sse({"type": "reasoning", "content": rc})
                pushed = True   # 已有产出，中途失败不得整轮重放
            # 不要 continue：部分实现会在同一 delta 里同时带正文尾部与 tool_calls 首片
            tcs = _msg_field(delta, "tool_calls") or []
            if tcs:
                pushed = True   # 工具调用分片已开始归集，重放会重复/丢失参数
            for tc in tcs:
                _accum_tool_call_frag(tc_frags, tc)
    except Exception as e:  # noqa: BLE001
        err = e
    finally:
        if stream is not None:
            try:
                stream.close()
            except Exception as e:
                diag.warn_exc("agent", "关闭 LLM 流失败", e)

    if last_usage is not None or last_timings is not None:
        cache = cache_stats_from_response(last_usage, timings=last_timings)
        usage_obj = {
            "input_tokens": usage_field(last_usage, "prompt_tokens") or 0,
            "output_tokens": usage_field(last_usage, "completion_tokens") or 0,
        }
        if cache:
            _round_cache.value = cache
            usage_obj["cache"] = cache
        perf = perf_stats(last_timings)
        if perf:
            usage_obj["perf"] = perf
        sse({"type": "usage", "usage": usage_obj})

    content = "".join(content_parts)
    reasoning = "".join(reasoning_parts)
    tool_calls = [
        {"id": f["id"] or ("call_%d" % idx), "name": f["name"],
         "arguments": f["arguments"]}
        for idx, f in sorted(tc_frags.items())
        if f["name"] or f["arguments"]
    ]
    if not content and not tool_calls and reasoning:
        # 预算被思考耗光、一个正文字都没吐：思考已实时推 reasoning 事件，
        # 这里只推短占位，避免把整段 thinking 当答案塞进 messages / 落盘
        # （与 stream_llm 的策略一致）。全文仍在思考折叠块里可见。
        content = UNFINISHED_ANSWER_PLACEHOLDER
        sse({"type": "delta", "content": content})
        pushed = True
        unfinished = True
    return {"content": content, "reasoning": reasoning,
            "tool_calls": tool_calls,
            "finish_reason": finish_reason, "pushed": pushed, "error": err,
            "unfinished": unfinished,
            "cache": getattr(_round_cache, "value", None)}

