"""
多 Agent 编排（orchestrate）：Supervisor-Worker + 持久黑板。

与 run_tasks（一次性并行拆分）互补：
  - run_tasks：模型一次拆完所有子任务，按 group 并行/分批跑，无动态改派、无共享状态；
  - orchestrate：supervisor 循环「读黑板 → 再规划 → 派 worker → 循环」，
    支持多波次、依赖编排、动态改派/纠偏、断点续跑（黑板在 context 之外，
    supervisor 自己的上下文可以无限重开，任务状态不丢）。

worker 复用 run_agent_loop（真实工具集：bash/code/websearch/webfetch/skills/MCP），
与 run_tasks 子任务同一套执行内核，不是精简版。

黑板落盘：{history_folder}/orchestration/{request_id}.json
  - 进程内互斥锁解决 Windows 并发写入（沿用 demo 验证过的方案）；
  - 跨波次 / 跨进程可读，支持 supervisor 崩溃后从黑板恢复。
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import uuid
from contextlib import contextmanager
from typing import Any, Callable

try:
    import msvcrt  # Windows：字节区域锁，进程退出自动释放
except ImportError:  # pragma: no cover - POSIX 兜底
    msvcrt = None
    import fcntl

from .llm import (_build_completion_kwargs, _create_with_fallback,
                  UNFINISHED_ANSWER_PLACEHOLDER)
from .agent_loop import (run_agent_loop,
                         DEFAULT_MAX_ROUNDS, _is_unfinished_answer)
# save_agent_history 定义在 workspace.py；agent_loop 只是 import 它，
# 显式 from .agent_loop import save_agent_history 会 ImportError。
from .workspace import save_agent_history
from . import steering as steer_mod
from . import worker_msgs
from . import tool_history as tool_hist
from . import diag

# 编排预算上限（防 supervisor 发散）
MAX_WAVES_CAP = 8
MAX_WORKERS_CAP = 6
# supervisor 单次规划调用的 token 预算（短请求，关 thinking）。
# 4 个带长 instruction 的 dispatch 很容易超 1500，截断后 JSON 解析失败
# → 3 次重试 → 旧逻辑把乱码当 finish，任务还没跑就「完成」。
SUPERVISOR_MAX_TOKENS = 3072
# 解析失败时最多重试几次；全部失败不再把原始文本当最终汇总。
SUPERVISOR_MAX_ATTEMPTS = 3

log = diag.get_logger("orchestrator")

SUPERVISOR_SYSTEM = (
    "你是编排者（supervisor）。你负责把总目标拆成子任务并调度 worker 执行，"
    "你自己不干活。\n"
    "每轮你会看到黑板快照（所有子任务的状态与结果，以及 worker 之间互发的关键消息\n"
    "worker_msgs——worker 可用 send_message 工具互发关键信息，你无需中转，但可据\n"
    "worker_msgs 判断是否需要改派或纠偏；互发消息会同时记录在黑板\n"
    "agent-communications 键，黑板数据键见快照 blackboard 段）。你的决策：\n"
    "- 派新任务：调 plan 工具，dispatch 数组每项 {id, title, instruction, depends_on}。\n"
    "  - instruction 必须自包含（worker 独立执行，看不到其他 worker 的过程，"
    "但黑板上已完成任务的结果会写进它的指令上下文）。\n"
    "  - worker 的最终结果会自动写入黑板（tasks.<id>.result）；worker 还可用"
    " bb_write 工具往黑板写额外的键值对（data key），供后续 worker 读取。\n"
    "  - depends_on 指向必须先完成的任务 id；无依赖则留空数组。\n"
    "  - 已 pending/running 的任务不要重复派；已 done 的任务不要再派。\n"
    "  - 某任务 done 但结果明显不满足目标时，可派一个修正任务（depends_on 指向它）。\n"
    "  - status=unfinished 表示 worker 没形成结论（只有思考占位/被截断/正文残留"
    "工具标记）。必须派一个修正任务重做（depends_on 指向它，instruction 写清"
    "要产出的文件与内容），绝对不要直接 finish。\n"
    "  - 快照里 status=pending 的任务是「已派待执行」队列，编排器会按依赖和"
    "并发上限自动派发，不要重复派同名任务。\n"
    "- 收尾：所有任务 done 且总目标达成时，才调 finish 工具给出最终汇总（面向用户）。\n"
    "输出格式必须是下面两种之一，不要输出自由文本、解释或 Markdown：\n"
    "  plan({\"dispatch\": [{...}, ...]})\n"
    "  finish({\"summary\": \"面向用户的最终汇总\"})\n"
    "原则：能并行就并行；简单任务不要拆；每波最多再派 4 个任务；"
    "不要派与目标无关的任务；不要重复派已有任务。"
)

# 注意：不传原生 tools 给 supervisor。本机 qwen3 系（llama.cpp）从不输出
# 原生 tool_calls，会把决策以文本写进 content（格式不稳定），传 tools
# 只会让解析落空；文本解析见 _parse_text_decision。plan / finish 的字段
# 约定已写在 SUPERVISOR_SYSTEM 里，这里不再保留一份永远不用的 schema。


# ===================== 黑板（共享持久状态） =====================
_FILE_LOCK_TLS = threading.local()   # 同进程同线程的重入深度（按锁路径）
# Windows 的字节范围锁按「进程 + 句柄」生效：同一进程里两个 Blackboard
# 实例用不同 fd 锁同一区域时可能互不阻塞，导致并发读改写丢数据。用一层
# 进程内按路径的 RLock 兜底（可重入，兼容 event() 嵌套），文件锁只负责跨进程。
_PROCESS_LOCKS: dict[str, threading.RLock] = {}
_PROCESS_LOCKS_GUARD = threading.Lock()


def _process_lock_for(path: str):
    with _PROCESS_LOCKS_GUARD:
        return _PROCESS_LOCKS.setdefault(str(path), threading.RLock())


class _FileLock:
    """跨进程互斥：持有一个常驻锁文件的字节区域锁，不创建/删除临时文件。

    旧实现用 O_EXCL 建锁文件、退出时 unlink，一次编排会产生几百次删除，
    被运行环境的 safe-delete 批量保护拦下（count>50 后拒绝 unlink），
    残留锁文件让后续黑板读写全部卡到超时、编排中途断流。改用系统级
    文件锁：文件常驻、进程崩溃由 OS 自动释放，全程零 unlink。
    Windows 用 msvcrt.locking，POSIX 用 fcntl.flock。同线程按路径重入。
    """

    def __init__(self, path: str, *, timeout: float = 15.0):
        self.path = str(path) + ".lock"
        self.timeout = timeout
        self._fd = None

    def _try_lock(self, fd) -> bool:
        os.lseek(fd, 0, os.SEEK_SET)
        if msvcrt is not None:
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                return True
            except OSError:
                return False
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            return False

    def _unlock(self, fd) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        if msvcrt is not None:
            try:
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
        else:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass

    def __enter__(self):
        depths = getattr(_FILE_LOCK_TLS, "depths", None)
        if depths is None:
            depths = {}
            _FILE_LOCK_TLS.depths = depths
        d = depths.get(self.path, 0)
        if d:
            depths[self.path] = d + 1
            return self
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                # 两个进程同时 O_CREAT 同一个锁文件时，Windows 会短暂给
                # 后来的 opener 抛 PermissionError；重试即可，不必放弃。
                fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
                break
            except PermissionError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.005)
        if os.fstat(fd).st_size == 0:
            try:
                os.write(fd, b"0")   # msvcrt 需要可锁的字节区域
            except OSError:
                pass                 # 另一个进程已经写了，同样满足要求
        while not self._try_lock(fd):
            if time.monotonic() >= deadline:
                os.close(fd)
                raise TimeoutError("黑板跨进程锁等待超时：" + self.path)
            time.sleep(0.005)
        self._fd = fd
        depths[self.path] = 1
        return self

    def __exit__(self, *exc):
        depths = getattr(_FILE_LOCK_TLS, "depths", None) or {}
        d = depths.get(self.path, 0)
        if d > 1:
            depths[self.path] = d - 1
            return
        depths.pop(self.path, None)
        fd = self._fd
        self._fd = None
        if fd is not None:
            self._unlock(fd)
            os.close(fd)


class Blackboard:
    """文件型共享状态：所有 agent 读写同一 JSON。

    _guard() = 进程内 RLock + 跨进程 _FileLock，保证多 worker 线程与
    多个服务实例并发读改写不丢数据；_write 用进程唯一的临时文件名 +
    os.replace 原子落盘，避免两进程抢同一个 .tmp 互相覆盖。
    """

    def __init__(self, path: str,
                 on_event: Callable[[str, str, str], None] | None = None):
        self.path = path
        self._lock = threading.RLock()  # 可重入：write_kv/append_kv 持锁内还会调 event()
        self._on_event = on_event  # 事件旁路：写黑板后推 SSE（前端实时事件流）
        d = os.path.dirname(os.path.abspath(path))
        os.makedirs(d, exist_ok=True)
        if not os.path.exists(path):
            self._write({"tasks": {}, "events": [], "status": "running",
                         "summary": None, "updated_at": 0, "blackboard": {}})

    @contextmanager
    def _guard(self):
        """读-改-写事务：进程内按路径互斥 + 跨进程文件锁 + 实例 RLock。"""
        with _process_lock_for(self.path):
            with _FileLock(self.path):
                with self._lock:
                    yield

    def _read(self) -> dict:
        empty = {"tasks": {}, "events": [], "status": "running",
                 "summary": None, "updated_at": 0, "blackboard": {}}
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                return json.load(f)
        except (FileNotFoundError, json.JSONDecodeError):
            return empty
        except PermissionError:
            # Windows：os.replace 替换瞬间 / 杀软扫描会短暂独占目标文件，
            # 读侧偶发 PermissionError：短暂重试，仍失败按空黑板处理不炸线程
            for _ in range(5):
                time.sleep(0.05)
                try:
                    with open(self.path, "r", encoding="utf-8") as f:
                        return json.load(f)
                except (FileNotFoundError, json.JSONDecodeError):
                    return empty
                except PermissionError:
                    continue
            return empty

    def _write(self, data: dict) -> None:
        data["updated_at"] = time.time()
        # 临时文件名带 pid + 线程 id：多进程并发写时不会抢同一个 .tmp
        tmp = "%s.%d.%d.tmp" % (self.path, os.getpid(),
                                threading.get_ident())
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        for attempt in range(6):
            try:
                os.replace(tmp, self.path)
                return
            except PermissionError:
                # Windows：目标文件被杀软/索引器/另一实例短暂独占，退避重试
                time.sleep(0.05 * (attempt + 1))
        else:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise

    def snapshot(self) -> dict:
        with self._guard():
            return self._read()

    def event(self, agent: str, kind: str, detail: str) -> None:
        with self._guard():
            data = self._read()
            data["events"].append({"t": round(time.time(), 2), "agent": agent,
                                   "kind": kind, "detail": str(detail)[:300]})
            self._write(data)
        if self._on_event:
            try:
                self._on_event(agent, kind, str(detail)[:300])
            except Exception:
                log.debug("blackboard event sse failed", exc_info=True)

    def upsert_task(self, task_id: str, **fields) -> dict:
        with self._guard():
            data = self._read()
            t = data["tasks"].setdefault(task_id, {
                "id": task_id, "title": task_id, "instruction": "",
                "status": "pending", "depends_on": [],
                "result": None, "error": None})
            for k, v in fields.items():
                if k == "id":
                    continue
                t[k] = v
            self._write(data)
            return t

    def write_kv(self, key: str, value: str, agent: str = "") -> bool:
        """worker 写黑板键值（bb_write 工具后端）。成功返回 True。"""
        key = str(key or "").strip()
        if not key:
            return False
        with self._guard():
            data = self._read()
            bb = data.setdefault("blackboard", {})
            bb[key] = str(value)
            self._write(data)
            self.event("worker:" + agent if agent else "bb", "blackboard_write",
                       key + "（" + str(len(str(value))) + " 字）")
            return True

    def read_kv(self, key: str) -> str | None:
        with self._guard():
            data = self._read()
            return data.get("blackboard", {}).get(str(key or "").strip())

    def append_kv(self, key: str, line: str, agent: str = "") -> bool:
        """向黑板键追加一行（worker 间通信记录用）。成功返回 True。"""
        key = str(key or "").strip()
        if not key:
            return False
        with self._guard():
            data = self._read()
            bb = data.setdefault("blackboard", {})
            old = bb.get(key, "")
            bb[key] = (old + "\n" if old else "") + str(line)
            self._write(data)
            self.event("worker:" + agent if agent else "bb",
                       "blackboard_append", key)
            return True

    def set_member_status(self, name: str, status: str,
                          note: str = "") -> bool:
        """写成员状态（黑板 members 段）。hand（举手）由协调者处理后清除。"""
        name = str(name or "").strip()
        if not name:
            return False
        with self._guard():
            data = self._read()
            mem = data.setdefault("members", {})
            mem[name] = {"status": str(status), "note": str(note)[:200],
                         "t": time.time()}
            self._write(data)
        self.event("agent:" + name, "member-status",
                   str(status) + ("：" + str(note)[:100] if note else ""))
        return True

    def member_status(self, name: str) -> dict:
        with self._guard():
            data = self._read()
            return (data.get("members") or {}).get(str(name or "").strip()) \
                or {"status": "idle", "note": "", "t": 0}

    def clear_member_hand(self, name: str) -> bool:
        """清除举手状态（协调者/主持人处理后调用）。"""
        name = str(name or "").strip()
        with self._guard():
            data = self._read()
            mem = data.get("members") or {}
            cur = mem.get(name) or {}
            if cur.get("status") != "hand":
                return False
            cur["status"] = "idle"
            mem[name] = cur
            data["members"] = mem
            self._write(data)
        return True

    def set_status(self, status: str, summary: str | None = None) -> None:
        with self._guard():
            data = self._read()
            data["status"] = status
            if summary is not None:
                data["summary"] = summary
            self._write(data)

    # ---- 延迟投递 / 未送达审计（worker 间消息） ----
    # pending_msgs: {target_tid: [{from, content, t}]}。目标 worker 未启动或
    # 已结束时，send_message 不再丢弃消息，而是排队到黑板；目标任务启动时
    # take_msgs() 取走并作为入口 user 注入。纯展示/审计数据，不回喂父模型。
    def queue_msg(self, target: str, from_tid: str, content: str) -> bool:
        """把发给未运行 worker 的消息排队到黑板，返回是否成功。"""
        target = str(target or "").strip()
        if not target:
            return False
        with self._guard():
            data = self._read()
            q = data.setdefault("pending_msgs", {})
            bucket = q.setdefault(target, [])
            if len(bucket) >= 20:
                return False
            bucket.append({"from": str(from_tid or ""),
                           "content": str(content)[:2000],
                           "t": round(time.time(), 2)})
            self._write(data)
            # 不在这里推 SSE：由 handle_send 统一发一条 worker-msg 事件，
            # 避免同一次发送在前端事件流里出现两行。
        return True

    def take_msgs(self, target: str) -> list[dict]:
        """worker 启动时取走自己的延迟消息（取后清空，避免重复注入）。"""
        target = str(target or "").strip()
        if not target:
            return []
        with self._guard():
            data = self._read()
            q = data.setdefault("pending_msgs", {})
            items = q.pop(target, []) or []
            if items:
                self._write(data)
        return items

    def mark_undelivered(self, target: str, items: list[dict]) -> None:
        """worker 收尾时邮箱仍有未消费消息：标记未送达并回写黑板审计。"""
        items = list(items or [])
        if not items:
            return
        with self._guard():
            data = self._read()
            bb = data.setdefault("blackboard", {})
            lines = ["[→ worker-" + str(target) + "][未送达] "
                     + str(x.get("content") or "") for x in items]
            old = bb.get("agent-communications", "")
            bb["agent-communications"] = ((old + "\n") if old else "") + "\n".join(lines)
            self._write(data)
            self.event("supervisor", "worker-msg-undelivered",
                       "→ " + str(target) + "：" + str(len(items)) + " 条未送达（对方已收尾）")

    def flush_pending(self) -> int:
        """编排收尾：把始终没被取走的延迟消息统一标为未送达，清空队列。"""
        with self._guard():
            data = self._read()
            q = data.get("pending_msgs") or {}
            n = sum(len(v or []) for v in q.values())
            if not n:
                data["pending_msgs"] = {}
                self._write(data)
                return 0
            bb = data.setdefault("blackboard", {})
            lines = []
            for target, items in q.items():
                for it in items or []:
                    lines.append("[worker-" + str(it.get("from") or "?") + " → "
                                 + str(target) + "][未送达] "
                                 + str(it.get("content") or ""))
            old = bb.get("agent-communications", "")
            bb["agent-communications"] = ((old + "\n") if old else "") + "\n".join(lines)
            data["pending_msgs"] = {}
            self._write(data)
            self.event("supervisor", "worker-msg-undelivered",
                       str(n) + " 条消息未送达（目标未启动）")
        return n


# ===================== supervisor 单次规划调用 =====================
def _parse_text_decision(content: str) -> dict | None:
    """解析以文本形式写出的 supervisor 决策。

    背景：部分本地模型（llama.cpp 部署的 qwen3 系）不输出原生 tool_calls，
    而是把决策以文本写在 content 里，格式不稳定：
      - <function=plan><parameter=dispatch>[...]</parameter></function>
      - <function name="plan"><parameter name="dispatch">[...]</parameter></function>
      - <antml:invoke name="plan"><parameter name="dispatch">[...]</parameter></antml:invoke>
      - plan({"dispatch": [...]})
      - 裸 JSON {"action": "plan", "dispatch": [...]}
    解析顺序：antml/function 块参数 -> 函数调用式 -> 裸 JSON；
    都失败时返回 None（调用方按失败处理，不要误判成 finish）。
    """
    text = (content or "").strip()
    if not text:
        return None

    def _extract(dispatch_raw):
        if isinstance(dispatch_raw, str):
            m = re.search(r"\[.*\]", dispatch_raw, re.S)
            if not m:
                return None
            try:
                return json.loads(m.group(0))
            except json.JSONDecodeError:
                return None
        return dispatch_raw

    # 参数块：兼容 <parameter name="x">v</parameter> 与 <parameter=x>v
    param_re = re.compile(
        r"<parameter\s*(?:name\s*=\s*[\x22\x27]?|=)?(\w+)\s*[\x22\x27]?>(.*?)(?:</parameter>|$)",
        re.S)

    def _params(body):
        out = {}
        for pm in param_re.finditer(body):
            out[pm.group(1)] = pm.group(2)
        return out

    # a) antml / function 文本块（name="plan" 或 =plan 两种写法）
    for m in re.finditer(
            r"<(?:antml:invoke|function)\s*(?:name\s*=\s*[\x22\x27]?|=)?(\w+)", text):
        name = m.group(1)
        if name not in ("plan", "finish"):
            continue
        body = text[m.end():]
        for close in ("</function>", "</antml:invoke>"):
            e = body.find(close)
            if e != -1:
                body = body[:e]
        params = _params(body)
        if name == "finish":
            s = params.get("summary", "").strip()
            if s:
                return {"action": "finish", "summary": s}
            continue
        if "dispatch" in params:
            dispatch = _extract(params["dispatch"])
            if dispatch is not None:
                return {"action": "plan", "dispatch": dispatch}
    # b0) finish("...") 纯字符串参数（必须非空，避免空汇总被当成收尾）
    fm = re.search(r"finish\s*\(\s*[\x22\x27]([^\x22\x27]+)[\x22\x27]\s*\)", text)
    if fm and fm.group(1).strip():
        return {"action": "finish", "summary": fm.group(1).strip()}
    # b) plan({...}) / finish({...}) 函数调用式
    for name in ("plan", "finish"):
        m = re.search(name + r"\s*\(\s*(\{.*\})\s*\)", text, re.S)
        if m:
            try:
                args = json.loads(m.group(1))
            except json.JSONDecodeError:
                continue
            if name == "finish":
                s = str(args.get("summary", "")).strip()
                if s:
                    return {"action": "finish", "summary": s}
                continue
            dispatch = _extract(args.get("dispatch"))
            if dispatch is not None:
                return {"action": "plan", "dispatch": dispatch}
    # c) 裸 JSON
    m = re.search(r"\{.*\}", text, re.S)
    if m:
        try:
            obj = json.loads(m.group(0))
        except json.JSONDecodeError:
            return None
        if isinstance(obj, dict):
            # 兼容 {"tool": "plan"/"finish", "arguments": {...}} 形态
            # （本机 qwen3 系实际输出的形态，dispatch 嵌套在 arguments 里）
            if obj.get("tool") in ("plan", "finish") and isinstance(obj.get("arguments"), dict):
                args2 = obj["arguments"]
                if obj["tool"] == "finish":
                    s = str(args2.get("summary", "")).strip()
                    if s:
                        return {"action": "finish", "summary": s}
                if "dispatch" in args2:
                    dispatch = _extract(args2["dispatch"])
                    if dispatch is not None:
                        return {"action": "plan", "dispatch": dispatch}
            if obj.get("action") == "finish":
                s = str(obj.get("summary", "")).strip()
                if s:
                    return {"action": "finish", "summary": s}
            if "dispatch" in obj:
                dispatch = _extract(obj.get("dispatch"))
                if dispatch is not None:
                    return {"action": "plan", "dispatch": dispatch}
    return None

def _decision_as_text(decision: dict) -> str:
    """把 supervisor 决策规范化成 assistant 文本，供下一波回写。"""
    if (decision or {}).get("action") == "finish":
        body = {"summary": str(decision.get("summary") or "")}
    else:
        ds = [{"id": d.get("id"), "title": d.get("title"),
               "depends_on": d.get("depends_on") or []}
              for d in (decision.get("dispatch") or [])[:8]
              if isinstance(d, dict)]
        body = {"dispatch": ds}
    return ("finish(" if (decision or {}).get("action") == "finish" else "plan(") \
        + json.dumps(body, ensure_ascii=False) + ")"


def _supervisor_call(model, messages: list[dict], *,
                     temperature: float | None,
                     max_tokens: int = SUPERVISOR_MAX_TOKENS) -> dict | None:
    """supervisor 规划调用（非流式 + tools）。返回解析后的决策 dict；失败返回 None。

    返回结构：{"action": "plan", "dispatch": [...]} 或 {"action": "finish", "summary": str}
    """
    # 注意：不传原生 tools。本机 qwen3 系（llama.cpp）从不输出原生
    # tool_calls，会把决策以文本写进 content（格式不稳定），传 tools
    # 只会让解析落空；文本解析见 _parse_text_decision。
    last_content = ""
    for attempt in range(SUPERVISOR_MAX_ATTEMPTS):
        call_msgs = messages
        if attempt and last_content.strip():
            # 重试时给一次格式纠偏，不改动原始快照前缀；supervisor 每次
            # 本来就是追加 user 的独立会话，没有 KV 前缀可损失。
            call_msgs = messages + [{"role": "user", "content": (
                "上一次输出无法解析为决策（原文：" + last_content[:300] + "）。"
                "请严格只输出 plan({\"dispatch\":[...]}) 或 "
                "finish({\"summary\":\"面向用户的最终汇总\"})，不要输出解释文字。")}]
        try:
            kwargs = _build_completion_kwargs(
                model, call_msgs,
                temperature=temperature, max_tokens=max_tokens)
            resp = _create_with_fallback(model.client, kwargs,
                                         force_disable_thinking=True)
        except Exception as e:  # noqa: BLE001
            log.warning("supervisor 规划调用异常（第 %d 次尝试）：%r",
                        attempt + 1, e)
            continue
        msg = getattr(resp, "message", None)
        if msg is None:
            try:
                msg = resp.choices[0].message
            except Exception:
                msg = resp
        # 兼容：万一服务端返回了原生 tool_calls，优先走原生解析
        tcs = getattr(msg, "tool_calls", None) or []
        for tc in tcs:
            fn = getattr(tc, "function", None)
            if not fn:
                continue
            name = getattr(fn, "name", "")
            raw = getattr(fn, "arguments", "{}")
            try:
                args = json.loads(raw) if isinstance(raw, str) else (raw or {})
            except (json.JSONDecodeError, TypeError):
                args = {}
            if name == "finish":
                s = str(args.get("summary", "")).strip()
                if s:
                    return {"action": "finish", "summary": s}
            if name == "plan":
                return {"action": "plan",
                        "dispatch": args.get("dispatch") or []}
        content = getattr(msg, "content", None) or ""
        last_content = content
        decision = _parse_text_decision(content)
        if decision is not None:
            return decision
        # 绝不因正文里出现 "finish" 字样就收尾：instruction 里写
        # "finish the report"、或解析失败的乱码都会被误当成完成汇总
        # （旧实现 re.search(r"\bfinish\b") 直接把原文当 summary）。
    # 三次都失败：明确报解析失败，由主循环 warn 后继续消费任务队列；
    # 空响应（调用异常）才返回 None 让编排 aborted。
    if last_content.strip():
        return {"action": "parse_failed", "raw": last_content[:400]}
    return None


# ===================== worker 执行（复用 run_agent_loop） =====================
class _AnyStop:
    """把「本任务停止」与「全局 /api/cancel」合成一个 Event 视图。

    run_agent_loop / _stream_model_call 只调 is_set()，这里也补 set/wait
    以兼容未来可能的用法。set() 只置位本任务 te，绝不反向打开全局
    stop_event（那会误伤同会话其它请求）。
    """

    def __init__(self, *events):
        self.events = [e for e in events if e is not None]
        self._local = self.events[0] if self.events else threading.Event()

    def is_set(self) -> bool:
        return any(e.is_set() for e in self.events)

    def set(self) -> None:
        self._local.set()

    def clear(self) -> None:
        for e in self.events:
            e.clear()

    def wait(self, timeout: float | None = None) -> bool:
        deadline = None if timeout is None else time.monotonic() + timeout
        while not self.is_set():
            left = None if deadline is None else deadline - time.monotonic()
            if left is not None and left <= 0:
                return False
            slice_ = 0.1 if left is None else min(0.1, max(0.001, left))
            if self._local.wait(slice_):
                return True
        return True


def _worker_unfinished(content: str, meta: dict) -> bool:
    """worker 的返回是不是「只有占位/残片的半成品」，不能当 done 上报。

    真实 e2e 曾出现：t4 worker 只吐出半成品占位、report.md 根本没生成，
    黑板仍标 done、supervisor 照样 finish。这里把三类信号合并：
      * 空输出 / 只有 UNFINISHED_ANSWER_PLACEHOLDER；
      * run_agent_loop 回填的 result_meta.unfinished（思考-only 兜底）；
      * 正文残留 <tool_call> / <think> 文本标记（复用主链路判定）。
    """
    text = str(content or "").strip()
    if not text or text == UNFINISHED_ANSWER_PLACEHOLDER.strip():
        return True
    if bool((meta or {}).get("unfinished")):
        return True
    return bool(_is_unfinished_answer(text, ""))


def _run_worker(bb: Blackboard, task: dict, task_index: int, *,
                base_messages: list[dict], model, config: dict | None,
                temperature: float | None, max_tokens: int | None,
                stop_event, task_stops: dict | None, sse: Callable,
                bash_cfg: dict | None, cwd: str | None,
                skills_ctx: dict | None, history_folder: str | None,
                sub_tools: list[dict] | None, request_id: str | None,
                goal: str, split_records: list | None,
                split_seq: int = 0) -> str:
    """跑一个 worker（独立 agent loop + 真实工具集），结果写回黑板。返回最终文本。"""
    tid = task["id"]
    te = threading.Event()
    if task_stops is not None:
        task_stops[task_index] = te
    # 全局 /api/cancel 只置位外层 stop_event，而 run_agent_loop 只看传进来的
    # 这个对象；合成后不带 task_index 的取消也能立刻中断在跑的 worker，
    # 不必等它自己跑完整轮（旧实现要等到下一波开头才检查）。
    stop_any = _AnyStop(te, stop_event)
    sub_msg_id = str(uuid.uuid4())
    sub_user_id = str(uuid.uuid4())

    bb.event("worker:" + tid, "start", task.get("instruction", ""))
    bb.upsert_task(tid, status="running")

    # worker 间通信：取本波预注册的引导邮箱（send_message 目标）+ 注册表。
    # 邮箱在波次启动前由主循环 prepare()，A 发消息时 B 已可投递。
    mb = worker_msgs.claim(tid, bb)
    worker_msgs.bind(tid, mb, bb)
    # 先 register 再取延迟消息：竞态窗口内发来的消息会直投邮箱（轮首 drain
    # 照样拿到），不会漏；take_msgs 取后清空，避免同一条消息被注入两次。
    queued_msgs = bb.take_msgs(tid)

    # 子任务痕迹落盘（与 run_subtasks 同构：按轮分组，节流写）
    sub_rounds: dict[int, dict] = {}
    sub_trace: list[dict] = []       # run_agent_loop 的 trace_out（真实消息轨迹）
    sub_tool_entries: list[dict] = []  # 分栏工具卡片（按 sub_msg_id 单独落盘）
    sub_diffs: list[dict] = []
    steer_rounds: dict[str, int] = {}
    pending_reasoning: list[tuple[int, str]] = []
    last_hist_write = [0.0]

    def _sub_round_slot(r: int) -> dict:
        return sub_rounds.setdefault(r, {"round": r, "reasoning": "", "tools": []})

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
                "reasoning_delta": delta_all,
                "rounds": [_sub_round_slot(k) for k in sorted(sub_rounds)],
            })

    def sub_sse(obj: dict) -> None:
        o = dict(obj)
        ty = o.get("type")
        # worker 的所有展示事件必须带 task_index，且与 run_subtasks 的 sub_sse
        # 同构：父级 sse_agent 只把带 task_index 的事件当子任务痕迹直接转发，
        # 否则 worker 的 delta / tool_call / tool_result 会被记进主 assistant
        # 的 agent-history、渲染进主气泡，最终答案变成某个 worker 的片段
        # （2026-11-27 真实 e2e 实测：父流答案 = lang-go worker 的回复）。
        if ty in ("agent_end", "usage"):
            # 子任务结束/指标不外抛，避免父流提前收尾或指标串台；结束状态
            # 单独按 sub_msg_id 落盘，供刷新回放判断 worker 是否跑完。
            if ty == "agent_end" and history_folder:
                _flush_reasoning(force=True)
                save_agent_history(history_folder, sub_msg_id, {
                    "end_reason": o.get("reason") or "",
                    # 结束细分，同 run_subtasks：区分真完成 / 空收尾 / 报错
                    "end_detail": o.get("detail") or "",
                    "rounds": [_sub_round_slot(k) for k in sorted(sub_rounds)],
                })
            return
        if o.get("task_index") is None:
            # steering_applied 也必须带：它是 worker 轮边界的引导事件，
            # 缺 task_index 会被父流 handleChunk 当成主会话自己的引导，
            # 弹全局 toast 并清掉父流的 steer 标记（真模型 e2e 实测）。
            o["task_index"] = task_index
        if ty == "llm_log" and isinstance(o.get("entry"), dict):
            # 日志面板按 (request_id, task_index) 把 worker 调用归到父请求下
            o["entry"] = {**o["entry"], "task_index": task_index}
        # worker 的工具/思考痕迹按自己的 sub_msg_id 落盘：父级 sse_agent 对带
        # task_index 的事件只转发不记录，不补这一段刷新后分栏就是空的。
        if history_folder:
            if ty in ("reasoning", "delta_retract"):
                pending_reasoning.append((max(1, int(o.get("round") or 1)),
                                          o.get("content") or o.get("text") or ""))
                _flush_reasoning()
            elif ty == "tool_call":
                _flush_reasoning(force=True)
                entry = tool_hist.tool_entry_from_event(o)
                entry["round"] = max(1, int(o.get("round") or 1))
                _sub_round_slot(entry["round"])["tools"].append(entry)
                sub_tool_entries.append(entry)
                save_agent_history(history_folder, sub_msg_id, {
                    "tools": list(sub_tool_entries),
                    "rounds": [_sub_round_slot(k) for k in sorted(sub_rounds)],
                })
            elif ty == "tool_result":
                _flush_reasoning(force=True)
                cid = o.get("call_id") or ""
                try:
                    r = json.loads(o.get("result") or "{}")
                except (TypeError, ValueError):
                    r = {}
                for item in reversed(sub_tool_entries):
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
                    "tools": list(sub_tool_entries),
                    "rounds": [_sub_round_slot(k) for k in sorted(sub_rounds)],
                })
            elif ty == "file_diff":
                sub_diffs.extend(o.get("changes") or [])
                save_agent_history(history_folder, sub_msg_id,
                                   {"diffs": list(sub_diffs)})
        if ty == "steering_applied":
            # steering_applied 是纯 UI 旁路事件；这里只借它的 round 归属，
            # 把引导消息按发生顺序挂到对应轮（内容不回喂任何模型）。
            steer_rounds[str(o.get("id") or "")] = max(1, int(o.get("round") or 1))
        sse(o)

    # 下发 task_start（前端分栏渲染，task_index 必带）
    sse({"type": "task_start", "index": task_index, "task_index": task_index,
         "tid": tid, "group": 0, "msg_id": sub_msg_id, "user_msg_id": sub_user_id,
         "task": {"title": task.get("title") or tid,
                  "instruction": task.get("instruction", ""),
                  "depends_on": list(task.get("depends_on") or [])}})

    # 组装子任务上下文：系统提示 + 最近 2 条 + 总目标背景 + 依赖结果 + 本条指令
    sys_msgs = [m for m in base_messages
                if isinstance(m, dict) and m.get("role") == "system"]
    recent = [m for m in base_messages
              if isinstance(m, dict) and m.get("role") != "system"][-2:]
    sub_messages = list(sys_msgs) + list(recent)
    if goal:
        sub_messages.append({"role": "user",
            "content": ("【总目标（背景）】" + goal +
                        "\n（仅说明任务由来，只完成下面的子任务指令。）"),
            "include_in_context": True})
    # 把黑板上已 done 的依赖任务结果作为上下文喂给 worker（依赖编排的关键）
    snap = bb.snapshot()
    done_lines = []
    for d in task.get("depends_on") or []:
        dt = snap["tasks"].get(d)
        if dt and dt.get("status") == "done" and dt.get("result"):
            done_lines.append("- [" + d + "] " + str(dt.get("title") or d)
                              + "：" + str(dt["result"])[:800])
    if done_lines:
        sub_messages.append({"role": "user",
            "content": "【依赖任务的结果（可参考）】\n" + "\n".join(done_lines),
            "include_in_context": True})
    # ---- 黑板转达：把互发消息与 bb_write 键值真正注入本 worker 上下文 ----
    # 旧实现只给黑板文件路径，却承诺「指令上下文会带上黑板快照」，小模型
    # 实际不会去读 JSON；worker 是全新会话（没有 KV 前缀可损失），这里按
    # 普通 user 消息追加即可，前缀安全且信息必达。
    bb_view = snap.get("blackboard") or {}
    ctx_blocks = []
    comm = str(bb_view.get("agent-communications") or "").strip()
    if comm:
        last_lines = comm.splitlines()[-10:]
        ctx_blocks.append("【worker 互发消息（黑板最近 " + str(len(last_lines))
                          + " 条）】\n" + "\n".join(last_lines))
    kv_lines = ["- " + str(k) + "：" + str(v)[:400]
                for k, v in bb_view.items()
                if k != "agent-communications" and v]
    if kv_lines:
        ctx_blocks.append("【共享黑板数据键（其他 worker 用 bb_write 写入）】\n"
                          + "\n".join(kv_lines))
    if queued_msgs:
        ctx_blocks.append("【其他 worker 发给你的消息（发送时你尚未启动）】\n"
                          + "\n".join("【来自 worker-" + str(x.get("from") or "?")
                                      + " 的消息】" + str(x.get("content") or "")
                                      for x in queued_msgs))
    if ctx_blocks:
        sub_messages.append({"role": "user",
            "content": "\n\n".join(ctx_blocks)[:1500],
            "include_in_context": True})
    sub_messages.append({"role": "user", "content": task.get("instruction", ""),
                         "include_in_context": True})
    peers = [x for x in worker_msgs.running_targets() if x["id"] != tid]
    if peers:
        sub_messages.append({"role": "user",
            "content": ("【当前同波在跑的其他 worker（可用 send_message 互发关键信息）】\n"
                        + "\n".join("- " + x["id"] for x in peers)),
            "include_in_context": True})
    sub_messages.append({"role": "user",
        "content": ("【共享黑板（跨 worker 持久状态）】\n"
                    "黑板文件：" + str(getattr(bb, "path", "")) + "\n"
                    "- 各 worker 的最终结果会自动写入黑板（tasks.<任务id>.result）。\n"
                    "- 你用 send_message 互发的消息会自动记录到黑板 agent-communications 键，\n"
                    " 后续 worker 与编排者可见；发给尚未启动的 worker 会排队，它启动时会收到。\n"
                    "- 需要让其他 worker 读取数据时，用 bb_write 工具写入键值对\n"
                    "（blackboard 段）；本条上下文已带上当前黑板快照，"
                    "你也可以用 run_bash 读取上述 JSON 文件获取最新内容。\n"
                    "注意：用 bb_write 工具写，不要手改 JSON 文件。"),
        "include_in_context": True})

    content = ""
    sub_meta: dict = {}
    try:
        content = run_agent_loop(
            sub_messages, config=config, temperature=temperature,
            max_tokens=max_tokens, max_rounds=DEFAULT_MAX_ROUNDS,
            stop_event=stop_any, sse=sub_sse, tools=sub_tools, bash_cfg=bash_cfg,
            skills_ctx=skills_ctx, cwd=cwd, model=model,
            request_id=request_id, task_index=task_index,
            result_meta=sub_meta, steering=mb, trace_out=sub_trace,
            worker_sender=tid, worker_bb=bb) or ""
    except Exception as e:  # noqa: BLE001
        content = ""
        sse({"type": "error", "task_index": task_index,
             "message": "子任务执行失败：" + str(e)})
    _flush_reasoning(force=True)

    # 收尾前：邮箱里还有没 drain 的消息，说明目标模型根本没看见。
    # 取走（不记入 applied）并标记未送达回写黑板，避免乐观回执与事实不符。
    leftovers = mb.take_unconsumed()
    if leftovers:
        bb.mark_undelivered(tid, leftovers)

    # 引导消息按发生顺序落盘到 worker 的 agent-history（纯展示，不回喂
    # 任何模型）：trace_out 是权威顺序，round 归属来自 steering_applied 旁路。
    if history_folder:
        for m in sub_trace:
            if not steer_mod.is_steer_message(m):
                continue
            r = steer_rounds.get(str(m.get("id") or ""), 1)
            slot = _sub_round_slot(r)
            slot.setdefault("worker_msgs", []).append({
                "id": m.get("id"),
                "content": str(m.get("content") or ""),
            })
        if sub_rounds:
            save_agent_history(history_folder, sub_msg_id, {
                "rounds": [_sub_round_slot(k) for k in sorted(sub_rounds)],
            })

    stopped = bool(stop_any.is_set())
    unfinished = not stopped and _worker_unfinished(content, sub_meta)
    if stopped:
        bb.upsert_task(tid, status="aborted", result=content or None)
        bb.event("worker:" + tid, "aborted", "用户停止")
    elif unfinished:
        # 半成品绝不冒充 done：单独标 unfinished，supervisor 看到快照后
        # 必须派修正任务重做（提示词里明写），summary 也会如实列出。
        bb.upsert_task(tid, status="unfinished", result=None,
                       error="输出未形成结论（占位/文本工具标记/被截断）")
        bb.event("worker:" + tid, "unfinished", "结果未形成结论，需重做")
    elif content:
        bb.upsert_task(tid, status="done", result=content)
        bb.event("worker:" + tid, "done", content[:120])
    else:
        bb.upsert_task(tid, status="error", error="无输出")
        bb.event("worker:" + tid, "error", "no output")

    if split_records is not None:
        split_records.append({
            "index": task_index, "seq": split_seq,
            "user_msg_id": sub_user_id, "msg_id": sub_msg_id,
            "title": task.get("title") or tid, "instruction": task.get("instruction", ""),
            "group": 0, "content": content, "stopped": stopped,
            "status": ("aborted" if stopped else
                       "unfinished" if unfinished else
                       "done" if content else "error")})
    worker_msgs.unregister(tid)
    sse({"type": "task_done", "index": task_index, "task_index": task_index,
         "tid": tid, "content": content, "stopped": stopped,
         "status": ("aborted" if stopped else
                    "unfinished" if unfinished else
                    "done" if content else "error"),
         "truncated": bool(sub_meta.get("truncated"))})
    return content


# ===================== 主入口：supervisor 循环 =====================
def run_orchestration(
    goal: str, *,
    base_messages: list[dict], model, config: dict[str, Any] | None,
    temperature: float | None, max_tokens: int | None,
    stop_event, task_stops: dict[int, threading.Event] | None,
    sse: Callable[[dict], None], bash_cfg: dict | None, cwd: str | None,
    skills_ctx: dict | None = None, history_folder: str | None = None,
    sub_tools: list[dict] | None = None, request_id: str | None = None,
    split_records: list[dict] | None = None,
    split_seq: int = 0,          # 本次编排调用的序号（落盘 _seq，回放定位用）
    max_waves: int = 5, max_workers: int = 4,
) -> dict:
    """Supervisor-Worker 编排主循环。返回回喂父级模型的工具结果 dict。

    返回：{"ok": bool, "waves": n, "status": "done|aborted|exhausted",
           "tasks": [{id,title,status,result}], "summary": str, "note": str}
    """
    goal = (goal or "").strip()
    if not goal:
        return {"ok": False, "error": "orchestrate 需要非空的 goal（总目标）"}
    max_waves = max(1, min(int(max_waves or 5), MAX_WAVES_CAP))
    max_workers = max(1, min(int(max_workers or 4), MAX_WORKERS_CAP))

    # 黑板落盘位置（无 history_folder 时退到模块临时目录，不阻断功能）
    if history_folder:
        rid = request_id or str(uuid.uuid4())
        bb_path = os.path.join(history_folder, "orchestration", rid + ".json")
    else:
        bb_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               "_orch_bb", "tmp.json")
    bb = Blackboard(bb_path, on_event=lambda a, k, d: sse({
        "type": "orch_event", "agent": a, "kind": k, "detail": d}))

    sse({"type": "orch_start", "goal": goal, "max_waves": max_waves,
         "max_workers": max_workers, "bb_path": bb_path,
         # 本次编排调用的序号（与 split_record.seq / 落盘 _seq 同源）：
         # 前端给黑板面板打 dataset.seq，回放时与 run_tasks 明细同口径切块
         "seq": split_seq})
    # 断点续跑：旧黑板的 status/summary 可能停在上一轮的 done/exhausted，
    # 开跑即重置，避免「返回 exhausted、磁盘却写 done」的语义失真。
    bb.set_status("running", "")

    sup_messages = [
        {"role": "system", "content": SUPERVISOR_SYSTEM},
        {"role": "user", "content": "总目标：\n" + goal},
    ]
    next_index = 0
    waves_used = 0
    final_summary = ""
    status = "exhausted"

    for wave in range(1, max_waves + 1):
        if stop_event is not None and stop_event.is_set():
            status = "aborted"
            break
        waves_used = wave
        snap = bb.snapshot()
        # 已派待执行队列：上一波超出 max_workers 的余量、依赖本波任务
        # 因而暂不能跑的任务、或断点续跑遗留的 pending，都在这里统一
        # 从黑板状态恢复，不依赖 supervisor 重新派一遍（旧实现把它们
        # 登记成 pending 后又按 id 判重过滤，任务永久不执行）。
        queued = [tid for tid, t in snap["tasks"].items()
                  if t.get("status") == "pending"]
        # 给 supervisor 看黑板快照（任务状态 + 结果，截断防超长）
        snap_view = {"status": snap["status"], "tasks": {}}
        for tid, t in snap["tasks"].items():
            snap_view["tasks"][tid] = {
                "title": t.get("title"), "status": t.get("status"),
                "result": (str(t.get("result"))[:600]
                           if t.get("result") else None),
                "error": t.get("error")}
        recent_msgs = [e for e in snap.get("events", [])
                       if e.get("kind") == "worker-msg"][-10:]
        if recent_msgs:
            snap_view["worker_msgs"] = recent_msgs
        bb_data = snap.get("blackboard") or {}
        if bb_data:
            snap_view["blackboard"] = {k: str(v)[:600]
                                       for k, v in bb_data.items()}
        sup_messages.append({"role": "user",
            "content": ("第 " + str(wave) + " 轮规划。已派待执行队列"
                        + (json.dumps(queued, ensure_ascii=False) if queued else "（空）")
                        + "：这些任务会按依赖与并发上限自动派发，不要重复派。\n"
                          "黑板快照：\n" + json.dumps(snap_view, ensure_ascii=False))})
        decision = _supervisor_call(model, sup_messages,
                                    temperature=temperature)
        if decision is None:
            bb.event("supervisor", "error", "第 " + str(wave) + " 轮规划调用失败")
            status = "aborted"
            break

        parse_failed = decision.get("action") == "parse_failed"
        if parse_failed:
            bb.event("supervisor", "warn",
                     "第 " + str(wave) + " 轮规划输出无法解析（已重试 "
                     + str(SUPERVISOR_MAX_ATTEMPTS) + " 次），本轮不新增任务")
            dispatch = []
        else:
            dispatch = decision.get("dispatch") or []
            # 决策以 assistant 角色回写：连续 user 对部分 chat template
            # 不友好，且每波只堆快照会让前缀全变、KV 前缀缓存无法命中。
            # supervisor 是独立新会话，改这里不触碰主链路 L0 前缀。
            sup_messages.append({"role": "assistant",
                                 "content": _decision_as_text(decision)})

        # finish 必须等队列清空且所有任务都 done：旧实现只要正文带
        # finish 字样就收尾，于是「5 个任务只跑 2 个」也报完成。
        if decision.get("action") == "finish" and not parse_failed:
            if all(t.get("status") == "done" for t in snap["tasks"].values()):
                final_summary = decision["summary"]
                status = "done"
                bb.set_status("done", final_summary)
                sse({"type": "orch_wave", "wave": wave, "action": "finish",
                     "summary": final_summary})
                break
            bb.event("supervisor", "warn",
                     "尚有未完成/待执行任务，忽略本轮提前 finish")
            sse({"type": "orch_wave", "wave": wave, "action": "plan",
                 "dispatch": [], "note": "忽略提前 finish：任务未全部完成"})

        # 登记本波新任务：只认全新 id。依赖指向本波新任务的照样登记成
        # pending（下一波依赖满足后自动跑），不再被静默丢弃。
        for t in dispatch:
            if not isinstance(t, dict):
                continue
            tid = str(t.get("id") or "").strip()
            if not tid or tid in snap["tasks"]:
                continue  # 重复派：队列会自动接手，无需再登记
            bb.upsert_task(tid,
                           title=str(t.get("title") or tid),
                           instruction=str(t.get("instruction") or ""),
                           depends_on=[str(d) for d in (t.get("depends_on") or [])],
                           status="pending")

        # 从黑板当前状态重算「可跑任务」：所有 pending 且依赖已 done。
        snap2 = bb.snapshot()
        runnable = []
        for tid, t in snap2["tasks"].items():
            if t.get("status") != "pending":
                continue
            deps = list(t.get("depends_on") or [])
            if all(snap2["tasks"].get(d, {}).get("status") == "done"
                   for d in deps):
                runnable.append({"id": tid, "title": t.get("title") or tid,
                                 "instruction": t.get("instruction") or "",
                                 "depends_on": deps})
        wave_tasks = runnable[:max_workers]
        running_ids = {t["id"] for t in wave_tasks}
        view = [{"id": t["id"], "title": t["title"],
                 "instruction": t["instruction"],
                 "depends_on": t["depends_on"],
                 "queued": t["id"] not in running_ids} for t in runnable]
        note = ""
        if parse_failed:
            note = "规划解析失败，仅消费已有队列"
        elif not wave_tasks:
            note = "无可派任务（依赖未满足或重复）"
        elif len(runnable) > max_workers:
            note = ("并发上限 " + str(max_workers) + "，本波先跑 "
                    + str(len(wave_tasks)) + " 个，其余 " 
                    + str(len(runnable) - len(wave_tasks)) + " 个下一波自动续跑")
        sse({"type": "orch_wave", "wave": wave, "action": "plan",
             "dispatch": view, "running": list(running_ids), "note": note})
        if not wave_tasks:
            bb.event("supervisor", "warn", "第 " + str(wave) + " 轮无可派任务")
            continue

        def _go(t, idx):
            _run_worker(bb, t, idx, base_messages=base_messages, model=model,
                        config=config, temperature=temperature,
                        max_tokens=max_tokens, stop_event=stop_event,
                        task_stops=task_stops, sse=sse, bash_cfg=bash_cfg,
                        cwd=cwd, skills_ctx=skills_ctx,
                        history_folder=history_folder, sub_tools=sub_tools,
                        request_id=request_id, goal=goal,
                        split_records=split_records, split_seq=split_seq)

        threads = []
        # 先把本波所有 worker 的邮箱登记好再启动线程：否则 t1 可能在
        # t2 的 register 之前发出消息，被误判成「目标未启动」而排队。
        for t in wave_tasks:
            worker_msgs.prepare(t["id"], bb)
        for t in wave_tasks:
            idx = next_index
            next_index += 1
            th = threading.Thread(target=_go, args=(t, idx), daemon=True)
            th.start()
            threads.append(th)
        for th in threads:
            th.join()

    # 汇总黑板最终状态；先清算始终没被取走的延迟消息（标未送达）
    bb.flush_pending()
    final_snap = bb.snapshot()

    # 波次预算用尽 ≠ 失败：supervisor 只在每波**开头**被调用，最后一波
    # worker 跑完后从没有机会说 finish，于是正常完成的编排也被标成
    # exhausted（2026-11-27 实测 max_waves=2 两波任务全 done 仍 exhausted，
    # 前端显示「⚠ 波次用尽」，父模型以为没做完又自己重做，多跑 8 分钟）。
    # 补一次只判达成、不再派活的收尾调用；有失败任务时维持 exhausted。
    if (status == "exhausted" and final_snap["tasks"]
            and all(t.get("status") == "done"
                    for t in final_snap["tasks"].values())
            and not (stop_event is not None and stop_event.is_set())):
        judge_view = {"status": "running", "tasks": {}}
        for tid, t in final_snap["tasks"].items():
            judge_view["tasks"][tid] = {
                "title": t.get("title"), "status": t.get("status"),
                "result": (str(t.get("result"))[:600]
                           if t.get("result") else None)}
        if final_snap.get("blackboard"):
            judge_view["blackboard"] = {
                k: str(v)[:600]
                for k, v in final_snap["blackboard"].items()}
        sup_messages.append({"role": "user", "content": (
            "波次预算已用尽，所有子任务都已 done。请判断总目标是否达成："
            "已达成则输出 finish({...}) 并给出最终汇总；不要再输出 plan(...)，"
            "也不会再派发新任务。黑板最终快照：\n"
            + json.dumps(judge_view, ensure_ascii=False))})
        judge = _supervisor_call(model, sup_messages, temperature=temperature)
        if judge and judge["action"] == "finish":
            status = "done"
            final_summary = judge["summary"] or final_summary
            sse({"type": "orch_wave", "wave": waves_used, "action": "finish",
                 "summary": final_summary, "note": "波次用尽后的收尾判定"})

    tasks_view = []
    for tid, t in final_snap["tasks"].items():
        tasks_view.append({"id": tid, "title": t.get("title"),
                           "status": t.get("status"),
                           "instruction": t.get("instruction"),
                           "depends_on": t.get("depends_on") or [],
                           "error": t.get("error"),
                           "result": (str(t.get("result"))[:800]
                                      if t.get("result") else None)})
    not_done = [t for t in tasks_view if t.get("status") != "done"]
    # 不谎报完成：supervisor 说 finish 但黑板上还有 pending / unfinished /
    # error / aborted 任务时，如实降级为 exhausted 并在汇总与 note 里列明。
    if status == "done" and not_done:
        status = "exhausted"
        bb.event("supervisor", "warn",
                 "收尾判定与黑板冲突：仍有 " + str(len(not_done))
                 + " 个未完成子任务，改为 exhausted")
        sse({"type": "orch_wave", "wave": waves_used, "action": "plan",
             "dispatch": [], "note": "仍有未完成任务，撤销提前 finish"})
    if not final_summary:
        # supervisor 没显式 finish：用黑板上 done 任务结果兜底
        done = ["- [" + t["id"] + "] " + str(t["title"]) + "：" + str(t["result"])
                for t in tasks_view if t["status"] == "done" and t["result"]]
        final_summary = ("编排结束。各子任务结果：\n" + "\n".join(done)
                         if done else "编排结束（无已完成子任务）。")
    if not_done:
        lines = ["- [" + str(t.get("id")) + "] " + str(t.get("title") or "")
                 + " → " + str(t.get("status"))
                 + ("：" + str(t.get("error")) if t.get("error") else "")
                 for t in not_done]
        final_summary = (final_summary.rstrip()
                         + "\n\n⚠ 未完成/异常的子任务（不要声称已全部完成）：\n"
                         + "\n".join(lines))
    # 收尾统一同步黑板 status / summary：exhausted / aborted 之前从不写，
    # 磁盘会停在 running 或旧的 done，与返回值不一致（真实 e2e 实测）。
    bb.set_status(status, final_summary)
    sse({"type": "orch_done", "status": status, "waves": waves_used,
         "summary": final_summary, "bb_path": bb_path,
         "blackboard": {k: str(v)[:1500]
                        for k, v in final_snap.get("blackboard", {}).items()},
         "events": final_snap.get("events", [])[-200:]})

    return {
        "ok": status in ("done", "exhausted"),
        "waves": waves_used, "status": status,
        "tasks": tasks_view, "summary": final_summary,
        "note": ("编排已结束（status=" + status + "，未完成子任务 "
                 + str(len(not_done)) + " 个）。请直接基于 summary 与 tasks "
                 "用中文回答用户：不要再次调用 orchestrate，也不要用 run_bash / "
                 "run_code 等工具替 worker 重做、补做或反复验证编排任务；"
                 "若有未完成项，如实说明即可，不要声称任务全部完成；"
                 "用自然语言简要转述即可，不要原样复述 summary 全文。"),
    }
