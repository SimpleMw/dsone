"""
端到端冒烟测试：需要真实的 llama-server（默认 127.0.0.1:5757）与本项目服务
（默认 127.0.0.1:8080）均在运行状态。

用法：
    # 1. 启动模型服务（llama-server，挂在某个模型上，例如 iq3s-128k）
    # 2. 启动本项目服务
    python main.py
    # 3. 运行冒烟（用 localkb 等装了 smolagents 的环境）
    python scripts/smoke_e2e.py --model iq3s-128k

覆盖四条真实路径：
    A. /api/chat            普通流式对话（含 context 事件）
    B. /api/plan            任务拆分（模型自己拆，输出 group 批次）
    C. /api/tasks           SSE 逐任务执行（含累积上下文）
    D. /api/chat + use_tools Agent bash 工具循环（模型自主调用）
    E. Agent 痕迹           思考过程 + 工具轨迹按消息 id 落盘 / 回放
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.request
import urllib.parse

BASE = "http://127.0.0.1:8080"
CTX_CFG = {
    "strategy": "truncate",
    "truncate": {"max_history_turns": 40, "max_history_tokens": 16000, "reserve_response_tokens": 2048},
}


def opener():
    # 本机地址必须绕代理，否则 127.0.0.1 也会被送去代理导致 502
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def post_json(path: str, payload: dict, timeout: int = 300) -> dict:
    req = urllib.request.Request(
        BASE + path,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
    )
    return json.loads(opener().open(req, timeout=timeout).read())


def read_sse(resp, timeout: int = 600):
    """逐条 yield SSE data: JSON 事件。"""
    buf = ""
    for raw in resp:
        buf += raw.decode("utf-8", "replace")
        while "\n\n" in buf:
            block, buf = buf.split("\n\n", 1)
            for line in block.splitlines():
                if line.startswith("data:"):
                    try:
                        yield json.loads(line[5:].strip())
                    except json.JSONDecodeError:
                        pass


def smoke_chat(model: str, api_base: str, api_key: str) -> None:
    print("\n=== A. /api/chat 普通流式对话 ===")
    req = urllib.request.Request(
        BASE + "/api/chat",
        data=json.dumps({
            "messages": [{"id": "m1", "role": "user", "content": "用一句话介绍你自己",
                          "include_in_context": True}],
            "model": model, "api_base": api_base, "api_key": api_key,
            "max_tokens": 128, "temperature": 0.7, "context_config": CTX_CFG,
        }).encode(),
        headers={"Content-Type": "application/json", "X-Request-Id": "smoke-chat"},
    )
    text, ctx = "", None
    for ev in read_sse(opener().open(req, timeout=300)):
        if ev.get("type") == "delta":
            text += ev.get("content", "")
        elif ev.get("type") == "context":
            ctx = ev
        elif ev.get("type") == "error":
            raise AssertionError(f"chat 出错: {ev}")
    assert text.strip(), "chat 回复为空"
    assert ctx is not None, "缺少 context 事件"
    print(f"PASS 回复 {len(text)} 字 | context: strategy={ctx.get('strategy')} "
          f"managed_turns={ctx.get('managed_turns')} excluded={ctx.get('excluded')}")


def smoke_plan_and_tasks(model: str, api_base: str, api_key: str) -> None:
    print("\n=== B. /api/plan 任务拆分 ===")
    data = post_json("/api/plan", {
        "prompt": "帮我调研本地大模型推理框架，并写一份对比小结",
        "messages": [], "model": model, "api_base": api_base, "api_key": api_key,
    })
    tasks = data.get("tasks", [])
    assert data.get("ok") and tasks, f"规划失败: {data}"
    for i, t in enumerate(tasks, 1):
        print(f"  {i}. [group={t.get('group')}] {t.get('title')}")
    groups = [t.get("group") for t in tasks]
    assert all(isinstance(g, int) for g in groups), "group 必须是整数"
    print(f"PASS {len(tasks)} 个任务, groups={groups}")

    print("\n=== C. /api/tasks 逐任务执行（只跑前 2 个）===")
    req = urllib.request.Request(
        BASE + "/api/tasks",
        data=json.dumps({
            "prompt": "帮我调研本地大模型推理框架，并写一份对比小结",
            "tasks": tasks[:2], "messages": [], "workspace": None,
            "max_tokens": 200, "temperature": 0.7,
            "model": model, "api_base": api_base, "api_key": api_key,
            "context_config": CTX_CFG,
        }).encode(),
        headers={"Content-Type": "application/json", "X-Request-Id": "smoke-tasks"},
    )
    done = 0
    for ev in read_sse(opener().open(req, timeout=600)):
        t = ev.get("type")
        if t == "task_done":
            done += 1
            print(f"  task_done idx={ev.get('index')} len={len(ev.get('content') or '')}")
        elif t == "error":
            raise AssertionError(f"tasks 出错: {ev}")
    assert done == min(2, len(tasks)), f"期望完成 {min(2, len(tasks))} 个任务，实际 {done}"
    print(f"PASS 完成 {done} 个任务")


def smoke_agent_bash(model: str, api_base: str, api_key: str) -> None:
    print("\n=== D. Agent bash 工具循环 ===")
    req = urllib.request.Request(
        BASE + "/api/chat",
        data=json.dumps({
            "messages": [{"id": "m1", "role": "user",
                          "content": "请用 bash 查看当前工作目录下有哪些文件，然后告诉我有几个",
                          "include_in_context": True}],
            "model": model, "api_base": api_base, "api_key": api_key,
            "max_tokens": 512, "temperature": 0.7, "use_tools": True,
            "context_config": CTX_CFG,
        }).encode(),
        headers={"Content-Type": "application/json", "X-Request-Id": "smoke-agent"},
    )
    text, calls, results = "", [], []
    for ev in read_sse(opener().open(req, timeout=300)):
        t = ev.get("type")
        if t == "delta":
            text += ev.get("content", "")
        elif t == "tool_call":
            calls.append(ev)
            print(f"  tool_call: {ev.get('name')} {ev.get('arguments')}")
        elif t == "tool_result":
            results.append(ev)
            r = json.loads(ev.get("result") or "{}")
            print(f"  tool_result ok={ev.get('ok')} exit={r.get('exit_code')}")
        elif t == "error":
            raise AssertionError(f"agent 出错: {ev}")
    assert calls, "模型没有调用 bash 工具"
    assert results and all(r.get("ok") for r in results), "工具执行失败"
    assert text.strip(), "最终回复为空"
    print(f"PASS {len(calls)} 次工具调用, 最终回复 {len(text)} 字")


def smoke_agent_trace(model: str, api_base: str, api_key: str) -> None:
    print("\n=== E. Agent 痕迹（思考 + 工具轨迹，按消息 id 关联） ===")
    req = urllib.request.Request(
        BASE + "/api/chat",
        data=json.dumps({
            "messages": [{"id": "m1", "role": "user",
                          "content": "在当前目录下建一个子目录 trace_probe，写入 hello.txt 内容 hi，然后列出该目录",
                          "include_in_context": True}],
            "model": model, "api_base": api_base, "api_key": api_key,
            "max_tokens": 400, "temperature": 0.7, "use_tools": True,
            "context_config": CTX_CFG,
        }).encode(),
        headers={"Content-Type": "application/json", "X-Request-Id": "smoke-trace"},
    )
    ws_path, assistant_id, reasoning, tools = None, None, "", []
    for ev in read_sse(opener().open(req, timeout=600)):
        t = ev.get("type")
        if t == "workspace":
            ws_path = ev.get("path")
        elif t == "assistant_id":
            assistant_id = ev.get("id")
        elif t == "reasoning":
            reasoning += ev.get("content", "")
        elif t == "tool_call":
            tools.append(ev)
        elif t == "error":
            raise AssertionError(f"trace 任务出错: {ev}")
    assert ws_path and assistant_id, "缺少 workspace / assistant_id"
    assert tools, "没有工具调用"

    # 痕迹文件按 assistant 消息 id 落盘
    hist_path = os.path.join(ws_path, "agent-history.json")
    assert os.path.isfile(hist_path), f"痕迹文件不存在: {hist_path}"
    hist = json.load(open(hist_path, encoding="utf-8"))
    entry = hist["by_message"].get(assistant_id)
    assert entry and entry.get("tools"), "痕迹文件里没有该消息的工具记录"
    assert len(entry["tools"]) == len(tools), "痕迹工具数与实际不符"
    first = entry["tools"][0]
    assert first.get("ok") is True and first.get("command"), f"痕迹字段不完整: {first}"
    print(f"PASS 痕迹落盘：{len(entry['tools'])} 条工具记录（含 command/ok/exit/耗时）")

    # context.json 的 assistant 消息 id 与痕迹键一致（刷新后能对上）
    ctx = json.load(open(os.path.join(ws_path, "context.json"), encoding="utf-8"))
    aids = [m.get("id") for m in ctx["messages"] if m.get("role") == "assistant"]
    assert assistant_id in aids, "context 里的 assistant id 与痕迹键不一致"

    # 回放接口
    data = json.loads(opener().open(
        BASE + "/api/agent_history?workspace=" + urllib.parse.quote(ws_path),
        timeout=30).read())
    assert data.get("ok") and assistant_id in data["history"]["by_message"], "回放接口数据不符"
    print("PASS 刷新回放：/api/agent_history 按消息 id 可取回痕迹")


def main() -> int:
    ap = argparse.ArgumentParser(description="dsone 端到端冒烟测试")
    ap.add_argument("--model", default="iq3s-128k", help="llama-server 上已加载的模型 id")
    ap.add_argument("--api-base", default="http://127.0.0.1:5757/v1")
    ap.add_argument("--api-key", default="localkb")
    ap.add_argument("--skip-agent", action="store_true", help="跳过 bash 工具测试")
    ap.add_argument("--skip-trace", action="store_true", help="跳过痕迹落盘测试")
    args = ap.parse_args()

    smoke_chat(args.model, args.api_base, args.api_key)
    smoke_plan_and_tasks(args.model, args.api_base, args.api_key)
    if not args.skip_agent:
        smoke_agent_bash(args.model, args.api_base, args.api_key)
    if not args.skip_trace:
        smoke_agent_trace(args.model, args.api_base, args.api_key)
    print("\n端到端冒烟全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
