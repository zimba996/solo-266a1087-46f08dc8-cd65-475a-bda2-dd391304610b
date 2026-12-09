"""配方发布“写盘成功才生效”提交协议的回归测试。

覆盖交付要求的三条主线：
1. 慢写在途：``publish`` 的写盘调用未返回时，``current()`` 与页面/收件
   两条验件路径仍按上一个已成功发布的版本判定（绝不使用候选限值）；
2. 写盘失败：异常抛出后内存现行版/版本列表/磁盘文件都不变、临时文件清理，
   同一进程可用同一版号重试并成功，成功后新件按新版判定；
3. 并发发布：两笔不同版号并发发布都成功后，重新从磁盘加载（模拟重启）
   两版都在。
"""

from __future__ import annotations

import errno
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path

from app.inspector import InspectorRuntime
from app.recipes import RecipeStore, RecipeWriteError, WriteFault
from app.seed import seed_data
from app.server import create_app


class GateFault:
    """进入写盘注入点后阻塞，直到测试放行；用于确定性地制造“慢写窗口”。"""

    def __init__(self, hold: bool = True):
        self.entered = threading.Event()
        self.release = threading.Event()
        self.hold = hold
        self.calls = 0
        self.lock = threading.Lock()

    def __call__(self, event: dict) -> None:
        with self.lock:
            self.calls += 1
        self.entered.set()
        if self.hold:
            # 兜底超时，避免夹具失败时整个测试卡死。
            self.release.wait(timeout=20)


def raising_fault(errno_code: int = errno.EIO, message: str = "simulated disk write failure"):
    def hook(event: dict) -> None:
        raise OSError(errno_code, message)

    return hook


def wait_for(predicate, timeout: float = 10.0, interval: float = 0.05):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            value = predicate()
            if value:
                return value
        except Exception:
            pass
        time.sleep(interval)
    return None


class RecipeStoreCommitTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name) / "data"
        seed_data(self.data, force=True)
        self.path = self.data / "recipes.json"
        self.store = RecipeStore(self.path)

    def tearDown(self):
        self.tmp.cleanup()

    def test_slow_write_window_keeps_last_committed_version(self):
        gate = GateFault()
        self.store.write_fault = gate
        outcome: dict = {}

        def publish_v3():
            try:
                outcome["version"] = self.store.publish(
                    "v3.0", 95.0, 105.0, note="慢写窗口测试"
                )
            except BaseException as exc:  # noqa: BLE001 - 测试记录任何失败
                outcome["error"] = exc

        t = threading.Thread(target=publish_v3, name="publish-v3", daemon=True)
        t.start()
        try:
            self.assertTrue(gate.entered.wait(5), "写盘注入点未在 5s 内进入")

            # 写盘尚未返回：内存可见集仍是 v1/v2，现行版 v2.0。
            self.assertEqual(self.store.current().version, "v2.0")
            self.assertEqual(
                [v.version for v in self.store.versions()], ["v1.0", "v2.0"]
            )
            # 磁盘上的正式配方文件也仍是旧全集（rename 提交点未到达）。
            on_disk = json.loads(self.path.read_text(encoding="utf-8"))
            self.assertEqual(
                [v["version"] for v in on_disk["versions"]], ["v1.0", "v2.0"]
            )
            # 候选临时文件已创建但不会被当成正式配方。
            self.assertTrue(list(self.data.glob(".recipes-*.tmp.json")))
        finally:
            gate.release.set()
            t.join(timeout=5)

        self.assertFalse(t.is_alive(), "发布线程在放行后仍未结束")
        self.assertNotIn("error", outcome, f"发布异常: {outcome.get('error')!r}")
        self.assertEqual(outcome["version"].version, "v3.0")
        self.assertEqual(self.store.current().version, "v3.0")
        self.assertEqual(
            [v.version for v in self.store.versions()], ["v1.0", "v2.0", "v3.0"]
        )
        # 提交后临时文件被 rename 消费，无残留。
        self.assertEqual(list(self.data.glob(".recipes-*.tmp.json")), [])
        # 重新加载 = 重启后仍能查到新版。
        reloaded = RecipeStore(self.path)
        self.assertEqual(
            [v.version for v in reloaded.versions()], ["v1.0", "v2.0", "v3.0"]
        )

    def test_write_failure_changes_nothing_and_same_version_retries(self):
        self.store.write_fault = raising_fault()
        with self.assertRaises(OSError):
            self.store.publish("v4.0", 96.0, 104.0, note="注定失败")

        # 内存现行版/列表不变。
        self.assertEqual(self.store.current().version, "v2.0")
        self.assertEqual(
            [v.version for v in self.store.versions()], ["v1.0", "v2.0"]
        )
        # 磁盘正式文件不变，临时文件已清理。
        on_disk = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual([v["version"] for v in on_disk["versions"]], ["v1.0", "v2.0"])
        self.assertEqual(list(self.data.glob(".recipes-*.tmp.json")), [])

        # 故障解除（撤掉注入钩子）后，同一进程用同一版号重试成功。
        self.store.write_fault = None
        v4 = self.store.publish("v4.0", 96.0, 104.0, note="同版号重试成功")
        self.assertEqual(v4.version, "v4.0")
        self.assertEqual(self.store.current().version, "v4.0")
        reloaded = RecipeStore(self.path)
        self.assertEqual(
            [v.version for v in reloaded.versions()], ["v1.0", "v2.0", "v4.0"]
        )
        # 95.5 在旧 v3? 这里现行是 v4 [96,104]：95.5 必须判 FAIL，
        # 证明重试成功后新限值真正用于新件。
        recipe = self.store.current()
        self.assertFalse(recipe.min_nm <= 95.5 <= recipe.max_nm)

    def test_fail_once_fault_auto_recovers_for_same_version_retry(self):
        fault = WriteFault.from_spec("fail-once")
        self.assertIsNotNone(fault)
        self.store.write_fault = fault
        with self.assertRaises(RecipeWriteError):
            self.store.publish("v5.0", 97.0, 103.0)
        self.assertTrue(fault.failed.wait(5))
        self.assertEqual(
            [v.version for v in self.store.versions()], ["v1.0", "v2.0"]
        )
        # 不更换故障配置，直接用同一版号重试：首次故障次数已耗尽，发布成功。
        v5 = self.store.publish("v5.0", 97.0, 103.0)
        self.assertEqual(v5.version, "v5.0")
        self.assertEqual(self.store.current().version, "v5.0")
        self.assertEqual(
            [v.version for v in RecipeStore(self.path).versions()],
            ["v1.0", "v2.0", "v5.0"],
        )

    def test_concurrent_different_versions_both_persist_after_reload(self):
        barrier = threading.Barrier(2)
        outcomes: list[dict] = []
        outcomes_lock = threading.Lock()

        def publish(version: str, lo: float, hi: float):
            barrier.wait(timeout=5)
            try:
                v = self.store.publish(version, lo, hi, note=f"并发 {version}")
                with outcomes_lock:
                    outcomes.append({"version": version, "ok": True, "at": time.time()})
            except BaseException as exc:  # noqa: BLE001
                with outcomes_lock:
                    outcomes.append({"version": version, "ok": False, "error": repr(exc)})

        threads = [
            threading.Thread(target=publish, args=("vA.0", 94.0, 106.0), name="pub-A"),
            threading.Thread(target=publish, args=("vB.0", 97.0, 103.0), name="pub-B"),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
            self.assertFalse(t.is_alive(), "并发发布线程超时")

        self.assertEqual(len(outcomes), 2, outcomes)
        self.assertTrue(all(o["ok"] for o in outcomes), outcomes)
        versions = [v.version for v in self.store.versions()]
        self.assertIn("vA.0", versions)
        self.assertIn("vB.0", versions)
        # 模拟重启：新进程/新对象从同一文件加载，两版都可查到且限值正确。
        reloaded = RecipeStore(self.path)
        by_version = {v.version: v for v in reloaded.versions()}
        self.assertEqual(set(by_version), {"v1.0", "v2.0", "vA.0", "vB.0"})
        self.assertEqual((by_version["vA.0"].min_nm, by_version["vA.0"].max_nm), (94.0, 106.0))
        self.assertEqual((by_version["vB.0"].min_nm, by_version["vB.0"].max_nm), (97.0, 103.0))
        # 磁盘 JSON 中两版都在（后写的全集包含先提交的版本）。
        on_disk = json.loads(self.path.read_text(encoding="utf-8"))
        disk_versions = {v["version"] for v in on_disk["versions"]}
        self.assertIn("vA.0", disk_versions)
        self.assertIn("vB.0", disk_versions)

    def test_env_fault_spec_parsing(self):
        self.assertIsNone(WriteFault.from_spec(None))
        self.assertIsNone(WriteFault.from_spec(""))
        self.assertIsNone(WriteFault.from_spec("off"))
        slow = WriteFault.from_spec("slow=0.25")
        self.assertEqual(slow.delay_seconds, 0.25)
        once = WriteFault.from_spec("fail-once")
        self.assertEqual(once._fail_remaining, 1)
        n = WriteFault.from_spec("fail-times=3")
        self.assertEqual(n._fail_remaining, 3)
        with self.assertRaises(Exception):
            WriteFault.from_spec("bogus-mode")
        with self.assertRaises(Exception):
            WriteFault.from_spec("slow=abc")

    def test_store_reads_env_fault(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "recipes.json"
            p.write_text(json.dumps(seed_document()), encoding="utf-8")
            old = os.environ.get("TORQUE_RECIPE_WRITE_FAULT")
            os.environ["TORQUE_RECIPE_WRITE_FAULT"] = "fail-once"
            try:
                store = RecipeStore(p)
                self.assertIsInstance(store.write_fault, WriteFault)
            finally:
                if old is None:
                    os.environ.pop("TORQUE_RECIPE_WRITE_FAULT", None)
                else:
                    os.environ["TORQUE_RECIPE_WRITE_FAULT"] = old


def seed_document() -> dict:
    from app.seed import build_recipe_document

    return build_recipe_document()


class RuntimeWindowJudgmentTest(unittest.TestCase):
    """慢写窗口内，页面录入路径（ingest）与 inotify 收件路径都用旧版判定。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name) / "data"
        seed_data(self.data, force=True)
        self.runtime = InspectorRuntime(self.data, review_step_delay=0.0)
        self.runtime.start()
        self.store = self.runtime.store

    def tearDown(self):
        self.runtime.stop()
        self.tmp.cleanup()

    def test_both_web_and_inbox_judge_with_committed_version_during_slow_write(self):
        gate = GateFault()
        self.store.write_fault = gate
        pub_error: list[BaseException] = []

        def publish():
            try:
                self.store.publish("v3.0", 95.0, 105.0, note="窗口验件测试")
            except BaseException as exc:  # noqa: BLE001
                pub_error.append(exc)

        t = threading.Thread(target=publish, name="slow-publish", daemon=True)
        t.start()
        try:
            self.assertTrue(gate.entered.wait(5))

            # 路径 1：网页录入 API 调用的同一个 runtime.ingest。
            web_rec = self.runtime.ingest(
                "W-WAIT-WEB-92", 92.0, source="recheck-page"
            )
            self.assertEqual(web_rec["recipe_version_used"], "v2.0")
            self.assertEqual(web_rec["verdict"], "PASS")  # 92 ∈ [90,110]（v2）；v3 下应 FAIL

            # 路径 2：收件目录投放真实 JSON，由 inotify 线程处理。
            inbox_file = self.data / "inbox" / "W-WAIT-INBOX-92.json"
            inbox_file.write_text(
                json.dumps({"workpiece_id": "W-WAIT-INBOX-92", "torque_nm": 92.0}),
                encoding="utf-8",
            )
            inbox_rec = wait_for(
                lambda: self.runtime.records.find_by_workpiece("W-WAIT-INBOX-92", limit=1)[0]
                if self.runtime.records.find_by_workpiece("W-WAIT-INBOX-92", limit=1)
                else None
            )
            self.assertIsNotNone(inbox_rec, "inotify 样例未在超时内完成判定")
            self.assertEqual(inbox_rec["recipe_version_used"], "v2.0")
            self.assertEqual(inbox_rec["verdict"], "PASS")

            # 窗口内再录一个 v2/v3 都合格的 100，版本同样必须是 v2。
            web_ok = self.runtime.ingest("W-WAIT-WEB-100", 100.0, source="recheck-page")
            self.assertEqual(web_ok["recipe_version_used"], "v2.0")
        finally:
            gate.release.set()
            t.join(timeout=5)

        self.assertFalse(t.is_alive())
        self.assertEqual(pub_error, [])

        # 发布完成后：新件立即按 v3.0 判定（92 < 95 -> FAIL）。
        after = self.runtime.ingest("W-AFTER-V3-92", 92.0, source="recheck-page")
        self.assertEqual(after["recipe_version_used"], "v3.0")
        self.assertEqual(after["verdict"], "FAIL")

        # 判定记录落盘可核对：窗口两条关键记录的版号都是 v2.0。
        for wid in ("W-WAIT-WEB-92", "W-WAIT-INBOX-92"):
            recs = self.runtime.records.find_by_workpiece(wid, limit=5)
            self.assertTrue(recs, wid)
            self.assertEqual(recs[0]["recipe_version_used"], "v2.0", wid)


class ApiPublishFailureTest(unittest.TestCase):
    """HTTP 层：写盘失败返回结构化 JSON 错误；页面契约与同版号重试。"""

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

    def test_publish_write_failure_500_unchanged_then_same_version_retry_200(self):
        self.runtime.store.write_fault = raising_fault()
        resp = self.client.post(
            "/api/recipes/publish",
            json={"version": "vX.0", "min_nm": 96, "max_nm": 104, "note": "HTTP 失败"},
        )
        self.assertEqual(resp.status_code, 500, resp.data)
        body = resp.get_json()
        self.assertFalse(body["ok"])
        self.assertIn("写盘失败", body["error"])
        self.assertEqual(body["current_version"], "v2.0")
        self.assertTrue(body["retry_same_version"])

        tl = self.client.get("/api/recipes").get_json()
        self.assertEqual(tl["current_version"], "v2.0")
        self.assertEqual([v["version"] for v in tl["versions"]], ["v1.0", "v2.0"])

        # 失败后新录入仍按 v2.0：95.5 ∈ [90,110] -> PASS（候选 vX [96,104] 下会 FAIL）。
        rc = self.client.post(
            "/api/recheck", json={"workpiece_id": "W-API-FAIL-WINDOW", "torque_nm": 95.5}
        ).get_json()
        self.assertEqual(rc["judgment"]["recipe_version"], "v2.0")
        self.assertEqual(rc["judgment"]["verdict"], "PASS")

        # 故障解除，同一版号重试 -> 200 且立即生效。
        self.runtime.store.write_fault = None
        ok = self.client.post(
            "/api/recipes/publish",
            json={"version": "vX.0", "min_nm": 96, "max_nm": 104, "note": "HTTP 同版号重试"},
        )
        self.assertEqual(ok.status_code, 200, ok.data)
        self.assertTrue(ok.get_json()["ok"])
        rc2 = self.client.post(
            "/api/recheck", json={"workpiece_id": "W-API-RETRY-AFTER", "torque_nm": 95.5}
        ).get_json()
        self.assertEqual(rc2["judgment"]["recipe_version"], "vX.0")
        self.assertEqual(rc2["judgment"]["verdict"], "FAIL")

    def test_api_slow_publish_does_not_block_recheck_readers(self):
        gate = GateFault()
        self.runtime.store.write_fault = gate
        pub_resp: dict = {}

        def publish_request():
            try:
                pub_resp["status"], pub_resp["body"] = None, None
                resp = self.client.post(
                    "/api/recipes/publish",
                    json={"version": "vY.0", "min_nm": 95, "max_nm": 105},
                )
                pub_resp["status"] = resp.status_code
                pub_resp["body"] = resp.get_json()
            except BaseException as exc:  # noqa: BLE001
                pub_resp["error"] = repr(exc)

        t = threading.Thread(target=publish_request, name="http-publish", daemon=True)
        t.start()
        try:
            self.assertTrue(gate.entered.wait(5))
            # 发布请求在写盘注入点等待期间，返检 API 必须快速完成且用旧版 v2.0。
            rc = self.client.post(
                "/api/recheck", json={"workpiece_id": "W-API-SLOW-WAIT", "torque_nm": 92.0}
            )
            self.assertEqual(rc.status_code, 200)
            j = rc.get_json()["judgment"]
            self.assertEqual(j["recipe_version"], "v2.0")
            self.assertEqual(j["verdict"], "PASS")
            # 时间线接口同样看不到候选 vY。
            tl = self.client.get("/api/recipes").get_json()
            self.assertEqual(tl["current_version"], "v2.0")
            self.assertNotIn("vY.0", [v["version"] for v in tl["versions"]])
        finally:
            gate.release.set()
            t.join(timeout=5)

        self.assertFalse(t.is_alive())
        self.assertEqual(pub_resp.get("status"), 200, pub_resp)
        self.assertTrue(pub_resp["body"]["ok"])
        rc_after = self.client.post(
            "/api/recheck", json={"workpiece_id": "W-API-SLOW-AFTER", "torque_nm": 92.0}
        ).get_json()["judgment"]
        self.assertEqual(rc_after["recipe_version"], "vY.0")
        self.assertEqual(rc_after["verdict"], "FAIL")

    def test_api_concurrent_distinct_versions_both_succeed_and_persist(self):
        # 两个线程经真实 Flask 路由并发发布不同版号（各自独立 test client）。
        barrier = threading.Barrier(2)
        results: list[tuple[str, int, dict]] = []
        results_lock = threading.Lock()

        def publish(version: str, lo: float, hi: float) -> None:
            client = self.app.test_client()
            barrier.wait(timeout=5)
            resp = client.post(
                "/api/recipes/publish",
                json={"version": version, "min_nm": lo, "max_nm": hi, "note": "HTTP 并发"},
            )
            with results_lock:
                results.append((version, resp.status_code, resp.get_json()))

        threads = [
            threading.Thread(target=publish, args=("vC1.0", 94.0, 106.0), name="api-pub-C1"),
            threading.Thread(target=publish, args=("vC2.0", 97.0, 103.0), name="api-pub-C2"),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
            self.assertFalse(t.is_alive())

        self.assertEqual({v for v, _, _ in results}, {"vC1.0", "vC2.0"})
        for version, status, body in results:
            self.assertEqual(status, 200, f"{version}: {body}")
            self.assertTrue(body["ok"], body)

        # 新对象从磁盘加载 = 重启后两版都可查到，且限值正确。
        reloaded = RecipeStore(self.data / "recipes.json")
        by_version = {v.version: v for v in reloaded.versions()}
        self.assertIn("vC1.0", by_version)
        self.assertIn("vC2.0", by_version)
        self.assertEqual((by_version["vC1.0"].min_nm, by_version["vC1.0"].max_nm), (94.0, 106.0))
        self.assertEqual((by_version["vC2.0"].min_nm, by_version["vC2.0"].max_nm), (97.0, 103.0))


if __name__ == "__main__":
    unittest.main()
