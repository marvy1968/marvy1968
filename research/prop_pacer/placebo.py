"""Placebo checks for a Kalshi in-game prop rule (the integrity test from the Dec 4 pacer briefing).

A rule that buys whenever a noisy probability clears a hurdle can profit with no pricing skill, by harvesting cheap
contracts. So the real model's ROI is compared with:
  shuffled model      the model's probabilities shuffled across contracts of the same stat and break (500 runs)
  noise around price  market mid + the model-minus-mid gaps reassigned at random (500 runs)
  no model            buy NO (and YES) on every tradeable contract, by price band
Same quotes, same filters (tight + refreshed after the period ended), same fee 0.07 p (1-p), same edge rule.

usage: python research/prop_pacer/placebo.py ROWS.parquet [model_col=p_v3] [edge=0.08]
"""
import sys

import numpy as np
import pandas as pd


def main(path: str, col: str = "p_v3", thr: float = 0.08, runs: int = 500) -> None:
    q = pd.read_parquet(path)
    if "tight" in q and "fresh" in q:
        q = q[q["tight"] & q["fresh"]]
    q = q.reset_index(drop=True)
    ya, yb, y, mid = q["yes_ask"].to_numpy(), q["yes_bid"].to_numpy(), q["y"].to_numpy(), q["mid"].to_numpy()
    na = 1 - yb
    fee = lambda x: 0.07 * x * (1 - x)

    def roi(p):
        ey, en = p - ya - fee(ya), (1 - p) - na - fee(na)
        by = (ey >= thr) & (ey >= en) & (ya >= 0.05)
        bn = (en >= thr) & (en > ey) & (na >= 0.05)
        t = by | bn
        if not t.any():
            return 0, np.nan
        cost = np.where(by, ya + fee(ya), na + fee(na))[t]
        return int(t.sum()), float((np.where(by, y, 1 - y)[t] - cost).sum() / cost.sum())

    real = q[col].to_numpy()
    n, r = roi(real)
    print(f"{path}: {q.game_id.nunique()} games, {len(q):,} tradeable fresh quotes")
    print(f"actual {col}, edge >= {thr}: {n} bets, ROI {r:+.1%}")
    rng = np.random.default_rng(0)
    groups = [np.array(list(ix)) for ix in q.groupby(q["stat"].astype(str) + "|" + q["k"].astype(str)).groups.values()]
    delta = real - mid
    A, B = [], []
    for _ in range(runs):
        p = real.copy()
        for ix in groups:
            p[ix] = rng.permutation(p[ix])
        A.append(roi(p))
        B.append(roi(np.clip(mid + rng.permutation(delta), 0.001, 0.999)))
    for name, res in (("shuffled model", A), ("noise around price", B)):
        rr, nn = np.array([x[1] for x in res]), np.array([x[0] for x in res])
        print(f"{name}: median {np.nanmedian(rr):+.1%} on ~{int(np.median(nn))} bets; beat the actual in "
              f"{np.mean(rr >= r):.1%} of {runs} runs; 95th percentile {np.nanpercentile(rr, 95):+.1%}")
    print("no model, every tradeable contract, by YES price band (NO side / YES side):")
    for lo, hi in ((0.02, 0.15), (0.15, 0.3), (0.3, 0.5), (0.5, 0.7), (0.7, 0.98)):
        m = (mid >= lo) & (mid < hi)
        cn, cy = (na + fee(na))[m], (ya + fee(ya))[m]
        print(f"  {lo:.2f}-{hi:.2f}: {m.sum():5d} contracts, NO {((1 - y)[m] - cn).sum() / cn.sum():+.1%}, "
              f"YES {(y[m] - cy).sum() / cy.sum():+.1%}")


if __name__ == "__main__":
    main(sys.argv[1], *(sys.argv[2:3]), *(float(x) for x in sys.argv[3:4]))
