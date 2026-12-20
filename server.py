r"""
Nifty Live Dashboard - local server
===================================
Run:   python server.py        then open  http://127.0.0.1:8050

* Reads UPSTOX_ACCESS_TOKEN from the environment, else from ~/.nifty-dashboard/.env (or the path in NIFTY_DASH_ENV)
  (token is never sent to the browser).
* /api/oi      option-chain OI analytics      (cache 5 min, background snapshot every 5 min in market hours)
* /api/market  price, candles, zones, stocks  (cache 10 min)
* /api/news    events, headlines, global cues (cache 10 min)
  Add ?force=1 to bypass the cache (the page does this on browser reload; server throttles to 45 s).
"""
from __future__ import annotations

import gzip, io, json, math, os, re, threading, time, traceback
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote, urlparse, parse_qs

import requests

from alerts import AlertEngine
from events import Events
from levels import aggregate, hold_count, swing_zones
from orderflow import Recorder
from walls import wall_view

BASE = Path(__file__).resolve().parent
STATIC = BASE / "static"
DATA = BASE / "data"
DATA.mkdir(exist_ok=True)
MARKET_DATA = DATA
ENV_FILE = Path(os.getenv("NIFTY_DASH_ENV", str(Path.home() / ".nifty-dashboard" / ".env")))
PORT = int(os.getenv("NIFTY_DASH_PORT", "8050"))
# Host names the server answers to. Any other name is refused, so a web page cannot read the dashboard through
# DNS rebinding. Behind a private proxy, add its name: NIFTY_DASH_HOSTS=my-pc.example.ts.net,other.name
ALLOWED_HOSTS = {"127.0.0.1", "localhost", "::1"} | {
    h.strip().lower() for h in os.getenv("NIFTY_DASH_HOSTS", "").split(",") if h.strip()}

IST = timezone(timedelta(hours=5, minutes=30))
NIFTY_KEY = "NSE_INDEX|Nifty 50"
VIX_KEY = "NSE_INDEX|India VIX"
BANK_KEY = "NSE_INDEX|Nifty Bank"
STEP = 50
OI_TTL, MARKET_TTL, NEWS_TTL = 300, 600, 600
FORCE_MIN_GAP = 45
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
      "Accept": "*/*", "Accept-Language": "en-US,en;q=0.9"}


def now() -> datetime:
    return datetime.now(IST)


def market_open(t: datetime | None = None) -> bool:
    t = t or now()
    if t.weekday() >= 5:
        return False
    m = t.hour * 60 + t.minute
    return 9 * 60 + 15 <= m <= 15 * 60 + 31


# ----------------------------------------------------------------------------- token / upstox
def read_token() -> str:
    t = os.getenv("UPSTOX_ACCESS_TOKEN")
    if t:
        return t
    try:
        for line in ENV_FILE.read_text().splitlines():
            line = line.strip()
            if line.startswith("UPSTOX_ACCESS_TOKEN") and "=" in line:
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    except Exception:
        pass
    return ""


class UpstoxError(Exception):
    pass


def up_get(path: str, params: dict | None = None, timeout: int = 30):
    tok = read_token()
    if not tok:
        raise UpstoxError(f"UPSTOX_ACCESS_TOKEN not found (env var or {ENV_FILE})")
    r = requests.get("https://api.upstox.com" + path, params=params, timeout=timeout,
                     headers={"Accept": "application/json", "Authorization": f"Bearer {tok}"})
    if r.status_code == 401:
        raise UpstoxError("Upstox token expired/invalid (401). Generate a fresh access token and update .env - no restart needed.")
    if r.status_code != 200:
        raise UpstoxError(f"Upstox {path} HTTP {r.status_code}: {r.text[:200]}")
    return r.json().get("data")


def quotes(keys: list[str]) -> dict:
    """instrument_key -> quote dict"""
    out = {}
    for i in range(0, len(keys), 450):
        data = up_get("/v2/market-quote/quotes", {"instrument_key": ",".join(keys[i:i + 450])}) or {}
        for v in data.values():
            out[v.get("instrument_token")] = v
    return out


def candles(key: str, unit: str, interval: int, frm: date | None = None, to: date | None = None, intraday=False):
    k = quote(key, safe="")
    if intraday:
        d = up_get(f"/v3/historical-candle/intraday/{k}/{unit}/{interval}")
    else:
        d = up_get(f"/v3/historical-candle/{k}/{unit}/{interval}/{to.isoformat()}/{frm.isoformat()}")
    rows = (d or {}).get("candles", [])
    out = [{"t": r[0], "o": r[1], "h": r[2], "l": r[3], "c": r[4], "v": r[5], "oi": r[6] if len(r) > 6 else 0} for r in rows]
    out.sort(key=lambda x: x["t"])
    return out


# ----------------------------------------------------------------------------- small cache
class Cache:
    """TTL cache that keeps the last GOOD value when a refresh fails, and remembers the failure,
    so the page can show old data clearly marked as stale instead of going blank."""

    def __init__(self):
        self.store: dict[str, tuple[float, object]] = {}
        self.errors: dict[str, tuple[float, str, str]] = {}
        self.locks: dict[str, threading.Lock] = {}
        self.g = threading.Lock()

    def lock(self, key):
        with self.g:
            return self.locks.setdefault(key, threading.Lock())

    def get(self, key, ttl, fn, force=False):
        with self.lock(key):
            hit = self.store.get(key)
            age = time.time() - hit[0] if hit else 1e9
            if hit and (age < ttl and not force or force and age < FORCE_MIN_GAP):
                return hit[1]
            err = self.errors.get(key)
            if hit and err and time.time() - err[0] < 20:   # don't hammer a failing source
                return hit[1]
            try:
                val = fn()
            except Exception as e:
                kind = "upstox" if isinstance(e, UpstoxError) else "other"
                self.errors[key] = (time.time(), f"{e}", kind)
                print(f"[{now().strftime('%H:%M:%S')}] refresh '{key}' FAILED: {e}")
                if hit:
                    return hit[1]
                raise
            self.errors.pop(key, None)
            self.store[key] = (time.time(), val)
            return val

    def meta(self, key, max_age=None) -> dict:
        hit = self.store.get(key)
        err = self.errors.get(key)
        age = round(time.time() - hit[0]) if hit else None
        stale = bool(err) or (max_age is not None and age is not None and age > max_age and market_open())
        return {"age_s": age, "stored_at": datetime.fromtimestamp(hit[0], IST).strftime("%H:%M:%S") if hit else None,
                "error": err[1] if err else None, "error_kind": err[2] if err else None,
                "error_at": datetime.fromtimestamp(err[0], IST).strftime("%H:%M:%S") if err else None,
                "stale": stale, "market_open": market_open()}


CACHE = Cache()


# ----------------------------------------------------------------------------- reference data
def expiries(key: str = NIFTY_KEY) -> list[str]:
    def f():
        d = up_get("/v2/option/contract", {"instrument_key": key}) or []
        return sorted({x["expiry"] for x in d})
    exps = CACHE.get("expiries" if key == NIFTY_KEY else f"expiries:{key}", 6 * 3600, f)
    t = now()
    today = t.date().isoformat()
    out = [e for e in exps if e > today or (e == today and t.hour * 60 + t.minute <= 15 * 60 + 30)]
    return out


def bank_expiry() -> str | None:
    """Nearest Bank Nifty option expiry (monthly), e.g. '2026-12-29'. None if Upstox can't be reached."""
    try:
        e = expiries(BANK_KEY)
        return e[0] if e else None
    except Exception:
        return None


def nifty_future_key() -> tuple[str, str]:
    def f():
        today = now().date().isoformat()
        try:
            c = json.loads((MARKET_DATA / "NIFTY" / "contracts.json").read_text(encoding="utf-8"))
            fut = sorted([x for x in c.get("fut", []) if x["expiry"] >= today], key=lambda x: x["expiry"])
            if fut:
                return fut[0]["key"], fut[0]["expiry"]
        except Exception:
            pass
        # fallback: Upstox instrument master
        r = requests.get("https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz", timeout=120)
        rows = json.loads(gzip.decompress(r.content))
        fut = []
        for x in rows:
            if x.get("segment") == "NSE_FO" and x.get("instrument_type") == "FUT" and x.get("name") == "NIFTY":
                exp = datetime.fromtimestamp(x["expiry"] / 1000, IST).date().isoformat()
                if exp >= today:
                    fut.append((exp, x["instrument_key"]))
        fut.sort()
        return fut[0][1], fut[0][0]
    return CACHE.get("futkey", 6 * 3600, f)


def nifty50_list() -> list[dict]:
    def f():
        p = DATA / "nifty50_list.csv"
        try:
            r = requests.get("https://nsearchives.nseindia.com/content/indices/ind_nifty50list.csv", headers=UA, timeout=20)
            if r.status_code == 200 and "ISIN" in r.text:
                p.write_text(r.text, encoding="utf-8")
        except Exception:
            pass
        lines = p.read_text(encoding="utf-8").strip().splitlines()
        out = []
        for ln in lines[1:]:
            parts = [x.strip() for x in ln.split(",")]
            if len(parts) >= 5:
                out.append({"name": parts[0], "industry": parts[1], "symbol": parts[2], "isin": parts[4]})
        return out
    return CACHE.get("n50list", 24 * 3600, f)


def weights() -> dict:
    try:
        w = json.loads((BASE / "nifty50_weights.json").read_text(encoding="utf-8"))
        return {k: float(v) for k, v in w.items() if not k.startswith("_")}
    except Exception:
        return {}


