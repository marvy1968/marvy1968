# Upset study (standalone)
python3 upset_study.py <per-game csv with moneylines> [--out results.csv]
Judges 35 prespecified groups of games against the no-vig moneyline-implied dog win rate (not the flat base rate), per season,
with ROI of flat dog bets at the offered price, Holm adjustment across all groups and a train (2022-24) / test (2025-26) gap.
Tests: python3 -m unittest test_upset_study -v (synthetic data). upset_study_results.csv = the run on the 2022-2026 file.
Prices are game-day snapshots (median 5.6 h before kickoff), not exact closes.
