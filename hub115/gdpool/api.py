# -*- coding: utf-8 -*-
"""
GD 号池 HTTP 接口薄层：
  - 面板接口（沿用登录 Cookie + X-Hub115）：/api/gdpool/status、/api/gdpool/jobs*、/api/gdpool/seed、
    /api/gdpool/config、/api/gdpool/agent-token、/api/gdpool/list-source；
  - Agent 接口（专用 Bearer 令牌）：/api/gdpool/agent/heartbeat|claim|progress|file；
  - 仅做路由与参数整理，业务逻辑全部在 GdPoolService / scheduler / ledger。
"""

from __future__ import annotations

import urllib.parse
from collections.abc import Mapping
from typing import Any

from .service import normalize_rel_path


def is_agent_path(path: str) -> bool:
    return str(path or "").startswith("/api/gdpool/agent/")


def authorize_agent(handler: Any, app: Any) -> bool:
    auth = str(handler.headers.get("Authorization") or "").strip()
    if not auth.lower().startswith("bearer "):
        return False
    token = auth[7:].strip()
    if not token:
        return False
    return bool(app.gdpool.verify_agent_token(token))


def handle_agent_post(handler: Any, app: Any, path: str, body: Mapping[str, Any]) -> None:
    if not isinstance(body, Mapping):
        raise ValueError("请求体必须为 JSON 对象")
    if path == "/api/gdpool/agent/heartbeat":
        res = app.gdpool.agent_heartbeat(body)
    elif path == "/api/gdpool/agent/claim":
        res = app.gdpool.agent_claim(body)
    elif path == "/api/gdpool/agent/progress":
        res = app.gdpool.agent_progress(body)
    elif path == "/api/gdpool/agent/file":
        res = app.gdpool.agent_file(body)
    else:
        handler._err(404, "unknown gdpool agent api")
        return
    handler._json(200, res)


def handle_panel_get(handler: Any, app: Any, path: str, qs: Mapping[str, Any]) -> bool:
    if path == "/api/gdpool/status":
        handler._json(200, app.gdpool.status_view())
        return True
    return False


def handle_panel_post(handler: Any, app: Any, path: str, body: Mapping[str, Any]) -> bool:
    if not isinstance(body, Mapping):
        raise ValueError("请求体必须为 JSON 对象")
    if path == "/api/gdpool/jobs":
        handler._json(200, app.gdpool.create_job(body))
        return True
    if path.startswith("/api/gdpool/jobs/"):
        parts = [p for p in path[len("/api/gdpool/jobs/") :].split("/") if p]
        if len(parts) == 2 and parts[0].isdigit():
            jid = int(parts[0])
            action = parts[1]
            if action == "pause":
                handler._json(200, app.gdpool.pause_job(jid))
                return True
            if action == "resume":
                handler._json(200, app.gdpool.resume_job(jid))
                return True
            if action == "cancel":
                handler._json(200, app.gdpool.cancel_job(jid))
                return True
        handler._err(404, "unknown gdpool job api")
        return True
    if path == "/api/gdpool/seed":
        handler._json(200, app.gdpool.seed_usage(body))
        return True
    if path == "/api/gdpool/config":
        handler._json(200, app.gdpool.set_config(body))
        return True
    if path == "/api/gdpool/agent-token":
        token = app.gdpool.generate_agent_token()
        handler._json(200, {"ok": True, "token": token, "shown_once": True})
        return True
    if path == "/api/gdpool/list-source":
        handler._json(200, list_source_files(app, body))
        return True
    return False


def list_source_files(app: Any, body: Mapping[str, Any]) -> dict[str, Any]:
    """通过既有 GDrive 服务递归列出一个源目录中的相对文件路径与大小（面板建任务用）。"""
    src = body.get("source") if isinstance(body.get("source"), Mapping) else body
    drive_id = int(src.get("drive_id") or 0)
    if drive_id <= 0:
        raise ValueError("缺少源 GD 账号 drive_id")
    folder_id = str(src.get("folder_id") or "root").strip()
    if not folder_id:
        raise ValueError("缺少源目录 folder_id")
    sdid = str(src.get("shared_drive_id") or "").strip()
    ck = str(src.get("corpus_kind") or "").strip().lower()
    if not ck:
        if sdid:
            ck = "shared_drive"
        elif folder_id not in ("root", "__shared_with_me__", "__starred__"):
            ck = "folder"
        else:
            ck = "my_drive"
    try:
        max_files = int(body.get("max_files") or 5000)
    except (TypeError, ValueError):
        max_files = 5000
    max_files = max(1, min(20000, max_files))

    files: list[dict[str, Any]] = []
    queue: list[tuple[str, str]] = [(folder_id, "")]
    visited: set[str] = set()
    dirs_seen = 0
    truncated = False
    while queue:
        cur_fid, prefix = queue.pop(0)
        if cur_fid in visited:
            continue
        visited.add(cur_fid)
        dirs_seen += 1
        if dirs_seen > 2000:
            truncated = True
            break
        page_token = ""
        pages = 0
        while True:
            res = app.gdrive.list_dir(
                drive_id,
                folder_id=cur_fid,
                corpus_kind=ck,
                shared_drive_id=sdid,
                page_token=page_token,
                limit=200,
                refresh=False,
            )
            # 自动识别后的 corpus/shared_drive 供子目录继续使用
            ck_eff = str(res.get("corpus_kind") or ck)
            sdid_eff = str(res.get("shared_drive_id") or sdid)
            if ck_eff in ("shared_drive",):
                ck = "shared_drive"
            if sdid_eff:
                sdid = sdid_eff
            items = res.get("items") or []
            for it in items:
                if not isinstance(it, Mapping):
                    continue
                nm = str(it.get("name") or "").strip()
                if not nm:
                    continue
                rel = f"{prefix}/{nm}" if prefix else nm
                if bool(it.get("is_dir")):
                    queue.append((str(it.get("id") or ""), rel))
                    continue
                if bool(it.get("is_shortcut")) or bool(it.get("is_native_doc")):
                    continue
                try:
                    size = max(0, int(it.get("size") or 0))
                except (TypeError, ValueError):
                    size = 0
                files.append({"path": rel, "size": size})
                if len(files) >= max_files:
                    truncated = True
                    break
            if truncated:
                break
            page_token = str(res.get("next_page_token") or "").strip()
            pages += 1
            if not page_token or pages > 500:
                break
        if truncated:
            break
    files.sort(key=lambda x: x["path"])
    return {
        "ok": True,
        "drive_id": drive_id,
        "folder_id": folder_id,
        "files": files,
        "total": len(files),
        "truncated": truncated,
    }


__all__ = [
    "authorize_agent",
    "handle_agent_post",
    "handle_panel_get",
    "handle_panel_post",
    "is_agent_path",
    "list_source_files",
]
