"""MCP 功能自测：假 MCP 服务器（stdio / http / sse）+ 配置校验 + Agent 分发。

不依赖真实模型、不依赖 4466 服务；会临时把 config.json 指向临时目录做写入测试，
结束后**恢复真实配置路径并 reload_config()**，不改动项目真实 config.json。

运行：
    D:/soft/miniconda/envs/myenv/python.exe scripts/test_mcp.py
"""
from __future__ import annotations
from server_sources import server_code, server_ast  # noqa: E402

import copy
import json
import os
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# 本机 127.0.0.1 必须绕开代理
for _k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy",
           "ALL_PROXY", "all_proxy"):
    os.environ.pop(_k, None)

from app import config as cfg  # noqa: E402
from app import mcp as m  # noqa: E402

PASS = 0
FAIL = []


def check(cond, label):
    global PASS
    if cond:
        PASS += 1
        print(f"  ✓ {label}")
    else:
        FAIL.append(label)
        print(f"  ✗ {label}")


def section(title):
    print(f"\n== {title} ==")


# ---------------- 假 MCP server：stdio ----------------
FAKE_STDIO = r'''
import sys, json
TOOLS = [
 {"name":"echo","description":"Echo text back","inputSchema":{"type":"object","properties":{"text":{"type":"string"}},"required":["text"]}},
 {"name":"add","description":"Add two numbers","inputSchema":{"type":"object","properties":{"a":{"type":"integer"},"b":{"type":"integer"}}}},
 {"name":"zz_last","description":"Last tool","inputSchema":{"type":"object","properties":{}}},
 {"name":"fail","description":"Always fail","inputSchema":{"type":"object","properties":{}}},
]
for line in sys.stdin:
    try: req = json.loads(line)
    except Exception: continue
    mid = req.get("id")
    if mid is None: continue          # notifications/* 不回
    method = req.get("method") or ""
    if method == "initialize":
        result = {"protocolVersion":"2024-11-05","capabilities":{"tools":{}},
                  "serverInfo":{"name":"fake-stdio","version":"1.0"}}
    elif method == "tools/list":
        cur = (req.get("params") or {}).get("cursor")
        result = {"tools":TOOLS[2:]} if cur else {"tools":TOOLS[:2],"nextCursor":"p2"}
    elif method == "tools/call":
        p = req.get("params") or {}
        name = p.get("name") or ""
        a = p.get("arguments") or {}
        if name == "echo": text, bad = "ECHO:" + str(a.get("text","")), False
        elif name == "add": text, bad = "SUM:" + str(int(a.get("a",0))+int(a.get("b",0))), False
        elif name == "zz_last": text, bad = "LAST", False
        elif name == "fail": text, bad = "FAILED", True
        else: text, bad = "UNKNOWN:" + name, True
        result = {"content":[{"type":"text","text":text}],
                  "structuredContent":{"tool":name},"isError":bad}
    else:
        result = {"error":{"code":-32601,"message":"method not found"}}
    sys.stdout.write(json.dumps({"jsonrpc":"2.0","id":mid,"result":result})+"\n")
    sys.stdout.flush()
'''


def stdio_server(name="fake", extra_args=None, enabled=True):
    return {"name": name, "transport": "stdio", "enabled": enabled,
            "command": sys.executable, "args": ["-c", FAKE_STDIO] + list(extra_args or []),
            "env": {}, "cwd": ""}


# ---------------- 假 MCP server：Streamable HTTP ----------------
HTTP_TOOLS = [{"name": "http_ping", "description": "HTTP ping",
               "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}}}]


def http_result(req):
    method = req.get("method")
    if method == "initialize":
        return {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}}}
    if method == "tools/list":
        return {"tools": HTTP_TOOLS}
    if method == "tools/call":
        return {"content": [{"type": "text",
                             "text": "HTTP:" + str((req.get("params") or {})
                                                   .get("arguments", {}).get("text", ""))}]}
    return {"error": {"code": -32601, "message": "method not found"}}


