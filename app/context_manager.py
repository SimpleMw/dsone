"""
上下文管理：把对话历史「拆」给大模型时采用的分层管线。

设计目标（后端无关）：
  所有推理后端（KVMem / llama.cpp / vLLM / SGLang / Ollama / LM Studio /
  DeepSeek API）的 KV 缓存共同分母只有一条 —— **从 token 0 起逐位一致的前缀**
  加上一致的「计算身份」（模型 / tokenizer / chat template / 工具 schema 顺序）。
  差异只在缓存作用域与是否允许非前缀复用。因此上下文组装遵循：

    L0 固定前缀   system 提示词 + 冻结在它末尾的 L3 运行说明
    L1 固定历史   append-only 的历史消息（只追加，不重排、不抽掉）
    L2 受控分叉   仅在会话边界触发一次的「冻结摘要」/ 中间段裁剪
    L3 运行说明   工具指南、挂载文件清单、排除声明等易变内容

  **L3 的位置必须冻结在 L0，而不是「跟随最后一条 user」。** 把易变内容挂在
  末尾 user 上，下一轮这条 user 变成历史时尾巴消失、尾巴改挂到新的末尾 user，
  于是相邻两轮的 prompt 在上一轮 user 的中途就分叉，后面所有 token 全废——
  即使 L3 内容一个字没变，也会每轮 0 命中（实测会话 2026-11-08_15-53-43）。
  冻结在 system 末尾后，只有内容真变化（切工具开关、改挂载文件、新增排除声明）
  才损失一次命中，之后立刻恢复稳定；KVMem 还会把末尾 user 整体当 query 不复用，
  放那儿的长文本本身就进不了可复用前缀。

  L0/L1 一旦发出就永不改写（L3 是浅拷贝追加，不写回存盘历史）。这样换后端时
  不需要重写策略，只要调整 L2 的触发阈值（见 app/cache_profile.py 的 auto 策略）。

四种策略（config.json 的 context.strategy）：
  - passthrough（完整历史式，默认）：不裁剪、不摘要，L3 运行说明冻结于 L0。
    适用于带 KV 前缀缓存的后端；也是检索式后端（KVMem）的最优解。
  - auto（自适应）：读后端能力档案决定本轮实际用 passthrough / summary /
    truncate，并在 context 事件里回显选择理由；跨后端部署推荐。
  - truncate（固定前缀 + 尾部窗口）：保留 L0 之后最早的 keep_head_turns 条
    作为稳定锚，超出预算时只丢「中间段」，不再从最早消息开始丢。
  - summary（一次性冻结摘要分叉）：摘要生成后落盘冻结并固定分叉点，
    之后又回到 append-only；只在近期消息再次超阈值时才生成新分叉。
    **不再每轮重算摘要**（旧行为会让前缀每轮都变且每轮多一次 LLM 调用）。

设计要点：
  - 所有策略都保留 system 提示词在最前，不被裁剪或摘要。
  - 本模块只负责「算出来要发给模型哪些消息」，不修改调用方的原始历史
    （前端 / 存盘仍保留完整对话）。属于「拆给大模型」的瞬时处理。
  - 「带入上下文」逐条开关默认改为 annotate：保留消息位置、把内容换成固定
    占位符，并在 L3 冻结排除声明。抽掉消息会让角色序列错位、整条前缀报废，
    因此只在显式配置 exclude_mode=drop 时才使用旧行为。
  - token 估算是启发式（CJK 感知），用于做预算；若需精确值可后续接入 tokenizer。
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Callable

from .tool_history import (repair_tool_pairs, restore_legacy_argument_placeholders,
                           tool_rounds)

# 每条消息的结构开销（role / 分隔符等）估算 token 数
_MSG_OVERHEAD = 4

# 匹配中日韩统一表意文字、兼容汉字、日文假名、韩文音节，约按 1 token/字 估算
_CJK = re.compile(
    r"[\u3040-\u30FF\u3400-\u4DBF\u4E00-\u9FFF\uF900-\uFAFF\uAC00-\uD7AF]"
)

# 「不带入上下文」的占位文本：必须是常量，保证多轮之间逐 token 一致
EXCLUDED_PLACEHOLDER = "【本条已由用户设为「不带入上下文」，内容已略去】"


def estimate_tokens(text: str | None) -> int:
    """
    粗略估算一段文本的 token 数（无需第三方依赖）。

    规则：
      - 中日韩字符：每个约 1 token；
      - 拉丁字母 / 数字连续串：每 ~4 字符约 1 token（向上取整）；
      - 其余标点等按被相邻词吞并处理。
    这是预算用的近似值，与具体 tokenizer 有偏差但足够用于上下文裁剪决策。
    """
    if not text:
        return 0
    cjk_count = len(_CJK.findall(text))
    # 去掉 CJK 后，剩余文本按空白切词估算拉丁 token
    remaining = _CJK.sub(" ", text)
    latin_tokens = 0
    for word in remaining.split():
        latin_tokens += max(1, (len(word) + 3) // 4)
    return cjk_count + latin_tokens


def _msg_tokens(message: dict[str, Any]) -> int:
    content = message.get("content")
    if not isinstance(content, str):
        # 非文本消息（如图片）无法估算，仅计结构开销
        return _MSG_OVERHEAD
    total = estimate_tokens(content) + _MSG_OVERHEAD
    # assistant(tool_calls) 的正文往往是空的，但 function.arguments 会原样
    # 进 chat template（写文件的 heredoc 可能几万字符）。只算 content 会严重
    # 低估预算，导致 guard / truncate 形同虚设。
    for tc in message.get("tool_calls") or []:
        if isinstance(tc, dict):
            fn = tc.get("function") or {}
            total += estimate_tokens(str(fn.get("name") or ""))
            total += estimate_tokens(str(fn.get("arguments") or ""))
            total += _MSG_OVERHEAD
    return total


def count_tokens(messages: list[dict[str, Any]]) -> int:
    """估算一组消息的总 token 数（含结构开销）。"""
    return sum(_msg_tokens(m) for m in messages)


def split_system(messages: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """把 system 消息（保持原顺序）与其余消息分开。"""
    system = [m for m in messages if m.get("role") == "system"]
    rest = [m for m in messages if m.get("role") != "system"]
    return system, rest


# ----------------------- 默认策略配置 -----------------------
DEFAULT_CONTEXT_CONFIG: dict[str, Any] = {
    # passthrough（完整历史/前缀缓存）| auto（按后端档案自适应）
    # | truncate（固定前缀+尾部窗口）| summary（一次性冻结摘要分叉）
    # 默认 passthrough：本机 5757 是检索式 KVMem，完整历史即最优；
    # 换 llama.cpp / vLLM 等严格前缀后端时建议切 auto。
    "strategy": "passthrough",
    "passthrough": {
        # annotate = 保留消息位置 + 固定占位 + 尾部排除声明（前缀稳定）
        # drop     = 旧行为，直接抽掉消息（会打断前缀）
        "exclude_mode": "annotate",
    },
    "truncate": {
        "max_history_turns": 40,
        "max_history_tokens": 16000,
        "reserve_response_tokens": 2048,
        "keep_head_turns": 4,      # L0 之后固定保留的最早消息条数（稳定锚）
    },
    "summary": {
        "trigger_turns": 30,
        "trigger_tokens": 8000,
        "keep_recent_turns": 20,
        "summary_prompt": (
            "请阅读下面的对话记录，用一段简洁、信息密度高的中文摘要提炼其中的关键事实、"
            "用户偏好、已完成的任务与待办事项，并保留对后续对话有用的细节；忽略寒暄与冗余"
            "内容。只输出摘要正文，不要加任何前缀或解释。"
        ),
        "summary_role": "system",
        "fallback_to_truncate": True,
        "freeze": True,            # 摘要生成后冻结，不再每轮重算
    },
    # 工具结果跨轮历史的体积治理（详见 app/tool_history.py）
    "tool_history": {
        "enabled": True,
        "max_result_chars": 2000,
        "max_arguments_chars": 1000,
        "keep_recent_rounds": 2,
        "head_ratio": 0.6,
    },
}


# ----------------------- 前缀治理工具 -----------------------
def normalize_message_sequence(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """把「合并相邻同角色消息」前移到模型侧历史构造阶段。

    出口处（llm.sanitize_messages）仍然会做一次同样的合并作为防御，但它是
    **确定性纯函数**：对同一段 append-only 前缀，合并结果逐 token 相同。
    在这里提前合并后，日志面板记录的 messages 就与实际发给模型的一致，
    出口合并也稳定退化为 no-op，不会再出现「倒数第二条被改写」的漂移。

    不修改入参；被合并消息的 id 记到 _merged_ids（内部字段，出口会剥离）。
    """
    out: list[dict[str, Any]] = []
    for m in messages or []:
        if not isinstance(m, dict):
            out.append(m)
            continue
        prev = out[-1] if out else None
        # function calling 协议的消息不能合并：assistant(tool_calls) 与 role=tool
        # 必须严格一一配对，合并会丢掉 tool_call_id 导致服务端 400。
        # 与 agent_loop._merge_same_role 的判定保持一致。
        can_merge = (
            isinstance(prev, dict)
            and prev.get("role") == m.get("role")
            and not m.get("tool_calls")
            and not prev.get("tool_calls")
            and m.get("role") != "tool"
        )
        if can_merge:
            prev = dict(prev)
            prev["content"] = (str(prev.get("content") or "") + "\n\n"
                               + str(m.get("content") or ""))
            merged_ids = list(prev.get("_merged_ids") or [])
            if m.get("id"):
                merged_ids.append(m["id"])
            if merged_ids:
                prev["_merged_ids"] = merged_ids
            out[-1] = prev
        else:
            out.append(dict(m))
    return out


def append_runtime_context(messages: list[dict[str, Any]], text: str | None,
                           *, title: str = "【本轮运行时信息】") -> list[dict[str, Any]]:
    """把 L3 运行说明**冻结在 L0（第一条 system）末尾**（浅拷贝，不落盘）。

    内容包括工具使用指南、项目级设定 / 挂载文件清单、逐条排除声明等。它们随
    开关 / 会话状态变化，但**位置绝不能随轮次移动**：旧实现把它们追加到最后
    一条 user 尾部，下一轮该 user 变成历史时尾巴消失、改挂到新的末尾 user，
    相邻两轮 prompt 在上一轮 user 中途分叉，后面所有 token 全部失效（实测
    每轮 0 命中）。冻结在 system 末尾后，只要内容不变，相邻两轮从 token 0 到
    上一轮末尾逐位一致；内容真变化时只损失一次命中，属于「身份变化」的预期。

    KVMem 还会把最后一条 user 整体当 query、不复用其 KV，长文本放那里本身就
    进不了可复用前缀；放 system 则整段都是可复用前缀。

    实现要点：
      - 只浅拷贝消息 dict，绝不污染调用方原始历史（存盘用的是原始 messages）；
      - 重复调用不累加：原始 system 正文缓存在 _runtime_base 内部字段，二次
        注入基于它重建，避免重蹈 _ensure_project_system 每轮变长的覆辙；
      - 完全没有 system 时补一条 system（不是 user），保证 L0 位置恒定；
      - _runtime_context / _runtime_base 是内部记账字段，llm.sanitize_messages
        出口只保留 role + content，不会发给模型；run_subtasks 取 system 消息
        构造子任务上下文时会自然带上这段说明。
    """
    out = [dict(m) if isinstance(m, dict) else m for m in (messages or [])]
    block = (text or "").strip()
    if not block:
        return out
    payload = title + "\n" + block
    idx = next((i for i, m in enumerate(out)
                if isinstance(m, dict) and m.get("role") == "system"), None)
    if idx is None:
        out.insert(0, {"role": "system", "content": payload,
                       "_runtime_context": True, "_runtime_base": ""})
        return out
    first = dict(out[idx])
    base = first.get("_runtime_base")
    if base is None:
        base = str(first.get("content") or "")
    first["content"] = (base + "\n\n" + payload) if base else payload
    first["_runtime_base"] = base
    first["_runtime_context"] = True
    out[idx] = first
    return out


def compute_identity(*, model_id: str = "", api_base: str = "",
                     prompts: dict | None = None, tool_names: list[str] | None = None,
                     disable_thinking: bool | None = None) -> str:
    """计算「计算身份」指纹，用于观测「身份变了导致缓存全 miss」。

    KV 缓存不仅要求前缀逐 token 一致，还要求模型 / tokenizer / chat template /
    工具 schema 顺序一致。这里把这些可观测项做成 12 位短哈希写进 context 事件
    与日志；指纹变化即意味着本轮必然 miss，属于预期行为，便于排查。
    """
    payload = {
        "model_id": model_id or "",
        "api_base": api_base or "",
        "prompts": {k: str(v or "") for k, v in sorted((prompts or {}).items())},
        "tools": list(tool_names or []),      # 顺序即身份，不排序
        "disable_thinking": bool(disable_thinking),
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                     separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


# ----------------------- 策略一：固定前缀 + 尾部窗口 -----------------------
def _align_cut(items: list[dict[str, Any]], idx: int) -> int:
    """把裁剪边界推进到不落在任何工具轨迹组内部的位置。

    按「条」丢中间段时若刚好切在 assistant(tool_calls) 与其 role=tool 之间，
    严格后端会 400；这里把边界整体推到该组结束。
    """
    for r in tool_rounds(items):
        if r["start"] < idx < r["end"]:
            return r["end"]
    return idx


def strategy_truncate(
    system: list[dict[str, Any]],
    rest: list[dict[str, Any]],
    cfg: dict[str, Any],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """超过条数 / token 预算时，只丢弃**中间段**，保留固定前缀锚 + 尾部窗口。

    旧实现从最早消息开始丢，会让 L0 之后的第一条消息每轮右移，等于把整个
    前缀作废。现在保留前 keep_head_turns 条作为稳定锚；尾部窗口虽然仍会滑动，
    但至少 L0 + 锚点段在所有轮次里逐 token 一致，严格前缀后端也能复用这一段。
    """
    max_turns = int(cfg.get("max_history_turns", 0) or 0)
    max_tokens = int(cfg.get("max_history_tokens", 0) or 0)
    reserve = int(cfg.get("reserve_response_tokens", 0) or 0)
    keep_head = max(0, int(cfg.get("keep_head_turns", 0) or 0))

    # guard 触发时改用后端窗口预算（apply_context_strategy 注入）。
    # 预算里还要扣掉 system 的占用，否则 L0 + 历史仍可能超出 max_ctx。
    guard_budget = cfg.get("guard_budget")
    if guard_budget:
        max_tokens = max(1, int(guard_budget) - count_tokens(system)) + reserve

    out = [dict(m) if isinstance(m, dict) else m for m in rest]
    head = min(keep_head, len(out))
    dropped_turns = 0

    # 1) 先按条数上限裁剪：从头段之后开始丢
    if max_turns > 0 and len(out) > max_turns:
        cut = _align_cut(out, len(out) - max_turns + head)
        if head + (len(out) - max_turns) <= len(out):
            before = len(out)
            out = out[:head] + out[cut:]
            dropped_turns += before - len(out)
        else:
            before = len(out)
            out = out[:max_turns]
            dropped_turns += before - len(out)

    # 2) 再按 token 预算裁剪：同样只丢中间段，且以整条工具轨迹为原子单位
    if max_tokens > 0:
        budget = max(0, max_tokens - reserve)
        while count_tokens(out) > budget and len(out) > head + 1:
            before = len(out)
            group = next((r for r in tool_rounds(out)
                          if r["start"] <= head < r["end"]), None)
            if group:
                del out[group["start"]:group["end"]]
            else:
                del out[head]
            dropped_turns += before - len(out)
            if len(out) == before:   # 防御：万一没删掉任何东西，别死循环
                break

    info = {
        "strategy": "truncate",
        "original_turns": len(rest),
        "managed_turns": len(out),
        "dropped_turns": dropped_turns,
        "dropped_middle": dropped_turns,
        "head_kept": head,
        "managed_tokens": count_tokens(out),
    }
    return out, info


# ----------------------- 策略二：摘要压缩（旧行为，保留兼容） -----------------------
def strategy_summary(
    system: list[dict[str, Any]],
    rest: list[dict[str, Any]],
    cfg: dict[str, Any],
    summarize_fn: Callable[[list[dict[str, Any]]], str] | None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """无状态摘要：每轮重新划分 old / recent 并重新调用模型生成摘要。

    保留给 demo / 旧调用方与 freeze=False 的场景。生产路径应走
    strategy_summary_frozen —— 本实现会让摘要文本每轮都变，前缀每轮失效。
    """
    trigger_turns = int(cfg.get("trigger_turns", 0) or 0)
    trigger_tokens = int(cfg.get("trigger_tokens", 0) or 0)
    keep_recent = int(cfg.get("keep_recent_turns", 0) or 0)
    summary_role = cfg.get("summary_role", "system")

    over_turns = trigger_turns > 0 and len(rest) > trigger_turns
    over_tokens = trigger_tokens > 0 and count_tokens(rest) > trigger_tokens

    info: dict[str, Any] = {
        "strategy": "summary",
        "original_turns": len(rest),
        "managed_turns": len(rest),
        "triggered": bool(over_turns or over_tokens),
        "summarized": False,
    }
    if not (over_turns or over_tokens):
        return list(rest), info

    if keep_recent > 0 and len(rest) > keep_recent:
        old = rest[:-keep_recent]
        recent = rest[-keep_recent:]
    else:
        old = list(rest)
        recent = []

    if not old or summarize_fn is None:
        return list(rest), info

    summary_text = summarize_fn(old)
    if not isinstance(summary_text, str) or not summary_text.strip():
        return list(rest), info

    summary_msg = {
        "role": summary_role,
        "content": "【历史对话摘要】\n" + summary_text.strip(),
    }
    new_rest = [summary_msg] + recent
    info["summarized"] = True
    info["compressed_turns"] = len(old)
    info["managed_turns"] = len(new_rest)
    info["summary_tokens"] = estimate_tokens(summary_msg["content"])
    return new_rest, info


# ----------------------- 策略三：一次性冻结摘要分叉 -----------------------
def strategy_summary_frozen(
    rest: list[dict[str, Any]],
    cfg: dict[str, Any],
    summarize_fn: Callable[[list[dict[str, Any]]], str] | None,
    state: dict[str, Any] | None,
    save_state: Callable[[dict[str, Any]], None] | None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """冻结摘要：分叉点一旦确定就固定下来，之后又是 append-only。

    state 结构（由调用方持久化到会话目录）：
        {"fork_index": int, "summary_text": str, "segments": int, "updated_at": str}
      - fork_index：rest 中已被压缩掉的**前缀条数**；
      - summary_text：冻结的摘要正文（可能含多段，逐段追加不改写旧段）；
      - segments：已发生的分叉次数。

    每轮把 rest[fork_index:] 当作「近期消息」。只要近期消息没再超阈值，
    输出恒为 [冻结摘要] + 近期消息 —— 摘要逐 token 不变，前缀完全稳定；
    只有当近期消息再次超阈值时，才对更早的一段生成新分叉（损失一轮命中）。
    """
    trigger_turns = int(cfg.get("trigger_turns", 0) or 0)
    trigger_tokens = int(cfg.get("trigger_tokens", 0) or 0)
    keep_recent = int(cfg.get("keep_recent_turns", 0) or 0)
    summary_role = cfg.get("summary_role", "system")

    st = dict(state or {})
    fork = int(st.get("fork_index") or 0)
    summary_text = str(st.get("summary_text") or "")
    segments = int(st.get("segments") or 0)

    # 会话被清空 / 归档 / 换会话时历史会变短：重置分叉点，避免用到旧摘要
    if fork > len(rest) or (fork and not summary_text):
        fork, summary_text, segments = 0, "", 0

    recent = rest[fork:]
    over_turns = trigger_turns > 0 and len(recent) > trigger_turns
    over_tokens = trigger_tokens > 0 and count_tokens(recent) > trigger_tokens
    info: dict[str, Any] = {
        "strategy": "summary",
        "frozen": True,
        "original_turns": len(rest),
        "fork_index": fork,
        "segments": segments,
        "triggered": bool(over_turns or over_tokens),
        "summarized": False,
    }

    # 与旧的 strategy_summary 保持一致：未超阈值时原样返回，绝不因为
    # 「还没有摘要」就对一段很短的历史强行生成首个分叉。
    need_fork = over_turns or over_tokens
    if need_fork and recent:
        if keep_recent > 0 and len(recent) > keep_recent:
            old = recent[:-keep_recent]
            new_recent = recent[-keep_recent:]
        else:
            old = list(recent)
            new_recent = []
        if old and summarize_fn is not None:
            text = summarize_fn(old)
            if isinstance(text, str) and text.strip():
                summary_text = (summary_text + "\n\n" + text.strip()).strip()
                fork = len(rest) - len(new_recent)
                segments += 1
                st = {"fork_index": fork, "summary_text": summary_text,
                      "segments": segments, "compressed_turns": len(old)}
                if save_state is not None:
                    save_state(st)
                info.update({
                    "summarized": True,
                    "compressed_turns": len(old),
                    "fork_index": fork,
                    "segments": segments,
                    "note": "生成新冻结摘要分叉（本轮损失一次前缀命中）",
                })

    if not summary_text:
        # 摘要不可用：原样返回，绝不插入空消息
        info["managed_turns"] = len(rest)
        return list(rest), info

    summary_msg = {"role": summary_role,
                   "content": "【历史对话摘要】\n" + summary_text}
    new_rest = [summary_msg] + rest[fork:]
    info["managed_turns"] = len(new_rest)
    info["summary_tokens"] = estimate_tokens(summary_msg["content"])
    if not info.get("note"):
        info["note"] = "复用已冻结摘要，前缀稳定（未重新调用模型）"
    return new_rest, info


# ----------------------- 统一入口 -----------------------
def apply_context_strategy(
    messages: list[dict[str, Any]],
    config: dict[str, Any] | None = None,
    summarize_fn: Callable[[list[dict[str, Any]]], str] | None = None,
    *,
    profile: dict[str, Any] | None = None,
    identity: str = "",
    summary_state: dict[str, Any] | None = None,
    save_summary_state: Callable[[dict[str, Any]], None] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """
    按分层管线处理完整对话历史，返回「实际发给模型的消息列表」与策略信息。

    参数:
        messages:            完整对话历史（含 system 消息）。
        config:              上下文策略配置 dict（缺省 DEFAULT_CONTEXT_CONFIG）。
        summarize_fn:        摘要函数（仅 summary 策略需要）。
        profile:             后端能力档案（cache_profile.detect_profile 的返回值），
                             auto 策略与「上下文硬上限保护」据此决策。
        identity:            计算身份指纹（compute_identity），只用于观测。
        summary_state:       冻结摘要状态（由调用方从会话目录读入）。
        save_summary_state:  冻结摘要状态持久化回调。
    返回:
        (managed_messages, info)
        info 额外含 strategy_reason / guard / profile / identity / runtime_blocks，
        调用方把 runtime_blocks 与其它动态说明一起交给 append_runtime_context
        冻结到 L0 system 末尾（位置固定，不随轮次漂移）。
    """
    cfg = _deep_merge_safe(DEFAULT_CONTEXT_CONFIG, config or {})
    requested = str(cfg.get("strategy") or "passthrough")
    system, rest = split_system(messages)
    history_tokens = count_tokens(messages)

    # auto / 硬上限保护：把「后端能不能装下这段历史」放在最前面裁决
    from .cache_profile import for_api, resolve_strategy  # 局部导入避免循环依赖
    strategy, reason, guard = resolve_strategy(
        cfg, profile, history_tokens=history_tokens, history_turns=len(rest))
    if strategy not in ("passthrough", "truncate", "summary"):
        strategy, reason = "passthrough", f"未知策略 {requested}，回退完整历史"

    # guard=True 时，裁剪预算必须按「后端真实窗口」算，而不是配置里固定的
    # max_history_tokens：n_ctx=4096 的后端上 guard 已触发，但 16000 的预算
    # 还远没到，会一条不裁地原样下发导致 400。这里把可用预算传给裁剪策略。
    if guard and isinstance((profile or {}).get("max_context"), (int, float)) \
            and (profile or {}).get("max_context", 0) > 0:
        max_ctx = int(profile["max_context"])
        reserve = int((cfg.get("truncate") or {}).get("reserve_response_tokens") or 0)
        cfg = dict(cfg)
        trunc_cfg = dict(cfg.get("truncate") or {})
        trunc_cfg["guard_budget"] = max(1, max_ctx - max(reserve, 512))
        cfg["truncate"] = trunc_cfg

    runtime_blocks: list[str] = []
    exclude_mode = str((cfg.get("passthrough") or {}).get("exclude_mode")
                       or "annotate")
    excluded = [m for m in messages
                if isinstance(m, dict) and m.get("role") != "system"
                and m.get("include_in_context", True) is False]
    excluded_count = len(excluded)

    if strategy == "passthrough" and exclude_mode == "annotate":
        # 前缀缓存模式：完整历史原样下发，不裁剪、不摘要、不重排。
        # 「不带入上下文」改成固定占位（保留消息数量与角色序列）+ L3 冻结排除声明，
        # 不再抽掉中间消息——抽掉会让后续所有 token 错位，所有后端都全 miss。
        working: list[dict[str, Any]] = []
        for m in messages:
            if isinstance(m, dict) and m.get("role") != "system" \
                    and m.get("include_in_context", True) is False:
                working.append({**m, "content": EXCLUDED_PLACEHOLDER})
            else:
                working.append(m)
        if excluded_count:
            runtime_blocks.append(
                f"有 {excluded_count} 条消息被用户设为「不带入上下文」，"
                "正文已替换为占位符，请勿据此作答。"
            )
        managed = normalize_message_sequence(working)
        info: dict[str, Any] = {
            "strategy": "passthrough",
            "original_turns": len(rest),
            "managed_turns": len(managed) - len(system),
            "dropped_turns": 0,
            "managed_tokens": count_tokens(managed),
            # annotate 模式保留消息数量与角色序列，前缀结构仍然稳定；
            # 只有 drop 模式抽掉消息才会让之后的 token 全部错位。
            "prefix_stable": exclude_mode == "annotate" or excluded_count == 0,
            "prefix_note": ("排除消息改为固定占位，消息序列不变"
                            if excluded_count else "system 与历史均为 append-only"),
            "note": "完整历史交给后端 KV 缓存，未裁剪/摘要",
        }
        if excluded_count and exclude_mode == "annotate":
            info["note"] = "排除消息改为固定占位，前缀结构保持稳定"
    else:
        # 旧行为 / 非 passthrough：按 include_in_context 逐条过滤
        active = [m for m in rest if m.get("include_in_context", True)]
        if strategy == "passthrough":
            # drop 模式仍然是 passthrough：只按开关过滤，不做任何裁剪/摘要。
            # 之前会落进 truncate 分支静默裁掉中间段，info 却仍报 passthrough。
            new_rest, info = list(active), {
                "strategy": "passthrough",
                "original_turns": len(rest),
                "managed_turns": len(active),
                "dropped_turns": 0,
                "managed_tokens": count_tokens(active),
                "prefix_stable": excluded_count == 0,
                "prefix_note": ("drop 模式抽掉消息，后续 token 会整体错位"
                                if excluded_count else "system 与历史均为 append-only"),
                "note": "完整历史（已按「带入上下文」开关过滤）交给后端，未裁剪/摘要",
            }
        elif strategy == "summary":
            try:
                if cfg.get("summary", {}).get("freeze", True) \
                        and (summary_state is not None or save_summary_state is not None):
                    new_rest, info = strategy_summary_frozen(
                        active, cfg.get("summary", {}), summarize_fn,
                        summary_state, save_summary_state)
                else:
                    new_rest, info = strategy_summary(
                        system, active, cfg.get("summary", {}), summarize_fn)
            except Exception as exc:  # noqa: BLE001
                if cfg.get("summary", {}).get("fallback_to_truncate", True):
                    new_rest, info = strategy_truncate(system, active,
                                                       cfg.get("truncate", {}))
                    info["fallback"] = True
                    info["fallback_reason"] = str(exc)
                else:
                    raise
        else:
            new_rest, info = strategy_truncate(system, active,
                                               cfg.get("truncate", {}))
        managed = normalize_message_sequence(system + new_rest)

    # 统一兜底：truncate / summary 按「条」裁剪可能拆开一轮工具轨迹，
    # 严格后端遇到孤立的 role=tool 会直接 400。所有策略出口统一补齐配对
    # （缺结果补固定占位 / 孤儿结果降级为文本）。无 tool 消息时是纯 no-op。
    before_repair = len(managed)
    managed = repair_tool_pairs(managed)
    # 旧会话磁盘里的 {"_note": ...} 参数占位会被引擎当成参数模板照抄，
    # 这里在消息序列定稿后再还原一次（幂等，不改变消息数量与角色序列）。
    managed, _ = restore_legacy_argument_placeholders(managed)
    if len(managed) != before_repair:
        info["tool_pairs_repaired"] = len(managed) - before_repair
        info["managed_turns"] = max(0, info.get("managed_turns", 0)
                                    + len(managed) - before_repair)
        info["managed_tokens"] = count_tokens(managed)

    info.setdefault("prefix_stable", False)
    info["strategy"] = strategy
    info["requested_strategy"] = requested
    info["strategy_reason"] = reason
    info["guard"] = guard
    info["profile"] = for_api(profile)
    info["identity"] = identity
    info["original_total"] = len(messages)
    info["managed_total"] = len(managed)
    info["excluded"] = excluded_count
    info["exclude_mode"] = exclude_mode
    info["runtime_blocks"] = runtime_blocks
    info["history_tokens"] = history_tokens
    return managed, info


def _deep_merge_safe(base: dict, override: dict) -> dict:
    """简单嵌套合并（避免与 config 模块循环依赖，这里自带一份）。"""
    from copy import deepcopy

    out = deepcopy(base)
    for k, v in (override or {}).items():
        if k in out and isinstance(out[k], dict) and isinstance(v, dict):
            out[k] = _deep_merge_safe(out[k], v)
        else:
            out[k] = deepcopy(v)
    return out
