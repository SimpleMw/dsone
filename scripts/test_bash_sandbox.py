"""bash 纵深防御 / 执行层加固自测（纯本地，不连模型、不启服务）。

    D:/soft/miniconda/envs/myenv/python.exe scripts/test_bash_sandbox.py

覆盖：不透明命令辅助、动词级硬拒绝、网络出口、环境变量白名单、Job Object
标志、双端截断、实时输出、进程登记持久化、前后端接线静态断言。
"""
from __future__ import annotations
from server_sources import server_code, server_ast, tools_code, docs_code  # noqa: E402

import os
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import bash_sandbox as S  # noqa: E402
from app import config as C  # noqa: E402
from app import tools as T  # noqa: E402
# --- app.js split helper: concatenate all split files for string-presence checks ---
_APP_JS_SPLIT_FILES = ['app-core.js', 'app-mcp.js', 'app-chat.js', 'app-tools.js', 'app-workspace.js', 'app-tasks.js', 'app-voice.js']
def _read_app_js():
    """Read all app-*.js split files and return concatenated content."""
    parts = []
    for _f in _APP_JS_SPLIT_FILES:
        _p = ROOT / "static" / _f
        if _p.exists():
            parts.append(_p.read_text(encoding="utf-8"))
    return "\n".join(parts)

PASS = 0
FAIL = 0


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        print(f"FAIL  {name}  {extra}")


TMP = tempfile.gettempdir()
CWD = tempfile.mkdtemp(prefix="dsone-sandbox-")

# ---------------------------------------------------------------- 硬拒绝
for cmd, label in [
    ("rm -rf ~", "rm 家目录"), ("rm -rf $HOME", "rm HOME"),
    ("del /s C:/Windows/temp", "del /s"), ("format c:", "format"),
    ("diskpart", "diskpart"), ("icacls C:/x /grant Everyone:F", "icacls"),
    ("Remove-Item -Path C:/x -Recurse", "Remove-Item"),
    ("mkfs.ext4 /dev/sda", "mkfs"),
    ("dd if=/dev/zero of=/dev/sda", "dd 块设备"),
    ("shutdown /s", "shutdown"),
]:
    check(f"硬拒绝 {label}", bool(S.hard_deny_reason(cmd)), cmd)
for cmd in ["ls -la", "git status", "python --version", "echo hi > out.txt",
            "rm -rf ./build", "cp a.txt b.txt"]:
    check("正常命令不被硬拒绝：" + cmd[:18], S.hard_deny_reason(cmd) == "", cmd)

# ---------------------------------------------------------------- 网络出口
check("URL 目标提取", S.network_targets("curl http://192.168.2.39:6767/search?q=1")
      and S.network_targets("curl http://192.168.2.39:6767/search?q=1")[0] == "192.168.2.39")
check("字面 IP 提取", "10.0.0.5" in S.network_targets("ping 10.0.0.5"))
check("公网不算违规", S.check_network("curl https://example.com", {"network_policy": "deny_private"})["action"] == "allow")
check("私网被识别", S.check_network("curl http://192.168.2.39/x", {"network_policy": "deny_private"})["action"] == "deny")
check("云元数据被识别", S.check_network("curl http://169.254.169.254/latest/meta-data",
                                  {"network_policy": "log"})["action"] == "log")
check("loopback 默认放行", S.check_network("curl http://127.0.0.1:5757/v1/models",
                                     {"network_policy": "deny_private"})["action"] == "allow")
check("loopback 可关闭放行", S.check_network("curl http://127.0.0.1:5757/v1/models",
                                      {"network_policy": "deny_private",
                                       "network_allow_loopback": False})["action"] == "deny")
check("白名单主机放行", S.check_network("curl http://192.168.2.39/x",
                                  {"network_policy": "deny_private",
                                   "network_allow_hosts": ["192.168.2.39"]})["action"] == "allow")
check("ask 策略", S.check_network("curl http://10.0.0.1/x",
                                {"network_policy": "ask"})["action"] == "ask")
