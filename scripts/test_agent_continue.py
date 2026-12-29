# 临时测试：agent loop 最终答案截断自动续写逻辑（假模型，无需真实推理）
import os
import sys
import threading

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app import agent_loop, llm_log


class FakeModel:
    model_id = "fake-model"
    client = object()


def make_fake(script, stop_after=None):
    """script: [(content, finish_reason, tool_calls), ...] 按调用序返回。
    stop_after: 第 N 次调用后置位 stop_event（模拟用户停止）。"""
    state = {"i": 0, "events": []}

    def fake(model, kwargs, *, sse, stop_event=None, **_kw):
        i = state["i"]
        state["i"] += 1
        state["events"].append({
            "tools": kwargs.get("tools"),
            "n_msgs": len(kwargs.get("messages") or []),
            "has_continue_prompt": any(
                isinstance(m, dict) and "紧接上文" in str(m.get("content") or "")
                for m in (kwargs.get("messages") or [])),
        })
        if stop_after is not None and i >= stop_after and stop_event is not None:
            stop_event.set()
        if i >= len(script):
            return {"content": "", "tool_calls": [], "finish_reason": "stop",
                    "pushed": False, "error": None}
        text, fr, tcs = script[i]
        for j in range(0, len(text), 12):
            sse({"type": "delta", "content": text[j:j + 12]})
        return {"content": text, "tool_calls": tcs, "finish_reason": fr,
                "pushed": bool(text), "error": None}

    return fake, state


def run_case(name, script, stop_after=None, tools=None, stop_event=None):
    llm_log.clear()
    events = []
    fake, state = make_fake(script, stop_after=stop_after)
    orig = agent_loop._stream_model_call
    agent_loop._stream_model_call = fake
    try:
        meta = {}
        text = agent_loop.run_agent_loop(
            [{"role": "system", "content": "sys"},
             {"role": "user", "content": "详细介绍黑洞"}],
            model=FakeModel(), sse=events.append,
            tools=tools if tools is not None else [{"function": {"name": "run_bash"}}],
            stop_event=stop_event,
            result_meta=meta,
        )
    finally:
        agent_loop._stream_model_call = orig

    kinds = [e["type"] for e in events]
    end = next((e for e in events if e["type"] == "agent_end"), {})
    cont_n = sum(1 for k in kinds if k == "agent_continue")
    snap = llm_log.snapshot()
    notes = [e.get("params", {}).get("note") for e in snap if e["kind"] == "llm_call"]
    print(f"\n===== {name} =====")
    print(f"模型调用次数: {state['i']}（期望 {len(script)}）")
    print(f"最终答案: {text!r}")
    print(f"agent_end: {end}")
    print(f"agent_continue 事件数: {cont_n}")
    print(f"result_meta: {meta}")
    print(f"各次调用 tools / 消息数 / 含续写指令: "
          + " | ".join(f"tools={e['tools'] and len(e['tools'])} n={e['n_msgs']} cont={e['has_continue_prompt']}"
                       for e in state["events"]))
    print(f"日志 llm_call notes: {notes}")
    return {"calls": state["i"], "text": text, "end": end, "meta": meta,
            "cont_n": cont_n, "events": state["events"], "notes": notes}


fails = []


def check(label, got, want):
    ok = got == want
    if not ok:
        fails.append(label)
    print(("PASS " if ok else "FAIL ") + label + f" = {got!r}" + ("" if ok else f"（期望 {want!r}）"))


# 生产默认：关闭自动续写（AGENT_MAX_CONTINUE=0），只下 truncated 标记，
# 由用户显式发送「继续」走标准 chat 路径。
_default_continue = agent_loop.AGENT_MAX_CONTINUE
check("默认关闭自动续写", _default_continue, 0)
r0 = run_case("默认关闭时不续写", [("半句答案", "length", [])])
check("默认关闭：只调用一次", r0["calls"], 1)
check("默认关闭：truncated=True", r0["end"].get("truncated"), True)
check("默认关闭：continue_rounds=0", r0["end"].get("continue_rounds"), 0)

