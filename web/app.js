/* MedHead front-end: vanilla JS, no build step, no external requests. */
(() => {
'use strict';

const $ = (s, r = document) => r.querySelector(s);
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const inr = n => '₹' + Math.round(n).toLocaleString('en-IN');
const num = n => Math.round(n).toLocaleString('en-IN');
const SEV = {critical: 3, warning: 2, watch: 1, ok: 0};
const COLOR = {critical: 'var(--critical)', warning: 'var(--warning)', watch: 'var(--watch)', ok: 'var(--ok)'};
const LABEL = {critical: 'Critical', warning: 'Warning', watch: 'Watch', ok: 'Healthy'};
const MON = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
const API_BASE = ['127.0.0.1', 'localhost'].includes(location.hostname) ? '' : 'http://127.0.0.1:8000';

const S = {snap: null, view: 'pulse', mode: 'now', fac: 'all', riskOnly: false, exFilter: 'loss', by: '', user: null, authTab: 'login', authOrg: 'hospital', focus: null, detail: null, lastTrigger: null};
try {
  S.by = localStorage.getItem('mf_by') || '';
  S.theme = localStorage.getItem('mf_theme') || '';
  S.user = JSON.parse(localStorage.getItem('mf_user') || 'null');
  if (S.user && S.user.full_name) S.by = `${S.user.full_name} (${S.user.org_name})`;
} catch (e) {}

const IC = {
  pulse: '<path d="M3 12h4l3-8 4 16 3-8h4"/>',
  runway: '<path d="M4 6h12M4 12h16M4 18h9"/><path d="M16 4v4M20 10v4M13 16v4"/>',
  swap: '<path d="M7 7h12l-3-3M17 17H5l3 3"/>',
  cart: '<path d="M3 4h2l2.4 11h10.2L20 8H6.2"/><circle cx="9" cy="19" r="1.4"/><circle cx="17" cy="19" r="1.4"/>',
  hourglass: '<path d="M6 3h12M6 21h12M7 3c0 5 5 6 5 9s-5 4-5 9M17 3c0 5-5 6-5 9s5 4 5 9"/>',
  lab: '<path d="M9 3h6M10 3v6l-5 9a2 2 0 0 0 2 3h10a2 2 0 0 0 2-3l-5-9V3"/><path d="M8 15h8"/>',
  clock: '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
  trend: '<path d="M3 17l6-6 4 4 8-9"/><path d="M15 6h6v6"/>',
  calendar: '<rect x="3" y="5" width="18" height="16" rx="3"/><path d="M3 10h18M8 3v4M16 3v4"/>',
  noise: '<path d="M3 12h2l2-6 3 12 3-9 2 5 2-2h4"/>',
  truck: '<path d="M2 6h11v10H2zM13 10h4l4 3v3h-8"/><circle cx="7" cy="18" r="1.8"/><circle cx="17" cy="18" r="1.8"/>',
  check: '<path d="M5 12l5 5 9-10"/>',
  sun: '<circle cx="12" cy="12" r="4"/><path d="M12 2v3M12 19v3M2 12h3M19 12h3M5 5l2 2M17 17l2 2M19 5l-2 2M7 17l-2 2"/>',
  arrow: '<path d="M4 12h15M14 6l6 6-6 6"/>',
  play: '<path d="M7 4l13 8-13 8z"/>',
  download: '<path d="M12 3v12M7 10l5 5 5-5M4 20h16"/>',
  user: '<circle cx="12" cy="8" r="4"/><path d="M5 20a7 7 0 0 1 14 0"/>',
  building: '<path d="M4 21V5a2 2 0 0 1 2-2h12a2 2 0 0 1 2 2v16"/><path d="M9 21v-4h6v4M9 8h2M13 8h2M9 12h2M13 12h2"/>',
};
const ic = (n, cls = '') => `<svg class="${cls}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${IC[n] || ''}</svg>`;

/* ---------------------------------------------------------------- api */
let busy = 0;
async function api(path, body) {
  busy++; $('#loading').hidden = false;
  try {
    const opt = body === undefined ? {} : {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(Object.assign({by: S.by}, body))};
    const r = await fetch(`${API_BASE}${path}`, opt);
    const data = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(data.error || ('Request failed (' + r.status + ')'));
    return data;
  } finally { if (--busy === 0) $('#loading').hidden = true; }
}
function toast(msg, err) {
  const t = document.createElement('div'); t.className = 'toast' + (err ? ' err' : ''); t.textContent = msg;
  $('#toasts').appendChild(t); setTimeout(() => t.remove(), err ? 6000 : 3600);
}
async function act(fn, okMsg) {
  try { const r = await fn(); await load(); if (okMsg) toast(typeof okMsg === 'function' ? okMsg(r) : okMsg); return r; }
  catch (e) { toast(e.message, true); try { await load(); } catch (_) {} }
}
async function load() {
  S.snap = await api('/api/snapshot');
  render();
  if (S.detail) openCell(S.detail.f, S.detail.m, true);
}

/* ---------------------------------------------------------------- helpers */
const fac = id => S.snap.facilities.find(f => f.id === id);
const med = id => S.snap.medicines.find(m => m.id === id);
function addDays(iso, n) { const d = new Date(iso + 'T00:00:00Z'); d.setUTCDate(d.getUTCDate() + n); return d; }
const dshort = d => d.getUTCDate() + ' ' + MON[d.getUTCMonth()];
const isoShort = iso => { const d = new Date(iso + 'T00:00:00Z'); return dshort(d); };
const dayWord = c => c === null || c === undefined ? '90+ d' : (c === 0 ? 'today' : c + ' d');
const pill = (s, txt) => `<span class="pill ${s}">${esc(txt || LABEL[s] || s)}</span>`;
const dot = s => `<i class="dot ${s}"></i>`;
function cells() { return Object.entries(S.snap.grid).map(([k, g]) => { const [f, m] = k.split('|'); return Object.assign({key: k, f, m}, g); }); }
function view(c) { return S.mode === 'plan' ? {status: c.final.status, cover: c.final.cover} : {status: c.status, cover: c.cover}; }

/* runway: the signature visual. Bar = days of cover, whisker = 80% range, tick = supplier lead time */
function runway(c, W = 190) {
  const hz = S.snap.meta.horizon, H = 30, now = S.mode === 'now';
  const v = view(c), x = d => Math.max(0, Math.min(W, d / hz * W));
  const end = v.cover === null ? W : Math.max(3, x(v.cover));
  const col = COLOR[v.status];
  let s = `<svg class="rw" width="${W + 46}" height="${H}" viewBox="0 0 ${W + 46} ${H}" role="img" aria-label="${LABEL[v.status]}, cover ${dayWord(v.cover)}">`;
  s += `<rect x="0" y="7" width="${W}" height="11" rx="5.5" style="fill:var(--track)"/>`;
  s += `<rect x="0" y="7" width="${end}" height="11" rx="5.5" style="fill:${col}"/>`;
  if (now && c.cover !== null) {
    const a = x(c.early ?? 0), b = c.late === null ? W : x(c.late);
    s += `<path d="M${a} 24h${Math.max(2, b - a)}M${a} 21v6M${Math.max(a + 2, b)} 21v6" style="stroke:${col};stroke-width:1.6;fill:none"/>`;
  }
  if (now && c.cover === null && c.wasted >= 1) s += `<circle cx="${W - 6}" cy="12.5" r="3" style="fill:var(--plum)"/>`;
  const lx = x(c.L);
  s += `<path d="M${lx} 2v21" class="tick"/><path d="M${lx - 3} 2h6l-3 4z" style="fill:var(--ink)"/>`;
  s += `<text x="${W + 6}" y="17">${v.cover === null ? '90+' : v.cover + 'd'}</text></svg>`;
  return s;
}

/* ---------------------------------------------------------------- shell */
const NAV = [
  ['pulse', 'Pulse', 'pulse'], ['runway', 'Runway', 'runway'], ['transfers', 'Transfers', 'swap'],
  ['orders', 'Orders', 'cart'], ['expiry', 'Expiry', 'hourglass'], ['lab', 'Lab', 'lab'],
];
function renderRail() {
  const k = S.snap.kpis, pend = {transfers: k.transfers, orders: k.po_lines};
  const u = S.user;
  const initials = u
    ? u.full_name.split(/\s+/).map(p => p[0]).slice(0, 2).join('').toUpperCase()
    : '';
  const authFooter = u
    ? `<button class="acct-btn signed" data-act="open-auth" title="${esc(u.org_name)} (${esc(u.org_type)})">
         <span class="avatar">${esc(initials || 'MF')}</span>
         <span class="acct-name">${esc(u.full_name.split(' ')[0])}</span>
         <span class="acct-tag ${esc(u.org_type)}">${u.org_type === 'hospital' ? 'Hospital' : 'Pharmacy'}</span>
       </button>`
    : `<button class="acct-btn" data-act="open-auth" title="Hospital or Pharmacy Login / Create Account">
         ${ic('user')}
         <span>Login / Sign up</span>
         <span class="acct-sub">Hospital · Pharmacy</span>
       </button>`;
  $('#rail').innerHTML = `<div class="brand" title="MedHead"><svg viewBox="0 0 32 32" fill="none" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"><path d="M4 17h6l3-8 5 15 3-7h7"/></svg></div>
  <nav class="nav" aria-label="Main">${NAV.map(([id, name, icon]) => `<button data-act="nav" data-v="${id}" ${S.view === id ? 'aria-current="page"' : ''}>${ic(icon)}${name}${pend[id] ? `<span class="badge">${pend[id]}</span>` : ''}</button>`).join('')}</nav>
  <div class="who"><button class="btn sm ghost" data-act="theme" title="Toggle theme">${ic('sun')}</button>
  <label>Approving as<input id="by" type="text" maxlength="30" placeholder="Your name" value="${esc(S.by)}"></label>
  ${authFooter}</div>`;
}
const TITLES = {
  pulse: ['MedHead - Network pulse', 'Where medicines will run short, what will expire, and what the platform proposes to do about it.'],
  runway: ['Stock runway', 'Days of cover per medicine and facility. The whisker is the 80% range; the tick is the supplier lead time.'],
  transfers: ['Transfer proposals', 'Surplus matched to predicted shortages. Every proposal is re-simulated at both ends before it reaches you.'],
  orders: ['Procurement plan', 'Orders sized after redistribution, so you only buy what the network cannot supply itself.'],
  expiry: ['Expiry ledger', 'Every batch that will not be consumed in time, and the best action for each.'],
  lab: ['Scenario lab', 'Stress-test the plan, then move the simulated clock forward and see how predictions held up.'],
};
function formatISTNow() {
  const now = new Date();
  const dstr = now.toLocaleDateString('en-GB', {
    weekday: 'short',
    day: 'numeric',
    month: 'short',
    year: 'numeric',
    timeZone: 'Asia/Kolkata'
  });
  const tstr = now.toLocaleTimeString('en-IN', {
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
    hour12: true,
    timeZone: 'Asia/Kolkata'
  });
  return `${dstr} · ${tstr} IST`;
}
function renderTop() {
  const m = S.snap.meta, [t, sub] = TITLES[S.view];
  $('#top').innerHTML = `<div><h1>${t}</h1><div class="sub">${sub}</div></div>
  <div class="ctrls"><span class="chip" id="ist-clock" title="Indian Standard Time (IST)">${formatISTNow()}</span>
  <span class="chip">${m.profile === 'brief' ? '3 facilities · 3 medicines' : '6 facilities · 14 medicines'}</span>
  ${false ? `<div class="seg" role="group" aria-label="View mode"><button data-act="mode" data-v="now" aria-pressed="${S.mode === 'now'}">Today</button><button data-act="mode" data-v="plan" aria-pressed="${S.mode === 'plan'}">With plan</button></div>` : ''}
  <button class="btn" data-act="advance" data-n="1" title="Move the simulation forward one day">${ic('play')}Next day</button></div>`;
  const b = $('#banner');
  b.innerHTML = m.scenario_active ? `<div class="banner"><span><b>Scenario active:</b> demand ×${m.scenario.demand_mult}${m.scenario.facility ? ' at ' + esc(fac(m.scenario.facility).short) : ' everywhere'}, supplier delay +${m.scenario.lead_delay} d. All figures below reflect it.</span><button class="btn sm" data-act="clear-scn">Clear scenario</button></div>` : '';
}

function render() {
  renderRail(); renderTop();
  const v = $('#view');
  v.innerHTML = ({pulse: vPulse, runway: vRunway, transfers: vTransfers, orders: vOrders, expiry: vExpiry, lab: vLab})[S.view]();
  if (S.focus) { const el = document.getElementById(S.focus); if (el) { el.scrollIntoView({behavior: 'smooth', block: 'center'}); el.style.outline = '2px solid var(--accent)'; } S.focus = null; }
}

/* ---------------------------------------------------------------- pulse */
function vPulse() {
  const k = S.snap.kpis, base = S.snap.baseline;
  const res = k.resilience, mx = Math.max(100, ...res);
  const bars = ['Now', 'After transfers', 'After orders'].map((l, i) => `<div class="st"><b>${res[i].toFixed(0)}</b><i style="height:${Math.max(6, res[i] / mx * 34)}px;background:${i === 2 ? 'var(--ok)' : i === 1 ? 'var(--teal)' : 'var(--muted)'}"></i>${l}</div>`).join('');
  const queue = cells().filter(c => c.status === 'critical' || c.status === 'warning')
    .sort((a, b) => (a.cover ?? 999) - (b.cover ?? 999) || b.risk - a.risk).slice(0, 8);
  const so = k.stockout14;
  return `<div class="pulse">
  <div class="card c-hero"><h2>Network resilience<span class="aside">0–100</span></h2>
    <div class="big">${res[0].toFixed(0)}<small>→ ${res[2].toFixed(0)} if the plan is approved</small></div>
    <div class="steps">${bars}</div></div>
  <div class="kpi-row">
    <div class="card"><div class="tile-label"><span>Predicted stock-outs in 14 days</span></div><div class="big">${so[0]}<small>→ ${so[2]}</small></div>
      <div class="muted" style="margin-top:8px;font-size:12.5px">${k.critical} critical, ${k.warning} warning positions across ${k.cells} stocked items</div></div>
    <div class="card"><div class="tile-label"><span>Stock that will expire unused</span></div><div class="big">${inr(k.expiry_value_before)}</div>
      <div style="margin-top:8px"><span class="delta">−${inr(k.expiry_saved_value)} avoidable</span></div></div>
    <div class="card"><div class="tile-label"><span>Plan awaiting approval</span></div><div class="big">${k.transfers + k.po_lines}<small>actions</small></div>
      <div class="muted" style="margin-top:8px;font-size:12.5px">${k.transfers} transfers (${inr(k.transfer_value)}) · ${k.po_lines} orders (${inr(k.po_cost)})</div></div>
  </div>
  <div class="card c-map"><h2>Supply network<span class="aside">${mapHint()}</span></h2>${mapSvg()}
    <div class="legend"><span>${dot('critical')} critical</span><span>${dot('warning')} warning</span><span>${dot('watch')} watch</span><span>${dot('ok')} healthy</span>
    <span><i class="dot teal"></i> transfer to prevent stock-out</span><span><i class="dot plum"></i> transfer to rescue expiring stock</span></div></div>
  <div class="card c-queue"><h2>Act first<span class="aside">${queue.length ? 'soonest stock-out' : ''}</span></h2>
    <div class="queue">${queue.length ? queue.map(c => `<button class="q-item" data-act="cell" data-f="${c.f}" data-m="${c.m}">${dot(c.status)}<span><span class="t">${esc(med(c.m).name)}</span><br><span class="s">${esc(fac(c.f).short)} · ${num(c.on_hand)} on hand</span></span><span class="when" style="color:${COLOR[c.status]}">${c.cover === null ? '90+ d' : c.cover === 0 ? 'today' : c.cover + ' d'}</span></button>`).join('') : '<div class="empty">No critical or warning positions. Network is healthy.</div>'}</div></div>
  <div class="card c-ins"><h2>What the platform sees</h2><div class="insights">${S.snap.insights.map(i => `<div class="ins ${i.tone}"><b>${esc(i.title)}</b><p>${esc(i.text)}</p></div>`).join('')}</div></div>
  <div class="card c-feed"><h2>Live feed<span class="aside">${S.snap.meta.day_count} days simulated</span></h2>${feed()}</div></div>`;
}
function mapHint() { return S.snap.transfers.length ? 'click a route to review it' : 'click a facility to filter'; }
function mapSvg() {
  const sx = x => 40 + x * 3.8, sy = y => 30 + y * 3.9;
  const fs = S.snap.facilities;
  let arcs = '', nodes = '';
  S.snap.transfers.forEach(t => {
    const a = fac(t.from), b = fac(t.to);
    const x1 = sx(a.x), y1 = sy(a.y), x2 = sx(b.x), y2 = sy(b.y);
    const mx = (x1 + x2) / 2, my = (y1 + y2) / 2, dx = x2 - x1, dy = y2 - y1, len = Math.hypot(dx, dy) || 1;
    const cx = mx - dy / len * 0.18 * len, cy = my + dx / len * 0.18 * len;
    const stock = t.lines.some(l => l.purpose === 'stockout');
    const d = `M${x1} ${y1}Q${cx} ${cy} ${x2} ${y2}`;
    arcs += `<path class="arc ${stock ? '' : 'expiry'}" d="${d}" stroke-width="${Math.min(6, 1.8 + t.value / 40000)}"/><path class="arc-hit" d="${d}" data-act="goto-transfer" data-id="${t.id}"><title>${esc(t.from_short)} → ${esc(t.to_short)}: ${t.units} units, ${inr(t.value)}</title></path>`;
  });
  fs.forEach(f => {
    const x = sx(f.x), y = sy(f.y), r = 15 + Math.min(10, Object.values(f.counts).reduce((a, b) => a + b, 0) * .6);
    const col = COLOR[f.worst];
    const c = f.counts;
    nodes += `<g class="node" data-act="goto-runway" data-f="${f.id}" tabindex="0"><title>${esc(f.name)}: ${c.critical} critical, ${c.warning} warning</title>
      ${f.worst === 'critical' ? `<circle class="pulse-ring" cx="${x}" cy="${y}" r="${r}" style="fill:${col}"/>` : ''}
      <circle class="ring" cx="${x}" cy="${y}" r="${r}" style="fill:var(--panel);stroke:${col};stroke-width:6"/>
      <text x="${x}" y="${y + 4}" text-anchor="middle" style="font:700 12px var(--mono);fill:var(--ink)">${c.critical + c.warning || ''}</text>
      <text class="halo" x="${x}" y="${y + r + 17}" text-anchor="middle" style="font-size:12.5px;font-weight:600;fill:var(--ink)">${esc(f.short)}</text>
      ${f.expiry_value > 1000 ? `<text x="${x}" y="${y + r + 31}" text-anchor="middle" class="halo" style="font:11px var(--mono);fill:var(--plum)">${inr(f.expiry_value)} expiring</text>` : ''}</g>`;
  });
  return `<svg class="map" viewBox="0 0 700 400" role="img" aria-label="Facility network map"><defs><pattern id="g" width="28" height="28" patternUnits="userSpaceOnUse"><path d="M28 0H0V28" fill="none" style="stroke:var(--line)" stroke-width=".6"/></pattern></defs><rect width="700" height="400" fill="url(#g)" opacity=".7"/>${arcs}${nodes}</svg>`;
}
function feed() {
  const items = [...S.snap.events.map(e => ({d: e.day, t: e.text, k: e.type})), ...S.snap.audit.map(a => ({d: a.day, t: a.text + (a.by && a.by !== 'system' ? ' (' + a.by + ')' : ''), k: a.type}))]
    .sort((a, b) => b.d.localeCompare(a.d)).slice(0, 14);
  if (!items.length) return '<div class="empty">Nothing yet. Approve a proposal or press <b>Next day</b> to watch predictions meet reality.</div>';
  return `<div class="feed">${items.map(i => `<div class="ev"><time>${isoShort(i.d)}</time><span>${esc(i.t)}</span></div>`).join('')}</div>`;
}

/* ---------------------------------------------------------------- runway matrix */
function vRunway() {
  const fs = S.snap.facilities.filter(f => S.fac === 'all' || f.id === S.fac), ms = S.snap.medicines;
  const g = S.snap.grid;
  const rows = ms.filter(m => !S.riskOnly || fs.some(f => { const c = g[f.id + '|' + m.id]; return c && SEV[view(c).status] >= 2; }));
  let h = `<div class="filters"><button class="fchip" data-act="fac" data-v="all" aria-pressed="${S.fac === 'all'}">All facilities</button>${S.snap.facilities.map(f => `<button class="fchip" data-act="fac" data-v="${f.id}" aria-pressed="${S.fac === f.id}">${esc(f.short)}</button>`).join('')}
    <button class="fchip" data-act="risk-only" aria-pressed="${S.riskOnly}" style="margin-left:auto">At-risk only</button>
    <div class="seg"><button data-act="mode" data-v="now" aria-pressed="${S.mode === 'now'}">Today</button><button data-act="mode" data-v="plan" aria-pressed="${S.mode === 'plan'}">With plan</button></div></div>`;
  h += `<div class="card matrix"><div class="mx" style="grid-template-columns:200px repeat(${fs.length},minmax(250px,1fr))"><div class="hd rh" style="z-index:3"><span class="fk">Medicine \\ Facility</span></div>`;
  fs.forEach(f => h += `<div class="hd"><span class="fn">${esc(f.short)}</span><span class="fk">${esc(f.kind)}</span></div>`);
  rows.forEach(m => {
    h += `<div class="rh"><span class="mn">${esc(m.name)}</span><span class="mk">lead ${m.lead} d · ${['', 'routine', 'essential', 'life-saving'][m.crit]}${m.cold ? ' · cold chain' : ''}</span></div>`;
    fs.forEach(f => {
      const c = g[f.id + '|' + m.id];
      if (!c) { h += '<div class="none">not stocked</div>'; return; }
      h += `<div class="cell" role="button" tabindex="0" data-act="cell" data-f="${f.id}" data-m="${m.id}">
        <div>${runway(Object.assign({}, c), 190)}<div class="muted" style="font-size:11px;margin-top:1px">${num(c.on_hand)} on hand${c.incoming ? ' · +' + num(c.incoming) + ' inbound' : ''}${c.wasted >= 1 ? ` · <span style="color:var(--plum)">${num(c.wasted)} will expire</span>` : ''}</div></div></div>`;
    });
  });
  h += `</div></div>
  <div class="keybox"><span>${runwayKey()}</span><span>Bar: days until predicted stock-out (full = 90+). Whisker: 80% range. Tick: supplier lead time. <span style="color:var(--plum)">●</span> stock will expire before use.</span></div>`;
  return h;
}
function runwayKey() {
  return `<svg width="150" height="30" viewBox="0 0 150 30" class="rw"><rect x="0" y="7" width="150" height="11" rx="5.5" style="fill:var(--track)"/><rect x="0" y="7" width="70" height="11" rx="5.5" style="fill:var(--warning)"/><path d="M52 24h40M52 21v6M92 21v6" style="stroke:var(--warning);stroke-width:1.6;fill:none"/><path d="M100 2v21" class="tick"/><path d="M97 2h6l-3 4z" style="fill:var(--ink)"/></svg>`;
}

/* ---------------------------------------------------------------- transfers */
function vTransfers() {
  const T = S.snap.transfers, k = S.snap.kpis;
  if (!T.length) return `<div class="empty">No transfers are needed right now. Either every facility has enough stock, or no donor has surplus that is safe to move.</div>${pendingBlock()}`;
  const crit = T.filter(t => SEV[t.priority] >= 2).length;
  let h = `<div class="sumbar"><div class="stat"><b>${T.length}</b><span>proposals</span></div><div class="stat"><b>${num(k.transfer_units)}</b><span>units moved</span></div>
    <div class="stat"><b>${inr(T.reduce((a, t) => a + t.rescued_value, 0))}</b><span>expiring stock rescued</span></div><div class="stat"><b>${inr(T.reduce((a, t) => a + t.freight, 0))}</b><span>est. freight</span></div><span class="grow"></span>
    ${crit ? `<button class="btn" data-act="approve-all" data-kind="transfers" data-min="warning">Approve ${crit} urgent</button>` : ''}
    <button class="btn primary" data-act="approve-all" data-kind="transfers" data-min="ok">Approve all ${T.length}</button></div>`;
  T.forEach(t => {
    const route = `<div class="route"><span class="a">${esc(t.from_name)}</span>${ic('arrow')}<span class="a">${esc(t.to_name)}</span></div>`;
    h += `<div class="card prop" id="${esc(t.id)}"><div>${route}
      <div class="meta">${pill(t.priority, t.priority === 'ok' ? 'Expiry rescue' : LABEL[t.priority] + ' shortage')}<span class="chip">${t.km} km · ${t.transit} d transit · ETA ${isoShort(t.eta)}</span><span class="chip">${num(t.units)} units · <b>${inr(t.value)}</b></span>${t.rescued_units ? `<span class="pill plum">${num(t.rescued_units)} expiring units rescued</span>` : ''}</div>
      <table class="t"><thead><tr><th>Medicine</th><th class="r">Qty</th><th>Batch expiry on arrival</th><th>${esc(t.to_short)} outcome</th></tr></thead><tbody>
      ${t.lines.map(l => `<tr><td><b>${esc(l.name)}</b>${l.cold ? ' <span class="muted">❄</span>' : ''}<details class="why"><summary>Why this?</summary><ul>${l.why.map(w => `<li>${esc(w)}</li>`).join('')}${l.alternatives.length ? `<li>Also considered: ${l.alternatives.map(a => `${esc(a.from)} (${a.qty} u, ${a.transit} d)`).join('; ')}. Chosen donor scored highest on coverage, expiry rescue, speed and freight.</li>` : ''}<li>Donor ${esc(t.from_short)}: ${l.donor.before.status === l.donor.after.status ? 'stays ' + LABEL[l.donor.after.status].toLowerCase() : LABEL[l.donor.before.status] + ' → ' + LABEL[l.donor.after.status]}</li></ul></details></td>
        <td class="r num">${num(l.qty)}<div class="muted" style="font-size:11px">${esc(l.unit)}</div></td>
        <td>${l.slices.map(s => `<div class="num" style="font-size:12px">${num(s.qty)} × ${isoShort(s.expiry)} <span class="muted">(${s.days_left} d left)</span>${s.kind === 'expiring' ? ' <span style="color:var(--plum)">●</span>' : ''}</div>`).join('')}</td>
        <td>${statusMove(l.receiver.before, l.receiver.after)}</td></tr>`).join('')}</tbody></table></div>
      <div><h3 class="muted" style="font:600 11px var(--sans);text-transform:uppercase;letter-spacing:.09em;margin-bottom:10px">Safety checks</h3><ul class="checks">${t.checks.map(c => `<li><span class="tick-ic ${c.state}">${c.state === 'pass' ? '✓' : '!'}</span><div><b>${esc(c.name)}</b><span>${esc(c.detail)}</span></div></li>`).join('')}</ul>
      <div class="muted" style="font-size:12px;margin-top:12px">Authorisation: ${esc(t.requires)}</div>
      <div class="actions"><button class="btn primary" data-act="approve-t" data-id="${esc(t.id)}">Approve transfer</button><button class="btn danger" data-act="reject-t" data-id="${esc(t.id)}">Reject &amp; re-plan</button></div></div></div>`;
  });
  return h + pendingBlock();
}
function statusMove(a, b) {
  const cv = x => x.cover === null ? '90+ d' : x.cover + ' d';
  return `<div class="mini">${pill(a.status)} <span class="muted">${cv(a)}</span></div><div class="mini" style="margin-top:3px">→ ${pill(b.status)} <span class="muted">${cv(b)}</span></div>`;
}
function pendingBlock() {
  const p = S.snap.pending;
  if (!p.shipments.length && !p.orders.length) return '';
  return `<div class="card" style="margin-top:16px"><h2>Already in motion</h2><table class="t"><thead><tr><th>Ref</th><th>Type</th><th>Destination</th><th>Contents</th><th>Arrives</th></tr></thead><tbody>
  ${p.shipments.map(s => `<tr><td class="num">${esc(s.id)}</td><td>Transfer</td><td>${esc(fac(s.to).short)} <span class="muted">from ${esc(fac(s.from).short)}</span></td><td>${[...new Set(s.lines.map(l => med(l.m).name))].map(esc).join(', ')}</td><td>${isoShort(s.arrive_iso)}</td></tr>`).join('')}
  ${p.orders.map(o => `<tr><td class="num">${esc(o.id)}</td><td>${o.expedite ? 'Expedited order' : 'Purchase order'}</td><td>${esc(fac(o.f).short)}</td><td>${num(o.qty)} × ${esc(med(o.m).name)}</td><td>${isoShort(o.arrive_iso)}</td></tr>`).join('')}</tbody></table></div>`;
}

/* ---------------------------------------------------------------- procurement */
function vOrders() {
  const P = S.snap.procurement, k = S.snap.kpis;
  let h = '';
  if (!P.lines.length) h += '<div class="empty">No purchases needed: stock, inbound orders and approved transfers cover expected demand through every lead time.</div>';
  else {
    h += `<div class="sumbar"><div class="stat"><b>${P.lines.length}</b><span>order lines</span></div><div class="stat"><b>${inr(k.po_cost)}</b><span>total value</span></div>
    <div class="stat"><b>${k.po_expedite}</b><span>expedited</span></div><span class="grow"></span><button class="btn primary" data-act="approve-all" data-kind="orders" data-min="ok">Approve all ${P.lines.length}</button></div>
    <div class="card"><h2>Recommended orders<span class="aside">policy: (s, S) on inventory position, safety stock from forecast error and criticality</span></h2>
    <table class="t"><thead><tr><th>Facility · Medicine</th><th class="r">Order qty</th><th>Position vs reorder point</th><th>Delivery</th><th class="r">Cost</th><th>Why</th><th></th></tr></thead><tbody>
    ${P.lines.map(p => {
      const mx = Math.max(p.target, p.pos, p.rop) * 1.05 || 1;
      return `<tr id="${esc(p.id)}"><td><b>${esc(p.name)}</b><br><span class="muted">${esc(p.facility)}</span> ${pill(p.priority)}</td>
      <td class="r num"><b>${num(p.qty)}</b><div class="muted" style="font-size:11px">${esc(p.unit)}</div></td>
      <td style="min-width:170px"><svg width="170" height="26" viewBox="0 0 170 26"><rect y="9" width="170" height="8" rx="4" style="fill:var(--track)"/><rect y="9" width="${Math.max(2, p.pos / mx * 170)}" height="8" rx="4" style="fill:${COLOR[p.priority]}"/><path d="M${p.rop / mx * 170} 3v20" class="tick" style="stroke:var(--ink);stroke-width:1.5"/><circle cx="${p.target / mx * 170}" cy="13" r="3.5" style="fill:var(--accent)"/></svg>
        <div class="muted num" style="font-size:11px">position ${num(p.pos)} · reorder ${num(p.rop)} · target ${num(p.target)}</div></td>
      <td>${p.mode === 'expedite' ? pill('critical', 'Expedite') : 'Standard'}<div class="muted" style="font-size:12px">${p.lead} d · ETA ${isoShort(p.eta)}</div>${p.gap_days ? `<div style="font-size:11.5px;color:var(--warning)">${p.gap_days} d uncovered before arrival</div>` : ''}</td>
      <td class="r num">${inr(p.cost)}<div class="muted" style="font-size:11px">@ ${inr(p.unit_cost)}</div></td>
      <td style="max-width:300px;font-size:12.5px">${p.reasons.map(r => `<div>${esc(r)}</div>`).join('')}</td>
      <td><button class="btn sm primary" data-act="approve-o" data-id="${esc(p.id)}">Approve</button></td></tr>`; }).join('')}</tbody></table></div>
    <div class="card" style="margin-top:16px"><h2>By medicine</h2><table class="t"><tbody>${P.by_medicine.map(m => `<tr><td><b>${esc(m.name)}</b></td><td>${m.lines} facilit${m.lines === 1 ? 'y' : 'ies'}</td><td class="r num">${num(m.qty)} ${esc(m.unit)}</td><td class="r num">${inr(m.cost)}</td></tr>`).join('')}</tbody></table></div>`;
  }
  return h + pendingBlock();
}

/* ---------------------------------------------------------------- expiry */
function vExpiry() {
  const E = S.snap.expiry, k = S.snap.kpis;
  const rows = E.rows.filter(r => S.exFilter === 'all' ? true : S.exFilter === 'loss' ? r.wasted >= 1 : r.tier === S.exFilter);
  const mxw = Math.max(1, ...E.weeks.map(w => w.before));
  const weeks = E.weeks.map((w, i) => `<div class="wk"><span class="num">${w.before ? (w.before / 1000).toFixed(w.before < 10000 ? 1 : 0) + 'k' : ''}</span><div class="bars"><div class="b1" style="height:${w.before / mxw * 100}%"></div><div class="b2" style="height:${w.after / mxw * 100}%"></div></div>${i === 12 ? '12+' : 'w' + (i + 1)}</div>`).join('');
  return `<div class="sumbar"><div class="stat"><b>${inr(k.expiry_value_before)}</b><span>will expire unused (${num(k.expiry_units_before)} units)</span></div><div class="stat"><b>${inr(k.expiry_value_after)}</b><span>after redistribution</span></div><div class="stat"><b>${k.expiry_value_before ? Math.round(100 * k.expiry_saved_value / k.expiry_value_before) : 0}%</b><span>avoidable</span></div></div>
  <div class="card"><h2>Expected write-off by week of expiry<span class="aside"><span style="color:var(--plum);opacity:.4">■</span> before · <span style="color:var(--plum)">■</span> after approved transfers (₹)</span></h2><div class="weeks">${weeks}</div></div>
  <div class="filters" style="margin-top:16px">${[['loss', 'Predicted loss'], ['all', 'All near-expiry batches'], ['critical', '≤ 14 days'], ['warning', '≤ 30 days'], ['watch', '≤ 60 days']].map(([v, l]) => `<button class="fchip" data-act="exf" data-v="${v}" aria-pressed="${S.exFilter === v}">${l}</button>`).join('')}</div>
  <div class="card"><table class="t"><thead><tr><th>Batch</th><th>Expires</th><th>Units: used · rescued · lost</th><th class="r">Value at risk</th><th>Recommended action</th></tr></thead><tbody>
  ${rows.length ? rows.slice(0, 80).map(r => { const used = Math.max(0, r.qty - r.wasted), resc = Math.min(r.rescued, r.wasted), lost = Math.max(0, r.wasted_after);
    return `<tr class="click" tabindex="0" role="button" data-act="cell" data-f="${r.f}" data-m="${r.m}"><td><b>${esc(r.name)}</b><br><span class="muted">${esc(r.facility)} · ${esc(r.batch)}</span></td>
    <td>${isoShort(r.expiry)}<div>${pill(r.tier === 'ok' ? 'ok' : r.tier, r.days_left + ' d')}</div></td>
    <td style="min-width:200px"><div class="exbar"><i style="width:${r.qty ? used / r.qty * 100 : 0}%;background:var(--ok)"></i><i style="width:${r.qty ? resc / r.qty * 100 : 0}%;background:var(--teal)"></i><i style="width:${r.qty ? Math.max(0, r.wasted - resc) / r.qty * 100 : 0}%;background:var(--plum)"></i></div><div class="muted num" style="font-size:11.5px;margin-top:3px">${num(used)} · ${num(resc)} · ${num(Math.max(0, r.wasted - resc))} of ${num(r.qty)} ${esc(r.unit)}</div></td>
    <td class="r num">${r.value ? inr(r.value) : '–'}</td><td style="font-size:12.5px;max-width:280px">${esc(r.action)}</td></tr>`; }).join('') : '<tr><td colspan="5"><div class="empty">Nothing matches this filter.</div></td></tr>'}</tbody></table></div>`;
}

/* ---------------------------------------------------------------- lab */
function vLab() {
  const m = S.snap.meta, sc = m.scenario, b = S.snap.baseline, k = S.snap.kpis, me = S.snap.metrics;
  const row = (l, a, c, fmt = x => x, better = 'low') => { const d = c - a; const good = better === 'low' ? d < 0 : d > 0; return `<span>${l}</span><span class="num">${fmt(a)}</span><span class="num" style="color:${d === 0 ? 'inherit' : good ? 'var(--ok)' : 'var(--critical)'}">${fmt(c)}</span>`; };
  return `<div class="lab">
  <div class="card"><h2>What-if scenario<span class="aside">changes the forecast, not history</span></h2>
    <div class="field"><label>Demand multiplier<b id="v-dm">×${sc.demand_mult}</b></label><input type="range" id="dm" min="0.5" max="3" step="0.1" value="${sc.demand_mult}" oninput="document.getElementById('v-dm').textContent='×'+(+this.value).toFixed(1)"></div>
    <div class="field"><label>Applies to</label><select id="scf"><option value="">Whole network</option>${S.snap.facilities.map(f => `<option value="${f.id}" ${sc.facility === f.id ? 'selected' : ''}>${esc(f.name)}</option>`).join('')}</select></div>
    <div class="field"><label>Supplier delay<b id="v-ld">+${sc.lead_delay} d</b></label><input type="range" id="ld" min="0" max="14" step="1" value="${sc.lead_delay}" oninput="document.getElementById('v-ld').textContent='+'+this.value+' d'"></div>
    <div class="actions" style="margin-top:0"><button class="btn primary" data-act="apply-scn">Apply scenario</button><button class="btn" data-act="clear-scn">Reset</button></div></div>
  <div class="card"><h2>Scenario impact</h2>${b ? `<div class="cmp"><span class="h">Metric</span><span class="h">Baseline</span><span class="h">Scenario</span>
    ${row('Stock-outs within 14 days', b.stockout14[0], k.stockout14[0])}${row('Positions at risk', b.at_risk[0], k.at_risk[0])}${row('Resilience after plan', b.resilience[2], k.resilience[2], x => x.toFixed(0), 'high')}${row('Transfers proposed', b.transfers, k.transfers, x => x, 'high')}${row('Procurement spend', b.po_cost, k.po_cost, inr)}${row('Expedited orders', b.po_expedite, k.po_expedite)}</div>`
    : '<div class="empty">Apply a scenario (a flu surge, a supplier delay) to see how the plan and the numbers change against baseline.</div>'}</div>
  <div class="card"><h2>Simulated clock<span class="aside">${m.day_count} days advanced</span></h2>
    <p class="muted" style="margin-top:0">Advancing consumes stock with real, stochastic demand, lands approved shipments and expires batches. Compare outcomes with and without approving the plan.</p>
    <div class="actions" style="margin:0 0 16px"><button class="btn" data-act="advance" data-n="1">+1 day</button><button class="btn" data-act="advance" data-n="7">+7 days</button><button class="btn" data-act="advance" data-n="14">+14 days</button></div>
    <div class="cmp"><span class="h">Outcome so far</span><span class="h"></span><span class="h"></span>
    <span>Unmet demand</span><span class="num"></span><span class="num"><b>${num(me.unmet_units)}</b> units · ${inr(me.unmet_value)}</span>
    <span>Shortage events</span><span></span><span class="num"><b>${me.stockout_days}</b></span>
    <span>Expired unused</span><span></span><span class="num"><b>${num(me.wasted_units)}</b> units · ${inr(me.wasted_value)}</span>
    <span>Transfers / orders approved</span><span></span><span class="num"><b>${me.transfers}</b> / <b>${me.orders}</b></span></div></div>
  <div class="card"><h2>Inject a real demand shock<span class="aside">surprise the forecaster</span></h2>
    <div class="field"><label>Facility</label><select id="shf">${S.snap.facilities.map(f => `<option value="${f.id}">${esc(f.name)}</option>`).join('')}</select></div>
    <div class="field"><label>Medicine</label><select id="shm"><option value="*">All medicines</option>${S.snap.medicines.map(x => `<option value="${x.id}">${esc(x.name)}</option>`).join('')}</select></div>
    <div class="field"><label>Real demand multiplier<b id="v-sm">×2.0</b></label><input type="range" id="sm" min="0.5" max="4" step="0.1" value="2" oninput="document.getElementById('v-sm').textContent='×'+(+this.value).toFixed(1)"></div>
    <button class="btn" data-act="shock">Inject from today</button></div>
  <div class="card"><h2>Data</h2>
    <div class="field"><label>Dataset</label><div class="seg"><button data-act="profile" data-v="network" aria-pressed="${m.profile === 'network'}">Regional network</button><button data-act="profile" data-v="brief" aria-pressed="${m.profile === 'brief'}">Brief example (A/B/C)</button></div></div>
    <div class="actions" style="margin:0 0 14px"><a class="btn" href="${API_BASE}/api/export/inventory.csv">${ic('download')}Inventory CSV</a><a class="btn" href="${API_BASE}/api/export/consumption.csv">${ic('download')}Consumption CSV</a></div>
    <div class="field"><label>Import your own data (same columns as the exports)</label><input type="file" id="imp-inv" accept=".csv"><br><input type="file" id="imp-con" accept=".csv" style="margin-top:6px"></div>
    <button class="btn" data-act="import">Import CSVs</button></div>
  <div class="card"><h2>Decision log</h2>${S.snap.audit.length ? `<div class="log">${S.snap.audit.map(a => `<div class="l"><time>${isoShort(a.day)}</time><span>${esc(a.text)}${a.by && a.by !== 'system' ? ` <span class="muted">· ${esc(a.by)}</span>` : ''}</span></div>`).join('')}</div>` : '<div class="empty">Approvals and rejections are recorded here.</div>'}</div></div>`;
}

/* ---------------------------------------------------------------- drawer */
async function openCell(f, m, quiet) {
  let d;
  try { d = await api(`/api/cell?f=${encodeURIComponent(f)}&m=${encodeURIComponent(m)}`); } catch (e) { toast(e.message, true); S.detail = null; return; }
  if (!quiet) S.lastTrigger = document.activeElement;
  S.detail = {f, m};
  const a = d.analysis, ex = d.explain, md = d.medicine, fc = d.facility;
  const range = a.cover === null ? 'beyond 90 d' : `${a.early === null ? '<1' : a.early}–${a.late === null ? '90+' : a.late} d`;
  $('#drawer').innerHTML = `<div class="dh"><div><div class="muted" style="font-size:12px">${esc(fc.name)} · ${esc(fc.kind)}</div><h2 id="drawer-title">${esc(md.name)}</h2></div><button class="x" data-act="close-drawer" aria-label="Close detail drawer">✕</button></div>
  <div class="meta" style="margin-top:8px">${pill(a.status)}${pill(ex.confidence.level === 'high' ? 'ok' : ex.confidence.level === 'mid' ? 'watch' : 'warning', ex.confidence.label + (ex.confidence.acc !== null ? ' · ' + Math.round(ex.confidence.acc * 100) + '%' : ''))}${md.cold ? '<span class="chip">❄ cold chain</span>' : ''}</div>
  <p class="headline">${esc(ex.headline)}${ex.outlook ? ' <span class="muted">' + esc(ex.outlook) + '</span>' : ''}</p>
  <div class="stats"><div><b>${a.cover === null ? '90+ d' : a.cover + ' d'}</b><span>predicted cover (${range})</span></div><div><b>${Math.round(d.p.pL * 100)}%</b><span>stock-out before a new order lands (${d.L} d)</span></div><div><b>${num(a.on_hand)}</b><span>on hand${a.incoming ? ' · +' + num(a.incoming) + ' inbound' : ''}</span></div><div><b style="color:${a.wasted >= 1 ? 'var(--plum)' : 'inherit'}">${num(a.wasted)}</b><span>expire unused</span></div></div>
  <div class="card" style="padding:14px"><h2 style="margin-bottom:8px">Stock outlook · 45 days<span class="aside"><span style="color:var(--muted)">━</span> now <span style="color:var(--ok)">╌</span> with plan</span></h2>${stockChart(d)}</div>
  <div class="card" style="padding:14px;margin-top:12px"><h2 style="margin-bottom:8px">Demand · 6 weeks seen, 4 weeks forecast</h2>${demandChart(d)}</div>
  <div class="sec"><h3>Why the platform thinks this</h3><div class="drv">${ex.drivers.map(x => `<div class="d"><div class="ic">${ic(x.icon)}</div><div><b>${esc(x.title)}</b><p>${esc(x.text)}</p></div></div>`).join('')}</div></div>
  <div class="sec"><h3>Recommended actions</h3>${ex.actions.length ? ex.actions.map(x => `<div class="act" role="button" tabindex="0" data-act="goto-action" data-kind="${x.kind}" data-id="${esc(x.id || '')}">${ic(x.kind === 'procure' ? 'cart' : 'swap')}<span>${esc(x.text)}</span></div>`).join('') : '<div class="muted">None needed.</div>'}</div>
  <div class="sec"><h3>Same medicine across the network</h3>${ex.network.map(n => `<div class="netrow">${dot(n.status)}<span>${esc(n.name)}</span><span class="muted num">${n.cover === null ? '90+ d' : n.cover + ' d'}</span><span class="num muted" title="Units that could be released">${n.donatable ? '↗ ' + num(n.donatable) : ''}</span></div>`).join('') || '<div class="muted">Only stocked here.</div>'}</div>
  <div class="sec"><h3>Batches (first-expiry-first-out)</h3><table class="t"><tbody>${d.batches.map(b => `<tr><td class="num">${esc(b.id)}</td><td class="r num">${num(b.qty)}</td><td>${isoShort(b.expiry)} <span class="muted">(${b.days_left} d)</span></td><td>${b.wasted >= 1 ? `<span style="color:var(--plum)">${num(b.wasted)} will expire</span>` : '<span class="muted">used in time</span>'}</td></tr>`).join('') || '<tr><td class="muted">No stock</td></tr>'}</tbody></table>
  ${d.arrivals.length ? `<table class="t" style="margin-top:8px"><tbody>${d.arrivals.map(r => `<tr><td>${esc(r.kind)}</td><td class="r num">+${num(r.qty)}</td><td>in ${r.day} d (${dshort(addDays(d.today, r.day))})</td></tr>`).join('')}</tbody></table>` : ''}</div>`;
  $('#drawer-wrap').hidden = false;
  if (!quiet) {
    $('#drawer').scrollTop = 0;
    const closeBtn = $('#drawer [data-act="close-drawer"]');
    if (closeBtn) closeBtn.focus();
  }
}
function openAuthDrawer() {
  S.detail = null;
  const u = S.user;
  const isReg = S.authTab === 'register';
  const isHosp = S.authOrg === 'hospital';

  if (u) {
    $('#drawer').innerHTML = `
      <div class="dh">
        <div>
          <span class="pill ${u.org_type === 'hospital' ? 'watch' : 'ok'}">${u.org_type === 'hospital' ? 'Hospital Account' : 'Pharmacy Account'}</span>
          <h2 id="drawer-title" style="margin-top:8px">${esc(u.org_name)}</h2>
          <div class="muted">${esc(u.full_name)} · ${esc(u.role)}</div>
        </div>
        <button class="x" data-act="close-drawer" aria-label="Close">✕</button>
      </div>
      <div class="sec">
        <h3>Facility Credentials</h3>
        <div class="stats" style="grid-template-columns:repeat(2,1fr)">
          <div><span>Organization Type</span><b>${u.org_type === 'hospital' ? 'Hospital' : 'Pharmacy'}</b></div>
          <div><span>License / Reg ID</span><b>${esc(u.license_id || 'Verified')}</b></div>
          <div><span>Work Email</span><b style="font-size:14px">${esc(u.email)}</b></div>
          <div><span>Audit Stamp</span><b style="font-size:14px">${esc(S.by)}</b></div>
        </div>
      </div>
      <div class="sec" style="display:flex;gap:10px">
        <button class="btn danger" data-act="logout">Sign out</button>
        <button class="btn" data-act="close-drawer">Done</button>
      </div>`;
    $('#drawer-wrap').hidden = false;
    $('#drawer').scrollTop = 0;
    const closeBtn = $('#drawer [data-act="close-drawer"]');
    if (closeBtn) closeBtn.focus();
    return;
  }

  $('#drawer').innerHTML = `
    <div class="dh">
      <div>
        <h2 id="drawer-title">${isReg ? 'Create Facility Account' : 'Facility Sign In'}</h2>
        <div class="muted">Authenticate as a Hospital or Pharmacy to stamp approvals and manage stock.</div>
      </div>
      <button class="x" data-act="close-drawer" aria-label="Close">✕</button>
    </div>

    <div class="auth-switch" role="tablist" aria-label="Account mode">
      <button type="button" role="tab" aria-selected="${!isReg}" data-act="auth-tab" data-v="login">Log In</button>
      <button type="button" role="tab" aria-selected="${isReg}" data-act="auth-tab" data-v="register">Create Account</button>
    </div>

    <div class="org-cards" role="group" aria-label="Facility type">
      <button type="button" class="org-card ${isHosp ? 'active' : ''}" data-act="auth-org" data-v="hospital">
        ${ic('building')}
        <b>Hospital</b>
        <span>Inpatient wards, ICU, emergency & central stores</span>
      </button>
      <button type="button" class="org-card ${!isHosp ? 'active' : ''}" data-act="auth-org" data-v="pharmacy">
        ${ic('cart')}
        <b>Pharmacy</b>
        <span>Retail dispensary, outpatient counter & depot</span>
      </button>
    </div>

    <form id="auth-form" class="auth-form">
      ${isReg ? `
        <label>${isHosp ? 'Hospital Name' : 'Pharmacy Name'} *
          <input id="af-org" type="text" required maxlength="80" placeholder="${isHosp ? 'e.g., Riverside General Hospital' : 'e.g., MedPlus Central Pharmacy'}">
        </label>
        <div class="auth-row">
          <label>${isHosp ? 'Hospital Registration / NABH ID' : 'Drug License (DL) Number'}
            <input id="af-lic" type="text" maxlength="40" placeholder="${isHosp ? 'HOSP-2026-884' : 'MH-KD1-449210'}">
          </label>
          <label>Your Role
            <input id="af-role" type="text" maxlength="40" placeholder="${isHosp ? 'Pharmacy Director / CMO' : 'Chief Pharmacist'}">
          </label>
        </div>
        <label>Full Name *
          <input id="af-name" type="text" required maxlength="60" placeholder="Dr. Ananya Sharma">
        </label>
      ` : ''}
      <label>Work Email *
        <input id="af-email" type="email" required maxlength="100" placeholder="${isHosp ? 'stores@hospital.org' : 'rx@pharmacy.in'}">
      </label>
      <label>Password *
        <input id="af-pass" type="password" required minlength="6" placeholder="Minimum 6 characters">
      </label>
      <div style="display:flex;gap:10px;margin-top:6px">
        <button type="submit" class="btn primary">${isReg ? `Create ${isHosp ? 'Hospital' : 'Pharmacy'} Account` : `Sign in as ${isHosp ? 'Hospital' : 'Pharmacy'}`}</button>
        <button type="button" class="btn ghost" data-act="close-drawer">Cancel</button>
      </div>
    </form>`;
  $('#drawer-wrap').hidden = false;
  $('#drawer').scrollTop = 0;
}

function closeDrawer() {
  S.detail = null;
  $('#drawer-wrap').hidden = true;
  if (S.lastTrigger && typeof S.lastTrigger.focus === 'function') {
    S.lastTrigger.focus();
    S.lastTrigger = null;
  }
}

function stockChart(d) {
  const W = 620, H = 190, p = {l: 38, r: 12, t: 12, b: 24}, T = 45;
  const all = [...d.paths.pess, ...d.paths.opt, ...d.paths.exp, ...d.paths_after.exp];
  const ymax = Math.max(5, ...all) * 1.08;
  const x = i => p.l + i / T * (W - p.l - p.r), y = v => H - p.b - v / ymax * (H - p.t - p.b);
  const line = arr => arr.map((v, i) => (i ? 'L' : 'M') + x(i).toFixed(1) + ' ' + y(v).toFixed(1)).join('');
  const band = d.paths.opt.map((v, i) => (i ? 'L' : 'M') + x(i).toFixed(1) + ' ' + y(v).toFixed(1)).join('') + d.paths.pess.map((v, i) => i).reverse().map(i => 'L' + x(i).toFixed(1) + ' ' + y(d.paths.pess[i]).toFixed(1)).join('') + 'Z';
  const col = COLOR[d.analysis.status];
  let s = `<svg class="chart" viewBox="0 0 ${W} ${H}" role="img" aria-label="Projected stock levels">`;
  for (let i = 0; i <= 4; i++) { const v = ymax * i / 4; s += `<line x1="${p.l}" x2="${W - p.r}" y1="${y(v)}" y2="${y(v)}" style="stroke:var(--line)"/><text x="${p.l - 6}" y="${y(v) + 3}" text-anchor="end">${num(v)}</text>`; }
  for (let i = 0; i <= T; i += 7) s += `<text x="${x(i)}" y="${H - 6}" text-anchor="middle">${i === 0 ? 'today' : dshort(addDays(d.today, i))}</text>`;
  s += `<path d="${band}" style="fill:${col};opacity:.16"/>`;
  s += `<path d="${line(d.paths.exp)}" style="fill:none;stroke:${col};stroke-width:2.4"/>`;
  s += `<path d="${line(d.paths_after.exp)}" style="fill:none;stroke:var(--ok);stroke-width:2;stroke-dasharray:5 4"/>`;
  if (d.L <= T) s += `<line x1="${x(d.L)}" x2="${x(d.L)}" y1="${p.t}" y2="${H - p.b}" style="stroke:var(--ink);stroke-dasharray:2 4"/><text class="lbl" x="${x(d.L) + 4}" y="${p.t + 8}">new order lands (${d.L} d)</text>`;
  d.arrivals.filter(r => r.day <= T).forEach(r => { s += `<path d="M${x(r.day)} ${H - p.b}v-10" style="stroke:var(--teal);stroke-width:3"/><circle cx="${x(r.day)}" cy="${H - p.b - 12}" r="3.4" style="fill:var(--teal)"/>`; });
  return s + '</svg>';
}
function demandChart(d) {
  const W = 620, H = 130, p = {l: 38, r: 12, t: 8, b: 22}, nh = d.history.length, nf = d.forecast.mean.length, n = nh + nf;
  const ymax = Math.max(2, ...d.history, ...d.forecast.band.map(b => b[1])) * 1.1;
  const x = i => p.l + (i + .5) / n * (W - p.l - p.r), y = v => H - p.b - v / ymax * (H - p.t - p.b);
  const bw = (W - p.l - p.r) / n * 0.7;
  let s = `<svg class="chart" viewBox="0 0 ${W} ${H}" role="img" aria-label="Demand history and forecast">`;
  for (let i = 0; i <= 2; i++) { const v = ymax * i / 2; s += `<line x1="${p.l}" x2="${W - p.r}" y1="${y(v)}" y2="${y(v)}" style="stroke:var(--line)"/><text x="${p.l - 6}" y="${y(v) + 3}" text-anchor="end">${v < 10 ? v.toFixed(1) : num(v)}</text>`; }
  d.history.forEach((v, i) => s += `<rect x="${x(i) - bw / 2}" y="${y(v)}" width="${bw}" height="${Math.max(0.5, H - p.b - y(v))}" rx="1.5" style="fill:var(--muted);opacity:.55"/>`);
  const up = d.forecast.band.map((b, i) => (i ? 'L' : 'M') + x(nh + i) + ' ' + y(b[1])).join('');
  const dn = d.forecast.band.map((b, i) => i).reverse().map(i => 'L' + x(nh + i) + ' ' + y(d.forecast.band[i][0])).join('');
  s += `<path d="${up}${dn}Z" style="fill:var(--accent);opacity:.16"/>`;
  s += `<path d="${d.forecast.mean.map((v, i) => (i ? 'L' : 'M') + x(nh + i) + ' ' + y(v)).join('')}" style="fill:none;stroke:var(--accent);stroke-width:2"/>`;
  s += `<line x1="${x(nh - 1) + bw}" x2="${x(nh - 1) + bw}" y1="${p.t}" y2="${H - p.b}" style="stroke:var(--ink);stroke-dasharray:2 3"/><text x="${x(nh - 1) + bw + 4}" y="${p.t + 8}" class="lbl">today</text>`;
  return s + '</svg>';
}

/* ---------------------------------------------------------------- events */
document.addEventListener('click', async ev => {
  const el = ev.target.closest('[data-act]'); if (!el) return;
  const a = el.dataset.act, D = el.dataset;
  switch (a) {
    case 'nav': S.view = D.v; closeDrawer(); location.hash = D.v; render(); window.scrollTo(0, 0); break;
    case 'mode': S.mode = D.v; render(); break;
    case 'fac': S.fac = D.v; render(); break;
    case 'risk-only': S.riskOnly = !S.riskOnly; render(); break;
    case 'exf': S.exFilter = D.v; render(); break;
    case 'theme': { const t = document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark'; document.documentElement.dataset.theme = t; try { localStorage.setItem('mf_theme', t); } catch (e) {} break; }
    case 'cell': openCell(D.f, D.m); break;
    case 'close-drawer': closeDrawer(); break;
    case 'goto-runway': S.view = 'runway'; S.fac = D.f; location.hash = 'runway'; render(); break;
    case 'goto-transfer': S.view = 'transfers'; S.focus = D.id; location.hash = 'transfers'; render(); break;
    case 'goto-action': closeDrawer(); if (D.kind === 'procure') S.view = 'orders'; else S.view = 'transfers'; S.focus = D.id; location.hash = S.view; render(); break;
    case 'approve-t': act(() => api('/api/transfers/' + D.id + '/approve', {}), 'Transfer approved and dispatched'); break;
    case 'reject-t': act(() => api('/api/transfers/' + D.id + '/reject', {}), 'Rejected. Re-planned with other donors'); break;
    case 'approve-o': act(() => api('/api/orders/' + D.id + '/approve', {}), 'Order approved'); break;
    case 'approve-all': act(() => api('/api/approve-all', {kind: D.kind, min_priority: D.min}), r => r.approved + ' approved'); break;
    case 'advance': act(() => api('/api/advance', {days: +D.n}), D.n === '1' ? 'Advanced one day' : D.n + ' days advanced'); break;
    case 'apply-scn': act(() => api('/api/scenario', {demand_mult: +$('#dm').value, facility: $('#scf').value, lead_delay: +$('#ld').value}), 'Scenario applied'); break;
    case 'clear-scn': act(() => api('/api/scenario', {demand_mult: 1, facility: '', lead_delay: 0}), 'Scenario cleared'); break;
    case 'shock': act(() => api('/api/shock', {facility: $('#shf').value, medicine: $('#shm').value, multiplier: +$('#sm').value}), r => 'Demand shock injected on ' + r.cells + ' items. Advance time to see it hit.'); break;
    case 'profile': if (confirm('Switch dataset? This restarts the simulation.')) act(() => api('/api/reset', {profile: D.v, seed: 7}), 'Dataset loaded'); break;
    case 'import': {
      const rd = f => new Promise(res => { const x = $(f).files[0]; if (!x) return res(''); const r = new FileReader(); r.onload = () => res(r.result); r.readAsText(x); });
      const [i, c] = [await rd('#imp-inv'), await rd('#imp-con')];
      if (!i && !c) { toast('Choose at least one CSV file first', true); break; }
      act(() => api('/api/import', {inventory_csv: i, consumption_csv: c}), r => `Imported ${r.inventory_series} inventory and ${r.consumption_series} consumption series`); break;
    }
    case 'open-auth': S.lastTrigger = document.activeElement; openAuthDrawer(); break;
    case 'auth-tab': S.authTab = D.v; openAuthDrawer(); break;
    case 'auth-org': S.authOrg = D.v; openAuthDrawer(); break;
    case 'logout':
      S.user = null;
      try { localStorage.removeItem('mf_user'); } catch (e) {}
      closeDrawer(); renderRail(); toast('Signed out');
      break;
  }
});
document.addEventListener('submit', async ev => {
  if (ev.target.id !== 'auth-form') return;
  ev.preventDefault();
  const isReg = S.authTab === 'register';
  const payload = isReg
    ? {
        org_type: S.authOrg,
        org_name: $('#af-org').value.trim(),
        license_id: $('#af-lic').value.trim(),
        role: $('#af-role').value.trim(),
        full_name: $('#af-name').value.trim(),
        email: $('#af-email').value.trim(),
        password: $('#af-pass').value,
      }
    : {
        org_type: S.authOrg,
        email: $('#af-email').value.trim(),
        password: $('#af-pass').value,
      };
  try {
    const res = await api(isReg ? '/api/auth/register' : '/api/auth/login', payload);
    S.user = res.user;
    S.by = `${S.user.full_name} (${S.user.org_name})`;
    try {
      localStorage.setItem('mf_user', JSON.stringify(S.user));
      localStorage.setItem('mf_by', S.by);
    } catch (e) {}
    closeDrawer();
    renderRail();
    toast(`Signed in as ${S.user.org_name}`);
  } catch (e) {
    toast(e.message, true);
  }
});
document.addEventListener('keydown', ev => {
  if (ev.key === 'Escape' && !$('#drawer-wrap').hidden) { closeDrawer(); return; }
  if (ev.key === 'Tab' && !$('#drawer-wrap').hidden) {
    const focusables = [...$('#drawer').querySelectorAll('button, [href], input, select, textarea, [tabindex]:not([tabindex="-1"])')];
    if (focusables.length) {
      const first = focusables[0], last = focusables[focusables.length - 1];
      if (ev.shiftKey && document.activeElement === first) { ev.preventDefault(); last.focus(); }
      else if (!ev.shiftKey && document.activeElement === last) { ev.preventDefault(); first.focus(); }
    }
  }
  if ((ev.key === 'Enter' || ev.key === ' ') && ev.target.matches('.cell,.node,.act,tr.click')) { ev.preventDefault(); ev.target.click(); }
});
document.addEventListener('change', ev => {
  if (ev.target.id === 'by') { S.by = ev.target.value.trim(); try { localStorage.setItem('mf_by', S.by); } catch (e) {} }
});
window.addEventListener('hashchange', () => { const v = location.hash.slice(1); if (TITLES[v] && v !== S.view && S.snap) { S.view = v; render(); } });

document.documentElement.dataset.theme = S.theme === 'dark' ? 'dark' : 'light';
{ const v = location.hash.slice(1); if (TITLES[v]) S.view = v; }
load().catch(e => { $('#view').innerHTML = `<div class="empty">Could not reach the MedHead server: ${esc(e.message)}</div>`; });
setInterval(() => {
  const el = document.getElementById('ist-clock');
  if (el) el.textContent = formatISTNow();
}, 1000);
})();