check("off 策略不检查", S.check_network("curl http://10.0.0.1/x",
                                   {"network_policy": "off"})["action"] == "allow")
check("非法策略回落 log", S.check_network("curl http://10.0.0.1/x",
                                     {"network_policy": "wat"})["action"] == "log")
check("私网判定函数", S.private_host_reason("10.1.2.3") == "private"
      and S.private_host_reason("8.8.8.8") == ""
      and S.private_host_reason("localhost") == "loopback")

# ---------------------------------------------------------------- 环境变量
os.environ["DSONE_TEST_API_KEY"] = "should-be-dropped"
os.environ["DSONE_TEST_PLAIN"] = "keep-me"
env_f = S.build_child_env({"env_mode": "filtered"}) or {}
env_m = S.build_child_env({"env_mode": "minimal"}) or {}
env_i = S.build_child_env({"env_mode": "inherit"})
check("filtered 剔除密钥变量", "DSONE_TEST_API_KEY" not in env_f)
check("filtered 保留普通变量", env_f.get("DSONE_TEST_PLAIN") == "keep-me")
check("filtered 保留 PATH", "PATH" in env_f or "Path" in env_f)
check("minimal 只留白名单", "DSONE_TEST_PLAIN" not in env_m
      and ("PATH" in env_m or "Path" in env_m))
check("inherit 继承全量环境（含密钥变量与强制 UTF-8）",
      isinstance(env_i, dict)
      and env_i.get("DSONE_TEST_API_KEY") == "should-be-dropped"
      and env_i.get("DSONE_TEST_PLAIN") == "keep-me"
      and ("PATH" in env_i or "Path" in env_i)
      and env_i.get("PYTHONIOENCODING") == "utf-8")
check("env_allow 可强制保留", "DSONE_TEST_API_KEY" in (S.build_child_env(
      {"env_mode": "minimal", "env_allow": ["DSONE_TEST_API_KEY"]}) or {}))
check("env_deny 可额外剔除", "DSONE_TEST_PLAIN" not in (S.build_child_env(
      {"env_mode": "filtered", "env_deny": ["DSONE_TEST_PLAIN"]}) or {}))
os.environ.pop("DSONE_TEST_API_KEY", None)
os.environ.pop("DSONE_TEST_PLAIN", None)

# ---------------------------------------------------------------- Job Object
check("Job 常量齐全", S.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE == 0x2000
      and S.JOB_OBJECT_LIMIT_PROCESS_MEMORY == 0x100
      and S.JOB_OBJECT_LIMIT_JOB_MEMORY == 0x200)
check("SetInformationJobObject 已接线", "SetInformationJobObject" in
      (ROOT / "app" / "bash_sandbox.py").read_text(encoding="utf-8"))
check("进程子系统已抽出独立模块", (ROOT / "app" / "bash_process.py").exists()
      and "def _win_create_job" in (ROOT / "app" / "bash_process.py").read_text(encoding="utf-8"))
check("作业对象创建接受 cfg 保护标志", all(s in
      (ROOT / "app" / "bash_process.py").read_text(encoding="utf-8")
      for s in ("def _win_create_job", "win_apply_job_limits")))
if os.name == "nt":
    try:
        h = T._win_create_job({"job_kill_on_close": True,
                               "max_process_memory_mb": 64,
                               "max_job_memory_mb": 128})
        check("Windows 作业对象可创建并设标志", bool(h))
        if h:
            T._win_close_job(h)
    except Exception as exc:  # noqa: BLE001
        check("Windows 作业对象可创建并设标志", False, str(exc))
else:
    check("非 Windows 跳过作业对象实测", True)

# ---------------------------------------------------------------- 双端截断
text = "HEAD-" * 200 + "TAIL_ERROR_LINE"
out, cut = T._truncate(text, 100)
check("超长才截断", cut)
check("头部保留", out.startswith("HEAD-"))
check("尾部报错保留", "TAIL_ERROR_LINE" in out)
check("标记写明省略数", "中间省略" in out and "原长" in out)
check("短文本不截断", T._truncate("abc", 100) == ("abc", False))
check("head_ratio 生效", len(T._truncate(text, 100, 0.9)[0].split("HEAD-")) >
      len(T._truncate(text, 100, 0.3)[0].split("HEAD-")))

