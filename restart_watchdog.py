# -*- coding: utf-8 -*-
"""dsone 重启看门狗（由 /api/restart 持锁后拉起，全局同一时刻只有一个）。

流程：等端口释放 → 等旧 PID 真正退出 → 拉起新 main.py（日志按 generation
分文件）→ 轮询 /api/health，必须 pid 和 instance_id 都变才算成功 →
写 restart_state_<port>.json → 释放 restart_lock。

旧调用方式（无参数）仍兼容：old_pid / old_instance 从 instance_<port>.json
推断。
"""
import argparse
import os
import subprocess
import sys
import time

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from app import restart_coordinator as rc
from app import notify as _notify
from app.config import active_config_path

HOST = os.environ.get("CHAT_HOST", "127.0.0.1")
DEFAULT_PORT = int(os.environ.get("CHAT_PORT", "4466"))
LOG_FILE = os.path.join(rc.LOG_DIR, "restart_watchdog.log")


def _log(msg: str) -> None:
    """日志只写 UTF-8 文件；print 兜底吞异常（stderr 可能是 GBK）。"""
    line = "[%s] %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    try:
        os.makedirs(rc.LOG_DIR, exist_ok=True)
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    try:
        print(line, flush=True)
    except Exception:
        pass


def _prune_old_logs(keep: int = 30) -> None:
    """清理历史日志：instances/ 下按时间保留最新 keep 个 *.log，
    并删除超过 7 天未修改的 restart_watchdog_*.log。
    每次重启都会生成新日志文件，从不清理会无限增长（2026-12-29 治理）。
    任何失败都不影响重启主流程。"""
    try:
        inst_dir = os.path.join(rc.LOG_DIR, "instances")
        if os.path.isdir(inst_dir):
            logs = [os.path.join(inst_dir, n) for n in os.listdir(inst_dir)
                    if n.endswith(".log")]
            logs.sort(key=os.path.getmtime, reverse=True)
            for path in logs[keep:]:
                try:
                    os.remove(path)
                except OSError:
                    pass
        cutoff = time.time() - 7 * 86400
        for name in os.listdir(rc.LOG_DIR):
            if name.startswith("restart_watchdog_") and name.endswith(".log"):
                path = os.path.join(rc.LOG_DIR, name)
                try:
                    if os.path.getmtime(path) < cutoff:
                        os.remove(path)
                except OSError:
                    pass
    except Exception:
        pass


def _parse_args():
    p = argparse.ArgumentParser(description="dsone restart watchdog")
    p.add_argument("--old-pid", type=int, default=0)
    p.add_argument("--old-instance", default="")
    p.add_argument("--generation", default="")
    p.add_argument("--port", type=int, default=DEFAULT_PORT)
    p.add_argument("--wait-seconds", type=int, default=30,
                   help="由 /api/restart 传入（在途回合等待由 server 负责）")
    return p.parse_args()


def _fail(port, generation, message, child=None) -> int:
    _log("错误：" + message)
    rc.write_state("failed", port, generation=generation, error=message)
    # 新进程起来了但健康检查不通过时，别把它留成孤儿（单实例锁会挡住
    # 后续所有启动，必须收干净）。
    if child is not None:
        try:
            if rc.is_process_alive(child.pid):
                child.terminate()
        except Exception:
            pass
    rc.release_restart_lock(port)
    return 2


def main() -> int:
    started = time.time()
    args = _parse_args()
    port = args.port
    generation = args.generation or rc.new_instance_id()[:8]
    old = rc.read_instance(port)
    old_pid = args.old_pid or int(old.get("pid") or 0)
    old_instance = args.old_instance or old.get("instance_id", "")
    _prune_old_logs()
    _log("watchdog 启动（generation=%s，旧 pid=%s，端口=%d）"
         % (generation, old_pid, port))
    rc.write_state("waiting_port", port, generation=generation,
                   old_pid=old_pid, old_instance=old_instance)

    if not rc.wait_port_free(port, 60.0):
        return _fail(port, generation, "等待 60s 后端口仍被占用，放弃重启")

    rc.write_state("waiting_exit", port, generation=generation)
    if old_pid and not rc.wait_pid_gone(old_pid, port, 60.0):
        return _fail(port, generation,
                     "等待 60s 后旧进程 PID=%s 仍存活，放弃重启" % old_pid)

    python = sys.executable or "python"
    env = dict(os.environ)
    env["CHAT_PORT"] = str(port)
    # 默认监听局域网（0.0.0.0），方便手机 / 其它设备访问；
    # 显式设置过 CHAT_HOST 时以环境变量为准；空值视为未设置。
    env["CHAT_HOST"] = os.environ.get("CHAT_HOST") or "0.0.0.0"
    env["PYTHONIOENCODING"] = "utf-8"
    env["CHAT_QUIET"] = "1"
    inst_dir = os.path.join(rc.LOG_DIR, "instances")
    os.makedirs(inst_dir, exist_ok=True)
    inst_log = os.path.join(inst_dir, "main_%s.log" % generation)
    cmd = [python, "-u", os.path.join(BASE_DIR, "main.py")]
    _log("拉起新进程：%s（日志 %s）" % (" ".join(cmd), inst_log))
    rc.write_state("spawning", port, generation=generation, log=inst_log)

    flags = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW
    try:
        with open(inst_log, "a", encoding="utf-8") as logf:
            child = subprocess.Popen(
                cmd, cwd=BASE_DIR, env=env,
                stdout=logf, stderr=subprocess.STDOUT,
                creationflags=flags)
    except OSError as e:
        return _fail(port, generation, "拉起新进程失败：%s" % e)

    rc.write_state("verifying", port, generation=generation,
                   new_pid=child.pid, old_instance=old_instance)
    ok, health = rc.wait_new_instance(old_pid, old_instance, port, 180.0)
    if not ok:
        return _fail(port, generation,
                     "新进程 180s 内未通过 /api/health（最后应答 %r）" % (health,),
                     child)

    rc.write_state("healthy", port, generation=generation,
                   old_pid=old_pid, old_instance=old_instance,
                   new_pid=health.get("pid"),
                   new_instance=health.get("instance_id"))
    rc.release_restart_lock(port)
    elapsed = time.time() - started
    _log("新进程已就绪 ✓ pid=%s instance=%s（用时 %.1fs）" % (
        health.get("pid"), str(health.get("instance_id"))[:8], elapsed))
    # 重启感知 B：推「重启完成」卡片。watchdog 独立进程，直接读生效
    # config.json 的 notify 段（不依赖 server 进程内存里的 NOTIFY_CONFIG）。
    try:
        import json as _json
        with open(active_config_path(), "r", encoding="utf-8") as _f:
            _ncfg = _json.load(_f).get("notify") or {}
        if _ncfg.get("push_restart", True) and _ncfg.get("app_id")                 and _ncfg.get("open_id"):
            # sync=True：watchdog 推完即退出，异步线程会随进程被杀、请求发不出
            _ok = _notify.push_card(
                "✅ dsone 服务重启完成",
                "**旧实例**：`%s` → **新实例**：`%s`（pid=%s）\n\n"
                "健康检查通过，用时 %.1fs。" % (
                    (old_instance or "未知")[:8],
                    str(health.get("instance_id") or "未知")[:8],
                    health.get("pid") or "?", elapsed),
                str(_ncfg.get("base_url") or ""), sync=True)
            _log("飞书「重启完成」卡片已推送" if _ok else "飞书「重启完成」卡片推送失败")
    except Exception as e:
        _log("飞书重启完成推送失败（不影响重启）：%s" % e)
    return 0


if __name__ == "__main__":
    sys.exit(main())
