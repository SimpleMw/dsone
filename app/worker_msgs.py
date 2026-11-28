# -*- coding: utf-8 -*-
"""Worker 间通信（orchestrate 专用）：send_message 工具 + 邮箱注册表。

设计（方案 B：worker 直连，不经 supervisor 中转）：
  - 每个 worker 在 _run_worker 里创建自己的 SteeringMailbox 并 register；
  - worker A 调 send_message(target=t2, content=...) → 直接 post 到 t2 的邮箱；
  - t2 在下一轮边界 drain 并以 role=user 消息收到（KV 前缀缓存安全，
    与 /api/steer 同一注入机制，见 steering.py 的缓存铁律）；
  - 发送方 tid 用 threading.local 携带（worker 各自独立线程）；
  - 所有消息同时写黑板 events（kind=worker-msg）与 blackboard 段
    agent-communications 键，supervisor 下一波规划时通过黑板快照可见——
    supervisor 从"中转"变成"审计"，零额外 LLM 调用。

护栏：
  - 目标未启动/已结束/邮箱关闭时不再丢弃：排队到黑板 pending_msgs，
    目标任务启动时取走注入（延迟投递，跨波次可达）；始终未被取走的
    在编排收尾时统一标记「未送达」写回黑板；
  - 回执带 delivery=mailbox|queued，反映真实投递通道，不再一律报「已发送」；
  - 不能发给自己；邮箱自带 max_pending=8 / max_chars=2000 上限防刷屏；
  - 工具描述锁死"只传关键信息"，禁止闲聊。
"""
from __future__ import annotations

import threading

from . import steering as steer_mod

_lock = threading.Lock()
_boxes: dict[str, dict] = {}
_prepared: dict[str, steer_mod.SteeringMailbox] = {}
_tls = threading.local()


def bind(tid: str, mb: steer_mod.SteeringMailbox, bb=None) -> None:
    """worker 线程启动时调用：登记自己的 tid / 黑板引用。"""
    _tls.tid = str(tid)
    _tls.bb = bb


def unbind() -> None:
    _tls.tid = None
    _tls.bb = None


def current_tid() -> str | None:
    return getattr(_tls, "tid", None)


def _current_bb():
    return getattr(_tls, "bb", None)


def register(tid: str, mb: steer_mod.SteeringMailbox, bb=None) -> None:
    """登记一个在跑 worker 的邮箱（_run_worker 启动时调用）。bb 供审计留痕。"""
    with _lock:
        _boxes[str(tid)] = {"mb": mb, "status": "running", "bb": bb}


def prepare(tid: str, bb=None) -> None:
    """波次启动前预注册邮箱，消除同波 A→B 的注册竞态。

    不预注册时，A 的线程可能抢在 B 的 register 之前调 send_message，
    消息被降级到黑板 pending_msgs 排队；而 B 随后 take_msgs 时消息还没
    入队，最终被收尾清算标成「未送达」——消息实际到不了同波同伴
    （test_worker_sender 桩测试复现）。
    """
    tid = str(tid)
    with _lock:
        mb = steer_mod.SteeringMailbox("worker:" + tid)
        _boxes[tid] = {"mb": mb, "status": "running", "bb": bb}
        _prepared[tid] = mb


def claim(tid: str, bb=None) -> steer_mod.SteeringMailbox:
    """worker 启动时取预注册邮箱；未预注册则新建（兼容独立调用路径）。"""
    tid = str(tid)
    with _lock:
        mb = _prepared.pop(tid, None)
        existing = (_boxes.get(tid) or {}).get("mb")
    if mb is None:
        mb = existing or steer_mod.SteeringMailbox("worker:" + tid)
    register(tid, mb, bb)   # 走公开 API（测试 spy 可见），并同步 bb 引用
    return mb


def unregister(tid: str) -> None:
    """worker 结束时调用：注销并关邮箱，杜绝发给已死 worker。"""
    with _lock:
        _prepared.pop(str(tid), None)
        b = _boxes.pop(str(tid), None)
    if b is not None:
        b["mb"].close()


def running_targets() -> list[dict]:
    """当前可发送的 worker 列表（供 _run_worker 写进 worker 上下文）。"""
    with _lock:
        return [{"id": tid, "status": b["status"]}
                for tid, b in _boxes.items() if b["status"] == "running"]


