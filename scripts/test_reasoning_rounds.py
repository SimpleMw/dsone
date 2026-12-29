"""按轮分组回归：SSE 轮号注入 / agent-history rounds 落盘 / 前后端接线。

跑法（myenv python）：
    D:/soft/miniconda/envs/myenv/python.exe scripts/test_reasoning_rounds.py

覆盖点：
  1. _attach_round 给所有展示事件带当前轮号，且不覆盖显式 round、不改原 dict；
  2. save_agent_history 的 rounds 快照可落盘、可整体替换，旧的 reasoning/tools
     单字段仍保留（老前端 / 老会话兼容）；
  3. 静态接线断言：防止后续改动把 round 注入、落盘分组、前端分组渲染拆散。
"""
from server_sources import server_code, server_ast  # noqa: E402
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app.agent_loop import _attach_round  # noqa: E402
from app import workspace  # noqa: E402
# --- app.js split helper: concatenate all split files for string-presence checks ---
_APP_JS_SPLIT_FILES = ['app-core.js', 'app-mcp.js', 'app-chat.js', 'app-tools.js', 'app-workspace.js', 'app-tasks.js', 'app-voice.js']
def _read_app_js():
    """Read all app-*.js split files and return concatenated content."""
    from pathlib import Path as _P
    _root = _P(ROOT) if not isinstance(ROOT, _P) else ROOT
    parts = []
    for _f in _APP_JS_SPLIT_FILES:
        _p = _root / "static" / _f
        if _p.exists():
            parts.append(_p.read_text(encoding="utf-8"))
    return "\n".join(parts)

PASS = 0
FAIL = 0


def eq(name, got, want):
    global PASS, FAIL
    if got == want:
        PASS += 1
    else:
        FAIL += 1
        print("FAIL: %s | got=%r want=%r" % (name, got, want))


def ok(name, cond):
    eq(name, bool(cond), True)


def read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


# ---------------- 1. SSE 轮号注入 ----------------
seen = []
holder = [0]
emit = _attach_round(seen.append, holder)
holder[0] = 1
src = {"type": "reasoning", "content": "想A"}
emit(src)
eq("第 1 轮 reasoning 带 round=1", seen[-1]["round"], 1)
eq("原事件不被 mutate", src, {"type": "reasoning", "content": "想A"})
emit({"type": "tool_call", "call_id": "c1"})
eq("第 1 轮 tool_call 带 round=1", seen[-1]["round"], 1)
holder[0] = 2
emit({"type": "tool_result", "call_id": "c1"})
eq("第 2 轮 tool_result 带 round=2", seen[-1]["round"], 2)
emit({"type": "steering_applied", "round": 9})
eq("显式 round 不被覆盖", seen[-1]["round"], 9)
holder[0] = 3
emit({"type": "reasoning", "content": "想C"})
eq("第 3 轮 reasoning 带 round=3", seen[-1]["round"], 3)
eq("整条事件序列轮号", [e["round"] for e in seen], [1, 1, 2, 9, 3])
ok("所有事件都带 round", all("round" in e for e in seen))
seen2 = []
_emit_first = _attach_round(seen2.append, [1])
_emit_first({"type": "x"})
eq("第 1 轮起始事件", seen2[-1]["round"], 1)
# 轮循环之前若有事件，holder 还是 0；前端 normalizeRound 会把它归一到第 1 轮
seen3 = []
_emit_pre = _attach_round(seen3.append, [0])
_emit_pre({"type": "pre"})
eq("轮循环前的事件 round=0（前端归一为 1）", seen3[-1]["round"], 0)

