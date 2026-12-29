"""
Agent 工具调用循环（ReAct 式 function calling）。

工作方式：
  1. 带 tools 调用模型（**流式**：模型边生成、前端边显示——修复本地大模型
     长时间无输出、结果一次性出现的问题；tool_calls 分片在流结束后归集）；
  2. 若模型返回 tool_calls → 逐个执行工具，把结果以 OpenAI 协议的 role=tool
     消息追加进上下文，继续下一轮。工具分两类：
       · run_bash：执行 shell 命令（同一轮多个调用并发执行）；
       · run_tasks：**任务拆分**——模型判断需求可拆成多个独立子任务时一次给出
         清单，后端按 group 并行/分批执行（每个子任务各自再跑一个 agent loop），
         全部结果交回模型做综合回答。子任务事件带 task_index，前端分栏展示。
         两条防浪费约束：① 整个请求只允许真正执行一次拆分（模型再次调用
         run_tasks 会被劝退，绝不整组重跑）；② 模型可传 need_summary=false
         声明“各子任务结果即交付物”，此时跳过汇总调用，结果直接拼接为最终答案；
  3. 若模型直接给出文本（无 tool_calls）→ 即最终答案，
     流式期间已分片推给前端（前端按普通 delta 渲染，体验与流式一致）；
  4. 最终答案达到生成长度上限（finish_reason=length，即 max_tokens 截断）→
     只标记 truncated 下发前端，由用户显式发送「继续」走标准 chat 路径。
     自动续写代码路径保留但默认关闭（AGENT_MAX_CONTINUE=0，
     与 /api/tasks 的 TASK_MAX_CONTINUE 同策）：实测续写轮照样开 thinking、
     还把几万字符半成品塞回上下文，常常连续 3 轮空转，延迟翻倍却救不回答案；
     业界主流也是「只给截断信号、由客户端决定」。把常量改回 3 即可恢复旧行为：
     把已生成文本作为 assistant 消息入上下文，追一条"紧接上文续写、不要重复"
     的指令再调模型（不带 tools），仍不完整则标记 truncated。
  5. max_rounds = 本次请求的**轮数保险丝**，不是「工具执行次数」，也不是
     「卡住换方式」的开关（2026-11-19 拆开）。每轮可并发跑多条 run_bash；
     轮数将尽但近期有进展时按 tools.bash.stall_* 自动续期，正常多步改动
     不再被固定天花板腰斩。只有确认不再续期的最后一轮才禁用工具并追加
     收尾指令 → 正常 completed。
  6. 停滞检测（app/stall.py）：每轮算「进展签名」，连续 N 轮无进展才在**当轮
     tool 结果**里注入换策略引导、必要时拦下与上一轮完全相同的命令；有进展
     立即清零。给人的提醒走 stall_warning / budget_extended SSE 旁路。
     tool 结果里的 rounds_left 按动态预算计算；循环真走满才做一次不带 tools
     的总结调用，并在总结推送之后发 agent_end(max_rounds)。

事件协议（通过 sse 回调推送，前端 /api/chat 的 SSE 消费）：
    所有事件都额外带 "round": n（当前轮号，从 1 起），由 _attach_round 在 sse
    出口统一注入；纯展示字段，不进 messages / tools schema / compute_identity。
    前端据此把本轮思考与本轮工具卡片装进同一个 .trace-round 分组容器。
    {"type": "reasoning",     "content": "..."}   # thinking 的 reasoning_content 实时分片；
                                                   # 非流式降级路径下也用于工具轮正文/思考
    {"type": "delta",         "content": "..."}   # 最终答案文本（流式分片）
    {"type": "delta_retract", "content": "..."}   # 工具轮：流式期间误按答案推送的
                                                   # 文本撤回，前端改入思考块
    {"type": "tool_call",     "name": "run_bash"|"run_tasks"|"websearch"|"webfetch", "arguments": {...},
                              "call_id": "...", "command": "...", "at": "ISO 时间"}
                              # command 仅 bash 有值；websearch 的关键词在 arguments.query，
                              # webfetch 的网址在 arguments.url
    {"type": "tool_result",   "name": "...", "result": "<JSON 字符串>",
                              "ok": bool, "duration_ms": int}
    {"type": "tool_progress", "call_id": "...", "elapsed": 秒}   # 长命令心跳
    {"type": "agent_continue", "round": n}        # 自动续写中（默认关闭，仅常量 >0 时出现）
    {"type": "stall_warning",  "round": n, "streak": k, "repeated": ["..."]}
                              # 连续 k 轮无进展；已回喂模型换策略引导（纯 UI 旁路）
    {"type": "budget_extended","round": n, "added": m, "budget": b, "extensions_used": x}
                              # 有进展且预算将尽 → 自动续 m 轮（纯 UI 旁路）
    {"type": "agent_end",     "reason": "completed"|"max_rounds"|"stopped",
                              "truncated": bool,   # 最终答案仍被长度上限截断（续写预算用尽）
                              "continue_rounds": int}  # 本次自动续写轮数（0 = 未续写）
    {"type": "error",         "message": "..."}
    {"type": "usage",         "usage": {"input_tokens": int, "output_tokens": int,
                                        "cache": {"hit_tokens", "miss_tokens", "hit_ratio"},
                                        "perf": {"gen_tokens_per_second", "prefill_tokens_per_second"}}}
                              # 后端返回命中口径时附带 cache；llama.cpp 系返回 timings
                              # 时附带服务端实测速度。流式期间前端按 delta 自行估算实时速度
    {"type": "llm_log",       "entry": {...}}   # 对话日志（内存环形缓冲，见 app/llm_log.py）：
                                                   # 每轮实际发出的 messages、模型返回、
                                                   # 工具执行结果——前端「日志面板」消费

任务拆分（run_tasks）专属事件（均带 task_index，前端按并行任务分栏渲染）：
    {"type": "tasks_plan",    "tasks": [{title, instruction, group}...],
                              "prompt": "<用户原始需求>"}
    {"type": "task_start",    "index": i, "task_index": i, "total": n, "group": g,
                              "task": {title, instruction},
                              "msg_id": "<子任务助手消息id>", "user_msg_id": "<子任务用户消息id>"}
    {"type": "delta"/"reasoning"/"tool_call"/"tool_result"/"tool_progress"/"task_continue"/"agent_continue"/"context"/"usage",
                              "task_index": i, ...}   # 子任务内部事件
    {"type": "task_done",     "index": i, "task_index": i, "content": "...",
                              "stopped": bool, "truncated": bool}
注意：task_start / task_done 由 run_subtasks 用主 sse 直接发出，必须显式带 task_index——
      否则前端 handleChunk 的路由（agent 模式 /api/chat）会因 obj.task_index==null 丢弃，
      抽屉任务卡与分栏列会永远停在"待执行"。/api/tasks 路径（app/server.py）同理。

用法：
    from app.agent_loop import run_agent_loop

    run_agent_loop(messages, config, sse=send, stop_event=ev,
                   tools=[bash_tool_schema()], bash_cfg=cfg, cwd=folder)
"""
from __future__ import annotations

import datetime
import html
import json
import re
import threading
import time
import uuid
from typing import Any, Callable

from .config import DEFAULT_CONFIG  # noqa: F401  （保留导入，便于调用方统一取配置）
from .config import TOOLS_CONFIG
from . import llm_log
from . import mcp as mcp_client
from . import skills as skills_mod
from . import tool_history as tool_hist
from . import file_diff
from . import steering as steer_mod
from . import worker_msgs
from . import stall as stall_mod
from . import diag
from .llm import (_get_model, _create_with_fallback, cache_stats,
                  cache_stats_from_response, perf_stats, response_field,
                  usage_field, UNFINISHED_ANSWER_PLACEHOLDER, _merge_content)
from .tasks import normalize_agent_tasks
from .tools import (bash_tool_schema, code_tool_schema, run_bash, run_code,
                    run_tasks_tool_schema, webfetch_tool_schema,
                    websearch_tool_schema, get_shell_label,
                    search_history_tool_schema,
                    schedule_task_tool_schema, memory_tool_schema)
from .tools import (run_webfetch, run_websearch, run_search_history,
                    run_schedule_task, run_memory)
from .workspace import save_agent_history

# 本轮模型调用的 KV 前缀缓存命中统计（线程局部：并行子任务各跑在自己线程里，
# 互不串台）。_stream_model_call 解析到 usage chunk 时写入，_log_llm_response
# 自动附带到日志条目，避免 8 处日志调用点逐个传参；每轮调用前清空，防止残留。
_round_cache = threading.local()

# ---- 首轮强制工具调用（提示词的硬兜底）----
# 实测：bonsai-27b + disable_thinking + temperature 0.7 下，即使 system 里写死了
# 「执行类请求本轮第一个动作必须是工具调用」，模型仍会 finish_reason=stop
# 直接编出「已修改并验证」。llama.cpp 支持 tool_choice="required"（实测 HTTP 200
# 且返回 tool_calls），因此对本轮首轮 + 动作类意图强制至少调用一次工具，
# 之后各轮恢复 auto，不影响正常的「拿结果 → 写结论」流程。
_ACTION_RE = re.compile(
    r"(执行|运行|跑一下|跑一遍|测试|测一下|验证|复测|检查|查看|读取|读一下|打开|列出|"
    r"改成|修改|写入|写成|新建|创建|删除|安装|查一下|找一下|搜索|"
    r"文件内容|桌面|目录|路径|命令|脚本|环境|版本|状态)")


def _force_first_tool_call(prompt: str) -> bool:
    """仅当配置开启、且本轮需求命中「动作 / 本机对象」时才强制首轮调工具。"""
    if (TOOLS_CONFIG.get("bash") or {}).get("force_tool_call_on_action") is False:
        return False
    return bool(prompt) and bool(_ACTION_RE.search(prompt))

# 工具调用最大轮数（超过即收尾，防止模型反复调工具不收敛）
DEFAULT_MAX_ROUNDS = 8

# 最终答案分片长度（非流式拿到的完整文本按此长度切片推送，模拟流式渲染）
_CHUNK_CHARS = 12

# 长命令心跳间隔（秒）：命令执行超过该间隔就推送一次 tool_progress
_PROGRESS_INTERVAL = 5

# run_tasks：单次拆分的子任务数量上限（防止模型过度发散）
MAX_SUBTASKS = 6
# run_tasks：回喂给父级模型的单条子任务结果长度上限（字符）
SUBTASK_RESULT_CHARS = 1500

# 最终答案被 max_tokens 截断时的自动续写轮数上限（与 server 的 TASK_MAX_CONTINUE 同策）。
# 默认 0 = 关闭自动续写，只下发 truncated 标记，由用户显式发送「继续」。
# 关闭原因（2026-11-19 会话实测）：thinking 开启时续写轮不关思考、预算又被
# 3.9 万字符半成品挤占，连续 3 轮空转没产出一句结论；用户手动发「继续」反而
# 立刻恢复。加上逐请求 reasoning_budget_tokens 后，答案被思考挤光的情况基本
# 不会再发生。代码路径完整保留，改回 3 即可恢复旧行为（回滚零成本）。
AGENT_MAX_CONTINUE = 0

# 任务执行时“达到 max_tokens 上限自动续写”的最大轮数。
# 默认 0 = 关闭自动续写：只标记 truncated，由前端提示用户显式发送「继续」。
# 与 agent_loop.AGENT_MAX_CONTINUE 同策（2026-11-19 实测续写在 thinking 开启
# 时容易连续空转）。代码路径保留，改回 3 即可恢复旧行为：每轮把已生成内容
# 追加进上下文再要模型接着写，达到上限仍被截断则标记 truncated。
TASK_MAX_CONTINUE = 0

