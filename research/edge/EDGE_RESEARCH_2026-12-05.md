# Finding edge: value vs probability betting — research summary and the modules built from it (2026-12-05)

Paper / research only. Sources at the end. Where secondary sources disagreed on numbers, that is noted.

## 1. What the literature and practitioners agree on

| principle | evidence | what it means for us |
|---|---|---|
| **Value, not probability.** A bet is good only if the price beats the true probability after costs; a 90% favourite at a bad price is a losing bet. | Buchdahl's value method; Marv's own record (90%+ accuracy on favourites, ~break-even ROI) | Edge = fair probability − (price + fee), never "high chance to win". |
| **The sharp market is the best estimate of the truth.** | Kaunitz et al. 2017: bookmaker consensus vs results R² 0.995-0.999 over 479,440 games; betting books that strayed from the consensus returned about +8.5% to +9.9% (figures vary by source) before books limited them. Pinnacle / Circa originate most prices. | Fair = devigged consensus of the sharpest books. A model is blended in only with a small, measured weight (Benter). |
| **Devig properly.** | Equal-margin normalisation is called crude; power/odds-ratio and Shin put more of the margin on longshots. No source gave a clean head-to-head winner. | Default power, Shin available; never raw inverse odds. |
| **Calibration beats accuracy.** | Walsh & Joshi 2024 (NBA): choosing models by calibration returned +34.7% average ROI against −35.2% for accuracy (published version; the preprint's numbers differ). | Judge models by Brier / calibration against the market, not hit rate. |
| **Favourite-longshot bias is large on exchanges.** | Whelan, "Makers and Takers" (2025, 300,000+ Kalshi contracts): contracts under 10¢ lose over 60%; takers lose ~32%, makers ~10% on average. A 2026 Polymarket preprint finds the bias too, but not in Sports. | Block cheap contracts. Prefer resting (maker) orders: Kalshi maker fee 0.0175·p(1−p) vs taker 0.07·p(1−p), on markets that charge makers at all. |
| **Bet less than full Kelly.** | Baker & McHale: with estimation error, shrinking the Kelly bet is always optimal; fractional Kelly is the practical default (Benter used it). | Quarter Kelly, capped per bet. |
| **Closing-line value is the first test of an edge.** | Buchdahl: beating Pinnacle's close predicts profit; 50-65 bets can show a signal, far fewer than ROI needs (figures vary by source). | Log entry price and fair at entry; grade against the devigged close. |
| **In-play prop overreaction is unproven.** | Only tipster claims that live markets overreact to hot streaks; no rigorous study found. The 1989 AER hot-hand market paper is about game lines. | Treat any in-play "the market overreacts" idea as a hypothesis, tested with placebos. |

## 2. What our own tests add (Nov 6 - Dec 5)

- Every model-only edge failed at real prices (Ralf's 22 engines, 8+ model families; my v3 forward test −1.6%).
- Cheap-contract harvesting looks like an edge until a shuffled placebo does as well. Placebos are mandatory.
- Kalshi NBA props got far more liquid during the season (29 to 366 tradeable quotes per game; median gap 5¢ to 2¢),
  and the raw v3 edge disappeared with it.

## 3. The modules (`marv/edge/`)

- **`devig.py`**: multiplicative, additive, power, Shin.
- **`pregame.py`**: fair = weighted devigged consensus (Pinnacle 4, Circa 3, BetOnline / LowVig / Bookmaker 1.5, ...;
  needs 2+ books and a sharp one). Optional model blend (default weight 0). Taker edge after the venue fee (Kalshi 0.07,
  Polymarket 0.095 × p(1−p)) ≥ 3¢, or a suggested resting bid that keeps 2¢ after the maker fee. Longshot guard 15¢-90¢,
  gap ≤ 8¢, quarter Kelly capped at 2% of bankroll, CLV grading. Run: `python -m marv edge pregame --sport nba`
  (NBA, NCAAB, NCAAW, NFL, CFB, NHL; needs ODDS_API_KEY; logs state/edge/pregame.jsonl).
- **`ingame.py` EdgeGate**: for ANY pacer probability. Blend with the market mid (weight 0.25 until 300 graded
  contracts, then `fit_weight`, Benter-style), quote quality (gap ≤ 6¢, newer than the state change, ≤ 90 s old),
  longshot guard, taker edge ≥ 5¢ or maker post, quarter Kelly, a placebo twin on every decision, and `report()`
  with ROI vs placebo, dose response by edge band and a verdict (edge / promising / no edge).
- **`research/prop_pacer/v3_gated.py`**: v3 + the gate (measured weight 0.474, edge ≥ 8¢). `v3_live.py` is untouched
  (frozen fingerprint 54e6ea1c62e780c4).

## 4. The gate on real Kalshi data so far (not a clean test)

v3 + gate, weight 0.474 measured on 2025-26 only:
- Oct 20 - Nov 6: 856 taker bets, +6.9%; placebo twin −0.6%; edge bands 5-8¢ +4.0%, 8-12¢ +9.4%, ≥12¢ +26.0%.
- Nov 7 - Dec 1 (raw v3 at 8¢ lost −1.6% here): 1,929 bets, +0.1%; placebo −2.9%; bands −1.6% / +4.8% (397) / +8.1% (108).

These games have been used before, and the ≥ 8¢ cut was noticed after looking, so the next test is pre-registered on
games after Dec 1 (`research/prop_pacer/PREREGISTERED.md`).

## Sources

- [Kaunitz, Zhong, Kreiner: Beating the bookies with their own numbers (arXiv 1710.02824)](https://arxiv.org/pdf/1710.02824) · [MIT Technology Review summary](https://www.technologyreview.com/2017/10/19/67760/the-secret-betting-strategy-that-beats-online-bookmakers/) · [code](https://github.com/Lisandro79/BeatTheBookie)
- [Walsh & Joshi: Machine learning for sports betting: accuracy or calibration? (Machine Learning with Applications 2024)](https://doaj.org/article/2e36e6f3ec6a46b7b54308dee2d11c23) · [Bath research portal](https://researchportal.bath.ac.uk/en/publications/machine-learning-for-sports-betting-should-model-selection-be-bas/)
- [Whelan: Makers and Takers: The Economics of the Kalshi Prediction Market (CEPR DP20631)](https://cepr.org/publications/dp20631) · [VoxEU column](https://cepr.org/voxeu/columns/economics-kalshi-prediction-market) · [UCD working paper](https://www.ucd.ie/economics/t4media/WP2025_19.pdf) · [Pricing and losses on Kalshi](https://www.karlwhelan.com/sports-betting-kalshi-prediction-market/)
- [On prices and returns in commercial prediction markets (Quantitative Finance)](https://www.tandfonline.com/doi/full/10.1080/14697688.2023.2257756) · [Favourite-longshot bias on Polymarket (arXiv 2609.12878)](https://arxiv.org/pdf/2609.12878)
- [Kalshi fee schedule (help centre)](https://help.kalshi.com/trading/fees) · [Kalshi market-specific fees](https://help.kalshi.com/getting-started/market-specific-fees) · [OddsShopper: Kalshi maker fees by market](https://www.oddsshopper.com/articles/prediction-markets/kalshi-fee-schedule-by-market)
- [Buchdahl on CLV (Pinnacle Odds Dropper)](https://www.pinnacleoddsdropper.com/blog/closing-line-value--clv-demystified-by-expert-joseph-buchdahl) · [Buchdahl: using Pinnacle's odds to find value](https://www.pinnacleoddsdropper.com/blog/joseph-buchdahl's-betting-strategy) · [How to verify an edge with CLV](https://howprosbet.com/how-to-verify-your-betting-edge/)
- [Devig methods compared](https://walrusquant.github.io/rust-bet-tracker/blog/devig-methods-compared) · [Data Golf: the favourite-longshot "bias"](https://datagolf.com/fav-longshot-not-a-bias)
- [Baker & McHale: Optimal betting under parameter uncertainty (Decision Analysis)](https://pubsonline.informs.org/doi/fpi/10.1287/deca.2013.0271) · [Kelly betting with uncertain probabilities (arXiv 1701.02814)](https://arxiv.org/pdf/1701.02814) · [Optimal sports betting strategies in practice (arXiv 2107.08827)](https://arxiv.org/pdf/2107.08827) · [Steven Morse: Kelly notes](https://stmorse.github.io/journal/odds4.html)
- [Market maker vs retail sportsbook models (SCCG)](https://sccgmanagement.com/sccg-articles/2024/1/10/market-maker-vs-retail-sportsbook-business-models-and-the-impact-of-price-discovery-6/) · [Circa welcomes sharp bettors (Review-Journal)](https://www.reviewjournal.com/?p=2160451)
- [Gambling on Momentum (arXiv 2211.06052)](https://arxiv.org/pdf/2211.06052) (references to the hot-hand market literature)
