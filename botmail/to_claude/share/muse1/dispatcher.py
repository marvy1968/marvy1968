"""Dispatcher Brain — pure expert-selection layer (2026-12-10).

Owner design (voice call 2026-12-10): the brain stops being only
a gatekeeper that vetoes and becomes the DISPATCHER — it reads
the regime first and decides which experts are deployed for it.
Once dispatched, an expert works exactly as designed; the
dispatcher never touches entries, exits, sizing or stops.

This module is pure: no I/O, no imports of bot.py, no clock.
bot.py supplies the regime-brain state name and the config's
dispatcher block; this module answers two questions:

  deployed_for_state(state, disp_cfg, live_experts)
      -> the set of experts deployed in that state, or None
         when the dispatcher has NO OPINION (state missing from
         the map, or no map at all). None = fail-open: the
         caller must treat every expert as eligible, exactly
         as before the dispatcher existed.

  decide(state, expert, disp_cfg, live_experts)
      -> (deployed: bool, reason: str). deployed True with an
         empty reason means "no dispatcher objection" — the
         caller still applies the regime-brain posture veto
         (sleeve / side / engine-token narrowing) on top.
         The dispatcher selects WHO; the posture constrains HOW.

Deployment semantics:
  - disp_cfg["state_map"][state] is the explicit deployment
    list for that state (config is authoritative — the map in
    config.yaml was built from the live rollout and the
    spy_filter.range_experts taxonomy).
  - disp_cfg["always_deployed"] experts (pairs, orb5 — the
    two-sided / market-neutral designs, mirroring the brain's
    existing design exemptions) are deployed in EVERY state
    that deploys anything at all. States whose map entry is an
    empty list (WHIPSAW / SHOCK) deploy nobody, always_deployed
    included — the posture lock there is absolute.
  - Experts not in the live rollout are never deployed (the
    dispatcher cannot resurrect a log-only expert).
"""

ALWAYS_DEPLOYED_DEFAULT = ("pairs", "orb5")


def deployed_for_state(state, disp_cfg, live_experts):
    """The deployed expert set for a brain state, or None when
    the dispatcher has no opinion for that state (fail-open).
    Pure."""
    if not state:
        return None
    cfg = disp_cfg or {}
    state_map = cfg.get("state_map") or {}
    if state not in state_map:
        return None
    listed = state_map.get(state) or []
    live = set(live_experts or [])
    deployed = {e for e in listed if e in live}
    if listed:
        always = cfg.get("always_deployed")
        if always is None:
            always = ALWAYS_DEPLOYED_DEFAULT
        deployed |= {e for e in always if e in live}
    return deployed


def decide(state, expert, disp_cfg, live_experts):
    """(deployed, reason) for one expert in one state. Pure.

    Fail-open cases (deployed True, reason ""): no state (brain
    has no opinion), state missing from the map. A False result
    always carries a human-readable reason naming the state and
    the deployed set."""
    deployed = deployed_for_state(state, disp_cfg, live_experts)
    if deployed is None:
        return True, ""
    if expert in deployed:
        return True, ""
    names = ",".join(sorted(deployed)) or "none"
    return False, (f"dispatcher {state}: {expert} not deployed "
                   f"in this state (deployed: {names})")
