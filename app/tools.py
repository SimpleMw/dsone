"""
Agent 工具注册表 + 内置工具（run_bash / run_code / run_tasks / websearch / webfetch）。

执行模型（2026-11-15 单一收敛）：
  · 启动期判定一次 PlatformProfile：Windows → Git Bash、Linux → /bin/bash，
    全项目统一走**一种 POSIX shell 语法**，部署到 Linux 时提示词零改动。
  · cmd.exe / PowerShell / Python 不再是「另三种 shell」，而是 POSIX shell 里的
    桥接调用（command_type 兼容别名）或 run_code 的运行时；它们不进工具枚举。
  · run_code 复用 run_bash 的同一执行内核：权限判定 / 黑名单 / diff 快照 /
    超时 / 进程终止 / 输出解码只实现一份。

本模块提供两类能力：
  1. 工具注册表（Registry / Tool）：把可调用工具导出为 OpenAI function-calling
     格式的 schema，供 app/agent_loop.py 的 ReAct 循环使用；
  2. 内置工具的 schema 与执行函数：
     - run_bash：在统一 POSIX shell 执行命令，带安全控制——黑名单、白名单、
       超时与输出截断；
     - run_code：按运行时注册表执行一段代码 / 一个脚本文件；
     - run_tasks：Agent 自主拆分子任务（执行逻辑在 app/agent_loop.py）；
     - websearch：联网搜索（SearXNG / Bing / DuckDuckGo 多源 + 自动回退，免 API key），
       只查网页不改本机文件；
     - webfetch：抓取具体 URL 的正文并转成纯文本（HTML→文本、逐跳重定向校验、
       内网默认拒绝），与 websearch 组成「先搜链接 → 再读原文」。

用法：
    from app.tools import (run_bash, bash_tool_schema, run_websearch,
                           websearch_tool_schema, run_webfetch, webfetch_tool_schema)

    result = run_bash("ls -la", cfg={"timeout_seconds": 10}, cwd="/path/to/ws")
    # {"ok": True, "exit_code": 0, "stdout": "...", "stderr": "", "truncated": False}

配置默认值见 app/config.py 的 _DEFAULT_TOOLS
（bash / code / run_tasks / websearch / webfetch），可被 config.json 的 tools.* 覆盖；
websearch / webfetch 另有本模块内的接口兜底配置。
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

# 全局工具配置快照（server / agent_loop 均以 from .config import TOOLS_CONFIG
# 的引用持有同一 dict；reload_config 用 clear+update 原地更新，故此处引用始终有效）。
from .config import TOOLS_CONFIG
# Claude Code 风格的文件系统权限模型（工作空间边界 / 读写分离 / 规则 / 审批）。
# permissions.py 不反向 import tools，避免循环依赖。
from . import permissions as perms
from . import bash_sandbox as sandbox

# Windows 作业对象（Job Object）相关：把一条命令及其全部后代进程归入同一作业，
# 无论子进程是否被 &/nohup 脱离父 shell，TerminateJobObject 都能一次性杀掉，且
# 不受“父 shell 退出后子进程重新挂靠系统”的影响（这是按进程树 taskkill /T 做不到的）。
# 仅在 AssignProcessToJobObject 失败（进程已在别的作业里）时，退回“按后代 PID 追踪”的兜底。
_kernel32 = None
if os.name == "nt":
    try:
        _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    except Exception:
        _kernel32 = None


@dataclass(frozen=True)
class Tool:
    """一个可调用的工具：名称 + 参数说明 + 执行函数。"""
    name: str
    description: str
    parameters: dict[str, Any] = field(default_factory=dict)
    fn: Callable[..., Any] | None = None


class Registry:
    """简单的工具注册表。"""

    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}

    def register(self, tool: Tool) -> None:
        self._tools[tool.name] = tool

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)

    def list(self) -> list[Tool]:
        return list(self._tools.values())

    def to_openai_schemas(self) -> list[dict]:
        """导出为 OpenAI function-calling 格式的 tools 列表。"""
        return [
            {
                "type": "function",
                "function": {
                    "name": t.name,
                    "description": t.description,
                    "parameters": t.parameters,
                },
            }
            for t in self._tools.values()
        ]


# 全局注册表
registry = Registry()


def tool(name: str, description: str, parameters: dict | None = None):
    """装饰器：把函数注册进全局工具表。"""
    def decorator(fn):
        registry.register(Tool(name=name, description=description,
                               parameters=parameters or {}, fn=fn))
        return fn
    return decorator


# ===================== bash 工具 =====================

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

# 单条命令超时硬顶（秒），防止配置里写过大值把服务线程挂死
_MAX_TIMEOUT_SECONDS = 300

# 长命令心跳间隔（秒）
_PROGRESS_INTERVAL = 5
# 轮询间隔（秒）：进程状态 / 用户停止 / 实时输出共用
_POLL_INTERVAL = 0.2

# 进程登记 / 作业对象 / 杀树逻辑已内聚到 app/bash_process.py（tools.py 从
# 126KB 降下来的第一步）。这里保留同名导出，老会话回放与既有调用点不受影响。
from .bash_process import (  # noqa: E402
    _active_bash, _active_bash_lock, _drop_active, register_bash, unregister_bash,
    is_bash_killed, _kill_entry, _kill_active_bash, kill_bash, kill_bash_by_request,
    kill_bash_by_task, _kill_process_tree, _win_create_job, _win_assign_job,
    _win_close_job, _win_job_pids, _list_descendant_pids, _pid_alive, _kill_pid,
    _posix_group_alive, _tracked_alive, _bash_monitor,
)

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


def _truncate(text: str, max_chars: int,
              head_ratio: float = 0.7) -> tuple[str, bool]:
    """超长输出截断：头部 head_ratio + 尾部剩余 + 省略标记。

    构建日志 / 编译报错通常在**尾部**，只保头部会把真正的错误丢掉。
    标记里给出真实原长与省略字符数，模型能判断信息是否缺失。
    """
    if not text:
        return "", False
    if not max_chars or len(text) <= max_chars:
        return text, False
    ratio = max(0.3, min(0.9, float(head_ratio or 0.7)))
    head = int(max_chars * ratio)
    tail = max_chars - head
    omitted = len(text) - max_chars
    return (text[:head]
            + f"\n…[中间省略 {omitted} 字符；原长 {len(text)} 字符]…\n"
            + (text[-tail:] if tail else "")), True


def run_bash(
    command: str,
    cfg: dict | None = None,
    cwd: str | None = None,
    on_progress: Callable[[float], None] | None = None,
    on_live: Callable[[str, str], None] | None = None,
    call_id: str | None = None,
    req_id: str | None = None,
    task_index: int | None = None,
    command_type: str | None = None,
    shell: str | None = None,
) -> dict[str, Any]:
    """
    执行一条 shell 命令，返回结构化结果（可 JSON 序列化后喂回模型）。

    参数:
        command:    要执行的命令（单行）。
        command_type: 模型声明的命令类型（auto / cmd / posix / powershell /
                    python）。省略 / auto = 服务端按命令首词识别后找对应环境。
        shell:      兼容别名（git-bash → posix 等），一般不用传。
        cfg:        bash 工具配置（timeout_seconds / max_output_chars /
                    blocked_patterns / allowed_prefixes / allowed_roots / bash_path）。
        cwd:        执行目录（调用方应传入工作空间目录，实现目录约束）。
        on_progress: 可选心跳回调，参数为已等待秒数（float）。
                    长命令（如 mvn package）执行期间每隔 _PROGRESS_INTERVAL
                    秒触发一次，供上层推送 SSE 进度，避免界面看似卡死。
        on_live:    可选实时输出回调 (新增文本片段, "stdout"|"stderr")。
                    每 live_interval_seconds 推一次新增 tail 到前端卡片，
                    只给人看、绝不回喂模型（不动 messages / tools schema）。

    返回:
        {
          "env": str,             # 本次执行的 shell（cmd.exe / git-bash / powershell / python / sh）
          "command_type": str,    # 实际采用的命令类型（含自动识别结果）
          "ok": bool,            # 是否成功（退出码 0 且未被拒绝）
          "exit_code": int|None,
          "stdout": str, "stderr": str,
          "truncated": bool,     # 输出是否被截断
          "error": str,          # 拒绝 / 超时 / 异常等原因（可选）
          "duration_ms": int,    # 实际执行耗时（毫秒）
          "killed_by_user": bool # 是否被用户手动终止（点 bash 卡片“停止”或
                                 # 整列/全局“停止”连带杀掉）
        }
    """
    cfg = {**_DEFAULT_BASH_CFG, **(cfg or {})}
    # 把本条工具调用的标识带进权限判定：审批事件要靠 call_id 定位前端的
    # 那张 bash 卡片；task_index 用于 run_tasks 子任务分栏内定位。
    if call_id:
        cfg["_call_id"] = call_id
    if task_index is not None:
        cfg["_task_index"] = task_index
    base = {"env": get_shell_label(cfg.get("bash_path")), "command_type": "", "ok": False,
            "exit_code": None, "stdout": "", "stderr": "", "truncated": False,
            "error": "", "duration_ms": 0, "killed_by_user": False,
            "background": False}

    allowed, reason = check_command_safety(command, cfg, cwd)
    if not allowed:
        base["error"] = reason
        base["stderr"] = reason
        return base

    if cwd and not os.path.isdir(cwd):
        cwd = None  # 目录不存在时退回进程默认目录，避免启动即失败

    try:
        timeout = int(cfg.get("timeout_seconds") or 30)
    except (TypeError, ValueError):
        timeout = 30
    timeout = max(1, min(timeout, _MAX_TIMEOUT_SECONDS))

    # 命令统一交给启动期判定的那一个 POSIX shell；command_type 只是兼容别名，
    # 非 posix 时由服务端翻译成同一 shell 内的桥接命令，不再切换执行环境。
    # env / command_type 仍回告本次实际值，好让模型下一轮对齐认知。
    (argv, use_shell, shell_kind, shell_error,
     detected_type) = _build_argv(
        command, command_type=command_type, shell=shell,
        bash_path=cfg.get("bash_path"),
        powershell_path=cfg.get("powershell_path"),
        python_path=cfg.get("python_path"))
    base["command_type"] = detected_type
    if shell_error:
        base["error"] = shell_error
        base["stderr"] = shell_error
        return base
    base["env"] = shell_label(shell_kind)

    started = time.monotonic()
    proc = None
    out = err = ""
    tmp_dir = None
    out_path = err_path = None
    try:
        try:
            max_chars = int(cfg.get("max_output_chars") or 4000)
        except (TypeError, ValueError):
            max_chars = 4000
        try:
            head_ratio = float(cfg.get("output_head_ratio") or 0.7)
        except (TypeError, ValueError):
            head_ratio = 0.7
        try:
            live_interval = max(0.3, float(cfg.get("live_interval_seconds") or 1.0))
        except (TypeError, ValueError):
            live_interval = 1.0
        live_enabled = bool(cfg.get("live_output", True)) and callable(on_live)
        # 输出改写到系统临时文件：主循环能实时读 tail，也不会因管道缓冲把
        # 子进程卡住，更不用和 communicate() 抢读同一根管道（旧实现的痛点）。
        # 放系统 temp 而非工作空间，避免被 file_diff 当成用户改动。
        tmp_dir = tempfile.mkdtemp(prefix="dsone-bash-")
        out_path = os.path.join(tmp_dir, "stdout.bin")
        err_path = os.path.join(tmp_dir, "stderr.bin")
        out_fh = open(out_path, "wb")
        err_fh = open(err_path, "wb")
        try:
            proc = subprocess.Popen(
                argv,
                shell=use_shell,
                cwd=cwd,
                stdout=out_fh,
                stderr=err_fh,
                env=sandbox.build_child_env(cfg),
                # 刻意不用 text=True：Windows 的 locale 编码是 cp936，Popen 会
                # 用它解码 Git Bash 输出的 UTF-8 字节，中文会变成「鏃╀笂濂藉憖」。
                # 统一按 bytes 读回，再由 _decode 做 UTF-8 优先、GBK 回落。
            )
        finally:
            out_fh.close()
            err_fh.close()
        if call_id:
            register_bash(call_id, proc, req_id=req_id, task_index=task_index,
                          command=command, cwd=cwd)
            # 进程组/作业追踪：Windows 优先用带保护标志的作业对象，
            # 作业不可用时退回“后代 PID 追踪”（POSIX 用进程组）。
            job = None
            if os.name == "nt":
                job = _win_create_job(cfg)
                if job and not _win_assign_job(job, proc):
                    _win_close_job(job)
                    job = None
            pgid = None
            if os.name != "nt" and proc is not None:
                try:
                    pgid = os.getpgid(proc.pid)
                except Exception:
                    pgid = None
            with _active_bash_lock:
                e = _active_bash.get(call_id)
                if e is not None:
                    if job is not None:
                        e["job"] = job
                    if pgid is not None:
                        e["pgid"] = pgid
            threading.Thread(target=_bash_monitor, args=(call_id, proc),
                             daemon=True).start()

        live_pos = {"stdout": 0, "stderr": 0}

        def collect_output() -> tuple[str, str]:
            try:
                proc.wait(timeout=5)
            except Exception:  # noqa: BLE001
                pass
            return (_decode(_read_file_bytes(out_path)),
                    _decode(_read_file_bytes(err_path)))

        def push_live() -> None:
            for stream, path in (("stdout", out_path), ("stderr", err_path)):
                raw, live_pos[stream] = _read_file_slice(path, live_pos[stream])
                if raw and on_live is not None:
                    # 实时预览只做 UTF-8 容错解码；最终回喂仍走 _decode 的智能解码。
                    on_live(raw.decode("utf-8", errors="replace"), stream)

        last_tick = 0.0
        last_live = 0.0
        # 轮询进程状态：用户停止 / 超时 / 心跳 / 实时输出共用这一个循环。
        while True:
            # 先查「用户点了停止」：job 杀树会让进程立刻退出，若先判
            # proc.poll() 就会走正常结束分支，丢掉 killed_by_user 标记。
            if is_bash_killed(call_id):
                _kill_active_bash(call_id, proc)
                out, err = collect_output()
                base.update({
                    "stdout": out or "",
                    "stderr": ((err or "") + ("\n[命令已被用户手动停止]"
                              if not (err or "").strip() else "")),
                    "killed_by_user": True,
                    "error": "命令已被用户手动停止",
                    "duration_ms": int((time.monotonic() - started) * 1000),
                })
                return base
            if proc.poll() is not None:
                break
            now = time.monotonic()
            if live_enabled and now - last_live >= live_interval:
                last_live = now
                try:
                    push_live()
                except Exception:  # noqa: BLE001  推送异常不影响命令执行
                    live_enabled = False
            elapsed = now - started
            if elapsed >= timeout:
                _kill_active_bash(call_id, proc)
                out, err = collect_output()
                t_out, t1 = _truncate(out or "", max_chars, head_ratio)
                t_err, t2 = _truncate(err or "", max_chars, head_ratio)
                base.update({
                    "stdout": t_out, "stderr": t_err or f"命令执行超时（{timeout} 秒），已被终止",
                    "truncated": t1 or t2,
                    "error": f"命令执行超时（{timeout} 秒）",
                    "duration_ms": int((time.monotonic() - started) * 1000),
                })
                return base
            if on_progress is not None and elapsed - last_tick >= _PROGRESS_INTERVAL:
                last_tick = elapsed
                try:
                    on_progress(elapsed)
                except Exception:
                    on_progress = None  # 回调异常不再重试
            time.sleep(_POLL_INTERVAL)
        out, err = collect_output()
        if live_enabled:
            try:
                push_live()
            except Exception:  # noqa: BLE001
                pass
    except Exception as e:  # noqa: BLE001
        base["error"] = f"命令执行失败：{e}"
        base["stderr"] = base["error"]
        base["duration_ms"] = int((time.monotonic() - started) * 1000)
        return base
    finally:
        # 后台启动的命令（父 shell 已退、子进程/服务仍在跑）：保留登记表，交给
        # _bash_monitor 与“停止”按钮管理；其余正常 unregister。
        if call_id:
            with _active_bash_lock:
                entry = _active_bash.get(call_id)
                background = _tracked_alive(entry)
            if not background:
                if entry and entry.get("job") is not None:
                    _win_close_job(entry.get("job"))
                unregister_bash(call_id)
            else:
                base["background"] = True
                with _active_bash_lock:
                    if call_id in _active_bash:
                        _active_bash[call_id]["background"] = True
        if tmp_dir:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    base["duration_ms"] = int((time.monotonic() - started) * 1000)
    out, t1 = _truncate(out or "", max_chars, head_ratio)
    err, t2 = _truncate(err or "", max_chars, head_ratio)
    base.update({
        "ok": proc.returncode == 0,
        "exit_code": proc.returncode,
        "stdout": out,
        "stderr": err,
        "truncated": t1 or t2,
    })
    if proc.returncode != 0 and not err:
        base["error"] = f"命令退出码 {proc.returncode}"
    if not base["ok"]:
        err_txt = f"{base.get('stderr') or ''} {base.get('error') or ''}"
        if any(k in err_txt for k in ("不是内部或外部命令", "command not found",
                                      "No such file or directory", "未找到命令")):
            tokens = _command_tokens(command)
            if shell_kind == "cmd" and any(t in _POSIX_ONLY_COMMANDS for t in tokens):
                extra = ("这条是 POSIX 命令：要么改写成 dir / type / findstr，"
                         "要么下次调用显式传 command_type=\"posix\"。")
            elif shell_kind != "cmd" and any(t in _WIN_ONLY_COMMANDS for t in tokens):
                extra = ("这条是 Windows 命令：要么改写，"
                         "要么下次调用传 command_type=\"cmd\"。")
            else:
                extra = "按系统提示【命令环境】里的默认 shell 与路径写法检查。"
            base["hint"] = (
                f"本次 shell 为 {base['env']}；「命令未找到」通常是语法与 shell 不匹配。"
                + extra + " 一条命令里不要混用两套语法。")
        elif (proc.returncode == 1 and not err and base["stdout"].strip()
              and any(k in command for k in ("grep", "|", ";", "&&"))):
            # `;` 串起来的探测命令很常见：末段 grep 无匹配 → 整体 exit 1，
            # 但前面几段的输出完全有效。不加说明时模型会把整条命令当失败重跑。
            base["hint"] = (
                "这是复合命令：退出码 1 通常来自末段 grep / 条件判断无匹配，"
                "且本次没有任何 stderr，前面几段的 stdout 仍然有效，不要判成整条失败。"
                "若希望整体返回 0，可在末段加 `|| true`。")
    return base


def _communicate(proc, timeout: float) -> tuple[str, str]:
    """读取进程输出并按编码智能解码（Popen 保持 bytes 模式）。"""
    out, err = proc.communicate(timeout=timeout)
    return _decode(out), _decode(err)


def _read_pipe(pipe) -> str:
    """安全读取已结束进程的管道残余输出。"""
    if pipe is None:
        return ""
    try:
        return _decode(pipe.read() or b"")
    except Exception:
        return ""


def _read_file_slice(path: str | None, offset: int,
                     limit: int = 65536) -> tuple[bytes, int]:
    """读临时输出文件从 offset 起的新增字节，返回 (字节, 新 offset)。"""
    if not path:
        return b"", offset
    try:
        with open(path, "rb") as fh:
            fh.seek(offset)
            raw = fh.read(limit)
        return raw, offset + len(raw)
    except OSError:
        return b"", offset


def _read_file_bytes(path: str | None) -> bytes:
    if not path:
        return b""
    try:
        with open(path, "rb") as fh:
            return fh.read()
    except OSError:
        return b""


def _decode(data: Any) -> str:
    """把 subprocess / HTTP 的 bytes 输出解码为字符串。

    Windows 下 Popen(text=True) 会按 locale(cp936) 解码，Git Bash 输出的 UTF-8
    中文会变成「鏃╀笂濂藉憖」。因此统一按 bytes 读取：先严格 UTF-8，
    失败再回落 GBK（Windows 原生命令 / GBK 文件），仍失败才带替换符兜底。
    """
    if data is None:
        return ""
    if isinstance(data, (bytes, bytearray)):
        raw = bytes(data)
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            try:
                return raw.decode("gbk")
            except UnicodeDecodeError:
                return raw.decode("utf-8", errors="replace")
    return str(data)


# bash 工具的 OpenAI function-calling schema
BASH_TOOL_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "run_bash",
        "description": (
            "在当前工作目录通过统一的 POSIX shell 执行一条命令，返回退出码与输出。"
            "Windows 与 Linux 使用同一套语法（ls / cat / grep / sed / 管道 / 重定向）；"
            "适用于查看文件、检索内容、运行构建与处理数据等本机操作。"
            "危险命令（如 rm -rf /）会被服务端拒绝。跑代码本体请改用 run_code。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "command": {
                    "type": "string",
                    "description": "要执行的命令（单行、非交互），一律按 POSIX 语法写。"
                                   "Windows 路径写 /f/project/... 或 F:/project/...；"
                                   "不要用 / 做全盘扫描。",
                },
                "command_type": {
                    "type": "string",
                    "enum": list(COMMAND_TYPES),
                    "description": "兼容参数，通常不要传：默认 posix，服务端已在启动时"
                                   "统一了 shell。只有写 Windows 原生命令时传 cmd"
                                   "（dir /b、findstr、reg），写 PowerShell 代码时传 powershell，"
                                   "直接写 Python 代码时传 python；服务端会在同一 shell 内桥接。"
                                   "省略 / auto = 默认 posix，仅强 Windows 命令自动桥接。",
                },
                "timeout": {
                    "type": "integer",
                    "description": "可选：超时秒数（默认取服务端配置，上限 300）",
                    "minimum": 1,
                },
            },
            "required": ["command"],
        },
    },
}


def bash_tool_schema() -> dict[str, Any]:
    """返回 bash 工具的 schema（副本）。"""
    import copy
    return copy.deepcopy(BASH_TOOL_SCHEMA)


# ===================== run_code 工具（运行时注册表） =====================
# 运行时放在**配置层**（tools.code.runtimes），不进 tools schema：新增 Python /
# Java / Node 环境只加一条记录，不会改变工具名与参数结构，也就不会白白破坏
# 所有历史会话的 KV 前缀（compute_identity 只看工具名顺序）。
_RUNTIME_DEFAULTS: dict[str, tuple[str, str]] = {
    # id -> (默认扩展名, 缺省可执行文件解析方式标记)
    "python": (".py", "python"),
    "py": (".py", "python"),
    "java": (".java", "java"),
    "node": (".js", "node"),
}


def _fallback_runtime_exe(rid: str, python_path: str | None = None) -> str:
    """注册表里 exe 留空时的兜底：服务进程解释器 / PATH 探测。"""
    if rid in ("python", "py"):
        return resolve_python(python_path)
    return shutil.which(rid) or ""


def resolve_runtime(rid: str, runtimes: Any = None,
                    python_path: str | None = None) -> tuple[dict | None, str]:
    """把 runtime 参数解析成一条可执行的运行时记录，返回 (记录, 错误)。

    注册表优先；未登记的 python / java / node 等语言名允许自动探测，方便
    零配置起步。exe 可以是文件也可以是环境目录（复用 _explicit_exe）。
    """
    key = str(rid or "").strip().lower()
    if not key:
        return None, "runtime 不能为空（可用 id 见系统提示【命令环境】）"
    items = [r for r in (runtimes or []) if isinstance(r, dict)]
    for r in items:
        if str(r.get("id") or "").strip().lower() != key:
            continue
        raw = str(r.get("exe") or "").strip()
        exe = (_explicit_exe(raw, subs=_PYTHON_SUBPATHS + (
                   "java.exe", "java", "bin/java", "node.exe", "node", "bin/node"))
               if raw else _fallback_runtime_exe(key, python_path))
        if not exe:
            return None, (f"运行时 {key} 的可执行文件无效：{raw or '自动探测失败'}；"
                          "请在设置 → Agent 工具 → 代码执行的运行时列表里修正路径。")
        ext = str(r.get("ext") or _RUNTIME_DEFAULTS.get(key, (".txt", ""))[0])
        return {**r, "id": key, "exe": exe, "ext": ext}, ""
    exe = _fallback_runtime_exe(key, python_path)
    if not exe:
        return None, (f"未知运行时 {key!r}；请在设置 → Agent 工具 → 代码执行里"
                      "用「添加运行时」登记，或检查系统提示【命令环境】里的可用 id。")
    return {"id": key, "label": key, "exe": exe,
            "ext": _RUNTIME_DEFAULTS.get(key, (".txt", ""))[0],
            "template": ""}, ""


# ----------------------- Java 单文件执行 -----------------------
# JDK 8 没有 source-file mode（JDK 11 才支持 `java Foo.java`），旧实现统一拼
# `{java.exe} {临时脚本}`：JDK 8 会把 Windows 路径当类名，报「找不到或无法加载
# 主类 C:.Users...」；而 javac 又要求 public 类名与文件名一致，所以临时文件名
# 也不能是 run_code_<hash>.java。这里统一走「写 <ClassName>.java → javac -d
# 独立目录 → java -cp . <全限定类名>」，JDK 8/11/17/21 都能跑，中文也稳定。
_JAVA_PKG_RE = re.compile(r"^\s*package\s+([\w.]+)\s*;", re.M)
_JAVA_PUBLIC_TYPE_RE = re.compile(
    r"\bpublic\s+(?:(?:final|abstract|sealed|non-sealed|static)\s+)*"
    r"(?:class|interface|enum|record)\s+([A-Za-z_$][\w$]*)")
_JAVA_ANY_TYPE_RE = re.compile(
    r"\b(?:class|interface|enum|record)\s+([A-Za-z_$][\w$]*)")


def _java_main_class(source: str) -> tuple[str, str]:
    """从源码里取主类名与包名；注释 / 字符串里的伪 class 先剥掉。"""
    src = re.sub(r"/\*.*?\*/", " ", source or "", flags=re.S)
    src = re.sub(r"//[^\n]*", " ", src)
    src = re.sub(r'"(?:\\.|[^"\\])*"', '""', src)
    src = re.sub(r"'(?:\\.|[^'\\])*'", "''", src)
    m = _JAVA_PUBLIC_TYPE_RE.search(src) or _JAVA_ANY_TYPE_RE.search(src)
    pkg = _JAVA_PKG_RE.search(src)
    return (m.group(1) if m else ""), (pkg.group(1) if pkg else "")


def _build_java_command(*, exe: str, script: str, source: str, extra: str,
                        prof: Any, cwd: str | None, call_id: str | None,
                        from_file: bool = False) -> tuple[str, str]:
    """构造 javac + java 命令，返回 (命令, 展示用的脚本路径)。

    返回空命令表示条件不具备（无类名 / 无 javac / 写文件失败），调用方回落到
    旧的 source-file mode，保证 JDK 11+ 的自定义用法不被破坏。
    """
    cls, pkg = _java_main_class(source)
    if not cls:
        return "", script
    javac = os.path.join(os.path.dirname(exe),
                         "javac.exe" if os.name == "nt" else "javac")
    if not os.path.isfile(javac):
        javac = shutil.which("javac") or ""
    if not javac:
        return "", script
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", str(call_id or "run"))[-12:]
    workdir = os.path.join(os.path.abspath(str(cwd or os.getcwd())),
                           ".dsone", "tmp", "java_" + safe)
    try:
        os.makedirs(workdir, exist_ok=True)
    except OSError:
        return "", script
    display = script
    if from_file:
        src_q = _quote_shell_exe(script, prof)
        srcdir_q = _quote_shell_exe(os.path.dirname(script), prof)
    else:
        try:
            display = os.path.join(workdir, cls + ".java")
            with open(display, "w", encoding="utf-8", newline="\n") as f:
                f.write(source)
        except OSError:
            return "", script
        src_q = shlex.quote(cls + ".java")
        srcdir_q = "."
    fqcn = f"{pkg}.{cls}" if pkg else cls
    command = (f"cd {_quote_shell_exe(workdir, prof)} && "
               f"{_quote_shell_exe(javac, prof)} -encoding UTF-8 "
               f"-sourcepath {srcdir_q} -d . {src_q} && "
               f"{_quote_shell_exe(exe, prof)} -Dfile.encoding=UTF-8 "
               f"-cp . {fqcn}{extra}")
    return command, display


def _empty_exec_result(env: str = "") -> dict[str, Any]:
    """与 run_bash 同形的失败结果，前端卡片不需要为 run_code 写第二套渲染。"""
    return {"env": env, "command_type": "posix", "ok": False,
            "exit_code": None, "stdout": "", "stderr": "", "truncated": False,
            "error": "", "duration_ms": 0, "killed_by_user": False,
            "background": False}


def run_code(runtime: str, code: str | None = None, file: str | None = None,
             args: str | None = None,
             cfg: dict | None = None, cwd: str | None = None,
             on_progress: Callable[[float], None] | None = None,
             on_live: Callable[[str, str], None] | None = None,
             call_id: str | None = None, req_id: str | None = None,
             task_index: int | None = None) -> dict[str, Any]:
    """按运行时注册表执行一段代码 / 一个脚本文件，复用 run_bash 的全部执行内核。

    代码先写进 ``<cwd>/.dsone/tmp/`` 再交给解释器：既不跟 shell 的嵌套引号
    搏斗（``python -c "..."`` 在 bash 里极易出错），也让 Java 这类「吃文件」
    的运行时有统一语义。该目录被 file_diff 的 INTERNAL_NAMES 排除，不会把
    临时脚本当成用户改动刷进 diff。
    """
    bash_cfg = dict(cfg or {})
    # 脚本落在 <cwd>/.dsone/tmp/ 内，写边界已经受控；不必再因首词是 python/java
    # 触发「不透明命令」审批（那条规则针对的是 python -c 这类任意代码参数）。
    bash_cfg["_skip_opaque"] = True
    prof = platform_profile(bash_cfg.get("bash_path"))
    base = _empty_exec_result(prof.shell_label)
    code_cfg = TOOLS_CONFIG.get("code") or {}
    rec, err = resolve_runtime(
        runtime, code_cfg.get("runtimes"),
        python_path=(TOOLS_CONFIG.get("bash") or {}).get("python_path"))
    if err:
        base.update({"error": err, "stderr": err,
                     "runtime": str(runtime or "")})
        return base

    if code and str(code).strip():
        workdir = os.path.join(os.path.abspath(str(cwd or os.getcwd())),
                               ".dsone", "tmp")
        try:
            os.makedirs(workdir, exist_ok=True)
        except OSError as exc:
            msg = f"无法创建代码临时目录：{exc}"
            base.update({"error": msg, "stderr": msg, "runtime": rec["id"]})
            return base
        safe = re.sub(r"[^A-Za-z0-9_-]", "_", str(call_id or "run"))[-12:]
        script = os.path.join(workdir, f"run_code_{safe}{rec.get('ext') or '.txt'}")
        try:
            with open(script, "w", encoding="utf-8", newline="\n") as f:
                f.write(str(code))
        except OSError as exc:
            msg = f"写入代码文件失败：{exc}"
            base.update({"error": msg, "stderr": msg, "runtime": rec["id"]})
            return base
    elif file and str(file).strip():
        script = os.path.abspath(os.path.join(str(cwd or os.getcwd()),
                                              str(file)))
        if not os.path.isfile(script):
            msg = f"脚本文件不存在：{script}"
            base.update({"error": msg, "stderr": msg, "runtime": rec["id"]})
            return base
    else:
        msg = "必须提供 code（代码本体）或 file（脚本路径）之一"
        base.update({"error": msg, "stderr": msg, "runtime": rec["id"]})
        return base

    extra = ""
    if args and str(args).strip():
        try:
            extra = " " + " ".join(shlex.quote(x)
                                   for x in shlex.split(str(args)))
        except ValueError as exc:
            msg = f"args 解析失败：{exc}"
            base.update({"error": msg, "stderr": msg, "runtime": rec["id"]})
            return base

    exe_q = _quote_shell_exe(rec["exe"], prof)
    path_q = shlex.quote(_msys_path(script) if prof.path_style == "msys"
                         else script.replace("\\", "/"))
    template = str(rec.get("template") or "").strip()
    command = ""
    if template:
        command = (template.replace("{exe}", exe_q).replace("{file}", path_q)
                   .replace("{args}", extra.strip()))
    elif str(rec.get("ext") or "").lower() == ".java":
        from_file = not (code and str(code).strip())
        if from_file:
            try:
                with open(script, "r", encoding="utf-8", errors="replace") as f:
                    java_source = f.read()
            except OSError:
                java_source = ""
        else:
            java_source = str(code)
        command, java_display = _build_java_command(
            exe=rec["exe"], script=script, source=java_source, extra=extra,
            prof=prof, cwd=cwd, call_id=call_id, from_file=from_file)
        if command:
            script = java_display
    if not command:
        # JDK 11+ 的 source-file mode / 自定义 template / 无法解析类名时的回落。
        command = f"{exe_q} {path_q}{extra}"

    result = run_bash(command, cfg=bash_cfg, cwd=cwd,
                      on_progress=on_progress, on_live=on_live,
                      call_id=call_id, req_id=req_id, task_index=task_index,
                      command_type="posix")
    result["runtime"] = rec["id"]
    result["script"] = script
    return result


CODE_TOOL_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "run_code",
        "description": (
            "用已登记的运行时执行代码：传 runtime（运行时 id，见系统提示"
            "【命令环境】）+ code（代码本体）或 file（脚本路径）。"
            "服务端把代码写入会话临时目录后交给解释器，结果与 run_bash 同结构"
            "（ok / exit_code / stdout / stderr），并额外回告 runtime / script。"
            "适合 Python / Java 单文件源码 / Node 片段；Maven 项目构建等仍用 run_bash。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "runtime": {
                    "type": "string",
                    "description": "运行时 id（如 python、java、myenv）；可用 id 见"
                                   "系统提示【命令环境】的「已登记运行时」。",
                },
                "code": {
                    "type": "string",
                    "description": "代码本体。与 file 二选一；不要带 shebang 之外的"
                                   "shell 包装，也不要写 python -c 之类的前缀。",
                },
                "file": {
                    "type": "string",
                    "description": "要执行的脚本路径（相对当前工作空间或绝对路径），"
                                   "与 code 二选一。",
                },
                "args": {
                    "type": "string",
                    "description": "可选：传给脚本的额外命令行参数（按 POSIX 分词）。",
                },
            },
            "required": ["runtime"],
        },
    },
}


def code_tool_schema() -> dict[str, Any]:
    """返回 run_code 工具的 schema（副本）。"""
    import copy
    return copy.deepcopy(CODE_TOOL_SCHEMA)


# ===================== run_tasks 工具（任务拆分执行） =====================
# 让 Agent 自己判断“需求能否拆成多个子任务”：能拆则一次给出全部子任务，
# 由后端按 group 并行/分批执行，各子任务独立成块流式回显；执行完把所有
# 结果交回 Agent 做综合回答。与 bash 一样受服务端 tools.run_tasks.enabled
# 双保险控制（前端面板开关 + 服务端配置）。

RUN_TASKS_TOOL_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "run_tasks",
        "description": (
            "把当前用户需求拆成多个子任务并立即并行/分批执行。仅当需求包含两个以上"
            "彼此独立、可分别完成的子目标时使用；单一问题直接回答即可，不要滥用。"
            "每个子任务需自包含（子任务看不到原始需求全文）。group 相同=可并行执行，"
            "不同=按序号先后执行。执行完毕后你会收到所有子任务的结果，请综合后回答。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "need_summary": {
                    "type": "boolean",
                    "description": (
                        "是否需要在子任务跑完后由你再做一次综合汇总调用。"
                        "true（默认）=各子任务结果需要融合、对比、去重，或要回答一个综合性问题；"
                        "false=各子任务结果本身就是交付物（彼此独立、用户要的就是分别的结果），"
                        "此时跳过汇总调用，直接展示各子任务结果，节省 token。"
                    ),
                },
                "tasks": {
                    "type": "array",
                    "description": "子任务清单（2~6 个为宜）",
                    "items": {
                        "type": "object",
                        "properties": {
                            "title": {
                                "type": "string",
                                "description": "简短中文标题（不超过 20 字）",
                            },
                            "instruction": {
                                "type": "string",
                                "description": "该子任务要执行的具体指令（自包含、清晰、可直接照做）",
                            },
                            "group": {
                                "type": "integer",
                                "description": "执行批次序号（从 1 开始）：相同 group 并行，不同 group 按序执行；不填则视为可并行",
                                "minimum": 1,
                            },
                        },
                        "required": ["title", "instruction"],
                    },
                },
            },
            "required": ["tasks"],
        },
    },
}


def run_tasks_tool_schema() -> dict:
    """返回 run_tasks 工具的 schema（副本）。"""
    import copy
    return copy.deepcopy(RUN_TASKS_TOOL_SCHEMA)


# ===================== websearch 工具（网页搜索） =====================
# 让 Agent 在不操作本机文件的前提下查询互联网：给定关键词，抓取搜索结果
# （标题 / 链接 / 摘要）并回喂给模型，用于回答时效性问题、查资料、核实事实。
#
# 支持三种搜索源（provider），按「主源 + fallback」顺序自动切换：
#   searxng     —— 自建 SearXNG：优先 /search?format=json，JSON 接口被禁用时
#                  回落解析 HTML 结果页；endpoint 填服务基址（如 http://host:6767）
#   bing        —— 本机直连 Bing HTML（免 key；国内网络可达时的兜底源）
#   duckduckgo  —— 旧版 DuckDuckGo lite HTML（常被限流 / 不可达，仅保留兼容）
# 主源失败或返回 0 条时依次尝试 fallback（逗号分隔）。全失败时把每个源的
# **真实原因**（连接失败 / 上游引擎超时 / 页面解析不到结果）拼进 error，
# 不再只丢一句「未解析到任何搜索结果」让人无从排查。
#
# endpoint 只对主 provider 生效；回退源一律用各自内置地址，避免把内网
# SearXNG 地址误当成公网引擎去请求。

# websearch 兜底配置（config.json / 前端未提供时使用）
_DEFAULT_WEBSEARCH_CFG: dict[str, Any] = {
    "enabled": False,
    "provider": "searxng",       # 主搜索源
    "endpoint": "",              # 空 = 按 provider 回落内置地址
    "engines": "",               # SearXNG 引擎白名单（逗号分隔）；空 = 服务端默认
    "language": "",              # 搜索语言（如 zh-CN）；空 = 服务端默认
    "fallback": "bing",          # 主源失败时的备用源（逗号分隔，空 = 不回退）
    "max_results": 5,            # 单次搜索回喂的最大结果条数
    "timeout_seconds": 20,       # 单个搜索源的请求超时（秒）
    "user_agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
    ),
}

_VALID_PROVIDERS: tuple[str, ...] = ("searxng", "bing", "duckduckgo")
_PROVIDER_ENDPOINTS: dict[str, str] = {
    "searxng": "http://127.0.0.1:8080",
    "bing": "https://www.bing.com/search",
    "duckduckgo": "https://lite.duckduckgo.com/lite/",
}
_PROVIDER_LABELS: dict[str, str] = {
    "searxng": "SearXNG", "bing": "Bing", "duckduckgo": "DuckDuckGo",
}

# 搜索接口返回解析：DuckDuckGo lite 的每条结果是 <a class="result-link"> 包裹
# 的标题 + 一段结果正文，正文里另有 result-snippet。这里用宽松正则兜底多种结构。
_RE_RESULT_LINK = re.compile(
    r"<a[^>]*class=\"[^\"]*result-link[^\"]*\"[^>]*href=\"([^\"]+)\"[^>]*>(.*?)</a>",
    re.IGNORECASE | re.DOTALL,
)
_RE_RESULT_SNIPPET = re.compile(
    r"<a[^>]*class=\"[^\"]*result-snippet[^\"]*\"[^>]*>(.*?)</a>",
    re.IGNORECASE | re.DOTALL,
)


ORCHESTRATE_TOOL_SCHEMA = {
    "type": "function",
    "function": {
        "name": "orchestrate",
        "description": (
            "启动多 agent 编排（supervisor-worker + 持久黑板）：适合包含多个相互依赖、"
            "需要多轮规划与改派的复杂长任务（如：调研多个主题后写综合报告、"
            "多模块代码改造、需要分阶段验证的流程）。supervisor 会循环读黑板、"
            "动态派 worker、可纠偏改派，worker 用真实工具集执行，结果写回黑板。"
            "与 run_tasks 的区别：run_tasks 一次性拆完并行跑、无中间状态；"
            "orchestrate 多波次、有共享黑板、可断点续跑。简单任务不要用它。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "goal": {
                    "type": "string",
                    "description": "总目标：要完成什么、产出什么（supervisor 据此拆解与验收）",
                },
                "max_waves": {
                    "type": "integer",
                    "description": "可选：supervisor 最多规划几波（默认 5，上限 8）",
                },
                "max_workers": {
                    "type": "integer",
                    "description": "可选：每波最多并行几个 worker（默认 4，上限 6）",
                },
            },
            "required": ["goal"],
        },
    },
}


def orchestrate_tool_schema() -> dict:
    return ORCHESTRATE_TOOL_SCHEMA


def _strip_html(text: str) -> str:
    """去掉 HTML 标签 / 还原实体并压缩空白（搜索结果喂回模型前清洗）。"""
    if not text:
        return ""
    import html as _html
    text = re.sub(r"<[^>]+>", " ", text)
    # Bing 摘要里混有 &ensp; / &#183; 等实体，逐个手写替换覆盖不全，
    # 统一交给标准库 html.unescape（含数字实体 / 命名实体）。
    text = _html.unescape(text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def _decode_duckgo_html(html: str, max_results: int) -> list[dict[str, str]]:
    """解析 DuckDuckGo lite 结果页，返回 [{title, url, snippet}]。"""
    # 摘要与标题分属两个 <a>，先抽出所有摘要，再按顺序对齐到各 result-link
    snippets = [_strip_html(s) for s in _RE_RESULT_SNIPPET.findall(html)]
    results: list[dict[str, str]] = []
    for i, (url, raw_title) in enumerate(_RE_RESULT_LINK.findall(html)):
        title = _strip_html(raw_title)
        if not title and not url:
            continue
        # DuckDuckGo 结果链接是 /l/?uddg=<urlencoded> 形式的重定向，需还原真实 URL
        real_url = url
        m = re.search(r"uddg=([^&\"]+)", url)
        if m:
            try:
                import urllib.parse
                real_url = urllib.parse.unquote(m.group(1))
            except Exception:
                real_url = url
        snippet = snippets[i] if i < len(snippets) else ""
        results.append({"title": title, "url": real_url, "snippet": snippet})
        if len(results) >= max_results:
            break
    return results


# ---- SearXNG HTML 结果页（JSON 接口被禁用时回落；simple 主题结构） ----
_RE_SX_ARTICLE = re.compile(
    r"<article[^>]*class=\"[^\"]*\bresult\b[^\"]*\"[^>]*>(.*?)</article>",
    re.IGNORECASE | re.DOTALL,
)
_RE_SX_TITLE = re.compile(
    r"<h3[^>]*>\s*<a[^>]*href=\"([^\"]+)\"[^>]*>(.*?)</a>",
    re.IGNORECASE | re.DOTALL,
)
_RE_SX_CONTENT = re.compile(
    r"<p[^>]*class=\"[^\"]*\bcontent\b[^\"]*\"[^>]*>(.*?)</p>",
    re.IGNORECASE | re.DOTALL,
)


def _decode_searxng_html(html: str, max_results: int) -> list[dict[str, str]]:
    """解析 SearXNG HTML 结果页，返回 [{title, url, snippet}]。"""
    results: list[dict[str, str]] = []
    for block in _RE_SX_ARTICLE.findall(html):
        m = _RE_SX_TITLE.search(block)
        if not m:
            continue
        s = _RE_SX_CONTENT.search(block)
        results.append({"title": _strip_html(m.group(2)),
                        "url": _strip_html(m.group(1)),
                        "snippet": _strip_html(s.group(1)) if s else ""})
        if len(results) >= max_results:
            break
    return results


# ---- Bing HTML 结果页（<li class="b_algo"> 块，cn.bing.com 同结构） ----
_RE_BING_BLOCK = re.compile(
    r"<li[^>]*class=\"[^\"]*\bb_algo\b[^\"]*\"[^>]*>(.*?)</li>",
    re.IGNORECASE | re.DOTALL,
)
_RE_BING_TITLE = re.compile(
    r"<h2[^>]*>\s*<a[^>]*href=\"([^\"]+)\"[^>]*>(.*?)</a>",
    re.IGNORECASE | re.DOTALL,
)
_RE_BING_SNIPPET = re.compile(r"<p[^>]*>(.*?)</p>", re.IGNORECASE | re.DOTALL)


def _decode_bing_html(html: str, max_results: int) -> list[dict[str, str]]:
    """解析 Bing 结果页，返回 [{title, url, snippet}]。"""
    results: list[dict[str, str]] = []
    for block in _RE_BING_BLOCK.findall(html):
        m = _RE_BING_TITLE.search(block)
        if not m:
            continue
        s = _RE_BING_SNIPPET.search(block)
        results.append({"title": _strip_html(m.group(2)),
                        "url": _strip_html(m.group(1)),
                        "snippet": _strip_html(s.group(1)) if s else ""})
        if len(results) >= max_results:
            break
    return results


# ---- SearXNG JSON API ----
def _decode_searxng_json(text: str, max_results: int) -> tuple[list[dict[str, str]], list[str]]:
    """解析 /search?format=json，返回 (结果, 上游引擎告警列表)。"""
    data = json.loads(text)
    if not isinstance(data, dict):
        return [], []
    results: list[dict[str, str]] = []
    for item in (data.get("results") or []):
        if not isinstance(item, dict):
            continue
        title = _strip_html(str(item.get("title") or ""))
        url = str(item.get("url") or "").strip()
        snippet = _strip_html(str(item.get("content") or ""))
        if not title and not url and not snippet:
            continue
        results.append({"title": title, "url": url, "snippet": snippet})
        if len(results) >= max_results:
            break
    # 计算 / 定义类查询有时只给 answers 而不给 results
    if not results:
        for item in (data.get("answers") or []):
            if not isinstance(item, dict):
                continue
            ans = _strip_html(str(item.get("answer") or item.get("content") or ""))
            if ans:
                results.append({"title": ans[:120],
                                "url": str(item.get("url") or ""), "snippet": ""})
                break
    notes: list[str] = []
    for pair in (data.get("unresponsive_engines") or []):
        if isinstance(pair, (list, tuple)) and len(pair) >= 2:
            notes.append(f"{pair[0]}({pair[1]})")
        elif isinstance(pair, str):
            notes.append(pair)
    return results[:max_results], notes


# ---- HTTP 请求：本机 / 内网地址强制绕过系统代理 ----
_PRIVATE_HOST_RE = re.compile(r"^172\.(\d+)\.")


def _is_private_host(host: str) -> bool:
    """系统代理常会拦掉 127.0.0.1 / 192.168.x 请求，内网 SearXNG 必须直连。"""
    host = (host or "").lower().strip("[]")
    if host in ("localhost", "127.0.0.1", "::1", ""):
        return True
    if host.startswith(("192.168.", "10.", "169.254.")):
        return True
    m = _PRIVATE_HOST_RE.match(host)
    return bool(m and 16 <= int(m.group(1)) <= 31)


def _http_get(url: str, timeout: int, user_agent: str,
              accept: str = "*/*") -> tuple[bytes, str]:
    """发一次 GET，返回 (原始 bytes, Content-Type)；异常由调用方转成中文原因。"""
    import urllib.request
    from urllib.parse import urlparse
    req = urllib.request.Request(url, headers={"User-Agent": user_agent,
                                               "Accept": accept})
    if _is_private_host(urlparse(url).hostname or ""):
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=timeout) as resp:
            return resp.read(), resp.headers.get("Content-Type", "")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read(), resp.headers.get("Content-Type", "")


def _endpoint_for(provider: str, cfg: dict) -> str:
    """endpoint 只认主 provider；域名不符的回退源一律用内置地址。"""
    ep = str(cfg.get("endpoint") or "").strip()
    default = _PROVIDER_ENDPOINTS[provider]
    if not ep:
        return default
    if provider == "duckduckgo" and "duckduckgo.com" not in ep:
        return default
    if provider == "bing" and "bing.com" not in ep:
        return default
    return ep


def _searxng_search_url(base: str) -> str:
    """基址 / 完整 /search 地址 / 子路径部署，统一归一化成 <base>/search。"""
    base = base.strip().rstrip("/")
    if base.endswith("/search"):
        base = base[: -len("/search")]
    return base + "/search"


def _search_searxng(query: str, cfg: dict, timeout: int,
                    max_results: int) -> tuple[list[dict[str, str]], str]:
    """SearXNG：优先 JSON API，接口不可用 / 返回 HTML 时回落解析结果页。"""
    import urllib.parse
    ua = cfg.get("user_agent") or _DEFAULT_WEBSEARCH_CFG["user_agent"]
    base = _searxng_search_url(_endpoint_for("searxng", cfg))
    params: dict[str, str] = {"q": query, "format": "json"}
    engines = str(cfg.get("engines") or "").strip()
    language = str(cfg.get("language") or "").strip()
    if engines:
        params["engines"] = engines
    if language:
        params["language"] = language
    try:
        raw, ctype = _http_get(base + "?" + urllib.parse.urlencode(params),
                               timeout, ua, "application/json")
        text = _decode(raw)
        if "json" in ctype.lower() or text.lstrip().startswith("{"):
            hits, notes = _decode_searxng_json(text, max_results)
            if hits:
                return hits, ""
            detail = "、".join(notes[:6]) if notes else "results 为空"
            return [], (f"返回 0 条结果（上游引擎：{detail}）；"
                        "请检查该服务的引擎能否访问外网 / 是否已启用可用引擎")
        # 服务端关掉了 format=json，直接给 HTML 结果页
        html_hits = _decode_searxng_html(text, max_results)
        if html_hits:
            return html_hits, ""
        return [], "返回页面里未解析到结果（页面结构可能已变化）"
    except Exception as e:  # noqa: BLE001
        # JSON 接口 403/404 很常见：再试一次纯 HTML 查询页，别直接判死
        try:
            html_params = {k: v for k, v in params.items() if k != "format"}
            raw, _ = _http_get(base + "?" + urllib.parse.urlencode(html_params),
                               timeout, ua, "text/html")
            html_hits = _decode_searxng_html(_decode(raw), max_results)
            if html_hits:
                return html_hits, ""
            return [], f"JSON 接口不可用（{e}），HTML 结果页也未解析到结果"
        except Exception as e2:  # noqa: BLE001
            return [], f"请求失败：{e}；HTML 回落也失败：{e2}"


def _search_html_provider(provider: str, query: str, cfg: dict, timeout: int,
                          max_results: int) -> tuple[list[dict[str, str]], str]:
    """Bing / DuckDuckGo lite：抓 HTML 结果页再解析。"""
    import urllib.parse
    ua = cfg.get("user_agent") or _DEFAULT_WEBSEARCH_CFG["user_agent"]
    ep = _endpoint_for(provider, cfg)
    params: dict[str, str] = {"q": query}
    if provider == "bing":
        language = str(cfg.get("language") or "").strip()
        if language:
            params["setlang"] = language.split("-")[0]
    url = ep + ("&" if "?" in ep else "?") + urllib.parse.urlencode(params)
    try:
        raw, _ = _http_get(url, timeout, ua, "text/html")
    except Exception as e:  # noqa: BLE001
        return [], f"请求失败：{e}"
    html = _decode(raw)
    hits = (_decode_duckgo_html(html, max_results) if provider == "duckduckgo"
            else _decode_bing_html(html, max_results))
    if not hits:
        return [], "页面未解析到结果（结构变化 / 被限流 / 需要验证码）"
    return hits, ""


def _search_once(provider: str, query: str, cfg: dict, timeout: int,
                 max_results: int) -> tuple[list[dict[str, str]], str]:
    """单个搜索源：返回 (结果, 失败原因)。失败必须说真因，不泛化。"""
    if provider == "searxng":
        return _search_searxng(query, cfg, timeout, max_results)
    if provider in ("bing", "duckduckgo"):
        return _search_html_provider(provider, query, cfg, timeout, max_results)
    return [], f"未知搜索源：{provider}"


def _format_websearch_results(query: str, results: list[dict[str, str]],
                              provider: str, note: str = "") -> str:
    """把结构化结果格式化为卡片 stdout（模型也会读到）。"""
    lines = [f"搜索：{query}（来源：{_PROVIDER_LABELS.get(provider, provider)}）"]
    if note:
        lines.append(f"注：{note}")
    for i, r in enumerate(results, 1):
        lines.append(f"{i}. {r['title'] or '(无标题)'}")
        if r.get("url"):
            lines.append(f"   {r['url']}")
        if r.get("snippet"):
            lines.append(f"   {r['snippet']}")
    return "\n".join(lines)


def run_websearch(
    query: str,
    cfg: dict | None = None,
    on_progress: Callable[[float], None] | None = None,
) -> dict[str, Any]:
    """
    对互联网做一次网页搜索，返回结构化结果（可 JSON 序列化后喂回模型）。

    参数:
        query: 搜索关键词（中英文皆可）。
        cfg:   websearch 配置（provider / endpoint / engines / language /
               fallback / max_results / timeout_seconds）。
        on_progress: 可选心跳回调（参数为已等待秒数 float），供上层推 SSE 进度。

    返回:
        {
          "ok": bool,
          "query": str,
          "results": [{"title","url","snippet"}, ...],
          "count": int,
          "provider": str,  # 实际出结果的搜索源
          "stdout": str,    # 格式化后的纯文本（供前端卡片直接展示）
          "error": str,     # 失败原因：每个尝试过的源各一条真实原因
          "duration_ms": int,
        }
    """
    cfg = {**_DEFAULT_WEBSEARCH_CFG, **(cfg or {})}
    query = (query or "").strip()
    started = time.monotonic()
    if not query:
        # 别只说「为空」：模型（尤其是小量化模型）常常是把历史参数占位符
        # 当模板照抄了，含糊的报错只会让它原样再错一轮。这里直接给出正确
        # 参数形态，让工具结果本身就能完成纠正。
        hint = ("搜索关键词为空：本次调用没有拿到 query 参数。"
                "请重新调用 websearch 并传入真实搜索词，"
                "例如 {\"query\": \"2026年11月 好看的电影 推荐\"}；"
                "历史记录里的 {\"_note\": ...} 是占位标记，禁止当作参数照抄。")
        return {"ok": False, "query": query, "results": [], "count": 0,
                "provider": "", "stdout": "", "error": hint,
                "duration_ms": 0}

    max_results = max(1, int(cfg.get("max_results") or 5))
    try:
        timeout = max(1, int(cfg.get("timeout_seconds") or 20))
    except (TypeError, ValueError):
        timeout = 20

    provider = str(cfg.get("provider") or "searxng").strip().lower()
    if provider not in _VALID_PROVIDERS:
        provider = "searxng"
    fallback = [p.strip().lower()
                for p in str(cfg.get("fallback") or "").replace("，", ",").split(",")
                if p.strip()]
    chain = [provider] + [p for p in fallback
                          if p in _VALID_PROVIDERS and p != provider]

    attempts: list[tuple[str, str]] = []
    for p in chain:
        if on_progress:
            try:
                on_progress(time.monotonic() - started)
            except Exception:  # noqa: BLE001
                pass
        hits, err = _search_once(p, query, cfg, timeout, max_results)
        if hits:
            note = ""
            if p != provider:
                reason = attempts[-1][1] if attempts else "无结果"
                note = (f"主源 {_PROVIDER_LABELS.get(provider, provider)} 未取到结果"
                        f"（{reason}），已自动切换到 {_PROVIDER_LABELS.get(p, p)}")
            return {
                "ok": True, "query": query, "results": hits, "count": len(hits),
                "provider": p,
                "stdout": _format_websearch_results(query, hits, p, note),
                "error": "", "duration_ms": int((time.monotonic() - started) * 1000),
            }
        attempts.append((p, err))

    error = "；".join(f"{_PROVIDER_LABELS.get(pp, pp)}：{reason}"
                     for pp, reason in attempts)
    return {"ok": False, "query": query, "results": [], "count": 0,
            "provider": "", "stdout": "", "error": error,
            "duration_ms": int((time.monotonic() - started) * 1000)}


# websearch 工具的 OpenAI function-calling schema
WEBSEARCH_TOOL_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "websearch",
        "description": (
            "对互联网做一次网页搜索，返回搜索结果的标题、链接与摘要。"
            "适用于回答时效性问题、查询资料、核实事实或寻找外部信息；"
            "与操作本机文件的 bash 不同，它只查网页、不改文件。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "搜索关键词（中英文皆可，尽量具体）",
                },
                "max_results": {
                    "type": "integer",
                    "description": "可选：最多返回多少条结果（默认取服务端配置，上限 10）",
                    "minimum": 1,
                    "maximum": 10,
                },
            },
            "required": ["query"],
        },
    },
}


def websearch_tool_schema() -> dict[str, Any]:
    """返回 websearch 工具的 schema（副本）。"""
    import copy
    return copy.deepcopy(WEBSEARCH_TOOL_SCHEMA)


# ===================== webfetch 工具（网页抓取） =====================
# 与 websearch 配对：websearch 找链接，webfetch 读原文。零第三方依赖：
#   · urllib 手动管理重定向（逐跳重新校验目标，防止 302 绕过内网黑名单）；
#   · html.parser.HTMLParser 把 HTML 转成轻量 Markdown 风格纯文本；
#   · 响应体按 max_bytes 截断、正文按 max_chars 截断，避免一个页面吃满上下文。
# 安全默认：拒绝 127.0.0.1 / 192.168.x / 解析到私网的域名（SSRF 防护）；
# allow_private=true 才放行，且内网请求与 websearch 一样强制绕系统代理。
# 正文只在 stdout 里出现一份 —— tool_result 整个 JSON 会回喂模型，若再单独
# 放一个 content 字段，长页面会白白翻倍占用上下文。

_DEFAULT_WEBFETCH_CFG: dict[str, Any] = {
    "enabled": False,
    "max_chars": 12000,            # 回喂正文上限（字符）
    "timeout_seconds": 20,         # 单次抓取超时（秒）
    "max_bytes": 2000000,          # 响应体读取上限（字节）
    "max_redirects": 3,            # 最大跳转次数（逐跳校验）
    "allow_private": False,        # 默认拒绝内网 / 本机地址
    "verify_ssl": True,            # 校验 HTTPS 证书（内网自签 / 代理证书环境可临时关闭）
}

_WEBFETCH_BLOCK_TAGS = {
    "p", "div", "section", "article", "main", "ul", "ol", "dl", "dt", "dd",
    "table", "thead", "tbody", "tr", "blockquote", "header", "footer", "nav",
    "aside", "figure", "figcaption", "hr", "pre", "h1", "h2", "h3", "h4", "h5", "h6",
}
_WEBFETCH_SKIP_TAGS = {
    "script", "style", "noscript", "template", "svg", "iframe", "object", "title",
}
_RE_WEBFETCH_TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_RE_WEBFETCH_HTML = re.compile(r"<!doctype\s+html|<html[\s>]", re.IGNORECASE)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """禁用 urllib 自动跟随重定向，改由 _fetch_raw 逐跳校验后再请求。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        return None


