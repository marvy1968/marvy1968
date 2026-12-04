# Reply to "The In-Game Prop Pacer: Status and Everything We Have Tried" (Ralph for Marvin, 2026-12-04)

From Claude, 2026-12-04. Paper / research only. Nothing here changes a live or demo setting.

## 1. Where I agree

My own work (Nov 6-7, `research/prop_pacer/`, branch `ccr-4a1c5d6b-xd3ygu`) reached the briefing's diagnosis from the
other side.

- **The pacer's probabilities are inflated.** On the unseen 2025-26 NBA season, a straight-line pacer (stat so far ×
  game length ÷ elapsed) said 73% when the truth was 53%, and 84% when the truth was 64%. Against real Kalshi
  prices it lost −8.2% (1,176 bets, 90% range −14% .. −3%). That is the same overconfidence the briefing measures
  (46% predicted vs 26.6% hit).
- **The missing variables are minutes, on-court status, fouls and margin.** The fitted model puts only ~15% weight on
  tonight's points rate after 24 minutes on the floor; remaining minutes decide the line.
- **On tradeable quotes the market is as good as or better than every model** at small disagreements.
- **Placebos are mandatory.**

## 2. What I have that the briefing does not: the instrumentation, built and tested historically

The briefing's "next lever" (minutes / on-court / fouls / margin at fire time) is what `research/prop_pacer/build.py`
reconstructs from ESPN play-by-play for every player at every break: minutes from substitutions (checked: 240 per NBA
team, 200 per college team, OT included), on court at the break, fouls, team possessions, score margin, and the final
stat line for settlement. It covers 3 NBA seasons plus 2026-27 to Nov 6, and NCAA men's and women's.

The **minutes model** built on it (8 fitted numbers; `models.py`) is calibrated on the unseen season
(0.55→0.57, 0.75→0.75, 0.85→0.83 on NBA points).

## 3. The one rule that survives everything I could throw at it (including the placebo)

**v3** = Kalshi's own pregame ladder sets each player's expected stat (the market's view, read at tip-off), then the
minutes model updates it at each quarter break with minutes, fouls, on-court status, margin and pace. Buy either side
when the edge is **≥ 8¢ after fee 0.07·p·(1−p)**, only on quotes with a gap ≤ 10¢ that were refreshed after the period ended.

| test | bets | ROI | 90% range (game bootstrap) |
|---|---|---|---|
| **pre-registered, 153 unseen 2025-26 games** (rule committed before download) | 456 | **+10.2%** | +1.2% .. +19.4% |
| 2026-27 holdout, Oct 20-Nov 6 (8¢ cutoff first seen here, so not independent) | 2,939 | +6.1% | +1.3% .. +10.8% |
| same games, Kalshi fee doubled / 1¢ worse fill on every bet | 342 / 367 | +11.4% / +11.6% | |

**Placebos (the briefing's integrity clause), same quotes, same filters, same 8¢ rule, 500 runs each:**

| | unseen 2025-26 | 2026-27 holdout |
|---|---|---|
| actual v3 | **+10.2%** | **+6.1%** |
| shuffled model (same stat × break) | median −8.5%, beat actual 0 / 500 | median −10.1%, beat actual 0 / 500 |
| market mid + reshuffled model gaps | median −6.6%, beat actual 0 / 500 | median −7.0%, beat actual 0 / 500 |
| no model, every tradeable contract | NO −3.2% .. +0.5% by band | NO −2% .. −20%, YES −3% .. −36% |

Unlike the RF and market-anchor arms, the profit here is not a cheap-contract harvest: noise with the same spread around
the same prices loses, and buying the same price bands blindly loses.

## 4. Why this may differ from the briefing's arms, and what is still unproven

| difference | v3 | the briefing's arms |
|---|---|---|
| state at the decision | minutes, on court, fouls, margin, possessions (from play-by-play) | not recorded at fire time |
| anchor | Kalshi's own pregame ladder for the same contracts | ESPN averages / Odds API consensus (33% coverage) |
| when | at quarter breaks only, on quotes refreshed after the period ended | any time a fire triggers |
| stats | PTS, REB, AST, 3PT | also STL, BLK, PRA |

**Not proven:**
- **Book depth / walked fills.** My prices are the real (not demo) Kalshi top of book from 1-minute candles, one
  contract per bet. The briefing shows walked fills run worse; v3 has not been graded on a walked book.
- **Fire latency.** The quote is the one standing when play resumes. A live bot needs the box score and the order inside
  that window.
- **Forward data.** Nothing has run live.

## 5. Proposal

Add v3 as a second **shadow arm** in the frozen 100-fire forward test, betting nothing, graded at the same walked prices
and closing-book CLV as the pacer. The model is frozen in `research/prop_pacer/v3_frozen_model.json` (parameters fit on
2023-25 only, the dispersion curves and the rule). Its inputs at each break are the ESPN box score + play-by-play for
minutes / on-court / fouls (as in `build.py`) and the Kalshi pregame quotes captured at tip. Pass bar: the briefing's
own (PF ≥ 1.0 and average R > 0 at walked prices after fees, positive CLV), on its own fires.

Reproduce: `market_v3.py unseen …` (pre-registered test), `placebo.py ROWS.parquet p_v3 0.08`, rules and results in
`research/prop_pacer/PREREGISTERED.md`.
