"""muse2onanda — OANDA FX bot (discrete run_once entry point).

Designed for a systemd timer (or cron) that invokes it every 15 minutes,
aligned to H4 closes. It is NOT a perpetual loop: one cycle, then exit.

One cycle:
1. Load config + state. Check the triple live gate.
2. Connect to OANDA (practice by default). Fetch account NAV.
3. Reconcile the SQLite state against the broker's open positions.
4. Manage open positions (scale-out, virtual staircase trail, target/stop checks).
5. Check the session / news / spread gates.
6. For each pair: fetch H4 candles, compute the F0 signal, apply the correlated
   filter, size the position, place the order (with scale-out + trailing stop).
7. Persist state, log, exit cleanly.

Safety: a rejected order never kills the run (it is caught, logged, and the
cycle continues). A 401 exits with a clear message and a non-zero status.
Live trading is refused unless OANDA_ENVIRONMENT=live AND ALLOW_LIVE=true
AND allow_live in config (the triple gate).

Usage:
    python bot.py [--dry-run] [--config config.yaml] [--state state.db]
    --dry-run: do everything except place orders (log what would be done).
"""
import argparse
import fcntl
import logging
import os
import sys
from contextlib import contextmanager
from datetime import datetime, time, timezone
from zoneinfo import ZoneInfo

import pandas as pd
import yaml

import alerts
import strategy
try:
    import dispatcher as _dispatcher  # noqa: E402
    DISPATCHER_AVAILABLE = True
except Exception:  # noqa: BLE001 - dispatcher unavailable = fail open
    DISPATCHER_AVAILABLE = False
    _dispatcher = None
from oanda_client import OandaClient, OandaError, OrderRejected
from risk import (BASE_RISK_PCT, MAX_OPEN_POSITIONS, OpenPosition, ScaleOutState,
                  can_trade, currency_direction, exposure_adjusted_risk,
                  notional_per_unit_usd, position_size, scale_out_trigger)
from state import State

log = logging.getLogger("muse2onanda.bot")
ET = ZoneInfo("America/New_York")


@contextmanager
def run_lock(lock_path):
    """Non-blocking exclusive file lock (DESIGN.md §15.2, v1.1).

    One run at a time: a second invocation while the lock is held yields None
    (the caller exits without trading). Modelled on muse1's run_lock().
    The lock file is never deleted — it is just a lock target.
    """
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        yield None
        return
    try:
        yield fd
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def load_config(path):
    with open(path) as f:
        return yaml.safe_load(f)


def _parse_hhmm(s):
    h, m = s.split(":")
    return time(int(h), int(m))


def flatten_close_allowed(cfg, instrument, spread_pips, now_et):
    """v1.1 (DESIGN.md §15.3): hold a flatten close until the spread settles.
    Returns True if the close may proceed now, False if it should be deferred
    to the next cycle. Past the Friday 22:00 ET hard deadline, always True
    (weekend risk outweighs the spread cost). With no spread data, fail open
    (close now) — the spread gate cannot judge without a spread."""
    if now_et.weekday() == 4 and now_et.time() >= _parse_hhmm(
            cfg["sessions"].get("weekly_flatten_hard_deadline_et", "22:00")):
        return True
    baseline = cfg["spread"]["baseline_pips"].get(instrument)
    if baseline is None or spread_pips is None:
        return True
    return spread_pips <= cfg["spread"]["multiplier"] * baseline


def in_rollover(cfg, now_et):
    start = _parse_hhmm(cfg["sessions"]["rollover_start_et"])
    end = _parse_hhmm(cfg["sessions"]["rollover_end_et"])
    return start <= now_et.time() < end


def in_no_entry_hours(cfg, now_et):
    # 2026-12-02: owner override removed the overnight no-entry block
    # (sessions.no_entry_enabled: false). Absent key = block enabled,
    # preserving the pre-2026-12-02 behavior for any other config.
    if not cfg["sessions"].get("no_entry_enabled", True):
        return False
    start = _parse_hhmm(cfg["sessions"]["no_entry_start_et"])
    end = _parse_hhmm(cfg["sessions"]["no_entry_end_et"])
    t = now_et.time()
    if start > end:  # overnight window wraps midnight
        return t >= start or t < end
    return start <= t < end


def is_weekend(now_et):
    return now_et.weekday() >= 5


def in_news_blackout(cfg, now_et):
    """Time-based news blackout (DESIGN.md §4.7). Returns the event name or None.

    The dated events (CPI/FOMC/ECB/BoE) read the CURRENT year's list
    (dates_<year>) from config — the config comment says to update the
    dates each year. Until the 2026-11-29 design repair this read the
    hard-coded dates_2026 key, so every dated blackout would have
    silently stopped working on 2027-01-01. §4.7's fail-open rule also
    requires a warning when a blackout date is not in the config: if no
    dated event has a list for the current year, log one."""
    nb = cfg.get("news_blackout", {})
    today = now_et.date().isoformat()
    t = now_et.time()
    # NFP: first Friday of the month, 08:00-10:00 ET.
    if now_et.weekday() == 4 and 1 <= now_et.day <= 7:
        lo, hi = nb.get("nfp", {}).get("window_et", ["08:00", "10:00"])
        if _parse_hhmm(lo) <= t < _parse_hhmm(hi):
            return "NFP"
    year_key = f"dates_{now_et.year}"
    if not any((nb.get(e, {}) or {}).get(year_key)
               for e in ("cpi", "fomc", "ecb", "boe")):
        log.warning("news blackout: no event dates configured for %d — "
                    "dated blackouts (CPI/FOMC/ECB/BoE) inactive "
                    "(fail-open per DESIGN.md §4.7)", now_et.year)
    for event in ("cpi", "fomc", "ecb", "boe"):
        spec = nb.get(event, {})
        dates = spec.get(year_key, [])
        if today in dates:
            lo, hi = spec.get("window_et", ["08:00", "10:00"])
            if _parse_hhmm(lo) <= t < _parse_hhmm(hi):
                return event.upper()
    return None


def triple_live_gate(cfg):
    """Live trading requires ALL THREE: OANDA_ENVIRONMENT=live AND
    ALLOW_LIVE=true AND allow_live in config. Returns True only if live."""
    return (os.environ.get("OANDA_ENVIRONMENT", "practice").lower() == "live"
            and os.environ.get("ALLOW_LIVE", "false").lower() == "true"
            and bool(cfg.get("allow_live", False)))


def pip_value_per_unit(client, instrument, usd_jpy_price=None, own_price=None):
    """USD value of a 1.0 price move in one unit of the instrument.
    For USD-quote pairs it is 1.0. For JPY pairs / crosses, the quote is JPY:
    1 pip = 10^pipLocation JPY per unit; convert JPY -> USD at the USD/JPY rate.
    For USD-base pairs (USD/CAD, USD/CHF), a 1.0 move is 1.0 unit of the quote
    currency per unit; convert quote -> USD at the pair's own price (the same
    divide-by-price math as the JPY branch).
    Returns the value per 1.0 price move (so risk_per_unit = |entry-stop| * this)."""
    pip, details = client.pip_value_per_unit(instrument)
    base, quote = instrument.split("/")
    if quote == "USD":
        return 1.0
    if quote == "JPY":
        if usd_jpy_price is None or usd_jpy_price <= 0:
            raise ValueError(f"need USD/JPY price to convert {instrument}")
        # 1.0 price move = 1/pip pips; each pip is `pip` JPY; JPY -> USD = / usd_jpy.
        return (1.0 / pip) * pip / usd_jpy_price
    if base == "USD":
        if own_price is None or own_price <= 0:
            raise ValueError(f"need own price to convert {instrument}")
        # 1.0 price move = 1.0 unit of quote currency per unit; quote -> USD
        # = / own price (own price is quote-currency units per 1 USD).
        return 1.0 / own_price
    # Other crosses (none in the current 9 pairs) — fail closed.
    raise ValueError(f"no USD conversion defined for {instrument}")


# ---------------------------------------------------------------------------
# Doorman FX angle gate (2026-11-19, owner override — LIVE before the
# shadow verdict; see DOORMAN_FX_SHADOW_SPEC.md). Lien entries only.
# The angle math lives ONCE in doorman_fx_shadow.py and is imported here
# so the live gate and the shadow grader can never drift. The gate
# blocks a fade the H4 angle OPPOSES (long fade vs DOWN angle, short
# fade vs UP angle); FLAT or agreeing allows. It FAILS OPEN (allows the
# trade, loud log) whenever the angle cannot be computed. Undo:
# config doorman_fx_gate.enabled: false.
# ---------------------------------------------------------------------------

DOORMAN_GATE_BLOCKS_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "doorman_fx_gate_blocks.jsonl")


def doorman_fx_gate_check(cfg, df, side):
    """Evaluate the Doorman FX gate for one Lien signal.

    df is the prepared H4 DataFrame in scope in _scan_for_entries (last
    row = the forming bar; the reclaim bar is len(df) - 2, matching
    lien_analyse's fresh-signal index). Returns a dict:
      {enabled, blocked, angle_ratio, angle_state, classification}
    blocked is True ONLY when the angle is computable and opposes the
    fade. Any unusable angle yields blocked=False (fail open); the
    caller logs that case loudly."""
    gate_cfg = cfg.get("doorman_fx_gate", {}) or {}
    if not gate_cfg.get("enabled", False):
        return {"enabled": False, "blocked": False, "angle_ratio": None,
                "angle_state": None, "classification": None}
    import doorman_fx_shadow as dfs  # single source of angle math
    ratio = dfs.angle_ratio_at(df, len(df) - 2)
    if ratio is None:
        return {"enabled": True, "blocked": False, "angle_ratio": None,
                "angle_state": None, "classification": "unknown"}
    state = dfs.trend_state(ratio, threshold=float(gate_cfg.get("threshold", 0.5)))
    classification, _opposes = dfs.classify(side, state)
    return {"enabled": True, "blocked": classification == "opposed",
            "angle_ratio": ratio, "angle_state": state,
            "classification": classification}


