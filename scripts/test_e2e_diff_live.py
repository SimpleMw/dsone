# -*- coding: utf-8 -*-
"""红绿 diff 真实链路冒烟：4466 服务 + 5757 真实模型。

与 test_e2e_file_diff.py（假模型跑真实 loop）互补，本脚本不 patch 任何东西，
走完整的 HTTP → agent_loop → 真实 run_bash → SSE → 落盘链路。

两个用例：
  A 会话目录内文件      -> 由快照根扫描覆盖
  B ~/AppData/Local/Temp  -> 工作空间之外，只能靠 extract_target_paths 命令解析兜底
                            （复现 2026-11-12 用户反馈的 ~/Desktop/xxx 没卡片场景）

测试用的工作空间建在项目内临时目录，结束时通过 /api/session/delete +
/api/project/delete 精确清理，不碰默认工作空间；外部临时文件只删本次新建的那一个。

运行：D:/soft/miniconda/envs/myenv/python.exe scripts/test_e2e_diff_live.py [A|B]
"""
import json
import os
import shutil
import sys
import time
import urllib.request

BASE = os.environ.get("DSONE_URL", "http://127.0.0.1:4466")
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
TS = time.strftime("%H%M%S")
PROJ_ROOT = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "_diff_live_ws_" + TS))
EXT_NAME = "dsone_diff_live_%s.txt" % TS
EXT_REL = "~/AppData/Local/Temp/" + EXT_NAME
EXT_ABS = os.path.join(os.path.expanduser("~"), "AppData", "Local", "Temp", EXT_NAME)

failed = False


def check(name, cond, extra=""):
    global failed
    print(("  OK  " if cond else "  FAIL"), name, extra, flush=True)
    if not cond:
        failed = True


def post(path, obj, timeout=60):
    req = urllib.request.Request(
        BASE + path, data=json.dumps(obj).encode("utf-8"),
        headers={"Content-Type": "application/json"})
    with OPENER.open(req, timeout=timeout) as r:
        return json.load(r)


def chat_events(body, timeout=600):
    req = urllib.request.Request(
        BASE + "/api/chat", data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json",
                 "X-Request-Id": "diff-live-" + str(int(time.time() * 1000))})
    with OPENER.open(req, timeout=timeout) as resp:
        buf = b""
        while True:
            chunk = resp.read(4096)
            if not chunk:
                break
            buf += chunk
            while b"\n\n" in buf:
                block, buf = buf.split(b"\n\n", 1)
                for line in block.decode("utf-8", "replace").splitlines():
                    if line.startswith("data:"):
                        try:
                            yield json.loads(line[5:].strip())
                        except ValueError:
                            pass


