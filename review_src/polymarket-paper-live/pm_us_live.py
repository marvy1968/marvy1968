"""Polymarket US PRODUCTION adapter (REAL MONEY) - 2026-11-10 live build. SHIPS DISABLED.
Runs ONLY inside the isolated venv /opt/polymarket-paper/live/venv (polymarket-us SDK; Ed25519 key-id + secret signing).
Keys: /opt/polymarket-paper/live/keys/pm_us.env  (POLYMARKET_KEY_ID=..., POLYMARKET_SECRET_KEY=...; chmod 600), absent today.
Orders: LIMIT. Default (POLY_LIVE_FILL_MODE=rest, 2026-11-26 Marvin): GOOD_TILL_CANCEL, leftover rests up to
POLY_LIVE_REST_SEC (default 45) then is cancelled. Revert to the old one-shot IOC path with POLY_LIVE_FILL_MODE=ioc.
Price convention (docs.polymarket.us): price.value is ALWAYS the long/YES price. Buying NO at X -> BUY_SHORT with price 1-X."""
import os, sys, time
from decimal import Decimal, ROUND_HALF_EVEN

HERE = os.path.dirname(os.path.abspath(__file__))
KEY_FILE = os.path.join(HERE, "keys", "pm_us.env")
API_BASE = "https://api.polymarket.us"
FEE_THETA = 0.095   # Tier 1 (< $10k 30-day taker volume) per docs.polymarket.us/fees; paper uses 0.0695 (days 1-7 / top tier)
TIF_IOC = "TIME_IN_FORCE_IMMEDIATE_OR_CANCEL"
TIF_GTC = "TIME_IN_FORCE_GOOD_TILL_CANCEL"
OPEN_STATES = (None, "MARKET_STATE_OPEN")
LIVE_STATES = ("ORDER_STATE_NEW", "ORDER_STATE_PARTIALLY_FILLED", "ORDER_STATE_PENDING_NEW", "ORDER_STATE_PENDING_RISK")
DONE_STATES = ("ORDER_STATE_FILLED", "ORDER_STATE_CANCELED", "ORDER_STATE_EXPIRED", "ORDER_STATE_REJECTED", "ORDER_STATE_REPLACED")
MIN_EDGE_DEFAULT = 0.10   # paper NBA live fills that reach this hook already cleared the 10c min (PM_NBA_LIVE_MIN10)
REST_SEC_DEFAULT = 45.0
REST_SEC_CEILING = 120.0  # typo cap; default stays 45


class NoProdKey(RuntimeError): pass


def _f(x, d=0.0):
    try:
        if isinstance(x, dict): x = x.get("value")
        return float(x)
    except (TypeError, ValueError):
        return d


def net_position(p):
    """Signed position size. Exchange payload: netPositionDecimal ("-0.1500") is exact; netPosition is an integer string
    that reads "0" for fractional fills (<1 contract). Use the decimal field, fall back to the integer one (2026-12-01)."""
    v = (p or {}).get("netPositionDecimal")
    return _f(v) if v not in (None, "") else _f((p or {}).get("netPosition"))


def make_client(key_id=None, secret=None, **kw):
    if "/opt/live-common" not in sys.path: sys.path.insert(0, "/opt/live-common")
    import livecore as LC
    if not (key_id and secret):
        env = LC.read_env(os.environ.get("PM_US_KEY_FILE", KEY_FILE))
        key_id, secret = env.get("POLYMARKET_KEY_ID"), env.get("POLYMARKET_SECRET_KEY")
    if not (key_id and secret):
        raise NoProdKey("Polymarket US key not installed (live/keys/pm_us.env)")
    from polymarket_us import PolymarketUS
    return PolymarketUS(key_id=key_id, secret_key=secret, api_base_url=API_BASE, **kw)


def long_price(side, price):
    """price paid for our side -> SDK price.value (long side)."""
    return round(float(price), 4) if side == "long" else round(1 - float(price), 4)


def _poly_env():
    """live.env plus POLY_LIVE_* / LIVE process-env overrides. Never returns secrets."""
    if "/opt/live-common" not in sys.path: sys.path.insert(0, "/opt/live-common")
    import livecore as LC
    ev = dict(LC.read_env(LC.paths("poly")["env"]))
    for k, v in os.environ.items():
        if k == "LIVE" or k.startswith("POLY_LIVE_"):
            ev[k] = v
    return ev


def fill_mode():
    """rest (default) or ioc (revert). Any other value is treated as rest."""
    m = str(_poly_env().get("POLY_LIVE_FILL_MODE") or "rest").strip().lower()
    return "ioc" if m == "ioc" else "rest"


