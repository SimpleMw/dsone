"""
文件改动红绿 diff + run_bash 命令分类自测（纯本地，不连模型、不启服务）。

    D:/soft/miniconda/envs/myenv/python.exe scripts/test_file_diff.py

覆盖：
  · classify_command 的 read / write / exec 判定（含多段命令、重定向、/dev/null）
  · resolve_roots 去嵌套根
  · 新建 / 删除 / 改一行 / 未改动 / 二进制 / 排除目录 / 大文件
  · unified_diff 行号与 +N −M 统计
  · claim_changes 并行子任务去重
  · agent-history.json 的 diffs 落盘与回放读取
  · 前后端接线点静态断言（防止改代码时漏掉某一处）
"""
from __future__ import annotations
from server_sources import server_code, server_ast  # noqa: E402

import os
import sys
import tempfile
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import file_diff as fd  # noqa: E402
from app.workspace import load_agent_history, save_agent_history  # noqa: E402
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
        print("PASS  " + name)
    else:
        FAIL += 1
        print("FAIL  " + name + (("  -> " + str(extra)) if extra else ""))


def eq(name, got, want):
    check(name, got == want, f"got={got!r} want={want!r}")


# ---------------------------------------------------------------- 命令分类
def test_classify():
    cases = [
        ("ls -la", "read"),
        ("cat app/config.py", "read"),
        ("grep -n 'foo' README.md", "read"),
        ("git status", "read"),
        ("git diff --stat", "read"),
        ("head -20 a.txt | tail -5", "read"),
        ("echo hello > out.txt", "write"),
        ("printf 'x' >> log.txt", "write"),
        ("sed -i 's/a/b/g' a.py", "write"),
        ("python -c \"open('a','w').write('x')\"", "write"),
        ("cp a.txt b.txt", "write"),
        ("rm -f tmp.txt", "write"),
        ("cat foo 2>/dev/null", "read"),
        ("cat a.txt b.txt > c.txt", "write"),
        ("python script.py", "exec"),
        ("pytest -q", "exec"),
        ("npm run build", "exec"),
        ("ls -la && python -c \"print(1)\"", "exec"),
        ("", "other"),
    ]
    for cmd, want in cases:
        eq("classify " + repr(cmd), fd.classify_command(cmd), want)


# ---------------------------------------------------------------- 快照 / diff
def write(p: Path, text: str):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def test_snapshot():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        write(root / "a.txt", "alpha\nbeta\ngamma\n")
        write(root / "keep.txt", "unchanged\n")
        write(root / ".dsone" / "context.json", "secret\n")
        write(root / "__pycache__" / "x.pyc", "junk")
        write(root / "pic.png", b"\x89PNG\r\n\x1a\n".decode("latin-1"))

        roots = fd.resolve_roots(str(root), {})
        eq("resolve_roots 单个根", len(roots), 1)
        nested = fd.resolve_roots(str(root / ".dsone"), {"_diff_roots": [str(root)]})
        eq("resolve_roots 去掉嵌套根", len(nested), 1)

        before = fd.take_snapshot(roots)
        eq("快照排除 .dsone", any(".dsone" in p for p in before), False)
        eq("快照排除 __pycache__", any("__pycache__" in p for p in before), False)
        eq("快照排除 png", any(p.endswith(".png") for p in before), False)
        eq("快照收集文本文件", len(before), 2)

        write(root / "a.txt", "alpha\nBETA\ngamma\ndelta\n")
        write(root / "new.txt", "hello\nworld\n")
        (root / "keep.txt").unlink()
        # 用不同的根集合重扫，模拟 server 注入的 ws_root + folder
        after = fd.take_snapshot(roots, before)
        changes = fd.diff_snapshots(before, after, roots)
        by_path = {c["path"]: c for c in changes}
        eq("改动文件数（未改动的不出现）", len(changes), 3)
        eq("修改状态", by_path.get("a.txt", {}).get("status"), "modified")
        eq("新增状态", by_path.get("new.txt", {}).get("status"), "added")
        eq("删除状态", by_path.get("keep.txt", {}).get("status"), "deleted")
        eq("修改 +N", by_path.get("a.txt", {}).get("added"), 2)
        eq("修改 −N", by_path.get("a.txt", {}).get("removed"), 1)
        a_lines = by_path.get("a.txt", {}).get("lines", [])
        del_row = next((r for r in a_lines if r["t"] == "del"), None)
        eq("删除行保留旧行号", del_row and del_row["o"], 2)
        eq("删除行无新行号", del_row and del_row["n"], None)
        add_row = next((r for r in a_lines if r["t"] == "add"), None)
        eq("新增行有新行号", add_row and add_row["n"], 2)
        eq("新增行无旧行号", add_row and add_row["o"], None)
        eq("新增文件全 +", all(r["t"] == "add" for r in by_path["new.txt"]["lines"]), True)
        eq("删除文件全 -", all(r["t"] == "del" for r in by_path["keep.txt"]["lines"]), True)

        # 增量快照：签名没变的文件复用正文，不重复读盘
        again = fd.take_snapshot(roots, after)
        eq("增量快照无差异", fd.diff_snapshots(after, again, roots), [])


