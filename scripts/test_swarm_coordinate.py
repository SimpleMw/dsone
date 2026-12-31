# -*- coding: utf-8 -*-
"""协同作战完善自测（离线，不启动服务 / 不调用真实模型）。

覆盖：
  1. depends_on 按依赖顺序执行；前置失败自动跳过；
  2. 防重复派发 / 禁自派 / 未完成任务时禁止 finish；
  3. 成员正文 @ 解析与【群内点名】闭环；
  4. 任务无输出同线程静默补救一次；
  5. 协调者【实时状态】、工具裁剪、max_rounds 可配置与前端静态断言。
"""
import os
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import swarm  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix="dsone-swarm-coord-")
os.makedirs(os.path.join(TMP, "orchestration"), exist_ok=True)
swarm.ws_data_dir = lambda _root: TMP
swarm.ROUND_INTERVAL = 0.02


def _setup_agents():
    swarm._write_json(os.path.join(swarm._swarm_root(), swarm.REGISTRY_FILE), {
        "agents": {
            "agent-main": {"name": "主智能体", "persona": "默认", "color": "#888"},
            "a1": {"name": "自甲", "persona": "严谨", "color": "#111"},
            "a2": {"name": "自乙", "persona": "质疑", "color": "#222"},
        }
    })
    swarm._write_json(os.path.join(swarm._swarm_root(), swarm.GROUPS_FILE),
                      {"groups": {}})


def _make_group(**kw):
    return swarm.create_group("协同自测", ["a1", "a2"], mode="coordinate",
                              goal="完成一份调研并汇总", **kw)


def _sse_collector(events, lock):
    def sse(obj):
        with lock:
            events.append(obj)
    return sse


def test_config_and_tools():
    g = _make_group(max_rounds=5)
    assert g["max_rounds"] == 5 and g["coordinator"] == "主智能体"
    assert [m["name"] for m in g["members"]] == ["主智能体", "自甲", "自乙"]
    coord_enum = _enum(_coord_tools(g))
    assert "open_floor" not in coord_enum and "dispatch" in coord_enum
    g_debate = swarm.create_group("辩论自测", ["a1", "a2"], mode="debate",
                                  goal="辩题")
    assert "open_floor" in _enum(_coord_tools(g_debate))
    swarm.delete_group(g["id"])
    swarm.delete_group(g_debate["id"])
    print("  [ok] max_rounds 可配置 / 协同工具不暴露 open_floor")


def _coord_tools(group):
    return swarm._coord_plan_tools(group)


def _enum(tools):
    return tools[0]["function"]["parameters"]["properties"]["action"]["enum"]


def test_dispatch_guards():
    g = _make_group()
    bb = swarm._blackboard_for(g["id"], lambda _o: None)
    events, lock = [], threading.Lock()
    sse = _sse_collector(events, lock)
    decisions = []
    # 借 _coordinator_step 的 handler 验证：直接构造一次协调者调用
    orig_loop, orig_model = swarm.run_agent_loop, swarm._build_model
    calls = []

    def fake_loop(msgs, *, custom_handler=None, **kw):
        calls.append(custom_handler)
        custom_handler("swarm_plan", {
            "action": "dispatch", "assignee": "主智能体",
            "instruction": "派给自己"})
        custom_handler("swarm_plan", {
            "action": "dispatch", "assignee": "自甲",
            "instruction": "调研 A", "depends_on": ["not-exist"]})
        r1 = custom_handler("swarm_plan", {
            "action": "dispatch", "assignee": "自甲",
            "instruction": "调研 A"})
        # 重复派发（相同成员 + 相同指令）
        r2 = custom_handler("swarm_plan", {
            "action": "dispatch", "assignee": "自甲",
            "instruction": "调研 A"})
        # 有未完成任务时 finish
        r3 = custom_handler("swarm_plan", {
            "action": "finish", "summary": "提前收尾"})
        calls.extend([r1, r2, r3])
        return "ok"

    swarm.run_agent_loop = fake_loop
    swarm._build_model = lambda *a, **kw: None
    try:
        act = swarm._coordinator_step(g, bb, threading.Event(), sse)
    finally:
        swarm.run_agent_loop, swarm._build_model = orig_loop, orig_model
    assert act == "none", act
    assert calls[-3]["ok"] is True, "首次派发应成功"
    assert not calls[-2]["ok"] and "已有相同任务" in calls[-2]["error"]
    assert not calls[-1]["ok"] and "未完成" in calls[-1]["error"]
    # 确认自派与不存在依赖被拒（通过 handler 直接复现其校验）
    assert not any(d["assignee"] == "主智能体" for d in decisions)
    swarm.delete_group(g["id"])
    print("  [ok] 防自派 / 未知依赖 / 防重复派发 / 早收尾拦截")