def append_doorman_fx_block(record, path=None):
    """Append one gate-block record as a JSON line (never raises into
    the caller's trade path — a logging failure must not kill a run)."""
    import json as _json
    try:
        with open(path or DOORMAN_GATE_BLOCKS_PATH, "a") as f:
            f.write(_json.dumps(record) + "\n")
    except Exception as e:  # noqa: BLE001 — logging only
        log.error("could not append Doorman FX gate block record: %s", e)


# ---------------------------------------------------------------------------
# Decision log (2026-11-20 — observability only, owner-approved after two
# gate-allowed Lien signals passed with no recorded reason: USD/JPY short
# 2026-11-19 22:00 UTC and NZD/USD short 2026-11-20 02:00 UTC).
#
# Every run appends one record per pair evaluated plus one run-summary
# record to decisions.jsonl (bot folder). This code NEVER influences
# trading: it reads state, it does not feed it. Every write is fail-open —
# a logging failure logs loudly (log.error) and the cycle continues
# exactly as before. No signal, gate, sizing, cap, exit, or config
# behavior is changed by anything in this section or its call sites.
# ---------------------------------------------------------------------------

DECISIONS_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "decisions.jsonl")

# Fixed outcome vocabulary for pair_decision records.
DECISION_OUTCOMES = (
    "no_signal",                 # scan ran; the strategy produced no signal
    "signal_detected_entered",   # signal passed every gate; order placed
    "blocked_doorman_opposed",   # Doorman FX angle gate blocked the fade
    "blocked_news_blackout",     # news blackout window — no entries at all
    "blocked_spread",            # spread gate: spread > multiplier x baseline
    "blocked_caps_or_limits",    # hard guards / risk floor / zero size
    "signal_stale_or_price_moved",  # Lien signal exists but its entry bar passed
    "skipped_other",             # anything else (detail string says what)
    "position_managed",          # pair has an open position managed this run
)


def _append_jsonl(path, record):
    """Append one JSON line to path. Returns True on success; on failure
    logs loudly and returns False — it NEVER raises into the trade path."""
    import json as _json
    try:
        with open(path, "a") as f:
            f.write(_json.dumps(record, default=str) + "\n")
        return True
    except Exception as e:  # noqa: BLE001 — logging only, must not kill a run
        log.error("DECISION LOG WRITE FAILED (%s): %s — trading cycle "
                  "continues unaffected", path, e)
        return False


def _dispatcher_log(path, record):
    """Append one record to dispatcher_decisions.jsonl (via the
    never-raising _append_jsonl). No path = no log (unit tests)."""
    if path:
        _append_jsonl(path, {
            "ts": datetime.now(timezone.utc).isoformat(),
            "bot": "muse2onanda", **record})


def _counterfactual_log(dispatcher_log_path, record):
    """Append one record to dispatcher_counterfactual.jsonl —
    the counterfactual log for signals the dispatcher did NOT
    deploy (Claude review point 6, owner-approved 2026-12-10),
    written alongside the dispatcher decision log. Design: ONLY
    non-deployments are recorded here. No path = no log (unit
    tests). Never raises (via _append_jsonl)."""
    if dispatcher_log_path:
        path = os.path.join(
            os.path.dirname(os.path.abspath(dispatcher_log_path)),
            "dispatcher_counterfactual.jsonl")
        _append_jsonl(path, {
            "ts": datetime.now(timezone.utc).isoformat(),
            "bot": "muse2onanda", **record})


def _dispatcher_on(cfg):
    return bool(DISPATCHER_AVAILABLE
                and (cfg.get("dispatcher", {}) or {}).get("enabled", False))


def _virtual_stops_on(cfg):
    return bool(DISPATCHER_AVAILABLE
                and (cfg.get("virtual_stops", {}) or {}).get(
                    "enabled", False))


def _dispatcher_gate(cfg, df, inst, live_strategy, forming,
                     decisions, blackout, spread, baseline,
                     dispatcher_log_path):
    """Dispatcher deployment check for one pair. Returns True when
    the pair may proceed (deployed, dispatcher off, or FAIL-OPEN).
    When it returns False the caller skips the pair this cycle.
    Never raises."""
    if not _dispatcher_on(cfg):
        return True
    try:
        df.attrs["last_bar_forming"] = bool(forming)
        regime = _dispatcher.classify_pair_regime(
            df, float((cfg.get("dispatcher", {}) or {}).get(
                "trend_adx", 25.0)))
        ok = _dispatcher.deployed(regime, live_strategy)
        _dispatcher_log(dispatcher_log_path, {
            "event": "deployed" if ok else "not_deployed",
            "pair": inst, "regime": regime, "strategy": live_strategy})
        if not ok:
            log.info("dispatcher: %s regime %s — %s not deployed "
                     "this cycle", inst, regime, live_strategy)
            _counterfactual_log(dispatcher_log_path, {
                "event": "not_deployed", "pair": inst,
                "expert": live_strategy, "side": None,
                "reason": f"dispatcher regime {regime}: "
                          f"{live_strategy} not deployed",
                "regime": regime, "price": None})
            decisions.record(
                inst, "dispatcher_not_deployed",
                detail=f"dispatcher regime {regime}: {live_strategy} "
                       f"not deployed",
                strategy=live_strategy, news_blackout=blackout,
                spread_pips=spread, spread_baseline_pips=baseline)
        return ok
    except Exception as e:  # noqa: BLE001 - fail-open, never block
        log.warning("dispatcher gate failed open for %s: %s", inst, e)
        return True


class DecisionLog:
    """Per-run decision recorder (observability only).

    record() appends one pair_decision line per pair evaluated; summary()
    appends the run_summary line with counts by outcome. With path=None
    the log is in-memory only (counts kept, nothing written) — used by
    direct callers such as unit tests; run_once always passes a real
    file path next to the state DB (the bot folder in production)."""

    def __init__(self, path=None, run_id=None):
        self.path = path
        self.run_id = run_id or datetime.now(timezone.utc).isoformat()
        self.counts = {}
        self.pairs = []
        self.write_failures = 0

    def record(self, pair, outcome, detail="", **fields):
        rec = {"type": "pair_decision",
               "timestamp": datetime.now(timezone.utc).isoformat(),
               "run_id": self.run_id, "pair": pair,
               "outcome": outcome, "detail": detail}
        rec.update(fields)
        self.counts[outcome] = self.counts.get(outcome, 0) + 1
        if pair not in self.pairs:
            self.pairs.append(pair)
        if self.path is not None and not _append_jsonl(self.path, rec):
            self.write_failures += 1
        return rec

    def summary(self, detail="", **fields):
        rec = {"type": "run_summary",
               "timestamp": datetime.now(timezone.utc).isoformat(),
               "run_id": self.run_id, "detail": detail,
               "pairs_evaluated": len(self.pairs),
               "counts": dict(self.counts),
               "write_failures": self.write_failures}
        rec.update(fields)
        if self.path is not None and not _append_jsonl(self.path, rec):
            self.write_failures += 1
        return rec


def _caps_state(cfg, day_state, open_count):
    """Compact caps/limits snapshot for a decision record: enough to
    reconstruct whether a cap could have blocked an entry."""
    risk_cfg = cfg.get("risk", {})
    return {
        "open_positions": open_count,
        "max_open_positions": risk_cfg.get("max_open_positions"),
        "trades_today": day_state.get("trades_today"),
        "max_trades_per_day": risk_cfg.get("max_trades_per_day"),
        "day_pnl": day_state.get("day_pnl"),
        "daily_loss_cap_pct": risk_cfg.get("daily_loss_cap_pct"),
        "consec_losses_today": day_state.get("consec_losses_today"),
        "max_consec_losses_day": risk_cfg.get("max_consec_losses_day"),
    }


def _latest_lien_signal(df, cfg, inst):
    """Recompute the Lien signal list for the decision log (a pure
    function of df — the same computation lien_analyse runs) so a record
    can carry the break level and reclaim bar. Returns (latest, is_fresh)
    or (None, False) when there is no Lien signal at all. Never raises:
    it supports logging only."""
    lien_cfg = cfg["lien"]
    try:
        signals = strategy.lien_signals(
            df, pip=float(cfg["pip_size"][inst]),
            break_pips=lien_cfg["break_pips"],
            reclaim_window=lien_cfg["reclaim_window_bars"],
            adx_max=lien_cfg["adx_max"],
            stop_pips=lien_cfg["stop_pips"],
            target_pips=lien_cfg["target_pips"])
    except Exception as e:  # noqa: BLE001 — logging support only
        log.error("decision-log Lien recompute failed for %s: %s", inst, e)
        return None, False
    if not signals:
        return None, False
    latest = signals[-1]
    return latest, latest["idx"] == len(df) - 2


def _bar_time_iso(df, idx):
    """ISO timestamp of df's bar idx (decision-log field), or None."""
    try:
        ts = df.index[idx]
    except Exception:  # noqa: BLE001 — logging support only
        return None
    return ts.isoformat() if hasattr(ts, "isoformat") else str(ts)


