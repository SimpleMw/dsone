"""bash 纵深防御辅助层（2026-11-15）。

把新增的安全逻辑集中在无状态模块里，避免继续撑大 app/tools.py：

  * Windows Job Object 限制标志：KILL_ON_JOB_CLOSE + 进程/作业内存上限；
  * 命令级网络出口预检：提取 URL / IP，识别私网、本机与云元数据地址；
  * 子进程环境变量：过滤密钥类变量 / 最小白名单模式；
  * 动词级硬拒绝规则：不可被可配置黑名单关掉的「第二道锁」；
  * bash 进程登记持久化：服务重启后能列出疑似孤儿进程；
  * 安全审计日志：写到工作空间 ``.dsone/audit/security.jsonl``（尽力而为）。

设计边界：这些都是**应用层字符串预检 + 进程级限制**，不是 OS 级沙箱。
真正的强隔离需要低权限账户 / 容器 / WSL2，本模块只防模型误操作与明显绕过。
"""
from __future__ import annotations

import ctypes
import ipaddress
import json
import os
import re
import tempfile
import threading
import time
import urllib.parse
from typing import Any

# diag 用于审计/登记路径的异常留痕（_read_records / _write_records / pid_alive /
# audit_event 四处 except 分支）。缺这一行时，登记文件一旦损坏，异常分支自身
# 抛 NameError，把「按空表处理」的兜底逻辑炸穿。
from . import diag

DATA_DIR_NAME = ".dsone"

# ---------------------------------------------------------------- Job Object
# Windows JobObjectExtendedLimitInformation（info class = 9）
JOB_OBJECT_LIMIT_PROCESS_MEMORY = 0x0100
JOB_OBJECT_LIMIT_JOB_MEMORY = 0x0200
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_longlong),
        ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", ctypes.c_uint32),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", ctypes.c_uint32),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", ctypes.c_uint32),
        ("SchedulingClass", ctypes.c_uint32),
    ]


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_ulonglong),
        ("WriteOperationCount", ctypes.c_ulonglong),
        ("OtherOperationCount", ctypes.c_ulonglong),
        ("ReadTransferCount", ctypes.c_ulonglong),
        ("WriteTransferCount", ctypes.c_ulonglong),
        ("OtherTransferCount", ctypes.c_ulonglong),
    ]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


def configure_kernel32(kernel32) -> None:
    """给常用 API 声明 64 位句柄类型（默认 restype=c_int 会截断 HANDLE）。"""
    if kernel32 is None:
        return
    try:
        kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
        kernel32.CreateJobObjectW.restype = ctypes.c_void_p
        kernel32.SetInformationJobObject.argtypes = [
            ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p,
            ctypes.c_uint32, ctypes.c_void_p]
        kernel32.SetInformationJobObject.restype = ctypes.c_int
        kernel32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        kernel32.AssignProcessToJobObject.restype = ctypes.c_int
        kernel32.TerminateJobObject.argtypes = [ctypes.c_void_p, ctypes.c_uint]
        kernel32.TerminateJobObject.restype = ctypes.c_int
        kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int
    except Exception:  # noqa: BLE001  老系统 / mock 上声明失败不影响降级路径
        pass


def win_apply_job_limits(kernel32, h_job, *, cfg: dict | None = None) -> str:
    """给作业对象设保护标志，返回空串表示成功，否则返回真实原因。

    ``KILL_ON_JOB_CLOSE``：句柄关闭即杀掉整棵进程树，超时/服务退出后不留幸存者；
    ``PROCESS_MEMORY`` / ``JOB_MEMORY``：防模型写出死循环 / fork 把内存吃光。
    两个内存上限各自可设 0 关闭。
    """
    if kernel32 is None or not h_job:
        return "无可用 Job Object 句柄"
    c = cfg or {}
    try:
        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        flags = 0
        if c.get("job_kill_on_close", True):
            flags |= JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        for key, attr, bit in (
            ("max_process_memory_mb", "ProcessMemoryLimit", JOB_OBJECT_LIMIT_PROCESS_MEMORY),
            ("max_job_memory_mb", "JobMemoryLimit", JOB_OBJECT_LIMIT_JOB_MEMORY),
        ):
            try:
                mb = int(c.get(key) or 0)
            except (TypeError, ValueError):
                mb = 0
            if mb > 0:
                setattr(info, attr, mb * 1024 * 1024)
                flags |= bit
        info.BasicLimitInformation.LimitFlags = flags
        ok = kernel32.SetInformationJobObject(
            h_job, JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
            ctypes.byref(info), ctypes.sizeof(info), None)
        if ok:
            return ""
        return f"SetInformationJobObject 失败（GetLastError={ctypes.get_last_error()}）"
    except Exception as exc:  # noqa: BLE001
        return f"设置作业限制异常：{exc}"


