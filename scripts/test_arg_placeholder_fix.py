# -*- coding: utf-8 -*-
"""历史工具调用参数占位符照抄的根除回归（会话 2026-11-15_22-51-37）。

两个现象要分开看：
1) 「你有 java 环境吗」只答了 PATH 里的默认 JDK —— 提示词把环境清单写成了
   「问 X 就按清单答」的定制话术，且没告诉模型登记数据在哪。现在 L0 只给
   runtime id + config.json 的 tools.code.runtimes 位置，见
   test_runtime_env_and_java.py 第 1 节。
2) 「你有哪些 java 环境」第一条 run_bash 失败 —— 与提示词无关：衰减把旧轮
   assistant(tool_calls).arguments 换成没有真实字段的 {"_note": ...}，模型
   下一轮把它原样输出，被 _placeholder_arguments_result 拦截。本脚本验证：
   新会话不再生成这种占位、旧会话磁盘里的占位被幂等还原、兜底拦截仍在。
"""
from __future__ import annotations

import io
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import tool_history as H  # noqa: E402

PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        print("FAIL:", name, detail)


def src(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def mk_round(cid: str, cmd: str, *, content: str | None = None,
             arguments: str | None = None) -> list[dict]:
    if arguments is None:
        arguments = json.dumps({"command": cmd}, ensure_ascii=False)
    meta = {"call_id": cid, "msg_id": "m1", "file": "agent-history.json",
            "command": cmd}
    if content is None:
        content = H.inject_history(json.dumps({"ok": True, "stdout": "done"},
                                             ensure_ascii=False), meta)
    return [
        {"role": "assistant", "content": "",
         "tool_calls": [{"id": cid, "type": "function",
                         "function": {"name": "run_bash", "arguments": arguments}}]},
        {"role": "tool", "tool_call_id": cid, "content": content},
    ]


def all_args(messages: list[dict]) -> list[str]:
    return [str((tc.get("function") or {}).get("arguments") or "")
            for m in messages if isinstance(m, dict)
            for tc in (m.get("tool_calls") or []) if isinstance(tc, dict)]


print("=== 1. compact_arguments：裁短但保留真实字段名 ===")
short = json.dumps({"command": "pwd"}, ensure_ascii=False)
a, cut = H.compact_arguments(short, 300)
check("短参数原样返回", a == short and cut is False)
check("短参数不含占位对象", "_note" not in a)

long_args = json.dumps({"command": "echo " + "x" * 3000,
                        "command_type": "posix"}, ensure_ascii=False)
a, cut = H.compact_arguments(long_args, 300)
try:
    obj = json.loads(a)
except (TypeError, ValueError):
    obj = None
check("超长参数仍是合法 JSON dict", isinstance(obj, dict), a[:120])
check("超长参数保留 command 字段", isinstance(obj, dict) and "command" in obj)
check("超长参数保留其它真实字段", isinstance(obj, dict)
      and obj.get("command_type") == "posix")
check("超长参数不再生成 _note 占位", "_note" not in a)
check("超长参数确实被裁短", cut is True and len(a) < len(long_args),
      f"{len(a)} vs {len(long_args)}")
check("裁短标记说明去哪取全文", "agent-history.json" in a)

a2, cut2 = H.compact_arguments("这不是 JSON，" + "y" * 3000, 200)
check("非 JSON 参数也不回落成 _note 占位", "_note" not in a2 and cut2 is True)
multi = json.dumps({"command": "a" * 2000, "code": "b" * 2000},
                   ensure_ascii=False)
a3, _ = H.compact_arguments(multi, 300)
o3 = json.loads(a3)
check("多个长字符串字段都裁短且键名保留",
      set(o3.keys()) == {"command", "code"} and len(a3) < len(multi))

print("=== 2. decay_old_tool_results：只占位化结果，不动参数 ===")
msgs = (mk_round("c1", "echo A") + mk_round("c2", "echo B")
        + mk_round("c3", "echo C") + [{"role": "user", "content": "再问一次"}])
before_len = len(msgs)
out, changed = H.decay_old_tool_results(msgs, cfg={
    "enabled": True, "keep_recent_rounds": 1, "max_result_chars": 2000,
    "max_arguments_chars": 1000, "head_ratio": 0.6})
check("衰减确实发生", changed > 0, str(changed))
check("消息数量不变", len(out) == before_len)
check("角色序列不变",
      [m.get("role") for m in out] == [m.get("role") for m in msgs])
check("tool_call_id 配对不变",
      [m.get("tool_call_id") for m in out if m.get("role") == "tool"]
      == ["c1", "c2", "c3"])
args = all_args(out)
check("旧轮参数仍是真实 command（没有 _note）",
      all("_note" not in x for x in args), str(args))
check("旧轮参数内容未被改写",
      args[0] == json.dumps({"command": "echo A"}, ensure_ascii=False), args[0])
check("旧轮结果被占位化",
      str(out[1].get("content") or "").startswith(H.RESULT_PLACEHOLDER_PREFIX)
      and str(out[3].get("content") or "").startswith(H.RESULT_PLACEHOLDER_PREFIX))
check("最近一轮结果保持完整",
      not str(out[5].get("content") or "").startswith(H.RESULT_PLACEHOLDER_PREFIX))
check("衰减幂等（第二次不改写）",
      H.decay_old_tool_results(out, cfg={
          "enabled": True, "keep_recent_rounds": 1})[0] == out)

print("=== 3. 旧会话磁盘里的 _note 占位被幂等还原 ===")
CMD = "java -version 2>&1; where java"
meta = {"call_id": "c9", "msg_id": "m1", "file": "agent-history.json",
        "command": CMD}
placeholder_result = H.placeholder_text({
    "tool_call_id": "c9",
    "content": H.inject_history('{"ok": true}', meta)})
check("占位正文里带当时命令（供还原）", "当时命令：" in placeholder_result
      and CMD in placeholder_result)
legacy = mk_round("c9", CMD, content=placeholder_result,
                  arguments=H.ARGUMENTS_PLACEHOLDER)
check("构造出旧版占位参数",
      H.is_arguments_placeholder(all_args(legacy)[0]))
restored, n = H.restore_legacy_argument_placeholders(legacy)
check("还原发生", n == 1, str(n))
check("还原后没有 _note 占位",
      not any(H.is_arguments_placeholder(x) for x in all_args(restored)))
rarg = json.loads(all_args(restored)[0])
check("还原成带真实 command 的合法参数",
      rarg.get("command") == CMD, str(rarg))
check("还原不改消息数量与角色序列",
      len(restored) == len(legacy)
      and [m.get("role") for m in restored] == [m.get("role") for m in legacy])
again, n2 = H.restore_legacy_argument_placeholders(restored)
check("还原幂等", n2 == 0 and again == restored)

# _history.command 路径（tool 结果还没被占位化，但参数已是旧版占位）
legacy2 = mk_round("c10", "echo JSON_PATH", arguments=H.ARGUMENTS_PLACEHOLDER)
r2, _ = H.restore_legacy_argument_placeholders(legacy2)
check("从 JSON _history.command 也能还原",
      json.loads(all_args(r2)[0]).get("command") == "echo JSON_PATH",
      all_args(r2)[0])

# 照抄被拦截后的错误结果：没有命令可取 → 无害哨兵，不再留畸形模板
blocked = json.dumps({"ok": False, "stderr": "你把历史记录里的占位对象照抄了"},
                     ensure_ascii=False)
legacy3 = mk_round("c11", "", content=blocked,
                   arguments=H.ARGUMENTS_PLACEHOLDER)
r3, _ = H.restore_legacy_argument_placeholders(legacy3)
a3b = all_args(r3)[0]
check("无命令可用时也不再留 _note 占位",
      not H.is_arguments_placeholder(a3b), a3b)
check("无命令时用无害的真实 command 哨兵",
      "echo" in a3b and "历史" in a3b, a3b)

# 按工具名选首要字段名
tc = {"id": "c12", "type": "function",
      "function": {"name": "websearch", "arguments": H.ARGUMENTS_PLACEHOLDER}}
ws_msgs = [{"role": "assistant", "content": "", "tool_calls": [tc]},
           {"role": "tool", "tool_call_id": "c12", "content": placeholder_result}]
r4, _ = H.restore_legacy_argument_placeholders(ws_msgs)
check("非 run_bash 工具按工具名还原字段名",
      "query" in all_args(r4)[0], all_args(r4)[0])

# 截断过的命令不能当完整命令还原（否则模型照抄会执行半截）
trunc_meta = dict(meta, command="echo " + "z" * 300
                  + "…【命令过长已截断】")
legacy5 = mk_round("c13", "echo", arguments=H.ARGUMENTS_PLACEHOLDER)
legacy5[1]["content"] = H.inject_history('{"ok": true}', trunc_meta)
r5, _ = H.restore_legacy_argument_placeholders(legacy5)
check("截断命令不会被还原成半截命令",
      "已截断" not in all_args(r5)[0], all_args(r5)[0])

print("=== 4. 真实会话回放（存在才跑） ===")
session = Path("C:/Users/wxp/.dsone/sessions/2026-11-15_22-51-37/context.json")
if session.is_file():
    real = json.load(io.open(str(session), encoding="utf-8"))["messages"]
    real_out, _ = H.decay_old_tool_results(real, cfg={
        "enabled": True, "keep_recent_rounds": 2})
    left = [x for x in all_args(real_out) if H.is_arguments_placeholder(x)]
    check("会话 22-51-37 里 5 条 _note 占位全部消除", len(left) == 0,
          str(len(left)))
else:
    print("SKIP 真实会话目录不存在")

print("=== 5. 兜底与静态断言 ===")
check("is_arguments_placeholder 仍能识别两代占位（执行侧兜底）",
      H.is_arguments_placeholder(H.ARGUMENTS_PLACEHOLDER)
      and H.is_arguments_placeholder(H.LEGACY_ARGUMENTS_PLACEHOLDER)
      and H.is_arguments_placeholder({"_note": "历史工具调用参数已略去"}))
check("正常参数不会被误判为占位",
      not H.is_arguments_placeholder({"command": "pwd"}))

th_src = src("app/tool_history.py")
check("decay 源码不再给 arguments 赋 ARGUMENTS_PLACEHOLDER",
      "fn[\"arguments\"] = ARGUMENTS_PLACEHOLDER" not in th_src)
check("compact_arguments 源码不再 return ARGUMENTS_PLACEHOLDER",
      "return ARGUMENTS_PLACEHOLDER, True" not in th_src)
check("decay 开头先还原旧占位",
      "restore_legacy_argument_placeholders(messages)" in th_src)
check("context_manager 在消息定稿后再还原一次",
      "restore_legacy_argument_placeholders(managed)" in src("app/context_manager.py"))

from app import prompt as P  # noqa: E402
check("BASH_TOOL_PROMPT 未新增环境类问答的定制例外",
      "环境类问答" not in P.BASH_TOOL_PROMPT
      and "任何环境类问题" not in P.BASH_TOOL_PROMPT)
from app import tools as T  # noqa: E402
check("tools schema 字段未变（保住 compute_identity 指纹）",
      set(T.CODE_TOOL_SCHEMA["function"]["parameters"]["properties"].keys())
      == {"runtime", "code", "file", "args"})

print(f"\n历史参数占位符根除自测：PASS {PASS} / FAIL {FAIL}")
sys.exit(1 if FAIL else 0)
