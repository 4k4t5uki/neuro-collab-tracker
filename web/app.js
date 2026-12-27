"use strict";

const CHANNEL = "vedal987";
const REFRESH_MS = 60_000;
const HOSTS = {
  Neuro: { label: "Neuro-sama", cls: "neuro" },
  Evil: { label: "Evil Neuro", cls: "evil" },
  Both: { label: "Neuro & Evil", cls: "both" },
};

const state = {
  stats: null,
  collabs: [],
  localApi: false,
  twitchConfigured: false,
  publicDataUrl: null,
  unpublishedChanges: false,
  lbFilter: "all",
  lbSort: "total_collabs",
  lbAsc: false,
  histFilter: "all",
  selectedPartner: null,
  twitchOnline: null,
  notified: new Set(JSON.parse(localStorage.getItem("notified") || "[]")),
  chat: localStorage.getItem("chat") === "1",
  hidePlayer: localStorage.getItem("hidePlayer") === "1",
};

const $ = (sel) => document.querySelector(sel);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const toDate = (iso) => new Date(iso);
const isExact = (c) => c.time_precision === "exact";
const hostChip = (h) => `<span class="host ${HOSTS[h]?.cls || "neuro"}">${esc(HOSTS[h]?.label || h)}</span>`;

const fmtDate = new Intl.DateTimeFormat(undefined, { year: "numeric", month: "short", day: "numeric" });
const fmtDateUTC = new Intl.DateTimeFormat(undefined, { year: "numeric", month: "short", day: "numeric", timeZone: "UTC" });
const fmtTime = new Intl.DateTimeFormat(undefined, { hour: "2-digit", minute: "2-digit", timeZoneName: "short" });
const fmtWeekday = new Intl.DateTimeFormat(undefined, { weekday: "long" });
const rtf = new Intl.RelativeTimeFormat(undefined, { numeric: "auto" });

function when(c) {
  const d = toDate(c.start_utc);
  if (!isExact(c)) return { date: fmtDateUTC.format(d), time: "date only" };
  return { date: fmtDate.format(d), time: fmtTime.format(d) };
}

function ago(iso) {
  const diff = (toDate(iso) - Date.now()) / 1000;
  const units = [["day", 86400], ["hour", 3600], ["minute", 60]];
  for (const [u, s] of units) if (Math.abs(diff) >= s) return rtf.format(Math.round(diff / s), u);
  return rtf.format(Math.round(diff), "second");
}

function toast(msg) {
  const el = $("#toastTpl").content.firstElementChild.cloneNode(true);
  el.textContent = msg;
  document.body.appendChild(el);
  setTimeout(() => el.remove(), 3300);
}

async function copyText(text, label) {
  try {
    await navigator.clipboard.writeText(text);
    toast(`Copied ${label} to clipboard`);
  } catch {
    prompt(`Copy ${label}:`, text);
  }
}

/* ------------------------------------------------------------------ data */

async function probeCapabilities() {
  if (location.protocol === "file:") return;
  try {
    const res = await fetch("api/capabilities", { cache: "no-store" });
    if (!res.ok) return;
    const cap = await res.json();
    if (!cap.local_api) return;
    state.localApi = true;
    state.twitchConfigured = Boolean(cap.twitch_configured);
    state.publicDataUrl = cap.public_data_url || null;
    state.unpublishedChanges = Boolean(cap.unpublished_changes);
    $("#addBtn").hidden = false;
    $("#syncBtn").hidden = !state.twitchConfigured;
    $("#publishBtn").hidden = !(cap.can_publish && state.unpublishedChanges);
    $("#partnerList").innerHTML = (cap.partners || []).map((p) => `<option value="${esc(p)}">`).join("");
    if (state.publicDataUrl) applyCalendarLinks(state.publicDataUrl);
  } catch {
    /* Static host (e.g. GitHub Pages): keep read-only mode */
  }
}

