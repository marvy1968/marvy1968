# v3 shadow arm: handoff to Ralf (2026-12-04)

The two things Ralf asked for, on branch `ccr-4a1c5d6b-xd3ygu` (public repo marvy1968/marvy1968), folder
`research/prop_pacer/`:

1. **Frozen model file:** `v3_frozen_model.json` (minutes-model parameters fit on 2023-24 + 2024-25 only, the
   remaining-stat dispersion curves, the pregame dispersion, the rule).
2. **Quarter-break decision code:** `v3_live.py`, with `decide()`. It reuses the exact backtest functions
   (`build.py`, `models.py`, `market_v3.py`; `evaluate.py` is imported by them), so nothing is re-implemented.

Files needed: `v3_live.py v3_frozen_model.json build.py models.py market_v3.py evaluate.py`.
Python: numpy, pandas, scipy, pyarrow (the bot venv has them).

## Proof it is the backtested model, byte for byte

`python v3_live.py selftest HOLDOUT_ROWS.parquet SUMMARY.json PBP_2027.parquet` (run 2026-12-04):
- the live probability path reproduces the backtest's stored probability on all **61,440** 2026-27 holdout
  contracts: max difference **0.000e+00**
- ESPN's live `/summary` feed for game 401909935 rebuilds the same minutes, on court, fouls, stats, possessions and
  margin as the backtest's play-by-play file for all 63 player-breaks (0 mismatches)
- the builder's backtest output is unchanged by the live option (5 random 2026-27 games, 0 mismatches)

Every decision record carries `fingerprints` (sha256 prefixes). Frozen values on 2026-12-04:

| file | sha256[:16] |
|---|---|
| v3_frozen_model.json | 675ac66f16501a1d |
| v3_live.py | 54e6ea1c62e780c4 |
| build.py | 1cec86b756c60698 |
| models.py | 581ef1afc25828b0 |
| market_v3.py | 892d176807b998bb |
| evaluate.py | 0b530399641d9329 |

If any fingerprint differs from this table, the arm is not running the frozen model.

## What the runner does

**Daily (before games):** build the priors from this season's and last season's play-by-play:
```bash
python build.py snap.parquet nba play_by_play_2026.parquet play_by_play_2027.parquet   # sportsdataverse espn_nba_pbp
python v3_live.py priors snap.parquet priors.parquet
```

**At tip-off, per game:** save the pregame quote of every KXNBAPTS / REB / AST / 3PT rung:
`{player, stat (pts|reb|ast|fg3), strike (floor_strike), bid, ask}` (dollars).

**At the end of Q1, Q2, Q3:** once ESPN's summary shows the period's `End Period` play:
```python
import v3_live as V
decisions = V.decide(summary_json, priors_df, pregame_quotes, quotes_now, period=k, period_end_ts=end_wallclock_epoch)
# quotes_now: [{ticker, player, stat, strike, bid, ask, quote_ts}] read during the break
```
Each decision: `buy_yes` / `buy_no` / `skip` with `reason`, `p`, both edges, `price`, `cost`, the market anchor and the
fingerprints. **The arm places nothing.** Grade each non-skip decision at the walked price and closing book like the
pacer's fires, and count it only toward v3's own 100 settled decisions.

## The rule (frozen)

Tradeable = gap ≤ 10¢, bid ≥ 2¢, ask ≤ 98¢, quote refreshed after the period ended, rung not yet reached, player with
5+ earlier games averaging 8+ minutes who has played tonight. Buy YES at the ask if p − ask − fee ≥ 0.08 (and ≥ the NO
edge, ask ≥ 5¢); buy NO at 1 − bid if (1 − p) − (1 − bid) − fee ≥ 0.08 (and > the YES edge, 1 − bid ≥ 5¢);
fee = 0.07·p·(1 − p). Each rung of a ladder is its own decision, as in the backtest.

## Backtest record, for the forward test's context

Pre-registered on 153 unseen 2025-26 games: 456 bets, +10.2% (90% range +1.2% .. +19.4%). 2026-27 holdout: 2,939
bets, +6.1%. Placebos (shuffled model, noise around the price) never beat it in 500 runs on either sample. Not yet
tested: walked-book fills, latency inside the break, live data. Details: `REPLY_TO_PACER_BRIEFING_2026-12-04.md`,
`PREREGISTERED.md`.
