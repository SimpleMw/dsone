"""文件系统权限模型（对齐 Claude Code 的 permissions / sandbox.filesystem）。

设计要点
--------
旧实现是「正则扫命令里的所有绝对路径 → 任一不在白名单就整条拒绝」，问题有三：
  1. 工作空间根没进白名单（隐式根只有 cwd=会话目录），子目录反而不可写；
  2. 只读引用（JDK / Maven / cp 的源）被当成写目标，误伤整条命令；
  3. 相对路径 / ``~`` / ``$HOME`` 完全不检查，能写穿出工作空间。

这里改成 Claude Code 那套「以工作空间为边界」的模型：

  * **工作空间根及其子树自动可写**：不需要用户再把子目录一个个加进白名单；
  * **额外目录显式授权**：``permissions.additionalDirectories``（旧名
    ``tools.bash.allowed_roots`` 继续兼容），目录自动覆盖其所有子孙；
  * **读写分离**：只校验「写目标」，只读引用默认放行；另有
    ``filesystem.denyWrite / denyRead / allowRead / allowWrite``；
  * **规则优先级 deny > ask > allow**，规则形如 ``Bash(git status:*)``、
    ``Read(./.env)``、``Write(src/**)``；
  * **权限模式** ``defaultMode``：``manual`` / ``acceptEdits`` / ``dontAsk`` /
    ``bypassPermissions``；越界时按模式决定「询问 / 拒绝 / 放行」；
  * **询问通道**：``ApprovalBroker`` 生成一次性 token，推 SSE 等用户决定。

边界说明（重要）：这是**应用层字符串预检**，不是 OS 级沙箱。Claude Code 的
sandbox 依赖 bubblewrap / sandbox-exec，官方明确「原生 Windows 无法运行」。所以
本模块只防模型误操作，不防恶意绕过；动态构造的路径（``python -c "open(...)"``、
变量展开、glob）无法静态解析，需要 OS 级隔离时请配合低权限进程 / 容器。
"""
from __future__ import annotations

import fnmatch
import os
import re
import shlex
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

from . import bash_sandbox

# ---------------------------------------------------------------- 常量 / 默认值

DEFAULT_MODE = "acceptEdits"
VALID_MODES = ("manual", "acceptEdits", "dontAsk", "bypassPermissions")
# 不透明命令 / 读侧越界的处理档位
VALID_SECURITY_MODES = ("off", "log", "ask", "deny")

# config.json 顶层 ``permissions`` 段的默认值。
# 字段命名对齐 Claude Code：
#   permissions.defaultMode / additionalDirectories / allow / ask / deny
#   sandbox.filesystem.allowWrite / denyWrite / denyRead / allowRead
# 这里把 sandbox.filesystem 收进 permissions.filesystem，减少一层配置与一套 API。
DEFAULT_PERMISSIONS: dict[str, Any] = {
    "defaultMode": DEFAULT_MODE,
    "additionalDirectories": [],
    "allow": [],
    "ask": [],
    "deny": [],
    "filesystem": {
        "allowWrite": [],
        "denyWrite": [],
        "denyRead": [],
        "allowRead": [],
        # 读侧边界：off / log（默认，只记审计）/ ask / deny。
        # 只读引用（JDK / Maven / cp 源）本来就常在工作空间外，默认不能硬拦，
        # 但需要严格模式时把 readMode 设成 deny，用 readRoots 放行系统工具目录。
        "readMode": "log",
        "readRoots": [],
    },
    # 不透明命令：首词是解释器 / 包管理器 / 下载器 / VCS 时，整段代码或参数
    # 是单个 shlex token，无法静态解析写目标。按 mode 记日志 / 审批 / 拒绝。
    # 库默认 log（保持老行为、不打断脚本调用）；实际部署在 config.json 里设 ask。
    "opaqueCommands": {
        "mode": "log", "extra": [], "exempt": [], "audit": True,
    },
    "approval_timeout_seconds": 300,
}

# 写类命令 -> 哪些操作数算写目标。
# "last"：最后一个非选项操作数（cp / mv 的目标）；"all"：所有非选项操作数。
# echo / cat / printf 本身不写，靠重定向识别；python -c 里的 open() 无法静态解析，
# 现在由下面的「不透明命令分类」兜住，不再只靠这张字面命令表。
_WRITE_COMMANDS: dict[str, str] = {
    "cp": "last", "mv": "last", "install": "last", "ln": "last",
    "tee": "all", "touch": "all", "mkdir": "all", "rmdir": "all",
    "rm": "all", "unlink": "all", "truncate": "all", "sed": "all",
    "dd": "all", "rename": "last",
}