# 以下用例仍覆盖续写循环代码本身：显式把常量改回 3（生产默认 0，随时可恢复）。
agent_loop.AGENT_MAX_CONTINUE = 3

# 用例 1：三轮续写后仍被截断 → truncated=True, continue_rounds=3
r1 = run_case("续写预算用尽仍截断", [
    ("答案甲", "length", []),
    ("续1", "length", []),
    ("续2", "length", []),
    ("续3", "length", []),
])
check("用例1 调用次数", r1["calls"], 4)
check("用例1 答案拼接", r1["text"], "答案甲续1续2续3")
check("用例1 truncated", r1["end"].get("truncated"), True)
check("用例1 continue_rounds", r1["end"].get("continue_rounds"), 3)
check("用例1 meta", r1["meta"], {"truncated": True, "continue_rounds": 3,
                                 "unfinished": False, "finish_reason": "length",
                                 "detail": "answer"})
check("用例1 续写指令事件数", r1["cont_n"], 3)
check("用例1 主调用带 tools", bool(r1["events"][0]["tools"]), True)
check("用例1 续写不带 tools", all(not e["tools"] for e in r1["events"][1:]), True)
check("用例1 续写消息含指令", all(e["has_continue_prompt"] for e in r1["events"][1:]), True)
# snapshot 为新在前：续写 #3 最新，主调用（无 note）最旧
check("用例1 日志续写标记", r1["notes"],
      ["自动续写 #3", "自动续写 #2", "自动续写 #1", None])

# 用例 2：第 2 次续写后完整 → truncated=False, continue_rounds=2
r2 = run_case("续写后完整", [
    ("答案甲", "length", []),
    ("续1", "length", []),
    ("续2完。", "stop", []),
])
check("用例2 调用次数", r2["calls"], 3)
check("用例2 答案拼接", r2["text"], "答案甲续1续2完。")
check("用例2 truncated", r2["end"].get("truncated"), False)
check("用例2 continue_rounds", r2["end"].get("continue_rounds"), 2)
check("用例2 meta", r2["meta"], {"truncated": False, "continue_rounds": 2,
                                 "unfinished": False, "finish_reason": "length",
                                 "detail": "answer"})

# 用例 3：未截断 → 不续写
r3 = run_case("未截断不续写", [("完整答案", "stop", [])])
check("用例3 调用次数", r3["calls"], 1)
check("用例3 truncated", r3["end"].get("truncated"), False)
check("用例3 continue_rounds", r3["end"].get("continue_rounds"), 0)
check("用例3 无续写事件", r3["cont_n"], 0)
check("用例3 无续写日志标记", all(n is None for n in r3["notes"]), True)

# 用例 4：截断后用户停止 → 不续写（stopped 路径，无截断提示——用户主动停的）
r4 = run_case("截断后用户停止", [
    ("答案甲", "length", []),
    ("不该出现的续写", "stop", []),
], stop_after=0, stop_event=threading.Event())
check("用例4 调用次数", r4["calls"], 1)
check("用例4 结束原因", r4["end"].get("reason"), "stopped")
check("用例4 truncated 缺省", r4["end"].get("truncated"), None)
check("用例4 continue_rounds 缺省", r4["end"].get("continue_rounds"), None)
check("用例4 meta 默认值", r4["meta"], {"truncated": False, "continue_rounds": 0})

# 用例 5：普通对话（无 tools）截断 → 同样续写
r5 = run_case("无 tools 也续写", [
    ("答案甲", "length", []),
    ("续完。", "stop", []),
], tools=[])
check("用例5 调用次数", r5["calls"], 2)
check("用例5 答案拼接", r5["text"], "答案甲续完。")
check("用例5 truncated", r5["end"].get("truncated"), False)

print("\n" + ("全部通过 ✅" if not fails else f"失败 {len(fails)} 项: {fails} ❌"))
sys.exit(1 if fails else 0)
