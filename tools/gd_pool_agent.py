#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
hub115 GD 号池 London Worker Agent（100% 纯 Python 标准库 + rclone）：
  - 读取本地配置，把 hub115 账号（drive_id / name / email）映射到本机 rclone 配置、remote 与 team_drive；
  - 轮询 /api/gdpool/agent/claim 领取文件，用 rclone copyto 直接写入目标共享盘（不落中转盘）；
  - 每 ~10 秒上报心跳（当前文件、已传字节、速度、完成/总数），定期上报进度；
  - 文件完成/失败上报，识别 userRateLimitExceeded / quota 并单独上报 error_kind=quota；
  - 每个账号一个独立执行切片（各自一个 rclone 子进程），网络失败指数退避重连；
  - 进程重启后重新 claim 服务端未完成任务，rclone copyto 会跳过已存在且一致的文件，安全续跑；
  - 凭据只留在本机 rclone 配置中，任何日志都不输出 Agent Token。
"""

from __future__ import annotations

import argparse
import json
import os
import posixpath
import re
import select
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

VERSION = "1.0.0"

QUOTA_MARKERS = (
    "userratelimitexceeded",
    "ratelimitexceeded",
    "quotaexceeded",
    "storagequotaexceeded",
    "daily limit exceeded",
    "quota",
)
FATAL_MARKERS = (
    "invalid_grant",
    "invalid credentials",
    "unauthorized_client",
    "invalid_client",
    "access_denied",
    "permission_denied",
    "insufficient permission",
    "directory not found",
    "not found",
    "no such file or directory",
    "doesn't exist",
    "does not exist",
)


def log(msg: str) -> None:
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] [gd-pool-agent] {msg}", file=sys.stderr, flush=True)


# ---------------------------------------------------------------- rclone 输出解析

_UNIT_POWERS = {"k": 1, "m": 2, "g": 3, "t": 4, "p": 5, "e": 6}


def parse_size_bytes(num: str, unit: str) -> Optional[int]:
    """把 rclone 人类可读单位（KiB/MiB/GiB/KB/MB/GB/Bytes）转换为字节数。"""
    try:
        v = float(num)
    except (TypeError, ValueError):
        return None
    u = str(unit or "").strip().lower()
    if u in ("b", "byte", "bytes"):
        return int(v)
    if u.endswith("ib") and len(u) == 3 and u[0] in _UNIT_POWERS:
        return int(v * (1024 ** _UNIT_POWERS[u[0]]))
    if u.endswith("b") and len(u) == 2 and u[0] in _UNIT_POWERS:
        return int(v * (1000 ** _UNIT_POWERS[u[0]]))
    return None


def _extract_msg(line: str) -> str:
    txt = str(line or "").strip()
    if not txt:
        return ""
    if txt.startswith("{"):
        try:
            obj = json.loads(txt)
            if isinstance(obj, dict):
                for key in ("msg", "message"):
                    if obj.get(key) is not None:
                        return str(obj.get(key))
        except (ValueError, TypeError):
            pass
    return txt


_PAIR_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*([A-Za-z]+)\s*/\s*([0-9]+(?:\.[0-9]+)?)\s*([A-Za-z]+)")
_SPEED_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*([A-Za-z]+)/s\b")
_SIZE_TOKEN_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*([A-Za-z]+)")


def parse_rclone_stats_line(line: str) -> Optional[dict[str, float]]:
    """
    解析 rclone --use-json-log --stats-one-line 统计日志，返回
    {"bytes": 已传字节, "total": 总字节（未知为 0）, "speed": 字节/秒}；非统计行返回 None。
    """
    msg = _extract_msg(line)
    if not msg:
        return None
    low = msg.lower()
    if not any(k in low for k in ("transferred", "eta", "/s")) and not ("/" in msg and "%" in msg):
        return None
    transferred: Optional[int] = None
    total: Optional[int] = None
    for m in _PAIR_RE.finditer(msg):
        left = parse_size_bytes(m.group(1), m.group(2))
        right = parse_size_bytes(m.group(3), m.group(4))
        if left is not None and right is not None:
            transferred, total = left, right
            break
    if transferred is None:
        pos = low.find("transferred")
        if pos >= 0:
            seg = msg[pos:]
            for m in _SIZE_TOKEN_RE.finditer(seg):
                val = parse_size_bytes(m.group(1), m.group(2))
                if val is not None:
                    transferred = val
                    break
    if transferred is None:
        return None
    speed = 0.0
    sm = _SPEED_RE.search(msg)
    if sm:
        sv = parse_size_bytes(sm.group(1), sm.group(2))
        if sv is not None:
            speed = float(sv)
    return {"bytes": float(transferred), "total": float(total or 0), "speed": speed}


def classify_rclone_error(text: str) -> str:
    """把 rclone 失败输出归类为 quota / fatal / transient。"""
    low = str(text or "").lower()
    if any(m in low for m in QUOTA_MARKERS):
        return "quota"
    if any(m in low for m in FATAL_MARKERS):
        return "fatal"
    return "transient"


# ---------------------------------------------------------------- rclone 配置合成

_SECTION_RE = re.compile(r"^\s*\[(.+?)\]\s*$")


def extract_remote_section(config_text: str, remote: str) -> list[str]:
    """从 rclone.conf 文本提取指定 remote 段的配置行（不含段头）。"""
    want = str(remote or "").strip()
    if not want:
        raise ValueError("rclone remote 名不能为空")
    current: Optional[str] = None
    buf: list[str] = []
    found: Optional[list[str]] = None
    for line in config_text.splitlines():
        m = _SECTION_RE.match(line)
        if m:
            if current == want:
                found = buf[:]
                break
            current = m.group(1).strip()
            buf = []
            continue
        if current == want:
            buf.append(line)
    if found is None and current == want:
        found = buf[:]
    if found is None:
        raise ValueError(f"rclone 配置中找不到 remote: {want}")
    return found


def override_section(lines: list[str], overrides: dict[str, Optional[str]]) -> list[str]:
    """覆盖/删除段内指定 key（value 为 None 表示删除该 key）。"""
    lower_map = {k.lower(): v for k, v in overrides.items()}
    out: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith(("#", ";")) and "=" in line:
            key = line.split("=", 1)[0].strip().lower()
            if key in lower_map:
                continue
        out.append(line)
    for key, val in overrides.items():
        if val is not None and str(val) != "":
            out.append(f"{key} = {val}")
    return out


def join_remote_path(base: str, rel: str) -> str:
    b = str(base or "").strip().strip("/")
    r = str(rel or "").strip().lstrip("/")
    return f"{b}/{r}" if b else r


def safe_rel_path(rel: str) -> str:
    s = str(rel or "").strip().replace("\\", "/")
    if not s or s.startswith("/"):
        raise ValueError(f"非法相对路径: {rel!r}")
    parts = []
    for p in s.split("/"):
        if p in ("", "."):
            continue
        if p == "..":
            raise ValueError(f"非法相对路径: {rel!r}")
        parts.append(p)
    if not parts:
        raise ValueError(f"非法相对路径: {rel!r}")
    return "/".join(parts)


class RcloneConfigError(RuntimeError):
    pass


# ---------------------------------------------------------------- 配置与运行状态

@dataclass
class AccountCfg:
    drive_id: int
    name: str
    email: str
    rclone_config: Path
    remote: str
    team_drive: str = ""
    source_remote: str = ""
    enabled: bool = True


@dataclass
class AgentConfig:
    hub115_url: str
    worker_id: str
    token: str
    accounts: list[AccountCfg]
    token_file: str = ""
    hostname: str = ""
    proxy_url: str = ""
    rclone_bin: str = "rclone"
    transfers: int = 4
    checkers: int = 8
    stats_interval: float = 5.0
    heartbeat_interval: float = 10.0
    poll_interval: float = 3.0
    retries: int = 1
    rclone_extra_args: list[str] = field(default_factory=list)
    tmp_dir: str = ""
    timeout_seconds: float = 20.0


def load_config(path: Path) -> AgentConfig:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("配置文件必须为 JSON 对象")
    url = str(raw.get("hub115_url") or "").strip().rstrip("/")
    if not url:
        raise ValueError("配置缺少 hub115_url")
    accounts: list[AccountCfg] = []
    seen: set[int] = set()
    for item in raw.get("accounts") or []:
        if not isinstance(item, dict):
            raise ValueError("accounts 项必须为对象")
        did = int(item.get("drive_id") or 0)
        if did <= 0:
            raise ValueError("accounts.drive_id 必须为正整数")
        if did in seen:
            raise ValueError(f"accounts.drive_id 重复: {did}")
        seen.add(did)
        rconf = str(item.get("rclone_config") or "").strip()
        remote = str(item.get("remote") or "").strip()
        if not rconf or not remote:
            raise ValueError(f"drive_id={did} 缺少 rclone_config 或 remote")
        accounts.append(
            AccountCfg(
                drive_id=did,
                name=str(item.get("name") or "").strip(),
                email=str(item.get("email") or "").strip(),
                rclone_config=Path(rconf).expanduser(),
                remote=remote,
                team_drive=str(item.get("team_drive") or "").strip(),
                source_remote=str(item.get("source_remote") or "").strip(),
                enabled=bool(item.get("enabled", True)),
            )
        )
    if not accounts:
        raise ValueError("accounts 不能为空")
    token_file = str(raw.get("token_file") or "").strip()
    token = ""
    if token_file:
        tp = Path(token_file).expanduser()
        if not tp.is_file():
            raise ValueError(f"token_file 不存在: {tp}")
        try:
            mode = tp.stat().st_mode & 0o077
            if mode:
                log(f"警告：{tp} 权限过宽（建议 chmod 600），已继续运行")
        except OSError:
            pass
        token = tp.read_text(encoding="utf-8").strip()
    else:
        env_name = str(raw.get("token_env") or "HUB115_GD_AGENT_TOKEN").strip()
        token = os.environ.get(env_name, "").strip()
    if not token:
        raise ValueError("缺少 Agent Token（配置 token_file 或设置环境变量 HUB115_GD_AGENT_TOKEN）")

    proxy_url = str(raw.get("proxy_url") or raw.get("socks_proxy_url") or raw.get("socks_proxy") or "").strip()
    if proxy_url and not proxy_url.lower().startswith(("socks5://", "socks5h://", "http://", "https://")):
        raise ValueError("proxy_url 必须以 socks5:// / socks5h:// / http:// / https:// 开头")
    transfers = max(1, min(64, int(raw.get("transfers") or 4)))
    checkers = max(1, min(64, int(raw.get("checkers") or 8)))
    stats_interval = max(1.0, min(120.0, float(raw.get("stats_interval_seconds") or 5.0)))
    heartbeat_interval = max(3.0, min(120.0, float(raw.get("heartbeat_interval_seconds") or 10.0)))
    poll_interval = max(0.5, min(60.0, float(raw.get("poll_interval_seconds") or 3.0)))
    retries = max(0, min(10, int(raw.get("retries") if raw.get("retries") is not None else 1)))
    extra = raw.get("rclone_extra_args") or []
    if not isinstance(extra, list):
        raise ValueError("rclone_extra_args 必须为数组")
    return AgentConfig(
        hub115_url=url,
        worker_id=str(raw.get("worker_id") or socket.gethostname()).strip(),
        token=token,
        accounts=accounts,
        token_file=token_file,
        hostname=str(raw.get("hostname") or socket.gethostname()).strip(),
        proxy_url=proxy_url,
        rclone_bin=str(raw.get("rclone_bin") or "rclone").strip() or "rclone",
        transfers=transfers,
        checkers=checkers,
        stats_interval=stats_interval,
        heartbeat_interval=heartbeat_interval,
        poll_interval=poll_interval,
        retries=retries,
        rclone_extra_args=[str(x) for x in extra],
        tmp_dir=str(raw.get("tmp_dir") or "").strip(),
        timeout_seconds=max(3.0, min(120.0, float(raw.get("http_timeout_seconds") or 20.0))),
    )


class HubAuthError(RuntimeError):
    pass


class HubClient:
    def __init__(self, base_url: str, token: str, *, timeout: float = 20.0):
        self.base_url = base_url.rstrip("/")
        self._token = token
        self.timeout = timeout

    def post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        req = urllib.request.Request(
            self.base_url + path,
            data=data,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self._token}",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                body = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                raise HubAuthError("HTTP 401") from None
            try:
                detail = exc.read().decode("utf-8", errors="replace")[:300]
            except Exception:
                detail = ""
            raise RuntimeError(f"HTTP {exc.code}: {detail}") from None
        except urllib.error.URLError as exc:
            raise RuntimeError(f"连接 hub115 失败: {exc.reason}") from None
        try:
            obj = json.loads(body)
        except ValueError as exc:
            raise RuntimeError(f"hub115 返回非 JSON: {body[:120]}") from exc
        if not isinstance(obj, dict):
            raise RuntimeError("hub115 返回格式异常")
        if obj.get("ok") is False:
            raise RuntimeError(str(obj.get("error") or "hub115 返回失败"))
        return obj


class AccountStatus:
    def __init__(self, cfg: AccountCfg):
        self.cfg = cfg
        self._lock = threading.Lock()
        self.state = "idle"
        self.current_file_id: Optional[int] = None
        self.current_path = ""
        self.bytes_done = 0
        self.size = 0
        self.speed = 0.0
        self.files_done = 0
        self.files_total = 0
        self.error = ""
        self._claimed: set[int] = set()
        self._done: set[int] = set()

    def mark_claimed(self, file_id: int) -> None:
        with self._lock:
            self._claimed.add(int(file_id))
            self.files_total = len(self._claimed)
            self.files_done = len(self._done)

    def mark_done(self, file_id: int) -> None:
        with self._lock:
            self._done.add(int(file_id))
            self.files_done = len(self._done)

    def update(self, **kw: Any) -> None:
        with self._lock:
            for k, v in kw.items():
                if hasattr(self, k):
                    setattr(self, k, v)
            self.files_done = len(self._done)
            self.files_total = len(self._claimed)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "drive_id": self.cfg.drive_id,
                "state": self.state,
                "current_file_id": self.current_file_id,
                "current_path": self.current_path,
                "bytes_done": int(self.bytes_done or 0),
                "size": int(self.size or 0),
                "speed": round(float(self.speed or 0.0), 2),
                "files_done": int(self.files_done or 0),
                "files_total": int(self.files_total or 0),
                "error": self.error[:300],
            }


class WorkerAgent:
    def __init__(self, cfg: AgentConfig):
        self.cfg = cfg
        self.client = HubClient(cfg.hub115_url, cfg.token, timeout=cfg.timeout_seconds)
        self.stop_event = threading.Event()
        self._stop_files_lock = threading.Lock()
        self._stop_files: set[int] = set()
        self.accounts_by_drive = {a.drive_id: a for a in cfg.accounts}
        self.statuses = {a.drive_id: AccountStatus(a) for a in cfg.accounts}
        self._log_lock = threading.Lock()
        self._last_log: dict[str, float] = {}

    # ------------------------------------------------------------ 日志与停止
    def _throttled_log(self, key: str, msg: str, interval: float = 20.0) -> None:
        now = time.monotonic()
        with self._log_lock:
            if now - self._last_log.get(key, 0.0) < interval:
                return
            self._last_log[key] = now
        log(msg)

    def request_stop(self) -> None:
        self.stop_event.set()

    def add_stop_file(self, file_id: int) -> None:
        with self._stop_files_lock:
            self._stop_files.add(int(file_id))

    def clear_stop_file(self, file_id: int) -> None:
        with self._stop_files_lock:
            self._stop_files.discard(int(file_id))

    def is_stop_file(self, file_id: int) -> bool:
        with self._stop_files_lock:
            return int(file_id) in self._stop_files

    # ------------------------------------------------------------ 心跳
    def heartbeat_payload(self) -> dict[str, Any]:
        return {
            "worker_id": self.cfg.worker_id,
            "hostname": self.cfg.hostname,
            "version": VERSION,
            "accounts": [st.snapshot() for st in self.statuses.values()],
        }

    def _heartbeat_loop(self) -> None:
        delay = self.cfg.heartbeat_interval
        first = True
        connected = False
        while not self.stop_event.is_set():
            if not first:
                if self.stop_event.wait(delay):
                    break
            first = False
            try:
                resp = self.client.post("/api/gdpool/agent/heartbeat", self.heartbeat_payload())
                for fid in resp.get("stop_files") or []:
                    try:
                        self.add_stop_file(int(fid))
                    except (TypeError, ValueError):
                        pass
                delay = self.cfg.heartbeat_interval
                if not connected:
                    log(f"已连接 hub115：{self.cfg.hub115_url}")
                connected = True
            except HubAuthError:
                self._throttled_log("hb_auth", "心跳认证失败（HTTP 401）：请检查 Agent Token 是否与面板一致", 30.0)
                connected = False
                delay = min(60.0, max(self.cfg.heartbeat_interval, delay * 1.7))
            except Exception as exc:
                self._throttled_log("hb_err", f"心跳失败，将退避重连：{exc}", 15.0)
                connected = False
                delay = min(60.0, max(self.cfg.heartbeat_interval, delay * 1.7))

    # ------------------------------------------------------------ rclone 执行
    def rclone_env(self) -> dict[str, str]:
        env = os.environ.copy()
        if self.cfg.proxy_url:
            for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
                env[key] = self.cfg.proxy_url
        return env

    def _materialize_rclone_config(self, item: dict[str, Any], tmp_dir: str) -> tuple[str, str, str]:
        """
        生成一次性合并 rclone 配置（0600，结束即删），返回 (tmp_conf, source_arg, dest_arg)。
        source 为目标账号 remote 对应的 hub115_src/hub115_dst 或本地绝对路径。
        """
        source = item.get("source") or {}
        target = item.get("target") or {}
        rel = safe_rel_path(item.get("rel_path") or "")
        target_drive_id = int(
            self._drive_id_for_target(item) or 0
        )
        acct = self.accounts_by_drive.get(target_drive_id)
        if acct is None:
            raise RcloneConfigError(f"Agent 配置缺少目标账号 drive_id={target_drive_id}")
        if not acct.rclone_config.is_file():
            raise RcloneConfigError(f"rclone 配置不存在: {acct.rclone_config}")
        dst_text = acct.rclone_config.read_text(encoding="utf-8")
        dst_lines = override_section(
            extract_remote_section(dst_text, acct.remote),
            {
                "team_drive": str(target.get("shared_drive_id") or acct.team_drive or "") or None,
                "root_folder_id": str(target.get("folder_id") or "") or None,
            },
        )
        sections: list[str] = []
        src_arg = ""
        source_kind = str(source.get("kind") or "local")
        if source_kind == "gd":
            src_drive_id = int(source.get("drive_id") or 0)
            src_acct = self.accounts_by_drive.get(src_drive_id)
            if src_acct is None:
                raise RcloneConfigError(f"Agent 配置缺少源账号 drive_id={src_drive_id}")
            if not src_acct.rclone_config.is_file():
                raise RcloneConfigError(f"源 rclone 配置不存在: {src_acct.rclone_config}")
            src_text = src_acct.rclone_config.read_text(encoding="utf-8")
            overrides: dict[str, Optional[str]] = {}
            if not src_acct.source_remote:
                overrides["team_drive"] = src_acct.team_drive or None
            if source.get("folder_id") or not src_acct.source_remote:
                overrides["root_folder_id"] = str(source.get("folder_id") or "") or None
            src_lines = override_section(
                extract_remote_section(src_text, src_acct.source_remote or src_acct.remote),
                overrides,
            )
            sections.append("[hub115_src]\n" + "\n".join(src_lines))
            base = "" if source.get("folder_id") else str(source.get("folder_path") or "")
            src_path = join_remote_path(base, rel)
            src_arg = f"hub115_src:{src_path}"
        else:
            local_base = str(source.get("local_path") or "").strip()
            if not local_base or not local_base.startswith("/"):
                raise RcloneConfigError("本地源缺少绝对路径 local_path")
            src_local = posixpath.join(local_base.rstrip("/"), rel)
            if not os.path.exists(src_local):
                raise FileNotFoundError(f"本地源文件不存在: {src_local}")
            src_arg = src_local
        sections.append("[hub115_dst]\n" + "\n".join(dst_lines))
        tgt_base = "" if target.get("folder_id") else str(target.get("folder_path") or "")
        dst_path = join_remote_path(tgt_base, rel)
        dst_arg = f"hub115_dst:{dst_path}"

        fd, conf_path = tempfile.mkstemp(prefix="hub115-gdpool-", suffix=".conf", dir=tmp_dir or None)
        try:
            try:
                os.fchmod(fd, 0o600)
            except (AttributeError, OSError):
                pass
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write("\n\n".join(sections) + "\n")
        except Exception:
            try:
                os.unlink(conf_path)
            except OSError:
                pass
            raise
        return conf_path, src_arg, dst_arg

    def _drive_id_for_target(self, item: dict[str, Any]) -> int:
        # claim 返回的 item 不含目标账号 id，但源/目标账号映射由服务端按账号分配；
        # claim 响应会带 target_drive_id（见服务端 agent_claim）。
        did = item.get("target_drive_id") or item.get("drive_id")
        try:
            return int(did or 0)
        except (TypeError, ValueError):
            return 0

    def _build_command(self, item: dict[str, Any], tmp_conf: str, src_arg: str, dst_arg: str) -> list[str]:
        source = item.get("source") or {}
        cmd = [
            self.cfg.rclone_bin,
            "copyto",
            src_arg,
            dst_arg,
            "--config",
            tmp_conf,
            "--transfers",
            str(self.cfg.transfers),
            "--checkers",
            str(self.cfg.checkers),
            "--use-json-log",
            "--stats",
            f"{self.cfg.stats_interval:g}s",
            "--stats-one-line",
            "--stats-log-level",
            "NOTICE",
            "--log-level",
            "INFO",
            "--retries",
            str(self.cfg.retries),
            "--low-level-retries",
            "2",
        ]
        if str(source.get("kind") or "local") == "gd":
            # A separate source may not be readable by the destination identity.
            if not self.accounts_by_drive[int(source["drive_id"])].source_remote:
                cmd.append("--drive-server-side-across-configs")
        cmd.extend(self.cfg.rclone_extra_args)
        return cmd

    @staticmethod
    def _terminate_proc(proc: subprocess.Popen[str]) -> None:
        if proc.poll() is not None:
            return
        try:
            proc.terminate()
        except OSError:
            pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except OSError:
                pass
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                pass

    def _send_progress(self, acct: AccountCfg, file_id: int, bytes_done: int) -> None:
        try:
            resp = self.client.post(
                "/api/gdpool/agent/progress",
                {
                    "worker_id": self.cfg.worker_id,
                    "drive_id": acct.drive_id,
                    "file_id": int(file_id),
                    "bytes_done": int(bytes_done),
                },
            )
            if resp.get("stop"):
                self.add_stop_file(file_id)
        except HubAuthError:
            self._throttled_log(f"prog_auth_{acct.drive_id}", "进度上报认证失败（HTTP 401）", 30.0)
        except Exception as exc:
            self._throttled_log(f"prog_err_{acct.drive_id}", f"进度上报失败：{exc}", 20.0)

    def _post_file_event(self, payload: dict[str, Any], *, attempts: int = 4) -> bool:
        delay = 1.0
        for i in range(attempts):
            if self.stop_event.is_set():
                return False
            try:
                self.client.post("/api/gdpool/agent/file", payload)
                return True
            except HubAuthError:
                self._throttled_log("file_auth", "文件结果上报认证失败（HTTP 401）", 30.0)
                return False
            except Exception as exc:
                self._throttled_log("file_err", f"文件结果上报失败：{exc}", 15.0)
                if i + 1 < attempts and self.stop_event.wait(delay):
                    return False
                delay = min(15.0, delay * 2.0)
        return False

    def _run_item(self, acct: AccountCfg, status: AccountStatus, item: dict[str, Any]) -> None:
        file_id = int(item.get("file_id") or 0)
        rel = str(item.get("rel_path") or "")
        size = max(0, int(item.get("size") or 0))
        base_done = max(0, int(item.get("bytes_done") or 0))
        status.mark_claimed(file_id)
        status.update(
            state="preparing",
            current_file_id=file_id,
            current_path=rel,
            bytes_done=base_done,
            size=size,
            speed=0.0,
            error="",
        )
        self.clear_stop_file(file_id)
        tmp_conf = ""
        proc: Optional[subprocess.Popen[str]] = None
        try:
            tmp_conf, src_arg, dst_arg = self._materialize_rclone_config(item, self.cfg.tmp_dir)
            cmd = self._build_command(item, tmp_conf, src_arg, dst_arg)
        except (RcloneConfigError, FileNotFoundError) as exc:
            if tmp_conf:
                try:
                    os.unlink(tmp_conf)
                except OSError:
                    pass
            msg = str(exc)
            log(f"[{acct.name or acct.drive_id}] 准备失败：{msg}")
            self._post_file_event(
                {
                    "worker_id": self.cfg.worker_id,
                    "drive_id": acct.drive_id,
                    "file_id": file_id,
                    "status": "error",
                    "error": msg[:400],
                    "error_kind": "fatal",
                }
            )
            status.update(state="idle", current_file_id=None, current_path="", speed=0.0, error=msg[:300])
            return
        except Exception as exc:
            if tmp_conf:
                try:
                    os.unlink(tmp_conf)
                except OSError:
                    pass
            msg = f"{type(exc).__name__}: {exc}"
            log(f"[{acct.name or acct.drive_id}] 准备异常：{msg}")
            self._post_file_event(
                {
                    "worker_id": self.cfg.worker_id,
                    "drive_id": acct.drive_id,
                    "file_id": file_id,
                    "status": "error",
                    "error": msg[:400],
                    "error_kind": "transient",
                }
            )
            status.update(state="idle", current_file_id=None, current_path="", speed=0.0, error=msg[:300])
            return

        local_done = base_done
        observed_size = size
        last_report_at = 0.0
        last_sample_at = time.monotonic()
        last_sample_bytes = local_done
        tail: deque[str] = deque(maxlen=60)
        stopped_by_server = False
        try:
            status.update(state="uploading")
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    bufsize=1,
                    env=self.rclone_env(),
                )
            except OSError as exc:
                msg = f"启动 rclone 失败: {exc}"
                log(f"[{acct.name or acct.drive_id}] {msg}")
                self._post_file_event(
                    {
                        "worker_id": self.cfg.worker_id,
                        "drive_id": acct.drive_id,
                        "file_id": file_id,
                        "status": "error",
                        "error": msg[:400],
                        "error_kind": "fatal",
                    }
                )
                status.update(state="idle", current_file_id=None, current_path="", speed=0.0, error=msg[:300])
                return

            assert proc.stdout is not None
            while True:
                if self.stop_event.is_set() or self.is_stop_file(file_id):
                    stopped_by_server = True
                    self._terminate_proc(proc)
                    break
                try:
                    ready, _, _ = select.select([proc.stdout], [], [], 0.5)
                except (ValueError, OSError):
                    ready = []
                if ready:
                    line = proc.stdout.readline()
                    if line:
                        tail.append(line.rstrip("\n"))
                        parsed = parse_rclone_stats_line(line)
                        if parsed is not None:
                            now_mono = time.monotonic()
                            tot = int(parsed.get("total") or 0)
                            if tot > observed_size:
                                observed_size = tot
                            b = int(parsed["bytes"])
                            if size > 0:
                                b = min(size, b)
                            if b > local_done:
                                local_done = b
                            dt = max(0.001, now_mono - last_sample_at)
                            sp = float(parsed.get("speed") or 0.0)
                            if sp <= 0.0 and local_done >= last_sample_bytes:
                                sp = (local_done - last_sample_bytes) / dt
                            status.update(
                                bytes_done=max(base_done, local_done),
                                size=size if size > 0 else observed_size,
                                speed=sp,
                            )
                            last_sample_at = now_mono
                            last_sample_bytes = local_done
                            if now_mono - last_report_at >= max(1.5, self.cfg.stats_interval * 0.5):
                                last_report_at = now_mono
                                self._send_progress(acct, file_id, local_done)
                        continue
                if proc.poll() is not None:
                    # 读取剩余输出
                    try:
                        for line in proc.stdout:
                            tail.append(line.rstrip("\n"))
                            parsed = parse_rclone_stats_line(line)
                            if parsed is not None:
                                tot = int(parsed.get("total") or 0)
                                if tot > observed_size:
                                    observed_size = tot
                                b = int(parsed["bytes"])
                                if size > 0:
                                    b = min(size, b)
                                local_done = max(local_done, b)
                    except Exception:
                        pass
                    break
                # 即使没有新统计行，也在固定间隔内发送一次当前进度/接收 stop 指令
                now_mono = time.monotonic()
                if local_done > base_done and now_mono - last_report_at >= self.cfg.stats_interval:
                    last_report_at = now_mono
                    self._send_progress(acct, file_id, local_done)
                    if self.is_stop_file(file_id):
                        stopped_by_server = True
                        self._terminate_proc(proc)
                        break

            if stopped_by_server:
                log(f"[{acct.name or acct.drive_id}] 已按服务端指令停止 {rel}")
                status.update(
                    state="idle",
                    current_file_id=None,
                    current_path="",
                    bytes_done=max(base_done, local_done),
                    speed=0.0,
                )
                return

            rc = proc.wait()
            if rc == 0:
                final_bytes = size if size > 0 else max(local_done, base_done, observed_size)
                status.update(state="finalizing", bytes_done=final_bytes, speed=0.0)
                ok = self._post_file_event(
                    {
                        "worker_id": self.cfg.worker_id,
                        "drive_id": acct.drive_id,
                        "file_id": file_id,
                        "status": "done",
                        "bytes_done": final_bytes,
                    }
                )
                if ok:
                    status.mark_done(file_id)
                    log(f"[{acct.name or acct.drive_id}] 完成 {rel} ({final_bytes} B)")
                    status.update(state="idle", current_file_id=None, current_path="", speed=0.0, error="")
                else:
                    # 未确认上报成功：保留在服务端 uploading，下一轮重新 claim（rclone 会跳过已完整文件）
                    status.update(state="idle", current_file_id=None, current_path="", speed=0.0)
                return

            combined = "\n".join(list(tail)[-30:]) or f"rclone exited with code {rc}"
            kind = classify_rclone_error(combined)
            err_line = combined.strip().splitlines()[-1][:400] if combined.strip() else f"rclone exit {rc}"
            log(f"[{acct.name or acct.drive_id}] 失败 {rel} rc={rc} kind={kind}: {err_line[:200]}")
            self._post_file_event(
                {
                    "worker_id": self.cfg.worker_id,
                    "drive_id": acct.drive_id,
                    "file_id": file_id,
                    "status": "error",
                    "error": err_line,
                    "error_kind": kind,
                }
            )
            status.update(
                state="idle",
                current_file_id=None,
                current_path="",
                speed=0.0,
                error=err_line[:300],
            )
        finally:
            if proc is not None and proc.poll() is None:
                self._terminate_proc(proc)
            if proc is not None and proc.stdout is not None:
                try:
                    proc.stdout.close()
                except Exception:
                    pass
            if tmp_conf:
                try:
                    os.unlink(tmp_conf)
                except OSError:
                    pass
            if status.current_file_id == file_id:
                status.update(state="idle", current_file_id=None, current_path="", speed=0.0)
            self.clear_stop_file(file_id)

    def _account_loop(self, acct: AccountCfg) -> None:
        status = self.statuses[acct.drive_id]
        label = acct.name or acct.email or f"drive#{acct.drive_id}"
        delay = self.cfg.poll_interval
        while not self.stop_event.is_set():
            try:
                resp = self.client.post(
                    "/api/gdpool/agent/claim",
                    {"worker_id": self.cfg.worker_id, "drive_id": acct.drive_id},
                )
                delay = self.cfg.poll_interval
            except HubAuthError:
                self._throttled_log(f"claim_auth_{acct.drive_id}", f"[{label}] 领取任务认证失败（HTTP 401）", 30.0)
                if self.stop_event.wait(min(60.0, delay)):
                    break
                delay = min(60.0, max(self.cfg.poll_interval, delay * 1.7))
                continue
            except Exception as exc:
                self._throttled_log(f"claim_err_{acct.drive_id}", f"[{label}] 领取任务失败，将重连：{exc}", 15.0)
                if self.stop_event.wait(delay):
                    break
                delay = min(60.0, max(self.cfg.poll_interval, delay * 1.7))
                continue

            item = resp.get("item")
            if not item:
                status.update(state="idle", current_file_id=None, current_path="", speed=0.0)
                if self.stop_event.wait(self.cfg.poll_interval):
                    break
                continue
            try:
                self._run_item(acct, status, item)
            except Exception as exc:
                log(f"[{label}] 处理任务异常：{type(exc).__name__}: {exc}")
                status.update(state="idle", current_file_id=None, current_path="", speed=0.0, error=str(exc)[:300])
                if self.stop_event.wait(2.0):
                    break

    def run(self) -> int:
        hb_thread = threading.Thread(target=self._heartbeat_loop, name="gdpool-heartbeat", daemon=True)
        acct_threads = [
            threading.Thread(target=self._account_loop, args=(acct,), name=f"gdpool-{acct.drive_id}", daemon=True)
            for acct in self.cfg.accounts
            if acct.enabled
        ]
        hb_thread.start()
        for th in acct_threads:
            th.start()
        log(
            f"启动 worker={self.cfg.worker_id} accounts={len(acct_threads)} "
            f"transfers={self.cfg.transfers} proxy={'on' if self.cfg.proxy_url else 'off'}"
        )
        try:
            while not self.stop_event.wait(0.5):
                if not any(th.is_alive() for th in acct_threads) and not hb_thread.is_alive():
                    break
        finally:
            self.stop_event.set()
            for th in acct_threads:
                th.join(timeout=8.0)
            hb_thread.join(timeout=3.0)
            log("已停止")
        return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="gd_pool_agent.py",
        description="hub115 GD 号池 London Worker Agent：领取任务并用 rclone 直传目标共享盘（标准库实现）",
    )
    parser.add_argument("-c", "--config", default=os.environ.get("HUB115_GD_AGENT_CONFIG", ""), help="Agent JSON 配置文件路径")
    parser.add_argument("--check", action="store_true", help="仅校验配置与 rclone 可执行文件并退出（不打印 Token）")
    parser.add_argument("--version", action="version", version=f"hub115 gd_pool_agent {VERSION}")
    args = parser.parse_args(argv)
    if not args.config:
        parser.error("必须通过 --config 或环境变量 HUB115_GD_AGENT_CONFIG 指定配置文件")
    try:
        cfg = load_config(Path(args.config))
    except Exception as exc:
        log(f"配置加载失败：{exc}")
        return 2
    if args.check:
        missing = [str(a.rclone_config) for a in cfg.accounts if not a.rclone_config.is_file()]
        log(
            f"配置有效：worker={cfg.worker_id} url={cfg.hub115_url} accounts={len(cfg.accounts)} "
            f"proxy={'on' if cfg.proxy_url else 'off'} transfers={cfg.transfers}"
        )
        if missing:
            log(f"警告：以下 rclone 配置不存在：{', '.join(missing)}")
            return 3
        return 0
    agent = WorkerAgent(cfg)

    def _on_signal(signum, _frame):
        log(f"收到信号 {signum}，正在停止...")
        agent.request_stop()

    for sig in (getattr(signal, "SIGINT", None), getattr(signal, "SIGTERM", None)):
        if sig is not None:
            try:
                signal.signal(sig, _on_signal)
            except Exception:
                pass
    return agent.run()


if __name__ == "__main__":
    raise SystemExit(main())
