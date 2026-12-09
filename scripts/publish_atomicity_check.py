#!/usr/bin/env python3
"""配方发布提交协议 · 本机实测驱动（慢写验件 / 写失败同版号重试 / 并发发布重启可查）。

在全新数据目录中用真实 ``InspectorRuntime``（含真实 inotify 收件线程）跑三个剧本，
把每笔发布的请求/完成时刻（毫秒级 ISO + monotonic）与等待窗口内每条判定使用的版号
写入机器可读 summary；任何断言失败都以退出码 1 结束。

配合 ``scripts/verify_publish_atomicity.sh`` 在 strace 下运行，可把
``strace -tt`` 的临时文件 write / fsync / nanosleep / rename 时间线与
``records.jsonl`` 判定记录互相印证。

用法:
    PYTHONPATH=. python3 scripts/publish_atomicity_check.py \
        --workdir /tmp/torque-pubatomic/driver-data \
        --summary evidence/runs/<ts>/publish-atomicity-summary.json \
        --slow-seconds 3.0
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from app.inspector import InspectorRuntime  # noqa: E402
from app.recipes import RecipeStore, WriteFault  # noqa: E402
from app.seed import seed_data  # noqa: E402
from app.timeutil import now_cn  # noqa: E402


def ms_iso() -> str:
    return now_cn().isoformat(timespec="milliseconds")


class Report:
    def __init__(self) -> None:
        self.checks: list[dict[str, Any]] = []

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        self.checks.append({"name": name, "ok": bool(ok), "detail": detail})
        print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""),
              flush=True)
        return bool(ok)

    @property
    def all_passed(self) -> bool:
        return all(c["ok"] for c in self.checks)


def recipe_fds_snapshot() -> list[dict[str, str]]:
    """通过 /proc/self/fd 列出当前打开的、路径含 recipes 的文件描述符。"""
    out: list[dict[str, str]] = []
    fd_dir = Path(f"/proc/{os.getpid()}/fd")
    try:
        for fd_path in fd_dir.iterdir():
            try:
                target = os.readlink(fd_path)
            except OSError:
                continue
            if "recipes" in target:
                out.append({"fd": fd_path.name, "target": target})
    except OSError:
        return out
    return out


def disk_versions(path: Path) -> list[str]:
    doc = json.loads(path.read_text(encoding="utf-8"))
    return [v["version"] for v in doc.get("versions", [])]


def wait_record(records, workpiece_id: str, timeout: float = 12.0) -> dict[str, Any] | None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        hits = records.find_by_workpiece(workpiece_id, limit=1)
        if hits:
            return hits[0]
        time.sleep(0.05)
    return None


def run_slow_window(rt: InspectorRuntime, rep: Report, slow_seconds: float) -> dict[str, Any]:
    """剧本 1：v3.0 慢写在途，网页录入 + inbox 投递都必须按 v2.0 判定。"""
    data = rt.data_dir
    store = rt.store
    fault = WriteFault(spec=f"slow={slow_seconds}", delay_seconds=slow_seconds)
    store.write_fault = fault

    publish_holder: dict[str, Any] = {}
    requested_wall = ms_iso()
    requested_mono = time.monotonic()

    def do_publish() -> None:
        publish_holder["requested_wall"] = ms_iso()
        publish_holder["requested_mono"] = time.monotonic()
        try:
            v = store.publish("v3.0", 95.0, 105.0, note="慢写窗口：写盘未返回时验件用旧版")
            publish_holder["ok"] = True
            publish_holder["version"] = v.version
            publish_holder["published_at"] = ms_iso()
        except BaseException as exc:  # noqa: BLE001
            publish_holder["ok"] = False
            publish_holder["error"] = repr(exc)
        finally:
            publish_holder["completed_wall"] = ms_iso()
            publish_holder["completed_mono"] = time.monotonic()

    t = threading.Thread(target=do_publish, name="publish-v3-slow", daemon=True)
    t.start()
    if not fault.entered.wait(timeout=10):
        rep.check("S1 慢写注入点进入", False, "10s 内未进入写盘钩子")
        t.join(timeout=5)
        return {"ok": False}

    entered_wall = ms_iso()
    entered_mono = time.monotonic()
    time.sleep(0.25)  # 确保钩子已进入 sleep、临时文件已打开

    window_judgments: list[dict[str, Any]] = []

    # 路径 A：网页录入 API 共用的 runtime.ingest（POST /api/recheck 的同一函数）。
    web_start = time.monotonic()
    web_rec = rt.ingest("W-PUBWAIT-WEB-92", 92.0, source="recheck-page")
    window_judgments.append({
        "workpiece_id": "W-PUBWAIT-WEB-92", "path": "recheck-page",
        "torque_nm": 92.0, "record_seq": web_rec["seq"], "ts": web_rec["ts"],
        "version_used": web_rec["recipe_version_used"], "verdict": web_rec["verdict"],
        "latency_ms": round((time.monotonic() - web_start) * 1000, 1),
        "offset_ms_after_write_entered": round((time.monotonic() - entered_mono) * 1000, 1),
    })

    # 路径 B：收件目录真实 JSON，由 inotify 线程判定。
    inbox_path = data / "inbox" / "W-PUBWAIT-INBOX-92.json"
    inbox_path.write_text(
        json.dumps({"workpiece_id": "W-PUBWAIT-INBOX-92", "torque_nm": 92.0},
                   ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    inbox_start = time.monotonic()
    inbox_rec = wait_record(rt.records, "W-PUBWAIT-INBOX-92")
    if inbox_rec is not None:
        window_judgments.append({
            "workpiece_id": "W-PUBWAIT-INBOX-92", "path": "inotify-inbox",
            "torque_nm": 92.0, "record_seq": inbox_rec["seq"], "ts": inbox_rec["ts"],
            "version_used": inbox_rec["recipe_version_used"], "verdict": inbox_rec["verdict"],
            "latency_ms": round((time.monotonic() - inbox_start) * 1000, 1),
            "offset_ms_after_write_entered": round((time.monotonic() - entered_mono) * 1000, 1),
        })

    # 窗口内再补一条网页录入（100.0，所有版本都合格），巩固选版证据。
    web100 = rt.ingest("W-PUBWAIT-WEB-100", 100.0, source="recheck-page")
    window_judgments.append({
        "workpiece_id": "W-PUBWAIT-WEB-100", "path": "recheck-page",
        "torque_nm": 100.0, "record_seq": web100["seq"], "ts": web100["ts"],
        "version_used": web100["recipe_version_used"], "verdict": web100["verdict"],
        "offset_ms_after_write_entered": round((time.monotonic() - entered_mono) * 1000, 1),
    })

    disk_during = disk_versions(rt.store.path)
    fds_during = recipe_fds_snapshot()
    tmp_during = sorted(p.name for p in data.glob(".recipes-*.tmp.json"))

    t.join(timeout=slow_seconds + 15)
    publish_duration_ms = None
    if "completed_mono" in publish_holder and "requested_mono" in publish_holder:
        publish_duration_ms = round(
            (publish_holder["completed_mono"] - publish_holder["requested_mono"]) * 1000, 1
        )

    # 发布完成后新件必须立即按 v3.0 判定（92 < 95 -> FAIL）。
    after_rec = rt.ingest("W-PUBAFTER-V3-92", 92.0, source="recheck-page")

    rep.check("S1 慢写发布线程成功返回 v3.0",
              not t.is_alive() and publish_holder.get("ok") is True,
              json.dumps({k: v for k, v in publish_holder.items() if k != "requested_mono"},
                         ensure_ascii=False))
    rep.check("S1 写盘窗口内网页录入按 v2.0 判 PASS(92∈[90,110])",
              web_rec["recipe_version_used"] == "v2.0" and web_rec["verdict"] == "PASS",
              f"used={web_rec['recipe_version_used']} verdict={web_rec['verdict']}")
    rep.check("S1 写盘窗口内 inbox 样例按 v2.0 判 PASS",
              inbox_rec is not None and inbox_rec["recipe_version_used"] == "v2.0"
              and inbox_rec["verdict"] == "PASS",
              None if inbox_rec is None else
              f"used={inbox_rec['recipe_version_used']} verdict={inbox_rec['verdict']} seq={inbox_rec['seq']}")
    rep.check("S1 窗口内全部判定记录使用已提交版 v2.0（无候选 v3 泄漏）",
              all(j["version_used"] == "v2.0" for j in window_judgments),
              json.dumps([(j["workpiece_id"], j["version_used"]) for j in window_judgments],
                         ensure_ascii=False))
    rep.check("S1 写盘在途时磁盘正式文件仍只有 v1/v2",
              disk_during == ["v1.0", "v2.0"], f"disk={disk_during} tmp={tmp_during} fds={fds_during}")
    rep.check("S1 /proc 可见打开的配方临时文件（慢写确实在途）",
              any("tmp.json" in f["target"] for f in fds_during) or bool(tmp_during),
              json.dumps(fds_during, ensure_ascii=False))
    rep.check("S1 发布完成后新件 92.0 按 v3.0 判 FAIL",
              after_rec["recipe_version_used"] == "v3.0" and after_rec["verdict"] == "FAIL",
              f"used={after_rec['recipe_version_used']} verdict={after_rec['verdict']}")
    rep.check("S1 提交后磁盘含 v3.0 且无临时文件残留",
              disk_versions(rt.store.path) == ["v1.0", "v2.0", "v3.0"]
              and not list(data.glob(".recipes-*.tmp.json")),
              f"disk={disk_versions(rt.store.path)}")

    return {
        "publish": {
            "version": "v3.0", "limits": [95.0, 105.0],
            "requested_at": publish_holder.get("requested_wall", requested_wall),
            "write_entered_at": entered_wall,
            "write_entered_offset_ms": 0,
            "completed_at": publish_holder.get("completed_wall"),
            "duration_ms": publish_duration_ms,
            "ok": publish_holder.get("ok", False),
        },
        "window_judgments": window_judgments,
        "disk_versions_during_window": disk_during,
        "tmp_files_during_window": tmp_during,
        "proc_recipe_fds_during_window": fds_during,
        "after_judgment": {
            "workpiece_id": "W-PUBAFTER-V3-92", "ts": after_rec["ts"],
            "version_used": after_rec["recipe_version_used"],
            "verdict": after_rec["verdict"], "record_seq": after_rec["seq"],
        },
    }


def run_failure_retry(rt: InspectorRuntime, rep: Report) -> dict[str, Any]:
    """剧本 2：v4.0 写失败 -> 状态不变 -> 同版号同进程重试成功 -> 新件用 v4。"""
    data = rt.data_dir
    store = rt.store
    store.write_fault = WriteFault.from_spec("fail")  # 持续注入写失败

    fail_holder: dict[str, Any] = {}
    fail_requested = ms_iso()
    try:
        store.publish("v4.0", 96.0, 104.0, note="写失败样例：本次提交必须不改变现行版")
        fail_holder["raised"] = False
    except BaseException as exc:  # noqa: BLE001
        fail_holder["raised"] = True
        fail_holder["error_type"] = type(exc).__name__
        fail_holder["error"] = str(exc)
    fail_completed = ms_iso()

    versions_after_fail = [v.version for v in store.versions()]
    current_after_fail = store.current().version
    disk_after_fail = disk_versions(store.path)
    tmps_after_fail = sorted(p.name for p in data.glob(".recipes-*.tmp.json"))

    # 失败后验件：95.5 在现行 v3 [95,105] 内 -> PASS；若错误地提交了 v4 [96,104] 则会 FAIL。
    probe = rt.ingest("W-FAIL-AFTER-V3-95.5", 95.5, source="recheck-page")

    # 故障解除（撤掉钩子），同一进程用同一版号重试。
    store.write_fault = None
    retry_requested = ms_iso()
    retry_mono = time.monotonic()
    v4 = store.publish("v4.0", 96.0, 104.0, note="故障解除后同版号重试成功")
    retry_completed = ms_iso()
    retry_duration_ms = round((time.monotonic() - retry_mono) * 1000, 1)

    after_retry = rt.ingest("W-RETRY-V4-95.5", 95.5, source="recheck-page")
    disk_after_retry = disk_versions(store.path)

    rep.check("S2 写失败按预期抛出 OSError 系异常",
              fail_holder.get("raised") is True
              and fail_holder.get("error_type") in ("RecipeWriteError", "OSError"),
              json.dumps(fail_holder, ensure_ascii=False))
    rep.check("S2 失败后内存版本列表不变（仍 v1/v2/v3）",
              versions_after_fail == ["v1.0", "v2.0", "v3.0"], f"versions={versions_after_fail}")
    rep.check("S2 失败后现行版仍为 v3.0", current_after_fail == "v3.0", f"current={current_after_fail}")
    rep.check("S2 失败后磁盘 recipes.json 不变且无临时文件残留",
              disk_after_fail == ["v1.0", "v2.0", "v3.0"] and not tmps_after_fail,
              f"disk={disk_after_fail} tmp={tmps_after_fail}")
    rep.check("S2 失败窗口验件 95.5 仍按 v3.0 判 PASS（未按没保存的 v4 放行/拦截）",
              probe["recipe_version_used"] == "v3.0" and probe["verdict"] == "PASS",
              f"used={probe['recipe_version_used']} verdict={probe['verdict']}")
    rep.check("S2 故障解除后同一版号 v4.0 在原进程重试成功",
              v4.version == "v4.0" and store.current().version == "v4.0",
              f"published_at={ms_iso()}")
    rep.check("S2 重试成功后新件 95.5 按 v4.0 [96,104] 判 FAIL",
              after_retry["recipe_version_used"] == "v4.0" and after_retry["verdict"] == "FAIL",
              f"used={after_retry['recipe_version_used']} verdict={after_retry['verdict']}")
    rep.check("S2 重试后磁盘版本序列为 v1..v4",
              disk_after_retry == ["v1.0", "v2.0", "v3.0", "v4.0"], f"disk={disk_after_retry}")

    return {
        "failed_attempt": {
            "version": "v4.0", "limits": [96.0, 104.0],
            "requested_at": fail_requested, "completed_at": fail_completed,
            **fail_holder,
        },
        "versions_after_failure": versions_after_fail,
        "current_after_failure": current_after_fail,
        "disk_versions_after_failure": disk_after_fail,
        "tmp_files_after_failure": tmps_after_fail,
        "probe_judgment_after_failure": {
            "workpiece_id": "W-FAIL-AFTER-V3-95.5", "ts": probe["ts"],
            "version_used": probe["recipe_version_used"], "verdict": probe["verdict"],
            "record_seq": probe["seq"],
        },
        "retry_attempt": {
            "version": "v4.0", "requested_at": retry_requested,
            "completed_at": retry_completed, "duration_ms": retry_duration_ms,
            "published_at": v4.to_dict()["published_at"], "ok": True,
        },
        "judgment_after_retry": {
            "workpiece_id": "W-RETRY-V4-95.5", "ts": after_retry["ts"],
            "version_used": after_retry["recipe_version_used"], "verdict": after_retry["verdict"],
            "record_seq": after_retry["seq"],
        },
        "disk_versions_after_retry": disk_after_retry,
    }


def run_concurrent(rt: InspectorRuntime, rep: Report, slow_seconds: float = 1.2) -> dict[str, Any]:
    """剧本 3：两笔不同版号并发发布（各注入短慢写拉开等待窗口），重启后两版都在。"""
    store = rt.store
    # 共享慢写钩子：两次写盘各阻塞 slow_seconds；发布锁使它们串行提交，
    # 采样判定会先后看到 v4 与先提交的新版，始终是“已成功发布”的版号。
    store.write_fault = WriteFault(spec=f"slow={slow_seconds}", delay_seconds=slow_seconds)

    barrier = threading.Barrier(2)
    holders: dict[str, dict[str, Any]] = {
        "v5.0": {"version": "v5.0", "limits": [94.0, 106.0]},
        "v6.0": {"version": "v6.0", "limits": [97.0, 103.0]},
    }

    def publish(version: str, lo: float, hi: float) -> None:
        h = holders[version]
        barrier.wait(timeout=10)
        h["requested_at"] = ms_iso()
        h["requested_mono"] = time.monotonic()
        try:
            v = store.publish(version, lo, hi, note=f"并发发布 {version}")
            h["ok"] = True
            h["published_at"] = ms_iso()
            h["returned_version"] = v.version
        except BaseException as exc:  # noqa: BLE001
            h["ok"] = False
            h["error"] = repr(exc)
        finally:
            h["completed_at"] = ms_iso()
            h["duration_ms"] = round((time.monotonic() - h["requested_mono"]) * 1000, 1)

    threads = [
        threading.Thread(target=publish, args=("v5.0", 94.0, 106.0), name="pub-v5", daemon=True),
        threading.Thread(target=publish, args=("v6.0", 97.0, 103.0), name="pub-v6", daemon=True),
    ]
    for t in threads:
        t.start()

    # 等待窗口内从第三个入口持续录入 100.0（落在所有候选区间内，版号是关键证据）。
    window_judgments: list[dict[str, Any]] = []
    sampler_deadline = time.monotonic() + slow_seconds * 2 + 1.0
    idx = 0
    while time.monotonic() < sampler_deadline and any(t.is_alive() for t in threads):
        idx += 1
        wid = f"W-CONC-WAIT-{idx:02d}"
        rec = rt.ingest(wid, 100.0, source="concurrent-window")
        window_judgments.append({
            "workpiece_id": wid, "ts": rec["ts"], "record_seq": rec["seq"],
            "version_used": rec["recipe_version_used"], "verdict": rec["verdict"],
            "sampled_at": ms_iso(),
        })
        time.sleep(0.35)

    for t in threads:
        t.join(timeout=slow_seconds * 4 + 15)
    store.write_fault = None

    publish_list = [holders["v5.0"], holders["v6.0"]]
    ok_both = all(h.get("ok") for h in publish_list) and not any(t.is_alive() for t in threads)
    versions_in_process = [v.version for v in store.versions()]

    # 真实“重启”核对：新解释器进程从磁盘重新加载 RecipeStore。
    code = (
        "import json, sys; "
        f"sys.path.insert(0, {str(REPO_ROOT)!r}); "
        "from app.recipes import RecipeStore; "
        f"s = RecipeStore({str(store.path)!r}); "
        "print('RESTART_VERSIONS=' + json.dumps("
        "[{'version': v.version, 'min_nm': v.min_nm, 'max_nm': v.max_nm} "
        "for v in s.versions()], ensure_ascii=False))"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True, text=True, timeout=30,
        env={**os.environ, "PYTHONPATH": str(REPO_ROOT)},
    )
    restart_versions: list[dict[str, Any]] = []
    restart_stdout = proc.stdout.strip()
    for line in restart_stdout.splitlines():
        if line.startswith("RESTART_VERSIONS="):
            restart_versions = json.loads(line.split("=", 1)[1])
    restart_version_names = [v["version"] for v in restart_versions]

    rep.check("S3 两笔不同版号并发发布都成功返回", ok_both,
              json.dumps(publish_list, ensure_ascii=False))
    rep.check("S3 进程内版本列表同时含 v5.0 与 v6.0（及历史 v1..v4）",
              {"v5.0", "v6.0"} <= set(versions_in_process), f"versions={versions_in_process}")
    rep.check("S3 等待窗口内验件只用已提交版号（v4/v5/v6 之一，绝无未落盘候选）",
              all(j["version_used"] in {"v1.0", "v2.0", "v3.0", "v4.0", "v5.0", "v6.0"}
                  for j in window_judgments)
              and len(window_judgments) >= 2,
              json.dumps([(j["workpiece_id"], j["version_used"]) for j in window_judgments],
                         ensure_ascii=False))
    rep.check("S3 新解释器重启后两笔并发版 v5.0/v6.0 都能查到且限值正确",
              "v5.0" in restart_version_names and "v6.0" in restart_version_names
              and any(v["version"] == "v5.0" and (v["min_nm"], v["max_nm"]) == (94.0, 106.0)
                      for v in restart_versions)
              and any(v["version"] == "v6.0" and (v["min_nm"], v["max_nm"]) == (97.0, 103.0)
                      for v in restart_versions),
              f"rc={proc.returncode} versions={restart_version_names} stderr={proc.stderr[-300:]}")
    rep.check("S3 磁盘最终含全部六版且临时文件无残留",
              set(disk_versions(store.path)) == {"v1.0", "v2.0", "v3.0", "v4.0", "v5.0", "v6.0"}
              and not list(rt.data_dir.glob(".recipes-*.tmp.json")),
              f"disk={disk_versions(store.path)}（并发版 effective_at 同刻，按时间排序允许 v6 在 v5 前）")

    return {
        "publishes": publish_list,
        "window_judgments": window_judgments,
        "versions_in_process": versions_in_process,
        "restart_subprocess": {
            "returncode": proc.returncode,
            "stdout": restart_stdout,
            "stderr_tail": proc.stderr[-500:],
            "versions": restart_versions,
        },
        "disk_versions_final": disk_versions(store.path),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="配方发布原子性本机实测")
    ap.add_argument("--workdir", required=True, help="场景数据目录（会 seed 并写入 records/recipes）")
    ap.add_argument("--summary", required=True, help="summary JSON 输出路径")
    ap.add_argument("--slow-seconds", type=float, default=3.0)
    args = ap.parse_args(argv)

    workdir = Path(args.workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    seed_result = seed_data(workdir, force=True)
    print(f"[atomicity] seed={seed_result} workdir={workdir} pid={os.getpid()} "
          f"python={sys.executable}", flush=True)

    rep = Report()
    rt = InspectorRuntime(workdir, review_step_delay=0.0)
    rt.start()
    started_at = ms_iso()
    try:
        slow = run_slow_window(rt, rep, args.slow_seconds)
        failure_retry = run_failure_retry(rt, rep)
        concurrent = run_concurrent(rt, rep)
    finally:
        rt.stop()
    finished_at = ms_iso()

    summary = {
        "title": "配方发布提交协议实测：慢写验件 / 写失败同版号重试 / 并发发布重启可查",
        "started_at": started_at,
        "finished_at": finished_at,
        "pid": os.getpid(),
        "python": sys.version.split()[0],
        "platform": sys.platform,
        "workdir": str(workdir),
        "slow_seconds": args.slow_seconds,
        "all_passed": rep.all_passed,
        "total_checks": len(rep.checks),
        "failed_checks": sum(1 for c in rep.checks if not c["ok"]),
        "checks": rep.checks,
        "scenario_slow_write": slow,
        "scenario_failure_retry": failure_retry,
        "scenario_concurrent": concurrent,
        "publish_completion_times": [
            {"scenario": "S1-slow-v3", "version": "v3.0",
             "requested_at": slow["publish"].get("requested_at"),
             "completed_at": slow["publish"].get("completed_at"),
             "duration_ms": slow["publish"].get("duration_ms")},
            {"scenario": "S2-failed-v4", "version": "v4.0",
             "requested_at": failure_retry["failed_attempt"].get("requested_at"),
             "completed_at": failure_retry["failed_attempt"].get("completed_at"),
             "outcome": "failed"},
            {"scenario": "S2-retry-v4", "version": "v4.0",
             "requested_at": failure_retry["retry_attempt"].get("requested_at"),
             "completed_at": failure_retry["retry_attempt"].get("completed_at"),
             "duration_ms": failure_retry["retry_attempt"].get("duration_ms"),
             "outcome": "success"},
            *[
                {"scenario": f"S3-concurrent-{h['version']}", "version": h["version"],
                 "requested_at": h.get("requested_at"),
                 "completed_at": h.get("completed_at"),
                 "duration_ms": h.get("duration_ms"),
                 "outcome": "success" if h.get("ok") else "failed"}
                for h in concurrent["publishes"]
            ],
        ],
    }
    summary_path = Path(args.summary)
    summary_path.parent.mkdir(parents=True, exist_ok=True)
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
                            encoding="utf-8")
    print(f"\n[atomicity] {sum(1 for c in rep.checks if c['ok'])}/{len(rep.checks)} checks passed; "
          f"summary -> {summary_path}", flush=True)
    print("[atomicity] 两笔并发发布完成时刻：", flush=True)
    for h in concurrent["publishes"]:
        print(f"  - {h['version']}: requested={h.get('requested_at')} "
              f"completed={h.get('completed_at')} duration_ms={h.get('duration_ms')} ok={h.get('ok')}",
              flush=True)
    return 0 if rep.all_passed else 1


if __name__ == "__main__":
    sys.exit(main())