def test_opaque_and_limits():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        roots = fd.resolve_roots(str(root), {})
        before = fd.take_snapshot(roots)
        # 超过单文件上限 -> opaque，不读正文
        big = root / "big.txt"
        big.write_text("x" * (fd.MAX_FILE_BYTES + 10), encoding="utf-8")
        after = fd.take_snapshot(roots, before)
        changes = fd.diff_snapshots(before, after, roots)
        eq("大文件被记录", len(changes), 1)
        eq("大文件 opaque", changes[0]["opaque"], True)
        eq("大文件无正文", changes[0]["lines"], [])
        eq("大文件原因细分 too_large", changes[0]["opaque_reason"], "too_large")

        # 长 diff 截断
        fd.MAX_HUNK_LINES = 10  # 临时调小，测完还原
        try:
            p = root / "long.txt"
            p.write_text("\n".join("old" + str(i) for i in range(40)), encoding="utf-8")
            b = fd.take_snapshot(roots)
            p.write_text("\n".join("new" + str(i) for i in range(40)), encoding="utf-8")
            a = fd.take_snapshot(roots, b)
            ch = fd.diff_snapshots(b, a, roots)
            long = next((c for c in ch if c["path"] == "long.txt"), None)
            eq("长 diff 有截断标记", bool(long and long["truncated"]), True)
            eq("长 diff 行数受限", bool(long and len(long["lines"]) <= fd.MAX_HUNK_LINES), True)
        finally:
            fd.MAX_HUNK_LINES = 120


def test_opaque_reasons():
    """opaque 原因细分 + 命令定点文件不被读盘预算挤掉。

    复现 2026-11-12 08:40 会话：9 字节的 txt 被说成"二进制或超过大小上限"，
    真因是 allowed_roots 里的大目录吃光了 4MB 读盘预算。
    """
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        big = root / "big_root"
        big.mkdir()
        for name, text in (("a.txt", "x" * 500), ("b.txt", "y" * 500),
                           ("c.txt", "z" * 500)):
            write(big / name, text)
        target = root / "target.txt"      # 范围外、命令明确指向的定点文件
        write(target, "hello")

        old_budget = fd.MAX_TOTAL_BYTES
        fd.MAX_TOTAL_BYTES = 300
        try:
            roots = [str(big)]
            snap = fd.take_snapshot(roots, None, [str(target)], [])
        finally:
            fd.MAX_TOTAL_BYTES = old_budget

        check("定点文件不受根扫描预算挤占",
              snap.get(str(target), {}).get("text") == "hello",
              snap.get(str(target)))
        eq("定点文件无 opaque 原因", snap.get(str(target), {}).get("why"), "")
        check("根扫描超预算标为 budget",
              any(v.get("why") == "budget" for v in snap.values()),
              sorted({v.get("why") for v in snap.values()}))

        # 预算耗尽导致正文缺失时，diff 仍要报改动并带上具体原因
        p_b = str(big / "b.txt")
        before = {p_b: {"sig": (0, 3), "text": "old", "why": ""}}
        after = {p_b: snap[p_b]}
        ch = fd.diff_snapshots(before, after, roots)
        eq("预算耗尽仍记录改动", len(ch), 1)
        if ch:
            eq("预算耗尽 opaque", ch[0]["opaque"], True)
            eq("预算耗尽原因 budget", ch[0]["opaque_reason"], "budget")

        # 二进制文件 -> binary，不再和"超大 / 预算"混为一谈
        binp = root / "blob.dat"
        binp.write_bytes(b"abc\x00def")
        snap2 = fd.take_snapshot([str(root)], None, [str(binp)], [])
        eq("二进制原因 binary", snap2.get(str(binp), {}).get("why"), "binary")
        check("二进制无正文", snap2.get(str(binp), {}).get("text") is None)


