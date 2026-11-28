"""Agent Skills：把用户安装的技能挂给 Agent（渐进披露 / progressive disclosure）。

设计要点
========
* 存储：每个技能一个目录，里面必须有 ``SKILL.md``（YAML frontmatter + Markdown 正文），
  可带 ``references/``、``scripts/``、``assets/`` 等附件。目录位置一律在 ``.dsone`` 容器内：
    - 全局（所有工作空间可见） ``~/.dsone/skills/<name>/``
    - 工作空间级            ``<root>/.dsone/skills/<name>/``
  同名时工作空间级覆盖全局。默认工作空间的两种作用域指向同一目录，会自动去重。
* 注入：**不主动进上下文**。可用技能清单不再冻结进 system，也不随每轮请求下发；
  模型先调用 ``load_skill``（不传 name）拿清单，再按名称读取正文。工具结果只在
  模型真正需要时才回喂，system 前缀既不随技能数量膨胀，也不随安装 / 启停漂移。
* 零新增依赖：frontmatter 手写轻量解析（不引入 PyYAML），zip 用标准库 ``zipfile``。
* 安全：技能目录内所有读写都经 ``_safe_rel`` + ``realpath`` 双重校验；安装限制文件数、
  总体积、压缩比；删除一律软删除到 ``_trash/``（可人工恢复），不做不可逆删除。

工具结果统一带顶层 ``ok: bool``（前端 tool-card 依赖），失败时给 ``error``。
"""

from __future__ import annotations

import base64
import binascii
import io
import json
import os
import re
import shutil
import time
import zipfile
from copy import deepcopy

from .config import PROJECTS_ROOT
from .workspace import ws_data_dir

SKILL_FILE = "SKILL.md"
DISABLED_MARK = ".disabled"
TRASH_DIR = "_trash"

MAX_SKILL_BYTES = 8 * 1024 * 1024      # 单个技能（含附件）总大小上限
MAX_FILES = 200                        # 单个技能最大文件数
MAX_PASTE_CHARS = 200_000              # 单次粘贴的 SKILL.md 上限
MAX_LIST_FILES = 100                   # 返回给模型的文件清单上限
MAX_DESCRIPTION = 200                  # 按需清单里每条描述的上限
MAX_CONTENT_CHARS_DEFAULT = 20000      # 单次工具结果回喂模型的最大字符数

_NAME_RE = re.compile(r"^[\w][\w.\-]{0,63}$", re.UNICODE)

# 固定 schema（调用方用 load_skill_tool_schema() 取副本，不要原地改）
LOAD_SKILL_TOOL_SCHEMA: dict = {
    "type": "function",
    "function": {
        "name": "load_skill",
        "description": (
            "按需发现 / 加载用户安装的技能（Skill），技能清单不随每轮对话注入。"
            "不传 name 时返回「可用 Skills」清单（名称 + 适用场景）；任务明确匹配某项技能时，"
            "再用 name 读取它的完整说明并按规范执行。name 必须与清单里的名称完全一致。"
            "需要技能附带的参考文件 / 脚本时，同时传 file（相对路径，取值来自返回的 files 列表）。"
            "action=create 时新建技能：传 name + content（完整 SKILL.md 文本，含 frontmatter），"
            "可选 files 附件与 scope（默认 global）；创建成功后该技能立即可用。"
            "一次只加载一个最相关的技能；没有匹配的技能就正常回答，不要为了用而用。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "name": {"type": "string",
                         "description": "技能名称；留空则列出全部可用技能"},
                "file": {"type": "string",
                         "description": "可选：技能目录内的附件相对路径，如 references/api.md"},
                "action": {"type": "string", "enum": ["create"],
                           "description": "可选：create=新建技能（需同时传 name 与 content）"},
                "content": {"type": "string",
                            "description": "action=create 时必填：完整 SKILL.md 文本（含 --- frontmatter --- 与正文）"},
                "files": {"type": "object",
                          "additionalProperties": {"type": "string"},
                          "description": "action=create 时可选：附件 {相对路径: base64 内容}，如 references/api.md"},
                "scope": {"type": "string", "enum": ["global", "workspace"],
                          "description": "action=create 时可选：安装作用域，默认 global"},
            },
            "required": [],
        },
    },
}


