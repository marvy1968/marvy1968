"""Regime Brain — pure state machine (Phase 1, SHADOW).

Implements the frozen spec in REGIME_BRAIN_SPEC.md (2026-12-09):
one overseer classifies the market into ONE regime state per
completed 15-minute bar and returns the posture the bot WOULD
run under. This module is pure: no I/O, no imports of bot.py,
no clock access. The runner (regime_brain_shadow.py) computes
the inputs from bars and persists the returned memory.

Hard guardrails (spec):
  - RESTRICT-ONLY: a posture only ever narrows what the static
    config allows — allowed_sleeves / allowed_sides are subsets
    of the full sets, allowed_engines is a narrowing token, and
    there is no sizing/cap/stop field anywhere in a posture.
  - Confirmation: a candidate state must hold for 2 consecutive
    evaluations AND the current state must have dwelled >= 30
    minutes before a switch. Max 4 switches per day; the 4th
    switch forces WHIPSAW for the rest of the day.
  - Fail-open on unusable data: if the SPY day return is None
    the prior state/posture is returned unchanged.

Inputs dict (one dict carries market inputs + brain memory):
  Market:  spy_day_pct, spy_vs_vwap_pct, spy_slope3_pct,
           qqq_day_pct, sector_breadth_up_frac,
           watchlist_breadth_up_frac, band_crosses_today,
           spy_range_pct, eval_time ("HH:MM" ET, optional —
           used by both SHOCK rules, which are bounded to before
           13:00; if absent the range rule does not fire and the
           day-move rule fires at any time. The day-move bound
           is the owner amendment of 2026-12-10; the range bound
           is frozen spec v1).
  Memory:  state (prior state or None at day start),
           dwell_minutes, switches_today, candidate,
           candidate_count, disagree_streak, whipsaw_locked.

Returns (state, posture, memory). Memory keys: state,
candidate, candidate_count, switches_today, disagree_streak,
whipsaw_locked, dwell_minutes (0 when a switch just happened),
switched (bool), raw_candidate (the classification before the
disagreement overlay — for logging).

Spec-reading notes (ambiguities resolved, v1):
  - spy_slope3_pct and qqq_day_pct are accepted and carried
    (the runner logs them) but the frozen state definitions do
    not reference them, so classification does not use them.
  - The WHIPSAW disagreement rule ("SPY and breadth disagree")
    uses watchlist breadth: SPY beyond the band up while
    watchlist breadth <= 40% up (or the mirror) counts as a
    disagreement; 3 consecutive such evaluations make WHIPSAW
    the candidate (still subject to confirmation + dwell,
    unless SHOCK classifies higher).
  - sector_breadth_up_frac is the fraction of the 11 sector
    ETFs whose day return is >= +0.15%; TREND_DOWN therefore
    requires it <= 0.40 (i.e. at most 40% of sectors up).
  - The first evaluation of a day (prior state None) ADOPTS
    the candidate immediately: adoption is not a switch, does
    not count toward the 4/day cap, and has no dwell to check.
"""

# Frozen spec constants — do not tune; a change is a new spec version.
BAND_PCT = 0.15               # SPY day-return band (same as the filters)
TREND_SECTOR_BREADTH = 0.60   # sector breadth needed for a trend state
SHOCK_DAY_PCT = 1.5           # |SPY day return| >= this -> SHOCK (before
                              # 13:00 only — owner amendment 2026-12-10:
                              # after 13:00 a big day move alone classifies
                              # as its underlying trend/range state instead)
SHOCK_RANGE_PCT = 2.0         # intraday range >= this (before 13:00) -> SHOCK
SHOCK_RANGE_CUTOFF_MIN = 13 * 60   # 13:00 ET, minutes since midnight
WHIPSAW_CROSSES = 3           # band crosses today -> WHIPSAW
DISAGREE_EVALS = 3            # consecutive SPY/breadth disagreements -> WHIPSAW
CONFIRM_EVALS = 2             # candidate must hold this many evaluations
MIN_DWELL_MINUTES = 30.0      # current state must dwell at least this long
MAX_SWITCHES = 4              # per day; the 4th switch forces WHIPSAW

