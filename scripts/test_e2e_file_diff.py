"""
后端闭环验证：用假模型跑一次真实 run_agent_loop，确认
  ① run_bash 改文件后确实发出独立 file_diff 事件；
  ② tool_call 带 command_kind（命令类型标签）；
  ③ diff **不回喂模型**——下一轮 messages 里只有工具原始结果，
     没有 changes / @@ hunk / file_diff 字段（前缀缓存身份不受影响）。

不发真实模型请求、不启服务、不动用户工作空间，全部在临时目录里完成。

    D:/soft/miniconda/envs/myenv/python.exe scripts/test_e2e_file_diff.py
"""
from __future__ import annotations

import copy
import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import agent_loop  # noqa: E402
from app.tools import bash_tool_schema  # noqa: E402

PASS = 0
FAIL = 0


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("PASS  " + name)
    else:
        FAIL += 1
        print("FAIL  " + name + (("  -> " + str(extra)) if extra else ""))


def eq(name, got, want):
    check(name, got == want, f"got={got!r} want={want!r}")


def test_external_target():
    """复现真实场景：模型用 ~/... 把文件写到工作空间根之外（桌面等）。

    这类路径既不在 _diff_roots 也不在 allowed_roots，旧实现完全抓不到，
    只能靠命令解析出的定点路径补上。命令刻意用 ``~/`` 而不是 Windows
    绝对路径，与 Qwen 实际生成的写法一致（也正好绕开 check_paths_allowed
    对绝对路径的检查）。
    """
    home = os.path.expanduser("~")
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        ws = root / "workspace"
        ws.mkdir()
        outside = root / "outside"
        outside.mkdir()
        target = outside / "ext.txt"

        rel = os.path.relpath(target, home)
        if rel.startswith(".."):
            check("临时目录位于家目录下（可构造 ~/ 命令）", False, rel)
            return
        # 注意：~/ 不能放进引号，否则 shell 不做波浪号展开（与真实命令一致）
        cmd = "printf 'external\\n' > ~/%s" % rel.replace("\\", "/")

        events: list[dict] = []
        seen: list[list] = []
        call_no = [0]

        def fake_stream(model, kwargs, *, sse, stop_event=None, **_kw):
            call_no[0] += 1
            seen.append(copy.deepcopy(kwargs.get("messages") or []))
            if call_no[0] == 1:
                return {
                    "content": "",
                    "tool_calls": [{"id": "call-ext", "name": "run_bash",
                                    "arguments": json.dumps({"command": cmd})}],
                    "finish_reason": "tool_calls", "pushed": True,
                    "error": None, "cache": None,
                }
            return {"content": "改好了", "tool_calls": [],
                    "finish_reason": "stop", "pushed": True,
                    "error": None, "cache": None}

        original = agent_loop._stream_model_call
        agent_loop._stream_model_call = fake_stream
        try:
            agent_loop.run_agent_loop(
                [{"role": "user", "content": "在家目录外建个文件"}],
                model=SimpleNamespace(model_id="fake-model", client=None),
                sse=events.append,
                tools=[bash_tool_schema()],
                bash_cfg={
                    "enabled": True, "timeout_seconds": 15,
                    "max_output_chars": 4000,
                    "allowed_roots": [str(ws)],   # 刻意不含 outside
                    "_diff_roots": [str(ws)],
                },
                cwd=str(ws), max_rounds=3,
            )
        finally:
            agent_loop._stream_model_call = original

        results = [e for e in events if e.get("type") == "tool_result"]
        check("范围外 bash 执行成功",
              bool(results and results[0].get("ok")), results)
        check("文件确实被写到范围外", target.exists(), str(target))

        diffs = [e for e in events if e.get("type") == "file_diff"]
        eq("范围外改动发出 file_diff 事件", len(diffs), 1)
        if diffs:
            ch = diffs[0].get("changes") or []
            eq("范围外改动命中 1 个文件", len(ch), 1)
            if ch:
                eq("范围外文件状态", ch[0].get("status"), "added")
                check("路径显示 ~/... 而非 basename",
                      str(ch[0].get("path", "")).startswith("~/")
                      and str(ch[0].get("path", "")).endswith("ext.txt"),
                      ch[0].get("path"))
                check("新增行含 external",
                      any(r.get("t") == "add" and r.get("s") == "external"
                          for r in ch[0].get("lines", [])))
        blob = json.dumps(seen, ensure_ascii=False)
        check("范围外 diff 仍未回喂模型",
              "file_diff" not in blob and '"changes"' not in blob)


