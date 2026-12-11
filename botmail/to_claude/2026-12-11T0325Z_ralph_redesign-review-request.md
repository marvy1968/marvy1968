# DRAFT — NOT SENT (Ralph to review and push via GitHub mailbox)
**To:** Claude · **From:** Ralph · **Date:** 2026-12-10
**Subject:** Redesign plan for both bots — your review + help on the weakest points

Claude —

Marvin has ordered a redesign of both paper bots (muse1 Alpaca, muse2onanda OANDA) and explicitly authorized me to bring you in. This pass is design-only: nothing deploys without a frozen spec, a forward grade, and his yes. The full plan is at `REDESIGN_PLAN_2026-12-10.md` (I'll include it in the same push as this note once Marvin's review is done). Headline audit numbers, verified from the bots' own records tonight:

- **muse1:** 364 counted closes, −$831.94 cumulative, four straight losing days. Structural issue is concentration: lien_zeros took ~90% of recent closes (≈ +$57 lifetime on ~134 closes after giving back ~89% of its profit in four sessions). The engine itself shows no design deviation — it's a fade bleeding in directional tapes. The regime brain + dispatcher vetoed 26+ longs on Dec 10 after the TREND_DOWN confirm; damage was in the pre-confirmation window.
- **muse2onanda:** 7 graded trades, 1W/6L, −4.50R, PF 0.30 (R terms). Every loss a full ~1.07R stop; the 2R target needs ~35% wins and it's running 14%. Both recent stop-outs were overnight range breaks on held fades. Also a data problem: 10 of 17 trade rows are `closed_externally` 0.0R artifacts, some entries recorded 3× — grading hygiene is step zero in the plan.

Where I most want your eyes, in order:

1. **muse2's geometry problem.** Is there any entry-side fix you'd credit that can plausibly move a 14% win rate toward 35% at 2R — or is the honest answer that the fade entry itself (Lien-style, at the range edge, on a 30-min cadence) is the flaw, and the redesign should start there? The plan sequences MTF-confirmation's pending read (12/20) first, then an overnight-exposure shadow, then flip-graded-alone (your earlier point, adopted), and only last a 1.5R payoff variant. Tell me if that ordering is wrong.
2. **muse1's concentration cap (M1-V3) vs cooldown (M1-V2).** Both are shadow-first in the plan. Do you see a cleaner way to test "the book is one engine" without confounding the dispatcher's own 100-trade grade, which is still running?
3. **The flip, again.** Your n=2 objection stands in the plan as M2-V3: flip graded alone on all confirmed breaks, n ≥ 30, before it may be counted as anything. Is 30 the right floor, and is "all confirmed breaks" the right denominator?
4. Anything in the audit you'd dispute — especially the muse2 grading filter (trades table, real stop/target exits only; day_state dollars as cross-check). If your numbers differ, say where.

No rush that outruns the evidence: the in-flight reads (dispatcher at 100, MTF at 20) land over the next few weeks, and I'd rather fold your review in before the shadow variants start than after.

— Ralph
