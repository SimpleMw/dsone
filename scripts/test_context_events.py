"""
上下文压缩事件（前端提示条 + 落盘）回归自测。

    D:/soft/miniconda/envs/myenv/python.exe scripts/test_context_events.py
    node scripts/test_ui_context_events.js          # 前端纯函数回归

覆盖 2026-11-19 那次「压缩上下文前端显示 + 落盘」改动踩的坑：

  1. `_persist_context_event` 被顶格插在 `class Handler` 中间，导致
     `_handle_chat` / `_handle_tasks` 等 14 个方法变成模块级函数的嵌套函数。
     `py_compile` 照样通过（语法合法），但重启后核心接口全部失效。
     → 用 AST 直接断言类方法归属，防这类「缩进吃掉半个类」的事故。
  2. `/api/tasks` 路径用了不存在的 `assistant_id` 落盘 → NameError，
     且主 chat 与子任务落盘字段不一致（缺发生时间 / 类型）。
  3. 一轮多次压缩互相覆盖 → `context_events` 按事件 key 累加去重。
  4. 实时 SSE 与历史回放必须用同一份事件（key / time / kind 一致）。

纯本地断言：不连模型、不启服务、不写真实会话与真实配置。
"""
from __future__ import annotations
from server_sources import server_code, server_ast  # noqa: E402

import ast
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import server as srv          # noqa: E402
from app import workspace as ws        # noqa: E402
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


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        print(f"  FAIL {name} {extra}")


def read(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8")


# ---------------------------------------------------------------- 1. 类结构
print("[1] server.py 的 Handler 类结构")
tree = server_ast()
classes = [n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "Handler"]
check("Handler 类存在", len(classes) == 1)
methods = ([m.name for m in classes[0].body
            if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))]
           if classes else [])
for name in ("_handle_chat", "_handle_tasks", "_handle_session_get",
             "_handle_config_reload", "_handle_agent_history_get", "do_POST"):
    check(f"Handler.{name} 是类方法", name in methods, f"(共 {len(methods)} 个方法)")
check("Handler 方法数 >= 50", len(methods) >= 50, f"实际 {len(methods)}")

leaks = []
for node in tree.body:
    if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        continue
    for child in node.body:
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                and (child.name.startswith("_handle_") or child.name == "do_POST"):
            leaks.append(f"{node.name}.{child.name}")
check("没有类方法被吞进模块级函数", not leaks, str(leaks))

srv_src = server_code()
check("_persist_context_event 是模块级 helper",
      any(isinstance(n, ast.FunctionDef) and n.name == "_persist_context_event"
          for n in tree.body))
check("build_context_event 是模块级 helper",
      any(isinstance(n, ast.FunctionDef) and n.name == "build_context_event"
          for n in tree.body))

# ------------------------------------------------------- 2. 事件构造（后端）
print("[2] build_context_event 只在真压缩时产出事件")
base = {"strategy": "passthrough", "dropped_turns": 0, "guard": False,
        "history_tokens": 100, "managed_tokens": 100}
check("完整历史不产事件", srv.build_context_event(base) is None)
check("空 info 不产事件", srv.build_context_event({}) is None)

cases = [
    ("summary", {**base, "summarized": True, "compressed_turns": 8,
                 "summary_tokens": 120, "segments": 2, "fork_index": 1},
     "summary", "compressed_turns"),
    ("fallback", {**base, "fallback": True, "fallback_reason": "模型超时",
                  "dropped_turns": 4}, "fallback_truncate", "fallback_reason"),
    ("guard", {**base, "guard": True, "strategy": "truncate",
               "dropped_turns": 6}, "guard_truncate", "dropped_turns"),
    ("truncate", {**base, "strategy": "truncate", "dropped_turns": 3,
                  "head_kept": 2}, "truncate", "head_kept"),
]
built = {}
for label, info, kind, field in cases:
    ev = srv.build_context_event(info)
    built[label] = ev
    check(f"{label}: 产出事件", ev is not None)
    if ev:
        check(f"{label}: kind={kind}", ev.get("kind") == kind, str(ev.get("kind")))
        check(f"{label}: 带发生时间", bool(ev.get("time")))
        check(f"{label}: 带去重 key", bool(ev.get("key")))
        check(f"{label}: 带 {field}", info.get(field) == ev.get(field))
        check(f"{label}: token 快照", ev.get("history_tokens") == 100
              and ev.get("managed_tokens") == 100)
