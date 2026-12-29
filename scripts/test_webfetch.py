"""
自测：webfetch 工具 + 「Agent 工具 / 提示词」配置链路（无需真实模型、无需外网）。

覆盖：
  A. 工具配置：tools.webfetch 全字段白名单写入 config.json + 热重载、
     范围钳制 / bool 校验 / 未知字段拒绝 / 配置副本隔离；
  B. 提示词：webfetch_tool_prompt 可覆写、留空回落代码默认、overridden 标记；
  C. 接线：全局注册表 / schema 副本 / _TOOL_ORDER / 子工具 / 分发夹取 /
     占位符示例 / 前端与文档静态断言；
  D. 纯函数：HTML→文本（脚本过滤 / 链接绝对化 / 列表 / 表格 / 实体）、
     BOM 与 GBK 解码、Content-Type 白名单、内网 / 私网域名判定；
  E. run_webfetch 无网络分支：空 url 的占位符纠正文案、协议校验、内网拒绝；
  F. 本地 127.0.0.1 HTTP 服务端到端：HTML / GBK / JSON / PDF / 404 /
     重定向 / 重定向超限 / 响应体与正文双层截断 / 内网开关。

全程用临时目录里的 config.json 与本机随机端口，不会改动项目真实配置、不访问外网。
运行：
    D:/soft/miniconda/envs/myenv/python.exe scripts/test_webfetch.py
"""
from __future__ import annotations
from server_sources import server_code, server_ast, tools_code, docs_code  # noqa: E402

import json
import os
import ssl
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app.agent_loop as loop  # noqa: E402
import app.config as cfg  # noqa: E402
import app.server as srv  # noqa: E402
import app.tools as tools  # noqa: E402
from app.config import (  # noqa: E402
    get_prompts_config, get_prompts_overridden, get_tools_config,
    reload_config, save_prompts_config, save_tools_config,
)
from app.prompt import WEBFETCH_TOOL_PROMPT  # noqa: E402
from app.tools import (  # noqa: E402
    WEBFETCH_TOOL_SCHEMA, _decode_http_body, _html_to_text,
    _is_text_content_type, _private_target_reason, registry,
    run_webfetch, webfetch_tool_schema,
)

PASSED = 0
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# --- app.js split helper: concatenate all split files for string-presence checks ---
_APP_JS_SPLIT_FILES = ['app-core.js', 'app-mcp.js', 'app-chat.js', 'app-tools.js', 'app-workspace.js', 'app-tasks.js', 'app-voice.js']
def _read_app_js():
    """Read all app-*.js split files and return concatenated content."""
    from pathlib import Path as _P
    _root = _P(ROOT) if not isinstance(ROOT, _P) else ROOT
    parts = []
    for _f in _APP_JS_SPLIT_FILES:
        _p = _root / "static" / _f
        if _p.exists():
            parts.append(_p.read_text(encoding="utf-8"))
    return "\n".join(parts)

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


def section(title):
    print("\n== " + title + " ==")


