r"""
Order flow recorder for Nifty futures (the index itself has no order book).

Upstox's V3 websocket sends the last price, the day's traded quantity and 5 levels of depth. Each time the traded
quantity grows, the new quantity is counted as
  buy   if the trade price is at/above the ask that was showing just before it (a buyer took the offer)
  sell  if it is at/below the bid that was showing just before it (a seller hit the bid)
  else  whichever of the two is closer; exactly in the middle = same side as the trade before
Measured 14-Dec-2026: Upstox sends about one update per second. One message can cover several trades, so the split
is an ESTIMATE. `single_pct` says how much of the volume came in
messages that held exactly one trade (those are the most reliable).

Every trade message is appended to one CSV per day (folder = out_dir), so the day survives a restart and can be
replayed later to test whether order flow helps at all. Nothing here raises alerts or changes the direction needle.
"""
from __future__ import annotations

import csv
import json
import threading
import time
import uuid
from collections import defaultdict
from datetime import datetime
from pathlib import Path

import requests

TICK = 5            # price step of the stored footprint (futures points)
COLS = (["ts", "ltt", "ltp", "ltq", "vtt", "dv", "side", "gap", "pbid", "pask", "spot", "oi", "tbq", "tsq"]
        + [f"{s}{w}{i}" for i in range(1, 6) for s in ("bid", "ask") for w in ("p", "q")])


def classify(price: float, bid: float | None, ask: float | None, last_side: int) -> int:
    """1 = buy, -1 = sell, 0 = unknown. bid / ask are the quotes showing BEFORE the trade."""
    if not bid or not ask or ask <= bid:
        return last_side
    if price >= ask:
        return 1
    if price <= bid:
        return -1
    mid = (bid + ask) / 2
    return 1 if price > mid else -1 if price < mid else last_side