def load_skill_tool_schema() -> dict:
    return deepcopy(LOAD_SKILL_TOOL_SCHEMA)


# ---------------------------------------------------------------- 目录 / 路径
def global_dir() -> str:
    """全局技能目录：~/.dsone/skills/（默认工作空间的容器就是 ~/.dsone 本身）。"""
    return os.path.join(os.path.abspath(os.path.expanduser(PROJECTS_ROOT)), "skills")


def workspace_dir(ws_root: str) -> str:
    """工作空间技能目录：<root>/.dsone/skills/。"""
    return os.path.join(ws_data_dir(ws_root), "skills")


def roots(ws_root: str, include_global: bool = True) -> list[dict]:
    """返回 [{scope, path}]，顺序固定：全局在前、工作空间在后（后者覆盖前者）。"""
    out: list[dict] = []
    seen: set[str] = set()
    cand = []
    if include_global:
        cand.append(("global", global_dir()))
    if ws_root:
        cand.append(("workspace", workspace_dir(ws_root)))
    for scope, path in cand:
        key = os.path.normcase(os.path.abspath(path))
        if key in seen:
            continue
        seen.add(key)
        out.append({"scope": scope, "path": path})
    return out


def root_for_target(ws_root: str, target: str) -> str:
    """按 UI 的 target（global / workspace）取单个安装目录。"""
    return global_dir() if target == "global" else workspace_dir(ws_root)


def ensure_root(root_dir: str) -> str:
    os.makedirs(root_dir, exist_ok=True)
    return root_dir


def _norm(p: str) -> str:
    return os.path.normcase(os.path.realpath(os.path.abspath(os.path.expanduser(p))))


def _inside(root: str, path: str) -> bool:
    """path 必须落在 root 目录内（含 root 自身不算）。"""
    try:
        r, p = _norm(root), _norm(path)
        return p != r and os.path.commonpath([r, p]) == r
    except (ValueError, OSError):
        return False


def _safe_rel(rel: str) -> str | None:
    """把附件相对路径规范化；拒绝绝对路径 / 盘符 / .. / 隐藏文件 / 过深路径。"""
    rel = str(rel or "").replace("\\", "/").strip()
    if not rel or rel.startswith("/") or re.match(r"^[A-Za-z]:", rel):
        return None
    parts = [p for p in rel.split("/") if p not in ("", ".")]
    if (not parts or len(parts) > 8 or len(rel) > 200
            or any(p == ".." or p.startswith(".") for p in parts)):
        return None
    return "/".join(parts)


def _safe_name(name: str) -> bool:
    return bool(isinstance(name, str) and _NAME_RE.match(name) and ".." not in name)


def _skill_dir(root_dir: str, name: str) -> str | None:
    if not _safe_name(name):
        return None
    p = os.path.join(root_dir, name)
    return p if _inside(root_dir, p) else None


def _target_path(root_dir: str, rel: str) -> str | None:
    safe = _safe_rel(rel)
    if not safe:
        return None
    p = os.path.join(root_dir, *safe.split("/"))
    return p if _inside(root_dir, p) else None


# ---------------------------------------------------------------- frontmatter
def _unquote(v: str) -> str:
    v = v.strip()
    if v[:1] in ("'", '"'):
        end = v.find(v[0], 1)
        if end > 0:
            return v[1:end]        # 带引号：取闭合引号内全文（含 # 号），忽略行尾注释
    # 未加引号时去掉行尾注释
    return re.sub(r"\s+#.*$", "", v).strip()