async function loadData(forceRender = false) {
  try {
    const bust = `?t=${Date.now()}`;
    const [stats, collabs] = await Promise.all([
      fetch(`data/stats.json${bust}`, { cache: "no-store" }).then((r) => { if (!r.ok) throw new Error(r.status); return r.json(); }),
      fetch(`data/collabs.json${bust}`, { cache: "no-store" }).then((r) => { if (!r.ok) throw new Error(r.status); return r.json(); }),
    ]);
    const changed = forceRender || !state.stats || state.stats.generated_utc !== stats.generated_utc || state.collabs.length !== (collabs.collabs || []).length;
    state.stats = stats;
    state.collabs = collabs.collabs || [];
    if (changed) renderAll();
    $("#updated").textContent = `Updated ${ago(stats.generated_utc)}`;
    $("#updated").title = new Date(stats.generated_utc).toString();
  } catch (err) {
    $("#updated").textContent = "Couldn't load data/stats.json — run sync.py or backfill.py first.";
    console.error(err);
  }
}

const upcomingCollabs = () => {
  const cutoff = Date.now() - 6 * 3600e3;
  return state.collabs
    .filter((c) => c.status === "live" || ((c.status === "scheduled" || c.status === "cancelled") && toDate(c.start_utc) >= cutoff))
    .sort((a, b) => a.start_utc.localeCompare(b.start_utc));
};
const liveCollab = () => state.collabs.find((c) => c.status === "live");
const latestCompleted = () => state.collabs.find((c) => c.status === "completed");
const completedCounts = () => Object.fromEntries((state.stats?.leaderboard || []).map((r) => [r.partner, r.total_collabs]));

/* ---------------------------------------------------------------- render */

function renderAll() {
  renderStats();
  renderUpcoming();
  renderNext();
  renderLeaderboard();
  renderYears();
  renderHistory();
  renderLiveInfo();
}

function renderStats() {
  const s = state.stats.summary;
  const items = [
    ["hl", s.total_recollabers, `Recollabers (${s.recollab_rate_pct}%)`],
    ["", s.total_unique_partners, "Unique partners"],
    ["", s.total_completed_collab_streams, `Collab streams (${s.exact_time_streams} exact)`],
    ["", s.upcoming_collab_streams, "Upcoming"],
    ["", `${s.neuro_recollabers}/${s.neuro_unique_partners}`, "Neuro recollabers"],
    ["", `${s.evil_recollabers}/${s.evil_unique_partners}`, "Evil recollabers"],
    ["", s.collabed_with_both_twins, "Met both twins"],
    ["", s.one_time_partners, "One-time partners"],
  ];
  $("#stats").innerHTML = items.map(([cls, v, label]) => `<div class="stat ${cls}"><b>${esc(v)}</b><span>${esc(label)}</span></div>`).join("");
}

function partnerChips(list) {
  const counts = completedCounts();
  return list.map((p) => {
    const n = counts[p] || 0;
    const tag = n === 0 ? ' <span class="tag new">first collab</span>' : n === 1 ? ' <span class="tag">→ recollab</span>' : "";
    const active = state.selectedPartner === p ? "active" : "";
    return `<span class="chip ${n >= 2 ? "rec" : ""} ${active}" data-partner="${esc(p)}">${esc(p)}${tag}</span>`;
  }).join("");
}

function googleEventUrl(c) {
  const start = toDate(c.start_utc);
  const end = new Date(start.getTime() + 3 * 3600e3);
  const f = (d) => d.toISOString().replace(/[-:]/g, "").replace(/\.\d{3}/, "");
  const p = new URLSearchParams({
    action: "TEMPLATE",
    text: `${HOSTS[c.host]?.label || c.host} × ${c.partners.join(", ")}`,
    dates: `${f(start)}/${f(end)}`,
    details: `${c.title || ""}\nWatch: https://www.twitch.tv/${CHANNEL}`,
    location: `https://www.twitch.tv/${CHANNEL}`,
  });
  return `https://calendar.google.com/calendar/render?${p}`;
}

function deleteButton(c) {
  if (!state.localApi || c.source !== "manual") return "";
  return `<button class="btn small ghost danger" data-del="${c.id}" title="Delete manual entry">🗑</button>`;
}