# ---------------------------------------------------------------- 实时输出
chunks = []
t0 = time.monotonic()
res = T.run_bash("echo first; sleep 1; echo second",
                 cfg={"timeout_seconds": 15, "live_interval_seconds": 0.3},
                 cwd=CWD, call_id="sandbox-live", req_id="sandbox",
                 on_live=lambda chunk, stream: chunks.append((stream, chunk.strip())))
check("实时输出命令成功", res["ok"], str(res.get("error")))
check("实时输出两条 tail", any("first" in c for _, c in chunks)
      and any("second" in c for _, c in chunks), str(chunks))
check("最终 stdout 完整", "first" in res["stdout"] and "second" in res["stdout"])
check("实时输出不进入 tool_result 结构", "live" not in res)
check("登记表已清理", "sandbox-live" not in T._active_bash)
check("耗时符合预期", time.monotonic() - t0 < 12)

# ---------------------------------------------------------------- kill 路径（job / 进程组）
kill_box = {}
kill_th = threading.Thread(
    target=lambda: kill_box.update(r=T.run_bash(
        "sleep 30", cfg={"timeout_seconds": 60}, cwd=CWD,
        call_id="sandbox-kill", req_id="sandbox")),
    daemon=True)
kill_th.start()
had_job = False
for _ in range(100):
    if "sandbox-kill" in T._active_bash:
        had_job = bool(T._active_bash["sandbox-kill"].get("job"))
        break
    time.sleep(0.05)
check("kill 用例进程已登记", "sandbox-kill" in T._active_bash)
check("Windows 走作业对象路径", had_job if os.name == "nt" else True)
check("kill_bash 找到目标", T.kill_bash("sandbox-kill"))
kill_th.join(12)
check("kill 后 run_bash 及时返回", not kill_th.is_alive())
check("kill 后结果标记 killed_by_user",
      bool((kill_box.get("r") or {}).get("killed_by_user")))
check("kill 后登记表清空", "sandbox-kill" not in T._active_bash)

# ---------------------------------------------------------------- 进程登记持久化
old_path = S.get_persist_path()
persist_file = os.path.join(tempfile.mkdtemp(prefix="dsone-persist-"), "active_bash.jsonl")
S.set_persist_path(persist_file)
S.record_start("c1", os.getpid(), "echo hi", CWD, "req1")
S.record_start("c2", 999999999, "sleep 100", CWD, "req1")
recs = S.scan_orphans()
check("登记持久化写入", len(recs) == 2, str(recs))
check("存活判定正确", {r["call_id"]: r["alive"] for r in recs}.get("c1") is True
      and {r["call_id"]: r["alive"] for r in recs}.get("c2") is False, str(recs))
S.record_end("c1")
check("登记可移除", [r["call_id"] for r in S.scan_orphans()] == ["c2"])
S.set_persist_path(old_path)

# --- 工作空间隔离（2026-12-30 会话隔离改造）：两个工作空间各写各的登记 ---
ws_a = os.path.normcase(os.path.abspath(tempfile.mkdtemp(prefix="dsone-ws-a-")))
ws_b = os.path.normcase(os.path.abspath(tempfile.mkdtemp(prefix="dsone-ws-b-")))
S.set_persist_path(os.path.join(ws_a, ".dsone", "active_bash.jsonl"), workspace=ws_a)
S.set_persist_path(os.path.join(ws_b, ".dsone", "active_bash.jsonl"), workspace=ws_b)
S.record_start("wa-1", os.getpid(), "echo a", CWD, "reqA", workspace=ws_a)
S.record_start("wb-1", os.getpid(), "echo b", CWD, "reqB", workspace=ws_b)
recs_a = S.scan_orphans(workspace=ws_a)
recs_b = S.scan_orphans(workspace=ws_b)
check("工作空间隔离：A 只见 A 的登记",
      [r["call_id"] for r in recs_a] == ["wa-1"], str(recs_a))
