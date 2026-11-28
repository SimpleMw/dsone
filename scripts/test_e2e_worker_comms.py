# -*- coding: utf-8 -*-
"""worker 之间互相通信的真实端到端验证（真服务 + 真模型 5757）。

与 test_orchestrate.py 第 10 节（纯桩）互补：这里不替换任何代码，只发
一条 /api/chat，让真实 supervisor 派 worker、真实 worker 调 send_message，
然后从 SSE 事件、黑板落盘、agent-history 三处取证据，验证四条链路：

  1) 同波直发：send_message → 目标 SteeringMailbox → 下一轮边界注入
     （tool_result.delivery=mailbox + steering_applied + worker_msgs 落盘）
  2) 跨波延迟投递：目标已结束/未启动 → 黑板 pending_msgs → 启动时注入
     （tool_result.delivery=queued + 后续 worker 入口上下文）
  3) 黑板留痕：events(kind=worker-msg) + blackboard.agent-communications
  4) 前端展示源：orch_done.blackboard / orchestration 段落盘 + 未送达审计

用法：
  DSONE_BASE=http://127.0.0.1:8099 DSONE_CHAT_TOKEN=1111 \
      python scripts/test_e2e_worker_comms.py
可用 DSONE_COMMS_PROMPT 覆盖 prompt。会话 id 会打印，可在页面里复看。
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.request

BASE = os.environ.get("DSONE_BASE", "http://127.0.0.1:4466")
TOKEN = os.environ.get("DSONE_CHAT_TOKEN", "1111")
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

SID = "orch-comms-" + time.strftime("%m%d-%H%M%S")
PROMPT = os.environ.get("DSONE_COMMS_PROMPT") or (
    "请调用 orchestrate 工具（必须调用工具，不要直接回答）做一个 worker 互通信演示，"
    "篇幅简短、不要写文件、不要联网调研。\n"
    "要求：\n"
    "- 第 1 波派 2 个并行 worker，id 必须是 alpha 和 beta。\n"
    "  alpha 的 instruction 必须逐字包含：「第一步必须调用 send_message 工具，"
    "target 填 beta，content 填 TOKEN-42，然后一句话说明你做了什么。」\n"
    "  beta 的 instruction 必须逐字包含：「你会收到一条以【来自 worker-alpha 的消息】"
    "开头的引导消息，把其中的令牌原样用 bb_write 写入黑板键 comm-token，"
    "并在最终结果里复述该令牌。」\n"
    "- 第 2 波派 1 个 worker，id 必须是 gamma。它的 instruction 必须逐字包含："
    "「第一步必须调用 send_message 工具，target 填 alpha（它已经结束，"
    "用于验证延迟投递排队），content 填 DELAYED-99；然后只用一句话说明完成，"
    "不要写长答案。」\n"
    "- 设置 max_waves=3、max_workers=2。"
)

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
             "X-Request-Id": "orch-comms-" + str(int(time.time() * 1000))},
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


def _result_dict(e):
    r = e.get("result")
    if isinstance(r, str):
        try:
            r = json.loads(r)
        except (ValueError, TypeError):
            return {}
    return r if isinstance(r, dict) else {}


ALL = []
counts = {}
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
            t = obj.get("type") or "?"
            counts[t] = counts.get(t, 0) + 1
            ALL.append(obj)
            if t == "delta" and obj.get("task_index") is None:
                parent_text.append(str(obj.get("content") or ""))
except Exception as e:  # noqa: BLE001
    print("  FAIL  /api/chat 请求异常: " + repr(e), flush=True)
    FAILED.append("请求异常")
elapsed = time.time() - t0
print("[2] %d 个 SSE 事件 / %.1fs" % (len(ALL), elapsed), flush=True)
print("    事件计数: " + json.dumps(counts, ensure_ascii=False), flush=True)

sel = lambda ty: [e for e in ALL if e.get("type") == ty]
send_calls = [e for e in sel("tool_call") if e.get("name") == "send_message"]
send_results = [e for e in sel("tool_result") if e.get("name") == "send_message"]
bb_write_calls = [e for e in sel("tool_call") if e.get("name") == "bb_write"]
steer_events = sel("steering_applied")
orch_events = sel("orch_event")
msg_events = [e for e in orch_events if e.get("kind") == "worker-msg"]
undelivered = [e for e in orch_events
               if e.get("kind") == "worker-msg-undelivered"]
starts, dones = sel("orch_start"), sel("orch_done")
tstarts, tdones = sel("task_start"), sel("task_done")

print("\n[3] 通信链路证据", flush=True)
print("    send_message 调用 %d 次 / 回执 %d 次 / bb_write %d 次"
      % (len(send_calls), len(send_results), len(bb_write_calls)), flush=True)
for e in send_calls[:6]:
    print("    CALL  " + json.dumps({k: e.get(k) for k in
          ("name", "task_index", "arguments")}, ensure_ascii=False)[:260], flush=True)
for e in send_results[:6]:
    print("    ACK   " + json.dumps({k: e.get(k) for k in
          ("name", "task_index", "result")}, ensure_ascii=False)[:260], flush=True)
for e in steer_events[:6]:
    print("    STEER " + json.dumps({k: e.get(k) for k in
          ("id", "task_index", "round")}, ensure_ascii=False)[:220], flush=True)
for e in msg_events[:8]:
    print("    BB-MSG " + json.dumps({k: e.get(k) for k in
          ("agent", "kind", "detail")}, ensure_ascii=False)[:240], flush=True)
for e in undelivered[:4]:
    print("    UNDELIVERED " + str(e.get("detail"))[:200], flush=True)

print("\n[4] 回归断言", flush=True)
check("父流推 orch_start / orch_done", len(starts) == 1 and len(dones) == 1,
      (len(starts), len(dones)))
check("worker task_start/task_done 成对且带 tid + task_index",
      len(tstarts) >= 2 and len(tstarts) == len(tdones)
      and all(e.get("tid") and e.get("task_index") is not None
              for e in tstarts + tdones),
      (len(tstarts), len(tdones)))
check("真模型确实调用了 send_message（worker 互发）",
      len(send_calls) >= 1, "本次模型没触发通信，见 [3] CALL 列表；"
      "可调整 DSONE_COMMS_PROMPT 重跑")
check("send_message 回执带真实 delivery 通道",
      bool(send_results)
      and all(_result_dict(e).get("delivery") in ("mailbox", "queued")
              for e in send_results),
      [_result_dict(e) for e in send_results[:4]])
delivery_kinds = {_result_dict(e).get("delivery") for e in send_results}
print("    实际投递通道: " + json.dumps(sorted(delivery_kinds), ensure_ascii=False),
      flush=True)
check("黑板事件流推了 worker-msg（供前端 A→B 气泡）",
      len(msg_events) >= 1, len(msg_events))
# 同波直投与跨波延迟投递是两条不同通路：模型可能把 alpha/beta 排在同一波
# （mailbox → steering_applied → 轮边界注入），也可能拆成两波
# （queued → pending_msgs → 目标启动时注入入口上下文）。按实际通道分别断言。
has_mailbox = "mailbox" in delivery_kinds
has_queued = "queued" in delivery_kinds
check("至少一条消息成功送达（mailbox 或 queued）",
      has_mailbox or has_queued, sorted(delivery_kinds))
if has_mailbox:
    check("同波直投：steering_applied 在目标轮边界生效",
          len(steer_events) >= 1, len(steer_events))
    check("同波直投：steering_applied 带 task_index（不串到父流）",
          all(e.get("task_index") is not None for e in steer_events),
          [e.get("task_index") for e in steer_events[:4]])
else:
    print("    本次 supervisor 把收发双方拆到不同波次，走延迟投递；"
          "mailbox 专属断言由 scripts/test_orchestrate.py 第 14 节确定性覆盖",
          flush=True)
check("全程无需人工授权", counts.get("approval_required", 0) == 0, counts)
answer = "".join(parent_text).strip()
check("父模型给出最终答案", len(answer) > 10, answer[:200])
print("    父流最终答案: " + answer[:180].replace("\n", " "), flush=True)

bb_path = (starts[0].get("bb_path") if starts else None) or \
          (dones[0].get("bb_path") if dones else None)
bb = {}
if bb_path and os.path.isfile(bb_path):
    with open(bb_path, "r", encoding="utf-8") as f:
        bb = json.load(f)
    print("\n[5] 黑板落盘 " + bb_path, flush=True)
    comm = str((bb.get("blackboard") or {}).get("agent-communications") or "")
    print("    agent-communications: " + repr(comm[:400]), flush=True)
    print("    pending_msgs: " + json.dumps(bb.get("pending_msgs", {}),
          ensure_ascii=False)[:300], flush=True)
    print("    tasks: " + json.dumps({k: v.get("status") for k, v in
          (bb.get("tasks") or {}).items()}, ensure_ascii=False), flush=True)
    check("黑板 agent-communications 留痕互发消息",
          bool(comm.strip()) and "worker-" in comm, comm[:200])
    check("黑板 events 含 worker-msg / 未送达审计",
          any(e.get("kind") == "worker-msg" for e in bb.get("events", [])),
          [e.get("kind") for e in bb.get("events", [])][-12:])
    check("收尾清算 pending_msgs（无残留未处理消息）",
          not any(v for v in (bb.get("pending_msgs") or {}).values()),
          bb.get("pending_msgs"))
    check("黑板 status 与 orch_done 一致",
          bb.get("status") == (dones[0].get("status") if dones else None),
          (bb.get("status"), dones[0].get("status") if dones else None))
    statuses = {t.get("status") for t in (bb.get("tasks") or {}).values()}
    check("黑板任务状态如实（半成品 unfinished / 未派发 pending 都不冒充 done）",
          statuses <= {"done", "error", "aborted", "unfinished", "pending"},
          sorted(statuses))
    check("有未完成任务时编排不谎报 done",
          not (bb.get("status") == "done" and any(s != "done" for s in statuses)),
          (bb.get("status"), sorted(statuses)))
    if dones and dones[0].get("status") == "exhausted":
        check("exhausted 汇总如实列出未完成任务",
              "未完成/异常的子任务" in str(dones[0].get("summary") or ""),
              str(dones[0].get("summary") or "")[:200])

    sess_dir = os.path.dirname(os.path.dirname(bb_path))
    hist_p = os.path.join(sess_dir, "agent-history.json")
    if os.path.isfile(hist_p):
        with open(hist_p, "r", encoding="utf-8") as f:
            hist = json.load(f)
        entries = list((hist.get("by_message") or {}).values())
        wm_rounds = [m for h in entries for r in (h.get("rounds") or [])
                     for m in (r.get("worker_msgs") or [])]
        orch_segs = [h.get("orchestration") for h in entries
                     if h.get("orchestration")]
        print("\n[6] agent-history 落盘", flush=True)
        for m in wm_rounds[:6]:
            print("    WORKER-MSG " + str(m.get("content"))[:160], flush=True)
        if has_mailbox:
            check("同波直投：引导消息按轮落盘到 worker agent-history（刷新可回放）",
                  bool(wm_rounds), len(wm_rounds))
        check("落盘消息内容含发件人前缀",
              all("【来自 worker-" in str(m.get("content") or "")
                  for m in wm_rounds),
              [str(m.get("content"))[:80] for m in wm_rounds[:3]])
        if has_queued:
            comm_text = str((bb.get("blackboard") or {}).get(
                "agent-communications") or "")
            sent_texts = [str((c.get("arguments") or {}).get("content") or "")
                          for c in send_calls]
            # 每条排队消息必须有归宿：要么目标启动时注入（黑板留原始行），
            # 要么收尾明确标 [未送达]；绝不能既不送达也无审计。
            check("延迟投递：每条排队消息都在黑板留痕（送达或未送达审计）",
                  any(t and t in comm_text for t in sent_texts),
                  {"sent": sent_texts, "comm": comm_text[:200]})
        check("orch_done 落盘 orchestration 段（前端刷新回放源）",
              bool(orch_segs), len(orch_segs))
        if orch_segs:
            o = orch_segs[0]
            check("回放段含黑板互发消息与事件流",
                  "agent-communications" in (o.get("blackboard") or {})
                  and isinstance(o.get("events"), list),
                  list((o.get("blackboard") or {}).keys()))
    else:
        check("agent-history.json 存在", False, hist_p)
else:
    check("黑板文件落盘", False, bb_path)

finding("存在未送达消息（目标 worker 已收尾，符合延迟投递审计预期）",
        bool(undelivered) or "[未送达]" in str(
            (bb.get("blackboard") or {}).get("agent-communications") or ""),
        len(undelivered))
finding("编排状态 exhausted（波次用尽但有未完成任务）",
        (dones[0].get("status") if dones else None) == "exhausted",
        dones[0].get("status") if dones else None)
finding("整体耗时超过 5 分钟", elapsed > 300, "%.1fs" % elapsed)
finding("存在 error 事件", counts.get("error", 0) > 0, counts.get("error", 0))

print("\n" + "=" * 60, flush=True)
print("回归：%s" % ("ALL PASSED" if not FAILED
                  else "FAILED %d 项：%s" % (len(FAILED), FAILED)), flush=True)
print("观察项：%d 项" % len(FINDINGS), flush=True)
for i, f in enumerate(FINDINGS, 1):
    print("  %2d. %s" % (i, f), flush=True)
print("会话 id（可在页面打开复看）：" + SID, flush=True)
sys.exit(1 if FAILED else 0)
