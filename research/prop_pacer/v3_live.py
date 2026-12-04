"""v3 quarter-break decisions for live NBA games (SHADOW ARM: logs decisions, places nothing).

Uses the frozen model file (v3_frozen_model.json) and the SAME functions that produced the backtest numbers:
build.game_rows (box-score state from play-by-play), models.v2_mean / p_at_least (minutes model + distribution),
market_v3.ladder_mean (market anchor from the pregame ladder). `python v3_live.py selftest` proves the live path
reproduces the backtest's stored probabilities exactly.

At the end of Q1, Q2 or Q3 (ESPN has logged the period's "End Period" play), for each Kalshi KXNBAPTS / REB / AST / 3PT
contract of the game:
  1. state      espn_to_pbp(summary) -> build.game_rows(live=True): minutes so far (from substitutions), on court,
                fouls, possessions, margin, stat so far, for every player
  2. priors     each player's averages from EARLIER games (exponentially weighted, half-life 10 games: minutes, pts,
                reb, ast, 3PM, FGA, FTA, fouls) + his team's usual pace; from priors_from_snapshot() run daily
  3. anchor     the player's expected stat implied by Kalshi's PREGAME ladder for that stat (quotes at tip-off with a
                gap <= 15c), negative binomial with the frozen pregame dispersion; falls back to his average
  4. p          P(final >= rung) = minutes model with the anchor as the pregame rate (frozen parameters + dispersion)
  5. decision   tradeable = gap <= 10c, bid >= 2c, ask <= 98c, quote refreshed after the period ended, rung not yet
                reached, player has 5+ earlier games averaging 8+ minutes and has played tonight.
                Buy YES at the ask if p - ask - fee >= 0.08 (and >= the NO edge, ask >= 5c);
                buy NO at 1 - bid if (1 - p) - (1 - bid) - fee >= 0.08 (and > the YES edge, 1 - bid >= 5c);
                fee = 0.07 p (1 - p).

usage:
  python research/prop_pacer/v3_live.py selftest HOLDOUT_ROWS.parquet [SUMMARY.json PBP_SEASON.parquet]
  python research/prop_pacer/v3_live.py priors SNAP.parquet OUT_PRIORS.parquet
  (library) decide(summary, priors, pregame_quotes, quotes_now, period_end_ts) -> list of decision dicts
"""

from __future__ import annotations

import hashlib
import json
import sys
import unicodedata
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import build as B  # noqa: E402
import models as M  # noqa: E402
from market_v3 import ladder_mean  # noqa: E402

MODEL_PATH = HERE / "v3_frozen_model.json"
MODEL = json.loads(MODEL_PATH.read_text())
PARAMS = MODEL["minutes_model_params"]
DISP = {s: (np.array(v["mean_centers"]), np.array(v["phi"])) for s, v in MODEL["remaining_dispersion"].items()}
PHI_PRE = MODEL["pregame_dispersion_phi"]
SERIES = {"KXNBAPTS": "pts", "KXNBAREB": "reb", "KXNBAAST": "ast", "KXNBA3PT": "fg3"}
EDGE, MAX_GAP = 0.08, 0.10
PRE_COLS = ["pre_min", "pre_pts", "pre_reb", "pre_ast", "pre_fg3", "pre_fga", "pre_fta", "pre_pf", "pre_n", "pre_min_l5"]


def fingerprints() -> dict:
    """sha256 of the model file and every code file the decision path uses (so the runner can prove byte-identity)."""
    files = [MODEL_PATH] + [HERE / f for f in ("v3_live.py", "build.py", "models.py", "market_v3.py", "evaluate.py")]
    return {f.name: hashlib.sha256(f.read_bytes()).hexdigest()[:16] for f in files}


def norm(name: str) -> str:
    n = unicodedata.normalize("NFKD", str(name)).encode("ascii", "ignore").decode().lower()
    for x in (".", "'", "-", ",", " jr", " sr", " iii", " ii", " iv"):
        n = n.replace(x, " " if x == "-" else "")
    return " ".join(n.split())


def fee(p):
    return 0.07 * p * (1 - p)


# ---------------------------------------------------------------- 1. state from the live ESPN summary


