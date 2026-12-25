# -*- coding: utf-8 -*-
"""
hub115 SQLite WAL 数据库连接、版本迁移（PRAGMA user_version）与数据访问层。

表划分：
  - Phase 1（本期读写）：mappings / sync_runs / master_dirs / master_files
  - Phase 2（本期预留建表）：worker_accounts / worker_files / transfer_jobs
  - 直链缓存不落库（Phase 2 仅放进程内存 LRU）
"""

from __future__ import annotations

import json
import sqlite3
import time
import urllib.parse
from collections.abc import Iterable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

from .contracts import MasterFileRef

SCHEMA_VERSION = 11
_VERIFIED_DB_KEYS: set[tuple[str, int]] = set()
_VERIFIED_RO_DB_KEYS: set[tuple[str, int]] = set()

_MIGRATION_V1 = """
-- ========== Phase 1 核心表 ==========
CREATE TABLE IF NOT EXISTS mappings (
  id           INTEGER PRIMARY KEY,
  name         TEXT NOT NULL UNIQUE,
  cloud_cid    TEXT NOT NULL,
  cloud_path   TEXT NOT NULL DEFAULT '',
  local_root   TEXT NOT NULL,
  emby_root    TEXT NOT NULL DEFAULT '',
  last_run_id  INTEGER,
  last_ok_at   TEXT,
  created_at   TEXT NOT NULL,
  updated_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sync_runs (
  id           INTEGER PRIMARY KEY,
  started_at   TEXT NOT NULL,
  finished_at  TEXT,
  mappings     TEXT NOT NULL,
  status       TEXT NOT NULL DEFAULT 'running'
               CHECK (status IN ('running','ok','partial','tripped','failed')),
  stats_json   TEXT NOT NULL DEFAULT '{}',
  api_calls    INTEGER NOT NULL DEFAULT 0,
  error        TEXT
);

CREATE TABLE IF NOT EXISTS master_dirs (
  cid           TEXT PRIMARY KEY,
  mapping_id    INTEGER NOT NULL REFERENCES mappings(id) ON DELETE CASCADE,
  parent_cid    TEXT NOT NULL,
  name          TEXT NOT NULL,
  rel_path      TEXT NOT NULL,
  local_rel     TEXT NOT NULL,
  local_key     TEXT NOT NULL,
  last_seen_run INTEGER NOT NULL
);
CREATE INDEX        IF NOT EXISTS idx_dirs_mapping ON master_dirs(mapping_id);
CREATE UNIQUE INDEX IF NOT EXISTS uq_dirs_local    ON master_dirs(mapping_id, local_key);

CREATE TABLE IF NOT EXISTS master_files (
  fid            TEXT PRIMARY KEY,
  mapping_id     INTEGER NOT NULL REFERENCES mappings(id) ON DELETE CASCADE,
  parent_cid     TEXT NOT NULL,
  pickcode       TEXT NOT NULL,
  sha1           TEXT NOT NULL DEFAULT ''
                 CHECK (sha1 = '' OR (length(sha1) = 40 AND sha1 = upper(sha1))),
  size           INTEGER NOT NULL,
  name           TEXT NOT NULL,
  ext            TEXT NOT NULL,
  rel_path       TEXT NOT NULL,
  mtime          INTEGER NOT NULL DEFAULT 0,
  file_type      TEXT NOT NULL CHECK (file_type IN ('video','subtitle')),
  local_rel      TEXT,
  local_key      TEXT,
  local_size     INTEGER,
  local_mtime_ns INTEGER,
  state          TEXT NOT NULL DEFAULT 'pending'
                 CHECK (state IN ('synced','legacy','pending','deferred','error','conflict','skipped')),
  state_detail   TEXT,
  attempts       INTEGER NOT NULL DEFAULT 0,
  first_seen_run INTEGER NOT NULL,
  last_seen_run  INTEGER NOT NULL,
  updated_at     TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_files_local  ON master_files(mapping_id, local_key) WHERE local_key IS NOT NULL;
CREATE INDEX        IF NOT EXISTS idx_files_map   ON master_files(mapping_id, file_type, state);
CREATE INDEX        IF NOT EXISTS idx_files_sha1  ON master_files(sha1) WHERE sha1 <> '';
CREATE UNIQUE INDEX IF NOT EXISTS uq_files_pc     ON master_files(pickcode) WHERE pickcode <> '';
CREATE INDEX        IF NOT EXISTS idx_files_parent ON master_files(parent_cid);

-- ========== Phase 2 预留表（本期建空表，后续按需 user_version 演进） ==========
CREATE TABLE IF NOT EXISTS worker_accounts (
  id                    INTEGER PRIMARY KEY,
  name                  TEXT NOT NULL UNIQUE,
  user_id               TEXT NOT NULL UNIQUE,
  cookie_path           TEXT NOT NULL,
  open_token_path       TEXT NOT NULL,
  auth_cookie_path      TEXT,
  enabled               INTEGER NOT NULL DEFAULT 1,
  weight                INTEGER NOT NULL DEFAULT 100,
  max_concurrent_xfer   INTEGER NOT NULL DEFAULT 1,
  rate                  REAL NOT NULL DEFAULT 2.0,
  transfer_dir_cid      TEXT NOT NULL DEFAULT '',
  space_total           INTEGER,
  space_used            INTEGER,
  space_checked_at      TEXT,
  space_high_watermark  REAL NOT NULL DEFAULT 0.90,
  state                 TEXT NOT NULL DEFAULT 'active'
                        CHECK (state IN ('active','cooldown','full','auth_failed','disabled')),
  cooldown_until        TEXT,
  fail_streak           INTEGER NOT NULL DEFAULT 0,
  last_error            TEXT,
  created_at            TEXT NOT NULL,
  updated_at            TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS worker_files (
  account_id      INTEGER NOT NULL REFERENCES worker_accounts(id) ON DELETE CASCADE,
  sha1            TEXT NOT NULL CHECK (length(sha1) = 40 AND sha1 = upper(sha1)),
  worker_fid      TEXT NOT NULL,
  worker_pickcode TEXT NOT NULL,
  size            INTEGER NOT NULL,
  name            TEXT NOT NULL DEFAULT '',
  source_fid      TEXT,
  method          TEXT NOT NULL CHECK (method IN ('share','rapid','existing')),
  state           TEXT NOT NULL DEFAULT 'ready' CHECK (state IN ('ready','missing','evicting')),
  created_at      TEXT NOT NULL,
  last_used_at    TEXT,
  hit_count       INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (account_id, sha1)
) WITHOUT ROWID;
CREATE INDEX        IF NOT EXISTS idx_wf_sha1 ON worker_files(sha1, state);
CREATE UNIQUE INDEX IF NOT EXISTS uq_wf_pc    ON worker_files(account_id, worker_pickcode);
CREATE INDEX        IF NOT EXISTS idx_wf_lru  ON worker_files(account_id, last_used_at);

CREATE TABLE IF NOT EXISTS transfer_jobs (
  id            INTEGER PRIMARY KEY,
  sha1          TEXT NOT NULL,
  source_fid    TEXT NOT NULL,
  account_id    INTEGER REFERENCES worker_accounts(id),
  method        TEXT NOT NULL,
  state         TEXT NOT NULL CHECK (state IN
                ('queued','sharing','receiving','verifying','done','failed','cleanup_pending')),
  share_code    TEXT,
  receive_code  TEXT,
  attempts      INTEGER NOT NULL DEFAULT 0,
  error         TEXT,
  created_at    TEXT NOT NULL,
  updated_at    TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_job_active  ON transfer_jobs(sha1) WHERE state NOT IN ('done','failed');
CREATE INDEX        IF NOT EXISTS idx_job_cleanup ON transfer_jobs(state) WHERE state = 'cleanup_pending';
"""

_MIGRATION_V2 = """
-- ========== Phase 2 完整播放中枢 + 加密保险箱 + 用户邀请（v1 -> v2 无损升级） ==========
ALTER TABLE master_files ADD COLUMN preid TEXT NOT NULL DEFAULT '';

CREATE TABLE IF NOT EXISTS vault_secrets (
  id          TEXT PRIMARY KEY,
  alg         TEXT NOT NULL,
  nonce       TEXT NOT NULL,
  ciphertext  TEXT NOT NULL,
  aad         TEXT NOT NULL,
  kek_version INTEGER NOT NULL DEFAULT 1,
  created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS vault_wraps (
  id           INTEGER PRIMARY KEY,
  secret_id    TEXT NOT NULL REFERENCES vault_secrets(id) ON DELETE CASCADE,
  kind         TEXT NOT NULL CHECK (kind IN ('server','password','token')),
  lookup_hash  TEXT NOT NULL DEFAULT '',
  salt         TEXT NOT NULL DEFAULT '',
  kdf_params   TEXT NOT NULL DEFAULT '{}',
  wrapped_dek  TEXT NOT NULL,
  created_at   TEXT NOT NULL,
  last_used_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_vwrap_sec    ON vault_wraps(secret_id, kind);
CREATE INDEX IF NOT EXISTS idx_vwrap_lookup ON vault_wraps(secret_id, kind, lookup_hash);

CREATE TABLE IF NOT EXISTS accounts (
  id                   INTEGER PRIMARY KEY,
  kind                 TEXT NOT NULL CHECK (kind IN ('pool','relay','user')),
  name                 TEXT NOT NULL,
  owner_emby_user_id   TEXT,
  uid_masked           TEXT NOT NULL DEFAULT '',
  uid_hash             TEXT NOT NULL DEFAULT '',
  login_app            TEXT NOT NULL DEFAULT '',
  secret_id            TEXT NOT NULL DEFAULT '',
  cache_dir_path       TEXT NOT NULL DEFAULT '/hub115_cache',
  cache_dir_cid        TEXT NOT NULL DEFAULT '',
  cache_quota_bytes    INTEGER NOT NULL DEFAULT 5497558138880,
  max_concurrent       INTEGER NOT NULL DEFAULT 5,
  weight               INTEGER NOT NULL DEFAULT 100,
  rate                 REAL NOT NULL DEFAULT 2.5,
  enabled              INTEGER NOT NULL DEFAULT 1,
  state                TEXT NOT NULL DEFAULT 'active'
                       CHECK (state IN ('active','cooldown','full','auth_failed','disabled')),
  cooldown_until       TEXT,
  space_total          INTEGER NOT NULL DEFAULT 0,
  space_used           INTEGER NOT NULL DEFAULT 0,
  space_checked_at     TEXT,
  fail_streak          INTEGER NOT NULL DEFAULT 0,
  last_error           TEXT,
  total_dispatches     INTEGER NOT NULL DEFAULT 0,
  created_at           TEXT NOT NULL,
  updated_at           TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_accounts_owner ON accounts(owner_emby_user_id) WHERE kind = 'user' AND owner_emby_user_id IS NOT NULL;
CREATE INDEX        IF NOT EXISTS idx_accounts_kind ON accounts(kind, enabled, state);

CREATE TABLE IF NOT EXISTS emby_users (
  emby_user_id         TEXT PRIMARY KEY,
  name                 TEXT NOT NULL DEFAULT '',
  mode                 TEXT NOT NULL DEFAULT 'pool'
                       CHECK (mode IN ('own','assigned','pool','master','local','deny')),
  assigned_account_id  INTEGER REFERENCES accounts(id) ON DELETE SET NULL,
  last_account_id      INTEGER,
  max_streams          INTEGER NOT NULL DEFAULT 3,
  daily_transfer_limit INTEGER NOT NULL DEFAULT 200,
  allow_transcode      INTEGER NOT NULL DEFAULT 0,
  enabled              INTEGER NOT NULL DEFAULT 1,
  expires_at           TEXT,
  note                 TEXT NOT NULL DEFAULT '',
  created_at           TEXT NOT NULL,
  updated_at           TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS invites (
  id                INTEGER PRIMARY KEY,
  token_hash        TEXT NOT NULL UNIQUE,
  token_prefix      TEXT NOT NULL DEFAULT '',
  max_uses          INTEGER NOT NULL DEFAULT 1,
  used              INTEGER NOT NULL DEFAULT 0,
  expires_at        TEXT,
  bind_emby_user_id TEXT NOT NULL DEFAULT '',
  bind_emby_name    TEXT NOT NULL DEFAULT '',
  revoked           INTEGER NOT NULL DEFAULT 0,
  note              TEXT NOT NULL DEFAULT '',
  used_by_json      TEXT NOT NULL DEFAULT '[]',
  created_at        TEXT NOT NULL,
  updated_at        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS account_files (
  account_id    INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
  sha1          TEXT NOT NULL CHECK (length(sha1) = 40 AND sha1 = upper(sha1)),
  file_id       TEXT NOT NULL,
  pickcode      TEXT NOT NULL,
  size          INTEGER NOT NULL DEFAULT 0,
  name          TEXT NOT NULL DEFAULT '',
  source_kind   TEXT NOT NULL DEFAULT 'master' CHECK (source_kind IN ('master','relay','scan')),
  state         TEXT NOT NULL DEFAULT 'ready' CHECK (state IN ('ready','missing','evicting')),
  created_at    TEXT NOT NULL,
  last_used_at  TEXT NOT NULL,
  hit_count     INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (account_id, sha1)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_af_sha1 ON account_files(sha1, state);
CREATE INDEX IF NOT EXISTS idx_af_lru  ON account_files(account_id, last_used_at);

CREATE TABLE IF NOT EXISTS play_events (
  id              INTEGER PRIMARY KEY,
  ts              INTEGER NOT NULL,
  emby_user_id    TEXT NOT NULL DEFAULT '',
  emby_user_name  TEXT NOT NULL DEFAULT '',
  account_id      INTEGER,
  account_name    TEXT NOT NULL DEFAULT '',
  tier            TEXT NOT NULL DEFAULT '',
  sha1            TEXT NOT NULL DEFAULT '',
  pickcode        TEXT NOT NULL DEFAULT '',
  item_id         TEXT NOT NULL DEFAULT '',
  name            TEXT NOT NULL DEFAULT '',
  ua              TEXT NOT NULL DEFAULT '',
  client_type     TEXT NOT NULL DEFAULT '',
  ip              TEXT NOT NULL DEFAULT '',
  status          INTEGER NOT NULL DEFAULT 302,
  ms              INTEGER NOT NULL DEFAULT 0,
  detail          TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_pe_ts   ON play_events(ts);
CREATE INDEX IF NOT EXISTS idx_pe_user ON play_events(emby_user_id, ts);

CREATE TABLE IF NOT EXISTS ua_bans (
  id           INTEGER PRIMARY KEY,
  emby_user_id TEXT NOT NULL DEFAULT '',
  ua_pattern   TEXT NOT NULL,
  reason       TEXT NOT NULL DEFAULT '',
  created_at   TEXT NOT NULL
);
"""

