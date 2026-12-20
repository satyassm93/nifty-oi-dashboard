"""Scheduled market events (US Fed, US CPI, RBI ...) from events.json.

Two views:
  * upcoming()  -> the "Scheduled events" card: events that have NOT happened yet (next 7 days),
                   each with what is expected, if -> then scenarios and the measured past impact.
  * occurred()  -> the "Early warnings" card: events that HAVE happened (last night, or today during
                   the session) until their Indian reaction session closes, with the outcome read from
                   the market (US 10-yr yield, US futures, rupee / Bank Nifty since the announcement),
                   the latest headlines and what that usually means for today's session.

events.json is re-read when it changes (no restart needed). Text is kept as short bullet lists.
"""
from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta
from pathlib import Path

UPCOMING_DAYS = 7
YIELD_BP = 7        # US 10-yr move that counts as a surprise (measured on 70 CPI releases)
FUT_PCT = 0.8       # S&P futures move that counts as a surprise when the yield is quiet
BANK_PCT = 0.5      # Bank Nifty move since an RBI announcement that counts as a clear reaction


class Events:
    def __init__(self, path: Path, tz, now_fn):
        self.path, self.tz, self.now = path, tz, now_fn
        self._mt, self._doc = None, {"events": [], "playbooks": {}}

    # ------------------------------------------------------------------ basics
    def doc(self) -> dict:
        try:
            mt = self.path.stat().st_mtime
            if mt != self._mt:
                self._doc = json.loads(self.path.read_text(encoding="utf-8"))
                self._mt = mt
        except Exception as e:
            print(f"events.json not readable: {e}")
        return self._doc

    def _when(self, e) -> datetime | None:
        try:
            if e.get("at"):
                return datetime.fromisoformat(e["at"]).replace(tzinfo=self.tz)
            m = re.match(r"(\d{1,2}):(\d{2})", e.get("time_ist") or "")
            hh, mm = (int(m.group(1)), int(m.group(2))) if m else (9, 15)
            return datetime.fromisoformat(e["date"]).replace(hour=hh, minute=mm, tzinfo=self.tz)
        except Exception:
            return None

    @staticmethod
    def _intraday(at: datetime, react: date) -> bool:
        """True when the event lands during Indian market hours of its reaction session."""
        return at.date() == react and 9 * 60 + 15 <= at.hour * 60 + at.minute <= 15 * 60 + 30

    def _react(self, e, at: datetime) -> date:
        if e.get("react"):
            return date.fromisoformat(e["react"])
        d = at.date()
        if at.hour * 60 + at.minute >= 15 * 60 + 30:   # after the close -> next weekday
            d += timedelta(days=1)
        while d.weekday() >= 5:
            d += timedelta(days=1)
        return d

    @staticmethod
    def _in(h: float) -> str:
        if h < 1:
            return f"in {max(h * 60, 1):.0f} min"
        return f"in {h:.0f}h" if h < 24 else f"in {int(h // 24)}d {int(h % 24)}h"

    def _items(self):
        doc = self.doc()
        books = doc.get("playbooks", {})
        for e in doc.get("events", []):
            at = self._when(e)
            if not at:
                continue
            react = self._react(e, at)
            yield {"e": e, "at": at, "react": react, "pb": books.get(e.get("playbook") or "", {}),
                   "id": e.get("id") or f"{e.get('short') or e['title'][:20]}:{at.date()}",
                   "short": e.get("short") or e["title"].split(" ")[0],
                   "react_end": datetime.combine(react, datetime.min.time()).replace(hour=15, minute=30, tzinfo=self.tz)}

    # ------------------------------------------------------------------ Scheduled events card
    def upcoming(self) -> list[dict]:
        t = self.now()
        out = []
        for x in self._items():
            e, pb, at = x["e"], x["pb"], x["at"]
            hrs = (at - t).total_seconds() / 3600
            if hrs <= 0 or hrs > UPCOMING_DAYS * 24 or e.get("impact") not in ("high", "medium"):
                continue
            if at.date() == t.date():
                day = "today"
            elif at.date() == t.date() + timedelta(days=1) and at.hour < 6:
                day = "tonight"
            else:
                day = at.strftime("%a %d-%b")
            level = "soon" if hrs <= 24 and e.get("impact") == "high" else e.get("impact")
            intra = self._intraday(at, x["react"])
            when = [f"{at.strftime('%a %d-%b %H:%M')} IST ({self._in(hrs)})",
                    "Lands DURING market hours: intraday move, no gap" if intra else
                    f"Lands after Indian close: Nifty reacts at the {x['react'].strftime('%a %d-%b')} 9:15 open (gap)"]
            secs = [{"h": "When", "b": when}]
            if e.get("expected"):
                secs.append({"h": "Expected", "b": e["expected"] if isinstance(e["expected"], list) else [e["expected"]]})
            if e.get("scenarios"):
                secs.append({"h": "If → then", "kv": e["scenarios"]})
            if pb.get("past"):
                secs.append({"h": "Past impact on Nifty", "b": pb["past"]})
            if pb.get("timing"):
                secs.append({"h": "Trading notes", "b": pb["timing"]})
            if not pb and e.get("note"):
                secs.append({"h": "Why it matters", "b": [e["note"]]})
            if pb.get("source"):
                secs.append({"h": "Data", "b": [pb["source"]], "muted": True})
            out.append({"id": x["id"], "short": x["short"], "title": e["title"], "level": level,
                        "when": f"{day} {at.strftime('%H:%M')}" if day in ("today", "tonight") else f"{day} {at.strftime('%H:%M')}",
                        "in": self._in(hrs), "region": e.get("region", ""), "sections": secs, "ts": at.timestamp()})
        out.sort(key=lambda r: r["ts"])
        return out[:6]

    # ------------------------------------------------------------------ Early warnings card
    def occurred(self) -> list[dict]:
        """High-impact events that have happened and whose Indian reaction session is not over."""
        t = self.now()
        out = []
        for x in self._items():
            if x["e"].get("impact") != "high" or not (x["at"] <= t <= x["react_end"]):
                continue
            x["intraday"] = self._intraday(x["at"], x["react"])
            out.append(x)
        out.sort(key=lambda x: x["at"])
        return out

    def read(self, x, auto: dict) -> tuple[str, str]:
        """(key, reason) - key in hawk / dove / inline / unknown, from the market's own reaction."""
        metric = x["pb"].get("metric", "us_rates")
        if metric == "bank":
            b = auto.get("bank_pct")
            if b is None:
                return "unknown", "Bank Nifty move since the announcement not available yet"
            k = "hawk" if b <= -BANK_PCT else "dove" if b >= BANK_PCT else "inline"
            return k, f"Bank Nifty {b:+.2f}% since {x['at'].strftime('%H:%M')}"
        y, es = auto.get("us10y_bp"), auto.get("es_pct")
        if y is not None and abs(y) >= YIELD_BP:
            return ("hawk" if y > 0 else "dove"), f"US 10-yr yield {y:+.0f} bp"
        if es is not None and abs(es) >= FUT_PCT:
            return ("hawk" if es < 0 else "dove"), f"S&P futures {es:+.2f}% (yield {y:+.0f} bp)" if y is not None else f"S&P futures {es:+.2f}%"
        if y is None and es is None:
            return "unknown", "US market data not available yet"
        bits = ([f"US 10-yr {y:+.0f} bp"] if y is not None else []) + ([f"S&P futures {es:+.2f}%"] if es is not None else [])
        return "inline", ", ".join(bits) + " - no big surprise"

    def gauge(self, x, auto: dict) -> dict:
        e, pb, at, t = x["e"], x["pb"], x["at"], self.now()
        key, why = self.read(x, auto)
        rd = (pb.get("reads") or {}).get(key, {})
        # level: hot window = reaction morning until 10:30 (overnight events) or 90 min after an intraday one
        hot = t < at + timedelta(minutes=90) if x["intraday"] else (t.date() < x["react"] or t.hour * 60 + t.minute < 10 * 60 + 30)
        level = ("crit" if key in ("hawk", "dove") else "warn") if hot else "watch"
        lab = rd.get("label") or {"hawk": "Negative surprise", "dove": "Positive surprise", "inline": "As expected", "unknown": "Outcome pending"}[key]
        state = f"{x['short']} out · {lab}"
        secs = []
        if e.get("outcome"):
            secs.append({"h": "Outcome", "b": e["outcome"]})
        mk = auto.get("lines") or []
        if mk:
            secs.append({"h": f"Market reaction since {at.strftime('%H:%M')} IST", "b": mk})
        secs.append({"h": "Read", "b": [f"{lab}: {why}"]})
        imp = list(rd.get("impact") or [])
        if not imp and key == "unknown":
            imp = ["Check GIFT Nifty and the first 15 min before trusting OI walls"]
        if x["intraday"]:
            imp.append("First 30-60 min after the announcement swing most")
        elif t.date() == x["react"]:
            imp.append("Reaction shows as the 9:15 gap; first 15-30 min are the most volatile")
        else:
            imp.append(f"Nifty reacts at the {x['react'].strftime('%a %d-%b')} 9:15 open")
        secs.append({"h": "Impact on today's session" if t.date() == x["react"] else "Impact on the next session", "b": imp})
        news = auto.get("news") or []
        if news:
            secs.append({"h": "Headlines", "news": news})
        if auto.get("err"):
            secs.append({"h": "Data", "b": [auto["err"]], "muted": True})
        d = -1 if key == "hawk" else 1 if key == "dove" else 0
        return {"id": "ev:" + x["id"], "label": "Event out", "level": level, "state": state, "kind": "event",
                "sections": secs, "pin": True, "dir": d, "what": "", "now": "", "impact": "", "read": key}

    # ------------------------------------------------------------------ alerts
    def alert_due(self) -> list[dict]:
        """(1) the session before an upcoming high-impact event; (2) once the outcome can be read."""
        t = self.now()
        due = []
        for x in self._items():
            e = x["e"]
            if e.get("impact") != "high":
                continue
            hrs = (x["at"] - t).total_seconds() / 3600
            if 0 < hrs <= 24:
                due.append({**x, "phase": "before", "hrs": hrs, "key": f"event:{x['short']}:{x['at'].date()}"})
            elif x["at"] <= t <= x["react_end"]:
                intra = self._intraday(x["at"], x["react"])
                ready = t >= x["at"] + timedelta(minutes=20) if intra else t.date() == x["react"]
                if ready:
                    due.append({**x, "phase": "after", "intraday": intra, "key": f"eventout:{x['short']}:{x['at'].date()}"})
        return due
