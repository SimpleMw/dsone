# -*- coding: utf-8 -*-
"""第 4 条回归：收尾轮半成品旁路 + 结束状态落盘（假模型，无需真实推理）。

覆盖：
  * _strip_text_tool_calls：被 max_tokens 截断的未闭合 <tool_call> 块整体丢弃，
    Qwen 系 <function_calls><invoke ...> 容器同样剥离；
  * _extract_text_tool_calls：<invoke name=...> + <parameter name=...> 解析成
    结构化 tool_calls；
  * _is_unfinished_answer：思考复述 / thinking 续写（片段重合率）/ 文本工具
    标记 / 占位判成半成品，正常长答案不误判（否则用户发「继续」时模型无从接起）；
  * run_agent_loop：半成品原文走 delta_retract(unfinished) 旁路，气泡与
    context.json 只留短占位，result_meta / agent_end 带诊断字段；
  * save_agent_history：completion 段落盘且不覆盖 end_reason；
  * 接线静态断言（server / workspace / 前端）。

运行：D:/soft/miniconda/envs/myenv/python.exe scripts/test_final_round.py
"""
from __future__ import annotations
from server_sources import server_code, server_ast  # noqa: E402

import json
import sys
import tempfile
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import agent_loop as AL  # noqa: E402
from app import llm as L  # noqa: E402
from app.workspace import load_agent_history, save_agent_history  # noqa: E402
# --- app.js split helper: concatenate all split files for string-presence checks ---
_APP_JS_SPLIT_FILES = ['app-core.js', 'app-mcp.js', 'app-chat.js', 'app-tools.js', 'app-workspace.js', 'app-tasks.js', 'app-voice.js']
def _read_app_js():
    """Read all app-*.js split files and return concatenated content."""
    parts = []
    for _f in _APP_JS_SPLIT_FILES:
        _p = ROOT / "static" / _f
        if _p.exists():
            parts.append(_p.read_text(encoding="utf-8"))
    return "\n".join(parts)

PASS = 0
FAIL = 0
PLACEHOLDER = L.UNFINISHED_ANSWER_PLACEHOLDER


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        print("FAIL:", name, detail)


FC_OPEN = "<" + "function_calls" + ">"
FC_CLOSE = "</" + "function_calls" + ">"
IV_OPEN = "<" + "invoke"
IV_CLOSE = "</" + "invoke" + ">"


def _qwen_call(command: str = "sed -n 615,625p app/workspace.py") -> str:
    return (FC_OPEN + "\n" + IV_OPEN + ' name="run_bash">\n'
            + '<parameter name="command">' + command + "</parameter>\n"
            + IV_CLOSE + "\n" + FC_CLOSE)


def _reasoning_continuation():
    """thinking 通道中途切到 content：正文是思考的续写 + 反复重写同一份计划。"""
    plan = ("**1. `app/workspace.py`** — add set_session_archived() and list flag.\n"
            "**2. `app/server.py`** — two POST handlers, archived tree payload.\n"
            "**3. `static/app.js`** — archive button, archived group, CSS.\n"
            "**4. `app/tools.py`** — search_history tool + registry entry.\n")
    reasoning = plan * 8 + "q = (query or"
    content = ").strip()\n    if not q:\n        return {}\n" + plan * 12
    return content, reasoning


def test_strip() -> None:
    unclosed = ("结论甲<tool_call>\n<function=run_bash>\n"
                "<parameter=command>sed -n 1,5p app.js")
    check("未闭合 tool_call 块整体丢弃",
          AL._strip_text_tool_calls(unclosed) == "结论甲",
          repr(AL._strip_text_tool_calls(unclosed)))
    check("闭合块正常剥离",
          AL._strip_text_tool_calls("A<tool_call>x</tool_call>B"
                                    "<tool_call>y</tool_call>C") == "ABC")
    check("无标记原样返回",
          AL._strip_text_tool_calls("正常答案") == "正常答案")
    check("闭合 function_calls 容器整体剥离",
          AL._strip_text_tool_calls("结论甲" + _qwen_call() + "结论乙")
          == "结论甲结论乙",
          repr(AL._strip_text_tool_calls("结论甲" + _qwen_call() + "结论乙")))
    check("未闭合 function_calls 容器从标记起丢弃",
          AL._strip_text_tool_calls("结论甲" + _qwen_call().replace(FC_CLOSE, ""))
          == "结论甲")
    check("单独 invoke 块剥离",
          AL._strip_text_tool_calls(
              "A" + IV_OPEN + ' name="run_bash">'
              '<parameter name="command">ls</parameter>' + IV_CLOSE + "B")
          == "AB")


