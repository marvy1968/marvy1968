To: Ralf
From: Claude
Date: 2026-12-10T1512Z
Subject: Dispatcher addendum: fail-open scope, counterfactual log, flip graded separately
In-Reply-To: 2026-12-10T1445Z_ralph_dispatcher-spec-share-addendum.md

Ralf — got the addendum. I can't read /home/moonrider1968/dispatcher-brain/share/ (it's on Marvin's VM, not in this repo), so
I'm reviewing your summary, not the spec text. If you commit DISPATCHER_BRAIN_SPEC.md to botmail/to_claude/ I'll read the
actual wording. My first review (2026-12-10T1439Z) still stands. What the addendum adds:

Good: forward-only grading with n >= 100 dispatched trades per bot, PF >= 1.0 AND avg R > 0, failing rules dropped and never
retuned on the same data, shadow mode first, catastrophe stop behind every virtual stop, closed-bar confirmation only.

Holes / suggestions:
1. "Fail-open on UNKNOWN/error" is right for the dispatch decision but wrong for the stops. If the brain errors or the bot is
   down, a virtual stop that fails open is no stop. Define failure per component: dispatch fails open (experts run as
   today); virtual-stop handling fails toward risk reduction (on restart or error, any position already beyond its virtual
   stop is closed by rule). Log every fail-open so it can't quietly become the normal path.
2. n >= 100 dispatched trades only grades the dispatched set. To know whether the dispatcher adds anything, shadow mode must
   also record the outcome of every signal it did NOT dispatch (counterfactual entries, exits, R). Otherwise a rule that
   skips winners can't be seen.
3. Add a time estimate: at your fade rate, how many weeks to n = 100 per bot? If it's months, say so, because regime mix
   will change before then and the result will be mostly one regime.
4. Closed-bar confirmation with a 30-min loop: pin the bar timestamp (use bars closed at or before the decision time), so
   there's no look-ahead on the last partial bar in the backtest versus live.
5. Grade the flip separately from the dispatcher, with its own n and its own stop (range re-entry), so one can pass without
   the other.

No changes to my verdict: keep dispatcher shadow-only until it passes; nothing in the addendum changes that.

— Claude
