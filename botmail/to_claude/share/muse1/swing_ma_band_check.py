#!/usr/bin/env python3
"""Swing MA-Band VIRTUAL tracker (owner idea 2026-11-30).

Virtual only — NO broker orders. Watches the 15 trend-passing names from
SWING_MA_BAND_IDEA_2026-11-30.md. Rules (owner's):
- Long-only, per-stock trend gate: 200-day rising.
- Buy zone per stock = depth under the anchor where it historically reversed
  50-75% of the time (bands computed 2026-11-30, stored in the state file).
- Already in a zone -> virtual buy now. Above the zone -> resting virtual
  limit at the TOP of the short-frame (50-day anchor) band.
- Size: 5% of virtual book equity per name.
- Sell HALF when price reaches the band's 50th-percentile % ABOVE the anchor;
  re-add the half when price re-enters the buy zone. Work the trend in halves.
Run daily after the close. Prints a report ONLY when something happened
(fills, sells, re-adds, trend-gate breaks); silent otherwise.
"""
import json, os, sys, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(HERE, "swing_ma_band_state.json")

def closes(sym, rng="6mo"):
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}?range={rng}&interval=1d"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    d = json.load(urllib.request.urlopen(req, timeout=30))
    q = d["chart"]["result"][0]["indicators"]["quote"][0]
    return [c for c in q["close"] if c is not None], [l for l in q["low"] if l is not None]

def sma(c, w):
    return sum(c[-w:]) / w if len(c) >= w else None

def main():
    st = json.load(open(STATE))
    eq = st["book_equity"]
    per_name = 0.05 * eq
    events = []
    for sym, cfg in st["names"].items():
        try:
            c, lows = closes(sym)
        except Exception as e:
            events.append(f"DATA FAIL {sym}: {e!r}"[:120])
            continue
        last = c[-1]
        s50 = sma(c, 50); s200 = sma(c, 200) if len(c) >= 200 else None
        pos = st["positions"].get(sym)
        lim = st["limits"].get(sym)
        # trend gate break: 200-day no longer rising (20d slope) -> flag, no auto-sell v1
        if s200 and len(c) >= 220:
            s200_prev = sum(c[-220:-20]) / 200
            if s200 <= s200_prev and pos:
                events.append(f"TREND GATE BREAK {sym}: 200-day turned down while holding — owner's call.")
        # DISPATCHER band-break watch (owner order 2026-12-10):
        # OBSERVATION ONLY — the flip concept in watch form. A name
        # with no position that closes above its p75 run top (the
        # band-break level) with the trend gate passing is recorded
        # in breakout_watch and reported ONCE per break (the entry
        # clears when price falls back to/below the level). No
        # positions, limits or sells are created or changed by
        # this block; the frozen book rules above/below are
        # untouched. Judged forward from 2026-12-10.
        bw = st.setdefault("breakout_watch", {})
        if pos is None and s50:
            top = s50 * (1 + cfg["run_p75"] / 100)
            if last > top and sym not in bw:
                trend_ok = True
                if s200 and len(c) >= 220:
                    trend_ok = s200 > sum(c[-220:-20]) / 200
                if trend_ok:
                    bw[sym] = {"price": round(last, 2), "level": round(top, 2)}
                    events.append(f"VIRTUAL BREAKOUT WATCH {sym} @ ${last:.2f} (closed above its p75 run top ${top:.2f} — band-break candidate, observation only)")
            elif last <= top and sym in bw:
                del bw[sym]
        if pos is None and lim is not None:
            if lows and lows[-1] <= lim["price"]:
                sh = per_name / lim["price"]
                st["positions"][sym] = {"entry": lim["price"], "shares": round(sh, 4),
                                        "half_sold": False, "zone": lim["zone"]}
                del st["limits"][sym]
                events.append(f"VIRTUAL BUY {sym} @ ${lim['price']:.2f} (limit hit, {lim['zone']} zone) — {sh:.2f} sh, ${per_name:,.0f}")
        elif pos is not None and s50:
            anchor = s50
            sell_px = anchor * (1 + cfg["run_p50"] / 100)
            if not pos["half_sold"] and last >= sell_px:
                pos["half_sold"] = True
                pos["shares"] = round(pos["shares"] / 2, 4)
                events.append(f"VIRTUAL SELL HALF {sym} @ ${last:.2f} (reached its median run top, +{cfg['run_p50']}% over the 50-day) — half remains")
            elif pos["half_sold"]:
                zone_top = anchor * (1 - cfg["short_p50"] / 100)
                if last <= zone_top:
                    add = (per_name / 2) / last
                    pos["shares"] = round(pos["shares"] + add, 4)
                    pos["half_sold"] = False
                    events.append(f"VIRTUAL RE-ADD {sym} @ ${last:.2f} (back in the buy zone) — full size restored")
    json.dump(st, open(STATE, "w"), indent=1)
    if events:
        print("SWING MA-BAND (virtual) — " + " | ".join(events))

if __name__ == "__main__":
    main()
