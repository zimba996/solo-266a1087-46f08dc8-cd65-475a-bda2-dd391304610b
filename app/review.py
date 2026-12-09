"""复核会话：在原进程内对“复核启动前已放行”的历史记录做回溯判定。

关键规则（对应需求）：
1. 启动瞬间快照历史日志，``cutoff_seq`` 固定为当时最大序号；
   复核期间新产生的判定记录即使追加进同一 JSONL 也不会进入本轮名单。
2. 只评估原始判定为 PASS（已放行）的记录。
3. 对每条记录，用 ``RecipeStore.version_at(记录判定时刻)`` 找到
   “按各自原判定时生效的配方”，用它重新判定扭矩；
   原记录放行但应当判不合格的，进入名单，并同时给出
   实际版号（记录里的 recipe_version_used）与应使用版号。
4. 扫描可暂停/继续；暂停只阻塞复核线程，不触碰检验收件线程。
5. ``complete_records_read`` 是本轮从 JSONL 中读到的完整记录条数。
"""

from __future__ import annotations

import json
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from .judge import judge_torque
from .recipes import RecipeStore
from .records import RecordLog
from .timeutil import iso, now_cn, parse_iso


class ReviewSession:
    def __init__(
        self,
        round_no: int,
        cutoff_seq: int,
        cutoff_at: str,
        complete_records_read: int,
        cutoff_records: list[dict[str, Any]],
    ):
        self.id = uuid.uuid4().hex[:12]
        self.round_no = round_no
        self.started_at: datetime = now_cn()
        self.finished_at: datetime | None = None
        self.status = "running"  # running | paused | done | error
        self.cutoff_seq = cutoff_seq
        self.cutoff_at = cutoff_at
        self.complete_records_read = complete_records_read
        self.candidate_records = [r for r in cutoff_records if r.get("verdict") == "PASS"]
        self.released_before_cutoff = len(self.candidate_records)
        self.processed = 0
        self.findings: list[dict[str, Any]] = []
        self.error: str | None = None
        # pause_event 置位 = 允许扫描；clear = 暂停
        self.pause_event = threading.Event()
        self.pause_event.set()

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "round": self.round_no,
            "status": self.status,
            "started_at": iso(self.started_at),
            "finished_at": iso(self.finished_at) if self.finished_at else None,
            "cutoff_seq": self.cutoff_seq,
            "cutoff_at": self.cutoff_at,
            "complete_records_read": self.complete_records_read,
            "released_before_cutoff": self.released_before_cutoff,
            "evaluated": self.processed,
            "candidate_total": len(self.candidate_records),
            "finding_count": len(self.findings),
            "findings": self.findings,
            "error": self.error,
        }