class _TextExtractor(HTMLParser):
    """HTML → 纯文本：保留标题层级、列表、表格分隔与链接地址。"""

    def __init__(self, base_url: str = ""):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.base_url = base_url
        self._skip = 0
        self._pre = 0
        self._href: str | None = None

    def handle_starttag(self, tag, attrs):  # noqa: D102
        tag = tag.lower()
        if tag in _WEBFETCH_SKIP_TAGS:
            self._skip += 1
            return
        if self._skip:
            return
        if tag == "br":
            self.parts.append("\n")
        elif tag == "li":
            self.parts.append("\n- ")
        elif tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self.parts.append("\n" + "#" * int(tag[1]) + " ")
        elif tag in _WEBFETCH_BLOCK_TAGS:
            self.parts.append("\n")
        if tag == "pre":
            self._pre += 1
        elif tag in ("td", "th"):
            self.parts.append(" | ")
        elif tag == "a":
            href = dict(attrs).get("href") or ""
            if href and not href.lower().startswith(("#", "javascript:", "mailto:", "data:")):
                self._href = urllib.parse.urljoin(self.base_url, href)
                self.parts.append("[")
            else:
                self._href = None
        elif tag == "img":
            alt = (dict(attrs).get("alt") or "").strip()
            if alt:
                self.parts.append(f" [图片：{alt}] ")

    def handle_endtag(self, tag):  # noqa: D102
        tag = tag.lower()
        if tag in _WEBFETCH_SKIP_TAGS:
            self._skip = max(0, self._skip - 1)
            return
        if self._skip:
            return
        if tag == "a" and self._href:
            self.parts.append("](" + self._href + ")")
            self._href = None
        if tag == "pre":
            self._pre = max(0, self._pre - 1)
        if tag in _WEBFETCH_BLOCK_TAGS or tag == "li":
            self.parts.append("\n")

    def handle_startendtag(self, tag, attrs):  # noqa: D102
        self.handle_starttag(tag, attrs)
        if tag.lower() not in ("br", "img", "hr"):
            self.handle_endtag(tag)

    def handle_data(self, data):  # noqa: D102
        if self._skip or not data:
            return
        if not self._pre:
            data = re.sub(r"\s+", " ", data)
        self.parts.append(data)

    def result(self) -> str:
        text = "".join(self.parts)
        text = re.sub(r"\[\]\([^)]*\)", "", text)      # 丢掉无文字的空链接
        text = re.sub(r"[ \t]+\n", "\n", text)
        text = re.sub(r"\n{3,}", "\n\n", text)
        return text.strip()


