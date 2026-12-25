# -*- coding: utf-8 -*-
"""GD 号池测试：滚动账本、容量/冷却、账本高水位、配额错误重分配、API 认证与 claim/complete 流程。"""

from __future__ import annotations

import http.client
import importlib.util
import json
import logging
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from hub115.core.config import load_config
from hub115.core.db import connect
from hub115.gdpool import GdPoolService, ledger, scheduler
from hub115.gdpool.ledger import GIB
from hub115.vault import Vault
from hub115.web.server import COOKIE_NAME, WebApp, _make_handler, _Server


class _Cfg:
    def __init__(self, db_path: Path):
        self.db_path = db_path


def _insert_drive(conn, name: str, email: str = "") -> int:
    cur = conn.execute(
        "INSERT INTO cloud_drives(kind, name, account_email, created_at, updated_at) VALUES ('gdrive', ?, ?, 1000, 1000)",
        (name, email or f"{name}@example.com"),
    )
    return int(cur.lastrowid)


def _new_service(tmp: Path, drive_names=("acc1", "acc2")) -> GdPoolService:
    db = tmp / "hub115.db"
    conn = connect(db, readonly=False)
    try:
        for nm in drive_names:
            _insert_drive(conn, nm)
    finally:
        conn.close()
    cfg = _Cfg(db)
    return GdPoolService(lambda: cfg, Vault(tmp / "vault.key"))


def _create_job(svc: GdPoolService, *, sizes=(1000,), kind="local", source_drive_id=0, now=100000) -> int:
    source = {"kind": kind, "local_path": "/data/src"}
    if kind == "gd":
        source = {"kind": "gd", "drive_id": source_drive_id, "folder_id": "srcfolder"}
    files = [{"path": f"f{i}.mkv", "size": sz} for i, sz in enumerate(sizes)]
    res = svc.create_job(
        {
            "name": "test-job",
            "source": source,
            "target": {"shared_drive_id": "0ASHARED", "folder_id": "dstfolder"},
            "files": files,
        },
        now=now,
    )
    return int(res["job_id"])


class TestGdPoolLedgerMath(unittest.TestCase):
    def test_rolling_window_math(self) -> None:
        now = 200000
        events = [
            (now - 86401, 100),  # 窗外
            (now - 86400, 200),  # 正好在窗口边界（不含）
            (now - 100, 300),
            (now, -50),  # 校准负值
        ]
        self.assertEqual(ledger.rolling_used(events, now), 250)
        self.assertEqual(ledger.rolling_used([(now - 10, -500)], now), 0)
        self.assertEqual(ledger.rolling_used([], now), 0)

    def test_capacity_and_cooldown_estimate(self) -> None:
        now = 500000
        cap = 1000
        events = [(now - 82800, 600)]  # 6 小时前用了 600，18 小时后过期
        self.assertEqual(ledger.rolling_used(events, now), 600)
        self.assertEqual(ledger.estimate_fit_at(events, cap, 300, now), now)
        self.assertEqual(ledger.estimate_fit_at(events, cap, 800, now), now + 3600)
        self.assertIsNone(ledger.estimate_fit_at(events, cap, 1200, now))
        # 多笔事件按时间顺序累加释放
        events2 = [(now - 7200, 300), (now - 3600, 300)]
        self.assertEqual(ledger.estimate_fit_at(events2, cap, 800, now), now + 82800)
        # 无事件且超单个文件上限：不可恢复
        self.assertIsNone(ledger.estimate_fit_at([], cap, 1001, now))

    def test_choose_account_prefers_most_remaining_and_skips_cooling(self) -> None:
        accounts = [
            {"drive_id": 1, "enabled": True, "cooling": False, "available": 500, "last_assigned_at": 0},
            {"drive_id": 2, "enabled": True, "cooling": False, "available": 800, "last_assigned_at": 0},
            {"drive_id": 3, "enabled": True, "cooling": True, "available": 900, "last_assigned_at": 0},
            {"drive_id": 4, "enabled": False, "cooling": False, "available": 2000, "last_assigned_at": 0},
        ]
        picked = scheduler.choose_account(accounts, 400, 100)
        self.assertIsNotNone(picked)
        self.assertEqual(picked["drive_id"], 2)
        self.assertIsNone(scheduler.choose_account(accounts, 901, 100))
        # 同等剩余按上次分配时间/编号轮转
        tie = [
            {"drive_id": 1, "enabled": True, "cooling": False, "available": 800, "last_assigned_at": 0},
            {"drive_id": 2, "enabled": True, "cooling": False, "available": 800, "last_assigned_at": 50},
        ]
        self.assertEqual(scheduler.choose_account(tie, 100, 100)["drive_id"], 1)


