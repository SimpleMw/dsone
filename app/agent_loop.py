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
                              "detail": str,       # reason=completed 的细分：
                              #   answer（正常给出最终答案）
                              #   answer_empty（本轮既无正文也无思考，未形成结论）
                              #   model_error（模型调用失败 / 无有效响应）
                              #   stopped（用户点停止 / 看门狗超时）
                              # reason 非 completed 时为空串。与 reason 一起落盘，
                              # 复盘时才能区分「真完成」与「出错后当完成收尾」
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
from .agent_text_tools import (_ACTION_RE, _force_first_tool_call,  # noqa: F401
    _has_text_tool_markers, _extract_text_tool_calls, _strip_text_tool_calls,
    _is_unfinished_answer, _reasoning_overlap_ratio,
    _msg_field)  # 非流式降级路径解析 resp 字段用
from .agent_tools_exec import (_round_cache, _normalize_tool_calls, _parse_arguments,
    _parse_error_result, _placeholder_arguments_result, _disabled_tool_result,
    _truthy, _join_subtask_results, _tool_names, _log_llm_call, _log_llm_response,
    _log_tool_running, _log_tool_done, _build_sub_tools, _execute_tool,
    _CHUNK_CHARS,
    _assistant_message, _push_text, _accum_tool_call_frag, _stream_model_call)
from .agent_steering import _merge_same_role, apply_steering, _attach_round
from .agent_subtasks import run_subtasks, _summarize_after_max_rounds  # noqa: F401

# 工具调用最大轮数（超过即收尾，防止模型反复调工具不收敛）
DEFAULT_MAX_ROUNDS = 8


# 长命令心跳间隔（秒）：命令执行超过该间隔就推送一次 tool_progress
_PROGRESS_INTERVAL = 5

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



