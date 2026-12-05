/* 台架诊断盒取档页前端：轮询 /api/overview 与 /api/bus/frames，
   渲染双路进度、流控次数、共享额度与 CAN 流水，并提供故障注入。 */
"use strict";

const $ = (sel) => document.querySelector(sel);
const channelsEl = $("#channels");
const busTbody = $("#bus-tbody");
const toastEl = $("#toast");

let busSeq = 0;
let toastTimer = null;
const knownRecordNames = new Set();
let lastCompletedCount = -1;

function escapeHtml(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}

function showToast(msg, ok = false) {
  toastEl.textContent = msg;
  toastEl.hidden = false;
  toastEl.className = "toast" + (ok ? " toast-ok" : "");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { toastEl.hidden = true; }, 4200);
}

async function api(path, options = {}) {
  const resp = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  let data = null;
  try { data = await resp.json(); } catch (_) { /* non-json */ }
  if (!resp.ok) {
    const detail = data && data.detail ? data.detail : `HTTP ${resp.status}`;
    throw new Error(detail);
  }
  return data;
}

/* ---------------------------------------------------------------- quota */
function renderQuota(q) {
  $("#quota-used").textContent = q.used;
  $("#quota-total").textContent = q.total;
  $("#q-pending").textContent = q.pending_total;
  $("#q-granted").textContent = q.granted_total;
  $("#q-free").textContent = q.remaining;
  const pctPending = (q.pending_total / q.total) * 100;
  const pctGranted = (q.granted_total / q.total) * 100;
  $("#seg-pending").style.width = pctPending.toFixed(2) + "%";
  $("#seg-granted").style.width = pctGranted.toFixed(2) + "%";
  const meter = $("#quota-meter");
  meter.setAttribute("aria-valuenow", String(q.used));
  const usedPct = q.used / q.total;
  meter.style.boxShadow = usedPct > 0.9 ? "0 0 0 1px rgba(248,113,113,.7)" : "";
}

/* ------------------------------------------------------------- channels */
const STATE_TEXT = {
  idle: "待机",
  running: "取档中",
  complete: "已完成",
  failed: "已终止",
};

function eventRows(events) {
  if (!events.length) return '<div class="event-row"><span class="event-time">--:--:--</span><span class="event-msg muted">暂无事件</span></div>';
  return events
    .slice()
    .reverse()
    .map((e) => `
      <div class="event-row level-${escapeHtml(e.level)}">
        <span class="event-time">${escapeHtml(e.t)}</span>
        <span class="event-msg">${escapeHtml(e.msg)}</span>
      </div>`)
    .join("");
}

