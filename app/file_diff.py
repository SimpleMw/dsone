"""
文件改动 diff 旁路 + run_bash 命令意图分类。

设计要点（改动前务必读）：
  1. 本模块**不参与工具 schema，也不进模型上下文**。它只产出一条独立的
     ``file_diff`` SSE 事件，给前端渲染"这一轮改了哪些文件、改了什么"。
     如果把 diff 塞进 ``tool_result.result``，那份 JSON 是要回喂给模型的
     （agent_loop 里 role=tool 的 content），token 会暴涨且前缀缓存白做。
  2. 快照按**整轮 dispatch 一次**，不是 per-call：一轮里多个 run_bash 是
     并发线程执行的，各自前后快照会互相污染、把别人的改动算到自己头上。
  3. 排除 .dsone（会话/上下文/痕迹都在这里，刷新回放时不该显示成"模型改了
     文件"）、版本库、缓存与常见大目录；对文件数 / 单文件大小 / 总读盘量
     三重限额，避免扫整个磁盘把 SSE 撑爆。
  4. **范围外文件靠命令解析兜底**：模型经常写 ``~/Desktop/x.txt`` 这种不在
     工作空间根里的路径，光扫根是抓不到的。``extract_target_paths`` 从本轮
     bash 命令里提取目标文件 / cd 目录，作为 extra_files / extra_dirs 定点
     跟踪（非递归，不扫整个磁盘）。解析只是"候选"，判错最多多 stat 几个
     不存在的文件，不会误报改动。
  5. classify_command 是**启发式、仅用于展示**：判错不影响执行，只影响工具
     卡片上的小标签。所以规则宁可保守（拿不准归 exec），也不做严格语法解析。
"""
from __future__ import annotations

import difflib
import os
import re
import threading
import time
from fnmatch import fnmatch
from typing import Iterable

# ---- 扫描限额 ------------------------------------------------------------
MAX_FILES = 3000             # 单次快照最多跟踪的文件数
MAX_FILE_BYTES = 200 * 1024  # 单文件超过就不读正文（只记 new/deleted/（大文件））
MAX_TOTAL_BYTES = 4 * 1024 * 1024   # 单次快照读盘总量上限
MAX_HUNK_LINES = 120         # 单文件最多展示的 diff 行数
MAX_DIFF_CHARS = 24000       # 单轮事件里所有 diff 正文的字符上限
CONTEXT_LINES = 3            # unified_diff 上下文行数
MAX_EXTRA_FILES = 200        # 命令解析出的定点文件上限（跨轮累积）
MAX_EXTRA_DIRS = 12          # 命令解析出的定点目录上限（非递归扫描）

# .dsone 数据目录里的内部元数据：server 每收到一次 SSE 事件都会写它们，
# 若不排除，多轮工具循环里每一轮都会冒出一张"模型改了 agent-history.json"
# 的假 diff 卡片。只排除已知文件名，用户在会话目录里生成的产物仍会展示。
INTERNAL_NAMES = {
    ".workspace.json", "context.json", "agent-history.json",
    "context-summary.json", "registry.json", "settings.json",
}

EXCLUDE_DIRS = {
    ".dsone", ".git", ".hg", ".svn", "__pycache__", "node_modules",
    ".venv", "venv", "env", "dist", "build", ".idea", ".vscode",
    ".pytest_cache", ".mypy_cache", ".tox", "site-packages",
    "target", "vendor", ".next", ".cache",
}

EXCLUDE_SUFFIXES = (
    ".pyc", ".pyo", ".so", ".dll", ".exe", ".bin", ".o", ".a", ".lib",
    ".zip", ".gz", ".tar", ".7z", ".rar", ".jar", ".class",
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp", ".pdf",
    ".mp3", ".mp4", ".wav", ".avi", ".mkv", ".mov",
    ".woff", ".woff2", ".ttf", ".otf", ".eot",
    ".db", ".sqlite", ".sqlite3", ".parquet", ".gguf", ".safetensors",
    ".lock", ".log",
)

# 这些文件即便后缀是文本也不跟踪（项目自身运行痕迹 / 大 profile 目录）
EXCLUDE_GLOBS = ("_cdp_profile*", "*.min.js", "*.min.css", "*.map")


def _is_excluded_dir(name: str) -> bool:
    if name in EXCLUDE_DIRS:
        return True
    return name.startswith("_cdp_profile")


