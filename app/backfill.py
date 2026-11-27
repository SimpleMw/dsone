"""记忆向量库回填 / 对账。

与 app/tools.py 的增量写入共用同一套规则（_memory_dir / _memory_topic_ok /
_memory_entry_id），因此幂等：重复运行无副作用。

用法（项目根目录）：
    python -m app.backfill            # 回填缺失 + 清理孤儿
    python -m app.backfill --dry-run  # 只报告，不写库

场景：绕过 memory 工具直接手改 ~/.dsone/memory/*.md（增删行）后，
跑一次本脚本让向量库与 markdown 对齐。
"""
from __future__ import annotations

import sys

BATCH = 64


def _scan_expected():
    """扫描所有合法 .md，返回 {entry_id: (topic, line)}。"""
    from .tools import _memory_dir, _memory_topic_ok, _memory_entry_id, _MEMORY_RESERVED
    import os
    d = _memory_dir()
    expected = {}
    for f in sorted(os.listdir(d)):
        if not f.endswith(".md") or not _memory_topic_ok(f[:-3]) or f[:-3] in _MEMORY_RESERVED:
            continue
        topic = f[:-3]
        try:
            with open(os.path.join(d, f), "r", encoding="utf-8") as fh:
                lines = [l for l in fh.read().splitlines() if l.strip()]
        except OSError:
            continue
        for line in lines:
            expected[_memory_entry_id(topic, line)] = (topic, line)
    return expected


def main(argv: list[str]) -> int:
    dry_run = "--dry-run" in argv
    from . import embedding
    from . import vectorstore

    import time
    print("加载 embedding 模型（与运行中服务同一文件，只读）…")
    embedding.warmup()
    deadline = time.time() + 120
    while not embedding.is_ready() and time.time() < deadline:
        time.sleep(0.5)
    if not embedding.is_ready():
        print("模型未就绪，无法回填。检查 app/models/ 或网络（自动下载）。")
        return 1

    expected = _scan_expected()
    store = vectorstore.get_store()
    db_ids = {r[0] for r in store._conn.execute("SELECT id FROM entry").fetchall()}

    missing = [eid for eid in expected if eid not in db_ids]
    orphans = [eid for eid in db_ids if eid not in expected]

    print(f"markdown 条目: {len(expected)} | 向量库条目: {len(db_ids)}")
    print(f"待回填: {len(missing)} | 待清理孤儿: {len(orphans)}")
    if dry_run:
        for eid in missing[:10]:
            t, l = expected[eid]
            print(f"  + [{t}] {l[:60]}")
        for eid in orphans[:10]:
            print(f"  - orphan {eid}")
        print("(dry-run，未写入)")
        return 0

    # 回填：分批 embed 后 upsert
    for i in range(0, len(missing), BATCH):
        chunk = missing[i:i + BATCH]
        vecs = embedding.embed([expected[eid][1] for eid in chunk])
        for eid, v in zip(chunk, vecs):
            store.upsert(eid, *expected[eid], v)
        print(f"  回填 {min(i + BATCH, len(missing))}/{len(missing)}")

    # 清理：markdown 里已不存在的行
    for eid in orphans:
        store.delete(eid)
    if orphans:
        print(f"  清理孤儿 {len(orphans)} 条")

    print(f"完成：向量库现有 {store.count()} 条，与 markdown 一致。")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