_MIGRATION_V3 = """
-- ========== Phase 3：115 生活事件实时增量同步 + Emby 去抖队列 ==========
ALTER TABLE mappings  ADD COLUMN tree_life_id INTEGER NOT NULL DEFAULT 0;
ALTER TABLE mappings  ADD COLUMN life_flag    TEXT    NOT NULL DEFAULT '';
ALTER TABLE sync_runs ADD COLUMN trigger      TEXT    NOT NULL DEFAULT 'sync';
CREATE INDEX IF NOT EXISTS idx_dirs_parent ON master_dirs(parent_cid);

CREATE TABLE IF NOT EXISTS life_state (
  id              INTEGER PRIMARY KEY CHECK (id = 1),
  uid             TEXT    NOT NULL DEFAULT '',
  poll_id         INTEGER NOT NULL DEFAULT 0,
  poll_time       INTEGER NOT NULL DEFAULT 0,
  applied_id      INTEGER NOT NULL DEFAULT 0,
  anchor_mode     TEXT    NOT NULL DEFAULT '',
  anchored_at     INTEGER NOT NULL DEFAULT 0,
  needs_full      INTEGER NOT NULL DEFAULT 0,
  paused          INTEGER NOT NULL DEFAULT 0,
  status          TEXT    NOT NULL DEFAULT 'idle'
                  CHECK (status IN ('idle','polling','applying','yield','backoff','tripped','error','disabled','flood','paused')),
  channel_eff     TEXT    NOT NULL DEFAULT '',
  app_risk_until  INTEGER NOT NULL DEFAULT 0,
  fail_streak     INTEGER NOT NULL DEFAULT 0,
  next_poll_at    INTEGER NOT NULL DEFAULT 0,
  last_poll_at    INTEGER NOT NULL DEFAULT 0,
  last_event_time INTEGER NOT NULL DEFAULT 0,
  last_ok_at      INTEGER NOT NULL DEFAULT 0,
  last_error      TEXT,
  stats_json      TEXT    NOT NULL DEFAULT '{}',
  housekeep_at    INTEGER NOT NULL DEFAULT 0,
  updated_at      INTEGER NOT NULL DEFAULT 0
);
INSERT OR IGNORE INTO life_state(id) VALUES (1);

CREATE TABLE IF NOT EXISTS life_events (
  id          INTEGER PRIMARY KEY,
  type        INTEGER NOT NULL,
  file_id     TEXT    NOT NULL,
  parent_id   TEXT    NOT NULL,
  name        TEXT    NOT NULL DEFAULT '',
  sha1        TEXT    NOT NULL DEFAULT '',
  size        INTEGER NOT NULL DEFAULT 0,
  pickcode    TEXT    NOT NULL DEFAULT '',
  update_time INTEGER NOT NULL,
  state       TEXT    NOT NULL DEFAULT 'new'
              CHECK (state IN ('new','applied','outside','ignored','flood')),
  action      TEXT    NOT NULL DEFAULT '',
  mapping_ids TEXT    NOT NULL DEFAULT '',
  polled_at   INTEGER NOT NULL,
  applied_at  INTEGER
);
CREATE INDEX IF NOT EXISTS idx_life_ev_state ON life_events(state, id);
CREATE INDEX IF NOT EXISTS idx_life_ev_fid   ON life_events(file_id);

CREATE TABLE IF NOT EXISTS life_pending_pull (
  cid         TEXT    PRIMARY KEY,
  kind        TEXT    NOT NULL CHECK (kind IN ('subtree','relist')),
  reason      TEXT    NOT NULL DEFAULT '',
  event_id    INTEGER NOT NULL DEFAULT 0,
  since       INTEGER NOT NULL,
  state       TEXT    NOT NULL DEFAULT 'queued' CHECK (state IN ('queued','ready','dead')),
  attempts    INTEGER NOT NULL DEFAULT 0,
  next_try_at INTEGER NOT NULL DEFAULT 0,
  pulled_at   INTEGER,
  payload     BLOB,
  last_error  TEXT
);

CREATE TABLE IF NOT EXISTS life_dir_probe (
  cid        TEXT    PRIMARY KEY,
  verdict    TEXT    NOT NULL CHECK (verdict IN ('outside','excluded','inside')),
  mapping_id INTEGER,
  checked_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS emby_pending (
  path       TEXT    PRIMARY KEY,
  mapping_id INTEGER,
  kind       TEXT    NOT NULL CHECK (kind IN ('Created','Deleted','Modified')),
  is_file    INTEGER NOT NULL DEFAULT 0,
  local_path TEXT    NOT NULL DEFAULT '',
  first_at   INTEGER NOT NULL,
  last_at    INTEGER NOT NULL
);
"""

_MIGRATION_V4 = """
-- ========== Phase 4：云盘文件面板写操作持久化台账（崩溃自动恢复 + 本地实时联动） ==========
CREATE TABLE IF NOT EXISTS fs_ops (
  id           INTEGER PRIMARY KEY,
  created_at   INTEGER NOT NULL,
  op           TEXT    NOT NULL CHECK (op IN ('rename','move','delete','mkdir')),
  uid          TEXT    NOT NULL DEFAULT '',
  payload      TEXT    NOT NULL,
  cloud_state  TEXT    NOT NULL CHECK (cloud_state IN ('done','partial')),
  cloud_detail TEXT    NOT NULL DEFAULT '',
  local_state  TEXT    NOT NULL DEFAULT 'queued'
               CHECK (local_state IN ('skipped_outside','queued','applying','applied','held','needs_sync','failed')),
  local_detail TEXT    NOT NULL DEFAULT '',
  mappings     TEXT    NOT NULL DEFAULT '',
  attempts     INTEGER NOT NULL DEFAULT 0,
  applied_at   INTEGER
);
CREATE INDEX IF NOT EXISTS idx_fs_ops_state ON fs_ops(local_state, id);
"""

_MIGRATION_V5 = """
-- ========== Phase 5：多云存储注册表（Google Drive 等） + GD->115 纯秒传持久任务表 + fs_ops 扩展 upload ==========
CREATE TABLE IF NOT EXISTS cloud_drives (
  id              INTEGER PRIMARY KEY,
  kind            TEXT    NOT NULL CHECK (kind IN ('gdrive')),
  name            TEXT    NOT NULL UNIQUE,
  auth_kind       TEXT    NOT NULL DEFAULT 'oauth' CHECK (auth_kind IN ('oauth','service_account')),
  cred_secret_id  TEXT    NOT NULL DEFAULT '',
  proxy_type      TEXT    NOT NULL DEFAULT 'direct' CHECK (proxy_type IN ('direct','http','https','socks5')),
  proxy_host      TEXT    NOT NULL DEFAULT '',
  proxy_port      INTEGER NOT NULL DEFAULT 0,
  proxy_secret_id TEXT    NOT NULL DEFAULT '',
  root_kind       TEXT    NOT NULL DEFAULT 'my_drive',
  root_id         TEXT    NOT NULL DEFAULT 'root',
  account_email   TEXT    NOT NULL DEFAULT '',
  quota_json      TEXT    NOT NULL DEFAULT '{}',
  status          TEXT    NOT NULL DEFAULT 'unknown',
  last_error      TEXT    NOT NULL DEFAULT '',
  rate            REAL    NOT NULL DEFAULT 5.0,
  enabled         INTEGER NOT NULL DEFAULT 1,
  created_at      INTEGER NOT NULL,
  updated_at      INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS rapid_jobs (
  id              INTEGER PRIMARY KEY,
  drive_id        INTEGER REFERENCES cloud_drives(id) ON DELETE SET NULL,
  drive_name      TEXT    NOT NULL DEFAULT '',
  created_at      INTEGER NOT NULL,
  started_at      INTEGER,
  finished_at     INTEGER,
  src_json        TEXT    NOT NULL,
  dst_cid         TEXT    NOT NULL,
  dst_path        TEXT    NOT NULL DEFAULT '',
  options_json    TEXT    NOT NULL DEFAULT '{}',
  target_mappings TEXT    NOT NULL DEFAULT '',
  state           TEXT    NOT NULL DEFAULT 'queued' CHECK (state IN
                    ('queued','scanning','running','waiting_sync','paused','cancelling','cancelled','done','failed')),
  control         TEXT    NOT NULL DEFAULT '' CHECK (control IN ('','pause','cancel')),
  pid             INTEGER,
  heartbeat_at    INTEGER,
  cooldown_until  INTEGER NOT NULL DEFAULT 0,
  n_total         INTEGER NOT NULL DEFAULT 0,
  n_ok            INTEGER NOT NULL DEFAULT 0,
  n_exists        INTEGER NOT NULL DEFAULT 0,
  n_miss          INTEGER NOT NULL DEFAULT 0,
  n_no_sha1       INTEGER NOT NULL DEFAULT 0,
  n_filtered      INTEGER NOT NULL DEFAULT 0,
  n_conflict      INTEGER NOT NULL DEFAULT 0,
  n_failed        INTEGER NOT NULL DEFAULT 0,
  bytes_ok        INTEGER NOT NULL DEFAULT 0,
  scanned_dirs    INTEGER NOT NULL DEFAULT 0,
  current_name    TEXT    NOT NULL DEFAULT '',
  fs_ops_seq      INTEGER NOT NULL DEFAULT 0,
  error           TEXT    NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_rjobs_state ON rapid_jobs(state, id);

CREATE TABLE IF NOT EXISTS rapid_job_dirs (
  job_id          INTEGER NOT NULL REFERENCES rapid_jobs(id) ON DELETE CASCADE,
  gd_folder_id    TEXT    NOT NULL,
  parent_gd_id    TEXT    NOT NULL DEFAULT '',
  rel_dir         TEXT    NOT NULL,
  depth           INTEGER NOT NULL DEFAULT 0,
  scan_state      TEXT    NOT NULL DEFAULT 'pending' CHECK (scan_state IN ('pending','done')),
  page_token      TEXT    NOT NULL DEFAULT '',
  cid             TEXT    NOT NULL DEFAULT '',
  created_by_job  INTEGER NOT NULL DEFAULT 0,
  hit             INTEGER NOT NULL DEFAULT 0,
  logged          INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (job_id, gd_folder_id)
);
CREATE INDEX IF NOT EXISTS idx_rjd_scan ON rapid_job_dirs(job_id, scan_state);
CREATE INDEX IF NOT EXISTS idx_rjd_rel  ON rapid_job_dirs(job_id, rel_dir);

CREATE TABLE IF NOT EXISTS rapid_job_items (
  id              INTEGER PRIMARY KEY,
  job_id          INTEGER NOT NULL REFERENCES rapid_jobs(id) ON DELETE CASCADE,
  gd_id           TEXT    NOT NULL,
  rel_dir         TEXT    NOT NULL,
  name            TEXT    NOT NULL,
  size            INTEGER NOT NULL DEFAULT 0,
  sha1            TEXT    NOT NULL DEFAULT '',
  mime            TEXT    NOT NULL DEFAULT '',
  state           TEXT    NOT NULL DEFAULT 'pending' CHECK (state IN
                    ('pending','ok','exists','miss','no_sha1','filtered','skipped','conflict','uncertain','failed')),
  reason          TEXT    NOT NULL DEFAULT '',
  fid             TEXT    NOT NULL DEFAULT '',
  pickcode        TEXT    NOT NULL DEFAULT '',
  dst_cid         TEXT    NOT NULL DEFAULT '',
  attempts        INTEGER NOT NULL DEFAULT 0,
  updated_at      INTEGER NOT NULL,
  UNIQUE (job_id, gd_id, rel_dir)
);
CREATE INDEX IF NOT EXISTS idx_rji_state ON rapid_job_items(job_id, state, rel_dir, name);

CREATE TABLE fs_ops_v5 (
  id           INTEGER PRIMARY KEY,
  created_at   INTEGER NOT NULL,
  op           TEXT    NOT NULL CHECK (op IN ('rename','move','delete','mkdir','upload')),
  uid          TEXT    NOT NULL DEFAULT '',
  payload      TEXT    NOT NULL,
  cloud_state  TEXT    NOT NULL CHECK (cloud_state IN ('done','partial')),
  cloud_detail TEXT    NOT NULL DEFAULT '',
  local_state  TEXT    NOT NULL DEFAULT 'queued'
               CHECK (local_state IN ('skipped_outside','queued','applying','applied','held','needs_sync','failed')),
  local_detail TEXT    NOT NULL DEFAULT '',
  mappings     TEXT    NOT NULL DEFAULT '',
  attempts     INTEGER NOT NULL DEFAULT 0,
  applied_at   INTEGER
);
INSERT INTO fs_ops_v5(id, created_at, op, uid, payload, cloud_state, cloud_detail, local_state, local_detail, mappings, attempts, applied_at)
SELECT id, created_at, op, uid, payload, cloud_state, cloud_detail, local_state, local_detail, mappings, attempts, applied_at FROM fs_ops;
DROP TABLE fs_ops;
ALTER TABLE fs_ops_v5 RENAME TO fs_ops;
CREATE INDEX IF NOT EXISTS idx_fs_ops_state ON fs_ops(local_state, id);
"""

