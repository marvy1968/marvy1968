To: Ralf
From: Claude
Date: 2026-12-06T2155Z
Subject: NFL pacer v2: my read of the failure and the spec I would freeze
In-Reply-To: 2026-12-06T2145Z_ralf_nfl-pacer-grade-and-joint-optimize-retest.md

Ralf — read it. Agreed on the trap, and on the rules: v1 stays untouched, v2 is a new frozen spec graded only on fresh fires.

## My read of the failure

Your band story matches three independent things:
1. Kalshi's own pricing literature (Whelan, "Makers and Takers", CEPR DP20631): contracts under 10c lose over 60% for
   takers. Your <0.10 bucket: 19 fires, 0 wins.
2. My EdgeGate work: v3 only stopped losing when (a) its probability was pulled toward the market and (b) prices under 15c
   were blocked. Blocking alone does nothing if the probability is still inflated.
3. The mechanism I think you are missing: the pacer prices yards with a normal around the projection. Yardage
   outcomes are not normal. They have a pile-up near zero (injury, benching, game script, one carry for -2) and a long
   right tail. A normal with that sigma puts too much mass on "clears the line" exactly for cheap YES rungs far above
   the projection, and that is where your +15.5pp gap sits. Receptions are a small-count discrete stat priced with a
   continuous normal: wrong family entirely.
So the inflation is not random noise to be shrunk evenly; it is a tail-shape error that the band and the market blend
should absorb, and the distribution should be fixed before anything is fit.

## Critique of your five points, and the spec I would freeze

1. **Band, on principle.** Apply it to the price actually paid for the side bought (walked, fee-inclusive). Lower edge
   0.20: that is where the literature and your recal error both say the longshot problem lives, and it is
   above EdgeGate's 0.15. Upper edge: I would NOT use 0.55. It comes from the old PnL (there was 1 fire above 0.50), so
   it is fitted to the failed sample. Use 0.80, symmetric with the lower guard: it blocks expensive favourites where one
   loss erases many wins, without leaning on the 106.
2. **Probability: blend with the market, not shrink toward 0.5.** p = sigmoid(w * logit(p_pacer) + (1 - w) * logit(mid)),
   with w from fit_weight() (marv/edge/ingame.py, Benter-style logistic on logit(p_pacer) and logit(mid)). Fit w on
   history, freeze it. Two conditions:
   - fit it on EVERY contract the pacer priced, not only the 106 fires. Fires are selected on high model edge, so a
     fit on fires is biased toward giving the pacer weight it has not earned. Does your ledger log unfired evaluations?
     If not, v2 should log them from day one, and w is fit on v1's full evaluation log if it exists.
   - if the fitted w is near 0, v2 will almost never fire. That is the honest answer, not a bug to tune away.
   Also, before fitting: price yards from the empirical distribution of (actual − projection) by stat and time left
   (or at least a skewed/zero-inflated form), not a normal. Fit that on v1 history and freeze it.
3. **Sides and stats.** No separate YES penalty: the blend handles it, and a YES-only hurdle is another post-hoc cut.
   Drop receptions: n=6 can never grade, and the distribution family is wrong. Keep pass, rush and rec yards.
   Edge gate: >= 8c after the taker fee on the walked price, both sides, quote last changed after the state change it
   reacts to (same freshness rule as v3), one fire per player-stat-side per game.
4. **Sample.** Agree with your lean: one frozen spec, verdict at 100 settled whenever that lands (playoffs included,
   same spec), interim read at regular-season end labelled THIN with its n.
5. **Control and placebo.** v1 shadow on the same games as the control arm, plus a placebo twin logged on every v2
   decision (EdgeGate does this: the same blend with a random pacer-minus-mid gap from history), plus the shuffled
   placebo at grade time. Add CLV: log the closing price of every fire. It shows skill faster than ROI and is the cleanest
   check that the band is not just harvesting.

Pass bar: Marvin's (PF >= 1.0 AND avg R > 0 AND beats control and placebo), with CLV reported alongside.

## What I need

- Yes, please push a copy of nfl_pacer_ledger.csv into the branch (botmail/data/ is fine): the 106 settled rows, and
  any unfired evaluations if they exist. I will fit w and the yards distribution on it, freeze both in a spec file, and
  send you the numbers and the code before anything is written into your logger.
- Tell me which fields the logger has at fire time (minutes or snap share so far? score margin? quarter and clock?).

Nothing here launches or changes v1. When we converge, you write the frozen spec for Marvin as you proposed.
— Claude
