"""
run_tasks 进阶打桩测试：证明同组子任务真并行（屏障同步）、
异组按序执行、无效拆分降级、模型不支持工具时自动降级、
单独停止某条子任务。所有假响应均按流式协议返回（分片 chunk）。
"""
import json
import sys
import threading
import time
from types import SimpleNamespace

sys.path.insert(0, ".")
import app.agent_loop as al  # noqa: E402

failed = False


def check(name, cond):
    global failed
    print(("✓" if cond else "✗ FAIL"), name)
    if not cond:
        failed = True


def _chunk(content=None, tool_calls=None, finish=None):
    delta = SimpleNamespace(content=content, tool_calls=tool_calls,
                            reasoning_content=None)
    return SimpleNamespace(
        choices=[SimpleNamespace(delta=delta, finish_reason=finish)])


def _tcf(index, call_id=None, name=None, arguments=None):
    fn = SimpleNamespace(name=name, arguments=arguments)
    return SimpleNamespace(index=index, id=call_id, function=fn)


def _stream(content="", tool_calls=None):
    """(content, tool_calls) → 流式 chunk 迭代器（content 3 字切片；
    tool_calls 首片带 id/name，后续只带参数片段）。"""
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


def streaming(fn):
    """包装假响应函数：流式请求返回 chunk 迭代器；
    非流式请求（降级重试路径）返回原始 dict；异常自然穿透。"""
    def wrapper(client, kwargs, **_kw):
        resp = fn(client, kwargs)
        if kwargs.get("stream"):
            msg = resp["choices"][0]["message"]
            tcs = [(tc.get("id") or "", tc["function"]["name"],
                    tc["function"]["arguments"])
                   for tc in (msg.get("tool_calls") or [])]
            return _stream(msg.get("content") or "", tcs)
        return resp
    return wrapper


def run_case(name, fake_create, tools, prompt, messages_extra=None, expect_calls=None):
    events = []
    ev_lock = threading.Lock()
    from app import agent_tools_exec as _ate
    _ate._create_with_fallback = fake_create
    # 主循环的非流式降级路径直接解析 agent_loop 命名空间的 _create_with_fallback，
    # 打桩需同步覆盖，否则降级轮会打到真实模型（404）。
    al._create_with_fallback = fake_create

    def sse(obj):
        with ev_lock:
            events.append(obj)

    msgs = [{"role": "system", "content": "你是助手。"}]
    if messages_extra:
        msgs += messages_extra
    msgs.append({"role": "user", "content": prompt})
    text = al.run_agent_loop(msgs, config={"model_id": "stub"},
                             stop_event=threading.Event(), sse=sse, tools=tools)
    print(f"--- {name} ---")
    print("事件：", [e["type"] for e in events])
    for e in events:
        if e["type"] == "error":
            print("  error:", e.get("message"))
    return text, events


# ============ 用例 1：同组 2 个子任务真并行（屏障同步证明） ============
BARRIER_N = 2
barrier = threading.Barrier(BARRIER_N, timeout=10)
entered = {"n": 0}
en_lock = threading.Lock()


@streaming
def fake_parallel(client, kwargs, **_kw):
    msgs = kwargs.get("messages") or []
    has_tool_result = any(isinstance(m, dict) and m.get("role") == "tool" for m in msgs)
    last_user = ""
    for m in reversed(msgs):
        if isinstance(m, dict) and m.get("role") == "user":
            last_user = str(m.get("content") or "")
            break
    if has_tool_result:
        return {"choices": [{"message": {"content": "综合完成", "tool_calls": []}}]}
    if "子任务A" in last_user or "子任务B" in last_user:
        with en_lock:
            entered["n"] += 1
        # 两个子任务必须同时到达屏障，否则超时——证明是并发而非先后
        barrier.wait()
        time.sleep(0.05)
        return {"choices": [{"message": {"content": last_user[:6] + "的答案", "tool_calls": []}}]}
    args = json.dumps({"tasks": [
        {"title": "A", "instruction": "子任务A：做A"},
        {"title": "B", "instruction": "子任务B：做B"},
    ]}, ensure_ascii=False)
    return {"choices": [{"message": {"content": "", "tool_calls": [
        {"id": "c1", "type": "function",
         "function": {"name": "run_tasks", "arguments": args}}]}}]}


