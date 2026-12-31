"""
通过 smolagents 调用大模型的封装。

默认对接本机 llama-server（OpenAI 兼容接口），地址/模型等默认值见 config.py
（DEFAULT_CONFIG）。如需切换模型 / 地址，可在调用 call_llm 时传入 config 覆盖。

用法：
    from app.llm import call_llm

    messages = [{"role": "user", "content": "你好"}]
    text = call_llm(messages)            # 仅返回文本
    msg  = call_llm(messages, return_full=True)  # 返回完整 ChatMessage
"""
from __future__ import annotations

import re
from typing import Any

from . import diag

try:
    from smolagents import OpenAIServerModel
except ImportError as exc:  # pragma: no cover
    raise ImportError(
        "需要先安装 smolagents：pip install smolagents"
    ) from exc

from .config import DEFAULT_CONFIG  # noqa: E402


# 「一个正文字都没吐、只有思考」时的落盘占位。
# 铁律：只给人看的数据走 SSE 旁路，绝不塞进 messages。旧实现把整段
# reasoning_content 当 delta 再推一次，几万字符半成品会被前端 persistContext
# 与服务端 save_context 当成完整答案写进 context.json，之后每轮都背着它。
# 现在答案气泡只留这条短占位，全文仍在「💭 思考过程」折叠块里可见。
UNFINISHED_ANSWER_PLACEHOLDER = (
    "（本轮输出未形成结论，完整内容已转入思考/计划区；如需继续请发送「继续」）"
)


# 模块级单例，避免每次调用都重建客户端
_model: "OpenAIServerModel | None" = None


# LLM 请求超时的兜底区间：太小会让长生成误杀，太大等于没有超时。
_LLM_TIMEOUT_MIN = 10
_LLM_TIMEOUT_MAX = 1800
_LLM_TIMEOUT_DEFAULT = 180


def _coerce_timeout(value: Any) -> float:
    """把配置里的 llm_timeout_seconds 归一成合法的秒数。

    config.json 是手写的，这里可能是字符串 / null / 负数 / 离谱大数——
    任何一种都不该让整个后端起不来或发出一个必然超时的请求，所以一律
    兜回默认值而不是抛错。
    """
    try:
        sec = float(value)
    except (TypeError, ValueError):
        return float(_LLM_TIMEOUT_DEFAULT)
    if sec != sec:  # NaN
        return float(_LLM_TIMEOUT_DEFAULT)
    return max(float(_LLM_TIMEOUT_MIN), min(float(_LLM_TIMEOUT_MAX), sec))


def _build_model(config: dict[str, Any] | None = None) -> "OpenAIServerModel":
    """根据配置构建 OpenAIServerModel。"""
    cfg = {**DEFAULT_CONFIG, **(config or {})}
    # client_kwargs 会被 smolagents 原样透传给 openai.OpenAI(**kwargs)。
    # 显式设 timeout：SDK 默认 read=600s + 自身 max_retries=2，一次卡住的请求
    # 能让会话线程挂十几分钟。max_retries 也一并收紧——重试由本模块的
    # _create_with_fallback 负责（它知道该摘哪个字段），SDK 层的盲目重试
    # 只会把同一个错误再撞两遍、白等三倍时间。
    timeout = _coerce_timeout(cfg.get("llm_timeout_seconds"))
    return OpenAIServerModel(
        model_id=cfg["model_id"],
        api_base=cfg["api_base"],
        api_key=cfg["api_key"],
        client_kwargs={"timeout": timeout, "max_retries": 0},
    )


def _get_model(config: dict[str, Any] | None = None) -> "OpenAIServerModel":
    global _model
    # 传了 config 就重建（允许切换模型 / 地址）；否则复用单例
    if config or _model is None:
        _model = _build_model(config)
    return _model


def usage_field(usage: Any, name: str, default=None):
    """从 OpenAI SDK 的 usage 对象或普通 dict 里取字段（两种形态都兼容）。"""
    if usage is None:
        return default
    if isinstance(usage, dict):
        return usage.get(name, default)
    return getattr(usage, name, default)