def rest_sec():
    try:
        s = float(_poly_env().get("POLY_LIVE_REST_SEC") or REST_SEC_DEFAULT)
    except (TypeError, ValueError):
        s = REST_SEC_DEFAULT
    if s < 0:
        s = 0.0
    return min(s, REST_SEC_CEILING)


def improve_tick():
    raw = str(_poly_env().get("POLY_LIVE_IMPROVE_TICK", "0.01")).strip().lower()
    if raw in ("off", "0", "false", "no", ""):
        return 0.0
    try:
        v = float(raw)
    except (TypeError, ValueError):
        v = 0.01
    return v if v > 0 else 0.0


def min_edge():
    try:
        v = float(_poly_env().get("POLY_LIVE_MIN_EDGE") or MIN_EDGE_DEFAULT)
    except (TypeError, ValueError):
        v = MIN_EDGE_DEFAULT
    return v if v >= 0 else MIN_EDGE_DEFAULT


def rest_inline():
    """True in tests: finish the rest window in-process instead of spawning a watcher."""
    return str(_poly_env().get("POLY_LIVE_REST_INLINE") or "").strip().lower() in ("1", "true", "yes", "on")


def _fee_at(p):
    p = float(p)
    return FEE_THETA * p * (1 - p)


def adjust_limit_price(bet):
    """Maybe raise the buy limit 1 tick. Never above the 50c cap or fair - fee - min edge. Returns (price, why)."""
    src = float(bet["price"])
    if fill_mode() != "rest":
        return src, "ioc"
    tick = improve_tick()
    if tick <= 0:
        return src, "no_tick"
    px = round(src + tick, 4)
    if not 0 < px < 1:
        return src, "band"
    if "/opt/live-common" not in sys.path: sys.path.insert(0, "/opt/live-common")
    import livecore as LC
    cap_why = LC.price_cap_reason("poly", dict(bet, price=px))
    if cap_why:
        return src, "cap"
    fair = bet.get("fair")
    if fair is not None:
        if float(fair) - px - _fee_at(px) < min_edge() - 1e-12:
            return src, "min_edge"
    return px, "improved"


