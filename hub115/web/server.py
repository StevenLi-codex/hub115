# -*- coding: utf-8 -*-
"""
hub115 Web 管理面板（100% 纯标准库 ThreadingHTTPServer + 原生 HTML/CSS/JS 单页应用，零前端构建、零 CDN）。

页面分区：
  Phase 1  控制台总览 / 映射管理 / 任务与实时日志 / 系统日志 / 系统设置（含定时计划）
  Phase 2  播放网关监控（活跃时间线、客户端分布、最近 302 事件）+ 小号负载均衡池（预留只读视图）

安全：
  - 单管理员密码登录（PBKDF2 + HMAC 签名会话 Cookie，HttpOnly + SameSite=Strict）；
  - 所有写操作需携带自定义请求头 X-Hub115（阻断跨站表单伪造）；
  - 对外输出屏蔽 Emby API Key；绝不读取或输出 115 Cookie / Token 内容。
"""

from __future__ import annotations

import base64
import functools
import gzip
import hmac
import html
import http.server
import ipaddress
import json
import mimetypes
import os
import re
import secrets
import signal
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from logging import Logger
from pathlib import Path
from typing import Any, Optional

from api115 import (
    NativeCookieClient,
    P115Gate,
    default_auth_cookie_path,
    default_cookie_path,
    default_open_token_path,
    load_or_mint_open_client,
    parse_cookie_meta,
    read_open_token_file,
    write_cookie_atomic,
)
from api115.auth import login_unconfirmed
from api115.client import P115ApiClient
from api115.errors import COOKIE_UNCONFIRMED
from api115.life import BEHAVIOR_TYPE_TO_NAME

from .. import __version__
from ..backup import (
    BackupFileFilter,
    BackupRuleError,
    BackupScheduler,
    LocalBrowseError,
    LocalBrowseService,
    abort_job_upload_sessions,
    backup_rule_create,
    backup_rule_delete,
    backup_rule_get,
    backup_rule_has_active_job,
    backup_rule_list,
    backup_rule_mark_triggered,
    backup_rule_toggle,
    backup_rule_update,
    compute_next_run,
    count_open_upload_sessions,
    extract_rule_endpoints,
    gc_orphan_upload_sessions,
    normalize_endpoint,
)
from ..clouds import CloudRegistry, CloudRegistryError, ProxyError, ProxySpec, mask_client_id, parse_rclone_conf
from ..clouds.gdrive import GDriveApiError, GDriveAuthError, GDriveBrowseService, GDriveServiceError, extract_gd_folder_id
from ..clouds.p115 import P115ExtraAccountRegistry, P115ExtraBrowseService, P115ExtraError
from ..core.config import HARD_MAX_DAILY_UPLOAD_BYTES, MAPPING_GROUPS, ConfigError, HubConfig, load_config
from ..core.config import telegram_view, webhook_problem
from ..core.cronexpr import CronError, parse_cron
from ..core.db import connect, fs_ops_has_pending, get_status_summary, get_subtree_stats, life_set_state, transaction, utc_now_iso
from ..core.locks import AccountLockBusyError, LifeSingletonBusyError, WriteLockBusyError
from ..drive import DirCachePolicyStore, DriveApplier, DriveError, DriveService
from ..drive.embydelete import EmbyDeleteService, parse_payload
from ..drive.scope import load_mapping_scopes
from ..media import MediaProbeError, MediaProbeService
from ..gdpool import GdPoolService
from ..gdpool import api as gdpool_api
from ..playback.accounts import AccountManager, mask_uid
from ..storages import StorageBrowseService, StorageError, StorageMountRegistry
from ..storages.base import MOUNT_KINDS, join_rel_path
from ..storages.p115_upload import P115UploadManager
from ..proxy.emby import EmbyBridge
from ..rapid import (
    ACTIVE_JOB_STATES,
    QuotaLedger,
    RapidRunner,
    rapid_job_active_transfers,
    rapid_job_create,
    rapid_job_delete,
    rapid_job_enrich_upload_breakdown,
    rapid_job_export_csv,
    rapid_job_get,
    rapid_job_items_page,
    rapid_job_list,
    rapid_job_retry_items,
    rapid_job_set_control,
    read_transfer_live,
    resolve_master_uid,
    tasks_center_counts,
    tasks_items_page,
)
from ..sync.life import LifeEngine, get_life_status_snapshot
from ..sync.remote import tree_cache_mtime
from ..tidy import TidyError, TidyRunner, tidy_jobs_overview
from ..tidy import endpoints as tidy_ep
from ..tidy import reidentify as tidy_reid
from ..tidy.metadb import invalidate_metadb_status_cache
from ..tidy.net import proxy_safe_info
from ..vault import RecyclePinError, RecyclePinStore, Vault
from .auth import COOKIE_NAME, AuthStore
from .config_store import ConfigStore
from .health import components as health_components
from .ipgeo import IpGeoResolver
from .life_runner import LifeRunner
from .meta_upload_runner import MetaUploadRunner
from .logs import clear_logs, read_system_logs
from .links_api import LinksApi
from .recycle_api import handle_pin_get, handle_pin_post, handle_recycle_get, handle_recycle_post
from .scheduler import Scheduler, schedule_next_runs
from .sysmon import SysMonitor
from .tasks import TaskBusyError, TaskManager, TaskRecord, TaskSpec
from .telegram import TelegramNotifier
from .tgbot import TelegramBot
from .webhook import WebhookNotifier, send_test as send_webhook_test

_LIFE_TYPE_ZH: dict[int, str] = {
    1: "上传图片",
    2: "上传/秒传",
    5: "移动图片",
    6: "移动",
    11: "媒体上传",
    14: "接收/转存",
    17: "新建目录",
    18: "复制目录",
    20: "目录改名",
    22: "删除",
    23: "复制文件",
    24: "文件改名",
}

_LIFE_ACTION_ZH: dict[str, str] = {
    "upsert_video": "新增/更新 STRM",
    "upsert_subtitle": "匹配外挂字幕",
    "delete_file": "删除 STRM",
    "delete_dir": "删除目录",
    "delete_filtered": "改名后过滤移除",
    "new_dir": "新建目录",
    "rename_dir": "目录改名",
    "move_dir": "目录移动",
    "cross_move_dir": "跨库移植目录",
    "dir_moved_out": "移出监控目录",
    "file_moved_out": "移出监控目录",
    "dir_excluded": "进入过滤规则",
    "dir_unexcluded_pull": "恢复受控·补拉子树",
    "dir_receive_files_pull": "接收目录·补拉子树",
    "dir_copy_folder_pull": "复制目录·补拉子树",
    "dir_move_in_pull": "外部移入·补拉子树",
    "dir_restored_in_batch": "批内移回还原",
    "root_renamed": "根目录改名告警",
    "root_deleted": "根目录删除熔断",
    "unknown_type_relist": "未知事件·重列目录",
    "ambiguous_relist": "重列目录确认",
}

STATIC_DIR = Path(__file__).resolve().parent / "static"
REPO_ROOT = Path(__file__).resolve().parent.parent.parent

GROUP_LABELS = {"daily": "日常热区", "movies": "电影库", "series": "剧集库", "others": "其他"}


_AVATAR_PALETTE: tuple[tuple[str, str], ...] = (
    ("#3b82f6", "#6366f1"),
    ("#8b5cf6", "#ec4899"),
    ("#06b6d4", "#2563eb"),
    ("#10b981", "#059669"),
    ("#f59e0b", "#ef4444"),
    ("#14b8a6", "#0284c7"),
)


def _ip_region_hint(ip_str: str) -> str:
    s = str(ip_str or "").strip()
    if not s:
        return "未知位置"
    try:
        ip = ipaddress.ip_address(s)
        if ip.is_loopback:
            return "本机"
        if ip.is_private or ip.is_link_local:
            return "局域网"
        return "公网"
    except ValueError:
        return "未知位置"


def _fallback_avatar_svg(name: str, uid: str) -> bytes:
    ch = (str(name or "").strip()[:1] or "U").upper()
    idx = sum(ord(c) for c in (uid or name or "u")) % len(_AVATAR_PALETTE)
    c1, c2 = _AVATAR_PALETTE[idx]
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
        f'<defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1">'
        f'<stop offset="0%" stop-color="{c1}"/><stop offset="100%" stop-color="{c2}"/></linearGradient></defs>'
        f'<rect width="64" height="64" rx="32" fill="url(#g)"/>'
        f'<text x="32" y="34" text-anchor="middle" dominant-baseline="central" '
        f'fill="#fff" font-family="system-ui,-apple-system,sans-serif" font-size="26" font-weight="700">'
        f'{html.escape(ch)}</text></svg>'
    )
    return svg.encode("utf-8")


_LIB_TYPE_LABELS: dict[str, str] = {
    "movies": "影片",
    "tvshows": "电视节目",
    "music": "音乐",
    "homevideos": "家庭视频",
    "musicvideos": "音乐视频",
    "books": "电子书",
    "boxsets": "合集",
    "playlists": "播放列表",
    "mixed": "混合内容",
    "": "混合内容",
}


def _norm_dir_path(p: str) -> str:
    s = str(p or "").strip().replace("\\", "/")
    while len(s) > 1 and s.endswith("/"):
        s = s[:-1]
    return s


def _dir_rel(parent: str, child: str) -> Optional[str]:
    """child 是 parent 本身或其子目录时返回相对部分（本身为空串），否则 None；按目录边界比较。"""
    if child == parent:
        return ""
    prefix = parent.rstrip("/") + "/"
    return child[len(prefix):] if child.startswith(prefix) else None


def _fallback_library_svg(name: str, ctype: str = "") -> bytes:
    title = str(name or "媒体库").strip()[:16]
    sub = _LIB_TYPE_LABELS.get(str(ctype or "").lower(), "媒体库")
    idx = sum(ord(c) for c in (title or "L")) % len(_AVATAR_PALETTE)
    c1, c2 = _AVATAR_PALETTE[idx]
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 640 360">'
        f'<defs><linearGradient id="bg" x1="0" y1="0" x2="1" y2="1">'
        f'<stop offset="0%" stop-color="#0f172a"/><stop offset="55%" stop-color="#172033"/>'
        f'<stop offset="100%" stop-color="{c1}" stop-opacity="0.45"/></linearGradient>'
        f'<radialGradient id="glow" cx="82%" cy="28%" r="58%">'
        f'<stop offset="0%" stop-color="{c2}" stop-opacity="0.45"/>'
        f'<stop offset="100%" stop-color="{c2}" stop-opacity="0"/></radialGradient></defs>'
        f'<rect width="640" height="360" fill="url(#bg)"/>'
        f'<rect width="640" height="360" fill="url(#glow)"/>'
        f'<rect x="44" y="108" width="38" height="4" rx="2" fill="{c1}"/>'
        f'<text x="44" y="164" fill="#f8fafc" font-family="system-ui,-apple-system,PingFang SC,Microsoft YaHei,sans-serif" '
        f'font-size="42" font-weight="700">{html.escape(title)}</text>'
        f'<text x="44" y="206" fill="#94a3b8" font-family="system-ui,-apple-system,PingFang SC,Microsoft YaHei,sans-serif" '
        f'font-size="20" font-weight="500">{html.escape(sub)}</text>'
        f'</svg>'
    )
    return svg.encode("utf-8")


def _json_default(o: Any) -> Any:
    if isinstance(o, Path):
        return str(o)
    if isinstance(o, (set, frozenset, tuple)):
        return list(o)
    return str(o)


