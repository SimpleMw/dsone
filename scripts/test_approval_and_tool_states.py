"""
审批原因分类 / 「永久允许」分类持久化 / 本会话工具开关 回归自测。

    D:/soft/miniconda/envs/myenv/python.exe scripts/test_approval_and_tool_states.py

针对 2026-11-15 报的两个问题：
  1. 弹窗写「含不透明命令 javac、java」，点「永久允许该目录」后下次还弹：
     旧 _persist_always 只认 violations.kind=outside，纯 opaque 审批什么也没存；
     且 perm_cfg / bash_cfg 是本轮快照，光写盘同轮后续命令仍会重复弹。
  2. 设置里「本会话启用」不起作用：前端根本没把逐工具状态传给服务端，
     服务端只按 config.json 的 tools.*.enabled 挂载。

纯本地断言：不连模型、不启服务、不写真实 config.json。
"""
from __future__ import annotations
from server_sources import server_code, server_ast, tools_code  # noqa: E402

import os
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# --- app.js split helper: concatenate all split files for string-presence checks ---
_APP_JS_SPLIT_FILES = ['app-core.js', 'app-mcp.js', 'app-chat.js', 'app-tools.js', 'app-workspace.js', 'app-tasks.js', 'app-voice.js']
def _read_app_js():
    """Read all app-*.js split files and return concatenated content."""
    from pathlib import Path as _P
    _root = _P(ROOT) if not isinstance(ROOT, _P) else ROOT
    parts = []
    for _f in _APP_JS_SPLIT_FILES:
        _p = _root / "static" / _f
        if _p.exists():
            parts.append(_p.read_text(encoding="utf-8"))
    return "\n".join(parts)

sys.path.insert(0, str(ROOT))

from app import permissions as P  # noqa: E402
from app import bash_sandbox as S  # noqa: E402
from app import tools as T  # noqa: E402
from app import agent_loop as A  # noqa: E402

PASS = 0
FAIL = 0


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        print(f"  FAIL {name} {extra}")


