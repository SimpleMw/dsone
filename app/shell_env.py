"""平台 / Shell 环境探测与命令安全（2026-11-28 结构改造 B3）。

从 app/tools.py 抽出：解释器与 shell 路径发现、PlatformProfile、命令类型判定、
POSIX 桥接、CLI 注册表描述、路径白名单与命令安全审批。
全部按行原样搬迁，tools.py re-export 这里的名字保持兼容。

本模块只依赖 app.config / permissions / bash_sandbox 等底层模块，
不反向 import app.tools（避免循环依赖）。
"""
from __future__ import annotations

import io
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
import ctypes
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any, Callable
from .config import TOOLS_CONFIG
from . import permissions as perms
from . import bash_sandbox as sandbox

# bash 工具的兜底配置（config.json / 前端未提供时使用）
_DEFAULT_BASH_CFG: dict[str, Any] = {
    "enabled": False,
    "timeout_seconds": 30,
    # 回喂模型的输出上限：头部 70% + 尾部 30%，报错通常在尾部。
    "max_output_chars": 4000,
    "output_head_ratio": 0.7,
    "blocked_patterns": [
        "rm -rf /", "rm -rf /*", "mkfs", "dd if=", ":(){",
        "shutdown", "reboot", "halt", "poweroff",
        "> /dev/sd", "chmod -r 777 /",
    ],
    "allowed_prefixes": [],
    # 允许写入的根目录（绝对路径前缀）。空 = 仅限执行目录（cwd）。
    # 命令中的绝对路径只要有一个不在这些根内即拒绝。
    # 注意：这个字段只管「写边界」，diff 扫描根请用独立的 diff_roots。
    "allowed_roots": [],
    # file_diff 的独立扫描根；空 = 工作空间根 + 会话目录（+ 旧 allowed_roots 兼容）。
    "diff_roots": [],
    # 实时输出：把新产生的 stdout/stderr 旁路推给前端卡片（不回喂模型）。
    "live_output": True,
    "live_interval_seconds": 1.0,
    # Windows Job Object 保护标志与内存上限（MB，0 = 关闭该项）。
    "job_kill_on_close": True,
    "max_process_memory_mb": 4096,
    "max_job_memory_mb": 8192,
    # bash 网络出口策略：off / log（默认，只记审计）/ ask / deny_private。
    "network_policy": "log",
    "network_allow_loopback": True,
    "network_allow_hosts": [],
    # 子进程环境变量：inherit / filtered（默认，剔除密钥类）/ minimal。
    "env_mode": "filtered",
    "env_allow": [],
    "env_deny": [],
    # 可选：手工指定 bash.exe 绝对路径。自动探测失败时（Git 装在非标准目录、
    # 服务进程 PATH 里没有 Git）用它兜底；留空 = 全自动探测。
    "bash_path": "",
}

def _normalize(text: str) -> str:
    """小写化 + 压缩连续空白，用于黑名单/白名单的稳健匹配。"""
    return " ".join((text or "").lower().split())


def _blocked_pattern_hit(pattern: str, norm: str) -> bool:
    """黑名单匹配：``*`` 是通配符；以 ``/`` 结尾的路径模式要求命令边界。

    旧的纯子串匹配会把 ``rm -rf /`` 误杀到 ``rm -rf /tmp/xxx``（正常临时
    目录）。现在：
    - ``rm -rf /``  → 只命中根目录本身（后面必须是空白 / 管道 / 分号 / 行尾）
    - ``rm -rf /*`` → 只命中根的直接子项（``*`` 不含 ``/``，``/tmp/xxx`` 不误杀）
    - 其余模式保持子串匹配，行为不变（如 ``mkfs`` 仍能命中 ``mkfs.ext4``）
    """
    p = _normalize(pattern)
    if not p:
        return False
    regex = re.escape(p).replace(r"\*", r"[^/\s|;&><)]*")
    # 以 / 或 * 结尾的模式必须落在命令边界上：否则 `rm -rf /` 会前缀误配
    # /tmp/xxx，`rm -rf /*` 会前缀误配 /tmp/xxx（通配只吃一个路径段）。
    if p.endswith(("/", "*")):
        regex += r"(?=[\s|;&><)\]]|$)"
    return re.search(regex, norm) is not None


# Windows 上 bash.exe 的常见安装根目录（Git for Windows / MSYS2 / Cygwin）。
# 只写死 C 盘是不够的：服务常由系统 python.exe 启动，它自己的 PATH 里没有 Git，
# 而 Git 实际装在别的盘（实测 F:\soft\Git\bin\bash.exe）。旧实现探测失败后回退
# cmd.exe，模型写的 ls / cat 就全部变成「'ls' 不是内部或外部命令」。
_BASH_CANDIDATE_DIRS: list[str] = [
    r"C:\Program Files\Git",
    r"C:\Program Files (x86)\Git",
    r"C:\Git",
    r"C:\msys64",
    r"C:\msys32",
    r"C:\cygwin64",
    r"C:\cygwin",
]
# 相对上述根目录，bash.exe 可能出现的位置
_BASH_SUBPATHS: tuple[str, ...] = ("bin\\bash.exe", "usr\\bin\\bash.exe")
# 手工路径允许填「环境目录」而不只是 exe：conda / venv / 系统 Python 的解释器位置。
_PYTHON_SUBPATHS: tuple[str, ...] = (
    "python.exe", "python3.exe", "python", "python3",
    "Scripts\\python.exe", "bin/python", "bin/python3",
)
_POWERSHELL_SUBPATHS: tuple[str, ...] = (
    "powershell.exe", "pwsh.exe", "pwsh",
    r"System32\WindowsPowerShell\v1.0\powershell.exe",
)
# 「根据地址发现」用的候选表：给一个目录，按这些相对位置找各类环境的可执行文件。
_ENV_DISCOVERY: dict[str, tuple[str, ...]] = {
    "bash_path": _BASH_SUBPATHS + ("bash.exe", "bin/bash", "usr/bin/bash"),
    "powershell_path": _POWERSHELL_SUBPATHS,
    "python_path": _PYTHON_SUBPATHS,
}
# 运行时注册表用的发现表：输入 conda / JDK / Node 安装目录，产出可直接写进
# tools.code.runtimes 的记录（exe + 扩展名 + 版本），不进模型上下文。
_RUNTIME_DISCOVERY: dict[str, tuple[str, ...]] = {
    "python": ("python.exe", "python3.exe", "python", "python3",
               "Scripts\\python.exe", "bin/python", "bin/python3"),
    "java": ("java.exe", "java", "bin/java.exe", "bin/java"),
    "node": ("node.exe", "node", "bin/node.exe", "bin/node"),
}
_RUNTIME_EXT: dict[str, str] = {"python": ".py", "java": ".java", "node": ".js"}
_RUNTIME_LABEL: dict[str, str] = {"python": "Python", "java": "Java", "node": "Node"}


