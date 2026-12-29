"""
run_tasks（Agent 自主拆分执行）打桩集成测试。

不依赖真实模型：猴补 _create_with_fallback，按上下文特征返回不同**流式**响应，
验证完整事件链与内容隔离：
  父轮1（带 tools、无 tool 结果）→ 调 run_tasks 拆 2 个并行子任务
  子任务（各自 agent loop）      → 纯文本回答（流式分片推送）
  父轮2（带 tool 结果）          → 综合回答
断言：tasks_plan / task_start / 带 task_index 的 delta（多分片，证明流式）/
  delta_retract（工具轮思考撤回）/ task_done / 父级 tool_result 含两子任务内容 /
  无内容串扰 / 停止信号登记。
"""
import json
import sys
import threading
from types import SimpleNamespace

sys.path.insert(0, ".")
import app.agent_loop as al  # noqa: E402

PROMPT = "请先介绍你自己，再介绍一下黑洞"
SUB1 = "用一段话介绍你自己（名字、性格、能力）"
SUB2 = "用一段话介绍黑洞（定义、形成、性质）"
ANS1 = "我是方块，用户的私人全能助手。"
ANS2 = "黑洞是引力极强的天体，连光也无法逃逸。"
SYNTH = "综合：方块的自我介绍 + 黑洞的知识。"

events = []
ev_lock = threading.Lock()
model_calls = {"n": 0}
mc_lock = threading.Lock()


def _chunk(content=None, tool_calls=None, finish=None):
    delta = SimpleNamespace(content=content, tool_calls=tool_calls,
                            reasoning_content=None)
    return SimpleNamespace(
        choices=[SimpleNamespace(delta=delta, finish_reason=finish)])


def _tcf(index, call_id=None, name=None, arguments=None):
    fn = SimpleNamespace(name=name, arguments=arguments)
    return SimpleNamespace(index=index, id=call_id, function=fn)


def _stream(content="", tool_calls=None):
    """把 (content, tool_calls) 转成流式 chunk 迭代器：
    content 按 3 字切片；tool_calls 首片带 id/name，后续只带参数片段。"""
    chunks = []
    for i in range(0, len(content), 3):
        chunks.append(_chunk(content=content[i:i + 3]))
    for idx, (cid, name, args) in enumerate(tool_calls or []):
        first = True
        for j in range(0, len(args), 5):
            piece = args[j:j + 5]
            if first:
                chunks.append(_chunk(tool_calls=[_tcf(idx, cid, name, piece)]))
                first = False
            else:
                chunks.append(_chunk(tool_calls=[_tcf(idx, None, None, piece)]))
    chunks.append(_chunk(finish="tool_calls" if tool_calls else "stop"))
    return iter(chunks)


def fake_create(client, kwargs, **_kw):
    with mc_lock:
        model_calls["n"] += 1
    msgs = kwargs.get("messages") or []
    has_tools = "tools" in kwargs
    has_tool_result = any(isinstance(m, dict) and m.get("role") == "tool" for m in msgs)
    last_user = ""
    for m in reversed(msgs):
        if isinstance(m, dict) and m.get("role") == "user":
            last_user = str(m.get("content") or "")
            break

    if has_tools and has_tool_result:
        # 父轮 2：拿到子任务结果 → 综合回答
        resp = {"choices": [{"message": {"content": SYNTH, "tool_calls": []}}]}
    elif SUB1 in last_user:
        resp = {"choices": [{"message": {"content": ANS1, "tool_calls": []}}]}
    elif SUB2 in last_user:
        resp = {"choices": [{"message": {"content": ANS2, "tool_calls": []}}]}
    elif has_tools:
        # 父轮 1：决定拆分（附带一句"思考"文本，验证工具轮撤回逻辑）
        args = json.dumps({"tasks": [
            {"title": "自我介绍", "instruction": SUB1, "group": 1},
            {"title": "黑洞介绍", "instruction": SUB2, "group": 1},
        ]}, ensure_ascii=False)
        resp = {"choices": [{"message": {"content": "我来拆分执行。", "tool_calls": [
            {"id": "call_rt_1", "type": "function",
             "function": {"name": "run_tasks", "arguments": args}}]}}]}
    else:
        # 无 tools（降级路径）
        resp = {"choices": [{"message": {"content": "（无工具降级回答）", "tool_calls": []}}]}

    if kwargs.get("stream"):
        msg = resp["choices"][0]["message"]
        tcs = [("call_rt_1", "run_tasks", tc["function"]["arguments"])
               for tc in (msg.get("tool_calls") or [])]
        return _stream(msg.get("content") or "", tcs)
    return resp


