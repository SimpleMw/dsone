#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""修复 context.json 里被 compact_arguments 切坏的 tool_calls.arguments。

事故现象：llama.cpp chat template 直接 400
  "Failed to parse tool call arguments as JSON ... control character U+000A (LF)
   must be escaped ..."

根因：tool_history.compact_arguments 的兜底分支把整段 JSON 当纯文本做
clip_text（会插入裸换行），产出非法 JSON。run_tasks 的长文本藏在嵌套的
tasks[].instruction 里，顶层没有 >120 字符的字符串值，必走该兜底分支。
只要历史里留着这样一条 assistant(tool_calls)，**每次请求都会 400**。

本脚本：
  1. 扫描 context.json，找出 json.loads 失败的 arguments
  2. 按 call_id 从 agent-history.json 取回完整 arguments_raw / arguments
  3. 用递归安全裁剪生成合法 JSON（保留真实字段名，单行省略标记）
  4. 取不到原始参数时退化为合法 _note 占位，由 restore_* 在发送前还原

默认 dry-run，只有加 --apply 才写盘。

用法：
  python scripts/fix_broken_tool_args.py
  python scripts/fix_broken_tool_args.py --all-sessions
  python scripts/fix_broken_tool_args.py --all-sessions --apply
"""

import argparse
import glob
import json
import os
import shutil
import sys
from datetime import datetime

HOME = os.path.join(os.path.expanduser("~"), ".dsone")
DEFAULT_CONTEXT = os.path.join(HOME, "context.json")
LEGACY_PLACEHOLDER = json.dumps(
    {"_note": "历史工具调用参数已略去，详见 agent-history.json"},
    ensure_ascii=False)
OMIT = "…[已省略 {n} 字符]…"


def is_valid_json(text):
    if not isinstance(text, str):
        return False
    try:
        json.loads(text)
        return True
    except (TypeError, ValueError):
        return False


def safe_clip_string(v, budget):
    """单行省略标记；json.dumps 会负责转义，绝不产生裸控制字符。"""
    if not isinstance(v, str) or len(v) <= budget:
        return v
    budget = max(40, budget)
    head = max(1, int(budget * 0.6))
    tail = max(1, budget - head)
    return v[:head] + OMIT.format(n=len(v) - head - tail) + v[-tail:]


def safe_compact(raw, limit=1000):
    """递归裁短嵌套结构里的长字符串值，永远返回合法 JSON。"""
    try:
        obj = json.loads(raw)
    except (TypeError, ValueError):
        return None

    def walk(v, budget):
        if isinstance(v, str):
            return safe_clip_string(v, budget)
        if isinstance(v, list):
            share = max(60, budget // max(1, len(v)))
            return [walk(x, share) for x in v]
        if isinstance(v, dict):
            share = max(60, budget // max(1, len(v)))
            return {k: walk(x, share) for k, x in v.items()}
        return v

    for scale in (1.0, 0.5, 0.25):
        out = json.dumps(walk(obj, max(120, int((limit - 64) * scale))),
                         ensure_ascii=False)
        if len(out) <= limit * 1.5 and is_valid_json(out):
            return out
    return None


def load_agent_history_index(paths):
    """call_id -> 完整合法 arguments 字符串。"""
    idx = {}
    for p in paths:
        try:
            d = json.load(open(p, encoding="utf-8"))
        except Exception as e:
            print("  ! 无法读取 %s: %s" % (p, e))
            continue
        for _mid, v in (d.get("by_message") or {}).items():
            tools = v.get("tools") or []
            items = tools if isinstance(tools, list) else list(tools.values())
            for t in items:
                if not isinstance(t, dict):
                    continue
                cid = t.get("call_id")
                if not cid:
                    continue
                raw = t.get("arguments_raw")
                if is_valid_json(raw):
                    idx[cid] = raw
                    continue
                obj = t.get("arguments")
                if isinstance(obj, (dict, list)):
                    s = json.dumps(obj, ensure_ascii=False)
                    if is_valid_json(s):
                        idx[cid] = s
                elif is_valid_json(obj):
                    idx[cid] = obj
    return idx


def collect_contexts(all_sessions, explicit):
    paths = []
    if explicit:
        paths.extend(explicit)
    else:
        if os.path.exists(DEFAULT_CONTEXT):
            paths.append(DEFAULT_CONTEXT)
    if all_sessions:
        for p in sorted(glob.glob(os.path.join(HOME, "sessions", "*", "context.json"))):
            if p not in paths:
                paths.append(p)
    return paths


def find_bad(path):
    """返回 [(msg_index, call_index, call_id, 坏参数)]。"""
    try:
        d = json.load(open(path, encoding="utf-8"))
    except Exception as e:
        print("  ! 无法读取 %s: %s" % (path, e))
        return None, []
    msgs = d.get("messages", []) if isinstance(d, dict) else d
    bad = []
    for i, m in enumerate(msgs):
        if not isinstance(m, dict):
            continue
        for j, tc in enumerate(m.get("tool_calls") or []):
            if not isinstance(tc, dict):
                continue
            a = (tc.get("function") or {}).get("arguments")
            if a is None or is_valid_json(a):
                continue
            bad.append((i, j, tc.get("id"), a))
    return d, bad


def main():
    ap = argparse.ArgumentParser(description="修复被切坏的 tool_calls.arguments")
    ap.add_argument("--context", action="append", default=[],
                    help="要检查的 context.json，可多次指定")
    ap.add_argument("--agent-history", action="append", default=[],
                    help="agent-history.json，可多次指定；默认自动扫描会话目录")
    ap.add_argument("--all-sessions", action="store_true",
                    help="同时扫描所有会话目录下的 context.json")
    ap.add_argument("--apply", action="store_true", help="实际写盘（默认只报告）")
    ap.add_argument("--no-backup", action="store_true", help="写盘时不生成 .bak")
    args = ap.parse_args()

    contexts = collect_contexts(args.all_sessions, args.context)
    histories = args.agent_history or sorted(
        glob.glob(os.path.join(HOME, "sessions", "*", "agent-history.json")))
    print("检查 %d 个 context.json，%d 个 agent-history.json"
          % (len(contexts), len(histories)))
    idx = load_agent_history_index(histories)
    print("可恢复的完整参数索引：%d 条 call_id" % len(idx))

    total_bad = 0
    total_fixed = 0
    for path in contexts:
        d, bad = find_bad(path)
        if d is None:
            continue
        if not bad:
            print("  OK  %s" % path)
            continue
        total_bad += len(bad)
        print("  BAD %s  (%d 条)" % (path, len(bad)))
        for i, j, cid, a in bad:
            print("      msg %d call %d  call_id=%s  len=%d  裸LF=%d"
                  % (i, j, cid, len(a), a.count("\n")))
        if not args.apply:
            continue

        msgs = d.get("messages", []) if isinstance(d, dict) else d
        fixed = 0
        for i, j, cid, a in bad:
            tc = msgs[i]["tool_calls"][j]
            fn = tc.setdefault("function", {})
            raw = idx.get(cid)
            new = safe_compact(raw) if raw else None
            if new is None:
                new = LEGACY_PLACEHOLDER
            if not is_valid_json(new):
                continue
            fn["arguments"] = new
            fixed += 1
            print("      修复 msg %d -> 合法 JSON (%d 字符，来源 %s)"
                  % (i, len(new), "agent-history" if raw else "占位"))
        if not fixed:
            continue
        if not args.no_backup:
            bak = path + ".bak-" + datetime.now().strftime("%Y%m%d-%H%M%S")
            shutil.copy2(path, bak)
            print("      备份: %s" % bak)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
        total_fixed += fixed
        print("      已写回 %s" % path)

    print("\n共发现 %d 条非法 arguments，修复 %d 条" % (total_bad, total_fixed))
    if total_bad and not args.apply:
        print("（dry-run，未写盘；确认后加 --apply）")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
