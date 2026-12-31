"""定时任务（Scheduler）：让 agent 能"自己醒来"——到点向目标会话注入指令，跑一轮完整 agent 回合。

缓存铁律（与 steering / context_manager 一致）：

* 触发消息作为普通 role=user 消息（稳定 id ``job:<job_id>:<ts>``）追加进会话消息列表，
  走既有 L0/L1/L2 上下文管线——代价与用户手动发一条消息完全等价，绝不改写历史前缀。
* 本模块不注入任何提示词文本：schedule_task 工具指南随工具清单冻结在 L3
  （L3 变化只影响新会话，既有会话由 compute_identity 冻结），因此定时任务的
  开关不会让任何历史会话的 KV 前缀失效。
* 触发在后台线程里跑完整 agent 回合（权限 / 审批 / stall / 痕迹全部继承
  现有 agent_loop），结果经 /api/events SSE 总线推给前端（job_done 事件）；
  前端未连接时结果落在 job 记录里，用户通过 GET /api/jobs 回看。

持久化：``<工作空间>/.dsone/jobs.json``（工作空间级；job 绑定工作空间 + 会话）。
调度器为进程级单例（scheduler_mod.scheduler），不绑定任何工作空间。
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from datetime import datetime, timedelta
from typing import Any, Callable

JOBS_FILE = "jobs.json"

# 任务级通知渠道：feishu 已实现（notify.py）；wechat 预留，
# 实现渠道后在此登记即可被前端表单/工具入参/落盘校验共用。
NOTIFY_PROVIDERS = ("feishu", "wechat")

# 渠道配置字段白名单（前端表单、工具入参、jobs.json 落盘共用同一份）
NOTIFY_FIELDS = {
    "feishu": ("enabled", "app_id", "app_secret", "open_id", "base_url"),
    "wechat": ("enabled", "webhook", "secret"),
}

# 5 字段 cron：分 时 日 月 周（周 0-6，0=周日；兼容 7=周日）
_CRON_RE = re.compile(r"^\s*(\S+)\s+(\S+)\s+(\S+)\s+(\S+)\s+(\S+)\s*$")

# 字段解析结果哨兵：_ANY = 任意值
_ANY = "any"


def _now() -> datetime:
    return datetime.now()


def _parse_field(field: str, lo: int, hi: int):
    """解析 cron 单个字段：返回 _ANY / frozenset / None（非法）。

    支持 * , - / 与数字；带步长的单值按 Vixie 语义展开（5/2 = 5,7,9…）。
    """
    if field == "*":
        return _ANY
    vals: set[int] = set()
    for part in field.split(","):
        part = part.strip()
        if not part:
            return None
        step = 1
        if "/" in part:
            base, sep, step_s = part.partition("/")
            if not step_s.isdigit() or int(step_s) < 1:
                return None
            step = int(step_s)
        else:
            base = part
        if base == "*":
            start, end = lo, hi
        elif "-" in base:
            a, _, b = base.partition("-")
            if not (a.isdigit() and b.isdigit()):
                return None
            a, b = int(a), int(b)
            if not (lo <= a <= b <= hi):
                return None
            start, end = a, b
        else:
            if not base.isdigit() or not (lo <= int(base) <= hi):
                return None
            start, end = int(base), hi
        vals.update(range(start, end + 1, step))
    return frozenset(vals)


def parse_cron(expr: str) -> dict | None:
    """解析 5 字段 cron 表达式；非法返回 None。

    返回 {"minute","hour","dom","month","dow"}，每个为 _ANY 或 frozenset。
    """
    m = _CRON_RE.match(expr or "")
    if not m:
        return None
    f_min, f_hour, f_dom, f_month, f_dow = m.groups()
    out = {
        "minute": _parse_field(f_min, 0, 59),
        "hour": _parse_field(f_hour, 0, 23),
        "dom": _parse_field(f_dom, 1, 31),
        "month": _parse_field(f_month, 1, 12),
        "dow": _parse_field(f_dow, 0, 7),
    }
    if any(v is None for v in out.values()):
        return None
    if out["dow"] != _ANY:
        # 7 归一为 0（周日）
        out["dow"] = frozenset(0 if v == 7 else v for v in out["dow"])
    return out


def _matches(spec: dict, dt: datetime) -> bool:
    def ok(val: int, field) -> bool:
        return field == _ANY or val in field

    dom_ok = ok(dt.day, spec["dom"])
    dow_ok = ok((dt.weekday() + 1) % 7, spec["dow"])   # Monday=0 → 周日=0
    # Vixie 语义：dom 与 dow 同时受限时取 OR
    if spec["dom"] != _ANY and spec["dow"] != _ANY:
        day_ok = dom_ok or dow_ok
    else:
        day_ok = dom_ok and dow_ok
    return (ok(dt.minute, spec["minute"]) and ok(dt.hour, spec["hour"])
            and ok(dt.month, spec["month"]) and day_ok)


def next_fire(spec: dict, after: datetime) -> datetime | None:
    """严格晚于 after 的下一个触发时刻（分钟粒度）；366 天内无则 None。"""
    t = after.replace(second=0, microsecond=0) + timedelta(minutes=1)
    for _ in range(366 * 24 * 60):
        if _matches(spec, t):
            return t
        t += timedelta(minutes=1)
    return None


# ----------------------- jobs.json 持久化 -----------------------

def normalize_notify_cfg(raw) -> dict:
    """把任意来源（前端/工具/旧数据）的 notify 段归一化为落盘结构。

    只保留 NOTIFY_PROVIDERS 里已知渠道的白名单字段；未知渠道/字段丢弃，
    保证 jobs.json 结构稳定、前端渲染不炸。
    """
    out: dict = {}
    if not isinstance(raw, dict):
        return out
    for prov in NOTIFY_PROVIDERS:
        sub = raw.get(prov)
        if not isinstance(sub, dict):
            continue
        clean = {}
        for k in NOTIFY_FIELDS[prov]:
            v = sub.get(k)
            if k == "enabled":
                clean[k] = bool(v)
            else:
                v = str(v or "").strip()
                if v:
                    clean[k] = v
        if clean:
            out[prov] = clean
    return out


def _jobs_path(ws_root: str) -> str:
    return os.path.join(ws_root, ".dsone", JOBS_FILE)


# jobs.json 的「读-改-写」并发保护（2026-12-30 会话隔离改造）：
# 旧版 save_jobs 只靠 os.replace 保证单文件原子性，但「load→改→save」整段
# 没有锁——agent 的 schedule_task 工具线程、调度器触发线程、面板请求线程
# 同时改同一个工作空间的任务时会互相覆盖（丢任务 / 丢 last_run）。
# 锁按工作空间分配，不同工作空间互不阻塞；RLock 允许同线程嵌套（如
# _update_job 内部再调 save_jobs）。
_jobs_locks: dict[str, threading.RLock] = {}
_jobs_locks_guard = threading.Lock()


def _jobs_lock(ws_root: str) -> threading.RLock:
    key = os.path.normcase(os.path.abspath(str(ws_root or "")))
    with _jobs_locks_guard:
        lock = _jobs_locks.get(key)
        if lock is None:
            lock = threading.RLock()
            _jobs_locks[key] = lock
        return lock


def load_jobs(ws_root: str) -> list[dict]:
    with _jobs_lock(ws_root):
        try:
            with open(_jobs_path(ws_root), "r", encoding="utf-8") as f:
                obj = json.load(f)
            jobs = obj.get("jobs") if isinstance(obj, dict) else None
            if not isinstance(jobs, list):
                return []
            return [j for j in jobs if isinstance(j, dict) and j.get("id")]
        except (OSError, ValueError):
            return []


def save_jobs(ws_root: str, jobs: list[dict]) -> None:
    with _jobs_lock(ws_root):
        path = _jobs_path(ws_root)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        # 顶层 notify = 工作空间默认通知（面板「工作空间默认通知」卡），任务增删时保留
        ws_notify = load_ws_notify(ws_root)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"version": 1,
                       "updated_at": _now().isoformat(timespec="seconds"),
                       "notify": ws_notify,
                       "jobs": jobs}, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)


def load_ws_notify(ws_root: str) -> dict:
    """读工作空间默认通知（jobs.json 顶层 notify）；无文件/无字段返回 {}。"""
    with _jobs_lock(ws_root):
        try:
            with open(_jobs_path(ws_root), "r", encoding="utf-8") as f:
                obj = json.load(f)
            if isinstance(obj, dict):
                return normalize_notify_cfg(obj.get("notify"))
        except (OSError, ValueError):
            pass
        return {}


def save_ws_notify(ws_root: str, notify: dict) -> dict:
    """写工作空间默认通知（jobs.json 顶层 notify），保留 jobs 段。"""
    with _jobs_lock(ws_root):
        path = _jobs_path(ws_root)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        obj = {"version": 1, "jobs": []}
        try:
            with open(path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                obj = loaded
        except (OSError, ValueError):
            pass
        obj["notify"] = normalize_notify_cfg(notify)
        if not isinstance(obj.get("jobs"), list):
            obj["jobs"] = []
        obj["updated_at"] = _now().isoformat(timespec="seconds")
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
        return obj["notify"]


def merge_notify_layers(*layers) -> dict:
    """按顺序合并多层 notify（后层覆盖前层，渠道内逐字段）。

    用于 全局 config.json < 工作空间默认 < 任务级 的回落链；
    结果直接作为 notify._merge_cfg 的 override 传入。
    """
    out: dict = {}
    for layer in layers:
        if not isinstance(layer, dict):
            continue
        for prov in NOTIFY_PROVIDERS:
            sub = layer.get(prov)
            if not isinstance(sub, dict):
                continue
            out.setdefault(prov, {}).update(sub)
    return out


def _update_job(ws_root: str, job_id: str, **fields) -> dict | None:
    # 整段「读-改-写」持锁：避免与并发的 save_jobs / _remove_job 互相覆盖
    # （调度器触发线程写 last_run/last_result 时，面板/agent 可能正在改任务）。
    with _jobs_lock(ws_root):
        jobs = load_jobs(ws_root)
        hit = None
        for j in jobs:
            if j.get("id") == job_id:
                j.update(fields)
                hit = j
        if hit is None:
            return None
        save_jobs(ws_root, jobs)
        return hit


def _remove_job(ws_root: str, job_id: str) -> bool:
    with _jobs_lock(ws_root):
        jobs = load_jobs(ws_root)
        kept = [j for j in jobs if j.get("id") != job_id]
        if len(kept) == len(jobs):
            return False
        save_jobs(ws_root, kept)
        return True


# ----------------------- 调度器 -----------------------

class Scheduler:
    """进程级单例：扫描全部已登记工作空间的 jobs，到点触发。

    触发线程是 daemon；fire 时调用 server 注入的 runner（run_job），
    本模块不 import agent 执行链（避免循环依赖）。
    """

    SCAN_INTERVAL = 20.0   # 扫描周期（秒）；cron 精度为分钟级，足够

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._ws: dict[str, dict[str, dict]] = {}        # ws_root -> {job_id: job}
        self._next: dict[str, dict[str, datetime]] = {}  # ws_root -> {job_id: 下次触发}
        self._running: dict[str, dict[str, str]] = {}    # ws_root -> {job_id: 在途 req_id}
        self._runner: Callable[[str, dict], dict] | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()

    def set_runner(self, fn: Callable[[str, dict], dict]) -> None:
        self._runner = fn

    def start(self) -> None:
        with self._lock:
            if self._thread is not None:
                return
            self._thread = threading.Thread(target=self._loop,
                                            name="dsone-scheduler", daemon=True)
            self._thread.start()
            print(f"[scheduler] 定时任务调度器已启动（扫描周期 {self.SCAN_INTERVAL:.0f}s）")

    def stop(self) -> None:
        self._stop.set()

    # ---------- 工作空间登记 / 重排 ----------

    def register_workspace(self, ws_root: str) -> int:
        """登记一个工作空间并计算各启用 job 的下次触发时间；返回启用数。"""
        ws_root = os.path.abspath(ws_root)
        jobs = load_jobs(ws_root)
        for j in jobs:
            j["notify"] = normalize_notify_cfg(j.get("notify"))
        with self._lock:
            self._ws[ws_root] = {j["id"]: j for j in jobs}
            self._next[ws_root] = {}
            self._running[ws_root] = {}
        n = 0
        for j in jobs:
            if j.get("enabled"):
                self._reschedule(ws_root, j["id"], _now())
                n += 1
        return n

    def _reschedule(self, ws_root: str, job_id: str, now: datetime) -> None:
        with self._lock:
            job = (self._ws.get(ws_root) or {}).get(job_id)
            if job is None:
                return
        job["notify"] = normalize_notify_cfg(job.get("notify"))
        if job.get("type") == "cron":
            spec = parse_cron(job.get("cron") or "")
            if spec is None:
                _update_job(ws_root, job_id,
                            last_error="cron 表达式无效: " + str(job.get("cron")))
                with self._lock:
                    self._next[ws_root].pop(job_id, None)
                return
            t = next_fire(spec, now)
        else:
            every = int(job.get("every_seconds") or 0)
            if every < 10:
                _update_job(ws_root, job_id, last_error="间隔至少 10 秒")
                with self._lock:
                    self._next[ws_root].pop(job_id, None)
                return
            t = now + timedelta(seconds=every)
        with self._lock:
            self._next[ws_root][job_id] = t or now

    def refresh_job(self, ws_root: str, job_id: str) -> None:
        """job 变更后重排（启用/禁用/改表达式/改间隔/改通知都走这里）。

        从磁盘重载 job：agent 经 schedule_task 工具改的字段不会进内存缓存，
        只读内存会导致面板改完不生效。
        """
        ws_root = os.path.abspath(ws_root)
        disk = next((j for j in load_jobs(ws_root) if j.get("id") == job_id), None)
        if disk is None:
            return
        disk["notify"] = normalize_notify_cfg(disk.get("notify"))
        with self._lock:
            self._ws.setdefault(ws_root, {})[job_id] = disk
            job = self._ws[ws_root][job_id]
        if job is None:
            return
        if job.get("enabled"):
            self._reschedule(ws_root, job_id, _now())
        else:
            with self._lock:
                self._next[ws_root].pop(job_id, None)

    def bind_session(self, ws_root: str, job_id: str, session_id: str) -> None:
        """把 job 绑定到指定会话（首次触发自动建会话后回写用）。

        内存对象与 jobs.json 双写：scheduler 的 _ws 缓存不从磁盘重载，
        只改磁盘会导致后续触发仍用旧 session 值。
        """
        ws_root = os.path.abspath(ws_root)
        with self._lock:
            job = (self._ws.get(ws_root) or {}).get(job_id)
            if job is None:
                return
            job["session"] = session_id
        _update_job(ws_root, job_id, session=session_id)

    def forget_job(self, ws_root: str, job_id: str) -> None:
        ws_root = os.path.abspath(ws_root)
        with self._lock:
            self._ws[ws_root].pop(job_id, None)
            self._next[ws_root].pop(job_id, None)
            self._running[ws_root].pop(job_id, None)

    def status(self, ws_root: str) -> dict:
        """各 job 的 {next 触发时间, 在途 req_id}（/api/jobs 面板展示用）。"""
        ws_root = os.path.abspath(ws_root)
        with self._lock:
            nxt = dict(self._next.get(ws_root) or {})
            run = dict(self._running.get(ws_root) or {})
            ids = list((self._ws.get(ws_root) or {}).keys())
        return {
            jid: {"next": nxt[jid].isoformat(timespec="seconds")
                  if nxt.get(jid) else "",
                  "running": run.get(jid) or ""}
            for jid in ids
        }

    def is_running(self, ws_root: str, job_id: str) -> bool:
        with self._lock:
            return (ws_root in self._running
                    and job_id in self._running[ws_root])

    def _mark_running(self, ws_root: str, job_id: str, req_id: str) -> None:
        with self._lock:
            self._running.setdefault(ws_root, {})[job_id] = req_id

    def _clear_running(self, ws_root: str, job_id: str) -> None:
        with self._lock:
            (self._running.get(ws_root) or {}).pop(job_id, None)

    # ---------- 主循环 ----------

    def _loop(self) -> None:
        while not self._stop.wait(self.SCAN_INTERVAL):
            now = _now()
            due: list[tuple[str, dict]] = []
            with self._lock:
                for ws_root, nxt in list(self._next.items()):
                    for job_id, t in list(nxt.items()):
                        if t <= now:
                            job = (self._ws.get(ws_root) or {}).get(job_id)
                            if job is not None and job.get("enabled") \
                                    and job_id not in self._running.get(ws_root, {}):
                                due.append((ws_root, job))
            for ws_root, job in due:
                self._fire(ws_root, job)

    def _fire(self, ws_root: str, job: dict) -> None:
        job_id = job["id"]
        req_id = "job-" + uuid.uuid4().hex[:12]
        self._mark_running(ws_root, job_id, req_id)
        _update_job(ws_root, job_id, last_run=_now().isoformat(timespec="seconds"))
        try:
            runner = self._runner
            if runner is None:
                _update_job(ws_root, job_id,
                            last_error="调度器尚未就绪（runner 未注入）")
                return
            result = runner(ws_root, job)
            _update_job(ws_root, job_id,
                        last_result=str(result.get("result") or "")[:2000],
                        last_error=None)
        except Exception as e:
            _update_job(ws_root, job_id, last_error=f"{type(e).__name__}: {e}")
        finally:
            self._clear_running(ws_root, job_id)
            self.refresh_job(ws_root, job_id)


# 进程级单例（server 启动时 start()，并注入 runner）
scheduler = Scheduler()
