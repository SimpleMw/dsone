# 验证提示词收紧效果：同一问句复现，期望 1 轮直接回答、不再调 run_tasks
import json
import urllib.request

BASE = "http://127.0.0.1:4466"
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

PROMPT = "介绍下你自己，同时介绍下什么是小孔成像"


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
    kinds = {}
    deltas = []
    rid = None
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
                    k = e["entry"].get("kind")
                    kinds[f"llm_log:{k}"] = kinds.get(f"llm_log:{k}", 0) + 1
                    if e["entry"].get("request_id"):
                        rid = e["entry"]["request_id"]
                else:
                    kinds[t] = kinds.get(t, 0) + 1
                    if t == "delta":
                        deltas.append(e.get("content", ""))
    return kinds, "".join(deltas), rid


if __name__ == "__main__":
    kinds, answer, rid = post_chat()
    print("事件统计:", json.dumps(kinds, ensure_ascii=False, sort_keys=True))
    print(f"request_id: {rid}")
    print(f"主气泡答案（{len(answer)} 字符）:")
    print(answer[:500])
    used = any(k.startswith("llm_log:tool_exec") for k in kinds)
    print("run_tasks 是否执行:", "是（未收紧）" if used else "否（已收紧）")
