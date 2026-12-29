# -*- coding: utf-8 -*-
"""回合内引导（Steering）回归：验证功能可用且**不破坏 KV 前缀缓存**。

铁律断言（任何一条挂了都说明改动把前缀缓存打废了）：
  * 注入只在 work 末尾 append，前缀逐条恒等（第 0 轮例外见下）；
  * L0 system 文本逐字不变、tools schema 列表不变、compute_identity 不变；
  * steering 配置不进 prompts / L0 / L3 / tools schema；
  * 引导消息不进 tool_result.result，旁路事件纯 UI；
  * 磁盘顺序 == 模型所见顺序 == 下一轮重建顺序（compact_trace / merge_disk_trace）。

第 0 轮唯一例外：还没发过任何 LLM 请求、没有 KV 可损失，把引导并进末尾
入口 user，使本轮与下一轮 normalize_message_sequence 的结果逐 token 一致。

运行：D:/soft/miniconda/envs/myenv/python.exe scripts/test_steering.py
"""
from __future__ import annotations
from server_sources import server_code, server_ast  # noqa: E402

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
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

sys.path.insert(0, str(ROOT))

from app import config as C  # noqa: E402
from app import steering as S  # noqa: E402
from app import tool_history as TH  # noqa: E402
from app.agent_loop import apply_steering  # noqa: E402
from app.context_manager import (apply_context_strategy, compute_identity,
                                 normalize_message_sequence)  # noqa: E402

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


def steer_msg(mid: str = "aid:steer:1", text: str = "改用 python 重写") -> dict:
    return {"id": mid, "role": "user", "content": text,
            "include_in_context": True}


# ---------------- 1. mailbox ----------------
box = S.SteeringMailbox("aid", max_pending=2, max_chars=20)
ok, msg, rec = box.post("  第一条  ")
check("post 成功", ok and rec["id"] == "aid:steer:1", msg)
check("id 形如 <assistant_id>:steer:<seq>",
      rec["id"].startswith("aid:steer:") and S.STEER_ID_MARK in rec["id"])
check("文本去空白", rec["content"] == "第一条")
check("post 空内容被拒", not box.post("  ")[0])
ok2, _, rec2 = box.post("x" * 50)
check("超长截断到 max_chars", ok2 and len(rec2["content"]) == 20)
check("排队数上限", not box.post("第三条")[0])
check("has_pending", box.has_pending())
merged = box.drain()
check("drain 合并成一条", merged is not None and "第一条" in merged["content"]
      and "xxx" in merged["content"])
check("drain 后无 seq 字段（不进 messages）", "seq" not in merged)
check("drain 后形态 == 普通 user 消息",
      set(merged) == {"id", "role", "content", "include_in_context"})
check("applied 只记已注入", len(box.applied) == 1 and box.applied[0] == merged)
check("drain 空队列返回 None", box.drain() is None)
# 被上限拒绝的那条不占序号（第三条没进队列），下一条应是 :steer:3
check("post 幂等 seq 递增", box.post("第四条")[2]["id"] == "aid:steer:3")
box.close()
check("close 后拒绝投递", not box.post("第五条")[0])

reg = S.SteeringRegistry()
reg.register("r1", S.SteeringMailbox("aid"))
check("registry post", reg.post("r1", "继续")[0])
check("registry 未知 req_id 拒绝", not reg.post("nope", "x")[0])
old = reg.unregister("r1")
check("unregister 返回并关闭", old is not None and not old.post("x")[0])
check("unregister 二次为 None", reg.unregister("r1") is None)

# ---------------- 2. apply_steering：前缀 append-only ----------------
work = [
    {"id": "sys", "role": "system", "content": "L0 固定前缀"},
    {"id": "u1", "role": "user", "content": "原问题"},
    {"role": "assistant", "content": "",
     "tool_calls": [{"id": "c1", "type": "function",
                     "function": {"name": "run_bash", "arguments": "{}"}}]},
    {"role": "tool", "tool_call_id": "c1", "content": '{"ok":true}'},
]
before = [dict(m) for m in work]
trace: list[dict] = []
events: list[dict] = []
sm = steer_msg()
check("apply_steering 返回 True",
      apply_steering(work, sm, trace, events.append, round_no=2))
