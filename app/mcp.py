"""MCP（Model Context Protocol）客户端 —— 把外部 MCP 服务器暴露的工具挂给 Agent。

设计约束（与 dsone 既有架构对齐）：
  * **零新增依赖**：只用标准库实现 JSON-RPC 2.0，不引入官方 mcp SDK / anyio；
  * 支持三种传输：stdio（本地进程）、http（Streamable HTTP，2025-03-26 起的标准）、
    sse（旧版 HTTP+SSE，很多国内 MCP 服务仍用）；
  * 长连接复用：stdio 子进程 / SSE 事件流在首次发现工具时建立，之后一直保持，
    直到配置变更或进程退出（避免每次 tools/call 都重新握手）；
  * 线程安全：agent_loop 会并发执行同轮多个工具调用。每个连接一把 IO 锁串行化
    请求（stdio 的 stdout 必须一问一答），不同服务器之间仍可并发；
  * **前缀缓存稳定性**：工具名固定为 ``mcp__<server>__<tool>``，schema 顺序 =
    config.json 的 servers 顺序 + 每个服务器内按工具名排序。顺序属于计算身份，
    绝不能用 set / 字典迭代顺序。

只由 app/config.py 的 reload_config() 通过 invalidate() 通知配置变化；本模块
不 import agent_loop / server，避免循环依赖。

对外主入口：
    get_schemas()             -> list[OpenAI function schema]（稳定顺序）
    tool_names()              -> list[str]
    is_mcp_tool(name)         -> bool
    call_tool(name, args)     -> dict（ok / stdout / error / duration_ms ...）
    status() / refresh() / test_server(cfg) / close_all()

按需发现（工具多时不再把全部 schema 注入上下文）：
    discovery_tool_schema()   -> 单个固定的 mcp_tools 元工具 schema
    dispatch_discovery(...)   -> list / describe / call 三种动作的执行入口
    is_discovery_tool(name)   -> bool
"""
from __future__ import annotations

import copy
import json
import os
import re
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from .config import MCP_CONFIG
from . import diag  # noqa: E402  诊断日志（吞异常留痕）

# MCP 工具名前缀。OpenAI function name 只允许 [A-Za-z0-9_-]，且部分后端限制 64 字符。
TOOL_PREFIX = "mcp__"
PROTOCOL_VERSION = "2024-11-05"   # 兼容性最广的一版，服务端可回报自己支持的版本
_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class MCPError(Exception):
    """连接 / 握手 / 调用阶段的错误（一律转成 dict 返回给模型，不抛到 SSE 外层）。"""


def _slug(text: str) -> str:
    """把服务器名 / 工具名规整成 function name 允许的字符。"""
    s = re.sub(r"[^A-Za-z0-9_-]+", "_", str(text or "").strip())
    return s.strip("_") or "tool"


def _tail(text: str, limit: int = 800) -> str:
    text = str(text or "")
    return text[-limit:] if len(text) > limit else text


def _as_str_dict(raw: Any) -> dict[str, str]:
    """env / headers 只允许字符串键值对，避免把任意对象写进子进程环境。"""
    if not isinstance(raw, dict):
        return {}
    return {str(k): str(v) for k, v in raw.items()
            if isinstance(k, (str, int)) and v is not None}


def _response_error(res: dict, stage: str) -> str | None:
    err = res.get("error") if isinstance(res, dict) else None
    if not err:
        return None
    if isinstance(err, dict):
        return f"{stage} 失败：{err.get('message') or err}（code={err.get('code')}）"
    return f"{stage} 失败：{err}"


# ===================== 传输层 =====================
class _BaseTransport:
    """传输接口：request(method, params, timeout, notify) -> dict（通知返回 {}）。"""

    kind = "base"

    def request(self, method: str, params: dict, timeout: float,
                notify: bool = False) -> dict:  # pragma: no cover - 抽象
        raise NotImplementedError

    def close(self) -> None:  # pragma: no cover - 抽象
        pass