def _parse_kv(lines: list[str]) -> dict:
    """解析极简 YAML frontmatter：key: value、key: | / > 块、# 注释。"""
    meta: dict = {}
    i = 0
    while i < len(lines):
        raw = lines[i]
        i += 1
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        m = re.match(r"^\s*([\w.\-]+)\s*:\s*(.*)$", raw)
        if not m:
            continue
        key, val = m.group(1).strip(), m.group(2).strip()
        if val in ("|", "|-", ">", ">-"):
            block: list[str] = []
            while i < len(lines) and (not lines[i].strip() or lines[i][:1].isspace()):
                block.append(lines[i].strip())
                i += 1
            meta[key] = ("\n" if val.startswith("|") else " ").join(
                x for x in block if x).strip()
        else:
            meta[key] = _unquote(val)
    return meta


def parse_skill_md(text: str) -> tuple[dict, str]:
    """拆 SKILL.md：返回 (frontmatter dict, 去掉 frontmatter 的正文)。"""
    text = (text or "").lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    if lines and lines[0].strip() == "---":
        end = None
        for i in range(1, len(lines)):
            if lines[i].strip() in ("---", "..."):
                end = i
                break
        if end is not None:
            return _parse_kv(lines[1:end]), "\n".join(lines[end + 1:]).strip()
    return {}, text.strip()


def _read_text(path: str, limit: int = MAX_SKILL_BYTES) -> tuple[str | None, str]:
    """读文本文件；二进制 / 过大返回 (None, 原因)。"""
    try:
        size = os.path.getsize(path)
        if size > limit:
            return None, f"文件过大（{size} 字节，上限 {limit}）"
        with open(path, "rb") as f:
            data = f.read(limit + 1)
        if b"\x00" in data:
            return None, "这是二进制文件，不能用文本方式读取"
        return data.decode("utf-8", errors="replace"), ""
    except OSError as e:
        return None, f"读取失败：{e}"


def _description(meta: dict, body: str) -> str:
    d = str(meta.get("description") or "").strip()
    if not d:
        for line in body.splitlines():
            line = line.strip().lstrip("#").strip()
            if line:
                d = line
                break
    d = " ".join(d.split())
    return d[:MAX_DESCRIPTION]


def _list_files(skill_dir: str) -> list[str]:
    out: list[str] = []
    base = os.path.abspath(skill_dir)
    for cur, dirs, files in os.walk(base):
        dirs[:] = sorted(d for d in dirs
                         if not d.startswith(".") and d != TRASH_DIR
                         and d != "__pycache__")
        for fn in sorted(files):
            if fn.startswith(".") or fn == SKILL_FILE:
                continue
            rel = os.path.relpath(os.path.join(cur, fn), base).replace("\\", "/")
            if _safe_rel(rel):
                out.append(rel)
        if len(out) > MAX_LIST_FILES * 2:
            break
    return sorted(out)[:MAX_LIST_FILES]


def _entry(root_dir: str, scope: str, name: str) -> dict | None:
    d = _skill_dir(root_dir, name)
    if not d or not os.path.isdir(d):
        return None
    skill_md = os.path.join(d, SKILL_FILE)
    if not os.path.isfile(skill_md):
        return None
    text, err = _read_text(skill_md)
    if text is None:
        text, meta, body = "", {}, f"（SKILL.md 无法读取：{err}）"
    else:
        meta, body = parse_skill_md(text)
    files = _list_files(d)
    return {
        "name": name,
        "description": _description(meta, body),
        "scope": scope,
        "enabled": not os.path.exists(os.path.join(d, DISABLED_MARK)),
        "dir": d,
        "path": skill_md,
        "files": files,
        "size": len(text or ""),
        "error": err,
    }


# ---------------------------------------------------------------- 发现 / 清单
def list_skills(ws_root: str, include_global: bool = True,
                enabled_only: bool = False) -> list[dict]:
    """扫描两个作用域，按名称稳定排序（顺序属于 L0 前缀，不能跟文件系统遍历顺序走）。"""
    found: dict[str, dict] = {}
    for r in roots(ws_root, include_global):
        root = r["path"]
        if not os.path.isdir(root):
            continue
        try:
            names = os.listdir(root)
        except OSError:
            continue
        for name in sorted(names):
            if name.startswith(".") or name == TRASH_DIR or not _safe_name(name):
                continue
            e = _entry(root, r["scope"], name)
            if e:
                found[e["name"]] = e    # 工作空间级覆盖同名全局
    out = [found[k] for k in sorted(found, key=lambda s: (s.lower(), s))]
    if enabled_only:
        out = [e for e in out if e["enabled"]]
    return out


