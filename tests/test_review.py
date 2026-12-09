"""复核引擎测试：名单准确性、时间线规则、启动截断、暂停语义。"""

import tempfile
import threading
import time
import unittest
from pathlib import Path

from app.inspector import InspectorRuntime
from app.review import ReviewManager
from app.seed import EXPECTED_FINDING_IDS, seed_data


def wait_done(manager: ReviewManager, timeout: float = 15.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        s = manager.status_dict()
        if s["status"] in ("done", "error"):
            return s
        time.sleep(0.05)
    raise AssertionError("复核未在超时内完成")


class ReviewSeedTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name) / "data"
        seed_data(self.data, force=True)
        self.runtime = InspectorRuntime(self.data, review_step_delay=0.0)
        self.mgr = self.runtime.review

    def tearDown(self):
        self.runtime.stop()
        self.tmp.cleanup()

    def test_review_finds_exactly_the_13_false_releases(self):
        sess = self.mgr.start()
        self.assertEqual(sess.cutoff_seq, 37)
        status = wait_done(self.mgr)
        self.assertEqual(status["status"], "done", status.get("error"))
        self.assertEqual(status["complete_records_read"], 37)
        self.assertEqual(status["released_before_cutoff"], 33)
        ids = {f["workpiece_id"] for f in status["findings"]}
        self.assertEqual(len(status["findings"]), 13)
        self.assertEqual(ids, set(EXPECTED_FINDING_IDS))
        for f in status["findings"]:
            self.assertEqual(f["actual_version"], "v1.0")
            self.assertEqual(f["should_version"], "v2.0")
            self.assertEqual(f["expected_verdict"], "FAIL")
        # 对照组：v2 生效前的低扭矩记录不应上榜
        self.assertNotIn("W-TQ-1115-01", ids)
        self.assertNotIn("W-TQ-1105-01", ids)
        self.assertNotIn("W-TQ-1106-01", ids)

    def test_records_appended_after_start_are_excluded(self):
        sess = self.mgr.start()
        # 启动后追加一条“按旧版 v1 会漏放”的伪造历史记录（序号 38，事故时刻）
        self.runtime.records.append({
            "ts": "2026-12-07T20:00:00+08:00",
            "workpiece_id": "W-AFTER-START-001",
            "torque_nm": 85.5,
            "recipe_version_used": "v1.0",
            "limits": {"min_nm": 80.0, "max_nm": 120.0},
            "verdict": "PASS",
            "released": True,
            "source": "test-insert",
        })
        status = wait_done(self.mgr)
        ids = {f["workpiece_id"] for f in status["findings"]}
        self.assertNotIn("W-AFTER-START-001", ids)
        self.assertEqual(status["cutoff_seq"], 37)
        self.assertEqual(status["released_before_cutoff"], 33)

    def test_pause_freezes_scan_but_inspection_ingest_works(self):
        self.mgr.step_delay = 0.1
        self.mgr.start()
        # 等到至少处理 1 条
        deadline = time.time() + 10
        while time.time() < deadline and self.mgr.status_dict()["evaluated"] < 1:
            time.sleep(0.05)
        self.mgr.pause()
        time.sleep(0.5)  # 越过当前迭代进入暂停点
        e1 = self.mgr.status_dict()["evaluated"]
        time.sleep(0.8)
        e2 = self.mgr.status_dict()["evaluated"]
        self.assertEqual(e1, e2, "暂停期间复核计数不应推进")

        # 暂停期间检验入库照常（走当前 v2 配方）
        rec = self.runtime.ingest("W-PAUSE-LIVE", 100.0, source="test")
        self.assertEqual(rec["verdict"], "PASS")
        self.assertEqual(rec["recipe_version_used"], "v2.0")

        self.mgr.resume()
        status = wait_done(self.mgr)
        self.assertEqual(status["status"], "done")
        # 启动后入库的 W-PAUSE-LIVE 序号 38，不在截止快照内
        self.assertEqual(status["cutoff_seq"], 37)


class ReviewManagerStateTest(unittest.TestCase):
    def test_idle_status_shape(self):
        with tempfile.TemporaryDirectory() as d:
            data = Path(d)
            seed_data(data, force=True)
            rt = InspectorRuntime(data)
            try:
                st = rt.review.status_dict()
                self.assertEqual(st["status"], "idle")
                self.assertEqual(st["findings"], [])
            finally:
                rt.stop()


if __name__ == "__main__":
    unittest.main()