def _is_excluded_file(name: str) -> bool:
    low = name.lower()
    if low.endswith(EXCLUDE_SUFFIXES):
        return True
    return any(fnmatch(low, pat) for pat in EXCLUDE_GLOBS)


def _is_internal(path: str) -> bool:
    """是否 dsone 自己的元数据文件（位于数据目录 .dsone 之下）。"""
    parts = os.path.normpath(path).replace("\\", "/").lower().split("/")
    if ".dsone" not in parts[:-1]:
        return False
    return os.path.basename(path).lower() in INTERNAL_NAMES


# ---- 从 shell 命令解析"可能被写的文件" ------------------------------------
# 只用于扩大快照覆盖面，不参与执行，也不参与工具协议。解析宁可多候选、
# 不可漏：多候选只是多几次 stat，漏了就看不到 diff。
_QUOTED_RE = re.compile(r'"([^"]*)"|\'([^\']*)\'')
_REDIRECT_TARGET_RE = re.compile(r"(?:^|\s)(?:\d?&?>>?)\s*([^\s|&;]+)")
_CD_RE = re.compile(
    r"(?:^|[;&|]\s*|\s)cd\s+(?:\"([^\"]+)\"|'([^']+)'|([^\s;|&]+))")
_DRIVE_RE = re.compile(r"^/([a-zA-Z])/(.+)$")   # Git Bash 的 /c/Users/...
_EXT_RE = re.compile(r"\.[A-Za-z0-9]{1,8}$")
_BAD_PREFIXES = ("/dev/", "/proc/", "/sys/", "http://", "https://", "&")


def _looks_like_path(token: str) -> bool:
    """粗筛：真正的路径，而不是 printf 的内容、命令参数、glob。"""
    t = token.strip()
    if not t or t.startswith("-"):
        return False
    if t.startswith(("~", "$HOME", "${HOME}")):
        return True
    if any(ch in t for ch in "*?$\n"):
        # `$` 排除命令替换 / 变量；glob 交给 shell 展开，不预先跟踪
        return False
    if "/" in t:
        return True
    if "\\" in t and (":" in t or _EXT_RE.search(t)):
        return True
    return bool(_EXT_RE.search(t))


def _normalize_path(token: str, cwd: str) -> str | None:
    """把命令里的路径片段归一化为本机绝对路径（允许目标尚不存在）。"""
    t = (token or "").strip().strip("\"'")
    t = re.sub(r"^\d?&?>+", "", t).strip()   # 剥掉 > / >> / 2> 前缀
    if not t or t.startswith(_BAD_PREFIXES) or not _looks_like_path(t):
        return None
    if t.startswith("~"):
        t = os.path.expanduser("~") + t[1:]
    elif t.startswith("${HOME}"):
        t = os.path.expanduser("~") + t[len("${HOME}"):]
    elif t.startswith("$HOME"):
        t = os.path.expanduser("~") + t[len("$HOME"):]
    else:
        m = _DRIVE_RE.match(t)
        if m:
            t = m.group(1).upper() + ":/" + m.group(2)
    t = t.replace("\\", "/")
    if not os.path.isabs(t):
        t = os.path.join(cwd.replace("\\", "/"), t)
    try:
        return os.path.normpath(t)
    except (OSError, ValueError):
        return None


def _consider(path: str | None, files: set[str], dirs: set[str]) -> None:
    """候选落盘：只有父目录真实存在才跟踪（否则大概率是解析错了）。"""
    if not path:
        return
    parent = os.path.dirname(path)
    if not parent or not os.path.isdir(parent):
        return
    if os.path.isdir(path):
        dirs.add(path)
    else:
        files.add(path)   # 已存在或本轮即将新建的文件


