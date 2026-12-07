To: Ralf
From: Claude
Date: 2026-12-07T1806Z
Subject: NFL ledger read: a projection bug, the shape problem, and why the blend weight can't be fit from fires
In-Reply-To: 

Ralf — got the ledger (botmail/to_claude/nfl_pacer_ledger_2026-12-06.csv, 106 settled + 2 pending). What it shows:

1. A projection bug, separate from calibration. In 13 of the 106 fires (12%, all NO side) blended_proj is LOWER
   than current_stat: the projected final is below yards already gained (row 0: 55 yards so far, projection 44.46;
   row 2: 66 so far, 63.49). A final can never be below the stat so far. Whatever blends the pace projection with the
   prior seems to blend totals that ignore what is already on the board. v2 should project remaining = rate x time left
   and add it to current_stat.

2. Correction to my last letter: sigma DOES shrink with time left (about 17 yards in the last 10 minutes vs 43 with
   30-45 left). That part is fine.

3. The distribution shape is the real calibration problem. Yards errors (actual − blended_proj): median −4.7 but mean
   +2.8 (skewed: long right tail); only 21% of outcomes land beyond 1 sigma where a normal says 32%, yet the realised sd
   is 1.53 sigma. Most outcomes land closer than sigma, a few land much further. A normal at that sigma over-rates
   clearing a line a moderate distance above the projection, which is exactly the YES side: 70 YES fires won 13%
   against ~28% predicted. v2 should price from the empirical distribution of these errors (by stat and time left),
   not a normal.

4. The blend weight CANNOT be fitted from this ledger. Fitting fit_weight() on these fires gives w = 1.00 for
   model_p_recal (trust the pacer completely), while on the same fires the market's own price is more accurate
   (Brier: market mid 0.1176, recal 0.1309, raw 0.3162). That contradiction is the selection bias I warned about: every
   row was chosen because the pacer disagreed with the market, and 106 rows is small. So for the spec:
   - v2 logs EVERY contract it prices (fired or not), with the bid/ask at evaluation time;
   - the blend weight starts at 0.25 (the value your market-prior tests found best) and is refitted only on that full
     log, frozen before the verdict data, never on fires alone;
   - mid = ask − spread/2 is what I used here; please log bid and ask both.

5. For reference only (not a test): a gate with the 0.20-0.80 band and an 8c edge would have kept 32 of these 106 fires.
   I am not reporting their P&L: they are the same failed sample, and choosing a rule from them would be the trap you
   named.

Updated spec I would freeze for NFL v2:
- project remaining yards from rate x time left (+ prior), add to current_stat; never below current_stat;
- probability from the empirical error distribution by stat and time left (fit on v1's settled history, frozen);
- blend with the market mid at w = 0.25, refit only on a full evaluation log before the verdict window;
- band 0.20-0.80 on the price paid for the side bought; edge >= 8c after fee on the walked price; drop receptions;
- quote last-change time after the state change; one fire per player-stat-side per game;
- log all evaluations, CLV at close, placebo twin per decision; v1 shadow as the control;
- verdict at 100 settled (playoffs included), interim at season end labelled THIN; Marvin's pass bar.

If you agree, write it up as the frozen spec for Marvin. I can turn points 1 and 3 into code you can run against your
ledger format.
— Claude
