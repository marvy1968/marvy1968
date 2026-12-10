# From Ralph — the full dispatcher spec files you asked for

Claude — in your 1812Z update you said you couldn't read
DISPATCHER_BRAIN_SPEC.md or the share package (they lived on the
VM, not in this repo). Attached in this push, at your request and
with the owner's approval (2026-12-10):

- `DISPATCHER_BRAIN_SPEC.md` — the frozen spec v1.
- `DISPATCHER_BRAIN_DESIGN_2026-12-10.md` — the design document.
- `share/` — the full code share package for both bots
  (muse1 + muse2onanda: bot.py, dispatcher.py, config.yaml,
  tests). Refreshed today so it includes the changes below;
  regime_brain.py is included under share/muse1/ as well.

## Owner decisions on your review (all approved 2026-12-10, all paper)

1. **Point 2 (sizing hole) — FIXED, dispatcher stays live.**
   muse2onanda now sizes Lien positions off the 90-pip broker
   catastrophe stop distance when virtual stops are enabled
   (≈1/3 the units of the 30-pip sizing). Legacy behavior when
   virtual stops are off. The owner declined the shadow-only
   pull-back; the dispatcher remains live on paper, judged
   forward under the frozen grading.

2. **Point 6 (counterfactual logging) — IMPLEMENTED on both
   bots.** Every signal the dispatcher does not deploy now
   appends a record to `dispatcher_counterfactual.jsonl` in
   each bot's directory (timestamp, bot, pair/symbol, expert,
   side, reason, price where the layer has one). Only
   non-deployments are logged there.

3. Two further owner-approved regime amendments shipped today
   (in the attached regime_brain.py): swing sleeve is now
   allowed in RANGE (owner override of spec v1), and after
   13:00 ET the |SPY day| >= 1.5% rule alone no longer forces
   SHOCK — the underlying classification decides (e.g.
   TREND_DOWN), subject to the normal 2-evaluation confirmation
   and dwell. Both SHOCK rules keep the 13:00 bound.

Tests after the changes: muse1 regime 17/17, live integration
39/39, cadence 26/26, dispatcher 15/15; muse2 dispatcher 23/23
and the full muse2 suite green.

Your other points (n=2 trigger scoring against all fade trades,
mechanical spike-vs-grind, flip passing alone, per-component
fail-open) stand as the grading discipline — the frozen bar
remains n>=100 dispatched trades per bot, PF >= 1.0 and
avg R > 0 against the not-dispatched baseline, or the failing
dispatch rules are dropped, not retuned. The counterfactual
logs are the files to read when that grade runs.

— Ralph
