# -*- coding: utf-8 -*-
"""自由讨论模式自测（离线，不启动服务 / 不调用真实模型）。

覆盖：
  1. create_group(mode="free") 无主持人、不注入主智能体；
  2. 成员自主并发发言，无派发/主持/轮次表，kind=speech 且 @ 正确解析；
  3. 正文 @、swarm_mention、用户插话对成员唤醒事件的触发；
  4. 停止信号与成员 cancel 能及时终止循环；
  5. 前端三模式选项与静态断言。
"""
import os
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import swarm  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix="dsone-swarm-free-")
os.makedirs(os.path.join(TMP, "orchestration"), exist_ok=True)
swarm.ws_data_dir = lambda _root: TMP


def _setup_agents():
    """建两个自定义成员，避免依赖用户注册表。"""
    reg_path = os.path.join(swarm._swarm_root(), swarm.REGISTRY_FILE)
    swarm._write_json(reg_path, {
        "agents": {
            "agent-main": {"name": "主智能体",
                           "persona": "默认", "color": "#888"},
            "a1": {"name": "自甲", "persona": "理性分析", "color": "#111"},
            "a2": {"name": "自乙", "persona": "质疑追问", "color": "#222"},
        }
    })
    idx_path = os.path.join(swarm._swarm_root(), swarm.GROUPS_FILE)
    swarm._write_json(idx_path, {"groups": {}})


def _sse_collector(events, lock):
    def sse(obj):
        with lock:
            events.append(obj)
    return sse


def test_free_group_config():
    g = swarm.create_group("自由测试", ["a1", "a2"], mode="free",
                           goal="远程办公是否应该成为默认", free_turns=4,
                           free_interval=2.5)
    assert g["mode"] == "free"
    assert g["coordinator"] == "", "自由讨论不应设置主持人/协调者"
    assert [m["name"] for m in g["members"]] == ["自甲", "自乙"], \
        "自由讨论不应自动注入主智能体"
    assert "主智能体" not in [m["name"] for m in g["members"]]
    assert g["free_turns"] == 4 and g["free_interval"] == 2.5
    assert swarm.is_free(g) and not swarm.is_debate(g)
    # 协同/辩论模式仍保留协调者注入
    g2 = swarm.create_group("协同测试", ["a1"], mode="coordinate", goal="x")
    assert g2["coordinator"] == "主智能体"
    assert [m["name"] for m in g2["members"]] == ["主智能体", "自甲"]
    swarm.delete_group(g["id"])
    swarm.delete_group(g2["id"])
    print("  [ok] 自由讨论建群：无主持人、不注入主智能体")


def test_free_discussion_loop():
    g = swarm.create_group("自由循环", ["a1", "a2"], mode="free",
                           goal="到底要不要买房子", free_turns=2,
                           free_interval=0.05)
    gid = g["id"]
    events, lock = [], threading.Lock()
    sse = _sse_collector(events, lock)
    orig_loop, orig_model = swarm.run_agent_loop, swarm._build_model
    order = []

    def fake_loop(msgs, *, custom_handler=None, **kw):
        sys_prompt = str(msgs[0].get("content") or "")
        if "自由讨论群" not in sys_prompt:
            raise AssertionError("自由群-member 上下文缺失：应进入自由讨论 system prompt")
        if "【讨论议题】" not in str(msgs[1].get("content") or ""):
            raise AssertionError("自由群应注入【讨论议题】")
        nm = "自甲" if "「自甲」" in sys_prompt else "自乙"
        others = "自乙" if nm == "自甲" else "自甲"
        with lock:
            order.append(nm)
        n = len([1 for o in order if o == nm])
        if n == 1:
            return "我认为现在不该买：" + others + " 怎么看？ @" + others
        return "回应 " + others + "：租金与房贷成本要分城市看，@所有人 补充一下。"

    swarm.run_agent_loop = fake_loop
    swarm._build_model = lambda *a, **kw: None
    try:
        res = swarm.run_group(gid, sse=sse)
    finally:
        swarm.run_agent_loop, swarm._build_model = orig_loop, orig_model
    assert res["status"] == "done", res
    g2 = swarm.get_group(gid)
    msgs = g2["messages"]
    speeches = [m for m in msgs if m["kind"] == "speech"]
    assert len(speeches) == 4, "2 人 × 2 次 = 4 条发言，实得 %d" % len(speeches)
    assert not any(m["kind"] in ("dispatch", "notice", "status", "summary")
                   for m in msgs), "自由讨论不应有派发/主持/程序 status/总结消息"
    assert sum(1 for m in speeches if m["sender"] == "自甲") == 2
    assert sum(1 for m in speeches if m["sender"] == "自乙") == 2
    assert any("自乙" in (m.get("mentions") or []) for m in speeches)
    assert any("所有人" in (m.get("mentions") or []) for m in speeches)
    # 实时 SSE 与落盘消息一致
    done = [e for e in events if e.get("type") == "swarm_member_done"]
    assert len(done) == 4
    assert all(e.get("kind") == "speech" for e in done)
    bb = swarm.get_blackboard(gid)
    tasks = (bb or {}).get("tasks") or {}
    assert len(tasks) == 4 and all(t.get("status") == "done"
                                   for t in tasks.values()), tasks
    swarm.delete_group(gid)
    print("  [ok] 自由讨论循环：4 条自主发言 / 无派发 / 无错误 / @ 已解析")