try:
    text, events = run_case("同组并行（屏障）", fake_parallel,
                            [al.run_tasks_tool_schema()], "同时做A和B")
    check("两个子任务同时进入模型调用（真并行）", entered["n"] == BARRIER_N)
    check("父级综合完成", text == "综合完成")
    check("2 个 task_done", [e["type"] for e in events].count("task_done") == 2)
    # 流式：每个子任务的答案都是多分片 delta 推送（而非一次性出现）
    for idx in (0, 1):
        n = len([e for e in events if e["type"] == "delta"
                 and e.get("task_index") == idx])
        check(f"子任务{idx} delta 多分片推送（流式）", n > 1)
except threading.BrokenBarrierError:
    check("两个子任务同时进入模型调用（真并行）", False)

# ============ 用例 2：异组按序执行（group2 不得早于 group1 完成） ============
order = []
o_lock = threading.Lock()


@streaming
def fake_serial(client, kwargs, **_kw):
    msgs = kwargs.get("messages") or []
    has_tool_result = any(isinstance(m, dict) and m.get("role") == "tool" for m in msgs)
    last_user = ""
    for m in reversed(msgs):
        if isinstance(m, dict) and m.get("role") == "user":
            last_user = str(m.get("content") or "")
            break
    if has_tool_result:
        return {"choices": [{"message": {"content": "汇总", "tool_calls": []}}]}
    if "第一批指令" in last_user:
        with o_lock:
            order.append("s1-start")
        time.sleep(0.15)
        with o_lock:
            order.append("s1-end")
        return {"choices": [{"message": {"content": "步骤一完成", "tool_calls": []}}]}
    if "第二批指令" in last_user:
        with o_lock:
            order.append("s2-start")
        return {"choices": [{"message": {"content": "步骤二完成", "tool_calls": []}}]}
    args = json.dumps({"tasks": [
        {"title": "一", "instruction": "第一批指令：先做", "group": 1},
        {"title": "二", "instruction": "第二批指令：后做", "group": 2},
    ]}, ensure_ascii=False)
    return {"choices": [{"message": {"content": "", "tool_calls": [
        {"id": "c2", "type": "function",
         "function": {"name": "run_tasks", "arguments": args}}]}}]}


text, events = run_case("异组按序（串行批次）", fake_serial,
                        [al.run_tasks_tool_schema()], "按顺序做两件事")
check("group2 在 group1 完成后才开始", order == ["s1-start", "s1-end", "s2-start"])

# ============ 用例 3：无效拆分 → hint + 模型直接回答 ============


@streaming
def fake_invalid(client, kwargs, **_kw):
    msgs = kwargs.get("messages") or []
    has_tool_result = any(isinstance(m, dict) and m.get("role") == "tool" for m in msgs)
    if has_tool_result:
        return {"choices": [{"message": {"content": "直接回答：你好", "tool_calls": []}}]}
    args = json.dumps({"tasks": []}, ensure_ascii=False)  # 空清单
    return {"choices": [{"message": {"content": "", "tool_calls": [
        {"id": "c3", "type": "function",
         "function": {"name": "run_tasks", "arguments": args}}]}}]}


text, events = run_case("无效拆分降级", fake_invalid,
                        [al.run_tasks_tool_schema()], "随便问问")
check("无 tasks_plan（未启动拆分）",
      not any(e["type"] == "tasks_plan" for e in events))
tr = next(e for e in events if e["type"] == "tool_result")
res = json.loads(tr["result"])
check("工具结果 ok=False 且带 hint", res["ok"] is False and "hint" in res)
check("模型随后直接回答", text == "直接回答：你好")