class _StdioTransport(_BaseTransport):
    """stdio：子进程 stdin/stdout 上是**逐行 JSON**（MCP 不用 LSP 的 Content-Length）。

    后台读线程把响应按 id 放进 _pending，request 用 Condition 等待，天然支持超时，
    且不会因为某条请求超时而把后续响应错位（超时响应到达后仍能被正确丢弃）。
    """

    kind = "stdio"

    def __init__(self, server: dict):
        command = str(server.get("command") or "").strip()
        if not command:
            raise MCPError("stdio 服务器缺少 command")
        argv = [command] + [str(a) for a in (server.get("args") or [])]
        env = os.environ.copy()
        env.update(_as_str_dict(server.get("env")))
        # MCP stdio server 常用环境变量控制无缓冲输出，防止日志/缓冲导致握手卡住
        env.setdefault("PYTHONUNBUFFERED", "1")
        kw: dict[str, Any] = {
            "stdin": subprocess.PIPE, "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE, "env": env, "bufsize": 0,
        }
        cwd = str(server.get("cwd") or "").strip()
        if cwd:
            kw["cwd"] = cwd
        if os.name == "nt":
            kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        else:
            kw["start_new_session"] = True
        try:
            self.proc = subprocess.Popen(argv, **kw)
        except Exception as e:  # noqa: BLE001
            raise MCPError(f"启动 MCP 进程失败：{e}") from e

        self._cond = threading.Condition()
        self._io_lock = threading.RLock()
        self._pending: dict[int, dict] = {}
        self._next_id = 1
        self._stderr: list[str] = []
        self._closed = False
        threading.Thread(target=self._read_stdout, daemon=True,
                         name=f"mcp-stdio-out-{_slug(server.get('name'))}").start()
        threading.Thread(target=self._read_stderr, daemon=True,
                         name=f"mcp-stdio-err-{_slug(server.get('name'))}").start()

    def _emit(self, msg: dict) -> None:
        mid = msg.get("id")
        if mid is None:
            return
        with self._cond:
            self._pending[int(mid) if isinstance(mid, int) or str(mid).isdigit() else mid] = msg
            self._cond.notify_all()

    def _read_stdout(self) -> None:
        try:
            while True:
                line = self.proc.stdout.readline()
                if not line:
                    break
                try:
                    msg = json.loads(line.decode("utf-8", "replace"))
                except Exception:  # noqa: BLE001 - 日志行 / 半行，忽略
                    continue
                if isinstance(msg, dict):
                    self._emit(msg)
        except Exception as e:  # noqa: BLE001
            diag.warn_exc("mcp", "读取 stdio 子进程 stdout 线程异常退出", e)
        finally:
            # 进程退出：唤醒所有等待者，让它们立刻拿到明确错误而不是干等超时
            with self._cond:
                self._cond.notify_all()

    def _read_stderr(self) -> None:
        """必须持续排空 stderr，否则管道写满会把子进程卡死。"""
        try:
            while True:
                line = self.proc.stderr.readline()
                if not line:
                    break
                self._stderr.append(line.decode("utf-8", "replace").rstrip())
                if len(self._stderr) > 60:
                    del self._stderr[:30]
        except Exception as e:  # noqa: BLE001
            diag.warn_exc("mcp", "读取 stdio 子进程 stderr 线程异常退出", e)

    def stderr_text(self) -> str:
        return _tail("\n".join(self._stderr))

    def request(self, method: str, params: dict, timeout: float,
                notify: bool = False) -> dict:
        with self._io_lock:
            if self._closed or self.proc.poll() is not None:
                raise MCPError(f"MCP 进程已退出：{self.stderr_text()}")
            mid = self._next_id
            self._next_id += 1
            payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method,
                                       "params": params or {}}
            if not notify:
                payload["id"] = mid
            try:
                self.proc.stdin.write(
                    (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
                self.proc.stdin.flush()
            except Exception as e:  # noqa: BLE001
                raise MCPError(f"写入 MCP 进程失败：{e}；stderr：{self.stderr_text()}") from e
            if notify:
                return {}
            deadline = time.monotonic() + max(0.1, timeout)
            with self._cond:
                while mid not in self._pending:
                    remain = deadline - time.monotonic()
                    if remain <= 0:
                        raise MCPError(f"{method} 超时（{timeout:g}s）；stderr：{self.stderr_text()}")
                    if self.proc.poll() is not None:
                        raise MCPError(f"MCP 进程在 {method} 期间退出：{self.stderr_text()}")
                    self._cond.wait(min(remain, 0.2))
                return self._pending.pop(mid)

    def close(self) -> None:
        self._closed = True
        proc = getattr(self, "proc", None)
        if not proc:
            return
        try:
            if proc.poll() is None:
                if os.name == "nt":
                    # npx / uvx 会派生子进程，按树杀才不会留下孤儿 node
                    subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                                   stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, timeout=5)
                else:
                    try:
                        os.killpg(os.getpgid(proc.pid), 9)
                    except Exception:  # noqa: BLE001
                        proc.kill()
        except Exception:  # noqa: BLE001
            try:
                proc.kill()
            except Exception as e:  # noqa: BLE001
                diag.warn_exc("mcp", "关闭 stdio 子进程失败", e)
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            try:
                if stream:
                    stream.close()
            except Exception as e:  # noqa: BLE001
                diag.warn_exc("mcp", "关闭 stdio 管道失败", e)


class _HttpTransport(_BaseTransport):
    """Streamable HTTP：POST 一条 JSON-RPC，响应可能是 JSON，也可能是 SSE 流。"""

    kind = "http"

    def __init__(self, server: dict):
        self.url = str(server.get("url") or "").strip()
        if not self.url.startswith(("http://", "https://")):
            raise MCPError("http 服务器缺少合法 url（需 http:// 或 https://）")
        self.headers = _as_str_dict(server.get("headers"))
        self.session_id = ""
        self._next_id = 1

    def request(self, method: str, params: dict, timeout: float,
                notify: bool = False) -> dict:
        mid = self._next_id
        self._next_id += 1
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method,
                                   "params": params or {}}
        if not notify:
            payload["id"] = mid
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            **self.headers,
        }
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        req = urllib.request.Request(
            self.url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=max(1, timeout)) as resp:
                sid = resp.headers.get("Mcp-Session-Id")
                if sid:
                    self.session_id = sid
                ctype = (resp.headers.get("Content-Type") or "").lower()
                if "text/event-stream" in ctype:
                    return self._read_sse(resp, mid, notify, timeout)
                raw = resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read().decode("utf-8", "replace")[:400]
            except Exception:  # noqa: BLE001
                pass
            raise MCPError(f"{method} HTTP {e.code}：{_tail(body)}") from e
        except Exception as e:  # noqa: BLE001
            raise MCPError(f"{method} 请求失败：{e}") from e
        if notify or not raw.strip():
            return {}
        try:
            return json.loads(raw)
        except Exception as e:  # noqa: BLE001
            raise MCPError(f"{method} 响应不是 JSON：{_tail(raw)}") from e

    @staticmethod
    def _read_sse(resp, mid: int, notify: bool, timeout: float) -> dict:
        """从 SSE 响应里挑出与本次请求 id 匹配的 JSON-RPC 结果。"""
        if notify:
            return {}
        deadline = time.monotonic() + max(1, timeout)
        buf: list[str] = []
        while time.monotonic() < deadline:
            line = resp.readline()
            if not line:
                break
            text = line.decode("utf-8", "replace").rstrip("\r\n")
            if text.startswith(":"):
                continue
            if text.startswith("data:"):
                buf.append(text[5:].lstrip())
                continue
            if text == "" and buf:
                data = "\n".join(buf)
                buf = []
                try:
                    msg = json.loads(data)
                except Exception:  # noqa: BLE001
                    continue
                if isinstance(msg, dict) and msg.get("id") == mid:
                    return msg
        raise MCPError(f"HTTP SSE 中未收到 id={mid} 的 {timeout:g}s 内响应")

    def close(self) -> None:
        # Streamable HTTP 无状态长连接可关；会话由服务端按 Mcp-Session-Id 管理
        self.session_id = ""


