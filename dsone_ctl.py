# -*- coding: utf-8 -*-
"""dsone 唯一控制入口：restart / status / logs / start / selftest。

设计目标：桌面、agent、人工都只用这一条命令，不再有 nohup main.py、
taskkill /T、一次性 ps1 等即兴路径。

    python dsone_ctl.py restart [--force] [--wait 30]
    python dsone_ctl.py status
    python dsone_ctl.py logs [N]
    python dsone_ctl.py start
    python dsone_ctl.py selftest [tests/run.py 的参数，原样透传]

selftest 的解释器取 DSONE_TEST_PYTHON（未设则 DSONE_PYTHON / 当前解释器）。

restart 只在 health 的 pid 和 instance_id 都变时才返回 0；服务没起来时
直接拉起新实例，不经过 watchdog。退出码：0 成功 / 1 失败 / 2 参数错。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from app import restart_coordinator as rc  # noqa: E402

DEFAULT_PORT = int(os.environ.get("CHAT_PORT", "4466"))
DEFAULT_PYTHON = os.environ.get("DSONE_PYTHON", sys.executable)

# ---------------------------------------------------------------------------
# CHAT_TOKEN 自动解析（从启动 bat 中读取）
#
# 【为什么必须从 bat 解析】
#   本项目的 CHAT_TOKEN 目前由用户手动维护在桌面启动脚本里
#   （形如 set "CHAT_TOKEN=xxx" 的一行），这是用户日常轮换/修改 token
#   的唯一入口。环境变量 CHAT_TOKEN 只在「通过该 bat 启动」的进程树里
#   存在；dsone_ctl.py 作为独立控制脚本运行时（终端直接调用、计划任务
#   调用等）环境里通常没有这个变量，若拿不到 token 所有 API 请求都会
#   401。因此这里退而求其次：直接读取 bat 文件本身，把 token 解析出来，
#   保证控制脚本与服务端始终使用同一份 token（单一事实来源 = 那个 bat）。
#
# 【安全边界】
#   - 只读：本逻辑仅以只读方式打开本机文件，不写入、不修改 bat；
#   - 不出机器：token 只在本地进程内使用（放进对本机 127.0.0.1 服务
#     的请求头），不打印、不落日志、不上传；
#   - 失败静默：文件不存在 / 读不动 / 没有 token 行时一律返回空串，
#     由上层按「未配置 token」处理，不抛异常中断控制流程；
#   - 风险须知：能读到桌面文件的进程理论上也能读到 token，这是「token
#     写在 bat 里」这一现状的固有代价，并非本逻辑引入的新暴露面。
#
# 【长期计划】
#   token 最终应挪入 config.json（已在 .gitignore 中，不会入库），
#   由服务端与 dsone_ctl 共同从配置读取，届时删除本段 bat 解析逻辑。
#   在那之前，本函数是控制脚本能拿到 token 的唯一可靠途径。
# ---------------------------------------------------------------------------

# bat 启动脚本候选路径，按优先级排列：桌面常用名 > 仓库内 > 桌面旧名。
# 找到第一个含 CHAT_TOKEN 的文件即停止，避免读到过期副本。
_BAT_CANDIDATES = (
    os.path.expanduser("~/Desktop/start-dsone.bat"),
    os.path.join(BASE_DIR, "start-dsone.bat"),
    os.path.expanduser("~/Desktop/dsone-快速重启.bat"),
)

# 匹配 bat 中的 set 行：兼容带引号 / 不带引号两种写法，
# 捕获到行尾或引号为止的 token 值。
_TOKEN_RE = re.compile(r'CHAT_TOKEN\s*=\s*"?([^"\r\n]+)"?')


def _token_from_bat(path: str) -> str:
    """从 bat 的 set "CHAT_TOKEN=..." 行提取 token；读不到返回空串。

    逐行扫描而非整读：bat 可能很大且编码混杂，errors="ignore" 容忍
    非 UTF-8 字节（如 GBK 中文注释），避免解码崩溃。任何 OSError
    （文件被占用、权限不足等）都静默降级为空串——token 拿不到只是
    后续请求会 401，不应让控制脚本在启动阶段直接崩掉。
    """
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                m = _TOKEN_RE.search(line)
                if m:
                    return m.group(1).strip()
    except OSError:
        pass
    return ""


def _resolve_token(explicit: str = "") -> str:
    """token 优先级：显式参数 > 环境变量 > 桌面/仓库 bat。

    显式参数留给未来 CLI 传参用；环境变量优先于 bat，因为「由 bat
    启动的进程」环境里已有正确的 token，没必要再读文件；bat 解析
    只作为独立运行时的兜底。全部落空返回空串，由调用方决定报错方式。
    """
    if explicit:
        return explicit
    tok = os.environ.get("CHAT_TOKEN", "")
    if tok:
        return tok
    for path in _BAT_CANDIDATES:
        if os.path.isfile(path):
            tok = _token_from_bat(path)
            if tok:
                return tok
    return ""


# 模块加载时解析一次即可：控制脚本生命周期内 token 不会变。
DEFAULT_TOKEN = _resolve_token()


def _headers(token: str) -> dict:
    h = {"Content-Type": "application/json"}
    if token:
        h["X-DSone-Token"] = token
    return h


def _post(port: int, path: str, body: dict, token: str, timeout: float = 10.0):
    req = urllib.request.Request(
        "http://127.0.0.1:%d%s" % (port, path),
        data=json.dumps(body).encode("utf-8"),
        headers=_headers(token), method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            try:
                return resp.status, json.loads(raw)
            except ValueError:
                return resp.status, {}
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, {"error": raw[:300]}
    except Exception as e:
        return 0, {"error": str(e)}


def _poll_state(port: int, generation: str, timeout: float):
    """盯 restart_state_<port>.json，只认本次 generation 的终态。"""
    deadline = time.time() + timeout
    last = {}
    while time.time() < deadline:
        state = rc.read_state(port)
        # 旧版服务端返回的 202 没有 generation（升级过渡期），
        # 此时按最新状态文件跟踪即可。
        if state and (not generation or state.get("generation") == generation):
            last = state
            if state.get("phase") == "healthy":
                return True, state
            if state.get("phase") == "failed":
                return False, state
        time.sleep(1.0)
    last["phase"] = "timeout"
    return False, last


def _spawn_server(port: int, token: str, python: str):
    """服务没在跑时直接拉起；单实例锁由 main.py 自己抢。"""
    env = dict(os.environ)
    env["CHAT_PORT"] = str(port)
    # 默认监听局域网（0.0.0.0），方便手机 / 其它设备访问；
    # 可用环境变量 CHAT_HOST 覆盖回 127.0.0.1（空值视为未设置）。
    env["CHAT_HOST"] = os.environ.get("CHAT_HOST") or "0.0.0.0"
    if token:
        env["CHAT_TOKEN"] = token
    env["CHAT_QUIET"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    inst_dir = os.path.join(rc.LOG_DIR, "instances")
    os.makedirs(inst_dir, exist_ok=True)
    log_path = os.path.join(inst_dir, "manual_%d.log" % int(time.time()))
    flags = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW
    with open(log_path, "a", encoding="utf-8") as logf:
        child = subprocess.Popen(
            [python, "-u", os.path.join(BASE_DIR, "main.py")],
            cwd=BASE_DIR, env=env, stdout=logf, stderr=subprocess.STDOUT,
            creationflags=flags)

    deadline = time.time() + 180.0
    while time.time() < deadline:
        code = child.poll()
        if code == 2:
            print("[失败] 已有 dsone 实例在运行（单实例锁拒绝启动）。"
                  "如需重启请用 dsone_ctl.py restart。")
            return False
        if code is not None and code != 0:
            print("[失败] 新进程提前退出，exit=%s，日志：%s" % (code, log_path))
            return False
        health = rc.fetch_health(port)
        inst = rc.read_instance(port)
        if health.get("ok") and str(inst.get("pid")) == str(child.pid):
            print("[成功] 服务已启动：pid=%s instance=%s 日志=%s" % (
                child.pid, str(inst.get("instance_id"))[:8], log_path))
            return True
        time.sleep(1.0)
    print("[失败] 180s 内未就绪，日志：%s" % log_path)
    return False


def cmd_restart(args) -> int:
    port, token, python = args.port, args.token, args.python
    health = rc.fetch_health(port, timeout=3.0)
    if not health.get("ok"):
        print("[提示] 服务当前未就绪，直接拉起新实例（不走 watchdog）...")
        return 0 if _spawn_server(port, token, python) else 1

    old_pid = health.get("pid")
    old_inst = health.get("instance_id", "")
    status, body = _post(port, "/api/restart",
                         {"force": args.force, "wait_seconds": args.wait},
                         token)
    if status == 202:
        generation = body.get("generation") or ""
        print("[重启中] 已受理 generation=%s，旧 pid=%s，等在途回合收尾..." %
              (generation, old_pid))
    elif status == 409:
        generation = body.get("generation") or rc.read_restart_lock(port).get("generation", "")
        print("[重启中] 已有重启在进行（generation=%s），转为等待结果..." % generation)
    else:
        print("[失败] /api/restart 返回 %s：%s" % (status, body.get("error") or body))
        return 1

    timeout = max(args.wait, 0) + args.timeout
    ok, state = _poll_state(port, generation, timeout)
    if ok:
        print("[成功] 重启完成：pid %s → %s，instance %s → %s（generation=%s）" % (
            old_pid, state.get("new_pid"),
            str(old_inst)[:8], str(state.get("new_instance"))[:8], generation))
        return 0
    print("[失败] 重启未完成：phase=%s error=%s" % (
        state.get("phase"), state.get("error") or "超时"))
    return 1


def _listeners(port: int):
    if os.name != "nt":
        return []
    try:
        out = subprocess.run(["netstat", "-ano"], capture_output=True,
                             text=True, encoding="utf-8", errors="replace",
                             timeout=8).stdout
    except Exception:
        return []
    found = set()
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[1].endswith(":%d" % port) \
                and parts[3].upper() == "LISTENING":
            found.add(parts[4])
    return sorted(found, key=lambda x: int(x) if x.isdigit() else 0)


def cmd_status(args) -> int:
    port = args.port
    health = rc.fetch_health(port, timeout=3.0)
    inst = rc.read_instance(port)
    state = rc.read_state(port)
    s_lock = rc.read_server_lock(port)
    r_lock = rc.read_restart_lock(port)
    listeners = _listeners(port)
    print("端口：%d" % port)
    print("health：%s" % (json.dumps(health, ensure_ascii=False) if health else "不可达"))
    print("instance：pid=%s instance=%s" % (
        inst.get("pid"), str(inst.get("instance_id"))[:8]))
    print("监听进程：%s%s" % (
        ", ".join(listeners) if listeners else "无",
        "  ⚠️ 多实例并存！应只保留 health 里的 pid" if len(listeners) > 1 else ""))
    print("server_lock：%s%s" % (
        s_lock.get("pid") or "无",
        "" if not s_lock.get("pid") or rc.is_process_alive(s_lock["pid"]) else "  ⚠️ 持有者已退出"))
    print("restart_lock：%s" % (r_lock.get("generation") or "无"))
    print("restart_state：%s %s" % (
        state.get("phase") or "无", state.get("generation") or ""))
    if args.json:
        print("JSON=" + json.dumps({
            "health": health, "instance": inst, "state": state,
            "server_lock": s_lock, "restart_lock": r_lock,
            "listeners": listeners,
        }, ensure_ascii=False))
    return 0 if health.get("ok") and len(listeners) <= 1 else 1


def cmd_logs(args) -> int:
    port = args.port
    state = rc.read_state(port)
    gen = state.get("generation")
    candidates = []
    inst_dir = os.path.join(rc.LOG_DIR, "instances")
    if gen:
        candidates.append(os.path.join(inst_dir, "main_%s.log" % gen))
    if os.path.isdir(inst_dir):
        candidates.extend(
            os.path.join(inst_dir, name) for name in sorted(
                os.listdir(inst_dir), reverse=True) if name.endswith(".log"))
    candidates.append(os.path.join(rc.LOG_DIR, "restart_watchdog.log"))
    path = next((p for p in candidates if os.path.isfile(p)), None)
    if not path:
        print("[提示] 没有找到重启日志")
        return 1
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        lines = f.readlines()[-args.lines:]
    print("==== %s ====" % path)
    sys.stdout.write("".join(lines))
    return 0


def main() -> int:
    # selftest 的参数与 runner 完全一致（--list / --only / --timeout ...），
    # 在 argparse 之前直接透传，避免两级解析器抢同一批 flag。
    if len(sys.argv) > 1 and sys.argv[1] == "selftest":
        runner = os.path.join(BASE_DIR, "tests", "run.py")
        python = os.environ.get("DSONE_TEST_PYTHON", DEFAULT_PYTHON)
        return subprocess.call([python, runner] + sys.argv[2:], cwd=BASE_DIR)

    p = argparse.ArgumentParser(description="dsone 控制入口")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("restart", help="优雅重启（唯一入口）")
    r.add_argument("--force", action="store_true", help="立即中断在途回合")
    r.add_argument("--wait", type=int, default=30, help="等在途回合的秒数")
    r.add_argument("--timeout", type=int, default=240, help="等待新实例就绪的额外秒数")
    r.add_argument("--port", type=int, default=DEFAULT_PORT)
    r.add_argument("--token", default=DEFAULT_TOKEN)
    r.add_argument("--python", default=DEFAULT_PYTHON)
    r.set_defaults(func=cmd_restart)

    s = sub.add_parser("status", help="查看实例 / 锁 / 监听进程")
    s.add_argument("--port", type=int, default=DEFAULT_PORT)
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_status)

    l = sub.add_parser("logs", help="查看最近一次重启日志")
    l.add_argument("lines", nargs="?", type=int, default=40)
    l.add_argument("--port", type=int, default=DEFAULT_PORT)
    l.set_defaults(func=cmd_logs)

    st = sub.add_parser("start", help="服务未起时直接拉起")
    st.add_argument("--port", type=int, default=DEFAULT_PORT)
    st.add_argument("--token", default=DEFAULT_TOKEN)
    st.add_argument("--python", default=DEFAULT_PYTHON)
    st.set_defaults(func=lambda a: 0 if _spawn_server(a.port, a.token, a.python) else 1)

    args = p.parse_args()
    try:
        return args.func(args)
    except KeyboardInterrupt:
        print("\n[中断]")
        return 1


if __name__ == "__main__":
    sys.exit(main())