def _runtime_id(lang: str, root: str) -> str:
    """从安装目录名生成稳定的运行时 id（myenv → myenv-python）。"""
    name = os.path.basename(os.path.normpath(root)) or lang
    if name.lower() in ("bin", "scripts"):
        name = os.path.basename(os.path.dirname(os.path.normpath(root))) or lang
    slug = re.sub(r"[^A-Za-z0-9_-]+", "-", name).strip("-").lower()[:24]
    return f"{slug}-{lang}" if slug else lang


def _extra_bash_dirs() -> list[str]:
    """动态补全 Git 安装根目录：注册表 InstallPath + 环境变量 + 各盘常见布局。

    find_bash() 有缓存，这里的一次性目录探测（几十次 isdir）不会每条命令重复。
    """
    dirs: list[str] = []
    if os.name != "nt":
        return dirs
    # 1) Git for Windows 安装时写入的注册表项（最权威，不受 PATH 影响）
    try:
        import winreg  # type: ignore[import-not-found]
        for hive, sub in (
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\GitForWindows"),
            (winreg.HKEY_CURRENT_USER, r"SOFTWARE\GitForWindows"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\GitForWindows"),
        ):
            try:
                with winreg.OpenKey(hive, sub) as key:
                    val, _ = winreg.QueryValueEx(key, "InstallPath")
                    if val:
                        dirs.append(str(val))
            except OSError:
                continue
    except Exception:  # noqa: BLE001
        pass
    # 2) 环境变量（可指向 Git 根目录）
    for env in ("GIT_INSTALL_ROOT", "GIT_HOME"):
        val = os.environ.get(env)
        if val:
            dirs.append(val)
    # 3) 各盘常见布局：D:\Git、F:\soft\Git、E:\tools\Git ...
    import string
    for letter in string.ascii_uppercase:
        root = f"{letter}:\\"
        if not os.path.isdir(root):
            continue
        for rel in ("Git", r"soft\Git", r"tools\Git",
                    r"Program Files\Git", r"Program Files (x86)\Git",
                    "msys64", "msys32", "cygwin64", "cygwin"):
            p = os.path.join(root, rel)
            if os.path.isdir(p):
                dirs.append(p)
    return dirs


# bash 探测缓存：False=未探测；None=探测过但没找到；str=找到的绝对路径
_bash_probe_cache: str | None | bool = False


def _normalize_path(path: str | None) -> str:
    """展开 ~ / %VAR%、去掉首尾引号，并统一路径分隔符。"""
    p = os.path.expandvars(os.path.expanduser(str(path or "").strip()))
    if len(p) >= 2 and p[0] == p[-1] and p[0] in ("'", '"'):
        p = p[1:-1].strip()
    return os.path.normpath(p) if p else ""


def _explicit_exe(path: str | None, *, subs: tuple[str, ...] = ()) -> str | None:
    """把手工配置的环境路径规范化为真实存在的文件。

    既接受可执行文件的绝对路径，也接受**环境目录**（如 conda 环境
    ``D:\\soft\\miniconda\\envs\\myenv``）：目录时按 subs 依次补文件名，
    命中第一个就返回。找不到返回 None，由调用方回落自动探测。
    """
    p = _normalize_path(path)
    if not p:
        return None
    # 统一分隔符：用户可能粘贴 D:/soft/... 或 D:\soft\...，混用会让 cmd.exe
    # 把 /soft 当成命令开关；normpath 在 Windows 上给出规范的反斜杠形式。
    if os.path.isfile(p):
        return os.path.normpath(p)
    for sub in subs:
        candidate = os.path.join(p, *sub.replace("\\", "/").split("/"))
        if os.path.isfile(candidate):
            return os.path.normpath(candidate)
    return None


def _explicit_bash(path: str | None) -> str | None:
    """把显式路径（环境变量 / config.bash_path）规范化为存在的 bash.exe。"""
    return _explicit_exe(path, subs=_BASH_SUBPATHS)


def resolve_powershell(explicit: str | None = None) -> str:
    """PowerShell 可执行文件：手工路径（文件/目录）优先，其次 PATH 探测。"""
    return (_explicit_exe(explicit or os.environ.get("DSONE_POWERSHELL"),
                          subs=_POWERSHELL_SUBPATHS)
            or shutil.which("powershell") or shutil.which("pwsh") or "")


def resolve_python(explicit: str | None = None) -> str:
    """Python 解释器：手工路径（文件/环境目录）优先，缺省用服务进程自身解释器。"""
    return (_explicit_exe(explicit or os.environ.get("DSONE_PYTHON"),
                          subs=_PYTHON_SUBPATHS)
            or sys.executable)


def resolved_shell_paths(*, bash_path: str | None = None,
                         powershell_path: str | None = None,
                         python_path: str | None = None) -> dict[str, dict]:
    """三个手工路径的解析结果，供设置面板显示「到底生效了没有」。

    返回 {字段: {configured, resolved, valid, source}}；source 为
    manual（手工命中）/ auto（留空自动探测）/ fallback（手工路径无效，回落）。
    这是环境数据，不是提示词，不进模型上下文。
    """
    raws = {"bash_path": bash_path, "powershell_path": powershell_path,
            "python_path": python_path}
    subs = {"bash_path": _BASH_SUBPATHS,
            "powershell_path": _POWERSHELL_SUBPATHS,
            "python_path": _PYTHON_SUBPATHS}
    defaults = {"bash_path": find_bash() or "",
                "powershell_path": resolve_powershell() or "",
                "python_path": sys.executable}
    out: dict[str, dict] = {}
    for field, raw in raws.items():
        configured = str(raw or "")
        hit = _explicit_exe(raw, subs=subs[field])
        out[field] = {
            "configured": configured,
            "resolved": hit or defaults[field],
            "valid": bool(hit) or not configured.strip(),
            "source": "manual" if hit else ("auto" if not configured.strip()
                                            else "fallback"),
        }
    return out


def _probe_version(exe: str) -> str:
    """发现环境时顺带读一下版本，便于人确认找对了（失败不影响发现结果）。"""
    name = os.path.basename(exe).lower()
    if name.startswith("python"):
        argv = [exe, "--version"]
    elif name.startswith("bash"):
        argv = [exe, "--version"]
    elif name.startswith(("powershell", "pwsh")):
        argv = [exe, "-NoProfile", "-NonInteractive", "-Command",
                "$PSVersionTable.PSVersion.ToString()"]
    elif name.startswith(("java", "javac")):
        argv = [exe, "-version"]
    elif name.startswith("node"):
        argv = [exe, "--version"]
    else:
        return ""
    try:
        r = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           timeout=3, shell=False)
        txt = ((r.stdout or b"") + (r.stderr or b"")).decode("utf-8", "replace").strip()
        return txt.splitlines()[0][:80] if txt else ""
    except Exception:
        return ""