# ----------------------------------------------------------------------------- NSE session
class NSE:
    def __init__(self):
        self.s = None
        self.t = 0

    def session(self):
        if self.s is None or time.time() - self.t > 600:
            s = requests.Session()
            s.headers.update({**UA, "Referer": "https://www.nseindia.com/"})
            s.get("https://www.nseindia.com/", timeout=15)
            self.s, self.t = s, time.time()
        return self.s

    def get(self, path):
        for attempt in range(2):
            try:
                r = self.session().get("https://www.nseindia.com" + path, timeout=15)
                if r.status_code == 200:
                    return r.json()
            except Exception:
                pass
            self.s = None
        raise RuntimeError(f"NSE {path} unavailable")


NSE_API = NSE()


# ----------------------------------------------------------------------------- OI
def snap_file(d: date) -> Path:
    return DATA / f"oi_snapshots_{d.isoformat()}.json"


SNAP_LOCK = threading.Lock()


def load_snaps(d: date) -> list:
    p = snap_file(d)
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return []
    return []


def save_snap(snap: dict):
    d = now().date()
    with SNAP_LOCK:
        snaps = load_snaps(d)
        if snaps and snaps[-1].get("expiry") != snap["expiry"]:
            snaps = [s for s in snaps if s.get("expiry") == snap["expiry"]]
        if snaps and snap["ts"] - snaps[-1]["ts"] < 60:
            snaps[-1] = snap
        else:
            snaps.append(snap)
        snap_file(d).write_text(json.dumps(snaps), encoding="utf-8")
    return snaps


def fetch_chain(expiry: str):
    data = up_get("/v2/option/chain", {"instrument_key": NIFTY_KEY, "expiry_date": expiry}, timeout=60) or []
    rows, spot = [], None
    for d in data:
        spot = d.get("underlying_spot_price") or spot
        ce, pe = d.get("call_options") or {}, d.get("put_options") or {}
        cm, pm = ce.get("market_data") or {}, pe.get("market_data") or {}
        cg, pg = ce.get("option_greeks") or {}, pe.get("option_greeks") or {}
        rows.append({
            "k": d["strike_price"], "ce_key": ce.get("instrument_key"), "pe_key": pe.get("instrument_key"),
            "ce_oi": cm.get("oi") or 0, "ce_prev": cm.get("prev_oi") or 0, "ce_ltp": cm.get("ltp") or 0,
            "ce_close": cm.get("close_price") or 0, "ce_vol": cm.get("volume") or 0, "ce_iv": cg.get("iv") or 0,
            "pe_oi": pm.get("oi") or 0, "pe_prev": pm.get("prev_oi") or 0, "pe_ltp": pm.get("ltp") or 0,
            "pe_close": pm.get("close_price") or 0, "pe_vol": pm.get("volume") or 0, "pe_iv": pg.get("iv") or 0,
        })
    rows.sort(key=lambda r: r["k"])
    return rows, spot


def max_pain(rows) -> float:
    best, bk = None, None
    for r in rows:
        k = r["k"]
        pain = sum(max(k - x["k"], 0) * x["ce_oi"] + max(x["k"] - k, 0) * x["pe_oi"] for x in rows)
        if best is None or pain < best:
            best, bk = pain, k
    return bk


def oi_snapshot(rows, spot, expiry) -> dict:
    ce = sum(r["ce_oi"] for r in rows)
    pe = sum(r["pe_oi"] for r in rows)
    return {"ts": time.time(), "time": now().strftime("%H:%M"), "expiry": expiry, "spot": spot,
            "pcr": round(pe / ce, 3) if ce else None, "ce_total": ce, "pe_total": pe, "max_pain": max_pain(rows),
            "s": {str(int(r["k"])): [r["ce_oi"], r["pe_oi"], r["ce_ltp"], r["pe_ltp"]] for r in rows}}


def overlay_live_quotes(rows, spot):
    """The /option/chain endpoint is a snapshot that can trail the tick feed by a few seconds.
    Overwrite LTP + OI of strikes near spot with live market quotes and measure data freshness."""
    atm = round(spot / STEP) * STEP
    near = [r for r in rows if abs(r["k"] - atm) <= 20 * STEP]
    keys = [k for r in near for k in (r["ce_key"], r["pe_key"]) if k]
    q = quotes(keys + [NIFTY_KEY])
    ltp_fixed = oi_fixed = 0
    max_diff = 0.0
    for r in near:
        for side in ("ce", "pe"):
            lq = q.get(r[f"{side}_key"])
            if not lq:
                continue
            if lq.get("last_price") is not None:
                diff = abs(lq["last_price"] - r[f"{side}_ltp"])
                max_diff = max(max_diff, diff)
                if diff > 0:
                    ltp_fixed += 1
                r[f"{side}_ltp"] = lq["last_price"]
            if lq.get("oi") is not None and lq["oi"] != r[f"{side}_oi"]:
                oi_fixed += 1
                r[f"{side}_oi"] = lq["oi"]
    ages = []
    for r in near:
        if r["k"] == atm:
            for side in ("ce", "pe"):
                lt = (q.get(r[f"{side}_key"]) or {}).get("last_trade_time")
                if lt:
                    ages.append(time.time() - int(lt) / 1000)
    nq = q.get(NIFTY_KEY) or {}
    return {"strikes_checked": len(near), "ltp_corrected": ltp_fixed, "oi_corrected": oi_fixed,
            "max_ltp_diff": round(max_diff, 2), "atm_last_trade_age_s": round(min(ages), 1) if ages else None,
            "spot_live": nq.get("last_price")}


def refresh_oi():
    exps = expiries()
    expiry = exps[0]
    rows, spot = fetch_chain(expiry)
    if not rows:
        raise UpstoxError("Empty option chain returned by Upstox")
    try:
        verify = overlay_live_quotes(rows, spot)
        if verify.get("spot_live"):
            spot = verify["spot_live"]
    except Exception as e:
        verify = {"error": f"live-quote cross-check failed, using chain snapshot: {e}"}
    if market_open() and verify.get("atm_last_trade_age_s") is not None and verify["atm_last_trade_age_s"] > 120:
        verify["warning"] = f"ATM options last traded {verify['atm_last_trade_age_s']:.0f}s ago - Upstox feed may be delayed"
    snap = oi_snapshot(rows, spot, expiry)
    snaps = save_snap(snap) if market_open() or not load_snaps(now().date()) else load_snaps(now().date()) or [snap]
    return {"rows": rows, "spot": spot, "expiry": expiry, "next_expiry": exps[1] if len(exps) > 1 else None,
            "verify": verify,
            "fetched": now().isoformat(timespec="seconds"), "snap_ts": snap["ts"], "snaps_meta": [
                {k: s[k] for k in ("ts", "time", "spot", "pcr", "ce_total", "pe_total", "max_pain")} for s in snaps]}


def classify(oi_chg, px_chg, side):
    """Returns (label, bias) for an option strike's OI vs premium change."""
    if abs(oi_chg) < 1:
        return "No change", 0
    if oi_chg > 0 and px_chg <= 0:
        return ("Call writing" if side == "CE" else "Put writing"), (-1 if side == "CE" else 1)
    if oi_chg > 0 and px_chg > 0:
        return ("Call buying" if side == "CE" else "Put buying"), (1 if side == "CE" else -1)
    if oi_chg < 0 and px_chg > 0:
        return ("Call short-covering" if side == "CE" else "Put short-covering"), (1 if side == "CE" else -1)
    return ("Call unwinding" if side == "CE" else "Put unwinding"), (0 if side == "CE" else -1)


