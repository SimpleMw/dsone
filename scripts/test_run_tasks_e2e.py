"""
run_tasks 真实模型 e2e：完整走 /api/chat（agent 模式）→ 自主拆分 → 并行执行 → 综合回答。
校验：SSE 事件链、**流式增量到达**（分片数 + 时间跨度，证明不是最后一次性返回）、
内容隔离、context.json / agent-history.json 落盘。

注意：模型是否拆分是它的自主判断（带随机性），复合用例允许重试若干次，
只要出现 tasks_plan 即验证完整链路；简单用例验证不拆分。
"""
import json
import os
import sys
import tempfile
import time
import urllib.request

BASE = "http://127.0.0.1:8090"
PROMPT = "先介绍一下你自己，再给我讲讲黑洞是怎么形成的"
SIMPLE = "1+1等于几？"
MAX_SPLIT_ATTEMPTS = 3

failed = False
created_folders = []  # 记录本次创建的工作空间（便于精确清理，严禁通配删除）
# 会话文件夹 -> {project, session}：新结构里 /api/chat 要带项目路径 + 会话 id，
# 而落盘校验读的是会话文件夹，两者分开存。
SESSION_INFO = {}


def check(name, cond, extra=""):
    global failed
    print(("✓" if cond else "✗ FAIL"), name, extra, flush=True)
    if not cond:
        failed = True


