# -*- coding: utf-8 -*-
"""辩论模式调度与 @ 闭环修复自测（离线，不启动服务 / 不调用真实模型）。

覆盖：
  1. 每轮恰好派发一次（兜底判据与 notice 一致，不再双派）；
  2. 兜底指令按当前轮次取立场标签（不再 dict(schedule) 取最后阶段）；
  3. _debate_wait_speech 只认本轮辩手发言（主持人 speech 不算）；
  4. AgentAPI 发言权/让位检测不误杀本轮任务；
  5. 主持人 speak / 用户插话 / 成员 message 的 @ 闭环；
  6. 前端静态断言（徽章挂载、截断长度、正则转义、按群缓存）。
"""
import os
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import swarm, worker_msgs  # noqa: E402

TMP = tempfile.mkdtemp(prefix="dsone-swarm-test-")
os.makedirs(os.path.join(TMP, "orchestration"), exist_ok=True)
swarm.ws_data_dir = lambda _root: TMP
swarm.ROUND_INTERVAL = 0.02


def _sse_collector(events, lock):
    def sse(obj):
        with lock:
            events.append(obj)
    return sse


def test_let_floor_and_stale():
    api = swarm.agent_api.AgentAPI({"id": "g1"}, None)
    api.set_floor("甲", 1)
    assert not api.is_stale_floor("甲", 1), "本轮发言者不应让位"
    assert api.is_stale_floor("乙", 1), "同轮发言权易主应让位"
    api.set_floor("乙", 2)
    assert api.is_stale_floor("甲", 1), "旧轮遗留任务应让位"
    assert not api.is_stale_floor("乙", 2), "新轮发言者不应让位"
    # advance_queue(set_floor=False) 只推进游标，不改发言权
    api.set_queue([{"name": "甲"}, {"name": "乙"}])
    api.advance_queue(set_floor=False)
    assert api.current_speaker() == "乙" and api.floor_round == 2
    print("  [ok] 发言权与旧轮让位检测")


def test_wait_speech_ignores_host():
    group = {"id": "g-wait", "messages": []}
    bb = None
    before = len(group["messages"])
    group["messages"].append({"sender": "主持人", "kind": "speech",
                              "content": "主持人插话"})
    stop = threading.Event()
    assert not swarm._debate_wait_speech(
        group, bb, stop, before, timeout=0.12, speaker="甲"), \
        "主持人 speech 不能算辩手发言"

    def _later():
        time.sleep(0.06)
        group["messages"].append({"sender": "甲", "kind": "speech",
                                  "content": "辩手发言"})

    threading.Thread(target=_later, daemon=True).start()
    assert swarm._debate_wait_speech(
        group, bb, stop, before, timeout=1.0, speaker="甲"), \
        "应等到指定辩手的发言"
    print("  [ok] _debate_wait_speech 按发言者过滤")


