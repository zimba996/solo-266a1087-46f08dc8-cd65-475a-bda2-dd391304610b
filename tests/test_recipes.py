"""RecipeStore 多版本时间线与发布规则测试。"""

import json
import tempfile
import unittest
from pathlib import Path

from app.recipes import RecipeError, RecipeStore
from app.seed import build_recipe_document
from app.timeutil import parse_iso


class RecipeStoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "recipes.json"
        self.path.write_text(json.dumps(build_recipe_document(), ensure_ascii=False), encoding="utf-8")
        self.store = RecipeStore(self.path)

    def tearDown(self):
        self.tmp.cleanup()

    def test_timeline_selects_version_effective_at(self):
        # v2 生效之前 -> v1.0
        self.assertEqual(self.store.version_at(parse_iso("2026-11-15T10:00:00+08:00")).version, "v1.0")
        # v2 生效当天/之后 -> v2.0
        self.assertEqual(self.store.version_at(parse_iso("2026-12-01T08:00:00+08:00")).version, "v2.0")
        self.assertEqual(self.store.version_at(parse_iso("2026-12-08T20:00:00+08:00")).version, "v2.0")
        self.assertEqual(self.store.current().version, "v2.0")

    def test_publish_appends_and_persists_and_is_immediate(self):
        v3 = self.store.publish("v3.0", 95.0, 105.0, note="测试第三版")
        self.assertEqual(self.store.current().version, "v3.0")
        self.assertEqual(v3.min_nm, 95.0)
        # 旧版本仍在
        versions = [v.version for v in self.store.versions()]
        self.assertEqual(versions, ["v1.0", "v2.0", "v3.0"])
        # 重新从磁盘加载，验证原子落盘
        reloaded = RecipeStore(self.path)
        self.assertEqual(reloaded.current().version, "v3.0")
        self.assertEqual(len(reloaded.versions()), 3)

    def test_duplicate_version_rejected(self):
        with self.assertRaises(RecipeError):
            self.store.publish("v2.0", 95.0, 105.0)

    def test_invalid_limits_rejected(self):
        with self.assertRaises(RecipeError):
            self.store.publish("vX", 100.0, 90.0)
        with self.assertRaises(RecipeError):
            self.store.publish("vY", -1.0, 10.0)
        with self.assertRaises(RecipeError):
            self.store.publish("", 1.0, 2.0)

    def test_publish_with_explicit_effective_at(self):
        v = self.store.publish("v9.0", 1.0, 2.0, effective_at="2030-01-01T00:00:00+08:00")
        # 未来生效：当前仍是 v2.0，到 2030 年才是 v9
        self.assertEqual(self.store.current().version, "v2.0")
        self.assertEqual(self.store.version_at(v.effective_at).version, "v9.0")


if __name__ == "__main__":
    unittest.main()
