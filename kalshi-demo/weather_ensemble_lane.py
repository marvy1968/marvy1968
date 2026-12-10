#!/usr/bin/env python3
"""2026-12-08 (Marvin approved): Kalshi DEMO-only lane `weather_ensemble`.

Mirrors Ralph's weather_ensemble shadow (/opt/kalshi-cat-edge/logs/weather_ensemble_shadow.jsonl, read-only).
Acts on rows with arm=="ensemble" (the tested hypothesis; the control arm is the baseline and is not traded),
decision=="bet", decision_window==True, executable, age <= MAX_AGE_H. The side is the shadow's side.
Price: the live PROD public ask for that side (read-only GET, same prod_gate every other demo lane uses) is the limit;
the lane requires fair - ask - ceil(0.07*p*(1-p)) >= 3c (the gate re-checks this inside place_order). Orders go ONLY
to the Kalshi DEMO host. Size: 1% of current demo equity / (price + fee) contracts. One position per ticker, max
5 orders per run, max 10 new tickers per CT day (retries of an unfilled ticker: max 3 tries). Records filled qty / avg price / unfilled honestly.
Off: KALSHI_WEATHER_ENSEMBLE_TRADE=off | data/KALSHI_WEATHER_ENSEMBLE_TRADE_OFF.   DRY=1 prints only, no orders.
"""
import json, math, os, sys, time, traceback
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import wg_common as W
from kalshi_demo import KalshiDemo, _prod_gate_mod
try:
    from prod_gate import ProdGateSkip
except Exception:
    class ProdGateSkip(RuntimeError):
        pass

LANE = "weather_ensemble"
SWITCH = "KALSHI_WEATHER_ENSEMBLE_TRADE"
REST_MAX_AGE_S = 300   # 2026-12-10: leftovers are meant to live 5 min
SHADOW = "/opt/kalshi-cat-edge/logs/weather_ensemble_shadow.jsonl"
DECISIONS = os.path.join(W.DATA, "weather_ensemble_decisions.jsonl")
STATE = os.path.join(W.DATA, "weather_ensemble_state.json")
MAX_AGE_H = 4.0
MIN_EDGE_C = 3.0
PER_RUN_CAP = 5
DAILY_CAP = 10
MAX_TRIES = 3     # unfilled (0-fill) orders may be retried at a fresh prod ask, max 3 tries per ticker
RECENT_S = 1200  # a just-placed order (its remainder may still rest) blocks a re-order on the same ticker


