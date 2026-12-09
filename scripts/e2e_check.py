#!/usr/bin/env python3
"""端到端核对：对已启动的扭矩返检服务跑完整业务剧本。

覆盖交付要求中的两条实测主线：
  A. 漏报返检：用事故工件号 + 原扭矩调返检 API，当前配方判 FAIL 且版号 v2.0；
  B. 复核中换版验件：复核暂停期间发布 v3.0，投递 inotify 样例，
     新件立即按 v3.0 判定；复核恢复后名单仍是 13 条历史漏放行
     （实际 v1.0 / 应使用 v2.0），不受事后发布 v3.0 影响。

用法: python scripts/e2e_check.py --base http://127.0.0.1:8011 --data /tmp/.../data --run-dir /tmp/...
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

EXPECTED_FINDING_IDS = {
    "W-TQ-1202-02", "W-TQ-1202-03",
    "W-TQ-1203-01", "W-TQ-1203-03",
    "W-TQ-1204-02", "W-TQ-1204-04",
    "W-TQ-1205-02", "W-TQ-1205-03",
    "W-TQ-1206-02", "W-TQ-1206-04",
    "W-TQ-1207-02", "W-TQ-1207-03", "W-TQ-1207-05",
}
CONTROL_IDS = {"W-TQ-1105-01", "W-TQ-1106-01", "W-TQ-1115-01"}
SEED_RECORD_COUNT = 37

checks: list[dict] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    checks.append({"name": name, "ok": bool(ok), "detail": detail})
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""), flush=True)
    return bool(ok)


class Client:
    def __init__(self, base: str):
        self.base = base.rstrip("/")

    def request(self, method: str, path: str, payload=None, timeout: int = 20):
        url = self.base + path
        data = None
        headers = {}
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read().decode("utf-8")
                return resp.status, (json.loads(body) if body else {})
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")
            try:
                return e.code, json.loads(body)
            except json.JSONDecodeError:
                return e.code, {"raw": body}

    def get(self, path, **kw):
        return self.request("GET", path, **kw)

    def post(self, path, payload=None, **kw):
        return self.request("POST", path, payload or {}, **kw)


def wait_for(predicate, timeout: float, interval: float = 0.25, label: str = ""):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            last = predicate()
            if last:
                return last
        except Exception:
            pass
        time.sleep(interval)
    if label:
        print(f"[wait-timeout] {label}; last={last}", flush=True)
    return None


def write_inbox_sample(data_dir: Path, wid: str, torque: float) -> Path:
    inbox = data_dir / "inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    path = inbox / f"{wid}.json"
    path.write_text(
        json.dumps({"workpiece_id": wid, "torque_nm": torque, "unit": "N·m"},
                   ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return path


def latest_record_for(cli: Client, wid: str):
    _, data = cli.get(f"/api/records?workpiece_id={urllib.parse.quote(wid)}&limit=5")
    recs = data.get("records", [])
    return recs[0] if recs else None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", required=True)
    ap.add_argument("--data", required=True)
    ap.add_argument("--run-dir", required=True)
    args = ap.parse_args()

    run_dir = Path(args.run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    data_dir = Path(args.data)
    cli = Client(args.base)
    failures = 0

    # 0. 健康与页面
    status, health = cli.get("/api/health")
    if not check("GET /api/health 200", status == 200 and health.get("ok"), f"status={status}"):
        failures += 1
        return _finish(run_dir, failures)
    cur = health.get("recipe", {}).get("current_version")
    check("启动时当前配方为 v2.0（12-01 生效的收紧版）", cur == "v2.0", f"current={cur}")

    for path, marker in [("/", "返检判定"), ("/review", "复核名单"), ("/recipes", "配方版本")]:
        try:
            with urllib.request.urlopen(args.base + path, timeout=10) as resp:
                html = resp.read().decode("utf-8")
            check(f"页面 {path} 可访问且含“{marker}”", resp.status == 200 and marker in html)
        except Exception as e:
            check(f"页面 {path} 可访问", False, repr(e))
            failures += 1

    # 1. 先启动复核（截止序号 = 种子 37 条），后续新记录不会进入本轮
    _, start = cli.post("/api/review/start")
    review = start.get("review", {})
    check("复核启动返回 running", review.get("status") == "running", f"round={review.get('round')}")

    # 等复核跑到至少 2 条已放行比对，制造暂停窗口
    def progress():
        _, st = cli.get("/api/review/status")
        r = st.get("review", {})
        return r if r.get("evaluated", 0) >= 2 or r.get("status") == "done" else None
    r = wait_for(progress, timeout=15, label="review progress>=2")
    check("复核线程确实在扫描历史记录", r is not None,
          f"evaluated={r.get('evaluated') if r else '?'}")

    # 2. 漏报返检：事故工件 W-TQ-1202-02，扭矩 85.5
    _, rc = cli.post("/api/recheck", {"workpiece_id": "W-TQ-1202-02", "torque_nm": 85.5})
    j = rc.get("judgment", {})
    check("漏报工件返检 85.5 -> FAIL", j.get("verdict") == "FAIL",
          f"verdict={j.get('verdict')} version={j.get('recipe_version')} limits={j.get('limits')}")
    check("返检显示所用版号为当前 v2.0", j.get("recipe_version") == "v2.0",
          f"version={j.get('recipe_version')}")
    check("返检响应带回该工件历史记录（含旧版 v1.0 放行）",
          any(h.get("recipe_version_used") == "v1.0" and h.get("verdict") == "PASS"
              for h in rc.get("history", [])),
          f"history={[(h.get('seq'), h.get('recipe_version_used'), h.get('verdict')) for h in rc.get('history', [])]}")

    _, rc2 = cli.post("/api/recheck", {"workpiece_id": "W-TQ-1202-04", "torque_nm": 96.7})
    j2 = rc2.get("judgment", {})
    check("两版均合格样例 96.7 -> PASS(v2.0)",
          j2.get("verdict") == "PASS" and j2.get("recipe_version") == "v2.0",
          f"{j2.get('verdict')} {j2.get('recipe_version')}")

    # 3. 暂停复核，并验证扫描计数冻结
    _, paused = cli.post("/api/review/pause")
    check("暂停接口返回 paused", paused.get("review", {}).get("status") == "paused")
    wait_for(lambda: cli.get("/api/review/status")[1].get("review", {}).get("status") == "paused",
             timeout=5, label="paused state")
    time.sleep(0.7)  # 让工作线程越过当前迭代、阻塞到暂停点
    _, s1 = cli.get("/api/review/status")
    e1 = s1["review"]["evaluated"]
    time.sleep(0.9)
    _, s2 = cli.get("/api/review/status")
    e2 = s2["review"]["evaluated"]
    check("复核暂停后扫描计数冻结（暂停不推进复核）", e1 == e2, f"evaluated {e1} -> {e2}")

    # 4. 复核暂停期间发布 v3.0（发布即生效）
    _, pub = cli.post("/api/recipes/publish", {
        "version": "v3.0", "min_nm": 95.0, "max_nm": 105.0, "target_nm": 100.0,
        "note": "e2e 复核中换版验证"
    })
    check("发布 v3.0 成功", pub.get("ok") is True and pub.get("published", {}).get("version") == "v3.0",
          pub.get("error", ""))
    _, tl = cli.get("/api/recipes")
    check("发布后当前配方立即变为 v3.0", tl.get("current_version") == "v3.0",
          f"current={tl.get('current_version')}")
    versions = [v["version"] for v in tl.get("versions", [])]
    check("旧版 v1.0/v2.0 均保留", "v1.0" in versions and "v2.0" in versions and "v3.0" in versions,
          f"versions={versions}")

    # 5. 暂停期间向 inotify 收件目录投递新件：验证“复核暂停也照常验件”+“新件按检验时新版”
    write_inbox_sample(data_dir, "W-LIVE-V3-LOW", 92.0)   # v2 合格、v3 不合格
    write_inbox_sample(data_dir, "W-LIVE-V3-OK", 100.0)   # 两版都合格
    low = wait_for(lambda: latest_record_for(cli, "W-LIVE-V3-LOW"), timeout=12, label="inotify LOW")
    ok_rec = wait_for(lambda: latest_record_for(cli, "W-LIVE-V3-OK"), timeout=12, label="inotify OK")
    check("inotify 收件线程在复核暂停期间仍处理样例", low is not None and ok_rec is not None)
    check("复核中换版后新件 92.0 按 v3.0 判 FAIL",
          bool(low) and low.get("verdict") == "FAIL" and low.get("recipe_version_used") == "v3.0",
          f"record={low}")
    check("复核中换版后新件 100.0 按 v3.0 判 PASS",
          bool(ok_rec) and ok_rec.get("verdict") == "PASS" and ok_rec.get("recipe_version_used") == "v3.0",
          f"record={ok_rec}")

    # 页面手工录入路径在换版后同样使用 v3.0
    _, rc3 = cli.post("/api/recheck", {"workpiece_id": "W-LIVE-API-V3", "torque_nm": 92.0})
    j3 = rc3.get("judgment", {})
    check("返检页换版后录入 92.0 -> FAIL(v3.0)",
          j3.get("verdict") == "FAIL" and j3.get("recipe_version") == "v3.0",
          f"{j3.get('verdict')} {j3.get('recipe_version')}")

    # 6. 恢复复核并等待完成
    cli.post("/api/review/resume")
    final = wait_for(
        lambda: (lambda r: r if r.get("status") == "done" else None)(
            cli.get("/api/review/status")[1].get("review", {})),
        timeout=40, interval=0.3, label="review done")
    check("复核恢复后完成", final is not None,
          f"status={cli.get('/api/review/status')[1].get('review', {}).get('status')}")

    if final:
        check("本轮读取完整历史判定记录 = 种子 37 条",
              final.get("complete_records_read") == SEED_RECORD_COUNT,
              f"complete_records_read={final.get('complete_records_read')}")
        check("复核截止序号固定为启动时的 37（启动后新件不入本轮）",
              final.get("cutoff_seq") == SEED_RECORD_COUNT,
              f"cutoff_seq={final.get('cutoff_seq')}")
        check("启动前已放行记录数 = 33（37 条中 4 条原判定 FAIL）",
              final.get("released_before_cutoff") == 33,
              f"released={final.get('released_before_cutoff')}")
        findings = final.get("findings", [])
        ids = {f["workpiece_id"] for f in findings}
        check("名单恰好 13 个漏放行工件且与预期一致",
              len(findings) == 13 and ids == EXPECTED_FINDING_IDS,
              f"count={len(findings)} missing={EXPECTED_FINDING_IDS - ids} extra={ids - EXPECTED_FINDING_IDS}")
        check("每条名单都附实际版号 v1.0 与应使用版号 v2.0",
              all(f.get("actual_version") == "v1.0" and f.get("should_version") == "v2.0"
                  for f in findings),
              f"versions={[(f['workpiece_id'], f['actual_version'], f['should_version']) for f in findings[:3]]}...")
        check("v2 生效前的对照组未被列入（按各自原判定时生效配方）",
              not (ids & CONTROL_IDS), f"intersection={ids & CONTROL_IDS}")
        check("名单结论均为应判 FAIL 且带偏差量",
              all(f.get("expected_verdict") == "FAIL" and isinstance(f.get("deviation_nm"), (int, float))
                  for f in findings))

    # 7. 进程统计：inotify 事件确实被生产监听器消费
    _, health2 = cli.get("/api/health")
    stats = health2.get("stats", {})
    check("服务内 inotify 监视线程存活且处理了投递文件",
          stats.get("watcher_alive") is True and stats.get("inbox_files_processed", 0) >= 2,
          f"watcher_alive={stats.get('watcher_alive')} inbox_processed={stats.get('inbox_files_processed')} events={stats.get('watch_events')}")

    result = {
        "base": args.base,
        "all_passed": all(c["ok"] for c in checks),
        "total_checks": len(checks),
        "failed_checks": sum(1 for c in checks if not c["ok"]),
        "checks": checks,
        "final_review": final,
        "server_stats": health2.get("stats"),
    }
    (run_dir / "e2e-result.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"\n[e2e] {sum(1 for c in checks if c['ok'])}/{len(checks)} checks passed; "
          f"result -> {run_dir / 'e2e-result.json'}", flush=True)
    if not result["all_passed"]:
        failures += 1
    return _finish(run_dir, failures)


def _finish(run_dir: Path, failures: int) -> int:
    # 即使提前 return 也尽量落盘
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
