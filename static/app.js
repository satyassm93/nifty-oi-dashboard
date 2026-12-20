/* Nifty Live Dashboard - front end (vanilla JS + SVG, no external libraries) */
'use strict';
const OI_MS = 5 * 60 * 1000, MKT_MS = 10 * 60 * 1000;
const S = { oi: null, market: null, news: null, base: 'last', mode: 'total', tf: '15', err: {}, t: {} };
const $ = s => document.querySelector(s);
const esc = s => String(s ?? '').replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
// Links from news feeds: only http(s) addresses are allowed, anything else (javascript:, data:) becomes '#'
const safeUrl = u => /^https?:\/\//i.test(u || '') ? esc(u) : '#';
const fmt = (x, d = 0) => x == null || isNaN(x) ? '—' : Number(x).toLocaleString('en-IN', { minimumFractionDigits: d, maximumFractionDigits: d });
const sgn = (x, d = 0) => x == null || isNaN(x) ? '—' : (x > 0 ? '+' : x < 0 ? '−' : '') + fmt(Math.abs(x), d);
const L = (x, d = 1) => x == null ? '—' : fmt(x / 1e5, d) + 'L';
const Ls = (x, d = 1) => x == null ? '—' : sgn(x / 1e5, d) + 'L';
const cls = x => x > 0 ? 'up' : x < 0 ? 'down' : 'flat';
const pct = (x, d = 2) => x == null || isNaN(x) ? '—' : `<span class="${cls(x)}">${sgn(x, d)}%</span>`;
const chip = (s, txt) => `<span class="chip ${s > 0 ? 'bull' : s < 0 ? 'bear' : 'neu'}">${txt || (s > 0 ? 'Bullish' : s < 0 ? 'Bearish' : 'Neutral')}</span>`;
const stars = n => `<span class="stars">${'★'.repeat(n)}<span class="faint">${'★'.repeat(5 - n)}</span></span>`;
const TF_NAME = { '1D': 'Daily', '4H': '4 hour', '1H': '1 hour', '15m': '15 min' };
const tfChips = a => (a || []).map(t => `<span class="tfchip">${t}</span>`).join('') || '<span class="faint">—</span>';
// of the days that reached the zone, how many did not close through it (last 30 sessions)
const holdTxt = h => !h || !h.tested ? '<span class="faint">not tested</span>' : `<b>${h.held}</b> of ${h.tested}`;
const hhmm = iso => iso ? iso.slice(11, 16) : '';
const istNow = () => new Date(Date.now() + (330 + new Date().getTimezoneOffset()) * 60000);
function niceStep(range, target) { const raw = range / target, p = 10 ** Math.floor(Math.log10(raw)); for (const m of [1, 2, 2.5, 5, 10]) if (m * p >= raw) return m * p; return 10 * p; }

/* ------------------------------------------------------------------ data loading */
class ApiError extends Error { constructor(msg, kind) { super(msg); this.kind = kind; } }
async function getJSON(url) {
  let r;
  try { r = await fetch(url, { cache: 'no-store' }); }
  catch (e) { throw new ApiError('Dashboard server not reachable', 'server'); }
  const j = await r.json().catch(() => ({ error: 'bad response from server (HTTP ' + r.status + ')' }));
  if (!r.ok || j.error) throw new ApiError(j.error || ('HTTP ' + r.status), j.kind || 'other');
  return j;
}
// each loader keeps the previous good data if a refresh fails; S.err[k] records why
async function load(k, url, after) {
  try { const j = await getJSON(url); S[k] = j; S.err[k] = null; S.t[k] = Date.now(); after && after(j); }
  catch (e) { S.err[k] = { msg: e.message, kind: e.kind, at: new Date() }; console.warn(k, e); }
}
const loadOI = force => load('oi', `/api/oi?force=${force ? 1 : 0}${localStorage.getItem('lastShownTs') ? '&base_ts=' + localStorage.getItem('lastShownTs') : ''}`, j => localStorage.setItem('lastShownTs', j.snap_ts));
const loadMarket = force => load('market', `/api/market?force=${force ? 1 : 0}`);
const loadNews = force => load('news', `/api/news?force=${force ? 1 : 0}`);
const loadLive = () => load('live', '/api/live');
async function refreshAll(force) {
  $('#btnRefresh').disabled = true;
  await Promise.all([loadLive(), loadOI(force), loadMarket(force), loadAlerts()]);
  loadEarly(); loadFlow();
  renderAll();
  await loadNews(force);      // news is slower; also needs market movers
  renderAll();
  $('#btnRefresh').disabled = false;
}
function safe(fn, el) {
  try { fn(); } catch (e) { console.error(fn.name, e); if (el) $(el).innerHTML = `<div class="err">Could not draw this section: ${esc(e.message)}</div>`; }
}
/* ------------------------------------------------------------------ data health: banners + status lights */
const NAMES = { live: 'Live prices', oi: 'Option chain OI', market: 'Market data (prices, zones, stocks)', news: 'News & global' };
const MAXAGE = { live: 120, oi: 7 * 60, market: 13 * 60, news: 25 * 60 };   // seconds before data counts as stale (market hours)
function dataAge(k) {   // seconds since the data was produced by the server
  const d = S[k]; if (!d || !S.t[k]) return null;
  return (d._meta?.age_s || 0) + (Date.now() - S.t[k]) / 1000;
}
function mktOpen() {   // server's answer if we have one, else the IST clock (weekday 9:15-15:30; NSE holidays not known here)
  const srv = S.live?.market_open ?? S.oi?._meta?.market_open;
  if (srv != null) return srv;
  const t = istNow(), mins = t.getHours() * 60 + t.getMinutes();
  return t.getDay() > 0 && t.getDay() < 6 && mins >= 555 && mins <= 930;
}
function health(k) {
  const d = S[k], e = S.err[k], m = d?._meta, age = dataAge(k), open = mktOpen();
  const asof = m?.stored_at || (S.t[k] ? new Date(S.t[k]).toTimeString().slice(0, 8) : null);
  if (!d && e) return { st: 'bad', why: `${NAMES[k]} failed to load: ${e.msg}` };
  if (!d) return { st: 'idle', why: 'loading…' };
  if (e) return { st: 'bad', why: `${NAMES[k]} could not refresh (${e.msg}). Showing data from ${asof} — NOT live.` };
  if (m?.error) return { st: 'bad', why: `${NAMES[k]}: last refresh failed at ${m.error_at} (${m.error}). Showing data from ${asof} — NOT live.` };
  if (k === 'live' && d.feed_ok === false) return { st: 'bad', why: `Upstox feed not ticking: last Nifty tick ${fmt(d.nifty?.tick_age_s)}s ago.` };
  if (open && age > MAXAGE[k]) return { st: 'warn', why: `${NAMES[k]} is ${Math.round(age / 60)} min old (expected ≤ ${Math.round(MAXAGE[k] / 60)} min).` };
  if (k === 'oi' && d.verify?.warning) return { st: 'warn', why: d.verify.warning };
  if (k === 'oi' && d.verify?.error) return { st: 'warn', why: d.verify.error };
  if (k === 'market' && d.errors?.length) return { st: 'warn', why: 'Some market parts failed: ' + d.errors.join('; ') };
  if (k === 'news' && d.errors?.length) return { st: 'warn', why: 'Some feeds failed: ' + d.errors.join('; ') };
  return { st: 'ok', why: `${NAMES[k]} OK` };
}
const ageTxt = s => s == null ? '—' : s < 90 ? Math.round(s) + 's' : Math.round(s / 60) + 'm';
function renderHealth() {
  const ks = ['live', 'oi', 'market', 'news'], h = Object.fromEntries(ks.map(k => [k, health(k)]));
  const short = { live: 'Prices', oi: 'OI', market: 'Market', news: 'News' };
  const txt = { live: `Prices ${ageTxt(dataAge('live'))}`, oi: `OI ${ageTxt(dataAge('oi'))} · next ${oiCountdown()}`, market: `Market ${ageTxt(dataAge('market'))}`, news: 'News' };
  $('#pills').innerHTML = ks.map(k => `<span class="pill ${h[k].st}" title="${esc(h[k].why)}${k === 'news' ? ' · updated ' + ageTxt(dataAge('news')) + ' ago' : ''}">${txt[k]}</span>`).join('');
  $('#mktState').innerHTML = mktOpen() ? '<span class="up">Market open</span>' : '<span class="muted" title="Showing last session data">Market closed</span>';
  // red banner: anything that makes numbers untrustworthy
  const red = [];
  const errs = Object.values(S.err).filter(Boolean);
  if (errs.some(e => e.kind === 'server')) red.push(`<b>Dashboard server not reachable.</b> The command window running server.py may be closed. Start it again with <b>start_dashboard.bat</b>. Everything on this page is frozen at the last update.`);
  else if (errs.some(e => e.kind === 'upstox' && /401|token/i.test(e.msg)) || ks.some(k => S[k]?._meta?.error_kind === 'upstox' && /401|token/i.test(S[k]._meta.error)))
    red.push(`<b>Upstox token expired or missing.</b> Generate a new access token, put it in <code>UPSTOX_ACCESS_TOKEN</code> in your .env, then click <b>Refresh all</b> (no restart needed). Prices and OI below are <b>NOT live</b>.`);
  ['live', 'oi', 'market'].forEach(k => { if (h[k].st === 'bad' && !red.length) red.push(esc(h[k].why)); });
  $('#banner').style.display = red.length ? 'block' : 'none';
  $('#banner').innerHTML = red.map(x => `<div>⚠ ${x}</div>`).join('');
  const amber = ks.filter(k => h[k].st === 'warn').map(k => esc(h[k].why));
  if (S.market?.nse_lag_min > 5 && mktOpen()) amber.push(`NSE sector/breadth data is published with a delay (as of ${S.market.nse_asof}, ${fmt(S.market.nse_lag_min)} min old). Prices and OI come from Upstox and are not affected.`);
  $('#warnbar').style.display = amber.length ? 'block' : 'none';
  $('#warnbar').innerHTML = amber.map(x => `<div>ⓘ ${x}</div>`).join('');
  $('#ticker').classList.toggle('stale', h.live.st === 'bad' && h.market.st === 'bad');
  // mark stale sections
  const staleOI = ['bad', 'warn'].includes(h.oi.st) && S.oi && (S.err.oi || S.oi._meta?.error || (mktOpen() && dataAge('oi') > MAXAGE.oi));
  ['#sec-oi', '#sec-writers', '#sec-walls'].forEach(s => $(s).classList.toggle('stale', !!staleOI));
  const staleM = h.market.st === 'bad';
  ['#sec-chart', '#sec-stocks', '#sec-mom'].forEach(s => $(s).classList.toggle('stale', staleM));
  const tag = $('#oiTag');
  if (tag && S.oi) tag.innerHTML = staleOI ? `<span class="stalechip">STALE — data from ${S.oi._meta?.stored_at || hhmm(S.oi.fetched)}</span>` : esc(tag.dataset.txt || '');
}
function renderAll() {
  const none = k => `<div class="box err" style="font-size:14px">No ${NAMES[k]} yet — ${esc(S.err[k]?.msg || 'loading…')}. See the message at the top of the page.</div>`;
  if (!S.oi && S.err.oi) ['#oiChart', '#writersBox', '#wallsBox'].forEach(s => $(s).innerHTML = none('oi'));
  if (!S.market && S.err.market) ['#pxChart', '#contrib', '#momBox'].forEach(s => $(s).innerHTML = none('market'));
  safe(renderTicker, '#ticker');
  if (S.oi) { safe(renderOIChart, '#oiChart'); safe(renderOIStats, '#oiStats'); safe(renderWriters, '#writersBox'); safe(renderOITable, '#oiTable'); safe(renderWalls, '#wallsBox'); safe(renderTrend, '#pcrChart'); }
  if (S.market) { safe(renderPx, '#pxChart'); safe(renderLadder, '#ladderTbl'); safe(renderSwings, '#swingTbl'); safe(renderDS, '#dsTbl'); safe(renderStocks, '#contrib'); safe(renderMomentum, '#momBox'); safe(renderNext, '#nextBox'); safe(renderSheet, '#markSheet'); }
  safe(renderMemory, '#memBox');
  if (S.oi && S.market) { safe(renderExtras, '#extraBox'); safe(renderScenarios, '#scenBox'); safe(renderTrend, '#pcrChart'); }
  if (S.oi && S.market) safe(renderDirection, '#scoreTbl');
  if (S.news) { safe(renderNews, '#newsCols'); safe(renderSide, '#sideNews'); }
  safe(renderGlance);
  safe(renderHealth);
}

/* ------------------------------------------------------------------ "today at a glance" strip (top of page) */
function renderGlance() {
  const o = S.oi, m = S.market, spot = S.live?.nifty?.ltp ?? m?.nifty?.ltp ?? o?.spot;
  // writers' box: biggest put wall (floor) → biggest call wall (ceiling), spot marker between them
  if (o && spot) {
    const pw = o.pe_walls?.[0] ?? o.max_pe, cw = o.ce_walls?.[0] ?? o.max_ce, fl = pw?.k, ce = cw?.k;
    if (fl != null && ce != null) {
      const p = Math.max(0, Math.min(100, (spot - fl) / Math.max(ce - fl, 1) * 100));
      const where = spot < fl ? `<span class="down">Below the PUT wall ${fmt(fl)}</span> — support broken, put writers trapped`
        : spot > ce ? `<span class="up">Above the CALL wall ${fmt(ce)}</span> — resistance broken, call writers trapped`
        : `${fmt(spot - fl)} pts above PUT floor · ${fmt(ce - spot)} below CALL ceiling`;
      $('#glBox').title = `Floor = strike with the biggest PUT OI (put sellers defend it → support).\nCeiling = strike with the biggest CALL OI (call sellers defend it → resistance).\nWhite marker = Nifty ${fmt(spot, 1)}.`;
      $('#glBox').innerHTML = `<div class="gl">Writers' box <i>biggest OI walls</i></div>
        <div class="boxbar-l"><span class="up"><small>PUT wall · floor</small><b>${fmt(fl)} <i>${L(pw.oi, 0)}</i></b></span>
          <span class="down r"><small>CALL wall · ceiling</small><b><i>${L(cw.oi, 0)}</i> ${fmt(ce)}</b></span></div>
        <div class="boxbar"><span class="spot" style="left:calc(${p}% - 1.5px)" title="Nifty ${fmt(spot, 1)}"></span></div>
        <div class="gs">${where}</div>`;
    }
  }
  // nearest levels from the S/R ladder
  if (m?.ladder?.length) {
    const lad = m.ladder, f = l => lad.find(x => x.label === l), r1 = f('R1'), s1 = f('S1'), now = f('NOW');
    const row = (t, c, z) => z ? `<span class="t ${c}">${t}</span><span class="v" title="${esc(z.tags.join(' · '))}">${fmt(z.lo)}–${fmt(z.hi)} <small>${esc(z.tags.slice(0, 1).join(''))}</small></span>` : '';
    $('#glLevels').innerHTML = `<div class="gl">Nearest levels <i>S/R ladder</i></div><div class="lvrows">${row('R1', 'r', r1)}` +
      (now ? row('NOW', 'n', now) : `<span class="t n">NOW</span><span class="v">${fmt(spot, 1)} <small>between zones</small></span>`) + `${row('S1', 's', s1)}</div>`;
  }
  // expected range: VIX 1-day (68%) + expiry straddle
  if (m && spot) {
    const vix = m.vix?.ltp, d1 = vix ? spot * vix / 100 / Math.sqrt(365) : null;
    const used = m.today ? m.today.h - m.today.l : null, atr = m.momentum?.atr_daily;
    $('#glRange').innerHTML = `<div class="gl">Expected range <i>today</i></div>
      <div class="gv mono">${d1 ? `${fmt(spot - d1)} – ${fmt(spot + d1)}` : '—'}</div>
      <div class="gs">±${fmt(d1)} pts from VIX ${fmt(vix, 1)}${o?.straddle ? ` · straddle ±${fmt(o.straddle)} to expiry` : ''}${used && atr ? `<br>range used ${fmt(used)} of avg ${fmt(atr)} (${fmt(used / atr * 100)}%)` : ''}</div>`;
  }
  // flow now: what changed in the last 5 min (writers near ATM, futures positioning, VWAP)
  if (o || m) {
    const rows = [];
    const a = o?.last_time ? o.activity_last : o?.activity_open, since = o?.last_time ? `since ${o.last_time}` : 'since 9:15';
    if (a) {
      const net = a.pe_add - a.ce_add, tot = Math.abs(a.pe_add) + Math.abs(a.ce_add) || 1, r = net / tot;
      const [c, t] = r > 0.12 ? ['s', 'PUT writers lead'] : r < -0.12 ? ['r', 'CALL writers lead'] : ['n', 'Both even'];
      rows.push(`<span class="t ${c}">OI</span><span class="v" title="Option writers near ATM ±5 strikes, ${since}">${t} <small>PE ${Ls(a.pe_add)} · CE ${Ls(a.ce_add)}</small></span>`);
    }
    const f = m?.fut;
    if (f?.prev_oi) {
      const b = buildup(f), c = b.score > 0 ? 's' : b.score < 0 ? 'r' : 'n';
      rows.push(`<span class="t ${c}">FUT</span><span class="v" title="${esc(b.text)}">${b.name} <small>OI ${sgn(b.pctOi, 1)}%</small></span>`);
    }
    const fl = S.live?.fut?.ltp ?? f?.ltp;
    if (f?.vwap && fl) {
      const d = fl - f.vwap, c = d > 3 ? 's' : d < -3 ? 'r' : 'n';
      rows.push(`<span class="t ${c}">VWAP</span><span class="v" title="Futures vs today's VWAP: above = buyers winning the day">${d > 3 ? 'Above' : d < -3 ? 'Below' : 'On'} VWAP <small>${sgn(d, 0)} pts (${fmt(f.vwap, 0)})</small></span>`);
    }
    if (rows.length) $('#glFlow').innerHTML = `<div class="gl">Flow now <i>${since}</i></div><div class="lvrows">${rows.join('')}</div>`;
  }
}
function focusSide(sel) {
  const c = $(sel); if (!c) return;
  c.scrollIntoView({ behavior: 'smooth', block: 'start' });
  c.classList.remove('flash'); void c.offsetWidth; c.classList.add('flash');
}

