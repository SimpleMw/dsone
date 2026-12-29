# -*- coding: utf-8 -*-
"""P1 记忆固化：按 topic 定期让 LLM 合并/去重/纠偏长期记忆条目，代码侧严格校验后原子落盘。

条目格式（2026-11-28 定稿）：
    [YYYY-MM-DD HH:MM] [类型] 正文
类型枚举：能力/事实/约定/偏好（中文方括号，可选；旧行无类型按 legacy 处理）。
解析顺序：先剥时间戳（只剥第一个，兼容双时间戳行），再剥可选类型；
无时间戳的行整体当 legacy 正文。

固化流程（每 topic）：
    触发：自上次固化新增 >=5 条 或 总量 >=40 条（状态记 .index.json 的
    last_consolidated / last_count 字段）。
    LLM 重写（temperature=0）三条约束：①语义重复合并（保留最新事实）
    ②被新条目推翻的旧条目删除 ③其余条目正文逐字保留禁止改写；同时为每条补类型前缀。
    代码侧校验（不信任模型）：输出行数 <= 输入行数；每行要么与某原行正文逐字相等
    （keep，允许新增/变更类型前缀、时间戳一致）要么是合并行（须逐字包含至少一条原正文）；
    被删行 = 差集。校验失败 → 该 topic 本轮放弃，原文件不动。
    落盘：写前快照 .archive/<topic>-<时间戳>.md（滚动保留 7 天）；os.replace 原子替换；
    向量库删旧 entry、只对新行重新 embed。
    报告：追加 .consolidate-report.md；有实际变更时 push_card(sync=True) 推飞书。

手动 CLI：
    python -m app.memory_consolidate [--topic X] [--dry-run]
"""
from __future__ import annotations

import io
import json
import os
import re
import time
from datetime import datetime, timedelta
from . import diag  # noqa: E402  诊断日志（吞异常留痕）

# ---- 条目解析 / 序列化（P2 复用） ----

TS_RE = re.compile(r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2})\]\s*")
TYPE_RE = re.compile(r"^\[(能力|事实|约定|偏好)\]\s*")
TYPES = ("能力", "事实", "约定", "偏好")


def parse_line(line: str) -> tuple:
    """解析一行记忆 → (ts, type, body)。

    ts: "YYYY-MM-DD HH:MM" 或 None（legacy 裸行）；
    type: 能力/事实/约定/偏好 或 None（legacy）；body: 剩余正文。
    只剥第一个时间戳（双时间戳行第二个留在正文里，属存量怪癖，原样保留）。
    """
    s = (line or "").strip()
    ts = None
    m = TS_RE.match(s)
    if m:
        ts = m.group(1)
        s = s[m.end():]
    ty = None
    m2 = TYPE_RE.match(s)
    if m2:
        ty = m2.group(1)
        s = s[m2.end():]
    return (ts, ty, s)


def serialize(ts, ty, body: str) -> str:
    """(ts, type, body) → 行文本。ts/ty 为 None 时省略对应前缀。"""
    out = ""
    if ts:
        out += "[%s] " % ts
    if ty:
        out += "[%s] " % ty
    return out + (body or "")


def load_topic(topic: str):
    """读 topic 文件 → (title, entries)。

    title: 首行 "# ..." 标题（无则 None，固化时原样保留不动）；
    entries: [(ts, ty, body)]，跳过标题与空行。兼容 CRLF（splitlines）。
    """
    p = os.path.join(_memory_dir(), topic + ".md")
    with io.open(p, "r", encoding="utf-8") as f:
        raw = f.read()
    lines = [l for l in raw.splitlines() if l.strip()]
    title = None
    entries = []
    for i, l in enumerate(lines):
        if i == 0 and l.lstrip().startswith("#"):
            title = l.strip()
            continue
        entries.append(parse_line(l))
    return title, entries


# ---- 目录 / 索引元数据 ----

def _memory_dir() -> str:
    from app.config import PROJECTS_ROOT
    d = os.path.join(PROJECTS_ROOT, "memory")
    os.makedirs(d, exist_ok=True)
    return d


def _index_meta_path() -> str:
    return os.path.join(_memory_dir(), ".index.json")


