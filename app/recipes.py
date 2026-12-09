"""多版 JSON 配方存储。

* 一个配方目录（``data/recipes.json``）内保留全部历史版本；
* 每个版本带 ``effective_at``（生效时刻）与 ``published_at``（发布时刻）；
* ``publish`` 追加新版本并原子落盘，进程内所有线程立即看到新版本（发布即生效）；
* ``version_at(t)`` 返回时刻 ``t`` 依法应生效的版本——复核据此还原
  “每条历史判定当时应当使用的版号”，而不是简单地用当前版本重判。
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .timeutil import iso, now_cn, parse_iso


@dataclass(frozen=True)
class RecipeVersion:
    version: str
    effective_at: Any  # datetime（带 tzinfo）
    min_nm: float
    max_nm: float
    target_nm: float | None = None
    note: str = ""
    published_at: Any = None
    recipe_id: str = "torque-main"

    def to_dict(self) -> dict[str, Any]:
        return {
            "recipe_id": self.recipe_id,
            "version": self.version,
            "published_at": iso(self.published_at or self.effective_at),
            "effective_at": iso(self.effective_at),
            "min_nm": self.min_nm,
            "max_nm": self.max_nm,
            "target_nm": self.target_nm,
            "note": self.note,
        }


class RecipeError(ValueError):
    """配方发布/校验错误。"""


class RecipeStore:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._lock = threading.RLock()
        self._recipe_id = "torque-main"
        self._name = "主轴扭矩配方"
        self._versions: list[RecipeVersion] = []
        self.load()

    # ---------- 持久化 ----------
    def load(self) -> None:
        with self.path.open("r", encoding="utf-8") as f:
            data = json.load(f)
        with self._lock:
            self._recipe_id = data.get("recipe_id", "torque-main")
            self._name = data.get("name", "主轴扭矩配方")
            versions = [self._parse_version(v) for v in data.get("versions", [])]
            versions.sort(key=lambda v: v.effective_at)
            if not versions:
                raise RecipeError(f"配方文件 {self.path} 中没有任何版本")
            self._versions = versions

    @staticmethod
    def _parse_version(raw: dict[str, Any]) -> RecipeVersion:
        try:
            return RecipeVersion(
                version=str(raw["version"]),
                effective_at=parse_iso(raw["effective_at"]),
                published_at=parse_iso(raw["published_at"]) if raw.get("published_at") else None,
                min_nm=float(raw["min_nm"]),
                max_nm=float(raw["max_nm"]),
                target_nm=float(raw["target_nm"]) if raw.get("target_nm") is not None else None,
                note=str(raw.get("note", "")),
                recipe_id=str(raw.get("recipe_id", "torque-main")),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise RecipeError(f"配方版本数据非法: {raw!r}: {exc}") from exc

    def _atomic_write_locked(self) -> None:
        payload = {
            "recipe_id": self._recipe_id,
            "name": self._name,
            "updated_at": iso(now_cn()),
            "versions": [v.to_dict() for v in self._versions],
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=str(self.path.parent), prefix=".recipes-", suffix=".tmp.json"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
                f.write("\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_name, self.path)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    # ---------- 查询 ----------
    @property
    def recipe_id(self) -> str:
        return self._recipe_id

    def versions(self) -> list[RecipeVersion]:
        with self._lock:
            return list(self._versions)

    def get(self, version: str) -> RecipeVersion:
        with self._lock:
            for v in self._versions:
                if v.version == version:
                    return v
        raise RecipeError(f"未知配方版本: {version}")

    def version_at(self, at: Any) -> RecipeVersion:
        """返回时刻 ``at`` 当时依法生效的最新版本。"""
        when = at if hasattr(at, "tzinfo") and at.tzinfo else parse_iso(str(at))
        with self._lock:
            active = [v for v in self._versions if v.effective_at <= when]
            if not active:
                # 早于所有版本生效时刻：以最早版本兜底（实际种子数据不会出现）
                return self._versions[0]
            return max(active, key=lambda v: v.effective_at)

    def current(self) -> RecipeVersion:
        return self.version_at(now_cn())

    def timeline(self) -> dict[str, Any]:
        with self._lock:
            cur = self.current()
            return {
                "recipe_id": self._recipe_id,
                "name": self._name,
                "now": iso(now_cn()),
                "current_version": cur.version,
                "current_effective_at": iso(cur.effective_at),
                "versions": [v.to_dict() for v in self._versions],
            }

    # ---------- 发布 ----------
    def publish(
        self,
        version: str,
        min_nm: float,
        max_nm: float,
        effective_at: str | None = None,
        note: str = "",
        target_nm: float | None = None,
    ) -> RecipeVersion:
        version = str(version).strip()
        if not version:
            raise RecipeError("版本号不能为空")
        try:
            lo = float(min_nm)
            hi = float(max_nm)
        except (TypeError, ValueError) as exc:
            raise RecipeError("限值必须是数字") from exc
        if not (lo < hi):
            raise RecipeError("下限必须小于上限")
        if lo < 0:
            raise RecipeError("扭矩限值不能为负")
        target = None
        if target_nm is not None and str(target_nm).strip() != "":
            target = float(target_nm)
            if not (lo <= target <= hi):
                raise RecipeError("目标扭矩应位于上下限之间")
        eff = parse_iso(effective_at) if effective_at else now_cn()
        published = now_cn()

        with self._lock:
            if any(v.version == version for v in self._versions):
                raise RecipeError(f"版本号 {version} 已存在；旧版不可覆盖，请使用新版本号")
            new_version = RecipeVersion(
                version=version,
                effective_at=eff,
                published_at=published,
                min_nm=lo,
                max_nm=hi,
                target_nm=target,
                note=str(note or ""),
                recipe_id=self._recipe_id,
            )
            self._versions.append(new_version)
            self._versions.sort(key=lambda v: v.effective_at)
            self._atomic_write_locked()
        return new_version
