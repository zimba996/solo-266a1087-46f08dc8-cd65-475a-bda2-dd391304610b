"""原检验进程的核心运行时。

``InspectorRuntime`` 被两种入口复用：
* ``python -m app.server``：Flask 与本运行时同进程，inotify 监视线程持续验件，
  Flask 的复核 API 直接调用同一个 ``ReviewManager`` —— 即“在原进程里启动复核”；
* ``python -m app.inspector``：只跑检验守护（无 Web），用于独立部署/排障。

收件目录 ``<data>/inbox`` 中每出现一个完整的测量 JSON
（``IN_CLOSE_WRITE`` / ``IN_MOVED_TO``），就按“检验时刻当前生效的配方”
判定并追加一条完整历史判定记录。复核线程与该线程并发，互不阻塞。
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

from .inotify_watch import (
    IN_CLOSE_WRITE,
    IN_MODIFY,
    IN_MOVED_TO,
    InotifyLoop,
    InotifyWatcher,
)
from .judge import judge_torque
from .recipes import RecipeStore
from .records import RecordLog
from .review import ReviewManager
from .timeutil import iso, now_cn

MEASUREMENT_FIELDS_ID = ("workpiece_id", "workpiece", "workpieceId", "id")
MEASUREMENT_FIELDS_TORQUE = ("torque_nm", "torque", "measured_torque", "torqueNm")


class InspectorRuntime:
    def __init__(self, data_dir: str | Path, review_step_delay: float = 0.02):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.inbox = self.data_dir / "inbox"
        self.inbox.mkdir(parents=True, exist_ok=True)

        self.store = RecipeStore(self.data_dir / "recipes.json")
        self.records = RecordLog(self.data_dir / "records.jsonl")
        self.review = ReviewManager(
            self.store,
            self.records,
            state_path=self.data_dir / "review_state.json",
            step_delay=review_step_delay,
        )

        self._watcher: InotifyWatcher | None = None
        self._loop: InotifyLoop | None = None
        self._stop = threading.Event()
        self._stats_lock = threading.Lock()
        self.stats: dict[str, Any] = {
            "started_at": iso(now_cn()),
            "watch_events": 0,
            "inbox_files_processed": 0,
            "measurements_judged": 0,
            "parse_errors": 0,
            "inotify_overflow_events": 0,
            "last_event_at": None,
            "last_judgment_at": None,
            "watcher_alive": False,
        }

    # ---------- 生命周期 ----------
    def start(self) -> None:
        if self._loop is not None and self._loop.is_alive():
            return
        self._stop.clear()
        watcher = InotifyWatcher()
        wd = watcher.add_watch(
            str(self.inbox),
            IN_CLOSE_WRITE | IN_MOVED_TO | IN_MODIFY,
        )
        self._watch_wd = wd
        self._watcher = watcher
        self._loop = InotifyLoop(
            watcher,
            on_event=self._on_inotify_event,
            on_overflow=self._on_overflow,
            stop_event=self._stop,
            poll_timeout=0.25,
            name="torque-inotify-inspector",
        )
        self._loop.start()
        with self._stats_lock:
            self.stats["watcher_alive"] = True

    def stop(self) -> None:
        self._stop.set()
        if self._loop is not None:
            self._loop.join(timeout=2.0)
        if self._watcher is not None:
            self._watcher.close()
        with self._stats_lock:
            self.stats["watcher_alive"] = False

    # ---------- inotify 回调 ----------
    def _on_overflow(self, event: Any) -> None:
        with self._stats_lock:
            self.stats["inotify_overflow_events"] += 1
            self.stats["last_event_at"] = iso(now_cn())

    def _on_inotify_event(self, event: Any) -> None:
        with self._stats_lock:
            self.stats["watch_events"] += 1
            self.stats["last_event_at"] = iso(now_cn())
        # 只处理文件写完/移入的完整 JSON；CREATE 时文件可能还在写
        if not (event.mask & (IN_CLOSE_WRITE | IN_MOVED_TO)):
            return
        name = event.name
        if not name or not name.endswith(".json"):
            return
        path = self.inbox / name
        if not path.is_file():
            return
        try:
            self.process_measurement_file(path, source="inotify")
        except Exception:
            with self._stats_lock:
                self.stats["parse_errors"] += 1

    def process_measurement_file(self, path: str | Path, source: str = "inotify") -> dict[str, Any]:
        path = Path(path)
        with path.open("r", encoding="utf-8") as f:
            payload = json.load(f)
        if not isinstance(payload, dict):
            raise ValueError(f"测量文件不是 JSON 对象: {path}")
        workpiece_id = None
        for key in MEASUREMENT_FIELDS_ID:
            if payload.get(key) is not None:
                workpiece_id = str(payload[key])
                break
        torque = None
        for key in MEASUREMENT_FIELDS_TORQUE:
            if payload.get(key) is not None:
                torque = float(payload[key])
                break
        if workpiece_id is None or torque is None:
            raise ValueError(f"测量文件缺少工件号/扭矩字段: {path}")
        record = self.ingest(workpiece_id, torque, source=source, raw_file=path.name)
        with self._stats_lock:
            self.stats["inbox_files_processed"] += 1
        return record

    # ---------- 判定入库（页面手工录入 / API / inotify 共用） ----------
    def ingest(
        self,
        workpiece_id: str,
        torque_nm: float,
        source: str = "api",
        raw_file: str | None = None,
    ) -> dict[str, Any]:
        workpiece_id = str(workpiece_id).strip()
        if not workpiece_id:
            raise ValueError("工件号不能为空")
        torque = float(torque_nm)
        recipe = self.store.current()  # 检验时刻生效的配方（发布即生效）
        verdict = judge_torque(torque, recipe)
        record = self.records.append(
            {
                "workpiece_id": workpiece_id,
                "torque_nm": torque,
                "recipe_id": recipe.recipe_id,
                "recipe_version_used": recipe.version,
                "limits": verdict["limits"],
                "verdict": verdict["verdict"],
                "released": verdict["verdict"] == "PASS",
                "source": source,
                "extra": {"raw_file": raw_file} if raw_file else None,
            }
        )
        with self._stats_lock:
            self.stats["measurements_judged"] += 1
            self.stats["last_judgment_at"] = record["ts"]
        # 把判定结果挂到返回值上，方便 API 直接展示
        record["judgment"] = verdict
        record["recipe_effective_at"] = iso(recipe.effective_at)
        return record

    def status(self) -> dict[str, Any]:
        with self._stats_lock:
            stats = dict(self.stats)
        return {
            "ok": True,
            "now": iso(now_cn()),
            "data_dir": str(self.data_dir),
            "inbox": str(self.inbox),
            "stats": stats,
            "recipe": self.store.timeline(),
            "review": self.review.status_dict(),
        }


def main() -> None:
    """独立检验守护入口：``python -m app.inspector``。"""
    import os

    data_dir = os.environ.get("TORQUE_DATA_DIR", str(Path(__file__).resolve().parent.parent / "data"))
    delay = float(os.environ.get("TORQUE_REVIEW_DELAY", "0.02"))
    runtime = InspectorRuntime(data_dir, review_step_delay=delay)
    runtime.start()
    print(f"[inspector] watching {runtime.inbox} (inotify), data={data_dir}", flush=True)
    try:
        while True:
            time.sleep(1.0)
    except KeyboardInterrupt:
        pass
    finally:
        runtime.stop()


if __name__ == "__main__":
    main()