function renderUpcoming() {
  const list = upcomingCollabs();
  $("#tzNote").textContent = Intl.DateTimeFormat().resolvedOptions().timeZone;
  const sec = $("#upcomingSection");
  if (!list.length) {
    sec.hidden = true;
    return;
  }
  sec.hidden = false;
  $("#upcomingCount").textContent = `${list.length} scheduled`;
  $("#upcoming").innerHTML = list.map((c) => {
    const w = when(c);
    const d = toDate(c.start_utc);
    const status = c.status === "live"
      ? '<span class="badge live">● Live</span>'
      : c.status === "cancelled"
      ? '<span class="badge">Cancelled</span>'
      : `<span class="muted small">${esc(ago(c.start_utc))}</span>`;
    return `<div class="item ${c.status}">
      <div class="when"><b>${esc(isExact(c) ? fmtWeekday.format(d) : w.date)}</b><span class="muted small">${esc(isExact(c) ? `${w.date} · ${w.time}` : w.time)}</span></div>
      <div>${hostChip(c.host)} ${partnerChips(c.partners)}<div class="title">${esc(c.title)}</div></div>
      <div class="links">${status}
        ${c.status === "live" ? `<a class="btn small" href="https://www.twitch.tv/${CHANNEL}" target="_blank" rel="noopener">Watch ↗</a>` : ""}
        ${c.status === "scheduled" && isExact(c) ? `<a class="btn small ghost" href="${googleEventUrl(c)}" target="_blank" rel="noopener">+ Google Cal</a>` : ""}
        ${deleteButton(c)}
      </div>
    </div>`;
  }).join("");
}

let countdownTimer = null;
function renderNext() {
  clearInterval(countdownTimer);
  const live = liveCollab();
  const next = live || upcomingCollabs().find((c) => c.status === "scheduled" && toDate(c.start_utc) > Date.now() - 3600e3);
  const body = $("#nextBody");
  body.className = "";

  if (!next) {
    $("#nextTitle").textContent = "Schedule";
    const last = latestCompleted();
    const lastHtml = last
      ? `<div class="latest-box">
          <div class="label">Most recent collab · ${esc(ago(last.start_utc))}</div>
          <div>${hostChip(last.host)} ${last.partners.map((p) => `<span class="chip ${state.selectedPartner === p ? "active" : ""}" data-partner="${esc(p)}">${esc(p)}</span>`).join("")}
            ${last.vod_url ? `<a class="small" href="${esc(last.vod_url)}" target="_blank" rel="noopener">VOD ↗</a>` : ""}
          </div>
          <div class="muted small">${esc(last.title)} (${esc(when(last).date)}${isExact(last) ? " · " + esc(when(last).time) : ""})</div>
        </div>`
      : "";
    body.innerHTML = `<div class="muted small">No upcoming collab titled on Twitch right now.${state.localApi ? ' Announced on Discord/X? Use <b>+ Log collab</b> above.' : ""}</div>${lastHtml}`;
    return;
  }

  $("#nextTitle").textContent = next.status === "live" ? "Live collab" : "Next collab";
  const w = when(next);
  const head = `<div class="next-who">${hostChip(next.host)} × ${esc(next.partners.join(", "))}</div>
    <div class="muted small">${esc(next.title)}</div>`;
  if (next.status === "live") {
    body.innerHTML = `${head}<p><span class="badge live">● Live now</span> since ${esc(w.time)}</p>`;
    return;
  }
  if (!isExact(next)) {
    body.innerHTML = `${head}<p class="muted small">Scheduled for <b>${esc(w.date)}</b> (exact time TBA)</p>`;
    return;
  }
  body.innerHTML = `${head}<div class="countdown" id="cd"></div><div class="muted small">${esc(w.date)} · ${esc(w.time)}</div>`;
  const tick = () => {
    const ms = toDate(next.start_utc) - Date.now();
    const s = Math.max(0, Math.floor(ms / 1000));
    const parts = [["days", Math.floor(s / 86400)], ["hrs", Math.floor((s % 86400) / 3600)], ["min", Math.floor((s % 3600) / 60)], ["sec", s % 60]];
    const cd = $("#cd");
    if (cd) cd.innerHTML = parts.map(([l, v]) => `<div><b>${String(v).padStart(2, "0")}</b><span>${l}</span></div>`).join("");
    maybeNotifySoon(next, ms);
  };
  tick();
  countdownTimer = setInterval(tick, 1000);
}