# ---------------------------------------------------------------- 网络出口预检
_URL_RE = re.compile(r"(?:https?|ftp|ws|wss)://[^\s\"'<>;|&]+", re.I)
_IPV4_RE = re.compile(r"(?<![\w.])((?:\d{1,3}\.){3}\d{1,3})(?![\w.])")
_HOST_OPT_RE = re.compile(
    r"(?:--host|--connect-to|--resolve|-H)\s*=?\s*([^\s;|&\"']+)", re.I)
_METADATA_HOSTS = {
    "169.254.169.254", "metadata.google.internal", "metadata.goog",
    "instance-data.ec2.internal", "100.100.100.200",
}


def _host_from_url(raw: str) -> str:
    try:
        return (urllib.parse.urlsplit(raw).hostname or "").strip("[]").lower()
    except Exception as e:
        diag.warn_exc("sandbox", f"urlsplit 解析失败: {raw[:60]}", e)
        return ""


def network_targets(command: str) -> list[str]:
    """粗提取一条命令里出现的网络目标（主机名 / IP），去重保序。"""
    out: list[str] = []
    text = str(command or "")
    for m in _URL_RE.finditer(text):
        h = _host_from_url(m.group(0))
        if h and h not in out:
            out.append(h)
    for m in _IPV4_RE.finditer(text):
        h = m.group(1)
        if h not in out:
            out.append(h)
    for m in _HOST_OPT_RE.finditer(text):
        h = m.group(1).split(":")[0].strip("[]").lower()
        # -H 'Host: example.com' 这类请求头不是连接目标，跳过
        if not h or ":" in m.group(1) and m.group(0).lstrip().startswith("-H"):
            continue
        if h and h not in out:
            out.append(h)
    return out


def private_host_reason(host: str) -> str:
    """返回 ``loopback`` / ``private`` / 空串（公网）。

    只做字面判定，不做 DNS 查询：命令执行前同步解析外部域名会拖慢每一条命令，
    且域名解析结果随时可变。webfetch 那条路径已有逐跳 DNS 校验，这里是补充。
    """
    h = (host or "").lower().strip("[]").rstrip(".")
    if not h:
        return ""
    if h in ("localhost", "127.0.0.1", "::1") or h.endswith(".localhost"):
        return "loopback"
    if h in _METADATA_HOSTS:
        return "private"
    if h.endswith((".local", ".internal", ".lan", ".home.arpa")):
        return "private"
    try:
        ip = ipaddress.ip_address(h)
        if ip.is_loopback:
            return "loopback"
        if ip.is_private or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            return "private"
    except ValueError:
        pass
    return ""


def check_network(command: str, cfg: dict | None) -> dict[str, Any]:
    """返回 ``{"action": allow|log|ask|deny, "reason", "targets", "violations"}``。

    ``network_policy``：off（不检查）/ log（默认，只记审计）/ ask（弹审批）/
    deny_private（拒绝私网，放行 loopback 与显式白名单）。
    注意这是命令字符串预检，不是内核级防火墙；模型用脚本动态拼 URL 无法静态识别。
    """
    c = cfg or {}
    policy = str(c.get("network_policy") or "log").lower()
    valid = ("off", "log", "ask", "deny_private", "deny")
    if policy not in valid:
        policy = "log"
    result: dict[str, Any] = {"action": "allow", "reason": "",
                              "targets": [], "violations": []}
    if policy == "off":
        return result
    targets = network_targets(command)
    result["targets"] = targets
    allow_loopback = bool(c.get("network_allow_loopback", True))
    allow_hosts = {str(x).lower().strip() for x in (c.get("network_allow_hosts") or [])}
    for host in targets:
        kind = private_host_reason(host)
        if not kind or (kind == "loopback" and allow_loopback):
            continue
        if host in allow_hosts:
            continue
        result["violations"].append({"host": host, "kind": kind})
    if not result["violations"]:
        return result
    shown = "、".join(f"{v['host']}（{v['kind']}）" for v in result["violations"][:3])
    result["reason"] = (f"命令包含内网 / 本机地址 {shown}；"
                        f"bash 网络策略 network_policy={policy}。"
                        "确需访问请加入 network_allow_hosts 或改用 webfetch 的 allow_private。")
    result["action"] = "deny" if policy in ("deny", "deny_private") else policy
    return result