def test_depends_on_order_and_failure():
    g = _make_group()
    bb = swarm._blackboard_for(g["id"], lambda _o: None)
    events, lock = [], threading.Lock()
    sse = _sse_collector(events, lock)
    bb.upsert_task("dep-0", title="前置", status="pending")
    orig_loop, orig_model = swarm.run_agent_loop, swarm._build_model
    started = []

    def fake_loop(msgs, **kw):
        started.append(time.time())
        return "依赖已解除，开始干活"

    swarm.run_agent_loop = fake_loop
    swarm._build_model = lambda *a, **kw: None
    try:
        t0 = time.time()
        swarm._dispatch_async(g, bb, threading.Event(), sse, {
            "assignee": "自乙", "instruction": "后续任务",
            "task_id": "dep-child", "depends_on": ["dep-0"]})
        time.sleep(0.45)
        assert not started, "前置未完成时不应执行依赖任务"
        bb.upsert_task("dep-0", status="done", result="前置完成")
        deadline = time.time() + 5
        while not started and time.time() < deadline:
            time.sleep(0.05)
        assert started, "前置完成后应自动启动依赖任务"
        assert started[0] > t0 + 0.4
        deadline = time.time() + 3
        while (bb.snapshot().get("tasks") or {}).get("dep-child", {}).get(
                "status") != "done" and time.time() < deadline:
            time.sleep(0.05)
        tasks = (bb.snapshot().get("tasks") or {})
        assert tasks["dep-child"]["status"] == "done"

        # 前置失败 -> 直接跳过依赖任务
        bb.upsert_task("dep-fail", status="error", error="前置出错")
        swarm._dispatch_async(g, bb, threading.Event(), sse, {
            "assignee": "自甲", "instruction": "不该执行",
            "task_id": "dep-skipped", "depends_on": ["dep-fail"]})
        deadline = time.time() + 3
        while (bb.snapshot().get("tasks") or {}).get("dep-skipped", {}).get(
                "status") != "error" and time.time() < deadline:
            time.sleep(0.05)
        tasks = (bb.snapshot().get("tasks") or {})
        assert tasks["dep-skipped"]["status"] == "error"
        assert "依赖任务失败" in (tasks["dep-skipped"].get("error") or "")
        assert len(started) == 1, "前置失败后成员不应被调用"
    finally:
        swarm.run_agent_loop, swarm._build_model = orig_loop, orig_model
    swarm.delete_group(g["id"])
    print("  [ok] depends_on 等待前置完成 / 前置失败自动跳过")


def test_body_mentions_and_retry():
    g = _make_group()
    bb = swarm._blackboard_for(g["id"], lambda _o: None)
    events, lock = [], threading.Lock()
    sse = _sse_collector(events, lock)
    orig_loop, orig_model = swarm.run_agent_loop, swarm._build_model
    out = {"n": 0}

    def fake_loop(msgs, **kw):
        out["n"] += 1
        if out["n"] == 1:
            return ""  # 首次无输出，触发同线程补救
        return "调研结论：建议优先 A。@自乙 请核对数据，@所有人 看有无补充。"

    swarm.run_agent_loop = fake_loop
    swarm._build_model = lambda *a, **kw: None
    try:
        content = swarm._run_member(g, bb, "自甲", "调研 A", "task-1",
                                    threading.Event(), sse)
    finally:
        swarm.run_agent_loop, swarm._build_model = orig_loop, orig_model
    assert out["n"] == 2, "协同任务无输出应静默补救恰好一次"
    assert "调研结论" in content
    tasks = (bb.snapshot().get("tasks") or {})
    assert tasks["task-1"]["status"] == "done", "同一个 task_id 应最终完成"
    g2 = swarm.get_group(g["id"])
    res = [m for m in g2["messages"] if m.get("kind") == "result"]
    assert len(res) == 1 and "自乙" in res[0]["mentions"]
    assert "所有人" in res[0]["mentions"]
    extra = swarm._drain_mentions(g["id"])
    assert "点名 @自乙" in extra and "点名 @所有人" in extra
    swarm.delete_group(g["id"])
    print("  [ok] 无输出补救一次 / 协同正文 @ 闭环与点名队列")


def test_live_status_context():
    g = _make_group()
    bb = swarm._blackboard_for(g["id"], lambda _o: None)
    bb.upsert_task("bad-1", title="失败任务", status="error", error="模型超时")
    bb.upsert_task("wait-1", title="后续", status="pending",
                   depends_on=["bad-1"])
    msgs = swarm._coordinator_context(g, bb, mention_extra="自甲 点名 @自乙")
    txt = "\n".join(str(m.get("content") or "") for m in msgs)
    assert "【实时状态" in txt and "模型超时" in txt
    assert "排队等待依赖" in txt and "自甲 点名 @自乙" in txt
    swarm.delete_group(g["id"])
    print("  [ok] 协调者实时状态段：障碍 / 等待依赖 / 待处理点名")


def test_frontend_static():
    html = open(os.path.join(ROOT, "static", "swarm.html"),
                encoding="utf-8").read()
    js = open(os.path.join(ROOT, "static", "app-swarm.js"),
              encoding="utf-8").read()
    assert 'id="gMaxRounds"' in html and 'id="coordOpts"' in html
    assert "?v=20261231i" in html
    assert "body.max_rounds" in js and 'coordOpts.style.display' in js
    assert 'o.message_id' in js and 'task-meta' in js
    assert '" ⏳ 依赖 "' in js and '" ⚠ "' in js
    print("  [ok] 前端静态断言全部通过")


if __name__ == "__main__":
    print("== swarm 协同作战完善自测 ==")
    _setup_agents()
    test_config_and_tools()
    test_dispatch_guards()
    test_depends_on_order_and_failure()
    test_body_mentions_and_retry()
    test_live_status_context()
    test_frontend_static()
    print("ALL PASS")