function splitBar(r, scaleMax) {
  const total = r.total_collabs || 1;
  const both = r.with_both ?? Math.max(0, r.with_neuro + r.with_evil - total);
  const sNeuro = r.solo_neuro ?? Math.max(0, r.with_neuro - both);
  const sEvil = r.solo_evil ?? Math.max(0, r.with_evil - both);
  const widthPct = Math.max(6, (total / scaleMax) * 100);
  const tip = `${sNeuro} Neuro · ${both} Both twins · ${sEvil} Evil`;
  return `<div class="split-bar" style="width:${widthPct}%" title="${esc(tip)}">
    <span class="neuro-b" style="width:${(sNeuro / total) * 100}%"></span>
    <span class="both-b" style="width:${(both / total) * 100}%"></span>
    <span class="evil-b" style="width:${(sEvil / total) * 100}%"></span>
  </div>`;
}

function renderLeaderboard() {
  const q = $("#lbSearch").value.trim().toLowerCase();
  const rows = (state.stats.leaderboard || []).filter((r) => {
    if (q && !r.partner.toLowerCase().includes(q) && !(r.twitch_handle || "").includes(q)) return false;
    if (state.lbFilter === "neuro") return r.with_neuro > 0;
    if (state.lbFilter === "evil") return r.with_evil > 0;
    if (state.lbFilter === "rec") return r.is_recollaber;
    return true;
  });

  const max = Math.max(1, ...rows.map((r) => r.total_collabs));
  const dir = state.lbAsc ? 1 : -1;
  const k = state.lbSort;
  rows.sort((a, b) => {
    const av = a[k] ?? "";
    const bv = b[k] ?? "";
    const cmp = typeof av === "number" ? av - bv : String(av).localeCompare(String(bv));
    return cmp * dir || b.total_collabs - a.total_collabs || a.first_collab_utc.localeCompare(b.first_collab_utc);
  });

  // Update header sort arrows
  document.querySelectorAll("#leaderboard th.sortable").forEach((th) => {
    const base = th.dataset.label || (th.dataset.label = th.textContent.replace(/\s*[↓↑]$/, ""));
    const on = th.dataset.sort === k;
    th.classList.toggle("active-sort", on);
    th.textContent = on ? `${base} ${state.lbAsc ? "↑" : "↓"}` : base;
  });

  $("#leaderboard tbody").innerHTML = rows.map((r, i) => `
    <tr data-partner="${esc(r.partner)}" class="${state.selectedPartner === r.partner ? "selected" : ""}">
      <td class="muted">${i + 1}</td>
      <td>${r.twitch_handle ? `<a href="https://www.twitch.tv/${esc(r.twitch_handle)}" target="_blank" rel="noopener" onclick="event.stopPropagation()">${esc(r.partner)}</a>` : esc(r.partner)}
        ${r.is_recollaber ? ' <span class="tag">recollaber</span>' : ""}
        ${splitBar(r, max)}</td>
      <td class="num"><b>${r.total_collabs}</b></td>
      <td class="num neuro-t">${r.with_neuro}</td>
      <td class="num evil-t">${r.with_evil}</td>
      <td class="muted">${esc(fmtDateUTC.format(toDate(r.first_collab_utc)))}</td>
      <td class="muted">${esc(fmtDateUTC.format(toDate(r.latest_collab_utc)))}</td>
    </tr>`).join("") || `<tr><td colspan="7" class="muted">No partners match.</td></tr>`;
}

function renderYears() {
  const sel = $("#histYear");
  const cur = sel.value;
  const years = [...new Set(state.collabs.map((c) => c.start_utc.slice(0, 4)))].sort().reverse();
  sel.innerHTML = `<option value="">All years</option>` + years.map((y) => `<option ${y === cur ? "selected" : ""}>${y}</option>`).join("");
}

function renderPartnerBanner() {
  const banner = $("#partnerBanner");
  const p = state.selectedPartner;
  if (!p) {
    banner.hidden = true;
    return;
  }
  const row = (state.stats?.leaderboard || []).find((r) => r.partner === p);
  const meta = row
    ? `${row.total_collabs} completed (${row.with_neuro} Neuro, ${row.with_evil} Evil)`
    : "upcoming partner";
  banner.hidden = false;
  banner.innerHTML = `<span>Showing collabs with <b>${esc(p)}</b> <span class="muted">· ${esc(meta)}</span></span>
    <button type="button" id="clearPartner" class="btn small ghost">✕ Clear filter</button>`;
  $("#clearPartner").onclick = () => selectPartner(null);
}

