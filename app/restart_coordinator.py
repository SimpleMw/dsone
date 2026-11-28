# -*- coding: utf-8 -*-
"""重启仲裁、实例标识与单实例锁。

解决三件事：
1. 单实例：server 启动前抢 server_lock_<port>.json，重复启动直接拒绝，
   杜绝 Windows 上 SO_REUSEADDR 允许多个进程同时 LISTEN 同一端口
   （表现为"重启后请求随机打到旧实例、功能时好时坏"）。
2. 重启幂等：/api/restart 先抢 restart_lock_<port>.json；已有重启在进行
   直接返回 409，不再 Popen 第二个 watchdog。
3. 结果可核验：实例启动写 instance_<port>.json（pid + instance_id），
   watchdog 必须等 pid 和 instance_id 都变才算重启成功，而不是只看
   /api/health 的 200。

全部基于标准库 + 原子文件操作；不进 LLM 上下文，不影响 KV 前缀。
"""
from __future__ import annotations

import json
import os
import socket
import time
import uuid

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOG_DIR = os.path.join(BASE_DIR, "logs")

SERVER_LOCK_TTL = 300.0
RESTART_LOCK_TTL = 600.0


def _port(port=None) -> int:
    if port is not None:
        return int(port)
    raw = os.environ.get("CHAT_PORT", "4466")
    try:
        return int(raw)
    except (TypeError, ValueError):
        return 4466


def _path(kind: str, port=None) -> str:
    return os.path.join(LOG_DIR, "%s_%d.json" % (kind, _port(port)))


def paths(port=None) -> dict:
    p = _port(port)
    return {
        "server_lock": _path("server_lock", p),
        "restart_lock": _path("restart_lock", p),
        "restart_state": _path("restart_state", p),
        "instance": _path("instance", p),
    }


def atomic_write_json(path: str, data: dict) -> dict:
    """同目录临时文件 + fsync + os.replace，读者永远看不到半截 JSON。"""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = "%s.tmp.%d" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    return data


def read_json(path: str, default=None):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError, TypeError):
        return default


def new_instance_id() -> str:
    return uuid.uuid4().hex


def _exclusive_create(path: str, payload: dict, ttl: float, retry: int = 2):
    """原子创建锁文件；已存在但未过期/持有者还活着 → 返回 (False, 现状)。"""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    now = time.time()
    data = dict(payload)
    data.update({"ts": now, "expires": now + ttl})
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except FileExistsError:
        cur = read_json(path) or {}
        expired = now > float(cur.get("expires") or 0)
        holder_dead = cur.get("pid") is not None and not is_process_alive(cur.get("pid"))
        if (expired or holder_dead) and retry > 0:
            try:
                os.unlink(path)
            except OSError:
                return False, cur
            return _exclusive_create(path, payload, ttl, retry - 1)
        return False, cur
    except OSError:
        return False, {}
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
    except OSError:
        return False, {}
    return True, data


def acquire_server_lock(port=None, instance_id: str = "") -> tuple[bool, dict]:
    """server 启动前调用。失败时调用方必须立刻退出，不要继续 bind。"""
    return _exclusive_create(
        paths(port)["server_lock"],
        {"pid": os.getpid(), "instance_id": instance_id, "op": "server"},
        SERVER_LOCK_TTL,
    )


def release_server_lock(port=None, pid=None) -> bool:
    path = paths(port)["server_lock"]
    cur = read_json(path)
    if not cur or (pid is not None and str(cur.get("pid")) != str(pid)):
        return False
    try:
        os.unlink(path)
        return True
    except OSError:
        return False


def read_server_lock(port=None) -> dict:
    return read_json(paths(port)["server_lock"], {}) or {}


def acquire_restart_lock(payload: dict, port=None) -> tuple[bool, dict]:
    """api/restart 调用。payload 需含 old_pid / old_instance / generation。"""
    return _exclusive_create(paths(port)["restart_lock"], payload, RESTART_LOCK_TTL)


def release_restart_lock(port=None) -> bool:
    try:
        os.unlink(paths(port)["restart_lock"])
        return True
    except OSError:
        return False


def read_restart_lock(port=None) -> dict:
    return read_json(paths(port)["restart_lock"], {}) or {}


def write_state(phase: str, port=None, **kw) -> dict:
    data = {"phase": phase, "ts": time.time()}
    data.update(kw)
    return atomic_write_json(paths(port)["restart_state"], data)


def read_state(port=None) -> dict:
    return read_json(paths(port)["restart_state"], {}) or {}


def clear_state(port=None) -> None:
    try:
        os.unlink(paths(port)["restart_state"])
    except OSError:
        pass


def write_instance(pid, port, instance_id: str, started_at=None) -> dict:
    return atomic_write_json(paths(port)["instance"], {
        "pid": int(pid),
        "port": int(port),
        "instance_id": instance_id,
        "started_at": started_at or time.time(),
    })


def read_instance(port=None) -> dict:
    return read_json(paths(port)["instance"], {}) or {}


def is_process_alive(pid) -> bool:
    if pid is None:
        return False
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        # PROCESS_QUERY_LIMITED_INFORMATION；GetExitCodeProcess 返回 259 = STILL_ACTIVE
        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == 259
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def fetch_health(port=None, timeout: float = 3.0) -> dict:
    import urllib.request
    url = "http://127.0.0.1:%d/api/health" % _port(port)
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            if resp.status == 200:
                data = json.loads(resp.read().decode("utf-8"))
                return data if isinstance(data, dict) else {}
    except Exception:
        pass
    return {}


def wait_port_free(port=None, timeout: float = 60.0, tick: float = 0.5) -> bool:
    """connect 探测端口释放（服务监听在 :: 双栈，不能用 bind 探测）。"""
    deadline = time.time() + timeout
    p = _port(port)
    while time.time() < deadline:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(1.0)
        try:
            sock.connect(("127.0.0.1", p))
        except OSError:
            return True
        except Exception:
            return True
        finally:
            sock.close()
        time.sleep(tick)
    return False


def wait_pid_gone(pid, port=None, timeout: float = 60.0, tick: float = 0.5) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not is_process_alive(pid):
            return True
        time.sleep(tick)
    return False


def wait_new_instance(old_pid, old_instance: str, port=None,
                      timeout: float = 180.0, tick: float = 1.0) -> tuple[bool, dict]:
    """重启成功的唯一判据：pid 变了且 instance_id 变了。"""
    deadline = time.time() + timeout
    last = {}
    while time.time() < deadline:
        health = fetch_health(port)
        if health.get("ok"):
            last = health
            pid_ok = str(health.get("pid")) != str(old_pid)
            # 老调用方可能没有 instance_id；有就一定要比，没有才退回只比 pid
            inst_ok = (not old_instance) or health.get("instance_id") != old_instance
            if pid_ok and inst_ok:
                return True, health
        time.sleep(tick)
    return False, last