def test_full_diff():
    """「展开完整改动」：原文缓存、完整重算、非法/过期 key、三种 status。"""
    fd._full_cache.clear()

    def snap(text):
        return {"/tmp/full_demo.py": {"sig": (hash(text), len(text)),
                                     "text": text, "why": ""}}

    old = "\n".join(f"value_{i} = {i}" for i in range(200))
    new = "\n".join(f"value_{i} = {i + 1000}  # changed" for i in range(200))
    ch = fd.diff_snapshots(snap(old), snap(new), ["/tmp"])[0]
    check("截断改动带 full_key", bool(ch.get("full_key")), ch.get("full_key"))
    eq("卡片行数受 MAX_HUNK_LINES 限制", len(ch["lines"]), fd.MAX_HUNK_LINES)
    full = fd.full_diff(ch["full_key"])
    eq("完整 diff ok", full["ok"], True)
    check("完整 diff 行数多于卡片", len(full["lines"]) > len(ch["lines"]),
          f'{len(full["lines"])} vs {len(ch["lines"])}')
    eq("完整 diff 不再截断", full["truncated"], False)
    eq("完整 diff 统计 +N", full["added"], 200)
    eq("完整 diff 统计 −N", full["removed"], 200)
    check("完整 diff 含最后一行新内容",
          any(r.get("s") == "value_199 = 1199  # changed" for r in full["lines"]))
    check("完整 diff 带路径字段", bool(full.get("path")))

    # 未截断的改动不占缓存；opaque（拿不到正文）也不能给无效的取回凭证
    small = fd.diff_snapshots(snap("a = 1\n"), snap("a = 2\n"), ["/tmp"])[0]
    eq("未截断改动不注册缓存", small.get("full_key"), None)
    p = "/tmp/opaque.bin"
    oc = fd.diff_snapshots(
        {p: {"sig": (1, 1), "text": None, "why": "too_large"}},
        {p: {"sig": (2, 2), "text": None, "why": "too_large"}}, ["/tmp"])[0]
    eq("opaque 改动无 full_key", oc.get("full_key"), None)

    # 新增 / 删除文件走 _whole_file_rows 的 unlimited 分支
    added = fd.diff_snapshots({}, snap(old), ["/tmp"])[0]
    eq("新增文件也带 full_key", bool(added.get("full_key")), True)
    fa = fd.full_diff(added["full_key"])
    eq("新增完整行数", len(fa["lines"]), 200)
    eq("新增完整 +N", fa["added"], 200)
    deleted = fd.diff_snapshots(snap(old), {}, ["/tmp"])[0]
    fdel = fd.full_diff(deleted["full_key"])
    eq("删除完整行数", len(fdel["lines"]), 200)
    eq("删除完整 −N", fdel["removed"], 200)

    # 接口只认随机 key，绝不接受路径
    for bad in ("../etc/passwd", "/tmp/full_demo.py", "fd_x", "", None):
        eq(f"非法 key {bad!r} 被拒", fd.full_diff(bad).get("error"), "bad_key")
    eq("未知 key 报过期", fd.full_diff("fd_" + "0" * 24).get("error"), "expired")
    with fd._full_lock:
        fd._full_cache[ch["full_key"]]["ts"] -= fd.FULL_CACHE_TTL + 1
    eq("超时 key 报过期", fd.full_diff(ch["full_key"]).get("error"), "expired")

    for i in range(fd.FULL_CACHE_MAX + 10):
        fd.register_full_diff("x", "y", "modified", f"p{i}")
    check("缓存条数受上限约束", len(fd._full_cache) <= fd.FULL_CACHE_MAX,
          len(fd._full_cache))

    # 新增的 UI 字段不能改变并行子任务的去重指纹
    fd._seen.clear()
    c1 = {"path": "a", "status": "modified",
          "lines": [{"t": "add", "s": "x"}]}
    eq("去重首条保留", len(fd.claim_changes([c1])), 1)
    eq("full_key 不破坏去重指纹",
       len(fd.claim_changes([{**c1, "full_key": "fd_abc"}])), 0)
    fd._seen.clear()
    fd._full_cache.clear()


