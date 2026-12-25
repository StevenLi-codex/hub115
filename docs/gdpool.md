# GD 号池：滚动 24h 账本、直传调度与 London Worker Agent

本模块为 hub115 新增的「GD 号池」能力：把多个 Google Drive 账号的滚动 24h 上传容量集中记账，按剩余容量自动挑选账号，由 London Worker 用 `rclone` **直接 `copyto` 到目标共享盘**（不再先落中转盘，也不需要多主机租约协调器）。所有能力均为增量实现：既有 hub115 行为、life/tidy/emby_delete 等开关默认值不变，调度器只处理用户手动创建的 GD 号池任务。

## 1. 数据表（SQLite schema v11）

迁移在 `hub115/core/db.py` 的 `_MIGRATION_V11`，全部为 `CREATE TABLE IF NOT EXISTS` 增量建表：

| 表 | 用途 |
|---|---|
| `gd_usage_events` | 滚动 24h 用量事件：`drive_id / ts / bytes / job_id / file_id / note`；Worker 进度增量与手动校准都记这里 |
| `gd_jobs` | 直传任务：源（GD 账号目录或 London 本地路径）、目标（共享盘 ID + 文件夹）、状态/暂停/取消 |
| `gd_job_files` | 文件清单：`rel_path / size / state / assigned_drive_id / bytes_done / attempts / next_try_at / wait_reason`；`bytes_done` 同时是文件级高水位 |
| `gd_pool_accounts` | 账号池配置：每账号每日上限覆盖（0=用默认）、冷却截止时间、最近错误、上次分配时间 |
| `gd_pool_meta` | 全局配置键值：`daily_cap_bytes`（默认 750 GiB）、`agent_token_secret_id`（Vault 密文 ID） |
| `gd_workers` / `gd_worker_accounts` | London Worker 心跳与每账号当前文件、已传字节、速度、完成/总数、错误 |

核心口径：

- **滚动 24h**：窗口为 `(now-86400, now]`，默认每账号上限 `750 GiB = 805306368000 B`（面板/接口可改 `daily_cap_bytes`）。
- **不重复记账**：账本只记录 Worker 上报的**已确认进度增量**；每个文件维护 `bytes_done` 高水位，`delta = 新高水位 - 旧高水位`，重复/回退/重试上报都不会重复计入。
- **容量与冷却**：`available = cap - used - reserved`，`reserved` 为已分配/上传中文件的剩余字节；单文件超过可用容量时保持 `pending` 并写明 `wait_reason`（`cooling/capacity/exceeds_cap/retry`），冷却到期自动恢复。
- **配额错误**：Worker 识别 `userRateLimitExceeded / quota` 后上报 `error_kind=quota`，服务端按账本事件过期时间估算恢复点并标记账号冷却，同时把该账号未完成文件退回 pending 由其他账号接手；全部冷却时任务进入 `waiting-cooling`，到点自动继续。
- **瞬时错误**：指数退避重试（1m/2m/4m...，最多 5 次），超过次数标记文件 `error`。

## 2. 面板与接口

面板新增「GD 号池」侧栏页（`hub115/web/static/gdpool.js`），包含：

- 账号池：名称/邮箱、滚动 24h 用量条（used / cap）、可用/剩余容量、冷却状态与恢复倒计时、当前文件/进度/速度；
- 任务列表：源→目标、文件完成/总数、字节/总字节、总进度条、速度与 ETA、状态（运行中/等待冷却/等待容量/暂停/取消/完成/有失败）、暂停/恢复/取消按钮、待处理文件采样；
- 新建任务表单：London 本地路径或 GD 账号目录、目标共享盘 ID/文件夹、每行一个相对路径（可 `path<TAB>size`）；GD 源可通过既有 GDrive 服务自动递归列出文件；
- Worker 接入 / 校准页：Worker 在线状态、一次性显示并重置 Agent Token、修改默认每日上限、手动录入/校准历史用量；
- 页面可见时每 5 秒自动刷新一次（`GET /api/gdpool/status` 单接口返回全部数据）。

面板接口沿用现有登录 Cookie + `X-Hub115: 1` 约定：