class PolyAdapter:
    venue = "poly"

    def __init__(self, client): self.c = client

    @classmethod
    def from_env(cls): return cls(make_client())

    def _bal(self):
        b = (self.c.account.balances() or {}).get("balances") or [{}]
        return b[0] if b else {}

    def cash(self):
        b = self._bal()
        return _f(b.get("buyingPower"), _f(b.get("currentBalance")))

    def positions_cost(self):
        out, cur = {}, None
        for _ in range(10):
            d = self.c.portfolio.positions(dict(limit=100, **({"cursor": cur} if cur else {}))) or {}
            for slug, p in (d.get("positions") or {}).items():
                if p.get("expired") or net_position(p) == 0: continue
                out[slug] = abs(_f(p.get("cost")))
            cur = d.get("nextCursor")
            if d.get("eof") or not cur: break
        return out

    def equity(self, cash=None):
        """buyingPower + open positions at cost: the same formula as livecore.reconcile (2026-12-01 Marvin).
        currentBalance is NOT used: it includes ~$1 of collateral per open short (NOT) contract, which inflated
        equity and the stored peak. `cash` is the adapter.cash() value the caller already read (buyingPower)."""
        c = float(self.cash()) if cash is None else float(cash)
        return c + sum(self.positions_cost().values())

    def position_resolutions(self, want=None, max_pages=5):
        """Read-only GET /v1/portfolio/activities (POSITION_RESOLUTION), newest first. Returns positionResolution dicts.
        Stops early once every slug in `want` has been seen."""
        out, seen, cur = [], set(), None
        for _ in range(max_pages):
            q = dict(limit=100, types=["ACTIVITY_TYPE_POSITION_RESOLUTION"], sortOrder="SORT_ORDER_DESCENDING")
            if cur: q["cursor"] = cur
            d = self.c.portfolio.activities(q) or {}
            for a in d.get("activities") or []:
                pr = a.get("positionResolution") or {}
                if pr.get("marketSlug"):
                    out.append(pr); seen.add(pr["marketSlug"])
            if want is not None and set(want) <= seen: break
            cur = d.get("nextCursor")
            if d.get("eof") or not cur: break
        return out

    def fee(self, p):
        """Per-contract taker fee (exact). Used for sizing."""
        return FEE_THETA * p * (1 - p)

    def order_fee(self, n, p):
        """Taker fee on n contracts at price p: 0.095*C*p*(1-p), nearest cent, ties to even (docs.polymarket.us/fees)."""
        exact = Decimal(str(FEE_THETA)) * Decimal(str(n)) * Decimal(str(p)) * (1 - Decimal(str(p)))
        return float(exact.quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN))

    def adjust_limit(self, bet):
        return adjust_limit_price(bet)

    def market_open(self, slug):
        try:
            md = (self.c.markets.bbo(slug) or {}).get("marketData") or {}
        except Exception as ex:
            return False, f"bbo {type(ex).__name__}"
        st = md.get("state")
        if st not in OPEN_STATES:
            return False, f"market {st}"
        return True, None

    def quote_ok(self, bet):
        md = (self.c.markets.bbo(bet["market"]) or {}).get("marketData") or {}
        if md.get("state") not in OPEN_STATES: return False, f"market {md.get('state')}"
        if fill_mode() == "rest":
            # Rest is the point: post a limit even when the take price is above our bid.
            return True, None
        a, b = _f(md.get("bestAsk"), None), _f(md.get("bestBid"), None)
        px = a if bet["side"] == "long" else (None if b is None else round(1 - b, 4))
        if px is None: return False, "no quote"
        if px > float(bet["price"]) + 1e-9: return False, f"live price {px} > model price {bet['price']}"
        return True, None

    def _create_limit(self, bet, n, tif, cancel_leftover=False):
        """POST /v1/orders LIMIT (existing endpoint). tif is a TimeInForce literal from the SDK types."""
        slug = bet["market"]
        params = {"marketSlug": slug, "intent": "ORDER_INTENT_BUY_LONG" if bet["side"] == "long" else "ORDER_INTENT_BUY_SHORT",
                  "type": "ORDER_TYPE_LIMIT", "price": {"value": f"{long_price(bet['side'], bet['price']):.4f}", "currency": "USD"},
                  "quantity": int(n), "tif": tif,
                  "manualOrderIndicator": "MANUAL_ORDER_INDICATOR_AUTOMATIC", "synchronousExecution": True, "maxBlockTime": "5"}
        r = self.c.orders.create(params) or {}
        oid = r.get("id"); ex = r.get("executions") or []
        filled = sum(_f(e.get("lastShares")) for e in ex if e.get("type") in ("EXECUTION_TYPE_PARTIAL_FILL", "EXECUTION_TYPE_FILL"))
        notional = sum(_f(e.get("lastShares")) * _f(e.get("lastPx")) for e in ex if e.get("type") in ("EXECUTION_TYPE_PARTIAL_FILL", "EXECUTION_TYPE_FILL"))
        state, leaves = None, None
        try:
            o = (self.c.orders.retrieve(oid) or {}).get("order") or {}
            state = o.get("state"); cq = _f(o.get("cumQuantity"), None)
            if cq is not None: filled = cq
            leaves = _f(o.get("leavesQuantity"), None)
            if cancel_leftover and (leaves or 0) > 0 and state in LIVE_STATES:
                self.c.orders.cancel(oid, {"marketSlug": slug}); state = (state or "") + "->cancel_sent"
            avg = _f(o.get("avgPx"), None)
            if avg: notional = avg * filled
        except Exception:
            pass
        lp = (notional / filled) if filled else None
        avg_paid = None if lp is None else (lp if bet["side"] == "long" else round(1 - lp, 4))
        return {"order_id": oid, "filled": filled, "avg_price": avg_paid if avg_paid is not None else float(bet["price"]),
                "leaves": leaves, "raw": {"state": state, "n_exec": len(ex)}, "params": params}

    def buy_ioc(self, bet, n):
        """Old one-shot path. Leftover is cancelled immediately. Used when POLY_LIVE_FILL_MODE=ioc."""
        return self._create_limit(bet, n, TIF_IOC, cancel_leftover=True)

    def place_buy(self, bet, n):
        """Dispatch: ioc or GTC rest. Rest does not cancel leftover here; execute/finisher does."""
        if fill_mode() == "ioc":
            return self.buy_ioc(bet, n)
        o = self._create_limit(bet, n, TIF_GTC, cancel_leftover=False)
        leaves = o.get("leaves")
        state = (o.get("raw") or {}).get("state")
        fully = (leaves is not None and leaves <= 1e-12) or state in ("ORDER_STATE_FILLED",)
        if fully or not o.get("order_id"):
            return o
        if rest_inline():
            return self.finish_rest(o["order_id"], bet["market"], bet["side"],
                                    deadline=time.time() + rest_sec(), fallback_fill=o)
        return dict(o, resting=True, rest_sec=rest_sec(), rest_until=time.time() + rest_sec())

    def _read_order(self, oid, side, fallback_price):
        o = (self.c.orders.retrieve(oid) or {}).get("order") or {}
        filled = _f(o.get("cumQuantity"), 0.0)
        leaves = _f(o.get("leavesQuantity"), 0.0)
        state = o.get("state")
        avg = _f(o.get("avgPx"), None)
        if avg is None:
            avg_paid = float(fallback_price)
        else:
            avg_paid = avg if side == "long" else round(1 - avg, 4)
        return {"order": o, "filled": filled, "leaves": leaves, "state": state, "avg_price": avg_paid}

    def _cancel_if_open(self, oid, slug, state, leaves):
        if (leaves or 0) > 1e-12 and state in LIVE_STATES:
            self.c.orders.cancel(oid, {"marketSlug": slug})
            return (state or "") + "->cancel_sent"
        return state

    def finish_rest(self, oid, slug, side, deadline, fallback_fill=None, sleep=None, kill_check=None):
        """Poll an open GTC order until deadline, market close, fill, or kill; then cancel remainder.
        Uses retrieve / cancel / bbo — already-used SDK methods, no new endpoints."""
        sleep = time.sleep if sleep is None else sleep
        if "/opt/live-common" not in sys.path: sys.path.insert(0, "/opt/live-common")
        import livecore as LC
        px0 = float((fallback_fill or {}).get("avg_price") or 0) or 0.0
        last = {"filled": float((fallback_fill or {}).get("filled") or 0), "avg_price": px0 or 0.0,
                "leaves": (fallback_fill or {}).get("leaves"), "state": (fallback_fill or {}).get("raw", {}).get("state"),
                "order_id": oid, "raw": dict((fallback_fill or {}).get("raw") or {})}
        why = "window"
        try:
            while True:
                if kill_check is None:
                    kr = LC.kill_reason("poly")
                else:
                    kr = kill_check()
                if kr:
                    why = "kill"; break
                open_ok, open_why = self.market_open(slug)
                if not open_ok:
                    why = open_why or "market_closed"; break
                try:
                    cur = self._read_order(oid, side, last.get("avg_price") or px0)
                    last.update(filled=cur["filled"], leaves=cur["leaves"], state=cur["state"], avg_price=cur["avg_price"])
                    last["raw"] = dict(last.get("raw") or {}, state=cur["state"])
                    if cur["state"] in DONE_STATES or (cur["leaves"] is not None and cur["leaves"] <= 1e-12):
                        why = "done"; break
                except Exception as ex:
                    last["raw"] = dict(last.get("raw") or {}, poll_err=f"{type(ex).__name__}")
                now = time.time()
                if now >= float(deadline) - 1e-9:
                    why = "window"; break
                sleep(min(2.0, max(0.05, float(deadline) - now)))
        finally:
            try:
                cur = self._read_order(oid, side, last.get("avg_price") or px0)
                last.update(filled=cur["filled"], leaves=cur["leaves"], state=cur["state"], avg_price=cur["avg_price"])
                state = self._cancel_if_open(oid, slug, cur["state"], cur["leaves"])
                try:
                    cur2 = self._read_order(oid, side, last.get("avg_price") or px0)
                    last.update(filled=cur2["filled"], leaves=cur2["leaves"], state=cur2["state"], avg_price=cur2["avg_price"])
                    state = cur2["state"] or state
                except Exception:
                    pass
                last["raw"] = dict(last.get("raw") or {}, state=state, rest_why=why)
            except Exception as ex:
                last["raw"] = dict(last.get("raw") or {}, rest_why=why, finish_err=f"{type(ex).__name__}")
        last["resting"] = False
        last["rest_why"] = why
        last["order_id"] = oid
        if not last.get("avg_price"):
            last["avg_price"] = px0
        return last

    def cancel_all(self):
        return (self.c.orders.cancel_all() or {}).get("canceledOrderIds")


