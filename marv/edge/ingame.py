"""In-game edge gate: turns ANY pacer's probability into a bet / no-bet decision with the protections our tests proved
necessary. Paper / shadow only: it decides and logs, it never places an order.

Every live test this project ran failed in one of the same few ways (Ralf's Dec 4 briefing + the v3 forward test):
probabilities too high, edges that were really cheap-contract harvesting, stale or wide quotes, and an edge that
vanished as the market got more liquid. The gate addresses each one:

  1. market blend    p = sigmoid(w * logit(p_pacer) + (1 - w) * logit(mid)). w = 0.25 until the pacer has 300 graded
                     contracts (the blend toward the market was "the best pricing layer we have" in Ralf's tests), then
                     w = fit_weight(): how much the pacer earns next to the market (Benter). A pacer with no information
                     gets w near 0 and stops betting by itself.
  2. quote quality   bid and ask present, gap <= MAX_GAP, quote refreshed after the event that changed the state (the
                     break), not older than MAX_AGE seconds.
  3. longshot guard  never buy a side priced below MIN_PRICE (favourite-longshot bias: Kalshi contracts under 10c lose
                     over 60% for takers). This rejects the cheap contracts noisy rules were harvesting.
  4. fee-aware edge  taker: p - ask - 0.07 p (1 - p). Maker alternative: the resting price that keeps the edge after the
                     maker fee 0.0175 p (1 - p).
  5. placebo twin    each decision also records the decision a placebo would make (the same p - mid gap drawn at random
                     from the gate's own recent history). The live record is always judged against its placebo.
  6. dose response   report() splits graded results by edge size. A real edge earns more as the edge grows; when it
                     does not, or the placebo does as well, report() says so.
  7. sizing          fractional Kelly on the blended probability, capped.
"""

from __future__ import annotations

import json
import math
import random
from collections import deque
from dataclasses import dataclass
from pathlib import Path

TAKER, MAKER = 0.07, 0.0175


@dataclass
class GateConfig:
    weight: float = 0.25        # weight of the pacer in the logit blend with the market mid
    min_edge: float = 0.05      # taker edge after fee, dollars per $1 contract
    min_edge_maker: float = 0.03
    min_price: float = 0.15     # longshot guard: no side bought below this price
    max_price: float = 0.90
    max_gap: float = 0.06
    max_age_s: float = 90.0     # quote must be this fresh (seconds) and newer than the state change
    kelly_fraction: float = 0.25
    max_stake_frac: float = 0.01
    placebo_seed: int = 7


def _logit(p: float) -> float:
    p = min(max(p, 1e-6), 1 - 1e-6)
    return math.log(p / (1 - p))


def _sig(x: float) -> float:
    return 1 / (1 + math.exp(-x))


def fee(p: float, rate: float = TAKER) -> float:
    return rate * p * (1 - p)


class EdgeGate:
    def __init__(self, cfg: GateConfig = GateConfig()):
        self.cfg = cfg
        self.gaps = deque(maxlen=2000)  # recent (p_pacer - mid) gaps, for the placebo twin
        self.rng = random.Random(cfg.placebo_seed)

    def _side(self, p: float, bid: float, ask: float) -> tuple[str | None, float, float, float]:
        """Best taker side for probability p: (side, price, cost, edge)."""
        no_price = 1 - bid
        e_yes = p - ask - fee(ask)
        e_no = (1 - p) - no_price - fee(no_price)
        if e_yes >= e_no:
            return "yes", ask, ask + fee(ask), e_yes
        return "no", no_price, no_price + fee(no_price), e_no

    def _ok_price(self, price: float) -> bool:
        return self.cfg.min_price <= price <= self.cfg.max_price

    def decide(self, p_pacer: float, bid: float | None, ask: float | None, quote_ts: float | None = None,
               state_ts: float | None = None, now_ts: float | None = None, bankroll: float = 1000.0, **ctx) -> dict:
        """One contract. Returns the decision record (decision: buy_yes / buy_no / post_yes / post_no / skip)."""
        c = self.cfg
        rec = {**ctx, "p_pacer": p_pacer, "bid": bid, "ask": ask, "decision": "skip"}
        if bid is None or ask is None or not 0 < bid < ask < 1:
            rec["reason"] = "no two-sided quote"
            return rec
        if ask - bid > c.max_gap:
            rec["reason"] = f"gap {ask - bid:.2f} > {c.max_gap}"
            return rec
        if state_ts is not None and quote_ts is not None and quote_ts < state_ts:
            rec["reason"] = "quote older than the state change"
            return rec
        if now_ts is not None and quote_ts is not None and now_ts - quote_ts > c.max_age_s:
            rec["reason"] = "quote stale"
            return rec
        mid = (bid + ask) / 2
        p = _sig(c.weight * _logit(p_pacer) + (1 - c.weight) * _logit(mid))
        self.gaps.append(p_pacer - mid)
        side, price, cost, edge = self._side(p, bid, ask)
        rec.update(mid=mid, p=round(p, 4), side=side, price=price, edge=round(edge, 4))
        # placebo twin: a random gap from the gate's own history, same blend, same rules
        pg = mid + self.rng.choice(list(self.gaps))
        pp = _sig(c.weight * _logit(min(max(pg, 1e-4), 1 - 1e-4)) + (1 - c.weight) * _logit(mid))
        ps, pprice, pcost, pedge = self._side(pp, bid, ask)
        rec["placebo"] = {"side": ps, "price": pprice, "cost": round(pcost, 4),
                          "bet": bool(pedge >= c.min_edge and self._ok_price(pprice))}
        if not self._ok_price(price):
            rec["reason"] = f"{side} price {price:.2f} outside {c.min_price}-{c.max_price} (longshot guard)"
            return rec
        if edge >= c.min_edge:
            b = (1 - cost) / cost
            f = (p * b - (1 - p)) / b if side == "yes" else ((1 - p) * b - p) / b
            stake = round(max(0.0, min(f * c.kelly_fraction, c.max_stake_frac)) * bankroll, 2)
            rec.update(decision=f"buy_{side}", cost=round(cost, 4), stake=stake)
            return rec
        # maker: rest one cent better than the current best on our side, if the edge holds after the maker fee
        pw = p if side == "yes" else 1 - p
        px = round((bid if side == "yes" else 1 - ask) + 0.01, 2)
        if self._ok_price(px) and px < price and pw - px - fee(px, MAKER) >= c.min_edge_maker:
            rec.update(decision=f"post_{side}", price=px, cost=round(px + fee(px, MAKER), 4),
                       edge=round(pw - px - fee(px, MAKER), 4))
            return rec
        rec["reason"] = f"edge {edge:+.3f} below {c.min_edge}"
        return rec