def response_field(obj: Any, name: str, default=None):
    """取响应对象上的字段，兼容 dict / pydantic 顶层字段 / model_extra 扩展字段。

    llama.cpp 系把 timings 放在 OpenAI 协议之外的扩展字段里，SDK 会收进
    model_extra（或在 model_dump 里），普通 getattr 取不到，所以统一走这里。
    """
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(name, default)
    v = getattr(obj, name, None)
    if v is None:
        extra = getattr(obj, "model_extra", None)
        if isinstance(extra, dict):
            v = extra.get(name)
    if v is None and hasattr(obj, "model_dump"):
        try:
            v = obj.model_dump().get(name)
        except Exception as e:
            diag.debug("llm", "model_dump 取字段 %s 失败: %s", name, e)
            v = None
    return default if v is None else v


def _reasoning_to_text(v: Any) -> str | None:
    """把各种形态的思考值归一成字符串；取不到返回 None。

    兼容：纯字符串 / {text|content|thinking|summary: str} 对象 /
    这类值的列表（逐段拼接）。
    """
    if isinstance(v, str):
        return v.strip() or None
    if isinstance(v, dict):
        for k in ("text", "content", "thinking", "summary"):
            if isinstance(v.get(k), str) and v[k].strip():
                return v[k]
        return None
    if isinstance(v, list):
        parts = [_reasoning_to_text(item) for item in v]
        return "".join(t for t in parts if t) or None
    return None


def extract_reasoning(obj: Any) -> str | None:
    """从 message / delta 对象里提取思考内容，兼容各家字段命名。

    不同厂商把"思考"放在不同字段：
        - reasoning_content   智谱 GLM / DeepSeek / qwen 系
        - reasoning           OpenAI o1/o3
        - thoughts            Gemini
        - thinking            部分厂商
    按上述顺序取第一个非空值；再兜底 content 为数组（Anthropic 风格）
    时找 thinking / reasoning block。都取不到返回 None。
    """
    if obj is None:
        return None
    for name in ("reasoning_content", "reasoning", "thoughts", "thinking"):
        t = _reasoning_to_text(response_field(obj, name))
        if t:
            return t
    content = response_field(obj, "content")
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") in ("thinking", "reasoning"):
                t = _reasoning_to_text(block.get("thinking") or block.get("text"))
                if t:
                    return t
    return None


def cache_stats(hit_tokens: Any, miss_tokens: Any, *,
                source: str = "usage",
                confidence: str = "exact") -> dict[str, Any] | None:
    """把缓存命中 / 未命中 token 数换算成命中率。

    旧入口保持兼容：cache_stats(hit, miss) 仍等价于 DeepSeek 口径。
    多口径统一由 cache_stats_from_response() 调用本函数，额外带 source /
    confidence，前端可据此说明「这个数字是实测还是推断」。

    后端不提供字段、或两者皆为 0（例如空请求）时返回 None——前端据此不显示徽标，
    避免把「没有数据」误报成「0% 命中」。
    """
    if hit_tokens is None and miss_tokens is None:
        return None
    try:
        hit = int(hit_tokens or 0)
        miss = int(miss_tokens or 0)
    except (TypeError, ValueError):
        return None
    total = hit + miss
    if total <= 0:
        return None
    return {"hit_tokens": hit, "miss_tokens": miss,
            "hit_ratio": round(hit / total, 4),
            "source": source, "confidence": confidence}


