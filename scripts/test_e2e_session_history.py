"""端到端（8099 临时实例，新代码，真实 bonsai-27b）：

  A) 用户消息在 SSE 流刚开始（模型还在生成）时就已落盘；同会话第二个
     请求被 409 拒绝，且被拒绝的 user 消息不落盘；流结束后锁可释放。
  B) agent 模式跑一次 echo 后，context.json 的 role=tool 消息带
     call_id / _history（含绝对路径与命令），并能按 _history 从
     agent-history.json 精确取回完整 stdout。

只写系统临时目录下的独立工作空间，不碰真实默认工作空间。
"""
from __future__ import annotations

import glob
import json
import os
import sys
import tempfile
import time
import urllib.error
import urllib.request

PORT = int(os.environ.get("CHAT_PORT", "8099"))
BASE = f"http://127.0.0.1:{PORT}"
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
PASS = 0
FAIL = 0


def ok(cond, label):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  PASS", label)
    else:
        FAIL += 1
        print("  FAIL", label)


def api(path, payload=None, timeout=30):
    req = (urllib.request.Request(BASE + path, method="GET") if payload is None
           else urllib.request.Request(
               BASE + path, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
               headers={"Content-Type": "application/json"}, method="POST"))
    with OPENER.open(req, timeout=timeout) as r:
        return json.load(r)


def open_stream(payload, timeout=180):
    req = urllib.request.Request(
        BASE + "/api/chat",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json",
                 "X-Request-Id": "e2ehist-%d" % int(time.time() * 1000)},
        method="POST")
    r = OPENER.open(req, timeout=timeout)
    return r, iter(r)


def next_events(it, stop_types, max_lines=400):
    events = []
    for _ in range(max_lines):
        try:
            raw = next(it)
        except StopIteration:
            break
        line = raw.decode("utf-8", "replace").strip()
        if not line.startswith("data: "):
            continue
        try:
            ev = json.loads(line[6:])
        except ValueError:
            continue
        events.append(ev)
        if ev.get("type") in stop_types:
            break
    return events


def ctx_path(root, sid):
    return os.path.join(root, ".dsone", "sessions", str(sid), "context.json")


def read_msgs(root, sid):
    p = ctx_path(root, sid)
    if not os.path.isfile(p):
        return []
    try:
        return (json.load(open(p, encoding="utf-8")).get("messages") or [])
    except (OSError, ValueError):
        return []


def base_payload(root, messages, **kw):
    p = {"messages": messages, "project": root, "workspace": root,
         "use_tools": False, "use_mcp": False, "use_skills": False,
         "max_tokens": 512, "temperature": 0.2}
    p.update(kw)
    return p