function channelCard(ch) {
  const pct = Math.round(ch.progress * 1000) / 10;
  const statusClass = `status-${ch.state}`;
  const cardClass = `channel-card is-${ch.state}`;
  const running = ch.state === "running";
  const failed = ch.state === "failed";
  const complete = ch.state === "complete";

  const errorBox = ch.error
    ? `<div class="error-box"><b>[${escapeHtml(ch.error.kind)}]</b> ${escapeHtml(ch.error.message)}</div>`
    : "";

  const downloadBtn = complete && ch.download_url
    ? `<a class="btn btn-ok btn-link" href="${escapeHtml(ch.download_url)}" download>⬇ 下载运行记录（${escapeHtml(ch.record_name || "")}）</a>`
    : `<button class="btn btn-ok" disabled title="收齐并校验通过后才可下载">⬇ 下载（收齐后可用）</button>`;

  return `
  <article class="${cardClass}" data-cid="${ch.cid}">
    <div class="card-head">
      <div class="card-title">
        <h3>${escapeHtml(ch.title)}</h3>
        <div class="ids">请求/FC ID ${escapeHtml(ch.request_id)} → 响应 ID ${escapeHtml(ch.response_id)} · ${escapeHtml(ch.controller_name)}</div>
      </div>
      <span class="status-badge ${statusClass}">${STATE_TEXT[ch.state] || ch.state}</span>
    </div>

    <div class="phase-line">阶段：<b>${escapeHtml(ch.phase)}</b></div>

    <div>
      <div class="progress-track">
        <div class="progress-fill ${failed ? "failed" : ""}" style="width:${pct}%"></div>
      </div>
      <div class="progress-meta">
        <span>${ch.received} / ${ch.total_len ?? "?"} B · ${pct}%</span>
        <span>${ch.run_id ? "run " + escapeHtml(ch.run_id) : "未启动"}</span>
      </div>
    </div>

    <div class="metrics">
      <div class="metric">
        <div class="label">流控放行次数 FC</div>
        <div class="value accent">${ch.fc_count}</div>
      </div>
      <div class="metric">
        <div class="label">本路 · 已收未落盘</div>
        <div class="value warn">${ch.quota.pending} B</div>
      </div>
      <div class="metric">
        <div class="label">本路 · 已准未收</div>
        <div class="value sky">${ch.quota.granted} B</div>
      </div>
    </div>

    ${errorBox}

    <div class="event-log" data-role="events">${eventRows(ch.events)}</div>

    <div class="card-actions">
      ${running
        ? `<button class="btn" disabled>取档进行中…</button>`
        : `<button class="btn btn-primary" data-action="start">${complete || failed ? "↻ 重新取档" : "▶ 启动本路取档"}</button>`}
      <button class="btn btn-danger" data-action="stall" ${running ? "" : "disabled"}>⛔ 模拟半途断流</button>
      <button class="btn btn-warn" data-action="seq" ${running ? "" : "disabled"}>⚡ 注入序号错误</button>
      <button class="btn btn-ghost" data-action="reset">↺ 复位</button>
      ${downloadBtn}
    </div>
  </article>`;
}

function renderOverview(o) {
  renderQuota(o.quota);
  channelsEl.innerHTML = o.channels.map(channelCard).join("");
  if (o.load_drill) renderLoadDrill(o.load_drill);
  const health = $("#health-pill");
  health.className = "pill pill-ok";
  health.textContent = "● 服务正常 · 虚拟总线在线";
  // 有通道新收齐时立刻刷新记录面板（平时由 4s 定时器兜底）
  const completed = o.channels.filter((c) => c.state === "complete").length;
  if (completed > lastCompletedCount) loadRecords(false);
  lastCompletedCount = completed;
}

/* ------------------------------------------------------------- load drill */
const DRILL_STATUS_TEXT = {
  queued: "待发",
  on_time: "准时",
  late: "迟发",
  missed: "漏发",
  withdrawn: "已撤回",
};

function renderLoadDrill(d) {
  $("#drill-bus-time").value = d.frame_bus_time_ms;
  $("#drill-period").value = d.period_ms;
  $("#drill-policy").value = d.policy;
  $("#drill-policy-note").textContent =
    `当前策略：${d.policy_label}。状态帧 CAN ID ${d.can_id}，每帧占线 ${d.frame_bus_time_ms} ms，周期 ${d.period_ms} ms。` +
    (d.frame_bus_time_ms === 0 ? " 占线为 0 时总线即时投递（原取档方式），不会产生积压。" : "");

  const pill = $("#drill-pill");
  if (d.running) {
    pill.className = "pill pill-ok";
    pill.textContent = "● 状态帧运行中";
  } else {
    pill.className = "pill pill-unknown";
    pill.textContent = "状态帧停止";
  }
  $("#btn-drill-start").disabled = d.running;
  $("#btn-drill-stop").disabled = !d.running;

  const s = d.stats;
  $("#drill-planned").textContent = s.planned;
  $("#drill-sent").textContent = s.sent;
  $("#drill-late").textContent = s.late;
  $("#drill-missed").textContent = s.missed;
  $("#drill-withdrawn").textContent = s.withdrawn;
  $("#drill-bus-pending").textContent = d.bus_pending;

  const rows = d.history.slice().reverse().map((h) => `
    <tr class="drill-row drill-${h.status}">
      <td>${h.cycle}</td>
      <td>${fmtClock(h.planned_at)}</td>
      <td>${fmtClock(h.started_at)}</td>
      <td>${h.latency_ms == null ? "—" : h.latency_ms + " ms"}</td>
      <td><b>${DRILL_STATUS_TEXT[h.status] || h.status}</b></td>
      <td class="drill-note">${escapeHtml(h.note || "")}</td>
    </tr>`).join("");
  $("#drill-tbody").innerHTML = rows ||
    '<tr><td colspan="6" class="muted">暂无周期记录（启动状态帧后显示最近 40 个周期）。</td></tr>';
}

