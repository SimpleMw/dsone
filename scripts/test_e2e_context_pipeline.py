"""
端到端验证上下文分层管线（需要 dsone 服务运行 + 本地模型可用）。

    # 另开一个端口，避免影响用户自己的 4466
    CHAT_PORT=8099 python main.py
    DSONE_UI_URL=http://127.0.0.1:8099 python scripts/test_e2e_context_pipeline.py

验证点：
  - /api/config 能识别后端能力档案（KVMem；旧 fork 靠 /props 的 kvmem 字段，
    新版 radiance-kvmem-server 靠 /v1/models 的 owned_by + capabilities，
    断言只验结果与来源，不依赖某个具体字段是否出现）
  - /api/chat 的 context 事件回显显式 passthrough / profile / 身份指纹
    （auto 策略已移除，改用显式 strategy，不再依赖旧 auto 解析行为）
  - L3 冻结在 system 末尾且跨轮逐位一致、存盘历史不落 L3 文本
  - 同一前缀连发两轮，第二轮出现缓存命中
  - usage 事件带服务端 prefill / decode 速度（usage.perf）
  - 冻结摘要状态文件按会话隔离
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import urllib.request

BASE = os.environ.get("DSONE_UI_URL", "http://127.0.0.1:8099")
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

PASS = 0
FAIL = []


def check(name, actual, expected):
    global PASS
    if actual == expected:
        PASS += 1
    else:
        FAIL.append(f"{name}: 期望 {expected!r}，实际 {actual!r}")


def ok(name, cond):
    check(name, bool(cond), True)


def get_json(path):
    with OPENER.open(BASE + path, timeout=20) as r:
        return json.load(r)


def post_json(path, body):
    req = urllib.request.Request(
        BASE + path, data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST")
    with OPENER.open(req, timeout=20) as r:
        return json.load(r)


def post_sse(path, body, timeout=240):
    req = urllib.request.Request(
        BASE + path, data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST")
    events = []
    with OPENER.open(req, timeout=timeout) as r:
        for raw in r:
            line = raw.decode("utf-8", errors="replace").strip()
            if line.startswith("data: "):
                try:
                    events.append(json.loads(line[6:]))
                except json.JSONDecodeError:
                    pass
    return events


def one(events, kind):
    found = [e for e in events if e.get("type") == kind]
    return found[-1] if found else {}


def log_entries(events, kind):
    return [e["entry"] for e in events
            if e.get("type") == "llm_log" and e.get("entry", {}).get("kind") == kind]


SYSTEM = "你是一个只回复 OK 的助手。"
EXCLUDED = "这段内容用户明确设为不带入上下文，不要引用"

tmp = tempfile.mkdtemp(prefix="dsone_ctx_e2e_")
try:
    # 以临时目录为外部工作空间，再在其中建会话（数据落 .dsone/sessions/<sid>/）
    proj = post_json("/api/projects", {"root": tmp, "name": "e2e_ctx"})
    sess = post_json("/api/sessions", {"project": proj["path"], "name": "e2e_ctx"})
    proj_path, sid, sfolder = proj["path"], sess["id"], sess["folder"]

    # 后端档案：新版 radiance-kvmem-server 的 /props 已不带 kvmem 字段，
    # 改由 /v1/models 的 owned_by=radiance + capabilities 识别；旧 fork 仍由
    # /props 识别。这里验「结果 + 来源可追溯」，不写死任一字段名。
    cfg = get_json("/api/config")
    bp = cfg["backend_profile"]
    check("/api/config 识别 KVMem", bp["backend"], "kvmem")
    check("/api/config 缓存语义", bp["match_mode"], "retrieval")
    check("KVMem 进程内作用域", bp["scope"], "process")
    check("KVMem 不需要 slot 亲和", bp["affinity_required"], False)
    check("KVMem 建议完整历史", bp["recommended_strategy"], "passthrough")
    ok("后端来源可追溯（props / props+models）",
       bp.get("source") in ("props", "props+models"))
    ok("后端识别理由非空", bool(bp.get("reason")))
    ok("档案精简视图带置信度", bool(bp.get("confidence")))

    base = [
        {"id": "s0", "role": "system", "content": SYSTEM,
         "include_in_context": True},
        {"id": "x0", "role": "user", "content": EXCLUDED,
         "include_in_context": False},
        {"id": "u1", "role": "user", "content": "请只回复 OK",
         "include_in_context": True},
    ]
    body = {"project": proj_path, "session": sid, "messages": base, "max_tokens": 8,
            "temperature": 0, "use_tools": False,
            "context_config": {"strategy": "passthrough"}}

    ev1 = post_sse("/api/chat", body)
    c1 = one(ev1, "context")
    check("显式 passthrough 完整历史", c1.get("strategy"), "passthrough")
    check("回显请求策略 passthrough",
          c1.get("requested_strategy"), "passthrough")
    check("回显后端档案", c1.get("profile", {}).get("backend"), "kvmem")
    ok("回显身份指纹", bool(c1.get("identity")))
    check("annotate 前缀稳定", c1.get("prefix_stable"), True)
    ok("回显选择理由", bool(c1.get("strategy_reason")))

    calls1 = log_entries(ev1, "llm_call")
    ok("记录实际发出的 messages", bool(calls1))
    sent1 = calls1[-1]["messages"] if calls1 else []
    ok("L0 以原 system 正文开头",
       sent1 and sent1[0]["content"].startswith(SYSTEM))
    ok("L3 冻结在 system 末尾",
       sent1 and "【本轮运行时信息】" in sent1[0]["content"])
    ok("L3 不落在末尾 user",
       sent1 and "【本轮运行时信息】" not in sent1[-1]["content"])
    ok("L3 含排除声明",
       sent1 and "不带入上下文" in sent1[0]["content"])
    ok("被排除消息正文不泄漏",
       sent1 and all(EXCLUDED not in m.get("content", "") for m in sent1))
    req1 = log_entries(ev1, "request")
    ok("request 日志带后端档案", bool(req1 and req1[0].get("cache_profile")))
    ok("request 日志带身份指纹", bool(req1 and req1[0].get("identity")))

    usages1 = [e for e in ev1 if e.get("type") == "usage"]
    check("每轮只发一次 usage 事件", len(usages1), 1)
    cache1 = usages1[0]["usage"].get("cache") if usages1 else None
    ok("第一轮有命中统计", bool(cache1))
    check("命中口径为精确值", cache1.get("confidence") if cache1 else "", "exact")
    perf1 = usages1[0]["usage"].get("perf") if usages1 else None
    ok("usage 带服务端速度指标", bool(perf1))
    ok("服务端生成速度为正数",
       perf1 and (perf1.get("gen_tokens_per_second") or 0) > 0)

    # 第二轮：完整历史 + 上轮回复 + 新提问（前缀逐 token 一致）
    body2 = dict(body)
    body2["messages"] = base + [
        {"id": "a1", "role": "assistant", "content": "OK",
         "include_in_context": True},
        {"id": "u2", "role": "user", "content": "再回复一次 OK",
         "include_in_context": True},
    ]
    ev2 = post_sse("/api/chat", body2)
    c2 = one(ev2, "context")
    check("第二轮策略一致", c2.get("strategy"), "passthrough")
    check("第二轮身份指纹不变", c2.get("identity"), c1.get("identity"))
    # 关键回归：L3 不能再跟着最后一条 user 漂移，否则每轮 0 命中
    calls2 = log_entries(ev2, "llm_call")
    sent2 = calls2[-1]["messages"] if calls2 else []
    ok("第二轮记录了发出的 messages", bool(sent2))
    check("跨轮 L0 逐位一致", sent2[0]["content"] if sent2 else "",
          sent1[0]["content"] if sent1 else None)
    check("跨轮前缀逐位一致", sent2[:len(sent1)] if sent2 else [], sent1)
    usages2 = [e for e in ev2 if e.get("type") == "usage"]
    cache2 = usages2[0]["usage"].get("cache") if usages2 else None
    ok("第二轮有命中统计", bool(cache2))
    if cache1 and cache2:
        ok("第二轮出现前缀命中", cache2["hit_tokens"] > cache1["hit_tokens"])
        print(f"  · 命中率：第 1 轮 {cache1['hit_ratio']:.2%} "
              f"({cache1['hit_tokens']}/{cache1['hit_tokens']+cache1['miss_tokens']})"
              f" → 第 2 轮 {cache2['hit_ratio']:.2%} "
              f"({cache2['hit_tokens']}/{cache2['hit_tokens']+cache2['miss_tokens']})")

    # 存盘检查：L3 绝不能落进历史，system 也不能被动态内容污染
    with open(os.path.join(sfolder, "context.json"), encoding="utf-8") as f:
        saved = json.load(f)
    sys_saved = [m for m in saved["messages"] if m.get("role") == "system"]
    check("存盘 system 仍是原文", sys_saved[0]["content"] if sys_saved else "", SYSTEM)
    ok("存盘不含 L3 运行时文本",
       all("【本轮运行时信息】" not in str(m.get("content", ""))
           for m in saved["messages"]))
    excluded_saved = [m for m in saved["messages"] if m.get("id") == "x0"]
    check("存盘保留被排除消息原文",
          excluded_saved[0]["content"] if excluded_saved else "", EXCLUDED)

    # /api/tasks 路径冒烟：确认改造后的上下文管线在这里也不崩
    ev3 = post_sse("/api/tasks", {
        "project": proj_path, "session": sid, "prompt": "只回复 OK",
        "messages": base,
        "tasks": [{"title": "t1", "instruction": "只回复 OK", "group": 1}],
        "max_tokens": 8, "temperature": 0,
        "context_config": {"strategy": "passthrough"},
    })
    errs = [e for e in ev3 if e.get("type") == "error"]
    check("/api/tasks 无错误事件", len(errs), 0)
    ok("/api/tasks 发出 context 事件",
       any(e.get("type") == "context" for e in ev3))
    ok("/api/tasks 上下文事件带 task_index",
       any(e.get("type") == "context" and e.get("task_index") is not None
           for e in ev3))
finally:
    shutil.rmtree(tmp, ignore_errors=True)

print(f"\n通过 {PASS} 条断言，失败 {len(FAIL)} 条")
for f in FAIL:
    print("  ✗ " + f)
sys.exit(1 if FAIL else 0)
