"""2026-11-14 第二轮修复自测：
  1) run_bash 中文输出不再乱码（Popen bytes + 智能解码）
  2) 后端落盘的工具轨迹能补进前端后续请求（不重复 / 不产生孤儿）
  3) 首轮强制工具调用的动作意图判定
  4) 配置字段与自测脚本自身不依赖服务进程
"""
from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import agent_loop, tool_history as th, tools
from app.config import TOOLS_CONFIG

PASS = 0
FAIL = 0


def ok(cond, label, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  PASS", label)
    else:
        FAIL += 1
        print("  FAIL", label, extra)


print("== 1. 编码解码 ==")
ok(tools._decode("早上好呀".encode("utf-8")) == "早上好呀", "UTF-8 严格解码")
ok(tools._decode("早上好呀".encode("gbk")) == "早上好呀", "GBK 回落解码")
ok(tools._decode(b"ok") == "ok", "纯 ASCII")
ok(tools._decode(None) == "", "None")
ok(tools._decode("已是文本") == "已是文本", "已是 str")

# 真实 run_bash：Git Bash 输出 UTF-8，旧实现会变成「鏃╀笂濂藉憖」
cfg = {
    "timeout_seconds": 10,
    "max_output_chars": 4000,
    "enabled": True,
    "allowed_roots": ["C:/Users/wxp"],
    "blocked_patterns": [],
    "allowed_prefixes": [],
}
r = tools.run_bash("echo 早上好呀", cfg=cfg, cwd=None)
print("  run_bash echo:", json.dumps({k: r.get(k) for k in ("ok", "exit_code", "stdout", "stderr")},
                                   ensure_ascii=False))
ok(r.get("ok") is True, "echo 执行成功")
ok("早上好呀" in (r.get("stdout") or ""), "中文 stdout 正确")
ok("鏃╀笂濂藉憖" not in (r.get("stdout") or ""), "无 cp936 乱码")

# 直接读桌面 UTF-8 文件（复现用户那轮）
p = r"C:/Users/wxp/Desktop/新年好.txt"
if os.path.exists(p):
    r2 = tools.run_bash("cat ~/Desktop/新年好.txt", cfg=cfg, cwd=None)
    print("  run_bash cat :", json.dumps({k: r2.get(k) for k in ("ok", "exit_code", "stdout", "error")},
                                        ensure_ascii=False))
    ok(r2.get("ok") is True, "cat 桌面文件成功")
    # 文件内容由用户决定（可能已在页面上改过），这里只验证 UTF-8 解码正确、
    # 没有 cp936 把中文读成「鏃╀笂…」这类乱码。
    _out = r2.get("stdout") or ""
    ok("好" in _out and "鏃" not in _out and "╀" not in _out,
       "桌面文件中文正确（无 cp936 乱码）")
else:
    print("  SKIP 桌面文件不存在")

print("== 2. 磁盘轨迹补回前端请求 ==")
AID = "b88ca9c9-91f9-476a-87ab-1360e7eb0d12"
CID = "call_abc"
tc_msg = {"id": AID + ":tc:1", "role": "assistant", "content": "",
          "tool_calls": [{"id": CID, "type": "function",
                          "function": {"name": "run_bash", "arguments": "{\"command\":\"ls\"}"}}],
          "include_in_context": True}
tool_msg = {"id": AID + ":tool:" + CID, "role": "tool", "tool_call_id": CID,
            "content": "{\"ok\":true,\"stdout\":\"DSONE_OK\"}",
            "include_in_context": True}
sysmsg = {"id": "sys", "role": "system", "content": "S", "include_in_context": True}
u1 = {"id": "u1", "role": "user", "content": "读文件", "include_in_context": True}
final = {"id": AID, "role": "assistant", "content": "文件内容是 DSONE_OK",
         "include_in_context": True}
u2 = {"id": "u2", "role": "user", "content": "改成 新年好呀", "include_in_context": True}

# 模拟：前端内存只有自己渲染的消息；磁盘有完整轨迹
incoming = [sysmsg, u1, final, u2]
disk = [sysmsg, u1, tc_msg, tool_msg, final]
merged = th.merge_disk_trace(incoming, disk)
roles = [m.get("role") for m in merged]
print("  merged roles:", roles)
ok(roles == ["system", "user", "assistant", "tool", "assistant", "user"], "轨迹补在最终 assistant 之前")
ok(merged[2]["id"] == tc_msg["id"] and merged[3]["id"] == tool_msg["id"], "按磁盘顺序插入")
ok(merged[3]["tool_call_id"] == CID, "配对 id 保留")
ok(len(th.repair_tool_pairs(merged)) == len(merged), "补回后配对完好")

# 幂等：页面刷新过（incoming 已含轨迹）不重复
refreshed = [sysmsg, u1, tc_msg, tool_msg, final, u2]
m2 = th.merge_disk_trace(refreshed, disk)
ok(len(m2) == len(refreshed), "已含轨迹时不重复插入")

# 孤儿保护：磁盘里有轨迹但 incoming 没有对应最终 assistant
orphan = th.merge_disk_trace([sysmsg, u1, u2], disk)
ok(len(orphan) == 3 and not any(m.get("role") == "tool" for m in orphan),
   "无所属 assistant 时不产生孤儿 tool")

# 用户关掉该 assistant 的「带入上下文」时不补轨迹
excluded = [sysmsg, u1, dict(final, include_in_context=False), u2]
m3 = th.merge_disk_trace(excluded, disk)
ok(not any(m.get("role") == "tool" for m in m3), "被排除的 assistant 不补轨迹")

# 磁盘为空 / 无轨迹时原样返回
ok(th.merge_disk_trace(incoming, []) is incoming, "空磁盘原样返回")
ok(th.merge_disk_trace(incoming, [sysmsg, u1, final]) is incoming, "无轨迹原样返回")

print("== 3. 首轮强制工具调用判定 ==")
ok(agent_loop._force_first_tool_call("给我将内容改成  新年好呀") is True, "改文件命中")
ok(agent_loop._force_first_tool_call("将我 桌面上的 新年好.txt 文件的内容给我下") is True, "读桌面命中")
ok(agent_loop._force_first_tool_call("还在执行吗") is True, "追问执行状态命中")
ok(agent_loop._force_first_tool_call("你好") is False, "闲聊不命中")
ok(agent_loop._force_first_tool_call("解释一下什么是闭包") is False, "纯知识问答不命中")
ok(agent_loop._force_first_tool_call("") is False, "空文本不命中")

# 配置开关能关掉
orig = TOOLS_CONFIG["bash"].get("force_tool_call_on_action", True)
TOOLS_CONFIG["bash"]["force_tool_call_on_action"] = False
ok(agent_loop._force_first_tool_call("把文件改成 新年好呀") is False, "配置关闭后不强制")
TOOLS_CONFIG["bash"]["force_tool_call_on_action"] = orig

print("== 4. 配置 ==")
cfg_file = json.load(open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                       "config.json"), encoding="utf-8"))
ok(cfg_file["tools"]["bash"].get("force_tool_call_on_action") is True, "config.json 字段已写入")
# 提示词正文统一回落到 app/prompt.py 的代码默认（config.json 留空串），
# 避免把长文本写进配置后与代码默认值漂移；断言改为「空串 + 生效值非空」。
from app.config import get_prompts_config  # noqa: E402
ok((cfg_file["prompts"].get("system_prompt") or "") == "", "system 提示词未被配置覆写")
ok((cfg_file["prompts"].get("bash_tool_prompt") or "") == "", "bash 提示词未被配置覆写")
ok(bool(get_prompts_config()["system_prompt"].strip()), "system 提示词由代码默认提供")
ok(bool(get_prompts_config()["bash_tool_prompt"].strip()), "bash 提示词由代码默认提供")

print("\nRESULT: %d passed, %d failed" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