async function drillApi(path, body) {
  return api(path, { method: "POST", body: JSON.stringify(body || {}) });
}

$("#btn-drill-apply").addEventListener("click", async () => {
  const payload = {
    frame_bus_time_ms: Number($("#drill-bus-time").value),
    period_ms: Number($("#drill-period").value),
    policy: $("#drill-policy").value,
  };
  try {
    const d = await drillApi("/api/load-drill/config", payload);
    renderLoadDrill(d);
    showToast(
      `演练参数已应用：占线 ${d.frame_bus_time_ms} ms，周期 ${d.period_ms} ms，策略「${d.policy_label}」`,
      true,
    );
  } catch (e) {
    showToast("应用演练参数失败：" + e.message);
  }
});

$("#btn-drill-start").addEventListener("click", async () => {
  try {
    renderLoadDrill(await drillApi("/api/load-drill/start"));
    showToast("0x100 状态帧已启动", true);
  } catch (e) {
    showToast("启动状态帧失败：" + e.message);
  }
});

$("#btn-drill-stop").addEventListener("click", async () => {
  try {
    renderLoadDrill(await drillApi("/api/load-drill/stop"));
    showToast("状态帧已停止，尚未开传的待发帧已撤回", true);
  } catch (e) {
    showToast("停止状态帧失败：" + e.message);
  }
});

async function refreshOverview() {
  try {
    const o = await api("/api/overview");
    renderOverview(o);
  } catch (e) {
    const pill = $("#health-pill");
    pill.className = "pill pill-err";
    pill.textContent = "● 无法连接服务";
  }
}

/* -------------------------------------------------------------- bus feed */
function pciCellClass(pci) {
  if (pci.startsWith("FC")) return "pci-cell";
  if (pci.startsWith("FF")) return "pci-cell";
  return "pci-cell";
}

function fmtClock(ts) {
  if (!ts) return "—";
  const d = new Date(ts * 1000);
  return d.toLocaleTimeString("zh-CN", { hour12: false }) +
    "." + String(d.getMilliseconds()).padStart(3, "0");
}

function appendBusFrames(frames) {
  if (!frames.length) return;
  const autoscroll = $("#bus-autoscroll").checked;
  const frag = document.createDocumentFragment();
  for (const f of frames) {
    busSeq = Math.max(busSeq, f.seq);
    const tr = document.createElement("tr");
    const lat = f.started_at && f.scheduled_at
      ? `${Math.max(0, Math.round((f.started_at - f.scheduled_at) * 1000))} ms`
      : "—";
    tr.innerHTML = `
      <td>${f.seq}</td>
      <td class="dir-${f.dir}">${f.dir}</td>
      <td>${escapeHtml(f.id)}</td>
      <td>${f.dlc}</td>
      <td class="hex-cell">${escapeHtml(f.hex)}</td>
      <td class="${pciCellClass(f.pci)}">${escapeHtml(f.pci)}</td>
      <td>${escapeHtml(f.sender)}</td>
      <td>${lat}</td>`;
    frag.appendChild(tr);
  }
  busTbody.appendChild(frag);
  while (busTbody.rows.length > 160) busTbody.deleteRow(0);
  if (autoscroll) {
    const wrap = $(".bus-table-wrap");
    wrap.scrollTop = wrap.scrollHeight;
  }
}

async function refreshBus() {
  try {
    const data = await api(`/api/bus/frames?after=${busSeq}&limit=200`);
    appendBusFrames(data.frames);
  } catch (_) { /* 总线轮询静默失败，下轮重试 */ }
}

