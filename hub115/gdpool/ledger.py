# -*- coding: utf-8 -*-
"""
GD 号池滚动 24 小时用量账本：
  - 每日上限按 GiB 计（默认 750 GiB），窗口为滚动 86400 秒；
  - 只记录 Worker 上报的“已确认字节增量”：每个文件维护 bytes_done 高水位，
    账本增量 = 新高水位 − 旧高水位，重试/重复上报绝不重复计数；
  - 支持手动校准（历史用量录入/修正）与冷却恢复时间估算。
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Iterable, Mapping
from typing import Any, Optional

from ..core.db import transaction

GIB = 1024 ** 3
DEFAULT_DAILY_CAP_BYTES = 750 * GIB
WINDOW_SECONDS = 24 * 3600
FUTURE_SKEW_SECONDS = 300


def _event_pairs(events: Iterable[Any]) -> list[tuple[int, int]]:
    """兼容 (ts, bytes) 元组与 sqlite3.Row/dict（读取 ts/bytes 字段）。"""
    out: list[tuple[int, int]] = []
    for item in events:
        if isinstance(item, (tuple, list)):
            if len(item) < 2:
                continue
            ts, b = item[0], item[1]
        elif isinstance(item, Mapping):
            ts, b = item.get("ts"), item.get("bytes")
        else:
            ts, b = item["ts"], item["bytes"]
        try:
            out.append((int(ts or 0), int(b or 0)))
        except (TypeError, ValueError):
            continue
    return out


def rolling_used(
    events: Iterable[Any],
    now: int,
    *,
    window: int = WINDOW_SECONDS,
) -> int:
    """返回滚动窗口内（now-window, now+skew] 的净用量，最低为 0（允许负数校准）。"""
    cutoff = int(now) - int(window)
    horizon = int(now) + FUTURE_SKEW_SECONDS
    total = 0
    for ts, b in _event_pairs(events):
        if cutoff < ts <= horizon:
            total += b
    return max(0, total)


def estimate_fit_at(
    events: Iterable[Any],
    cap_bytes: int,
    need_bytes: int,
    now: int,
    *,
    window: int = WINDOW_SECONDS,
) -> Optional[int]:
    """
    估算该账号最早何时能腾出 enough 容量容纳 need_bytes：
      - 当前已够或 need_bytes <= 0：返回 now；
      - 单文件超过总容量或窗口内没有任何可释放字节：返回 None；
      - 否则按窗口内正用量事件从旧到新累加，达到缺口时返回该事件过期时间（ts + window）。
    """
    cap = max(0, int(cap_bytes))
    need = max(0, int(need_bytes))
    t = int(now)
    if need > cap:
        return None
    pairs = _event_pairs(events)
    used = rolling_used(pairs, t, window=window)
    if used + need <= cap:
        return t
    deficit = used + need - cap
    cutoff = t - int(window)
    horizon = t + FUTURE_SKEW_SECONDS
    positives = sorted((ts, b) for ts, b in pairs if b > 0 and cutoff < ts <= horizon)
    freed = 0
    for ts, b in positives:
        freed += b
        if freed >= deficit:
            return ts + int(window)
    return None


def next_release_at(events: Iterable[Any], now: int, *, window: int = WINDOW_SECONDS) -> int:
    """窗口内最早一笔正用量过期的时间（用于面板展示“最早释放”），无则返回 0。"""
    cutoff = int(now) - int(window)
    horizon = int(now) + FUTURE_SKEW_SECONDS
    positives = [ts for ts, b in _event_pairs(events) if b > 0 and cutoff < ts <= horizon]
    if not positives:
        return 0
    return min(positives) + int(window)


def fetch_usage_events(
    conn: sqlite3.Connection,
    drive_id: int,
    *,
    now: Optional[int] = None,
    window: int = WINDOW_SECONDS,
) -> list[dict[str, Any]]:
    """读取某账号滚动窗口内的用量事件（按时间正序）。"""
    t = int(now if now is not None else time.time())
    cutoff = t - int(window)
    rows = conn.execute(
        "SELECT ts, bytes FROM gd_usage_events WHERE drive_id = ? AND ts > ? ORDER BY ts ASC, id ASC",
        (int(drive_id), cutoff),
    ).fetchall()
    return [{"ts": int(r["ts"] or 0), "bytes": int(r["bytes"] or 0)} for r in rows]


def add_manual_adjust(
    conn: sqlite3.Connection,
    *,
    drive_id: int,
    bytes_added: int,
    hours_ago: float = 0.0,
    note: str = "",
    now: Optional[int] = None,
) -> int:
    """手动录入/校准历史用量：事件时间 = now - hours_ago*3600（hours_ago 限制在 0~23.99）。"""
    t = int(now if now is not None else time.time())
    ha = max(0.0, min(23.99, float(hours_ago or 0.0)))
    ts = t - int(round(ha * 3600))
    b = int(bytes_added)
    with transaction(conn):
        cur = conn.execute(
            "INSERT INTO gd_usage_events(drive_id, ts, bytes, job_id, file_id, note, created_at) "
            "VALUES (?, ?, ?, 0, 0, ?, ?)",
            (int(drive_id), ts, b, str(note or "").strip()[:200], t),
        )
        return int(cur.lastrowid)


def _apply_high_water_in_tx(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    *,
    drive_id: int,
    reported_bytes: int,
    now: int,
    note: str,
) -> tuple[int, int]:
    """
    文件级高水位记账（必须在事务内调用）：返回 (新高水位, 本次账本增量)。
    账本事件只插入 delta > 0 的增量，重复/回退上报不产生任何新事件。
    """
    old = max(0, int(row["bytes_done"] or 0))
    size = max(0, int(row["size"] or 0))
    reported = max(0, int(reported_bytes or 0))
    if size > 0:
        reported = min(reported, size)
    new_hw = max(old, reported)
    delta = new_hw - old
    if delta > 0:
        conn.execute(
            "INSERT INTO gd_usage_events(drive_id, ts, bytes, job_id, file_id, note, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                int(drive_id),
                int(now),
                int(delta),
                int(row["job_id"] or 0),
                int(row["id"]),
                note,
                int(now),
            ),
        )
    return new_hw, delta


def apply_progress_in_tx(
    conn: sqlite3.Connection,
    *,
    file_id: int,
    drive_id: int,
    reported_bytes: int,
    now: int,
) -> Optional[dict[str, Any]]:
    """
    Worker 进度上报：仅接受“已分配给该账号且状态为 assigned/uploading”的活跃文件。
    返回 {accepted, bytes_done, delta, stop}；文件不存在返回 None。
    """
    row = conn.execute(
        "SELECT jf.id, jf.job_id, jf.size, jf.bytes_done, jf.state, jf.assigned_drive_id, "
        "       j.paused, j.control, j.state AS job_state "
        "FROM gd_job_files jf JOIN gd_jobs j ON j.id = jf.job_id WHERE jf.id = ?",
        (int(file_id),),
    ).fetchone()
    if row is None:
        return None
    stop = bool(int(row["paused"] or 0)) or str(row["control"] or "") == "cancel" or str(row["job_state"] or "") in (
        "paused",
        "cancelled",
    )
    active = str(row["state"] or "") in ("assigned", "uploading") and int(row["assigned_drive_id"] or 0) == int(drive_id)
    if not active:
        return {
            "accepted": False,
            "bytes_done": max(0, int(row["bytes_done"] or 0)),
            "delta": 0,
            "stop": True,
        }
    new_hw, delta = _apply_high_water_in_tx(
        conn,
        row,
        drive_id=int(drive_id),
        reported_bytes=int(reported_bytes or 0),
        now=int(now),
        note="progress",
    )
    conn.execute(
        "UPDATE gd_job_files SET bytes_done = ?, state = CASE WHEN state = 'assigned' THEN 'uploading' ELSE state END, "
        "updated_at = ? WHERE id = ?",
        (new_hw, int(now), int(file_id)),
    )
    return {"accepted": True, "bytes_done": new_hw, "delta": delta, "stop": stop}


def apply_completion_in_tx(
    conn: sqlite3.Connection,
    *,
    file_id: int,
    drive_id: int,
    reported_bytes: int,
    now: int,
) -> Optional[dict[str, Any]]:
    """Worker 文件完成上报：记录最终高水位增量并标记 done；已被取消/完成的忽略。"""
    row = conn.execute(
        "SELECT jf.id, jf.job_id, jf.size, jf.bytes_done, jf.state, jf.assigned_drive_id, "
        "       j.paused, j.control, j.state AS job_state "
        "FROM gd_job_files jf JOIN gd_jobs j ON j.id = jf.job_id WHERE jf.id = ?",
        (int(file_id),),
    ).fetchone()
    if row is None:
        return None
    state = str(row["state"] or "")
    if state in ("done", "error", "cancelled", "skipped"):
        return {"accepted": False, "state": state, "bytes_done": max(0, int(row["bytes_done"] or 0)), "delta": 0}
    assigned = row["assigned_drive_id"]
    paused_pending = bool(int(row["paused"] or 0)) and state == "pending" and assigned is None
    if not paused_pending and int(assigned or 0) != int(drive_id):
        return {"accepted": False, "state": state, "bytes_done": max(0, int(row["bytes_done"] or 0)), "delta": 0}
    new_hw, delta = _apply_high_water_in_tx(
        conn,
        row,
        drive_id=int(drive_id),
        reported_bytes=int(reported_bytes or 0),
        now=int(now),
        note="complete",
    )
    conn.execute(
        "UPDATE gd_job_files SET bytes_done = ?, state = 'done', assigned_drive_id = ?, error = '', "
        "wait_reason = '', next_try_at = 0, updated_at = ? WHERE id = ?",
        (new_hw, int(drive_id), int(now), int(file_id)),
    )
    return {"accepted": True, "state": "done", "bytes_done": new_hw, "delta": delta}


__all__ = [
    "DEFAULT_DAILY_CAP_BYTES",
    "GIB",
    "WINDOW_SECONDS",
    "add_manual_adjust",
    "apply_completion_in_tx",
    "apply_progress_in_tx",
    "estimate_fit_at",
    "fetch_usage_events",
    "next_release_at",
    "rolling_used",
]