class _SseTransport(_BaseTransport):
    """旧版 HTTP+SSE：GET /sse 拿 endpoint 事件并接收响应，POST 到 endpoint 发请求。"""

    kind = "sse"

    def __init__(self, server: dict, timeout: float):
        self.url = str(server.get("url") or "").strip()
        if not self.url.startswith(("http://", "https://")):
            raise MCPError("sse 服务器缺少合法 url（需 http:// 或 https://）")
        self.headers = _as_str_dict(server.get("headers"))
        self._cond = threading.Condition()
        self._io_lock = threading.RLock()
        self._pending: dict[int, dict] = {}
        self._endpoint = ""
        self._error = ""
        self._next_id = 1
        self._closed = False
        self._resp = None
        try:
            req = urllib.request.Request(
                self.url, headers={**self.headers, "Accept": "text/event-stream"})
            self._resp = urllib.request.urlopen(req, timeout=max(5, timeout))
        except Exception as e:  # noqa: BLE001
            raise MCPError(f"连接 SSE 服务器失败：{e}") from e
        threading.Thread(target=self._read_stream, daemon=True,
                         name=f"mcp-sse-{_slug(server.get('name'))}").start()

    def _read_stream(self) -> None:
        event = ""
        buf: list[str] = []
        try:
            while not self._closed:
                line = self._resp.readline()
                if not line:
                    break
                text = line.decode("utf-8", "replace").rstrip("\r\n")
                if text.startswith(":"):
                    continue
                if text.startswith("event:"):
                    event = text[6:].strip()
                elif text.startswith("data:"):
                    buf.append(text[5:].lstrip())
                elif text == "" and buf:
                    data = "\n".join(buf)
                    buf, ev = [], event
                    event = ""
                    with self._cond:
                        if ev == "endpoint":
                            self._endpoint = urllib.parse.urljoin(self.url, data.strip())
                            self._cond.notify_all()
                            continue
                        try:
                            msg = json.loads(data)
                        except Exception:  # noqa: BLE001
                            continue
                        mid = msg.get("id") if isinstance(msg, dict) else None
                        if mid is not None:
                            self._pending[mid] = msg
                            self._cond.notify_all()
        except Exception as e:  # noqa: BLE001
            with self._cond:
                self._error = str(e)
                self._cond.notify_all()
        finally:
            with self._cond:
                self._cond.notify_all()

    def request(self, method: str, params: dict, timeout: float,
                notify: bool = False) -> dict:
        with self._io_lock:
            if self._closed:
                raise MCPError("SSE 连接已关闭")
            deadline = time.monotonic() + max(1, timeout)
            with self._cond:
                while not self._endpoint:
                    remain = deadline - time.monotonic()
                    if remain <= 0 or self._error:
                        raise MCPError(f"未收到 SSE endpoint：{self._error or '超时'}")
                    self._cond.wait(min(remain, 0.2))
                endpoint = self._endpoint
            mid = self._next_id
            self._next_id += 1
            payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method,
                                       "params": params or {}}
            if not notify:
                payload["id"] = mid
            req = urllib.request.Request(
                endpoint,
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json", **self.headers},
                method="POST")
            try:
                with urllib.request.urlopen(req, timeout=max(1, timeout)) as resp:
                    resp.read()
            except Exception as e:  # noqa: BLE001
                raise MCPError(f"{method} POST 失败：{e}") from e
            if notify:
                return {}
            # POST 之后重新计时：等 endpoint 已消耗的那段不算在响应超时里
            resp_deadline = time.monotonic() + max(1, timeout)
            with self._cond:
                while mid not in self._pending:
                    remain = resp_deadline - time.monotonic()
                    if remain <= 0 or self._error:
                        raise MCPError(f"{method} 超时或无响应：{self._error}")
                    self._cond.wait(min(remain, 0.2))
                return self._pending.pop(mid)

    def close(self) -> None:
        self._closed = True
        try:
            if self._resp:
                self._resp.close()
        except Exception as e:  # noqa: BLE001
            diag.warn_exc("mcp", "关闭 HTTP 响应流失败", e)
        with self._cond:
            self._cond.notify_all()