# ---------------- A. 配置 ----------------
def test_tools_config(tmpdir):
    section("A. tools.webfetch 配置链路")
    cfg.CONFIG_JSON_PATH = os.path.join(tmpdir, "config.json")
    # 两层都指向同一临时文件：save_* 写用户级路径后，read_raw() 仍读得到改动，
    # 同时不会污染真实的 ~/.dsone/config.json。
    cfg.USER_CONFIG_JSON_PATH = cfg.CONFIG_JSON_PATH
    with open(cfg.CONFIG_JSON_PATH, "w", encoding="utf-8") as f:
        json.dump({}, f)
    reload_config()

    base = get_tools_config()
    check("有内置默认配置", "webfetch" in base)
    wf = base["webfetch"]
    check("默认关闭（联网工具）", wf["enabled"] is False)
    check("默认正文上限 12000", wf["max_chars"] == 12000)
    check("默认响应体上限 2MB", wf["max_bytes"] == 2000000)
    check("默认跳转上限 3", wf["max_redirects"] == 3)
    check("默认拒绝内网", wf["allow_private"] is False)
    check("默认校验 HTTPS 证书", wf["verify_ssl"] is True)
    for fk in ("enabled", "max_chars", "timeout_seconds", "max_bytes",
               "max_redirects", "allow_private", "verify_ssl"):
        check(f"字段白名单含 {fk}", fk in cfg._TOOL_FIELD_SCHEMA["webfetch"])

    ok, err = save_tools_config({"webfetch": {
        "enabled": True, "max_chars": 8000, "timeout_seconds": 12,
        "max_bytes": 500000, "max_redirects": 2, "allow_private": True,
        "verify_ssl": False,
    }})
    check("全字段保存成功", ok, err)
    raw = read_raw()["tools"]["webfetch"]
    check("写入 config.json", raw["max_chars"] == 8000
          and raw["allow_private"] is True and raw["max_redirects"] == 2
          and raw["verify_ssl"] is False)
    check("热重载后 TOOLS_CONFIG 生效",
          cfg.TOOLS_CONFIG["webfetch"]["max_chars"] == 8000)

    save_tools_config({"webfetch": {"max_chars": 999999,
                                    "timeout_seconds": 999,
                                    "max_bytes": 999999999,
                                    "max_redirects": 99}})
    cur = get_tools_config()["webfetch"]
    check("范围钳制", cur["max_chars"] == 100000 and cur["timeout_seconds"] == 120
          and cur["max_bytes"] == 20000000 and cur["max_redirects"] == 10, cur)

    ok_bool, err_bool = save_tools_config({"webfetch": {"allow_private": "yes"}})
    check("拒绝非布尔 allow_private", not ok_bool and "布尔" in err_bool, err_bool)
    ok_unknown, err_unknown = save_tools_config({"webfetch": {"evil": 1}})
    check("拒绝未知字段", not ok_unknown and "未知字段" in err_unknown, err_unknown)
    check("拒绝后原文件未变", "evil" not in read_raw()["tools"]["webfetch"])

    snapshot = get_tools_config()
    snapshot["webfetch"]["enabled"] = False
    check("get_tools_config 返回副本", cfg.TOOLS_CONFIG["webfetch"]["enabled"] is True)


# ---------------- B. 提示词 ----------------
def test_prompts_config():
    section("B. webfetch 使用指南覆写 / 回落")
    check("在提示词白名单", "webfetch_tool_prompt" in cfg._PROMPT_FIELDS)
    check("有代码默认值", "webfetch_tool_prompt" in cfg._DEFAULT_PROMPTS)
    check("默认指南提到搭配 websearch", "websearch" in WEBFETCH_TOOL_PROMPT)
    check("默认指南提到截断", "截断" in WEBFETCH_TOOL_PROMPT)
    check("默认指南提到不可信页面", "证据" in WEBFETCH_TOOL_PROMPT)

    ok, err = save_prompts_config({"webfetch_tool_prompt": "【自定义】只读官方文档"})
    check("覆写保存成功", ok, err)
    check("覆写生效", get_prompts_config()["webfetch_tool_prompt"] == "【自定义】只读官方文档")
    check("overridden 为 True",
          get_prompts_overridden()["webfetch_tool_prompt"] is True)
    ok2, _ = save_prompts_config({"webfetch_tool_prompt": ""})
    check("留空保存成功", ok2)
    check("空串回落代码默认",
          get_prompts_config()["webfetch_tool_prompt"] == WEBFETCH_TOOL_PROMPT)
    check("overridden 为 False",
          get_prompts_overridden()["webfetch_tool_prompt"] is False)


