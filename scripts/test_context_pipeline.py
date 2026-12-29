"""
上下文分层管线自测（无需启动 4466；本地 5757 可用时会顺带做一次真实探测）。

运行：
    PYTHONPATH=F:/project/dsone D:/soft/miniconda/envs/myenv/python.exe scripts/test_context_pipeline.py

覆盖：
  1) 命中统计多口径（usage / cached_tokens / timings.cache_n / prompt_n 差值）
  2) 后端能力档案探测与 auto 策略解析（含窗口硬上限保护）
  3) P0 前缀治理（system 不被污染、L3 冻结在 L0 且不随轮次漂移、排除消息固定占位、身份指纹）
  4) P2 固定前缀窗口 + 一次性冻结摘要分叉（多轮模拟，断言摘要不重算）
"""
from __future__ import annotations

import json
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app import cache_profile  # noqa: E402
from app.config import _DEFAULT_CONTEXT, get_cache_profile_config  # noqa: E402
from app.context_manager import (  # noqa: E402
    DEFAULT_CONTEXT_CONFIG, EXCLUDED_PLACEHOLDER, append_runtime_context,
    apply_context_strategy, compute_identity, count_tokens,
    normalize_message_sequence, strategy_summary_frozen, strategy_truncate,
)
from app.llm import (  # noqa: E402
    cache_stats, cache_stats_from_response, sanitize_messages,
)
from app.server import ensure_stable_system, load_summary_state, save_summary_state  # noqa: E402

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


def mk(n, role=None, content=None, **extra):
    m = {"id": f"m{n}", "role": role or ("user" if n % 2 else "assistant"),
         "content": content or f"msg-{n}", "include_in_context": True}
    m.update(extra)
    return m


# ============ 1) 命中统计多口径 ============
check("cache_stats 基础比率", cache_stats(80, 20)["hit_ratio"], 0.8)
check("cache_stats 字符串入参", cache_stats("3", "1")["hit_ratio"], 0.75)
check("cache_stats 无数据", cache_stats(None, None), None)
check("cache_stats 全零", cache_stats(0, 0), None)
check("cache_stats 自定义口径", cache_stats(1, 1, source="slots",
                                         confidence="medium")["confidence"], "medium")

c = cache_stats_from_response({"prompt_cache_hit_tokens": 32,
                               "prompt_cache_miss_tokens": 15, "prompt_tokens": 47})
check("DeepSeek/KVMem 口径命中率", c["hit_ratio"], round(32 / 47, 4))
check("DeepSeek/KVMem 口径置信度", c["confidence"], "exact")
ok("DeepSeek/KVMem 口径来源", "prompt_cache" in c["source"])

c = cache_stats_from_response({"prompt_tokens": 100,
                               "prompt_tokens_details": {"cached_tokens": 40}})
check("OpenAI cached_tokens 命中", (c["hit_tokens"], c["miss_tokens"]), (40, 60))
check("OpenAI cached_tokens 置信度", c["confidence"], "exact")

c = cache_stats_from_response({"prompt_tokens": 100},
                              timings={"cache_n": 80, "prompt_n": 20})
check("timings.cache_n 命中", (c["hit_tokens"], c["hit_ratio"]), (80, 0.8))
check("timings.cache_n 置信度", c["confidence"], "medium")

c = cache_stats_from_response({"prompt_tokens": 100}, timings={"prompt_n": 30})
check("timings.prompt_n 差值推断", (c["hit_tokens"], c["miss_tokens"]), (70, 30))
check("差值推断标低置信", c["confidence"], "low")
check("无命中字段", cache_stats_from_response({"prompt_tokens": 100}), None)


# ============ 2) 后端能力档案 ============
p_deepseek = cache_profile.probe_backend("https://api.deepseek.com/v1")
check("DeepSeek host 识别", p_deepseek["backend"], "deepseek")
check("DeepSeek 落盘作用域", p_deepseek["scope"], "disk")
check("DeepSeek 严格前缀", p_deepseek["match_mode"], "strict_prefix")

