"""
长会话内存安全阀回归（2026-11-19 后端 OOM 事故）。

背景：把上下文策略从 auto 固定成 passthrough 后，完整历史逐轮递增，
KVMem/Radiance 的 RAM 历史 KV 快照只增不减：65535 逻辑窗口下历史才
38932 token，12 GiB RAM 历史缓存已占 10.41 GiB，加上每轮约 4.7 GiB
临时分配把 16 GB 内存的机器撑到提交 20 GB，后端 0xc0000409 崩溃。

运行：
    D:/soft/miniconda/envs/myenv/python.exe scripts/test_memory_guard.py
"""
from __future__ import annotations

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app import cache_profile  # noqa: E402
from app.context_manager import apply_context_strategy  # noqa: E402

PASS = 0
FAIL: list[str] = []


def check(name: str, actual, expected) -> None:
    global PASS
    if actual == expected:
        PASS += 1
        print(f"  OK  {name}")
    else:
        FAIL.append(f"{name}: 期望 {expected!r}，实际 {actual!r}")
        print(f"  X   {name}: 期望 {expected!r}，实际 {actual!r}")


def ok(name: str, cond: bool) -> None:
    check(name, bool(cond), True)


LOCAL = {"backend": "llama.cpp", "match_mode": "slot_prefix",
         "scope": "slot", "max_context": 65535}
CLOUD = {"backend": "deepseek", "match_mode": "strict_prefix",
         "scope": "disk", "max_context": 128000}
PASSTHROUGH = {"strategy": "passthrough",
               "truncate": {"reserve_response_tokens": 2048}}


def resolve(tokens, *, profile=LOCAL, cfg=PASSTHROUGH, turns=0):
    return cache_profile.resolve_strategy(
        cfg, profile, history_tokens=tokens, history_turns=turns)


print("== 预算内不干预 ==")
check("1 万 token 保持 passthrough", resolve(10000)[0], "passthrough")
check("预算内 guard 为 False", resolve(10000)[2], False)
check("阈值前一刻仍不干预", resolve(21999)[0], "passthrough")

print("== 两道阈值取小值，强制冻结摘要 ==")
check("80000 token（绝对上限）触发 summary",
      resolve(80000, profile={**LOCAL, "max_context": 262144})[0], "summary")
check("安全阀 guard 为 True", resolve(80000, profile={**LOCAL, "max_context": 262144})[2], True)
ok("理由说明内存原因", "内存" in resolve(80000, profile={**LOCAL, "max_context": 262144})[1])
check("事故实测 38932 token 会触发", resolve(38932)[0], "summary")
check("小窗口按比例更早触发",
      resolve(4000, profile={**LOCAL, "max_context": 10000})[0], "summary")
check("超大窗口仍受绝对上限约束",
      resolve(80000, profile={**LOCAL, "max_context": 262144})[0], "summary")
check("用户显式 summary 不受影响", resolve(10000, cfg={"strategy": "summary"})[0], "summary")
for strat in ("passthrough", "summary"):
    check(f"{strat} 同样受安全阀覆盖",
          resolve(38932, cfg={"strategy": strat})[0], "summary")
check("显式 truncate 受安全阀覆盖但按用户方式压缩",
      resolve(38932, cfg={"strategy": "truncate"})[0], "truncate")

print("== 硬上限优先于安全阀 ==")
check("64000 token 走 truncate", resolve(64000)[0], "truncate")
check("硬上限 guard 为 True", resolve(64000)[2], True)

print("== 开关与例外 ==")
check("memory_guard_ratio=0 可关闭",
      resolve(38932, cfg={"strategy": "passthrough", "memory_guard_ratio": 0})[0],
      "passthrough")
check("自定义比例 0.8 + 放开绝对上限（50000 不触发）",
      resolve(50000, cfg={"strategy": "passthrough", "memory_guard_ratio": 0.8,
                          "memory_guard_tokens": 999999})[0],
      "passthrough")
check("自定义比例 0.8 触发（54000）",
      resolve(54000, cfg={"strategy": "passthrough", "memory_guard_ratio": 0.8,
                          "memory_guard_tokens": 999999})[0],
      "summary")
check("自定义绝对上限 12000 生效",
      resolve(13000, cfg={"strategy": "passthrough", "memory_guard_tokens": 12000})[0],
      "summary")