def discover_env_paths(root: str | None) -> dict[str, Any]:
    """给一个地址（目录或可执行文件），发现其中可用的命令环境。

    只读：只做文件系统检查 + 固定参数的 ``--version`` 探测，不写盘、
    不执行用户给的命令。返回 found 按三个配置字段分组，供前端一键回填。
    """
    p = _normalize_path(root)
    out: dict[str, Any] = {"root": p, "exists": False, "is_dir": False,
                           "found": {}, "runtimes": [], "versions": {}, "error": ""}
    if not p:
        out["error"] = "请先填写一个环境地址（目录或可执行文件）"
        return out
    if not os.path.exists(p):
        out["error"] = "地址不存在：" + p
        return out
    out["exists"] = True
    if os.path.isdir(p):
        out["is_dir"] = True
        for field, candidates in _ENV_DISCOVERY.items():
            hits: list[str] = []
            for sub in candidates:
                candidate = os.path.normpath(
                    os.path.join(p, *sub.replace("\\", "/").split("/")))
                if os.path.isfile(candidate) and candidate not in hits:
                    hits.append(candidate)
            if hits:
                out["found"][field] = hits
        for lang, candidates in _RUNTIME_DISCOVERY.items():
            for sub in candidates:
                candidate = os.path.normpath(
                    os.path.join(p, *sub.replace("\\", "/").split("/")))
                if not os.path.isfile(candidate):
                    continue
                out["runtimes"].append({
                    "id": _runtime_id(lang, p),
                    "label": _RUNTIME_LABEL[lang] + "（" + os.path.basename(p) + "）",
                    "kind": "interpreter", "exe": candidate,
                    "ext": _RUNTIME_EXT[lang], "template": "",
                })
                break
        if not out["found"] and not out["runtimes"]:
            out["error"] = "该目录下未发现 python / java / node / bash / powershell 可执行文件"
    else:
        name = os.path.basename(p).lower()
        field = ("python_path" if name.startswith("python") else
                 "bash_path" if name.startswith("bash") else
                 "powershell_path" if name.startswith(("powershell", "pwsh"))
                 else "")
        lang = ("python" if name.startswith("python") else
                "java" if name.startswith(("java", "javac")) else
                "node" if name.startswith("node") else "")
        if field:
            out["found"][field] = [p]
        if lang:
            out["runtimes"].append({
                "id": _runtime_id(lang, os.path.dirname(p)),
                "label": _RUNTIME_LABEL[lang] + "（" + os.path.basename(p) + "）",
                "kind": "interpreter", "exe": p,
                "ext": _RUNTIME_EXT[lang], "template": "",
            })
        if not field and not lang:
            out["error"] = "无法识别这个可执行文件属于哪类环境：" + p
    seen: set[str] = set()
    for paths in list(out["found"].values()) + [
            [r["exe"]] for r in out["runtimes"]]:
        for exe in paths:
            if exe in seen:
                continue
            seen.add(exe)
            version = _probe_version(exe)
            if version:
                out["versions"][exe] = version
    for r in out["runtimes"]:
        r["version"] = out["versions"].get(r["exe"], "")
    return out


def find_bash(explicit: str | None = None) -> str | None:
    """定位 Windows 上的 bash.exe（结果缓存，避免每条命令重复探测）。

    explicit: 可选，config 的 tools.bash.bash_path（或环境变量 DSONE_BASH）。
              显式路径优先级最高且不写缓存，方便临时切换 / 测试。

    依次尝试：显式路径 → PATH → 常见安装目录 → git.exe 推导 → 环境变量
    → 注册表 InstallPath + 各盘常见布局。找不到返回 None：此时 POSIX 命令
    没有可执行环境，run_bash 会明确报错提示改用 Windows 命令。

    背景（会话 2026-11-15_14-22-52）：服务由系统 python.exe 启动，它的 PATH
    里没有 Git，Git 实际装在 F:\\soft\\Git；旧候选目录只列了 C 盘，探测失败
    后统一回退 cmd.exe，模型习惯性写的第一条 `ls` 必然失败并白烧一轮。
    """
    global _bash_probe_cache
    hit = _explicit_bash(explicit or os.environ.get("DSONE_BASH"))
    if hit:
        return hit
    if _bash_probe_cache is not False:
        return _bash_probe_cache  # type: ignore[return-value]
    found: str | None = None
    if os.name == "nt":
        # 1) PATH 直接探测
        found = shutil.which("bash") or shutil.which("bash.exe")
        # 2) 常见安装目录（PATH 没有，但文件系统里装了 Git）
        roots = list(_BASH_CANDIDATE_DIRS)
        if not found:
            for d in roots:
                for sub in _BASH_SUBPATHS:
                    p = os.path.join(d, sub)
                    if os.path.exists(p):
                        found = p
                        break
                if found:
                    break
        # 3) 由 git.exe 推导：Git 的 bash 通常与 git 邻接
        if not found:
            git = shutil.which("git") or shutil.which("git.exe")
            if git:
                base = os.path.dirname(os.path.dirname(git))  # 上溯两级，兼容 .../cmd 与 .../mingw64/bin
                for root in (base, os.path.dirname(base)):
                    for sub in _BASH_SUBPATHS:
                        p = os.path.join(root, sub)
                        if os.path.exists(p):
                            found = p
                            break
                    if found:
                        break
        # 4) 环境变量（根目录形式）
        if not found:
            for env in ("GIT_INSTALL_ROOT", "GIT_HOME"):
                v = os.environ.get(env)
                if v:
                    found = _explicit_bash(v)
                    if found:
                        break
        # 5) 注册表 InstallPath + 各盘常见布局（覆盖 F:\soft\Git 这类非标准安装）
        if not found:
            for d in _extra_bash_dirs():
                for sub in _BASH_SUBPATHS:
                    p = os.path.join(d, sub)
                    if os.path.exists(p):
                        found = p
                        break
                if found:
                    break
    _bash_probe_cache = found
    return found


