"""生成本地样例数据：多版 JSON 配方 + 事故窗口的完整历史判定记录。

用法：
    python -m app.seed --data-dir data [--force] [--if-missing]

数据是确定性的，便于端到端核对：
* v1.0 宽松限值 [80, 120] N·m，2026-11-01 生效；
* v2.0 收紧限值 [90, 110] N·m，2026-12-01 生效（换版通知因 inotify
  队列溢出未送达旧守护进程，事故窗口内记录的“实际版号”仍为 v1.0）；
* 2026-11 月的记录在 v2 生效之前，即使扭矩落在 [90,110] 之外也属于
  当时正确放行（对照组，复核名单不得包含）；
* 2026-12-02 ~ 12-07 的事故窗口中，13 个工件按 v1 放行但按 v2 应不合格。
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from .timeutil import iso, now_cn

RECIPE_ID = "torque-main"

CANONICAL_VERSIONS: list[dict[str, Any]] = [
    {
        "recipe_id": RECIPE_ID,
        "version": "v1.0",
        "published_at": "2026-11-01T08:00:00+08:00",
        "effective_at": "2026-11-01T08:00:00+08:00",
        "min_nm": 80.0,
        "max_nm": 120.0,
        "target_nm": 100.0,
        "note": "初代主轴扭矩配方，宽松公差 ±20 N·m",
    },
    {
        "recipe_id": RECIPE_ID,
        "version": "v2.0",
        "published_at": "2026-12-01T08:00:00+08:00",
        "effective_at": "2026-12-01T08:00:00+08:00",
        "min_nm": 90.0,
        "max_nm": 110.0,
        "target_nm": 100.0,
        "note": "工艺换版收紧为 ±10 N·m；发布通知在扭矩样例洪峰中因 inotify 队列溢出丢失，旧守护进程仍按 v1.0 判定",
    },
]

# (判定时刻, 工件号, 实测扭矩 N·m, 实际使用版号)
# 事故窗口（2026-12）内“实际使用版号”故意全部是 v1.0 —— 漏通知的直接后果。
SEED_ROWS: list[tuple[str, str, float, str]] = [
    # ---- v2 生效之前：按 v1 判定，全部合法（含两个边缘对照组） ----
    ("2026-11-03T09:02:11+08:00", "W-TQ-1103-01", 100.4, "v1.0"),
    ("2026-11-04T10:15:03+08:00", "W-TQ-1104-01", 92.8, "v1.0"),
    ("2026-11-05T14:22:47+08:00", "W-TQ-1105-01", 81.5, "v1.0"),   # 对照组：v2 未生效
    ("2026-11-06T08:40:12+08:00", "W-TQ-1106-01", 119.2, "v1.0"),  # 对照组：v2 未生效
    ("2026-11-08T16:05:55+08:00", "W-TQ-1108-01", 76.3, "v1.0"),   # v1 下也不合格
    ("2026-11-10T11:30:00+08:00", "W-TQ-1110-01", 105.0, "v1.0"),
    ("2026-11-15T09:12:30+08:00", "W-TQ-1115-01", 84.0, "v1.0"),   # 对照组：低段但早于 v2
    ("2026-11-20T13:45:20+08:00", "W-TQ-1120-01", 121.0, "v1.0"),  # v1 下也不合格
    ("2026-11-25T10:05:09+08:00", "W-TQ-1125-01", 99.9, "v1.0"),
    ("2026-11-28T15:50:41+08:00", "W-TQ-1128-01", 110.0, "v1.0"),  # 边界：v2 上限也合格
    # ---- 事故窗口：v2 已生效，但旧进程实际仍用 v1.0 ----
    ("2026-12-02T08:05:12+08:00", "W-TQ-1202-01", 100.2, "v1.0"),
    ("2026-12-02T09:18:33+08:00", "W-TQ-1202-02", 85.5, "v1.0"),   # 漏放行 #1
    ("2026-12-02T10:42:07+08:00", "W-TQ-1202-03", 115.2, "v1.0"),  # 漏放行 #2
    ("2026-12-02T11:03:51+08:00", "W-TQ-1202-04", 96.7, "v1.0"),
    ("2026-12-03T08:30:22+08:00", "W-TQ-1203-01", 88.9, "v1.0"),   # 漏放行 #3
    ("2026-12-03T09:55:14+08:00", "W-TQ-1203-02", 104.3, "v1.0"),
    ("2026-12-03T13:20:48+08:00", "W-TQ-1203-03", 112.8, "v1.0"),  # 漏放行 #4
    ("2026-12-03T15:07:09+08:00", "W-TQ-1203-04", 79.4, "v1.0"),   # v1 下也不合格（未放行）
    ("2026-12-04T08:12:36+08:00", "W-TQ-1204-01", 91.2, "v1.0"),
    ("2026-12-04T10:26:58+08:00", "W-TQ-1204-02", 82.7, "v1.0"),   # 漏放行 #5
    ("2026-12-04T11:48:02+08:00", "W-TQ-1204-03", 109.6, "v1.0"),
    ("2026-12-04T14:33:44+08:00", "W-TQ-1204-04", 118.1, "v1.0"),  # 漏放行 #6
    ("2026-12-05T08:47:19+08:00", "W-TQ-1205-01", 99.5, "v1.0"),
    ("2026-12-05T09:31:27+08:00", "W-TQ-1205-02", 86.4, "v1.0"),   # 漏放行 #7
    ("2026-12-05T10:59:53+08:00", "W-TQ-1205-03", 114.0, "v1.0"),  # 漏放行 #8
    ("2026-12-05T13:14:05+08:00", "W-TQ-1205-04", 101.8, "v1.0"),
    ("2026-12-05T16:40:31+08:00", "W-TQ-1205-05", 122.5, "v1.0"),  # v1 下也不合格
    ("2026-12-06T08:22:44+08:00", "W-TQ-1206-01", 90.0, "v1.0"),   # v2 下限边界，合格
    ("2026-12-06T09:47:12+08:00", "W-TQ-1206-02", 89.9, "v1.0"),   # 漏放行 #9（差 0.1）
    ("2026-12-06T11:05:38+08:00", "W-TQ-1206-03", 110.0, "v1.0"),  # v2 上限边界，合格
    ("2026-12-06T14:19:56+08:00", "W-TQ-1206-04", 110.1, "v1.0"),  # 漏放行 #10（差 0.1）
    ("2026-12-06T15:52:20+08:00", "W-TQ-1206-05", 97.3, "v1.0"),
    ("2026-12-07T08:09:15+08:00", "W-TQ-1207-01", 100.0, "v1.0"),
    ("2026-12-07T09:36:40+08:00", "W-TQ-1207-02", 84.8, "v1.0"),   # 漏放行 #11
    ("2026-12-07T10:51:03+08:00", "W-TQ-1207-03", 116.7, "v1.0"),  # 漏放行 #12
    ("2026-12-07T12:28:17+08:00", "W-TQ-1207-04", 94.6, "v1.0"),
    ("2026-12-07T14:02:52+08:00", "W-TQ-1207-05", 81.9, "v1.0"),   # 漏放行 #13
]

EXPECTED_FINDING_IDS = [
    "W-TQ-1202-02", "W-TQ-1202-03",
    "W-TQ-1203-01", "W-TQ-1203-03",
    "W-TQ-1204-02", "W-TQ-1204-04",
    "W-TQ-1205-02", "W-TQ-1205-03",
    "W-TQ-1206-02", "W-TQ-1206-04",
    "W-TQ-1207-02", "W-TQ-1207-03", "W-TQ-1207-05",
]


def _limits_for(version: str) -> dict[str, float]:
    for v in CANONICAL_VERSIONS:
        if v["version"] == version:
            return {"min_nm": v["min_nm"], "max_nm": v["max_nm"], "unit": "N·m"}
    raise KeyError(version)


def build_recipe_document() -> dict[str, Any]:
    return {
        "recipe_id": RECIPE_ID,
        "name": "主轴扭矩配方",
        "updated_at": iso(now_cn()),
        "versions": [dict(v) for v in CANONICAL_VERSIONS],
    }


def build_records() -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for seq, (ts, wid, torque, used_version) in enumerate(SEED_ROWS, start=1):
        limits = _limits_for(used_version)
        verdict = "PASS" if limits["min_nm"] <= torque <= limits["max_nm"] else "FAIL"
        records.append(
            {
                "seq": seq,
                "ts": ts,
                "workpiece_id": wid,
                "torque_nm": torque,
                "recipe_id": RECIPE_ID,
                "recipe_version_used": used_version,
                "limits": limits,
                "verdict": verdict,
                "released": verdict == "PASS",
                "source": "historical-daemon",
            }
        )
    return records


def seed_data(data_dir: str | Path, force: bool = False, if_missing: bool = False) -> dict[str, int]:
    data = Path(data_dir)
    inbox = data / "inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    (inbox / ".gitkeep").touch(exist_ok=True)

    recipes_path = data / "recipes.json"
    records_path = data / "records.jsonl"

    if recipes_path.exists() and if_missing:
        return {"recipes_written": 0, "records_written": 0, "skipped": 1}

    if force or not recipes_path.exists():
        recipes_path.write_text(
            json.dumps(build_recipe_document(), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    if force or not records_path.exists():
        records = build_records()
        with records_path.open("w", encoding="utf-8") as f:
            for rec in records:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return {"recipes_written": 1, "records_written": len(records), "skipped": 0}

    return {"recipes_written": 0, "records_written": 0, "skipped": 1}


def main() -> None:
    parser = argparse.ArgumentParser(description="初始化扭矩返检系统的本地样例数据")
    parser.add_argument("--data-dir", default="data", help="数据目录（默认 ./data）")
    parser.add_argument("--force", action="store_true", help="覆盖已有 recipes.json/records.jsonl")
    parser.add_argument("--if-missing", action="store_true", help="仅在文件缺失时写入（容器入口用）")
    args = parser.parse_args()
    result = seed_data(args.data_dir, force=args.force, if_missing=args.if_missing)
    print(f"[seed] data_dir={args.data_dir} -> {result}")
    if result.get("records_written"):
        print(f"[seed] 历史判定记录 {result['records_written']} 条；"
              f"预期漏放行名单 {len(EXPECTED_FINDING_IDS)} 个工件")


if __name__ == "__main__":
    main()