def find_skill(ws_root: str, name: str, include_global: bool = True) -> dict | None:
    for e in list_skills(ws_root, include_global):
        if e["name"] == name:
            return e
    return None


def public_entry(e: dict) -> dict:
    """给前端的精简结构（不暴露本机绝对路径以外的内部字段无所谓，但保持体积可控）。"""
    return {k: e.get(k) for k in
            ("name", "description", "scope", "enabled", "dir", "path",
             "files", "size", "error")}


def catalog_block(skills: list[dict]) -> str:
    """生成冻结到 L0 system 末尾的技能清单（内容稳定、位置由调用方固定）。"""
    enabled = [e for e in skills if e.get("enabled")]
    if not enabled:
        return ""
    lines = ["# 可用 Skills（按需加载）",
             "下面是已启用的专业技能，只列出名称与适用场景。任务明确匹配某项技能时，"
             "再次调用 load_skill 并传 name 读取它的完整说明，再按说明执行；"
             "没有匹配的技能时正常回答，不要为了用而用。"]
    for e in sorted(enabled, key=lambda x: (x["name"].lower(), x["name"])):
        desc = " ".join(str(e.get("description") or "（无描述）").split())
        scope = "全局" if e.get("scope") == "global" else "本工作空间"
        lines.append(f"- {e['name']} — {desc}（作用域：{scope}）")
    return "\n".join(lines)


# ---------------------------------------------------------------- 工具执行
def _truncate(text: str, limit: int) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    return text[:limit] + "\n…（技能内容已截断，可用 file 参数分段读取附件）", True


def call_tool(ctx: dict | None, name: str, file: str | None = None,
              action: str | None = None, content: str = "",
              files: dict | None = None, scope: str = "global") -> dict:
    """执行 load_skill：读 SKILL.md 正文，或按 file 读技能附件。"""
    ctx = ctx or {}
    ws_root = str(ctx.get("ws_root") or PROJECTS_ROOT)
    include_global = ctx.get("include_global", True) is not False
    limit = max(500, min(200_000, int(ctx.get("max_chars") or MAX_CONTENT_CHARS_DEFAULT)))
    name = str(name or "").strip()
    if action == "create":
        return create_skill(ws_root, name, content, files=files,
                            scope=str(scope or "global").strip() or "global")
    if not name:
        # 不传 name = 列出可用技能（按需发现）。清单只在这一刻作为工具结果回喂，
        # 不再每轮冻结进 system —— 技能再多也不占常规对话的上下文。
        enabled = list_skills(ws_root, include_global, True)
        rows = [{"name": e["name"], "description": e.get("description") or "",
                 "scope": e.get("scope") or ""} for e in enabled]
        text = catalog_block(enabled) or "当前没有已启用的技能，按常规能力回答即可。"
        return {"ok": True, "action": "list", "skills": rows,
                "content": text, "stdout": text, "files": [], "error": "",
                "hint": ("选中一个最相关的技能后，用 name 参数加载它的完整说明；"
                         "一次只加载一个，没有匹配的技能就不要加载。")}
    e = find_skill(ws_root, name, include_global)
    if not e:
        available = [x["name"] for x in list_skills(ws_root, include_global, True)]
        return {"ok": False, "name": name, "error": "未找到已启用的技能：" + name,
                "available": available, "content": "", "files": []}
    if not e["enabled"]:
        return {"ok": False, "name": name, "error": f"技能 {name} 已被禁用",
                "content": "", "files": []}
    base = e["dir"]
    rel = _safe_rel(file) if file else SKILL_FILE
    if not rel:
        return {"ok": False, "name": name, "error": "附件路径非法（只允许技能目录内的相对路径）",
                "content": "", "files": e["files"]}
    path = _target_path(base, rel)
    if not path or not os.path.isfile(path):
        return {"ok": False, "name": name, "file": rel,
                "error": f"附件不存在：{rel}（可用文件：{', '.join(e['files']) or '无'}）",
                "content": "", "files": e["files"]}
    raw, err = _read_text(path)
    if raw is None:
        return {"ok": False, "name": name, "file": rel, "error": err,
                "content": "", "files": e["files"]}
    if rel == SKILL_FILE:
        _meta, body = parse_skill_md(raw)   # 正文不带 frontmatter，省 token
    else:
        body = raw
    content, truncated = _truncate(body, limit)
    return {
        "ok": True, "name": name, "scope": e["scope"], "file": rel,
        "content": content, "files": e["files"], "truncated": truncated,
        "stdout": content, "error": "",
        "hint": ("已加载技能正文。若正文里引用了参考文件，用 load_skill 的 file 参数按需读取；"
                 "不要重复加载同一技能。"),
    }