def _html_to_text(html: str, base_url: str = "") -> str:
    """把 HTML 正文转成轻量 Markdown 风格纯文本（不执行任何脚本）。"""
    parser = _TextExtractor(base_url)
    try:
        parser.feed(html)
        parser.close()
    except Exception:  # noqa: BLE001  页面结构畸形时也要尽量给出已解析的部分
        pass
    return parser.result()


def _extract_html_title(html: str) -> str:
    m = _RE_WEBFETCH_TITLE.search(html[:200000])
    return _strip_html(m.group(1))[:300] if m else ""


def _decode_http_body(raw: bytes, content_type: str) -> str:
    """按 BOM → Content-Type charset → <meta charset> → UTF-8/GBK 顺序解码。"""
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw[3:].decode("utf-8", errors="replace")
    enc = ""
    m = re.search(r"charset\s*=\s*[\"']?([\w\-]+)", content_type or "", re.IGNORECASE)
    if m:
        enc = m.group(1)
    if not enc:
        head = raw[:4096].decode("latin-1", errors="ignore")
        m = re.search(r"<meta[^>]+charset\s*=\s*[\"']?([\w\-]+)", head, re.IGNORECASE)
        if m:
            enc = m.group(1)
    if enc:
        try:
            return raw.decode(enc, errors="replace")
        except (LookupError, UnicodeDecodeError):
            pass
    return _decode(raw)