# 不透明命令：能执行任意代码 / 往任意位置写盘 / 走网络，路径提取对它们无效。
_OPAQUE_COMMANDS = {
    "python", "python3", "pythonw", "pypy", "node", "nodejs", "deno", "bun",
    "perl", "php", "ruby", "lua", "java", "javac", "scala", "kotlin",
    "bash", "sh", "zsh", "fish", "dash", "cmd", "pwsh", "powershell",
    "pip", "pip3", "conda", "mamba", "uv", "poetry", "npm", "npx", "pnpm",
    "yarn", "gem", "bundle", "cargo", "go", "mvn", "gradle", "make", "cmake",
    "msbuild", "dotnet", "docker", "podman", "kubectl", "terraform",
    "apt", "apt-get", "yum", "dnf", "brew", "choco", "winget",
    "curl", "wget", "nc", "ncat", "netcat", "ssh", "scp", "rsync", "ftp",
    "git", "svn", "hg", "tar", "unzip", "zip", "7z", "gzip", "mysql",
    "psql", "sqlite3", "redis-cli", "openssl", "eval", "xargs",
}
# 只读子命令白名单：避免 `git status` / `python --version` 这类纯查询也被弹审批。
_OPAQUE_READONLY: dict[str, set[str]] = {
    "git": {"status", "diff", "log", "show", "branch", "remote", "rev-parse",
            "ls-files", "describe", "tag", "config", "stash", "blame",
            "grep", "cat-file", "rev-list", "--version"},
    "pip": {"list", "show", "freeze", "check", "--version", "-v"},
    "pip3": {"list", "show", "freeze", "check", "--version", "-v"},
    "npm": {"list", "ls", "view", "info", "--version", "-v"},
    "npx": {"--version", "-v"},
    "conda": {"list", "info", "--version", "-v"},
    "mvn": {"-v", "--version"},
    "gradle": {"-v", "--version"},
    "docker": {"ps", "images", "version", "info", "logs"},
    "go": {"version", "env"},
    "java": {"-version", "--version"},
    "node": {"--version", "-v"},
    "python": {"--version", "-v", "-V"},
    "python3": {"--version", "-v", "-V"},
    "curl": {"--version", "-V"},
    "wget": {"--version", "-V"},
    "bash": {"--version"},
    "sh": {"--version"},
    "ssh": {"-V"},
    "rsync": {"--version"},
}
# 包装器：剥掉后再看真正的首词；timeout 5 / nice -n 5 的数值参数一并跳过。
_OPAQUE_WRAPPERS = {"nohup", "env", "sudo", "timeout", "nice", "time",
                    "command", "builtin", "setsid", "exec"}
_NUMERIC_ARG_RE = re.compile(r"^-{1,2}\d+(?:\.\d+)?[smhd]?$|^-n\d+$")
# 动态路径：$VAR / ${…} / `cmd` / $(cmd) / glob——写目标无法静态解析。
_DYNAMIC_PATH_RE = re.compile(r"[$\x60*?]")
# here-doc 引入行（只认带引号的定界符：shell 不会展开其中内容，正文是纯数据）。
# 形如 <<'EOF' / << "EOF" / <<- 'EOF'；裸 <<EOF 会被 shell 做变量/命令替换，
# 正文里可能藏真命令，一律不剥离以免削弱检测。
_HEREDOC_OPEN_RE = re.compile(
    r"<<-?\s*(?:'([^']+)'|\"([^\"]+)\")")


def strip_quoted_heredoc_bodies(command: str) -> str:
    """把带引号定界符的 here-doc **正文**从命令里摘掉，保留引入行。

    here-doc 正文是数据而不是命令。旧实现把整段文本一起喂给 shlex 与管道
    切分，于是 ``cat > report.md <<'EOF'`` 里 Markdown 表格的 ``|`` 被当成
    管道符，表格单元格里的 ``pip`` / ``gradle`` 之类又被当成命令首词，
    写一份普通报告也会命中 opaqueCommands.mode=ask 弹授权（2026-11-27 实测）。
    引入行（含 ``> report.md`` 重定向）必须保留，写目标边界照常检查。

    只处理**带引号**的定界符：``<<'EOF'`` / ``<<"EOF"`` 下 shell 不做任何
    展开，正文不可能变成命令；裸 ``<<EOF`` 里的 ``$(...)`` 会被执行，保守
    起见保留原文。未闭合的 here-doc 同样返回原文，不做激进剥离。
    """
    text = str(command or "")
    lines = text.splitlines(keepends=True)
    if len(lines) < 2:
        return text
    kept: list[str] = []
    delim: str | None = None
    opened = False
    for line in lines:
        if delim is None:
            kept.append(line)
            m = _HEREDOC_OPEN_RE.search(line)
            if m:
                delim = m.group(1) or m.group(2) or ""
                opened = True
            continue
        # 结束行（<<- 允许前导 tab）本身也不参与扫描，只是定界符
        if line.strip() == delim or line.rstrip("\r\n").lstrip("\t").strip() == delim:
            delim = None
        # 正文整行丢弃
    if opened and delim is not None:
        return text
    return "".join(kept) if opened else text


