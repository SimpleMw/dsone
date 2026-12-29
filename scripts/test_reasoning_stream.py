# -*- coding: utf-8 -*-
"""thinking 恢复（方案 B）回归：思考片段全链路可见 + 内部辅助调用仍强制关闭。

覆盖：
  * 配置：三份 config 的 disable_thinking=false；compute_identity 随开关变化
    （提醒：历史会话下一轮 KV 必然全 miss 一次，属预期）；
  * llm：_thinking_extra_body(force_disable) / _reasoning_budget_extra_body /
    _create_with_fallback 传参与降级；call_llm(force_disable_thinking=True)
    强制关；三处内部调用点静态断言；
  * agent_loop._stream_model_call：reasoning_content 实时推 reasoning 事件、
    有 tool_calls 时也不丢、返回 reasoning 字段、只有思考时兜底当答案；
  * llm.stream_llm：reasoning_content 实时 yield、与 content 同片不丢、
    无正文时兜底；
  * server：/api/tasks 转发 reasoning 带 task_index；sub_sse 同时认
    reasoning 与 delta_retract；sse_agent 两种事件都落盘；
  * 前端无需改动：TASK_EVENT_TYPES 含 reasoning / delta_retract。

运行：D:/soft/miniconda/envs/myenv/python.exe scripts/test_reasoning_stream.py
"""
from __future__ import annotations
from server_sources import server_code, server_ast  # noqa: E402

import json
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import agent_loop as AL  # noqa: E402
# 拆分后 _stream_model_call / _create_with_fallback 住在 agent_tools_exec；
# 测试打桩点（AL._create_with_fallback）与主循环共用 agent_loop 命名空间，
# 故流式主路径测试直接指向实现所在模块。
from app import agent_tools_exec as ATE  # noqa: E402
from app import llm as L  # noqa: E402
from app.context_manager import compute_identity  # noqa: E402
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

OFF = {"chat_template_kwargs": {"enable_thinking": False}}


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        print("FAIL:", name, detail)