def _is_text_content_type(content_type: str) -> bool:
    """拒绝 PDF / 图片 / 二进制下载：它们不是文本，解码后只会污染上下文。"""
    c = (content_type or "").lower().split(";")[0].strip()
    if not c:
        return True   # 服务端没声明类型时按文本试一次
    if c.startswith("text/"):
        return True
    return any(k in c for k in ("html", "json", "xml", "javascript",
                                "xhtml", "yaml", "csv", "markdown"))


def _private_target_reason(host: str) -> str:
    """返回拒绝原因（空串 = 允许）。域名会先解析成 IP 再判定，防 DNS 指向私网。"""
    import ipaddress
    import socket
    h = (host or "").lower().strip("[]").rstrip(".")
    if not h:
        return ""
    if h == "localhost" or h.endswith((".localhost", ".local", ".internal")):
        return f"{h}（本机 / 本地域名）"
    if _is_private_host(h):
        return h
    try:
        ip = ipaddress.ip_address(h)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
            return f"{ip}（保留地址）"
    except ValueError:
        pass
    try:
        for info in socket.getaddrinfo(h, None):
            ip = ipaddress.ip_address(str(info[4][0]).split("%")[0])
            if (ip.is_private or ip.is_loopback or ip.is_link_local
                    or ip.is_reserved or ip.is_multicast):
                return f"{h} → {ip}（内网 / 保留地址）"
    except Exception:  # noqa: BLE001  DNS 解析失败交给 urllib 报真实原因
        pass
    return ""


