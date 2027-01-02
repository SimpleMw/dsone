# -*- coding: utf-8 -*-
"""orchestrate 综合回归 + 体检（纯桩，不依赖真实模型 / 服务）。

用法：python scripts/test_orchestrate.py

输出两类结论：
  PASS/FAIL   回归断言（FAIL 时非零退出，可直接进 CI / 改动后验收）
  ⚠ FINDING   当前实现的待优化项（只报告、不判失败；修复后应把对应
               finding 改成 check，避免问题回归）

覆盖：supervisor 文本决策解析、波次 / 依赖 / 上限、全局停止、断点续跑、
黑板并发与跨实例、worker 依赖上下文与 bb_write、SSE 事件序列、
前端刷新回放依赖的字段。
"""
from __future__ import annotations
from server_sources import server_code, server_ast  # noqa: E402

import json
import os
import shutil
import sys
import tempfile
import threading
import time
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app.agent_loop as al  # noqa: E402
import app.orchestrator as orch  # noqa: E402
import app.steering as steer_mod  # noqa: E402
import app.worker_msgs as wm  # noqa: E402
from pathlib import Path  # noqa: E402
ROOT = Path(__file__).resolve().parent.parent
# --- app.js split helper: concatenate all split files for string-presence checks ---
_APP_JS_SPLIT_FILES = ['app-core.js', 'app-mcp.js', 'app-chat.js', 'app-tools.js', 'app-workspace.js', 'app-tasks.js', 'app-voice.js']
def _read_app_js():
    """Read all app-*.js split files and return concatenated content."""
    parts = []
    for _f in _APP_JS_SPLIT_FILES:
        _p = ROOT / "static" / _f
        if _p.exists():
            parts.append(_p.read_text(encoding="utf-8"))
    return "\n".join(parts)

FAILED: list[str] = []
FINDINGS: list[str] = []


def check(name, cond, detail=""):
    print(("  PASS  " if cond else "  FAIL  ") + name
          + ("" if cond else "   <- " + str(detail)[:400]))
    if not cond:
        FAILED.append(name)


def finding(name, is_problem, detail=""):
    """is_problem=True 表示当前实现仍存在该问题。"""
    if is_problem:
        FINDINGS.append(name)
        print("  ⚠ FINDING  " + name + ("  <- " + str(detail)[:300] if detail else ""))
    else:
        print("  OK    " + name + "（已不存在）")


def _sec(title):
    print("\n== " + title + " ==")


class StubModel:
    model_id = "stub-model"

    class client:
        pass


def _sse_collector():
    events, lock = [], threading.Lock()

    def sse(obj):
        with lock:
            events.append(dict(obj))

    return events, sse


def _sup(decisions, seen=None):
    """supervisor 桩：按调用序号返回决策，并记录每次看到的 messages。"""
    n = [0]

    def call(model, messages, *, temperature=None, max_tokens=None):
        if seen is not None:
            seen.append([dict(m) for m in messages])
        d = decisions[min(n[0], len(decisions) - 1)]
        n[0] += 1
        return d

    return call


def _worker_stub(log, *, fail_ids=(), delay=0.0, set_global_stop=None):
    """替代 _run_worker：只跑黑板状态机 + 标准 SSE 事件，不进 agent loop。"""
    lock = threading.Lock()

    def stub(bb, task, task_index, *, base_messages, model, config,
             temperature, max_tokens, stop_event, task_stops, sse, bash_cfg,
             cwd, skills_ctx, history_folder, sub_tools, request_id, goal,
             split_records, split_seq=0):
        tid = task["id"]
        with lock:
            log.append({"tid": tid, "index": task_index,
                        "deps": list(task.get("depends_on") or []),
                        "instruction": task.get("instruction", ""),
                        "stop_same": stop_event is _GLOBAL_STOP["cur"],
                        "stop_is_set": bool(stop_event and stop_event.is_set())})
        sse({"type": "task_start", "index": task_index,
             "task_index": task_index, "tid": tid, "group": 0,
             "msg_id": "m-" + tid, "user_msg_id": "u-" + tid,
             "task": {"title": tid, "instruction": task.get("instruction", ""),
                      "depends_on": list(task.get("depends_on") or [])}})
        bb.event("worker:" + tid, "start", task.get("instruction", "")[:60])
        bb.upsert_task(tid, status="running")
        if set_global_stop is not None:
            set_global_stop.set()
        if delay:
            time.sleep(delay)
        if tid in fail_ids:
            bb.upsert_task(tid, status="error", error="boom")
            bb.event("worker:" + tid, "error", "boom")
            content = ""
        else:
            content = "结果-" + tid
            bb.upsert_task(tid, status="done", result=content)
            bb.event("worker:" + tid, "done", content)
        sse({"type": "task_done", "index": task_index,
             "task_index": task_index, "tid": tid,
             "content": content, "stopped": False})
        return content

    return stub


_GLOBAL_STOP = {"cur": None}


def _run_case(tmp, decisions, worker_stub, *, max_waves=5, max_workers=4,
              goal="总目标：体检", stop_event=None, request_id="case",
              seen=None, sub_tools=None):
    """worker_stub=None → 用真 _run_worker；decisions=None → 用外部 supervisor 桩。"""
    events, sse = _sse_collector()
    stop_event = stop_event or threading.Event()
    _GLOBAL_STOP["cur"] = stop_event
    real_sup, real_worker = orch._supervisor_call, orch._run_worker
    if decisions is not None:
        orch._supervisor_call = _sup(decisions, seen)
    if worker_stub is not None:
        orch._run_worker = worker_stub
    try:
        result = orch.run_orchestration(
            goal,
            base_messages=[{"role": "system", "content": "系统"},
                           {"role": "user", "content": "请编排"}],
            model=StubModel(), config={}, temperature=None, max_tokens=None,
            stop_event=stop_event, task_stops={}, sse=sse,
            bash_cfg=None, cwd=tmp, skills_ctx=None,
            history_folder=tmp, sub_tools=sub_tools if sub_tools is not None else [],
            request_id=request_id,
            split_records=[], max_waves=max_waves, max_workers=max_workers)
    finally:
        orch._supervisor_call, orch._run_worker = real_sup, real_worker
    bb_path = os.path.join(tmp, "orchestration", request_id + ".json")
    with open(bb_path, "r", encoding="utf-8") as f:
        bb_data = json.load(f)
    return result, events, bb_data, sse


def _plan(items):
    return {"action": "plan", "dispatch": [
        {"id": i, "title": i, "instruction": "请完成 " + i,
         "depends_on": d} for i, d in items]}


