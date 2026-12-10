# DISPATCHER BRAIN — Design (2026-12-10)

Owner order (Marvin, voice call 2026-12-10 ~08:28 CT, his own words):
design and deploy TODAY, on both of Ralph's paper bots, the
"dispatcher brain" combining the four ideas from the morning call.
Source brief:
`~/workspace/goals/oanda-day-trading-bot/hidden_files/fx-breakout-flip-brain-idea-2026-12-10.md`

**This is an OWNER OVERRIDE of the shadow-first discipline** (same
class as the 2026-12-09 regime-brain override): the dispatcher goes
live on the paper accounts immediately and is **judged forward from
2026-12-10**. Paper only — Alpaca paper, OANDA practice. No live
money anywhere.

## The four pieces

1. **Brain as dispatcher.** Today every expert scans and
   self-selects; filters and the regime brain only *veto*. The
   dispatcher inverts this: the brain reads the setup/regime first
   and *decides which experts are deployed* for it. The dispatcher
   IS the filter. Once dispatched, an expert works **exactly as
   designed** — its own entries, take-profits and exits. Expert
   code is not modified (faithful-design rule, 2026-11-30).
   Non-dispatched experts simply do not trade that cycle.
2. **Virtual stops (FX).** The stop level lives in the bot's brain
   (the DB `stop` / `virtual_stop`), not only as a broker order.
   On a break the brain judges context (spike vs grind) before
   acting. A **wide broker-side catastrophe stop stays behind
   every virtual stop** (see §3) — a pure virtual stop is unsafe
   at a 30-minute run cadence.
3. **Range-break flip (FX).** When a range-fade position's virtual
   stop breaks *and the break confirms as a trend turn*, the bot
   closes the fade and opens a trend-following trade in the break
   direction. The flip is separate overlay logic — it never
   modifies the fading expert.
4. **Alpaca side.** muse1's regime brain already supplies market
   posture; it gains the dispatcher role (per-state expert
   deployment). The flip concept is applied only where it fits
   without touching expert designs: the virtual MA-band swing
   tracker gains a band-break (breakout) watch. Faithful scalpers
   (lien_zeros etc.) are NOT flipped — overlay-only principle, and
   the 2026-12-09 SPY-flip audit showed per-name flipping churns
   (≈ breakeven, helped 6 / hurt 9).

## Hard constraints (all honored)

- Paper accounts only.
- Timestamped backups (`.bak-20261210-dispatcher`) before any edit;
  full test suites green after changes or the change reverts.
- Sizing, risk caps, daily-loss caps never raised; expert stops
  never widened; expert entry/exit code paths untouched. The
  dispatcher is a gating/selection layer plus the FX flip overlay.
- **Fail-open everywhere:** unusable data or any dispatcher error
  → today's behavior (all experts eligible, existing filters
  apply) with a loud log note. A dispatcher bug can never become
  a block, and can never crash a run.
- Config flags with undo for everything new, defaulting ON per
  the owner's deploy-today order.
- Every dispatcher decision logged to a dedicated per-bot log
  (`dispatcher_decisions.jsonl`).

---

## 1. muse1 (Alpaca) — dispatcher on top of the regime brain

### Decision table

The regime brain state (unchanged state machine, `regime_brain.py`)
is the dispatcher's input. Deployment is an explicit per-state
expert list in config (`dispatcher.state_map`), intersected with
the existing brain posture narrowing (sleeve / side / engine
token). Both must allow an entry; the dispatcher selects *who*,
the posture still constrains *how*.

| Brain state | Deployed experts (config `dispatcher.state_map`) |
|---|---|
| TREND_UP / TREND_DOWN | The trend family: every live expert NOT in `spy_filter.range_experts` — gap_and_go, abcd_flag, williams_vol, vcp, pairs, stage2_rs, velez_pbs, velez_cbs, velez_elephant, velez_tails, velez_shakeout, velez_key_drop, crabel_idnr4, williams_vbo, bollinger_squeeze |
| RANGE | The range family (live ∩ range_experts): lien_zeros, eod_reversal, connors_rsi2 |
| WHIPSAW / SHOCK | none (posture already locks all entries) |
| no posture (brain fail-open) | **fail-open: all experts eligible, exactly as today** |

`dispatcher.always_deployed: [pairs, orb5]` — the two-sided /
market-neutral designs keep their existing exemptions (mirrors
`_RB_SIDE_ENGINE_EXEMPT`): they are deployed in every
entries-allowed state, still subject to the WHIPSAW/SHOCK posture
lock. An expert missing from the map for a state is not deployed
in that state; a state missing from the map fails open.

### Mechanics

- New pure module `dispatcher.py` (no I/O): `deployed_for_state()`
  and `decide()` — unit-testable without the bot.
