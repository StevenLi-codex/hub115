# -*- coding: utf-8 -*-
"""
GD 号池调度器：
  - 按账号滚动 24h 剩余容量分配待传文件（优先剩余最多，均衡写入）；
  - 容量不足/冷却中的文件保持 pending 并写明 wait_reason，冷却到期后自动恢复；
  - Worker 上报配额错误时标记账号冷却，并把其未完成文件退回队列由其他账号接手；
  - 瞬时错误按指数退避重试，超过次数标记 error。
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Iterable
from typing import Any, Optional

from ..core.db import transaction
from .ledger import (
    DEFAULT_DAILY_CAP_BYTES,
    WINDOW_SECONDS,
    estimate_fit_at,
    fetch_usage_events,
    rolling_used,
)

MAX_ATTEMPTS = 5
COOLDOWN_MIN_SECONDS = 300
QUOTA_FALLBACK_COOLDOWN = 1800
QUOTA_MARKERS = (
    "userratelimitexceeded",
    "ratelimitexceeded",
    "quotaexceeded",
    "storagequotaexceeded",
    "daily limit exceeded",
    "quota",
)


def is_quota_error_text(text: str) -> bool:
    low = str(text or "").lower()
    return any(marker in low for marker in QUOTA_MARKERS)


def get_default_cap(conn: sqlite3.Connection) -> int:
    try:
        row = conn.execute("SELECT value FROM gd_pool_meta WHERE key = 'daily_cap_bytes'").fetchone()
        if row is not None and str(row["value"] or "").strip():
            val = int(str(row["value"]).strip())
            if val > 0:
                return val
    except (sqlite3.Error, TypeError, ValueError):
        pass
    return DEFAULT_DAILY_CAP_BYTES


def set_default_cap(conn: sqlite3.Connection, cap_bytes: int) -> None:
    with transaction(conn):
        conn.execute(
            "INSERT INTO gd_pool_meta(key, value) VALUES ('daily_cap_bytes', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (str(int(cap_bytes)),),
        )


def ensure_meta(conn: sqlite3.Connection) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO gd_pool_meta(key, value) VALUES ('daily_cap_bytes', ?)",
        (str(DEFAULT_DAILY_CAP_BYTES),),
    )


def ensure_account_rows(conn: sqlite3.Connection) -> None:
    rows = conn.execute("SELECT id FROM cloud_drives WHERE kind = 'gdrive' ORDER BY id").fetchall()
    now = int(time.time())
    for r in rows:
        conn.execute(
            "INSERT OR IGNORE INTO gd_pool_accounts(drive_id, updated_at) VALUES (?, ?)",
            (int(r["id"]), now),
        )


def load_accounts(conn: sqlite3.Connection, now: int, *, include_disabled: bool = True) -> list[dict[str, Any]]:
    """汇总每个 GD 账号的容量快照（只读查询，不写库）。"""
    t = int(now)
    default_cap = get_default_cap(conn)
    drives = conn.execute(
        "SELECT id, name, account_email, enabled, status, last_error AS drive_error "
        "FROM cloud_drives WHERE kind = 'gdrive' ORDER BY id"
    ).fetchall()
    pool_rows = {
        int(r["drive_id"]): r
        for r in conn.execute(
            "SELECT drive_id, daily_cap_bytes, cooldown_until, cooling_reason, last_error, last_assigned_at "
            "FROM gd_pool_accounts"
        ).fetchall()
    }
    cutoff = t - WINDOW_SECONDS
    events_by_drive: dict[int, list[dict[str, int]]] = {}
    for r in conn.execute(
        "SELECT drive_id, ts, bytes FROM gd_usage_events WHERE ts > ? ORDER BY ts ASC, id ASC",
        (cutoff,),
    ).fetchall():
        events_by_drive.setdefault(int(r["drive_id"]), []).append(
            {"ts": int(r["ts"] or 0), "bytes": int(r["bytes"] or 0)}
        )
    reserved_by_drive: dict[int, int] = {}
    for r in conn.execute(
        "SELECT assigned_drive_id AS drive_id, "
        "       COALESCE(SUM(CASE WHEN size > bytes_done THEN size - bytes_done ELSE 0 END), 0) AS reserved "
        "FROM gd_job_files WHERE state IN ('assigned','uploading') AND assigned_drive_id IS NOT NULL "
        "GROUP BY assigned_drive_id"
    ).fetchall():
        reserved_by_drive[int(r["drive_id"])] = int(r["reserved"] or 0)

    accounts: list[dict[str, Any]] = []
    for d in drives:
        did = int(d["id"])
        pool = pool_rows.get(did)
        cap = int(pool["daily_cap_bytes"] or 0) if pool is not None else 0
        if cap <= 0:
            cap = default_cap
        used = rolling_used(events_by_drive.get(did, []), t)
        reserved = reserved_by_drive.get(did, 0)
        cooldown_until = int(pool["cooldown_until"] or 0) if pool is not None else 0
        cooling = cooldown_until > t
        enabled = bool(int(d["enabled"] or 0))
        if not include_disabled and not enabled:
            continue
        accounts.append(
            {
                "drive_id": did,
                "name": str(d["name"] or ""),
                "email": str(d["account_email"] or ""),
                "enabled": enabled,
                "drive_status": str(d["status"] or ""),
                "cap": max(0, cap),
                "used": used,
                "reserved": max(0, reserved),
                "available": max(0, cap - used - reserved),
                "cooling": cooling,
                "cooldown_until": cooldown_until if cooling else 0,
                "cooling_reason": str(pool["cooling_reason"] or "") if cooling and pool is not None else "",
                "last_error": str((pool["last_error"] if pool is not None else "") or d["drive_error"] or ""),
                "last_assigned_at": int(pool["last_assigned_at"] or 0) if pool is not None else 0,
                "events": events_by_drive.get(did, []),
            }
        )
    return accounts


def choose_account(
    accounts: Iterable[dict[str, Any]],
    need_bytes: int,
    now: int,
) -> Optional[dict[str, Any]]:
    """从快照中挑一个能容纳 need_bytes 的账号：剩余最多优先，同等剩余按上次分配时间轮转。"""
    need = max(0, int(need_bytes))
    eligible = [
        a
        for a in accounts
        if bool(a.get("enabled", True))
        and not bool(a.get("cooling"))
        and int(a.get("available", 0)) >= need
    ]
    if not eligible:
        return None
    eligible.sort(
        key=lambda a: (
            -int(a.get("available", 0)),
            int(a.get("last_assigned_at", 0) or 0),
            int(a.get("drive_id", 0) or 0),
        )
    )
    return eligible[0]


def clear_expired_cooling(conn: sqlite3.Connection, now: int) -> None:
    conn.execute(
        "UPDATE gd_pool_accounts SET cooldown_until = 0, cooling_reason = '', updated_at = ? "
        "WHERE cooldown_until > 0 AND cooldown_until <= ?",
        (int(now), int(now)),
    )


def _pending_wait(
    accounts: list[dict[str, Any]],
    file_row: sqlite3.Row,
    now: int,
) -> tuple[str, Optional[int]]:
    enabled = [a for a in accounts if a["enabled"]]
    if not enabled:
        return "disabled", None
    size = max(0, int(file_row["size"] or 0))
    done = max(0, int(file_row["bytes_done"] or 0))
    need = max(0, size - done)
    max_cap = max(int(a["cap"]) for a in enabled)
    if size > max_cap:
        return "exceeds_cap", None
    all_cooling = all(bool(a["cooling"]) for a in enabled)
    if all_cooling:
        return "cooling", min(int(a["cooldown_until"]) for a in enabled)
    best: Optional[int] = None
    for a in enabled:
        eff_cap = max(0, int(a["cap"]) - int(a["reserved"]))
        est = estimate_fit_at(a.get("events") or [], eff_cap, need, now)
        if a["cooling"]:
            cd = int(a["cooldown_until"] or 0)
            est = cd if est is None else max(est, cd)
            if est is None:
                est = cd
        if est is not None and (best is None or est < best):
            best = est
    return "capacity", best


def _refresh_job_state(
    conn: sqlite3.Connection,
    job_row: sqlite3.Row,
    accounts: list[dict[str, Any]],
    now: int,
) -> str:
    job_id = int(job_row["id"])
    rows = conn.execute(
        "SELECT state, COUNT(*) AS cnt FROM gd_job_files WHERE job_id = ? GROUP BY state",
        (job_id,),
    ).fetchall()
    counts = {str(r["state"]): int(r["cnt"]) for r in rows}
    total = sum(counts.values())
    active = counts.get("assigned", 0) + counts.get("uploading", 0)
    pending = counts.get("pending", 0)
    failed = counts.get("error", 0)
    enabled = [a for a in accounts if a["enabled"]]
    all_cooling = bool(enabled) and all(bool(a["cooling"]) for a in enabled)
    max_cap = max((int(a["cap"]) for a in enabled), default=0)
    pending_rows = conn.execute(
        "SELECT size FROM gd_job_files WHERE job_id = ? AND state = 'pending'",
        (job_id,),
    ).fetchall()
    fit_possible = any(int(r["size"] or 0) <= max_cap for r in pending_rows)

    cur_state = str(job_row["state"] or "queued")
    if int(job_row["paused"] or 0):
        new_state = "paused"
    elif str(job_row["control"] or "") == "cancel" or cur_state == "cancelled":
        new_state = "cancelled"
    elif active > 0:
        new_state = "running"
    elif pending > 0:
        new_state = "waiting-cooling" if (all_cooling and fit_possible) else "waiting-capacity"
    elif total > 0 and failed > 0:
        new_state = "error"
    else:
        new_state = "done"

    terminal = new_state in ("done", "error", "cancelled")
    started_at = int(job_row["started_at"] or 0)
    finished_at = int(job_row["finished_at"] or 0)
    if new_state == "running" and started_at == 0:
        started_at = int(now)
    if terminal and finished_at == 0:
        finished_at = int(now)
    elif not terminal and finished_at > 0:
        finished_at = 0
    if new_state != cur_state or started_at != int(job_row["started_at"] or 0) or finished_at != int(job_row["finished_at"] or 0):
        conn.execute(
            "UPDATE gd_jobs SET state = ?, started_at = ?, finished_at = ?, updated_at = ? WHERE id = ?",
            (new_state, started_at, finished_at, int(now), job_id),
        )
    return new_state


def tick(conn: sqlite3.Connection, now: Optional[int] = None) -> dict[str, Any]:
    """调度主循环：清理过期冷却、分配 pending 文件、标注等待原因并刷新任务状态。"""
    t = int(now if now is not None else time.time())
    assigned = 0
    with transaction(conn):
        ensure_meta(conn)
        ensure_account_rows(conn)
        clear_expired_cooling(conn, t)
        accounts = load_accounts(conn, t)
        jobs = conn.execute(
            "SELECT * FROM gd_jobs WHERE state NOT IN ('done','cancelled') ORDER BY id ASC"
        ).fetchall()
        for job in jobs:
            jid = int(job["id"])
            if int(job["paused"] or 0) == 0 and str(job["control"] or "") != "cancel":
                pending = conn.execute(
                    "SELECT id, size, bytes_done FROM gd_job_files "
                    "WHERE job_id = ? AND state = 'pending' AND next_try_at <= ? "
                    "ORDER BY size DESC, id ASC",
                    (jid, t),
                ).fetchall()
                for f in pending:
                    size = max(0, int(f["size"] or 0))
                    done = max(0, int(f["bytes_done"] or 0))
                    need = max(0, size - done)
                    chosen = choose_account(accounts, need, t)
                    if chosen is None:
                        continue
                    conn.execute(
                        "UPDATE gd_job_files SET state = 'assigned', assigned_drive_id = ?, wait_reason = '', "
                        "error = '', next_try_at = 0, updated_at = ? WHERE id = ?",
                        (int(chosen["drive_id"]), t, int(f["id"])),
                    )
                    conn.execute(
                        "UPDATE gd_pool_accounts SET last_assigned_at = ?, updated_at = ? WHERE drive_id = ?",
                        (t, t, int(chosen["drive_id"])),
                    )
                    chosen["available"] = max(0, int(chosen["available"]) - need)
                    chosen["reserved"] = int(chosen["reserved"]) + need
                    chosen["last_assigned_at"] = t
                    if int(job["started_at"] or 0) == 0:
                        conn.execute("UPDATE gd_jobs SET started_at = ?, updated_at = ? WHERE id = ?", (t, t, jid))
                    assigned += 1

            # 标注仍未分配文件的等待原因（retry 退避期内保留 retry）
            still_pending = conn.execute(
                "SELECT id, size, bytes_done, wait_reason, next_try_at FROM gd_job_files "
                "WHERE job_id = ? AND state = 'pending'",
                (jid,),
            ).fetchall()
            for f in still_pending:
                if str(f["wait_reason"] or "") == "retry" and int(f["next_try_at"] or 0) > t:
                    continue
                reason, _est = _pending_wait(accounts, f, t)
                if str(f["wait_reason"] or "") != reason or int(f["next_try_at"] or 0) != 0:
                    conn.execute(
                        "UPDATE gd_job_files SET wait_reason = ?, next_try_at = 0, updated_at = ? WHERE id = ?",
                        (reason, t, int(f["id"])),
                    )
            _refresh_job_state(conn, job, accounts, t)
    return {"ok": True, "assigned": assigned, "now": t}


def handle_file_error(
    conn: sqlite3.Connection,
    *,
    worker_id: str,
    drive_id: int,
    file_id: int,
    error: str,
    error_kind: str = "",
    now: Optional[int] = None,
    max_attempts: int = MAX_ATTEMPTS,
) -> dict[str, Any]:
    """
    处理 Worker 上报的文件失败：
      - quota：账号进入冷却（自动估算最早恢复时间），该账号所有未完成文件退回 pending 等待重分配；
      - fatal：文件直接标记 error；
      - 其他（瞬态）：指数退避重试，超过 max_attempts 后标记 error。
    """
    t = int(now if now is not None else time.time())
    err = str(error or "").strip()[:500] or "unknown error"
    kind = str(error_kind or "").strip().lower()
    with transaction(conn):
        ensure_meta(conn)
        row = conn.execute(
            "SELECT jf.id, jf.job_id, jf.size, jf.bytes_done, jf.state, jf.assigned_drive_id, jf.attempts, "
            "       j.state AS job_state "
            "FROM gd_job_files jf JOIN gd_jobs j ON j.id = jf.job_id WHERE jf.id = ?",
            (int(file_id),),
        ).fetchone()
        if row is None:
            raise ValueError("文件不存在")
        if int(row["assigned_drive_id"] or 0) != int(drive_id) or str(row["state"] or "") not in ("assigned", "uploading"):
            return {"ok": True, "ignored": True, "state": str(row["state"] or "")}

        if not kind:
            kind = "quota" if is_quota_error_text(err) else "transient"

        if kind == "quota":
            cap_row = conn.execute(
                "SELECT daily_cap_bytes FROM gd_pool_accounts WHERE drive_id = ?", (int(drive_id),)
            ).fetchone()
            cap = int(cap_row["daily_cap_bytes"] or 0) if cap_row is not None else 0
            if cap <= 0:
                cap = get_default_cap(conn)
            events = fetch_usage_events(conn, int(drive_id), now=t)
            need = max(0, int(row["size"] or 0) - int(row["bytes_done"] or 0))
            est = estimate_fit_at(events, cap, need, t)
            cooldown = max(t + COOLDOWN_MIN_SECONDS, int(est) if est is not None else t + QUOTA_FALLBACK_COOLDOWN)
            if est is None:
                cooldown = max(cooldown, t + QUOTA_FALLBACK_COOLDOWN)
            conn.execute(
                "INSERT INTO gd_pool_accounts(drive_id, cooldown_until, cooling_reason, last_error, updated_at) "
                "VALUES (?, ?, 'quota', ?, ?) "
                "ON CONFLICT(drive_id) DO UPDATE SET cooldown_until = excluded.cooldown_until, "
                "cooling_reason = excluded.cooling_reason, last_error = excluded.last_error, updated_at = excluded.updated_at",
                (int(drive_id), int(cooldown), err, t),
            )
            conn.execute(
                "UPDATE gd_job_files SET state = 'pending', assigned_drive_id = NULL, wait_reason = 'cooling', "
                "error = ?, updated_at = ? WHERE assigned_drive_id = ? AND state IN ('assigned','uploading')",
                (err, t, int(drive_id)),
            )
            return {"ok": True, "kind": "quota", "cooldown_until": int(cooldown), "file_state": "pending"}

        if kind == "fatal":
            conn.execute(
                "UPDATE gd_job_files SET state = 'error', assigned_drive_id = NULL, error = ?, "
                "next_try_at = 0, wait_reason = '', updated_at = ? WHERE id = ?",
                (err, t, int(file_id)),
            )
            return {"ok": True, "kind": "fatal", "file_state": "error"}

        attempts = int(row["attempts"] or 0) + 1
        if attempts >= int(max_attempts):
            conn.execute(
                "UPDATE gd_job_files SET state = 'error', assigned_drive_id = NULL, error = ?, attempts = ?, "
                "next_try_at = 0, wait_reason = '', updated_at = ? WHERE id = ?",
                (err, attempts, t, int(file_id)),
            )
            return {"ok": True, "kind": "transient", "file_state": "error", "attempts": attempts}
        delay = min(3600, 60 * (2 ** max(0, attempts - 1)))
        conn.execute(
            "UPDATE gd_job_files SET state = 'pending', assigned_drive_id = NULL, error = ?, attempts = ?, "
            "wait_reason = 'retry', next_try_at = ?, updated_at = ? WHERE id = ?",
            (err, attempts, t + delay, t, int(file_id)),
        )
        return {
            "ok": True,
            "kind": "transient",
            "file_state": "pending",
            "attempts": attempts,
            "next_try_at": t + delay,
        }


__all__ = [
    "MAX_ATTEMPTS",
    "choose_account",
    "clear_expired_cooling",
    "ensure_account_rows",
    "ensure_meta",
    "get_default_cap",
    "handle_file_error",
    "is_quota_error_text",
    "load_accounts",
    "set_default_cap",
    "tick",
]