def find_opaque_commands(command: str, extra: Iterable[str] = (),
                         exempt: Iterable[str] = ()) -> list[str]:
    """找出命令里「无法静态解析写目标」的首词，去重保序。

    除了解释器 / 安装器，还把「重定向右侧或写类命令操作数里出现变量、
    命令替换、glob」的命令标成 ``dynamic_path``，一起按含写处理。
    """
    # here-doc 正文是数据不是命令：先摘掉再切管道 / shlex，否则正文里
    # Markdown 表格的竖线与 pip / gradle 之类会被误判成命令。
    scan_text = strip_quoted_heredoc_bodies(command)
    universe = set(_OPAQUE_COMMANDS) | {
        os.path.basename(str(x)).lower().removesuffix(".exe") for x in extra}
    exempt_set = {
        os.path.basename(str(x)).lower().removesuffix(".exe") for x in exempt}
    hits: list[str] = []
    for segment in _SEG_SPLIT_RE.split(scan_text):
        try:
            toks = shlex.split(segment, posix=True)
        except ValueError:
            toks = segment.strip().split()
        i = 0
        while i < len(toks):
            head = os.path.basename(toks[i]).lower().removesuffix(".exe")
            if head in _OPAQUE_WRAPPERS:
                i += 1
                while i < len(toks) and _NUMERIC_ARG_RE.match(toks[i]):
                    i += 1
                continue
            break
        toks = toks[i:]
        if not toks:
            continue
        cmd = os.path.basename(toks[0]).lower().removesuffix(".exe")
        # 写目标里出现动态片段：`echo x > $OUT/a.txt` / `touch $(date).log`
        # 之类，路径提取会跳过它们，边界同样失效。这一项与首词是否在
        # 不透明集合里无关，必须先判（否则 `echo`/`touch` 会提前 continue）。
        write_tokens: list[str] = []
        for m in _REDIRECT_RE.finditer(segment):
            write_tokens.append(m.group(1))
        mode = _WRITE_COMMANDS.get(cmd)
        operands = [t for t in toks[1:] if not t.startswith("-")]
        if mode == "last" and operands:
            write_tokens.append(operands[-1])
        elif mode == "all":
            write_tokens.extend(operands)
        if cmd in exempt_set:
            # 首词已永久允许（如 python / curl）：其写目标本就按不透明处理，
            # 附带 $VAR / glob 不再重复触发 dynamic_path 弹窗。
            continue
        if any(_DYNAMIC_PATH_RE.search(t) for t in write_tokens):
            # dynamic_path 是派生类别，同样尊重 exempt 白名单：
            # 用户「永久允许」dynamic_path 后不再为 $VAR / glob 写目标反复弹窗。
            if "dynamic_path" not in exempt_set and "dynamic_path" not in hits:
                hits.append("dynamic_path")
        if cmd not in universe:
            continue
        sub = ""
        for tok in toks[1:]:
            if tok.startswith("-"):
                continue
            sub = tok.lower()
            break
        readonly = _OPAQUE_READONLY.get(cmd, set())
        # `python --version` 没有子命令，只读标记藏在选项里；有子命令时
        # 只认子命令，避免 `pip install --version` 之类被误豁免。
        if sub in readonly or (not sub and any(
                str(t).lower() in readonly for t in toks[1:])):
            continue
        if cmd not in hits:
            hits.append(cmd)
    return hits


# 伪路径：不作为文件边界判断（/dev/null、/dev/stdout 等）
_PSEUDO_PATHS = {"/dev/null", "/dev/stdout", "/dev/stderr", "/dev/zero",
                 "nul", "-", "/dev/clipboard"}

_MSYS_RE = re.compile(r"^/([A-Za-z])/(.*)$")
_DRIVE_RE = re.compile(r"^([A-Za-z]):[\\/](.*)$")
# 换行同样是 POSIX 命令分隔符：heredoc 之后的第二行命令不能并进第一行的
# token 里，否则 `cat > f <<'EOF'\nEOF\npip install x` 的 pip 会被漏检。
_SEG_SPLIT_RE = re.compile(r"&&|\|\||;|\||\r?\n")
_REDIRECT_RE = re.compile(r"(?:\d?&?>{1,2})\s*(\"[^\"]*\"|'[^']*'|[^\s;&|<>]+)")

_SED_CMDS = {"sed", "gsed", "msed", "xsed"}
# 盘符根（如 c: 后跟一个反斜杠或斜杠）——白名单里出现即视为垃圾（旧版 normalize 的残留）。
_DRIVE_ROOT_RE = re.compile(r"^[A-Za-z]:[\\/\\]?$")
# 文件系统 / shell 元字符：NTFS 非法字符 + 代码/命令替换信号。
# 括号花括号是目录名里合法但罕见的字符，不纳入，避免误杀带括号的正常目录。
_JUNK_PATH_CHARS = set(chr(34) + "<>|*?`$^&;\n\r\t")
_RULE_RE = re.compile(r"^([A-Za-z_*]+)\((.*)\)$", re.S)


@dataclass
class Decision:
    """一次命令的权限判定结果。"""
    action: str = "allow"                    # allow | deny | ask
    reason: str = ""
    mode: str = DEFAULT_MODE
    rule: str = ""
    violations: list[dict[str, str]] = field(default_factory=list)
    write_targets: list[str] = field(default_factory=list)
    read_paths: list[str] = field(default_factory=list)
    opaque_hits: list[str] = field(default_factory=list)
    out_of_scope_reads: list[str] = field(default_factory=list)
    # 这次弹窗到底因为什么（outside / opaque / network / read_outside /
    # rule_ask / manual）。前端按钮文案与「永久允许」该记住什么全靠它分类，
    # 不能再让前端按一句 reason 猜。可由多条原因同时触发。
    ask_reasons: list[str] = field(default_factory=list)
    network_hosts: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "action": self.action, "reason": self.reason, "mode": self.mode,
            "rule": self.rule, "violations": list(self.violations),
            "write_targets": list(self.write_targets),
            "read_paths": list(self.read_paths),
            "opaque_hits": list(self.opaque_hits),
            "out_of_scope_reads": list(self.out_of_scope_reads),
            "ask_reasons": list(self.ask_reasons),
            "network_hosts": list(self.network_hosts),
        }


# ---------------------------------------------------------------- 路径归一化