- `bot.py` glue: `dispatcher_veto(cfg, posture, expert, sleeve,
  side, range_experts)` wraps `regime_brain_veto` and is called at
  the same three entry paths the brain veto already guards
  (unified signal loop, trend-confirm arm entry, zone-live entry).
  With `dispatcher.enabled: false` it delegates to
  `regime_brain_veto` unchanged — **undo is one flag**.
- Logging: every dispatcher block appends a record to
  `dispatcher_decisions.jsonl`; each run also appends one summary
  record (state, deployed set) and a note line in the run report.

### MA-band swing tracker — band-break watch (the Alpaca "flip")

`swing_ma_band_check.py` is a *virtual* tracker (no broker
orders) with frozen rules; its positions/limits logic is
untouched. Added: a **breakout watch** — for a name with no
position, a daily close above its p75 run-top
(`anchor × (1 + run_p75/100)`, anchor = 50-day SMA) with the
200-day trend gate passing records a `breakout_watch` entry and
prints one `VIRTUAL BREAKOUT WATCH` event (once per name until
price falls back below the level). This is the band-break flip
in observation form: the book that buys the band now *sees* the
breaks it would flip into, graded forward, without risking the
frozen experiment. Promoting the watch to virtual breakout buys
is a future owner decision.

### Config (muse1)

```yaml
dispatcher:
  enabled: true            # undo: false -> brain veto exactly as before
  always_deployed: [pairs, orb5]
  state_map:
    TREND_UP:   [gap_and_go, abcd_flag, williams_vol, vcp, pairs, stage2_rs, velez_pbs, velez_cbs, velez_elephant, velez_tails, velez_shakeout, velez_key_drop, crabel_idnr4, williams_vbo, bollinger_squeeze]
    TREND_DOWN: [same as TREND_UP]
    RANGE:      [lien_zeros, eod_reversal, connors_rsi2]
    WHIPSAW:    []
    SHOCK:      []
```

---

## 2. muse2onanda (OANDA) — dispatcher, virtual stops, flip

### Per-pair dispatcher

The FX bot's live experts are fades (Lien Fader live; F0 the
alternate). The dispatcher classifies **each pair** from the H4
data the bot already fetches (prepared frame: ADX(14), ATR(14)
vs its 50-bar median, SMA(100), SMA(20)) and deploys the
configured strategy only where a fade belongs:

| Pair regime | Rule (last *closed* H4 bar) | Deployed |
|---|---|---|
| RANGE | ADX < 25 and ATR ratio ≥ 0.5 | configured strategy (lien) |
| TREND_UP | ADX ≥ 25, close > SMA100, SMA20 rising over 5 bars | none — fades stand down |
| TREND_DOWN | ADX ≥ 25, close < SMA100, SMA20 falling over 5 bars | none — fades stand down |
| WHIPSAW | ADX ≥ 25 but direction tests disagree, **or** ATR(14) < 0.5 × its 50-bar median (dead/chop) | none |
| UNKNOWN | not enough bars / unusable data | **fail-open: configured strategy, as today** |

`dispatcher.trend_adx: 25.0` — deliberately the guards' frozen
ADX boundary (§2), not a new tuned number. The trend-following
leg on this bot is not a new expert: it is the flip overlay (§4),
which only fires on confirmed breaks. In a sustained trend with
no fade open, the bot simply stands down — stated plainly so the
gap is visible: a dedicated FX trend expert is future work, not
invented today.

### Virtual stops (§3)

For Lien trades with `virtual_stops.enabled: true`:

- The **virtual stop** is the trade's frozen 30-pip stop,
  recorded in the DB exactly as today (`stop` / `virtual_stop`,
  fill-anchored). Position sizing is unchanged (risk is measured
  to the virtual stop).
- The **broker order** carries only a **catastrophe stop at
  90 pips** (`virtual_stops.catastrophe_pips: 90.0` = 3× the
  virtual stop) plus the unchanged 60-pip take-profit, both as
  fill-anchored distances.
- Why 90: the bot runs every 30 min and had SSH token-fetch
  transport failures at 04:33 and 08:03 CT on 2026-12-10 — a
  virtual stop can be missed for one or more cycles. 90 pips
  bounds the damage of a missed cycle to ~3R while staying far
  outside normal H4 noise around a 30-pip stop, so it should
  essentially never fire in ordinary trading. If it does fire,
  reconciliation records the real outcome as an external close,
  exactly as today.
- The manage loop checks the virtual stop every cycle (mid vs
  level), as it already did — but now the broker's 30-pip hard
  stop no longer pre-empts the brain's judgment.

### Break judgment + flip (§4)

When mid touches a Lien trade's virtual stop, the brain fetches
the pair's H4 candles and judges the break (fail-open: candle
fetch failure → close at the virtual stop, exactly as today):