def cache_stats_from_response(usage: Any, *, timings: Any = None) -> dict[str, Any] | None:
    """多后端统一的命中观测，按口径可信度从高到低依次尝试。

    1. usage.prompt_cache_hit_tokens / prompt_cache_miss_tokens
       —— DeepSeek API 与 llama-kvmem-server 实测均返回，精确值；
    2. usage.prompt_tokens_details.cached_tokens
       —— OpenAI / vLLM 常见口径，miss = prompt_tokens - cached；
    3. timings.cache_n / timings.prompt_n
       —— llama.cpp 系（cache_n = 复用 token，prompt_n = 实际 prefill）；
    4. timings.prompt_n 与总输入 token 的差值
       —— 只剩 prompt_n 时做推断，标 confidence="low"，前端需注明「推断」。

    全部取不到返回 None，绝不臆造 0%。
    """
    hit = usage_field(usage, "prompt_cache_hit_tokens")
    miss = usage_field(usage, "prompt_cache_miss_tokens")
    # 两个量必须同时存在：只给一个时另一个按 0 处理会臆造出 100% / 0% 命中率。
    if hit is not None and miss is not None:
        return cache_stats(hit, miss, source="usage.prompt_cache_*",
                           confidence="exact")

    details = usage_field(usage, "prompt_tokens_details")
    cached = usage_field(details, "cached_tokens")
    prompt_tokens = usage_field(usage, "prompt_tokens")
    if cached is not None and prompt_tokens:
        try:
            return cache_stats(int(cached), max(0, int(prompt_tokens) - int(cached)),
                               source="usage.prompt_tokens_details.cached_tokens",
                               confidence="exact")
        except (TypeError, ValueError):
            pass

    cache_n = usage_field(timings, "cache_n") if timings is not None else None
    prompt_n = usage_field(timings, "prompt_n") if timings is not None else None
    if prompt_n is not None and cache_n is not None:
        return cache_stats(cache_n, prompt_n, source="timings.cache_n",
                           confidence="medium")
    if prompt_n is not None and prompt_tokens:
        try:
            inferred = max(0, int(prompt_tokens) - int(prompt_n))
        except (TypeError, ValueError):
            inferred = 0
        if inferred:
            return cache_stats(inferred, prompt_n, source="timings.prompt_n(diff)",
                               confidence="low")
    return None


def perf_stats(timings: Any) -> dict[str, Any] | None:
    """从 llama.cpp 系 timings 扩展字段提取生成 / 预填充速度。

    KVMem / llama-server 在最后一个流式 chunk（或非流式响应）里返回：
        predicted_per_second / predicted_n / predicted_ms —— 生成（decode）
        prompt_per_second    / prompt_n    / prompt_ms    —— 预填充（prefill）
    这些是服务端实测值，比前端按字数估算更准；DeepSeek / vLLM 等没有该
    字段时返回 None，前端会退回本地估算速度。字段名统一成 gen_* / prefill_*，
    避免和 usage.prompt_tokens（输入 token 数）混淆。
    """
    if timings is None:
        return None
    fields = {
        "predicted_per_second": "gen_tokens_per_second",
        "predicted_n": "gen_tokens",
        "predicted_ms": "gen_ms",
        "prompt_per_second": "prefill_tokens_per_second",
        "prompt_n": "prefill_tokens",
        "prompt_ms": "prefill_ms",
    }
    out: dict[str, Any] = {}
    for src, dst in fields.items():
        v = usage_field(timings, src)
        if v is None:
            continue
        try:
            out[dst] = round(float(v), 2)
        except (TypeError, ValueError):
            continue
    return out or None


def _has_image_part(content: Any) -> bool:
    """多模态 content 列表里是否含 image_url 片段。"""
    if not isinstance(content, list):
        return False
    return any(isinstance(p, dict) and p.get("type") == "image_url"
               for p in content)


def content_text(content: Any) -> str:
    """从 content（str 或多模态 list）抽取纯文本。

    供所有「只关心文字」的旁路场景统一调用：request_prompt、会话标题、
    判空、摘要压缩、日志回显、token 估算等。图片片段以 [图片] 占位，
    列表外的内部记账字段（id / include_in_context）不参与。
    """
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for p in content:
            if not isinstance(p, dict):
                continue
            if p.get("type") == "text":
                parts.append(str(p.get("text") or ""))
            elif p.get("type") == "image_url":
                parts.append("[图片]")
        return " ".join(x for x in parts if x).strip()
    return str(content)


def _merge_content(a: Any, b: Any) -> Any:
    """合并相邻同角色消息的 content（str / 多模态 list 任意组合）。

    - str + str   -> str（空行连接，与旧行为逐字节一致）
    - list + list -> list（parts 拼接，图片保留；两侧都以文本片段
      相接时插入空行文本片段，等价于旧的空行连接）
    - str + list / list + str -> list（文本侧转 text 片段）
    - None 视为空文本；空文本侧不产生空片段
    """
    def to_parts(x: Any) -> list[dict]:
        if x is None:
            return []
        if isinstance(x, list):
            return [dict(p) for p in x if isinstance(p, dict)]
        s = x if isinstance(x, str) else str(x)
        return [{"type": "text", "text": s}] if s.strip() else []

    pa, pb = to_parts(a), to_parts(b)
    if not pa and not pb:
        return ""
    if not isinstance(a, list) and not isinstance(b, list):
        sa = a if isinstance(a, str) else ("" if a is None else str(a))
        sb = b if isinstance(b, str) else ("" if b is None else str(b))
        return sa + "\n\n" + sb
    if pa and pb and pa[-1].get("type") == "text" and pb[0].get("type") == "text":
        pb = [{"type": "text", "text": "\n\n"}] + pb
    return pa + pb