def _fetch_raw(url: str, *, timeout: int, max_bytes: int, max_redirects: int,
               allow_private: bool, verify_ssl: bool = True,
               on_progress: Callable[[float], None] | None = None,
               started: float | None = None) -> dict[str, Any]:
    """抓一次 URL（手动跟跳转），返回原始字节与元信息；失败一律带真实原因。"""
    ua = _DEFAULT_WEBSEARCH_CFG["user_agent"]
    cur = url
    redirects = 0
    while True:
        p = urllib.parse.urlparse(cur)
        if p.scheme.lower() not in ("http", "https"):
            return {"error": f"不支持的协议「{p.scheme or '空'}」：url 必须是完整的 http:// 或 https:// 地址"}
        host = p.hostname or ""
        if not host:
            return {"error": "网址缺少主机名"}
        if not allow_private:
            reason = _private_target_reason(host)
            if reason:
                return {"error": (f"出于安全考虑拒绝抓取内网 / 本机地址（{reason}）；"
                                  "确需抓自建服务时，请在「Agent 工具 → 网页抓取」开启 allow_private"),
                        "url": cur, "redirects": redirects}
        if on_progress and started is not None:
            try:
                on_progress(time.monotonic() - started)
            except Exception:  # noqa: BLE001
                pass
        req = urllib.request.Request(cur, headers={
            "User-Agent": ua,
            "Accept": ("text/html,application/xhtml+xml,text/plain,"
                       "application/json,application/xml;q=0.9,*/*;q=0.5"),
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.7",
        })
        handlers: list = [_NoRedirect()]
        if _is_private_host(host):
            handlers.append(urllib.request.ProxyHandler({}))   # 内网强制直连
        if not verify_ssl:
            # 内网网关 / 本地代理常给 HTTPS 做 MITM 并签自签证书，Python 不认
            # 系统用户级 CA。默认严格校验，只有用户显式关掉才用不校验的 context。
            import ssl
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            handlers.append(urllib.request.HTTPSHandler(context=ctx))
        try:
            # opener 构造也可能抛（平台缺 SSL / handler 冲突），一并转成真因，
            # 不让异常冒到 SSE 外层变成笼统的「工具执行异常」。
            opener = urllib.request.build_opener(*handlers)
            with opener.open(req, timeout=timeout) as resp:
                status = getattr(resp, "status", None) or resp.getcode()
                ctype = resp.headers.get("Content-Type", "") or ""
                raw = resp.read(max_bytes + 1)
                return {"raw": raw, "status": status, "content_type": ctype,
                        "final_url": resp.geturl() or cur, "url": cur,
                        "redirects": redirects,
                        "body_truncated": len(raw) > max_bytes}
        except urllib.error.HTTPError as e:
            loc = (e.headers.get("Location") or "") if e.headers else ""
            if e.code in (301, 302, 303, 307, 308) and loc:
                if redirects >= max_redirects:
                    return {"error": (f"重定向次数超过上限 {max_redirects}"
                                      f"（最后一跳指向 {loc}）"),
                            "url": cur, "redirects": redirects}
                cur = urllib.parse.urljoin(cur, loc)
                redirects += 1
                continue
            detail = ""
            try:
                detail = _strip_html(_decode(e.read(500)))[:200]
            except Exception:  # noqa: BLE001
                pass
            return {"error": f"HTTP {e.code} {e.reason}" + (f"：{detail}" if detail else ""),
                    "status": e.code, "url": cur, "redirects": redirects}
        except Exception as e:  # noqa: BLE001
            msg = f"请求失败：{e}"
            if "CERTIFICATE_VERIFY_FAILED" in str(e).upper():
                msg += ("；HTTPS 证书链在本机不被信任（常见于系统代理 / 内网网关 / 自签证书）。"
                        "可改用 http 地址、把该 CA 装进系统根证书，或在"
                        "「Agent 工具 → 网页抓取」临时关闭 verify_ssl（仅限可信网络）")
            return {"error": msg, "url": cur, "redirects": redirects}