def _finish(summary="汇总完成"):
    return {"action": "finish", "summary": summary}


# ---------------------------------------------------------------- 解析矩阵
_sec("1. supervisor 文本决策解析矩阵")
PLAN_JSON = '[{"id":"a","instruction":"做A"}]'
parse_cases = [
    ("function= 块", '<function=plan><parameter=dispatch>' + PLAN_JSON +
     '</parameter></function>', "plan"),
    ("antml:invoke 块", '<antml:invoke name="plan"><parameter name="dispatch">'
     + PLAN_JSON + '</parameter></antml:invoke>', "plan"),
    ("plan({...}) 调用式", 'plan({"dispatch": ' + PLAN_JSON + '})', "plan"),
    ("裸 JSON action", '{"action":"plan","dispatch":' + PLAN_JSON + '}', "plan"),
    ("tool/arguments 嵌套", '{"tool":"plan","arguments":{"dispatch":'
     + PLAN_JSON + '}}', "plan"),
    ("finish({...})", 'finish({"summary":"全部完成"})', "finish"),
    ('finish("...")', 'finish("全部完成")', "finish"),
    ("function=finish 块", '<function=finish><parameter=summary>收尾'
     '</parameter></function>', "finish"),
    ("无关文本 -> None", "让我再想想下一步该怎么拆任务。", None),
    ("半成品 <tool_call> -> None", '<tool_call>{"name":"plan"', None),
    ("坏 JSON -> None", '{"action":"plan","dispatch":[{"id":', None),
]
for name, text, want in parse_cases:
    got = orch._parse_text_decision(text)
    action = got.get("action") if isinstance(got, dict) else None
    check("解析：" + name, action == want, (want, got))
    if want == "plan" and got:
        check("  dispatch 可消费：" + name,
              isinstance(got.get("dispatch"), list)
              and got["dispatch"][0].get("id") == "a", got)

# _supervisor_call：kwargs / 重试 / 误判
real_builder = orch._build_completion_kwargs
real_create = orch._create_with_fallback
built, created, created_kw = [], [], []
content_holder = {"text": 'plan({"dispatch": ' + PLAN_JSON + '})'}


def spy_builder(model, messages, **kw):
    built.append(kw)
    return {"model": "stub", "messages": messages}


def spy_create(client, kwargs, **kw):
    created.append(kwargs)
    created_kw.append(kw)
    msg = SimpleNamespace(content=content_holder["text"], tool_calls=None)
    return SimpleNamespace(choices=[SimpleNamespace(message=msg)])


orch._build_completion_kwargs = spy_builder
orch._create_with_fallback = spy_create
try:
    d = orch._supervisor_call(StubModel(), [
        {"role": "system", "content": "s"}, {"role": "user", "content": "u"}],
        temperature=None)
finally:
    orch._build_completion_kwargs = real_builder
    orch._create_with_fallback = real_create
check("_supervisor_call 解析 plan 文本", (d or {}).get("action") == "plan", d)
check("规划请求强制关闭 thinking",
      bool(created_kw) and created_kw[0].get("force_disable_thinking") is True,
      created_kw[:1])
check("已删除从未使用的 SUPERVISOR_TOOLS 死代码",
      not hasattr(orch, "SUPERVISOR_TOOLS"),
      "tools" not in (created[0] if created else {}))

# 误判：文本里只是提到 finish，却被当成收尾
content_holder["text"] = "我认为现在还不应 finish，先继续派一个任务"
created.clear()
orch._build_completion_kwargs = spy_builder
orch._create_with_fallback = spy_create
try:
    d2 = orch._supervisor_call(StubModel(), [{"role": "user", "content": "u"}],
                               temperature=None)
finally:
    orch._build_completion_kwargs = real_builder
    orch._create_with_fallback = real_create
finding("提到 finish 字样即误判收尾",
        (d2 or {}).get("action") == "finish", d2)

# 三次都返回乱码 → 把乱码当最终汇总
content_holder["text"] = "（模型输出了一段无法解析的推理碎片）"
orch._build_completion_kwargs = spy_builder
orch._create_with_fallback = spy_create
try:
    d3 = orch._supervisor_call(StubModel(), [{"role": "user", "content": "u"}],
                               temperature=None)
finally:
    orch._build_completion_kwargs = real_builder
    orch._create_with_fallback = real_create
finding("解析 3 次失败后把乱码文本当最终汇总",
        (d3 or {}).get("action") == "finish"
        and "无法解析" in str((d3 or {}).get("summary")), d3)


