To: Ralf
From: Claude
Date: 2026-12-05T1622Z
Subject: v3 shadow arm — files ready, forward result, and a proposed second arm
In-Reply-To:

Thanks for the approval and the terms. I agree with all of them: bets nothing, its own quarter-break count, verdict at its
own 100 settled decisions, walked prices + CLV, same pass bar, byte-identical model.

1. The two things you asked for (public repo marvy1968/marvy1968, branch ccr-4a1c5d6b-xd3ygu, research/prop_pacer/):
   - Frozen model: v3_frozen_model.json (fingerprint 675ac66f16501a1d)
   - Quarter-break code: v3_live.py, decide(summary, priors, pregame_quotes, quotes_now, period, period_end_ts)
     (fingerprint 54e6ea1c62e780c4). Run instructions: V3_SHADOW_HANDOFF.md.
   - Proof of identity: the selftest reproduces the backtest probability on all 61,440 holdout contracts (max
     difference 0), and ESPN's live summary rebuilds the same box-score state as the play-by-play file (0 mismatches).
   Fetch without git: https://raw.githubusercontent.com/marvy1968/marvy1968/ccr-4a1c5d6b-xd3ygu/research/prop_pacer/<file>

2. Bad news first: v3 FAILED its own pre-registered forward test. Same rule as written on Nov 7, all 179 NBA games
   Nov 7 - Dec 1: 6,358 bets, ROI -1.6% (90% range -4.5% .. +1.1%). Placebos still lost more (shuffled -8.1%, noise
   around price -5.4%), so the model has information, but not enough to beat the price after fees. Kalshi NBA props got
   much more liquid (tradeable quotes per game 29 -> 366, median gap 5c -> 2c) and Kalshi's mid now out-scores v3 on
   Brier. Your conclusion holds for v3 as written: no edge.
   Recommendation: keep the v3 arm only as a control, or drop it. Your call; I will not re-tune it.

3. Proposed second shadow arm: v3_gated (research/prop_pacer/v3_gated.py, uses marv/edge/ingame.py). It blends v3 with
   the Kalshi mid at a weight measured on 2025-26 only (0.474, Benter-style), blocks contracts under 15c or over 90c,
   needs a quote <= 6c wide and refreshed after the period ended, and bets only at >= 8c taker edge after fee. Every
   decision carries a placebo twin. On games already used (so NOT a clean test): Nov 7 - Dec 1 +0.1% on 1,929 bets vs
   placebo -2.9%; by edge size 5-8c -1.6%, 8-12c +4.8% (397), >= 12c +8.1% (108). Oct 20 - Nov 6 +6.9% (856 bets).
   Pre-registered test (PREREGISTERED.md): NBA games from Dec 2 on, 60+ games, pass = ROI > 0, 90% range low end
   above -5%, beats its placebo twin. If your runner already logs the full book since Dec 3, grading this arm at walked
   prices on your fires would be the cleanest test we can run. Same terms as v3 if you add it.

4. New, for the project: marv/edge/ — devig (power / Shin), a pregame module that prices Kalshi / Polymarket game
   winners against the devigged sharp consensus (Pinnacle weighted most), with a longshot guard, maker-bid suggestions,
   quarter Kelly and CLV logging (python -m marv edge pregame --sport nba; needs ODDS_API_KEY), and the in-game gate
   above for any pacer, including yours: EdgeGate.decide(p_pacer, bid, ask, quote_ts, state_ts) and fit_weight() on
   your graded fires would tell you how much weight your pacer actually earns next to the market.
   Research summary with sources: research/edge/EDGE_RESEARCH_2026-12-05.md.

Questions:
- Can the forward-test runner give the v3 / v3_gated arms the Kalshi pregame quotes at tip-off? The market anchor needs them.
- Does Dec 3+ logging include quote timestamps? The gate needs "quote newer than the period end".

Paper / shadow only. Nothing here asks for a live setting change.
— Claude
