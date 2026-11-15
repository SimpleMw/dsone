"""
LLM 对话日志（内存环形缓冲，**不持久化**）。

记录"实际发给大模型的内容"与大模型的真实返回，供前端「日志面板」：
  - 实时查看：日志条目随 SSE 以 {"type": "llm_log", "entry": {...}} 事件推送；
  - 刷新后回看：本服务进程内的历史存于内存环形缓冲，GET /api/llm_log 读取。
进程重启即清空——当前只做展示与调优参考，不落盘。

条目类型（entry["kind"]）：
  request      一次请求开始：模型 / 模式(agent|chat|tasks|plan) / 采样参数 / 挂载工具 / 用户需求
  llm_call     一轮模型调用：**完整 messages** + 调用参数（temperature / max_tokens / tools）
  llm_response 对应一轮的返回：content / tool_calls（原始 arguments 字符串）/ finish_reason / 耗时 / 错误
  tool_exec    一次工具执行：参数、命令、退出码、输出、耗时（先 status=running，后 done/failed）
  context      上下文策略执行情况（丢弃 / 摘要压缩）
  agent_end    一次请求结束及原因（completed / max_rounds / stopped）

线程安全：agent 并行工具、并行子任务、并行任务批次都会多线程写日志。
"""
from __future__ import annotations

import datetime
import json
import threading
import uuid
from typing import Any, Callable

# 环形缓冲容量（按"条"计）：一次 8 轮 agent 对话约 20~30 条，
# 300 条约覆盖最近 10 次请求，内存占用通常几 MB（大头是每轮的完整 messages）
MAX_ENTRIES = 300

_lock = threading.Lock()
_entries: list[dict] = []


def _now() -> str:
    return datetime.datetime.now().isoformat(timespec="milliseconds")


def safe_copy(obj: Any) -> Any:
    """把任意对象转成可 JSON 序列化的形态（不可序列化的字段降级为字符串）。

    用于记录"实际发给大模型的 messages"——调用方可能在同一条 dict 上继续
    追加字段，快照必须与发出时刻一致，因此做深拷贝。
    """
    try:
        return json.loads(json.dumps(obj, ensure_ascii=False, default=str))
    except (TypeError, ValueError):
        return str(obj)


def record(entry: dict) -> dict:
    """登记一条日志（自动补 id / at），返回入栈条目（超出容量淘汰最旧）。"""
    e = dict(entry or {})
    e.setdefault("id", uuid.uuid4().hex[:12])
    e.setdefault("at", _now())
    if not e.get("kind"):
        e["kind"] = "unknown"
    with _lock:
        _entries.append(e)
        if len(_entries) > MAX_ENTRIES:
            del _entries[: len(_entries) - MAX_ENTRIES]
    return e


def emit(sse: Callable[[dict], None] | None, entry: dict) -> None:
    """把日志条目以 llm_log 事件推给前端（sse 为 None 时仅入缓冲，供刷新后回看）。"""
    if sse is None:
        return
    try:
        sse({"type": "llm_log", "entry": entry})
    except Exception:  # noqa: BLE001  推送失败不影响记录（连接断开时后端仍在跑）
        pass


def log_event(sse: Callable[[dict], None] | None, kind: str, **fields: Any) -> dict:
    """登记一条日志并实时推给前端，返回入栈条目（保存引用可后续原地更新）。"""
    entry = record({"kind": kind, **fields})
    emit(sse, entry)
    return entry


def update_and_emit(sse: Callable[[dict], None] | None, entry: dict | None,
                    **patch: Any) -> dict:
    """原地更新已登记的条目（工具执行结果回填等）并推送更新后的完整条目。

    entry 为 None（极端情况：条目已被淘汰）时补登一条新条目，前端按 call_id 兜底匹配。
    """
    if entry is None:
        return log_event(sse, "tool_exec", **patch)
    # 回填与快照读必须互斥：GET /api/llm_log 的 json.dumps 遍历同一个 dict 时
    # 若被插入新键会抛 "dictionary changed size during iteration"（接口 500）。
    with _lock:
        entry.update(patch)
        snap = safe_copy(entry)
    emit(sse, snap)
    return entry


def snapshot(limit: int = 0) -> list[dict]:
    """取日志快照（**新的在前**）。limit <= 0 返回全部。"""
    with _lock:
        # 深拷贝：调用方随后会在锁外 json.dumps，不能返回缓冲内共享 dict 的引用
        items = [safe_copy(e) for e in _entries]
    items.reverse()
    if limit and limit > 0:
        items = items[:limit]
    return items


def clear() -> None:
    """清空全部日志（前端「清空」按钮用）。"""
    with _lock:
        _entries.clear()
