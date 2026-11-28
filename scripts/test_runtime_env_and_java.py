# -*- coding: utf-8 -*-
"""运行时清单 / Java 单文件执行 / 复合命令提示 的回归自测。

背景（会话 2026-11-15_22-24-47 实测）：
1) 模型问「当前 agent 有哪些 java 环境」时绕开 L0 清单，连跑 3 条 ls/where/java -version；
2) run_code 在 JDK 8 下报「找不到或无法加载主类 C:.Users...」，因为 JDK 8 没有
   source-file mode，且 javac 要求 public 类名与文件名一致；
3) `;` 串起来的命令末段 grep 无匹配 → 整体 exit 1，被误当成整条失败。
"""
from __future__ import annotations

from server_sources import server_code, server_ast, tools_code, docs_code  # noqa: E402

import io
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import tools as T  # noqa: E402

PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        print("FAIL:", name, detail)


def read_config() -> dict:
    with io.open(str(ROOT / "config.json"), encoding="utf-8") as f:
        return json.load(f)


CFG = read_config()
T.TOOLS_CONFIG.update(CFG.get("tools") or {})
RUNTIMES = (T.TOOLS_CONFIG.get("code") or {}).get("runtimes") or []
BASH_CFG = dict((T.TOOLS_CONFIG.get("bash") or {}))
TMP = tempfile.mkdtemp(prefix="dsone_rt_")
BASH_CFG["_workspace_root"] = TMP

print("=== 1. L0 环境段：只给数据位置，不预制答法 ===")
# 用户要求：别为「有没有 / 有哪些 / 什么版本」这类问法写定制化话术，
# 只告诉模型 java / python / node 的登记数据在哪，需要时自己去取。
CONFIG_PATH = str(ROOT / "config.json").replace("\\", "/")
env = T.describe_shell_env(runtimes=RUNTIMES, config_path=CONFIG_PATH)
check("清单含【命令环境】", "【命令环境】" in env)
check("给出 tools.code.runtimes 段名", "tools.code.runtimes" in env)
check("给出配置文件路径", CONFIG_PATH in env, CONFIG_PATH)
check("说明可用 run_bash 读取取用", "用 run_bash 读" in env)
check("id 列表标为「本机可用环境」登记，而非参数枚举",
      "本机可用环境就登记在" in env and f"共 {len(RUNTIMES)} 条" in env)
check("明确 PATH 里的解释器不算环境清单", "不作为本机环境清单" in env)
ids = [str(r.get("id") or "") for r in RUNTIMES]
check("全部 runtime id 都在清单里", all(i in env for i in ids),
      str([i for i in ids if i not in env]))
check("不再逐条展开 exe 路径", "｜" not in env)
check("不再列出探测到的版本",
      "版本未探测到" not in env and "openjdk version" not in env)
check("不含「遇到什么问法怎么答」的定制话术",
      all(s not in env for s in ("直接按上面清单作答", "任何环境类问题",
                                 "禁止执行 java -version", "一律**直接")))
check("两次生成逐字符一致（L0 冻结）",
      env == T.describe_shell_env(runtimes=RUNTIMES, config_path=CONFIG_PATH))

# L0 不再启动期逐个探测解释器版本：外部进程输出不该进冻结文本。
calls = {"n": 0}
orig_probe = T._probe_version


def counting_probe(exe: str) -> str:
    calls["n"] += 1
    return orig_probe(exe)


T._probe_version = counting_probe
T._SHELL_ENV_CACHE.clear()
env_fresh = T.describe_shell_env(runtimes=RUNTIMES, config_path=CONFIG_PATH)
T._probe_version = orig_probe
check("生成 L0 不探测任何解释器版本", calls["n"] == 0, str(calls["n"]))
check("清空缓存后文本仍逐字符一致", env_fresh == env)
check("config_path 变化会重新生成（进缓存 key）",
      T.describe_shell_env(runtimes=RUNTIMES, config_path="X:/other/config.json")
      != env)

print("=== 2. Java 源码解析 ===")
cls, pkg = T._java_main_class(
    "package demo.sub;\n// class Fake\n/* class Nope */\n"
    'String s = "class InString";\npublic class Hello { }\n')
check("解析 public class 名", cls == "Hello", cls)
check("解析 package", pkg == "demo.sub", pkg)
cls2, pkg2 = T._java_main_class("class Main { public static void main(String[] a){} }")
check("无 public 时取第一个 class", cls2 == "Main", cls2)
check("无 package 时为空", pkg2 == "")
cls3, _ = T._java_main_class('System.out.println("class X");')
check("字符串/注释里的伪 class 不误判", cls3 == "", cls3)

print("=== 3. 命令构造 ===")
rec8, err8 = T.resolve_runtime("jdk1-8-java", RUNTIMES)
check("JDK8 运行时解析成功", bool(rec8) and not err8, err8)
if rec8:
    cmd, display = T._build_java_command(
        exe=rec8["exe"], script="dummy.java",
        source="package demo;\npublic class Hello { public static void main(String[] a){} }\n",
        extra=" A B", prof=T.platform_profile(BASH_CFG.get("bash_path")),
        cwd=TMP, call_id="static_cmd")
    check("构造出 javac + java 两段命令", "javac" in cmd and "-cp ." in cmd, cmd)
    check("带 UTF-8 编码参数", "-encoding UTF-8" in cmd and "-Dfile.encoding=UTF-8" in cmd)
    check("带全限定类名", "demo.Hello" in cmd, cmd)
    check("透传 args", cmd.rstrip().endswith("demo.Hello A B"), cmd)
    check("脚本名与 public class 一致", os.path.basename(display) == "Hello.java", display)
    check("脚本在独立子目录（并行不冲突）", "java_" in display, display)
    cmd_empty, _ = T._build_java_command(
        exe=rec8["exe"], script="dummy.java", source="System.out.println(1);",
        extra="", prof=T.platform_profile(BASH_CFG.get("bash_path")),
        cwd=TMP, call_id="static_no_class")
    check("解析不到类名时回落旧模式", cmd_empty == "")