def read(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8")


# 全正斜杠：Windows 下 shlex(posix=True) 会把反斜杠当转义符，导致假阴性。
TMP = tempfile.gettempdir().replace("\\", "/")
WS = TMP + "/dsone_approval_ws"
CWD = WS + "/.dsone/sessions/s1"
OUTSIDE = TMP + "/dsone_approval_outside"

print("=== 1. ask_reasons 分类（纯 evaluate） ===")


def ev(cmd, perm=None, cfg=None):
    return P.evaluate(cmd, cwd=CWD, workspace_root=WS,
                      permissions=perm or {}, bash_cfg=cfg or {})


opq_ask = {"opaqueCommands": {"mode": "ask", "exempt": [], "extra": [], "audit": False}}
d_java = ev("javac Main.java && java Main", opq_ask)
check("javac/java 判为 ask", d_java.action == "ask", d_java.action)
check("原因标为 opaque", "opaque" in d_java.ask_reasons, d_java.ask_reasons)
check("纯 opaque 审批没有 outside 违规", not any(
    v["kind"] == "outside" for v in d_java.violations), d_java.violations)
check("Decision.as_dict 带 ask_reasons",
      d_java.as_dict().get("ask_reasons") == d_java.ask_reasons)
check("Decision.as_dict 带 network_hosts",
      "network_hosts" in d_java.as_dict())

d_out = ev(f"echo hi > {OUTSIDE}/x.txt", {})
check("越界写判为 ask", d_out.action == "ask", d_out.action)
check("原因标为 outside", "outside" in d_out.ask_reasons, d_out.ask_reasons)

read_ask = {"filesystem": {"readMode": "ask", "readRoots": []}}
d_read = ev(f"cat {OUTSIDE}/ref.txt", read_ask)
check("越界读在 ask 模式下判为 ask", d_read.action == "ask", d_read.action)
check("原因标为 read_outside", "read_outside" in d_read.ask_reasons,
      d_read.ask_reasons)

# javac 本身不在字面写命令表里（路径提取对它无效，正是不透明分类的意义），
# 所以要用同一条命令里的重定向再制造一个真实的越界写目标。
d_multi = ev(f"javac Main.java && echo done > {OUTSIDE}/log.txt", opq_ask)
check("多原因同时记录 outside+opaque",
      "outside" in d_multi.ask_reasons and "opaque" in d_multi.ask_reasons,
      d_multi.ask_reasons)

d_manual = ev("echo hi > local.txt", {"defaultMode": "manual"})
check("manual 模式原因标为 manual", "manual" in d_manual.ask_reasons,
      d_manual.ask_reasons)

print("=== 2. 分类持久化对象能让同轮快照立即生效 ===")

# 2.1 opaque → exempt：mutate 同一个 perm_cfg（模拟 _persist_always 的本轮更新）
perm_snapshot = P.normalize_permissions(opq_ask, {})
check("豁免前仍 ask", P.evaluate("javac Main.java", cwd=CWD, workspace_root=WS,
                                 permissions=perm_snapshot).action == "ask")
cur_opq = dict(perm_snapshot.get("opaqueCommands") or {})
cur_opq["exempt"] = ["javac", "java"]
perm_snapshot["opaqueCommands"] = cur_opq
check("exempt 写入后同轮快照不再 ask（javac）",
      P.evaluate("javac Main.java", cwd=CWD, workspace_root=WS,
                 permissions=perm_snapshot).action == "allow")
check("exempt 写入后同轮快照不再 ask（java）",
      P.evaluate("java Main", cwd=CWD, workspace_root=WS,
                 permissions=perm_snapshot).action == "allow")
check("exempt 不影响其它不透明命令",
      P.evaluate("npm install", cwd=CWD, workspace_root=WS,
                 permissions=perm_snapshot).action == "ask")

# 2.2 outside → additionalDirectories
perm_ws = P.normalize_permissions({}, {})
check("加目录前越界写 ask", P.evaluate(
    f"echo hi > {OUTSIDE}/x.txt", cwd=CWD, workspace_root=WS,
    permissions=perm_ws).action == "ask")
perm_ws["additionalDirectories"] = P.dedupe_roots(
    list(perm_ws.get("additionalDirectories") or []) + [OUTSIDE])
check("加目录后同轮快照不再 ask", P.evaluate(
    f"echo hi > {OUTSIDE}/x.txt", cwd=CWD, workspace_root=WS,
    permissions=perm_ws).action == "allow")

# 2.3 network → network_allow_hosts
net_cfg = {"network_policy": "ask", "network_allow_loopback": False,
           "network_allow_hosts": []}
net_before = S.check_network("curl http://192.168.2.39/api", net_cfg)
check("私网目标触发 ask", net_before["action"] == "ask", net_before)
check("网络违规给出 host", any(v["host"] == "192.168.2.39"
                               for v in net_before["violations"]),
      net_before["violations"])
net_cfg["network_allow_hosts"] = ["192.168.2.39"]
check("白名单后同轮快照放行",
      S.check_network("curl http://192.168.2.39/api", net_cfg)["action"] == "allow")

# 2.4 read_outside → readRoots
perm_read = P.normalize_permissions(read_ask, {})
check("加 readRoots 前越界读 ask", P.evaluate(
    f"cat {OUTSIDE}/ref.txt", cwd=CWD, workspace_root=WS,
    permissions=perm_read).action == "ask")
cur_fs = dict(perm_read.get("filesystem") or {})
cur_fs["readRoots"] = [OUTSIDE]
perm_read["filesystem"] = cur_fs
check("加 readRoots 后同轮快照放行", P.evaluate(
    f"cat {OUTSIDE}/ref.txt", cwd=CWD, workspace_root=WS,
    permissions=perm_read).action == "allow")

print("=== 3. 审批 payload 与网络审批分类 ===")

captured = {}


def fake_cb(payload):
    captured.update(payload)
    return {"action": "allow"}


cfg_ask = {"_permissions": opq_ask, "_workspace_root": WS,
           "_approval_cb": fake_cb, "network_policy": "off"}
ok, why = T.check_command_safety("javac Main.java", cfg=cfg_ask, cwd=CWD)
check("opaque 审批走通", ok, why)
check("payload 带 ask_reasons=opaque",
      captured.get("ask_reasons") == ["opaque"], captured.get("ask_reasons"))
check("payload 带 opaque_hits", "javac" in (captured.get("opaque_hits") or []),
      captured.get("opaque_hits"))

captured.clear()
net_cfg_ask = {"_permissions": {}, "_workspace_root": WS,
               "_approval_cb": fake_cb, "network_policy": "ask",
               "network_allow_loopback": False, "network_allow_hosts": []}
ok2, why2 = T.check_command_safety("curl http://192.168.2.39/api",
                                   cfg=net_cfg_ask, cwd=CWD)
check("网络审批走通", ok2, why2)
check("网络审批原因=network",
      captured.get("ask_reasons") == ["network"], captured.get("ask_reasons"))
check("网络审批带 network_hosts",
      "192.168.2.39" in (captured.get("network_hosts") or []),
      captured.get("network_hosts"))

print("=== 4. ApprovalBroker：回调返回值回显 + 在唤醒前执行 ===")

events = []
order = []
flag = {"done": False}


def sse(obj):
    events.append(obj)


def on_always(payload):
    order.append("persist")
    flag["done"] = True
    return "已永久允许命令 javac、java"


broker = P.ApprovalBroker()
box = {}


def run_request():
    box["res"] = broker.request(
        {"call_id": "c1", "reason": "含不透明命令 javac", "ask_reasons": ["opaque"],
         "opaque_hits": ["javac"]},
        sse=sse, timeout=5, on_allow_always=on_always)


th = threading.Thread(target=run_request)
th.start()
# 等 approval_required 推出后再 resolve
for _ in range(100):
    if any(e.get("type") == "approval_required" for e in events):
        break
    import time
    time.sleep(0.01)
token = next((e["token"] for e in events if e.get("type") == "approval_required"), "")
check("broker 推 approval_required", bool(token))
ok3, msg3 = broker.resolve(token, "allow_always")
th.join(timeout=3)
check("resolve 成功", ok3)
check("回调在唤醒前完成", flag["done"] and order == ["persist"], order)
check("回调返回值出现在 message 里", "已永久允许命令" in msg3, msg3)
resolved = [e for e in events if e.get("type") == "approval_resolved"]
check("approval_resolved 带 remembered",
      bool(resolved) and resolved[0].get("remembered") == "已永久允许命令 javac、java",
      resolved)
check("放行结果 action=allow", (box.get("res") or {}).get("action") == "allow",
      box.get("res"))
check("放行结果带 remembered",
      (box.get("res") or {}).get("remembered") == "已永久允许命令 javac、java")

print("=== 5. 执行侧：未启用工具在分发前被拦 ===")
check("_disabled_tool_result 对未启用返回拒绝",
      (A._disabled_tool_result("run_bash", {"_tool_enabled": {"bash": False}}) or {}).get("ok") is False)
check("_disabled_tool_result 对已启用返回 None",
      A._disabled_tool_result("run_bash", {"_tool_enabled": {"bash": True}}) is None)
check("旧调用方无映射时不拦",
      A._disabled_tool_result("run_bash", {}) is None)
check("未知工具名（MCP / 元工具）不拦",
      A._disabled_tool_result("mcp__srv__tool", {"_tool_enabled": {"bash": False}}) is None)
check("拒绝结果给出可操作提示",
      "未启用" in str((A._disabled_tool_result(
          "webfetch", {"_tool_enabled": {"webfetch": False}}) or {}).get("error")))

print("=== 6. 接线静态断言 ===")

server_py = server_code()
for name, needle in [
    ("服务端读取 tool_states", "payload.get(\"tool_states\")"),
    ("服务端定义 _session_on", "def _session_on"),
    ("服务端计算 effective_tools", "effective_tools = {"),
    ("schema 按 effective_tools 过滤", "if effective_tools[name]"),
    ("提示词按 effective_tools 过滤", "if n in guide_keys and effective_tools[n]"),
    ("执行侧注入 _tool_enabled", "bash_cfg[\"_tool_enabled\"]"),
    ("诊断 tools_active", "public_ctx[\"tools_active\"]"),
    ("分类持久化取 ask_reasons", "p.get(\"ask_reasons\")"),
    ("opaque 写 exempt", "{\"opaqueCommands\": {\"exempt\": exempt}}"),
    ("network 写白名单", "{\"bash\": {\"network_allow_hosts\": cur_hosts}}"),
    ("read_outside 写 readRoots", "{\"filesystem\": {\"readRoots\": rroots}}"),
    ("outside 写工作空间设置", "save_workspace_settings("),
    ("本轮快照 mutate perm_cfg", "perm_cfg[\"opaqueCommands\"] = cur_opq"),
    ("本轮快照 mutate bash_cfg", "bash_cfg[\"network_allow_hosts\"] = cur_hosts"),
]:
    check(name, needle in server_py, needle)

perm_py = read("app/permissions.py")
for name, needle in [
    ("Decision 有 ask_reasons", "ask_reasons: list[str]"),
    ("Decision 有 network_hosts", "network_hosts: list[str]"),
    ("evaluate 填 outside", "dec.ask_reasons.append(\"outside\")"),
    ("evaluate 填 opaque", "dec.ask_reasons.append(\"opaque\")"),
    ("evaluate 填 read_outside", "dec.ask_reasons.append(\"read_outside\")"),
    ("resolve 收集 remembered", "remembered = str(rec[\"on_allow_always\"]"),
    ("resolve 回显 remembered", "\"remembered\": remembered"),
]:
    check(name, needle in perm_py, needle)

tools_py = tools_code()
check("payload 带 ask_reasons", "\"ask_reasons\": dec.ask_reasons" in tools_py)
check("payload 带 network_hosts", "\"network_hosts\": dec.network_hosts" in tools_py)
check("网络审批标 network", "ask_reasons=[\"network\"]" in tools_py)

loop_py = read("app/agent_loop.py")
# 拆分后 _disabled_tool_result 定义在 agent_tools_exec，调用点仍在 agent_loop
exec_py = read("app/agent_tools_exec.py")
check("定义 _disabled_tool_result", "def _disabled_tool_result" in exec_py)
check("父循环拦未启用工具", loop_py.count("or _disabled_tool_result(") >= 1)
check("run_tasks 分支也拦", loop_py.count("or _disabled_tool_result(") >= 2)

app_js = _read_app_js()
for name, needle in [
    ("前端原因元数据", "const APPROVAL_REASONS"),
    ("前端按原因取明细", "function approvalDetail"),
    ("前端读 ask_reasons", "obj.ask_reasons"),
    ("前端动态标题", "primary.title"),
    ("前端动态永久按钮", "const alwaysLabel"),
    ("无可记住对象时隐藏按钮", "if (alwaysLabel) actions.push"),
    ("前端回显 remembered", "obj.remembered"),
    ("getUseTools 只统计 drivesAgent", "TOOL_META[k].drivesAgent"),
    ("getToolStates 逐工具收集", "function getToolStates"),
    ("payload 带 tool_states", "tool_states: getToolStates()"),
    ("徽标显示生效三态", "function toolChipText"),
    ("徽标含生效中文案", "本会话：开 · 生效中"),
]:
    check(name, needle in app_js, needle)
check("前端不再写死「永久允许该目录」按钮",
      '["allow_always", "永久允许该目录"]' not in app_js)
check("getUseTools 不再遍历所有 agentToolStates",
      "Object.keys(agentToolStates).some" not in app_js)

styles = read("static/styles.css")
check("记住成功样式", ".approval-box.approval-remembered" in styles)
check("徽标长文案不撑破头部", "text-overflow: ellipsis" in styles)

print("=== 7. 真实落盘：分类持久化写进配置并热重载（不改项目 config.json） ===")

import json  # noqa: E402
import shutil  # noqa: E402
from copy import deepcopy  # noqa: E402
from app import config as C  # noqa: E402

real_path = C.CONFIG_JSON_PATH
real_user_path = C.USER_CONFIG_JSON_PATH
perm_before = deepcopy(C.PERMISSIONS_CONFIG)
tools_before = deepcopy(C.TOOLS_CONFIG)
tmp_cfg = TMP + "/dsone_approval_config.json"
shutil.copyfile(real_path, tmp_cfg)
C.CONFIG_JSON_PATH = tmp_cfg
# save_* 恒写用户级路径：也指向这份临时副本，避免污染 ~/.dsone/config.json
C.USER_CONFIG_JSON_PATH = tmp_cfg
try:
    ok_p, err_p = C.save_permissions_config(
        {"opaqueCommands": {"exempt": ["javac", "java"]}})
    check("opaque 豁免保存成功", ok_p, err_p)
    now_perm = C.get_permissions_config()
    check("落盘后 exempt 含 javac/java",
          "javac" in now_perm["opaqueCommands"]["exempt"]
          and "java" in now_perm["opaqueCommands"]["exempt"],
          now_perm["opaqueCommands"])
    check("落盘未丢失 opaqueCommands.mode",
          now_perm["opaqueCommands"].get("mode") ==
          perm_before.get("opaqueCommands", {}).get("mode"),
          now_perm["opaqueCommands"])
    check("豁免后同命令不再 ask", P.evaluate(
        "javac Main.java", cwd=CWD, workspace_root=WS,
        permissions=now_perm).action == "allow")

    ok_t, err_t = C.save_tools_config(
        {"bash": {"network_allow_hosts": ["192.168.2.39"]}})
    check("网络白名单保存成功", ok_t, err_t)
    now_tools = C.get_tools_config()
    check("落盘后 network_allow_hosts 含目标",
          "192.168.2.39" in (now_tools.get("bash", {}).get("network_allow_hosts") or []),
          now_tools.get("bash", {}).get("network_allow_hosts"))

    ok_r, err_r = C.save_permissions_config(
        {"filesystem": {"readRoots": [OUTSIDE]}})
    check("readRoots 保存成功", ok_r, err_r)
    check("落盘后 exempt 未被后一次保存冲掉",
          "javac" in C.get_permissions_config()["opaqueCommands"]["exempt"])
    check("落盘后 readRoots 生效", P.evaluate(
        f"cat {OUTSIDE}/ref.txt", cwd=CWD, workspace_root=WS,
        permissions=C.get_permissions_config()).action == "allow")
finally:
    C.CONFIG_JSON_PATH = real_path
    C.USER_CONFIG_JSON_PATH = real_user_path
    C.reload_config()          # 从真实 config.json 恢复全局状态
    try:
        os.remove(tmp_cfg)
    except OSError:
        pass
check("恢复后全局权限配置未变",
      C.PERMISSIONS_CONFIG.get("opaqueCommands") ==
      perm_before.get("opaqueCommands"))
check("恢复后全局工具配置未变",
      C.TOOLS_CONFIG.get("bash") == tools_before.get("bash"))

print(f"\n审批原因分类 / 本会话工具开关自测：PASS {PASS} / FAIL {FAIL}")
sys.exit(1 if FAIL else 0)
