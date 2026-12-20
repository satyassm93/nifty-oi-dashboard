"""
Data for dashboard section 03 (Walls). Pure functions, no network.

Every big strike gets exactly ONE row, so it can never be shown as "built" and "weakening" at the same time:
  open, peak and current OI, the change over the last ~30 minutes, and one status.
"""
from __future__ import annotations

BIG = 0.40            # a wall = at least this share of the biggest OI on its side (now, or at its peak today)
SPAN = 500            # points around the price
TOP = 5
CROSSED = 2           # crossed walls listed per side
LOOKBACK = 30 * 60
MOVE_PCT, MOVE_MIN = 6, 10e5   # same "weakening" rule as the early-warning engine
QUIET_PCT = 3
CLOSE_MIN = 15 * 60 + 30


def _action(chg: float, pct: float, prem: float) -> str:
    if abs(pct) < QUIET_PCT:
        return "Quiet"
    if chg > 0:
        return "Buyers adding" if prem > 0 else "Sellers adding"
    return "Sellers covering" if prem > 0 else "Positions closing"


def wall_view(chain: list[dict], snaps: list[dict], spot: float, ts: float, minute_of) -> dict:
    """chain rows need k, ce_oi, pe_oi, ce_ltp, pe_ltp, ce_prev, pe_prev. snaps = today's, oldest first,
    each {"ts", "time", "s": {strike: [ce_oi, pe_oi, ce_ltp, pe_ltp]}}. minute_of(ts) -> minute of the day (IST)."""
    live = [s for s in snaps if s["ts"] < ts - 1 and minute_of(s["ts"]) <= CLOSE_MIN + 2]
    # after the close keep comparing with the last half hour of trading, not with the evening
    end = min(ts, live[-1]["ts"]) if live and minute_of(ts) > CLOSE_MIN + 2 else ts
    older = [s for s in live if s["ts"] <= end - LOOKBACK + 60]
    ref = older[-1] if older else (live[0] if live else None)
    near = [r for r in chain if abs(r["k"] - spot) <= SPAN]
    out, sides = [], {}
    for i, side in ((0, "CE"), (1, "PE")):
        c = side.lower()
        mx = max((r[f"{c}_oi"] for r in near), default=0)
        if not mx:
            continue
        tot = tot0 = 0.0
        rows = []
        for r in near:
            k, oi, op = r["k"], r[f"{c}_oi"], r[f"{c}_prev"] or 0
            key = str(int(k))
            path = [(s["time"], s["s"][key][i]) for s in live if key in s["s"]]
            was = ref["s"].get(key) if ref else None
            ahead = k >= spot if side == "CE" else k <= spot
            if was and ahead:
                tot, tot0 = tot + oi, tot0 + was[i]
            peak_t, peak = max([("9:15", op)] + path + [("now", oi)], key=lambda x: x[1])
            if oi < BIG * mx and peak < BIG * mx:
                continue
            chg = oi - was[i] if was else 0.0
            pct = chg / was[i] * 100 if was and was[i] else 0.0
            prem = r[f"{c}_ltp"] - was[2 + i] if was else 0.0
            moved = abs(chg) >= MOVE_MIN and abs(pct) >= MOVE_PCT
            status = "crossed" if not ahead and abs(k - spot) > 10 else "weakening" if moved and chg < 0 else "building" if moved else "holding"
            # which way it leans for Nifty: a wall losing its sellers leans toward the break
            up = 1 if side == "CE" else -1
            lean = up if status == "weakening" or status == "crossed" and moved and chg < 0 else -up if status == "building" else 0
            pts = path[:: max(1, len(path) // 40)]
            rows.append({"k": k, "side": side, "oi": oi, "open": op, "peak": peak, "peak_t": peak_t, "chg_day": oi - op,
                        "chg": chg, "pct": round(pct, 1), "prem": round(prem, 1), "action": _action(chg, pct, prem) if was else "—",
                        "dist": round(k - spot), "status": status, "lean": lean, "path": [op] + [v for _, v in pts] + [oi]})
        # keep the list short: size counts, and a wall close to the price counts more than one far away
        rows.sort(key=lambda r: -max(r["oi"], 0.8 * r["peak"]) * (1 - 0.5 * abs(r["dist"]) / SPAN))
        out += [r for r in rows if r["status"] != "crossed"][:TOP] + [r for r in rows if r["status"] == "crossed"][:CROSSED]
        sides[side] = {"now": tot, "then": tot0, "pct": round((tot - tot0) / tot0 * 100, 1) if tot0 else None}
    out.sort(key=lambda r: (-r["k"], r["side"]))

    def top(side):
        """The 100-point strikes just above and just below the price (one of them already passed), plus the biggest walls ahead.
        Highest strike first, so the page can draw the Nifty line between them."""
        c, up = side.lower(), side == "CE"
        ahead = sorted((r for r in near if (r["k"] >= spot if up else r["k"] <= spot)), key=lambda r: -r[f"{c}_oi"])
        passed = sorted((r for r in near if r not in ahead and r["k"] % 100 == 0), key=lambda r: abs(r["k"] - spot))[:1]
        nearest = sorted((r for r in ahead if r["k"] % 100 == 0), key=lambda r: abs(r["k"] - spot))[:1]
        keep = nearest + passed
        rows = keep + [r for r in ahead if r not in keep][:TOP - len(keep)]
        return [{"k": r["k"], "oi": r[f"{c}_oi"], "open": r[f"{c}_prev"] or 0, "dist": round(r["k"] - spot), "crossed": r in passed}
                for r in sorted(rows, key=lambda r: -r["k"])]
    return {"rows": out, "since": ref["time"] if ref else None, "sides": sides, "closed": end != ts, "ce": top("CE"), "pe": top("PE")}