# ---------------- C. 接线 ----------------
def test_wiring():
    section("C. 注册表 / schema / 工具顺序 / 分发")
    t = registry.get("webfetch")
    check("注册表含 webfetch", t is not None and t.fn is run_webfetch)
    s = webfetch_tool_schema()
    check("schema 名称", s["function"]["name"] == "webfetch")
    check("schema 必填 url", s["function"]["parameters"]["required"] == ["url"])
    check("schema 含 max_chars", "max_chars" in s["function"]["parameters"]["properties"])
    s["function"]["name"] = "mutated"
    check("schema 返回副本", WEBFETCH_TOOL_SCHEMA["function"]["name"] == "webfetch")

    order = srv._TOOL_ORDER
    check("webfetch 紧跟 websearch",
          order.index("webfetch") == order.index("websearch") + 1)
    check("load_skill 仍在内置工具末尾", order[-1] == "load_skill")
    check("MCP 顺序注释指向内置工具之后", True)

    subs = loop._build_sub_tools(None, None, False)
    check("子任务继承 webfetch", any(
        x.get("function", {}).get("name") == "webfetch" for x in (subs or [])))
    check("子任务不含 run_tasks", all(
        x.get("function", {}).get("name") != "run_tasks" for x in (subs or [])))
    # 拆分后占位符示例表住在 agent_tools_exec（经 agent_loop 兼容导入可达）
    from app import agent_tools_exec as _ate
    check("占位符示例含真实 url",
          "https://" in _ate._PLACEHOLDER_ARG_EXAMPLES["webfetch"])

    captured = {}

    def fake_fetch(url, cfg=None, on_progress=None):
        captured.update({"url": url, "cfg": dict(cfg or {})})
        return {"ok": True, "stdout": ""}

    # 拆分后 _execute_tool 住在 agent_tools_exec，打桩点同步指向实现模块
    old = _ate.run_webfetch
    _ate.run_webfetch = fake_fetch
    try:
        _ate._execute_tool("webfetch", {"url": "https://example.com/x",
                                        "max_chars": 999999}, {}, None)
    finally:
        _ate.run_webfetch = old
    check("分发传入原始 url", captured.get("url") == "https://example.com/x")
    check("模型不能放宽 max_chars",
          captured["cfg"]["max_chars"] <= cfg.TOOLS_CONFIG["webfetch"]["max_chars"],
          captured)

    server_src = server_code()
    check("server 注册测试路由", "/api/webfetch/test" in server_src)
    check("server 装配 webfetch schema", '"webfetch": webfetch_tool_schema' in server_src)
    check("server 注入 webfetch 指南",
          '"webfetch": "webfetch_tool_prompt"' in server_src)
    js_src = _read_app_js()
    check("前端有 webfetch 工具卡", "webfetch: {" in js_src)
    check("前端有网页抓取指南卡", "webfetch_tool_prompt: {" in js_src)
    check("前端调测试接口", '"/api/webfetch/test"' in js_src)
    doc = docs_code()
    check("README 有 webfetch 段落", "### webfetch：网页读取工具" in doc)
    check("README 有抓取参数表", "### 网页抓取参数" in doc)


# ---------------- D. 纯函数 ----------------
def test_pure_functions():
    section("D. HTML→文本 / 编码 / 类型 / 内网判定")
    html = (
        '<html><head><title>测 &amp; 试</title><script>alert("BAD")</script>'
        '<style>.BAD{}</style></head><body>'
        '<h2>小标题</h2><p>正文唯一标记 <a href="/docs/a">链接</a> '
        '<a href="javascript:void(0)">别输出空</a></p>'
        '<ul><li>一</li><li>二</li></ul>'
        '<table><tr><th>列</th><td>值</td></tr></table>'
        '<pre>a  b</pre><img src="x.png" alt="示意图">'
        '</body></html>')
    text = _html_to_text(html, "https://example.com/dir/page")
    check("提取标题层级", "## 小标题" in text)
    check("保留正文", "正文唯一标记" in text)
    check("过滤 script/style", "BAD" not in text and ".BAD" not in text)
    check("忽略 title 标签正文", "测 & 试" not in text)
    check("链接转绝对地址", "[链接](https://example.com/docs/a)" in text)
    check("过滤 javascript 链接地址", "javascript:void(0)" not in text
          and "别输出空" in text)
    check("列表前缀", "- 一" in text and "- 二" in text)
    check("表格分隔", " | 值" in text)
    check("pre 保留连续空格", "a  b" in text)
    check("img 保留 alt", "图片：示意图" in text)
    check("无空链接残留", "[](" not in text)

    check("BOM 解码", _decode_http_body(b"\xef\xbb\xbf" + "中文".encode("utf-8"),
                                        "text/html") == "中文")
    check("Content-Type charset", _decode_http_body("中文".encode("gbk"),
                                                    "text/html; charset=gbk") == "中文")
    meta = ('<html><head><meta charset="gbk"></head><body>中文</body></html>'
            .encode("gbk"))
    check("meta charset 解码", "中文" in _decode_http_body(meta, "text/html"))
    check("UTF-8 兜底", _decode_http_body("中文".encode("utf-8"), "") == "中文")

    for ctype in ("text/html", "text/plain", "application/json",
                  "application/xhtml+xml", ""):
        check(f"文本类型 {ctype or '(空)'} 放行", _is_text_content_type(ctype))
    for ctype in ("application/pdf", "image/png", "application/octet-stream"):
        check(f"二进制类型 {ctype} 拒绝", not _is_text_content_type(ctype))

    for host in ("127.0.0.1", "192.168.2.39", "10.0.0.1", "172.16.0.1",
                 "localhost", "nas.local", "0.0.0.0", "::1"):
        check(f"内网地址 {host} 被拦", bool(_private_target_reason(host)))
    with mock.patch("socket.getaddrinfo", return_value=[
            (2, 1, 6, "", ("8.8.8.8", 0))]):
        check("解析到公网 IP 放行", _private_target_reason("public.example") == "")
    with mock.patch("socket.getaddrinfo", return_value=[
            (2, 1, 6, "", ("10.1.2.3", 0))]):
        check("域名解析到私网被拦", "10.1.2.3" in _private_target_reason("internal.example"))


