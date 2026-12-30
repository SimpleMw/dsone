"""
停滞检测 / 进展驱动预算回归（2026-11-19，纯 stub，不依赖 5757 模型服务）。

覆盖：
  1) 重复同一失败命令 → 连续无进展 → stall_warning + 换策略引导 + 硬拦截 + 收尾；
  2) 每轮不同且成功 → 无停滞、预算将尽自动续期、最后一轮不再禁工具；
  3) max_rounds=3 的小预算行为与旧版逐事件一致（兼容 B3 等回归）；
  4) stall_enabled=false 完全退回旧行为；
  5) 静态铁律：不改 L0 提示词 / tools schema / compute_identity，
     新信号只在 tool 结果与 SSE 旁路。
"""
from __future__ import annotations

import json
import sys
from types import SimpleNamespace

sys.path.insert(0, ".")
import app.agent_loop as AL  # noqa: E402
from app import prompt, stall  # noqa: E402
from app.context_manager import compute_identity  # noqa: E402
from pathlib import Path  # noqa: E402
ROOT = Path(__file__).resolve().parent.parent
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

FAILED = 0


def check(name, cond, extra=""):
    global FAILED
    print(("✓" if cond else "✗ FAIL"), name, ("" if cond else str(extra)[:300]))
    if not cond:
        FAILED += 1


def run_case(*, max_rounds, bash_cfg, commands, result_fn, tail="完成"):
    """跑一次 stub 循环，返回 (events, model_calls, executed_commands, text)。"""
    events, calls, exec_log = [], [], []
    orig_stream, orig_exec = AL._stream_model_call, AL._execute_tool

    def fake_stream(model, kwargs, *, sse, stop_event=None, **_kw):
        # 桩对新增采样参数（reasoning_budget 等）保持宽容：契约演进不应误报回归失败
        calls.append(kwargs)
        idx = len(calls) - 1
        if idx >= len(commands):
            return {"content": tail, "pushed": False, "error": None,
                    "cache": None, "finish_reason": "stop", "tool_calls": []}
        cmd = commands[idx]
        return {"content": "", "pushed": True, "error": None, "cache": None,
                "finish_reason": "tool_calls",
                "tool_calls": [{"id": f"c{idx}", "name": "run_bash",
                                "arguments": json.dumps({"command": cmd})}]}

    def fake_exec(name, arguments, bash_cfg=None, cwd=None, **_kw):
        cmd = str((arguments or {}).get("command") or "")
        exec_log.append(cmd)
        return result_fn(cmd, len(exec_log))

    AL._stream_model_call = fake_stream
    AL._execute_tool = fake_exec
    try:
        text = AL.run_agent_loop(
            [{"role": "user", "content": "任务"}],
            sse=events.append,
            model=SimpleNamespace(model_id="stub", client=None),
            tools=[{"type": "function"}],
            bash_cfg=bash_cfg,
            max_rounds=max_rounds,
            request_prompt="",
        )
    finally:
        AL._stream_model_call, AL._execute_tool = orig_stream, orig_exec
    return events, calls, exec_log, text


def results(events):
    out = []
    for e in events:
        if e.get("type") == "tool_result" and e.get("name") == "run_bash":
            try:
                out.append(json.loads(e["result"]))
            except (TypeError, ValueError):
                pass
    return out


def model_results(calls):
    """模型实际看到的 role=tool 正文（引导与 rounds_left 注入在这里，不在 SSE 卡片里）。"""
    out = []
    for c in calls:
        for m in c.get("messages") or []:
            if isinstance(m, dict) and m.get("role") == "tool":
                try:
                    out.append(json.loads(m.get("content") or ""))
                except (TypeError, ValueError):
                    pass
    return out


# ---------------- 1. 原地打转 ----------------
stall_fail = lambda cmd, n: {  # noqa: E731
    "ok": False, "exit_code": 1, "stdout": "", "stderr": "boom",
    "hint": "先看 stderr", "env": "posix"}
ev1, calls1, exec1, _ = run_case(
    max_rounds=8, bash_cfg={}, commands=["echo same"] * 7,
    result_fn=stall_fail, tail="阶段性总结")
warns = [e for e in ev1 if e.get("type") == "stall_warning"]
res1 = results(ev1)
mres1 = model_results(calls1)
check("重复失败 → 发出 stall_warning 旁路事件", bool(warns), ev1)
check("stall_warning 带递增 streak",
      bool(warns) and any(e.get("streak", 0) >= 3 for e in warns))