def _make_transport(server: dict, timeout: float) -> _BaseTransport:
    kind = str(server.get("transport") or "stdio").lower().strip()
    if kind == "stdio":
        return _StdioTransport(server)
    if kind == "http":
        return _HttpTransport(server)
    if kind == "sse":
        return _SseTransport(server, timeout)
    raise MCPError(f"不支持的传输类型：{kind}（可选 stdio / http / sse）")


# ===================== 连接（握手 + 工具发现 + 调用） =====================
class _Connection:
    def __init__(self, server: dict, timeout: float):
        self.name = str(server.get("name") or "server")
        self.transport_kind = str(server.get("transport") or "stdio")
        self.transport = _make_transport(server, timeout)
        self.timeout = timeout
        self.tools: list[dict] = []
        self.error = ""
        try:
            self._handshake(timeout)
            self.tools = self._list_tools(timeout)
        except Exception as e:  # noqa: BLE001
            self.error = str(e)
            self.close()
            raise

    def _handshake(self, timeout: float) -> None:
        res = self.transport.request("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "dsone", "version": "1.0.0"},
        }, timeout)
        err = _response_error(res, "initialize 握手")
        if err:
            raise MCPError(err)
        # 通知无 id、无响应；部分实现的 stdio 会忽略，不能等返回
        self.transport.request("notifications/initialized", {}, timeout, notify=True)

    def _list_tools(self, timeout: float) -> list[dict]:
        out: list[dict] = []
        cursor: Any = None
        for _ in range(20):  # 防御性上限，避免服务端一直给 nextCursor
            params = {"cursor": cursor} if cursor else {}
            res = self.transport.request("tools/list", params, timeout)
            err = _response_error(res, "tools/list")
            if err:
                raise MCPError(err)
            result = (res.get("result") or {}) if isinstance(res, dict) else {}
            for t in (result.get("tools") or []):
                if isinstance(t, dict) and t.get("name"):
                    out.append(t)
            cursor = result.get("nextCursor")
            if not cursor:
                break
        return sorted(out, key=lambda t: str(t.get("name") or ""))

    def call(self, tool: str, arguments: dict, timeout: float) -> dict:
        res = self.transport.request(
            "tools/call", {"name": tool, "arguments": arguments or {}}, timeout)
        err = _response_error(res, "tools/call")
        if err:
            raise MCPError(err)
        result = (res.get("result") or {}) if isinstance(res, dict) else {}
        is_error = bool(result.get("isError"))
        content = result.get("content") or []
        if not isinstance(content, list):
            content = [content]
        # 统一压成纯文本 stdout，前端工具卡片和模型都按现有 run_bash 的字段读
        lines: list[str] = []
        for item in content:
            if isinstance(item, dict):
                typ = item.get("type") or "text"
                if typ == "text":
                    lines.append(str(item.get("text") or ""))
                elif typ == "image":
                    lines.append(f"[图片 {item.get('mimeType') or 'image'}，"
                                 f"base64 {len(str(item.get('data') or ''))} 字符]")
                elif typ in ("resource", "resource_link"):
                    res_obj = item.get("resource") or item
                    lines.append(str(res_obj.get("text") or res_obj.get("uri") or ""))
                else:
                    lines.append(json.dumps(item, ensure_ascii=False))
            else:
                lines.append(str(item))
        structured = result.get("structuredContent")
        if structured is not None and not any(lines):
            # 只有 content 里没有可读文本时才把结构化结果转成文本，
            # 否则同一份数据会重复进 stdout（既污染回喂文本又白花 token）。
            lines.append(json.dumps(structured, ensure_ascii=False))
        return {
            "ok": not is_error,
            "is_error": is_error,
            "server": self.name,
            "tool": tool,
            "transport": self.transport_kind,
            "stdout": "\n".join(x for x in lines if x),
            "content": content,
            "structured_content": structured,
        }

    def close(self) -> None:
        try:
            self.transport.close()
        except Exception as e:  # noqa: BLE001
            diag.warn_exc("mcp", "关闭 MCP 传输层失败", e)


