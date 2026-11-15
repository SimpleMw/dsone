"""
自测：websearch 工具 + 「Agent 工具 / 提示词」配置链路（无需真实模型、无需联网）。

覆盖：
  A. 工具配置：tools.websearch 全字段白名单写入 config.json + 热重载、
     provider 枚举校验、字符串长度限制、endpoint 的 http(s) 协议校验、
     未知字段拒绝、配置副本隔离；
  B. 提示词：websearch_tool_prompt 可覆写、留空回落代码默认、overridden 标记；
  C. 工具本体：全局注册表 / schema / 空 query 拒绝 /
     DuckDuckGo lite 结果页解析（含 uddg 重定向还原）；
  D. 多源：SearXNG JSON / HTML、Bing HTML 解析、endpoint 归一化、
     内网绕代理判定、回退源地址隔离、fallback 链与逐源错误聚合（mock，不联网）。

全程用临时目录里的 config.json，不会改动项目真实配置。
运行：
    D:/soft/miniconda/envs/myenv/python.exe scripts/test_websearch_config.py
"""
from __future__ import annotations

import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app.config as cfg  # noqa: E402
import app.tools as tools  # noqa: E402
from app.config import (  # noqa: E402
    get_prompts_config, get_prompts_overridden, get_tools_config,
    reload_config, save_prompts_config, save_tools_config,
)
from app.prompt import WEBSEARCH_TOOL_PROMPT  # noqa: E402
from app.tools import (  # noqa: E402
    WEBSEARCH_TOOL_SCHEMA, _decode_duckgo_html, registry,
    run_websearch, websearch_tool_schema,
)

PASSED = 0


def check(name, cond, extra=""):
    global PASSED
    if cond:
        PASSED += 1
        print("PASS " + name)
    else:
        print("FAIL " + name, extra)
        raise AssertionError(name)


def read_raw():
    with open(cfg.CONFIG_JSON_PATH, encoding="utf-8") as f:
        return json.load(f)


def test_tools_config(tmpdir):
    # 起点：空配置 -> 全部回落代码默认（含 websearch 段）
    cfg.CONFIG_JSON_PATH = os.path.join(tmpdir, "config.json")
    # 配置分两层后，save_* 恒写 USER_CONFIG_JSON_PATH：两层都指向同一临时文件，
    # 读写闭环仍成立，也不会在真实的 ~/.dsone/config.json 里留下影子配置。
    cfg.USER_CONFIG_JSON_PATH = cfg.CONFIG_JSON_PATH
    with open(cfg.CONFIG_JSON_PATH, "w", encoding="utf-8") as f:
        json.dump({}, f)
    reload_config()

    base = get_tools_config()
    check("websearch 有内置默认配置", "websearch" in base)
    check("websearch 默认关闭", base["websearch"]["enabled"] is False)
    check("默认主源 searxng", base["websearch"]["provider"] == "searxng")
    check("默认端点留空（按 provider 回落）", base["websearch"]["endpoint"] == "")
    check("默认备用源 bing", base["websearch"]["fallback"] == "bing")
    check("max_results 默认 5", base["websearch"]["max_results"] == 5)
    for fk in ("provider", "endpoint", "engines", "language", "fallback"):
        check(f"字段白名单含 {fk}", fk in cfg._TOOL_FIELD_SCHEMA["websearch"])

    # 完整字段写入：面板「保存」走的就是这条路径
    ok, err = save_tools_config({"websearch": {
        "enabled": True,
        "provider": "bing",
        "endpoint": "https://www.bing.com/search",
        "engines": "bing,baidu",
        "language": "zh-CN",
        "fallback": "searxng,duckduckgo",
        "max_results": 3,
        "timeout_seconds": 15,
    }})
    check("websearch 全字段保存成功", ok, err)
    raw = read_raw()["tools"]["websearch"]
    check("写入 config.json", raw["provider"] == "bing" and raw["engines"] == "bing,baidu"
          and raw["language"] == "zh-CN" and raw["fallback"] == "searxng,duckduckgo")
    check("热重载后 TOOLS_CONFIG 生效",
          get_tools_config()["websearch"]["provider"] == "bing")
    check("server 快照引用同步", cfg.TOOLS_CONFIG["websearch"]["max_results"] == 3)

    # 越界钳制 / 枚举 / 字符串长度 / 协议校验 / 未知字段
    save_tools_config({"websearch": {"max_results": 999, "timeout_seconds": 999}})
    check("范围钳制", get_tools_config()["websearch"]["max_results"] == 20
          and get_tools_config()["websearch"]["timeout_seconds"] == 120)
    ok_bad, err_bad = save_tools_config({"websearch": {"provider": "google"}})
    check("拒绝非法 provider", not ok_bad and "searxng" in err_bad, err_bad)
    check("拒绝后 provider 未变", read_raw()["tools"]["websearch"]["provider"] == "bing")
    ok_long, err_long = save_tools_config({"websearch": {"engines": "x" * 300}})
    check("拒绝超长字符串", not ok_long and "不能超过" in err_long, err_long)
    ok2, err2 = save_tools_config({"websearch": {"endpoint": "file:///etc/passwd"}})
    check("拒绝非 http(s) 端点", not ok2 and "http" in err2, err2)
    check("拒绝后原文件未变",
          read_raw()["tools"]["websearch"]["endpoint"] == "https://www.bing.com/search")
    ok3, err3 = save_tools_config({"websearch": {"evil": 1}})
    check("拒绝未知字段", not ok3 and "未知字段" in err3, err3)
    ok4, _ = save_tools_config({"websearch": {"endpoint": ""}})
    check("空端点允许（回落内置默认）", ok4)

    # 副本隔离：调用方改动不污染全局
    snapshot = get_tools_config()
    snapshot["websearch"]["enabled"] = False
    check("get_tools_config 返回副本", cfg.TOOLS_CONFIG["websearch"]["enabled"] is True)