def main():
    root = os.path.join(tempfile.gettempdir(), "dsone_e2e_lookup")
    os.makedirs(os.path.join(root, ".dsone", "sessions"), exist_ok=True)
    print("workspace:", root)

    cfg = api("/api/config")
    sys_prompt = (cfg.get("prompts") or {}).get("system_prompt") or "You are a helpful assistant."
    print("system len:", len(sys_prompt), "| tool_history:",
          (cfg.get("context") or {}).get("tool_history"))

    SYS = {"id": "sys", "role": "system", "content": sys_prompt,
           "include_in_context": True}

    # ---------------- A：即时落盘 + 并发互斥 ----------------
    print("\n== A. 用户消息即时落盘 / 同会话互斥 ==")
    long_user = {"id": "u-immediate", "role": "user",
                 "content": "请写一篇关于秋天的长文，至少 800 字，分五个段落慢慢写。",
                 "include_in_context": True}
    r1, it1 = open_stream(base_payload(root, [SYS, long_user], max_tokens=1024))
    early = next_events(it1, {"assistant_id"})
    sid = next((e.get("session") for e in early if e.get("type") == "workspace"), None)
    ok(bool(sid), "收到 workspace 事件（会话已建立）")
    ok(any(e.get("type") == "assistant_id" for e in early), "流已开始（模型尚未生成完）")
    ms_early = read_msgs(root, sid)
    print("  此时磁盘消息:", [(m.get("role"), str(m.get("id"))[:20]) for m in ms_early])
    ok(any(m.get("id") == "u-immediate" for m in ms_early),
       "用户消息在流进行中已落盘（不等 bash / 不等 done）")
    ok(not any(m.get("role") == "assistant" for m in ms_early),
       "此刻还没写最终 assistant（证明确实是入口落盘，不是 finally）")
    ok(bool(ms_early) and ms_early[0].get("role") == "system",
       "新会话 system 仍在第一条（L0 前缀不破）")

    # 同一会话再发一轮 → 服务端应 409
    second_user = {"id": "u-should-not-persist", "role": "user",
                   "content": "你好", "include_in_context": True}
    payload2 = base_payload(root, [SYS, long_user, second_user],
                            session=sid, max_tokens=16)
    code = None
    try:
        rr, _ = open_stream(payload2, timeout=30)
        rr.close()
        code = 200
    except urllib.error.HTTPError as e:
        code = e.code
        print("  第二个请求 HTTP", code, e.read()[:120].decode("utf-8", "replace"))
    ok(code == 409, "同会话并发请求被 409 拒绝")
    ok(not any(m.get("id") == "u-should-not-persist" for m in read_msgs(root, sid)),
       "被拒绝的 user 消息没有落盘（互斥判定早于落盘）")

    # 结束第一条流，锁应释放
    try:
        r1.close()
    except Exception:
        pass
    released = False
    for i in range(12):
        time.sleep(0.4)
        try:
            r3, _ = open_stream(base_payload(root, [SYS, {
                "id": "u-after-release", "role": "user", "content": "说 OK",
                "include_in_context": True}], session=sid, max_tokens=1),
                timeout=30)
            r3.close()
            released = True
            break
        except urllib.error.HTTPError as e:
            if e.code != 409:
                released = True
                break
        except Exception:
            pass
    ok(released, "第一条流结束后锁已释放，可继续发送")

    # ---------------- B：_history 可检索 ----------------
    print("\n== B. context.json 的 call_id / _history 与全文取回 ==")
    tool_msgs = []
    sid_b = None
    for attempt in range(2):
        ask = {"id": "u-echo-%d" % attempt, "role": "user",
               "content": "请执行这条命令：echo DSONE_HIST_LOOKUP_OK，然后告诉我输出是什么。",
               "include_in_context": True}
        try:
            rb, itb = open_stream(base_payload(
                root, [SYS, ask], use_tools=True, max_tokens=384), timeout=240)
            evb = next_events(itb, {"done", "error"}, max_lines=2000)
            sid_b = next((e.get("session") for e in evb if e.get("type") == "workspace"), None)
            try:
                rb.close()
            except Exception:
                pass
            print("  attempt", attempt + 1, "events:",
                  [e.get("type") for e in evb][-8:])
            for e in evb:
                if e.get("type") == "error":
                    print("  后端 error:", str(e.get("message") or "")[:160])
        except Exception as e:
            print("  attempt", attempt + 1, "ERR", type(e).__name__, str(e)[:100])
            continue
        if not sid_b:
            cands = sorted(glob.glob(os.path.join(root, ".dsone", "sessions",
                                                  "*", "context.json")),
                           key=os.path.getmtime)
            if cands:
                sid_b = os.path.basename(os.path.dirname(cands[-1]))
        # finally 落盘可能比客户端关闭稍晚，轮询等轨迹出现
        for _ in range(20):
            ms_b = read_msgs(root, sid_b)
            tool_msgs = [m for m in ms_b if m.get("role") == "tool"]
            if tool_msgs:
                break
            time.sleep(0.3)
        if tool_msgs:
            break
    ok(bool(tool_msgs), "agent 轮产生了 role=tool 历史消息")

    if tool_msgs:
        t = tool_msgs[-1]
        cid = t.get("tool_call_id")
        ok(bool(t.get("call_id")) and t.get("call_id") == cid,
           "context.json 顶层 call_id 与 tool_call_id 一致")
        try:
            body = json.loads(t.get("content") or "{}")
        except ValueError:
            body = {}
        h = body.get("_history") or {}
        ok(h.get("call_id") == cid, "_history.call_id 可定位那次 run_bash")
        ok(bool(h.get("msg_id")), "_history.msg_id 指向 by_message 键")
        ok(os.path.isfile(str(h.get("file") or "")), "_history.file 是真实存在的绝对路径")
        ok("echo" in str(h.get("command") or ""), "_history.command 记录了当时命令")
        # 按 _history 精确取回全文（模拟提示词里给模型的取回路径）
        full_stdout = ""
        try:
            hist = json.load(open(h["file"], encoding="utf-8"))
            rec = next(x for x in (hist.get("by_message", {}).get(h["msg_id"], {})
                                   .get("tools") or [])
                       if x.get("call_id") == cid)
            full_stdout = rec.get("stdout") or ""
        except Exception as e:
            print("  取回失败:", type(e).__name__, str(e)[:120])
        ok("DSONE_HIST_LOOKUP_OK" in full_stdout,
           "按 call_id 从 agent-history.json 取回了完整 stdout")
        ok("DSONE_HIST_LOOKUP_OK" in str(t.get("content") or "")
           or "DSONE_HIST_LOOKUP_OK" in full_stdout,
           "紧凑结果与全文可互相印证")

    print()
    print("=" * 46)
    print(f"PASS={PASS}  FAIL={FAIL}")
    print("=" * 46)
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