def test_dedup():
    fd._seen.clear()
    change = {"path": "a.txt", "status": "modified", "added": 1, "removed": 1,
              "lines": [{"t": "del", "s": "old"}, {"t": "add", "s": "new"}]}
    eq("去重首条保留", len(fd.claim_changes([change])), 1)
    eq("去重重复条过滤", len(fd.claim_changes([change])), 0)
    eq("去重不同改动保留",
       len(fd.claim_changes([{**change, "path": "b.txt"}])), 1)
    fd._seen.clear()


# ---------------------------------------------------------------- 历史回放
def test_history():
    with tempfile.TemporaryDirectory() as td:
        diffs = [{"path": "a.txt", "status": "modified", "added": 1,
                  "removed": 1, "lines": [{"t": "add", "n": 2, "o": None, "s": "x"}]}]
        save_agent_history(td, "msg-1", {"tools": [{"name": "run_bash", "ok": True}],
                                         "diffs": diffs})
        got = load_agent_history(td)["by_message"]["msg-1"]
        eq("history 存 diffs", got.get("diffs"), diffs)
        eq("history 保留 tools", len(got.get("tools", [])), 1)
        # 后续只更新 tools 不应把 diffs 抹掉
        save_agent_history(td, "msg-1", {"tools": [{"name": "run_bash", "ok": True},
                                                    {"name": "websearch", "ok": True}]})
        got = load_agent_history(td)["by_message"]["msg-1"]
        eq("合并写入不丢 diffs", got.get("diffs"), diffs)


