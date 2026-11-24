"""
演示 / 自测：Agent bash 工具 + 工具调用循环（无需启动服务 / 真实模型）。

覆盖：
  A. bash 工具（app/tools.py）：黑名单 / 白名单 / 真实执行 / 超时 / 截断 / cwd；
  B. Agent 循环（app/agent_loop.py）：直接回答、一轮工具调用、超轮数停止、
     未知工具、参数解析、对象形态兼容、黑名单经循环拒绝、stop_event 中断。
     （循环测试用假造的 smolagents 模块 + 假 OpenAI client，本机无需装依赖。）
  C. 出口清洗（app/llm.py 的 sanitize_messages）：内部字段剥离、空 content 兜底、
     **相邻同角色消息合并**（修复 smolagents "Error: wrong content" 断言）、
     thinking 关闭参数。

运行：
    python scripts/demo_tools.py
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.tools import (  # noqa: E402
    run_bash, check_command_safety, bash_tool_schema, registry,
    run_websearch, websearch_tool_schema,
)

PASSED = 0


def check(name, cond, extra=""):
    global PASSED
    if cond:
        PASSED += 1
        print("PASS " + name)
    else:
        print("FAIL " + name, extra)
        raise AssertionError(name)


# ===================== A. bash 工具 =====================
def test_bash_tool():
    for cmd in ["rm -rf /", "RM  -RF   /", "echo hi && mkfs.ext4 /dev/sda", "sudo shutdown now"]:
        ok, reason = check_command_safety(cmd)
        check(f"黑名单拦截: {cmd!r}", not ok and reason)

    cfg_wl = {"allowed_prefixes": ["ls", "cat", "echo"], "blocked_patterns": []}
    ok, _ = check_command_safety("ls -la", cfg_wl)
    check("白名单放行 ls", ok)
    ok, _ = check_command_safety("rm file.txt", cfg_wl)
    check("白名单拒绝 rm", not ok)

    r = run_bash("echo hello-dsone")
    check("echo 退出码0", r["ok"] and r["exit_code"] == 0, r)
    check("echo 输出", "hello-dsone" in r["stdout"], r)

    r = run_bash("ls /nonexistent_dir_xyz_123")
    check("不存在目录→非0", (not r["ok"]) and r["exit_code"] not in (0, None), r)

    r = run_bash("sleep 5", cfg={"timeout_seconds": 1})
    check("超时被终止", not r["ok"] and "超时" in r["error"], r)

    r = run_bash("python -c \"print('x'*10000)\"", cfg={"max_output_chars": 100})
    check("截断生效", r["truncated"] and "已截断" in r["stdout"])

    with tempfile.TemporaryDirectory() as td:
        r = run_bash("pwd", cwd=td)
        # Git Bash 的 pwd 输出 MSYS 风格路径（/tmp/xxx），与 Windows 路径表示不同，
        # 这里只比较末级目录名；真正的目录约束由下面的写文件断言证明。
        check("cwd 生效", os.path.basename(r["stdout"].strip()) == os.path.basename(td), r)
        r = run_bash("echo abc > probe.txt && cat probe.txt", cwd=td)
        check("cwd 内可写文件", r["ok"] and "abc" in r["stdout"], r)
        check("文件确实在临时目录", os.path.exists(os.path.join(td, "probe.txt")))

    r = run_bash("rm -rf /")
    check("黑名单不执行", not r["ok"] and "黑名单" in r["error"] and r["exit_code"] is None, r)

    ok, _ = check_command_safety("   ")
    check("空命令拒绝", not ok)

    s = bash_tool_schema()
    check("schema 名称", s["function"]["name"] == "run_bash")
    check("schema required", s["function"]["parameters"]["required"] == ["command"])

    t = registry.get("run_bash")
    check("已注册", t is not None and t.fn is run_bash)
    # 注册表含 bash 与 websearch（run_tasks 由 agent_loop 内部调度，不在此表内）
    check("导出 schema", len(registry.to_openai_schemas()) == 2)
    wt = registry.get("websearch")
    check("websearch 已注册", wt is not None and wt.fn is run_websearch)
    check("websearch schema 名称",
          websearch_tool_schema()["function"]["name"] == "websearch")

    json.dumps(run_bash("echo ok"))
    check("结果可 JSON 序列化", True)


# ===================== B. Agent 循环 =====================
class FakeCompletions:
    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        if kwargs.get("stream"):
            return _to_stream(item)  # 流式请求 → 转成 chunk 迭代器
        return item


class FakeClient:
    def __init__(self, script):
        self.chat = types.SimpleNamespace(completions=FakeCompletions(script))


class FakeModel:
    def __init__(self, script):
        self.model_id = "fake-model"
        self.client = FakeClient(script)


def _resp(content=None, tool_calls=None):
    return {"choices": [{"message": {"role": "assistant", "content": content,
                                     "tool_calls": tool_calls}}]}


def _tc(call_id, name, args):
    return {"id": call_id, "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)}}


def _chunk_obj(content=None, tool_calls=None, finish=None):
    """模拟一个流式 chunk（llama.cpp / OpenAI 协议形态）。"""
    delta = types.SimpleNamespace(content=content, tool_calls=tool_calls,
                                  reasoning_content=None)
    return types.SimpleNamespace(
        choices=[types.SimpleNamespace(delta=delta, finish_reason=finish)])


def _tc_obj(index, call_id, name, arguments):
    fn = types.SimpleNamespace(name=name, arguments=arguments)
    return types.SimpleNamespace(index=index, id=call_id, function=fn)


def _to_stream(resp):
    """把脚本化的非流式响应 dict 转成流式 chunk 迭代器：
    content 按 3 字符切片（模拟逐 token 到达）；tool_calls 首片带
    id/name，后续只带 arguments 片段（真实协议的分片规律）。"""
    msg = resp["choices"][0]["message"]
    content = msg.get("content") or ""
    tcs = msg.get("tool_calls") or []
    chunks = []
    for i in range(0, len(content), 3):
        chunks.append(_chunk_obj(content=content[i:i + 3]))
    for idx, tc in enumerate(tcs):
        args = tc["function"]["arguments"]
        first = True
        for j in range(0, len(args), 5):
            piece = args[j:j + 5]
            if first:
                chunks.append(_chunk_obj(
                    tool_calls=[_tc_obj(idx, tc["id"], tc["function"]["name"], piece)]))
                first = False
            else:
                chunks.append(_chunk_obj(
                    tool_calls=[_tc_obj(idx, None, None, piece)]))
    chunks.append(_chunk_obj(finish="tool_calls" if tcs else "stop"))
    return iter(chunks)


def test_agent_loop():
    # 假造 smolagents 模块，绕过本机未安装依赖
    fake = types.ModuleType("smolagents")

    class OpenAIServerModel:  # noqa: D401
        def __init__(self, *a, **k):
            pass

    fake.OpenAIServerModel = OpenAIServerModel
    sys.modules["smolagents"] = fake

    import app.llm as llm
    import app.agent_loop as al

    def install(script):
        fm = FakeModel(script)
        al._get_model = lambda config=None: fm  # 注入点：agent_loop 命名空间
        return fm

    # B1 直接回答
    fm = install([_resp(content="你好，这是最终答案")])
    events = []
    out = al.run_agent_loop([{"role": "user", "content": "hi"}], sse=events.append,
                            tools=[{"type": "function"}], bash_cfg={})
    check("直接回答-返回文本", out == "你好，这是最终答案", out)
    check("直接回答-分片delta",
          "".join(e["content"] for e in events if e["type"] == "delta") == out)
    check("直接回答-多分片实时推送（流式非一次性）",
          len([e for e in events if e["type"] == "delta"]) > 1)
    check("直接回答-无工具事件", not any(e["type"].startswith("tool") for e in events))
    check("直接回答-tools/tool_choice",
          fm.client.chat.completions.calls[0]["tools"] == [{"type": "function"}]
          and fm.client.chat.completions.calls[0]["tool_choice"] == "auto")

    # B2 一轮工具调用后回答
    fm = install([
        _resp(content="我先看一下目录",
              tool_calls=[_tc("c1", "run_bash", {"command": "echo hello-from-bash"})]),
        _resp(content="目录内容已获取"),
    ])
    events = []
    out = al.run_agent_loop([{"role": "user", "content": "列出当前目录"}], sse=events.append,
                            tools=[{"type": "function"}], bash_cfg={})
    check("工具轮-最终文本", out.endswith("目录内容已获取"), out)
    # 工具轮中的模型思考：流式期间先按 delta 实时推送，再发 delta_retract
    # 让前端撤回到思考块（不进最终答案）
    deltas_b2 = "".join(e["content"] for e in events if e["type"] == "delta")
    check("工具轮-思考实时推送过", "我先看一下目录" in deltas_b2, deltas_b2)
    retracts = [e for e in events if e["type"] == "delta_retract"]
    check("工具轮-思考被delta_retract撤回", len(retracts) == 1
          and retracts[0]["content"] == "我先看一下目录")
    check("工具轮-思考不进最终答案", "我先看一下目录" not in out, out)
    tcs = [e for e in events if e["type"] == "tool_call"]
    trs = [e for e in events if e["type"] == "tool_result"]
    check("工具轮-tool_call事件", len(tcs) == 1 and tcs[0]["name"] == "run_bash"
          and tcs[0]["call_id"] == "c1")
    check("工具轮-tool_result事件", len(trs) == 1 and trs[0]["ok"] is True
          and "hello-from-bash" in json.loads(trs[0]["result"])["stdout"])
    second = fm.client.chat.completions.calls[1]["messages"]
    tool_msg = [m for m in second if m["role"] == "tool"][0]
    check("工具轮-tool_call_id匹配", tool_msg["tool_call_id"] == "c1")
    check("工具轮-tool消息content是JSON", "hello-from-bash" in tool_msg["content"])

    # B3 超轮数：不再裸停——先推 agent_end(max_rounds)，再做一次不带 tools
    # 的收尾调用，让模型基于已执行步骤输出总结（保证有交付物）
    fm = install(
        [_resp(tool_calls=[_tc("c1", "run_bash", {"command": "echo loop"})])] * 3
        + [_resp(content="已执行 3 步，循环未收敛，以下是阶段性总结")]
    )
    events = []
    out = al.run_agent_loop([{"role": "user", "content": "loop"}], sse=events.append,
                            tools=[{"type": "function"}], bash_cfg={}, max_rounds=3)
    check("超轮数-agent_end事件", any(e["type"] == "agent_end" and e["reason"] == "max_rounds"
                                     for e in events))
    check("超轮数-无error裸停", not any(e["type"] == "error" for e in events))
    check("超轮数-带tools只调3次", len(fm.client.chat.completions.calls) == 4)  # 3轮工具 + 1次收尾
    check("超轮数-收尾总结有输出", "阶段性总结" in out, out)
    deltas = "".join(e["content"] for e in events if e["type"] == "delta")
    check("超轮数-总结走delta推送", "阶段性总结" in deltas)

    # B4 未知工具
    install([_resp(tool_calls=[_tc("c1", "delete_everything", {})]), _resp(content="结束")])
    events = []
    al.run_agent_loop([{"role": "user", "content": "x"}], sse=events.append,
                      tools=[{"type": "function"}], bash_cfg={})
    trs = [e for e in events if e["type"] == "tool_result"]
    check("未知工具-ok=False", trs and trs[0]["ok"] is False and "未知工具" in trs[0]["result"])

    # B5 参数解析：非法 JSON 不再静默变成空命令，而是带 __parse_error__ 标记，
    # 由 _parse_error_result 把原因 + 修正提示回喂模型（避免它拿空命令反复重试）
    bad = al._parse_arguments("{bad json")
    check("非法JSON参数→错误标记", "__parse_error__" in bad)
    hint = al._parse_error_result(bad)
    check("非法参数有修正提示",
          bool(hint) and hint["ok"] is False and "合法 JSON" in hint["stderr"])
    check("dict参数直通", al._parse_arguments({"command": "ls"}) == {"command": "ls"})

    # B6 对象形态 tool_calls
    class _FN:
        name = "run_bash"
        arguments = '{"command":"echo obj"}'

    class _TCO:
        id = "c9"
        function = _FN()

    class _MSG:
        role = "assistant"
        content = None
        tool_calls = [_TCO()]

    norm = al._normalize_tool_calls(_MSG())
    check("对象形态tool_calls", norm[0]["id"] == "c9" and norm[0]["name"] == "run_bash")

    # B7 黑名单经循环拒绝
    install([_resp(tool_calls=[_tc("c1", "run_bash", {"command": "rm -rf /"})]),
             _resp(content="已拒绝")])
    events = []
    al.run_agent_loop([{"role": "user", "content": "x"}], sse=events.append,
                      tools=[{"type": "function"}],
                      bash_cfg={"blocked_patterns": ["rm -rf /"]})
    trs = [e for e in events if e["type"] == "tool_result"]
    check("黑名单经循环拒绝", trs and trs[0]["ok"] is False and "黑名单" in trs[0]["result"])

    # B8 stop_event 中断
    fm = install([_resp(content=" should not happen ")])
    ev = threading.Event()
    ev.set()
    events = []
    out = al.run_agent_loop([{"role": "user", "content": "x"}], sse=events.append,
                            stop_event=ev, tools=[{"type": "function"}])
    check("stop_event-不调用模型", len(fm.client.chat.completions.calls) == 0)
    check("stop_event-仅推agent_end事件",
          out == "" and [e["type"] for e in events] == ["agent_end"]
          and events[0]["reason"] == "stopped",
          events)

    # B9 静默模式（sse=None）
    install([_resp(content="安静模式")])
    out = al.run_agent_loop([{"role": "user", "content": "x"}], tools=[{"type": "function"}])
    check("静默模式", out == "安静模式")


def test_sanitize_messages():
    """出口清洗：内部字段剥离、空 content 兜底、相邻同角色合并。"""
    from app.llm import sanitize_messages, _thinking_extra_body

    def eq(name, got, want):
        global PASSED
        check(name, got == want, f"got={got!r} want={want!r}")
        PASSED += 1

    # 内部字段剥离
    eq("字段剥离", sanitize_messages(
        [{"id": "x", "role": "user", "content": "hi", "include_in_context": True}]),
       [{"role": "user", "content": "hi"}])

    # 连续同角色合并（tasks 场景的 [.., user(需求), user(任务指令)]）
    eq("连续user合并", sanitize_messages([
        {"role": "system", "content": "S"},
        {"role": "user", "content": "需求A"},
        {"role": "user", "content": "任务1指令"},
    ]), [{"role": "system", "content": "S"},
        {"role": "user", "content": "需求A\n\n任务1指令"}])

    # 正常 user/assistant 交替不合并
    eq("交替不合并", sanitize_messages([
        {"role": "user", "content": "q"}, {"role": "assistant", "content": "a"},
    ]), [{"role": "user", "content": "q"}, {"role": "assistant", "content": "a"}])

    # 三条连续压成一条
    eq("三条连续", [m["role"] for m in sanitize_messages([
        {"role": "user", "content": "1"},
        {"role": "user", "content": "2"},
        {"role": "user", "content": "3"},
    ])], ["user"])

    # 空 content 占位不引入空行
    eq("空占位跳过", sanitize_messages([
        {"role": "user", "content": "a"}, {"role": "user", "content": ""},
    ]), [{"role": "user", "content": "a"}])

    # 全空兜底为一条空格 user
    eq("全空兜底", sanitize_messages([
        {"role": "user", "content": ""}, {"role": "user", "content": ""},
    ]), [{"role": "user", "content": " "}])

    # ChatMessage 对象形态兼容
    class _CM:
        role = "user"
        content = "对象形态"

    eq("对象形态", sanitize_messages([_CM()]),
       [{"role": "user", "content": "对象形态"}])

    # 无 role 跳过
    eq("无role跳过", sanitize_messages([{"content": "x"}, None, "字符串"]), [])

    # 内部辅助调用（摘要 512 / 规划 1024）强制关闭 thinking，与全局配置无关；
    # 主对话跟随 disable_thinking，当前两份配置为 false = 开启思考
    eq("内部调用强制关思考", _thinking_extra_body(True),
       {"chat_template_kwargs": {"enable_thinking": False}})


if __name__ == "__main__":
    test_bash_tool()
    test_agent_loop()
    test_sanitize_messages()
    print(f"\n✅ 全部通过（{PASSED} 项断言）")