class ReviewManager:
    def __init__(
        self,
        store: RecipeStore,
        records: RecordLog,
        state_path: str | Path | None = None,
        step_delay: float = 0.02,
    ):
        self.store = store
        self.records = records
        self.state_path = Path(state_path) if state_path else None
        self.step_delay = max(0.0, float(step_delay))
        self._lock = threading.RLock()
        self._session: ReviewSession | None = None
        self._thread: threading.Thread | None = None
        self._round_counter = 0
        self.last_state: dict[str, Any] | None = self._load_state()
        if self.last_state and isinstance(self.last_state, dict):
            self._round_counter = int(self.last_state.get("round", 0) or 0)

    def _load_state(self) -> dict[str, Any] | None:
        if not self.state_path or not self.state_path.exists():
            return None
        try:
            return json.loads(self.state_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return None

    def _persist_locked(self) -> None:
        if not self.state_path or self._session is None:
            return
        payload = self._session.to_dict()
        self.last_state = payload
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_path.with_name(self.state_path.name + ".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self.state_path)
        except OSError:
            pass

    def is_active(self) -> bool:
        return self._session is not None and self._session.status in ("running", "paused")

    def start(self) -> ReviewSession:
        """在本进程内启动一轮复核；已有未结束会话时直接返回它。"""
        with self._lock:
            if self.is_active():
                return self._session  # type: ignore[return-value]

            all_records, complete_count = self.records.read_complete()
            if all_records:
                cutoff_seq = max(int(r["seq"]) for r in all_records)
                cutoff_at = max(str(r["ts"]) for r in all_records if int(r["seq"]) == cutoff_seq)
                cutoff_records = [r for r in all_records if int(r["seq"]) <= cutoff_seq]
            else:
                cutoff_seq = 0
                cutoff_at = iso(now_cn())
                cutoff_records = []

            self._round_counter += 1
            session = ReviewSession(
                round_no=self._round_counter,
                cutoff_seq=cutoff_seq,
                cutoff_at=cutoff_at,
                complete_records_read=complete_count,
                cutoff_records=cutoff_records,
            )
            self._session = session
            self._thread = threading.Thread(
                target=self._run, args=(session,), name="review-scan", daemon=True
            )
            self._thread.start()
            self._persist_locked()
            return session

    def pause(self) -> dict[str, Any]:
        with self._lock:
            if self._session and self._session.status == "running":
                self._session.pause_event.clear()
                self._session.status = "paused"
                self._persist_locked()
            return self.status_dict()

    def resume(self) -> dict[str, Any]:
        with self._lock:
            if self._session and self._session.status == "paused":
                self._session.status = "running"
                self._session.pause_event.set()
                self._persist_locked()
            return self.status_dict()

    def status_dict(self) -> dict[str, Any]:
        with self._lock:
            if self._session is not None:
                return self._session.to_dict()
            if self.last_state is not None:
                return self.last_state
            return {
                "status": "idle",
                "round": 0,
                "complete_records_read": 0,
                "released_before_cutoff": 0,
                "evaluated": 0,
                "candidate_total": 0,
                "finding_count": 0,
                "findings": [],
                "started_at": None,
                "finished_at": None,
                "cutoff_seq": 0,
                "cutoff_at": None,
                "error": None,
            }

    # ---------- 扫描线程 ----------
    def _run(self, session: ReviewSession) -> None:
        try:
            for record in session.candidate_records:
                # 暂停点：pause_event 被 clear 时在此阻塞，直到 resume
                session.pause_event.wait()
                self._evaluate_one(session, record)
                session.processed += 1
                with self._lock:
                    self._persist_locked()
                if self.step_delay:
                    time.sleep(self.step_delay)
            session.status = "done"
            session.finished_at = now_cn()
        except Exception as exc:  # 扫描异常要落到状态里，而不是静默死掉
            session.status = "error"
            session.error = f"{type(exc).__name__}: {exc}"
        finally:
            with self._lock:
                self._persist_locked()

    def _evaluate_one(self, session: ReviewSession, record: dict[str, Any]) -> None:
        try:
            judged_at = parse_iso(record["ts"])
        except Exception:
            judged_at = now_cn()
        should_recipe = self.store.version_at(judged_at)
        expected = judge_torque(record["torque_nm"], should_recipe)

        # 只收录“原判定放行、但按当时应生效配方本应不合格”的工件
        if record.get("verdict") == "PASS" and expected["verdict"] == "FAIL":
            torque = float(record["torque_nm"])
            if torque < should_recipe.min_nm:
                deviation = round(should_recipe.min_nm - torque, 3)
                direction = "低于下限"
            else:
                deviation = round(torque - should_recipe.max_nm, 3)
                direction = "高于上限"
            session.findings.append(
                {
                    "seq": int(record["seq"]),
                    "workpiece_id": record["workpiece_id"],
                    "record_ts": record["ts"],
                    "torque_nm": round(torque, 3),
                    "actual_version": record.get("recipe_version_used"),
                    "actual_limits": record.get("limits", {}),
                    "should_version": should_recipe.version,
                    "should_effective_at": iso(should_recipe.effective_at),
                    "should_limits": expected["limits"],
                    "expected_verdict": "FAIL",
                    "deviation_nm": deviation,
                    "deviation_direction": direction,
                }
            )