def run_case(label, project, sid, folder, prompt, target_abs, target_hint):
    print("\n=== 用例 %s：%s ===" % (label, prompt), flush=True)
    t0 = time.time()
    body = {
        "messages": [{"id": "m1", "role": "user", "content": prompt,
                      "include_in_context": True}],
        "project": project,
        "session": sid,
        "use_tools": True,
        "temperature": 0.2,
        "max_tokens": 600,
    }
    events = []
    try:
        for ev in chat_events(body):
            events.append(ev)
    except Exception as e:  # noqa: BLE001
        print("  请求异常：%r（耗时 %.1fs）" % (e, time.time() - t0), flush=True)
        check("HTTP/SSE 完整返回", False)
        return
    took = time.time() - t0

    calls = [e for e in events if e.get("type") == "tool_call"]
    results = [e for e in events if e.get("type") == "tool_result"]
    diffs = [e for e in events if e.get("type") == "file_diff"]
    errors = [e for e in events if e.get("type") == "error"]
    print("  耗时 %.1fs，事件 %d，tool_call %d，file_diff %d，error %d"
          % (took, len(events), len(calls), len(diffs), len(errors)), flush=True)
    for c in calls:
        print("  tool_call: %s kind=%s cmd=%s"
              % (c.get("name"), c.get("command_kind"),
                 str(c.get("arguments"))[:180]), flush=True)
    for e in errors:
        print("  error: %s" % str(e)[:300], flush=True)

    check("无 error 事件", not errors)
    check("模型真的调用了 run_bash", any(c.get("name") == "run_bash" for c in calls))
    check("tool_call 带 command_kind",
          any(c.get("command_kind") for c in calls))
    check("工具执行成功", bool(results) and all(r.get("ok") for r in results),
          "ok=%s" % [r.get("ok") for r in results])
    check("发出了 file_diff 事件", bool(diffs))

    changes = []
    for d in diffs:
        print("  file_diff round=%s call_ids=%s" % (d.get("round"), d.get("call_ids")),
              flush=True)
        for ch in d.get("changes") or []:
            print("    change: path=%s status=%s +%s -%s lines=%d"
                  % (ch.get("path"), ch.get("status"), ch.get("added"),
                     ch.get("removed"), len(ch.get("lines") or [])), flush=True)
            changes.append(ch)
    hit = [c for c in changes if target_hint in str(c.get("path", "")).replace("\\", "/")]
    check("diff 命中目标文件", bool(hit),
          "目标=%s 实际=%s" % (target_hint, [c.get("path") for c in changes]))
    if hit:
        c = hit[0]
        check("目标文件状态为新增/修改",
              c.get("status") in ("added", "new", "modified"),
              "status=%s" % c.get("status"))
        rows = c.get("lines") or []
        check("diff 含绿色新增行", any(r.get("t") == "add" for r in rows),
              "行数=%d" % len(rows))

    check("目标文件确实落到磁盘", os.path.isfile(target_abs), target_abs)
    if os.path.isfile(target_abs):
        text = open(target_abs, encoding="utf-8", errors="replace").read()
        print("  文件内容：%r" % text[:160], flush=True)
        check("文件内容非空", bool(text.strip()))

    # diff 落盘（刷新页面后能回放）
    hist_path = os.path.join(folder, "agent-history.json")
    if os.path.isfile(hist_path):
        hist = json.load(open(hist_path, encoding="utf-8"))
        blob = json.dumps(hist, ensure_ascii=False)
        check("agent-history.json 含 diffs 痕迹",
              "file_diff" in blob or '"diffs"' in blob)
    else:
        check("agent-history.json 存在", False, hist_path)

    # 确认 diff 没有回喂模型（tool_result 正文里不该出现统一 diff 标记）
    leaked = [r for r in results if "@@" in str(r.get("result") or "")
              or '"changes"' in str(r.get("result") or "")]
    check("diff 未塞进 tool_result.result", not leaked)


def main():
    only = (sys.argv[1] if len(sys.argv) > 1 else "").upper()
    os.makedirs(PROJ_ROOT, exist_ok=True)
    proj = post("/api/projects", {"root": PROJ_ROOT, "name": "diff-live-" + TS})
    project = proj["path"]
    print("临时工作空间：%s" % project, flush=True)
    sessions = []
    try:
        if only != "B":
            s = post("/api/sessions", {"project": project, "name": "caseA"})
            sessions.append(s)
            inside = os.path.join(s["folder"], "diff_live_inside.txt")
            run_case(
                "A", project, s["id"], s["folder"],
                "请只调用一次 run_bash 工具，原样执行这条命令，然后一句话汇报结果："
                "printf '第一行\\n第二行\\n' > diff_live_inside.txt",
                inside, "diff_live_inside.txt")
        if only != "A":
            s = post("/api/sessions", {"project": project, "name": "caseB"})
            sessions.append(s)
            run_case(
                "B", project, s["id"], s["folder"],
                "请只调用一次 run_bash 工具，原样执行下面这一条命令（注意路径以波浪号开头，"
                "不要改成绝对路径、不要加引号），然后一句话汇报结果："
                "printf '外部文件第一行\\n外部文件第二行\\n' > " + EXT_REL,
                EXT_ABS, EXT_NAME)
    finally:
        for s in sessions:
            try:
                post("/api/session/delete",
                     {"project": project, "id": s["id"]})
            except Exception as e:  # noqa: BLE001
                print("清理会话失败：%r" % e, flush=True)
        try:
            post("/api/project/delete", {"path": project})
        except Exception as e:  # noqa: BLE001
            print("清理工作空间失败：%r" % e, flush=True)
        # 只删本次新建的临时目录与外部临时文件，绝不触碰既有文件
        shutil.rmtree(PROJ_ROOT, ignore_errors=True)
        if os.path.isfile(EXT_ABS):
            os.remove(EXT_ABS)
        print("\n已清理临时工作空间与本次新建的测试文件。", flush=True)

    print("\n结果：%s" % ("FAIL" if failed else "PASS"), flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