def build_oi(raw: dict, base_ts: float | None) -> dict:
    rows, spot, expiry = raw["rows"], raw["spot"], raw["expiry"]
    atm = round(spot / STEP) * STEP
    snaps = load_snaps(now().date())
    snaps = [s for s in snaps if s.get("expiry") == expiry]
    # choose "last shown" base snapshot
    prev = None
    older = [s for s in snaps if s["ts"] < raw["snap_ts"] - 30]
    if base_ts:
        cand = [s for s in older if s["ts"] <= base_ts + 1]
        prev = cand[-1] if cand else None
    if prev is None and older:
        prev = older[-1]
    first = snaps[0] if snaps else None

    def base_of(r, which):
        k = str(int(r["k"]))
        if which == "open":
            return r["ce_prev"], r["pe_prev"], r["ce_close"], r["pe_close"]
        if prev and k in prev["s"]:
            return tuple(prev["s"][k])
        return r["ce_oi"], r["pe_oi"], r["ce_ltp"], r["pe_ltp"]

    chain = []
    for r in rows:
        if abs(r["k"] - atm) > 20 * STEP:
            continue
        o = base_of(r, "open")
        l = base_of(r, "last")
        chain.append({**r,
                      "ce_open": o[0], "pe_open": o[1], "ce_last": l[0], "pe_last": l[1],
                      "ce_ltp_last": l[2], "pe_ltp_last": l[3]})

    ce_tot = sum(r["ce_oi"] for r in rows)
    pe_tot = sum(r["pe_oi"] for r in rows)
    ce_prev_tot = sum(r["ce_prev"] for r in rows)
    pe_prev_tot = sum(r["pe_prev"] for r in rows)
    pcr = pe_tot / ce_tot if ce_tot else None
    pcr_open = pe_prev_tot / ce_prev_tot if ce_prev_tot else None
    pcr_last = prev["pcr"] if prev else None
    mp = max_pain(rows)

    near = [r for r in chain if abs(r["k"] - atm) <= 10 * STEP]
    above = sorted([r for r in near if r["k"] >= spot], key=lambda r: -r["ce_oi"])
    below = sorted([r for r in near if r["k"] <= spot], key=lambda r: -r["pe_oi"])
    ce_walls = [{"k": r["k"], "oi": r["ce_oi"], "chg_day": r["ce_oi"] - r["ce_prev"], "chg_last": r["ce_oi"] - r["ce_last"]} for r in above[:3]]
    pe_walls = [{"k": r["k"], "oi": r["pe_oi"], "chg_day": r["pe_oi"] - r["pe_prev"], "chg_last": r["pe_oi"] - r["pe_last"]} for r in below[:3]]
    max_ce_all = max(chain, key=lambda r: r["ce_oi"]) if chain else None
    max_pe_all = max(chain, key=lambda r: r["pe_oi"]) if chain else None

    # writer activity (ATM +-5 strikes)
    def activity(which):
        out = []
        totals = {"ce_add": 0, "pe_add": 0}
        for r in chain:
            if abs(r["k"] - atm) > 5 * STEP:
                continue
            if which == "open":
                ce_d, pe_d = r["ce_oi"] - r["ce_open"], r["pe_oi"] - r["pe_open"]
                ce_p, pe_p = r["ce_ltp"] - r["ce_close"], r["pe_ltp"] - r["pe_close"]
            else:
                ce_d, pe_d = r["ce_oi"] - r["ce_last"], r["pe_oi"] - r["pe_last"]
                ce_p, pe_p = r["ce_ltp"] - r["ce_ltp_last"], r["pe_ltp"] - r["pe_ltp_last"]
            totals["ce_add"] += ce_d
            totals["pe_add"] += pe_d
            cl, cb = classify(ce_d, ce_p, "CE")
            pl, pb = classify(pe_d, pe_p, "PE")
            out.append({"k": r["k"], "ce_d": ce_d, "ce_p": round(ce_p, 2), "ce_lbl": cl, "ce_bias": cb,
                        "pe_d": pe_d, "pe_p": round(pe_p, 2), "pe_lbl": pl, "pe_bias": pb})
        return {"rows": out, **totals}

    # expected move from ATM straddle
    atm_row = next((r for r in rows if r["k"] == atm), None)
    straddle = (atm_row["ce_ltp"] + atm_row["pe_ltp"]) if atm_row else None
    atm_iv = ((atm_row["ce_iv"] + atm_row["pe_iv"]) / 2) if atm_row else None
    exp_dt = datetime.fromisoformat(expiry + "T15:30:00+05:30")
    days_left = max((exp_dt - now()).total_seconds() / 86400, 0)

    return {
        "fetched": raw["fetched"], "verify": raw.get("verify"), "expiry": expiry, "next_expiry": raw["next_expiry"], "days_left": round(days_left, 2),
        "spot": spot, "atm": atm, "step": STEP,
        "pcr": round(pcr, 3) if pcr else None, "pcr_open": round(pcr_open, 3) if pcr_open else None,
        "pcr_last": pcr_last, "last_time": prev["time"] if prev else None, "last_ts": prev["ts"] if prev else None,
        "snap_ts": raw["snap_ts"], "first_time": first["time"] if first else None,
        "ce_total": ce_tot, "pe_total": pe_tot, "ce_total_open": ce_prev_tot, "pe_total_open": pe_prev_tot,
        "max_pain": mp, "chain": chain, "ce_walls": ce_walls, "pe_walls": pe_walls,
        "max_ce": {"k": max_ce_all["k"], "oi": max_ce_all["ce_oi"]} if max_ce_all else None,
        "max_pe": {"k": max_pe_all["k"], "oi": max_pe_all["pe_oi"]} if max_pe_all else None,
        "activity_open": activity("open"), "activity_last": activity("last"),
        "straddle": round(straddle, 2) if straddle else None, "atm_iv": round(atm_iv, 2) if atm_iv else None,
        "timeline": raw["snaps_meta"],
        "walls": wall_view(chain, snaps, spot, raw["snap_ts"], lambda x: (lambda t: t.hour * 60 + t.minute)(datetime.fromtimestamp(x, IST))),
    }


def get_oi(force=False, base_ts=None):
    raw = CACHE.get("oi_raw", OI_TTL, refresh_oi, force)
    out = build_oi(raw, base_ts)
    out["_meta"] = CACHE.meta("oi_raw", max_age=OI_TTL + 120)
    return out


# ----------------------------------------------------------------------------- market
def ema(vals, n):
    out, k, e = [], 2 / (n + 1), None
    for v in vals:
        e = v if e is None else v * k + e * (1 - k)
        out.append(e)
    return out


def rsi(vals, n=14):
    if len(vals) <= n:
        return None
    gains = losses = 0.0
    for i in range(1, n + 1):
        d = vals[i] - vals[i - 1]
        gains += max(d, 0)
        losses += max(-d, 0)
    ag, al = gains / n, losses / n
    for i in range(n + 1, len(vals)):
        d = vals[i] - vals[i - 1]
        ag = (ag * (n - 1) + max(d, 0)) / n
        al = (al * (n - 1) + max(-d, 0)) / n
    return 100.0 if al == 0 else 100 - 100 / (1 + ag / al)


def atr(cs, n=14):
    trs = []
    for i, c in enumerate(cs):
        pc = cs[i - 1]["c"] if i else c["o"]
        trs.append(max(c["h"] - c["l"], abs(c["h"] - pc), abs(c["l"] - pc)))
    tail = trs[-n:] if trs else [1]
    return sum(tail) / len(tail)


def find_zones(cs, tf: str, spot: float, max_each=3):
    """Demand/supply zones: small 'base' candles followed by a strong impulsive candle.
    Zone is kept only while untouched by a close beyond it (fresh)."""
    if len(cs) < 20:
        return []
    a = atr(cs, 14 if tf == "15m" else 10)
    zones = []
    for i in range(2, len(cs)):
        c = cs[i]
        rng, body = c["h"] - c["l"], abs(c["c"] - c["o"])
        if rng < 1.4 * a or body < 0.55 * rng:
            continue
        base, j = [], i - 1
        while j >= 0 and len(base) < 3 and (cs[j]["h"] - cs[j]["l"]) <= 0.9 * a:
            base.append(cs[j])
            j -= 1
        if not base:
            base = [cs[i - 1]]
        bull = c["c"] > c["o"]
        if bull:
            lo = min(b["l"] for b in base)
            hi = max(max(b["o"], b["c"]) for b in base)
        else:
            lo = min(min(b["o"], b["c"]) for b in base)
            hi = max(b["h"] for b in base)
        if hi - lo < 8:
            mid = (hi + lo) / 2
            lo, hi = mid - 5, mid + 5
        if hi - lo > 1.6 * a:
            if bull:
                hi = lo + 1.6 * a
            else:
                lo = hi - 1.6 * a
        z = {"type": "demand" if bull else "supply", "lo": round(lo, 1), "hi": round(hi, 1), "tf": tf,
             "t": base[-1]["t"], "impulse": round(rng, 1), "tests": 0, "fresh": True}
        for k in range(i + 1, len(cs)):
            ck = cs[k]
            if bull:
                if ck["c"] < lo:
                    z["fresh"] = False
                    break
                if ck["l"] <= hi:
                    z["tests"] += 1
            else:
                if ck["c"] > hi:
                    z["fresh"] = False
                    break
                if ck["h"] >= lo:
                    z["tests"] += 1
        if z["fresh"] and z["tests"] <= 3:
            zones.append(z)
    # merge overlapping same-type zones
    zones.sort(key=lambda z: (z["type"], z["lo"]))
    merged = []
    for z in zones:
        if merged and merged[-1]["type"] == z["type"] and z["lo"] <= merged[-1]["hi"] + 5:
            m = merged[-1]
            m["lo"], m["hi"] = min(m["lo"], z["lo"]), max(m["hi"], z["hi"])
            m["t"] = min(m["t"], z["t"])
            m["tests"] = max(m["tests"], z["tests"])
        else:
            merged.append(dict(z))
    dem = sorted([z for z in merged if z["type"] == "demand" and z["lo"] < spot], key=lambda z: -z["hi"])[:max_each]
    sup = sorted([z for z in merged if z["type"] == "supply" and z["hi"] > spot], key=lambda z: z["lo"])[:max_each]
    for z in dem + sup:
        z["dist"] = round((z["lo"] - spot) if z["type"] == "supply" else (spot - z["hi"]), 1)
    return sup + dem


def pivots(h, l, c):
    p = (h + l + c) / 3
    bc = (h + l) / 2
    tc = 2 * p - bc
    return {"P": p, "TC": max(tc, bc), "BC": min(tc, bc), "R1": 2 * p - l, "S1": 2 * p - h,
            "R2": p + (h - l), "S2": p - (h - l), "R3": h + 2 * (p - l), "S3": l - 2 * (h - p),
            "width_pct": abs(tc - bc) / p * 100}