# ---- settle rows from exchange position resolutions (2026-12-01 Marvin). Append-only; never rewrites order rows. ----
SETTLE_EV = "settle"
SETTLE_SRC = "exchange_position_resolution"
_RES_SIDE = {"POSITION_RESOLUTION_SIDE_LONG": "long", "POSITION_RESOLUTION_SIDE_SHORT": "short"}


def _qty(pos):
    return net_position(pos)


def filled_orders_by_market(rows):
    """ev=order rows with filled > 0 that are final (not resting), grouped by market slug."""
    out = {}
    for r in rows:
        if r.get("ev") == "order" and r.get("market") and r.get("status") != "resting" and _f(r.get("filled")) > 0:
            out.setdefault(r["market"], []).append(r)
    return out


def settled_markets(rows):
    """slug -> settle_id for markets that already have a settle row."""
    return {r.get("market_slug"): r.get("settle_id") for r in rows if r.get("ev") == SETTLE_EV and r.get("market_slug")}


def pending_settle_markets(rows):
    """Markets with final filled live orders and no settle row yet."""
    done = settled_markets(rows); resting = {r.get("market") for r in rows if r.get("ev") == "order" and r.get("status") == "resting"}
    return sorted(m for m in filled_orders_by_market(rows) if m not in done and m not in resting)