class WebApp:
    def __init__(self, cfg: HubConfig, logger: Logger):
        self.cfg = cfg
        self.log = logger
        self._cfg_lock = threading.Lock()
        self.store = ConfigStore(cfg.config_path)
        self.auth = AuthStore(cfg.db_path.parent / "web_auth.json")
        # 确保 SQLite 升级到 schema v2
        conn0 = connect(cfg.db_path, readonly=False)
        conn0.close()
        self.vault = Vault(cfg.proxy.vault_key_path)
        self.recycle_pin = RecyclePinStore(
            cfg.db_path.parent / "recycle_pin.json",
            pepper_fn=lambda: self.vault.pepper,
        )
        self.accounts = AccountManager(cfg, self.vault, logger=self.log.info)
        self.emby = EmbyBridge(cfg, self.vault)
        self._summary_cache: tuple[float, Optional[dict[str, Any]]] = (0.0, None)
        self._summary_lock = threading.Lock()
        self.tasks = TaskManager(
            config_path=cfg.config_path,
            data_dir=cfg.db_path.parent,
            log_dir=cfg.log_dir,
            repo_root=REPO_ROOT,
            logger=self.log.info,
            on_finish=self._on_task_finish,
        )
        self.scheduler = Scheduler(lambda: self.cfg, self.tasks, logger=self.log.info)
        self.webhook = WebhookNotifier(lambda: self.cfg, self.tasks.history_path, logger)
        self.telegram = TelegramNotifier(lambda: self.cfg, self.tasks.history_path, logger)
        self.drive_applier = DriveApplier(
            lambda: self.cfg,
            REPO_ROOT,
            logger=self.log.info,
            on_applied=self._invalidate_summary,
        )
        self.dir_policies = DirCachePolicyStore(lambda: self.cfg)
        self.drive = DriveService(
            lambda: self.cfg,
            logger=self.log.info,
            on_local_op_queued=self.drive_applier.kick,
            policy_store=self.dir_policies,
        )
        self.links = LinksApi(self.drive, logger=self.log.info)
        self._p115_links: dict[int, LinksApi] = {}
        self.telegram_bot = TelegramBot(self, logger)
        self.tidy_runner = TidyRunner(
            lambda: self.cfg,
            REPO_ROOT,
            logger=self.log.info,
            on_cloud_changed=self._on_tidy_cloud_changed,
            on_config_reloaded=self.reload_cfg,
            on_fs_ops=self.drive_applier.kick,
        )
        # 缓存根治：整理/合并正在写云盘时，DriveService 暂停新建树与后台对账（保持 warming 状态，结束后自动继续）
        self.drive.set_external_busy_fn(self.tidy_runner.is_cloud_writing)
        def _is_life_busy() -> bool:
            if self.tidy_runner.is_cloud_writing():
                return True
            conn_chk = None
            try:
                if self.cfg.db_path.is_file():
                    conn_chk = connect(self.cfg.db_path, readonly=True)
                    if fs_ops_has_pending(conn_chk, raise_on_error=True):
                        return True
            except Exception as exc:
                self.log.warning("[hub115-web] _is_life_busy 检查失败: %s: %s", type(exc).__name__, exc)
            finally:
                if conn_chk is not None:
                    try:
                        conn_chk.close()
                    except Exception as exc_c:
                        self.log.warning("[hub115-web] _is_life_busy 关闭连接失败: %s: %s", type(exc_c).__name__, exc_c)
            return False

        self.emby_delete = EmbyDeleteService(lambda: self.cfg, self.drive, _is_life_busy, logger)
        self.life_runner = LifeRunner(
            lambda: self.cfg,
            self.tasks,
            REPO_ROOT,
            logger=self.log.info,
            on_applied=self._invalidate_summary,
            extra_busy_fn=_is_life_busy,
        )
        self.meta_upload = MetaUploadRunner(
            lambda: self.cfg,
            REPO_ROOT,
            busy_fn=lambda: self.tasks.busy or _is_life_busy(),
            logger=self.log.info,
        )
        self.clouds = CloudRegistry(lambda: self.cfg, self.vault)
        self.gdrive = GDriveBrowseService(self.clouds, logger=self.log.info, policy_store=self.dir_policies)
        self.gdpool = GdPoolService(lambda: self.cfg, self.vault, logger=self.log.info)
        self.p115_extra_reg = P115ExtraAccountRegistry(lambda: self.cfg, self.vault)
        self.p115_extra = P115ExtraBrowseService(self.p115_extra_reg, logger=self.log.info)
        self._p115_drives_lock = threading.Lock()
        self._p115_drives: dict[int, DriveService] = {}
        self.local_fs = LocalBrowseService(lambda: self.cfg)
        self.mounts = StorageMountRegistry(lambda: self.cfg, self.vault)
        self.storage = StorageBrowseService(
            self.mounts,
            self.local_fs,
            logger=self.log.info,
            known_hosts_dir=str(cfg.db_path.parent / "ssh_known_hosts"),
        )
        self._media_log_lock = threading.Lock()
        self.media = MediaProbeService(
            lambda: self.cfg,
            self.drive,
            self.gdrive,
            storage_service=self.storage,
            p115_extra_service=self.p115_extra,
            logger=self._log_media,
        )
        self.rapid_runner = RapidRunner(
            lambda: self.cfg,
            REPO_ROOT,
            logger=self.log.info,
            on_fs_ops=self.drive_applier.kick,
            on_target_changed=self._on_rapid_target_changed,
        )
        self.backup_scheduler = BackupScheduler(
            lambda: self.cfg,
            functools.partial(self.backup_run_rule, scheduled=True),
            logger=self.log.info,
        )
        self.p115_uploads = P115UploadManager(lambda: self.cfg, self.drive, logger=self.log.info)
        self.sysmon = SysMonitor(cfg.db_path.parent)
        self.ipgeo = IpGeoResolver(cfg.db_path.parent / "ip_geo_cache.json")
        self.started_at = time.time()
        self._prewarm_ipgeo_async()

    def _prewarm_ipgeo_async(self) -> None:
        """后台静默预热近期播放记录中的公网 IP 归属地，让首次打开用户管理页面即毫秒命中具体地名。"""
        def _run() -> None:
            if not self.cfg.db_path.is_file():
                return
            try:
                conn = connect(self.cfg.db_path, readonly=True)
                try:
                    rows = conn.execute(
                        "SELECT DISTINCT ip FROM play_events WHERE ip != '' ORDER BY id DESC LIMIT 120"
                    ).fetchall()
                finally:
                    conn.close()
                ips = [str(r[0]) for r in rows if r[0]]
                if ips:
                    self.ipgeo.prewarm_ips(ips)
            except Exception:
                pass

        threading.Thread(target=_run, name="hub115-ipgeo-warm", daemon=True).start()

    def _log_media(self, msg: str) -> None:
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        line = f"{ts} [INFO] {msg}\n"
        try:
            log_dir = self.cfg.log_dir
            log_dir.mkdir(parents=True, exist_ok=True)
            with self._media_log_lock:
                with open(log_dir / "media.log", "a", encoding="utf-8") as fp:
                    fp.write(line)
        except OSError:
            pass
        self.log.info("%s", msg)

    def _expand_oauth_ticket(self, body: dict[str, Any], *, consume: bool) -> dict[str, Any]:
        """若请求体携带服务端一次性 PKCE oauth_ticket，在服务端展开凭据（refresh_token 永不回传浏览器）。"""
        out = dict(body)
        auth = out.get("auth")
        if isinstance(auth, dict) and auth.get("oauth_ticket"):
            tid = str(auth.get("oauth_ticket") or "").strip()
            cred = self.gdrive.oauth_pkce.consume_ticket(tid) if consume else self.gdrive.oauth_pkce.peek_ticket(tid)
            if cred is None:
                raise CloudRegistryError("网页授权票据已过期，请重新点击「网页授权」", status=400)
            merged = dict(auth)
            merged.update(cred)
            out["auth"] = merged
        return out

    def rapid_preview(self, *, drive_id: int, ids: list[Any], dst_cid: str) -> dict[str, Any]:
        did = int(drive_id)
        rt = self.clouds.get_drive_runtime(did)
        clean_ids = [extract_gd_folder_id(str(x)) for x in (ids or []) if str(x or "").strip()]
        if not clean_ids:
            raise ValueError("请至少选择一个 Google Drive 文件或文件夹")
        if len(clean_ids) > 5000:
            raise ValueError("单次最多选择 5000 个源条目")

        dst_s = str(dst_cid or "0").strip() or "0"
        if not dst_s.isdigit():
            raise ValueError(f"非法的目标 115 目录 ID: {dst_s!r}")

        # 复用 DriveService 单页目录读取（limit=1）同时校验目标存在性、路径面包屑与 Emby 受控范围
        dst_page = self.drive.list_dir(dst_s, offset=0, limit=1, dirs_only=True)
        path_nodes = dst_page.get("path") or []
        dst_path = "/" + "/".join(str(n.get("name") or "") for n in path_nodes if n.get("name"))
        if dst_path == "/":
            dst_path = "/根目录"
        scope = dst_page.get("scope") or {}
        controlled = bool(scope.get("controlled"))
        tmaps = [str(scope["mapping"])] if (controlled and scope.get("mapping")) else []
        return {
            "ok": True,
            "drive_id": did,
            "drive_name": rt.name,
            "selected_count": len(clean_ids),
            "dst_cid": dst_s,
            "dst_path": dst_path,
            "dst_scope": scope,
            "need_lock": controlled,
            "target_mappings": tmaps,
            "defaults": {
                "concurrency": self.cfg.rapid.concurrency,
                "max_concurrency": self.cfg.rapid.max_concurrency,
                "conflict": self.cfg.rapid.default_conflict,
                "clean_empty_dirs": self.cfg.rapid.clean_empty_dirs,
            },
        }

    def rapid_create_job(self, body: dict[str, Any]) -> dict[str, Any]:
        did = int(body.get("drive_id") or 0)
        ids = body.get("ids") or []
        dst_cid = str(body.get("dst_cid") if body.get("dst_cid") is not None else "0").strip() or "0"
        prev = self.rapid_preview(drive_id=did, ids=ids, dst_cid=dst_cid)

        opts_in = body.get("options") if isinstance(body.get("options"), dict) else {}
        conflict = str(opts_in.get("conflict") or self.cfg.rapid.default_conflict or "replace").strip().lower()
        if conflict not in ("replace", "skip", "rename"):
            conflict = "replace"
        file_filter = str(opts_in.get("file_filter") or "all").strip().lower()
        if file_filter not in ("all", "media"):
            file_filter = "all"
        max_c = max(1, min(5, int(self.cfg.rapid.max_concurrency or 5)))
        try:
            conc = int(opts_in.get("concurrency") or self.cfg.rapid.concurrency or 4)
        except (TypeError, ValueError):
            conc = self.cfg.rapid.concurrency
        conc = max(1, min(max_c, conc))

        clean_ids: list[str] = []
        seen: set[str] = set()
        for raw_id in ids:
            gid = extract_gd_folder_id(str(raw_id))
            if gid not in seen:
                seen.add(gid)
                clean_ids.append(gid)

        dir_mode = str(opts_in.get("dir_mode") or "").strip().lower()
        if dir_mode not in ("contents", "keep_root", "flatten"):
            dir_mode = "keep_root" if bool(opts_in.get("preserve_structure", True)) else "flatten"
        sync_mode = str(opts_in.get("sync_mode") or "copy").strip().lower()
        if sync_mode not in ("copy", "sync"):
            sync_mode = "copy"
        if sync_mode == "sync" and str(prev["dst_cid"]) == "0":
            raise ValueError("安全保护：禁止对 115 网盘根目录执行「镜像同步」（会清理根目录多余文件），请先进入具体目标子目录")
        transfer_mode = str(opts_in.get("transfer_mode") or body.get("transfer_mode") or "rapid_only").strip().lower()
        if transfer_mode not in ("rapid_only", "rapid_then_upload"):
            transfer_mode = "rapid_only"
        rule_id_raw = body.get("rule_id")
        rule_id = int(rule_id_raw) if rule_id_raw not in (None, "", 0, "0") else None
        options = {
            "transfer_mode": transfer_mode,
            "sync_mode": sync_mode,
            "dir_mode": dir_mode,
            "preserve_structure": dir_mode != "flatten",
            "conflict": conflict,
            "file_filter": file_filter,
            "filters": dict(opts_in.get("filters") or {}) if isinstance(opts_in.get("filters"), dict) else {},
            "clean_empty_dirs": bool(opts_in.get("clean_empty_dirs", self.cfg.rapid.clean_empty_dirs)),
            "concurrency": conc,
        }
        if isinstance(opts_in.get("src_endpoint"), dict):
            options["src_endpoint"] = dict(opts_in["src_endpoint"])
        if isinstance(opts_in.get("dst_endpoint"), dict):
            options["dst_endpoint"] = dict(opts_in["dst_endpoint"])
        conn = connect(self.cfg.db_path, readonly=False)
        try:
            jid = rapid_job_create(
                conn,
                drive_id=did,
                drive_name=str(prev["drive_name"]),
                src_items=[{"id": gid} for gid in clean_ids],
                dst_cid=str(prev["dst_cid"]),
                dst_path=str(prev["dst_path"]),
                options=options,
                target_mappings=prev["target_mappings"],
                rule_id=rule_id,
            )
            job = rapid_job_get(conn, jid)
        finally:
            conn.close()
        self.rapid_runner.kick()
        return {"ok": True, "job_id": jid, "job": job}

    # ------------------------------------------------------------ 备份计划与 24h 实体上传配额

    def _master_uid(self) -> str:
        return resolve_master_uid(self.cfg)

    def backup_limits_view(self) -> dict[str, Any]:
        b = self.cfg.backup
        return {
            "daily_limit_bytes": int(b.daily_limit_bytes),
            "daily_limit_gb": round(b.daily_limit_bytes / 1_000_000_000, 2),
            "hard_max_bytes": HARD_MAX_DAILY_UPLOAD_BYTES,
            "hard_max_gb": HARD_MAX_DAILY_UPLOAD_BYTES // 1_000_000_000,
            "window_slack_min": int(b.window_slack_min),
            "max_files": int(b.max_files),
            "lanes_per_file": int(b.lanes_per_file),
            "max_threads": int(b.max_threads),
            "part_size_mb": int(b.part_size_mb),
            "buffer_budget_mb": int(b.buffer_budget_mb),
            "bwlimit_mbps": float(b.bwlimit_mbps),
        }

    def backup_save_limits(self, body: dict[str, Any]) -> dict[str, Any]:
        b = self.cfg.backup
        patch: dict[str, Any] = {}
        if "daily_limit_gb" in body and body["daily_limit_gb"] not in (None, ""):
            gb = float(body["daily_limit_gb"])
            if gb < 10.0:
                raise ValueError("24 小时非秒传上传上限不能低于 10 GB")
            if gb > (HARD_MAX_DAILY_UPLOAD_BYTES / 1_000_000_000):
                raise ValueError(
                    f"安全红线：24 小时非秒传上传上限不得超过 {HARD_MAX_DAILY_UPLOAD_BYTES // 1_000_000_000} GB"
                    "（115 超过 800 GB 会封禁上传功能 5 天）"
                )
            patch["daily_limit_bytes"] = int(round(gb * 1_000_000_000))
        elif "daily_limit_bytes" in body and body["daily_limit_bytes"] not in (None, ""):
            lim_b = int(body["daily_limit_bytes"])
            if lim_b < 10_000_000_000 or lim_b > HARD_MAX_DAILY_UPLOAD_BYTES:
                raise ValueError(
                    f"24 小时上传上限必须在 10 GB ~ {HARD_MAX_DAILY_UPLOAD_BYTES // 1_000_000_000} GB 之间"
                )
            patch["daily_limit_bytes"] = lim_b
        else:
            patch["daily_limit_bytes"] = int(b.daily_limit_bytes)

        max_files = int(body.get("max_files") if body.get("max_files") not in (None, "") else b.max_files)
        lanes = int(body.get("lanes_per_file") if body.get("lanes_per_file") not in (None, "") else b.lanes_per_file)
        max_threads = int(body.get("max_threads") if body.get("max_threads") not in (None, "") else b.max_threads)
        part_mb = int(body.get("part_size_mb") if body.get("part_size_mb") not in (None, "") else b.part_size_mb)
        buf_mb = int(body.get("buffer_budget_mb") if body.get("buffer_budget_mb") not in (None, "") else b.buffer_budget_mb)
        bw = float(body.get("bwlimit_mbps") if body.get("bwlimit_mbps") not in (None, "") else b.bwlimit_mbps)
        slack = int(body.get("window_slack_min") if body.get("window_slack_min") not in (None, "") else b.window_slack_min)

        if not (1 <= max_files <= 10):
            raise ValueError("同时实体上传文件数必须在 1 ~ 10 之间（推荐 5~10）")
        if not (1 <= lanes <= 2):
            raise ValueError("单文件分片上传通道必须在 1 ~ 2 之间")
        if not (1 <= max_threads <= 16):
            raise ValueError("115 OSS 上传连接上限必须在 1 ~ 16 之间")
        if not (8 <= part_mb <= 128):
            raise ValueError("OSS 分片大小必须在 8 ~ 128 MiB 之间（跨境高延迟推荐 32~64 MiB）")
        if not (64 <= buf_mb <= 2048):
            raise ValueError("内存缓冲池预算必须在 64 ~ 2048 MiB 之间")
        if bw < 0:
            raise ValueError("全局限速不能为负数（0 表示不限速）")
        if not (0 <= slack <= 180):
            raise ValueError("24h 窗口保守余量必须在 0 ~ 180 分钟之间")

        patch.update(
            {
                "max_files": max_files,
                "lanes_per_file": lanes,
                "max_threads": max_threads,
                "part_size_mb": part_mb,
                "buffer_budget_mb": buf_mb,
                "bwlimit_mbps": round(bw, 2),
                "window_slack_min": slack,
            }
        )
        cfg = self.store.save_settings({"backup": patch})
        self.reload_cfg(cfg)
        return {"ok": True, "limits": self.backup_limits_view(), "warnings": list(cfg.warnings)}

    def backup_quota_view(self) -> dict[str, Any]:
        uid = self._master_uid()
        ledger = QuotaLedger(
            daily_limit_bytes=self.cfg.backup.daily_limit_bytes,
            window_slack_min=self.cfg.backup.window_slack_min,
        )
        if not self.cfg.db_path.is_file():
            return {
                "ok": True,
                "uid": uid,
                "limit_bytes": ledger.limit_bytes,
                "hard_max_bytes": HARD_MAX_DAILY_UPLOAD_BYTES,
                "window_slack_min": self.cfg.backup.window_slack_min,
                "used_bytes": 0,
                "reserved_bytes": 0,
                "remaining_bytes": ledger.limit_bytes,
                "pct": 0.0,
                "used_pct": 0.0,
                "next_release_at": 0,
                "next_release_bytes": 0,
                "hourly_24": [],
                "recent_adjusts": [],
                "server_ts": int(time.time()),
                "limits": self.backup_limits_view(),
            }
        conn = connect(self.cfg.db_path, readonly=True)
        try:
            snap = ledger.get_snapshot(conn, uid)
        finally:
            conn.close()
        return {"ok": True, **snap, "limits": self.backup_limits_view()}

    def backup_quota_adjust(self, body: dict[str, Any]) -> dict[str, Any]:
        uid = self._master_uid()
        gb_raw = body.get("gb")
        if gb_raw not in (None, ""):
            bytes_added = int(round(float(gb_raw) * 1_000_000_000))
        else:
            bytes_added = int(body.get("bytes") or 0)
        hours_ago = float(body.get("hours_ago") if body.get("hours_ago") not in (None, "") else 1.0)
        note = str(body.get("note") or "").strip()
        ledger = QuotaLedger(
            daily_limit_bytes=self.cfg.backup.daily_limit_bytes,
            window_slack_min=self.cfg.backup.window_slack_min,
        )
        conn = connect(self.cfg.db_path, readonly=False)
        try:
            snap = ledger.add_manual_adjust(conn, uid=uid, bytes_added=bytes_added, hours_ago=hours_ago, note=note)
        finally:
            conn.close()
        self.log.info("[hub115-backup] 已手动校准 24h 上传配额: +%.2f GB (%.1fh 前) note=%s", bytes_added / 1e9, hours_ago, note)
        return {"ok": True, **snap, "limits": self.backup_limits_view()}

    def backup_list_rules(self) -> dict[str, Any]:
        if not self.cfg.db_path.is_file():
            return {"ok": True, "rules": []}
        conn = connect(self.cfg.db_path, readonly=True)
        try:
            rules = backup_rule_list(conn)
            active_jobs_in_rules = [r["active_job"] for r in rules if isinstance(r.get("active_job"), dict)]
            if active_jobs_in_rules:
                rapid_job_enrich_upload_breakdown(conn, active_jobs_in_rules)
            scopes = load_mapping_scopes(conn, self.cfg)
        finally:
            conn.close()
        enabled_scopes = [s for s in scopes if s.enabled]
        for r in rules:
            dst_ep = r.get("dst_endpoint") if isinstance(r.get("dst_endpoint"), dict) else {}
            if str(dst_ep.get("kind") or "115") != "115" or int(dst_ep.get("account_id") or 0) > 0:
                r["emby_mapping"] = ""
                continue
            dp = str(r.get("dst_path") or "").rstrip("/")
            dc = str(r.get("dst_cid") or "")
            hit_map = ""
            for s in enabled_scopes:
                if (s.cloud_cid and dc == s.cloud_cid) or (
                    s.cloud_path and s.cloud_path != "/" and (dp == s.cloud_path or dp.startswith(s.cloud_path + "/"))
                ):
                    hit_map = s.label or s.name
                    break
            r["emby_mapping"] = hit_map
        return {"ok": True, "rules": rules}

    def mount_references(self, mount_id: int) -> dict[str, Any]:
        """列出引用指定挂载存储的备份计划与进行中的任务（删除挂载前的安全检查）。"""
        mid = int(mount_id)
        rules_out: list[dict[str, Any]] = []
        jobs_out: list[dict[str, Any]] = []
        if not self.cfg.db_path.is_file():
            return {"rules": rules_out, "active_jobs": jobs_out}

        def _uses(ep: Any) -> bool:
            if not isinstance(ep, dict):
                return False
            k = str(ep.get("kind") or "")
            return k in ("local", "smb", "sftp") and int(ep.get("mount_id") or 0) == mid

        conn = connect(self.cfg.db_path, readonly=True)
        try:
            for r in backup_rule_list(conn):
                if _uses(r.get("src_endpoint")) or _uses(r.get("dst_endpoint")):
                    rules_out.append({"id": int(r["id"]), "name": str(r.get("name") or "")})
            try:
                for j in rapid_job_list(conn, active_only=True, limit=200):
                    if _uses(j.get("src_endpoint")) or _uses(j.get("dst_endpoint")):
                        jobs_out.append({"id": int(j["id"]), "state": str(j.get("state") or "")})
            except Exception:
                pass
        finally:
            conn.close()
        return {"rules": rules_out, "active_jobs": jobs_out}

    def _on_rapid_target_changed(self, dst_cid: str, account_id: int = 0) -> None:
        """跨云同步/备份完成后，实时刷新对应 115 账号（主号或任意已添加账号）的目录树与永久缓存快照。"""
        cid_s = str(dst_cid or "").strip()
        if not cid_s or not cid_s.isdigit():
            return
        aid = int(account_id or 0)
        try:
            drv = self.get_p115_drive(aid) if aid > 0 else self.drive
            # 若目标存在磁盘永久快照但尚未装载进当前进程内存，先预装载确保后续 mark_dirty + 后台重拉会无缝更新磁盘快照
            prov = "115" if aid == 0 else f"p115:{aid}"
            rec = self.dir_policies.find_disk_root(prov, cid_s)
            if rec is not None:
                root_c = str(rec.get("root_cid") or "")
                if root_c and drv.subtree_cache.find_tree(cid_s) is None:
                    pol = drv._resolve_cache_policy(root_c, rec.get("root_path") or [])
                    drv._find_tree_or_disk(root_c, pol)
            drv.invalidate_target_dir(cid_s)
        except Exception as exc:
            self.log.warning("[hub115-web] 写后刷新 115 缓存失败 (account_id=%s, cid=%s): %s", aid, cid_s, exc)

    def get_p115_drive(self, account_id: int) -> DriveService:
        """为每个已添加的 115 账号提供与主账号完全一致的独立 DriveService（含 TTL/永久缓存、磁盘快照、子树预热与云端搜索），零 Emby / fs_ops 耦合。"""
        aid = int(account_id)
        if aid <= 0:
            return self.drive
        rt = self.p115_extra_reg.get_account_runtime(aid)
        if not rt.enabled:
            raise P115ExtraError(f"115 账号「{rt.name}」已停用", status=403)
        with self._p115_drives_lock:
            drv = self._p115_drives.get(aid)
            if drv is not None:
                drv._account_label = rt.name
                return drv

            def _acc_cfg(_aid: int = aid) -> dict[str, Any]:
                r = self.p115_extra_reg.get_account_runtime(_aid)
                return {
                    "cookie_path": r.cookie_path,
                    "auth_cookie_path": r.auth_cookie_path,
                    "open_token_path": r.open_token_path,
                    "open_app_id": "",
                    "cookie_only": False,
                    "rate": max(0.5, min(3.0, float(r.rate or 2.0))),
                }

            drv = DriveService(
                lambda: self.cfg,
                logger=self.log.info,
                on_local_op_queued=None,
                policy_store=self.dir_policies,
                provider=f"p115:{aid}",
                account_id=aid,
                account_label=rt.name,
                account_cfg_getter=_acc_cfg,
            )
            self._p115_drives[aid] = drv
            return drv

    def get_p115_links(self, account_id: int) -> LinksApi:
        """为每个已添加的 115 账号提供与主账号完全同构的云下载与链接分享服务。"""
        aid = int(account_id)
        if aid <= 0:
            return self.links
        drv = self.get_p115_drive(aid)
        with self._p115_drives_lock:
            lk = self._p115_links.get(aid)
            if lk is None or lk.drive is not drv:
                lk = LinksApi(drv, logger=self.log.info)
                self._p115_links[aid] = lk
            return lk

    def invalidate_p115_drive(self, account_id: int, *, clear_policies: bool = False) -> None:
        aid = int(account_id)
        with self._p115_drives_lock:
            drv = self._p115_drives.pop(aid, None)
            self._p115_links.pop(aid, None)
        if drv is not None:
            try:
                drv.close()
            except Exception:
                pass
        if clear_policies:
            try:
                self.dir_policies.clear_provider(f"p115:{aid}")
                self.dir_policies.clear_provider(f"p115:{aid}_page")
            except Exception:
                pass

    def close_p115_drives(self) -> None:
        with self._p115_drives_lock:
            drvs = list(self._p115_drives.values())
            self._p115_drives.clear()
        for drv in drvs:
            try:
                drv.close()
            except Exception:
                pass

    def p115_shortcuts(self, account_id: int) -> dict[str, Any]:
        aid = int(account_id)
        pub = self.p115_extra_reg.get_account_public(aid)
        if pub is None:
            raise P115ExtraError(f"未找到挂载的 115 账号 (id={aid})", status=404)
        drv = self.get_p115_drive(aid)
        d = self.p115_extra_reg.cred_dir_for(aid)
        open_ready = (d / "open-token-115.json").is_file()
        sp_total = int(pub.get("space_total") or 0)
        sp_remain = int(pub.get("space_remain") or 0)
        info = {
            "configured": bool(pub.get("has_cookie")),
            "uid_masked": str(pub.get("uid_masked") or ""),
            "user_name": str(pub.get("user_name") or ""),
            "vip_level": str(pub.get("vip_label") or ""),
            "vip_expire_text": "",
            "vip_active": bool(pub.get("vip_label")),
            "open_ready": open_ready,
            "space_total": sp_total,
            "space_used": max(0, sp_total - sp_remain) if sp_total > 0 else 0,
            "space_remain": sp_remain,
        }
        out = drv.shortcuts(info)
        out["account_id"] = aid
        out["rate"] = float(pub.get("rate") or 2.0)
        out["status"] = str(pub.get("status") or "unknown")
        return out

    def p115_account_references(self, account_id: int) -> dict[str, Any]:
        """列出引用指定 115 副账号的备份计划与进行中的任务（移除账号前的安全检查）。"""
        aid = int(account_id)
        rules_out: list[dict[str, Any]] = []
        jobs_out: list[dict[str, Any]] = []
        if not self.cfg.db_path.is_file():
            return {"rules": rules_out, "active_jobs": jobs_out}

        def _uses(ep: Any) -> bool:
            if not isinstance(ep, dict):
                return False
            return str(ep.get("kind") or "") == "115" and int(ep.get("account_id") or 0) == aid

        conn = connect(self.cfg.db_path, readonly=True)
        try:
            for r in backup_rule_list(conn):
                if _uses(r.get("src_endpoint")) or _uses(r.get("dst_endpoint")):
                    rules_out.append({"id": int(r["id"]), "name": str(r.get("name") or "")})
            try:
                for j in rapid_job_list(conn, active_only=True, limit=200):
                    if _uses(j.get("src_endpoint")) or _uses(j.get("dst_endpoint")):
                        jobs_out.append({"id": int(j["id"]), "state": str(j.get("state") or "")})
            except Exception:
                pass
        finally:
            conn.close()
        return {"rules": rules_out, "active_jobs": jobs_out}

    def _enrich_endpoint_meta(self, ep: dict[str, Any], *, role: str) -> dict[str, Any]:
        """补全端点的云盘名称/115 展示路径，并对本机路径执行安全目录检查。"""
        out = dict(ep)
        kind = str(out.get("kind") or "")
        if kind == "gdrive":
            did = int(out.get("drive_id") or 0)
            if did > 0 and (not out.get("drive_name") or out["drive_name"] == "Google Drive"):
                try:
                    rt = self.clouds.get_drive_runtime(did)
                    out["drive_name"] = rt.name
                except Exception:
                    pass
        elif kind == "115":
            aid = int(out.get("account_id") or 0)
            out["account_id"] = aid
            cid = str(out.get("id") or "0").strip() or "0"
            if aid > 0:
                try:
                    rt = self.p115_extra_reg.get_account_runtime(aid)
                except P115ExtraError as exc:
                    raise BackupRuleError(str(exc), status=exc.status) from exc
                if not rt.enabled:
                    raise BackupRuleError(f"115 账号「{rt.name}」已停用", status=403)
                out["account_name"] = rt.name
                out["drive_name"] = rt.name
                if cid != "0" and (not out.get("path") or str(out["path"]).startswith("cid:")):
                    try:
                        pg = self.p115_extra.list_dir(aid, cid, offset=0, limit=1, dirs_only=True)
                        pnodes = pg.get("path") or []
                        dp = "/" + "/".join(str(n.get("name") or "") for n in pnodes if n.get("name"))
                        out["path"] = dp if dp != "/" else "/根目录"
                    except Exception:
                        out["path"] = f"cid:{cid}"
            else:
                out["account_name"] = "115 主账号"
                out["drive_name"] = "115 主账号"
                if cid != "0" and (not out.get("path") or str(out["path"]).startswith("cid:")):
                    try:
                        pg = self.drive.list_dir(cid, offset=0, limit=1, dirs_only=True)
                        pnodes = pg.get("path") or []
                        dp = "/" + "/".join(str(n.get("name") or "") for n in pnodes if n.get("name"))
                        out["path"] = dp if dp != "/" else "/根目录"
                    except Exception:
                        out["path"] = f"cid:{cid}"
        elif kind in ("smb", "sftp") or (kind == "local" and int(out.get("mount_id") or 0) > 0):
            mid = int(out.get("mount_id") or 0)
            if mid <= 0:
                raise BackupRuleError(f"请选择有效的 {kind.upper()} 挂载存储", status=400)
            try:
                rt = self.mounts.get_mount_runtime(mid)
            except StorageError as exc:
                raise BackupRuleError(str(exc), status=exc.status) from exc
            if not rt.enabled:
                raise BackupRuleError(f"存储「{rt.name}」已停用", status=403)
            if role == "dst" and bool((rt.options or {}).get("read_only", False)):
                raise BackupRuleError(f"存储「{rt.name}」已设为只读模式，不可作为备份目标", status=403)
            out["mount_id"] = rt.id
            out["mount_name"] = rt.name
            out["drive_name"] = rt.name
            rel = str(out.get("path") or out.get("id") or "").replace("\\", "/").strip("/")
            out["id"] = rel
            out["path"] = f"/{rel}" if rel else "/"
        elif kind == "local":
            out["drive_name"] = "本机目录"
            safe_p = self.local_fs.assert_allowed_path(
                str(out.get("path") or out.get("id") or ""),
                must_exist=(role == "src"),
                role=role,
            )
            out["id"] = safe_p
            out["path"] = safe_p
        return out

    def backup_save_rule(self, body: dict[str, Any], *, rule_id: Optional[int] = None) -> dict[str, Any]:
        payload = dict(body)
        if isinstance(payload.get("src_endpoint"), dict):
            ep_s = normalize_endpoint(payload["src_endpoint"], role="src")
            payload["src_endpoint"] = self._enrich_endpoint_meta(ep_s, role="src")
        elif payload.get("drive_id") and not str(payload.get("drive_name") or "").strip():
            try:
                rt = self.clouds.get_drive_runtime(int(payload["drive_id"]))
                payload["drive_name"] = rt.name
            except Exception:
                pass
        if isinstance(payload.get("dst_endpoint"), dict):
            ep_d = normalize_endpoint(payload["dst_endpoint"], role="dst", default_kind="115")
            payload["dst_endpoint"] = self._enrich_endpoint_meta(ep_d, role="dst")
        else:
            dst_cid = str(payload.get("dst_cid") or "").strip()
            if dst_cid and not str(payload.get("dst_path") or "").strip():
                try:
                    pg = self.drive.list_dir(dst_cid, offset=0, limit=1, dirs_only=True)
                    pnodes = pg.get("path") or []
                    dp = "/" + "/".join(str(n.get("name") or "") for n in pnodes if n.get("name"))
                    payload["dst_path"] = dp if dp != "/" else "/根目录"
                except Exception:
                    payload["dst_path"] = f"cid:{dst_cid}"
        # P2-6: 同一 115 账号下禁止源/目标目录互为父子嵌套（防递归自复制/死循环）
        sep_chk = payload.get("src_endpoint")
        dep_chk = payload.get("dst_endpoint")
        if (
            isinstance(sep_chk, dict)
            and isinstance(dep_chk, dict)
            and str(sep_chk.get("kind") or "") == "115"
            and str(dep_chk.get("kind") or "") == "115"
            and int(sep_chk.get("account_id") or 0) == int(dep_chk.get("account_id") or 0)
        ):
            scid = str(sep_chk.get("id") or "0")
            dcid = str(dep_chk.get("id") or "0")
            sp_n = _norm_dir_path(str(sep_chk.get("path") or ""))
            dp_n = _norm_dir_path(str(dep_chk.get("path") or ""))
            if sp_n == "/根目录":
                sp_n = "/"
            if dp_n == "/根目录":
                dp_n = "/"
            if scid == dcid:
                raise BackupRuleError("源目录与目标目录不能是同一 115 账号下的同一个目录", status=400)
            if sp_n.startswith("/") and dp_n.startswith("/") and not sp_n.startswith("cid:") and not dp_n.startswith("cid:"):
                if sp_n == "/" or dp_n == "/" or dp_n.startswith(sp_n + "/") or sp_n.startswith(dp_n + "/"):
                    raise BackupRuleError("同一 115 账号下源目录与目标目录不能互为上下级嵌套关系，防止递归拷贝", status=400)
        conn = connect(self.cfg.db_path, readonly=False)
        try:
            rule = backup_rule_update(conn, rule_id, payload) if rule_id is not None else backup_rule_create(conn, payload)
        finally:
            conn.close()
        return {"ok": True, "rule": rule}

    def backup_run_rule(self, rule_id: int, *, scheduled: bool = False) -> dict[str, Any]:
        rid = int(rule_id)
        conn = connect(self.cfg.db_path, readonly=False)
        try:
            rule = backup_rule_get(conn, rid)
            if rule is None:
                raise BackupRuleError(f"未找到备份计划 #{rid}", status=404)
            act = backup_rule_has_active_job(conn, rid)
            if act is not None:
                raise BackupRuleError(f"该备份计划已有未完成任务 (#{act})，请在任务中心查看或操作", status=409)
        finally:
            conn.close()

        src_ep, dst_ep = extract_rule_endpoints(rule)
        opts_r = rule.get("options") or {}
        flt_r = rule.get("filters") or {}

        # GD -> 115 主账号走原有 rapid_create_job；115 副账号及其他全组合交由 UniversalTransferEngine
        if src_ep["kind"] == "gdrive" and dst_ep["kind"] == "115" and int(dst_ep.get("account_id") or 0) == 0:
            src_ids = [str(s.get("id") or "") for s in (rule.get("src") or []) if str(s.get("id") or "").strip()]
            if not src_ids:
                src_ids = [str(src_ep["id"])]
            res = self.rapid_create_job(
                {
                    "drive_id": int(src_ep["drive_id"]),
                    "ids": src_ids,
                    "dst_cid": str(dst_ep["id"]),
                    "rule_id": rid,
                    "options": {
                        "transfer_mode": str(rule.get("transfer_mode") or "rapid_then_upload"),
                        "sync_mode": str(rule.get("sync_mode") or "sync"),
                        "dir_mode": str(rule.get("dir_mode") or "contents"),
                        "conflict": str(rule.get("conflict") or "replace"),
                        "file_filter": str(flt_r.get("file_filter") or "all"),
                        "filters": flt_r,
                        "clean_empty_dirs": bool(opts_r.get("clean_empty_dirs", True)),
                        "concurrency": int(opts_r.get("concurrency") or self.cfg.rapid.concurrency or 4),
                        "src_endpoint": src_ep,
                        "dst_endpoint": dst_ep,
                    },
                }
            )
            jid = int(res["job_id"])
            job_obj = res["job"]
        else:
            # 校验本机路径或挂载存储存在且不在受保护目录/只读模式内
            if src_ep["kind"] in ("smb", "sftp") or (src_ep["kind"] == "local" and int(src_ep.get("mount_id") or 0) > 0):
                rt_s = self.mounts.get_mount_runtime(int(src_ep.get("mount_id") or 0))
                if not rt_s.enabled:
                    raise BackupRuleError(f"源存储「{rt_s.name}」已停用", status=403)
            elif src_ep["kind"] == "local":
                self.local_fs.assert_allowed_path(str(src_ep["path"]), must_exist=True, role="src")
            elif src_ep["kind"] == "115" and int(src_ep.get("account_id") or 0) > 0:
                rt_p_s = self.p115_extra_reg.get_account_runtime(int(src_ep["account_id"]))
                if not rt_p_s.enabled:
                    raise BackupRuleError(f"源 115 账号「{rt_p_s.name}」已停用", status=403)
            if dst_ep["kind"] in ("smb", "sftp") or (dst_ep["kind"] == "local" and int(dst_ep.get("mount_id") or 0) > 0):
                rt_d = self.mounts.get_mount_runtime(int(dst_ep.get("mount_id") or 0))
                if not rt_d.enabled:
                    raise BackupRuleError(f"目标存储「{rt_d.name}」已停用", status=403)
                if bool((rt_d.options or {}).get("read_only", False)):
                    raise BackupRuleError(f"目标存储「{rt_d.name}」已设为只读模式", status=403)
            elif dst_ep["kind"] == "local":
                self.local_fs.assert_allowed_path(str(dst_ep["path"]), must_exist=False, role="dst")
            elif dst_ep["kind"] == "115" and int(dst_ep.get("account_id") or 0) > 0:
                rt_p_d = self.p115_extra_reg.get_account_runtime(int(dst_ep["account_id"]))
                if not rt_p_d.enabled:
                    raise BackupRuleError(f"目标 115 账号「{rt_p_d.name}」已停用", status=403)
            # 若目标为 115 主账号，匹配关联的 Emby 映射以便入库实时联动 STRM
            target_maps: list[str] = []
            if dst_ep["kind"] == "115" and int(dst_ep.get("account_id") or 0) == 0:
                conn_sc = connect(self.cfg.db_path, readonly=True) if self.cfg.db_path.is_file() else None
                try:
                    scopes = load_mapping_scopes(conn_sc, self.cfg)
                finally:
                    if conn_sc is not None:
                        conn_sc.close()
                dp = str(dst_ep.get("path") or "").rstrip("/")
                dc = str(dst_ep.get("id") or "")
                for s in scopes:
                    if s.enabled and (
                        (s.cloud_cid and dc == s.cloud_cid)
                        or (s.cloud_path and s.cloud_path != "/" and (dp == s.cloud_path or dp.startswith(s.cloud_path + "/")))
                    ):
                        target_maps.append(s.name)

            gd_ref = int(src_ep["drive_id"]) if src_ep["kind"] == "gdrive" else (int(dst_ep["drive_id"]) if dst_ep["kind"] == "gdrive" else None)
            options = {
                "transfer_mode": str(rule.get("transfer_mode") or "rapid_then_upload"),
                "sync_mode": str(rule.get("sync_mode") or "sync"),
                "dir_mode": str(rule.get("dir_mode") or "contents"),
                "preserve_structure": str(rule.get("dir_mode") or "contents") != "flatten",
                "conflict": str(rule.get("conflict") or "replace"),
                "file_filter": str(flt_r.get("file_filter") or "all"),
                "filters": flt_r,
                "clean_empty_dirs": bool(opts_r.get("clean_empty_dirs", True)),
                "concurrency": int(opts_r.get("concurrency") or self.cfg.rapid.concurrency or 4),
                "src_endpoint": src_ep,
                "dst_endpoint": dst_ep,
                "scheduled": scheduled,
            }
            conn_j = connect(self.cfg.db_path, readonly=False)
            try:
                jid = rapid_job_create(
                    conn_j,
                    drive_id=gd_ref,
                    drive_name=str(src_ep.get("drive_name") or src_ep["kind"]),
                    src_items=[{"id": str(src_ep["id"]), "name": str(src_ep.get("path") or ""), "kind": src_ep["kind"]}],
                    dst_cid=str(dst_ep["id"]),
                    dst_path=str(dst_ep.get("path") or "/"),
                    options=options,
                    target_mappings=target_maps,
                    rule_id=rid,
                )
                job_obj = rapid_job_get(conn_j, jid)
            finally:
                conn_j.close()
            self.rapid_runner.kick()

        nxt = (
            compute_next_run(str(rule["schedule_kind"]), str(rule["cron"]), int(rule["interval_min"]))
            if rule.get("enabled")
            else 0
        )
        conn2 = connect(self.cfg.db_path, readonly=False)
        try:
            backup_rule_mark_triggered(conn2, rid, jid, nxt)
            updated_rule = backup_rule_get(conn2, rid)
        finally:
            conn2.close()
        return {"ok": True, "job_id": jid, "job": job_obj, "rule": updated_rule}

    def backup_test_filters(self, body: dict[str, Any]) -> dict[str, Any]:
        flt_in = body.get("filters") if isinstance(body.get("filters"), dict) else {}
        sample = str(body.get("sample_path") or "").strip()
        size_mb = float(body.get("size_mb") or 0.0)
        flt = BackupFileFilter(flt_in, video_exts=self.cfg.filters.video_exts, sub_exts=self.cfg.subtitles.exts)
        return {"ok": True, "result": flt.test_sample(sample, size_mb=size_mb), "tags": flt.summary_tags()}

    def backup_preview_cron(self, body: dict[str, Any]) -> dict[str, Any]:
        expr = str(body.get("cron") or "").strip()
        ce = parse_cron(expr)
        cur = datetime.now()
        runs: list[str] = []
        for _ in range(3):
            nxt = ce.next_after(cur)
            if nxt is None:
                break
            runs.append(nxt.strftime("%Y-%m-%d %H:%M"))
            cur = nxt
        return {"ok": True, "expr": ce.expr, "next_runs": runs}

    def backup_transfers_view(self) -> dict[str, Any]:
        live_snap = read_transfer_live(self.cfg.db_path)
        live_summary = live_snap.get("summary") or {}
        if not self.cfg.db_path.is_file():
            return {
                "ok": True,
                "transfers": [],
                "active_jobs": [],
                "live_summary": live_summary,
                "quota": self.backup_quota_view(),
            }
        conn = connect(self.cfg.db_path, readonly=True)
        try:
            transfers = rapid_job_active_transfers(conn, live_snap=live_snap)
            active_jobs = rapid_job_list(conn, active_only=True, limit=20)
            rapid_job_enrich_upload_breakdown(conn, active_jobs)
            uid = self._master_uid()
            ledger = QuotaLedger(
                daily_limit_bytes=self.cfg.backup.daily_limit_bytes,
                window_slack_min=self.cfg.backup.window_slack_min,
            )
            quota = ledger.get_snapshot(conn, uid)
        finally:
            conn.close()
        return {
            "ok": True,
            "transfers": transfers,
            "active_jobs": active_jobs,
            "live_summary": live_summary,
            "quota": quota,
        }

    def tasks_overview_view(self, *, limit: int = 30) -> dict[str, Any]:
        """任务中心聚合接口：一次返回实时双向速率、活跃流、任务队列、5 顶卡统计与 24h 配额摘要。"""
        live_snap = read_transfer_live(self.cfg.db_path)
        live_summary = live_snap.get("summary") or {}
        if not self.cfg.db_path.is_file():
            return {
                "ok": True,
                "live_summary": live_summary,
                "transfers": [],
                "jobs": [],
                "counts": {
                    "jobs_active": 0,
                    "jobs_total": 0,
                    "dl_active": 0,
                    "up_active": 0,
                    "total_dl_bps": 0,
                    "total_up_bps": 0,
                    "active_lanes": 0,
                    "uploading": 0,
                    "need_upload": 0,
                    "quota_deferred": 0,
                    "queue_total": 0,
                    "done_rapid": 0,
                    "done_uploaded": 0,
                    "done_ok": 0,
                    "failed": 0,
                },
                "quota": self.backup_quota_view(),
                "limits": self.backup_limits_view(),
                "tidy": {"active": None, "recent": []},
            }
        conn = connect(self.cfg.db_path, readonly=True)
        try:
            transfers = rapid_job_active_transfers(conn, live_snap=live_snap)
            jobs = rapid_job_list(conn, active_only=False, limit=limit)
            rapid_job_enrich_upload_breakdown(conn, jobs)
            counts = tasks_center_counts(conn, jobs=jobs, transfers=transfers, live_summary=live_summary)
            uid = self._master_uid()
            ledger = QuotaLedger(
                daily_limit_bytes=self.cfg.backup.daily_limit_bytes,
                window_slack_min=self.cfg.backup.window_slack_min,
            )
            quota = ledger.get_snapshot(conn, uid)
            tidy_ov = tidy_jobs_overview(conn, recent_limit=5)
        finally:
            conn.close()
        return {
            "ok": True,
            "live_summary": live_summary,
            "transfers": transfers,
            "jobs": jobs,
            "counts": counts,
            "quota": quota,
            "limits": self.backup_limits_view(),
            "tidy": tidy_ov,
        }

    def tasks_items_view(
        self,
        *,
        tab: str = "all",
        job_id: int = 0,
        state: str = "",
        q: str = "",
        offset: int = 0,
        limit: int = 80,
    ) -> dict[str, Any]:
        if not self.cfg.db_path.is_file():
            return {"ok": True, "total": 0, "offset": offset, "limit": limit, "items": []}
        conn = connect(self.cfg.db_path, readonly=True)
        try:
            data = tasks_items_page(conn, tab=tab, job_id=job_id, state=state, q=q, offset=offset, limit=limit)
        finally:
            conn.close()
        return {"ok": True, **data}

    def backup_gc(self) -> dict[str, Any]:
        cleaned_oss = gc_orphan_upload_sessions(self.cfg, max_age_hours=48, logger=self.log.info)
        cleaned_res = 0
        if self.cfg.db_path.is_file():
            conn = connect(self.cfg.db_path, readonly=False)
            try:
                ledger = QuotaLedger(
                    daily_limit_bytes=self.cfg.backup.daily_limit_bytes,
                    window_slack_min=self.cfg.backup.window_slack_min,
                )
                cleaned_res = ledger.gc_stale(conn)
            finally:
                conn.close()
        return {"ok": True, "aborted_oss_sessions": cleaned_oss, "released_stale_reservations": cleaned_res}

    def rapid_list_jobs(self, *, active_only: bool = False, limit: int = 50) -> dict[str, Any]:
        if not self.cfg.db_path.is_file():
            return {"ok": True, "jobs": [], "active_count": 0}
        conn = connect(self.cfg.db_path, readonly=True)
        try:
            jobs = rapid_job_list(conn, active_only=active_only, limit=limit)
            rapid_job_enrich_upload_breakdown(conn, jobs)
            active_jobs = jobs if active_only else [j for j in jobs if j.get("state") in ACTIVE_JOB_STATES]
            return {"ok": True, "jobs": jobs, "active_count": len(active_jobs)}
        finally:
            conn.close()

    def _on_tidy_cloud_changed(
        self,
        cids: list[str],
        *,
        final: bool = True,
        ops_log: Optional[list[str]] = None,
        job_key: str = "",
        kind: str = "",
    ) -> None:
        """整理/合并作业云端变更联动：运行中只标脏，结束时携带 ops 日志 0-API 回放修补 + 定点对账（绝不删盘）。"""
        drive = getattr(self, "drive", None)
        if drive is None:
            return
        drive.notify_cloud_changed(
            list(cids or []),
            source=f"tidy-{kind or 'job'}{'' if final else '-running'}",
            ops_log=list(ops_log or []) or None,
            job_key=job_key,
            final=final,
        )

    def _invalidate_summary(self) -> None:
        with self._summary_lock:
            self._summary_cache = (0.0, None)
        # 外部生活事件 / 秒传备份写盘后同步失效 115 浏览缓存，避免面板 15 分钟内展示旧树
        if getattr(self, "drive", None) is not None:
            self.drive.invalidate_browse_caches()

    # ------------------------------------------------------------ 配置（加锁从最新磁盘重读防并发写回退）
    def reload_cfg(self, new_cfg: Optional[HubConfig] = None) -> HubConfig:
        with self._cfg_lock:
            # 始终以磁盘最新文件为准（若 store 刚提交完），彻底消除并发保存 A/B 交错导致的内存配置回退
            self.cfg = load_config(self.cfg.config_path) if self.cfg.config_path.is_file() else (new_cfg or self.cfg)
            self.accounts.cfg = self.cfg
            self.emby.cfg = self.cfg
            self._summary_cache = (0.0, None)
            invalidate_metadb_status_cache()
            self.notify_proxy_reload()
            self.webhook.sync()
            self.emby_delete.sync()
            self.telegram.sync()
            self.telegram_bot.sync()
            if self.cfg.life.enabled:
                self.life_runner.kick(force=False)
            return self.cfg

    def reload_config_with(self, updater: Any) -> HubConfig:
        cfg = updater(self.store)
        return self.reload_cfg(cfg)

    def _on_task_finish(self, rec: TaskRecord) -> None:
        with self._summary_lock:
            self._summary_cache = (0.0, None)
        if self.cfg.life.enabled:
            self.life_runner.kick(force=False)

    def life_status_view(self, *, recent_limit: int = 50) -> dict[str, Any]:
        snap = get_life_status_snapshot(self.cfg, recent_limit=recent_limit)
        for ev in snap["recent_events"]:
            et = int(ev.get("type") or 0)
            ev["type_label"] = _LIFE_TYPE_ZH.get(et, BEHAVIOR_TYPE_TO_NAME.get(et, f"事件#{et}"))
            ev["action_label"] = _LIFE_ACTION_ZH.get(str(ev.get("action") or ""), str(ev.get("action") or ""))
        snap["config"] = {
            "enabled": self.cfg.life.enabled,
            "interval": self.cfg.life.interval,
            "channel": self.cfg.life.channel,
            "auto_full": self.cfg.life.auto_full,
            "emby_delay": self.cfg.life.emby_delay,
        }
        snap["runner"] = self.life_runner.status_view()
        return snap

    # ------------------------------------------------------------ 数据库汇总
    def db_summary(self, *, force: bool = False) -> Optional[dict[str, Any]]:
        with self._summary_lock:
            ts, data = self._summary_cache
            if not force and data is not None and time.time() - ts < 30:
                return data
            if not self.cfg.db_path.is_file():
                return None
            conn = connect(self.cfg.db_path, readonly=True)
            try:
                data = get_status_summary(conn)
                runs = conn.execute(
                    "SELECT id, started_at, finished_at, mappings, status, stats_json, api_calls, error "
                    "FROM sync_runs ORDER BY id DESC LIMIT 20"
                ).fetchall()
                runs_out: list[dict[str, Any]] = []
                for r in runs:
                    try:
                        stats = json.loads(r["stats_json"] or "{}")
                    except Exception:
                        stats = {}
                    totals: dict[str, int] = {}
                    for v in stats.values():
                        if isinstance(v, dict):
                            for k, n in v.items():
                                if isinstance(n, int):
                                    totals[k] = totals.get(k, 0) + n
                    try:
                        names = json.loads(r["mappings"] or "[]")
                    except Exception:
                        names = []
                    runs_out.append(
                        {
                            "id": r["id"],
                            "started_at": r["started_at"],
                            "finished_at": r["finished_at"],
                            "mappings": names,
                            "status": r["status"],
                            "api_calls": r["api_calls"],
                            "error": r["error"],
                            "totals": totals,
                        }
                    )
                data["sync_runs"] = runs_out
                data["workers"] = self.accounts.public_account_list(kinds=("pool", "relay"))
            finally:
                conn.close()
            data["db_size"] = self.cfg.db_path.stat().st_size
            self._summary_cache = (time.time(), data)
            return data

    def mapping_views(self, summary: Optional[dict[str, Any]]) -> list[dict[str, Any]]:
        by_name = {m["name"]: m for m in (summary or {}).get("mappings", [])}
        out: list[dict[str, Any]] = []
        for m in self.cfg.mappings:
            out.append(
                {
                    "name": m.name,
                    "label": m.label,
                    "display": m.display_name,
                    "group": m.group,
                    "effective_group": m.effective_group,
                    "enabled": m.enabled,
                    "cloud": m.cloud,
                    "local_root": str(m.local_root),
                    "emby_root": m.emby_root,
                    "subtitles": m.subtitles,
                    "metadata": m.metadata,
                    "metadata_upload": m.metadata_upload,
                    "emby_delete": m.emby_delete,
                    "files_type_filter": m.files_type_filter,
                    "adopt_existing_strm": m.adopt_existing_strm,
                    "cache_ts": int(tree_cache_mtime(self.cfg, m.name) or 0),
                    "db": by_name.get(m.name),
                }
            )
        return out

    def overview(self) -> dict[str, Any]:
        summary = self.db_summary()
        maps = self.mapping_views(summary)
        totals = {
            "mappings": len(maps),
            "enabled": sum(1 for m in maps if m["enabled"]),
            "videos": 0,
            "bytes": 0,
            "synced": 0,
            "legacy": 0,
            "subtitles": 0,
            "dirs": 0,
        }
        for m in maps:
            db = m["db"] or {}
            v = db.get("videos") or {}
            totals["videos"] += int(v.get("total") or 0)
            totals["bytes"] += int(v.get("bytes") or 0)
            bs = v.get("by_state") or {}
            totals["synced"] += int(bs.get("synced") or 0)
            totals["legacy"] += int(bs.get("legacy") or 0)
            totals["subtitles"] += int((db.get("subtitles") or {}).get("total") or 0)
            totals["dirs"] += int(db.get("dirs") or 0)
        return {
            "version": __version__,
            "now": int(time.time()),
            "started_at": int(self.started_at),
            "config_path": str(self.cfg.config_path),
            "base_url": self.cfg.base_url,
            "db_path": str(self.cfg.db_path),
            "db_exists": self.cfg.db_path.is_file(),
            "db_size": (summary or {}).get("db_size", 0),
            "schema_version": (summary or {}).get("schema_version"),
            "emby_enabled": self.cfg.emby.enabled,
            "sync_policy": {
                "subtitles": self.cfg.subtitles.enabled,
                "emby": self.cfg.emby.enabled,
                "adopt": self.cfg.safety.adopt_existing_strm,
                "preserve_mtime": self.cfg.safety.preserve_mtime_on_rewrite,
                "prune_orphan": self.cfg.safety.prune_orphan_strm,
            },
            "warnings": list(self.cfg.warnings),
            "totals": totals,
            "mappings": maps,
            "groups": [{"key": g, "label": GROUP_LABELS.get(g, g)} for g in self._all_groups()],
            "schedules": schedule_next_runs(self.cfg),
            "task": self.tasks.current(),
            "history": self.tasks.history(15),
            "sync_runs": (summary or {}).get("sync_runs", []),
            "phase2_pool": (summary or {}).get("phase2_pool", {}),
            "master": self.master_status(live=False),
            "life": self._life_overview_brief(),
        }

    def _life_overview_brief(self) -> dict[str, Any]:
        snap = get_life_status_snapshot(self.cfg, recent_limit=0)
        st = snap["state"]
        rv = self.life_runner.status_view()
        return {
            "enabled": self.cfg.life.enabled,
            "running": rv["running"],
            "status": str(st.get("status") or "idle"),
            "paused": int(st.get("paused") or 0),
            "needs_full": int(st.get("needs_full") or 0),
            "today_applied": snap["today_applied"],
            "emby_pending": snap["emby_pending"],
            "has_flags": bool(snap["mapping_flags"]),
            "monitored_count": len(snap["monitored_mappings"]),
        }

    # -------------------------------------------------------- 主账号（大号冷库）状态与网页扫码绑定
    def _master_paths(self) -> tuple[Path, Optional[Path], Path]:
        acc = self.cfg.account
        work_p = Path(acc.cookie_path).expanduser() if str(acc.cookie_path or "").strip() else default_cookie_path()
        auth_cfg = acc.auth_cookie_path
        if auth_cfg is False or auth_cfg == "":
            auth_p: Optional[Path] = None
        elif isinstance(auth_cfg, str) and auth_cfg.strip():
            auth_p = Path(auth_cfg).expanduser()
        else:
            det = default_auth_cookie_path()
            auth_p = det if det is not None else (work_p.parent / "cookies-115-auth.txt")
        open_p = default_open_token_path(work_p, str(acc.open_token_path or ""))
        return work_p, auth_p, open_p

    @staticmethod
    def _inspect_cookie_file(path: Optional[Path]) -> dict[str, Any]:
        if path is None or not path.is_file():
            return {"configured": False, "path": str(path) if path else "", "uid_masked": "", "ssoent": "", "app": "", "updated_at": 0}
        try:
            raw = path.read_text(encoding="utf-8", errors="ignore").strip()
            if not raw or "UID=" not in raw or "CID=" not in raw or "SEID=" not in raw:
                return {"configured": False, "path": str(path), "uid_masked": "", "ssoent": "", "app": "", "updated_at": 0}
            uid, ssoent, app_name = parse_cookie_meta(raw)
            mtime = int(path.stat().st_mtime)
            return {
                "configured": True,
                "path": str(path),
                "uid": uid or "",
                "uid_masked": mask_uid(uid) if uid else "****",
                "ssoent": ssoent or "",
                "app": app_name or ssoent or "cookie",
                "updated_at": mtime,
            }
        except OSError:
            return {"configured": False, "path": str(path), "uid_masked": "", "ssoent": "", "app": "", "updated_at": 0}

    def _master_profile_path(self) -> Path:
        return self.cfg.db_path.parent / "master_profile.json"

    def _load_master_profile(self, expected_uid: str = "") -> dict[str, Any]:
        p = self._master_profile_path()
        if not p.is_file():
            return {}
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(d, dict):
                return {}
            if expected_uid and d.get("uid") and str(d["uid"]) != str(expected_uid):
                return {}
            return d
        except Exception:
            return {}

    def _save_master_profile(self, prof: dict[str, Any]) -> None:
        p = self._master_profile_path()
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps(prof, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, p)
        except OSError:
            pass

    @staticmethod
    def _parse_vip_info(vip_info: Any) -> tuple[str, int, str, bool]:
        if not isinstance(vip_info, dict):
            return "", 0, "", False
        level = str(vip_info.get("level_name") or vip_info.get("name") or "").strip()
        try:
            exp = int(vip_info.get("expire") or 0)
        except (TypeError, ValueError):
            exp = 0
        now_ts = int(time.time())
        if exp >= 4102444800 or ("长期" in level) or ("永久" in level):
            return level or "长期VIP", exp, "永久有效", True
        if exp > now_ts:
            dt = datetime.fromtimestamp(exp, tz=timezone(timedelta(hours=8))).strftime("%Y-%m-%d")
            return level or "VIP", exp, f"{dt} 到期", True
        if exp > 0:
            dt = datetime.fromtimestamp(exp, tz=timezone(timedelta(hours=8))).strftime("%Y-%m-%d")
            return level or "VIP", exp, f"已过期 ({dt})", False
        return level or "普通用户", 0, "非 VIP", False

    def master_status(self, *, live: bool = False) -> dict[str, Any]:
        """返回大号（冷库主账号）配置摘要（永不输出明文 Cookie / Token）；live=True 时联网验活、查 VIP/空间并签发 OpenAPI。"""
        work_p, auth_p, open_p = self._master_paths()
        w = self._inspect_cookie_file(work_p)
        a = self._inspect_cookie_file(auth_p) if auth_p is not None else {"configured": False, "disabled": True, "path": "", "uid_masked": "", "ssoent": "", "app": "", "updated_at": 0}
        tok = read_open_token_file(open_p)
        open_ready = bool(tok and (tok.get("access_token") or tok.get("refresh_token")))
        open_updated = int(tok.get("updated_at") or 0) if isinstance(tok, dict) else 0

        prof = self._load_master_profile(expected_uid=str(w.get("uid") or ""))
        sp_total = int(prof.get("space_total") or 0)
        sp_used = int(prof.get("space_used") or 0)
        sp_remain = int(prof.get("space_remain") if prof.get("space_remain") is not None else max(0, sp_total - sp_used))
        out: dict[str, Any] = {
            "configured": bool(w["configured"]),
            "cookie_path": str(work_p),
            "uid_masked": w["uid_masked"],
            "ssoent": w["ssoent"],
            "app": w["app"],
            "updated_at": w["updated_at"],
            "open_ready": open_ready,
            "open_updated_at": open_updated,
            "auth_disabled": auth_p is None,
            "auth_configured": bool(a.get("configured")),
            "auth_uid_masked": a.get("uid_masked") or "",
            "auth_ssoent": a.get("ssoent") or "",
            "auth_app": a.get("app") or "",
            "user_name": str(prof.get("user_name") or ""),
            "vip_level": str(prof.get("vip_level") or ""),
            "vip_expire": int(prof.get("vip_expire") or 0),
            "vip_expire_text": str(prof.get("vip_expire_text") or ""),
            "vip_active": bool(prof.get("vip_active")),
            "space_total": sp_total,
            "space_used": sp_used,
            "space_remain": sp_remain,
            "profile_at": int(prof.get("checked_at") or 0),
            "live_checked": False,
            "live_ok": None,
            "live_error": "",
            "open_status": "",
        }
        if not live:
            return out
        if not w["configured"]:
            out["live_checked"] = True
            out["live_ok"] = False
            out["live_error"] = "尚未配置主账号 Cookie"
            return out

        shared_k = f"uid_{w['uid']}" if w.get("uid") else ""
        live_uid = ""
        gate = P115Gate(
            rate=float(self.cfg.account.rate or 3.0),
            shared_rate_key=shared_k,
        )
        try:
            ck_str = work_p.read_text(encoding="utf-8").strip()
            cc = NativeCookieClient(ck_str, timeout=15.0)
            uid_int, _uk = cc.verify_cookie_live()
            uid_s = str(uid_int)
            live_uid = uid_s
            out["uid_masked"] = mask_uid(uid_s)
            out["live_checked"] = True
            out["live_ok"] = True
            if not self.cfg.account.cookie_only:
                oc, ost = load_or_mint_open_client(
                    cc,
                    open_p,
                    app_id=self.cfg.account.open_app_id,
                    gate=gate,
                    logger=lambda m: self.log.info("%s", m),
                )
                out["open_status"] = ost
                out["open_ready"] = oc is not None
                tok2 = read_open_token_file(open_p)
                if isinstance(tok2, dict):
                    out["open_updated_at"] = int(tok2.get("updated_at") or 0)
            # 拉取昵称、VIP 到期时间与网盘总/已用/剩余空间并持久化缓存（无任何敏感信息）
            try:
                api = P115ApiClient(
                    cookie_path=work_p,
                    auth_cookie_path=False,
                    open_token_path=open_p,
                    open_app_id=self.cfg.account.open_app_id,
                    cookie_only=self.cfg.account.cookie_only,
                    gate=gate,
                    timeout=12.0,
                    logger=lambda m: self.log.info("%s", m),
                )
                user_name = out["user_name"]
                vip_level = out["vip_level"]
                vip_expire = out["vip_expire"]
                vip_expire_text = out["vip_expire_text"]
                vip_active = out["vip_active"]
                total = out["space_total"]
                used = out["space_used"]
                remain = out["space_remain"]

                if api.has_open:
                    uinfo = api.get_user_info()
                    ud = uinfo.get("data") if isinstance(uinfo, dict) and isinstance(uinfo.get("data"), dict) else {}
                    if ud.get("user_name"):
                        user_name = str(ud["user_name"]).strip()
                    if isinstance(ud.get("vip_info"), dict):
                        vip_level, vip_expire, vip_expire_text, vip_active = self._parse_vip_info(ud["vip_info"])
                    rt_sp = ud.get("rt_space_info") if isinstance(ud.get("rt_space_info"), dict) else {}
                    if isinstance(rt_sp.get("all_total"), dict):
                        total = int(rt_sp["all_total"].get("size") or 0)
                    if isinstance(rt_sp.get("all_use"), dict):
                        used = int(rt_sp["all_use"].get("size") or 0)
                    if isinstance(rt_sp.get("all_remain"), dict):
                        remain = int(rt_sp["all_remain"].get("size") or max(0, total - used))
                    elif total > 0:
                        remain = max(0, total - used)
                if total <= 0:
                    sp = api.get_space_info()
                    total = int(sp.get("total") or 0)
                    used = int(sp.get("used") or 0)
                    remain = int(sp.get("remain") if sp.get("remain") is not None else max(0, total - used))

                now_ts = int(time.time())
                prof_new = {
                    "uid": uid_s,
                    "user_name": user_name,
                    "vip_level": vip_level,
                    "vip_expire": vip_expire,
                    "vip_expire_text": vip_expire_text,
                    "vip_active": vip_active,
                    "space_total": total,
                    "space_used": used,
                    "space_remain": remain,
                    "checked_at": now_ts,
                }
                self._save_master_profile(prof_new)
                out.update(
                    {
                        "user_name": user_name,
                        "vip_level": vip_level,
                        "vip_expire": vip_expire,
                        "vip_expire_text": vip_expire_text,
                        "vip_active": vip_active,
                        "space_total": total,
                        "space_used": used,
                        "space_remain": remain,
                        "profile_at": now_ts,
                    }
                )
            except Exception as exc:
                self.log.info("[hub115-web] 查询主账号空间/VIP信息失败（忽略）: %s", exc)
        except Exception as exc:
            out["live_checked"] = True
            out["live_ok"] = False
            out["live_error"] = f"{COOKIE_UNCONFIRMED}：{exc}" if login_unconfirmed(exc) else str(exc)
        finally:
            gate.close()
        if out.get("live_ok") and hasattr(self, "drive"):
            # 缓存根治：同一 uid 重新验证只重建客户端，绝不清空内存树 / 注册表 / 目录大小；uid 变化才全量清空
            self.drive.reset(uid=live_uid or None)
        return out

    def save_master_cookie(
        self,
        *,
        role: str = "work",
        cookie_str: str = "",
        session_id: str = "",
        login_app: str = "",
    ) -> dict[str, Any]:
        """校验并原子写入主账号工作 Cookie 或续登母 Cookie（0600 权限），自动签发 OpenAPI 并通知反代热刷新。"""
        r_norm = str(role or "work").strip().lower()
        if r_norm not in ("work", "auth"):
            raise ValueError(f"非法角色: {role!r}（仅支持 work / auth）")
        ck = str(cookie_str or "").strip()
        app_hint = str(login_app or "").strip()
        if session_id:
            ck, app_hint = self.accounts.qr.peek_cookie(session_id, owner_scope="master")
        if not ck or "UID=" not in ck or "CID=" not in ck or "SEID=" not in ck:
            raise ValueError("Cookie 格式不完整，必须包含 UID / CID / SEID")

        work_p, auth_p, open_p = self._master_paths()
        if r_norm == "auth" and auth_p is None:
            raise ValueError("当前配置已显式禁用续登母 Cookie（account.auth_cookie_path=false）")

        cc = NativeCookieClient(ck, timeout=15.0)
        uid_int, _uk = cc.verify_cookie_live()
        uid_s = str(uid_int)
        meta_uid, ssoent, parsed_app = parse_cookie_meta(ck)
        eff_uid = uid_s or (meta_uid or "")
        eff_app = parsed_app or app_hint or ssoent or "cookie"

        # 1. 防止大小号混用：若该 115 UID 已在小号池/中转号中存在，拒绝设为大号
        uid_hash = self.vault.hash_lookup(eff_uid)
        conn = connect(self.cfg.db_path, readonly=True) if self.cfg.db_path.is_file() else None
        if conn is not None:
            try:
                dup = conn.execute(
                    "SELECT id, name, kind FROM accounts WHERE uid_hash = ? LIMIT 1",
                    (uid_hash,),
                ).fetchone()
                if dup is not None:
                    raise ValueError(
                        f"安全拦截：该 115 账号（{mask_uid(eff_uid)}）已作为「{dup['name']}」({dup['kind']}) 存在，"
                        "请将冷库大号与播放小号分开登录，避免互相触发风控"
                    )
            finally:
                conn.close()

        prev_work = self._inspect_cookie_file(work_p)
        if r_norm == "auth":
            if prev_work.get("configured"):
                if prev_work.get("uid") and eff_uid and prev_work["uid"] != eff_uid:
                    raise ValueError("续登母 Cookie 必须与当前主账号属于同一个 115 账号（UID 不一致）")
                if prev_work.get("ssoent") and ssoent and prev_work["ssoent"].upper() == ssoent.upper():
                    raise ValueError(
                        f"续登母 Cookie 与主账号工作端使用了相同设备端（{eff_app}），会被 115 互踢！请选择其他设备端扫码（如 iPad / 鸿蒙）"
                    )
            assert auth_p is not None
            write_cookie_atomic(auth_p, ck)
            if session_id:
                self.accounts.qr.discard(session_id)
            self.log.info("[hub115-web] 已通过网页保存主账号续登母 Cookie: uid=%s app=%s -> %s", mask_uid(eff_uid), eff_app, auth_p)
            return self.master_status(live=False)

        # role == "work"：若切换了不同的主账号 UID，先移除旧 OpenAPI token 再重新免扫码签发
        if prev_work.get("configured") and prev_work.get("uid") and eff_uid and prev_work["uid"] != eff_uid:
            for old_f in (open_p, self._master_profile_path()):
                try:
                    old_f.unlink(missing_ok=True)
                except OSError:
                    pass
        write_cookie_atomic(work_p, ck)
        if session_id:
            self.accounts.qr.discard(session_id)
        self.log.info("[hub115-web] 已通过网页保存主账号 Cookie: uid=%s app=%s -> %s", mask_uid(eff_uid), eff_app, work_p)
        if hasattr(self, "drive"):
            # uid 未变（如同账号换设备端重新扫码）只重建客户端；切换到不同账号才清空全部内存缓存
            self.drive.reset(uid=eff_uid or None)
        st = self.master_status(live=True)
        self.notify_proxy_reload(reset_master=True)
        return st

    def _all_groups(self) -> list[str]:
        seen = list(MAPPING_GROUPS)
        for m in self.cfg.mappings:
            if m.effective_group not in seen:
                seen.append(m.effective_group)
        return seen

    # ------------------------------------------------------------ Emby 媒体库视图聚合（16:9 海报墙）
    def _subtree_stats(
        self, summary: Optional[dict[str, Any]], name: str, subtrees: tuple[tuple[str, ...], ...]
    ) -> list[dict[str, Any]]:
        """分目录统计挂在当次 DB 汇总上，随汇总一起过期、一起失效。"""
        if summary is None:
            return [{} for _ in subtrees]
        cache = summary.setdefault("_subtree_stats", {})
        if (name, subtrees) not in cache:
            conn = connect(self.cfg.db_path, readonly=True)
            try:
                cache[name, subtrees] = get_subtree_stats(conn, name, subtrees)
            finally:
                conn.close()
        return cache[name, subtrees]

    def list_emby_libraries_view(self, *, force: bool = False) -> dict[str, Any]:
        """拉取 Emby 全部媒体库，并与 hub115 映射按目录前缀自动聚合关联。"""
        summary = self.db_summary(force=force)
        maps = self.mapping_views(summary)
        emby_libs = self.emby.list_libraries()
        if not emby_libs:
            return {
                "ok": True,
                "has_emby_api_key": bool(self.emby.emby_api_key),
                "libraries": [],
                "unmatched_mappings": maps,
            }

        lib_buckets: list[list[dict[str, Any]]] = [[] for _ in emby_libs]
        lib_norm_locs: list[list[str]] = [[_norm_dir_path(p) for p in lb.get("locations") or [] if _norm_dir_path(p)] for lb in emby_libs]
        unmatched: list[dict[str, Any]] = []
        partial: dict[str, list[tuple[int, list[str]]]] = {}  # 映射名 -> [(库下标, 库在映射内的子目录)]

        for m in maps:
            hits: dict[int, list[str]] = {}
            # 优先按 Emby 侧目录认；一个库都对不上时才退回 hub115 侧目录
            for raw_p in (m.get("emby_root") or "", m.get("local_root") or ""):
                root = _norm_dir_path(raw_p)
                if not root:
                    continue
                for idx, locs in enumerate(lib_norm_locs):
                    if any(_dir_rel(loc, root) is not None for loc in locs):
                        hits[idx] = []  # 库目录覆盖整个映射
                    elif subs := [sub for loc in locs if (sub := _dir_rel(root, loc)) is not None]:
                        hits[idx] = subs
                if hits:
                    break
            for idx, subs in hits.items():
                if subs:
                    partial.setdefault(m["name"], []).append((idx, subs))
                lib_buckets[idx].append(m)
            if not hits:
                unmatched.append(m)

        # 库只占映射的一部分时，该库看到的数字只统计自己目录下的文件
        for name, parts in partial.items():
            stats = self._subtree_stats(summary, name, tuple(tuple(subs) for _, subs in parts))
            for (idx, _), st in zip(parts, stats):
                lib_buckets[idx] = [
                    {**m, "partial": True, "db": m["db"] and {**m["db"], **st}} if m["name"] == name else m
                    for m in lib_buckets[idx]
                ]

        libraries: list[dict[str, Any]] = []
        for idx, lb in enumerate(emby_libs):
            ms = lib_buckets[idx]
            videos = bytes_tot = synced = legacy = subs = 0
            for m in ms:
                db = m.get("db") or {}
                v = db.get("videos") or {}
                bs = v.get("by_state") or {}
                videos += int(v.get("total") or 0)
                bytes_tot += int(v.get("bytes") or 0)
                synced += int(bs.get("synced") or 0)
                legacy += int(bs.get("legacy") or 0)
                subs += int((db.get("subtitles") or {}).get("total") or 0)
            enabled_ms = [m for m in ms if m.get("enabled")]
            ctype = str(lb.get("collection_type") or "").lower()
            libraries.append(
                {
                    "id": lb["id"],
                    "image_id": lb.get("image_id") or lb["id"],
                    "name": lb["name"],
                    "collection_type": ctype,
                    "type_label": _LIB_TYPE_LABELS.get(ctype, "混合内容"),
                    "locations": lb.get("locations") or [],
                    "refresh_status": lb.get("refresh_status") or "",
                    # 合集、播放列表以及没有任何目录的系统库不算本地硬盘媒体库
                    "kind": "hub115" if ms else "system" if ctype in ("boxsets", "playlists") or not lib_norm_locs[idx] else "local",
                    "mappings": ms,
                    "mapping_count": len(ms),
                    "enabled_count": len(enabled_ms),
                    "mapping_names": [m["name"] for m in ms],
                    "enabled_mapping_names": [m["name"] for m in enabled_ms],
                    "has_daily": any(m.get("effective_group") == "daily" for m in ms),
                    "stats": {
                        "videos": videos,
                        "bytes": bytes_tot,
                        "synced": synced,
                        "legacy": legacy,
                        "subtitles": subs,
                        "sha1_pct": int(round((synced * 100.0) / videos)) if videos else 0,
                    },
                }
            )
        return {
            "ok": True,
            "has_emby_api_key": bool(self.emby.emby_api_key),
            "libraries": libraries,
            "unmatched_mappings": unmatched,
        }

    def get_emby_library_image_bytes(self, item_id: str, *, name: str = "", ctype: str = "") -> tuple[bytes, str, bool]:
        got = self.emby.get_library_image(item_id, max_width=640)
        if got is not None:
            return got[0], got[1], True
        return _fallback_library_svg(name, ctype), "image/svg+xml; charset=utf-8", False

    def refresh_emby_library(self, item_id: str) -> dict[str, Any]:
        self.emby.refresh_library(item_id)
        self.log.info("[hub115-web] 已触发 Emby 单个媒体库扫描 item_id=%s", item_id)
        return {"ok": True, "item_id": item_id}

    # ------------------------------------------------------------ 8116 播放代理协同 + Phase 2 管理
    def proxy_base(self) -> str:
        if self.cfg.proxy.proxy_url:
            return self.cfg.proxy.proxy_url
        return f"http://127.0.0.1:{self.cfg.proxy.port}"

    def proxy_req(self, path: str, *, method: str = "GET", body: Optional[dict[str, Any]] = None) -> tuple[Optional[dict[str, Any]], str]:
        url = self.proxy_base() + path
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        hdrs = {
            "User-Agent": f"hub115-web/{__version__}",
            "X-Hub115-Internal": self.vault.internal_token,
        }
        if data is not None:
            hdrs["Content-Type"] = "application/json"
        try:
            req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
            with urllib.request.urlopen(req, timeout=3.0) as resp:
                return json.loads(resp.read().decode("utf-8")), ""
        except urllib.error.HTTPError as exc:
            return None, f"HTTP {exc.code}"
        except Exception as exc:
            return None, f"{type(exc).__name__}: {exc}"

    def notify_proxy_reload(self, *, evict_account_id: Optional[int] = None, reset_master: bool = False) -> None:
        payload: dict[str, Any] = {}
        if evict_account_id is not None:
            payload["evict_account_id"] = int(evict_account_id)
        if reset_master:
            payload["reset_master"] = True
        try:
            self.proxy_req("/_internal/reload", method="POST", body=payload)
        except Exception:
            pass

    def proxy_dashboard(self) -> dict[str, Any]:
        st, err = self.proxy_req("/_internal/status")
        cache_d, _ = self.proxy_req("/_internal/cache") if st else (None, "")
        sess_d, _ = self.proxy_req("/_internal/sessions") if st else (None, "")
        # 从 SQLite play_events 聚合过去 24h 大号承压比
        since = int(time.time()) - 86400
        tier_counts: dict[str, int] = {}
        recent_db: list[dict[str, Any]] = []
        if self.cfg.db_path.is_file():
            conn = connect(self.cfg.db_path, readonly=True)
            try:
                for r in conn.execute(
                    "SELECT tier, COUNT(*) AS cnt FROM play_events WHERE ts >= ? AND status = 302 GROUP BY tier",
                    (since,),
                ).fetchall():
                    tier_counts[str(r["tier"] or "")] = int(r["cnt"])
                recent_db = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT ts, emby_user_name, account_name, tier, name, client_type, ip, status, ms, detail "
                        "FROM play_events ORDER BY id DESC LIMIT 80"
                    ).fetchall()
                ]
            finally:
                conn.close()
            if recent_db:
                reg_map_pb = self.ipgeo.resolve_many((str(r.get("ip") or "") for r in recent_db if r.get("ip")), wait_budget=0.5)
                for r in recent_db:
                    ip_v = str(r.get("ip") or "")
                    r["region"] = reg_map_pb.get(ip_v, "") if ip_v else ""
        master_hits = tier_counts.get("O2T", 0) + tier_counts.get("O2R+R2T", 0) + tier_counts.get("MASTER", 0)
        total_302 = sum(tier_counts.values())
        return {
            "online": st is not None,
            "error": err,
            "base": self.proxy_base(),
            "port": self.cfg.proxy.port,
            "status": st,
            "cache": cache_d or {"links": [], "negative": []},
            "sessions": (sess_d or {}).get("sessions", []),
            "tier_counts_24h": tier_counts,
            "master_pressure_pct": round((master_hits * 100.0) / total_302, 1) if total_302 else 0.0,
            "recent_events": recent_db,
        }

    def list_emby_users_view(self) -> dict[str, Any]:
        sess_d, _ = self.proxy_req("/_internal/sessions")
        online_map: dict[str, int] = {}
        for s in (sess_d or {}).get("sessions", []) or []:
            suid = str(s.get("emby_user_id") or "").strip()
            if suid:
                online_map[suid] = online_map.get(suid, 0) + 1

        conn = connect(self.cfg.db_path, readonly=True)
        try:
            now_ts = int(time.time())
            since_24h = now_ts - 86400
            since_30d = now_ts - 30 * 86400
            rows = conn.execute(
                "SELECT u.*, "
                "a.id AS own_acc_id, a.uid_masked AS own_uid_masked, a.state AS own_state, "
                "a.cache_dir_path AS own_cache_dir, a.space_total AS own_space_total, a.space_used AS own_space_used, "
                "pa.name AS assigned_name, pa.uid_masked AS assigned_uid_masked, "
                "(SELECT COUNT(*) FROM play_events p WHERE p.emby_user_id = u.emby_user_id AND p.ts >= ? AND p.tier IN ('O2T','R2T','O2R+R2T') AND p.status = 302) AS today_xfers, "
                "(SELECT COUNT(*) FROM play_events p WHERE p.emby_user_id = u.emby_user_id AND p.ts >= ? AND p.status = 302) AS today_plays, "
                "(SELECT COUNT(*) FROM play_events p WHERE p.emby_user_id = u.emby_user_id AND p.ts >= ? AND p.status = 302) AS month_plays, "
                "(SELECT COUNT(*) FROM play_events p WHERE p.emby_user_id = u.emby_user_id AND p.status = 302) AS total_plays, "
                "(SELECT COUNT(DISTINCT p.ip) FROM play_events p WHERE p.emby_user_id = u.emby_user_id AND p.ip != '' AND p.status = 302) AS distinct_ips, "
                "(SELECT p.ts FROM play_events p WHERE p.emby_user_id = u.emby_user_id AND p.status = 302 ORDER BY p.id DESC LIMIT 1) AS last_play_ts, "
                "(SELECT p.ip FROM play_events p WHERE p.emby_user_id = u.emby_user_id AND p.status = 302 ORDER BY p.id DESC LIMIT 1) AS last_ip, "
                "(SELECT p.client_type FROM play_events p WHERE p.emby_user_id = u.emby_user_id AND p.status = 302 ORDER BY p.id DESC LIMIT 1) AS last_client "
                "FROM emby_users u "
                "LEFT JOIN accounts a ON a.kind = 'user' AND a.owner_emby_user_id = u.emby_user_id "
                "LEFT JOIN accounts pa ON pa.id = u.assigned_account_id "
                "ORDER BY u.name COLLATE NOCASE",
                (since_24h, since_24h, since_30d),
            ).fetchall()
            raw_ips = [str(r["last_ip"] or "") for r in rows if r["last_ip"]]
            reg_map = self.ipgeo.resolve_many(raw_ips, wait_budget=0.8) if raw_ips else {}
            users: list[dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                uid = str(d["emby_user_id"])
                d["online_streams"] = int(online_map.get(uid, 0))
                d["online"] = d["online_streams"] > 0
                lip = str(d.get("last_ip") or "")
                d["last_region"] = reg_map.get(lip, _ip_region_hint(lip)) if lip else ""
                users.append(d)
        finally:
            conn.close()
        return {
            "ok": True,
            "users": users,
            "online_count": sum(1 for u in users if u["online"]),
            "has_emby_api_key": bool(self.emby.emby_api_key),
            "template_emby_user_id": self.cfg.proxy.template_emby_user_id,
            "default_user_mode": self.cfg.proxy.default_user_mode,
            "daily_transfer_limit": self.cfg.proxy.daily_transfer_limit,
            "allow_transcode_strm": self.cfg.proxy.allow_transcode_strm,
            "external_emby_url": self.cfg.proxy.external_emby_url,
            "proxy_port": self.cfg.proxy.port,
            "pool_accounts": self.accounts.public_account_list(kinds=("pool",)),
        }

    def get_emby_user_detail(self, uid: str, *, limit: int = 20, offset: int = 0) -> dict[str, Any]:
        uid_s = str(uid or "").strip()
        if not uid_s:
            raise ValueError("缺少用户 ID")
        lim = max(1, min(int(limit or 20), 200))
        off = max(0, int(offset or 0))
        conn = connect(self.cfg.db_path, readonly=True)
        try:
            urow = conn.execute(
                "SELECT u.*, a.uid_masked AS own_uid_masked, a.state AS own_state, "
                "pa.name AS assigned_name, pa.uid_masked AS assigned_uid_masked "
                "FROM emby_users u "
                "LEFT JOIN accounts a ON a.kind = 'user' AND a.owner_emby_user_id = u.emby_user_id "
                "LEFT JOIN accounts pa ON pa.id = u.assigned_account_id "
                "WHERE u.emby_user_id = ?",
                (uid_s,),
            ).fetchone()
            if urow is None:
                raise ValueError("未找到该用户")
            total = int(
                conn.execute(
                    "SELECT COUNT(*) FROM play_events WHERE emby_user_id = ?",
                    (uid_s,),
                ).fetchone()[0]
            )
            hist_rows = conn.execute(
                "SELECT id, ts, account_name, tier, name, client_type, ip, status, ms, detail "
                "FROM play_events WHERE emby_user_id = ? ORDER BY id DESC LIMIT ? OFFSET ?",
                (uid_s, lim, off),
            ).fetchall()
            hist_ips = [str(r["ip"] or "") for r in hist_rows if r["ip"]]
            ip_rows = conn.execute(
                "SELECT ip, client_type, MAX(ts) AS last_ts, COUNT(*) AS cnt "
                "FROM play_events WHERE emby_user_id = ? AND ip != '' "
                "GROUP BY ip, client_type ORDER BY last_ts DESC LIMIT 100",
                (uid_s,),
            ).fetchall()
            stat_ips = [str(r["ip"] or "") for r in ip_rows if r["ip"]]
            det_reg_map = self.ipgeo.resolve_many((*hist_ips, *stat_ips), wait_budget=0.8) if (hist_ips or stat_ips) else {}

            history = []
            for r in hist_rows:
                it = dict(r)
                ip_v = str(it.get("ip") or "")
                it["region"] = det_reg_map.get(ip_v, _ip_region_hint(ip_v)) if ip_v else ""
                history.append(it)

            ip_stats = [
                {
                    "ip": str(r["ip"]),
                    "region": det_reg_map.get(str(r["ip"]), _ip_region_hint(str(r["ip"]))),
                    "client_type": str(r["client_type"] or "其他"),
                    "last_ts": int(r["last_ts"] or 0),
                    "count": int(r["cnt"] or 0),
                }
                for r in ip_rows
            ]
        finally:
            conn.close()
        return {
            "ok": True,
            "user": dict(urow),
            "history": {
                "total": total,
                "offset": off,
                "limit": lim,
                "has_more": (off + len(history)) < total,
                "items": history,
            },
            "ip_stats": ip_stats,
        }

    def clear_emby_user_history(self, uid: str) -> int:
        uid_s = str(uid or "").strip()
        if not uid_s:
            raise ValueError("缺少用户 ID")
        conn = connect(self.cfg.db_path, readonly=False)
        try:
            with transaction(conn):
                cur = conn.execute("DELETE FROM play_events WHERE emby_user_id = ?", (uid_s,))
                return int(cur.rowcount or 0)
        finally:
            conn.close()

    def toggle_emby_user(self, uid: str, enabled: bool) -> dict[str, Any]:
        uid_s = str(uid or "").strip()
        if not uid_s:
            raise ValueError("缺少用户 ID")
        conn = connect(self.cfg.db_path, readonly=False)
        try:
            with transaction(conn):
                conn.execute(
                    "UPDATE emby_users SET enabled = ?, updated_at = ? WHERE emby_user_id = ?",
                    (1 if enabled else 0, utc_now_iso(), uid_s),
                )
        finally:
            conn.close()
        return {"ok": True, "emby_user_id": uid_s, "enabled": bool(enabled)}

    def get_emby_user_avatar_bytes(self, uid: str) -> tuple[bytes, str, bool]:
        """返回 (bytes, content_type, is_custom)；若 Emby 未设置头像则自动生成精美 SVG 首字母头像。"""
        uid_s = str(uid or "").strip()
        got = self.emby.get_user_avatar(uid_s)
        if got is not None:
            return got[0], got[1], True
        uname = ""
        if self.cfg.db_path.is_file():
            conn = connect(self.cfg.db_path, readonly=True)
            try:
                row = conn.execute("SELECT name FROM emby_users WHERE emby_user_id = ?", (uid_s,)).fetchone()
                if row:
                    uname = str(row["name"] or "")
            finally:
                conn.close()
        return _fallback_avatar_svg(uname, uid_s), "image/svg+xml; charset=utf-8", False

    def upload_emby_user_avatar(self, uid: str, data_url: str) -> dict[str, Any]:
        raw_s = str(data_url or "").strip()
        if not raw_s.startswith("data:") or ";base64," not in raw_s:
            raise ValueError("请上传有效的图片文件")
        meta, b64_part = raw_s.split(";base64,", 1)
        ctype = meta[5:].strip().lower() or "image/jpeg"
        try:
            img_bytes = base64.b64decode(b64_part, validate=True)
        except Exception as exc:
            raise ValueError("图片 Base64 解码失败") from exc
        self.emby.upload_user_avatar(uid, img_bytes, ctype)
        return {"ok": True, "ts": int(time.time())}

    def delete_emby_user_avatar(self, uid: str) -> dict[str, Any]:
        self.emby.delete_user_avatar(uid)
        return {"ok": True, "ts": int(time.time())}

    def create_emby_user_and_policy(self, body: dict[str, Any]) -> dict[str, Any]:
        """一键在 Emby 创建用户（可选继承模板用户权限/配置）并写入 hub115 播放策略。"""
        name = str(body.get("name") or "").strip()
        password = str(body.get("password") or "")
        tpl_id = str(body.get("template_user_id") if body.get("template_user_id") is not None else self.cfg.proxy.template_emby_user_id).strip()
        mode = str(body.get("mode") or self.cfg.proxy.default_user_mode or "pool").strip().lower()
        if mode not in ("own", "assigned", "pool", "master", "local", "deny"):
            raise ValueError(f"非法播放线路: {mode!r}")
        assigned = body.get("assigned_account_id")
        assigned_id = int(assigned) if (mode == "assigned" and assigned not in (None, "", 0, "0")) else None
        max_s = max(1, int(body.get("max_streams") or 3))
        daily = max(0, int(body.get("daily_transfer_limit") if body.get("daily_transfer_limit") is not None else self.cfg.proxy.daily_transfer_limit))
        trans = 1 if body.get("allow_transcode", self.cfg.proxy.allow_transcode_strm) else 0
        exp = str(body.get("expires_at") or "").strip() or None
        note = str(body.get("note") or "").strip()

        created = self.emby.create_emby_user(name, password=password, copy_from_user_id=tpl_id)
        uid = created["id"]
        uname = created["name"]
        now = utc_now_iso()
        conn = connect(self.cfg.db_path, readonly=False)
        try:
            with transaction(conn):
                conn.execute(
                    "INSERT INTO emby_users("
                    "emby_user_id, name, mode, assigned_account_id, max_streams, daily_transfer_limit, "
                    "allow_transcode, enabled, expires_at, note, created_at, updated_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?) "
                    "ON CONFLICT(emby_user_id) DO UPDATE SET "
                    "name=excluded.name, mode=excluded.mode, assigned_account_id=excluded.assigned_account_id, "
                    "max_streams=excluded.max_streams, daily_transfer_limit=excluded.daily_transfer_limit, "
                    "allow_transcode=excluded.allow_transcode, enabled=1, expires_at=excluded.expires_at, "
                    "note=excluded.note, updated_at=excluded.updated_at",
                    (uid, uname, mode, assigned_id, max_s, daily, trans, exp, note, now, now),
                )
        finally:
            conn.close()

        invite_info: Optional[dict[str, Any]] = None
        if mode == "own" and bool(body.get("gen_invite")):
            invite_info = self.create_invite(
                {
                    "max_uses": 1,
                    "expires_hours": int(body.get("invite_hours") or 72),
                    "bind_emby_user_id": uid,
                    "note": f"开号自动生成 ({uname})",
                }
            )

        self.log.info("[hub115-web] 已创建 Emby 用户: %s (%s) mode=%s tpl=%s", uname, uid[:10], mode, created.get("inherited_from") or "无")
        return {
            "ok": True,
            "user": {"emby_user_id": uid, "name": uname, "mode": mode, "inherited_from": created.get("inherited_from") or ""},
            "invite": invite_info,
            "external_emby_url": self.cfg.proxy.external_emby_url,
            "proxy_port": self.cfg.proxy.port,
        }

    def reset_emby_user_password(self, uid: str, new_password: str) -> dict[str, Any]:
        self.emby.set_emby_user_password(uid, new_password)
        self.log.info("[hub115-web] 已重置 Emby 用户密码 uid=%s", str(uid)[:10])
        return {"ok": True}

    def delete_emby_user_record(self, uid: str, *, delete_in_emby: bool = False) -> dict[str, Any]:
        uid_s = str(uid or "").strip()
        if not uid_s:
            raise ValueError("缺少用户 ID")
        if delete_in_emby:
            self.emby.delete_emby_user(uid_s)
        # 若该用户绑定过自备 115 账号，同步执行不可逆密码学粉碎
        try:
            self.accounts.unbind_user_account(uid_s)
        except Exception:
            pass
        conn = connect(self.cfg.db_path, readonly=False)
        try:
            with transaction(conn):
                conn.execute("DELETE FROM play_events WHERE emby_user_id = ?", (uid_s,))
                conn.execute("DELETE FROM emby_users WHERE emby_user_id = ?", (uid_s,))
        finally:
            conn.close()
        self.notify_proxy_reload()
        self.log.info("[hub115-web] 已删除用户记录 uid=%s delete_in_emby=%s", uid_s[:10], delete_in_emby)
        return {"ok": True}

    def sync_emby_users(self) -> dict[str, Any]:
        remote = self.emby.list_emby_users()
        now = utc_now_iso()
        added = 0
        updated = 0
        conn = connect(self.cfg.db_path, readonly=False)
        try:
            with transaction(conn):
                for u in remote:
                    uid = u["id"]
                    name = u["name"]
                    cur = conn.execute("SELECT emby_user_id, name FROM emby_users WHERE emby_user_id = ?", (uid,)).fetchone()
                    if cur is None:
                        conn.execute(
                            "INSERT INTO emby_users("
                            "emby_user_id, name, mode, max_streams, daily_transfer_limit, allow_transcode, enabled, created_at, updated_at"
                            ") VALUES (?, ?, ?, 3, ?, ?, ?, ?, ?)",
                            (
                                uid,
                                name,
                                self.cfg.proxy.default_user_mode,
                                self.cfg.proxy.daily_transfer_limit,
                                1 if self.cfg.proxy.allow_transcode_strm else 0,
                                0 if u["is_disabled"] else 1,
                                now,
                                now,
                            ),
                        )
                        added += 1
                    else:
                        conn.execute(
                            "UPDATE emby_users SET name = ?, updated_at = ? WHERE emby_user_id = ?",
                            (name, now, uid),
                        )
                        updated += 1
        finally:
            conn.close()
        return {"ok": True, "total": len(remote), "added": added, "updated": updated}

    def save_emby_users(self, items: list[dict[str, Any]]) -> dict[str, Any]:
        now = utc_now_iso()
        conn = connect(self.cfg.db_path, readonly=False)
        try:
            with transaction(conn):
                for it in items:
                    uid = str(it.get("emby_user_id") or "").strip()
                    if not uid:
                        continue
                    mode = str(it.get("mode") or "pool").strip().lower()
                    if mode not in ("own", "assigned", "pool", "master", "local", "deny"):
                        raise ValueError(f"非法用户模式: {mode!r}")
                    assigned = it.get("assigned_account_id")
                    assigned_id = int(assigned) if assigned not in (None, "", 0, "0") else None
                    max_s = max(1, int(it.get("max_streams") or 3))
                    daily = max(0, int(it.get("daily_transfer_limit") if it.get("daily_transfer_limit") is not None else 200))
                    trans = 1 if it.get("allow_transcode") else 0
                    enabled = 1 if it.get("enabled", True) else 0
                    exp = str(it.get("expires_at") or "").strip() or None
                    note = str(it.get("note") or "").strip()
                    conn.execute(
                        "UPDATE emby_users SET mode=?, assigned_account_id=?, max_streams=?, daily_transfer_limit=?, "
                        "allow_transcode=?, enabled=?, expires_at=?, note=?, updated_at=? WHERE emby_user_id=?",
                        (mode, assigned_id, max_s, daily, trans, enabled, exp, note, now, uid),
                    )
        finally:
            conn.close()
        return {"ok": True, "updated": len(items)}

    def list_ua_bans(self) -> list[dict[str, Any]]:
        conn = connect(self.cfg.db_path, readonly=True)
        try:
            rows = conn.execute(
                "SELECT id, emby_user_id, ua_pattern, reason, created_at FROM ua_bans ORDER BY id DESC"
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def add_ua_ban(self, pattern: str, *, reason: str = "", emby_user_id: str = "") -> dict[str, Any]:
        pat = str(pattern or "").strip()
        if not pat:
            raise ValueError("UA 关键词不能为空")
        now = utc_now_iso()
        conn = connect(self.cfg.db_path, readonly=False)
        try:
            ex = conn.execute(
                "SELECT id FROM ua_bans WHERE LOWER(ua_pattern) = LOWER(?) AND emby_user_id = ?",
                (pat, str(emby_user_id or "").strip()),
            ).fetchone()
            if ex is not None:
                return {"id": int(ex["id"]), "ua_pattern": pat, "existed": True}
            with transaction(conn):
                cur = conn.execute(
                    "INSERT INTO ua_bans(emby_user_id, ua_pattern, reason, created_at) VALUES (?, ?, ?, ?)",
                    (str(emby_user_id or "").strip(), pat, str(reason or "").strip(), now),
                )
                bid = int(cur.lastrowid)
        finally:
            conn.close()
        self.notify_proxy_reload()
        return {"id": bid, "ua_pattern": pat, "existed": False}

    def delete_ua_ban(self, ban_id: int) -> bool:
        conn = connect(self.cfg.db_path, readonly=False)
        try:
            with transaction(conn):
                cur = conn.execute("DELETE FROM ua_bans WHERE id = ?", (int(ban_id),))
                ok = (cur.rowcount or 0) > 0
        finally:
            conn.close()
        if ok:
            self.notify_proxy_reload()
        return ok

    def dashboard_stats(self, rng: str = "24h") -> dict[str, Any]:
        """控制台可视化聚合（NextEmby 风格：承压圆环 / 三类成功率 / 主机监控 / 活跃时间线 / UA 统计与封禁）。"""
        rng_k = str(rng or "24h").strip().lower()
        if rng_k not in ("24h", "7d", "30d"):
            rng_k = "24h"
        hours = 24 if rng_k == "24h" else (168 if rng_k == "7d" else 720)
        now_ts = int(time.time())
        since = now_ts - hours * 3600

        sys_snap = self.sysmon.sample()
        proxy_st, proxy_err = self.proxy_req("/_internal/status")
        bans = self.list_ua_bans()
        ban_by_pat = {str(b["ua_pattern"]).strip().lower(): int(b["id"]) for b in bans if not b.get("emby_user_id")}

        xfer_ok = xfer_fail = 0
        direct_ok = direct_fail = 0
        probe_ok = probe_fail = 0
        master_hits = 0
        ua_play_map: dict[str, dict[str, Any]] = {}
        buckets: dict[int, int] = {}

        if self.cfg.db_path.is_file():
            conn = connect(self.cfg.db_path, readonly=True)
            try:
                rows = conn.execute(
                    "SELECT ts, emby_user_id, tier, client_type, ua, status FROM play_events WHERE ts >= ?",
                    (since,),
                ).fetchall()
                acc_active = int(
                    conn.execute("SELECT COUNT(*) FROM accounts WHERE kind IN ('pool','relay') AND enabled=1 AND state='active'").fetchone()[0]
                )
                acc_total = int(
                    conn.execute("SELECT COUNT(*) FROM accounts WHERE kind IN ('pool','relay')").fetchone()[0]
                )
                user_total = int(conn.execute("SELECT COUNT(*) FROM emby_users").fetchone()[0])
            finally:
                conn.close()
        else:
            rows = []
            acc_active = acc_total = user_total = 0

        for r in rows:
            ts = int(r["ts"] or 0)
            tier = str(r["tier"] or "")
            st = int(r["status"] or 0)
            ok = st == 302
            ct = str(r["client_type"] or "其他")
            uid = str(r["emby_user_id"] or "")
            if tier in ("O2T", "R2T", "O2R+R2T"):
                if ok:
                    xfer_ok += 1
                else:
                    xfer_fail += 1
            if tier in ("PROBE", "HIT"):
                if ok:
                    probe_ok += 1
                else:
                    probe_fail += 1
            if ok:
                direct_ok += 1
                if tier in ("O2T", "O2R+R2T", "MASTER"):
                    master_hits += 1
            elif tier != "LOCAL":
                direct_fail += 1

            if rng_k == "24h":
                bk = (ts // 3600) * 3600
            else:
                dt_l = datetime.fromtimestamp(ts)
                bk = int(datetime(dt_l.year, dt_l.month, dt_l.day).timestamp())
            if ok:
                buckets[bk] = buckets.get(bk, 0) + 1

            ent = ua_play_map.setdefault(ct, {"client": ct, "count": 0, "users": set(), "raw_sample": ""})
            ent["count"] += 1
            if uid:
                ent["users"].add(uid)
            if not ent["raw_sample"] and r["ua"]:
                ent["raw_sample"] = str(r["ua"]).split("/", 1)[0][:24]

        timeline: list[dict[str, Any]] = []
        if rng_k == "24h":
            cur_h = (now_ts // 3600) * 3600
            for i in range(23, -1, -1):
                h = cur_h - i * 3600
                dt_l = datetime.fromtimestamp(h)
                timeline.append({"label": dt_l.strftime("%H:00"), "plays": buckets.get(h, 0), "mem_mb": round(self.sysmon.mem_for_hour(h), 0)})
        else:
            days = 7 if rng_k == "7d" else 30
            today0 = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
            for i in range(days - 1, -1, -1):
                d0 = today0 - timedelta(days=i)
                bk = int(d0.timestamp())
                timeline.append({"label": f"{d0.month}/{d0.day}", "plays": buckets.get(bk, 0), "mem_mb": round(sys_snap.get("mem_used_mb") or 0.0, 0)})

        def _fmt_ua_list(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
            out = []
            for it in items:
                cl = it["client"]
                bid = ban_by_pat.get(cl.lower())
                out.append({
                    "client": cl,
                    "count": int(it["count"]),
                    "users": int(it.get("users_cnt") or 0),
                    "hint": str(it.get("raw_sample") or ""),
                    "banned": bid is not None,
                    "ban_id": bid,
                })
            out.sort(key=lambda x: x["count"], reverse=True)
            return out[:20]

        ua_play = _fmt_ua_list([
            {"client": k, "count": v["count"], "users_cnt": len(v["users"]), "raw_sample": v["raw_sample"]}
            for k, v in ua_play_map.items()
        ])
        proxy_stats = (proxy_st or {}).get("stats") or {}
        ua_direct_raw = proxy_stats.get("user_agents") or proxy_stats.get("ua") or []
        ua_direct = _fmt_ua_list([
            {
                "client": str(x.get("label") or x.get("client") or "其他"),
                "count": int(x.get("req") or 0),
                "users_cnt": 0,
                "raw_sample": "",
            }
            for x in ua_direct_raw
        ])

        def _rate(ok_n: int, fail_n: int) -> int:
            tot = ok_n + fail_n
            return int(round((ok_n * 100.0) / tot)) if tot else 100

        source_pct = int(round((master_hits * 100.0) / direct_ok)) if direct_ok else 0
        ov_sum = self.db_summary()
        total_videos = sum(int((m.get("videos") or {}).get("total") or 0) for m in (ov_sum or {}).get("mappings", []))

        proxy_standby = (
            proxy_st is None
            and not self.cfg.emby.enabled
            and not self.cfg.emby.api_key
            and not self.cfg.proxy.emby_api_key
            and not self.cfg.mappings
        )
        return {
            "ok": True,
            "range": rng_k,
            "proxy_online": proxy_st is not None,
            "proxy_standby": proxy_standby,
            "proxy_error": "" if proxy_standby else proxy_err,
            "proxy_port": self.cfg.proxy.port,
            "active_sessions": int((proxy_st or {}).get("active_sessions") or 0),
            "cached_links": int((proxy_st or {}).get("cached_links") or 0),
            "source_pct": source_pct,
            "metrics": {
                "transfer": {"ok": xfer_ok, "fail": xfer_fail, "rate": _rate(xfer_ok, xfer_fail)},
                "direct": {"ok": direct_ok, "fail": direct_fail, "rate": _rate(direct_ok, direct_fail)},
                "probe": {"ok": probe_ok, "fail": probe_fail, "rate": _rate(probe_ok, probe_fail)},
            },
            "sys": sys_snap,
            "timeline": timeline,
            "ua_play": ua_play,
            "ua_direct": ua_direct,
            "ua_bans": bans,
            "summary": {
                "videos": total_videos,
                "mappings": len(self.cfg.mappings),
                "acc_active": acc_active,
                "acc_total": acc_total,
                "users": user_total,
            },
            "master": self.master_status(live=False),
            "life": self._life_overview_brief(),
        }

    def list_invites(self) -> list[dict[str, Any]]:
        conn = connect(self.cfg.db_path, readonly=True)
        try:
            rows = conn.execute("SELECT * FROM invites ORDER BY id DESC LIMIT 200").fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                try:
                    used_by = json.loads(r["used_by_json"] or "[]")
                except Exception:
                    used_by = []
                out.append(
                    {
                        "id": int(r["id"]),
                        "token_prefix": str(r["token_prefix"]),
                        "max_uses": int(r["max_uses"]),
                        "used": int(r["used"]),
                        "expires_at": r["expires_at"],
                        "bind_emby_user_id": str(r["bind_emby_user_id"] or ""),
                        "bind_emby_name": str(r["bind_emby_name"] or ""),
                        "revoked": bool(r["revoked"]),
                        "note": str(r["note"] or ""),
                        "used_by": used_by,
                        "created_at": str(r["created_at"]),
                    }
                )
            return out
        finally:
            conn.close()

    def create_invite(self, body: dict[str, Any]) -> dict[str, Any]:
        raw_tok = secrets.token_urlsafe(18)
        th = self.vault.hash_lookup(raw_tok)
        max_uses = max(0, int(body.get("max_uses") if body.get("max_uses") is not None else 1))
        exp_hours = int(body.get("expires_hours") if body.get("expires_hours") is not None else 72)
        exp_iso = (
            (datetime.now(timezone.utc) + timedelta(hours=exp_hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
            if exp_hours > 0
            else None
        )
        bind_uid = str(body.get("bind_emby_user_id") or "").strip()
        bind_name = str(body.get("bind_emby_name") or "").strip()
        note = str(body.get("note") or "").strip()
        now = utc_now_iso()
        conn = connect(self.cfg.db_path, readonly=False)
        try:
            if bind_uid and not bind_name:
                r = conn.execute("SELECT name FROM emby_users WHERE emby_user_id = ?", (bind_uid,)).fetchone()
                if r is not None:
                    bind_name = str(r["name"])
            with transaction(conn):
                cur = conn.execute(
                    "INSERT INTO invites("
                    "token_hash, token_prefix, max_uses, used, expires_at, bind_emby_user_id, bind_emby_name, revoked, note, created_at, updated_at"
                    ") VALUES (?, ?, ?, 0, ?, ?, ?, 0, ?, ?, ?)",
                    (th, raw_tok[:8] + "…", max_uses, exp_iso, bind_uid, bind_name, note, now, now),
                )
                inv_id = int(cur.lastrowid)
        finally:
            conn.close()
        ext_base = self.cfg.proxy.external_emby_url.rstrip("/")
        path_only = f"/hub/invite/{raw_tok}"
        return {
            "ok": True,
            "id": inv_id,
            "token": raw_tok,
            "invite_path": path_only,
            "invite_url": (ext_base + path_only) if ext_base else path_only,
            "proxy_port": self.cfg.proxy.port,
            "expires_at": exp_iso,
        }

    def revoke_invite(self, invite_id: int) -> None:
        conn = connect(self.cfg.db_path, readonly=False)
        try:
            with transaction(conn):
                conn.execute("UPDATE invites SET revoked = 1, updated_at = ? WHERE id = ?", (utc_now_iso(), int(invite_id)))
        finally:
            conn.close()

    # ------------------------------------------------------------ 网关
    def gateway_base(self) -> str:
        if self.cfg.web.gateway_url:
            return self.cfg.web.gateway_url
        host = self.cfg.gateway.host
        if host in ("0.0.0.0", "::", ""):
            host = "127.0.0.1"
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        return f"http://{host}:{self.cfg.gateway.port}"

    def _gw_get(self, path: str) -> tuple[Optional[dict[str, Any]], str]:
        url = self.gateway_base() + path
        try:
            req = urllib.request.Request(url, headers={"User-Agent": f"hub115-web/{__version__}"})
            with urllib.request.urlopen(req, timeout=3.0) as resp:
                return json.loads(resp.read().decode("utf-8")), ""
        except urllib.error.HTTPError as exc:
            return None, f"HTTP {exc.code}"
        except Exception as exc:
            return None, f"{type(exc).__name__}: {exc}"

    def gateway_info(self) -> dict[str, Any]:
        health, err = self._gw_get("/health")
        stats, serr = (None, "")
        if health is not None:
            stats, serr = self._gw_get("/stats")
        summary = None
        try:
            summary = self.db_summary()
        except Exception:
            summary = None
        return {
            "base": self.gateway_base(),
            "online": health is not None,
            "error": err,
            "health": health,
            "stats": stats,
            "stats_error": serr,
            "config": {
                "host": self.cfg.gateway.host,
                "port": self.cfg.gateway.port,
                "link_cache_ttl": self.cfg.gateway.link_cache_ttl,
                "link_cache_max": self.cfg.gateway.link_cache_max,
                "rate": self.cfg.gateway.rate,
                "allow_master_temp_mode": self.cfg.gateway.allow_master_temp_mode,
                "base_url": self.cfg.base_url,
            },
            "workers": (summary or {}).get("workers", []),
            "phase2_pool": (summary or {}).get("phase2_pool", {}),
        }

    # ------------------------------------------------------------ 任务
    def resolve_run_request(self, body: dict[str, Any]) -> TaskSpec:
        scope = str(body.get("scope") or "all")
        names: list[str] = []
        all_names = [m.name for m in self.cfg.mappings]
        if scope == "all":
            enabled = [m.name for m in self.cfg.mappings if m.enabled]
            if not enabled:
                raise ConfigError("没有启用中的映射")
            label = f"全部启用映射 ({len(enabled)})"
        elif scope == "group":
            g = str(body.get("group") or "").strip().lower()
            names = [m.name for m in self.cfg.mappings if m.enabled and m.effective_group == g]
            if not names:
                raise ConfigError(f"分组 {g!r} 下没有启用中的映射")
            label = f"分组: {GROUP_LABELS.get(g, g)} ({len(names)})"
        elif scope == "mappings":
            req = [str(x).strip() for x in (body.get("mappings") or []) if str(x or "").strip()]
            unknown = [x for x in req if x not in all_names]
            if unknown:
                raise ConfigError(f"未知映射: {unknown}")
            if not req:
                raise ConfigError("请至少选择一个映射")
            names = req
            custom_label = str(body.get("label") or "").strip()
            if custom_label:
                label = custom_label[:64]
            elif len(names) == 1:
                m = next(mm for mm in self.cfg.mappings if mm.name == names[0])
                label = f"映射: {m.display_name}"
            else:
                label = f"多选映射 ({len(names)})"
        else:
            raise ConfigError(f"未知范围: {scope!r}")
        apply = bool(body.get("apply", False))
        # 日常热区一键按钮默认强刷云端（体量极小约 1 秒）；其他默认优先命中本地目录树缓存（缓存加速）
        if "force_refresh" in body:
            force_refresh = bool(body.get("force_refresh"))
        else:
            force_refresh = (scope == "group" and str(body.get("group") or "").strip().lower() == "daily")
        return TaskSpec(
            label=("" if apply else "[预览] ") + label,
            trigger="manual",
            mappings=names,
            apply=apply,
            subs=bool(body.get("subs", True)),
            emby=bool(body.get("emby", True)),
            adopt=bool(body.get("adopt", False)),
            force_delete=bool(body.get("force_delete", False)),
            force_refresh=force_refresh,
            verbose=bool(body.get("verbose", False)),
        )


class _Server(http.server.ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 128

    def __init__(self, server_address: Any, RequestHandlerClass: Any) -> None:
        self._conn_sem = threading.BoundedSemaphore(64)
        super().__init__(server_address, RequestHandlerClass)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._conn_sem.acquire(blocking=False):
            try:
                self.shutdown_request(request)
            except Exception:
                pass
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._conn_sem.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._conn_sem.release()


def effective_settings(app: WebApp) -> dict[str, Any]:
    """以已生效配置（含代码默认值）为准输出设置，避免面板把未显式配置的默认开关误存为 false。"""
    cfg = app.cfg
    s, sub, flt, em, gw, px, web = cfg.safety, cfg.subtitles, cfg.filters, cfg.emby, cfg.gateway, cfg.proxy, cfg.web
    try:
        raw_acc = app.store.read_raw().get("account") or {}
    except Exception:
        raw_acc = {}
    return {
        "config_path": str(cfg.config_path),
        "base_url": cfg.base_url,
        "safety": {
            "max_delete_ratio": s.max_delete_ratio,
            "max_delete_count": s.max_delete_count,
            "max_api_calls": s.max_api_calls,
            "adopt_existing_strm": s.adopt_existing_strm,
            "prune_orphan_strm": s.prune_orphan_strm,
            "prune_orphan_mediainfo": s.prune_orphan_mediainfo,
            "preserve_mtime_on_rewrite": s.preserve_mtime_on_rewrite,
            "fsync": s.fsync,
            "owner": s.owner,
            "file_mode": s.file_mode,
            "dir_mode": s.dir_mode,
            "naming_mode": s.naming_mode,
        },
        "subtitles": {
            "enabled": sub.enabled,
            "exts": sorted(sub.exts),
            "match": sub.match,
            "max_size_mb": sub.max_size_mb,
            "max_downloads_per_run": sub.max_downloads_per_run,
        },
        "metadata": {
            "enabled": cfg.metadata.enabled,
            "exts": sorted(cfg.metadata.exts),
            "max_size_mb": cfg.metadata.max_size_mb,
            "max_downloads_per_run": cfg.metadata.max_downloads_per_run,
            "upload_enabled": cfg.metadata.upload_enabled,
            "upload_existing": cfg.metadata.upload_existing,
            "upload_exts": sorted(cfg.metadata.upload_exts),
            "upload_max_size_mb": cfg.metadata.upload_max_size_mb,
            "upload_max_files_per_run": cfg.metadata.upload_max_files_per_run,
            "upload_interval_minutes": cfg.metadata.upload_interval_minutes,
            "upload_stable_seconds": cfg.metadata.upload_stable_seconds,
        },
        "filters": {
            "video_exts": sorted(flt.video_exts),
            "min_video_size_mb": flt.min_video_size_mb,
            "exclude_dir_names": sorted(flt.exclude_dir_names),
            "exclude_regex": [p.pattern for p in flt.exclude_regex],
        },
        "emby": {
            "enabled": em.enabled,
            "url": em.url,
            "api_key": "",
            "api_key_set": bool(em.api_key),
            "timeout": em.timeout,
            "batch_size": em.batch_size,
            "collapse_threshold": em.collapse_threshold,
        },
        "gateway": {
            "host": gw.host,
            "port": gw.port,
            "link_cache_ttl": gw.link_cache_ttl,
            "link_cache_max": gw.link_cache_max,
            "rate": gw.rate,
            "allow_master_temp_mode": gw.allow_master_temp_mode,
        },
        "proxy": {
            "host": px.host,
            "port": px.port,
            "emby_url": px.emby_url,
            "emby_api_key": "",
            "emby_api_key_set": bool(px.emby_api_key),
            "match_base_urls": list(px.match_base_urls),
            "default_user_mode": px.default_user_mode,
            "require_relay": px.require_relay,
            "link_cache_ttl": px.link_cache_ttl,
            "link_cache_max": px.link_cache_max,
            "negative_cache_ttl": px.negative_cache_ttl,
            "account_max_concurrent": px.account_max_concurrent,
            "daily_transfer_limit": px.daily_transfer_limit,
            "per_minute_transfer_limit": px.per_minute_transfer_limit,
            "allow_transcode_strm": px.allow_transcode_strm,
            "portal_enabled": px.portal_enabled,
            "external_emby_url": px.external_emby_url,
            "notice": px.notice,
            "rate": px.rate,
            "default_cache_dir": px.default_cache_dir,
            "default_cache_quota_gb": px.default_cache_quota_gb,
            "template_emby_user_id": px.template_emby_user_id,
        },
        "web": {
            "host": web.host,
            "port": web.port,
            "session_hours": web.session_hours,
            "gateway_url": web.gateway_url,
            "schedules": [
                {
                    "name": sc.name,
                    "cron": sc.cron,
                    "mappings": list(sc.mappings),
                    "groups": list(sc.groups),
                    "enabled": sc.enabled,
                    "subs": sc.subs,
                    "emby": sc.emby,
                }
                for sc in web.schedules
            ],
        },
        "webhook": {
            "enabled": cfg.webhook.enabled,
            "url": "",
            "url_set": bool(cfg.webhook.url),
            # 地址的路径和参数常带令牌，只回显协议与主机
            "url_display": "" if webhook_problem(cfg.webhook) or not cfg.webhook.url else "{0.scheme}://{0.netloc}".format(
                urllib.parse.urlsplit(cfg.webhook.url)
            ),
            "header_name": cfg.webhook.header_name,
            "header_value": "",
            "header_value_set": bool(cfg.webhook.header_value),
        },
        "emby_delete": {
            "enabled": cfg.emby_delete.enabled,
            "token": "",
            "token_set": bool(cfg.emby_delete.token),
            "max_files_per_event": cfg.emby_delete.max_files_per_event,
            "max_files_per_day": cfg.emby_delete.max_files_per_day,
        },
        "telegram": {**telegram_view(cfg.telegram, app.telegram.migrated()), "bot": app.telegram_bot.status()},
        "account": {
            "cookie_path": str(raw_acc.get("cookie_path") or ""),
            "rate": cfg.account.rate,
            "lock_wait_seconds": cfg.account.lock_wait_seconds,
        },
        "backup": app.backup_limits_view(),
        "tidy": {
            "enabled": cfg.tidy.enabled,
            "tmdb_api_key": "",
            "tmdb_api_key_set": bool(cfg.tidy.tmdb_api_key),
            "tmdb_language": cfg.tidy.tmdb_language,
            "douban_api_key": "",
            "douban_api_key_set": bool(cfg.tidy.douban_api_key),
            "use_douban": cfg.tidy.use_douban,
            "proxy": "" if proxy_safe_info(cfg.tidy.proxy).get("auth_set") else proxy_safe_info(cfg.tidy.proxy).get("display", ""),
            "proxy_display": proxy_safe_info(cfg.tidy.proxy).get("display", ""),
            "proxy_auth_set": bool(proxy_safe_info(cfg.tidy.proxy).get("auth_set")),
            "max_workers": cfg.tidy.max_workers,
            "plan_ttl_hours": cfg.tidy.plan_ttl_hours,
            "max_ops_per_job": cfg.tidy.max_ops_per_job,
            "metadb": {
                "mode": cfg.tidy.metadb.mode,
                "external_path": cfg.tidy.metadb.external_path,
                "managed_file": cfg.tidy.metadb.managed_file,
                "writeback": cfg.tidy.metadb.writeback,
                "writeback_min_votes": cfg.tidy.metadb.writeback_min_votes,
                "trust_live_aliases": cfg.tidy.metadb.trust_live_aliases,
                "max_download_mb": cfg.tidy.metadb.max_download_mb,
                "max_uncompressed_mb": cfg.tidy.metadb.max_uncompressed_mb,
            },
            "defaults": {
                "wash_versions": cfg.tidy.defaults.wash_versions,
                "strip_movie_chinese": cfg.tidy.defaults.strip_movie_chinese,
                "keep_subtitles": cfg.tidy.defaults.keep_subtitles,
                "clean_junk": cfg.tidy.defaults.clean_junk,
                "use_name_size_l0": cfg.tidy.defaults.use_name_size_l0,
                "align_movie_year": cfg.tidy.defaults.align_movie_year,
                "sha1_use_std_filename": cfg.tidy.defaults.sha1_use_std_filename,
                "movie_root_name": cfg.tidy.defaults.movie_root_name,
                "concert_root_name": cfg.tidy.defaults.concert_root_name,
                "series_root_name": cfg.tidy.defaults.series_root_name,
            },
        },
    }


def _make_handler(app: WebApp, *, verbose: bool) -> type[http.server.BaseHTTPRequestHandler]:
    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = f"hub115-web/{__version__}"
        timeout = 30.0

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            if verbose:
                # Emby 只能把令牌放在 URL 里，日志去掉该接口的查询串
                line = re.sub(r"(/api/emby/webhook)\?\S*", r"\1?***", format % args)
                app.log.debug("[web] %s - %s", self.address_string(), line)

        # ---------------------------------------------------- 工具
        def _client_ip(self) -> str:
            return str(self.client_address[0] if self.client_address else "")

        def _cookie_token(self) -> str:
            raw = self.headers.get("Cookie") or ""
            for part in raw.split(";"):
                k, _, v = part.strip().partition("=")
                if k == COOKIE_NAME:
                    return v
            return ""

        def _authed(self) -> bool:
            return app.auth.verify_token(self._cookie_token())

        def _common_headers(self) -> None:
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "same-origin")

        def _send_bytes(
            self,
            code: int,
            data: bytes,
            ctype: str,
            *,
            cache: str = "no-store",
            extra: Optional[dict[str, str]] = None,
        ) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", cache)
            self._common_headers()
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        def _json(self, code: int, payload: Any, *, extra: Optional[dict[str, str]] = None) -> None:
            raw = json.dumps(payload, ensure_ascii=False, default=_json_default, separators=(",", ":")).encode("utf-8")
            hdrs = dict(extra or {})
            if len(raw) >= 1024 and "gzip" in (self.headers.get("Accept-Encoding") or "").lower():
                raw = gzip.compress(raw, compresslevel=4)
                hdrs["Content-Encoding"] = "gzip"
                hdrs["Vary"] = "Accept-Encoding"
            self._send_bytes(code, raw, "application/json; charset=utf-8", extra=hdrs)

        def _err(self, code: int, msg: str) -> None:
            self._json(code, {"ok": False, "error": msg})

        def _redirect(self, loc: str) -> None:
            self.send_response(302)
            self.send_header("Location", loc)
            self.send_header("Content-Length", "0")
            self._common_headers()
            self.end_headers()

        def _read_json(self) -> dict[str, Any]:
            te = (self.headers.get("Transfer-Encoding") or "").lower()
            if "chunked" in te:
                self.close_connection = True
                raise ValueError("不支持 chunked 请求体")
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0:
                return {}
            if n > 2 * 1024 * 1024:
                self.close_connection = True
                raise ValueError("请求体过大")
            data = json.loads(self.rfile.read(n).decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("请求体必须为 JSON 对象")
            return data

        def _serve_static(self, rel: str) -> None:
            rel = rel.lstrip("/")
            p = (STATIC_DIR / rel).resolve()
            if STATIC_DIR not in p.parents or not p.is_file():
                self._err(404, "not found")
                return
            ctype = mimetypes.guess_type(str(p))[0] or "application/octet-stream"
            if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
                ctype += "; charset=utf-8"
            cache = "no-cache" if p.suffix == ".html" else "public, max-age=300"
            self._send_bytes(200, p.read_bytes(), ctype, cache=cache)

        # ---------------------------------------------------- 分发
        def do_HEAD(self) -> None:
            self.do_GET()

        def _check_write_auth(self) -> bool:
            if not self._authed():
                self.close_connection = True
                try:
                    n = int(self.headers.get("Content-Length") or 0)
                    if 0 < n <= 4096:
                        self.rfile.read(n)
                except Exception:
                    pass
                self._err(401, "未登录或会话已过期")
                return False
            if self.headers.get("X-Hub115") != "1":
                self.close_connection = True
                self._err(403, "缺少 X-Hub115 请求头")
                return False
            return True

        def do_GET(self) -> None:
            try:
                self._route_get()
            except (BrokenPipeError, ConnectionResetError):
                pass
            except DriveError as exc:
                self._json(exc.status, {"ok": False, "error": str(exc), **exc.extra})
            except RecyclePinError as exc:
                hdrs = {"Retry-After": str(int(exc.extra["retry_after"]))} if (exc.status == 429 and exc.extra.get("retry_after")) else None
                self._json(exc.status, exc.to_payload(), extra=hdrs)
            except GDriveServiceError as exc:
                self._json(exc.status, {"ok": False, "error": str(exc), **exc.extra})
            except CloudRegistryError as exc:
                self._json(exc.status, {"ok": False, "error": str(exc)})
            except (BackupRuleError, LocalBrowseError) as exc:
                self._json(exc.status, {"ok": False, "error": str(exc)})
            except StorageError as exc:
                self._json(exc.status, {"ok": False, "error": str(exc)})
            except P115ExtraError as exc:
                self._json(exc.status, {"ok": False, "error": str(exc)})
            except MediaProbeError as exc:
                self._json(exc.status, {"ok": False, "error": str(exc)})
            except ValueError as exc:
                self._err(400, str(exc))
            except Exception as exc:
                app.log.warning("[hub115-web] GET %s 异常: %s: %s", self.path, type(exc).__name__, exc)
                try:
                    self._err(500, f"{type(exc).__name__}: {exc}")
                except Exception:
                    pass

        def do_POST(self) -> None:
            try:
                self._route_post()
            except (BrokenPipeError, ConnectionResetError):
                pass
            except DriveError as exc:
                self._json(exc.status, {"ok": False, "error": str(exc), **exc.extra})
            except RecyclePinError as exc:
                hdrs = {"Retry-After": str(int(exc.extra["retry_after"]))} if (exc.status == 429 and exc.extra.get("retry_after")) else None
                self._json(exc.status, exc.to_payload(), extra=hdrs)
            except GDriveServiceError as exc:
                self._json(exc.status, {"ok": False, "error": str(exc), **exc.extra})
            except CloudRegistryError as exc:
                self._json(exc.status, {"ok": False, "error": str(exc)})
            except (BackupRuleError, LocalBrowseError) as exc:
                self._json(exc.status, {"ok": False, "error": str(exc)})
            except StorageError as exc:
                self._json(exc.status, {"ok": False, "error": str(exc)})
            except P115ExtraError as exc:
                self._json(exc.status, {"ok": False, "error": str(exc)})
            except MediaProbeError as exc:
                self._json(exc.status, {"ok": False, "error": str(exc)})
            except (GDriveAuthError, GDriveApiError) as exc:
                self._err(400, str(exc))
            except ProxyError as exc:
                self._err(502, str(exc))
            except KeyError as exc:
                self._err(404, str(exc).strip("'\""))
            except ConfigError as exc:
                self._err(400, str(exc))
            except ValueError as exc:
                self._err(400, str(exc))
            except Exception as exc:
                app.log.warning("[hub115-web] POST %s 异常: %s: %s", self.path, type(exc).__name__, exc)
                try:
                    self._err(500, f"{type(exc).__name__}: {exc}")
                except Exception:
                    pass

        def do_PATCH(self) -> None:
            try:
                if not self._check_write_auth():
                    return
                path = urllib.parse.urlsplit(self.path).path
                body = self._read_json()
                if path.startswith("/api/clouds/"):
                    cid_s = path[len("/api/clouds/") :].strip("/")
                    if cid_s.isdigit():
                        did = int(cid_s)
                        expanded = app._expand_oauth_ticket(body, consume=True)
                        drive = app.clouds.update_drive(did, expanded)
                        app.gdrive.invalidate_drive(did)
                        self._json(200, {"ok": True, "drive": drive})
                        return
                elif path.startswith("/api/p115-accounts/"):
                    aid_s = path[len("/api/p115-accounts/") :].strip("/")
                    if aid_s.isdigit():
                        aid = int(aid_s)
                        qsid = str(body.get("session_id") or "").strip()
                        raw_ck = str(body.get("cookie") or "").strip()
                        if qsid:
                            try:
                                raw_ck, _login_app = app.accounts.qr.consume_cookie(qsid, owner_scope="p115_extra")
                            except RuntimeError as exc_qr:
                                self._json(400, {"ok": False, "error": str(exc_qr)})
                                return
                        prof = None
                        if raw_ck:
                            v_rate = body.get("rate") if body.get("rate") not in (None, "") else 2.0
                            vres = app.p115_extra.verify_cookie(raw_ck, rate=float(v_rate))
                            if not vres.get("ok"):
                                self._json(400, {"ok": False, "error": str(vres.get("error") or "Cookie 校验失败")})
                                return
                            prof = vres.get("profile")
                        acc = app.p115_extra_reg.update_account(
                            aid,
                            name=body.get("name") if "name" in body else None,
                            cookie=raw_ck if raw_ck else None,
                            rate=float(body["rate"]) if body.get("rate") not in (None, "") else None,
                            enabled=bool(body["enabled"]) if "enabled" in body else None,
                            profile=prof,
                            master_uid=app._master_uid(),
                        )
                        app.p115_extra.invalidate_account(aid)
                        app.invalidate_p115_drive(aid, clear_policies=False)
                        self._json(200, {"ok": True, "account": acc})
                        return
                elif path.startswith("/api/mounts/"):
                    mid_s = path[len("/api/mounts/") :].strip("/")
                    if mid_s.isdigit():
                        mid = int(mid_s)
                        mount = app.mounts.update_mount(mid, body)
                        opts_b = body.get("options") if isinstance(body.get("options"), dict) else {}
                        if opts_b.get("reset_host_key"):
                            app.storage.reset_known_hosts(mid)
                        app.storage.invalidate_mount(mid)
                        self._json(200, {"ok": True, "mount": mount})
                        return
                elif path.startswith("/api/backup/rules/"):
                    rid_s = path[len("/api/backup/rules/") :].strip("/")
                    if rid_s.isdigit():
                        self._json(200, app.backup_save_rule(body, rule_id=int(rid_s)))
                        return
                self._err(404, "unknown api")
            except (BrokenPipeError, ConnectionResetError):
                pass
            except DriveError as exc:
                self._json(exc.status, {"ok": False, "error": str(exc), **exc.extra})
            except (BackupRuleError, LocalBrowseError) as exc:
                self._json(exc.status, {"ok": False, "error": str(exc)})
            except CloudRegistryError as exc:
                self._json(exc.status, {"ok": False, "error": str(exc)})
            except StorageError as exc:
                self._json(exc.status, {"ok": False, "error": str(exc)})
            except P115ExtraError as exc:
                self._json(exc.status, {"ok": False, "error": str(exc)})
            except GDriveServiceError as exc:
                self._json(exc.status, {"ok": False, "error": str(exc), **exc.extra})
            except ValueError as exc:
                self._err(400, str(exc))
            except Exception as exc:
                app.log.warning("[hub115-web] PATCH %s 异常: %s: %s", self.path, type(exc).__name__, exc)
                try:
                    self._err(500, f"{type(exc).__name__}: {exc}")
                except Exception:
                    pass

        def do_PUT(self) -> None:
            try:
                if not self._check_write_auth():
                    return
                path = urllib.parse.urlsplit(self.path).path
                body = self._read_json()
                if path == "/api/backup/limits":
                    self._json(200, app.backup_save_limits(body))
                    return
                self._err(404, "unknown api")
            except (BrokenPipeError, ConnectionResetError):
                pass
            except DriveError as exc:
                self._json(exc.status, {"ok": False, "error": str(exc), **exc.extra})
            except (BackupRuleError, LocalBrowseError) as exc:
                self._json(exc.status, {"ok": False, "error": str(exc)})
            except ConfigError as exc:
                self._err(400, str(exc))
            except ValueError as exc:
                self._err(400, str(exc))
            except Exception as exc:
                app.log.warning("[hub115-web] PUT %s 异常: %s: %s", self.path, type(exc).__name__, exc)
                try:
                    self._err(500, f"{type(exc).__name__}: {exc}")
                except Exception:
                    pass

        def do_DELETE(self) -> None:
            try:
                if not self._check_write_auth():
                    return
                path = urllib.parse.urlsplit(self.path).path
                if path.startswith("/api/clouds/"):
                    cid_s = path[len("/api/clouds/") :].strip("/")
                    if cid_s.isdigit():
                        did = int(cid_s)
                        ok = app.clouds.delete_drive(did)
                        app.gdrive.purge_drive(did)
                        app.dir_policies.clear_provider(f"gd:{did}")
                        self._json(200, {"ok": ok})
                        return
                elif path.startswith("/api/p115-accounts/"):
                    aid_s = path[len("/api/p115-accounts/") :].strip("/")
                    if aid_s.isdigit():
                        aid = int(aid_s)
                        qs_p = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                        force_p = (qs_p.get("force") or ["0"])[0].lower() in ("1", "true", "yes")
                        refs = app.p115_account_references(aid)
                        if refs["active_jobs"]:
                            self._json(
                                409,
                                {
                                    "ok": False,
                                    "error": f"该 115 账号正被 {len(refs['active_jobs'])} 个进行中的任务使用，请先在任务中心停止或取消后再移除",
                                    **refs,
                                },
                            )
                            return
                        if refs["rules"] and not force_p:
                            self._json(
                                409,
                                {
                                    "ok": False,
                                    "need_force": True,
                                    "error": "该 115 账号仍被备份计划引用：" + "、".join(r["name"] for r in refs["rules"]),
                                    **refs,
                                },
                            )
                            return
                        ok = app.p115_extra_reg.delete_account(aid)
                        app.p115_extra.invalidate_account(aid)
                        app.invalidate_p115_drive(aid, clear_policies=True)
                        self._json(200, {"ok": ok, "orphan_rules": refs["rules"]})
                        return
                elif path.startswith("/api/mounts/"):
                    mid_s = path[len("/api/mounts/") :].strip("/")
                    if mid_s.isdigit():
                        mid = int(mid_s)
                        qs_d = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                        force_d = (qs_d.get("force") or ["0"])[0].lower() in ("1", "true", "yes")
                        refs = app.mount_references(mid)
                        if refs["active_jobs"]:
                            self._json(
                                409,
                                {
                                    "ok": False,
                                    "error": f"该存储正被 {len(refs['active_jobs'])} 个进行中的备份任务使用，请先在任务中心停止或取消后再移除",
                                    **refs,
                                },
                            )
                            return
                        if refs["rules"] and not force_d:
                            self._json(
                                409,
                                {
                                    "ok": False,
                                    "need_force": True,
                                    "error": "该存储仍被备份计划引用：" + "、".join(r["name"] for r in refs["rules"]),
                                    **refs,
                                },
                            )
                            return
                        ok = app.mounts.delete_mount(mid)
                        app.storage.invalidate_mount(mid)
                        app.storage.reset_known_hosts(mid)
                        self._json(200, {"ok": ok, "orphan_rules": refs["rules"]})
                        return
                elif path.startswith("/api/backup/rules/"):
                    rid_s = path[len("/api/backup/rules/") :].strip("/")
                    if rid_s.isdigit():
                        conn = connect(app.cfg.db_path, readonly=False)
                        try:
                            ok = backup_rule_delete(conn, int(rid_s))
                        finally:
                            conn.close()
                        self._json(200, {"ok": ok})
                        return
                elif path.startswith("/api/rapid/jobs/"):
                    jid_s = path[len("/api/rapid/jobs/") :].strip("/")
                    if jid_s.isdigit():
                        jid = int(jid_s)
                        conn_chk = connect(app.cfg.db_path, readonly=True)
                        try:
                            j_chk = rapid_job_get(conn_chk, jid)
                        finally:
                            conn_chk.close()
                        if j_chk is not None and j_chk.get("state") in ACTIVE_JOB_STATES:
                            self._err(409, "任务仍在运行或等待配额中，请先停止/取消后再删除")
                            return
                        try:
                            abort_job_upload_sessions(app.cfg, jid, logger=app.log.info)
                        except Exception as exc_ab:
                            app.log.warning("[hub115-backup] 删除任务 #%d 前清理 OSS 分片会话告警: %s", jid, exc_ab)
                        conn = connect(app.cfg.db_path, readonly=False)
                        try:
                            # P1-7: 若 OSS 会话仍未成功中止，拒绝删库避免丢失 uploadId 线索产生永久孤儿碎片
                            open_left = count_open_upload_sessions(conn, jid)
                            if open_left > 0:
                                self._err(
                                    409,
                                    f"该任务仍有 {open_left} 个阿里云 OSS 分片会话未能成功中止，已拒绝删除以防产生计费孤儿，请稍后重试或点击「清理孤儿分片」",
                                )
                                return
                            ok = rapid_job_delete(conn, jid)
                        except RuntimeError as exc:
                            self._err(409, str(exc))
                            return
                        finally:
                            conn.close()
                        self._json(200, {"ok": ok})
                        return
                elif path.startswith("/api/tidy/jobs/"):
                    jid_s = path[len("/api/tidy/jobs/") :].strip("/")
                    if jid_s.isdigit():
                        qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                        purge = (qs.get("purge") or ["0"])[0].lower() in ("1", "true", "yes")
                        self._json(200, tidy_ep.handle_job_delete(app, int(jid_s), purge=purge))
                        return
                self._err(404, "unknown api")
            except (BrokenPipeError, ConnectionResetError):
                pass
            except DriveError as exc:
                self._json(exc.status, {"ok": False, "error": str(exc), **exc.extra})
            except (BackupRuleError, LocalBrowseError) as exc:
                self._json(exc.status, {"ok": False, "error": str(exc)})
            except CloudRegistryError as exc:
                self._json(exc.status, {"ok": False, "error": str(exc)})
            except StorageError as exc:
                self._json(exc.status, {"ok": False, "error": str(exc)})
            except P115ExtraError as exc:
                self._json(exc.status, {"ok": False, "error": str(exc)})
            except ValueError as exc:
                self._err(400, str(exc))
            except Exception as exc:
                app.log.warning("[hub115-web] DELETE %s 异常: %s: %s", self.path, type(exc).__name__, exc)
                try:
                    self._err(500, f"{type(exc).__name__}: {exc}")
                except Exception:
                    pass

        def _route_get(self) -> None:
            u = urllib.parse.urlsplit(self.path)
            path = u.path
            qs = urllib.parse.parse_qs(u.query)

            if path in ("/health", "/healthz"):
                self._json(200, {
                    "status": "ok", "version": __version__, "task_running": app.tasks.busy_nowait,
                    "components": health_components(app.cfg, app.tasks.history_path),
                })
                return
            if path == "/login":
                self._serve_static("login.html")
                return
            if path.startswith("/static/"):
                self._serve_static(path[len("/static/") :])
                return
            if path == "/favicon.ico":
                self._serve_static("favicon.svg")
                return
            if path == "/" or path == "/index.html":
                if not self._authed():
                    self._redirect("/login")
                    return
                self._serve_static("index.html")
                return

            if not path.startswith("/api/"):
                self._err(404, "not found")
                return
            if path == "/api/auth/me":
                self._json(200, {"ok": True, "authed": self._authed(), "version": __version__})
                return
            if not self._authed():
                self._err(401, "未登录或会话已过期")
                return

            if path.startswith("/api/gdpool/"):
                if gdpool_api.handle_panel_get(self, app, path, qs):
                    return
                self._err(404, "unknown gdpool api")
                return

            if path == "/api/overview":
                if qs.get("force"):
                    app.db_summary(force=True)
                self._json(200, app.overview())
            elif path == "/api/emby-delete":
                self._json(200, app.emby_delete.status())
            elif path == "/api/emby/libraries":
                self._json(200, app.list_emby_libraries_view(force=bool(qs.get("force"))))
            elif path.startswith("/api/emby/libraries/image/"):
                iid = urllib.parse.unquote(path[len("/api/emby/libraries/image/") :]).strip("/")
                nm = (qs.get("name") or [""])[0]
                ct = (qs.get("ctype") or [""])[0]
                data, ctype_h, is_real = app.get_emby_library_image_bytes(iid, name=nm, ctype=ct)
                cache = "private, max-age=300" if is_real else "no-cache"
                self._send_bytes(200, data, ctype_h, cache=cache)
            elif path == "/api/dashboard/stats":
                rng = (qs.get("range") or ["24h"])[0]
                self._json(200, app.dashboard_stats(rng))
            elif path == "/api/ua-bans":
                self._json(200, {"ok": True, "bans": app.list_ua_bans()})
            elif path == "/api/settings":
                data = effective_settings(app)
                data["schedules_view"] = schedule_next_runs(app.cfg)
                data["groups"] = [{"key": g, "label": GROUP_LABELS.get(g, g)} for g in app._all_groups()]
                data["emby_users"] = app.list_emby_users_view().get("users", [])
                self._json(200, data)
            elif path == "/api/tasks/status":
                limit = int((qs.get("limit") or ["50"])[0])
                self._json(200, {"current": app.tasks.current(), "history": app.tasks.history(limit)})
            elif path == "/api/life/status":
                lim = int((qs.get("limit") or ["50"])[0] or 50)
                self._json(200, {"ok": True, **app.life_status_view(recent_limit=max(1, min(lim, 200)))})
            elif path == "/api/clouds":
                self._json(
                    200,
                    {
                        "ok": True,
                        "drives": app.clouds.list_drives(),
                        "rapid_defaults": {
                            "concurrency": app.cfg.rapid.concurrency,
                            "max_concurrency": app.cfg.rapid.max_concurrency,
                            "conflict": app.cfg.rapid.default_conflict,
                            "clean_empty_dirs": app.cfg.rapid.clean_empty_dirs,
                        },
                    },
                )
            elif path.startswith("/api/gd/dl/"):
                tok = path[len("/api/gd/dl/") :].strip("/")
                self._stream_gd_download(tok)
                return
            elif path.startswith("/api/gd/"):
                parts = [p for p in path[len("/api/gd/") :].split("/") if p]
                if len(parts) == 2 and parts[0].isdigit():
                    did = int(parts[0])
                    sub_ep = parts[1]
                    if sub_ep == "roots":
                        pt = (qs.get("page_token") or [""])[0]
                        rf = (qs.get("refresh") or ["0"])[0].lower() in ("1", "true", "yes")
                        self._json(200, {"ok": True, **app.gdrive.get_roots(did, page_token=pt, refresh=rf)})
                        return
                    if sub_ep == "list":
                        folder = (qs.get("folder") or ["root"])[0]
                        corpus = (qs.get("corpus") or ["my_drive"])[0]
                        sdid = (qs.get("drive_id") or [""])[0]
                        pt = (qs.get("page_token") or [""])[0]
                        lim = int((qs.get("limit") or ["100"])[0] or 100)
                        order = (qs.get("order") or ["name"])[0]
                        asc = (qs.get("asc") or ["1"])[0].lower() not in ("0", "false", "no")
                        rf = (qs.get("refresh") or ["0"])[0].lower() in ("1", "true", "yes")
                        self._json(
                            200,
                            {
                                "ok": True,
                                **app.gdrive.list_dir(
                                    did,
                                    folder_id=folder,
                                    corpus_kind=corpus,
                                    shared_drive_id=sdid,
                                    page_token=pt,
                                    limit=lim,
                                    order=order,
                                    asc=asc,
                                    refresh=rf,
                                ),
                            },
                        )
                        return
                    if sub_ep == "info":
                        fid = (qs.get("id") or [""])[0]
                        if not fid:
                            self._err(400, "缺少文件 ID")
                            return
                        rf = (qs.get("refresh") or ["0"])[0].lower() in ("1", "true", "yes")
                        self._json(200, {"ok": True, "item": app.gdrive.get_item_info(did, fid, refresh=rf)})
                        return
                self._err(404, "unknown gd api")
            elif path == "/api/p115-accounts":
                self._json(200, {"ok": True, "accounts": app.p115_extra_reg.list_accounts()})
            elif path.startswith("/api/p115-accounts/qr/image/"):
                qsid = path.rsplit("/", 1)[-1]
                try:
                    png = app.accounts.qr.fetch_qr_png(qsid, owner_scope="p115_extra")
                    self._send_bytes(200, png, "image/png")
                except Exception as exc:
                    self._err(404, str(exc))
            elif path.startswith("/api/p115-accounts/qr/poll/"):
                qsid = path.rsplit("/", 1)[-1]
                self._json(200, {"ok": True, **app.accounts.qr.poll(qsid, owner_scope="p115_extra")})
            elif path.startswith("/api/p115/"):
                parts_p = [p for p in path[len("/api/p115/") :].split("/") if p]
                if len(parts_p) == 3 and parts_p[0].isdigit() and parts_p[1] == "dl":
                    self._stream_p115_extra_download(int(parts_p[0]), parts_p[2])
                    return
                if len(parts_p) == 3 and parts_p[0].isdigit() and parts_p[1] == "recycle":
                    self._json(200, handle_recycle_get(app, app.get_p115_drive(int(parts_p[0])), parts_p[2], qs))
                    return
                if len(parts_p) == 2 and parts_p[0].isdigit():
                    aid = int(parts_p[0])
                    sub_p = parts_p[1]
                    if sub_p == "shortcuts":
                        self._json(200, {"ok": True, **app.p115_shortcuts(aid)})
                        return
                    if sub_p == "list":
                        cid_p = (qs.get("cid") or ["0"])[0]
                        off_p = int((qs.get("offset") or ["0"])[0] or 0)
                        lim_p = int((qs.get("limit") or ["100"])[0] or 100)
                        ord_p = (qs.get("o") or qs.get("order") or ["file_name"])[0]
                        asc_p = (qs.get("asc") or ["1"])[0].lower() not in ("0", "false", "no")
                        do_p = (qs.get("dirs_only") or ["0"])[0].lower() in ("1", "true", "yes")
                        qk_p = (qs.get("q") or [""])[0]
                        rf_p = (qs.get("force") or qs.get("refresh") or ["0"])[0].lower() in ("1", "true", "yes")
                        drv_p = app.get_p115_drive(aid)
                        if qk_p:
                            self._json(200, {"ok": True, **drv_p.search(cid_p, qk_p, offset=off_p, limit=lim_p, force=rf_p)})
                        else:
                            self._json(
                                200,
                                {
                                    "ok": True,
                                    **drv_p.list_dir(
                                        cid_p,
                                        offset=off_p,
                                        limit=lim_p,
                                        order=ord_p,
                                        asc=asc_p,
                                        dirs_only=do_p,
                                        force=rf_p,
                                    ),
                                },
                            )
                        return
                    if sub_p == "flat":
                        cid_p = (qs.get("cid") or ["0"])[0]
                        ord_p = (qs.get("o") or ["file_name"])[0]
                        asc_p = (qs.get("asc") or ["1"])[0].lower() not in ("0", "false", "no")
                        try:
                            mx_p = int((qs.get("max") or ["5000"])[0] or 5000)
                        except ValueError:
                            mx_p = 5000
                        roots_raw_p = (qs.get("roots") or [""])[0].strip()
                        roots_p = [r.strip() for r in roots_raw_p.split(",") if r.strip()] if roots_raw_p else None
                        self._json(200, {"ok": True, **app.get_p115_drive(aid).list_flat(cid_p, order=ord_p, asc=asc_p, max_items=mx_p, roots=roots_p)})
                        return
                    if sub_p == "dirs":
                        cid_p = (qs.get("cid") or ["0"])[0]
                        off_p = int((qs.get("offset") or ["0"])[0] or 0)
                        lim_p = int((qs.get("limit") or ["100"])[0] or 100)
                        rf_p = (qs.get("force") or qs.get("refresh") or ["0"])[0].lower() in ("1", "true", "yes")
                        self._json(200, {"ok": True, **app.get_p115_drive(aid).list_dir(cid_p, offset=off_p, limit=lim_p, order="file_name", asc=True, dirs_only=True, force=rf_p)})
                        return
                    if sub_p == "search":
                        cid_p = (qs.get("cid") or ["0"])[0]
                        qk_p = (qs.get("q") or [""])[0]
                        off_p = int((qs.get("offset") or ["0"])[0] or 0)
                        lim_p = int((qs.get("limit") or ["100"])[0] or 100)
                        rf_p = (qs.get("force") or qs.get("refresh") or ["0"])[0].lower() in ("1", "true", "yes")
                        self._json(200, {"ok": True, **app.get_p115_drive(aid).search(cid_p, qk_p, offset=off_p, limit=lim_p, force=rf_p)})
                        return
                    if sub_p == "info":
                        fid_p = (qs.get("fid") or [""])[0]
                        rf_p = (qs.get("force") or qs.get("refresh") or ["0"])[0].lower() in ("1", "true", "yes")
                        self._json(200, {"ok": True, **app.get_p115_drive(aid).get_item_info(fid_p, force=rf_p)})
                        return
                self._err(404, "unknown p115 api")
            elif path == "/api/mounts":
                self._json(
                    200,
                    {
                        "ok": True,
                        "mounts": app.mounts.list_mounts(),
                        "capabilities": app.storage.capabilities(),
                    },
                )
            elif path.startswith("/api/mounts/"):
                parts = [p for p in path[len("/api/mounts/") :].split("/") if p]
                if len(parts) == 3 and parts[0].isdigit() and parts[1] == "dl":
                    self._stream_mount_download(int(parts[0]), parts[2])
                    return
                if len(parts) == 2 and parts[0].isdigit():
                    mid = int(parts[0])
                    sub_ep = parts[1]
                    if sub_ep == "list":
                        rp = (qs.get("path") or [""])[0]
                        off = int((qs.get("offset") or ["0"])[0] or 0)
                        lim = int((qs.get("limit") or ["100"])[0] or 100)
                        order = (qs.get("o") or qs.get("order") or ["file_name"])[0]
                        asc = (qs.get("asc") or ["1"])[0].lower() not in ("0", "false", "no")
                        do = (qs.get("dirs_only") or ["0"])[0].lower() in ("1", "true", "yes")
                        qk = (qs.get("q") or [""])[0]
                        rf_m = (qs.get("refresh") or ["0"])[0].lower() in ("1", "true", "yes")
                        self._json(
                            200,
                            {
                                "ok": True,
                                **app.storage.list_dir(
                                    mid,
                                    rp,
                                    offset=off,
                                    limit=lim,
                                    order=order,
                                    asc=asc,
                                    dirs_only=do,
                                    q=qk,
                                    refresh=rf_m,
                                ),
                            },
                        )
                        return
                    if sub_ep == "info":
                        rp = (qs.get("path") or [""])[0]
                        self._json(200, {"ok": True, "item": app.storage.stat(mid, rp)})
                        return
                self._err(404, "unknown mount api")
            elif path == "/api/drive/upload/tasks":
                self._json(200, {"ok": True, "tasks": app.p115_uploads.list()})
            elif path.startswith("/api/drive/upload/tasks/"):
                tid_g = path[len("/api/drive/upload/tasks/") :].strip("/")
                t_g = app.p115_uploads.get(tid_g)
                if t_g is None:
                    self._err(404, "上传任务不存在或已过期")
                    return
                self._json(200, {"ok": True, "task": t_g})
            elif path == "/api/local/list":
                lp = (qs.get("path") or [""])[0]
                do = (qs.get("dirs_only") or ["1"])[0].lower() not in ("0", "false", "no")
                self._json(200, {"ok": True, **app.local_fs.list_dir(lp, dirs_only=do)})
            elif path == "/api/rapid/jobs":
                act = (qs.get("active") or ["0"])[0].lower() in ("1", "true", "yes")
                lim = int((qs.get("limit") or ["50"])[0] or 50)
                self._json(200, app.rapid_list_jobs(active_only=act, limit=lim))
            elif path == "/api/backup/quota":
                self._json(200, app.backup_quota_view())
            elif path == "/api/backup/limits":
                self._json(200, {"ok": True, "limits": app.backup_limits_view()})
            elif path == "/api/backup/rules":
                self._json(200, app.backup_list_rules())
            elif path == "/api/backup/transfers":
                self._json(200, app.backup_transfers_view())
            elif path == "/api/tasks/overview":
                lim = int((qs.get("limit") or ["30"])[0] or 30)
                self._json(200, app.tasks_overview_view(limit=lim))
            elif path == "/api/tasks/items":
                tab_v = (qs.get("tab") or ["all"])[0]
                jid_v = int((qs.get("job_id") or ["0"])[0] or 0)
                st_v = (qs.get("state") or [""])[0]
                q_v = (qs.get("q") or [""])[0]
                off_v = int((qs.get("offset") or ["0"])[0] or 0)
                lim_v = int((qs.get("limit") or ["80"])[0] or 80)
                self._json(200, app.tasks_items_view(tab=tab_v, job_id=jid_v, state=st_v, q=q_v, offset=off_v, limit=lim_v))
            elif path.startswith("/api/rapid/jobs/"):
                parts = [p for p in path[len("/api/rapid/jobs/") :].split("/") if p]
                if parts and parts[0].isdigit():
                    jid = int(parts[0])
                    if len(parts) == 1:
                        conn = connect(app.cfg.db_path, readonly=True)
                        try:
                            job = rapid_job_get(conn, jid)
                        finally:
                            conn.close()
                        if job is None:
                            self._err(404, "未找到对应秒传任务")
                            return
                        self._json(200, {"ok": True, "job": job})
                        return
                    if len(parts) == 2 and parts[1] == "items":
                        st_f = (qs.get("state") or [""])[0]
                        q_f = (qs.get("q") or [""])[0]
                        off = int((qs.get("offset") or ["0"])[0] or 0)
                        lim = int((qs.get("limit") or ["100"])[0] or 100)
                        conn = connect(app.cfg.db_path, readonly=True)
                        try:
                            data = rapid_job_items_page(conn, jid, state=st_f, q=q_f, offset=off, limit=lim)
                        finally:
                            conn.close()
                        self._json(200, {"ok": True, **data})
                        return
                    if len(parts) == 2 and parts[1] == "export.csv":
                        st_f = (qs.get("state") or [""])[0]
                        conn = connect(app.cfg.db_path, readonly=True)
                        try:
                            csv_txt = rapid_job_export_csv(conn, jid, state=st_f)
                        finally:
                            conn.close()
                        self._send_bytes(
                            200,
                            csv_txt.encode("utf-8"),
                            "text/csv; charset=utf-8",
                            extra={"Content-Disposition": f'attachment; filename="hub115_rapid_job_{jid}.csv"'},
                        )
                        return
                self._err(404, "unknown rapid api")
            elif path == "/api/drive/pins":
                self._json(200, {"ok": True, "pins": app.media.pins.list_pins()})
            elif path.startswith("/api/drive/dl/"):
                if self.command == "HEAD":
                    self.send_response(405)
                    self.send_header("Content-Length", "0")
                    self._common_headers()
                    self.end_headers()
                    return
                tok = path[len("/api/drive/dl/") :].strip("/")
                rec = app.drive.consume_download_token(tok)
                if rec is None:
                    self._err(404, "下载链接已过期或已使用，请重新点击下载")
                    return
                self.send_response(302)
                self.send_header("Location", rec["url"])
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", "0")
                self._common_headers()
                self.end_headers()
                return
            elif path == "/api/media/status":
                self._json(200, {"ok": True, **app.media.status()})
            elif path == "/api/tidy/status":
                self._json(200, tidy_ep.handle_status(app))
            elif path == "/api/tidy/scope":
                self._json(200, tidy_ep.handle_scope(app, (qs.get("scan_cid") or [""])[0]))
            elif path == "/api/tidy/reidentify/inspect":
                self._json(200, tidy_reid.inspect_target(app, (qs.get("fid") or [""])[0]))
            elif path == "/api/tidy/jobs":
                self._json(
                    200,
                    tidy_ep.handle_jobs_list(
                        app,
                        kind=(qs.get("kind") or [""])[0],
                        state=(qs.get("state") or [""])[0],
                        task_mode=(qs.get("task_mode") or [""])[0],
                        offset=int((qs.get("offset") or ["0"])[0] or 0),
                        limit=int((qs.get("limit") or ["50"])[0] or 50),
                    ),
                )
            elif path == "/api/tidy/merge/config":
                self._json(200, tidy_ep.handle_merge_config_get(app))
            elif path == "/api/tidy/merge/inspect":
                self._json(
                    200,
                    tidy_ep.handle_merge_inspect(
                        app,
                        (qs.get("scan_cid") or [""])[0],
                        mode=(qs.get("mode") or [""])[0],
                        custom_folder_cid=(qs.get("custom_folder_cid") or [""])[0],
                    ),
                )
            elif path.startswith("/api/tidy/merge/jobs/"):
                parts = [p for p in path[len("/api/tidy/merge/jobs/") :].split("/") if p]
                if len(parts) == 2 and parts[0].isdigit() and parts[1] == "items":
                    self._json(
                        200,
                        tidy_ep.handle_merge_job_items(
                            app,
                            int(parts[0]),
                            group=(qs.get("group") or ["all"])[0],
                            q=(qs.get("q") or [""])[0],
                            offset=int((qs.get("offset") or ["0"])[0] or 0),
                            limit=int((qs.get("limit") or ["80"])[0] or 80),
                        ),
                    )
                    return
                self._err(404, "unknown tidy merge api")
            elif path.startswith("/api/tidy/jobs/"):
                parts = [p for p in path[len("/api/tidy/jobs/") :].split("/") if p]
                if parts and parts[0].isdigit():
                    jid = int(parts[0])
                    if len(parts) == 1:
                        self._json(200, tidy_ep.handle_job_detail(app, jid))
                        return
                    if len(parts) == 2 and parts[1] == "units":
                        self._json(
                            200,
                            tidy_ep.handle_job_units(
                                app,
                                jid,
                                cat=(qs.get("cat") or ["all"])[0],
                                q=(qs.get("q") or [""])[0],
                                offset=int((qs.get("offset") or ["0"])[0] or 0),
                                limit=int((qs.get("limit") or ["80"])[0] or 80),
                            ),
                        )
                        return
                    if len(parts) == 2 and parts[1] == "log":
                        self._json(
                            200,
                            tidy_ep.handle_job_log(app, jid, offset=int((qs.get("offset") or ["0"])[0] or 0)),
                        )
                        return
                    if len(parts) == 2 and parts[1] == "report":
                        data_b, fname_r = tidy_ep.handle_job_report_bytes(app, jid)
                        dl = (qs.get("download") or ["0"])[0].lower() in ("1", "true", "yes")
                        extra_h = {"Content-Disposition": f'attachment; filename="{fname_r}"'} if dl else None
                        self._send_bytes(200, data_b, "text/plain; charset=utf-8", extra=extra_h)
                        return
                self._err(404, "unknown tidy api")
            elif path == "/api/tidy/metadb/candidates":
                self._json(200, tidy_ep.handle_metadb_candidates(app))
            elif path == "/api/tidy/overrides":
                self._json(200, tidy_ep.handle_overrides_get(app))
            elif path == "/api/media/report":
                k_r = (qs.get("key") or [""])[0]
                kd_r = (qs.get("kind") or ["text"])[0]
                nm_r = (qs.get("name") or [""])[0]
                self._json(200, {"ok": True, **app.media.get_report(key=k_r, kind=kd_r, display_path=nm_r)})
            elif path == "/api/drive/shortcuts":
                self._json(200, {"ok": True, **app.drive.shortcuts(app.master_status(live=False))})
            elif path == "/api/drive/list":
                cid = (qs.get("cid") or ["0"])[0]
                off = int((qs.get("offset") or ["0"])[0] or 0)
                lim = int((qs.get("limit") or ["100"])[0] or 100)
                order = (qs.get("o") or ["file_name"])[0]
                asc_raw = (qs.get("asc") or ["1"])[0].lower()
                asc = asc_raw not in ("0", "false", "no")
                force = (qs.get("force") or ["0"])[0].lower() in ("1", "true", "yes")
                self._json(
                    200,
                    {"ok": True, **app.drive.list_dir(cid, offset=off, limit=lim, order=order, asc=asc, dirs_only=False, force=force)},
                )
            elif path == "/api/drive/flat":
                cid = (qs.get("cid") or ["0"])[0]
                order = (qs.get("o") or ["file_name"])[0]
                asc_raw = (qs.get("asc") or ["1"])[0].lower()
                asc = asc_raw not in ("0", "false", "no")
                try:
                    mx = int((qs.get("max") or ["5000"])[0] or 5000)
                except ValueError:
                    mx = 5000
                roots_raw = (qs.get("roots") or [""])[0].strip()
                roots = [r.strip() for r in roots_raw.split(",") if r.strip()] if roots_raw else None
                self._json(200, {"ok": True, **app.drive.list_flat(cid, order=order, asc=asc, max_items=mx, roots=roots)})
            elif path == "/api/drive/dirs":
                cid = (qs.get("cid") or ["0"])[0]
                off = int((qs.get("offset") or ["0"])[0] or 0)
                lim = int((qs.get("limit") or ["100"])[0] or 100)
                force = (qs.get("force") or ["0"])[0].lower() in ("1", "true", "yes")
                self._json(
                    200,
                    {"ok": True, **app.drive.list_dir(cid, offset=off, limit=lim, order="file_name", asc=True, dirs_only=True, force=force)},
                )
            elif path == "/api/drive/search":
                cid = (qs.get("cid") or ["0"])[0]
                q = (qs.get("q") or [""])[0]
                off = int((qs.get("offset") or ["0"])[0] or 0)
                lim = int((qs.get("limit") or ["100"])[0] or 100)
                force = (qs.get("force") or ["0"])[0].lower() in ("1", "true", "yes")
                self._json(200, {"ok": True, **app.drive.search(cid, q, offset=off, limit=lim, force=force)})
            elif path == "/api/drive/info":
                fid = (qs.get("fid") or [""])[0]
                force = (qs.get("force") or ["0"])[0].lower() in ("1", "true", "yes")
                self._json(200, {"ok": True, **app.drive.get_item_info(fid, force=force)})
            elif path.startswith("/api/drive/recycle/"):
                sub_rb = path[len("/api/drive/recycle/") :].strip("/")
                self._json(200, handle_recycle_get(app, app.drive, sub_rb, qs))
            elif path.startswith("/api/recycle-pin/"):
                sub_pin = path[len("/api/recycle-pin/") :].strip("/")
                self._json(200, handle_pin_get(app, sub_pin, qs=qs))
            elif path.startswith("/api/drive/ops/"):
                oid_s = path.rsplit("/", 1)[-1].strip()
                if not oid_s.isdigit():
                    self._err(400, "invalid op id")
                    return
                op_st = app.drive.get_op_status(int(oid_s))
                if op_st is None:
                    self._err(404, "未找到对应操作记录")
                    return
                self._json(200, {"ok": True, **op_st})
            elif path == "/api/tasks/stream":
                self._sse(int((qs.get("since") or ["0"])[0] or 0))
            elif path.startswith("/api/tasks/log/"):
                self._task_log(path.rsplit("/", 1)[-1], download=bool(qs.get("download")))
            elif path == "/api/logs":
                kind = (qs.get("kind") or ["all"])[0]
                q = (qs.get("q") or [""])[0]
                limit = int((qs.get("limit") or ["500"])[0])
                self._json(200, read_system_logs(app.cfg.log_dir, kind=kind, q=q, limit=limit))
            elif path == "/api/gateway":
                info = app.gateway_info()
                info["proxy"] = app.proxy_dashboard()
                self._json(200, info)
            elif path == "/api/proxy/status":
                self._json(200, app.proxy_dashboard())
            elif path == "/api/master/status":
                self._json(200, {"ok": True, "master": app.master_status(live=bool(qs.get("live")))})
            elif path.startswith("/api/master/qr/image/"):
                qsid = path.rsplit("/", 1)[-1]
                try:
                    png = app.accounts.qr.fetch_qr_png(qsid, owner_scope="master")
                    self._send_bytes(200, png, "image/png")
                except Exception as exc:
                    self._err(404, str(exc))
            elif path.startswith("/api/master/qr/poll/"):
                qsid = path.rsplit("/", 1)[-1]
                self._json(200, {"ok": True, **app.accounts.qr.poll(qsid, owner_scope="master")})
            elif path == "/api/pool/accounts":
                self._json(
                    200,
                    {
                        "ok": True,
                        "master": app.master_status(live=False),
                        "accounts": app.accounts.public_account_list(kinds=("pool", "relay")),
                        "require_relay": app.cfg.proxy.require_relay,
                        "default_cache_dir": app.cfg.proxy.default_cache_dir,
                        "default_cache_quota_gb": app.cfg.proxy.default_cache_quota_gb,
                    },
                )
            elif path.startswith("/api/pool/qr/image/"):
                qsid = path.rsplit("/", 1)[-1]
                try:
                    png = app.accounts.qr.fetch_qr_png(qsid, owner_scope="admin")
                    self._send_bytes(200, png, "image/png")
                except Exception as exc:
                    self._err(404, str(exc))
            elif path.startswith("/api/pool/qr/poll/"):
                qsid = path.rsplit("/", 1)[-1]
                self._json(200, {"ok": True, **app.accounts.qr.poll(qsid, owner_scope="admin")})
            elif path == "/api/users":
                self._json(200, app.list_emby_users_view())
            elif path == "/api/users/detail":
                uid = (qs.get("uid") or [""])[0]
                lim = int((qs.get("limit") or ["20"])[0] or 20)
                off = int((qs.get("offset") or ["0"])[0] or 0)
                self._json(200, app.get_emby_user_detail(uid, limit=lim, offset=off))
            elif path.startswith("/api/users/avatar/"):
                uid = urllib.parse.unquote(path[len("/api/users/avatar/") :]).strip("/")
                data, ctype, is_custom = app.get_emby_user_avatar_bytes(uid)
                cache = "private, max-age=120" if is_custom else "no-cache"
                self._send_bytes(200, data, ctype, cache=cache)
            elif path == "/api/invites":
                self._json(200, {"ok": True, "invites": app.list_invites(), "external_emby_url": app.cfg.proxy.external_emby_url})
            elif path == "/api/fs/dirs":
                self._fs_dirs((qs.get("path") or ["/"])[0])
            elif path == "/api/cron/preview":
                self._cron_preview((qs.get("expr") or [""])[0])
            else:
                self._err(404, "unknown api")

        def _emby_webhook(self) -> None:
            """接收 Emby 删除事件：令牌独立于面板会话；自行兜住异常，避免通用分支把带令牌的 URL 写进日志。"""
            self.close_connection = True
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            token = self.headers.get("X-Hub115-Token") or (query.get("token") or [""])[0]
            length = self.headers.get("Content-Length") or ""
            n = int(length) if length.isdecimal() else 0
            if not hmac.compare_digest(token.encode("utf-8", "replace"), app.cfg.emby_delete.token.encode()):
                self.rfile.read(n if n <= 4096 else 0)  # 读掉小正文，避免对端收到连接重置而不是 401
                self._err(401, "令牌无效")
                return
            try:
                if self.headers.get("Transfer-Encoding") or not 0 < n <= 2 * 1024 * 1024:
                    raise ValueError("请求体为空、过大或使用了 chunked")
                code, out = app.emby_delete.receive(parse_payload(self.headers.get("Content-Type") or "", self.rfile.read(n)))
            except ValueError as exc:
                code, out = 400, {"ok": False, "error": f"无法解析: {exc}"}
            except Exception as exc:
                app.log.warning("[hub115-embydel] 接收事件失败: %s", type(exc).__name__)
                code, out = 500, {"ok": False, "error": "事件未能保存"}
            self._json(code, out)

        def _route_post(self) -> None:
            path = urllib.parse.urlsplit(self.path).path
            if path == "/api/emby/webhook" and app.cfg.emby_delete.enabled:
                self._emby_webhook()
                return
            if path == "/api/auth/login":
                body = self._read_json()
                self._login(body)
                return
            if path == "/api/auth/logout":
                self._read_json()
                sec_attr = "; Secure" if (self.headers.get("X-Forwarded-Proto") or "").lower() == "https" else ""
                self._json(
                    200,
                    {"ok": True},
                    extra={"Set-Cookie": f"{COOKIE_NAME}=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict{sec_attr}"},
                )
                return
            # GD 号池 Worker 接口：专用 Bearer 令牌鉴权（不经过面板会话与 X-Hub115）
            if gdpool_api.is_agent_path(path):
                if not gdpool_api.authorize_agent(self, app):
                    self.close_connection = True
                    try:
                        n = int(self.headers.get("Content-Length") or 0)
                        if 0 < n <= 4096:
                            self.rfile.read(n)
                    except Exception:
                        pass
                    self._err(401, "无效的 Agent 令牌")
                    return
                gdpool_api.handle_agent_post(self, app, path, self._read_json())
                return
            # 先鉴权再读取请求体，防止未登录恶意声明 2MB Content-Length 耗尽内存与线程
            if not self._authed():
                self.close_connection = True
                try:
                    n = int(self.headers.get("Content-Length") or 0)
                    if 0 < n <= 4096:
                        self.rfile.read(n)
                except Exception:
                    pass
                self._err(401, "未登录或会话已过期")
                return
            if self.headers.get("X-Hub115") != "1":
                self.close_connection = True
                self._err(403, "缺少 X-Hub115 请求头")
                return

            # 流式原始二进制上传分支：在 _read_json() 之前处理，避免将大文件读入内存
            qs_post = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            if path == "/api/drive/upload":
                cid_u = (qs_post.get("cid") or ["0"])[0]
                name_u = (qs_post.get("name") or [""])[0]
                conf_u = (qs_post.get("conflict") or ["rename"])[0]
                try:
                    clen = int(self.headers.get("Content-Length") or -1)
                except ValueError:
                    clen = -1
                try:
                    task_u = app.p115_uploads.receive(
                        cid=cid_u,
                        raw_name=name_u,
                        rfile=self.rfile,
                        content_length=clen,
                        conflict=conf_u,
                    )
                except Exception:
                    # 请求体未读完就失败时必须关闭连接，防止残留字节污染同一连接的下一个请求
                    self.close_connection = True
                    raise
                self._json(200, {"ok": True, "task": task_u})
                return
            if path.startswith("/api/mounts/") and path.endswith("/upload"):
                parts_u = [p for p in path[len("/api/mounts/") :].split("/") if p]
                if len(parts_u) == 2 and parts_u[0].isdigit() and parts_u[1] == "upload":
                    mid_u = int(parts_u[0])
                    rel_dir_u = (qs_post.get("path") or [""])[0]
                    name_u = (qs_post.get("name") or [""])[0]
                    conf_u = (qs_post.get("conflict") or ["rename"])[0]
                    try:
                        clen = int(self.headers.get("Content-Length") or -1)
                    except ValueError:
                        clen = -1
                    if clen < 0:
                        self._err(411, "缺少有效的 Content-Length 请求头")
                        return
                    drv_u = app.storage.get_driver(mid_u)
                    if drv_u.read_only:
                        raise StorageError("该挂载存储为只读模式，禁止上传", status=403)
                    clean_nm = str(name_u or "").replace("\\", "/").split("/")[-1].strip()
                    if not clean_nm or clean_nm in (".", ".."):
                        raise StorageError("上传文件名非法", status=400)
                    final_nm, skipped = app.storage.resolve_unique_name(mid_u, rel_dir_u, clean_nm, conf_u)
                    if skipped:
                        # 跳过时尽量读完请求体（≤ 64 MiB），让浏览器能拿到 JSON 而不是连接被重置；更大的请求体直接关闭连接
                        if clen <= 64 * 1024 * 1024:
                            rem_d = clen
                            while rem_d > 0:
                                ck_d = self.rfile.read(min(1024 * 1024, rem_d))
                                if not ck_d:
                                    break
                                rem_d -= len(ck_d)
                        else:
                            self.close_connection = True
                        self._json(200, {"ok": True, "skipped": True, "name": final_nm, "size": 0})
                        return
                    dst_rel = join_rel_path(rel_dir_u, final_nm)
                    rem_u = [clen]

                    def _read_body_chunk(n: int) -> bytes:
                        if rem_u[0] <= 0:
                            return b""
                        take = min(int(n), rem_u[0])
                        ck = self.rfile.read(take)
                        if not ck:
                            raise StorageError(f"上传连接提前断开 ({clen - rem_u[0]}/{clen})", status=400)
                        rem_u[0] -= len(ck)
                        return ck

                    try:
                        wres = drv_u.write_stream(dst_rel, _read_body_chunk, expected_size=clen, atomic=True)
                    except Exception:
                        self.close_connection = True
                        raise
                    finally:
                        app.storage.invalidate_listing(mid_u)
                    self._json(200, {"ok": True, "name": final_nm, "path": dst_rel, **wres})
                    return

            body = self._read_json()

            if path.startswith("/api/gdpool/"):
                if gdpool_api.handle_panel_post(self, app, path, body):
                    return
                self._err(404, "unknown gdpool api")
                return

            if path == "/api/auth/password":
                old = str(body.get("old") or "")
                new = str(body.get("new") or "")
                if not app.auth.verify_password(old):
                    self._err(400, "原密码错误")
                    return
                if len(new) < 8:
                    self._err(400, "新密码至少 8 位")
                    return
                app.auth.set_password(new)
                token = app.auth.issue_token(app.cfg.web.session_hours)
                self._json(200, {"ok": True}, extra={"Set-Cookie": self._cookie(token)})
            elif path == "/api/tasks/run":
                spec = app.resolve_run_request(body)
                try:
                    rec = app.tasks.start(spec)
                except TaskBusyError as exc:
                    self._err(409, str(exc))
                    return
                self._json(200, {"ok": True, "task": rec})
            elif path == "/api/tasks/stop":
                self._json(200, {"ok": app.tasks.stop()})
            elif path == "/api/life/settings":
                patch: dict[str, Any] = {}
                for k in ("enabled", "interval", "channel", "auto_full", "emby_delay"):
                    if k in body:
                        patch[k] = body[k]
                cfg = app.store.save_settings({"life": patch})
                app.reload_cfg(cfg)
                if patch.get("enabled") is True and cfg.db_path.is_file():
                    try:
                        snap0 = get_life_status_snapshot(cfg, recent_limit=0)
                        if int((snap0.get("state") or {}).get("paused") or 0) == 1:
                            LifeEngine(cfg, app.log.info).resume()
                    except Exception:
                        pass
                if cfg.life.enabled:
                    app.life_runner.kick(force=True)
                self._json(200, {"ok": True, **app.life_status_view(recent_limit=20)})
            elif path == "/api/life/run":
                started = app.life_runner.kick(force=True)
                self._json(200, {"ok": True, "kicked": started})
            elif path == "/api/life/pause":
                LifeEngine(app.cfg, app.log.info).pause()
                self._json(200, {"ok": True, **app.life_status_view(recent_limit=20)})
            elif path == "/api/life/resume":
                LifeEngine(app.cfg, app.log.info).resume()
                app.life_runner.kick(force=True)
                self._json(200, {"ok": True, **app.life_status_view(recent_limit=20)})
            elif path == "/api/life/anchor":
                mode = str(body.get("mode") or "auto").strip().lower()
                if mode not in ("auto", "now"):
                    raise ValueError("mode 仅支持 auto 或 now")
                try:
                    res = LifeEngine(app.cfg, app.log.info).anchor(mode=mode, wait_lock_seconds=10.0)
                except (AccountLockBusyError, WriteLockBusyError, LifeSingletonBusyError) as exc:
                    self._err(409, f"当前有同步或增量任务正在执行，请稍后再重新锚定: {exc}")
                    return
                if app.cfg.life.enabled:
                    app.life_runner.kick(force=True)
                self._json(200, {"ok": True, "anchor": res, **app.life_status_view(recent_limit=20)})
            elif path == "/api/clouds/gdrive":
                expanded = app._expand_oauth_ticket(body, consume=True)
                drive = app.clouds.create_gdrive(expanded)
                self._json(200, {"ok": True, "drive": drive})
            elif path == "/api/clouds/rclone/parse":
                parsed = parse_rclone_conf(str(body.get("text") or ""))
                safe_items = []
                for it in parsed:
                    has_cid = bool(it.get("client_id"))
                    has_sec = bool(it.get("client_secret"))
                    has_rt = bool(it.get("refresh_token"))
                    ticket = ""
                    if has_cid and has_sec and has_rt:
                        ticket = app.gdrive.oauth_pkce.store_ticket(
                            {
                                "client_id": str(it["client_id"]),
                                "client_secret": str(it["client_secret"]),
                                "refresh_token": str(it["refresh_token"]),
                            }
                        )
                    safe_items.append(
                        {
                            "name": it.get("name") or "GoogleDrive",
                            "client_id_masked": mask_client_id(str(it.get("client_id") or "")),
                            "has_client_id": has_cid,
                            "has_secret": has_sec,
                            "has_refresh_token": has_rt,
                            "root_kind": it.get("root_kind") or "my_drive",
                            "root_id": it.get("root_id") or "root",
                            "warnings": list(it.get("warnings") or []),
                            "oauth_ticket": ticket,
                        }
                    )
                self._json(200, {"ok": True, "items": safe_items})
            elif path == "/api/clouds/test":
                expanded = app._expand_oauth_ticket(body, consume=False)
                res = app.gdrive.test_connection(expanded)
                self._json(200, res)
            elif path == "/api/clouds/gdrive/oauth/start":
                res = app.gdrive.oauth_pkce.start(
                    client_id=str(body.get("client_id") or ""),
                    client_secret=str(body.get("client_secret") or ""),
                )
                self._json(200, {"ok": True, **res})
            elif path == "/api/clouds/gdrive/oauth/finish":
                p_raw = body.get("proxy")
                try:
                    proxy = app.clouds._extract_proxy_from_payload(p_raw) if isinstance(p_raw, dict) else ProxySpec().validate()
                except ProxyError as exc:
                    raise CloudRegistryError(str(exc), status=400) from exc
                exchanged = app.gdrive.oauth_pkce.finish(
                    state=str(body.get("state") or ""),
                    redirected_url=str(body.get("redirected_url") or ""),
                    proxy=proxy,
                )
                ticket = app.gdrive.oauth_pkce.store_ticket(exchanged)
                # 立即测试一次 about 获取邮箱和空间，绝不向前端回传 refresh_token 明文
                probe = app.gdrive.test_connection(
                    {
                        "auth": {
                            "client_id": exchanged["client_id"],
                            "client_secret": exchanged["client_secret"],
                            "refresh_token": exchanged["refresh_token"],
                        },
                        "proxy": {
                            "type": proxy.type,
                            "host": proxy.host,
                            "port": proxy.port,
                            "user": proxy.user,
                            "password": proxy.password,
                        },
                    }
                )
                self._json(
                    200,
                    {
                        "ok": True,
                        "oauth_ticket": ticket,
                        "client_id_masked": mask_client_id(exchanged["client_id"]),
                        "email": probe.get("email") or "",
                        "quota": probe.get("quota") or {},
                        "stages": probe.get("stages") or {},
                    },
                )
            elif path == "/api/p115-accounts/qr/start":
                res = app.accounts.qr.start(app=str(body.get("app") or "wechatmini"), owner_scope="p115_extra")
                self._json(200, {"ok": True, **res})
            elif path == "/api/p115-accounts/test":
                aid_t = body.get("id")
                if aid_t not in (None, "", 0, "0") and not str(body.get("cookie") or "").strip() and not str(body.get("session_id") or "").strip():
                    self._json(200, app.p115_extra.test_account(int(aid_t)))
                else:
                    qsid_t = str(body.get("session_id") or "").strip()
                    raw_ck_t = str(body.get("cookie") or "").strip()
                    if qsid_t:
                        try:
                            raw_ck_t, _la = app.accounts.qr.consume_cookie(qsid_t, owner_scope="p115_extra")
                        except RuntimeError as exc_qr:
                            self._json(400, {"ok": False, "error": str(exc_qr)})
                            return
                    r_t = float(body["rate"]) if body.get("rate") not in (None, "") else 2.0
                    self._json(200, app.p115_extra.verify_cookie(raw_ck_t, rate=r_t))
            elif path == "/api/p115-accounts":
                qsid_c = str(body.get("session_id") or "").strip()
                raw_ck_c = str(body.get("cookie") or "").strip()
                if qsid_c:
                    try:
                        raw_ck_c, _la = app.accounts.qr.consume_cookie(qsid_c, owner_scope="p115_extra")
                    except RuntimeError as exc_qr:
                        self._json(400, {"ok": False, "error": str(exc_qr)})
                        return
                r_c = float(body["rate"]) if body.get("rate") not in (None, "") else 2.0
                vres_c = app.p115_extra.verify_cookie(raw_ck_c, rate=r_c)
                if not vres_c.get("ok"):
                    self._json(400, {"ok": False, "error": str(vres_c.get("error") or "Cookie 校验失败")})
                    return
                acc_c = app.p115_extra_reg.create_account(
                    name=str(body.get("name") or "").strip(),
                    cookie=raw_ck_c,
                    rate=r_c,
                    profile=vres_c.get("profile"),
                    master_uid=app._master_uid(),
                )
                self._json(200, {"ok": True, "account": acc_c})
            elif path.startswith("/api/p115/"):
                parts_px = [p for p in path[len("/api/p115/") :].split("/") if p]
                if len(parts_px) == 3 and parts_px[0].isdigit() and parts_px[1] == "recycle":
                    aid_rb = int(parts_px[0])
                    self._json(
                        200,
                        handle_recycle_post(
                            app,
                            app.get_p115_drive(aid_rb),
                            parts_px[2],
                            body,
                            qs=qs_post,
                            p115_aid=aid_rb,
                        ),
                    )
                    return
                if len(parts_px) >= 3 and parts_px[0].isdigit() and parts_px[1] == "links":
                    aid_lk = int(parts_px[0])
                    self._json(200, app.get_p115_links(aid_lk).handle("/".join(parts_px[2:]), body))
                    return
                if len(parts_px) == 2 and parts_px[0].isdigit():
                    aid_px = int(parts_px[0])
                    act_px = parts_px[1]
                    drv_px = app.get_p115_drive(aid_px)
                    if act_px == "mkdir":
                        res = drv_px.mkdir(
                            parent_cid=str(body.get("parent_cid") if body.get("parent_cid") is not None else "0"),
                            name=str(body.get("name") or ""),
                        )
                        self._json(200, res)
                        return
                    if act_px == "rename":
                        res = drv_px.rename(
                            fid=str(body.get("fid") or ""),
                            from_cid=str(body.get("from_cid") or "0"),
                            new_name=str(body.get("new_name") or body.get("name") or ""),
                            allow_ext_change=bool(body.get("allow_ext_change", False)),
                        )
                        self._json(200, res)
                        return
                    if act_px == "top":
                        raw_top = body.get("top", True)
                        if not isinstance(raw_top, bool):
                            raise DriveError("top 参数必须为布尔值 (true / false)", status=400)
                        res = drv_px.set_top(
                            fids=[str(x) for x in (body.get("fids") or [])],
                            from_cid=str(body.get("from_cid") or "0"),
                            top=raw_top,
                        )
                        self._json(200, res)
                        return
                    if act_px == "move":
                        raw_dst_m = body.get("dst_cid")
                        if raw_dst_m is None or str(raw_dst_m).strip() == "":
                            raise DriveError("缺少目标目录 dst_cid", status=400)
                        res = drv_px.move(
                            fids=[str(x) for x in (body.get("fids") or [])],
                            from_cid=str(body.get("from_cid") or "0"),
                            dst_cid=str(raw_dst_m),
                        )
                        self._json(200, res)
                        return
                    if act_px == "copy":
                        raw_dst_c = body.get("dst_cid")
                        if raw_dst_c is None or str(raw_dst_c).strip() == "":
                            raise DriveError("缺少目标目录 dst_cid", status=400)
                        pub_c = app.p115_extra_reg.get_account_public(aid_px) or {}
                        rem_c = int(pub_c.get("space_remain") or 0) or None
                        res = drv_px.copy(
                            fids=[str(x) for x in (body.get("fids") or [])],
                            from_cid=str(body.get("from_cid") or "0"),
                            dst_cid=str(raw_dst_c),
                            space_remaining=rem_c,
                        )
                        self._json(200, res)
                        return
                    if act_px == "delete":
                        res = drv_px.delete(
                            fids=[str(x) for x in (body.get("fids") or [])],
                            from_cid=str(body.get("from_cid") or "0"),
                        )
                        self._json(200, res)
                        return
                    if act_px == "download-link":
                        res = app.p115_extra.make_download_link(aid_px, str(body.get("fid") or ""))
                        self._json(200, {"ok": True, **res})
                        return
                self._err(404, "unknown p115 action")
            elif path == "/api/mounts":
                mount = app.mounts.create_mount(body)
                self._json(200, {"ok": True, "mount": mount})
            elif path.startswith("/api/drive/upload/tasks/") and path.endswith("/cancel"):
                tid_c = path[len("/api/drive/upload/tasks/") : -len("/cancel")].strip("/")
                t_c = app.p115_uploads.cancel(tid_c)
                if t_c is None:
                    self._err(404, "上传任务不存在或已过期")
                    return
                self._json(200, {"ok": True, "task": t_c})
            elif path == "/api/mounts/test":
                res = app.storage.test_mount(body)
                self._json(200, res)
            elif path.startswith("/api/mounts/"):
                parts_m = [p for p in path[len("/api/mounts/") :].split("/") if p]
                if len(parts_m) == 2 and parts_m[0].isdigit():
                    mid = int(parts_m[0])
                    act_m = parts_m[1]
                    if act_m == "mkdir":
                        res = app.storage.mkdir(mid, str(body.get("path") or ""), str(body.get("name") or ""))
                        self._json(200, res)
                        return
                    if act_m == "rename":
                        res = app.storage.rename(mid, str(body.get("path") or ""), str(body.get("name") or ""))
                        self._json(200, res)
                        return
                    if act_m == "move":
                        paths_m = [str(p) for p in (body.get("paths") or [])]
                        res = app.storage.move(mid, paths_m, str(body.get("dst_dir") or ""))
                        self._json(200, res)
                        return
                    if act_m == "delete":
                        paths_m = [str(p) for p in (body.get("paths") or [])]
                        res = app.storage.delete(mid, paths_m)
                        self._json(200, res)
                        return
                    if act_m == "download-link":
                        res = app.storage.make_download_link(mid, str(body.get("path") or ""))
                        self._json(200, {"ok": True, **res})
                        return
                self._err(404, "unknown mount action")
            elif path == "/api/rapid/preview":
                res = app.rapid_preview(
                    drive_id=int(body.get("drive_id") or 0),
                    ids=body.get("ids") or [],
                    dst_cid=str(body.get("dst_cid") if body.get("dst_cid") is not None else "0"),
                )
                self._json(200, res)
            elif path == "/api/local/list":
                lp = str(body.get("path") or "")
                raw_do = body.get("dirs_only", True)
                do = raw_do if isinstance(raw_do, bool) else str(raw_do).strip().lower() not in ("0", "false", "no")
                self._json(200, {"ok": True, **app.local_fs.list_dir(lp, dirs_only=do)})
            elif path == "/api/rapid/jobs":
                self._json(200, app.rapid_create_job(body))
            elif path == "/api/backup/quota/adjust":
                self._json(200, app.backup_quota_adjust(body))
            elif path == "/api/backup/limits":
                self._json(200, app.backup_save_limits(body))
            elif path == "/api/backup/rules":
                self._json(200, app.backup_save_rule(body))
            elif path == "/api/local/mkdir":
                self._json(200, {"ok": True, **app.local_fs.mkdir(str(body.get("parent") or ""), str(body.get("name") or ""))})
            elif path == "/api/backup/filters/test":
                self._json(200, app.backup_test_filters(body))
            elif path == "/api/backup/cron/preview":
                self._json(200, app.backup_preview_cron(body))
            elif path == "/api/backup/gc":
                self._json(200, app.backup_gc())
            elif path.startswith("/api/backup/rules/"):
                parts = [p for p in path[len("/api/backup/rules/") :].split("/") if p]
                if len(parts) == 2 and parts[0].isdigit():
                    rid = int(parts[0])
                    act = parts[1].strip().lower()
                    if act == "run":
                        self._json(200, app.backup_run_rule(rid))
                        return
                    if act == "toggle":
                        conn = connect(app.cfg.db_path, readonly=False)
                        try:
                            rule = backup_rule_toggle(conn, rid, bool(body.get("enabled")))
                        finally:
                            conn.close()
                        self._json(200, {"ok": True, "rule": rule})
                        return
                self._err(404, "unknown backup rule action")
            elif path.startswith("/api/rapid/jobs/"):
                parts = [p for p in path[len("/api/rapid/jobs/") :].split("/") if p]
                if len(parts) == 2 and parts[0].isdigit():
                    jid = int(parts[0])
                    act = parts[1].strip().lower()
                    conn = connect(app.cfg.db_path, readonly=False)
                    try:
                        if act in ("pause", "resume", "cancel"):
                            job = rapid_job_set_control(conn, jid, act)
                            if act == "resume":
                                app.rapid_runner.kick()
                            elif act == "cancel" and job is not None and job.get("state") == "cancelled":
                                # P1-5: 暂停/等待配额态直接取消时无运行中子进程，由面板补做 OSS 分片会话 Abort
                                try:
                                    abort_job_upload_sessions(app.cfg, jid, logger=app.log.info)
                                except Exception as exc_ab:
                                    app.log.warning("[hub115-backup] 取消任务 #%d 清理 OSS 会话告警: %s", jid, exc_ab)
                            self._json(200, {"ok": True, "job": job})
                            return
                        if act == "retry_failed":
                            try:
                                cnt, job = rapid_job_retry_items(conn, jid, states=("failed", "uncertain"))
                            except RuntimeError as exc:
                                self._err(409, str(exc))
                                return
                            if cnt > 0:
                                app.rapid_runner.kick()
                            self._json(200, {"ok": True, "requeued": cnt, "job": job})
                            return
                        if act == "retry_miss":
                            try:
                                cnt, job = rapid_job_retry_items(conn, jid, states=("miss",))
                            except RuntimeError as exc:
                                self._err(409, str(exc))
                                return
                            if cnt > 0:
                                app.rapid_runner.kick()
                            self._json(200, {"ok": True, "requeued": cnt, "job": job})
                            return
                    finally:
                        conn.close()
                self._err(404, "unknown rapid action")
            elif path == "/api/drive/cache-policy":
                prov = str(body.get("provider") or "115").strip().lower()
                fid = str(body.get("folder_id") if body.get("folder_id") is not None else "").strip()
                raw_ttl = body.get("ttl_sec")
                ttl_val: Optional[int] = None if (raw_ttl is None or str(raw_ttl).strip() == "") else int(raw_ttl)
                if prov == "115":
                    pol = app.drive.set_dir_cache_policy(fid or "0", ttl_val)
                elif prov.startswith("p115:") and prov[5:].isdigit():
                    pol = app.get_p115_drive(int(prov[5:])).set_dir_cache_policy(fid or "0", ttl_val)
                elif prov.startswith("gd:") and prov[3:].isdigit():
                    pol = app.gdrive.set_dir_cache_policy(int(prov[3:]), fid or "root", ttl_val)
                else:
                    raise ValueError(f"不支持的云盘标识: {prov!r}")
                self._json(200, {"ok": True, "policy": pol})
            elif path == "/api/drive/preview":
                res = app.drive.preview(
                    op=str(body.get("op") or "delete"),
                    fids=body.get("fids") or [],
                    from_cid=str(body.get("from_cid") or "0"),
                    dst_cid=str(body.get("dst_cid") or ""),
                )
                self._json(200, {"ok": True, **res})
            elif path == "/api/drive/rename":
                res = app.drive.rename(
                    fid=str(body.get("fid") or ""),
                    from_cid=str(body.get("from_cid") or "0"),
                    new_name=str(body.get("name") or ""),
                    allow_ext_change=bool(body.get("allow_ext_change", False)),
                )
                self._json(200, res)
            elif path == "/api/drive/top":
                raw_top = body.get("top", True)
                if not isinstance(raw_top, bool):
                    raise DriveError("top 参数必须为布尔值 (true / false)", status=400)
                res = app.drive.set_top(
                    fids=[str(x) for x in (body.get("fids") or [])],
                    from_cid=str(body.get("from_cid") or "0"),
                    top=raw_top,
                )
                self._json(200, res)
            elif path == "/api/drive/move":
                raw_dst = body.get("dst_cid")
                if raw_dst is None or str(raw_dst).strip() == "":
                    raise DriveError("缺少目标目录 dst_cid", status=400)
                res = app.drive.move(
                    fids=body.get("fids") or [],
                    from_cid=str(body.get("from_cid") or "0"),
                    dst_cid=str(raw_dst),
                    confirm_local=int(body.get("confirm_local") or 0),
                    confirm_text=str(body.get("confirm_text") or ""),
                )
                self._json(200, res)
            elif path == "/api/drive/delete":
                res = app.drive.delete(
                    fids=body.get("fids") or [],
                    from_cid=str(body.get("from_cid") or "0"),
                    confirm_local=int(body.get("confirm_local") or 0),
                    confirm_text=str(body.get("confirm_text") or ""),
                )
                self._json(200, res)
            elif path.startswith("/api/links/"):
                self._json(200, app.links.handle(path[len("/api/links/") :], body))
            elif path.startswith("/api/drive/recycle/"):
                sub_rb = path[len("/api/drive/recycle/") :].strip("/")
                self._json(200, handle_recycle_post(app, app.drive, sub_rb, body, qs=qs_post, p115_aid=0))
            elif path.startswith("/api/recycle-pin/"):
                sub_pin = path[len("/api/recycle-pin/") :].strip("/")
                self._json(200, handle_pin_post(app, sub_pin, body, qs=qs_post))
            elif path == "/api/drive/mkdir":
                res = app.drive.mkdir(
                    parent_cid=str(body.get("parent_cid") if body.get("parent_cid") is not None else "0"),
                    name=str(body.get("name") or ""),
                )
                self._json(200, res)
            elif path == "/api/drive/copy":
                raw_dst = body.get("dst_cid")
                if raw_dst is None or str(raw_dst).strip() == "":
                    raise DriveError("缺少目标目录 dst_cid", status=400)
                ms = app.master_status(live=False)
                rem_sp = ms.get("space_remain") if ms.get("space_remain") is not None else ms.get("space_remaining")
                res = app.drive.copy(
                    fids=body.get("fids") or [],
                    from_cid=str(body.get("from_cid") or "0"),
                    dst_cid=str(raw_dst),
                    space_remaining=int(rem_sp) if rem_sp else None,
                )
                self._json(200, res)
            elif path == "/api/drive/download-link":
                fid_dl = str(body.get("fid") or "").strip()
                ua_dl = str(self.headers.get("User-Agent") or "").strip()
                res = app.drive.make_download_link(fid=fid_dl, user_agent=ua_dl)
                self._json(200, {"ok": True, **res})
            elif path == "/api/gd/download-link":
                did_dl = int(body.get("drive_id") or 0)
                fid_dl = str(body.get("file_id") or "").strip()
                if did_dl <= 0 or not fid_dl:
                    raise GDriveServiceError("缺少 drive_id 或 file_id", status=400)
                res = app.gdrive.make_download_link(drive_id=did_dl, file_id=fid_dl)
                self._json(200, {"ok": True, **res})
            elif path == "/api/drive/pins":
                act_p = str(body.get("action") or "add").strip().lower()
                if act_p == "remove":
                    pins = app.media.pins.remove_pin(
                        pin_id=int(body["id"]) if body.get("id") else None,
                        provider=str(body.get("provider") or ""),
                        folder_id=str(body.get("folder_id") or ""),
                    )
                    self._json(200, {"ok": True, "pins": pins})
                elif act_p == "reorder":
                    pins = app.media.pins.reorder_pins([int(x) for x in (body.get("ids") or []) if str(x).isdigit()])
                    self._json(200, {"ok": True, "pins": pins})
                else:
                    res = app.media.pins.add_pin(
                        provider=str(body.get("provider") or "115"),
                        folder_id=str(body.get("folder_id") or ""),
                        name=str(body.get("name") or ""),
                        drive_id=int(body.get("drive_id") or 0),
                        corpus=str(body.get("corpus") or ""),
                        shared_drive_id=str(body.get("shared_drive_id") or ""),
                        path=body.get("path") or [],
                    )
                    self._json(200, {"ok": True, **res})
            elif path == "/api/media/probe":
                res = app.media.probe(
                    provider=str(body.get("provider") or ""),
                    file_id=str(body.get("file_id") or ""),
                    force=bool(body.get("force", False)),
                )
                self._json(200, {"ok": True, **res})
            elif path == "/api/tidy/preview":
                self._json(202, tidy_ep.handle_preview(app, body))
            elif path == "/api/tidy/apply":
                self._json(202, tidy_ep.handle_apply(app, body))
            elif path == "/api/tidy/merge/config":
                self._json(200, tidy_ep.handle_merge_config_save(app, body))
            elif path == "/api/tidy/merge/preview":
                self._json(202, tidy_ep.handle_merge_preview(app, body))
            elif path == "/api/tidy/merge/apply":
                self._json(202, tidy_ep.handle_merge_apply(app, body))
            elif path.startswith("/api/tidy/merge/jobs/"):
                parts = [p for p in path[len("/api/tidy/merge/jobs/") :].split("/") if p]
                if len(parts) == 2 and parts[0].isdigit():
                    jid = int(parts[0])
                    act = parts[1]
                    if act == "resume":
                        self._json(202, tidy_ep.handle_merge_resume(app, jid))
                        return
                    if act == "undo-cloud":
                        self._json(202, tidy_ep.handle_merge_undo_cloud(app, jid, body))
                        return
                self._err(404, "unknown tidy merge api")
            elif path == "/api/tidy/metadb/create":
                self._json(200, tidy_ep.handle_metadb_create(app))
            elif path == "/api/tidy/metadb/import":
                self._json(202, tidy_ep.handle_metadb_import(app, body))
            elif path == "/api/tidy/metadb/adopt":
                self._json(202, tidy_ep.handle_metadb_adopt(app, body))
            elif path == "/api/tidy/metadb/switch":
                self._json(200, tidy_ep.handle_metadb_switch(app, body))
            elif path == "/api/tidy/metadb/verify":
                self._json(202, tidy_ep.handle_metadb_verify(app))
            elif path == "/api/tidy/metadb/delete-version":
                self._json(200, tidy_ep.handle_metadb_delete_version(app, body))
            elif path == "/api/tidy/overrides":
                self._json(200, tidy_ep.handle_overrides_save(app, body))
            elif path == "/api/tidy/test-tmdb":
                self._json(200, tidy_ep.handle_test_tmdb(app))
            elif path == "/api/tidy/reidentify/search":
                self._json(200, tidy_reid.search_candidates(app, body))
            elif path == "/api/tidy/reidentify/apply":
                self._json(200, tidy_reid.apply_reidentify(app, body))
            elif path.startswith("/api/tidy/jobs/"):
                parts = [p for p in path[len("/api/tidy/jobs/") :].split("/") if p]
                if len(parts) == 2 and parts[0].isdigit():
                    jid = int(parts[0])
                    act = parts[1]
                    if act == "cancel":
                        self._json(200, tidy_ep.handle_cancel(app, jid))
                        return
                    if act == "resume":
                        self._json(202, tidy_ep.handle_resume(app, jid))
                        return
                    if act == "undo-cloud":
                        self._json(202, tidy_ep.handle_undo_cloud(app, jid, body))
                        return
                    if act == "undo-writeback":
                        self._json(202, tidy_ep.handle_undo_writeback(app, jid))
                        return
                self._err(404, "unknown tidy api")
            elif path == "/api/mappings/save":
                orig_name = body.get("original_name") or None
                mp_in = dict(body.get("mapping") or {})
                prev_enabled = {m.name for m in app.cfg.mappings if m.enabled}
                cfg = app.store.upsert_mapping(orig_name, mp_in)
                app.reload_cfg(cfg)
                new_enabled = {m.name for m in cfg.mappings if m.enabled}
                if cfg.life.enabled and (new_enabled - prev_enabled) and cfg.db_path.is_file():
                    conn_lf = connect(cfg.db_path, readonly=False)
                    try:
                        life_set_state(conn_lf, needs_full=1)
                    finally:
                        conn_lf.close()
                self._json(200, {"ok": True, "warnings": list(cfg.warnings)})
            elif path == "/api/mappings/delete":
                cfg = app.store.delete_mapping(str(body.get("name") or ""))
                app.reload_cfg(cfg)
                self._json(200, {"ok": True})
            elif path == "/api/mappings/toggle":
                m_name = str(body.get("name") or "")
                en_flag = bool(body.get("enabled"))
                was_enabled = any(m.name == m_name and m.enabled for m in app.cfg.mappings)
                cfg = app.store.toggle_mapping(m_name, en_flag)
                app.reload_cfg(cfg)
                if cfg.life.enabled and en_flag and not was_enabled and cfg.db_path.is_file():
                    conn_lf = connect(cfg.db_path, readonly=False)
                    try:
                        life_set_state(conn_lf, needs_full=1)
                    finally:
                        conn_lf.close()
                self._json(200, {"ok": True})
            elif path == "/api/mappings/reorder":
                cfg = app.store.reorder_mappings([str(x) for x in (body.get("names") or [])])
                app.reload_cfg(cfg)
                self._json(200, {"ok": True})
            elif path == "/api/emby/libraries/refresh":
                self._json(200, app.refresh_emby_library(str(body.get("item_id") or "")))
            elif path == "/api/settings":
                cfg = app.store.save_settings(body)
                app.reload_cfg(cfg)
                if "telegram" in body:
                    app.telegram_bot.retry()
                self._json(200, {"ok": True, "warnings": list(cfg.warnings)})
            elif path == "/api/emby-delete/decide":
                ids = body.get("ids")
                n = app.emby_delete.decide(ids if isinstance(ids, list) else [], str(body.get("action") or ""))
                self._json(200, {"ok": True, "count": n})
            elif path == "/api/webhook/test":
                error = send_webhook_test(app.cfg.webhook)
                self._json(200, {"ok": not error, "error": error})
            elif path == "/api/telegram/test":
                self._json(200, app.telegram.test())
            elif path == "/api/schedules":
                items = body.get("schedules")
                if not isinstance(items, list):
                    raise ValueError("schedules 必须为数组")
                cfg = app.store.save_schedules(items)
                app.reload_cfg(cfg)
                self._json(200, {"ok": True, "schedules": schedule_next_runs(cfg), "warnings": list(cfg.warnings)})
            elif path == "/api/logs/clear":
                self._json(200, {"ok": True, "cleared": clear_logs(app.cfg.log_dir)})
            elif path == "/api/master/qr/start":
                role = str(body.get("role") or "work").strip().lower()
                default_app = "qipad" if role == "auth" else "wechatmini"
                res = app.accounts.qr.start(app=str(body.get("app") or default_app), owner_scope="master")
                self._json(200, {"ok": True, **res})
            elif path == "/api/master/save":
                st = app.save_master_cookie(
                    role=str(body.get("role") or "work"),
                    cookie_str=str(body.get("cookie") or ""),
                    session_id=str(body.get("session_id") or "").strip(),
                    login_app=str(body.get("login_app") or "").strip(),
                )
                self._json(200, {"ok": True, "master": st})
            elif path == "/api/master/verify":
                self._json(200, {"ok": True, "master": app.master_status(live=True)})
            elif path == "/api/pool/qr/start":
                res = app.accounts.qr.start(app=str(body.get("app") or "alipaymini"), owner_scope="admin")
                self._json(200, {"ok": True, **res})
            elif path == "/api/pool/accounts/save":
                qsid = str(body.get("session_id") or "").strip()
                raw_ck = str(body.get("cookie") or "").strip()
                login_app = str(body.get("login_app") or "").strip()
                if qsid:
                    raw_ck, login_app = app.accounts.qr.consume_cookie(qsid, owner_scope="admin")
                acc_id = int(body["id"]) if body.get("id") not in (None, "", 0) else None
                res = app.accounts.upsert_server_account(
                    account_id=acc_id,
                    kind=str(body.get("kind") or "pool").strip().lower(),
                    name=str(body.get("name") or "").strip(),
                    cookie_str=raw_ck,
                    login_app=login_app,
                    cache_dir_path=str(body.get("cache_dir_path") or "").strip(),
                    cache_quota_gb=int(body["cache_quota_gb"]) if body.get("cache_quota_gb") not in (None, "") else None,
                    max_concurrent=int(body["max_concurrent"]) if body.get("max_concurrent") not in (None, "") else None,
                    weight=int(body.get("weight") or 100),
                    rate=float(body["rate"]) if body.get("rate") not in (None, "") else None,
                    enabled=bool(body.get("enabled", True)),
                )
                app.notify_proxy_reload(evict_account_id=res["id"])
                self._json(200, {"ok": True, "account": res})
            elif path == "/api/pool/accounts/scan":
                res = app.accounts.scan_cache_dir(int(body.get("id") or 0))
                self._json(200, {"ok": True, **res})
            elif path == "/api/pool/accounts/space":
                res = app.accounts.refresh_space(int(body.get("id") or 0))
                self._json(200, {"ok": True, **res})
            elif path == "/api/pool/accounts/delete":
                aid = int(body.get("id") or 0)
                ok = app.accounts.delete_account(aid)
                app.notify_proxy_reload(evict_account_id=aid)
                self._json(200, {"ok": ok})
            elif path == "/api/users/sync-emby":
                self._json(200, app.sync_emby_users())
            elif path == "/api/users/create":
                self._json(200, app.create_emby_user_and_policy(body))
            elif path == "/api/users/password":
                self._json(200, app.reset_emby_user_password(str(body.get("emby_user_id") or ""), str(body.get("password") or "")))
            elif path == "/api/users/delete":
                self._json(200, app.delete_emby_user_record(str(body.get("emby_user_id") or ""), delete_in_emby=bool(body.get("delete_in_emby"))))
            elif path == "/api/users/save":
                items = body.get("users") if isinstance(body.get("users"), list) else [body]
                self._json(200, app.save_emby_users(items))
            elif path == "/api/users/toggle":
                self._json(200, app.toggle_emby_user(str(body.get("emby_user_id") or ""), bool(body.get("enabled"))))
            elif path == "/api/users/history/clear":
                n = app.clear_emby_user_history(str(body.get("emby_user_id") or ""))
                self._json(200, {"ok": True, "deleted": n})
            elif path == "/api/users/avatar":
                self._json(200, app.upload_emby_user_avatar(str(body.get("emby_user_id") or ""), str(body.get("data_url") or "")))
            elif path == "/api/users/avatar/delete":
                self._json(200, app.delete_emby_user_avatar(str(body.get("emby_user_id") or "")))
            elif path == "/api/invites/create":
                self._json(200, app.create_invite(body))
            elif path == "/api/invites/revoke":
                app.revoke_invite(int(body.get("id") or 0))
                self._json(200, {"ok": True})
            elif path == "/api/proxy/cache/clear":
                d, err = app.proxy_req("/_internal/cache/clear", method="POST", body=body)
                if d is None:
                    self._err(502, f"Emby 反代 (:{app.cfg.proxy.port}) 未响应: {err}")
                else:
                    self._json(200, d)
            elif path == "/api/proxy/negcache/clear":
                d, err = app.proxy_req("/_internal/negcache/clear", method="POST", body=body)
                if d is None:
                    self._err(502, f"Emby 反代 (:{app.cfg.proxy.port}) 未响应: {err}")
                else:
                    self._json(200, d)
            elif path == "/api/proxy/sessions/kill":
                d, err = app.proxy_req("/_internal/sessions/kill", method="POST", body=body)
                if d is None:
                    self._err(502, f"Emby 反代 (:{app.cfg.proxy.port}) 未响应: {err}")
                else:
                    self._json(200, d)
            elif path == "/api/proxy/reload":
                d, err = app.proxy_req("/_internal/reload", method="POST", body={})
                if d is None:
                    self._err(502, f"Emby 反代 (:{app.cfg.proxy.port}) 未响应: {err}")
                else:
                    self._json(200, {"ok": True})
            elif path == "/api/ua-bans/add":
                self._json(
                    200,
                    {
                        "ok": True,
                        **app.add_ua_ban(
                            str(body.get("ua_pattern") or ""),
                            reason=str(body.get("reason") or ""),
                            emby_user_id=str(body.get("emby_user_id") or ""),
                        ),
                    },
                )
            elif path == "/api/ua-bans/delete":
                self._json(200, {"ok": app.delete_ua_ban(int(body.get("id") or 0))})
            else:
                self._err(404, "unknown api")

        # ---------------------------------------------------- 具体处理
        def _cookie(self, token: str) -> str:
            max_age = int(app.cfg.web.session_hours * 3600)
            sec_attr = "; Secure" if (self.headers.get("X-Forwarded-Proto") or "").lower() == "https" else ""
            return f"{COOKIE_NAME}={token}; Path=/; Max-Age={max_age}; HttpOnly; SameSite=Strict{sec_attr}"

        def _login(self, body: dict[str, Any]) -> None:
            ip = self._client_ip()
            remain = app.auth.check_throttle(ip)
            if remain > 0:
                self._err(429, f"登录失败次数过多，请 {int(remain) + 1} 秒后再试")
                return
            if not app.auth.verify_login(ip, str(body.get("password") or "")):
                app.log.warning("[hub115-web] 登录失败 ip=%s", ip)
                self._err(401, "密码错误")
                return
            token = app.auth.issue_token(app.cfg.web.session_hours)
            app.log.info("[hub115-web] 登录成功 ip=%s", ip)
            self._json(200, {"ok": True}, extra={"Set-Cookie": self._cookie(token)})

        def _stream_gd_download(self, token: str) -> None:
            resolved = app.gdrive.resolve_download_token(token)
            if resolved is None:
                self._err(404, "Google Drive 下载链接已过期，请重新点击下载")
                return
            cli, meta = resolved
            if not app.gdrive.acquire_download_slot(timeout=5.0):
                self._err(429, "当前 Google Drive 并发下载已达上限（最多 3 个），请稍候重试")
                return
            stream = None
            try:
                size = max(0, int(meta.get("size") or 0))
                fname = str(meta.get("name") or meta.get("file_id") or "download.bin").replace("\r", "").replace("\n", "")
                ascii_fb = "".join(ch if (32 <= ord(ch) < 127 and ch not in '"\\/;') else "_" for ch in fname) or "download.bin"
                utf8_nm = urllib.parse.quote(fname, safe="")
                disp = f'attachment; filename="{ascii_fb}"; filename*=UTF-8\'\'{utf8_nm}'

                start = 0
                end = size - 1 if size > 0 else -1
                is_partial = False
                rng = (self.headers.get("Range") or "").strip()
                if rng and size > 0 and rng.startswith("bytes="):
                    spec = rng[6:].split(",", 1)[0].strip()
                    if "-" in spec:
                        s_raw, e_raw = spec.split("-", 1)
                        if s_raw == "" and e_raw.isdigit():
                            suf = int(e_raw)
                            if suf <= 0:
                                self.send_response(416)
                                self.send_header("Content-Range", f"bytes */{size}")
                                self.send_header("Content-Length", "0")
                                self._common_headers()
                                self.end_headers()
                                return
                            start = max(0, size - suf)
                            end = size - 1
                            is_partial = True
                        elif s_raw.isdigit():
                            start = int(s_raw)
                            end = int(e_raw) if e_raw.isdigit() else (size - 1)
                            if start >= size or start > end:
                                self.send_response(416)
                                self.send_header("Content-Range", f"bytes */{size}")
                                self.send_header("Content-Length", "0")
                                self._common_headers()
                                self.end_headers()
                                return
                            end = min(end, size - 1)
                            is_partial = True

                total_out = (end - start + 1) if (size > 0 and end >= start) else 0
                if self.command == "HEAD":
                    self.send_response(206 if is_partial else 200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Disposition", disp)
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Cache-Control", "no-store")
                    if is_partial:
                        self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                    if total_out > 0 or size == 0:
                        self.send_header("Content-Length", str(total_out))
                    self.send_header("Connection", "close")
                    self._common_headers()
                    self.end_headers()
                    self.close_connection = True
                    return

                stream = cli.open_stream(meta["file_id"], offset=start, expected_size=size, timeout=60.0)
                self.send_response(206 if is_partial else 200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Disposition", disp)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Cache-Control", "no-store")
                if is_partial:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                if total_out > 0 or size == 0:
                    self.send_header("Content-Length", str(total_out))
                self.send_header("Connection", "close")
                self._common_headers()
                self.end_headers()
                self.close_connection = True

                rem = total_out if total_out > 0 else None
                while True:
                    want = 262144 if rem is None else min(262144, rem)
                    if want <= 0:
                        break
                    chunk = stream.read(want)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    if rem is not None:
                        rem -= len(chunk)
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                pass
            finally:
                if stream is not None:
                    try:
                        stream.abort()
                    except Exception:
                        try:
                            stream.close()
                        except Exception:
                            pass
                app.gdrive.release_download_slot()

        def _stream_p115_extra_download(self, account_id: int, token: str) -> None:
            resolved = app.p115_extra.consume_download_token(account_id, token)
            if resolved is None:
                self._err(404, "下载链接已过期，请重新点击下载")
                return
            aid, pc, fname_raw, size = resolved
            resp = None
            try:
                api, _, _rt = app.p115_extra.get_client(aid)
                url_obj = api.get_download_url(pc, strict=True)
                url = str(url_obj or "").strip()
                if not url:
                    self._err(502, "获取 115 下载直链失败")
                    return
                up_hdrs = dict(getattr(url_obj, "headers", None) or {})
                fname = str(fname_raw or "download.bin").replace("\r", "").replace("\n", "")
                ascii_fb = "".join(ch if (32 <= ord(ch) < 127 and ch not in '"\\/;') else "_" for ch in fname) or "download.bin"
                utf8_nm = urllib.parse.quote(fname, safe="")
                disp = f'attachment; filename="{ascii_fb}"; filename*=UTF-8\'\'{utf8_nm}'

                start = 0
                end = size - 1 if size > 0 else -1
                is_partial = False
                rng = (self.headers.get("Range") or "").strip()
                if rng and size > 0 and rng.startswith("bytes="):
                    spec = rng[6:].split(",", 1)[0].strip()
                    if "-" in spec:
                        s_raw, e_raw = spec.split("-", 1)
                        if s_raw == "" and e_raw.isdigit():
                            suf = int(e_raw)
                            if suf <= 0:
                                self.send_response(416)
                                self.send_header("Content-Range", f"bytes */{size}")
                                self.send_header("Content-Length", "0")
                                self._common_headers()
                                self.end_headers()
                                return
                            start = max(0, size - suf)
                            end = size - 1
                            is_partial = True
                        elif s_raw.isdigit():
                            start = int(s_raw)
                            end = int(e_raw) if e_raw.isdigit() else (size - 1)
                            if start >= size or start > end:
                                self.send_response(416)
                                self.send_header("Content-Range", f"bytes */{size}")
                                self.send_header("Content-Length", "0")
                                self._common_headers()
                                self.end_headers()
                                return
                            end = min(end, size - 1)
                            is_partial = True

                total_out = (end - start + 1) if (size > 0 and end >= start) else 0
                if self.command == "HEAD":
                    self.send_response(206 if is_partial else 200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Disposition", disp)
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Cache-Control", "no-store")
                    if is_partial:
                        self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                    if total_out > 0 or size == 0:
                        self.send_header("Content-Length", str(total_out))
                    self.send_header("Connection", "close")
                    self._common_headers()
                    self.end_headers()
                    self.close_connection = True
                    return

                orig_host = (urllib.parse.urlsplit(url).hostname or "").lower()

                class _SafeRedirect(urllib.request.HTTPRedirectHandler):
                    def redirect_request(self, req, fp, code, msg, headers, newurl):
                        nxt = super().redirect_request(req, fp, code, msg, headers, newurl)
                        if nxt is not None:
                            nh = (urllib.parse.urlsplit(newurl).hostname or "").lower()
                            if nh and nh != orig_host:
                                for hk in list(nxt.headers.keys()):
                                    if hk.lower() in ("cookie", "authorization"):
                                        nxt.remove_header(hk)
                        return nxt

                req_h = dict(up_hdrs)
                if not any(k.lower() == "user-agent" for k in req_h):
                    req_h["User-Agent"] = "hub115-download/1.0"
                if is_partial:
                    req_h["Range"] = f"bytes={start}-{end}"
                req_h["Accept-Encoding"] = "identity"
                req = urllib.request.Request(url, headers=req_h, method="GET")
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _SafeRedirect())
                resp = opener.open(req, timeout=30.0)
                up_status = int(getattr(resp, "status", 200) or 200)
                if is_partial and up_status == 200 and start > 0:
                    skip = start
                    while skip > 0:
                        buf = resp.read(min(262144, skip))
                        if not buf:
                            break
                        skip -= len(buf)

                self.send_response(206 if is_partial else 200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Disposition", disp)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Cache-Control", "no-store")
                if is_partial:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                if total_out > 0 or size == 0:
                    self.send_header("Content-Length", str(total_out))
                self.send_header("Connection", "close")
                self._common_headers()
                self.end_headers()
                self.close_connection = True

                rem = total_out if total_out > 0 else None
                while True:
                    want = 262144 if rem is None else min(262144, rem)
                    if want <= 0:
                        break
                    chunk = resp.read(want)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    if rem is not None:
                        rem -= len(chunk)
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                pass
            finally:
                if resp is not None:
                    try:
                        resp.close()
                    except Exception:
                        pass

        def _stream_mount_download(self, mount_id: int, token: str) -> None:
            resolved = app.storage.consume_download_token(mount_id, token)
            if resolved is None:
                self._err(404, "下载链接已过期，请重新点击下载")
                return
            mid, rel, fname_raw, size = resolved
            rh = None
            try:
                drv = app.storage.get_driver(mid)
                fname = str(fname_raw or "download.bin").replace("\r", "").replace("\n", "")
                ascii_fb = "".join(ch if (32 <= ord(ch) < 127 and ch not in '"\\/;') else "_" for ch in fname) or "download.bin"
                utf8_nm = urllib.parse.quote(fname, safe="")
                disp = f'attachment; filename="{ascii_fb}"; filename*=UTF-8\'\'{utf8_nm}'

                start = 0
                end = size - 1 if size > 0 else -1
                is_partial = False
                rng = (self.headers.get("Range") or "").strip()
                if rng and size > 0 and rng.startswith("bytes="):
                    spec = rng[6:].split(",", 1)[0].strip()
                    if "-" in spec:
                        s_raw, e_raw = spec.split("-", 1)
                        if s_raw == "" and e_raw.isdigit():
                            suf = int(e_raw)
                            if suf <= 0:
                                self.send_response(416)
                                self.send_header("Content-Range", f"bytes */{size}")
                                self.send_header("Content-Length", "0")
                                self._common_headers()
                                self.end_headers()
                                return
                            start = max(0, size - suf)
                            end = size - 1
                            is_partial = True
                        elif s_raw.isdigit():
                            start = int(s_raw)
                            end = int(e_raw) if e_raw.isdigit() else (size - 1)
                            if start >= size or start > end:
                                self.send_response(416)
                                self.send_header("Content-Range", f"bytes */{size}")
                                self.send_header("Content-Length", "0")
                                self._common_headers()
                                self.end_headers()
                                return
                            end = min(end, size - 1)
                            is_partial = True

                total_out = (end - start + 1) if (size > 0 and end >= start) else 0
                self.send_response(206 if is_partial else 200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Disposition", disp)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Cache-Control", "no-store")
                if is_partial:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                if total_out > 0 or size == 0:
                    self.send_header("Content-Length", str(total_out))
                self.send_header("Connection", "close")
                self._common_headers()
                self.end_headers()
                self.close_connection = True
                if self.command == "HEAD" or total_out <= 0:
                    return

                rh = drv.open_read(rel, size)
                off = start
                rem = total_out
                while rem > 0:
                    want = min(262144, rem)
                    chunk = rh.read_at(off, want)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    off += len(chunk)
                    rem -= len(chunk)
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                pass
            finally:
                if rh is not None:
                    try:
                        rh.close()
                    except Exception:
                        pass

        def _task_log(self, tid_s: str, *, download: bool) -> None:
            try:
                tid = int(tid_s)
            except ValueError:
                self._err(400, "invalid task id")
                return
            p = app.tasks.log_path(tid)
            if not p.is_file():
                self._err(404, "日志不存在（可能已被清理）")
                return
            size = p.stat().st_size
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(size))
            self.send_header("Cache-Control", "no-store")
            self._common_headers()
            if download:
                self.send_header("Content-Disposition", f'attachment; filename="hub115_task_{tid}.log"')
            self.end_headers()
            if self.command != "HEAD":
                with open(p, "rb") as fp:
                    while True:
                        blk = fp.read(65536)
                        if not blk:
                            break
                        self.wfile.write(blk)

        def _fs_dirs(self, raw: str) -> None:
            p = Path(raw or "/").expanduser()
            if not p.is_absolute():
                p = Path("/") / p
            try:
                p = p.resolve()
            except OSError:
                pass
            if not p.is_dir():
                self._err(404, f"目录不存在: {p}")
                return
            dirs: list[str] = []
            try:
                with os.scandir(p) as it:
                    for e in it:
                        try:
                            if e.is_dir(follow_symlinks=True) and not e.name.startswith("."):
                                dirs.append(e.name)
                        except OSError:
                            continue
            except OSError as exc:
                self._err(403, f"无法读取目录: {exc}")
                return
            dirs.sort(key=str.casefold)
            parent = str(p.parent) if p.parent != p else None
            self._json(200, {"path": str(p), "parent": parent, "dirs": dirs[:800], "truncated": len(dirs) > 800})

        def _cron_preview(self, expr: str) -> None:
            try:
                ce = parse_cron(expr)
            except CronError as exc:
                self._json(200, {"ok": False, "error": str(exc)})
                return
            from datetime import datetime

            runs: list[str] = []
            cur = datetime.now()
            for _ in range(5):
                n = ce.next_after(cur)
                if n is None:
                    break
                runs.append(n.strftime("%Y-%m-%d %H:%M"))
                cur = n
            self._json(200, {"ok": True, "expr": ce.expr, "next_runs": runs})

        def _sse(self, since: int) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("Connection", "close")
            self._common_headers()
            self.end_headers()
            self.close_connection = True
            cur0 = app.tasks.current()
            last_state = ((cur0 or {}).get("id"), (cur0 or {}).get("status"))
            init = json.dumps({"seq": since, "task": cur0}, ensure_ascii=False, default=_json_default)
            self.wfile.write(f"retry: 3000\ndata: {init}\n\n".encode("utf-8"))
            self.wfile.flush()
            deadline = time.time() + 3600
            while time.time() < deadline:
                lines, seq = app.tasks.wait_lines(since, timeout=12.0)
                cur = app.tasks.current()
                state_key = (cur or {}).get("id"), (cur or {}).get("status")
                payload: dict[str, Any] = {"seq": seq}
                if lines:
                    payload["lines"] = [[s, t] for s, t in lines[-1500:]]
                    since = lines[-1][0]
                if lines or state_key != last_state:
                    payload["task"] = cur
                    last_state = state_key
                    data = json.dumps(payload, ensure_ascii=False, default=_json_default)
                    self.wfile.write(f"data: {data}\n\n".encode("utf-8"))
                else:
                    self.wfile.write(b": ping\n\n")
                self.wfile.flush()

    return Handler


def reset_admin_password(cfg: HubConfig) -> str:
    store = AuthStore(cfg.db_path.parent / "web_auth.json")
    store.load_or_init()
    return store.reset_random()


def serve_web(cfg: HubConfig, *, host: Optional[str] = None, port: Optional[int] = None, logger: Logger) -> int:
    app = WebApp(cfg, logger)
    init_pwd = app.auth.load_or_init()
    if init_pwd:
        # 先于端口绑定输出，避免绑定失败时初始密码丢失
        logger.warning("[hub115-web] 首次启动已生成管理员初始密码: %s （登录后请在「系统设置」修改）", init_pwd)
    bind_host = str(host or cfg.web.host or "0.0.0.0").strip()
    bind_port = int(port or cfg.web.port or 8099)
    httpd = _Server((bind_host, bind_port), _make_handler(app, verbose=logger.isEnabledFor(10)))

    def _shutdown(signum, _frame):
        logger.info("[hub115-web] 收到信号 %s，正在关闭管理面板...", signum)
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    for sig in (getattr(signal, "SIGINT", None), getattr(signal, "SIGTERM", None)):
        if sig is not None:
            try:
                signal.signal(sig, _shutdown)
            except Exception:
                pass

    app.scheduler.start()
    app.webhook.sync()
    app.emby_delete.sync()
    app.telegram.sync()
    app.life_runner.start()
    app.telegram_bot.sync()
    app.meta_upload.start()
    app.drive_applier.start()
    app.rapid_runner.start()
    app.tidy_runner.start()
    app.backup_scheduler.start()
    app.gdpool.start()

    def _prewarm_bg() -> None:
        time.sleep(1.5)
        try:
            n_m = app.drive.prewarm_emby_index()
            if n_m > 0:
                logger.info("[hub115-web] 已后台预热 %d 个 Emby 映射目录统计索引（0ms 秒开就绪）", n_m)
        except Exception:
            pass

    threading.Thread(target=_prewarm_bg, name="hub115-prewarm", daemon=True).start()
    logger.info(
        "[hub115-web] 管理面板已启动: http://%s:%s | config=%s | 定时计划 %d 个 | 实时增量=%s",
        bind_host,
        bind_port,
        cfg.config_path,
        len(cfg.web.schedules),
        "开" if cfg.life.enabled else "关",
    )
    try:
        httpd.serve_forever(poll_interval=0.5)
    finally:
        app.media.close()
        app.close_p115_drives()
        app.p115_extra.close()
        app.storage.close()
        app.p115_uploads.close()
        app.gdpool.stop()
        app.backup_scheduler.stop()
        app.tidy_runner.stop()
        app.rapid_runner.stop()
        app.gdrive.close()
        app.emby_delete.stop()
        app.drive_applier.stop()
        app.drive.close()
        app.life_runner.stop()
        app.meta_upload.stop()
        app.scheduler.stop()
        app.webhook.stop()
        app.telegram.stop()
        app.telegram_bot.stop()
        app.tasks.shutdown()
        app.accounts.close_all()
        app.ipgeo.shutdown()
        httpd.server_close()
        logger.info("[hub115-web] 管理面板已停止")
    return 0


__all__ = ["WebApp", "serve_web", "reset_admin_password"]
