# 单元测试：run_tasks 防重跑 + need_summary 按需汇总 + 子任务上下文瘦身
# （假模型，不依赖真实推理）
import os
import json
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app import agent_loop, llm_log


class FakeModel:
    model_id = "fake-model"
    client = object()


def rt_call(call_id, tasks, need_summary=None):
    args = {"tasks": tasks}
    if need_summary is not None:
        args["need_summary"] = need_summary
    return [{"id": call_id, "name": "run_tasks", "arguments": json.dumps(args, ensure_ascii=False)}]


TASKS2 = [
    {"title": "子任务甲", "instruction": "执行子任务甲指令"},
    {"title": "子任务乙", "instruction": "执行子任务乙指令"},
]


def make_fake(script):
    """script: [(content, finish_reason, tool_calls), ...] 按全局调用序返回
    （父循环与子任务循环共用同一个队列——顺序即：父#1 → 子#1 → 子#2 → 父#2…）。"""
    state = {"i": 0, "events": []}

    def fake(model, kwargs, *, sse, stop_event=None, **_kw):
        i = state["i"]
        state["i"] += 1
        state["events"].append({
            "tools": kwargs.get("tools"),
            "messages": [{"role": m.get("role"),
                          "content": str(m.get("content") or "")[:2000]}
                         for m in (kwargs.get("messages") or [])],
        })
        if i >= len(script):
            return {"content": "", "tool_calls": [], "finish_reason": "stop",
                    "pushed": False, "error": None}
        text, fr, tcs = script[i]
        for j in range(0, len(text), 12):
            sse({"type": "delta", "content": text[j:j + 12]})
        return {"content": text, "tool_calls": tcs, "finish_reason": fr,
                "pushed": bool(text), "error": None}

    return fake, state


def run_case(name, script, messages=None, request_prompt=None, tools=None):
    llm_log.clear()
    events = []
    fake, state = make_fake(script)
    orig = agent_loop._stream_model_call
    agent_loop._stream_model_call = fake
    try:
        text = agent_loop.run_agent_loop(
            messages if messages is not None else [
                {"role": "system", "content": "sys"},
                {"role": "user", "content": "详细介绍黑洞"}],
            model=FakeModel(), sse=events.append,
            tools=tools if tools is not None else [{"function": {"name": "run_tasks"}}],
            request_prompt=request_prompt,
        )
    finally:
        agent_loop._stream_model_call = orig

    kinds = [e["type"] for e in events]
    end = next((e for e in events if e["type"] == "agent_end"), {})
    # 只数父循环的 delta（子任务 delta 带 task_index，前端路由到分栏列，
    # 不进主气泡；主气泡内容 = 父循环 delta 拼接）
    delta_text = "".join(e.get("content", "") for e in events
                         if e["type"] == "delta" and "task_index" not in e)
    task_starts = sum(1 for k in kinds if k == "task_start")
    # llm_call 的 task_index 只在 SSE 副本里注入（环形缓冲存的是原始条目），
    # 因此从事件流里统计父子调用次数
    log_entries = [e["entry"] for e in events
                   if e["type"] == "llm_log" and e.get("entry", {}).get("kind") == "llm_call"]
    parent_calls = sum(1 for e in log_entries if "task_index" not in e)
    sub_calls = sum(1 for e in log_entries if "task_index" in e)
    print(f"\n===== {name} =====")
    print(f"模型调用次数: {state['i']}（脚本长度 {len(script)}）")
    print(f"最终答案: {text!r}")
    print(f"agent_end: {end}  task_start 数: {task_starts}")
    print(f"日志 llm_call：父循环 {parent_calls} 次 / 子任务 {sub_calls} 次")
    return {"calls": state["i"], "text": text, "end": end, "events": events,
            "kinds": kinds, "delta_text": delta_text, "task_starts": task_starts,
            "state": state, "parent_calls": parent_calls, "sub_calls": sub_calls}


fail = 0


def check(name, got, want):
    global fail
    ok = got == want
    if not ok:
        fail += 1
    print(("PASS" if ok else "FAIL") + f"  {name} = {got!r}" + ("" if ok else f"（期望 {want!r}）"))


# ---------- 用例 1：need_summary=false → 跳过汇总轮，拼接结果即最终答案 ----------
r1 = run_case("need_summary=false 跳过汇总", [
    ("", "tool_calls", rt_call("c1", TASKS2, need_summary=False)),
    ("子任务甲的结果内容", "stop", []),
    ("子任务乙的结果内容", "stop", []),
    ("不该出现的汇总答案", "stop", []),  # 若被消费说明汇总轮没跳过
])
check("用例1 调用次数（父1+子2，汇总轮被跳过）", r1["calls"], 3)
check("用例1 task_start 数", r1["task_starts"], 2)
check("用例1 agent_end reason", r1["end"].get("reason"), "completed")
check("用例1 最终答案=拼接结果",
      r1["text"],
      "## 子任务甲\n\n子任务甲的结果内容\n\n## 子任务乙\n\n子任务乙的结果内容")
check("用例1 delta 拼接与最终答案一致", r1["delta_text"], r1["text"])
check("用例1 父循环模型调用只有 1 次", r1["parent_calls"], 1)
check("用例1 子任务模型调用 2 次", r1["sub_calls"], 2)
check("用例1 没有消耗脚本里第 4 步（汇总）", "不该出现" in r1["text"], False)

# ---------- 用例 1b：need_summary 传字符串 "false" 也容错跳过 ----------
r1b = run_case('need_summary="false" 字符串容错', [
    ("", "tool_calls", rt_call("c1", TASKS2, need_summary="false")),
    ("甲结果", "stop", []),
    ("乙结果", "stop", []),
    ("不该出现的汇总", "stop", []),
])
check("用例1b 调用次数", r1b["calls"], 3)
check("用例1b 最终答案含两个子任务标题", ("## 子任务甲" in r1b["text"]) and ("## 子任务乙" in r1b["text"]), True)