check("绝对上限设为 0 时只看比例",
      resolve(20000, cfg={"strategy": "passthrough", "memory_guard_tokens": 0})[0],
      "passthrough")
check("非法比例回退默认值",
      resolve(38932, cfg={"strategy": "passthrough", "memory_guard_ratio": "bad"})[0],
      "summary")
check("非法绝对上限回退默认值",
      resolve(38932, cfg={"strategy": "passthrough", "memory_guard_tokens": "bad"})[0],
      "summary")
check("云端落盘缓存不受本机内存阀约束",
      resolve(70000, profile=CLOUD)[0], "passthrough")
check("探测失败（无 max_context）不误触发",
      resolve(38932, profile={"backend": "unknown"})[0], "passthrough")
check("模块常量：窗口比例", cache_profile.MEMORY_GUARD_RATIO, 0.35)
check("模块常量：绝对上限", cache_profile.MEMORY_GUARD_TOKENS, 80000)

print("== 单一压缩阈值 compression_threshold ==")
check("阈值 10000：10000 token 触发 summary",
      resolve(10000, cfg={"strategy": "passthrough", "compression_threshold": 10000})[0],
      "summary")
check("阈值 10000：guard 为 True",
      resolve(10000, cfg={"strategy": "passthrough", "compression_threshold": 10000})[2],
      True)
check("阈值 10000：9999 token 不触发",
      resolve(9999, cfg={"strategy": "passthrough", "compression_threshold": 10000})[0],
      "passthrough")
check("阈值 0：30000 token 不触发安全阀（只受硬上限约束）",
      resolve(30000, cfg={"strategy": "passthrough", "compression_threshold": 0})[0],
      "passthrough")
check("阈值 0：guard 为 False",
      resolve(30000, cfg={"strategy": "passthrough", "compression_threshold": 0})[2],
      False)
check("阈值 0：硬上限仍生效",
      resolve(66000, cfg={"strategy": "passthrough", "compression_threshold": 0})[0],
      "truncate")
check("未配 compression_threshold 回退默认 80000（50000 触发）",
      resolve(50000)[0], "summary")
check("阈值 10000 + 显式 truncate：按用户方式压缩",
      resolve(10000, cfg={"strategy": "truncate", "compression_threshold": 10000})[0],
      "truncate")
check("阈值 10000 + 显式 truncate：guard 为 True",
      resolve(10000, cfg={"strategy": "truncate", "compression_threshold": 10000})[2],
      True)
ok("阈值 10000 + 显式 truncate：理由说明用户指定",
   "用户指定" in resolve(10000,
       cfg={"strategy": "truncate", "compression_threshold": 10000})[1])
check("非法阈值回退默认口径",
      resolve(38932, cfg={"strategy": "passthrough",
                          "compression_threshold": "bad"})[0],
      "summary")

print("== 端到端：完整历史被安全阀拦下 ==")
msgs = [{"id": "sys", "role": "system", "content": "SYS"}] + [
    {"id": f"m{i}", "role": "user", "content": "这是一段用于测试上下文长度的历史内容" * 3}
    for i in range(1500)
]
# 用真实量级的窗口；太小会先撞上硬上限 truncate 而非安全阀 summary。
# 1500 条消息估算约 8.7 万 token，窗口须明显大于安全阀阈值才走 summary 分支。
real_window = {"backend": "llama.cpp", "match_mode": "slot_prefix",
               "scope": "slot", "max_context": 262144}
called = []


def stub_summarize(items):
    called.append(len(items))
    return "测试摘要：历史要点已冻结"


managed, info = apply_context_strategy(
    msgs, {"strategy": "passthrough"}, stub_summarize, profile=real_window)
check("端到端策略被覆盖为 summary", info.get("strategy"), "summary")
check("端到端 guard 为 True", info.get("guard"), True)
check("端到端确实生成了冻结分叉", info.get("summarized"), True)
ok("端到端调用了摘要函数", bool(called))
ok("端到端 managed 消息数少于原始", len(managed) < len(msgs))
check("端到端保留 requested_strategy", info.get("requested_strategy"), "passthrough")

print()
if FAIL:
    print(f"FAIL {len(FAIL)} / PASS {PASS}")
    for line in FAIL:
        print("  " + line)
    sys.exit(1)
print(f"ALL PASS ({PASS})")