# ===================== 管理器（全局单例） =====================
def _config_fingerprint(cfg: dict) -> str:
    """只影响连接/工具列表的字段参与指纹；改提示词不会误断 MCP 连接。"""
    payload = {
        "enabled": bool(cfg.get("enabled")),
        "servers": [
            {k: s.get(k) for k in ("name", "transport", "enabled", "command", "args",
                                   "env", "cwd", "url", "headers")}
            for s in (cfg.get("servers") or []) if isinstance(s, dict)
        ],
    }
    return json.dumps(payload, ensure_ascii=False, sort_keys=True)


class _Manager:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._fingerprint = ""
        self._conns: dict[str, _Connection] = {}
        self._errors: dict[str, str] = {}
        self._schemas: list[dict] | None = None
        self._mapping: dict[str, dict] = {}

    def invalidate(self) -> None:
        """配置热重载钩子：只有 servers / 总开关真的变了才断连重发现。"""
        fp = _config_fingerprint(MCP_CONFIG)
        with self._lock:
            if fp != self._fingerprint:
                self._close_locked()
                self._fingerprint = fp

    def _close_locked(self) -> None:
        for conn in self._conns.values():
            conn.close()
        self._conns.clear()
        self._errors.clear()
        self._schemas = None
        self._mapping = {}

    def close_all(self) -> None:
        with self._lock:
            self._close_locked()
            self._fingerprint = ""

    def _enabled_servers(self) -> list[dict]:
        if not MCP_CONFIG.get("enabled"):
            return []
        return [s for s in (MCP_CONFIG.get("servers") or [])
                if isinstance(s, dict) and s.get("enabled") is not False
                and str(s.get("name") or "").strip()]

    @staticmethod
    def _timeout() -> float:
        try:
            return max(1.0, min(300.0, float(MCP_CONFIG.get("timeout_seconds") or 30)))
        except (TypeError, ValueError):
            return 30.0

    def get_schemas(self) -> list[dict]:
        """返回稳定顺序的 OpenAI function schemas（懒连接 + 进程内缓存）。"""
        self.invalidate()
        with self._lock:
            if self._schemas is not None:
                return copy.deepcopy(self._schemas)
            schemas: list[dict] = []
            mapping: dict[str, dict] = {}
            used: set[str] = set()
            timeout = self._timeout()
            for server in self._enabled_servers():
                name = str(server.get("name") or "").strip()
                try:
                    conn = self._conns.get(name)
                    if conn is None:
                        conn = _Connection(server, timeout)
                        self._conns[name] = conn
                    self._errors.pop(name, None)
                except Exception as e:  # noqa: BLE001 - 单台失败不影响其它服务器
                    self._errors[name] = str(e)
                    self._conns.pop(name, None)
                    continue
                for tool in conn.tools:
                    original = str(tool.get("name") or "")
                    full = self._unique_name(name, original, used)
                    desc = str(tool.get("description") or "").strip()
                    params = copy.deepcopy(tool.get("inputSchema") or {})
                    if not isinstance(params, dict):
                        params = {}
                    params.setdefault("type", "object")
                    params.setdefault("properties", {})
                    schemas.append({
                        "type": "function",
                        "function": {
                            "name": full,
                            "description": (f"[MCP · {name}] " + desc)[:1200],
                            "parameters": params,
                        },
                    })
                    mapping[full] = {"server": name, "tool": original,
                                     "transport": conn.transport_kind}
            self._schemas = schemas
            self._mapping = mapping
            return copy.deepcopy(schemas)

    @staticmethod
    def _unique_name(server: str, tool: str, used: set[str]) -> str:
        base = f"{TOOL_PREFIX}{_slug(server)}__{_slug(tool)}"
        candidate = base[:64]
        n = 2
        while candidate in used:
            suffix = f"_{n}"
            candidate = base[:64 - len(suffix)] + suffix
            n += 1
        used.add(candidate)
        return candidate

    def call_tool(self, full_name: str, arguments: dict) -> dict:
        started = time.monotonic()
        self.get_schemas()  # 保证映射已建立（正常路径命中缓存）
        with self._lock:
            target = dict(self._mapping.get(full_name) or {})
            conn = self._conns.get(target.get("server", "")) if target else None
            timeout = self._timeout()
            max_chars = int(MCP_CONFIG.get("max_result_chars") or 20000)
        if not target:
            return {"ok": False, "error": f"未知或未启用的 MCP 工具：{full_name}",
                    "stdout": "", "duration_ms": int((time.monotonic() - started) * 1000),
                    "env": "mcp"}
        if conn is None:
            return {"ok": False, "error": f"MCP 服务器未连接：{target['server']}",
                    "stdout": "", "duration_ms": int((time.monotonic() - started) * 1000),
                    "env": "mcp"}
        try:
            result = conn.call(target["tool"], arguments, timeout)
        except Exception as e:  # noqa: BLE001 - 错误回喂模型，绝不打断 SSE
            result = {"ok": False, "error": str(e), "stdout": "",
                      "server": target["server"], "tool": target["tool"],
                      "transport": target.get("transport", "")}
        # 截断：MCP 可能返回巨大文本 / base64 图片，别把上下文和前端卡片撑爆。
        # stdout 与 content 是同一份信息的两种形态，content 只留前 20 项摘要。
        content = result.get("content")
        if isinstance(content, list) and len(content) > 20:
            result["content"] = content[:20] + [
                {"type": "text", "text": f"…其余 {len(content) - 20} 项已省略"}]
        if len(json.dumps(result.get("content") or [], ensure_ascii=False)) > max_chars:
            result["content"] = [{"type": "text", "text": "[原始内容过大，已省略；见 stdout]"}]
        for key in ("stdout", "error"):
            if len(str(result.get(key) or "")) > max_chars:
                result[key] = str(result[key])[:max_chars] + "\n…（结果已截断）"
        result.setdefault("env", "mcp:" + str(target.get("transport") or ""))
        result["duration_ms"] = int((time.monotonic() - started) * 1000)
        return result

    def status(self) -> list[dict]:
        """只读已建立的连接，不主动发起握手（GET /api/mcp 不能启动子进程）。"""
        self.invalidate()
        with self._lock:
            out = []
            for server in self._enabled_servers():
                name = str(server.get("name") or "").strip()
                conn = self._conns.get(name)
                out.append({
                    "name": name,
                    "transport": str(server.get("transport") or "stdio"),
                    "enabled": True,
                    "connected": bool(conn),
                    "tool_count": len(conn.tools) if conn else 0,
                    "error": self._errors.get(name, ""),
                    "tools": [str(t.get("name") or "") for t in conn.tools] if conn else [],
                })
            return out

    def tool_names(self) -> list[str]:
        return [(s.get("function") or {}).get("name") or ""
                for s in self.get_schemas()]

    def cached_tool_names(self) -> list[str]:
        """只返回已发现的工具名，不触发连接（供 GET /api/mcp 只读展示）。"""
        with self._lock:
            if self._schemas is None:
                return []
            return [(s.get("function") or {}).get("name") or ""
                    for s in self._schemas]

    def refresh(self) -> list[dict]:
        self.close_all()
        self.get_schemas()
        return self.status()