check("当轮 tool 结果注入换策略 stall_hint",
      any("换一类方案" in str(r.get("stall_hint") or "") for r in mres1),
      [list(r.keys()) for r in mres1[:2]])
check("原有失败 hint 不被覆盖（模型侧引导是新字段）",
      all(r.get("hint") == "先看 stderr" for r in mres1
          if r.get("stall_hint") and not r.get("stall_blocked")))
check("连续无进展后重复命令被硬拦截（不执行）",
      any(r.get("stall_blocked") for r in res1) and len(exec1) <= 5, exec1)
check("全拦截仍不换策略 → 提前收尾", 
      any(e.get("type") == "agent_end" and e.get("reason") == "max_rounds"
          and e.get("stalled") for e in ev1))
check("小预算不自动续期", not any(e.get("type") == "budget_extended" for e in ev1))
check("stall_warning 是纯 UI 旁路，未追加进 messages",
      all("stall_warning" not in str(m.get("content") or "")
          for c in calls1 for m in c.get("messages", []) if isinstance(m, dict)))

# ---------------- 2. 正常推进 ----------------
step_ok = lambda cmd, n: {  # noqa: E731
    "ok": True, "exit_code": 0, "stdout": f"out-{cmd}", "stderr": "", "env": "posix"}
cmds2 = [f"echo step{i}" for i in range(12)]
ev2, calls2, exec2, text2 = run_case(
    max_rounds=12, bash_cfg={}, commands=cmds2, result_fn=step_ok, tail="全部完成")
exts = [e for e in ev2 if e.get("type") == "budget_extended"]
mres2 = model_results(calls2)
check("每轮有新进展 → 无 stall_warning",
      not any(e.get("type") == "stall_warning" for e in ev2))
check("每轮有新进展 → 无硬拦截",
      not any(r.get("stall_blocked") for r in results(ev2)))
check("预算将尽且有进展 → 自动续期一次", len(exts) == 1 and exts[0].get("added") == 8,
      exts)
check("续期后 rounds_left 变大，模型不会提前摆烂",
      bool(mres2) and max(r.get("rounds_left", 0) for r in mres2) >= 8,
      [r.get("rounds_left") for r in mres2])
check("整个推进过程 rounds_left 从未报 0（不会诱导模型提前收尾）",
      bool(mres2) and all(r.get("rounds_left", 0) > 0 for r in mres2),
      [r.get("rounds_left") for r in mres2])
check("旧意义上的『最后一轮』仍挂工具（不再腰斩改动）",
      len(calls2) >= 12 and "tools" in calls2[11], list(calls2[11].keys()))
check("正常完成走 completed",
      any(e.get("type") == "agent_end" and e.get("reason") == "completed" for e in ev2))
check("正常推进时模型侧无任何停滞引导",
      all("stall_hint" not in r for r in mres2))

# ---------------- 3. 小预算兼容 ----------------
ev3, calls3, exec3, text3 = run_case(
    max_rounds=3, bash_cfg={}, commands=["echo same"] * 3,
    result_fn=stall_fail, tail="阶段性总结")
check("max_rounds=3 仍是 3 工具轮 + 1 收尾", len(calls3) == 4, len(calls3))
check("max_rounds=3 仍发 agent_end(max_rounds)",
      any(e.get("type") == "agent_end" and e.get("reason") == "max_rounds" for e in ev3))
check("max_rounds=3 不触发续期 / 硬拦截",
      not any(e.get("type") == "budget_extended" for e in ev3)
      and not any(r.get("stall_blocked") for r in results(ev3)))
check("max_rounds=3 收尾总结有输出", "阶段性总结" in text3, text3)

# ---------------- 4. 关掉总开关 ----------------
ev4, calls4, exec4, _ = run_case(
    max_rounds=3, bash_cfg={"stall_enabled": False},
    commands=["echo same"] * 3, result_fn=stall_fail, tail="阶段性总结")
check("stall_enabled=false 无停滞事件",
      not any(e.get("type") in ("stall_warning", "budget_extended") for e in ev4))
check("stall_enabled=false tool 结果无任何 stall 字段",
      all(not any(k.startswith("stall_") for k in r)
          for r in model_results(calls4) + results(ev4)))
