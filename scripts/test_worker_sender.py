# -*- coding: utf-8 -*-
"""
worker_sender / worker_bb 接线打桩集成测试（orchestrate worker 的 send_message）。

修复前复现路径（NameError: name 'worker_sender' is not defined）：
  顶层 loop 发 orchestrate 工具调用 → run_orchestration 派 worker
  → worker 的 run_agent_loop 派发任一工具调用（如 send_message）时，
    `_wsender=worker_sender` / `_wbb=worker_bb` 引用了 run_agent_loop
    作用域里不存在的名字 → 工具结果变成「执行异常: name 'worker_sender'
    is not defined」，消息丢失。

本测试用桩驱动完整链路（不依赖真实模型 / 不执行真实 shell）：
  顶层轮1 → orchestrate(goal, max_waves=2)
    supervisor（桩 _supervisor_call）波1 → 派 t1、t2
      worker t1 轮1 → send_message(target=t2)   ← 修复前在此炸
      worker t2 轮1 → 直接回答
    supervisor 波2 → finish
  顶层轮2 → 最终答案

断言：
  1. handle_send 间谍：sender_tid == "t1"、target == "t2"、
     bb 与 register 登记的黑板同一对象（身份相等）；
  2. t1 轮2 上下文含 send_message 的成功工具结果（证明工具真执行了，
     而不是 NameError 兜底）；
  3. t1 的模型调用 tools 里带 send_message schema（守卫已无条件挂上）；
  4. 顶层最终答案 / orchestrate tool_result ok / 两 task_done 正确；
  5. 无「子任务执行失败」error 事件。
"""
import json
import os
import sys
import tempfile
import threading
from types import SimpleNamespace

sys.path.insert(0, ".")
import app.agent_loop as al  # noqa: E402
import app.orchestrator as orch  # noqa: E402
import app.worker_msgs as wm  # noqa: E402
from app.tools import ORCHESTRATE_TOOL_SCHEMA  # noqa: E402

TOP_INSTR = "TOP_USER: 请用 orchestrate 完成下面的长任务"
T1_INSTR = "T1_INSTR: 你是 worker t1，先给 t2 发一条消息，然后回答"
T2_INSTR = "T2_INSTR: 你是 worker t2，直接回答"
MSG_X = "关键信息X"
T1_FINAL = "T1最终答案"
T2_FINAL = "T2最终答案"
TOP_FINAL = "顶层最终答案"

calls = {"TOP": 0, "t1": 0, "t2": 0}
calls_lock = threading.Lock()
captured = {"TOP": [], "t1": [], "t2": []}
captured_lock = threading.Lock()
events = []
ev_lock = threading.Lock()

send_calls = []
send_results = []
reg_bbs = {}
_real_handle_send = wm.handle_send
_real_register = wm.register


def spy_handle_send(target, content, sender_tid=None, bb=None):
    send_calls.append({"target": target, "content": content,
                       "sender_tid": sender_tid, "bb": bb})
    r = _real_handle_send(target, content,
                          sender_tid=sender_tid, bb=bb)
    send_results.append(r)
    return r


def spy_register(tid, mb, bb=None):
    reg_bbs[str(tid)] = bb
    return _real_register(tid, mb, bb=bb)


wm.handle_send = spy_handle_send
wm.register = spy_register


def _chunk(content=None, tool_calls=None, finish=None):
    delta = SimpleNamespace(content=content, tool_calls=tool_calls,
                            reasoning_content=None)
    return SimpleNamespace(
        choices=[SimpleNamespace(delta=delta, finish_reason=finish)])


def _tcf(index, call_id=None, name=None, arguments=None):
    fn = SimpleNamespace(name=name, arguments=arguments)
    return SimpleNamespace(index=index, id=call_id, function=fn)


def _tag_of(kwargs):
    # 只看 user 消息：tool 结果（orchestrate 回显里含 worker 指令）不参与判别
    blob = " ".join(str(m.get("content") or "")
                    for m in kwargs.get("messages", [])
                    if isinstance(m, dict) and m.get("role") == "user")
    if T1_INSTR in blob:
        return "t1"
    if T2_INSTR in blob:
        return "t2"
    return "TOP"


def fake_create(client, kwargs, **_kw):
    tag = _tag_of(kwargs)
    with calls_lock:
        calls[tag] += 1
        n = calls[tag]
    with captured_lock:
        captured[tag].append(kwargs)
    if tag == "TOP":
        if n == 1:
            return iter([_chunk(
                tool_calls=[_tcf(0, "call_top_1", "orchestrate",
                                 json.dumps({"goal": "测试目标",
                                             "max_waves": 2},
                                            ensure_ascii=False))],
                finish="tool_calls")])
        return iter([_chunk(content=TOP_FINAL, finish="stop")])
    if tag == "t1":
        if n == 1:
            return iter([_chunk(
                tool_calls=[_tcf(0, "call_t1_1", "send_message",
                                 json.dumps({"target": "t2",
                                             "content": MSG_X},
                                            ensure_ascii=False))],
                finish="tool_calls")])
        return iter([_chunk(content=T1_FINAL, finish="stop")])
    return iter([_chunk(content=T2_FINAL, finish="stop")])