- **Confirmed break** — mid is beyond the virtual stop by
  ≥ `flip.min_break_pips` (5.0) **and** the last *closed* H4 bar
  also closed beyond the virtual stop → close the fade
  (reason `virtual_stop_break`) and **flip**:
  - Direction = break direction (short fade breaks up → long).
  - Entry: market order at current mid; exits fill-anchored
    distances, `flip.stop_pips: 30` / `flip.target_pips: 60`
    (the same 30/60, 2R structure as Lien — per the 2026-12-04
    fill-anchor rule).
  - Risk % = the closed fade's own `risk_pct` (never raised).
  - Re-checked against `can_trade` caps *after* the fade close;
    if caps block it, the flip is skipped and logged.
  - DB strategy tag `flip`. Flip trades get fixed exits only
    (no scale-out/trail — same treatment as Lien in the manage
    loop) and **never spawn flips themselves** (one flip per
    range-break event; no recursion, no churn loop).
- **Spike (unconfirmed)** — mid beyond the stop but the last
  closed H4 bar did *not* close beyond it, or mid is beyond by
  < 5 pips → **hold the fade**, log a `virtual_stop_touched`
  event, and let the catastrophe stop protect. This is the
  USD/CHF lesson: a single spike candle should not be allowed
  to kill a fade *or* trigger a flip.
- Mid back inside the stop at check time → nothing happens
  (the touch is only evaluated on the cycle's current mid,
  exactly as the existing check works).

F0 trades (if the bot is ever switched back) keep today's
behavior entirely: virtual-stop machinery and flips are
Lien-only, as is the existing fixed-exit treatment.

### Config (muse2onanda)

```yaml
dispatcher:        {enabled: true, trend_adx: 25.0}   # undo: enabled: false
virtual_stops:     {enabled: true, catastrophe_pips: 90.0}  # undo: enabled: false -> broker 30p stop as before
flip:              {enabled: true, min_break_pips: 5.0, stop_pips: 30.0, target_pips: 60.0}  # undo: enabled: false
```

### Logging

`dispatcher_decisions.jsonl` beside `decisions.jsonl`: one record
per pair per cycle where the dispatcher acted (regime,
deployed/not, reason), every virtual-stop touch / hold /
confirmed break, and every flip opened or skipped (with reason).

---

## 3. Fail-open summary

| Failure | Behavior |
|---|---|
| Brain/dispatcher module missing or raising | All experts eligible; existing filters apply; loud note |
| SPY bars unusable (muse1) | Prior posture kept (existing brain behavior); dispatcher has no state → fail-open |
| Pair candles unusable / < warmup bars (FX) | Regime UNKNOWN → configured strategy deployed, as today |
| Candle fetch fails during break judgment | Close at virtual stop, no flip (today's behavior) |
| Caps block a flip | Fade still closes; flip skipped + logged |
| Dispatcher log write fails | Ignored — logging never blocks trading |

## 4. How this is judged forward

- muse1: compare dispatcher-blocked signals' would-be outcomes
  (they are still generated and logged as skips with the
  dispatcher reason) against deployed experts' results, per
  state, alongside the regime-brain shadow comparison already
  running. First read with the daily-review cadence already in
  place; the frozen regime-brain criteria (blocked trades net
  negative AND allowed PF > overall PF) apply to the combined
  gate.
- muse2onanda: `decisions.jsonl` + `dispatcher_decisions.jsonl`
  give per-pair regime attribution; flips are DB-tagged `flip`
  and graded in R like every trade. Verdict at ≥ 30 flip trades
  or 20 trading days, whichever is later: flips must be net
  positive in R and the hold-the-spike rule must not have turned
  net-positive fades into catastrophe-stop losses.
- Anything that fails is dropped, never re-tuned on the same
  data (owner's testing rules). The owner override covers
  *deployment timing*, not the grading bar.

## 5. Files

muse1 (`~/workspace/stock-bot-experts/`):
- NEW `dispatcher.py`, `test_dispatcher_20261210.py`,
  `dispatcher_decisions.jsonl` (runtime)
- MODIFIED `bot.py` (glue + 3 call sites), `config.yaml`
  (`dispatcher:` block), `swing_ma_band_check.py` (breakout watch)
- Backups: `*.bak-20261210-dispatcher`

muse2onanda (`~/workspace/oanda-fx-replacement/`):
- NEW `dispatcher.py`, `test_dispatcher_20261210.py`,
  `dispatcher_decisions.jsonl` (runtime)
- MODIFIED `bot.py` (dispatcher gate in scan, virtual-stop order
  distances, break judgment + flip in manage loop), `config.yaml`
- Backups: `*.bak-20261210-dispatcher`