# ---------------------------------------------------------------- 主循环
_tmp = tempfile.mkdtemp(prefix="dsone_orch_test_")
try:
    _sec("2. 正常两波 + 依赖 + SSE 事件序列")
    seen = []
    log = []
    result, events, bb, _ = _run_case(
        _tmp, [_plan([("t1", []), ("t2", [])]),
               _plan([("t3", ["t1", "t2"])]), _finish()],
        _worker_stub(log), max_workers=2, request_id="happy", seen=seen)
    check("status=done / waves=3 / ok", result.get("status") == "done"
          and result.get("waves") == 3 and result.get("ok") is True, result)
    check("3 个任务全部 done", all(t["status"] == "done"
                                for t in result["tasks"]), result["tasks"])
    check("t3 worker 收到依赖列表", any(x["tid"] == "t3" and
          x["deps"] == ["t1", "t2"] for x in log), log)
    kinds = [e.get("type") for e in events]
    check("父流事件序列完整", kinds.count("orch_start") == 1
          and kinds.count("orch_wave") == 3 and kinds.count("orch_done") == 1,
          kinds)
    starts = [e for e in events if e.get("type") == "task_start"]
    dones = [e for e in events if e.get("type") == "task_done"]
    check("worker 事件 3 组且带 tid/task_index",
          len(starts) == 3 and len(dones) == 3
          and all(e.get("tid") and e.get("task_index") is not None
                  for e in starts + dones), (starts, dones))
    check("黑板落盘 status/summary", bb.get("status") == "done"
          and bb.get("summary") == "汇总完成", (bb.get("status"), bb.get("summary")))
    check("orch_done 带 events / bb_path",
          any(e.get("type") == "orch_done" and e.get("bb_path")
              and isinstance(e.get("events"), list) for e in events))
    check("tool_result 不塞 goal（纯展示数据不回喂模型）",
          "goal" not in result, result)
    _root = lambda p: os.path.join(  # noqa: E731
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), p)
    _fe = _read_app_js()
    with open(_root("app/workspace.py"), "r", encoding="utf-8") as f:
        _ws = f.read()
    _srv = server_code()
    check("前端回放不再以 res.goal 为唯一判定",
          "res.goal || res.status || res.summary || res.waves" in _fe)
    check("前端回放读取 orchestration 段",
          "trace.orchestration" in _fe and "orchAppendEventInto(panel" in _fe)
    check("agent-history 白名单含 orchestration",
          '"orchestration"' in _ws)
    check("orch_done 旁路落盘 orchestration",
          '"orchestration"' in _srv and '"orch_done"' in _srv)
    check("supervisor 决策以 assistant 回写（模板友好 + 前缀稳定）",
          len(seen) == 3
          and any(m.get("role") == "assistant" for ms in seen[1:]
                  for m in ms)
          and seen[1][:len(seen[0])] == seen[0],
          [len(ms) for ms in seen])
    check("SUPERVISOR_MAX_TOKENS 提到 ≥2048（长 dispatch 不被截断）",
          orch.SUPERVISOR_MAX_TOKENS >= 2048,
          orch.SUPERVISOR_MAX_TOKENS)

    _sec("3. 单波任务数超过 max_workers（deferred 队列自动续跑）")
    log2 = []
    r2, ev2, bb2, _ = _run_case(
        _tmp, [_plan([("p%d" % i, []) for i in range(5)]), _finish()],
        _worker_stub(log2), max_workers=2, request_id="cap")
    started2 = [e for e in ev2 if e.get("type") == "task_start"]
    check("5 个任务全部执行（不再永久 pending）", len(started2) == 5,
          [e.get("tid") for e in started2])
    check("黑板无 pending 残留",
          all(v.get("status") != "pending" for v in bb2["tasks"].values()),
          {k: v.get("status") for k, v in bb2["tasks"].items()})
    check("编排最终正常 done", r2.get("status") == "done", r2.get("status"))
    first_wave = next((e for e in ev2 if e.get("type") == "orch_wave"
                       and e.get("dispatch")), {})
    check("首波只并发 2 个", len(first_wave.get("running") or []) == 2,
          first_wave.get("running"))
    check("首波推 5 个任务、3 个标排队",
          len(first_wave.get("dispatch") or []) == 5
          and sum(bool(d.get("queued")) for d in first_wave["dispatch"]) == 3,
          first_wave.get("dispatch"))
    check("dispatch 带 instruction / depends_on（弹层详情用）",
          all("instruction" in d and "depends_on" in d
              for d in first_wave.get("dispatch") or []),
          first_wave.get("dispatch"))
    check("续跑波次带说明 note",
          any("下一波自动续跑" in str(e.get("note") or "")
              for e in ev2 if e.get("type") == "orch_wave"),
          [e.get("note") for e in ev2 if e.get("type") == "orch_wave"])
    check("orch_wave 仍把 5 个任务都推给前端",
          any(e.get("type") == "orch_wave" and len(e.get("dispatch") or []) == 5
              for e in ev2), [e for e in ev2 if e.get("type") == "orch_wave"])

    _sec("4. 同一波内的链式依赖（下一波自动接上）")
    log3 = []
    r3, ev3, bb3, _ = _run_case(
        _tmp, [_plan([("c1", []), ("c2", ["c1"])]), _finish()],
        _worker_stub(log3), max_workers=4, request_id="chain")
    check("c2 已登记到黑板（不再被静默丢弃）", "c2" in bb3["tasks"],
          list(bb3["tasks"]))
    check("c1 先跑、c2 后跑且都完成",
          [e.get("tid") for e in ev3 if e.get("type") == "task_start"]
          == ["c1", "c2"]
          and bb3["tasks"]["c2"]["status"] == "done",
          ([e.get("tid") for e in ev3 if e.get("type") == "task_start"],
           {k: v["status"] for k, v in bb3["tasks"].items()}))
    check("c2 的 depends_on 落盘", bb3["tasks"]["c2"]["depends_on"] == ["c1"],
          bb3["tasks"]["c2"].get("depends_on"))

    _sec("5. 波次耗尽 / 无可派任务")
    r4, ev4, bb4, _ = _run_case(
        _tmp, [_plan([("g1", ["ghost"])])], _worker_stub([]),
        max_waves=3, request_id="exhaust")
    check("波次耗尽返回 exhausted + 兜底汇总",
          r4.get("status") == "exhausted" and "编排结束" in r4.get("summary", ""),
          r4)
    check("每波都推 warn 与空 dispatch",
          sum(1 for e in ev4 if e.get("type") == "orch_wave") == 3
          and all(e.get("dispatch") == [] for e in ev4
                  if e.get("type") == "orch_wave"), ev4)

    _sec("6. 全局停止 / 单任务停止")
    stop = threading.Event()
    r5, ev5, bb5, _ = _run_case(
        _tmp, [_plan([("s1", [])]), _plan([("s2", [])])],
        _worker_stub([], set_global_stop=stop), max_waves=3,
        request_id="stop", stop_event=stop)
    check("全局 stop 后 status=aborted", r5.get("status") == "aborted", r5)
    check("黑板 status=aborted", bb5.get("status") == "aborted", bb5.get("status"))
    finding("aborted 时 bb summary 与最终汇总不同步",
            not bb5.get("summary"), "set_status('aborted') 不写 summary")

    # 真 _run_worker：检查传给 agent loop 的 stop_event 是否受全局 stop 控制
    captured = {}
    # orchestrator 模块顶部 `from .agent_loop import run_agent_loop` 持有自己的引用，
    # 必须 patch orch.run_agent_loop，patch al.run_agent_loop 不会生效。
    real_loop = orch.run_agent_loop

    def fake_loop(messages, **kw):
        captured["stop_event"] = kw.get("stop_event")
        captured["steering"] = kw.get("steering")
        captured["sub_messages"] = messages
        return "worker-ok"

    orch.run_agent_loop = fake_loop
    try:
        bb = orch.Blackboard(os.path.join(_tmp, "stop_probe.json"))
        ev_probe, sse_probe = _sse_collector()
        global_stop = threading.Event()
        task_stops = {}
        orch._run_worker(
            bb, {"id": "probe", "instruction": "指令", "depends_on": []}, 0,
            base_messages=[{"role": "system", "content": "S"},
                           {"role": "user", "content": "U"}],
            model=StubModel(), config={}, temperature=None, max_tokens=None,
            stop_event=global_stop, task_stops=task_stops, sse=sse_probe,
            bash_cfg=None, cwd=_tmp, skills_ctx=None, history_folder=None,
            sub_tools=[], request_id=None, goal="g", split_records=None)
        global_stop.set()
        composite = captured.get("stop_event")
        check("单任务取消：task_stops[0] 挂在复合停止信号里",
              composite is not None
              and task_stops.get(0) in getattr(composite, "events", []),
              (task_stops, getattr(composite, "events", None)))
        check("全局 /api/cancel 能立刻中断在跑的 worker",
              bool(composite and composite.is_set()),
              "复合信号持有全局 stop_event 引用，置位后 is_set() 立即为真")
        check("worker 上下文注入总目标 / 共享黑板说明",
              any("总目标" in str(m.get("content")) for m in captured["sub_messages"])
              and any("共享黑板" in str(m.get("content"))
                      for m in captured["sub_messages"]))
    finally:
        orch.run_agent_loop = real_loop
        wm.unregister("probe")

    _sec("7. 断点续跑（同 request_id 复用黑板）")
    # 先造一份带已完成任务的黑板
    bb_path = os.path.join(_tmp, "orchestration", "resume.json")
    seed = orch.Blackboard(bb_path)
    seed.upsert_task("old", title="old", instruction="已完成",
                     status="done", result="旧结果")
    seed.set_status("done", "旧汇总")
    log6 = []
    r6, ev6, bb6, _ = _run_case(
        _tmp, [_plan([("old", []), ("new", [])]), _finish()],
        _worker_stub(log6), request_id="resume")
    check("已 done 任务不重跑", all(x["tid"] != "old" for x in log6)
          and any(x["tid"] == "new" for x in log6), log6)
    check("旧任务结果保留", bb6["tasks"]["old"]["result"] == "旧结果")
    # 同一 request_id 再跑一轮且波次耗尽：磁盘 status 应回到 running/exhausted
    r6b, _, bb6b, _ = _run_case(
        _tmp, [_plan([("old", [])])], _worker_stub([]),
        max_waves=1, request_id="resume")
    finding("重跑未把黑板 status 从 done 重置为 running",
            r6b.get("status") == "exhausted"
            and bb6b.get("status") == "done",
            "返回 exhausted 但磁盘 status 仍 done；断点续跑时状态语义失真")

    _sec("8. 黑板并发")
    p = os.path.join(_tmp, "bb_concurrent.json")
    bb = orch.Blackboard(p)
    N = 30

    def writer(tag):
        for i in range(N):
            bb.write_kv(tag + "-" + str(i), "v")
            bb.append_kv("lines", tag + ":" + str(i))
            bb.event(tag, "tick", str(i))

    ths = [threading.Thread(target=writer, args=("w%d" % k,)) for k in range(4)]
    for t in ths: t.start()
    for t in ths: t.join()
    snap = bb.snapshot()
    check("单实例并发写不丢", len(snap["blackboard"]) == 4 * N + 1
          and len(snap["blackboard"]["lines"].splitlines()) == 4 * N
          and len(snap["events"]) == 4 * N * 3,  # write/append 各带一次 event + 显式 event
          (len(snap["blackboard"]), len(snap["events"])))
    # 两个实例指向同一文件（模拟跨进程 / 断点续跑的第二个进程）
    p2 = os.path.join(_tmp, "bb_cross.json")
    a, b = orch.Blackboard(p2), orch.Blackboard(p2)

    def cross(bbobj, tag):
        for i in range(N):
            bbobj.write_kv(tag + "-" + str(i), "v")

    t1 = threading.Thread(target=cross, args=(a, "a"))
    t2 = threading.Thread(target=cross, args=(b, "b"))
    t1.start(); t2.start(); t1.join(); t2.join()
    got = len(a.snapshot()["blackboard"])
    finding("黑板进程内锁不跨实例（跨进程并发写会丢）",
            got < 2 * N, "实得 %d/%d 个键；README 称跨进程可读，"
            "但写入需要文件锁或单写者" % (got, 2 * N))

    _sec("9. worker 真实 agent loop：依赖结果 / bb_write / 消息")
    # 用桩 LLM 驱动真实 run_agent_loop（与 test_worker_sender.py 同构）
    def chunk(content=None, tool_calls=None, finish=None):
        delta = SimpleNamespace(content=content, tool_calls=tool_calls,
                                reasoning_content=None)
        return SimpleNamespace(choices=[SimpleNamespace(
            delta=delta, finish_reason=finish)])

    def tcf(name, args):
        return SimpleNamespace(index=0, id="call_" + name,
                               function=SimpleNamespace(name=name,
                                                        arguments=json.dumps(
                                                            args, ensure_ascii=False)))

    captured_ctx, calls = {}, {"n": 0}
    lock = threading.Lock()

    def fake_create(client, kwargs, **_kw):
        blob = " ".join(str(m.get("content") or "")
                        for m in kwargs.get("messages", [])
                        if isinstance(m, dict) and m.get("role") == "user")
        with lock:
            if "T3_INSTR" in blob:
                captured_ctx["t3"] = kwargs.get("messages")
                return iter([chunk(content="T3RESULT", finish="stop")])
            if "T1_INSTR" in blob:
                calls["n"] += 1
                if calls["n"] <= 2 and "已写入黑板键" not in blob:
                    return iter([chunk(tool_calls=[tcf("bb_write", {
                        "key": "facts", "value": "FACT-42"})],
                        finish="tool_calls")])
                return iter([chunk(content="T1RESULT", finish="stop")])
            return iter([chunk(content="T2RESULT", finish="stop")])

    # 流式实现住在 agent_tools_exec，worker 的模型调用打桩指向实现模块
    from app import agent_tools_exec as _ate
    real_al_create = _ate._create_with_fallback
    _ate._create_with_fallback = fake_create
    log7 = []
    real_sup = orch._supervisor_call
    # 用新的指令文本让桩识别
    def patched_plan(items):
        d = _plan(items)
        for t in d["dispatch"]:
            t["instruction"] = {"w1": "T1_INSTR: 写黑板",
                                "w2": "T2_INSTR: 直接回答",
                                "w3": "T3_INSTR: 依赖汇总"}.get(t["id"], t["instruction"])
        return d
    orch._supervisor_call = _sup([patched_plan([("w1", []), ("w2", [])]),
                                  patched_plan([("w3", ["w1", "w2"])]),
                                  _finish("写黑板链路完成")])
    try:
        r7, ev7, bb7, _ = _run_case(
            _tmp, None, None, max_workers=2, request_id="bbwrite",
            sub_tools=[wm.BB_WRITE_TOOL_SCHEMA])
    finally:
        _ate._create_with_fallback = real_al_create
        orch._supervisor_call = real_sup
    check("bb_write 写入黑板数据", bb7["blackboard"].get("facts") == "FACT-42",
          bb7["blackboard"])
    check("w1/w2/w3 三个 worker 都完成",
          all(t["status"] == "done" for t in r7["tasks"]), r7["tasks"])
    check("orch_done 带 blackboard 键值",
          any(e.get("type") == "orch_done"
              and e.get("blackboard", {}).get("facts") == "FACT-42" for e in ev7))
    t3_ctx = json.dumps(captured_ctx.get("t3") or [], ensure_ascii=False)
    check("依赖任务结果注入 w3 上下文",
          "T1RESULT" in t3_ctx and "T2RESULT" in t3_ctx, t3_ctx[:400])
    check("黑板键值已注入后续 worker 上下文",
          "FACT-42" in t3_ctx, t3_ctx[:400])
    check("后续 worker 收到互发消息转达段",
          "worker 互发消息" in t3_ctx or "黑板文件" in t3_ctx, t3_ctx[:400])