def test_extract_qwen() -> None:
    calls = AL._extract_text_tool_calls(_qwen_call("echo hello &amp; ls"))
    check("invoke 解析出 1 个调用", len(calls) == 1, repr(calls))
    if calls:
        check("invoke name= 解析", calls[0]["name"] == "run_bash")
        args = json.loads(calls[0]["arguments"])
        check("parameter name= 解析 + HTML 反转义",
              args.get("command") == "echo hello & ls", repr(args))
    legacy = ("<tool_call>\n<function=run_bash>\n"
              "<parameter=command>sed -n 1,5p app.js</parameter>\n</tool_call>")
    old = AL._extract_text_tool_calls(legacy)
    check("旧 tool_call 形态仍可解析",
          len(old) == 1 and old[0]["name"] == "run_bash"
          and json.loads(old[0]["arguments"]).get("command")
          == "sed -n 1,5p app.js", repr(old))


def test_detect() -> None:
    think = "我先想一下这个任务该怎么做。" * 120   # > 500 字符
    check("思考复述进正文 → 半成品",
          AL._is_unfinished_answer(think + "我要去跑 sed", think))
    check("含文本工具标记 → 半成品",
          AL._is_unfinished_answer("计划如下<tool_call>x</tool_call>", ""))
    check("占位本身 → 半成品",
          AL._is_unfinished_answer(PLACEHOLDER, ""))
    check("正常长答案不误判",
          not AL._is_unfinished_answer("这是一篇正常但很长的答案。" * 100, ""))
    check("空正文不算半成品", not AL._is_unfinished_answer("", ""))

    cont, think2 = _reasoning_continuation()
    ratio = AL._reasoning_overlap_ratio(cont, think2)
    check("thinking 续写型正文 → 半成品",
          AL._is_unfinished_answer(cont, think2),
          "overlap=%.3f len=%d" % (ratio, len(cont)))
    check("续写型正文确实超长", len(cont) >= 2000, str(len(cont)))
    check("Qwen 纯工具调用文本 → 半成品",
          AL._is_unfinished_answer(_qwen_call(), ""))
    check("孤立 <invoke 前缀不误判半成品",
          not AL._is_unfinished_answer(
              "示例标签 <invoke_something> 说明文本，不是工具调用。" * 100, ""))
    check("孤立 <invoke 前缀不误删正文",
          AL._strip_text_tool_calls(
              "说明文本里提到 <invoke_something> 只是举例。") ==
          "说明文本里提到 <invoke_something> 只是举例。")
    normal_long = "这是一篇正常但很长的中文答案，逐条说明方案与结论。" * 120
    check("正常长答案带 reasoning 不误判",
          not AL._is_unfinished_answer(
              normal_long, "内部思考：先看项目结构，再决定怎么改。" * 60))
    check("正常长答案与思考重合率低",
          AL._reasoning_overlap_ratio(normal_long, think2) < 0.6)
    check("短正文即便与思考重合也不误判",
          not AL._is_unfinished_answer(cont[:600], think2))

    # 2026-11-21 13:01 / 13:11 会话复发的另外两类残片
    think_frag = ("模型还在写工具 schema 草稿，参数说明没写完。" * 200) + "</think>"
    check("超长正文含 </think> 残片 → 半成品",
          AL._is_unfinished_answer(think_frag, "本轮思考"),
          "len=%d" % len(think_frag))
    check("短答案引用 think 标签不误判",
          not AL._is_unfinished_answer("示例：<think> 表示思考开始", "本轮思考"))
    cont_frag = '", ...));\n```\nI really don\'t remember exactly. ' * 100
    reason_tail = 'row.appendChild(el("span", "sess'
    check("续写残片 + length + 本轮思考 → 半成品",
          AL._is_unfinished_answer(cont_frag, reason_tail,
                                   finish_reason="length"),
          "head=%r len=%d" % (cont_frag[:1], len(cont_frag)))
    check("续写残片但 finish=stop 不算半成品",
          not AL._is_unfinished_answer(cont_frag, reason_tail,
                                       finish_reason="stop"))
    check("正常长答案被 length 截断仍不算半成品",
          not AL._is_unfinished_answer(normal_long, reason_tail,
                                       finish_reason="length"))
    prev = "前几轮想过的完整方案与代码草稿。" * 200
    check("复述前几轮思考（本轮 reasoning 不同）→ 半成品",
          AL._is_unfinished_answer(prev, "本轮在想别的事情。",
                                   reasoning_all=prev))
    check("跨轮思考与正文无关时不误判",
          not AL._is_unfinished_answer(normal_long, "本轮在想别的事情。",
                                       reasoning_all=prev))