p_unknown = cache_profile.probe_backend("http://127.0.0.1:1/v1")
check("不可达后端降级", p_unknown["backend"], "unknown")
check("不可达后端按严格前缀", p_unknown["match_mode"], "strict_prefix")

p_override = cache_profile.detect_profile(
    "http://127.0.0.1:1/v1", override={"backend": "vllm", "max_context": 32768},
    force=True)
check("config 覆盖后端", p_override["backend"], "vllm")
check("config 覆盖窗口", p_override["max_context"], 32768)
ok("config 覆盖标记来源", "override" in p_override["source"])

p_local = None
try:
    p_local = cache_profile.probe_backend("http://127.0.0.1:5757/v1")
except Exception:  # noqa: BLE001
    pass
if p_local and p_local["backend"] == "kvmem":
    check("本机 KVMem 识别", p_local["backend"], "kvmem")
    check("KVMem 检索式", p_local["match_mode"], "retrieval")
    # 窗口随启动档位变化（A 档 262144 / B 档 131072），只断言探测到了有效值
    ok("KVMem 窗口为正", (p_local["max_context"] or 0) > 0)
    check("KVMem 单槽", p_local["total_slots"], 1)
    ok("KVMem 命中字段", "usage.prompt_cache_hit_tokens" in p_local["hit_fields"])
    print(f"  · 本机 5757 真实探测：KVMem / {p_local['max_context']} token / "
          f"{p_local['total_slots']} slot")
else:
    print("  · 本机 5757 不可用，跳过真实探测断言")

base_cfg = json.loads(json.dumps(DEFAULT_CONTEXT_CONFIG))
check("显式策略不被 auto 改动", cache_profile.resolve_strategy(
    {"strategy": "passthrough"}, p_deepseek, history_tokens=100)[0], "passthrough")

# auto 策略已删除：strategy=auto 现在按显式策略直通处理（不识别为 auto，
# 落到 else 分支走 truncate 语义），不再做后端能力自适应选择。
strict_small = {"backend": "vllm", "match_mode": "strict_prefix",
                "max_context": 32768}
check("显式 passthrough 在阈值下保持完整历史", cache_profile.resolve_strategy(
    {**base_cfg, "strategy": "passthrough", "compression_threshold": 200000},
    {"backend": "kvmem", "match_mode": "retrieval",
     "max_context": 262144}, history_tokens=100000)[0], "passthrough")
check("显式 passthrough 超压缩阈值触发 summary", cache_profile.resolve_strategy(
    {**base_cfg, "strategy": "passthrough", "compression_threshold": 9000},
    strict_small, history_tokens=9000, history_turns=40)[0], "summary")
check("显式 passthrough 阈值下完整历史", cache_profile.resolve_strategy(
    {**base_cfg, "strategy": "passthrough", "compression_threshold": 9000},
    strict_small, history_tokens=1000, history_turns=5)[0], "passthrough")
s, reason, guard = cache_profile.resolve_strategy(
    {**base_cfg, "strategy": "passthrough"},
    {"backend": "vllm", "match_mode": "strict_prefix",
     "max_context": 4096}, history_tokens=4000)
check("窗口硬上限强制裁剪", (s, guard), ("truncate", True))
ok("窗口保护理由可读", "上限" in reason)
s2, _, guard2 = cache_profile.resolve_strategy(
    {"strategy": "passthrough", "truncate": {"reserve_response_tokens": 512}},
    {"backend": "vllm", "match_mode": "strict_prefix", "max_context": 4096},
    history_tokens=4000)
check("非 auto 策略同样受硬上限保护", (s2, guard2), ("truncate", True))

p2 = cache_profile.observe_hit_fields({"hit_fields": ["usage.x"]}, "timings.cache_n")
check("命中字段动态学习", p2["hit_fields"][0], "timings.cache_n")
ok("档案精简视图含后端", "backend" in cache_profile.for_api(p_deepseek))


# ============ 3) P0 前缀治理 ============
msgs = [{"id": "s0", "role": "system", "content": "SYS", "include_in_context": True},
        mk(1), mk(2), mk(3), mk(4)]