# ---------------- 2. rounds 落盘 ----------------
with tempfile.TemporaryDirectory() as d:
    rounds = [
        {"round": 1, "reasoning": "想A", "tools": [{"call_id": "c1"}]},
        {"round": 2, "reasoning": "想B", "tools": [{"call_id": "c2"}]},
    ]
    workspace.save_agent_history(d, "m1", {
        "reasoning_delta": "想A", "rounds": rounds,
    })
    # 同一 message_id 重复写：rounds 是完整快照，整体替换而不是累加
    rounds[1]["reasoning"] = "想B续"
    rounds.append({"round": 3, "reasoning": "想C", "tools": []})
    workspace.save_agent_history(d, "m1", {
        "reasoning_delta": "想B续想C", "rounds": rounds,
        "end_reason": "completed", "tools": [{"call_id": "c1"}, {"call_id": "c2"}],
    })
    got = workspace.load_agent_history(d)["by_message"]["m1"]
    eq("rounds 轮数", len(got["rounds"]), 3)
    eq("rounds 按轮号有序", [g["round"] for g in got["rounds"]], [1, 2, 3])
    eq("第 2 轮思考被快照替换", got["rounds"][1]["reasoning"], "想B续")
    eq("旧 reasoning 单字段仍累积", got["reasoning"], "想A想B续想C")
    eq("旧 tools 单字段仍在", [t["call_id"] for t in got["tools"]], ["c1", "c2"])
    eq("end_reason 落盘", got["end_reason"], "completed")
    eq("工具按轮归属", [g["tools"][0]["call_id"] if g["tools"] else ""
                    for g in got["rounds"]], ["c1", "c2", ""])

# 老会话：完全没有 rounds 字段时不能凭空造出来
with tempfile.TemporaryDirectory() as d:
    workspace.save_agent_history(d, "old", {"reasoning": "老格式", "tools": []})
    got = workspace.load_agent_history(d)["by_message"]["old"]
    ok("老格式无 rounds", "rounds" not in got)
    eq("老格式 reasoning 保留", got["reasoning"], "老格式")

# ---------------- 3. 静态接线断言 ----------------
loop_src = read("app/agent_loop.py")
# 拆分后：_attach_round 在 agent_steering，子任务接线在 agent_subtasks，
# 静态锚点跨文件检查，拼接为“逻辑上的 agent 模块全集”。
steering_src = read("app/agent_steering.py")
subtasks_src = read("app/agent_subtasks.py")
loop_src = "\n".join([loop_src, steering_src, subtasks_src])
server_src = server_code()
ws_src = read("app/workspace.py")
js_src = _read_app_js()
css_src = read("static/styles.css")

ok("agent_loop 定义 _attach_round", "def _attach_round(" in loop_src)
ok("agent_loop 包装 sse 出口", "sse = _attach_round(_downstream, _round_holder)" in loop_src)
ok("agent_loop 每轮开头更新轮号", "_round_holder[0] = _round + 1" in loop_src)
pos_wrap = loop_src.index("sse = _attach_round(_downstream, _round_holder)")
pos_round = loop_src.index("_round_holder[0] = _round + 1")
ok("包装先于轮循环", pos_wrap < pos_round)
ok("子任务按轮落盘", '"rounds": _sub_rounds_snapshot()' in loop_src)
ok("子任务 tool entry 带 round", 'entry["round"] = _sub_round_of(o)' in loop_src)

ok("server 维护 rounds_buf", "rounds_buf: dict[int, dict] = {}" in server_src)
ok("server 思考按轮累加", '_round_slot(r)["reasoning"] += text' in server_src)
ok("server 工具按轮归属", '_round_slot(entry["round"])["tools"].append(entry)' in server_src)
ok("server agent_end 写 rounds", '"rounds": _rounds_snapshot()' in server_src)
ok("server finally 兜底写 rounds", server_src.count('"rounds": _rounds_snapshot()') >= 4)
ok("server /api/tasks 转发带 round", '"round": 1' in server_src)
ok("workspace 白名单含 rounds", '"tools", "rounds", "diffs"' in ws_src)

for token in (
    "function normalizeRound(", "function ensureTraceRound(",
    "function ensureRoundTools(", "function buildReasoningBox(",
    "function updateReasoningBoxBody(",
    "function updateReasoningBoxIn(root, text, round, plan)",
    "ensureRoundTools(root, obj && obj.round)",
    "Array.isArray(trace.rounds)", "acc.roundReasoning", "col._roundReasoning",
    "第 \" + r + \" 轮",
):
    ok("app.js 含 " + token[:38], token in js_src)
ok("app.js 不再整条消息共用一个思考块",
   'let box = directChild(root, "reasoning-box")' not in js_src)
ok("styles.css 含分组样式", ".trace-round {" in css_src)
ok("styles.css 含窄屏适配", ".trace-round { margin: 8px 0 12px" in css_src)

print("\n按轮分组回归：%d 通过 / %d 失败" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
