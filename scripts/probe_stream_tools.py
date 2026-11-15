"""多轮试探，直到抓到 run_tasks 的流式 tool_call 分片结构。"""
import json
import urllib.request

TOOLS = [{
    "type": "function",
    "function": {
        "name": "run_tasks",
        "description": "把可并行的多个子任务一次性提交执行",
        "parameters": {
            "type": "object",
            "properties": {"tasks": {"type": "array", "items": {"type": "object",
                "properties": {"title": {"type": "string"},
                               "instruction": {"type": "string"},
                               "group": {"type": "integer"}},
                "required": ["title", "instruction"]}}},
            "required": ["tasks"],
        },
    },
}]

PROMPTS = [
    "请调用 run_tasks 工具，把这两个任务并行执行：任务一标题'自我介绍'指令'用100字介绍你自己'，任务二标题'黑洞'指令'用100字说明黑洞如何形成'。",
    "帮我把下面两件事分别做完：1) 列出Python的三个特点；2) 列出Java的三个特点。请使用 run_tasks 工具拆分执行。",
    "先介绍一下你自己，再给我讲讲黑洞是怎么形成的",
]


def run(prompt):
    body = {
        "model": "xxs-128k",
        "messages": [
            {"role": "system", "content": "你是助手，可以使用 run_tasks 工具拆分并行任务。"},
            {"role": "user", "content": prompt},
        ],
        "stream": True, "temperature": 0.3, "max_tokens": 400,
        "chat_template_kwargs": {"enable_thinking": False},
        "tools": TOOLS, "tool_choice": "auto",
    }
    req = urllib.request.Request(
        "http://127.0.0.1:5757/v1/chat/completions",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
    )
    events = []
    with urllib.request.urlopen(req, timeout=180) as resp:
        buf = b""
        while True:
            c = resp.read(4096)
            if not c:
                break
            buf += c
            while b"\n\n" in buf:
                block, buf = buf.split(b"\n\n", 1)
                for line in block.decode("utf-8", "replace").split("\n"):
                    if not line.startswith("data:"):
                        continue
                    payload = line[5:].strip()
                    if payload == "[DONE]":
                        continue
                    try:
                        events.append(json.loads(payload))
                    except ValueError:
                        pass
    return events


for p in PROMPTS:
    print("=" * 20, "PROMPT:", p[:36])
    evs = run(p)
    tool_chunks = []
    finish = None
    content_len = 0
    for o in evs:
        ch = (o.get("choices") or [{}])[0]
        d = ch.get("delta") or {}
        if d.get("content"):
            content_len += len(d["content"])
        for tc in (d.get("tool_calls") or []):
            tool_chunks.append(tc)
        if ch.get("finish_reason"):
            finish = ch["finish_reason"]
    print("  content chars:", content_len, "| finish:", finish,
          "| tool_call chunks:", len(tool_chunks))
    if tool_chunks:
        for tc in tool_chunks[:8]:
            print("   ", json.dumps(tc, ensure_ascii=False)[:220])
        break
    print("   (本轮未触发工具调用，换下一个问法)")
