# 临时测试：run_subtasks 的 task_done 带 truncated 标记（子任务续写后仍截断）
import sys
import os
import threading

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app import agent_loop

events = []


def sse(obj):
    events.append(obj)


# 假 run_agent_loop：回填 result_meta，模拟"自动续写 3 轮后仍被截断"
def fake_loop(messages, **kwargs):
    meta = kwargs.get("result_meta")
    if isinstance(meta, dict):
        meta["truncated"] = True
        meta["continue_rounds"] = 3
    return "子任务答案"


orig = agent_loop.run_agent_loop
agent_loop.run_agent_loop = fake_loop
try:
    result = agent_loop.run_subtasks(
        [{"title": "任务甲", "instruction": "详细介绍甲"},
         {"title": "任务乙", "instruction": "详细介绍乙"}],
        base_messages=[{"role": "user", "content": "原始需求"}],
        model=object(), config=None, temperature=0.7, max_tokens=256,
        stop_event=threading.Event(), task_stops={}, sse=sse,
        bash_cfg={"enabled": False}, cwd=None, request_prompt="原始需求",
        request_id="req-test",
    )
finally:
    agent_loop.run_agent_loop = orig

done = [e for e in events if e["type"] == "task_done"]
plan = next((e for e in events if e["type"] == "tasks_plan"), None)

print("tasks_plan 任务数:", len(plan["tasks"]) if plan else 0)
print("task_done 事件:")
for d in done:
    print("  ", {k: d.get(k) for k in ("index", "stopped", "truncated")})

fails = []
if len(done) != 2:
    fails.append(f"task_done 数量 {len(done)} != 2")
if not all(d.get("truncated") is True for d in done):
    fails.append("存在未带 truncated=True 的 task_done")
if not all(d.get("content") == "子任务答案" for d in done):
    fails.append("task_done content 不正确")
if not result.get("ok"):
    fails.append(f"工具结果不 ok: {result}")

print("\n" + ("全部通过 ✅" if not fails else f"失败: {fails} ❌"))
sys.exit(1 if fails else 0)
