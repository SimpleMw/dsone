from __future__ import annotations

from typing import Any, Callable

from . import steering as steer_mod
from .llm import _merge_content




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