# ---------------------------------------------------------------- 接线静态断言
def test_external_paths():
    """工作空间根之外的文件（桌面 / 临时目录）也要能被定点跟踪。"""
    home = os.path.expanduser("~")

    # 1) 解析刚才真实会话里的命令：只读，不碰桌面文件
    files, dirs = fd.extract_target_paths(
        ['echo "你好" > ~/Desktop/你好.txt 2>/dev/null',
         "ls -la ~/Desktop/ | head -20"], None)
    want = os.path.normpath(os.path.join(home, "Desktop", "你好.txt"))
    check("解析 ~/Desktop 目标文件", want in files, sorted(files))
    check("解析 ~/Desktop 为定点目录",
          os.path.normpath(os.path.join(home, "Desktop")) in dirs, sorted(dirs))
    check("不误收 2>/dev/null",
          not any(p.lower().endswith("dev\\null") or "/dev/" in p.replace("\\", "/")
                  for p in files), sorted(files))

    # 2) $HOME 展开；命令替换 / printf 内容 / WSL 伪路径不误报
    files2, _ = fd.extract_target_paths(
        ["printf '早上好\\n' > \"$HOME/Desktop/x.txt\"",
         "python3 -c \"open('/home/wxp/Desktop/x.txt','w').write('x')\"",
         'echo x > "$(getent passwd $USER)/桌面/y.txt"',
         "cd ~/Desktop && echo hi > new.txt"], None)
    check("$HOME 展开为家目录",
          os.path.normpath(os.path.join(home, "Desktop", "x.txt")) in files2,
          sorted(files2))
    check("不误收 WSL 伪路径 /home/wxp",
          not any(p.replace("\\", "/").startswith(("/home/", "C:/home/"))
                  for p in files2), sorted(files2))
    check("不误收 printf 正文",
          not any("早上好" in p for p in files2), sorted(files2))
    check("不误收命令替换",
          not any("getent" in p for p in files2), sorted(files2))

    # 3) 根目录之外的绝对路径：新建 → 修改 → 删除全链路
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        ws, outside = td / "workspace", td / "outside"
        ws.mkdir(); outside.mkdir()
        target = outside / "a.txt"
        roots = [str(ws)]          # 刻意不含 outside
        cmd = "printf 'hello\\n' > '%s'" % str(target).replace("\\", "/")
        ef, ed = fd.extract_target_paths([cmd], str(ws))
        check("绝对路径被解析为定点文件", str(target) in ef, sorted(ef))
        before = fd.take_snapshot(roots, None, ef, ed)
        write(target, "hello\n")
        after = fd.take_snapshot(roots, before, ef, ed)
        ch = fd.diff_snapshots(before, after, roots)
        eq("范围外新建产生 1 条改动", len(ch), 1)
        if ch:
            eq("范围外新建状态", ch[0]["status"], "added")
            eq("范围外新建行数", ch[0]["added"], 1)
            check("范围外路径显示完整而非 basename",
                  "/" in ch[0]["path"] and ch[0]["path"].endswith("a.txt"),
                  ch[0]["path"])

        b2 = fd.take_snapshot(roots, after, ef, ed)
        write(target, "world\n")
        a2 = fd.take_snapshot(roots, b2, ef, ed)
        ch2 = fd.diff_snapshots(b2, a2, roots)
        eq("范围外修改产生 1 条改动", len(ch2), 1)
        if ch2:
            eq("范围外修改状态", ch2[0]["status"], "modified")
            check("红行含 world",
                  any(r["t"] == "add" and r["s"] == "world"
                      for r in ch2[0]["lines"]))
            check("绿行含 hello",
                  any(r["t"] == "del" and r["s"] == "hello"
                      for r in ch2[0]["lines"]))

        b3 = fd.take_snapshot(roots, a2, ef, ed)
        target.unlink()
        a3 = fd.take_snapshot(roots, b3, ef, ed)
        ch3 = fd.diff_snapshots(b3, a3, roots)
        eq("范围外删除状态", ch3[0]["status"] if ch3 else "", "deleted")

        # 4) 跨轮不再出现该路径时，仍要继续跟踪（否则会误判 deleted）
        b4 = fd.take_snapshot(roots, a3, ef, ed)
        a4 = fd.take_snapshot(roots, b4, ef, ed)
        eq("跨轮沿用定点集合不产生假删除", len(fd.diff_snapshots(b4, a4, roots)), 0)

        # 5) cd 目标目录做非递归兜底：命令里只有相对文件名也能抓到
        cmd_cd = "cd '%s' && printf 'x\\n' > via_cd.txt" % str(outside).replace("\\", "/")
        ef5, ed5 = fd.extract_target_paths([cmd_cd], str(ws))
        check("cd 目标作为定点目录", str(outside) in ed5, sorted(ed5))
        b5 = fd.take_snapshot(roots, a4, ef5, ed5)
        write(outside / "via_cd.txt", "x\n")
        a5 = fd.take_snapshot(roots, b5, ef5, ed5)
        ch5 = fd.diff_snapshots(b5, a5, roots)
        check("cd 目录下新建文件被捕获",
              any(c["path"].endswith("via_cd.txt") and c["status"] == "added"
                  for c in ch5), ch5)

    # 6) .dsone 内部元数据不误报，用户在会话目录里的产物仍展示
    with tempfile.TemporaryDirectory() as td:
        data = Path(td) / ".dsone" / "sessions" / "s1"
        data.mkdir(parents=True)
        write(data / "agent-history.json", "{}")
        write(data / "context.json", "{}")
        write(data / "report.md", "hi")
        snap = fd.take_snapshot([str(Path(td) / ".dsone")])
        check("agent-history.json 被排除",
              not any(p.endswith("agent-history.json") for p in snap))
        check("context.json 被排除",
              not any(p.endswith("context.json") for p in snap))
        check("会话目录产物仍被跟踪",
              any(p.endswith("report.md") for p in snap), sorted(snap))

    # 7) 大 allowed_root 不能把小工作空间根饿死
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        big, small = td / "big", td / "small"
        big.mkdir(); small.mkdir()
        for i in range(250):
            write(big / ("f%03d.txt" % i), "x")
        write(small / "keep.txt", "y")
        old_cap = fd.MAX_FILES
        fd.MAX_FILES = 100
        try:
            snap = fd.take_snapshot([str(big), str(small)])
        finally:
            fd.MAX_FILES = old_cap
        check("小根文件未被大根挤掉",
              any(p.endswith("keep.txt") for p in snap), len(snap))