_manager = _Manager()


def test_server(server: dict) -> dict:
    """测试单台服务器（临时连接，握手 + tools/list 后立刻关闭）。

    同时接受内部格式与市面 JSON 格式（type / disabled / 裸 url），
    便于把 Claude / Cursor 配置里的一段直接粘进来点「测试」。
    """
    if not isinstance(server, dict):
        return {"ok": False, "error": "服务器配置必须是对象", "tools": []}
    from .mcp_config import normalize_server_entry
    try:
        server = normalize_server_entry(server.get("name") or "test", server)
    except ValueError as e:
        return {"ok": False, "error": str(e), "tools": []}
    # stdio 会 Popen 外部进程：全局开关关闭时，临时测试也不得绕过这道闸门。
    # HTTP / SSE 只是发请求，保留「先测试、再启用」的用法。
    if server.get("transport") == "stdio" and not MCP_CONFIG.get("enabled"):
        return {"ok": False, "error": "MCP 全局开关未启用，拒绝启动外部进程",
                "tools": []}
    try:
        timeout = max(1.0, min(60.0, float(server.get("timeout_seconds") or 15)))
    except (TypeError, ValueError):
        timeout = 15.0
    started = time.monotonic()
    conn = None
    try:
        conn = _Connection(server, timeout)
        return {"ok": True, "error": "",
                "tools": [str(t.get("name") or "") for t in conn.tools],
                "transport": conn.transport_kind,
                "duration_ms": int((time.monotonic() - started) * 1000)}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": str(e), "tools": [],
                "duration_ms": int((time.monotonic() - started) * 1000)}
    finally:
        if conn is not None:
            conn.close()