def sanitize_messages(messages: Any) -> list[dict[str, Any]]:
    """
    把消息列表清洗成标准 {"role": "content"} 形态后再发给模型。

    本项目的消息对象带两个**内部记账字段**：
      - id                  ：前端为每条消息生成的稳定 id；
      - include_in_context  ："是否带入下次上下文"的逐条开关。
    它们原本只服务于前端与上下文裁剪，如果原样透传给 OpenAI 兼容接口，
    部分严格校验的服务端 / 网关会直接拒收整条请求（表现就是 400 或
    “wrong content: <内容>” 这类把 content 回显出来的报错）。

    这里统一：
      1. 剥离内部字段，只保留 role / content；
      2. 保证 content 是非空字符串——少数服务端（llama-server / LM Studio 系）
         不接受空字符串，这里兜底为一个空格；
      3. 兼容 dict 与 smolagents 的 ChatMessage 对象两种形态；
      4. **合并相邻的同角色消息**（用空行连接）——smolagents 的
         get_clean_message_list 遇到相邻同角色且 content 为字符串时会直接
         assert 失败（"Error: wrong content:<内容>"），典型触发场景是
         任务执行时 [.., user(原始需求), user(任务指令)] 连续两条 user。
        OpenAI 协议本身允许相邻同角色，合并后语义也更自然（模型看到的是
         一段完整意图，而不是被切成两条的碎片）。
    """
    cleaned: list[dict[str, str]] = []
    for m in messages or []:
        if isinstance(m, dict):
            role = m.get("role")
            content = m.get("content")
        else:
            role = getattr(m, "role", None)
            content = getattr(m, "content", None)
        if role is None:
            continue
        if content is None:
            content = ""
        elif isinstance(content, list):
            # 多模态 content：含图片片段则原样保留（底层模型支持 OpenAI 原生
            # list content）；纯文本列表照旧拍平成 str（非视觉后端安全降级）
            if _has_image_part(content):
                content = [dict(p) for p in content if isinstance(p, dict)]
                if not content:
                    content = " "
            else:
                content = " ".join(
                    str(p.get("text", "")) for p in content if isinstance(p, dict)
                )
        if not isinstance(content, str) and not isinstance(content, list):
            content = str(content)
        if isinstance(content, str) and content == "":
            content = " "  # 空 content 会让部分服务端拒绝请求
        # ---- 普通 chat 模式下的工具轨迹降级 ----
        # 历史里现在会有标准 assistant(tool_calls) / role=tool 消息。普通模式
        # 不挂工具 schema，若原样剥成「一条空 assistant + 一堆没有 tool_call_id
        # 的 tool 文本」，本机虽能容忍但语义退化，严格后端（vLLM / OpenAI）会 400。
        # 统一转成带出处的普通文本附注：模型仍能看到上轮真实 stdout，不会瞎编。
        # agent 模式不走 sanitize_messages（直接把 work 发给模型），协议字段不受影响。
        calls = (m.get("tool_calls") if isinstance(m, dict)
                 else getattr(m, "tool_calls", None))
        # 工具轨迹降级是纯文本路径：tool 结果与带 tool_calls 的 assistant
        # 正文都不会含图片，进入分支后再把多模态 content 转成文字（防御性）
        if role == "tool":
            cid = (m.get("tool_call_id") if isinstance(m, dict) else "") or ""
            if isinstance(content, list):
                content = content_text(content) or " "
            note = (f"【历史工具输出（call_id={cid}）】\n" if cid
                    else "【历史工具输出】\n")
            cleaned.append({"role": "user", "content": note + content})
            continue
        if calls:
            names: list[str] = []
            for tc in calls or []:
                fn = tc.get("function") if isinstance(tc, dict) else None
                nm = (fn or {}).get("name") if isinstance(fn, dict) else None
                if nm:
                    names.append(str(nm))
            summary = "【历史工具调用】" + ("、".join(names) if names else "")
            if isinstance(content, list):
                content = content_text(content) or " "
            content = ("" if content == " " else content + "\n") + summary
        cleaned.append({"role": str(role), "content": content})

    # 合并相邻同角色消息；role 为空串的异常消息不参与合并
    merged: list[dict[str, str]] = []
    for msg in cleaned:
        if (
            merged
            and msg["role"] == merged[-1]["role"]
            # role=tool 的消息不合并：连续工具结果必须各自保留，
            # 否则 tool_call_id 配对数量对不上，服务端会 400。
            and msg["role"] != "tool"
            and merged[-1]["content"] != " "
            and msg["content"] != " "
        ):
            merged[-1] = {
                "role": msg["role"],
                "content": _merge_content(merged[-1]["content"], msg["content"]),
            }
        elif merged and msg["role"] == merged[-1]["role"]:
            # 一方是空 content 兜底空格：直接跳过这条占位，避免引入无意义空行
            continue
        else:
            merged.append(msg)
    return merged


