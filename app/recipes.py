"""多版 JSON 配方存储（发布提交点 = 写盘成功）。

* 一个配方目录（``data/recipes.json``）内保留全部历史版本；
* 每个版本带 ``effective_at``（生效时刻）与 ``published_at``（发布时刻）；
* ``publish`` 校验后先把**候选全集**经临时文件 + ``os.replace`` 原子写盘，
  只有写盘（含 rename）成功返回后，才把新版本切换进进程内可见的版本列表
  —— 即“写盘成功才发布、发布成功即生效”；
* 写盘在途（例如本地慢写演练注入的延迟）期间，``current()`` / ``version_at()``
  仍返回**上一个已成功发布的生效版**，网页录入与 inbox 收件判定都不会用到
  这份尚未落盘的候选限值；
* 写盘失败时进程内版本列表与现行版**完全不变**（候选从未提交），临时文件清理，
  因此故障解除后可在同一进程用**同一版号**重试；
* 发布用独立的 ``_publish_lock`` 串行化“构造候选 → 写盘 → 提交”，状态读锁
  ``_lock`` 只在切换引用时短暂持有：两笔不同版号的并发发布会依次把各自的
  全集快照写盘，都成功后重启仍能查到两版；
* ``version_at(t)`` 返回时刻 ``t`` 依法应生效的版本——复核据此还原
  “每条历史判定当时应当使用的版号”，而不是简单地用当前版本重判。

故障注入（仅本地慢写/写失败样例与自测使用，默认关闭）：

* 环境变量 ``TORQUE_RECIPE_WRITE_FAULT``：
  ``slow=<秒>`` / ``fail`` / ``fail-once`` / ``fail-times=<n>``；
* 或直接给 ``RecipeStore.write_fault`` 赋一个
  ``hook(event: dict) -> None`` 可调用对象（抛 ``OSError`` 即模拟写失败）。
"""

from __future__ import annotations

import errno
import json
import os
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .timeutil import iso, now_cn, parse_iso

# 写盘故障钩子签名：接收 {"stage": ..., "tmp": ..., "path": ...}，可阻塞/抛错。
WriteFaultHook = Callable[[dict[str, Any]], None]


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
    """配方发布/校验错误（输入类问题，HTTP 400）。"""


class RecipeWriteError(OSError):
    """配方写盘失败（持久化类问题，HTTP 500）；本次发布未提交。"""


class WriteFault:
    """本地写盘故障注入控制器（慢写 / 写失败），演练与自测专用。

    用法（代码）::

        fault = WriteFault.from_spec("slow=2.0")   # 或 "fail-once"
        store.write_fault = fault
        t = threading.Thread(target=store.publish, args=("v9", 1, 2))
        t.start(); fault.entered.wait(5)          # 写盘已进入注入点
        ...  # 此时验件仍用上一已发布版本
        t.join()

    也可直接把任意 ``hook(event)`` 可调用对象赋给 ``store.write_fault``。
    """

    def __init__(
        self,
        spec: str = "",
        *,
        delay_seconds: float = 0.0,
        fail_times: int = 0,
        error: OSError | None = None,
    ) -> None:
        self.spec = spec
        self.delay_seconds = max(0.0, float(delay_seconds))
        self._fail_remaining = int(fail_times)
        self._error = error or OSError(errno.EIO, f"注入的配方写盘故障（{spec or 'custom'}）")
        self.attempts = 0
        self.entered = threading.Event()
        self.failed = threading.Event()
        self._lock = threading.Lock()
        self.events: list[dict[str, Any]] = []

    @classmethod
    def from_spec(cls, spec: str | None) -> "WriteFault | None":
        """解析 ``TORQUE_RECIPE_WRITE_FAULT`` 规格；空/关闭返回 None。"""
        if spec is None:
            return None
        text = str(spec).strip()
        if not text or text.lower() in ("off", "none", "disabled", "false", "0"):
            return None
        lowered = text.lower()
        if lowered.startswith("slow="):
            try:
                delay = float(text.split("=", 1)[1].strip())
            except ValueError as exc:
                raise RecipeError(f"slow 故障延迟秒数非法: {text!r}") from exc
            return cls(spec=text, delay_seconds=delay)
        if lowered in ("fail", "fail-always", "error", "enospc", "eio"):
            # 每次写盘都失败（用一个足够大的剩余次数表示“始终”）。
            return cls(spec=text, fail_times=10**9)
        if lowered == "fail-once":
            return cls(spec=text, fail_times=1)
        if lowered.startswith("fail-times="):
            try:
                n = int(text.split("=", 1)[1].strip())
            except ValueError as exc:
                raise RecipeError(f"fail-times 次数非法: {text!r}") from exc
            if n < 1:
                raise RecipeError(f"fail-times 至少为 1: {text!r}")
            return cls(spec=text, fail_times=n)
        raise RecipeError(
            f"无法识别的配方写盘故障规格 TORQUE_RECIPE_WRITE_FAULT={spec!r}；"
            "支持 slow=<秒>、fail、fail-once、fail-times=<n>"
        )

    def __call__(self, event: dict[str, Any]) -> None:
        self.attempts += 1
        self.entered.set()
        self.events.append(
            {"attempt": self.attempts, "at": iso(now_cn()), **event}
        )
        if self.delay_seconds > 0:
            # 模拟慢盘/卡顿：阻塞写盘调用，期间发布尚未返回、新版本不可见。
            time.sleep(self.delay_seconds)
        with self._lock:
            should_fail = self._fail_remaining > 0
            if should_fail:
                self._fail_remaining -= 1
        if should_fail:
            self.failed.set()
            raise RecipeWriteError(
                errno.EIO,
                f"注入的配方写盘故障（规格 {self.spec or 'custom'}）：模拟磁盘写入失败（EIO）",
            )


