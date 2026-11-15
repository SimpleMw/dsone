"""
后端缓存能力档案（CacheProfile）——让上下文策略与具体推理框架解耦。

背景：dsone 后续会接 llama.cpp / KVMem / vLLM / SGLang / Ollama / LM Studio /
DeepSeek API 等完全不同的后端，它们的 KV 缓存语义差异很大：

  - KVMem         检索式（token LCP + 按 query 召回），进程内 RAM/SSD 分层，
                  允许非前缀复用，最宽容；
  - llama.cpp     严格前缀，缓存活在 **slot** 里，多会话轮换/并发会冷启动；
  - vLLM / SGLang 严格前缀 + 块级/token 级哈希 + LRU 淘汰，max_model_len 是硬上限；
  - DeepSeek API  严格前缀 + 落盘「缓存前缀单元」，命中字段 prompt_cache_*；
  - Ollama / LM Studio 基于 llama.cpp，命中字段常缺失。

所有后端的**共同分母**只有一条：从 token 0 起逐位一致的前缀 + 一致的计算身份
（模型 / tokenizer / chat template / 工具 schema 顺序）。本模块只负责识别后端
能力并给出建议策略，不做任何缓存实现。

探测方式：只读 HTTP（/props、/v1/models、/api/tags、/get_model_info），
带短超时 + 进程内 TTL 缓存；失败一律降级 unknown，绝不阻断对话。
config.json 的 cache_profile 段可显式覆盖任何字段（用于无法自动区分的场景）。
"""
from __future__ import annotations

import json
import threading
import time
import urllib.request
from datetime import datetime
from typing import Any

# 探测结果缓存：key = (root, model_id) -> (过期时间戳, profile)
_CACHE: dict[tuple[str, str], tuple[float, dict]] = {}
_CACHE_TTL = 90.0
_LOCK = threading.Lock()

_TIMEOUT = 1.2  # 单个探测请求的超时（秒）；宁可降级也不能让对话卡住


def _root_of(api_base: str) -> str:
    """把 .../v1 形式的 api_base 还原成服务根地址。"""
    s = (api_base or "").rstrip("/")
    for suffix in ("/v1", "/v1/"):
        if s.endswith(suffix):
            return s[: -len(suffix)]
    return s