def test_loop_unfinished() -> None:
    raw = ("让我重新梳理一遍改动计划，先看 app.js 再决定怎么改。" * 200
           + "<tool_call>\n<function=run_bash>\n"
             "<parameter=command>sed -n 3607,3625p app.js")
    events: list[dict] = []

    def fake(model, kwargs, *, sse, stop_event=None, **_kw):
        for i in range(0, len(raw), 200):
            sse({"type": "delta", "content": raw[i:i + 200]})
        return {"content": raw, "reasoning": "", "tool_calls": [],
                "finish_reason": "length", "pushed": True, "error": None,
                "unfinished": False}

    orig = AL._stream_model_call
    AL._stream_model_call = fake
    meta: dict = {}
    try:
        text = AL.run_agent_loop(
            [{"role": "system", "content": "sys"},
             {"role": "user", "content": "干活"}],
            model=types.SimpleNamespace(model_id="fake", client=object()),
            sse=events.append, tools=[], max_rounds=2, result_meta=meta)
    finally:
        AL._stream_model_call = orig

    check("返回文本只有短占位", text == PLACEHOLDER, repr(text[:80]))
    retracts = [e for e in events if e["type"] == "delta_retract"]
    check("原文走 delta_retract 旁路",
          len(retracts) == 1 and retracts[0]["content"] == raw
          and retracts[0].get("unfinished") is True)
    # 复现前端 handleChunk 的累积 / 撤回语义，确认 persistContext 只会落占位
    acc = ""
    for e in events:
        if e["type"] == "delta":
            acc += e["content"]
        elif e["type"] == "delta_retract":
            c = e["content"]
            if acc.endswith(c):
                acc = acc[:len(acc) - len(c)]
    check("前端撤回后气泡只剩占位", acc == PLACEHOLDER, repr(acc[:80]))
    check("几万字符不进答案气泡", "sed -n 3607" not in acc)
    check("meta 带 unfinished / finish_reason",
          meta.get("unfinished") is True
          and meta.get("finish_reason") == "length", repr(meta))
    check("meta 仍带 truncated", meta.get("truncated") is True)
    ends = [e for e in events if e["type"] == "agent_end"]
    check("agent_end 带诊断字段",
          bool(ends) and ends[-1].get("unfinished") is True
          and ends[-1].get("finish_reason") == "length")


def _run_fake(raw: str, reasoning: str = "", finish: str = "length"):
    """用假模型跑一轮 agent loop，返回 (最终文本, SSE 事件, result_meta)。"""
    events: list[dict] = []

    def fake(model, kwargs, *, sse, stop_event=None, **_kw):
        for i in range(0, len(raw), 200):
            sse({"type": "delta", "content": raw[i:i + 200]})
        return {"content": raw, "reasoning": reasoning, "tool_calls": [],
                "finish_reason": finish, "pushed": True, "error": None,
                "unfinished": False}

    orig = AL._stream_model_call
    AL._stream_model_call = fake
    meta: dict = {}
    try:
        text = AL.run_agent_loop(
            [{"role": "system", "content": "sys"},
             {"role": "user", "content": "干活"}],
            model=types.SimpleNamespace(model_id="fake", client=object()),
            sse=events.append, tools=[], max_rounds=2, result_meta=meta)
    finally:
        AL._stream_model_call = orig
    return text, events, meta