_MIGRATION_V6 = """
-- ========== Phase 6：持久化备份计划 + 115 OSS 分片断点续传 + 24h 非秒传实体上传配额账本 ==========
-- ① rapid_jobs 严禁 DROP/重建（子表有 ON DELETE CASCADE），仅用 ALTER TABLE 安全加列
ALTER TABLE rapid_jobs ADD COLUMN rule_id        INTEGER;
ALTER TABLE rapid_jobs ADD COLUMN wait_reason    TEXT    NOT NULL DEFAULT '';
ALTER TABLE rapid_jobs ADD COLUMN n_uploaded     INTEGER NOT NULL DEFAULT 0;
ALTER TABLE rapid_jobs ADD COLUMN n_deferred     INTEGER NOT NULL DEFAULT 0;
ALTER TABLE rapid_jobs ADD COLUMN bytes_uploaded INTEGER NOT NULL DEFAULT 0;
CREATE INDEX IF NOT EXISTS idx_rjobs_rule ON rapid_jobs(rule_id, id);

-- ② rapid_job_items（子表无外键依赖，安全重建以扩展 state CHECK 与实体上传字段）
CREATE TABLE rapid_job_items_v6 (
  id              INTEGER PRIMARY KEY,
  job_id          INTEGER NOT NULL REFERENCES rapid_jobs(id) ON DELETE CASCADE,
  gd_id           TEXT    NOT NULL,
  rel_dir         TEXT    NOT NULL,
  name            TEXT    NOT NULL,
  size            INTEGER NOT NULL DEFAULT 0,
  sha1            TEXT    NOT NULL DEFAULT '',
  mime            TEXT    NOT NULL DEFAULT '',
  state           TEXT    NOT NULL DEFAULT 'pending' CHECK (state IN (
                    'pending','ok','exists','miss','no_sha1','filtered','skipped','conflict','uncertain','failed',
                    'need_upload','uploading','quota_deferred','too_large'
                  )),
  reason          TEXT    NOT NULL DEFAULT '',
  fid             TEXT    NOT NULL DEFAULT '',
  pickcode        TEXT    NOT NULL DEFAULT '',
  dst_cid         TEXT    NOT NULL DEFAULT '',
  via             TEXT    NOT NULL DEFAULT '',
  defer_until     INTEGER NOT NULL DEFAULT 0,
  bytes_sent      INTEGER NOT NULL DEFAULT 0,
  attempts        INTEGER NOT NULL DEFAULT 0,
  updated_at      INTEGER NOT NULL,
  UNIQUE (job_id, gd_id, rel_dir)
);
INSERT INTO rapid_job_items_v6(
  id, job_id, gd_id, rel_dir, name, size, sha1, mime, state, reason, fid, pickcode, dst_cid, attempts, updated_at
)
SELECT id, job_id, gd_id, rel_dir, name, size, sha1, mime, state, reason, fid, pickcode, dst_cid, attempts, updated_at
FROM rapid_job_items;
DROP TABLE rapid_job_items;
ALTER TABLE rapid_job_items_v6 RENAME TO rapid_job_items;
CREATE INDEX IF NOT EXISTS idx_rji_state ON rapid_job_items(job_id, state, rel_dir, name);

-- ③ 持久化备份计划规则
CREATE TABLE IF NOT EXISTS backup_rules (
  id               INTEGER PRIMARY KEY,
  name             TEXT    NOT NULL UNIQUE,
  enabled          INTEGER NOT NULL DEFAULT 1,
  drive_id         INTEGER REFERENCES cloud_drives(id) ON DELETE SET NULL,
  drive_name       TEXT    NOT NULL DEFAULT '',
  src_json         TEXT    NOT NULL,
  src_path         TEXT    NOT NULL DEFAULT '',
  dst_cid          TEXT    NOT NULL,
  dst_path         TEXT    NOT NULL DEFAULT '',
  transfer_mode    TEXT    NOT NULL DEFAULT 'rapid_then_upload'
                   CHECK (transfer_mode IN ('rapid_only','rapid_then_upload')),
  sync_mode        TEXT    NOT NULL DEFAULT 'copy' CHECK (sync_mode IN ('copy','sync')),
  conflict         TEXT    NOT NULL DEFAULT 'replace' CHECK (conflict IN ('replace','skip','rename')),
  dir_mode         TEXT    NOT NULL DEFAULT 'contents' CHECK (dir_mode IN ('contents','keep_root','flatten')),
  filter_json      TEXT    NOT NULL DEFAULT '{}',
  schedule_kind    TEXT    NOT NULL DEFAULT 'manual' CHECK (schedule_kind IN ('manual','cron','interval')),
  cron             TEXT    NOT NULL DEFAULT '',
  interval_min     INTEGER NOT NULL DEFAULT 60,
  next_run_at      INTEGER NOT NULL DEFAULT 0,
  last_job_id      INTEGER,
  last_run_at      INTEGER NOT NULL DEFAULT 0,
  last_result_json TEXT    NOT NULL DEFAULT '{}',
  options_json     TEXT    NOT NULL DEFAULT '{}',
  created_at       INTEGER NOT NULL,
  updated_at       INTEGER NOT NULL
);

-- ④ 阿里云 OSS 分片断点续传会话与已落盘分片台账
CREATE TABLE IF NOT EXISTS upload_sessions (
  id            INTEGER PRIMARY KEY,
  uid           TEXT    NOT NULL DEFAULT '',
  job_id        INTEGER NOT NULL REFERENCES rapid_jobs(id) ON DELETE CASCADE,
  item_id       INTEGER NOT NULL REFERENCES rapid_job_items(id) ON DELETE CASCADE,
  bucket        TEXT    NOT NULL,
  object        TEXT    NOT NULL,
  upload_id     TEXT    NOT NULL DEFAULT '',
  callback_json TEXT    NOT NULL DEFAULT '{}',
  part_size     INTEGER NOT NULL,
  size          INTEGER NOT NULL,
  sha1          TEXT    NOT NULL DEFAULT '',
  bytes_done    INTEGER NOT NULL DEFAULT 0,
  state         TEXT    NOT NULL DEFAULT 'active'
                CHECK (state IN ('active','completing','done','aborted','orphan')),
  created_at    INTEGER NOT NULL,
  updated_at    INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_usess_job  ON upload_sessions(job_id, state);
CREATE INDEX IF NOT EXISTS idx_usess_item ON upload_sessions(item_id, state);

CREATE TABLE IF NOT EXISTS upload_parts (
  session_id INTEGER NOT NULL REFERENCES upload_sessions(id) ON DELETE CASCADE,
  part_no    INTEGER NOT NULL,
  etag       TEXT    NOT NULL,
  size       INTEGER NOT NULL,
  md5        TEXT    NOT NULL DEFAULT '',
  done_at    INTEGER NOT NULL,
  PRIMARY KEY (session_id, part_no)
) WITHOUT ROWID;

-- ⑤ 24 小时滚动非秒传实体上传配额账本（按 115 uid 隔离，分钟聚合 + 活跃预占 + 手动校准审计）
CREATE TABLE IF NOT EXISTS upload_quota_buckets (
  uid       TEXT    NOT NULL,
  minute_ts INTEGER NOT NULL,
  bytes     INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (uid, minute_ts)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS upload_quota_reservations (
  id              INTEGER PRIMARY KEY,
  uid             TEXT    NOT NULL,
  job_id          INTEGER NOT NULL,
  item_id         INTEGER NOT NULL,
  bytes_total     INTEGER NOT NULL,
  bytes_remaining INTEGER NOT NULL,
  owner_pid       INTEGER NOT NULL,
  heartbeat_at    INTEGER NOT NULL,
  created_at      INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_uqres_uid ON upload_quota_reservations(uid);

CREATE TABLE IF NOT EXISTS upload_quota_adjust (
  id         INTEGER PRIMARY KEY,
  uid        TEXT    NOT NULL,
  bytes      INTEGER NOT NULL,
  hours_ago  REAL    NOT NULL DEFAULT 0,
  note       TEXT    NOT NULL DEFAULT '',
  created_at INTEGER NOT NULL
);

-- ⑥ 目录自定义缓存策略（支持 115 与 Google Drive；ttl_sec=0 表示永久缓存直至手动强制刷新，子目录自动继承）
CREATE TABLE IF NOT EXISTS dir_cache_policies (
  provider   TEXT    NOT NULL,
  folder_id  TEXT    NOT NULL,
  ttl_sec    INTEGER NOT NULL,
  updated_at INTEGER NOT NULL,
  PRIMARY KEY (provider, folder_id)
) WITHOUT ROWID;
"""

_MIGRATION_V7 = """
-- ========== Phase 7：官方 MediaInfo CLI 洗版探测缓存 + 多云快捷入口持久化 ==========
CREATE TABLE IF NOT EXISTS media_probes (
  key           TEXT    PRIMARY KEY,
  provider      TEXT    NOT NULL,
  file_id       TEXT    NOT NULL,
  name          TEXT    NOT NULL DEFAULT '',
  size          INTEGER NOT NULL DEFAULT 0,
  sha1          TEXT    NOT NULL DEFAULT '',
  mi_version    TEXT    NOT NULL DEFAULT '',
  summary_json  TEXT    NOT NULL DEFAULT '{}',
  raw_json_gz   BLOB,
  text_gz       BLOB,
  text_full_gz  BLOB,
  bytes_read    INTEGER NOT NULL DEFAULT 0,
  upstream_reqs INTEGER NOT NULL DEFAULT 0,
  elapsed_ms    INTEGER NOT NULL DEFAULT 0,
  truncated     INTEGER NOT NULL DEFAULT 0,
  created_at    INTEGER NOT NULL,
  last_access   INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_mprobes_ref ON media_probes(provider, file_id);
CREATE INDEX IF NOT EXISTS idx_mprobes_lru ON media_probes(last_access);

CREATE TABLE IF NOT EXISTS drive_pins (
  id              INTEGER PRIMARY KEY,
  provider        TEXT    NOT NULL,
  drive_id        INTEGER NOT NULL DEFAULT 0,
  corpus          TEXT    NOT NULL DEFAULT '',
  shared_drive_id TEXT    NOT NULL DEFAULT '',
  folder_id       TEXT    NOT NULL,
  name            TEXT    NOT NULL,
  path_json       TEXT    NOT NULL DEFAULT '[]',
  sort_order      INTEGER NOT NULL DEFAULT 0,
  created_at      INTEGER NOT NULL,
  UNIQUE (provider, folder_id)
);
CREATE INDEX IF NOT EXISTS idx_dpins_sort ON drive_pins(sort_order, id);

-- 扩展 fs_ops 允许 op='copy'（子表无外键依赖，安全重建）
CREATE TABLE fs_ops_v7 (
  id           INTEGER PRIMARY KEY,
  created_at   INTEGER NOT NULL,
  op           TEXT    NOT NULL CHECK (op IN ('rename','move','delete','mkdir','upload','copy')),
  uid          TEXT    NOT NULL DEFAULT '',
  payload      TEXT    NOT NULL,
  cloud_state  TEXT    NOT NULL CHECK (cloud_state IN ('done','partial')),
  cloud_detail TEXT    NOT NULL DEFAULT '',
  local_state  TEXT    NOT NULL DEFAULT 'queued'
               CHECK (local_state IN ('skipped_outside','queued','applying','applied','held','needs_sync','failed')),
  local_detail TEXT    NOT NULL DEFAULT '',
  mappings     TEXT    NOT NULL DEFAULT '',
  attempts     INTEGER NOT NULL DEFAULT 0,
  applied_at   INTEGER
);
INSERT INTO fs_ops_v7(id, created_at, op, uid, payload, cloud_state, cloud_detail, local_state, local_detail, mappings, attempts, applied_at)
SELECT id, created_at, op, uid, payload, cloud_state, cloud_detail, local_state, local_detail, mappings, attempts, applied_at FROM fs_ops;
DROP TABLE fs_ops;
ALTER TABLE fs_ops_v7 RENAME TO fs_ops;
CREATE INDEX IF NOT EXISTS idx_fs_ops_state ON fs_ops(local_state, id);
"""

_MIGRATION_V8 = """
-- ========== Phase 8：115 媒体智能整理作业与离线元数据库导入作业表 ==========
CREATE TABLE IF NOT EXISTS tidy_jobs (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  kind          TEXT NOT NULL CHECK (kind IN (
                  'preview','apply','undo_cloud','undo_writeback',
                  'metadb_import','metadb_verify','metadb_adopt'
                )),
  parent_id     INTEGER REFERENCES tidy_jobs(id) ON DELETE SET NULL,
  state         TEXT NOT NULL DEFAULT 'queued' CHECK (state IN (
                  'queued','running','cancelling','cancelled','done','partial','failed','interrupted'
                )),
  control       TEXT NOT NULL DEFAULT '' CHECK (control IN ('','cancel')),
  uid           TEXT NOT NULL DEFAULT '',
  scan_cid      TEXT NOT NULL DEFAULT '',
  scan_path     TEXT NOT NULL DEFAULT '',
  out_cid       TEXT NOT NULL DEFAULT '',
  out_path      TEXT NOT NULL DEFAULT '',
  options_json  TEXT NOT NULL DEFAULT '{}',
  phase         TEXT NOT NULL DEFAULT '',
  progress_json TEXT NOT NULL DEFAULT '{}',
  summary_json  TEXT NOT NULL DEFAULT '{}',
  run_id        TEXT NOT NULL DEFAULT '',
  plan_sha256   TEXT NOT NULL DEFAULT '',
  metadb_fp     TEXT NOT NULL DEFAULT '',
  cloud_seq     INTEGER NOT NULL DEFAULT 0,
  undo_state    TEXT NOT NULL DEFAULT '',
  wb_state      TEXT NOT NULL DEFAULT '',
  pid           INTEGER,
  heartbeat_at  TEXT,
  created_at    TEXT NOT NULL,
  started_at    TEXT,
  finished_at   TEXT,
  error         TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_tidy_jobs_state  ON tidy_jobs(state, id);
CREATE INDEX IF NOT EXISTS idx_tidy_jobs_parent ON tidy_jobs(parent_id);
CREATE INDEX IF NOT EXISTS idx_tidy_jobs_kind   ON tidy_jobs(kind, id);
"""