original = json.loads(json.dumps(msgs))
stable = ensure_stable_system(msgs)
check("ensure_stable_system 不改写已有 system", json.dumps(msgs), json.dumps(original))
check("ensure_stable_system 原样返回", len(stable), len(msgs))
no_sys = ensure_stable_system([mk(1)])
check("无 system 时补一条固定 system", no_sys[0]["role"], "system")

m2 = json.loads(json.dumps(msgs))
m2[2]["include_in_context"] = False
managed, info = apply_context_strategy(m2, {"strategy": "passthrough",
                                            "passthrough": {"exclude_mode": "annotate"}})
check("annotate 保留消息总数", len(managed), len(m2))
check("annotate 用固定占位", managed[2]["content"], EXCLUDED_PLACEHOLDER)
check("annotate 前缀结构稳定", info["prefix_stable"], True)
ok("annotate 产生 L3 排除声明", any("不带入上下文" in b for b in info["runtime_blocks"]))
check("annotate 记录排除数", info["excluded"], 1)


# ---- L3 冻结在 L0 system 末尾（会话 2026-11-08_15-53-43 每轮 0 命中的回归）----
# 旧实现把 L3 挂到最后一条 user：下一轮该 user 变历史时尾巴消失，前缀在其中途分叉。
user_tail = [dict(m) for m in managed] + [mk(99, role="user", content="本轮提问")]
runtime = append_runtime_context(user_tail, "工具指南 A\n挂载文件：x.txt")
check("L3 不新增消息", len(runtime), len(user_tail))
check("L3 注入到第一条 system", runtime[0]["role"], "system")
ok("L3 内容在 system 尾部", runtime[0]["content"].endswith("挂载文件：x.txt"))
ok("L3 以原 system 正文开头", runtime[0]["content"].startswith("SYS"))
check("L3 不动末尾 user", runtime[-1]["content"], "本轮提问")
check("L3 标记在 system", runtime[0].get("_runtime_context"), True)
ok("L3 不污染原始 managed", "【本轮运行时信息】" not in str(managed[0]["content"]))
check("L3 空文本 no-op", append_runtime_context(user_tail, ""), user_tail)
# 重复注入不累加（防止 system 每轮变长）
again = append_runtime_context(runtime, "工具指南 B")
check("重复注入不累加", again[0]["content"].count("【本轮运行时信息】"), 1)
ok("重复注入替换旧文本", again[0]["content"].endswith("工具指南 B")
   and "工具指南 A" not in again[0]["content"])
# 无 system 时兜底补 system（而不是 user），保证 L0 位置恒定
no_sys_rt = append_runtime_context([mk(1, role="user", content="Q")], "X")
check("无 system 时补 system", no_sys_rt[0]["role"], "system")
check("无 system 时保留原消息", no_sys_rt[-1]["content"], "Q")

# 决定性回归：相邻两轮的前缀必须逐位一致（内容不变时）
def _round_payload(history, runtime_text):
    m, info = apply_context_strategy(history, config={"strategy": "passthrough"})
    blocks = [str(b) for b in (info.get("runtime_blocks") or []) if b]
    return append_runtime_context(
        m, "\n\n".join(blocks + [runtime_text]), title="【运行时】")


SYS0 = {"role": "system", "content": "固定系统提示"}
U1 = mk(101, role="user", content="第一轮提问")
A1 = mk(102, role="assistant", content="第一轮回答")
U2 = mk(103, role="user", content="第二轮提问")
r1 = _round_payload([SYS0, U1], "工具指南 v1")
r2 = _round_payload([SYS0, U1, A1, U2], "工具指南 v1")
check("跨轮 L0 逐位一致", r1[0]["content"], r2[0]["content"])
check("跨轮前缀逐位一致（第 2 轮含第 1 轮全部消息）", r2[:len(r1)], r1)
check("跨轮末尾 user 保持干净", r1[-1]["content"], "第一轮提问")
# 内容真变化才允许损失一次命中：只有 L0 变，历史消息不动
r2_changed = _round_payload([SYS0, U1, A1, U2], "工具指南 v2")
ok("运行信息变化才改变 L0", r2_changed[0]["content"] != r1[0]["content"])
check("运行信息变化不影响历史消息", r2_changed[1], r1[1])