def level_ladder(spot, oi, piv, prev_day, today, prev_week, zones):
    pts = []

    def add(lo, hi, w, tag):
        pts.append({"lo": float(lo), "hi": float(hi), "w": w, "tag": tag})

    if oi:
        for i, wl in enumerate(oi["ce_walls"]):
            add(wl["k"], wl["k"], [3, 2, 1.2][i], f"CE wall {wl['k']:.0f} ({wl['oi']/1e5:.1f}L)")
        for i, wl in enumerate(oi["pe_walls"]):
            add(wl["k"], wl["k"], [3, 2, 1.2][i], f"PE wall {wl['k']:.0f} ({wl['oi']/1e5:.1f}L)")
        add(oi["max_pain"], oi["max_pain"], 1, f"Max pain {oi['max_pain']:.0f}")
    if prev_day:
        add(prev_day["h"], prev_day["h"], 1.5, "Prev day high")
        add(prev_day["l"], prev_day["l"], 1.5, "Prev day low")
        add(prev_day["c"], prev_day["c"], 0.8, "Prev close")
    if today:
        add(today["h"], today["h"], 1, "Today high")
        add(today["l"], today["l"], 1, "Today low")
    if prev_week:
        add(prev_week["h"], prev_week["h"], 1.5, "Prev week high")
        add(prev_week["l"], prev_week["l"], 1.5, "Prev week low")
    if piv:
        add(piv["BC"], piv["TC"], 1, "CPR (pivot zone)")
        for k in ("R1", "S1"):
            add(piv[k], piv[k], 1, f"Pivot {k}")
        for k in ("R2", "S2"):
            add(piv[k], piv[k], 0.6, f"Pivot {k}")
    for z in zones:
        add(z["lo"], z["hi"], 2.5 if z["tf"] == "1D" else 2, f"{'Demand' if z['type']=='demand' else 'Supply'} zone ({z['tf']})")
    r500 = round(spot / 500) * 500
    for k in (r500 - 500, r500, r500 + 500):
        add(k, k, 0.5, f"Round number {k}")
    pts = [p for p in pts if abs((p["lo"] + p["hi"]) / 2 - spot) <= spot * 0.03]
    pts.sort(key=lambda p: (p["lo"] + p["hi"]) / 2)
    clusters = []
    for p in pts:
        mid = (p["lo"] + p["hi"]) / 2
        if clusters and mid - clusters[-1]["hi"] <= 30 and (max(clusters[-1]["hi"], p["hi"]) - clusters[-1]["lo"]) <= 90:
            c = clusters[-1]
            c["lo"], c["hi"] = min(c["lo"], p["lo"]), max(c["hi"], p["hi"])
            c["w"] += p["w"]
            c["tags"].append(p["tag"])
        else:
            clusters.append({"lo": p["lo"], "hi": p["hi"], "w": p["w"], "tags": [p["tag"]]})
    for c in clusters:
        if c["hi"] - c["lo"] < 16:
            m = (c["hi"] + c["lo"]) / 2
            c["lo"], c["hi"] = m - 8, m + 8
        c["lo"], c["hi"] = round(c["lo"]), round(c["hi"])
        c["mid"] = round((c["lo"] + c["hi"]) / 2)
        c["stars"] = max(1, min(5, round(c["w"] / 1.4)))
        c["side"] = "battle" if c["lo"] <= spot <= c["hi"] else ("resistance" if c["lo"] > spot else "support")
        c["dist"] = round(c["lo"] - spot if c["side"] == "resistance" else spot - c["hi"] if c["side"] == "support" else 0)
    res = sorted([c for c in clusters if c["side"] == "resistance"], key=lambda c: c["lo"])
    sup = sorted([c for c in clusters if c["side"] == "support"], key=lambda c: -c["hi"])
    bat = [c for c in clusters if c["side"] == "battle"]

    def pick(lst):  # nearest 4, but always keep the strongest within range
        keep = lst[:4]
        strongest = max(lst, key=lambda c: c["w"]) if lst else None
        if strongest and strongest not in keep:
            keep = keep[:3] + [strongest]
        return keep

    res, sup = pick(res), pick(sup)
    for i, c in enumerate(res):
        c["label"] = f"R{i+1}"
    for i, c in enumerate(sup):
        c["label"] = f"S{i+1}"
    for c in bat:
        c["label"] = "NOW"
    return sorted(res + bat + sup, key=lambda c: -c["mid"])


def history_15m() -> list[dict]:
    """About 95 calendar days of finished 15-min candles (source of the 1H / 4H candles). One load per day."""
    d = now().date()

    def f():
        m, end = {}, d - timedelta(days=1)
        for _ in range(4):   # Upstox gives at most one month of 15-min candles per call
            for c in candles(NIFTY_KEY, "minutes", 15, end - timedelta(days=23), end):
                m[c["t"]] = c
            end -= timedelta(days=24)
        return [m[k] for k in sorted(m)]
    return CACHE.get(f"hist15:{d}", 12 * 3600, f)


def add_timeframes(out, ladder, zones, swings, days, spot):
    """Hold counts for every zone, and which of 1H / 4H / 1D agree with each ladder level.
    Display only: in a 468-day test (Jan-2025 to Dec-2026) neither the zones nor the hold counts beat random
    levels of the same width, so they must not raise the stars (stars decide which levels raise alerts)."""
    for z in zones:
        z["hold"] = hold_count(days, z["lo"], z["hi"], "resistance" if z["type"] == "supply" else "support")
    sw = []
    for z in swings:
        side = "resistance" if z["lo"] > spot else "support" if z["hi"] < spot else "battle"
        dist = z["lo"] - spot if side == "resistance" else spot - z["hi"] if side == "support" else 0
        if dist > spot * 0.03:
            continue
        # price inside the zone: count it the way the zone was made (highs = resistance, lows = support)
        hs = side if side != "battle" else "resistance" if z["kind"] == "H" else "support" if z["kind"] == "L" else None
        sw.append({**z, "side": side, "dist": round(dist, 1), "hold": hold_count(days, z["lo"], z["hi"], hs) if hs else None})
    out["swings"] = sorted(sw, key=lambda z: -z["hi"])
    for l in ladder:
        over = [z for z in zones + sw if z["lo"] <= l["hi"] and z["hi"] >= l["lo"]]
        tfs = {t for z in over for t in (z.get("tfs") or [z["tf"]])}
        l["tfs"] = [t for t in ("1D", "4H", "1H", "15m") if t in tfs]
        l["hold"] = hold_count(days, l["lo"], l["hi"], l["side"]) if l["side"] != "battle" else None