from app import agent_tools_exec as _ate
_ate._create_with_fallback = fake_create


def sse(obj):
    with ev_lock:
        events.append(obj)


class FakeModel:
    model_id = "stub-model"

    class client:
        pass


task_stops = {}
messages = [
    {"role": "system", "content": "你是助手。"},
    {"role": "user", "content": PROMPT},
]

text = al.run_agent_loop(
    messages,
    config={"model_id": "stub-model"},
    stop_event=threading.Event(),
    sse=sse,
    tools=[al.run_tasks_tool_schema()],
    task_stops=task_stops,
    request_prompt=PROMPT,
    history_folder=None,
)

types = [e["type"] for e in events]
print("事件序列：", types)

# ---- 断言 ----
def check(name, cond):
    print(("✓" if cond else "✗ FAIL"), name)
    if not cond:
        globals()["failed"] = True

failed = False
check("父级最终答案为综合文本", text == SYNTH)
check("下发 tasks_plan", "tasks_plan" in types)
plan = next(e for e in events if e["type"] == "tasks_plan")
check("tasks_plan 含 2 个子任务且同组并行",
      len(plan["tasks"]) == 2 and plan["tasks"][0]["group"] == 1
      and plan["tasks"][1]["group"] == 1 and plan["prompt"] == PROMPT)
check("task_start ×2", types.count("task_start") == 2)
starts = [e for e in events if e["type"] == "task_start"]
check("两个子任务 msg_id 不同", starts[0]["msg_id"] != starts[1]["msg_id"])
check("task_done ×2", types.count("task_done") == 2)
dones = {e["index"]: e for e in events if e["type"] == "task_done"}
check("子任务0 内容纯净（只有 ANS1）", dones[0]["content"] == ANS1)
check("子任务1 内容纯净（只有 ANS2）", dones[1]["content"] == ANS2)
check("子任务均未被停止", all(d["stopped"] is False for d in dones.values()))

# delta 事件按 task_index 隔离
d0 = "".join(e["content"] for e in events
             if e["type"] == "delta" and e.get("task_index") == 0)
d1 = "".join(e["content"] for e in events
             if e["type"] == "delta" and e.get("task_index") == 1)
check("子任务0 delta 流只有 ANS1", d0 == ANS1 and ANS2 not in d0)
check("子任务1 delta 流只有 ANS2", d1 == ANS2 and ANS1 not in d1)
check("子任务0 delta 多分片推送（流式非一次性）",
      len([e for e in events if e["type"] == "delta"
           and e.get("task_index") == 0]) > 1)

# 父级 tool_result 回喂内容
tr = next(e for e in events if e["type"] == "tool_result" and e.get("name") == "run_tasks")
res = json.loads(tr["result"])
check("tool_result ok 且含 2 条结果", res["ok"] and len(res["tasks"]) == 2)
check("tool_result 含两子任务正文",
      any(ANS1 in t["content"] for t in res["tasks"])
      and any(ANS2 in t["content"] for t in res["tasks"]))
check("tool_result 含综合提示 note", "综合" in res.get("note", ""))

# 停止信号登记（供 /api/cancel 单任务中断）
check("task_stops 登记了 2 个子任务", set(task_stops.keys()) == {0, 1})

# agent_end 只属于父任务（子任务的不外抛）
ends = [e for e in events if e["type"] == "agent_end"]
check("父任务 agent_end=completed 且仅 1 个",
      len(ends) == 1 and ends[0]["reason"] == "completed")

# 父轮1 的"我来拆分执行。"：流式期间按 delta 实时推送，随后 delta_retract
# 撤回改判为思考（前端负责搬进思考块）；该事件不属于任何子任务
retr = [e for e in events if e["type"] == "delta_retract"]
check("父级工具轮思考被 delta_retract 撤回",
      len(retr) == 1 and retr[0]["content"] == "我来拆分执行。"
      and retr[0].get("task_index") is None)
pd = "".join(e["content"] for e in events
             if e["type"] == "delta" and e.get("task_index") is None)
check("父级思考实时推送过（流式）", "我来拆分执行。" in pd)
check("父级综合答案也走 delta 流", SYNTH[:6] in pd)

print("\n模型调用次数：", model_calls["n"], "（父2 + 子2 = 4）")
check("模型共调用 4 次", model_calls["n"] == 4)

print("\n=== ", "FAILED" if failed else "ALL PASSED", "===")
sys.exit(1 if failed else 0)