def bash_available(explicit: str | None = None) -> bool:
    """当前是否能把 POSIX 命令路由到 Git Bash。"""
    return os.name != "nt" or bool(find_bash(explicit))


# ===================== 启动期平台剖面（单一 shell 收敛） =====================
# 项目启动时判定一次：Windows → Git Bash（POSIX）、Linux → /bin/bash。之后所有
# 命令、L0【命令环境】清单、前端状态都读同一份不可变剖面，不再逐条判断 os.name。
# 这样做既保证跨平台只有一套语法，也保证 system 前缀逐 token 稳定（KV 命中）。
@dataclass(frozen=True)
class PlatformProfile:
    os_name: str        # windows / posix
    shell_kind: str     # posix / cmd（降级）
    shell_exe: str      # 可执行文件绝对路径
    shell_label: str    # 写进工具结果 env 的展示名
    path_style: str     # msys / posix / windows
    degraded: bool      # True = 没找到 POSIX shell，已降级
    reason: str         # 降级原因（会进 L0 清单，让模型知道该用哪套语法）


_PLATFORM_CACHE: dict[tuple[str, str], "PlatformProfile"] = {}


def platform_profile(bash_path: str | None = None) -> PlatformProfile:
    """按 (OS, 手工 bash_path) 缓存的平台剖面；配置改路径后自动重算一次。

    降级策略：Windows 上找不到 Git Bash 时明确回落到 cmd.exe，并把降级事实
    写进 L0 清单——绝不静默回落（历史会话 2026-11-15_14-22-52 就是静默回落
    导致模型写的每条 ls 都失败）。
    """
    key = (os.name, str(bash_path or ""))
    hit = _PLATFORM_CACHE.get(key)
    if hit is not None:
        return hit
    if os.name == "nt":
        bash = find_bash(bash_path)
        if bash:
            prof = PlatformProfile("windows", "posix", bash, "git-bash",
                                   "msys", False, "")
        else:
            prof = PlatformProfile(
                "windows", "cmd", "cmd.exe", "cmd.exe", "windows", True,
                "未找到 Git Bash / bash.exe，已降级为 cmd.exe（Windows 语法）。"
                "可在设置 → Agent 工具 → 命令执行里指定 bash.exe 路径后重启服务。")
    else:
        exe = "/bin/bash" if os.path.isfile("/bin/bash") else "/bin/sh"
        label = "bash" if exe.endswith("bash") else "sh"
        prof = PlatformProfile("posix", "posix", exe, label, "posix", False, "")
    _PLATFORM_CACHE[key] = prof
    return prof


def get_shell_kind(bash_path: str | None = None) -> str:
    """默认 shell 类别：统一为 posix；仅在 Windows 缺 Git Bash 时降级 cmd。"""
    return platform_profile(bash_path).shell_kind


def get_shell_label(bash_path: str | None = None) -> str:
    """默认 shell 的展示名（用于没有具体命令可判定时的兜底结果）。"""
    return platform_profile(bash_path).shell_label


def shell_label(kind: str) -> str:
    """把 resolve_shell 的 kind 转成写进工具结果 env 字段的展示名。"""
    return {"cmd": "cmd.exe", "sh": "sh", "bash": "bash",
            "git-bash": "git-bash", "powershell": "powershell"}.get(kind, kind)


def platform_profile_for_api(bash_path: str | None = None) -> dict[str, Any]:
    """给前端状态展示用的只读摘要（不进模型上下文）。"""
    p = platform_profile(bash_path)
    return {"os": p.os_name, "shell_kind": p.shell_kind,
            "shell_exe": p.shell_exe, "shell_label": p.shell_label,
            "path_style": p.path_style, "degraded": p.degraded,
            "reason": p.reason}


# 单一收敛后，未声明 command_type 时**一律按 POSIX 语法**执行。只有命中下面
# 这张「强 Windows 专属」表的首词，才自动桥接 cmd.exe /c，让老习惯（dir /b、
# findstr、reg …）不至于直接失败。表里刻意排除了 find / more / tree / set /
# type 等 POSIX 也有的同名命令，避免把正常 POSIX 命令误送进 cmd。
_WIN_BRIDGE_COMMANDS: frozenset[str] = frozenset({
    "dir", "findstr", "tasklist", "taskkill", "reg", "ipconfig", "wmic",
    "chcp", "cls", "ver", "vol", "attrib", "fc", "assoc", "ftype",
    "mklink", "subst", "schtasks", "powershell", "pwsh",
    "copy", "del", "erase", "ren", "rename", "move", "rd", "md",
})

# 命令失败时给出对症提示用的完整 Windows 命令表（不参与路由）。
_WIN_ONLY_COMMANDS: frozenset[str] = frozenset({
    "dir", "type", "copy", "del", "erase", "ren", "rename", "move", "md", "rd",
    "cls", "ver", "vol", "label", "chcp", "color", "title", "start", "assoc",
    "ftype", "mklink", "subst", "prompt", "setlocal", "endlocal", "pushd",
    "popd", "set", "call", "goto", "findstr", "find", "more", "tree", "attrib",
    "fc", "tasklist", "taskkill", "reg", "schtasks", "ipconfig", "wmic",
    "powershell", "pwsh",
})

