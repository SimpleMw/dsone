"""端到端冒烟：真实模型跑两轮，验证工具轨迹落盘并进入下一轮请求。

前置：CHAT_PORT=8099 python main.py（临时实例，避免动 4466 常驻）
运行：D:/soft/miniconda/envs/myenv/python.exe scripts/test_e2e_tool_history.py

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
    if payload is None:
        req = urllib.request.Request(BASE + path, method="GET")
    else:
        req = urllib.request.Request(
            BASE + path, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
    with OPENER.open(req, timeout=timeout) as r:
        return json.load(r)


def chat(messages, workspace, timeout=300):
    """发一轮 /api/chat，返回 (事件列表, workspace 事件)。"""
    payload = {
        "messages": messages,
        "project": workspace,
        "workspace": workspace,
        "use_tools": True,
        "use_mcp": False,
        "use_skills": False,
        "max_tokens": 1024,
        "temperature": 0.2,
    }
    req = urllib.request.Request(
        BASE + "/api/chat", data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "X-Request-Id": "e2e-" + str(int(time.time()))},
        method="POST")
    events = []
    with OPENER.open(req, timeout=timeout) as r:
        for raw in r:
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data: "):
                continue
            try:
                ev = json.loads(line[6:])
            except ValueError:
                continue
            events.append(ev)
            if ev.get("type") in ("done", "error"):
                # done 之后还有 finally 落盘，不提前 break；等流自然结束
                pass
    ws_ev = next((e for e in events if e.get("type") == "workspace"), {})
    return events, ws_ev


def context_path(workspace, session_id):
    return os.path.join(workspace, ".dsone", "sessions", session_id, "context.json")


def main():
    root = os.path.join(tempfile.gettempdir(), "dsone_e2e_ws")
    os.makedirs(os.path.join(root, ".dsone", "sessions"), exist_ok=True)
    print("workspace:", root)

    cfg = api("/api/config")
    sys_prompt = (cfg.get("prompts") or {}).get("system_prompt") or "You are a helpful assistant."
    print("system_prompt len:", len(sys_prompt))

    base_msgs = [{"id": "sys", "role": "system", "content": sys_prompt,
                  "include_in_context": True}]
    q1 = ("请调用 run_bash 工具执行命令 `echo DSONE_TRACE_OK_2026`，"
          "拿到真实返回后只用一句话告诉我 stdout 是什么。不要凭猜测回答。")
    t0 = time.time()
    ev1, ws1 = chat(base_msgs + [{"id": "u1", "role": "user", "content": q1,
                                  "include_in_context": True}], root)
    kinds1 = {}
    for e in ev1:
        kinds1[e.get("type")] = kinds1.get(e.get("type"), 0) + 1
    print("round1 %.1fs" % (time.time() - t0), "events:", kinds1)
    for e in ev1:
        if e.get("type") == "error":
            print("  round1 error:", str(e.get("message"))[:300])
    sid = ws1.get("session") or ws1.get("name")
    print("session:", sid)
    cp = context_path(root, sid)
    print("context exists:", os.path.isfile(cp), cp)

    if not os.path.isfile(cp):
        print("!! 没有 context.json，检查 workspace 事件：", ws1)
        return 1
    obj = json.load(open(cp, encoding="utf-8"))
    msgs = obj.get("messages") or []
    tool_msgs = [m for m in msgs if m.get("role") == "tool"]
    tc_msgs = [m for m in msgs if m.get("tool_calls")]
    print("context messages:", len(msgs), "| tool:", len(tool_msgs),
          "| assistant(tool_calls):", len(tc_msgs))
    ok1 = bool(tool_msgs and tc_msgs)
    print("PASS 轨迹落盘:", ok1)
    if tool_msgs:
        print("  sample tool content:", tool_msgs[0].get("content", "")[:160])
        print("  ids:", [m.get("id") for m in msgs[-4:]])

    # ---- 第二轮：把落盘历史原样带回，确认服务端真的把 tool 消息发给模型 ----
    q2 = ("上一轮那条命令的 stdout 原文是什么？只回答输出内容，不要重新执行命令。")
    payload2 = list(msgs) + [{"id": "u2", "role": "user", "content": q2,
                              "include_in_context": True}]
    t1 = time.time()
    ev2, ws2 = chat(payload2, root)
    kinds2 = {}
    for e in ev2:
        kinds2[e.get("type")] = kinds2.get(e.get("type"), 0) + 1
    print("round2 %.1fs" % (time.time() - t1), "events:", kinds2)
    for e in ev2:
        if e.get("type") == "error":
            print("  round2 error:", str(e.get("message"))[:300])
    print("  context tool_history:",
          next((e.get("tool_history") for e in ev2 if e.get("type") == "context"), None))
    usage = next((e.get("usage") for e in ev2 if e.get("type") == "usage"), None)
    print("  usage.cache:", (usage or {}).get("cache"))

    # 直接读本轮 SSE 里推出的 llm_call 条目（/api/llm_log 是「新的在前」，
    # 用接口取末尾会拿到最旧那条，容易误判）
    call_entries = [
        e["entry"] for e in ev2
        if e.get("type") == "llm_log"
        and (e.get("entry") or {}).get("kind") == "llm_call"
        and (e.get("entry") or {}).get("messages")
    ]
    roles = [m.get("role") for m in (call_entries[0].get("messages") or [])] \
        if call_entries else []
    print("round2 llm_call roles:", roles)
    ok2 = "tool" in roles
    print("PASS 下一轮请求带 tool 消息:", ok2)
    if call_entries:
        tmsg = next((m for m in call_entries[0]["messages"]
                     if m.get("role") == "tool"), {})
        print("  tool content:", str(tmsg.get("content", ""))[:180])
        print("  tool_call_id:", tmsg.get("tool_call_id"))

    # 模型是否真的引用了上一轮 stdout
    answer = "".join(e.get("content", "") for e in ev2 if e.get("type") == "delta")
    print("round2 answer:", repr(answer[:220]))
    ok3 = "DSONE_TRACE_OK_2026" in answer
    print("PASS 模型引用上轮 stdout:", ok3)

    return 0 if (ok1 and ok2) else 1


if __name__ == "__main__":
    sys.exit(main())