def normalize_path(token: str, cwd: str | None) -> str | None:
    """把命令里的路径片段解析成本机绝对路径（允许目标尚不存在）。

    覆盖 ``~`` / ``$HOME`` / ``${HOME}`` / ``%USERPROFILE%``、Git Bash 的
    ``/c/...``、Windows 盘符、以及带 ``..`` 的相对路径。返回值统一用
    ``realpath + normcase``，Windows 上大小写与盘符写法差异不会误判。
    """
    t = (token or "").strip().strip("\"'")
    t = re.sub(r"^\d?&?>+", "", t).strip()     # 剥掉 > / >> / 2> 前缀
    if not t or t.lower() in _PSEUDO_PATHS:
        return None
    home = os.path.expanduser("~")
    if t.startswith("~"):
        t = home + t[1:]
    elif t.startswith("${HOME}"):
        t = home + t[len("${HOME}"):]
    elif t.startswith("$HOME"):
        t = home + t[len("$HOME"):]
    elif t.upper().startswith("%USERPROFILE%"):
        t = home + t[len("%USERPROFILE%"):]
    m = _MSYS_RE.match(t)
    if m and os.name == "nt":
        t = f"{m.group(1).upper()}:/{m.group(2)}"
    m = _DRIVE_RE.match(t)
    if m:
        t = f"{m.group(1).upper()}:/{m.group(2)}"
    t = t.replace("\\", "/")
    base = os.path.abspath(str(cwd or os.getcwd()))
    if not os.path.isabs(t):
        t = os.path.join(base.replace("\\", "/"), t)
    try:
        return os.path.normcase(os.path.realpath(os.path.normpath(t)))
    except (OSError, ValueError):
        return None


def normalize_root(root: str | None) -> str | None:
    """配置里的根目录：允许不存在（可写目录可能还没建），但必须能规范化。"""
    if not root:
        return None
    return normalize_path(str(root).strip(), os.getcwd())


def is_within(path: str, root: str) -> bool:
    """path 是否等于 root 或位于 root 的子树内（用 commonpath，避开前缀误判）。"""
    try:
        return os.path.commonpath([path, root]) == root
    except (ValueError, OSError):
        return False


def is_within_any(path: str, roots: Iterable[str]) -> bool:
    return any(is_within(path, r) for r in roots if r)


def path_matches(path: str, pattern: str) -> bool:
    """路径 glob 匹配：绝对路径按 fnmatch，相对模式同时匹配尾部与 basename。"""
    p = str(pattern or "").strip()
    if not p:
        return False
    if fnmatch.fnmatch(path, p):
        return True
    norm = p.replace("\\", "/").lstrip("./")
    if fnmatch.fnmatch(path.replace("\\", "/"), f"*/{norm}"):
        return True
    return fnmatch.fnmatch(os.path.basename(path), norm)


def dedupe_roots(roots: Iterable[str]) -> list[str]:
    """去掉被其它根包含的嵌套根（如 D:/work 与 D:/work/maven/...）。"""
    norm: list[str] = []
    for r in roots:
        p = normalize_root(r)
        if p and p not in norm:
            norm.append(p)
    out: list[str] = []
    for p in sorted(norm, key=len):
        if not any(p == q or is_within(p, q) for q in out):
            out.append(p)
    return out


# ---------------------------------------------------------------- 命令解析

def _is_sed_expr(cmd: str, token: str) -> bool:
    """sed 的 s 命令（s/正则/替换/标志）不是路径。

    旧逻辑把含 / 的 s 表达式误判成路径，导致无害的 sed 命令触发审批。
    只在 sed 系命令里生效，且要求至少两个 / 或含正则元字符，
    避免误伤 s/foo 这类真路径。
    """
    if cmd not in _SED_CMDS:
        return False
    t = (token or "").strip().strip(chr(34) + chr(39))
    if not t.startswith("s/"):
        return False
    return t.count("/") >= 2 or any(ch in t for ch in "\\^${}()|&*?[]")


def sanitize_persist_roots(roots: Iterable[str]) -> tuple[list[str], list[str]]:
    """校验即将持久化进白名单的目录，返回 (合法, 被拒)。

    旧版权限把模型生成的代码文本误判成路径，点「永久允许」会把
    盘符根或代码片段写进 settings.json。这里做最后一道闸：
    盘符根、含文件系统/shell 元字符、无法规范化的目录一律拒绝持久化。
    """
    valid: list[str] = []
    rejected: list[str] = []
    for r in roots or []:
        raw = str(r or "").strip()
        if not raw:
            continue
        if _DRIVE_ROOT_RE.match(raw) or any(ch in raw for ch in _JUNK_PATH_CHARS):
            rejected.append(raw)
            continue
        p = normalize_root(raw)
        if not p or _DRIVE_ROOT_RE.match(p):
            rejected.append(raw)
            continue
        if p not in valid:
            valid.append(p)
    return valid, rejected


def _looks_like_path(token: str) -> bool:
    """粗筛路径 token：排除选项、变量/命令替换、glob、URL。"""
    t = (token or "").strip().strip("\"'")
    if not t or t.startswith("-") or t.lower() in _PSEUDO_PATHS:
        return False
    if t.startswith(("http://", "https://", "git@")):
        return False
    if any(ch in t for ch in "*?$`"):
        return False
    if t.startswith(("~", "$HOME", "${HOME}", "%USERPROFILE%")):
        return True
    if "/" in t or "\\" in t:
        return True
    return bool(re.search(r"\.[A-Za-z0-9]{1,8}$", t))