def handle_send(target: str, content: str, sender_tid: str | None = None,
                bb=None) -> dict:
    """send_message 工具执行体。返回 dict 回喂调用方模型。

    sender_tid / bb 由调用方（worker 主线程）显式传入：工具执行发生在
    agent_loop 的并行工具线程里，threading.local 不跨线程。

    两种投递通道（result.delivery 给出真实状态，不再一律报「已发送」）：
      - mailbox：目标同波在跑，直投其 SteeringMailbox，下一轮边界生效；
      - queued：目标未启动/已结束/邮箱不可用，排队到黑板 pending_msgs，
        目标任务启动时取走注入（跨波次也能送达）。
    两条通道都同步写黑板 events(kind=worker-msg) 与 agent-communications 键，
    supervisor 与后续 worker 可见——supervisor 只做审计，不经手内容。
    """
    target = str(target or "").strip()
    content = str(content or "").strip()
    if not content:
        return {"ok": False, "error": "content 不能为空"}
    from_tid = sender_tid or current_tid()
    if not from_tid:
        return {"ok": False,
                "error": "send_message 只在 orchestrate 的 worker 内可用"}
    if not target:
        return {"ok": False, "error": "target 不能为空"}
    if target == from_tid:
        return {"ok": False, "error": "不能发送消息给自己"}
    if bb is None:
        with _lock:
            _b = _boxes.get(from_tid)
        bb = _b["bb"] if _b else None
    if bb is None:
        bb = _current_bb()

    with _lock:
        tgt = _boxes.get(target)
        tgt_status = tgt["status"] if tgt else None

    line = "[worker-" + from_tid + " → " + target + "] " + content

    def _audit(note: str) -> None:
        """黑板留痕：events 供 SSE 事件流，agent-communications 供转达/回放。"""
        if bb is None:
            return
        try:
            bb.event("worker:" + from_tid, "worker-msg",
                     "→ " + target + note + "：" + content[:200])
            bb.append_kv("agent-communications", line, agent=from_tid)
        except Exception:  # noqa: BLE001  留痕失败不影响通信本身
            pass

    def _queue() -> dict | None:
        """降级为延迟投递；黑板不可用时返回 None 让调用方报错。"""
        if bb is None:
            return None
        try:
            if not bb.queue_msg(target, from_tid, content):
                return None
        except Exception:  # noqa: BLE001
            return None
        _audit("（排队待启动）")
        return {"ok": True, "delivery": "queued",
                "message": ("目标 worker " + target + " 当前不在运行；消息已排队到黑板，"
                            "它启动时会作为输入收到。无需等待回复，继续你的任务。")}

    if tgt is None or tgt_status != "running":
        q = _queue()
        if q:
            return q
        return {"ok": False,
                "error": ("目标 worker " + target + " 不存在或已结束，且黑板不可用；"
                          "请把要传递的信息写进你的最终结果。")}

    text = "【来自 worker-" + from_tid + " 的消息】" + content
    ok, msg, _rec = tgt["mb"].post(text)
    if not ok:
        # 邮箱满 / 已关闭：同样降级排队，避免消息静默丢失
        q = _queue()
        if q:
            return q
        return {"ok": False, "error": msg}
    _audit("")
    return {"ok": True, "delivery": "mailbox",
            "message": ("已投递到 " + target + " 的邮箱，对方将在其下一轮边界收到；"
                        "若对方已收尾，消息会标记未送达并留在黑板。"
                        "无需等待回复，继续你的任务。")}


def handle_bb_write(key: str, value: str, bb=None) -> dict:
    """bb_write 工具执行体：worker 往共享黑板写键值对。"""
    key = str(key or "").strip()
    if not key:
        return {"ok": False, "error": "key 不能为空"}
    if bb is None:
        bb = _current_bb()
    if bb is None:
        return {"ok": False,
                "error": "bb_write 只在 orchestrate 的 worker 内可用"}
    try:
        ok = bb.write_kv(key, str(value), agent=current_tid() or "")
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": "写入失败：" + str(e)}
    if not ok:
        return {"ok": False, "error": "写入失败"}
    return {"ok": True,
            "message": ("已写入黑板键 " + key + "（" + str(len(str(value)))
                        + " 字）。其他 worker 与 supervisor 可见。")}

BB_WRITE_TOOL_SCHEMA = {
    "type": "function",
    "function": {
        "name": "bb_write",
        "description": (
            "往共享黑板写一个键值对（orchestrate 编排内专用）。"
            "黑板是跨 worker 的持久状态：你写入的内容，后续 worker 和"
            "编排者都能看到。任务要求\"把结果写入黑板\"时用本工具，"
            "不要用 run_bash 手改 JSON 文件。"),
        "parameters": {
            "type": "object",
            "properties": {
                "key": {"type": "string",
                        "description": "黑板键名（kebab-case，如 research-openai）"},
                "value": {"type": "string",
                          "description": "要写入的文本内容"},
            },
            "required": ["key", "value"],
        },
    },
}

TOOL_SCHEMA = {
    "type": "function",
    "function": {
        "name": "send_message",
        "description": (
            "向另一个正在运行的 worker 发送消息（orchestrate 编排内专用）。"
            "对方会在其下一轮边界收到，格式为「【来自 worker-<你的id> 的消息】…」。"
            "只用于传关键信息：你的发现、与对方任务的冲突、你需要的输入。"
            "禁止闲聊、禁止刷屏；内容上限 2000 字。"
            "发送后不要等待，继续推进自己的任务。"
            "消息会同时记录到黑板 agent-communications 键（编排者与后续 worker 可见）。"),
        "parameters": {
            "type": "object",
            "properties": {
                "target": {"type": "string",
                           "description": "目标 worker 的任务 id（见上下文中的其他 worker 列表）"},
                "content": {"type": "string",
                            "description": "消息内容（只写关键信息，≤2000 字）"},
            },
            "required": ["target", "content"],
        },
    },
}