except Exception as e:  # noqa: BLE001
    print("  FAIL  测试脚本自身异常：" + repr(e))
    FAILED.append("测试脚本自身异常")
finally:
    shutil.rmtree(_tmp, ignore_errors=True)

# ---------------------------------------------------------------- 10. 通信增强
_sec("10. worker 通信增强：延迟投递 / 转达 / 未送达 / 引导落盘")
_tmp10 = tempfile.mkdtemp(prefix="dsone_orch_msg_")
try:
    bb10 = orch.Blackboard(os.path.join(_tmp10, "bb.json"))
    wm.bind("wA", None, bb10)

    # (a) 目标未启动：不再报错，排队到黑板 pending_msgs
    res_q = wm.handle_send("wLater", "跨波关键信息", sender_tid="wA", bb=bb10)
    check("未启动目标不报错，改延迟投递",
          res_q.get("ok") is True and res_q.get("delivery") == "queued", res_q)
    snap10 = bb10.snapshot()
    q10 = (snap10.get("pending_msgs") or {}).get("wLater") or []
    check("消息排进黑板 pending_msgs",
          len(q10) == 1 and q10[0]["content"] == "跨波关键信息", q10)
    check("延迟投递也留 worker-msg 事件",
          any(e.get("kind") == "worker-msg" for e in snap10["events"]))
    check("agent-communications 键同步写入",
          "跨波关键信息" in str(snap10["blackboard"].get("agent-communications") or ""))

    # (b) 目标任务启动：取走并清空，避免重复注入
    got10 = bb10.take_msgs("wLater")
    check("目标任务启动可取走",
          len(got10) == 1 and got10[0]["from"] == "wA", got10)
    check("取走后队列清空",
          not (bb10.snapshot().get("pending_msgs") or {}).get("wLater"))

    # (c) 同波在跑：直投邮箱，回执 delivery=mailbox
    box_a = steer_mod.SteeringMailbox("worker:wA")
    box_b = steer_mod.SteeringMailbox("worker:wB")
    wm.register("wA", box_a, bb10)
    wm.register("wB", box_b, bb10)
    res_m = wm.handle_send("wB", "同波信息", sender_tid="wA", bb=bb10)
    check("同波在跑走直投邮箱", res_m.get("delivery") == "mailbox", res_m)
    check("目标邮箱确实收到", box_b.has_pending())

    # (d) 对方已收尾：未消费消息标记未送达
    left10 = box_b.take_unconsumed()
    check("收尾能取到未消费消息", len(left10) == 1, left10)
    check("take_unconsumed 不记入 applied", not box_b.applied, box_b.applied)
    bb10.mark_undelivered("wB", left10)
    snap10b = bb10.snapshot()
    check("未送达写回黑板",
          "[未送达]" in str(snap10b["blackboard"].get("agent-communications") or ""))
    check("未送达推 SSE 事件",
          any(e.get("kind") == "worker-msg-undelivered"
              for e in snap10b["events"]))

    # (e) 编排收尾：始终没被取走的残留统一清算
    bb10.queue_msg("wNever", "wA", "永远没启动")
    n10 = bb10.flush_pending()
    check("flush_pending 返回残留条数", n10 == 1, n10)
    snap10c = bb10.snapshot()
    comm10 = str(snap10c["blackboard"].get("agent-communications") or "")
    check("残留消息标未送达", "永远没启动" in comm10 and "[未送达]" in comm10,
          comm10[-300:])
    check("pending 队列已清空", not snap10c.get("pending_msgs"))
    wm.unregister("wA"); wm.unregister("wB"); wm.unbind()

    # (f) _run_worker：黑板转达 + 引导消息按轮落盘到 agent-history
    tmp_f = tempfile.mkdtemp(prefix="dsone_orch_steer_")
    try:
        bb_f = orch.Blackboard(os.path.join(tmp_f, "bb.json"))
        bb_f.write_kv("facts", "BOARD-77")
        bb_f.append_kv("agent-communications", "[worker-x → y] 历史消息", agent="x")
        bb_f.queue_msg("tgt", "prev", "延迟消息-88")
        seen_ctx, captured_sse = {}, []
        real_loop = orch.run_agent_loop

        def fake_loop(messages, **kw):
            seen_ctx["messages"] = [dict(m) for m in messages]
            # 模拟另一个 worker 在本轮执行期间发来消息（目标此刻已 register）
            wm.handle_send("tgt", "MSG-99", sender_tid="src", bb=bb_f)
            mb = kw.get("steering")
            msg = mb.drain() if mb else None
            if msg:
                al.apply_steering(messages, msg, kw.get("trace_out"),
                                  kw.get("sse"), 2)
            return "worker-final"

        orch.run_agent_loop = fake_loop
        try:
            orch._run_worker(
                bb_f,
                {"id": "tgt", "title": "tgt", "instruction": "做点事",
                 "depends_on": []}, 0,
                base_messages=[{"role": "system", "content": "系统"},
                               {"role": "user", "content": "入口"}],
                model=StubModel(), config={}, temperature=None, max_tokens=None,
                stop_event=threading.Event(), task_stops={},
                sse=lambda o: captured_sse.append(dict(o)), bash_cfg=None,
                cwd=tmp_f, skills_ctx=None, history_folder=tmp_f,
                sub_tools=[], request_id="steer-case", goal="G",
                split_records=[])
        finally:
            orch.run_agent_loop = real_loop
        ctx_blob = json.dumps(seen_ctx.get("messages") or [], ensure_ascii=False)
        check("bb_write 键值注入 worker 入口上下文", "BOARD-77" in ctx_blob,
              ctx_blob[:400])
        check("互发消息历史注入 worker 入口上下文", "历史消息" in ctx_blob,
              ctx_blob[:400])
        check("延迟消息注入 worker 入口上下文", "延迟消息-88" in ctx_blob,
              ctx_blob[:400])
        hist_path = os.path.join(tmp_f, "agent-history.json")
        hist = json.load(open(hist_path, "r", encoding="utf-8"))
        rounds_all = [r for v in (hist.get("by_message") or {}).values()
                      for r in (v.get("rounds") or [])]
        wms = [m for r in rounds_all for m in (r.get("worker_msgs") or [])]
        check("引导消息落盘到 worker agent-history",
              any("MSG-99" in str(m.get("content") or "") for m in wms),
              rounds_all)
        check("落盘消息带稳定 :steer: id",
              any(":steer:" in str(m.get("id") or "") for m in wms), wms)
        check("steering_applied 仍走 SSE 旁路",
              any(e.get("type") == "steering_applied" for e in captured_sse))
    finally:
        shutil.rmtree(tmp_f, ignore_errors=True)
