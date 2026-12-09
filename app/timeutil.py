"""统一的时区与时间序列化工具。

工厂叙事发生在东八区；所有时间戳以带偏移的 ISO-8601 存储，
配方“生效时刻”与历史判定时刻都可以直接比较。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

CN_TZ = timezone(timedelta(hours=8), name="Asia/Shanghai")


def now_cn() -> datetime:
    """当前时刻（东八区，带 tzinfo）。"""
    return datetime.now(CN_TZ)


def iso(dt: datetime | None = None) -> str:
    """格式化为秒级 ISO-8601（带 +08:00 偏移）。"""
    if dt is None:
        dt = now_cn()
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=CN_TZ)
    return dt.astimezone(CN_TZ).isoformat(timespec="seconds")


def parse_iso(value: str) -> datetime:
    """解析 ISO-8601；裸时间按东八区处理。"""
    dt = datetime.fromisoformat(str(value))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=CN_TZ)
    return dt.astimezone(CN_TZ)
