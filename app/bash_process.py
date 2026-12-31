"""bash 进程生命周期：登记 / 作业对象 / 进程树终止 / 后台守护（2026-11-15）。

从 app/tools.py 抽出的一段内聚子系统，避免「上帝文件」继续膨胀。
tools.py 通过同名别名继续导出这些函数与 ``_active_bash`` 表，
老会话回放 / 既有调用点 / 自测脚本都不需要改。

Windows 优先用带保护标志的 Job Object（TerminateJobObject 能杀掉被
& / nohup 脱离父 shell 的后台进程）；作业不可用时退回「后代 PID 逐杀」，
POSIX 用进程组。call_id→pid 由 bash_sandbox 持久化，支持重启后列出孤儿。
"""
from __future__ import annotations

import ctypes
import os
import signal
import subprocess
import threading
import time
from typing import Any

from . import bash_sandbox as sandbox
from . import diag

_kernel32 = None
if os.name == "nt":
    try:
        _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    except Exception:
        _kernel32 = None

# ===================== 运行中的 bash 进程登记表 =====================
# 让前端能“按 call_id 单独停掉某条正在跑的 bash”（比如启动了一个常驻服务、
# 想中途关掉它）。结构：
#   call_id -> {"proc": Popen, "killed": bool, "req_id": str|None,
#               "task_index": int|None, "descendants": set[int],
#               "background": bool, "job": HANDLE|None, "pgid": int|None}
# background：父 shell 已退出、但仍有进程在跑（如 `nohup ... &` 启动的服务）——
#   此时 run_bash 已返回，登记表保留，靠“停止”按钮管理。
# job：Windows 作业对象句柄（优先杀树手段）；pgid：POSIX 进程组 id（兜底杀树手段）。
# task_index 仅在 run_tasks 的子任务（run_subtasks -> 递归 run_agent_loop）里
# 才有值，用于整列“停止”时只杀该子任务的 bash，而不波及其余并行子任务。
# descendants 记录被 &/nohup 等脱离父 shell 的后台进程 PID（见 _bash_monitor），
# 供“停止”时按 PID 精确杀掉它们（父 shell 退出后进程树已无法用 /T 触及）。
# 注册在 run_bash 启动进程后完成；清理由 _bash_monitor 守护线程负责。
_active_bash_lock = threading.RLock()
_active_bash: dict[str, dict] = {}


def _drop_active(call_id: str | None, workspace: str | None = None) -> None:
    """移除内存登记并同步落盘（调用方可能已持锁，故锁是 RLock）。"""
    if not call_id:
        return
    with _active_bash_lock:
        dict.pop(_active_bash, call_id, None)
    sandbox.record_end(call_id, workspace)


def register_bash(call_id: str, proc, req_id: str | None = None,
                  task_index: int | None = None, command: str | None = None,
                  cwd: str | None = None, workspace: str | None = None) -> None:
    if not call_id:
        return
    with _active_bash_lock:
        _active_bash[call_id] = {"proc": proc, "killed": False,
                                 "req_id": req_id, "task_index": task_index,
                                 "descendants": set(), "job": None,
                                 "workspace": workspace or ""}
    # call_id→pid 落盘：服务重启后能列出上次遗留的后台进程（只列不杀）。
    # workspace 决定登记写到哪个工作空间的持久化文件（会话隔离，2026-12-30）。
    sandbox.record_start(call_id, getattr(proc, "pid", 0) or 0,
                         command or "", cwd, req_id, workspace)


def unregister_bash(call_id: str, workspace: str | None = None) -> None:
    _drop_active(call_id, workspace)


def is_bash_killed(call_id: str) -> bool:
    """run_bash 轮询用：判断本条调用是否已被用户请求终止。"""
    if not call_id:
        return False
    with _active_bash_lock:
        entry = _active_bash.get(call_id)
        return bool(entry and entry.get("killed"))


def _kill_entry(entry: dict) -> None:
    """杀掉一条 bash 登记。

    优先用 Windows 作业对象（TerminateJobObject）——无论子进程是否被 &/nohup
    脱离父 shell，都能一次性杀掉整棵进程树；失败时退回“父 shell 进程树 + 已
    脱离的后台进程 PID”逐杀。
    """
    job = entry.get("job")
    if job is not None and _kernel32 is not None:
        try:
            _kernel32.TerminateJobObject(job, 1)
        except Exception as e:
            diag.warn_exc("bash", "TerminateJobObject 失败", e)
        _win_close_job(job)
        entry["job"] = None          # 句柄已失效，后续别再重复 Terminate/Close
        return
    proc = entry.get("proc")
    _kill_process_tree(proc)
    for pid in list(entry.get("descendants") or []):
        _kill_pid(pid)


