# -*- coding: utf-8 -*-
"""运行时清单 / Java 单文件执行 / 复合命令提示 的回归自测。

背景（会话 2026-11-15_22-24-47 实测）：
1) 模型问「当前 agent 有哪些 java 环境」时绕开 L0 清单，连跑 3 条 ls/where/java -version；
2) run_code 在 JDK 8 下报「找不到或无法加载主类 C:.Users...」，因为 JDK 8 没有
   source-file mode，且 javac 要求 public 类名与文件名一致；
3) `;` 串起来的命令末段 grep 无匹配 → 整体 exit 1，被误当成整条失败。
"""
from __future__ import annotations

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

print("=== 1. L0 运行时清单 ===")
env = T.describe_shell_env(runtimes=RUNTIMES)
check("清单含【命令环境】", "【命令环境】" in env)
check("清单声明是全部可用环境", "全部可用环境" in env)
check("清单要求直接按清单作答", "直接按上面清单作答" in env)
check("清单要求不要逐个探测", "不要再用 ls / where / -version 逐个探测" in env)
ids = [str(r.get("id") or "") for r in RUNTIMES]
check("全部 runtime id 都在清单里", all(i in env for i in ids),
      str([i for i in ids if i not in env]))
check("列出 exe 路径", "D:" in env or "/d/" in env or "python" in env.lower())
check("列出版本（探测到 java 版本）", "1.8.0_101" in env or "openjdk version" in env
      or "java version" in env or "版本未探测到" in env)
check("两次生成逐字符一致（L0 冻结）",
      env == T.describe_shell_env(runtimes=RUNTIMES))
check("版本探测走缓存，不重复起进程",
      len(T._RUNTIME_VERSION_CACHE) >= len(ids) - 1,
      str(len(T._RUNTIME_VERSION_CACHE)))

calls = {"n": 0}
orig_probe = T._probe_version


def counting_probe(exe: str) -> str:
    calls["n"] += 1
    return orig_probe(exe)


T._probe_version = counting_probe
env_cached = T.describe_shell_env(runtimes=RUNTIMES)
T._probe_version = orig_probe
check("缓存命中后不再探测版本", calls["n"] == 0, str(calls["n"]))
check("缓存命中文本不变", env_cached == env)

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
readme = (ROOT / "README.md").read_text(encoding="utf-8")
check("README 记录运行时清单以配置为准", "全部可用环境" in readme)
check("README 记录 JDK 8 编译流程", "source-file mode" in readme or "javac" in readme)
check("README 记录复合命令 exit 1 说明", "|| true" in readme)

print(f"\n运行时清单 / Java 执行 / 复合命令自测：PASS {PASS} / FAIL {FAIL}")
sys.exit(1 if FAIL else 0)