# 本轮模型调用的 KV 前缀缓存命中统计（线程局部：并行子任务各跑在自己线程里，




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
    # 本轮第几次拆分调用（run_tasks / orchestrate 共用一个计数器）：随每条
    # split_record 落盘为 seq，前端回放时据此把明细切块挂到各自轮次位置。
    split_seq: list[int] | None = None,
    request_id: str | None = None,
    result_meta: dict | None = None,
    task_index: int | None = None,
    trace_out: list[dict] | None = None,
    steering=None,
    force_disable_thinking: bool = False,
    worker_sender: str | None = None,
    worker_bb=None,
    custom_handler=None,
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
        split_seq:       单元素列表 [起始序号]，每次拆分调用自增；子任务记录
                         带 seq 落盘，前端回放按 seq 把明细切块归到各自轮次。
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
            sse({"type": "agent_end", "reason": "stopped", "detail": "stopped"})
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
        # 经本模块命名空间间接解析：测试打桩（替换 agent_loop._stream_model_call）
        # 与收尾总结（agent_subtasks）共用同一解析点。
        import app.agent_loop as _self
        sres = _self._stream_model_call(model, kwargs, sse=sse, stop_event=stop_event,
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
                sse({"type": "agent_end", "reason": "completed",
                     "detail": "model_error"})
                break
            choices = _msg_field(resp, "choices") or []
            choice = choices[0] if choices else None
            m = _msg_field(choice, "message") if choice is not None else None
            if m is None:
                _log_llm_response(sse, call_entry, request_id, loop_id, _round + 1,
                                  duration_ms=(time.monotonic() - round_started) * 1000,
                                  error="模型未返回有效响应", extra={"fallback": True})
                sse({"type": "error", "message": "模型未返回有效响应"})
                sse({"type": "agent_end", "reason": "completed",
                     "detail": "model_error"})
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
            sse({"type": "agent_end", "reason": "completed",
                 "detail": "model_error"})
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
                sse({"type": "agent_end", "reason": "stopped",
                     "detail": "stopped"})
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
            # 本轮最终答案是否为「模型什么都没吐」（区别于半成品被撤回）
            _answer_empty = False
            content = _strip_text_tool_calls(raw_content)
            unfinished = (bool(sres.get("unfinished"))
                          or _is_unfinished_answer(
                              raw_content, cur_reasoning,
                              finish_reason=round_finish,
                              reasoning_all=reasoning_all))
            # 空正文兜底：模型这一轮没发工具调用（= 自称给出最终答案），却一个
            # 正文字都没吐——思考模式把预算全吃进 reasoning 通道，或流式只回了
            # reasoning_content。_is_unfinished_answer 对空串判 False（它防的是
            # 「半成品被当答案」，不管「什么都没有」），于是旧实现在这里直接
            # 发 agent_end(reason=completed)，前端渲染成正常完成、context.json
            # 落一条空 assistant（2026-12-30 07:33 会话实测：35 轮工具调用后
            # 最终答案 = ""，end_reason=completed）。与收尾总结同策：
            # ① 本轮 reasoning 当答案（思考里通常已有结论，比空白强）；
            # ② 都没有 → 短占位 + unfinished，让前端显式提示「未形成结论」。
            if not raw_content.strip():
                _reason_fallback = (sres.get("reasoning") or "").strip()
                if _reason_fallback:
                    if not streamed:
                        # 非流式降级路径：思考还没推给前端，先补进折叠块
                        _push_text(sse, _reason_fallback, event_type="reasoning")
                    _push_text(sse, _reason_fallback)
                    raw_content = _reason_fallback
                    content = _reason_fallback
                    unfinished = False
                else:
                    _push_text(sse, UNFINISHED_ANSWER_PLACEHOLDER)
                    raw_content = UNFINISHED_ANSWER_PLACEHOLDER
                    content = UNFINISHED_ANSWER_PLACEHOLDER
                    unfinished = True
                    _answer_empty = True   # 供下方 agent_end / result_meta 细分
                    sse({"type": "agent_answer_empty",
                         "message": "本轮最终答案未产出正文（模型只回了思考或空响应）"})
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
                cres = _self._stream_model_call(model, cont_kwargs, sse=sse,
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
            # 结束细分：unfinished 既可能是「本轮空正文」（answer_empty），
            # 也可能是「半成品被撤回」（正文已挪进思考块，不算空）
            _end_detail = "answer_empty" if _answer_empty else "answer"
            if result_meta is not None:
                result_meta["truncated"] = still_truncated
                result_meta["continue_rounds"] = cont_rounds
                result_meta["unfinished"] = unfinished
                result_meta["finish_reason"] = round_finish
                result_meta["detail"] = _end_detail
            sse({"type": "agent_end", "reason": "completed",
                 "detail": _end_detail,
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
              _wsender=None, _wbb=None, _ch=None) -> dict:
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
                                       worker_bb=_wbb,
                                       custom_handler=_ch)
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
                                                  _wbb=worker_bb,
                                                  _ch=custom_handler)
            else:
                # 并行工具调用：模型一次性返回多个独立命令 → 并发执行，各自独立收发结果。
                # 任意一条被前端单独取消（/api/cancel 带 task_index / call_id）时，
                # stop_event 置位即可让对应 run_bash 在超时/下一轮退出。
                rlock = threading.Lock()
                threads = []

                def _worker(tc, arguments, command, call_id) -> None:  # noqa: E301
                    r = _exec_one(tc, arguments, command, call_id,
                                  task_index=task_index,
                                  _wsender=worker_sender, _wbb=worker_bb,
                                  _ch=custom_handler)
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
            # 本次拆分调用的序号：同一次调用产生的所有子任务共享同一个 seq。
            # 序号在**每次派发前**自增（不是每个子任务各加一个），所以一轮里
            # 连续调两次 run_tasks 会得到 0 和 1 两个批次，落盘排序与前端切块
            # 都按它分组。split_seq=None（不传）时恒为 0，退化成单批次。
            _seq = (split_seq[0] if split_seq is not None else 0)
            if split_seq is not None:
                split_seq[0] += 1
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
                    split_seq=_seq,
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
            _seq = (split_seq[0] if split_seq is not None else 0)
            if split_seq is not None:
                split_seq[0] += 1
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
                    split_seq=_seq,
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
                "no_change": False, "no_change_rounds": 0,
                "repeated": [], "hint": "", "no_change_hint": ""})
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
        # 连续无文件改动（只读探索）引导：与 stall_hint 同机制——只写进当轮
        # tool 结果字段（新增 token，不动 L0 前缀），不改 streak / 续期 / 拦截。
        if obs.get("no_change_hint"):
            for r in results_by_id.values():
                if isinstance(r, dict):
                    r["no_change_hint"] = obs["no_change_hint"]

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
        # 口径必须与 no_tools_this_round 一致：本轮之后已经没有「挂工具的轮」了
        # 就回告 0，否则模型看到 rounds_left>0 会继续发工具调用，白烧掉收尾轮
        # （2026-12-30 07:14 会话：第 6 轮回告 54，实际预算只剩收尾轮）。
        _next_can_extend = tracker.can_extend(base_budget, extensions_used)
        _no_more_tool_rounds = (not _next_can_extend
                                and _round + 1 >= active_budget)
        for r in results_by_id.values():
            if isinstance(r, dict):
                r["rounds_left"] = (0 if _no_more_tool_rounds
                                    else max(0, active_budget - (_round + 1)))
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
            sse({"type": "agent_end", "reason": "completed", "detail": "answer"})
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
        # 收尾总结没产出正文（模型只回思考 / 空响应）：绝不报 completed，
        # 由 result_meta 标 unfinished，让前端显示「未形成结论」而非「完成了」。
        _summary_empty = not (summary or "").strip()
        if _summary_empty and result_meta is not None:
            result_meta["unfinished"] = True
            # 收尾总结空 = 本轮没形成结论，done 事件与 completion 段都要带出
            result_meta["detail"] = "answer_empty"
        sse({"type": "agent_end", "reason": "max_rounds",
             "stalled": bool(stall_cfg["enabled"] and tracker.streak),
             "extensions_used": extensions_used,
             "unfinished": _summary_empty})

    if result_meta is not None:
        # 各 break 路径（出错 / 用户停止 / max_rounds 收尾）未设置时的默认值；
        # 截断与续写轮数只在"最终答案"分支设置
        result_meta.setdefault("truncated", False)
        result_meta.setdefault("continue_rounds", 0)
    return "".join(final_parts)