def test_debate_loop():
    # 注册表：主智能体（主持人）、甲、乙
    swarm.ensure_main_agent()
    main = swarm.ensure_main_agent()
    a1 = swarm.save_agent("", name="甲", persona="正方辩手")
    a2 = swarm.save_agent("", name="乙", persona="反方辩手")
    group = swarm.create_group(
        "测试辩论", [main["id"], a1["id"], a2["id"]],
        coordinator_id=main["id"], goal="人性本善还是人性本恶",
        member_notes={a1["id"]: "[正方]", a2["id"]: "[反方]"},
        mode="debate", rounds=4)
    gid = group["id"]

    events, lock = [], threading.Lock()
    sse = _sse_collector(events, lock)
    bb = swarm._blackboard_for(gid, sse)
    api = swarm.get_agent_api(gid, bb)
    api.group = group
    start = [0]

    def fake_loop(msgs, *, config=None, stop_event=None, sse=None,
                  tools=None, custom_handler=None, **kw):
        sys_tag = str(msgs[0].get("content") or "")
        if "主持人（moderator）" in sys_tag:
            start[0] += 1
            if start[0] == 1:
                # 开场只 speak 且 @ 甲：不应触发额外派发
                custom_handler("swarm_plan", {
                    "action": "speak",
                    "content": "开场，@甲 请先立论"})
            else:
                expect = api._queue[api._queue_idx]["name"]
                custom_handler("swarm_plan", {
                    "action": "dispatch", "assignee": expect,
                    "instruction": "请 " + expect + " 就本轮立场发言"})
            return ""
        # 辩手：直接从工具链返回正文，由真实 _run_member 落盘
        return "实质发言：" + sys_tag[:30]

    orig_loop = swarm.run_agent_loop
    orig_model = swarm._build_model
    swarm.run_agent_loop = fake_loop
    swarm._build_model = lambda *a, **kw: None
    try:
        res = swarm.run_group(gid, sse=sse, stop_event=threading.Event())
    finally:
        swarm.run_agent_loop = orig_loop
        swarm._build_model = orig_model

    assert res.get("status") == "done", res
    g = swarm.get_group(gid)
    notices = [m for m in g["messages"] if m.get("kind") == "notice"]
    assert len(notices) == 4, "每轮应恰好一条派发 notice，实际 %d" % len(notices)
    speeches = [m for m in g["messages"]
                if m.get("kind") == "speech" and m.get("sender") in ("甲", "乙")]
    assert [m["sender"] for m in speeches] == ["甲", "乙", "甲", "乙"], \
        "发言顺序应按轮次表交替：%s" % [m["sender"] for m in speeches]
    assert not [m for m in g["messages"] if m.get("kind") == "status"], \
        "不再落程序 status 占位消息"
    opening = [m for m in g["messages"]
               if m.get("sender") == main["name"] and m.get("kind") == "speech"]
    assert opening and "甲" in (opening[0].get("mentions") or []), \
        "主持人 speak 的 @ 应记录 mentions"
    snap = bb.snapshot()
    errs = [t for t in (snap.get("tasks") or {}).values()
            if t.get("status") == "error"]
    assert not errs, "不应出现无输出错误任务：%s" % errs
    first_speech_task = [t for t in (snap.get("tasks") or {}).values()
                         if t.get("assignee") == "甲"
                         and "正方·立论" in str(t.get("instruction") or "")]
    # 第 1 轮主持人只 speak，由兜底派发，需带正确阶段标签
    assert first_speech_task, "兜底指令应按当前轮次标注「正方·立论」"
    with lock:
        done_events = [e for e in events if e.get("type") == "swarm_member_done"]
    assert len(done_events) == 4
    print("  [ok] 4 轮辩论：单派发 / 正确轮次标签 / 无 status 污染 / 无 error 任务")


def test_mention_closed_loop():
    swarm.ensure_main_agent()
    main = swarm.ensure_main_agent()
    a1 = swarm.save_agent("", name="点名甲")
    a2 = swarm.save_agent("", name="点名乙")
    group = swarm.create_group(
        "点名群", [main["id"], a1["id"], a2["id"]],
        coordinator_id=main["id"], goal="测试", mode="coordinate")
    gid = group["id"]
    events, lock = [], threading.Lock()
    sse = _sse_collector(events, lock)
    bb = swarm._blackboard_for(gid, sse)
    api = swarm.get_agent_api(gid, bb)
    with _running_lock_holder(gid, group, bb, sse):
        # 1) 用户插话 @ 成员
        swarm.join_group(gid, "请 @点名甲 给出方案")
        g = swarm.get_group(gid)
        user_msg = [m for m in g["messages"] if m.get("kind") == "user"][-1]
        assert user_msg.get("mentions") == ["点名甲"]
        assert any(t == "点名甲" for _s, t, _c in
                   swarm._pending_mentions.get(gid, []))

        # 2) 成员 _mention_send 落群消息并推 SSE
        r = swarm._mention_send(g, bb, "点名甲", "点名乙", "请核对数据")
        assert r["ok"] and r["delivery"] == "queued"
        mentions = [m for m in g["messages"] if m.get("kind") == "mention"]
        assert mentions and mentions[-1]["sender"] == "点名甲"
        with lock:
            assert any(e.get("type") == "swarm_message" and
                       e.get("message", {}).get("id") == r["msg_id"]
                       for e in events)

        # 3) 接口层 api.request(message) 同样落群消息流
        r2 = api.request("点名乙", "message", "点名甲", {"content": "接口层消息"})
        assert r2["ok"]
        with lock:
            assert any(e.get("type") == "swarm_message" and
                       "接口层消息" in e.get("message", {}).get("content", "")
                       for e in events)
    swarm._pending_mentions.pop(gid, None)
    print("  [ok] 用户 / 成员 / 接口层 @ 统一落盘与点名队列")


