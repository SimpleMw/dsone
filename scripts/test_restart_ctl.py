# -*- coding: utf-8 -*-
r"""重启仲裁自测：不碰真实服务，全部用孤立端口与假 health。

    D:\soft\miniconda\envs\myenv\python.exe scripts\test_restart_ctl.py
"""
import os
import sys
import time
import unittest

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from app import restart_coordinator as rc  # noqa: E402

PORT = 59991
P = rc.paths(PORT)


def _clean():
    for path in P.values():
        for suffix in ("", ".tmp"):
            try:
                os.unlink(path + suffix)
            except OSError:
                pass


class TestRestartCoordinator(unittest.TestCase):
    def setUp(self):
        _clean()

    def tearDown(self):
        _clean()

    def test_atomic_json(self):
        data = {"pid": 123, "instance_id": "abc", "中文": "值"}
        rc.atomic_write_json(P["instance"], data)
        self.assertEqual(rc.read_json(P["instance"]), data)
        self.assertEqual(rc.read_instance(PORT)["pid"], 123)

    def test_lock_is_exclusive(self):
        ok1, _ = rc.acquire_restart_lock({
            "pid": os.getpid(), "generation": "g1", "op": "restart"}, PORT)
        self.assertTrue(ok1)
        ok2, info = rc.acquire_restart_lock({
            "pid": os.getpid(), "generation": "g2", "op": "restart"}, PORT)
        self.assertFalse(ok2)
        self.assertEqual(info.get("generation"), "g1")
        self.assertTrue(rc.release_restart_lock(PORT))
        ok3, _ = rc.acquire_restart_lock({
            "pid": os.getpid(), "generation": "g3", "op": "restart"}, PORT)
        self.assertTrue(ok3)

    def test_lock_expired_can_be_reacquired(self):
        rc.acquire_restart_lock({"pid": os.getpid(), "generation": "old"}, PORT)
        stale = rc.read_json(P["restart_lock"])
        stale["expires"] = time.time() - 1
        rc.atomic_write_json(P["restart_lock"], stale)
        ok, info = rc.acquire_restart_lock(
            {"pid": os.getpid(), "generation": "new"}, PORT)
        self.assertTrue(ok)
        self.assertEqual(info["generation"], "new")

    def test_lock_dead_holder_can_be_reacquired(self):
        rc.acquire_restart_lock({"pid": 999999, "generation": "dead"}, PORT)
        ok, info = rc.acquire_restart_lock(
            {"pid": os.getpid(), "generation": "fresh"}, PORT)
        self.assertTrue(ok)
        self.assertEqual(info["generation"], "fresh")

    def test_server_lock_exclusive(self):
        ok1, _ = rc.acquire_server_lock(PORT, "i1")
        self.assertTrue(ok1)
        ok2, _ = rc.acquire_server_lock(PORT, "i2")
        self.assertFalse(ok2)
        self.assertTrue(rc.release_server_lock(PORT, os.getpid()))
        self.assertFalse(rc.release_server_lock(PORT, os.getpid()))

    def test_process_alive(self):
        self.assertTrue(rc.is_process_alive(os.getpid()))
        self.assertFalse(rc.is_process_alive(999999))
        self.assertFalse(rc.is_process_alive(None))

    def test_wait_new_instance_requires_both_changed(self):
        original = rc.fetch_health
        try:
            # pid 变了但 instance_id 没变 → 不算成功
            seq = [{"ok": True, "pid": 101, "instance_id": "A"},
                   {"ok": True, "pid": 101, "instance_id": "A"}]
            rc.fetch_health = lambda *a, **k: seq.pop(0) if len(seq) > 1 else seq[0]
            ok, _ = rc.wait_new_instance(100, "A", PORT, 0.06, 0.02)
            self.assertFalse(ok)

            # pid 和 instance_id 都变 → 成功
            seq = [{"ok": True, "pid": 100, "instance_id": "A"},
                   {"ok": True, "pid": 101, "instance_id": "B"}]
            rc.fetch_health = lambda *a, **k: seq.pop(0) if len(seq) > 1 else seq[0]
            ok, health = rc.wait_new_instance(100, "A", PORT, 1.0, 0.01)
            self.assertTrue(ok)
            self.assertEqual(health["instance_id"], "B")

            # 老调用方没有 instance_id → 退回只比 pid
            seq = [{"ok": True, "pid": 101}]
            rc.fetch_health = lambda *a, **k: seq.pop(0) if len(seq) > 1 else seq[0]
            ok, _ = rc.wait_new_instance(100, "", PORT, 1.0, 0.01)
            self.assertTrue(ok)
        finally:
            rc.fetch_health = original

    def test_state_phases(self):
        rc.write_state("requested", PORT, generation="g1", old_pid=1)
        self.assertEqual(rc.read_state(PORT)["phase"], "requested")
        rc.write_state("healthy", PORT, generation="g1", new_pid=2)
        state = rc.read_state(PORT)
        self.assertEqual(state["phase"], "healthy")
        self.assertEqual(state["new_pid"], 2)

    def test_server_health_exposes_instance_id(self):
        path = os.path.join(BASE, "app", "server.py")
        with open(path, "r", encoding="utf-8") as f:
            src = f.read()
        self.assertIn('"instance_id": INSTANCE_ID', src)
        self.assertIn("acquire_server_lock(PORT, INSTANCE_ID)", src)
        self.assertIn("acquire_restart_lock({", src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