class TestGdPoolSchema(unittest.TestCase):
    def test_schema_v10_to_v11_migration(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "hub115.db"
            conn = connect(db, readonly=False)
            try:
                _insert_drive(conn, "acc-keep")
                conn.execute("DROP TABLE gd_job_files")
                conn.execute("DROP TABLE gd_jobs")
                conn.execute("DROP TABLE gd_worker_accounts")
                conn.execute("DROP TABLE gd_workers")
                conn.execute("DROP TABLE gd_usage_events")
                conn.execute("DROP TABLE gd_pool_accounts")
                conn.execute("DROP TABLE gd_pool_meta")
                conn.execute("PRAGMA user_version = 10")
            finally:
                conn.close()
            from hub115.core import db as dbmod

            dbmod._VERIFIED_DB_KEYS.clear()
            dbmod._VERIFIED_RO_DB_KEYS.clear()
            conn2 = connect(db, readonly=False)
            try:
                self.assertEqual(int(conn2.execute("PRAGMA user_version").fetchone()[0]), 11)
                self.assertEqual(
                    int(conn2.execute("SELECT value FROM gd_pool_meta WHERE key = 'daily_cap_bytes'").fetchone()[0]),
                    ledger.DEFAULT_DAILY_CAP_BYTES,
                )
                self.assertEqual(int(conn2.execute("SELECT COUNT(*) FROM cloud_drives").fetchone()[0]), 1)
                conn2.execute("SELECT COUNT(*) FROM gd_job_files").fetchone()
            finally:
                conn2.close()


class TestGdPoolService(unittest.TestCase):
    def test_ledger_high_water_no_double_count(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            svc = _new_service(tmp, drive_names=("acc1",))
            now = 100000
            jid = _create_job(svc, sizes=(500,), now=now)
            claim = svc.agent_claim({"worker_id": "w", "drive_id": 1}, now=now + 1)
            item = claim["item"]
            self.assertIsNotNone(item)
            fid = int(item["file_id"])
            r1 = svc.agent_progress({"worker_id": "w", "drive_id": 1, "file_id": fid, "bytes_done": 100}, now=now + 2)
            self.assertEqual((r1["delta"], r1["bytes_done"]), (100, 100))
            r2 = svc.agent_progress({"worker_id": "w", "drive_id": 1, "file_id": fid, "bytes_done": 60}, now=now + 3)
            self.assertEqual((r2["delta"], r2["bytes_done"]), (0, 100))
            r3 = svc.agent_progress({"worker_id": "w", "drive_id": 1, "file_id": fid, "bytes_done": 150}, now=now + 4)
            self.assertEqual((r3["delta"], r3["bytes_done"]), (50, 150))
            # 完成时补满到文件大小，只记剩余 350
            r4 = svc.agent_file({"worker_id": "w", "drive_id": 1, "file_id": fid, "status": "done"}, now=now + 5)
            self.assertEqual(r4["delta"], 350)
            conn = connect(svc._db_path(), readonly=True)
            try:
                total = int(
                    conn.execute(
                        "SELECT COALESCE(SUM(bytes), 0) FROM gd_usage_events WHERE drive_id = 1 AND job_id = ?",
                        (jid,),
                    ).fetchone()[0]
                )
                hw = int(conn.execute("SELECT bytes_done FROM gd_job_files WHERE id = ?", (fid,)).fetchone()[0])
            finally:
                conn.close()
            self.assertEqual(total, 500)
            self.assertEqual(hw, 500)
            st = svc.status_view(now + 6)
            self.assertEqual(st["jobs"][0]["state"], "done")
            self.assertEqual(st["accounts"][0]["used_24h"], 500)

    def test_quota_error_cools_account_reassigns_and_auto_resumes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            svc = _new_service(tmp, drive_names=("acc1", "acc2"))
            now = 200000
            _create_job(svc, sizes=(300,), now=now)
            claim1 = svc.agent_claim({"worker_id": "w", "drive_id": 1}, now=now + 1)
            self.assertIsNotNone(claim1["item"])
            fid = int(claim1["item"]["file_id"])
            # 账号1 报告配额错误 -> 冷却 + 文件退回并转给账号2
            res = svc.agent_file(
                {"worker_id": "w", "drive_id": 1, "file_id": fid, "status": "error", "error": "userRateLimitExceeded", "error_kind": "quota"},
                now=now + 2,
            )
            self.assertEqual(res["kind"], "quota")
            st = svc.status_view(now + 3)
            a1, a2 = st["accounts"]
            self.assertTrue(a1["cooling"])
            self.assertGreater(a1["cooldown_until"], now + 3)
            self.assertFalse(a2["cooling"])
            conn = connect(svc._db_path(), readonly=True)
            try:
                row = conn.execute("SELECT state, assigned_drive_id FROM gd_job_files WHERE id = ?", (fid,)).fetchone()
            finally:
                conn.close()
            self.assertEqual((row["state"], row["assigned_drive_id"]), ("assigned", 2))
            # 账号2 也配额错误 -> 全部冷却，任务进入 waiting-cooling
            claim2 = svc.agent_claim({"worker_id": "w", "drive_id": 2}, now=now + 4)
            self.assertIsNotNone(claim2["item"])
            svc.agent_file(
                {"worker_id": "w", "drive_id": 2, "file_id": fid, "status": "error", "error": "quota exceeded", "error_kind": "quota"},
                now=now + 5,
            )
            st2 = svc.status_view(now + 6)
            job = st2["jobs"][0]
            self.assertEqual(job["state"], "waiting-cooling")
            self.assertEqual(job["files_pending"], 1)
            self.assertGreater(job["next_ready_at"], now + 6)
            cd = min(a["cooldown_until"] for a in st2["accounts"])
            # 到最早恢复时间后自动恢复并重新分配（先恢复的账号立即接手）
            svc.tick(now=cd + 1)
            st3 = svc.status_view(cd + 2)
            self.assertFalse(next(a for a in st3["accounts"] if a["drive_id"] == 1)["cooling"])
            self.assertEqual(st3["jobs"][0]["state"], "running")
            self.assertEqual(st3["jobs"][0]["files_active"], 1)

    def test_capacity_wait_and_most_remaining_assignment(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            svc = _new_service(tmp, drive_names=("acc1", "acc2"))
            now = 300000
            conn = connect(svc._db_path(), readonly=False)
            try:
                scheduler.set_default_cap(conn, 1000)
                ledger.add_manual_adjust(conn, drive_id=1, bytes_added=600, hours_ago=1, note="seed", now=now)
            finally:
                conn.close()
            # acc1 剩余 400，acc2 剩余 1000；文件 300 应优先给剩余更多的 acc2
            _create_job(svc, sizes=(300,), now=now)
            st = svc.status_view(now + 1)
            conn = connect(svc._db_path(), readonly=True)
            try:
                row = conn.execute("SELECT assigned_drive_id FROM gd_job_files ORDER BY id LIMIT 1").fetchone()
            finally:
                conn.close()
            self.assertEqual(row["assigned_drive_id"], 2)
            self.assertEqual(st["jobs"][0]["state"], "running")
            # 超出所有剩余容量（但未超单账号上限）的文件等待容量
            _create_job(svc, sizes=(900,), now=now + 2)
            st2 = svc.status_view(now + 3)
            waits = next(j for j in st2["jobs"] if j["files_pending"] == 1)
            self.assertEqual(waits["state"], "waiting-capacity")
            self.assertEqual(waits["files_pending"], 1)
            self.assertIn("capacity", waits["wait_reasons"])

    def test_manual_seed_and_config_and_agent_token(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            svc = _new_service(tmp, drive_names=("acc1",))
            now = 400000
            r = svc.seed_usage({"drive_id": 1, "gib": 2, "hours_ago": 1, "note": "seed"}, now=now)
            self.assertEqual(r["bytes"], 2 * GIB)
            st = svc.status_view(now + 1)
            self.assertEqual(st["accounts"][0]["used_24h"], 2 * GIB)
            self.assertEqual(st["agent_token_set"], False)
            cfg = svc.set_config({"daily_cap_gib": 10})
            self.assertEqual(cfg["daily_cap_bytes"], 10 * GIB)
            self.assertEqual(svc.status_view(now + 1)["accounts"][0]["cap_bytes"], 10 * GIB)
            token = svc.generate_agent_token()
            self.assertTrue(svc.verify_agent_token(token))
            self.assertFalse(svc.verify_agent_token(token + "x"))
            self.assertTrue(svc.status_view(now + 1)["agent_token_set"])
            token2 = svc.generate_agent_token()
            self.assertTrue(svc.verify_agent_token(token2))
            self.assertFalse(svc.verify_agent_token(token))
            self.assertNotIn(token2, json.dumps(svc.status_view(now + 1)))


def _write_cfg(tmp: Path) -> Path:
    p = tmp / "config.json"
    p.write_text(
        json.dumps(
            {
                "base_url": "http://127.0.0.1:8098",
                "db_path": str(tmp / "data" / "hub115.db"),
                "log_dir": str(tmp / "logs"),
                "account": {"cookie_path": str(tmp / "cookie.txt"), "cookie_only": True},
                "emby": {"enabled": False, "url": "http://127.0.0.1:8096", "api_key": "x"},
                "proxy": {"emby_url": "http://127.0.0.1:8096", "emby_api_key": "", "vault_key_path": str(tmp / "vault.key")},
                "mappings": [],
            }
        ),
        encoding="utf-8",
    )
    return p


def _make_app(tmp: Path) -> WebApp:
    cfg = load_config(_write_cfg(tmp))
    lg = logging.getLogger(f"test_gdpool_{tmp.name}")
    lg.handlers.clear()
    lg.addHandler(logging.NullHandler())
    return WebApp(cfg, lg)


class TestGdPoolAPI(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        self.app = _make_app(self.tmp)
        self.app.auth.load_or_init()
        self.panel_token = self.app.auth.issue_token(1)
        conn = connect(self.app.cfg.db_path, readonly=False)
        try:
            self.did1 = _insert_drive(conn, "acc1")
            self.did2 = _insert_drive(conn, "acc2")
        finally:
            conn.close()
        self.srv = _Server(("127.0.0.1", 0), _make_handler(self.app, verbose=False))
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.port = int(self.srv.server_address[1])

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self._td.cleanup()

    def _req(self, method: str, path: str, body=None, headers=None):
        hdrs = {"Content-Type": "application/json"}
        if headers:
            hdrs.update(headers)
        data = json.dumps(body).encode("utf-8") if body is not None else None
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=8)
        try:
            c.request(method, path, body=data, headers=hdrs)
            r = c.getresponse()
            raw = r.read().decode("utf-8", errors="replace")
            try:
                obj = json.loads(raw)
            except ValueError:
                obj = {"_raw": raw}
            return r.status, obj
        finally:
            c.close()

    def _panel_hdr(self):
        return {"Cookie": f"{COOKIE_NAME}={self.panel_token}", "X-Hub115": "1"}

    def test_agent_auth_heartbeat_status_and_claim_complete(self) -> None:
        # 1) 无令牌访问 Agent 接口必须 401
        st, obj = self._req("POST", "/api/gdpool/agent/heartbeat", {"worker_id": "london", "accounts": []})
        self.assertEqual(st, 401)
        st, _ = self._req("POST", "/api/gdpool/agent/claim", {"worker_id": "london", "drive_id": 1}, headers={"Authorization": "Bearer bad-token"})
        self.assertEqual(st, 401)

        # 2) 面板生成 Agent Token（仅返回一次）
        st, tok_res = self._req("POST", "/api/gdpool/agent-token", {}, headers=self._panel_hdr())
        self.assertEqual(st, 200)
        agent_token = tok_res["token"]
        self.assertTrue(len(agent_token) >= 32)
        agent_hdr = {"Authorization": f"Bearer {agent_token}"}

        # 3) 心跳 -> 状态回路，且状态响应不泄露 Token
        st, _ = self._req(
            "POST",
            "/api/gdpool/agent/heartbeat",
            {
                "worker_id": "london",
                "hostname": "london-test",
                "version": "1.0.0",
                "accounts": [{"drive_id": self.did1, "state": "idle", "files_done": 0, "files_total": 0}],
            },
            headers=agent_hdr,
        )
        self.assertEqual(st, 200)
        st, status = self._req("GET", "/api/gdpool/status", headers={"Cookie": f"{COOKIE_NAME}={self.panel_token}"})
        self.assertEqual(st, 200)
        self.assertTrue(status["worker"]["connected"])
        self.assertEqual(status["worker"]["worker_id"], "london")
        self.assertTrue(status["agent_token_set"])
        self.assertNotIn(agent_token, json.dumps(status))
        self.assertEqual(len(status["accounts"]), 2)

        # 4) 创建任务 -> claim -> progress -> done
        st, created = self._req(
            "POST",
            "/api/gdpool/jobs",
            {
                "name": "api-flow",
                "source": {"kind": "local", "local_path": "/data/src"},
                "target": {"shared_drive_id": "0ASHARED", "folder_id": "dstfolder"},
                "files": [{"path": "sub/movie.mkv", "size": 1000}],
            },
            headers=self._panel_hdr(),
        )
        self.assertEqual(st, 200)
        jid = int(created["job_id"])
        st, claim = self._req("POST", "/api/gdpool/agent/claim", {"worker_id": "london", "drive_id": self.did1}, headers=agent_hdr)
        self.assertEqual(st, 200)
        self.assertIsNotNone(claim["item"])
        item = claim["item"]
        self.assertEqual(item["rel_path"], "sub/movie.mkv")
        self.assertEqual(item["target_drive_id"], self.did1)
        fid = int(item["file_id"])

        st, prog = self._req(
            "POST",
            "/api/gdpool/agent/progress",
            {"worker_id": "london", "drive_id": self.did1, "file_id": fid, "bytes_done": 400},
            headers=agent_hdr,
        )
        self.assertEqual((st, prog["delta"], prog["bytes_done"]), (200, 400, 400))
        # 重复上报同一字节不重复记账
        st, prog2 = self._req(
            "POST",
            "/api/gdpool/agent/progress",
            {"worker_id": "london", "drive_id": self.did1, "file_id": fid, "bytes_done": 400},
            headers=agent_hdr,
        )
        self.assertEqual((st, prog2["delta"]), (200, 0))
        st, done = self._req(
            "POST",
            "/api/gdpool/agent/file",
            {"worker_id": "london", "drive_id": self.did1, "file_id": fid, "status": "done"},
            headers=agent_hdr,
        )
        self.assertEqual((st, done["delta"]), (200, 600))

        st, status = self._req("GET", "/api/gdpool/status", headers={"Cookie": f"{COOKIE_NAME}={self.panel_token}"})
        self.assertEqual(st, 200)
        job = next(j for j in status["jobs"] if j["id"] == jid)
        self.assertEqual(job["state"], "done")
        self.assertEqual((job["files_done"], job["files_total"], job["bytes_done"]), (1, 1, 1000))
        acc1 = next(a for a in status["accounts"] if a["drive_id"] == self.did1)
        self.assertEqual(acc1["used_24h"], 1000)

        # 5) 面板手动校准历史用量
        st, seed = self._req("POST", "/api/gdpool/seed", {"drive_id": self.did1, "bytes": 500, "hours_ago": 1, "note": "t"}, headers=self._panel_hdr())
        self.assertEqual(st, 200)
        st, status = self._req("GET", "/api/gdpool/status", headers={"Cookie": f"{COOKIE_NAME}={self.panel_token}"})
        acc1 = next(a for a in status["accounts"] if a["drive_id"] == self.did1)
        self.assertEqual(acc1["used_24h"], 1500)

    def test_pause_resume_cancel_api(self) -> None:
        st, created = self._req(
            "POST",
            "/api/gdpool/jobs",
            {
                "name": "ctl",
                "source": {"kind": "local", "local_path": "/data/src"},
                "target": {"shared_drive_id": "0ASHARED", "folder_id": "dstfolder"},
                "files": [{"path": "a.mkv", "size": 100}, {"path": "b.mkv", "size": 200}],
            },
            headers=self._panel_hdr(),
        )
        self.assertEqual(st, 200)
        jid = int(created["job_id"])
        st, r = self._req("POST", f"/api/gdpool/jobs/{jid}/pause", {}, headers=self._panel_hdr())
        self.assertEqual((st, r["state"]), (200, "paused"))
        st, status = self._req("GET", "/api/gdpool/status", headers={"Cookie": f"{COOKIE_NAME}={self.panel_token}"})
        job = next(j for j in status["jobs"] if j["id"] == jid)
        self.assertEqual(job["state"], "paused")
        self.assertEqual(job["files_pending"], 2)
        st, r = self._req("POST", f"/api/gdpool/jobs/{jid}/resume", {}, headers=self._panel_hdr())
        self.assertEqual(st, 200)
        self.assertEqual(r["state"], "running")
        st, r = self._req("POST", f"/api/gdpool/jobs/{jid}/cancel", {}, headers=self._panel_hdr())
        self.assertEqual((st, r["state"]), (200, "cancelled"))
        st, status = self._req("GET", "/api/gdpool/status", headers={"Cookie": f"{COOKIE_NAME}={self.panel_token}"})
        job = next(j for j in status["jobs"] if j["id"] == jid)
        self.assertEqual(job["state"], "cancelled")


class TestGdPoolAgentScript(unittest.TestCase):
    def test_agent_help_and_parsers(self) -> None:
        script = Path(__file__).resolve().parents[1] / "tools" / "gd_pool_agent.py"
        proc = subprocess.run([sys.executable, str(script), "--help"], capture_output=True, text=True, timeout=20)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("--config", proc.stdout)
        spec = importlib.util.spec_from_file_location("gd_pool_agent_test_mod", script)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = mod
        spec.loader.exec_module(mod)
        line = json.dumps({"level": "notice", "msg": "Transferred:   \t  1.500 GiB / 2.000 GiB, 75%, 12.5 MiB/s, ETA 40s"})
        parsed = mod.parse_rclone_stats_line(line)
        self.assertIsNotNone(parsed)
        self.assertEqual(int(parsed["bytes"]), int(1.5 * GIB))
        self.assertEqual(int(parsed["speed"]), 12 * 1024 * 1024 + 512 * 1024)
        self.assertIsNone(mod.parse_rclone_stats_line(json.dumps({"level": "error", "msg": "boom"})))
        self.assertEqual(mod.classify_rclone_error("googleapi: Error 403: User Rate Limit Exceeded, userRateLimitExceeded"), "quota")
        self.assertEqual(mod.classify_rclone_error("invalid_grant: Bad Request"), "fatal")
        self.assertEqual(mod.classify_rclone_error("read tcp: i/o timeout"), "transient")
        conf = "[other]\ntype = drive\n[gdrive01]\ntype = drive\nroot_folder_id = old\nteam_drive = oldteam\ntoken = {}\n"
        sec = mod.extract_remote_section(conf, "gdrive01")
        merged = mod.override_section(sec, {"root_folder_id": "newfld", "team_drive": None})
        text = "\n".join(merged)
        self.assertIn("root_folder_id = newfld", text)
        self.assertNotIn("oldteam", text)
        self.assertNotIn("root_folder_id = old", text)


if __name__ == "__main__":
    unittest.main()
