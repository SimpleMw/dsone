"""端到端冒烟（8099 临时实例，新代码）：

  1) 动作类需求首轮是否真的发出 tool_call（tool_choice=required 硬兜底）
  2) 第二轮**故意不带工具轨迹**（模拟前端内存 messages，不刷新页面）时，
     服务端是否把磁盘轨迹补回，让 llm_call 的 messages 里仍出现 role=tool

只写系统临时目录下的独立工作空间，不碰真实默认工作空间。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import urllib.request

PORT = int(os.environ.get("CHAT_PORT", "8099"))
BASE = f"http://127.0.0.1:{PORT}"
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def api(path, payload=None, timeout=30):
    req = (urllib.request.Request(BASE + path, method="GET") if payload is None
           else urllib.request.Request(
               BASE + path, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
               headers={"Content-Type": "application/json"}, method="POST"))
    with OPENER.open(req, timeout=timeout) as r:
        return json.load(r)


def chat(messages, workspace, timeout=300, max_tokens=512, session=None):
    payload = {
        "messages": messages, "project": workspace, "workspace": workspace,
        "use_tools": True, "use_mcp": False, "use_skills": False,
        "max_tokens": max_tokens, "temperature": 0.2,
    }
    # 真实前端在收到 workspace 事件后会更新 currentSession，后续每轮都带上它；
    # 不带 session 会让后端新建会话，那不是「同一页面连续对话」的场景。
    if session:
        payload["session"] = session
    req = urllib.request.Request(
        BASE + "/api/chat", data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json",
                 "X-Request-Id": "e2efix-" + str(int(time.time() * 1000))},
        method="POST")
    events = []
    with OPENER.open(req, timeout=timeout) as r:
        for raw in r:
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data: "):
                continue
            try:
                events.append(json.loads(line[6:]))
            except ValueError:
                pass
    return events


def llm_calls(events):
    return [e["entry"] for e in events
            if e.get("type") == "llm_log"
            and (e.get("entry") or {}).get("kind") == "llm_call"
            and (e.get("entry") or {}).get("messages")]


def main():
    root = os.path.join(tempfile.gettempdir(), "dsone_e2e_fix2")
    os.makedirs(os.path.join(root, ".dsone", "sessions"), exist_ok=True)
    print("workspace:", root)

    cfg = api("/api/config")
    sys_prompt = (cfg.get("prompts") or {}).get("system_prompt") or "You are a helpful assistant."
    print("system_prompt len:", len(sys_prompt))
    print("tool_history cfg:", (cfg.get("context") or {}).get("tool_history"))

    base = [{"id": "sys", "role": "system", "content": sys_prompt,
             "include_in_context": True}]
    # 动作类措辞，但**不明确要求「调用工具」** —— 复现用户那句「给我将内容改成」
    q1 = "把 note.txt 的内容改成 新年好呀，改完告诉我结果。"
    t0 = time.time()
    ev1 = chat(base + [{"id": "u1", "role": "user", "content": q1,
                        "include_in_context": True}], root)
    print("round1 %.1fs" % (time.time() - t0))
    for e in ev1:
        if e.get("type") == "error":
            print("  round1 error:", str(e.get("message"))[:220])
    tc_events = [e for e in ev1 if e.get("type") == "tool_call"]
    tr_events = [e for e in ev1 if e.get("type") == "tool_result"]
    print("  tool_call events:", len(tc_events), "| tool_result events:", len(tr_events))
    calls1 = llm_calls(ev1)
    print("  round1 llm_call params:", json.dumps(calls1[0].get("params"),
                                                  ensure_ascii=False)[:200] if calls1 else "n/a")
    ok_required = bool(tc_events)
    print("PASS 动作类首轮发出 tool_call:", ok_required)
    for e in tr_events[:1]:
        print("  result:", str(e.get("result"))[:200])

    ws = next((e for e in ev1 if e.get("type") == "workspace"), {})
    sid = ws.get("session") or ws.get("name")
    print("  workspace session:", sid)
    cp = os.path.join(root, ".dsone", "sessions", str(sid), "context.json")
    print("session:", sid, "| context exists:", os.path.isfile(cp))
    if not os.path.isfile(cp):
        print("!! 无 context.json")
        return 1
    obj = json.load(open(cp, encoding="utf-8"))
    msgs = obj.get("messages") or []
    proto = [m for m in msgs if m.get("role") == "tool" or m.get("tool_calls")]
    print("context messages:", len(msgs), "| 协议轨迹:", len(proto))
    ok_disk = bool(proto)
    print("PASS 轨迹落盘:", ok_disk)

    # ---- 第二轮：模拟前端内存（去掉所有协议轨迹），不刷新页面 ----
    front_mem = [m for m in msgs
                 if not (m.get("role") == "tool" or m.get("tool_calls"))]
    q2 = "上一轮那条命令返回的 stdout 原文是什么？只回答输出内容。"
    payload2 = front_mem + [{"id": "u2", "role": "user", "content": q2,
                             "include_in_context": True}]
    print("round2 前端消息 roles:", [m.get("role") for m in payload2])
    t1 = time.time()
    ev2 = chat(payload2, root, max_tokens=256, session=sid)
    print("round2 %.1fs" % (time.time() - t1))
    for e in ev2:
        if e.get("type") == "error":
            print("  round2 error:", str(e.get("message"))[:220])
    calls2 = llm_calls(ev2)
    roles = [m.get("role") for m in (calls2[0].get("messages") or [])] if calls2 else []
    print("  round2 llm_call roles:", roles)
    ok_merge = "tool" in roles
    print("PASS 服务端补回磁盘轨迹:", ok_merge)
    if calls2:
        t = next((m for m in calls2[0]["messages"] if m.get("role") == "tool"), {})
        print("  tool_call_id:", t.get("tool_call_id"),
              "| content:", str(t.get("content") or "")[:150])
    answer = "".join(e.get("content", "") for e in ev2 if e.get("type") == "delta")
    print("  round2 answer:", repr(answer[:180]))

    return 0 if (ok_required and ok_disk and ok_merge) else 1


if __name__ == "__main__":
    sys.exit(main())
