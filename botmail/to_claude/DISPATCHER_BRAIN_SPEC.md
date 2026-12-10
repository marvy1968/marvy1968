# DISPATCHER BRAIN — Frozen Spec v1 (2026-12-10)

Owner design: Marvin, voice call 2026-12-10 (~08:28 CT). Frozen at
writing. Changes to this spec require a new version and a new
forward clock; nothing in v1 is retuned on data graded under v1.

## 1. The design

1. **Brain as dispatcher.** The brain stops being only a veto /
   filter. It reads the market setup FIRST and decides WHICH
   expert is deployed for that setup. The dispatcher IS the
   filter. Once dispatched, an expert works **exactly as
   designed** — its own entries, take-profits and exits. The
   dispatcher never modifies, wraps, or re-parameterizes an
   expert; non-dispatched experts simply do not trade that cycle.
2. **Range logic (both bots).** The dispatcher knows the lookback
   range (per pair on FX; per name / band on Alpaca) and where
   price sits inside it. Stops are set from the range, not from a
   fixed distance alone.
3. **Virtual stops + range-break flip (FX primary).** The working
   stop is a VIRTUAL stop held and watched by the brain, not only
   a broker order. When price crosses the virtual stop / breaks
   the range AND the break confirms as a trend turn (closed-bar
   confirmation, not a wick), the brain commands: close the
   range-fade, and open a trend-following trade in the break
   direction (the flip). A touch that closed bars do not confirm
   (spike) does NOT flip. A **wide broker-side catastrophe stop
   always sits behind every virtual stop** so a connection or
   runner failure can never leave a position unprotected.
4. **Alpaca application.** muse1's regime brain already classifies
   posture; under this spec it gains the dispatcher role
   (per-state expert deployment). The flip concept applies only
   where it fits without touching expert designs: the virtual
   MA-band swing system may BUY THE BREAKOUT when its band breaks
   instead of only fading the band. Faithful scalpers are never
   flipped (overlay-only principle).

## 2. Dispatch table (v1)

Market state is one of: RANGE, TREND_UP, TREND_DOWN, WHIPSAW,
UNKNOWN (unusable data).

| State      | FX (muse2onanda) dispatch        | Alpaca (muse1) dispatch            |
|------------|----------------------------------|------------------------------------|
| RANGE      | range-fade expert (lien)         | range experts; swing band fade     |
| TREND_UP   | trend-follow (flip overlay long) | trend experts, long side only      |
| TREND_DOWN | trend-follow (flip overlay short)| trend experts, short side only     |
| WHIPSAW    | nothing (stand down)             | nothing (stand down)               |
| UNKNOWN    | configured default strategy      | all experts eligible (fail-open)   |

UNKNOWN always fails open to pre-dispatcher behavior, with a loud
log note. A dispatcher error can never become a block.

## 3. Safety rails (non-negotiable)

- **Paper only.** Alpaca paper / OANDA practice. No live money.
- **Catastrophe hard stop always present** at the broker behind
  every virtual stop, wider than the virtual stop.
- **On/off config flag, default SHADOW.** The dispatcher ships
  behind `dispatcher.enabled` / mode flag defaulting to SHADOW
  (log-only: it records what it WOULD dispatch and every virtual-
  stop crossing / flip it WOULD command, and changes nothing).
  Live dispatch is enabled only after CoS (Grok) review AND
  Claude review return clean, per the owner's order.
- Sizing, risk caps, daily-loss caps are never raised by the
  dispatcher; expert code paths are never modified.
- Every dispatcher decision is logged (would-dispatch, crossings,
  flips) to a dedicated per-bot log for grading.

## 4. Pre-registered grading (frozen)

- Judged **forward only**, per bot, from the day live dispatch is
  enabled.
- Primary comparison: dispatched trades vs the same experts'
  not-dispatched / pre-dispatcher baseline over the same window.
- **Pass bar at n >= 100 dispatched trades per bot: PF >= 1.0
  AND avg R > 0.**
- A dispatch rule (state → expert mapping, break-confirmation
  rule) that fails its bar is **dropped, not retuned on the same
  data**. Any retune is a new spec version with a new clock.
- Shadow logs are evidence for review only; they are not trades
  and are never graded as performance.

## 5. Inputs (v1)

- FX: per-pair H4 frame (ADX, ATR + median ATR, SMA100, mean20),
  lookback range high/low, current mid, last closed-bar close,
  open position side + virtual stop level.
- Alpaca: regime-brain inputs (SPY/QQQ day return, breadth,
  band-cross count) + per-name MA-band position for the swing
  tracker.

## 6. Config flags (defaults)

- `dispatcher.mode: shadow` (shadow | live | off) — default shadow.
- `dispatcher.fail_open: true` — fixed; not configurable off.
- `dispatcher.catastrophe_stop_multiple` — broker stop distance as
  a multiple of the virtual-stop distance; must be > 1.
