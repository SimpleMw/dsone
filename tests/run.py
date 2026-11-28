# -*- coding: utf-8 -*-
"""dsone 自测统一入口（分组串行 runner）。

用法：
    python tests/run.py                     # 默认只跑 unit 组
    python tests/run.py ui                  # 跑指定组
    python tests/run.py unit ui --only voice
    python tests/run.py all --dry-run       # 列出将执行的命令，不真的跑
    python tests/run.py --list              # 查看分组清单与运行条件
    python tests/run.py e2e --timeout 600

设计约定：
- 脚本本体仍放在 scripts/ 下，本文件只做分组调度；历史命令
  `python scripts/test_x.py` / `node scripts/test_ui_x.js` 全部保持可用。
- 一律串行执行：部分脚本会写 config.json 或起临时服务，并行会互相污染。
- cwd 固定为项目根：有脚本依赖 `sys.path.insert(0, ".")`。
- needs 字段是启发式标注（service / model / browser / config-write / network），
  仅用于 --list 提示，不会自动跳过任何脚本。
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GROUPS_FILE = os.path.join(BASE_DIR, "tests", "groups.json")

WARN_GROUPS = {
    "e2e": "端到端脚本需要服务 + 本地模型；个别会写配置或起浏览器。",
    "ui": "前端脚本中的 CDP 冒烟需要 8099 临时服务与 Edge，可能污染工作空间。",
    "demos": "示例 / 探针以人工运行为主，部分断言会随实现漂移。",
    "tools": "基准与一次性修复脚本不是断言测试，默认不跑。",
}


def load_groups() -> dict:
    with open(GROUPS_FILE, "r", encoding="utf-8") as f:
        return json.load(f)["groups"]


def show_list(groups: dict) -> None:
    for name, meta in groups.items():
        mark = " (默认)" if meta.get("default") else ""
        print("\n[%s] %s%s  —  %d 个" % (name, meta["desc"], mark, len(meta["items"])))
        for it in meta["items"]:
            needs = ",".join(it.get("needs") or []) or "-"
            print("  %-58s %-6s %s" % (it["file"], it["runner"], needs))


def resolve(groups: dict, names: list[str]) -> list[tuple[str, dict]]:
    if not names:
        names = [n for n, m in groups.items() if m.get("default")]
    if "all" in names:
        names = list(groups)
    bad = [n for n in names if n not in groups]
    if bad:
        raise SystemExit("未知分组：%s（可用：%s / all）" % (", ".join(bad), ", ".join(groups)))
    seen, out = set(), []
    for name in names:
        for it in groups[name]["items"]:
            key = it["file"]
            if key in seen:
                continue
            seen.add(key)
            out.append((name, it))
    return out


def main() -> int:
    p = argparse.ArgumentParser(description="dsone 自测统一入口")
    p.add_argument("group", nargs="*", help="分组名（unit / ui / e2e / demos / tools / all）")
    p.add_argument("--list", action="store_true", help="列出分组清单与运行条件")
    p.add_argument("--only", action="append", default=[], help="只跑文件名含该子串的脚本，可多次")
    p.add_argument("--from", dest="start_from", default="", help="从该文件（含）开始执行，断点续跑")
    p.add_argument("--timeout", type=int, default=300, help="单脚本超时秒数，默认 300")
    p.add_argument("--dry-run", action="store_true", help="只打印命令")
    p.add_argument("--verbose", action="store_true", help="打印通过脚本的完整输出")
    p.add_argument("--fail-fast", action="store_true", help="首个失败即停止")
    args = p.parse_args()

    groups = load_groups()
    if args.list:
        show_list(groups)
        return 0

    items = resolve(groups, args.group)
    if args.only:
        items = [(g, it) for g, it in items
                 if any(s in it["file"] for s in args.only)]
    if args.start_from:
        idx = next((i for i, (_, it) in enumerate(items)
                    if args.start_from in it["file"]), None)
        if idx is None:
            raise SystemExit("--from 未匹配到脚本：%s" % args.start_from)
        items = items[idx:]

    if not items:
        print("没有匹配的脚本")
        return 0

    active_groups = sorted({g for g, _ in items})
    for g in active_groups:
        if g in WARN_GROUPS:
            print("[注意] %s：%s" % (g, WARN_GROUPS[g]))
    print("将执行 %d 个脚本（组：%s，串行，单脚本超时 %ds）" % (
        len(items), ", ".join(active_groups), args.timeout))

    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    results = []
    started = time.time()
    for group, it in items:
        rel = it["file"]
        path = os.path.join(BASE_DIR, *rel.split("/"))
        exe = "node" if it["runner"] == "node" else sys.executable
        cmd = [exe, path]
        if args.dry_run:
            print("  [dry-run] %-8s %s" % (group, " ".join(cmd)))
            continue
        print("\n>>> [%s] %s" % (group, rel), flush=True)
        t0 = time.time()
        try:
            proc = subprocess.run(cmd, cwd=BASE_DIR, env=env,
                                  capture_output=True, text=True,
                                  encoding="utf-8", errors="replace",
                                  timeout=args.timeout)
            out, err, rc = proc.stdout, proc.stderr, proc.returncode
            status = "PASS" if rc == 0 else "FAIL"
        except subprocess.TimeoutExpired as e:
            out = (e.stdout or "") if isinstance(e.stdout, str) else ""
            err = (e.stderr or "") if isinstance(e.stderr, str) else ""
            rc, status = 124, "TIMEOUT"
        except FileNotFoundError:
            out, err, rc, status = "", "找不到解释器：%s" % exe, 127, "FAIL"
        cost = time.time() - t0
        results.append((group, rel, status, cost, rc))
        print("<<< [%s] %s  %s  %.1fs" % (group, status, rel, cost), flush=True)
        if status != "PASS" or args.verbose:
            tail = ((out or "") + (err or "")).strip().splitlines()
            for line in tail[-30:]:
                print("    " + line)
        if status != "PASS" and args.fail_fast:
            print("[中断] --fail-fast 生效")
            break

    if args.dry_run:
        return 0
    passed = sum(1 for r in results if r[2] == "PASS")
    failed = len(results) - passed
    print("\n==== 汇总：%d 个，通过 %d，失败/超时 %d，耗时 %.1fs ====" % (
        len(results), passed, failed, time.time() - started))
    if failed:
        for group, rel, status, cost, rc in results:
            if status != "PASS":
                print("  %-6s %-60s exit=%s" % (status, rel, rc))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
