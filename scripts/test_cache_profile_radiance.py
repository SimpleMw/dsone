"""
后端能力档案：新版 radiance-kvmem-server 识别回归（纯 stub，不依赖网络）。

背景（2026-11-21）：radiance 1.17.0 的 /props 不再暴露 kvmem 字段，
/props.kvmem 与 /kvmem 均 404、/metrics 无 kvmem 指标；只有 /v1/models
带 owned_by="radiance" + capabilities 专有扩展。旧判据 "kvmem" in props
会把 KVMem 误判成标准 llama.cpp（策略从 passthrough 掉到 summary）。

覆盖：
  * 新版 radiance → kvmem / retrieval / process / passthrough，来源可追溯；
  * 旧 fork（/props 带 kvmem）→ 仍 kvmem，且不额外请求 /v1/models；
  * 标准 llama.cpp / 假 radiance / models 不可达 → 不误判、不抛异常；
  * /props 不可达时 /v1/models 的 vLLM 兜底仍工作；
  * api_base 不带 /v1 时的 URL 构造、config 覆盖、空 api_base 降级。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import cache_profile as CP  # noqa: E402

PASS = 0
FAIL: list[str] = []


def check(name, actual, expected):
    global PASS
    if actual == expected:
        PASS += 1
    else:
        FAIL.append(f"{name}: 期望 {expected!r}，实际 {actual!r}")


def ok(name, cond):
    check(name, bool(cond), True)


BASE = "http://127.0.0.1:5757/v1"
PROPS_NEW = {
    "default_generation_settings": {"n_ctx": 262144},
    "total_slots": 1,
    "model_alias": "qwen3.8-27b",
    "build_info": "radiance 1.17.0",
}                                     # 关键点：顶层没有 kvmem 字段
MODELS_RADIANCE = {"object": "list", "data": [
    {"id": "qwen3.8-27b", "owned_by": "radiance",
     "capabilities": {"chat": True, "tools": True, "reasoning": True}}]}
MODELS_LLAMACPP = {"object": "list", "data": [
    {"id": "x", "owned_by": "llamacpp"}]}
MODELS_FAKE = {"object": "list", "data": [
    {"id": "x", "owned_by": "radiance"}]}
MODELS_VLLM = {"object": "list", "data": [
    {"id": "x", "owned_by": "vllm"}]}


def install(props, models=None, *, models_exc=False, props_exc=False):
    """替换 _http_json，返回被请求过的 URL 列表。"""
    seen: list[str] = []

    def fake(url, timeout=1.2):
        seen.append(url)
        if url.endswith("/props"):
            if props_exc:
                raise OSError("props down")
            return props
        if url.endswith("/models"):
            if models_exc:
                raise OSError("models down")
            return models
        raise OSError("no route: " + url)

    CP._http_json = fake
    return seen


def probe(api_base=BASE):
    return CP.probe_backend(api_base)


# ---- 1) 新版 radiance-kvmem-server：/props 无 kvmem 字段 ----
seen = install(PROPS_NEW, MODELS_RADIANCE)
p = probe()
check("新版 radiance 识别为 kvmem", p["backend"], "kvmem")
check("检索式匹配语义", p["match_mode"], "retrieval")
check("进程内作用域", p["scope"], "process")
check("不需要 slot 亲和", p["affinity_required"], False)
check("建议完整历史", p["recommended_strategy"], "passthrough")
check("窗口仍取自 /props", p["max_context"], 262144)
check("槽位数仍取自 /props", p["total_slots"], 1)
check("来源标明双端点", p["source"], "props+models")
ok("理由说明新版字段变化",
   "radiance" in p["reason"] and "kvmem" in p["reason"].lower())
ok("确实请求了 /v1/models", any(u.endswith("/models") for u in seen))
ok("命中字段仍含精确口径", "usage.prompt_cache_hit_tokens" in p["hit_fields"])
check("精简视图暴露识别来源", CP.for_api(p).get("source"), "props+models")

# ---- 2) 旧 fork：/props 仍带 kvmem 字段，行为不变 ----
seen = install({**PROPS_NEW, "kvmem": {"block_tokens": 128}}, MODELS_RADIANCE)
p = probe()
check("旧 fork 仍识别为 kvmem", p["backend"], "kvmem")
check("旧 fork 来源只标 /props", p["source"], "props")
ok("旧 fork 理由不变", "/props 含 kvmem" in p["reason"])
ok("旧 fork 不额外请求 /v1/models",
   not any(u.endswith("/models") for u in seen))

# ---- 3) 标准 llama.cpp：不能误判 ----
install(PROPS_NEW, MODELS_LLAMACPP)
p = probe()
check("标准 llama.cpp 不误判", p["backend"], "llama.cpp")
check("slot 级严格前缀", p["match_mode"], "slot_prefix")
check("单槽需要会话亲和", p["affinity_required"], True)
check("建议 L2 兜底", p["recommended_strategy"], "summary")
check("来源只标 /props", p["source"], "props")

# ---- 4) 判据必须两个条件同时成立 ----
install(PROPS_NEW, MODELS_FAKE)
check("只 owned_by=radiance 不足以判 KVMem", probe()["backend"], "llama.cpp")
install(PROPS_NEW, {"data": [{"owned_by": "radiance", "capabilities": []}]})
check("capabilities 非 dict 不判 KVMem", probe()["backend"], "llama.cpp")
install(PROPS_NEW, {"data": [{"owned_by": "radiance", "capabilities": {}}]})
check("capabilities 空 dict 不判 KVMem", probe()["backend"], "llama.cpp")
ok("_is_radiance_kvmem(None) 为假", not CP._is_radiance_kvmem(None))
ok("_is_radiance_kvmem(空 dict) 为假", not CP._is_radiance_kvmem({}))
ok("owned_by 大小写不敏感",
   CP._is_radiance_kvmem({"owned_by": "Radiance",
                          "capabilities": {"chat": True}}))

# ---- 5) /v1/models 不可达：降级而不是抛异常 ----
install(PROPS_NEW, models_exc=True)
p = probe()
check("models 不可达降级为 llama.cpp", p["backend"], "llama.cpp")
check("models 不可达仍保留 /props 高置信", p["confidence"], "high")
ok("_models_payload 异常返回 None",
   CP._models_payload(BASE, "http://127.0.0.1:5757") is None)

# ---- 6) /props 不可达时，/v1/models 兜底仍工作 ----
install(PROPS_NEW, MODELS_VLLM, props_exc=True)
check("/props 不可达时 vLLM 兜底", probe()["backend"], "vllm")

# ---- 7) URL 构造 / 覆盖 / 空地址 ----
seen = install(PROPS_NEW, MODELS_RADIANCE)
check("api_base 不带 /v1 仍能识别",
      probe("http://127.0.0.1:5757")["backend"], "kvmem")
ok("自动补成 /v1/models", "http://127.0.0.1:5757/v1/models" in seen)

p = CP.detect_profile(BASE, override={"backend": "vllm", "max_context": 32768},
                      force=True)
check("config 覆盖后端", p["backend"], "vllm")
check("config 覆盖窗口", p["max_context"], 32768)
ok("覆盖标记来源", "override" in p["source"])
check("空 api_base 降级 unknown", CP.probe_backend("")["backend"], "unknown")
ok("档案精简视图含后端", "backend" in CP.for_api(p))

print(f"\n通过 {PASS} 条断言，失败 {len(FAIL)} 条")
for f in FAIL:
    print("  x " + f)
sys.exit(1 if FAIL else 0)