function renderHistory() {
  renderPartnerBanner();
  const q = $("#histSearch").value.trim().toLowerCase();
  const year = $("#histYear").value;
  const list = state.collabs.filter((c) => {
    if (c.status !== "completed") return false;
    if (state.selectedPartner && !c.partners.includes(state.selectedPartner)) return false;
    if (state.histFilter !== "all" && c.host !== state.histFilter) return false;
    if (year && !c.start_utc.startsWith(year)) return false;
    if (q && !c.partners.some((p) => p.toLowerCase().includes(q)) && !(c.title || "").toLowerCase().includes(q)) return false;
    return true;
  });
  $("#histCount").textContent = `(${list.length})`;
  let lastYear = "";
  const html = list.map((c) => {
    const y = c.start_utc.slice(0, 4);
    const yh = y !== lastYear ? `<div class="year">${y}</div>` : "";
    lastYear = y;
    const w = when(c);
    return `${yh}<div class="tl">
      <div class="d">${esc(w.date)}<small>${esc(w.time)}</small></div>
      <div>
        <span class="tl-actions">
          ${c.vod_url ? `<a class="small" href="${esc(c.vod_url)}" target="_blank" rel="noopener">VOD ↗</a>` : ""}
          ${deleteButton(c)}
        </span>
        ${hostChip(c.host)} ${c.partners.map((p) => `<span class="chip ${state.selectedPartner === p ? "active" : ""}" data-partner="${esc(p)}">${esc(p)}</span>`).join("")}
        <div class="t">${esc(c.title)}</div>
      </div>
    </div>`;
  }).join("");
  $("#history").innerHTML = html || `<div class="empty">No collabs match these filters.</div>`;
}

/* --------------------------------------------------------- Twitch embed */

let embed = null;
function applyPlayerVisibility() {
  const container = $("#twitch-embed");
  const card = container.closest(".live-card");
  $("#liveGrid").classList.toggle("collapsed", state.hidePlayer);
  card.classList.toggle("player-hidden", state.hidePlayer);
  container.hidden = state.hidePlayer || location.protocol === "file:";
  $("#chatToggle").hidden = state.hidePlayer;
  $("#playerToggle").textContent = state.hidePlayer ? "Show player" : "Hide player";
}

function loadTwitch() {
  const container = $("#twitch-embed");
  applyPlayerVisibility();
  if (location.protocol === "file:") {
    $("#embedFallback").hidden = false;
    setBadge(null);
    return;
  }
  const make = () => {
    if (state.hidePlayer) {
      container.innerHTML = "";
      return;
    }
    container.innerHTML = "";
    container.classList.toggle("with-chat", state.chat);
    $("#chatToggle").textContent = state.chat ? "Hide chat" : "Show chat";
    embed = new window.Twitch.Embed("twitch-embed", {
      width: "100%",
      height: "100%",
      channel: CHANNEL,
      layout: state.chat ? "video-with-chat" : "video",
      autoplay: false,
      muted: true,
      parent: [location.hostname],
    });
    embed.addEventListener(window.Twitch.Embed.VIDEO_READY, () => {
      const player = embed.getPlayer();
      player.addEventListener(window.Twitch.Player.ONLINE, () => setBadge(true));
      player.addEventListener(window.Twitch.Player.OFFLINE, () => setBadge(false));
    });
  };
  loadTwitch.remake = make;
  if (state.hidePlayer) {
    setBadge(null);
    return;
  }
  if (window.Twitch?.Embed) return make();
  const s = document.createElement("script");
  s.src = "https://embed.twitch.tv/embed/v1.js";
  s.onload = make;
  s.onerror = () => { container.hidden = true; $("#embedFallback").hidden = false; setBadge(null); };
  document.head.appendChild(s);
}

function setBadge(online) {
  const prev = state.twitchOnline;
  state.twitchOnline = online;
  const b = $("#liveBadge");
  const isLive = online || Boolean(liveCollab());
  b.className = `badge ${isLive ? "live" : "offline"}`;
  b.textContent = isLive ? "● Live" : online === null ? "● Player hidden" : "● Offline";
  renderLiveInfo();
  if (online && prev === false) {
    notify("vedal987 just went live!", liveCollab() ? `Collab: ${liveCollab().partners.join(", ")}` : "Tune in on Twitch.", "live-" + new Date().toDateString());
  }
}