/* ------------------------------------------------------------- records */
async function loadRecords(showError = true) {
  try {
    const data = await api("/api/records");
    const list = $("#records-list");
    if (!data.records.length) {
      list.innerHTML = '<p class="muted">暂无完成记录（两路取档收齐并通过 CRC 校验后出现在这里）。</p>';
      return;
    }
    list.innerHTML = data.records.map((r) => {
      const isNew = !knownRecordNames.has(r.name);
      knownRecordNames.add(r.name);
      const meta = [
        r.cid ? `通道 ${escapeHtml(r.cid)}` : "",
        r.run_id ? `run ${escapeHtml(r.run_id)}` : "",
        r.fc_count != null ? `FC ×${r.fc_count}` : "",
        r.crc32 ? `CRC ${escapeHtml(r.crc32)}` : "",
        `${r.size} B`,
      ].filter(Boolean).join(" · ");
      return `
      <div class="record-item">
        <span class="r-name">${escapeHtml(r.name)}</span>
        <span class="r-meta">${meta}${isNew ? " · <span style='color:var(--ok)'>新记录</span>" : ""}</span>
        <a class="btn btn-ok btn-mini btn-link" href="${escapeHtml(r.download_url)}" download>下载</a>
      </div>`;
    }).join("");
  } catch (e) {
    if (showError) showToast("加载记录列表失败：" + e.message);
  }
}

/* --------------------------------------------------------------- actions */
async function handleChannelAction(cid, action, btn) {
  const urlMap = {
    start: `/api/channels/${cid}/start`,
    reset: `/api/channels/${cid}/reset`,
    stall: `/api/channels/${cid}/fault/stall`,
    seq: `/api/channels/${cid}/fault/seq`,
  };
  const method = "POST";
  const oldText = btn ? btn.textContent : "";
  if (btn) { btn.disabled = true; btn.textContent = "执行中…"; }
  try {
    const data = await api(urlMap[action], { method });
    if (action === "stall") showToast(`通道 ${cid} 已注入半途断流：控制器将停止发送，等待超时终止本路`, true);
    else if (action === "seq") showToast(`通道 ${cid} 已注入序号错误：接收端将在下一个 CF 中止本路`, true);
    else if (action === "start") showToast(`通道 ${cid} 取档已启动`, true);
    else if (action === "reset") showToast(`通道 ${cid} 已复位，额度已归还`, true);
    await refreshOverview();
  } catch (e) {
    showToast(`操作失败：${e.message}`);
    if (btn) { btn.disabled = false; btn.textContent = oldText; }
  }
}

channelsEl.addEventListener("click", (ev) => {
  const btn = ev.target.closest("button[data-action]");
  if (!btn) return;
  const card = ev.target.closest(".channel-card");
  const cid = card ? card.dataset.cid : null;
  if (!cid) return;
  handleChannelAction(cid, btn.dataset.action, btn);
});

$("#btn-start-all").addEventListener("click", async (ev) => {
  const btn = ev.currentTarget;
  btn.disabled = true;
  try {
    const data = await api("/api/start-all", { method: "POST" });
    showToast(`已同时启动 ${data.started.length} 路取档`, true);
    await refreshOverview();
  } catch (e) {
    showToast("同时启动失败：" + e.message);
  } finally {
    btn.disabled = false;
  }
});

$("#btn-reset-all").addEventListener("click", async () => {
  try {
    await api("/api/reset-all", { method: "POST" });
    // 保留 busSeq 游标：清空视图后只接收复位之后的新帧，
    // 避免把总线环形缓冲里的上一轮旧帧重新拉回。
    busTbody.innerHTML = "";
    await refreshOverview();
    loadRecords(true);
    showToast("两路均已复位，额度全部归还，CAN 视图已清空", true);
  } catch (e) {
    showToast("全部复位失败：" + e.message);
  }
});

$("#btn-bus-clear").addEventListener("click", () => {
  busTbody.innerHTML = "";
});

$("#btn-refresh-records").addEventListener("click", () => loadRecords(true));

/* ---------------------------------------------------------------- clock */
function tickClock() {
  const d = new Date();
  $("#clock").textContent = d.toLocaleTimeString("zh-CN", { hour12: false });
}
setInterval(tickClock, 1000);
tickClock();

/* ------------------------------------------------------------- polling */
refreshOverview();
refreshBus();
loadRecords(false);
setInterval(refreshOverview, 500);
setInterval(refreshBus, 500);
setInterval(() => loadRecords(false), 4000);