# 最后一轮（禁用工具后）追加给模型的收尾指令。追加在 work 之后只影响本轮
# 调用，不写回存盘历史；前缀仍与上一轮逐 token 一致。
_LAST_ROUND_PROMPT = (
    "【系统提示】这是本次请求的最后一次模型调用，工具已禁用，不能再执行命令。"
    "请基于上面已执行的步骤与结果直接给出最终答案：结论先行，说明已完成什么、"
    "结果是什么，若有未完成事项一并列出。不要再说『接下来我会调用某工具』。"
)

# 续写指令：紧接上文写完，明确禁止重复/总结/解释（否则模型爱把已输出内容重述一遍）
_CONTINUE_PROMPT = (
    "上一条回答因长度上限被截断。请紧接上文剩余部分继续写完："
    "不要重复已输出的任何内容，不要总结，不要解释，直接续写结尾；"
    "若上文实际已完整则只输出一个空格。"
)


def _msg_field(msg: Any, name: str, default: Any = None) -> Any:
    """兼容 pydantic 对象 / dict 两种形态取字段。"""
    if isinstance(msg, dict):
        return msg.get(name, default)
    return getattr(msg, name, default)


# 文本形态 tool_call 的兜底解析（小模型不走 function calling 协议时会出现）。
# 纯字符串切片实现，不用正则——避免转义地狱，也更容易读。
# 实测背景：xxs-128k 多轮工具循环后（第 5 轮）退化成该文本格式，若不兜底，
# 原始标记会被当最终答案推给用户，"探测项目"这类任务看起来就是失败的。

# 标记常量用拼接写出（避免源码里出现完整 tool_call 字面量）
_TC_OPEN = "<" + "tool_call" + ">"
_TC_CLOSE = "</" + "tool_call" + ">"
_PM_OPEN = "<" + "parameter"
_PM_CLOSE = "</" + "parameter" + ">"

# Qwen 系还会把调用写成 <function_calls><invoke name=...>...</invoke>
# </function_calls>。旧实现只认 <tool_call>，这类纯工具调用文本会被当成
# 最终答案原样落盘（2026-11-21 会话实测 521 字符的收尾轮）。
_FC_OPEN = "<" + "function_calls" + ">"
_FC_CLOSE = "</" + "function_calls" + ">"
_IV_OPEN = "<" + "invoke"
_IV_CLOSE = "</" + "invoke" + ">"

# 剥离顺序：外层容器先整段丢掉，避免留下空壳标签。
_TEXT_TOOL_BLOCKS = ((_FC_OPEN, _FC_CLOSE),
                     (_TC_OPEN, _TC_CLOSE),
                     (_IV_OPEN, _IV_CLOSE))


def _has_text_tool_markers(content: str) -> bool:
    """正文里是否带文本形态的工具调用容器标记。

    只认两个完整容器开标记（`<tool_call>` / `<function_calls>`）：它们几乎不会
    出现在正常答案里。`<invoke` 前缀太短（`<invoke_something>` 之类也会命中），
    不参与半成品判定，只在 `_strip_text_tool_calls` 里按配对闭标记剥离。
    """
    return bool(content) and (
        _TC_OPEN in content or _FC_OPEN in content)


def _tag_attr(text: str, tag: str) -> str:
    """取 tag 属性里的名字（tag=xxx 或 tag name=xxx 两种写法），找不到返回 ""。"""
    s = text.find("<" + tag)
    if s < 0:
        return ""
    e = text.find(">", s)
    if e < 0:
        return ""
    head = text[s + len(tag) + 1:e].strip()
    if head.startswith("="):
        head = head[1:].strip()
    elif head.startswith("name="):
        head = head[len("name="):].strip()
    return head.strip('"').strip("'")


def _collect_text_parameters(body: str, args: dict) -> None:
    """把 <parameter=key>值</parameter> / <parameter name=key>值</parameter>
    收集进 args；值可能被模型做过 HTML 转义（&quot; / &amp;），反转义回原文。"""
    k = 0
    while True:
        ps = body.find(_PM_OPEN, k)
        if ps < 0:
            break
        pe = body.find(">", ps)
        if pe < 0:
            break
        ce = body.find(_PM_CLOSE, pe)
        if ce < 0:
            break
        key = _tag_attr(body[ps:pe + 1], "parameter")
        if key:
            args[key] = html.unescape(body[pe + 1:ce].strip())
        k = ce + len(_PM_CLOSE)


def _extract_text_tool_calls(content: str) -> list[dict]:
    """从文本输出中兜底解析工具调用（小模型不用 function calling 协议时）。

    兼容三类容器：
      * `<tool_call>...</tool_call>`：body 可为 JSON，或 `<function=name>` /
        `<function name=name>` 配 `<parameter=key>` / `<parameter name=key>`；
      * `<function_calls>` 包住的 `<invoke name=name>`，参数写在
        `<parameter name=key>值</parameter>` 里（Qwen 系常见）；
      * 单独出现的 `<invoke name=name>`。
    返回与结构化 tool_calls 同构的列表（arguments 为 JSON 字符串）。
    """
    out: list[dict] = []
    rest = content or ""
    n = 0
    # (开标记, 闭标记, 名字是否写在开标签上, 开标签 tag 名)
    blocks = ((_TC_OPEN, _TC_CLOSE, False, ""),
              (_IV_OPEN, _IV_CLOSE, True, "invoke"))
    for opener, closer, name_on_open, open_tag in blocks:
        pos = 0
        while True:
            s = rest.find(opener, pos)
            if s < 0:
                break
            gt = rest.find(">", s)
            if gt < 0:
                break
            e = rest.find(closer, gt)
            if e < 0:
                break
            body = rest[gt + 1:e].strip()
            pos = e + len(closer)
            name, args = "", {}
            if body.startswith("{"):
                try:
                    data = json.loads(body)
                    name = str(data.get("name") or "")
                    raw = data.get("arguments")
                    args = raw if isinstance(raw, dict) else _parse_arguments(raw)
                except (TypeError, ValueError):
                    name, args = "", {}
            if not name and name_on_open:
                name = _tag_attr(rest[s:gt + 1], open_tag)
            if not name:
                name = _tag_attr(body, "function")
            _collect_text_parameters(body, args)
            if name:
                out.append({"id": "call_text_%d" % n, "name": name,
                            "arguments": json.dumps(args, ensure_ascii=False)})
                n += 1
    return out


def _strip_text_tool_calls(content: str) -> str:
    """清掉文本里的工具调用块，避免存入上下文后模型下一轮继续模仿该格式。

    未闭合的块（回答被 max_tokens 截断时常见）也一并丢弃：从第一个开标记
    起直到结尾都是半截计划，不是给用户的结论。旧实现只认 `<tool_call>`，
    两万多字符的 `<function=...>` 残片、以及 `<function_calls>` 纯调用文本
    都会整段留在答案里。
    """
    raw = content or ""
    if not raw:
        return ""
    if not _has_text_tool_markers(raw):
        # 单独出现的 <invoke ...>...</invoke>（没有外层容器）仍要剥，但要求
        # 闭标记配对：孤立的 "<invoke" 可能只是普通文本，不能整段丢弃。
        if not (_IV_OPEN in raw and _IV_CLOSE in raw):
            return raw
    stripped = raw
    for opener, closer in _TEXT_TOOL_BLOCKS:
        if opener == _IV_OPEN and closer not in stripped:
            continue
        parts: list[str] = []
        rest = stripped
        while True:
            s = rest.find(opener)
            if s < 0:
                parts.append(rest)
                break
            parts.append(rest[:s])
            e = rest.find(closer, s)
            if e < 0:
                # 未闭合：开标记可能是被截断的工具调用，也可能是正文里引用的
                # 标记。真实调用容器内必带 <parameter>/<invoke> 结构；没有则
                # 视为引用，保留原文（2026-11-26 09:33 事故：正文中未闭合的
                # <tool_call> 引用导致完整答案被截掉后半段）。
                tail = rest[s:]
                if opener == _IV_OPEN or _PM_OPEN in tail or _IV_OPEN in tail:
                    break  # 截断的调用：rest[:s] 已收好，后面整段丢弃
                parts.append(tail)
                break  # 视为引用：标记及之后原文保留
            rest = rest[e + len(closer):]
        stripped = "".join(parts).strip()
    if stripped:
        return stripped
    # 剥成空串：只有原文本身以工具调用块开头（纯调用文本 / 被截断的半截
    # 调用）时才允许为空。否则说明标记只是正文里的引用（如讨论 agent 协议
    # 时提到 <tool_call> 字样），回退原文——完整答案绝不该被剥没
    # （2026-11-26 09:33 会话：806 字纯文本答案被剥成空串 → 落盘占位符）。
    first = min((raw.find(o) for o in (_FC_OPEN, _TC_OPEN, _IV_OPEN)
                 if raw.find(o) >= 0), default=-1)
    return "" if first == 0 else raw


def _common_prefix_len(a: str, b: str) -> int:
    n = 0
    for x, y in zip(a, b):
        if x != y:
            break
        n += 1
    return n


