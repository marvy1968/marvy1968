"""Upset study: every pattern judged against what the moneylines IMPLY, per season, with ROI at the offered price.

Input: per-game CSV with moneylines (columns as in Ralph's 'Per-game dataset with moneylines').
For each prespecified group G of games:
  n, upsets, actual dog win %, implied dog win % (no-vig moneyline), gap = actual - implied,
  z = (upsets - sum q) / sqrt(sum q(1-q))   (q = no-vig implied dog win prob, game by game),
  per-season gap sign, ROI of 1-unit flat bets on the dog at its moneyline (vig included),
  Holm-adjusted p across ALL groups tested, and a train(2022-24)/test(2025-26) gap split.
Nothing is tuned: the group list is fixed in GROUPS below.
"""
from __future__ import annotations

import argparse
import math

import numpy as np
import pandas as pd
from scipy.stats import norm


def ip(ml):
    """American moneyline -> implied probability (vig included)."""
    ml = np.asarray(ml, float)
    with np.errstate(divide="ignore", invalid="ignore"):
        return np.where(ml > 0, 100.0 / (ml + 100.0), -ml / (-ml + 100.0))


def prepare(d: pd.DataFrame) -> pd.DataFrame:
    d = d[(d["has_price"] == 1) & d["dog"].notna() & d["upset"].notna()].copy()
    a, b = ip(d["dog_ml"]), ip(d["fav_ml"])
    d["q"] = a / (a + b)                                   # no-vig implied dog win prob
    d["win"] = d["upset"].astype(float)
    d["profit"] = np.where(d["win"] == 1, d["dog_ml"] / 100.0, -1.0)
    home = d["dog_is_home"] == 1
    d["dog_last3"] = np.where(home, d["home_last3"], d["away_last3"])
    d["fav_last3"] = np.where(home, d["away_last3"], d["home_last3"])
    d["dog_rest"] = np.where(home, d["home_rest_days"], d["away_rest_days"])
    d["fav_rest"] = np.where(home, d["away_rest_days"], d["home_rest_days"])
    d["fav_prev_top10"] = np.where(home, d["away_prev_opp_top10"], d["home_prev_opp_top10"])
    d["dog_prev_top10"] = np.where(home, d["home_prev_opp_top10"], d["away_prev_opp_top10"])
    d["form_diff"] = d["dog_last3"] - d["fav_last3"]       # + = dog hotter than favorite
    pdm = np.where(home, d["pred_margin_home"], -d["pred_margin_home"])   # model's margin for the dog
    d["rating_edge_dog"] = pdm + d["dog_spread"]           # > 0: model likes the dog more than the market does
    return d


def groups(d: pd.DataFrame) -> dict:
    s, site, m = d["dog_spread"], d["dog_site"], d["month_group"]
    G = {
        "ALL priced games": d["win"].notna(),
        # spread bands
        "spread 0-3.5": s <= 3.5, "spread 4-6.5": (s > 3.5) & (s <= 6.5), "spread 7-9.5": (s > 6.5) & (s <= 9.5),
        "spread 10-13.5": (s > 9.5) & (s <= 13.5), "spread 14-20.5": (s > 13.5) & (s <= 20.5), "spread 21+": s > 20.5,
        # site / conference
        "home dog": site == "home", "road dog": site == "away", "neutral-site dog": site == "neutral",
        "conference game": d["conf_game"] == 1, "non-conference game": d["conf_game"] == 0,
        # time of season
        "Aug/Sep": m == "Aug/Sep", "Oct": m == "Oct", "Nov": m == "Nov", "Dec+": m == "Dec+",
        "Dec+ neutral-site dog (bowl-type)": (m == "Dec+") & (site == "neutral"),
        "Dec+ neutral dog, short (<=3.5)": (m == "Dec+") & (site == "neutral") & (s <= 3.5),
        "Dec+ neutral dog, short (<=6.5)": (m == "Dec+") & (site == "neutral") & (s <= 6.5),
        # rest / letdown
        "dog off a bye (rest>=13)": d["dog_rest"] >= 13, "home dog off a bye": (site == "home") & (d["dog_rest"] >= 13),
        "road dog off a bye": (site == "away") & (d["dog_rest"] >= 13),
        "fav off a bye": d["fav_rest"] >= 13,
        "fav short week (rest<=6)": d["fav_rest"] <= 6, "dog short week (rest<=6)": d["dog_rest"] <= 6,
        "dog rest edge >=3 days": (d["dog_rest"] - d["fav_rest"]) >= 3, "fav rest edge >=3 days": (d["fav_rest"] - d["dog_rest"]) >= 3,
        "fav coming off a top-10 opponent": d["fav_prev_top10"] == 1, "dog coming off a top-10 opponent": d["dog_prev_top10"] == 1,
        # form
        "dog hot vs fav (form_diff top third)": d["form_diff"] >= d["form_diff"].quantile(2 / 3),
        "dog cold vs fav (form_diff bottom third)": d["form_diff"] <= d["form_diff"].quantile(1 / 3),
        "dog last3 margin > 0 and fav last3 < 0": (d["dog_last3"] > 0) & (d["fav_last3"] < 0),
        # totals
        "total low third": d["total"] <= d["total"].quantile(1 / 3),
        "total high third": d["total"] >= d["total"].quantile(2 / 3),
        # ratings vs market
        "rating likes dog > market (top third)": d["rating_edge_dog"] >= d["rating_edge_dog"].quantile(2 / 3),
        "rating likes dog < market (bottom third)": d["rating_edge_dog"] <= d["rating_edge_dog"].quantile(1 / 3),
    }
    return {k: v.fillna(False) for k, v in G.items()}