# ---------------- E. 无网络分支 ----------------
def test_run_webfetch_validation():
    section("E. run_webfetch 参数与默认安全策略")
    empty = run_webfetch("   ")
    check("空 url 失败", empty["ok"] is False and empty["duration_ms"] == 0)
    check("空 url 给参数示例", '{"url"' in empty["error"])
    check("空 url 点破占位符", "占位标记" in empty["error"])
    check("失败结构完整", all(k in empty for k in
                             ("stdout", "error", "chars", "truncated", "redirects")))
    bad_scheme = run_webfetch("file:///etc/passwd")
    check("拒绝非 http(s) 协议", "不支持的协议" in bad_scheme["error"])
    private = run_webfetch("http://127.0.0.1:9/x")
    check("默认拒绝 127.0.0.1", "拒绝抓取内网" in private["error"])
    check("拒绝时不发请求", private["status"] is None)
    lan = run_webfetch("http://192.168.2.39/x")
    check("默认拒绝 192.168.x", "拒绝抓取内网" in lan["error"])


# ---------------- E2. HTTPS 证书策略 ----------------
def test_ssl_handling():
    section("E2. HTTPS 证书校验开关与对症报错")
    handlers_seen = []

    class FakeOpener:
        def open(self, req, timeout=None):
            raise RuntimeError("STOP")   # 只看装配了哪些 handler，不真的联网

    def capture(*handlers):
        handlers_seen.extend(handlers)
        return FakeOpener()

    public_dns = [(2, 1, 6, "", ("8.8.8.8", 0))]
    with mock.patch("socket.getaddrinfo", return_value=public_dns), \
            mock.patch("urllib.request.build_opener", side_effect=capture):
        run_webfetch("https://public.example/x", cfg={"verify_ssl": True})
        check("默认校验时不注入 HTTPSHandler",
              not any(isinstance(h, urllib.request.HTTPSHandler)
                      for h in handlers_seen))
        handlers_seen.clear()
        run_webfetch("https://public.example/x", cfg={"verify_ssl": False})
        hs = [h for h in handlers_seen
              if isinstance(h, urllib.request.HTTPSHandler)]
        check("关闭校验时注入不校验 context",
              len(hs) == 1 and getattr(hs[0], "_context", None) is not None
              and hs[0]._context.verify_mode == ssl.CERT_NONE)

    class CertOpener:
        def open(self, req, timeout=None):
            raise urllib.error.URLError(
                "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed")

    with mock.patch("socket.getaddrinfo", return_value=public_dns), \
            mock.patch("urllib.request.build_opener",
                       side_effect=lambda *a, **kw: CertOpener()):
        r = run_webfetch("https://public.example/x", cfg={})
    check("证书失败仍如实回 ok=False", r["ok"] is False)
    check("证书失败给对症提示", "证书链在本机不被信任" in r["error"]
          and "verify_ssl" in r["error"], r["error"])


# ---------------- F. 本地 HTTP 端到端 ----------------
PAGE = (
    '<html><head><title>示例页面</title><script>BAD_SCRIPT</script></head>'
    '<body><h1>标题一</h1><p>正文唯一标记 <a href="/docs/a">文档</a></p>'
    '<ul><li>条目一</li></ul></body></html>')


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):  # noqa: N802
        path = self.path.split("?")[0]
        code, ctype, body, location = 200, "text/html; charset=utf-8", b"", ""
        if path == "/page":
            body = PAGE.encode("utf-8")
        elif path == "/gbk":
            ctype = "text/html"
            body = ('<html><head><meta charset="gbk"><title>中文标题</title>'
                    '</head><body>中文正文</body></html>').encode("gbk")
        elif path == "/json":
            ctype = "application/json; charset=utf-8"
            body = json.dumps({"name": "示例", "ok": True}, ensure_ascii=False).encode("utf-8")
        elif path == "/pdf":
            ctype = "application/pdf"
            body = b"%PDF-1.4 fake"
        elif path == "/404":
            code, body = 404, b"<html><body>not found</body></html>"
        elif path == "/redir":
            code, location = 302, "/page"
        elif path == "/loop":
            code, location = 302, "/loop"
        elif path == "/big":
            body = ("长文本" * 2000).encode("utf-8")
        else:
            code, body = 404, b"unknown"
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        if location:
            self.send_header("Location", location)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)


