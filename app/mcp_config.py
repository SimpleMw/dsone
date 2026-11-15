"""MCP 配置格式互转：市面通用的 ``mcpServers`` JSON ↔ dsone 内部 servers 列表。

主流客户端（Claude Desktop / Cursor / Windsurf / Cline / Cherry Studio 等）都长这样：

```json
{
  "mcpServers": {
    "filesystem": {
      "command": "npx",
      "args": ["-y", "@modelcontextprotocol/server-filesystem", "D:/work"],
      "env": {"TOKEN": "xxx"}
    },
    "remote": { "type": "sse", "url": "https://example.com/sse",
                "headers": {"Authorization": "Bearer xxx"} }
  }
}
```

本模块是**纯函数、零依赖**（不 import config / mcp），供 app/config.py 在加载与
保存配置时、app/server.py 在 /api/mcp/parse 时复用，避免前后端各写一套推断逻辑。

兼容输入：
  * ``{"mcpServers": {...}}``（推荐）、裸 ``{name: {...}}`` 映射；
  * ``{"servers": [...]}`` / 裸数组（dsone 内部格式，项里带 name）；
  * 单台服务器对象（含 command / url）；
  * JSON 字符串（前端 textarea 直接粘贴）。
字段别名：``type`` / ``transport``、``timeout`` / ``timeout_seconds``、
``disabled`` / ``enabled``；未知字段（alwaysAllow / tools / description 之外的
客户端私有字段）一律忽略，保证从别的客户端复制过来不会因多余字段报错。
"""
from __future__ import annotations

import json
import re
from typing import Any

NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")

_TRANSPORT_ALIASES = {
    "stdio": "stdio", "local": "stdio", "process": "stdio",
    "sse": "sse", "http sse": "sse",
    "http": "http", "streamable": "http", "streamable_http": "http",
    "streamablehttp": "http", "streamable-http": "http",
}


def slug_name(text: Any) -> str:
    s = re.sub(r"[^A-Za-z0-9_-]+", "_", str(text or "").strip()).strip("_")
    return s[:32] or "server"


def infer_transport(entry: dict) -> str:
    """按市面配置的常见写法推断传输类型。"""
    raw = str(entry.get("type") or entry.get("transport") or "").strip().lower()
    if raw in _TRANSPORT_ALIASES:
        return _TRANSPORT_ALIASES[raw]
    if entry.get("command"):
        return "stdio"
    url = str(entry.get("url") or "").strip()
    if url:
        # 旧版 SSE 端点几乎都以 /sse 结尾；显式 type 优先（上面已处理）
        clean = url.split("?", 1)[0].rstrip("/").lower()
        return "sse" if clean.endswith("/sse") else "http"
    return "stdio"


def normalize_server_entry(name: Any, raw: Any) -> dict:
    """把一条市面格式配置转成 dsone 内部 server dict；不合法抛 ValueError。"""
    if not isinstance(raw, dict):
        raise ValueError(f"服务器「{name}」的配置必须是对象")
    clean_name = slug_name(name)
    if not NAME_RE.match(clean_name):
        raise ValueError(f"服务器名「{name}」只能含字母 / 数字 / _ / -（1~32 位）")
    transport = infer_transport(raw)
    if "enabled" in raw:
        enabled = bool(raw.get("enabled"))
    elif "disabled" in raw:
        enabled = not bool(raw.get("disabled"))
    else:
        enabled = True

    def s(key: str) -> str:
        v = raw.get(key, "")
        return "" if v is None else str(v).strip()

    def pairs(key: str) -> dict[str, str]:
        v = raw.get(key) or {}
        if not isinstance(v, dict):
            return {}
        return {str(k): str(val) for k, val in v.items() if val is not None}

    args = raw.get("args") or []
    if not isinstance(args, list):
        args = [args]
    out: dict[str, Any] = {
        "name": clean_name,
        "transport": transport,
        "enabled": enabled,
        "command": s("command"),
        "args": [str(a) for a in args],
        "env": pairs("env"),
        "cwd": s("cwd"),
        "url": s("url"),
        "headers": pairs("headers"),
        "description": s("description"),
    }
    to = raw.get("timeout_seconds", raw.get("timeout"))
    if to not in (None, ""):
        try:
            out["timeout_seconds"] = max(1, min(300, int(to)))
        except (TypeError, ValueError):
            raise ValueError(f"服务器「{clean_name}」的 timeout 必须是整数") from None
    if transport == "stdio" and not out["command"]:
        raise ValueError(f"服务器「{clean_name}」是 stdio 但缺少 command")
    if transport in ("http", "sse") and not out["url"].startswith(("http://", "https://")):
        raise ValueError(f"服务器「{clean_name}」缺少合法的 http(s) url")
    return out