# ---------------------------------------------------------------------------
# Bookkeeping repairs (2026-12-04, owner "Repair the losses" order).
#
# Defect 1 ($0 P&L): reconciliation marked every broker-closed DB trade
# closed with close_price = entry and outcome_r = 0.0, so realized losses
# were invisible to the day state and the 2% daily-loss cap could never
# trip on them. _record_external_close now looks the real closing fill
# up in the broker's transaction record; when it genuinely cannot be
# determined, the outcome is recorded as UNKNOWN (NULL) — never a
# fabricated 0.0.
#
# Defect 2 (netting re-entry): OANDA nets positions per instrument. A
# position can be live at the broker in netted form while the bot's
# trade-level view misses it, and the old reconciliation then marked
# the DB trade closed and the scan re-entered the same signal at the
# same price (GBP/JPY x3 on 2026-12-02; EUR/JPY x4 on 2026-12-03/04).
# Reconciliation now checks the netted positions before declaring a
# trade closed, and _scan_for_entries re-checks them fresh, fail-safe,
# immediately before placing any order.
#
# Fill-anchored exits (2026-12-04, owner decision — the root cause the
# repairs exposed): the Lien signal re-fires at a stale signal-bar price
# while fills land ~25-30 pips away, but the stop/target were anchored
# to the signal price, leaving stops ~2-5 pips from the fill. Lien
# orders now carry the stop/target as distances from the fill (OANDA
# anchors them server-side), and the DB records the actual fill price
# with the stop/target re-anchored to it. See _scan_for_entries.
# ---------------------------------------------------------------------------

def _netting_positions(client):
    """The broker's open positions, netted per instrument (OANDA's own
    position view), keyed by slash-form instrument:
    {inst: {side, units, average_price, trade_ids}}.

    Returns None when the broker cannot be queried — callers must treat
    None as UNKNOWN (fail safe), never as 'no position'."""
    try:
        raw = client.open_positions()
    except Exception as e:  # noqa: BLE001 — the caller decides fail-safe
        log.error("broker position check failed: %s", e)
        return None
    out = {}
    for p in raw or []:
        inst = str(p.get("instrument", "")).replace("_", "/")
        if not inst:
            continue
        long_leg = p.get("long") or {}
        short_leg = p.get("short") or {}
        try:
            net = float(long_leg.get("units") or 0) - float(short_leg.get("units") or 0)
        except (TypeError, ValueError):
            continue
        if net == 0:
            continue
        leg = long_leg if net > 0 else short_leg
        avg = leg.get("averagePrice")
        out[inst] = {
            "side": "long" if net > 0 else "short",
            "units": abs(net),
            "average_price": float(avg) if avg else None,
            "trade_ids": [str(t) for t in (leg.get("tradeIDs") or [])],
        }
    return out


def _record_external_close(client, state, dt):
    """Record a DB trade the broker no longer holds (bookkeeping repair
    2026-12-04, defect 1). The real closing fill is looked up in the
    broker's transaction record: the DB row gets the real close price,
    the exit reason derived from the fill (stop_loss / take_profit /
    market_close), the outcome in R under the bot's usual convention
    (price distance vs the DB stop, minus the 2-pip round-turn cost —
    the same math _close_position uses), and the broker's realized P&L
    (already in account currency) is fed to the day state so the
    daily-loss cap sees the real loss. When no closing fill can be
    found, the trade is closed with outcome UNKNOWN (NULL price/R, no
    day-P&L entry) — never a fabricated $0."""
    inst = dt["instrument"]
    outcome = None
    if dt.get("broker_trade_id"):
        try:
            outcome = client.closed_trade_outcome(dt["broker_trade_id"])
        except Exception as e:  # noqa: BLE001 — lookup must not kill the run
            log.error("close-outcome lookup failed for %s broker trade %s: %s",
                      inst, dt["broker_trade_id"], e)
    if outcome is None:
        log.warning("DB trade %s on %s has no broker position and no closing "
                    "transaction was found — marking closed, outcome UNKNOWN "
                    "(no fabricated $0 P&L)", dt["id"], inst)
        state.close_trade(dt["id"], close_price=None,
                          exit_reason="closed_externally_unknown", outcome_r=None)
        alerts.event("position_closed_unknown_outcome", instrument=inst,
                     trade_id=dt["id"], broker_trade_id=dt.get("broker_trade_id"))
        return
    entry, stop = float(dt["entry"]), float(dt["stop"])
    risk = abs(entry - stop)
    close_price = float(outcome["close_price"])
    if risk > 0:
        outcome_r = ((close_price - entry) / risk) if dt["side"] == "long" \
            else ((entry - close_price) / risk)
        pip = 0.0001 if inst.split("/")[1] != "JPY" else 0.01
        outcome_r -= (2.0 * pip) / risk
    else:
        outcome_r = 0.0
    exit_reason = {"STOP_LOSS_ORDER": "stop_loss",
                   "TAKE_PROFIT_ORDER": "take_profit",
                   "MARKET_ORDER": "market_close",
                   "MARKET_ORDER_TRADE_CLOSE": "market_close",
                   }.get(outcome.get("reason") or "", "closed_externally")
    state.close_trade(dt["id"], close_price=close_price,
                      exit_reason=exit_reason, outcome_r=outcome_r)
    realized = float(outcome["realized_pl"])
    state.record_day_pnl(realized, is_loss=(realized < 0))
    alerts.event("position_closed", instrument=inst, side=dt["side"],
                 price=close_price, reason=exit_reason,
                 outcome_r=round(outcome_r, 3), source="broker_reconciliation")
    log.info("reconciled close %s %s at %.5f (%s, %.2fR, realized %.2f USD)",
             inst, dt["side"], close_price, exit_reason, outcome_r, realized)