class _running_lock_holder:
    def __init__(self, gid, group, bb, sse):
        self.gid, self.val = gid, {
            "stop": threading.Event(), "bb": bb, "group": group, "sse": sse}

    def __enter__(self):
        with swarm._running_lock:
            swarm._running[self.gid] = self.val

    def __exit__(self, *exc):
        with swarm._running_lock:
            swarm._running.pop(self.gid, None)


def test_free_speech_detection_and_all_mention():
    # 用户真实群里的补充要求必须能自动识别
    real_goal = "到底要不要买房子\n\n【补充要求】最后可以加一个自由发言，自由艾特对方发言环节"
    assert swarm._wants_free_speech(real_goal)
    assert not swarm._wants_free_speech("人性本善还是人性本恶")
    main = swarm.ensure_main_agent()
    a1 = swarm.save_agent("", name="全甲")
    a2 = swarm.save_agent("", name="全乙")
    g = swarm.create_group("识别群", [main["id"], a1["id"], a2["id"]],
                           coordinator_id=main["id"], goal=real_goal,
                           mode="debate", rounds=2)
    assert g["free_speech"] is True, "补充要求应自动开启自由发言"
    g2 = swarm.create_group("关闭群", [main["id"], a1["id"], a2["id"]],
                            coordinator_id=main["id"], goal=real_goal,
                            mode="debate", rounds=2, free_speech=False)
    assert g2["free_speech"] is False, "显式关闭应优先于关键词"
    mentions = swarm._parse_mentions(g, "@所有人 请@全甲 回应", exclude="用户",
                                     include_all=True)
    assert mentions == [swarm.MENTION_ALL, "全甲"], mentions
    events, lock = [], threading.Lock()
    sse = _sse_collector(events, lock)
    bb = swarm._blackboard_for(g["id"], sse)
    with _running_lock_holder(g["id"], g, bb, sse):
        r = swarm._mention_send(g, bb, "全乙", swarm.MENTION_ALL, "召集讨论")
        assert r["ok"] and r["delivery"] == "broadcast"
        last = [m for m in g["messages"] if m.get("kind") == "mention"][-1]
        assert last["mentions"] == [swarm.MENTION_ALL]
        swarm.join_group(g["id"], "@所有人 进入自由发言")
        g = swarm.get_group(g["id"])
        um = [m for m in g["messages"] if m.get("kind") == "user"][-1]
        assert um["mentions"] == [swarm.MENTION_ALL]
    swarm._pending_mentions.pop(g["id"], None)
    print("  [ok] 补充要求自动识别 / @所有人 解析与广播")