def main():
    DRY = os.environ.get("DRY") == "1"
    if not W.sw_on(SWITCH) and not DRY:
        print(f"{LANE}: switch off"); return
    c = KalshiDemo()
    if not c.has_key:
        print(f"{LANE}: no demo key"); return
    if not DRY:   # 2026-12-10: cancel this lane's own leftovers older than 5 min (demo host only)
        try:
            sw = c.sweep_resting(max_age_s=REST_MAX_AGE_S, lanes={LANE})
            if sw: print(f"{LANE}: rest sweep:", sw)
        except Exception as ex:
            print(f"{LANE}: rest sweep err", str(ex)[:160])
    now = datetime.now(timezone.utc)
    today = datetime.now(W.CT).date().isoformat()
    shadow = W.load_jsonl(SHADOW)
    cands = []
    for r in shadow:
        if r.get("arm") != "ensemble" or r.get("decision") != "bet" or not r.get("decision_window"):
            continue
        try:
            age_h = (now - datetime.fromisoformat(r["ts_utc"])).total_seconds() / 3600.0
        except Exception:
            continue
        if age_h > MAX_AGE_H or age_h < 0:
            continue
        if not r.get("executable") or r.get("side") not in ("yes", "no"):
            continue
        cands.append(r)
    out = {"lane": LANE, "dry": DRY, "candidates": len(cands), "orders": 0, "would": 0, "skips": {}}
    if not cands:
        print(f"{LANE}:", json.dumps(out)); return
    log_rows = W.load_jsonl(W.LOG)
    kill = W.kill_reason(log_rows)
    if kill:
        print(f"{LANE}: kill {kill}"); return
    lane_rows = [r for r in log_rows if r.get("lane") == LANE and r.get("mode") == "demo" and r.get("order") and not r.get("error")]
    placed_today = len({r.get("ticker") for r in lane_rows if r.get("date") == today and not r.get("rest_of")})  # distinct tickers
    attempts = {}
    for r in lane_rows:
        if not r.get("rest_of"):
            attempts[r.get("ticker")] = attempts.get(r.get("ticker"), 0) + 1
    block = W.held_tickers(c)
    for r in lane_rows:
        if r.get("rest_of"):
            continue
        filled = r.get("filled_ioc") or 0
        try:
            age_s = (datetime.now().astimezone() - datetime.fromisoformat(r["ts"])).total_seconds()
        except Exception:
            age_s = 1e9
        if filled > 0 or age_s < RECENT_S:
            block.add(r.get("ticker"))
    try:
        state = json.load(open(STATE))
    except Exception:
        state = {}
    equity, cash = W.equity_usd(c)
    stake = round(equity * W.STAKE_PCT, 2)
    out.update(equity=round(equity, 2), cash=round(cash, 2), stake=stake)
    PG = _prod_gate_mod()
    cands.sort(key=lambda r: -(r.get("edge_after_fee") or 0))
    placed = 0
    for r in cands:
        tk, side, rid = r["ticker"], r["side"], r["rec_id"]

        def skip(why, final=False):
            out["skips"][why.split(":")[0]] = out["skips"].get(why.split(":")[0], 0) + 1
            if state.get(rid) != why:
                state[rid] = why
                W.append(DECISIONS, {"ts": datetime.now(W.CT).isoformat(), "date": today, "lane": LANE, "ticker": tk,
                                     "side": side, "rec_id": rid, "reason": why, "dry": DRY, "equity": round(equity, 2)})
            print("SKIP", tk, side, why)
        if tk in block:
            skip("ticker held / ordered"); continue
        if attempts.get(tk, 0) >= MAX_TRIES:
            skip(f"max {MAX_TRIES} tries on ticker (no fill)"); continue
        if (tk not in attempts) and placed_today + placed >= DAILY_CAP:
            skip("daily cap"); continue
        if placed >= PER_RUN_CAP:
            skip("per-run cap"); continue
        fair_c = round(100 * float(r["fair"]), 2)
        # demo market must exist/be open
        try:
            dm = c._req("GET", f"/markets/{tk}").get("market") or {}
        except Exception as ex:
            skip(f"demo market lookup failed: {str(ex)[:60]}"); continue
        if dm.get("status") not in ("active", "open"):
            skip(f"demo market {dm.get('status')}"); continue
        q = PG.fetch_quote(tk)
        if q.get("error"):
            skip(f"prod quote error: {q['error'][:60]}"); continue
        ask, bid, mid = PG.side_prices(q, side)
        if ask is None:
            skip("no prod ask"); continue
        lim = int(math.ceil(ask - 1e-9))
        if not 1 <= lim <= 99:
            skip(f"prod ask {lim}c out of range"); continue
        fee = W.fee_c(lim)
        edge = round(fair_c - lim - fee, 2)
        if edge < MIN_EDGE_C:
            skip(f"edge {edge}c at prod ask {lim}c < {MIN_EDGE_C:g}c (fair {fair_c}c fee {fee}c)"); continue
        n = max(1, int(stake * 100 // (lim + fee)))
        rec = {"ts": datetime.now(W.CT).isoformat(), "date": today, "key": f"{LANE}:{rid}", "pick": f"WEATHER {tk} {side.upper()}",
               "ticker": tk, "side": side, "ask": lim, "fair_c": fair_c, "edge_c": edge, "stake": stake, "contracts": n,
               "intended_count": n, "mode": "demo", "src": LANE, "bet_type": LANE, "me_type": LANE, "lane": LANE,
               "shadow_rec_id": rid, "shadow_vwap": r.get("walked_vwap"), "shadow_edge": r.get("edge_after_fee"),
               "equity": round(equity, 2), "demo_ask_c": (dm.get("yes_ask") if side == "yes" else dm.get("no_ask")),
               "demo_ask_dollars": dm.get("yes_ask_dollars") if side == "yes" else dm.get("no_ask_dollars"), "reason": None}
        if DRY:
            print("WOULD ORDER", tk, side, n, "@", lim, f"fair {fair_c} edge {edge} stake ${stake}", "demo ask", rec["demo_ask_dollars"])
            rec.update(dry=True, reason="dry-run"); W.append(DECISIONS, rec)
            out["would"] += 1; placed += 1; continue
        try:
            resp = c.place_order(tk, side, n, lim, meta=rec, gate_meta=rec)
            rec["order"] = resp
            rec["filled_ioc"] = resp.get("filled_ioc")
            oid = resp.get("order_id")
            fq, fpx, ffee = W.order_fills(c, oid) if oid else (None, None, None)
            rec.update(fill_qty=fq, fill_avg_price=fpx, fill_fee=ffee, unfilled_ioc=(n - float(resp.get("filled_ioc") or 0)))
            placed += 1; out["orders"] += 1; block.add(tk)
            print("ORDER", tk, side, "qty", n, "limit", lim, "filled", fq, "avg", fpx, "unfilled(ioc)", rec["unfilled_ioc"],
                  "resting_rest", (resp.get("rest") or {}).get("count"))
        except ProdGateSkip as ex:
            rec["mode"] = "shadow"; rec["reason"] = f"prod_gate: {ex}"[:240]
            skip(rec["reason"]); continue
        except Exception as ex:
            rec["error"] = str(ex)[:200]; traceback.print_exc()
            skip(f"order error: {rec['error'][:80]}")
        W.append(W.LOG, rec); W.append(DECISIONS, rec)
        state[rid] = "ordered" if not rec.get("error") else rec["error"]
    json.dump(state, open(STATE, "w"))
    print(f"{LANE}:", json.dumps(out))


if __name__ == "__main__":
    main()