def build_market():
    errors = []
    t = now()
    out = {"fetched": t.isoformat(timespec="seconds"), "errors": errors}
    fut_key, fut_exp = None, None
    try:
        fut_key, fut_exp = nifty_future_key()
    except Exception as e:
        errors.append(f"futures key: {e}")
    n50 = []
    try:
        n50 = nifty50_list()
    except Exception as e:
        errors.append(f"nifty50 list: {e}")
    keys = [NIFTY_KEY, VIX_KEY, BANK_KEY] + ([fut_key] if fut_key else []) + [f"NSE_EQ|{s['isin']}" for s in n50]
    q = quotes(keys)          # if this fails (e.g. token expired) the whole refresh fails -> last good data is kept
    nq = q.get(NIFTY_KEY, {})
    spot = nq.get("last_price")
    if not spot:
        raise UpstoxError("Upstox returned no Nifty price")
    prev_close = (spot - nq.get("net_change", 0)) if spot else None
    out["nifty"] = {"ltp": spot, "chg": nq.get("net_change"), "prev_close": prev_close,
                    "pct": (nq.get("net_change", 0) / prev_close * 100) if prev_close else None, **(nq.get("ohlc") or {})}
    vq = q.get(VIX_KEY, {})
    vprev = (vq.get("last_price", 0) - vq.get("net_change", 0)) or None
    out["vix"] = {"ltp": vq.get("last_price"), "chg": vq.get("net_change"),
                  "pct": (vq.get("net_change", 0) / vprev * 100) if vprev else None}
    bq = q.get(BANK_KEY, {})
    bprev = (bq.get("last_price", 0) - bq.get("net_change", 0)) or None
    out["banknifty"] = {"ltp": bq.get("last_price"), "chg": bq.get("net_change"),
                        "pct": (bq.get("net_change", 0) / bprev * 100) if bprev else None, "expiry": bank_expiry()}

    # futures
    fq = q.get(fut_key, {}) if fut_key else {}
    fut = None
    if fq:
        depth = fq.get("depth") or {}
        bqty = sum(x.get("quantity", 0) for x in depth.get("buy", []))
        sqty = sum(x.get("quantity", 0) for x in depth.get("sell", []))
        fut = {"key": fut_key, "expiry": fut_exp, "ltp": fq.get("last_price"), "chg": fq.get("net_change"),
               "oi": fq.get("oi"), "vwap": fq.get("average_price"), "volume": fq.get("volume"),
               "tbq": fq.get("total_buy_quantity"), "tsq": fq.get("total_sell_quantity"),
               "depth_buy": bqty, "depth_sell": sqty, "ohlc": fq.get("ohlc")}
        try:
            fd = candles(fut_key, "days", 1, t.date() - timedelta(days=25), t.date())
            prior = [c for c in fd if c["t"][:10] < t.date().isoformat()]
            if prior:
                fut["prev_oi"] = prior[-1]["oi"]
                vols = [c["v"] for c in prior[-10:] if c["v"]]
                fut["avg_vol10"] = sum(vols) / len(vols) if vols else None
                fut["prev_close"] = prior[-1]["c"]
        except Exception as e:
            errors.append(f"futures history: {e}")
        try:   # today's 5-min futures candles with OI, for the "Nifty futures OI" tab in section 09
            fut["c5"] = [{"time": c["t"][11:16], "c": c["c"], "v": c["v"], "oi": c["oi"]}
                         for c in candles(fut_key, "minutes", 5, intraday=True)
                         if c.get("oi") and c["t"][11:16] <= "15:25"]   # drop post-close bars
        except Exception as e:
            fut["c5"] = []
            errors.append(f"futures intraday OI: {e}")
    out["fut"] = fut

    # candles
    c5, c15, daily = [], [], []
    try:
        c5 = candles(NIFTY_KEY, "minutes", 5, intraday=True)
    except Exception as e:
        errors.append(f"5m candles: {e}")
    try:
        hist15 = candles(NIFTY_KEY, "minutes", 15, t.date() - timedelta(days=12), t.date() - timedelta(days=1))
        today15 = candles(NIFTY_KEY, "minutes", 15, intraday=True)
        c15 = hist15 + [c for c in today15 if c["t"] > (hist15[-1]["t"] if hist15 else "")]
    except Exception as e:
        errors.append(f"15m candles: {e}")
    try:
        daily = candles(NIFTY_KEY, "days", 1, t.date() - timedelta(days=120), t.date())
    except Exception as e:
        errors.append(f"daily candles: {e}")
    today_s = t.date().isoformat()
    prior_days = [d for d in daily if d["t"][:10] < today_s]
    prev_day = prior_days[-1] if prior_days else None
    today = None
    if nq.get("ohlc") and spot:
        today = {"o": nq["ohlc"]["open"], "h": nq["ohlc"]["high"], "l": nq["ohlc"]["low"], "c": spot}
    # previous calendar week
    prev_week = None
    if prior_days:
        monday = t.date() - timedelta(days=t.weekday())
        pw = [d for d in prior_days if monday - timedelta(days=7) <= date.fromisoformat(d["t"][:10]) < monday]
        if pw:
            prev_week = {"h": max(d["h"] for d in pw), "l": min(d["l"] for d in pw)}
    piv = pivots(prev_day["h"], prev_day["l"], prev_day["c"]) if prev_day else None
    piv_next = pivots(today["h"], today["l"], today["c"]) if today else None
    monday = t.date() - timedelta(days=t.weekday())
    tw = [d for d in prior_days if date.fromisoformat(d["t"][:10]) >= monday] + ([today] if today else [])
    this_week = {"h": max(d["h"] for d in tw), "l": min(d["l"] for d in tw)} if tw else None
    out.update({"prev_day": prev_day, "today": today, "prev_week": prev_week, "this_week": this_week,
                "pivots": piv, "pivots_next": piv_next, "weekday": t.weekday(), "minutes": t.hour * 60 + t.minute})
    # chart candles: last 3 sessions of 15m
    sessions = sorted({c["t"][:10] for c in c15})
    out["c15"] = [c for c in c15 if c["t"][:10] in sessions[-3:]]
    out["c5"] = c5
    out["daily"] = daily[-60:]

    # momentum
    mom = {}
    if c15:
        closes = [c["c"] for c in c15]
        e20, e50 = ema(closes, 20), ema(closes, 50)
        mom.update({"rsi15": rsi(closes), "ema20": e20[-1], "ema50": e50[-1], "atr15": atr(c15)})
    if c5:
        mom["rsi5"] = rsi([c["c"] for c in c5]) if len(c5) > 15 else None
        first3 = c5[:3]
        mom["or_high"] = max(c["h"] for c in first3)
        mom["or_low"] = min(c["l"] for c in first3)
        last6 = c5[-6:]
        mom["last30_chg"] = last6[-1]["c"] - last6[0]["o"]
    if len(prior_days) >= 14:
        mom["atr_daily"] = atr(prior_days[-15:], 14)
    if fut:
        mom["vwap"] = fut.get("vwap")
        mom["fut_ltp"] = fut.get("ltp")
    out["momentum"] = mom

    # zones
    zones = []
    if spot:
        try:
            zones += find_zones(c15, "15m", spot, 3)
        except Exception as e:
            errors.append(f"zones15: {e}")
        try:
            zones += find_zones(prior_days[-60:] + ([{"t": today_s, **today}] if today else []), "1D", spot, 2)
        except Exception as e:
            errors.append(f"zonesD: {e}")
    mtf, swings = [], []
    closed_days = prior_days + ([{"t": today_s, **today}] if today and t.hour * 60 + t.minute >= 930 and t.weekday() < 5 else [])
    if spot:
        try:
            h15 = history_15m()
            h15 = h15 + [c for c in c15 if not h15 or c["t"] > h15[-1]["t"]]
            h1, h4 = aggregate(h15, 60), aggregate(h15, 240)
            mtf = find_zones(h4, "4H", spot, 2) + find_zones(h1, "1H", spot, 2)
            swings = swing_zones(h1, h4, closed_days[-60:], spot)
        except Exception as e:
            errors.append(f"1H/4H zones: {e}")
    out["zones"] = zones + mtf
    oi = None
    try:
        oi = get_oi()
    except Exception as e:
        errors.append(f"oi for ladder: {e}")
    out["ladder"] = level_ladder(spot, oi, piv, prev_day, today, prev_week, zones) if spot else []
    add_timeframes(out, out["ladder"], out["zones"], swings, closed_days, spot)

    # stocks
    w = weights()
    stocks = []
    for s in n50:
        sq = q.get(f"NSE_EQ|{s['isin']}")
        if not sq:
            continue
        ltp, ch = sq.get("last_price"), sq.get("net_change") or 0
        pc = ltp - ch if ltp else None
        pct = ch / pc * 100 if pc else 0
        wt = w.get(s["symbol"], 0.6)
        stocks.append({"sym": s["symbol"], "name": s["name"], "ind": s["industry"], "ltp": ltp, "pct": round(pct, 2),
                       "w": wt, "vol": sq.get("volume"), "high": (sq.get("ohlc") or {}).get("high"),
                       "low": (sq.get("ohlc") or {}).get("low")})
    tw = sum(s["w"] for s in stocks) or 1
    for s in stocks:
        s["w"] = round(s["w"] / tw * 100, 2)
        s["pts"] = round(s["w"] / 100 * s["pct"] / 100 * (prev_close or 0), 1)
    out["stocks"] = sorted(stocks, key=lambda s: -abs(s["pts"]))

    # sectors + breadth from NSE
    try:
        ai = NSE_API.get("/api/allIndices")
        want = ["NIFTY 50", "NIFTY BANK", "NIFTY FIN SERVICE", "NIFTY IT", "NIFTY AUTO", "NIFTY FMCG", "NIFTY PHARMA",
                "NIFTY METAL", "NIFTY ENERGY", "NIFTY REALTY", "NIFTY PSU BANK", "NIFTY PVT BANK", "NIFTY MEDIA",
                "NIFTY OIL & GAS", "NIFTY HEALTHCARE INDEX", "NIFTY CONSUMER DURABLES", "NIFTY MIDCAP 100", "NIFTY SMALLCAP 100"]
        idx = {d["indexSymbol"]: d for d in ai.get("data", [])}
        vx = idx.get("INDIA VIX")
        if vx and vx.get("last") and not out["vix"].get("ltp"):   # Upstox is live; NSE only as fallback
            out["vix"] = {"ltp": vx["last"], "chg": vx.get("variation"), "pct": vx.get("percentChange"), "src": "NSE"}
        # NSE web data is published with a lag - record it so the page can show it
        try:
            nse_t = datetime.strptime(ai.get("timestamp", ""), "%d-%b-%Y %H:%M").replace(tzinfo=IST)
            out["nse_asof"] = nse_t.strftime("%H:%M")
            out["nse_lag_min"] = round((t - nse_t).total_seconds() / 60, 1)
        except Exception:
            pass
        nice = {"NIFTY 50": "Nifty 50", "NIFTY BANK": "Bank Nifty", "NIFTY FIN SERVICE": "Fin Services", "NIFTY IT": "IT",
                "NIFTY AUTO": "Auto", "NIFTY FMCG": "FMCG", "NIFTY PHARMA": "Pharma", "NIFTY METAL": "Metal",
                "NIFTY ENERGY": "Energy", "NIFTY REALTY": "Realty", "NIFTY PSU BANK": "PSU Bank", "NIFTY PVT BANK": "Pvt Bank",
                "NIFTY MEDIA": "Media", "NIFTY OIL & GAS": "Oil & Gas", "NIFTY HEALTHCARE INDEX": "Healthcare",
                "NIFTY CONSUMER DURABLES": "Cons. Durables", "NIFTY MIDCAP 100": "Midcap 100", "NIFTY SMALLCAP 100": "Smallcap 100"}
        out["sectors"] = [{"name": nice.get(n, n), "sym": n,
                           "last": idx[n].get("last"), "pct": idx[n].get("percentChange"),
                           "adv": idx[n].get("advances"), "dec": idx[n].get("declines"), "pe": idx[n].get("pe")}
                          for n in want if n in idx]
        out["breadth_all"] = {"adv": ai.get("advances"), "dec": ai.get("declines"), "unch": ai.get("unchanged")}
        n = idx.get("NIFTY 50", {})
        out["breadth_n50"] = {"adv": n.get("advances"), "dec": n.get("declines"), "pe": n.get("pe"), "pb": n.get("pb"),
                              "year_high": n.get("yearHigh"), "year_low": n.get("yearLow")}
    except Exception as e:
        errors.append(f"NSE indices: {e}")
    try:
        out["fiidii"] = NSE_API.get("/api/fiidiiTradeReact")
    except Exception as e:
        errors.append(f"FII/DII: {e}")
    return out