def run_once(cfg_path, state_path, dry_run=False):
    alerts.setup_logging()
    cfg = load_config(cfg_path)
    state = State(state_path)
    now_et = datetime.now(ET)
    log.info("cycle start (dry_run=%s, now ET %s)", dry_run, now_et.isoformat())

    # Decision log (observability only): decisions.jsonl lives next to
    # the state DB — the bot folder in production.
    decisions = DecisionLog(path=os.path.join(
        os.path.dirname(os.path.abspath(state_path)) or ".", "decisions.jsonl"))
    disp_log_path = os.path.join(
        os.path.dirname(os.path.abspath(state_path)) or ".",
        "dispatcher_decisions.jsonl")
    # Run-level entry-scan state, carried on the summary record: did the
    # entry scan run at all this run, and if not, which run-level gate
    # stopped it — so "scan never ran" is distinguishable from "scan
    # ran, no signal" in the log. (The 2026-11-19/20 missed Lien signals
    # sat in the overnight no-entry window: the scan never ran during
    # their fresh windows, and nothing recorded that.)
    scan_ran = False
    scan_blocked_by = None

    live = triple_live_gate(cfg)
    if cfg.get("environment", "practice") == "live" and not live:
        log.error("config says live but the triple gate is not satisfied — refusing")
        decisions.summary(detail="live_gate_refused", dry_run=dry_run,
                          scan_ran=False, scan_blocked_by="live_gate_refused")
        state.close()
        return 2

    # --- Connect and fetch NAV (fix #1: NAV, not balance). ---
    try:
        client = OandaClient()
    except OandaError as e:
        log.error("cannot create OANDA client: %s", e)
        decisions.summary(detail=f"client_create_failed: {e}", dry_run=dry_run,
                          scan_ran=False, scan_blocked_by="client_create_failed")
        state.close()
        return 2
    try:
        summary = client.account_summary()
    except OandaError as e:
        log.error("account summary failed: %s", e)
        decisions.summary(detail=f"account_summary_failed: {e}", dry_run=dry_run,
                          scan_ran=False,
                          scan_blocked_by="account_summary_failed")
        state.close()
        return 2
    nav = summary["nav"]
    log.info("account NAV %.2f %s (balance %.2f, unrealised %.2f)",
             nav, summary["currency"], summary["balance"], summary["unrealised_pl"])

    # Weekly memory-log adjustment (at most once per week, bounded — DESIGN.md §6).
    # Runs after NAV is known, because the 1% aggressive gate compares NAV to the
    # week-start NAV. It is idempotent within a week.
    try:
        adjustments = state.weekly_adjustment(cfg["pairs"], nav=nav)
    except Exception as e:
        log.warning("weekly adjustment skipped: %s", e)
        adjustments = {}
    if adjustments:
        alerts.event("memory_adjustment", adjustments=adjustments)

    # --- Reconcile state vs broker (fix #5). ---
    # OANDA returns instruments in underscore form (EUR_USD); the bot uses
    # slash form (EUR/USD) everywhere else, including the DB. Normalize here
    # or the reconciliation silently never matches: it would "adopt" trades
    # already in the DB and mark live DB trades as closed_externally, and
    # the broker-conflict check in _scan_for_entries would never fire.
    try:
        broker_trades = {t["instrument"].replace("_", "/"): t
                         for t in client.open_trades()}
    except OandaError as e:
        log.error("could not list open trades: %s", e)
        broker_trades = {}
    # Netted positions (bookkeeping repair 2026-12-04, defect 2): the
    # broker's per-instrument net view is the authority on whether a
    # position is live — a trade can be netted into a position and not
    # surface the way the DB expects. None = the check failed (unknown).
    net_positions = _netting_positions(client)
    # Instruments the broker holds in ANY form (open trade or netted
    # position): the entry scan must never open a second one.
    broker_instruments = set(broker_trades.keys())
    if net_positions:
        broker_instruments |= set(net_positions.keys())
    db_trades = state.get_open_trades()
    db_by_inst = {t["instrument"]: t for t in db_trades}
    for inst, bt in broker_trades.items():
        if inst not in db_by_inst:
            # A broker position with no DB row — adopt it, do not re-enter.
            log.warning("adopting broker trade %s on %s (no DB row)", bt.get("id"), inst)
            alerts.event("adopted_broker_trade", instrument=inst, broker_trade_id=bt.get("id"))
    for inst, dt in db_by_inst.items():
        if inst in broker_trades:
            continue
        # Defect 2: before declaring this trade closed, check the netted
        # position. A live netted position in the SAME direction that no
        # other DB row accounts for means the position is still ours —
        # rebind the DB row to it instead of marking it closed (which is
        # what used to free the scan to re-enter the same signal).
        pos = (net_positions or {}).get(inst)
        if pos and pos["side"] == dt["side"]:
            new_tid = pos["trade_ids"][0] if pos["trade_ids"] \
                else dt.get("broker_trade_id")
            log.warning("DB trade %s on %s is not in the open-trades list but a "
                        "netted %s position (%s units) is live — rebinding the "
                        "DB row to the broker position (trade %s), NOT marking "
                        "it closed", dt["id"], inst, pos["side"], pos["units"],
                        new_tid)
            alerts.event("trade_rebound_to_netted_position", instrument=inst,
                         trade_id=dt["id"], broker_trade_id=new_tid,
                         units=pos["units"])
            state.update_trade(dt["id"], broker_trade_id=new_tid,
                               units=pos["units"])
            continue
        # No broker trade and no live netted position in this direction —
        # the trade really closed at the broker. Record the REAL outcome
        # (defect 1), never close_price=entry / 0.0 R.
        _record_external_close(client, state, dt)

    open_positions = []
    for t in state.get_open_trades():
        open_positions.append(t)

    # --- Day state + hard guards. ---
    day = state.get_day_state(nav)
    week_start_nav = state.get_week_start_nav(nav)
    day_state = {
        "trades_today": day["trades_today"],
        "day_pnl": day["day_pnl"],
        "day_start_nav": day["day_start_nav"] or nav,
        "week_start_nav": week_start_nav,
        "current_nav": nav,
        "consec_losses_today": day["consec_losses"],
    }
    # The caps come from config.yaml (owner-set 2026-11-19: max 5 open,
    # daily trade-count cap removed) — not risk.py's frozen §4.3 defaults.
    ok, reason = can_trade(day_state, open_positions,
                           max_open_positions=cfg["risk"].get("max_open_positions"),
                           max_trades_per_day=cfg["risk"].get("max_trades_per_day"))
    gates_ok = ok
    if not ok:
        log.warning("hard guard blocks new entries: %s", reason)
        alerts.event("guard_block", reason=reason)

    # News blackout state for this run (a pure function of cfg + now_et,
    # previously computed inside the entries branch) — computed once here
    # so the decision log can carry it on every pair record.
    blackout = in_news_blackout(cfg, now_et)

    # --- Manage open positions (scale-out, virtual trail, target/stop). ---
    try:
        prices = client.prices(cfg["pairs"])
    except OandaError as e:
        log.error("price fetch failed: %s", e)
        prices = {}
    for t in list(open_positions):
        inst = t["instrument"]
        if inst not in prices:
            continue
        mid = prices[inst]["mid"]
        side = t["side"]
        entry, stop = float(t["entry"]), float(t["stop"])
        decisions.record(inst, "position_managed",
                         detail="open position managed this run",
                         side=side, trade_id=t["id"],
                         strategy=t.get("strategy", "f0"),
                         entry=entry, stop=stop, target=float(t["target"]),
                         price_at_check=mid, news_blackout=blackout)
        sos = ScaleOutState(scaled_out=bool(t["scaled_out"]),
                            virtual_stop=float(t["virtual_stop"] or stop),
                            best_price=float(t["best_price"] or entry))
        # Target reached?
        if (side == "long" and mid >= float(t["target"])) or \
           (side == "short" and mid <= float(t["target"])):
            _close_position(client, state, t, mid, "target", dry_run)
            continue
        # Virtual stop touched?
        vs = sos.virtual_stop
        if (side == "long" and mid <= vs) or (side == "short" and mid >= vs):
            # Dispatcher break judgment (OWNER ORDER 2026-12-10):
            # a Lien trade under virtual stops is JUDGED before it
            # closes — a spike holds the fade, a confirmed break
            # closes it and flips. Everything else, and any
            # judgment failure, closes exactly as before (fail-open).
            if _virtual_stops_on(cfg) \
                    and t.get("strategy", "f0") == "lien":
                _handle_virtual_stop_touch(
                    client, state, cfg, t, mid, nav, prices, dry_run,
                    decisions, disp_log_path)
                continue
            _close_position(client, state, t, mid, "virtual_stop", dry_run)
            continue
        # Lien trades (DESIGN.md §13) have FIXED exits only — no scale-out,
        # no breakeven, no trail. The virtual stop above is the fixed 30-pip
        # stop and never moves for them. Flip trades (dispatcher overlay,
        # 2026-12-10) get the same fixed-exit treatment. Only F0 trades
        # get the exit stack.
        if t.get("strategy", "f0") in ("lien", "flip"):
            continue
        # Scale-out at +1.5R?
        if not sos.scaled_out and scale_out_trigger(side, entry, stop, mid):
            _scale_out(client, state, t, mid, dry_run)
            continue
        # Advance the virtual trail (only after the scale-out).
        if sos.scaled_out:
            new_vs = sos.update(side, entry, stop, mid)
            if new_vs != vs:
                state.update_trade(t["id"], virtual_stop=new_vs, best_price=sos.best_price)
                alerts.event("trail_moved", instrument=inst, virtual_stop=new_vs)

    # --- New entries. ---
    if gates_ok and not is_weekend(now_et) and not in_rollover(cfg, now_et) \
            and not in_no_entry_hours(cfg, now_et):
        if blackout:
            log.info("news blackout (%s) — no new entries", blackout)
            alerts.event("news_blackout", event=blackout)
            scan_blocked_by = "news_blackout"
            for inst in cfg["pairs"]:
                decisions.record(
                    inst, "blocked_news_blackout", detail=blackout,
                    strategy=cfg.get("strategy", "f0"), news_blackout=blackout,
                    caps=_caps_state(cfg, day_state,
                                     len(state.get_open_trades())))
        else:
            scan_ran = True
            _scan_for_entries(client, state, cfg, prices, nav, dry_run,
                              broker_instruments=broker_instruments,
                              decisions=decisions, blackout=blackout,
                              dispatcher_log_path=disp_log_path)
    else:
        if is_weekend(now_et):
            log.info("weekend — no new entries")
        elif in_rollover(cfg, now_et):
            log.info("rollover window — no new entries")
        elif in_no_entry_hours(cfg, now_et):
            log.info("overnight hours — no new entries")
        if not gates_ok:
            run_outcome, run_detail = "blocked_caps_or_limits", reason
            scan_blocked_by = "hard_guard"
        elif is_weekend(now_et):
            run_outcome, run_detail = "skipped_other", "weekend"
            scan_blocked_by = "weekend"
        elif in_rollover(cfg, now_et):
            run_outcome, run_detail = "skipped_other", "rollover_window"
            scan_blocked_by = "rollover_window"
        else:
            run_outcome, run_detail = "skipped_other", "no_entry_hours"
            scan_blocked_by = "no_entry_hours"
        for inst in cfg["pairs"]:
            decisions.record(
                inst, run_outcome, detail=run_detail,
                strategy=cfg.get("strategy", "f0"), news_blackout=blackout,
                caps=_caps_state(cfg, day_state,
                                 len(state.get_open_trades())))

    # --- Weekly flatten (Friday 21:00 ET). ---
    # v1.1 (DESIGN.md §15.3): hold the flatten close until the spread settles
    # (flatten_close_allowed); past the 22:00 ET hard deadline, close anyway.
    if now_et.weekday() == 4 and now_et.time() >= _parse_hhmm(cfg["sessions"]["weekly_flatten_et"]):
        for t in state.get_open_trades():
            mid = prices.get(t["instrument"], {}).get("mid")
            if mid is None:
                continue
            spread = prices.get(t["instrument"], {}).get("spread_pips")
            if not flatten_close_allowed(cfg, t["instrument"], spread, now_et):
                log.info("weekly flatten deferred for %s: spread %.1f pips > %.1fx "
                         "baseline — retry next cycle",
                         t["instrument"], spread, cfg["spread"]["multiplier"])
                alerts.event("flatten_deferred_spread", instrument=t["instrument"],
                             spread_pips=spread)
                continue
            _close_position(client, state, t, mid, "weekly_flatten", dry_run)

    decisions.summary(nav=nav, dry_run=dry_run, scan_ran=scan_ran,
                      scan_blocked_by=scan_blocked_by, news_blackout=blackout)
    alerts.event("cycle_done", nav=nav, open_positions=len(state.get_open_trades()),
                 trades_today=state.get_day_state(nav)["trades_today"])
    state.close()
    log.info("cycle done")
    return 0


