"""智能体接口层（Agent Interface Layer）—— 协同群的「程序规范」核心。

设计定稿见 ~/.dsone/collab/agent-interface/README.md。核心思想：
智能体之间的交互不再靠提示词约定，而是走这套有类型、有校验、有回执的
接口；LLM 只能在框架内表达意图，框架决定它能不能生效。

三个对外接口（每个智能体都持有绑定自己的 AgentAPI 实例）：

1. request(type, target, payload)  —— 唯一「主动出口」
   type: message | question | directive | grant_floor | cancel |
         pause | resume | finish
   所有调用先过校验（目标存在？有权限？顺序合法？），非法直接拒绝并回
   reason；合法调用落审计日志 _api_log，返回结构化回执。

2. receive(unread_only)  —— 唯一「被动入口」
   每个智能体一个收件箱（内存队列 + 群消息流双写）。程序自动投递
   directive / 点名给自己的 message；receive 用于主动补取漏掉的。

3. observe()  —— 只读快照（无副作用，谁都能调）
   {round, phase, speaker, queue, verdict, members:[{name,state,progress}]}

另：发言权（floor）与每智能体取消令牌由本模块统一维护——
  grant_floor 是唯一能改变「当前发言权」的入口（仅主持人/协调者），
  cancel/pause/resume 仅主持人/用户可用，finish 是终局（置全局取消）。
"""
from __future__ import annotations

import threading
import time
import uuid

# 请求类型 → 是否要求对方 ack / 是否仅主持人可用
REQUEST_TYPES = {
    "message":     {"ack": False, "host_only": False},
    "question":    {"ack": False, "host_only": False},
    "directive":   {"ack": True,  "host_only": True},
    "grant_floor": {"ack": False, "host_only": True},
    "cancel":      {"ack": False, "host_only": True},
    "pause":       {"ack": False, "host_only": True},
    "resume":      {"ack": False, "host_only": True},
    "finish":      {"ack": False, "host_only": True},
}

# 成员状态机（与黑板 members 段共用）
STATES = ["idle", "busy", "blocked", "done", "hand", "paused", "cancelled",
          "speaking"]


