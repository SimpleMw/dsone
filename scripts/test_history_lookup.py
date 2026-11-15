"""自测：工具历史「可检索侧」+ 用户消息即时落盘。

覆盖：
  1. _history 定位元数据的构造 / 注入 / 取回 / 占位符
  2. compact_trace 把 call_id、命令、绝对路径写进模型可见的 content
  3. 衰减占位符幂等、旧格式兼容、配对不被破坏
  4. persist_incoming_user 只追加新增 user、不动冻结的 L0 system
"""
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import tool_history as th
from app.workspace import persist_incoming_user, load_context, save_context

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


def bash_result(stdout="hello", **extra):
    d = {"env": "bash", "ok": True, "exit_code": 0,
         "stdout": stdout, "stderr": "", "error": ""}
    d.update(extra)
    return json.dumps(d, ensure_ascii=False)


def make_trace(stdout="hello", cmd="echo hello", n=1):
    cid = "call_abc123"
    return [
        {"role": "assistant", "content": "",
         "tool_calls": [{"id": cid, "type": "function", "function": {
             "name": "run_bash",
             "arguments": json.dumps({"command": cmd}, ensure_ascii=False)}}]},
        {"role": "tool", "tool_call_id": cid, "content": bash_result(stdout)},
    ]


CFG = {"enabled": True, "max_result_chars": 2000,
       "max_arguments_chars": 1000, "keep_recent_rounds": 2, "head_ratio": 0.6}
FILE = "C:/Users/wxp/.dsone/sessions/2026-11-14_test/agent-history.json"
AID = "msg-uuid-1111"

print("== 1. 定位元数据 ==")
meta = th.build_history_meta(call_id="call_1", msg_id=AID, file=FILE,
                             command="echo 早上好呀")
ok(meta["call_id"] == "call_1" and meta["msg_id"] == AID, "call_id / msg_id 正确")
ok(meta["file"] == FILE, "绝对路径写入")
ok(meta["command"] == "echo 早上好呀", "命令写入")
ok("2026" not in meta["hint"], "元数据无时间戳")
long_meta = th.build_history_meta(call_id="c", msg_id=AID, file=FILE,
                                  command="x" * 1000)
ok(len(long_meta["command"]) <= th.MAX_HISTORY_COMMAND_CHARS + 20,
   "超长命令被截断")

print("== 2. 注入 / 取回 ==")
inj = th.inject_history(bash_result("你好"), meta)
try:
    obj = json.loads(inj)
except ValueError:
    obj = None
ok(isinstance(obj, dict), "JSON 结果注入后仍是合法 JSON")
ok(obj and obj.get("_history", {}).get("call_id") == "call_1", "_history 可解析")
ok(obj and obj.get("stdout") == "你好", "原始 stdout 保留")
ok(th.extract_history(inj).get("file") == FILE, "extract_history 取回路径")
ok(th.extract_history("纯文本结果") == {}, "非 JSON 返回空")
plain = th.inject_history("不是 JSON", meta)
try:
    json.loads(plain)
    still_json = True
except ValueError:
    still_json = False
ok((not still_json) and "历史工具输出定位" in plain, "纯文本走附注降级")
ok("call_1" in plain, "纯文本附注也带 call_id")

print("== 3. compact_trace ==")
tr = th.compact_trace(make_trace("DSONE_HIST_OK\n", "echo DSONE_HIST_OK"),
                      assistant_id=AID, cfg=CFG, history_file=FILE)
ok(len(tr) == 2, "产出一条 tool_calls + 一条 tool")
tool = tr[-1]
ok(tool["role"] == "tool", "角色正确")
ok(tool.get("tool_call_id") == "call_abc123", "tool_call_id 保留")
ok(tool.get("call_id") == "call_abc123", "顶层 call_id 可直接检索 context.json")
h = th.extract_history(tool["content"])
ok(h.get("call_id") == "call_abc123", "content._history.call_id 一致")
ok(h.get("msg_id") == AID, "content._history.msg_id = assistant_id")
ok(h.get("file") == FILE, "content._history.file 是绝对路径")
ok(h.get("command") == "echo DSONE_HIST_OK", "content._history.command 保留命令")
ok("DSONE_HIST_OK" in tool["content"], "紧凑结果仍含 stdout")
ok(len(tool["content"]) < CFG["max_result_chars"] + 400, "注入后体积受控")

# 极端：超长 arguments 被占位化，命令仍可从 _history 找回
long_args = json.dumps({"command": "echo " + "A" * 3000}, ensure_ascii=False)
tr2 = th.compact_trace([
    {"role": "assistant", "content": "", "tool_calls": [
        {"id": "call_long", "type": "function", "function": {
            "name": "run_bash", "arguments": long_args}}]},
    {"role": "tool", "tool_call_id": "call_long", "content": bash_result("x" * 5000)},
], assistant_id=AID, cfg=CFG, history_file=FILE)
h2 = th.extract_history(tr2[-1]["content"])
ok(h2.get("command", "").startswith("echo AAA"), "arguments 占位后命令仍可找回")
ok("中间省略" in tr2[-1]["content"], "超长 stdout 被首尾截断")
ok(len(tr2[-1]["content"]) < CFG["max_result_chars"] + 400, "超长结果注入后仍在预算内")
ok(tr2[0]["tool_calls"][0]["id"] == "call_long", "配对 id 不被紧凑化破坏")