norm = normalize_message_sequence(
    [mk(1), mk(2, role="user", content="B"), mk(4, role="assistant")])
check("合并相邻同角色", len(norm), 2)
ok("合并内容用空行连接", "msg-1" in norm[0]["content"] and "B" in norm[0]["content"])
check("合并保留被合并 id", norm[0]["_merged_ids"], ["m2"])
clean = sanitize_messages(norm)
check("出口 sanitize 对已规范化序列为 no-op", len(clean), 2)

# 确定性：append-only 历史下同一前缀的规范化结果逐 token 相同
h = [{"role": "system", "content": "S"}, mk(1), mk(2)]
a = sanitize_messages(h)
b = sanitize_messages(h + [mk(3), mk(4)])
check("append-only 前缀规范化稳定", a[1], b[1])

i1 = compute_identity(model_id="m", api_base="http://x/v1",
                      prompts={"system_prompt": "S"}, tool_names=["bash", "run_tasks"])
i2 = compute_identity(model_id="m", api_base="http://x/v1",
                      prompts={"system_prompt": "S"}, tool_names=["bash", "run_tasks"])
i3 = compute_identity(model_id="m", api_base="http://x/v1",
                      prompts={"system_prompt": "S"}, tool_names=["run_tasks", "bash"])
check("身份指纹确定", i1, i2)
ok("工具顺序变化改变身份", i1 != i3)
ok("身份指纹长度", len(i1) == 12)


# ============ 4) P2 固定前缀窗口 + 冻结摘要 ============
rest10 = [mk(i) for i in range(1, 11)]
trunc, tinfo = strategy_truncate([], rest10,
                                 {"max_history_turns": 5, "max_history_tokens": 0,
                                  "reserve_response_tokens": 0,
                                  "keep_head_turns": 2})
check("truncate 条数上限", len(trunc), 5)
check("truncate 保留头部锚 2 条",
      [m["content"] for m in trunc[:2]], ["msg-1", "msg-2"])
ok("truncate 尾部窗口保留最新", trunc[-1]["content"] == "msg-10")
check("truncate 记录头部锚", tinfo["head_kept"], 2)
check("truncate 记录中间丢弃数", tinfo["dropped_middle"], 5)

calls = []
state = {}

def summarize(old):
    calls.append(len(old))
    return f"摘要#%d（%d 条）" % (len(calls), len(old))

def save(st):
    state.clear()
    state.update(st)

scfg = {"trigger_turns": 4, "trigger_tokens": 0,
        "keep_recent_turns": 2, "summary_role": "system"}
round1, i1 = strategy_summary_frozen(rest10[:6], scfg, summarize, {}, save)
check("首轮生成分叉", i1["summarized"], True)
check("首轮调用摘要一次", len(calls), 1)
check("首轮冻结分叉点", state["fork_index"], 4)
frozen_text = state["summary_text"]

round2, i2 = strategy_summary_frozen(rest10[:7], scfg, summarize, dict(state), save)
check("第二轮不重算摘要", len(calls), 1)
check("第二轮复用冻结摘要", i2["frozen"], True)
check("第二轮摘要文本不变", round2[0]["content"].endswith(frozen_text), True)
check("第二轮只追加新消息", len(round2), 1 + (7 - state["fork_index"]))

round3, i3 = strategy_summary_frozen(rest10, scfg, summarize, dict(state), save)
check("第三轮近期超阈值再分叉", i3["summarized"], True)
check("第三轮累计两次摘要", len(calls), 2)
ok("第三轮分叉点前移", state["fork_index"] > 4)
ok("多段摘要保留旧段", frozen_text in state["summary_text"])
check("分叉次数记录", state["segments"], 2)

