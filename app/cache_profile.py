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
from . import diag  # noqa: E402  诊断日志（吞异常留痕）

# 探测结果缓存：key = (root, model_id) -> (过期时间戳, profile)
_CACHE: dict[tuple[str, str], tuple[float, dict]] = {}
_CACHE_TTL = 90.0
_LOCK = threading.Lock()

_TIMEOUT = 1.2  # 单个探测请求的超时（秒）；宁可降级也不能让对话卡住

# 长会话内存安全阀：KVMem / Radiance 这类后端把历史 KV 块换出到主机 RAM，
# 完整历史逐轮递增时，每轮 SESSION_FORK + PREFIX_CAPTURE 会让「历史缓存」
# 只增不减。2026-11-19 实测：65535 逻辑窗口下历史到 38932 token 时，
# 12 GiB 的 RAM 历史缓存已占 10.41 GiB，加上每轮约 4.7 GiB 临时分配，
# 把 16 GB 内存的机器撑到提交 20 GB，后端 0xc0000409 崩溃。
# 旧 auto 策略的阈值是 0.6×窗口 + trigger_turns/trigger_tokens；这里按两道
# 约束取小值：相对窗口 0.35、以及估算口径的绝对上限 22000 token。
# 取绝对上限的原因：内存占用只跟历史长度线性相关，跟窗口无关；模板默认
# Context=262144，纯按比例会算出 9 万 token 的阈值，等于没有保护。
# 口径换算：dsone 的 count_tokens 是低估估算（实测同一段历史估算 26223，
# 后端真实 prompt 38932，约 1.48×），22000 估算约对应后端 3.2 万 token，
# 此时 RAM 历史缓存约 8~9 GiB / 12 GiB，还有一轮以上的余量。
# 可在 context_config 里传 memory_guard_ratio=0 关闭，或用
# memory_guard_ratio / memory_guard_tokens 自定义两道阈值。
MEMORY_GUARD_RATIO = 0.35
MEMORY_GUARD_TOKENS = 80000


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


def _models_payload(api_base: str, root: str) -> dict | None:
    """拉 /v1/models 并返回首条模型记录；任何异常都返回 None。"""
    base = (api_base or "").rstrip("/")
    if not base.endswith("/v1"):     # api_base 没写 /v1 时按服务根补上
        base = root.rstrip("/") + "/v1"
    try:
        models = _http_json(base + "/models")
    except Exception:  # noqa: BLE001
        return None
    data = models.get("data") if isinstance(models, dict) else None
    if isinstance(data, list) and data and isinstance(data[0], dict):
        return data[0]
    return None


def _is_radiance_kvmem(entry: dict | None) -> bool:
    """新版 radiance-kvmem-server 的 /props 不再暴露 kvmem 字段。

    实测（2026-11-21，radiance 1.17.0）：/props 顶层与全文都没有 kvmem，
    /props.kvmem 与 /kvmem 均 404，/metrics 也无相关指标；只有 /v1/models
    带该 fork 的专有扩展 —— owned_by="radiance" + capabilities 字典。
    两个条件同时成立才认定，避免把标准 llama.cpp / 别的 radiance 构建误判。
    """
    if not isinstance(entry, dict):
        return False
    owned = str(entry.get("owned_by") or "").strip().lower()
    caps = entry.get("capabilities")
    return owned == "radiance" and isinstance(caps, dict) and bool(caps)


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