def src(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def ns(**kw):
    return types.SimpleNamespace(**kw)


class FakeStream:
    """带 close() 的假流，兼容 agent_loop / stream_llm 的 finally。"""

    def __init__(self, chunks):
        self._it = iter(list(chunks))

    def __iter__(self):
        return self

    def __next__(self):
        return next(self._it)

    def close(self):
        pass


class Recorder:
    def __init__(self):
        self.calls: list[dict] = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return ns(choices=[ns(message=ns(content="ok", reasoning_content=None))])


class FakeModel:
    model_id = "fake"
    client = None
    custom_role_conversions = None

    def __init__(self, client=None):
        self.client = client

    def _prepare_completion_kwargs(self, **kw):
        return {"model": self.model_id, "messages": kw.get("messages")}


# ---------------- 1. 配置层 ----------------
def test_config():
    for rel in ("config.json", "config.example.json"):
        d = json.loads((ROOT / rel).read_text(encoding="utf-8"))
        check(f"{rel} 开启 thinking", d["model"]["disable_thinking"] is False)
    user_cfg = Path.home() / ".dsone" / "config.json"
    if user_cfg.exists():
        d = json.loads(user_cfg.read_text(encoding="utf-8"))
        check("用户级配置开启 thinking", d["model"]["disable_thinking"] is False)
    check("compute_identity 随开关变化",
          compute_identity(disable_thinking=True)
          != compute_identity(disable_thinking=False))


# ---------------- 2. llm 出口控制 ----------------
def test_llm_switches():
    orig_cfg = L.DEFAULT_CONFIG
    orig_get_model = L._get_model
    try:
        BUDGET = {"reasoning_budget_tokens": L.DEFAULT_REASONING_BUDGET_TOKENS}
        L.DEFAULT_CONFIG = {"disable_thinking": False}
        check("配置开 thinking → 不加关思考参数", L._thinking_extra_body() is None)
        check("force_disable 强制关", L._thinking_extra_body(True) == OFF)
        check("开 thinking → 带逐请求思考预算",
              L._reasoning_budget_extra_body() == BUDGET)
        check("force_disable 时不发思考预算",
              L._reasoning_budget_extra_body(True) == {})

        c = ns(chat=ns(completions=Recorder()))
        L._create_with_fallback(c, {"model": "m"})
        check("主对话发思考预算",
              c.chat.completions.calls[-1].get("extra_body") == BUDGET)
        L._create_with_fallback(c, {"model": "m"}, force_disable_thinking=True)
        check("force 时只发关思考参数",
              c.chat.completions.calls[-1].get("extra_body") == OFF)

        L._get_model = lambda config=None: FakeModel(c)
        L.call_llm([{"role": "user", "content": "hi"}],
                   force_disable_thinking=True)
        check("call_llm 内部调用强制关 thinking",
              c.chat.completions.calls[-1].get("extra_body") == OFF)
        L.call_llm([{"role": "user", "content": "hi"}])
        check("call_llm 默认跟随全局（开 thinking + 预算）",
              c.chat.completions.calls[-1].get("extra_body") == BUDGET)

        L.DEFAULT_CONFIG = {"disable_thinking": True}
        check("配置关 thinking → 加关思考参数", L._thinking_extra_body() == OFF)
        check("关 thinking → 不发思考预算",
              L._reasoning_budget_extra_body() == {})

        # 预算可配置：0 / 非法值 = 关闭，且服务端不认该字段时降级裸发
        L.DEFAULT_CONFIG = {"disable_thinking": False,
                            "reasoning_budget_tokens": 0}
        check("预算设 0 → 不发 extra_body",
              L._reasoning_budget_extra_body() == {})
        c0 = ns(chat=ns(completions=Recorder()))
        L._create_with_fallback(c0, {"model": "m"})
        check("预算设 0 → 裸发请求",
              "extra_body" not in c0.chat.completions.calls[-1])
        L.DEFAULT_CONFIG = {"disable_thinking": False,
                            "reasoning_budget_tokens": "bad"}
        check("预算非整数 → 不发 extra_body",
              L._reasoning_budget_extra_body() == {})

        class RejectBudget(Recorder):
            """模拟旧版服务端：带 reasoning_budget_tokens 时 400，裸发则成功。"""

            def create(self, **kwargs):
                self.calls.append(kwargs)
                if "reasoning_budget_tokens" in (kwargs.get("extra_body") or {}):
                    raise RuntimeError("Error code: 400 - unknown field")
                return ns(choices=[ns(message=ns(content="ok",
                                                 reasoning_content=None))])

        L.DEFAULT_CONFIG = {"disable_thinking": False}
        rec = RejectBudget()
        L._create_with_fallback(ns(chat=ns(completions=rec)), {"model": "m"})
        check("服务端不认预算 → 自动降级重试",
              len(rec.calls) == 2
              and "reasoning_budget_tokens" in (rec.calls[0].get("extra_body") or {})
              and "extra_body" not in rec.calls[1])
    finally:
        L.DEFAULT_CONFIG = orig_cfg
        L._get_model = orig_get_model


# ---------------- 3. agent_loop 流式主路径 ----------------
def test_agent_stream():
    orig = ATE._create_with_fallback
    try:
        chunks = [
            {"choices": [{"delta": {"reasoning_content": "先看目录"}}]},
            {"choices": [{"delta": {"reasoning_content": "，再决定"}}]},
            {"choices": [{"delta": {"content": "我先列一下文件"}}]},
            {"choices": [{"delta": {"tool_calls": [
                {"index": 0, "id": "call_1", "type": "function",
                 "function": {"name": "run_bash",
                              "arguments": '{"command":"ls"}'}}]}}]},
            {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
        ]
        events: list[dict] = []
        ATE._create_with_fallback = (
            lambda client, kwargs, **kw: FakeStream(chunks))
        sres = ATE._stream_model_call(ns(client=None), {"model": "m"},
                                      sse=events.append)
        reasoning = "".join(e["content"] for e in events
                            if e["type"] == "reasoning")
        delta = "".join(e["content"] for e in events if e["type"] == "delta")
        check("工具轮思考实时推 reasoning", reasoning == "先看目录，再决定", reasoning)
        check("工具轮正文仍按 delta 推", delta == "我先列一下文件", delta)
        check("返回 reasoning 字段", sres["reasoning"] == "先看目录，再决定")
        check("有 tool_calls 时思考不丢",
              len(sres["tool_calls"]) == 1 and bool(reasoning))
        check("有正文时不触发兜底", "先看目录" not in delta)

        only_think = [
            {"choices": [{"delta": {"reasoning_content": "预算被思考耗光"}}]},
            {"choices": [{"delta": {}, "finish_reason": "length"}]},
        ]
        events2: list[dict] = []
        ATE._create_with_fallback = (
            lambda client, kwargs, **kw: FakeStream(only_think))
        r2 = ATE._stream_model_call(ns(client=None), {"model": "m"},
                                    sse=events2.append)
        check("只有思考时只留短占位",
              r2["content"] == L.UNFINISHED_ANSWER_PLACEHOLDER)
        check("只有思考时标记 unfinished", r2["unfinished"] is True)
        check("兜底推了占位 delta",
              any(e["type"] == "delta"
                  and e["content"] == L.UNFINISHED_ANSWER_PLACEHOLDER
                  for e in events2))
        check("思考全文不进答案气泡",
              not any(e["type"] == "delta" and "预算被思考耗光" in e["content"]
                      for e in events2))
    finally:
        ATE._create_with_fallback = orig


# ---------------- 4. 普通 chat / /api/tasks 流式 ----------------
def test_chat_stream():
    orig_create = L._create_with_fallback
    orig_get_model = L._get_model
    try:
        chunks = [
            ns(choices=[ns(delta=ns(content=None, reasoning_content="思考A"),
                           finish_reason=None)]),
            ns(choices=[ns(delta=ns(content="正文", reasoning_content="思考B"),
                           finish_reason=None)]),
            ns(choices=[ns(delta=ns(content=None, reasoning_content=None),
                           finish_reason="stop")]),
        ]
        L._create_with_fallback = (
            lambda client, kwargs, **kw: FakeStream(chunks))
        L._get_model = lambda config=None: FakeModel()
        out = list(L.stream_llm([{"role": "user", "content": "hi"}]))
        r = "".join(e["content"] for e in out if e["type"] == "reasoning")
        d = "".join(e["content"] for e in out if e["type"] == "delta")
        check("chat 思考实时 yield", r == "思考A思考B", r)
        check("与 content 同片不丢", d == "正文", d)

        only = [
            ns(choices=[ns(delta=ns(content=None, reasoning_content="只剩思考"),
                           finish_reason="length")]),
        ]
        L._create_with_fallback = (
            lambda client, kwargs, **kw: FakeStream(only))
        out2 = list(L.stream_llm([{"role": "user", "content": "hi"}]))
        check("chat 无正文时只留短占位",
              any(e["type"] == "delta"
                  and e["content"] == L.UNFINISHED_ANSWER_PLACEHOLDER
                  for e in out2))
        check("chat 思考全文不进答案",
              not any(e["type"] == "delta" and "只剩思考" in e["content"]
                      for e in out2))
    finally:
        L._create_with_fallback = orig_create
        L._get_model = orig_get_model


# ---------------- 5. 接线静态断言 ----------------
def test_wiring():
    srv = server_code()
    # 拆分后思考事件接线分布在 agent_loop / agent_tools_exec / agent_subtasks，
    # 拼接检查，锚点与拆分前等价。
    al = "\n".join([src("app/agent_loop.py"),
                    src("app/agent_tools_exec.py"),
                    src("app/agent_subtasks.py")])
    js = _read_app_js()
    check("/api/tasks 转发 reasoning",
          '"type": "reasoning", "task_index": idx' in srv)
    check("摘要两处强制关 thinking",
          srv.count("force_disable_thinking=True") >= 2)
    check("摘要分叉强制关 thinking（api 拆分后在 routes_chat/turn）",
          "force_disable_thinking=True" in src("app/api/routes_chat.py")
          and "force_disable_thinking=True" in src("app/api/turn.py"))
    check("sub_sse 同时认两种思考事件",
          'ty in ("reasoning", "delta_retract")' in al)
    # 按轮分组后两种事件合并进同一分支，统一写 reasoning_delta + rounds 快照
    check("sse_agent 两种思考事件统一落盘",
          't in ("reasoning", "delta_retract")' in srv)
    check("sse_agent 思考按轮累加",
          '_round_slot(r)["reasoning"] += text' in srv)
    check("sse_agent 落盘 rounds 快照",
          '"rounds": _rounds_snapshot()' in srv)
    check("TASK_EVENT_TYPES 含 reasoning", '"reasoning", "tool_call"' in js)
    check("前端思考块渲染存在", "updateReasoningBoxIn" in js)
    check("主对话循环实时推思考",
          'sse({"type": "reasoning", "content": rc})' in al)


if __name__ == "__main__":
    test_config()
    test_llm_switches()
    test_agent_stream()
    test_chat_stream()
    test_wiring()
    print(f"\n{'✅ 全部通过' if FAIL == 0 else '❌ 有失败'}：{PASS} 通过 / {FAIL} 失败")
    sys.exit(1 if FAIL else 0)