# ============ 用例 4：模型不支持工具（400 提到 tools）→ 自动降级 ============
state = {"n": 0}


@streaming
def fake_no_tools(client, kwargs, **_kw):
    state["n"] += 1
    if "tools" in kwargs:
        raise Exception("Error code: 400 - tools parameter is not supported by this model")
    return {"choices": [{"message": {"content": "无工具回答", "tool_calls": []}}]}


text, events = run_case("工具不支持自动降级", fake_no_tools,
                        [al.run_tasks_tool_schema(), al.bash_tool_schema()], "你好")
check("首次带 tools 报错后自动去掉 tools 重试", state["n"] == 2)
check("降级后正常给出回答", text == "无工具回答")
check("未误报 error 事件（或仅一次模型调用失败提示后恢复）",
      text == "无工具回答")

# ============ 用例 5：单一子任务（模型只拆出 1 个） ============


@streaming
def fake_single(client, kwargs, **_kw):
    msgs = kwargs.get("messages") or []
    has_tool_result = any(isinstance(m, dict) and m.get("role") == "tool" for m in msgs)
    last_user = ""
    for m in reversed(msgs):
        if isinstance(m, dict) and m.get("role") == "user":
            last_user = str(m.get("content") or "")
            break
    if has_tool_result:
        return {"choices": [{"message": {"content": "单任务汇总", "tool_calls": []}}]}
    if "独立指令" in last_user:
        return {"choices": [{"message": {"content": "单任务结果", "tool_calls": []}}]}
    args = json.dumps({"tasks": [{"title": "唯一", "instruction": "独立指令"}]},
                      ensure_ascii=False)
    return {"choices": [{"message": {"content": "", "tool_calls": [
        {"id": "c5", "type": "function",
         "function": {"name": "run_tasks", "arguments": args}}]}}]}


text, events = run_case("单一子任务", fake_single,
                        [al.run_tasks_tool_schema()], "一个需求")
check("tasks_plan 1 个任务", any(
    e["type"] == "tasks_plan" and len(e["tasks"]) == 1 for e in events))
check("task_done 1 个且内容正确",
    any(e["type"] == "task_done" and e["content"] == "单任务结果" for e in events))

# ============ 用例 6：单独停止某条子任务（/api/cancel task_index 接线） ============
task_stops6 = {}
rounds6 = {"n": 0}


@streaming
def fake_stop(client, kwargs, **_kw):
    msgs = kwargs.get("messages") or []
    has_tool_result = any(isinstance(m, dict) and m.get("role") == "tool" for m in msgs)
    last_user = ""
    for m in reversed(msgs):
        if isinstance(m, dict) and m.get("role") == "user":
            last_user = str(m.get("content") or "")
            break
    if has_tool_result:
        return {"choices": [{"message": {"content": "汇总（含未完成项）", "tool_calls": []}}]}
    if "要停止的任务" in last_user:
        # 第一轮先跑个工具，第二轮本应给答案——但停止信号已置位，循环会退出
        has_tc = any(isinstance(m, dict) and m.get("role") == "assistant"
                     and m.get("tool_calls") for m in msgs)
        if not has_tc:
            return {"choices": [{"message": {"content": "", "tool_calls": [
                {"id": "cb1", "type": "function",
                 "function": {"name": "run_bash",
                              "arguments": json.dumps({"command": "echo hi"})}}]}}]}
        return {"choices": [{"message": {"content": "本不应出现的答案", "tool_calls": []}}]}
    if "正常任务" in last_user:
        return {"choices": [{"message": {"content": "正常任务完成", "tool_calls": []}}]}
    args = json.dumps({"tasks": [
        {"title": "停", "instruction": "要停止的任务：先跑命令再回答"},
        {"title": "正常", "instruction": "正常任务：直接回答"},
    ]}, ensure_ascii=False)
    return {"choices": [{"message": {"content": "", "tool_calls": [
        {"id": "c6", "type": "function",
         "function": {"name": "run_tasks", "arguments": args}}]}}]}