class RecipeStore:
    def __init__(
        self,
        path: str | Path,
        *,
        write_fault: WriteFaultHook | WriteFault | None = None,
    ):
        self.path = Path(path)
        # _lock 保护已提交的 _versions 引用（读者短临界区）；
        # _publish_lock 串行化发布的“候选构造 → 写盘 → 提交”全过程，
        # 但不被验件查询路径持有，因此慢写不会阻塞/改变验件选版。
        self._lock = threading.RLock()
        self._publish_lock = threading.Lock()
        self._recipe_id = "torque-main"
        self._name = "主轴扭矩配方"
        self._versions: list[RecipeVersion] = []
        # 写盘期间暂存候选全集；写盘成功后才赋给 _versions。
        self._pending_versions: list[RecipeVersion] | None = None
        if write_fault is not None:
            self.write_fault: WriteFaultHook | None = write_fault
        else:
            self.write_fault = WriteFault.from_spec(
                os.environ.get("TORQUE_RECIPE_WRITE_FAULT")
            )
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

    def _payload_for(self, versions: list[RecipeVersion]) -> dict[str, Any]:
        return {
            "recipe_id": self._recipe_id,
            "name": self._name,
            "updated_at": iso(now_cn()),
            "versions": [v.to_dict() for v in versions],
        }

    def _fsync_parent_dir(self) -> None:
        """rename 后 fsync 目录，保证替换项的持久化（失败不影响正确性语义）。"""
        flags = os.O_RDONLY
        if hasattr(os, "O_DIRECTORY"):
            flags |= os.O_DIRECTORY
        try:
            dir_fd = os.open(str(self.path.parent), flags)
        except OSError:
            return
        try:
            os.fsync(dir_fd)
        except OSError:
            pass
        finally:
            os.close(dir_fd)

    def _atomic_write_locked(self) -> None:
        """把 ``_pending_versions`` 候选全集原子写盘（临时文件 + fsync + rename）。

        本方法**不修改** ``_versions``：调用方保证候选已放在
        ``_pending_versions``，而可见版本列表仍指向上一个已提交全集。
        任何异常都会清理临时文件并原样抛出，调用方据此放弃提交。
        """
        versions = self._pending_versions
        if versions is None:  # 兼容直接调用/旧测试：写当前已提交全集
            with self._lock:
                versions = list(self._versions)
        payload = self._payload_for(versions)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=str(self.path.parent), prefix=".recipes-", suffix=".tmp.json"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                if self.write_fault is not None:
                    # 每个写盘尝试只注入一次（临时文件已创建、内容尚未写入）：
                    # slow 在这里阻塞，fail 在这里抛 OSError。
                    self.write_fault(
                        {"stage": "write", "tmp": tmp_name, "path": str(self.path)}
                    )
                json.dump(payload, f, ensure_ascii=False, indent=2)
                f.write("\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_name, self.path)  # 提交点：至此新全集已在磁盘生效
            self._fsync_parent_dir()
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
        """返回时刻 ``at`` 当时依法生效的最新版本（仅含已成功发布的版本）。"""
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

    # ---------- 发布（写盘成功后才提交内存） ----------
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

        # 发布串行化：保证两笔并发发布都基于“最新已提交全集”构造快照，
        # 后一笔写盘包含前一笔版本，杜绝后写覆盖先写导致的版本丢失。
        with self._publish_lock:
            with self._lock:
                if any(v.version == version for v in self._versions):
                    raise RecipeError(
                        f"版本号 {version} 已存在；旧版不可覆盖，请使用新版本号"
                    )
                candidate = sorted(
                    self._versions + [new_version], key=lambda v: v.effective_at
                )
                # 候选只暂存于 _pending_versions；_versions 仍是现行已提交全集，
                # 因此写盘在途期间所有验件查询选到的都是上一成功发布版。
                self._pending_versions = candidate

            try:
                self._atomic_write_locked()
            except BaseException:
                # 写盘失败：放弃候选，现行版/版本列表保持不变；
                # 同版号之后可在本进程直接重试（重复检查只看已提交版本）。
                with self._lock:
                    self._pending_versions = None
                raise

            # 提交点：磁盘 rename 已成功，切换进程内可见全集（引用替换，原子）。
            with self._lock:
                self._versions = candidate
                self._pending_versions = None
        return new_version
