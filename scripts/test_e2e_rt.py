# e2e：真实模型跑 run_tasks，验证 need_summary 跳过汇总 / 默认汇总两条路
import json
import sys
import urllib.request

BASE = "http://127.0.0.1:4466"
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def post_chat(prompt, use_tools=True, model="bonsai-27b"):
    req = urllib.request.Request(
        BASE + "/api/chat",
        data=json.dumps({
            "messages": [{"role": "user", "content": prompt}],
            "use_tools": use_tools,
            "model": model,
            "max_tokens": 400,
            "temperature": 0.3,
        }).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    resp = opener.open(req, timeout=600)
    buf = b""
    kinds = {}
    deltas = []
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
                    ti = e["entry"].get("task_index")
                    key = f"llm_log:{k}" + (f"#{ti}" if ti is not None else "(父)")
                    kinds[key] = kinds.get(key, 0) + 1
                else:
                    key = t + (f"#{e.get('task_index')}" if e.get("task_index") is not None else "")
                    kinds[key] = kinds.get(key, 0) + 1
                    if t == "delta" and "task_index" not in e:
                        deltas.append(e.get("content", ""))
    return kinds, "".join(deltas)


def report(label, kinds, answer):
    print(f"\n===== {label} =====")
    print("事件统计:", json.dumps(kinds, ensure_ascii=False, sort_keys=True))
    print(f"主气泡答案（{len(answer)} 字符）: {answer[:300]!r}")
    rt_done = kinds.get("tool_result", 0)
    print("run_tasks 是否执行:", "是" if any(k.startswith("llm_log:tool_exec") for k in kinds) else "否")


if __name__ == "__main__":
    which = sys.argv[1] if len(sys.argv) > 1 else "no-summary"
    if which == "no-summary":
        prompt = ("这是一个必须拆分的复合任务，请调用 run_tasks 工具分别完成以下三个"
                  "彼此独立的子任务，每个子任务用一句话回答：1. 太阳系最大的行星是什么；"
                  "2. 离太阳最近的行星是什么；3. 地球唯一的天然卫星是什么。"
                  "三个答案彼此独立、不需要综合汇总，请把 need_summary 设为 false。"
                  "不要自己直接回答，必须走 run_tasks。")
        label = "e2e-A：三个独立子任务（期望 need_summary=false，跳过汇总）"
    else:
        prompt = ("请调用 run_tasks 工具把“对比 Python 与 Go 的并发编程差异”拆成两个子任务："
                  "1. 分析 Python 的并发模型（GIL、asyncio、多进程）；"
                  "2. 分析 Go 的并发模型（goroutine、channel）。"
                  "两个子任务完成后需要综合对比并给出选型建议，need_summary 保持 true。")
        label = "e2e-B：对比分析（期望 need_summary=true，汇总轮照跑）"
    kinds, answer = post_chat(prompt)
    report(label, kinds, answer)
    with open(f"F:/project/dsone/scripts/_e2e_{which}.json", "w", encoding="utf-8") as f:
        json.dump({"kinds": kinds, "answer": answer}, f, ensure_ascii=False, indent=1)
    print("已写 scripts/_e2e_%s.json" % which)