def _tokens(segment: str) -> list[str]:
    """按 shell 词法切一段命令；解析失败时退回空白分隔。"""
    try:
        return shlex.split(segment, posix=True)
    except ValueError:
        return [t for t in re.split(r"\s+", segment.strip()) if t]


def extract_command_paths(command: str, cwd: str | None) -> tuple[list[str], list[str]]:
    """从命令中解析 (写目标, 读路径)。

    写目标来源：重定向 ``>`` / ``>>`` 右侧、写类命令的操作数（cp 的最后一个、
    touch/mkdir/rm/tee 的全部）。其余看起来像路径的 token 一律归为「读」，
    默认不受可写目录限制——这修掉了旧版「只读引用连坐」的误伤。

    ``cd`` 会更新后续相对路径的解析基准，因此 ``cd /outside && echo x > a``
    也能被识别出越界。
    """
    base = os.path.abspath(str(cwd or os.getcwd()))
    writes: list[str] = []
    reads: list[str] = []
    current = base

    def add(target_list: list[str], token: str, here: str) -> None:
        if not _looks_like_path(token):
            return
        p = normalize_path(token, here)
        if p and p not in target_list:
            target_list.append(p)

    for segment in _SEG_SPLIT_RE.split(str(command or "")):
        seg = segment.strip()
        if not seg:
            continue
        # 重定向目标：无论命令是什么，右侧都是写目标
        for m in _REDIRECT_RE.finditer(seg):
            add(writes, m.group(1), current)
        # 去掉重定向片段后再分词，避免把 "> out.txt" 当成两个操作数
        clean = _REDIRECT_RE.sub(" ", seg)
        toks = _tokens(clean)
        if not toks:
            continue
        cmd = os.path.basename(toks[0]).lower()
        # sed 的 s 表达式不是路径，先剔除，避免误报越界审批
        if cmd in _SED_CMDS:
            toks = [t for t in toks if not _is_sed_expr(cmd, t)]
            if not toks:
                continue
        if cmd == "cd":
            if len(toks) > 1:
                p = normalize_path(toks[1], current)
                if p:
                    current = p
            continue
        operands = [t for t in toks[1:] if not t.startswith("-")]
        mode = _WRITE_COMMANDS.get(cmd)
        write_tokens: list[str] = []
        if mode == "last" and operands:
            write_tokens = [operands[-1]]
        elif mode == "all":
            write_tokens = operands
        for t in write_tokens:
            add(writes, t, current)
        # 其余 token 归为读（cp 的源、cat 的文件、程序路径…）
        for t in toks[1:]:
            if t in write_tokens:
                continue
            add(reads, t, current)
    return writes, reads


# ---------------------------------------------------------------- 规则匹配

def match_rule(rule: str, *, tool: str, command: str, path: str = "") -> bool:
    """匹配 Claude Code 风格规则。

    支持 ``Bash(git status:*)`` / ``Read(./.env)`` / ``Write(src/**)`` / ``Edit``
    以及裸命令前缀（如 ``git status``）。``tool`` 为 bash / read / write。
    """
    r = str(rule or "").strip()
    if not r:
        return False
    m = _RULE_RE.match(r)
    if m:
        rule_tool, pat = m.group(1).lower(), m.group(2).strip()
    elif r.lower() in ("bash", "read", "write", "edit", "*"):
        rule_tool, pat = r.lower(), "*"
    else:
        rule_tool, pat = "bash", r
    if rule_tool in ("edit", "write") and tool not in ("write",):
        return False
    if rule_tool in ("read",) and tool not in ("read",):
        return False
    if rule_tool in ("bash", "*") and tool not in ("bash", "read", "write"):
        return False
    if pat in ("", "*"):
        return True
    target = command if tool == "bash" else path
    if not target:
        return False
    if fnmatch.fnmatch(target, pat):
        return True
    # Claude 的 ``Bash(cmd:*)`` 是前缀语义（冒号属于语法糖，不是命令正文），
    # 例如 ``Bash(rm -rf:*)`` 应命中 ``rm -rf D:/work``；裸规则同样按前缀匹配。
    prefix = pat.rstrip("*").rstrip(":")
    return bool(prefix) and (target.startswith(prefix)
                             or command.startswith(prefix))


def _rule_hit(rules: list[str], *, command: str,
              writes: list[str], reads: list[str]) -> str:
    for r in rules or []:
        if match_rule(r, tool="bash", command=command):
            return str(r)
        for p in writes:
            if match_rule(r, tool="write", command=command, path=p):
                return str(r)
        for p in reads:
            if match_rule(r, tool="read", command=command, path=p):
                return str(r)
    return ""


# ---------------------------------------------------------------- 配置归一化