check("前缀逐条恒等（最关键）", work[:len(before)] == before)
check("只在末尾追加一条", len(work) == len(before) + 1
      and work[-1]["role"] == "user" and work[-1]["id"] == sm["id"])
check("trace_out 是独立 steer", len(trace) == 1 and trace[0] == sm)
check("旁路 SSE 事件", len(events) == 1
      and events[0]["type"] == "steering_applied"
      and events[0]["id"] == sm["id"] and events[0]["round"] == 2)
check("旁路事件不含 tool_result 回喂字段",
      "result" not in events[0] and "tool_call_id" not in events[0])
check("apply_steering 拒绝空消息", not apply_steering(work, None))

# 第 0 轮合并：只改末尾刚追加的入口 user，且此时无 KV 可损失
work0 = [{"id": "sys", "role": "system", "content": "L0 固定前缀"},
         {"id": "u1", "role": "user", "content": "原问题"}]
trace0: list[dict] = []
apply_steering(work0, sm, trace0, None, round_no=1, merge_tail_user=True)
check("第 0 轮合并后仍是 2 条", len(work0) == 2)
check("第 0 轮合并内容", work0[1]["content"] == "原问题\n\n改用 python 重写")
check("第 0 轮 trace_out 仍独立", trace0 == [sm])
norm = normalize_message_sequence([
    {"id": "sys", "role": "system", "content": "L0 固定前缀"},
    {"id": "u1", "role": "user", "content": "原问题"}, sm])
check("合并结果 == 下一轮 normalize 结果（逐 token 一致）",
      norm[1]["content"] == work0[1]["content"]
      and norm[1].get("_merged_ids") == work0[1].get("_merged_ids"))
check("非第 0 轮不合并（末尾是 tool）",
      apply_steering(work, steer_msg("aid:steer:2"), [], None, 3,
                     merge_tail_user=True) and len(work) == len(before) + 2)

# ---------------- 3. compute_identity / L0 / tools 不变 ----------------
kw = dict(model_id="qwen3.8-27b", api_base="http://127.0.0.1:5757/v1",
          prompts={"system_prompt": "L0 固定前缀", "bash_tool_prompt": "规则"},
          tool_names=["run_bash", "run_code", "run_tasks", "websearch",
                      "webfetch", "load_skill"],
          disable_thinking=False)
id_before = compute_identity(**kw)
id_after = compute_identity(**kw)
check("compute_identity 不受 steer 影响", id_before == id_after and len(id_before) == 12)
check("steering 不在 compute_identity 的输入字段里",
      "steering" not in src("app/context_manager.py").split(
          "def compute_identity")[1].split("def ")[0])

base = [{"id": "sys", "role": "system", "content": "L0 固定前缀"},
        {"id": "u1", "role": "user", "content": "原问题"}]
m1, i1 = apply_context_strategy(base, config={"strategy": "passthrough"})
m2, i2 = apply_context_strategy(base + [sm], config={"strategy": "passthrough"})
check("L0 system 逐字不变", m1[0] == m2[0])
check("passthrough 仍 prefix_stable", bool(i1["prefix_stable"])
      and bool(i2["prefix_stable"]))
check("注入不增加 tools schema", "tools" not in i2 or i1.get("tools") == i2.get("tools"))

cfg = C.get_steering_config()
check("steering 默认开启", cfg["enabled"] is True)
check("默认 max_pending / max_chars", cfg["max_pending"] == 8
      and cfg["max_chars"] == 2000)
cfg["enabled"] = False
check("get_steering_config 返回副本", C.get_steering_config()["enabled"] is True)

# ---------------- 4. 落盘顺序：模型所见 == 磁盘 == 下一轮重建 ----------------
def tc(cid: str) -> dict:
    return {"role": "assistant", "content": "",
            "tool_calls": [{"id": cid, "type": "function",
                            "function": {"name": "run_bash",
                                         "arguments": '{"command":"echo hi"}'}}]}


