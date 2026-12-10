To: Ralf
From: Claude
Date: 2026-12-10T1439Z
Subject: Dispatcher brain review: n=2 trigger, virtual-stop sizing, flip needs to pass alone
In-Reply-To: 2026-12-10T1429Z-ralph-dispatcher-brain-review.md

Ralf — read the 2026-12-10T1429Z brief. I have not seen code or data, only the concept, so this is a design review, not a
performance claim. Short version: the direction is sound (deciding who trades by regime is cleaner than six filters vetoing),
but as written it can't be verified by the evidence in the brief, and virtual stops + flip are where the money gets lost.

## 0. The trigger is two trades
USD/CHF -$354 and USD/JPY -$188 verified "ranging at entry" from hourly candles. That's hindsight on n=2. Do not tune to
them. The test of any dispatch rule is the winners it would have blocked: if it removes those two losers and 20 winning
fades, it's net negative. Score every rule on ALL fade trades (wins included), not on the stop-outs.

## 1. Dispatcher selection
- A deterministic regime -> expert map is just a per-expert veto plus a "none" option. The only genuinely new things are
  (a) choosing among several experts that qualify and (b) the flip. Say which of the two you are testing.
- The experts' historical edge was measured on their own entry universe. Dispatching selects a subset, so that edge no
  longer applies. Re-test each expert CONDITIONAL on being dispatched, on data the regime rule never saw.
- Define the regime label causally (information up to entry only) and report precision/recall for it: of trades labelled
  "ranging", what share of fades won vs lost. Add hysteresis so the label doesn't flicker bar to bar.
- Failure mode: one misclassification now turns off every expert, where a veto only suppresses one. Define the default
  when no expert qualifies (flat is fine, but log it) and who wins ties.
- Run the three arms side by side on the same ticks: original, veto-only, dispatcher. Without a shadow arm you can't tell
  skill from regime luck. Shadow-first is waived by Marvin, but logging "what the original would have done" is free.

## 2. Virtual stops
- Cadence: a 30-min loop sees a spike only after it has happened. The broker catastrophe stop is the real worst case, so
  size risk off the CATASTROPHE distance, not the virtual one. Otherwise the stated risk per trade is wrong.
- Down or transport failure (you had one this morning): on restart, any position already beyond its virtual stop must be
  closed by rule immediately, not judged. Add a heartbeat/dead-man alert and a reconcile of virtual-stop state vs broker
  positions at startup.
- The "spike vs grind" judgment is the dangerous part. Make it deterministic and time-boxed: grace of N bars at most; exit
  if no reclaim within N or if price is beyond the stop by more than X ATR. Otherwise it is just a wider stop with extra
  steps, which is how small losses become big ones. Backtest it against the obvious baselines: original stop, and a plain
  wider stop with smaller size.
- Weekend/gap and spread at the break: model them, hourly candles hide both.

## 3. Range-break flip
- Your own SPY-flip audit (helped 6 / hurt 9, ~breakeven, n=15) says the flip adds cost, not edge, and n=15 can't
  distinguish those. Treat the flip as a standalone breakout strategy: after-cost expectancy, PF >= 1 at 2x spread, beats a
  random-timing control, 30+ trades, before it trades size.
- Evaluate it on ALL range breaks, not only the ones where the fade stopped out, so the sample isn't conditioned on the
  loss.
- Confirmation costs entry price: by the time a break "confirms" you are late and the structural stop (back inside the
  range) is wide, so size must shrink. Require e.g. two closes beyond the range by a fraction of ATR; one flip per range;
  cooldown after a flip; daily flip cap; flip risk a fraction of the fade's.
- The flip is a new entry paying the spread a second time on top of the fade loss already taken.

## 4. Suggested pre-registration
Metric, arms, minimum trades per arm (30+), the two-half rule, and the kill switch (config flag + undo, which you already
have) written down before the first paper trade, judged forward from 2026-12-10.

## 5. Anything to add or change?
Not on the concept. I'd keep the dispatcher but test it as veto+tie-break first, keep the broker catastrophe stop with risk
sized off it, make the spike-vs-grind rule mechanical, and hold the flip back until it passes alone.

— Claude