def _reasoning_overlap_ratio(content: str, reasoning: str,
                             seed: int = 40, step: int = 100,
                             max_seeds: int = 200) -> float:
    """正文里等间隔取短片段，统计有多少能在 reasoning 里找到。

    比公共前缀更宽：既覆盖「整段思考复述进正文」，也覆盖「thinking 通道
    中途切到 content、模型继续写草稿」——后者正文是思考的续写，公共前缀
    为 0，但正文里反复出现与思考相同的计划 / 代码段落。2026-11-21 会话
    实测：26266 字符思考草稿命中 81.7%，同一会话的正常答案命中 0%。

    短片段（40 字符）对块边界偏移不敏感；均匀采样封顶，避免超长正文
    对 reasoning 做 O(n*m) 级别扫描。
    """
    if not content or not reasoning:
        return 0.0
    n = (len(content) - seed) // step + 1
    if n <= 0:
        return 0.0
    stride = max(1, n // max_seeds)
    hit = total = 0
    for i in range(0, n, stride):
        total += 1
        if content[i * step:i * step + seed] in reasoning:
            hit += 1
    return hit / total if total else 0.0


# thinking 通道被预算切断时，模型会把思考的尾部（甚至整段）写进 content：
# 开标签留在 reasoning 里、闭合标签落到 content 里，是这类残片最硬的证据。
_THINK_OPEN = "<" + "think" + ">"
_THINK_CLOSE = "</" + "think" + ">"
_THINK_MIN_LEN = 2000
_FRAGMENT_HEADS = set(")]}`.,;:") | {'"', "'"}


def _has_think_fragment(content: str) -> bool:
    """正文里是否混入 <think> / </think> 残片。

    只对超长正文启用：短答案里引用标签（例如解释模型行为）不该被误判。
    """
    return bool(content) and len(content) >= _THINK_MIN_LEN and (
        _THINK_OPEN in content or _THINK_CLOSE in content)


def _looks_like_continuation(content: str, reasoning: str) -> bool:
    """正文是否像「从本轮 reasoning 半截处接上」的续写残片。

    thinking 预算耗尽后模型会在 content 通道继续写草稿；后半段是「新写的」，
    与本轮 reasoning 的片段重合率可能为 0（2026-11-21 13:11 实测 0.089），
    但正文开头必然是引号 / 括号 / 小写字母这类接不上的残片：
      reasoning 末尾 `row.appendChild(el("span", "sess`
      content 开头  `", ...));`
    """
    if not content or not reasoning:
        return False
    head = content.lstrip()[:1]
    if not head:
        return False
    if head in _FRAGMENT_HEADS:
        return True
    tail = reasoning.rstrip()[-1:]
    if tail and tail not in "。！？.!?\n" and (head.islower() or head in "(*+-"):
        return True
    return False


def _is_unfinished_answer(content: str, reasoning: str, *,
                          finish_reason: str = "",
                          reasoning_all: str = "") -> bool:
    """判断本轮正文是不是「半成品」，不该被当成完整结论写进 context.json。

    命中任一强特征即判定：
      * 占位本身（上一路径已把只有思考的情况换成了占位）；
      * 正文里还有文本工具调用标记（`<tool_call>` / `<function_calls>` /
        `<invoke ...>`）—— 模型仍在写调用计划而非结论，收尾轮尤其常见；
      * 超长正文混入 `<think>` / `</think>` 残片 —— thinking 通道被切断；
      * 正文与 reasoning_content 有很长的公共前缀 —— 整段思考复述进正文；
      * 正文超长且与（跨轮累积的）思考片段重合率 ≥60% —— 复述前几轮思考；
      * `length` + 本轮有思考 + 正文是续写残片 —— 思考被切断后在 content
        里继续写新草稿（2026-11-21 13:11 实测 24437 字符、重合率仅 0.089）。

    刻意**不**把单纯的 finish_reason=length 算进来：一篇正常长答案被截断时，
    已写出的部分仍要留在上下文里，否则用户发「继续」模型无从接起。
    """
    if not content:
        return False
    if content == UNFINISHED_ANSWER_PLACEHOLDER:
        return True
    if _has_text_tool_markers(content):
        return True
    if _has_think_fragment(content):
        return True
    # 复述的是前几轮思考时，本轮 reasoning 里找不到；改用跨轮累积文本。
    ref = reasoning_all or reasoning
    if reasoning:
        n = _common_prefix_len(content, reasoning)
        if n >= 500 and n >= len(content) * 0.7:
            return True
        # 只对明显超长的正文启用：正常长答案（哪怕贴了代码片段）几乎不可能
        # 让 60% 以上的等间隔片段都落在自己的思考文本里，实测命中率为 0%。
        if (len(content) >= 2000
                and _reasoning_overlap_ratio(content, ref) >= 0.6):
            return True
        # 最后一层只认明确组合，不把「length」单独当半成品。
        if (finish_reason == "length" and len(content) >= 2000
                and _looks_like_continuation(content, reasoning)):
            return True
    return False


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
                  worker_bb=None) -> dict:
    """按名称分发执行工具（run_bash / websearch / webfetch / load_skill / MCP）。"""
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
                        shell=(str(shell_alias) if shell_alias else None))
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


def _merge_same_role(messages: list[dict]) -> list[dict]:
    """
    合并相邻同角色消息，防止上游上下文畸形（如任务执行种子里
    [.., user(原始需求), user(任务指令)] 连续两条 user）。

    带 tool_calls 的 assistant 消息与 role=tool 的消息**不参与合并**——
    它们是 function calling 协议的一部分，合并会破坏 tool_call_id 配对。
    """
    merged: list[dict] = []
    for m in messages or []:
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        content = m.get("content")
        if content is None:
            content = ""
        # 多模态 list content 原样保留（str() 会把图片片段变成垃圾文本）
        prev = merged[-1] if merged else None
        can_merge = (
            prev is not None
            and role == prev.get("role")
            and not m.get("tool_calls")
            and not prev.get("tool_calls")
            and role != "tool"
        )
        if can_merge:
            prev["content"] = _merge_content(prev.get("content"), content)
        else:
            item = dict(m)
            item["content"] = content
            merged.append(item)
    return merged


def apply_steering(work: list[dict], msg: dict | None,
                   trace_out: list[dict] | None = None,
                   sse: Callable[[dict], None] | None = None,
                   round_no: int = 0,
                   merge_tail_user: bool = False) -> bool:
    """把一条回合内引导 append 到 work 末尾——**唯一允许的注入方式**。

    铁律：绝不插入历史中部、绝不改写已有消息、绝不碰 L0 / tools schema。
    work 前缀（L0 + L1 + 本轮已生成轨迹）逐 token 不变，KVMem 的 128-token
    块全部仍可命中；新增引导的代价等于正常追加一条 user 消息。

    唯一例外 merge_tail_user=True（只在 run_agent_loop 的**第 0 轮**）：
    此时还没发出过任何 LLM 请求，压根没有 KV 前缀可损失；把引导并进末尾
    那条入口 user，使 work 与「下一轮 apply_context_strategy 用
    normalize_message_sequence 合并磁盘里两条相邻 user」的结果逐 token
    一致。若这里仍保留两条独立 user，后续轮次直发 work 而下一轮却合并，
    就会在 steer 处制造一次额外分叉。合并规则与 normalize 完全相同。

    trace_out 始终追加**独立**的 steer 消息：compact_trace 按发生顺序写进
    context.json，下一轮 merge_disk_trace 再按同一顺序补回。
    steering_applied 是纯 UI 旁路事件，绝不进 tool_result / 任何回喂字段。
    """
    if not isinstance(msg, dict) or not isinstance(work, list):
        return False
    tail = work[-1] if work and isinstance(work[-1], dict) else None
    can_merge = bool(
        merge_tail_user and tail and tail.get("role") == "user"
        and not tail.get("tool_calls")
        and not steer_mod.is_steer_message(tail))
    if can_merge:
        merged = dict(tail)
        # 末尾 user 可能带图片（list content）：用统一合并函数，图片不丢
        merged["content"] = _merge_content(tail.get("content"), msg.get("content"))
        merged_ids = list(merged.get("_merged_ids") or [])
        if msg.get("id"):
            merged_ids.append(msg["id"])
        if merged_ids:
            merged["_merged_ids"] = merged_ids
        work[-1] = merged
    else:
        work.append(dict(msg))
    if trace_out is not None:
        trace_out.append(dict(msg))
    if sse is not None:
        sse({"type": "steering_applied", "id": msg.get("id") or "",
             "content": msg.get("content") or "", "round": round_no})
    return True


def _attach_round(emit: Callable[[dict], None],
                  holder: list[int]) -> Callable[[dict], None]:
    """给所有 SSE 展示事件补上当前轮号（纯 UI 旁路，绝不进 messages）。

    holder[0] 由主循环在每轮开始更新；工具执行线程的心跳 / 结果也在本轮内
    到达，读到的仍是本轮号。用 setdefault 保证调用方显式写好的 round
    （如 steering_applied）不被覆盖。子任务循环有自己独立的 holder。
    """
    def _wrapped(obj: dict) -> None:
        o = dict(obj)
        o.setdefault("round", holder[0])
        emit(o)
    return _wrapped