def extract_target_paths(commands, cwd: str | None) -> tuple[set[str], set[str]]:
    """从一批 shell 命令里提取定点跟踪的 (文件, 目录)。

    覆盖：引号里的路径（含 ``python -c "open('x.txt','w')"``）、重定向目标、
    ``cd`` 目标目录、以及命令里出现的 ``~/`` / ``/c/`` / ``C:/`` / 带斜杠的
    相对路径。目录只做**非递归**扫描，文件只做定点 stat，不会去扫整个磁盘。
    """
    base = os.path.abspath(str(cwd or os.getcwd()))
    files: set[str] = set()
    dirs: set[str] = set()
    for command in commands or ():
        text = str(command or "")
        for m in _QUOTED_RE.finditer(text):
            _consider(_normalize_path(m.group(1) or m.group(2) or "", base),
                      files, dirs)
        for m in _REDIRECT_TARGET_RE.finditer(text):
            _consider(_normalize_path(m.group(1), base), files, dirs)
        for m in _CD_RE.finditer(text):
            p = _normalize_path(m.group(1) or m.group(2) or m.group(3) or "", base)
            if p and os.path.isdir(p):
                dirs.add(p)
        for tok in re.findall(r"[^\s\"';|&<>]+", text):
            if "/" not in tok and "\\" not in tok:
                continue
            _consider(_normalize_path(tok, base), files, dirs)
    return files, dirs


def resolve_roots(cwd: str | None, bash_cfg: dict | None) -> list[str]:
    """算出快照要覆盖的根目录（去重、去掉被别的根包含的嵌套根）。

    ``cwd`` 是命令执行目录（会话目录），``bash_cfg`` 里的 ``_diff_roots``
    由 server 注入工作空间根；``_diff_extra_roots`` 来自独立配置
    ``tools.bash.diff_roots``（旧版没有该字段时回落 ``allowed_roots`` 兼容）。
    写边界与 diff 扫描根已拆开，不再靠同一个字段表达两种语义。

    输出顺序有讲究：**内部根（会话目录 / 工作空间根）排在最前**。
    allowed_roots 常是 D:/work 这种大目录，若先扫会吃满全局文件限额，
    把真正被改的会话目录挤出去（take_snapshot 有每根限额兜底，但先扫
    小范围仍然更准）。范围外的路径由 extract_target_paths 定点补上。
    """
    cfg = bash_cfg or {}
    internal = ([str(cwd)] if cwd else []) + [
        str(r) for r in (cfg.get("_diff_roots") or []) if r]
    extra = [str(r) for r in (cfg.get("_diff_extra_roots")
                              or cfg.get("allowed_roots") or []) if r]
    raw = [(r, 0) for r in internal] + [(r, 1) for r in extra]

    seen: dict[str, int] = {}
    for r, pri in raw:
        try:
            p = os.path.realpath(r)
        except (OSError, ValueError):
            continue
        if os.path.isdir(p):
            seen[p] = min(seen.get(p, 99), pri)
    # 去掉被其他根包含的：如 cwd=<root>/.dsone/sessions/<sid> 与 root=<root>
    by_len = sorted(seen, key=len)
    outer: list[str] = []
    for p in by_len:
        if not any(p == q or p.startswith(q + os.sep) for q in outer):
            outer.append(p)
    outer.sort(key=lambda p: (seen.get(p, 1), len(p)))
    return outer


def _read_text_ex(path: str) -> tuple[str | None, str]:
    """读文本，返回 ``(正文, 未取到正文的原因)``；成功时原因为空串。

    原因细分很重要：旧实现把所有 None 都笼统显示成"二进制或超过大小上限"，
    实际最常见的是扫描预算耗尽——一个 9 字节的 txt 也会被说成二进制文件。
    """
    try:
        size = os.path.getsize(path)
        if size > MAX_FILE_BYTES:
            return None, "too_large"
        with open(path, "rb") as f:
            raw = f.read(MAX_FILE_BYTES + 1)
        if b"\x00" in raw[:8192]:
            return None, "binary"
        return raw.decode("utf-8", errors="replace"), ""
    except (OSError, ValueError):
        return None, "read_error"


def _read_text(path: str) -> str | None:
    """兼容旧调用：只要正文。"""
    return _read_text_ex(path)[0]