def _http_json(url: str, timeout: float = _TIMEOUT) -> Any:
    """只读 GET 一个 JSON 端点；**必须绕开系统代理**（访问 127.0.0.1 的坑）。"""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with opener.open(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def _has(url: str) -> bool:
    """端点是否存在（HEAD 不一定被支持，直接 GET 并忽略内容）。"""
    try:
        _http_json(url)
        return True
    except Exception:  # noqa: BLE001
        return False


def _base_profile() -> dict[str, Any]:
    return {
        "backend": "unknown",
        "label": "未知后端",
        "match_mode": "strict_prefix",   # 未知时按最严格的口径设计，最安全
        "scope": "unknown",
        "max_context": None,
        "total_slots": None,
        "affinity_required": False,
        "hit_fields": [],
        "confidence": "low",
        "source": "fallback",
        "reason": "未能探测后端能力，按保守的严格前缀口径处理",
        "recommended_strategy": "passthrough",
        "probed_at": datetime.now().isoformat(timespec="seconds"),
    }


def _from_deepseek(p: dict, host: str) -> dict:
    p.update({
        "backend": "deepseek",
        "label": "DeepSeek API",
        "match_mode": "strict_prefix",
        "scope": "disk",
        "max_context": 128000,
        "total_slots": None,
        "affinity_required": False,       # 落盘缓存，无前缀亲和路由
        "hit_fields": ["usage.prompt_cache_hit_tokens", "usage.prompt_cache_miss_tokens"],
        "confidence": "high",
        "source": "host",
        "reason": "api_base 指向 DeepSeek 官方服务：严格前缀 + 缓存前缀单元落盘",
        "recommended_strategy": "passthrough",
    })
    return p


def _from_llamacpp(p: dict, props: dict) -> dict:
    """llama.cpp 系（含 KVMem fork）：/props 是它们共有的能力端点。"""
    is_kvmem = "kvmem" in props
    gen = props.get("default_generation_settings") or {}
    n_ctx = gen.get("n_ctx") or props.get("n_ctx")
    slots = props.get("total_slots")
    p.update({
        "backend": "kvmem" if is_kvmem else "llama.cpp",
        "label": "llama-kvmem-server" if is_kvmem else "llama.cpp llama-server",
        "match_mode": "retrieval" if is_kvmem else "slot_prefix",
        "scope": "process" if is_kvmem else "slot",
        "max_context": int(n_ctx) if isinstance(n_ctx, (int, float)) else None,
        "total_slots": int(slots) if isinstance(slots, (int, float)) else None,
        "affinity_required": bool(not is_kvmem and (slots or 0) <= 1),
        "hit_fields": ["usage.prompt_cache_hit_tokens", "timings.cache_n",
                       "slots.n_prompt_tokens_cache"],
        "confidence": "high",
        "source": "props",
        "reason": ("/props 含 kvmem 字段：检索式 KV 块复用，进程内 RAM/SSD 分层"
                   if is_kvmem else
                   "/props 为标准 llama.cpp：slot 级严格前缀，缓存随 slot 轮换失效"),
        "recommended_strategy": "passthrough" if is_kvmem else "summary",
    })
    return p


def _from_vllm(p: dict, owned_by: str) -> dict:
    sglang = "sglang" in owned_by.lower()
    p.update({
        "backend": "sglang" if sglang else "vllm",
        "label": "SGLang" if sglang else "vLLM",
        "match_mode": "strict_prefix",
        "scope": "process",
        "max_context": None,       # 需从启动参数 --max-model-len 拿，接口未暴露
        "total_slots": None,
        "affinity_required": False,
        "hit_fields": ["usage.prompt_tokens_details.cached_tokens"],
        "confidence": "medium",
        "source": "models",
        "reason": "块级/Token 级严格前缀哈希 + LRU 淘汰；超 max_model_len 会直接报错",
        "recommended_strategy": "summary",
    })
    return p


def probe_backend(api_base: str, model_id: str = "") -> dict[str, Any]:
    """同步探测一次后端能力（不做缓存）。任何异常都降级为 unknown。"""
    p = _base_profile()
    root = _root_of(api_base)
    host = root.lower()
    if not root:
        return p

    # 1) 云端 DeepSeek：不做任何网络探测，直接按 host 判定（避免公网超时）
    if "deepseek.com" in host:
        return _from_deepseek(p, host)

    # 2) llama.cpp 系：/props（KVMem fork 会多一个 kvmem 字段）
    try:
        props = _http_json(root + "/props")
        if isinstance(props, dict) and props:
            return _from_llamacpp(p, props)
    except Exception:  # noqa: BLE001
        pass

    # 3) SGLang：/get_model_info 是其专属端点
    try:
        info = _http_json(root + "/get_model_info")
        if isinstance(info, dict) and info:
            return _from_vllm(p, "sglang")
    except Exception:  # noqa: BLE001
        pass

    # 4) Ollama：/api/tags
    try:
        tags = _http_json(root + "/api/tags")
        if isinstance(tags, dict) and "models" in tags:
            p.update({
                "backend": "ollama", "label": "Ollama",
                "match_mode": "slot_prefix", "scope": "slot",
                "max_context": None, "total_slots": None,
                "affinity_required": True,
                "hit_fields": ["timings.prompt_n"],
                "confidence": "medium", "source": "api/tags",
                "reason": "Ollama 基于 llama.cpp，slot 级前缀缓存且命中字段常缺失",
                "recommended_strategy": "summary",
            })
            return p
    except Exception:  # noqa: BLE001
        pass

    # 5) /v1/models 的 owned_by 兜底：vLLM / LM Studio / 其它 OpenAI 兼容服务
    try:
        models = _http_json((api_base or root).rstrip("/") + "/models")
        data = models.get("data") if isinstance(models, dict) else None
        owned = ""
        if isinstance(data, list) and data and isinstance(data[0], dict):
            owned = str(data[0].get("owned_by") or "")
        low = owned.lower()
        if "vllm" in low or "sglang" in low:
            return _from_vllm(p, owned)
        if "lmstudio" in low or "lm studio" in low:
            p.update({
                "backend": "lmstudio", "label": "LM Studio",
                "match_mode": "slot_prefix", "scope": "slot",
                "max_context": None, "total_slots": None,
                "affinity_required": True, "hit_fields": ["timings.prompt_n"],
                "confidence": "medium", "source": "models",
                "reason": "LM Studio 基于 llama.cpp；命中字段通常缺失，观测会降级",
                "recommended_strategy": "summary",
            })
            return p
    except Exception:  # noqa: BLE001
        pass

    return p


def detect_profile(api_base: str, model_id: str = "",
                   override: dict | None = None, *, force: bool = False) -> dict[str, Any]:
    """带 TTL 缓存的探测入口。override 来自 config.json 的 cache_profile 段。"""
    key = (_root_of(api_base), model_id or "")
    now = time.monotonic()
    with _LOCK:
        cached = _CACHE.get(key)
        if cached and cached[0] > now and not force:
            profile = dict(cached[1])
        else:
            profile = probe_backend(api_base, model_id)
            _CACHE[key] = (now + _CACHE_TTL, dict(profile))
    if override:
        known = set(_base_profile()) | {"cache_profile"}
        profile.update({k: v for k, v in override.items()
                        if k in known and v is not None and v != ""})
        profile["source"] = "override+" + str(profile.get("source") or "fallback")
        profile["confidence"] = "high"
        profile["reason"] = "config.json 的 cache_profile 显式覆盖：" + str(profile.get("reason") or "")
    return profile


def invalidate() -> None:
    """切换 api_base / 模型后清空探测缓存。"""
    with _LOCK:
        _CACHE.clear()


def resolve_strategy(config: dict | None, profile: dict | None,
                     *, history_tokens: int = 0,
                     history_turns: int = 0) -> tuple[str, str, bool]:
    """按后端档案解析本轮实际使用的策略。

    返回 (strategy, reason, guard)：
      - guard=True 表示触发了「上下文硬上限保护」，无视用户选的策略强制裁剪。
    """
    cfg = config or {}
    chosen = str(cfg.get("strategy") or "passthrough")
    p = profile or {}
    backend = p.get("backend") or "unknown"
    match_mode = p.get("match_mode") or "strict_prefix"
    max_ctx = p.get("max_context")
    summary_cfg = cfg.get("summary") or {}
    trigger_tokens = int(summary_cfg.get("trigger_tokens") or 0)
    trigger_turns = int(summary_cfg.get("trigger_turns") or 0)

    # 硬上限保护放在最前面：无论用户选了哪种策略（包括显式 passthrough），
    # 都不能把超过后端窗口的历史原样发过去——vLLM / llama.cpp 会直接 400。
    if isinstance(max_ctx, (int, float)) and max_ctx > 0 and history_tokens:
        reserve = int((cfg.get("truncate") or {}).get("reserve_response_tokens") or 0)
        if history_tokens >= max_ctx - max(reserve, 512):
            return "truncate", (f"上下文已达后端窗口上限（{history_tokens} / {max_ctx} token），"
                                "强制裁剪避免请求失败"), True

    if chosen != "auto":
        return chosen, "用户/服务端显式指定", False

    # 检索式 / 超大窗口：完整历史最划算，压缩反而打断前缀
    if match_mode == "retrieval":
        return "passthrough", "后端为检索式 KV 复用，完整历史即可，无需压缩", False
    if isinstance(max_ctx, (int, float)) and max_ctx >= 128000:
        return "passthrough", f"后端窗口 {max_ctx} token 充裕，优先保持前缀稳定", False

    # 严格前缀 + 有限窗口：接近阈值时启用一次性压缩分叉，否则仍保持完整历史
    compress_at = trigger_tokens or (int(max_ctx * 0.6) if isinstance(max_ctx, (int, float)) else 0)
    over_tokens = bool(compress_at and history_tokens and history_tokens > compress_at)
    over_turns = bool(trigger_turns and history_turns and history_turns > trigger_turns)
    if over_tokens or over_turns:
        return "summary", (f"严格前缀后端（{backend}）历史已达压缩阈值，"
                           "启用冻结摘要分叉（只损失一轮命中）"), False
    return "passthrough", (f"严格前缀后端（{backend}）历史尚在预算内，"
                           "保持完整历史以获得最高命中率"), False


def observe_hit_fields(profile: dict, hit_source: str) -> dict:
    """从真实响应里学到「这个后端到底用哪个字段报命中」，回写档案。

    hit_source 形如 "usage" / "timings.cache_n" / "slots"；只影响展示，
    不改变策略决策。返回新的 profile dict（不修改入参）。
    """
    out = dict(profile)
    fields = list(out.get("hit_fields") or [])
    if hit_source and hit_source not in fields:
        fields.insert(0, hit_source)
        out["hit_fields"] = fields
        out["source"] = "observed+" + str(out.get("source") or "")
    return out


def for_api(profile: dict | None) -> dict:
    """给前端 /api/config 的精简视图（去掉冗长说明）。"""
    p = profile or {}
    return {
        "backend": p.get("backend", "unknown"),
        "label": p.get("label", "未知后端"),
        "match_mode": p.get("match_mode", "strict_prefix"),
        "scope": p.get("scope", "unknown"),
        "max_context": p.get("max_context"),
        "total_slots": p.get("total_slots"),
        "affinity_required": bool(p.get("affinity_required")),
        "confidence": p.get("confidence", "low"),
        "recommended_strategy": p.get("recommended_strategy", "passthrough"),
        "reason": p.get("reason", ""),
        "hit_fields": p.get("hit_fields") or [],
    }
