"""
演示上下文分层管线的四种策略（无需真实大模型）。

运行：
    python scripts/demo_context.py

会构造一段混合中英文的长对话，分别展示：
  - passthrough（完整历史）：不裁剪不摘要，完整历史交给后端 KV 前缀缓存；
  - truncate（固定前缀 + 尾部窗口）：保留 system 之后最早的 N 条稳定锚，
    超出预算只丢中间段 + 保留最近消息；
  - summary（一次性冻结摘要分叉）：摘要生成后冻结分叉点，第二轮起不再重算；
  - auto（按后端能力档案自适应）：同一个配置在不同后端上解析出不同策略。
"""
from __future__ import annotations

from app.context_manager import (
    apply_context_strategy,
    append_runtime_context,
    count_tokens,
    estimate_tokens,
)


def build_fake_history(n: int = 60) -> list[dict]:
    """构造 n 轮（user+assistant）对话，内容长短交错，混合中英文。"""
    msgs = [{"role": "system", "content": "你是一个简洁、友好、专业的中文助手。"}]
    for i in range(n):
        if i % 3 == 0:
            u = f"请帮我分析第 {i} 批销售数据，并给出优化建议 The quarterly revenue dropped by 12 percent compared to last year."
        else:
            u = f"关于第 {i} 点，能再展开说说吗？"
        a = (
            f"第 {i} 点分析：根据数据，核心问题在于渠道转化偏低，"
            f"建议从投放节奏与落地页两个方向优化。We should also review the cohort retention metrics."
        )
        msgs.append({"role": "user", "content": u})
        msgs.append({"role": "assistant", "content": a})
    return msgs


def fmt(msgs: list[dict]) -> str:
    lines = []
    for m in msgs:
        c = m.get("content", "")
        lines.append(f"  [{m['role']}] {c[:40]}{'…' if len(c) > 40 else ''}")
    return "\n".join(lines)


def main() -> None:
    history = build_fake_history(60)
    print(f"原始历史：共 {len(history)} 条消息，非 system 共 {len(history)-1} 条，"
          f"估算 token ≈ {count_tokens(history)}\n")

    # ---------- 策略一：完整历史 / 前缀缓存 ----------
    print("=" * 64)
    print("策略一 passthrough（完整历史，交给后端 KV 前缀缓存）")
    print("=" * 64)
    managed0, info0 = apply_context_strategy(history, config={"strategy": "passthrough"})
    print("策略信息：", {k: info0[k] for k in
                     ("strategy", "managed_total", "prefix_stable", "excluded")})
    print(f"发给模型的消息：共 {len(managed0)} 条（原始 {len(history)} 条）")
    print("逐条顺序一致：", managed0 == history)
    print("L3 运行信息冻结在 L0 system 末尾：",
          append_runtime_context(managed0, "工具指南 / 挂载文件清单")[0]["role"])
    print()

    # ---------- 策略二：固定前缀 + 尾部窗口 ----------
    print("=" * 64)
    print("策略二 truncate（条数上限=20，token 上限=4000，预留 512，头部锚=4）")
    print("=" * 64)
    managed, info = apply_context_strategy(
        history,
        config={
            "strategy": "truncate",
            "truncate": {
                "max_history_turns": 20,
                "max_history_tokens": 4000,
                "reserve_response_tokens": 512,
                "keep_head_turns": 4,
            },
        },
    )
    print("策略信息：", {k: info.get(k) for k in
                     ("strategy", "managed_total", "dropped_middle", "head_kept")})
    print(f"发给模型的消息（前 3 + 后 3）：共 {len(managed)} 条\n")
    print(fmt(managed[:2] + managed[-3:]))  # fmt 已返回多行文本，不要再 join（会按字符拆开）
    print()

    # ---------- 策略三：一次性冻结摘要分叉 ----------
    print("=" * 64)
    print("策略三 summary（冻结摘要：第 1 轮生成分叉，第 2 轮只追加不重算）")
    print("=" * 64)
    calls = []
    state = {}

    def fake_summarize(old_msgs):
        # 真实场景这里会调用大模型；演示用占位文本并记一次调用
        calls.append(len(old_msgs))
        return f"（演示摘要）以上 {len(old_msgs)} 轮对话涉及销售数据分析、渠道优化与留存指标讨论。"

    def save_state(st):
        state.clear()
        state.update(st)

    cfg = {
        "strategy": "summary",
        "summary": {
            "trigger_turns": 20, "trigger_tokens": 0,
            "keep_recent_turns": 10, "summary_role": "system",
            "freeze": True,
        },
    }
    managed2, info2 = apply_context_strategy(
        history, config=cfg, summarize_fn=fake_summarize,
        summary_state=dict(state), save_summary_state=save_state)
    print("第 1 轮：", {k: info2.get(k) for k in
                    ("strategy", "frozen", "summarized", "fork_index", "segments")},
          "· 摘要调用次数 =", len(calls))
    print("冻结状态：", state)

    longer = history + [{"role": "user", "content": "请继续"},
                        {"role": "assistant", "content": "好的。"}]
    managed3, info3 = apply_context_strategy(
        longer, config=cfg, summarize_fn=fake_summarize,
        summary_state=dict(state), save_summary_state=save_state)
    print("第 2 轮：", {k: info3.get(k) for k in
                    ("strategy", "frozen", "summarized", "fork_index")},
          "· 摘要调用次数 =", len(calls), "（未增加即前缀稳定）")
    print("两轮摘要文本逐字一致：", managed2[1]["content"] == managed3[1]["content"])
    print(f"发给模型的消息（共 {len(managed3)} 条，前 4 条）：\n")
    print(fmt(managed3[:4]))
    print()

    # ---------- 策略四：auto 按后端档案自适应 ----------
    print("=" * 64)
    print("策略四 auto（同一份配置，不同推理后端解析出不同策略）")
    print("=" * 64)
    auto_cfg = {"strategy": "auto", "truncate": {"keep_head_turns": 4},
                "summary": {"trigger_tokens": 8000, "keep_recent_turns": 10}}
    kvmem = {"backend": "kvmem", "label": "llama-kvmem-server",
             "match_mode": "retrieval", "max_context": 262144}
    vllm = {"backend": "vllm", "label": "vLLM",
            "match_mode": "strict_prefix", "max_context": 16384}
    for prof in (kvmem, vllm):
        _, ai = apply_context_strategy(history, config=auto_cfg, profile=prof)
        print(f"  {prof['label']:<20} → {ai['strategy']:<12} "
              f"（{ai['strategy_reason']}）")
    print()

    # ---------- token 估算自测 ----------
    print("=" * 64)
    print("token 估算自测")
    print("=" * 64)
    samples = [
        "你好",  # 纯中文，约 2 token
        "Hello world this is a test",  # 英文 6 词
        "请分析销售数据 The revenue dropped 12%.",  # 中英混合
    ]
    for s in samples:
        print(f"  {estimate_tokens(s):>4} tokens | {s}")


if __name__ == "__main__":
    main()