def test_host_controlled_free_speech():
    main = swarm.ensure_main_agent()
    a1 = swarm.save_agent("", name="自甲")
    a2 = swarm.save_agent("", name="自乙")
    group = swarm.create_group(
        "主持人节奏群", [main["id"], a1["id"], a2["id"]],
        coordinator_id=main["id"],
        goal="辩题\n\n【补充要求】最后自由发言，自由艾特对方",
        member_notes={a1["id"]: "[正方]", a2["id"]: "[反方]"},
        mode="debate", rounds=2, free_speech=True)
    gid = group["id"]
    events, lock = [], threading.Lock()
    sse = _sse_collector(events, lock)
    bb = swarm._blackboard_for(gid, sse)
    api = swarm.get_agent_api(gid, bb)
    api.group = group
    host_calls = [0]
    trace = []

    def fake_loop(msgs, *, config=None, stop_event=None, sse=None,
                  tools=None, custom_handler=None, **kw):
        # run_group 内会重建 Blackboard 并重建 AgentAPI，取当前实例
        cur = swarm._agent_apis.get(gid) or api
        sys_tag = str(msgs[0].get("content") or "")
        if "主持人（moderator）" in sys_tag:
            host_calls[0] += 1
            step = host_calls[0]
            trace.append((step, cur.free_stage, cur._queue_idx,
                          str(msgs[-1].get("content") or "")[:90]))
            if step <= 2:
                expect = cur._queue[cur._queue_idx]["name"]
                custom_handler("swarm_plan", {
                    "action": "dispatch", "assignee": expect,
                    "instruction": "请 " + expect + " 发言"})
            elif step == 3:
                custom_handler("swarm_plan", {
                    "action": "open_floor",
                    "content": "@所有人 进入自由发言环节，请自由质询"})
            elif step == 4:
                # 主持人自行决定点乙（打破轮次表顺序），不再预设次数
                custom_handler("swarm_plan", {
                    "action": "dispatch", "assignee": "自乙",
                    "instruction": "自由发言，可直接 @自甲 质询"})
            else:
                custom_handler("swarm_plan", {
                    "action": "finish", "summary": "【裁决】反方胜"})
            return ""
        if cur.free_stage:
            return "自由质询：@自甲 你的数据口径有问题"
        return "实质发言：" + sys_tag[:20]

    orig_loop, orig_model = swarm.run_agent_loop, swarm._build_model
    orig_host = swarm._debate_host_step
    swarm.run_agent_loop = fake_loop
    swarm._build_model = lambda *a, **kw: None

    try:
        res = swarm.run_group(gid, sse=sse, stop_event=threading.Event())
    finally:
        swarm.run_agent_loop = orig_loop
        swarm._build_model = orig_model
    assert res.get("status") == "done" and "反方胜" in (res.get("summary") or "")
    g = swarm.get_group(gid)
    all_msg = [m for m in g["messages"]
               if m.get("kind") == "mention"
               and swarm.MENTION_ALL in (m.get("mentions") or [])]
    assert all_msg, "open_floor 应落 @所有人 广播消息"
    free_speech = [m for m in g["messages"]
                   if m.get("kind") == "speech" and "自由质询" in m["content"]]
    assert len(free_speech) == 1 and free_speech[0]["sender"] == "自乙"
    assert "自甲" in (free_speech[0].get("mentions") or []), \
        "自由发言正文里的 @ 应落 mentions"
    assert any(t == "自甲" and "自由质询" in c
               for _s, t, c in swarm._pending_mentions.get(gid, [])), \
        "自由发言的 @ 应入点名队列"
    notices = [m for m in g["messages"] if m.get("kind") == "notice"]
    assert len(notices) == 3, "2 轮正式 + 1 次主持人自主自由派发"
    assert host_calls[0] == 5, "主持人 finish 后应立刻结束，不预设自由发言次数"
    swarm._pending_mentions.pop(gid, None)
    print("  [ok] 主持人掌控自由发言节奏 / open_floor 广播 / 自由 @ 闭环")


def test_frontend_static():
    p = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     "static", "app-swarm.js")
    src = open(p, encoding="utf-8").read()
    assert "dot.closest(\".member-row\")" in src, "徽章应挂到 member-row"
    assert "function regEsc" in src and "regEsc(name)" in src, "@ 正则需转义"
    assert "statusCacheByGroup" in src, "状态徽章应按群隔离"
    assert 'm.kind !== "status"' in src, "不渲染程序 status 噪音"
    assert "hasAll" in src and '"@所有人"' in src, "前端应高亮 @所有人"
    assert "btnMentionAll" in src and "gFreeSpeech" in src, \
        "前端应有 @所有人 快捷按钮与自由发言开关"
    assert "refreshPanel();" in src.split('case "swarm_member_error":')[1].split("break;")[0]
    backend = open(os.path.join(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))), "app", "swarm.py"), encoding="utf-8").read()
    assert '"content": content[:4000]' in backend, \
        "SSE 推送截断长度应与 _append_msg 的 4000 一致"
    assert 'action == "open_floor"' in backend, \
        "主持人应可自主开启自由发言环节"
    print("  [ok] 前端静态断言全部通过")


if __name__ == "__main__":
    print("== swarm 辩论修复自测 ==")
    test_let_floor_and_stale()
    test_wait_speech_ignores_host()
    test_debate_loop()
    test_mention_closed_loop()
    test_free_speech_detection_and_all_mention()
    test_host_controlled_free_speech()
    test_frontend_static()
    print("ALL PASS")