| 方法与路径 | 说明 |
|---|---|
| `GET /api/gdpool/status` | 账号池、任务、Worker、默认上限一次返回 |
| `POST /api/gdpool/jobs` | 创建任务，body：`{name?, source:{kind:"gd"\|"local", ...}, target:{shared_drive_id, folder_id?, folder_path?}, files:[{path,size}]}`（也接受 `paths` 文本/数组） |
| `POST /api/gdpool/jobs/{id}/pause` / `resume` / `cancel` | 任务控制 |
| `POST /api/gdpool/seed` | 手动录入历史用量：`{drive_id, gib?/bytes, hours_ago?, note?}`（负数字节可做校准） |
| `POST /api/gdpool/config` | 修改默认每日上限：`{daily_cap_gib}` 或 `{daily_cap_bytes}` |
| `POST /api/gdpool/agent-token` | 生成/重置 Agent Token；明文只在本次响应返回一次 |
| `POST /api/gdpool/list-source` | 用既有 GDrive 服务递归列源目录文件与大小（建任务用） |

Agent 接口（`/api/gdpool/agent/*`）使用独立 `Authorization: Bearer <token>`，不经过面板会话与 `X-Hub115`；Token 明文不落库、不写日志，服务端只保存 `Vault.seal_server` 密封后的密文（AAD=`gdpool:agent_token`），校验时解封并常量时间比较。

- `POST /api/gdpool/agent/heartbeat`：`{worker_id, hostname, version, accounts:[{drive_id, state, current_file_id, current_path, bytes_done, size, speed, files_done, files_total, error}]}`，返回 `stop_files`（需要立即停止的文件）；
- `POST /api/gdpool/agent/claim`：`{worker_id, drive_id}` → `{item: null | {file_id, job_id, rel_path, size, source, target, target_drive_id, ...}}`；重启后仍会重新领取未完成文件；
- `POST /api/gdpool/agent/progress`：`{worker_id, drive_id, file_id, bytes_done}` → 更新高水位并返回 `{accepted, bytes_done, delta, stop}`；
- `POST /api/gdpool/agent/file`：`{worker_id, drive_id, file_id, status:"done"|"error", bytes_done?, error?, error_kind?}`，`error_kind` 支持 `quota/transient/fatal`（缺省由错误文本识别）。

## 3. London Worker Agent

脚本：`tools/gd_pool_agent.py`（纯 Python 标准库，`python3 tools/gd_pool_agent.py --help` 查看参数）。示例配置：`tools/gd_pool_agent.example.json`（仅有 example.com 占位，不含任何真实凭据）。

### 3.1 配置

```json
{
  "hub115_url": "http://127.0.0.1:18115",
  "token_file": "/home/hermes/.config/hub115-gdpool/agent.token",
  "worker_id": "london",
  "proxy_url": "socks5h://127.0.0.1:10808",
  "rclone_bin": "rclone",
  "transfers": 4,
  "stats_interval_seconds": 5,
  "heartbeat_interval_seconds": 10,
  "poll_interval_seconds": 3,
  "accounts": [
    {
      "drive_id": 1,
      "name": "asuka",
      "email": "asuka@example.com",
      "rclone_config": "/opt/emby-oracle/RcloneJ1900/rclone.conf",
      "remote": "gdrive01",
      "team_drive": "0AExampleTeamDriveId"
    }
  ]
}
```

- `accounts[].drive_id` 对应 hub115 面板里 `cloud_drives.id`（即 `/api/clouds` 里账号 ID）；`name/email` 仅作人读标识。
- 凭据只存在 London 本机 `rclone_config` 中；每次复制时 Agent 在临时目录生成 0600 合并配置（源/目标分别取对应账号的 rclone remote 段，写入目标共享盘 ID 与文件夹 ID），进程结束立即删除，hub115 永远拿不到/下发 OAuth Token。
- `proxy_url`（可选，Bero SOCKS 代理）只注入 rclone 子进程环境变量 `HTTP_PROXY/HTTPS_PROXY/ALL_PROXY`（大小写均设），不污染 Agent 访问 hub115 本地隧道的请求。
- Agent Token 写入 0600 的 `token_file`（或通过环境变量 `HUB115_GD_AGENT_TOKEN` 注入）；日志与 stdout/stderr 均不输出 Token。
- 想先做静态校验可运行 `python3 tools/gd_pool_agent.py --config <path> --check`（只打印 worker/URL/账号数/代理开关，不打印 Token）。

### 3.2 Agent 行为