class _HttpHandler(BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        req = json.loads(raw or b"{}")
        self.server.last_headers = dict(self.headers)
        body = json.dumps({"jsonrpc": "2.0", "id": req.get("id"),
                           "result": http_result(req)}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Mcp-Session-Id", "sess-42")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):  # noqa: D401
        pass


# ---------------- 假 MCP server：旧版 SSE ----------------
SSE_TOOLS = [{"name": "sse_ping", "description": "SSE ping",
              "inputSchema": {"type": "object", "properties": {}}}]


def sse_result(req):
    method = req.get("method")
    if method == "initialize":
        return {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}}}
    if method == "tools/list":
        return {"tools": SSE_TOOLS}
    if method == "tools/call":
        return {"content": [{"type": "text", "text": "SSE:PONG"}]}
    return {"error": {"code": -32601, "message": "method not found"}}


class _SseHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):  # noqa: N802
        if not self.path.startswith("/sse"):
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.server.sse_wfile = self.wfile
        self.wfile.write(b"event: endpoint\ndata: /messages?sid=1\n\n")
        self.wfile.flush()
        self.server.sse_ready.set()
        self.server.sse_stop.wait(30)

    def do_POST(self):  # noqa: N802
        if not self.path.startswith("/messages"):
            self.send_error(404)
            return
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        req = json.loads(raw or b"{}")
        if req.get("id") is not None:
            payload = json.dumps({"jsonrpc": "2.0", "id": req["id"],
                                 "result": sse_result(req)})
            with self.server.sse_lock:
                self.server.sse_wfile.write(
                    ("event: message\ndata: " + payload + "\n\n").encode("utf-8"))
                self.server.sse_wfile.flush()
        self.send_response(202)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):  # noqa: D401
        pass


def _start_httpd(handler_cls):
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    httpd.daemon_threads = True
    if handler_cls is _SseHandler:
        httpd.sse_lock = threading.Lock()
        httpd.sse_ready = threading.Event()
        httpd.sse_stop = threading.Event()
    httpd.last_headers = {}
    th = threading.Thread(target=httpd.serve_forever, daemon=True)
    th.start()
    return httpd, f"http://127.0.0.1:{httpd.server_port}"


def use_config(servers, enabled=True, **kw):
    """原地替换全局 MCP_CONFIG（保持 config.py / mcp.py 的引用有效）。"""
    m.close_all()
    cfg.MCP_CONFIG.clear()
    cfg.MCP_CONFIG.update({"enabled": enabled, "timeout_seconds": 15,
                           "max_result_chars": 20000, "servers": copy.deepcopy(servers)})
    cfg.MCP_CONFIG.update(kw)
    m.close_all()   # 清掉指纹，强制重新发现


REAL_MCP = copy.deepcopy(cfg.MCP_CONFIG)
REAL_CONFIG_PATH = cfg.CONFIG_JSON_PATH
REAL_USER_CONFIG_PATH = cfg.USER_CONFIG_JSON_PATH