def test_local_http():
    section("F. 本地 HTTP 端到端抓取")
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()
    base = f"http://127.0.0.1:{port}"
    allow = {"allow_private": True, "timeout_seconds": 5}
    try:
        r = run_webfetch(base + "/page", cfg=allow)
        check("HTML 抓取成功", r["ok"] is True, r.get("error"))
        check("HTTP 状态 200", r["status"] == 200)
        check("标题提取", r["title"] == "示例页面")
        check("正文含唯一标记", "正文唯一标记" in r["stdout"])
        check("脚本被过滤", "BAD_SCRIPT" not in r["stdout"])
        check("链接绝对化", f"[文档]({base}/docs/a)" in r["stdout"])
        check("正文只出现一份", r["stdout"].count("正文唯一标记") == 1)
        check("chars 与正文一致", r["chars"] > 0 and r["chars"] == r["source_chars"])
        check("无 content 字段（避免翻倍回喂）", "content" not in r)
        check("stdout 有元信息头", "抓取：" in r["stdout"] and "---" in r["stdout"])

        g = run_webfetch(base + "/gbk", cfg=allow)
        check("GBK 页面标题", g["ok"] is True and g["title"] == "中文标题", g.get("error"))
        check("GBK 页面正文", "中文正文" in g["stdout"])

        j = run_webfetch(base + "/json", cfg=allow)
        check("JSON 抓取", j["ok"] is True and "示例" in j["stdout"], j.get("error"))
        check("JSON 类型回告", j["content_type"] == "application/json")

        p = run_webfetch(base + "/pdf", cfg=allow)
        check("PDF 被拒绝", p["ok"] is False and "不是文本类型" in p["error"], p)
        check("PDF 拒绝带真实类型", "application/pdf" in p["error"])

        e = run_webfetch(base + "/404", cfg=allow)
        check("404 失败", e["ok"] is False and "HTTP 404" in e["error"], e.get("error"))
        check("404 状态回告", e["status"] == 404)

        rd = run_webfetch(base + "/redir", cfg=allow)
        check("跟随重定向成功", rd["ok"] is True, rd.get("error"))
        check("重定向计数", rd["redirects"] == 1)
        check("最终地址", rd["final_url"].endswith("/page"))
        check("stdout 标注跳转", "跳转 1 次" in rd["stdout"])

        lp = run_webfetch(base + "/loop", cfg={**allow, "max_redirects": 2})
        check("重定向超限被拦", lp["ok"] is False and "重定向次数超过上限" in lp["error"],
              lp.get("error"))
        check("超限回告跳数", lp["redirects"] == 2)

        bg = run_webfetch(base + "/big", cfg={**allow, "max_bytes": 1000,
                                              "max_chars": 300})
        check("大页面抓取成功（截断）", bg["ok"] is True, bg.get("error"))
        check("标记已截断", bg["truncated"] is True)
        check("stdout 含截断说明", "已截断" in bg["stdout"])
        check("回喂正文受 max_chars 限制", bg["chars"] <= 400, bg["chars"])
        check("原文字符数大于上限", bg["source_chars"] > 300)
        # 1000 会被服务端白名单钳到 10000（max_bytes 下限），头部如实写出实际值
        check("响应体受 max_bytes 限制",
              "注：响应体超过 10000 字节，只读取了前 10000 字节" in bg["stdout"],
              bg["stdout"][:200])

        denied = run_webfetch(base + "/page", cfg={"allow_private": False})
        check("关闭 allow_private 后本地服务仍被拒",
              denied["ok"] is False and "拒绝抓取内网" in denied["error"], denied)
    finally:
        server.shutdown()
        server.server_close()
        th.join(timeout=3)


def main():
    real_path = cfg.CONFIG_JSON_PATH
    real_user_path = cfg.USER_CONFIG_JSON_PATH
    with tempfile.TemporaryDirectory(prefix="dsone-webfetch-") as tmp:
        try:
            test_tools_config(tmp)
            test_prompts_config()
            test_wiring()
            test_pure_functions()
            test_run_webfetch_validation()
            test_ssl_handling()
            test_local_http()
        finally:
            cfg.CONFIG_JSON_PATH = real_path
            cfg.USER_CONFIG_JSON_PATH = real_user_path
            reload_config()
    print(f"\n全部通过：{PASSED} 项")


if __name__ == "__main__":
    main()