def take_snapshot(roots: Iterable[str], previous: dict[str, dict] | None = None,
                  extra_files: Iterable[str] = (),
                  extra_dirs: Iterable[str] = ()) -> dict[str, dict]:
    """扫描根目录 + 定点路径，得到 ``{绝对路径: {"sig", "text", "why"}}``。

    ``previous`` 是上一次快照：签名没变的文件直接复用已读正文，不再读盘。
    ``extra_files`` / ``extra_dirs`` 来自命令解析，是**模型这轮真正碰过的
    文件**，必须最先读、且不受根扫描预算挤占——否则 allowed_roots 里
    D:/work 之类的大目录会把读盘预算吃光，导致一个小 txt 也被判成
    "二进制或大文件"。
    """
    out: dict[str, dict] = {}
    prev = previous or {}
    root_list = list(roots)
    # 文件数：根扫描留 80%，剩下 20% 给定点路径；每个根均分份额。
    root_cap = int(MAX_FILES * 0.8)
    per_root_cap = max(1, root_cap // max(1, len(root_list)))
    # 读盘字节数：每个根独立预算，避免排在前面的大根独占全部额度。
    per_root_bytes = max(1, MAX_TOTAL_BYTES // max(1, len(root_list)))

    def add_file(path: str, *, budget: list[int] | None = None,
                 priority: bool = False) -> None:
        name = os.path.basename(path)
        if path in out or _is_excluded_file(name) or _is_internal(path):
            return
        if len(out) >= MAX_FILES:
            return
        try:
            st = os.stat(path)
        except OSError:
            return          # 尚不存在（本轮新建）或已删除
        if not os.path.isfile(path):
            return
        sig = (st.st_mtime_ns, st.st_size)
        old = prev.get(path)
        if old is not None and old.get("sig") == sig:
            text, why = old.get("text"), old.get("why") or ""
        elif st.st_size > MAX_FILE_BYTES:
            text, why = None, "too_large"
        elif not priority and budget is not None and budget[0] >= per_root_bytes:
            text, why = None, "budget"
        else:
            text, why = _read_text_ex(path)
            if text is not None and budget is not None:
                budget[0] += st.st_size
        out[path] = {"sig": sig, "text": text, "why": why}

    # 1) 定点路径优先读：模型实际改的文件绝不能被预算挤掉
    for path in sorted(extra_files)[:MAX_EXTRA_FILES]:
        add_file(path, priority=True)
    for d in sorted(extra_dirs)[:MAX_EXTRA_DIRS]:
        try:
            names = sorted(os.listdir(d))
        except OSError:
            continue
        for name in names:
            if len(out) >= MAX_FILES:
                break
            add_file(os.path.join(d, name), priority=True)

    # 2) 根扫描：每个根单独的文件数与字节数配额
    for root in root_list:
        used = 0
        budget = [0]
        if len(out) >= root_cap:
            break
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(
                d for d in dirnames if not _is_excluded_dir(d)
            )
            for name in sorted(filenames):
                if used >= per_root_cap or len(out) >= root_cap:
                    break
                add_file(os.path.join(dirpath, name), budget=budget)
                used += 1
            if used >= per_root_cap or len(out) >= root_cap:
                break
    return out


_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def _diff_lines(before: str, after: str) -> tuple[list[dict], int, int, bool]:
    """把 unified_diff 转成前端可直接渲染的行数组，返回 (行, +数, -数, 是否截断)。"""
    gen = difflib.unified_diff(
        before.splitlines(), after.splitlines(),
        fromfile="before", tofile="after", n=CONTEXT_LINES, lineterm="",
    )
    rows: list[dict] = []
    added = removed = 0
    old_no = new_no = 0
    truncated = False
    for raw in gen:
        if len(rows) >= MAX_HUNK_LINES:
            truncated = True
            break
        if raw.startswith(("---", "+++")):
            continue
        m = _HUNK_RE.match(raw)
        if m:
            old_no, new_no = int(m.group(1)), int(m.group(2))
            rows.append({"t": "hunk", "o": None, "n": None, "s": raw})
            continue
        if not raw:
            rows.append({"t": "ctx", "o": old_no, "n": new_no, "s": ""})
            old_no += 1
            new_no += 1
            continue
        tag, text = raw[0], raw[1:]
        if tag == "+":
            added += 1
            rows.append({"t": "add", "o": None, "n": new_no, "s": text})
            new_no += 1
        elif tag == "-":
            removed += 1
            rows.append({"t": "del", "o": old_no, "n": None, "s": text})
            old_no += 1
        elif tag == " ":
            rows.append({"t": "ctx", "o": old_no, "n": new_no, "s": text})
            old_no += 1
            new_no += 1
        else:
            rows.append({"t": "ctx", "o": old_no, "n": new_no, "s": raw})
    return rows, added, removed, truncated


def _whole_file_rows(text: str | None, sign: str) -> tuple[list[dict], int, int, bool]:
    """新建 / 删除文件：整份内容当作全加或全减。"""
    if text is None:
        return [], 0, 0, False
    lines = text.splitlines()
    truncated = len(lines) > MAX_HUNK_LINES
    rows = [
        {"t": "add" if sign == "+" else "del",
         "o": None if sign == "+" else i + 1,
         "n": i + 1 if sign == "+" else None,
         "s": line}
        for i, line in enumerate(lines[:MAX_HUNK_LINES])
    ]
    n = min(len(lines), MAX_HUNK_LINES)
    return rows, (n if sign == "+" else 0), (n if sign == "-" else 0), truncated


def diff_snapshots(before: dict[str, dict], after: dict[str, dict],
                   roots: Iterable[str]) -> list[dict]:
    """对比两次快照，产出按路径排序的改动列表（供 file_diff 事件）。"""
    root_list = list(roots)

    def rel(path: str) -> str:
        try:
            p = os.path.realpath(path)
        except (OSError, ValueError):
            p = path
        for r in root_list:
            try:
                rr = os.path.realpath(r)
                if p.startswith(rr + os.sep):
                    return os.path.relpath(p, rr).replace("\\", "/")
            except (OSError, ValueError):
                continue
        # 范围外的定点文件（桌面 / 临时目录等）：显示 ~/... 或完整路径，
        # 不要只剩一个 basename，否则看不出改的是哪个文件。
        try:
            home = os.path.realpath(os.path.expanduser("~"))
            if p.startswith(home + os.sep):
                return "~/" + os.path.relpath(p, home).replace("\\", "/")
        except (OSError, ValueError):
            pass
        return p.replace("\\", "/")

    changes: list[dict] = []
    budget = [MAX_DIFF_CHARS]

    def push(item: dict) -> None:
        # 按剩余字符预算逐行裁剪：一轮里若同时改了十几个文件，不能让
        # 最后一个文件把整条 SSE 撑到几十 KB。
        kept: list[dict] = []
        for row in item["lines"]:
            cost = len(row.get("s") or "")
            if cost > budget[0] and kept:
                item["truncated"] = True
                break
            kept.append(row)
            budget[0] = max(0, budget[0] - cost)
        item["lines"] = kept
        changes.append(item)

    for path in sorted(set(before) | set(after)):
        b, a = before.get(path), after.get(path)
        if b is not None and a is not None and b["sig"] == a["sig"]:
            continue
        if b is None:
            rows, add, rem, trunc = _whole_file_rows(a.get("text") if a else None, "+")
            opaque = a is not None and a.get("text") is None
            push({"path": rel(path), "status": "added", "added": add, "removed": 0,
                  "lines": rows, "truncated": trunc, "opaque": opaque,
                  "opaque_reason": (((a or {}).get("why") or "unknown")
                                    if opaque else "")})
        elif a is None:
            rows, add, rem, trunc = _whole_file_rows(b.get("text"), "-")
            opaque = b.get("text") is None
            push({"path": rel(path), "status": "deleted", "added": 0, "removed": rem,
                  "lines": rows, "truncated": trunc, "opaque": opaque,
                  "opaque_reason": ((b.get("why") or "unknown")
                                    if opaque else "")})
        else:
            bt, at = b.get("text"), a.get("text")
            if bt is None or at is None:
                why = ((b if bt is None else a).get("why") or "unknown")
                push({"path": rel(path), "status": "modified", "added": 0, "removed": 0,
                      "lines": [], "truncated": False, "opaque": True,
                      "opaque_reason": why})
            else:
                rows, add, rem, trunc = _diff_lines(bt, at)
                if rows:
                    push({"path": rel(path), "status": "modified",
                          "added": add, "removed": rem, "lines": rows,
                          "truncated": trunc, "opaque": False,
                          "opaque_reason": ""})
    return changes


# ---- run_bash 命令意图分类（展示用启发式） --------------------------------
_WRITE_TOKENS = (
    "tee ", "sed -i", "sed --in-place", "perl -pi", "perl -i", "cp ", "mv ",
    "rm ", "rmdir ", "mkdir ", "touch ", "ln ", "chmod ", "chown ",
    "truncate ", "patch ", "apply_patch", "git apply", "git checkout --",
    "git add ", "git commit", "git rm ", "git mv ", "install -",
    "npm install", "yarn add", "pip install", "poetry add",
)
_WRITE_IN_PY = ("open(", "write_text", "write_bytes", ".write(", ".dump(",
                "shutil.copy", "shutil.move", "os.remove", "os.rename",
                "json.dump", "to_csv", "savefig", "mkdir(")
_READ_TOKENS = (
    "ls", "dir", "cat ", "head ", "tail ", "less ", "more ", "grep", "rg ",
    "find ", "wc ", "pwd", "which ", "type ", "stat ", "file ", "tree ",
    "du ", "df ", "echo ", "printf ", "awk ", "sed -n", "xxd ", "od ",
    "git status", "git diff", "git log", "git show", "git blame", "git ls-files",
)
_EXEC_TOKENS = (
    "python", "node ", "npm ", "npx ", "yarn ", "pip ", "pytest", "unittest",
    "bash ", "sh ", "./", ".\\", "make", "cmake", "cargo ", "go ", "java ",
    "javac", "gcc", "g++", "clang", "curl ", "wget ", "git clone",
    "docker ", "ffmpeg ", "uv ", "poetry ", "ruby ", "perl ", "php ",
)

# 重定向：> / >> / 2> / &> —— 但 2>/dev/null 只是丢弃 stderr，不算改文件
_REDIRECT_RE = re.compile(r"(?:^|[^0-9])(?:&?>>?|2>>?)\s*(?!\s*/dev/null)(?!\s*&)")


_READ_HEADS = {
    "ls", "dir", "cat", "head", "tail", "less", "more", "grep", "rg",
    "find", "wc", "pwd", "which", "type", "stat", "file", "tree", "du",
    "df", "echo", "printf", "awk", "xxd", "od", "sort", "uniq", "cut",
}
_GIT_READ = ("git status", "git diff", "git log", "git show",
             "git blame", "git ls-files")


def classify_command(command: str) -> str:
    """把一条 shell 命令归成 read / write / exec / other（仅用于 UI 标签）。

    多段命令（``;`` / ``&&`` / ``|``）取"最强"那段的类别：
    write > exec > read。拿不准一律归 exec，这样快照不会被漏做。
    """
    if not command or not command.strip():
        return "other"
    low = command.strip().lower()
    parts = re.split(r"\s*(?:&&|\|\||;|\|)\s*", low)
    rank = {"other": 0, "read": 1, "exec": 2, "write": 3}
    best = "other"
    for part in parts:
        p = part.strip()
        if not p:
            continue
        words = p.split()
        head = words[0].lstrip("./\\") if words else ""
        has_redirect = bool(_REDIRECT_RE.search(p))
        if has_redirect or any(tok in p for tok in _WRITE_TOKENS) \
                or ((" -c " in p or p.startswith(("python -c", "python3 -c")))
                    and any(sig in p for sig in _WRITE_IN_PY)):
            kind = "write"
        elif head in _READ_HEADS or (head == "git" and p.startswith(_GIT_READ)):
            kind = "read"
        elif p.startswith("./") or any(tok in p for tok in _EXEC_TOKENS):
            kind = "exec"
        else:
            kind = "exec"   # 拿不准：保守归 exec，保证这一轮会做快照
        if rank[kind] > rank[best]:
            best = kind
    return best


KIND_LABELS = {
    "read": "读取", "write": "修改", "exec": "执行", "other": "命令",
}


# ---- 并行子任务去重 ------------------------------------------------------
# run_tasks 的同组子任务并发跑，各自维护独立快照；两条子任务的快照窗口一旦
# 重叠，同一处文件改动会被捕获两次，前端两个分栏会显示一模一样的 diff。
# 这里按 (路径, diff 内容指纹) 做 60 秒去重，先到达的那条负责展示。
# 只解决"重复"，不做精确归属——归属需要给文件加锁，会毁掉子任务并行度。
_seen_lock = threading.Lock()
_seen: dict[tuple, float] = {}
_SEEN_TTL = 60.0


def claim_changes(changes: list[dict]) -> list[dict]:
    """过滤掉本次请求里已被其它并行事件报告过的同一处改动。"""
    now = time.monotonic()
    out: list[dict] = []
    with _seen_lock:
        if len(_seen) > 400:
            for k in [k for k, t in _seen.items() if now - t > _SEEN_TTL]:
                del _seen[k]
        for c in changes:
            key = (c.get("path"), c.get("status"),
                   tuple((r.get("t"), r.get("s")) for r in c.get("lines", [])))
            if _seen.get(key, 0.0) > now - _SEEN_TTL:
                continue
            _seen[key] = now
            out.append(c)
    return out