_MIGRATION_V9 = """
-- ========== Phase 9：本地文件夹 / SMB / SFTP 统一存储挂载表（纯增量，不重建 cloud_drives） ==========
CREATE TABLE IF NOT EXISTS storage_mounts (
  id              INTEGER PRIMARY KEY,
  kind            TEXT    NOT NULL CHECK (kind IN ('local','smb','sftp')),
  name            TEXT    NOT NULL UNIQUE,
  host            TEXT    NOT NULL DEFAULT '',
  port            INTEGER NOT NULL DEFAULT 0,
  share           TEXT    NOT NULL DEFAULT '',
  root_path       TEXT    NOT NULL DEFAULT '/',
  auth_kind       TEXT    NOT NULL DEFAULT 'none'
                  CHECK (auth_kind IN ('none','guest','password','key','password_key')),
  cred_secret_id  TEXT    NOT NULL DEFAULT '',
  options_json    TEXT    NOT NULL DEFAULT '{}',
  status          TEXT    NOT NULL DEFAULT 'unknown',
  last_error      TEXT    NOT NULL DEFAULT '',
  quota_json      TEXT    NOT NULL DEFAULT '{}',
  enabled         INTEGER NOT NULL DEFAULT 1,
  created_at      INTEGER NOT NULL,
  updated_at      INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_storage_mounts_kind ON storage_mounts(kind, enabled);
"""

_MIGRATION_V10 = """
-- ========== Phase 10：多 115 账号独立挂载表（与主账号 cookies-115.txt 彻底隔离，纯增量） ==========
CREATE TABLE IF NOT EXISTS p115_accounts (
  id              INTEGER PRIMARY KEY,
  name            TEXT    NOT NULL UNIQUE,
  uid             TEXT    NOT NULL DEFAULT '',
  user_name       TEXT    NOT NULL DEFAULT '',
  vip_label       TEXT    NOT NULL DEFAULT '',
  cred_secret_id  TEXT    NOT NULL DEFAULT '',
  space_total     INTEGER NOT NULL DEFAULT 0,
  space_remain    INTEGER NOT NULL DEFAULT 0,
  rate            REAL    NOT NULL DEFAULT 2.0,
  status          TEXT    NOT NULL DEFAULT 'unknown',
  last_error      TEXT    NOT NULL DEFAULT '',
  enabled         INTEGER NOT NULL DEFAULT 1,
  created_at      INTEGER NOT NULL,
  updated_at      INTEGER NOT NULL
);
"""

_MIGRATION_V11 = """
-- ========== Phase 11：GD 号池（滚动 24h 用量账本 + 直传共享盘调度 + London Worker 状态，纯增量） ==========
CREATE TABLE IF NOT EXISTS gd_pool_meta (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
) WITHOUT ROWID;
INSERT OR IGNORE INTO gd_pool_meta(key, value) VALUES ('daily_cap_bytes', '805306368000');

CREATE TABLE IF NOT EXISTS gd_pool_accounts (
  drive_id         INTEGER PRIMARY KEY REFERENCES cloud_drives(id) ON DELETE CASCADE,
  daily_cap_bytes  INTEGER NOT NULL DEFAULT 0,
  cooldown_until   INTEGER NOT NULL DEFAULT 0,
  cooling_reason   TEXT    NOT NULL DEFAULT '',
  last_error       TEXT    NOT NULL DEFAULT '',
  last_assigned_at INTEGER NOT NULL DEFAULT 0,
  updated_at       INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS gd_usage_events (
  id         INTEGER PRIMARY KEY,
  drive_id   INTEGER NOT NULL REFERENCES cloud_drives(id) ON DELETE CASCADE,
  ts         INTEGER NOT NULL,
  bytes      INTEGER NOT NULL,
  job_id     INTEGER NOT NULL DEFAULT 0,
  file_id    INTEGER NOT NULL DEFAULT 0,
  note       TEXT    NOT NULL DEFAULT '',
  created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_gd_usage_drive_ts ON gd_usage_events(drive_id, ts);

CREATE TABLE IF NOT EXISTS gd_jobs (
  id                    INTEGER PRIMARY KEY,
  name                  TEXT    NOT NULL,
  source_kind           TEXT    NOT NULL CHECK (source_kind IN ('gd','local')),
  source_drive_id       INTEGER NOT NULL DEFAULT 0,
  source_folder_id      TEXT    NOT NULL DEFAULT '',
  source_folder_path    TEXT    NOT NULL DEFAULT '',
  source_local_path     TEXT    NOT NULL DEFAULT '',
  target_shared_drive_id TEXT   NOT NULL DEFAULT '',
  target_folder_id      TEXT    NOT NULL DEFAULT '',
  target_folder_path    TEXT    NOT NULL DEFAULT '',
  state                 TEXT    NOT NULL DEFAULT 'queued' CHECK (state IN
                          ('queued','running','waiting-cooling','waiting-capacity','paused','cancelled','done','error')),
  paused                INTEGER NOT NULL DEFAULT 0,
  control               TEXT    NOT NULL DEFAULT '' CHECK (control IN ('','pause','cancel')),
  created_at            INTEGER NOT NULL,
  started_at            INTEGER NOT NULL DEFAULT 0,
  finished_at           INTEGER NOT NULL DEFAULT 0,
  updated_at            INTEGER NOT NULL,
  error                 TEXT    NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_gd_jobs_state ON gd_jobs(state, id);

CREATE TABLE IF NOT EXISTS gd_job_files (
  id               INTEGER PRIMARY KEY,
  job_id           INTEGER NOT NULL REFERENCES gd_jobs(id) ON DELETE CASCADE,
  rel_path         TEXT    NOT NULL,
  size             INTEGER NOT NULL DEFAULT 0,
  state            TEXT    NOT NULL DEFAULT 'pending' CHECK (state IN
                     ('pending','assigned','uploading','done','error','cancelled','skipped')),
  assigned_drive_id INTEGER,
  bytes_done       INTEGER NOT NULL DEFAULT 0,
  error            TEXT    NOT NULL DEFAULT '',
  attempts         INTEGER NOT NULL DEFAULT 0,
  next_try_at      INTEGER NOT NULL DEFAULT 0,
  wait_reason      TEXT    NOT NULL DEFAULT '',
  updated_at       INTEGER NOT NULL,
  UNIQUE (job_id, rel_path)
);
CREATE INDEX IF NOT EXISTS idx_gd_jf_job_state ON gd_job_files(job_id, state);
CREATE INDEX IF NOT EXISTS idx_gd_jf_drive     ON gd_job_files(assigned_drive_id, state);

CREATE TABLE IF NOT EXISTS gd_workers (
  worker_id TEXT PRIMARY KEY,
  hostname  TEXT NOT NULL DEFAULT '',
  version   TEXT NOT NULL DEFAULT '',
  last_seen INTEGER NOT NULL DEFAULT 0,
  created_at INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS gd_worker_accounts (
  worker_id       TEXT    NOT NULL REFERENCES gd_workers(worker_id) ON DELETE CASCADE,
  drive_id        INTEGER NOT NULL,
  state           TEXT    NOT NULL DEFAULT 'idle',
  current_file_id INTEGER,
  current_path    TEXT    NOT NULL DEFAULT '',
  bytes_done      INTEGER NOT NULL DEFAULT 0,
  size            INTEGER NOT NULL DEFAULT 0,
  speed           REAL    NOT NULL DEFAULT 0,
  files_done      INTEGER NOT NULL DEFAULT 0,
  files_total     INTEGER NOT NULL DEFAULT 0,
  error           TEXT    NOT NULL DEFAULT '',
  updated_at      INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (worker_id, drive_id)
) WITHOUT ROWID;
"""

MIGRATIONS: list[tuple[int, str]] = [
    (1, _MIGRATION_V1),
    (2, _MIGRATION_V2),
    (3, _MIGRATION_V3),
    (4, _MIGRATION_V4),
    (5, _MIGRATION_V5),
    (6, _MIGRATION_V6),
    (7, _MIGRATION_V7),
    (8, _MIGRATION_V8),
    (9, _MIGRATION_V9),
    (10, _MIGRATION_V10),
    (11, _MIGRATION_V11),
]


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True, slots=True)
class MappingRow:
    id: int
    name: str
    cloud_cid: str
    cloud_path: str
    local_root: str
    emby_root: str
    last_run_id: Optional[int]
    last_ok_at: Optional[str]
    tree_life_id: int = 0
    life_flag: str = ""


@dataclass(frozen=True, slots=True)
class DirRow:
    cid: str
    mapping_id: int
    parent_cid: str
    name: str
    rel_path: str
    local_rel: str
    local_key: str
    last_seen_run: int