def test_prompts_config():
    check("提示词白名单含 websearch_tool_prompt",
          "websearch_tool_prompt" in cfg._PROMPT_FIELDS)
    ok, err = save_prompts_config({"websearch_tool_prompt": "【自定义】只查官方资料"})
    check("提示词覆写保存成功", ok, err)
    check("覆写生效", get_prompts_config()["websearch_tool_prompt"] == "【自定义】只查官方资料")
    check("overridden 标记为 True",
          get_prompts_overridden()["websearch_tool_prompt"] is True)
    ok2, _ = save_prompts_config({"websearch_tool_prompt": ""})
    check("留空保存成功", ok2)
    check("空串回落代码默认",
          get_prompts_config()["websearch_tool_prompt"] == WEBSEARCH_TOOL_PROMPT)
    check("overridden 标记为 False",
          get_prompts_overridden()["websearch_tool_prompt"] is False)
    check("其它提示词仍是代码默认",
          get_prompts_config()["system_prompt"] == cfg._DEFAULT_PROMPTS["system_prompt"])


def test_websearch_tool():
    t = registry.get("websearch")
    check("注册表含 websearch", t is not None and t.fn is run_websearch)
    check("注册表含 run_bash", registry.get("run_bash") is not None)
    s = websearch_tool_schema()
    check("schema 名称", s["function"]["name"] == "websearch")
    check("schema 必填 query", s["function"]["parameters"]["required"] == ["query"])
    s["function"]["name"] = "mutated"
    check("schema 返回副本", WEBSEARCH_TOOL_SCHEMA["function"]["name"] == "websearch")

    empty = run_websearch("   ")
    check("空关键词不联网直接拒绝", empty["ok"] is False and empty["results"] == [])
    check("失败结果带 provider 字段", empty["provider"] == "")
    check("HTML 实体统一还原", tools._strip_html("A &amp; B &#183; C&ensp;D") == "A & B · C D")

    html = """
    <a class="result-link" href="/l/?uddg=https%3A%2F%2Fexample.com%2Fa">标题 &amp; A</a>
    <a class="result-snippet" href="#">摘要 A</a>
    <a class="result-link" href="https://example.com/b">标题 B</a>
    <a class="result-snippet" href="#">摘要 B</a>
    """
    hits = _decode_duckgo_html(html, 5)
    check("解析到 2 条结果", len(hits) == 2)
    check("还原 uddg 重定向", hits[0]["url"] == "https://example.com/a")
    check("HTML 实体还原", hits[0]["title"] == "标题 & A")
    check("摘要对齐", hits[0]["snippet"] == "摘要 A" and hits[1]["snippet"] == "摘要 B")
    check("max_results 截断", len(_decode_duckgo_html(html, 1)) == 1)