def _cfg_int(cfg: dict, key: str, default: int, lo: int, hi: int) -> int:
    try:
        v = int(cfg.get(key) or default)
    except (TypeError, ValueError):
        v = default
    return max(lo, min(hi, v))


def _webfetch_result(url: str, *, started: float, ok: bool, error: str = "",
                     stdout: str = "", **fields) -> dict[str, Any]:
    out = {"ok": ok, "url": url, "final_url": "", "status": None,
           "content_type": "", "title": "", "chars": 0, "source_chars": 0,
           "truncated": False, "redirects": 0, "stdout": stdout, "error": error,
           "duration_ms": int((time.monotonic() - started) * 1000)}
    out.update(fields)
    return out


def run_webfetch(
    url: str,
    cfg: dict | None = None,
    on_progress: Callable[[float], None] | None = None,
) -> dict[str, Any]:
    """抓取一个具体网页，把正文转成纯文本回喂模型。

    参数:
        url: 完整的 http(s) 网址。
        cfg: webfetch 配置（max_chars / timeout_seconds / max_bytes /
             max_redirects / allow_private / verify_ssl）；安全参数只认服务端配置。
        on_progress: 可选心跳回调（已等待秒数），供上层推 SSE 进度。

    返回:
        {"ok", "url", "final_url", "status", "content_type", "title",
         "chars", "source_chars", "truncated", "redirects",
         "stdout", "error", "duration_ms"}；正文只在 stdout 中出现一份。
    """
    cfg = {**_DEFAULT_WEBFETCH_CFG, **(cfg or {})}
    url = (url or "").strip()
    started = time.monotonic()
    if not url:
        hint = ("抓取地址为空：本次调用没有拿到 url 参数。"
                "请重新调用 webfetch 并传入完整网址，"
                "例如 {\"url\": \"https://example.com/docs\"}；"
                "历史记录里的 {\"_note\": ...} 是占位标记，禁止当作参数照抄。")
        return _webfetch_result(url, started=started, ok=False, error=hint,
                                duration_ms=0)

    max_chars = _cfg_int(cfg, "max_chars", 12000, 200, 100000)
    timeout = _cfg_int(cfg, "timeout_seconds", 20, 1, 120)
    max_bytes = _cfg_int(cfg, "max_bytes", 2000000, 10000, 20000000)
    max_redirects = _cfg_int(cfg, "max_redirects", 3, 0, 10)
    allow_private = bool(cfg.get("allow_private"))
    verify_ssl = bool(cfg.get("verify_ssl", True))

    got = _fetch_raw(url, timeout=timeout, max_bytes=max_bytes,
                     max_redirects=max_redirects, allow_private=allow_private,
                     verify_ssl=verify_ssl,
                     on_progress=on_progress, started=started)
    if got.get("error"):
        return _webfetch_result(url, started=started, ok=False,
                                error=got["error"], status=got.get("status"),
                                final_url=got.get("url", ""),
                                redirects=got.get("redirects", 0))

    ctype = got["content_type"]
    ctype_main = (ctype or "").split(";")[0].strip().lower()
    if not _is_text_content_type(ctype):
        return _webfetch_result(url, started=started, ok=False,
                                error=(f"该地址返回的不是文本类型（{ctype_main or '未声明'}）；"
                                       "webfetch 只抓网页 / 纯文本 / JSON / XML，"
                                       "PDF、图片与下载文件请改用其它方式"),
                                status=got["status"], content_type=ctype_main,
                                final_url=got["final_url"],
                                redirects=got["redirects"])

    raw = got["raw"][:max_bytes]
    body = _decode_http_body(raw, ctype)
    if "html" in ctype_main or _RE_WEBFETCH_HTML.search(body[:2048]):
        title = _extract_html_title(body)
        text = _html_to_text(body, got["final_url"])
    else:
        title = ""
        text = body.strip()
    source_chars = len(text)
    truncated = bool(got["body_truncated"])
    if source_chars > max_chars:
        text = (text[:max_chars]
                + f"\n…[正文已截断：原 {source_chars} 字符，只回喂前 {max_chars} 字符；"
                  "没读到的部分不要臆测]")
        truncated = True

    head = [f"抓取：{url}"]
    if got["redirects"]:
        head.append(f"跳转 {got['redirects']} 次，最终地址：{got['final_url']}")
    head.append(f"标题：{title or '(无)'} · 状态：{got['status']} · "
                f"类型：{ctype_main or '未声明'} · 正文 {len(text)} 字符"
                + (f"（原文 {source_chars} 字符，已截断）" if truncated else ""))
    if got["body_truncated"]:
        head.append(f"注：响应体超过 {max_bytes} 字节，只读取了前 {max_bytes} 字节")
    head.append("---")
    stdout = "\n".join(head) + "\n" + text

    return _webfetch_result(url, started=started, ok=True, stdout=stdout,
                            final_url=got["final_url"], status=got["status"],
                            content_type=ctype_main, title=title,
                            chars=len(text), source_chars=source_chars,
                            truncated=truncated, redirects=got["redirects"])


