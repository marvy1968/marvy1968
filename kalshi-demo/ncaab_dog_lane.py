#!/usr/bin/env python3
"""2026-12-06 (Marvin approved 'ok' at 10:36 AM CT): Kalshi DEMO-only lane kalshi_demo_ncaab_dog.

Bets only the underdog side of Marv men's NCAAB (college basketball) spread picks — the side
taking the points (pick line > 0, which historically maps to Kalshi side 'no'). Favorites,
moneylines, totals, and WCBB are ignored. Does not turn on KALSHI_MARV_CBB_TRADE, so the
existing marv_cbb track-only logger is unchanged.

Same stake and caps as other Kalshi demo lanes: $50 / order (max_stake_usd), max 5 orders per
run, 10-90c band, side_guard / ticker dedupe, autogate daily 3% / weekly 8% / 15% drawdown
stops, DEMO_AUTO + demo key, prod_gate on place_order (demo host only). No extra model-edge
filter: the approved change is the side filter only (the track-only study was all listed
underdog spreads, ~53c, not an edge-gated subset). fair_c is logged but not passed into
prod_gate, so that gate uses prod ask <= demo limit rather than min_edge_cents.

Off: KALSHI_NCAAB_DOG_TRADE=off | data/KALSHI_NCAAB_DOG_TRADE_OFF
DRY=1 prints only, no orders.
"""
import json, os, re, sys, traceback
from datetime import datetime
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import autogate as ag
import me_kalshi as MK
import type_gate as TG
import yaml
import side_guard as SG
from kalshi_demo import KalshiDemo
import marv_cbb_kalshi as CBB

try:
    from prod_gate import ProdGateSkip
except Exception:
    class ProdGateSkip(RuntimeError):
        pass

LANE = "kalshi_demo_ncaab_dog"
SWITCH = "KALSHI_NCAAB_DOG_TRADE"
REST_MAX_AGE_S = 300   # 2026-12-10: leftovers are meant to live 5 min
LOG = os.path.join(HERE, "data", "demo_log.jsonl")
DECISIONS = os.path.join(HERE, "data", "ncaab_dog_decisions.jsonl")
CT = ZoneInfo("America/Chicago")
LINE_RE = re.compile(r"([+-]\d+(?:\.\d+)?)\s*$")
_G = {}


def _on():
    return MK._sw(SWITCH)


def _line(e):
    m = LINE_RE.search(str(e.get("pick") or ""))
    if m:
        try:
            return float(m.group(1))
        except Exception:
            pass
    try:
        return float(e.get("line"))
    except Exception:
        return None


def is_ncaab_spread_dog(e):
    """Men's NCAAB spread underdog (taking points). Rejects WCBB / favs / other markets."""
    if (e or {}).get("sport") != "ncaab":
        return False
    mk = (e.get("market") or "").lower()
    if mk not in ("spread", "spreads"):
        return False
    ln = _line(e)
    return ln is not None and ln > 0


def _guard(c):
    if _G:
        return _G
    cfg = yaml.safe_load(open(os.path.join(HERE, "kalshi_demo.yaml")))
    gcfg = ag.load_cfg(os.path.join(HERE, "autogate.yaml"))
    st = ag.load_state()
    today = datetime.now(CT).date()
    rows = [json.loads(l) for l in open(LOG)] if os.path.exists(LOG) else []
    settled = [{"pnl": r.get("pnl"), "bet_date": r.get("date")} for r in rows if r.get("mode") == "demo"]
    try:
        settled += [{"pnl": g.get("pnl"), "bet_date": g.get("date")}
                    for g in map(json.loads, open(os.path.join(HERE, "data", "results.jsonl")))]
    except Exception:
        pass
    kill = ag.kill_check(settled, gcfg, st, today) or (
        "manual KILL file" if os.path.exists(os.path.join(HERE, "KILL")) else None
    )
    skip = {r.get("ticker") for r in rows
            if r.get("date") == today.isoformat() and r.get("mode") == "demo"
            and r.get("order") and not r.get("error")}
    try:
        skip |= {mp.get("ticker") for mp in (c.positions().get("market_positions") or [])
                 if float(mp.get("position_fp") or 0) != 0}
    except Exception:
        pass
    _G.update(cfg=cfg, kill=kill, skip=skip, sides=SG.held_sides(rows, SG.all_tickers(rows, skip)),
              placed=0, LOG=LOG)
    return _G