def _load_index_meta() -> dict:
    try:
        with io.open(_index_meta_path(), "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_index_meta(meta: dict) -> None:
    tmp = _index_meta_path() + ".tmp"
    with io.open(tmp, "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=1)
    os.replace(tmp, _index_meta_path())


def _memory_entry_id(topic: str, line: str) -> str:
    """与 app/tools.py 同口径：sha1(topic + "\\n" + 整行)[:12]。"""
    import hashlib
    return hashlib.sha1((topic + "\n" + line).encode("utf-8")).hexdigest()[:12]


def _should_consolidate(topic: str, total: int, meta: dict) -> bool:
    m = meta.get(topic) or {}
    last_count = m.get("last_count")
    if last_count is None:
        return total >= 5
    return (total - int(last_count)) >= 5 or total >= 40


# ---- 校验（不信任模型） ----

def validate_rewrite(entries: list, new_lines: list) -> dict:
    """校验 LLM 输出。返回 {ok, kept, merged, dropped, reason}。

    kept:    新行中与某原行正文逐字相等（时间戳一致；允许新增/变更类型前缀）
    merged:  新行中非 keep 的行（须逐字包含至少一条原正文，否则视为改写 → 拒绝；
             且不得与任何原正文逐字相等——逐字拷贝 = 只改时间戳/类型 → 拒绝）
    dropped: 原条目中未被 keep 也未并入 merged 的（被删行 = 差集）
    """
    n_orig, n_new = len(entries), len(new_lines)
    if n_new > n_orig:
        return {"ok": False, "reason": "行数膨胀 %d > %d" % (n_new, n_orig),
                "kept": [], "merged": [], "dropped": []}
    orig_bodies = [b for _ts, _ty, b in entries]
    kept, merged = [], []
    kept_orig_idx = set()
    merged_orig_idx = set()
    for nl in new_lines:
        nts, nty, nbody = parse_line(nl)
        if not nbody:
            return {"ok": False, "reason": "存在空行: %r" % nl[:80],
                    "kept": [], "merged": [], "dropped": []}
        # keep：正文逐字相等 + 时间戳一致（原行无时间戳则不约束）
        idx = None
        for i, (ots, _oty, obody) in enumerate(entries):
            if obody == nbody and (ots is None or ots == nts):
                idx = i
                break
        if idx is not None:
            kept.append((idx, nl))
            kept_orig_idx.add(idx)
            continue
        # merged：必须逐字包含至少一条原正文（防整行改写）
        hit = [i for i, b in enumerate(orig_bodies) if b and b in nbody]
        if not hit:
            return {"ok": False,
                    "reason": "存在改写行（不含任何原正文）: %s" % nbody[:80],
                    "kept": kept, "merged": merged, "dropped": []}
        # 逐字拷贝：正文与某原行完全相同却未走 keep 通道 → 时间戳/类型被改动，拒绝
        if nbody in orig_bodies:
            return {"ok": False,
                    "reason": "存在逐字拷贝行（正文未变但时间戳/类型被改）: %s" % nbody[:80],
                    "kept": kept, "merged": merged, "dropped": []}
        merged.append((hit, nl))
        merged_orig_idx.update(hit)
    dropped = [i for i in range(n_orig)
               if i not in kept_orig_idx and i not in merged_orig_idx]
    return {"ok": True, "kept": kept, "merged": merged, "dropped": dropped,
            "reason": ""}


def _parse_llm_output(text: str) -> list:
    """剥代码围栏/空行 → 行列表。"""
    t = (text or "").strip()
    if t.startswith("```"):
        t = t.split("\n", 1)[1] if "\n" in t else ""
        if t.rstrip().endswith("```"):
            t = t.rstrip()[:-3]
    return [l.strip() for l in t.splitlines() if l.strip()]


# ---- 固化主体 ----

def _llm_rewrite(topic: str, entries: list) -> str:
    from app.llm import call_llm
    lines = "\n".join(serialize(ts, ty, b) for ts, ty, b in entries)
    prompt = (
        "你是记忆固化器。下面是主题「%s」的全部记忆行（格式：[时间] [类型] 正文，类型可能缺失）：\n"
        "%s\n\n"
        "请输出固化后的完整行列表，每行一条，严格遵守：\n"
        "1. 语义重复/同一事实的多次记录合并为一条，保留最新的事实表述；\n"
        "2. 已被新条目明确推翻的旧条目删除；\n"
        "3. 其余条目正文必须逐字保留，禁止改写、缩写、翻译；\n"
        "4. 每行格式 [YYYY-MM-DD HH:MM] [类型] 正文，类型为 能力/事实/约定/偏好 之一，"
        "按内容补全（保留原时间戳，合并行用被合并条目中最新的时间戳）；\n"
        "5. 只输出行列表本身，不要解释、不要代码围栏、不要编号。"
        % (topic, lines))
    return call_llm([{"role": "user", "content": prompt}],
                    temperature=0, max_tokens=4000, force_disable_thinking=True)


def _archive_snapshot(topic: str) -> str:
    d = os.path.join(_memory_dir(), ".archive")
    os.makedirs(d, exist_ok=True)
    # 滚动清理 7 天前的快照
    now = time.time()
    for f in os.listdir(d):
        if not f.endswith(".md"):
            continue
        try:
            if now - os.path.getmtime(os.path.join(d, f)) > 7 * 86400:
                os.remove(os.path.join(d, f))
        except OSError:
            pass
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    p = os.path.join(d, "%s-%s.md" % (topic, stamp))
    src = os.path.join(_memory_dir(), topic + ".md")
    with io.open(src, "r", encoding="utf-8") as f:
        content = f.read()
    with io.open(p, "w", encoding="utf-8") as f:
        f.write(content.replace("\r\n", "\n"))
    return p


def _sync_vectors(topic: str, old_lines: list, new_lines: list) -> None:
    """向量库：删旧 entry，只对新行重新 embed（未就绪静默跳过）。"""
    try:
        from app import embedding, vectorstore
        if not embedding.is_ready():
            return
        store = vectorstore.get_store()
        for l in old_lines:
            try:
                store.delete(_memory_entry_id(topic, l))
            except Exception:
                pass
        for l in new_lines:
            qv = embedding.embed([l])[0]
            store.upsert(_memory_entry_id(topic, l), topic, l, qv)
    except Exception as e:
        diag.warn_exc("memory", "记忆固化：向量库同步失败", e)


def _append_report(topic: str, res: dict, dry_run: bool) -> None:
    d = _memory_dir()
    p = os.path.join(d, ".consolidate-report.md")
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    tag = "[dry-run] " if dry_run else ""
    lines = ["## %s%s %s（%d → %d 条）" % (tag, now, topic, res["before"], res["after"]), ""]
    if res["dropped"]:
        lines.append("- 删除（%d）：" % len(res["dropped"]))
        lines += ["  - %s" % res["dropped"][i] for i in range(len(res["dropped"]))]
    if res["merged"]:
        lines.append("- 合并（%d）：" % len(res["merged"]))
        lines += ["  - %s" % res["merged"][i] for i in range(len(res["merged"]))]
    if not res["dropped"] and not res["merged"]:
        lines.append("- 无删除/合并（仅补类型前缀）")
    if res.get("reason"):
        lines.append("- 拒绝原因：%s" % res["reason"])
    with io.open(p, "a", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def _notify(topic: str, res: dict) -> None:
    try:
        from app.notify import push_card
        md = "**%s** 记忆固化：%d → %d 条\n- 删除 %d 条\n- 合并 %d 组" % (
            topic, res["before"], res["after"], len(res["dropped"]), len(res["merged"]))
        push_card("记忆固化完成", md, sync=True)
    except Exception as e:
        diag.warn_exc("memory", "记忆固化：推送通知失败", e)


def consolidate_topic(topic: str, dry_run: bool = False, force: bool = False) -> dict:
    """固化单个 topic。返回 {topic, changed, before, after, kept, merged, dropped, reason}。
    dry_run：只做 LLM 重写 + 校验 + 写报告，零落盘（不碰文件/向量库/索引/飞书）。"""
    meta = _load_index_meta()
    title, entries = load_topic(topic)
    before = len(entries)
    if before == 0:
        return {"topic": topic, "changed": False, "before": 0, "after": 0,
                "kept": 0, "merged": 0, "dropped": 0, "reason": "空 topic"}
    if not force and not _should_consolidate(topic, before, meta):
        return {"topic": topic, "changed": False, "before": before, "after": before,
                "kept": 0, "merged": 0, "dropped": 0,
                "reason": "未达触发条件（新增<5 且 总量<40）"}
    old_lines = [serialize(ts, ty, b) for ts, ty, b in entries]
    try:
        text = _llm_rewrite(topic, entries)
    except Exception as e:
        return {"topic": topic, "changed": False, "before": before, "after": before,
                "kept": 0, "merged": 0, "dropped": 0, "reason": "LLM 调用失败: %s" % e}
    new_lines = _parse_llm_output(text)
    v = validate_rewrite(entries, new_lines)
    res = {"topic": topic, "changed": False, "before": before, "after": len(new_lines),
           "kept": len(v["kept"]), "merged": len(v["merged"]),
           "dropped": [old_lines[i] for i in v["dropped"]],
           "reason": v["reason"]}
    if not v["ok"]:
        _append_report(topic, res, dry_run)
        return res
    # 有实际变更 = 有删除 / 有合并 / 有类型前缀变化
    new_norm = [serialize(*parse_line(l)) for l in new_lines]
    changed = (len(new_lines) != before) or (new_norm != old_lines)
    res["changed"] = changed
    if dry_run:
        _append_report(topic, res, dry_run=True)
        return res
    if not changed:
        _append_report(topic, res, dry_run=False)
        return res
    # 落盘：快照 → 原子替换 → 向量库 → 索引状态 → 报告 → 飞书
    _archive_snapshot(topic)
    body = []
    if title:
        body.append(title)
    body.extend(new_norm)
    p = os.path.join(_memory_dir(), topic + ".md")
    tmp = p + ".tmp"
    with io.open(tmp, "w", encoding="utf-8") as f:
        f.write("\n".join(body) + "\n")
    os.replace(tmp, p)
    _sync_vectors(topic, old_lines, new_norm)
    m = meta.get(topic) or {}
    m["last_consolidated"] = datetime.now().isoformat(timespec="seconds")
    m["last_count"] = len(new_norm)
    meta[topic] = m
    _save_index_meta(meta)
    _append_report(topic, res, dry_run=False)
    _notify(topic, res)
    return res


def list_topics() -> list:
    d = _memory_dir()
    out = []
    for f in sorted(os.listdir(d)):
        if f.endswith(".md") and f not in ("index.md",) and not f.startswith("."):
            out.append(f[:-3])
    return out


def run_all(dry_run: bool = False, force: bool = False) -> list:
    results = []
    for topic in list_topics():
        try:
            results.append(consolidate_topic(topic, dry_run=dry_run, force=force))
        except Exception as e:
            results.append({"topic": topic, "changed": False, "reason": "异常: %s" % e})
    return results


def _daemon_loop() -> None:
    """server 巡检线程：首次延迟 5 分钟，之后每 6h 检查一次；异常只打日志。"""
    time.sleep(300)
    while True:
        try:
            for r in run_all(dry_run=False):
                if r.get("changed"):
                    print("[memory-consolidate] %s 固化完成 %s→%s 条"
                          % (r["topic"], r.get("before"), r.get("after")), flush=True)
        except Exception as e:
            print("[memory-consolidate] 巡检异常（忽略）: %s" % e, flush=True)
        time.sleep(6 * 3600)


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="python -m app.memory_consolidate",
                                 description="记忆固化（P1）")
    ap.add_argument("--topic", help="只固化指定 topic（默认全部）")
    ap.add_argument("--dry-run", action="store_true",
                    help="只出报告零改动（不碰文件/向量库/索引/飞书）")
    ap.add_argument("--force", action="store_true", help="忽略触发条件强制执行")
    args = ap.parse_args(argv)
    if args.topic:
        results = [consolidate_topic(args.topic, dry_run=args.dry_run, force=args.force)]
    else:
        results = run_all(dry_run=args.dry_run, force=args.force)
    for r in results:
        tag = "DRY" if args.dry_run else "RUN"
        if r.get("changed"):
            print("[%s] %s: %s→%s 条，keep=%s merged=%s dropped=%s"
                  % (tag, r["topic"], r.get("before"), r.get("after"),
                     r.get("kept"), r.get("merged"), len(r.get("dropped") or [])))
        else:
            print("[%s] %s: 无变更（%s）" % (tag, r["topic"], r.get("reason")))
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(main())
