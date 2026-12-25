# -*- coding: utf-8 -*-
"""
GD 号池服务门面：
  - 任务创建、暂停/恢复/取消；
  - 面板状态聚合（GET /api/gdpool/status 一次返回账号、任务、Worker 全部信息）；
  - Worker 协议（心跳/领取/进度/完成/失败）与专用 Bearer 令牌（Vault 密封保存，永不回显/记日志）；
  - 后台轻量调度线程（每 5 秒 tick，仅操作用户创建的 GD 号池任务，不影响 hub115 既有行为）。
"""

from __future__ import annotations

import hmac
import secrets
import sqlite3
import threading
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Optional

from ..core.db import connect, transaction
from ..vault import Vault
from . import ledger, scheduler
from .ledger import DEFAULT_DAILY_CAP_BYTES, GIB, WINDOW_SECONDS, estimate_fit_at, next_release_at

AGENT_TOKEN_AAD = "gdpool:agent_token"
AGENT_TOKEN_META_KEY = "agent_token_secret_id"
WORKER_ONLINE_SECONDS = 45
MAX_JOB_FILES = 20000
MAX_DAILY_CAP_BYTES = 100 * 1024 * GIB


def _clip(text: Any, limit: int = 300) -> str:
    return str(text or "").strip()[:limit]


def _as_int(value: Any, name: str, *, minimum: int = 0, maximum: Optional[int] = None) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} 必须为整数") from exc
    if n < minimum:
        raise ValueError(f"{name} 不能小于 {minimum}")
    if maximum is not None and n > maximum:
        raise ValueError(f"{name} 不能大于 {maximum}")
    return n


def normalize_rel_path(raw: Any) -> str:
    """规范化相对路径：禁止绝对路径与 .. 穿越，统一用 / 分隔。"""
    s = str(raw or "").strip().replace("\\", "/")
    if not s:
        raise ValueError("文件路径不能为空")
    if s.startswith("/") or s.startswith("~"):
        raise ValueError(f"文件路径必须为相对路径: {raw!r}")
    parts: list[str] = []
    for part in s.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise ValueError(f"文件路径不允许包含 ..: {raw!r}")
        parts.append(part)
    if not parts:
        raise ValueError(f"非法文件路径: {raw!r}")
    return "/".join(parts)