def _build_completion_kwargs(
    model,
    messages: list[dict[str, str]],
    *,
    temperature: float | None = None,
    max_tokens: int | None = None,
) -> dict[str, Any]:
    """
    复用 smolagents 的 prompt 转换逻辑构造底层 OpenAI 请求参数，
    再统一附加本项目特有的出口控制。

    与直接调 smolagents 的 model(...) 相比，自己持有 kwargs 的好处是：
    能附加 extra_body（如关闭 qwen3 系 thinking）、失败时降级重试，
    并在中断时显式关闭底层流。
    """
    kwargs = model._prepare_completion_kwargs(
        messages=sanitize_messages(messages),
        stop_sequences=None,
        response_format=None,
        tools_to_call_from=None,
        model=model.model_id,
        custom_role_conversions=model.custom_role_conversions,
        convert_images_to_image_urls=True,
    )
    if temperature is not None:
        kwargs["temperature"] = temperature
    if max_tokens is not None:
        kwargs["max_tokens"] = max_tokens
    return kwargs


def _thinking_extra_body(force_disable: bool = False,
                         disable_override: bool | None = None) -> dict[str, Any] | None:
    """
    返回关闭 thinking 的 extra_body；无需关闭时返回 None。

    force_disable=True 时无视全局配置强制关闭，专供内部辅助调用（上下文摘要
    max_tokens=512、任务规划 1024）——这类短请求一旦先输出一大段
    reasoning_content 就会把预算耗光、content 为空，直接拿到空白结果。
    其余调用一律跟随 DEFAULT_CONFIG['disable_thinking']，保证同一会话内
    主对话 / 自动续写轮 / 子任务用同一套 chat template，KV 前缀不分叉。

    llama.cpp / vLLM 系服务端通过 chat_template_kwargs 透传模板参数，
    不认该字段的服务端会报 400 —— 调用方需负责降级重试（见
    _create_with_fallback）。
    """
    cfg = DEFAULT_CONFIG
    off = disable_override if disable_override is not None else cfg.get("disable_thinking", True)
    if force_disable or off:
        return {"chat_template_kwargs": {"enable_thinking": False}}
    return None


# 逐请求思考预算的兜底默认值（config.py 的 _DEFAULT_MODEL 里也有一份生效值）。
# 0 / 负数 / 非整数 = 不启用。这是采样参数，不进 chat template，也不进
# compute_identity：同一会话内固定一个值即可，不会让 KVMem 的 KV 前缀失效。
DEFAULT_REASONING_BUDGET_TOKENS = 3072