def _last_closed_close(client, inst, granularity):
    """Close of the last CLOSED H4 bar, or None on any failure.
    Fetches with the forming bar included and takes the bar
    before it."""
    try:
        candles = client.candles(inst, granularity=granularity,
                                 count=10, include_incomplete=True)
        if len(candles) >= 2:
            return float(candles[-2]["close"])
    except Exception as e:  # noqa: BLE001 - caller fails open
        log.warning("break judgment candle fetch failed for %s: %s",
                    inst, e)
    return None


def _handle_virtual_stop_touch(client, state, cfg, trade, mid, nav,
                               prices, dry_run, decisions,
                               disp_log_path):
    """Judge a Lien virtual-stop touch (dispatcher, 2026-12-10).

    - Last closed close unusable -> FAIL-OPEN: close at the
      virtual stop, no flip (today's behavior).
    - Spike (unconfirmed) -> HOLD the fade; catastrophe stop
      protects; event logged.
    - Confirmed break -> close (reason virtual_stop_break) and,
      if flip.enabled, attempt the flip.
    """
    inst = trade["instrument"]
    side = trade["side"]
    stop = float(trade["stop"])
    pip = float(cfg["pip_size"][inst])
    flip_cfg = cfg.get("flip", {}) or {}
    last_close = _last_closed_close(client, inst,
                                    cfg["lien"]["granularity"])
    if last_close is None:
        _dispatcher_log(disp_log_path, {
            "event": "judge_failed_fail_open", "pair": inst,
            "side": side, "price": mid, "virtual_stop": stop})
        _close_position(client, state, trade, mid, "virtual_stop",
                        dry_run)
        return
    verdict = _dispatcher.judge_break(
        side, mid, stop, last_close,
        float(flip_cfg.get("min_break_pips", 5.0)), pip)
    if not verdict["confirmed"]:
        log.info("dispatcher: %s virtual stop touched (beyond "
                 "%.1f pips) but NOT confirmed by closed bars — "
                 "holding the fade", inst, verdict["beyond_pips"])
        _dispatcher_log(disp_log_path, {
            "event": "virtual_stop_touched_held", "pair": inst,
            "side": side, "price": mid, "virtual_stop": stop,
            "beyond_pips": verdict["beyond_pips"],
            "last_closed_close": last_close})
        decisions.record(inst, "virtual_stop_touched_held",
                         detail="virtual stop touched, break not "
                                "confirmed — fade held",
                         side=side, trade_id=trade["id"],
                         strategy="lien", price_at_check=mid)
        return
    log.info("dispatcher: %s break CONFIRMED (beyond %.1f pips, "
             "closed bar beyond stop) — closing fade, flip %s",
             inst, verdict["beyond_pips"],
             "enabled" if flip_cfg.get("enabled", False)
             else "disabled")
    _dispatcher_log(disp_log_path, {
        "event": "break_confirmed", "pair": inst, "side": side,
        "price": mid, "virtual_stop": stop,
        "beyond_pips": verdict["beyond_pips"],
        "last_closed_close": last_close})
    _close_position(client, state, trade, mid, "virtual_stop_break",
                    dry_run)
    if flip_cfg.get("enabled", False):
        _place_flip(client, state, cfg, trade, mid, nav, prices,
                    dry_run, disp_log_path)


def _place_flip(client, state, cfg, closed_trade, break_price, nav,
                prices, dry_run, disp_log_path):
    """Open the trend-following flip after a confirmed break.

    Direction = break direction (opposite the fade). Risk % =
    the closed fade's own risk_pct (never raised). Exits are
    fill-anchored distances (flip.stop_pips / target_pips, the
    same 30/60 2R structure as Lien). Caps are re-checked AFTER
    the fade close; any failure skips the flip and logs why.
    Returns True if a flip was opened (or dry-run logged)."""
    inst = closed_trade["instrument"]
    flip_side = "short" if closed_trade["side"] == "long" else "long"
    pip = float(cfg["pip_size"][inst])
    flip_cfg = cfg.get("flip", {}) or {}
    stop_pips = float(flip_cfg.get("stop_pips", 30.0))
    target_pips = float(flip_cfg.get("target_pips", 60.0))

    def _skip(reason):
        log.info("dispatcher: flip skipped for %s: %s", inst, reason)
        _dispatcher_log(disp_log_path, {
            "event": "flip_skipped", "pair": inst,
            "side": flip_side, "reason": reason})
        return False

    day = state.get_day_state(nav)
    day_state = {
        "trades_today": day["trades_today"],
        "day_pnl": day["day_pnl"],
        "day_start_nav": day["day_start_nav"] or nav,
        "week_start_nav": state.get_week_start_nav(nav),
        "current_nav": nav,
        "consec_losses_today": day["consec_losses"],
    }
    open_pos = [OpenPosition(instrument=t["instrument"],
                             side=t["side"], units=float(t["units"]),
                             entry=float(t["entry"]),
                             stop=float(t["stop"]),
                             target=float(t["target"]),
                             risk_pct=float(t["risk_pct"]))
                for t in state.get_open_trades()]
    ok, reason = can_trade(
        day_state, open_pos,
        max_open_positions=cfg["risk"].get("max_open_positions"),
        max_trades_per_day=cfg["risk"].get("max_trades_per_day"))
    if not ok:
        return _skip(f"caps: {reason}")
    if state.get_open_trade(inst) is not None:
        return _skip("instrument already has an open trade")

    risk_pct = float(closed_trade["risk_pct"])
    if flip_side == "long":
        stop = break_price - stop_pips * pip
    else:
        stop = break_price + stop_pips * pip
    try:
        pvu = pip_value_per_unit(
            client, inst,
            usd_jpy_price=prices.get("USD/JPY", {}).get("mid"),
            own_price=break_price)
    except ValueError as e:
        return _skip(f"sizing: {e}")
    usd_rates = {}
    for _base, _pair in (("EUR", "EUR/USD"), ("GBP", "GBP/USD"),
                         ("AUD", "AUD/USD"), ("NZD", "NZD/USD")):
        _mid = prices.get(_pair, {}).get("mid")
        if _mid:
            usd_rates[_base] = float(_mid)
    npu = notional_per_unit_usd(inst, break_price, usd_rates=usd_rates)
    units_abs = position_size(nav, break_price, stop, risk_pct, pvu,
                              notional_per_unit_usd=npu)
    if units_abs <= 0:
        return _skip("position_size_zero")
    units = units_abs if flip_side == "long" else -units_abs
    if dry_run:
        log.info("DRY RUN: would flip %s %s %d units @ %.5f stop "
                 "%.1f pips target %.1f pips", inst, flip_side,
                 abs(units), break_price, stop_pips, target_pips)
        _dispatcher_log(disp_log_path, {
            "event": "flip_dry_run", "pair": inst, "side": flip_side,
            "units": abs(units), "price": break_price})
        return True
    try:
        result = client.market_order(
            inst, units,
            stop_loss_distance=stop_pips * pip,
            take_profit_distance=target_pips * pip,
            client_extensions={"comment": "muse2onanda Flip",
                               "tag": f"muse2onanda-flip-{flip_side}"})
    except OrderRejected as e:
        log.error("flip order rejected for %s: %s", inst, e)
        return _skip(f"order_rejected: {e}")
    broker_trade_id = None
    fill_price = None
    try:
        tx = result.get("orderFillTransaction", {})
        broker_trade_id = tx.get("tradeOpened", {}).get("tradeID")
        if tx.get("price") is not None:
            fill_price = float(tx["price"])
    except Exception:  # noqa: BLE001 - fall back to break price
        pass
    rec_entry = fill_price if fill_price is not None else break_price
    if flip_side == "long":
        rec_stop = rec_entry - stop_pips * pip
        rec_target = rec_entry + target_pips * pip
    else:
        rec_stop = rec_entry + stop_pips * pip
        rec_target = rec_entry - target_pips * pip
    try:
        state.open_trade(inst, flip_side, abs(units), rec_entry,
                         rec_stop, rec_target,
                         target_pips / stop_pips, risk_pct,
                         broker_trade_id=broker_trade_id,
                         strategy="flip")
    except ValueError as e:
        log.error("flip placed at broker but DB record failed for "
                  "%s: %s", inst, e)
        return _skip(f"db_record_failed: {e}")
    state.increment_trades_today()
    alerts.event("flip_opened", instrument=inst, side=flip_side,
                 units=abs(units), entry=rec_entry, stop=rec_stop,
                 target=rec_target, risk_pct=risk_pct,
                 broker_trade_id=broker_trade_id)
    _dispatcher_log(disp_log_path, {
        "event": "flip_opened", "pair": inst, "side": flip_side,
        "units": abs(units), "entry": rec_entry, "stop": rec_stop,
        "target": rec_target, "risk_pct": risk_pct})
    log.info("dispatcher: flip opened %s %s %d units @ %.5f stop "
             "%.5f target %.5f", flip_side, inst, abs(units),
             rec_entry, rec_stop, rec_target)
    return True


