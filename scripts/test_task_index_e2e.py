# 复现：agent 自动拆分（run_tasks）时 task_start/task_done 是否带 task_index
# 期望（修复后）：task_start/task_done/delta 都带 task_index，前端才能路由到分栏渲染
import json
import urllib.request

BASE = "http://127.0.0.1:4466"
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

PROMPT = "介绍下你自己，同时介绍下什么是小孔成像 创建两个任务给结果"


def post_chat():
    req = urllib.request.Request(
        BASE + "/api/chat",
        data=json.dumps({
            "messages": [{"role": "user", "content": PROMPT}],
            "use_tools": True,
        }).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    resp = opener.open(req, timeout=600)
    buf = b""
    seen = {}
    while True:
        c = resp.read(4096)
        if not c:
            break
        buf += c
        while b"\n\n" in buf:
            block, buf = buf.split(b"\n\n", 1)
            for line in block.decode("utf-8").split("\n"):
                if not line.startswith("data:"):
                    continue
                try:
                    e = json.loads(line[5:].strip())
                except ValueError:
                    continue
                t = e.get("type")
                if t == "llm_log":
                    continue
                has_ti = "task_index" in e
                key = f"{t}{'(带task_index)' if has_ti else '(无task_index)'}"
                seen[key] = seen.get(key, 0) + 1
    return seen


if __name__ == "__main__":
    seen = post_chat()
    for k in sorted(seen):
        print(f"  {k} × {seen[k]}")
    ts = seen.get("task_start(带task_index)", 0)
    td = seen.get("task_done(带task_index)", 0)
    print()
    print("task_start 带 task_index:", ts > 0, f"({ts})")
    print("task_done 带 task_index:", td > 0, f"({td})")
    print("判定:", "BUG 复现（事件会被前端丢弃）" if (ts == 0 or td == 0) else "正常")
