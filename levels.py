"""
Multi-timeframe support/resistance helpers (pure functions, no network).

aggregate()    15-min candles -> 1H / 4H candles aligned to 9:15 (4H = 9:15-13:15 and 13:15-15:30)
swing_zones()  price areas where 1H, 4H and daily candles turned on two or more different days
hold_count()   of the days that reached a zone, how many did NOT close through it
"""
from __future__ import annotations

from datetime import datetime

SWING_SPAN = {"1H": 3, "4H": 2, "1D": 2}   # candles on each side that must be lower (high) / higher (low)
SWING_SESSIONS = 30                        # look-back in trading days
SWING_WIDTH_PCT = 0.30                     # a zone is at most this wide (~75 pts at 25,000)
HOLD_SESSIONS = 30


def aggregate(c15: list[dict], mins: int) -> list[dict]:
    out: dict = {}
    for c in c15:
        t = datetime.fromisoformat(c["t"])
        k = (t.date(), (t.hour * 60 + t.minute - 555) // mins)
        b = out.get(k)
        if b is None:
            out[k] = {"t": c["t"], "o": c["o"], "h": c["h"], "l": c["l"], "c": c["c"]}
        else:
            b["h"], b["l"], b["c"] = max(b["h"], c["h"]), min(b["l"], c["l"]), c["c"]
    return [out[k] for k in sorted(out)]


def _turns(cs: list[dict], n: int, since: str):
    """(kind, price, day) for every swing high / low. The last n candles cannot be confirmed yet."""
    for i in range(n, len(cs) - n):
        if cs[i]["t"][:10] < since:
            continue
        w = cs[i - n:i + n + 1]
        if cs[i]["h"] == max(x["h"] for x in w):
            yield "H", cs[i]["h"], cs[i]["t"][:10]
        if cs[i]["l"] == min(x["l"] for x in w):
            yield "L", cs[i]["l"], cs[i]["t"][:10]


def swing_zones(h1: list[dict], h4: list[dict], days: list[dict], spot: float) -> list[dict]:
    """Greedy: take the price window that caught turns on the most different days, then repeat."""
    if len(days) < 5:
        return []
    since = days[-SWING_SESSIONS:][0]["t"][:10]
    width = spot * SWING_WIDTH_PCT / 100
    out = []
    for kind in ("H", "L"):
        seen: dict = {}   # (price, day) -> timeframes that show this turn
        for tf, cs in (("1H", h1), ("4H", h4), ("1D", days)):
            for k, p, d in _turns(cs, SWING_SPAN[tf], since):
                if k == kind:
                    seen.setdefault((round(p, 1), d), set()).add(tf)
        left = sorted(seen)
        while left:
            best = max(([x for x in left if a[0] <= x[0] <= a[0] + width] for a in left),
                       key=lambda g: (len({d for _, d in g}), sum(len(seen[x]) for x in g)))
            nd = len({d for _, d in best})
            if nd < 2:
                break
            tfs = set().union(*(seen[x] for x in best))
            out.append({"kind": kind, "lo": best[0][0], "hi": best[-1][0], "days": nd,
                        "tfs": [t for t in ("1D", "4H", "1H") if t in tfs], "last": max(d for _, d in best)})
            left = [x for x in left if not best[0][0] <= x[0] <= best[-1][0]]
            out[-1]["dates"] = {d for _, d in best}
    # old highs and old lows at the same price are one zone ("B" = both: it has worked from either side)
    merged: list[dict] = []
    for z in sorted(out, key=lambda z: z["lo"]):
        m = merged[-1] if merged else None
        if m and m["kind"] != z["kind"] and z["lo"] <= m["hi"] + 10 and max(m["hi"], z["hi"]) - m["lo"] <= width * 1.3:
            m["hi"], m["kind"], m["last"] = max(m["hi"], z["hi"]), "B", max(m["last"], z["last"])
            m["dates"] |= z["dates"]
            m["days"] = len(m["dates"])
            m["tfs"] = [t for t in ("1D", "4H", "1H") if t in m["tfs"] or t in z["tfs"]]
        else:
            merged.append(z)
    for z in merged:
        del z["dates"]
    return merged


def hold_count(days: list[dict], lo: float, hi: float, side: str, sessions: int = HOLD_SESSIONS) -> dict:
    """days = finished daily candles, oldest first. Resistance: days that started from below the zone and
    reached it; held = the day did not close above it. Support is the mirror image."""
    held = tested = 0
    last = None
    for p, c in list(zip(days, days[1:]))[-sessions:]:
        if side == "resistance":
            hit, ok = p["c"] < lo and c["h"] >= lo, c["c"] <= hi
        else:
            hit, ok = p["c"] > hi and c["l"] <= hi, c["c"] >= lo
        if hit:
            tested, held, last = tested + 1, held + ok, c["t"][:10]
    return {"held": held, "tested": tested, "last": last}
