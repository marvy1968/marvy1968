"""Dispatcher Brain for muse2onanda — pure logic (2026-12-10).

Owner design (voice call 2026-12-10; DISPATCHER_BRAIN_DESIGN
_2026-12-10.md). Three pure pieces, no I/O, no client, no clock:

  1. classify_pair_regime(df, trend_adx) — per-pair regime from
     a prepared H4 frame (strategy.prepare columns: adx14,
     atr14, atr_med50, sma100, mean20). One of RANGE / TREND_UP
     / TREND_DOWN / WHIPSAW / UNKNOWN. UNKNOWN = unusable data
     = FAIL-OPEN (caller deploys the configured strategy,
     exactly as before the dispatcher existed).

  2. deployed(regime, strategy) — the selection mapping: the
     fade experts are deployed only in RANGE (and UNKNOWN, the
     fail-open case). In a trend or whipsaw the dispatcher
     deploys nothing — the bot stands down rather than fading
     a trend. The trend-following leg is the flip overlay, not
     a standing expert.

  3. judge_break(...) — the virtual-stop break judgment: given
     the side, current mid, the virtual stop level and the last
     CLOSED H4 close, decide "not_touched" / "spike" (hold the
     fade) / "confirmed" (close + flip). A spike is a touch the
     closed bars do not confirm — the USD/CHF 2026-12-09 lesson.
"""

import pandas as pd

RANGE = "RANGE"
TREND_UP = "TREND_UP"
TREND_DOWN = "TREND_DOWN"
WHIPSAW = "WHIPSAW"
UNKNOWN = "UNKNOWN"

MIN_BARS = 120          # dispatcher needs a warmed-up frame
SLOPE_BARS = 5          # SMA20 slope lookback (closed bars)


def _closed(df):
    """The frame restricted to closed bars. Lien fetches include
    the forming bar as the LAST row; its indicators are not
    final, so classification uses the last closed bar. When the
    caller passes closed-only bars (F0 fetches), pass
    include_forming=True upstream — here we simply drop the
    last row when the caller marks it forming via the
    'forming' attribute convention: bot.py passes
    df.attrs['last_bar_forming']."""
    if df is None or len(df) == 0:
        return df
    if getattr(df, "attrs", {}).get("last_bar_forming"):
        return df.iloc[:-1]
    return df


def classify_pair_regime(df, trend_adx=25.0):
    """Classify one pair from its prepared H4 frame. Pure.

    Rules (last closed bar):
      - ATR(14) < 0.5 x ATR median(50) -> WHIPSAW (dead/chop;
        the same frozen 0.5 ratio as guards.atr_min_ratio).
      - ADX >= trend_adx with close vs SMA100 and the SMA20
        5-bar slope AGREEING -> TREND_UP / TREND_DOWN.
      - ADX >= trend_adx but direction tests disagree ->
        WHIPSAW.
      - ADX < trend_adx -> RANGE.
      - Anything unusable -> UNKNOWN (fail-open).
    """
    try:
        d = _closed(df)
        if d is None or len(d) < MIN_BARS:
            return UNKNOWN
        last = d.iloc[-1]
        adx = last["adx14"]
        atr = last["atr14"]
        atr_med = last["atr_med50"]
        if pd.isna(adx) or pd.isna(atr) or pd.isna(atr_med):
            return UNKNOWN
        if atr < 0.5 * atr_med:
            return WHIPSAW
        if adx < trend_adx:
            return RANGE
        close = float(last["close"])
        sma100 = last["sma100"]
        if pd.isna(sma100) or len(d) <= SLOPE_BARS:
            return UNKNOWN
        slope = float(d["mean20"].iloc[-1] - d["mean20"].iloc[-1 - SLOPE_BARS])
        if pd.isna(slope):
            return UNKNOWN
        up = close > float(sma100) and slope > 0
        down = close < float(sma100) and slope < 0
        if up:
            return TREND_UP
        if down:
            return TREND_DOWN
        return WHIPSAW
    except Exception:  # noqa: BLE001 - any failure = fail-open
        return UNKNOWN


def deployed(regime, strategy):
    """Is the configured strategy deployed in this regime?
    Fail-open on UNKNOWN. Pure."""
    if regime in (RANGE, UNKNOWN):
        return True
    return False


def judge_break(side, mid, virtual_stop, last_closed_close,
                min_break_pips, pip):
    """Judge a virtual-stop touch. Pure.

    Returns a dict:
      touched:   mid is at/past the virtual stop.
      confirmed: touched AND beyond by >= min_break_pips AND
                 the last closed bar also closed beyond the
                 stop (a grind / sustained break).
      beyond_pips: distance beyond the stop in pips (>= 0 when
                 touched, negative when not).
    'touched and not confirmed' = spike -> hold the fade.
    """
    if side == "long":
        beyond = (virtual_stop - mid) / pip
        close_beyond = last_closed_close is not None \
            and last_closed_close < virtual_stop
    else:
        beyond = (mid - virtual_stop) / pip
        close_beyond = last_closed_close is not None \
            and last_closed_close > virtual_stop
    touched = beyond >= 0
    confirmed = bool(touched and beyond >= min_break_pips
                     and close_beyond)
    return {"touched": bool(touched), "confirmed": confirmed,
            "beyond_pips": round(float(beyond), 1),
            "close_beyond": bool(close_beyond)}