def run_agent_loop(
    messages: list[dict],
    config: dict[str, Any] | None = None,
    *,
    temperature: float | None = None,
    max_tokens: int | None = None,
    reasoning_budget: int | None = None,
    disable_thinking_override: bool | None = None,
    stop_event=None,
    max_rounds: int = DEFAULT_MAX_ROUNDS,
    sse: Callable[[dict], None] | None = None,
    tools: list[dict] | None = None,
    bash_cfg: dict | None = None,
    skills_ctx: dict | None = None,
    mcp_discovery: bool = False,
    cwd: str | None = None,
    model=None,
    task_stops: dict[int, threading.Event] | None = None,
    request_prompt: str | None = None,
    history_folder: str | None = None,
    split_records: list[dict] | None = None,
    request_id: str | None = None,
    result_meta: dict | None = None,
    task_index: int | None = None,
    trace_out: list[dict] | None = None,
    steering=None,
    force_disable_thinking: bool = False,
    worker_sender: str | None = None,
    worker_bb=None,
) -> str:
    """
    执行一轮带工具调用的对话，返回最终答案文本（可能为空，如被中断）。

    参数详见模块 docstring。sse 为 None 时静默执行（便于测试）。
    异常会向上抛给调用方（server 层负责转成 SSE error 事件）。

    任务拆分相关参数：
        model:           预构建的模型实例（父循环建好传给各子任务复用，避免并发重建单例）；
        task_stops:      {子任务序号: threading.Event} 登记表——run_tasks 执行时
                         逐条登记，供 /api/cancel 带 task_index 单独中断某条子任务；
        request_prompt:  用户原始需求（用于 tasks_plan 事件回显与子任务上下文裁剪）；
        history_folder:  工作空间目录——子任务的思考/工具痕迹按子消息 id 落盘，
                         供刷新后回放；
        split_records:   可选列表——run_tasks 每执行完一个子任务追加一条记录，
                         服务端据此把子任务消息按同一批 id 落盘 context.json；
        request_id:      本次请求 id——随 tasks_plan 下发给前端，供分栏列的
                         「停止」按钮调 /api/cancel 单任务中断；
        result_meta:    可选 dict——执行结束后回填 {"truncated": bool,
                         "continue_rounds": int}（最终答案是否仍被长度上限截断、
                         自动续写了几轮）。调用方（如子任务循环）据此在
                         task_done 里带 truncated 标记，无需解析 SSE 事件。
        task_index:      仅子任务（run_subtasks 递归调用本函数）传入——其内执行的
                         bash 会带此 task_index 登记，供整列“停止”时按
                         req_id+task_index 精确杀掉该子任务的 bash，而不影响其余
                         并行子任务。顶层请求为 None。
        trace_out:       可选列表——按发生顺序回填本轮真实产生的
                         assistant(tool_calls) / role=tool 消息，以及回合内
                         引导的 role=user 消息（不含入参历史），供服务端写回
                         存盘历史，让下一轮模型能看见真实 stdout 与引导。
                         子任务循环不传，其子工具结果不进主历史（避免膨胀）。
        steering:       SteeringMailbox——在每个轮边界 drain 一次并 append 到
                         work 末尾（绝不插入中部 / 绝不改写已有消息）。只有主
                         循环传，子任务不继承，避免子任务前缀分叉。
        worker_sender:  仅 orchestrate 的 worker（orchestrator._run_worker 递归
                          调用本函数）传入：本 worker 的任务 id。send_message 工具
                          执行体用它作为发件人 tid（工具执行在并行线程里，
                          threading.local 不跨线程，必须显式传入）。顶层循环为
                          None，此时 send_message 不可用（schema 也不会挂）。
        worker_bb:      worker 对应的黑板（Blackboard）引用，供 send_message 写
                          events 审计留痕；顶层循环为 None。
    """
    # 展示事件统一带轮号：前端据此把「本轮思考」和「本轮工具卡片」装进同一组，
    # 避免多轮时思考全堆在顶部、bash 全堆在下面无法对应。纯展示字段，
    # 不进 messages / tools schema / compute_identity，KV 前缀不受影响。
    _downstream = sse if sse is not None else (lambda _o: None)
    _round_holder = [0]
    sse = _attach_round(_downstream, _round_holder)

    if model is None:
        model = _get_model(config)
    # 本次循环的日志标识：优先用请求 id（父循环由 server 传入），
    # 子任务循环自行生成——llm 日志条目带它 + task_index，前端据此分组展示
    loop_id = request_id or ("loop-" + uuid.uuid4().hex[:8])
    work: list[dict] = _merge_same_role(messages)
    # 子任务的“历史上下文”基线：原始消息去掉末尾的本次用户需求——
    # 子任务的 operative 指令是 instruction（自包含），原始复合需求只作为
    # 背景以【用户的原始需求】形式附在指令前（见 run_subtasks），避免每条
    # 子任务把所有子问题都答一遍（实测踩过坑）。
    base_messages = list(messages)
    if (request_prompt and base_messages
            and isinstance(base_messages[-1], dict)
            and base_messages[-1].get("role") == "user"
            and str(base_messages[-1].get("content") or "").strip() == request_prompt.strip()):
        base_messages = base_messages[:-1]
    final_parts: list[str] = []
    # 跨轮累积思考文本，只用于本地比对半成品，绝不进 messages / tools schema /
    # compute_identity。模型会把「前几轮的思考」复述进本轮正文（2026-11-21
    # 13:01 实测 21726 字符与累积 reasoning 重合 100%），只比本轮会漏判。
    reasoning_all_parts: list[str] = []
    max_rounds = max(1, int(max_rounds))
    tools_active = bool(tools)
    # ---- 停滞检测 + 进展驱动的预算（2026-11-19）----
    # 旧实现拿「总轮数」同时当保险丝和「卡住换方式」的开关，正常多步改动
    # 会被第 N 轮的强制收尾腰斩。现在：max_rounds 只做基础预算，有进展自动
    # 续期；「换方式」由 stall 状态机按连续无进展轮数单独触发。
    stall_cfg = stall_mod.resolve_config(bash_cfg)
    tracker = stall_mod.StallTracker(stall_cfg)
    base_budget = max_rounds
    active_budget = base_budget
    extensions_used = 0
    hard_cap = base_budget + (
        stall_cfg["extension_rounds"] * stall_cfg["max_extensions"]
        if stall_cfg["enabled"] and base_budget >= stall_mod.MIN_AUTO_EXTEND_ROUNDS
        else 0)
    exhausted = False
    # run_tasks 防重跑：整个请求只允许真正执行一次任务拆分。
    # 小模型常见“汇总轮不满意再拆一次”，没有这道约束就会把整组子任务
    # 原样重跑（token 双倍、用户等待双倍）。
    rt_executed = False
    orch_executed = False

    # 文件改动 diff 旁路：只在工作空间目录上做轻量快照，产出独立的
    # file_diff SSE 事件给前端渲染。绝不把 diff 塞进 tool_result.result
    # （那份 JSON 要回喂模型），也不改 tools schema（前缀缓存计算身份）。
    # diff_base 是"上一轮结束时"的快照，后续轮复用已读正文，避免每轮全量读盘。
    diff_roots = (file_diff.resolve_roots(cwd, bash_cfg)
                  if (bash_cfg and bash_cfg.get("enabled")) else [])
    diff_base: dict[str, dict] | None = None
    # 命令里解析出的"范围外"目标路径（桌面 / 临时目录等），跨轮累积：
    # 上一轮跟踪过的文件若本轮不再出现在命令里，仍要继续跟踪，否则
    # after 快照里少了它会被误判成 deleted。
    diff_extra_files: set[str] = set()
    diff_extra_dirs: set[str] = set()

    for _round in range(hard_cap):
        # 本轮号随所有展示事件下发（含 reasoning / delta_retract / tool_call /
        # tool_result），前端按它分组；轮首设置一次，整个工具执行阶段都不变。
        _round_holder[0] = _round + 1
        # 预算没续上：不禁用工具、不打断正在跑的改动，直接走统一收尾。
        if _round >= active_budget:
            exhausted = True
            break
        # 本轮是否发生过“文本 tool_call 兜底解析”（入上下文前要剥掉标记）
        text_tool_calls = False
        steered_this_round = False
        changes: list = []
        # 只有「确认不再续期」的最后一轮才禁用工具强制出结论。可能续期的
        # 那一轮照常挂工具，轮末按真实进展决定是否追加预算 —— 这正是
        # 旧实现把正常批量改动砍在第 20 轮的原因。
        can_extend = tracker.can_extend(base_budget, extensions_used)
        no_tools_this_round = (active_budget > 1
                               and _round == active_budget - 1
                               and not can_extend)
        if stop_event is not None and stop_event.is_set():
            sse({"type": "agent_end", "reason": "stopped"})
            break

        # ---- 回合内引导：轮边界把排队指令 append 到 work 末尾 ----
        # 只在轮首 drain，不打断正在生成的 token 流、不中止工具执行。
        # 前缀（L0 + L1 + 本轮已生成轨迹）保持逐位一致，KVMem 命中不归零。
        # 普通 chat 模式没有轮边界，server 侧不创建 mailbox，这里 steering 为 None。
        injected = steering.drain() if steering is not None else None
        if injected:
            steered_this_round = True
            apply_steering(work, injected, trace_out, sse, _round + 1,
                           merge_tail_user=(_round == 0))
        call_messages = work
        if no_tools_this_round and tools_active:
            call_messages = work + [
                {"role": "user", "content": _LAST_ROUND_PROMPT}]
        kwargs = {
            "model": model.model_id,
            "messages": call_messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        if tools_active and not no_tools_this_round:
            kwargs["tools"] = tools or None
            force_tools = (_round == 0 and tools
                           and _force_first_tool_call(request_prompt or ""))
            kwargs["tool_choice"] = ("required" if force_tools else "auto") if tools else None

        # ---- 流式调用：模型边生成、前端边显示 ----
        # 本地大模型生成慢（实测 27B 在这台机器上一段回答要几十秒），
        # 非流式会让页面长时间只有"执行中…"、结果一次性出现；
        # 流式下每个 chunk 都实时推给前端，子任务执行过程全程可见。
        round_started = time.monotonic()
        # 日志：登记本轮实际发出的 messages + 参数（面板"📤 发给模型"）
        call_entry = _log_llm_call(sse, request_id, loop_id, _round + 1, model, kwargs)
        sres = _stream_model_call(model, kwargs, sse=sse, stop_event=stop_event,
                                  reasoning_budget=reasoning_budget,
                                  force_disable_thinking=force_disable_thinking,
                                  disable_thinking_override=disable_thinking_override)
        streamed = sres["pushed"]
        round_finish = ""  # 本轮 finish_reason（"length" = 被 max_tokens 截断）

        if sres["error"] is not None and not streamed:
            # 流式整体失败且尚未推送任何内容 → 降级为非流式重试一次。
            # 覆盖两类典型原因：服务端不支持"流式 + tools"组合（报 400 且
            # 提到 tools/function）→ 去掉 tools；不支持流式 → 保留 tools
            # 改非流式。之后各轮按 tools_active 的最终状态执行。
            err_txt = str(sres["error"]).lower()
            if tools_active and any(k in err_txt for k in ("tool", "function", "400", "badrequest")):
                tools_active = False
                kwargs.pop("tools", None)
                kwargs.pop("tool_choice", None)
            # 降级轮不经过 _stream_model_call（那里才会清空），先清掉
            # 流式失败轮可能残留的命中数据，避免日志把上轮命中率记到本轮。
            _round_cache.value = None
            try:
                resp = _create_with_fallback(model.client, kwargs | {"stream": False},
                                             reasoning_budget=reasoning_budget)
                # 非流式降级路径同样读 usage（含 timings 多口径），保证日志里也有命中统计
                resp_usage = _msg_field(resp, "usage")
                resp_timings = response_field(resp, "timings")
                cache = cache_stats_from_response(resp_usage, timings=resp_timings)
                perf = perf_stats(resp_timings)
                if resp_usage is not None or cache or perf:
                    usage_obj = {
                        "input_tokens": usage_field(resp_usage, "prompt_tokens") or 0,
                        "output_tokens": usage_field(resp_usage, "completion_tokens") or 0,
                    }
                    if cache:
                        _round_cache.value = cache
                        usage_obj["cache"] = cache
                    if perf:
                        usage_obj["perf"] = perf
                    sse({"type": "usage", "usage": usage_obj})
            except Exception as e2:  # noqa: BLE001
                _log_llm_response(sse, call_entry, request_id, loop_id, _round + 1,
                                  duration_ms=(time.monotonic() - round_started) * 1000,
                                  error=e2, extra={"fallback": True})
                sse({"type": "error", "message": f"模型调用失败：{e2}"})
                sse({"type": "agent_end", "reason": "completed"})
                break
            choices = _msg_field(resp, "choices") or []
            choice = choices[0] if choices else None
            m = _msg_field(choice, "message") if choice is not None else None
            if m is None:
                _log_llm_response(sse, call_entry, request_id, loop_id, _round + 1,
                                  duration_ms=(time.monotonic() - round_started) * 1000,
                                  error="模型未返回有效响应", extra={"fallback": True})
                sse({"type": "error", "message": "模型未返回有效响应"})
                sse({"type": "agent_end", "reason": "completed"})
                break
            content = _msg_field(m, "content") or ""
            tool_calls = _normalize_tool_calls(m)
            reasoning_text = _msg_field(m, "reasoning_content") or ""
            if reasoning_text:
                # 非流式降级路径同样要推思考（前端折叠块 + server 落盘）
                _push_text(sse, reasoning_text, event_type="reasoning")
            if not content and not tool_calls and reasoning_text:
                # 只有思考没正文也无工具调用：思考已推 reasoning 事件，
                # 只留短占位（与流式路径一致，绝不把整段 thinking 当答案落盘）；
                # 有工具调用时不兜底，否则下面会把同一段思考再推一遍。
                content = UNFINISHED_ANSWER_PLACEHOLDER
                sres["unfinished"] = True
            streamed = False
            round_finish = _msg_field(choice, "finish_reason") or ""
            _log_llm_response(sse, call_entry, request_id, loop_id, _round + 1,
                              duration_ms=(time.monotonic() - round_started) * 1000,
                              content=content, tool_calls=tool_calls,
                              finish_reason=_msg_field(choice, "finish_reason") or "",
                              extra={"fallback": True})
            # 降级响应的思考不在 sres 里，补回去供下面的半成品判定比对
            if reasoning_text:
                sres["reasoning"] = reasoning_text
        elif sres["error"] is not None:
            # 流式中途失败（已推送部分文本）：如实报错并收尾。
            # 不重试——重发会让前端重复渲染已显示的内容。
            _log_llm_response(sse, call_entry, request_id, loop_id, _round + 1,
                              duration_ms=(time.monotonic() - round_started) * 1000,
                              content=sres.get("content") or "",
                              tool_calls=sres.get("tool_calls") or [],
                              error=sres["error"])
            sse({"type": "error", "message": f"模型调用失败：{sres['error']}"})
            sse({"type": "agent_end", "reason": "completed"})
            break
        else:
            content = sres["content"]
            tool_calls = sres["tool_calls"]
            round_finish = sres.get("finish_reason") or ""
            if stop_event is not None and stop_event.is_set():
                # 流式中途被用户停止：已实时推送的部分即最终答案
                _log_llm_response(sse, call_entry, request_id, loop_id, _round + 1,
                                  duration_ms=(time.monotonic() - round_started) * 1000,
                                  content=content, tool_calls=tool_calls,
                                  finish_reason=sres.get("finish_reason") or "",
                                  extra={"stopped": True})
                final_parts.append(content)
                sse({"type": "agent_end", "reason": "stopped"})
                break
            # 日志：本轮模型返回（面板"📥 模型返回"）
            _log_llm_response(sse, call_entry, request_id, loop_id, _round + 1,
                              duration_ms=(time.monotonic() - round_started) * 1000,
                              content=content, tool_calls=tool_calls,
                              finish_reason=sres.get("finish_reason") or "")

        # 本轮思考纳入跨轮累积（只用于半成品比对，不进上下文）。封顶 20 万
        # 字符，避免超长会话里每轮做无界字符串扫描。
        cur_reasoning = sres.get("reasoning") or ""
        if cur_reasoning:
            reasoning_all_parts.append(cur_reasoning)
        reasoning_all = "".join(reasoning_all_parts)[-200000:]

        # 兜底：小模型（xxs-128k 实测）多轮工具循环后可能不走 function calling
        # 协议，而把调用写成文本 tool_call 标记（<tool_call> 或 Qwen 系的
        # <function_calls><invoke ...>）。从文本切出调用继续循环，避免原始
        # 标记被当最终答案推给用户。
        # 收尾轮（no_tools_this_round）刻意**不解析执行**：本轮没挂 tools、轮数
        # 已尽，解析出来只会去跑本不该跑的命令。这些标记由下面的
        # _strip_text_tool_calls（含未闭合块）剥掉，并让 _is_unfinished_answer
        # 把整段「我准备去跑 sed…」判成半成品走旁路，而不是当最终答案落盘。
        if (not tool_calls and not no_tools_this_round
                and _has_text_tool_markers(content)):
            tool_calls = _extract_text_tool_calls(content)
            text_tool_calls = bool(tool_calls)

        if not tool_calls:
            # 无工具调用：模型给出最终答案。
            # 流式路径下原文已逐 chunk 推送（streamed=True），这里只记账；
            # 非流式降级路径才需要补推。
            raw_content = content or ""   # 已推给前端 / 会被 persist 的原始文本
            content = _strip_text_tool_calls(raw_content)
            unfinished = (bool(sres.get("unfinished"))
                          or _is_unfinished_answer(
                              raw_content, cur_reasoning,
                              finish_reason=round_finish,
                              reasoning_all=reasoning_all))
            if unfinished and raw_content != UNFINISHED_ANSWER_PLACEHOLDER:
                # 半成品只给人看：流式路径把原文从答案气泡撤回到该轮
                # 思考/计划块（旁路），非流式路径直接以 reasoning 事件推送；
                # 两端都只把短占位写进 messages / context.json，避免几万字符
                # 思考复述被后续每一轮背着（2026-11-19 会话实测 3.9 万字符）。
                if streamed:
                    # unfinished=True 让前端把撤回的原文塞进折叠思考块，
                    # 而不是默认展开的「计划」卡片——几万字符不该糊在页面上。
                    sse({"type": "delta_retract", "content": raw_content,
                         "unfinished": True})
                    _push_text(sse, UNFINISHED_ANSWER_PLACEHOLDER)
                else:
                    _push_text(sse, raw_content, event_type="reasoning")
                    _push_text(sse, UNFINISHED_ANSWER_PLACEHOLDER)
                content = UNFINISHED_ANSWER_PLACEHOLDER
            elif unfinished:
                # 上游（流式兜底 / 非流式降级）已把 content 换成占位；
                # 非流式路径还没推给前端，这里补推一次。
                content = UNFINISHED_ANSWER_PLACEHOLDER
                if not streamed:
                    _push_text(sse, content)
            elif not streamed:
                _push_text(sse, content)
            final_parts.append(content)
            # 达到生成长度上限（max_tokens）被截断 → 只如实下发 truncated 标记，
            # 前端给可见提示，用户显式发送「继续」走标准 chat 路径（干净的 user
            # 消息，模型能重新调工具）。自动续写循环保留在下方但默认关闭
            # （AGENT_MAX_CONTINUE=0）；续写时不带 tools，防止又跑去调工具。
            # 与 /api/tasks 的 TASK_MAX_CONTINUE 同策。
            cont_rounds = 0
            still_truncated = round_finish == "length"
            while (still_truncated and cont_rounds < AGENT_MAX_CONTINUE
                   and not (stop_event is not None and stop_event.is_set())):
                cont_rounds += 1
                sse({"type": "agent_continue", "round": cont_rounds})
                cont_msgs = work + [
                    {"role": "assistant", "content": "".join(final_parts)},
                    {"role": "user", "content": _CONTINUE_PROMPT},
                ]
                cont_kwargs = {"model": model.model_id, "messages": cont_msgs,
                               "temperature": temperature, "max_tokens": max_tokens}
                cont_started = time.monotonic()
                cont_no = _round + 1 + cont_rounds
                cont_entry = _log_llm_call(
                    sse, request_id, loop_id, cont_no, model, cont_kwargs,
                    extra={"note": f"自动续写 #{cont_rounds}"})
                cres = _stream_model_call(model, cont_kwargs, sse=sse,
                                          stop_event=stop_event)
                cont_text = _strip_text_tool_calls(cres.get("content") or "")
                _log_llm_response(sse, cont_entry, request_id, loop_id, cont_no,
                                  duration_ms=(time.monotonic() - cont_started) * 1000,
                                  content=cont_text,
                                  finish_reason=cres.get("finish_reason") or "",
                                  error=cres.get("error"),
                                  extra={"note": f"自动续写 #{cont_rounds}"})
                if cres["error"] is not None:
                    # 续写调用失败（可能已推送部分文本）：按已有内容收尾，标记截断
                    still_truncated = True
                    break
                if cont_text and not cres["pushed"]:
                    _push_text(sse, cont_text)
                if cont_text:
                    final_parts.append(cont_text)
                still_truncated = cres.get("finish_reason") == "length"
            if result_meta is not None:
                result_meta["truncated"] = still_truncated
                result_meta["continue_rounds"] = cont_rounds
                result_meta["unfinished"] = unfinished
                result_meta["finish_reason"] = round_finish
            sse({"type": "agent_end", "reason": "completed",
                 "truncated": still_truncated, "continue_rounds": cont_rounds,
                 "unfinished": unfinished, "finish_reason": round_finish})
            break

        # 有工具调用：模型附带的正文是"计划/说明"（不是最终答案）。
        # thinking 的 reasoning_content 已在 _stream_model_call 里实时以 reasoning
        # 事件推进思考块；这里只处理正文：流式期间它按 delta 推过，发一条
        # delta_retract 让前端从答案气泡撤回、追加到同一思考块。
        if content:
            # 工具轮的正文同样可能是 thinking 残片（2026-11-21 13:01 实测
            # 21726 字符、尾部带 </think>，与跨轮累积 reasoning 重合 100%）。
            # 旧实现只撤回 UI 显示，却把它原样塞进 assistant(tool_calls)，
            # 于是后续每一轮请求都背着这几万字符。这里补上半成品判定：
            # 原文改走折叠思考块，messages / 存盘历史只留空正文。
            step_unfinished = _is_unfinished_answer(
                content, cur_reasoning, finish_reason=round_finish,
                reasoning_all=reasoning_all)
            if streamed:
                sse({"type": "delta_retract", "content": content,
                     "unfinished": step_unfinished})
            else:
                _push_text(sse, content, event_type="reasoning")
            if step_unfinished:
                content = ""   # 半成品绝不进 messages / 存盘历史
        # 文本 tool_call 场景：入上下文前剥掉标记，防止下一轮模型继续模仿该格式
        assistant_step = _assistant_message(
            None,
            _strip_text_tool_calls(content) if text_tool_calls else content,
            tool_calls)
        work.append(assistant_step)
        # 导出本轮轨迹：与 work 里的是同一形态，浅拷贝即可（后续不再改写）。
        # 只记录真实发生过的工具轮，初始历史 / 续写轮都不进 trace。
        if trace_out is not None:
            trace_out.append(dict(assistant_step))

        # 先统一告知前端"本轮要执行哪些工具"（便于并行批次同时开出各自的卡片），
        # 再决定顺序 / 并发执行。同一模型响应里的多个 run_bash 调用视为彼此独立、
        # 可并行的步骤（标准 function calling 语义）；run_tasks 单独按序执行。
        # 日志：每个调用先登记一条 status=running 的 tool_exec，执行完再回填结果
        # 本轮快照基线：只在「有 run_bash 且本轮没有 run_tasks」时做。
        # run_tasks 的子循环各自维护快照，父轮再做会把子任务改动重复算一遍；
        # 同一轮多个 run_bash 并发执行，也必须整轮一次而非 per-call，
        # 否则各线程的前后快照会把别人的改动算到自己头上。
        # run_code 也会改文件（写临时脚本 + 代码里的 open(...,'w')），必须和
        # run_bash 一起纳入整轮一次的快照基线，否则它的改动在 diff 里全漏。
        round_bash = [tc for tc in tool_calls
                      if tc.get("name") in ("run_bash", "run_code")]
        round_has_rt = any(tc.get("name") == "run_tasks" for tc in tool_calls)
        round_has_orch = any(tc.get("name") == "orchestrate" for tc in tool_calls)
        diff_before = None
        if diff_roots and round_bash and not round_has_rt and not round_has_orch:
            # 先解析本轮命令的目标路径再做基线快照：模型常把文件写到工作
            # 空间根之外（~/Desktop、临时目录），只扫根会完全漏掉改动。
            round_commands = []
            for tc in round_bash:
                args = _parse_arguments(tc.get("arguments"))
                cmd = str(args.get("command") or "")
                if not cmd and tc.get("name") == "run_code":
                    cmd = str(args.get("code") or args.get("file") or "")
                round_commands.append(cmd)
            ef, ed = file_diff.extract_target_paths(round_commands, cwd)
            diff_extra_files.update(ef)
            diff_extra_dirs.update(ed)
            if len(diff_extra_files) > file_diff.MAX_EXTRA_FILES:
                diff_extra_files = set(sorted(diff_extra_files)[
                    -file_diff.MAX_EXTRA_FILES:])
            if len(diff_extra_dirs) > file_diff.MAX_EXTRA_DIRS:
                diff_extra_dirs = set(sorted(diff_extra_dirs)[
                    -file_diff.MAX_EXTRA_DIRS:])
            diff_before = file_diff.take_snapshot(
                diff_roots, diff_base,
                extra_files=diff_extra_files, extra_dirs=diff_extra_dirs)

        tool_log: dict[str, dict] = {}
        dispatch = []
        for tc in tool_calls:
            arguments = _parse_arguments(tc["arguments"])
            command = str(arguments.get("command") or "")
            if tc["name"] == "run_code" and not command:
                # run_code 没有 command 参数：用代码 / 脚本路径做卡片预览与
                # 意图分类，同时让 diff 能从代码里的引号路径定点跟踪。
                command = str(arguments.get("code") or
                              arguments.get("file") or "")[:400]
            call_id = tc["id"] or ""
            # arguments_raw 是模型输出的原始参数串（一字不改），随展示事件
            # 旁路落进 agent-history.json，供历史占位符里承诺的「按需读回完整
            # 参数」兑现。它不进 messages / tools schema，不影响前缀缓存。
            raw_args = tc["arguments"]
            raw_str = (raw_args if isinstance(raw_args, str)
                       else json.dumps(raw_args, ensure_ascii=False))
            # command_kind 只是 UI 标签（读 / 改 / 执行），不参与工具协议，
            # 也不进模型上下文。
            sse({"type": "tool_call", "name": tc["name"],
                 "arguments": arguments, "arguments_raw": raw_str,
                 "call_id": call_id,
                 "command": command,
                 "command_kind": (file_diff.classify_command(command)
                                  if tc["name"] in ("run_bash", "run_code") else ""),
                 "at": datetime.datetime.now().isoformat(timespec="seconds")})
            tool_log[call_id] = _log_tool_running(
                sse, request_id, loop_id, _round + 1,
                call_id=call_id, name=tc["name"],
                arguments=arguments, command=command)
            dispatch.append((tc, arguments, command, call_id))

        results_by_id: dict[str, dict] = {}
        rt_calls = [d for d in dispatch if d[0]["name"] == "run_tasks"]
        orch_calls = [d for d in dispatch if d[0]["name"] == "orchestrate"]
        bash_calls = [d for d in dispatch
                      if d[0]["name"] not in ("run_tasks", "orchestrate")]
        # 连续无进展更深时拦下与上一轮完全相同的命令：不执行、不产生副作用、
        # 也不白烧一轮模型调用；换写法 / 换工具的命令不受影响。
        blocked_ids = (tracker.blocked_calls(dispatch)
                       if stall_cfg["enabled"] else set())

        def _exec_one(tc, arguments, command, call_id, task_index=None,
              _wsender=None, _wbb=None) -> dict:
            started = time.monotonic()
            bad = (_parse_error_result(arguments)
                   or _placeholder_arguments_result(tc["name"], arguments)
                   or _disabled_tool_result(tc["name"], bash_cfg))
            if bad is None and call_id in blocked_ids:
                bad = stall_mod.blocked_result(command, tracker.streak,
                                               tracker.hint())
            if bad is not None:
                # 参数 JSON 不合法 / 抄了历史占位符 / 工具本轮未启用：如实告知模型错在哪，
                # 别静默丢成空命令（那只会得到「关键词为空」并连错好几轮）。
                # 必须补发 tool_result，否则前端 tool_call 卡片永远停在「执行中」。
                _log_tool_done(sse, tool_log.get(call_id), request_id, loop_id, _round + 1,
                               call_id=call_id, name=tc["name"], arguments=arguments,
                               command=command, result=bad, duration_ms=0)
                sse({"type": "tool_result", "name": tc["name"],
                     "result": json.dumps(bad, ensure_ascii=False), "ok": False,
                     "duration_ms": 0, "call_id": call_id})
                return bad

            def _progress(elapsed: float, _cid: str = call_id) -> None:
                sse({"type": "tool_progress", "call_id": _cid, "elapsed": int(elapsed)})

            def _live(chunk: str, stream: str, _cid: str = call_id) -> None:
                # 实时输出只给人看：复用已有的 tool_progress 事件（两个前端入口
                # 都已登记），绝不进 messages / tool_result，保住前缀缓存。
                sse({"type": "tool_progress", "call_id": _cid,
                     "elapsed": int(time.monotonic() - started),
                     "live": chunk, "stream": stream})

            try:
                result = _execute_tool(tc["name"], arguments, bash_cfg, cwd,
                                       on_progress=_progress, on_live=_live,
                                       call_id=call_id, req_id=request_id,
                                       task_index=task_index,
                                       skills_ctx=skills_ctx,
                                       worker_sender=_wsender,
                                       worker_bb=_wbb)
            except Exception as exc:  # noqa: BLE001
                # 并行 _worker 里线程内异常原本只打到 stderr，结果缺失、
                # SSE 与日志都不配对，模型还会看到虚假的「未执行」。
                result = {"ok": False, "error": f"工具执行异常：{exc}"}
            duration_ms = int((time.monotonic() - started) * 1000)
            result_str = json.dumps(result, ensure_ascii=False)
            sse({"type": "tool_result", "name": tc["name"],
                 "result": result_str, "ok": bool(result.get("ok")),
                 "duration_ms": duration_ms, "call_id": call_id})
            # 日志：回填工具执行结果（面板"🔧 工具执行"）
            _log_tool_done(sse, tool_log.get(call_id), request_id, loop_id, _round + 1,
                           call_id=call_id, name=tc["name"], arguments=arguments,
                           command=command, result=result, duration_ms=duration_ms)
            return result

        if bash_calls:
            if len(bash_calls) == 1:
                # 单工具调用：与原逻辑一致，顺序执行
                tc, arguments, command, call_id = bash_calls[0]
                results_by_id[call_id] = _exec_one(tc, arguments, command, call_id,
                                                  task_index=task_index,
                                                  _wsender=worker_sender,
                                                  _wbb=worker_bb)
            else:
                # 并行工具调用：模型一次性返回多个独立命令 → 并发执行，各自独立收发结果。
                # 任意一条被前端单独取消（/api/cancel 带 task_index / call_id）时，
                # stop_event 置位即可让对应 run_bash 在超时/下一轮退出。
                rlock = threading.Lock()
                threads = []

                def _worker(tc, arguments, command, call_id) -> None:  # noqa: E301
                    r = _exec_one(tc, arguments, command, call_id,
                                  task_index=task_index,
                                  _wsender=worker_sender, _wbb=worker_bb)
                    with rlock:
                        results_by_id[call_id] = r

                for item in bash_calls:
                    t = threading.Thread(target=_worker, args=item)
                    t.start()
                    threads.append(t)
                for t in threads:
                    t.join()

        # run_tasks：任务拆分执行（主线程按序跑；一般一轮只有一个）。
        # need_summary=False 时父循环随后跳过汇总轮，用完整子任务结果直接
        # 作为最终答案（full_results 收集，不回填进 tool 消息、不加 token）。
        skip_summary = False
        rt_full: list[dict] = []
        for tc, arguments, _command, call_id in rt_calls:
            started = time.monotonic()
            bad = (_parse_error_result(arguments)
                   or _placeholder_arguments_result(tc["name"], arguments)
                   or _disabled_tool_result(tc["name"], bash_cfg))
            if bad is not None:
                # 参数 JSON 不合法 / 抄了历史占位符 / 工具本轮未启用：别拿去拆任务，
                # 直接把具体原因告知模型
                rt_result = bad
            elif rt_executed:
                # 已执行过一次拆分：劝退，绝不重跑（整组子任务原样再来一遍
                # 的代价是 token 与用户等待双双翻倍）
                rt_result = {
                    "ok": False,
                    "error": "本次请求已执行过任务拆分，不能再次调用 run_tasks。",
                    "hint": ("子任务结果已在上面给出。请直接基于这些结果回答用户，"
                             "不要再次调用 run_tasks，也不要重新拆分。"),
                }
            else:
                rt_executed = True
                need_summary = _truthy(arguments.get("need_summary"), True)
                rt_result = run_subtasks(
                    arguments.get("tasks"),
                    base_messages=base_messages,
                    model=model,
                    config=config,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    reasoning_budget=reasoning_budget,
                    stop_event=stop_event,
                    task_stops=task_stops,
                    sse=sse,
                    bash_cfg=bash_cfg,
                    skills_ctx=skills_ctx,
                    cwd=cwd,
                    request_prompt=request_prompt,
                    history_folder=history_folder,
                    sub_tools=_build_sub_tools(bash_cfg, skills_ctx, mcp_discovery),
                    request_id=request_id,
                    split_records=split_records,
                    need_summary=need_summary,
                    full_results=rt_full,
                    sub_max_rounds=max_rounds,
                )
                if rt_result.get("ok") and not need_summary:
                    skip_summary = True
            if not rt_result.get("ok") and "hint" not in rt_result:
                # 拆分无效：明确告诉模型“别再拆了，直接回答”，避免它反复重试同一工具
                rt_result["hint"] = "任务清单无效或为空。请不要再次调用 run_tasks，直接回答用户。"
            results_by_id[call_id] = rt_result
            sse({"type": "tool_result", "name": "run_tasks",
                 "result": json.dumps(rt_result, ensure_ascii=False),
                 "ok": bool(rt_result.get("ok")),
                 "duration_ms": int((time.monotonic() - started) * 1000),
                 "call_id": call_id})
            # 日志：任务拆分执行结果回填（面板按 JSON 展示各子任务结论）
            _log_tool_done(sse, tool_log.get(call_id), request_id, loop_id, _round + 1,
                           call_id=call_id, name="run_tasks", arguments=arguments,
                           command="", result=rt_result,
                           duration_ms=int((time.monotonic() - started) * 1000))

        # orchestrate：多 agent 编排（supervisor-worker + 黑板），与 run_tasks 一样
        # 主线程按序跑；一次请求只允许编排一次（orch_executed），防止整组 worker 重跑。
        for tc, arguments, _command, call_id in orch_calls:
            started = time.monotonic()
            bad = (_parse_error_result(arguments)
                   or _placeholder_arguments_result(tc["name"], arguments)
                   or _disabled_tool_result(tc["name"], bash_cfg))
            if bad is not None:
                orch_result = bad
            elif orch_executed:
                orch_result = {
                    "ok": False,
                    "error": "本次请求已执行过多 agent 编排，不能再次调用 orchestrate。",
                    "hint": ("编排结果已在上面给出。请直接基于这些结果回答用户，"
                             "不要再次调用 orchestrate。"),
                }
            else:
                orch_executed = True
                from .orchestrator import run_orchestration
                orch_sub_tools = _build_sub_tools(bash_cfg, skills_ctx, mcp_discovery)
                # orchestrate 的 worker 间允许互发关键信息（run_tasks 不允许）：
                # 无条件把 send_message 挂进 worker 工具列表，工具执行体用本循环的
                # worker_sender 作发件人（worker 循环由 _run_worker 传入）。
                orch_sub_tools = (list(orch_sub_tools) if orch_sub_tools else [])
                orch_sub_tools.append(worker_msgs.TOOL_SCHEMA)
                orch_sub_tools.append(worker_msgs.BB_WRITE_TOOL_SCHEMA)
                orch_result = run_orchestration(
                    str(arguments.get("goal") or ""),
                    base_messages=base_messages,
                    model=model,
                    config=config,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    stop_event=stop_event,
                    task_stops=task_stops,
                    sse=sse,
                    bash_cfg=bash_cfg,
                    skills_ctx=skills_ctx,
                    cwd=cwd,
                    history_folder=history_folder,
                    sub_tools=orch_sub_tools,
                    request_id=request_id,
                    split_records=split_records,
                    max_waves=int(arguments.get("max_waves") or 5),
                    max_workers=int(arguments.get("max_workers") or 4),
                )
            results_by_id[call_id] = orch_result
            sse({"type": "tool_result", "name": "orchestrate",
                 "result": json.dumps(orch_result, ensure_ascii=False),
                 "ok": bool(orch_result.get("ok")),
                 "duration_ms": int((time.monotonic() - started) * 1000),
                 "call_id": call_id})
            _log_tool_done(sse, tool_log.get(call_id), request_id, loop_id, _round + 1,
                           call_id=call_id, name="orchestrate", arguments=arguments,
                           command="", result=orch_result,
                           duration_ms=int((time.monotonic() - started) * 1000))

        # 整轮执行完毕（含并发 bash）后再对比一次快照，发独立的 file_diff
        # 事件。它不进 work、不回喂模型，只给前端渲染红绿 diff 卡片。
        if diff_before is not None:
            diff_after = file_diff.take_snapshot(
                diff_roots, diff_before,
                extra_files=diff_extra_files, extra_dirs=diff_extra_dirs)
            diff_base = diff_after
            changes = file_diff.claim_changes(
                file_diff.diff_snapshots(diff_before, diff_after, diff_roots))
            if changes:
                sse({"type": "file_diff", "round": _round + 1,
                     "call_ids": [d[3] for d in bash_calls],
                     "changes": changes})

        # ---- 停滞观察：算签名必须早于注入任何动态字段 ----
        # 只看本轮真实执行结果；rounds_left / stall_* 若进了签名，模型光是
        # 看到字段变化就会被误判成「有进展」。
        obs = (tracker.observe(dispatch=dispatch, results_by_id=results_by_id,
                               changes=changes, steered=steered_this_round)
               if stall_cfg["enabled"] else
               {"progress": False, "streak": 0, "warning": False,
                "repeated": [], "hint": ""})
        if obs["warning"]:
            warn_event = {"type": "stall_warning", "round": _round + 1,
                          "streak": obs["streak"], "repeated": obs["repeated"]}
            if task_index is not None:
                warn_event["task_index"] = task_index
            sse(warn_event)
            # 给模型的引导只写进当轮 tool 结果（新增 token，不动 L0 前缀）；
            # 原有失败 hint 保留，别把对症改法覆盖掉。
            for r in results_by_id.values():
                if isinstance(r, dict):
                    r["stall_hint"] = obs["hint"]
                    if not r.get("hint"):
                        r["hint"] = obs["hint"]
        # 有进展且预算将尽 → 先续期再算 rounds_left：否则模型在第 N 轮
        # 看到 0 会按提示词「接近 0 直接给结论」提前收尾，续期就白做了。
        # 续期门槛用「未触发停滞告警」而不是 streak == 0：纯读代码 / 纯搜索的轮次
        # 不产生文件改动，旧口径下 streak 恒 > 0，长任务（大量只读探索）永远拿不到
        # 续期，会在预算将尽处被硬截断。streak < threshold 时模型还没收到「换策略」
        # 提示，属于正常推进；streak >= threshold 才说明真在原地打转，不该续期。
        if (stall_cfg["enabled"] and can_extend and obs["progress"]
                and tracker.streak < int(stall_cfg["threshold"])
                and _round + 1 >= active_budget - 1):
            added = stall_cfg["extension_rounds"]
            active_budget += added
            extensions_used += 1
            ext_event = {"type": "budget_extended", "round": _round + 1,
                         "added": added, "budget": active_budget,
                         "extensions_used": extensions_used}
            if task_index is not None:
                ext_event["task_index"] = task_index
            sse(ext_event)
        # 剩余轮数按动态预算回告（续期后自动变大，模型不会提前摆烂）。
        for r in results_by_id.values():
            if isinstance(r, dict):
                r["rounds_left"] = max(0, active_budget - (_round + 1))
                if stall_cfg["enabled"] and obs["streak"]:
                    r["stall_streak"] = obs["streak"]

        # 按原始顺序把结果回填进 work（role=tool 必须与 tool_calls 的 id 配对）
        for tc, _arguments, _command, call_id in dispatch:
            r = results_by_id.get(call_id, {
                "ok": False, "error": "未执行", "env": get_shell_label(),
                "exit_code": None,
                "stdout": "", "stderr": "未执行", "truncated": False,
            })
            tool_step = {"role": "tool", "tool_call_id": call_id,
                         "content": json.dumps(r, ensure_ascii=False)}
            work.append(tool_step)
            if trace_out is not None:
                trace_out.append(dict(tool_step))

        # 整轮命令全被拦且仍不换策略：别再空转烧模型调用，直接收尾总结。
        if (stall_cfg["enabled"] and blocked_ids
                and len(blocked_ids) >= len(dispatch)
                and obs["streak"] >= tracker.block_after + 2):
            exhausted = True
            break

        # need_summary=False：模型已声明“各子任务结果即交付物”→ 跳过汇总轮，
        # 完整子任务结果拼接为最终答案（分片推送，前端与流式渲染一致），
        # 不再产生任何额外模型调用。被截断的子任务在拼接块里带可见标记。
        if skip_summary and rt_full:
            joined = _join_subtask_results(rt_full)
            _push_text(sse, joined)
            final_parts.append(joined)
            sse({"type": "agent_end", "reason": "completed"})
            break
    else:
        exhausted = True
    if exhausted:
        # 循环走满（或预算未续上 / 判定为停滞）= 仍未收敛。
        # 不再裸停：先做一次不带 tools 的收尾调用，让模型基于已执行的步骤
        # 输出总结；agent_end 放在总结推送之后，避免前端先标记「已结束」再收文本。
        # 日志：收尾调用也是一次真实模型调用（messages 即 work，另附一条
        # 要求总结的用户消息——该消息在 _summarize_after_max_rounds 内构造）
        sum_call = _log_llm_call(
            sse, request_id, loop_id, active_budget + 1, model,
            {"temperature": temperature, "max_tokens": max_tokens,
             "tools": [], "messages": work},
            extra={"summary": True,
                   "note": "收尾调用：另附一条“请基于已执行步骤输出总结”的用户消息"})
        sum_started = time.monotonic()
        # 内部辅助调用：收尾总结走小预算，禁不起 thinking（与摘要分叉同策略）
        summary = _summarize_after_max_rounds(
            model, work, temperature=temperature, max_tokens=max_tokens,
            reasoning_budget=reasoning_budget,
            force_disable_thinking=True,
            disable_thinking_override=disable_thinking_override,
            sse=sse, stop_event=stop_event,
        )
        _log_llm_response(sse, sum_call, request_id, loop_id, active_budget + 1,
                          duration_ms=(time.monotonic() - sum_started) * 1000,
                          content=summary or "", finish_reason="stop")
        if summary:
            final_parts.append(summary)
        sse({"type": "agent_end", "reason": "max_rounds",
             "stalled": bool(stall_cfg["enabled"] and tracker.streak),
             "extensions_used": extensions_used})

    if result_meta is not None:
        # 各 break 路径（出错 / 用户停止 / max_rounds 收尾）未设置时的默认值；
        # 截断与续写轮数只在"最终答案"分支设置
        result_meta.setdefault("truncated", False)
        result_meta.setdefault("continue_rounds", 0)
    return "".join(final_parts)


def run_subtasks(
    raw_tasks: Any,
    *,
    base_messages: list[dict],
    model,
    config: dict[str, Any] | None,
    temperature: float | None,
    max_tokens: int | None,
    reasoning_budget: int | None = None,
    stop_event,
    task_stops: dict[int, threading.Event] | None,
    sse: Callable[[dict], None],
    bash_cfg: dict | None,
    cwd: str | None,
    request_prompt: str | None,
    skills_ctx: dict | None = None,
    history_folder: str | None = None,
    sub_tools: list[dict] | None = None,
    request_id: str | None = None,
    split_records: list[dict] | None = None,
    need_summary: bool = True,
    full_results: list[dict] | None = None,
    sub_max_rounds: int | None = None,
) -> dict:
    """
    执行 run_tasks 工具：把模型给出的子任务清单按 group 并行/分批执行。

    返回回喂给父级模型的工具结果 dict：
        {"ok": bool, "count": n, "tasks": [{title, group, ok, stopped, content}],
         "need_summary": bool, "note": ...}
    content 已按 SUBTASK_RESULT_CHARS 截断（完整内容已实时流给前端）。

    need_summary=False 时父循环跳过汇总轮，此时**完整**子任务结果通过
    full_results（调用方传入的列表）收集，供父循环直接拼接为最终答案；
    该列表不进 tool 消息，不增加回喂 token。

    执行语义（与 /api/tasks 一致）：
      - 相同 group 的子任务并发跑（各自独立 agent loop、独立停止信号）；
      - 不同 group 按序号先后执行（后一批能看到前一批产出的累积上下文——
        这里简化为各自独立上下文 + 结果汇总，依赖编排由模型在指令里描述）。

    split_records（可选）：调用方传入的列表，每执行完一个子任务追加一条
      {"user_msg_id", "msg_id", "title", "instruction", "group", "content", "stopped"}
      ——服务端据此把子任务消息按同一批 id 落盘 context.json（前端事后 persist
      时按 id 合并去重，两边不会重复）。
    """
    tasks = normalize_agent_tasks(raw_tasks, max_tasks=MAX_SUBTASKS)
    if not tasks:
        return {"ok": False, "error": "任务清单为空或无效（需 2 个以上含 title/instruction 的子任务）"}

    # 先把拆分结果告知前端：抽屉里画任务链、会话里准备分栏块。
    # request_id 一并下发：前端分栏列的「停止」按钮靠它调 /api/cancel
    # 单任务中断（并发多条对话时也不会指错请求）。
    sse({"type": "tasks_plan",
         "tasks": [{"title": t["title"], "instruction": t["instruction"],
                    "group": t["group"]} for t in tasks],
         "prompt": request_prompt or "",
         "request_id": request_id or ""})

    # 按 group 分组（同组并行、异组按序）
    group_map: dict[int, list[int]] = {}
    for i, t in enumerate(tasks):
        group_map.setdefault(t["group"], []).append(i)

    results: dict[int, str] = {}
    rlock = threading.Lock()

    def _run_one(i: int) -> None:
        t = tasks[i]
        te = threading.Event()
        if task_stops is not None:
            task_stops[i] = te
        sub_msg_id = str(uuid.uuid4())
        # 子任务消息 id 由后端统一生成（user/assistant 各一）：task_start 下发，
        # 前端用同一批 id 渲染与持久化，后端落盘也用同一批 id——按 id 合并不会重复。
        sub_user_id = str(uuid.uuid4())
        # 子任务痕迹（思考 + 工具轨迹）按子消息 id 落盘，刷新后可按 id 回放。
        # 思考文本按分片到达（每片 12 字），逐片落盘会放大成上百次整文件写，
        # 这里做时间节流（≥0.4s 一写）+ 结束补写，内容不丢。
        sub_trace: list[dict] = []
        sub_diffs: list[dict] = []
        # 与父任务同构的按轮分组痕迹：分栏刷新回放时，每段思考紧贴该轮工具卡片。
        sub_rounds: dict[int, dict] = {}
        pending_reasoning: list[tuple[int, str]] = []
        last_hist_write = [0.0]

        def _sub_round_of(obj: dict) -> int:
            try:
                return max(1, int(obj.get("round") or 1))
            except (TypeError, ValueError):
                return 1

        def _sub_round_slot(r: int) -> dict:
            return sub_rounds.setdefault(
                r, {"round": r, "reasoning": "", "tools": []})

        def _sub_rounds_snapshot() -> list[dict]:
            return [sub_rounds[k] for k in sorted(sub_rounds)]

        def _flush_reasoning(force: bool = False) -> None:
            if not history_folder or not pending_reasoning:
                return
            now = time.monotonic()
            if force or now - last_hist_write[0] >= 0.4:
                last_hist_write[0] = now
                delta_all = "".join(t for _, t in pending_reasoning)
                for r, t in pending_reasoning:
                    _sub_round_slot(r)["reasoning"] += t
                pending_reasoning.clear()
                save_agent_history(history_folder, sub_msg_id, {
                    "reasoning_delta": delta_all,   # 兼容旧的单字段全量文本
                    "rounds": _sub_rounds_snapshot(),
                })

        def sub_sse(obj: dict) -> None:
            o = dict(obj)
            o["task_index"] = i
            ty = o.get("type")
            if ty == "llm_log" and isinstance(o.get("entry"), dict):
                # 日志面板按 (request_id, task_index) 把子任务的模型调用归到父请求下
                o["entry"] = {**o["entry"], "task_index": i}
            if ty in ("agent_end", "usage"):
                # 子任务的结束事件不外抛（前端的 agent_end 属于父任务）；
                # 但痕迹要落盘，供刷新回放
                if ty == "agent_end" and history_folder:
                    _flush_reasoning(force=True)
                    save_agent_history(history_folder, sub_msg_id, {
                        "end_reason": o.get("reason") or "",
                        "rounds": _sub_rounds_snapshot(),
                    })
                return
            if history_folder and ty in ("reasoning", "delta_retract"):
                # delta_retract 是流式工具轮被撤回的正文，同样属于思考块内容；
                # 旧写法只认 reasoning，刷新回放时这段会凭空消失。
                pending_reasoning.append((_sub_round_of(o), o.get("content") or ""))
                _flush_reasoning()
            elif history_folder and ty == "tool_call":
                _flush_reasoning(force=True)
                # 与父任务共用构造函数：完整参数旁路落盘（不进模型上下文）
                entry = tool_hist.tool_entry_from_event(o)
                entry["round"] = _sub_round_of(o)
                _sub_round_slot(entry["round"])["tools"].append(entry)
                sub_trace.append(entry)
                save_agent_history(history_folder, sub_msg_id, {
                    "tools": list(sub_trace),
                    "rounds": _sub_rounds_snapshot(),
                })
            elif history_folder and ty == "tool_result":
                _flush_reasoning(force=True)
                cid = o.get("call_id") or ""
                try:
                    r = json.loads(o.get("result") or "{}")
                except (TypeError, ValueError):
                    r = {}
                for item in reversed(sub_trace):
                    if item.get("call_id") == cid:
                        item.update({
                            "ok": bool(o.get("ok")),
                            "exit_code": r.get("exit_code"),
                            "stdout": r.get("stdout") or "",
                            "stderr": r.get("stderr") or "",
                            "truncated": bool(r.get("truncated")),
                            "duration_ms": o.get("duration_ms") or 0,
                        })
                        break
                save_agent_history(history_folder, sub_msg_id, {
                    "tools": list(sub_trace),
                    "rounds": _sub_rounds_snapshot(),
                })
            elif history_folder and ty == "file_diff":
                # 子任务分栏的文件改动痕迹：刷新后按子消息 id 回放，
                # 与父消息互不串台（父级 sse_agent 对带 task_index 的事件直接转发）。
                sub_diffs.extend(o.get("changes") or [])
                save_agent_history(history_folder, sub_msg_id,
                                   {"diffs": list(sub_diffs)})
            sse(o)

        # task_index 必带：/api/chat（agent 自动拆分）路径下，前端 handleChunk
        # 只把带 task_index 的事件路由给分栏渲染（handleTaskChunk）；缺失会被
        # 静默丢弃——实测导致抽屉任务卡永远停在"待执行"、分栏列根本不渲染。
        # /api/tasks 路径不受影响（前端直连 handleTaskChunk，用 obj.index 定位）。
        sse({"type": "task_start", "index": i, "task_index": i, "total": len(tasks),
             "group": t["group"], "msg_id": sub_msg_id,
             "user_msg_id": sub_user_id,
             "task": {"title": t["title"], "instruction": t["instruction"]}})
        try:
            # 子任务上下文瘦身：不再把全量历史塞给每个子任务（N 个子任务就
            # 重复承担 N 次固定成本，且 instruction 本就要求自包含，陈旧历史
            # 多为噪声）。改为：系统提示 + 最近 2 条非系统消息 + 原始用户需求
            # （request_prompt，帮子任务对齐意图）+ 本条子任务指令。
            sys_msgs = [m for m in base_messages
                        if isinstance(m, dict) and m.get("role") == "system"]
            recent = [m for m in base_messages
                      if isinstance(m, dict) and m.get("role") != "system"][-2:]
            sub_messages = list(sys_msgs) + list(recent)
            if request_prompt:
                # 原始需求仅作背景：必须显式限定“只完成下面的子任务指令”，
                # 否则子任务会去执行原始需求里写给父模型的操作（如“必须走
                # run_tasks”），而子任务只有 run_bash——实测每个子任务因此
                # 多打一轮无用的工具调用。
                sub_messages.append({
                    "role": "user",
                    "content": (f"【用户的原始需求】{request_prompt}\n\n"
                                "（以上是背景，仅说明任务由来。请只完成下面这条子任务"
                                "指令，不要回答原始需求中的其他部分，也不要执行原始"
                                "需求中提到的工具调用。）"),
                    "include_in_context": True,
                })
            sub_messages.append({
                "role": "user", "content": t["instruction"], "include_in_context": True,
            })
            content = ""
            sub_meta: dict = {}
            try:
                content = run_agent_loop(
                    sub_messages,
                    config=config,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    reasoning_budget=reasoning_budget,
                    max_rounds=sub_max_rounds or DEFAULT_MAX_ROUNDS,
                    stop_event=te,
                    sse=sub_sse,
                    tools=sub_tools,
                    bash_cfg=bash_cfg,
                    skills_ctx=skills_ctx,
                    cwd=cwd,
                    model=model,
                    # 子任务不再拆分（防递归）：不传 task_stops / request_prompt；
                    # request_id 照常传入——llm 日志靠它把子任务的模型调用
                    # 归并到父请求下（前端再按 task_index 分块展示）；
                    # task_index=i 让子任务内执行的 bash 带上它登记，使整列
                    # “停止”能按 req_id+task_index 精确杀掉该子任务的 bash
                    request_id=request_id,
                    task_index=i,
                    # 回填"最终答案是否仍被截断 / 自动续写几轮"，
                    # 供下方 task_done 带 truncated 标记（前端分栏列给可见提示）
                    result_meta=sub_meta,
                ) or ""
            except Exception as e:  # noqa: BLE001
                content = ""
                sse({"type": "error", "task_index": i, "message": f"子任务执行失败：{e}"})
            _flush_reasoning(force=True)  # 兜底补写（异常路径也可能没发 agent_end）
            with rlock:
                results[i] = content
            if split_records is not None:
                with rlock:
                    split_records.append({
                        "index": i,
                        "user_msg_id": sub_user_id, "msg_id": sub_msg_id,
                        "title": t["title"], "instruction": t["instruction"],
                        "group": t["group"], "content": content,
                        "stopped": bool(te.is_set()),
                    })
            if full_results is not None:
                # need_summary=False 时父循环直接用这些完整结果拼最终答案，
                # 不走汇总调用。与 split_records 的区别：不带消息 id、不落盘，
                # 仅内存传递，且不进回喂给模型的 tool 消息（不加 token）。
                with rlock:
                    full_results.append({
                        "index": i, "title": t["title"],
                        "content": content,
                        "truncated": bool(sub_meta.get("truncated")),
                        "stopped": bool(te.is_set()),
                    })
            sse({"type": "task_done", "index": i, "task_index": i, "content": content,
                 "stopped": bool(te.is_set()),
                 # 子任务答案自动续写后仍被 max_tokens 截断：标记下发，
                 # 前端分栏列显示"⚠️ 已截断"提示（与 /api/tasks 路径一致）
                 "truncated": bool(sub_meta.get("truncated"))})
        except Exception as e:  # noqa: BLE001
            # 兜底：task_start 之后的任何意外（如连接断开导致写失败）都不能
            # 让线程静默死掉——必须补发 task_done，否则前端该列永远“执行中”
            if split_records is not None:
                with rlock:
                    split_records.append({
                        "index": i,
                        "user_msg_id": sub_user_id, "msg_id": sub_msg_id,
                        "title": t["title"], "instruction": t["instruction"],
                        "group": t["group"], "content": "",
                        "stopped": True,
                    })
            try:
                sse({"type": "error", "task_index": i, "message": f"子任务收尾异常：{e}"})
                sse({"type": "task_done", "index": i, "task_index": i, "content": "",
                     "stopped": True})
            except Exception as e:
                diag.warn_exc("agent", f"补发 task_done 失败（task_index={i}）", e)

    try:
        for g in sorted(group_map.keys()):
            if stop_event is not None and stop_event.is_set():
                break
            idxs = group_map[g]
            if len(idxs) == 1:
                _run_one(idxs[0])
            else:
                threads = []
                for i in idxs:
                    th = threading.Thread(target=_run_one, args=(i,))
                    th.start()
                    threads.append(th)
                for th in threads:
                    th.join()
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"子任务执行异常：{e}"}

    out_tasks = []
    for i, t in enumerate(tasks):
        c = results.get(i, "")
        stopped = bool(task_stops and task_stops.get(i) and task_stops[i].is_set())
        shown = c[:SUBTASK_RESULT_CHARS]
        if len(c) > SUBTASK_RESULT_CHARS:
            shown += f"\n…[子任务结果已截断，原长 {len(c)} 字符]"
        out_tasks.append({"title": t["title"], "group": t["group"],
                          "ok": bool(c) and not stopped, "stopped": stopped,
                          "content": shown})
    if need_summary:
        note = ("以上为各子任务的执行结果（内容可能已截断，完整内容已展示给用户）。"
                "请综合这些结果，直接回答用户的最初需求：融合各子任务结论、去重、"
                "补上全局视角，不要逐条复述，也不要再调用 run_tasks。")
    else:
        note = ("以上各子任务的结果即为最终交付物，已直接展示给用户，无需再汇总。"
                "如用户还有后续问题，直接回答即可，不要再次调用 run_tasks。")
    return {
        "ok": True,
        "count": len(tasks),
        "tasks": out_tasks,
        "need_summary": bool(need_summary),
        "note": note,
    }