- 每个账号一个独立线程/切片，串行领取该账号的一个文件并启动独立 `rclone copyto` 子进程；`--transfers` 可配。
- 目标路径直接写共享盘文件夹（`copyto`，目录自动创建，不经过中转盘）；`--drive-server-side-across-configs` 用于 GD 源到 GD 共享盘的跨账号服务端复制。
- 每约 10 秒发送心跳；解析 `rclone --use-json-log --stats-one-line` 统计行更新当前文件、已传字节、速度并周期上报进度；
- 文件结束 `rc=0` 报 `done`（按文件大小记满高水位），失败按输出归类 `quota`（`userRateLimitExceeded / quota`）或 `transient/fatal` 上报；
- 网络断开/401 时指数退避重连；收到服务端 `stop_files`（暂停/取消/改派）立即终止当前 rclone；
- Agent 重启后重新 `claim` 服务端仍是 `assigned/uploading` 的文件，`rclone copyto` 对已存在且一致的文件会跳过，避免重复传输。

### 3.3 运行方式（systemd user 示例）

```ini
[Unit]
Description=hub115 GD pool London worker agent
After=network-online.target

[Service]
ExecStart=/usr/bin/python3 /home/hermes/hub115/tools/gd_pool_agent.py --config /home/hermes/.config/hub115-gdpool/agent.json
Restart=always
RestartSec=5
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=default.target
```

```bash
systemctl --user daemon-reload
systemctl --user enable --now hub115-gdpool-agent
journalctl --user -u hub115-gdpool-agent -f
```

### 3.4 London 访问 N100 面板 API（SSH 本地转发，不开新公网端口）

N100 面板只监听局域网 `192.168.31.88:8115`，不新增公网入口。London Worker 通过 SSH 本地转发把本机 `127.0.0.1:18115` 映射到 N100 的 `192.168.31.88:8115`：

- 若 London 已通过既有反向隧道（例如本机 `127.0.0.1:18323`）能 SSH 到 N100 的 `steven`：

```bash
ssh -N -L 127.0.0.1:18115:192.168.31.88:8115 -p 18323 steven@127.0.0.1
```

- 若 London 已有 N100 的直连 SSH 主机别名（例如 `steven-default`），也可直接：

```bash
ssh -N -L 127.0.0.1:18115:192.168.31.88:8115 steven-default
```

Agent 配置中的 `hub115_url` 写 `http://127.0.0.1:18115`。请复用现有 SSH 主机密钥/别名（加 `-o ExitOnForwardFailure=yes`，必要时用 systemd 托管隧道）；**不要**在 N100 路由器/防火墙或 Compose 上新增端口映射。该转发只绑定 London 的 `127.0.0.1`，不监听公网或局域网其它地址。

## 4. 后续部署步骤（需另行批准）

本分支只交付代码与测试，**没有**部署到 N100、没有重启 pilot、没有修改任何 compose/config，也没有触碰运行中的 LTX 传输或 `/root/ltx-*`、acct-browsers 文件。以后经批准部署时按以下顺序：

1. 在 N100 备份 `/home/steven/hub115-pilot/config/data/hub115.db`（含 WAL）与配置；确认 life/tidy/emby_delete 仍为关闭。
2. 经批准的发布方式更新 N100 hub115 代码到包含 `feat/gd-pool` 的版本（`feat/gd-pool` 本身不直接合并 main，按流程另行决定），升级时首次启动会自动执行 schema v10→v11 增量迁移；先跑 `python3 -m unittest discover -s tests -p 'test_gdpool.py'` 与全量测试。
3. 重启 hub115 pilot（单独批准窗口，不影响 LTX 任务）；打开面板「GD 号池 → Worker 接入 / 校准」，点击「生成 / 重置 Agent Token」，把显示的 Token 复制到 London 的 `token_file`（`chmod 600`），不留在聊天/命令历史。
4. 在 London 写 `agent.json`（`hub115_url=http://127.0.0.1:18115`，账号映射真实 rclone config/remote/team_drive，`proxy_url` 指向 Bero SOCKS），先 `--check`，再启动隧道与 Agent。
5. 若账号今天已被其他 rclone 任务跑满配额，在「手动录入 / 校准历史用量」按实际 GiB 和发生小时数录入一次，面板即可正确显示剩余与冷却恢复时间。
