"""v3 + the in-game edge gate (marv.edge.ingame). A SEPARATE file so v3_live.py stays byte-identical to the frozen
shadow-arm handoff (fingerprint 54e6ea1c62e780c4).

decide_gated(): v3's probability -> market blend (w = 0.474, fit_weight of p_v3 vs Kalshi mid on 2025-26 tradeable
fresh quotes only, 3,146 contracts), longshot guard 15c-90c, gap <= 6c, quote newer than the period end, taker edge
>= 8c after fee, maker post option, placebo twin. Paper / shadow only.
"""

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[1]))
import v3_live as V  # noqa: E402
from marv.edge.ingame import EdgeGate, GateConfig  # noqa: E402

GATE_WEIGHT = 0.474
GATE = GateConfig(weight=GATE_WEIGHT, min_edge=0.08)


def decide_gated(summary, priors, pregame_quotes, quotes_now, period, period_end_ts=None, now_ts=None):
    gate = EdgeGate(GATE)
    out = []
    for rec in V.decide(summary, priors, pregame_quotes, quotes_now, period, period_end_ts):
        if "p" in rec:
            g = gate.decide(rec["p"], rec.get("bid"), rec.get("ask"), quote_ts=rec.get("quote_ts"),
                            state_ts=period_end_ts, now_ts=now_ts, ticker=rec.get("ticker"))
            rec = {**rec, "decision": g["decision"], "gate": g}
        out.append(rec)
    return out