check("stall_enabled=false 模型调用次数与旧版一致", len(calls4) == 4, len(calls4))

# ---------------- 4.5 连续无文件改动引导 ----------------
# 只读探索（每轮不同命令、成功、无文件改动）→ streak 被 sig 变化清零，
# 但 no_change_rounds 独立递增；达到阈值后注入 no_change_hint。
read_ok = lambda cmd, n: {  # noqa: E731
    "ok": True, "exit_code": 0, "stdout": f"read-{cmd}", "stderr": "", "env": "posix"}
cmds_read = [f"cat file{i}.txt" for i in range(6)]
ev_nc, calls_nc, exec_nc, _ = run_case(
    max_rounds=8, bash_cfg={}, commands=cmds_read, result_fn=read_ok, tail="调研完成")
mres_nc = model_results(calls_nc)
check("只读探索不触发 stall_warning（streak 被 sig 变化清零）",
      not any(e.get("type") == "stall_warning" for e in ev_nc))
check("只读探索达到阈值后注入 no_change_hint",
      any("只读探索提醒" in str(r.get("no_change_hint") or "") for r in mres_nc),
      [list(r.keys()) for r in mres_nc[:3]])
check("no_change_hint 不覆盖原有 hint",
      all(r.get("hint") != "只读探索提醒" for r in mres_nc))
# 阈值可调：no_change_threshold=2 时更早触发
ev_nc2, calls_nc2, _, _ = run_case(
    max_rounds=6, bash_cfg={"stall_no_change_threshold": 2},
    commands=cmds_read[:5], result_fn=read_ok, tail="完成")
mres_nc2 = model_results(calls_nc2)
check("no_change_threshold=2 时第 2 轮即注入引导",
      any("只读探索提醒" in str(r.get("no_change_hint") or "") for r in mres_nc2),
      [r.get("no_change_hint") for r in mres_nc2])
# 关掉总开关 → 无 no_change 字段
ev_nc3, calls_nc3, _, _ = run_case(
    max_rounds=6, bash_cfg={"stall_enabled": False},
    commands=cmds_read[:5], result_fn=read_ok, tail="完成")
check("stall_enabled=false 无 no_change_hint",
      all("no_change_hint" not in r for r in model_results(calls_nc3)))

# ---------------- 5. 纯函数与铁律 ----------------
check("命令归一化抹掉时间戳",
      stall.command_key("echo 2026-11-19_14-22-52")
      == stall.command_key("echo 2026-11-19_15-00-00"))
check("不同命令指纹不同", stall.command_key("ls") != stall.command_key("cat"))
check("动态字段不进结果指纹",
      stall.result_key({"ok": True, "stdout": "a"})
      == stall.result_key({"ok": True, "stdout": "a", "rounds_left": 3,
                           "stall_streak": 2, "stall_hint": "x"}))
check("L0 工具提示词未被改动（不含 stall_）",
      "stall_" not in prompt.BASH_TOOL_PROMPT)
base = compute_identity(model_id="m", api_base="b", tool_names=["run_bash"])
check("compute_identity 不含 tools.bash 运行时参数",
      base == compute_identity(model_id="m", api_base="b", tool_names=["run_bash"]))
src = open("app/stall.py", encoding="utf-8").read()
check("stall 模块不写 messages / 不改 system",
      "system_prompt" not in src and "append" not in src.split("class StallTracker")[0])
cfg = stall.resolve_config({"stall_threshold": 999, "stall_extension_rounds": -1,
                            "stall_enabled": "false"})
check("脏配置被钳制到合法范围",
      cfg["threshold"] == 20 and cfg["extension_rounds"] == 0
      and cfg["enabled"] is False, cfg)
js = _read_app_js()
check("前端父循环登记两个新 SSE 事件",
      'obj.type === "stall_warning"' in js and 'obj.type === "budget_extended"' in js)
check("子任务事件路由（TASK_EVENT_TYPES / handleTaskChunk）含新类型",
      '"stall_warning", "budget_extended"' in js
      and 'obj.type === "stall_warning" || obj.type === "budget_extended"' in js)
check("agent_end 按 stalled 细分收尾文案", "obj.stalled" in js)

print(f"\n[test_stall_detection] PASS/FAIL -> FAIL={FAILED}")
sys.exit(1 if FAILED else 0)
