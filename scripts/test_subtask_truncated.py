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

# ---------- split_records 的 seq（回放切块归位的依据） ----------
# 一轮里模型可能连续调两次 run_tasks：两批子任务的 seq 必须不同、批内相同，
# 否则落盘排序与前端切块都会把两批混在一起（用户反馈的"明细没跟随轮次"）。
records: list = []
agent_loop.run_agent_loop = fake_loop
try:
    for expect_seq in (0, 1):
        agent_loop.run_subtasks(
            [{"title": "任务甲", "instruction": "详细介绍甲"},
             {"title": "任务乙", "instruction": "详细介绍乙"}],
            base_messages=[{"role": "user", "content": "原始需求"}],
            model=object(), config=None, temperature=0.7, max_tokens=256,
            stop_event=threading.Event(), task_stops={}, sse=sse,
            bash_cfg={"enabled": False}, cwd=None, request_prompt="原始需求",
            request_id="req-seq",
            split_records=records, split_seq=expect_seq,
        )
except Exception as e:  # noqa: BLE001
    fails.append(f"带 split_records 的调用抛异常: {e}")
finally:
    agent_loop.run_agent_loop = orig

seqs = sorted({r.get("seq") for r in records})
if len(records) != 4:
    fails.append(f"split_records 条数 {len(records)} != 4")
if seqs != [0, 1]:
    fails.append(f"两批 seq 应为 [0, 1]，实际 {seqs}")
# 同一批内 seq 必须一致（前端按 seq 切块，批内不一致会把一批拆成两块）
for sq in (0, 1):
    n = len([r for r in records if r.get("seq") == sq])
    if n != 2:
        fails.append(f"seq={sq} 的记录数 {n} != 2（批内 seq 不一致）")
# 每条记录都要有 group / index / 消息 id：落盘排序键与前端配对都靠它们
for r in records:
    for k in ("group", "index", "user_msg_id", "msg_id", "title"):
        if k not in r:
            fails.append(f"split_record 缺字段 {k}: {r}")
            break
# 落盘排序键 (seq, group, index)：两批不得交错
order = [(r.get("seq", 0), r.get("group", 1), r.get("index", 0)) for r in records]
if order != sorted(order):
    fails.append(f"落盘排序键非递增: {order}")
print("split_records seq:", seqs, "条数:", len(records))

print("\n" + ("全部通过 ✅" if not fails else f"失败: {fails} ❌"))
sys.exit(1 if fails else 0)