# ---------------------------------------------------------------- 环境变量
_SECRET_ENV_RE = re.compile(
    r"(?:^|_)(?:KEY|TOKEN|PASSWORD|PASSWD|SECRET|CREDENTIAL|PRIVATE|AUTH|COOKIE)(?:$|_)",
    re.I)
_BASE_ENV_KEYS = {
    "PATH", "PATHEXT", "HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH",
    "TEMP", "TMP", "TMPDIR", "SYSTEMROOT", "WINDIR", "COMSPEC", "OS",
    "LANG", "LC_ALL", "LC_CTYPE", "PYTHONIOENCODING", "PYTHONUTF8",
    "TERM", "SHELL", "USER", "USERNAME", "LOGNAME", "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY",
    "http_proxy", "https_proxy", "no_proxy", "CONDA_PREFIX", "CONDA_DEFAULT_ENV",
    "VIRTUAL_ENV", "JAVA_HOME", "MAVEN_HOME", "GIT_TERMINAL_PROMPT",
}


# Windows 控制台 / 文件默认编码是 GBK：不强制 UTF-8 时，子进程脚本 print
# 中文即 UnicodeEncodeError（历史会话里反复出现），open() 不带 encoding
# 读 UTF-8 文件也会 UnicodeDecodeError。PYTHONIOENCODING 管控制台，
# PYTHONUTF8 管解释器全局默认编码（3.7+）。
_FORCED_CHILD_ENV = {"PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}


def _denied(name: str, deny: list[str]) -> bool:
    upper = name.upper()
    for pat in deny:
        p = str(pat).upper().strip()
        if not p:
            continue
        if p.endswith("*"):
            if upper.startswith(p[:-1]):
                return True
        elif upper == p or p in upper:
            return True
    return False


def build_child_env(cfg: dict | None) -> dict[str, str] | None:
    """构造子进程环境。

    inherit：返回全量环境副本 + 强制 UTF-8（不剔除任何变量）；
    filtered（默认）：复制全量环境，剔除 ``*KEY/*TOKEN/*PASSWORD/*SECRET`` 等
    疑似密钥与显式 env_deny；minimal：只保留运行所需白名单 + env_allow。
    后两者都不会剔除 PATH / HOME / 代理等必需变量（除非显式写进 env_deny）。
    """
    c = cfg or {}
    mode = str(c.get("env_mode") or "filtered").lower()
    if mode not in ("inherit", "filtered", "minimal"):
        mode = "filtered"
    if mode == "inherit":
        # 继承全量环境，但强制 UTF-8（见 _FORCED_CHILD_ENV 注释）。
        return {**os.environ, **_FORCED_CHILD_ENV}
    allow = {str(x) for x in (c.get("env_allow") or [])}
    deny = [str(x) for x in (c.get("env_deny") or [])]
    env: dict[str, str] = {}
    for name, value in os.environ.items():
        if name in allow:
            env[name] = value
            continue
        if _denied(name, deny) or _SECRET_ENV_RE.search(name):
            continue
        if mode == "minimal" and name.upper() not in _BASE_ENV_KEYS:
            continue
        env[name] = value
    env.update(_FORCED_CHILD_ENV)
    return env


# ---------------------------------------------------------------- 动词级硬拒绝
_HARD_DENY_RULES: list[tuple[re.Pattern, str]] = [
    (re.compile(r"\brm\s+-[rRfF]+\s+(?:~|\$HOME|\$\{HOME\}|%USERPROFILE%|/home\b)", re.I),
     "rm -rf 家目录"),
    (re.compile(r"\b(?:del|erase)\s+/[sSqQ]\b", re.I), "del /s 递归删除"),
    (re.compile(r"\bformat\s+[a-zA-Z]:", re.I), "format 格式化磁盘"),
    (re.compile(r"\bdiskpart\b", re.I), "diskpart 磁盘分区工具"),
    (re.compile(r"\b(?:icacls|cacls)\b", re.I), "icacls 修改 ACL"),
    (re.compile(r"Remove-Item\b[^\n]*?-Recurse", re.I), "PowerShell 递归删除"),
    (re.compile(r"\bmkfs(?:\.\w+)?\b", re.I), "mkfs 创建文件系统"),
    (re.compile(r"\bdd\b[^\n]*?\bof=/dev/(?:sd|nvme|hd)", re.I), "dd 直写块设备"),
    (re.compile(r":\(\)\s*\{", re.I), "fork bomb"),
    (re.compile(r"\b(?:shutdown|reboot|poweroff|halt)\b", re.I), "关机 / 重启"),
]


def hard_deny_reason(command: str) -> str:
    """动词级硬拒绝：不受 config.json 的 blocked_patterns 影响。

    仅作为纵深防御的第二道锁；真正的边界在 app/permissions.py 的工作空间判定。
    """
    text = " ".join(str(command or "").split())
    for pattern, label in _HARD_DENY_RULES:
        if pattern.search(text):
            return f"命令命中不可配置的危险动词（{label}），已拒绝执行"
    return ""


# ---------------------------------------------------------------- 进程登记持久化
# 登记文件按「工作空间」隔离（2026-12-30 会话隔离改造）：旧版是进程级全局单路径，
# 多工作空间并发跑 bash 时互相看不见对方的进程。现在每条记录自带 workspace 字段，
# 读写按工作空间过滤；未传 workspace 的旧记录视为默认工作空间遗留，首次访问时
# 一次性迁移进新文件（旧文件保留不删）。
_PERSIST_LOCK = threading.RLock()
_PERSIST_PATH: str | None = None          # 默认路径（兼容旧调用 / 未传 ws 的记录）
_PERSIST_BY_WS: dict[str, str] = {}       # 归一化 workspace -> 登记文件路径
_PERSIST_MIGRATED: set[str] = set()       # 已做过旧格式迁移的工作空间


def default_ws() -> str:
    """默认工作空间 = ~/.dsone（与 config.PROJECTS_ROOT 的缺省值一致）。

    本模块刻意不 import config：config 依赖链较重，且这里只需要一个稳定、
    与 server 启动时 set_persist_path 传入的路径同源的目录名。
    """
    return os.path.join(os.path.expanduser("~"), DATA_DIR_NAME)


def _norm_ws(ws: str | None) -> str:
    try:
        return os.path.normcase(os.path.abspath(os.path.expanduser(str(ws or ""))))
    except Exception:      # noqa: BLE001  # 路径非法时原样返回
        return str(ws or "")


def set_persist_path(path: str | None, workspace: str | None = None) -> None:
    """设置 call_id→pid 持久化文件（服务启动时调用）。

    workspace 缺省 = default_ws()。同一工作空间重复 set 会覆盖旧路径。
    """
    global _PERSIST_PATH
    with _PERSIST_LOCK:
        ws = _norm_ws(workspace or default_ws())
        _PERSIST_BY_WS[ws] = path or ""
        if workspace is None or ws == _norm_ws(default_ws()):
            _PERSIST_PATH = path
        if path:
            try:
                os.makedirs(os.path.dirname(path), exist_ok=True)
            except OSError:
                pass


def get_persist_path(workspace: str | None = None) -> str | None:
    ws = _norm_ws(workspace or default_ws())
    if ws in _PERSIST_BY_WS:
        return _PERSIST_BY_WS[ws] or None
    return _PERSIST_PATH


def _persist_path_for(ws: str | None) -> str | None:
    """记录/读取用的路径：显式 set 过的优先，否则按默认路径回落。"""
    return get_persist_path(ws) or get_persist_path()


def _read_records(path: str | None = None) -> list[dict[str, Any]]:
    if not path or not os.path.isfile(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()]
    except Exception as e:
        diag.warn_exc("sandbox", "审计日志损坏，按空表处理", e)
        return []


def _write_records(records: list[dict[str, Any]], path: str | None = None) -> None:
    if not path:
        return
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix="dsone-bash-", dir=os.path.dirname(path))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                for rec in records:
                    fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)
    except Exception as e:
        diag.warn_exc("sandbox", "清理临时文件失败", e)


