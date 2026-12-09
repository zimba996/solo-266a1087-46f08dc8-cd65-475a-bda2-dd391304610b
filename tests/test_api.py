"""Flask 路由级测试（测试客户端 + 临时数据目录中的真实运行时）。"""

import json
import tempfile
import time
import unittest
from pathlib import Path

from app.server import create_app
from app.inspector import InspectorRuntime
from app.seed import seed_data


class ApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name) / "data"
        seed_data(self.data, force=True)
        self.runtime = InspectorRuntime(self.data, review_step_delay=0.0)
        self.app = create_app(self.runtime)
        self.app.testing = True
        self.client = self.app.test_client()

    def tearDown(self):
        self.runtime.stop()
        self.tmp.cleanup()

    def wait_review_done(self, timeout=15):
        deadline = time.time() + timeout
        while time.time() < deadline:
            r = self.client.get("/api/review/status").get_json()["review"]
            if r["status"] in ("done", "error"):
                return r
            time.sleep(0.05)
        raise AssertionError("review did not finish")

    def test_pages_render(self):
        for path, marker in [("/", "返检判定"), ("/review", "复核名单"), ("/recipes", "发布新版本")]:
            resp = self.client.get(path)
            self.assertEqual(resp.status_code, 200, path)
            self.assertIn(marker.encode(), resp.data)

    def test_recheck_uses_current_recipe_and_rejects_bad_input(self):
        resp = self.client.post("/api/recheck", json={"workpiece_id": "W-TQ-1202-02", "torque_nm": 85.5})
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["judgment"]["verdict"], "FAIL")
        self.assertEqual(data["judgment"]["recipe_version"], "v2.0")
        self.assertTrue(any(h["recipe_version_used"] == "v1.0" for h in data["history"]))

        bad = self.client.post("/api/recheck", json={"workpiece_id": "", "torque_nm": 10})
        self.assertEqual(bad.status_code, 400)
        bad2 = self.client.post("/api/recheck", json={"workpiece_id": "X", "torque_nm": "abc"})
        self.assertEqual(bad2.status_code, 400)

    def test_publish_takes_effect_immediately_and_keeps_old(self):
        resp = self.client.post("/api/recipes/publish", json={
            "version": "v3.0", "min_nm": 95, "max_nm": 105, "note": "test"})
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertTrue(resp.get_json()["ok"])
        # 立即生效：92 在 v2 合格、v3 不合格
        resp = self.client.post("/api/recheck", json={"workpiece_id": "W-NEW", "torque_nm": 92.0})
        j = resp.get_json()["judgment"]
        self.assertEqual(j["recipe_version"], "v3.0")
        self.assertEqual(j["verdict"], "FAIL")
        # 旧版保留
        tl = self.client.get("/api/recipes").get_json()
        self.assertEqual([v["version"] for v in tl["versions"]], ["v1.0", "v2.0", "v3.0"])
        # 重复版本 400
        dup = self.client.post("/api/recipes/publish", json={"version": "v3.0", "min_nm": 1, "max_nm": 2})
        self.assertEqual(dup.status_code, 400)

    def test_review_api_flow_and_findings(self):
        resp = self.client.post("/api/review/start")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["review"]["status"], "running")
        r = self.wait_review_done()
        self.assertEqual(r["status"], "done", r.get("error"))
        self.assertEqual(r["complete_records_read"], 37)
        self.assertEqual(r["finding_count"], 13)
        ids = {f["workpiece_id"] for f in r["findings"]}
        self.assertIn("W-TQ-1207-05", ids)
        self.assertNotIn("W-TQ-1115-01", ids)

    def test_review_pause_resume_endpoints(self):
        self.runtime.review.step_delay = 0.1
        self.client.post("/api/review/start")
        time.sleep(0.3)
        p = self.client.post("/api/review/pause").get_json()["review"]
        self.assertEqual(p["status"], "paused")
        r = self.client.post("/api/review/resume").get_json()["review"]
        self.assertEqual(r["status"], "running")
        done = self.wait_review_done()
        self.assertEqual(done["status"], "done")

    def test_records_api(self):
        self.client.post("/api/recheck", json={"workpiece_id": "W-API-1", "torque_nm": 100})
        resp = self.client.get("/api/records?workpiece_id=W-API-1")
        data = resp.get_json()
        self.assertGreaterEqual(len(data["records"]), 1)
        self.assertEqual(data["records"][0]["workpiece_id"], "W-API-1")


if __name__ == "__main__":
    unittest.main()