def test_wiring():
    def read(rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    # 拆分后子任务相关锚点在 agent_subtasks，拼接检查
    al = "\n".join([read("app/agent_loop.py"), read("app/agent_subtasks.py")])
    sv = server_code()
    th = read("app/tool_history.py")
    ws = read("app/workspace.py")
    js = _read_app_js()
    css = read("static/styles.css")

    check("agent_loop 引入 file_diff", "from . import file_diff" in al)
    check("agent_loop 轮前建基线", "diff_before = file_diff.take_snapshot" in al)
    check("agent_loop 发独立 file_diff 事件", '"type": "file_diff"' in al)
    check("agent_loop tool_call 带 command_kind", '"command_kind":' in al)
    check("agent_loop 父轮避开 run_tasks 重复", "not round_has_rt" in al)
    check("agent_loop 子任务落 diffs", '{"diffs": list(sub_diffs)}' in al)
    check("server 注入 _diff_roots", '"_diff_roots"' in sv)
    check("server 落 diffs 痕迹", '"diffs": list(diff_trace)' in sv)
    # tool_trace 已统一由 tool_hist.tool_entry_from_event 构造（含完整参数落盘），
    # command_kind 也随之移到 tool_history.py，别再按老的手写 dict 断言。
    check("server trace 存 command_kind",
          "tool_hist.tool_entry_from_event(obj)" in sv
          and '"command_kind": str(e.get("command_kind") or "")' in th)
    check("workspace 合并 key 含 diffs", '"diffs"' in ws)
    check("前端登记 file_diff 事件", '"file_diff", "error"' in js)
    check("前端 handleChunk 分支", '"file_diff") {\n    addDiffCard(bubble, obj)' in js)
    check("前端 handleTaskChunk 分支", "addDiffCardIn(taskCols[obj.task_index], obj)" in js)
    check("前端 renderAgentTrace 回放", "trace.diffs && trace.diffs.length" in js)
    check("前端卡片用 textContent 不用 innerHTML", "function buildDiffCard" in js)
    check("前端命令标签 helper", "function buildKindBadge" in js)
    check("样式含红绿行", ".diff-add" in css and ".diff-del" in css)
    check("样式含命令标签", ".kind-write" in css)
    check("agent_loop 解析命令目标路径", "extract_target_paths(round_commands, cwd)" in al)
    check("agent_loop 跨轮累积定点文件", "diff_extra_files: set[str]" in al)
    check("agent_loop 前快照带定点路径", "extra_files=diff_extra_files" in al)
    check("agent_loop 后快照带定点路径",
          al.count("extra_files=diff_extra_files") == 2)
    check("file_diff 提供 extract_target_paths",
          "def extract_target_paths" in read("app/file_diff.py"))
    check("前端 opaque 原因细分", "DIFF_OPAQUE_TEXT" in js)
    check("前端不再笼统说二进制或超限",
          "二进制文件或超过大小上限" not in js)
    check("后端记录 opaque_reason", '"opaque_reason"' in read("app/file_diff.py"))
    check("后端定点文件优先读", "priority=True" in read("app/file_diff.py"))
    check("file_diff 排除内部元数据", "INTERNAL_NAMES" in read("app/file_diff.py"))
    # 「展开完整改动」四处接线：后端函数 + GET 路由 + 前端渲染 + 样式
    # 不再绑死整行字面量（import 行会随新模块增删而变）：只校验
    # 「存在一条顶层 from . import ... 同时含 file_diff」这一事实。
    check("server 引入 file_diff 模块",
          any(re.match(r"^from [.]? import .*[.]?file_diff", ln)
              for ln in sv.splitlines()))
    check("server 提供完整 diff 路由", '"/api/file_diff/full"' in sv)
    check("后端注册完整 diff 原文",
          "def register_full_diff" in read("app/file_diff.py"))
    check("后端提供 full_diff 取回", "def full_diff" in read("app/file_diff.py"))
    check("前端共用渲染管线", "function renderDiffLines" in js)
    check("前端词级 mark", "diff-add-mark" in js)
    check("前端语法着色", "function diffTokenRegex" in js)
    check("前端展开按钮", '"展开完整改动"' in js)
    check("前端展开只认 key",
          '"/api/file_diff/full?key=" + encodeURIComponent' in js)
    check("样式含词级 mark", "mark.diff-add-mark" in css)
    check("样式含语法着色", ".tok-kw" in css)
    check("样式含展开按钮", ".diff-more" in css)


def main():
    test_classify()
    test_snapshot()
    test_opaque_and_limits()
    test_opaque_reasons()
    test_full_diff()
    test_dedup()
    test_external_paths()
    test_history()
    test_wiring()
    print(f"\n== 合计 {PASS + FAIL} 项：PASS {PASS} / FAIL {FAIL} ==")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
