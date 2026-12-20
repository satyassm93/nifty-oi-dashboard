r"""
Alert engine for the Nifty dashboard.

Two kinds of checks, both run by server.py's background loop during market hours:
  tick_price()  every 30 s  - live price: testing a strong zone, sudden moves, VIX spike
  tick_5min()   every 5 min - candle closes (possible / confirmed breaks, flips, failed breaks),
                              OI walls (built, crossed + covering), PCR crossings, futures build-up switch,
                              new / broken demand-supply zones

State (alerts + zone memory + cooldowns) is saved per day in data/alerts_YYYY-MM-DD.json,
so a server restart or page reload never repeats or loses alerts.
Levels: "critical" and "warning" only.
"""
from __future__ import annotations

import json
import threading
import time
from collections import deque
from datetime import datetime, timedelta
from pathlib import Path

DEFAULTS = {
    "track_min_stars": 3, "hard_level_stars": 4, "break_buffer_pts": 10, "test_distance_pts": 10,
    "cooldown_min": 15, "sudden_move_pts": 40, "sudden_move_window_min": 5, "wall_lookback_min": 30,
    "wall_built_pct": 30, "wall_built_min_lakh": 10, "wall_cover_pct": 10, "pcr_levels": [0.8, 1.0],
    "vix_spike_pct": [5, 10],
    # early warnings (calibrated on 7-Dec-2026: writers left 25,800 CE at 14:05-14:45, futures burst at 14:45)
    "writers_exit_side_pct": 4, "writers_exit_wall_pct": 10, "writers_exit_wall_min_lakh": 15, "writers_exit_flat_pts": 30,
    "fut_burst_mult": 6, "fut_burst_min_move_pts": 20,
    # strong-wall health (nearest big wall in the way, OI read every 30 s)
    "wall_weak_pct": 6, "wall_weak_min_lakh": 10, "wall_giveway_pct": 10, "wall_near_pts": 40, "wall_toward_pts": 15,
    "bank_lead_pct": 0.35, "vix_fast_pct": 4,
    "global_move_pct": {"ES=F": 0.25, "NQ=F": 0.35, "^STOXX50E": 0.25, "INR=X": 0.2},
    "confluence_window_min": 10,
}

# early-warning kinds -> family (a "break setup" needs agreement from 2+ different families)
# ("futures leading" is shown as a gauge only: the premium moves with almost every tick, too noisy to vote)
EARLY_FAMILY = {"wexit": "OI writers", "wallweak": "OI writers", "futburst": "futures", "bnlead": "market", "global": "market"}
GLOBAL_NAMES = {"ES=F": "S&P 500 fut", "NQ=F": "Nasdaq fut", "^STOXX50E": "Euro Stoxx 50", "INR=X": "USD/INR"}


def f0(x):
    return f"{x:,.0f}"


def lakh(x):
    return f"{x / 1e5:,.1f}L"