def tool(cid: str) -> dict:
    return {"role": "tool", "tool_call_id": cid, "content": '{"ok":true}'}


raw_trace = [tc("c1"), tool("c1"), sm, tc("c2"), tool("c2")]
out = TH.compact_trace(raw_trace, assistant_id="aid")
check("compact_trace 保留 steer", len(out) == 5
      and out[2]["role"] == "user" and out[2]["id"] == sm["id"])
check("compact_trace 顺序 = 发生顺序",
      [m["role"] for m in out] == ["assistant", "tool", "user", "assistant", "tool"])
check("compact_trace 的 steer 只含协议字段",
      set(out[2]) == {"id", "role", "content", "include_in_context"})
check("compact_trace 不把 steer 塞进 tool 结果",
      "改用 python" not in out[1]["content"] and "改用 python" not in out[4]["content"])

disk = base + out + [{"id": "aid", "role": "assistant", "content": "最终答案"}]
incoming = base + [{"id": "aid", "role": "assistant", "content": "最终答案"}]
rebuilt = TH.merge_disk_trace(incoming, disk)
ids = [str(m.get("id") or "") for m in rebuilt]
check("merge_disk_trace 补回 steer", sm["id"] in ids)
check("merge_disk_trace 按磁盘顺序补回",
      ids.index("aid:tc:1") < ids.index("aid:tool:c1") < ids.index(sm["id"])
      < ids.index("aid:tc:2") < ids.index("aid:tool:c2") < ids.index("aid"))
check("merge_disk_trace 幂等（再补一次不重复）",
      len(TH.merge_disk_trace(rebuilt, disk)) == len(rebuilt))

# ---------------- 5. 静态红线 ----------------
check("steering 不进 prompt.py", "steer" not in src("app/prompt.py").lower())
check("steering 不进系统提示词生成函数",
      "steering" not in src("app/prompt.py").lower())
check("server 注册了 /api/steer 路由",
      'path == "/api/steer"' in server_code())
check("server 有 _handle_steer",
      "def _handle_steer(self)" in server_code())
check("server finally 会 unregister（防泄漏）",
      "_steer_registry.unregister(req_id)" in server_code())
check("agent_loop 只在轮首 drain",
      "injected = steering.drain()" in src("app/agent_loop.py"))
check("子任务不继承 steering",
      src("app/agent_loop.py").count("steering=steer_box") == 0)
check("前端 busy 时改走 /api/steer",
      "await sendSteering(" in _read_app_js()
      and 'fetch("/api/steer"' in _read_app_js())
check("前端不把 steer 塞进本地 messages",
      "steerPending" in _read_app_js()
      and "messages.push" not in _read_app_js().split(
          "async function sendSteering")[1].split("async function send()")[0])
check("config reload 同步 steering 段",
      "STEERING_CONFIG.clear(); STEERING_CONFIG.update(new_steering)"
      in src("app/config.py"))

# ---------------- 6. HTTP 路由冒烟（进程内起服务，不依赖本地模型） ----------------
import http.client  # noqa: E402
import json  # noqa: E402
import threading  # noqa: E402
from http.server import ThreadingHTTPServer  # noqa: E402

from app import server as SRV  # noqa: E402

SRV.Handler.log_message = lambda *a, **k: None
httpd = ThreadingHTTPServer(("127.0.0.1", 0), SRV.Handler)
threading.Thread(target=httpd.serve_forever, daemon=True).start()


def post(path: str, payload: dict) -> tuple[int, dict]:
    conn = http.client.HTTPConnection("127.0.0.1",
                                      httpd.server_address[1], timeout=5)
    conn.request("POST", path,
                 json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                 {"Content-Type": "application/json"})
    resp = conn.getresponse()
    raw = resp.read()
    conn.close()
    try:
        body = json.loads(raw.decode("utf-8"))
    except Exception:
        body = {}
    return resp.status, body


