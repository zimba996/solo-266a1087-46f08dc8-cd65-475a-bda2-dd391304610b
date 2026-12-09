"""真实 inotify 队列溢出导致换版通知丢失、旧配方误放行的本地复现。

场景（与事故链一一对应）：
1. 被复现的“原检验进程”持有一个 inotify 实例，同时监视样例目录 ``inbox/``
   和配方所在目录 ``root/``（两个 watch 共用同一个内核事件队列）；
2. 进程内存中加载旧版配方 v1.0 = [80, 120] N·m；
3. 样例洪峰到来时消费线程来不及排空（这里用 drain 闸门模拟“忙于处理洪峰、
   停止 read”的卡死窗口），生产者高速写入数千个测量文件，
   内核 inotify 队列（fs.inotify.max_queued_events，本机默认 16384）溢出；
4. 洪峰饱和期间执行配方换版发布（v2.0 = [90, 110]，临时文件 + rename 原子替换），
   换版相关事件与洪峰事件争抢同一队列，溢出后被内核丢弃 —— 守护进程永远收不到
   配方重载通知，内存里仍是 v1.0；
5. 洪峰过后投放关键样例 W-INC-0001，扭矩 85.5 N·m：
   v1.0 下合格 → 旧进程写出 PASS 记录（误放行）；
   v2.0 下 85.5 < 90 → 本应 FAIL。

本脚本可直接运行，也建议通过 scripts/reproduce_incident.sh 在 strace 下运行，
以获得 inotify_init1 / inotify_add_watch / read(IN_Q_OVERFLOW) 的系统调用证据。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any

from .inotify_watch import (
    IN_CLOSE_WRITE,
    IN_CREATE,
    IN_MODIFY,
    IN_MOVED_TO,
    IN_Q_OVERFLOW,
    InotifyWatcher,
)
from .timeutil import iso, now_cn

V1: dict[str, Any] = {
    "version": "v1.0",
    "published_at": "2026-11-01T08:00:00+08:00",
    "effective_at": "2026-11-01T08:00:00+08:00",
    "min_nm": 80.0,
    "max_nm": 120.0,
    "target_nm": 100.0,
    "note": "旧宽松限值",
}
V2: dict[str, Any] = {
    "version": "v2.0",
    "published_at": "2026-12-01T08:00:00+08:00",
    "effective_at": "2026-12-01T08:00:00+08:00",
    "min_nm": 90.0,
    "max_nm": 110.0,
    "target_nm": 100.0,
    "note": "新收紧限值",
}

KEY_WORKPIECE = "W-INC-0001"
KEY_TORQUE = 85.5


def kernel_max_queued_events() -> int | None:
    try:
        return int(Path("/proc/sys/fs/inotify/max_queued_events").read_text().strip())
    except OSError:
        return None


class IncidentWatcher:
    """模拟事故中的旧检验守护进程。"""

    def __init__(self, root: Path):
        self.root = root
        self.inbox = root / "inbox"
        self.inbox.mkdir(parents=True, exist_ok=True)
        self.recipes_path = root / "recipes.json"
        self.records_path = root / "repro-records.jsonl"

        self.recipe: dict[str, Any] = dict(V1)
        self._seq = 0
        self._record_lock = threading.Lock()

        self.events_received = 0
        self.overflow_events = 0
        self.recipe_reloads = 0
        self.v2_reload_count = 0
        self.burst_events_seen = 0
        self.false_release: dict[str, Any] | None = None
        self.overflow_seen = threading.Event()

        self.drain_enabled = threading.Event()
        self.drain_enabled.set()  # 默认正常排空
        self.stop_event = threading.Event()

        self.watcher = InotifyWatcher()
        self.wd_inbox = self.watcher.add_watch(
            str(self.inbox),
            IN_CREATE | IN_MODIFY | IN_CLOSE_WRITE | IN_MOVED_TO,
        )
        self.wd_root = self.watcher.add_watch(
            str(self.root),
            IN_CREATE | IN_MODIFY | IN_CLOSE_WRITE | IN_MOVED_TO,
        )
        self.wd_names = {self.wd_inbox: "inbox", self.wd_root: "root"}
        self.thread = threading.Thread(target=self._loop, name="incident-old-daemon", daemon=True)

    # ---------- 配方文件操作 ----------
    def seed_recipe_v1(self) -> None:
        doc = {"recipe_id": "torque-main", "name": "主轴扭矩配方", "versions": [dict(V1)]}
        self.recipes_path.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def publish_recipe_v2(self) -> None:
        """模拟发布系统原子换版：写临时文件后 rename（与生产 RecipeStore 一致）。"""
        doc = {
            "recipe_id": "torque-main",
            "name": "主轴扭矩配方",
            "current": "v2.0",
            "updated_at": iso(now_cn()),
            "versions": [dict(V1), dict(V2)],
        }
        tmp = self.root / ".recipes-publish.tmp"
        tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self.recipes_path)
        print(f"[publisher] 配方已发布 v2.0 [{V2['min_nm']}, {V2['max_nm']}] "
              f"并原子替换 {self.recipes_path.name} @ {iso(now_cn())}", flush=True)

    # ---------- 事件循环 ----------
    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        self.thread.join(timeout=3.0)
        self.watcher.close()

    def set_draining(self, enabled: bool) -> None:
        if enabled:
            self.drain_enabled.set()
        else:
            self.drain_enabled.clear()

    def _loop(self) -> None:
        while not self.stop_event.is_set():
            if not self.drain_enabled.is_set():
                # 模拟旧进程被洪峰拖死/阻塞：完全不 read inotify fd，
                # 事件在 kahnal 内核队列里堆积直至溢出。
                time.sleep(0.02)
                continue
            try:
                events = self.watcher.read_events(timeout=0.2)
            except OSError as exc:
                print(f"[watcher] read error: {exc}", flush=True)
                time.sleep(0.05)
                continue
            for ev in events:
                self.events_received += 1
                if ev.is_overflow:
                    self.overflow_events += 1
                    self.overflow_seen.set()
                    print(f"[watcher] !!! 收到 IN_Q_OVERFLOW (mask=0x{ev.mask:x} "
                          f"wd={ev.wd})，内核已丢弃部分事件；累计溢出事件 {self.overflow_events}",
                          flush=True)
                    continue
                where = self.wd_names.get(ev.wd)
                if where == "root" and ev.name == "recipes.json":
                    if ev.mask & (IN_CLOSE_WRITE | IN_MOVED_TO):
                        self._reload_recipe()
                elif where == "inbox" and ev.name.endswith(".json"):
                    self._handle_inbox_event(ev)

    def _reload_recipe(self) -> None:
        try:
            doc = json.loads(self.recipes_path.read_text(encoding="utf-8"))
            current = doc.get("current") or doc["versions"][-1]["version"]
            version = next(v for v in doc["versions"] if v["version"] == current)
        except Exception as exc:  # 重载失败不应崩溃
            print(f"[watcher] 配方重载失败: {exc}", flush=True)
            return
        self.recipe = version
        self.recipe_reloads += 1
        if version["version"] == "v2.0":
            self.v2_reload_count += 1
        print(f"[watcher] 收到配方变更通知并重载 -> {version['version']} "
              f"[{version['min_nm']}, {version['max_nm']}] (累计重载 {self.recipe_reloads} 次, "
              f"v2 重载 {self.v2_reload_count} 次)",
              flush=True)

    def _handle_inbox_event(self, ev: Any) -> None:
        if not (ev.mask & (IN_CLOSE_WRITE | IN_MOVED_TO)):
            return
        name = ev.name
        if name.startswith("burst-"):
            self.burst_events_seen += 1
            return
        path = self.inbox / name
        if not path.is_file():
            return
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return
        wid = str(payload.get("workpiece_id", ""))
        torque = float(payload.get("torque_nm"))
        self._judge_and_record(wid, torque, name)

    def _judge_and_record(self, wid: str, torque: float, file_name: str) -> None:
        rv = self.recipe
        ok = rv["min_nm"] <= torque <= rv["max_nm"]
        with self._record_lock:
            self._seq += 1
            seq = self._seq
            record = {
                "seq": seq,
                "ts": iso(now_cn()),
                "workpiece_id": wid,
                "torque_nm": torque,
                "recipe_id": "torque-main",
                "recipe_version_used": rv["version"],
                "limits": {"min_nm": rv["min_nm"], "max_nm": rv["max_nm"], "unit": "N·m"},
                "verdict": "PASS" if ok else "FAIL",
                "released": ok,
                "source": "inotify-repro-old-daemon",
                "event_file": file_name,
            }
            with self.records_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
        print(f"[old-daemon] 判定 {wid} torque={torque} 实际使用版号={rv['version']} "
              f"限值[{rv['min_nm']},{rv['max_nm']}] -> {record['verdict']}", flush=True)
        if wid == KEY_WORKPIECE:
            should_pass_v2 = V2["min_nm"] <= torque <= V2["max_nm"]
            self.false_release = {
                "record": record,
                "actual_version": rv["version"],
                "should_version": "v2.0",
                "should_limits": {"min_nm": V2["min_nm"], "max_nm": V2["max_nm"]},
                "should_verdict": "PASS" if should_pass_v2 else "FAIL",
                "is_false_release": bool(ok and not should_pass_v2),
            }

    def drop_key_sample(self, sample_file: Path | None) -> None:
        target = self.inbox / f"{KEY_WORKPIECE}.json"
        if sample_file and sample_file.exists():
            payload = json.loads(sample_file.read_text(encoding="utf-8"))
            payload["workpiece_id"] = KEY_WORKPIECE
            payload["torque_nm"] = KEY_TORQUE
            target.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            print(f"[driver] 投放本地样例 {sample_file.name} -> {target.name} "
                  f"(torque={KEY_TORQUE})", flush=True)
        else:
            target.write_text(
                json.dumps({"workpiece_id": KEY_WORKPIECE, "torque_nm": KEY_TORQUE},
                           ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            print(f"[driver] 投放关键样例 {target.name} torque={KEY_TORQUE}", flush=True)


def flood_files(inbox: Path, count: int, start_index: int = 0) -> None:
    """高速写入 count 个测量样例文件，每个文件 create/write/close 产生多个 inotify 事件。"""
    for i in range(count):
        idx = start_index + i
        p = inbox / f"burst-{idx:05d}.json"
        p.write_text(
            json.dumps({"workpiece_id": f"BURST-{idx:05d}", "torque_nm": 100.0}),
            encoding="utf-8",
        )


def write_initial_recipe(root: Path) -> None:
    """在创建 inotify watch 之前写入 v1 种子配方，避免初始写盘被算作通知事件。"""
    doc = {"recipe_id": "torque-main", "name": "主轴扭矩配方", "versions": [dict(V1)]}
    (root / "recipes.json").write_text(
        json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def run_scenario(root: Path, flood_before_publish: int, flood_after_publish: int,
                 sample_file: Path | None) -> dict[str, Any]:
    root.mkdir(parents=True, exist_ok=True)
    (root / "inbox").mkdir(parents=True, exist_ok=True)
    write_initial_recipe(root)

    sc = IncidentWatcher(root)
    sc.start()
    time.sleep(0.5)  # 等 watcher 线程进入 read

    queue_limit = kernel_max_queued_events()
    print(f"[driver] /proc/sys/fs/inotify/max_queued_events = {queue_limit}", flush=True)

    # 阶段 1：消费端停止排空（旧进程忙于洪峰），队列只进不出
    sc.set_draining(False)
    print(f"[driver] 消费端停止 read，开始洪峰第一批 {flood_before_publish} 个文件 ...", flush=True)
    flood_files(sc.inbox, flood_before_publish, start_index=0)

    # 阶段 2：队列早已溢出后，执行换版发布 —— 换版事件随洪峰事件一起被丢
    sc.publish_recipe_v2()

    # 阶段 3：继续洪峰，维持溢出
    print(f"[driver] 洪峰第二批 {flood_after_publish} 个文件 ...", flush=True)
    flood_files(sc.inbox, flood_after_publish, start_index=flood_before_publish)

    total_files = flood_before_publish + flood_after_publish
    estimated_events = total_files * 3 + 10
    print(f"[driver] 洪峰结束：共 {total_files} 个文件，估算产生 ~{estimated_events} 个事件 "
          f"(队列上限 {queue_limit})", flush=True)

    # 阶段 4：恢复消费，读出队列中残留事件与 IN_Q_OVERFLOW
    sc.set_draining(True)
    if not sc.overflow_seen.wait(timeout=20):
        print("[driver] 警告：未在 20s 内观察到 IN_Q_OVERFLOW", flush=True)
    deadline = time.time() + 10
    while time.time() < deadline and sc.events_received < 1000:
        time.sleep(0.2)
    time.sleep(1.5)  # 让残留事件处理完

    # 阶段 5：投放关键返检样例（此时 watcher 正常排空，但内存配方仍是旧版）
    sc.drop_key_sample(sample_file)
    deadline = time.time() + 15
    while time.time() < deadline and sc.false_release is None:
        time.sleep(0.2)

    time.sleep(0.5)
    sc.stop()

    summary = {
        "root": str(root),
        "generated_burst_files": total_files,
        "estimated_inotify_events": estimated_events,
        "kernel_max_queued_events": queue_limit,
        "watcher_events_received": sc.events_received,
        "inotify_overflow_events": sc.overflow_events,
        "root_wd": sc.wd_root,
        "inbox_wd": sc.wd_inbox,
        "recipe_reloads_total": sc.recipe_reloads,
        "recipe_v2_reload_count": sc.v2_reload_count,
        "recipe_version_in_memory_at_end": sc.recipe["version"],
        "key_workpiece": KEY_WORKPIECE,
        "key_torque_nm": KEY_TORQUE,
        "false_release": sc.false_release,
        "conclusion": (
            "REPRODUCED: inotify 队列溢出导致 v2 换版通知事件丢失，"
            "旧进程仍按 v1.0 [80,120] 将 85.5 N·m 判为 PASS（误放行）；"
            "按应生效的 v2.0 [90,110] 该工件应判 FAIL。"
            if sc.overflow_events >= 1 and sc.v2_reload_count == 0 and sc.false_release
            and sc.false_release["is_false_release"]
            else "NOT_REPRODUCED: 条件未全部满足，请加大洪峰文件数或检查环境"
        ),
    }
    (root / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print("\n================ 复现结论 ================", flush=True)
    print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
    print("==========================================", flush=True)
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="复现 inotify 队列溢出与换版漏通知误放行")
    parser.add_argument("--root", required=True, help="场景工作目录（会写入配方/样例/记录/summary）")
    parser.add_argument("--flood-before-publish", type=int, default=6000)
    parser.add_argument("--flood-after-publish", type=int, default=2500)
    parser.add_argument("--sample-file", default=None, help="关键样例 JSON（默认用内置 85.5 样例）")
    parser.add_argument("--summary", default=None, help="summary.json 输出路径（默认 <root>/summary.json）")
    args = parser.parse_args(argv)

    repo_root = Path(__file__).resolve().parent.parent
    sample = Path(args.sample_file) if args.sample_file else repo_root / "samples" / "W-INC-0001-torque-85.5.json"
    if not sample.exists():
        sample = None

    summary = run_scenario(
        Path(args.root),
        flood_before_publish=args.flood_before_publish,
        flood_after_publish=args.flood_after_publish,
        sample_file=sample,
    )
    if args.summary:
        Path(args.summary).write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    ok = (
        summary["inotify_overflow_events"] >= 1
        and summary["recipe_v2_reload_count"] == 0
        and bool(summary["false_release"] and summary["false_release"]["is_false_release"])
    )
    print(f"[incident-repro] RESULT={'PASS' if ok else 'FAIL'}", flush=True)
    return 0 if ok else 2


if __name__ == "__main__":
    sys.exit(main())