def _from_llamacpp(p: dict, props: dict, *, kvmem_via: str = "") -> dict:
    """llama.cpp 系（含 KVMem fork）：/props 是它们共有的能力端点。

    kvmem_via="models" 表示新版 radiance-kvmem-server 由 /v1/models 的
    owned_by=radiance + capabilities 判定，/props 里已无 kvmem 字段；
    旧 fork 仍按 "/props 含 kvmem 字段" 判定，两者共用同一份档案。
    """
    is_kvmem = ("kvmem" in props) or kvmem_via == "models"
    gen = props.get("default_generation_settings") or {}
    n_ctx = gen.get("n_ctx") or props.get("n_ctx")
    slots = props.get("total_slots")
    if kvmem_via == "models":
        reason = ("/v1/models 的 owned_by=radiance + capabilities：新版 KVMem "
                  "fork，检索式 KV 块复用（/props 不再暴露 kvmem 字段）")
    elif is_kvmem:
        reason = "/props 含 kvmem 字段：检索式 KV 块复用，进程内 RAM/SSD 分层"
    else:
        reason = "/props 为标准 llama.cpp：slot 级严格前缀，缓存随 slot 轮换失效"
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
        "source": "props+models" if kvmem_via == "models" else "props",
        "reason": reason,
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

    # 2) llama.cpp 系：/props 是共有端点。新版 radiance-kvmem-server 不再
    #    往 /props 写 kvmem 字段，需再用 /v1/models 的专有字段确认一次。
    try:
        props = _http_json(root + "/props")
        if isinstance(props, dict) and props:
            via = ""
            if "kvmem" not in props and _is_radiance_kvmem(
                    _models_payload(api_base or "", root)):
                via = "models"
            return _from_llamacpp(p, props, kvmem_via=via)
    except Exception as e:  # noqa: BLE001
        diag.warn_exc("cache", "能力探测：llama.cpp 路径失败", e)

    # 3) SGLang：/get_model_info 是其专属端点
    try:
        info = _http_json(root + "/get_model_info")
        if isinstance(info, dict) and info:
            return _from_vllm(p, "sglang")
    except Exception as e:  # noqa: BLE001
        diag.warn_exc("cache", "能力探测：vLLM/SGLang 路径失败", e)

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
    except Exception as e:  # noqa: BLE001
        diag.warn_exc("cache", "能力探测：全部路径失败，降级 unknown", e)

    # 5) /v1/models 的 owned_by 兜底：vLLM / LM Studio / 其它 OpenAI 兼容服务
    entry = _models_payload(api_base or "", root)
    owned = str(entry.get("owned_by") or "") if entry else ""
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
    """解析本轮实际使用的策略（显式配置直通；auto 已移除）。

    返回 (strategy, reason, guard)：
      - guard=True 表示触发了强制保护，无视用户/前端选的策略：
        「窗口硬上限」→ truncate；「压缩阈值」（compression_threshold，
        原长会话内存安全阀）→ 按用户 strategy 压缩（summary / truncate）。
    """
    cfg = config or {}
    chosen = str(cfg.get("strategy") or "passthrough")
    p = profile or {}
    max_ctx = p.get("max_context")

    # 硬上限保护放在最前面：无论用户选了哪种策略（包括显式 passthrough），
    # 都不能把超过后端窗口的历史原样发过去——vLLM / llama.cpp 会直接 400。
    if isinstance(max_ctx, (int, float)) and max_ctx > 0 and history_tokens:
        reserve = int((cfg.get("truncate") or {}).get("reserve_response_tokens") or 0)
        if history_tokens >= max_ctx - max(reserve, 512):
            return "truncate", (f"上下文已达后端窗口上限（{history_tokens} / {max_ctx} token），"
                                "强制裁剪避免请求失败"), True

    # 单一压缩阈值（原「长会话内存安全阀」与用户策略的合并）：本机 KV 历史
    # 缓存（RAM/SSD 分层）的占用与历史长度近似线性，且每轮 fork 都会留下新
    # 快照，历史无保护地涨到硬上限前内存往往先爆。阈值优先取
    # compression_threshold（int，token 数；0=不限制，只留窗口硬上限）；
    # 未配置或非法时回退旧口径 min(ratio×窗口, memory_guard_tokens)。
    # 云端落盘缓存（scope=disk，如 DeepSeek API）没有本机内存压力，跳过。
    if isinstance(max_ctx, (int, float)) and max_ctx > 0 and history_tokens \
            and p.get("scope") != "disk":
        soft = 0
        threshold = cfg.get("compression_threshold")
        if isinstance(threshold, int) and not isinstance(threshold, bool) \
                and threshold >= 0:
            soft = threshold
        else:
            ratio = cfg.get("memory_guard_ratio", MEMORY_GUARD_RATIO)
            try:
                ratio = float(ratio)
            except (TypeError, ValueError):
                ratio = MEMORY_GUARD_RATIO
            if ratio > 0:
                try:
                    cap = int(cfg.get("memory_guard_tokens", MEMORY_GUARD_TOKENS))
                except (TypeError, ValueError):
                    cap = MEMORY_GUARD_TOKENS
                by_ratio = int(max_ctx * ratio)
                bounds = [v for v in (by_ratio, cap) if v > 0]
                soft = min(bounds) if bounds else 0
        if soft > 0 and history_tokens >= soft:
            if chosen == "truncate":
                return "truncate", (f"上下文历史已达 {history_tokens} token"
                                     f"（压缩阈值 {soft}，后端窗口 {max_ctx}），"
                                     "按用户指定方式压缩：固定前缀+尾部窗口"), True
            return "summary", (f"上下文历史已达 {history_tokens} token"
                                f"（压缩阈值 {soft}，后端窗口 {max_ctx}），"
                                "强制冻结摘要分叉，避免本机 KV 历史缓存撑爆内存"), True

    return chosen, "用户/服务端显式指定", False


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
        # 识别来源（props / props+models / models / host / override+...）：
        # 后端契约变化时，这是排查误判的第一手线索，只作诊断不进上下文。
        "source": p.get("source", "fallback"),
        "recommended_strategy": p.get("recommended_strategy", "passthrough"),
        "reason": p.get("reason", ""),
        "hit_fields": p.get("hit_fields") or [],
    }