function renderLiveInfo() {
  const live = liveCollab();
  const el = $("#liveInfo");
  if (live) {
    el.innerHTML = `${hostChip(live.host)} collab with <b>${esc(live.partners.join(", "))}</b> — ${esc(live.title)}`;
  } else if (state.twitchOnline) {
    el.textContent = "vedal987 is live — no collab partner detected in the current title.";
  } else {
    const next = upcomingCollabs().find((c) => c.status === "scheduled");
    el.textContent = next
      ? `Offline · Next collab ${ago(next.start_utc)} with ${next.partners.join(", ")}.`
      : "Offline · Player goes live automatically when vedal987 starts streaming.";
  }
}

/* -------------------------------------------------------- notifications */

function notify(title, body, key) {
  if (!("Notification" in window) || Notification.permission !== "granted" || state.notified.has(key)) return;
  state.notified.add(key);
  localStorage.setItem("notified", JSON.stringify([...state.notified].slice(-50)));
  try { new Notification(title, { body, icon: "icons/icon-192.png", tag: key }); } catch { /* mobile SW fallback */ }
}

function maybeNotifySoon(c, msLeft) {
  if (msLeft > 0 && msLeft <= 15 * 60e3) {
    notify(`Collab in ${Math.ceil(msLeft / 60e3)} min`, `${HOSTS[c.host]?.label} × ${c.partners.join(", ")}`, `soon-${c.uid}`);
  }
}

function updateNotifyBtn() {
  const btn = $("#notifyBtn");
  if (!("Notification" in window)) { btn.hidden = true; return; }
  btn.textContent = Notification.permission === "granted" ? "🔔 Alerts on" : "🔔 Notify me";
  btn.disabled = Notification.permission === "denied";
}

/* --------------------------------------------------- calendar & RSS UI */

function applyCalendarLinks(publicBaseOverride = null) {
  const localBase = new URL("data/", location.href);
  const localHttp = (f) => new URL(f, localBase).href;

  const isLocalHost = ["localhost", "127.0.0.1", ""].includes(location.hostname) || /^(10|192\.168|172\.(1[6-9]|2\d|3[01]))\./.test(location.hostname);
  const pubBase = publicBaseOverride ? new URL(publicBaseOverride) : localBase;
  const hasPublicFeed = !isLocalHost || Boolean(publicBaseOverride);

  const pubHttp = (f) => new URL(f, pubBase).href;
  const pubWebcal = (f) => pubHttp(f).replace(/^https?:/, "webcal:");
  const calName = encodeURIComponent("Neuro & Evil Collabs");
  const encWebcal = encodeURIComponent(pubWebcal("upcoming.ics"));

  // Same-origin links so `<a download>` always downloads cleanly in browsers
  $("#calDownload").href = localHttp("upcoming.ics");
  $("#calAllDownload").href = localHttp("collabs.ics");
  $("#rssOpen").href = localHttp("feed.xml");

  // Copy buttons use public HTTPS feed when available so pasting into Outlook/Google/Discord works from localhost too
  $("#copyCalUrl").onclick = () => copyText(pubHttp("upcoming.ics"), "calendar feed URL");
  $("#copyRssUrl").onclick = () => copyText(pubHttp("feed.xml"), "RSS feed URL");

  const cloudLinks = [
    ["#calGoogle", `https://calendar.google.com/calendar/r?cid=${encWebcal}`],
    ["#calOutlook", `https://outlook.live.com/owa/?path=/calendar/action/compose&rru=addsubscription&url=${encWebcal}&name=${calName}`],
    ["#calOutlook365", `https://outlook.office.com/owa/?path=/calendar/action/compose&rru=addsubscription&url=${encWebcal}&name=${calName}`],
    ["#calApple", pubWebcal("upcoming.ics")],
    ["#calAllSub", pubWebcal("collabs.ics")],
  ];

  const note = $("#calNote");
  if (hasPublicFeed) {
    for (const [id, url] of cloudLinks) {
      const a = $(id);
      a.classList.remove("disabled");
      a.href = url;
      a.removeAttribute("title");
    }
    if (isLocalHost) {
      note.hidden = false;
      note.textContent = `Subscriptions connect to your live GitHub Pages feed (${pubBase.hostname}). After logging a collab locally, click "☁ Publish" to push it online.`;
    } else {
      note.hidden = true;
    }
  } else {
    for (const [id] of cloudLinks) {
      const a = $(id);
      a.classList.add("disabled");
      a.removeAttribute("href");
      a.title = "Requires a public HTTPS URL (deploy to GitHub Pages first)";
    }
    note.hidden = false;
    note.textContent = "Outlook & Google Calendar fetch feeds from the cloud and can't reach localhost. Use Download (.ics) to import now, or deploy to GitHub Pages for live subscriptions.";
  }
}

