#!/usr/bin/env python3
"""对已启动的两个真实 Flask 服务跑 HTTP 层发布原子性核对。

* ``--fail-base``：服务以 ``TORQUE_RECIPE_WRITE_FAULT=fail-once`` 启动，
  第一次同版号发布必须返回结构化失败（页面据此提示），现行版不变；
  故障耗尽后用**同一版号**重试必须 200 并立即用于新件。
* ``--slow-base``：服务以 ``TORQUE_RECIPE_WRITE_FAULT=slow=3`` 启动（建议在
  strace 下启动），后台发起慢写发布；等待窗口内通过 ``POST /api/recheck``
  与投递 inbox 文件两条真实路径验件，二者记录的版号都必须是旧的 v2.0；
  发布完成后新件按新版判定。

纯标准库；结果写 ``--out`` 的 JSON。
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

checks: list[dict[str, Any]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    checks.append({"name": name, "ok": bool(ok), "detail": detail})
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""), flush=True)
    return bool(ok)


class Client:
    def __init__(self, base: str):
        self.base = base.rstrip("/")

    def request(self, method: str, path: str, payload: Any = None, timeout: float = 30.0):
        data = None
        headers = {}
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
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

    def get(self, path: str, **kw):
        return self.request("GET", path, **kw)

    def post(self, path: str, payload: Any = None, **kw):
        return self.request("POST", path, payload or {}, **kw)


def wait_for(predicate, timeout: float = 15.0, interval: float = 0.2, label: str = ""):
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
    print(f"[wait-timeout] {label}; last={last}", flush=True)
    return None


def latest_record(cli: Client, wid: str):
    _, data = cli.get(f"/api/records?workpiece_id={urllib.parse.quote(wid)}&limit=5")
    recs = data.get("records", [])
    return recs[0] if recs else None


def phase_fail_retry(base: str, out: dict) -> int:
    cli = Client(base)
    failures = 0
    status, health = cli.get("/api/health")
    cur = health.get("recipe", {}).get("current_version")
    check("FAIL 服务健康且当前为种子 v2.0", status == 200 and cur == "v2.0", f"status={status} current={cur}")
    out["health_current"] = cur

    # 页面 HTML 包含失败提示容器与新提交协议说明（原始网页未换框架）。
    try:
        with urllib.request.urlopen(base + "/recipes", timeout=10) as resp:
            html = resp.read().decode("utf-8")
        check("配方页仍为原网页且含发布失败提示容器",
              resp.status == 200 and 'id="publish-error"' in html and "写盘成功后才切换现行版" in html,
              f"len={len(html)}")
        out["recipes_page_markers"] = {
            "publish_error_element": 'id="publish-error"' in html,
            "commit_semantics_copy": "写盘成功后才切换现行版" in html,
        }
    except Exception as exc:  # noqa: BLE001
        check("配方页可访问", False, repr(exc))
        failures += 1

    version = "HTTP-FAIL-V1"
    code, body = cli.post("/api/recipes/publish", {
        "version": version, "min_nm": 96.0, "max_nm": 104.0, "note": "HTTP 写失败样例",
    })
    out["failed_publish_response"] = {"status": code, "body": body}
    check("首次发布（fail-once 注入）返回 500 且 ok=false",
          code == 500 and body.get("ok") is False, f"status={code} body={body}")
    check("失败响应给出中文写盘失败原因与同版号重试指引",
          "写盘失败" in str(body.get("error", "")) and version in str(body.get("error", "")),
          str(body.get("error"))[:200])
    check("失败响应携带未改变的现行版本 v2.0 与 retry_same_version",
          body.get("current_version") == "v2.0" and body.get("retry_same_version") is True,
          f"current={body.get('current_version')}")

    _, tl = cli.get("/api/recipes")
    versions = [v["version"] for v in tl.get("versions", [])]
    check("写失败后版本列表不变（仍 v1/v2）", versions == ["v1.0", "v2.0"], f"versions={versions}")
    check("写失败后时间线 current_version 仍为 v2.0", tl.get("current_version") == "v2.0",
          f"current={tl.get('current_version')}")

    _, rc = cli.post("/api/recheck", {"workpiece_id": "W-HTTP-FAIL-WINDOW", "torque_nm": 95.5})
    j = rc.get("judgment", {})
    check("失败后验件 95.5 仍按 v2.0 判 PASS（未按没保存的 v[96,104] 拦截）",
          j.get("recipe_version") == "v2.0" and j.get("verdict") == "PASS",
          f"{j.get('recipe_version')} {j.get('verdict')} limits={j.get('limits')}")

    # 故障已被 fail-once 耗尽：同一版号、同一进程重试。
    t0 = time.monotonic()
    code2, body2 = cli.post("/api/recipes/publish", {
        "version": version, "min_nm": 96.0, "max_nm": 104.0, "note": "同版号重试成功",
    })
    retry_ms = round((time.monotonic() - t0) * 1000, 1)
    out["retry_publish_response"] = {"status": code2, "body": body2, "client_duration_ms": retry_ms}
    check("同一版号重试发布返回 200 且 ok=true",
          code2 == 200 and body2.get("ok") is True and body2.get("published", {}).get("version") == version,
          f"status={code2} retry_ms={retry_ms} body={body2}")

    _, rc2 = cli.post("/api/recheck", {"workpiece_id": "W-HTTP-RETRY-AFTER", "torque_nm": 95.5})
    j2 = rc2.get("judgment", {})
    check("重试成功后新件 95.5 按 HTTP-FAIL-V1 [96,104] 判 FAIL",
          j2.get("recipe_version") == version and j2.get("verdict") == "FAIL",
          f"{j2.get('recipe_version')} {j2.get('verdict')}")

    # 重复发布同版号仍应被业务校验拒绝（400），说明版本列表语义未被故障破坏。
    code3, body3 = cli.post("/api/recipes/publish", {"version": version, "min_nm": 1, "max_nm": 2})
    check("重试成功后再次发布同版号仍返回 400（不可覆盖）",
          code3 == 400 and body3.get("ok") is False, f"status={code3} body={body3}")

    return failures


def phase_slow_window(base: str, slow_data: Path, out: dict, slow_seconds: float = 3.0) -> int:
    cli = Client(base)
    failures = 0
    status, health = cli.get("/api/health")
    cur = health.get("recipe", {}).get("current_version")
    check("SLOW 服务健康且当前为种子 v2.0", status == 200 and cur == "v2.0", f"status={status} current={cur}")

    version = "HTTP-SLOW-V1"
    publish_result: dict[str, Any] = {}

    def publish_in_thread() -> None:
        publish_result["requested_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        t0 = time.monotonic()
        try:
            code, body = cli.post("/api/recipes/publish", {
                "version": version, "min_nm": 95.0, "max_nm": 105.0,
                "note": "HTTP 慢写窗口",
            }, timeout=30)
            publish_result["status"] = code
            publish_result["body"] = body
            publish_result["duration_ms"] = round((time.monotonic() - t0) * 1000, 1)
        except Exception as exc:  # noqa: BLE001
            publish_result["error"] = repr(exc)

    th = threading.Thread(target=publish_in_thread, name="http-slow-publish", daemon=True)
    wall_start = time.time()
    th.start()
    # 等待服务端进入慢写钩子（slow=3s，留 1.2s 余量后开始窗口验件）。
    time.sleep(min(1.2, slow_seconds * 0.4))

    window: list[dict[str, Any]] = []

    t0 = time.monotonic()
    code, rc = cli.post("/api/recheck", {
        "workpiece_id": "W-HTTP-SLOW-WEB-92", "torque_nm": 92.0,
    })
    web_ms = round((time.monotonic() - t0) * 1000, 1)
    j = rc.get("judgment", {})
    window.append({"path": "recheck-page", "workpiece_id": "W-HTTP-SLOW-WEB-92",
                   "status": code, "version_used": j.get("recipe_version"),
                   "verdict": j.get("verdict"), "latency_ms": web_ms})
    check("慢写窗口内网页录入 92.0 快速完成且按 v2.0 判 PASS",
          code == 200 and j.get("recipe_version") == "v2.0" and j.get("verdict") == "PASS",
          f"status={code} used={j.get('recipe_version')} verdict={j.get('verdict')} latency={web_ms}ms")

    inbox = slow_data / "inbox" / "W-HTTP-SLOW-INBOX-92.json"
    inbox.parent.mkdir(parents=True, exist_ok=True)
    inbox.write_text(json.dumps(
        {"workpiece_id": "W-HTTP-SLOW-INBOX-92", "torque_nm": 92.0},
        ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    t0 = time.monotonic()
    rec = wait_for(lambda: latest_record(cli, "W-HTTP-SLOW-INBOX-92"),
                   timeout=15, label="slow inbox record")
    inbox_ms = round((time.monotonic() - t0) * 1000, 1)
    if rec:
        window.append({"path": "inotify-inbox", "workpiece_id": "W-HTTP-SLOW-INBOX-92",
                       "status": 200, "version_used": rec.get("recipe_version_used"),
                       "verdict": rec.get("verdict"), "latency_ms": inbox_ms,
                       "record_seq": rec.get("seq"), "ts": rec.get("ts")})
    check("慢写窗口内 inbox 样例经 inotify 判定且使用 v2.0 PASS",
          bool(rec) and rec.get("recipe_version_used") == "v2.0" and rec.get("verdict") == "PASS",
          None if not rec else f"used={rec.get('recipe_version_used')} verdict={rec.get('verdict')} seq={rec.get('seq')} wait={inbox_ms}ms")

    code, rc100 = cli.post("/api/recheck", {
        "workpiece_id": "W-HTTP-SLOW-WEB-100", "torque_nm": 100.0,
    })
    j100 = rc100.get("judgment", {})
    window.append({"path": "recheck-page", "workpiece_id": "W-HTTP-SLOW-WEB-100",
                   "status": code, "version_used": j100.get("recipe_version"),
                   "verdict": j100.get("verdict")})
    check("慢写窗口内第二条网页录入 100.0 同样使用 v2.0",
          j100.get("recipe_version") == "v2.0" and j100.get("verdict") == "PASS",
          f"used={j100.get('recipe_version')}")

    th.join(timeout=30)
    publish_result["wall_completed_epoch"] = time.time()
    publish_result["window_started_epoch"] = wall_start + 1.2
    out["slow_publish"] = publish_result
    out["window_judgments"] = window

    check("慢写发布请求最终 200 且发布 HTTP-SLOW-V1",
          not th.is_alive() and publish_result.get("status") == 200
          and publish_result.get("body", {}).get("published", {}).get("version") == version,
          json.dumps({k: v for k, v in publish_result.items() if k != "body"}, ensure_ascii=False))
    check("慢写发布客户端耗时显著大于注入延迟（证明确实等待写盘返回）",
          isinstance(publish_result.get("duration_ms"), (int, float))
          and publish_result["duration_ms"] >= slow_seconds * 1000 * 0.8,
          f"duration_ms={publish_result.get('duration_ms')}")

    _, rc_after = cli.post("/api/recheck", {
        "workpiece_id": "W-HTTP-SLOW-AFTER-92", "torque_nm": 92.0,
    })
    ja = rc_after.get("judgment", {})
    check("慢写发布完成后新件 92.0 按 HTTP-SLOW-V1 [95,105] 判 FAIL",
          ja.get("recipe_version") == version and ja.get("verdict") == "FAIL",
          f"used={ja.get('recipe_version')} verdict={ja.get('verdict')}")

    _, tl = cli.get("/api/recipes")
    check("发布完成后时间线含 v1/v2/HTTP-SLOW-V1 且 current 为新版",
          [v["version"] for v in tl.get("versions", [])] == ["v1.0", "v2.0", version]
          and tl.get("current_version") == version,
          f"versions={[v['version'] for v in tl.get('versions', [])]} current={tl.get('current_version')}")

    return failures


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--fail-base", required=True)
    ap.add_argument("--slow-base", required=True)
    ap.add_argument("--slow-data", required=True, help="慢写服务的 TORQUE_DATA_DIR（用于投递 inbox）")
    ap.add_argument("--out", required=True)
    ap.add_argument("--slow-seconds", type=float, default=3.0)
    args = ap.parse_args()

    result: dict[str, Any] = {"all_passed": False, "checks": checks}
    try:
        f1 = phase_fail_retry(args.fail_base, result.setdefault("fail_retry", {}))
        f2 = phase_slow_window(args.slow_base, Path(args.slow_data),
                              result.setdefault("slow_window", {}), args.slow_seconds)
    except Exception as exc:  # noqa: BLE001
        check("HTTP 核对脚本未预期异常", False, repr(exc))
        f1 = f2 = 1

    result["all_passed"] = all(c["ok"] for c in checks)
    result["total_checks"] = len(checks)
    result["failed_checks"] = sum(1 for c in checks if not c["ok"])
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"\n[http-check] {sum(1 for c in checks if c['ok'])}/{len(checks)} passed -> {out_path}",
          flush=True)
    return 0 if result["all_passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