/* ------------------------------------------------------------------ header */
function renderTicker() {
  const o = S.oi, items = [];
  const src = S.live || S.market;   // live strip refreshes every 30 s; market data is the fallback
  if (src) {
    const n = src.nifty, f = src.fut, b = src.banknifty, v = src.vix;
    items.push(['Nifty 50', fmt(n.ltp, 2), `${sgn(n.chg, 1)} (${pct(n.pct)})`]);
    if (f?.ltp) items.push(['Nifty Fut', fmt(f.ltp, 1), `premium ${sgn(f.ltp - n.ltp, 0)}`]);
    if (b) items.push(['Bank Nifty', fmt(b.ltp, 1), pct(b.pct) + (b.expiry ? ` · Expiry : ${shortDate(b.expiry)}` : '')]);
    if (v) items.push(['India VIX', fmt(v.ltp, 2), `${pct(v.pct)} ${v.ltp > 18 ? '· high fear' : v.ltp < 12 ? '· calm' : '· normal'}`]);
  }
  if (o) {
    // PCR 15 min ago, from the server's 5-min snapshots (same expiry): shows which way PCR is moving
    const tl = o.timeline || [], mins = t => { const [h, m] = String(t || '').split(':').map(Number); return h * 60 + m; };
    let ago = '';
    if (tl.length >= 2) {
      const lastM = mins(tl[tl.length - 1].time), old = [...tl].reverse().find(p => mins(p.time) <= lastM - 15);
      if (old?.pcr != null) {
        const d = o.pcr - old.pcr, c = d > 0.005 ? 'up' : d < -0.005 ? 'down' : '';
        ago = ` <small class="${c}" title="PCR at ${old.time} (${fmt(lastM - mins(old.time))} min earlier). Rising = puts being written (support building); falling = calls being written (resistance building).">(${fmt(old.pcr, 2)} 15m ago)</small>`;
      }
    }
    items.push(['PCR', fmt(o.pcr, 2) + ago, o.pcr >= 1 ? '<span class="up">put writers lead</span>' : o.pcr < 0.8 ? '<span class="down">call writers lead</span>' : 'balanced']);
    items.push(['Max Pain', fmt(o.max_pain), `Expiry : ${shortDate(o.expiry)}`]);
  }
  $('#ticker').innerHTML = items.map(([l, v, s]) => `<div class="tk"><div class="l">${l}</div><div class="v num">${v}</div><div class="s num">${s}</div></div>`).join('');
}
function shortDate(iso) {   // '2026-12-29' -> '29Dec' (the one expiry format used across the page)
  if (!iso || !/^\d{4}-\d{2}-\d{2}/.test(iso)) return iso || '—';
  return +iso.slice(8, 10) + ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'][+iso.slice(5, 7) - 1];
}
function tickClock() {
  const t = istNow();
  $('#clock').textContent = t.toTimeString().slice(0, 8) + ' IST';
}
function oiCountdown() {
  const nxt = S.t.oi ? Math.max(0, OI_MS - (Date.now() - S.t.oi)) : 0;
  return `${Math.floor(nxt / 60000)}:${String(Math.floor(nxt / 1000) % 60).padStart(2, '0')}`;
}

/* ------------------------------------------------------------------ 1. direction */
function computeSignals() {
  const o = S.oi, m = S.market, n = S.news, out = [];
  const add = (name, value, score, meaning) => out.push({ name, value, score, meaning });
  const spot = m?.nifty?.ltp ?? o?.spot;
  if (o) {
    const p = o.pcr;
    if (p >= 1.4) add('PCR (Put-Call ratio)', fmt(p, 2), 0, 'Very high: puts heavily written. Bullish, but crowded — sharp pullbacks happen when everyone is on one side.');
    else if (p >= 1.0) add('PCR (Put-Call ratio)', fmt(p, 2), 1, 'Above 1: more put writers than call writers — the big players are defending the downside (supportive).');
    else if (p >= 0.8) add('PCR (Put-Call ratio)', fmt(p, 2), 0, '0.8–1.0: balanced. Neither side dominates, so range-bound trade is more likely.');
    else if (p >= 0.6) add('PCR (Put-Call ratio)', fmt(p, 2), -1, 'Below 0.8: call writers dominate — upside is being capped (bearish tilt).');
    else add('PCR (Put-Call ratio)', fmt(p, 2), 0, 'Below 0.6: extremely bearish positioning; often near a short-term bottom (contrarian).');
    const d = p - o.pcr_open;
    add('PCR trend today', `${fmt(o.pcr_open, 2)} → ${fmt(p, 2)}`, d > 0.05 ? 1 : d < -0.05 ? -1 : 0,
      d > 0.05 ? 'Rising PCR: put writers are adding faster than call writers since the open.' : d < -0.05 ? 'Falling PCR: call writers are gaining ground since the open.' : 'Positioning roughly unchanged since the open.');
    const a = o.activity_open, tot = Math.abs(a.pe_add) + Math.abs(a.ce_add) || 1, net = (a.pe_add - a.ce_add) / tot;
    add('Writers near ATM (today)', `PE ${Ls(a.pe_add)} / CE ${Ls(a.ce_add)}`, net > 0.12 ? 1 : net < -0.12 ? -1 : 0,
      net > 0.12 ? 'Put writers added more than call writers near the current price → floor getting stronger than the ceiling.' : net < -0.12 ? 'Call writers added more than put writers near the current price → ceiling getting stronger.' : 'Both sides adding similar amounts → tight range expected.');
    const dmp = spot - o.max_pain;
    const nearExp = o.days_left <= 1.5;
    add('Spot vs Max Pain', `${sgn(dmp)} pts (MP ${fmt(o.max_pain)})`, nearExp && Math.abs(dmp) > 60 ? -Math.sign(dmp) : 0,
      nearExp ? `Expiry is close (Expiry : ${shortDate(o.expiry)}). Price often gets pulled toward max pain ${fmt(o.max_pain)} as writers defend it.` : 'Max pain matters mostly on expiry day; for now just context.');
  }
  if (m) {
    const pv = m.pivots;
    if (pv && spot) {
      const s = spot > pv.TC ? 1 : spot < pv.BC ? -1 : 0;
      add('Price vs CPR (pivot zone)', `CPR ${fmt(pv.BC)}–${fmt(pv.TC)}`, s, s > 0 ? 'Trading above today\'s CPR → buyers in control of the day.' : s < 0 ? 'Trading below today\'s CPR → sellers in control of the day.' : 'Inside CPR → undecided, wait for a break.');
    }
    const f = m.fut, mo = m.momentum;
    if (f?.vwap) {
      const s = f.ltp > f.vwap + 3 ? 1 : f.ltp < f.vwap - 3 ? -1 : 0;
      add('Futures vs VWAP', `${fmt(f.ltp, 1)} vs ${fmt(f.vwap, 1)}`, s, s > 0 ? 'Futures above VWAP: average buyer today is in profit → dips get bought.' : s < 0 ? 'Futures below VWAP: average buyer is in loss → rallies get sold.' : 'Sitting on VWAP: no intraday edge.');
    }
    if (mo?.ema20 && spot) {
      const s = spot > mo.ema20 && mo.ema20 > mo.ema50 ? 1 : spot < mo.ema20 && mo.ema20 < mo.ema50 ? -1 : 0;
      add('Trend (15-min EMA 20/50)', `${fmt(mo.ema20)} / ${fmt(mo.ema50)}`, s, s > 0 ? 'Price above both averages and short above long → short-term up-trend.' : s < 0 ? 'Price below both averages → short-term down-trend.' : 'Averages mixed → no clean trend.');
    }
    if (mo?.rsi15 != null) {
      const r = mo.rsi15, s = r > 60 ? 1 : r < 40 ? -1 : 0;
      add('Momentum (RSI 15-min)', fmt(r, 1), s, r > 70 ? 'Overbought: strong, but a pause/pullback is likely soon.' : r > 60 ? 'Bullish momentum.' : r < 30 ? 'Oversold: weak, but a bounce is likely soon.' : r < 40 ? 'Bearish momentum.' : 'Neutral momentum (40-60).');
    }
    if (f?.prev_oi) {
      const b = buildup(f); add('Futures build-up', b.name, b.score, b.text);
    }
    const br = m.breadth_n50;
    if (br?.adv != null) {
      const r = br.adv / Math.max(br.dec, 1), s = r > 1.5 ? 1 : r < 0.67 ? -1 : 0;
      add('Breadth (Nifty 50)', `${br.adv} up / ${br.dec} down`, s, s > 0 ? 'Most Nifty stocks are rising — broad, healthy move.' : s < 0 ? 'Most Nifty stocks are falling — broad weakness.' : 'Mixed breadth — stock-specific market.');
    }
    if (m.stocks?.length) {
      const heavy = [...m.stocks].sort((a, b) => b.w - a.w).slice(0, 10), pts = heavy.reduce((a, s) => a + s.pts, 0);
      add('Top-10 heavyweights', `${sgn(pts, 1)} pts`, pts > 20 ? 1 : pts < -20 ? -1 : 0, pts > 20 ? 'The biggest stocks are lifting the index.' : pts < -20 ? 'The biggest stocks are dragging the index.' : 'Heavyweights are flat/mixed — no push from them.');
    }
    if (m.vix?.ltp) {
      const p = m.vix.pct ?? 0, s = p > 4 ? -1 : p < -3 ? 1 : 0;
      add('India VIX (fear gauge)', `${fmt(m.vix.ltp, 2)} (${sgn(p, 1)}%)`, s, s < 0 ? 'Fear rising quickly — option premiums up, larger swings (often on falls).' : s > 0 ? 'Fear cooling — supports a calm/up market and favours option sellers.' : 'Volatility steady.');
    }
    const fii = (m.fiidii || []).find(x => /FII/.test(x.category));
    if (fii) {
      const v = +fii.netValue; add('FII cash (last day)', `₹${sgn(v)} Cr (${fii.date})`, v > 1000 ? 1 : v < -1000 ? -1 : 0,
        v > 1000 ? 'Foreign investors were strong buyers.' : v < -1000 ? 'Foreign investors were heavy sellers — a headwind.' : 'Small FII flow — not a big factor.');
    }
  }
  if (n?.global?.length) {
    const g = Object.fromEntries(n.global.map(x => [x.sym, x]));
    const us = ((g['^GSPC']?.pct ?? 0) + (g['^IXIC']?.pct ?? 0)) / 2;
    const asia = ['^N225', '^HSI', '^KS11'].map(s => g[s]?.pct).filter(x => x != null);
    const as = asia.length ? asia.reduce((a, b) => a + b, 0) / asia.length : 0;
    const comb = us * 0.6 + as * 0.4;
    add('Global cues', `US ${sgn(us, 2)}% · Asia ${sgn(as, 2)}%`, comb > 0.4 ? 1 : comb < -0.4 ? -1 : 0,
      comb > 0.4 ? 'Overseas markets positive — supportive for Indian open.' : comb < -0.4 ? 'Overseas markets weak — risk-off mood, FIIs may sell.' : 'Global mood neutral.');
  }
  return out;
}
function buildup(f) {
  const dp = f.ltp - (f.prev_close ?? (f.ltp - f.chg)), doi = f.oi - f.prev_oi, pctOi = doi / f.prev_oi * 100;
  if (Math.abs(pctOi) < 0.3) return { name: 'No major change', score: 0, text: `Futures OI ${sgn(pctOi, 2)}% — no fresh positions; move is not backed by new money.`, dp, doi, pctOi };
  if (dp > 0 && doi > 0) return { name: 'Long build-up', score: 1, text: 'Price ↑ and OI ↑: fresh buying in futures — bullish.', dp, doi, pctOi };
  if (dp < 0 && doi > 0) return { name: 'Short build-up', score: -1, text: 'Price ↓ and OI ↑: fresh selling in futures — bearish.', dp, doi, pctOi };
  if (dp > 0 && doi < 0) return { name: 'Short covering', score: 1, text: 'Price ↑ but OI ↓: sellers exiting — bullish but can fade.', dp, doi, pctOi };
  return { name: 'Long unwinding', score: -1, text: 'Price ↓ and OI ↓: buyers exiting — bearish but weak.', dp, doi, pctOi };
}
function renderDirection() {
  const sig = computeSignals();
  if (!sig.length) return;
  const sum = sig.reduce((a, s) => a + s.score, 0), norm = sum / sig.length;
  const bull = sig.filter(s => s.score > 0).length, bear = sig.filter(s => s.score < 0).length;
  const label = norm > 0.6 ? 'Strong bullish' : norm > 0.3 ? 'Bullish' : norm > 0.1 ? 'Mildly bullish' : norm >= -0.1 ? 'Neutral / sideways' : norm >= -0.3 ? 'Mildly bearish' : norm >= -0.6 ? 'Bearish' : 'Strong bearish';
  S.bias = { label, bull, bear, norm };
  $('#biasVerdict').innerHTML = `<span class="${cls(norm > 0.1 ? 1 : norm < -0.1 ? -1 : 0)}">${label}</span> <span class="small muted">(${bull} bullish · ${bear} bearish · ${sig.length - bull - bear} neutral)</span>`;
  $('#biasNeedle').style.left = `calc(${50 + norm * 50}% - 2px)`;
  $('#biasMiniNeedle').style.left = `calc(${50 + norm * 50}% - 1.5px)`;
  $('#biasMiniTxt').innerHTML = `<span class="${cls(norm > 0.1 ? 1 : norm < -0.1 ? -1 : 0)}">${label}</span> <span class="small muted">${bull}↑ ${bear}↓</span>`;
  $('#scoreTbl').innerHTML = `<tr><th class="l">Signal</th><th class="l">Reading</th><th class="c">Says</th><th class="l">What it means</th></tr>` +
    sig.map(s => `<tr><td class="l"><b>${s.name}</b></td><td class="l num">${s.value}</td><td class="c">${chip(s.score)}</td><td class="l wrap">${s.meaning}</td></tr>`).join('');
  // story
  const m = S.market, o = S.oi, parts = [];
  if (m) {
    parts.push(`Nifty is at <b class="k">${fmt(m.nifty.ltp, 1)}</b> (${pct(m.nifty.pct)}).`);
    const lad = m.ladder || [], r1 = lad.find(x => x.label === 'R1'), s1 = lad.find(x => x.label === 'S1'), now = lad.find(x => x.label === 'NOW');
    if (now) parts.push(`Price is <b>inside a key zone ${fmt(now.lo)}–${fmt(now.hi)}</b> (${now.tags.slice(0, 2).join(', ')}) — expect a fight here.`);
    if (r1) parts.push(`Nearest resistance <b class="down">${fmt(r1.lo)}–${fmt(r1.hi)}</b> (${r1.tags.slice(0, 2).join(', ')}).`);
    if (s1) parts.push(`Nearest support <b class="up">${fmt(s1.lo)}–${fmt(s1.hi)}</b> (${s1.tags.slice(0, 2).join(', ')}).`);
    const st = m.stocks || [], up = st.filter(s => s.pts > 0).sort((a, b) => b.pts - a.pts)[0], dn = st.filter(s => s.pts < 0).sort((a, b) => a.pts - b.pts)[0];
    if (up && dn) parts.push(`Biggest lift: <b>${up.sym}</b> (${sgn(up.pts, 1)} pts); biggest drag: <b>${dn.sym}</b> (${sgn(dn.pts, 1)} pts).`);
  }
  if (o) parts.push(norm > 0.1 ? 'Overall the evidence leans <b class="up">up</b> — dips toward support are more likely to be bought than highs are to be sold.' : norm < -0.1 ? 'Overall the evidence leans <b class="down">down</b> — rallies into resistance are more likely to be sold.' : 'Signals are mixed — <b>range trading</b> between support and resistance is the base case.');
  $('#biasStory').innerHTML = parts.join(' ');
  // range
  if (o && m) {
    const spot = m.nifty.ltp, vix = m.vix?.ltp, d1 = vix ? spot * vix / 100 / Math.sqrt(365) : null;
    const used = m.today ? m.today.h - m.today.l : null, atrD = m.momentum?.atr_daily;
    $('#rangeBox').innerHTML = `<table>
      <tr><td class="l">Writers' range (OI walls)</td><td class="num"><b class="up">${fmt(o.max_pe?.k)}</b> – <b class="down">${fmt(o.max_ce?.k)}</b></td></tr>
      <tr><td class="l">Expiry range (ATM straddle ${fmt(o.straddle, 0)})</td><td class="num">${fmt(o.spot - o.straddle)} – ${fmt(o.spot + o.straddle)}</td></tr>
      <tr><td class="l">1-day range from VIX ${fmt(vix, 1)} (68% odds)</td><td class="num">${d1 ? fmt(spot - d1) + ' – ' + fmt(spot + d1) : '—'}</td></tr>
      <tr><td class="l">Today's range used</td><td class="num">${fmt(used)} pts${atrD ? ` of avg ${fmt(atrD)} (${fmt(used / atrD * 100)}%)` : ''}</td></tr>
    </table><div class="small muted" style="margin-top:6px">${used && atrD && used / atrD > 0.85 ? 'Most of the normal daily range is already done — fresh breakouts late in the day are less reliable.' : 'There is still room left in a normal day\'s range.'}</div>`;
  }
  renderTicker();
}