# ----------------------- 对外简写入口 -----------------------
def get_schemas() -> list[dict]:
    return _manager.get_schemas()


def tool_names() -> list[str]:
    return _manager.tool_names()


def cached_tool_names() -> list[str]:
    return _manager.cached_tool_names()


def is_mcp_tool(name: str) -> bool:
    return isinstance(name, str) and name.startswith(TOOL_PREFIX)


def call_tool(name: str, arguments: dict) -> dict:
    return _manager.call_tool(name, arguments)


def status() -> list[dict]:
    return _manager.status()


def refresh() -> list[dict]:
    return _manager.refresh()


def invalidate() -> None:
    _manager.invalidate()


def close_all() -> None:
    _manager.close_all()


# ===================== 按需发现（Tool Search）=====================
# 背景：MCP 工具一多，把全部 schema 挂进每轮请求的 tools= 会吃掉大量上下文
#（几十个工具动辄上万 token），工具清单变化还会破坏前缀缓存。
# 因此提供单一固定入口 mcp_tools：模型先 list 找工具、必要时 describe 看参数、
# 再 call 调用。无论接了多少台 MCP 服务器，注入模型的 schema 恒定只有 1 个。
# 注意：list / describe 的数据源仍是 get_schemas() 的进程内缓存，不额外握手。
DISCOVERY_TOOL_NAME = "mcp_tools"
MAX_DISCOVERY_ROWS = 40          # list 单次最多返回条数，避免结果本身撑爆上下文

DISCOVERY_TOOL_SCHEMA: dict = {
    "type": "function",
    "function": {
        "name": DISCOVERY_TOOL_NAME,
        "description": (
            "访问用户配置的 MCP 外部工具（按需发现；完整工具清单不随每轮对话注入）。"
            "action=list：按 query 关键词（工具名 / 描述 / 服务器名）列出可用工具，"
            "返回完整工具名与简述，不传 query 则列出全部；"
            "action=describe：传 name 查看某个工具的完整参数说明；"
            "action=call：传 name（必须是 mcp__<服务器>__<工具> 完整名）与 arguments 调用它。"
            "需要外部数据或第三方能力时，先 list 找到工具，不确定参数就 describe，最后 call；"
            "本地能解决的事不要调用。调用失败如实说明，不要编造外部系统的结果。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "describe", "call"],
                           "description": "list 列出 / describe 查参数 / call 调用"},
                "query": {"type": "string", "description": "list 的过滤关键词，可留空"},
                "name": {"type": "string", "description": "describe / call 的完整工具名"},
                "arguments": {"type": "object",
                              "description": "call 时传给目标工具的参数对象"},
            },
            "required": ["action"],
        },
    },
}


