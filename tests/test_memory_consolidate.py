# -*- coding: utf-8 -*-
"""P1 记忆固化单测：解析/校验/固化全流程（临时目录 + mock LLM，不碰真实记忆）。"""
import io
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app.memory_consolidate as mc


class ParseTest(unittest.TestCase):
    def test_new_format(self):
        self.assertEqual(mc.parse_line("[2026-11-28 17:04] [能力] 会写 Python"),
                         ("2026-11-28 17:04", "能力", "会写 Python"))

    def test_legacy_no_type(self):
        self.assertEqual(mc.parse_line("[2026-11-28 17:04] 改过 app/tools.py"),
                         ("2026-11-28 17:04", None, "改过 app/tools.py"))

    def test_legacy_bare_line(self):
        self.assertEqual(mc.parse_line("- 改 app/tools.py 的 memory 段"),
                         (None, None, "- 改 app/tools.py 的 memory 段"))

    def test_double_timestamp_only_first_stripped(self):
        ts, ty, body = mc.parse_line(
            "[2026-11-28 17:04] [2026-11-28 17:05] 双时间戳行")
        self.assertEqual(ts, "2026-11-28 17:04")
        self.assertEqual(body, "[2026-11-28 17:05] 双时间戳行")

    def test_crlf(self):
        self.assertEqual(mc.parse_line("[2026-11-28 17:04] [事实] 内容\r"),
                         ("2026-11-28 17:04", "事实", "内容"))

    def test_serialize_roundtrip(self):
        self.assertEqual(mc.serialize("2026-11-28 17:04", "约定", "用 myenv 跑"),
                         "[2026-11-28 17:04] [约定] 用 myenv 跑")
        self.assertEqual(mc.serialize(None, None, "裸行"), "裸行")
        self.assertEqual(mc.serialize("2026-11-28 17:04", None, "无类型"),
                         "[2026-11-28 17:04] 无类型")


class ValidateTest(unittest.TestCase):
    def setUp(self):
        self.entries = [
            ("2026-11-01 10:00", "事实", "服务端口 4466"),
            ("2026-11-02 10:00", None, "服务端口 4466"),
            ("2026-11-03 10:00", "约定", "重启用 watchdog"),
        ]

    def test_ok_merge_and_drop(self):
        new = [
            "[2026-11-02 10:00] [事实] 服务端口 4466",
            "[2026-11-03 10:00] [约定] 重启用 watchdog，禁止强杀",
        ]
        v = mc.validate_rewrite(self.entries, new)
        self.assertTrue(v["ok"], v["reason"])
        self.assertEqual(len(v["kept"]), 1)
        self.assertEqual(len(v["merged"]), 1)
        self.assertEqual(len(v["dropped"]), 1)  # 被合并的重复行

    def test_reject_line_expansion(self):
        new = ["[2026-11-01 10:00] [事实] 服务端口 4466"] * 4
        v = mc.validate_rewrite(self.entries, new)
        self.assertFalse(v["ok"])
        self.assertIn("行数膨胀", v["reason"])

    def test_reject_rewritten_body(self):
        new = ["[2026-11-01 10:00] [事实] 端口是 4466 没错"]  # 改写正文且不含原正文
        v = mc.validate_rewrite(self.entries, new)
        self.assertFalse(v["ok"])
        self.assertIn("改写行", v["reason"])

    def test_reject_timestamp_changed_on_keep(self):
        new = ["[2026-12-01 10:00] [事实] 服务端口 4466"]  # 正文相同但时间戳变了
        v = mc.validate_rewrite(self.entries, new)
        self.assertFalse(v["ok"])

    def test_ok_merge_two_bodies_with_new_content(self):
        # 真合并：含两条原正文 + 新增信息 → 放行
        new = ["[2026-11-02 10:00] [事实] 服务端口 4466，重启用 watchdog，禁止强杀"]
        v = mc.validate_rewrite(self.entries, new)
        self.assertTrue(v["ok"], v["reason"])
        self.assertEqual(len(v["merged"]), 1)
        self.assertEqual(len(v["dropped"]), 0)  # 三条原正文全部并入该行

    def test_reject_empty_line(self):
        v = mc.validate_rewrite(self.entries, ["   "])
        self.assertFalse(v["ok"])


class ConsolidateFlowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="memcon-")
        self._orig_dir = mc._memory_dir
        mc._memory_dir = lambda: self.tmp
        self.topic = "test-topic"
        p = os.path.join(self.tmp, self.topic + ".md")
        content = (
            "# test-topic\n"
            "[2026-11-01 10:00] 服务端口 4466\r\n"
            "[2026-11-02 10:00] 服务端口 4466\r\n"
            "[2026-11-03 10:00] 重启用 watchdog\r\n"
            "- 裸行怪癖\r\n"
        )
        with io.open(p, "w", encoding="utf-8", newline="") as f:
            f.write(content)
        with io.open(os.path.join(self.tmp, ".index.json"), "w", encoding="utf-8") as f:
            json.dump({self.topic: {"tags": ["t"]}}, f, ensure_ascii=False)

    def tearDown(self):
        mc._memory_dir = self._orig_dir
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _mock_llm(self, output):
        def fake(messages, config=None, **kw):
            return output
        self._orig_call = mc._llm_rewrite
        mc._llm_rewrite = fake

    def test_dry_run_zero_change(self):
        before = open(os.path.join(self.tmp, self.topic + ".md"), "rb").read()
        self._mock_llm("[2026-11-02 10:00] [事实] 服务端口 4466\n"
                       "[2026-11-03 10:00] [约定] 重启用 watchdog\n"
                       "[2026-11-03 10:00] [事实] - 裸行怪癖")
        res = mc.consolidate_topic(self.topic, dry_run=True, force=True)
        after = open(os.path.join(self.tmp, self.topic + ".md"), "rb").read()
        self.assertTrue(res["changed"])
        self.assertEqual(before, after, "dry-run 不得改文件")
        self.assertFalse(os.path.exists(os.path.join(self.tmp, ".archive",
                                                     self.topic + "-x.md")))
        meta = json.load(open(os.path.join(self.tmp, ".index.json"), encoding="utf-8"))
        self.assertNotIn("last_consolidated", meta[self.topic])
        mc._llm_rewrite = self._orig_call

    def test_invalid_json_like_output_rejected(self):
        before = open(os.path.join(self.tmp, self.topic + ".md"), "rb").read()
        self._mock_llm("```json\n{\"a\": 1}\n```")
        res = mc.consolidate_topic(self.topic, dry_run=False, force=True)
        after = open(os.path.join(self.tmp, self.topic + ".md"), "rb").read()
        self.assertFalse(res["changed"])
        self.assertEqual(before, after)
        mc._llm_rewrite = self._orig_call

    def test_line_expansion_rejected(self):
        before = open(os.path.join(self.tmp, self.topic + ".md"), "rb").read()
        self._mock_llm("\n".join("[2026-11-01 10:00] [事实] 服务端口 4466" for _ in range(5)))
        res = mc.consolidate_topic(self.topic, dry_run=False, force=True)
        after = open(os.path.join(self.tmp, self.topic + ".md"), "rb").read()
        self.assertFalse(res["changed"])
        self.assertEqual(before, after)
        mc._llm_rewrite = self._orig_call

    def test_rewrite_rejected(self):
        before = open(os.path.join(self.tmp, self.topic + ".md"), "rb").read()
        self._mock_llm("[2026-11-01 10:00] [事实] 端口4466（已改写）")
        res = mc.consolidate_topic(self.topic, dry_run=False, force=True)
        after = open(os.path.join(self.tmp, self.topic + ".md"), "rb").read()
        self.assertFalse(res["changed"])
        self.assertEqual(before, after)
        mc._llm_rewrite = self._orig_call

    def test_success_consolidates_and_archives(self):
        self._mock_llm("[2026-11-02 10:00] [事实] 服务端口 4466\n"
                       "[2026-11-03 10:00] [约定] 重启用 watchdog\n"
                       "[2026-11-03 10:00] [事实] - 裸行怪癖")
        res = mc.consolidate_topic(self.topic, dry_run=False, force=True)
        self.assertTrue(res["changed"], res)
        self.assertEqual(res["before"], 4)
        self.assertEqual(res["after"], 3)
        self.assertEqual(len(res["dropped"]), 1)
        # 文件已更新，标题保留
        content = io.open(os.path.join(self.tmp, self.topic + ".md"),
                          encoding="utf-8").read()
        self.assertTrue(content.startswith("# test-topic\n"))
        self.assertEqual(content.count("\n"), 4)
        # 快照存在
        arch = os.listdir(os.path.join(self.tmp, ".archive"))
        self.assertTrue(any(f.startswith(self.topic + "-") for f in arch))
        # 索引状态更新
        meta = json.load(open(os.path.join(self.tmp, ".index.json"), encoding="utf-8"))
        self.assertEqual(meta[self.topic]["last_count"], 3)
        self.assertIn("last_consolidated", meta[self.topic])
        # 报告追加
        rep = io.open(os.path.join(self.tmp, ".consolidate-report.md"),
                      encoding="utf-8").read()
        self.assertIn(self.topic, rep)
        mc._llm_rewrite = self._orig_call

    def test_trigger_not_met(self):
        res = mc.consolidate_topic(self.topic, dry_run=False, force=False)
        self.assertFalse(res["changed"])
        self.assertIn("触发条件", res["reason"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