def _close_position(client, state, trade, price, reason, dry_run):
    """Close a position fully, record the outcome in R, and update the day P&L."""
    inst = trade["instrument"]
    entry, stop = float(trade["entry"]), float(trade["stop"])
    risk = abs(entry - stop)
    side = trade["side"]
    outcome_r = ((price - entry) / risk) if side == "long" else ((entry - price) / risk)
    # Apply the 2-pip cost (the trade already paid it on entry; the exit is
    # the second half — here we charge the full round-turn cost once at close
    # for accounting simplicity, matching the backtest).
    pip = 0.0001 if inst.split("/")[1] != "JPY" else 0.01
    cost_r = (2.0 * pip) / risk if risk > 0 else 0.0
    outcome_r -= cost_r
    if not dry_run and trade.get("broker_trade_id"):
        try:
            client.close_trade(trade["broker_trade_id"])
        except OrderRejected as e:
            log.error("close rejected for %s: %s", inst, e)
            alerts.event("close_rejected", instrument=inst, reason=str(e))
            return
    state.close_trade(trade["id"], close_price=price, exit_reason=reason, outcome_r=outcome_r)
    # Day P&L must be in USD (the account currency): the daily loss cap
    # compares it against NAV (DESIGN.md §4.3). outcome_r x risk distance
    # x units is the P&L in the QUOTE currency — correct only for
    # USD-quote pairs; for JPY pairs it overstates by the USD/JPY rate
    # (~150x) and for USD-base pairs by the quote rate. Convert with the
    # same pip-value machinery used for sizing. Fail open (keep the
    # quote-currency figure, loud log) if the conversion prices are
    # unavailable — recording must never block a close.
    # (Design repair 2026-11-29.)
    pnl_quote = outcome_r * abs(entry - stop) * float(trade["units"])
    pnl_usd = pnl_quote
    if inst.split("/")[1] != "USD":
        try:
            px = client.prices([inst, "USD/JPY"])
            pvu = pip_value_per_unit(
                client, inst,
                usd_jpy_price=px.get("USD/JPY", {}).get("mid"),
                own_price=px.get(inst, {}).get("mid"))
            pnl_usd = pnl_quote * pvu
        except Exception as e:  # noqa: BLE001 — conversion must not block
            log.warning("day P&L for %s kept in quote currency (%s): %s",
                        inst, inst.split("/")[1], e)
    state.record_day_pnl(pnl_usd, is_loss=(outcome_r < 0))
    alerts.event("position_closed", instrument=inst, side=side, price=price,
                 reason=reason, outcome_r=round(outcome_r, 3))
    log.info("closed %s %s at %.5f (%s, %.2fR)", inst, side, price, reason, outcome_r)


