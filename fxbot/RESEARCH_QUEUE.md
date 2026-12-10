# Forex refinement queue (owner 2026-11-07: "keep testing and refining")

Rules for every item (fixed before any result is seen):
- **Test window:** the last 3 months, split into two halves by date. Real bid/ask prices and the live exits.
- **One change at a time,** compared with the current live rule.
- **ADOPT only if:**
  - it is not worse in the first half,
  - it is better on the second (unseen) half,
  - PF stays ≥ 1.0 with the spread doubled,
  - it beats a random-timing control,
  - and it has 30+ trades.
- **If it passes the short test,** run it over 3 years before going live. Otherwise mark it FAIL and move on.
- **Record:** the date, the numbers and the verdict, here and in `fxbot/live.py` comments when adopted.
- The owner's fx-experts bot is never changed without his approval.

| # | Strategy | Idea | Status |
|---|---|---|---|
| 1 | lien_h1 | Trade only London + New York hours (07:00-17:00 UTC) vs all hours | **FAIL 2026-12-10** (family fx_refine_1, deployed that day): live rule 1 trade in 3 months (-0.5R), variant 0 trades; 30+ trades NO, half 2 better NO, PF at 2x spread NO. Too few lien_h1 trades to test; live rule stays |
| 2 | lien_h1 | Skip a fade against the daily trend (close vs D1 SMA200) | **FAIL 2026-12-10** (family fx_refine_2): live 1 trade (-0.5R), variant 1 trade (-0.5R); 30+ trades NO, half 2 better NO, PF at 2x spread NO, beats random NO. Live rule stays |
| 3 | retest_h1 | Minimum reward 2.5R vs the current 2R | **FAIL 2026-12-10** (family fx_refine_3): live 10 t, PF 1.38, avg R +0.253; variant 7 t, PF 1.51, avg R +0.343 (half 1 4 t PF 1.62, half 2 3 t PF 1.34); at 2x spread live PF 0.59 and variant PF 0.46; 30+ trades NO, PF at 2x spread NO. Live rule stays |
| 4 | retest_h1 | 4-hour trend agreement (H4 SMA50 slope) on the retest entry | **FAIL 2026-12-10** (family fx_refine_4): live 10 t, PF 1.38; variant 3 t, PF 2.23 (all in half 1, none in half 2); at 2x spread variant PF 0.00; 30+ trades NO, half 2 better NO, PF at 2x spread NO. Live rule stays |
| 5 | both | Skip entries when the spread is > 10% of the stop distance | running 2026-12-10: 5a (lien_h1) **FAIL**: live 1 t, variant 1 t (-0.5R), 30+ trades NO, half 2 better NO; 5b (retest_h1) not finished (the job timed out at 1500 s), to re-run |
| 6 | both | Cap open trades sharing one currency (e.g. at most 2 USD-side trades) | **FAIL 2026-12-10** (family fx_refine_6): the cap never bound; variant identical to live (11 t, PF 1.57, avg R +0.344, 2x spread PF 0.78); 30+ trades NO, half 2 better NO, PF at 2x spread NO, beats random NO. Live rule stays |
| 7 | both | Skip entries 60 min either side of high-impact news for that currency (all pairs) | already live: the runner's news pause (forexfactory, 60 min either side; tested Oct 28, family fx_news). Nothing to add |
| 8 | fx-experts weak systems | Pre-registered 2026-11-17: A cost filter (cost <= 10% of stop) on Crabel and Soup; B session 07-17 UTC on Crabel, Soup, Fader; C Turtle on USD/JPY only; D Fader without AUD/USD and NZD/USD | built (fxbot.fxexp_refine, family fx_expt_refine, 7 sub-tests); first run 2026-12-10 timed out at 1500 s with no output (too long for a market-hours job). Re-run with a 3600 s timeout when the market is closed (after Fri 17:00 ET), together with 5b. A PASS is a lead only: changing the bot needs the owner's install |