from app import agent_tools_exec as _ate
_ate._create_with_fallback = fake_create

sup_wave = {"n": 0}


def fake_supervisor_call(model, messages, *, temperature=None,
                         max_tokens=None):
    sup_wave["n"] += 1
    if sup_wave["n"] == 1:
        return {"action": "plan", "dispatch": [
            {"id": "t1", "title": "t1", "instruction": T1_INSTR},
            {"id": "t2", "title": "t2", "instruction": T2_INSTR},
        ]}
    return {"action": "finish", "summary": "编排完成（测试）"}


orch._supervisor_call = fake_supervisor_call

class FakeModel:
    model_id = "stub-model"

    class client:
        pass


workdir = tempfile.mkdtemp(prefix="dsone_worker_sender_")

top_messages = [
    {"role": "system",
     "content": "你是全能助手。当前可用 worker（send_message 目标）：无。"},
    {"role": "user", "content": TOP_INSTR},
]

final = al.run_agent_loop(
    top_messages,
    config={"model_id": "stub"},
    temperature=None, max_tokens=None,
    stop_event=threading.Event(),
    sse=lambda e: events.append(e),
    tools=[ORCHESTRATE_TOOL_SCHEMA],
    bash_cfg=None, cwd=workdir, model=FakeModel(),
    task_stops={}, history_folder=workdir, request_id="test-ws",
)

failed = []


def check(name, cond, detail=""):
    print(("  PASS  " if cond else "  FAIL  ") + name
          + ("" if cond else "   <- " + str(detail)[:300]))
    if not cond:
        failed.append(name)


print("== 1. handle_send 接线（修复核心） ==")
check("send_message 工具执行了一次", len(send_calls) == 1, send_calls)
if send_calls:
    sc = send_calls[0]
    check("target == t2", sc["target"] == "t2", sc)
    check("content == 关键信息X", sc["content"] == MSG_X, sc)
    check("sender_tid == t1（worker_sender 已传入）",
          sc["sender_tid"] == "t1", sc)
    check("bb 与 register 登记的黑板同一对象",
          sc["bb"] is reg_bbs.get("t2"),
          (sc["bb"], reg_bbs.get("t2")))
check("回执 delivery=mailbox（真实投递通道）",
      len(send_results) == 1
      and send_results[0].get("delivery") == "mailbox", send_results)

print("== 2. t1 工具结果（证明没走 NameError 兜底） ==")
t1_round2 = captured["t1"][1] if len(captured["t1"]) > 1 else {}
blob2 = json.dumps(t1_round2.get("messages", []), ensure_ascii=False)
check("t1 有第 2 轮模型调用", bool(t1_round2))
check("t1 轮2 上下文含成功工具结果",
      ("无需等待回复" in blob2) and (MSG_X in blob2), blob2[:500])
# 只禁真正的 NameError 文本：临时目录名前缀 dsone_worker_sender_ 会出现在
# worker 上下文的「黑板文件：<path>」里，按 "worker_sender" 全串匹配会假阳性。
check("t1 轮2 上下文没有 NameError 文本",
      "is not defined" not in blob2 and "NameError" not in blob2, blob2[:500])

print("== 3. worker 工具列表带 send_message schema（守卫） ==")
t1_tools = captured["t1"][0].get("tools") or [] if captured["t1"] else []
tool_names = [t.get("function", {}).get("name") for t in t1_tools]
check("t1 的 tools 含 send_message", "send_message" in tool_names, tool_names)

print("== 4. 顶层链路 ==")
check("顶层最终答案 == 顶层最终答案", final == TOP_FINAL, repr(final))
orch_results = [e for e in events if e.get("type") == "tool_result"
                and e.get("name") == "orchestrate"]
check("orchestrate tool_result 事件存在", len(orch_results) == 1,
      [e.get("name") for e in events if e.get("type") == "tool_result"])
if orch_results:
    res = orch_results[0].get("result")
    if isinstance(res, str):
        res = json.loads(res)
    res = res or {}
    check("orchestrate 结果 ok",
          res.get("ok") is True and orch_results[0].get("ok") is True, res)
    tasks = {t.get("id"): t for t in res.get("tasks") or []}
    check("t1 done 且结果正确",
          tasks.get("t1", {}).get("status") == "done"
          and tasks.get("t1", {}).get("result") == T1_FINAL, tasks.get("t1"))
    check("t2 done 且结果正确",
          tasks.get("t2", {}).get("status") == "done"
          and tasks.get("t2", {}).get("result") == T2_FINAL, tasks.get("t2"))
check("无「子任务执行失败」error 事件",
      not any(e.get("type") == "error" and "子任务执行失败" in
              str(e) for e in events),
      [e for e in events if e.get("type") == "error"])

shutil_ok = True
try:
    import shutil
    shutil.rmtree(workdir, ignore_errors=True)
except Exception:
    shutil_ok = False
check("临时目录已清理", shutil_ok)

print()
print("FAILED" if failed else "ALL PASSED")
sys.exit(1 if failed else 0)
