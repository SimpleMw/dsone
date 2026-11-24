#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""KVMem / Radiance 长上下文阶梯压测：逐级把 prompt 推到 256K，观察后端是否存活。

直接打 5757 的 OpenAI 兼容接口，绕过 dsone，变量最少。每步记录：
真实 prompt_tokens、prefill 速度、usage 缓存命中、系统提交内存水位、
后端进程 Private bytes、/health 存活状态。任一步失败即停止并落盘报告。

注意：这是压力测试，可能真的把后端打挂。脚本自带提交内存护栏
（剩余额度低于 --min-free-commit-gib 时提前中止），避免把整机搞崩。

用法：
  # 只看探测到的配置与计划，不发请求
  python scripts/bench_256k_context.py --dry-run

  # 阶梯推到 256K（独立前缀，全量 prefill）
  python scripts/bench_256k_context.py --report scripts/bench_256k_report.json

  # 复现真实长会话（固定前缀逐步追加，触发 SESSION_FORK 累积）
  python scripts/bench_256k_context.py --mode session --steps 8192,32768,65536,131072,262144

  # 自定义阶梯 / 关闭护栏（不推荐）
  python scripts/bench_256k_context.py --steps 65536,131072,258048 --min-free-commit-gib 0
"""

import argparse
import ctypes
import ctypes.wintypes as wt
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta

# 127.0.0.1 必须绕开系统代理；Node/curl/urllib 都会被代理环境变量影响
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

# 一个 49 字符 / 11 token 的重复单元（用 /tokenize 实测过）
UNIT = "The quick brown fox jumps over the lazy dog. "
UNIT_TOKENS = 11
DEFAULT_STEPS = "8192,16384,32768,65536,98304,131072,163840,196608,229376,253952,256000"
SERVICE_LOG = r"D:\ai\kvmem-v0.19.rad1-radiance-windows-x64-gfx1201\build\local-console\service.log"


# ---------- Windows 内存水位（只用标准库 ctypes） ----------

class PERFORMANCE_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("cb", ctypes.c_size_t),
        ("CommitTotal", ctypes.c_size_t),
        ("CommitLimit", ctypes.c_size_t),
        ("CommitPeak", ctypes.c_size_t),
        ("PhysicalTotal", ctypes.c_size_t),
        ("PhysicalAvailable", ctypes.c_size_t),
        ("SystemCache", ctypes.c_size_t),
        ("KernelTotal", ctypes.c_size_t),
        ("KernelPaged", ctypes.c_size_t),
        ("KernelNonpaged", ctypes.c_size_t),
        ("PageSize", ctypes.c_size_t),
        ("HandleCount", ctypes.c_size_t),
        ("ProcessCount", ctypes.c_size_t),
        ("ThreadCount", ctypes.c_size_t),
    ]


class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("cb", wt.DWORD),
        ("PageFaultCount", wt.DWORD),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
        ("PrivateUsage", ctypes.c_size_t),
    ]


GIB = 1024.0 ** 3


def commit_state():
    """返回 (提交上限 GiB, 已提交 GiB, 剩余额度 GiB, 物理内存 GiB)。"""
    try:
        pi = PERFORMANCE_INFORMATION()
        pi.cb = ctypes.sizeof(pi)
        ok = ctypes.windll.psapi.GetPerformanceInfo(ctypes.byref(pi), pi.cb)
        if not ok:
            return None
        page = float(pi.PageSize)
        limit = pi.CommitLimit * page / GIB
        used = pi.CommitTotal * page / GIB
        phys = pi.PhysicalTotal * page / GIB
        return (round(limit, 2), round(used, 2), round(limit - used, 2), round(phys, 2))
    except Exception:
        return None


def process_private_gib(pid):
    """指定进程的 PrivateUsage（提交内存），失败返回 None。"""
    if not pid:
        return None
    try:
        PROCESS_QUERY_INFORMATION = 0x0400
        PROCESS_VM_READ = 0x0010
        h = ctypes.windll.kernel32.OpenProcess(
            PROCESS_QUERY_INFORMATION | PROCESS_VM_READ, False, pid)
        if not h:
            return None
        try:
            pmc = PROCESS_MEMORY_COUNTERS()
            pmc.cb = ctypes.sizeof(pmc)
            ok = ctypes.windll.psapi.GetProcessMemoryInfo(
                h, ctypes.byref(pmc), pmc.cb)
            return round(pmc.PrivateUsage / GIB, 2) if ok else None
        finally:
            ctypes.windll.kernel32.CloseHandle(h)
    except Exception:
        return None


def backend_process():
    """拿到 5757 后端进程的 (pid, 命令行)，用于确认真实生效参数。"""
    ps = (
        "$p = Get-CimInstance Win32_Process | "
        "Where-Object { $_.Name -like '*radiance*kvmem*' -or "
        "($_.CommandLine -match '5757' -and $_.Name -match 'kvmem|llama') } | "
        "Select-Object -First 1; "
        "if ($p) { \"$($p.ProcessId)|$($p.CommandLine)\" }"
    )
    try:
        out = subprocess.check_output(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
            text=True, timeout=20, stderr=subprocess.DEVNULL).strip()
        if "|" in out:
            pid, cmd = out.split("|", 1)
            return int(pid.strip()), cmd.strip()
    except Exception:
        pass
    return None, None


def collect_crash_events(minutes=10):
    """服务死亡时抓 Event 2004（资源耗尽）与 Application Error 1000。"""
    ps = (
        "$since = (Get-Date).AddMinutes(-%d); "
        "$a = Get-WinEvent -FilterHashtable @{LogName='System'; Id=2004; "
        "StartTime=$since} -ErrorAction SilentlyContinue | "
        "Select-Object -First 5 -ExpandProperty TimeCreated; "
        "$b = Get-WinEvent -FilterHashtable @{LogName='Application'; Id=1000; "
        "StartTime=$since} -ErrorAction SilentlyContinue | "
        "Where-Object { $_.Message -match 'radiance|kvmem' } | "
        "Select-Object -First 5 -ExpandProperty TimeCreated; "
        "(@($a) + @($b)) | ForEach-Object { $_.ToString('yyyy-MM-dd HH:mm:ss') }"
    ) % minutes
    try:
        out = subprocess.check_output(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
            text=True, timeout=30, stderr=subprocess.DEVNULL)
        return [x.strip() for x in out.splitlines() if x.strip()]
    except Exception:
        return []


# ---------- 后端接口 ----------

def http_json(method, url, payload=None, timeout=10):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        url, data=data, method=method,
        headers={"Content-Type": "application/json"})
    with OPENER.open(req, timeout=timeout) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def get_props(base):
    try:
        _, d = http_json("GET", base + "/props", timeout=10)
        return {
            "n_ctx": (d.get("default_generation_settings") or {}).get("n_ctx"),
            "total_slots": d.get("total_slots"),
            "model": d.get("model_alias"),
            "build": d.get("build_info"),
        }
    except Exception as e:
        return {"error": str(e)}


def health(base):
    try:
        status, _ = http_json("GET", base + "/health", timeout=5)
        return status == 200
    except Exception:
        return False


def calibrate_unit_tokens(base):
    """实测重复单元的平均 token 数。

    单次 tokenize 是 11 token，但连续重复时 "dog. The" 之类跨边界会合并，
    实测约 10.2 token/单元。不校准会让目标长度系统性偏低约 9%。
    """
    probe = UNIT * 200
    try:
        _, d = http_json("POST", base + "/tokenize",
                         {"content": probe, "add_special": False}, timeout=30)
        cnt = d.get("count")
        if isinstance(cnt, int) and cnt > 0:
            return cnt / 200.0
    except Exception:
        pass
    return float(UNIT_TOKENS)


def build_prompt(target_tokens, mode, nonce, unit_tokens):
    """按校准后的 unit_tokens 外推构造文本；真实值以 usage.prompt_tokens 为准。"""
    if mode == "session":
        # 固定前缀：让 KVMem 的 128-token 块 LCP 命中，模拟长会话只追加不重写
        head = "[bench session prefix 2026-11-19 fixed] "
    else:
        # 每步唯一前缀：强制全量 prefill，测单次长度极限
        head = "[bench run %s target %d nonce %s] " % (nonce, target_tokens, nonce)
    # 头部约占 20 token，扣掉以免顶到窗口上限
    body_repeat = max(1, int((target_tokens - 20) / unit_tokens))
    return head + UNIT * body_repeat


def service_log_budget(path):
    """从当前启动日志里读 KVMEM_STORAGE / POOL_LIMIT，确认降压是否真的生效。"""
    out = {}
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if "KVMEM_STORAGE" in line or "KVMEM_POOL_LIMIT" in line:
                    for kv in line.replace(",", " ").split():
                        if "=" in kv:
                            k, v = kv.split("=", 1)
                            out[k.strip()] = v.strip()
    except Exception as e:
        out["error"] = str(e)
    return out


# ---------- 主流程 ----------

def main():
    ap = argparse.ArgumentParser(description="KVMem 256K 上下文阶梯压测")
    ap.add_argument("--base-url", default="http://127.0.0.1:5757")
    ap.add_argument("--model", default="qwen3.8-27b")
    ap.add_argument("--steps", default=DEFAULT_STEPS, help="逗号分隔的目标 prompt token 数")
    ap.add_argument("--mode", choices=("ramp", "session"), default="ramp",
                    help="ramp=每步独立前缀全量 prefill；session=固定前缀累积，复现长会话")
    ap.add_argument("--max-tokens", type=int, default=8, help="每步生成 token 数，尽量小")
    ap.add_argument("--step-timeout", type=float, default=900, help="单步超时秒数")
    ap.add_argument("--min-free-commit-gib", type=float, default=3.0,
                    help="剩余提交额度低于此值自动中止；0 = 关闭护栏")
    ap.add_argument("--pause", type=float, default=3.0, help="步间等待秒数")
    ap.add_argument("--report", default=None, help="JSON 报告路径")
    ap.add_argument("--service-log", default=SERVICE_LOG)
    ap.add_argument("--dry-run", action="store_true", help="只探测配置与计划，不发请求")
    ap.add_argument("--no-collect-events", dest="collect_events",
                    action="store_false", default=True,
                    help="服务死亡时不抓 Windows 崩溃事件")
    args = ap.parse_args()

    base = args.base_url.rstrip("/")
    steps = [int(x.strip()) for x in args.steps.split(",") if x.strip()]
    report_path = args.report or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "bench_256k_report.json")
    nonce = datetime.now().strftime("%H%M%S")

    print("=" * 72, flush=True)
    print("KVMem 长上下文阶梯压测  %s" % datetime.now().strftime("%Y-%m-%d %H:%M:%S"), flush=True)
    print("=" * 72, flush=True)

    alive = health(base)
    props = get_props(base)
    unit_tokens = calibrate_unit_tokens(base) if alive else float(UNIT_TOKENS)
    pid, cmdline = backend_process()
    budget = service_log_budget(args.service_log)
    cs = commit_state()
    print("后端健康      :", "OK" if alive else "不可达", flush=True)
    print("props         :", json.dumps(props, ensure_ascii=False)[:300], flush=True)
    print("进程 PID      :", pid, flush=True)
    if cmdline:
        toks = cmdline.split()
        for flag in ("--max-model-len", "--kvmem-host-mib", "--kvmem-disk-path",
                     "--kvmem-disk-mib", "--kvmem-budget", "--kvmem-gen-reserve"):
            if flag in toks:
                val = toks[toks.index(flag) + 1] if toks.index(flag) + 1 < len(toks) else "?"
                print("  %-22s %s" % (flag, val), flush=True)
            else:
                print("  %-22s (未设置)" % flag, flush=True)
    print("启动日志预算  :", json.dumps(budget, ensure_ascii=False), flush=True)
    if cs:
        print("提交内存 GiB  : 上限 %s / 已用 %s / 剩余 %s / 物理 %s" % cs, flush=True)
    print("单元校准      : %.3f token/单元（单次 tokenize 为 %d）" % (unit_tokens, UNIT_TOKENS), flush=True)
    print("测试模式      : %s   阶梯: %s" % (args.mode, steps), flush=True)
    print("护栏          : 剩余提交额度 < %.1f GiB 自动中止" % args.min_free_commit_gib, flush=True)

    n_ctx = props.get("n_ctx")
    if isinstance(n_ctx, int) and n_ctx > 0:
        ceiling = n_ctx - 4096  # 给输出与 chat/特殊 token 留余量
        too_big = [t for t in steps if t > ceiling]
        if too_big:
            print("!! 阶梯中 %s 超过安全上限 %d（n_ctx=%d - 4096），可能直接 400"
                  % (too_big, ceiling, n_ctx), flush=True)

    report = {
        "started_at": datetime.now().isoformat(timespec="seconds"),
        "config": {
            "base_url": base, "mode": args.mode, "steps": steps,
            "max_tokens": args.max_tokens, "step_timeout": args.step_timeout,
            "min_free_commit_gib": args.min_free_commit_gib,
            "props": props, "pid": pid, "cmdline": cmdline,
            "unit_tokens": unit_tokens,
            "service_log_budget": budget,
            "commit_at_start_GiB": list(cs) if cs else None,
        },
        "steps": [], "verdict": None, "crash_events": [],
    }

    if args.dry_run:
        print("\n[dry-run] 不发请求，探测完成。", flush=True)
        report["verdict"] = "DRY_RUN"
        with open(report_path, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)
        print("报告:", report_path, flush=True)
        return 0

    if not alive:
        print("\n后端不可达，终止。请先启动 5757。", flush=True)
        report["verdict"] = "BACKEND_UNREACHABLE"
        with open(report_path, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)
        return 2

    verdict = "SURVIVED"
    for idx, target in enumerate(steps, 1):
        cs = commit_state()
        free = cs[2] if cs else None
        rec = {
            "index": idx, "target_tokens": target,
            "at": datetime.now().isoformat(timespec="seconds"),
            "commit_before_GiB": list(cs) if cs else None,
            "backend_private_before_GiB": process_private_gib(pid),
        }

        # 护栏：先看整机还有没有额度，避免把 Windows 一起拖垮
        if args.min_free_commit_gib > 0 and free is not None \
                and free < args.min_free_commit_gib:
            rec["status"] = "ABORTED_LOW_COMMIT"
            rec["reason"] = "剩余提交额度 %.2f GiB < %.2f GiB" % (
                free, args.min_free_commit_gib)
            report["steps"].append(rec)
            verdict = "ABORTED_LOW_COMMIT@%d" % target
            print("\n[%d/%d] %d token — 护栏中止：%s"
                  % (idx, len(steps), target, rec["reason"]), flush=True)
            break

        prompt = build_prompt(target, args.mode, nonce, unit_tokens)
        payload = {
            "model": args.model, "prompt": prompt,
            "max_tokens": args.max_tokens, "temperature": 0,
            "stream": False,
        }
        print("\n[%d/%d] 目标 %d token，正文 %.2f MB，提交剩余 %s GiB ... "
              % (idx, len(steps), target, len(prompt) / 1024 / 1024,
                 free if free is not None else "?"), flush=True)

        t0 = time.time()
        try:
            status, data = http_json(
                "POST", base + "/v1/completions", payload, timeout=args.step_timeout)
            elapsed = round(time.time() - t0, 2)
            usage = data.get("usage") or {}
            timings = data.get("timings") or {}
            rec.update({
                "status": "OK" if status == 200 else "HTTP_%d" % status,
                "http_status": status,
                "elapsed_s": elapsed,
                "prompt_tokens": usage.get("prompt_tokens"),
                "completion_tokens": usage.get("completion_tokens"),
                "cached_tokens": (usage.get("prompt_tokens_details") or {}).get("cached_tokens"),
                "kvmem_cache_hit": usage.get("prompt_cache_hit_tokens"),
                "kvmem_cache_miss": usage.get("prompt_cache_miss_tokens"),
                "prompt_per_second": timings.get("prompt_per_second"),
                "prompt_ms": timings.get("prompt_ms"),
                "finish_reason": ((data.get("choices") or [{}])[0] or {}).get("finish_reason"),
            })
            print("     OK  %s | 实际 %s token | 耗时 %.1fs | prefill %s tok/s | 缓存命中 %s"
                  % (status, usage.get("prompt_tokens"), elapsed,
                     timings.get("prompt_per_second"), rec.get("cached_tokens")), flush=True)
        except Exception as e:
            elapsed = round(time.time() - t0, 2)
            rec.update({
                "status": "REQUEST_FAILED",
                "error": "%s: %s" % (type(e).__name__, str(e)[:300]),
                "elapsed_s": elapsed,
            })
            print("     请求失败 %s（%.1fs）: %s"
                  % (type(e).__name__, elapsed, str(e)[:200]), flush=True)

        # 步后存活 + 内存水位
        rec["health_after"] = health(base)
        rec["commit_after_GiB"] = list(commit_state() or [])
        rec["backend_private_after_GiB"] = process_private_gib(pid)
        print("     /health=%s  提交剩余=%s GiB  后端 Private=%s GiB"
              % (rec["health_after"],
                 (rec["commit_after_GiB"][2] if rec["commit_after_GiB"] else "?"),
                 rec["backend_private_after_GiB"]), flush=True)

        report["steps"].append(rec)
        report["verdict"] = verdict
        with open(report_path, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)

        if rec["status"] != "OK" or not rec["health_after"]:
            verdict = "DIED@%d" % target
            print("\n后端在 %d token 处失联，停止测试。" % target, flush=True)
            if args.collect_events:
                report["crash_events"] = collect_crash_events()
                print("近 10 分钟崩溃/资源耗尽事件:", report["crash_events"], flush=True)
            break
        if args.pause:
            time.sleep(args.pause)

    else:
        last = report["steps"][-1] if report["steps"] else {}
        reached = last.get("prompt_tokens") or 0
        verdict = "SURVIVED_256K" if reached >= 250000 else "SURVIVED_REACHED_%d" % reached
    report["verdict"] = verdict
    report["finished_at"] = datetime.now().isoformat(timespec="seconds")
    with open(report_path, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)

    print("\n" + "=" * 72, flush=True)
    print("结论: %s" % verdict, flush=True)
    print("步数: %d / %d   报告: %s"
          % (len(report["steps"]), len(steps), report_path), flush=True)
    print("=" * 72, flush=True)
    return 0 if verdict.startswith("SURVIVED") else 1


if __name__ == "__main__":
    sys.exit(main())