# ---------------------------------------------------------------- 创建（agent 自生成技能）
def create_skill(ws_root: str, name: str, content: str,
                 files: dict | None = None, scope: str = "global") -> dict:
    """Agent 自生成技能（L2 技能生成闭环的最小入口）。

    与 install_skill 的区别：调用方是模型本身，不是用户面板——所以
    * 名称必填且必须与 frontmatter 的 name 一致（不静默改名，避免模型
      以为建了 A 实际建了 B）；
    * 同名一律拒绝（模型无权覆盖用户装好的技能，覆盖要走面板勾选）；
    * 创建成功即启用（无 .disabled 标记），下一轮 load_skill 清单里就能看到。
    复用 install_skill 的暂存-原子替换与大小/文件数限制，不另起炉灶。
    """
    name = str(name or "").strip()
    if not _safe_name(name):
        return {"ok": False, "action": "create", "name": name,
                "error": "技能名称不合法（只允许字母/数字/下划线/点/连字符，1-64 字符）",
                "content": "", "files": []}
    content = str(content or "")
    if not content.strip():
        return {"ok": False, "action": "create", "name": name,
                "error": "content 为空：请提供完整 SKILL.md 文本（含 frontmatter）",
                "content": "", "files": []}
    meta, _body = parse_skill_md(content)
    meta_name = str(meta.get("name") or "").strip()
    if not meta_name:
        return {"ok": False, "action": "create", "name": name,
                "error": "SKILL.md 缺少 frontmatter 的 name 字段",
                "content": "", "files": []}
    if meta_name != name:
        return {"ok": False, "action": "create", "name": name,
                "error": f"frontmatter 的 name（{meta_name}）与参数 name（{name}）不一致",
                "content": "", "files": []}
    # 比面板安装更严：不取 _description 的正文首行回退——清单路由靠
    # frontmatter 的 description 判断「何时该加载」，模型自生成必须显式写清。
    if not str(meta.get("description") or "").strip():
        return {"ok": False, "action": "create", "name": name,
                "error": "SKILL.md 的 frontmatter 缺少 description（清单路由靠它判断何时加载，必填）",
                "content": "", "files": []}
    root_dir = (global_dir() if str(scope or "global") != "workspace"
                else workspace_dir(ws_root))
    if find_skill(ws_root, name):
        available = [x["name"] for x in list_skills(ws_root)]
        return {"ok": False, "action": "create", "name": name,
                "error": f"技能 {name} 已存在；模型无权覆盖既有技能，请换一个名称"
                         "（用户确认覆盖时请走技能面板）",
                "available": available, "content": "", "files": []}
    res = install_skill(root_dir, mode="text", name=name, content=content,
                        files=files or {},
                        scope="global" if root_dir == global_dir() else "workspace")
    if not res.get("ok"):
        res["action"] = "create"
        return res
    res["action"] = "create"
    res["note"] = ("技能已创建并启用，下一轮 load_skill 清单中可见；"
                   "建议正文里带「自检」一节，写一条可运行的最小验证命令")
    return res


