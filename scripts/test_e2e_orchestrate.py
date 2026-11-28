# -*- coding: utf-8 -*-
"""orchestrate 真实端到端（真服务 4466 + 真模型 5757）：SSE 链路观察。

与 scripts/test_orchestrate.py（纯桩）互补：这里不替换任何代码，
只发一条 /api/chat，观察真实 supervisor 决策、worker 执行、黑板落盘、
父流 SSE 事件与前端所需的字段是否都对得上。

用法：
  DSONE_CHAT_TOKEN=1111 python scripts/test_e2e_orchestrate.py
输出：事件摘要 + 回归断言 + 观察项。会话 id 会打印，可在页面里复看。
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.request

BASE = os.environ.get("DSONE_BASE", "http://127.0.0.1:4466")
TOKEN = os.environ.get("DSONE_CHAT_TOKEN", "1111")
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # 127.0.0.1 绕代理

SID = "orch-e2e-" + time.strftime("%m%d-%H%M%S")
PROMPT = os.environ.get("DSONE_E2E_PROMPT") or (
    "请调用 orchestrate 工具完成下面的任务（必须调用工具，不要直接回答）："
    "分两个子任务，分别用一句话说明「多波次编排」与「共享黑板」各是什么，"
    "最后汇总成两句话。控制在很短的篇幅。")

TOOL_NAMES = ["bash", "code", "run_tasks", "orchestrate", "websearch",
              "webfetch", "load_skill", "search_history", "schedule_task", "memory"]

payload = {
    "messages": [{"role": "user", "content": PROMPT}],
    "session": SID,
    "use_tools": True,
    "use_mcp": False,
    "use_skills": False,
    "tool_states": {n: (n == "orchestrate") for n in TOOL_NAMES},
    "max_tokens": 4096,
    "temperature": 0.2,
}
req = urllib.request.Request(
    BASE + "/api/chat",
    data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
    headers={"Content-Type": "application/json", "X-DSone-Token": TOKEN,
             "X-Request-Id": "orch-e2e-" + str(int(time.time() * 1000))},
    method="POST")

FAILED = []
FINDINGS = []


def check(name, cond, detail=""):
    print(("  PASS  " if cond else "  FAIL  ") + name
          + ("" if cond else "   <- " + str(detail)[:400]), flush=True)
    if not cond:
        FAILED.append(name)


def finding(name, cond, detail=""):
    if cond:
        FINDINGS.append(name)
        print("  ⚠ FINDING  " + name + ("  <- " + str(detail)[:300] if detail else ""),
              flush=True)


KEEP = {"orch_start", "orch_wave", "orch_done", "task_start", "task_done",
        "tool_result", "tool_call", "done", "error", "context", "usage"}
kept, counts, first_ts = [], {}, None
parent_text = []
t0 = time.time()
print("[1] POST /api/chat  session=" + SID, flush=True)
try:
    with OPENER.open(req, timeout=900) as r:
        for raw in r:
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data: "):
                continue
            try:
                obj = json.loads(line[6:])
            except ValueError:
                continue
            t = obj.get("type")
            counts[t] = counts.get(t, 0) + 1
            if t == "delta" and obj.get("task_index") is None:
                parent_text.append(str(obj.get("content") or ""))
            if first_ts is None:
                first_ts = time.time()
            if t in KEEP:
                if t == "tool_result":
                    kept.append({k: obj.get(k) for k in
                                 ("type", "name", "ok", "result")})
                elif t == "tool_call":
                    kept.append({k: obj.get(k) for k in
                                 ("type", "name", "arguments")})
                else:
                    kept.append({k: v for k, v in obj.items()
                                 if k in ("type", "wave", "action", "status", "goal",
                                          "tid", "task_index", "index", "stopped",
                                          "bb_path", "summary", "message",
                                          "tools_active", "dispatch")})
except Exception as e:  # noqa: BLE001
    print("  FAIL  /api/chat 请求异常: " + repr(e), flush=True)
    FAILED.append("请求异常")
elapsed = time.time() - t0
print("[2] 共 %d 个 SSE 事件，耗时 %.1fs" % (sum(counts.values()), elapsed), flush=True)
print("    事件计数: " + json.dumps(counts, ensure_ascii=False), flush=True)

print("\n[3] 关键事件序列", flush=True)
for e in kept[:40]:
    s = json.dumps(e, ensure_ascii=False)
    print("    " + (s[:260] + "…" if len(s) > 260 else s), flush=True)

print("\n[4] 回归断言", flush=True)
starts = [e for e in kept if e.get("type") == "orch_start"]
waves = [e for e in kept if e.get("type") == "orch_wave"]
dones = [e for e in kept if e.get("type") == "orch_done"]
tstarts = [e for e in kept if e.get("type") == "task_start"]
tdones = [e for e in kept if e.get("type") == "task_done"]
tresult = [e for e in kept if e.get("type") == "tool_result"
           and e.get("name") == "orchestrate"]
check("父流推 orch_start", len(starts) == 1, starts)
check("父流推 orch_wave", len(waves) >= 1, waves)
check("父流推 orch_done", len(dones) == 1, dones)
check("orchestrate tool_result 存在", len(tresult) == 1,
      [e.get("name") for e in kept if e.get("type") == "tool_result"])
check("worker task_start/task_done 成对", len(tstarts) >= 1
      and len(tstarts) == len(tdones), (len(tstarts), len(tdones)))
check("worker 事件带 tid + task_index",
      all(e.get("tid") and e.get("task_index") is not None
          for e in tstarts + tdones), (tstarts[:2], tdones[:2]))
check("收到 done 事件", any(e.get("type") == "done" for e in kept))
check("全程无需人工授权（heredoc 正文不再被误判为命令）",
      counts.get("approval_required", 0) == 0, counts)
answer = "".join(parent_text).strip()
check("父模型基于编排结果给出最终答案", len(answer) > 10, answer[:200])
print("    父流最终答案: " + answer[:200].replace("\n", " "), flush=True)

res = {}
if tresult:
    raw = tresult[0].get("result")
    try:
        res = json.loads(raw) if isinstance(raw, str) else (raw or {})
    except (ValueError, TypeError):
        res = {}
    check("tool_result 结果含 status/tasks/summary",
          all(k in res for k in ("status", "tasks", "summary")), list(res))
    check("tool_result 不塞 goal（纯展示数据不回喂模型）",
          "goal" not in res, list(res))
    check("编排状态非 aborted", res.get("status") != "aborted", res.get("status"))
    finding("编排波次用尽（exhausted）",
            res.get("status") == "exhausted", res.get("waves"))
    finding("supervisor 没有成功派出 worker",
            not res.get("tasks"), res)

bb_path = (starts[0].get("bb_path") if starts else None) or \
          (dones[0].get("bb_path") if dones else None)
if bb_path and os.path.isfile(bb_path):
    with open(bb_path, "r", encoding="utf-8") as f:
        bb = json.load(f)
    print("    黑板文件: " + bb_path, flush=True)
    check("黑板 status 与返回一致",
          bb.get("status") == res.get("status") or
          (bb.get("status") == "done" and res.get("status") == "done"),
          (bb.get("status"), res.get("status")))
    check("黑板任务状态如实（半成品 unfinished / 未派发 pending 不冒充 done）",
          all(t.get("status") in ("done", "error", "aborted",
                                  "unfinished", "pending")
              for t in bb.get("tasks", {}).values()),
          {k: v.get("status") for k, v in bb.get("tasks", {}).items()})
    check("有未完成任务时编排不谎报 done",
          not (bb.get("status") == "done"
               and any(t.get("status") != "done"
                       for t in bb.get("tasks", {}).values())),
          (bb.get("status"),
           {k: v.get("status") for k, v in bb.get("tasks", {}).items()}))
    check("黑板含 pending_msgs 通信字段", "pending_msgs" in bb, list(bb))
    # 新链路：orch_done 旁路把黑板快照落进 agent-history 的 orchestration 段，
    # 供刷新回放（纯展示，不回喂模型）。
    sess_dir = os.path.dirname(os.path.dirname(bb_path))
    hist_p = os.path.join(sess_dir, "agent-history.json")
    if os.path.isfile(hist_p):
        with open(hist_p, "r", encoding="utf-8") as f:
            hist = json.load(f)
        entries = [v.get("orchestration") for v in
                   (hist.get("by_message") or {}).values()
                   if v.get("orchestration")]
        check("orch_done 落盘 orchestration 段", bool(entries),
              list((hist.get("by_message") or {}).keys()))
        if entries:
            o = entries[0]
            check("落盘段含 goal/events/blackboard/status",
                  bool(o.get("goal")) and isinstance(o.get("events"), list)
                  and isinstance(o.get("blackboard"), dict)
                  and o.get("status") == res.get("status"),
                  {k: type(v).__name__ for k, v in o.items()})
    else:
        check("agent-history.json 存在", False, hist_p)
    finding("黑板事件流为空", len(bb.get("events", [])) == 0,
            len(bb.get("events", [])))
else:
    check("黑板文件落盘", False, bb_path)

finding("存在 error 事件", counts.get("error", 0) > 0, counts.get("error", 0))
finding("整体耗时超过 5 分钟", elapsed > 300, "%.1fs" % elapsed)

print("\n" + "=" * 60, flush=True)
print("回归：%s" % ("ALL PASSED" if not FAILED
                  else "FAILED %d 项：%s" % (len(FAILED), FAILED)), flush=True)
print("观察项：%d 项" % len(FINDINGS), flush=True)
for i, f in enumerate(FINDINGS, 1):
    print("  %2d. %s" % (i, f), flush=True)
print("会话 id（可在页面打开复看）：" + SID, flush=True)
sys.exit(1 if FAILED else 0)