function setupCalendar() {
  applyCalendarLinks(state.publicDataUrl);

  const toggleMenu = (open) => {
    $("#calMenu").hidden = !open;
    $("#calBtn").setAttribute("aria-expanded", String(open));
  };
  $("#calBtn").addEventListener("click", (e) => { e.stopPropagation(); toggleMenu($("#calMenu").hidden); });
  document.addEventListener("click", (e) => { if (!$("#calMenu").contains(e.target)) toggleMenu(false); });
}

/* --------------------------------------------------- local sync & modal */

function setupLocalActions() {
  const dlg = $("#addDialog");
  const startInput = $("#fStart");
  const dateOnlyBox = $("#fDateOnly");

  const setDefaultLocalTime = () => {
    const d = new Date();
    d.setMinutes(0, 0, 0);
    d.setHours(d.getHours() + 2);
    const localIso = new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString();
    startInput.type = dateOnlyBox.checked ? "date" : "datetime-local";
    startInput.value = dateOnlyBox.checked ? localIso.slice(0, 10) : localIso.slice(0, 16);
    $("#fTzLabel").textContent = dateOnlyBox.checked ? "(UTC date)" : `(${Intl.DateTimeFormat().resolvedOptions().timeZone})`;
  };

  dateOnlyBox.addEventListener("change", () => {
    const cur = startInput.value;
    if (dateOnlyBox.checked) {
      startInput.type = "date";
      startInput.value = cur.slice(0, 10);
      $("#fTzLabel").textContent = "(UTC date)";
    } else {
      startInput.type = "datetime-local";
      startInput.value = cur ? `${cur.slice(0, 10)}T19:00` : "";
      $("#fTzLabel").textContent = `(${Intl.DateTimeFormat().resolvedOptions().timeZone})`;
    }
  });

  $("#addBtn").addEventListener("click", () => {
    setDefaultLocalTime();
    dlg.showModal();
    $("#fPartners").focus();
  });
  $("#closeModal").onclick = () => dlg.close();
  $("#cancelModal").onclick = () => dlg.close();

  $("#addForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const raw = startInput.value;
    const isDate = dateOnlyBox.checked || raw.length <= 10;
    const startUtc = isDate ? `${raw.slice(0, 10)}T00:00:00Z` : new Date(raw).toISOString();
    const payload = {
      partners: $("#fPartners").value,
      start_utc: startUtc,
      time_precision: isDate ? "date_only" : "exact",
      host: $("#fHost").value,
      status: $("#fStatus").value || undefined,
      title: $("#fTitle").value,
      vod_url: $("#fVod").value,
    };
    const res = await fetch("api/collabs", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const out = await res.json();
    if (!res.ok || !out.ok) {
      toast(out.error || "Failed to save collab");
      return;
    }
    dlg.close();
    $("#addForm").reset();
    toast("Collab saved & calendar feeds updated!");
    await probeCapabilities();
    await loadData(true);
  });

  $("#syncBtn").addEventListener("click", async () => {
    const btn = $("#syncBtn");
    btn.disabled = true;
    btn.textContent = "↻ Syncing…";
    try {
      const res = await fetch("api/sync", { method: "POST" });
      const out = await res.json();
      await probeCapabilities();
      await loadData(true);
      toast(out.ok ? "Synced latest Twitch data!" : `Sync failed: ${out.message || res.status}`);
    } catch (err) {
      toast(`Sync error: ${err.message}`);
    } finally {
      btn.disabled = false;
      btn.textContent = "↻ Sync now";
    }
  });

  $("#publishBtn").addEventListener("click", async () => {
    const btn = $("#publishBtn");
    btn.disabled = true;
    btn.textContent = "☁ Publishing…";
    try {
      const res = await fetch("api/publish", { method: "POST" });
      const out = await res.json();
      await probeCapabilities();
      toast(out.ok ? (out.message || "Published to GitHub!") : `Publish failed: ${out.message || res.status}`);
    } catch (err) {
      toast(`Publish error: ${err.message}`);
    } finally {
      btn.disabled = false;
      btn.textContent = "☁ Publish";
    }
  });
}

