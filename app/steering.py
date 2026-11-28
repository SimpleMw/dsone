"""回合内引导（Steering）：在 agent 回合进行中把用户的追加指令送进模型。

缓存铁律（详见 README「KV 前缀缓存」/ context_manager 模块说明）：

* 只在 agent_loop 的**轮边界**把引导作为 role=user 消息 **append 到 work 末尾**。
  L0 固定 system（含冻结 L3）、L1 历史、本轮已生成轨迹逐位不动，
  KVMem 的 128-token 块前缀全部仍可命中；新增引导的代价与正常追加一条
  user 消息完全等价，不会出现 0 命中，也不会污染其它会话。
* 绝不进 L0 / runtime_blocks / tools schema / tool_result.result，
  不改 compute_identity 的任何输入。本模块的配置是纯服务端内部控制，
  不注入任何提示词，因此开关变化不会让历史会话前缀失效。
* 消息带稳定 id ``<assistant_id>:steer:<seq>``：由 compact_trace 按发生
  顺序写进 context.json，下一轮再由 merge_disk_trace 按同一顺序补回，
  保证「模型看见的顺序 == 磁盘顺序 == 下一轮重建顺序」。
* 排队/生效回执走纯 UI 旁路（HTTP 响应 + steering_applied SSE 事件），
  绝不塞进 tool_result.result 或任何要回喂模型的字段。
"""
from __future__ import annotations

import queue
import threading

STEER_ID_MARK = ":steer:"


def is_steer_message(msg: object) -> bool:
    """判断一条消息是否为回合内引导（compact_trace / merge_disk_trace 用）。"""
    return (isinstance(msg, dict) and msg.get("role") == "user"
            and STEER_ID_MARK in str(msg.get("id") or ""))


class SteeringMailbox:
    """一条在途 /api/chat 请求一个邮箱。

    post() 由 /api/steer 的 HTTP 线程调用，drain() 由 agent_loop 的轮首调用；
    两者分属不同线程，故用 queue.Queue + Lock 保护序号、排队数与 applied 记录。
    applied 只保存**已经注入模型**的消息，排队未生效的一律不落盘，避免
    「模型没看见、磁盘却有」的前缀分叉。
    """

    def __init__(self, id_prefix: str, *, max_pending: int = 8,
                 max_chars: int = 2000) -> None:
        self.id_prefix = str(id_prefix or "steer")
        self.max_pending = max(1, int(max_pending or 8))
        self.max_chars = max(1, int(max_chars or 2000))
        self._q: queue.Queue[dict] = queue.Queue()
        self._lock = threading.Lock()
        self._seq = 0
        self._pending = 0
        self._closed = False
        self.applied: list[dict] = []

    def post(self, text: str) -> tuple[bool, str, dict | None]:
        """投递一条引导；返回 (ok, message, rec)。rec 只用于 HTTP 回显。"""
        content = str(text or "").strip()
        if not content:
            return False, "引导内容为空", None
        if len(content) > self.max_chars:
            content = content[:self.max_chars]
        with self._lock:
            if self._closed:
                return False, "该回合已结束", None
            if self._pending >= self.max_pending:
                return False, f"排队中的引导已达上限 {self.max_pending}", None
            self._seq += 1
            self._pending += 1
            rec = {
                "id": f"{self.id_prefix}{STEER_ID_MARK}{self._seq}",
                "role": "user",
                "content": content,
                "include_in_context": True,
                "seq": self._seq,
            }
            self._q.put(rec)
            return True, "已排队", dict(rec)

    def has_pending(self) -> bool:
        with self._lock:
            return self._pending > 0

    def drain(self) -> dict | None:
        """取空队列并合并成**一条** user 消息。

        多条合成一条有两个理由：避免相邻 user 被 normalize_message_sequence
        合并出与磁盘历史不同的形态；也避免一轮里塞多条引导把新增 token
        放大。合并文本固定用两个换行，是确定性纯函数、不带时间戳。
        """
        items: list[dict] = []
        while True:
            try:
                items.append(self._q.get_nowait())
            except queue.Empty:
                break
        if not items:
            return None
        with self._lock:
            self._pending = max(0, self._pending - len(items))
            if self._closed:
                return None
            # 落盘 / 回喂模型只允许协议字段 + 与前端普通 user 消息同形的元数据，
            # seq 只服务于 HTTP 回显，绝不进 messages。
            merged = {k: v for k, v in items[0].items() if k != "seq"}
            if len(items) > 1:
                merged["content"] = "\n\n".join(
                    str(x.get("content") or "") for x in items)
            self.applied.append(dict(merged))
            return dict(merged)

    def take_unconsumed(self) -> list[dict]:
        """取空尚未 drain 的排队消息，**不**记入 applied。

        worker 收尾时用它把「模型根本没看见」的消息标记为未送达并回写
        黑板审计；与 drain() 的区别是不产出注入消息、不写 applied，
        避免磁盘里出现模型没见过的内容造成前缀分叉。
        """
        items: list[dict] = []
        while True:
            try:
                items.append(self._q.get_nowait())
            except queue.Empty:
                break
        with self._lock:
            self._pending = max(0, self._pending - len(items))
        return items

    def close(self) -> None:
        with self._lock:
            self._closed = True


class SteeringRegistry:
    """req_id -> SteeringMailbox；与 server._active_requests 同生命周期。

    finally 必须 unregister：否则一次对话留一个空邮箱，长时间运行会缓慢泄漏，
    且旧 req_id 复现时可能把引导投进已结束的回合。
    """

    def __init__(self) -> None:
        self._boxes: dict[str, SteeringMailbox] = {}
        self._lock = threading.Lock()

    def register(self, req_id: str, box: SteeringMailbox) -> None:
        with self._lock:
            self._boxes[req_id] = box

    def post(self, req_id: str, text: str) -> tuple[bool, str, dict | None]:
        with self._lock:
            box = self._boxes.get(req_id)
        if box is None:
            return False, "请求不存在或已结束", None
        return box.post(text)

    def get(self, req_id: str) -> SteeringMailbox | None:
        with self._lock:
            return self._boxes.get(req_id)

    def unregister(self, req_id: str) -> SteeringMailbox | None:
        with self._lock:
            box = self._boxes.pop(req_id, None)
        if box is not None:
            box.close()
        return box