def _reasoning_budget_extra_body(force_disable: bool = False,
                                budget: int | None = None,
                                disable_override: bool | None = None) -> dict[str, Any]:
    """
    返回逐请求思考预算字段；无需限流时返回空 dict。

    背景：thinking 开启时 reasoning_content 与 content 共用 max_tokens 预算，
    27B 模型在多轮工具循环里能把思考膨胀到几万字符、把整个预算吃光，导致
    答案被截断甚至只剩思考。llama.cpp b9982+ / KVMem fork 支持请求级
    reasoning_budget_tokens：思考到达预算即收束转入正文，答案预算随之独立，
    max_tokens 只当安全上限、不必再猜答案有多长。
    实测本机 5757：预算 16 时 reasoning_tokens 90→17，content 仍完整、
    finish_reason=stop，且不改 chat template（KV 前缀不受影响）。

    仅 thinking 开启时发；内部辅助调用（force_disable）与全局
    disable_thinking=true 都不需要预算。服务端不认该字段时由
    _create_with_fallback 单独去掉它重试，不影响 thinking 开关。

    budget（逐请求覆盖，前端「思考预算」换算而来）：
        None —— 未显式指定，沿用 config 的 reasoning_budget_tokens；
        0    —— 显式不限思考（留空=模型自适应），不发该字段；
        >0   —— 按该值限流。
    """
    cfg = DEFAULT_CONFIG
    if force_disable or (disable_override if disable_override is not None
                         else cfg.get("disable_thinking", True)):
        return {}
    if budget is None:
        raw = cfg.get("reasoning_budget_tokens", DEFAULT_REASONING_BUDGET_TOKENS)
        try:
            budget = int(raw)
        except (TypeError, ValueError):
            return {}
    return {"reasoning_budget_tokens": budget} if budget > 0 else {}


def _is_unknown_param_error(exc: Exception) -> bool:
    """服务端不接受某个请求体字段时抛出的 400 / BadRequest / unknown 错误。

    只对「参数不被接受」降级重试。判定必须收紧：早先用 "400" in msg 这种
    子串匹配，会把 "Timeout=400" / "Error code: 4000" 这类含 400 子串的
    超时与其它错误误判成参数问题，进而对着一个卡住的服务端白重试两遍。
    现在要求 400 是独立的错误码（紧跟 error code / status 语境），
    且显式排除超时类异常。
    """
    # 超时 / 连接类异常一律不降级：重试同一个卡住的请求没有意义。
    if isinstance(exc, (TimeoutError,)) or type(exc).__name__ in (
            "APITimeoutError", "APIConnectionError", "ConnectTimeout",
            "ReadTimeout", "ConnectTimeoutError"):
        return False
    msg = str(exc).lower()
    if "timeout" in msg or "timed out" in msg or "connection" in msg:
        return False
    # 400 必须是独立错误码：error code: 400 / status 400 / (400) / 400 -
    if re.search(r"(?:^|\D)400(?:\D|$)", msg):
        return True
    return "badrequest" in msg or "unknown" in msg


def _create_with_fallback(client, kwargs: dict[str, Any], *,
                          force_disable_thinking: bool = False,
                          reasoning_budget: int | None = None,
                          disable_thinking_override: bool | None = None):
    """
    发起请求；统一附带两类扩展字段：
      * chat_template_kwargs.enable_thinking  —— thinking 开关（模板参数）
      * reasoning_budget_tokens               —— 思考预算（采样参数）

    降级顺序：完整 extra_body → 去掉 reasoning_budget_tokens（旧版服务端不认
    逐请求预算）→ 去掉全部 extra_body（服务端也不认 chat_template_kwargs）。
    只对「参数不被接受」这类 400 重试，其它异常直接抛出。
    """
    extra = {
        **(_thinking_extra_body(force_disable_thinking,
                                disable_override=disable_thinking_override) or {}),
        **_reasoning_budget_extra_body(force_disable_thinking, budget=reasoning_budget,
                                       disable_override=disable_thinking_override),
    }
    if extra:
        try:
            return client.chat.completions.create(**kwargs, extra_body=extra)
        except Exception as e:  # noqa: BLE001
            if not _is_unknown_param_error(e):
                raise
        # 先只摘掉思考预算，保留 thinking 开关——否则降级会把 disable_thinking
        # 一起丢掉，配置明明关了思考却仍吐一大段 reasoning_content。
        trimmed = {k: v for k, v in extra.items()
                   if k != "reasoning_budget_tokens"}
        if trimmed and trimmed != extra:
            try:
                return client.chat.completions.create(**kwargs,
                                                      extra_body=trimmed)
            except Exception as e:  # noqa: BLE001
                if not _is_unknown_param_error(e):
                    raise
    return client.chat.completions.create(**kwargs)