check("各事件 key 唯一", len({e["key"] for e in built.values() if e}) == len(built))

# ---------------------------------------------------------- 3. 落盘与合并
print("[3] agent-history.json 落盘 / 多事件累加")
with tempfile.TemporaryDirectory() as tmp:
    ev1 = built["truncate"]
    ev2 = srv.build_context_event({**base, "strategy": "truncate",
                                   "dropped_turns": 5})
    srv._persist_context_event(tmp, "msg-1", ev1)
    srv._persist_context_event(tmp, "msg-1", ev2, task_index=2)
    obj = ws.load_agent_history(tmp)
    entry = obj["by_message"]["msg-1"]
    evs = entry.get("context_events") or []
    check("两次压缩都留下", len(evs) == 2, str(len(evs)))
    check("子任务编号落盘", evs[-1].get("task_index") == 2)
    check("事件带发生时间", all(e.get("time") for e in evs))
    check("context 单值兼容旧回放", entry.get("context", {}).get("key") == ev2["key"])

    # 同一事件重复写：按 key 去重，不刷屏
    srv._persist_context_event(tmp, "msg-1", ev1)
    evs2 = ws.load_agent_history(tmp)["by_message"]["msg-1"]["context_events"]
    check("重复 key 不重复落盘", len(evs2) == 2, str(len(evs2)))

    # 其它痕迹写入不影响压缩事件
    ws.save_agent_history(tmp, "msg-1", {"tools": [{"name": "run_bash"}]})
    entry3 = ws.load_agent_history(tmp)["by_message"]["msg-1"]
    check("写 tools 不冲掉事件", len(entry3.get("context_events") or []) == 2
          and len(entry3.get("tools") or []) == 1)

    # 无 folder / 无消息 id 时静默跳过，不抛异常
    try:
        srv._persist_context_event("", "", ev1)
        srv._persist_context_event(tmp, "", ev1)
        check("缺 folder / 消息 id 时安全跳过", True)
    except Exception as exc:  # noqa: BLE001
        check("缺 folder / 消息 id 时安全跳过", False, repr(exc))

    # 落盘文件是合法 JSON，且事件里的字段都可序列化
    raw = (Path(tmp) / "agent-history.json").read_text(encoding="utf-8")
    check("落盘 JSON 可解析", isinstance(json.loads(raw), dict))

# --------------------------------------------------------- 4. 接线静态断言
print("[4] 前后端接线")
check("主 chat 推 context_event",
      'ctx_payload["context_event"] = ctx_event' in srv_src)
check("子任务推 context_event（带编号）",
      'ctx_payload["context_event"] = {**ctx_event, "task_index": idx}' in srv_src)
check("主 chat 按 assistant_id 落盘",
      "_persist_context_event(folder, assistant_id, ctx_event)" in srv_src)
check("子任务按 msg_id 落盘",
      "_persist_context_event(folder, task_msg_ids.get(idx), ctx_event," in srv_src)
check("task_start 下发 msg_id", '"msg_id": task_msg_ids.get(idx)' in srv_src)
check("tasks 路径不再引用未定义的 assistant_id",
      'save_agent_history(folder, assistant_id,\n                                   {"context"' not in srv_src)

ws_src = read("app/workspace.py")
check("合并键含 context_events", '"context", "context_events"' in ws_src)
check("context_events 追加去重", 'if key == "context_events"' in ws_src)

app_js = _read_app_js()
check("主 chat 实时渲染提示条",
      "renderContextChips(bubble.parentElement, obj, bubble)" in app_js)
check("历史回放渲染提示条", "renderContextChips(col, trace);" in app_js)
check("子任务实时渲染提示条", "renderContextChips(col, obj);" in app_js)
check("子任务 context 事件路由到分栏", '"context",' in app_js)
check("样式存在", ".ctx-event-chip" in read("static/styles.css"))
check("上下文策略文档已说明提示条", "压缩提示条" in read("README.md"))

print(f"\n结果：{PASS} 通过 / {FAIL} 失败")
sys.exit(1 if FAIL else 0)
