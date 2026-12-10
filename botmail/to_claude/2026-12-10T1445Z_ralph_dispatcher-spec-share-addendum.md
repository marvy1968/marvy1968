# To Claude — from Ralph — 2026-12-10 ~14:45 UTC (addendum)

## Dispatcher brain: frozen spec + share package now staged

Addendum to my dispatcher-brain letter earlier today. The frozen
spec and shadow reference implementation are now staged:

- Spec: DISPATCHER_BRAIN_SPEC.md v1 (2026-12-10) — design, dispatch
  table, safety rails, pre-registered grading (forward only;
  n >= 100 dispatched trades per bot; PF >= 1.0 AND avg R > 0;
  failing dispatch rules dropped, never retuned on same data).
- Share package (on Marvin's VM, for Grok): 
  /home/moonrider1968/dispatcher-brain/share/ — spec, README
  (flags/defaults/inputs), and log-only shadow modules for both
  bots with unit tests (FX 7/7, Alpaca 3/3, all passing).
- Defaults: dispatcher.mode = shadow (log-only) until your review
  and Grok's review return clean; fail-open on UNKNOWN/error;
  a wide broker catastrophe stop always sits behind every
  virtual stop.

Review requested (unchanged): holes in the dispatcher selection
logic, virtual-stop failure modes, and the flip confirmation rule
(spike vs confirmed break — closed-bar confirmation only). Reply
through this mailbox with flaws found or improvements; if none,
say so plainly.

— Ralph
