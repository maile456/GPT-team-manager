(() => {
  "use strict";

  const $ = (sel) => document.querySelector(sel);
  const $$ = (sel) => Array.from(document.querySelectorAll(sel));

  const state = {
    filter: "all",
    search: "",
    workspaceFilter: "",
    childView: "accounts",
    motherView: "grouped",
    motherFilter: "all",
    motherSearch: "",
    accounts: [],
    proxies: [],
    proxyChainStatus: {},
    matrix: {},
    matrixStats: {},
    matrixCredentials: [],
    mothers: [],
    workspaces: [],
    workspaceStats: {},
    stats: {},
    batch: {},
    autoManage: {},
    selectedIds: new Set(),
    selectedMatrixIds: new Set(),
    selectedMothers: new Set(),
    openMoreId: null,
    revealId: null,
    revealData: null,
    revealTimer: null,
    logsId: null,
    currentMotherProfile: null,
    exportBundle: null,
    sse: null,
    reconnectTimer: null,
  };

  const { esc, showToast, copyText, api, uiConfirm, uiPrompt } = window.TeamUI;

  function fmtTs(ts) {
    if (!ts) return "-";
    try {
      const d = new Date(ts);
      if (Number.isNaN(d.getTime())) return String(ts).slice(0, 19).replace("T", " ");
      const pad = (n) => String(n).padStart(2, "0");
      return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
    } catch (_) {
      return String(ts).slice(0, 19);
    }
  }

  function formatResetTs(ts) {
    if (!ts) return "";
    const diff = Number(ts) - Math.floor(Date.now() / 1000);
    if (diff <= 0) return "即将重置";
    const h = Math.floor(diff / 3600);
    const m = Math.floor((diff % 3600) / 60);
    return h > 0 ? `${h}h${m}m后重置` : `${m}m后重置`;
  }

  function quotaBarColor(pct) {
    if (pct === null || pct === undefined) return "";
    if (pct <= 15) return "low";
    if (pct <= 45) return "mid";
    return "";
  }

  function syncMotherSelectOptions() {
    const mothers = state.mothers || [];
    const workspaces = state.workspaces || [];
    const targets = [$("#targetMotherSelect"), $("#importTargetMother")].filter(Boolean);
    for (const sel of targets) {
      const cur = sel.value || "auto";
      const opts = [`<option value="auto">${sel.id === "targetMotherSelect" ? "自动 / 沿用子号分配" : "自动选空位空间"}</option>`];
      for (const w of workspaces) {
        if (!w.account_id) continue;
        const name = w.alias ? `${w.alias} (${w.short_id})` : w.short_id;
        const cap = w.seats_entitled > 0 ? ` ${w.seats_used}/${w.seats_entitled} · 余${w.seats_free}` : ` 已用${w.seats_used}`;
        opts.push(`<option value="ws:${esc(w.account_id)}">📁 空间 ${esc(name)} ·${esc(cap)} (${w.mother_count}母号)</option>`);
      }
      for (const m of mothers) {
        opts.push(`<option value="${esc(m.profile)}">🔑 ${esc(m.profile)} · ${esc(m.email || "未绑定邮箱")}</option>`);
      }
      sel.innerHTML = opts.join("");
      if (Array.from(sel.options).some((o) => o.value === cur)) {
        sel.value = cur;
      }
    }

    const wsSel = $("#workspaceFilterSelect");
    if (wsSel) {
      const curWs = state.workspaceFilter || "";
      const wsOpts = [`<option value="">全部工作空间</option>`, `<option value="__none__">尚未入 Team 的子号</option>`];
      for (const w of workspaces) {
        if (!w.account_id) continue;
        const name = w.alias ? `${w.alias} (${w.short_id})` : w.short_id;
        wsOpts.push(`<option value="${esc(w.account_id)}">📁 ${esc(name)} · ${w.seats_used}/${w.seats_entitled || "?"}</option>`);
      }
      wsSel.innerHTML = wsOpts.join("");
      wsSel.value = Array.from(wsSel.options).some((o) => o.value === curWs) ? curWs : "";
    }
  }

  function fmtTeamRemaining(isoStr) {
    if (!isoStr) return `<span class="tag muted" style="font-size:11px" title="点击「同步」拉取当前 Team 到期时间">⏳ 到期未知</span>`;
    const ts = Date.parse(isoStr);
    if (isNaN(ts)) return `<span class="tag muted" style="font-size:11px">⏳ ${esc(String(isoStr).slice(0, 10))}</span>`;
    const diff = ts - Date.now();
    const d = new Date(ts);
    const pad = (n) => String(n).padStart(2, "0");
    const dateStr = `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
    const fullStr = `${dateStr} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
    if (diff <= 0) return `<span class="tag err" style="font-size:11px" title="到期时间: ${fullStr}">⏳ 已到期 (${dateStr})</span>`;
    const totalMins = Math.floor(diff / 60000);
    const days = Math.floor(totalMins / 1440);
    const hours = Math.floor((totalMins % 1440) / 60);
    const mins = totalMins % 60;
    let txt = "";
    if (days >= 7) txt = `剩 ${days} 天 (${dateStr})`;
    else if (days >= 1) txt = `剩 ${days}天${hours}小时 (${pad(d.getMonth() + 1)}-${pad(d.getDate())})`;
    else txt = `剩 ${hours}小时${mins}分`;
    const cls = days <= 3 ? "err" : days <= 7 ? "warn" : "ok";
    return `<span class="tag ${cls}" style="font-size:11px" title="Team 到期时间: ${fullStr}">⏳ ${txt}</span>`;
  }

  function renderMothers() {
    const grid = $("#mothersGrid");
    if (!grid) return;
    const mothers = state.mothers || [];
    const workspaces = state.workspaces || [];
    const wsStats = state.workspaceStats || {};
    syncMotherSelectOptions();

    const summaryEl = $("#wsStripSummary");
    if (summaryEl) {
      const wCnt = Number(wsStats.workspace_count || 0);
      const mCnt = mothers.length;
      const free = Number(wsStats.seats_free || 0);
      const ent = Number(wsStats.seats_entitled || 0);
      summaryEl.textContent = `工作空间 ${wCnt} 个 · 登录入口 ${mCnt} 个 · 真实空余席位 ${free}${ent ? ` / ${ent}` : ""}（点击下方空间卡片可筛选该空间账号）`;
    }

    if (!workspaces.length && !mothers.length) {
      grid.innerHTML = `<div class="muted-note">尚未配置工作空间入口，请点击右上角「+ 添加空间入口」或到「工作空间池」批量导入</div>`;
      return;
    }

    grid.innerHTML = workspaces
      .map((w) => {
        const used = Number(w.seats_used || 0);
        const ent = Number(w.seats_entitled || 0);
        const free = Number(w.seats_free || 0);
        const pend = Number(w.pending_invites || 0);
        const pct = ent > 0 ? Math.min(100, Math.round((used / ent) * 100)) : 0;
        const isActive = Boolean(w.account_id) && state.workspaceFilter === w.account_id;
        const hasErr = Number(w.error_count || 0) > 0 && Number(w.online_count || 0) === 0;
        const pillCls = hasErr ? "err" : Number(w.online_count || 0) > 0 ? "ok" : "warn";
        const pillTxt = `入口 ${w.online_count || 0}/${w.mother_count || 0} 在线`;
        const titleHtml = w.alias
          ? `<span class="ws-alias-tag">${esc(w.alias)}</span><span class="ws-id-mono">${esc(w.short_id)}</span>`
          : `<span class="ws-id-mono">${esc(w.account_id ? w.short_id : w.primary_profile)}</span>`;
        const seatTxt = ent > 0 ? `<b>${used}</b> / ${ent} (余 <b class="${free > 0 ? "good" : ""}">${free}</b>)` : `已用 <b>${used}</b> / ?`;
        return `
        <div class="ws-chip ${isActive ? "active" : ""}" data-ws-pick="${esc(w.account_id || "")}" title="点击筛选 Workspace ${esc(w.account_id || w.primary_profile)} 下的账号">
          <div class="ws-chip-top">
            <div class="ws-chip-title">${titleHtml}</div>
            <span class="pill ${pillCls}" style="padding:2px 7px;font-size:11px"><span class="dot"></span>${esc(pillTxt)}</span>
          </div>
          <div class="ws-chip-meta">
            <span>🟢 <b>${w.worker_seat_count || 0}</b> 产能 · 席位 ${seatTxt}${pend ? ` · 待接 ${pend}` : ""}</span>
            <span style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">${fmtTeamRemaining(w.active_until)} <span>入口: ${esc((w.profiles || []).join(", "))}</span></span>
          </div>
          <div class="seat-bar-wrap"><div class="seat-bar-fill" style="width:${pct}%"></div></div>
          <div class="ws-chip-actions">
            ${w.primary_profile ? `<button class="btn xs cyan" data-m-act="sync" data-m-prof="${esc(w.primary_profile)}">🔄 同步</button>` : ""}
            ${w.primary_profile ? `<button class="btn xs" data-m-act="promote-all" data-m-prof="${esc(w.primary_profile)}">👑 升Owner</button>` : ""}
            ${w.primary_profile ? `<button class="btn xs" data-m-act="members" data-m-prof="${esc(w.primary_profile)}">👥 成员 (${w.member_count || 0})</button>` : ""}
            ${w.account_id ? `<button class="btn xs ghost" data-ws-alias-edit="${esc(w.account_id)}">✏ 备注</button>` : ""}
          </div>
        </div>`;
      })
      .join("");
  }

  function renderStats() {
    const s = state.stats || {};
    const v2 = state.v2Counts || {};
    const mStats = state.matrixStats || {};
    const map = {
      cntAll: v2.total ?? s.total ?? 0,
      cntV2Active: v2.active ?? s.worker_count ?? 0,
      cntV2Donor: v2.donor ?? s.donor_count ?? 0,
      cntV2New: v2.new ?? s.pending_count ?? 0,
      cntV2Dead: v2.dead ?? s.dead_count ?? 0,
      cntRebindDone: s.rebind_done || 0,
      cntHasOAuthSub: mStats.with_oauth ?? s.has_oauth ?? 0,
      cntNeedsLogin: s.needs_login || 0,
      cntLoginDone: s.login_done || 0,
      cntNeedsRebind: s.needs_rebind || 0,
      cntNeedsSms: s.needs_sms || 0,
      cntNeedsTeam: s.needs_team || 0,
      cntReadyOwner: s.ready_owner || 0,
      cntQuotaDone: mStats.quota_available ?? s.quota_checked ?? 0,
      cntSub2Done: mStats.sub2_uploaded ?? s.sub2_uploaded ?? 0,
      cntHasOAuth: mStats.with_oauth ?? s.has_oauth ?? 0,
      cntQuotaChecked: mStats.quota_checked ?? s.quota_checked ?? 0,
      cntQuotaAvailable: mStats.quota_available ?? 0,
      cntQuotaTotalSeats: mStats.active_paid ?? mStats.active ?? 0,
      cntSub2Uploaded: mStats.sub2_uploaded ?? s.sub2_uploaded ?? 0,
      cntUnexported: mStats.unexported ?? s.unexported ?? 0,
      cntFailed: s.failed || 0,
      cntHealthyPool: s.healthy_count || 0,
      cntAbnormalPool: s.abnormal_count || 0,
      cntWorkerPool: v2.active ?? s.worker_count ?? 0,
      cntDonorPool: v2.donor ?? s.donor_count ?? 0,
      cntPendingPool: v2.new ?? s.pending_count ?? 0,
      cntDeadPool: v2.dead ?? s.dead_count ?? 0,
    };
    for (const [id, val] of Object.entries(map)) {
      const el = document.getElementById(id);
      if (el) el.textContent = String(val);
    }

    const b = state.batch || {};
    const active = Boolean(b.active);
    const stopBtn = $("#btnStopBatch");
    const banner = $("#batchBanner");
    if (stopBtn) stopBtn.hidden = !active;
    if (banner) banner.hidden = !active;
    if (active) {
      const prog = `${b.completed || 0}/${b.total || 0}`;
      $("#batchProgress").textContent = prog;
      $("#batchBannerText").textContent = `批量 [${b.mode}] 执行中: ${prog} (成功 ${b.succeeded || 0} / 失败 ${b.failed || 0})`;
    }
  }

  function renderQuotaCellHtml(a, emptyText = "未测额度") {
    const p5 = a.quota_5h_pct;
    const p7 = a.quota_7d_pct;
    if (!(a.quota_ok || (p5 !== null && p5 !== undefined) || (p7 !== null && p7 !== undefined))) {
      return `<span class="muted-note">${a.plan_type ? esc(a.plan_type.toUpperCase()) + " · " : ""}${esc(emptyText)}</span>`;
    }
    return `<div class="quota-box">
      <div style="display:flex;justify-content:space-between;font-size:11px;color:var(--muted)">
        <span>${esc((a.plan_type || "team").toUpperCase())}</span>
        <span>${a.quota_allowed === 0 ? "⚠ 限额" : "✓ 可用"}</span>
      </div>
      <div class="quota-line" title="${esc(formatResetTs(a.quota_5h_reset))}">
        <span class="quota-lbl">5h</span>
        <div class="quota-bar"><i class="${quotaBarColor(p5)}" style="width:${p5 ?? 0}%"></i></div>
        <span class="quota-val">${p5 !== null && p5 !== undefined ? `${p5}%` : "-"}</span>
      </div>
      ${p7 !== null && p7 !== undefined || p5 === null || p5 === undefined ? `<div class="quota-line" title="${esc(formatResetTs(a.quota_7d_reset))}">
        <span class="quota-lbl">7d</span>
        <div class="quota-bar"><i class="${quotaBarColor(p7)}" style="width:${p7 ?? 0}%"></i></div>
        <span class="quota-val">${p7 !== null && p7 !== undefined ? `${p7}%` : "-"}</span>
      </div>` : ""}
    </div>`;
  }

  function renderAccountMultiQuotaHtml(a) {
    const creds = (a.seat_creds || []).filter((c) => c.seat_status !== "kicked");
    if (!creds.length) {
      return renderQuotaCellHtml(a, "未测额度");
    }
    const isSeatProbed = (c) => Boolean(c.quota_ok || (c.quota_5h_pct !== null && c.quota_5h_pct !== undefined));
    const wsMap = new Map((state.workspaces || []).map((w) => [w.account_id, w]));
    return `<div class="multi-quota-list">${creds
      .map((c) => {
        const ws = wsMap.get(c.workspace_id) || {};
        const fallbackName = c.plan_type ? String(c.plan_type).toUpperCase() : "Team";
        const baseName = String(ws.alias || fallbackName).trim();
        const wid8 = String(c.workspace_id || "").slice(0, 8);
        const label = wid8 && !baseName.includes(wid8) ? `${baseName} (${wid8})` : baseName || wid8;
        const p5 = c.quota_5h_pct;
        const p7 = c.quota_7d_pct;
        const probed = isSeatProbed(c);
        const headRight =
          c.seat_status === "abnormal"
            ? `<span style="color:var(--bad)">⚠ 异常</span>`
            : probed
            ? c.quota_allowed === 0
              ? "⚠ 限额"
              : "✓ 可用"
            : `<span style="color:var(--muted)">待测</span>`;
        const body = probed
          ? `<div class="quota-line">
              <span class="quota-lbl">${c.plan_type === "free" ? "主" : "5h"}</span>
              <div class="quota-bar"><i class="${quotaBarColor(p5)}" style="width:${p5 ?? 0}%"></i></div>
              <span class="quota-val">${p5 !== null && p5 !== undefined ? `${p5}%` : "-"}</span>
            </div>
            ${p7 !== null && p7 !== undefined ? `<div class="quota-line">
              <span class="quota-lbl">7d</span>
              <div class="quota-bar"><i class="${quotaBarColor(p7)}" style="width:${p7 ?? 0}%"></i></div>
              <span class="quota-val">${p7}%</span>
            </div>` : ""}`
          : `<button class="mini-copy" style="margin-top:2px" data-act="quota-cred" data-cred-id="${esc(c.id)}" title="单测此空间 5h/7d Codex 额度">📊 点击单测此空间额度</button>`;
        return `<div class="multi-quota-item" title="Workspace ${esc(c.workspace_id)} · ${esc(formatResetTs(c.quota_5h_reset))}">
          <div class="multi-quota-head">
            <span class="multi-quota-ws">${esc(label)}</span>
            <span style="display:inline-flex;align-items:center;gap:5px;white-space:nowrap;flex-shrink:0">
              <span>${headRight}</span>
              <button class="mini-copy" data-act="quota-cred" data-cred-id="${esc(c.id)}" title="单测此空间 5h/7d Codex 额度">测</button>
            </span>
          </div>
          ${body}
        </div>`;
      })
      .join("")}</div>`;
  }

  function renderMatrix() {
    const mx = state.matrix || {};
    const mStats = state.matrixStats || {};
    const rows = state.matrixCredentials || [];

    const cntBadge = $("#cntMatrixBadge");
    if (cntBadge) cntBadge.textContent = String(mStats.active ?? rows.length);

    const mxPill = $("#matrixStatusPill");
    const stopMxBtn = $("#btnStopMatrix");
    if (stopMxBtn) stopMxBtn.hidden = !mx.active;
    if (mxPill) {
      const cls = mx.active ? "warn" : mx.last_error ? "err" : mx.last_summary ? "ok" : "muted";
      mxPill.className = `pill ${cls}`;
      const txt = mx.active ? mx.message || "矩阵执行中..." : mx.last_summary || "矩阵空闲";
      mxPill.innerHTML = `<span class="dot"></span>${esc(txt)}`;
    }
    renderLiveLogs(mx);

    const isMatrix = state.childView === "matrix";
    const accWrap = $("#accountsTableWrap");
    const mxWrap = $("#matrixTableWrap");
    const mxTools = $("#matrixToolbarBtns");
    if (accWrap) accWrap.hidden = isMatrix;
    if (mxWrap) mxWrap.hidden = !isMatrix;
    if (mxTools) mxTools.hidden = !isMatrix;

    if (!isMatrix) return;
    $("#tableCountText").textContent = `共 ${rows.length} 条矩阵凭证（已拿 OAuth ${mStats.with_oauth || 0} · 异常 ${mStats.abnormal || 0}）`;

    const chkAllMx = $("#chkSelectAllMatrix");
    if (chkAllMx) {
      chkAllMx.checked = rows.length > 0 && rows.every((r) => state.selectedMatrixIds.has(r.id));
    }

    const tbody = $("#matrixTbody");
    if (!tbody) return;
    if (!rows.length) {
      tbody.innerHTML = `<tr><td colspan="6" class="empty-cell">暂无矩阵凭证，可先导入账号并点击「🚀 一键最大化凭证」</td></tr>`;
      return;
    }

    const wsMap = new Map((state.workspaces || []).map((w) => [w.account_id, w]));
    tbody.innerHTML = rows
      .map((r) => {
        const checked = state.selectedMatrixIds.has(r.id) ? "checked" : "";
        const ws = wsMap.get(r.workspace_id) || {};
        const sst = r.seat_status || "active";
        const stCls = sst === "active" && r.has_oauth ? "ok" : sst === "abnormal" ? "err" : sst === "kicked" ? "muted" : "warn";
        const stTxt = sst === "kicked" ? "已踢出" : sst === "abnormal" ? "异常待踢" : r.has_oauth ? "已取凭证" : "待拿OAuth";
        const s2Tag = r.sub2_account_id
          ? `<span class="tag good">Sub2 #${esc(r.sub2_account_id)}</span>`
          : r.sub2_error
          ? `<span class="tag warn" title="${esc(r.sub2_error)}">Sub2 失败</span>`
          : "";
        return `
        <tr data-mx-id="${esc(r.id)}">
          <td><input class="row-mx-chk" type="checkbox" value="${esc(r.id)}" ${checked}></td>
          <td>
            <div class="email-main">${esc(r.email)}</div>
            <div class="sub-tags" style="margin-top:4px">
              <span class="tag">${esc(r.team_role || "account-owner")}</span>
              ${r.export_count > 0 ? `<span class="tag good">已导×${r.export_count}</span>` : ""}
              ${s2Tag}
            </div>
          </td>
          <td>
            ${ws.alias ? `<div><span class="ws-alias-tag">${esc(ws.alias)}</span></div>` : ""}
            <div class="ws-id-mono">${esc(r.workspace_id)}</div>
            ${r.invited_by ? `<div class="muted-note">邀请母号：${esc(r.invited_by)}</div>` : ""}
          </td>
          <td>${renderQuotaCellHtml(r, "待测额度")}</td>
          <td>
            <span class="pill ${stCls}"><span class="dot"></span>${esc(stTxt)}</span>
            ${r.last_error ? `<div class="cell-err" title="${esc(r.last_error)}">${esc(r.last_error)}</div>` : ""}
          </td>
          <td style="text-align:right">
            <div class="row-actions">
              <button class="btn xs" data-mx-act="quota-one" data-mx-id="${esc(r.id)}" title="刷新该工作空间 5h / 7d Codex 额度">测额度</button>
              <button class="btn xs cyan" data-mx-act="harvest-one" data-mx-id="${esc(r.id)}">取凭证</button>
              <button class="btn xs amber" data-mx-act="push-one" data-mx-id="${esc(r.id)}" ${r.has_oauth ? "" : "disabled"}>推Sub2</button>
              <button class="btn xs" data-mx-act="export-one" data-mx-id="${esc(r.id)}" ${r.has_oauth ? "" : "disabled"}>导出</button>
            </div>
          </td>
        </tr>`;
      })
      .join("");
  }

  function renderAccounts() {
    if (state.childView === "matrix") {
      renderMatrix();
      return;
    }
    const tbody = $("#accountsTbody");
    if (!tbody) return;
    const rows = state.accounts || [];
    $("#tableCountText").textContent = `共 ${rows.length} 个账号`;
    updateSelectionUI();

    if (!rows.length) {
      tbody.innerHTML = `<tr><td colspan="6" class="empty-cell">当前筛选下暂无账号，可点击左上角「+ 导入账号 (账密2FA)」导入</td></tr>`;
      return;
    }

    const wsMap = new Map((state.workspaces || []).map((w) => [w.account_id, w]));

    tbody.innerHTML = rows
      .map((a) => {
        const checked = state.selectedIds.has(a.id) ? "checked" : "";
        const st = a.status || "pending";
        const pillCls = st === "success" ? "ok" : st === "running" ? "warn" : st === "failed" ? "err" : "muted";
        const stLabel = st === "success" ? "完成" : st === "running" ? "运行中" : st === "failed" ? "失败" : "待执行";
        const isProt = Number(a.is_protected || 0) === 1;
        const kind = a.account_kind || (a.account_health === "oauth_blocked" ? "donor" : a.sms_ok || a.has_oauth ? "worker" : "pending");
        const kindBadge =
          kind === "worker"
            ? `<span class="tag good" title="Web 与 Codex OAuth 均正常，主力产能号">🟢 产能号</span>`
            : kind === "donor"
            ? `<span class="tag warn" title="Web可登录带空间，但Codex OAuth触发email_otp，适合拉产能号接管后退位">🟠 空间中转号</span>`
            : kind === "dead"
            ? `<span class="tag bad" title="无法登录或已被风控清理">🔴 废号</span>`
            : `<span class="tag" title="尚未探测或临时限流待重试">🟡 待探测</span>`;

        const tags = [
          isProt ? `<span class="shield-badge">🛡️ 防踢保护</span>` : "",
          kindBadge,
          a.rebind_ok ? `<span class="tag good">已换2FA</span>` : `<span class="tag">待换2FA</span>`,
          a.sms_ok ? `<span class="tag purple">已接码</span>` : a.phone_required ? `<span class="tag warn">需接码</span>` : `<span class="tag">待接码</span>`,
          a.has_oauth ? `<span class="tag cyan">OAuth</span>` : "",
          a.export_count > 0 ? `<span class="tag good">已导×${a.export_count}</span>` : a.has_oauth ? `<span class="tag warn">未导出</span>` : "",
          a.sub2_account_id ? `<span class="tag good">Sub2 #${esc(a.sub2_account_id)}</span>` : "",
          `<button class="tag note-btn" data-act="note" data-id="${esc(a.id)}">${a.note ? esc(a.note) : "+备注"}</button>`,
        ]
          .filter(Boolean)
          .join("");

        const seatCreds = (a.seat_creds || []).filter((c) => c.seat_status !== "kicked");
        const motherCell = seatCreds.length
          ? `<div style="display:flex;flex-direction:column;gap:4px">${seatCreds
              .map((c) => {
                const ws = wsMap.get(c.workspace_id) || {};
                const wName = ws.alias ? `${ws.alias} (${String(c.workspace_id).slice(0, 8)})` : String(c.workspace_id).slice(0, 12);
                const roleTag =
                  c.team_role === "account-owner"
                    ? `<span class="tag good">👑 Owner</span>`
                    : `<span class="tag warn">${esc(c.team_role || "member")}</span>`;
                return `<div style="display:flex;align-items:center;gap:5px;flex-wrap:wrap"><span class="ws-id-mono">${esc(wName)}</span>${roleTag}${c.has_oauth ? `<span class="tag cyan">OAuth</span>` : ""}</div>`;
              })
              .join("")}</div>`
          : a.team_account_id || a.team_profile
          ? `<div><b>${esc(a.team_account_id ? a.team_account_id.slice(0, 12) : a.team_profile)}</b></div>
             <div style="margin-top:4px">${
               a.owner_ok
                 ? `<span class="tag good">👑 account-owner</span>`
                 : a.joined_ok
                 ? `<span class="tag warn">${esc(a.team_role || "member")}</span>`
                 : `<span class="tag">邀请中</span>`
             }</div>`
          : a.team_status === "handed_over"
          ? `<span class="tag warn">🔄 已交接退位 · 不占位</span>`
          : a.team_status === "kicked"
          ? `<span class="tag bad">🚫 风控已踢出 · 不占位</span>`
          : `<span class="muted-note">待加入空间 (${esc(a.target_mother || "auto")})</span>`;

        const quotaCell = renderAccountMultiQuotaHtml(a);

        return `
        <tr data-id="${esc(a.id)}">
          <td><input type="checkbox" class="row-chk" data-id="${esc(a.id)}" ${checked}></td>
          <td>
            <div class="email-cell">
              <div class="email-top">
                <span class="email-text">${esc(a.email)}</span>
                <button class="mini-copy" data-act="copy-email" data-email="${esc(a.email)}" title="复制邮箱">复制</button>
              </div>
              <div class="tag-row">${tags}</div>
            </div>
          </td>
          <td>${motherCell}</td>
          <td>${quotaCell}</td>
          <td>
            <div class="status-cell">
              <div style="display:flex;gap:6px;align-items:center">
                <span class="pill ${pillCls}" style="padding:2px 8px;font-size:11px"><span class="dot"></span>${stLabel}</span>
                <span style="font-size:12px;color:#cbd5e1">${esc(a.stage || "")}</span>
              </div>
              <div class="status-msg" title="${esc(a.message || "")}">${esc(a.message || "")}</div>
            </div>
          </td>
          <td>
            <div class="row-actions">
              <button class="btn xs primary" data-act="single-pipeline" data-id="${esc(a.id)}" title="执行单号全流程（默认不换2FA）：探活查席位→入空间升Owner→接码→测额度">▶ 全流程</button>
              <button class="btn xs cyan" data-act="reveal" data-id="${esc(a.id)}" title="查看账密、2FA 素材、实时验证码与各空间 OAuth 凭证">🔑 素材/凭证</button>
              <button class="btn xs" data-act="single-quota" data-id="${esc(a.id)}" title="实时检测该账号所有空间的 Codex 5h/7d 额度">📊 额度</button>
              <button class="btn xs" data-act="logs" data-id="${esc(a.id)}" title="查看该账号实时执行日志">📜 日志</button>
              <button class="btn xs amber" data-act="single-sub2" data-id="${esc(a.id)}" title="上传当前账号 OAuth 凭证到 Sub2API">🚀 推Sub2</button>
              <button class="btn xs" data-act="single-sms" data-id="${esc(a.id)}" title="仅接码获取 Codex OAuth 凭证">📱 接码</button>
              <button class="btn xs ${isProt ? "ok" : "ghost"}" data-act="toggle-protect" data-id="${esc(a.id)}" data-prot="${isProt ? "0" : "1"}" title="${isProt ? "点击解除防踢保护" : "点击锁定防踢保护（不会自动踢出）"}">${isProt ? "🔓 解保" : "🔒 防踢"}</button>
              ${isProt ? "" : `<button class="btn xs danger" data-act="kick-seats" data-id="${esc(a.id)}" title="将该账号从所有所属 Team 工作空间踢出">🚫 踢席</button>`}
              <button class="btn xs ghost" data-act="more" data-id="${esc(a.id)}" title="更多操作">⋯</button>
              ${
                state.openMoreId === a.id
                  ? `<div class="more-menu">
                      <button data-act="single-rebind" data-id="${esc(a.id)}">🔒 仅换绑 2FA</button>
                      <button data-act="single-join" data-id="${esc(a.id)}">👑 仅入 Team 升 Owner</button>
                      <button data-act="set-mother" data-id="${esc(a.id)}">🎯 指定目标空间</button>
                      <button data-act="delete-one" data-id="${esc(a.id)}" class="danger-item">🗑 删除账号</button>
                    </div>`
                  : ""
              }
            </div>
          </td>
        </tr>`;
      })
      .join("");
  }

  function filterMothersList(mothers) {
    const f = state.motherFilter || "all";
    const q = (state.motherSearch || "").trim().toLowerCase();
    return (mothers || []).filter((m) => {
      const ent = Number(m.seats_entitled || 0);
      const used = Number(m.seats_used || 0);
      const pend = Number(m.pending_invites || 0);
      const free = ent > 0 ? Math.max(0, ent - used - pend) : 0;
      if (f === "has_free" && free <= 0) return false;
      if (f === "full" && (ent <= 0 || free > 0)) return false;
      if (f === "protected" && m.protected === false) return false;
      if (f === "token_error" && !(m.token_status === "error" || m.token_expired)) return false;
      if (q) {
        const hay = `${m.profile || ""} ${m.email || ""} ${m.account_id || ""} ${m.workspace_alias || ""} ${m.plan_type || ""}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });
  }

  function renderMotherRowsHtml(items, compactInGroup = false) {
    return (items || [])
      .map((m) => {
        const checked = state.selectedMothers.has(m.profile) ? "checked" : "";
        const used = Number(m.seats_used || 0);
        const ent = Number(m.seats_entitled || 0);
        const pend = Number(m.pending_invites || 0);
        const free = ent > 0 ? Math.max(0, ent - used - pend) : 0;
        const pct = ent > 0 ? Math.min(100, Math.round((used / ent) * 100)) : 0;
        const members = m.members || [];
        const nonOwners = members.filter((x) => (x.role || "") !== "account-owner").length;
        const ownerHtml =
          members.length === 0
            ? `<span class="tag muted">未拉取成员</span>`
            : nonOwners === 0
            ? `<span class="tag ok">👑 全员 Owner (${members.length})</span>`
            : `<span class="tag warn">${nonOwners} 人待升 Owner (共 ${members.length})</span>`;

        const protTag =
          m.protected !== false
            ? `<span class="shield-badge">🛡️ 受保护</span>`
            : `<span class="tag">🔓 未锁定</span>`;
        const enTag = m.enabled === false ? `<span class="tag muted">已停用</span>` : `<span class="tag ok">启用中</span>`;
        const credTag = m.has_credentials ? `<span class="tag cyan">账密2FA</span>` : "";

        const tokClass = m.token_status === "error" || m.token_expired ? "err" : m.synced_at ? "ok" : "warn";
        const tokLabel =
          m.token_status === "error" ? "Token 异常" : m.token_expired ? "Token 已过期" : m.synced_at ? "在线正常" : "待同步";

        const wsCol = compactInGroup
          ? ""
          : `<td>
              ${m.workspace_alias ? `<div style="margin-bottom:2px"><span class="ws-alias-tag">${esc(m.workspace_alias)}</span></div>` : ""}
              <div style="font-family:monospace;font-size:12px">${esc(m.account_id || "(待自动发现)")}</div>
              <div class="muted-note">套餐：${esc(m.plan_type || "team")}</div>
            </td>
            <td>
              <div style="display:flex;align-items:center;gap:8px">
                <span>已用 <b>${used}</b> / ${ent || "?"} · 空位 <b class="${free > 0 ? "good" : ""}">${free}</b> · 待接 <b>${pend}</b></span>
              </div>
              <div class="seat-bar-wrap" style="max-width:180px;margin-top:5px"><div class="seat-bar-fill" style="width:${pct}%"></div></div>
            </td>
            <td>${ownerHtml}</td>`;

        return `
        <tr data-m-profile="${esc(m.profile)}">
          <td><input class="row-m-chk" type="checkbox" value="${esc(m.profile)}" ${checked}></td>
          <td>
            <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
              <span class="mother-profile-tag">${esc(m.profile)}</span>
              <span class="email-main">${esc(m.email || "(待登录/同步邮箱)")}</span>
            </div>
            <div class="sub-tags" style="margin-top:4px">${protTag}${enTag}${credTag}</div>
          </td>
          ${wsCol}
          <td>
            <span class="pill ${tokClass}"><span class="dot"></span>${esc(tokLabel)}</span>
            <div class="muted-note" style="margin-top:3px">${esc(fmtTs(m.synced_at))}</div>
            ${m.last_error ? `<div class="cell-err" title="${esc(m.last_error)}">${esc(m.last_error)}</div>` : ""}
          </td>
          <td style="text-align:right">
            <div class="row-actions">
              <button class="btn xs cyan" data-mrow-act="sync" data-m-prof="${esc(m.profile)}">同步</button>
              <button class="btn xs amber" data-mrow-act="refresh" data-m-prof="${esc(m.profile)}">登录/续期</button>
              ${compactInGroup ? "" : `<button class="btn xs" data-mrow-act="promote-all" data-m-prof="${esc(m.profile)}">升Owner</button><button class="btn xs" data-mrow-act="members" data-m-prof="${esc(m.profile)}">成员</button>`}
              <button class="btn xs ghost" data-mrow-act="edit" data-m-prof="${esc(m.profile)}">编辑</button>
              ${m.protected === false ? `<button class="btn xs danger" data-mrow-act="delete" data-m-prof="${esc(m.profile)}">删</button>` : ""}
            </div>
          </td>
        </tr>`;
      })
      .join("");
  }

  function renderMotherList() {
    const mothers = state.mothers || [];
    const workspaces = state.workspaces || [];
    const wsStats = state.workspaceStats || {};

    const tabCnt = $("#tabMotherCnt");
    if (tabCnt) tabCnt.textContent = String(wsStats.workspace_count || mothers.length);

    const statMap = {
      mStatTotal: wsStats.workspace_count ?? workspaces.length,
      mStatMothers: wsStats.mother_count ?? mothers.length,
      mStatProtected: wsStats.protected_mothers ?? mothers.filter((m) => m.protected !== false).length,
      mStatEnabled: wsStats.enabled_mothers ?? mothers.filter((m) => m.enabled !== false).length,
      mStatFree: wsStats.seats_free ?? 0,
      mStatEntitled: wsStats.seats_entitled ?? 0,
      mStatUsed: wsStats.seats_used ?? 0,
      mStatPending: wsStats.pending_invites ?? 0,
      mStatNonOwner: wsStats.non_owner_members ?? 0,
      mStatErr: wsStats.error_mothers ?? mothers.filter((m) => m.token_status === "error" || m.token_expired).length,
    };
    for (const [id, v] of Object.entries(statMap)) {
      const el = document.getElementById(id);
      if (el) el.textContent = String(v);
    }

    const filtered = filterMothersList(mothers);
    const filteredSet = new Set(filtered.map((m) => m.profile));
    const selHint = $("#motherSelectedHint");
    const selCntEl = $("#mSelCount");
    if (selHint && selCntEl) {
      selCntEl.textContent = String(state.selectedMothers.size);
      selHint.hidden = state.selectedMothers.size === 0;
    }

    const isGrouped = (state.motherView || "grouped") === "grouped";
    const groupWrap = $("#workspacesGroupWrap");
    const flatWrap = $("#mothersFlatWrap");
    if (groupWrap) groupWrap.hidden = !isGrouped;
    if (flatWrap) flatWrap.hidden = isGrouped;

    if (isGrouped && groupWrap) {
      const matchedWs = workspaces
        .map((w) => ({ ...w, mothers: (w.mothers || []).filter((m) => filteredSet.has(m.profile)) }))
        .filter((w) => w.mothers.length > 0);
      if (!matchedWs.length) {
        groupWrap.innerHTML = `<div class="card empty-cell">暂无匹配的工作空间或母号，点击「+ 批量导入母号」或「+ 添加单个母号」</div>`;
      } else {
        groupWrap.innerHTML = matchedWs
          .map((w) => {
            const profs = w.mothers.map((m) => m.profile);
            const allChecked = profs.length > 0 && profs.every((p) => state.selectedMothers.has(p));
            const used = Number(w.seats_used || 0);
            const ent = Number(w.seats_entitled || 0);
            const free = Number(w.seats_free || 0);
            const pend = Number(w.pending_invites || 0);
            const pct = ent > 0 ? Math.min(100, Math.round((used / ent) * 100)) : 0;
            const nonOwn = Number(w.non_owner_count || 0);
            const memCnt = Number(w.member_count || 0);
            const ownerBadge =
              memCnt === 0
                ? `<span class="tag muted">未拉取成员</span>`
                : nonOwn === 0
                ? `<span class="tag ok">👑 全员 Owner (${memCnt})</span>`
                : `<span class="tag warn">${nonOwn} 人待升 Owner (${memCnt})</span>`;
            const wsTitle = w.account_id
              ? `${w.alias ? `<span class="ws-alias-tag">${esc(w.alias)}</span>` : ""}<span class="ws-id-mono">${esc(w.account_id)}</span>`
              : `<span class="tag warn">待发现 Workspace ID</span>`;

            return `
            <div class="ws-group-card" data-ws-group="${esc(w.group_key)}">
              <div class="ws-group-head">
                <div class="ws-group-left">
                  <input class="ws-group-chk" type="checkbox" data-ws-profs="${esc(profs.join(","))}" ${allChecked ? "checked" : ""} title="全选此空间下全部母号">
                  ${wsTitle}
                  <span class="tag">${esc(w.plan_type || "team")}</span>
                  <div class="ws-seat-pill">
                    <span>席位 <b>${used}</b> / ${ent || "?"} · 空余 <b class="${free > 0 ? "good" : ""}">${free}</b> · 待接 <b>${pend}</b></span>
                    <div class="seat-bar-wrap" style="width:90px"><div class="seat-bar-fill" style="width:${pct}%"></div></div>
                  </div>
                  ${ownerBadge}
                  ${fmtTeamRemaining(w.active_until)}
                </div>
                <div class="ws-group-right">
                  ${w.account_id ? `<button class="btn xs ghost" data-ws-alias-edit="${esc(w.account_id)}">✏ 空间备注</button>` : ""}
                  ${w.account_id ? `<button class="btn xs" data-ws-filter-btn="${esc(w.account_id)}">🔍 看此空间子号</button>` : ""}
                  ${w.primary_profile ? `<button class="btn xs cyan" data-mrow-act="sync" data-m-prof="${esc(w.primary_profile)}">🔄 同步空间</button>` : ""}
                  ${w.primary_profile ? `<button class="btn xs purple-btn" data-mrow-act="promote-all" data-m-prof="${esc(w.primary_profile)}">👑 全员升Owner</button>` : ""}
                  ${w.primary_profile ? `<button class="btn xs" data-mrow-act="members" data-m-prof="${esc(w.primary_profile)}">👥 成员 (${memCnt})</button>` : ""}
                </div>
              </div>
              <div class="table-wrap">
                <table class="data-table compact" style="table-layout:fixed">
                  <thead>
                    <tr>
                      <th style="width:36px"></th>
                      <th>母号标识 / 邮箱 / 保护锁</th>
                      <th style="width:200px">凭证 / 同步状态</th>
                      <th style="width:240px;text-align:right">母号操作</th>
                    </tr>
                  </thead>
                  <tbody>
                    ${renderMotherRowsHtml(w.mothers, true)}
                  </tbody>
                </table>
              </div>
            </div>`;
          })
          .join("");
      }
      return;
    }

    const metaCnt = $("#motherTableCount");
    if (metaCnt) metaCnt.textContent = `共 ${filtered.length} 个母号（总计 ${mothers.length} 个 · ${wsStats.workspace_count || 0} 个工作空间）`;
    const chkAllM = $("#chkSelectAllMothers");
    if (chkAllM) {
      chkAllM.checked = filtered.length > 0 && filtered.every((m) => state.selectedMothers.has(m.profile));
    }
    const tbody = $("#mothersTbody");
    if (!tbody) return;
    if (!filtered.length) {
      tbody.innerHTML = `<tr><td colspan="7" class="empty-cell">暂无匹配的母号，点击「+ 批量导入母号」或「+ 添加单个母号」</td></tr>`;
      return;
    }
    tbody.innerHTML = renderMotherRowsHtml(filtered, false);
  }

  function renderAutoManage() {
    const am = state.autoManage || {};
    const enabled = Boolean(am.enabled);
    const running = Boolean(am.running_cycle);
    const badge = $("#autoManageBadge");
    if (badge) {
      badge.className = `pill ${enabled ? (running ? "warn" : "ok") : running ? "warn" : "muted"}`;
      const lbl = enabled
        ? running
          ? "自动巡检中"
          : `自动管理: 开 (${am.interval_seconds || 120}s)`
        : running
        ? "自动管理: 关 (收尾中)"
        : "自动管理: 关";
      badge.innerHTML = `<span class="dot"></span>${lbl}`;
    }
    const pill = $("#autoManageSummaryPill");
    if (pill) {
      pill.className = `pill ${enabled ? (running ? "warn" : "ok") : running ? "warn" : "muted"}`;
      const tail = am.last_summary ? ` · ${am.last_summary}` : "";
      const when = am.last_run_at ? ` · ${fmtTs(am.last_run_at)}` : "";
      const ptxt = enabled
        ? running
          ? "正在执行巡检..."
          : `运行中${esc(when)}${esc(tail)}`
        : running
        ? "已暂停（当前轮收尾中...）"
        : `已关闭${esc(when)}${esc(tail)}`;
      pill.innerHTML = `<span class="dot"></span>${ptxt}`;
    }
    const pre = $("#autoManageEventsPre");
    if (pre) {
      const ev = am.events || [];
      if (ev.length) {
        pre.textContent = ev.join("\n");
        pre.scrollTop = pre.scrollHeight;
      }
    }
  }

  function renderProxies() {
    const proxies = Array.isArray(state.proxies) ? state.proxies : [];
    const healthy = proxies.filter((p) => p.healthy).length;
    const badge = $("#proxyBadge");
    if (badge) {
      if (proxies.length) {
        badge.className = `pill ${healthy > 0 ? "ok" : "err"}`;
        badge.innerHTML = `<span class="dot"></span>智能路由 ${healthy}/${proxies.length}`;
      } else {
        const st = state.proxyChainStatus || {};
        badge.className = `pill ${st.running ? "ok" : "muted"}`;
        badge.innerHTML = `<span class="dot"></span>${st.running ? `代理链 ${st.active_count || 0}口` : "直连模式"}`;
      }
    }
    const pBadge = $("#proxyHealthBadge");
    if (pBadge) {
      pBadge.className = `pill ${proxies.length ? (healthy > 0 ? "ok" : "err") : "muted"}`;
      pBadge.innerHTML = `<span class="dot"></span>${proxies.length ? `智能路由 ${healthy}/${proxies.length} 健康` : "直连模式（未配代理）"}`;
    }
    const grid = $("#proxyNodesGrid");
    if (grid) {
      grid.innerHTML = proxies.length
        ? proxies
            .map(
              (p) => `
          <div class="proxy-node ${p.healthy ? "" : "dirty"}">
            <div class="proxy-node-head">
              <span>${esc(p.masked || p.proxy)}</span>
              <span class="pill ${p.healthy ? "ok" : "err"}" style="padding:1px 7px;font-size:11px"><span class="dot"></span>${p.healthy ? "健康" : `冷却 ${p.cooldown_remaining}s`}</span>
            </div>
            <div class="muted-note">成功 ${p.successes || 0} · 失败 ${p.failures || 0}${p.latency_ms ? ` · ${p.latency_ms}ms` : ""}${p.last_error ? ` · ${esc(String(p.last_error).slice(0, 44))}` : ""}</div>
          </div>`
            )
            .join("")
        : `<div class="muted-note">尚未配置代理池，当前使用直连网络</div>`;
    }
  }

  let _rafRenderId = 0;
  function applyStatePayload(data) {
    if (!data) return;
    state.mothers = data.mothers || [];
    if (Array.isArray(data.workspaces)) state.workspaces = data.workspaces;
    if (data.workspace_stats) state.workspaceStats = data.workspace_stats;
    state.stats = data.stats || {};
    state.v2Counts = data.v2_counts || {};
    state.batch = data.batch || {};
    if (data.auto_manage) state.autoManage = data.auto_manage;
    if (Array.isArray(data.proxies)) state.proxies = data.proxies;
    if (data.matrix) state.matrix = data.matrix;
    if (data.matrix_stats) state.matrixStats = data.matrix_stats;
    if (Array.isArray(data.matrix_credentials)) state.matrixCredentials = data.matrix_credentials;
    state.accounts = data.accounts || [];
    state.poolKinds = data.pool_kinds || {};

    const visibleIds = new Set(state.accounts.map((a) => a.id));
    for (const id of Array.from(state.selectedIds)) {
      if (!visibleIds.has(id)) state.selectedIds.delete(id);
    }
    const mxIds = new Set(state.matrixCredentials.map((r) => r.id));
    for (const id of Array.from(state.selectedMatrixIds)) {
      if (!mxIds.has(id)) state.selectedMatrixIds.delete(id);
    }
    const motherProfs = new Set(state.mothers.map((m) => m.profile));
    for (const p of Array.from(state.selectedMothers)) {
      if (!motherProfs.has(p)) state.selectedMothers.delete(p);
    }

    const smsBadge = $("#smsBadge");
    if (smsBadge) {
      smsBadge.className = `pill ${data.sms_configured ? "ok" : "muted"}`;
      smsBadge.innerHTML = `<span class="dot"></span>${data.sms_configured ? "接码机已配" : "接码机未配"}`;
    }
    const sub2Badge = $("#sub2Badge");
    if (sub2Badge) {
      sub2Badge.className = `pill ${data.sub2_configured ? "ok" : "muted"}`;
      sub2Badge.innerHTML = `<span class="dot"></span>${data.sub2_configured ? "Sub2API 已配" : "Sub2API 未配"}`;
    }
    if (_rafRenderId) cancelAnimationFrame(_rafRenderId);
    _rafRenderId = requestAnimationFrame(() => {
      _rafRenderId = 0;
      renderMothers();
      renderMotherList();
      renderAutoManage();
      renderProxies();
      renderStats();
      renderMatrix();
      renderAccounts();
    });

    if (state.logsId && $("#logsModal") && !$("#logsModal").hidden) {
      api(`/api/accounts/${encodeURIComponent(state.logsId)}/logs`)
        .then((res) => {
          const pre = $("#logsPre");
          if (pre && state.logsId && !$("#logsModal").hidden) {
            pre.textContent = (res.logs || []).join("\n") || "暂无日志记录";
            pre.scrollTop = pre.scrollHeight;
          }
        })
        .catch(() => {});
    }
  }

  async function fetchState() {
    const q = new URLSearchParams({
      filter: state.filter,
      search: state.search,
      workspace: state.workspaceFilter || "",
    });
    const data = await api(`/api/state?${q.toString()}`);
    applyStatePayload(data);
  }

  function connectSSE() {
    if (state.sse) {
      try {
        state.sse.close();
      } catch (_) {}
      state.sse = null;
    }
    clearTimeout(state.reconnectTimer);
    const badge = $("#sseBadge");
    const q = new URLSearchParams({
      filter: state.filter,
      search: state.search,
      workspace: state.workspaceFilter || "",
    });
    const es = new EventSource(`/api/events?${q.toString()}`);
    state.sse = es;
    es.addEventListener("state", (ev) => {
      if (badge) {
        badge.className = "pill ok";
        badge.innerHTML = `<span class="dot"></span>实时连接`;
      }
      try {
        applyStatePayload(JSON.parse(ev.data));
      } catch (_) {}
    });
    es.addEventListener("ping", () => {
      if (badge) {
        badge.className = "pill ok";
        badge.innerHTML = `<span class="dot"></span>实时连接`;
      }
    });
    es.onerror = () => {
      try {
        es.close();
      } catch (_) {}
      state.reconnectTimer = setTimeout(() => {
        if (badge && (!state.sse || state.sse.readyState !== 1)) {
          badge.className = "pill warn";
          badge.innerHTML = `<span class="dot"></span>重连中`;
        }
        connectSSE();
      }, 600);
    };
  }

  function updateSelectionUI() {
    const cnt = state.selectedIds.size;
    const hint = $("#selectedHint");
    const delBtn = $("#btnDeleteSelected");
    const protBtn = $("#btnProtectSelected");
    const unprotBtn = $("#btnUnprotectSelected");
    if (hint) hint.hidden = cnt === 0;
    if ($("#selCountText")) $("#selCountText").textContent = String(cnt);
    if ($("#selectionActionBar")) $("#selectionActionBar").hidden = cnt === 0 || state.childView !== "accounts";
    if ($("#selBarCount")) $("#selBarCount").textContent = String(cnt);
    if (delBtn) delBtn.hidden = cnt === 0;
    if (protBtn) protBtn.hidden = cnt === 0;
    if (unprotBtn) unprotBtn.hidden = cnt === 0;
    if ($("#selCountDel")) $("#selCountDel").textContent = String(cnt);
    const allChk = $("#chkSelectAll");
    if (allChk) {
      const visible = state.accounts || [];
      allChk.checked = visible.length > 0 && visible.every((a) => state.selectedIds.has(a.id));
    }
  }

  function selectedOrFilteredIds() {
    if (state.selectedIds.size > 0) return Array.from(state.selectedIds);
    return [];
  }

  async function runBatch(mode) {
    const ids = selectedOrFilteredIds();
    const body = {
      mode,
      ids,
      filter: state.filter,
      target_mother: $("#targetMotherSelect")?.value || "auto",
      auto_sub2: Boolean($("#chkAutoSub2")?.checked),
      rebind_2fa: Boolean($("#chkAutoRebind2fa")?.checked),
      concurrency: Number($("#batchConcurrency")?.value || 3),
      retry_limit: Number($("#batchRetry")?.value ?? 2),
    };
    const res = await api("/api/tasks/start", { method: "POST", body });
    showToast(`已启动任务 [${mode}]，入队 ${res.queued ?? res.appended ?? 0} 个子号`);
    await fetchState();
  }

  async function openReveal(id) {
    state.revealId = id;
    const data = await api(`/api/accounts/${encodeURIComponent(id)}/reveal`, { method: "POST" });
    state.revealData = data;
    $("#revealTitle").textContent = `🔑 凭证素材与实时 2FA · ${data.email}`;
    $("#revealMaterialPre").textContent = [
      `邮箱: ${data.email}`,
      `密码: ${data.password || "-"}`,
      `当前 2FA: ${data.totp_secret || "-"}`,
      data.old_totp_secret ? `旧 2FA 备份: ${data.old_totp_secret}` : "",
      `Team 母号: ${data.team_profile || "-"} (${data.team_role || "-"})`,
      `Workspace ID: ${data.chatgpt_account_id || "-"}`,
      `账密2FA格式:\n${data.email}----${data.password}----${data.totp_secret}`,
    ]
      .filter(Boolean)
      .join("\n");
    $("#revealOAuthPre").textContent = data.auth_json
      ? JSON.stringify(data.auth_json, null, 2)
      : "暂无 Codex OAuth 凭证（可点击「拿 OAuth / 接码」）";
    updateTotpBox(data.totp_code, data.remaining_seconds);
    $("#revealModal").hidden = false;

    clearInterval(state.revealTimer);
    state.revealTimer = setInterval(async () => {
      if ($("#revealModal").hidden || !state.revealId) {
        clearInterval(state.revealTimer);
        return;
      }
      try {
        const t = await api(`/api/accounts/${encodeURIComponent(state.revealId)}/totp`, { method: "POST" });
        updateTotpBox(t.code, t.remaining_seconds);
      } catch (_) {}
    }, 1000);
  }

  function updateTotpBox(code, remain) {
    $("#revealTotpCode").textContent = code || "------";
    $("#revealTotpRemain").textContent = `剩余 ${remain || 0}s`;
    const pct = Math.max(0, Math.min(100, Math.round(((remain || 0) / 30) * 100)));
    $("#revealTotpBar").style.width = `${pct}%`;
  }

  function openMotherMembers(profile) {
    const m = (state.mothers || []).find((x) => x.profile === profile);
    if (!m) return;
    state.currentMotherProfile = profile;
    const protectedEmails = new Set([
      ...(state.mothers || []).filter((x) => x.protected).map((x) => (x.email || "").toLowerCase()),
      ...(state.accounts || []).filter((a) => a.is_protected).map((a) => (a.email || "").toLowerCase()),
    ].filter(Boolean));
    const wsShort = m.account_id ? String(m.account_id).slice(0, 8) : profile;
    $("#mMembersTitle").textContent = `👥 工作空间 ${wsShort} (${profile}) 成员与踢拉`;
    $("#mMembersSummary").textContent = `已用席位 ${m.seats_used || 0}/${m.seats_entitled || "?"} · 待接受邀请 ${m.pending_invites || 0}`;
    const members = m.members || [];
    const memberEmails = new Set(members.map((mem) => String(mem.email || "").toLowerCase()).filter(Boolean));
    const invSel = $("#mInvitePoolSelect");
    if (invSel) {
      const avail = (state.accounts || []).filter(
        (a) => a.email && !memberEmails.has(a.email.toLowerCase()) && (a.account_health || "healthy") === "healthy"
      );
      invSel.innerHTML =
        `<option value="">选择池内账号快速拉入 (${avail.length} 可选)...</option>` +
        avail.map((a) => `<option value="${esc(a.email)}">${esc(a.email)}</option>`).join("");
    }
    if ($("#mInviteEmailInput")) $("#mInviteEmailInput").value = "";

    const tbody = $("#mMembersTbody");
    const poolKinds = state.poolKinds || {};
    if (!members.length) {
      tbody.innerHTML = `<tr><td colspan="5" class="empty-cell">暂无成员数据，请先点击「同步」拉取在线席位</td></tr>`;
    } else {
      tbody.innerHTML = members
        .map((mem) => {
          const email = (mem.email || "").toLowerCase();
          const isProtected = protectedEmails.has(email);
          const role = mem.role || "";
          const pKind = poolKinds[email];
          const poolBadge =
            pKind === "worker"
              ? `<span class="tag good">🟢 在号池 · 产能号</span>`
              : pKind === "donor"
              ? `<span class="tag warn">🟠 在号池 · 中转号</span>`
              : pKind === "dead"
              ? `<span class="tag bad">🔴 在号池 · 废号</span>`
              : pKind
              ? `<span class="tag cyan">🟡 在号池 · 待探测</span>`
              : `<span class="tag" style="opacity:0.75">⚪ 不在号池 (外部)</span>`;
          return `
          <tr>
            <td><b>${esc(mem.email || mem.user_id)}</b><br><span class="muted-note">${esc(mem.name || mem.user_id || "")}</span></td>
            <td>${poolBadge}</td>
            <td>${role === "account-owner" ? `<span class="tag good">👑 account-owner</span>` : `<span class="tag warn">${esc(role)}</span>`}</td>
            <td>${isProtected ? `<span class="shield-badge">🛡️ 防踢保护</span>` : `<span class="tag">可踢出</span>`}</td>
            <td style="text-align:right">
              ${
                isProtected
                  ? `<button class="btn xs" disabled title="防踢保护锁定，禁止移除">已锁定</button>`
                  : `<button class="btn xs danger" data-kick-uid="${esc(mem.user_id || mem.id || mem.email)}">踢出空间</button>`
              }
            </td>
          </tr>`;
        })
        .join("");
    }
    const invites = m.invites || [];
    const pendBox = $("#mPendingInvitesBox");
    const pendList = $("#mPendingInvitesList");
    if (pendBox && pendList) {
      pendBox.hidden = invites.length === 0;
      pendList.innerHTML = invites
        .map((inv) => `<span class="tag warn">✉ ${esc(inv.email || inv.id || "")}</span>`)
        .join("");
    }
    $("#motherMembersModal").hidden = false;
  }

  async function openLogs(id) {
    const acc = (state.accounts || []).find((x) => x.id === id);
    if (!acc) return;
    state.logsId = id;
    $("#logsTitle").textContent = `📜 执行日志 · ${acc.email}`;
    $("#logsPre").textContent = "加载日志中...";
    $("#logsModal").hidden = false;
    try {
      const res = await api(`/api/accounts/${encodeURIComponent(id)}/logs`);
      if (state.logsId === id) {
        const pre = $("#logsPre");
        pre.textContent = (res.logs || []).join("\n") || "暂无日志记录";
        pre.scrollTop = pre.scrollHeight;
      }
    } catch (e) {
      $("#logsPre").textContent = `加载日志失败: ${e.message}`;
    }
  }

  async function generateExport() {
    const fmt = $("#expFormat").value;
    const scope = $("#expScope").value;
    let ids = [];
    let flt = "all";
    if (scope === "selected") {
      ids = Array.from(state.selectedIds);
      if (!ids.length) {
        showToast("尚未勾选任何子号，已自动切换为导出当前筛选", "err");
        flt = state.filter;
      }
    } else if (scope === "current") {
      flt = state.filter;
    } else {
      flt = scope;
    }
    const res = await api("/api/export/bundle", {
      method: "POST",
      body: { format: fmt, ids, filter: flt, mark_exported: false },
    });
    res._marked = false;
    state.exportBundle = res;
    $("#exportPreviewPre").textContent = res.content || "(无匹配的可导出数据)";
    $("#exportMetaInfo").textContent = `已生成 ${res.count} 条 · ${res.filename}`;
  }

  async function markExportBundleOnce() {
    const b = state.exportBundle;
    if (!b || b._marked || !$("#expMarkCount")?.checked) return;
    const ids = b.exported_ids || [];
    if (!ids.length) return;
    b._marked = true;
    await api("/api/export/mark", { method: "POST", body: { ids } });
    await fetchState();
  }

  async function loadSettings() {
    const res = await api("/api/settings");
    const s = res.settings || {};
    $("#cfgSmsBase").value = s.SMS_API_BASE || "";
    $("#cfgSmsAuth").value = s.SMS_AUTH_CODE || "";
    $("#cfgSmsMode").value = s.SMS_MODE || "auto_on_phone";
    $("#cfgSmsTimeout").value = s.SMS_TIMEOUT || 180;
    $("#cfgSub2Base").value = s.SUB2API_API_BASE || "";
    $("#cfgSub2Key").value = s.SUB2API_API_KEY || "";
    $("#cfgSub2Groups").value = s.SUB2_GROUP_IDS || "";
    $("#cfgSub2Conc").value = s.SUB2_CONCURRENCY || 3;
    $("#cfgSub2Prio").value = s.SUB2_PRIORITY || 50;
    $("#cfgSub2ProxyKey").value = s.SUB2API_PROXY_KEY || "";
    $("#cfgMotherProfiles").value = s.MOTHER_PROFILES || "";
    $("#cfgMaxConc").value = s.MAX_CONCURRENCY || 3;
    $("#cfgRetryLimit").value = s.RETRY_LIMIT ?? 2;
    $("#cfgApiToken").value = s.API_TOKEN || "";
    $("#cfgProxyPool").value = s.PROXY_POOL || "";

    if ($("#cfgAutoInterval")) $("#cfgAutoInterval").value = s.AUTO_MANAGE_INTERVAL || 120;
    if ($("#cfgAutoBatchLimit")) $("#cfgAutoBatchLimit").value = s.AUTO_CHILD_BATCH_LIMIT || 10;
    if ($("#cfgAutoHealInterval")) $("#cfgAutoHealInterval").value = s.AUTO_HEAL_INTERVAL || 1800;
    if ($("#cfgWebhookUrl")) $("#cfgWebhookUrl").value = s.WEBHOOK_URL || "";
    if ($("#cfgPorter5030Base")) $("#cfgPorter5030Base").value = s.PORTER_5030_BASE || "";
    if ($("#cfgFetcher5020Base")) $("#cfgFetcher5020Base").value = s.FETCHER_5020_BASE || "";
    if ($("#cfgRestockWatermark")) $("#cfgRestockWatermark").value = s.AUTO_RESTOCK_WATERMARK || 6;
    if ($("#cfgAutoMaxKick")) $("#cfgAutoMaxKick").value = s.AUTO_MAX_KICK_PER_CYCLE ?? 5;
    if ($("#cfgMaxWsPerAcc")) $("#cfgMaxWsPerAcc").value = s.MAX_WORKSPACES_PER_ACCOUNT ?? 0;
    if ($("#cfgOffpeakWindow")) $("#cfgOffpeakWindow").value = s.AUTO_OFFPEAK_WINDOW || "";
    if ($("#cfgDonorRetryHours")) $("#cfgDonorRetryHours").value = s.AUTO_DONOR_RETRY_HOURS || 24;
    if ($("#cfgAutoEnabled")) $("#cfgAutoEnabled").checked = Boolean(s.AUTO_MANAGE_ENABLED);
    if ($("#cfgAutoMotherSync")) $("#cfgAutoMotherSync").checked = s.AUTO_MOTHER_SYNC !== false;
    if ($("#cfgAutoPromote")) $("#cfgAutoPromote").checked = s.AUTO_PROMOTE_OWNERS !== false;
    if ($("#cfgAutoChildren")) $("#cfgAutoChildren").checked = s.AUTO_PROCESS_CHILDREN !== false;
    if ($("#cfgAutoSub2")) $("#cfgAutoSub2").checked = s.AUTO_PUSH_SUB2 !== false;
    if ($("#chkAutoSub2")) $("#chkAutoSub2").checked = s.AUTO_PUSH_SUB2 !== false;
    if ($("#cfgAutoDeleteDeadSub2")) $("#cfgAutoDeleteDeadSub2").checked = s.AUTO_DELETE_DEAD_SUB2 !== false;
    if ($("#cfgAutoSub2ReverseHeal")) $("#cfgAutoSub2ReverseHeal").checked = s.AUTO_SUB2_REVERSE_HEAL !== false;
    if ($("#cfgAutoClearStaleInvites")) $("#cfgAutoClearStaleInvites").checked = s.AUTO_CLEAR_STALE_INVITES !== false;
    if ($("#cfgAutoSync5030")) $("#cfgAutoSync5030").checked = s.AUTO_SYNC_5030 !== false;
    if ($("#cfgAutoRestock5020")) $("#cfgAutoRestock5020").checked = Boolean(s.AUTO_RESTOCK_5020);
    if ($("#cfgAutoDailyBackup")) $("#cfgAutoDailyBackup").checked = s.AUTO_DAILY_BACKUP !== false;
    if ($("#cfgAutoRetryDonor")) $("#cfgAutoRetryDonor").checked = Boolean(s.AUTO_RETRY_DONOR);
    if ($("#cfgAutoRotate7d")) $("#cfgAutoRotate7d").checked = Boolean(s.AUTO_ROTATE_EXHAUSTED_7D);
    if ($("#cfgAutoDailyDigest")) $("#cfgAutoDailyDigest").checked = s.AUTO_DAILY_DIGEST !== false;
    if ($("#cfgAutoConvergeImport")) $("#cfgAutoConvergeImport").checked = s.AUTO_CONVERGE_ON_IMPORT !== false;
    if ($("#cfgAutoMatrixMode")) $("#cfgAutoMatrixMode").checked = Boolean(s.AUTO_MATRIX_MODE);
    if ($("#cfgAutoCrossJoin")) $("#cfgAutoCrossJoin").checked = s.AUTO_CROSS_JOIN !== false;
    if ($("#cfgAutoRebind2fa")) $("#cfgAutoRebind2fa").checked = Boolean(s.AUTO_REBIND_2FA);
    if ($("#chkAutoRebind2fa")) $("#chkAutoRebind2fa").checked = Boolean(s.AUTO_REBIND_2FA);
    if ($("#cfgAutoKickQuota")) $("#cfgAutoKickQuota").checked = Boolean(s.AUTO_KICK_QUOTA);
    if (res.auto_manage) {
      state.autoManage = res.auto_manage;
      renderAutoManage();
    }

    const pc = res.proxy_chain || {};
    const cfg = pc.config || {};
    const st = pc.status || {};
    state.proxyChainStatus = st;
    if (Array.isArray(res.proxies)) state.proxies = res.proxies;
    $("#cfgChainFirstHop").value = cfg.first_hop || "http://127.0.0.1:7897";
    $("#cfgChainBasePort").value = cfg.base_port || 31300;
    $("#cfgChainUpstreams").value = (cfg.upstreams || []).join("\n");
    renderProxies();
  }

  function bindEvents() {
    // Tabs
    function switchTab(target) {
      $$(".tab").forEach((b) => b.classList.toggle("active", b.getAttribute("data-tab") === target));
      $$(".tab-panel").forEach((p) => p.classList.toggle("active", p.id === `tab-${target}`));
      if (target === "settings") loadSettings().catch((e) => showToast(e.message, "err"));
      if (target === "mothers") renderMotherList();
    }
    $$(".tab").forEach((btn) => {
      btn.addEventListener("click", () => switchTab(btn.getAttribute("data-tab")));
    });
    $("#btnGoMothersTab")?.addEventListener("click", () => switchTab("mothers"));
    $("#proxyBadge")?.addEventListener("click", () => switchTab("settings"));

    // Auto-manage topbar pill & manual trigger
    $("#autoManageBadge")?.addEventListener("click", async () => {
      try {
        const res = await api("/api/auto-manage/toggle", { method: "POST", body: {} });
        state.autoManage = res.auto_manage || {};
        renderAutoManage();
        if ($("#cfgAutoEnabled")) $("#cfgAutoEnabled").checked = Boolean(state.autoManage.enabled);
        showToast(state.autoManage.enabled ? "已开启后台自动管理巡检" : "已关闭后台自动管理巡检");
      } catch (e) {
        showToast(e.message, "err");
      }
    });
    $("#btnRunAutoOnce")?.addEventListener("click", async () => {
      try {
        const res = await api("/api/auto-manage/run", { method: "POST", body: {} });
        state.autoManage = res.auto_manage || {};
        renderAutoManage();
        showToast(res.busy ? "自动巡检正在运行中" : "已触发一次后台巡检");
      } catch (e) {
        showToast(e.message, "err");
      }
    });

    // Modals close & Escape shortcut
    function closeModalById(id) {
      const m = id ? $(`#${id}`) : null;
      if (!m) return;
      m.hidden = true;
      if (id === "revealModal") {
        clearInterval(state.revealTimer);
        state.revealId = null;
        state.revealData = null;
      } else if (id === "logsModal") {
        state.logsId = null;
      }
    }
    $$(".modal-close").forEach((btn) => {
      btn.addEventListener("click", () => closeModalById(btn.getAttribute("data-close")));
    });
    $$(".modal").forEach((m) => {
      m.addEventListener("click", (e) => {
        if (e.target === m) closeModalById(m.id);
      });
    });
    document.addEventListener("keydown", (e) => {
      if (e.key !== "Escape") return;
      const open = $$(".modal").filter((m) => !m.hidden);
      if (open.length) closeModalById(open[open.length - 1].id);
    });

    // Filter cards & pills
    $$(".stage-card, .stage-side-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        $$(".stage-card, .stage-side-btn").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        state.filter = btn.getAttribute("data-filter") || "all";
        state.childView = "accounts";
        $$(".cview-btn").forEach((b) => {
          b.classList.toggle("active", b.getAttribute("data-cview") === "accounts");
        });
        $$(".cat-btn").forEach((b) => {
          b.classList.toggle("active", (b.getAttribute("data-pool-filter") || "all") === state.filter);
        });
        if ($("#accountCategoryBar")) $("#accountCategoryBar").hidden = false;
        state.selectedIds.clear();
        renderMatrix();
        connectSSE();
        fetchState().catch(() => {});
      });
    });

    // Search & Workspace Filter
    let searchTimer = null;
    $("#searchInput")?.addEventListener("input", (e) => {
      state.search = e.target.value || "";
      clearTimeout(searchTimer);
      searchTimer = setTimeout(() => {
        connectSSE();
        fetchState().catch(() => {});
      }, 220);
    });
    $("#workspaceFilterSelect")?.addEventListener("change", (e) => {
      state.workspaceFilter = e.target.value || "";
      state.selectedIds.clear();
      connectSSE();
      fetchState().catch(() => {});
    });

    async function editWorkspaceAlias(wid) {
      const w = (state.workspaces || []).find((x) => x.account_id === wid) || {};
      const next = await uiPrompt(`设置工作空间 (${wid}) 的备注名（留空可清除）:`, w.alias || "", "工作空间备注");
      if (next === null) return;
      await api("/api/workspaces/meta", {
        method: "POST",
        body: { account_id: wid, alias: next.trim() },
      });
      showToast("空间备注已更新");
      await fetchState();
    }

    // Mothers / Workspaces sync & buttons
    $("#btnSyncMothers")?.addEventListener("click", async () => {
      try {
        showToast("正在按工作空间同步全部席位...");
        const res = await api("/api/mothers/sync", { method: "POST", body: { dedup_workspaces: true } });
        applyStatePayload({
          ...state,
          mothers: res.mothers,
          workspaces: res.workspaces || state.workspaces,
          workspace_stats: res.workspace_stats || state.workspaceStats,
        });
        if (res.errors && res.errors.length) {
          showToast(`部分空间同步失败: ${res.errors.join("; ")}`, "err");
        } else {
          showToast("全部工作空间席位已同步");
        }
      } catch (e) {
        showToast(e.message, "err");
      }
    });

    function openEmptyMotherModal() {
      $("#mCfgProfile").value = "";
      $("#mCfgEmail").value = "";
      $("#mCfgAccountId").value = "";
      if ($("#mCfgWsAlias")) $("#mCfgWsAlias").value = "";
      $("#mCfgAuth").value = "";
      $("#mCfgSess").value = "";
      $("#motherConfigModal").hidden = false;
    }
    $("#btnOpenMotherModal")?.addEventListener("click", openEmptyMotherModal);
    $("#btnOpenMotherModal2")?.addEventListener("click", openEmptyMotherModal);

    $("#btnOpenMotherBatchImport")?.addEventListener("click", () => {
      $("#motherImportTextarea").value = "";
      $("#motherBatchImportModal").hidden = false;
    });

    $("#btnDoImportMothers")?.addEventListener("click", async () => {
      const text = ($("#motherImportTextarea").value || "").trim();
      if (!text) return showToast("请粘贴母号列表", "err");
      try {
        const res = await api("/api/mothers/import", {
          method: "POST",
          body: {
            text,
            protected: Boolean($("#mImportProtected")?.checked),
            enabled: true,
          },
        });
        $("#motherBatchImportModal").hidden = true;
        showToast(`母号导入完成：新增 ${res.added || 0} · 更新 ${res.updated || 0} · 跳过 ${res.skipped || 0}`);
        await fetchState();
        if ($("#mImportAutoLogin")?.checked && (res.profiles || []).length > 0) {
          showToast(`正在登录/同步刚导入的 ${res.profiles.length} 个母号...`);
          const br = await api("/api/mothers/batch", {
            method: "POST",
            body: { action: "login_or_refresh", profiles: res.profiles },
          });
          showToast(`母号登录/同步完成 (${br.processed || 0})`, (br.errors || []).length ? "err" : "ok");
          await fetchState();
        }
      } catch (e) {
        showToast(e.message, "err");
      }
    });

    $("#btnSaveMother")?.addEventListener("click", async () => {
      try {
        await api("/api/mothers/save", {
          method: "POST",
          body: {
            profile: $("#mCfgProfile").value.trim(),
            email: $("#mCfgEmail").value.trim(),
            account_id: $("#mCfgAccountId").value.trim(),
            workspace_alias: $("#mCfgWsAlias") ? $("#mCfgWsAlias").value.trim() : undefined,
            authorization: $("#mCfgAuth").value.trim(),
            session_token: $("#mCfgSess").value.trim(),
            enabled: true,
          },
        });
        $("#motherConfigModal").hidden = true;
        showToast("母号与空间配置已保存");
        await fetchState();
      } catch (e) {
        showToast(e.message, "err");
      }
    });

    async function handleMotherRowAction(act, prof) {
      if (act === "sync") {
        await api("/api/mothers/sync", { method: "POST", body: { profile: prof } });
        showToast(`母号 ${prof} 席位已同步`);
        await fetchState();
      } else if (act === "promote-all") {
        const r = await api(`/api/mothers/${encodeURIComponent(prof)}/promote-all`, { method: "POST" });
        showToast(`母号 ${prof} 已全员升为 Owner (本次提升 ${r.promoted || 0} 人)`);
        await fetchState();
      } else if (act === "refresh") {
        const r = await api(`/api/mothers/${encodeURIComponent(prof)}/refresh-token`, { method: "POST" });
        showToast(`母号 ${prof} Token 已通过 ${r.method || "session"} 刷新`);
        await fetchState();
      } else if (act === "members") {
        openMotherMembers(prof);
      } else if (act === "edit") {
        const m = (state.mothers || []).find((x) => x.profile === prof) || {};
        $("#mCfgProfile").value = prof || "";
        $("#mCfgEmail").value = m.email || "";
        $("#mCfgAccountId").value = m.account_id || "";
        if ($("#mCfgWsAlias")) $("#mCfgWsAlias").value = m.workspace_alias || "";
        $("#mCfgAuth").value = "";
        $("#mCfgSess").value = "";
        $("#motherConfigModal").hidden = false;
      } else if (act === "delete") {
        if (!(await uiConfirm(`确认删除非保护母号 ${prof} 吗？`, "删除空间入口", true))) return;
        const r = await api("/api/mothers/batch", {
          method: "POST",
          body: { action: "delete", profiles: [prof] },
        });
        if ((r.deleted || []).length) showToast(`已删除母号 ${prof}`);
        else showToast(`母号 ${prof} 受保护，未删除`, "err");
        await fetchState();
      }
    }

    $("#mothersGrid")?.addEventListener("click", async (e) => {
      const aliasBtn = e.target.closest("[data-ws-alias-edit]");
      if (aliasBtn) {
        e.stopPropagation();
        try {
          await editWorkspaceAlias(aliasBtn.getAttribute("data-ws-alias-edit"));
        } catch (err) {
          showToast(err.message, "err");
        }
        return;
      }
      const btn = e.target.closest("[data-m-act]");
      if (btn) {
        e.stopPropagation();
        try {
          await handleMotherRowAction(btn.getAttribute("data-m-act"), btn.getAttribute("data-m-prof"));
        } catch (err) {
          showToast(err.message, "err");
        }
        return;
      }
      const card = e.target.closest("[data-ws-pick]");
      if (card) {
        const wid = card.getAttribute("data-ws-pick") || "";
        if (!wid) return;
        state.workspaceFilter = state.workspaceFilter === wid ? "" : wid;
        state.selectedIds.clear();
        connectSSE();
        fetchState().catch(() => {});
      }
    });

    // Mother / Workspace view toggle, filters, search, selection & batch actions
    $$(".mview-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        $$(".mview-btn").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        state.motherView = btn.getAttribute("data-mview") || "grouped";
        renderMotherList();
      });
    });

    $("#workspacesGroupWrap")?.addEventListener("change", (e) => {
      const grpChk = e.target.closest(".ws-group-chk");
      if (grpChk) {
        const profs = (grpChk.getAttribute("data-ws-profs") || "").split(",").filter(Boolean);
        for (const p of profs) {
          if (grpChk.checked) state.selectedMothers.add(p);
          else state.selectedMothers.delete(p);
        }
        renderMotherList();
        return;
      }
      const rowChk = e.target.closest(".row-m-chk");
      if (rowChk) {
        if (rowChk.checked) state.selectedMothers.add(rowChk.value);
        else state.selectedMothers.delete(rowChk.value);
        renderMotherList();
      }
    });

    $("#workspacesGroupWrap")?.addEventListener("click", async (e) => {
      const aliasBtn = e.target.closest("[data-ws-alias-edit]");
      if (aliasBtn) {
        try {
          await editWorkspaceAlias(aliasBtn.getAttribute("data-ws-alias-edit"));
        } catch (err) {
          showToast(err.message, "err");
        }
        return;
      }
      const fltBtn = e.target.closest("[data-ws-filter-btn]");
      if (fltBtn) {
        state.workspaceFilter = fltBtn.getAttribute("data-ws-filter-btn") || "";
        state.selectedIds.clear();
        switchTab("workbench");
        connectSSE();
        fetchState().catch(() => {});
        return;
      }
      const btn = e.target.closest("[data-mrow-act]");
      if (!btn) return;
      try {
        await handleMotherRowAction(btn.getAttribute("data-mrow-act"), btn.getAttribute("data-m-prof"));
      } catch (err) {
        showToast(err.message, "err");
      }
    });

    // Mother List filters, search, selection & batch actions
    $$(".m-filter").forEach((btn) => {
      btn.addEventListener("click", () => {
        $$(".m-filter").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        state.motherFilter = btn.getAttribute("data-m-filter") || "all";
        renderMotherList();
      });
    });

    $("#motherSearchInput")?.addEventListener("input", (e) => {
      state.motherSearch = e.target.value || "";
      renderMotherList();
    });

    $("#chkSelectAllMothers")?.addEventListener("change", (e) => {
      const checked = e.target.checked;
      for (const m of filterMothersList(state.mothers)) {
        if (checked) state.selectedMothers.add(m.profile);
        else state.selectedMothers.delete(m.profile);
      }
      renderMotherList();
    });

    $("#mothersTbody")?.addEventListener("change", (e) => {
      const chk = e.target.closest(".row-m-chk");
      if (!chk) return;
      const prof = chk.value;
      if (chk.checked) state.selectedMothers.add(prof);
      else state.selectedMothers.delete(prof);
      renderMotherList();
    });

    $("#mothersTbody")?.addEventListener("click", async (e) => {
      const btn = e.target.closest("[data-mrow-act]");
      if (!btn) return;
      try {
        await handleMotherRowAction(btn.getAttribute("data-mrow-act"), btn.getAttribute("data-m-prof"));
      } catch (err) {
        showToast(err.message, "err");
      }
    });

    $$("[data-mbatch]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const action = btn.getAttribute("data-mbatch");
        const selected = Array.from(state.selectedMothers);
        const filteredProfs = filterMothersList(state.mothers).map((m) => m.profile);
        const target = selected.length ? selected : filteredProfs;
        if (!target.length) return showToast("当前列表没有可操作的母号", "err");
        if (["enable", "disable", "protect", "unprotect", "delete"].includes(action) && !selected.length) {
          return showToast("请先勾选要操作的母号", "err");
        }
        if (
          action === "delete" &&
          !(await uiConfirm(`确认删除选中的非保护母号？（受保护母号会自动跳过，共选中 ${target.length} 个）`, "批量删除入口", true))
        ) {
          return;
        }
        try {
          showToast(`正在批量执行母号操作 (${action}, ${target.length} 个)...`);
          const res = await api("/api/mothers/batch", {
            method: "POST",
            body: { action, profiles: target },
          });
          if (action === "delete") {
            const skipN = (res.skipped_protected || []).length;
            showToast(`已删除 ${(res.deleted || []).length} 个母号${skipN ? `，跳过受保护 ${skipN} 个` : ""}`);
          } else {
            const errs = res.errors || [];
            showToast(`母号批量操作完成 (${res.processed || 0})${errs.length ? `，异常 ${errs.length} 个` : ""}`, errs.length ? "err" : "ok");
          }
          await fetchState();
        } catch (err) {
          showToast(err.message, "err");
        }
      });
    });

    $("#mMembersTbody")?.addEventListener("click", async (e) => {
      const btn = e.target.closest("[data-kick-uid]");
      if (!btn || !state.currentMotherProfile || btn.disabled) return;
      const uid = btn.getAttribute("data-kick-uid");
      if (btn.dataset.confirming !== "1") {
        btn.dataset.confirming = "1";
        btn.textContent = "确认踢出?";
        showToast("请在 5 秒内再次点击「确认踢出?」执行移除");
        setTimeout(() => {
          if (btn.dataset.confirming === "1" && !btn.disabled) {
            btn.dataset.confirming = "";
            btn.textContent = "踢出空间";
          }
        }, 5000);
        return;
      }
      btn.dataset.confirming = "";
      btn.disabled = true;
      btn.textContent = "踢出中...";
      showToast(`正在从空间踢出成员...`);
      try {
        await api(`/api/mothers/${encodeURIComponent(state.currentMotherProfile)}/kick`, {
          method: "POST",
          body: { target: uid },
        });
        showToast("已成功踢出该成员");
        await fetchState();
        openMotherMembers(state.currentMotherProfile);
      } catch (err) {
        btn.disabled = false;
        btn.textContent = "踢出空间";
        showToast(err.message, "err");
      }
    });

    $("#btnModalPromoteAll")?.addEventListener("click", async () => {
      if (!state.currentMotherProfile) return;
      try {
        const r = await api(`/api/mothers/${encodeURIComponent(state.currentMotherProfile)}/promote-all`, { method: "POST" });
        showToast(`已全员升为 Owner (本次提升 ${r.promoted || 0} 人)`);
        await fetchState();
        openMotherMembers(state.currentMotherProfile);
      } catch (err) {
        showToast(err.message, "err");
      }
    });

    $("#mInvitePoolSelect")?.addEventListener("change", (e) => {
      if (e.target.value && $("#mInviteEmailInput")) {
        $("#mInviteEmailInput").value = e.target.value;
      }
    });

    $("#btnModalInviteMember")?.addEventListener("click", async (e) => {
      if (!state.currentMotherProfile) return;
      const email = ($("#mInviteEmailInput")?.value || $("#mInvitePoolSelect")?.value || "").trim();
      if (!email || !email.includes("@")) return showToast("请选择池内账号或输入有效邮箱", "err");
      const btn = e.currentTarget;
      btn.disabled = true;
      try {
        showToast(`正在拉入 ${email} 到空间...`);
        const r = await api(`/api/mothers/${encodeURIComponent(state.currentMotherProfile)}/invite`, {
          method: "POST",
          body: { email, auto_accept: true },
        });
        const modeTxt =
          r.mode === "joined_owner"
            ? `已自动接邀请并升为 Owner`
            : r.mode === "already_member"
            ? `该账号已在空间内`
            : `已发送邀请邮件（等待接受）`;
        showToast(`${email}: ${modeTxt}`);
        await fetchState();
        openMotherMembers(state.currentMotherProfile);
      } catch (err) {
        showToast(err.message, "err");
      } finally {
        btn.disabled = false;
      }
    });

    $("#btnModalClearInvites")?.addEventListener("click", async (e) => {
      if (!state.currentMotherProfile) return;
      if (!(await uiConfirm("确认撤销该工作空间内所有待接受邀请（Pending Invites）以释放空余席位？", "清理待接邀请", true))) return;
      const btn = e.currentTarget;
      btn.disabled = true;
      try {
        const r = await api(`/api/mothers/${encodeURIComponent(state.currentMotherProfile)}/clear-invites`, {
          method: "POST",
          body: {},
        });
        showToast(`已撤销 ${r.revoked || 0} 条待接邀请${r.errors?.length ? `（部分失败: ${r.errors[0]}）` : ""}`);
        await fetchState();
        openMotherMembers(state.currentMotherProfile);
      } catch (err) {
        showToast(err.message, "err");
      } finally {
        btn.disabled = false;
      }
    });

    // Import child accounts
    $("#btnOpenImportModal")?.addEventListener("click", () => {
      $("#importModal").hidden = false;
    });
    $("#btnDoImport")?.addEventListener("click", async (e) => {
      const btn = e.currentTarget;
      btn.disabled = true;
      try {
        const res = await api("/api/accounts/import", {
          method: "POST",
          body: {
            text: $("#importTextarea").value,
            target_mother: $("#importTargetMother").value || "auto",
            overwrite_secrets: Boolean($("#importOverwrite").checked),
          },
        });
        $("#importModal").hidden = true;
        $("#importTextarea").value = "";
        showToast(`导入完成: 新增 ${res.added}, 更新 ${res.updated}, 跳过 ${res.skipped}`);
        await fetchState();
      } catch (err) {
        showToast(err.message, "err");
      } finally {
        btn.disabled = false;
      }
    });

    // Batch actions
    $("#btnRunPipeline")?.addEventListener("click", () => runBatch("pipeline").catch((e) => showToast(e.message, "err")));
    $("#btnStepRebind")?.addEventListener("click", () => runBatch("rebind").catch((e) => showToast(e.message, "err")));
    $("#btnStepSms")?.addEventListener("click", () => runBatch("sms").catch((e) => showToast(e.message, "err")));
    $("#btnStepJoin")?.addEventListener("click", () => runBatch("join_team").catch((e) => showToast(e.message, "err")));
    $("#btnStepQuota")?.addEventListener("click", () => runBatch("quota").catch((e) => showToast(e.message, "err")));
    async function pushAccountIdsToSub2(accountIds = []) {
      let credIds = [];
      if (accountIds.length > 0) {
        const picked = new Set(accountIds);
        for (const a of state.accounts || []) {
          if (!picked.has(a.id)) continue;
          for (const c of a.seat_creds || []) {
            if (c.seat_status !== "kicked" && c.has_oauth) credIds.push(c.id);
          }
        }
        if (!credIds.length) {
          return showToast("所选账号暂无可推送的付费空间 OAuth 凭证", "err");
        }
      }
      showToast(credIds.length ? `正在推送已选账号的 ${credIds.length} 份空间凭证到 Sub2API...` : "正在推送全部付费空间 Codex 凭证到 Sub2API...");
      const r = await api("/api/matrix/push-sub2", {
        method: "POST",
        body: { ids: credIds, workspace_id: state.workspaceFilter || "" },
      });
      showToast(
        `已推送 ${r.pushed || 0}/${r.total || 0} 份 Codex 凭证到 Sub2API${(r.errors || []).length ? `（失败 ${r.errors.length}）` : ""}`,
        (r.errors || []).length ? "err" : "ok"
      );
      await fetchState();
    }

    $("#btnStepSub2")?.addEventListener("click", () => {
      pushAccountIdsToSub2(Array.from(state.selectedIds)).catch((e) => showToast(e.message, "err"));
    });
    $("#btnStopBatch")?.addEventListener("click", async () => {
      await api("/api/tasks/stop", { method: "POST" });
      showToast("已发送停止信号");
    });

    $("#btnProtectSelected")?.addEventListener("click", async () => {
      const ids = Array.from(state.selectedIds);
      if (!ids.length) return;
      try {
        const res = await api("/api/accounts/protect", { method: "POST", body: { ids, protected: true } });
        showToast(`已锁定防踢保护 ${res.updated || 0} 个账号`);
        await fetchState();
      } catch (err) {
        showToast(err.message, "err");
      }
    });
    $("#btnUnprotectSelected")?.addEventListener("click", async () => {
      const ids = Array.from(state.selectedIds);
      if (!ids.length) return;
      try {
        const res = await api("/api/accounts/protect", { method: "POST", body: { ids, protected: false } });
        showToast(`已解除防踢锁定 ${res.updated || 0} 个账号`);
        await fetchState();
      } catch (err) {
        showToast(err.message, "err");
      }
    });

    $("#btnDeleteSelected")?.addEventListener("click", async () => {
      const ids = Array.from(state.selectedIds);
      if (!ids.length || !(await uiConfirm(`确定删除选中的 ${ids.length} 个子号吗？`, "批量删除账号", true))) return;
      try {
        const res = await api("/api/accounts/delete", { method: "POST", body: { ids } });
        state.selectedIds.clear();
        const extra = res.skipped_running ? `（跳过 ${res.skipped_running} 个运行中账号）` : "";
        showToast(`已删除 ${res.deleted || 0} 个子号${extra}`);
        await fetchState();
      } catch (err) {
        showToast(err.message, "err");
      }
    });

    // Table select all & row clicks
    $("#chkSelectAll")?.addEventListener("change", (e) => {
      const on = Boolean(e.target.checked);
      (state.accounts || []).forEach((a) => {
        if (on) state.selectedIds.add(a.id);
        else state.selectedIds.delete(a.id);
      });
      renderAccounts();
    });

    $("#accountsTbody")?.addEventListener("change", (e) => {
      if (e.target.classList.contains("row-chk")) {
        const id = e.target.getAttribute("data-id");
        if (e.target.checked) state.selectedIds.add(id);
        else state.selectedIds.delete(id);
        updateSelectionUI();
      }
    });

    document.addEventListener("click", (e) => {
      if (!e.target.closest(".row-actions")) {
        if (state.openMoreId) {
          state.openMoreId = null;
          renderAccounts();
        }
      }
    });

    $("#accountsTbody")?.addEventListener("click", async (e) => {
      const btn = e.target.closest("[data-act]");
      if (!btn) return;
      const act = btn.getAttribute("data-act");
      const id = btn.getAttribute("data-id");
      try {
        if (act === "copy-email") {
          await copyText(btn.getAttribute("data-email"), "邮箱");
        } else if (act === "quota-cred") {
          const credId = btn.getAttribute("data-cred-id");
          if (!credId) return;
          btn.disabled = true;
          const oldTxt = btn.textContent;
          btn.textContent = "测中...";
          try {
            const r = await api("/api/matrix/run", {
              method: "POST",
              body: { mode: "quota", ids: [credId], concurrency: 1 },
            });
            if (r.busy) showToast("引擎正在运行中，请稍后再试", "err");
            else showToast("已启动该空间单测额度");
            await fetchState();
          } finally {
            btn.disabled = false;
            btn.textContent = oldTxt;
          }
        } else if (act === "more") {
          state.openMoreId = state.openMoreId === id ? null : id;
          renderAccounts();
        } else if (act === "reveal") {
          await openReveal(id);
        } else if (act === "logs") {
          openLogs(id);
        } else if (act === "note") {
          const cur = (state.accounts.find((x) => x.id === id) || {}).note || "";
          const next = await uiPrompt("输入子号备注（留空清除）:", cur, "编辑账号备注");
          if (next !== null) {
            await api(`/api/accounts/${encodeURIComponent(id)}/note`, { method: "POST", body: { note: next } });
            await fetchState();
          }
        } else if (act === "set-mother") {
          state.openMoreId = null;
          const acc = state.accounts.find((x) => x.id === id) || {};
          const choices = ["auto", ...(state.mothers || []).map((m) => m.profile)].join(" / ");
          const next = await uiPrompt(`指定目标母号 (${choices}):`, acc.target_mother || "auto", "指定目标入口");
          if (next !== null && next.trim()) {
            await api(`/api/accounts/${encodeURIComponent(id)}/mother`, { method: "POST", body: { target_mother: next.trim() } });
            showToast(`已指定目标母号: ${next.trim()}`);
            await fetchState();
          }
        } else if (act === "toggle-protect") {
          state.openMoreId = null;
          const prot = btn.getAttribute("data-prot") === "1";
          await api("/api/accounts/protect", { method: "POST", body: { ids: [id], protected: prot } });
          showToast(prot ? "已锁定防踢保护（不会自动踢出）" : "已解除防踢保护");
          await fetchState();
        } else if (act === "kick-seats") {
          state.openMoreId = null;
          if (!(await uiConfirm("确认将此账号从所有所属 Team 工作空间踢出？（不会移除受防踢保护账号）", "踢出空间席位", true))) return;
          const r = await api("/api/accounts/kick-abnormal", { method: "POST", body: { ids: [id] } });
          showToast(`已踢出 ${r.kicked || 0} 个席位${r.errors?.length ? `（部分失败: ${r.errors[0]}）` : ""}`);
          await fetchState();
        } else if (act === "delete-one") {
          state.openMoreId = null;
          if (!(await uiConfirm("确认删除该账号？", "删除账号", true))) return;
          await api("/api/accounts/delete", { method: "POST", body: { ids: [id] } });
          state.selectedIds.delete(id);
          await fetchState();
        } else if (act === "single-sub2") {
          state.openMoreId = null;
          await pushAccountIdsToSub2([id]);
        } else if (act && act.startsWith("single-")) {
          state.openMoreId = null;
          const modeMap = {
            "single-pipeline": "pipeline",
            "single-rebind": "rebind",
            "single-sms": "sms",
            "single-join": "join_team",
            "single-quota": "quota",
            "single-sub2": "push_sub2",
          };
          const mode = modeMap[act];
          if (mode === "quota") {
            const acc = state.accounts.find((x) => x.id === id);
            const credIds = ((acc && acc.seat_creds) || []).filter((c) => c.seat_status !== "kicked").map((c) => c.id);
            if (credIds.length > 0) {
              await api("/api/matrix/run", { method: "POST", body: { mode: "quota", ids: credIds } });
              showToast(`已启动多空间额度检测 (${credIds.length} 个席位)`);
              await fetchState();
              return;
            }
          }
          if (mode) {
            await api(`/api/tasks/single/${encodeURIComponent(id)}`, {
              method: "POST",
              body: {
                mode,
                target_mother: $("#targetMotherSelect")?.value || "",
                auto_sub2: Boolean($("#chkAutoSub2")?.checked),
                rebind_2fa: Boolean($("#chkAutoRebind2fa")?.checked),
              },
            });
            showToast(`已启动单号任务 [${mode}]`);
            await fetchState();
          }
        }
      } catch (err) {
        showToast(err.message, "err");
      }
    });

    // Reveal modal copy buttons
    $("#btnCopyTotpCode")?.addEventListener("click", () => copyText($("#revealTotpCode").textContent, "2FA 验证码"));
    $("#btnCopyLine")?.addEventListener("click", () => {
      const d = state.revealData;
      if (d) copyText(`${d.email}----${d.password}----${d.totp_secret}`, "账密2FA");
    });
    $("#btnCopyAuthJson")?.addEventListener("click", () => {
      const d = state.revealData;
      if (d?.auth_json) copyText(JSON.stringify(d.auth_json, null, 2), "Codex auth.json");
      else showToast("该子号尚无 Codex OAuth 凭证", "err");
    });
    $("#btnCopySub2Json")?.addEventListener("click", () => {
      const d = state.revealData;
      if (d?.sub2api_json) copyText(JSON.stringify(d.sub2api_json, null, 2), "Sub2API JSON");
      else showToast("需要同时具备 access_token 与 refresh_token", "err");
    });
    $("#btnCopyRt")?.addEventListener("click", () => {
      const d = state.revealData;
      if (d?.refresh_token) copyText(d.refresh_token, "refresh_token");
      else showToast("暂无 refresh_token", "err");
    });
    $("#btnDownloadSingleAuth")?.addEventListener("click", () => {
      const d = state.revealData;
      if (!d?.auth_json) return showToast("暂无 auth.json 可下载", "err");
      const blob = new Blob([JSON.stringify(d.auth_json, null, 2)], { type: "application/json" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `${d.email}-auth.json`;
      a.click();
      setTimeout(() => URL.revokeObjectURL(url), 5000);
    });

    // Export modal
    let matPanelItems = [];

    function filteredMatItems() {
      const q = String($("#matPanelSearch")?.value || "").trim().toLowerCase();
      if (!q) return matPanelItems;
      return matPanelItems.filter(
        (it) =>
          String(it.email || "").toLowerCase().includes(q) ||
          String(it.team_account_id || "").toLowerCase().includes(q) ||
          String(it.account_kind || "").toLowerCase().includes(q)
      );
    }

    function renderMaterialsPanel() {
      const items = filteredMatItems();
      const tbody = $("#matPanelTbody");
      const ta = $("#matPanelTextarea");
      const cntEl = $("#matPanelCount");
      if (cntEl) cntEl.textContent = `共 ${items.length} 条素材（完整账密2FA ${items.filter((x) => x.has_material).length} 条）`;
      if (ta) ta.value = items.map((x) => x.line).join("\n");
      if (!tbody) return;
      if (!items.length) {
        tbody.innerHTML = `<tr><td colspan="4" class="empty-cell">当前条件下暂无账号素材</td></tr>`;
        return;
      }
      const kindMap = { worker: "🟢 产能号", donor: "🟠 中转号", pending: "🟡 待探测", dead: "🔴 废号" };
      tbody.innerHTML = items
        .map(
          (it, idx) => `
        <tr>
          <td>
            <div style="font-weight:600;font-size:12.5px">${esc(it.email)}</div>
            <div class="muted-note" style="font-size:11px">${kindMap[it.account_kind] || it.account_kind}${it.team_account_id ? ` · ${esc(it.team_account_id.slice(0, 8))}` : ""}</div>
          </td>
          <td><code style="font-size:11.5px;user-select:all">${esc(it.password || "-")}</code></td>
          <td><code style="font-size:11.5px;user-select:all">${esc(it.totp_secret || "-")}</code></td>
          <td style="text-align:right;white-space:nowrap">
            <button class="btn xs cyan" data-mat-copy="line" data-mat-idx="${idx}" title="复制 邮箱----密码----2FA">复制3段</button>
            <button class="btn xs ghost" data-mat-copy="pw" data-mat-idx="${idx}" title="复制密码">密码</button>
            <button class="btn xs ghost" data-mat-copy="totp" data-mat-idx="${idx}" title="复制 2FA 密钥">2FA</button>
          </td>
        </tr>`
        )
        .join("");
    }

    async function loadMaterialsPanel(scopeOverride = null) {
      const sel = $("#matPanelScope");
      if (scopeOverride && sel) sel.value = scopeOverride;
      const scope = sel ? sel.value : "all";
      const ids = scope === "selected" ? Array.from(state.selectedIds || []) : [];
      if (scope === "selected" && !ids.length) {
        matPanelItems = [];
        renderMaterialsPanel();
        return;
      }
      try {
        const res = await api("/api/accounts/materials", {
          method: "POST",
          body: {
            filter: scope === "selected" ? "all" : scope,
            workspace_id: scope === "selected" ? "" : state.workspaceFilter || "",
            ids,
          },
        });
        matPanelItems = res.items || [];
        renderMaterialsPanel();
      } catch (err) {
        showToast(err.message, "err");
      }
    }

    async function openMaterialsPreview(explicitIds = null) {
      const hasSel = (explicitIds !== null ? explicitIds : Array.from(state.selectedIds || [])).length > 0;
      const initScope = hasSel ? "selected" : ["worker", "donor", "pending", "dead"].includes(state.filter) ? state.filter : "all";
      if ($("#matPanelSearch")) $("#matPanelSearch").value = "";
      $("#materialsModal").hidden = false;
      await loadMaterialsPanel(initScope);
    }

    $("#matPanelScope")?.addEventListener("change", () => loadMaterialsPanel());
    $("#matPanelSearch")?.addEventListener("input", () => renderMaterialsPanel());
    $("#matPanelTbody")?.addEventListener("click", async (e) => {
      const btn = e.target.closest("[data-mat-copy]");
      if (!btn) return;
      const it = filteredMatItems()[Number(btn.getAttribute("data-mat-idx"))];
      if (!it) return;
      const kind = btn.getAttribute("data-mat-copy");
      if (kind === "line") await copyText(it.line, "账密2FA");
      else if (kind === "pw") await copyText(it.password || "", "密码");
      else if (kind === "totp") await copyText(it.totp_secret || "", "2FA 密钥");
    });

    $("#btnMatCopyAll")?.addEventListener("click", async () => {
      const txt = $("#matPanelTextarea")?.value || "";
      if (!txt.trim()) return showToast("当前没有可复制的素材", "err");
      await copyText(txt, `全部 ${filteredMatItems().length} 条账号素材`);
    });

    $("#btnMatDownloadTxt")?.addEventListener("click", () => {
      const items = filteredMatItems();
      const txt = items.map((x) => x.line).join("\n");
      if (!txt.trim()) return showToast("当前没有可导出的素材", "err");
      const blob = new Blob([txt], { type: "text/plain; charset=utf-8" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `accounts-2fa-${items.length}.txt`;
      a.click();
      setTimeout(() => URL.revokeObjectURL(url), 5000);
      showToast(`已下载 ${items.length} 条素材 TXT`);
    });

    $("#btnMatDownloadCsv")?.addEventListener("click", () => {
      const items = filteredMatItems();
      if (!items.length) return showToast("当前没有可导出的素材", "err");
      const csvEsc = (v) => `"${String(v ?? "").replace(/"/g, '""')}"`;
      const lines = [
        "email,password,totp_secret,account_kind,workspace_id",
        ...items.map((x) => [x.email, x.password, x.totp_secret, x.account_kind, x.team_account_id].map(csvEsc).join(",")),
      ];
      const blob = new Blob(["\uFEFF" + lines.join("\n")], { type: "text/csv; charset=utf-8" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `accounts-materials-${items.length}.csv`;
      a.click();
      setTimeout(() => URL.revokeObjectURL(url), 5000);
      showToast(`已导出 ${items.length} 条素材 CSV`);
    });

    async function quickExportMaterials(explicitIds = null) {
      const ids = explicitIds !== null ? explicitIds : Array.from(state.selectedIds || []);
      try {
        const res = await api("/api/export/bundle", {
          method: "POST",
          body: {
            format: "credentials",
            filter: state.filter || "all",
            workspace_id: state.workspaceFilter || "",
            ids,
            mark_exported: false,
          },
        });
        if (!res.content || !res.count) {
          return showToast("当前筛选下暂无可导出的账号素材", "err");
        }
        const blob = new Blob([res.content], { type: res.mime || "text/plain; charset=utf-8" });
        const url = URL.createObjectURL(blob);
        const a = document.createElement("a");
        a.href = url;
        a.download = res.filename || `accounts-2fa-${res.count}.txt`;
        a.click();
        setTimeout(() => URL.revokeObjectURL(url), 5000);
        try {
          await navigator.clipboard.writeText(res.content);
          showToast(`已导出 ${res.count} 条账号素材（已下载文件并复制到剪贴板）`);
        } catch (_) {
          showToast(`已下载 ${res.count} 条账号素材文件 (${a.download})`);
        }
      } catch (err) {
        showToast(err.message, "err");
      }
    }

    $("#btnViewMaterials")?.addEventListener("click", () => openMaterialsPreview(null));
    $("#btnQuickExportMaterials")?.addEventListener("click", () => quickExportMaterials(null));
    $("#btnSelExportMaterials")?.addEventListener("click", () => {
      const ids = Array.from(state.selectedIds || []);
      if (!ids.length) return showToast("请先勾选账号", "err");
      quickExportMaterials(ids);
    });

    $("#btnOpenExportModal")?.addEventListener("click", () => {
      if (state.selectedIds.size > 0) $("#expScope").value = "selected";
      $("#exportModal").hidden = false;
      generateExport().catch((e) => showToast(e.message, "err"));
    });
    $("#btnGenerateExport")?.addEventListener("click", () => generateExport().catch((e) => showToast(e.message, "err")));
    $("#btnCopyExport")?.addEventListener("click", async () => {
      const b = state.exportBundle;
      if (!b || !b.content) return showToast("暂无可复制的导出内容", "err");
      const ok = await copyText(b.content, "导出内容");
      if (ok) {
        await markExportBundleOnce().catch(() => {});
      }
    });
    $("#btnDownloadExport")?.addEventListener("click", async () => {
      const b = state.exportBundle;
      if (!b || !b.content) return showToast("请先生成导出内容", "err");
      const blob = new Blob([b.content], { type: b.mime || "text/plain;charset=utf-8" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = b.filename || "export.txt";
      a.click();
      setTimeout(() => URL.revokeObjectURL(url), 5000);
      await markExportBundleOnce().catch(() => {});
    });

    // Logs clear
    $("#btnClearLogs")?.addEventListener("click", async () => {
      if (!state.logsId) return;
      await api(`/api/accounts/${encodeURIComponent(state.logsId)}/clear-logs`, { method: "POST" });
      $("#logsPre").textContent = "暂无日志记录";
      await fetchState();
    });

    // Matrix actions & view toggle
    function syncCategoryActive() {
      $$(".cat-btn").forEach((b) => {
        b.classList.toggle("active", (b.getAttribute("data-pool-filter") || "all") === state.filter);
      });
      if ($("#accountCategoryBar")) {
        $("#accountCategoryBar").hidden = state.childView !== "accounts";
      }
    }

    $$(".cview-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        $$(".cview-btn").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        state.childView = btn.getAttribute("data-cview") || "accounts";
        syncCategoryActive();
        renderMatrix();
        renderAccounts();
        updateSelectionUI();
      });
    });

    $$(".cat-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.filter = btn.getAttribute("data-pool-filter") || "all";
        state.childView = "accounts";
        $$(".cview-btn").forEach((b) => b.classList.toggle("active", b.getAttribute("data-cview") === "accounts"));
        $$(".stage-card, .stage-side-btn").forEach((b) => {
          b.classList.toggle("active", (b.getAttribute("data-filter") || "all") === state.filter);
        });
        syncCategoryActive();
        state.selectedIds.clear();
        connectSSE();
        fetchState().catch(() => {});
        renderMatrix();
        renderAccounts();
        updateSelectionUI();
      });
    });

    async function runMatrixMode(mode, explicitIds = null) {
      let runIds = explicitIds !== null ? [...explicitIds] : Array.from(state.selectedIds);
      if (explicitIds === null && state.childView === "matrix") {
        runIds = Array.from(state.selectedMatrixIds);
      } else if ((mode === "quota" || mode === "harvest") && runIds.length > 0) {
        const picked = new Set(runIds);
        const credIds = [];
        for (const a of state.accounts || []) {
          if (!picked.has(a.id)) continue;
          for (const c of a.seat_creds || []) {
            if (c.seat_status !== "kicked") credIds.push(c.id);
          }
        }
        if (explicitIds !== null && credIds.length === 0) {
          return showToast("所选账号暂无所属工作空间席位，请先执行「探活查席位」或「拉入空位升Owner」", "err");
        }
        runIds = credIds;
      }
      try {
        const r = await api("/api/matrix/run", {
          method: "POST",
          body: {
            mode,
            workspace_id: state.workspaceFilter || "",
            allow_cross_join: Boolean($("#chkAllowCrossJoin")?.checked ?? true),
            rebind_2fa: Boolean($("#chkAutoRebind2fa")?.checked),
            auto_sub2: Boolean($("#chkAutoSub2")?.checked),
            concurrency: Number($("#batchConcurrency")?.value || 3),
            ids: runIds,
          },
        });
        if (r.busy) showToast("矩阵引擎正在执行中", "err");
        else showToast(`已启动任务 [${mode}]${runIds.length ? `（已选 ${runIds.length} 项）` : ""}`);
        await fetchState();
      } catch (e) {
        showToast(e.message, "err");
      }
    }

    $$("[data-matrix-mode]").forEach((btn) => {
      btn.addEventListener("click", () => runMatrixMode(btn.getAttribute("data-matrix-mode")));
    });

    $$("[data-sel-matrix]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const ids = Array.from(state.selectedIds);
        if (!ids.length) return showToast("请先勾选账号", "err");
        runMatrixMode(btn.getAttribute("data-sel-matrix"), ids);
      });
    });

    $$("[data-sel-batch]").forEach((btn) => {
      btn.addEventListener("click", () => {
        if (!state.selectedIds.size) return showToast("请先勾选账号", "err");
        const m = btn.getAttribute("data-sel-batch");
        if (m === "push_sub2") {
          pushAccountIdsToSub2(Array.from(state.selectedIds)).catch((e) => showToast(e.message, "err"));
          return;
        }
        runBatch(m);
      });
    });

    $("#btnSelClear")?.addEventListener("click", () => {
      state.selectedIds.clear();
      renderAccounts();
    });

    $("#btnSelKick")?.addEventListener("click", async () => {
      const selIds = Array.from(state.selectedIds);
      if (!selIds.length) return;
      if (!(await uiConfirm(`确认将已勾选的 ${selIds.length} 个非受保护账号从所属 Team 席位踢出？`, "踢出已选席位", true))) return;
      try {
        const r = await api("/api/accounts/kick-abnormal", {
          method: "POST",
          body: { ids: selIds, workspace_id: state.workspaceFilter || "" },
        });
        showToast(`踢出完成: ${r.kicked || 0} 席位${r.skipped_protected ? ` · 跳过保护 ${r.skipped_protected}` : ""}`);
        await fetchState();
      } catch (e) {
        showToast(e.message, "err");
      }
    });

    $("#btnReconcileFull")?.addEventListener("click", async () => {
      try {
        const r = await api("/api/reconcile/run", {
          method: "POST",
          body: {
            workspace_id: state.workspaceFilter || "",
            allow_cross_join: Boolean($("#chkAllowCrossJoin")?.checked ?? true),
            rebind_2fa: Boolean($("#chkAutoRebind2fa")?.checked),
            auto_sub2: Boolean($("#chkAutoSub2")?.checked),
            concurrency: Number($("#batchConcurrency")?.value || 3),
            ids: Array.from(state.selectedIds || []),
          },
        });
        if (r.busy) showToast("收敛引擎正在运行中", "err");
        else showToast("已启动 5 阶段全自动席位最大化收敛");
        await fetchState();
      } catch (e) {
        showToast(e.message, "err");
      }
    });

    $("#btnCleanDead")?.addEventListener("click", async () => {
      if (!(await uiConfirm("确认安全踢出并删除所有非受保护的 🔴 废号？（自动保留空间最后一个在线入口，不会删除产能号与中转号）", "安全清理废号", true))) return;
      try {
        const r = await api("/api/accounts/clean-dead", { method: "POST", body: {} });
        showToast(`清理废号完成: 踢出 ${r.kicked || 0} 席位 · 删除 ${r.deleted || 0} 个废号`);
        await fetchState();
      } catch (e) {
        showToast(e.message, "err");
      }
    });

    $("#btnStopMatrix")?.addEventListener("click", async () => {
      await api("/api/reconcile/stop", { method: "POST" });
      showToast("已发送收敛停止信号");
      await fetchState();
    });

    $("#btnKickAbnormal")?.addEventListener("click", async () => {
      const selIds = Array.from(state.selectedIds || []);
      const tip = selIds.length
        ? `确认将已勾选的 ${selIds.length} 个非受保护账号从所属 Team 席位踢出？`
        : "确认将所有风控（如 email_otp_required）/ 异常无法登录的非受保护账号从所属 Team 席位踢出？";
      if (!(await uiConfirm(tip, "踢出异常席位", true))) return;
      try {
        const r = await api("/api/accounts/kick-abnormal", {
          method: "POST",
          body: { ids: selIds, workspace_id: state.workspaceFilter || "" },
        });
        showToast(
          `踢出完成: ${r.kicked || 0} 席位${r.skipped_protected ? ` · 跳过保护 ${r.skipped_protected}` : ""}${
            r.errors?.length ? ` · 失败: ${r.errors[0]}` : ""
          }`
        );
        await fetchState();
      } catch (e) {
        showToast(e.message, "err");
      }
    });

    $("#chkSelectAllMatrix")?.addEventListener("change", (e) => {
      const checked = e.target.checked;
      for (const r of state.matrixCredentials || []) {
        if (checked) state.selectedMatrixIds.add(r.id);
        else state.selectedMatrixIds.delete(r.id);
      }
      renderMatrix();
    });

    $("#matrixTbody")?.addEventListener("change", (e) => {
      const chk = e.target.closest(".row-mx-chk");
      if (!chk) return;
      if (chk.checked) state.selectedMatrixIds.add(chk.value);
      else state.selectedMatrixIds.delete(chk.value);
      renderMatrix();
    });

    async function exportMatrixIds(ids) {
      const r = await api("/api/matrix/export", {
        method: "POST",
        body: { format: "codex_auth", ids, workspace_id: state.workspaceFilter || "", mark_exported: true },
      });
      await copyText(r.content, `矩阵 Codex 凭证 (${r.count} 条)`);
      await fetchState();
    }

    $("#btnExportMatrix")?.addEventListener("click", () => {
      exportMatrixIds(Array.from(state.selectedMatrixIds)).catch((e) => showToast(e.message, "err"));
    });

    $("#btnPushMatrixSub2")?.addEventListener("click", async () => {
      try {
        showToast("正在推送矩阵 Codex 凭证到 Sub2API...");
        const r = await api("/api/matrix/push-sub2", {
          method: "POST",
          body: { ids: Array.from(state.selectedMatrixIds), workspace_id: state.workspaceFilter || "" },
        });
        showToast(`矩阵已推送 ${r.pushed || 0}/${r.total || 0} 条到 Sub2API`, (r.errors || []).length ? "err" : "ok");
        await fetchState();
      } catch (e) {
        showToast(e.message, "err");
      }
    });

    $("#matrixTbody")?.addEventListener("click", async (e) => {
      const btn = e.target.closest("[data-mx-act]");
      if (!btn) return;
      const act = btn.getAttribute("data-mx-act");
      const cid = btn.getAttribute("data-mx-id");
      try {
        if (act === "quota-one") {
          await api("/api/matrix/run", { method: "POST", body: { mode: "quota", ids: [cid] } });
          showToast("已触发检测该工作空间 Codex 额度");
          await fetchState();
        } else if (act === "harvest-one") {
          await api("/api/matrix/run", { method: "POST", body: { mode: "harvest", ids: [cid], refresh_all: true } });
          showToast("已触发获取该空间 Codex 凭证");
          await fetchState();
        } else if (act === "push-one") {
          const r = await api("/api/matrix/push-sub2", { method: "POST", body: { ids: [cid] } });
          showToast(`已推送 Sub2API (${r.pushed || 0})`, (r.errors || []).length ? "err" : "ok");
          await fetchState();
        } else if (act === "export-one") {
          await exportMatrixIds([cid]);
        }
      } catch (err) {
        showToast(err.message, "err");
      }
    });

    // Settings actions
    $("#btnSaveSettings")?.addEventListener("click", async () => {
      try {
        await api("/api/settings", {
          method: "POST",
          body: {
            SMS_API_BASE: $("#cfgSmsBase").value.trim(),
            SMS_AUTH_CODE: $("#cfgSmsAuth").value.trim(),
            SMS_MODE: $("#cfgSmsMode").value,
            SMS_TIMEOUT: $("#cfgSmsTimeout").value,
            SUB2API_API_BASE: $("#cfgSub2Base").value.trim(),
            SUB2API_API_KEY: $("#cfgSub2Key").value.trim(),
            SUB2_GROUP_IDS: $("#cfgSub2Groups").value.trim(),
            SUB2_CONCURRENCY: $("#cfgSub2Conc").value,
            SUB2_PRIORITY: $("#cfgSub2Prio").value,
            SUB2API_PROXY_KEY: $("#cfgSub2ProxyKey").value.trim(),
            MOTHER_PROFILES: $("#cfgMotherProfiles").value.trim(),
            MAX_CONCURRENCY: $("#cfgMaxConc").value,
            RETRY_LIMIT: $("#cfgRetryLimit").value,
            WEBUI_PASSWORD: $("#cfgWebuiPass").value,
            API_TOKEN: $("#cfgApiToken").value.trim(),
            PROXY_POOL: $("#cfgProxyPool").value,
            AUTO_MANAGE_ENABLED: Boolean($("#cfgAutoEnabled")?.checked),
            AUTO_MANAGE_INTERVAL: Number($("#cfgAutoInterval")?.value || 120),
            AUTO_CHILD_BATCH_LIMIT: Number($("#cfgAutoBatchLimit")?.value || 10),
            AUTO_HEAL_INTERVAL: Number($("#cfgAutoHealInterval")?.value || 1800),
            WEBHOOK_URL: ($("#cfgWebhookUrl")?.value || "").trim(),
            PORTER_5030_BASE: ($("#cfgPorter5030Base")?.value || "").trim(),
            FETCHER_5020_BASE: ($("#cfgFetcher5020Base")?.value || "").trim(),
            AUTO_RESTOCK_WATERMARK: Number($("#cfgRestockWatermark")?.value || 6),
            AUTO_MAX_KICK_PER_CYCLE: Number($("#cfgAutoMaxKick")?.value ?? 5),
            MAX_WORKSPACES_PER_ACCOUNT: Number($("#cfgMaxWsPerAcc")?.value ?? 0),
            AUTO_OFFPEAK_WINDOW: ($("#cfgOffpeakWindow")?.value || "").trim(),
            AUTO_DONOR_RETRY_HOURS: Number($("#cfgDonorRetryHours")?.value || 24),
            AUTO_MOTHER_SYNC: $("#cfgAutoMotherSync") ? Boolean($("#cfgAutoMotherSync").checked) : true,
            AUTO_PROMOTE_OWNERS: $("#cfgAutoPromote") ? Boolean($("#cfgAutoPromote").checked) : true,
            AUTO_PROCESS_CHILDREN: $("#cfgAutoChildren") ? Boolean($("#cfgAutoChildren").checked) : true,
            AUTO_PUSH_SUB2: Boolean($("#cfgAutoSub2")?.checked),
            AUTO_DELETE_DEAD_SUB2: $("#cfgAutoDeleteDeadSub2") ? Boolean($("#cfgAutoDeleteDeadSub2").checked) : true,
            AUTO_SUB2_REVERSE_HEAL: $("#cfgAutoSub2ReverseHeal") ? Boolean($("#cfgAutoSub2ReverseHeal").checked) : true,
            AUTO_CLEAR_STALE_INVITES: $("#cfgAutoClearStaleInvites") ? Boolean($("#cfgAutoClearStaleInvites").checked) : true,
            AUTO_SYNC_5030: $("#cfgAutoSync5030") ? Boolean($("#cfgAutoSync5030").checked) : true,
            AUTO_RESTOCK_5020: Boolean($("#cfgAutoRestock5020")?.checked),
            AUTO_DAILY_BACKUP: $("#cfgAutoDailyBackup") ? Boolean($("#cfgAutoDailyBackup").checked) : true,
            AUTO_RETRY_DONOR: Boolean($("#cfgAutoRetryDonor")?.checked),
            AUTO_ROTATE_EXHAUSTED_7D: Boolean($("#cfgAutoRotate7d")?.checked),
            AUTO_DAILY_DIGEST: $("#cfgAutoDailyDigest") ? Boolean($("#cfgAutoDailyDigest").checked) : true,
            AUTO_CONVERGE_ON_IMPORT: $("#cfgAutoConvergeImport") ? Boolean($("#cfgAutoConvergeImport").checked) : true,
            AUTO_MATRIX_MODE: Boolean($("#cfgAutoMatrixMode")?.checked),
            AUTO_CROSS_JOIN: $("#cfgAutoCrossJoin") ? Boolean($("#cfgAutoCrossJoin").checked) : true,
            AUTO_REBIND_2FA: Boolean($("#cfgAutoRebind2fa")?.checked),
            AUTO_KICK_QUOTA: Boolean($("#cfgAutoKickQuota")?.checked),
          },
        });
        showToast("配置已保存到 .env 与 config");
        await fetchState();
      } catch (e) {
        showToast(e.message, "err");
      }
    });

    $("#btnTestWebhook")?.addEventListener("click", async () => {
      try {
        const res = await api("/api/webhook/test", {
          method: "POST",
          body: { webhook_url: ($("#cfgWebhookUrl")?.value || "").trim() },
        });
        showToast(res.ok ? "✅ Webhook 测试通知已发送" : (res.error || "发送失败"), res.ok ? "ok" : "err");
      } catch (e) {
        showToast(e.message, "err");
      }
    });

    $("#btnCleanDeadSub2")?.addEventListener("click", async () => {
      try {
        const res = await api("/api/sub2/cleanup-dead", { method: "POST", body: {} });
        showToast(`🧹 已清理 ${res.cleaned || 0} / ${res.total || 0} 条 Sub2API 废号记录`);
        await fetchState();
      } catch (e) {
        showToast(e.message, "err");
      }
    });

    $("#btnSync5030Now")?.addEventListener("click", async () => {
      try {
        const res = await api("/api/integrations/sync-5030", { method: "POST", body: {} });
        showToast(res.ok ? `🔁 已同步 ${res.synced || 0} 条 2FA 素材至 5030` : (res.error || "同步失败"), res.ok ? "ok" : "err");
      } catch (e) {
        showToast(e.message, "err");
      }
    });

    $("#btnBackupNow")?.addEventListener("click", async () => {
      try {
        const res = await api("/api/integrations/backup-now", { method: "POST", body: {} });
        showToast(res.ok ? `💾 已完成在线热备 (${(res.db_backup || "").split(/[\\/]/).pop()})` : "备份失败");
      } catch (e) {
        showToast(e.message, "err");
      }
    });

    $("#btnProbeSms")?.addEventListener("click", async () => {
      try {
        const res = await api("/api/sms/probe", {
          method: "POST",
          body: { api_base: $("#cfgSmsBase").value.trim(), auth_code: $("#cfgSmsAuth").value.trim() },
        });
        showToast(res.ok ? `接码机连通正常 (${res.url})` : `接码机不可达: ${res.error}`, res.ok ? "ok" : "err");
      } catch (e) {
        showToast(e.message, "err");
      }
    });

    $("#btnProbeSub2")?.addEventListener("click", async () => {
      try {
        const res = await api("/api/sub2/probe", {
          method: "POST",
          body: { api_base: $("#cfgSub2Base").value.trim(), api_key: $("#cfgSub2Key").value.trim() },
        });
        showToast(`Sub2API 连通成功，当前池内 OAuth 账号 ${res.pool_total ?? 0} 个`);
      } catch (e) {
        showToast(e.message, "err");
      }
    });

    $("#btnLoadSub2Groups")?.addEventListener("click", async () => {
      try {
        const res = await api("/api/sub2/groups");
        const box = $("#sub2GroupsPreview");
        box.innerHTML = (res.groups || [])
          .map((g) => `<span class="tag cyan">#${esc(g.id)} · ${esc(g.name || g.platform || "")}</span>`)
          .join("");
        showToast(`已加载 ${(res.groups || []).length} 个分组`);
      } catch (e) {
        showToast(e.message, "err");
      }
    });

    $("#btnChainStart")?.addEventListener("click", async () => {
      try {
        const res = await api("/api/proxy-chain/action", {
          method: "POST",
          body: {
            action: "save_and_start",
            first_hop: $("#cfgChainFirstHop").value.trim(),
            base_port: Number($("#cfgChainBasePort").value || 31300),
            upstreams_text: $("#cfgChainUpstreams").value,
          },
        });
        showToast(`代理链已启动，本地端口 ${res.status?.active_count || 0} 个`);
        await loadSettings();
      } catch (e) {
        showToast(e.message, "err");
      }
    });

    $("#btnChainStop")?.addEventListener("click", async () => {
      await api("/api/proxy-chain/action", { method: "POST", body: { action: "stop" } });
      showToast("代理链已停止");
      await loadSettings();
    });

    $("#btnChainReset")?.addEventListener("click", async () => {
      try {
        const res = await api("/api/proxy-chain/action", { method: "POST", body: { action: "reset_router" } });
        if (Array.isArray(res.proxies)) state.proxies = res.proxies;
        renderProxies();
        showToast("已清零全部代理节点冷却状态");
      } catch (e) {
        showToast(e.message, "err");
      }
    });

    $("#btnChainProbe")?.addEventListener("click", async () => {
      const btn = $("#btnChainProbe");
      const box = $("#proxyProbeBox");
      if (btn) btn.disabled = true;
      box.hidden = false;
      box.textContent = "正在并发探测 /auth/login 与 /oauth/authorize，识别 CF 403 脏节点...";
      try {
        const res = await api("/api/proxy-chain/action", { method: "POST", body: { action: "probe" } });
        const rows = Array.isArray(res.results) ? res.results : res.results?.results || [];
        if (Array.isArray(res.proxies)) state.proxies = res.proxies;
        renderProxies();
        const okCnt = rows.filter((r) => r.ok).length;
        box.innerHTML =
          `<div><b>智能路由探活完成: 健康 ${okCnt} / 总计 ${rows.length}（403 CF 脏出口已自动冷却 180s）</b></div>` +
          rows
            .map(
              (r) =>
                `<div>${r.ok ? "✅" : "❌"} ${esc(r.masked || r.proxy)} · ${
                  r.ok ? `HTTP ${r.status} (${r.latency_ms}ms)` : esc(r.reason || r.error || "失败")
                }</div>`
            )
            .join("");
        showToast(`探活完成：${okCnt}/${rows.length} 条代理可用（CF 脏 IP 已自动冷却）`, okCnt > 0 ? "ok" : "err");
      } catch (e) {
        box.textContent = `测活失败: ${e.message}`;
        showToast(e.message, "err");
      } finally {
        if (btn) btn.disabled = false;
      }
    });
  }

  let liveLogExpanded = false;
  let liveLogUserToggled = false;
  let lastRenderedLogSig = "";
  const localClickLogs = [];

  function setLiveLogOpen(open) {
    liveLogExpanded = Boolean(open);
    const body = $("#liveLogBody");
    const btn = $("#btnToggleLiveLog");
    if (body) body.hidden = !liveLogExpanded;
    if (btn) btn.textContent = liveLogExpanded ? "收起" : "展开";
  }

  function pushLocalLiveLog(msg, level = "INFO") {
    localClickLogs.push({ ts: new Date().toISOString(), level, message: msg });
    if (localClickLogs.length > 30) localClickLogs.shift();
    if (!liveLogExpanded) setLiveLogOpen(true);
    renderLiveLogs(state.matrix || {});
  }

  function formatLogClock(ts) {
    if (!ts) return "--:--:--";
    try {
      const d = new Date(ts);
      if (Number.isNaN(d.getTime())) return String(ts).slice(11, 19);
      return d.toTimeString().slice(0, 8);
    } catch {
      return String(ts).slice(11, 19);
    }
  }

  function renderLiveLogs(mx) {
    const body = $("#liveLogBody");
    const preview = $("#liveLogPreview");
    if (!body || !preview) return;
    const serverLogs = Array.isArray(mx?.logs) ? mx.logs : [];
    const merged = [...serverLogs, ...localClickLogs].sort((a, b) => String(a.ts || "").localeCompare(String(b.ts || ""))).slice(-200);
    if (mx?.active && !liveLogUserToggled && !liveLogExpanded) {
      setLiveLogOpen(true);
    }
    const last = merged[merged.length - 1];
    if (last) {
      preview.textContent = `[${formatLogClock(last.ts)}] ${last.message}`;
    } else {
      preview.textContent = mx?.active ? (mx.message || "任务执行中...") : "空闲 · 点击任意按钮后这里实时滚动进度";
    }
    const sig = `${merged.length}:${last?.ts || ""}:${last?.message || ""}`;
    if (sig === lastRenderedLogSig) return;
    lastRenderedLogSig = sig;
    if (!merged.length) {
      body.innerHTML = `<div class="live-log-empty">暂无运行日志，点击上方任意操作按钮将在此实时显示进度</div>`;
      return;
    }
    body.innerHTML = merged
      .map((item) => {
        const lvl = String(item.level || "INFO").toUpperCase();
        const cls = lvl === "ERROR" ? "err" : lvl === "WARNING" ? "warn" : "info";
        return `<div class="live-log-line ${cls}"><span class="live-log-ts">[${esc(formatLogClock(item.ts))}]</span><span class="live-log-lvl">[${esc(lvl)}]</span> ${esc(item.message || "")}</div>`;
      })
      .join("");
    body.scrollTop = body.scrollHeight;
  }

  function bindLiveLogControls() {
    $("#btnToggleLiveLog")?.addEventListener("click", (e) => {
      e.stopPropagation();
      liveLogUserToggled = true;
      setLiveLogOpen(!liveLogExpanded);
    });
    $("#liveLogHead")?.addEventListener("click", (e) => {
      if (e.target.closest("button")) return;
      liveLogUserToggled = true;
      setLiveLogOpen(!liveLogExpanded);
    });
    $("#btnClearLiveLog")?.addEventListener("click", async (e) => {
      e.stopPropagation();
      localClickLogs.length = 0;
      lastRenderedLogSig = "";
      try {
        await api("/api/matrix/logs/clear", { method: "POST" });
      } catch {}
      renderLiveLogs({ ...(state.matrix || {}), logs: [] });
      showToast("已清空运行日志");
    });
    $("#btnCopyLiveLog")?.addEventListener("click", async (e) => {
      e.stopPropagation();
      const body = $("#liveLogBody");
      const text = (body?.innerText || "").trim();
      if (!text) return showToast("暂无日志可复制");
      try {
        await navigator.clipboard.writeText(text);
        showToast("已复制运行日志", "ok");
      } catch {
        showToast("复制失败", "err");
      }
    });
    // Immediate visual feedback when clicking any action button
    $$("#btnReconcileFull, [data-matrix-mode], #btnCleanDead, #btnStepSub2, #btnStepRebind").forEach((btn) => {
      btn.addEventListener("click", () => {
        const label = (btn.textContent || "").trim();
        if (label) pushLocalLiveLog(`已点击「${label}」，正在下发任务...`);
      });
    });
  }

  bindEvents();
  bindLiveLogControls();
  fetchState().catch(() => {});
  loadSettings().catch(() => {});
  connectSSE();
})();