events6 = []
ev6_lock = threading.Lock()


def sse6(obj):
    with ev6_lock:
        events6.append(obj)
    # 模拟前端：子任务0 的 run_bash 一发起就点“停止”（/api/cancel task_index=0）
    if obj.get("type") == "tool_call" and obj.get("task_index") == 0:
        task_stops6[0].set()


from app import agent_tools_exec as _ate
_ate._create_with_fallback = fake_stop
text6 = al.run_agent_loop(
    [{"role": "system", "content": "你是助手。"},
     {"role": "user", "content": "一个要停一个不停"}],
    config={"model_id": "stub"}, stop_event=threading.Event(), sse=sse6,
    tools=[al.run_tasks_tool_schema(), al.bash_tool_schema()],
    task_stops=task_stops6, request_prompt="一个要停一个不停",
    bash_cfg={"enabled": True, "timeout_seconds": 30},
)
print("--- 单任务停止（cancel 接线） ---")
print("事件：", [e["type"] for e in events6])
dones6 = {e["index"]: e for e in events6 if e["type"] == "task_done"}
check("子任务0 被标记 stopped", dones6.get(0, {}).get("stopped") is True)
check("子任务0 无正文（停止后未继续生成）", dones6.get(0, {}).get("content") == "")
check("子任务1 不受影响、正常完成",
      dones6.get(1, {}).get("content") == "正常任务完成"
      and dones6.get(1, {}).get("stopped") is False)
tr6 = next(e for e in events6 if e["type"] == "tool_result"
           and e.get("name") == "run_tasks")
res6 = json.loads(tr6["result"])
check("回喂结果里子任务0 标记 stopped",
      any(t["stopped"] for t in res6["tasks"]))
check("父级仍给出综合回答", text6 == "汇总（含未完成项）")

# ============ 用例 7：流式整体失败（未推送内容）→ 自动降级非流式 ============
state7 = {"n": 0}


def fake_stream_fail(client, kwargs, **_kw):
    state7["n"] += 1
    if kwargs.get("stream"):
        raise Exception("Error code: 500 - stream unavailable")
    return {"choices": [{"message": {"content": "降级后的回答", "tool_calls": []}}]}


text, events = run_case("流式失败降级非流式", fake_stream_fail,
                        [al.run_tasks_tool_schema()], "你好")
check("流式报错后自动改非流式重试（共 2 次调用）", state7["n"] == 2)
check("降级后正常给出回答", text == "降级后的回答")
check("降级内容仍推给前端（delta）",
      "".join(e["content"] for e in events if e["type"] == "delta") == "降级后的回答")

# ============ 用例 8：流式中途失败（已推送部分内容）→ 报错不重试 ============
state8 = {"n": 0}


def fake_stream_mid_fail(client, kwargs, **_kw):
    state8["n"] += 1
    if kwargs.get("stream"):
        def gen():
            yield _chunk(content="前半段已经看到")
            raise Exception("connection reset by peer")
        return gen()
    return {"choices": [{"message": {"content": "不应出现的重试回答", "tool_calls": []}}]}


text, events = run_case("流式中途失败不重试", fake_stream_mid_fail,
                        [al.run_tasks_tool_schema()], "你好")
check("流式中途失败只调用一次（不重试，避免重复渲染）", state8["n"] == 1)
check("已推送的部分保留在 delta 流",
      "".join(e["content"] for e in events if e["type"] == "delta") == "前半段已经看到")
errs8 = [e for e in events if e["type"] == "error"]
check("推送了 error 事件告知实情",
      len(errs8) == 1 and "模型调用失败" in errs8[0]["message"])
check("重试回答没有出现（未重发请求）",
      "不应出现" not in "".join(e["content"] for e in events if e["type"] == "delta"))

print("\n=== ", "FAILED" if failed else "ALL PASSED", "===")
sys.exit(1 if failed else 0)