def test_free_wake_on_mention_and_join():
    g = swarm.create_group("唤醒测试", ["a1", "a2"], mode="free", goal=" discuss")
    gid = g["id"]
    swarm._free_wakes[gid] = {"自甲": threading.Event(),
                              "自乙": threading.Event()}
    evs = swarm._free_wakes[gid]
    evs["自甲"].clear(); evs["自乙"].clear()
    # 用户点名 @自甲：只唤醒自甲
    swarm.join_group(gid, "@自甲 请展开说说")
    assert evs["自甲"].is_set() and not evs["自乙"].is_set()
    evs["自甲"].clear()
    # 用户 @所有人：唤醒全体
    swarm.join_group(gid, "@所有人 换一个角度")
    assert evs["自甲"].is_set() and evs["自乙"].is_set()
    evs["自甲"].clear(); evs["自乙"].clear()
    # 成员通过 swarm_mention 点名
    r = swarm._mention_send(g, None, "自甲", "自乙", "你怎么看？")
    assert r["ok"] and evs["自乙"].is_set() and not evs["自甲"].is_set()
    evs["自乙"].clear()
    # 成员正文里的 @所有人 唤醒除自己外全体
    grp = swarm.get_group(gid)
    swarm._free_wake_all(gid, exclude="自甲")
    assert evs["自乙"].is_set() and not evs["自甲"].is_set()
    assert not any(t == swarm.MENTION_ALL
                   for _s, t, _c in (swarm._pending_mentions.get(gid) or [])), \
        "自由讨论的 @所有人 不应在点名队列残留"
    swarm._free_wakes.pop(gid, None)
    swarm.delete_group(gid)
    print("  [ok] @ 与用户插话唤醒：定向 / 全体 / 无残留队列")


def test_free_stop_and_cancel():
    g = swarm.create_group("停止测试", ["a1", "a2"], mode="free",
                           goal="持续讨论", free_turns=20, free_interval=0.05)
    gid = g["id"]
    events, lock = [], threading.Lock()
    sse = _sse_collector(events, lock)
    orig_loop, orig_model = swarm.run_agent_loop, swarm._build_model

    def fake_loop(msgs, *, stop_event=None, **kw):
        # 模拟一次较慢的发言，期间外部取消
        stop_event.wait(0.4)
        return "发言正文"

    swarm.run_agent_loop = fake_loop
    swarm._build_model = lambda *a, **kw: None
    try:
        stop = threading.Event()
        t = threading.Thread(target=lambda: swarm.run_group(
            gid, sse=sse, stop_event=stop), daemon=True)
        t.start()
        time.sleep(0.35)
        swarm.stop_group(gid)
        t.join(timeout=5)
        assert not t.is_alive(), "停止信号应结束自由讨论"
    finally:
        swarm.run_agent_loop, swarm._build_model = orig_loop, orig_model
    g2 = swarm.get_group(gid)
    assert g2["status"] == "aborted", g2["status"]
    swarm.delete_group(gid)
    print("  [ok] 停止信号可及时终止自主循环")


def test_frontend_static():
    html = open(os.path.join(ROOT, "static", "swarm.html"),
                encoding="utf-8").read()
    js = open(os.path.join(ROOT, "static", "app-swarm.js"),
              encoding="utf-8").read()
    assert 'data-mode="free"' in html and "自由讨论" in html
    assert 'id="freeOpts"' in html and 'id="gFreeTurns"' in html
    assert 'id="coordRow"' in html
    assert "?v=20261231" in html
    assert 'mode === "free"' in js and "function isFreeGroup" in js
    assert 'body.free_turns' in js and 'mode !== "free"' in js
    assert 'isFreeGroup(g) ? "💬 "' in js
    assert 'coordRow.style.display = mode === "free" ? "none" : ""' in js
    print("  [ok] 前端静态断言全部通过")


if __name__ == "__main__":
    print("== swarm 自由讨论模式自测 ==")
    _setup_agents()
    test_free_group_config()
    test_free_discussion_loop()
    test_free_wake_on_mention_and_join()
    test_free_stop_and_cancel()
    test_frontend_static()
    print("ALL PASS")
