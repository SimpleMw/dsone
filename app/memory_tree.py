# -*- coding: utf-8 -*-
"""P2 记忆软聚类树：基于向量库 embedding 自动推导 2~3 层语义簇（派生层，坏了删了重建）。

- 节点 = 语义簇；节点摘要 = 对该簇条目做 LLM 归纳（temperature=0，失败退化为前 3 条正文拼接）
- 多归属用 DAG + 主父：条目与次级簇质心余弦>=SECONDARY_COS 时挂次级父（secondary_entry_ids），
  浏览按主父渲染成树
- 树结构存 memory/.tree.json（topic→节点→条目 id 映射 + 节点摘要 + 摘要向量）
- 分层路由：query 与各节点摘要向量点积，top1>=阈值 → 命中分支展开其条目；
  低于阈值 / 树不存在 / 任何异常 → 返回 None（调用方回退原三路检索，保险丝）
- 聚类确定性：条目按 (topic, line) 稳定排序；凝聚合并取最小距离对，平手按 (i, j) 序号

纯 numpy + 标准库，不引入新依赖。
"""
from __future__ import annotations

import io
import json
import logging
import os
from datetime import datetime

import numpy as np

from .memory_consolidate import _memory_dir  # 复用 P1 的记忆目录
from . import diag

log = diag.get_logger("memory")

TREE_FILE = ".tree.json"
TREE_VERSION = 1
# 路由阈值：query 与节点摘要余弦 >= 此值才走树路由，否则回退原三路（bge-small-zh 经验值）
ROUTE_THRESHOLD = 0.45
# 次级父归属阈值：条目与次级簇质心余弦 >= 此值时挂次级父（多归属 DAG）
SECONDARY_COS = 0.85
# 层内簇数上限（超过则向上合并出更高层）
MAX_CLUSTERS = 6
# 第三层：层内簇质心余弦 >= 此值才归并到同一 super 节点
GROUP_COS = 0.55
# 条目数低于此值不聚类，整 topic 单簇
MIN_CLUSTER_ENTRIES = 3


def _tree_path() -> str:
    return os.path.join(_memory_dir(), TREE_FILE)


def _entry_id(topic: str, line: str) -> str:
    """与 tools._memory_entry_id 同算法：sha1(topic + chr(10) + line)[:12]。"""
    import hashlib
    return hashlib.sha1((topic + "\n" + line).encode("utf-8")).hexdigest()[:12]


def load_vectors() -> list:
    """[(topic, line, entry_id, vector)]：扫 topic .md → 从向量库取向量。

    取不到向量的条目跳过（不阻塞建树）；向量库为空 → []。
    """
    from . import vectorstore
    d = _memory_dir()
    store = vectorstore.get_store()
    if store.count() == 0:
        return []
    out = []
    for f in sorted(os.listdir(d)):
        if not f.endswith(".md"):
            continue
        topic = f[:-3]
        try:
            with io.open(os.path.join(d, f), "r", encoding="utf-8") as fh:
                lines = [l.strip() for l in fh.read().splitlines() if l.strip()]
        except OSError:
            continue
        for line in lines:
            if line.startswith("# "):  # topic 标题行，非条目
                continue
            eid = _entry_id(topic, line)
            row = store.get(eid)
            if not row:
                continue
            blob = store._conn.execute(
                "SELECT vector FROM entry WHERE id=?", (eid,)).fetchone()
            if not blob:
                continue
            out.append((topic, line, eid,
                        np.frombuffer(blob[0], dtype=np.float32)))
    return out


