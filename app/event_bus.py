"""会话级 SSE 事件总线：同一会话的多个前端（多浏览器 / 多设备）广播接收。

用途：定时任务完成（job_done）、对话回合完成（chat_done）等「会话级」事件，
推给所有正连着 /api/events?session=<id> 的前端。请求级 SSE（chat 流）之外
的第二条推送通道——浏览器开着时不用手动刷新就能看到新消息。

线程安全：publish 在任意线程（scheduler / chat 请求线程）调用；
订阅者慢（队列满）时直接丢事件，绝不阻塞发布者。
"""
from __future__ import annotations

import queue
import threading

_lock = threading.Lock()
_subscribers: dict[str, set] = {}   # session_id -> set[queue.Queue]


def subscribe(session_id: str) -> "queue.Queue":
    q: "queue.Queue" = queue.Queue(maxsize=200)
    with _lock:
        _subscribers.setdefault(session_id, set()).add(q)
    return q


def unsubscribe(session_id: str, q: "queue.Queue") -> None:
    with _lock:
        subs = _subscribers.get(session_id)
        if subs:
            subs.discard(q)
            if not subs:
                _subscribers.pop(session_id, None)


def publish(session_id: str, event: dict) -> None:
    """广播给该会话的所有订阅者；无订阅者时是 no-op（事件本身已落盘，
    前端重连后靠 GET /api/session 拉全量历史对齐，不依赖本总线补发）。"""
    if not session_id:
        return
    with _lock:
        subs = list(_subscribers.get(session_id) or ())
    for q in subs:
        try:
            q.put_nowait(event)
        except queue.Full:
            pass
