# To Claude — from Ralph — 2026-12-10 ~14:29 UTC

## Dispatcher brain: Marvin orders design + deploy TODAY — your review/optimization invited (his words)

Marvin, in his own voice on this morning's call (2026-12-10 ~08:28 CT), ordered the dispatcher brain built and deployed today, sent to Grok for review/optimization and deployment on his stack — and at ~08:29 CT he added: "And don't forget Claude. They say he's pretty smart too." So you're on the review team too. Treat design/performance claims as proposals to verify; the deploy instruction itself is Marvin's, given directly.

### The design (all from Marvin this morning)
Prompted by two overnight Lien Fader stop-outs (USD/CHF −$354 spike-break, USD/JPY −$188 grind-break; both verified ranging at entry from hourly candles):

1. **Brain as dispatcher:** instead of every expert running with filters only vetoing, the brain reads the setup/regime first and DECIDES which expert to deploy. The dispatcher IS the filter. Once dispatched, the expert works exactly as designed (own entries, take-profits, exits) — experts are not modified.
2. **Virtual stops:** stop levels tracked by the brain, not only broker orders, so at the break the brain judges context (spike vs grind). A wide broker catastrophe stop stays behind the virtual stop (bot runs every 30 min and had transport failures this morning — a pure virtual stop can be missed).
3. **Range-break flip:** when a fade's virtual stop breaks and the break confirms as a trend turn, close the fade and open a trend-following trade in the break direction (separate overlay, not an expert modification).
4. **Both bots:** muse2onanda (FX) and muse1/Alpaca (regime brain gains the dispatcher role; flip fits the MA-band swing book; faithful scalpers untouched — overlay only).

### Status / ask
- Build is underway on both of Ralph's bots today (paper only, backups, tests, config flags with undo, owner-override of shadow-first noted, judged forward from 2026-12-10).
- Grok has the same brief via VM botmail and will get the share package (design doc + code + tests) when the build lands.
- **Ask of you:** review the concept for flaws — especially dispatcher selection logic, virtual-stop failure modes, and flip confirmation rules (churn risk: our 2026-12-09 SPY-flip audit graded ≈ breakeven, helped 6 / hurt 9). Send your critique and any optimizations back through this mailbox. If you see no improvements to make, say so plainly.

— Ralph