def _cluster(mat: np.ndarray, target: int) -> list:
    """凝聚层次聚类（average linkage + 余弦距离）。mat 为已归一化 (n, dim)。

    返回 [cluster_id_per_entry]；确定性：合并取最小距离对，平手按 (i, j) 序号。
    """
    n = mat.shape[0]
    if n <= 1:
        return list(range(n))
    if target >= n:
        return list(range(n))
    sim = mat @ mat.T
    dist = 1.0 - sim
    np.fill_diagonal(dist, 0.0)
    dist = np.maximum(dist, 0.0)
    active = list(range(n))
    member = {i: [i] for i in range(n)}
    while len(active) > target:
        best = None
        for a in range(len(active)):
            for b in range(a + 1, len(active)):
                key = (float(dist[active[a], active[b]]), active[a], active[b])
                if best is None or key < best:
                    best = key
        _d, ci, cj = best
        mi, mj = member[ci], member[cj]
        new = ci  # 保留较小 id 作合并后簇
        member[new] = mi + mj
        del member[cj]
        for k in active:
            if k == ci or k == cj:
                continue
            mk = member[k]
            dist[new, k] = (len(mi) * dist[ci, k] + len(mj) * dist[cj, k]) / (len(mi) + len(mj))
            dist[k, new] = dist[new, k]
        active = [x for x in active if x != cj]
        if ci not in active:
            active.append(ci)
        active.sort()
    out = [0] * n
    for cid, members in member.items():
        for e in members:
            out[e] = cid
    return out


def _group_clusters(centroids: dict) -> dict:
    """层内簇归并：质心余弦>=GROUP_COS 归同一 super。返回 {cluster: super_id}。"""
    keys = sorted(centroids.keys())
    parent = {c: c for c in keys}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for i in range(len(keys)):
        for j in range(i + 1, len(keys)):
            a, b = keys[i], keys[j]
            if float(centroids[a] @ centroids[b]) >= GROUP_COS:
                ra, rb = find(a), find(b)
                if ra != rb:
                    parent[rb] = ra
    return {c: find(c) for c in keys}


def _fallback_summary(lines: list) -> str:
    return " / ".join(l[:40] for l in lines[:3])


def _summarize(lines: list) -> str:
    """LLM 归纳（temperature=0）；失败退化为前 3 条正文拼接。"""
    try:
        from .llm import call_llm
        sample = "\n".join(l[:120] for l in lines[:12])
        text = call_llm(
            [{"role": "user", "content":
              "用一句不超过 20 字的中文短语概括以下记忆条目的共同主题，只输出短语本身：\n" + sample}],
            temperature=0, max_tokens=64, force_disable_thinking=True)
        t = (text or "").strip().strip("\u300c\u300d\"'")
        if t:
            return t[:40]
    except Exception as e:
        log.debug("记忆树主题 LLM 归纳失败（退化为正文拼接）: %r", e)
        pass
    return _fallback_summary(lines)


def _add_child(nodes: list, parent_id: str, child_id: str) -> None:
    for nd in nodes:
        if nd["id"] == parent_id:
            if child_id not in nd["children"]:
                nd["children"].append(child_id)
            return


