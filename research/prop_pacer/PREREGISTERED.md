# Pre-registered holdout test (written and committed BEFORE the holdout was scored)

Date: 2026-11-07. Holdout: all NBA 2026-27 games Oct 20 - Nov 6 2026 with Kalshi prop prices (132 games downloaded,
never looked at: no model output, Brier or ROI has been computed on them).

The one rule judged on the holdout:
- model: minutes model (models.v2_mean, parameters fit on 2023-24 + 2024-25 only, cached in
  v2_params_train_2024_2025.json), pregame anchor = the player's own earlier-game average (p_minutes in market_v3.py)
- contracts: Kalshi KXNBAPTS / REB / AST / 3PT, at the end of Q1, Q2, Q3
- tradeable: quote refreshed after the period ended, bid/ask gap <= 10c, bid >= 2c, ask <= 98c, rung not yet reached
- bet: buy NO only, at 1 - yes_bid, when (1 - p_model) - (1 - yes_bid) - fee >= 0.06; fee = 0.07 p (1 - p); one contract each
- success = positive ROI after fees AND a game-level bootstrap 90% range whose lower end is above -5%
  (with ~130 games the range will be wide; a positive point estimate alone is not enough to promote anything).

Everything else printed by market_v3.py --holdout (other models, sides, thresholds) is exploratory and is not the test.

## Result (scored once, 2026-11-07, after the commit above)

Pre-registered rule (minutes model, NO only, edge >= 6c): 2,910 bets, ROI -0.0%, game bootstrap 90% range -4.5% .. +4.5%.
**FAILED.** It breaks even on the holdout. Full table: results/v3_dev_val_holdout.md.

Exploratory (chosen after looking, so not a test): ROI rises with the edge threshold for every model. Both sides,
edge >= 8c: minutes model +4.8% (4,130 bets, +0.6% .. +9.0%), v3 +6.1% (2,939 bets, +1.3% .. +10.8%).
Next test, written down now: v3, both sides, edge >= 8c, the same quote filters, on NBA games from 2026-11-07 onward
(forward data that does not exist yet). Promote only if it is positive with a 90% range above -5% after 60+ games.

## Second test of the lead, on 2025-26 games not yet downloaded (written 2026-11-07, before those games were fetched)

`seen_games_2025_26.json` lists every 2025-26 game whose Kalshi prices had been used by the time of the holdout result.
All other 2025-26 games from 2026-01-17 on (still downloading) have never been looked at.

Rule: v3 (market pregame anchor + minutes model, parameters fit on 2023-25), both sides, edge >= 8c after fee, tradeable
fresh quotes (gap <= 10c, bid >= 2c, ask <= 98c, refreshed after the period ended), one contract each.
Success: ROI > 0 with a game-bootstrap 90% range whose low end is above -5%, on at least 150 unseen games.
The forward test (NBA games from 2026-11-07 on, same rule, 60+ games) stays as written above.

### Result of the second test (scored once, 2026-11-07)

153 unseen 2025-26 games, 4,442 tradeable fresh quotes. **v3, both sides, edge >= 8c: 456 bets, ROI +10.2%, game
bootstrap 90% range +1.2% .. +19.4%, P(ROI > 0) 97%. PASSED** (ROI > 0, low end above -5%, 150+ games).

Robustness (descriptive, same games): Kalshi fee doubled +11.4% (342 bets); 1c worse fill on every bet +11.6% (367);
edge >= 6c +6.4% (676), >= 10c +16.5% (311), >= 12c +14.6% (208). NO side +18.5% (262 bets), YES -1.7% (194).
Points +14.8%, threes +18.3%, rebounds +6.5%, assists -4.6%. Q1 +11.4%, Q2 +13.5%, Q3 +1.9%. 109 games had bets,
Jan 18 - May 24 2026.

Together with the holdout (v3 both sides >= 8c: +6.1% on 2,939 bets, 132 games), this rule is positive on two samples
it was not tuned on. Still open: fill size (each bet is one contract at the displayed price; book depth is unknown) and
the live forward test from 2026-11-07.

## Placebo checks (2026-12-04, after the Dec 4 pacer briefing; research/prop_pacer/placebo.py)

Same quotes, filters, fee and 8c rule; 500 runs each. Unseen 2025-26: actual +10.2%; shuffled model median -8.5%,
mid + reshuffled gaps median -6.6%; neither beat the actual in any run. 2026-27 holdout: actual +6.1%; shuffled
median -10.1%, reshuffled gaps median -7.0%; neither beat the actual in any run. Buying every tradeable contract with
no model loses in every price band. The v3 profit is not a cheap-contract harvest. Open: walked-book fills, latency, forward data.

## Forward test result (scored once, 2026-12-05): FAILED

Rule as written on 2026-11-07 (v3, both sides, edge >= 8c, same filters), all 179 NBA games Nov 7 - Dec 1 2026
(sportsdataverse play-by-play to Dec 1; Kalshi prices via the batch endpoint): 65,583 tradeable fresh quotes,
**6,358 bets, ROI -1.6%, game-bootstrap 90% range -4.5% .. +1.1%, P(ROI > 0) 17%. Not positive -> FAILED.**

Placebos on the same games: shuffled model median -8.1%, noise around the price median -5.4%; neither beat v3 in any
of 500 runs. The model still carries information, but not enough to beat the price after fees.

Why (descriptive): the market changed. Tradeable quotes per game 29 (2025-26) -> 241 (Oct 20-Nov 6) -> 366 (Nov 7-
Dec 1); median bid/ask gap 5c -> 4c -> 2c. Kalshi's mid out-scores v3 on Brier in every period (forward: 0.1380 vs
0.1407). The edge-size dose response is gone (8c -1.6%, 10c -1.9%, 12c -2.8%, 15c -1.1%, 20c -0.3%). Weekly ROI:
-6.1%, -6.6%, +2.7%, -0.9%, +5.6%. No post-hoc slice is adopted.

Conclusion: v3 has no demonstrated edge on the current Kalshi NBA prop market. It is not promoted and not re-tuned.

## Next test: v3 + the in-game edge gate, on games after Dec 1 2026 (written 2026-12-05, before that data is fetched)

Rule (`research/prop_pacer/v3_gated.py`, `marv/edge/ingame.py` GateConfig(weight=0.474, min_edge=0.08), all other gate
defaults): blend p_v3 with the Kalshi mid at weight 0.474 (fit_weight on 2025-26 only), longshot guard 15c-90c, gap
<= 6c, quote refreshed after the period ended, taker edge >= 8c after fee 0.07 p(1-p). Taker bets only for the test
(posts are logged but not counted).
Data: every NBA game from 2026-12-02 on, once 60+ games are available in sportsdataverse play-by-play.
Success: ROI > 0 with a game-bootstrap 90% range low end above -5% AND the placebo twin's ROI below the rule's.