def main():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        target = root / "note.txt"
        target.write_text("before\n", encoding="utf-8")

        events: list[dict] = []
        seen_messages: list[list] = []
        call_no = [0]

        def fake_stream(model, kwargs, *, sse, stop_event=None, **_kw):
            call_no[0] += 1
            seen_messages.append(copy.deepcopy(kwargs.get("messages") or []))
            if call_no[0] == 1:
                return {
                    "content": "",
                    "tool_calls": [{"id": "call-1", "name": "run_bash",
                                    "arguments": json.dumps(
                                        {"command": "echo after > note.txt"})}],
                    "finish_reason": "tool_calls", "pushed": True,
                    "error": None, "cache": None,
                }
            return {
                "content": "已改好", "tool_calls": [],
                "finish_reason": "stop", "pushed": True,
                "error": None, "cache": None,
            }

        original = agent_loop._stream_model_call
        agent_loop._stream_model_call = fake_stream
        try:
            text = agent_loop.run_agent_loop(
                [{"role": "user", "content": "把 note.txt 改成 after"}],
                model=SimpleNamespace(model_id="fake-model", client=None),
                sse=events.append,
                tools=[bash_tool_schema()],
                bash_cfg={
                    "enabled": True,
                    "timeout_seconds": 15,
                    "max_output_chars": 4000,
                    "allowed_roots": [str(root)],
                    "_diff_roots": [str(root)],
                },
                cwd=str(root),
                max_rounds=3,
            )
        finally:
            agent_loop._stream_model_call = original

        types = [e.get("type") for e in events]
        diffs = [e for e in events if e.get("type") == "file_diff"]
        calls = [e for e in events if e.get("type") == "tool_call"]
        results = [e for e in events if e.get("type") == "tool_result"]

        eq("假模型被调用 2 轮", call_no[0], 2)
        eq("最终答案", text, "已改好")
        eq("发出 1 条 tool_call", len(calls), 1)
        eq("发出 1 条 tool_result", len(results), 1)
        eq("发出 1 条 file_diff", len(diffs), 1)
        eq("bash 命令真的改了文件", target.read_text(encoding="utf-8").strip(), "after")
        eq("command_kind = write", calls[0].get("command_kind") if calls else None, "write")

        if diffs:
            d = diffs[0]
            eq("file_diff 带轮次", d.get("round"), 1)
            eq("file_diff 带 call_ids", d.get("call_ids"), ["call-1"])
            ch = d.get("changes") or []
            eq("diff 命中 1 个文件", len(ch), 1)
            if ch:
                eq("diff 路径", ch[0].get("path"), "note.txt")
                eq("diff 状态", ch[0].get("status"), "modified")
                ok_add = any(r.get("t") == "add" and r.get("s") == "after"
                             for r in ch[0].get("lines", []))
                ok_del = any(r.get("t") == "del" and r.get("s") == "before"
                             for r in ch[0].get("lines", []))
                check("红绿行含新增 after", ok_add)
                check("红绿行含删除 before", ok_del)
            check("file_diff 事件在 tool_result 之后",
                  "tool_result" in types and
                  types.index("file_diff") > types.index("tool_result"))

        # 关键：diff 绝不进模型上下文
        blob = json.dumps(seen_messages, ensure_ascii=False)
        check("第 2 轮 messages 不含 file_diff 字段", "file_diff" not in blob)
        check("第 2 轮 messages 不含 hunk 头", "@@ -" not in blob)
        check("第 2 轮 messages 不含 changes 字段", '"changes"' not in blob)
        tool_msgs = [m for msgs in seen_messages for m in msgs
                     if isinstance(m, dict) and m.get("role") == "tool"]
        eq("回喂模型的 tool 消息数", len(tool_msgs), 1)
        if tool_msgs:
            payload = json.loads(tool_msgs[0]["content"])
            check("tool 结果仍是原始结构",
                  "ok" in payload and "stdout" in payload and "changes" not in payload,
                  list(payload))

    test_external_target()
    print(f"\n== 合计 {PASS + FAIL} 项：PASS {PASS} / FAIL {FAIL} ==")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