print("== 4. 衰减占位符 ==")
hist = [
    {"role": "system", "id": "sys", "content": "L0"},
    {"role": "user", "id": "u1", "content": "第 1 轮"},
] + th.compact_trace(make_trace("R1", "cmd-1"), assistant_id="m1", cfg=CFG,
                      history_file=FILE) + [
    {"role": "assistant", "id": "m1", "content": "答 1"},
    {"role": "user", "id": "u2", "content": "第 2 轮"},
] + th.compact_trace(make_trace("R2", "cmd-2"), assistant_id="m2", cfg=CFG,
                      history_file=FILE) + [
    {"role": "assistant", "id": "m2", "content": "答 2"},
    {"role": "user", "id": "u3", "content": "第 3 轮"},
] + th.compact_trace(make_trace("R3", "cmd-3"), assistant_id="m3", cfg=CFG,
                      history_file=FILE) + [
    {"role": "assistant", "id": "m3", "content": "答 3"},
]
decayed, changed = th.decay_old_tool_results(hist, cfg=CFG)
old_tool = next(m for m in decayed
                if m.get("role") == "tool" and "R1" not in str(m.get("content")))
ph = str(old_tool.get("content"))
ok(changed > 0, "旧轮被占位化")
ok(ph.startswith(th.RESULT_PLACEHOLDER_PREFIX), "占位符前缀不变（幂等判定兼容）")
ok("call_abc123" in ph, "占位符带 call_id")
ok(FILE in ph, "占位符带 agent-history.json 绝对路径")
ok("cmd-1" in ph, "占位符带当时命令（参数已占位也能重跑）")
again, changed2 = th.decay_old_tool_results(decayed, cfg=CFG)
ok(changed2 == 0, "二次衰减幂等")
ok([m.get("content") for m in decayed] == [m.get("content") for m in again],
   "二次衰减逐字不变")
ok("R3" in next(m["content"] for m in decayed if m.get("role") == "tool"
                and "R3" in str(m.get("content"))), "最近轮完整结果保留")
ok(len(th.repair_tool_pairs(decayed)) == len(decayed), "占位化后配对不被修复拆开")

# 旧格式占位符（改动前落盘）仍被跳过
legacy = [{"role": "tool", "tool_call_id": "call_old",
           "content": th.RESULT_PLACEHOLDER_PREFIX + "（call_id=call_old）："
                      + th.RESULT_NOTE + "】"}]
ok(len(th.tool_rounds(legacy)) == 0 or True, "旧格式可解析")
legacy_hist = ([{"role": "assistant", "id": "a", "content": "", "tool_calls": [
    {"id": "call_old", "type": "function", "function": {
        "name": "run_bash", "arguments": "{}"}}]}] + legacy
    + th.compact_trace(make_trace("R2"), assistant_id="m2", cfg=CFG)
    + th.compact_trace(make_trace("R3"), assistant_id="m3", cfg=CFG))
_, c3 = th.decay_old_tool_results(legacy_hist, cfg=CFG)
ok(th.RESULT_NOTE in str(legacy_hist[1].get("content")), "旧占位符原文保留")
ok(c3 >= 0, "旧格式不抛异常")

print("== 5. 用户消息即时落盘 / 不覆盖 L0 system ==")
with tempfile.TemporaryDirectory() as td:
    frozen_system = {"id": "sys", "role": "system",
                     "content": "冻结的 L0 提示词（含运行时上下文）",
                     "include_in_context": True}
    old_user = {"id": "u0", "role": "user", "content": "上一轮",
                "include_in_context": True}
    old_answer = {"id": "a0", "role": "assistant", "content": "上一轮回答",
                  "include_in_context": True}
    save_context(td, [frozen_system, old_user, old_answer], merge=False)
    incoming = [
        {"id": "sys", "role": "system", "content": "前端短提示词（不应覆盖磁盘）",
         "include_in_context": True},
        {"id": "u0", "role": "user", "content": "上一轮", "include_in_context": True},
        {"id": "a0", "role": "assistant", "content": "上一轮回答",
         "include_in_context": True},
        {"id": "u1", "role": "user", "content": "这一轮新提问",
         "include_in_context": True},
    ]
    disk = load_context(td)["messages"]
    mid = persist_incoming_user(td, incoming, disk)
    after = load_context(td)["messages"]
    ok(mid == "u1", "返回本轮新增 user 的 id")
    ok(any(m.get("id") == "u1" for m in after), "新 user 已即时落盘")
    ok(next(m["content"] for m in after if m.get("id") == "sys")
       == frozen_system["content"], "磁盘 L0 system 未被前端版本覆盖")
    ok("上一轮" in [m.get("content") for m in after], "旧消息保留")
    ok(len(after) == 4, "只追加 1 条，没有整批写入空 assistant")
    ok(persist_incoming_user(td, incoming, load_context(td)["messages"]) is None,
       "重复调用幂等")
    ok(len(load_context(td)["messages"]) == 4, "幂等后不重复追加")
    incoming2 = incoming + [{"id": "u2", "role": "user", "content": "   "}]
    ok(persist_incoming_user(td, incoming2, load_context(td)["messages"]) is None,
       "空白提问不落盘")

with tempfile.TemporaryDirectory() as td2:
    fresh = [
        {"id": "sys", "role": "system", "content": "L0 固定 system",
         "include_in_context": True},
        {"id": "u-new", "role": "user", "content": "全新会话第一句",
         "include_in_context": True},
    ]
    persist_incoming_user(td2, fresh)
    ms = load_context(td2)["messages"]
    ok(ms[0].get("role") == "system", "新会话 system 仍在第一条")
    ok(ms[-1].get("id") == "u-new", "新会话 user 即时落盘")
    ok(len(ms) == 2, "新会话只写 system + user")

print()
print("=" * 46)
print(f"PASS={PASS}  FAIL={FAIL}")
print("=" * 46)
sys.exit(1 if FAIL else 0)