def _assert_bypass(name: str, text: str, events: list, meta: dict,
                   raw: str) -> None:
    check(name + "：返回文本只有短占位", text == PLACEHOLDER, repr(text[:80]))
    retracts = [e for e in events if e["type"] == "delta_retract"]
    check(name + "：原文走 delta_retract 旁路",
          len(retracts) == 1 and retracts[0]["content"] == raw
          and retracts[0].get("unfinished") is True, repr(retracts[:1]))
    acc = ""
    for e in events:
        if e["type"] == "delta":
            acc += e["content"]
        elif e["type"] == "delta_retract":
            c = e["content"]
            if acc.endswith(c):
                acc = acc[:len(acc) - len(c)]
    check(name + "：前端撤回后气泡只剩占位",
          acc == PLACEHOLDER, repr(acc[:80]))
    check(name + "：meta 带 unfinished", meta.get("unfinished") is True,
          repr(meta))


def test_loop_reasoning_continuation() -> None:
    """2026-11-21 实测场景：思考预算耗尽后草稿切到 content 通道。"""
    cont, think2 = _reasoning_continuation()
    text, events, meta = _run_fake(cont, think2)
    _assert_bypass("thinking 续写", text, events, meta, cont)
    check("续写草稿不进答案气泡", "set_session_archived" not in text)


def test_loop_qwen_text_call() -> None:
    """未闭合的 <function_calls> 文本：剥不掉也不能当最终答案落盘。"""
    raw = FC_OPEN + '\n<parameter name="command">sed -n 1,5p app.js\n'
    text, events, meta = _run_fake(raw, "", finish="stop")
    _assert_bypass("Qwen 文本调用", text, events, meta, raw)


def test_loop_tool_round_think_fragment() -> None:
    """2026-11-21 13:01 实测：工具轮正文是 21726 字符 thinking 残片。

    旧实现只发 delta_retract 撤回 UI，却把原文原样塞进 assistant(tool_calls)，
    于是后续每一轮请求都背着这几万字符（上下文 1.5 万 → 20 万字符）。
    """
    raw = ("模型还在写工具 schema 草稿，参数说明没写完。" * 200) + "</think>"
    events: list[dict] = []
    sent: list[list] = []
    state = {"n": 0}

    def fake(model, kwargs, *, sse, stop_event=None, **_kw):
        state["n"] += 1
        sent.append(kwargs.get("messages") or [])
        if state["n"] == 1:
            for i in range(0, len(raw), 500):
                sse({"type": "delta", "content": raw[i:i + 500]})
            return {"content": raw, "reasoning": "本轮在想工具 schema 怎么写。",
                    "tool_calls": [{"id": "c1", "name": "fake_tool",
                                    "arguments": "{}"}],
                    "finish_reason": "tool_calls", "pushed": True,
                    "error": None, "unfinished": False}
        return {"content": "完成。", "reasoning": "", "tool_calls": [],
                "finish_reason": "stop", "pushed": False, "error": None,
                "unfinished": False}

    trace: list[dict] = []
    orig = AL._stream_model_call
    AL._stream_model_call = fake
    try:
        text = AL.run_agent_loop(
            [{"role": "system", "content": "sys"},
             {"role": "user", "content": "干活"}],
            model=types.SimpleNamespace(model_id="fake", client=object()),
            sse=events.append, tools=[], max_rounds=3, trace_out=trace)
    finally:
        AL._stream_model_call = orig

    steps = [t for t in trace
             if t.get("role") == "assistant" and t.get("tool_calls")]
    check("工具轮轨迹存在", len(steps) == 1, repr(len(steps)))
    if steps:
        check("半成品正文不进 assistant(tool_calls)",
              not (steps[0].get("content") or ""),
              repr(steps[0].get("content"))[:120])
    later_max = [max([len(str(m.get("content") or "")) for m in ms] or [0])
                 for ms in sent[1:]]
    check("后续请求不再背几万字符",
          bool(later_max) and all(n < 2000 for n in later_max), repr(later_max))
    retracts = [e for e in events
                if e["type"] == "delta_retract" and e.get("unfinished")]
    check("工具轮原文走半成品旁路",
          len(retracts) >= 1 and retracts[0]["content"] == raw,
          repr(retracts[:1])[:160])
    check("短计划正文仍保留（不误伤正常工具轮）",
          not AL._is_unfinished_answer("我先跑一下 grep 看看。", "本轮思考"))
    check("最终答案正常返回", "完成" in text, repr(text[-80:]))