def espn_to_pbp(summary: dict) -> pd.DataFrame:
    """ESPN /summary JSON -> the play-by-play columns build.game_rows reads (same names as the sportsdataverse files)."""
    comp = summary["header"]["competitions"][0]
    teams = {c["homeAway"]: c for c in comp["competitors"]}
    names = {}
    for t in (summary.get("boxscore") or {}).get("players", []):
        for grp in t.get("statistics", []):
            for a in grp.get("athletes", []):
                ath = a.get("athlete") or {}
                if ath.get("id"):
                    names[str(ath["id"])] = ath.get("displayName", "")
    rows = []
    for i, p in enumerate(summary.get("plays", [])):
        parts = [str((x.get("athlete") or {}).get("id")) for x in p.get("participants", [])] + [None, None, None]
        clock = str((p.get("clock") or {}).get("displayValue", "0:00"))
        mm, _, ss = clock.partition(":") if ":" in clock else ("0", "", clock)
        rows.append({
            "game_id": int(comp["id"]), "game_play_number": i, "type_text": (p.get("type") or {}).get("text"),
            "text": p.get("text"), "team_id": float((p.get("team") or {}).get("id")) if p.get("team") else np.nan,
            "athlete_id_1": float(parts[0]) if parts[0] else np.nan,
            "athlete_id_2": float(parts[1]) if parts[1] else np.nan,
            "athlete_id_3": float(parts[2]) if parts[2] else np.nan,
            "athlete_name_1": names.get(parts[0]), "athlete_name_2": names.get(parts[1]),
            "scoring_play": bool(p.get("scoringPlay")), "score_value": int(p.get("scoreValue") or 0),
            "shooting_play": bool(p.get("shootingPlay")), "points_attempted": float(p.get("pointsAttempted") or 0),
            "period_number": int((p.get("period") or {}).get("number", 0)),
            "clock_minutes": float(mm or 0), "clock_seconds": float(ss or 0),
            "home_score": float(p.get("homeScore") or 0), "away_score": float(p.get("awayScore") or 0),
            "wallclock": p.get("wallclock"), "game_date": comp.get("date", "")[:10],
            "season": int(summary["header"]["season"]["year"]), "season_type": int(summary["header"]["season"]["type"]),
            "home_team_id": float(teams["home"]["team"]["id"]), "away_team_id": float(teams["away"]["team"]["id"]),
            "home_team_name": teams["home"]["team"].get("location"), "away_team_name": teams["away"]["team"].get("location"),
            "home_team_abbrev": teams["home"]["team"].get("abbreviation"),
            "away_team_abbrev": teams["away"]["team"].get("abbreviation")})
    return pd.DataFrame(rows)


def break_state(summary: dict, period: int) -> pd.DataFrame:
    rows = pd.DataFrame(B.game_rows(espn_to_pbp(summary), "nba", live=True))
    return rows[rows["k"] == period] if not rows.empty else rows


# ---------------------------------------------------------------- 2. priors (run daily)


def priors_from_snapshot(snap: pd.DataFrame) -> pd.DataFrame:
    """Per player, the averages to use for his NEXT game: the same EWM (half-life 10 games) as build.anchors, over all his
    games so far. Plus his team's usual pace (possessions per 36 minutes)."""
    g = snap[snap["k"] == 1][["player", "name", "game_id", "date", "team_id", "min_final", *[f"{s}_final" for s in
                                ("pts", "reb", "ast", "fg3", "fga", "fta", "pf")]]].drop_duplicates(["player", "game_id"])
    g = g.sort_values(["player", "date", "game_id"])
    out = g.groupby("player").agg(name=("name", "last"), team_id=("team_id", "last"), pre_n=("game_id", "size"))
    for c in ("min", "pts", "reb", "ast", "fg3", "fga", "fta", "pf"):
        out[f"pre_{c}"] = g.groupby("player")[f"{c}_final"].apply(lambda s: s.ewm(halflife=10, min_periods=1).mean().iloc[-1])
    out["pre_min_l5"] = g.groupby("player")["min_final"].apply(lambda s: s.tail(5).mean())
    last = snap.groupby("game_id")["k"].transform("max")
    tg = snap[snap["k"] == last].groupby(["game_id", "team_id", "date"], as_index=False)[["tposs_sf", "elapsed"]].first()
    tg["pace36"] = tg["tposs_sf"] / tg["elapsed"] * 36
    pace = tg.sort_values("date").groupby("team_id")["pace36"].apply(lambda s: s.ewm(halflife=10, min_periods=1).mean().iloc[-1])
    out["pre_pace36"] = out["team_id"].map(pace)
    return out.reset_index()


# ---------------------------------------------------------------- 3-5. anchor, probability, decision


def market_anchors(pregame_quotes: list[dict]) -> dict:
    """{(norm player, stat): expected stat} from tip-off quotes [{player, stat, strike, bid, ask}] (gap <= 15c)."""
    df = pd.DataFrame(pregame_quotes)
    if df.empty:
        return {}
    df = df[df["bid"].notna() & df["ask"].notna() & (df["ask"] - df["bid"] <= 0.15)]
    out = {}
    for (player, stat), g in df.groupby([df["player"].map(norm), "stat"]):
        rungs = (g["strike"] + 0.5).to_numpy(float)
        mids = ((g["bid"] + g["ask"]) / 2).to_numpy(float)
        out[(player, stat)] = ladder_mean(rungs, mids, PHI_PRE[stat])
    return out


def probability(rows: pd.DataFrame, stat: str, need: np.ndarray, anchor: pd.Series) -> np.ndarray:
    """P(final >= rung) for rows of one stat; anchor (market expected stat) replaces the player's own average."""
    sub = rows.copy()
    sub[f"pre_{stat}"] = anchor.where(anchor.notna(), sub[f"pre_{stat}"])
    return M.p_at_least(M.v2_mean(sub, stat, PARAMS), need, DISP[stat])