_POSIX_ONLY_COMMANDS: frozenset[str] = frozenset({
    "ls", "cat", "grep", "egrep", "fgrep", "sed", "awk", "head", "tail", "pwd",
    "which", "cp", "mv", "rm", "touch", "chmod", "chown", "df", "du", "ps",
    "kill", "killall", "xargs", "tee", "wc", "uniq", "cut", "tr", "diff",
    "tar", "basename", "dirname", "realpath", "stat", "ln", "export",
    "source", "bash", "sh", "printf", "sleep", "seq", "true", "false",
    "env", "uname", "id",
})

_QUOTED_RE = re.compile(r"\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'")
_SEG_SPLIT_RE = re.compile(r"\|\||&&|[|;&]")
_ASSIGN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=\S*")


def _command_tokens(command: str) -> list[str]:
    """取出命令中各子命令的首词（小写、去路径与扩展名）。

    先把引号内容整体抹掉：否则 `python -c "print('ls')"` 里的 ls 会被误判成
    POSIX 命令。管道 / && / ; 之后的首词同样参与判定。
    """
    scrubbed = _QUOTED_RE.sub(" ", command or "")
    tokens: list[str] = []
    for seg in _SEG_SPLIT_RE.split(scrubbed):
        words = seg.strip().lstrip("@").split()
        while words and (words[0].lower() in ("call", "exec", "command")
                         or _ASSIGN_RE.fullmatch(words[0])):
            words.pop(0)
        if not words:
            continue
        head = os.path.basename(
            words[0].strip("\"'()").replace("\\", "/").rstrip("/")).lower()
        if head.endswith((".exe", ".com", ".bat", ".cmd")):
            head = head[:-4]
        if head:
            tokens.append(head)
    return tokens


# command_type 是**兼容别名**，不再是「选择哪个 shell」：所有值最终都跑在
# 同一个 POSIX shell 里，cmd / powershell / python 只是服务端做的桥接翻译。
# 保留它是为了让老会话、老提示词、模型习惯（dir /b 等）不至于突然失败。
COMMAND_TYPES: tuple[str, ...] = ("auto", "posix", "cmd", "powershell", "python")


def infer_command_type(command: str) -> str:
    """没声明 command_type 时的兜底路由：默认 POSIX，仅强 Windows 命令桥接 cmd。

    统一 shell 之后默认语法只有一套；这里不再做「看到 ls 才切 bash」的反向
    猜测，否则中性命令仍会落回 cmd，等于收敛失败。识别结果照旧写进工具
    返回值的 command_type，模型下一轮能对齐认知。
    """
    # heredoc（cat > x <<EOF）是纯 bash 语法，cmd.exe 会直接报「此时不应有
    # <<」；目标文件名带 .bat 也不算 Windows 命令证据。
    if "<<" in (command or ""):
        return "posix"
    tokens = _command_tokens(command)
    if not tokens:
        return "posix"
    # 只有每个子命令都是强 Windows 命令才桥接 cmd：bash 里能直接跑 .exe，
    # 混入任何 POSIX 段（tasklist | grep 这类）时留在 bash 更稳。旧逻辑
    # 「任一词命中整条进 cmd」会把 bash 段带崩。
    if all(t in _WIN_BRIDGE_COMMANDS for t in tokens):
        return "cmd"
    return "posix"


# 裸 `python ...` / `python3 ...` 调用的首词。手工配置了 python_path 时，
# 把它替换成该环境的解释器绝对路径，避免模型写 `python -c "..."` 时被
# cmd.exe 按 PATH 解析到系统 Python（用户填了 conda 环境却"好像没用"）。
_BARE_PYTHON_RE = re.compile(r"(?i)^(\s*)(python3?\.exe|python3?)(?=\s|$)")


def _msys_path(path: str) -> str:
    """Windows 绝对路径转 Git Bash 的 /d/... 形式。"""
    p = path.replace("\\", "/")
    m = re.match(r"^([A-Za-z]):/(.*)$", p)
    return f"/{m.group(1).lower()}/{m.group(2)}" if m else p


def _quote_exe(path: str) -> str:
    return f'"{path}"' if " " in path else path


def _apply_python_alias(command: str, python_path: str | None,
                        command_type: str) -> str:
    """把命令开头的裸 python 换成手工配置解释器（python 类型本身不用换）。"""
    if not python_path or command_type == "python":
        return command
    py = _explicit_exe(python_path, subs=_PYTHON_SUBPATHS)
    m = _BARE_PYTHON_RE.match(command or "")
    if not py or not m:
        return command
    if command_type == "posix":
        exe = _quote_exe(_msys_path(py))
    elif command_type == "powershell":
        exe = "& " + _quote_exe(os.path.normpath(py))
    else:
        exe = _quote_exe(os.path.normpath(py))
    return command[:m.start(2)] + exe + command[m.end(2):]


def _quote_shell_exe(exe: str, prof: PlatformProfile) -> str:
    """把可执行文件路径转成统一 shell 能读懂的形式并安全加引号。

    Windows Git Bash 下 D:\\soft\\... 要写成 /d/soft/...；单引号同时挡住
    PowerShell 代码里的 $var 被 bash 提前展开。
    """
    path = _msys_path(exe) if prof.path_style == "msys" else exe.replace("\\", "/")
    return shlex.quote(path)


_PS_PREFIX_RE = re.compile(
    r"^\s*(?:powershell|pwsh)\s+(?:-\w+\s+)*?-Command\s+(?:\"([^\"]*)\"|'([^']*)')",
    re.I | re.S)
_PY_PREFIX_RE = re.compile(
    r"^\s*(?:python3?\.exe|python3?)\s+-c\s+(?:\"([^\"]*)\"|'([^']*)')",
    re.I | re.S)


def _strip_interpreter_prefix(command: str, kind: str) -> tuple[str, str]:
    """模型写完整解释器命令行时，剥掉解释器外壳。

    返回 (代码本体, 引号外的尾部 shell 片段)。``python -c "print(1)"``
    （command_type=python）应桥接成 ``exe -c 'print(1)'``；整行再喂给 -c
    会让解释器把 ``python`` 当代码执行，直接报「python 不是可识别的语句」。
    尾部片段（如 `` 2>&1 | head``）留在 bash 侧，语义与模型写的一致。
    代码必须被完整引号包住才剥离，否则原样保留（行为与旧版一致）。
    """
    m = (_PS_PREFIX_RE if kind == "powershell" else _PY_PREFIX_RE).match(
        command or "")
    if not m:
        return command, ""
    code = m.group(1) if m.group(1) is not None else m.group(2)
    if code is None:
        return command, ""
    return code, (command or "")[m.end():]