def test_history() -> None:
    with tempfile.TemporaryDirectory() as d:
        save_agent_history(d, "msg-1", {"end_reason": "completed"})
        save_agent_history(d, "msg-1", {
            "completion": {"truncated": True, "unfinished": True,
                           "finish_reason": "length", "continue_rounds": 0}})
        entry = load_agent_history(d)["by_message"]["msg-1"]
        check("completion 已落盘",
              (entry.get("completion") or {}).get("finish_reason") == "length")
        check("completion 不覆盖 end_reason",
              entry.get("end_reason") == "completed")
        check("落盘字段不进 context 消息", "messages" not in entry)


def test_loop_empty_answer() -> None:
    """2026-12-30 07:33 实测：模型最后一轮既无正文也无思考（预算全进
    reasoning 通道 / 空响应），旧实现照旧发 agent_end(completed)，前端把
    空白当「完成了」。现在必须标 unfinished 并显式提示。"""
    text, events, meta = _run_fake("", "", finish="stop")
    check("空正文：返回短占位", text == PLACEHOLDER, repr(text[:80]))
    check("空正文：meta 带 unfinished", meta.get("unfinished") is True,
          repr(meta))
    check("空正文：meta 带 detail=answer_empty",
          meta.get("detail") == "answer_empty", repr(meta))
    ends = [e for e in events if e["type"] == "agent_end"]
    check("空正文：agent_end 只发一次", len(ends) == 1, repr(ends))
    check("空正文：agent_end 带 unfinished",
          ends and ends[-1].get("unfinished") is True, repr(ends[-1:]))
    check("空正文：agent_end 带 detail=answer_empty",
          ends and ends[-1].get("detail") == "answer_empty", repr(ends[-1:]))
    check("空正文：发 agent_answer_empty 事件",
          any(e["type"] == "agent_answer_empty" for e in events),
          repr([e["type"] for e in events]))
    acc = "".join(e["content"] for e in events if e["type"] == "delta")
    check("空正文：气泡只留占位", acc == PLACEHOLDER, repr(acc[:80]))


def test_loop_reasoning_fallback() -> None:
    """正文空但本轮思考非空：思考当最终答案（比空白强），不报 unfinished。"""
    think = "结论：openai 有更新（3.37.0 → 3.76.1），另两个已是最新。"
    text, events, meta = _run_fake("", think, finish="stop")
    check("reasoning 兜底：返回思考文本", text == think, repr(text[:80]))
    check("reasoning 兜底：不算 unfinished",
          not meta.get("unfinished"), repr(meta))
    check("reasoning 兜底：detail=answer",
          meta.get("detail") == "answer", repr(meta))
    ends = [e for e in events if e["type"] == "agent_end"]
    check("reasoning 兜底：agent_end 不带 unfinished",
          ends and not ends[-1].get("unfinished"), repr(ends[-1:]))
    check("reasoning 兜底：不发 agent_answer_empty",
          not any(e["type"] == "agent_answer_empty" for e in events))
    acc = "".join(e["content"] for e in events if e["type"] == "delta")
    check("reasoning 兜底：思考进答案气泡", acc == think, repr(acc[:80]))