# webfetch 工具的 OpenAI function-calling schema
WEBFETCH_TOOL_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "webfetch",
        "description": (
            "抓取一个具体网址并把页面正文转成纯文本回喂（保留标题、段落、列表与链接）。"
            "适用于已知 URL 时读原文 / 文档 / 新闻详情：先用 websearch 找到链接，"
            "再对选中的 url 调用本工具。只抓文本类页面，不执行页面脚本、不改本机文件；"
            "默认拒绝内网 / 本机地址。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "完整的 http(s) 网址（必须带协议头）",
                },
                "max_chars": {
                    "type": "integer",
                    "description": "可选：回喂正文的最大字符数（只能调小，不能超过服务端配置）",
                    "minimum": 200,
                    "maximum": 50000,
                },
            },
            "required": ["url"],
        },
    },
}


def webfetch_tool_schema() -> dict[str, Any]:
    """返回 webfetch 工具的 schema（副本）。"""
    import copy
    return copy.deepcopy(WEBFETCH_TOOL_SCHEMA)


def register_bash_tool() -> None:
    """把 bash 工具注册进全局注册表。"""
    registry.register(Tool(
        name="run_bash",
        description=BASH_TOOL_SCHEMA["function"]["description"],
        parameters=BASH_TOOL_SCHEMA["function"]["parameters"],
        fn=run_bash,
    ))


def register_code_tool() -> None:
    """把 run_code 注册进全局注册表（与 bash 共用同一执行内核）。"""
    registry.register(Tool(
        name="run_code",
        description=CODE_TOOL_SCHEMA["function"]["description"],
        parameters=CODE_TOOL_SCHEMA["function"]["parameters"],
        fn=run_code,
    ))


def register_websearch_tool() -> None:
    """把 websearch 工具注册进全局注册表（与 bash 共用一套导出协议）。"""
    registry.register(Tool(
        name="websearch",
        description=WEBSEARCH_TOOL_SCHEMA["function"]["description"],
        parameters=WEBSEARCH_TOOL_SCHEMA["function"]["parameters"],
        fn=run_websearch,
    ))


def register_webfetch_tool() -> None:
    """把 webfetch 工具注册进全局注册表（与 websearch 共用一套导出协议）。"""
    registry.register(Tool(
        name="webfetch",
        description=WEBFETCH_TOOL_SCHEMA["function"]["description"],
        parameters=WEBFETCH_TOOL_SCHEMA["function"]["parameters"],
        fn=run_webfetch,
    ))


# 导入本模块即完成工具注册（run_tasks 由 agent_loop 内部调度，不在注册表内）
register_bash_tool()
register_code_tool()
register_websearch_tool()
register_webfetch_tool()


# ---------- 跨会话历史检索（search_history） ----------
# 按关键词搜索所有工作空间的全部会话（含已归档），匹配会话名 / 归档摘要 /
# 消息正文（大小写不敏感子串）。纯本地只读：不改任何文件、不联网。
# 模型只能用 max_results 调小结果数（夹取 1~20），其余参数以服务端配置为准。
SEARCH_HISTORY_TOOL_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "search_history",
        "description": (
            "Search the user's past chat sessions across all workspaces by keyword "
            "(archived sessions included). Matches session name, archive summary and "
            "message content (case-insensitive substring). Use it when the user asks "
            "\u4ee5\u524d\u804a\u8fc7\u4ec0\u4e48 / \u4ec0\u4e48\u65f6\u5019\u505a\u8fc7\u67d0\u4e8b / "
            "\u54ea\u91cc\u8ba8\u8bba\u8fc7\u67d0\u4e3b\u9898, or when you need to recall a past "
            "conclusion to avoid redoing work. Returns hits with session name, workspace, "
            "archived flag, summary, matched snippet and session path."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "\u641c\u7d22\u5173\u952e\u8bcd\uff08\u5b50\u4e32\u5339\u914d\uff0c\u4e0d\u533a\u5206\u5927\u5c0f\u5199\uff09",
                },
                "max_results": {
                    "type": "integer",
                    "description": "\u53ef\u9009\uff1a\u6700\u591a\u8fd4\u56de\u7ed3\u679c\u6761\u6570\uff08\u9ed8\u8ba4 10\uff0c\u5939\u53d6\u5230 1~20\uff09",
                },
            },
            "required": ["query"],
        },
    },
}


def search_history_tool_schema() -> dict[str, Any]:
    """返回 search_history 的 schema 副本。"""
    import copy
    return copy.deepcopy(SEARCH_HISTORY_TOOL_SCHEMA)


def run_search_history(query: str, cfg: dict | None = None,
                       on_progress=None) -> dict[str, Any]:
    """跨工作空间检索全部会话（含已归档）。

    命中优先级：会话名 > 归档摘要 > 消息正文（前两者未命中才读 context.json，
    避免每个会话都全量扫正文）。结果按 updated_at 倒序截断。
    """
    cfg = dict(cfg or {})
    query = (query or "").strip()
    if not query:
        return {"ok": False, "error": "query 不能为空"}
    max_results = max(1, min(int(cfg.get("max_results") or 10), 20))
    snip_len = max(40, min(int(cfg.get("max_snippet_chars") or 200), 500))
    q = query.lower()

    from . import workspace as _ws      # 局部导入避免循环依赖
    from .llm import content_text

    results: list[dict] = []
    for proj in _ws.list_projects():
        root = proj["path"]
        for sess in _ws.list_sessions(root):
            sf = sess["folder"]
            name = sess.get("name") or ""
            summary = sess.get("summary") or ""
            archived = bool(sess.get("archived"))
            hit_in: list[str] = []
            snippet = ""
            if q in name.lower():
                hit_in.append("name")
                snippet = name
            if summary and q in summary.lower():
                hit_in.append("summary")
                snippet = snippet or summary
            if not hit_in:
                obj = _ws._read_context_object(sf)
                for m in (obj or {}).get("messages") or []:
                    if not isinstance(m, dict):
                        continue
                    text = content_text(m.get("content"))
                    if not text or q not in text.lower():
                        continue
                    i = text.lower().find(q)
                    start = max(0, i - 60)
                    snippet = ("\u2026" if start else "") + text[start:start + snip_len]
                    if len(text) > start + snip_len:
                        snippet += "\u2026"
                    hit_in.append(f"message({m.get('role')})")
                    break
            if not hit_in:
                continue
            results.append({
                "session": name,
                "workspace": root,
                "archived": archived,
                "summary": summary,
                "matched": hit_in,
                "snippet": snippet,
                "updated_at": sess.get("updated_at"),
            })
    results.sort(key=lambda r: r.get("updated_at") or "", reverse=True)
    return {"ok": True, "query": query, "total": len(results),
            "results": results[:max_results]}


# ----------------------- 定时任务（schedule_task） -----------------------
# 到点由 app/scheduler.py 的调度线程向目标会话注入一条 user 消息，跑一轮完整
# agent 回合（权限 / 审批 / 痕迹全部继承）。本文件只负责"管理任务"：
# 创建 / 修改 / 启停 / 删除 / 列表。执行链在 server（经 scheduler runner）。

def schedule_task_tool_schema() -> dict:
    return {
        "type": "function",
        "function": {
            "name": "schedule_task",
            "description": (
                "管理定时任务：创建到点自动执行的 agent 任务（cron 表达式或固定间隔），"
                "也可修改 / 启停 / 删除 / 列出。到点后任务在目标会话自动触发一轮完整 "
                "agent 回合（权限审批照常），结果经前端任务面板送达。用户说"
                "\u201c每天提醒我 / 每隔 X 做某事\u201d时使用。"),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string",
                                "enum": ["create", "update", "remove", "list", "ws_notify"],
                                "description": "操作类型；ws_notify=保存工作空间默认通知配置（配 notify 参数，无任务时也可用）"},
                    "name": {"type": "string",
                             "description": "任务名（create 必填；update 可选）"},
                    "prompt": {"type": "string",
                               "description": "到点执行时注入会话的指令（create 必填；update 可选）"},
                    "type": {"type": "string", "enum": ["cron", "interval"],
                             "description": "触发方式：cron=5 字段表达式（分 时 日 月 周，周 0=周日）；interval=固定间隔"},
                    "cron": {"type": "string",
                             "description": "cron 表达式，如 \u201c30 8 * * 1-5\u201d（工作日 8:30）；type=cron 时必填"},
                    "every_seconds": {"type": "integer",
                                      "description": "固定间隔秒数（≥10）；type=interval 时必填"},
                    "job_id": {"type": "string",
                               "description": "update/remove 时必填：目标任务 id"},
                    "enabled": {"type": "boolean",
                                "description": "update 时可选：启用/禁用"},
                    "session": {"type": "string",
                                "description": "create 时可选：目标会话 id；缺省=当前会话"},
                },
                "required": ["action"],
            },
        },
    }


def run_schedule_task(args: dict, ctx: dict) -> dict:
    """管理定时任务。ctx 由 server 注入：ws_root / session / session_name / max_jobs。"""
    from . import scheduler as sched
    action = str(args.get("action") or "list").strip()
    ws_root = str(ctx.get("ws_root") or "").strip()
    if not ws_root:
        return {"ok": False, "error": "缺少工作空间上下文"}
    jobs = sched.load_jobs(ws_root)
    by_id = {j.get("id"): j for j in jobs}

    if action == "list":
        rows = []
        for j in jobs:
            rows.append({
                "job_id": j.get("id"),
                "name": j.get("name"),
                "type": j.get("type"),
                "cron": j.get("cron") or "",
                "every_seconds": j.get("every_seconds") or 0,
                "enabled": bool(j.get("enabled")),
                "session": j.get("session_name") or j.get("session") or "",
                "last_run": j.get("last_run") or "",
                "last_error": j.get("last_error") or "",
            })
        return {"ok": True, "count": len(rows), "jobs": rows}

    if action == "ws_notify":
        # 工作空间默认通知（面板顶部卡片）：存 jobs.json 顶层 notify，无任务也可保存
        saved = sched.save_ws_notify(ws_root, args.get("notify"))
        return {"ok": True, "notify": saved}

    if action == "create":
        name = str(args.get("name") or "").strip()
        prompt = str(args.get("prompt") or "").strip()
        jtype = str(args.get("type") or "cron").strip()
        if not name or not prompt:
            return {"ok": False, "error": "create 需要 name 与 prompt"}
        if jtype not in ("cron", "interval"):
            return {"ok": False, "error": "type 必须是 cron 或 interval"}
        if len(jobs) >= int(ctx.get("max_jobs") or 20):
            return {"ok": False, "error": "任务数已达上限，先 remove 旧任务"}
        if jtype == "cron":
            cron = str(args.get("cron") or "").strip()
            if sched.parse_cron(cron) is None:
                return {"ok": False, "error": "cron 表达式无效（5 字段：分 时 日 月 周）: " + cron}
            every = 0
        else:
            cron = ""
            try:
                every = int(args.get("every_seconds") or 0)
            except (TypeError, ValueError):
                every = 0
            if every < 10:
                return {"ok": False, "error": "every_seconds 必须是 ≥10 的整数"}
        import uuid as _uuid
        job = {
            "id": "job-" + _uuid.uuid4().hex[:12],
            "name": name[:80],
            "prompt": prompt[:4000],
            "type": jtype,
            "cron": cron,
            "every_seconds": every,
            "enabled": True,
            "session": str(ctx.get("session") or ""),
            "session_name": str(ctx.get("session_name") or ""),
            "created_at": sched._now().isoformat(timespec="seconds"),
            "last_run": "", "last_result": "", "last_error": "",
            "notify": sched.normalize_notify_cfg(args.get("notify")),  # 任务级通知（feishu/wechat 预留）
        }
        jobs.append(job)
        sched.save_jobs(ws_root, jobs)
        sched.scheduler.register_workspace(ws_root)
        nxt = sched.next_fire(sched.parse_cron(cron), sched._now()) if jtype == "cron" else None
        return {"ok": True, "job_id": job["id"],
                "next_run": nxt.isoformat(timespec="seconds") if nxt else ""}

    if action in ("update", "remove"):
        job_id = str(args.get("job_id") or "").strip()
        job = by_id.get(job_id)
        if job is None:
            return {"ok": False, "error": "找不到任务: " + job_id}
        if action == "remove":
            kept = [j for j in jobs if j.get("id") != job_id]
            sched.save_jobs(ws_root, kept)
            sched.scheduler.forget_job(ws_root, job_id)
            return {"ok": True, "removed": job_id}
        changed = False
        if args.get("name") is not None:
            job["name"] = str(args["name"]).strip()[:80] or job["name"]
            changed = True
        if args.get("prompt") is not None:
            job["prompt"] = str(args["prompt"]).strip()[:4000] or job["prompt"]
            changed = True
        if args.get("enabled") is not None:
            job["enabled"] = bool(args["enabled"])
            changed = True
        if args.get("cron") is not None:
            cron = str(args["cron"]).strip()
            if sched.parse_cron(cron) is None:
                return {"ok": False, "error": "cron 表达式无效: " + cron}
            job["cron"] = cron
            job["type"] = "cron"
            changed = True
        if args.get("every_seconds") is not None:
            try:
                every = int(args["every_seconds"])
            except (TypeError, ValueError):
                return {"ok": False, "error": "every_seconds 必须是整数"}
            if every < 10:
                return {"ok": False, "error": "every_seconds 必须是 ≥10 的整数"}
            job["every_seconds"] = every
            job["type"] = "interval"
            changed = True
        if args.get("notify") is not None:
            job["notify"] = sched.normalize_notify_cfg(args.get("notify"))
            changed = True
        if not changed:
            return {"ok": False, "error": "没有要修改的字段"}
        sched.save_jobs(ws_root, jobs)
        sched.scheduler.refresh_job(ws_root, job_id)
        return {"ok": True, "job_id": job_id}

    return {"ok": False, "error": "未知 action: " + action}