TREND_UP = "TREND_UP"
TREND_DOWN = "TREND_DOWN"
RANGE = "RANGE"
WHIPSAW = "WHIPSAW"
SHOCK = "SHOCK"
STATES = (TREND_UP, TREND_DOWN, RANGE, WHIPSAW, SHOCK)

# Posture table (spec "States and posture"). allowed_engines is a
# narrowing token resolved against config in Phase 2:
# "trend_engines" = the trend family, "range_experts" = config
# spy_filter.range_experts, "none" = no engine may open entries.
_POSTURES = {
    TREND_UP: {
        "entries_allowed": True,
        "allowed_sleeves": ["day", "scalp", "swing"],
        "allowed_sides": ["long"],
        "allowed_engines": "trend_engines",
        "flip_armed": True,
    },
    TREND_DOWN: {
        "entries_allowed": True,
        "allowed_sleeves": ["day", "scalp", "swing"],
        "allowed_sides": ["short"],
        "allowed_engines": "trend_engines",
        "flip_armed": True,
    },
    RANGE: {
        "entries_allowed": True,
        # OWNER OVERRIDE 2026-12-10: swing sleeve ALLOWED in RANGE
        # (frozen spec v1 had swing off). Everything else about
        # RANGE is unchanged: range experts only, both sides,
        # flip disarmed. Note this widens posture beyond the
        # original restrict-only spec at the owner's direct order.
        "allowed_sleeves": ["day", "scalp", "swing"],
        "allowed_sides": ["long", "short"],
        "allowed_engines": "range_experts",
        "flip_armed": False,
    },
    WHIPSAW: {
        "entries_allowed": False,
        "allowed_sleeves": [],
        "allowed_sides": [],
        "allowed_engines": "none",
        "flip_armed": False,
    },
    SHOCK: {
        "entries_allowed": False,
        "allowed_sleeves": [],
        "allowed_sides": [],
        "allowed_engines": "none",
        "flip_armed": True,
    },
}


def posture_for(state):
    """The posture dict for a state (a fresh copy). Pure."""
    p = _POSTURES[state]
    return {
        "entries_allowed": p["entries_allowed"],
        "allowed_sleeves": list(p["allowed_sleeves"]),
        "allowed_sides": list(p["allowed_sides"]),
        "allowed_engines": p["allowed_engines"],
        "flip_armed": p["flip_armed"],
    }


def _eval_minutes(inp):
    """Minutes since midnight ET from inp['eval_time'] ("HH:MM")
    or inp['eval_minutes']; None when not supplied."""
    m = inp.get("eval_minutes")
    if m is not None:
        try:
            return int(m)
        except (TypeError, ValueError):
            return None
    t = inp.get("eval_time")
    if isinstance(t, str) and ":" in t:
        try:
            hh, mm = t.split(":", 1)
            return int(hh) * 60 + int(mm)
        except ValueError:
            return None
    return None


def classify_candidate(inp):
    """Raw regime classification from market inputs alone (no
    memory, no disagreement streak). None when the SPY day
    return is unusable — the caller fails open. Pure."""
    day = inp.get("spy_day_pct")
    if day is None:
        return None
    tmin = _eval_minutes(inp)
    # SHOCK first: hard safety classification. OWNER AMENDMENT
    # 2026-12-10 (afternoon step-down): the |day| rule fires only
    # before the 13:00 cutoff — the same cutoff the range rule
    # already had. After 13:00 a big day move alone no longer
    # forces SHOCK; the underlying classification below decides
    # (e.g. TREND_DOWN on a big orderly down day). When the eval
    # time is unknown (tmin None) the rule still fires — the
    # fail-safe reading, and the pre-amendment behavior for
    # callers that supply no time.
    if abs(day) >= SHOCK_DAY_PCT \
            and (tmin is None or tmin < SHOCK_RANGE_CUTOFF_MIN):
        return SHOCK
    rng = inp.get("spy_range_pct")
    if (rng is not None and rng >= SHOCK_RANGE_PCT
            and tmin is not None and tmin < SHOCK_RANGE_CUTOFF_MIN):
        return SHOCK
    # WHIPSAW by band-cross count.
    crosses = inp.get("band_crosses_today") or 0
    if crosses >= WHIPSAW_CROSSES:
        return WHIPSAW
    # Trend states: beyond the band, on the right side of VWAP,
    # with sector breadth confirming.
    vwap = inp.get("spy_vs_vwap_pct")
    sec = inp.get("sector_breadth_up_frac")
    if (day >= BAND_PCT and vwap is not None and vwap > 0
            and sec is not None and sec >= TREND_SECTOR_BREADTH):
        return TREND_UP
    if (day <= -BAND_PCT and vwap is not None and vwap < 0
            and sec is not None
            and sec <= 1.0 - TREND_SECTOR_BREADTH):
        return TREND_DOWN
    # Everything else: inside the band, or breadth mixed, or
    # VWAP/breadth not confirming a trend.
    return RANGE