class Book:
    """Per-minute footprint built from trade messages. No network, so it can be replayed from the CSV."""

    def __init__(self):
        self.m: dict[int, dict] = {}     # minute since epoch -> bar
        self.single = self.total = self.missed = 0
        self.last: dict | None = None

    def add(self, r: dict):
        dv, side = r["dv"], r["side"]
        if r["gap"]:                      # traded while we were not connected: side unknown
            self.missed += dv
            self.last = r
            return
        k = int(r["ts"] // 60)
        b = self.m.get(k)
        if b is None:
            b = self.m[k] = {"o": r["ltp"], "h": r["ltp"], "l": r["ltp"], "c": r["ltp"], "buy": 0, "sell": 0, "basis": None,
                             "cells": defaultdict(lambda: [0, 0])}
        b["h"], b["l"], b["c"] = max(b["h"], r["ltp"]), min(b["l"], r["ltp"]), r["ltp"]
        if r["spot"]:
            b["basis"] = r["ltp"] - r["spot"]
        if side:
            b["buy" if side > 0 else "sell"] += dv
            b["cells"][int(r["ltp"] // TICK * TICK)][0 if side > 0 else 1] += dv
        self.total += dv
        if r["ltq"] == dv:
            self.single += dv
        self.last = r

    def bars(self, mins: int) -> list[dict]:
        """Merge minutes into candles aligned to 9:15 (IST minutes since midnight)."""
        out: dict[int, dict] = {}
        for k in sorted(self.m):
            b, key = self.m[k], (k + 330 - 555) // mins     # 330 = IST offset, 555 = 9:15
            x = out.get(key)
            if x is None:
                x = out[key] = {"t": (key * mins + 555 - 330) * 60, "o": b["o"], "h": b["h"], "l": b["l"], "c": b["c"],
                                "buy": 0, "sell": 0, "cells": defaultdict(lambda: [0, 0])}
            x["h"], x["l"], x["c"] = max(x["h"], b["h"]), min(x["l"], b["l"]), b["c"]
            x["buy"] += b["buy"]
            x["sell"] += b["sell"]
            for p, (u, d) in b["cells"].items():
                x["cells"][p][0] += u
                x["cells"][p][1] += d
        return [out[k] for k in sorted(out)]

    def at_zone(self, lo: float, hi: float, side: str, now_ts: float, mins: int = 30) -> dict | None:
        """Trades done inside a spot-price zone over the last `mins` minutes, and what price did with them."""
        ks = [k for k in sorted(self.m) if k * 60 >= now_ts - mins * 60 and self.m[k]["basis"] is not None]
        buy = sell = 0
        inside = []
        for k in ks:
            b = self.m[k]
            hit = False
            for p, (u, d) in b["cells"].items():
                if lo - TICK <= p + TICK / 2 - b["basis"] <= hi + TICK:
                    buy, sell, hit = buy + u, sell + d, True
            if hit:
                inside.append(k)
        if not inside or buy + sell == 0:
            return None
        last = self.m[ks[-1]]
        spot = last["c"] - last["basis"]
        pct = (buy - sell) / (buy + sell) * 100
        res = side == "resistance"
        if spot > hi + TICK:
            read = "Price went through it" if res else "Price bounced up from it"
            lean = 1
        elif spot < lo - TICK:
            read = "Price was pushed back down" if res else "Price fell through it"
            lean = -1
        elif res and pct >= 15:
            read, lean = "Buyers pushing but price is stuck: sellers are absorbing", -1
        elif not res and pct <= -15:
            read, lean = "Sellers pushing but price is stuck: buyers are absorbing", 1
        else:
            read, lean = "No clear winner inside the zone yet", 0
        return {"buy": buy, "sell": sell, "pct": round(pct, 1), "mins": len(inside), "read": read, "lean": lean}


class Recorder:
    """Keeps one websocket open in market hours and feeds a Book + the day's CSV."""

    def __init__(self, out_dir: Path, name: str, key_fn, spot_key: str | None, token_fn, now_fn, open_fn):
        self.dir, self.name, self.key_fn, self.spot_key = out_dir, name, key_fn, spot_key
        self.token_fn, self.now, self.open_fn = token_fn, now_fn, open_fn
        self.lock = threading.RLock()
        self.day = None
        self.key = None
        self.book = Book()
        self.status, self.detail = "closed", ""
        self.last_msg = 0.0
        self.msgs = 0
        self.prev = None          # state of the last futures message: {vtt, bid, ask}
        self.side = 0
        self.spot = None
        self.gap = True           # next trade message follows a break in the recording
        self.ws = None
        self.fh = None

    # ---------------------------------------------------------------- file
    def path(self, day=None) -> Path:
        return self.dir / f"{self.name}_{day or self.day}.csv"

    def _open_day(self):
        d = self.now().date().isoformat()
        if d == self.day:
            return
        if self.fh:
            self.fh.close()
            self.fh = None
        self.day, self.book, self.prev, self.side, self.gap = d, Book(), None, 0, True
        p = self.path()
        if p.exists():
            for r in read_csv(p):
                self.book.add(r)
            if self.book.last:    # so trades done while we were off are counted as missed, not as buys or sells
                self.prev = {"vtt": self.book.last["vtt"], "bid": None, "ask": None}

    def _write(self, r: dict):
        if self.fh is None:
            self.dir.mkdir(parents=True, exist_ok=True)
            new = not self.path().exists()
            self.fh = self.path().open("a", newline="", encoding="utf-8")
            self.w = csv.writer(self.fh)
            if new:
                self.w.writerow(COLS)
        self.w.writerow([r.get(c, "") for c in COLS])

    # ---------------------------------------------------------------- one futures update
    def on_tick(self, ts: float, ltt: float, ltp: float, ltq: int, vtt: int, quotes: list, oi=None, tbq=None, tsq=None):
        """quotes = [(bid_price, bid_qty, ask_price, ask_qty), ...] best first."""
        with self.lock:
            self._open_day()
            bid = quotes[0][0] if quotes else None
            ask = quotes[0][2] if quotes else None
            pv = self.prev
            if 0 <= ts - ltt < 10:            # use the trade's own time, so minutes match the broker's candles
                ts = ltt
            if not ltp or not vtt:
                return
            if pv and vtt < pv["vtt"]:        # counter went backwards: a new session, start clean
                pv = None
            if pv and vtt > pv["vtt"]:
                dv = vtt - pv["vtt"]
                side = 0 if self.gap else classify(ltp, pv["bid"], pv["ask"], self.side)
                r = {"ts": round(ts, 3), "ltt": round(ltt, 3), "ltp": ltp, "ltq": ltq, "vtt": vtt, "dv": dv, "side": side,
                     "gap": int(self.gap), "pbid": pv["bid"] or "", "pask": pv["ask"] or "", "spot": self.spot or 0,
                     "oi": oi or 0, "tbq": tbq or 0, "tsq": tsq or 0}
                for i, (bp, bq, ap, aq) in enumerate(quotes[:5], 1):
                    r[f"bidp{i}"], r[f"bidq{i}"], r[f"askp{i}"], r[f"askq{i}"] = bp, bq, ap, aq
                self.book.add(r)
                self._write(r)
                self.side = side or self.side
            self.gap = False
            self.prev = {"vtt": vtt, "bid": bid, "ask": ask}

    # ---------------------------------------------------------------- websocket
    def _on_message(self, _ws, data):
        from upstox_client.feeder.proto import MarketDataFeedV3_pb2 as pb
        msg = pb.FeedResponse()
        msg.ParseFromString(data)
        self.last_msg = time.time()
        self.msgs += 1
        for key, f in msg.feeds.items():
            if key == self.spot_key:
                l = f.ltpc if f.HasField("ltpc") else f.fullFeed.indexFF.ltpc
                self.spot = l.ltp or self.spot
            elif key == self.key and f.HasField("fullFeed"):
                m = f.fullFeed.marketFF
                q = [(x.bidP, x.bidQ, x.askP, x.askQ) for x in m.marketLevel.bidAskQuote]
                self.on_tick(msg.currentTs / 1000, m.ltpc.ltt / 1000, m.ltpc.ltp, m.ltpc.ltq, m.vtt, q, m.oi, m.tbq, m.tsq)
        self.status, self.detail = "live", ""

    def _on_open(self, ws):
        def sub(mode, keys):
            ws.send(json.dumps({"guid": uuid.uuid4().hex[:20], "method": "sub",
                                "data": {"mode": mode, "instrumentKeys": keys}}).encode(), opcode=2)
        sub("full", [self.key])
        if self.spot_key:
            sub("ltpc", [self.spot_key])
        with self.lock:
            self.gap = True

    def _connect_once(self):
        import websocket
        r = requests.get("https://api.upstox.com/v3/feed/market-data-feed/authorize", timeout=15,
                         headers={"Accept": "application/json", "Authorization": f"Bearer {self.token_fn()}"})
        if r.status_code != 200:
            raise RuntimeError("Upstox token expired: renew it in .env" if r.status_code == 401 else f"Upstox feed login HTTP {r.status_code}")
        url = r.json()["data"]["authorized_redirect_uri"]    # single use, holds a login code: never log it
        err = []
        self.ws = websocket.WebSocketApp(url, on_open=self._on_open, on_message=self._on_message,
                                         on_error=lambda _w, e: err.append(type(e).__name__))
        self.last_msg = time.time()
        self.ws.run_forever()
        if err:
            raise RuntimeError(f"connection lost ({err[-1]})")

    def stop(self):
        if self.ws:
            self.ws.close()

    def _watch(self):
        """Saves the CSV every few seconds; drops a connection that is open but silent; hangs up at the close."""
        while True:
            time.sleep(5)
            with self.lock:
                if self.fh:
                    self.fh.flush()
            if self.ws and self.status == "live" and (not self.open_fn() or time.time() - self.last_msg > 60):
                self.stop()

    def run(self):
        threading.Thread(target=self._watch, daemon=True).start()
        wait = 2
        while True:
            try:
                with self.lock:
                    self._open_day()
                if not self.open_fn():
                    self.status, self.detail = "closed", ""
                    time.sleep(5)
                    continue
                self.status = "connecting"
                self.key = self.key_fn()
                t0 = time.time()
                self._connect_once()
                wait = 2 if time.time() - t0 > 60 else min(wait * 2, 60)
            except Exception as e:
                self.status, self.detail = "error", str(e)[:120]
                print(f"[{self.now().strftime('%H:%M:%S')}] order flow: {self.detail}; retry in {wait} s")
                wait = min(wait * 2, 60)
            time.sleep(wait)

    # ---------------------------------------------------------------- what the page shows
    def view(self, zones: list[dict], mins: int = 5, candles: int = 12) -> dict:
        with self.lock:
            self._open_day()
            bars = self.book.bars(mins)
            cvd, run = [], 0
            for b in bars:
                run += b["buy"] - b["sell"]
                cvd.append(run)
            shown = bars[-candles:]
            vol = defaultdict(int)
            for b in bars:
                for p, (u, d) in b["cells"].items():
                    vol[p] += u + d
            last, t = self.book.last, time.time()
            end = last["ts"] if last else t
            zs = []
            for z in zones:
                f = self.book.at_zone(z["lo"], z["hi"], z["side"], end)
                if f:
                    zs.append({**f, "lo": z["lo"], "hi": z["hi"], "side": z["side"], "label": z["label"]})
            hm = lambda ts: datetime.fromtimestamp(ts, self.now().tzinfo).strftime("%H:%M")
            days = sorted(p.stem[-10:] for p in self.dir.glob(f"{self.name}_*.csv")) if self.dir.exists() else []
            return {"status": self.status, "detail": self.detail, "age": round(t - self.last_msg) if self.msgs else None,
                    "bars": [{"t": hm(b["t"]), **{k: b[k] for k in ("o", "h", "l", "c", "buy", "sell")},
                              "cells": {str(p): c for p, c in b["cells"].items()}} for b in shown],
                    "cvd": [{"t": hm(b["t"]), "v": v, "c": b["c"]} for b, v in zip(bars, cvd)],
                    "poc": max(vol, key=vol.get) if vol else None, "tick": TICK, "zones": zs,
                    "last": {k: last[k] for k in ("ltp", "spot", "tbq", "tsq", "oi")} | {"t": hm(last["ts"])} if last else None,
                    "single_pct": round(self.book.single / self.book.total * 100) if self.book.total else None,
                    "missed_pct": round(self.book.missed / (self.book.total + self.book.missed) * 100) if self.book.total else None,
                    "days": len(days)}


def read_csv(p: Path):
    num = {"ts", "ltt", "ltp", "spot", "oi", "tbq", "tsq"}
    with p.open(encoding="utf-8", newline="") as f:
        for r in csv.DictReader(f):
            try:
                out = {k: float(r[k]) for k in num}
                out.update({k: int(r[k]) for k in ("ltq", "vtt", "dv", "side", "gap")})
            except (TypeError, ValueError):   # half-written last line after a crash
                continue
            yield out