def _bridge_command(command: str, ct: str, prof: PlatformProfile, *,
                    powershell_path: str | None = None,
                    python_path: str | None = None) -> tuple[str, str]:
    """把兼容类型的命令翻译成统一 POSIX shell 里的一条命令。

    返回 (最终命令, 错误)。注意：桥接只改「怎么启动」，不改原始命令文本，
    权限判定 / 黑名单 / diff 快照仍然基于模型写的那条原始命令。
    """
    if ct == "posix":
        return command, ""
    # Git Bash 的 MSYS 运行时会把以 / 开头的参数转成盘符路径：实测
    # `cmd.exe /c 'dir /b'` 里的 /c 被改成 C:/... 后 cmd 直接进了交互模式。
    # 只在桥接命令前临时关掉转换，不污染正常的 POSIX 命令（它们给 Windows
    # 原生程序传 /f/project 时仍依赖自动转换）。
    prefix = "MSYS_NO_PATHCONV=1 " if prof.path_style == "msys" else ""
    if ct == "cmd":
        # bash 剥掉单引号后，cmd.exe 收到的就是原始 Windows 命令文本。
        return prefix + "cmd.exe /c " + shlex.quote(command), ""
    if ct == "powershell":
        exe = resolve_powershell(powershell_path)
        if not exe:
            return "", ("识别为 PowerShell，但 PATH 里没有 powershell.exe / pwsh.exe；"
                        "可在设置 → Agent 工具 → 命令执行里手动指定 PowerShell 路径。")
        inner, tail = _strip_interpreter_prefix(command, "powershell")
        return (prefix + f"{_quote_shell_exe(exe, prof)} -NoProfile -NonInteractive "
                f"-Command {shlex.quote(inner)}{tail}"), ""
    if ct == "python":
        exe = resolve_python(python_path)
        inner, tail = _strip_interpreter_prefix(command, "python")
        return (prefix + f"{_quote_shell_exe(exe, prof)} -c "
                f"{shlex.quote(inner)}{tail}"), ""
    return "", f"未知 command_type {ct!r}"


def resolve_shell(command: str, *, command_type: str | None = None,
                  shell: str | None = None,
                  bash_path: str | None = None,
                  powershell_path: str | None = None,
                  python_path: str | None = None
                  ) -> tuple[str, Any, bool, str, str]:
    """按启动期平台剖面构造 argv，返回 (kind, argv, use_shell, error, type)。

    单一收敛：正常路径下所有命令都是 ``[shell_exe, "-c", 命令]``，Windows 与
    Linux 用同一套 POSIX 语法。command_type 只是兼容别名，非 posix 时由
    _bridge_command() 翻译成 shell 内的一条桥接命令，不再切换执行环境。
    只有 Windows 且确实找不到 Git Bash 时才降级到 cmd.exe（并在 L0 明说）。
    """
    ct = str(command_type or "").strip().lower().replace("_", "-")
    if ct in ("", "auto") and shell:
        ct = {"git-bash": "posix", "gitbash": "posix", "bash": "posix",
              "msys": "posix", "powershell": "powershell", "pwsh": "powershell",
              "python": "python", "cmd": "cmd", "cmd.exe": "cmd",
              "auto": ""}.get(str(shell).strip().lower(), "")
    if ct in ("", "auto"):
        ct = infer_command_type(command)
    if ct not in COMMAND_TYPES:
        return "cmd", command, True, (
            f"未知 command_type {ct!r}；可用：{' / '.join(COMMAND_TYPES)}。"
        ), ct
    # 手工 Python 环境对「裸 python 调用」同样生效，而不只对 command_type=python。
    command = _apply_python_alias(command, python_path, ct)
    prof = platform_profile(bash_path)

    if prof.shell_kind == "posix":
        bridged, err = _bridge_command(
            command, ct, prof, powershell_path=powershell_path,
            python_path=python_path)
        if err:
            return prof.shell_label, command, True, err, ct
        # 不能用 shell=True + executable=bash——会被拼成 `bash /c "..."`，
        # bash 没有 /c 开关，实测直接报 exit 126 "/c: Is a directory"。
        return prof.shell_label, [prof.shell_exe, "-c", bridged], False, "", ct

    # ---- 降级：Windows 缺 Git Bash，退回 cmd.exe ----
    if ct == "posix":
        return "cmd", command, True, (
            "当前平台未找到 Git Bash，已降级为 cmd.exe（Windows 语法）。"
            "请把命令改写成 dir /b、type、findstr，或在 tools.bash.bash_path "
            "指定 bash.exe 后重启服务以恢复统一 POSIX 语法。"
        ), ct
    if ct == "cmd":
        return "cmd", command, True, "", ct
    if ct == "powershell":
        exe = resolve_powershell(powershell_path)
        if not exe:
            return "cmd", command, True, (
                "识别为 PowerShell，但 PATH 里没有 powershell.exe / pwsh.exe。"
            ), ct
        return "powershell", [exe, "-NoProfile", "-NonInteractive",
                              "-Command", command], False, "", ct
    return "python", [resolve_python(python_path), "-c", command], False, "", ct


def _build_argv(command: str, *, command_type: str | None = None,
                shell: str | None = None,
                bash_path: str | None = None,
                powershell_path: str | None = None,
                python_path: str | None = None
                ) -> tuple[Any, bool, str, str, str]:
    """构造 subprocess 调用参数，返回 (argv, use_shell, kind, error, type)。

    cmd.exe 分支必须传**字符串** command + shell=True：Windows 上 list+shell=True
    会经 list2cmdline 给整条命令套引号，cmd 解析崩坏（实测 `dir /b` 都报错）。
    """
    kind, argv, use_shell, error, ctype = resolve_shell(
        command, command_type=command_type, shell=shell, bash_path=bash_path,
        powershell_path=powershell_path, python_path=python_path)
    return argv, use_shell, kind, error, ctype


