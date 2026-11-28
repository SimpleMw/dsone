# -*- coding: utf-8 -*-
"""P2 软聚类树单测：聚类确定性 / 路由回退 / .tree.json 损坏重建（临时目录 + 桩向量，不碰真实记忆/模型）。"""
import io
import json
import os
import sys
import tempfile
import unittest

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app.memory_tree as mt
import app.embedding as emb


def _unit(v):
    a = np.asarray(v, dtype=np.float32)
    return a / (np.linalg.norm(a) + 1e-9)


def _synthetic_entries():
    """2 个 topic、8 条：A 有 4+4 两组方向，B 有 2 条（<MIN → 单簇）。"""
    e0, e1, e2 = _unit([1, 0, 0, 0, 0, 0, 0, 0]), _unit([0, 1, 0, 0, 0, 0, 0, 0]), _unit([0, 0, 1, 0, 0, 0, 0, 0])
    out = []
    for i in range(4):
        v = _unit([1, 0.05 * i, 0, 0, 0, 0, 0, 0])
        out.append(("topic-a", "A组行%d" % i, "ida%d" % i, v))
    for i in range(4):
        v = _unit([0, 1, 0.05 * i, 0, 0, 0, 0, 0])
        out.append(("topic-a", "B组行%d" % i, "idb%d" % i, v))
    out.append(("topic-b", "C组行0", "idc0", e2))
    out.append(("topic-b", "C组行1", "idc1", _unit([0, 0, 1, 0.1, 0, 0, 0, 0])))
    return out


class TreeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="memtree-")
        self._orig_dir = mt._memory_dir
        self._orig_lv = mt.load_vectors
        self._orig_ready = emb.is_ready
        self._orig_embed = emb.embed
        mt._memory_dir = lambda: self.tmp
        mt.load_vectors = lambda: _synthetic_entries()
        emb.is_ready = lambda: True

        def fake_embed(texts, **kw):
            # 摘要向量统一桩成 [1,0,...]（确定性；不依赖 hash 随机化）
            out = [_unit([1, 0, 0, 0, 0, 0, 0, 0]) for _ in texts]
            return np.stack(out).astype(np.float32)
        emb.embed = fake_embed

    def tearDown(self):
        mt._memory_dir = self._orig_dir
        mt.load_vectors = self._orig_lv
        emb.is_ready = self._orig_ready
        emb.embed = self._orig_embed

    def test_cluster_deterministic(self):
        rng = np.random.RandomState(42)
        mat = np.vstack([rng.randn(6, 8) + [2, 0, 0, 0, 0, 0, 0, 0],
                         rng.randn(6, 8) + [-2, 0, 0, 0, 0, 0, 0, 0]])
        mat = mat / np.linalg.norm(mat, axis=1, keepdims=True)
        r1 = mt._cluster(mat, 3)
        r2 = mt._cluster(mat, 3)
        self.assertEqual(r1, r2)
        self.assertEqual(len(set(r1)), 3)

    def test_build_tree_structure(self):
        tree = mt.build_tree(use_llm=False)
        self.assertEqual(tree["version"], mt.TREE_VERSION)
        roots = [n for n in tree["nodes"] if n["kind"] == "root"]
        self.assertEqual(len(roots), 2)
        a_root = next(n for n in roots if n["topic"] == "topic-a")
        self.assertEqual(len(a_root["entry_ids"]), 8)
        # A 的 8 条应聚成 2 个簇（4+4 方向明显）
        a_clusters = [n for n in tree["nodes"] if n["topic"] == "topic-a" and n["kind"] == "cluster"]
        self.assertEqual(len(a_clusters), 2)
        self.assertEqual(sum(len(n["entry_ids"]) for n in a_clusters), 8)
        # .tree.json 已落盘且可回读
        p = os.path.join(self.tmp, mt.TREE_FILE)
        self.assertTrue(os.path.exists(p))
        with io.open(p, encoding="utf-8") as f:
            self.assertEqual(json.load(f)["entry_ids"], tree["entry_ids"])
        # 渲染不崩
        self.assertIn("topic-a", mt.tree_text(tree))

    def test_route_hit(self):
        mt.build_tree(use_llm=False)
        # query 向量 = 摘要方向之一（hash 到 [1,0,...] 的摘要）→ 高分命中
        emb.embed = lambda texts, **kw: np.stack([_unit([1, 0, 0, 0, 0, 0, 0, 0])]).astype(np.float32)
        r = mt.route("任意查询")
        # 至少命中一个非 root 节点（同方向摘要余弦≈1）
        self.assertIsNotNone(r)
        self.assertTrue(r["ids"])

    def test_route_fallback_low_score(self):
        mt.build_tree(use_llm=False)
        # 所有摘要向量被桩成 [1,0,...]，query 用正交方向 [0,0,1,...] → 余弦≈0 < 阈值
        emb.embed = lambda texts, **kw: np.stack([_unit([0, 0, 1, 0, 0, 0, 0, 0])]).astype(np.float32)
        r = mt.route("不相干查询")
        self.assertIsNone(r)

    def test_corrupt_tree_rebuild(self):
        mt.build_tree(use_llm=False)
        p = os.path.join(self.tmp, mt.TREE_FILE)
        with io.open(p, "w", encoding="utf-8") as f:
            f.write("{这不是合法 JSON!!!")
        tree = mt.load_tree()  # 损坏 → 自动重建，不崩
        self.assertEqual(tree["version"], mt.TREE_VERSION)
        self.assertTrue(tree["nodes"])
        with io.open(p, encoding="utf-8") as f:
            json.load(f)  # 重建后是合法 JSON

    def test_tree_rebuild_on_entry_change(self):
        mt.build_tree(use_llm=False)
        # 条目集变化（新增一条）→ load_tree 应重建
        extra = _synthetic_entries() + [("topic-b", "C组行2", "idc2", _unit([0, 0, 1, 0, 0, 0, 0, 0]))]
        mt.load_vectors = lambda: extra
        tree = mt.load_tree()
        self.assertIn("idc2", tree["entry_ids"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