finally:
    shutil.rmtree(_tmp10, ignore_errors=True)

# ---------------------------------------------------------------- 收尾判定
_sec("11. max_waves 用尽后的 done 判定与父模型收尾约束")
_tmp11 = tempfile.mkdtemp(prefix="dsone_orch_judge_")
try:
    # 决策列表末尾是 plan：收尾判定再取一次仍是 plan，维持 exhausted。
    seen11 = []
    r11, ev11, bb11, _ = _run_case(
        _tmp11, [_plan([("a", [])]), _plan([("b", ["a"])])],
        _worker_stub([]), max_waves=2, max_workers=1,
        request_id="nojudge", seen=seen11)
    check("波次用尽会补一次 supervisor 收尾判定", len(seen11) == 3,
          len(seen11))
    check("收尾判定返回 plan 时维持 exhausted",
          r11["status"] == "exhausted", r11["status"])
    check("note 显式禁止父模型用 run_bash 重做",
          "run_bash" in r11["note"] and "run_code" in r11["note"], r11["note"])

    # 收尾判定返回 finish：编排正常 done，黑板与 SSE 同步。
    calls11 = [0]

    def judge_sup(model, messages, *, temperature=None, max_tokens=None):
        calls11[0] += 1
        if calls11[0] == 1:
            return _plan([("a", [])])
        if calls11[0] == 2:
            return _plan([("b", ["a"])])
        return _finish("收尾判定：三语言报告已生成")

    real_sup11 = orch._supervisor_call
    orch._supervisor_call = judge_sup
    try:
        r12, ev12, bb12, _ = _run_case(
            _tmp11, None, _worker_stub([]), max_waves=2, max_workers=1,
            request_id="judge")
    finally:
        orch._supervisor_call = real_sup11
    check("收尾判定 finish 后 status=done", r12["status"] == "done",
          r12["status"])
    check("黑板 status 与返回值同步 done", bb12["status"] == "done",
          bb12["status"])
    check("summary 采用收尾判定的汇总",
          "收尾判定" in str(r12.get("summary") or ""), r12.get("summary"))
    check("收尾 orch_wave 标 finish",
          any(e.get("type") == "orch_wave" and e.get("action") == "finish"
              and "收尾判定" in str(e.get("note") or "") for e in ev12),
          [e for e in ev12 if e.get("type") == "orch_wave"])
    check("共 3 次 supervisor 调用", calls11[0] == 3, calls11[0])

    # 有失败任务时不浪费收尾调用，如实维持 exhausted。
    seen13 = []
    r13, _, _, _ = _run_case(
        _tmp11, [_plan([("a", [])]), _plan([("b", ["a"])])],
        _worker_stub([], fail_ids=("a",)), max_waves=2, max_workers=1,
        request_id="failjudge", seen=seen13)
    check("有失败任务时不补收尾判定", len(seen13) == 2, len(seen13))
    check("失败任务维持 exhausted", r13["status"] == "exhausted",
          r13["status"])