class AgentAPI:
    """绑定到「某个群 + 某个智能体」的接口实例。

    group/bb 由 swarm 注入；sse 用于把接口事件推给前端。
    线程安全：所有可变状态都在 _lock 保护下。
    """

    def __init__(self, group: dict, bb, sse=None, on_message=None) -> None:
        self.group = group
        self.bb = bb
        self.sse = sse
        # 消息落盘回调：由 swarm 注入，让 api.request(message) 与旧 swarm_mention
        # 走同一条群消息流 / 点名队列（避免两套 @ 机制互不连通）
        self.on_message = on_message
        self._lock = threading.RLock()
        self.gid = str(group.get("id") or "")
        # 收件箱：name -> list[dict]（未读消息）
        self._inbox: dict[str, list[dict]] = {}
        # 发言权：当前持有发言权的智能体名（None=无人持权）
        self.floor: str | None = None
        # 当前发言权绑定的轮次：让位检测据此区分「本轮任务」与「旧轮遗留任务」
        self.floor_round: int | None = None
        # 每智能体控制令牌：name -> {"cancel": Event, "pause": Event}
        self._tokens: dict[str, dict[str, threading.Event]] = {}
        # 全局终局标志（finish 后置位，之后所有 speech 一律拒）
        self.finished = False
        # 审计日志：[{t, from, to, type, ok, reason}]
        self._api_log: list[dict] = []
        # 发言队列（辩论模式由 swarm 灌入；协同模式为空）
        self._queue: list[dict] = []
        self._queue_idx = 0
        # 举手插队：[(辩手名, 说明)]，主持人 finish 前可插入自由发言
        self._hand_queue: list[tuple[str, str]] = []
        # 自由发言阶段标记：放宽轮次表顺序校验、由主持人掌控节奏
        self.free_stage: bool = False
        # 主持人最近一次派发的辩手名（供循环等待其发言落盘）
        self.last_dispatched: str | None = None

    # ---------------- 内部工具 ----------------

    def _audit(self, sender: str, target: str, rtype: str,
               ok: bool, reason: str = "") -> None:
        self._api_log.append({
            "t": round(time.time(), 2), "from": sender, "to": target,
            "type": rtype, "ok": ok, "reason": reason[:120]})
        if len(self._api_log) > 500:
            self._api_log = self._api_log[-500:]

    def _emit(self, obj: dict) -> None:
        if self.sse:
            try:
                o = dict(obj)
                o.setdefault("group", self.gid)
                self.sse(o)
            except Exception:
                pass

    def _member_names(self) -> list[str]:
        return [str(m.get("name")) for m in (self.group.get("members") or [])]

    def _is_host(self, name: str) -> bool:
        return name == str(self.group.get("coordinator") or "")

    def token(self, name: str) -> dict[str, threading.Event]:
        """取（或建）某智能体的控制令牌。"""
        with self._lock:
            return self._tokens.setdefault(
                name, {"cancel": threading.Event(),
                       "pause": threading.Event()})

    # ---------------- 接口一：request ----------------

    def request(self, sender: str, rtype: str, target: str,
                payload: dict | None = None) -> dict:
        """唯一主动出口。返回 {ok, receipt_id, delivery, reason?}。"""
        payload = dict(payload or {})
        rtype = str(rtype or "").strip()
        target = str(target or "").strip()
        spec = REQUEST_TYPES.get(rtype)
        if spec is None:
            self._audit(sender, target, rtype, False, "未知请求类型")
            return {"ok": False, "reason": "未知请求类型：" + rtype}
        if spec["host_only"] and not self._is_host(sender):
            self._audit(sender, target, rtype, False, "仅主持人/协调者可调用")
            return {"ok": False,
                    "reason": "「" + rtype + "」仅主持人/协调者可调用"}
        if self.finished and rtype != "finish":
            self._audit(sender, target, rtype, False, "辩论已终局")
            return {"ok": False, "reason": "本场已终局裁决，不再接受请求"}
        # 目标校验（finish 无目标）
        if rtype != "finish":
            if target == sender:
                self._audit(sender, target, rtype, False, "不能对自己发起")
                return {"ok": False, "reason": "不能对自己发起请求"}
            if target not in self._member_names():
                self._audit(sender, target, rtype, False, "目标不存在")
                return {"ok": False, "reason": "群内没有名为「" + target + "」的成员"}

        receipt_id = uuid.uuid4().hex[:10]
        handler = {
            "message": self._req_message,
            "question": self._req_message,
            "directive": self._req_directive,
            "grant_floor": self._req_grant_floor,
            "cancel": self._req_cancel,
            "pause": self._req_pause,
            "resume": self._req_resume,
            "finish": self._req_finish,
        }[rtype]
        result = handler(sender, target, payload, receipt_id)
        self._audit(sender, target, rtype, bool(result.get("ok")),
                    str(result.get("reason") or ""))
        return result

    def _req_message(self, sender, target, payload, receipt_id):
        content = str(payload.get("content") or "").strip()
        if not content:
            return {"ok": False, "reason": "content 不能为空"}
        kind = "question" if payload.get("kind") == "question" else "message"
        self._deliver(sender, target, kind, content, receipt_id,
                      ack=bool(payload.get("ack_required")))
        # 统一落群消息流 + 点名队列（swarm 注入的回调；失败不影响接口回执）
        if self.on_message is not None:
            try:
                self.on_message(sender, target, content, kind)
            except Exception:
                pass
        return {"ok": True, "receipt_id": receipt_id, "delivery": "queued"}

    def _req_directive(self, sender, target, payload, receipt_id):
        content = str(payload.get("content") or "").strip()
        if not content:
            return {"ok": False, "reason": "directive 内容不能为空"}
        self._deliver(sender, target, "directive", content, receipt_id,
                      ack=True)
        return {"ok": True, "receipt_id": receipt_id, "delivery": "directive",
                "ack_required": True}

    def _req_grant_floor(self, sender, target, payload, receipt_id):
        if self.floor == target:
            return {"ok": True, "receipt_id": receipt_id,
                    "delivery": "already", "reason": "发言权已在对方手中"}
        # 顺序校验：若队列非空，只能授予「队列里当前应发言者」
        if self._queue:
            expect = self._queue[self._queue_idx].get("name") if \
                self._queue_idx < len(self._queue) else None
            if expect and target != expect:
                return {"ok": False,
                        "reason": "顺序不合法：当前应发言的是「" + expect
                                  + "」，不能授予「" + target + "」"}
        self.floor = target
        self.bb.set_member_status(target, "speaking", "主持人授予发言权")
        self._emit({"type": "swarm_floor", "agent": target})
        return {"ok": True, "receipt_id": receipt_id,
                "delivery": "floor", "speaker": target}

    def _req_cancel(self, sender, target, payload, receipt_id):
        tok = self.token(target)
        tok["cancel"].set()
        tok["pause"].clear()
        self.bb.set_member_status(target, "cancelled",
                                  str(payload.get("reason") or "被取消"))
        self._emit({"type": "member_status", "agent": target,
                    "status": "cancelled", "note": "被取消"})
        return {"ok": True, "receipt_id": receipt_id, "delivery": "cancel"}

    def _req_pause(self, sender, target, payload, receipt_id):
        self.token(target)["pause"].set()
        self.bb.set_member_status(target, "paused",
                                  str(payload.get("reason") or "已暂停"))
        self._emit({"type": "member_status", "agent": target,
                    "status": "paused", "note": "已暂停"})
        return {"ok": True, "receipt_id": receipt_id, "delivery": "pause"}

    def _req_resume(self, sender, target, payload, receipt_id):
        self.token(target)["pause"].clear()
        self.bb.set_member_status(target, "busy", "已恢复")
        self._emit({"type": "member_status", "agent": target,
                    "status": "busy", "note": "已恢复"})
        return {"ok": True, "receipt_id": receipt_id, "delivery": "resume"}

    def _req_finish(self, sender, target, payload, receipt_id):
        self.finished = True
        # 终局：置所有智能体的取消令牌，进行中的发言全部退出
        for name in self._member_names():
            self.token(name)["cancel"].set()
        summary = str(payload.get("summary") or "").strip()
        self._emit({"type": "swarm_finish", "summary": summary[:500]})
        return {"ok": True, "receipt_id": receipt_id, "delivery": "finish",
                "summary": summary}

    # ---------------- 投递 / 收件箱 ----------------

    def _deliver(self, sender, target, kind, content, receipt_id,
                 ack=False):
        """投递一条消息：目标在跑→邮箱实时；否则→收件箱排队。"""
        msg = {"req_id": receipt_id, "from": sender, "to": target,
               "type": kind, "content": content, "ack": ack,
               "t": round(time.time(), 2)}
        with self._lock:
            self._inbox.setdefault(target, []).append(msg)
        # 实时投递（目标正在运行）
        tid = self.gid + ":" + target
        try:
            from . import worker_msgs
            with worker_msgs._lock:
                tgt = worker_msgs._boxes.get(tid)
            if tgt and tgt.get("status") == "running":
                text = "【群聊 @" + sender + "】" + content
                tgt["mb"].post(text)
        except Exception:
            pass

    def receive(self, name: str, unread_only: bool = True) -> list[dict]:
        """接口二：取件。返回收件箱里的消息（默认只取未读）。"""
        with self._lock:
            items = self._inbox.get(name) or []
            if unread_only:
                out = [m for m in items if not m.get("_read")]
                for m in out:
                    m["_read"] = True
                return out
            return list(items)

    def ack(self, name: str, req_id: str, content: str = "") -> dict:
        """对 directive/message 回执。"""
        src = ""
        found = False
        with self._lock:
            for m in self._inbox.get(name) or []:
                if m.get("req_id") == req_id:
                    m["_acked"] = True
                    src = str(m.get("from") or "")
                    found = True
                    break
        if not found:
            return {"ok": False, "reason": "未找到对应请求"}
        self._deliver(name, src, "ack", content or "收到", req_id)
        return {"ok": True}

    # ---------------- 接口三：observe ----------------

    def observe(self) -> dict:
        """只读快照：当前轮次/阶段/发言权/队列/成员状态。"""
        members = []
        for name in self._member_names():
            st = self.bb.member_status(name)
            members.append({"name": name,
                            "state": str(st.get("status") or "idle"),
                            "note": str(st.get("note") or "")})
        upcoming = [q.get("name") for q in self._queue[self._queue_idx:]] \
            if self._queue else []
        return {
            "round": self.group.get("round"),
            "phase": self.group.get("status"),
            "speaker": self.floor,
            "queue": upcoming,
            "verdict": self.bb.read_kv("verdict") if hasattr(
                self.bb, "read_kv") else None,
            "members": members,
            "finished": self.finished,
        }

    # ---------------- 发言队列（辩论模式） ----------------

    def set_floor(self, name: str | None, round_idx: int | None = None) -> None:
        """程序授予当前轮发言权（绑定轮次，供旧轮任务让位检测）。"""
        with self._lock:
            self.floor = name
            self.floor_round = round_idx

    def is_stale_floor(self, name: str, round_idx: int | None) -> bool:
        """本任务是否因轮次推进/发言权易主而需要让位退出。

        仅当「轮次已前进」或「同轮内发言权明确授予了别人」才让位；
        避免双派/重试任务在排队期间被下一轮切换秒杀成空输出。
        """
        with self._lock:
            if self.floor is None:
                return False
            if round_idx is not None and self.floor_round is not None \
                    and self.floor_round > round_idx:
                return True
            return self.floor != name and (
                round_idx is None or self.floor_round == round_idx)

    def set_queue(self, queue: list[dict]) -> None:
        with self._lock:
            self._queue = list(queue or [])
            self._queue_idx = 0

    def advance_queue(self, *, set_floor: bool = True) -> dict | None:
        """队列前进一格，返回新的当前发言者（None=队列已尽）。

        set_floor=False 时只推进游标，不改动发言权——由辩论主循环在轮首
        显式 set_floor(name, round_idx)，避免发言权滞后一轮。
        """
        with self._lock:
            if self._queue_idx >= len(self._queue):
                return None
            cur = self._queue[self._queue_idx]
            self._queue_idx += 1
            if set_floor:
                self.floor = cur.get("name")
                self.floor_round = None
            return cur

    def push_hand(self, name: str, note: str = "") -> dict:
        """辩手举手：入插队队列（去重），供主持人在任意时刻插话。"""
        with self._lock:
            for nm, _ in self._hand_queue:
                if nm == name:
                    return {"ok": True, "queued": False,
                            "reason": "已在举手队列中"}
            self._hand_queue.append((str(name), str(note or "")[:120]))
            self.bb.set_member_status(name, "hand",
                                      str(note or "")[:80] or "举手")
            return {"ok": True, "queued": True}

    def drain_hands(self) -> list[tuple[str, str]]:
        """取出全部举手并清空队列（调用方负责后续安排发言）。"""
        with self._lock:
            hands = list(self._hand_queue)
            self._hand_queue = []
            return hands

    def current_speaker(self) -> str | None:
        with self._lock:
            return self.floor

    # ---------------- 取消/暂停查询 ----------------

    def is_cancelled(self, name: str) -> bool:
        return self.token(name)["cancel"].is_set()

    def is_paused(self, name: str) -> bool:
        return self.token(name)["pause"].is_set()

    def wait_pause(self, name: str, timeout: float | None = None) -> bool:
        """阻塞直到暂停解除或取消。返回 True=被取消。"""
        tok = self.token(name)
        if tok["cancel"].wait(timeout):
            return True
        tok["pause"].wait(timeout)
        return tok["cancel"].is_set()

    def api_log(self, limit: int = 50) -> list[dict]:
        with self._lock:
            return list(self._api_log[-limit:])
