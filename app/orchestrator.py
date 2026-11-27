"""
多 Agent 编排（orchestrate）：Supervisor-Worker + 持久黑板。

与 run_tasks（一次性并行拆分）互补：
  - run_tasks：模型一次拆完所有子任务，按 group 并行/分批跑，无动态改派、无共享状态；
  - orchestrate：supervisor 循环「读黑板 → 再规划 → 派 worker → 循环」，
    支持多波次、依赖编排、动态改派/纠偏、断点续跑（黑板在 context 之外，
    supervisor 自己的上下文可以无限重开，任务状态不丢）。

worker 复用 run_agent_loop（真实工具集：bash/code/websearch/webfetch/skills/MCP），
与 run_tasks 子任务同一套执行内核，不是精简版。

黑板落盘：{history_folder}/orchestration/{request_id}.json
  - 进程内互斥锁解决 Windows 并发写入（沿用 demo 验证过的方案）；
  - 跨波次 / 跨进程可读，支持 supervisor 崩溃后从黑板恢复。
"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from typing import Any, Callable

from .llm import _build_completion_kwargs, _create_with_fallback
from .agent_loop import run_agent_loop, save_agent_history, DEFAULT_MAX_ROUNDS

# 编排预算上限（防 supervisor 发散）
MAX_WAVES_CAP = 8
MAX_WORKERS_CAP = 6
# supervisor 单次规划调用的 token 预算（短请求，关 thinking）
SUPERVISOR_MAX_TOKENS = 1500

SUPERVISOR_SYSTEM = (
    "你是编排者（supervisor）。你负责把总目标拆成子任务并调度 worker 执行，"
    "你自己不干活。\n"
    "每轮你会看到黑板快照（所有子任务的状态与结果）。你的决策：\n"
    "- 派新任务：调 plan 工具，dispatch 数组每项 {id, title, instruction, depends_on}。\n"
    "  - instruction 必须自包含（worker 独立执行，看不到其他 worker 的过程，"
    "但黑板上已完成任务的结果会写进它的指令上下文）。\n"
    "  - depends_on 指向必须先完成的任务 id；无依赖则留空数组。\n"
    "  - 已 pending/running 的任务不要重复派；已 done 的任务不要再派。\n"
    "  - 某任务 done 但结果明显不满足目标时，可派一个修正任务（depends_on 指向它）。\n"
    "- 收尾：所有目标达成时，调 finish 工具给出最终汇总（面向用户）。\n"
    "原则：能并行就并行；简单任务不要拆；每波最多再派 4 个任务；"
    "不要派与目标无关的任务；不要重复派已有任务。"
)

SUPERVISOR_TOOLS = [
    {"type": "function", "function": {
        "name": "plan",
        "description": "输出本轮调度决策：要新派哪些子任务",
        "parameters": {"type": "object", "properties": {
            "dispatch": {"type": "array", "items": {"type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "title": {"type": "string"},
                    "instruction": {"type": "string"},
                    "depends_on": {"type": "array", "items": {"type": "string"}}},
                "required": ["id", "instruction"]}},
            "reason": {"type": "string"}},
            "required": ["dispatch"]}}},
    {"type": "function", "function": {
        "name": "finish",
        "description": "所有子任务完成且目标达成时调用",
        "parameters": {"type": "object", "properties": {
            "summary": {"type": "string", "description": "面向用户的最终汇总"}},
            "required": ["summary"]}}},
]


# ===================== 黑板（共享持久状态） =====================
class Blackboard:
    """文件型共享状态：所有 agent 读写同一 JSON，进程内互斥锁保证原子。

    结构：{"tasks": {id: {id,title,instruction,status,depends_on,result,error}},
           "events": [{t,agent,kind,detail}], "status": "running|done|aborted",
           "summary": str|None, "updated_at": float}
    """

    def __init__(self, path: str):
        self.path = path
        self._lock = threading.Lock()
        d = os.path.dirname(os.path.abspath(path))
        os.makedirs(d, exist_ok=True)
        if not os.path.exists(path):
            self._write({"tasks": {}, "events": [], "status": "running",
                         "summary": None, "updated_at": 0})

    def _read(self) -> dict:
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                return json.load(f)
        except (FileNotFoundError, json.JSONDecodeError):
            return {"tasks": {}, "events": [], "status": "running",
                    "summary": None, "updated_at": 0}

    def _write(self, data: dict) -> None:
        data["updated_at"] = time.time()
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        os.replace(tmp, self.path)

    def snapshot(self) -> dict:
        with self._lock:
            return self._read()

    def event(self, agent: str, kind: str, detail: str) -> None:
        with self._lock:
            data = self._read()
            data["events"].append({"t": round(time.time(), 2), "agent": agent,
                                   "kind": kind, "detail": str(detail)[:300]})
            self._write(data)

    def upsert_task(self, task_id: str, **fields) -> dict:
        with self._lock:
            data = self._read()
            t = data["tasks"].setdefault(task_id, {
                "id": task_id, "title": task_id, "instruction": "",
                "status": "pending", "depends_on": [],
                "result": None, "error": None})
            for k, v in fields.items():
                if k == "id":
                    continue
                t[k] = v
            self._write(data)
            return t

    def set_status(self, status: str, summary: str | None = None) -> None:
        with self._lock:
            data = self._read()
            data["status"] = status
            if summary is not None:
                data["summary"] = summary
            self._write(data)


# ===================== supervisor 单次规划调用 =====================
def _supervisor_call(model, messages: list[dict], *,
                     temperature: float | None,
                     max_tokens: int = SUPERVISOR_MAX_TOKENS) -> dict | None:
    """supervisor 规划调用（非流式 + tools）。返回解析后的决策 dict；失败返回 None。

    返回结构：{"action": "plan", "dispatch": [...]} 或 {"action": "finish", "summary": str}
    """
    kwargs = _build_completion_kwargs(
        model, messages, temperature=temperature, max_tokens=max_tokens)
    kwargs["tools"] = SUPERVISOR_TOOLS
    try:
        resp = _create_with_fallback(model.client, kwargs,
                                     force_disable_thinking=True)
    except Exception:
        return None
    msg = getattr(resp, "message", None) or resp
    tcs = getattr(msg, "tool_calls", None) or []
    for tc in tcs:
        fn = getattr(tc, "function", None)
        if not fn:
            continue
        name = getattr(fn, "name", "")
        raw = getattr(fn, "arguments", "{}")
        try:
            args = json.loads(raw) if isinstance(raw, str) else (raw or {})
        except (json.JSONDecodeError, TypeError):
            args = {}
        if name == "finish":
            return {"action": "finish", "summary": str(args.get("summary", ""))}
        if name == "plan":
            return {"action": "plan", "dispatch": args.get("dispatch") or []}
    # 没调工具：把正文当 summary 收尾
    content = getattr(msg, "content", None) or ""
    if content.strip():
        return {"action": "finish", "summary": content.strip()}
    return None


# ===================== worker 执行（复用 run_agent_loop） =====================
def _run_worker(bb: Blackboard, task: dict, task_index: int, *,
                base_messages: list[dict], model, config: dict | None,
                temperature: float | None, max_tokens: int | None,
                stop_event, task_stops: dict | None, sse: Callable,
                bash_cfg: dict | None, cwd: str | None,
                skills_ctx: dict | None, history_folder: str | None,
                sub_tools: list[dict] | None, request_id: str | None,
                goal: str, split_records: list | None) -> str:
    """跑一个 worker（独立 agent loop + 真实工具集），结果写回黑板。返回最终文本。"""
    tid = task["id"]
    te = threading.Event()
    if task_stops is not None:
        task_stops[task_index] = te
    sub_msg_id = str(uuid.uuid4())
    sub_user_id = str(uuid.uuid4())

    bb.event("worker:" + tid, "start", task.get("instruction", ""))
    bb.upsert_task(tid, status="running")

    # 子任务痕迹落盘（与 run_subtasks 同构：按轮分组，节流写）
    sub_rounds: dict[int, dict] = {}
    pending_reasoning: list[tuple[int, str]] = []
    last_hist_write = [0.0]

    def _sub_round_slot(r: int) -> dict:
        return sub_rounds.setdefault(r, {"round": r, "reasoning": "", "tools": []})

    def _flush_reasoning(force: bool = False) -> None:
        if not history_folder or not pending_reasoning:
            return
        now = time.monotonic()
        if force or now - last_hist_write[0] >= 0.4:
            last_hist_write[0] = now
            delta_all = "".join(t for _, t in pending_reasoning)
            for r, t in pending_reasoning:
                _sub_round_slot(r)["reasoning"] += t
            pending_reasoning.clear()
            save_agent_history(history_folder, sub_msg_id, {
                "reasoning_delta": delta_all,
                "rounds": [_sub_round_slot(k) for k in sorted(sub_rounds)],
            })

    def sub_sse(obj: dict) -> None:
        o = dict(obj)
        if o.get("type") == "reasoning" and history_folder:
            pending_reasoning.append((max(1, int(o.get("round") or 1)),
                                      o.get("text", "")))
            _flush_reasoning()
        sse(o)

    # 下发 task_start（前端分栏渲染，task_index 必带）
    sse({"type": "task_start", "index": task_index, "task_index": task_index,
         "group": 0, "msg_id": sub_msg_id, "user_msg_id": sub_user_id,
         "task": {"title": task.get("title") or tid,
                  "instruction": task.get("instruction", "")}})

    # 组装子任务上下文：系统提示 + 最近 2 条 + 总目标背景 + 依赖结果 + 本条指令
    sys_msgs = [m for m in base_messages
                if isinstance(m, dict) and m.get("role") == "system"]
    recent = [m for m in base_messages
              if isinstance(m, dict) and m.get("role") != "system"][-2:]
    sub_messages = list(sys_msgs) + list(recent)
    if goal:
        sub_messages.append({"role": "user",
            "content": ("【总目标（背景）】" + goal +
                        "\n（仅说明任务由来，只完成下面的子任务指令。）"),
            "include_in_context": True})
    # 把黑板上已 done 的依赖任务结果作为上下文喂给 worker（依赖编排的关键）
    snap = bb.snapshot()
    done_lines = []
    for d in task.get("depends_on") or []:
        dt = snap["tasks"].get(d)
        if dt and dt.get("status") == "done" and dt.get("result"):
            done_lines.append("- [" + d + "] " + str(dt.get("title") or d)
                              + "：" + str(dt["result"])[:800])
    if done_lines:
        sub_messages.append({"role": "user",
            "content": "【依赖任务的结果（可参考）】\n" + "\n".join(done_lines),
            "include_in_context": True})
    sub_messages.append({"role": "user", "content": task.get("instruction", ""),
                         "include_in_context": True})

    content = ""
    sub_meta: dict = {}
    try:
        content = run_agent_loop(
            sub_messages, config=config, temperature=temperature,
            max_tokens=max_tokens, max_rounds=DEFAULT_MAX_ROUNDS,
            stop_event=te, sse=sub_sse, tools=sub_tools, bash_cfg=bash_cfg,
            skills_ctx=skills_ctx, cwd=cwd, model=model,
            request_id=request_id, task_index=task_index,
            result_meta=sub_meta) or ""
    except Exception as e:  # noqa: BLE001
        content = ""
        sse({"type": "error", "task_index": task_index,
             "message": "子任务执行失败：" + str(e)})
    _flush_reasoning(force=True)

    stopped = bool(te.is_set())
    if stopped:
        bb.upsert_task(tid, status="aborted", result=content or None)
        bb.event("worker:" + tid, "aborted", "用户停止")
    elif content:
        bb.upsert_task(tid, status="done", result=content)
        bb.event("worker:" + tid, "done", content[:120])
    else:
        bb.upsert_task(tid, status="error", error="无输出")
        bb.event("worker:" + tid, "error", "no output")

    if split_records is not None:
        split_records.append({
            "index": task_index, "user_msg_id": sub_user_id, "msg_id": sub_msg_id,
            "title": task.get("title") or tid, "instruction": task.get("instruction", ""),
            "group": 0, "content": content, "stopped": stopped})
    sse({"type": "task_done", "index": task_index, "task_index": task_index,
         "content": content, "stopped": stopped,
         "truncated": bool(sub_meta.get("truncated"))})
    return content


# ===================== 主入口：supervisor 循环 =====================
def run_orchestration(
    goal: str, *,
    base_messages: list[dict], model, config: dict[str, Any] | None,
    temperature: float | None, max_tokens: int | None,
    stop_event, task_stops: dict[int, threading.Event] | None,
    sse: Callable[[dict], None], bash_cfg: dict | None, cwd: str | None,
    skills_ctx: dict | None = None, history_folder: str | None = None,
    sub_tools: list[dict] | None = None, request_id: str | None = None,
    split_records: list[dict] | None = None,
    max_waves: int = 5, max_workers: int = 4,
) -> dict:
    """Supervisor-Worker 编排主循环。返回回喂父级模型的工具结果 dict。

    返回：{"ok": bool, "waves": n, "status": "done|aborted|exhausted",
           "tasks": [{id,title,status,result}], "summary": str, "note": str}
    """
    goal = (goal or "").strip()
    if not goal:
        return {"ok": False, "error": "orchestrate 需要非空的 goal（总目标）"}
    max_waves = max(1, min(int(max_waves or 5), MAX_WAVES_CAP))
    max_workers = max(1, min(int(max_workers or 4), MAX_WORKERS_CAP))

    # 黑板落盘位置（无 history_folder 时退到模块临时目录，不阻断功能）
    if history_folder:
        rid = request_id or str(uuid.uuid4())
        bb_path = os.path.join(history_folder, "orchestration", rid + ".json")
    else:
        bb_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               "_orch_bb", "tmp.json")
    bb = Blackboard(bb_path)

    sse({"type": "orch_start", "goal": goal, "max_waves": max_waves,
         "max_workers": max_workers, "bb_path": bb_path})

    sup_messages = [
        {"role": "system", "content": SUPERVISOR_SYSTEM},
        {"role": "user", "content": "总目标：\n" + goal},
    ]
    next_index = 0
    waves_used = 0
    final_summary = ""
    status = "exhausted"

    for wave in range(1, max_waves + 1):
        if stop_event is not None and stop_event.is_set():
            status = "aborted"
            break
        waves_used = wave
        snap = bb.snapshot()
        # 给 supervisor 看黑板快照（任务状态 + 结果，截断防超长）
        snap_view = {"status": snap["status"], "tasks": {}}
        for tid, t in snap["tasks"].items():
            snap_view["tasks"][tid] = {
                "title": t.get("title"), "status": t.get("status"),
                "result": (str(t.get("result"))[:600]
                           if t.get("result") else None),
                "error": t.get("error")}
        sup_messages.append({"role": "user",
            "content": ("第 " + str(wave) + " 轮规划。黑板快照：\n"
                        + json.dumps(snap_view, ensure_ascii=False))})
        decision = _supervisor_call(model, sup_messages,
                                    temperature=temperature)
        if decision is None:
            bb.event("supervisor", "error", "第 " + str(wave) + " 轮规划调用失败")
            status = "aborted"
            break

        if decision["action"] == "finish":
            final_summary = decision["summary"]
            status = "done"
            bb.set_status("done", final_summary)
            sse({"type": "orch_wave", "wave": wave, "action": "finish",
                 "summary": final_summary})
            break

        # plan：筛选可派任务（依赖已 done 且未重复）
        dispatch = decision.get("dispatch") or []
        ready = []
        for t in dispatch:
            if not isinstance(t, dict):
                continue
            tid = str(t.get("id") or "").strip()
            if not tid or tid in snap["tasks"]:
                continue  # 重复派
            deps = [str(d) for d in (t.get("depends_on") or [])]
            if all(snap["tasks"].get(d, {}).get("status") == "done"
                   for d in deps):
                ready.append({"id": tid,
                              "title": str(t.get("title") or tid),
                              "instruction": str(t.get("instruction") or ""),
                              "depends_on": deps})
        if not ready:
            bb.event("supervisor", "warn", "第 " + str(wave) + " 轮无可派任务")
            sse({"type": "orch_wave", "wave": wave, "action": "plan",
                 "dispatch": [], "note": "无可派任务（依赖未满足或重复）"})
            continue

        # 登记任务到黑板
        for t in ready:
            bb.upsert_task(t["id"], title=t["title"],
                           instruction=t["instruction"],
                           depends_on=t["depends_on"], status="pending")
        sse({"type": "orch_wave", "wave": wave, "action": "plan",
             "dispatch": [{"id": t["id"], "title": t["title"]} for t in ready]})

        # 并行跑本波 worker（上限 max_workers，其余留到下一波）
        wave_tasks = ready[:max_workers]

        def _go(t, idx):
            _run_worker(bb, t, idx, base_messages=base_messages, model=model,
                        config=config, temperature=temperature,
                        max_tokens=max_tokens, stop_event=stop_event,
                        task_stops=task_stops, sse=sse, bash_cfg=bash_cfg,
                        cwd=cwd, skills_ctx=skills_ctx,
                        history_folder=history_folder, sub_tools=sub_tools,
                        request_id=request_id, goal=goal,
                        split_records=split_records)

        threads = []
        for t in wave_tasks:
            idx = next_index
            next_index += 1
            th = threading.Thread(target=_go, args=(t, idx), daemon=True)
            th.start()
            threads.append(th)
        for th in threads:
            th.join()

    # 汇总黑板最终状态
    final_snap = bb.snapshot()
    tasks_view = []
    for tid, t in final_snap["tasks"].items():
        tasks_view.append({"id": tid, "title": t.get("title"),
                           "status": t.get("status"),
                           "result": (str(t.get("result"))[:800]
                                      if t.get("result") else None)})
    if not final_summary:
        # supervisor 没显式 finish：用黑板上 done 任务结果兜底
        done = ["- [" + t["id"] + "] " + str(t["title"]) + "：" + str(t["result"])
                for t in tasks_view if t["status"] == "done" and t["result"]]
        final_summary = ("编排完成。各子任务结果：\n" + "\n".join(done)
                         if done else "编排结束（无已完成子任务）。")
    if status == "aborted":
        bb.set_status("aborted")
    sse({"type": "orch_done", "status": status, "waves": waves_used,
         "summary": final_summary, "bb_path": bb_path})

    return {
        "ok": status in ("done", "exhausted"),
        "waves": waves_used, "status": status,
        "tasks": tasks_view, "summary": final_summary,
        "note": ("以上为多 agent 编排的最终结果与黑板任务状态。"
                 "请基于 summary 与 tasks 直接回答用户，不要再调用 orchestrate。"),
    }