def get_market(force=False):
    out = dict(CACHE.get("market", MARKET_TTL, build_market, force))
    out["_meta"] = CACHE.meta("market", max_age=MARKET_TTL + 180)
    return out


def build_live():
    """Light, fast price strip (one Upstox call). Also proves the token works and the feed is ticking."""
    keys = [NIFTY_KEY, BANK_KEY, VIX_KEY]
    try:
        fk, fexp = nifty_future_key()
        keys.append(fk)
    except Exception:
        fk = None
    q = quotes(keys)

    def pack(k):
        v = q.get(k) or {}
        ltp, ch = v.get("last_price"), v.get("net_change") or 0
        prev = (ltp - ch) if ltp is not None else None
        lt = v.get("last_trade_time")
        return {"ltp": ltp, "chg": ch, "pct": (ch / prev * 100) if prev else None, "ohlc": v.get("ohlc"),
                "tick_age_s": round(time.time() - int(lt) / 1000, 1) if lt else None}

    out = {"fetched": now().isoformat(timespec="seconds"), "nifty": pack(NIFTY_KEY), "banknifty": {**pack(BANK_KEY), "expiry": bank_expiry()},
           "vix": pack(VIX_KEY), "fut": pack(fk) if fk else None, "market_open": market_open()}
    age = out["nifty"]["tick_age_s"]
    out["feed_ok"] = not (market_open() and (age is None or age > 90))
    return out


def get_live(force=False):
    out = dict(CACHE.get("live", 10, build_live, force))
    out["_meta"] = CACHE.meta("live", max_age=120)
    return out


# ----------------------------------------------------------------------------- news & global
NEWS_KEYWORDS = {
    3: ["rbi", "repo", "fed ", "fomc", "powell", "rate hike", "rate cut", "inflation", "cpi", "gdp", "tariff", "war",
        "crash", "plunge", "surge", "recession", "budget", "sebi", "fii", "fpi", "crude", "opec", "gift nifty", "rupee"],
    2: ["nifty", "sensex", "wall street", "nasdaq", "s&p", "dow", "treasury", "yield", "dollar", "bank nifty", "results",
        "earnings", "q3", "outflow", "inflow", "rally", "selloff", "sell-off", "china", "geopolit", "sanction"],
    1: ["market", "stocks", "shares", "reliance", "hdfc", "icici", "infosys", "tcs", "airtel", "expiry", "options"],
}


LAST_FEED: dict = {}   # last good result per news feed, reused if a feed is rate-limited


def score_title(t: str) -> int:
    tl = " " + t.lower() + " "
    return sum(w for w, kws in NEWS_KEYWORDS.items() for k in kws if k in tl)


def rss(url: str, limit=12, max_age_h=36) -> list[dict]:
    r = requests.get(url, headers=UA, timeout=15)
    body = r.content.lstrip()
    if not body.startswith(b"<?xml") and not body.startswith(b"<rss"):
        raise RuntimeError(f"feed returned a non-RSS page (HTTP {r.status_code}, possibly rate-limited)")
    body = re.sub(rb"[\x00-\x08\x0b\x0c\x0e-\x1f]", b"", body)              # strip illegal XML control chars
    body = re.sub(rb"&(?!(?:[a-zA-Z]+|#[0-9]+|#x[0-9a-fA-F]+);)", b"&amp;", body)   # escape stray '&'
    root = ET.fromstring(body)
    out = []
    cutoff = now() - timedelta(hours=max_age_h)
    for it in root.iter("item"):
        title = (it.findtext("title") or "").strip()
        link = (it.findtext("link") or "").strip()
        src = it.find("source")
        source = src.text.strip() if src is not None and src.text else ""
        if not source and " - " in title:
            pass
        if " - " in title and "news.google" in url:
            title, source = title.rsplit(" - ", 1)
        pub = it.findtext("pubDate")
        try:
            dt = parsedate_to_datetime(pub).astimezone(IST) if pub else None
        except Exception:
            dt = None
        if dt and dt < cutoff:
            continue
        out.append({"title": title, "link": link, "source": source or urlparse(url).netloc.replace("www.", ""),
                    "ts": dt.timestamp() if dt else 0, "time": dt.strftime("%d-%b %H:%M") if dt else "",
                    "score": score_title(title)})
        if len(out) >= limit:
            break
    return out


def gnews(q: str, limit=10, max_age_h=36):
    return rss("https://news.google.com/rss/search?q=" + quote(q) + "&hl=en-IN&gl=IN&ceid=IN:en", limit, max_age_h)


YAHOO = [("^GSPC", "S&P 500", "us"), ("^IXIC", "Nasdaq", "us"), ("^DJI", "Dow Jones", "us"), ("^VIX", "US VIX", "us"),
         ("^TNX", "US 10Y yield", "rates"), ("DX-Y.NYB", "Dollar index", "fx"), ("INR=X", "USD/INR", "fx"),
         ("BZ=F", "Brent crude", "cmdty"), ("GC=F", "Gold", "cmdty"), ("^N225", "Nikkei", "asia"),
         ("^HSI", "Hang Seng", "asia"), ("^KS11", "KOSPI", "asia")]


def yahoo(sym):
    r = requests.get(f"https://query1.finance.yahoo.com/v8/finance/chart/{quote(sym)}?range=5d&interval=1d", headers=UA, timeout=15)
    res = r.json()["chart"]["result"][0]
    meta = res["meta"]
    closes = [c for c in (res.get("indicators", {}).get("quote", [{}])[0].get("close") or []) if c is not None]
    last = meta.get("regularMarketPrice") or (closes[-1] if closes else None)
    ts = res.get("timestamp") or []
    prev = None
    if closes:
        # previous completed session close
        last_bar_day = datetime.fromtimestamp(ts[-1], timezone.utc).date() if ts else None
        mkt_day = datetime.fromtimestamp(meta.get("regularMarketTime", 0), timezone.utc).date()
        prev = closes[-2] if len(closes) >= 2 and last_bar_day == mkt_day else closes[-1]
    pct = (last - prev) / prev * 100 if last and prev else None
    return {"last": last, "prev": prev, "pct": pct,
            "time": datetime.fromtimestamp(meta.get("regularMarketTime", 0), IST).strftime("%d-%b %H:%M")}


def build_news():
    t = now()
    errors = []
    out = {"fetched": t.isoformat(timespec="seconds"), "errors": errors}
    # events
    try:
        ev = json.loads((BASE / "events.json").read_text(encoding="utf-8")).get("events", [])
    except Exception as e:
        ev = []
        errors.append(f"events.json: {e}")
    try:
        for e in expiries()[:3]:
            ev.append({"date": e, "time_ist": "15:30", "title": "Nifty weekly options expiry", "impact": "medium",
                       "region": "India", "note": "Expiry day: OI walls pin price, premiums decay fast after 1 PM.", "auto": True})
    except Exception:
        pass
    today_s = t.date().isoformat()
    ev.sort(key=lambda e: e["date"])
    out["events_upcoming"] = [e for e in ev if e["date"] >= today_s][:10]
    out["events_recent"] = [e for e in ev if today_s > e["date"] >= (t.date() - timedelta(days=7)).isoformat()]

    feeds = {
        "india": [lambda: rss("https://economictimes.indiatimes.com/markets/rssfeeds/1977021501.cms", 15),
                  lambda: gnews("Nifty Sensex stock market when:1d", 12)],
        "rbi": [lambda: gnews("RBI OR \"repo rate\" OR \"India inflation\" OR \"India GDP\" when:2d", 10, 60)],
        "global": [lambda: gnews("Wall Street stocks close when:1d", 8),
                   lambda: gnews("\"Federal Reserve\" OR FOMC OR Powell OR \"US inflation\" OR \"Treasury yields\" when:2d", 10, 60),
                   lambda: gnews("crude oil prices OR dollar index OR tariffs when:1d", 6)],
        "gift": [lambda: gnews("\"GIFT Nifty\" when:1d", 6, 20)],
    }
    jobs = {(cat, i): fn for cat, fns in feeds.items() for i, fn in enumerate(fns)}
    with ThreadPoolExecutor(8) as ex:
        futs = {k: ex.submit(fn) for k, fn in jobs.items()}
        glob = {s: ex.submit(yahoo, s) for s, _, _ in YAHOO}
        res = {}
        for k, f in futs.items():
            try:
                res[k] = f.result()
                LAST_FEED[k] = res[k]
            except Exception as e:
                res[k] = LAST_FEED.get(k, [])
                errors.append(f"news {k[0]}: {e}" + (" - showing earlier headlines" if res[k] else ""))
        gq = []
        for s, name, grp in YAHOO:
            try:
                gq.append({"sym": s, "name": name, "grp": grp, **glob[s].result()})
            except Exception as e:
                errors.append(f"yahoo {s}: {e}")
    out["global"] = gq

    def dedup(items):
        seen, keep = set(), []
        for it in sorted(items, key=lambda x: -x["ts"]):
            key = re.sub(r"[^a-z0-9]", "", it["title"].lower())[:55]
            if key in seen:
                continue
            seen.add(key)
            keep.append(it)
        return keep

    cats = {}
    for cat in feeds:
        cats[cat] = dedup([x for (c, _), v in res.items() if c == cat for x in v])
    out["news"] = cats
    allitems = dedup([x for c in ("india", "rbi", "global") for x in cats[c]])
    recent = [x for x in allitems if x["ts"] >= (t - timedelta(hours=18)).timestamp()] or allitems
    out["highlights"] = sorted(recent, key=lambda x: (-x["score"], -x["ts"]))[:5]
    out["gift"] = cats.get("gift", [])[:2]

    # stock-specific news for the biggest Nifty movers
    try:
        m = CACHE.store.get("market", (0, None))[1]
        movers = (m or {}).get("stocks", [])[:4] if m else []
        sn = []
        with ThreadPoolExecutor(4) as ex:
            fs = {s["sym"]: (s, ex.submit(gnews, f"\"{s['name'].replace(' Ltd.', '').replace(' Limited', '')}\" share when:1d", 3, 30))
                  for s in movers}
            for sym, (s, f) in fs.items():
                try:
                    items = f.result()
                except Exception:
                    items = []
                sn.append({"sym": sym, "pct": s["pct"], "pts": s["pts"], "items": items[:2]})
        out["stock_news"] = sn
    except Exception as e:
        errors.append(f"stock news: {e}")
    return out


