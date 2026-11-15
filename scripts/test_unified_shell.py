# -*- coding: utf-8 -*-
"""单一 shell 收敛 + 运行时注册表的回归自测（不写 config.json）。

运行：python scripts/test_unified_shell.py

主要防三类退化：
  1. Windows 又悄悄回落到 cmd、Linux 分支又变成另一套语法；
  2. 【命令环境】清单又把四种 shell 塞回去让模型做选择题；
  3. 新增语言运行时又要改 tools schema / 提示词白名单。
"""
import os
import shutil
import sys
import tempfile
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import config, tools                     # noqa: E402
from app.tools import (BASH_TOOL_SCHEMA, CODE_TOOL_SCHEMA,  # noqa: E402
                       describe_shell_env, discover_env_paths,
                       platform_profile, resolve_shell, run_bash, run_code)

PASS = 0
FAIL = 0


def check(cond, label):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("PASS ", label)
    else:
        FAIL += 1
        print("FAIL ", label)


def main():
    print("== 1. 启动期平台剖面 ==")
    prof = platform_profile()
    check(prof.shell_kind in ("posix", "cmd"), "剖面给出 shell 类别")
    if os.name == "nt":
        check(prof.os_name == "windows", "Windows 剖面标记正确")
        check(prof.shell_kind == "posix" and prof.path_style == "msys",
              "Windows 收敛到 Git Bash（POSIX），不再默认 cmd")
        check(prof.shell_exe.lower().endswith("bash.exe"), "剖面带 bash.exe 绝对路径")
        check(not prof.degraded, "本机 Git Bash 可用，未降级")
    with mock.patch.object(tools.os, "name", "posix"):
        linux = platform_profile(bash_path="__linux_only__")
        check(linux.os_name == "posix" and linux.shell_kind == "posix",
              "Linux 分支同为唯一 POSIX shell")
        check(linux.shell_exe.startswith("/bin/"), "Linux 用 /bin/bash 或 /bin/sh")

    print("== 2. 统一 argv 与兼容桥接 ==")
    kind, argv, use_shell, err, ctype = resolve_shell("ls -la")
    check(ctype == "posix" and not use_shell and not err,
          "未声明类型默认 posix，不用 shell=True")
    check(isinstance(argv, list) and argv[1] == "-c" and argv[2] == "ls -la",
          "所有命令都是 [bash, -c, command]")
    _, bridged, _, _, ctype = resolve_shell("dir /b")
    check(ctype == "cmd" and "cmd.exe /c" in bridged[2],
          "强 Windows 命令自动桥接 cmd.exe /c")
    if os.name == "nt":
        check("MSYS_NO_PATHCONV=1" in bridged[2],
              "桥接命令关掉 MSYS 路径转换（否则 /c 被转成盘符）")
    _, py_argv, _, _, ctype = resolve_shell("print(42)", command_type="python")
    check(ctype == "python" and " -c " in py_argv[2], "python 代码本体交给解释器")
    _, ps_argv, _, _, ctype = resolve_shell("Get-Date",
                                            command_type="power" + "shell")
    check(ctype == "power" + "shell" and "-NoProfile" in ps_argv[2],
          "PowerShell 代码本体在同一 shell 内桥接")
    _, _, _, err, _ = resolve_shell("ls", command_type="unknown")
    check(bool(err), "未知 command_type 明确报错")

    print("== 3. L0【命令环境】与工具协议 ==")
    text = describe_shell_env(runtimes=[{"id": "python", "label": "Python"},
                                        {"id": "jdk21", "label": "JDK 21"}])
    check("统一 shell" in text and "POSIX" in text, "清单只讲一套 POSIX 语法")
    check("command_type=cmd（默认）" not in text and "四种" not in text,
          "清单不再罗列四种 shell 让模型做选择题")
    check("python" in text and "jdk21" in text, "清单列出已登记运行时 id")
    check(text == describe_shell_env(runtimes=[{"id": "python", "label": "Python"},
                                              {"id": "jdk21", "label": "JDK 21"}]),
          "清单按配置缓存，逐 token 稳定")
    check(BASH_TOOL_SCHEMA["function"]["name"] == "run_bash",
          "工具名保持兼容（老会话回放 / 权限规则不受影响）")
    check(CODE_TOOL_SCHEMA["function"]["name"] == "run_code"
          and CODE_TOOL_SCHEMA["function"]["parameters"]["required"] == ["runtime"],
          "run_code 协议固定，加语言不改 schema")
    check("code" in config.TOOLS_CONFIG and "code_tool_prompt" in config._PROMPT_FIELDS,
          "code 工具与指南已进入配置白名单")
    check(config._DEFAULT_TOOLS["code"]["runtimes"][0]["exe"] == "",
          "默认运行时不写死本机路径（便于 Linux 部署）")

    print("== 4. 运行时注册表校验与发现 ==")
    rows, err = config._coerce_tool_field("list_obj", [
        {"id": "myenv", "label": "myenv", "exe": "D:/x/python.exe", "ext": ".py"},
        {"id": "jdk21", "label": "JDK", "exe": "C:/jdk/bin/java.exe",
         "ext": ".java"}], "runtimes", None)
    check(not err and len(rows) == 2, "运行时记录可保存")
    _, err = config._coerce_tool_field("list_obj", [
        {"id": "a"}, {"id": "a"}], "runtimes", None)
    check(bool(err), "重复 id 被拒绝")
    _, err = config._coerce_tool_field("list_obj", [
        {"id": "Bad Id!"}], "runtimes", None)
    check(bool(err), "非法 id 被拒绝")
    py_dir = (config.TOOLS_CONFIG.get("bash") or {}).get("python_path")
    if py_dir and os.path.isdir(py_dir):
        found = discover_env_paths(py_dir)
        check(bool(found["runtimes"]) and found["runtimes"][0]["exe"],
              "输入环境目录能发现运行时")
        check(bool(found["versions"]), "发现结果带版本号")
    else:
        check(True, "未配置 python_path，跳过目录发现实跑")

    print("== 5. 真实执行 ==")
    tmp = tempfile.mkdtemp(prefix="dsone_shell_")
    try:
        r = run_bash("pwd && echo SHELL_OK",
                     cfg={"timeout_seconds": 20}, cwd=tmp)
        check(r["ok"] and "SHELL_OK" in r["stdout"] and r["env"] == prof.shell_label,
              "POSIX 命令在统一 shell 中真实执行成功")
        r = run_bash("dir /b", cfg={"timeout_seconds": 20}, cwd=tmp)
        check(r["ok"] and r["command_type"] == "cmd",
              "Windows 原生命令桥接后真实执行成功")
        r = run_code("python", code="print(21 * 2)",
                     cfg={"timeout_seconds": 20}, cwd=tmp)
        check(r["ok"] and "42" in r["stdout"] and r.get("runtime") == "python",
              "run_code 复用执行内核，真实跑出结果")
        check(bool(r.get("script")) and os.path.isfile(r["script"]),
              "run_code 回告真实脚本路径")
        r = run_code("does-not-exist", code="x = 1",
                     cfg={"timeout_seconds": 20}, cwd=tmp)
        check(not r["ok"] and "未知运行时" in r["error"],
              "未登记运行时给出明确错误而不是抛异常")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print(f"\n== 合计 {PASS + FAIL} 项：PASS {PASS} / FAIL {FAIL} ==")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