_SHELL_ENV_CACHE: dict[str, str] = {}


def describe_shell_env(*, bash_path: str | None = None,
                       powershell_path: str | None = None,
                       python_path: str | None = None,
                       runtimes: Any = None,
                       config_path: str | None = None) -> str:
    """生成【命令环境】：启动时冻结的平台剖面 + 运行时登记数据的位置。

    环境信息不在这里展开：只给出 run_code 要填的 runtime id，以及
    tools.code.runtimes 所在配置文件路径；模型需要版本 / 安装路径时自己去读配置，
    不需要为每种问法预制答法，也不用启动期逐个探测解释器版本。
    行为规则（先执行再下结论、失败怎么改、权限）统一写在 BASH_TOOL_PROMPT。
    文本按进程缓存、冻结在 L0 system 末尾，逐 token 稳定。
    """
    rt = [r for r in (runtimes or []) if isinstance(r, dict) and r.get("id")]
    # id / exe / 配置路径进 key：改了登记项就重新生成，其余逐 token 稳定。
    key = "\n".join([str(x or "") for x in
                     (bash_path, powershell_path, python_path, config_path)]
                    + [f"{r.get('id')}:{r.get('label') or ''}:{r.get('exe') or ''}"
                       for r in rt])
    cached = _SHELL_ENV_CACHE.get(key)
    if cached is not None:
        return cached
    prof = platform_profile(bash_path)
    lines = ["【命令环境】启动时已判定，本会话内不会变化。"]
    if prof.shell_kind == "posix":
        lines += [
            f"- 平台 {prof.os_name}；统一 shell：{prof.shell_label}（{prof.shell_exe}）。"
            "Windows 与 Linux 用同一套 POSIX 语法。",
            "- 命令一律按 POSIX 写：ls / cat / grep / sed / head / find / 管道 / 重定向；"
            "Windows 路径写 /f/project/... 或 F:/project/...。",
            "- command_type 通常不用传。只有写 Windows 原生命令（dir /b、findstr、reg）"
            "时传 cmd，写 PowerShell 代码时传 powershell，服务端会在同一个 shell 内桥接。",
            "- 不要用 `/` 从根目录全盘扫描（Windows 上 / 覆盖所有盘，必然超时）；"
            "先用已知具体路径再局部搜索。",
        ]
    else:
        lines += [
            f"- 平台 {prof.os_name}；{prof.reason}",
            "- 当前只能用 Windows 语法：dir /b、type、findstr /n、copy、del；"
            "路径用反斜杠，不支持 ls / cat / grep / 管道。",
        ]
    cfg_hint = str(config_path or "").replace("\\", "/")
    if rt:
        ids = "、".join(str(r.get("id") or "").strip() for r in rt[:12])
        lines.append(f"- 本机可用环境就登记在 {cfg_hint or '配置文件'} 的 "
                     f"tools.code.runtimes 段，共 {len(rt)} 条：{ids}。"
                     "run_code 的 runtime 填这里的 id。")
    lines.append("- 每条登记还含 label / exe 路径 / 可选启动模板；需要版本、安装路径或"
                 "新增语言时，用 run_bash 读 tools.code.runtimes 段取用。"
                 "PATH / 系统环境变量里能直接调用的解释器不在这份登记里，"
                 "不作为本机环境清单。")
    lines.append("- 工具结果的 env 回告本次实际 shell，command_type 回告是否做过桥接；"
                 "跑 Python / Java 代码优先用 run_code，不要拼长串 python -c。"
                 "run_bash 的 PATH 不含已登记解释器（conda / JDK 均未入 PATH）；"
                 "shell 内确需调解释器时，直接用登记里的 exe 绝对路径，不要写裸 python / java。")
    text = "\n".join(lines)
    _SHELL_ENV_CACHE[key] = text
    return text


# 外部 CLI 注册表清单：与 describe_shell_env 同模式——启动时冻结、按进程缓存，
# 只放「有哪些 CLI + 一句话用途 + 关联 skill」；用法细节在 SKILL.md 里按需加载。
_CLI_REGISTRY_CACHE: dict[str, str] = {}


def describe_cli_registry(items: Any = None,
                          config_path: str | None = None) -> str:
    """生成【本机 CLI 注册表】：cli.items 非空且启用时注入 L0 system 末尾。

    文本逐 token 稳定（条目进缓存 key），改注册表才重新生成、损失一次前缀命中。
    无条目时返回空串（调用方跳过拼接）。
    """
    entries = []
    for name, raw in (items or {}).items():
        if not isinstance(raw, dict):
            continue
        cmd = str(raw.get("command") or "").strip()
        desc = str(raw.get("description") or "").strip()
        if not cmd or not desc:
            continue
        entries.append((str(name), cmd, desc,
                        str(raw.get("skill") or "").strip(),
                        str(raw.get("risk") or "read").strip().lower()))
    if not entries:
        return ""
    key = "\n".join(f"{a}|{b}|{c}|{d}|{e}" for a, b, c, d, e in entries)
    cached = _CLI_REGISTRY_CACHE.get(key)
    if cached is not None:
        return cached
    cfg_hint = str(config_path or "").replace("\\", "/")
    lines = ["【本机 CLI 注册表】以下命令行工具已登记（config 的 cli.items 段），"
             "通过 run_bash 直接调用；"]
    for name, cmd, desc, skill, risk in entries:
        line = f"- {name}：{cmd} —— {desc}"
        if skill:
            line += f"；用法速查先 load_skill「{skill}」"
        if risk == "write":
            line += "；含写操作 / 对外发送，执行前先向用户确认"
        lines.append(line)
    lines.append(f"- 登记明细（含安装方式）见 {cfg_hint or '配置文件'} 的 cli.items 段；"
                 "未登记的 CLI 若用户明确要求，也可先跑 --help 了解用法。")
    text = "\n".join(lines)
    _CLI_REGISTRY_CACHE[key] = text
    return text