def _as_json_obj(raw: Any) -> tuple[Any, str]:
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return {}, ""
        try:
            return json.loads(text), ""
        except Exception as e:  # noqa: BLE001
            return None, f"JSON 解析失败：{e}"
    return raw, ""


def parse_mcp_json(raw: Any) -> tuple[list[dict], str]:
    """解析任意兼容形态的 MCP 配置，返回 (servers 列表, error)。"""
    obj, err = _as_json_obj(raw)
    if err:
        return [], err
    pairs: list[tuple[Any, Any]] = []
    if isinstance(obj, list):
        for i, item in enumerate(obj):
            if not isinstance(item, dict):
                return [], f"第 {i + 1} 项不是对象"
            pairs.append((item.get("name") or f"server{i + 1}", item))
    elif isinstance(obj, dict):
        if "mcpServers" in obj:
            src = obj["mcpServers"]
            if not isinstance(src, dict):
                return [], "mcpServers 必须是对象"
            pairs = list(src.items())
        elif "servers" in obj:
            src = obj["servers"]
            if isinstance(src, dict):
                pairs = list(src.items())
            elif isinstance(src, list):
                for i, item in enumerate(src):
                    if not isinstance(item, dict):
                        return [], f"servers 第 {i + 1} 项不是对象"
                    pairs.append((item.get("name") or f"server{i + 1}", item))
            else:
                return [], "servers 必须是对象或数组"
        elif any(k in obj for k in ("command", "url", "type", "transport")):
            pairs = [("server1", obj)]
        elif any(k in obj for k in ("enabled", "timeout_seconds", "max_result_chars")):
            # 只有全局参数、没有服务器条目：合法的空配置（config.json 默认段常这样）
            pairs = []
        elif obj and all(isinstance(v, dict) for v in obj.values()):
            pairs = list(obj.items())
        elif not obj:
            pairs = []
        else:
            return [], "无法识别的 MCP 配置格式（需要 mcpServers 对象）"
    else:
        return [], "MCP 配置必须是对象、数组或 JSON 字符串"

    servers: list[dict] = []
    seen: set[str] = set()
    for name, entry in pairs:
        try:
            item = normalize_server_entry(name, entry)
        except ValueError as e:
            return [], str(e)
        if item["name"] in seen:
            return [], f"服务器名称重复：{item['name']}"
        seen.add(item["name"])
        servers.append(item)
    return servers, ""


def to_mcp_json(servers: Any) -> dict:
    """把内部 servers 列表导出成市面通用 ``{"mcpServers": {...}}`` 格式。"""
    out: dict[str, dict] = {}
    for s in servers or []:
        if not isinstance(s, dict):
            continue
        name = str(s.get("name") or "").strip()
        if not name:
            continue
        transport = str(s.get("transport") or "stdio")
        entry: dict[str, Any] = {"type": transport}
        if transport == "stdio":
            entry["command"] = str(s.get("command") or "")
            if s.get("args"):
                entry["args"] = list(s["args"])
            if s.get("env"):
                entry["env"] = dict(s["env"])
            if s.get("cwd"):
                entry["cwd"] = str(s["cwd"])
        else:
            entry["url"] = str(s.get("url") or "")
            if s.get("headers"):
                entry["headers"] = dict(s["headers"])
        if s.get("timeout_seconds"):
            entry["timeout_seconds"] = int(s["timeout_seconds"])
        if s.get("description"):
            entry["description"] = str(s["description"])
        if s.get("enabled") is False:
            entry["disabled"] = True
        out[name] = entry
    return {"mcpServers": out}


def format_mcp_json(servers: Any) -> str:
    """导出为可直接粘贴到 Claude / Cursor 配置里的缩进 JSON 文本。"""
    return json.dumps(to_mcp_json(servers), ensure_ascii=False, indent=2)
