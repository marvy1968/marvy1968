"""Pregame edge module: price exchange contracts (Kalshi / Polymarket) and soft-book prices against the SHARP consensus.

Design (research summary in research/edge/EDGE_RESEARCH_2026-12-05.md):
  1. fair probability = the devigged consensus of the sharpest books (Pinnacle first), not a model. Bookmaker
     consensus is close to perfectly calibrated (Kaunitz et al. 2017); Buchdahl's value method bets prices better than
     Pinnacle's margin-free odds. Our own model-only edges all failed at real prices.
  2. devig with the power method (margin weighted toward longshots), not the equal-margin normalisation.
  3. an optional model is only ever BLENDED in logit space with a small weight (Benter): default weight 0.
  4. edge = fair - (price + fee) per contract, after the venue's taker fee; a resting (maker) bid is suggested at the
     price that keeps the minimum edge after the lower maker fee (Kalshi 0.0175 vs taker 0.07: makers lose far less
     than takers on Kalshi, Whelan 2025).
  5. favourite-longshot guard: never buy a contract below MIN_PRICE (Kalshi contracts under 10c lose over 60%).
  6. stake = fractional Kelly on the fair probability (Baker & McHale: shrink, never full Kelly), capped.
  7. every decision is logged with what CLV grading needs (entry cost, fair at entry); grade_clv() compares with the
     devigged closing consensus. CLV, not win rate, is the first test of an edge (Buchdahl).
Paper / research only: this module decides and logs; it never places an order.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .devig import devig

# How much each book counts in the consensus. Market makers / low-margin books first; soft retail books do not set
# the price and count little. Books not listed get DEFAULT_WEIGHT.
SHARP_WEIGHTS = {"pinnacle": 4.0, "circasports": 3.0, "betonlineag": 1.5, "lowvig": 1.5, "bookmaker": 1.5,
                 "betcris": 1.0, "fanduel": 0.75, "draftkings": 0.75}
DEFAULT_WEIGHT = 0.25
FEES = {"kalshi": {"taker": 0.07, "maker": 0.0175}, "polymarket": {"taker": 0.095, "maker": 0.0}}  # x p(1-p); Poly 0.095 per owner


@dataclass
class Config:
    method: str = "power"
    min_books: int = 2              # books in the consensus
    require_sharp: bool = True      # at least one book with weight >= 1.5
    model_weight: float = 0.0       # weight of an outside model in the logit blend (0 = pure market)
    min_edge: float = 0.03          # dollars per $1 contract after fee, taker
    min_edge_maker: float = 0.02    # for the suggested resting bid
    min_price: float = 0.15         # favourite-longshot guard
    max_price: float = 0.90
    max_gap: float = 0.08           # bid/ask gap at the venue
    kelly_fraction: float = 0.25
    max_stake_frac: float = 0.02    # of bankroll
    fees: dict = field(default_factory=lambda: json.loads(json.dumps(FEES)))


def _logit(p: float) -> float:
    p = min(max(p, 1e-6), 1 - 1e-6)
    return math.log(p / (1 - p))


def _sig(x: float) -> float:
    return 1 / (1 + math.exp(-x))


def consensus(books: dict[str, list[float]], cfg: Config = Config()) -> dict | None:
    """books: {book key: [price of outcome 0, outcome 1, ...]} (American, decimal or probability). Returns
    {"fair": [p...], "books": n, "sharp": bool, "per_book": {...}} or None when the consensus is too thin."""
    per, wsum = {}, 0.0
    acc = None
    for book, prices in books.items():
        try:
            p = devig(prices, cfg.method)
        except (ValueError, ZeroDivisionError):
            continue
        w = SHARP_WEIGHTS.get(book.lower(), DEFAULT_WEIGHT)
        per[book] = p
        lg = [_logit(x) for x in p]
        acc = [w * x for x in lg] if acc is None else [a + w * x for a, x in zip(acc, lg)]
        wsum += w
    if not per or len(per) < cfg.min_books:
        return None
    sharp = any(SHARP_WEIGHTS.get(b.lower(), DEFAULT_WEIGHT) >= 1.5 for b in per)
    if cfg.require_sharp and not sharp:
        return None
    raw = [_sig(a / wsum) for a in acc]
    s = sum(raw)
    return {"fair": [x / s for x in raw], "books": len(per), "sharp": sharp, "per_book": per}


def blend(fair: float, model_p: float | None, weight: float) -> float:
    if model_p is None or weight <= 0:
        return fair
    return _sig(weight * _logit(model_p) + (1 - weight) * _logit(fair))


def fee(venue: str, p: float, kind: str, cfg: Config) -> float:
    return cfg.fees.get(venue, {"taker": 0.07, "maker": 0.0175})[kind] * p * (1 - p)


def kelly_stake(p: float, cost: float, bankroll: float, cfg: Config) -> float:
    """Fractional Kelly for a $1-payout contract bought at `cost` (price + fee)."""
    if not 0 < cost < 1:
        return 0.0
    b = (1 - cost) / cost  # net odds
    f = (p * b - (1 - p)) / b
    return round(max(0.0, min(f * cfg.kelly_fraction, cfg.max_stake_frac)) * bankroll, 2)


def evaluate(outcomes: list[str], books: dict[str, list[float]], quotes: list[dict], model_p: dict | None = None,
             bankroll: float = 1000.0, cfg: Config = Config()) -> list[dict]:
    """quotes: [{venue, outcome, bid, ask, quote_ts?, ref?}] (bid / ask as probabilities). One record per quote:
    decision 'buy' (take the ask), 'post' (rest a bid: suggested maker price) or 'skip' with the reason."""
    cons = consensus(books, cfg)
    out = []
    for q in quotes:
        rec = {**q, "decision": "skip", "at": datetime.now(timezone.utc).isoformat()}
        if cons is None:
            rec["reason"] = "consensus too thin (books / no sharp book)"
            out.append(rec)
            continue
        i = outcomes.index(q["outcome"])
        fair = blend(cons["fair"][i], (model_p or {}).get(q["outcome"]), cfg.model_weight)
        rec.update(fair=round(fair, 4), market_fair=round(cons["fair"][i], 4), books=cons["books"])
        ask, bid, venue = q.get("ask"), q.get("bid"), q["venue"]
        if ask is None:
            rec["reason"] = "no ask"
        elif not cfg.min_price <= ask <= cfg.max_price:
            rec["reason"] = f"price {ask:.2f} outside {cfg.min_price}-{cfg.max_price} (longshot guard)"
        elif bid is not None and ask - bid > cfg.max_gap:
            rec["reason"] = "gap too wide"
        else:
            cost = ask + fee(venue, ask, "taker", cfg)
            edge = fair - cost
            rec.update(cost=round(cost, 4), edge=round(edge, 4), ev_per_dollar=round(edge / cost, 4))
            if edge >= cfg.min_edge:
                rec.update(decision="buy", price=ask, stake=kelly_stake(fair, cost, bankroll, cfg))
            else:
                # resting bid: highest price keeping min_edge_maker after the maker fee, below the ask
                px = math.floor((fair - cfg.min_edge_maker) * 100) / 100
                while px > 0 and fair - (px + fee(venue, px, "maker", cfg)) < cfg.min_edge_maker:
                    px -= 0.01
                if bid is not None and bid < px < ask and px >= cfg.min_price:
                    mcost = px + fee(venue, px, "maker", cfg)
                    rec.update(decision="post", price=round(px, 2), cost=round(mcost, 4), edge=round(fair - mcost, 4),
                               stake=kelly_stake(fair, mcost, bankroll, cfg))
                else:
                    rec["reason"] = f"edge {edge:+.3f} below {cfg.min_edge} and no maker price inside the book"
        out.append(rec)
    return out


def grade_clv(entry_cost: float, closing_books: dict[str, list[float]], outcome_index: int,
              cfg: Config = Config()) -> dict | None:
    """Closing-line value: expected return per $1 at the closing sharp consensus ((close fair - cost) / cost)."""
    cons = consensus(closing_books, cfg)
    if cons is None:
        return None
    close = cons["fair"][outcome_index]
    return {"close_fair": round(close, 4), "clv": round((close - entry_cost) / entry_cost, 4), "beat_close": close > entry_cost}


def log(path: str | Path, records: list[dict]) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a") as fh:
        for r in records:
            fh.write(json.dumps(r, default=str) + "\n")
