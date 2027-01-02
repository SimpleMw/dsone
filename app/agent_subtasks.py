from __future__ import annotations

import json
import threading
import time
import uuid
from typing import Any, Callable

from . import diag
from . import tool_history as tool_hist
from .agent_text_tools import _msg_field
from .agent_tools_exec import _stream_model_call, _push_text
from .llm import UNFINISHED_ANSWER_PLACEHOLDER, _create_with_fallback

# run_tasks：单次拆分的子任务数量上限（防止模型过度发散）
MAX_SUBTASKS = 6
# run_tasks：回喂给父级模型的单条子任务结果长度上限（字符）
SUBTASK_RESULT_CHARS = 1500
from .tasks import normalize_agent_tasks
from .workspace import save_agent_history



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
    split_seq: int = 0,          # 本次拆分调用的序号（落盘 _seq，回放定位用）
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

    split_seq：本次拆分调用的序号，写进每条 split_record 的 seq 字段。
    split_records（可选）：调用方传入的列表，每执行完一个子任务追加一条
      {"user_msg_id", "msg_id", "title", "instruction", "group", "seq",
       "content", "stopped"}
      ——seq 为本次拆分调用序号，落盘时参与排序并写进消息的 _seq，
      前端回放据此把明细切块挂回各自轮次位置。
      ——服务端据此把子任务消息按同一批 id 落盘 context.json（前端事后 persist
      时按 id 合并去重，两边不会重复）。
    """
    # 延迟导入：agent_loop 顶部 import 本模块（run_subtasks），
    # 本模块再顶部 import agent_loop 会循环；函数内导入运行时解析无碍。
    from .agent_loop import (DEFAULT_MAX_ROUNDS, _build_sub_tools,
                             run_agent_loop)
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
         "request_id": request_id or "",
         # 本次拆分调用的序号：与 split_record.seq / 落盘 _seq 同源，
         # 前端据此给明细容器打 dataset.seq，回放时按它切块归位
         "seq": split_seq})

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
                        # 结束细分（answer / answer_empty / model_error /
                        # stopped）：只落 end_reason 时看不出子任务是真给出
                        # 结论，还是空收尾 / 报错收尾
                        "end_detail": o.get("detail") or "",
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
                        "index": i, "seq": split_seq,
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
                        "index": i, "seq": split_seq,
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
    # 经 agent_loop 模块属性间接引用：测试打桩（替换 AL._stream_model_call）
    # 与主循环共用同一解析点，避免模块级导入绑定导致打桩失效。
    import app.agent_loop as _al
    sres = _al._stream_model_call(model, kwargs, sse=sse, stop_event=stop_event,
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
    content = sres.get("content") or ""
    if content and content != UNFINISHED_ANSWER_PLACEHOLDER:
        return content
    # 流式正常结束却没拿到正文（思考模式把预算吃光 / 服务端只回 reasoning）：
    # 旧实现在这里静默返回空串，调用方照旧发 agent_end(completed)，前端于是
    # 显示「完成了」却没有结论（2026-12-30 07:14 会话实测）。这里按优先级兜底：
    #   ① 本轮 reasoning 当总结（思考里通常已有结论，至少比空白强）；
    #   ② 都没有 → 推短占位并标记 unfinished，让前端显式提示「未形成结论」。
    reasoning_text = (sres.get("reasoning") or "").strip()
    if reasoning_text:
        if not sres.get("pushed"):
            _push_text(sse, reasoning_text, event_type="reasoning")
        _push_text(sse, reasoning_text)
        return reasoning_text
    _push_text(sse, UNFINISHED_ANSWER_PLACEHOLDER)
    sse({"type": "agent_summary_empty",
         "message": "收尾总结未产出正文（模型只回了思考或空响应）"})
    return UNFINISHED_ANSWER_PLACEHOLDER