def normalize_permissions(raw: dict | None, bash_cfg: dict | None = None) -> dict:
    """合并默认值 + 顶层 permissions + 旧版 tools.bash.allowed_roots 兼容。"""
    out: dict[str, Any] = {
        "defaultMode": DEFAULT_MODE,
        "additionalDirectories": [],
        "allow": [], "ask": [], "deny": [],
        "filesystem": {k: [] for k in ("allowWrite", "denyWrite",
                                       "denyRead", "allowRead", "readRoots")},
        "opaqueCommands": {"mode": "log", "extra": [], "exempt": [], "audit": True},
        "approval_timeout_seconds": 300,
    }
    src = raw if isinstance(raw, dict) else {}
    mode = str(src.get("defaultMode") or DEFAULT_MODE)
    out["defaultMode"] = mode if mode in VALID_MODES else DEFAULT_MODE
    for key in ("additionalDirectories", "allow", "ask", "deny"):
        v = src.get(key)
        out[key] = [str(x) for x in v if str(x).strip()] if isinstance(v, list) else []
    fs = src.get("filesystem") or {}
    if isinstance(fs, dict):
        for key in out["filesystem"]:
            v = fs.get(key)
            out["filesystem"][key] = ([str(x) for x in v if str(x).strip()]
                                      if isinstance(v, list) else [])
        rm = str(fs.get("readMode") or "log").lower()
        out["filesystem"]["readMode"] = rm if rm in VALID_SECURITY_MODES else "log"
    opq = src.get("opaqueCommands") or {}
    if isinstance(opq, dict):
        om = str(opq.get("mode") or "log").lower()
        out["opaqueCommands"]["mode"] = om if om in VALID_SECURITY_MODES else "log"
        for key in ("extra", "exempt"):
            v = opq.get(key)
            out["opaqueCommands"][key] = (
                [str(x) for x in v if str(x).strip()] if isinstance(v, list) else [])
        out["opaqueCommands"]["audit"] = bool(opq.get("audit", True))
    try:
        out["approval_timeout_seconds"] = max(5, min(600, int(
            src.get("approval_timeout_seconds") or 300)))
    except (TypeError, ValueError):
        pass
    # 旧字段兼容：config.json 的 tools.bash.allowed_roots + 工作空间 settings
    legacy = (bash_cfg or {}).get("allowed_roots") or []
    if isinstance(legacy, (list, tuple)):
        for r in legacy:
            if str(r).strip() and str(r) not in out["additionalDirectories"]:
                out["additionalDirectories"].append(str(r))
    return out


def readable_roots(permissions: dict, workspace_root: str | None,
                   cwd: str | None, write_roots: list[str]) -> list[str]:
    """可读根 = 可写根 + filesystem.readRoots（严格读模式用）。"""
    extra = [str(r) for r in (permissions.get("filesystem") or {}).get("readRoots") or []]
    return dedupe_roots(list(write_roots) + extra)


def writable_roots(permissions: dict, workspace_root: str | None,
                   cwd: str | None) -> list[str]:
    """本轮实际可写根 = 工作空间根 + cwd + 额外目录 + allowWrite 中的目录。"""
    roots: list[str] = []
    for r in (workspace_root, cwd):
        n = normalize_root(r)
        if n:
            roots.append(n)
    roots.extend(str(r) for r in permissions.get("additionalDirectories") or [])
    roots.extend(str(r) for r in (permissions.get("filesystem") or {}).get("allowWrite") or [])
    return dedupe_roots(roots)


# ---------------------------------------------------------------- 核心判定

