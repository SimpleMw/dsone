#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""回归：历史里的 tool_calls.arguments 必须永远是合法 JSON。

事故：llama.cpp chat template 拒绝整个会话（400）
  "Failed to parse tool call arguments as JSON ... control character U+000A"
根因：compact_arguments 只看顶层字符串值，run_tasks 的长文本藏在
tasks[].instruction 里 → 走「整段当纯文本 clip_text」兜底 → 插入裸换行。

本测试锁死三道防线：
  1. compact_arguments 对嵌套参数产出合法 JSON
  2. 对非法输入（裸换行 / 非 JSON）也产出合法 JSON，且不回落 _note
  3. restore_legacy_argument_placeholders 能洗净已落盘的脏数据，且幂等
"""

import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from app import tool_history as H  # noqa: E402

PASS = 0
FAIL = 0


def ok(cond, name, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  ok   " + name)
    else:
        FAIL += 1
        print("  FAIL " + name + (("  " + str(extra)[:220]) if extra else ""))


def legal(a):
    """模拟 chat template：strict 模式下字符串内裸控制字符必须已转义。"""
    if not isinstance(a, str):
        return False
    try:
        json.loads(a)
        return True
    except (TypeError, ValueError):
        return False


def all_args(messages):
    return [(tc.get("function") or {}).get("arguments")
            for m in messages if isinstance(m, dict)
            for tc in (m.get("tool_calls") or []) if isinstance(tc, dict)]


print("=== 1. compact_arguments：run_tasks 嵌套参数（事故形态） ===")
long_text = ("修改 F:/project/dsone/app 的上下文策略代码，把内存安全阀与用户策略"
             "合并为单一压缩阈值；具体改动见 README。") * 120
raw = json.dumps({
    "need_summary": True,
    "tasks": [
        {"title": "后端：阈值合并", "group": 1, "instruction": long_text},
        {"title": "前端：删下拉", "group": 1, "instruction": long_text},
    ],
}, ensure_ascii=False)
out, cut = H.compact_arguments(raw, 1000)
ok(legal(out), "嵌套长参数裁短后仍是合法 JSON", out[:160])
obj = json.loads(out) if legal(out) else {}
ok(isinstance(obj, dict) and "tasks" in obj, "保留 tasks 顶层字段")
ok(isinstance(obj.get("tasks"), list) and len(obj["tasks"]) == 2,
   "嵌套 list 长度不变")
ok(all("instruction" in t for t in obj.get("tasks", []) if isinstance(t, dict)),
   "嵌套 dict 真实字段名保留")
ok("need_summary" in obj and obj.get("need_summary") is True,
   "非字符串字段原样保留")
ok(cut is True and len(out) < len(raw), "确实被裁短", "%d vs %d" % (len(out), len(raw)))
ok(len(out) <= 1500, "体积在预算内", len(out))
ok("\n" not in out and "\r" not in out, "输出里没有裸换行")
ok("agent-history.json" in out, "省略标记指明全文位置")
ok("_note" not in out, "不回落成 _note 占位")

print("=== 2. compact_arguments：非法输入也必须产出合法 JSON ===")
raw_lf = '{"command": "第一行\n第二行\n' + "x" * 3000 + '"}'
out2, cut2 = H.compact_arguments(raw_lf, 1000)
ok(legal(out2), "字符串内含裸 LF 时修复后合法", out2[:160])
ok("\n" not in out2, "修复结果无裸 LF")

out3, cut3 = H.compact_arguments("这不是 JSON，" + "y" * 3000, 200)
ok(legal(out3), "完全非 JSON 输入也返回合法 JSON")
ok("_note" not in out3, "非 JSON 输入不回落 _note 占位")
ok("agent-history.json" in out3, "兜底说明去哪取全文")
ok(cut3 is True, "非 JSON 输入标记为已裁短")

short = json.dumps({"command": "pwd"}, ensure_ascii=False)
out4, cut4 = H.compact_arguments(short, 300)
ok(out4 == short and cut4 is False, "短参数原样返回")

print("=== 3. restore_legacy_argument_placeholders：洗净已落盘脏数据 ===")
broken = ('{"need_summary":true,"tasks":[{"title":"后端","instruction":'
          '"修改 cache_profile.py（合法 int 且 >0 时直接作为 '
          '\n…【中间省略 3554 字符；完整输出见 agent-history.json】…\n'
          'nfig.example.json：同样处理"}]}')
ok(not legal(broken), "构造的脏参数确实非法")
msgs = [
    {"role": "user", "content": "继续"},
    {"role": "assistant", "content": "", "tool_calls": [
        {"id": "call_bad", "type": "function",
         "function": {"name": "run_tasks", "arguments": broken}}]},
    {"role": "tool", "tool_call_id": "call_bad",
     "content": '{"ok": true, "_history": {"command": "echo restored"}}'},
    {"role": "assistant", "content": "完成"},
]
restored, changed = H.restore_legacy_argument_placeholders(msgs)
args = all_args(restored)
ok(len(args) == 1, "tool_calls 数量不变")
ok(all(legal(a) for a in args), "脏参数被替换成合法 JSON", args[0][:160] if args else "")
ok(all("\n" not in a for a in args), "洗净后无裸换行")
ok(len(restored) == len(msgs), "消息数量不变")
ok([m["role"] for m in restored] == [m["role"] for m in msgs], "角色序列不变")
ok(isinstance(changed, int) and changed >= 1, "改动计数正常")
again, _ = H.restore_legacy_argument_placeholders(restored)
ok(json.dumps(again, ensure_ascii=False) == json.dumps(restored, ensure_ascii=False),
   "清洗幂等（第二次不改写）")
ok(not legal(msgs[1]["tool_calls"][0]["function"]["arguments"]),
   "不修改调用方传入的原始列表（只改副本）")

print("=== 4. 真实磁盘数据 ===")
home = os.path.join(os.path.expanduser("~"), ".dsone")
for rel in ("context.json", os.path.join("sessions", "2026-11-19_20-27-53", "context.json")):
    p = os.path.join(home, rel)
    if not os.path.exists(p):
        ok(True, "跳过不存在的文件 %s" % rel)
        continue
    try:
        d = json.load(open(p, encoding="utf-8"))
    except Exception as e:
        ok(False, "读取 %s" % rel, e)
        continue
    ms = d.get("messages", []) if isinstance(d, dict) else d
    bad = [a for a in all_args(ms) if a is not None and not legal(a)]
    ok(not bad, "%s 中 0 条非法 arguments" % rel, len(bad))

# 备份里的真实坏数据端到端：清洗函数必须能救回来
bak = os.path.join(home, "context.json.bak-20261119-jsonfix")
if os.path.exists(bak):
    try:
        d = json.load(open(bak, encoding="utf-8"))
        ms = d.get("messages", []) if isinstance(d, dict) else d
        victims = [m for m in ms if isinstance(m, dict)
                   and any(a is not None and not legal(a) for a in all_args([m]))]
        ok(len(victims) >= 1, "备份里确实存在事故脏消息", len(victims))
        if victims:
            cleaned, _ = H.restore_legacy_argument_placeholders([victims[0]])
            ok(all(legal(a) for a in all_args(cleaned)),
               "真实事故消息经清洗后可被 chat template 接受")
    except Exception as e:
        ok(False, "备份数据端到端", e)
else:
    ok(True, "跳过：备份不存在（事故已修复的干净环境）")

print("=== 5. 静态防线 ===")
src = open(os.path.join(ROOT, "app", "tool_history.py"), encoding="utf-8").read()
seg = src[src.index("def compact_arguments"):src.index("def compact_trace")]
ok("clip_text(arguments" not in seg, "compact_arguments 不再整段 clip JSON 文本")
ok("json.dumps" in seg, "compact_arguments 走 json.dumps 重建")
ok("_clip_json_value" in seg, "使用递归裁剪覆盖嵌套参数")
ok(src.count("BROKEN_ARGUMENTS_FALLBACK") >= 2, "非法输入有统一合法兜底")

print("\n" + "=" * 46)
print("PASS=%d  FAIL=%d" % (PASS, FAIL))
print("=" * 46)
sys.exit(0 if FAIL == 0 else 1)