def _summarize_after_max_rounds(
    model,
    work: list[dict],
    *,
    temperature: float | None,
    max_tokens: int | None,
    reasoning_budget: int | None = None,
    force_disable_thinking: bool = False,
    disable_thinking_override: bool | None = None,
    sse: Callable[[dict], None],
    stop_event=None,
) -> str:
    """
    达到工具轮数上限后的收尾：不带 tools 再调一次模型，要求其基于
    已执行的步骤与结果输出总结。失败时返回空串（调用方已有轨迹可落盘）。
    与主循环一致走流式（实时推送）；流式失败且未推送内容时降级非流式。
    """
    if stop_event is not None and stop_event.is_set():
        return ""
    closing = {
        "role": "user",
        "content": (
            "【系统提示】工具调用轮数已达上限，现在不能再调用任何工具。"
            "请基于以上已经执行的步骤与结果，直接给出当前任务的总结："
            "说明已完成什么、取得了什么结果、还剩什么（如有）。"
        ),
    }
    kwargs = {
        "model": model.model_id,
        "messages": work + [closing],
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    sres = _stream_model_call(model, kwargs, sse=sse, stop_event=stop_event,
                              reasoning_budget=reasoning_budget,
                              force_disable_thinking=force_disable_thinking,
                              disable_thinking_override=disable_thinking_override)
    if sres["error"] is not None:
        if sres["pushed"]:
            # 已推送部分内容：已显示的部分即为总结，另报一条中断提示
            sse({"type": "error", "message": f"收尾总结中断：{sres['error']}"})
            return sres["content"]
        try:
            resp = _create_with_fallback(model.client, kwargs | {"stream": False},
                                         reasoning_budget=reasoning_budget)
        except Exception as e:  # noqa: BLE001
            sse({"type": "error", "message": f"收尾总结失败：{e}"})
            return ""
        choices = _msg_field(resp, "choices") or []
        choice = choices[0] if choices else None
        m = _msg_field(choice, "message") if choice is not None else None
        content = (_msg_field(m, "content") or "") if m is not None else ""
        reasoning_text = ((_msg_field(m, "reasoning_content") or "")
                          if m is not None else "")
        if reasoning_text:
            _push_text(sse, reasoning_text, event_type="reasoning")
        if not content and reasoning_text:
            content = reasoning_text
        if content:
            _push_text(sse, content)
        return content
    return sres["content"]
