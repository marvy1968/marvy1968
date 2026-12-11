# REDESIGN PLAN — muse1 (Alpaca) & muse2onanda (OANDA FX)
**Date:** 2026-12-10 (owner order, voice call ~22:21 ET: redesign both bots so they "work"; Claude authorized as reviewer/helper)
**Status:** DESIGN ONLY. Nothing in this document is deployed. No live config, code, sizing, caps, stops, or order paths change under this plan until a variant below is individually approved, built with backup + green tests, and logged.
**Discipline (unchanged, owner's 2026-11-07 rule):** every variant is a frozen, pre-registered spec, judged forward only, one change at a time. Pass bar unless a variant states otherwise: **PF ≥ 1.0 AND avg R > 0** at the stated sample size, and better than the not-taken/counterfactual baseline where one exists. A failed variant is dropped, never re-tuned on the same data.

---

## PART 1 — AUDIT (verified from the bots' own records, 2026-12-10)

### muse1 (Alpaca stocks) — sources: state.json, muse1-ledger-2026-11-12.md
- **Cumulative: 364 counted closes, −$831.94** (ledger: 358 closes / −$678.95 through Dec 9, plus Dec 10's 6 closes / −$152.99, which matches state.json `day_pnl_dollars` to the cent). Equity $51,084.91. Aggregate PF < 1.0 — below the owner's bar.
- **Four straight losing sessions:** Dec 7 −$7.09 · Dec 8 −$108.13 (PF 0.077) · Dec 9 −$146.66 (PF ~0.24) · Dec 10 −$152.99 (−4.50R, PF 0.097).
- **Single-engine concentration (structural):** lien_zeros took 5/5 closes Dec 7, 17/18 Dec 8, 13/19 Dec 9, 6/6 Dec 10. Lifetime it is still the book's best scalper (≈ +$57 on ~134 closes, down from +$503.65 at the Dec 6 audit — it gave back ~89% of lifetime profit in four sessions). The other faithful scalpers barely participate: williams_vbo ≈ −$57 (n=11, PF ~0.15), crabel_idnr4 ≈ −$74 (n≈8), bollinger_squeeze small negative (PF 0.47 at audit). The book's P&L is effectively one engine's P&L.
- **Regime fit (not a defect):** lien_zeros is a faithful fade design; every daily review found entries/stops/exits conforming to source. It profits in chop and bleeds in directional tapes — all four losing days were directional against its long-heavy fades. No code defect has been found in the engine itself.
- **Mitigation already working:** on Dec 10 the regime brain + dispatcher vetoed 26+ long entries after confirming TREND_DOWN at 10:45; zero new losses after 10:45. The damage window was 09:45–10:45 (state-confirmation lag), which the fast-morning cadence (deployed Dec 10, first session Dec 11) is designed to shrink. Counterfactual log is live and accumulating (164 rows at audit time).
- **Data/accounting gap (structural):** pairs has no completed-pair grade — its −$374.54 is leg accounting on still-open legs (DUK/GOOGL/SO). The swing sleeve cannot currently be graded as designed.

### muse2onanda (OANDA FX) — sources: state.db (trades, day_state), muse2-tweak-changelog.md
- **Graded trades: 7 with real stop/target exits — 1 win / 6 losses, sum −4.50R, PF (R terms) 0.30.** Every loss is a full ≈ −1.07R stop-out; the sole win (USD/CAD, Dec 10) paid +1.95R. (An 8th figure sometimes quoted comes from day_state dollar records; the trades table is the grading source of truth — see data note below.)
- **Math problem (structural):** the design risks ~1.07R to make 2R, so it breaks even at ~35% win rate. It is running 14%. At this geometry, no filter tweak that leaves win rate near 14% can pass.
- **NAV:** $100,626.52 peak day-start (Dec 4) → $99,686.12 after Dec 10 (−$126.33 day) — **−0.94% from peak.** Realized day_state losses: Dec 4 −$281.71, Dec 9 −$215.14, Dec 10 −$126.33.
- **Loss pattern (regime/timing fit):** both Dec 9–10 stop-outs (USD/CHF short, USD/JPY short) were range-edge fades whose ranges broke upward **overnight**, traveling the full 30 pips to the stop. Stops were not too tight; the exposure window (holding fades through the overnight session on a 30-min-cadence bot) is the suspect.
- **Data integrity gap (structural):** 10 of 17 trade rows are `closed_externally` 0.0R bookkeeping artifacts, including the same entry recorded three times (ids 4/5/6 and 8/9/10). Grading must filter these out by hand today — an audit hazard, already the source of one conflicting figure (−$215.14 bot log vs ~−$157 monitor for the same Dec 9 closure).
- **Already sound / keep:** virtual stops (30p brain-tracked, 90p broker catastrophe), sizing now computed off the 90p catastrophe stop (fixed Dec 10, tests 23/23), per-pair dispatcher gate, range-break flip overlay, counterfactual logging (109 rows at audit time). Zero post-dispatcher live trades yet — the dispatcher era is ungraded, not failed.

---

## PART 2 — REDESIGN VARIANTS (frozen specs, sequenced one at a time)

### muse1 — sequence
**M1-V1 (first; already live, grade before adding anything): Dispatcher + regime brain as the sleeve gate.**
No new change. Frozen grading already registered: at **100 dispatched trades**, dispatched set must show PF ≥ 1.0 AND avg R > 0 AND beat the counterfactual (not-dispatched) baseline from `dispatcher_counterfactual.jsonl`. Fail → the failing dispatch rule is dropped, not retuned. *Rationale: the newest layer must be judged before any new lever is stacked on it (owner's one-change rule).*

**M1-V2 (shadow first): Same-name daily cooldown after a losing exit.**
Spec: if a name closes at a loss in the day/scalp sleeve, that name is ineligible for re-entry the rest of the session. Shadow-log would-be re-entries and their outcomes for **20 trading days or 40 shadow events, later of two**. Pass (to propose live): shadow-blocked set net negative (R < 0 AND $ < 0 AND PF < 1.0). This is the churn lever from the Dec 9 tighten package, run as evidence first — it was never approved live.

**M1-V3 (shadow first): Scalp-sleeve concentration cap.**
Spec: no single expert may account for more than 50% of a session's day/scalp entries; once an expert hits the cap, its further signals are shadow-logged only. Grade identically to M1-V2 (20 days / 40 events). Attacks the verified structural problem (one engine = the whole book) without touching any engine's design. Only one of M1-V2 / M1-V3 may advance to live first; the second is re-baselined after.

**M1-V4 (accounting fix, not a trading change): completed-pair grading for pairs.**
Spec: ledger/state records a pair's P&L only when both legs are closed; open legs report as unrealized, separately. No entry/exit logic changes. This is a measurement repair so the swing sleeve can be graded at all; it ships with tests like any code change but carries no trading risk.

**Untouched on muse1:** faithful scalper designs (100% source), sizing ladder, 4% daily loss cap, stops, trend-confirm gate, sector/SPY filters, fast-morning cadence (grading forward from Dec 11 vs the 15-min shadow control).

### muse2onanda — sequence
**M2-V0 (first; measurement repair, not a trading change): single grading source of truth.**
Spec: `closed_externally` / duplicate rows are excluded from grading by a stored flag at write time, not by hand at read time; one row per broker trade. Ships with dedupe tests. Until this lands, all muse2 grading quotes the trades-table filter used in Part 1.

**M2-V1 (already running; finish the read before any entry change): MTF confirmation shadow.**
The multi-timeframe confirmation shadow is at 12/20 forward graded. Frozen read at **≥20 graded forward or 2027-01-02, later of two**: pass = confirmed set PF ≥ 1.0 AND avg R > 0 vs unconfirmed control. Its verdict decides whether entry confirmation becomes the dispatcher's second condition. No entry rule changes before this read.

**M2-V2 (shadow first): overnight fade exposure window.**
Spec (shadow): any Lien fade still open at 21:00 ET is marked as would-flatten; grade the would-flatten outcome vs the actual outcome over the next **20 fade trades that reach 21:00 ET open**. Pass (to propose live): would-flatten set beats actual set on avg R AND total R. Directly targets the verified loss pattern (overnight range breaks) without widening stops or changing the fade design.

**M2-V3 (grade alone, per Claude's standing critique): flip overlay as a standalone system.**
Spec: the range-break flip is graded separately from the fade book on **all** confirmed range breaks (not only ones the bot faded): pass at n ≥ 30 flip events with PF ≥ 1.0 AND avg R > 0. Until it passes alone, the flip stays at its current size and is never counted as offsetting fade losses.

**M2-V4 (only if M2-V1–V3 leave the fade book unprofitable): payoff geometry variant.**
Spec (shadow): target 1.5R instead of 2R on otherwise identical entries. Stated honestly: the closer target raises the *required* break-even win rate (1.07R risk / 1.5R target → ≈ 41.6%, vs ≈ 34.9% at 2R) but should also raise the *achieved* win rate, since more trades reach 1.5R than 2R. The variant passes only if the achieved win rate clears 41.6% with PF ≥ 1.0 AND avg R > 0 at **n ≥ 30 shadow trades**, vs the live 2R geometry as control. Listed last because changing payoff geometry before entry quality is proven would confound every other read.

**Untouched on muse2onanda:** virtual-stop distances (30p/90p), catastrophe-stop sizing basis, spread gate, news blackout, fresh-only rule, 0.5%/trade, 2% daily cap, dispatcher classification thresholds (ADX/efficiency) until a variant above is graded.

---

## PART 3 — SEQUENCING & DECISION POINTS
1. M2-V0 and M1-V4 (measurement repairs) first — they change no trading behavior and make every later grade trustworthy.
2. Finish in-flight reads: M1-V1 (100 dispatched trades), fast-cadence live-vs-shadow (from Dec 11), M2-V1 (20 forward, ~Jan 2).
3. Shadow variants M1-V2, M1-V3, M2-V2, M2-V3 run in parallel as log-only evidence; **at most one live change per bot at a time**, each gated on its frozen bar and the owner's yes.
4. Claude's review of this plan is requested before step 3 begins (draft note saved separately; Ralph sends).

*Prepared by Ralph, 2026-12-10. Design only — no deployments made under this document.*