def _migrate_legacy_locked(path: str | None, ws: str) -> None:
    """把旧版（无 workspace 字段）记录一次性迁移到按 ws 隔离的文件里。

    只在目标文件尚不存在时做，避免重复追加；迁移后旧文件保留不删（只读兼容）。
    """
    if not path or ws in _PERSIST_MIGRATED:
        return
    _PERSIST_MIGRATED.add(ws)
    if os.path.isfile(path):
        return
    legacy = _PERSIST_PATH
    if not legacy or _norm_ws(legacy) == _norm_ws(path):
        return
    try:
        legacy_recs = _read_records(legacy)
    except Exception:      # noqa: BLE001
        return
    if not legacy_recs:
        return
    try:
        _write_records(legacy_recs, path)
    except Exception:      # noqa: BLE001
        pass


def record_start(call_id: str, pid: int, command: str, cwd: str | None,
                 req_id: str | None, workspace: str | None = None) -> None:
    if not call_id:
        return
    ws = _norm_ws(workspace or default_ws())
    path = _persist_path_for(ws)
    with _PERSIST_LOCK:
        _migrate_legacy_locked(path, ws)
        records = [r for r in _read_records(path) if r.get("call_id") != call_id]
        records.append({
            "call_id": call_id, "pid": int(pid or 0),
            "command": str(command or "")[:300], "cwd": str(cwd or ""),
            "req_id": str(req_id or ""), "started": round(time.time(), 3),
            "workspace": workspace or "",
        })
        _write_records(records[-200:], path)