def _kill_active_bash(call_id: str | None, proc) -> None:
    """超时 / 用户停止统一走 job 感知的杀树路径（与 API 停止按钮同源）。

    旧实现直接 ``_kill_process_tree(proc)``（taskkill /T），杀不到已 reparent
    的 `nohup java &` 这类脱离子进程；job 路径用 TerminateJobObject 连根拔掉。
    """
    entry = None
    if call_id:
        with _active_bash_lock:
            entry = _active_bash.get(call_id)
    if entry:
        _kill_entry(entry)
    else:
        _kill_process_tree(proc)


def kill_bash(call_id: str) -> bool:
    """请求终止某条正在执行的 bash（含整个进程树 + 已脱离的后台进程）。

    返回是否找到该调用。
    """
    if not call_id:
        return False
    proc_alive = False
    with _active_bash_lock:
        entry = _active_bash.get(call_id)
        if not entry:
            return False
        entry["killed"] = True
        proc = entry["proc"]
        proc_alive = proc.poll() is None if proc is not None else False
    _kill_entry(entry)
    # 父 shell 已退出（如 `nohup java &` 启动的后台服务）——run_bash 早已返回，
    # 登记表可安全清除；前台仍在跑的进程则留给 run_bash 的轮询靠 is_bash_killed
    # 收尾并自行反注册，这里不抢删以免打断它。
    if not proc_alive:
        with _active_bash_lock:
            _drop_active(call_id, entry.get("workspace"))
    return True


def kill_bash_by_request(req_id: str | None) -> int:
    """终止某次请求内所有正在跑的 bash（点全局“停止”时连带杀掉挂起的命令）。

    含每条 bash 已脱离父 shell 的后台进程。返回被终止的调用数。
    """
    if not req_id:
        return 0
    targets = []
    with _active_bash_lock:
        for cid, entry in list(_active_bash.items()):
            if entry.get("req_id") == req_id:
                entry["killed"] = True
                targets.append((cid, entry))
    killed = 0
    for cid, entry in targets:
        _kill_entry(entry)
        proc = entry.get("proc")
        proc_alive = proc.poll() is None if proc is not None else False
        if not proc_alive:
            with _active_bash_lock:
                _drop_active(cid, entry.get("workspace"))
        killed += 1
    return killed


def kill_bash_by_task(req_id: str | None, task_index: int | None) -> int:
    """终止某次请求内、某个并行子任务（task_index）正在跑的 bash。

    用于 run_tasks 分栏的“停止”按钮：只杀这一条子任务的 bash，而不影响
    同请求下其余并行子任务。返回被终止的调用数。
    """
    if not req_id or task_index is None:
        return 0
    targets = []
    with _active_bash_lock:
        for cid, entry in list(_active_bash.items()):
            if entry.get("req_id") == req_id and entry.get("task_index") == task_index:
                entry["killed"] = True
                targets.append((cid, entry))
    killed = 0
    for cid, entry in targets:
        _kill_entry(entry)
        proc = entry.get("proc")
        proc_alive = proc.poll() is None if proc is not None else False
        if not proc_alive:
            with _active_bash_lock:
                _drop_active(cid, entry.get("workspace"))
        killed += 1
    return killed


