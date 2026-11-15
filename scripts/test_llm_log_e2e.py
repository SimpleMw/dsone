"""端到端验证：普通对话 + Agent 工具对话的 llm 日志面板数据流。"""
import json
import sys
import urllib.request

BASE = "http://127.0.0.1:8090"
PROXY = urllib.request.ProxyHandler({})
opener = urllib.request.build_opener(PROXY)


def post(path, obj, stream=False, timeout=300):
    req = urllib.request.Request(
        BASE + path,
        data=json.dumps(obj).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    resp = opener.open(req, timeout=timeout)
    if not stream:
        return json.loads(resp.read().decode("utf-8"))
    events = []
    buf = b""
    while True:
        chunk = resp.read(4096)
        if not chunk:
            break
        buf += chunk
        while b"\n\n" in buf:
            block, buf = buf.split(b"\n\n", 1)
            for line in block.decode("utf-8").split("\n"):
                if line.startswith("data:"):
                    try:
                        events.append(json.loads(line[5:].strip()))
                    except ValueError:
                        pass
    return events


def get(path):
    return json.loads(opener.open(BASE + path, timeout=30).read().decode("utf-8"))


def run_chat(label, prompt, use_tools, model=None):
    print(f"\n===== {label}（use_tools={use_tools}, model={model or '默认(qwen38-27b-pi-vl)'}）=====")
    body = {
        "messages": [{"role": "user", "content": prompt}],
        "use_tools": use_tools,
        "max_tokens": 256,
        "temperature": 0.3,
    }
    if model:
        body["model"] = model
    events = post("/api/chat", body, stream=True)
    kinds = {}
    log_kinds = {}
    for e in events:
        t = e.get("type")
        kinds[t] = kinds.get(t, 0) + 1
        if t == "llm_log":
            k = e["entry"].get("kind")
            log_kinds[k] = log_kinds.get(k, 0) + 1
    print("SSE 事件统计:", json.dumps(kinds, ensure_ascii=False))
    print("其中 llm_log 条目:", json.dumps(log_kinds, ensure_ascii=False))
    # 打印 llm_log 条目的关键字段，肉眼检查结构
    for e in events:
        if e.get("type") != "llm_log":
            continue
        en = e["entry"]
        k = en.get("kind")
        if k == "request":
            print(f"  [request] mode={en.get('mode')} model={en.get('model')} tools={en.get('tools')}")
        elif k == "llm_call":
            print(f"  [llm_call] round={en.get('round')} task_index={en.get('task_index')} "
                  f"messages={len(en.get('messages') or [])} params={en.get('params')}")
        elif k == "llm_response":
            tcs = en.get("tool_calls") or []
            print(f"  [llm_response] round={en.get('round')} task_index={en.get('task_index')} "
                  f"finish={en.get('finish_reason')} dur={en.get('duration_ms')}ms "
                  f"content={len(en.get('content') or '')}chars tool_calls={len(tcs)} "
                  f"error={en.get('error') or '-'}")
        elif k == "tool_exec":
            print(f"  [tool_exec] {en.get('name')} status={en.get('status')} ok={en.get('ok')} "
                  f"cmd={(en.get('command') or '')[:60]!r} dur={en.get('duration_ms')}ms "
                  f"exit={en.get('exit_code')}")
        elif k == "context":
            print(f"  [context] {json.dumps(en.get('info'), ensure_ascii=False)[:120]}")
        elif k == "agent_end":
            print(f"  [agent_end] reason={en.get('reason')}")
    return events


# 1) 普通对话（不走工具）
run_chat("普通对话", "用一句话介绍你自己。", use_tools=False)

# 2) Agent 工具对话（应触发 run_bash，形成循环）
run_chat("Agent 工具对话",
         "请使用 run_bash 工具执行命令，列出当前目录下的文件，然后告诉我有几个文件。",
         use_tools=True)

# 3) Agent 拆分对话（触发 run_tasks → 子任务各自再跑 agent loop，日志带 task_index）
run_chat("Agent 拆分对话",
         "这个需求请用 run_tasks 拆成两个子任务执行：①列出当前目录文件；②查看 config.json 的大小。",
         use_tools=True)

# 3) 查看快照接口（模拟“刷新页面后回看”）
snap = get("/api/llm_log?limit=50")
print("\n===== GET /api/llm_log =====")
print("max =", snap.get("max"), "，条目数 =", len(snap.get("entries") or []))
firsts = [(e.get("kind"), e.get("request_id", "")[:8], e.get("round")) for e in snap["entries"][:8]]
print("最新 8 条（新→旧）:", firsts)
reqs = [e for e in snap["entries"] if e.get("kind") == "request"]
print("请求组数:", len(reqs), "，各请求 mode:", [r.get("mode") for r in reqs])

# 4) 清空
clr = post("/api/llm_log/clear", {})
after = get("/api/llm_log")
print("\n清空后条目数:", len(after.get("entries") or []), "（clear 返回:", clr, "）")
print("\nALL DONE")