def _scale_out(client, state, trade, price, dry_run):
    """Close half at +1.5R, move the rest to breakeven (DESIGN.md §4.6)."""
    inst = trade["instrument"]
    half_units = int(float(trade["units"]) // 2)
    if half_units <= 0:
        return
    if not dry_run and trade.get("broker_trade_id"):
        try:
            client.close_trade(trade["broker_trade_id"], units=half_units)
        except OrderRejected as e:
            log.error("scale-out rejected for %s: %s", inst, e)
            alerts.event("scale_out_rejected", instrument=inst, reason=str(e))
            return
    sos = ScaleOutState(scaled_out=True, virtual_stop=float(trade["entry"]),
                        best_price=float(trade["entry"]))
    state.update_trade(trade["id"], units=float(trade["units"]) - half_units,
                       status="scaled_out", scaled_out=1,
                       virtual_stop=float(trade["entry"]), best_price=float(trade["entry"]))
    alerts.event("scale_out", instrument=inst, side=trade["side"], price=price,
                 closed_units=half_units, breakeven=float(trade["entry"]))
    log.info("scale-out %s %s at %.5f (+1.5R, half closed, rest to breakeven)",
             inst, trade["side"], price)


def _scan_for_entries(client, state, cfg, prices, nav, dry_run,
                      broker_instruments=None, decisions=None, blackout=None,
                      dispatcher_log_path=None):
    """Fetch H4 candles for each pair, compute the F0 signal, and place orders.

    broker_instruments: instruments with an open trade on the broker (from the
    reconciliation step). The bot never opens a pair another bot already holds
    on the shared account — the fx-experts bot shares this account, and US
    FIFO/no-hedging means a second trade on the same pair would net against
    it. The DB check alone is not enough: it only sees this bot's own trades.

    decisions: the run's DecisionLog (observability only — records why each
    pair did or didn't trade; never read back into any trading decision).
    blackout: this run's news-blackout event name or None, for the records.
    """
    if decisions is None:
        # Direct callers (unit tests) get an in-memory log; run_once always
        # passes a file-backed one. Loud, so a wiring regression in the
        # live path would show in the run output.
        log.warning("decision log not provided to _scan_for_entries — "
                    "records kept in memory only this run")
        decisions = DecisionLog()
    risk_cfg = cfg["risk"]
    risk_map = state.get_setting("risk_pct_by_pair", {})
    adx_max = state.get_setting("adx_max", cfg["guards"]["adx_max"])
    # Fetch the other pair's data once for the correlated filter.
    other_data = {}
    for inst in ("EUR/USD", "GBP/USD"):
        try:
            candles = client.candles(inst, granularity=cfg["f0"]["granularity"],
                                     count=cfg["run"]["candle_count"])
            df = pd.DataFrame(candles)
            df = strategy.prepare(df)
            other_data[inst] = df
        except OandaError as e:
            log.error("candle fetch failed for %s: %s", inst, e)

    usd_jpy_price = prices.get("USD/JPY", {}).get("mid")

    for inst in cfg["pairs"]:
        # Spread gate (DESIGN.md §4.8).
        baseline = cfg["spread"]["baseline_pips"].get(inst)
        spread = prices.get(inst, {}).get("spread_pips")
        if baseline is not None and spread is not None:
            if spread > cfg["spread"]["multiplier"] * baseline:
                log.info("spread gate blocks %s: %.1f pips > %.1fx baseline %.1f",
                         inst, spread, cfg["spread"]["multiplier"], baseline)
                alerts.event("spread_block", instrument=inst, spread_pips=spread)
                decisions.record(
                    inst, "blocked_spread",
                    detail=f"spread {spread:.1f} pips > {cfg['spread']['multiplier']}x "
                           f"baseline {baseline:.1f}",
                    strategy=cfg.get("strategy", "f0"), news_blackout=blackout,
                    spread_pips=spread, spread_baseline_pips=baseline,
                    price_at_check=prices.get(inst, {}).get("mid"))
                continue
        # Fetch H4 candles. Lien needs the forming bar too (its entry is the
        # open of the bar after the reclaim close, and that bar is the forming
        # one when the reclaim is the latest closed bar). F0 uses closed bars
        # only.
        live_strategy = cfg.get("strategy", "f0")
        try:
            candles = client.candles(inst, granularity=cfg[live_strategy]["granularity"],
                                     count=cfg["run"]["candle_count"],
                                     include_incomplete=(live_strategy == "lien"))
        except OandaError as e:
            log.error("candle fetch failed for %s: %s", inst, e)
            decisions.record(inst, "skipped_other",
                             detail=f"candle_fetch_failed: {e}",
                             strategy=live_strategy, news_blackout=blackout,
                             spread_pips=spread, spread_baseline_pips=baseline)
            continue
        if len(candles) < strategy.F0_WARMUP_BARS:
            log.warning("not enough H4 bars for %s (%d)", inst, len(candles))
            decisions.record(inst, "skipped_other",
                             detail=f"insufficient_h4_bars: {len(candles)}",
                             strategy=live_strategy, news_blackout=blackout,
                             spread_pips=spread, spread_baseline_pips=baseline)
            continue
        if live_strategy == "lien":
            # Lien needs a DatetimeIndex (the prior day is a UTC calendar day).
            df = pd.DataFrame(candles)
            df["time"] = pd.to_datetime(df["time"])
            df = df.set_index("time")
            df = strategy.prepare(df)
            # Dispatcher deployment gate (2026-12-10): the fade is
            # deployed only in its regime; fail-open otherwise.
            if not _dispatcher_gate(cfg, df, inst, live_strategy,
                                    True, decisions, blackout, spread,
                                    baseline, dispatcher_log_path):
                continue
            pip = float(cfg["pip_size"][inst])
            lien_cfg = cfg["lien"]
            sig = strategy.lien_analyse(df, symbol=inst, pip=pip,
                                        break_pips=lien_cfg["break_pips"],
                                        reclaim_window=lien_cfg["reclaim_window_bars"],
                                        adx_max=lien_cfg["adx_max"],
                                        stop_pips=lien_cfg["stop_pips"],
                                        target_pips=lien_cfg["target_pips"])
        else:
            df = strategy.prepare(pd.DataFrame(candles))
            # Dispatcher deployment gate (2026-12-10), closed bars
            # only on this fetch path.
            if not _dispatcher_gate(cfg, df, inst, live_strategy,
                                    False, decisions, blackout, spread,
                                    baseline, dispatcher_log_path):
                continue
            # Correlated filter inputs (EUR/USD <-> GBP/USD only).
            other_close = other_sma = None
            if inst == "EUR/USD" and "GBP/USD" in other_data:
                other_close = float(other_data["GBP/USD"].iloc[-1]["close"])
                other_sma = float(other_data["GBP/USD"].iloc[-1]["mean20"])
            elif inst == "GBP/USD" and "EUR/USD" in other_data:
                other_close = float(other_data["EUR/USD"].iloc[-1]["close"])
                other_sma = float(other_data["EUR/USD"].iloc[-1]["mean20"])
            # adx_max is the memory-log-adjusted §2 threshold (DESIGN.md
            # §6: bounded [20, 30], default 25). It was fetched above but
            # never passed, so the §6 ADX adjustment was inert — wired
            # 2026-11-29. F0 only: Lien uses its own frozen adx_max (35,
            # §13) from cfg["lien"], which §6 may not move.
            sig = strategy.analyse(df, symbol=inst, other_pair_close=other_close,
                                   other_pair_sma20=other_sma, adx_max=adx_max)
        if sig.side == "none":
            for r in sig.reasons:
                log.info("%s: %s", inst, r)
            if sig.blocked_by:
                decisions.record(inst, "skipped_other",
                                 detail=f"strategy_blocked:{sig.blocked_by}",
                                 strategy=live_strategy, news_blackout=blackout,
                                 spread_pips=spread, spread_baseline_pips=baseline)
            elif live_strategy == "lien":
                latest_sig, is_fresh = _latest_lien_signal(df, cfg, inst)
                if latest_sig is not None and not is_fresh:
                    mid = prices.get(inst, {}).get("mid")
                    dist = (abs(mid - latest_sig["entry"]) / pip
                            if mid is not None else None)
                    decisions.record(
                        inst, "signal_stale_or_price_moved",
                        detail="; ".join(sig.reasons),
                        strategy=live_strategy, side=latest_sig["side"],
                        signal_level=latest_sig["level"],
                        signal_entry=latest_sig["entry"],
                        signal_stop=latest_sig["stop"],
                        signal_target=latest_sig["target"],
                        reclaim_bar_time=_bar_time_iso(df, latest_sig["idx"]),
                        h4_bar_time=_bar_time_iso(df, len(df) - 2),
                        price_at_check=mid,
                        distance_pips=(round(dist, 1)
                                       if dist is not None else None),
                        spread_pips=spread, spread_baseline_pips=baseline,
                        news_blackout=blackout)
                else:
                    decisions.record(inst, "no_signal",
                                     detail="; ".join(sig.reasons),
                                     strategy=live_strategy,
                                     news_blackout=blackout,
                                     spread_pips=spread,
                                     spread_baseline_pips=baseline)
            else:
                decisions.record(inst, "no_signal",
                                 detail="; ".join(sig.reasons),
                                 strategy=live_strategy, news_blackout=blackout,
                                 spread_pips=spread, spread_baseline_pips=baseline)
            continue
        if sig.blocked_by:
            alerts.event("signal_blocked", instrument=inst, blocked_by=sig.blocked_by)
            decisions.record(inst, "skipped_other",
                             detail=f"strategy_blocked:{sig.blocked_by}",
                             strategy=live_strategy, news_blackout=blackout,
                             spread_pips=spread, spread_baseline_pips=baseline)
            continue
        log.info("%s: %s", inst, "; ".join(sig.reasons))

        # Hard guards (re-checked per pair, in case the state changed).
        day = state.get_day_state(nav)
        day_state = {
            "trades_today": day["trades_today"],
            "day_pnl": day["day_pnl"],
            "day_start_nav": day["day_start_nav"] or nav,
            "week_start_nav": state.get_week_start_nav(nav),
            "current_nav": nav,
            "consec_losses_today": day["consec_losses"],
        }
        open_pos = [OpenPosition(instrument=t["instrument"], side=t["side"],
                                 units=float(t["units"]), entry=float(t["entry"]),
                                 stop=float(t["stop"]), target=float(t["target"]),
                                 risk_pct=float(t["risk_pct"]))
                    for t in state.get_open_trades()]
        # Decision-log context for a detected signal (observability only):
        # everything needed to reconstruct why this signal did or didn't
        # trade, shared by every terminal outcome below.
        sig_ctx = {"strategy": live_strategy, "side": sig.side,
                   "signal_entry": sig.entry, "signal_stop": sig.stop,
                   "signal_target": sig.target,
                   "price_at_check": prices.get(inst, {}).get("mid"),
                   "spread_pips": spread, "spread_baseline_pips": baseline,
                   "news_blackout": blackout,
                   "caps": _caps_state(cfg, day_state, len(open_pos))}
        if live_strategy == "lien":
            latest_sig, _is_fresh = _latest_lien_signal(df, cfg, inst)
            if latest_sig is not None:
                sig_ctx["signal_level"] = latest_sig["level"]
                sig_ctx["reclaim_bar_time"] = _bar_time_iso(df, latest_sig["idx"])
                sig_ctx["h4_bar_time"] = _bar_time_iso(df, len(df) - 2)

        ok, reason = can_trade(day_state, open_pos,
                               max_open_positions=risk_cfg.get("max_open_positions"),
                               max_trades_per_day=risk_cfg.get("max_trades_per_day"))
        if not ok:
            log.warning("hard guard blocks %s entry: %s", inst, reason)
            decisions.record(inst, "blocked_caps_or_limits", detail=reason,
                             **sig_ctx)
            continue
        if state.get_open_trade(inst) is not None:
            log.info("%s already has an open trade — skipping", inst)
            decisions.record(inst, "skipped_other",
                             detail="already_has_open_trade", **sig_ctx)
            continue
        if broker_instruments and inst in broker_instruments:
            log.info("%s already open on the broker (another bot holds it) — skipping",
                     inst)
            alerts.event("broker_conflict_skip", instrument=inst)
            decisions.record(inst, "skipped_other",
                             detail="broker_conflict_other_bot_holds_pair",
                             **sig_ctx)
            continue

        # Risk: base risk (possibly memory-adjusted), then correlation-aware halving.
        base_risk = risk_map.get(inst, risk_cfg["base_risk_pct"])
        adj_risk, is_hedge, shared = exposure_adjusted_risk(
            inst, sig.side, open_pos, base_risk)
        if adj_risk < risk_cfg["min_trade_risk_pct"]:
            log.info("%s: risk %.3f%% below the minimum — skipping", inst, adj_risk * 100)
            decisions.record(inst, "blocked_caps_or_limits",
                             detail=f"adjusted risk {adj_risk:.4f} below minimum "
                                    f"{risk_cfg['min_trade_risk_pct']}",
                             **sig_ctx)
            continue
        if shared:
            log.info("%s: shares %s with an open position (hedge=%s) — risk %.3f%%",
                     inst, shared, is_hedge, adj_risk * 100)

        # Size the position (NAV-based, fix #1).
        try:
            pvu = pip_value_per_unit(client, inst, usd_jpy_price=usd_jpy_price,
                                     own_price=prices.get(inst, {}).get("mid"))
        except ValueError as e:
            log.error("cannot size %s: %s", inst, e)
            decisions.record(inst, "skipped_other",
                             detail=f"sizing_failed: {e}", **sig_ctx)
            continue
        atr = float(df.iloc[-1]["atr14"])
        # v1.1 notional cap (DESIGN.md §15.1): USD rates from the fetched
        # prices (EUR/USD mid is the USD price of 1 EUR, etc.). If a rate is
        # unavailable, notional_per_unit_usd returns None and the cap is
        # skipped for that pair (fail open on the cap, not on the trade).
        usd_rates = {}
        for _base, _pair in (("EUR", "EUR/USD"), ("GBP", "GBP/USD"),
                             ("AUD", "AUD/USD"), ("NZD", "NZD/USD")):
            _mid = prices.get(_pair, {}).get("mid")
            if _mid:
                usd_rates[_base] = float(_mid)
        npu = notional_per_unit_usd(inst, sig.entry, usd_rates=usd_rates)
        # Sizing off the BROKER catastrophe stop (Claude review
        # point 2, owner-approved 2026-12-10): with virtual stops
        # on, a Lien position whose brain exit is missed runs to
        # the 90-pip broker catastrophe stop, not the 30-pip
        # virtual stop — so size risk against the catastrophe
        # distance (≈1/3 the units of the 30-pip sizing). The DB
        # row still records the 30-pip virtual stop for grading.
        # Virtual stops off -> sizing off sig.stop, as before.
        sizing_stop = sig.stop
        if live_strategy == "lien" and _virtual_stops_on(cfg):
            _cat_dist = float((cfg.get("virtual_stops", {}) or {})
                              .get("catastrophe_pips", 90.0)) \
                * float(cfg["pip_size"][inst])
            sizing_stop = sig.entry - _cat_dist \
                if sig.side == "long" else sig.entry + _cat_dist
        units = position_size(nav, sig.entry, sizing_stop, adj_risk, pvu,
                              notional_per_unit_usd=npu)
        if units <= 0:
            log.info("%s: position size is zero — skipping", inst)
            decisions.record(inst, "blocked_caps_or_limits",
                             detail="position_size_zero", **sig_ctx)
            continue
        units = units if sig.side == "long" else -units

        # Doorman FX angle gate (2026-11-19, owner override — LIVE).
        # Lien only, after sizing, before the order: block a fade the H4
        # angle opposes; fail OPEN (loud log) on any unusable angle.
        if live_strategy == "lien":
            try:
                gate = doorman_fx_gate_check(cfg, df, sig.side)
            except Exception as e:  # gate errors must never block trading
                log.warning("DOORMAN FX GATE OPEN: %s gate error (%s) — allowing %s entry",
                            inst, e, sig.side)
                gate = {"enabled": True, "blocked": False, "angle_ratio": None,
                        "angle_state": None, "classification": "unknown"}
            if gate.get("enabled"):
                if gate["angle_ratio"] is None:
                    log.warning("DOORMAN FX GATE OPEN: %s angle unusable — allowing %s entry",
                                inst, sig.side)
                elif gate["blocked"]:
                    log.warning("DOORMAN FX GATE BLOCK: %s %s fade opposed by angle "
                                "%.3f (%s) — entry %.5f stop %.5f target %.5f skipped",
                                inst, sig.side, gate["angle_ratio"], gate["angle_state"],
                                sig.entry, sig.stop, sig.target)
                    alerts.event("doorman_fx_gate_block", instrument=inst, side=sig.side,
                                 angle_ratio=round(gate["angle_ratio"], 6),
                                 angle_state=gate["angle_state"],
                                 entry=sig.entry, stop=sig.stop, target=sig.target)
                    append_doorman_fx_block({
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                        "instrument": inst, "side": sig.side,
                        "angle_ratio": round(gate["angle_ratio"], 6),
                        "angle_state": gate["angle_state"],
                        "entry": sig.entry, "stop": sig.stop, "target": sig.target})
                    decisions.record(
                        inst, "blocked_doorman_opposed",
                        detail="Doorman FX angle gate blocked the fade",
                        doorman={"enabled": True, "blocked": True,
                                 "angle_ratio": round(gate["angle_ratio"], 6),
                                 "angle_state": gate["angle_state"],
                                 "classification": gate["classification"]},
                        **sig_ctx)
                    continue
            sig_ctx["doorman"] = {
                "enabled": bool(gate.get("enabled")), "blocked": False,
                "angle_ratio": (round(gate["angle_ratio"], 6)
                                if gate.get("angle_ratio") is not None else None),
                "angle_state": gate.get("angle_state"),
                "classification": gate.get("classification")}

        # Netting-aware broker check (bookkeeping repair 2026-12-04,
        # defect 2): a FRESH read of the broker's netted positions at the
        # moment of entry — the run-start snapshot can be stale by now,
        # and the trade-level view can miss a netted position entirely.
        # If the broker already holds ANY netted position on this
        # instrument, do not enter (a same-direction entry would double
        # the bot's own position; an opposite one would net against it).
        # FAIL SAFE: if the check itself errors, skip the entry rather
        # than risk a duplicate.
        fresh_positions = _netting_positions(client)
        if fresh_positions is None:
            log.error("%s: broker position check failed — skipping entry "
                      "(fail safe, no duplicate risk)", inst)
            alerts.event("broker_position_check_failed_skip", instrument=inst)
            decisions.record(inst, "skipped_other",
                             detail="broker_position_check_failed_fail_safe",
                             **sig_ctx)
            continue
        live_pos = fresh_positions.get(inst)
        if live_pos is not None:
            log.warning("%s: broker already holds a netted %s position "
                        "(%s units) — skipping entry (no duplicate)",
                        inst, live_pos["side"], live_pos["units"])
            alerts.event("broker_position_exists_skip", instrument=inst,
                         side=live_pos["side"], units=live_pos["units"])
            decisions.record(inst, "skipped_other",
                             detail="broker_position_exists_netted",
                             **sig_ctx)
            continue

        # Place the order (with priceBound + trailing stop + scale-out target).
        # Lien trades get NO trailing stop (DESIGN.md §13: fixed 30-pip stop /
        # 60-pip target only) and a lien tag so the broker and the DB can tell
        # them apart from F0 trades.
        price_bound = None
        if inst in prices:
            mid = prices[inst]["mid"]
            pb = cfg["spread"]["price_bound_atr"] * atr
            price_bound = mid + pb if sig.side == "long" else mid - pb
        trailing = None if live_strategy == "lien" else risk_cfg["trailing_stop_atr"] * atr
        if dry_run:
            alerts.event("dry_run_order", instrument=inst, side=sig.side, units=units,
                         entry=sig.entry, stop=sig.stop, target=sig.target,
                         target_r=round(sig.target_r, 2), risk_pct=adj_risk,
                         trailing_distance=trailing)
            log.info("DRY RUN: would place %s %s %s %d units @ %.5f stop %.5f target %.5f",
                     live_strategy, sig.side, inst, abs(units), sig.entry, sig.stop, sig.target)
            decisions.record(inst, "signal_detected_entered",
                             detail="dry_run_no_order_placed",
                             units=abs(units), **sig_ctx)
            continue
        # Fill-anchored exits (owner decision 2026-12-04): Lien stops and
        # targets are DISTANCES from the entry (30 / 60 pips), but the
        # signal's absolute stop/target prices are computed from the
        # signal bar, and by the time the market order fills the price
        # has usually moved — fills landed ~25-30 pips past the signal
        # price while the stop stayed anchored to the signal, leaving
        # the stop only ~2-5 pips under the fill and stopping trades
        # out in seconds (five EUR/JPY cycles, 2026-12-03/04, ~-$308).
        # Lien orders therefore send the stop/target as DISTANCES so
        # OANDA anchors them to the actual fill price, and the DB row
        # records the fill price with the stop/target re-anchored to it,
        # so R grading measures the trade that actually happened.
        fill_anchor = live_strategy == "lien"
        # Virtual stops (dispatcher, 2026-12-10): the DB row
        # keeps the frozen 30-pip stop (the VIRTUAL stop); the
        # BROKER order carries only a wide catastrophe stop so
        # the brain — not a hard broker stop — judges breaks.
        # Sizing is computed off the catastrophe distance (see
        # the sizing site above; Claude review point 2, owner-
        # approved 2026-12-10). With virtual stops off, broker
        # stop distance = virtual distance, exactly as before.
        virtual_stop_dist = abs(sig.entry - sig.stop) \
            if fill_anchor else None
        stop_dist = virtual_stop_dist
        if fill_anchor and _virtual_stops_on(cfg):
            stop_dist = float((cfg.get("virtual_stops", {}) or {})
                              .get("catastrophe_pips", 90.0)) \
                * float(cfg["pip_size"][inst])
        target_dist = abs(sig.target - sig.entry) if fill_anchor else None
        try:
            result = client.market_order(
                inst, units, price_bound=price_bound,
                stop_loss=None if fill_anchor else sig.stop,
                take_profit=None if fill_anchor else sig.target,
                stop_loss_distance=stop_dist,
                take_profit_distance=target_dist,
                trailing_stop_distance=trailing,
                client_extensions={"comment": f"muse2onanda {live_strategy.capitalize()}",
                                   "tag": f"muse2onanda-{live_strategy}-{sig.side}"})
        except OrderRejected as e:
            # Fix #4: a rejected order never kills the bot — log and continue.
            log.error("order rejected for %s: %s", inst, e)
            alerts.event("order_rejected", instrument=inst, reason=str(e))
            decisions.record(inst, "skipped_other",
                             detail=f"order_rejected: {e}", **sig_ctx)
            continue
        # Record the trade in the DB (in the same step as the order).
        broker_trade_id = None
        fill_price = None
        try:
            tx = result.get("orderFillTransaction", {})
            broker_trade_id = tx.get("tradeOpened", {}).get("tradeID")
            if tx.get("price") is not None:
                fill_price = float(tx["price"])
        except Exception:
            pass
        rec_entry, rec_stop, rec_target = sig.entry, sig.stop, sig.target
        if fill_anchor:
            if fill_price is not None:
                rec_entry = fill_price
                if sig.side == "long":
                    rec_stop = fill_price - virtual_stop_dist
                    rec_target = fill_price + target_dist
                else:
                    rec_stop = fill_price + virtual_stop_dist
                    rec_target = fill_price - target_dist
            else:
                log.warning("%s: fill transaction carried no price — DB row "
                            "keeps signal prices while the broker stop/target "
                            "are fill-anchored distances", inst)
        try:
            state.open_trade(inst, sig.side, abs(units), rec_entry, rec_stop, rec_target,
                             sig.target_r, adj_risk, broker_trade_id=broker_trade_id,
                             spread_pips=spread,
                             adx_at_entry=float(df.iloc[-1]["adx14"]),
                             strategy=live_strategy)
        except ValueError as e:
            log.error("could not record trade for %s: %s", inst, e)
            decisions.record(inst, "skipped_other",
                             detail=f"order placed at broker but DB record "
                                    f"failed: {e}", **sig_ctx)
            continue
        state.increment_trades_today()
        alerts.event("order_placed", instrument=inst, side=sig.side, units=abs(units),
                     entry=rec_entry, stop=rec_stop, target=rec_target,
                     target_r=round(sig.target_r, 2), risk_pct=adj_risk,
                     broker_trade_id=broker_trade_id)
        log.info("placed %s %s %d units @ %.5f stop %.5f target %.5f (target %.2fR)",
                 sig.side, inst, abs(units), rec_entry, rec_stop, rec_target, sig.target_r)
        decisions.record(inst, "signal_detected_entered", detail="order_placed",
                         units=abs(units), broker_trade_id=broker_trade_id,
                         **sig_ctx)


def main():
    parser = argparse.ArgumentParser(description="muse2onanda — OANDA FX bot (run_once).")
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--state", default="state.db")
    parser.add_argument("--dry-run", action="store_true",
                        help="do everything except place orders")
    args = parser.parse_args()
    # v1.1 run lock (DESIGN.md §15.2): one run at a time. A second invocation
    # while the lock is held exits 0 without trading.
    lock_path = os.path.join(os.path.dirname(os.path.abspath(args.state)) or ".", "bot.lock")
    with run_lock(lock_path) as locked:
        if locked is None:
            print("lock busy — another run is active; exiting without trading")
            DecisionLog(path=os.path.join(
                os.path.dirname(os.path.abspath(args.state)) or ".",
                "decisions.jsonl")).summary(
                    detail="lock_busy_another_run_active",
                    scan_ran=False, scan_blocked_by="lock_busy")
            return 0
        try:
            sys.exit(run_once(args.config, args.state, dry_run=args.dry_run))
        except KeyboardInterrupt:
            sys.exit(130)


if __name__ == "__main__":
    main()
