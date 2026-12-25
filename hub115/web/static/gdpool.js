/* hub115 GD 号池：账号滚动 24h 用量 / 直传任务状态 / London Worker 接入（原生 JS，零依赖） */
(function () {
    "use strict";
    const H = window.Hub;
    if (!H) return;
    const { $, $$, esc, ic, api, toast, confirmDlg, copyText, fmtBytes, fmtNum, fmtShortTs, fmtYmdHm } = H;

    const STATE_META = {
        queued: ["排队中", "b-gray"],
        running: ["运行中", "b-blue"],
        "waiting-cooling": ["等待冷却", "b-amber"],
        "waiting-capacity": ["等待容量", "b-amber"],
        paused: ["已暂停", "b-amber"],
        cancelled: ["已取消", "b-gray"],
        done: ["已完成", "b-green"],
        error: ["有失败", "b-red"],
    };
    const WAIT_ZH = {
        "": "排队中",
        cooling: "账号冷却中",
        capacity: "等待可用容量",
        exceeds_cap: "超过单账号单日上限",
        retry: "等待退避重试",
        disabled: "无可用账号",
    };
    const FILE_STATE_ZH = {
        pending: ["待分配", "b-gray"],
        assigned: ["已分配", "b-cyan"],
        uploading: ["上传中", "b-blue"],
        done: ["完成", "b-green"],
        error: ["失败", "b-red"],
        cancelled: ["已取消", "b-gray"],
        skipped: ["已跳过", "b-gray"],
    };

    const P = { data: null, inFlight: false, tab: "overview" };

    function fmtCountdown(targetTs) {
        const rem = Math.max(0, Math.floor(Number(targetTs || 0) - Date.now() / 1000));
        if (!rem) return "即将恢复";
        const h = Math.floor(rem / 3600);
        const m = Math.floor((rem % 3600) / 60);
        const s = rem % 60;
        const p = (n) => String(n).padStart(2, "0");
        return h > 0 ? `${p(h)}:${p(m)}:${p(s)}` : `${p(m)}:${p(s)}`;
    }

    function fmtEta(sec) {
        const n = Number(sec);
        if (!Number.isFinite(n) || n <= 0) return "-";
        const s = Math.round(n);
        if (s < 60) return s + "s";
        if (s < 3600) return Math.floor(s / 60) + "m" + (s % 60) + "s";
        return Math.floor(s / 3600) + "h" + Math.floor((s % 3600) / 60) + "m";
    }

    function bar(pct, color) {
        const v = Math.max(0, Math.min(100, Number(pct || 0)));
        const col = color || "linear-gradient(90deg,var(--primary),var(--success))";
        return `<div class="bar" title="${v.toFixed(1)}%"><i style="width:${v.toFixed(1)}%;background:${col}"></i></div>`;
    }

    function updateCountdowns() {
        $$("#page-gdpool [data-gpcd]").forEach((el) => {
            const ts = Number(el.dataset.gpcd || 0);
            if (ts > 0) el.textContent = (el.dataset.gplbl || "恢复") + " " + fmtCountdown(ts);
        });
    }

    function renderAccounts(d) {
        const box = $("#gpAccountsBox");
        if (!box) return;
        $("#gpCapHint").textContent = `默认每账号每日上限 ${fmtBytes(d.daily_cap_bytes)}（滚动 24h）`;
        const accounts = d.accounts || [];
        if (!accounts.length) {
            box.innerHTML = `<div class="hint" style="padding:12px">尚未添加 Google Drive 账号（在「云盘文件 → 添加云盘」中配置）</div>`;
            return;
        }
        const rows = accounts.map((a) => {
            const cooling = !!a.cooling;
            const stBadge = cooling
                ? `<span class="badge b-amber">冷却中</span> <span class="hint" data-gpcd="${Number(a.recovery_at || a.cooldown_until || 0)}" data-gplbl="恢复">恢复 ${fmtCountdown(a.recovery_at || a.cooldown_until)}</span>`
                : (a.enabled ? `<span class="badge b-green">可用</span>` : `<span class="badge b-gray">已禁用</span>`);
            const err = a.last_error ? `<div class="hint" title="${esc(a.last_error)}" style="max-width:320px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">最近错误：${esc(a.last_error)}</div>` : "";
            const cur = a.current;
            let curHtml = `<span class="hint">—</span>`;
            if (cur && (cur.file_id || cur.path)) {
                const cpct = Number(cur.percent || 0);
                curHtml = `<div style="min-width:190px">
                    <div class="hint" title="${esc(cur.path)}" style="max-width:320px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(cur.path || ("文件 #" + cur.file_id))}</div>
                    ${bar(cpct, "linear-gradient(90deg,var(--primary),#60a5fa)")}
                    <div class="hint">${fmtBytes(cur.bytes_done)}${cur.size ? " / " + fmtBytes(cur.size) : ""} · ${fmtBytes(cur.speed)}/s</div>
                </div>`;
            }
            return `<tr>
                <td><b>${esc(a.name || ("GD#" + a.drive_id))}</b>${a.email ? `<div class="hint">${esc(a.email)}</div>` : ""}${a.worker_files_total ? `<div class="hint">Worker 会话完成 ${fmtNum(a.worker_files_done)}/${fmtNum(a.worker_files_total)}</div>` : ""}${err}</td>
                <td style="min-width:170px">${bar(a.used_pct)}
                    <div class="hint">${fmtBytes(a.used_24h)} / ${fmtBytes(a.cap_bytes)} (${Number(a.used_pct || 0).toFixed(1)}%)${a.reserved_bytes ? " · 在途预占 " + fmtBytes(a.reserved_bytes) : ""}</div>
                </td>
                <td style="white-space:nowrap"><b>${fmtBytes(a.available_bytes)}</b><div class="hint">剩余 ${fmtBytes(a.remaining_bytes)}</div></td>
                <td>${stBadge}</td>
                <td>${curHtml}</td>
            </tr>`;
        }).join("");
        box.innerHTML = `<table class="tbl"><thead><tr>
            <th>账号</th><th>滚动 24h 用量</th><th>可用容量</th><th>状态</th><th>当前文件</th>
        </tr></thead><tbody>${rows}</tbody></table>`;
    }

    function renderJobSample(j) {
        const list = j.files_sample || [];
        if (!list.length) return "";
        const rows = list.map((f) => {
            const meta = FILE_STATE_ZH[f.state] || [f.state, "b-gray"];
            const extra = [];
            if (f.assigned_name) extra.push("账号 " + f.assigned_name);
            if (f.bytes_done) extra.push(fmtBytes(f.bytes_done) + (f.size ? " / " + fmtBytes(f.size) : ""));
            if (f.state === "pending" && f.wait_reason) extra.push(WAIT_ZH[f.wait_reason] || f.wait_reason);
            if (f.error) extra.push(f.error);
            if (f.attempts) extra.push("尝试 " + f.attempts);
            return `<div class="log-row"><span class="badge ${meta[1]}">${esc(meta[0])}</span>
                <div class="m"><b>${esc(f.path)}</b>${extra.length ? `<div class="hint">${esc(extra.join(" · "))}</div>` : ""}</div></div>`;
        }).join("");
        return `<details style="margin-top:8px"><summary class="hint">查看未完成文件（前 ${list.length} 条）</summary><div style="margin-top:6px">${rows}</div></details>`;
    }

    function renderJobs(d) {
        const box = $("#gpJobsBox");
        if (!box) return;
        const jobs = d.jobs || [];
        const active = jobs.filter((j) => ["running", "waiting-cooling", "waiting-capacity", "queued"].includes(j.state)).length;
        $("#gpJobsHint").textContent = jobs.length ? `共 ${jobs.length} 个 · 进行中 ${active} 个` : "";
        if (!jobs.length) {
            box.innerHTML = `<div class="hint" style="padding:12px">暂无直传任务，可在下方新建。</div>`;
            return;
        }
        box.innerHTML = jobs.map((j) => {
            const meta = STATE_META[j.state] || [j.state, "b-gray"];
            const reasons = Object.entries(j.wait_reasons || {}).filter(([k, v]) => v > 0)
                .map(([k, v]) => `${WAIT_ZH[k] || k} ${v}`).join(" · ");
            const waitLine = j.files_pending > 0
                ? `<div class="hint" style="margin-top:4px">等待文件 ${j.files_pending} 个${reasons ? "（" + esc(reasons) + "）" : ""}${j.next_ready_at ? ` · <span data-gpcd="${Number(j.next_ready_at)}" data-gplbl="预计恢复">预计恢复 ${fmtCountdown(j.next_ready_at)}</span>` : ""}</div>`
                : "";
            const acts = [];
            if (j.can_pause) acts.push(`<button class="btn btn-ghost btn-xs" type="button" data-gpact="pause" data-id="${j.id}">${ic("pause")}暂停</button>`);
            if (j.can_resume) acts.push(`<button class="btn btn-primary btn-xs" type="button" data-gpact="resume" data-id="${j.id}">${ic("play")}恢复</button>`);
            if (j.can_cancel) acts.push(`<button class="btn btn-soft-danger btn-xs" type="button" data-gpact="cancel" data-id="${j.id}">${ic("stop")}取消</button>`);
            const speedTxt = j.speed > 0 ? ` · ${fmtBytes(j.speed)}/s` : "";
            const etaTxt = j.eta_seconds ? ` · ETA ${fmtEta(j.eta_seconds)}` : "";
            return `<div style="border:1px solid rgba(127,127,127,.22);border-radius:10px;padding:10px 12px;margin-bottom:10px">
                <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
                    <b>${esc(j.name || ("任务 #" + j.id))}</b>
                    <span class="badge ${meta[1]}">${esc(meta[0])}</span>
                    <span class="hint">#${j.id} · 创建于 ${esc(fmtShortTs(j.created_at))}</span>
                    <div style="flex:1"></div>
                    ${acts.join(" ")}
                </div>
                <div class="hint" style="margin-top:6px">${esc(j.source_label)} → ${esc(j.target_label)}</div>
                <div style="margin-top:8px">${bar(j.percent)}</div>
                <div class="hint" style="margin-top:4px">文件 ${fmtNum(j.files_done)}/${fmtNum(j.files_total)}${j.files_error ? ` · 失败 ${j.files_error}` : ""}${j.files_active ? ` · 上传中 ${j.files_active}` : ""} · ${fmtBytes(j.bytes_done)} / ${fmtBytes(j.bytes_total)} (${Number(j.percent || 0).toFixed(1)}%)${speedTxt}${etaTxt}</div>
                ${waitLine}
                ${j.error ? `<div class="hint" style="color:var(--danger);margin-top:4px">${esc(j.error)}</div>` : ""}
                ${renderJobSample(j)}
            </div>`;
        }).join("");
    }

    function renderWorker(d) {
        const w = d.worker || {};
        const badge = $("#gpWorkerBadge");
        const info = $("#gpWorkerInfo");
        if (badge) {
            badge.className = "badge " + (w.connected ? "b-green" : "b-gray");
            badge.textContent = w.connected ? "Worker 在线" : "Worker 离线";
        }
        if (info) {
            if (!w.worker_id) {
                info.textContent = "暂无 Worker 心跳（London Agent 启动后会在此显示）";
            } else {
                const age = w.age_seconds === null || w.age_seconds === undefined ? "" : `，最后心跳 ${w.age_seconds}s 前`;
                info.textContent = `Worker：${w.worker_id}${w.hostname ? " @ " + w.hostname : ""}${w.version ? " v" + w.version : ""}${age}；Agent Token：${d.agent_token_set ? "已配置" : "未生成"}`;
            }
        }
    }

    function fillAccountSelect(sel, accounts, placeholder) {
        if (!sel) return;
        const cur = sel.value;
        const opts = accounts.map((a) => `<option value="${a.drive_id}">${esc(a.name || ("GD#" + a.drive_id))}${a.email ? " (" + esc(a.email) + ")" : ""}</option>`).join("");
        sel.innerHTML = (placeholder ? `<option value="">${esc(placeholder)}</option>` : "") + opts;
        if (cur && Array.from(sel.options).some((o) => o.value === cur)) sel.value = cur;
    }

    function renderAll(d) {
        renderAccounts(d);
        renderJobs(d);
        renderWorker(d);
        fillAccountSelect($("#gpSrcDrive"), d.accounts || []);
        fillAccountSelect($("#gpSeedDrive"), d.accounts || []);
        const capInp = $("#gpCapGib");
        if (capInp && document.activeElement !== capInp) {
            const gib = Number(d.daily_cap_bytes || 0) / (1024 ** 3);
            capInp.value = gib ? String(Math.round(gib * 100) / 100) : "750";
        }
        const capNow = $("#gpCapNow");
        if (capNow) capNow.textContent = `当前默认：${fmtBytes(d.daily_cap_bytes)} / 天 / 账号`;
        updateCountdowns();
    }

    async function load(quiet) {
        if (P.inFlight) return;
        P.inFlight = true;
        try {
            const d = await api("/api/gdpool/status");
            P.data = d;
            renderAll(d);
        } catch (e) {
            if (!quiet) toast(e.message || "加载失败", "err");
        } finally {
            P.inFlight = false;
        }
    }

    function setTab(v) {
        P.tab = v === "tools" ? "tools" : "overview";
        $$("#gpTabSeg button").forEach((b) => b.classList.toggle("on", b.dataset.v === P.tab));
        $("#gpOverviewPane").style.display = P.tab === "overview" ? "" : "none";
        $("#gpToolsPane").style.display = P.tab === "tools" ? "" : "none";
    }

    function syncSrcKind() {
        const gd = $("#gpSrcKind").value === "gd";
        $("#gpSrcLocalWrap").style.display = gd ? "none" : "";
        ["#gpSrcGdWrap", "#gpSrcFolderIdWrap", "#gpSrcFolderPathWrap"].forEach((s) => { $(s).style.display = gd ? "" : "none"; });
        $("#gpListSrcBtn").style.display = gd ? "" : "none";
        if (!gd) $("#gpListSrcHint").textContent = "";
    }

    async function listSource() {
        const driveId = Number($("#gpSrcDrive").value || 0);
        const folderId = $("#gpSrcFolderId").value.trim();
        const folderPath = $("#gpSrcFolderPath").value.trim();
        if (!driveId) { toast("请选择源 GD 账号", "err"); return; }
        if (!folderId && !folderPath) { toast("请填写源文件夹 ID 或目录路径", "err"); return; }
        const btn = $("#gpListSrcBtn");
        btn.disabled = true;
        $("#gpListSrcHint").textContent = "正在递归列出源目录…";
        try {
            const res = await api("/api/gdpool/list-source", { body: { source: { kind: "gd", drive_id: driveId, folder_id: folderId, folder_path: folderPath } } });
            const files = res.files || [];
            $("#gpFiles").value = files.map((f) => `${f.path}\t${f.size}`).join("\n");
            $("#gpListSrcHint").textContent = `已列出 ${res.total} 个文件${res.truncated ? "（超过上限已截断）" : ""}`;
            toast(`已填入 ${res.total} 个文件`, "ok");
        } catch (e) {
            $("#gpListSrcHint").textContent = "";
            toast(e.message, "err");
        } finally {
            btn.disabled = false;
        }
    }

    async function createJob() {
        const kind = $("#gpSrcKind").value;
        const name = $("#gpName").value.trim();
        const files = $("#gpFiles").value.split(/\r?\n/).map((s) => s.trim()).filter(Boolean).map((line) => {
            let path = line;
            let size = 0;
            const tab = line.lastIndexOf("\t");
            if (tab > 0) {
                const right = line.slice(tab + 1).trim();
                if (/^\d+$/.test(right)) { path = line.slice(0, tab).trim(); size = Number(right); }
            }
            return { path, size };
        });
        if (!files.length) { toast("请填写文件列表，或先用「从 GD 源目录列出文件」", "err"); return; }
        const source = kind === "gd"
            ? { kind: "gd", drive_id: Number($("#gpSrcDrive").value || 0), folder_id: $("#gpSrcFolderId").value.trim(), folder_path: $("#gpSrcFolderPath").value.trim() }
            : { kind: "local", local_path: $("#gpSrcLocal").value.trim() };
        const target = {
            shared_drive_id: $("#gpTargetSdId").value.trim(),
            folder_id: $("#gpTargetFolderId").value.trim(),
            folder_path: $("#gpTargetFolderPath").value.trim(),
        };
        const btn = $("#gpCreateBtn");
        btn.disabled = true;
        try {
            const res = await api("/api/gdpool/jobs", { body: { name, source, target, files } });
            toast(`任务已创建 #${res.job_id}（${res.files} 个文件）`, "ok");
            $("#gpFiles").value = "";
            $("#gpName").value = "";
            await load(true);
        } catch (e) {
            toast(e.message, "err");
        } finally {
            btn.disabled = false;
        }
    }

    async function jobAction(id, action) {
        if (action === "cancel") {
            const ok = await confirmDlg("取消任务", `取消任务 #${id} 后未完成文件将不再上传，已传字节保留在账本中。`, { ok: "取消任务", danger: true });
            if (!ok) return;
        }
        try {
            await api(`/api/gdpool/jobs/${id}/${action}`, { body: {} });
            toast(action === "pause" ? "已暂停" : action === "resume" ? "已恢复" : "已取消", "ok");
            await load(true);
        } catch (e) {
            toast(e.message, "err");
        }
    }

    async function generateToken() {
        const ok = await confirmDlg("生成新 Agent Token", "旧 Token 将立即失效；新 Token 只在本次显示一次，请复制到 London 的 token_file（权限 0600）。", { ok: "生成", danger: true });
        if (!ok) return;
        try {
            const res = await api("/api/gdpool/agent-token", { body: {} });
            $("#gpTokenOut").value = res.token || "";
            toast("已生成新 Token，请立即复制保存", "ok");
        } catch (e) {
            toast(e.message, "err");
        }
    }

    async function saveCap() {
        const gib = Number($("#gpCapGib").value);
        if (!Number.isFinite(gib) || gib <= 0) { toast("请输入大于 0 的 GiB 数值", "err"); return; }
        try {
            await api("/api/gdpool/config", { body: { daily_cap_gib: gib } });
            toast("默认每日上限已保存", "ok");
            await load(true);
        } catch (e) {
            toast(e.message, "err");
        }
    }

    async function seedUsage() {
        const driveId = Number($("#gpSeedDrive").value || 0);
        const gib = Number($("#gpSeedGib").value);
        if (!driveId) { toast("请选择账号", "err"); return; }
        if (!Number.isFinite(gib) || gib === 0) { toast("请输入非 0 的 GiB 数值", "err"); return; }
        const hoursAgo = Number($("#gpSeedHours").value || 0);
        try {
            await api("/api/gdpool/seed", { body: { drive_id: driveId, gib, hours_ago: hoursAgo, note: $("#gpSeedNote").value.trim() } });
            toast("已写入滚动 24h 用量账本", "ok");
            $("#gpSeedGib").value = "";
            $("#gpSeedNote").value = "";
            await load(true);
        } catch (e) {
            toast(e.message, "err");
        }
    }

    function bind() {
        if (!$("#page-gdpool")) return;
        $$("#gpTabSeg button").forEach((b) => { b.onclick = () => setTab(b.dataset.v); });
        $("#gpRefreshBtn").onclick = () => load(false);
        $("#gpSrcKind").onchange = syncSrcKind;
        $("#gpListSrcBtn").onclick = listSource;
        $("#gpCreateBtn").onclick = createJob;
        $("#gpTokenBtn").onclick = generateToken;
        $("#gpTokenCopyBtn").onclick = async () => {
            const val = $("#gpTokenOut").value;
            if (!val) { toast("请先生成 Token", "err"); return; }
            toast((await copyText(val, $("#gpTokenOut"))) ? "已复制" : "复制失败，请手动选择", "ok");
        };
        $("#gpCapSaveBtn").onclick = saveCap;
        $("#gpSeedSaveBtn").onclick = seedUsage;
        $("#gpJobsBox").addEventListener("click", (ev) => {
            const b = ev.target.closest("[data-gpact]");
            if (b) jobAction(Number(b.dataset.id), b.dataset.gpact);
        });
        syncSrcKind();
        window.HubGdPool = { load, onLeave: () => {} };
        if ($("#page-gdpool").classList.contains("active")) load(true);
        setInterval(() => {
            const page = $("#page-gdpool");
            if (page && page.classList.contains("active") && !document.hidden) load(true);
        }, 5000);
        setInterval(() => {
            if (document.hidden) return;
            updateCountdowns();
        }, 1000);
    }

    bind();
})();