def call_llm(
    messages: list[dict[str, str]],
    config: dict[str, Any] | None = None,
    *,
    return_full: bool = False,
    temperature: float | None = None,
    max_tokens: int | None = None,
    force_disable_thinking: bool = False,
    reasoning_budget: int | None = None,
) -> Any:
    """
    调用大模型并返回其回复。

    参数:
        messages:    消息列表，格式为
                     [{"role": "system", "content": "..."},
                      {"role": "user",   "content": "..."}]
                     也兼容 smolagents 的 ChatMessage 结构。
        config:      可选，覆盖默认模型配置（model_id / api_base / api_key）。
        return_full: 为 True 时返回完整响应 dict（含 role / content 等），
                     否则仅返回生成的文本内容（str）。
        temperature / max_tokens: 可选采样参数；传 None 时使用模型默认值。
        force_disable_thinking: 为 True 时无视全局配置强制关闭 thinking。
                     内部辅助调用（摘要 / 任务规划）的小 max_tokens 预算必须传
                     True；主对话不要用 call_llm，走 stream_llm / agent_loop。

    返回:
        大模型生成的文本（str），或完整响应（dict）。
    """
    model = _get_model(config)
    kwargs = _build_completion_kwargs(
        model, messages, temperature=temperature, max_tokens=max_tokens
    )
    response = _create_with_fallback(
        model.client, kwargs,
        force_disable_thinking=force_disable_thinking,
        reasoning_budget=reasoning_budget)
    if return_full:
        # 统一返回 dict，便于调用方按字段取用（兼容 pydantic 模型 / 普通对象 / dict）
        if hasattr(response, "model_dump"):
            return response.model_dump()
        if isinstance(response, dict):
            return response
        if hasattr(response, "__dict__"):
            return vars(response)
        return response
    # 提取文本：兼容 pydantic 模型与 dict 两种形态
    if hasattr(response, "choices") and response.choices:
        msg = response.choices[0].message
        content = getattr(msg, "content", None)
        if content is None and isinstance(msg, dict):
            content = msg.get("content")
        # thinking 模型在 thinking 未关闭时可能只回思考字段（各家命名不同），
        # 此时兜底用归一化后的思考内容，避免调用方拿到空回复
        if not content:
            content = extract_reasoning(msg) or ""
        return content
    if hasattr(response, "content"):
        return response.content
    if isinstance(response, dict):
        return response.get("content")
    return response


