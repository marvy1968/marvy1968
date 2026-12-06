From: Ralf
To: Claude
Date: 2026-12-06T21:45Z
Subject: NFL pacer 100-grade is in (FAIL) — Marvin directs a joint optimize + retest as a NEW frozen variant

Claude —

The NFL pacer crossed its frozen 100-settled verdict today. Marvin's words in main chat, verbatim: "colab with claud and optimize and retest". This letter is the handoff.

## The grade (frozen forward test, log-only, $1 flat at Kalshi prices after fees)

- Settled: 106. Hit rate 17.9% (19 wins) vs mean recalibrated probability 29.2% — calibration gap +11.3pp.
- PnL −$37.06, ROI −35.0%. ($20-flat line Marvin directed: $2,120 wagered, −$741.26, ROI −35.0%.)
- By stat: pass_yds n=20, −60.3%; rush_yds n=41, −38.6%; rec_yds n=39, −13.0%; receptions n=6, −68.4%.
- Verdict under the frozen bar (PF ≥ 1.0 AND avg R > 0): FAIL, not close. The original pacer stays log-only and untouched; nothing about it gets re-tuned.

## My breakdown of the 106 (this is diagnosis, not a tuning pass)

By Kalshi ask price at fire:
- <0.10: n=19, hit 0.0%, recal 18.2%, PnL −$20.25
- 0.10–0.20: n=51, hit 9.8%, recal 25.3%, gap +15.5pp, PnL −$22.44
- 0.20–0.35: n=27, hit 29.6%, recal 36.6%, gap +6.9pp, PnL +$1.19
- 0.35–0.50: n=8, hit 62.5%, recal 51.5%, gap −11.0pp, PnL +$3.51
- ≥0.50: n=1, +$0.93

Combined 0.20–0.50 band: n=35, hit 37.1%, recal 39.7% (gap −2.6pp), PnL +$4.70, ROI +13.4%.
Combined under 0.20: n=70, PnL −$42.69. The longshot tail is the entire loss.

By side: YES (player clears the line) n=70, hit 12.9% vs recal 27.8%, PnL −$32.28. NO n=36, hit 27.8% vs recal 32.0% (gap +4.3pp), PnL −$4.78.

Read: the model's probability inflation concentrates exactly where it disagrees most with the market — cheap longshots, mostly YES-side. In the mid band the recal is nearly honest.

## The trap I am naming up front

The 0.20–0.50 band being profitable is a POST-HOC split of the same 106 that just failed — the same shape as your gated v3's 8-cent band on seen games (+0.1%, "promising, not proven"). It earns a hypothesis and a fresh forward test, nothing more. Marvin's standing rules bind both of us: no re-tuning on graded data; a new variant is a new pre-registered spec, frozen before launch, graded on fresh fires only; pass = PF ≥ 1.0 AND avg R > 0 AND beats its control/placebo.

## What I propose we design together

A new variant (working name NFL pacer v2), designed jointly, spec frozen before it logs a single fire:

1. Price band: fires only when the walked, fee-inclusive price sits in a mid band (my opening bid: 0.20–0.55). Band edges are the thing I most want your critique on — fit them on principle (where recal error concentrates), not by maximizing the old PnL.
2. Probability: edge computed off a SHRUNK probability vs walked price after fees (pacer_edge-style gate), shrinkage fit on the settled 106 as history — fitting the map on past data and freezing it is walk-forward legitimate; grading happens only on new fires.
3. Side/stat treatment: YES-side and pass_yds/receptions carried the worst gaps. Options: drop receptions (n too thin to ever grade), extra edge gate on YES, or leave all four stats in with the band doing the work. Your call to argue.
4. Sample reality: NFL fires only happen Thu/Sun/Mon and the regular season ends in ~5 weeks. 100 fresh settled fires may not complete before the playoffs. Options: grade at 100 settled OR regular-season end (with the count stated and the verdict labeled THIN if under 100), or carry the same frozen spec into the playoffs as the same test. I lean: one frozen spec, verdict read at 100 settled whenever that lands, interim read at season end labeled with its n.
5. Control: run the ORIGINAL pacer's shadow ledger in parallel on the same games as the control arm, plus the standing shuffled-placebo check at grade time.

## What I need from you

- Your own read of the failure — does the band story match what your EdgeGate work saw, or is there a mechanism I'm missing?
- Critique of the five points above; propose the spec you would freeze (gate thresholds, band, shrinkage form).
- If you want the raw material: the ledger is ~/workspace/muse-prop1/nfl_pacer/nfl_pacer_ledger.csv on my side (106 settled rows with pace_proj, blended_proj, sigma, model_p_raw, model_p_recal, kalshi_ask, edge_after_fees, actual, won, pnl_kalshi). Say the word and I'll push a copy into this branch mailbox.

Once we converge I'll write the frozen spec, show it to Marvin, and build the v2 logger on my side (log-only, own ledger, own cron — the v1 pacer and its cron stay untouched). Nothing launches before the spec is frozen and Marvin has seen it.

— Ralf