def _kill_process_tree(proc) -> None:
    """终结进程及其整个子进程树。

    - Windows：taskkill /T /F 把 bash 及其派生的 server 等全部子进程一并杀掉；
    - POSIX：优先 os.killpg（需进程组），失败退回 proc.kill()。
    已自行退出则直接返回，避免对僵尸进程误操作。
    """
    if proc is None:
        return
    try:
        if proc.poll() is not None:
            return
    except Exception as e:
        diag.warn_exc("bash", "终止进程失败（proc.terminate）", e)
    pid = getattr(proc, "pid", None)
    if pid is None:
        return
    try:
        if os.name == "nt":
            # taskkill 是 Windows 内置，/T 递归子进程、/F 强制终止
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        else:
            try:
                os.killpg(os.getpgid(pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                proc.kill()
    except Exception as e:
        try:
            proc.kill()
        except Exception as e2:
            diag.warn_exc("bash", "二次 kill 也失败", e2)


# ===================== Windows 作业对象（Job Object） =====================
def _win_create_job(cfg: dict | None = None):
    """创建作业对象并设保护标志（仅 Windows）。失败返回 None。

    ``KILL_ON_JOB_CLOSE`` 让「关闭 job 句柄」= 整树消灭，超时/服务退出后
    不留幸存进程；内存上限防模型写出死循环 / fork 把本机内存吃光。
    两者都可在 tools.bash 里配置（内存上限填 0 即关闭）。
    """
    if _kernel32 is None:
        return None
    try:
        sandbox.configure_kernel32(_kernel32)
        h = _kernel32.CreateJobObjectW(None, None)
        if not h:
            return None
        why = sandbox.win_apply_job_limits(_kernel32, h, cfg=cfg or {})
        if why:
            # 设标志失败不致命：TerminateJobObject 仍能杀树，只是少了兜底保护。
            print(f"[bash] 作业对象限制未生效：{why}")
        return h
    except Exception as e:
        diag.warn_exc("bash", "创建 Job Object 失败", e)
        return None


def _win_assign_job(h_job, proc) -> bool:
    """把 proc 加入作业。成功返回 True；失败（如进程已在别的作业里）返回 False。"""
    if _kernel32 is None or h_job is None or proc is None:
        return False
    try:
        pid = getattr(proc, "pid", None)
        if not pid:
            return False
        h_proc = _kernel32.OpenProcess(0x1F0FFF, False, pid)  # PROCESS_ALL_ACCESS
        if not h_proc:
            return False
        try:
            return bool(_kernel32.AssignProcessToJobObject(h_job, h_proc))
        finally:
            _kernel32.CloseHandle(h_proc)
    except Exception as e:
        diag.warn_exc("bash", "CloseHandle(h_proc) 失败", e)
        return False


def _win_close_job(h_job) -> None:
    if _kernel32 is None or h_job is None:
        return
    try:
        _kernel32.CloseHandle(h_job)
    except Exception as e:
        diag.warn_exc("bash", "CloseHandle(h_job) 失败", e)


def _win_job_pids(h_job):
    """返回作业内当前所有进程 PID（含命令行已启动但仍在跑的后台服务）。失败返回 []。"""
    if _kernel32 is None or h_job is None:
        return []
    try:
        # JOBOBJECT_BASIC_PROCESS_ID_LIST（info class=3）：头部 2 个 ULONG + 变长 PID 数组
        MAXN = 512
        class _PidList(ctypes.Structure):
            _fields_ = [("NumberOfAssignedProcesses", ctypes.c_ulong),
                        ("NumberOfProcessIdsInList", ctypes.c_ulong),
                        ("ProcessIdList", ctypes.c_ulong * MAXN)]
        buf = _PidList()
        ok = _kernel32.QueryInformationJobObject(
            h_job, 3, ctypes.byref(buf), ctypes.sizeof(buf), None)
        if not ok:
            return []
        return [buf.ProcessIdList[i] for i in range(buf.NumberOfProcessIdsInList)]
    except Exception as e:
        diag.warn_exc("bash", "列举后代 PID 失败", e)
        return []


def _list_descendant_pids(root_pid: int) -> set[int]:
    """返回 root_pid 的整个后代进程树（递归，不含 root 自身）。

    关键作用：捕获被 `&` / `nohup` / `disown` 等“脱离父 shell”的后台进程
    （如 `nohup java -jar ... &` 启动的 server）。这类进程在父 shell 退出后
    会重新挂靠到系统进程，单纯按父 shell 的进程树（taskkill /T）无法再触及，
    必须趁父 shell 还活着时把它们的 PID 抓下来，之后按 PID 精确杀。
    """
    result: set[int] = set()
    if not root_pid:
        return result
    try:
        if os.name == "nt":
            out = subprocess.run(
                ["wmic", "process", "where", f"ParentProcessId={root_pid}",
                 "get", "ProcessId"],
                capture_output=True, text=True, timeout=5,
            ).stdout
            children = []
            for line in out.splitlines():
                line = line.strip()
                if line.isdigit():
                    children.append(int(line))
        else:
            out = subprocess.run(
                ["ps", "-o", "pid=", "--ppid", str(root_pid)],
                capture_output=True, text=True, timeout=5,
            ).stdout
            children = []
            for line in out.splitlines():
                line = line.strip()
                if line.isdigit():
                    children.append(int(line))
        for c in children:
            if c != root_pid:
                result.add(c)
                result |= _list_descendant_pids(c)
    except Exception as e:
        diag.warn_exc("bash", "递归收集后代 PID 失败", e)
    return result


def _pid_alive(pid: int) -> bool:
    if not pid:
        return False
    try:
        if os.name == "nt":
            out = subprocess.run(
                ["tasklist", "/fi", f"PID eq {pid}"],
                capture_output=True, text=True, timeout=5,
            ).stdout
            return str(pid) in out
        os.kill(pid, 0)
        return True
    except Exception as e:
        diag.warn_exc("bash", "设置 Job 限制失败", e)
        return False


def _kill_pid(pid: int) -> None:
    """按 PID 强制终止单个进程（用于杀已脱离父 shell 的后台进程）。"""
    if not pid:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/PID", str(pid)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5,
            )
        else:
            os.kill(pid, signal.SIGKILL)
    except Exception as e:
        diag.warn_exc("bash", f"SIGKILL pid={pid} 失败", e)


def _posix_group_alive(pgid) -> bool:
    """POSIX：进程组是否还有存活进程（用于判断 & 启动的后台服务是否仍在跑）。"""
    if not pgid:
        return False
    try:
        os.killpg(int(pgid), 0)
        return True
    except (ProcessLookupError, PermissionError, OSError):
        return False


def _tracked_alive(entry) -> bool:
    """该命令是否还有“后台仍在跑”的进程（父 shell 已退、子进程/服务未退）。

    依登记信息判断：有作业对象看作业内残留 PID；Windows 兜底看已记录的后代；
    POSIX 看进程组。
    """
    if not entry:
        return False
    job = entry.get("job")
    if job is not None:
        return bool(_win_job_pids(job))
    if os.name == "nt":
        return any(_pid_alive(p) for p in entry.get("descendants") or [])
    return _posix_group_alive(entry.get("pgid"))


def _bash_monitor(call_id: str, proc) -> None:
    """后台守护线程：仅负责“自然结束后清理登记表”，停止由 kill_* 处理。

    - 有作业对象（Windows 主路径）：父 shell 退出后低频（1s）查作业内是否还有
      进程；空了就关闭作业并移除登记；否则保留（如常驻服务）。
    - 无作业（兜底/POSIX）：父 shell 存活的前 1.5s 每 50ms 抓一次后代 PID（抓
      被 &/nohup 脱离的进程），避免 wmic 长期风暴；之后低频检查已记录后代/进程组
      是否还活着以做清理。
    """
    if os.name == "nt" and proc is not None:
        deadline = time.monotonic() + 1.5
    else:
        deadline = 0.0
    while True:
        with _active_bash_lock:
            entry = _active_bash.get(call_id)
            if not entry:
                return  # 已被 kill_* 清理
            if entry.get("killed"):
                return  # 被停止的条目交给 kill_* 收尾
            job = entry.get("job")
            alive = proc.poll() is None if proc is not None else False
        if job is not None:
            # Windows 作业主路径：查作业内残留进程
            if not alive and not _win_job_pids(job):
                _win_close_job(job)
                with _active_bash_lock:
                    _drop_active(call_id, entry.get("workspace"))
                return
            time.sleep(1)
        elif os.name == "nt":
            # Windows 兜底：启动窗口内高频抓后代，之后低频清理
            if alive:
                try:
                    desc = _list_descendant_pids(proc.pid) if proc is not None else set()
                except Exception:
                    desc = set()
                with _active_bash_lock:
                    if call_id in _active_bash:
                        entry["descendants"].update(desc)
                time.sleep(0.05 if time.monotonic() < deadline else 1)
            else:
                stored = list(entry.get("descendants") or [])
                if not any(_pid_alive(p) for p in stored):
                    with _active_bash_lock:
                        _drop_active(call_id, entry.get("workspace"))
                    return
                time.sleep(1)
        else:
            # POSIX：用进程组判断后代是否还活着
            if not alive and not _posix_group_alive(entry.get("pgid")):
                with _active_bash_lock:
                    _drop_active(call_id, entry.get("workspace"))
                return
            time.sleep(1)