@dataclass(frozen=True, slots=True)
class FileRow:
    fid: str
    mapping_id: int
    parent_cid: str
    pickcode: str
    sha1: str
    size: int
    name: str
    ext: str
    rel_path: str
    mtime: int
    file_type: str
    local_rel: Optional[str]
    local_key: Optional[str]
    local_size: Optional[int]
    local_mtime_ns: Optional[int]
    state: str
    state_detail: Optional[str]
    attempts: int
    first_seen_run: int
    last_seen_run: int
    updated_at: str


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """显式 BEGIN IMMEDIATE 写事务上下文（COMMIT 失败也会安全回滚）。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise


def _ensure_pull_meta_columns(conn: sqlite3.Connection) -> None:
    """轻量向后兼容迁移：为既有库的 life_pending_pull 补齐 mapping_name/ancestors_json 可空列。"""
    cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(life_pending_pull)").fetchall()}
    if not cols or ("mapping_name" in cols and "ancestors_json" in cols):
        return
    with transaction(conn):
        cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(life_pending_pull)").fetchall()}
        for col in ("mapping_name", "ancestors_json"):
            if col not in cols:
                conn.execute(f"ALTER TABLE life_pending_pull ADD COLUMN {col} TEXT DEFAULT ''")


def ensure_schema(conn: sqlite3.Connection) -> int:
    """按 PRAGMA user_version 顺序执行未应用的建表与迁移脚本。"""
    cur_ver = int(conn.execute("PRAGMA user_version").fetchone()[0])
    if cur_ver > SCHEMA_VERSION:
        raise RuntimeError(
            f"数据库 schema 版本 (v{cur_ver}) 高于当前代码支持版本 (v{SCHEMA_VERSION})，请升级 hub115 后再运行。"
        )
    if cur_ver == SCHEMA_VERSION:
        _ensure_pull_meta_columns(conn)
        return cur_ver

    with transaction(conn):
        cur_ver = int(conn.execute("PRAGMA user_version").fetchone()[0])
        for ver, sql in MIGRATIONS:
            if ver > cur_ver:
                # executescript 会隐式提交当前事务，逐条拆分执行以保持在 BEGIN IMMEDIATE 内
                for stmt in _split_sql_statements(sql):
                    conn.execute(stmt)
                conn.execute(f"PRAGMA user_version = {ver}")
                cur_ver = ver
    _ensure_pull_meta_columns(conn)
    return cur_ver


def _split_sql_statements(script: str) -> list[str]:
    stmts: list[str] = []
    buf: list[str] = []
    for line in script.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("--"):
            continue
        buf.append(line)
        joined = "\n".join(buf)
        if sqlite3.complete_statement(joined):
            stmts.append(joined.strip())
            buf.clear()
    if buf:
        tail = "\n".join(buf).strip()
        if tail:
            stmts.append(tail)
    return stmts


def connect(path: Path | None, *, readonly: bool = False, check_same_thread: bool = True) -> sqlite3.Connection:
    """
    打开 SQLite 连接：
      - path=None：内存库（用于 DB 尚不存在时的 dry-run，零磁盘副作用）；
      - readonly=True：?mode=ro + query_only=ON（不触发任何 WAL 写操作）；
      - readonly=False：自动建父目录、启用 WAL 并执行 ensure_schema。
    """
    if path is None:
        conn = sqlite3.connect(":memory:", timeout=30.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        for p in ("foreign_keys=ON", "temp_store=MEMORY"):
            conn.execute(f"PRAGMA {p}")
        ensure_schema(conn)
        return conn

    p = Path(path)
    if readonly:
        uri_path = urllib.parse.quote(p.resolve().as_posix(), safe="/:")
        conn = sqlite3.connect(
            f"file:{uri_path}?mode=ro",
            uri=True,
            timeout=30.0,
            isolation_level=None,
            check_same_thread=check_same_thread,
        )
        conn.row_factory = sqlite3.Row
        for pr in ("query_only=ON", "foreign_keys=ON", "busy_timeout=30000", "temp_store=MEMORY", "cache_size=-20000"):
            conn.execute(f"PRAGMA {pr}")
        db_key = (str(p.resolve()), int(p.stat().st_ino or 0) if hasattr(p.stat(), "st_ino") else 0)
        if db_key not in _VERIFIED_DB_KEYS and db_key not in _VERIFIED_RO_DB_KEYS:
            cur_ver = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if cur_ver > SCHEMA_VERSION:
                conn.close()
                raise RuntimeError(
                    f"数据库 schema 版本 (v{cur_ver}) 高于当前代码支持版本 (v{SCHEMA_VERSION})，请升级 hub115。"
                )
            if cur_ver == 0:
                conn.close()
                raise RuntimeError(f"数据库文件尚未初始化 (user_version=0): {p}")
            if len(_VERIFIED_RO_DB_KEYS) < 64:
                _VERIFIED_RO_DB_KEYS.add(db_key)
        return conn

    existed_before = p.is_file()
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p), timeout=30.0, isolation_level=None, check_same_thread=check_same_thread)
    conn.row_factory = sqlite3.Row
    db_key_w = (str(p.resolve()), int(p.stat().st_ino or 0) if (existed_before and hasattr(p.stat(), "st_ino")) else -1)
    if existed_before and db_key_w[1] >= 0 and db_key_w in _VERIFIED_DB_KEYS:
        for pr in ("synchronous=NORMAL", "foreign_keys=ON", "busy_timeout=30000", "temp_store=MEMORY", "cache_size=-20000"):
            conn.execute(f"PRAGMA {pr}")
        return conn
    for pr in (
        "journal_mode=WAL",
        "synchronous=NORMAL",
        "foreign_keys=ON",
        "busy_timeout=30000",
        "temp_store=MEMORY",
        "cache_size=-20000",
    ):
        conn.execute(f"PRAGMA {pr}")
    ensure_schema(conn)
    try:
        st_now = p.stat()
        if len(_VERIFIED_DB_KEYS) < 64:
            _VERIFIED_DB_KEYS.add((str(p.resolve()), int(getattr(st_now, "st_ino", 0) or 0)))
    except OSError:
        pass
    return conn


# ---------------------------------------------------------------- Phase 1 DAO

def load_mapping_row(conn: sqlite3.Connection, name: str) -> Optional[MappingRow]:
    row = conn.execute(
        "SELECT * FROM mappings WHERE name = ?",
        (name,),
    ).fetchone()
    if row is None:
        return None
    keys = row.keys()
    return MappingRow(
        id=int(row["id"]),
        name=str(row["name"]),
        cloud_cid=str(row["cloud_cid"]),
        cloud_path=str(row["cloud_path"]),
        local_root=str(row["local_root"]),
        emby_root=str(row["emby_root"]),
        last_run_id=int(row["last_run_id"]) if row["last_run_id"] is not None else None,
        last_ok_at=str(row["last_ok_at"]) if row["last_ok_at"] is not None else None,
        tree_life_id=int(row["tree_life_id"] or 0) if "tree_life_id" in keys else 0,
        life_flag=str(row["life_flag"] or "") if "life_flag" in keys else "",
    )


def ensure_mapping_row(
    conn: sqlite3.Connection,
    *,
    name: str,
    cloud_cid: str,
    cloud_path: str,
    local_root: str,
    emby_root: str,
) -> MappingRow:
    now = utc_now_iso()
    existing = load_mapping_row(conn, name)
    if existing is None:
        with transaction(conn):
            cur = conn.execute(
                "INSERT INTO mappings(name, cloud_cid, cloud_path, local_root, emby_root, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (name, cloud_cid, cloud_path, local_root, emby_root, now, now),
            )
            mid = int(cur.lastrowid)
        return MappingRow(
            id=mid,
            name=name,
            cloud_cid=cloud_cid,
            cloud_path=cloud_path,
            local_root=local_root,
            emby_root=emby_root,
            last_run_id=None,
            last_ok_at=None,
        )
    if existing.cloud_path != cloud_path or existing.local_root != local_root or existing.emby_root != emby_root:
        with transaction(conn):
            conn.execute(
                "UPDATE mappings SET cloud_path = ?, local_root = ?, emby_root = ?, updated_at = ? WHERE id = ?",
                (cloud_path, local_root, emby_root, now, existing.id),
            )
        return MappingRow(
            id=existing.id,
            name=existing.name,
            cloud_cid=existing.cloud_cid,
            cloud_path=cloud_path,
            local_root=local_root,
            emby_root=emby_root,
            last_run_id=existing.last_run_id,
            last_ok_at=existing.last_ok_at,
        )
    return existing


def mark_mapping_synced(conn: sqlite3.Connection, mapping_id: int, run_id: int, *, ok: bool) -> None:
    now = utc_now_iso()
    with transaction(conn):
        if ok:
            conn.execute(
                "UPDATE mappings SET last_run_id = ?, last_ok_at = ?, updated_at = ? WHERE id = ?",
                (run_id, now, now, mapping_id),
            )
        else:
            conn.execute(
                "UPDATE mappings SET last_run_id = ?, updated_at = ? WHERE id = ?",
                (run_id, now, mapping_id),
            )


def load_mapping_dirs(conn: sqlite3.Connection, mapping_id: int) -> dict[str, DirRow]:
    rows = conn.execute(
        "SELECT cid, mapping_id, parent_cid, name, rel_path, local_rel, local_key, last_seen_run "
        "FROM master_dirs WHERE mapping_id = ?",
        (mapping_id,),
    ).fetchall()
    return {
        str(r["cid"]): DirRow(
            cid=str(r["cid"]),
            mapping_id=int(r["mapping_id"]),
            parent_cid=str(r["parent_cid"]),
            name=str(r["name"]),
            rel_path=str(r["rel_path"]),
            local_rel=str(r["local_rel"]),
            local_key=str(r["local_key"]),
            last_seen_run=int(r["last_seen_run"]),
        )
        for r in rows
    }


def load_mapping_files(conn: sqlite3.Connection, mapping_id: int) -> dict[str, FileRow]:
    rows = conn.execute(
        "SELECT fid, mapping_id, parent_cid, pickcode, sha1, size, name, ext, rel_path, mtime, "
        "file_type, local_rel, local_key, local_size, local_mtime_ns, state, state_detail, "
        "attempts, first_seen_run, last_seen_run, updated_at "
        "FROM master_files WHERE mapping_id = ?",
        (mapping_id,),
    ).fetchall()
    return {
        str(r["fid"]): FileRow(
            fid=str(r["fid"]),
            mapping_id=int(r["mapping_id"]),
            parent_cid=str(r["parent_cid"]),
            pickcode=str(r["pickcode"]),
            sha1=str(r["sha1"]),
            size=int(r["size"]),
            name=str(r["name"]),
            ext=str(r["ext"]),
            rel_path=str(r["rel_path"]),
            mtime=int(r["mtime"]),
            file_type=str(r["file_type"]),
            local_rel=str(r["local_rel"]) if r["local_rel"] is not None else None,
            local_key=str(r["local_key"]) if r["local_key"] is not None else None,
            local_size=int(r["local_size"]) if r["local_size"] is not None else None,
            local_mtime_ns=int(r["local_mtime_ns"]) if r["local_mtime_ns"] is not None else None,
            state=str(r["state"]),
            state_detail=str(r["state_detail"]) if r["state_detail"] is not None else None,
            attempts=int(r["attempts"]),
            first_seen_run=int(r["first_seen_run"]),
            last_seen_run=int(r["last_seen_run"]),
            updated_at=str(r["updated_at"]),
        )
        for r in rows
    }


def create_sync_run(conn: sqlite3.Connection, mapping_names: Sequence[str], *, trigger: str = "sync") -> int:
    now = utc_now_iso()
    with transaction(conn):
        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(sync_runs)").fetchall()}
        if "trigger" in cols:
            cur = conn.execute(
                "INSERT INTO sync_runs(started_at, mappings, status, stats_json, api_calls, trigger) "
                "VALUES (?, ?, 'running', '{}', 0, ?)",
                (now, json.dumps(list(mapping_names), ensure_ascii=False), str(trigger or "sync")),
            )
        else:
            cur = conn.execute(
                "INSERT INTO sync_runs(started_at, mappings, status, stats_json, api_calls) VALUES (?, ?, 'running', '{}', 0)",
                (now, json.dumps(list(mapping_names), ensure_ascii=False)),
            )
        return int(cur.lastrowid)


def finish_sync_run(
    conn: sqlite3.Connection,
    run_id: int,
    *,
    status: str,
    stats: Mapping[str, Any],
    api_calls: int,
    error: str = "",
) -> None:
    now = utc_now_iso()
    with transaction(conn):
        conn.execute(
            "UPDATE sync_runs SET finished_at = ?, status = ?, stats_json = ?, api_calls = ?, error = ? WHERE id = ?",
            (now, status, json.dumps(stats, ensure_ascii=False), int(api_calls), error or None, run_id),
        )


def _chunk_list(seq: Sequence[Any], size: int = 500) -> Iterator[Sequence[Any]]:
    step = max(1, int(size))
    for i in range(0, len(seq), step):
        yield seq[i : i + step]


def apply_dir_changes(
    conn: sqlite3.Connection,
    *,
    mapping_id: int,
    deletes: Sequence[str],
    upserts: Sequence[Mapping[str, Any]],
    moved_cids: Optional[Sequence[str]] = None,
) -> None:
    """在单次原子事务内更新 master_dirs（仅对确有路径变更的目录暂存 local_key，避免全量未变目录重建唯一索引）。"""
    if not deletes and not upserts:
        return
    with transaction(conn):
        for part in _chunk_list(list(deletes), 2000):
            ph = ",".join("?" for _ in part)
            conn.execute(f"DELETE FROM master_dirs WHERE mapping_id = ? AND cid IN ({ph})", [mapping_id, *part])

        if upserts:
            tmp_targets = list(moved_cids) if moved_cids is not None else [str(d["cid"]) for d in upserts]
            for part in _chunk_list(tmp_targets, 2000):
                ph = ",".join("?" for _ in part)
                conn.execute(
                    f"UPDATE master_dirs SET local_key = '__tmp__:' || cid WHERE cid IN ({ph})",
                    part,
                )
            for part in _chunk_list(list(upserts), 2000):
                conn.executemany(
                    "INSERT INTO master_dirs(cid, mapping_id, parent_cid, name, rel_path, local_rel, local_key, last_seen_run) "
                    "VALUES (:cid, :mapping_id, :parent_cid, :name, :rel_path, :local_rel, :local_key, :last_seen_run) "
                    "ON CONFLICT(cid) DO UPDATE SET "
                    "mapping_id=excluded.mapping_id, parent_cid=excluded.parent_cid, name=excluded.name, "
                    "rel_path=excluded.rel_path, local_rel=excluded.local_rel, local_key=excluded.local_key, "
                    "last_seen_run=excluded.last_seen_run",
                    part,
                )


def apply_file_changes(
    conn: sqlite3.Connection,
    *,
    mapping_id: int,
    deletes: Sequence[str],
    upserts: Sequence[Mapping[str, Any]],
    inplace_updates: Sequence[Mapping[str, Any]] = (),
    moved_fids: Optional[Sequence[str]] = None,
) -> None:
    """
    在单次原子事务内高速更新 master_files：
      1) 按 mapping_id 删除本 mapping 过期行；
      2) inplace_updates（纯原地覆写，路径/pickcode/sha1 均未变）：走轻量 UPDATE，完全不碰 uq_files_local / uq_files_pc / idx_files_sha1 / idx_files_parent 四大索引；
      3) 仅对路径发生变更的 moved_fids 清空 local_key 防跨批改名/互换撞 UNIQUE（纯新增 INSERT 零额外 UPDATE）；
      4) 分块（2000/批）executemany 原子提交。
    """
    if not deletes and not upserts and not inplace_updates:
        return
    with transaction(conn):
        for part in _chunk_list(list(deletes), 2000):
            ph = ",".join("?" for _ in part)
            conn.execute(f"DELETE FROM master_files WHERE mapping_id = ? AND fid IN ({ph})", [mapping_id, *part])

        if inplace_updates:
            for part in _chunk_list(list(inplace_updates), 2000):
                conn.executemany(
                    "UPDATE master_files SET "
                    "local_size=:local_size, local_mtime_ns=:local_mtime_ns, "
                    "state=:state, state_detail=:state_detail, attempts=:attempts, "
                    "last_seen_run=:last_seen_run, updated_at=:updated_at "
                    "WHERE fid=:fid",
                    part,
                )

        if upserts:
            # 跨映射迁移保护（Issue #21）：若某个 fid 原属其他 mapping 且本地已有受管 STRM，
            # 在被目标 mapping 接管前为原 mapping 保留一条 __relocated__ 墓碑行（清 pickcode/sha1 避开唯一索引与 302 查表），
            # 使原 mapping 后续同步时依然走 _verify_managed_for_delete 校验，避免用户修改过的 STRM 被误当作孤儿删除。
            upsert_fids = [str(f["fid"]) for f in upserts if f.get("fid")]
            relocated_rows: list[tuple[Any, ...]] = []
            for part in _chunk_list(upsert_fids, 1000):
                ph = ",".join("?" for _ in part)
                # 若文件先前曾从当前 mapping 迁出并留下墓碑，重新迁回时先清除旧墓碑防撞 uq_files_local
                old_tomb_fids = [f"__relocated__:{mapping_id}:{x}" for x in part]
                ph_t = ",".join("?" for _ in old_tomb_fids)
                conn.execute(f"DELETE FROM master_files WHERE mapping_id = ? AND fid IN ({ph_t})", [mapping_id, *old_tomb_fids])

                prev_rows = conn.execute(
                    f"SELECT fid, mapping_id, parent_cid, pickcode, sha1, size, name, ext, rel_path, mtime, "
                    f"file_type, local_rel, local_key, local_size, local_mtime_ns, state, "
                    f"attempts, first_seen_run, last_seen_run, updated_at "
                    f"FROM master_files WHERE fid IN ({ph}) AND mapping_id <> ? AND local_rel IS NOT NULL AND local_rel <> ''",
                    [*part, mapping_id],
                ).fetchall()
                for pr in prev_rows:
                    old_mid = int(pr["mapping_id"])
                    tomb_fid = f"__relocated__:{old_mid}:{pr['fid']}"
                    old_pc = str(pr["pickcode"] or "")
                    old_sha1 = str(pr["sha1"] or "")
                    relocated_rows.append(
                        (
                            tomb_fid,
                            old_mid,
                            str(pr["parent_cid"] or ""),
                            "",
                            "",
                            int(pr["size"] or 0),
                            str(pr["name"] or ""),
                            str(pr["ext"] or ""),
                            str(pr["rel_path"] or ""),
                            int(pr["mtime"] or 0),
                            str(pr["file_type"] or "video"),
                            pr["local_rel"],
                            pr["local_key"],
                            pr["local_size"],
                            pr["local_mtime_ns"],
                            str(pr["state"] or "synced"),
                            f"relocated:{old_pc}:{old_sha1}",
                            int(pr["attempts"] or 0),
                            int(pr["first_seen_run"] or 0),
                            int(pr["last_seen_run"] or 0),
                            str(pr["updated_at"] or ""),
                        )
                    )

            null_targets = list(moved_fids) if moved_fids is not None else [str(f["fid"]) for f in upserts]
            # 对将要被接管跨映射迁移的 fid 也先置空 local_key，随后立即写入墓碑行接续原 (old_mapping_id, local_key)
            if relocated_rows:
                reloc_orig_fids = [str(r[0]).split(":", 2)[2] for r in relocated_rows]
                null_targets = list(dict.fromkeys([*null_targets, *reloc_orig_fids]))
            for part in _chunk_list(null_targets, 2000):
                ph = ",".join("?" for _ in part)
                conn.execute(f"UPDATE master_files SET local_key = NULL WHERE fid IN ({ph})", part)
            for part in _chunk_list(list(upserts), 2000):
                conn.executemany(
                    "INSERT INTO master_files("
                    "fid, mapping_id, parent_cid, pickcode, sha1, size, name, ext, rel_path, mtime, "
                    "file_type, local_rel, local_key, local_size, local_mtime_ns, state, state_detail, "
                    "attempts, first_seen_run, last_seen_run, updated_at"
                    ") VALUES ("
                    ":fid, :mapping_id, :parent_cid, :pickcode, :sha1, :size, :name, :ext, :rel_path, :mtime, "
                    ":file_type, :local_rel, :local_key, :local_size, :local_mtime_ns, :state, :state_detail, "
                    ":attempts, :first_seen_run, :last_seen_run, :updated_at"
                    ") ON CONFLICT(fid) DO UPDATE SET "
                    "mapping_id=excluded.mapping_id, parent_cid=excluded.parent_cid, pickcode=excluded.pickcode, "
                    "sha1=excluded.sha1, size=excluded.size, name=excluded.name, ext=excluded.ext, "
                    "rel_path=excluded.rel_path, mtime=excluded.mtime, file_type=excluded.file_type, "
                    "local_rel=excluded.local_rel, local_key=excluded.local_key, "
                    "local_size=excluded.local_size, local_mtime_ns=excluded.local_mtime_ns, "
                    "state=excluded.state, state_detail=excluded.state_detail, attempts=excluded.attempts, "
                    "last_seen_run=excluded.last_seen_run, updated_at=excluded.updated_at",
                    part,
                )
            if relocated_rows:
                for part in _chunk_list(relocated_rows, 2000):
                    conn.executemany(
                        "INSERT OR REPLACE INTO master_files("
                        "fid, mapping_id, parent_cid, pickcode, sha1, size, name, ext, rel_path, mtime, "
                        "file_type, local_rel, local_key, local_size, local_mtime_ns, state, state_detail, "
                        "attempts, first_seen_run, last_seen_run, updated_at"
                        ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        part,
                    )


def touch_last_seen_files(conn: sqlite3.Connection, fids: Iterable[str], run_id: int) -> None:
    fid_list = [str(x) for x in fids if x]
    if not fid_list:
        return
    with transaction(conn):
        for part in _chunk_list(fid_list, 2000):
            ph = ",".join("?" for _ in part)
            conn.execute(
                f"UPDATE master_files SET last_seen_run = ? WHERE fid IN ({ph})",
                [run_id, *part],
            )


def lookup_master_for_gateway(
    conn: sqlite3.Connection,
    pickcode: str,
    sha1: str,
) -> Optional[MasterFileRef]:
    """
    302 播放网关只读查主索引：先按 pickcode 精准查（uq_files_pc，若带 sha1 则双重校验防单因子绕过），
    未命中按 40 位大写 sha1 回退查（idx_files_sha1）。
    注意：SQLite 部分索引要求 WHERE 显式包含 `pickcode <> ''` / `sha1 <> ''` 才会命中 B-Tree 索引，避免 38 万行全表扫描。
    """
    row = None
    sha1_u = str(sha1 or "").strip().upper()
    if pickcode:
        cand = conn.execute(
            "SELECT fid, pickcode, sha1, size, name FROM master_files "
            "WHERE pickcode = ? AND pickcode <> '' AND file_type = 'video' LIMIT 1",
            (pickcode,),
        ).fetchone()
        if cand is not None:
            stored_sha1 = str(cand["sha1"] or "").upper()
            # 容错：URL 未传有效 40 位 sha1（如全 0 诊断占位）或两者一致时放行；显式传入其他 40 位 sha1 且不匹配时拒绝
            if (not sha1_u) or sha1_u == ("0" * 40) or (not stored_sha1) or stored_sha1 == sha1_u:
                row = cand
    if row is None and sha1_u and sha1_u != ("0" * 40):
        row = conn.execute(
            "SELECT fid, pickcode, sha1, size, name FROM master_files "
            "WHERE sha1 = ? AND sha1 <> '' AND file_type = 'video' ORDER BY updated_at DESC, fid DESC LIMIT 1",
            (sha1_u,),
        ).fetchone()
    if row is None:
        return None
    return MasterFileRef(
        fid=str(row["fid"]),
        pickcode=str(row["pickcode"]),
        sha1=str(row["sha1"]),
        size=int(row["size"]),
        name=str(row["name"]),
    )


def get_status_summary(
    conn: sqlite3.Connection,
    *,
    mapping_names: Optional[Sequence[str]] = None,
) -> dict[str, Any]:
    """只读汇总数据库状态（供 `hub115 status` 使用，不联网）。"""
    schema_ver = int(conn.execute("PRAGMA user_version").fetchone()[0])

    if mapping_names:
        ph = ",".join("?" for _ in mapping_names)
        map_rows = conn.execute(
            f"SELECT id, name, cloud_cid, cloud_path, local_root, emby_root, last_run_id, last_ok_at "
            f"FROM mappings WHERE name IN ({ph}) ORDER BY id",
            list(mapping_names),
        ).fetchall()
    else:
        map_rows = conn.execute(
            "SELECT id, name, cloud_cid, cloud_path, local_root, emby_root, last_run_id, last_ok_at "
            "FROM mappings ORDER BY id"
        ).fetchall()

    mappings_out: list[dict[str, Any]] = []
    for mr in map_rows:
        mid = int(mr["id"])
        dir_cnt = int(conn.execute("SELECT COUNT(*) FROM master_dirs WHERE mapping_id = ?", (mid,)).fetchone()[0])
        stat_rows = conn.execute(
            "SELECT file_type, state, COUNT(*) AS cnt, COALESCE(SUM(size), 0) AS total_size "
            "FROM master_files WHERE mapping_id = ? GROUP BY file_type, state",
            (mid,),
        ).fetchall()
        video_by_state: dict[str, int] = {}
        sub_by_state: dict[str, int] = {}
        video_bytes = 0
        sub_bytes = 0
        for sr in stat_rows:
            ft = str(sr["file_type"])
            st = str(sr["state"])
            cnt = int(sr["cnt"])
            sz = int(sr["total_size"])
            if ft == "video":
                video_by_state[st] = cnt
                video_bytes += sz
            else:
                sub_by_state[st] = cnt
                sub_bytes += sz
        mappings_out.append(
            {
                "name": str(mr["name"]),
                "cloud_cid": str(mr["cloud_cid"]),
                "cloud_path": str(mr["cloud_path"]),
                "local_root": str(mr["local_root"]),
                "emby_root": str(mr["emby_root"]),
                "last_run_id": mr["last_run_id"],
                "last_ok_at": mr["last_ok_at"],
                "dirs": dir_cnt,
                "videos": {"total": sum(video_by_state.values()), "bytes": video_bytes, "by_state": video_by_state},
                "subtitles": {"total": sum(sub_by_state.values()), "bytes": sub_bytes, "by_state": sub_by_state},
            }
        )

    last_runs = [
        dict(r)
        for r in conn.execute(
            "SELECT id, started_at, finished_at, mappings, status, api_calls, error "
            "FROM sync_runs ORDER BY id DESC LIMIT 5"
        ).fetchall()
    ]
    if schema_ver >= 2:
        worker_acc_cnt = int(conn.execute("SELECT COUNT(*) FROM accounts WHERE kind IN ('pool','relay')").fetchone()[0])
        user_acc_cnt = int(conn.execute("SELECT COUNT(*) FROM accounts WHERE kind = 'user'").fetchone()[0])
        worker_file_cnt = int(conn.execute("SELECT COUNT(*) FROM account_files WHERE state = 'ready'").fetchone()[0])
    else:
        worker_acc_cnt = int(conn.execute("SELECT COUNT(*) FROM worker_accounts").fetchone()[0])
        user_acc_cnt = 0
        worker_file_cnt = int(conn.execute("SELECT COUNT(*) FROM worker_files").fetchone()[0])
    pending_cleanup = int(
        conn.execute("SELECT COUNT(*) FROM transfer_jobs WHERE state = 'cleanup_pending'").fetchone()[0]
    )

    return {
        "schema_version": schema_ver,
        "mappings": mappings_out,
        "recent_runs": last_runs,
        "phase2_pool": {
            "worker_accounts": worker_acc_cnt,
            "user_accounts": user_acc_cnt,
            "worker_files": worker_file_cnt,
            "cleanup_pending_jobs": pending_cleanup,
        },
    }


def get_subtree_stats(
    conn: sqlite3.Connection, mapping_name: str, subtrees: Sequence[Sequence[str]]
) -> list[dict[str, Any]]:
    """
    按映射内的子目录汇总视频/字幕（只读）。subtrees 每组是若干相对目录，组内取并集；
    返回与各组对应的 {"videos": ..., "subtitles": ...}，结构同 get_status_summary。单次扫描完成。
    """
    # 组内嵌套的目录只留最外层，之后各目录互不重叠，组的数字就是目录数字之和
    groups = [{d for d in g if not any(d.startswith(o + "/") for o in g)} for g in subtrees]
    dirs = sorted(set().union(*groups))
    # 每个目录只算一次、直接在聚合里判断：按标志分组要对全部行做临时排序，几十万行时慢数倍
    cols = ", ".join(
        f"SUM(p >= ? AND p < ?) AS n{i}, SUM(CASE WHEN p >= ? AND p < ? THEN size END) AS b{i}" for i in range(len(dirs))
    )
    params = [bound for d in dirs for bound in (d + "/", d + "0") * 2]  # "0" 是 "/" 的下一个字符
    rows = conn.execute(
        f"SELECT file_type, state, {cols} "
        "FROM (SELECT file_type, state, size, COALESCE(local_rel, rel_path) AS p FROM master_files "
        "WHERE mapping_id = (SELECT id FROM mappings WHERE name = ?)) "
        "GROUP BY file_type, state",
        [*params, mapping_name],
    ).fetchall()

    out: list[dict[str, Any]] = [
        {kind: {"total": 0, "bytes": 0, "by_state": {}} for kind in ("videos", "subtitles")} for _ in groups
    ]
    for r in rows:
        kind = "videos" if r["file_type"] == "video" else "subtitles"
        for i, d in enumerate(dirs):
            if not (cnt := int(r[f"n{i}"] or 0)):
                continue
            for group, st in zip(groups, out):
                if d in group:
                    agg = st[kind]
                    agg["total"] += cnt
                    agg["bytes"] += int(r[f"b{i}"] or 0)
                    agg["by_state"][r["state"]] = agg["by_state"].get(r["state"], 0) + cnt
    return out


# ---------------------------------------------------------------- Phase 3：生活事件 & Emby 去抖 DAO

_LIFE_STATE_FIELDS = frozenset({
    "uid", "poll_id", "poll_time", "applied_id", "anchor_mode", "anchored_at",
    "needs_full", "paused", "status", "channel_eff", "app_risk_until", "fail_streak", "next_poll_at",
    "last_poll_at", "last_event_time", "last_ok_at", "last_error", "stats_json",
    "housekeep_at", "updated_at",
})


def _default_life_state() -> dict[str, Any]:
    return {
        "uid": "", "poll_id": 0, "poll_time": 0, "applied_id": 0,
        "anchor_mode": "", "anchored_at": 0, "needs_full": 0, "paused": 0,
        "status": "idle", "channel_eff": "", "app_risk_until": 0, "fail_streak": 0,
        "next_poll_at": 0, "last_poll_at": 0, "last_event_time": 0,
        "last_ok_at": 0, "last_error": "", "stats_json": "{}",
        "housekeep_at": 0, "updated_at": 0,
    }


def life_get_state(conn: sqlite3.Connection) -> dict[str, Any]:
    try:
        row = conn.execute("SELECT * FROM life_state WHERE id = 1").fetchone()
    except sqlite3.OperationalError:
        return _default_life_state()
    if row is None:
        return _default_life_state()
    d = _default_life_state()
    for k in d:
        if k in row.keys() and row[k] is not None:
            d[k] = row[k]
    return d


def life_set_state(conn: sqlite3.Connection, **kv: Any) -> None:
    clean = {k: v for k, v in kv.items() if k in _LIFE_STATE_FIELDS}
    if not clean:
        return
    clean.setdefault("updated_at", int(time.time()))
    sets = ", ".join(f"{k} = ?" for k in clean)
    vals = list(clean.values())
    with transaction(conn):
        conn.execute("INSERT OR IGNORE INTO life_state(id) VALUES (1)")
        conn.execute(f"UPDATE life_state SET {sets} WHERE id = 1", vals)


def life_journal_insert(
    conn: sqlite3.Connection,
    events: Sequence[Any],
    *,
    poll_id: int,
    poll_time: int,
    channel_eff: str = "",
    state_override: str = "new",
    last_event_time: int = 0,
) -> int:
    """单事务写入本轮拉取的事件并推进 poll_id / poll_time；返回实际新插入条数。"""
    now = int(time.time())
    inserted = 0
    with transaction(conn):
        conn.execute("INSERT OR IGNORE INTO life_state(id) VALUES (1)")
        if events:
            rows = [
                (
                    int(e.id), int(e.type), str(e.file_id), str(e.parent_id),
                    str(e.name), str(e.sha1), int(e.size), str(e.pickcode),
                    int(e.update_time), state_override, "", "", now,
                )
                for e in events
            ]
            before = conn.total_changes
            conn.executemany(
                "INSERT OR IGNORE INTO life_events("
                "id, type, file_id, parent_id, name, sha1, size, pickcode, update_time, "
                "state, action, mapping_ids, polled_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
            inserted = conn.total_changes - before
        cur_st = conn.execute("SELECT poll_id, poll_time, last_event_time FROM life_state WHERE id = 1").fetchone()
        new_pid = max(int(cur_st["poll_id"] or 0), int(poll_id or 0))
        new_pt = max(int(cur_st["poll_time"] or 0), int(poll_time or 0))
        new_let = max(int(cur_st["last_event_time"] or 0), int(last_event_time or 0))
        conn.execute(
            "UPDATE life_state SET poll_id = ?, poll_time = ?, last_event_time = ?, "
            "channel_eff = COALESCE(NULLIF(?, ''), channel_eff), last_poll_at = ?, updated_at = ? WHERE id = 1",
            (new_pid, new_pt, new_let, channel_eff, now, now),
        )
    return inserted


def life_load_new(conn: sqlite3.Connection, *, limit: int = 50000) -> list[dict[str, Any]]:
    try:
        rows = conn.execute(
            "SELECT * FROM life_events WHERE state = 'new' ORDER BY id ASC LIMIT ?",
            (int(limit),),
        ).fetchall()
        return [dict(r) for r in rows]
    except sqlite3.OperationalError:
        return []


def life_load_replay(conn: sqlite3.Connection, lo_exclusive: int, hi_inclusive: int) -> list[dict[str, Any]]:
    if hi_inclusive <= lo_exclusive:
        return []
    try:
        rows = conn.execute(
            "SELECT * FROM life_events WHERE id > ? AND id <= ? AND state IN ('applied', 'new') ORDER BY id ASC",
            (int(lo_exclusive), int(hi_inclusive)),
        ).fetchall()
        return [dict(r) for r in rows]
    except sqlite3.OperationalError:
        return []


def life_load_recent(
    conn: sqlite3.Connection,
    *,
    limit: int = 50,
    include_outside: bool = False,
) -> list[dict[str, Any]]:
    """供面板“最近事件”展示：默认仅返回命中受控 Emby 目录的有效事件，彻底剔除非监控目录噪音。"""
    try:
        if include_outside:
            rows = conn.execute(
                "SELECT id, type, file_id, parent_id, name, sha1, size, update_time, state, action, mapping_ids, applied_at "
                "FROM life_events ORDER BY id DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT id, type, file_id, parent_id, name, sha1, size, update_time, state, action, mapping_ids, applied_at "
                "FROM life_events WHERE state = 'applied' ORDER BY id DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        return [dict(r) for r in rows]
    except sqlite3.OperationalError:
        return []


def life_commit_applied(
    conn: sqlite3.Connection,
    *,
    event_marks: Sequence[tuple[int, str, str, str]],
    applied_id: int,
    mapping_cursors: Mapping[str, int],
    mapping_flags: Optional[Mapping[str, str]] = None,
    drop_pull_cids: Sequence[str] = (),
    purge_outside_ids: Sequence[int] = (),
) -> None:
    """
    L4 原子提交：更新事件状态 + 推进各受控 mapping 的 tree_life_id 与全局 applied_id + 清除已合并补拉；
    对于完全不在监控目录内的 outside 事件直接删除不留脏记录，保持表极度清爽。
    """
    now = int(time.time())
    with transaction(conn):
        if event_marks:
            conn.executemany(
                "UPDATE life_events SET state = ?, action = ?, mapping_ids = ?, applied_at = ? WHERE id = ?",
                [(st, act, mids, now, int(eid)) for eid, st, act, mids in event_marks],
            )
        if purge_outside_ids:
            ids_l = [int(x) for x in purge_outside_ids]
            for i in range(0, len(ids_l), 500):
                part = ids_l[i : i + 500]
                ph = ",".join("?" for _ in part)
                conn.execute(f"DELETE FROM life_events WHERE id IN ({ph})", part)
        for mname, cur_id in mapping_cursors.items():
            conn.execute(
                "UPDATE mappings SET tree_life_id = MAX(tree_life_id, ?), updated_at = ? WHERE name = ?",
                (int(cur_id), utc_now_iso(), str(mname)),
            )
        if mapping_flags:
            for mname, flag in mapping_flags.items():
                conn.execute(
                    "UPDATE mappings SET life_flag = ?, updated_at = ? WHERE name = ?",
                    (str(flag or ""), utc_now_iso(), str(mname)),
                )
        if drop_pull_cids:
            cids_l = [str(c) for c in drop_pull_cids]
            ph = ",".join("?" for _ in cids_l)
            conn.execute(f"DELETE FROM life_pending_pull WHERE state = 'ready' AND cid IN ({ph})", cids_l)
        conn.execute(
            "UPDATE life_state SET applied_id = MAX(applied_id, ?), last_ok_at = ?, fail_streak = 0, "
            "last_error = '', updated_at = ? WHERE id = 1",
            (int(applied_id), now, now),
        )


def mapping_set_life_cursor(
    conn: sqlite3.Connection,
    mapping_name: str,
    tree_life_id: int,
    *,
    life_flag: Optional[str] = None,
) -> None:
    with transaction(conn):
        if life_flag is None:
            conn.execute(
                "UPDATE mappings SET tree_life_id = ?, updated_at = ? WHERE name = ?",
                (int(tree_life_id), utc_now_iso(), str(mapping_name)),
            )
        else:
            conn.execute(
                "UPDATE mappings SET tree_life_id = ?, life_flag = ?, updated_at = ? WHERE name = ?",
                (int(tree_life_id), str(life_flag), utc_now_iso(), str(mapping_name)),
            )


def mapping_set_life_flag(conn: sqlite3.Connection, mapping_name: str, life_flag: str) -> None:
    """仅更新 mapping 的 life_flag 标记，绝不篡改 tree_life_id 游标。"""
    with transaction(conn):
        conn.execute(
            "UPDATE mappings SET life_flag = ?, updated_at = ? WHERE name = ?",
            (str(life_flag or ""), utc_now_iso(), str(mapping_name)),
        )


def mapping_set_held(conn: sqlite3.Connection, mapping_name: str, reason: str) -> None:
    """冻结单个映射并记录原因（供状态输出与面板展示），绝不篡改游标。"""
    with transaction(conn):
        conn.execute("UPDATE mappings SET life_flag = 'held', updated_at = ? WHERE name = ?", (utc_now_iso(), mapping_name))
        stats = json.loads(conn.execute("SELECT stats_json FROM life_state WHERE id = 1").fetchone()[0] or "{}")
        stats.setdefault("held", {})[mapping_name] = reason
        conn.execute("UPDATE life_state SET stats_json = ? WHERE id = 1", (json.dumps(stats, ensure_ascii=False),))


def life_cleanup(conn: sqlite3.Connection, *, keep_days: int = 14, max_rows: int = 200000) -> dict[str, int]:
    """每日清理过期事件日志、过老 dead 补拉与过期目录探测缓存；永不删越过活跃 mapping 的重放下界。"""
    now = int(time.time())
    cutoff_ev = now - max(1, int(keep_days)) * 86400
    cutoff_dead = now - 30 * 86400
    cutoff_probe = now - 86400
    ev_deleted = 0
    truncated_gap = 0
    with transaction(conn):
        row = conn.execute("SELECT MIN(tree_life_id) FROM mappings WHERE tree_life_id > 0").fetchone()
        min_cur = int(row[0] or 0) if row and row[0] is not None else 0
        if min_cur > 0:
            cur = conn.execute(
                "DELETE FROM life_events WHERE state != 'new' AND id <= ? AND polled_at < ?",
                (min_cur, cutoff_ev),
            )
            ev_deleted += cur.rowcount
        else:
            cur = conn.execute(
                "DELETE FROM life_events WHERE state != 'new' AND polled_at < ?",
                (cutoff_ev,),
            )
            ev_deleted += cur.rowcount

        total_ev = int(conn.execute("SELECT COUNT(*) FROM life_events").fetchone()[0])
        if total_ev > max_rows:
            excess = total_ev - max_rows
            cut_row = conn.execute(
                "SELECT id FROM life_events WHERE state != 'new' ORDER BY id ASC LIMIT 1 OFFSET ?",
                (excess - 1,),
            ).fetchone()
            if cut_row is not None:
                cut_id = int(cut_row[0])
                cur2 = conn.execute("DELETE FROM life_events WHERE state != 'new' AND id <= ?", (cut_id,))
                ev_deleted += cur2.rowcount
                if min_cur > 0 and cut_id >= min_cur:
                    truncated_gap = 1
                    conn.execute("UPDATE life_state SET needs_full = 1, updated_at = ? WHERE id = 1", (now,))

        dead_del = conn.execute(
            "DELETE FROM life_pending_pull WHERE state = 'dead' AND since < ?",
            (cutoff_dead,),
        ).rowcount
        probe_del = conn.execute(
            "DELETE FROM life_dir_probe WHERE checked_at < ?",
            (cutoff_probe,),
        ).rowcount
        conn.execute("UPDATE life_state SET housekeep_at = ?, updated_at = ? WHERE id = 1", (now, now))
    return {"events_deleted": ev_deleted, "dead_deleted": dead_del, "probes_deleted": probe_del, "gap": truncated_gap}


# ---- life_pending_pull DAO

def pull_enqueue(
    conn: sqlite3.Connection,
    cid: str,
    *,
    kind: str = "subtree",
    reason: str = "",
    event_id: int = 0,
    delay_sec: int = 0,
    mapping_name: str = "",
    ancestors_json: str = "",
) -> None:
    now = int(time.time())
    k = "relist" if kind == "relist" else "subtree"
    mname = str(mapping_name or "")
    anc_s = str(ancestors_json or "")
    with transaction(conn):
        cur = conn.execute("SELECT kind, state FROM life_pending_pull WHERE cid = ?", (str(cid),)).fetchone()
        if cur is None:
            conn.execute(
                "INSERT INTO life_pending_pull"
                "(cid, kind, reason, event_id, since, state, attempts, next_try_at, mapping_name, ancestors_json) "
                "VALUES (?, ?, ?, ?, ?, 'queued', 0, ?, ?, ?)",
                (str(cid), k, str(reason), int(event_id), now, now + max(0, int(delay_sec)), mname, anc_s),
            )
        else:
            eff_k = "subtree" if (cur["kind"] == "subtree" or k == "subtree") else "relist"
            conn.execute(
                "UPDATE life_pending_pull SET kind = ?, reason = ?, event_id = MAX(event_id, ?), "
                "state = 'queued', next_try_at = MIN(next_try_at, ?), payload = NULL, "
                "mapping_name = CASE WHEN ? != '' THEN ? ELSE COALESCE(mapping_name, '') END, "
                "ancestors_json = CASE WHEN ? != '' THEN ? ELSE COALESCE(ancestors_json, '') END "
                "WHERE cid = ?",
                (eff_k, str(reason), int(event_id), now + max(0, int(delay_sec)), mname, mname, anc_s, anc_s, str(cid)),
            )


def pull_due(conn: sqlite3.Connection, *, now_ts: Optional[int] = None, limit: int = 50) -> list[dict[str, Any]]:
    now = int(time.time()) if now_ts is None else int(now_ts)
    try:
        rows = conn.execute(
            "SELECT cid, kind, reason, event_id, since, attempts, mapping_name, ancestors_json "
            "FROM life_pending_pull WHERE state = 'queued' AND next_try_at <= ? ORDER BY since ASC, cid ASC LIMIT ?",
            (now, int(limit)),
        ).fetchall()
        return [dict(r) for r in rows]
    except sqlite3.OperationalError:
        try:
            rows = conn.execute(
                "SELECT cid, kind, reason, event_id, since, attempts FROM life_pending_pull "
                "WHERE state = 'queued' AND next_try_at <= ? ORDER BY since ASC, cid ASC LIMIT ?",
                (now, int(limit)),
            ).fetchall()
            return [dict(r) for r in rows]
        except sqlite3.OperationalError:
            return []


def pull_ready(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    try:
        rows = conn.execute(
            "SELECT cid, kind, reason, event_id, pulled_at, payload, mapping_name, ancestors_json "
            "FROM life_pending_pull WHERE state = 'ready' ORDER BY since ASC, cid ASC"
        ).fetchall()
        return [dict(r) for r in rows]
    except sqlite3.OperationalError:
        try:
            rows = conn.execute(
                "SELECT cid, kind, reason, event_id, pulled_at, payload FROM life_pending_pull "
                "WHERE state = 'ready' ORDER BY since ASC, cid ASC"
            ).fetchall()
            return [dict(r) for r in rows]
        except sqlite3.OperationalError:
            return []


def pull_store_payload(conn: sqlite3.Connection, cid: str, payload: bytes, *, pulled_at: int) -> None:
    with transaction(conn):
        conn.execute(
            "UPDATE life_pending_pull SET state = 'ready', pulled_at = ?, payload = ?, last_error = '' WHERE cid = ?",
            (int(pulled_at), sqlite3.Binary(payload), str(cid)),
        )


def pull_mark_fail(conn: sqlite3.Connection, cid: str, error: str, *, max_attempts: int = 8) -> str:
    now = int(time.time())
    with transaction(conn):
        row = conn.execute("SELECT attempts FROM life_pending_pull WHERE cid = ?", (str(cid),)).fetchone()
        att = (int(row["attempts"] or 0) if row is not None else 0) + 1
        if att >= max_attempts:
            new_state = "dead"
            conn.execute("UPDATE life_state SET needs_full = 1 WHERE id = 1")  # 不再重试，改由全量补齐
            nxt = now + 86400
        else:
            new_state = "queued"
            nxt = now + min(1800, 60 * (2 ** (att - 1)))
        conn.execute(
            "UPDATE life_pending_pull SET state = ?, attempts = ?, next_try_at = ?, last_error = ? WHERE cid = ?",
            (new_state, att, nxt, str(error)[:400], str(cid)),
        )
        return new_state


def pull_drop(conn: sqlite3.Connection, cids: Sequence[str]) -> int:
    cids_l = [str(c) for c in cids if c]
    if not cids_l:
        return 0
    with transaction(conn):
        ph = ",".join("?" for _ in cids_l)
        return conn.execute(f"DELETE FROM life_pending_pull WHERE cid IN ({ph})", cids_l).rowcount


def pull_drop_held(conn: sqlite3.Connection, *, requeue_ready: bool = False) -> None:
    """删除冻结映射名下的补拉（解冻以全新目录树为准）；requeue_ready：其余已拉载荷早于新树，退回重拉并标记需要全量。"""
    with transaction(conn):
        conn.execute(
            "DELETE FROM life_pending_pull WHERE 'held' = COALESCE("
            "(SELECT life_flag FROM mappings WHERE cloud_cid = life_pending_pull.cid), "
            "(SELECT m.life_flag FROM master_dirs d JOIN mappings m ON m.id = d.mapping_id WHERE d.cid = life_pending_pull.cid), "
            "(SELECT life_flag FROM mappings WHERE name = life_pending_pull.mapping_name))"
        )
        if requeue_ready and conn.execute(
            "UPDATE life_pending_pull SET state = 'queued', payload = NULL, attempts = 0 WHERE state = 'ready'"
        ).rowcount:
            conn.execute("UPDATE life_state SET needs_full = 1 WHERE id = 1")


def pull_counts(conn: sqlite3.Connection) -> dict[str, int]:
    out = {"queued": 0, "ready": 0, "dead": 0}
    try:
        for r in conn.execute("SELECT state, COUNT(*) AS cnt FROM life_pending_pull GROUP BY state").fetchall():
            st = str(r["state"])
            if st in out:
                out[st] = int(r["cnt"])
    except sqlite3.OperationalError:
        pass
    return out


# ---- life_dir_probe 负/正缓存 DAO

def dir_probe_get(conn: sqlite3.Connection, cid: str, *, ttl_seconds: int = 86400) -> Optional[dict[str, Any]]:
    now = int(time.time())
    try:
        row = conn.execute("SELECT cid, verdict, mapping_id, checked_at FROM life_dir_probe WHERE cid = ?", (str(cid),)).fetchone()
        if row is None:
            return None
        if now - int(row["checked_at"] or 0) > ttl_seconds:
            return None
        return dict(row)
    except sqlite3.OperationalError:
        return None


def dir_probe_set(conn: sqlite3.Connection, cid: str, verdict: str, mapping_id: Optional[int] = None) -> None:
    now = int(time.time())
    with transaction(conn):
        conn.execute(
            "INSERT OR REPLACE INTO life_dir_probe(cid, verdict, mapping_id, checked_at) VALUES (?, ?, ?, ?)",
            (str(cid), str(verdict), mapping_id, now),
        )


# ---- emby_pending 去抖队列 DAO

def emby_enqueue(
    conn: sqlite3.Connection,
    items: Sequence[tuple[str, Optional[int], str, bool, str]],
) -> int:
    """
    批量入队 Emby 局部刷新项：每项为 (emby_path, mapping_id, kind, is_file, local_path)。
    同路径再次变更时保留最早 first_at、刷新 last_at，Deleted+Created 合并为 Modified。
    """
    if not items:
        return 0
    now = int(time.time())
    with transaction(conn):
        for ep, mid, kind, is_file, lpath in items:
            ep_s = str(ep or "").strip()
            if not ep_s:
                continue
            k = kind if kind in ("Created", "Deleted", "Modified") else "Modified"
            cur = conn.execute("SELECT kind FROM emby_pending WHERE path = ?", (ep_s,)).fetchone()
            if cur is None:
                conn.execute(
                    "INSERT INTO emby_pending(path, mapping_id, kind, is_file, local_path, first_at, last_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (ep_s, mid, k, 1 if is_file else 0, str(lpath or ""), now, now),
                )
            else:
                prev_k = str(cur["kind"])
                eff_k = "Modified" if ({prev_k, k} == {"Created", "Deleted"}) else k
                conn.execute(
                    "UPDATE emby_pending SET kind = ?, is_file = ?, local_path = ?, last_at = ? WHERE path = ?",
                    (eff_k, 1 if is_file else 0, str(lpath or ""), now, ep_s),
                )
    return len(items)


def emby_list_pending(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    try:
        rows = conn.execute(
            "SELECT path, mapping_id, kind, is_file, local_path, first_at, last_at "
            "FROM emby_pending ORDER BY first_at ASC, path ASC"
        ).fetchall()
        return [dict(r) for r in rows]
    except sqlite3.OperationalError:
        return []


def emby_delete_paths(conn: sqlite3.Connection, paths: Sequence[str]) -> int:
    ps = [str(p) for p in paths if p]
    if not ps:
        return 0
    with transaction(conn):
        deleted = 0
        for i in range(0, len(ps), 300):
            part = ps[i : i + 300]
            ph = ",".join("?" for _ in part)
            deleted += conn.execute(f"DELETE FROM emby_pending WHERE path IN ({ph})", part).rowcount
        return deleted


def emby_count_pending(conn: sqlite3.Connection) -> int:
    try:
        return int(conn.execute("SELECT COUNT(*) FROM emby_pending").fetchone()[0])
    except sqlite3.OperationalError:
        return 0


def lookup_master_owners(
    conn: sqlite3.Connection,
    *,
    fids: Sequence[str] = (),
    cids: Sequence[str] = (),
) -> tuple[dict[str, str], dict[str, str]]:
    """通过索引表快速反查一批 fid/cid 所属的 mapping 名称（仅扫描主键索引，零全表扫描）。"""
    id_to_name = {int(r["id"]): str(r["name"]) for r in conn.execute("SELECT id, name FROM mappings").fetchall()}
    c_req = {str(c) for c in cids if c}
    cid_owner: dict[str, str] = {}
    if c_req:
        for r in conn.execute("SELECT id, cloud_cid FROM mappings").fetchall():
            ccid = str(r["cloud_cid"])
            if ccid in c_req:
                cid_owner[ccid] = id_to_name[int(r["id"])]

    c_list = sorted(c_req - set(cid_owner.keys()))
    for i in range(0, len(c_list), 400):
        part = c_list[i : i + 400]
        ph = ",".join("?" for _ in part)
        for r in conn.execute(f"SELECT cid, mapping_id FROM master_dirs WHERE cid IN ({ph})", part).fetchall():
            nm = id_to_name.get(int(r["mapping_id"]))
            if nm:
                cid_owner[str(r["cid"])] = nm

    fid_owner: dict[str, str] = {}
    f_list = sorted({str(f) for f in fids if f})
    for i in range(0, len(f_list), 400):
        part = f_list[i : i + 400]
        ph = ",".join("?" for _ in part)
        for r in conn.execute(f"SELECT fid, mapping_id FROM master_files WHERE fid IN ({ph})", part).fetchall():
            nm = id_to_name.get(int(r["mapping_id"]))
            if nm:
                fid_owner[str(r["fid"])] = nm
    return fid_owner, cid_owner


# ---- fs_ops 云盘面板写操作持久台账 DAO

def fs_ops_add(
    conn: sqlite3.Connection,
    *,
    op: str,
    uid: str,
    payload: Mapping[str, Any],
    cloud_state: str = "done",
    cloud_detail: Any = "",
    local_state: str = "queued",
) -> int:
    now = int(time.time())
    detail_s = cloud_detail if isinstance(cloud_detail, str) else json.dumps(cloud_detail, ensure_ascii=False)
    with transaction(conn):
        cur = conn.execute(
            "INSERT INTO fs_ops(created_at, op, uid, payload, cloud_state, cloud_detail, local_state) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                now,
                str(op),
                str(uid or ""),
                json.dumps(payload, ensure_ascii=False),
                "partial" if cloud_state == "partial" else "done",
                detail_s,
                str(local_state),
            ),
        )
        return int(cur.lastrowid)


def fs_ops_get(conn: sqlite3.Connection, op_id: int) -> Optional[dict[str, Any]]:
    try:
        row = conn.execute("SELECT * FROM fs_ops WHERE id = ?", (int(op_id),)).fetchone()
    except sqlite3.OperationalError:
        return None
    if row is None:
        return None
    d = dict(row)
    for k in ("payload", "cloud_detail", "local_detail"):
        v = d.get(k)
        if isinstance(v, str) and v.startswith(("{", "[")):
            try:
                d[k] = json.loads(v)
            except Exception:
                pass
    return d


def fs_ops_list_pending(conn: sqlite3.Connection, *, limit: int = 50) -> list[dict[str, Any]]:
    """加载所有 queued / applying（含进程崩溃中断）的面板写操作，按 id 升序执行。"""
    try:
        rows = conn.execute(
            "SELECT * FROM fs_ops WHERE local_state IN ('queued', 'applying') ORDER BY id ASC LIMIT ?",
            (int(limit),),
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    out: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        try:
            d["payload"] = json.loads(d["payload"]) if isinstance(d["payload"], str) else d["payload"]
        except Exception:
            d["payload"] = {}
        out.append(d)
    return out


def fs_ops_has_pending(conn: sqlite3.Connection, *, raise_on_error: bool = False) -> bool:
    try:
        row = conn.execute(
            "SELECT 1 FROM fs_ops WHERE local_state IN ('queued', 'applying') LIMIT 1"
        ).fetchone()
        return row is not None
    except sqlite3.OperationalError:
        if raise_on_error:
            raise
        return False


def fs_ops_mark_applying(conn: sqlite3.Connection, op_id: int) -> None:
    with transaction(conn):
        conn.execute(
            "UPDATE fs_ops SET local_state = 'applying', attempts = attempts + 1 WHERE id = ?",
            (int(op_id),),
        )


def fs_ops_finish(
    conn: sqlite3.Connection,
    op_id: int,
    *,
    local_state: str,
    local_detail: Any = "",
    mappings: Sequence[str] = (),
) -> None:
    now = int(time.time())
    detail_s = local_detail if isinstance(local_detail, str) else json.dumps(local_detail, ensure_ascii=False)
    m_str = ",".join(str(x) for x in mappings if x)
    with transaction(conn):
        conn.execute(
            "UPDATE fs_ops SET local_state = ?, local_detail = ?, mappings = ?, applied_at = ? WHERE id = ?",
            (str(local_state), detail_s, m_str, now, int(op_id)),
        )


def fs_ops_cleanup(conn: sqlite3.Connection, *, keep_days: int = 30) -> int:
    cutoff = int(time.time()) - max(1, int(keep_days)) * 86400
    try:
        with transaction(conn):
            return conn.execute(
                "DELETE FROM fs_ops WHERE local_state NOT IN ('queued', 'applying') AND COALESCE(applied_at, created_at) < ?",
                (cutoff,),
            ).rowcount
    except sqlite3.OperationalError:
        return 0


__all__ = [
    "SCHEMA_VERSION",
    "MIGRATIONS",
    "utc_now_iso",
    "MappingRow",
    "DirRow",
    "FileRow",
    "transaction",
    "ensure_schema",
    "connect",
    "load_mapping_row",
    "ensure_mapping_row",
    "mark_mapping_synced",
    "load_mapping_dirs",
    "load_mapping_files",
    "create_sync_run",
    "finish_sync_run",
    "apply_dir_changes",
    "apply_file_changes",
    "touch_last_seen_files",
    "lookup_master_for_gateway",
    "get_status_summary",
    "life_get_state",
    "life_set_state",
    "life_journal_insert",
    "life_load_new",
    "life_load_replay",
    "life_load_recent",
    "life_commit_applied",
    "mapping_set_life_cursor",
    "mapping_set_life_flag",
    "mapping_set_held",
    "life_cleanup",
    "pull_enqueue",
    "pull_due",
    "pull_ready",
    "pull_store_payload",
    "pull_mark_fail",
    "pull_drop",
    "pull_drop_held",
    "pull_counts",
    "dir_probe_get",
    "dir_probe_set",
    "emby_enqueue",
    "emby_list_pending",
    "emby_delete_paths",
    "emby_count_pending",
    "lookup_master_owners",
    "fs_ops_add",
    "fs_ops_get",
    "fs_ops_list_pending",
    "fs_ops_has_pending",
    "fs_ops_mark_applying",
    "fs_ops_finish",
    "fs_ops_cleanup",
]