def get_news(force=False):
    out = dict(CACHE.get("news", NEWS_TTL, build_news, force))
    out["_meta"] = CACHE.meta("news", max_age=NEWS_TTL + 600)
    return out


# ----------------------------------------------------------------------------- background monitor + alerts
ENGINE = AlertEngine(DATA, BASE / "alert_settings.json", IST, now)
EVENTS = Events(BASE / "events.json", IST, now)


EVENT_SYMS = [("^TNX", "US 10-yr yield"), ("ES=F", "S&P 500 futures"), ("NQ=F", "Nasdaq futures"), ("INR=X", "USD/INR")]


def _yahoo_since(sym: str, at_ts: float):
    """(price at the event, latest price, latest ts) from Yahoo 5-min bars."""
    r = requests.get(f"https://query1.finance.yahoo.com/v8/finance/chart/{quote(sym)}",
                     params={"interval": "5m", "range": "5d"}, headers=UA, timeout=10)
    res = r.json()["chart"]["result"][0]
    pts = [(t, c) for t, c in zip(res.get("timestamp") or [], res["indicators"]["quote"][0]["close"]) if c is not None]
    before = [p for p in pts if p[0] <= at_ts]
    if not before or not pts or pts[-1][0] <= at_ts:
        return None
    return before[-1][1], pts[-1][1], pts[-1][0]


def event_auto(x) -> dict:
    """What the market did after an event + the latest headlines. Cached 5 min per event."""
    def build():
        at_ts = x["at"].timestamp()
        out = {"lines": [], "news": []}
        errs = []
        if x["pb"].get("metric") == "bank":   # RBI-type: Indian market reacts live
            try:
                for key, name, fld in ((BANK_KEY, "Bank Nifty", "bank_pct"), (NIFTY_KEY, "Nifty", "nifty_pct")):
                    cs = [c for c in candles(key, "minutes", 1, intraday=True)
                          if datetime.fromisoformat(c["t"]).timestamp() >= at_ts - 60]
                    if cs:
                        p = (cs[-1]["c"] / cs[0]["o"] - 1) * 100
                        out[fld] = p
                        out["lines"].append(f"{name} {cs[0]['o']:,.0f} → {cs[-1]['c']:,.0f} ({p:+.2f}%)")
            except Exception as e:
                errs.append(f"Upstox: {e}")
        else:
            with ThreadPoolExecutor(4) as ex:
                res = dict(zip([s for s, _ in EVENT_SYMS], ex.map(lambda s: _safe(_yahoo_since, s, at_ts), [s for s, _ in EVENT_SYMS])))
            for sym, name in EVENT_SYMS:
                r = res.get(sym)
                if not r:
                    continue
                p0, p1, t1 = r
                age = f" (as of {datetime.fromtimestamp(t1, IST).strftime('%H:%M')})"
                if sym == "^TNX":
                    bp = (p1 - p0) * 100
                    out["us10y_bp"] = bp
                    out["lines"].append(f"{name} {p0:.2f}% → {p1:.2f}% ({bp:+.0f} bp){age}")
                else:
                    p = (p1 / p0 - 1) * 100
                    if sym == "ES=F":
                        out["es_pct"] = p
                    tag = " (rupee weaker)" if sym == "INR=X" and p > 0.1 else " (rupee stronger)" if sym == "INR=X" and p < -0.1 else ""
                    out["lines"].append(f"{name} {p:+.2f}%{tag}{age}")
            if not out["lines"]:
                errs.append("Yahoo: no data after the event yet")
        q = x["e"].get("news_q")
        if q:
            try:
                items = [n for n in gnews(q + " when:1d", 12, 30) if n["ts"] >= at_ts - 1800]
                items.sort(key=lambda n: (-n["score"], -n["ts"]))
                out["news"] = [{"t": n["title"], "s": n["source"], "time": n["time"], "link": n["link"]} for n in items[:3]]
            except Exception as e:
                errs.append(f"News: {e}")
        if errs:
            out["err"] = "; ".join(errs)
        return out
    return CACHE.get("evout:" + x["id"], 300, build)


def _safe(fn, *a):
    try:
        return fn(*a)
    except Exception:
        return None


def event_alerts():
    """(1) the session before a high-impact event; (2) once its outcome can be read from the market."""
    for x in EVENTS.alert_due():
        e, pb = x["e"], x["pb"]
        if x["phase"] == "before":
            exp = e.get("expected") or []
            exp = exp if isinstance(exp, list) else [exp]
            ENGINE.add("warning", "event", x["key"],
                       f"SCHEDULED EVENT {x['at'].strftime('%a %H:%M')}: {e['title']}",
                       " · ".join(exp[:2]) or (e.get("note") or ""),
                       " · ".join((pb.get("timing") or [])[:2]) or "Surprise vs expectations decides the direction.",
                       "Gap risk for positions carried overnight; see the Scheduled events card for past impact.",
                       cooldown_min=24 * 60)
        else:
            g = EVENTS.gauge(x, event_auto(x))
            if g["read"] == "unknown":
                continue
            secs = {s["h"].split(" ")[0]: s for s in g["sections"]}
            mk = " · ".join((secs.get("Market") or {}).get("b", [])[:3])
            imp = (secs.get("Impact") or {}).get("b", [])
            ENGINE.add("critical" if g["read"] in ("hawk", "dove") else "warning", "eventout", x["key"],
                       f"EVENT OUT: {g['state']}", mk or (secs.get("Read") or {}).get("b", [""])[0],
                       " · ".join(imp[:2]), " · ".join(imp[2:]) or "See the Early warnings card.", cooldown_min=24 * 60,
                       d={"dove": 1, "hawk": -1}.get(g["read"], 0))


def buildup_py(f):
    if not f or not f.get("prev_oi") or not f.get("ltp"):
        return None
    dp = f["ltp"] - (f.get("prev_close") or (f["ltp"] - (f.get("chg") or 0)))
    pct_oi = (f["oi"] - f["prev_oi"]) / f["prev_oi"] * 100
    if abs(pct_oi) < 0.3:
        return "No major change"
    if dp > 0:
        return "Long build-up" if pct_oi > 0 else "Short covering"
    return "Short build-up" if pct_oi > 0 else "Long unwinding"


def heavyweights(n=10):
    w = weights()
    top = sorted(nifty50_list(), key=lambda s: -w.get(s["symbol"], 0))[:n]
    return {f"NSE_EQ|{s['isin']}": s["symbol"] for s in top}, {s["symbol"]: w.get(s["symbol"], 0.6) for s in top}


def near_option_keys(n=8) -> dict:
    """strike (str) -> (ce_key, pe_key) for ATM ± n strikes of the current chain (no extra API call)."""
    hit = CACHE.store.get("oi_raw")
    if not hit:
        return {}
    raw = hit[1]
    spot = raw.get("spot") or 0
    atm = round(spot / STEP) * STEP
    return {str(int(r["k"])): (r.get("ce_key"), r.get("pe_key")) for r in raw.get("rows", []) if abs(r["k"] - atm) <= n * STEP}


def seed_early_history():
    """Backfill the last hour of 1-minute history from Upstox intraday candles (option OI, futures price + volume,
    Bank Nifty, VIX), so the early-warning gauges work immediately after a server start - no 30-min wait."""
    from concurrent.futures import ThreadPoolExecutor
    if not near_option_keys():
        CACHE.get("oi_raw", OI_TTL, refresh_oi)
    okeys = near_option_keys()
    fk = nifty_future_key()[0]
    base = {"nifty": NIFTY_KEY, "bank": BANK_KEY, "vix": VIX_KEY, "fut": fk}
    jobs = {**base, **{f"{k}|{side}": key for k, pair in okeys.items() for side, key in zip(("ce", "pe"), pair) if key}}
    with ThreadPoolExecutor(max_workers=6) as ex:
        res = dict(zip(jobs, ex.map(lambda key: candles(key, "minutes", 1, intraday=True), jobs.values())))
    by = {name: {x["t"]: x for x in cs} for name, cs in res.items()}
    mins = sorted(by["nifty"])
    # futures volume: candle sums + offset so it lines up with the live quote's day volume
    fq = quotes([fk]).get(fk) or {}
    cum, fut_cum = 0, {}
    for t in sorted(by["fut"]):
        cum += by["fut"][t]["v"] or 0
        fut_cum[t] = cum
    off = (fq.get("volume") or cum) - cum
    rows = []
    for t in mins[-61:]:
        ts = datetime.fromisoformat(t).timestamp() + 60
        opt = {}
        for k in okeys:
            ce, pe = by.get(f"{k}|ce", {}).get(t), by.get(f"{k}|pe", {}).get(t)
            if ce and pe:
                opt[k] = (ce["oi"], pe["oi"])
        f = by["fut"].get(t)
        rows.append((ts, by["nifty"][t]["c"], (by["bank"].get(t) or {}).get("c"), (by["vix"].get(t) or {}).get("c"),
                     f["c"] if f else None, fut_cum[t] + off if t in fut_cum else None, opt))
    ENGINE.seed(rows)
    print(f"[{now().strftime('%H:%M:%S')}] early-warning history backfilled: {len(rows)} min, {len(okeys)} strikes")