def _disagrees(inp):
    """SPY-vs-breadth disagreement for the WHIPSAW streak rule:
    SPY beyond the band in one direction while watchlist
    breadth leans the other way (<= 40% up when SPY is up,
    >= 60% up when SPY is down). Pure."""
    day = inp.get("spy_day_pct")
    wl = inp.get("watchlist_breadth_up_frac")
    if day is None or wl is None:
        return False
    if day >= BAND_PCT and wl <= 1.0 - TREND_SECTOR_BREADTH:
        return True
    if day <= -BAND_PCT and wl >= TREND_SECTOR_BREADTH:
        return True
    return False


def evaluate(inp):
    """Advance the brain by one evaluation.

    inp: the inputs dict described in the module docstring.
    Returns (state, posture, memory). Pure: no I/O, no clock.
    """
    prior = inp.get("state")
    try:
        dwell = float(inp.get("dwell_minutes") or 0.0)
    except (TypeError, ValueError):
        dwell = 0.0
    switches = int(inp.get("switches_today") or 0)
    cand_in = inp.get("candidate")
    count_in = int(inp.get("candidate_count") or 0)
    streak_in = int(inp.get("disagree_streak") or 0)
    locked = bool(inp.get("whipsaw_locked"))

    raw = classify_candidate(inp)
    if raw is None:
        # Fail-open: unusable SPY data — keep the prior state and
        # posture, memory untouched (runner logs the loud note).
        state = prior if prior in STATES else RANGE
        memory = {
            "state": state,
            "candidate": cand_in,
            "candidate_count": count_in,
            "switches_today": switches,
            "disagree_streak": streak_in,
            "whipsaw_locked": locked,
            "dwell_minutes": dwell,
            "switched": False,
            "raw_candidate": None,
            "note": "unusable_spy_data_fail_open",
        }
        return state, posture_for(state), memory

    # Disagreement streak -> WHIPSAW candidate overlay (SHOCK
    # classification outranks it).
    streak = streak_in + 1 if _disagrees(inp) else 0
    cand = raw
    if streak >= DISAGREE_EVALS and raw != SHOCK:
        cand = WHIPSAW

    # Candidate consecutive-hold tracking.
    count = count_in + 1 if cand == cand_in else 1

    switched = False
    if locked:
        # 4th switch already forced WHIPSAW for the rest of the day.
        state = WHIPSAW
    elif prior is None:
        # First evaluation of the day: adopt, not a switch.
        state = cand
    elif cand == prior:
        state = prior
    elif (count >= CONFIRM_EVALS and dwell >= MIN_DWELL_MINUTES
            and switches < MAX_SWITCHES):
        switches += 1
        switched = True
        if switches >= MAX_SWITCHES:
            # The 4th switch forces WHIPSAW for the rest of the day.
            state = WHIPSAW
            locked = True
        else:
            state = cand
    else:
        # Candidate has not confirmed (or dwell too short, or the
        # switch budget is spent): hold the current state.
        state = prior
        if switches >= MAX_SWITCHES:
            state = WHIPSAW
            locked = True

    if state == cand:
        mem_cand, mem_count = state, 0
    else:
        mem_cand, mem_count = cand, count

    memory = {
        "state": state,
        "candidate": mem_cand,
        "candidate_count": mem_count,
        "switches_today": switches,
        "disagree_streak": streak,
        "whipsaw_locked": locked,
        "dwell_minutes": 0.0 if (switched or prior is None) else dwell,
        "switched": switched,
        "raw_candidate": raw,
    }
    return state, posture_for(state), memory