def test_search_providers():
    # 内网地址必须绕代理，公网地址保留系统代理设置
    check("内网地址判定", tools._is_private_host("192.168.2.39")
          and tools._is_private_host("127.0.0.1"))
    check("公网地址判定", not tools._is_private_host("www.bing.com"))
    check("172.16~31 判定", tools._is_private_host("172.20.1.2")
          and not tools._is_private_host("172.32.1.2"))

    # endpoint 归一化：基址 / 带尾斜杠 / 完整 /search / 子路径部署
    check("基址归一化",
          tools._searxng_search_url("http://192.168.2.39:6767/")
          == "http://192.168.2.39:6767/search")
    check("完整 /search 归一化",
          tools._searxng_search_url("http://x/searx/search") == "http://x/searx/search")
    check("子路径部署", tools._searxng_search_url("http://x/searx/") == "http://x/searx/search")
    # 回退源不能复用主源的内网地址（否则会去请求 SearXNG 却按 Bing 解析）
    check("回退源地址隔离",
          tools._endpoint_for("bing", {"endpoint": "http://192.168.2.39:6767"})
          == tools._PROVIDER_ENDPOINTS["bing"])
    check("主源使用自定义地址",
          tools._endpoint_for("searxng", {"endpoint": "http://192.168.2.39:6767"})
          == "http://192.168.2.39:6767")

    # SearXNG JSON
    payload = {"results": [
        {"title": "A &amp; B", "url": "https://a.example",
         "content": "<b>snip</b> A", "engine": "bing"},
        {"title": "C", "url": "https://c.example", "content": "snip C"},
    ], "unresponsive_engines": [["brave", "timeout"], ["baidu", "CAPTCHA"]]}
    hits, notes = tools._decode_searxng_json(json.dumps(payload), 5)
    check("SearXNG JSON 解析 2 条", len(hits) == 2)
    check("SearXNG 标题实体还原", hits[0]["title"] == "A & B")
    check("SearXNG 摘要去标签", hits[0]["snippet"] == "snip A")
    check("上游引擎告警", len(notes) == 2 and "timeout" in notes[0])
    check("max_results 截断", len(tools._decode_searxng_json(json.dumps(payload), 1)[0]) == 1)
    answers, _ = tools._decode_searxng_json(
        json.dumps({"results": [], "answers": [{"answer": "42"}]}), 5)
    check("answers 兜底", len(answers) == 1 and answers[0]["title"] == "42")

    # SearXNG HTML（JSON 被禁用时的回落）
    sx_html = """
    <article class="result result-default"><h3><a href="https://sx.example">SX 标题</a></h3>
    <p class="content">SX &amp; 摘要</p></article>
    <article class="result"><h3><a href="https://sx2.example">SX2</a></h3>
    <p class="content">摘要2</p></article>
    """
    sx_hits = tools._decode_searxng_html(sx_html, 5)
    check("SearXNG HTML 解析 2 条", len(sx_hits) == 2)
    check("SearXNG HTML 实体还原", sx_hits[0]["snippet"] == "SX & 摘要")

    # Bing HTML
    bing_html = """
    <li class="b_algo"><h2><a href="https://b.example">Bing &#183; 标题</a></h2>
    <p>2026年&ensp;&#0183;&ensp;摘要 A</p></li>
    <li class="b_algo"><h2><a href="https://b2.example">B2</a></h2><p>摘要 B</p></li>
    """
    bh = tools._decode_bing_html(bing_html, 5)
    check("Bing HTML 解析 2 条", len(bh) == 2)
    check("Bing 实体还原", "·" in bh[0]["title"] and "摘要" in bh[0]["snippet"])

    # fallback 链（替换单源分发，全程不联网）
    real = tools._search_once
    calls: list[str] = []

    def fake(provider, query, cfg_, timeout, max_results):
        calls.append(provider)
        if provider == "searxng":
            return [], "返回 0 条结果（上游引擎：duckduckgo(timeout)）"
        if provider == "bing":
            return [{"title": "命中", "url": "https://hit.example",
                     "snippet": "摘要"}], ""
        return [], "请求失败：timed out"

    tools._search_once = fake
    try:
        r = run_websearch("测试关键词",
                          cfg={"provider": "searxng", "fallback": "bing,duckduckgo",
                               "max_results": 3})
        check("fallback 命中备用源",
              r["ok"] is True and r["provider"] == "bing" and r["count"] == 1)
        check("尝试顺序正确", calls == ["searxng", "bing"], str(calls))
        check("stdout 说明主源真实原因",
              "duckduckgo(timeout)" in r["stdout"] and "Bing" in r["stdout"])
        calls.clear()
        r2 = run_websearch("测试关键词",
                           cfg={"provider": "searxng", "fallback": "duckduckgo",
                                "max_results": 3})
        check("全失败返回逐源原因",
              r2["ok"] is False and "SearXNG" in r2["error"]
              and "DuckDuckGo" in r2["error"] and "timed out" in r2["error"])
        check("全失败尝试顺序", calls == ["searxng", "duckduckgo"], str(calls))
        calls.clear()
        r3 = run_websearch("测试关键词",
                           cfg={"provider": "searxng", "fallback": "", "max_results": 3})
        check("空 fallback 不回退", r3["ok"] is False and calls == ["searxng"])
        calls.clear()
        r4 = run_websearch("测试关键词",
                           cfg={"provider": "unknown", "fallback": "bing", "max_results": 3})
        check("非法 provider 回落 searxng",
              r4["ok"] is True and calls == ["searxng", "bing"], str(calls))
    finally:
        tools._search_once = real
    check("mock 已还原", tools._search_once is real)


def main():
    with tempfile.TemporaryDirectory(prefix="dsone_ws_cfg_") as tmpdir:
        test_tools_config(tmpdir)
        test_prompts_config()
    test_websearch_tool()
    test_search_providers()
    print("\n全部通过：%d 项断言" % PASSED)


if __name__ == "__main__":
    main()
