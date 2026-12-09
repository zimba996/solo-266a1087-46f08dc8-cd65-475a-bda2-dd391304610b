"""完整历史判定记录的追加式 JSONL 日志。

每行一条判定记录（append-only），字段包括序号、判定时刻、工件号、
实测扭矩、实际使用版号、当时限值、判定结果与来源。
复核时逐行读取；无法解析的残缺行计入 incomplete_lines，
只有完整解析且关键字段齐全的记录才计入“本轮读取的完整历史判定记录数”。
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any

from .timeutil import iso, now_cn

REQUIRED_FIELDS = ("seq", "workpiece_id", "torque_nm", "verdict", "recipe_version_used", "ts")


class RecordLog:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        if not self.path.exists():
            self.path.touch()

    def append(self, record: dict[str, Any]) -> dict[str, Any]:
        """追加一条记录并分配单调递增 seq；返回落盘后的完整记录。"""
        with self._lock:
            records, _ = self._read_locked()
            next_seq = max((int(r["seq"]) for r in records if "seq" in r), default=0) + 1
            full = {
                "seq": next_seq,
                "ts": record.get("ts") or iso(now_cn()),
                "workpiece_id": str(record["workpiece_id"]),
                "torque_nm": round(float(record["torque_nm"]), 3),
                "recipe_id": record.get("recipe_id", "torque-main"),
                "recipe_version_used": str(record["recipe_version_used"]),
                "limits": record.get("limits", {}),
                "verdict": record["verdict"],
                "released": bool(record.get("released", record["verdict"] == "PASS")),
                "source": record.get("source", "unknown"),
            }
            extra = record.get("extra")
            if extra:
                full["extra"] = extra
            with self.path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(full, ensure_ascii=False) + "\n")
                f.flush()
                os.fsync(f.fileno())
            return full

    def _read_locked(self) -> tuple[list[dict[str, Any]], int]:
        records: list[dict[str, Any]] = []
        complete = 0
        if not self.path.exists():
            return records, complete
        with self.path.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                    if not isinstance(obj, dict):
                        raise ValueError("记录不是 JSON 对象")
                    if any(k not in obj for k in REQUIRED_FIELDS):
                        raise ValueError("缺少必需字段")
                except (json.JSONDecodeError, ValueError):
                    # 残缺/损坏行：不计入完整记录
                    continue
                records.append(obj)
                complete += 1
        return records, complete

    def read_complete(self) -> tuple[list[dict[str, Any]], int]:
        """返回 (全部完整记录, 完整记录条数)。"""
        with self._lock:
            return self._read_locked()

    def latest_seq(self) -> int:
        records, _ = self.read_complete()
        return max((int(r["seq"]) for r in records), default=0)

    def find_by_workpiece(self, workpiece_id: str, limit: int = 10) -> list[dict[str, Any]]:
        wid = str(workpiece_id).strip()
        records, _ = self.read_complete()
        hits = [r for r in records if str(r.get("workpiece_id")) == wid]
        return hits[-limit:][::-1]

    def tail(self, limit: int = 50) -> list[dict[str, Any]]:
        records, _ = self.read_complete()
        return records[-limit:][::-1]