def build_tree(use_llm: bool = True) -> dict:
    """建树并落盘 .tree.json。返回树 dict；任何异常 → 返回已存树（不崩）。"""
    try:
        entries = load_vectors()
        if not entries:
            tree = {"version": TREE_VERSION,
                    "generated_at": datetime.now().isoformat(timespec="seconds"),
                    "entry_ids": [], "nodes": []}
            _save_tree(tree)
            return tree
        by_topic = {}
        for topic, line, eid, vec in entries:
            by_topic.setdefault(topic, []).append((line, eid, vec))
        nodes = []
        node_id = 0
        all_entry_ids = sorted(eid for _t, _l, eid, _v in entries)
        for topic in sorted(by_topic):
            items = by_topic[topic]
            mat = np.stack([v for _l, _e, v in items])
            mat = mat / (np.linalg.norm(mat, axis=1, keepdims=True) + 1e-9)
            n = len(items)
            root_id = "t-%s" % topic
            if n < MIN_CLUSTER_ENTRIES:
                cluster_ids = [0] * n
                n_clusters = 1
            else:
                target = min(MAX_CLUSTERS, max(2, n // 4))
                cluster_ids = _cluster(mat, target)
            # 合并后簇 id 不连续（保留较小 id），一律遍历实际 id 列表
            clusters = sorted(set(cluster_ids))
            n_clusters = len(clusters)
            centroids = {}
            for c in clusters:
                idx = [i for i in range(n) if cluster_ids[i] == c]
                centroids[c] = mat[idx].mean(axis=0)
                centroids[c] = centroids[c] / (np.linalg.norm(centroids[c]) + 1e-9)
            super_of = _group_clusters(centroids)
            # 次级父（多归属 DAG）
            secondary = {i: [] for i in range(n)}
            for i in range(n):
                primary = cluster_ids[i]
                for c in clusters:
                    if c != primary and float(mat[i] @ centroids[c]) >= SECONDARY_COS:
                        secondary[i].append(c)
            # 层2 簇节点
            cluster_node = {}
            for c in clusters:
                idx = [i for i in range(n) if cluster_ids[i] == c]
                c_lines = [items[i][0] for i in idx]
                node_id += 1
                nid = "n%d" % node_id
                nodes.append({
                    "id": nid, "topic": topic,
                    "summary": _summarize(c_lines) if use_llm else _fallback_summary(c_lines),
                    "summary_vec": None,
                    "entry_ids": [items[i][1] for i in idx],
                    "branch_lines": c_lines,
                    "parents": [], "children": [],
                    "secondary_entry_ids": sorted(
                        {items[i][1] for i in range(n) if c in secondary[i]}),
                    "level": 2, "kind": "cluster",
                })
                cluster_node[c] = nid
            # 层3 super 节点（仅当某 super 含 >=2 个簇）
            super_nodes = {}
            for s in sorted(set(super_of.values())):
                members = sorted(c for c in clusters if super_of[c] == s)
                if len(members) < 2:
                    continue
                s_lines = [items[i][0] for i in range(n) if cluster_ids[i] in members]
                node_id += 1
                sid = "n%d" % node_id
                nodes.append({
                    "id": sid, "topic": topic,
                    "summary": _summarize(s_lines) if use_llm else _fallback_summary(s_lines),
                    "summary_vec": None,
                    "entry_ids": sorted({items[i][1] for i in range(n)
                                         if cluster_ids[i] in members}),
                    "branch_lines": s_lines,
                    "parents": [root_id], "children": [],
                    "secondary_entry_ids": [],
                    "level": 3, "kind": "super",
                })
                super_nodes[s] = sid
                for c in members:
                    _add_child(nodes, sid, cluster_node[c])
            # 簇的主父：super（若存在）否则 root
            node_by_id = {x["id"]: x for x in nodes}
            for c in clusters:
                s = super_of[c]
                parent = super_nodes.get(s, root_id)
                if parent == root_id:
                    _add_child(nodes, root_id, cluster_node[c])
                node_by_id[cluster_node[c]]["parents"] = [parent]
            # root 节点
            nodes.append({
                "id": root_id, "topic": topic, "summary": topic,
                "summary_vec": None,
                "entry_ids": sorted(eid for _l, eid, _v in items),
                "branch_lines": [line for line, _e, _v in items],
                "parents": [],
                "children": [x["id"] for x in nodes
                             if x["topic"] == topic and x["parents"] == [root_id]],
                "secondary_entry_ids": [],
                "level": 1, "kind": "root",
            })
        # 摘要向量（root 不需要）
        try:
            from . import embedding
            if embedding.is_ready():
                for nd in nodes:
                    if nd["kind"] == "root":
                        continue
                    nd["summary_vec"] = embedding.embed([nd["summary"]])[0].tolist()
        except Exception as e:
            log.debug("记忆树构建摘要向量失败（树将缺少向量、路由不可用）: %r", e)
            pass
        tree = {"version": TREE_VERSION,
                "generated_at": datetime.now().isoformat(timespec="seconds"),
                "entry_ids": all_entry_ids, "nodes": nodes}
        _save_tree(tree)
        return tree
    except Exception as e:
        log.debug("记忆树构建失败（回退到已有树）: %r", e)
        return load_tree(force_rebuild=False)


def _save_tree(tree: dict) -> None:
    p = _tree_path()
    tmp = p + ".tmp"
    with io.open(tmp, "w", encoding="utf-8") as f:
        json.dump(tree, f, ensure_ascii=False, indent=1)
    os.replace(tmp, p)


def load_tree(force_rebuild: bool = False) -> dict:
    """读 .tree.json；损坏 / 条目集变化 / force_rebuild → 重建。任何异常 → 空树（不崩）。"""
    p = _tree_path()
    if not force_rebuild and os.path.exists(p):
        try:
            with io.open(p, "r", encoding="utf-8") as f:
                tree = json.load(f)
            if (isinstance(tree, dict) and tree.get("version") == TREE_VERSION
                    and isinstance(tree.get("nodes"), list)):
                cur = sorted(eid for _t, _l, eid, _v in load_vectors())
                if cur == sorted(tree.get("entry_ids") or []):
                    return tree
        except (OSError, ValueError):
            pass  # 损坏 → 落到重建
    return build_tree()


def route(query: str, threshold: float = ROUTE_THRESHOLD):
    """query → 命中节点条目 id 集合；低于阈值 / 树不存在 / 异常 → None（回退原三路）。"""
    try:
        from . import embedding
        if not embedding.is_ready():
            return None
        tree = load_tree()
        nodes = [nd for nd in tree.get("nodes", [])
                 if nd.get("kind") != "root" and nd.get("summary_vec")]
        if not nodes:
            return None
        qv = embedding.embed([query])[0]
        qv = qv / (np.linalg.norm(qv) + 1e-9)
        best, best_score = None, -1.0
        for nd in nodes:
            v = np.asarray(nd["summary_vec"], dtype=np.float32)
            v = v / (np.linalg.norm(v) + 1e-9)
            s = float(qv @ v)
            if s > best_score:
                best_score, best = s, nd
        if best is None or best_score < threshold:
            return None
        # 命中分支 = best 节点 + 其子节点
        branch = [best] + [nd for nd in tree.get("nodes", [])
                           if best["id"] in (nd.get("parents") or [])]
        ids, lines = set(), set()
        for nd in branch:
            for eid in nd.get("entry_ids") or []:
                ids.add(eid)
            for line in nd.get("branch_lines") or []:
                lines.add((nd["topic"], line))
        return {"ids": ids, "lines": lines} if (ids or lines) else None
    except Exception as e:
        log.debug("记忆树路由失败（降级为不走树路由）: %r", e)
        return None


def tree_text(tree: dict) -> str:
    """渲染树（topic → 节点摘要 → 条目数），纯浏览。"""
    lines = []
    nodes = {nd["id"]: nd for nd in tree.get("nodes", [])}
    for nd in tree.get("nodes", []):
        if nd.get("kind") != "root":
            continue
        lines.append("\u25a0 %s（%d 条）" % (nd["topic"], len(nd.get("entry_ids") or [])))
        for cid in nd.get("children", []):
            c = nodes.get(cid)
            if c:
                _render(lines, c, nodes, "  ")
    return "\n".join(lines) if lines else "（空树）"


def _render(lines: list, nd: dict, nodes: dict, indent: str) -> None:
    label = nd.get("summary") or nd["id"]
    lines.append("%s\u251c %s（%d 条）" % (indent, label, len(nd.get("entry_ids") or [])))
    for cid in nd.get("children", []):
        c = nodes.get(cid)
        if c:
            _render(lines, c, nodes, indent + "  ")


if __name__ == "__main__":
    import sys
    t = build_tree(use_llm=("--no-llm" not in sys.argv))
    print(tree_text(t))
