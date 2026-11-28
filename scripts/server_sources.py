"""服务端源码聚合视图（2026-11-28 结构改造配套）。

`app/server.py` 的回合逻辑已迁到 `app/api/turn.py`，路由逻辑会继续迁到
`app/api/routes_*.py`。历史自测里大量「接线静态断言」直接读
`app/server.py` 源码，代码搬家后会误判为接线丢失。

这里提供统一视图：把 `app/server.py` + `app/api/*.py` 视为同一份
「服务端实现」。断言检查的是接线是否存在，而不是它住在哪个文件里，
因此聚合后护栏不削弱，反而覆盖更全。

    from server_sources import server_code, server_ast

`server_ast()` 逐文件 parse 后合并 body，避免聚合文本里出现多条
`from __future__ import annotations` 影响 ast.parse。
"""
from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_SERVER = ROOT / "app" / "server.py"
_API_DIR = ROOT / "app" / "api"
_TOOLS = ROOT / "app" / "tools.py"
_SHELL_ENV = ROOT / "app" / "shell_env.py"


def source_files() -> list[Path]:
    files = [_SERVER]
    if _API_DIR.is_dir():
        files.extend(sorted(p for p in _API_DIR.glob("*.py")
                            if not p.name.startswith("__")))
    return files


def server_code() -> str:
    """聚合源码文本，供 `needle in srv` 这类字符串断言使用。"""
    return "\n".join(p.read_text(encoding="utf-8") for p in source_files())


def server_ast() -> ast.Module:
    """聚合 AST，供 `Handler` 类结构 / 模块级 helper 断言使用。"""
    body: list[ast.stmt] = []
    for p in source_files():
        body.extend(ast.parse(p.read_text(encoding="utf-8")).body)
    return ast.Module(body=body, type_ignores=[])


_DOCS_DIR = ROOT / "docs"
_README = ROOT / "README.md"


def docs_code() -> str:
    """README（索引）+ docs/*.md（分册）聚合文本（文档拆分后章节落在 docs/）。"""
    parts = [_README.read_text(encoding="utf-8")]
    if _DOCS_DIR.is_dir():
        parts.extend(p.read_text(encoding="utf-8")
                     for p in sorted(_DOCS_DIR.glob("*.md")))
    return "\n".join(parts)


def tools_code() -> str:
    """tools.py + shell_env.py 聚合源码（结构改造 B3 后 shell 探测已迁出）。"""
    parts = [_TOOLS.read_text(encoding="utf-8")]
    if _SHELL_ENV.exists():
        parts.append(_SHELL_ENV.read_text(encoding="utf-8"))
    return "\n".join(parts)


def read(name: str) -> str:
    """兼容各测试原有 read(rel) 习惯：server.py / tools.py 返回聚合视图。"""
    key = str(name).replace("\\", "/")
    if key == "app/server.py":
        return server_code()
    if key == "app/tools.py":
        return tools_code()
    if key == "README.md":
        return docs_code()
    return (ROOT / name).read_text(encoding="utf-8")