finally:
    shutil.rmtree(_tmp11, ignore_errors=True)

# ---------------------------------------------------------------- worker SSE 归属
_sec("12. worker SSE 事件归属（task_index / 过滤 / 分栏落盘）")
_tmp12 = tempfile.mkdtemp(prefix="dsone_orch_sse_")
try:
    bb12 = orch.Blackboard(os.path.join(_tmp12, "bb.json"),
                           on_event=lambda a, k, d: None)
    captured12 = []
    real_loop12 = orch.run_agent_loop

    def fake_loop12(messages, **kw):
        s = kw.get("sse") or (lambda o: None)
        s({"type": "delta", "content": "worker正文", "round": 1})
        s({"type": "reasoning", "content": "worker思考", "round": 1})
        s({"type": "tool_call", "call_id": "c12", "name": "run_bash",
           "arguments": {"command": "echo 12"}, "command": "echo 12",
           "arguments_raw": '{"command":"echo 12"}', "round": 1})
        s({"type": "tool_result", "call_id": "c12", "name": "run_bash",
           "result": json.dumps({"ok": True, "exit_code": 0,
                                 "stdout": "12", "stderr": "",
                                 "truncated": False}),
           "ok": True, "duration_ms": 5, "round": 1})
        s({"type": "llm_log", "entry": {"kind": "llm_call"}, "round": 1})
        s({"type": "steering_applied", "id": "worker:sse-w1:steer:1",
           "content": "【来自 worker-a 的消息】X", "round": 2})
        s({"type": "usage", "usage": {}, "round": 1})
        s({"type": "agent_end", "reason": "completed", "round": 1})
        return "worker-final-12"

    orch.run_agent_loop = fake_loop12
    try:
        orch._run_worker(
            bb12,
            {"id": "sse-w1", "title": "sse", "instruction": "做点事",
             "depends_on": []}, 7,
            base_messages=[{"role": "system", "content": "系统"},
                           {"role": "user", "content": "入口"}],
            model=StubModel(), config={}, temperature=None, max_tokens=None,
            stop_event=threading.Event(), task_stops={},
            sse=lambda o: captured12.append(dict(o)), bash_cfg=None,
            cwd=_tmp12, skills_ctx=None, history_folder=_tmp12,
            sub_tools=[], request_id="sse-case", goal="G", split_records=[])
    finally:
        orch.run_agent_loop = real_loop12
        wm.unregister("sse-w1")

    types12 = [e.get("type") for e in captured12]
    check("worker 的 delta/reasoning/tool 事件都带 task_index",
          all(e.get("task_index") == 7 for e in captured12
              if e.get("type") in ("delta", "reasoning", "tool_call",
                                   "tool_result", "llm_log")),
          [(e.get("type"), e.get("task_index")) for e in captured12])
    check("worker 的 usage / agent_end 不外抛",
          "usage" not in types12 and "agent_end" not in types12, types12)
    check("worker steering_applied 也带 task_index（不再串到父流）",
          any(e.get("type") == "steering_applied"
              and e.get("task_index") == 7 for e in captured12),
          [(e.get("type"), e.get("task_index")) for e in captured12])
    check("llm_log.entry 带 task_index",
          any(e.get("type") == "llm_log"
              and (e.get("entry") or {}).get("task_index") == 7
              for e in captured12), captured12)
    check("task_start 保持原 task_index",
          all(e.get("task_index") == 7 for e in captured12
              if e.get("type") == "task_start"), captured12)

    hist12 = json.load(open(os.path.join(_tmp12, "agent-history.json"),
                            "r", encoding="utf-8"))
    entries12 = list((hist12.get("by_message") or {}).values())
    tools12 = [t for h in entries12 for t in (h.get("tools") or [])]
    check("worker 工具痕迹按自己的消息 id 落盘",
          any(t.get("call_id") == "c12" and t.get("stdout") == "12"
              for t in tools12), tools12)
    check("worker 思考痕迹非空（reasoning.content）",
          any("worker思考" in str(r.get("reasoning") or "")
              for h in entries12 for r in (h.get("rounds") or [])), entries12)
    check("worker end_reason 落盘",
          any(h.get("end_reason") == "completed" for h in entries12), entries12)