# 会话清空（历史变短）后自动重置分叉点
round4, i4 = strategy_summary_frozen(rest10[:2], scfg, summarize, dict(state), save)
check("历史变短重置分叉", i4["fork_index"], 0)

# 落盘读写
with tempfile.TemporaryDirectory() as td:
    save_summary_state(td, {"fork_index": 7, "summary_text": "X", "segments": 1})
    loaded = load_summary_state(td)
    check("摘要状态持久化", loaded["fork_index"], 7)
    ok("摘要状态带时间戳", "updated_at" in loaded)

# apply_context_strategy 整合：显式策略解析 + 硬上限 guard
prof_small = {"backend": "vllm", "label": "vLLM", "match_mode": "strict_prefix",
              "scope": "process", "max_context": 4096, "total_slots": None,
              "confidence": "medium", "recommended_strategy": "summary",
              "reason": "test"}
full_cfg = {"strategy": "passthrough", "summary": scfg,
            "truncate": {"max_history_turns": 3, "max_history_tokens": 0,
                         "reserve_response_tokens": 0, "keep_head_turns": 1}}
m_auto, i_auto = apply_context_strategy(
    msgs, full_cfg, profile=prof_small, identity="abc123")
check("显式 passthrough 预算内保持完整历史", i_auto["strategy"], "passthrough")
check("回显请求策略", i_auto["requested_strategy"], "passthrough")
ok("回显选择理由", bool(i_auto["strategy_reason"]))
ok("回显后端档案", i_auto["profile"]["backend"] == "vllm")
check("回显身份", i_auto["identity"], "abc123")
ok("info 含 runtime_blocks", "runtime_blocks" in i_auto)

long_msgs = msgs + [mk(i, content="很长的一段中文内容" * 20) for i in range(100, 300)]
_, i_guard = apply_context_strategy(long_msgs, full_cfg, profile=prof_small)
check("超窗口强制裁剪", (i_guard["strategy"], i_guard["guard"]),
      ("truncate", True))
ok("强制裁剪理由可读", "上限" in i_guard["strategy_reason"])

# compression_threshold 端到端：小阈值触发 guard，按用户 strategy 压缩
# （用大窗口 profile，避免先撞硬上限 truncate）
def stub_summarize(items):
    return "端到端压缩摘要"

prof_big = {**prof_small, "max_context": 65535}
cfg_ct = {"strategy": "passthrough", "compression_threshold": 100,
          "summary": scfg}
m_ct, i_ct = apply_context_strategy(long_msgs, cfg_ct, profile=prof_big,
                                    summarize_fn=stub_summarize)
check("compression_threshold 触发 guard", i_ct["guard"], True)
check("compression_threshold 按 passthrough 语义走 summary",
      i_ct["strategy"], "summary")
ok("compression_threshold 回显请求策略",
   i_ct["requested_strategy"] == "passthrough")
check("阈值下不触发 guard", apply_context_strategy(
    msgs, cfg_ct, profile=prof_big, summarize_fn=stub_summarize)[1]["guard"],
    False)
cfg_ct_trunc = {"strategy": "truncate", "compression_threshold": 100}
_, i_ctt = apply_context_strategy(long_msgs, cfg_ct_trunc, profile=prof_big)
check("compression_threshold + 显式 truncate 按用户方式压缩",
      (i_ctt["strategy"], i_ctt["guard"]), ("truncate", True))

# 配置层（用内置默认值，不依赖 config.json 实际内容）
check("默认压缩阈值", _DEFAULT_CONTEXT.get("compression_threshold"), 80000)
check("默认策略", _DEFAULT_CONTEXT.get("strategy"), "passthrough")
ok("默认 keep_head_turns", _DEFAULT_CONTEXT["truncate"].get("keep_head_turns") == 4)
ok("cache_profile 覆盖段可读", isinstance(get_cache_profile_config(), dict))

print(f"\n通过 {PASS} 条断言，失败 {len(FAIL)} 条")
for f in FAIL:
    print("  ✗ " + f)
sys.exit(1 if FAIL else 0)
