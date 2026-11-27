# -*- coding: utf-8 -*-
"""dsone 优雅重启守护（由 /api/restart 以隐藏窗口拉起，也可手动运行）。

流程：等 4466 端口释放 → 重新 python main.py（隐藏窗口，stdout/stderr 追加到
logs/restart_watchdog.log）→ 轮询 /api/health 直到新进程就绪后退出。
环境变量 CHAT_HOST / CHAT_PORT / CHAT_TOKEN 由父进程自动继承，无需 bat。
"""
import os
import socket
import subprocess
import sys
import time
import urllib.request

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
HOST = os.environ.get("CHAT_HOST", "127.0.0.1")
PORT = int(os.environ.get("CHAT_PORT", "4466"))
LOG_DIR = os.path.join(BASE_DIR, "logs")
LOG_FILE = os.path.join(LOG_DIR, "restart_watchdog.log")


def _log(msg: str) -> None:
    """日志只写 UTF-8 文件；print 兜底吞异常（stderr 重定向到文件时是 GBK，
    遇 ✓ 等非 GBK 字符会 UnicodeEncodeError 把 watchdog 打崩）。本函数绝不抛。"""
    line = "[%s] %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    try:
        print(line, flush=True)
    except Exception:
        pass


def wait_port_free(timeout: float = 60.0) -> bool:
    """等端口释放：连接 127.0.0.1:PORT 失败即视为无进程监听。
    （不能用 bind 探测——服务监听在 :: 双栈上，bind 0.0.0.0 会一直冲突。）"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(1.0)
        try:
            s.connect(("127.0.0.1", PORT))
            time.sleep(0.5)
        except OSError:
            return True
        except Exception as e:
            _log("wait_port_free 异常：%r" % (e,))
            return True
        finally:
            s.close()
    return False


def wait_healthy(timeout: float = 180.0) -> bool:
    url = "http://127.0.0.1:%d/api/health" % (PORT)
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=3) as r:
                if r.status == 200:
                    return True
        except Exception:
            time.sleep(1.0)
    return False


def main() -> int:
    try:
        return _main()
    except Exception:
        import traceback
        _log("watchdog 异常退出：\n" + traceback.format_exc())
        return 1


def _main() -> int:
    _log("watchdog 启动（等端口 %s:%d 释放）" % (HOST, PORT))
    if not wait_port_free():
        _log("错误：等待 %ds 后端口 %d 仍被占用，放弃重启" % (60, PORT))
        return 1

    python = sys.executable or "python"
    env = dict(os.environ)
    env.setdefault("CHAT_HOST", HOST)
    env["CHAT_PORT"] = str(PORT)
    env["PYTHONIOENCODING"] = "utf-8"  # 子进程 stdout 按 UTF-8 写日志，避免 GBK 乱码
    env["CHAT_QUIET"] = "1"  # 精简启动横幅，避免每次重启往日志灌【命令环境】长文本
    os.makedirs(LOG_DIR, exist_ok=True)
    logf = open(LOG_FILE, "a", encoding="utf-8")
    CREATE_NO_WINDOW = 0x08000000  # Windows：不弹控制台窗口
    creationflags = CREATE_NO_WINDOW if os.name == "nt" else 0
    _log("拉起新进程：%s %s" % (python, os.path.join(BASE_DIR, "main.py")))
    subprocess.Popen(
        [python, "-u", os.path.join(BASE_DIR, "main.py")],
        cwd=BASE_DIR, env=env, stdout=logf, stderr=subprocess.STDOUT,
        creationflags=creationflags,
    )
    if not wait_healthy():
        _log("错误：新进程 %ds 内未通过 /api/health，请查看 %s" % (180, LOG_FILE))
        return 2
    _log("新进程已就绪 ✓")
    return 0


if __name__ == "__main__":
    sys.exit(main())