def record_end(call_id: str, workspace: str | None = None) -> None:
    if not call_id:
        return
    ws = _norm_ws(workspace or default_ws())
    path = _persist_path_for(ws)
    with _PERSIST_LOCK:
        records = [r for r in _read_records(path) if r.get("call_id") != call_id]
        _write_records(records, path)


def pid_alive(pid: int) -> bool:
    """进程是否仍在运行（Windows 用 OpenProcess + GetExitCodeProcess）。"""
    if not pid or pid <= 0:
        return False
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    try:
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        k.OpenProcess.restype = ctypes.c_void_p
        k.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
        k.GetExitCodeProcess.restype = ctypes.c_int
        k.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = k.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            ok = k.GetExitCodeProcess(handle, ctypes.byref(code))
            return bool(ok and code.value == 259)  # STILL_ACTIVE
        finally:
            k.CloseHandle(handle)
    except Exception as e:
        diag.warn_exc("sandbox", "CloseHandle 失败", e)
        return False


def scan_orphans(workspace: str | None = None) -> list[dict[str, Any]]:
    """服务重启后列出上次遗留的 bash 登记（只列不杀，PID 可能已被复用）。

    workspace 缺省 = 默认工作空间；显式传入时只列该工作空间的记录。
    """
    ws = _norm_ws(workspace or default_ws())
    path = _persist_path_for(ws)
    with _PERSIST_LOCK:
        _migrate_legacy_locked(path, ws)
        records = _read_records(path)
    out = []
    for rec in records:
        item = dict(rec)
        item["alive"] = pid_alive(int(rec.get("pid") or 0))
        out.append(item)
    return out


# ---------------------------------------------------------------- 审计日志
_AUDIT_LOCK = threading.Lock()


def audit_event(workspace_root: str | None, kind: str, **fields: Any) -> None:
    """把「只给人看」的安全事件旁路写盘，绝不回喂模型（保前缀缓存）。"""
    if not workspace_root:
        return
    try:
        path = os.path.join(str(workspace_root), DATA_DIR_NAME, "audit", "security.jsonl")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        rec = {"ts": round(time.time(), 3), "kind": kind, **fields}
        with _AUDIT_LOCK:
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
    except Exception as e:
        diag.warn_exc("sandbox", "审计日志写入失败", e)