orig_which = T.shutil.which
T.shutil.which = lambda _name: ""
fake_exe = os.path.join(TMP, "no_javac", "java.exe")
cmd_nojavac, _ = T._build_java_command(
    exe=fake_exe, script="dummy.java", source="public class Hello {}",
    extra="", prof=T.platform_profile(BASH_CFG.get("bash_path")),
    cwd=TMP, call_id="static_nojavac")
T.shutil.which = orig_which
check("找不到 javac 时回落旧模式", cmd_nojavac == "")

print("=== 4. 真实执行（JDK 8 / 11 / 21 / Python） ===")
HELLO = ('public class Hello {\n'
         '    public static void main(String[] args) {\n'
         '        System.out.println("你好呀");\n'
         '    }\n}\n')


def run(rid: str, cid: str, **kw):
    return T.run_code(rid, cfg=BASH_CFG, cwd=TMP, call_id=cid, **kw)


java_ids = [i for i in ids if "java" in i]
for i, rid in enumerate(java_ids):
    rec, err = T.resolve_runtime(rid, RUNTIMES)
    if not rec or not os.path.isfile(str(rec.get("exe") or "")):
        print("SKIP 运行时不可用:", rid)
        continue
    r = run(rid, "rt_" + str(i), code=HELLO)
    check(f"{rid} 中文输出成功", r.get("ok") is True
          and "你好呀" in (r.get("stdout") or ""),
          json.dumps({k: r.get(k) for k in ("ok", "exit_code", "stdout", "stderr", "error")},
                     ensure_ascii=False)[:300])
    check(f"{rid} 回告的 script 是 <类名>.java",
          os.path.basename(str(r.get("script") or "")) == "Hello.java",
          str(r.get("script")))

if any("jdk1-8" in i for i in ids):
    pkg_code = ("package demo;\npublic class Hello {\n"
                " public static void main(String[] a){ System.out.println(\"pkg:\"+a[0]); }\n}\n")
    r = run("jdk1-8-java", "rt_pkg8", code=pkg_code, args="ARG1")
    check("JDK8 支持 package + args", r.get("ok") is True
          and "pkg:ARG1" in (r.get("stdout") or ""), str(r.get("stderr"))[:200])
    fpath = os.path.join(TMP, "FromFile.java")
    with io.open(fpath, "w", encoding="utf-8") as f:
        f.write("public class FromFile { public static void main(String[] a)"
                "{System.out.println(\"from-file\");} }")
    r = run("jdk1-8-java", "rt_file8", file="FromFile.java")
    check("JDK8 支持 file 参数", r.get("ok") is True
          and "from-file" in (r.get("stdout") or ""), str(r.get("stderr"))[:200])

r_py = run("myenv-python", "rt_py", code="print(1+1)\n")
check("Python 运行时不受 Java 分支影响", r_py.get("ok") is True
      and "2" in (r_py.get("stdout") or ""), str(r_py.get("stderr"))[:200])

print("=== 5. 复合命令 exit 1 的提示 ===")
r_cmp = T.run_bash("echo before; echo zzz | grep -i no_such_pattern",
                   cfg=BASH_CFG, cwd=TMP, call_id="rt_compound")
check("复合命令仍如实报 ok=False", r_cmp.get("ok") is False)
check("stdout 保留前段有效输出", "before" in (r_cmp.get("stdout") or ""))
check("补上无 stderr / 末段无匹配的 hint",
      "没有任何 stderr" in (r_cmp.get("hint") or "")
      and "无匹配" in (r_cmp.get("hint") or "")
      and "stdout 仍然有效" in (r_cmp.get("hint") or ""), str(r_cmp.get("hint")))
r_plain = T.run_bash("false", cfg=BASH_CFG, cwd=TMP, call_id="rt_false")
check("单条命令失败不误加复合命令 hint",
      "复合命令" not in (r_plain.get("hint") or ""), str(r_plain.get("hint")))

print("=== 6. 静态断言（不破坏前缀缓存相关的结构） ===")
schema_props = set(T.CODE_TOOL_SCHEMA["function"]["parameters"]["properties"].keys())
check("run_code schema 字段未变", schema_props == {"runtime", "code", "file", "args"},
      str(sorted(schema_props)))
readme = docs_code()
check("README 记录环境数据只给位置、不预制答法", "环境数据位置" in readme
      and "预制答法" in readme)
check("README 记录参数占位符照抄的根除",
      "restore_legacy_argument_placeholders" in readme)
check("README 记录 JDK 8 编译流程", "source-file mode" in readme or "javac" in readme)
check("README 记录复合命令 exit 1 说明", "|| true" in readme)

print(f"\n运行时清单 / Java 执行 / 复合命令自测：PASS {PASS} / FAIL {FAIL}")
sys.exit(1 if FAIL else 0)