def decide(summary: dict, priors: pd.DataFrame, pregame_quotes: list[dict], quotes_now: list[dict],
           period: int, period_end_ts: float | None = None) -> list[dict]:
    """quotes_now: [{ticker, player, stat, strike, bid, ask, quote_ts}] at the break (stat in pts/reb/ast/fg3)."""
    st = break_state(summary, period)
    if st.empty:
        return []
    st = st.drop(columns=[c for c in PRE_COLS + ["pre_pace36"] if c in st]).merge(
        priors[["player", *PRE_COLS, "pre_pace36"]], on="player", how="left")
    st = M.usable(st)
    st["key"] = st["name"].map(norm)
    anchors = market_anchors(pregame_quotes)
    out = []
    for q in quotes_now:
        row = st[st["key"] == norm(q["player"])]
        if row.empty:
            continue
        s = q["stat"]
        so_far = float(row.iloc[0][f"{s}_sf"])
        need = float(q["strike"]) + 0.5 - so_far
        rec = {**q, "period": period, "so_far": so_far, "need": need, "decision": "skip", "fingerprints": None}
        bid, ask = q.get("bid"), q.get("ask")
        if need <= 0:
            rec["reason"] = "rung already reached"
        elif bid is None or ask is None or ask - bid > MAX_GAP or bid < 0.02 or ask > 0.98:
            rec["reason"] = "quote not tradeable"
        elif period_end_ts is not None and q.get("quote_ts") is not None and q["quote_ts"] < period_end_ts:
            rec["reason"] = "quote not refreshed since the period ended"
        else:
            anchor = pd.Series([anchors.get((norm(q["player"]), s), np.nan)], index=row.index)
            p = float(probability(row, s, np.array([need]), anchor)[0])
            na = 1 - bid
            e_yes, e_no = p - ask - fee(ask), (1 - p) - na - fee(na)
            rec.update(p=p, edge_yes=e_yes, edge_no=e_no, anchor=None if np.isnan(anchor.iloc[0]) else float(anchor.iloc[0]))
            if e_yes >= EDGE and e_yes >= e_no and ask >= 0.05:
                rec.update(decision="buy_yes", price=ask, cost=ask + fee(ask))
            elif e_no >= EDGE and e_no > e_yes and na >= 0.05:
                rec.update(decision="buy_no", price=na, cost=na + fee(na))
            else:
                rec["reason"] = "edge below 8c"
        out.append(rec)
    fp = fingerprints()
    for r in out:
        r["fingerprints"] = fp
    return out


# ---------------------------------------------------------------- self-test


def selftest(holdout_rows: str, summary_path: str | None = None, pbp_path: str | None = None) -> None:
    """1) the live probability path reproduces the backtest's stored p_v3 exactly on every holdout contract;
    2) (optional) the live ESPN summary rebuilds the same box-score state as the backtest's play-by-play file."""
    h = pd.read_parquet(holdout_rows)
    worst = 0.0
    for s in M.STATS:
        m = h["stat"] == s
        if not m.any():
            continue
        sub = h[m].copy()
        anchor = sub["mkt_mu"]
        sub[f"pre_{s}"] = sub[f"pre_{s}"]  # the stored rows still hold the player's own average here
        p = probability(sub, s, sub["need"].to_numpy(float), anchor)
        worst = max(worst, float(np.max(np.abs(p - sub["p_v3"].to_numpy(float)))))
    print(f"probability check: {len(h):,} holdout contracts, max |live - backtest| = {worst:.3e}",
          "OK" if worst < 1e-12 else "MISMATCH")
    if summary_path and pbp_path:
        summ = json.loads(Path(summary_path).read_text())
        gid = int(summ["header"]["competitions"][0]["id"])
        live = pd.DataFrame(B.game_rows(espn_to_pbp(summ), "nba", live=True))
        pbp = pd.read_parquet(pbp_path)
        ref = pd.DataFrame(B.game_rows(pbp[pbp["game_id"] == gid], "nba"))
        cols = ["min_sf", "on_court", "pf_sf", "pts_sf", "reb_sf", "ast_sf", "fg3_sf", "tposs_sf", "margin"]
        j = live.merge(ref, on=["player", "k"], suffixes=("_live", "_ref"))
        bad = {c: int((~np.isclose(j[f"{c}_live"].astype(float), j[f"{c}_ref"].astype(float), atol=1e-6)).sum()) for c in cols}
        print(f"state check, game {gid}: {len(j)} player-breaks matched (live {len(live)}, file {len(ref)}); "
              f"mismatches {bad}", "OK" if not any(bad.values()) and len(j) == len(ref) else "CHECK")
    print("fingerprints:", fingerprints())


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "selftest":
        selftest(*sys.argv[2:])
    elif len(sys.argv) == 4 and sys.argv[1] == "priors":
        priors_from_snapshot(pd.read_parquet(sys.argv[2])).to_parquet(sys.argv[3])
        print("priors written:", sys.argv[3])
    else:
        print(__doc__)