GLOBAL_SYMS = ["ES=F", "NQ=F", "^STOXX50E", "INR=X"]


def global_intraday() -> dict:
    """sym -> [(ts, price)] 1-minute closes for today (Yahoo chart API). Feeds the 'global cues' early warning."""
    out = {}
    for sym in GLOBAL_SYMS:
        try:
            r = requests.get(f"https://query1.finance.yahoo.com/v8/finance/chart/{quote(sym)}",
                             params={"interval": "1m", "range": "1d"}, headers=UA, timeout=8)
            res = r.json()["chart"]["result"][0]
            cl = res["indicators"]["quote"][0]["close"]
            out[sym] = [(t, c) for t, c in zip(res.get("timestamp") or [], cl) if c is not None][-90:]
        except Exception:
            pass
    return out


def monitor_loop():
    """Market hours: every 30 s live-price alert checks; at every 5-min mark refresh OI + market
    (zones, ladder, candles) and run the candle-close / OI alert checks."""
    last_slot = None
    last_global = 0.0
    while True:
        try:
            if market_open():
                t = now()
                slot = (t.hour * 60 + t.minute) // 5
                if slot != last_slot:
                    last_slot = slot
                    CACHE.get("oi_raw", OI_TTL, refresh_oi, force=True)
                    m = CACHE.get("market", MARKET_TTL, build_market, force=True)
                    oi = get_oi()
                    snaps = [s for s in load_snaps(t.date()) if s.get("expiry") == oi["expiry"]]
                    try:
                        fut_c5 = candles(nifty_future_key()[0], "minutes", 5, intraday=True)
                    except Exception as e:
                        fut_c5 = None
                        print(f"[{now().strftime('%H:%M:%S')}] futures candles failed: {e}")
                    ENGINE.tick_5min(oi, m, snaps, buildup_py(m.get("fut")), fut_c5)
                if ENGINE.seeded_day != t.date().isoformat() and t.hour * 60 + t.minute >= 9 * 60 + 17:
                    try:
                        seed_early_history()
                    except Exception as e:
                        ENGINE.seeded_day = t.date().isoformat()   # don't retry every 30 s; live data fills in anyway
                        print(f"[{now().strftime('%H:%M:%S')}] history backfill failed (gauges will fill from live data): {e}")
                try:
                    event_alerts()
                except Exception as e:
                    print(f"[{now().strftime('%H:%M:%S')}] event alert failed: {e}")
                hk, hw = heavyweights()
                fk = nifty_future_key()[0]
                opt_keys = near_option_keys()          # strike -> (ce_key, pe_key), ATM ± 8 strikes
                okeys = [x for pair in opt_keys.values() for x in pair if x]
                q = quotes([NIFTY_KEY, VIX_KEY, BANK_KEY, fk] + list(hk) + okeys)
                vq = q.get(VIX_KEY) or {}
                vprev = (vq.get("last_price") or 0) - (vq.get("net_change") or 0)
                vix_pct = (vq.get("net_change") or 0) / vprev * 100 if vprev else None
                fq = q.get(fk) or {}
                opt = {}
                for k, (ck, pk) in opt_keys.items():
                    co, po = (q.get(ck) or {}).get("oi"), (q.get(pk) or {}).get("oi")
                    if co is not None and po is not None:
                        opt[k] = (co, po)
                ENGINE.tick_price((q.get(NIFTY_KEY) or {}).get("last_price"), vix_pct,
                                  {hk[k]: q[k]["last_price"] for k in hk if k in q and q[k].get("last_price")}, hw,
                                  {"ltp": fq.get("last_price"), "vol": fq.get("volume")},
                                  {"opt": opt, "bank": (q.get(BANK_KEY) or {}).get("last_price"), "vix": vq.get("last_price")})
                if time.time() - last_global >= 120:
                    last_global = time.time()
                    try:
                        ENGINE.set_global(global_intraday())
                    except Exception as e:
                        print(f"[{now().strftime('%H:%M:%S')}] global cues failed: {e}")
        except Exception as e:
            print(f"[{now().strftime('%H:%M:%S')}] monitor/alerts error: {e}")
        time.sleep(30 - time.time() % 30 + 6)   # wakes at :06 and :36 so fresh 5-min candles exist


# ----------------------------------------------------------------------------- order flow (Nifty futures)
FLOW = Recorder(DATA / "orderflow", "NIFTY_FUT",
                lambda: nifty_future_key()[0], NIFTY_KEY, read_token, now, market_open)


def get_flow() -> dict:
    """Recorder state plus the trades done at the levels price has visited in the last 30 minutes."""
    hit = CACHE.store.get("market")
    zones = []
    if hit:
        m = hit[1]
        o = (m.get("today") or {}).get("o") or m["nifty"]["ltp"]
        for z in m.get("ladder", []) + m.get("swings", []):
            if any(z["lo"] <= x["hi"] and z["hi"] >= x["lo"] for x in zones):
                continue   # same area already listed under its ladder name
            side = z["side"] if z["side"] != "battle" else "resistance" if o < (z["lo"] + z["hi"]) / 2 else "support"
            zones.append({"lo": z["lo"], "hi": z["hi"], "side": side, "label": z.get("label") or "Turning zone"})
    return FLOW.view(zones)


# ----------------------------------------------------------------------------- http
class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=str(STATIC), **kw)

    def log_message(self, fmt, *args):
        first = str(args[0]) if args else ""
        if "/api/" in first:
            print(f"[{now().strftime('%H:%M:%S')}] {first} {args[1] if len(args) > 1 else ''}")

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        super().end_headers()

    def send_json(self, obj, code=200):
        body = json.dumps(obj, default=str).encode()
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            pass   # browser reloaded / closed the tab mid-request - harmless

    def host_ok(self) -> bool:
        try:
            name = (urlparse("//" + (self.headers.get("Host") or "")).hostname or "").lower()
        except ValueError:
            name = ""
        if name in ALLOWED_HOSTS:
            return True
        self.send_error(403, "Host not allowed")
        return False

    def do_HEAD(self):
        if self.host_ok():
            super().do_HEAD()

    def do_GET(self):
        if not self.host_ok():
            return
        u = urlparse(self.path)
        if u.path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
            return
        qs = parse_qs(u.query)
        force = qs.get("force", ["0"])[0] == "1"
        try:
            if u.path == "/api/oi":
                b = qs.get("base_ts", [None])[0]
                return self.send_json(get_oi(force, float(b) if b else None))
            if u.path == "/api/market":
                return self.send_json(get_market(force))
            if u.path == "/api/news":
                return self.send_json(get_news(force))
            if u.path == "/api/live":
                return self.send_json(get_live(force))
            if u.path == "/api/alerts":
                return self.send_json(ENGINE.get(int(qs.get("since", ["0"])[0] or 0)))
            if u.path == "/api/early":
                snaps = load_snaps(now().date())
                if snaps:
                    snaps = [s for s in snaps if s.get("expiry") == snaps[-1].get("expiry")]
                es = ENGINE.early_status(snaps)
                try:
                    es["gauges"] = [EVENTS.gauge(x, event_auto(x)) for x in EVENTS.occurred()] + es["gauges"]
                except Exception as e:
                    print(f"event gauges failed: {e}")
                return self.send_json({**es, "market_open": market_open()})
            if u.path == "/api/orderflow":
                return self.send_json(get_flow())
            if u.path == "/api/events":
                return self.send_json({"upcoming": EVENTS.upcoming(), "time": now().strftime("%H:%M")})
            if u.path == "/api/alerts/test":
                # not logged: the alert is returned to the page only, so the day's log holds real alerts only
                lvl = qs.get("level", ["warning"])[0]
                a = {"id": 0, "ts": time.time(), "time": now().strftime("%H:%M:%S"), "level": lvl, "kind": "test",
                     "title": "Test alert - notifications are working", "detail": "This is a test triggered from the dashboard (not saved in the log).",
                     "view": "Nothing to do.", "watch": "You can close this."}
                return self.send_json({"ok": True, "alert": a})
            if u.path == "/api/status":
                return self.send_json({"time": now().isoformat(), "market_open": market_open(), "token": bool(read_token())})
        except UpstoxError as e:
            return self.send_json({"error": str(e), "kind": "upstox"}, 502)
        except Exception as e:
            traceback.print_exc()
            return self.send_json({"error": f"{type(e).__name__}: {e}"}, 500)
        return super().do_GET()


def main():
    import sys
    for s in (sys.stdout, sys.stderr):   # Windows console: never crash on non-ASCII log text
        try:
            s.reconfigure(errors="replace")
        except Exception:
            pass
    threading.Thread(target=monitor_loop, daemon=True).start()
    threading.Thread(target=FLOW.run, daemon=True).start()
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"Nifty dashboard running:  http://127.0.0.1:{PORT}   (Ctrl+C to stop)")
    print(f"Token source: {'env var' if os.getenv('UPSTOX_ACCESS_TOKEN') else ENV_FILE}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