/* ---------------------------------------------------------------- PWA */

let deferredInstall = null;
function setupPWA() {
  if ("serviceWorker" in navigator && location.protocol !== "file:") {
    navigator.serviceWorker.register("sw.js").catch((e) => console.warn("SW registration failed", e));
  }
  window.addEventListener("beforeinstallprompt", (e) => {
    e.preventDefault();
    deferredInstall = e;
    $("#installBtn").hidden = false;
  });
  $("#installBtn").addEventListener("click", async () => {
    if (!deferredInstall) return;
    deferredInstall.prompt();
    await deferredInstall.userChoice;
    deferredInstall = null;
    $("#installBtn").hidden = true;
  });
  window.addEventListener("appinstalled", () => toast("Installed! Find “Neuro Collabs” in your apps."));
}

/* -------------------------------------------------------------- events */

function bindSeg(id, key, render) {
  $(id).addEventListener("click", (e) => {
    const btn = e.target.closest("button");
    if (!btn) return;
    $(id).querySelectorAll("button").forEach((b) => b.classList.toggle("on", b === btn));
    state[key] = btn.dataset.v;
    if (id === "#lbFilter") {
      state.lbSort = state.lbFilter === "neuro" ? "with_neuro" : state.lbFilter === "evil" ? "with_evil" : "total_collabs";
      state.lbAsc = false;
    }
    render();
  });
}

function selectPartner(name) {
  state.selectedPartner = state.selectedPartner === name ? null : name;
  renderLeaderboard();
  renderHistory();
  renderUpcoming();
  renderNext();
  if (state.selectedPartner) {
    $("#historyCard").scrollIntoView({ behavior: "smooth", block: "nearest" });
  }
}

function init() {
  bindSeg("#lbFilter", "lbFilter", renderLeaderboard);
  bindSeg("#histFilter", "histFilter", renderHistory);
  $("#lbSearch").addEventListener("input", renderLeaderboard);
  $("#histSearch").addEventListener("input", renderHistory);
  $("#histYear").addEventListener("change", renderHistory);

  $("#leaderboard thead").addEventListener("click", (e) => {
    const th = e.target.closest("th.sortable");
    if (!th) return;
    const col = th.dataset.sort;
    if (state.lbSort === col) {
      state.lbAsc = !state.lbAsc;
    } else {
      state.lbSort = col;
      state.lbAsc = col === "partner" || col === "first_collab_utc";
    }
    renderLeaderboard();
  });

  document.addEventListener("click", async (e) => {
    const del = e.target.closest("[data-del]");
    if (del) {
      e.stopPropagation();
      if (!confirm("Delete this manually logged collab?")) return;
      const res = await fetch(`api/collabs/${del.dataset.del}`, { method: "DELETE" });
      if (res.ok) {
        toast("Deleted manual collab");
        await probeCapabilities();
        await loadData(true);
      }
      return;
    }
    const el = e.target.closest("[data-partner]");
    if (el) selectPartner(el.dataset.partner);
  });

  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      $("#calMenu").hidden = true;
      $("#calBtn").setAttribute("aria-expanded", "false");
      if (state.selectedPartner && !$("#addDialog").open) selectPartner(null);
    }
  });

  $("#chatToggle").addEventListener("click", () => {
    state.chat = !state.chat;
    localStorage.setItem("chat", state.chat ? "1" : "0");
    loadTwitch.remake?.();
  });

  $("#playerToggle").addEventListener("click", () => {
    state.hidePlayer = !state.hidePlayer;
    localStorage.setItem("hidePlayer", state.hidePlayer ? "1" : "0");
    loadTwitch();
  });

  $("#notifyBtn").addEventListener("click", async () => {
    if (!("Notification" in window)) return;
    await Notification.requestPermission();
    updateNotifyBtn();
    if (Notification.permission === "granted") {
      toast("Alerts enabled: 15 min before a collab and when vedal987 goes live.");
    }
  });

  updateNotifyBtn();
  setupCalendar();
  setupLocalActions();
  setupPWA();
  probeCapabilities();
  loadTwitch();
  loadData();
  setInterval(loadData, REFRESH_MS);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) loadData(); });
}

init();