# ----------------------- 长期记忆（memory） -----------------------
# 落盘 ~/.dsone/memory/<topic>.md；跨会话共享，供模型主动读写。
# 检索为关键词子串匹配（与 search_history 同思路），无第三方依赖。

def _memory_dir() -> str:
    from .config import PROJECTS_ROOT
    d = os.path.join(PROJECTS_ROOT, "memory")
    os.makedirs(d, exist_ok=True)
    return d


def _memory_topic_ok(topic: str) -> bool:
    return bool(re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", topic or ""))

# 自动维护的保留文件：不进 topic 扫描（list / search / backfill 均跳过）
_MEMORY_RESERVED = ("index",)


def memory_tool_schema() -> dict:
    return {
        "type": "function",
        "function": {
            "name": "memory",
            "description": (
                "跨会话长期记忆：读写 ~/.dsone/memory/ 下的主题笔记（markdown）。"
                "list 返回主题索引（topic+tags+描述）用于路由；append 记稳定偏好/项目约定；"
                "回答涉及偏好或历史约定前先 search。"),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["read", "append", "search", "list"],
                                "description": "操作类型"},
                    "topic": {"type": "string",
                              "description": "主题名（kebab-case，如 user-prefs / dsone-project）；read/append 必填"},
                    "text": {"type": "string",
                             "description": "append 时必填：要追加的内容（一行一条）"},
                    "tags": {"type": "array", "items": {"type": "string"},
                             "description": "append 时可选：给该主题打的标签（用于索引路由，可重复传）"},
                    "query": {"type": "string",
                              "description": "search 时必填：关键词（不区分大小写子串匹配）"},
                },
                "required": ["action"],
            },
        },
    }


def _memory_entry_id(topic: str, line: str) -> str:
    """记忆行稳定 ID：sha1(topic + 行内容)[:12]。行格式含时间戳前缀，
    用完整行（含时间戳）保证唯一；内容零迁移，存量数据按行现算。"""
    import hashlib
    return hashlib.sha1((topic + "\n" + line).encode("utf-8")).hexdigest()[:12]


def _memory_vector_search(query: str, limit: int):
    """向量路检索：query embed → VectorStore.search → 反查 topic+行。
    模型未就绪 / 库为空 / 任何异常 → 返回 []，静默降级。"""
    try:
        from . import embedding
        from . import vectorstore
        if not embedding.is_ready():
            return []
        qv = embedding.embed([query])[0]
        store = vectorstore.get_store()
        if store.count() == 0:
            return []
        results = store.search(qv, top_k=10)
        out = []
        for entry_id, score in results:
            row = store.get(entry_id)
            if not row:
                continue
            topic, line = row
            out.append({"topic": topic, "line": line.strip()[:300],
                        "score": round(score, 4)})
        return out[:limit]
    except Exception:
        return []


# ---- L1 索引路由：index.md（自动维护，勿手改）----
# 元数据存 .index.json（隐藏文件，不进 topic 扫描）：{topic: {tags: [...]}}
# 用途：list 返回索引；search 先按 topic/tags/首行描述路由，命中主题条目全量纳入，
# 降低"零子串重叠"时只靠向量兜底的漏检率。

def _memory_index_meta_path() -> str:
    return os.path.join(_memory_dir(), ".index.json")


def _load_index_meta() -> dict:
    try:
        with io.open(_memory_index_meta_path(), "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_index_meta(meta: dict) -> None:
    try:
        with io.open(_memory_index_meta_path(), "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False, indent=1)
    except OSError:
        pass


def _scan_memory_topics() -> list:
    """[(topic, 首行描述, 总行数)]：首行描述 = 去掉 [时间戳] 前缀后的首条记忆行。"""
    d = _memory_dir()
    out = []
    for f in sorted(os.listdir(d)):
        if not f.endswith(".md") or not _memory_topic_ok(f[:-3]) or f[:-3] in _MEMORY_RESERVED:
            continue
        topic = f[:-3]
        try:
            with io.open(os.path.join(d, f), "r", encoding="utf-8") as fh:
                lines = [l for l in fh.read().splitlines() if l.strip()]
        except OSError:
            continue
        desc = ""
        if lines:
            desc = re.sub(r"^\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}\]\s*", "", lines[0])[:80]
        out.append((topic, desc, len(lines)))
    return out


def _generate_index() -> str:
    """重建 index.md（topic | tags | 首行描述），返回内容。"""
    meta = _load_index_meta()
    rows = ["| topic | tags | 描述 |", "| --- | --- | --- |"]
    for topic, desc, n in _scan_memory_topics():
        m = meta.get(topic) or {}
        tags = " ".join(m.get("tags") or [])
        rows.append(f"| {topic} | {tags} | {desc}（{n} 条） |")
    content = "# 记忆索引（自动生成，list 时刷新，勿手改）\n\n" + "\n".join(rows) + "\n"
    try:
        with io.open(os.path.join(_memory_dir(), "index.md"), "w", encoding="utf-8") as f:
            f.write(content)
    except OSError:
        pass
    return content


def _rerank_memory(query: str, candidates: list, cfg: dict) -> list:
    """L3.5 重排：27B 按相关性重排候选（输出序号列表）。
    候选 <3 不调用；任何异常 / 超时 / 格式错误 → 返回原序（静默降级）。"""
    if len(candidates) < 3:
        return candidates
    try:
        from .llm import call_llm
        top_k = int(cfg.get("rerank_top_k") or 8)
        items = candidates[:top_k]
        lines = "\n".join(f"{i}. {h['line'][:160]}" for i, h in enumerate(items, 1))
        prompt = (
            "你是记忆检索重排器。给定查询和候选记忆行，按相关性从高到低重排。\n"
            f"查询：{query}\n候选：\n{lines}\n"
            "只输出一行重排后的序号（逗号分隔，如 3,1,2）；无关的行放最后。不要输出其他内容。")
        text = call_llm(
            [{"role": "user", "content": prompt}],
            temperature=0, max_tokens=64, force_disable_thinking=True)
        nums = [int(x) for x in re.findall(r"\d+", text or "") if 1 <= int(x) <= len(items)]
        if not nums:
            return candidates
        order = {}
        for pos, n in enumerate(nums):
            order.setdefault(n, pos)
        ranked = sorted(range(len(items)), key=lambda i: order.get(i + 1, 99))
        return [items[i] for i in ranked]
    except Exception:
        return candidates

def run_memory(args: dict, cfg: dict) -> dict:
    from datetime import datetime as _dt
    action = str(args.get("action") or "list").strip()
    limit = int(cfg.get("max_content_chars") or 20000)
    d = _memory_dir()

    if action == "list":
        files = sorted(f for f in os.listdir(d)
                       if f.endswith(".md") and _memory_topic_ok(f[:-3])
                       and f[:-3] not in _MEMORY_RESERVED)
        index = _generate_index()
        return {"ok": True, "topics": files, "index": index}

    if action == "read":
        topic = str(args.get("topic") or "").strip()
        if not _memory_topic_ok(topic):
            return {"ok": False, "error": "topic 必须是 kebab-case（小写字母/数字/连字符）"}
        p = os.path.join(d, topic + ".md")
        if not os.path.exists(p):
            return {"ok": True, "topic": topic, "content": ""}
        with io.open(p, "r", encoding="utf-8") as f:
            content = f.read()
        if len(content) > limit:
            content = content[:limit] + "\n…（已截断）"
        return {"ok": True, "topic": topic, "content": content}

    if action == "append":
        topic = str(args.get("topic") or "").strip()
        text = str(args.get("text") or "").strip()
        if not _memory_topic_ok(topic) or topic in _MEMORY_RESERVED:
            return {"ok": False, "error": "topic 必须是 kebab-case（小写字母/数字/连字符），且不能是保留名 index"}
        if not text:
            return {"ok": False, "error": "append 需要 text"}
        tags = [str(t).strip() for t in (args.get("tags") or []) if str(t).strip()]
        p = os.path.join(d, topic + ".md")
        stamp = _dt.now().strftime("%Y-%m-%d %H:%M")
        lines = []
        if os.path.exists(p):
            with io.open(p, "r", encoding="utf-8") as f:
                lines = [l for l in f.read().splitlines() if l.strip()]
        lines.append(f"[{stamp}] {text[:1000]}")
        tmp = p + ".tmp"
        with io.open(tmp, "w", encoding="utf-8") as f:
            f.write("\n".join(lines[-200:]) + "\n")
        os.replace(tmp, p)
        # 向量层：新行 embed 入库（未就绪则跳过，不报错）
        try:
            from . import embedding
            from . import vectorstore
            if embedding.is_ready():
                new_line = f"[{stamp}] {text[:1000]}"
                qv = embedding.embed([new_line])[0]
                vectorstore.get_store().upsert(
                    _memory_entry_id(topic, new_line), topic, new_line, qv)
        except Exception:
            pass
        # L1 索引：tags 合并进元数据，刷新 index.md
        if tags:
            meta = _load_index_meta()
            m = meta.get(topic) or {}
            merged = list(m.get("tags") or [])
            for t in tags:
                if t not in merged:
                    merged.append(t)
            m["tags"] = merged[:20]
            meta[topic] = m
            _save_index_meta(meta)
        _generate_index()
        return {"ok": True, "topic": topic, "appended": text[:200]}

    if action == "search":
        query = str(args.get("query") or "").strip()
        if not query:
            return {"ok": False, "error": "search 需要 query"}
        # L1 索引路由：query 命中 topic / tags / 首行描述 → 该主题全部条目纳入
        index_topics = set()
        meta = _load_index_meta()
        for topic, desc, _n in _scan_memory_topics():
            m = meta.get(topic) or {}
            hay = " ".join([topic] + list(m.get("tags") or []) + [desc]).lower()
            if query.lower() in hay:
                index_topics.add(topic)
        # 子串路（原逻辑，原样保留）
        hits = []
        seen = set()
        for f in sorted(os.listdir(d)):
            if not f.endswith(".md") or not _memory_topic_ok(f[:-3]) or f[:-3] in _MEMORY_RESERVED:
                continue
            topic = f[:-3]
            p = os.path.join(d, f)
            try:
                with io.open(p, "r", encoding="utf-8") as fh:
                    content = fh.read()
            except OSError:
                continue
            for line in content.splitlines():
                if not line.strip():
                    continue
                if query.lower() in line.lower() or topic in index_topics:
                    key = (topic, line.strip()[:300])
                    if key in seen:
                        continue
                    seen.add(key)
                    hits.append({"topic": topic, "line": line.strip()[:300]})
        # 向量路（未就绪自动退化为空，用户无感知）
        vec_hits = _memory_vector_search(query, limit // 300)
        for h in vec_hits:
            key = (h["topic"], h["line"])
            if key in seen:
                continue
            seen.add(key)
            hits.append(h)
        # L3.5 重排：27B 按相关性重排（默认关；失败静默回退原序）
        if cfg.get("rerank_enabled") and hits:
            hits = _rerank_memory(query, hits, cfg)
        if len(hits) * 300 > limit:
            hits = hits[: max(1, limit // 300)]
        return {"ok": True, "query": query, "count": len(hits),
                "hits": hits, "reranked": bool(cfg.get("rerank_enabled"))}

    return {"ok": False, "error": "未知 action: " + action}