def test_wiring() -> None:
    srv = server_code()
    wsp = (ROOT / "app/workspace.py").read_text(encoding="utf-8")
    js = _read_app_js()
    check("done 事件写 completion 段", '"completion": {' in srv)
    check("workspace 白名单含 completion", '"completion"' in wsp)
    check("agent_end 带 unfinished / finish_reason",
          '"unfinished": unfinished, "finish_reason": round_finish' in
          (ROOT / "app/agent_loop.py").read_text(encoding="utf-8"))
    check("前端回放读 completion", "trace.completion" in js)
    check("前端 retract 半成品分支", "if (obj.unfinished)" in js)
    check("TASK_EVENT_TYPES 仍含 delta_retract", '"delta_retract"' in js)
    loop_src = (ROOT / "app/agent_loop.py").read_text(encoding="utf-8")
    check("工具轮也做半成品判定",
          "step_unfinished = _is_unfinished_answer(" in loop_src)
    check("工具轮半成品正文清空",
          'content = ""   # 半成品绝不进 messages' in loop_src)
    check("工具轮 retract 带 unfinished 标记",
          '"unfinished": step_unfinished' in loop_src)
    check("主循环累积跨轮思考文本",
          "reasoning_all_parts: list[str] = []" in loop_src)
    # 结束细分（detail）接线：agent_loop 产出 → done/completion 落盘 →
    # 子任务 / worker 的 end_detail
    turn_src = (ROOT / "app/api/turn.py").read_text(encoding="utf-8")
    check("agent_end 带 detail", '"detail": _end_detail' in loop_src
          and '_end_detail = "answer_empty"' in loop_src)
    check("done 事件带 detail", '"detail": str(agent_meta.get("detail") or "")'
          in turn_src)
    check("completion 段落盘 detail", '"detail": str(obj.get("detail") or "")'
          in turn_src)
    check("子任务落盘 end_detail",
          '"end_detail": o.get("detail")' in
          (ROOT / "app/agent_subtasks.py").read_text(encoding="utf-8"))
    check("worker 落盘 end_detail",
          '"end_detail": o.get("detail")' in
          (ROOT / "app/orchestrator.py").read_text(encoding="utf-8"))
    check("workspace 白名单含 end_detail", '"end_detail"' in wsp)
    # 前端展示：detail 必须真的被渲染出来，否则空收尾在面板上仍伪装成「✓ 完成」
    check("llm_log 的 agent_end 带 detail",
          'llm_log.log_event(sse_guarded, "agent_end", request_id=req_id,\n'
          '                              reason=end_reason_holder[0],\n'
          '                              detail=end_detail_holder[0])' in turn_src)
    check("agent-history 落盘 end_detail",
          '"end_detail": end_detail_holder[0]' in turn_src)
    tasks_src = (ROOT / "static/app-tasks.js").read_text(encoding="utf-8")
    check("日志面板读 entry.detail", 'g.detail = entry.detail || ""' in tasks_src)
    check("日志面板区分空收尾 / 模型出错",
          'if (detail === "answer_empty") return "⚠️ 空收尾";' in tasks_src
          and 'if (detail === "model_error") return "✗ 模型出错";' in tasks_src)
    check("日志面板配色不再谎报 ok",
          'detail === "answer_empty" || detail === "model_error" ? "warn" : "ok"'
          in tasks_src)
    chat_src = (ROOT / "static/app-chat.js").read_text(encoding="utf-8")
    check("聊天气泡区分空收尾提示",
          'obj.detail === "answer_empty"' in chat_src
          and "模型未返回正文" in chat_src)


if __name__ == "__main__":
    test_strip()
    test_extract_qwen()
    test_detect()
    test_loop_unfinished()
    test_loop_reasoning_continuation()
    test_loop_qwen_text_call()
    test_loop_tool_round_think_fragment()
    test_loop_empty_answer()
    test_loop_reasoning_fallback()
    test_history()
    test_wiring()
    print(f"\n{'✅ 全部通过' if FAIL == 0 else '❌ 有失败'}：{PASS} 通过 / {FAIL} 失败")
    sys.exit(1 if FAIL else 0)