_WIN_ABS_RE = re.compile(
    r"(?<![\w/])([A-Za-z]:[\\/][^\s;&|<>\"']*)"
)
# Git Bash 的 MSYS 盘符风格：/c/Users/...、/d/project/...
_MSYS_ABS_RE = re.compile(
    r"(?<![\w/.])/([a-zA-Z])/([^\s;&|<>\"']*)"
)
_POSIX_ABS_RE = re.compile(
    r"(?<![\w])(/(?:home|Users|tmp|var|opt|srv|data|mnt|media)[^\s;&|<>\"']*)"
)


def check_paths_allowed(command: str, cfg: dict, cwd: str | None) -> tuple[bool, str]:
    """兼容旧 API：现在只校验「写目标」是否落在可写范围内。

    旧实现把命令里所有绝对路径（含只读引用）都当成写目标，且隐式根只有 cwd
    （会话目录），导致工作空间根与它的子目录反而不可写。判定统一交给
    app/permissions.evaluate()，本函数只保留 (bool, reason) 的旧签名，
    供 scripts/demo_tools.py 等脚本继续调用。
    """
    dec = perms.evaluate(
        command, cwd=cwd,
        workspace_root=cfg.get("_workspace_root") or cwd,
        permissions=cfg.get("_permissions") or {},
        bash_cfg=cfg,
    )
    if dec.action in ("deny", "ask"):
        return False, dec.reason
    return True, ""


def _extract_abs_paths(command: str) -> list[str]:
    """
    粗提取命令中的绝对路径：
      - Windows 盘符风格（C:\\... / C:/...）；
      - Git Bash 的 MSYS 盘符风格（/c/... / /d/...，转成 C:/... 再比较）；
      - POSIX 常见根（仅非 Windows，避免把 Git Bash 系统路径误判为盘符）。
    """
    found: list[str] = []
    found.extend(m.group(1) for m in _WIN_ABS_RE.finditer(command))
    if os.name == "nt":
        found.extend(
            f"{m.group(1).upper()}:/{m.group(2)}"
            for m in _MSYS_ABS_RE.finditer(command)
        )
    else:
        found.extend(m.group(1) for m in _POSIX_ABS_RE.finditer(command))
    return found


def _request_approval(cfg: dict, command: str, dec: perms.Decision) -> tuple[bool, str]:
    """把 ask 判定交给一次性审批通道（见 permissions.ApprovalBroker）。"""
    cb = cfg.get("_approval_cb")
    if not callable(cb):
        return False, (dec.reason + "（服务端未启用授权通道，已按拒绝处理；"
                       "可把 permissions.defaultMode 设为 bypassPermissions 或 dontAsk）")
    payload = {
        "call_id": cfg.get("_call_id") or "",
        "command": command,
        "reason": dec.reason,
        "mode": dec.mode,
        "rule": dec.rule,
        "violations": dec.violations,
        "write_targets": dec.write_targets,
        "opaque_hits": dec.opaque_hits,
        "out_of_scope_reads": dec.out_of_scope_reads[:10],
        "ask_reasons": dec.ask_reasons,
        "network_hosts": dec.network_hosts,
        "workspace_root": cfg.get("_workspace_root") or "",
    }
    if cfg.get("_task_index") is not None:
        payload["task_index"] = cfg["_task_index"]
    res = cb(payload) or {}
    if res.get("action") != "allow":
        return False, str(res.get("reason") or "用户未授权本次执行，已拒绝")
    return True, ""


def check_command_safety(command: str, cfg: dict | None = None,
                         cwd: str | None = None) -> tuple[bool, str]:
    """检查命令是否允许执行，返回 (allowed, reason)。

    依次检查：空命令 → 动词级硬拒绝 → 可配置黑名单 → 白名单前缀 →
    bash 网络出口策略 → 权限判定（工作空间边界 / 不透明命令 / 读侧边界 /
    deny>ask>allow 规则 / defaultMode）→ 需要确认时走一次性审批通道。

    安全参数一律以服务端配置为准，不接受前端覆盖：``_workspace_root`` /
    ``_permissions`` / ``_approval_cb`` 由 server 在组装 bash_cfg 时注入，
    都是下划线前缀的内部字段，不会写回 config.json。
    """
    cfg = {**_DEFAULT_BASH_CFG, **(cfg or {})}
    norm = _normalize(command)
    if not norm:
        return False, "空命令"

    # 动词级硬拒绝（app/bash_sandbox.py）：不受可配置黑名单影响，
    # 补上 `rm -rf ~` / `del /s` / `format c:` / `icacls` 等绕过。
    hard = sandbox.hard_deny_reason(norm)
    if hard:
        return False, hard

    for pattern in cfg.get("blocked_patterns") or []:
        if _blocked_pattern_hit(pattern, norm):
            return False, f"命令命中黑名单（{pattern}），已拒绝执行"

    allowed = cfg.get("allowed_prefixes") or []
    if allowed:
        if not any(norm.startswith(_normalize(p)) for p in allowed if _normalize(p)):
            return False, "命令不在白名单允许的前缀内，已拒绝执行"

    # bash 没有 webfetch 那样的 allow_private 开关，这里补一层命令级网络预检。
    net = sandbox.check_network(norm, cfg)
    if net["action"] != "allow":
        sandbox.audit_event(cfg.get("_workspace_root"), "bash_network",
                            command=str(command)[:300], **{
                                k: net[k] for k in ("reason", "targets", "violations")},
                            policy=net["action"])
        if net["action"] == "deny":
            return False, net["reason"]
        if net["action"] == "ask":
            net_dec = perms.Decision(
                action="ask", reason=net["reason"],
                mode=str((cfg.get("_permissions") or {}).get("defaultMode")
                         or perms.DEFAULT_MODE),
                violations=[{"path": v["host"], "kind": "network",
                             "detail": v["kind"]} for v in net["violations"]],
                ask_reasons=["network"],
                network_hosts=[str(v["host"]) for v in net["violations"]])
            ok, why = _request_approval(cfg, command, net_dec)
            if not ok:
                return False, why

    dec = perms.evaluate(
        command, cwd=cwd,
        workspace_root=cfg.get("_workspace_root") or cwd,
        permissions=cfg.get("_permissions") or {},
        bash_cfg=cfg,
    )
    if dec.action == "deny":
        return False, dec.reason
    if dec.action == "ask":
        ok, why = _request_approval(cfg, command, dec)
        if not ok:
            return False, why
    return True, ""