def _append(path, rec):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a") as fh:
        fh.write(json.dumps(rec, default=str) + "\n")


def maybe_order(c, e, m, rec, DRY):
    """Place a Kalshi DEMO order for a qualifying underdog. Returns reason (None = ordered / would)."""
    g = _guard(c)
    cfg = g["cfg"]
    side = m.get("side")
    if side != "no":
        return f"mapped side {side} is not no (plus-line expected no); skip"
    if g["kill"]:
        return f"kill: {g['kill']}"
    if not (cfg.get("DEMO_AUTO") and c.has_key):
        return "DEMO_AUTO off / no key"
    if m["ticker"] in g["skip"]:
        return "ticker held / bought today"
    sk = SG.side_key(m["ticker"], e.get("pick"))
    if sk and sk in g["sides"]:
        return "double dip: game+side held"
    try:
        mk = MK._normalize_market(c._req("GET", f"/markets/{m['ticker']}").get("market", {}))
        ask = MK.PF.side_ask(mk, side)
        status = mk.get("status")
    except Exception:
        ask, status = rec.get("ask"), "unknown"
    if status not in ("active", "open", "unknown"):
        return f"market {status}"
    if not ask or not 10 <= int(ask) <= 90:
        return f"ask {ask} outside 10-90c"
    if g["placed"] >= cfg["max_orders_per_run"]:
        return "max orders this run"
    stake = min(float(CBB.STAKE), float(cfg.get("max_stake_usd", CBB.STAKE)))
    n = max(1, int(stake * 100 // int(ask)))
    rec.update(ask=int(ask), stake=stake, contracts=n, side=side, ts=datetime.now(CT).isoformat(),
               key=f"{LANE}:{e.get('key')}", mode="demo", src=LANE, bet_type=LANE, me_type=LANE,
               lane=LANE, reason=None)
    # Do not pass fair_c into place_order: prod_gate would then apply min_edge_cents and
    # change the approved underdog-only set. Gate uses prod ask <= demo limit instead.
    gate_meta = {k: rec.get(k) for k in ("src", "bet_type", "lane", "me_type", "pick", "ticker", "key")
                 if rec.get(k) is not None}
    if DRY:
        print("WOULD ORDER", m["ticker"], side, n, "@", ask, rec.get("pick"))
        rec["dry"] = True
        rec["reason"] = "dry-run"
        _append(DECISIONS, rec)
        return None
    try:
        # 2026-12-10: rest_meta=rec tags a partial fill's leftover with this lane (demo_log rest row); gate input unchanged
        rec["order"] = c.place_order(m["ticker"], side, n, int(ask), gate_meta=gate_meta, rest_meta=rec)
        g["placed"] += 1
        g["skip"].add(m["ticker"])
        if sk:
            g["sides"].add(sk)
    except ProdGateSkip as ex:
        rec["mode"] = "shadow"
        rec["reason"] = f"prod_gate: {ex}"[:240]
        rec["error"] = rec["reason"]
        _append(LOG, rec)
        _append(DECISIONS, rec)
        return rec["reason"]
    except Exception as ex:
        rec["error"] = str(ex)[:200]
        _append(LOG, rec)
        _append(DECISIONS, rec)
        return "order error"
    _append(LOG, rec)
    _append(DECISIONS, rec)
    return None if not rec.get("error") else "order error"


def main():
    DRY = os.environ.get("DRY") == "1"
    if not _on() and not DRY:
        print(f"{SWITCH} off")
        return
    c = KalshiDemo()
    if not DRY and c.has_key:   # 2026-12-10: cancel this lane's own leftovers older than 5 min (demo host only)
        try:
            sw = c.sweep_resting(max_age_s=REST_MAX_AGE_S, lanes={LANE})
            if sw: print("rest sweep:", sw)
        except Exception as ex:
            print("rest sweep err", str(ex)[:160])
    today = datetime.now(CT).date().isoformat()
    ents = CBB.load_entries()
    meta = CBB.load_meta(ents)
    now = datetime.now(CT)
    out = {
        "lane": LANE, "dry": DRY, "switch_on": _on(), "candidates": 0, "dogs": 0, "favs_skipped": 0,
        "other_skipped": 0, "started": 0, "not_listed": 0, "no_price": 0, "orders": 0, "would": 0,
    }
    reasons = {}
    would = []
    for e in ents:
        try:
            if datetime.fromisoformat(str(e["start"]).replace("Z", "+00:00")) <= now:
                if is_ncaab_spread_dog(e):
                    out["started"] += 1
                continue
        except Exception:
            pass
        e = CBB._attach(dict(e), meta)
        if (e.get("sport") == "ncaab" and (e.get("market") or "").lower() in ("spread", "spreads")
                and not is_ncaab_spread_dog(e)):
            out["favs_skipped"] += 1
            continue
        if not is_ncaab_spread_dog(e):
            out["other_skipped"] += 1
            continue
        out["dogs"] += 1
        out["candidates"] += 1
        e2 = dict(e, me_type="marv_predict", sport=e.get("sport"), league=e.get("sport"))
        m, why = CBB._map(e2, c)
        if not m:
            out["not_listed"] += 1
            reasons[str(why)] = reasons.get(str(why), 0) + 1
            print("NOT_LISTED", e.get("pick"), e.get("away"), "@", e.get("home"), why)
            _append(DECISIONS, {"ts": datetime.now(CT).isoformat(), "date": today, "lane": LANE,
                                "pick": e.get("pick"), "home": e.get("home"), "away": e.get("away"),
                                "start": e.get("start"), "reason": f"not_listed: {why}", "dry": DRY})
            continue
        if m.get("side") != "no":
            msg = f"mapped side {m.get('side')} != no; skip"
            print("SKIP", e.get("pick"), m.get("ticker"), msg)
            out["not_listed"] += 0
            reasons[msg] = reasons.get(msg, 0) + 1
            _append(DECISIONS, {"ts": datetime.now(CT).isoformat(), "date": today, "lane": LANE,
                                "pick": e.get("pick"), "ticker": m.get("ticker"), "side": m.get("side"),
                                "reason": msg, "dry": DRY})
            continue
        # map_alert stores the ask to buy the chosen side in yes_ask (including side==no)
        ask = m.get("yes_ask")
        if not ask or not (1 <= int(ask) <= 99):
            out["no_price"] += 1
            print("NO_PRICE", e.get("pick"), m.get("ticker"))
            continue
        ask = int(ask)
        rec = {
            "date": today, "type": LANE, "pick": e.get("pick"), "ticker": m["ticker"], "side": m["side"],
            "ask": ask, "contracts": max(1, int(CBB.STAKE * 100 // ask)), "stake": CBB.STAKE,
            "fair_c": round(100 * float(e.get("p") or 0)) if e.get("p") is not None else None,
            "league": e.get("sport"), "market": e.get("market"), "src": LANE, "event_id": e.get("event_id"),
            "home": e.get("home"), "away": e.get("away"), "start": e.get("start"),
        }
        try:
            why_t = maybe_order(c, e, m, rec, DRY)
        except Exception as x:
            why_t = f"trade err {str(x)[:80]}"
            traceback.print_exc()
        if why_t is None:
            out["would" if DRY else "orders"] += 1
            would.append({"pick": e.get("pick"), "ticker": m["ticker"], "side": m["side"], "ask": rec.get("ask"),
                          "home": e.get("home"), "away": e.get("away"), "start": e.get("start")})
            print("ORDER" if not DRY else "WOULD", rec.get("pick"), rec.get("ticker"), rec.get("side"), rec.get("ask"),
                  e.get("away"), "@", e.get("home"))
        else:
            tag = "skip:" + str(why_t).split(" ")[0]
            out[tag] = out.get(tag, 0) + 1
            print("SKIP", rec.get("pick"), rec.get("ticker"), why_t)
            _append(DECISIONS, dict(rec, ts=datetime.now(CT).isoformat(), reason=why_t, dry=DRY, lane=LANE))
    if reasons:
        out["not_listed_why"] = reasons
    out["would_bets"] = would
    print("ncaab_dog_lane:", json.dumps(out, default=str))


if __name__ == "__main__":
    main()