def evaluate(command: str, *, cwd: str | None, workspace_root: str | None = None,
             permissions: dict | None = None,
             bash_cfg: dict | None = None) -> Decision:
    """判定一条命令是否可执行。返回 Decision（allow / deny / ask）。"""
    perm = normalize_permissions(permissions, bash_cfg)
    mode = perm["defaultMode"]
    dec = Decision(mode=mode)
    ws = normalize_root(workspace_root) or normalize_root(cwd)
    roots = writable_roots(perm, ws, cwd)
    fs = perm["filesystem"]
    opq = perm["opaqueCommands"]
    # run_code 走的是「工作空间内临时脚本」这条受控路径，不需要再为 python
    # 这个首词弹一次审批；_skip_opaque 是服务端内部字段，不写回 config.json。
    if (bash_cfg or {}).get("_skip_opaque"):
        opq = {**opq, "mode": "off"}
    # here-doc 正文是数据：路径提取同样不能把它当命令 token，否则报告里的
    # Markdown 表格单元格会被当成越界读路径（实测冒出 "f:\\" 假目标）。
    # 引入行的 ``> report.md`` 仍在，写目标边界不会丢。
    writes, reads = extract_command_paths(
        strip_quoted_heredoc_bodies(command), cwd)
    dec.write_targets, dec.read_paths = writes, reads

    def violation(path: str, kind: str, detail: str) -> None:
        dec.violations.append({"path": path, "kind": kind, "detail": detail})

    # 1) deny 规则优先级最高（Claude：deny > ask > allow）
    hit = _rule_hit(perm["deny"], command=command, writes=writes, reads=reads)
    if hit:
        dec.action, dec.rule = "deny", hit
        dec.reason = f"命令命中 deny 规则 {hit}，已拒绝执行"
        return dec

    # 2) 文件系统级 denyWrite / denyRead（allowRead 可重新放开 denyRead 区域）
    allow_read = [str(x) for x in fs.get("allowRead") or []]
    for p in writes:
        for pat in fs.get("denyWrite") or []:
            if path_matches(p, str(pat)):
                violation(p, "denyWrite", str(pat))
    for p in reads:
        if any(path_matches(p, str(a)) for a in allow_read):
            continue
        for pat in fs.get("denyRead") or []:
            if path_matches(p, str(pat)):
                violation(p, "denyRead", str(pat))
    if dec.violations:
        dec.action = "deny"
        shown = "、".join(v["path"] for v in dec.violations[:3])
        dec.reason = (f"目标路径被 filesystem.denyWrite / denyRead 规则保护：{shown}。"
                      "已拒绝执行；如确需访问请调整 permissions.filesystem 配置。")
        return dec

    # 3) 不透明命令分类：解释器 / 安装器 / 下载器 / VCS 的写目标无法静态解析，
    #    整条命令按「含写」处理。audit 只旁路写盘，绝不回喂模型。
    dec.opaque_hits = (find_opaque_commands(command, extra=opq["extra"],
                                            exempt=opq["exempt"])
                       if opq["mode"] != "off" else [])
    if dec.opaque_hits:
        if opq.get("audit", True):
            bash_sandbox.audit_event(workspace_root, "opaque_command",
                                     command=str(command)[:300],
                                     commands=dec.opaque_hits,
                                     mode=opq["mode"])
        if opq["mode"] == "deny":
            dec.action = "deny"
            dec.reason = (f"命令含不透明命令 {'、'.join(dec.opaque_hits)}，"
                          "其代码 / 参数可能写到工作空间之外；opaqueCommands.mode=deny 已拒绝。"
                          "可改用 run_code（脚本落在工作空间内）或调整该策略。")
            return dec

    # 4) 读侧边界：默认 log（只记审计，只读引用不连坐）；严格模式可 ask / deny。
    read_mode = str(fs.get("readMode") or "log").lower()
    read_roots = readable_roots(perm, ws, cwd, roots)
    dec.out_of_scope_reads = ([p for p in reads if not is_within_any(p, read_roots)]
                              if read_mode != "off" else [])
    if dec.out_of_scope_reads and read_mode != "off":
        bash_sandbox.audit_event(workspace_root, "outside_read",
                                 command=str(command)[:300],
                                 paths=dec.out_of_scope_reads[:10], mode=read_mode)
        if read_mode == "deny":
            dec.action = "deny"
            dec.reason = (f"只读目标超出可读范围（filesystem.readMode=deny）："
                          f"{'、'.join(dec.out_of_scope_reads[:3])}。"
                          "确需访问请把目录加入 filesystem.readRoots 或改回 log。")
            return dec

    # 5) bypassPermissions：除 deny 外一律放行
    if mode == "bypassPermissions":
        return dec

    # 6) 越界写目标——这里只检查「写」，只读引用不再连坐
    shown_roots = "、".join(roots[:4]) if roots else "(未配置)"
    for p in writes:
        if not is_within_any(p, roots):
            violation(p, "outside", shown_roots)
    out_of_scope = [v for v in dec.violations if v["kind"] == "outside"]

    # 7) 规则：allow 可显式放行，ask 显式要求询问（优先级 ask > allow）
    rule_ask = _rule_hit(perm["ask"], command=command, writes=writes, reads=reads)
    rule_allow = _rule_hit(perm["allow"], command=command, writes=writes, reads=reads)
    if rule_allow and not rule_ask and not out_of_scope and not dec.opaque_hits:
        dec.rule = rule_allow
        return dec

    opaque_ask = bool(dec.opaque_hits and opq["mode"] == "ask")
    read_ask = bool(dec.out_of_scope_reads and read_mode == "ask")
    need_ask = bool(out_of_scope or rule_ask or opaque_ask or read_ask)
    # manual：工作空间内的写也要确认（Claude 的 manual 是只读起步）
    if mode == "manual" and writes and not rule_allow:
        need_ask = True
    if not need_ask:
        return dec

    dec.action = "ask"
    dec.rule = rule_ask or ""
    # 原因分类：前端据此决定按钮文案，审批回调据此决定「永久允许」持久化什么。
    # 旧实现把所有 ask 都当成「写目标超出工作空间」，导致不透明命令 / 网络 /
    # 只读越界的审批里「永久允许该目录」实际什么也没保存，下次继续弹。
    if out_of_scope:
        dec.ask_reasons.append("outside")
    if opaque_ask:
        dec.ask_reasons.append("opaque")
    if read_ask:
        dec.ask_reasons.append("read_outside")
    if rule_ask:
        dec.ask_reasons.append("rule_ask")
    if mode == "manual" and writes and not rule_allow:
        dec.ask_reasons.append("manual")
    if not dec.ask_reasons:
        dec.ask_reasons.append("manual")
    reasons: list[str] = []
    if out_of_scope:
        paths = "、".join(v["path"] for v in out_of_scope[:3])
        reasons.append(f"写目标超出可写范围：{paths}。当前可写根：{shown_roots}。"
                       "可授权本次执行，或把该目录加入 permissions.additionalDirectories。")
    if opaque_ask:
        reasons.append(f"含不透明命令 {'、'.join(dec.opaque_hits)}："
                       "整段代码 / 参数无法静态解析写目标，需要确认后执行。")
    if read_ask:
        reasons.append("只读目标超出可读范围：" + "、".join(dec.out_of_scope_reads[:3]))
    if rule_ask:
        reasons.append(f"命令命中 ask 规则 {rule_ask}，需要用户确认后执行")
    if not reasons:
        reasons.append(f"权限模式 {mode} 要求确认写操作：" + "、".join(writes[:3]))
    dec.reason = " ".join(reasons)

    if mode == "dontAsk":
        dec.action = "deny"
        dec.reason += "（dontAsk 模式：需要确认的操作一律拒绝）"
    return dec


# ---------------------------------------------------------------- 审批通道