# ---------------------------------------------------------------- 安装 / 删除
def _collect_text(content: str, files: dict | None) -> tuple[list[tuple[str, bytes]], str]:
    if len(content or "") > MAX_PASTE_CHARS:
        return [], f"SKILL.md 内容过长（上限 {MAX_PASTE_CHARS} 字符）"
    entries: list[tuple[str, bytes]] = [(SKILL_FILE, (content or "").encode("utf-8"))]
    for rel, val in (files or {}).items():
        safe = _safe_rel(rel)
        if not safe:
            return [], f"附件路径非法：{rel}"
        if not isinstance(val, str):
            return [], f"附件 {rel} 必须是文本内容"
        entries.append((safe, val.encode("utf-8")))
    return entries, ""


def _collect_zip(zip_b64: str) -> tuple[list[tuple[str, bytes]], str]:
    try:
        raw = base64.b64decode(zip_b64 or "", validate=True)
    except (binascii.Error, ValueError):
        return [], "zip 内容不是合法的 base64"
    if not raw or len(raw) > MAX_SKILL_BYTES:
        return [], f"zip 包为空或超过 {MAX_SKILL_BYTES // 1024 // 1024}MB"
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            infos = zf.infolist()
            if not infos or len(infos) > MAX_FILES:
                return [], f"zip 内文件数为空或超过 {MAX_FILES}"
            total = sum(i.file_size for i in infos)
            if total > MAX_SKILL_BYTES:
                return [], f"解压后总大小超过 {MAX_SKILL_BYTES // 1024 // 1024}MB"
            # 压缩比异常（zip bomb）防护
            compressed = max(1, sum(max(1, i.compress_size) for i in infos))
            if total > 1024 * 1024 and total / compressed > 200:
                return [], "压缩比异常，疑似 zip bomb，已拒绝"
            entries: list[tuple[str, bytes]] = []
            for info in infos:
                mode = (info.external_attr >> 16) & 0o170000
                if mode == 0o120000:       # 符号链接
                    return [], f"zip 内不允许符号链接：{info.filename}"
                if info.is_dir():
                    continue
                safe = _safe_rel(info.filename)
                if not safe:
                    return [], f"zip 内路径非法：{info.filename}"
                if info.file_size > MAX_SKILL_BYTES:
                    return [], f"单个文件过大：{info.filename}"
                data = zf.read(info)
                entries.append((safe, data))
    except (zipfile.BadZipFile, OSError, RuntimeError, ValueError) as exc:
        return [], f"zip 解析失败：{exc}"
    # 市面常见的 zip 会把技能包在一层同名顶层目录里，剥掉这一层再找 SKILL.md
    tops = {p.split("/")[0] for p, _ in entries}
    if len(tops) == 1 and SKILL_FILE not in {p for p, _ in entries}:
        top = next(iter(tops))
        stripped = [(p[len(top) + 1:], d) for p, d in entries if p.startswith(top + "/")]
        if any(p == SKILL_FILE for p, _ in stripped):
            entries = stripped
    return entries, ""


def _collect_directory(src_dir: str) -> tuple[list[tuple[str, bytes]], str]:
    src = os.path.abspath(os.path.expanduser(str(src_dir or "")))
    if not src_dir or not os.path.isdir(src):
        return [], "本地目录不存在或不是文件夹"
    entries: list[tuple[str, bytes]] = []
    total = 0
    for cur, dirs, files in os.walk(src):
        dirs[:] = sorted(d for d in dirs
                         if not d.startswith(".") and d not in ("__pycache__", TRASH_DIR, ".git"))
        for fn in sorted(files):
            if fn.startswith("."):
                continue
            p = os.path.join(cur, fn)
            rel = os.path.relpath(p, src).replace("\\", "/")
            safe = _safe_rel(rel)
            if not safe:
                return [], f"目录内路径非法：{rel}"
            try:
                size = os.path.getsize(p)
                if not os.path.isfile(p):
                    continue
                with open(p, "rb") as f:
                    data = f.read()
            except OSError as exc:
                return [], f"读取 {rel} 失败：{exc}"
            total += size
            if total > MAX_SKILL_BYTES or len(entries) >= MAX_FILES:
                return [], "目录内容超过技能体积 / 文件数上限"
            entries.append((safe, data))
    return entries, ""