class AlertEngine:
    def __init__(self, data_dir: Path, settings_path: Path, ist, now_fn):
        self.data_dir, self.settings_path, self.ist, self.now = data_dir, settings_path, ist, now_fn
        self.lock = threading.RLock()
        self.day = None
        self.st: dict = {}
        self.px = deque(maxlen=120)   # (ts, nifty, {sym: price}) ~ last hour at 30 s
        self.fx = deque(maxlen=120)   # (ts, fut_ltp, fut_cum_volume, nifty) ~ last hour at 30 s
        self.oq = deque(maxlen=120)   # (ts, nifty, {strike: (ce_oi, pe_oi)}) near-the-money OI every 30 s
        self.bx = deque(maxlen=120)   # (ts, banknifty, nifty)
        self.vx = deque(maxlen=120)   # (ts, india vix)
        self.sig = deque(maxlen=200)  # (ts, kind, direction, short text) early-warning signals for confluence
        self.glob: dict = {}          # sym -> {"pts": [(ts, price)], "fetched": ts}
        self.snaps: list = []         # today's OI snapshots (same expiry), refreshed every 5 min
        self.gstate: dict = {}        # last computed gauge states (for edge-triggered signals)
        self.seeded_day = None        # day the 1-minute history was backfilled from Upstox candles

    # ------------------------------------------------------------------ persistence
    def cfg(self) -> dict:
        try:
            user = json.loads(self.settings_path.read_text(encoding="utf-8"))
            return {**DEFAULTS, **{k: v for k, v in user.items() if not k.startswith("_")}}
        except Exception:
            return dict(DEFAULTS)

    def _file(self):
        return self.data_dir / f"alerts_{self.day}.json"

    def _ensure_day(self):
        d = self.now().date().isoformat()
        if d == self.day:
            return
        self.day = d
        self.px.clear()
        self.fx.clear()
        self.oq.clear(); self.bx.clear(); self.vx.clear(); self.sig.clear(); self.gstate.clear()
        try:
            self.st = json.loads(self._file().read_text(encoding="utf-8"))
        except Exception:
            self.st = {"alerts": [], "levels": {}, "zones": {}, "zones_seeded": False, "last": {}, "cool": {}}
        # test alerts are never part of the day's log (older files may still contain one)
        self.st["alerts"] = [a for a in self.st.get("alerts", []) if a.get("kind") != "test"]

    def _save(self):
        self._file().write_text(json.dumps(self.st, indent=0), encoding="utf-8")

    # ------------------------------------------------------------------ alert creation
    def add(self, level, kind, key, title, detail, view, watch, cooldown_min=None, d=0):
        """d = the way the signal points for Nifty: 1 up, -1 down, 0 no direction (VIX, upcoming events)."""
        with self.lock:
            self._ensure_day()
            cd = (cooldown_min if cooldown_min is not None else self.cfg()["cooldown_min"]) * 60
            last = self.st["cool"].get(key)
            if last and time.time() - last < cd:
                return None
            self.st["cool"][key] = time.time()
            a = {"id": max((x["id"] for x in self.st["alerts"]), default=0) + 1, "ts": time.time(), "time": self.now().strftime("%H:%M:%S"),
                 "level": level, "kind": kind, "title": title, "detail": detail, "view": view, "watch": watch, "dir": d}
            self.st["alerts"].append(a)
            self._save()
            try:   # Windows consoles (cp1252) cannot print ★ / – ; never let logging break alerting
                print(f"[ALERT {a['time']}] {level.upper()}: {title}".encode("ascii", "replace").decode())
            except Exception:
                pass
            return a

    def get(self, since_id: int = 0) -> dict:
        with self.lock:
            self._ensure_day()
            lv = [dict(l) for l in self.st["levels"].values() if l["status"] in ("possible_break", "flipped")]
            zb = [dict(z) for z in self.st["zones"].values() if z.get("status") == "broken"]
            return {"day": self.day, "alerts": [a for a in self.st["alerts"] if a["id"] > since_id],
                    "count": len(self.st["alerts"]), "memory": {"levels": lv, "zones": zb}}

    # ------------------------------------------------------------------ helpers
    def _attribution(self, window_s, direction):
        """Which heavyweights moved Nifty most over the window (approx points)."""
        if len(self.px) < 2:
            return ""
        t_now, n_now, s_now = self.px[-1]
        old = [p for p in self.px if p[0] <= t_now - window_s + 20]
        if not old:
            return ""
        _, n_then, s_then = old[-1]
        w = self.st.get("last", {}).get("weights", {})
        contrib = []
        for sym, p in s_now.items():
            p0 = s_then.get(sym)
            if p0 and sym in w:
                contrib.append((w[sym] / 100 * (p / p0 - 1) * n_then, sym, (p / p0 - 1) * 100))
        contrib.sort(key=lambda x: x[0] * direction, reverse=True)
        top = [c for c in contrib[:3] if c[0] * direction > 0.5]
        return ", ".join(f"{s} {pc:+.2f}% (~{pts:+.0f} pts)" for pts, s, pc in top)

    def _label(self, l):
        return f"{'R' if l['orig_role'] == 'resistance' else 'S'}-zone {f0(l['lo'])}–{f0(l['hi'])} ({'★' * l['stars']})"

    # ------------------------------------------------------------------ 30-second checks
    def tick_price(self, nifty, vix_pct, heavy_prices: dict, weights: dict, fut: dict | None = None, extra: dict | None = None):
        if not nifty:
            return
        c = self.cfg()
        with self.lock:
            self._ensure_day()
            now = time.time()
            self.px.append((now, nifty, heavy_prices))
            self.st["last"]["weights"] = weights
            if fut and fut.get("ltp") and fut.get("vol") is not None:
                self.fx.append((now, fut["ltp"], fut["vol"], nifty))
                self._fut_burst_live(now, c)
            if extra:
                self._live_early(now, nifty, extra, c)
            # 1) testing a strong level
            for l in self.st["levels"].values():
                if l["stars"] < c["track_min_stars"]:
                    continue
                role, lo, hi, td = l["role"], l["lo"], l["hi"], c["test_distance_pts"]
                testing = (role == "resistance" and lo - td <= nifty <= hi) or (role == "support" and lo <= nifty <= hi + td)
                if testing and l["status"] in ("active", "flipped"):
                    flip = l["status"] == "flipped"
                    hard = l["stars"] >= c["hard_level_stars"]
                    what = ("support" if role == "support" else "resistance")
                    title = (f"Retesting FLIPPED level {f0(lo)}–{f0(hi)} (old {l['orig_role']}, now {what})" if flip
                             else f"Testing {'hard ' if hard else ''}{what} {self._label(l)}")
                    self.add("warning", "testing", f"test:{l['id']}", title,
                             f"Nifty {nifty:,.1f} is at the zone. Sources: {', '.join(l['tags'][:3])}.",
                             ("A flipped level often gets retested once. Holding it confirms the flip." if flip else
                              f"First touch of a strong {what} usually sees a reaction. Writers / big orders sit here."),
                             (f"A 5-min close {'below ' + f0(lo) if role == 'support' else 'above ' + f0(hi)} = possible break. "
                              f"Rejection wick = {what} holding."), d=1 if role == "support" else -1)
            # 2) sudden move
            win = c["sudden_move_window_min"] * 60
            old = [p for p in self.px if now - win - 40 <= p[0] <= now - win + 40]
            if old:
                move = nifty - old[0][1]
                if abs(move) >= c["sudden_move_pts"]:
                    d = 1 if move > 0 else -1
                    who = self._attribution(win, d) or "broad move (no single heavyweight)"
                    self.add("critical", "sudden", f"sudden:{d}",
                             f"Sudden {'RISE' if d > 0 else 'FALL'} {move:+.0f} pts in {c['sudden_move_window_min']} min",
                             f"Nifty {old[0][1]:,.1f} → {nifty:,.1f}. Biggest movers: {who}.",
                             "Fast moves usually come from news or stop-loss / short-covering cascades. Check the right panel for headlines.",
                             "Wait for a 5-min close: the first spike often retraces 30-50%. See OI writers on the next 5-min refresh.",
                             cooldown_min=10, d=d)
            # 3) VIX spike
            if vix_pct is not None:
                lvl = max([x for x in c["vix_spike_pct"] if vix_pct >= x], default=0)
                if lvl > self.st["last"].get("vix_lvl", 0):
                    self.add("warning", "vix", f"vix:{lvl}", f"India VIX spike +{vix_pct:.1f}% today",
                             f"Volatility (fear gauge) crossed +{lvl}% for the day.",
                             "Rising VIX = option premiums expanding and bigger swings, often on the downside.",
                             "Option sellers: wider stops. Breakouts in the direction of fear can extend.", cooldown_min=60)
                self.st["last"]["vix_lvl"] = max(lvl, self.st["last"].get("vix_lvl", 0)) if lvl else self.st["last"].get("vix_lvl", 0)
            self._save()

    # ------------------------------------------------------------------ 5-minute checks
    def _sync_levels(self, ladder, spot, c):
        lv = self.st["levels"]
        for z in ladder:
            if z["stars"] < c["track_min_stars"] or z["side"] == "battle":
                continue
            match = next((l for l in lv.values() if z["lo"] <= l["hi"] and z["hi"] >= l["lo"]), None)
            if match:
                if match["status"] == "active":
                    match.update(lo=z["lo"], hi=z["hi"], stars=max(match["stars"], z["stars"]), tags=z["tags"])
                continue
            lid = f"L{int(z['mid'])}"
            lv[lid] = {"id": lid, "lo": z["lo"], "hi": z["hi"], "stars": z["stars"], "tags": z["tags"],
                       "role": z["side"], "orig_role": z["side"], "status": "active", "since": self.now().strftime("%H:%M")}

    def tick_5min(self, oi: dict | None, market: dict | None, snaps: list, buildup_name: str | None, fut_c5: list | None = None):
        c = self.cfg()
        with self.lock:
            self._ensure_day()
            now_dt = self.now()
            self.snaps = snaps or self.snaps
            if fut_c5:
                self._fut_candle_check(fut_c5, market, now_dt, c)
            if market and market.get("nifty", {}).get("ltp"):
                spot = market["nifty"]["ltp"]
                self._sync_levels(market.get("ladder", []), spot, c)
                self._candle_checks(market, now_dt, c)
                self._zone_checks(market, spot, now_dt)
                last_b = self.st["last"].get("buildup")
                if buildup_name and last_b and buildup_name != last_b and buildup_name != "No major change":
                    bull = buildup_name in ("Long build-up", "Short covering")
                    self.add("warning", "buildup", f"buildup:{buildup_name}", f"Futures switched: {last_b} → {buildup_name}",
                             "Big players' futures positioning changed since the last check.",
                             ("Fresh bullish positioning in futures." if bull else "Fresh bearish positioning in futures."),
                             "Confirm with price vs VWAP and the OI writers before acting on it.", d=1 if bull else -1)
                if buildup_name:
                    self.st["last"]["buildup"] = buildup_name
            if oi and snaps:
                self._oi_checks(oi, snaps, market, c)
            self._save()

    # ------------------------------------------------------------------ early warning: futures volume burst
    def _fut_burst_add(self, c, vol, med, f0_, f1_, basis0, basis1, mins_txt):
        move = f1_ - f0_
        d = 1 if move > 0 else -1
        bt = ""
        if basis0 is not None and basis1 is not None:
            db = basis1 - basis0
            bt = (f" Futures premium over spot {basis0:.0f} → {basis1:.0f} "
                  f"({'widening' if db > 3 else 'narrowing' if db < -3 else 'steady'}).")
        lead = (basis0 is not None and basis1 is not None and (basis1 - basis0) * d > 3)
        self._signal("futburst", d, f"futures volume burst {vol / med:.0f}x, {move:+.0f} pts")
        self.add("warning", "futburst", f"futburst:{d}",
                 f"EARLY WARNING: futures volume burst {vol / med:.0f}x normal, futures {move:+.0f} pts {mins_txt}",
                 f"Nifty futures traded {vol:,.0f} {mins_txt} vs a normal ~{med:,.0f} per 5 min. Futures {f0_:,.1f} → {f1_:,.1f}.{bt}",
                 ("Big players are acting through futures. " +
                  ("Futures are LEADING spot (premium moving with price) - arbitrage usually drags the heavyweights along. " if lead else "") +
                  f"Walls in the {'up' if d > 0 else 'down'} direction will be tested hard; trapped writers may cover."),
                 (f"On the next OI refresh, check the nearest {'CALL' if d > 0 else 'PUT'} wall: falling OI = it is about to give way. "
                  "If price stalls and volume fades, the burst was absorbed."), cooldown_min=15, d=d)

    def _fut_burst_live(self, now, c):
        med = self.st["last"].get("fut_med")
        if not med:
            return
        win = [x for x in self.fx if x[0] >= now - 300 - 20]
        if len(win) < 2 or win[-1][0] - win[0][0] < 240:
            return
        (t0, f0_, v0, n0), (t1, f1_, v1, n1) = win[0], win[-1]
        vol = v1 - v0
        if vol < c["fut_burst_mult"] * med or abs(f1_ - f0_) < c["fut_burst_min_move_pts"]:
            return
        old = [x for x in self.fx if x[0] <= now - 1800 + 40]
        basis0 = (old[-1][1] - old[-1][3]) if old else (f0_ - n0)
        self._fut_burst_add(c, vol, med, f0_, f1_, basis0, f1_ - n1, "in the last 5 min")

    def _fut_candle_check(self, fc, market, now_dt, c):
        """Sets the normal-volume baseline for the live check; also catches a burst in the last
        completed 5-min candle (covers server restarts / missed 30 s ticks)."""
        today = now_dt.date().isoformat()
        # futures premium history from candle closes (lets the card show "futures vs spot" right after a restart)
        sc = {x["t"]: x["c"] for x in (market or {}).get("c5") or []}
        self.st["last"]["basis_hist"] = [[datetime.fromisoformat(x["t"]).timestamp() + 300, x["c"] - sc[x["t"]]]
                                         for x in fc if x["t"][:10] == today and x["t"] in sc][-12:]
        done = [x for x in fc if x["t"][:10] == today and x["t"][11:16] >= "09:30"
                and datetime.fromisoformat(x["t"]) + timedelta(minutes=5) <= now_dt]
        if len(done) < 4:
            self.st["last"]["fut_med"] = None
            return
        prior = sorted(x["v"] for x in done[-13:-1])
        med = prior[len(prior) // 2]
        self.st["last"]["fut_med"] = med
        k = done[-1]
        if k["t"] == self.st["last"].get("fut_c_t"):
            return
        self.st["last"]["fut_c_t"] = k["t"]
        if med and k["v"] >= c["fut_burst_mult"] * med and abs(k["c"] - k["o"]) >= c["fut_burst_min_move_pts"]:
            c5 = {x["t"]: x["c"] for x in (market or {}).get("c5") or []}
            i = len(done) - 1
            sp1, sp0 = c5.get(k["t"]), c5.get(done[max(0, i - 6)]["t"])
            b1 = k["c"] - sp1 if sp1 else None
            b0 = done[max(0, i - 6)]["c"] - sp0 if sp0 else None
            self._fut_burst_add(c, k["v"], med, k["o"], k["c"], b0, b1, f"in the {k['t'][11:16]} candle")

    def _candle_checks(self, m, now_dt, c):
        today = now_dt.date().isoformat()

        def done(cs, mins):
            out = []
            for x in cs or []:
                t = datetime.fromisoformat(x["t"])
                if x["t"][:10] == today and t + timedelta(minutes=mins) <= now_dt:
                    out.append(x)
            return out

        c5, c15 = done(m.get("c5"), 5), done(m.get("c15"), 15)
        if not c5:
            return
        k5 = c5[-1]
        k15 = c15[-1] if c15 else None
        buf, hard = c["break_buffer_pts"], c["hard_level_stars"]
        seen = self.st["last"]
        new5 = k5["t"] != seen.get("c5_t")
        new15 = bool(k15) and k15["t"] != seen.get("c15_t")
        seen["c5_t"] = k5["t"]
        if k15:
            seen["c15_t"] = k15["t"]
        for l in self.st["levels"].values():
            lo, hi, role, lvl = l["lo"], l["hi"], l["role"], ("critical" if l["stars"] >= hard else "warning")
            up = role == "resistance"
            beyond5 = new5 and (k5["c"] > hi + buf if up else k5["c"] < lo - buf)
            beyond15 = new15 and (k15["c"] > hi + buf if up else k15["c"] < lo - buf)
            back5 = new5 and (k5["c"] < lo if up else k5["c"] > hi)
            name = f"{'RESISTANCE' if up else 'SUPPORT'} {f0(lo)}–{f0(hi)} ({'★' * l['stars']})"
            if l["status"] == "active" and beyond15:
                self._flip(l, lvl, name, k15, up)
            elif l["status"] == "active" and beyond5:
                l["status"] = "possible_break"
                self.add(lvl, "break", f"pbreak:{l['id']}", f"Possible break of {'hard ' if l['stars'] >= hard else ''}{name}",
                         f"5-min candle closed at {k5['c']:,.1f}, {'above' if up else 'below'} the zone (+{buf} pts buffer). Sources: {', '.join(l['tags'][:3])}.",
                         f"{'Buyers' if up else 'Sellers'} pushed through. Not confirmed yet - needs a 15-min close.",
                         f"Confirmed if the 15-min candle also closes {'above ' + f0(hi + buf) if up else 'below ' + f0(lo - buf)}. "
                         f"A close back {'below ' + f0(lo) if up else 'above ' + f0(hi)} = failed break (trap).", d=1 if up else -1)
            elif l["status"] == "possible_break":
                if beyond15:
                    self._flip(l, lvl, name, k15, up)
                elif back5:
                    l["status"] = "active"
                    self.add("warning", "failed", f"failed:{l['id']}", f"Failed break - price back inside {name}",
                             f"5-min close {k5['c']:,.1f} is back {'below' if up else 'above'} the zone.",
                             f"Classic trap: {'breakout buyers' if up else 'breakdown sellers'} now stuck; the level is still {'resistance' if up else 'support'}.",
                             f"Trapped traders exiting can push price back toward the other side of the range.", d=-1 if up else 1)
            elif l["status"] == "flipped":
                # role already swapped: up == True means it is now resistance (was support)
                fail15 = new15 and (k15["c"] > hi + buf if up else k15["c"] < lo - buf)
                if fail15:
                    l["status"], l["role"] = "active", ("support" if up else "resistance")
                    self.add("warning", "flipfail", f"flipfail:{l['id']}", f"Flip failed at {f0(lo)}–{f0(hi)}",
                             f"15-min close {k15['c']:,.1f} went back through the flipped zone.",
                             f"The zone is back to its original role ({l['role']}).", "Range trading between the nearest zones is likely.", d=1 if up else -1)
                elif new5 and (k5["h"] >= lo - buf and k5["c"] < lo if up else k5["l"] <= hi + buf and k5["c"] > hi):
                    self.add("warning", "flipretest", f"flipretest:{l['id']}",
                             f"Flip holding: old {l['orig_role']} {f0(lo)}–{f0(hi)} is now acting as {l['role']}",
                             f"Price retested the zone and the 5-min candle closed at {k5['c']:,.1f} on the {'lower' if up else 'upper'} side.",
                             "A successful retest makes the flip stronger.",
                             f"Watch for a move toward the next {'support' if up else 'resistance'}; a 15-min close back through cancels it.", d=-1 if up else 1)

    def _flip(self, l, lvl, name, k15, up):
        l["status"], l["role"], l["flipped_at"] = "flipped", ("support" if up else "resistance"), self.now().strftime("%H:%M")
        self.add(lvl, "break", f"cbreak:{l['id']}", f"CONFIRMED BREAK of {name} - now {'SUPPORT' if up else 'RESISTANCE'} (flip)",
                 f"15-min candle closed at {k15['c']:,.1f}. Sources: {', '.join(l['tags'][:3])}.",
                 f"Old {'resistance turns into support' if up else 'support turns into resistance'}. "
                 f"{'Buyers' if up else 'Sellers'} have control until price comes back through the zone.",
                 f"Watch for a retest of {f0(l['lo'])}–{f0(l['hi'])} from {'above' if up else 'below'}. "
                 f"A 15-min close back {'below ' + f0(l['lo']) if up else 'above ' + f0(l['hi'])} = flip failed.", cooldown_min=60, d=1 if up else -1)

    def _zone_checks(self, m, spot, now_dt):
        zs = self.st["zones"]
        today = now_dt.date().isoformat()
        cur = {}
        for z in m.get("zones", []):
            if z["tf"] != "15m":
                continue
            zid = f"{z['type']}:{round(z['lo'])}:{round(z['hi'])}"
            cur[zid] = z
        if not self.st.get("zones_seeded"):
            for zid, z in cur.items():
                zs[zid] = {**z, "id": zid, "status": "known"}
            self.st["zones_seeded"] = True
            return
        for zid, z in cur.items():
            if zid in zs:
                continue
            overlap = any(o["type"] == z["type"] and z["lo"] <= o["hi"] and z["hi"] >= o["lo"] for o in zs.values())
            zs[zid] = {**z, "id": zid, "status": "known"}
            if overlap or z["t"][:10] != today:
                continue
            dem = z["type"] == "demand"
            self.add("warning", "newzone", f"newzone:{zid}", f"New {'DEMAND' if dem else 'SUPPLY'} zone formed: {f0(z['lo'])}–{f0(z['hi'])} (15-min)",
                     f"A base at {z['t'][11:16]} was followed by a strong {'up' if dem else 'down'} candle ({z['impulse']:.0f} pts).",
                     f"Big {'buyers' if dem else 'sellers'} likely left orders here. Draw it on your chart.",
                     f"First return to {f0(z['lo'])}–{f0(z['hi'])} is the one to watch for a reaction.", cooldown_min=120, d=1 if dem else -1)
        for zid, z in zs.items():
            if z.get("status") != "known" or zid in cur:
                continue
            # zone merely re-drawn (merged/shifted) -> not a break
            if any(o["type"] == z["type"] and o["lo"] <= z["hi"] and o["hi"] >= z["lo"] for o in cur.values()):
                z["status"] = "replaced"
                continue
            dem = z["type"] == "demand"
            if (dem and spot < z["lo"] - 5) or (not dem and spot > z["hi"] + 5):
                z["status"], z["broken_at"] = "broken", self.now().strftime("%H:%M")
                self.add("warning", "zonebroken", f"zonebroken:{zid}",
                         f"{'Demand' if dem else 'Supply'} zone {f0(z['lo'])}–{f0(z['hi'])} BROKEN - may now act as {'supply' if dem else 'demand'}",
                         f"Price closed {'below' if dem else 'above'} the zone; Nifty {spot:,.1f}.",
                         f"The {'buyers' if dem else 'sellers'} who defended it are gone; old {'demand often turns into supply' if dem else 'supply often turns into demand'}.",
                         f"On a pullback to {f0(z['lo'])}–{f0(z['hi'])}, watch for {'selling' if dem else 'buying'} (rejection).", cooldown_min=120, d=-1 if dem else 1)

    def _oi_checks(self, oi, snaps, market, c):
        cur = snaps[-1]
        look = c["wall_lookback_min"] * 60
        older = [s for s in snaps if s["ts"] <= cur["ts"] - look + 60]
        base = older[-1] if older else snaps[0]
        prev = snaps[-2] if len(snaps) >= 2 else None
        spot, step = oi["spot"], oi.get("step", 50)
        atm = round(spot / step) * step
        ks = [k for k in cur["s"] if abs(float(k) - atm) <= 10 * step]
        mx = {0: max((cur["s"][k][0] for k in ks), default=1), 1: max((cur["s"][k][1] for k in ks), default=1)}
        # wall built
        if base is not cur:
            for k in ks:
                for i, side in ((0, "CE"), (1, "PE")):
                    now_v, then_v = cur["s"][k][i], (base["s"].get(k) or [0, 0])[i]
                    if then_v and now_v >= 0.6 * mx[i] and (now_v - then_v) / then_v * 100 >= c["wall_built_pct"] \
                            and now_v - then_v >= c["wall_built_min_lakh"] * 1e5:
                        ce = side == "CE"
                        self.add("warning", "wall", f"wall:{side}:{k}",
                                 f"New {'CALL' if ce else 'PUT'} wall built at {f0(float(k))} (+{(now_v - then_v) / then_v * 100:.0f}% in {c['wall_lookback_min']} min)",
                                 f"{side} OI {lakh(then_v)} → {lakh(now_v)} ({'+' + lakh(now_v - then_v)}).",
                                 f"Writers are defending {f0(float(k))} as {'resistance (ceiling)' if ce else 'support (floor)'}.",
                                 f"Price {'struggles to go above' if ce else 'tends to hold above'} it while OI keeps rising; OI falling = wall weakening.",
                                 cooldown_min=60, d=-1 if ce else 1)
        # wall crossed (+ covering?)
        if prev:
            ps = prev["spot"]
            for k in ks:
                kf = float(k)
                for i, side in ((0, "CE"), (1, "PE")):
                    then_v = (base["s"].get(k) or [0, 0])[i]
                    now_v = cur["s"][k][i]
                    big = max(then_v, now_v) >= 0.6 * mx[i]
                    crossed = (ps <= kf and spot > kf + c["break_buffer_pts"]) if side == "CE" else (ps >= kf and spot < kf - c["break_buffer_pts"])
                    if not (big and crossed):
                        continue
                    covering = then_v and now_v < then_v * (1 - c["wall_cover_pct"] / 100)
                    ce = side == "CE"
                    who = self._attribution(look, 1 if ce else -1)
                    if covering:
                        self.add("critical", "wallcross", f"wallx:{side}:{k}",
                                 f"{'CAP REMOVED' if ce else 'FLOOR CRACKED'}: price {'above' if ce else 'below'} the {f0(kf)} {side} wall and writers are covering",
                                 f"{side} OI at {f0(kf)}: {lakh(then_v)} → {lakh(now_v)} in {c['wall_lookback_min']} min. Nifty {spot:,.1f}."
                                 + (f" Driven by: {who}." if who else ""),
                                 f"{'Call' if ce else 'Put'} writers are giving up - their buying-back adds fuel to the {'up' if ce else 'down'} move.",
                                 f"Next {'resistance' if ce else 'support'}: see the ladder. A quick move back {'below' if ce else 'above'} {f0(kf)} = false move.", d=1 if ce else -1)
                    else:
                        self.add("warning", "wallcross", f"wallx:{side}:{k}",
                                 f"Price crossed the {f0(kf)} {side} wall - writers still holding (trapped)",
                                 f"Nifty {spot:,.1f}; {side} OI at {f0(kf)} still {lakh(now_v)}.",
                                 "Trapped writers either defend (price pulled back) or cover (move accelerates).",
                                 f"If {side} OI at {f0(kf)} drops on the next refresh, expect acceleration.", d=1 if ce else -1)
        # early warning: writers quietly leaving while price is flat
        if base is not cur:
            self._writer_exit_checks(cur, base, step, c)
        # PCR crossings
        if prev and prev.get("pcr") and cur.get("pcr"):
            for lv in c["pcr_levels"]:
                if (prev["pcr"] - lv) * (cur["pcr"] - lv) < 0:
                    up = cur["pcr"] > lv
                    self.add("warning", "pcr", f"pcr:{lv}:{up}", f"PCR crossed {'above' if up else 'below'} {lv:.1f} ({prev['pcr']:.2f} → {cur['pcr']:.2f})",
                             "Balance between put writers and call writers just shifted.",
                             ("Put writers gaining control: supportive for price." if up else "Call writers gaining control: upside getting capped."),
                             "One crossing can reverse; it matters more if it holds for 2-3 refreshes.", cooldown_min=30, d=1 if up else -1)



    # ------------------------------------------------------------------ early warning: writers leaving
    @staticmethod
    def _side_stats(cur, base, step, i, c):
        """OI change of one side (i=0 calls, i=1 puts) near the money, on the side that acts as a wall
        (calls at/above price = ceiling, puts at/below price = floor), between two snapshots."""
        spot, spot0 = cur["spot"], base["spot"]
        ce = i == 0
        side = "CE" if ce else "PE"
        atm = round(spot / step) * step
        ks = [k for k in cur["s"] if k in base["s"] and abs(float(k) - atm) <= 10 * step
              and (float(k) >= spot - 25 if ce else float(k) <= spot + 25)]
        if not ks:
            return None
        then_t = sum(base["s"][k][i] for k in ks)
        now_t = sum(cur["s"][k][i] for k in ks)
        if not then_t:
            return None
        chg_pct = (now_t - then_t) / then_t * 100          # negative = writers leaving
        mx = max(max(cur["s"][k][i], base["s"][k][i]) for k in ks)
        wall_hit = None
        for k in sorted(ks, key=lambda k: abs(float(k) - spot))[:2]:
            tv, nv = base["s"][k][i], cur["s"][k][i]
            if tv and max(tv, nv) >= 0.6 * mx and (tv - nv) / tv * 100 >= c["writers_exit_wall_pct"] \
                    and tv - nv >= c["writers_exit_wall_min_lakh"] * 1e5:
                wall_hit = k
        drops = sorted(((base["s"][k][i] - cur["s"][k][i], k) for k in ks), reverse=True)
        adds = sorted(((cur["s"][k][i] - base["s"][k][i], k) for k in ks), reverse=True)
        biggest = max(ks, key=lambda k: cur["s"][k][i])
        return {"side": side, "ce": ce, "then": then_t, "now": now_t, "chg_pct": chg_pct,
                "spot0": spot0, "spot": spot, "mins": round((cur["ts"] - base["ts"]) / 60),
                "flat": abs(spot - spot0) <= c["writers_exit_flat_pts"], "wall_hit": wall_hit,
                "main": wall_hit or (drops[0][1] if drops[0][0] > 0 else biggest), "biggest": biggest,
                "exits": [{"k": float(k), "then": base["s"][k][i], "now": cur["s"][k][i]} for d, k in drops[:3] if d >= 2e5],
                "adds": [{"k": float(k), "then": base["s"][k][i], "now": cur["s"][k][i]} for d, k in adds[:3] if d >= 2e5],
                "wall_now": cur["s"][biggest][i]}

    def _writer_exit_checks(self, cur, base, step, c):
        """Writers closing positions BEFORE price gets to their strike = the wall is about to give way.
        Fires when, with price roughly flat over the lookback, either the whole near-the-money side
        loses >= writers_exit_side_pct of its OI, or one of the two nearest big walls loses >= writers_exit_wall_pct."""
        if cur["ts"] == self.st["last"].get("wexit_ts"):   # same snapshot already checked
            return
        self.st["last"]["wexit_ts"] = cur["ts"]
        if not cur["spot"] or not base["spot"] or abs(cur["spot"] - base["spot"]) > c["writers_exit_flat_pts"]:
            return
        for i in (0, 1):
            s = self._side_stats(cur, base, step, i, c)
            if not s or (-s["chg_pct"] < c["writers_exit_side_pct"] and not s["wall_hit"]):
                continue
            side, ce, main, mins = s["side"], s["ce"], s["main"], s["mins"]
            top = [f"{f0(e['k'])} {side} {lakh(e['then'])} → {lakh(e['now'])}" for e in s["exits"]]
            self._signal("wexit", 1 if ce else -1, f"{'call' if ce else 'put'} writers leaving ({s['chg_pct']:+.1f}%), {f0(float(main))} weakening")
            if -s["chg_pct"] >= c["writers_exit_side_pct"]:
                what = f"{side} OI {'at/above' if ce else 'at/below'} price: {lakh(s['then'])} → {lakh(s['now'])} ({s['chg_pct']:+.1f}%) in {mins} min"
            else:   # one big wall emptied while the rest of the side held / grew (writers shifting strikes)
                tv, nv = base["s"][main][i], cur["s"][main][i]
                what = (f"{f0(float(main))} {side} wall: {lakh(tv)} → {lakh(nv)} ({(nv - tv) / tv * 100:+.0f}%) in {mins} min "
                        + (f"(the {side} side overall {s['chg_pct']:+.1f}% - writers shifting to {'higher' if ce else 'lower'} strikes)" if s["chg_pct"] > 0
                           else f"(the {side} side overall {s['chg_pct']:+.1f}%)"))
            self.add("warning", "wexit", f"wwarn:{side}",   # shares the cooldown with "strong wall weakening"
                     f"EARLY WARNING: {'CALL' if ce else 'PUT'} writers leaving while price is flat - "
                     f"{'ceiling' if ce else 'floor'} at {f0(float(main))} weakening",
                     f"{what}, while Nifty moved only {s['spot0']:,.0f} → {s['spot']:,.0f}." + (f" Biggest exits: {'; '.join(top)}." if top else ""),
                     (f"{'Call' if ce else 'Put'} writers are closing BEFORE price reaches them - they expect the level to break. "
                      f"On 7-Dec the same thing happened at 25,800 CE (14:05-14:45), just before a 100-pt short-covering squeeze."),
                     (f"A futures volume burst or a 5-min close {'above' if ce else 'below'} {f0(float(main))} next = break likely. "
                      f"If {side} OI rebuilds on the next refresh, it was just churn."), cooldown_min=30, d=1 if ce else -1)



    # ================================================================== early-warning engine (v2)
    def _hm(self, ts):
        return datetime.fromtimestamp(ts, self.ist).strftime("%H:%M")

    def _signal(self, kind, d, text):
        """Record a directional early-warning; 2+ families agreeing within the window = CRITICAL break setup."""
        if not d or kind not in EARLY_FAMILY:
            return
        now = time.time()
        self.sig.append((now, kind, d, text))
        c = self.cfg()
        win = c["confluence_window_min"] * 60
        recent = [s for s in self.sig if s[0] >= now - win and s[2] == d]
        fams = {}
        for s in recent:   # latest signal per family
            fams[EARLY_FAMILY.get(s[1], s[1])] = s
        if len(fams) < 2:
            return
        up = d > 0
        items = "; ".join(f"{self._hm(s[0])} {f}: {s[3]}" for f, s in sorted(fams.items(), key=lambda x: x[1][0]))
        self.add("critical", "confluence", f"confluence:{d}",
                 f"{'UPSIDE' if up else 'DOWNSIDE'} BREAK SETUP: {len(fams)} independent early warnings point {'UP' if up else 'DOWN'}",
                 f"Within {c['confluence_window_min']} min: {items}.",
                 ("Different groups of traders are acting the same way at the same time. This is the pattern that came before the "
                  "7-Dec 14:45 squeeze (call writers left 25,800, Europe/US futures rose, Nifty futures burst) - +100 pts in 40 min."),
                 (f"The nearest {'CALL' if up else 'PUT'} wall is the trigger: a 5-min close {'above' if up else 'below'} it confirms. "
                  "If price stalls and the writers come back on the next OI refresh, stand down."), cooldown_min=20, d=d)

    # ---------------------------------------------------------------- OI near the money (30 s quotes, snapshot fallback)
    def _oi_at(self, ago_s, now):
        """(ts, spot, {strike: (ce, pe)}) closest to `ago_s` seconds ago: 30-s quotes if we have them, else 5-min snapshots."""
        target = now - ago_s
        cand = [x for x in self.oq if x[0] <= target + 45]
        if cand and abs(cand[-1][0] - target) <= 120:
            return cand[-1]
        sn = [s for s in self.snaps if s["ts"] <= target + 60]
        if sn and abs(sn[-1]["ts"] - target) <= 600:
            s = sn[-1]
            return s["ts"], s["spot"], {k: (v[0], v[1]) for k, v in s["s"].items()}
        return None

    def _oi_now(self, now):
        if self.oq and now - self.oq[-1][0] <= 120:
            return self.oq[-1]
        if self.snaps:
            s = self.snaps[-1]
            return s["ts"], s["spot"], {k: (v[0], v[1]) for k, v in s["s"].items()}
        return None

    def _wall_state(self, i, now, c):
        """Health of the nearest STRONG wall in the way (calls above price = ceiling, puts below = floor)."""
        cur, base, b15 = self._oi_now(now), self._oi_at(1800, now), self._oi_at(900, now)
        if not cur or not base:
            return None
        ts1, spot, oi1 = cur
        ts0, spot0, oi0 = base
        if ts1 - ts0 < 900:
            return None
        ce = i == 0
        ks = [k for k in oi1 if k in oi0 and (0 <= float(k) - spot <= 300 if ce else 0 <= spot - float(k) <= 300)]
        if not ks:
            return None
        mx, mxb = max(oi1[k][i] for k in ks), max(oi0[k][i] for k in ks)
        walls = [k for k in ks if oi1[k][i] >= 0.6 * mx or oi0[k][i] >= 0.6 * mxb]
        w = min(walls, key=lambda k: abs(float(k) - spot))
        tv, nv, opp = oi0[w][i], oi1[w][i], oi1[w][1 - i]
        dist = abs(float(w) - spot)
        drop = (tv - nv) / tv * 100 if tv else 0.0
        spot15 = b15[1] if b15 else spot0
        toward = (spot - spot15) * (1 if ce else -1)
        weak = drop >= c["wall_weak_pct"] and tv - nv >= c["wall_weak_min_lakh"] * 1e5
        giving = weak and drop >= c["wall_giveway_pct"] and dist <= c["wall_near_pts"] and toward >= c["wall_toward_pts"]
        if giving:
            level, state = "crit", "Giving way"
        elif weak:
            level, state = "warn", "Weakening"
        elif drop >= c["wall_weak_pct"] / 2:
            level, state = "watch", "Thinning"
        elif drop <= -5:
            level, state = "ok", "Strengthening"
        else:
            level, state = "ok", "Holding"
        biggest = max(ks, key=lambda k: oi1[k][i])
        return {"k": float(w), "side": "CE" if ce else "PE", "ce": ce, "then": tv, "now": nv, "opp": opp, "drop": drop,
                "dist": dist, "toward": toward, "spot": spot, "spot0": spot0, "mins": round((ts1 - ts0) / 60),
                "t0": self._hm(ts0), "t1": self._hm(ts1), "level": level, "state": state,
                "biggest": float(biggest), "biggest_oi": oi1[biggest][i], "live": bool(self.oq) and ts1 == self.oq[-1][0]}

    # ---------------------------------------------------------------- 30-second live checks
    def _live_early(self, now, nifty, extra, c):
        if extra.get("opt"):
            self.oq.append((now, nifty, extra["opt"]))
        if extra.get("bank"):
            self.bx.append((now, extra["bank"], nifty))
        if extra.get("vix"):
            self.vx.append((now, extra["vix"]))
        # 1) strong walls
        for i in (0, 1):
            w = self._wall_state(i, now, c)
            if not w or w["level"] not in ("crit", "warn"):
                continue
            ce, k = w["ce"], w["k"]
            d = 1 if ce else -1
            name = f"{'CALL' if ce else 'PUT'} wall {f0(k)}"
            nums = (f"{w['side']} OI at {f0(k)}: {lakh(w['then'])} → {lakh(w['now'])} ({-w['drop']:+.1f}%) in {w['mins']} min. "
                    f"Nifty {w['spot']:,.0f} is {w['dist']:.0f} pts away" +
                    (f" and moved {w['toward']:+.0f} pts toward it in 15 min." if w["toward"] > 0 else ".") +
                    (f" {'Put' if ce else 'Call'} OI at the same strike is now bigger ({lakh(w['opp'])}) - the wall is flipping." if w["opp"] >= w["now"] else ""))
            self._signal("wallweak", d, f"{name} {-w['drop']:+.0f}% ({w['state'].lower()})")
            if w["level"] == "crit":
                self.add("critical", "wallweak", f"wallcrit:{w['side']}:{int(k)}",
                         f"STRONG {name} GIVING WAY - writers leaving as price approaches",
                         nums,
                         (f"This is the {'ceiling' if ce else 'floor'} most traders are relying on, and its writers are leaving right as price gets close. "
                          # replayed on 188 days (Mar-Dec 2026): 272 signals with 30+ min left, 136 later ones, 2,124 look-alikes with writers staying
                          + ("Track record: this late in the day the wall broke only 1 time in 5." if self.now().hour >= 15 else
                             "Track record: the wall broke within 30 min 48% of the time (40% when writers stay). A heads-up, not an entry.")),
                         (f"Wait for a 5-min close {'above' if ce else 'below'} {f0(k)}: after that the move continued for 30 min 57% of the time. "
                          f"Next {'resistance' if ce else 'support'}: the next big {'call' if ce else 'put'} wall on the ladder. If OI rebuilds, the wall survived."),
                         cooldown_min=20, d=d)
            else:
                self.add("warning", "wallweak", f"wwarn:{w['side']}",   # shares the cooldown with "writers leaving"
                         f"EARLY WARNING: strong {name} weakening ({-w['drop']:+.0f}% in {w['mins']} min)",
                         nums,
                         (f"Writers at the {'ceiling' if ce else 'floor'} are reducing before price reaches it. A wall is only as strong as "
                          "the writers holding it - a shrinking wall is a break in waiting."),
                         (f"Becomes CRITICAL if price comes within {c['wall_near_pts']} pts while OI keeps falling. If OI rebuilds, ignore."),
                         cooldown_min=30, d=d)
        # 2) Bank Nifty leading
        b = self._bank_state(now, c)
        if b and b["level"] == "warn":
            d = 1 if b["bn_pct"] > 0 else -1
            self._signal("bnlead", d, f"Bank Nifty {b['bn_pct']:+.2f}% vs Nifty {b['n_pct']:+.2f}% in 5 min")
            self.add("warning", "bnlead", f"bnlead:{d}",
                     f"EARLY WARNING: Bank Nifty leading {'UP' if d > 0 else 'DOWN'} ({b['bn_pct']:+.2f}% in 5 min, Nifty only {b['n_pct']:+.2f}%)",
                     f"Bank Nifty {b['bn0']:,.0f} → {b['bn1']:,.0f}; Nifty {b['n0']:,.0f} → {b['n1']:,.0f}.",
                     "Banks are about a third of Nifty. When they move first, Nifty usually follows within minutes.",
                     f"Watch the nearest Nifty {'call' if d > 0 else 'put'} wall; if Bank Nifty reverses, the signal is void.", cooldown_min=15, d=d)
        # 3) VIX jump (direction-neutral: no confluence signal)
        v = self._vix_state(now, c)
        if v and v["level"] == "warn":
            self.add("warning", "vixfast", "vixfast",
                     f"EARLY WARNING: India VIX jumping {v['pct']:+.1f}% in 15 min",
                     f"VIX {v['v0']:.2f} → {v['v1']:.2f}.",
                     "Option buyers are paying up for protection: a bigger move is expected (often, but not always, down).",
                     "Option sellers: widen stops / reduce size. Check which side's writers are leaving for the direction.", cooldown_min=30)

    def seed(self, rows: list):
        """Backfill the last hour of 1-minute history (from Upstox candles) so every gauge works right after a
        server start. rows: [(ts, nifty, bank, vix, fut_ltp, fut_cum_volume, {strike: (ce_oi, pe_oi)})], oldest first."""
        with self.lock:
            self._ensure_day()
            if not rows:
                return
            last = rows[-1][0]
            live = {n: [x for x in dq if x[0] > last] for n, dq in (("oq", self.oq), ("fx", self.fx), ("bx", self.bx), ("vx", self.vx))}
            for dq in (self.oq, self.fx, self.bx, self.vx):
                dq.clear()
            for ts, n, b, v, f, fv, opt in rows[-60:]:
                if opt and n:
                    self.oq.append((ts, n, opt))
                if b and n:
                    self.bx.append((ts, b, n))
                if v:
                    self.vx.append((ts, v))
                if f and fv is not None and n:
                    self.fx.append((ts, f, fv, n))
            for n, dq in (("oq", self.oq), ("fx", self.fx), ("bx", self.bx), ("vx", self.vx)):
                dq.extend(live[n])
            self.seeded_day = self.day

    def set_global(self, series: dict):
        """series: sym -> [(ts, price)] (1-min, today). Called every ~2 min by the server."""
        c = self.cfg()
        with self.lock:
            self._ensure_day()
            for sym, pts in series.items():
                if pts:
                    self.glob[sym] = {"pts": pts, "fetched": time.time()}
            g = self._global_state(c)
            if g and g["level"] == "warn":
                d = g["dir"]
                self._signal("global", d, g["short"])
                self.add("warning", "global", f"global:{d}",
                         f"EARLY WARNING: global markets moving {'UP' if d > 0 else 'DOWN'} ({g['short']})",
                         f"15-min moves: {g['all']}. Data age: {g['age']}.",
                         ("A sudden move in US/European futures or the rupee often reaches Nifty within minutes - 7-Dec's 14:45 squeeze "
                          "started together with a jump in Euro Stoxx and Nasdaq futures."),
                         "Check the futures volume and the writers: if they turn the same way, it becomes a break setup.", cooldown_min=30, d=d)
            self._save()

    # ---------------------------------------------------------------- gauge states
    def _bank_state(self, now, c):
        if len(self.bx) < 2:
            return None
        t1, bn1, n1 = self.bx[-1]
        old = [x for x in self.bx if x[0] <= t1 - 280]
        if not old or t1 - old[-1][0] > 420:
            return None
        t0, bn0, n0 = old[-1]
        bp, np_ = (bn1 / bn0 - 1) * 100, (n1 / n0 - 1) * 100
        lead = abs(bp) >= c["bank_lead_pct"] and np_ * (1 if bp > 0 else -1) < 0.5 * abs(bp)
        level = "warn" if lead else "watch" if abs(bp) >= c["bank_lead_pct"] * 0.6 and abs(bp - np_) >= 0.15 else "ok"
        return {"bn0": bn0, "bn1": bn1, "n0": n0, "n1": n1, "bn_pct": bp, "n_pct": np_, "level": level,
                "dir": (1 if bp > 0 else -1) if level != "ok" else 0}

    def _vix_state(self, now, c):
        if len(self.vx) < 2:
            return None
        t1, v1 = self.vx[-1]
        old = [x for x in self.vx if x[0] <= t1 - 870]
        if not old or t1 - old[-1][0] > 1200:
            return None
        v0 = old[-1][1]
        pct = (v1 / v0 - 1) * 100
        level = "warn" if pct >= c["vix_fast_pct"] else "watch" if pct >= c["vix_fast_pct"] / 2 else "ok"
        return {"v0": v0, "v1": v1, "pct": pct, "level": level}

    def _futlead_state(self, now):
        if not self.fx:
            return None
        t1, f1, v1, n1 = self.fx[-1]
        old = [x for x in self.fx if x[0] <= t1 - 1800 + 40]
        b0 = (old[-1][1] - old[-1][3]) if old else None
        if b0 is None:
            bh = self.st.get("last", {}).get("basis_hist") or []
            if bh:
                near = min(bh, key=lambda x: abs(x[0] - (t1 - 1800)))
                if abs(near[0] - (t1 - 1800)) <= 400:
                    b0 = near[1]
        if b0 is None:
            return None
        five = [x for x in self.fx if x[0] >= t1 - 320]
        move = f1 - five[0][1] if five else 0.0
        db = (f1 - n1) - b0
        d = 1 if db > 0 else -1
        lead = abs(db) >= 10 and move * d >= 10
        level = "warn" if lead else "watch" if abs(db) >= 10 else "ok"
        return {"basis": f1 - n1, "basis_then": b0, "basis_chg": db, "move": move, "level": level, "dir": d if lead else 0}

    def _global_state(self, c):
        if not self.glob:
            return None
        thr = c["global_move_pct"]
        moves, ups, downs, ages = [], [], [], []
        for sym, g in self.glob.items():
            pts = g["pts"]
            if len(pts) < 2:
                continue
            t1, p1 = pts[-1]
            if time.time() - t1 > 1800:   # that market is closed: its last move is old news (Yahoo lags up to ~15 min)
                continue
            old = [p for p in pts if p[0] <= t1 - 840]
            if not old or t1 - old[-1][0] > 1200:
                continue
            pct = (p1 / old[-1][1] - 1) * 100
            ages.append(time.time() - t1)
            th = thr.get(sym, 0.3)
            d = (1 if pct > 0 else -1) * (-1 if sym == "INR=X" else 1)   # rupee weakening = bad for Nifty
            moves.append((sym, pct, th, d))
            if abs(pct) >= th:
                (ups if d > 0 else downs).append((sym, pct))
        if not moves:
            return None
        allt = ", ".join(f"{GLOBAL_NAMES.get(s, s)} {p:+.2f}%" for s, p, th, d in moves)
        age = f"{min(ages) / 60:.0f}-{max(ages) / 60:.0f} min" if ages else "—"
        if ups and not downs or downs and not ups:
            hit = ups or downs
            d = 1 if ups else -1
            short = ", ".join(f"{GLOBAL_NAMES.get(s, s)} {p:+.2f}%" for s, p in hit)
            return {"level": "warn", "dir": d, "short": short, "all": allt, "age": age, "moves": moves}
        near = [m for m in moves if abs(m[1]) >= 0.6 * m[2]]
        return {"level": "watch" if near else "ok", "dir": 0, "short": "mixed" if ups and downs else "quiet",
                "all": allt, "age": age, "moves": moves}

    # ---------------------------------------------------------------- the card
    def early_status(self, snaps: list, step: int = 50) -> dict:
        """All early-warning gauges with ready-to-show text. level: crit / warn / watch / ok / na."""
        c = self.cfg()
        G = []

        def gauge(gid, label, level, state, what, now_txt, impact, pin=False, d=0):
            G.append({"id": gid, "label": label, "level": level, "state": state, "what": what, "now": now_txt,
                      "impact": impact, "pin": pin, "dir": d})

        with self.lock:
            self._ensure_day()
            if snaps:
                self.snaps = snaps
            now = time.time()
            # 1-2) strong walls (always shown)
            for i in (0, 1):
                ce = i == 0
                lab = "Ceiling wall" if ce else "Floor wall"
                w = self._wall_state(i, now, c)
                if not w:
                    gauge("wall" + ("CE" if ce else "PE"), lab, "na", "Needs 15-30 min of OI",
                          f"The nearest STRONG {'call' if ce else 'put'} wall {'above' if ce else 'below'} the price and whether its writers are staying.",
                          "Starts about 15-30 min after OI tracking begins (or after a server restart).", "", pin=True)
                    continue
                k = f0(w["k"])
                st = {"Giving way": f"{k} GIVING WAY {-w['drop']:+.0f}%", "Weakening": f"{k} weakening {-w['drop']:+.0f}%",
                      "Thinning": f"{k} thinning {-w['drop']:+.0f}%", "Strengthening": f"{k} firm {-w['drop']:+.0f}%",
                      "Holding": f"{k} holding {-w['drop']:+.0f}%"}[w["state"]]
                imp = {"Giving way": f"{'Upside' if ce else 'Downside'} break risk NOW. Writers are leaving as price gets close - a 5-min close {'above' if ce else 'below'} {k} can trigger a fast {'short-covering' if ce else 'put-unwinding'} move (7-Dec 25,800 CE: broke 15 min after this signal).",
                       "Weakening": f"The {'ceiling' if ce else 'floor'} is losing writers before price gets there. Don't treat {k} as a sure {'resistance' if ce else 'support'}; it becomes critical if price approaches while OI keeps falling.",
                       "Thinning": f"Some writers at {k} are leaving; not decisive yet.",
                       "Strengthening": f"Writers are adding at {k}: the {'ceiling' if ce else 'floor'} is getting stronger. {'Rallies' if ce else 'Dips'} into it are likely to stall.",
                       "Holding": f"Writers are staying at {k}. It should act as {'resistance' if ce else 'support'} on the first test."}[w["state"]]
                flip = f" {'Put' if ce else 'Call'} OI at {k} is now bigger ({lakh(w['opp'])}): the strike is flipping." if w["opp"] >= w["now"] else ""
                gauge("wall" + w["side"], lab, w["level"], st,
                      f"The nearest strong {'call' if ce else 'put'} wall {'above' if ce else 'below'} the price (OI at least 60% of the biggest on that side). A wall only holds while its writers stay.",
                      f"{k} {w['side']}: {lakh(w['then'])} → {lakh(w['now'])} ({-w['drop']:+.1f}%) {w['t0']} → {w['t1']}{' (live 30-s OI)' if w['live'] else ' (5-min snapshots)'}. "
                      f"Nifty {w['spot']:,.0f}, {w['dist']:.0f} pts away, {w['toward']:+.0f} pts toward it in 15 min.{flip} "
                      f"Biggest {w['side']} wall {'above' if ce else 'below'}: {f0(w['biggest'])} ({lakh(w['biggest_oi'])}).",
                      imp, pin=True, d=(1 if ce else -1) if w["level"] in ("crit", "warn") else 0)
            # 3-4) side-wide writers (5-min snapshots)
            cur = base = None
            if len(self.snaps) >= 2:
                cur = self.snaps[-1]
                older = [s for s in self.snaps if s["ts"] <= cur["ts"] - c["wall_lookback_min"] * 60 + 60]
                base = older[-1] if older else None
            if base is None:   # server started late: use the backfilled 1-minute OI (ATM ± 8 strikes)
                a, b0 = self._oi_now(now), self._oi_at(c["wall_lookback_min"] * 60, now)
                if a and b0 and a[0] - b0[0] >= 900:
                    cur = {"ts": a[0], "spot": a[1], "s": {k: list(v) for k, v in a[2].items()}}
                    base = {"ts": b0[0], "spot": b0[1], "s": {k: list(v) for k, v in b0[2].items()}}
            if cur and base:
                for i in (0, 1):
                    s = self._side_stats(cur, base, step, i, c) if base and base is not cur else None
                    ce = i == 0
                    lab = "Call writers" if ce else "Put writers"
                    if not s:
                        gauge("side" + ("CE" if ce else "PE"), lab, "na", "Needs 30 min", "", "", "")
                        continue
                    leave = -s["chg_pct"]
                    if s["flat"] and (leave >= c["writers_exit_side_pct"] or s["wall_hit"]):
                        lv, stt = "warn", f"Leaving {s['chg_pct']:+.1f}% {'↑' if ce else '↓'}"
                    elif leave >= c["writers_exit_side_pct"]:
                        lv, stt = "watch", f"Covering {s['chg_pct']:+.1f}%"
                    elif leave >= c["writers_exit_side_pct"] / 2:
                        lv, stt = "watch", f"Thinning {s['chg_pct']:+.1f}%"
                    elif s["chg_pct"] >= c["writers_exit_side_pct"]:
                        lv, stt = "ok", f"Adding {s['chg_pct']:+.1f}%"
                    else:
                        lv, stt = "ok", f"Holding {s['chg_pct']:+.1f}%"
                    ex = "; ".join(f"{f0(e['k'])} {lakh(e['then'])}→{lakh(e['now'])}" for e in s["exits"])
                    ad = "; ".join(f"{f0(e['k'])} {lakh(e['then'])}→{lakh(e['now'])}" for e in s["adds"])
                    gauge("side" + s["side"], lab, lv, stt,
                          f"All {'call' if ce else 'put'} OI {'at/above' if ce else 'at/below'} the price (10 strikes), now vs 30 min ago. Writers leaving while price is flat = they expect a break.",
                          f"{lakh(s['then'])} → {lakh(s['now'])} ({s['chg_pct']:+.1f}%) in {s['mins']} min; Nifty {s['spot0']:,.0f} → {s['spot']:,.0f} ({'flat' if s['flat'] else 'moving'})."
                          + (f" Exits: {ex}." if ex else "") + (f" Additions: {ad}." if ad else ""),
                          {"warn": f"{'Upside' if ce else 'Downside'} risk: writers are leaving quietly (7-Dec 14:05-14:45 at 25,800 CE, before the squeeze). Confirm with a futures burst or a 5-min close through the nearest wall.",
                           "watch": "Writers are reducing; not decisive on its own." if "Thinning" in stt else "Price is moving into the writers and they are covering: this is the squeeze itself.",
                           "ok": f"{'Call' if ce else 'Put'} writers are holding or adding: the {'ceiling' if ce else 'floor'} is intact."}[lv],
                          d=(1 if ce else -1) if lv == "warn" else 0)
            else:
                gauge("sideCE", "Call writers", "na", "Needs 30 min", "", "", "")
                gauge("sidePE", "Put writers", "na", "Needs 30 min", "", "", "")
            # 5) futures volume
            med = self.st.get("last", {}).get("fut_med")
            if self.fx and med:
                t1, f1, v1, n1 = self.fx[-1]
                win = [x for x in self.fx if x[0] >= t1 - 320]
                span = t1 - win[0][0]
                vol5 = (v1 - win[0][2]) * (300 / span) if span >= 60 else None
                move = f1 - win[0][1]
                if vol5 is None:
                    gauge("futvol", "Futures volume", "na", "Warming up", "", "", "")
                else:
                    mult = vol5 / med
                    lv = "warn" if mult >= c["fut_burst_mult"] and abs(move) >= c["fut_burst_min_move_pts"] else "watch" if mult >= c["fut_burst_mult"] / 2 else "ok"
                    gauge("futvol", "Futures volume", lv, f"{'Burst' if lv == 'warn' else 'Elevated' if lv == 'watch' else 'Normal'} {mult:.1f}×" + (f" {move:+.0f}" if lv != "ok" else ""),
                          "Nifty futures volume in the last 5 min vs a normal 5 min (median of the last hour). Big players move the index through futures.",
                          f"{vol5:,.0f} vs normal {med:,.0f} ({mult:.1f}×); futures {move:+.0f} pts in 5 min.",
                          {"warn": f"Big players are acting now; walls in the {'up' if move > 0 else 'down'} direction will be tested hard. If price stalls while volume fades, it was absorbed.",
                           "watch": "Futures activity is picking up; watch for a burst.", "ok": "No unusual futures activity."}[lv],
                          d=(1 if move > 0 else -1) if lv == "warn" else 0)
            else:
                gauge("futvol", "Futures volume", "na", "Market hours only", "Needs live futures quotes and ~20 min of candles after 9:30.", "", "")
            # 6) futures vs spot
            fl = self._futlead_state(now)
            if fl:
                lv = fl["level"]
                stt = (f"Leading {'↑' if fl['basis_chg'] > 0 else '↓'} {fl['basis_chg']:+.0f}" if lv == "warn" else
                       f"{'Widening' if fl['basis_chg'] > 0 else 'Narrowing'} {fl['basis_chg']:+.0f}" if lv == "watch" else f"In sync {fl['basis_chg']:+.0f}")
                gauge("futlead", "Futures vs spot", lv, stt,
                      "Futures premium over spot now vs 30 min ago. Premium widening on a rise (or shrinking on a fall) = futures are leading and the heavyweights usually follow.",
                      f"Premium {fl['basis']:.0f} vs {fl['basis_then']:.0f} 30 min ago ({fl['basis_chg']:+.0f}); futures {fl['move']:+.0f} pts in 5 min.",
                      {"warn": "Futures are running ahead of spot; arbitrage tends to drag the index along (7-Dec: spot caught up +73 pts in the closing auction).",
                       "watch": "Premium is changing without a matching price move: often rollover/arbitrage flow, a weaker signal.",
                       "ok": "Spot and futures are moving together: no lead signal."}[lv], d=fl["dir"])
            else:
                gauge("futlead", "Futures vs spot", "na", "Needs 30 min", "", "", "")
            # 7) Bank Nifty
            b = self._bank_state(now, c)
            if b:
                gauge("bank", "Bank Nifty", b["level"], f"{'Leading' if b['level'] == 'warn' else 'Moving'} {b['bn_pct']:+.2f}%" if b["level"] != "ok" else f"In line {b['bn_pct']:+.2f}%",
                      "Bank Nifty's 5-min move vs Nifty's. Banks are about a third of Nifty; when they move first, Nifty tends to follow.",
                      f"Bank Nifty {b['bn_pct']:+.2f}% vs Nifty {b['n_pct']:+.2f}% in 5 min ({b['bn0']:,.0f} → {b['bn1']:,.0f}).",
                      {"warn": f"Banks are pulling Nifty {'up' if b['bn_pct'] > 0 else 'down'}; expect Nifty to catch up unless banks reverse.",
                       "watch": "Banks moving more than Nifty; not decisive yet.", "ok": "Banks and Nifty are moving together."}[b["level"]], d=b["dir"] if b["level"] == "warn" else 0)
            else:
                gauge("bank", "Bank Nifty", "na", "Needs 5 min", "", "", "")
            # 8) global cues
            g = self._global_state(c)
            if g:
                gauge("global", "Global cues", g["level"], (("Up " if g["dir"] > 0 else "Down ") + g["short"]) if g["level"] == "warn" else g["short"].capitalize(),
                      "15-min moves in S&P 500 / Nasdaq futures, Euro Stoxx 50 and USD/INR (rupee). Sudden global moves often reach Nifty within minutes.",
                      f"{g['all']}. Data age {g['age']} (Yahoo; Europe/US data can lag a few minutes).",
                      {"warn": f"Global markets are moving {'up' if g['dir'] > 0 else 'down'} together - this is what started 7-Dec's 14:45 squeeze. Watch Nifty futures and the writers.",
                       "watch": "Some global markets are moving; not decisive.", "ok": "No sharp global move."}[g["level"]], d=g["dir"])
            else:
                gauge("global", "Global cues", "na", "Loading", "Fetched every 2 min during market hours.", "", "")
            # 9) VIX
            v = self._vix_state(now, c)
            if v:
                gauge("vix", "India VIX", v["level"], f"{'Jumping' if v['level'] == 'warn' else 'Rising' if v['level'] == 'watch' else 'Calm'} {v['pct']:+.1f}%",
                      "India VIX change over 15 min. A fast rise = option buyers paying up for a bigger move.",
                      f"VIX {v['v0']:.2f} → {v['v1']:.2f} ({v['pct']:+.1f}%) in 15 min.",
                      {"warn": "A big move is being priced in (often down). Option sellers: be careful.",
                       "watch": "Volatility edging up.", "ok": "Volatility calm."}[v["level"]])
            else:
                gauge("vix", "India VIX", "na", "Needs 15 min", "", "", "")
            # 10) confluence (only when active)
            win = c["confluence_window_min"] * 60
            for d in (1, -1):
                rec = [s for s in self.sig if s[0] >= now - win and s[2] == d]
                fams = {}
                for s in rec:
                    fams[EARLY_FAMILY.get(s[1], s[1])] = s
                if len(fams) >= 2:
                    gauge("conf" + str(d), "BREAK SETUP", "crit", f"{'UP' if d > 0 else 'DOWN'} · {len(fams)} signals agree",
                          "Two or more independent early warnings (OI writers / futures / market-wide) pointing the same way within "
                          f"{c['confluence_window_min']} min.",
                          "; ".join(f"{self._hm(s[0])} {f}: {s[3]}" for f, s in sorted(fams.items(), key=lambda x: x[1][0])) + ".",
                          f"Highest-probability setup for a sudden {'rise' if d > 0 else 'fall'}. A 5-min close through the nearest {'call' if d > 0 else 'put'} wall confirms.",
                          pin=True, d=d)
            asof = self.snaps[-1].get("time") if self.snaps else None
            live = self._hm(self.oq[-1][0]) if self.oq else None
        return {"gauges": G, "asof": asof, "live": live}