check("工作空间隔离：B 只见 B 的登记",
      [r["call_id"] for r in recs_b] == ["wb-1"], str(recs_b))
check("工作空间隔离：记录带 workspace 字段",
      recs_a[0].get("workspace") == ws_a and recs_b[0].get("workspace") == ws_b,
      str(recs_a) + str(recs_b))
S.record_end("wa-1", workspace=ws_a)
check("工作空间隔离：按 ws 移除不影响 B",
      [r["call_id"] for r in S.scan_orphans(workspace=ws_a)] == []
      and [r["call_id"] for r in S.scan_orphans(workspace=ws_b)] == ["wb-1"])

# ---------------------------------------------------------------- 配置 / 接线静态断言
schema = C._TOOL_FIELD_SCHEMA["bash"]
for field in ("output_head_ratio", "live_output", "live_interval_seconds",
              "job_kill_on_close", "max_process_memory_mb", "max_job_memory_mb",
              "network_policy", "network_allow_hosts", "env_mode", "diff_roots"):
    check("工具字段白名单含 " + field, field in schema)
check("float 类型校验可用", C._coerce_tool_field("float", "0.65", "x", (0.3, 0.9))[0] == 0.65)
check("float 越界被钳制", C._coerce_tool_field("float", "5", "x", (0.3, 0.9))[0] == 0.9)
check("permissions 段支持新字段", "readMode" in C._PERMISSION_FS_SCALARS
      and "mode" in C._PERMISSION_OPAQUE_FIELDS
      and "readRoots" in C._PERMISSION_FS_FIELDS)
check("默认配置含新字段", all(k in C.TOOLS_CONFIG["bash"] for k in
                        ("live_output", "network_policy", "env_mode", "diff_roots")))
tools_py = tools_code()
server_py = server_code()
agent_py = (ROOT / "app" / "agent_loop.py").read_text(encoding="utf-8")
app_js = _read_app_js()
css = (ROOT / "static" / "styles.css").read_text(encoding="utf-8")
readme = docs_code()
check("超时/停止走 job 感知 kill", tools_py.count("_kill_active_bash(call_id, proc)") >= 2
      and "def _kill_active_bash" in
      (ROOT / "app" / "bash_process.py").read_text(encoding="utf-8"))
check("Popen 传过滤后的 env", "env=sandbox.build_child_env(cfg)" in tools_py)
check("Popen 用临时文件承接输出", "stdout=out_fh" in tools_py and "stderr=err_fh" in tools_py)
check("check_command_safety 接硬拒绝", "sandbox.hard_deny_reason" in tools_py)
check("check_command_safety 接网络预检", "sandbox.check_network" in tools_py)
check("审计日志旁路不回喂模型", "audit_event" in tools_py
      and "audit_event" in (ROOT / "app" / "permissions.py").read_text(encoding="utf-8"))
check("服务端提供孤儿进程 API", "/api/bash/orphans" in server_py
      and "set_persist_path" in server_py)
check("服务端不再覆写 allowed_roots", 'bash_cfg["allowed_roots"] =' not in server_py)
check("agent_loop 传 on_live", "on_live=_live" in agent_py and '"live": chunk' in agent_py)
check("前端渲染实时 tail", "tool-live" in app_js and "obj.live" in app_js)
check("前端有网络/环境策略下拉", "network_policy:" in app_js and "env_mode:" in app_js)
check("前端权限面板有 readMode / opaque", "readModeSel" in app_js and "opaqueSel" in app_js)
check("样式表有 .tool-live", ".tool-live" in css)
check("README 记录边界加固", "opaqueCommands.mode" in readme and "diff_roots" in readme
      and "/api/bash/orphans" in readme)
check("README 明确仅纵深防御", "仅纵深防御" in readme)

print(f"\nbash 沙盒自测：PASS {PASS} / FAIL {FAIL}")
sys.exit(1 if FAIL else 0)