def _quarantine(root_dir: str, name: str) -> str:
    """把已有技能目录挪进 _trash（软删除，可人工恢复）。"""
    src = _skill_dir(root_dir, name)
    if not src or not os.path.isdir(src):
        return ""
    trash = os.path.join(root_dir, TRASH_DIR)
    os.makedirs(trash, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    dst = os.path.join(trash, f"{name}-{stamp}")
    n = 2
    while os.path.exists(dst):
        dst = os.path.join(trash, f"{name}-{stamp}_{n}")
        n += 1
    shutil.move(src, dst)
    return dst


def _existing_attachments(target: str) -> list[tuple[str, bytes]]:
    """列出已安装技能里的非 SKILL.md 文件（用于「只改 SKILL.md」时保留附件）。"""
    out: list[tuple[str, bytes]] = []
    for cur, dirs, files in os.walk(target):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for fn in sorted(files):
            if fn.startswith(".") or fn == SKILL_FILE:
                continue
            p = os.path.join(cur, fn)
            rel = os.path.relpath(p, target).replace("\\", "/")
            if not _safe_rel(rel) or not os.path.isfile(p):
                continue
            try:
                with open(p, "rb") as f:
                    out.append((rel, f.read(MAX_SKILL_BYTES + 1)))
            except OSError:
                continue
    return out


def install_skill(root_dir: str, *, mode: str = "text", name: str = "",
                  content: str = "", files: dict | None = None,
                  zip_b64: str = "", src_dir: str = "",
                  overwrite: bool = False, keep_files: bool = False,
                  scope: str = "workspace") -> dict:
    """安装 / 更新一个技能。返回 {ok, error, skill}。

    mode: text（粘贴 SKILL.md 文本）/ zip（base64 压缩包）/ directory（本地目录）。
    keep_files=True 时保留旧版本里的附件——面板「查看 / 编辑」只提交 SKILL.md，
    不加这个标记会把 references/ / scripts/ 一起丢掉。
    """
    if mode == "text":
        entries, err = _collect_text(content, files)
    elif mode == "zip":
        entries, err = _collect_zip(zip_b64)
    elif mode == "directory":
        entries, err = _collect_directory(src_dir)
    else:
        return {"ok": False, "error": f"未知安装方式：{mode}"}
    if err:
        return {"ok": False, "error": err}
    if not entries:
        return {"ok": False, "error": "技能文件列表为空"}
    md_map = {p: d for p, d in entries}
    if SKILL_FILE not in md_map:
        return {"ok": False, "error": f"技能包里缺少 {SKILL_FILE}"}
    md_text = md_map[SKILL_FILE].decode("utf-8", errors="replace")
    meta, _body = parse_skill_md(md_text)
    final_name = str(name or meta.get("name") or "").strip()
    if not _safe_name(final_name):
        return {"ok": False,
                "error": "技能名称不合法：请在 SKILL.md 的 frontmatter 写 name，"
                         "或手动填写（只允许字母/数字/下划线/点/连字符，1-64 字符）"}
    root_dir = ensure_root(root_dir)
    target = _skill_dir(root_dir, final_name)
    if not target:
        return {"ok": False, "error": "技能目录路径非法"}
    if os.path.exists(target) and not overwrite:
        return {"ok": False, "error": f"技能 {final_name} 已存在，勾选「覆盖」后再安装",
                "conflict": True}
    if keep_files and os.path.isdir(target):
        present = {p for p, _ in entries}
        for rel, data in _existing_attachments(target):
            if rel not in present and len(entries) < MAX_FILES:
                entries.append((rel, data))
    if len(entries) > MAX_FILES:
        return {"ok": False, "error": f"技能文件数超过 {MAX_FILES}"}
    if sum(len(d) for _, d in entries) > MAX_SKILL_BYTES:
        return {"ok": False, "error": "技能总体积超过上限"}

    # 先写暂存目录，全部成功后再原子替换；旧版本（若有）先软删除留备份
    staging = os.path.join(root_dir, f".staging-{final_name}-{time.time_ns()}")
    try:
        os.makedirs(staging, exist_ok=False)
        for rel, data in entries:
            safe = _safe_rel(rel)
            p = _target_path(staging, safe or "")
            if not safe or not p:
                raise ValueError(f"技能包内路径非法：{rel}")
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "wb") as f:
                f.write(data)
        if os.path.exists(target):
            _quarantine(root_dir, final_name)
        os.replace(staging, target)
    except (OSError, ValueError) as exc:
        shutil.rmtree(staging, ignore_errors=True)
        return {"ok": False, "error": f"写入技能失败：{exc}"}
    e = _entry(root_dir, scope, final_name)
    return {"ok": True, "error": "", "skill": public_entry(e) if e else {"name": final_name}}