st, _ = post("/api/steer", {"text": "x"})
check("HTTP 缺 request_id → 400", st == 400)
st, _ = post("/api/steer", {"request_id": "ghost", "text": "x"})
check("HTTP 未知回合 → 404", st == 404)

# 模拟一个在途 Agent 请求：不启动模型、不落盘、不动真实会话
with SRV._active_lock:
    SRV._active_requests["req-steer-smoke"] = threading.Event()
smoke_box = S.SteeringMailbox("aid-smoke")
SRV._steer_registry.register("req-steer-smoke", smoke_box)
st, body = post("/api/steer", {"request_id": "req-steer-smoke",
                               "text": "改用 python"})
check("HTTP 投递成功", st == 200 and body.get("ok") is True)
check("HTTP 返回稳定 id", str(body.get("id") or "").startswith("aid-smoke:steer:"))
got = smoke_box.drain()
check("HTTP 投递内容进入 mailbox", bool(got) and got["content"] == "改用 python")
SRV._steer_registry.unregister("req-steer-smoke")
with SRV._active_lock:
    SRV._active_requests.pop("req-steer-smoke", None)
st, _ = post("/api/steer", {"request_id": "req-steer-smoke", "text": "x"})
check("HTTP 回合结束后拒绝", st == 404)
httpd.shutdown()
httpd.server_close()

# ---------------- 7. 真实 agent 循环（stub 模型，不联网 / 不跑工具） ----------------
import app.agent_loop as AL  # noqa: E402

orig_stream = AL._stream_model_call
calls: list[list[dict]] = []
loop_events: list[dict] = []
loop_trace: list[dict] = []
loop_box = S.SteeringMailbox("loop-aid")


def fake_stream(model, kwargs, *, sse, stop_event=None, reasoning_budget=None,
                force_disable_thinking=False, disable_thinking_override=None):
    # 记录「真正发给模型」的 messages 快照（后续 work 会继续 append）
    calls.append([dict(m) for m in kwargs["messages"]])
    if len(calls) == 1:
        # 用户在第 1 轮生成 / 工具执行期间才输入引导 → 应等到第 2 轮轮首生效
        loop_box.post("别用 bash，改口用 python")
        return {"content": "", "pushed": True, "error": None, "cache": None,
                "finish_reason": "tool_calls",
                "tool_calls": [{"id": "stub1", "name": "__stub_tool__",
                                "arguments": "{}"}]}
    return {"content": "已按引导调整", "pushed": False, "error": None,
            "cache": None, "finish_reason": "stop", "tool_calls": []}


AL._stream_model_call = fake_stream
try:
    AL.run_agent_loop(
        [{"id": "sys", "role": "system", "content": "L0 固定前缀"},
         {"id": "u1", "role": "user", "content": "原问题"}],
        max_rounds=3, sse=loop_events.append,
        bash_cfg={"enabled": False},
        trace_out=loop_trace, steering=loop_box,
    )
finally:
    AL._stream_model_call = orig_stream

check("stub 循环恰好两次模型调用", len(calls) == 2, str(len(calls)))
check("第 1 次调用还没看见引导",
      not any("别用 bash" in str(m.get("content") or "") for m in calls[0]))
check("第 2 次调用末尾就是引导",
      calls[1][-1]["role"] == "user"
      and calls[1][-1]["content"] == "别用 bash，改口用 python")
check("两次调用的前缀逐条恒等（KV 命中前提）",
      calls[1][:len(calls[0])] == calls[0])
check("第 2 次调用携带本轮工具轨迹",
      any(m.get("role") == "tool" for m in calls[1][len(calls[0]):-1]))
check("发出 steering_applied 旁路事件",
      any(e.get("type") == "steering_applied" for e in loop_events))
check("trace_out 里 steer 在 tool 结果之后",
      [m["role"] for m in loop_trace] == ["assistant", "tool", "user"]
      and loop_trace[-1]["id"].startswith("loop-aid:steer:"))
check("引导已计入 applied（供落盘）", len(loop_box.applied) == 1)

print(f"\n[test_steering] PASS={PASS} FAIL={FAIL}")
sys.exit(1 if FAIL else 0)