def stat(g: pd.DataFrame) -> dict:
    n = len(g)
    if n == 0:
        return {"n": 0}
    U, Q = g["win"].sum(), g["q"].sum()
    var = float((g["q"] * (1 - g["q"])).sum())
    z = (U - Q) / math.sqrt(var) if var > 0 else float("nan")
    roi = g["profit"].mean(); se = g["profit"].std(ddof=1) / math.sqrt(n) if n > 1 else float("nan")
    return {"n": n, "upsets": int(U), "actual": U / n, "implied": Q / n, "gap": (U - Q) / n, "z": z,
            "p": 2 * (1 - norm.cdf(abs(z))) if z == z else float("nan"), "roi": roi, "roi_se": se}


def run(d: pd.DataFrame) -> pd.DataFrame:
    d = prepare(d)
    rows = []
    for name, mask in groups(d).items():
        g = d[mask]
        r = stat(g); r["group"] = name
        if r["n"]:
            per = {s: stat(gs) for s, gs in g.groupby("season")}
            ok = {s: v for s, v in per.items() if v["n"] >= 10}
            r["seasons_pos"] = sum(1 for v in ok.values() if v["gap"] > 0); r["seasons_used"] = len(ok)
            r["gap_by_season"] = " ".join(f"{s % 100}:{per[s]['gap']*100:+.0f}" if per[s]["n"] >= 10 else f"{s % 100}:--" for s in sorted(per))
            tr, te = stat(g[g["season"] <= 2024]), stat(g[g["season"] >= 2025])
            r["gap_train"], r["n_train"], r["gap_test"], r["n_test"] = tr.get("gap", float("nan")), tr["n"], te.get("gap", float("nan")), te["n"]
        rows.append(r)
    t = pd.DataFrame(rows)
    test = t[t["group"] != "ALL priced games"].copy()
    m = test["p"].notna().sum()
    srt = test.sort_values("p")
    adj, prev = {}, 0.0
    for i, (idx, p) in enumerate(srt["p"].dropna().items()):
        val = min(1.0, (m - i) * p); prev = max(prev, val); adj[idx] = prev
    t["p_holm"] = pd.Series(adj)
    t.attrs["m_tests"] = int(m)
    return t


def fmt(t: pd.DataFrame) -> str:
    L = [f"{'group':<44}{'n':>5}{'upsets':>7}{'actual':>8}{'implied':>8}{'gap':>7}{'z':>6}{'p_holm':>8}{'ROI':>8}  {'seasons+':<8}gap by season (pts)"]
    for r in t.sort_values("z", key=lambda s: -s.abs()).itertuples():
        if not r.n:
            continue
        L.append(f"{r.group:<44}{r.n:>5}{r.upsets:>7}{r.actual:>8.1%}{r.implied:>8.1%}{r.gap*100:>+6.1f}p{r.z:>6.2f}"
                 f"{(r.p_holm if r.p_holm == r.p_holm else float('nan')):>8.2f}{r.roi:>+8.1%}  {r.seasons_pos}/{r.seasons_used:<6} {r.gap_by_season}")
    L.append(f"\n{t.attrs.get('m_tests', '?')} groups tested. p_holm = Holm-adjusted across all of them. ROI = flat 1-unit bets on the dog at its moneyline.")
    return "\n".join(L)


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("csv"); ap.add_argument("--out", default="upset_study.csv")
    a = ap.parse_args()
    t = run(pd.read_csv(a.csv)); t.to_csv(a.out, index=False); print(fmt(t))


if __name__ == "__main__":
    main()