def resolve_context_mode(cfg: dict | None = None,
                         tool_count: int = 0) -> tuple[str, bool, bool]:
    """决定本轮 MCP 工具怎么挂：返回 (mode, 全量直挂, 按需发现)。

    纯函数，便于自测，也避免 server 装配与日志口径不一致：
      auto     : 工具数 <= inline_limit 全挂，超过则只挂 1 个元工具
      discover : 永远只挂 1 个元工具
      inline   : 永远全量直挂（旧行为）
    配置值非法一律回落 auto / 6，绝不让一次对话因配置写错而起不来。
    """
    c = MCP_CONFIG if cfg is None else cfg
    mode = str(c.get("context_mode") or "auto").strip().lower()
    if mode not in ("auto", "discover", "inline"):
        mode = "auto"
    raw = c.get("inline_limit")
    try:
        limit = max(0, min(200, int(6 if raw is None else raw)))
    except (TypeError, ValueError):
        limit = 6
    try:
        n = max(0, int(tool_count))
    except (TypeError, ValueError):
        n = 0
    inline = mode == "inline" or (mode == "auto" and n <= limit)
    return mode, inline, bool(n) and not inline


def discovery_tool_schema() -> dict:
    """返回元工具 schema 副本（调用方不要原地改，顺序也不可随轮次变化）。"""
    return copy.deepcopy(DISCOVERY_TOOL_SCHEMA)


def is_discovery_tool(name: str) -> bool:
    return isinstance(name, str) and name == DISCOVERY_TOOL_NAME


def _tool_index(query: str = "") -> list[dict]:
    """从已发现的 schemas 生成精简索引（名称 + 截断描述），顺序与 get_schemas 一致。"""
    q = str(query or "").strip().lower()
    out: list[dict] = []
    for schema in get_schemas():
        fn = schema.get("function") or {}
        name = str(fn.get("name") or "")
        desc = " ".join(str(fn.get("description") or "").split())
        if q and q not in (name + " " + desc).lower():
            continue
        out.append({"name": name, "description": desc[:160]})
    return out


def describe_tools(query: str = "") -> dict:
    """action=list：只返回工具名索引，不返回参数 schema（省 token）。"""
    rows = _tool_index(query)
    shown = rows[:MAX_DISCOVERY_ROWS]
    lines = [f"- {r['name']} — {r['description']}" for r in shown]
    text = "\n".join(lines) if lines else \
        "没有匹配的 MCP 工具（检查 query，或确认 MCP 服务器已启用并已连接）。"
    if len(rows) > len(shown):
        text += f"\n…另有 {len(rows) - len(shown)} 个工具未列出，可用 query 缩小范围。"
    return {"ok": True, "action": "list", "total": len(rows),
            "count": len(shown), "truncated": len(rows) > len(shown),
            "tools": shown, "stdout": text,
            "hint": "选中工具后用 action=describe 查参数，再用 action=call 调用。"}


def dispatch_discovery(action: str = "list", query: str = "",
                       name: str = "", arguments: dict | None = None) -> dict:
    """mcp_tools 元工具的唯一执行入口；任何失败都转成 ok=False 的 dict 回喂模型。"""
    action = str(action or "list").strip().lower()
    if action == "list":
        return describe_tools(query)
    if action not in ("describe", "call"):
        return {"ok": False, "stdout": "",
                "error": f"未知 action：{action}（只能是 list / describe / call）"}
    full = str(name or "").strip()
    if not full:
        return {"ok": False, "stdout": "",
                "error": "describe / call 必须提供完整工具名 name（可先用 action=list 查询）"}
    if not is_mcp_tool(full):
        return {"ok": False, "stdout": "",
                "error": f"工具名格式不对：{full}（应为 mcp__<服务器>__<工具>）"}
    if action == "describe":
        for schema in get_schemas():
            fn = schema.get("function") or {}
            if fn.get("name") == full:
                return {"ok": True, "action": "describe", "name": full,
                        "schema": fn, "stdout": json.dumps(fn, ensure_ascii=False),
                        "hint": "确认参数后用 action=call，arguments 传目标工具的参数对象。"}
        return {"ok": False, "stdout": "",
                "error": f"未找到 MCP 工具：{full}（用 action=list 重新查询）"}
    args = arguments if isinstance(arguments, dict) else {}
    result = call_tool(full, args)
    if isinstance(result, dict):
        result = dict(result)
        result["action"] = "call"
        result.setdefault("name", full)
    return result