def fit_weight(rows: list[tuple[float, float, bool]], min_rows: int = 300, default: float = 0.25) -> float:
    """Benter-style: how much the pacer deserves next to the market. rows = (p_pacer, mid, won_yes) for graded contracts
    (every contract the gate saw, not only bets). Fits P(yes) = sigmoid(a * logit(p_pacer) + b * logit(mid)) by Newton's
    method and returns w = a / (a + b), clipped to [0, 1]. Below min_rows it returns the default (0.25)."""
    import numpy as np
    if len(rows) < min_rows:
        return default
    X = np.array([[_logit(p), _logit(m)] for p, m, _ in rows])
    y = np.array([1.0 if w else 0.0 for _, _, w in rows])
    beta = np.array([0.0, 1.0])
    for _ in range(50):
        z = 1 / (1 + np.exp(-(X @ beta)))
        g = X.T @ (y - z)
        H = -(X * (z * (1 - z))[:, None]).T @ X - 1e-6 * np.eye(2)
        step = np.linalg.solve(H, g)
        beta = beta - step
        if np.max(np.abs(step)) < 1e-9:
            break
    a, b = max(beta[0], 0.0), max(beta[1], 0.0)
    return float(min(max(a / (a + b), 0.0), 1.0)) if a + b > 0 else default


def settle(rec: dict, won_yes: bool) -> dict:
    """Profit per $1 contract for the decision and for its placebo twin (posts count only if they were filled: pass
    rec['filled'] = True for those)."""
    out = dict(rec)
    d = rec.get("decision", "skip")
    if d.startswith("buy") or (d.startswith("post") and rec.get("filled")):
        win = won_yes if rec["side"] == "yes" else not won_yes
        out["pnl"] = round((1.0 if win else 0.0) - rec["cost"], 4)
    pl = rec.get("placebo") or {}
    if pl.get("bet"):
        win = won_yes if pl["side"] == "yes" else not won_yes
        out["placebo_pnl"] = round((1.0 if win else 0.0) - pl["cost"], 4)
    return out


def report(graded: list[dict]) -> dict:
    """ROI vs its placebo twin, ROI by edge band (dose response), and a plain verdict. Needs 100+ settled bets."""
    bets = [r for r in graded if "pnl" in r]
    pl = [r for r in graded if "placebo_pnl" in r]

    def roi(rows, key, cost_key):
        c = sum(r[cost_key] if cost_key in r else r["placebo"]["cost"] for r in rows)
        return (sum(r[key] for r in rows) / c) if c else None

    out = {"bets": len(bets), "roi": roi(bets, "pnl", "cost"), "placebo_bets": len(pl),
           "placebo_roi": roi(pl, "placebo_pnl", "_none"), "bands": []}
    for lo, hi in ((0.0, 0.05), (0.05, 0.08), (0.08, 0.12), (0.12, 1.0)):
        rows = [r for r in bets if lo <= r["edge"] < hi]
        out["bands"].append({"edge": f"{lo:.2f}-{hi:.2f}", "n": len(rows), "roi": roi(rows, "pnl", "cost")})
    if bets:  # 90% range of the ROI (bet-level normal approximation)
        import statistics
        costs = sum(r["cost"] for r in bets)
        per = [r["pnl"] / r["cost"] for r in bets]
        se = statistics.pstdev(per) / math.sqrt(len(per)) if len(per) > 1 else 1.0
        out["roi_lo"], out["roi_hi"] = out["roi"] - 1.645 * se, out["roi"] + 1.645 * se
    rois = [b["roi"] for b in out["bands"] if b["n"] >= 30 and b["roi"] is not None]
    dose = len(rois) >= 2 and all(b >= a - 0.01 for a, b in zip(rois, rois[1:]))
    beats = out["roi"] is not None and out["placebo_roi"] is not None and out["roi"] > out["placebo_roi"]
    if len(bets) < 100:
        out["verdict"] = f"too early ({len(bets)} of 100 settled bets)"
    elif out["roi"] > 0 and beats and dose and out["roi_lo"] > 0:
        out["verdict"] = "edge: positive with a 90% range above 0, beats its placebo, grows with edge size (paper; confirm with CLV)"
    elif out["roi"] > 0 and beats and dose:
        out["verdict"] = "promising: positive, beats its placebo, grows with edge size, but the 90% range includes 0"
    else:
        why = [w for w, bad in (("ROI not positive", out["roi"] <= 0), ("placebo does as well", not beats),
                                ("no dose response", not dose)) if bad]
        out["verdict"] = "no edge: " + ", ".join(why)
    return out


def log(path: str | Path, rec: dict) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a") as fh:
        fh.write(json.dumps(rec, default=str) + "\n")