class ApprovalBroker:
    """一次性授权请求：推 SSE → 等待用户决定 → 放行 / 拒绝。

    ThreadingHTTPServer 下 /api/approval 是另一条连接，可以安全地 set Event，
    不会与正在等待的 /api/chat 线程互相阻塞。超时按拒绝处理，避免前端不响应
    时把 Agent 线程永久挂住。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pending: dict[str, dict[str, Any]] = {}

    def request(self, payload: dict, *, sse: Callable[[dict], None],
                timeout: int = 60,
                on_allow_always: Callable[[dict], None] | None = None,
                on_stall: Callable[[], None] | None = None,
                stall_after: int = 0,
                session_id: str = "") -> dict:
        """等待用户授权。

        on_stall / stall_after：挂起宽限通知。审批挂起超过 stall_after 秒仍
        无人处理时，回调 on_stall（发飞书把用户叫回来）一次，然后继续等到
        总超时。用于「手机熄屏、浏览器挂起但 SSE 连接半开」的场景：连接还在
        所以前端算有观看者、不会主动推飞书，用户却看不到也点不了——宽限后
        无条件补推，避免审批被半开连接静默吞掉。stall_after<=0 或 on_stall
        为 None 时不触发，保持旧行为。
        """
        token = uuid.uuid4().hex
        ev = threading.Event()
        rec: dict[str, Any] = {
            "event": ev, "decision": None, "sse": sse, "payload": payload,
            "on_allow_always": on_allow_always,
            # session_id / deadline：供 /api/chat/status 查询「当前挂起审批」，
            # 前端重连（飞书叫回 / 刷新 / 切会话）时补画授权框——approval_required
            # 事件会被 from_seq 回放跳过，不补画用户就看不到按钮。
            "session_id": session_id, "deadline": time.time() + timeout,
        }
        with self._lock:
            self._pending[token] = rec
        try:
            sse({"type": "approval_required", "token": token,
                 "timeout_seconds": timeout, **payload})
            remaining = max(5, timeout)
            notified = False
            while True:
                # 首段等宽限期（若配置）；之后一次性等剩余时间。
                slice_ = min(stall_after, remaining) if (stall_after > 0
                                                         and not notified) else remaining
                if ev.wait(slice_):
                    break  # 用户已决定
                remaining -= slice_
                if remaining <= 0:
                    break  # 总超时
                if not notified and on_stall is not None:
                    notified = True
                    try:
                        on_stall()
                    except Exception:  # noqa: BLE001  补推失败不影响审批等待
                        pass
            if not ev.is_set():
                return {"action": "deny", "reason": "授权等待超时，已自动拒绝"}
            return rec["decision"] or {"action": "deny", "reason": "授权被取消"}
        finally:
            with self._lock:
                self._pending.pop(token, None)

    def resolve(self, token: str, action: str) -> tuple[bool, str]:
        """用户点按钮后调用。action: allow_once / allow_always / deny。"""
        if action not in ("allow_once", "allow_always", "deny"):
            return False, "action 必须是 allow_once / allow_always / deny"
        with self._lock:
            rec = self._pending.get(token)
        if not rec:
            return False, "授权请求已结束或不存在"
        payload = rec["payload"]
        # 「永久允许」必须落在 wake 之前：回调会 mutate 本轮 perm_cfg / bash_cfg，
        # 让同一轮后续工具调用立刻生效，而不是等到下一次 /api/chat 才读到新配置。
        remembered = ""
        if action == "allow_always" and rec["on_allow_always"]:
            try:
                remembered = str(rec["on_allow_always"](payload) or "")
            except Exception:  # noqa: BLE001  持久化失败不影响本次授权
                remembered = ""
        decision = {
            "action": "allow" if action != "deny" else "deny",
            "allow_always": action == "allow_always",
            "reason": ("用户已授权本次执行" if action != "deny"
                       else "用户拒绝了本次执行"),
            "remembered": remembered,
        }
        rec["decision"] = decision
        try:
            rec["sse"]({"type": "approval_resolved", "token": token,
                        "call_id": payload.get("call_id") or "",
                        "task_index": payload.get("task_index"),
                        "action": action,
                        "remembered": remembered})
        except Exception:      # noqa: BLE001  SSE 断开不能影响授权结果
            pass
        rec["event"].set()
        # /api/approval 的 message 也带回「记住了什么」：前端 fetch 响应可能
        # 比 approval_resolved SSE 晚到，两处都能显示，避免互相覆盖成空文案。
        return True, (decision["reason"] + ("；" + remembered if remembered else ""))

    def pending_for(self, session_id: str) -> list[dict]:
        """该会话当前挂起中的审批（重连补画授权框用）。

        返回 [{token, payload, remaining_seconds}]；deadline 已过但等待线程
        还没醒的按 0 秒返回，前端照样画框（马上就会自动拒绝）。
        """
        if not session_id:
            return []
        now = time.time()
        with self._lock:
            pairs = [(t, r) for t, r in self._pending.items()
                     if r.get("session_id") == session_id]
        return [{"token": t, "payload": r["payload"],
                 "remaining_seconds": max(0, int(r["deadline"] - now))}
                for t, r in pairs]

    def cancel_all(self) -> None:
        """服务关闭 / 请求取消时叫醒所有等待者。"""
        with self._lock:
            items = list(self._pending.values())
        for rec in items:
            rec["decision"] = {"action": "deny", "reason": "请求已取消"}
            rec["event"].set()


broker = ApprovalBroker()