class GdPoolService:
    def __init__(
        self,
        cfg_getter: Callable[[], Any],
        vault: Vault,
        *,
        logger: Optional[Callable[[str], None]] = None,
    ):
        self._cfg_getter = cfg_getter
        self._vault = vault
        self._logger = logger
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    # ------------------------------------------------------------ 基础设施
    def _db_path(self) -> Path:
        return Path(self._cfg_getter().db_path)

    def _log(self, msg: str) -> None:
        if self._logger:
            try:
                self._logger(msg)
            except Exception:
                pass

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="hub115-gdpool", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.wait(5.0):
            self.tick()

    def tick(self, now: Optional[int] = None) -> dict[str, Any]:
        """执行一次调度 tick；保守捕获异常，绝不拖垮 Web 服务。"""
        try:
            conn = connect(self._db_path(), readonly=False)
            try:
                return scheduler.tick(conn, now)
            finally:
                conn.close()
        except Exception as exc:
            self._log(f"[hub115-gdpool] 调度异常: {type(exc).__name__}: {exc}")
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    def _worker_id(self, value: Any) -> str:
        wid = str(value or "").strip()
        if not wid or len(wid) > 128 or any(c.isspace() for c in wid):
            raise ValueError("worker_id 非法")
        return wid

    # ------------------------------------------------------------ 面板状态聚合
    def status_view(self, now: Optional[int] = None) -> dict[str, Any]:
        t = int(now if now is not None else time.time())
        path = self._db_path()
        if not path.is_file():
            return {
                "ok": True,
                "now": t,
                "daily_cap_bytes": DEFAULT_DAILY_CAP_BYTES,
                "window_seconds": WINDOW_SECONDS,
                "agent_token_set": False,
                "worker": {"connected": False, "worker_id": "", "hostname": "", "last_seen": 0},
                "accounts": [],
                "jobs": [],
            }
        conn = connect(path, readonly=True)
        try:
            accounts = scheduler.load_accounts(conn, t)
            default_cap = scheduler.get_default_cap(conn)
            meta_row = conn.execute(
                "SELECT value FROM gd_pool_meta WHERE key = ?", (AGENT_TOKEN_META_KEY,)
            ).fetchone()
            token_set = bool(meta_row is not None and str(meta_row["value"] or "").strip())

            wrow = conn.execute(
                "SELECT worker_id, hostname, version, last_seen FROM gd_workers ORDER BY last_seen DESC LIMIT 1"
            ).fetchone()
            worker: dict[str, Any] = {
                "connected": False,
                "worker_id": "",
                "hostname": "",
                "version": "",
                "last_seen": 0,
                "age_seconds": None,
            }
            worker_accounts: dict[int, sqlite3.Row] = {}
            if wrow is not None:
                last_seen = int(wrow["last_seen"] or 0)
                connected = bool(last_seen and (t - last_seen) <= WORKER_ONLINE_SECONDS)
                worker = {
                    "connected": connected,
                    "worker_id": str(wrow["worker_id"] or ""),
                    "hostname": str(wrow["hostname"] or ""),
                    "version": str(wrow["version"] or ""),
                    "last_seen": last_seen,
                    "age_seconds": max(0, t - last_seen) if last_seen else None,
                }
                for r in conn.execute(
                    "SELECT * FROM gd_worker_accounts WHERE worker_id = ?", (str(wrow["worker_id"]),)
                ).fetchall():
                    worker_accounts[int(r["drive_id"])] = r

            accounts_by_id = {int(a["drive_id"]): a for a in accounts}
            # 查找 Worker 当前文件所属任务（用于状态面板显示）
            current_job_by_file: dict[int, int] = {}
            cur_file_ids = [int(r["current_file_id"]) for r in worker_accounts.values() if r["current_file_id"]]
            if cur_file_ids:
                ph = ",".join("?" for _ in cur_file_ids)
                for r in conn.execute(
                    f"SELECT id, job_id FROM gd_job_files WHERE id IN ({ph})", cur_file_ids
                ).fetchall():
                    current_job_by_file[int(r["id"])] = int(r["job_id"] or 0)

            accounts_out: list[dict[str, Any]] = []
            for a in accounts:
                did = int(a["drive_id"])
                cap = max(1, int(a["cap"]))
                used = max(0, int(a["used"]))
                wacc = worker_accounts.get(did) if worker["connected"] else None
                current = None
                if wacc is not None:
                    cfid = int(wacc["current_file_id"] or 0) or None
                    csize = max(0, int(wacc["size"] or 0))
                    cdone = max(0, int(wacc["bytes_done"] or 0))
                    current = {
                        "file_id": cfid,
                        "job_id": current_job_by_file.get(cfid or 0, 0),
                        "path": str(wacc["current_path"] or ""),
                        "bytes_done": cdone,
                        "size": csize,
                        "percent": round(min(100.0, (cdone / csize * 100.0) if csize > 0 else 0.0), 1),
                        "speed": float(wacc["speed"] or 0.0),
                        "state": str(wacc["state"] or ""),
                    }
                accounts_out.append(
                    {
                        "drive_id": did,
                        "name": str(a["name"] or ""),
                        "email": str(a["email"] or ""),
                        "enabled": bool(a["enabled"]),
                        "cap_bytes": int(a["cap"]),
                        "used_24h": used,
                        "used_pct": round(min(100.0, used / cap * 100.0), 1),
                        "reserved_bytes": int(a["reserved"]),
                        "remaining_bytes": max(0, int(a["cap"]) - used),
                        "available_bytes": int(a["available"]),
                        "cooling": bool(a["cooling"]),
                        "cooldown_until": int(a["cooldown_until"]),
                        "cooling_reason": str(a["cooling_reason"] or ""),
                        "recovery_at": int(a["cooldown_until"]) if a["cooling"] else 0,
                        "next_release_at": next_release_at(a.get("events") or [], t),
                        "last_error": str(a["last_error"] or ""),
                        "current": current,
                        "worker_state": str(wacc["state"] or "") if wacc is not None else "",
                        "worker_files_done": int(wacc["files_done"] or 0) if wacc is not None else 0,
                        "worker_files_total": int(wacc["files_total"] or 0) if wacc is not None else 0,
                    }
                )

            # 任务当前速度汇总（来自在线 Worker 正在上传的文件）
            speed_by_job: dict[int, float] = {}
            if worker["connected"]:
                rows = conn.execute(
                    "SELECT jf.job_id AS job_id, COALESCE(SUM(wa.speed), 0) AS speed "
                    "FROM gd_worker_accounts wa JOIN gd_job_files jf ON jf.id = wa.current_file_id "
                    "WHERE wa.worker_id = ? AND wa.current_file_id IS NOT NULL AND wa.speed > 0 "
                    "GROUP BY jf.job_id",
                    (worker["worker_id"],),
                ).fetchall()
                for r in rows:
                    speed_by_job[int(r["job_id"])] = float(r["speed"] or 0.0)

            # 所有云盘名称（含源盘）
            drive_names = {
                int(r["id"]): str(r["name"] or "")
                for r in conn.execute("SELECT id, name FROM cloud_drives WHERE kind = 'gdrive'").fetchall()
            }

            jobs_out: list[dict[str, Any]] = []
            job_rows = conn.execute("SELECT * FROM gd_jobs ORDER BY id DESC LIMIT 100").fetchall()
            for j in job_rows:
                jid = int(j["id"])
                stat_rows = conn.execute(
                    "SELECT state, COUNT(*) AS cnt, COALESCE(SUM(size), 0) AS bytes_total, "
                    "       COALESCE(SUM(bytes_done), 0) AS bytes_done "
                    "FROM gd_job_files WHERE job_id = ? GROUP BY state",
                    (jid,),
                ).fetchall()
                counts: dict[str, int] = {}
                bytes_total = 0
                bytes_done = 0
                for r in stat_rows:
                    st = str(r["state"])
                    counts[st] = int(r["cnt"] or 0)
                    bytes_total += int(r["bytes_total"] or 0)
                    bytes_done += int(r["bytes_done"] or 0)
                files_total = sum(counts.values())
                files_done = counts.get("done", 0)
                files_error = counts.get("error", 0)
                files_pending = counts.get("pending", 0)
                files_active = counts.get("assigned", 0) + counts.get("uploading", 0)
                bytes_done = min(bytes_done, bytes_total) if bytes_total > 0 else bytes_done

                wait_rows = conn.execute(
                    "SELECT wait_reason, COUNT(*) AS cnt FROM gd_job_files "
                    "WHERE job_id = ? AND state = 'pending' GROUP BY wait_reason",
                    (jid,),
                ).fetchall()
                wait_reasons = {str(r["wait_reason"] or ""): int(r["cnt"] or 0) for r in wait_rows}

                pending_min_row = conn.execute(
                    "SELECT MIN(size) AS sz FROM gd_job_files WHERE job_id = ? AND state = 'pending'",
                    (jid,),
                ).fetchone()
                pending_min = int(pending_min_row["sz"] or 0) if pending_min_row is not None else 0
                next_ready = 0
                if pending_min_row is not None and pending_min_row["sz"] is not None:
                    ests: list[int] = []
                    for a in accounts:
                        if not a["enabled"]:
                            continue
                        eff_cap = max(0, int(a["cap"]) - int(a["reserved"]))
                        est = estimate_fit_at(a.get("events") or [], eff_cap, pending_min, t)
                        if a["cooling"]:
                            cd = int(a["cooldown_until"] or 0)
                            est = cd if est is None else max(est, cd)
                        if est is not None:
                            ests.append(int(est))
                    if ests:
                        next_ready = min(ests)

                speed = float(speed_by_job.get(jid, 0.0))
                remaining_bytes = max(0, bytes_total - bytes_done)
                eta_seconds = int(round(remaining_bytes / speed)) if speed > 0 and remaining_bytes > 0 else None
                pct = (
                    round(min(100.0, bytes_done / bytes_total * 100.0), 1)
                    if bytes_total > 0
                    else (round(files_done / files_total * 100.0, 1) if files_total > 0 else 0.0)
                )

                sample_rows = conn.execute(
                    "SELECT id, rel_path, size, state, assigned_drive_id, bytes_done, error, attempts, wait_reason, next_try_at "
                    "FROM gd_job_files WHERE job_id = ? AND state NOT IN ('done','skipped','cancelled') "
                    "ORDER BY CASE state WHEN 'uploading' THEN 0 WHEN 'assigned' THEN 1 WHEN 'error' THEN 2 ELSE 3 END, id ASC LIMIT 12",
                    (jid,),
                ).fetchall()
                sample_files = []
                for f in sample_rows:
                    did = int(f["assigned_drive_id"] or 0)
                    sample_files.append(
                        {
                            "id": int(f["id"]),
                            "path": str(f["rel_path"] or ""),
                            "size": int(f["size"] or 0),
                            "state": str(f["state"] or ""),
                            "assigned_drive_id": did or None,
                            "assigned_name": str(accounts_by_id.get(did, {}).get("name") or ""),
                            "bytes_done": int(f["bytes_done"] or 0),
                            "error": str(f["error"] or ""),
                            "attempts": int(f["attempts"] or 0),
                            "wait_reason": str(f["wait_reason"] or ""),
                            "next_try_at": int(f["next_try_at"] or 0),
                        }
                    )

                sdid = str(j["source_drive_id"] or 0)
                source_drive_id = int(sdid) if str(sdid).isdigit() else 0
                source_drive_name = drive_names.get(source_drive_id, "")
                kind = str(j["source_kind"] or "local")
                if kind == "gd":
                    source_label = f"{source_drive_name or ('GD#' + str(source_drive_id))}:{str(j['source_folder_path'] or j['source_folder_id'] or '')}"
                else:
                    source_label = str(j["source_local_path"] or "")
                target_label = f"共享盘 {j['target_shared_drive_id']}:{str(j['target_folder_path'] or j['target_folder_id'] or '')}"
                jobs_out.append(
                    {
                        "id": jid,
                        "name": str(j["name"] or ""),
                        "state": str(j["state"] or "queued"),
                        "paused": bool(int(j["paused"] or 0)),
                        "source": {
                            "kind": kind,
                            "drive_id": source_drive_id,
                            "drive_name": source_drive_name,
                            "folder_id": str(j["source_folder_id"] or ""),
                            "folder_path": str(j["source_folder_path"] or ""),
                            "local_path": str(j["source_local_path"] or ""),
                            "label": source_label,
                        },
                        "target": {
                            "shared_drive_id": str(j["target_shared_drive_id"] or ""),
                            "folder_id": str(j["target_folder_id"] or ""),
                            "folder_path": str(j["target_folder_path"] or ""),
                            "label": target_label,
                        },
                        "source_label": source_label,
                        "target_label": target_label,
                        "files_total": files_total,
                        "files_done": files_done,
                        "files_error": files_error,
                        "files_pending": files_pending,
                        "files_active": files_active,
                        "bytes_total": bytes_total,
                        "bytes_done": bytes_done,
                        "percent": pct,
                        "speed": round(speed, 2),
                        "eta_seconds": eta_seconds,
                        "wait_reasons": wait_reasons,
                        "next_ready_at": next_ready,
                        "waiting": {"files": files_pending, "reasons": wait_reasons, "next_ready_at": next_ready},
                        "files_sample": sample_files,
                        "created_at": int(j["created_at"] or 0),
                        "started_at": int(j["started_at"] or 0),
                        "finished_at": int(j["finished_at"] or 0),
                        "updated_at": int(j["updated_at"] or 0),
                        "error": str(j["error"] or ""),
                        "can_pause": not bool(int(j["paused"] or 0)) and str(j["state"] or "") not in ("done", "error", "cancelled"),
                        "can_resume": bool(int(j["paused"] or 0)) and str(j["state"] or "") not in ("done", "error", "cancelled"),
                        "can_cancel": str(j["state"] or "") not in ("done", "cancelled"),
                    }
                )

            return {
                "ok": True,
                "now": t,
                "server_ts": t,
                "daily_cap_bytes": default_cap,
                "window_seconds": WINDOW_SECONDS,
                "agent_token_set": token_set,
                "worker": worker,
                "accounts": accounts_out,
                "jobs": jobs_out,
            }
        finally:
            conn.close()

    # ------------------------------------------------------------ 任务管理
    def create_job(self, body: Mapping[str, Any], now: Optional[int] = None) -> dict[str, Any]:
        t = int(now if now is not None else time.time())
        if not isinstance(body, Mapping):
            raise ValueError("请求体必须为 JSON 对象")
        src = body.get("source") if isinstance(body.get("source"), Mapping) else {}
        tgt = body.get("target") if isinstance(body.get("target"), Mapping) else {}
        kind = str(src.get("kind") or body.get("source_kind") or "local").strip().lower()
        if kind not in ("gd", "local"):
            raise ValueError("source.kind 仅支持 gd 或 local")

        source_drive_id = 0
        source_folder_id = ""
        source_folder_path = ""
        source_local_path = ""
        drive_name = ""
        if kind == "gd":
            source_drive_id = _as_int(src.get("drive_id", body.get("source_drive_id", 0)), "source.drive_id", minimum=1)
            source_folder_id = _clip(src.get("folder_id", body.get("source_folder_id", "")), 200)
            source_folder_path = _clip(src.get("folder_path", body.get("source_folder_path", "")), 500)
            if not source_folder_id and not source_folder_path:
                raise ValueError("GD 源必须提供 folder_id 或 folder_path")
        else:
            source_local_path = str(
                src.get("local_path", body.get("source_local_path", "")) or ""
            ).strip()
            if not source_local_path or not source_local_path.startswith("/"):
                raise ValueError("本地源必须提供伦敦 Worker 上的绝对路径 source.local_path")

        shared_drive_id = _clip(
            tgt.get("shared_drive_id", body.get("target_shared_drive_id", "")), 200
        )
        target_folder_id = _clip(tgt.get("folder_id", body.get("target_folder_id", "")), 200)
        target_folder_path = _clip(tgt.get("folder_path", body.get("target_folder_path", "")), 500)
        if not shared_drive_id:
            raise ValueError("目标必须提供共享盘 ID（target.shared_drive_id）")
        if not target_folder_id and not target_folder_path:
            raise ValueError("目标必须提供 folder_id 或 folder_path")

        raw_files: list[Any] = []
        if isinstance(body.get("files"), list):
            raw_files = list(body["files"])
        elif body.get("paths") is not None:
            paths_val = body.get("paths")
            if isinstance(paths_val, str):
                raw_files = [ln for ln in paths_val.splitlines() if ln.strip()]
            elif isinstance(paths_val, list):
                raw_files = list(paths_val)
        if not raw_files:
            raise ValueError("文件列表不能为空")
        if len(raw_files) > MAX_JOB_FILES:
            raise ValueError(f"单个任务文件数不能超过 {MAX_JOB_FILES}")

        files: list[tuple[str, int]] = []
        seen: set[str] = set()
        for item in raw_files:
            size_raw: Any = 0
            if isinstance(item, Mapping):
                path_raw = item.get("path", item.get("rel_path", item.get("name", "")))
                size_raw = item.get("size", 0)
            elif isinstance(item, str):
                line = item.strip()
                path_raw = line
                if "\t" in line:
                    left, right = line.rsplit("\t", 1)
                    if right.strip().isdigit():
                        path_raw, size_raw = left, right.strip()
            else:
                raise ValueError("文件列表项格式非法")
            rel = normalize_rel_path(path_raw)
            size = _as_int(size_raw if size_raw not in (None, "") else 0, "size", minimum=0)
            if rel in seen:
                raise ValueError(f"文件路径重复: {rel}")
            seen.add(rel)
            files.append((rel, size))

        name = _clip(body.get("name"), 120)
        conn = connect(self._db_path(), readonly=False)
        try:
            if kind == "gd":
                drow = conn.execute(
                    "SELECT id, name FROM cloud_drives WHERE id = ? AND kind = 'gdrive'", (source_drive_id,)
                ).fetchone()
                if drow is None:
                    raise ValueError(f"源 GD 账号不存在: {source_drive_id}")
                drive_name = str(drow["name"] or "")
            if not name:
                src_lbl = f"{drive_name or ('GD#' + str(source_drive_id))}:{source_folder_path or source_folder_id}" if kind == "gd" else source_local_path
                name = (src_lbl + " → " + (target_folder_path or target_folder_id))[:120]
            with transaction(conn):
                cur = conn.execute(
                    "INSERT INTO gd_jobs(name, source_kind, source_drive_id, source_folder_id, source_folder_path, "
                    "source_local_path, target_shared_drive_id, target_folder_id, target_folder_path, state, "
                    "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?)",
                    (
                        name,
                        kind,
                        source_drive_id,
                        source_folder_id,
                        source_folder_path,
                        source_local_path,
                        shared_drive_id,
                        target_folder_id,
                        target_folder_path,
                        t,
                        t,
                    ),
                )
                jid = int(cur.lastrowid)
                conn.executemany(
                    "INSERT INTO gd_job_files(job_id, rel_path, size, state, updated_at) VALUES (?, ?, ?, 'pending', ?)",
                    [(jid, rel, size, t) for rel, size in files],
                )
            scheduler.tick(conn, t)
            row = conn.execute("SELECT state FROM gd_jobs WHERE id = ?", (jid,)).fetchone()
            return {
                "ok": True,
                "job_id": jid,
                "name": name,
                "state": str(row["state"] or "queued") if row is not None else "queued",
                "files": len(files),
                "bytes_total": sum(s for _, s in files),
            }
        finally:
            conn.close()

    def _job_action(self, job_id: int, action: str, now: Optional[int] = None) -> dict[str, Any]:
        t = int(now if now is not None else time.time())
        conn = connect(self._db_path(), readonly=False)
        try:
            with transaction(conn):
                job = conn.execute("SELECT * FROM gd_jobs WHERE id = ?", (int(job_id),)).fetchone()
                if job is None:
                    raise KeyError("任务不存在")
                state = str(job["state"] or "")
                if action == "pause":
                    if state in ("done", "error", "cancelled"):
                        raise ValueError("任务已结束，无法暂停")
                    if int(job["paused"] or 0) and state == "paused":
                        return {"ok": True, "job_id": int(job_id), "state": "paused"}
                    conn.execute(
                        "UPDATE gd_jobs SET paused = 1, control = '', state = 'paused', updated_at = ? WHERE id = ?",
                        (t, int(job_id)),
                    )
                    conn.execute(
                        "UPDATE gd_job_files SET state = 'pending', assigned_drive_id = NULL, wait_reason = '', "
                        "next_try_at = 0, updated_at = ? WHERE job_id = ? AND state IN ('assigned','uploading')",
                        (t, int(job_id)),
                    )
                    return {"ok": True, "job_id": int(job_id), "state": "paused"}
                if action == "resume":
                    if state in ("done", "error", "cancelled"):
                        raise ValueError("任务已结束，无法恢复")
                    conn.execute(
                        "UPDATE gd_jobs SET paused = 0, control = '', state = 'queued', updated_at = ? WHERE id = ?",
                        (t, int(job_id)),
                    )
                elif action == "cancel":
                    if state == "cancelled":
                        return {"ok": True, "job_id": int(job_id), "state": "cancelled"}
                    if state == "done":
                        raise ValueError("任务已完成，无法取消")
                    conn.execute(
                        "UPDATE gd_jobs SET paused = 0, control = 'cancel', state = 'cancelled', finished_at = ?, "
                        "updated_at = ? WHERE id = ?",
                        (t, t, int(job_id)),
                    )
                    conn.execute(
                        "UPDATE gd_job_files SET state = 'cancelled', assigned_drive_id = NULL, wait_reason = '', "
                        "next_try_at = 0, updated_at = ? "
                        "WHERE job_id = ? AND state IN ('pending','assigned','uploading')",
                        (t, int(job_id)),
                    )
                    return {"ok": True, "job_id": int(job_id), "state": "cancelled"}
                else:
                    raise ValueError("不支持的任务操作")
            scheduler.tick(conn, t)
            row = conn.execute("SELECT state FROM gd_jobs WHERE id = ?", (int(job_id),)).fetchone()
            return {"ok": True, "job_id": int(job_id), "state": str(row["state"] or "") if row else ""}
        finally:
            conn.close()

    def pause_job(self, job_id: int, now: Optional[int] = None) -> dict[str, Any]:
        return self._job_action(job_id, "pause", now)

    def resume_job(self, job_id: int, now: Optional[int] = None) -> dict[str, Any]:
        return self._job_action(job_id, "resume", now)

    def cancel_job(self, job_id: int, now: Optional[int] = None) -> dict[str, Any]:
        return self._job_action(job_id, "cancel", now)

    # ------------------------------------------------------------ 手动校准与配置
    def seed_usage(self, body: Mapping[str, Any], now: Optional[int] = None) -> dict[str, Any]:
        t = int(now if now is not None else time.time())
        drive_id = _as_int(body.get("drive_id"), "drive_id", minimum=1)
        if body.get("gib") not in (None, ""):
            try:
                bytes_val = int(round(float(body["gib"]) * GIB))
            except (TypeError, ValueError) as exc:
                raise ValueError("gib 必须为数字") from exc
        else:
            bytes_val = _as_int(body.get("bytes"), "bytes", minimum=-(1024 ** 5))
        if bytes_val == 0:
            raise ValueError("校准字节数不能为 0")
        try:
            hours_ago = float(body.get("hours_ago") if body.get("hours_ago") not in (None, "") else 0.0)
        except (TypeError, ValueError) as exc:
            raise ValueError("hours_ago 必须为数字") from exc
        if hours_ago < 0 or hours_ago >= 24:
            raise ValueError("hours_ago 必须在 0 ~ 24 之间")
        note = _clip(body.get("note"), 200)
        conn = connect(self._db_path(), readonly=False)
        try:
            drow = conn.execute(
                "SELECT id FROM cloud_drives WHERE id = ? AND kind = 'gdrive'", (drive_id,)
            ).fetchone()
            if drow is None:
                raise ValueError(f"GD 账号不存在: {drive_id}")
            event_id = ledger.add_manual_adjust(
                conn, drive_id=drive_id, bytes_added=bytes_val, hours_ago=hours_ago, note=note, now=t
            )
            return {
                "ok": True,
                "event_id": event_id,
                "drive_id": drive_id,
                "bytes": bytes_val,
                "hours_ago": hours_ago,
                "note": note,
            }
        finally:
            conn.close()

    def set_config(self, body: Mapping[str, Any]) -> dict[str, Any]:
        if body.get("daily_cap_gib") not in (None, ""):
            try:
                cap = int(round(float(body["daily_cap_gib"]) * GIB))
            except (TypeError, ValueError) as exc:
                raise ValueError("daily_cap_gib 必须为数字") from exc
        elif body.get("daily_cap_bytes") not in (None, ""):
            cap = _as_int(body.get("daily_cap_bytes"), "daily_cap_bytes", minimum=1)
        else:
            raise ValueError("缺少 daily_cap_gib 或 daily_cap_bytes")
        if cap < 1 * GIB or cap > MAX_DAILY_CAP_BYTES:
            raise ValueError(f"每日上限必须在 1 GiB ~ {MAX_DAILY_CAP_BYTES // GIB} GiB 之间")
        conn = connect(self._db_path(), readonly=False)
        try:
            scheduler.set_default_cap(conn, cap)
            return {"ok": True, "daily_cap_bytes": cap}
        finally:
            conn.close()

    # ------------------------------------------------------------ Agent 令牌
    def generate_agent_token(self) -> str:
        token = secrets.token_urlsafe(32)
        conn = connect(self._db_path(), readonly=False)
        try:
            old_row = conn.execute(
                "SELECT value FROM gd_pool_meta WHERE key = ?", (AGENT_TOKEN_META_KEY,)
            ).fetchone()
            old_sid = str(old_row["value"] or "") if old_row is not None else ""
            sid = self._vault.seal_server(conn, token, aad=AGENT_TOKEN_AAD)
            with transaction(conn):
                conn.execute(
                    "INSERT INTO gd_pool_meta(key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (AGENT_TOKEN_META_KEY, sid),
                )
            if old_sid and old_sid != sid:
                try:
                    self._vault.shred(conn, old_sid)
                except Exception:
                    pass
            return token
        finally:
            conn.close()

    def verify_agent_token(self, token: str) -> bool:
        tok = str(token or "").strip()
        if not tok:
            return False
        path = self._db_path()
        if not path.is_file():
            return False
        conn = None
        try:
            conn = connect(path, readonly=True)
            row = conn.execute(
                "SELECT value FROM gd_pool_meta WHERE key = ?", (AGENT_TOKEN_META_KEY,)
            ).fetchone()
            sid = str(row["value"] or "").strip() if row is not None else ""
            if not sid:
                return False
            expected = self._vault.unseal_server(conn, sid, expected_aad=AGENT_TOKEN_AAD)
            return bool(expected) and hmac.compare_digest(expected, tok)
        except Exception:
            return False
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    # ------------------------------------------------------------ Worker 协议
    def agent_heartbeat(self, body: Mapping[str, Any], now: Optional[int] = None) -> dict[str, Any]:
        t = int(now if now is not None else time.time())
        worker_id = self._worker_id(body.get("worker_id"))
        hostname = _clip(body.get("hostname"), 120)
        version = _clip(body.get("version"), 40)
        accounts = body.get("accounts")
        if accounts is None:
            accounts = []
        if not isinstance(accounts, list):
            raise ValueError("accounts 必须为数组")
        if len(accounts) > 100:
            raise ValueError("accounts 数量过多")
        stop_files: set[int] = set()
        conn = connect(self._db_path(), readonly=False)
        try:
            with transaction(conn):
                conn.execute(
                    "INSERT INTO gd_workers(worker_id, hostname, version, last_seen, created_at) VALUES (?, ?, ?, ?, ?) "
                    "ON CONFLICT(worker_id) DO UPDATE SET hostname = excluded.hostname, "
                    "version = excluded.version, last_seen = excluded.last_seen",
                    (worker_id, hostname, version, t, t),
                )
                conn.execute("DELETE FROM gd_worker_accounts WHERE worker_id = ?", (worker_id,))
                for item in accounts:
                    if not isinstance(item, Mapping):
                        continue
                    did = _as_int(item.get("drive_id", 0), "drive_id", minimum=0)
                    if did <= 0:
                        continue
                    cfid_raw = item.get("current_file_id")
                    try:
                        cfid = int(cfid_raw) if cfid_raw not in (None, "") else 0
                    except (TypeError, ValueError):
                        cfid = 0
                    cfid = cfid if cfid > 0 else 0
                    bdone = max(0, int(item.get("bytes_done") or 0))
                    size = max(0, int(item.get("size") or 0))
                    try:
                        speed = max(0.0, float(item.get("speed") or 0.0))
                    except (TypeError, ValueError):
                        speed = 0.0
                    conn.execute(
                        "INSERT INTO gd_worker_accounts(worker_id, drive_id, state, current_file_id, current_path, "
                        "bytes_done, size, speed, files_done, files_total, error, updated_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            worker_id,
                            did,
                            _clip(item.get("state") or "idle", 32),
                            cfid or None,
                            _clip(item.get("current_path"), 500),
                            bdone,
                            size,
                            round(speed, 2),
                            max(0, int(item.get("files_done") or 0)),
                            max(0, int(item.get("files_total") or 0)),
                            _clip(item.get("error"), 300),
                            t,
                        ),
                    )
                    if cfid:
                        res = ledger.apply_progress_in_tx(
                            conn, file_id=cfid, drive_id=did, reported_bytes=bdone, now=t
                        )
                        if res is None or not res.get("accepted") or res.get("stop"):
                            stop_files.add(cfid)
            return {"ok": True, "now": t, "stop_files": sorted(stop_files)}
        finally:
            conn.close()

    def agent_claim(self, body: Mapping[str, Any], now: Optional[int] = None) -> dict[str, Any]:
        t = int(now if now is not None else time.time())
        self._worker_id(body.get("worker_id"))
        drive_id = _as_int(body.get("drive_id"), "drive_id", minimum=1)
        conn = connect(self._db_path(), readonly=False)
        try:
            scheduler.tick(conn, t)
            row = conn.execute(
                "SELECT jf.id, jf.job_id, jf.rel_path, jf.size, jf.bytes_done, jf.attempts, jf.state "
                "FROM gd_job_files jf JOIN gd_jobs j ON j.id = jf.job_id "
                "WHERE jf.assigned_drive_id = ? AND jf.state IN ('assigned','uploading') "
                "AND j.paused = 0 AND j.control != 'cancel' AND j.state NOT IN ('paused','cancelled','done','error') "
                "ORDER BY jf.id ASC LIMIT 1",
                (drive_id,),
            ).fetchone()
            if row is None:
                return {"ok": True, "item": None, "now": t}
            conn.execute(
                "UPDATE gd_job_files SET state = 'uploading', updated_at = ? WHERE id = ?",
                (t, int(row["id"])),
            )
            job = conn.execute("SELECT * FROM gd_jobs WHERE id = ?", (int(row["job_id"]),)).fetchone()
            if job is None:
                return {"ok": True, "item": None, "now": t}
            src_drive_id = int(job["source_drive_id"] or 0)
            src_name = ""
            src_email = ""
            if src_drive_id:
                drow = conn.execute(
                    "SELECT name, account_email FROM cloud_drives WHERE id = ?", (src_drive_id,)
                ).fetchone()
                if drow is not None:
                    src_name = str(drow["name"] or "")
                    src_email = str(drow["account_email"] or "")
            item = {
                "file_id": int(row["id"]),
                "job_id": int(row["job_id"]),
                "job_name": str(job["name"] or ""),
                "rel_path": str(row["rel_path"] or ""),
                "size": int(row["size"] or 0),
                "bytes_done": int(row["bytes_done"] or 0),
                "attempts": int(row["attempts"] or 0),
                "target_drive_id": int(drive_id),
                "source": {
                    "kind": str(job["source_kind"] or "local"),
                    "drive_id": src_drive_id,
                    "drive_name": src_name,
                    "email": src_email,
                    "folder_id": str(job["source_folder_id"] or ""),
                    "folder_path": str(job["source_folder_path"] or ""),
                    "local_path": str(job["source_local_path"] or ""),
                    "rel_path": str(row["rel_path"] or ""),
                },
                "target": {
                    "drive_id": int(drive_id),
                    "shared_drive_id": str(job["target_shared_drive_id"] or ""),
                    "folder_id": str(job["target_folder_id"] or ""),
                    "folder_path": str(job["target_folder_path"] or ""),
                    "rel_path": str(row["rel_path"] or ""),
                },
            }
            return {"ok": True, "item": item, "now": t}
        finally:
            conn.close()

    def agent_progress(self, body: Mapping[str, Any], now: Optional[int] = None) -> dict[str, Any]:
        t = int(now if now is not None else time.time())
        self._worker_id(body.get("worker_id"))
        drive_id = _as_int(body.get("drive_id"), "drive_id", minimum=1)
        file_id = _as_int(body.get("file_id"), "file_id", minimum=1)
        reported = _as_int(body.get("bytes_done", 0), "bytes_done", minimum=0)
        conn = connect(self._db_path(), readonly=False)
        try:
            with transaction(conn):
                res = ledger.apply_progress_in_tx(
                    conn, file_id=file_id, drive_id=drive_id, reported_bytes=reported, now=t
                )
                if res is None:
                    raise ValueError("文件不存在")
            return {
                "ok": True,
                "accepted": bool(res["accepted"]),
                "bytes_done": int(res["bytes_done"]),
                "delta": int(res["delta"]),
                "stop": bool(res["stop"]),
                "now": t,
            }
        finally:
            conn.close()

    def agent_file(self, body: Mapping[str, Any], now: Optional[int] = None) -> dict[str, Any]:
        t = int(now if now is not None else time.time())
        worker_id = self._worker_id(body.get("worker_id"))
        drive_id = _as_int(body.get("drive_id"), "drive_id", minimum=1)
        file_id = _as_int(body.get("file_id"), "file_id", minimum=1)
        status = str(body.get("status") or "").strip().lower()
        if status not in ("done", "error"):
            raise ValueError("status 仅支持 done 或 error")
        conn = connect(self._db_path(), readonly=False)
        try:
            if status == "done":
                with transaction(conn):
                    row = conn.execute(
                        "SELECT size, bytes_done FROM gd_job_files WHERE id = ?", (file_id,)
                    ).fetchone()
                    if row is None:
                        raise ValueError("文件不存在")
                    size = max(0, int(row["size"] or 0))
                    reported_raw = body.get("bytes_done")
                    try:
                        reported = int(reported_raw) if reported_raw not in (None, "") else 0
                    except (TypeError, ValueError):
                        reported = 0
                    # rclone copy/copyto 退出码 0 即确认整文件已落盘，按文件大小记满高水位。
                    final_bytes = size if size > 0 else max(0, reported, int(row["bytes_done"] or 0))
                    res = ledger.apply_completion_in_tx(
                        conn, file_id=file_id, drive_id=drive_id, reported_bytes=final_bytes, now=t
                    )
                if res is None:
                    raise ValueError("文件不存在")
                scheduler.tick(conn, t)
                return {
                    "ok": True,
                    "status": "done",
                    "accepted": bool(res.get("accepted")),
                    "bytes_done": int(res.get("bytes_done", 0)),
                    "delta": int(res.get("delta", 0)),
                    "now": t,
                }
            error_kind = _clip(body.get("error_kind"), 20).lower()
            res = scheduler.handle_file_error(
                conn,
                worker_id=worker_id,
                drive_id=drive_id,
                file_id=file_id,
                error=str(body.get("error") or ""),
                error_kind=error_kind,
                now=t,
            )
            scheduler.tick(conn, t)
            return {"ok": True, "status": "error", **res, "now": t}
        finally:
            conn.close()


__all__ = ["GdPoolService", "normalize_rel_path"]