# ---------- 用例 2：默认（不传 need_summary）→ 汇总轮照跑（现状不回归） ----------
r2 = run_case("默认 need_summary 汇总照跑", [
    ("", "tool_calls", rt_call("c1", TASKS2)),
    ("子任务甲的结果内容", "stop", []),
    ("子任务乙的结果内容", "stop", []),
    ("综合后的最终答案", "stop", []),
])
check("用例2 调用次数（父1+子2+父2汇总）", r2["calls"], 4)
check("用例2 最终答案=汇总轮文本", r2["text"], "综合后的最终答案")
check("用例2 父循环模型调用 2 次", r2["parent_calls"], 2)
# 汇总轮（第 4 次调用）的 messages 里应带回填的 tool 结果与“请综合”note
last_msgs = r2["state"]["events"][3]["messages"]
tool_msgs = [m for m in last_msgs if m["role"] == "tool"]
check("用例2 汇总轮收到 role=tool 回填", len(tool_msgs), 1)
check("用例2 tool 回填含子任务标题", "子任务甲" in (tool_msgs[0]["content"] if tool_msgs else ""), True)
check("用例2 tool 回填含“请综合”note", "请综合这些结果" in (tool_msgs[0]["content"] if tool_msgs else ""), True)

# ---------- 用例 3：防重跑——汇总轮模型再次调用 run_tasks 不被执行 ----------
r3 = run_case("二次 run_tasks 被劝退不重跑", [
    ("", "tool_calls", rt_call("c1", TASKS2)),
    ("子任务甲的结果内容", "stop", []),
    ("子任务乙的结果内容", "stop", []),
    ("", "tool_calls", rt_call("c2", [
        {"title": "重复甲", "instruction": "再跑一次子任务甲指令"},
        {"title": "重复乙", "instruction": "再跑一次子任务乙指令"},
    ])),
    ("基于已有结果的最终答案", "stop", []),
])
check("用例3 调用次数（父1+子2+父2劝退+父3答案=5，若重跑应为 7）", r3["calls"], 5)
check("用例3 task_start 仍为 2（子任务没有重跑）", r3["task_starts"], 2)
check("用例3 最终答案", r3["text"], "基于已有结果的最终答案")
# 第 5 次调用（父#3）应收到“已执行过任务拆分”的劝退 tool 结果
msgs5 = r3["state"]["events"][4]["messages"]
tool_msgs5 = [m for m in msgs5 if m["role"] == "tool"]
joined5 = " ".join(m["content"] for m in tool_msgs5)
check("用例3 劝退文案已回填", "已执行过任务拆分" in joined5, True)
check("用例3 重跑任务的标题没有出现", "重复甲" in r3["text"], False)

# ---------- 用例 4：子任务上下文瘦身（系统 + 最近2条 + 原始需求 + 指令） ----------
hist_messages = [
    {"role": "system", "content": "sys"},
    {"role": "user", "content": "旧问题1"},
    {"role": "assistant", "content": "旧回答1"},
    {"role": "user", "content": "旧问题2"},
    {"role": "assistant", "content": "旧回答2"},
    {"role": "user", "content": "详细介绍黑洞"},
]
r4 = run_case("子任务上下文瘦身", [
    ("", "tool_calls", rt_call("c1", TASKS2, need_summary=False)),
    ("甲结果", "stop", []),
    ("乙结果", "stop", []),
], messages=hist_messages, request_prompt="详细介绍黑洞")
sub_msgs = r4["state"]["events"][1]["messages"]  # 子任务甲收到的 messages
roles = [m["role"] for m in sub_msgs]
all_text = " ".join(m["content"] for m in sub_msgs)
check("用例4 子任务消息条数（system+最近2条+原始需求与指令合并）", len(sub_msgs), 4)
check("用例4 角色序列", roles, ["system", "user", "assistant", "user"])
check("用例4 不含更早历史（旧问题1/旧回答1）", ("旧问题1" in all_text) or ("旧回答1" in all_text), False)
check("用例4 含最近 2 条历史（旧问题2）", "旧问题2" in all_text, True)
check("用例4 含原始需求", "【用户的原始需求】详细介绍黑洞" in all_text, True)
check("用例4 原始需求带背景限定（防子任务执行父级指令）", "请只完成下面这条子任务指令" in all_text, True)
check("用例4 含本条子任务指令", "执行子任务甲指令" in all_text, True)
check("用例4 最终答案不受历史瘦身影响", "## 子任务甲" in r4["text"], True)

# ---------- 防复发：思考预算必须贯穿 run_tasks 参数链 ----------
# 曾因 run_subtasks 缺 reasoning_budget 参数，子任务循环抛 NameError 被兜底
# except 吞掉，表现为「每条子任务都无内容」，且后续断言全部失效。
import ast
import inspect

check("run_subtasks 声明 reasoning_budget 参数",
      "reasoning_budget" in inspect.signature(agent_loop.run_subtasks).parameters,
      True)
_src = open("app/agent_loop.py", encoding="utf-8").read()
_calls = [n for n in ast.walk(ast.parse(_src))
          if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
          and n.func.id == "run_subtasks"]
check("父循环把 reasoning_budget 透传给 run_subtasks",
      any(any(k.arg == "reasoning_budget" for k in c.keywords) for c in _calls),
      True)

print("\n" + ("全部通过" if fail == 0 else f"有 {fail} 项失败"))
sys.exit(1 if fail else 0)