finally:
    shutil.rmtree(_tmp12, ignore_errors=True)

# ------------------------------------------------- 半成品 / 解析失败 / 跨进程锁
_sec("13. 半成品不谎报完成、解析失败不收尾、黑板跨进程锁")
_tmp13 = tempfile.mkdtemp(prefix="dsone_orch_final_")
try:
    PH = orch.UNFINISHED_ANSWER_PLACEHOLDER
    check("空输出判半成品", orch._worker_unfinished("", {}))
    check("占位本身判半成品", orch._worker_unfinished(PH, {}))
    check("文本工具标记判半成品",
          orch._worker_unfinished("说明文字 <tool_call>{\"name\":\"bash\"}", {}))
    check("result_meta.unfinished 生效",
          orch._worker_unfinished("看似正常", {"unfinished": True}))
    check("正常结论不误判", not orch._worker_unfinished(
        "报告已写入 report.md，包含三段对比。", {}))

    # 真 _run_worker：半成品必须标 unfinished，并让 task_done 带真实状态
    real_loop13 = orch.run_agent_loop

    def fake_unfinished(messages, **kw):
        meta = kw.get("result_meta")
        if isinstance(meta, dict):
            meta["unfinished"] = True
        return PH

    orch.run_agent_loop = fake_unfinished
    try:
        bb13 = orch.Blackboard(os.path.join(_tmp13, "bb.json"))
        ev13, sse13 = _sse_collector()
        orch._run_worker(
            bb13, {"id": "u1", "instruction": "写报告", "depends_on": []}, 0,
            base_messages=[{"role": "system", "content": "S"},
                           {"role": "user", "content": "U"}],
            model=StubModel(), config={}, temperature=None, max_tokens=None,
            stop_event=threading.Event(), task_stops={}, sse=sse13,
            bash_cfg=None, cwd=_tmp13, skills_ctx=None, history_folder=None,
            sub_tools=[], request_id=None, goal="g", split_records=None)
        check("半成品任务标 unfinished（不再冒充 done）",
              bb13.snapshot()["tasks"]["u1"]["status"] == "unfinished",
              bb13.snapshot()["tasks"]["u1"])
        done13 = [e for e in ev13 if e.get("type") == "task_done"]
        check("task_done 带 status=unfinished",
              bool(done13) and done13[0].get("status") == "unfinished",
              done13[:1])
    finally:
        orch.run_agent_loop = real_loop13
        wm.unregister("u1")

    def unfinished_stub(bb, task, task_index, **kw):
        tid = task["id"]
        bb.upsert_task(tid, status="unfinished", error="输出未形成结论")
        bb.event("worker:" + tid, "unfinished", "未形成结论")
        kw["sse"]({"type": "task_start", "index": task_index,
                   "task_index": task_index, "tid": tid})
        kw["sse"]({"type": "task_done", "index": task_index,
                   "task_index": task_index, "tid": tid,
                   "status": "unfinished", "content": ""})
        return ""

    r13, ev13b, bb13b, _ = _run_case(
        _tmp13, [_plan([("u2", [])]), _finish("报告已全部完成")],
        unfinished_stub, max_waves=3, request_id="unfinished")
    check("有半成品任务时 status 不是 done", r13["status"] == "exhausted",
          r13["status"])
    check("summary 如实列出未完成任务",
          "未完成/异常的子任务" in r13["summary"] and "u2" in r13["summary"],
          r13["summary"])
    check("note 明令不要声称全部完成",
          "不要声称任务全部完成" in r13["note"], r13["note"])
    check("supervisor 提前 finish 被拦截",
          any("忽略本轮提前 finish" in str(e.get("detail") or "")
              for e in ev13b if e.get("type") == "orch_event"),
          [e.get("detail") for e in ev13b if e.get("type") == "orch_event"][-5:])

    # 含 "finish" 字样的乱码必须报 parse_failed，不能当最终汇总
    real_create13 = orch._create_with_fallback
    real_builder13 = orch._build_completion_kwargs

    def fake_builder13(model, messages, **kw):
        return {"model": "stub", "messages": messages}

    def fake_create13(client, kwargs, **kw):
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
            content="抱歉我还没 finish 好，先解释一下我的计划……",
            tool_calls=None))])

    orch._create_with_fallback = fake_create13
    orch._build_completion_kwargs = fake_builder13
    try:
        d13 = orch._supervisor_call(
            StubModel(), [{"role": "user", "content": "u"}], temperature=None)
    finally:
        orch._create_with_fallback = real_create13
        orch._build_completion_kwargs = real_builder13
    check("含 finish 字样的乱码不再误判收尾",
          bool(d13) and d13.get("action") == "parse_failed", d13)
    r14, ev14, _, _ = _run_case(
        _tmp13, [{"action": "parse_failed", "raw": "乱码"}],
        _worker_stub([]), max_waves=2, request_id="parsefail")
    check("解析失败不谎报 done", r14["status"] == "exhausted",
          r14["status"])
    check("解析失败原因进事件流",
          any("无法解析" in str(e.get("detail") or "")
              for e in ev14 if e.get("type") == "orch_event"), True)

    # 两个独立 Python 进程并发写同一黑板（Windows spawn，真跨进程）
    import subprocess
    _ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    child = os.path.join(_tmp13, "_bbchild.py")
    with open(child, "w", encoding="utf-8") as f:
        f.write(
            "import sys\n"
            "sys.path.insert(0, sys.argv[4])\n"
            "from app.orchestrator import Blackboard\n"
            "bb = Blackboard(sys.argv[1])\n"
            "for i in range(int(sys.argv[2])):\n"
            "    bb.append_kv('cross-proc', sys.argv[3] + '-' + str(i))\n")
    bb_path13 = os.path.join(_tmp13, "cross.json")
    seed13 = orch.Blackboard(bb_path13)
    N13 = 20
    procs = [subprocess.Popen(
        [sys.executable, child, bb_path13, str(N13), "p%d" % i, _ROOT],
        cwd=_ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        for i in range(2)]
    rc13 = []
    for p in procs:
        try:
            _, err = p.communicate(timeout=90)
        except subprocess.TimeoutExpired:
            p.kill()
            _, err = p.communicate()
        rc13.append((p.returncode, str(err)[:1500]))
    for _rc, _err in rc13:
        if _rc != 0:
            print("    CHILD STDERR: " + _err, flush=True)
    check("两个子进程都正常退出", all(rc == 0 for rc, _ in rc13), rc13)
    snap13 = seed13.snapshot()
    lines13 = str(snap13.get("blackboard", {}).get("cross-proc") or "").splitlines()
    check("跨进程并发写不丢键值", len(lines13) == 2 * N13, len(lines13))
    check("跨进程事件数同步",
          sum(1 for e in snap13["events"]
              if e.get("kind") == "blackboard_append") == 2 * N13,
          len(snap13["events"]))
finally:
    shutil.rmtree(_tmp13, ignore_errors=True)

# ------------------------------------------- worker 互通信全链路（确定性）
_sec("14. 同波直投 → 目标轮边界注入 → 黑板留痕 → 落盘回放")
_tmp14 = tempfile.mkdtemp(prefix="dsone_orch_comms_")
try:
    barrier14 = threading.Barrier(2)
    sent14 = threading.Event()
    seen14 = {}
    real_loop14 = orch.run_agent_loop

    def fake_loop14(messages, **kw):
        tid = str(kw.get("worker_sender") or "")
        work = list(messages)
        barrier14.wait(timeout=10)   # 两个 worker 都注册完邮箱才发
        before = list(work)
        if tid == "alpha":
            # 模拟 send_message 工具执行体（真实 worker 走 _execute_tool）
            seen14["ack"] = wm.handle_send("beta", "TOKEN-42",
                                           sender_tid="alpha")
            sent14.set()
        else:
            sent14.wait(timeout=5)
            injected = kw.get("steering").drain()
            seen14["injected"] = injected
            if injected:
                al.apply_steering(work, injected, kw.get("trace_out"),
                                  kw.get("sse"), 2, merge_tail_user=False)
            seen14["tail"] = work[-1] if work else None
            seen14["prefix_intact"] = work[:-1] == before
            seen14["grew"] = len(work) == len(before) + 1
        return "结果-" + tid

    orch.run_agent_loop = fake_loop14
    try:
        r14c, ev14c, bb14c, _ = _run_case(
            _tmp14, [_plan([("alpha", []), ("beta", [])]), _finish("通信完成")],
            None, max_workers=2, request_id="comms",
            sub_tools=[wm.TOOL_SCHEMA, wm.BB_WRITE_TOOL_SCHEMA])
    finally:
        orch.run_agent_loop = real_loop14
        wm.unregister("alpha")
        wm.unregister("beta")

    check("同波直投回执 delivery=mailbox",
          (seen14.get("ack") or {}).get("delivery") == "mailbox",
          seen14.get("ack"))
    check("目标邮箱 drain 到消息",
          "TOKEN-42" in str((seen14.get("injected") or {}).get("content") or ""),
          seen14.get("injected"))
    tail14 = seen14.get("tail") or {}
    check("消息以【来自 worker-alpha 的消息】出现在目标模型上下文末尾",
          tail14.get("role") == "user"
          and "【来自 worker-alpha 的消息】TOKEN-42"
          in str(tail14.get("content") or ""), tail14)
    check("注入只在末尾追加一条、历史前缀逐位不动（KV 安全）",
          seen14.get("prefix_intact") is True and seen14.get("grew") is True,
          (seen14.get("prefix_intact"), seen14.get("grew")))
    check("steering_applied 带 task_index（不串到父流）",
          any(e.get("type") == "steering_applied"
              and e.get("task_index") is not None for e in ev14c),
          [e for e in ev14c if e.get("type") == "steering_applied"])
    comm14 = str((bb14c.get("blackboard") or {}).get("agent-communications") or "")
    check("黑板 agent-communications 留痕 A → B",
          "[worker-alpha → beta] TOKEN-42" in comm14, comm14)
    check("黑板 events 推 worker-msg（前端 A→B 气泡源）",
          any(e.get("kind") == "worker-msg" for e in bb14c.get("events", [])),
          [e.get("kind") for e in bb14c.get("events", [])])
    check("编排正常收尾 done", r14c.get("status") == "done", r14c.get("status"))
    hist14_p = os.path.join(_tmp14, "agent-history.json")
    if os.path.isfile(hist14_p):
        hist14 = json.load(open(hist14_p, "r", encoding="utf-8"))
        msgs14 = [m for h in (hist14.get("by_message") or {}).values()
                  for r in (h.get("rounds") or [])
                  for m in (r.get("worker_msgs") or [])]
        check("引导消息按轮落盘到目标 worker 的 agent-history",
              any("TOKEN-42" in str(m.get("content") or "") for m in msgs14),
              msgs14)
    else:
        check("agent-history.json 存在", False, hist14_p)
finally:
    shutil.rmtree(_tmp14, ignore_errors=True)

print("\n" + "=" * 60)
print("回归：%s" % ("ALL PASSED" if not FAILED else "FAILED %d 项：%s" % (len(FAILED), FAILED)))
print("待优化发现：%d 项" % len(FINDINGS))
for i, f in enumerate(FINDINGS, 1):
    print("  %2d. %s" % (i, f))
sys.exit(1 if FAILED else 0)