def set_enabled(root_dir: str, name: str, enabled: bool) -> dict:
    d = _skill_dir(root_dir, name)
    if not d or not os.path.isdir(d):
        return {"ok": False, "error": f"技能不存在：{name}"}
    mark = os.path.join(d, DISABLED_MARK)
    try:
        if enabled:
            if os.path.exists(mark):
                os.remove(mark)
        else:
            with open(mark, "w", encoding="utf-8") as f:
                f.write("disabled by dsone skills panel\n")
    except OSError as exc:
        return {"ok": False, "error": f"切换启用状态失败：{exc}"}
    return {"ok": True, "name": name, "enabled": bool(enabled)}


def delete_skill(root_dir: str, name: str) -> dict:
    d = _skill_dir(root_dir, name)
    if not d or not os.path.isdir(d):
        return {"ok": False, "error": f"技能不存在：{name}"}
    try:
        dst = _quarantine(root_dir, name)
    except OSError as exc:
        return {"ok": False, "error": f"移除失败：{exc}"}
    return {"ok": True, "name": name, "trash": dst,
            "note": "已移入技能目录的 _trash/ 回收区，可人工恢复；未做永久删除"}


def read_content(root_dir: str, name: str, file: str | None = None) -> dict:
    """面板预览：读 SKILL.md 原文或某个附件文本。"""
    d = _skill_dir(root_dir, name)
    if not d or not os.path.isdir(d):
        return {"ok": False, "error": f"技能不存在：{name}"}
    rel = _safe_rel(file) if file else SKILL_FILE
    p = _target_path(d, rel or "")
    if not rel or not p or not os.path.isfile(p):
        return {"ok": False, "error": f"文件不存在或路径非法：{file or SKILL_FILE}"}
    text, err = _read_text(p)
    if text is None:
        return {"ok": False, "error": err}
    return {"ok": True, "name": name, "file": rel, "content": text,
            "truncated": len(text) > MAX_PASTE_CHARS}


# ---------------------------------------------------------------- 技能模板
SKILL_TEMPLATE = """---
name: my-skill
description: 一句话说明这个技能什么时候该用（会展示在「可用 Skills」清单里）
---

# my-skill

## 适用场景
描述哪些任务应该加载本技能。

## 操作步骤
1. 第一步……
2. 第二步……

## 注意事项
- 需要读取配套资料时，把文件放在本目录下，用 load_skill 的 file 参数读取。

## 自检
- 一条可运行的最小验证命令（如 `python scripts/check.py`），确认技能依赖可用。
"""


def template() -> str:
    return SKILL_TEMPLATE


def summary_for_log(skills: list[dict]) -> str:
    """给日志用的紧凑摘要（不进 prompt）。"""
    return json.dumps([{"name": e["name"], "scope": e["scope"],
                        "enabled": e["enabled"]} for e in skills], ensure_ascii=False)