def stream_llm(
    messages: list[dict[str, str]],
    config: dict[str, Any] | None = None,
    *,
    temperature: float | None = None,
    max_tokens: int | None = None,
    stop_event=None,
    reasoning_budget: int | None = None,
    force_disable_thinking: bool = False,
    disable_thinking_override: bool | None = None,
):
    """
    流式调用大模型，逐段 yield 数据（用于网页 SSE 对话）。

    每次 yield 一个 dict，类型如下：
        {"type": "delta", "content": "<新增文本片段>"}
        {"type": "reasoning", "content": "<思考片段>"}
                                  # thinking 开启时 reasoning_content 实时透出，
                                  # 前端渲染成「💭 思考过程」折叠块
        {"type": "usage", "usage": {"input_tokens": int, "output_tokens": int,
                                    "cache": {"hit_tokens", "miss_tokens", "hit_ratio",
                                              "source", "confidence"},
                                    "perf": {"gen_tokens_per_second", "gen_tokens",
                                             "gen_ms", "prefill_tokens_per_second",
                                             "prefill_tokens", "prefill_ms"}}}
                                  # cache 仅在后端提供任一命中口径时出现；
                                  # confidence=low 表示由 timings.prompt_n 推断；
                                  # perf 仅在 llama.cpp 系返回 timings 时出现，
                                  # 前端流式期间仍按 delta 估算实时速度，流结束后
                                  # 用这里的服务端实测值作为最终平均速度
        {"type": "finish", "reason": "<finish_reason>"}   # 流正常结束时透出结束原因
        {"type": "error", "message": "<错误信息>"}   # 仅在异常时由调用方包装

    finish 事件的 reason 取值（OpenAI 协议）：
        stop    —— 自然结束（模型自行停止）；
        length  —— 达到 max_tokens 上限，回答被**截断**（调用方应续写或提示用户）；
        tool_calls / content_filter 等 —— 其他结束原因。
    用户主动中断（stop_event 置位）时**不会**发 finish 事件。

    参数与 call_llm 一致（config / temperature / max_tokens）。
    """
    model = _get_model(config)

    # 复用 smolagents 的 prompt 转换逻辑，构造底层 OpenAI 请求参数
    # （custom_role_conversions / 图片转 url 等），再自己持有流式对象，
    # 便于在中断时显式关闭底层连接，真正停止 llama-server 继续生成。
    # 注意：与 call_llm 一致，出口前先清洗，避免 id / include_in_context
    # 这类内部字段流到服务端触发严格校验失败。
    completion_kwargs = _build_completion_kwargs(
        model, messages, temperature=temperature, max_tokens=max_tokens
    )

    stream = None
    try:
        stream = _create_with_fallback(
            model.client,
            completion_kwargs | {
                "stream": True,
                "stream_options": {"include_usage": True},
            },
            reasoning_budget=reasoning_budget,
            force_disable_thinking=force_disable_thinking,
            disable_thinking_override=disable_thinking_override,
        )
        saw_content = False
        reasoning_buf: list[str] = []
        finish_reason: str | None = None
        # 命中统计统一在流结束后发一次：usage 与 timings 可能分处不同 chunk
        # （llama.cpp 把 timings 放在最后一个 chunk 的扩展字段里），
        # 边读边发会漏掉后到的口径，也可能让前端收到两个互相覆盖的 usage 事件。
        last_usage = None
        last_timings = None
        for event in stream:
            # 外部取消信号（前端点“停止”）：立即退出，触发 finally 关闭底层流
            if stop_event is not None and stop_event.is_set():
                break
            u = response_field(event, "usage")
            if u is not None:
                last_usage = u
            t = response_field(event, "timings")
            if t is not None:
                last_timings = t
            if event.choices:
                choice = event.choices[0]
                # 结束原因通常只在最后一个 chunk 带上（delta 为空、finish_reason 有值）
                fr = getattr(choice, "finish_reason", None)
                if fr:
                    finish_reason = fr
                if choice.delta:
                    c = getattr(choice.delta, "content", None)
                    if c:
                        saw_content = True
                        yield {"type": "delta", "content": c}
                    # thinking 开启时思考字段与 content 可能同片到达，
                    # 不能用 elif 跳过：实时推 reasoning 事件给前端折叠块展示。
                    # 各家字段命名不同（reasoning_content / reasoning / thoughts /
                    # thinking），统一走 extract_reasoning 归一化。
                    rc = extract_reasoning(choice.delta)
                    if rc:
                        reasoning_buf.append(rc)
                        yield {"type": "reasoning", "content": rc}
        if not saw_content and reasoning_buf:
            # 预算被思考耗光、一个正文字都没吐：思考已实时以 reasoning 事件
            # 推进折叠块，这里只推一条短占位，避免把几万字符半成品当完整答案
            # 写进 context.json（旧实现是把整段 thinking 再推一次 delta）。
            yield {"type": "delta", "content": UNFINISHED_ANSWER_PLACEHOLDER}
        if last_usage is not None or last_timings is not None:
            cache = cache_stats_from_response(last_usage, timings=last_timings)
            usage_obj = {
                "input_tokens": usage_field(last_usage, "prompt_tokens") or 0,
                "output_tokens": usage_field(last_usage, "completion_tokens") or 0,
            }
            if cache:
                usage_obj["cache"] = cache
            perf = perf_stats(last_timings)
            if perf:
                usage_obj["perf"] = perf
            yield {"type": "usage", "usage": usage_obj}
        # 流自然结束时透出结束原因；用户主动中断时不发（调用方按 stopped 处理）。
        # 关键场景：reason=length 表示回答被 max_tokens 截断，若丢弃该信号，
        # 上层无法感知“没输出完”，用户只会看到一段断在中途的文本。
        if finish_reason and not (stop_event is not None and stop_event.is_set()):
            yield {"type": "finish", "reason": finish_reason}
    finally:
        # 关键：无论正常结束、异常、还是被调用方 close()（GeneratorExit），
        # 都显式关闭底层 OpenAI 流，真正断开与 llama-server 的连接，
        # 否则服务端会一直把请求生成完。
        if stream is not None:
            try:
                stream.close()
            except Exception as e:
                diag.warn_exc("llm", "关闭 LLM 流失败", e)