def main():
    http_srv, http_url = _start_httpd(_HttpHandler)
    sse_srv, sse_url = _start_httpd(_SseHandler)
    http_cfg = {"name": "httptest", "transport": "http", "enabled": True,
                "url": http_url + "/mcp", "headers": {"X-Test": "1"}}
    sse_cfg = {"name": "ssetest", "transport": "sse", "enabled": True,
               "url": sse_url + "/sse", "headers": {}}
    try:
        # ---------- 1. 默认配置 / 提示词 ----------
        section("默认配置与提示词")
        # 与真实 config.json 解耦：这里检查的是代码默认值，用户机器上 MCP 可能已启用。
        check(cfg._DEFAULT_MCP.get("enabled") is False, "MCP 默认关闭")
        check(cfg._DEFAULT_MCP.get("servers") == [], "默认服务器列表为空")
        check(cfg._DEFAULT_MCP.get("context_mode") == "auto",
              "默认 auto：工具少全挂，工具多按需发现")
        check("mcp_tool_prompt" not in cfg.get_prompts_config(), "停用的 MCP 指南已删除")
        check("mcp_tool_prompt" not in cfg._PROMPT_FIELDS, "停用指南不再允许写入")
        use_config([], enabled=False)
        check(m.get_schemas() == [] and m.status() == [],
              "关闭时不产生 schema / 不建立连接")
        check(m.is_mcp_tool("mcp__a__b") and not m.is_mcp_tool("run_bash"),
              "is_mcp_tool 前缀判定")

        # ---------- 2. 命名规则 ----------
        section("工具命名与顺序稳定性")
        used: set[str] = set()
        n1 = m._manager._unique_name("my server!", "read/file", used)
        n2 = m._manager._unique_name("my server!", "read/file", used)
        check(n1.startswith("mcp__") and "_" in n1 and "/" not in n1,
              f"非法字符被规整：{n1}")
        check(n1 != n2 and n2.endswith("_2"), f"重名自动加后缀：{n1} / {n2}")
        check(len(m._manager._unique_name("x" * 100, "y" * 100, used)) <= 64,
              "工具名长度截到 64")

        # ---------- 3. stdio：握手 / 分页 / 排序 / 调用 ----------
        section("stdio 传输：握手、分页发现、工具调用")
        use_config([stdio_server()])
        schemas = m.get_schemas()
        names = [s["function"]["name"] for s in schemas]
        check(names == ["mcp__fake__add", "mcp__fake__echo",
                        "mcp__fake__fail", "mcp__fake__zz_last"],
              f"分页合并 + 按工具名稳定排序：{names}")
        check(m.get_schemas() == schemas, "重复取 schema 完全一致（顺序稳定）")
        check(m.tool_names() == names, "tool_names 与 schema 一致")
        st = m.status()
        check(st[0]["connected"] and st[0]["tool_count"] == 4 and not st[0]["error"],
              "status 显示已连接 / 4 个工具 / 无错误")
        check(schemas[0]["function"]["parameters"]["type"] == "object",
              "MCP inputSchema 转成 OpenAI parameters")
        check("[MCP · fake]" in schemas[0]["function"]["description"],
              "description 带服务器标识")

        r = m.call_tool("mcp__fake__echo", {"text": "hello"})
        check(r["ok"] and "ECHO:hello" in r["stdout"], "tools/call echo 结果归一化")
        check(r.get("env", "").startswith("mcp:") and "duration_ms" in r,
              "结果带 env / duration_ms")
        r2 = m.call_tool("mcp__fake__add", {"a": 2, "b": 5})
        check(r2["ok"] and "SUM:7" in r2["stdout"], "tools/call 参数透传")
        r3 = m.call_tool("mcp__fake__fail", {})
        check(r3["ok"] is False and "FAILED" in r3["stdout"], "isError 映射为 ok=False")
        bad = m.call_tool("mcp__ghost__x", {})
        check(bad["ok"] is False and "未知" in bad["error"], "未知 MCP 工具给出明确错误")

        section("并发调用（同一连接串行化，不同结果不错配）")
        with ThreadPoolExecutor(max_workers=8) as ex:
            rs = list(ex.map(lambda i: m.call_tool("mcp__fake__echo", {"text": str(i)}),
                             range(8)))
        check(len(rs) == 8 and all(x["ok"] for x in rs), "8 次并发调用全部成功")
        check({x["stdout"] for x in rs} == {f"ECHO:{i}" for i in range(8)},
              "响应与请求一一对应，无串台")

        section("Agent 循环分发（_execute_tool）")
        from app.agent_loop import _execute_tool, _build_sub_tools
        er = _execute_tool("mcp__fake__echo", {"text": "agent"}, None, None)
        check(er["ok"] and "ECHO:agent" in er["stdout"], "_execute_tool 命中 MCP 分支")
        subs = _build_sub_tools({"enabled": True})
        sub_names = [s["function"]["name"] for s in (subs or [])]
        check(any(n.startswith("mcp__") for n in sub_names), "子任务继承 MCP 工具")
        check("run_tasks" not in sub_names, "子任务不含 run_tasks（防递归）")
        builtin = [s["function"]["name"] for s in (subs or [])
                   if not s["function"]["name"].startswith("mcp__")]
        # 子任务继承的内置工具按固定顺序挂载（顺序属于 compute_identity），
        # 不继承 run_tasks。校验已知工具的**相对顺序**而非全等：以后新增内置
        # 工具只要不插队、不递归就不会让整条断言失效（2026-11-21 新增
        # search_history 时旧断言写死 5 个工具，导致 111/1）。
        _SUB_ORDER = ["run_bash", "run_code", "websearch", "webfetch",
                      "search_history", "load_skill"]
        known_pos = [builtin.index(n) for n in _SUB_ORDER if n in builtin]
        check(len(known_pos) >= 5 and known_pos == sorted(known_pos)
              and "run_tasks" not in builtin,
              "内置工具相对顺序不受影响（含 search_history，不含 run_tasks）")
        check("search_history" in builtin, "子任务继承新增的 search_history")

        # ---------- 4. 三传输 + 多服务器顺序 ----------
        section("三种传输 + 多服务器稳定排序")
        use_config([stdio_server("aaa"), http_cfg, sse_cfg])
        all_names = m.tool_names()
        check(any(n == "mcp__aaa__echo" for n in all_names), "stdio 服务器工具已发现")
        check(any(n == "mcp__httptest__http_ping" for n in all_names),
              "Streamable HTTP 工具已发现")
        check(any(n == "mcp__ssetest__sse_ping" for n in all_names),
              "旧版 SSE 工具已发现")
        check(all_names == sorted(all_names), "跨服务器 + 服务器内均为稳定字典序")
        hr = m.call_tool("mcp__httptest__http_ping", {"text": "hi"})
        check(hr["ok"] and "HTTP:hi" in hr["stdout"], "HTTP tools/call 正常")
        check(http_srv.last_headers.get("Mcp-Session-Id") == "sess-42",
              "第二次请求带回 Mcp-Session-Id")
        sr = m.call_tool("mcp__ssetest__sse_ping", {})
        check(sr["ok"] and "SSE:PONG" in sr["stdout"], "旧版 SSE tools/call 正常")
        check(sse_srv.sse_ready.is_set(), "SSE endpoint 事件已收到")

        # ---------- 5. 失败隔离 / 命名冲突 ----------
        section("单台失败隔离 + 跨服务器重名")
        broken = stdio_server("broken")
        broken["command"] = "__dsone_no_such_command__"
        use_config([stdio_server("s1"), broken, stdio_server("s2")])
        names = m.tool_names()
        check(any(n.startswith("mcp__s1__") for n in names)
              and any(n.startswith("mcp__s2__") for n in names),
              "坏服务器不影响其它两台")
        st = {x["name"]: x for x in m.status()}
        check(bool(st["broken"]["error"]) and not st["broken"]["connected"],
              "坏服务器在 status 里记录错误")
        check("mcp__s1__echo" in names and "mcp__s2__echo" in names,
              "同名工具按服务器前缀区分，无覆盖")

        section("结果截断 / 关闭连接")
        use_config([stdio_server()], max_result_chars=8)
        cut = m.call_tool("mcp__fake__echo", {"text": "0123456789" * 5})
        check("截断" in cut["stdout"] and len(cut["stdout"]) < 30,
              "超长结果按 max_result_chars 截断")
        m.close_all()
        check(m.status() == [] or all(not x["connected"] for x in m.status()),
              "close_all 后连接全部释放")
        check(m.cached_tool_names() == [], "cached_tool_names 清空")

        # ---------- 6. test_server ----------
        section("单台测试接口")
        t = m.test_server(stdio_server("t1"))
        check(t["ok"] and len(t["tools"]) == 4, "test_server 成功返回工具清单")
        t2 = m.test_server({"name": "x", "transport": "stdio", "command": ""})
        check(not t2["ok"] and "command" in t2["error"], "test_server 失败返回原因")
        t3 = m.test_server({"type": "sse", "url": sse_url + "/sse"})
        check(t3["ok"] and "sse_ping" in (t3.get("tools") or []),
              "市面 JSON 格式（type/url）也可直接测试")

        # ---------- 7. 配置写入校验（临时 config.json） ----------
        section("config.json 写入 / 白名单校验 / 热重载")
        tmpdir = tempfile.mkdtemp(prefix="dsone-mcp-test-")
        cfg.CONFIG_JSON_PATH = os.path.join(tmpdir, "config.json")
        # save_* 恒写用户级路径；两层指向同一临时文件，读写闭环且不碰 ~/.dsone
        cfg.USER_CONFIG_JSON_PATH = cfg.CONFIG_JSON_PATH
        ok, err = cfg.save_mcp_config({
            "enabled": True, "timeout_seconds": 999, "max_result_chars": 50,
            "servers": [stdio_server("saved")]})
        check(ok, f"合法配置保存成功（{err}）")
        saved = cfg.get_mcp_config()
        check(saved["timeout_seconds"] == 300 and saved["max_result_chars"] == 100,
              "数值范围被钳制")
        check(saved["servers"][0]["name"] == "saved", "服务器配置写回")
        raw = json.load(open(cfg.CONFIG_JSON_PATH, encoding="utf-8"))
        check("mcp" in raw and raw["mcp"]["mcpServers"]["saved"]["type"] == "stdio",
              "原子写入 config.json 顶层 mcp 段（mcpServers 格式）")

        bad_cases = [
            ({"servers": [{"name": "bad name", "transport": "stdio", "command": "x"}]}, "name"),
            ({"servers": [{"name": "a", "transport": "ftp", "url": "http://x"}]}, "transport"),
            ({"servers": [{"name": "a", "transport": "stdio", "command": "x", "evil": 1}]}, "未知字段"),
            ({"servers": [stdio_server("a"), stdio_server("a")]}, "重复"),
            ({"servers": [{"name": "a", "transport": "http", "url": "file:///etc/passwd"}]}, "http"),
            ({"enabled": "yes"}, "布尔"),
            ({"unknown_top": 1}, "未知 MCP 配置字段"),
        ]
        for payload, keyword in bad_cases:
            ok2, err2 = cfg.save_mcp_config(payload)
            check(not ok2 and keyword in err2, f"拒绝非法配置：{keyword}（{err2[:36]}）")
        check(cfg.get_mcp_config()["servers"][0]["name"] == "saved",
              "所有非法写入都未破坏原配置")

        # ---------- 8. 市面通用 mcpServers JSON ----------
        section("标准 mcpServers JSON：粘贴 / 推断 / 导出 / 落盘")
        from app import mcp_config as mc
        market = json.dumps({
            "mcpServers": {
                "filesystem": {"command": "npx", "args": ["-y", "pkg", "D:/work"],
                               "env": {"TOKEN": "x"}, "cwd": "/tmp",
                               "alwaysAllow": ["read"], "tools": {"x": 1}},
                "amap": {"type": "sse", "url": "https://example.com/sse?key=1",
                         "headers": {"Authorization": "Bearer t"}, "disabled": True},
                "modern": {"type": "streamable_http", "url": "https://example.com/mcp"},
                "auto_sse": {"url": "https://example.com/api/sse"},
            }
        })
        servers, perr = mc.parse_mcp_json(market)
        check(perr == "", f"标准 JSON 解析无错误（{perr}）")
        by = {s["name"]: s for s in servers}
        check(len(servers) == 4, "解析出 4 台服务器")
        check(by["filesystem"]["transport"] == "stdio" and
              by["filesystem"]["command"] == "npx" and
              by["filesystem"]["env"] == {"TOKEN": "x"}, "stdio 字段映射")
        check("alwaysAllow" not in by["filesystem"] and "tools" not in by["filesystem"],
              "其它客户端私有字段被忽略，不报错")
        check(by["amap"]["transport"] == "sse" and by["amap"]["enabled"] is False,
              "type=sse + disabled 映射")
        check(by["modern"]["transport"] == "http", "streamable_http 别名 → http")
        check(by["auto_sse"]["transport"] == "sse", "url 以 /sse 结尾自动判 sse")
        exported = mc.to_mcp_json(servers)
        check(set(exported["mcpServers"]) ==
              {"filesystem", "amap", "modern", "auto_sse"}, "导出 mcpServers 对象键")
        check(exported["mcpServers"]["amap"].get("disabled") is True,
              "导出保留 disabled 语义")
        again, err2 = mc.parse_mcp_json(json.dumps(exported))
        check(err2 == "" and again == servers, "导出 → 再解析幂等")
        check(len(mc.parse_mcp_json({"one": {"command": "python"}})[0]) == 1,
              "裸 {name: {...}} 映射可解析")
        check(len(mc.parse_mcp_json({"servers": [{"name": "a", "command": "python"}]})[0]) == 1,
              "内部 servers 数组可解析")
        check(len(mc.parse_mcp_json({"command": "python"})[0]) == 1,
              "单台服务器对象可解析")
        check(bool(mc.parse_mcp_json("{oops")[1]), "坏 JSON 返回明确错误")
        check(mc.parse_mcp_json({"mcpServers": {"bad name": {"command": "x"}}})[0][0]["name"]
              == "bad_name", "服务器名自动规整")

        ok3, err3 = cfg.save_mcp_config({"enabled": True, "mcp_json": market})
        check(ok3, f"粘贴的 JSON 直接保存成功（{err3}）")
        raw2 = json.load(open(cfg.CONFIG_JSON_PATH, encoding="utf-8"))
        check("mcpServers" in raw2["mcp"] and "servers" not in raw2["mcp"],
              "config.json 落盘只用 mcpServers（不写内部数组）")
        check(len(raw2["mcp"]["mcpServers"]) == 4, "4 台服务器全部落盘")
        check(len(cfg.get_mcp_config()["servers"]) == 4,
              "reload_config 后自动还原内部 servers 列表")
        check(cfg.get_mcp_config()["mcpServers"] == raw2["mcp"]["mcpServers"],
              "内存导出与落盘内容一致")
        ok4, err4 = cfg.save_mcp_config({"mcp_json": "mcpServers: not json"})
        check(not ok4 and "JSON" in err4, "坏 JSON 保存被拒绝且不破坏原文件")
        ok5, err5 = cfg.save_mcp_config({
            "servers": [stdio_server("from_form")],
            "mcpServers": {"stale": {"command": "echo"}},
        })
        check(ok5, f"表单提交成功（{err5}）")
        check([s["name"] for s in cfg.get_mcp_config()["servers"]] == ["from_form"],
              "表单保存时以 servers 为准，不被回显的 mcpServers 覆盖")

        # ---------- 按需发现：MCP 工具再多，注入的 schema 也恒定为 1 个 ----------
        section("MCP 按需发现（上下文不随工具数增长）")
        real_get_schemas, real_call_tool = m.get_schemas, m.call_tool
        root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        calls: list = []

        def fake_schemas(n):
            return [{"type": "function", "function": {
                "name": f"mcp__srv__tool{i}",
                "description": f"[MCP · srv] 第 {i} 个外部工具，用于演示",
                "parameters": {"type": "object",
                               "properties": {"q": {"type": "string"}}},
            }} for i in range(n)]

        try:
            check(m.resolve_context_mode({"context_mode": "auto", "inline_limit": 6}, 12)
                  == ("auto", False, True), "auto：工具超阈值 → 按需发现")
            check(m.resolve_context_mode({"context_mode": "auto", "inline_limit": 6}, 3)
                  == ("auto", True, False), "auto：工具少 → 全量直挂")
            check(m.resolve_context_mode({"context_mode": "discover"}, 1)
                  == ("discover", False, True), "discover：永远只挂 1 个元工具")
            check(m.resolve_context_mode({"context_mode": "inline"}, 99)
                  == ("inline", True, False), "inline：旧行为可回退")
            check(m.resolve_context_mode({"context_mode": "nope"}, 12)[0] == "auto",
                  "非法模式回落 auto")
            check(m.resolve_context_mode({"context_mode": "auto", "inline_limit": "x"}, 12)
                  == ("auto", False, True), "非法阈值回落 6")
            check(m.resolve_context_mode({}, 0) == ("auto", True, False),
                  "无 MCP 工具时不挂任何 MCP schema")

            schema = m.discovery_tool_schema()
            fn = schema["function"]
            check(fn["name"] == "mcp_tools" and m.is_discovery_tool("mcp_tools"),
                  "元工具名固定且可识别")
            check(fn["parameters"]["required"] == ["action"], "只有 action 必填")
            check(set(fn["parameters"]["properties"]["action"]["enum"])
                  == {"list", "describe", "call"}, "三种动作")
            schema["function"]["name"] = "dirty"
            check(m.discovery_tool_schema()["function"]["name"] == "mcp_tools",
                  "schema 返回副本，改动不污染下一轮")

            m.get_schemas = lambda: fake_schemas(12)
            m.call_tool = lambda name, args: (
                calls.append((name, args)) or
                {"ok": True, "stdout": "FAKE", "content": "FAKE"})
            listing = m.describe_tools()
            check(listing["ok"] and listing["total"] == 12, "list 返回全部工具索引")
            check("parameters" not in json.dumps(listing["tools"]),
                  "list 不带参数 schema（省 token）")
            check(len(m.describe_tools("tool3")["tools"]) == 1,
                  "query 可按工具名过滤")
            check(m.describe_tools("xyz")["total"] == 0, "无匹配返回空清单")
            check(m.dispatch_discovery("list")["ok"], "dispatch list")
            desc = m.dispatch_discovery("describe", name="mcp__srv__tool2")
            check(desc["ok"] and "parameters" in desc["schema"],
                  "describe 返回单个工具完整 schema")
            check(not m.dispatch_discovery("describe", name="mcp__srv__nope")["ok"],
                  "describe 未知工具失败")
            check(not m.dispatch_discovery("describe", name="not_mcp")["ok"],
                  "describe 拒绝非 mcp__ 前缀")
            check(not m.dispatch_discovery("call")["ok"], "call 缺 name 失败")
            check(not m.dispatch_discovery("nope")["ok"], "未知 action 失败")
            got = m.dispatch_discovery("call", name="mcp__srv__tool5",
                                       arguments={"q": "hi"})
            check(got["ok"] and got["action"] == "call"
                  and calls == [("mcp__srv__tool5", {"q": "hi"})],
                  "call 透传到真实 MCP 工具")

            # 关键：工具数 12 → 50，注入体积不变
            size_small = len(json.dumps(m.discovery_tool_schema(), ensure_ascii=False))
            m.get_schemas = lambda: fake_schemas(50)
            big = m.describe_tools()
            size_big = len(json.dumps(m.discovery_tool_schema(), ensure_ascii=False))
            check(size_small == size_big, "工具数增长时注入的 schema 体积恒定")
            check(big["truncated"] and big["count"] == m.MAX_DISCOVERY_ROWS,
                  "list 结果按上限分页，不撑爆上下文")
            check(all("parameters" not in json.dumps(r) for r in big["tools"]),
                  "大清单同样不含参数 schema")

            # 配置写入：新字段可保存、可校验
            ok6, err6 = cfg.save_mcp_config({"context_mode": "discover", "inline_limit": 0})
            check(ok6, f"context_mode / inline_limit 可保存（{err6}）")
            raw3 = json.load(open(cfg.CONFIG_JSON_PATH, encoding="utf-8"))
            check(raw3["mcp"]["context_mode"] == "discover"
                  and raw3["mcp"]["inline_limit"] == 0, "新字段落盘")
            check(not cfg.save_mcp_config({"context_mode": "bogus"})[0],
                  "非法 context_mode 被拒绝")
            check(not cfg.save_mcp_config({"inline_limit": "abc"})[0],
                  "非法 inline_limit 被拒绝")

            src = server_code()
            check('prompts.get("mcp_tool_prompt")' not in src,
                  "server 不再把 MCP 指南注入 system")
            check("skills_mod.catalog_block(" not in src,
                  "server 不再把技能清单注入 system")
        finally:
            m.get_schemas, m.call_tool = real_get_schemas, real_call_tool

        from app.agent_loop import _execute_tool, _build_sub_tools
        # 用假的 get_schemas 验证分发与子任务继承，避免触发真实外部进程
        _orig = m.get_schemas
        try:
            m.get_schemas = lambda: fake_schemas(50)
            check(_execute_tool("mcp_tools", {"action": "list"}, None, None)["ok"],
                  "agent_loop 分发 mcp_tools 元工具")
            sub_d = _build_sub_tools({"enabled": False}, None, True)
            mcp_in_sub = [s["function"]["name"] for s in (sub_d or [])
                          if s["function"]["name"].startswith("mcp__")
                          or s["function"]["name"] == "mcp_tools"]
            check(mcp_in_sub == ["mcp_tools"], "子任务同样只挂 1 个元工具")
        finally:
            m.get_schemas = _orig

    finally:
        # 恢复真实配置，避免污染项目
        m.close_all()
        cfg.CONFIG_JSON_PATH = REAL_CONFIG_PATH
        cfg.USER_CONFIG_JSON_PATH = REAL_USER_CONFIG_PATH
        cfg.MCP_CONFIG.clear()
        cfg.MCP_CONFIG.update(REAL_MCP)
        cfg.reload_config()
        sse_srv.sse_stop.set()
        for srv in (http_srv, sse_srv):
            srv.shutdown()
            srv.server_close()

    print(f"\n{'=' * 46}")
    print(f"通过 {PASS} 项，失败 {len(FAIL)} 项")
    if FAIL:
        for f in FAIL:
            print("  FAILED:", f)
        sys.exit(1)
    print("MCP 全部断言通过 ✓")


if __name__ == "__main__":
    main()