def post(path, obj, timeout=600):
    req = urllib.request.Request(BASE + path,
                                 data=json.dumps(obj).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    return json.load(urllib.request.urlopen(req, timeout=timeout))


def fresh_workspace(name):
    """新建外部工作空间 + 会话，返回会话文件夹（context.json 所在处）。"""
    root = tempfile.mkdtemp(prefix="dsone_rt_")
    proj = post("/api/projects", {"root": root, "name": name})
    sess = post("/api/sessions", {"project": proj["path"], "name": name})
    created_folders.append(proj["path"])
    SESSION_INFO[sess["folder"]] = {"project": proj["path"],
                                    "session": sess["id"]}
    return sess["folder"]


def chat(prompt, workspace, use_tools=True, temperature=0.5):
    """在指定会话发一轮对话，收集全部 SSE 事件（带到达时间戳 _t）。"""
    info = SESSION_INFO.get(workspace, {})
    body = {
        "messages": [{"role": "user", "content": prompt}],
        "project": info.get("project"),
        "session": info.get("session"),
        "use_tools": use_tools,
        "temperature": temperature,
        "max_tokens": 1024,
    }
    req = urllib.request.Request(BASE + "/api/chat",
                                 data=json.dumps(body).encode("utf-8"),
                                 headers={"Content-Type": "application/json",
                                          "X-Request-Id": "e2e-" + str(int(time.time() * 1000))})
    events = []
    t0 = time.time()
    with urllib.request.urlopen(req, timeout=900) as resp:
        buf = b""
        while True:
            chunk = resp.read(4096)
            if not chunk:
                break
            buf += chunk
            while b"\n\n" in buf:
                block, buf = buf.split(b"\n\n", 1)
                for line in block.decode("utf-8", "replace").split("\n"):
                    if line.startswith("data:"):
                        try:
                            o = json.loads(line[5:].strip())
                            o["_t"] = time.time() - t0  # 到达时间（秒）
                            events.append(o)
                        except ValueError:
                            pass
    return events


def delta_span(events, task_index=None):
    """某任务（或父级）delta 事件的 (分片数, 首末跨度秒, 拼接文本)。"""
    ds = [e for e in events if e["type"] == "delta"
          and e.get("task_index") == task_index]
    text = "".join(e.get("content", "") for e in ds)
    span = (ds[-1]["_t"] - ds[0]["_t"]) if len(ds) >= 2 else 0.0
    return len(ds), span, text


# ---- 1. 复合需求：应触发自主拆分（模型判断有随机性，允许重试） ----
print("=== 用例1：复合需求（期望拆分） ===", flush=True)
ev1, folder1 = None, None
for attempt in range(1, MAX_SPLIT_ATTEMPTS + 1):
    folder1 = fresh_workspace("e2e_run_tasks_%d" % attempt)
    t0 = time.time()
    ev1 = chat(PROMPT, folder1, temperature=0.3)
    has_plan = any(e["type"] == "tasks_plan" for e in ev1)
    print("第 %d 次尝试：耗时 %.1fs，事件 %d 个，tasks_plan=%s"
          % (attempt, time.time() - t0, len(ev1), has_plan), flush=True)
    print("事件序列：", [e["type"] for e in ev1][:20], "...", flush=True)
    if has_plan:
        break
    folder1 = None  # 本轮未拆分，换一个空间再试

# 当前 TASK_TOOL_PROMPT 明确「默认不拆、单一诉求直接回答」：复合需求不拆分
# 属于预期行为，不再把它当失败。仅当模型自主拆分时，才校验完整并行链路。
if folder1 is None:
    print("复合需求未拆分（符合当前「默认不拆」提示词设计），跳过拆分链路断言")
    check("不拆分时仍正常完成对话",
          any(e["type"] == "agent_end" and e["reason"] == "completed" for e in ev1))
else:
    check("模型自主拆分（tasks_plan）", True)

if folder1:
    plan = next(e for e in ev1 if e["type"] == "tasks_plan")
    check("拆出 2 个子任务", len(plan["tasks"]) == 2,
          str([t["title"] for t in plan["tasks"]]))
    check("两个子任务同组（并行）",
          plan["tasks"][0]["group"] == plan["tasks"][1]["group"])
    starts = [e for e in ev1 if e["type"] == "task_start"]
    dones = {e["index"]: e for e in ev1 if e["type"] == "task_done"}
    check("task_start ×2", len(starts) == 2)
    check("task_done ×2 且均有正文",
          len(dones) == 2 and all(d["content"] for d in dones.values()))

    c0 = dones.get(0, {}).get("content", "")
    c1 = dones.get(1, {}).get("content", "")
    check("子任务0 未混入黑洞内容", "黑洞" not in c0)
    check("子任务1 未混入自我介绍内容", "方块" not in c1 and "自我介绍" not in c1)
    print("  子任务0 摘要：", c0[:80].replace("\n", " "))
    print("  子任务1 摘要：", c1[:80].replace("\n", " "))

    # ---- 1.5 流式增量到达校验（本次修复的核心：过程实时展示） ----
    print("\n=== 用例1.5：流式增量到达 ===", flush=True)
    n0, span0, t0 = delta_span(ev1, task_index=0)
    n1, span1, t1 = delta_span(ev1, task_index=1)
    print("  子任务0：%d 个 delta 分片，跨度 %.1fs，%d 字" % (n0, span0, len(t0)), flush=True)
    print("  子任务1：%d 个 delta 分片，跨度 %.1fs，%d 字" % (n1, span1, len(t1)), flush=True)
    check("子任务0 多分片推送（流式非一次性）", n0 >= 3, "%d 片" % n0)
    check("子任务1 多分片推送（流式非一次性）", n1 >= 3, "%d 片" % n1)
    check("子任务0 分片跨时间到达（>2s，边生成边显示）", span0 > 2.0, "%.1fs" % span0)
    check("子任务1 分片跨时间到达（>2s，边生成边显示）", span1 > 2.0, "%.1fs" % span1)
    # 两个子任务的生成窗口重叠 = 并行 + 流式的共同证据
    d0 = [e for e in ev1 if e["type"] == "delta" and e.get("task_index") == 0]
    d1 = [e for e in ev1 if e["type"] == "delta" and e.get("task_index") == 1]
    if d0 and d1:
        overlap = min(d0[-1]["_t"], d1[-1]["_t"]) - max(d0[0]["_t"], d1[0]["_t"])
        check("两个子任务生成窗口重叠（真并行）", overlap > 1.0, "重叠 %.1fs" % overlap)

    np_, spanp, parent_deltas = delta_span(ev1, task_index=None)
    check("父级给出综合回答（>100字）", len(parent_deltas) > 100,
          "实际 %d 字" % len(parent_deltas))
    check("父级综合回答也是流式多分片（>=5 片）", np_ >= 5, "%d 片" % np_)
    check("父级综合回答分片跨时间到达（>2s）", spanp > 2.0, "%.1fs" % spanp)
    check("父级回答融合了两个子任务主题",
          ("方块" in parent_deltas or "助手" in parent_deltas) and "黑洞" in parent_deltas)

    tr = next((e for e in ev1 if e["type"] == "tool_result"
               and e.get("name") == "run_tasks"), None)
    check("run_tasks 工具结果回喂", tr is not None
          and json.loads(tr["result"]).get("ok"))

    # ---- 2. 落盘校验 ----
    print("\n=== 用例2：落盘校验 ===", flush=True)
    ctx = json.load(open(os.path.join(folder1, "context.json"), encoding="utf-8"))
    msgs = ctx["messages"]
    print("context.json 消息：",
          [(m.get("role"), m.get("_group")) for m in msgs], flush=True)
    check("context 含子任务分栏标记（_group）",
          sum(1 for m in msgs if m.get("_group") is not None) >= 4)
    check("context 含用户原始需求",
          any(m.get("role") == "user" and m.get("content") == PROMPT for m in msgs))
    sub_assistants = [m for m in msgs if m.get("role") == "assistant"
                      and m.get("_group")]
    check("2 条子任务 assistant 消息且正文非空",
          len(sub_assistants) == 2 and all(m.get("content") for m in sub_assistants))

    hist = json.load(open(os.path.join(folder1, "agent-history.json"),
                          encoding="utf-8"))["by_message"]
    print("agent-history 键数量：", len(hist), flush=True)
    check("父消息痕迹含 run_tasks 工具轨迹",
          any(any(t.get("name") == "run_tasks" for t in (v.get("tools") or []))
              for v in hist.values()))
    # 子任务痕迹：至少父 + 2 个子消息 id 各有一条记录（end_reason/tools/reasoning 之一）
    sub_like = [v for v in hist.values()
                if v.get("tools") or v.get("reasoning") or v.get("end_reason")]
    check("子任务痕迹已按子消息 id 落盘（键 ≥3）", len(hist) >= 3,
          "实际 %d" % len(hist))

# ---- 3. 简单需求：不应拆分 ----
print("\n=== 用例3：简单需求（期望不拆分） ===", flush=True)
folder3 = fresh_workspace("e2e_run_tasks_simple")
ev2 = chat(SIMPLE, folder3, temperature=0.3)
types2 = [e["type"] for e in ev2]
check("未触发 tasks_plan", "tasks_plan" not in types2)
deltas2 = "".join(e.get("content", "") for e in ev2 if e["type"] == "delta")
check("直接给出回答（含 2）", "2" in deltas2 and len(deltas2) >= 1, repr(deltas2[:60]))
check("有 agent_end(completed)",
      any(e["type"] == "agent_end" and e["reason"] == "completed" for e in ev2))

print("\n本次创建的工作空间（保留供检查，确认后可手动删除）：")
for f in created_folders:
    print("  ", f)
print("\n=== ", "FAILED" if failed else "ALL PASSED", "===")
sys.exit(1 if failed else 0)