/* ------------------------------------------------------------------ 2. OI chart */
function oiRows() { const o = S.oi; return o.chain.filter(r => Math.abs(r.k - o.atm) <= 12 * o.step); }
function renderOIChart() {
  const o = S.oi, el = $('#oiChart'), rows = oiRows(), bk = S.base;
  const W = Math.max(el.clientWidth || 900, 640), H = 420, m = { l: 62, r: 14, t: 30, b: 70 };
  const pw = W - m.l - m.r, ph = H - m.t - m.b, gw = pw / rows.length, bw = Math.min(20, gw * 0.36);
  const baseTxt = bk === 'last' ? (o.last_time || 'previous') : '9:15';
  $('#oiCompareTxt').innerHTML = bk === 'last' ? (o.last_time ? `Change = now vs the ${o.last_time} snapshot (what you saw last).` : 'No earlier snapshot yet today — change vs last refresh appears after the next 5-min refresh.') : 'Change = now vs the 9:15 open (= yesterday\'s closing OI).';
  const vf = o.verify || {};
  $('#oiTag').dataset.txt = `Upstox · Expiry : ${shortDate(o.expiry)} · ${o.days_left < 1 ? 'expiry today/tomorrow' : fmt(o.days_left, 1) + ' days left'} · updated ${o.fetched.slice(11, 19)}` +
    (vf.strikes_checked ? ` · ${vf.strikes_checked} strikes verified vs live quotes (ATM last trade ${fmt(vf.atm_last_trade_age_s, 0)}s ago)` : '');
  $('#oiTag').textContent = $('#oiTag').dataset.txt;
  const v = rows.map(r => ({ k: r.k, pe: r.pe_oi, ce: r.ce_oi, peb: bk === 'last' ? r.pe_last : r.pe_open, ceb: bk === 'last' ? r.ce_last : r.ce_open, r }));
  let y0, y1;
  if (S.mode === 'total') { y0 = 0; y1 = Math.max(...v.flatMap(x => [x.pe, x.ce, x.peb, x.ceb])) * 1.08; }
  else { const a = Math.max(...v.flatMap(x => [Math.abs(x.pe - x.peb), Math.abs(x.ce - x.ceb)]), 1) * 1.12; y0 = -a; y1 = a; }
  const Y = val => m.t + ph - (val - y0) / (y1 - y0) * ph, X = i => m.l + gw * i + gw / 2;
  let s = `<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="Open interest by strike"><defs>
    <pattern id="hpe" width="6" height="6" patternUnits="userSpaceOnUse" patternTransform="rotate(45)"><rect width="6" height="6" fill="rgba(47,191,113,.30)"/><rect width="3" height="6" fill="#2fbf71"/></pattern>
    <pattern id="hce" width="6" height="6" patternUnits="userSpaceOnUse" patternTransform="rotate(45)"><rect width="6" height="6" fill="rgba(240,82,90,.30)"/><rect width="3" height="6" fill="#f0525a"/></pattern></defs>`;
  // grid
  const st = niceStep(y1 - y0, 6);
  for (let g = Math.ceil(y0 / st) * st; g <= y1; g += st) {
    s += `<line x1="${m.l}" x2="${W - m.r}" y1="${Y(g)}" y2="${Y(g)}" stroke="${g === 0 ? '#3a475c' : '#1f2a3b'}"/><text x="${m.l - 8}" y="${Y(g) + 4}" fill="#93a1b5" font-size="11.5" text-anchor="end">${fmt(g / 1e5, 0)}L</text>`;
  }
  // ATM band + spot line
  const ai = v.findIndex(x => x.k === o.atm);
  if (ai >= 0) s += `<rect x="${X(ai) - gw / 2}" y="${m.t}" width="${gw}" height="${ph}" fill="rgba(147,161,181,.09)"/>`;
  const sx = X(ai) + (o.spot - o.atm) / o.step * gw;
  // bars
  const bar = (x, now, base, col, pat) => {
    if (S.mode === 'chg') {
      const d = now - base, top = Y(Math.max(d, 0)), bot = Y(Math.min(d, 0));
      return `<rect x="${x}" y="${top}" width="${bw}" height="${Math.max(bot - top, d ? 1 : 0)}" rx="2" fill="${d >= 0 ? `url(#${pat})` : 'none'}" stroke="${col}" stroke-width="${d >= 0 ? 0 : 1.5}" ${d < 0 ? 'stroke-dasharray="4 3"' : ''}/>`;
    }
    const lo = Math.min(now, base); let r = `<rect x="${x}" y="${Y(lo)}" width="${bw}" height="${Y(0) - Y(lo)}" rx="2" fill="${col}"/>`;
    if (now > base) r += `<rect x="${x}" y="${Y(now)}" width="${bw}" height="${Y(base) - Y(now)}" rx="2" fill="url(#${pat})"/>`;
    else if (now < base) r += `<rect x="${x + 0.75}" y="${Y(base)}" width="${bw - 1.5}" height="${Y(now) - Y(base)}" fill="none" stroke="${col}" stroke-width="1.5" stroke-dasharray="4 3"/>`;
    return r;
  };
  v.forEach((x, i) => {
    s += bar(X(i) - bw - 1, x.pe, x.peb, '#2fbf71', 'hpe') + bar(X(i) + 1, x.ce, x.ceb, '#f0525a', 'hce');
    const lab = gw < 44;
    s += `<text x="${X(i)}" y="${H - m.b + 16}" fill="${x.k === o.atm ? '#fff' : '#93a1b5'}" font-size="11.5" font-weight="${x.k === o.atm ? 700 : 400}" text-anchor="${lab ? 'end' : 'middle'}" ${lab ? `transform="rotate(-40 ${X(i)} ${H - m.b + 16})"` : ''}>${x.k}</text>`;
  });
  // max pain marker on axis
  const mi = v.findIndex(x => x.k === o.max_pain);
  if (mi >= 0) s += `<path d="M${X(mi)} ${Y(y0) - 1} l-6 9 h12z" fill="#f5a524"/>`;
  // spot line + label
  s += `<line x1="${sx}" x2="${sx}" y1="${m.t - 6}" y2="${m.t + ph}" stroke="#4c9aff" stroke-width="2" stroke-dasharray="6 4"/>`;
  s += `<rect x="${sx - 52}" y="${m.t - 26}" width="104" height="20" rx="4" fill="#4c9aff"/><text x="${sx}" y="${m.t - 12}" fill="#fff" font-size="12.5" font-weight="700" text-anchor="middle">Nifty ${fmt(o.spot, 1)}</text>`;
  // label biggest walls (total mode)
  if (S.mode === 'total') {
    const ci = v.reduce((b, x, i) => x.ce > v[b].ce ? i : b, 0), pi = v.reduce((b, x, i) => x.pe > v[b].pe ? i : b, 0);
    const put = (i, val, col, dx) => `<text x="${X(i) + dx}" y="${Y(val) - 5}" fill="${col}" font-size="11.5" font-weight="700" text-anchor="middle">${fmt(val / 1e5, 0)}L</text>`;
    s += put(ci, v[ci].ce, '#ff9aa0', bw / 2 + 1);
    if (Math.abs(X(pi) - X(ci)) > 40 || Math.abs(Y(v[pi].pe) - Y(v[ci].ce)) > 16) s += put(pi, v[pi].pe, '#6fe0a2', -bw / 2 - 1);
  }
  // hover targets
  v.forEach((x, i) => { s += `<rect class="hit" data-i="${i}" x="${X(i) - gw / 2}" y="${m.t}" width="${gw}" height="${ph + 20}" fill="transparent"/>`; });
  s += `<text x="${m.l}" y="${H - 6}" fill="#93a1b5" font-size="11">▲ amber = Max Pain ${fmt(o.max_pain)} · grey band = ATM strike · Y-axis in lakh contracts-qty</text></svg><div class="tip" id="oiTip"></div>`;
  el.innerHTML = s;
  const tip = $('#oiTip');
  el.querySelectorAll('.hit').forEach(h => {
    h.addEventListener('mousemove', ev => {
      const x = v[+h.dataset.i], r = x.r, rect = el.getBoundingClientRect();
      const pltp = bk === 'last' ? r.pe_ltp_last : r.pe_close, cltp = bk === 'last' ? r.ce_ltp_last : r.ce_close;
      tip.innerHTML = `<h4>Strike ${x.k}${x.k === o.atm ? ' (ATM)' : ''}</h4>
        <div class="r"><span><i class="sw" style="background:#2fbf71"></i>Put OI at ${baseTxt}</span><b>${L(x.peb, 2)}</b></div>
        <div class="r"><span><i class="sw" style="background:repeating-linear-gradient(45deg,#2fbf71 0 2px,#cfeedd 2px 4px)"></i>Put OI chg</span><b class="${cls(x.pe - x.peb)}">${Ls(x.pe - x.peb, 2)}</b></div>
        <div class="r" style="background:#eaf7ef"><span>Put OI now (${hhmm(o.fetched)})</span><b>${L(x.pe, 2)}</b></div>
        <div class="r"><span>Put premium</span><b>${fmt(r.pe_ltp, 1)} (${sgn(r.pe_ltp - pltp, 1)})</b></div><hr>
        <div class="r"><span><i class="sw" style="background:#f0525a"></i>Call OI at ${baseTxt}</span><b>${L(x.ceb, 2)}</b></div>
        <div class="r"><span><i class="sw" style="background:repeating-linear-gradient(45deg,#f0525a 0 2px,#fbd5d7 2px 4px)"></i>Call OI chg</span><b class="${cls(x.ce - x.ceb)}">${Ls(x.ce - x.ceb, 2)}</b></div>
        <div class="r" style="background:#fdecec"><span>Call OI now (${hhmm(o.fetched)})</span><b>${L(x.ce, 2)}</b></div>
        <div class="r"><span>Call premium</span><b>${fmt(r.ce_ltp, 1)} (${sgn(r.ce_ltp - cltp, 1)})</b></div>
        <hr><div class="small">PE/CE at this strike: <b>${fmt(x.pe / Math.max(x.ce, 1), 2)}</b> → ${x.pe > 1.5 * x.ce ? 'support' : x.ce > 1.5 * x.pe ? 'resistance' : 'contested'}</div>`;
      tip.style.display = 'block';
      const px = ev.clientX - rect.left, w = tip.offsetWidth;
      tip.style.left = (px + 16 + w > rect.width ? px - w - 16 : px + 16) + 'px';
      tip.style.top = Math.max(0, ev.clientY - rect.top - 120) + 'px';
    });
    h.addEventListener('mouseleave', () => tip.style.display = 'none');
  });
}
function renderOIStats() {
  const o = S.oi, dce = o.ce_total - o.ce_total_open, dpe = o.pe_total - o.pe_total_open;
  const pcrTxt = o.pcr >= 1.4 ? 'Very bullish positioning (crowded)' : o.pcr >= 1 ? 'Bullish: put writers dominate' : o.pcr >= 0.8 ? 'Neutral / range' : o.pcr >= 0.6 ? 'Bearish: call writers dominate' : 'Extremely bearish (contrarian bounce risk)';
  $('#oiStats').innerHTML = `
   <div class="box"><h3>PCR</h3><div class="big num">${fmt(o.pcr, 2)}</div><div class="small">${pcrTxt}<br><span class="muted">open ${fmt(o.pcr_open, 2)}${o.pcr_last ? ` · ${o.last_time} ${fmt(o.pcr_last, 2)}` : ''}</span></div></div>
   <div class="box"><h3>Max Pain</h3><div class="big num">${fmt(o.max_pain)}</div><div class="small">Spot is ${sgn(o.spot - o.max_pain)} pts ${o.spot > o.max_pain ? 'above' : 'below'}. ${o.days_left <= 1.5 ? 'Expiry near → strong magnet.' : 'Magnet effect grows near expiry.'}</div></div>
   <div class="box"><h3>Total Call OI</h3><div class="big num down">${L(o.ce_total, 0)}</div><div class="small">today ${Ls(dce, 0)} (${sgn(dce / Math.max(o.ce_total_open, 1) * 100, 0)}%)</div></div>
   <div class="box"><h3>Total Put OI</h3><div class="big num up">${L(o.pe_total, 0)}</div><div class="small">today ${Ls(dpe, 0)} (${sgn(dpe / Math.max(o.pe_total_open, 1) * 100, 0)}%)</div></div>`;
}

/* ------------------------------------------------------------------ 3. writers + table */
function renderWriters() {
  const o = S.oi, a = S.base === 'last' ? o.activity_last : o.activity_open, when = S.base === 'last' ? (o.last_time ? `since ${o.last_time}` : 'since last refresh') : 'since 9:15';
  $('#wrTag').textContent = `ATM ${o.atm} ± 5 strikes · ${when}`;
  const side = (k) => {
    const isCE = k === 'ce', add = isCE ? a.ce_add : a.pe_add, rows = a.rows;
    const lbls = {}; rows.forEach(r => { const l = r[k + '_lbl']; lbls[l] = (lbls[l] || 0) + 1; });
    const top = [...rows].sort((x, y) => y[k + '_d'] - x[k + '_d']).slice(0, 2).filter(r => r[k + '_d'] > 0);
    const cut = [...rows].sort((x, y) => x[k + '_d'] - y[k + '_d']).slice(0, 1).filter(r => r[k + '_d'] < 0);
    const verb = Math.abs(add) < 2e5 ? 'are quiet' : add > 0 ? 'are ADDING positions' : 'are CUTTING positions';
    const wall = isCE ? o.max_ce : o.max_pe;
    const meaning = isCE ? (add > 2e5 ? `They are betting Nifty stays <b>below ${fmt(top[0]?.k ?? wall.k)}</b> → upside capped.` : add < -2e5 ? 'Call sellers are leaving → resistance is weakening, upside can open up.' : 'No fresh pressure from call sellers.')
      : (add > 2e5 ? `They are betting Nifty stays <b>above ${fmt(top[0]?.k ?? wall.k)}</b> → downside protected.` : add < -2e5 ? 'Put sellers are leaving → support is weakening, downside can open up.' : 'No fresh support from put sellers.');
    return `<div class="box wcard ${k}"><div class="head ${isCE ? 'down' : 'up'}">${isCE ? 'CALL' : 'PUT'} writers ${verb} <span class="num">(${Ls(add)})</span></div>
      <ul class="tight">
        ${top.map(r => `<li>Most added at <b>${r.k}</b>: ${Ls(r[k + '_d'])} → <i>${r[k + '_lbl']}</i></li>`).join('')}
        ${cut.map(r => `<li>Most removed at <b>${r.k}</b>: ${Ls(r[k + '_d'])} → <i>${r[k + '_lbl']}</i></li>`).join('')}
        <li class="muted">Strike actions: ${Object.entries(lbls).filter(([l]) => l !== 'No change').map(([l, c]) => `${l} ×${c}`).join(', ') || 'none'}</li>
        <li>Biggest ${isCE ? 'call' : 'put'} wall overall: <b>${fmt(wall.k)}</b> (${L(wall.oi)})</li>
      </ul><div>${meaning}</div></div>`;
  };
  const net = a.pe_add - a.ce_add, tot = Math.abs(a.pe_add) + Math.abs(a.ce_add) || 1;
  const bl = net / tot > 0.12 ? '<span class="up">Put writers are more aggressive → bias up / support holding</span>' : net / tot < -0.12 ? '<span class="down">Call writers are more aggressive → bias down / resistance holding</span>' : 'Both sides similar → range-bound, writers control';
  $('#writersBox').innerHTML = side('ce') + side('pe') + `<div class="box" style="grid-column:1/-1"><b>Bottom line ${when}:</b> ${bl}.</div>`;
}
function renderOITable() {
  const o = S.oi, rows = o.chain.filter(r => Math.abs(r.k - o.atm) <= 5 * o.step);
  const maxCE = Math.max(...rows.map(r => r.ce_oi)), maxPE = Math.max(...rows.map(r => r.pe_oi));
  const lastLbl = o.last_time ? `Δ since ${o.last_time}` : 'Δ last';
  let h = `<tr><th>Call action ${infoBtn('CE')}</th><th>CE ${lastLbl}</th><th>CE Δ day</th><th>CE OI</th><th>CE LTP</th><th class="c">Strike</th><th>PE LTP</th><th>PE OI</th><th>PE Δ day</th><th>PE ${lastLbl}</th><th class="l">Put action ${infoBtn('PE')}</th><th class="l">Status</th></tr>`;
  let spotDone = false;
  const act = (d, p, side) => { if (Math.abs(d) < 1) return '<span class="faint">—</span>'; const [lbl, b] = classifyJS(d, p, side); return `<span class="chip ${b > 0 ? 'bull' : b < 0 ? 'bear' : 'neu'}" title="${esc(ACT_HELP[lbl] || '')}">${lbl}</span>`; };
  [...rows].reverse().forEach(r => {
    if (!spotDone && r.k < o.spot) { h += `<tr class="spotrow"><td colspan="12" class="c">▶ Nifty spot ${fmt(o.spot, 2)} ◀</td></tr>`; spotDone = true; }
    const ratio = r.pe_oi / Math.max(r.ce_oi, 1);
    let status = ratio > 1.5 ? '<span class="up">Support</span>' : ratio < 0.67 ? '<span class="down">Resistance</span>' : '<span class="muted">Contested</span>';
    if (r.ce_oi === maxCE && r.k >= o.spot) status = '<b class="down">Biggest CE wall</b>';
    if (r.pe_oi === maxPE && r.k <= o.spot) status = '<b class="up">Biggest PE wall</b>';
    const cdL = r.ce_oi - r.ce_last, pdL = r.pe_oi - r.pe_last, cdD = r.ce_oi - r.ce_open, pdD = r.pe_oi - r.pe_open;
    const useLast = S.base === 'last';
    h += `<tr class="${r.k === o.atm ? 'atm' : ''}"><td>${act(useLast ? cdL : cdD, useLast ? r.ce_ltp - r.ce_ltp_last : r.ce_ltp - r.ce_close, 'CE')}</td>
      <td class="num ${cls(cdL)}">${Ls(cdL)}</td><td class="num ${cls(cdD)}">${Ls(cdD)}</td><td class="num"><b>${L(r.ce_oi)}</b></td><td class="num">${fmt(r.ce_ltp, 1)}</td>
      <td class="c num"><b>${r.k}</b>${r.k === o.atm ? ' <span class="chip info">ATM</span>' : ''}</td>
      <td class="num">${fmt(r.pe_ltp, 1)}</td><td class="num"><b>${L(r.pe_oi)}</b></td><td class="num ${cls(pdD)}">${Ls(pdD)}</td><td class="num ${cls(pdL)}">${Ls(pdL)}</td>
      <td class="l">${act(useLast ? pdL : pdD, useLast ? r.pe_ltp - r.pe_ltp_last : r.pe_ltp - r.pe_close, 'PE')}</td><td class="l">${status}</td></tr>`;
  });
  $('#oiTable').innerHTML = h;
}
/* What each action label means. Read from two numbers per strike: is OI rising or falling, and is the option's premium rising or falling. */
const ACT_HELP = {
  'Call writing': 'Call OI up, premium down. New sellers are writing calls at this strike: they expect Nifty to stay below it. The ceiling is getting stronger. Bearish for Nifty.',
  'Call buying': 'Call OI up, premium up. New buyers are taking calls: they expect a rise above this strike. Bullish for Nifty.',
  'Short covering': 'Call OI down, premium up. Call sellers are buying back at a loss because Nifty is rising toward their strike. The ceiling is giving way, and these moves can be fast. Bullish for Nifty.',
  'Call unwinding': 'Call OI down, premium down. Call positions are being closed while the premium falls, usually call buyers giving up after a dip or on time decay. The ceiling is neither building nor breaking. Neutral.',
  'Put writing': 'Put OI up, premium down. New sellers are writing puts at this strike: they expect Nifty to stay above it. The floor is getting stronger. Bullish for Nifty.',
  'Put buying': 'Put OI up, premium up. New buyers are taking puts, either as a bet on a fall or as a hedge. Bearish for Nifty.',
  'Put short-cover': 'Put OI down, premium up. Put sellers are buying back at a loss because Nifty is falling toward their strike. The floor is giving way, and these moves can be fast. Bearish for Nifty.',
  'Put unwinding': 'Put OI down, premium down. Put positions are being closed while the premium falls. The floor at this strike is getting thinner, so it is marked red. If Nifty is rising, this is mostly put buyers giving up, which is not a bearish sign on its own.',
};
const ACT_NOTE = 'On expiry day most strikes show unwinding or short covering as positions are closed before 15:30, so read these labels lightly that day.';
function infoBtn(side) {
  return `<button type="button" class="ibtn" data-side="${side}" aria-label="What the ${side === 'CE' ? 'call' : 'put'} action labels mean">i</button>`;
}
function infoHTML(side) {
  const keys = side === 'CE' ? ['Call writing', 'Call buying', 'Short covering', 'Call unwinding'] : ['Put writing', 'Put buying', 'Put short-cover', 'Put unwinding'];
  return `<h4>${side === 'CE' ? 'Call' : 'Put'} action: what the labels mean</h4>` +
    keys.map(k => `<p><b>${k}</b> ${esc(ACT_HELP[k])}</p>`).join('') + `<p class="muted">${ACT_NOTE}</p>`;
}
(function infoPopover() {   // one floating box, shown on hover or click of any ⓘ button; fixed position so table scroll areas don't clip it
  const pop = document.createElement('div');
  pop.id = 'infoPop'; pop.setAttribute('role', 'tooltip'); document.body.appendChild(pop);
  let pinned = null;
  const show = b => {
    pop.innerHTML = infoHTML(b.dataset.side); pop.style.display = 'block';
    const r = b.getBoundingClientRect(), w = pop.offsetWidth, h = pop.offsetHeight;
    pop.style.left = Math.max(8, Math.min(r.left + r.width / 2 - w / 2, innerWidth - w - 8)) + 'px';
    pop.style.top = (r.bottom + 8 + h > innerHeight ? Math.max(8, r.top - h - 8) : r.bottom + 8) + 'px';
  };
  const hide = () => { if (!pinned) pop.style.display = 'none'; };
  document.addEventListener('mouseover', e => { const b = e.target.closest?.('.ibtn'); if (b) show(b); });
  document.addEventListener('mouseout', e => { if (e.target.closest?.('.ibtn')) hide(); });
  document.addEventListener('click', e => {
    const b = e.target.closest?.('.ibtn');
    if (b) { pinned = pinned === b ? null : b; pinned ? show(b) : (pop.style.display = 'none'); return; }
    if (!e.target.closest?.('#infoPop')) { pinned = null; pop.style.display = 'none'; }
  });
  document.addEventListener('keydown', e => { if (e.key === 'Escape') { pinned = null; pop.style.display = 'none'; } });
  window.addEventListener('scroll', () => { pinned = null; pop.style.display = 'none'; }, { passive: true });
})();
function classifyJS(d, p, side) {
  if (d > 0 && p <= 0) return [side === 'CE' ? 'Call writing' : 'Put writing', side === 'CE' ? -1 : 1];
  if (d > 0 && p > 0) return [side === 'CE' ? 'Call buying' : 'Put buying', side === 'CE' ? 1 : -1];
  if (d < 0 && p > 0) return [side === 'CE' ? 'Short covering' : 'Put short-cover', side === 'CE' ? 1 : -1];
  return [side === 'CE' ? 'Call unwinding' : 'Put unwinding', side === 'CE' ? 0 : -1];
}

/* ------------------------------------------------------------------ 4. walls */
function renderWalls() {
  const o = S.oi, w = o.walls, box = $('#wallsBox');
  if (!w) { box.innerHTML = '<div class="box muted">Wall data needs a server restart: close the dashboard window and run start_dashboard.bat.</div>'; return; }
  // both tables share one scale, so a longer bar always means more OI
  const mx = Math.max(1, ...[...w.ce, ...w.pe].flatMap(x => [x.oi, x.open]));
  // the blue line is Nifty: it sits above the first strike below the price
  const top = (arr, c) => arr.map((x, i) => `<tr class="${x.crossed ? 'passed' : ''}${i && x.dist < 0 && arr[i - 1].dist >= 0 ? ' nline' : ''}"${x.crossed ? ` title="Nifty ${fmt(o.spot, 0)} has already ${c === 'ce' ? 'risen above' : 'fallen below'} this strike"` : ''}><td class="l num"><b>${fmt(x.k)}</b></td>
    <td class="wbar"><div class="wtrack" title="${L(x.open)} at the open, ${L(x.oi)} now"><span class="${c}" style="width:${x.oi / mx * 100}%"></span><i style="left:${x.open / mx * 100}%"></i></div></td>
    <td class="num"><b>${L(x.oi)}</b></td><td class="num muted">${Ls(x.oi - x.open)}</td><td class="num muted">${sgn(x.dist)}</td></tr>`).join('');
  const head = '<tr><th class="l">Strike</th><th class="l">Size, | = open</th><th>OI</th><th>Today</th><th>Away</th></tr>';
  box.innerHTML = `<div class="box"><h3 class="down">Resistance: call walls above price</h3><table>${head}${top(w.ce, 'ce')}</table></div>
    <div class="box"><h3 class="up">Support: put walls below price</h3><table>${head}${top(w.pe, 'pe')}</table></div>`;

  // who is leaving: one sentence for the whole picture
  const C = w.sides.CE?.pct, P = w.sides.PE?.pct, out = x => x <= -3, add = x => x >= 3, s = w.since;
  const both = C == null || P == null ? 'Changes appear after about 30 minutes of data.'
    : out(C) && out(P) ? `Both sides are closing positions, so neither side is winning.`
    : out(C) && !out(P) ? `Call sellers are leaving while put sellers stay: <b class="up">the ceiling is the weaker side ▲</b>.`
    : out(P) && !out(C) ? `Put sellers are leaving while call sellers stay: <b class="down">the floor is the weaker side ▼</b>.`
    : add(C) && add(P) ? 'Both sides are adding: sellers expect price to stay between the walls.'
    : add(C) ? `Call sellers are adding: <b class="down">the ceiling is getting heavier ▼</b>.`
    : add(P) ? `Put sellers are adding: <b class="up">the floor is getting heavier ▲</b>.` : 'Little change on either side.';
  $('#wallSum').innerHTML = `${both}${C != null && P != null ? ` <span class="muted num">Since ${s}: calls above price ${sgn(C, 1)}%, puts below price ${sgn(P, 1)}%${w.closed ? ', including the final adjustments after the close' : ''}.</span>` : ''}`;

  const CHIP = { weakening: ['warn', 'Weakening'], building: ['neu', 'Building'], holding: ['neu', 'Holding'], crossed: ['info', 'Crossed'] };
  const say = r => {
    const ce = r.side === 'CE', k = fmt(r.k), off = r.peak > 0 ? (1 - r.oi / r.peak) * 100 : 0;
    const peak = off >= 5 && r.peak_t !== 'now' ? `${fmt(off)}% below its peak (${L(r.peak, 0)} at ${r.peak_t === '9:15' ? 'the open' : r.peak_t}). ` : '';
    if (r.status === 'crossed') return `Price is ${ce ? 'above' : 'below'} it. ` + (r.lean ? `Sellers giving up adds to the ${ce ? 'rise' : 'fall'}.` : `Sellers still hold it; back ${ce ? 'below' : 'above'} ${k} they regain control.`);
    if (r.status === 'weakening') return `${peak}Breaks on a 5-min close ${ce ? 'above' : 'below'} ${k}.`;
    if (r.status === 'building') return `Getting stronger as ${ce ? 'resistance' : 'support'}.`;
    return peak || 'No big change.';
  };
  const live = `<tr class="spotrow"><td class="l">Nifty</td><td class="l num" colspan="6">${fmt(o.spot, 1)}</td></tr>`;
  let h = `<tr><th class="l">Strike</th><th class="l">OI today</th><th>Open → now</th><th>Since ${s || '—'}</th><th class="l">Who is acting</th><th class="l">Status</th><th class="l">What it means</th></tr>`, done = false;
  w.rows.forEach(r => {
    if (!done && r.k < o.spot) { h += live; done = true; }
    const ce = r.side === 'CE', [cc, txt] = CHIP[r.status];
    h += `<tr class="${r.status === 'holding' ? 'quiet' : ''}"><td class="l num"><b>${fmt(r.k)}</b> <b class="${ce ? 'down' : 'up'}">${ce ? 'Call' : 'Put'}</b></td><td class="l">${spark(r.path, ce ? '#f0525a' : '#2fbf71', `${fmt(r.k)} ${ce ? 'call' : 'put'} OI through the day`)}</td>
      <td class="num">${L(r.open, 0)} → <b>${L(r.oi, 0)}</b></td><td class="num"><b>${Ls(r.chg, 0)}</b> <span class="muted">${sgn(r.pct, 0)}%</span></td>
      <td class="l">${r.action}</td><td class="l"><span class="chip ${cc}">${txt}</span>${r.lean ? ` <b class="${cls(r.lean)}" title="The way this leans for Nifty">${r.lean > 0 ? '▲' : '▼'}</b>` : ''}</td><td class="l wrap">${say(r)}</td></tr>`;
  });
  if (!done) h += live;
  $('#wallTbl').innerHTML = h;
}
function spark(v, col, label) {   // OI path: starts at the open, dot = now; each row has its own scale
  const W = 116, H = 26, lo = Math.min(...v), hi = Math.max(...v), X = i => 3 + i / Math.max(v.length - 1, 1) * (W - 9), Y = x => 4 + (hi - x) / (hi - lo || 1) * (H - 8);
  return `<svg class="spark" width="${W}" height="${H}" viewBox="0 0 ${W} ${H}" role="img" aria-label="${esc(label)}"><line x1="3" x2="${W - 6}" y1="${Y(v[0])}" y2="${Y(v[0])}" stroke="#3a475c" stroke-dasharray="2 3"/><path d="${v.map((x, i) => `${i ? 'L' : 'M'}${X(i).toFixed(1)} ${Y(x).toFixed(1)}`).join(' ')}" fill="none" stroke="${col}" stroke-width="1.8" stroke-linejoin="round"/><circle cx="${X(v.length - 1)}" cy="${Y(v[v.length - 1])}" r="3" fill="${col}"/></svg>`;
}

/* ------------------------------------------------------------------ 5. price chart */
function renderPx() {
  const mk = S.market, el = $('#pxChart'), cs = S.tf === '5' ? mk.c5 : mk.c15, spot = mk.nifty.ltp;
  if (!cs?.length) { el.innerHTML = '<div class="muted">No candles yet.</div>'; return; }
  const W = Math.max(el.clientWidth || 1000, 700), H = 560, lp = Math.max(250, W * 0.27), m = { l: 10, r: 62 + lp, t: 14, b: 34 };
  const pw = W - m.l - m.r, ph = H - m.t - m.b;
  const lad = mk.ladder || [], ds = (mk.zones || []).filter(z => z.tf === '15m' || z.tf === '1D' && Math.abs((z.lo + z.hi) / 2 - spot) < spot * 0.02);
  let lo = Math.min(...cs.map(c => c.l)), hi = Math.max(...cs.map(c => c.h));
  const near = lad.filter(z => ['R1', 'R2', 'S1', 'S2', 'NOW'].includes(z.label));
  near.forEach(z => { lo = Math.min(lo, z.lo); hi = Math.max(hi, z.hi); });
  const pad = (hi - lo) * 0.04; lo -= pad; hi += pad;
  const Y = p => m.t + (hi - p) / (hi - lo) * ph, n = cs.length, cw = pw / n, X = i => m.l + cw * i + cw / 2;
  const tIndex = t => { let k = cs.findIndex(c => c.t >= t); return k < 0 ? n : k; };
  let s = `<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="Nifty candles with support and resistance zones">`;
  const st = niceStep(hi - lo, 9);
  for (let g = Math.ceil(lo / st) * st; g <= hi; g += st) s += `<line x1="${m.l}" x2="${m.l + pw}" y1="${Y(g)}" y2="${Y(g)}" stroke="#1f2a3b"/><text x="${m.l + pw + 6}" y="${Y(g) + 4}" fill="#93a1b5" font-size="11.5">${fmt(g)}</text>`;
  // sessions
  let lastDay = '';
  cs.forEach((c, i) => {
    const d = c.t.slice(0, 10);
    if (d !== lastDay) { if (i) s += `<line x1="${X(i) - cw / 2}" x2="${X(i) - cw / 2}" y1="${m.t}" y2="${m.t + ph}" stroke="#2b384d" stroke-dasharray="3 4"/>`; s += `<text x="${X(i) - cw / 2 + 4}" y="${H - 8}" fill="#cfd8e6" font-size="11.5" font-weight="600">${new Date(d + 'T00:00:00').toLocaleDateString('en-IN', { day: '2-digit', month: 'short' })}</text>`; lastDay = d; }
    else if (i % (S.tf === '5' ? 12 : 8) === 0) s += `<text x="${X(i)}" y="${H - 20}" fill="#93a1b5" font-size="11" text-anchor="middle">${hhmm(c.t)}</text>`;
  });
  // zones (ladder bands)
  const labels = [], dsLab = [];
  if ($('#lyZones').checked) lad.forEach(z => {
    const col = z.side === 'resistance' ? '240,82,90' : z.side === 'support' ? '47,191,113' : '76,154,255';
    const y1 = Y(Math.min(z.hi, hi)), y2 = Y(Math.max(z.lo, lo));
    if (z.hi >= lo && z.lo <= hi) s += `<rect x="${m.l}" y="${y1}" width="${pw}" height="${Math.max(y2 - y1, 3)}" fill="rgba(${col},.15)" stroke="rgba(${col},.55)" stroke-width="1"/>`;
    labels.push({ y: Y(Math.min(Math.max(z.mid, lo), hi)), off: z.mid > hi ? '↑' : z.mid < lo ? '↓' : '', col: `rgb(${col})`,
      l1: `${z.label}  ${fmt(z.lo)} – ${fmt(z.hi)}`, st: z.stars, l2: z.tags.slice(0, 3).join(' · ') });
  });
  if ($('#lyDS').checked) ds.forEach(z => {
    if (z.hi < lo || z.lo > hi) return;
    const i0 = Math.min(tIndex(z.t), n - 1), x0 = i0 <= 0 ? m.l : X(i0) - cw / 2, col = z.type === 'demand' ? '#2fbf71' : '#f0525a';
    const y1 = Y(z.hi), y2 = Y(z.lo);
    s += `<rect x="${x0}" y="${y1}" width="${m.l + pw - x0}" height="${Math.max(y2 - y1, 3)}" fill="${z.type === 'demand' ? 'rgba(47,191,113,.10)' : 'rgba(240,82,90,.10)'}" stroke="${col}" stroke-width="1.2" stroke-dasharray="6 3"/>`;
    dsLab.push({ x: x0 + 4, y: z.type === 'demand' ? y2 + 15 : y1 - 5, col, t: `${z.type === 'demand' ? 'DEMAND' : 'SUPPLY'} ${z.tf} ${fmt(z.lo)}–${fmt(z.hi)}` });
  });
  if ($('#lySwing').checked) (mk.swings || []).forEach(z => {   // 1H / 4H / daily turning zones: violet, so they differ from the OI-based bands
    if (z.hi < lo || z.lo > hi) return;
    const y1 = Y(z.hi), y2 = Y(z.lo);
    s += `<rect x="${m.l}" y="${y1}" width="${pw}" height="${Math.max(y2 - y1, 3)}" fill="rgba(167,139,250,.12)" stroke="#a78bfa" stroke-width="1.6"/>`;
    dsLab.push({ x: m.l + pw - 214, y: y1 + 13, col: '#c4b1ff', t: `TURNED ${z.days} DAYS ${fmt(z.lo)}–${fmt(z.hi)}` });
  });
  if ($('#lyCPR').checked && mk.pivots) {
    const p = mk.pivots;
    s += `<rect x="${m.l}" y="${Y(p.TC)}" width="${pw}" height="${Math.max(Y(p.BC) - Y(p.TC), 2)}" fill="rgba(167,139,250,.18)" stroke="#a78bfa" stroke-dasharray="4 3"/>`;
    labels.push({ y: Y((p.TC + p.BC) / 2), col: '#a78bfa', l1: `CPR ${fmt(p.BC)} – ${fmt(p.TC)}`, l2: 'today\'s central pivot range' });
    const f = mk.fut;
    if (f?.vwap) { const vw = f.vwap - (f.ltp - spot); if (vw > lo && vw < hi) { s += `<line x1="${m.l}" x2="${m.l + pw}" y1="${Y(vw)}" y2="${Y(vw)}" stroke="#f5a524" stroke-width="1.5" stroke-dasharray="8 4"/>`; labels.push({ y: Y(vw), col: '#f5a524', l1: `VWAP ≈ ${fmt(vw)}`, l2: 'futures VWAP in spot terms' }); } }
  }
  // candles
  const bw = Math.max(2, Math.min(12, cw * 0.62));
  cs.forEach((c, i) => {
    const up = c.c >= c.o, col = up ? '#26a69a' : '#ef5350';
    s += `<line x1="${X(i)}" x2="${X(i)}" y1="${Y(c.h)}" y2="${Y(c.l)}" stroke="${col}" stroke-width="1.2"/><rect x="${X(i) - bw / 2}" y="${Y(Math.max(c.o, c.c))}" width="${bw}" height="${Math.max(Math.abs(Y(c.o) - Y(c.c)), 1)}" fill="${col}"/>`;
  });
  // zone memory from the alert engine: flips (orange) and broken zones (faded, crossed out)
  const mem = S.alertMem || { levels: [], zones: [] };
  mem.levels.forEach(l => {
    if (l.hi < lo || l.lo > hi) return;
    const y1 = Y(l.hi), y2 = Y(l.lo), flip = l.status === 'flipped';
    s += `<rect x="${m.l}" y="${y1}" width="${pw}" height="${Math.max(y2 - y1, 3)}" fill="${flip ? 'rgba(245,165,36,.20)' : 'none'}" stroke="#f5a524" stroke-width="${flip ? 1.5 : 1.2}" ${flip ? '' : 'stroke-dasharray="5 4"'}/>`;
    labels.push({ y: Y((l.lo + l.hi) / 2), col: '#f5a524', l1: `${flip ? 'FLIP' : 'BREAK?'}  ${fmt(l.lo)} – ${fmt(l.hi)}`, l2: flip ? `was ${l.orig_role} → now ${l.role}` : `possible break of ${l.role}` });
  });
  mem.zones.forEach(z => {
    if (z.hi < lo || z.lo > hi) return;
    const y1 = Y(z.hi), y2 = Y(z.lo);
    s += `<rect x="${m.l}" y="${y1}" width="${pw}" height="${Math.max(y2 - y1, 3)}" fill="rgba(147,161,181,.08)" stroke="#5f6d82" stroke-dasharray="2 4"/><line x1="${m.l}" x2="${m.l + pw}" y1="${y2}" y2="${y1}" stroke="#5f6d82" stroke-width="1"/>`;
    labels.push({ y: Y((z.lo + z.hi) / 2), col: '#93a1b5', l1: `BROKEN ${z.type}  ${fmt(z.lo)} – ${fmt(z.hi)}`, l2: `may now act as ${z.type === 'demand' ? 'supply' : 'demand'}` });
  });
  // demand/supply box captions (drawn over candles, on a dark pill, never stacked)
  let lastY = -99;
  dsLab.sort((a, b) => a.y - b.y).forEach(d => {
    if (d.y < m.t + 12 || d.y > m.t + ph - 2 || d.y - lastY < 18) return;   // captions never stack
    const w = d.t.length * 6.6 + 10;
    s += `<rect x="${d.x}" y="${d.y - 12}" width="${w}" height="16" rx="3" fill="rgba(11,16,25,.85)"/><text x="${d.x + 5}" y="${d.y}" fill="${d.col}" font-size="11.5" font-weight="600">${d.t}</text>`;
    lastY = d.y;
  });
  // LTP line
  s += `<line x1="${m.l}" x2="${m.l + pw}" y1="${Y(spot)}" y2="${Y(spot)}" stroke="#4c9aff" stroke-width="2.4"/>`;
  s += `<rect x="${m.l}" y="${Y(spot) - 11}" width="78" height="22" rx="4" fill="#4c9aff"/><text x="${m.l + 39}" y="${Y(spot) + 5}" fill="#fff" font-size="13" font-weight="700" text-anchor="middle">${fmt(spot, 1)}</text>`;
  labels.push({ y: Y(spot), col: '#4c9aff', l1: `LIVE  ${fmt(spot, 2)}`, l2: `${sgn(mk.nifty.chg, 1)} (${sgn(mk.nifty.pct, 2)}%)`, live: true });
  // ladder panel with collision avoidance
  const lx = W - lp + 8, gap = 36;
  labels.sort((a, b) => a.y - b.y);
  const ys = labels.map(l => l.y);
  for (let i = 0; i < ys.length; i++) ys[i] = Math.max(ys[i], i ? ys[i - 1] + gap : m.t + 12);
  const over = ys.length ? ys[ys.length - 1] - (H - m.b - 8) : 0;
  if (over > 0) { ys[ys.length - 1] -= over; for (let i = ys.length - 2; i >= 0; i--) ys[i] = Math.min(ys[i], ys[i + 1] - gap); }
  s += `<line x1="${W - lp - 4}" x2="${W - lp - 4}" y1="${m.t}" y2="${H - m.b}" stroke="#263246"/><text x="${lx}" y="${m.t - 2}" fill="#93a1b5" font-size="11">PRICE LADDER (high → low)</text>`;
  labels.forEach((l, i) => {
    const y = ys[i];
    s += `<path d="M${m.l + pw} ${l.y} L${W - lp - 4} ${l.y} L${lx - 4} ${y - 4}" stroke="${l.col}" fill="none" stroke-width="1" opacity=".7"/>`;
    s += `<text x="${lx}" y="${y - 2}" fill="${l.col}" font-size="13" font-weight="700">${l.off || ''}${esc(l.l1)} ${l.st ? '<tspan fill="#f5a524">' + '★'.repeat(l.st) + '</tspan>' : ''}</text>`;
    s += `<text x="${lx}" y="${y + 13}" fill="#93a1b5" font-size="11">${esc((l.l2 || '').slice(0, 52))}</text>`;
  });
  s += '</svg>';
  el.innerHTML = s;
}
function renderLadder() {
  const mk = S.market, spot = mk.nifty.ltp;
  let h = `<tr><th class="l">Level</th><th>Zone</th><th class="c">Strength</th><th class="c">Held</th><th class="c">Timeframes</th><th>Distance</th><th class="l">Why (sources)</th></tr>`, done = false;
  (mk.ladder || []).forEach(z => {
    if (!done && z.mid < spot && z.side !== 'battle') { h += `<tr class="spotrow"><td class="l">LIVE</td><td class="num">${fmt(spot, 1)}</td><td colspan="5"></td></tr>`; done = true; }
    h += `<tr><td class="l"><b class="${z.side === 'resistance' ? 'down' : z.side === 'support' ? 'up' : ''}">${z.label}</b></td><td class="num"><b>${fmt(z.lo)} – ${fmt(z.hi)}</b></td><td class="c">${stars(z.stars)}</td><td class="c num">${z.side === 'battle' ? '<span class="faint">—</span>' : holdTxt(z.hold)}</td><td class="c">${tfChips(z.tfs)}</td><td class="num">${z.side === 'battle' ? 'price inside' : sgn(z.side === 'resistance' ? z.dist : -z.dist)}</td><td class="l wrap small">${z.tags.map(esc).join(' · ')}</td></tr>`;
  });
  if (!done) h += `<tr class="spotrow"><td class="l">LIVE</td><td class="num">${fmt(spot, 1)}</td><td colspan="5"></td></tr>`;
  $('#ladderTbl').innerHTML = h;
}
function renderSwings() {
  const mk = S.market, z = mk.swings || [], spot = mk.nifty.ltp;
  let done = false;
  const live = `<tr class="spotrow"><td class="l">LIVE</td><td class="num">${fmt(spot, 1)}</td><td colspan="4"></td></tr>`;
  let h = `<tr><th class="l">Acts as</th><th>Zone to draw</th><th class="c">Turned here on</th><th class="c">Seen on</th><th class="c">Held</th><th>Distance</th></tr>`;
  z.forEach(x => {
    if (!done && x.hi < spot) { h += live; done = true; }
    const c = x.side === 'resistance' ? 'down' : x.side === 'support' ? 'up' : '';
    h += `<tr><td class="l"><b class="${c}">${x.side === 'resistance' ? 'Resistance' : x.side === 'support' ? 'Support' : 'Price inside'}</b> <span class="small muted">${{ H: 'old highs', L: 'old lows', B: 'old highs and lows' }[x.kind]}</span></td><td class="num"><b>${fmt(x.lo)} – ${fmt(x.hi)}</b></td><td class="c">${x.days} days</td><td class="c">${tfChips(x.tfs)}</td><td class="c num">${holdTxt(x.hold)}</td><td class="num">${x.side === 'battle' ? '—' : fmt(x.dist) + ' pts ' + (x.side === 'resistance' ? 'above' : 'below')}</td></tr>`;
  });
  if (!done) h += live;
  $('#swingTbl').innerHTML = z.length ? h : '<tr><td class="l muted">No area within 3% where price turned on two or more days.</td></tr>';
}
function renderDS() {
  const z = (S.market.zones || []).filter(x => Math.abs(x.dist) <= S.market.nifty.ltp * 0.03);
  $('#dsTbl').innerHTML = `<tr><th class="l">Type</th><th>Zone</th><th class="c">Candle</th><th>Formed</th><th class="c">Retests</th><th class="c">Held</th><th>Distance</th></tr>` +
    (z.length ? z.map(x => `<tr><td class="l"><b class="${x.type === 'demand' ? 'up' : 'down'}">${x.type === 'demand' ? 'Demand (buy zone)' : 'Supply (sell zone)'}</b></td><td class="num"><b>${fmt(x.lo)} – ${fmt(x.hi)}</b></td><td class="c">${TF_NAME[x.tf] || x.tf}</td><td class="num">${new Date(x.t).toLocaleString('en-IN', { day: '2-digit', month: 'short', hour: x.tf === '1D' ? undefined : '2-digit', minute: x.tf === '1D' ? undefined : '2-digit', hour12: false })}</td><td class="c">${x.tests === 0 ? '<span class="chip bull">fresh</span>' : x.tests}</td><td class="c num">${holdTxt(x.hold)}</td><td class="num">${fmt(x.dist)} pts ${x.type === 'demand' ? 'below' : 'above'}</td></tr>`).join('')
      : '<tr><td colspan="7" class="l muted">No fresh zones nearby.</td></tr>');
}

/* ------------------------------------------------------------------ order flow (Nifty futures) */
async function loadFlow() {
  try { S.flow = await getJSON('/api/orderflow'); } catch (e) { S.flow = null; }
  safe(renderFlow, '#flowMsg');
}
const qty = x => Math.abs(x) >= 1e5 ? fmt(x / 1e5, 1) + 'L' : Math.abs(x) >= 1000 ? fmt(x / 1000, 1) + 'k' : fmt(x);
const sq = x => (x > 0 ? '+' : x < 0 ? '−' : '') + qty(Math.abs(x));
function renderFlow() {
  const f = S.flow, msg = $('#flowMsg'), body = $('#flowBody'), tag = $('#flowTag');
  const say = t => { msg.innerHTML = t ? `<div class="box muted">${t}</div>` : ''; };
  if (!f) { body.style.display = 'none'; tag.textContent = ''; return say('Order flow is not available (server not reachable).'); }
  tag.textContent = `${{ live: 'recording', closed: 'market closed', connecting: 'connecting…', error: 'not recording' }[f.status] || f.status}${f.days ? ` · ${f.days} day${f.days > 1 ? 's' : ''} saved` : ''}`;
  tag.title = f.single_pct == null ? '' : `${f.single_pct}% of today's quantity came as single trades (surest buy/sell split); ${f.missed_pct}% was missed while not recording.`;
  const has = f.bars?.length;
  body.style.display = has ? '' : 'none';
  say(f.status === 'error' ? `<b class="down">Not recording.</b> ${esc(f.detail)}. It keeps retrying.` : has ? '' :
    f.status === 'closed' ? 'Recording starts by itself when the market opens at 9:15, as long as this dashboard is running. Past order flow cannot be loaded.' : 'Connected. Waiting for the first trades.');
  if (!has) return;
  const all = f.cvd, day = all[all.length - 1].v, b = f.bars[f.bars.length - 1], d5 = b.buy - b.sell, p5 = d5 / Math.max(b.buy + b.sell, 1) * 100;
  const l = f.last, who = p => p >= 15 ? '<span class="up">buyers in a hurry</span>' : p <= -15 ? '<span class="down">sellers in a hurry</span>' : 'balanced';
  $('#flowStats').innerHTML = `
    <div class="box"><h3>This candle (${b.t})</h3><div class="big num ${cls(d5)}">${sq(d5)}</div><div class="small">${sgn(p5, 0)}% · ${who(p5)}</div></div>
    <div class="box"><h3>Since the open</h3><div class="big num ${cls(day)}">${sq(day)}</div><div class="small">bought minus sold</div></div>
    <div class="box"><h3>Busiest price</h3><div class="big num">${fmt(f.poc)}</div><div class="small">futures; most traded ${f.tick}-pt band today</div></div>
    <div class="box"><h3>Waiting orders</h3><div class="big num">${l.tsq ? fmt(l.tbq / l.tsq, 2) : '—'}</div><div class="small">buy ÷ sell quantity in the book; can be cancelled any time</div></div>`;
  drawFootprint(f);
  $('#flowZones').innerHTML = `<tr><th class="l">Level</th><th>Zone (spot)</th><th>Bought</th><th>Sold</th><th class="c">Difference</th><th class="l">What happened</th></tr>` + (f.zones.length ? f.zones.map(z =>
    `<tr><td class="l"><b class="${z.side === 'resistance' ? 'down' : 'up'}">${esc(z.label)}</b> <span class="small muted">${z.side}</span></td><td class="num"><b>${fmt(z.lo)} – ${fmt(z.hi)}</b></td><td class="num">${qty(z.buy)}</td><td class="num">${qty(z.sell)}</td><td class="c num ${cls(z.pct)}">${sgn(z.pct, 0)}%</td><td class="l wrap">${chip(z.lean, z.lean > 0 ? '▲' : z.lean < 0 ? '▼' : '•')} ${esc(z.read)}</td></tr>`).join('')
    : '<tr><td colspan="6" class="l muted">Price has not traded at any listed level in the last 30 minutes.</td></tr>');
  lineChart($('#cvdChart'), all.map(x => ({ ...x, time: x.t })), 'v', 'Running total: bought minus sold (futures quantity)', '#a78bfa', sq,
    p => `<div class="r"><span>Running total</span><b>${sq(p.v)}</b></div><div class="r"><span>Nifty futures</span><b>${fmt(p.c, 1)}</b></div>`);
}
function drawFootprint(f) {
  const el = $('#flowChart'), bars = f.bars, W = Math.max(el.clientWidth || 900, 640), m = { l: 8, r: 62, t: 8, b: 54 };
  const lo0 = Math.min(...bars.map(b => b.l)), hi0 = Math.max(...bars.map(b => b.h));
  const step = [5, 10, 20, 25, 50, 100].find(s => (hi0 - lo0) / s <= 18) || 200;
  const lo = Math.floor(lo0 / step) * step, rows = Math.floor(hi0 / step) - lo / step + 1, rh = rows <= 10 ? 24 : 19, ph = rows * rh, H = m.t + ph + m.b;
  const cw = (W - m.l - m.r) / Math.max(bars.length, 6), Y = r => m.t + (rows - 1 - r) * rh;
  const grid = bars.map(b => { const g = {}; Object.entries(b.cells).forEach(([p, [u, d]]) => { const r = Math.floor(p / step) - lo / step; (g[r] = g[r] || [0, 0])[0] += u; g[r][1] += d; }); return g; });
  const mx = Math.max(1, ...grid.flatMap(g => Object.values(g).flat()));
  let s = `<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="Bought and sold quantity by price for each 5-minute candle">`;
  for (let r = 0; r < rows; r++) s += `<line x1="${m.l}" x2="${W - m.r}" y1="${Y(r) + rh}" y2="${Y(r) + rh}" stroke="#18202d"/><text x="${W - m.r + 8}" y="${Y(r) + rh - 5}" fill="#8b98ad" font-size="11.5">${fmt(lo + r * step)}</text>`;
  bars.forEach((b, i) => {
    const x = m.l + i * cw, half = (cw - 12) / 2, up = b.c >= b.o, py = p => m.t + ph - (p - lo) / step * rh;
    const top = py(Math.max(b.o, b.c)), bot = py(Math.min(b.o, b.c)), col = up ? '#26a69a' : '#ef5350';
    s += `<line x1="${x + 4}" x2="${x + 4}" y1="${py(b.h)}" y2="${py(b.l)}" stroke="${col}" stroke-width="1.4"/><rect x="${x + 2}" y="${top}" width="4" height="${Math.max(bot - top, 2)}" fill="${col}"/>`;
    Object.entries(grid[i]).forEach(([r, [u, d]]) => {
      const y = Y(+r), a = v => (0.07 + 0.6 * v / mx).toFixed(2), tx = (v, cx) => v && half > 26 ? `<text x="${cx}" y="${y + rh / 2 + 4}" fill="#e9eef5" font-size="11" text-anchor="middle">${qty(v)}</text>` : '';
      s += `<g><title>${b.t} · ${fmt(lo + r * step)}–${fmt(lo + r * step + step)}: sold ${qty(d)}, bought ${qty(u)}</title><rect x="${x + 10}" y="${y + 1}" width="${half - 1}" height="${rh - 2}" rx="2" fill="rgba(240,82,90,${a(d)})"/><rect x="${x + 10 + half}" y="${y + 1}" width="${half - 1}" height="${rh - 2}" rx="2" fill="rgba(47,191,113,${a(u)})"/>${tx(d, x + 9 + half / 2)}${tx(u, x + 9 + half * 1.5)}</g>`;
    });
    const d = b.buy - b.sell, cx = x + 10 + half;
    s += `<text x="${cx}" y="${m.t + ph + 18}" fill="${d > 0 ? '#6fe0a2' : d < 0 ? '#ff9aa0' : '#8b98ad'}" font-size="12" font-weight="700" text-anchor="middle">${sq(d)}</text><text x="${cx}" y="${m.t + ph + 36}" fill="#8b98ad" font-size="11.5" text-anchor="middle">${b.t}</text>`;
  });
  el.innerHTML = s + `<text x="${W - m.r + 8}" y="${m.t + ph + 18}" fill="#8b98ad" font-size="10.5">difference</text></svg>`;
}

/* ------------------------------------------------------------------ 6. stocks */
function renderStocks() {
  const mk = S.market, st = mk.stocks || [];
  const ups = st.filter(s => s.pts > 0).sort((a, b) => b.pts - a.pts).slice(0, 8), dns = st.filter(s => s.pts < 0).sort((a, b) => a.pts - b.pts).slice(0, 8);
  const mx = Math.max(...st.map(s => Math.abs(s.pts)), 1);
  const row = s => `<div><b>${s.sym}</b> <span class="small ${cls(s.pct)}">${sgn(s.pct, 2)}%</span></div><div class="bar"><div class="mid"></div><span style="${s.pts >= 0 ? `left:50%;width:${s.pts / mx * 50}%;background:#2fbf71` : `right:50%;width:${-s.pts / mx * 50}%;background:#f0525a`}" title="${esc(s.name)} weight ${s.w}%"></span></div><div class="num ${cls(s.pts)}" style="text-align:right">${sgn(s.pts, 1)}</div>`;
  const totUp = st.filter(s => s.pts > 0).reduce((a, s) => a + s.pts, 0), totDn = st.filter(s => s.pts < 0).reduce((a, s) => a + s.pts, 0);
  $('#contrib').innerHTML = `<div class="contrib">${ups.map(row).join('')}<div style="grid-column:1/-1;border-top:1px solid var(--line);margin:4px 0"></div>${dns.map(row).join('')}</div>
    <div class="small muted" style="margin-top:8px">All gainers add <b class="up">${sgn(totUp, 1)}</b> pts, all losers remove <b class="down">${sgn(totDn, 1)}</b> pts (approx., weight-based).</div>`;
  const b = mk.breadth_n50 || {}, ba = mk.breadth_all || {};
  const bar = (a, d) => { const t = (a || 0) + (d || 0) || 1; return `<div class="breadth"><span style="width:${a / t * 100}%;background:#2fbf71"></span><span style="width:${d / t * 100}%;background:#f0525a"></span></div>`; };
  $('#breadthBox').innerHTML = `<div class="small">Nifty 50: <b class="up">${b.adv ?? '—'} up</b> / <b class="down">${b.dec ?? '—'} down</b></div>${bar(b.adv, b.dec)}
    <div class="small" style="margin-top:8px">Whole NSE: <b class="up">${fmt(ba.adv)}</b> / <b class="down">${fmt(ba.dec)}</b></div>${bar(ba.adv, ba.dec)}
    <div class="small muted" style="margin-top:6px">Nifty P/E ${fmt(b.pe, 1)} · 52-wk range ${fmt(b.year_low)} – ${fmt(b.year_high)}</div>`;
  $('#heat').innerHTML = (mk.sectors || []).filter(x => x.sym !== 'NIFTY 50').sort((a, b) => b.pct - a.pct).map(x => {
    const a = Math.min(Math.abs(x.pct) / 2.5, 1) * 0.75 + 0.12, c = x.pct >= 0 ? `rgba(47,191,113,${a})` : `rgba(240,82,90,${a})`;
    return `<div style="background:${c}" title="${x.adv ?? ''} up / ${x.dec ?? ''} down"><span>${esc(x.name)}</span><b>${sgn(x.pct, 2)}%</b></div>`;
  }).join('');
  const heavy = [...st].sort((a, b) => b.w - a.w).slice(0, 12);
  $('#heavyTbl').innerHTML = `<tr><th class="l">Stock</th><th class="l">Sector</th><th>Weight</th><th>LTP</th><th>Change</th><th>Nifty pts</th><th>Day low – high</th><th class="l">Effect</th></tr>` +
    heavy.map(s => `<tr><td class="l"><b>${s.sym}</b></td><td class="l small muted">${esc(s.ind)}</td><td class="num">${fmt(s.w, 1)}%</td><td class="num">${fmt(s.ltp, 1)}</td><td class="num">${pct(s.pct)}</td><td class="num ${cls(s.pts)}"><b>${sgn(s.pts, 1)}</b></td><td class="num small">${fmt(s.low, 1)} – ${fmt(s.high, 1)}</td><td class="l">${Math.abs(s.pts) < 3 ? '<span class="muted">neutral</span>' : s.pts > 0 ? '<span class="up">pulling up</span>' : '<span class="down">dragging down</span>'}</td></tr>`).join('');
}

/* ------------------------------------------------------------------ 7. momentum */
function renderMomentum() {
  const mk = S.market, mo = mk.momentum || {}, spot = mk.nifty.ltp, f = mk.fut || {};
  const card = (t, v, s, txt) => `<div class="box"><h3>${t}</h3><div class="big num">${v}</div><div>${chip(s)}</div><div class="small" style="margin-top:4px">${txt}</div></div>`;
  const r = mo.rsi15, r5 = mo.rsi5;
  const t = istNow(), mins = Math.min(Math.max((t.getHours() * 60 + t.getMinutes()) - 555, 1), 375);
  const pace = f.volume && f.avg_vol10 ? (f.volume / f.avg_vol10) / (mins / 375) : null;
  const orTxt = mo.or_high ? (spot > mo.or_high ? 'Above the first-15-min high → bulls won the opening battle.' : spot < mo.or_low ? 'Below the first-15-min low → bears won the opening battle.' : 'Still inside the opening range → wait for a break.') : '';
  const used = mk.today ? mk.today.h - mk.today.l : null;
  $('#momBox').innerHTML = [
    card('RSI · 15 min', fmt(r, 1), r > 60 ? 1 : r < 40 ? -1 : 0, r > 70 ? 'Overbought – strong but stretched.' : r < 30 ? 'Oversold – weak but stretched.' : r > 60 ? 'Buyers in control.' : r < 40 ? 'Sellers in control.' : 'No momentum edge (40-60).'),
    card('RSI · 5 min', fmt(r5, 1), r5 > 60 ? 1 : r5 < 40 ? -1 : 0, 'Faster read for the last hour.'),
    card('EMA 20 / 50 (15m)', `${fmt(mo.ema20)} / ${fmt(mo.ema50)}`, spot > mo.ema20 && mo.ema20 > mo.ema50 ? 1 : spot < mo.ema20 && mo.ema20 < mo.ema50 ? -1 : 0, `Price is ${spot > mo.ema20 ? 'above' : 'below'} EMA20 and ${spot > mo.ema50 ? 'above' : 'below'} EMA50.`),
    card('Futures VWAP', fmt(f.vwap, 1), f.ltp > f.vwap ? 1 : -1, `Futures ${fmt(f.ltp, 1)} is ${sgn(f.ltp - f.vwap, 1)} pts from VWAP.`),
    card('Opening range (9:15-9:30)', `${fmt(mo.or_low)} – ${fmt(mo.or_high)}`, spot > mo.or_high ? 1 : spot < mo.or_low ? -1 : 0, orTxt),
    card('Day range vs normal', `${fmt(used)} / ${fmt(mo.atr_daily)}`, 0, used && mo.atr_daily ? `${fmt(used / mo.atr_daily * 100)}% of the average daily range is used.` : ''),
    card('Futures volume pace', pace ? fmt(pace, 2) + '×' : '—', 0, pace ? (pace > 1.2 ? 'Heavier than usual → conviction behind the move.' : pace < 0.8 ? 'Lighter than usual → moves may not sustain.' : 'Normal participation.') + ` (${fmt(f.volume / 1e5, 1)}L vs 10-day avg ${fmt(f.avg_vol10 / 1e5, 1)}L/day)` : ''),
    card('Last 30 minutes', `${sgn(mo.last30_chg, 1)} pts`, mo.last30_chg > 15 ? 1 : mo.last30_chg < -15 ? -1 : 0, 'Very recent push; helps spot sudden spikes/falls.'),
  ].join('');
}

/* ------------------------------------------------------------------ 8. extras */
function renderExtras() {
  const o = S.oi, mk = S.market, f = mk.fut, spot = mk.nifty.ltp;
  const b = f?.prev_oi ? buildup(f) : null;
  const prem = f ? f.ltp - spot : null, dte = f ? Math.max((new Date(f.expiry + 'T15:30:00+05:30') - Date.now()) / 864e5, 0.1) : null;
  const fair = dte ? spot * 0.065 * dte / 365 : null;
  const skew = f?.tbq && f?.tsq ? f.tbq / f.tsq : null;
  $('#extraBox').innerHTML = `
    <div class="box"><h3>Expected move (options pricing)</h3>
      <div class="big num">± ${fmt(o.straddle)} pts</div>
      <div class="small">ATM ${o.atm} straddle (CE+PE) till Expiry : ${shortDate(o.expiry)}. Range <b>${fmt(o.spot - o.straddle)} – ${fmt(o.spot + o.straddle)}</b>. ATM IV ${fmt(o.atm_iv, 1)}%.</div>
      <div class="small muted" style="margin-top:4px">If price leaves this range, option sellers are wrong-footed and moves can accelerate.</div></div>
    <div class="box"><h3>Futures build-up</h3>
      ${b ? `<div class="big">${chip(b.score, b.name)}</div><div class="small" style="margin-top:4px">${b.text}<br>Price ${sgn(b.dp, 1)} pts · OI ${Ls(b.doi)} (${sgn(b.pctOi, 2)}%) vs yesterday · OI now ${L(f.oi)}</div>` : '<div class="muted">Not available.</div>'}</div>
    <div class="box"><h3>Futures premium & order book</h3>
      <div class="big num">${sgn(prem, 1)} pts</div>
      <div class="small">Fair premium ≈ ${fmt(fair, 0)} pts (${fmt(dte, 0)} days to Expiry : ${f?.expiry ? shortDate(f.expiry) : '—'}). ${prem > fair + 25 ? 'Rich premium → traders paying up to be long (bullish).' : prem < fair - 25 ? 'Thin premium → short positions heavy (bearish).' : 'Normal premium.'}<br>
      Pending buy vs sell qty: <b>${skew ? fmt(skew, 2) + '×' : '—'}</b> ${skew ? (skew > 1.15 ? '(more buyers waiting)' : skew < 0.87 ? '(more sellers waiting)' : '(balanced)') : ''}</div></div>`;
}
function lineChart(el, pts, key, title, col, fmtY, tipFn) {   // tipFn(point) -> tooltip rows; default = OI snapshot values
  const W = Math.max(el.clientWidth || 500, 320), H = 220, m = { l: 56, r: 14, t: 24, b: 28 };
  if (pts.length < 2) { el.innerHTML = `<div class="box muted small">${title}: collecting data — ${pts.length} snapshot so far today. Keep the server running; a point is saved every 5 min during market hours.</div>`; return; }
  const ys = pts.map(p => p[key]), y0 = Math.min(...ys), y1 = Math.max(...ys), pd = (y1 - y0 || 1) * 0.12;
  const lo = y0 - pd, hi = y1 + pd, X = i => m.l + i / (pts.length - 1) * (W - m.l - m.r), Y = v => m.t + (hi - v) / (hi - lo) * (H - m.t - m.b);
  let s = `<svg viewBox="0 0 ${W} ${H}"><text x="${m.l}" y="14" fill="#cfd8e6" font-size="12.5" font-weight="600">${title}</text>`;
  const st = niceStep(hi - lo, 4);
  for (let g = Math.ceil(lo / st) * st; g <= hi; g += st) s += `<line x1="${m.l}" x2="${W - m.r}" y1="${Y(g)}" y2="${Y(g)}" stroke="#1f2a3b"/><text x="${m.l - 6}" y="${Y(g) + 4}" fill="#93a1b5" font-size="11" text-anchor="end">${fmtY(g)}</text>`;
  if (key === 'pcr') [0.8, 1.0].forEach(r => { if (r > lo && r < hi) s += `<line x1="${m.l}" x2="${W - m.r}" y1="${Y(r)}" y2="${Y(r)}" stroke="#5f6d82" stroke-dasharray="4 4"/><text x="${W - m.r}" y="${Y(r) - 3}" fill="#93a1b5" font-size="10.5" text-anchor="end">${r === 1 ? 'PCR 1 (bullish above)' : '0.8'}</text>`; });
  s += `<path d="${pts.map((p, i) => `${i ? 'L' : 'M'}${X(i)} ${Y(p[key])}`).join(' ')}" fill="none" stroke="${col}" stroke-width="2"/>`;
  const step = Math.ceil(pts.length / 7);
  pts.forEach((p, i) => { if (i % step === 0 || i === pts.length - 1) s += `<text x="${X(i)}" y="${H - 8}" fill="#93a1b5" font-size="11" text-anchor="middle">${p.time}</text>`; });
  const li = pts.length - 1;
  s += `<circle cx="${X(li)}" cy="${Y(ys[li])}" r="4" fill="${col}" stroke="#131a26" stroke-width="2"/>`;
  s += `<line class="cross" x1="0" x2="0" y1="${m.t}" y2="${H - m.b}" stroke="#93a1b5" stroke-dasharray="3 3" visibility="hidden"/><rect class="ov" x="${m.l}" y="${m.t}" width="${W - m.l - m.r}" height="${H - m.t - m.b}" fill="transparent"/></svg><div class="tip"></div>`;
  el.innerHTML = s;
  const ov = el.querySelector('.ov'), cr = el.querySelector('.cross'), tip = el.querySelector('.tip'), svg = el.querySelector('svg');
  ov.addEventListener('mousemove', ev => {
    const r = svg.getBoundingClientRect(), sx = (ev.clientX - r.left) * W / r.width;
    const i = Math.max(0, Math.min(pts.length - 1, Math.round((sx - m.l) / (W - m.l - m.r) * (pts.length - 1))));
    cr.setAttribute('x1', X(i)); cr.setAttribute('x2', X(i)); cr.setAttribute('visibility', 'visible');
    const p = pts[i];
    tip.innerHTML = `<h4>${p.time}</h4>` + (tipFn ? tipFn(p) : `<div class="r"><span>PCR</span><b>${fmt(p.pcr, 3)}</b></div><div class="r"><span>Nifty</span><b>${fmt(p.spot, 1)}</b></div><div class="r"><span>Call OI</span><b>${L(p.ce_total, 0)}</b></div><div class="r"><span>Put OI</span><b>${L(p.pe_total, 0)}</b></div><div class="r"><span>Max pain</span><b>${fmt(p.max_pain)}</b></div>`);
    tip.style.display = 'block'; tip.style.left = Math.min(ev.clientX - r.left + 14, r.width - 240) + 'px'; tip.style.top = '20px';
  });
  ov.addEventListener('mouseleave', () => { tip.style.display = 'none'; cr.setAttribute('visibility', 'hidden'); });
}
function renderTrend() {
  const tl = S.oi.timeline || [];
  safe(renderTrendConfirm, '#trendConfirm');
  if (S.trend === 'fut') {
    const f = S.market?.fut, exp = f?.expiry ? shortDate(f.expiry) : '';
    const c = (f?.c5 || []).map((p, i, a) => ({ ...p, doi: i ? p.oi - a[i - 1].oi : 0, dp: i ? p.c - a[i - 1].c : 0 }));
    $('#trendNote').textContent = `NIFTY FUT · Expiry : ${exp} · each point = one 5-min futures candle from Upstox (updates with market data, about every 10 min)`;
    const tip = p => `<div class="r"><span>Futures price</span><b>${fmt(p.c, 1)}</b></div><div class="r"><span>Futures OI</span><b>${L(p.oi, 1)}</b></div>` +
      `<div class="r"><span>OI change (5 min)</span><b>${Ls(p.doi)}</b></div><div class="r"><span>Volume</span><b>${L(p.v, 1)}</b></div>` +
      `<div class="r"><span>Bar reads</span><b>${barRead(p.dp, p.doi)}</b></div>`;
    lineChart($('#pcrChart'), c, 'oi', `Nifty futures OI (Expiry : ${exp})`, '#f5b041', v => L(v, 1), tip);
    lineChart($('#spotChart'), c, 'c', `Nifty futures price (Expiry : ${exp})`, '#4c9aff', v => fmt(v), tip);
    return;
  }
  $('#trendNote').textContent = 'Nifty options, current weekly expiry · each point = one 5-min snapshot saved by the server today';
  lineChart($('#pcrChart'), tl, 'pcr', `Options PCR through the day (Expiry : ${shortDate(S.oi.expiry)})`, '#a78bfa', v => fmt(v, 2));
  lineChart($('#spotChart'), tl, 'spot', 'Nifty spot at each snapshot', '#4c9aff', v => fmt(v));
}
function barRead(dp, doi) {
  if (!doi) return '—';
  return dp >= 0 ? (doi > 0 ? 'Long build-up' : 'Short covering') : (doi > 0 ? 'Short build-up' : 'Long unwinding');
}
// Futures vs options: do the two OI pictures point the same way? (a lean, not a signal)
function renderTrendConfirm() {
  const f = S.market?.fut, tl = S.oi?.timeline || [], el = $('#trendConfirm');
  const c = f?.c5 || [];
  let fs = 0, ftxt = 'not enough data';
  if (c.length >= 3) {
    const a = c[Math.max(0, c.length - 7)], z = c[c.length - 1], dp = z.c - a.c, doi = z.oi - a.oi;   // last ~30 min
    const pct = a.oi ? doi / a.oi * 100 : 0, name = Math.abs(pct) < 0.2 ? 'No major change' : barRead(dp, doi);
    fs = name === 'Long build-up' || name === 'Short covering' ? 1 : name === 'Short build-up' || name === 'Long unwinding' ? -1 : 0;
    ftxt = `${name} (price ${sgn(dp, 1)}, OI ${sgn(pct, 2)}% in ~30 min)`;
  }
  let os = 0, otxt = 'not enough snapshots';
  if (tl.length >= 2) {
    const a = tl[Math.max(0, tl.length - 7)], z = tl[tl.length - 1], d = z.pcr - a.pcr;
    os = Math.abs(d) < 0.02 ? 0 : d > 0 ? 1 : -1;
    otxt = `PCR ${fmt(a.pcr, 2)} → ${fmt(z.pcr, 2)} (${os > 0 ? 'put writers adding' : os < 0 ? 'call writers adding' : 'flat'})`;
  }
  const word = s => s > 0 ? 'bullish' : s < 0 ? 'bearish' : 'neutral';
  const agree = fs && os && fs === os, clash = fs && os && fs !== os;
  const verdict = agree ? `<b class="${fs > 0 ? 'up' : 'down'}">Confirmed ${word(fs)}</b>: futures and options OI agree`
    : clash ? '<b style="color:var(--amber)">Conflict</b>: futures and options OI point opposite ways, so treat moves with caution'
    : '<b class="muted">No confirmation</b>: one side is neutral';
  el.innerHTML = `<div class="box small" style="margin-bottom:8px">${verdict}<br>
    <span class="muted">Futures (NIFTY FUT):</span> ${ftxt} · <span class="muted">Options (weekly):</span> ${otxt}
    <span class="muted"> · last ~30 min; a lean, not a trade signal</span></div>`;
}
function renderScenarios() {
  const lad = S.market.ladder || [], g = l => lad.find(z => z.label === l), o = S.oi;
  const R1 = g('R1'), R2 = g('R2'), S1 = g('S1'), S2 = g('S2'), now = g('NOW');
  const z = x => x ? `${fmt(x.lo)}–${fmt(x.hi)}` : '—';
  $('#scenBox').innerHTML = `
    <div class="box" style="border-left:4px solid var(--bull)"><h3 class="up">Bullish case</h3><ul class="tight">
      <li>Trigger: a 15-min close above <b>${R1 ? fmt(R1.hi) : '—'}</b> (R1 ${z(R1)}).</li>
      <li>Confirm: call writers at ${fmt(o.ce_walls[0]?.k)} start unwinding (CE OI falling) and PCR rising.</li>
      <li>Next stop: <b>R2 ${z(R2)}</b>.</li>
      <li>Cancelled if price falls back inside / below ${R1 ? fmt(R1.lo) : '—'}.</li></ul></div>
    <div class="box" style="border-left:4px solid var(--neu)"><h3>Range case (base case when signals are mixed)</h3><ul class="tight">
      <li>Price stays between <b>S1 ${z(S1)}</b> and <b>R1 ${z(R1)}</b>${now ? ` (currently inside ${z(now)})` : ''}.</li>
      <li>Writers keep both walls → premiums decay; ${o.days_left <= 1.5 ? `expiry pull toward max pain ${fmt(o.max_pain)}.` : 'chop around VWAP.'}</li>
      <li>Avoid chasing breakouts without volume / OI confirmation.</li></ul></div>
    <div class="box" style="border-left:4px solid var(--bear)"><h3 class="down">Bearish case</h3><ul class="tight">
      <li>Trigger: a 15-min close below <b>${S1 ? fmt(S1.lo) : '—'}</b> (S1 ${z(S1)}).</li>
      <li>Confirm: put writers at ${fmt(o.pe_walls[0]?.k)} unwinding (PE OI falling) and PCR dropping.</li>
      <li>Next stop: <b>S2 ${z(S2)}</b>.</li>
      <li>Cancelled if price reclaims ${S1 ? fmt(S1.hi) : '—'}.</li></ul></div>`;
}

/* ------------------------------------------------------------------ 9. next day */
function renderNext() {
  const mk = S.market, p = mk.pivots_next, cur = mk.pivots, o = S.oi, t = mk.today;
  if (!p) return;
  const closed = istNow().getHours() * 60 + istNow().getMinutes() >= 930;
  $('#nextTag').textContent = closed ? 'final (market closed)' : 'provisional — updates until 3:30 PM';
  const width = p.width_pct, wTxt = width < 0.2 ? 'NARROW CPR → trending / big-move day likely' : width > 0.45 ? 'WIDE CPR → sideways / range day likely' : 'Average CPR width';
  let rel = '';
  if (cur) rel = p.BC > cur.TC ? 'Higher-value CPR vs today → bullish bias' : p.TC < cur.BC ? 'Lower-value CPR vs today → bearish bias' : 'Overlapping CPR → neutral / consolidation';
  const fd = mk.fiidii || [], fii = fd.find(x => /FII/.test(x.category)), dii = fd.find(x => /DII/.test(x.category));
  const ev = (S.news?.events_upcoming || []).filter(e => (new Date(e.date) - new Date(istNow().toISOString().slice(0, 10))) / 864e5 <= 3);
  const row = (k, v, c) => `<tr><td class="l ${c || ''}"><b>${k}</b></td><td class="num">${fmt(v)}</td></tr>`;
  $('#nextBox').innerHTML = `
    <div class="box"><h3>Tomorrow's pivot levels</h3><table>
      ${row('R2', p.R2, 'down')}${row('R1', p.R1, 'down')}${row('CPR top (TC)', p.TC)}${row('Pivot (P)', p.P)}${row('CPR bottom (BC)', p.BC)}${row('S1', p.S1, 'up')}${row('S2', p.S2, 'up')}</table>
      <div class="small" style="margin-top:6px"><b>${wTxt}</b> (width ${fmt(width, 2)}%).<br>${rel}.</div></div>
    <div class="box"><h3>Today's summary</h3><table>
      <tr><td class="l">Open / High</td><td class="num">${fmt(t?.o, 1)} / ${fmt(t?.h, 1)}</td></tr>
      <tr><td class="l">Low / Last</td><td class="num">${fmt(t?.l, 1)} / ${fmt(t?.c, 1)}</td></tr>
      <tr><td class="l">Change</td><td class="num">${pct(mk.nifty.pct)}</td></tr>
      <tr><td class="l">Closing walls</td><td class="num"><span class="up">${fmt(o?.pe_walls[0]?.k)} PE</span> / <span class="down">${fmt(o?.ce_walls[0]?.k)} CE</span></td></tr>
      <tr><td class="l">PCR (vs open)</td><td class="num">${fmt(o?.pcr, 2)} (${fmt(o?.pcr_open, 2)})</td></tr>
      <tr><td class="l">Next expiry</td><td class="num">${shortDate(o?.days_left < 1 ? o.next_expiry : o?.expiry)}</td></tr></table>
      <div class="small muted" style="margin-top:6px">FII cash ${fii ? `<b class="${cls(+fii.netValue)}">₹${sgn(+fii.netValue)} Cr</b>` : '—'} · DII ${dii ? `<b class="${cls(+dii.netValue)}">₹${sgn(+dii.netValue)} Cr</b>` : '—'} (${fii?.date || ''})</div></div>
    <div class="box"><h3>Checklist before 9:15 tomorrow</h3><ul class="tight">
      <li>GIFT Nifty vs today's close ${fmt(t?.c, 0)} → gap up / down? (see right panel)</li>
      <li>US close &amp; crude overnight (right panel).</li>
      ${ev.map(e => `<li><b class="imp-${e.impact}">${e.date.slice(5)}</b>: ${esc(e.title)}</li>`).join('')}
      <li>Opening vs CPR ${fmt(p.BC)}–${fmt(p.TC)}: above = bullish bias, below = bearish.</li>
      <li>First 15-min range break + OI walls at 9:30 decide the day.</li></ul></div>`;
}

/* ------------------------------------------------------------------ 10. news + sidebar */
function daysTo(d) { const a = new Date(istNow().toISOString().slice(0, 10)), b = new Date(d); return Math.round((b - a) / 864e5); }
function whenTxt(d) { const n = daysTo(d); return n === 0 ? '<b class="imp-high">TODAY</b>' : n === 1 ? '<b class="imp-medium">Tomorrow</b>' : n < 0 ? `${-n}d ago` : `in ${n} days`; }
function renderNews() {
  const n = S.news;
  $('#newsTag').textContent = `updated ${hhmm(n.fetched)}`;
  const evs = [...(n.events_recent || []), ...(n.events_upcoming || [])];
  $('#evTbl').innerHTML = `<tr><th class="l">Date</th><th class="l">Event</th><th class="c">Impact</th><th class="l">Why it matters</th></tr>` +
    evs.map(e => `<tr><td class="l num">${e.date.slice(5)} ${e.time_ist ? '<span class="small muted">' + esc(e.time_ist) + '</span>' : ''}<br><span class="small">${whenTxt(e.date)}</span></td><td class="l wrap"><b>${esc(e.title)}</b> <span class="small muted">${esc(e.region || '')}</span></td><td class="c"><span class="chip ${e.impact === 'high' ? 'bear' : e.impact === 'medium' ? 'warn' : 'neu'}">${e.impact}</span></td><td class="l wrap small">${esc(e.note || '')}</td></tr>`).join('');
  $('#globTbl').innerHTML = `<tr><th class="l">Market</th><th>Last</th><th>Change</th><th class="l">As of (IST)</th></tr>` +
    (n.global || []).map(g => `<tr><td class="l">${esc(g.name)}</td><td class="num">${fmt(g.last, g.last < 200 ? 2 : 0)}</td><td class="num">${pct(g.pct)}</td><td class="l small muted">${g.time}</td></tr>`).join('');
  const list = (title, items) => `<h3 style="margin:10px 0 4px">${title}</h3>` + (items?.length ? items.slice(0, 6).map(i => `<div class="hl"><a href="${safeUrl(i.link)}" target="_blank" rel="noopener">${esc(i.title)}</a><div class="m">${esc(i.source)} · ${i.time}</div></div>`).join('') : '<div class="muted small">No fresh headlines.</div>');
  const sn = (n.stock_news || []).map(s => `<div class="hl"><b>${s.sym}</b> <span class="${cls(s.pct)}">${sgn(s.pct, 2)}%</span> <span class="small muted">(${sgn(s.pts, 1)} Nifty pts)</span>${s.items.map(i => `<div><a href="${safeUrl(i.link)}" target="_blank" rel="noopener">${esc(i.title)}</a> <span class="m">${esc(i.source)}</span></div>`).join('') || '<div class="small muted">no stock-specific headline today</div>'}</div>`).join('');
  $('#newsCols').innerHTML = list('Indian market', n.news?.india) + list('RBI / economy', n.news?.rbi) + list('Global / US', n.news?.global) + `<h3 style="margin:10px 0 4px">Why today's big Nifty movers are moving</h3>${sn || '<div class="muted small">—</div>'}` +
    (n.errors?.length ? `<div class="err">${n.errors.map(esc).join('<br>')}</div>` : '');
}
function renderSide() {
  const n = S.news, g = Object.fromEntries((n.global || []).map(x => [x.sym, x]));
  const sp = g['^GSPC'], nq = g['^IXIC'], dj = g['^DJI'], vx = g['^VIX'], ty = g['^TNX'];
  if (sp) {
    const avg = ((sp.pct || 0) + (nq?.pct || 0)) / 2;
    const tone = avg > 0.4 ? '<span class="up">Positive cue</span> for Indian open (IT especially).' : avg < -0.4 ? `<span class="down">Negative cue</span> — risk-off; ${nq?.pct < -1 ? 'IT stocks may open weak, ' : ''}FIIs may sell.` : 'Neutral cue for India.';
    $('#sideUS').innerHTML = `<div class="small">Wall St ${avg >= 0 ? 'closed higher' : 'closed lower'}: S&amp;P ${pct(sp.pct)}, Nasdaq ${pct(nq?.pct)}, Dow ${pct(dj?.pct)}. US VIX ${fmt(vx?.last, 1)} (${pct(vx?.pct, 1)}), 10Y yield ${fmt(ty?.last, 2)}%.</div><div class="small" style="margin-top:4px">${tone}</div><div class="small faint">as of ${sp.time} IST</div>`;
  }
  const gi = n.gift || [];
  $('#sideGift').innerHTML = gi.length ? gi.map(i => `<div class="hl"><a href="${safeUrl(i.link)}" target="_blank" rel="noopener">${esc(i.title)}</a><div class="m">${esc(i.source)} · ${i.time}</div></div>`).join('') : '<div class="small muted">No GIFT Nifty headline in the last few hours (GIFT Nifty matters most before 9:15).</div>';
  const br = g['BZ=F'], inr = g['INR=X'], dx = g['DX-Y.NYB'];
  const asia = ['^N225', '^HSI', '^KS11'].map(s => g[s]).filter(Boolean);
  $('#sideAsia').innerHTML = `<div class="gq">${asia.map(a => `<span>${a.name}</span><span class="num">${fmt(a.last, 0)}</span><span class="num">${pct(a.pct)}</span>`).join('')}
    ${br ? `<span>Brent crude</span><span class="num">$${fmt(br.last, 2)}</span><span class="num">${pct(br.pct)}</span>` : ''}
    ${inr ? `<span>USD/INR</span><span class="num">${fmt(inr.last, 2)}</span><span class="num">${pct(inr.pct)}</span>` : ''}
    ${dx ? `<span>Dollar index</span><span class="num">${fmt(dx.last, 2)}</span><span class="num">${pct(dx.pct)}</span>` : ''}</div>
    <div class="small" style="margin-top:6px">${br?.pct > 1 ? 'Crude up sharply → negative for India (oil importer; hurts OMCs, paints, aviation). ' : br?.pct < -1 ? 'Crude falling → positive for India. ' : ''}${inr?.pct > 0.3 ? 'Rupee weakening → FII outflow pressure, IT exporters benefit.' : inr?.pct < -0.3 ? 'Rupee strengthening → supportive for FII flows.' : ''}</div>`;
  $('#sideNews').innerHTML = (n.highlights || []).map(i => `<div class="hl"><a href="${safeUrl(i.link)}" target="_blank" rel="noopener">${esc(i.title)}</a><div class="m">${esc(i.source)} · ${i.time}</div></div>`).join('');
}

/* ------------------------------------------------------------------ alerts */
async function loadAlerts() {
  let j;
  try { j = await getJSON('/api/alerts?since=0'); } catch (e) { return; }
  S.alertMem = j.memory; S.alerts = j.alerts;
  const key = 'alertSeen_' + j.day, seen = +(localStorage.getItem(key) || 0);
  const fresh = j.alerts.filter(a => a.id > seen);
  fresh.forEach(a => { toast(a); desktop(a); });
  const crit = fresh.filter(a => a.level === 'critical').pop();
  if (crit) flash(crit);
  if (j.alerts.length) localStorage.setItem(key, Math.max(...j.alerts.map(a => a.id)));
  renderAlertLog();
  safe(renderEarly, '#earlyList');   // its 5th line shows the latest early-warning alert
}

// ---------------------------------------------------------------- early warnings (right column, above alerts)
async function loadEarly() {
  try { S.early = await getJSON('/api/early'); } catch (e) { S.early = null; }
  safe(renderEarly, '#earlyList');
  try { S.sched = await getJSON('/api/events'); } catch (e) { S.sched = null; }
  safe(renderSched, '#schedList');
  safe(renderGlance);
}
function renderSched() {
  const box = $('#schedList'), ev = S.sched?.upcoming;
  if (!ev) { box.innerHTML = '<div class="small muted">Events not available (server not reachable).</div>'; return; }
  if (!ev.length) { box.innerHTML = '<div class="small muted">No high/medium-impact events in the next 7 days.</div>'; return; }
  const LV = { soon: 'warn', high: 'watch', medium: 'ok' };
  box.innerHTML = ev.map(e => {
    const open = S.evOpen === e.id ? ' open' : '';
    return `<details data-id="${esc(e.id)}" class="lv-${LV[e.level] || 'ok'}"${open}><summary><span class="ewd"></span><span class="ewl">${esc(e.short)}</span>` +
      `<span class="ews">${esc(e.when)} · ${esc(e.in)}</span></summary><div class="ewbody"><div class="evt">${esc(e.title)}</div>${secHTML(e.sections)}</div></details>`;
  }).join('');
  box.querySelectorAll('details').forEach(d => d.addEventListener('toggle', () => {
    if (d.open) { S.evOpen = d.dataset.id; box.querySelectorAll('details[open]').forEach(o => { if (o !== d) o.open = false; }); }
    else if (S.evOpen === d.dataset.id) S.evOpen = null;
  }));
}
const EW_RANK = { crit: 0, warn: 1, watch: 2, ok: 3, na: 4 };
function ewRow(id, lvl, label, state, body) {
  const open = S.ewOpen === id ? ' open' : '';
  return `<details data-id="${id}" class="lv-${lvl}"${open}><summary><span class="ewd"></span><span class="ewl">${label}</span><span class="ews">${state}</span></summary><div class="ewbody">${body}</div></details>`;
}
function secHTML(secs) {   // [{h, b:[..]} | {h, kv:[[k,v]..]} | {h, news:[..]}] -> headed bullet lists
  return (secs || []).map(s => {
    let li = '';
    if (s.b) li = s.b.map(x => `<li>${esc(x)}</li>`).join('');
    if (s.kv) li = s.kv.map(([k, v]) => `<li><b>${esc(k)}</b> → ${esc(v)}</li>`).join('');
    if (s.news) li = s.news.map(n => `<li>${/^https:\/\//.test(n.link || '') ? `<a href="${safeUrl(n.link)}" target="_blank" rel="noopener noreferrer">${esc(n.t)}</a>` : esc(n.t)} <span class="muted">· ${esc(n.s)} ${esc(n.time)}</span></li>`).join('');
    return `<div class="sec${s.muted ? ' muted' : ''}"><div class="sh">${esc(s.h)}</div><ul>${li}</ul></div>`;
  }).join('');
}
function ewBody(g) {
  if (g.sections) return secHTML(g.sections);
  return (g.what ? `<p><b class="k">What:</b> ${esc(g.what)}</p>` : '') + (g.now ? `<p><b class="k">Now:</b> ${esc(g.now)}</p>` : '') +
    (g.impact ? `<p><b class="k">Impact:</b> ${esc(g.impact)}</p>` : '') || '<p class="muted">No data yet.</p>';
}
function ewShort(a) {   // one-line label for the "Last fired" row
  const t = a.title;
  let m;
  if (a.kind === 'wexit' && (m = t.match(/(CALL|PUT) writers.* at ([\d,]+)/))) return `${m[1] === 'CALL' ? 'Call' : 'Put'} writers left ${m[2]}`;
  if (a.kind === 'wallweak' && (m = t.match(/(CALL|PUT) wall ([\d,]+)/))) return `${m[2]} ${m[1] === 'CALL' ? 'CE' : 'PE'} wall ${a.level === 'critical' ? 'GIVING WAY' : 'weakening'}`;
  if (a.kind === 'confluence' && (m = t.match(/(UPSIDE|DOWNSIDE)/))) return `${m[1] === 'UPSIDE' ? 'UP' : 'DOWN'} break setup`;
  if (a.kind === 'eventout') return t.replace(/^EVENT OUT: /, '').slice(0, 34);
  return { futburst: 'Futures burst', bnlead: 'Bank Nifty leading', global: 'Global move', vixfast: 'VIX jump' }[a.kind] || t.slice(0, 30);
}
function renderEarly() {
  const e = S.early, box = $('#earlyList');
  if (!e) { box.innerHTML = '<div class="small muted">Early-warning data not available (server not reachable).</div>'; return; }
  const gs = (e.gauges || []).slice().sort((a, b) => EW_RANK[a.level] - EW_RANK[b.level] || (b.pin - a.pin));
  // shown: anything at watch level or worse, plus the two strong walls; the rest fold into one "normal" line
  const show = gs.filter(g => EW_RANK[g.level] <= 2 || g.pin);
  const rest = gs.filter(g => !show.includes(g));
  const rows = show.map(g => ewRow(g.id, g.level, esc(g.label), esc(g.state), ewBody(g)));
  if (rest.length) {
    const lines = rest.map(g => `<p><b>${esc(g.label)}</b> · ${esc(g.state)}${g.now ? `<br><span class="muted">${esc(g.now)}</span>` : ''}</p>`).join('');
    const SH = { futvol: 'Fut volume', futlead: 'Fut vs spot', bank: 'Bank Nifty', global: 'Global', vix: 'VIX' };
    rows.push(ewRow('rest', 'ok', `${rest.length} more`, 'all normal ▸', `<p class="muted">${esc(rest.map(g => SH[g.id] || g.label).join(' · '))}</p>` + lines));
  }
  const last = [...(S.alerts || [])].reverse().find(a => ['wexit', 'futburst', 'wallweak', 'bnlead', 'global', 'vixfast', 'confluence', 'eventout'].includes(a.kind));
  if (last) rows.push(ewRow('last', last.level === 'critical' ? 'crit' : 'warn', `Last fired <b>${last.time.slice(0, 5)}</b>`,
    `${esc(ewShort(last))} ${dirTxt(last).slice(0, 1)}`, `<p>${dirChip(last)} <b>${esc(last.title)}</b></p>${alertHTML(last)}`));
  box.innerHTML = rows.join('');
  box.querySelectorAll('details').forEach(d => d.addEventListener('toggle', () => {
    if (d.open) { S.ewOpen = d.dataset.id; box.querySelectorAll('details[open]').forEach(o => { if (o !== d) o.open = false; }); }
    else if (S.ewOpen === d.dataset.id) S.ewOpen = null;
  }));
  const nw = gs.filter(g => EW_RANK[g.level] <= 1).length;
  $('#earlyAsof').textContent = (nw ? `${nw} active · ` : '') + (e.live ? `live ${e.live}` : e.asof ? `OI ${e.asof}` : '—');
}
// which way an alert points for Nifty: 1 up, -1 down, 0 no direction. The engine sends a.dir; logs saved before
// 14-Dec-2026 don't have it, so read it from the title there.
function alertDir(a) {
  if (a.dir != null) return a.dir;
  const t = a.title, k = a.kind, up = c => c ? 1 : -1;
  if (['wexit', 'wallweak'].includes(k)) return up(/CALL/.test(t));
  if (k === 'wall') return up(/PUT/.test(t));
  if (k === 'wallcross') return up(/ CE wall/.test(t));
  if (k === 'pcr') return up(/above/.test(t));
  if (['confluence', 'bnlead', 'global'].includes(k)) return up(/\bUP\b/.test(t));
  if (k === 'sudden') return up(/RISE/.test(t));
  if (k === 'futburst') return up(/futures \+/.test(t));
  if (k === 'buildup') return up(/→ (Long build-up|Short covering)/.test(t));
  if (k === 'break') return up(/break of (hard )?resistance/i.test(t));
  if (k === 'failed') return up(/SUPPORT/.test(t));
  if (k === 'newzone') return up(/DEMAND/.test(t));
  if (k === 'zonebroken') return up(/^Supply/.test(t));
  if (k === 'testing') return up(/Testing (hard )?support|now support/.test(t));
  if (k === 'flipretest') return up(/acting as support/.test(t));
  if (k === 'flipfail') return up(/\(support\)/.test(a.view));
  return 0;
}
const dirTxt = a => ({ 1: '▲ RISE', '-1': '▼ FALL' }[alertDir(a)] || '↕ SWING');
const dirChip = a => `<span class="dirchip ${{ 1: 'up', '-1': 'down' }[alertDir(a)] || 'flat'}" title="The way this signal points for Nifty. It is a lean, not a guarantee.">${dirTxt(a)}</span>`;
function alertHTML(a) {
  return `<p>${esc(a.detail)}</p><p><b class="lbl">View:</b> ${esc(a.view)}</p><p><b class="lbl">Watch out:</b> ${esc(a.watch)}</p>`;
}
function toast(a) {
  const el = document.createElement('div');
  el.className = 'toast ' + a.level;
  el.innerHTML = `<button class="x" title="Dismiss">✕</button><div class="tm">${a.level === 'critical' ? '🔴 CRITICAL' : '🟠 WARNING'} · ${a.time}</div><div class="tt">${dirChip(a)} ${esc(a.title)}</div>${alertHTML(a)}`;
  el.querySelector('.x').onclick = ev => { ev.stopPropagation(); el.remove(); };
  el.onclick = () => el.classList.toggle('open');   // compact by default: title only, click for detail
  $('#toasts').appendChild(el);
  while ($('#toasts').children.length > 3) $('#toasts').firstElementChild.remove();
  if (a.level !== 'critical') setTimeout(() => el.remove(), 20000);   // warnings fade, critical stays until ✕
}
function desktop(a) {
  if (!('Notification' in window) || Notification.permission !== 'granted') return;
  if (Date.now() / 1000 - a.ts > 600) return;   // don't fire old alerts after a reload
  try {
    const n = new Notification(`${a.level === 'critical' ? '🔴' : '🟠'} ${dirTxt(a)} · Nifty: ${a.title}`, { body: `${a.detail}\nWatch: ${a.watch}`, tag: 'nifty-' + a.id, requireInteraction: a.level === 'critical' });
    n.onclick = () => { window.focus(); n.close(); };
  } catch (e) { console.warn('notification failed', e); }
}
let flashTimer;
function flash(a) {
  const f = $('#flashbar');
  f.innerHTML = `🔴 ${a.time} · ${dirTxt(a)} · ${esc(a.title)} <span style="font-weight:400">— click for details</span>`;
  f.style.display = 'block'; f.style.animation = 'none'; void f.offsetWidth; f.style.animation = '';
  clearTimeout(flashTimer); flashTimer = setTimeout(() => f.style.display = 'none', 10 * 60000);
}
function renderAlertLog() {
  const al = [...(S.alerts || [])].reverse();
  $('#alertCount').textContent = `${al.length} · ${al.filter(a => a.level === 'critical').length} critical`;
  if (al.length) $('#alertLog').innerHTML = al.map(a => `<details class="${a.level}"><summary><span class="dot"></span><b>${a.time.slice(0, 5)}</b> ${dirChip(a)} ${esc(a.title)}</summary>${alertHTML(a)}</details>`).join('');
  renderNotifState();
}
function renderNotifState() {
  const b = $('#btnNotif'), st = $('#notifState');
  const note = t => { st.textContent = t; st.style.display = t ? '' : 'none'; };   // only shown when something is wrong
  if (!('Notification' in window)) { b.style.display = 'none'; note('This browser does not support desktop notifications.'); return; }
  const p = Notification.permission;
  b.textContent = p === 'granted' ? '🔔 ON' : p === 'denied' ? '🔕 Blocked' : '🔔 Enable';
  b.classList.toggle('on', p === 'granted');
  b.title = p === 'granted' ? 'Windows pop-ups are on. Keep this tab open (it can be in the background).' :
    p === 'denied' ? 'Blocked in browser settings' : 'Click to get Windows pop-ups while you are on your broker screen';
  note(p === 'denied' ? 'Desktop alerts are blocked in browser settings (site permissions → Notifications → Allow).' : '');
}
function renderMemory() {
  const mem = S.alertMem || { levels: [], zones: [] }, rows = [];
  mem.levels.forEach(l => rows.push(l.status === 'flipped'
    ? `<li><span class="chip warn">FLIP</span> <b>${fmt(l.lo)}–${fmt(l.hi)}</b> was ${l.orig_role}, now <b>${l.role}</b> (since ${l.flipped_at || ''})</li>`
    : `<li><span class="chip warn">possible break</span> <b>${fmt(l.lo)}–${fmt(l.hi)}</b> ${l.role}, waiting for a 15-min close</li>`));
  mem.zones.forEach(z => rows.push(`<li><span class="chip neu"><s>broken</s></span> <b>${z.type} ${fmt(z.lo)}–${fmt(z.hi)}</b> at ${z.broken_at || ''} → may now act as ${z.type === 'demand' ? 'supply' : 'demand'}</li>`));
  $('#memBox').innerHTML = rows.length ? `<ul class="tight">${rows.join('')}</ul>` : '<div class="small muted">No flips or broken zones yet today.</div>';
}

/* ------------------------------------------------------------------ pre-market marking sheet */
function renderSheet() {
  const mk = S.market, o = S.oi;
  const after = mk.weekday < 5 && mk.minutes >= 555;   // trading day after 9:15 -> build for NEXT session
  const day = after ? mk.today : mk.prev_day, pv = after ? mk.pivots_next : mk.pivots;
  const wk = (after ? mk.weekday === 4 : mk.weekday >= 5) ? mk.this_week : mk.prev_week;
  if (!day || !pv) return;
  $('#sheetMode').textContent = after ? '— for the NEXT session (from today; final after 3:30 PM)' : '— for TODAY\'s session';
  const ref = after ? (S.live?.nifty?.ltp || mk.nifty.ltp) : day.c, near = x => Math.abs(x - ref) <= ref * 0.03;
  const zs = (mk.zones || []).filter(z => near((z.lo + z.hi) / 2)).sort((a, b) => b.hi - a.hi);
  const rect = zs.map(z => `${z.type === 'supply' ? 'SUPPLY' : 'DEMAND'}  ${fmt(z.lo)} – ${fmt(z.hi)}   (${(TF_NAME[z.tf] || z.tf).toLowerCase()}${z.tests === 0 ? ', fresh' : ''})`);
  const turn = (mk.swings || []).map(z => `${{ H: 'HIGHS', L: 'LOWS ', B: 'BOTH ' }[z.kind]}  ${fmt(z.lo)} – ${fmt(z.hi)}   (${z.tfs.join('+')}, ${z.days} days)`);
  if (turn.length) rect.push('', 'Turning zones (1H / 4H / daily)', ...turn);
  const lines = [
    [pv.R2, 'R2 pivot'], [pv.R1, 'R1 pivot'], [pv.TC, 'CPR top'], [pv.P, 'Pivot'], [pv.BC, 'CPR bottom'], [pv.S1, 'S1 pivot'], [pv.S2, 'S2 pivot'],
    [day.h, after ? 'Prev day HIGH (today)' : 'Prev day HIGH'], [day.l, after ? 'Prev day LOW (today)' : 'Prev day LOW'], [day.c, 'Prev close'],
  ];
  if (wk) lines.push([wk.h, 'Prev week HIGH'], [wk.l, 'Prev week LOW']);
  const r5 = Math.round(ref / 500) * 500; [r5 - 500, r5, r5 + 500].forEach(k => lines.push([k, 'Round number']));
  const ln = lines.filter(([v]) => v && near(v)).sort((a, b) => b[0] - a[0]).map(([v, t]) => `${fmt(v).padStart(7)}  ${t}`);
  const watch = o ? [...o.ce_walls.map(w => `CE wall ${fmt(w.k)}  (${L(w.oi)})  resistance`), ...o.pe_walls.map(w => `PE wall ${fmt(w.k)}  (${L(w.oi)})  support`), `Max pain ${fmt(o.max_pain)}  (Expiry : ${shortDate(o.expiry)})`] : ['OI not loaded'];
  const blk = (id, title, sub, arr) => `<div class="box sheet"><button class="btn2" data-copy="${id}">Copy</button><h3>${title}</h3><div class="small muted">${sub}</div><pre id="${id}">${esc(arr.join('\n') || '—')}</pre></div>`;
  $('#markSheet').innerHTML = blk('shRect', '1 · Draw as RECTANGLES', 'Demand (green) / supply (red) zones', rect) +
    blk('shLine', '2 · Draw as LINES', 'Fixed for the whole session', ln) +
    blk('shWatch', '3 · Watch live — do NOT draw', 'OI walls shift during the day; alerts tell you when they break', watch);
  document.querySelectorAll('[data-copy]').forEach(b => b.onclick = async () => {
    const txt = $('#' + b.dataset.copy).innerText;
    try { await navigator.clipboard.writeText(txt); b.textContent = 'Copied ✓'; } catch (e) { b.textContent = 'Copy failed'; }
    setTimeout(() => b.textContent = 'Copy', 1500);
  });
}

/* ------------------------------------------------------------------ wiring */
$('#btnNotif').addEventListener('click', async () => { if ('Notification' in window) { await Notification.requestPermission(); renderNotifState(); } });
$('#flashbar').addEventListener('click', () => { $('#flashbar').style.display = 'none'; focusSide('#alertCard'); });
// left rail: right-column links flash their card; main-section links highlight while that section is on screen
document.querySelectorAll('#rail a.side-link').forEach(a => a.addEventListener('click', ev => { ev.preventDefault(); focusSide(a.getAttribute('href')); }));
(() => {
  const links = [...document.querySelectorAll('#rail a:not(.brand):not(.side-link)')];
  const io = new IntersectionObserver(es => es.forEach(e => {
    if (e.isIntersecting) links.forEach(a => a.classList.toggle('on', a.getAttribute('href') === '#' + e.target.id));
  }), { rootMargin: '-90px 0px -65% 0px' });
  links.forEach(a => { const t = document.querySelector(a.getAttribute('href')); if (t) io.observe(t); });
})();
function seg(id, key, after) {
  document.querySelectorAll(`#${id} button`).forEach(b => b.addEventListener('click', () => {
    document.querySelectorAll(`#${id} button`).forEach(x => x.classList.toggle('on', x === b));
    S[key] = b.dataset.v; after();
  }));
}
seg('segBase', 'base', () => { safe(renderOIChart, '#oiChart'); safe(renderWriters, '#writersBox'); safe(renderOITable, '#oiTable'); });
seg('segMode', 'mode', () => safe(renderOIChart, '#oiChart'));
seg('segTf', 'tf', () => safe(renderPx, '#pxChart'));
seg('segTrend', 'trend', () => safe(renderTrend, '#pcrChart'));
['lyZones', 'lyDS', 'lySwing', 'lyCPR'].forEach(id => $('#' + id).addEventListener('change', () => safe(renderPx, '#pxChart')));
$('#btnRefresh').addEventListener('click', () => refreshAll(true));
let rz; window.addEventListener('resize', () => { clearTimeout(rz); rz = setTimeout(() => { renderAll(); if (S.flow) safe(renderFlow, '#flowMsg'); }, 250); });
setInterval(() => { if (mktOpen()) loadFlow(); }, 10000);
setInterval(() => { tickClock(); safe(renderHealth); }, 1000);
setInterval(async () => { await loadLive(); safe(renderTicker, '#ticker'); await loadAlerts(); safe(renderMemory, '#memBox'); await loadEarly(); }, 30000);
setInterval(async () => { await loadOI(true); renderAll(); }, OI_MS);
setInterval(async () => { await loadMarket(true); await loadNews(false); renderAll(); }, MKT_MS);
refreshAll(true);   // browser reload = fresh data for everything