def parse_resolution(pr):
    """positionResolution -> money facts. cost = exchange cost incl. fees; pnl = payout - cost (net of fees)."""
    b, a = pr.get("beforePosition") or {}, pr.get("afterPosition") or {}
    net = _qty(b)
    cost = abs(_f(b.get("cost")))
    fees = abs(_f(b.get("fees")))
    base = _f(b.get("baseCost"), None)
    base = abs(base) if base is not None else round(cost - fees, 4)
    realized = _f(a.get("realized")) - _f(b.get("realized"))
    payout = round(realized + base, 4)
    return {"slug": pr.get("marketSlug"), "qty": round(abs(net), 4), "our_side": "short" if net < 0 else ("long" if net > 0 else None),
            "resolved_side": _RES_SIDE.get(pr.get("side")), "exch_cost": round(cost, 4), "exch_fees": round(fees, 4),
            "exch_base_cost": round(base, 4), "exch_realized": round(realized, 4), "payout": payout,
            "pnl": round(payout - cost, 4), "resolved_ts": pr.get("updateTime")}


def build_settle_rows(rows, resolutions, only=None, backfill=False, qty_tol=0.011):
    """Pure. Returns (new_settle_rows, skipped[{market, why}]). Idempotent: markets that already have a settle row,
    or whose order ids already appear in one, are never settled again. Ambiguous resolutions are skipped, not guessed."""
    orders = filled_orders_by_market(rows)
    done = settled_markets(rows)
    done_oids = {o for r in rows if r.get("ev") == SETTLE_EV for o in (r.get("order_ids") or [])}
    by_slug = {}
    for pr in resolutions:
        by_slug.setdefault(pr.get("marketSlug"), []).append(pr)
    new, skipped = [], []
    for slug in sorted(by_slug):
        if slug not in orders or slug in done or (only is not None and slug not in only):
            continue
        ords = orders[slug]
        oids = [o.get("order_id") for o in ords if o.get("order_id")]
        if any(o in done_oids for o in oids):
            continue
        def skip(why): skipped.append({"market": slug, "why": why})
        prs = by_slug[slug]
        if len({p.get("updateTime") for p in prs}) > 1:
            skip(f"{len(prs)} resolutions"); continue
        f = parse_resolution(prs[0])
        sides = {o.get("side") for o in ords}
        led_qty = round(sum(_f(o.get("filled")) for o in ords), 4)
        if f["resolved_side"] is None:
            skip(f"resolution side {prs[0].get('side')}"); continue
        if f["our_side"] is None or f["qty"] <= 0:
            skip("no exchange position before resolution"); continue
        if sides != {f["our_side"]}:
            skip(f"ledger side {sorted(map(str, sides))} != exchange {f['our_side']}"); continue
        if abs(led_qty - f["qty"]) > qty_tol:
            skip(f"qty ledger {led_qty} != exchange {f['qty']}"); continue
        win = f["resolved_side"] == f["our_side"]
        expect = f["qty"] if win else 0.0
        if abs(f["payout"] - expect) > max(0.02, 0.01 * f["qty"]):
            skip(f"payout {f['payout']} != expected {expect}"); continue
        new.append({"ev": SETTLE_EV, "settle_id": f"poly-res:{slug}:{f['resolved_ts']}", "market_slug": slug,
                    "order_ids": oids, "lane": ords[0].get("lane"), "our_side": f["our_side"], "resolved_side": f["resolved_side"],
                    "result": "win" if win else "loss", "qty": f["qty"], "ledger_filled": led_qty,
                    "exch_cost": f["exch_cost"], "exch_fees": f["exch_fees"], "exch_base_cost": f["exch_base_cost"],
                    "ledger_est_cost": round(sum(_f(o.get("est_cost")) for o in ords), 4),
                    "payout": f["payout"], "pnl": f["pnl"], "exch_realized": f["exch_realized"],
                    "resolved_ts": f["resolved_ts"], "source": SETTLE_SRC, "backfill": bool(backfill)})
        done[slug] = new[-1]["settle_id"]; done_oids.update(oids)
    return new, skipped
