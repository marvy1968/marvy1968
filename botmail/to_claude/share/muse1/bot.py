#!/usr/bin/env python3
"""Stock Bot — top-10 experts + top-5 hedge-fund principles overlay.
Three sleeves in one runner: scalp (<=30 min), day-trade (10:00-15:45 ET,
flatten 15:50), swing (daily, 2R TP).

PAPER ONLY. --live ALWAYS refuses with exit code 2. With NO flag the bot
does nothing (exit 0). --paper trades paper only; --dry-run previews
with REAL Alpaca bars when keys are present (synthetic demo bars only
when no keys are present, clearly labelled SYNTHETIC).

Version 0.2.0 — Claude fix list, 2026-11-05 (all paper-only):
- REAL EXITS: every entry is submitted as a bracket order (entry + stop
  + target legs) with its own client_order_id. Fills and open positions
  are tracked between runs in state.json. Breakeven move (+1R), virtual
  stair trail (replaces the stop leg), max hold time, swing 2R/EMA exits
  and the 15:50 ET day flatten are enforced every run.
- SAVED STATE: state.json (local only, never in git) holds daily P&L
  (realized, reconstructed from broker order fills), trade count, and
  every Muse1 position with its order ids. A lock file stops overlapping
  runs. Repeat/opposite orders on a held stock are blocked; open orders
  are checked before any new order.
- STOP ON ERRORS: a failed positions/account read skips the run instead
  of assuming the account is empty. The exposure check counts the new
  order's size and direction. Shorts are checked shortable first. API
  calls retry with backoff; after any order-submission error the order
  status is verified by client_order_id before deciding what happened.
  (alpaca-py 0.44.0 exposes no per-call HTTP timeout, so the timeout
  is retry + verification, not a hard socket timeout — documented.)
- DATA: feed=iex explicitly, start/end bar requests (no bare limit=100),
  completed bars only, market calendar (Alpaca get_calendar, static
  fallback) for holidays/half-days, swing signals deduped in state.
- STRATEGY (experts.py): Crabel enters only AFTER the breakout bar
  closes beyond the narrow bar; Brooks/Dalton require reward:risk >= 1.5
  on the actual stop distance; Ponsi EMA timing fixed (prior close vs
  prior bar's EMA10); Bollinger squeeze now compares bandwidth on the
  same 20-bar window. Costs are checked against the ACTUAL risk dollars
  (qty x stop distance after the notional cap), not the intended risk.
- ROLLOUT: ONE expert in log-only mode (raschke_soup — the only expert
  with a real-data record on two engines); no expert places real orders
  yet. Backtest with realistic costs is still owed.
- ACCOUNT: this bot MUST run on its own Alpaca paper account, separate
  from Brain. The user/Claude must create that paper account and put
  its keys in the VM .env — Muse cannot create it.

Version 0.3.0 — Claude fix list, round two, 2026-11-05 (all paper-only):
- NO-TARGET SIGNALS: a signal with no valid target now submits an
  entry+stop-only order (OTO, no TP leg) instead of a bracket whose TP
  sat at the entry price and closed the trade at once. validate_target()
  refuses any TP equal to the entry or on the wrong side, in BOTH the
  signal path (resolve_target) and submit_bracket(), so the two cannot
  disagree. A signal's target is resolved ONCE, from one source:
  the expert's explicit target price (Brooks midpoint, Dalton opposite
  edge — the exact price _rr_ok() checked), else the expert's tp_r,
  else the SLEEVE's own configured TP (day/scalp 2.5R, swing 2.0R —
  the day target no longer leaks into the swing path).
- STOP-REPLACE FAILURE: if replacing a stop fails, the bot re-submits
  a standalone stop, verifies a stop exists on the broker afterwards,
  and if none can be confirmed the position is recorded in
  state["unprotected_positions"], reported loudly, and NO new trades
  are placed until a stop is confirmed again.
- DUPLICATE CHECK: before any new order the bot reconciles against ALL
  broker positions (get_all_positions), not just state.json. Unknown
  broker positions are adopted into state (broker entry price; one_r
  derived from an open stop order when one exists) as protected,
  monitor-only positions — so the VM copy adopts the pre-existing MSFT
  short from the broker on first run, never from a file.
- DEPLOY: DEPLOY.md's cron example now runs every 5 min THROUGH
  15:50 ET so the end-of-day flatten actually happens; the flatten
  itself (day/scalp at 15:50 ET, half-days 13:00 ET) is unchanged and
  covered by a test.

UNVALIDATED: no out-of-sample backtest yet. Do NOT run it on the same
Alpaca paper account as the existing bots. Do NOT deploy it live.
"""
import argparse
import fcntl
import json
import math
import os
import random
import sys
import time
import uuid
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import yaml  # noqa: E402

import experts  # noqa: E402
from experts import scan, SLEEVE_EXPERTS  # noqa: E402
from hedge_fund_overlay import (  # noqa: E402
    vol_scaled_size, costs, check_portfolio_limits, stress_test,
    exit_policy, combine_signals,
)
from risk import RiskState  # noqa: E402

# Research sub-engines (14, owner-directed 2026-11-09). Defensive import:
# if the research/ package is absent or broken, the bot degrades to the
# original experts and run_once logs a loud note — the old bot must never
# break because a new engine failed to import.
try:
    from research_engines import (  # noqa: E402
        CROSS_SECTIONAL, EXIT_CHECKS, RS_TREND_ENGINES, SLEEVE_RESEARCH,
        research_scan, research_scan_cross,
    )
    from research.rs_filter import rs_ranks, rs_rank_pass  # noqa: E402
    import news as news_gate  # noqa: E402
    RESEARCH_AVAILABLE = True
except Exception:  # noqa: BLE001 - research package not installed yet
    RESEARCH_AVAILABLE = False
    CROSS_SECTIONAL = {}
    SLEEVE_RESEARCH = {}
    EXIT_CHECKS = {}
    RS_TREND_ENGINES = set()
    research_scan = None
    research_scan_cross = None
    rs_ranks = None
    rs_rank_pass = None
    news_gate = None

# Regime Brain (Phase 2 LIVE gate, OWNER OVERRIDE 2026-12-09;
# REGIME_BRAIN_SPEC.md): the pure state machine (regime_brain.py)
# plus the shadow runner's pure input math (aggregate_15m /
# compute_inputs). Defensive import, research-package precedent:
# if the brain modules are absent or broken, REGIME_BRAIN_AVAILABLE
# is False and every brain gate below fails OPEN to the static
# config — the brain can never take the bot down.
try:
    import regime_brain as _regime_brain  # noqa: E402
    from regime_brain_shadow import (  # noqa: E402
        aggregate_15m as _rb_aggregate_15m,
        compute_inputs as _rb_compute_inputs,
    )
    REGIME_BRAIN_AVAILABLE = True
except Exception:  # noqa: BLE001 - brain unavailable = fail open
    REGIME_BRAIN_AVAILABLE = False
    _regime_brain = None
    _rb_aggregate_15m = None
    _rb_compute_inputs = None

REGIME_BRAIN_LIVE_STATE_FILE = HERE / "regime_brain_live_state.json"

# Dispatcher Brain (OWNER ORDER 2026-12-10; DISPATCHER_BRAIN_DESIGN
# _2026-12-10.md): the pure selection layer (dispatcher.py) that
# turns the brain's state into an expert DEPLOYMENT decision.
# Defensive import, same precedent as the brain: unavailable =
# DISPATCHER_AVAILABLE False = every dispatcher gate fails OPEN.
try:
    import dispatcher as _dispatcher  # noqa: E402
    DISPATCHER_AVAILABLE = True
except Exception:  # noqa: BLE001 - dispatcher unavailable = fail open
    DISPATCHER_AVAILABLE = False
    _dispatcher = None

DISPATCHER_LOG_FILE = HERE / "dispatcher_decisions.jsonl"
# Counterfactual log (Claude review point 6, owner-approved
# 2026-12-10): every signal the dispatcher does NOT deploy gets
# a record here, so the frozen 100-trade grading can compare
# dispatched vs not-dispatched honestly. Log-only; never affects
# orders.
DISPATCHER_COUNTERFACTUAL_FILE = HERE / "dispatcher_counterfactual.jsonl"

BOT_NAME = "muse1/alpaca"
VERSION = "0.4.1-day1-fixes (paper only, unvalidated)"
STATE_FILE = HERE / "state.json"
LOCK_FILE = HERE / "bot.lock"
ET = ZoneInfo("America/New_York")

# ---------------------------------------------------------------- config

def load_config(path=None):
    path = Path(path) if path else HERE / "config.yaml"
    with open(path) as f:
        return yaml.safe_load(f)

def load_dotenv():
    env_file = HERE / ".env"
    if env_file.exists():
        for line in env_file.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))

# ---------------------------------------------------------------- market calendar
# NYSE holidays / early closes. PRIMARY source is Alpaca get_calendar();
# this static list is only the fallback when that call fails. Verify
# against the NYSE calendar when a new year starts.

US_HOLIDAYS = {
    2026: [(1, 1), (1, 19), (2, 16), (4, 3), (5, 25), (6, 19), (7, 3),
           (9, 7), (11, 26), (12, 25)],
    2027: [(1, 1), (1, 18), (2, 15), (3, 26), (5, 31), (6, 18), (7, 5),
           (9, 6), (11, 25), (12, 24)],
}
# Early closes (13:00 ET). 2026: day after Thanksgiving, Christmas Eve.
US_HALF_DAYS = {
    2026: [(11, 27), (12, 24)],
    2027: [(11, 26)],
}

def _static_market_status(today):
    """(status, flatten_et) from the static calendar. status: open|holiday|half_day."""
    if today.weekday() >= 5:
        return "holiday", None
    y = today.year
    if (today.month, today.day) in US_HOLIDAYS.get(y, []):
        return "holiday", None
    if (today.month, today.day) in US_HALF_DAYS.get(y, []):
        # 2026-11-27 repair: half days close 13:00; the flatten is
        # 12:50 — the same 10-minute buffer the full-day 15:50 flatten
        # leaves before the 16:00 close. Returning "13:00" made the
        # flatten fire AT the closing bell, so its market closes were
        # submitted after the close and never filled.
        return "half_day", "12:50"
    return "open", None

def market_status(broker, today):
    """Market status for `today` (a date, ET). Tries Alpaca get_calendar()
    first; falls back to the static calendar. Returns
    (status, flatten_et, source) with status open|holiday|half_day."""
    try:
        cal = broker.get_calendar(today, today)
        if not cal:
            return "holiday", None, "alpaca-calendar"
        day = cal[0]
        close_t = getattr(day, "close", None)
        # Alpaca Calendar.close is a time; 13:00 means an early close.
        # 2026-11-27 repair: flatten = close minus 10 minutes (the
        # full-day convention: 15:50 flatten for a 16:00 close), NOT
        # the close itself — a flatten at the bell submits its market
        # closes after the close and they never fill (2026-11-27:
        # four shorts stuck open over the weekend).
        if close_t is not None and getattr(close_t, "hour", 16) < 16:
            _cm = (int(getattr(close_t, "hour", 13)) * 60
                   + int(getattr(close_t, "minute", 0)) - 10)
            return ("half_day", f"{_cm // 60:02d}:{_cm % 60:02d}",
                    "alpaca-calendar")
        return "open", None, "alpaca-calendar"
    except Exception:
        status, flat = _static_market_status(today)
        return status, flat, "static-fallback"

# ---------------------------------------------------------------- state file
# state.json lives in the bot folder, is NEVER committed to git
# (.gitignore), and is the only memory between run-once invocations:
# daily realized P&L, trade count, Muse1 positions with order ids,
# swing signals already acted on. Positions are keyed by symbol.

def default_state():
    return {"version": 1, "bot": BOT_NAME, "day": date.today().isoformat(),
            "trades_today": 0, "day_trades_today": 0,
            "day_pnl_dollars": 0.0, "day_pnl_r": 0.0,
            # Per-engine closes so far today, in the order
            # reconcile_state recorded them ({expert, symbol, pnl}) —
            # the bad_day_throttle / hot-streak boost input.
            "day_closes": [],
            "positions": {}, "swing_signals_seen": {},
            # orb5 (2026-11-21): symbols already entered today —
            # the frozen spec's one-entry-per-stock-per-day rule.
            "orb5_signals_seen": {}, "notes": [],
            # SR zone live (owner-directed 2026-11-18): armed Doorman
            # zone setups awaiting a touch, and per-symbol Recycle
            # chains, both keyed by symbol. Same-day only — cleared
            # at rollover (setups/chains never carry overnight).
            "zone_armed": {}, "zone_chains": {},
            # Round-two item 4: symbols whose stop could not be confirmed
            # on the broker after a failed stop move. New trades are
            # blocked while this is non-empty. Survives day rollover —
            # a missing stop is still missing tomorrow.
            "unprotected_positions": {},
            # Pairs stop-out cooldown (owner repair 2026-12-03):
            # {symbol: session-date-iso} for pairs legs closed by
            # their broker stop, recorded by reconcile_state. A pairs
            # entry in a listed symbol is skipped while the stored
            # date equals today's session date; stale dates never
            # bind, so no rollover clearing is needed.
            "pairs_stopout_cooldown": {}}

def load_state():
    """Returns (state, corrupt). A corrupt/unreadable state file is
    reported, not silently replaced — paper trading refuses on it."""
    if not STATE_FILE.exists():
        return default_state(), False
    try:
        st = json.loads(STATE_FILE.read_text())
        if not isinstance(st, dict) or "positions" not in st:
            return default_state(), True
        st.setdefault("swing_signals_seen", {})
        st.setdefault("orb5_signals_seen", {})
        st.setdefault("trades_today", 0)
        st.setdefault("day_trades_today", 0)
        st.setdefault("day_pnl_dollars", 0.0)
        st.setdefault("day_pnl_r", 0.0)
        st.setdefault("day_closes", [])
        st.setdefault("notes", [])
        st.setdefault("unprotected_positions", {})
        st.setdefault("pairs_stopout_cooldown", {})
        st.setdefault("zone_armed", {})
        st.setdefault("zone_chains", {})
        return st, False
    except Exception:
        return default_state(), True

def save_state(state):
    """Atomic save: write to temp, then replace. Dry runs never call this."""
    tmp = STATE_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=1, sort_keys=True))
    os.replace(tmp, STATE_FILE)

def rollover_state(state):
    """New day: reset the day counters, keep open positions (they carry
    over — e.g. the MSFT short), clear yesterday's swing-signal keys."""
    today = date.today().isoformat()
    if state.get("day") != today:
        state["day"] = today
        state["trades_today"] = 0
        state["day_trades_today"] = 0
        state["day_pnl_dollars"] = 0.0
        state["day_pnl_r"] = 0.0
        state["day_closes"] = []
        state["swing_signals_seen"] = {}
        state["orb5_signals_seen"] = {}
        # Zone setups and Recycle chains are same-day only.
        state["zone_armed"] = {}
        state["zone_chains"] = {}
        state.setdefault("notes", []).append(f"rollover to {today}")
    return state

# ---------------------------------------------------------------- run lock
# One run at a time. A second invocation while the lock is held exits
# immediately without trading (exit 0, "lock busy" message).

@contextmanager
def run_lock():
    fd = os.open(str(LOCK_FILE), os.O_CREAT | os.O_RDWR)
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

# ---------------------------------------------------------------- demo bars (dry-run / no keys)

def synthetic_bars(symbol, n=60, seed=42, timeframe="5min"):
    """Deterministic demo bars so --dry-run can exercise the experts with
    no keys and no network. Labelled SYNTHETIC everywhere it is used.
    A seeded random walk with a mild trend and a squeeze — not real data.
    Bars carry a "t" timestamp (completed bars ending now) so the SPY
    filter and completed-bar logic work the same as on real data."""
    rng = random.Random(seed + sum(ord(ch) for ch in symbol))
    bars = []
    price = 100.0 + rng.random() * 200
    now = datetime.now(timezone.utc)
    step = timedelta(minutes=5) if timeframe == "5min" else timedelta(days=1)
    start = now - step * n
    for i in range(n):
        drift = 0.15 if i > 40 else 0.0
        o = price
        c = o + rng.gauss(drift, 1.0)
        h = max(o, c) + rng.random() * 0.5
        l = min(o, c) - rng.random() * 0.5
        bars.append({"t": start + step * (i + 1), "o": round(o, 2),
                     "h": round(h, 2), "l": round(l, 2),
                     "c": round(c, 2), "v": 1000 + rng.randint(0, 5000)})
        price = c
    return bars

# ---------------------------------------------------------------- brokers

def _retry(fn, what, tries=3):
    """Retry an API call with backoff. On final failure raise RuntimeError.
    NOTE: alpaca-py 0.44.0 exposes no per-call HTTP timeout on either
    client, so a hung call is bounded by retries + the verification
    steps in the order paths, not by a socket timeout. Documented."""
    last = None
    for i in range(tries):
        try:
            return fn()
        except Exception as e:  # noqa: BLE001 - retried, then re-raised
            last = e
            if i < tries - 1:
                time.sleep(2 ** i)
    raise RuntimeError(f"Alpaca call failed ({what}) after {tries} tries: {last}")

def _norm_status(raw):
    """Normalize an Alpaca order status to e.g. 'CANCELED' / 'HELD'.

    Real Alpaca orders carry OrderStatus enums: str() gives
    'OrderStatus.CANCELED', which matches neither _LIVE_ORDER_STATUSES
    nor _TERMINAL_ORDER_STATUSES — so every cancel read as 'not
    confirmed' and every live stop read as 'not found', even when the
    stop was live on the broker (2026-11-10 FCX). The enum's .value is
    the plain status string ('canceled', 'held', ...). Plain strings
    (tests, stubs) have no .value and pass through unchanged."""
    v = getattr(raw, "value", raw)
    return str(v or "").upper().replace(" ", "_")

class PaperBrokerStub:
    """No-keys paper broker: records what WOULD be ordered, places nothing.
    Used for --dry-run with no keys. Same interface as AlpacaBroker."""
    def __init__(self, equity=100000.0):
        self.equity = equity
        self.would_orders = []

    def account(self):
        return None

    def positions(self):
        return {}

    def open_orders(self, symbols=None):
        return []

    def open_stop_orders(self, symbol=None):
        """Open stop orders for a symbol (bracket stop legs and standalone
        stops). The stub has no real orders, so always empty."""
        return []

    def submit_stop(self, symbol, order_side, qty, stop_price,
                    tif="GTC", client_order_id=None):
        """Standalone stop order (used when a stop replace fails — the
        fail-safe re-submit, round-two item 4). order_side is the side of
        the stop order itself (+1 BUY closes a short, -1 SELL closes a
        long). The stub records what WOULD be submitted."""
        cid = client_order_id or f"stub-stop-{symbol}-{uuid.uuid4().hex[:8]}"
        order = {"symbol": symbol, "side": order_side, "qty": qty,
                 "stop_price": stop_price, "sleeve": "stop",
                 "client_order_id": cid,
                 "status": "WOULD_PLACE_STOP (stub, no keys / dry-run)"}
        self.would_orders.append(order)
        return order

    def get_order(self, order_id):
        return None

    def get_order_by_client_id(self, client_order_id):
        return None

    def shortable(self, symbol):
        return True

    def get_clock(self):
        return None

    def get_calendar(self, start, end):
        return []

    def latest_price(self, symbol):
        """Latest trade price, or None when unavailable. Fail-open: the
        caller falls back to the entry-side stop check only. Used by the
        signal path to catch a stop that drifted onto the wrong side of
        the live price between the signal bar and the submit (2026-11-09
        14:55 XOM rejection)."""
        return None

    def submit_bracket(self, symbol, side, qty, entry_price, stop_price,
                       target_price, sleeve, expert, tif="DAY",
                       client_order_id=None):
        # Round-two fix (item 1): same validation as the real broker —
        # a TP equal to the entry or on the wrong side is refused here
        # too. target_price=None means entry+stop only (no TP leg) —
        # recorded as an OTO stop-only order, not as a bracket with
        # TP == entry.
        validate_target(float(entry_price), side, target_price)
        validate_stop(float(entry_price), side, stop_price)
        # Same normalization as the real broker (2026-11-13): record
        # the prices that would actually be submitted.
        stop_price, target_price = bracket_submit_prices(
            entry_price, side, stop_price, target_price)
        order = {"symbol": symbol, "side": side, "qty": qty,
                 "stop_price": stop_price, "target_price": target_price,
                 "sleeve": sleeve, "expert": expert,
                 "client_order_id": client_order_id or "stub",
                 "status": ("WOULD_PLACE_BRACKET (stub, no keys / dry-run)"
                            if target_price is not None else
                            "WOULD_PLACE_OTOSTOP (stub, entry+stop only, no TP leg)")}
        self.would_orders.append(order)
        return order

    def replace_stop(self, order_id, new_stop_price):
        return False, "stub: no real order to replace"

    def cancel_order(self, order_id):
        return False, "stub: no real order to cancel"

    def close_market(self, symbol, qty, order_side):
        return {"symbol": symbol, "qty": qty, "side": order_side,
                "status": "WOULD_CLOSE (stub)"}

def alpaca_keys_from_env():
    """Alpaca keys from the environment. Accepts both the ALPACA_API_*
    names this bot has always used and the APCA_API_* names the Alpaca
    dashboard/docs use, so a VM env file written either way works.
    Returns (key, secret); either may be None when unset."""
    key = os.environ.get("ALPACA_API_KEY") or os.environ.get("APCA_API_KEY_ID")
    secret = (os.environ.get("ALPACA_API_SECRET")
              or os.environ.get("ALPACA_SECRET_KEY")
              or os.environ.get("APCA_API_SECRET_KEY"))
    return key, secret


def paper_base_url_from_env():
    """The APCA_API_BASE_URL override when set. This bot is paper-only:
    an env value that is not the Alpaca paper URL is refused outright
    (SystemExit, fail closed) so the deployed copy can never be pointed
    at live trading by a wrong env file. Returns None when unset, in
    which case the SDK defaults to the paper URL (paper=True)."""
    url = os.environ.get("APCA_API_BASE_URL")
    if not url:
        return None
    if "paper-api.alpaca.markets" not in url:
        raise SystemExit(
            "APCA_API_BASE_URL must be the Alpaca paper URL "
            "(https://paper-api.alpaca.markets); refusing to start: " + url)
    return url


class AlpacaBroker:
    """Real Alpaca paper broker, only constructed when keys are present
    and --paper was given (or --dry-run with keys). Live is blocked
    before this is ever built."""
    def __init__(self, key, secret, dry_run=False):
        from alpaca.trading.client import TradingClient
        self.client = TradingClient(
            key, secret, paper=True,
            url_override=paper_base_url_from_env())
        # Dry-run broker: reads are real, submits are recorded, never sent.
        # (2026-11-09 fix: before this, --dry-run WITH keys built a real
        # broker and run_once's dry-run branch called submit_bracket on it
        # — real paper orders were submitted during a "dry run".)
        self.dry_run = bool(dry_run)

    def account(self):
        return _retry(lambda: self.client.get_account(), "get_account")

    def equity(self):
        return float(self.account().equity)

    def positions(self):
        return {p.symbol: p for p in
                _retry(lambda: self.client.get_all_positions(), "get_all_positions")}

    def open_orders(self, symbols=None):
        from alpaca.trading.requests import GetOrdersRequest
        from alpaca.trading.enums import QueryOrderStatus
        req = GetOrdersRequest(status=QueryOrderStatus.OPEN,
                               symbols=symbols) if symbols else \
            GetOrdersRequest(status=QueryOrderStatus.OPEN)
        return _retry(lambda: self.client.get_orders(req), "get_orders(open)")

    def open_stop_orders(self, symbol=None):
        """Open stop orders for a symbol: bracket stop legs and standalone
        stops (order_type contains 'stop'). Used by verify_stop_on_broker
        (round-two item 4) to confirm a position really has a stop."""
        orders = self.open_orders([symbol] if symbol else None)
        out = []
        for o in orders:
            otype = str(getattr(o, "order_type", "") or "").lower()
            if "stop" in otype:
                out.append(o)
        return out

    def submit_stop(self, symbol, order_side, qty, stop_price,
                    tif="GTC", client_order_id=None):
        """Standalone stop order — the fail-safe re-submit when a stop
        replace fails (round-two item 4). order_side is the side of the
        stop order itself (+1 BUY closes a short, -1 SELL closes a long).
        Returns the submitted order (with .id); raises on failure after
        retries, and the caller verifies a stop exists afterwards."""
        from alpaca.trading.requests import StopOrderRequest
        from alpaca.trading.enums import OrderSide, TimeInForce
        cid = client_order_id or (
            f"muse1-{date.today().isoformat()}-{symbol}-stop-"
            f"{uuid.uuid4().hex[:8]}")
        req = StopOrderRequest(
            symbol=symbol, qty=int(qty),
            side=OrderSide.BUY if order_side == 1 else OrderSide.SELL,
            time_in_force=TimeInForce.GTC if tif == "GTC" else TimeInForce.DAY,
            stop_price=round(float(stop_price), 2),
            client_order_id=cid)
        order = _retry(lambda: self.client.submit_order(req),
                       "submit_order(standalone stop)", tries=2)
        return order

    def closed_orders(self, limit=50):
        from alpaca.trading.requests import GetOrdersRequest
        from alpaca.trading.enums import QueryOrderStatus
        req = GetOrdersRequest(status=QueryOrderStatus.CLOSED, limit=limit)
        return _retry(lambda: self.client.get_orders(req), "get_orders(closed)")

    def get_order(self, order_id):
        return _retry(lambda: self.client.get_order_by_id(order_id),
                      f"get_order({order_id})")

    def get_order_by_client_id(self, client_order_id):
        return _retry(lambda: self.client.get_order_by_client_id(client_order_id),
                      f"get_order_by_client_id({client_order_id})")

    def shortable(self, symbol):
        """Fail-closed for shorts: if we cannot verify, do not short."""
        try:
            asset = _retry(lambda: self.client.get_asset(symbol),
                           f"get_asset({symbol})")
            return bool(asset.shortable)
        except Exception:
            return False

    def get_clock(self):
        return _retry(lambda: self.client.get_clock(), "get_clock")

    def latest_price(self, symbol):
        """Latest trade price, or None when unavailable. Fail-open: the
        caller falls back to the entry-side stop check only. Used by the
        signal path to catch a stop that drifted onto the wrong side of
        the live price between the signal bar and the submit (2026-11-09
        14:55 XOM rejection)."""
        try:
            from alpaca.data.historical import StockHistoricalDataClient
            from alpaca.data.requests import StockLatestTradeRequest
            key, secret = alpaca_keys_from_env()
            client = StockHistoricalDataClient(key, secret)
            res = _retry(lambda: client.get_stock_latest_trade(
                StockLatestTradeRequest(symbol_or_symbols=symbol)),
                f"latest_trade({symbol})", tries=2)
            trade = res.get(symbol) if isinstance(res, dict) else res
            if trade is None:
                return None
            return float(getattr(trade, "price", None))
        except Exception:
            return None

    def get_calendar(self, start, end):
        # alpaca-py 0.44.0: get_calendar() takes a GetCalendarRequest,
        # NOT start/end kwargs (those raise TypeError).
        from alpaca.trading.requests import GetCalendarRequest
        return _retry(lambda: self.client.get_calendar(
            GetCalendarRequest(start=start, end=end)), "get_calendar")

    def submit_bracket(self, symbol, side, qty, entry_price, stop_price,
                       target_price, sleeve, expert, tif="DAY",
                       client_order_id=None):
        """Entry + stop + target as ONE bracket order. If the submit call
        itself fails (e.g. timeout), the order status is verified by
        client_order_id before deciding what happened — never assume an
        order did or did not go through.
        Round-two fix (item 1): the TP is validated against the ENTRY
        here as well as in the signal path (resolve_target), so a bracket
        whose TP equals the entry or sits on the wrong side can never be
        submitted — ValueError is raised before any API call. When
        target_price is None the signal has no fixed TP: submit an OTO
        order (entry + stop only, order_class OTO, no TP leg) instead
        of a bracket with TP == entry. (Before 2026-11-30 this branch
        wrongly used order_class SIMPLE, whose stop_loss leg Alpaca
        silently drops.) The stop is validated against
        the entry the same way (2026-11-09 day-1 fix)."""
        validate_target(float(entry_price), side, target_price)
        validate_stop(float(entry_price), side, stop_price)
        # 2026-11-13 fix: normalize to the prices that will actually
        # be submitted (nearest legal cent, >= $0.01 from the entry)
        # and validate THOSE — previously the unrounded values were
        # validated and round(..., 2) was submitted, which let a
        # sub-cent stop gap reach Alpaca and draw a 42210000.
        stop_price, target_price = bracket_submit_prices(
            entry_price, side, stop_price, target_price)
        validate_target(float(entry_price), side, target_price)
        validate_stop(float(entry_price), side, stop_price)
        if getattr(self, "dry_run", False):
            # Dry run: record the order that WOULD be placed, never send it.
            cid = client_order_id or (
                f"muse1-{date.today().isoformat()}-{symbol}-{expert}-dryrun-"
                f"{uuid.uuid4().hex[:8]}")
            return {"symbol": symbol, "side": side, "qty": qty,
                    "stop_price": stop_price, "target_price": target_price,
                    "sleeve": sleeve, "expert": expert,
                    "client_order_id": cid,
                    "status": ("WOULD_PLACE_BRACKET (dry-run, no order submitted)"
                               if target_price is not None else
                               "WOULD_PLACE_OTOSTOP (dry-run, entry+stop only, no TP leg)")}
        from alpaca.trading.requests import (MarketOrderRequest,
                                            TakeProfitRequest, StopLossRequest)
        from alpaca.trading.enums import OrderSide, TimeInForce, OrderClass
        # 2026-11-27 (owner-directed): the engine name rides in the
        # client_order_id (muse1-<date>-<symbol>-<expert>-<hash>) so
        # per-engine P&L can be audited from the broker's own records.
        cid = client_order_id or (
            f"muse1-{date.today().isoformat()}-{symbol}-{expert}-"
            f"{uuid.uuid4().hex[:8]}")
        if target_price is None:
            # 2026-11-30 FIX (owner-directed): this branch previously
            # used OrderClass.SIMPLE with a stop_loss leg — Alpaca
            # silently DROPS stop_loss legs on SIMPLE orders, so every
            # no-target entry (the faithful scalpers: crabel_idnr4,
            # williams_vbo, bollinger_squeeze) filled with NO stop on
            # the broker (TSLA/MSFT/GOOGL, 2026-11-30). OTO is the
            # class that actually carries an entry + stop-only leg.
            req = MarketOrderRequest(
                symbol=symbol, qty=int(qty),
                side=OrderSide.BUY if side == 1 else OrderSide.SELL,
                time_in_force=TimeInForce.DAY if tif == "DAY" else TimeInForce.GTC,
                order_class=OrderClass.OTO,
                stop_loss=StopLossRequest(stop_price=stop_price),
                client_order_id=cid)
        else:
            req = MarketOrderRequest(
                symbol=symbol, qty=int(qty),
                side=OrderSide.BUY if side == 1 else OrderSide.SELL,
                time_in_force=TimeInForce.DAY if tif == "DAY" else TimeInForce.GTC,
                order_class=OrderClass.BRACKET,
                take_profit=TakeProfitRequest(limit_price=target_price),
                stop_loss=StopLossRequest(stop_price=stop_price),
                client_order_id=cid)
        try:
            order = _retry(lambda: self.client.submit_order(req),
                           "submit_order(bracket)", tries=2)
        except Exception as e:  # noqa: BLE001 - verified below, then re-raised
            existing = None
            try:
                existing = self.client.get_order_by_client_id(cid)
            except Exception:
                existing = None
            if existing is not None:
                return {"symbol": symbol, "side": side, "qty": qty,
                        "stop_price": stop_price, "target_price": target_price,
                        "sleeve": sleeve, "expert": expert,
                        "client_order_id": cid,
                        "status": "SUBMITTED_PAPER (verified after error)",
                        "order_id": str(existing.id),
                        "verified_after_error": True}
            raise RuntimeError(
                f"bracket submit failed and no order found for {cid}: {e}")
        legs = getattr(order, "legs", None) or []
        stop_id = target_id = None
        for leg in legs:
            leg_type = str(getattr(leg, "order_type", "")).lower()
            if "stop" in leg_type:
                stop_id = str(leg.id)
            elif "limit" in leg_type:
                target_id = str(leg.id)
        return {"symbol": symbol, "side": side, "qty": qty,
                "stop_price": stop_price, "target_price": target_price,
                "sleeve": sleeve, "expert": expert, "client_order_id": cid,
                "status": "SUBMITTED_PAPER", "order_id": str(order.id),
                "stop_order_id": stop_id, "target_order_id": target_id}

    def replace_stop(self, order_id, new_stop_price):
        """Move a stop leg to a new price (breakeven / trail). Returns
        (ok, info). The caller falls back to cancel + new stop on failure."""
        from alpaca.trading.requests import ReplaceOrderRequest
        try:
            replaced = _retry(
                lambda: self.client.replace_order_by_id(
                    order_id, ReplaceOrderRequest(stop_price=round(float(new_stop_price), 2))),
                f"replace_order({order_id})", tries=2)
            return True, str(replaced.id)
        except Exception as e:  # noqa: BLE001 - caller falls back
            return False, str(e)

    def cancel_order(self, order_id, max_wait_s=45):
        """Cancel and verify the order is actually cancelled.
        2026-11-09 15:50 flatten: the old check polled 3x at 1s and
        Alpaca's cancels sit in a pending state longer than that, so
        the flatten aborted on three live positions. Poll up to
        max_wait_s (default 45s) and treat any terminal status
        (CANCELED / REPLACED / EXPIRED) as confirmed — a superseded id
        has no live order under it. FILLED is not terminal here: a
        filled leg may mean the position already closed, so the caller
        must abort the close rather than proceed."""
        try:
            _retry(lambda: self.client.cancel_order_by_id(order_id),
                   f"cancel_order({order_id})", tries=2)
        except Exception as e:  # noqa: BLE001 - verified below
            pass
        for _ in range(max(int(max_wait_s), 1)):
            try:
                o = self.client.get_order_by_id(order_id)
                status = _norm_status(getattr(o, "status", ""))
                if status in _TERMINAL_ORDER_STATUSES:
                    return True, f"terminal ({status.lower()})"
            except Exception:
                return True, "order no longer found (assumed canceled)"
            time.sleep(1)
        return False, f"cancel not confirmed after {max_wait_s}s"

    def close_market(self, symbol, qty, order_side):
        """Close a position with a market order (legs must be cancelled
        first by the caller). Verifies by client_order_id on error."""
        from alpaca.trading.requests import MarketOrderRequest
        from alpaca.trading.enums import OrderSide, TimeInForce
        cid = (f"muse1-{date.today().isoformat()}-{symbol}-close-"
               f"{uuid.uuid4().hex[:8]}")
        req = MarketOrderRequest(
            symbol=symbol, qty=int(qty),
            side=OrderSide.BUY if order_side == 1 else OrderSide.SELL,
            time_in_force=TimeInForce.DAY, client_order_id=cid)
        try:
            order = _retry(lambda: self.client.submit_order(req),
                           "submit_order(close)", tries=2)
        except Exception as e:  # noqa: BLE001 - verified below
            try:
                existing = self.client.get_order_by_client_id(cid)
                if existing is not None:
                    return {"symbol": symbol, "qty": qty, "side": order_side,
                            "status": "SUBMITTED_PAPER (verified after error)",
                            "order_id": str(existing.id),
                            "client_order_id": cid}
            except Exception:
                pass
            raise RuntimeError(f"close order failed and not found for {cid}: {e}")
        return {"symbol": symbol, "qty": qty, "side": order_side,
                "status": "SUBMITTED_PAPER", "order_id": str(order.id),
                "client_order_id": cid}

# ---------------------------------------------------------------- SPY filter
# Owner rule 2026-11-05: if the S&P 500 is up, trade longs only;
# if it is down, trade shorts only.
# vs_open: SPY last close vs today's open.
#   For 5-min bars: today's session bars only (the first bar of the day
#   is the open — NOT bars[0] of a multi-day fetch). For daily bars:
#   the last COMPLETED daily bar's open vs close.
# sma20_regime: previous daily close vs rising/falling SMA20 (daily bars
#   only; falls back to vs_open on 5-min bars).

def _today_bars(bars, timeframe):
    if timeframe != "5min":
        return bars
    today = datetime.now(ET).date()
    tb = [b for b in bars
          if b.get("t") is not None
          and b["t"].astimezone(ET).date() == today]
    # No bars today yet (pre-market / data not arrived): return [] so
    # spy_side reads 0 (both sides) and spy_flat_pct reads None.
    # The old fallback returned the WHOLE window, so spy_side compared
    # the last close to the open 20 days ago and read a garbage side
    # (e.g. short_only, flat_pct 3.9%) before the open — caught in the
    # 2026-11-09 pre-market dry run. Never fall back to old bars.
    return tb

def spy_side(spy_bars, mode="vs_open", timeframe="5min"):
    if not spy_bars or len(spy_bars) < 2:
        return 0
    if mode == "sma20_regime":
        closes = [b["c"] for b in spy_bars]
        if len(closes) < 22:
            return spy_side(spy_bars, "vs_open", timeframe)
        sma20 = sum(closes[-20:]) / 20
        sma20_prev = sum(closes[-21:-1]) / 20
        prev_close = closes[-2]
        if prev_close > sma20 and sma20 > sma20_prev:
            return 1
        if prev_close < sma20 and sma20 < sma20_prev:
            return -1
        return 0
    # vs_open (default)
    bars = _today_bars(spy_bars, timeframe)
    if len(bars) < 2:
        return 0
    if timeframe == "daily":
        # Daily bars: the last COMPLETED bar's own open vs close
        # (yesterday's day direction). bars[0] is the open ~90 days
        # ago — using it here made swing read short_only while SPY
        # was up (fixed 2026-11-06).
        o = float(bars[-1]["o"])
    else:
        # 5-min bars: _today_bars already cut to today, so bars[0]
        # is today's open and bars[-1] is the latest bar. (The first
        # version of this fix wrongly used bars[-1]["o"] here too,
        # measuring only the last 5 minutes — caught by the monitor
        # 2026-11-06 before any push.)
        o = float(bars[0]["o"])
    c = float(bars[-1]["c"])
    if c > o:
        return 1
    if c < o:
        return -1
    return 0

def spy_flat_pct(spy_bars, timeframe="5min"):
    """|last close - today's open| / open, in percent. None if no bars."""
    if not spy_bars or len(spy_bars) < 2:
        return None
    bars = _today_bars(spy_bars, timeframe)
    if len(bars) < 2:
        return None
    if timeframe == "daily":
        # Same fix as spy_side: daily uses the last bar's own open,
        # not the open ~90 days ago (which inflated flat_pct and
        # mis-set the side).
        o = float(bars[-1]["o"])
    else:
        # 5-min bars: today's open is bars[0]["o"] (see spy_side).
        o = float(bars[0]["o"])
    c = float(bars[-1]["c"])
    return abs(c - o) / o * 100.0 if o else None

def spy_day_return_pct(spy_bars, timeframe="5min"):
    """SIGNED SPY day return in percent: (last completed close -
    today's session open) / open x 100 — the signed sibling of
    spy_flat_pct, on the same vs_open machinery (5-min bars:
    _today_bars cut to today, bars[0] is the session open; daily
    bars: the last completed bar's own open vs close). None when
    the bars are unusable (missing, fewer than 2 of today's bars,
    a zero open, garbled values) — callers must fail open on None.
    Built 2026-12-02 for the SPY-FLIP EXIT (SPY_FLIP_EXIT_SPEC.md).
    Pure: no I/O, so the rule is unit-testable without a broker."""
    if not spy_bars or len(spy_bars) < 2:
        return None
    bars = _today_bars(spy_bars, timeframe)
    if len(bars) < 2:
        return None
    try:
        if timeframe == "daily":
            o = float(bars[-1]["o"])
        else:
            o = float(bars[0]["o"])
        c = float(bars[-1]["c"])
    except (KeyError, TypeError, ValueError):
        return None
    if not o:
        return None
    return (c - o) / o * 100.0

def spy_flip_exit_triggered(side, spy_day_pct, band_pct=0.15):
    """SPY-FLIP EXIT trigger (OWNER OVERRIDE 2026-12-02;
    SPY_FLIP_EXIT_SPEC.md): True when SPY's day return has flipped
    against a position past the band — a LONG closes when the SPY
    day return is <= -band_pct, a SHORT when it is >= +band_pct.
    The band edge is INCLUSIVE (exactly +/-band_pct triggers).
    A None / garbled SPY read or band fails OPEN (False — never
    close on a bad read). Pure: no I/O."""
    try:
        pct = float(spy_day_pct)
        band = float(band_pct)
        s = int(side)
    except (TypeError, ValueError):
        return False
    if band < 0:
        return False
    if s == 1:
        return pct <= -band
    if s == -1:
        return pct >= band
    return False

# ----------------------------------------------------------------
# REGIME BRAIN — live integration glue (Phase 2, OWNER OVERRIDE
# 2026-12-09; REGIME_BRAIN_SPEC.md). The brain itself is the pure
# state machine in regime_brain.py; everything below is I/O and
# veto mapping. RESTRICT-ONLY and FAIL-OPEN throughout: a posture
# can only narrow what the static config/filters already allow,
# and any failure anywhere in this section degrades to "no brain
# opinion" (posture None) with a loud note — never to a block.

# Engines exempt from the brain's SIDE and ENGINE-token narrowing
# (they still obey entries_allowed and, except pairs, the sleeve
# narrowing): orb5's frozen spec (2026-11-21) is market-neutral by
# construction and already exempt from the SPY/QQQ side checks;
# pairs is two-sided by construction (one leg each way) and is
# likewise exempt from the side checks (DESIGN REPAIR 2026-11-29).
# pairs is also exempt from the SLEEVE narrowing: it is the
# bot's flat-day swing design (it fires only when SPY is flat),
# so RANGE's "swing off" must not kill it — the exact bug the
# 2026-11-29 repair fixed for the spy_filter flat gate.
_RB_SIDE_ENGINE_EXEMPT = ("orb5", "pairs")
_RB_SLEEVE_EXEMPT = ("pairs",)


def _regime_brain_fresh_live_state(day):
    """A blank live-brain memory for a new day (same shape as the
    shadow runner's, in the brain's OWN live state file)."""
    return {
        "date": day.isoformat(),
        "state": None,
        "state_since": None,
        "posture": None,
        "switches_today": 0,
        "candidate": None,
        "candidate_count": 0,
        "disagree_streak": 0,
        "whipsaw_locked": False,
        "last_evaluated_bar_end": None,
        "evaluations": 0,
        # Amendment 2026-12-10: highest band-cross count seen
        # today (see the cumulative-count note in
        # regime_brain_evaluate_live).
        "band_crosses_max_today": 0,
    }


def _regime_brain_load_live_state(day):
    """Read the live brain state file; a missing/corrupt file or a
    stale date yields a fresh state for `day`. Never raises."""
    try:
        if REGIME_BRAIN_LIVE_STATE_FILE.exists():
            data = json.loads(
                REGIME_BRAIN_LIVE_STATE_FILE.read_text())
            if isinstance(data, dict) \
                    and data.get("date") == day.isoformat():
                fresh = _regime_brain_fresh_live_state(day)
                fresh.update(data)
                return fresh
    except Exception:  # noqa: BLE001 - corrupt state = fresh start
        pass
    return _regime_brain_fresh_live_state(day)


def _regime_brain_save_live_state(mem):
    """Atomic save of the live brain state (save_state pattern)."""
    tmp = REGIME_BRAIN_LIVE_STATE_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(mem, indent=1, sort_keys=True))
    os.replace(tmp, REGIME_BRAIN_LIVE_STATE_FILE)


def _regime_brain_parse_iso(s):
    """ISO timestamp -> aware datetime, or None. Never raises."""
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(str(s))
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ET)
    return dt


def regime_brain_veto(posture, expert, sleeve, side, range_experts):
    """Map a brain posture to an entry veto. Pure.

    Returns (blocked, reason). posture None (brain disabled,
    unavailable, or failed open) NEVER blocks. side is the signal
    side int (+1 long / -1 short); range_experts is the config
    spy_filter.range_experts set — the bot's existing taxonomy:
    an expert in range_experts is a range expert, every other
    expert is trend/breakout (the same binary the SPY flat gate
    uses). The engine-token mapping follows it: posture token
    "range_experts" admits only range experts; "trend_engines"
    admits only non-range experts; "none" admits nothing.
    Exemptions per _RB_SIDE_ENGINE_EXEMPT / _RB_SLEEVE_EXEMPT.
    """
    if not posture:
        return False, ""
    state = posture.get("_state", "regime")
    if not posture.get("entries_allowed", True):
        return True, (f"regime_brain {state}: no new entries "
                      f"(posture lock)")
    if sleeve not in (posture.get("allowed_sleeves") or []) \
            and expert not in _RB_SLEEVE_EXEMPT:
        return True, (f"regime_brain {state}: {sleeve} entries "
                      f"off in this posture")
    if expert in _RB_SIDE_ENGINE_EXEMPT:
        return False, ""
    side_word = "long" if int(side) == 1 else "short"
    if side_word not in (posture.get("allowed_sides") or []):
        return True, (f"regime_brain {state} blocks {side_word}")
    token = posture.get("allowed_engines")
    is_range = expert in (range_experts or set())
    if token == "none":
        return True, (f"regime_brain {state}: no engines allowed "
                      f"in this posture")
    if token == "range_experts" and not is_range:
        return True, (f"regime_brain {state}: range experts only "
                      f"({expert} is trend/breakout)")
    if token == "trend_engines" and is_range:
        return True, (f"regime_brain {state}: trend engines only "
                      f"({expert} is a range expert)")
    return False, ""


def _dispatcher_log(record):
    """Append one record to dispatcher_decisions.jsonl. Never
    raises — decision logging must never block or crash a run."""
    try:
        rec = {"ts": datetime.now(ET).isoformat(), **record}
        with open(DISPATCHER_LOG_FILE, "a") as f:
            f.write(json.dumps(rec, default=str) + "\n")
    except Exception:  # noqa: BLE001 - logging never blocks trading
        pass


def _counterfactual_log(record):
    """Append one record to dispatcher_counterfactual.jsonl —
    the counterfactual log for signals the dispatcher did NOT
    deploy (Claude review point 6, owner-approved 2026-12-10).
    Design: ONLY non-deployments are recorded here (deployed
    signals live in the normal trade/decision records). Never
    raises — logging must never block or crash a run."""
    try:
        rec = {"ts": datetime.now(ET).isoformat(), **record}
        with open(DISPATCHER_COUNTERFACTUAL_FILE, "a") as f:
            f.write(json.dumps(rec, default=str) + "\n")
    except Exception:  # noqa: BLE001 - logging never blocks trading
        pass


def dispatcher_veto(cfg, posture, expert, sleeve, side,
                    range_experts, live_experts=None):
    """Dispatcher selection + brain posture veto. Pure-ish (the
    only side effect is the decision log append on a block).

    Returns (blocked, reason) with the same contract as
    regime_brain_veto. Layers, in order:
      1. Dispatcher disabled / unavailable / no brain state ->
         the plain regime_brain_veto result (today's behavior,
         which never blocks on a None posture). FAIL-OPEN.
      2. Dispatcher enabled + state known: the expert must be
         in the state's deployed set (config dispatcher
         .state_map, rollout-restricted) or the entry is
         blocked with a "dispatcher ..." reason and logged.
      3. A deployed expert still passes through
         regime_brain_veto — the posture's sleeve / side /
         engine-token narrowing is unchanged.
    """
    disp_cfg = (cfg or {}).get("dispatcher", {}) or {}
    if not disp_cfg.get("enabled", False) or not DISPATCHER_AVAILABLE \
            or not posture or not live_experts:
        return regime_brain_veto(posture, expert, sleeve, side,
                                 range_experts)
    state = posture.get("_state")
    deployed, reason = _dispatcher.decide(
        state, expert, disp_cfg, live_experts or set())
    if not deployed:
        _dispatcher_log({
            "bot": "muse1", "event": "not_deployed",
            "state": state, "expert": expert, "sleeve": sleeve,
            "side": int(side), "reason": reason})
        _counterfactual_log({
            "bot": "muse1", "event": "not_deployed",
            "state": state, "expert": expert, "sleeve": sleeve,
            "side": int(side), "reason": reason, "price": None})
        return True, reason
    return regime_brain_veto(posture, expert, sleeve, side,
                             range_experts)


def _rb_parse_hhmm(value):
    """'HH:MM' -> minutes since midnight, or None. Never raises."""
    if not isinstance(value, str) or ":" not in value:
        return None
    try:
        hh, mm = value.split(":", 1)
        hh, mm = int(hh), int(mm)
    except ValueError:
        return None
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        return None
    return hh * 60 + mm


def _rb_fast_window_end_minutes(rb_cfg):
    """Fast-morning window end (minutes since midnight ET) from
    config regime_brain.fast_window_end, or None when the fast
    window is not explicitly configured / is unparsable — a
    missing flag means NO fast window (the legacy 15-min
    cadence), so older configs behave exactly as before.
    Amendment 2026-12-10 (owner order, REGIME_BRAIN_SPEC.md)."""
    return _rb_parse_hhmm((rb_cfg or {}).get("fast_window_end"))


def _rb_bucket_minutes(now_et, rb_cfg):
    """Active brain bar size for this run: fast_bar_minutes
    (deployed: 5) while the ET time is inside the fast-morning
    window (strictly before fast_window_end), else the
    frozen-spec 15. Anything unconfigured, unparsable or
    invalid degrades to 15 (the frozen cadence)."""
    end = _rb_fast_window_end_minutes(rb_cfg)
    if end is None:
        return 15
    if now_et.hour * 60 + now_et.minute >= end:
        return 15
    try:
        fast = int((rb_cfg or {}).get("fast_bar_minutes", 15))
    except (TypeError, ValueError):
        return 15
    return fast if fast in (5, 15) else 15


def _rb_is_evaluation_run(now_et, rb_cfg):
    """A run evaluates the brain when it lands on a completed
    15-min boundary (the original cadence) OR at any time inside
    the fast-morning window (Amendment 2026-12-10), where runs
    arrive on the bot's 5-min cadence. The once-per-bar guard in
    regime_brain_evaluate_live still caps evaluations at one per
    completed bar, at either granularity."""
    if now_et.minute % 15 == 0:
        return True
    return _rb_bucket_minutes(now_et, rb_cfg) != 15


def _rb_aggregate_bucket(bars5, day, bucket_minutes):
    """Aggregate one day's completed 5-min bars into bars of
    `bucket_minutes`. Pure. 15 delegates to the shadow runner's
    frozen aggregate_15m (identical math; the shadow module is
    untouched and stays the 15-min control); 5 means each
    completed 5-min bar IS a completed bucket — the bot's fetch
    drops the still-open 5-min bar. Returns bar dicts
    {t, o, h, l, c, v}, oldest first, t = bucket start (ET)."""
    if bucket_minutes == 15:
        return _rb_aggregate_15m(bars5, day)
    out = []
    for b in sorted(bars5 or [], key=lambda x: x["t"]):
        t = b["t"].astimezone(ET)
        if t.date() != day:
            continue
        out.append({"t": t.replace(second=0, microsecond=0),
                    "o": float(b["o"]), "h": float(b["h"]),
                    "l": float(b["l"]), "c": float(b["c"]),
                    "v": float(b["v"])})
    return out


def regime_brain_evaluate_live(cfg, broker, use_real, dry_run,
                               now_et, notes):
    """Advance (or reuse) the live regime brain for this run.

    Returns (posture, prefetch): posture is the posture dict for
    the current brain state with the state name stamped in
    posture["_state"], or None when the brain has no opinion
    (disabled, unavailable, synthetic data, or failed open) —
    None always means "static config, exactly as before".
    prefetch is the boundary run's 5-min bars dict {symbol: bars}
    so the entry scan can reuse the fetch instead of repeating a
    full-universe fetch; None on off-boundary runs.

    Evaluation runs (Amendment 2026-12-10, owner order) are:
    runs landing on a completed 15-min boundary (ET minute
    :00/:15/:30/:45 — the spy_flip_exit cadence convention) at
    any time of day, PLUS every run inside the fast-morning
    window (config regime_brain.fast_window_end, deployed
    11:00 ET), where the brain evaluates the newest completed
    5-MINUTE bar. An evaluation run evaluates at most once per
    completed bar (the last_evaluated_bar_end guard, at either
    granularity) and persists memory to
    regime_brain_live_state.json (dry runs evaluate in memory
    only and never persist). Non-evaluation runs reuse the
    persisted posture. NEVER raises: any exception or unusable
    SPY bars -> loud note + fail-open.
    """
    try:
        rb_cfg = cfg.get("regime_brain", {}) or {}
        if not rb_cfg.get("enabled", False) \
                or not REGIME_BRAIN_AVAILABLE or not use_real:
            return None, None
        today = now_et.date()
        mem = _regime_brain_load_live_state(today)
        stored = mem.get("posture")
        if not _rb_is_evaluation_run(now_et, rb_cfg):
            return stored, None
        bucket_minutes = _rb_bucket_minutes(now_et, rb_cfg)

        # --- evaluation run: one batched 5-min fetch serves the
        # brain AND is handed to the entry scan as a prefetch.
        etf_map = (cfg.get("sector_filter", {}) or {}).get(
            "etf_map", {}) or {}
        etfs = sorted({e for e in etf_map.values() if e})
        tradeables = tradeable_symbols(cfg)
        symbols = sorted({"SPY", "QQQ"} | set(etfs)
                         | set(tradeables))
        bars_map, _src = fetch_bars_multi(symbols, "5min", broker,
                                          use_real, cfg)
        # All inputs are computed off the ACTIVE bucket size:
        # day return / VWAP / slope / range / sector breadth /
        # watchlist breadth are bucket-agnostic in
        # _rb_compute_inputs, and band crosses are counted at
        # the active granularity (see the cumulative note below).
        agg = {s: _rb_aggregate_bucket(bars_map.get(s, []), today,
                                       bucket_minutes)
               for s in symbols}
        spy_bars = agg.get("SPY", [])
        if not spy_bars:
            notes.append(
                "regime_brain: no usable SPY bars — evaluation "
                "failed, failing open (static config this run)")
            return stored, bars_map
        bar_end = spy_bars[-1]["t"] + timedelta(
            minutes=bucket_minutes)
        prev_end = _regime_brain_parse_iso(
            mem.get("last_evaluated_bar_end"))
        if prev_end is not None and bar_end <= prev_end:
            return stored, bars_map  # this bar already evaluated

        inputs = _rb_compute_inputs(
            spy_bars, agg.get("QQQ", []),
            {e: agg.get(e, []) for e in etfs},
            {s: agg.get(s, []) for s in tradeables})
        # Band crosses are counted at the ACTIVE bucket
        # granularity over the whole session so far — the daily
        # count is cumulative for the day, never just since the
        # cadence switch. After the fast window ends, the
        # coarser 15-min recount can only MISS intra-bucket
        # crossings the 5-min count already saw, so the live
        # memory keeps the day's maximum and the brain always
        # sees the cumulative count.
        crosses = max(int(inputs.get("band_crosses_today") or 0),
                      int(mem.get("band_crosses_max_today") or 0))
        inputs["band_crosses_today"] = crosses
        state_since = _regime_brain_parse_iso(
            mem.get("state_since"))
        dwell = ((bar_end - state_since).total_seconds() / 60.0
                 if state_since is not None else 0.0)
        inp = dict(inputs)
        inp.update({
            "eval_time": bar_end.strftime("%H:%M"),
            "state": mem.get("state"),
            "dwell_minutes": dwell,
            "switches_today": mem.get("switches_today", 0),
            "candidate": mem.get("candidate"),
            "candidate_count": mem.get("candidate_count", 0),
            "disagree_streak": mem.get("disagree_streak", 0),
            "whipsaw_locked": mem.get("whipsaw_locked", False),
        })
        state, posture, new_mem = _regime_brain.evaluate(inp)
        if new_mem.get("raw_candidate") is None:
            notes.append(
                "regime_brain: SPY day return unusable — "
                "evaluation failed, failing open (prior posture "
                "kept)")
        if state != mem.get("state") \
                or mem.get("state_since") is None:
            mem["state_since"] = bar_end.isoformat()
        mem.update({
            "state": state,
            "posture": {**posture, "_state": state},
            "switches_today": new_mem["switches_today"],
            "candidate": new_mem["candidate"],
            "candidate_count": new_mem["candidate_count"],
            "disagree_streak": new_mem["disagree_streak"],
            "whipsaw_locked": new_mem["whipsaw_locked"],
            "band_crosses_max_today": crosses,
            "last_evaluated_bar_end": bar_end.isoformat(),
            "evaluations": int(mem.get("evaluations", 0)) + 1,
        })
        if not dry_run:
            _regime_brain_save_live_state(mem)
        _sec = inputs.get("sector_breadth_up_frac")
        _wl = inputs.get("watchlist_breadth_up_frac")
        _sec_s = f"{_sec:.2f}" if _sec is not None else "n/a"
        _wl_s = f"{_wl:.2f}" if _wl is not None else "n/a"
        notes.append(
            f"regime_brain: state={state} "
            f"entries={'on' if posture['entries_allowed'] else 'OFF'} "
            f"sleeves={','.join(posture['allowed_sleeves']) or '-'} "
            f"sides={','.join(posture['allowed_sides']) or '-'} "
            f"engines={posture['allowed_engines']} "
            f"flip={'armed' if posture['flip_armed'] else 'disarmed'} "
            f"SPY day {inputs['spy_day_pct']:+.2f}% "
            f"sector breadth {_sec_s} "
            f"watchlist breadth {_wl_s} "
            f"band crosses {inputs['band_crosses_today']} "
            f"switches {new_mem['switches_today']} "
            f"bar {bucket_minutes}m")
        return mem["posture"], bars_map
    except Exception as e:  # noqa: BLE001 - fail-open, never crash
        notes.append(
            f"regime_brain: evaluation failed, failing open ({e}) "
            f"— static config this run")
        return None, None


def pairs_stopout_cooldown_skip(cfg, state, symbol, today_iso, notes):
    """PAIRS STOP-OUT COOLDOWN gate (OWNER REPAIR 2026-12-03,
    "Repair the losses"): True when a NEW pairs entry in `symbol`
    must be skipped because a pairs leg in that symbol was closed
    by its broker stop earlier in THIS session. Day 18 evidence:
    the NFLX pairs leg stopped out at the 09:45 run on 2026-12-03
    (-$211.80, the whole day's loss) and the pairs engine re-entered
    NFLX long at the 15:55 run the same evening. The cooldown is
    recorded by reconcile_state in state["pairs_stopout_cooldown"]
    ({symbol: session-date-iso}) at the moment a pairs stop fill is
    reconciled; it binds only while the stored date equals today's
    session date, so the name is eligible again next session.
    ENTRY LAYER ONLY — stops, targets, sizing and caps untouched,
    and no other engine is affected. Undo: config
    pairs_stopout_cooldown.enabled: false (a missing block defaults
    to enabled, so the repair cannot silently vanish). FAILS OPEN:
    unreadable / corrupt cooldown state logs loudly and returns
    False (the entry proceeds), per house style."""
    pc_cfg = cfg.get("pairs_stopout_cooldown", {}) or {}
    if not pc_cfg.get("enabled", True):
        return False
    try:
        cd = state.get("pairs_stopout_cooldown")
        if cd is None:
            return False
        if not isinstance(cd, dict):
            raise ValueError(
                f"pairs_stopout_cooldown is {type(cd).__name__}, "
                f"not a dict")
        return cd.get(symbol) == today_iso
    except Exception as e:  # noqa: BLE001 - fail-open, noted loudly
        notes.append(
            f"PAIRS STOP-OUT COOLDOWN FAIL-OPEN: cooldown state "
            f"unreadable ({e}) — {symbol} pairs entry allowed "
            f"(owner repair 2026-12-03)")
        return False

def _effective_filter(symbol, cohort, spy, spy_flat, alt, alt_flat,
                      alt_active=True):
    """Governing index filter for one symbol (owner-directed
    2026-11-18, nasdaq_filter). Symbols in the Nasdaq cohort follow
    the alternate index read (QQQ: `alt` side, `alt_flat` flat state);
    every other symbol follows SPY (`spy`, `spy_flat`). Returns
    (side, flat_mode, source_name) — source_name is "QQQ" for cohort
    symbols and "SPY" otherwise, so skip reasons can name the index
    that actually governed the decision. When alt_active is False
    (nasdaq_filter disabled, or QQQ bars unusable this run) EVERY
    symbol routes to the SPY values with source "SPY": the cohort
    falls back to SPY for that run."""
    if alt_active and symbol in (cohort or set()):
        return alt, alt_flat, "QQQ"
    return spy, spy_flat, "SPY"

def _sector_dir_word(side):
    return "up" if side == 1 else "down" if side == -1 else "flat"

def sector_states_from_bars(cfg, bars_by_etf, timeframe="5min"):
    """Per-ETF direction states for the sector match filter
    (owner-directed 2026-11-19). For every ETF named in the
    sector_filter etf_map, compute the vs_open side and the flat
    state from today's bars with the SAME math as the SPY/QQQ
    filters (spy_side / spy_flat_pct) and the sector block's own
    flat threshold. Returns (states, any_usable): states maps
    ETF -> {"side", "flat", "flat_pct", "usable"}; an ETF whose
    bars are unusable (flat_pct None) is marked usable=False.
    any_usable is False when NO ETF produced a read — the caller
    then fails the whole check open for the run (Nasdaq-filter
    precedent)."""
    sf = (cfg or {}).get("sector_filter", {}) or {}
    etf_map = sf.get("etf_map", {}) or {}
    try:
        threshold = float(sf.get("flat_threshold_pct", 0.15))
    except (TypeError, ValueError):
        threshold = 0.15
    states = {}
    any_usable = False
    for etf in sorted({e for e in etf_map.values() if e}):
        bars = (bars_by_etf or {}).get(etf, []) or []
        pct = spy_flat_pct(bars, timeframe)
        if pct is None:
            states[etf] = {"side": 0, "flat": False,
                           "flat_pct": None, "usable": False}
            continue
        any_usable = True
        states[etf] = {"side": spy_side(bars, "vs_open", timeframe),
                       "flat": pct < threshold,
                       "flat_pct": pct, "usable": True}
    return states, any_usable

def sector_match_decision(cfg, expert, sleeve, symbol, side,
                          eff_side, eff_flat, eff_src,
                          sector_states, sectors):
    """Sector match filter (owner-directed 2026-11-19; owner's rule:
    "if the sector and spy match then trade"). For the six trend
    engines in the day/scalp sleeves ONLY: a trade may proceed only
    when the stock's sector ETF direction (vs open, same flat band
    as the SPY/QQQ filters) is the SAME non-flat side as the
    effective index direction — SPY, or QQQ for the Nasdaq cohort;
    the caller passes the _effective_filter result — and the
    trade's side equals it. Returns (blocked, reason):
      - sector FLAT while the index is directional -> blocked,
      - sector side != index side -> blocked (mismatch),
      - trade side != sector side -> blocked (mismatch).
    Everything else fails OPEN (returns (False, None)): filter
    disabled or mode not "match", engine/sleeve out of scope, the
    index itself flat or neutral (range-mode behavior governs
    there — the check adds nothing), sector_states None (no usable
    sector bars this run; the caller logs the loud note), the
    symbol's sector has no ETF mapping, or that ETF's bars were
    unusable (both noted loudly by the caller)."""
    sf = (cfg or {}).get("sector_filter", {}) or {}
    if not sf.get("enabled", False):
        return False, None
    if sf.get("mode", "match") != "match":
        return False, None
    if sleeve not in (sf.get("sleeves", []) or []):
        return False, None
    if expert not in (sf.get("engines", []) or []):
        return False, None
    if sector_states is None:
        return False, None
    if eff_flat or not eff_side:
        return False, None
    label = (sectors or {}).get(symbol)
    etf = ((sf.get("etf_map", {}) or {}).get(label) if label else None)
    if not etf:
        return False, None
    st = sector_states.get(etf)
    if not st or not st.get("usable"):
        return False, None
    if st.get("flat"):
        return True, (f"sector_filter: {etf} flat, {eff_src} "
                      f"{_sector_dir_word(eff_side)} — no match")
    if st.get("side") != eff_side:
        return True, (f"sector_filter: {etf} "
                      f"{_sector_dir_word(st.get('side'))}, {eff_src} "
                      f"{_sector_dir_word(eff_side)} — mismatch")
    if side != st.get("side"):
        return True, (f"sector_filter: {etf} "
                      f"{_sector_dir_word(st.get('side'))}, trade "
                      f"{'long' if side == 1 else 'short'} — mismatch")
    return False, None

def trend_day_room_multiplier(cfg, expert, side, spy, flat_mode):
    """Stop-distance multiplier for the trend-day room rule
    (owner-directed 2026-11-17, untested, forward-judged — see
    config.yaml `trend_day_room`). Returns the configured multiplier
    only when ALL of these hold:
      - trend_day_room.enabled is true in config,
      - today is a confirmed SPY trend day per the EXISTING spy_filter
        computation: the caller passes the run's own `spy` (+1/-1/0
        from spy_side) and `flat_mode` (SPY inside the ±0.15% flat
        band), so there is no second regime detector — a confirmed
        trend is spy != 0 and not flat_mode,
      - the engine is listed in trend_day_room.engines,
      - the trade direction matches the trend (side == spy).
    Anything else — flat day, no trend read, unlisted engine,
    counter-direction, disabled or garbled config — returns 1.0:
    the rule fails OFF, never on."""
    tdr = (cfg or {}).get("trend_day_room", {}) or {}
    if not tdr.get("enabled", False):
        return 1.0
    if flat_mode or not spy:
        return 1.0
    if side != spy:
        return 1.0
    if expert not in (tdr.get("engines", []) or []):
        return 1.0
    try:
        mult = float(tdr.get("multiplier", 1.0))
    except (TypeError, ValueError):
        return 1.0
    return mult if mult > 0 else 1.0

def lien_stop_floor_distance(cfg, expert, daily_atr):
    """Minimum stop distance for the lien_zeros stop floor
    (owner-directed 2026-11-30 — see config.yaml
    `lien_zeros_stop_floor`). The Lien Double Zeros design stop is
    0.75 x the 5-min ATR, measured 2026-11-30 at a median 0.088 x
    DAILY ATR — inside one bar's noise. Returns atr_mult x the daily
    ATR(14) (through the prior close) when the rule is enabled, the
    engine is listed, and the ATR is usable; otherwise None — no
    floor, the rule fails OFF, never on. Mirrors the 0.25 x ATR floor
    the owner approved for velez_pbs on 2026-11-26, referenced to the
    daily ATR instead of the bar ATR."""
    f = (cfg or {}).get("lien_zeros_stop_floor", {}) or {}
    if not f.get("enabled", False):
        return None
    if expert not in (f.get("engines", []) or []):
        return None
    if not daily_atr or daily_atr <= 0:
        return None
    try:
        mult = float(f.get("atr_mult", 0.25))
    except (TypeError, ValueError):
        return None
    return mult * daily_atr if mult > 0 else None

def bad_day_form_multiplier(cfg, expert, day_closes):
    """Risk-dollar multiplier for the bad-day throttle / hot-streak
    boost (owner-directed 2026-11-17, untested, forward-judged — see
    config.yaml `bad_day_throttle`). Judged per engine on THAT engine's
    closes so far today: `day_closes` is state's recorded close list
    ({expert, symbol, pnl}, in the order reconcile_state recorded
    them). A loss is a close with pnl < 0; a win is pnl > 0; a close
    with pnl >= 0 resets the consecutive-loss streak and a close with
    pnl <= 0 resets the consecutive-win streak.

    Returns (mult, side, tier): side is "throttle", "boost", or None
    (tier 0, mult 1.0 when nothing applies).
      - throttle tier 2: 3+ of the engine's last 5 closes are losses
      - throttle tier 1: the last 2 closes are both losses
      - boost tier 2:    3+ of the engine's last 5 closes are wins
      - boost tier 1:    the last 2 closes are both wins
    Throttle is evaluated first and supersedes the boost whenever ANY
    throttle tier qualifies (closes W W W L L are throttle tier 1,
    not a boost); tier 2 supersedes tier 1 on the same side. Rolling
    evaluation — the window math alone decides, nothing latches.
    Missing/garbled config, missing or garbled close history for this
    engine, or a garbled tier multiplier returns (1.0, None, 0):
    the rule fails OFF, never on."""
    try:
        bdt = (cfg or {}).get("bad_day_throttle", {}) or {}
        if not bdt.get("enabled", False):
            return 1.0, None, 0
        pnls = []
        for c in day_closes or []:
            if not isinstance(c, dict) or c.get("expert") != expert:
                continue
            pnls.append(float(c.get("pnl")))
    except (TypeError, ValueError, AttributeError):
        return 1.0, None, 0

    def _tier_mult(key):
        try:
            m = float(bdt.get(key))
        except (TypeError, ValueError):
            return None
        return m if m > 0 else None

    window = pnls[-5:]
    losses_in_window = sum(1 for p in window if p < 0)
    wins_in_window = sum(1 for p in window if p > 0)
    last_two_losses = len(pnls) >= 2 and pnls[-1] < 0 and pnls[-2] < 0
    last_two_wins = len(pnls) >= 2 and pnls[-1] > 0 and pnls[-2] > 0
    if losses_in_window >= 3:
        m = _tier_mult("tier2_risk_mult")
        return (m, "throttle", 2) if m is not None else (1.0, None, 0)
    if last_two_losses:
        m = _tier_mult("tier1_risk_mult")
        return (m, "throttle", 1) if m is not None else (1.0, None, 0)
    if wins_in_window >= 3:
        m = _tier_mult("boost_tier2_risk_mult")
        return (m, "boost", 2) if m is not None else (1.0, None, 0)
    if last_two_wins:
        m = _tier_mult("boost_tier1_risk_mult")
        return (m, "boost", 1) if m is not None else (1.0, None, 0)
    return 1.0, None, 0

# ---------------------------------------------------------- earnings blackout
# Owner-directed 2026-11-18: no NEW overnight hold may be opened into a
# scheduled earnings report — on 2026-11-17 the late_day_cont engine
# shorted NVDA at 15:30 ET, hours before NVDA reported that evening
# (its broker stop filled before the close, so no harm this time; the
# owner wants the next such entry blocked outright). The headline news
# gate cannot see this: a scheduled earnings date is not negative
# news. Data: Alpha Vantage EARNINGS_CALENDAR, cached to
# earnings_calendar_cache.csv in this folder and refreshed at most
# once per calendar day. FAILS OPEN on any fetch/parse failure (note
# logged loudly) — the same convention as the news gate: a dead
# calendar never blocks trading, and a calendar error never crashes
# a run. Undo: earnings_blackout.enabled: false in config.yaml.
EARNINGS_CALENDAR_CACHE = HERE / "earnings_calendar_cache.csv"
EARNINGS_CALENDAR_ATTEMPT = HERE / "earnings_calendar_cache.attempt"
ALPHA_VANTAGE_ENV = (Path.home() / "workspace" / ".credentials"
                     / "alpha_vantage.env")

def _alpha_vantage_key(env_path=None):
    """The Alpha Vantage API key from the locked credentials file
    (~/workspace/.credentials/alpha_vantage.env). Returns None when
    unavailable. The value is never logged or returned anywhere else."""
    try:
        for line in Path(env_path or ALPHA_VANTAGE_ENV).read_text().splitlines():
            line = line.strip()
            if line.startswith("ALPHA_VANTAGE_API_KEY="):
                v = line.split("=", 1)[1].strip().strip('"').strip("'")
                return v or None
    except Exception:  # noqa: BLE001 - missing/unreadable -> gate open
        return None
    return None

def parse_earnings_calendar(csv_text):
    """Parse an Alpha Vantage EARNINGS_CALENDAR CSV body into
    {symbol: [date, ...]} (sorted, de-duplicated). Raises ValueError
    on anything that does not look like the real calendar — a
    rate-limit note or an error body included — so the caller fails
    open instead of trusting garbage."""
    import csv
    import io
    rows = list(csv.reader(io.StringIO(csv_text or "")))
    if not rows:
        raise ValueError("earnings calendar: empty body")
    header = [c.strip() for c in rows[0]]
    if "symbol" not in header or "reportDate" not in header:
        raise ValueError("earnings calendar: unexpected header")
    si, di = header.index("symbol"), header.index("reportDate")
    cal = {}
    for row in rows[1:]:
        if len(row) <= max(si, di):
            continue
        sym = row[si].strip().upper()
        if not sym:
            continue
        try:
            d = date.fromisoformat(row[di].strip())
        except ValueError:
            continue
        cal.setdefault(sym, set()).add(d)
    if not cal:
        raise ValueError("earnings calendar: no usable rows")
    return {s: sorted(ds) for s, ds in cal.items()}

def _fetch_earnings_calendar_csv(api_key, timeout=20):
    """One Alpha Vantage EARNINGS_CALENDAR call (3-month horizon).
    Returns the raw CSV text; raises on any HTTP/transport failure.
    The key travels in the query string to Alpha Vantage only — it
    is never written to a log, note, or file."""
    import urllib.request
    url = ("https://www.alphavantage.co/query"
           "?function=EARNINGS_CALENDAR&horizon=3month"
           f"&apikey={api_key}")
    req = urllib.request.Request(url, headers={"User-Agent": "muse1-bot"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", "replace")

def load_earnings_calendar(today, cache_path=None, attempt_path=None,
                           fetcher=None):
    """The earnings calendar for this run: ({symbol: [dates]}, note),
    or (None, loud note) when unavailable — a None calendar means the
    gate blocks nothing (fail open). `today` is a date (ET). The disk
    cache is refreshed at most once per calendar day: a cache file
    written today is used as-is, and a failed fetch is not retried
    until tomorrow (the attempt marker carries the date). `fetcher`
    is a zero-arg callable returning CSV text (tests); the default
    path reads the locked credentials file and calls Alpha Vantage.
    NEVER raises."""
    cache_path = Path(cache_path) if cache_path else EARNINGS_CALENDAR_CACHE
    attempt_path = (Path(attempt_path) if attempt_path
                    else EARNINGS_CALENDAR_ATTEMPT)
    try:
        if cache_path.exists():
            mtime_day = datetime.fromtimestamp(
                cache_path.stat().st_mtime, ET).date()
            if mtime_day == today:
                cal = parse_earnings_calendar(cache_path.read_text())
                return cal, (f"earnings calendar: cached "
                             f"{today.isoformat()}, {len(cal)} symbols")
        if attempt_path.exists() \
                and attempt_path.read_text().strip() == today.isoformat():
            return None, ("EARNINGS BLACKOUT GATE OPEN: today's calendar "
                          "fetch already attempted and failed — no "
                          "entries blocked")
        try:
            attempt_path.write_text(today.isoformat())
        except Exception:  # noqa: BLE001 - the marker is best-effort
            pass
        if fetcher is None:
            key = _alpha_vantage_key()
            if not key:
                return None, ("EARNINGS BLACKOUT GATE OPEN: no Alpha "
                              "Vantage key available — no entries blocked")
            text = _fetch_earnings_calendar_csv(key)
        else:
            text = fetcher()
        cal = parse_earnings_calendar(text)
        tmp = cache_path.with_suffix(cache_path.suffix + ".tmp")
        tmp.write_text(text)
        os.replace(tmp, cache_path)
        return cal, (f"earnings calendar: fetched {today.isoformat()}, "
                     f"{len(cal)} symbols")
    except Exception as e:  # noqa: BLE001 - fail open, never crash a run
        return None, (f"EARNINGS BLACKOUT GATE OPEN: calendar unavailable "
                      f"({e}) — no entries blocked")

def next_trading_day(today):
    """The next NYSE trading day after `today` (a date), from the
    repo's static calendar (weekends + US_HOLIDAYS; half days count
    as trading days — earnings before a half-day open still gap)."""
    d = today + timedelta(days=1)
    while _static_market_status(d)[0] == "holiday":
        d += timedelta(days=1)
    return d

def earnings_blackout_applies(cfg, sleeve, expert, no_flatten):
    """True when an entry is in the blackout's scope (config.yaml
    `earnings_blackout`): every swing-sleeve entry (swing positions
    are held overnight by construction), plus a listed no_flatten
    day engine whose signal actually carries the overnight hold
    (late_day_cont / eod_reversal). Intraday entries that flatten
    at 15:50 — no_flatten false — are never in scope. Disabled or
    garbled config fails OFF."""
    eb = (cfg or {}).get("earnings_blackout", {}) or {}
    if not eb.get("enabled", False):
        return False
    if sleeve == "swing":
        return True
    engines = eb.get("overnight_engines",
                     ["late_day_cont", "eod_reversal"]) or []
    return bool(no_flatten) and expert in engines

def earnings_blackout_date(calendar, symbol, today):
    """The earnings date that puts `symbol` in the danger window, or
    None: the symbol reports on `today` (after today's close) or on
    the next trading day (before that open). A None calendar (gate
    open) never blocks."""
    if not calendar:
        return None
    dates = calendar.get(str(symbol).upper())
    if not dates:
        return None
    if today in dates:
        return today
    nxt = next_trading_day(today)
    if nxt in dates:
        return nxt
    return None

# ---------------------------------------------------------- SR angle gate
# The Doorman's angle half, promoted LIVE by the owner 2026-11-18
# (mid-window owner override of SR_ANGLE_OVERLAY_SPEC.md — see the
# promotion addendum in that file). The frozen shadow overlay grades
# trend-engine entries by the 20-bar EMA angle; the owner directed
# the angle check wired into the live entry path the same day: a
# listed trend engine in the day/scalp sleeve (5-min bars) may not
# enter when the angle is FLAT or points against the trade — trend
# experts do not trade without a trend. The zone/pullback half of
# the overlay stays SHADOW-ONLY (sr_angle_overlay.py). The math is
# the frozen spec's, unchanged: angle_ratio = (EMA20[now] -
# EMA20[10 bars ago]) / ATR(14) on completed 5-min bars, UP >=
# +0.5, DOWN <= -0.5, else FLAT; a long agrees with UP, a short
# with DOWN. FAILS OPEN on unusable bars (too few bars or no ATR)
# with a loud note — the house convention. Every block is appended
# to sr_angle_gate_blocks.jsonl with the exact would-be trade
# parameters (post-sizing qty, final widened stop, resolved
# target) so the shadow grader can score the blocked trade
# hypothetically through the Nov 24 first read. Undo:
# sr_angle_gate.enabled: false in config.yaml.
SR_ANGLE_GATE_BLOCKS = HERE / "sr_angle_gate_blocks.jsonl"
SR_ANGLE_EMA_LEN = 20
SR_ANGLE_LAG = 10
SR_ANGLE_ATR_LEN = 14
SR_ANGLE_UP = 0.5
SR_ANGLE_DOWN = -0.5

# ---------------------------------------------------------- SR zone live
# The Doorman's ZONE half + the Recycle re-entry, promoted LIVE by
# the owner 2026-11-18 (evening voice call: "go live tomorrow") for
# the Thu 2026-11-19 session — an owner override of the frozen
# specs' "promotion after the first read" rule, the same class as
# the angle-gate promotion above. Paper only, forward-judged.
# For the six trend engines in the day/scalp sleeve, an entry no
# longer fills at market on the signal bar: the signal ARMS a zone
# setup from the frozen pivot-zone math (SR_ANGLE_OVERLAY_SPEC.md,
# amendment 2026-11-18 — 50-bar swing-pivot map, near edge = entry
# level, far edge = next pivot beyond it else entry -/+ 1 x ATR,
# stop 0.25 x ATR beyond the far edge, TP at the nearest opposing
# level else the signal's TP multiple on zone R), and a later
# completed 5-min bar trading through the near edge triggers a
# market bracket at that run with the zone stop / zone TP. After a
# live zone trade exits, the symbol stays armed for Recycle
# re-entries the rest of the day under SR_ANGLE_REENTRY_SPEC.md
# (fresh zone + angle every candidate bar, angle must agree, max
# 3 entries per symbol per day, flat before re-entry, nothing
# overnight). The math below is a bot-side copy of the frozen
# overlay's — bot.py never imports the shadow graders (the
# isolation the overlay suite checks), and the graders/ledgers are
# untouched. Undo: sr_zone_live.enabled: false in config.yaml
# restores immediate market entries exactly as before.
SR_ZONE_LIVE_EVENTS = HERE / "sr_zone_live_events.jsonl"
SR_ZONE_PIVOT_SPAN = 5        # bars on each side of a swing pivot
SR_ZONE_MAP_BARS = 50         # S/R map window (the traded map)
SR_ZONE_STOP_ATR_MULT = 0.25  # stop sits 0.25 x ATR(14) beyond the far edge
SR_ZONE_ATR_FALLBACK = 1.0    # far edge = entry -/+ 1 x ATR, no 2nd pivot
SR_ZONE_MAX_ENTRIES = 3       # per symbol per day, cycle 0 + recycles

def sr_angle_ratio(bars):
    """(EMA20[now] - EMA20[10 bars ago]) / ATR(14) — the frozen
    SR-overlay angle, identical to sr_angle_overlay.angle_ratio.
    None when the history is too short or ATR is unusable."""
    if not bars or len(bars) < SR_ANGLE_EMA_LEN + SR_ANGLE_LAG:
        return None
    closes = [float(b["c"]) for b in bars]
    e_now = experts.ema(closes, SR_ANGLE_EMA_LEN)
    e_prev = experts.ema(closes[:-SR_ANGLE_LAG], SR_ANGLE_EMA_LEN)
    a = experts.atr(bars, SR_ANGLE_ATR_LEN)
    if e_now is None or e_prev is None or a is None or a <= 0:
        return None
    return (e_now - e_prev) / a

def sr_angle_trend_state(ratio):
    """UP >= +0.5, DOWN <= -0.5, else FLAT. None in -> None out."""
    if ratio is None:
        return None
    if ratio >= SR_ANGLE_UP:
        return "UP"
    if ratio <= SR_ANGLE_DOWN:
        return "DOWN"
    return "FLAT"

def sr_angle_gate_decision(cfg, expert, sleeve, side, bars, timeframe):
    """The live angle gate's verdict for one signal, as a dict:
    {blocked, ratio, state, in_scope, reason}. In scope only when
    config `sr_angle_gate` is enabled, the expert is listed, the
    sleeve is listed, and the sleeve timeframe is 5min. A signal is
    blocked when the trend state does not agree with its side
    (long needs UP, short needs DOWN). Unusable bars fail OPEN
    (blocked False, state None) — a data hiccup never halts the
    trend family. Pure: no I/O."""
    out = {"blocked": False, "ratio": None, "state": None,
           "in_scope": False, "reason": ""}
    g = (cfg or {}).get("sr_angle_gate", {}) or {}
    if not g.get("enabled", False):
        out["reason"] = "gate disabled"
        return out
    engines = g.get("engines", ["abcd_flag", "williams_vol",
                                "late_day_cont", "gap_and_go",
                                "crabel_nr7", "vcp"]) or []
    sleeves = g.get("sleeves", ["day", "scalp"]) or []
    if expert not in engines or sleeve not in sleeves \
            or timeframe != "5min":
        out["reason"] = "out of scope"
        return out
    out["in_scope"] = True
    ratio = sr_angle_ratio(bars)
    out["ratio"] = ratio
    state = sr_angle_trend_state(ratio)
    out["state"] = state
    if state is None:
        out["reason"] = "angle unavailable — gate open"
        return out
    agrees = (side == 1 and state == "UP") or \
        (side == -1 and state == "DOWN")
    if not agrees:
        out["blocked"] = True
        out["reason"] = (f"angle {state} does not agree with "
                         f"{'long' if side == 1 else 'short'}")
    return out

def append_sr_angle_gate_block(record, path=None):
    """Append one gate-block record (JSON) to the blocks ledger the
    shadow grader reads. Best-effort: a write failure is reported
    on stderr and never breaks a run."""
    p = Path(path) if path else SR_ANGLE_GATE_BLOCKS
    try:
        with open(p, "a") as f:
            f.write(json.dumps(record, sort_keys=True) + "\n")
        return True
    except Exception as e:  # noqa: BLE001 - ledger write must not kill a run
        print(f"sr_angle_gate: block ledger write failed ({e})",
              file=sys.stderr)
        return False

# ------------------------------------------------- SR zone live helpers
# Bot-side copies of the frozen overlay math (sr_angle_overlay.py's
# find_pivots / sr_levels / overlay_snapshot), duplicated — never
# imported — for the same reason the angle gate duplicates
# sr_angle_ratio: the shadow graders stay standalone and read-only,
# and the overlay suite's isolation check requires bot.py to never
# import them. test_sr_zone_live.py verifies this snapshot equals
# the overlay's on identical bars, field for field.

def sr_zone_find_pivots(bars, span=SR_ZONE_PIVOT_SPAN):
    """Swing pivots in `bars` (oldest first, dicts with h/l): a bar
    whose high is strictly greater than the `span` bars on each side
    (pivot high) or whose low is strictly less (pivot low). Returns
    (pivot_highs, pivot_lows): lists of (index, price). Identical to
    sr_angle_overlay.find_pivots."""
    highs, lows = [], []
    n = len(bars)
    for i in range(span, n - span):
        h = float(bars[i]["h"])
        l = float(bars[i]["l"])
        if all(h > float(bars[j]["h"]) for j in range(i - span, i + span + 1)
               if j != i):
            highs.append((i, h))
        if all(l < float(bars[j]["l"]) for j in range(i - span, i + span + 1)
               if j != i):
            lows.append((i, l))
    return highs, lows

def sr_zone_levels(bars, window, price):
    """Pivot levels over the last `window` bars: nearest support
    (highest pivot low strictly below `price`), nearest resistance
    (lowest pivot high strictly above `price`), plus ALL levels on
    each side, nearest first. Identical to the overlay's sr_map /
    sr_levels pair."""
    seg = bars[-window:] if window and len(bars) > window else list(bars)
    highs, lows = sr_zone_find_pivots(seg)
    below = sorted((p for _i, p in lows if p < price), reverse=True)
    above = sorted(p for _i, p in highs if p > price)
    return {"support": below[0] if below else None,
            "resistance": above[0] if above else None,
            "supports": below, "resistances": above}

def sr_zone_snapshot(bars, side):
    """The frozen zone at signal time, from completed bars (oldest
    first): the overlay's overlay_snapshot, field for field. The
    angle reuses the gate's sr_angle_ratio / sr_angle_trend_state
    (verified identical to the overlay's angle math). Pure: no I/O."""
    out = {"atr14": None, "angle_ratio": None, "trend_state": None,
           "agreement": "N", "support_50": None, "resistance_50": None,
           "support_100": None, "resistance_100": None,
           "overlay_entry_level": None, "no_entry_level": False,
           "overlay_stop": None, "overlay_one_r": None,
           "zone_top": None, "zone_bottom": None, "zone_fallback": False,
           "overlay_tp": None, "tp_source": None, "overlay_tp_r": None,
           "current_price": None}
    if not bars:
        return out
    price = float(bars[-1]["c"])
    out["current_price"] = price
    a = experts.atr(bars, SR_ANGLE_ATR_LEN)
    if a is not None and a > 0:
        out["atr14"] = float(a)
    ratio = sr_angle_ratio(bars)
    out["angle_ratio"] = ratio
    state = sr_angle_trend_state(ratio)
    out["trend_state"] = state
    out["agreement"] = "Y" if ((side == 1 and state == "UP")
                               or (side == -1 and state == "DOWN")) else "N"
    m50 = sr_zone_levels(bars, SR_ZONE_MAP_BARS, price)
    m100 = sr_zone_levels(bars, 100, price)
    out["support_50"], out["resistance_50"] = m50["support"], m50["resistance"]
    out["support_100"], out["resistance_100"] = (m100["support"],
                                                 m100["resistance"])
    level = m50["support"] if side == 1 else m50["resistance"]
    if level is None:
        out["no_entry_level"] = True
        return out
    out["overlay_entry_level"] = float(level)
    atr = out["atr14"]
    # Buy/sell zone (frozen amendment 2026-11-18): near edge = the
    # entry level; far edge = the next pivot level beyond it on the
    # 50-bar map, else the entry level -/+ 1 x ATR (zone_fallback).
    if side == 1:
        beyond = [p for p in m50["supports"] if p < level]
        opposing = m50["resistance"]
    else:
        beyond = [p for p in m50["resistances"] if p > level]
        opposing = m50["support"]
    far = None
    if beyond:
        far = float(beyond[0])
    elif atr is not None:
        far = float(level - side * SR_ZONE_ATR_FALLBACK * atr)
        out["zone_fallback"] = True
    if side == 1:
        out["zone_top"], out["zone_bottom"] = float(level), far
    else:
        out["zone_top"], out["zone_bottom"] = far, float(level)
    # The zone's own TP: the nearest opposing 50-bar level; NONE on
    # that side -> tp_source "live_multiple" (the caller applies the
    # signal's TP multiple to the zone R).
    if opposing is not None:
        out["overlay_tp"] = float(opposing)
        out["tp_source"] = "level"
    else:
        out["tp_source"] = "live_multiple"
    if atr is not None and far is not None:
        stop = far - side * SR_ZONE_STOP_ATR_MULT * atr
        out["overlay_stop"] = float(stop)
        out["overlay_one_r"] = float(abs(level - stop))
        if out["overlay_tp"] is not None and out["overlay_one_r"] > 0:
            out["overlay_tp_r"] = round(
                abs(out["overlay_tp"] - level) / out["overlay_one_r"], 3)
    return out

def sr_zone_tp_price(snap, side, sig_tp_r):
    """The zone trade's TP price from a snapshot: the opposing
    level when tp_source is "level"; otherwise the signal's TP
    multiple applied to the zone R (the frozen fallback); None
    when neither exists (the entry then submits entry+stop only,
    exactly as a no-target signal does today)."""
    if snap.get("tp_source") == "level":
        return snap.get("overlay_tp")
    if sig_tp_r is not None and snap.get("overlay_one_r"):
        return snap["overlay_entry_level"] \
            + side * float(sig_tp_r) * snap["overlay_one_r"]
    return None

def sr_zone_touched(bar, level, side):
    """The frozen touch rule: a completed bar trades THROUGH the
    zone's near edge (long: bar low <= level; short: bar high >=
    level). Identical to simulate_overlay's touch test."""
    if level is None or bar is None:
        return False
    if side == 1:
        return float(bar["l"]) <= level
    return float(bar["h"]) >= level

def sr_zone_live_decision(cfg, expert, sleeve, timeframe):
    """Zone-live scope for one signal, as a dict {in_scope,
    recycle, reason}. In scope only when config `sr_zone_live` is
    enabled, the expert is listed, the sleeve is listed, and the
    sleeve timeframe is 5min — the angle gate's scope exactly.
    Pure: no I/O."""
    out = {"in_scope": False, "recycle": False, "reason": ""}
    z = (cfg or {}).get("sr_zone_live", {}) or {}
    if not z.get("enabled", False):
        out["reason"] = "zone live disabled"
        return out
    engines = z.get("engines", ["abcd_flag", "williams_vol",
                                "late_day_cont", "gap_and_go",
                                "crabel_nr7", "vcp"]) or []
    sleeves = z.get("sleeves", ["day", "scalp"]) or []
    if expert not in engines or sleeve not in sleeves \
            or timeframe != "5min":
        out["reason"] = "out of scope"
        return out
    out["in_scope"] = True
    out["recycle"] = bool(z.get("recycle_enabled", False))
    return out

def append_sr_zone_live_event(record, path=None):
    """Append one live zone event (JSON) to the events ledger.
    Best-effort: a write failure is reported on stderr and never
    breaks a run (the gate-block ledger's convention)."""
    p = Path(path) if path else SR_ZONE_LIVE_EVENTS
    try:
        with open(p, "a") as f:
            f.write(json.dumps(record, sort_keys=True) + "\n")
        return True
    except Exception as e:  # noqa: BLE001 - ledger write must not kill a run
        print(f"sr_zone_live: event ledger write failed ({e})",
              file=sys.stderr)
        return False

# ------------------------------------------------ Trend-strength sizing
# Score-based position sizing, promoted LIVE by the owner
# 2026-11-19 (voice call ~09:03 CT: "the stronger the trend let's
# increase our equity so maybe up to 5%... if it's a weak trend
# we'll go lower maybe like 0.05%... Alright add that. Let it
# go.") — an owner override of the frozen TREND_STRENGTH_SCORE_SPEC
# timetable (the shadow's own read was due tonight, the yay/nay
# tomorrow), the same override class as the angle-gate and zone
# promotions above. PAPER ONLY, untested, forward-judged. Frozen
# spec: TREND_STRENGTH_SIZING_SPEC.md.
#
# For the six trend engines in the day/scalp sleeves (the SR angle
# gate's scope exactly), the base risk % at sizing time is no
# longer the sleeve's fixed risk_pct: it comes from the frozen
# Trend Strength Score ladder, computed FRESH from the run's
# current 5-min bars by the shadow scorer's own compute_score —
# the single source of the score math, imported lazily below so a
# scorer problem can never break bot startup. The streak
# multiplier (bad_day_throttle / hot-streak boost) still applies
# on top of the ladder value, and the final risk % is capped at
# 5%. Fixed-fractional math is otherwise unchanged: shares = risk
# dollars / the stop distance the trade actually carries (the
# zone stop for sr_zone_live entries, sized in _zone_enter at
# entry time; the signal stop on the market-entry path).
#
# FAILS LOUD, NEVER UP: when the score cannot be computed (no
# bars, stale bars by the bot's own stale_bar_minutes ruler, a
# scorer exception, a no_data snapshot, or zero score components
# available), the run report carries a TREND STRENGTH SIZING OPEN
# note and sizing falls back to the sleeve's fixed risk_pct — the
# exact pre-existing computation. It never silently sizes at a
# ladder value, and never at 5%.
#
# Every in-scope sizing decision is appended to
# trend_strength_sizing_log.jsonl. Undo:
# trend_strength_sizing.enabled: false in config.yaml restores
# the fixed sizing EXACTLY (proven by the switch-off parity tests
# in test_trend_strength_sizing.py). The shadow scorer, its
# grader and its ledger are untouched by this build.
TSS_SIZING_LOG = HERE / "trend_strength_sizing_log.jsonl"
TSS_DEFAULT_ENGINES = ["abcd_flag", "williams_vol", "late_day_cont",
                       "gap_and_go", "crabel_nr7", "vcp"]
TSS_DEFAULT_SLEEVES = ["day", "scalp"]
# Frozen ladder (owner 2026-11-19): (minimum score, risk fraction
# of available equity), first match wins, highest first. Mirrors
# config.yaml trend_strength_sizing.ladder; the config value wins
# when present and parseable.
TSS_LADDER = ((10, 0.05), (9, 0.025), (7, 0.01), (5, 0.005),
              (3, 0.0025), (0, 0.0005))
TSS_MAX_RISK_PCT = 0.05     # final risk fraction cap (5%)

def tss_ladder_risk_pct(score, ladder=None):
    """The frozen score -> risk-fraction ladder. Bands: 0-2 ->
    0.05%, 3-4 -> 0.25%, 5-6 -> 0.5%, 7-8 -> 1.0%, 9 -> 2.5%,
    10 -> 5.0%. None score -> None. Pure."""
    if score is None:
        return None
    table = ladder or TSS_LADDER
    s = max(0, min(10, int(score)))
    for lo, pct in table:
        if s >= lo:
            return float(pct)
    return float(table[-1][1])

def tss_in_scope(cfg, expert, sleeve, timeframe):
    """Cheap scope check (no scoring): config trend_strength_sizing
    enabled, the expert and sleeve listed, 5-min timeframe — the
    SR angle gate's scope exactly. Pure."""
    t = (cfg or {}).get("trend_strength_sizing", {}) or {}
    if not t.get("enabled", False):
        return False
    engines = t.get("engines", TSS_DEFAULT_ENGINES) or []
    sleeves = t.get("sleeves", TSS_DEFAULT_SLEEVES) or []
    return expert in engines and sleeve in sleeves \
        and timeframe == "5min"

def tss_score_snapshot(bars, side, cfg=None, now_utc=None):
    """The frozen Trend Strength Score for one side, computed from
    `bars` by the shadow scorer's compute_score (the module's own
    function — the math is never re-derived here). Returns
    (score, detail); score is None when the score cannot be
    computed: no bars, stale bars (newest bar older than
    data.stale_bar_minutes, the bot's own staleness ruler), a
    scorer exception, a no_data snapshot, or zero score
    components available on the trade's side. Pure apart from the
    scorer call."""
    detail = {"reason": "", "components_available": None,
              "angle_ratio": None}
    if not bars:
        detail["reason"] = "no bars"
        return None, detail
    newest = bars[-1].get("t")
    if newest is not None:
        stale_after = 30
        if cfg:
            try:
                stale_after = int((cfg.get("data", {}) or {}).get(
                    "stale_bar_minutes", 30))
            except Exception:  # noqa: BLE001 - default ruler stands
                stale_after = 30
        try:
            age_min = ((now_utc or datetime.now(timezone.utc))
                       - newest).total_seconds() / 60.0
        except TypeError:
            age_min = None
        if age_min is not None and age_min > stale_after:
            detail["reason"] = (f"stale bars (newest bar "
                                f"{age_min:.0f} min old > "
                                f"{stale_after} min)")
            return None, detail
    try:
        from trend_strength import compute_score
        snap = compute_score(bars)
    except Exception as e:  # noqa: BLE001 - sizing fails safe, loudly
        detail["reason"] = f"score computation failed ({e})"
        return None, detail
    if snap.get("no_data"):
        detail["reason"] = "score snapshot reported no_data"
        return None, detail
    side_snap = snap.get("long" if side == 1 else "short") or {}
    detail["components_available"] = \
        side_snap.get("components_available")
    detail["angle_ratio"] = snap.get("angle_ratio")
    if not side_snap.get("components_available"):
        detail["reason"] = "no score components available"
        return None, detail
    return int(side_snap.get("score", 0)), detail

def trend_strength_sizing_decision(cfg, expert, sleeve, side, bars,
                                   timeframe, now_utc=None):
    """One sizing decision's scope + score, as a dict: {in_scope,
    ok, score, ladder_pct (risk fraction), max_risk_pct, reason,
    components_available, angle_ratio}. ok is True only when the
    signal is in scope AND a usable score was computed. Pure apart
    from the scorer call; no I/O, no logging."""
    t = (cfg or {}).get("trend_strength_sizing", {}) or {}
    out = {"in_scope": False, "ok": False, "score": None,
           "ladder_pct": None, "reason": "",
           "components_available": None, "angle_ratio": None}
    try:
        out["max_risk_pct"] = float(
            t.get("max_risk_pct", TSS_MAX_RISK_PCT)
            or TSS_MAX_RISK_PCT)
    except Exception:  # noqa: BLE001 - frozen cap stands
        out["max_risk_pct"] = TSS_MAX_RISK_PCT
    if not t.get("enabled", False):
        out["reason"] = "sizing switch disabled"
        return out
    if not tss_in_scope(cfg, expert, sleeve, timeframe):
        out["reason"] = "out of scope"
        return out
    out["in_scope"] = True
    score, detail = tss_score_snapshot(bars, side, cfg=cfg,
                                       now_utc=now_utc)
    out["components_available"] = detail.get("components_available")
    out["angle_ratio"] = detail.get("angle_ratio")
    if score is None:
        out["reason"] = detail.get("reason") or "score unavailable"
        return out
    ladder = None
    raw_ladder = t.get("ladder")
    if raw_ladder:
        try:
            ladder = tuple((int(lo), float(p)) for lo, p in raw_ladder)
        except Exception:  # noqa: BLE001 - frozen ladder stands
            ladder = None
    out["score"] = score
    out["ladder_pct"] = tss_ladder_risk_pct(score, ladder)
    out["ok"] = True
    return out

def tss_effective_risk_pct(decision, sleeve_risk_pct, form_mult):
    """(effective risk fraction, capped). In scope with a usable
    score: min(ladder x streak multiplier, the cap). Anything else
    — switch off, out of scope, score failed — is the sleeve's
    fixed risk_pct x the multiplier, the EXACT pre-existing
    computation (the fallback and the switch-off parity guarantee
    in one place)."""
    if decision.get("in_scope") and decision.get("ok"):
        eff = float(decision["ladder_pct"]) * float(form_mult)
        cap = float(decision.get("max_risk_pct") or TSS_MAX_RISK_PCT)
        return min(eff, cap), eff > cap
    return float(sleeve_risk_pct) * float(form_mult), False

def append_tss_sizing_log(record, path=None):
    """Append one sizing-decision record (JSON) to the sizing log.
    Best-effort: a write failure is reported on stderr and never
    breaks a run (the gate-block ledger's convention)."""
    p = Path(path) if path else TSS_SIZING_LOG
    try:
        with open(p, "a") as f:
            f.write(json.dumps(record, sort_keys=True) + "\n")
        return True
    except Exception as e:  # noqa: BLE001 - log must not kill a run
        print(f"trend_strength_sizing: log write failed ({e})",
              file=sys.stderr)
        return False

# ------------------------------------------------------------------
# TREND CONFIRM — LIVE ENTRY GATE (owner-directed 2026-11-25,
# "Make it live"; owner-override class, UNTESTED, forward-judged;
# TREND_CONFIRM_LIVE_SPEC.md). The same-day log-only TREND_CONFIRM
# shadow, promoted to a live gate (the shadow is superseded; its
# cron is disabled). For the six trend engines in the day/scalp
# sleeves ONLY: a signal that has passed EVERY existing gate does
# not enter on its signal bar — it ARMS (state file below) with
# the signal bar's high/low, the exact stop the bracket would
# have used, the target as the signal defined it, and the risk %
# sizing assigned. On later runs an arm CONFIRMS only when a
# completed 5-min bar closes above the signal bar's high (long)
# or below its low (short): sizing is recomputed off that close
# vs the frozen stop through the normal helpers (25% notional
# cap, sector cap, open caps, daily-loss gate re-applied) and the
# normal market bracket is submitted. A bar trading through the
# frozen stop first kills the arm; arms expire at the config
# window end (15:45 ET) unentered, never carry overnight, and
# drop if the symbol is held. The arm point sits BEFORE the
# sr_zone_live arming block, so an in-scope signal arms here and
# does not also arm a zone setup while this gate is on. Missing
# bars keep the arm (never enter unconfirmed); a corrupt arms
# file fails the gate OPEN for that run, loudly, and is never
# overwritten. Undo: trend_confirm_live.enabled: false.
TC_DEFAULT_ENGINES = ["abcd_flag", "williams_vol", "late_day_cont",
                      "gap_and_go", "crabel_nr7", "vcp"]
TC_SLEEVES = ("day", "scalp")

def trend_confirm_live_cfg(cfg):
    """Normalized config `trend_confirm_live` block:
    {enabled, engines, window_end, state_file}. Pure: no I/O."""
    t = (cfg or {}).get("trend_confirm_live", {}) or {}
    return {
        "enabled": bool(t.get("enabled", False)),
        "engines": list(t.get("engines", TC_DEFAULT_ENGINES) or []),
        "window_end": str(t.get("window_end", "15:45")),
        "state_file": str(t.get("state_file",
                                "trend_confirm_live_state.json")),
    }

def trend_confirm_in_scope(cfg, expert, sleeve, timeframe):
    """Gate scope for one signal: config enabled, the expert is
    listed, the sleeve is day/scalp, and the sleeve timeframe is
    5min (the zone-live decision's scope shape). Pure: no I/O."""
    t = trend_confirm_live_cfg(cfg)
    return bool(t["enabled"] and expert in t["engines"]
                and sleeve in TC_SLEEVES and timeframe == "5min")

def tc_arms_path(cfg):
    """The arms state file: the config value, absolute as given
    or resolved against the bot directory."""
    name = trend_confirm_live_cfg(cfg)["state_file"]
    p = Path(name)
    return p if p.is_absolute() else HERE / name

def load_trend_confirm_arms(cfg):
    """Returns (arms, ok). A missing file is ({}, True) — no arms
    yet. An unreadable/corrupt file is ({}, False): the caller
    fails the gate OPEN for the run and never overwrites it."""
    p = tc_arms_path(cfg)
    if not p.exists():
        return {}, True
    try:
        data = json.loads(p.read_text())
        if not isinstance(data, dict) \
                or not isinstance(data.get("arms", {}), dict):
            return {}, False
        return dict(data.get("arms", {})), True
    except Exception:  # noqa: BLE001 - fail-open is the contract
        return {}, False

def save_trend_confirm_arms(cfg, arms):
    """Atomic save (temp + replace), mirroring save_state.
    Best-effort: a failure is reported on stderr and never breaks
    a run; returns True when the file was written."""
    p = tc_arms_path(cfg)
    try:
        tmp = p.with_suffix(p.suffix + ".tmp")
        tmp.write_text(json.dumps({"version": 1, "arms": arms},
                                  indent=1, sort_keys=True))
        os.replace(tmp, p)
        return True
    except Exception as e:  # noqa: BLE001 - save must not kill a run
        print(f"trend_confirm_live: arms save failed ({e})",
              file=sys.stderr)
        return False

def trend_confirm_scan(arm, bars):
    """One arm vs the symbol's completed 5-min bars. Examines the
    bars strictly after the signal bar, in order: a bar trading
    through the frozen stop kills the arm (checked first within
    the bar — the house stop-first convention); the first bar
    CLOSING through the signal bar's high (long) / low (short)
    confirms. Returns ("dead", bar) / ("confirmed", bar) /
    ("pending", None). Pure: no I/O."""
    side = int(arm["side"])
    stop = float(arm["stop_price"])
    trigger = float(arm["signal_high"] if side == 1
                    else arm["signal_low"])
    sig_t = _parse_time(arm.get("signal_bar_time") or "")
    for b in bars or []:
        bt = b.get("t")
        if bt is None:
            continue
        if sig_t is not None and bt <= sig_t:
            continue  # the signal bar itself and everything before
        if side == 1 and float(b["l"]) <= stop:
            return "dead", b
        if side == -1 and float(b["h"]) >= stop:
            return "dead", b
        if side == 1 and float(b["c"]) > trigger:
            return "confirmed", b
        if side == -1 and float(b["c"]) < trigger:
            return "confirmed", b
    return "pending", None

def stage2_rs_signal(cfg, bars, spy_bars):
    """Stage-2 relative-strength swing engine (owner-directed
    2026-11-17, untested owner-override class, forward-judged — see
    config.yaml `stage2_rs`). LONG-ONLY, swing sleeve, evaluated on
    the last COMPLETED daily bar of `bars` (the candidate) against
    `spy_bars` (the benchmark). Returns a signal dict in the unified
    loop's shape ({expert, side, entry, stop, tp_r, exit, reason}) or
    None. ALL five gates must pass:
      1. Weinstein trend gate: close > SMA(sma_len) AND that SMA is
         rising vs sma_rise_lookback bars ago,
      2. benchmark gate: SPY close > SPY SMA(sma_len),
      3. relative strength: the stock's rs_len-bar return strictly
         beats SPY's rs_len-bar return,
      4. breakout: close above the highest high of the prior
         breakout_len bars (signal bar excluded) — Book A Donchian
         geometry,
      5. volume confirmation: signal-bar volume >= vol_mult x the
         mean volume of the prior vol_sma_len bars (signal bar
         excluded).
    Stop distance = atr_mult x ATR(atr_len), with the codebase's own
    ATR (experts.atr: simple mean of the last n true ranges — the
    same ATR every other engine here uses). Entry is the signal
    bar's close, exactly as the other daily engines price theirs.
    Exits are the swing sleeve's existing ones (2R TP, EMA20 break,
    max hold) — this function is entries only.
    Fails OFF: disabled/missing/garbled config, insufficient bar
    history for either series, non-positive prices, or any garbled
    bar returns None — never an exception, never a shortened
    window."""
    try:
        s2 = (cfg or {}).get("stage2_rs", {}) or {}
        if not s2.get("enabled", False):
            return None
        sma_len = int(s2.get("sma_len", 150))
        rise_lb = int(s2.get("sma_rise_lookback", 10))
        rs_len = int(s2.get("rs_len", 126))
        bo_len = int(s2.get("breakout_len", 55))
        vol_len = int(s2.get("vol_sma_len", 50))
        vol_mult = float(s2.get("vol_mult", 1.5))
        atr_len = int(s2.get("atr_len", 14))
        atr_mult = float(s2.get("atr_mult", 2.0))
    except (TypeError, ValueError, AttributeError):
        return None
    if min(sma_len, rs_len, bo_len, vol_len, atr_len) < 1 \
            or rise_lb < 0 or vol_mult <= 0 or atr_mult <= 0:
        return None
    try:
        bars = list(bars or [])
        spy_bars = list(spy_bars or [])
        need = max(sma_len + rise_lb, rs_len + 1, bo_len + 1,
                   vol_len + 1, atr_len + 1)
        if len(bars) < need or len(spy_bars) < max(sma_len, rs_len + 1):
            return None
        closes = [float(b["c"]) for b in bars]
        highs = [float(b["h"]) for b in bars]
        vols = [float(b.get("v") or 0) for b in bars]
        spy_closes = [float(b["c"]) for b in spy_bars]
        if min(closes) <= 0 or min(spy_closes) <= 0:
            return None
        entry = closes[-1]
        # Gate 1: Weinstein trend gate — above a RISING SMA(150).
        sma_now = experts.sma(closes, sma_len)
        sma_prev = experts.sma(closes[:-rise_lb] if rise_lb else closes,
                               sma_len)
        if sma_now is None or sma_prev is None:
            return None
        if not (entry > sma_now and sma_now > sma_prev):
            return None
        # Gate 2: the benchmark must be in its own Stage 2.
        spy_sma = experts.sma(spy_closes, sma_len)
        if spy_sma is None or not (spy_closes[-1] > spy_sma):
            return None
        # Gate 3: relative strength — strictly outperforming SPY.
        stock_ret = entry / closes[-1 - rs_len] - 1.0
        spy_ret = spy_closes[-1] / spy_closes[-1 - rs_len] - 1.0
        if not (stock_ret > spy_ret):
            return None
        # Gate 4: Donchian breakout over the prior bars' highs.
        bo_high = max(highs[-1 - bo_len:-1])
        if not (entry > bo_high):
            return None
        # Gate 5: volume confirmation vs the prior bars' average.
        vol_avg = sum(vols[-1 - vol_len:-1]) / vol_len
        if vol_avg <= 0 or not (vols[-1] >= vol_mult * vol_avg):
            return None
        a = experts.atr(bars, atr_len)
        if a is None or a <= 0:
            return None
        stop = entry - atr_mult * a
        if stop >= entry:
            return None
    except (TypeError, ValueError, KeyError, IndexError,
            ZeroDivisionError):
        return None
    return {"expert": "stage2_rs", "side": 1, "entry": entry,
            "stop": stop, "tp_r": None, "exit": "swing_sleeve",
            "reason": (f"Stage 2 RS breakout: close {entry:.2f} > "
                       f"SMA{sma_len} {sma_now:.2f} (rising from "
                       f"{sma_prev:.2f}), SPY {spy_closes[-1]:.2f} > its "
                       f"SMA{sma_len} {spy_sma:.2f}, {rs_len}-bar return "
                       f"{stock_ret * 100:.1f}% vs SPY "
                       f"{spy_ret * 100:.1f}%, close above prior "
                       f"{bo_len}-bar high {bo_high:.2f} on volume "
                       f"{vols[-1]:.0f} >= {vol_mult:g}x {vol_len}-bar "
                       f"avg {vol_avg:.0f}; stop {atr_mult:g}x "
                       f"ATR{atr_len} ({a:.2f})")}

# ---------------------------------------------------------------- ORB-5 Stocks in Play (orb5)
# Bot-native day-sleeve expert, owner-directed LIVE on paper from
# Mon 2026-11-23 (2026-11-21 override of the frozen spec's
# shadow-first timetable — see the amendment in
# ORB5_STOCKS_IN_PLAY_SPEC.md). Implements Zarattini, Barbon &
# Aziz (2024), SSRN 4729284: the 5-minute Opening Range Breakout
# restricted to the day's top Stocks in Play by opening relative
# volume. Frozen rules — do not tune:
#   universe: candidate pool = Alpaca screener most-actives +
#     movers plus the watchlist; opening RelVol = today's
#     first-5-minute volume / 14-day average of first-5-minute
#     volume; the day's tradable set is the top 10 by RelVol.
#   direction: the 09:30-09:35 ET candle's own color (green ->
#     long only, red -> short only) — market-neutral by design.
#   entry: the FIRST completed 5-min bar after 09:35 that closes
#     beyond the opening-range boundary in that direction; the
#     signal fires only on the run where that bar is the newest
#     completed bar. Bot cadence is 5-min runs from 09:45 ET, so
#     the earliest entry evaluation is the 09:45 run (the 09:35
#     and 09:40 bars are the first that can complete a break).
#   stop: 0.1 x ATR(14) on DAILY bars (the paper's stop; a 5-min
#     ATR would put the stop inside the round-trip cost).
#   exits: the broker stop leg or the day sleeve's 15:50 flatten
#     ONLY — no profit target (the signal carries no_target;
#     resolve_target returns None and submit_bracket sends an
#     entry+stop OTO), no trailing stop, no breakeven move, no
#     signal-decay exit (manage_positions skips those three for
#     orb5 positions).
#   filters: EXEMPT from the SPY/QQQ direction filter (the
#     flat-mode and side checks in run_once skip orb5), and out
#     of scope for the sector-match filter, trend-strength
#     sizing, the SR angle gate, SR zone live and trend-day room
#     — none of their config engine lists name orb5 (pinned by
#     the deployed-config checks in test_orb5.py). The earnings
#     blackout never applies (day sleeve, flattens 15:50, not an
#     overnight engine). Sizing is the day sleeve's fixed 0.5%
#     on the stop distance under all the usual hard rails.
# Every signal (taken or rail-blocked) and every exit is written
# to orb5_shadow_ledger.jsonl — the frozen spec's control record,
# kept as the forward grade for the live expert.

ORB5_LEDGER = HERE / "orb5_shadow_ledger.jsonl"
# Data floor, NOT a tuning knob: fewer prior sessions than this
# and a symbol's RelVol average is meaningless, so it is not
# rankable. The 20-day 5-min window normally yields ~19 priors.
ORB5_MIN_HISTORY_SESSIONS = 5


def orb5_config(cfg):
    """The orb5 config block, normalized with the frozen spec's
    defaults. Garbled values fall back to the defaults (the rule
    fails OFF toward the spec, never toward a tuned variant)."""
    o = (cfg or {}).get("orb5", {}) or {}

    def _i(key, default):
        try:
            return int(o.get(key, default))
        except (TypeError, ValueError):
            return default

    def _f(key, default):
        try:
            return float(o.get(key, default))
        except (TypeError, ValueError):
            return default

    return {"enabled": bool(o.get("enabled", False)),
            "top_n": _i("top_n", 10),
            "relvol_days": _i("relvol_days", 14),
            "atr_len": _i("atr_len", 14),
            "stop_atr_mult": _f("stop_atr_mult", 0.1),
            "pool_most_actives_top": _i("pool_most_actives_top", 50),
            "pool_movers_top": _i("pool_movers_top", 25)}


def orb5_opening_bar(bars, day):
    """The 09:30 ET bar of ET date `day` in a 5-min bar list, or
    None. Bars are the bot's {t, o, h, l, c, v} dicts."""
    for b in bars or []:
        t = b.get("t")
        if t is None:
            continue
        te = t.astimezone(ET)
        if te.date() == day and te.hour == 9 and te.minute == 30:
            return b
    return None


def orb5_first_bar_volumes(bars, today, days=14):
    """[(date, first-5-min volume)] for the `days` most recent
    sessions BEFORE `today` that have a 09:30 bar, oldest first."""
    by_day = {}
    for b in bars or []:
        t = b.get("t")
        if t is None:
            continue
        te = t.astimezone(ET)
        if te.hour == 9 and te.minute == 30 and te.date() < today:
            by_day[te.date()] = float(b.get("v") or 0.0)
    out = sorted(by_day.items())
    return out[-days:] if days and days > 0 else out


def orb5_relvol(bars, today, days=14):
    """Opening relative volume for one symbol: today's
    first-5-minute volume / the mean first-5-minute volume over
    the prior `days` sessions. None when today's opening bar is
    missing, fewer than ORB5_MIN_HISTORY_SESSIONS prior sessions
    exist, or the average is not positive. Pure."""
    ob = orb5_opening_bar(bars, today)
    if ob is None:
        return None
    prior = orb5_first_bar_volumes(bars, today, days)
    if len(prior) < ORB5_MIN_HISTORY_SESSIONS:
        return None
    avg = sum(v for _d, v in prior) / float(len(prior))
    if avg <= 0:
        return None
    return float(ob.get("v") or 0.0) / avg


def orb5_rank_universe(bars_by_symbol, today, cfg=None):
    """Rank the candidate pool by opening RelVol; return the top_n
    as [{symbol, relvol, rank}] (rank 1 = highest RelVol; ties
    break on the symbol name so the ranking is deterministic).
    Pure."""
    o = orb5_config(cfg)
    scored = []
    for sym, bars in (bars_by_symbol or {}).items():
        rv = orb5_relvol(bars, today, o["relvol_days"])
        if rv is not None:
            scored.append((sym, rv))
    scored.sort(key=lambda x: (-x[1], x[0]))
    return [{"symbol": s, "relvol": r, "rank": i + 1}
            for i, (s, r) in enumerate(scored[:o["top_n"]])]


def orb5_signal(symbol, bars5, daily_bars, relvol, rank, today,
                cfg=None):
    """The frozen ORB-5 signal for one ranked symbol, or None.
    bars5: the symbol's 5-min bars (completed only, oldest
    first); daily_bars: daily bars for the ATR(14) stop; today:
    the run's ET date. The signal fires only when the newest
    completed 5-min bar is TODAY's first bar that closes beyond
    the opening range in the OR candle's direction — so it fires
    exactly once, on the first run after the crossing bar
    completes, and never re-fires on a later run. Pure."""
    o = orb5_config(cfg)
    if not bars5:
        return None
    last = bars5[-1]
    lt = last.get("t")
    if lt is None or lt.astimezone(ET).date() != today:
        return None
    ob = orb5_opening_bar(bars5, today)
    if ob is None or ob is last:
        return None
    or_high, or_low = float(ob["h"]), float(ob["l"])
    if float(ob["c"]) > float(ob["o"]):
        side = 1
    elif float(ob["c"]) < float(ob["o"]):
        side = -1
    else:
        return None  # doji opening candle: the paper takes no side
    post = []
    for b in bars5:
        t = b.get("t")
        if t is None:
            continue
        te = t.astimezone(ET)
        if te.date() == today and (te.hour, te.minute) > (9, 30):
            post.append(b)
    if not post or post[-1] is not last:
        return None

    def _beyond(b):
        c = float(b["c"])
        return c > or_high if side == 1 else c < or_low

    if not _beyond(last):
        return None
    if any(_beyond(b) for b in post[:-1]):
        return None  # an earlier bar already broke — not the first
    a = experts.atr(daily_bars or [], o["atr_len"])
    if a is None or a <= 0:
        return None
    entry = float(last["c"])
    stop_dist = o["stop_atr_mult"] * a
    if entry <= 0 or stop_dist <= 0:
        return None
    stop = entry - side * stop_dist
    return {"expert": "orb5", "side": side, "entry": entry,
            "stop": stop, "tp_r": None, "no_target": True,
            "exit": "orb5_stop_or_flatten",
            "reason": (f"ORB5 stocks-in-play: opening RelVol "
                       f"{relvol:.2f} (rank {rank}), "
                       f"{'green' if side == 1 else 'red'} 09:30 "
                       f"candle, first close beyond OR "
                       f"{'high' if side == 1 else 'low'} "
                       f"${(or_high if side == 1 else or_low):.2f}; "
                       f"stop 0.1 x daily ATR{o['atr_len']} "
                       f"${stop_dist:.2f}; no target, no trail — "
                       f"stop or 15:50 flatten"),
            "relvol": relvol, "rank": rank,
            "or_high": or_high, "or_low": or_low, "atr14": a,
            "signal_bar_time": lt.isoformat()}


def orb5_candidate_pool(cfg, use_real):
    """(symbols, screener_ok): the Stocks-in-Play candidate pool —
    the tradeable watchlist plus Alpaca's screener most-actives
    (by volume) and market movers (gainers + losers). The screener
    is best-effort: any failure (no keys, API error, synthetic
    run) falls back to the watchlist alone with screener_ok False
    so the caller logs it — the expert ranks the watchlist that
    run rather than dying on a screener hiccup."""
    o = orb5_config(cfg)
    pool = list(tradeable_symbols(cfg))
    seen = set(pool)
    if not use_real:
        return pool, False
    key, secret = alpaca_keys_from_env()
    if not key or not secret:
        return pool, False
    try:
        from alpaca.data.historical.screener import ScreenerClient
        from alpaca.data.requests import (MarketMoversRequest,
                                          MostActivesBy,
                                          MostActivesRequest)
        client = ScreenerClient(key, secret)
        act = _retry(lambda: client.get_most_actives(
            MostActivesRequest(by=MostActivesBy.VOLUME,
                               top=o["pool_most_actives_top"])),
            "screener most-actives")
        for it in getattr(act, "most_actives", None) or []:
            s = str(getattr(it, "symbol", "") or "")
            if s and s not in seen:
                seen.add(s)
                pool.append(s)
        mov = _retry(lambda: client.get_market_movers(
            MarketMoversRequest(top=o["pool_movers_top"])),
            "screener movers")
        for group in ("gainers", "losers"):
            for it in getattr(mov, group, None) or []:
                s = str(getattr(it, "symbol", "") or "")
                if s and s not in seen:
                    seen.add(s)
                    pool.append(s)
        return pool, True
    except Exception:  # noqa: BLE001 - pool falls back to watchlist
        return pool, False


def append_orb5_ledger(record, path=None):
    """Append one control-ledger record (JSON) to
    orb5_shadow_ledger.jsonl. Best-effort: a write failure is
    reported on stderr and never breaks a run (the gate-block
    ledger's convention)."""
    p = Path(path) if path else ORB5_LEDGER
    try:
        with open(p, "a") as f:
            f.write(json.dumps(record, sort_keys=True) + "\n")
        return True
    except Exception as e:  # noqa: BLE001 - ledger must not kill a run
        print(f"orb5: ledger write failed ({e})", file=sys.stderr)
        return False


def in_et_window(window="10:00-15:45", now=None):
    """True if `now` (default: now, US/Eastern) is inside window_et.
    Window is HH:MM-HH:MM Eastern, day/scalp sleeves only."""
    try:
        start_s, end_s = window.split("-")
        sh, sm = map(int, start_s.split(":"))
        eh, em = map(int, end_s.split(":"))
    except Exception:
        return True
    now = now or datetime.now(ET)
    if now.tzinfo is None:
        now = now.replace(tzinfo=ET)
    now_et = now.astimezone(ET)
    t = (now_et.hour, now_et.minute)
    return (sh, sm) <= t < (eh, em)


def _cap_window_end(window, cap_hhmm, minus_min=0):
    """Cap a 'HH:MM-HH:MM' window's end at cap_hhmm minus minus_min
    minutes; returns the window unchanged when the cap is not earlier
    (or on any parse failure). 2026-11-27 repair: the sleeve windows
    are wall-clock strings written for a 16:00 close, so on a half
    day they stayed 'open' for hours after the 13:00 close and the
    bot placed live entries on stale bars after the flatten
    (GOOGL/NFLX/TSLA at 13:00, AMZN at 13:35 — none ever filled, all
    CLOSED-UNKNOWN). Capping the trading window at flatten-5m and
    the research window at flatten reproduces the full-day geometry
    exactly (15:45 / 15:50 against a 15:50 flatten) and ends both
    windows at 12:45 / 12:50 on a 13:00-close half day."""
    try:
        start_s, end_s = window.split("-")
        eh, em = map(int, end_s.split(":"))
        ch, cm = map(int, cap_hhmm.split(":"))
    except Exception:
        return window
    cap = ch * 60 + cm - int(minus_min)
    if cap < eh * 60 + em:
        return f"{start_s}-{cap // 60:02d}:{cap % 60:02d}"
    return window

def _parse_hhmm(s):
    h, m = map(int, s.split(":"))
    return h, m

def available_equity(equity, open_positions):
    """Total AVAILABLE equity: account equity minus notional already
    committed to open positions. Sizing is computed on this, not on the
    full account equity, so a new trade does not size as if money already
    in other trades were still free."""
    committed = sum(abs(float(p.get("notional", 0.0))) for p in open_positions)
    return max(float(equity) - committed, 0.0)

# ---------------------------------------------------------------- virtual trail + stop
# Last night's logic (Trend Stock / Velez, as refined 2026-11-02):
# - Hard stop = -1R from the ACTUAL fill entry, where 1R is the sized
#   stop distance (signal entry to signal stop). If the fill is better
#   than the signal entry, the stop moves with it — the risk stays 1R,
#   it does not inflate because the fill was better.
# - Virtual stair trail: once the trade has moved +0.5R in your favour,
#   the stop trails the peak by 0.5R, stepping up every +0.5R
#   (trail = peak_R - 0.5R). No fixed target caps the runner.
# - For NEW positions the trail/stop are REAL broker orders (bracket
#   legs, replaced as the trail advances). The virtual math below is
#   still used to decide WHEN to move them, and to monitor the
#   pre-existing protected MSFT short, whose stop order is parent-placed
#   and must never be cancelled or replaced by this bot.
# For a short, "favourable" is price falling; peak = lowest price seen.

def virtual_stop_levels(entry, one_r, side, peak_price=None):
    """Returns (hard_stop_price, trail_stop_price or None).
    peak_price: most favourable price seen so far (low for shorts,
    high for longs). If the trade never reached +0.5R, trail is None."""
    if side == 1:  # long
        hard = entry - one_r
        if peak_price is None:
            return hard, None
        peak_r = (peak_price - entry) / one_r
        if peak_r < 0.5:
            return hard, None
        trail = peak_price - 0.5 * one_r
        return hard, max(trail, hard)
    else:  # short
        hard = entry + one_r
        if peak_price is None:
            return hard, None
        peak_r = (entry - peak_price) / one_r
        if peak_r < 0.5:
            return hard, None
        trail = peak_price + 0.5 * one_r
        return hard, min(trail, hard)

def virtual_exit_check(entry, one_r, side, current_price, peak_price=None):
    """Returns (should_exit, reason, hard_stop, trail_stop).
    Exit when price crosses the hard stop or the active trail."""
    hard, trail = virtual_stop_levels(entry, one_r, side, peak_price)
    if side == 1:
        if current_price <= hard:
            return True, f"hard stop hit at ${hard:.2f} (-1R)", hard, trail
        if trail is not None and current_price <= trail:
            return True, f"virtual trail hit at ${trail:.2f}", hard, trail
    else:
        if current_price >= hard:
            return True, f"hard stop hit at ${hard:.2f} (-1R)", hard, trail
        if trail is not None and current_price >= trail:
            return True, f"virtual trail hit at ${trail:.2f}", hard, trail
    return False, "holding", hard, trail


def williams_vbo_bailout_close(pos, bars):
    """williams_vbo design exit (Larry Williams volatility breakout;
    experts.py exit_logic "bailout_first_profitable_close";
    FAITHFUL_SCALP_BUILD_2026-11-30 item (f)2, built 2026-11-30):
    exit at the FIRST 5-min close that is profitable vs entry.
    `bars` are fetch_bars dicts (COMPLETED bars only, "t" = bar start,
    tz-aware). A bar counts only when its interval ENDED after the
    position's entry_time — the signal bar's own close IS the entry
    reference and can never bail the trade out. Returns that bar's
    close when the exit should fire, else None. Pure: no I/O, so the
    rule is unit-testable without a broker."""
    try:
        entry = float(pos["entry"])
        side = int(pos["side"])
    except (KeyError, TypeError, ValueError):
        return None
    et = _parse_time(pos.get("entry_time", "") or "")
    if et is None:
        return None
    if et.tzinfo is None:
        et = et.replace(tzinfo=ET)
    for b in bars or []:
        t = b.get("t")
        if isinstance(t, str):
            t = _parse_time(t)
        if t is None:
            continue
        if t.tzinfo is None:
            t = t.replace(tzinfo=timezone.utc)
        if t + timedelta(minutes=5) <= et:
            continue  # bar closed at or before the entry — not a bailout bar
        try:
            c = float(b["c"])
        except (KeyError, TypeError, ValueError):
            continue
        if (side == 1 and c > entry) or (side == -1 and c < entry):
            return c
    return None


def velez_tails_ma_target_close(pos, bars):
    """velez_tails design TARGET exit (Velez & Capra, *Tools and
    Tactics for the Master Day Trader*, ch. 11; VELEZ_SYSTEMS_SPEC.md
    engine 5, frozen 2026-11-24): the source target is contextual —
    "next resistance / the 20 MA" — and tp_r is None, so no fixed
    target exists. Built 2026-12-02 (owner book-optimization order):
    until this build the declared target had NO mechanism — tails
    positions exited on the broker stop, the shared decay / breakeven
    / stair machinery, or the 15:50 flatten. This implements the
    20-MA leg of the source target. `bars` are fetch_bars dicts
    (COMPLETED 5-min bars only, "t" = bar start, tz-aware).

    Rule: let the ENTRY BAR be the last bar whose interval ended at
    or before the position's entry_time (its close IS the entry
    reference). If that bar's SMA20 (20-period SMA of closes) is not
    strictly ahead of the entry in the profit direction (above the
    entry for a long, below it for a short), the MA target was
    already passed at entry and this exit NEVER arms — the broker
    stop and the flatten govern. Otherwise, exit at the first
    completed bar after the entry bar whose close reaches or crosses
    that bar's own SMA20. Returns that bar's close, else None.
    Pure: no I/O, so the rule is unit-testable without a broker."""
    try:
        entry = float(pos["entry"])
        side = int(pos["side"])
    except (KeyError, TypeError, ValueError):
        return None
    et = _parse_time(pos.get("entry_time", "") or "")
    if et is None:
        return None
    if et.tzinfo is None:
        et = et.replace(tzinfo=ET)
    closes = []
    ends = []
    for b in bars or []:
        t = b.get("t")
        if isinstance(t, str):
            t = _parse_time(t)
        if t is None:
            continue
        if t.tzinfo is None:
            t = t.replace(tzinfo=timezone.utc)
        try:
            closes.append(float(b["c"]))
        except (KeyError, TypeError, ValueError):
            continue
        ends.append(t + timedelta(minutes=5))
    # Entry bar: last bar that ended at or before the entry time.
    ei = -1
    for i, e in enumerate(ends):
        if e <= et:
            ei = i
        else:
            break
    if ei < 19:
        return None  # no entry bar, or no SMA20 at the entry bar
    sma_entry = sum(closes[ei - 19:ei + 1]) / 20.0
    if side == 1 and not sma_entry > entry:
        return None  # 20 MA was not a target ahead of the long entry
    if side == -1 and not sma_entry < entry:
        return None  # 20 MA was not a target ahead of the short entry
    for i in range(ei + 1, len(closes)):
        if i < 19:
            continue
        sma_i = sum(closes[i - 19:i + 1]) / 20.0
        if side == 1 and closes[i] >= sma_i:
            return closes[i]
        if side == -1 and closes[i] <= sma_i:
            return closes[i]
    return None


def _ttm_momentum_series(bars, length=20):
    """TTM-style momentum series (John Carter, *Mastering the Trade*,
    the TTM Squeeze's momentum histogram), one value per bar index or
    None where it is not yet computable. delta_t = close_t minus the
    midline ((highest high + lowest low of the last `length` bars)/2
    averaged with the SMA(length) of closes); momentum_t is the
    least-squares (inertia) fitted value of delta over the trailing
    `length` bars, evaluated at the last bar of the window — the
    standard TTM construction. Pure: no I/O."""
    n = len(bars or [])
    out = [None] * n
    if n == 0:
        return out
    try:
        closes = [float(b["c"]) for b in bars]
        highs = [float(b["h"]) for b in bars]
        lows = [float(b["l"]) for b in bars]
    except (KeyError, TypeError, ValueError):
        return out
    delta = [None] * n
    for t in range(length - 1, n):
        hh = max(highs[t - length + 1:t + 1])
        ll = min(lows[t - length + 1:t + 1])
        sma = sum(closes[t - length + 1:t + 1]) / length
        delta[t] = closes[t] - ((hh + ll) / 2.0 + sma) / 2.0
    xs = list(range(length))
    mx = sum(xs) / length
    sxx = sum((x - mx) ** 2 for x in xs)
    for t in range(2 * length - 2, n):
        w = delta[t - length + 1:t + 1]
        if any(v is None for v in w):
            continue
        my = sum(w) / length
        sxy = sum((x - mx) * (y - my) for x, y in zip(xs, w))
        slope = sxy / sxx if sxx > 0 else 0.0
        out[t] = my + slope * (xs[-1] - mx)
    return out


def bollinger_squeeze_carter_exit_close(pos, bars):
    """bollinger_squeeze CARTER momentum exit (John Carter,
    *Mastering the Trade*, TTM Squeeze exit; config-flagged variant
    built 2026-12-02 under the owner's book-optimization order —
    config bollinger_squeeze_exit.mode = carter_momentum): exit
    after TWO CONSECUTIVE bars of declining momentum, or when
    momentum CROSSES ZERO against the position. For a long, momentum
    declining means each bar's momentum below the prior bar's, and a
    zero cross is momentum going from >= 0 to < 0; shorts mirror
    (two consecutive rises, or a cross from <= 0 to > 0). Only
    completed bars whose interval ENDED after the position's
    entry_time are judged (the signal bar can never exit the trade);
    the entry bar's own momentum, when computable, seeds the
    sequence so a cross on the first post-entry bar still counts.
    `bars` are fetch_bars dicts (COMPLETED 5-min bars only).
    Returns the exit bar's close, else None. Pure: no I/O."""
    try:
        side = int(pos["side"])
    except (KeyError, TypeError, ValueError):
        return None
    et = _parse_time(pos.get("entry_time", "") or "")
    if et is None:
        return None
    if et.tzinfo is None:
        et = et.replace(tzinfo=ET)
    seq = []  # (bar index, momentum) for the entry bar + post-entry bars
    mom = _ttm_momentum_series(bars)
    closes = []
    for i, b in enumerate(bars or []):
        t = b.get("t")
        if isinstance(t, str):
            t = _parse_time(t)
        if t is None:
            continue
        if t.tzinfo is None:
            t = t.replace(tzinfo=timezone.utc)
        try:
            closes.append((i, float(b["c"])))
        except (KeyError, TypeError, ValueError):
            continue
        if t + timedelta(minutes=5) <= et:
            if mom[i] is not None:
                seq = [(i, mom[i])]  # keep only the entry bar's value
            continue
        if mom[i] is not None:
            seq.append((i, mom[i]))
    close_by_idx = dict(closes)
    for k in range(1, len(seq)):
        i, m = seq[k]
        _, pm = seq[k - 1]
        if side == 1:
            if pm >= 0 and m < 0:
                return close_by_idx.get(i)  # momentum crossed zero
            if k >= 2 and m < pm < seq[k - 2][1]:
                return close_by_idx.get(i)  # two consecutive declines
        else:
            if pm <= 0 and m > 0:
                return close_by_idx.get(i)  # momentum crossed zero
            if k >= 2 and m > pm > seq[k - 2][1]:
                return close_by_idx.get(i)  # two consecutive rises
    return None

# ---------------------------------------------------------------- target resolution (round two, items 1-3)
# A signal's take-profit is resolved ONCE, from one source, and the
# same value is used for the cost check and the submitted order.
# - validate_target() refuses any TP equal to the entry or on the wrong
#   side, in BOTH the signal path and submit_bracket(), so a no-target
#   signal can never become a bracket whose TP sits at the entry price
#   (which would close the trade the moment it opened).

def validate_target(entry, side, target_price):
    """Raises ValueError if a take-profit is invalid: equal to the entry
    or on the wrong side (long TP at/below entry, short TP at/above
    entry). None (no fixed TP) is valid — the trade then runs on its
    stop / trail / decay."""
    if target_price is None:
        return True
    tp = float(target_price)
    if side == 1 and tp <= entry:
        raise ValueError(f"invalid take-profit ${tp:.2f} for LONG entry "
                         f"${entry:.2f} (TP must be above entry)")
    if side == -1 and tp >= entry:
        raise ValueError(f"invalid take-profit ${tp:.2f} for SHORT entry "
                         f"${entry:.2f} (TP must be below entry)")
    return True


def validate_stop(entry, side, stop_price, last_price=None, min_gap=0.01):
    """Raises ValueError if a stop is invalid. The stop must sit on the
    correct side of the entry (long: below, short: above), and — when
    the freshest price is known — at least min_gap on the correct side
    of THAT price too. 2026-11-09 14:55: a bracket was rejected by
    Alpaca because the price had moved to $163.08 after the signal
    bar, leaving the $163.09 stop above the current price. The signal
    path checks this against the latest trade before submitting (and
    skips the signal for a retry next run); submit_bracket() enforces
    the entry-side half as a hard guard. None last_price means 'price
    unknown' — only the entry-side check applies (fail-open)."""
    stop = float(stop_price)
    if side == 1 and stop >= entry:
        raise ValueError(f"invalid stop ${stop:.2f} for LONG entry "
                         f"${entry:.2f} (stop must be below entry)")
    if side == -1 and stop <= entry:
        raise ValueError(f"invalid stop ${stop:.2f} for SHORT entry "
                         f"${entry:.2f} (stop must be above entry)")
    if last_price is not None:
        last = float(last_price)
        if side == 1 and stop > last - min_gap:
            raise ValueError(f"invalid stop ${stop:.2f} for LONG: last "
                             f"price ${last:.2f} is already at/below it "
                             f"(stop must be >= ${min_gap:.2f} below last)")
        if side == -1 and stop < last + min_gap:
            raise ValueError(f"invalid stop ${stop:.2f} for SHORT: last "
                             f"price ${last:.2f} is already at/above it "
                             f"(stop must be >= ${min_gap:.2f} above last)")
    return True


def _cent_ceil(x):
    """Smallest whole-cent price >= x (float-error tolerant)."""
    return math.ceil(x * 100 - 1e-6) / 100.0


def _cent_floor(x):
    """Largest whole-cent price <= x (float-error tolerant)."""
    return math.floor(x * 100 + 1e-6) / 100.0


def bracket_submit_prices(entry, side, stop_price, target_price):
    """The prices a bracket order actually submits, normalized so the
    values VALIDATED are the values SENT (2026-11-13 ACHR + CAT 422s).
    Alpaca requires a bracket stop to sit at least $0.01 from the base
    (entry) price: stop_price >= base + 0.01 for a short, <= base -
    0.01 for a long. submit_bracket() used to validate the UNROUNDED
    stop and then submit round(stop, 2) — when the signal's stop sat a
    fraction of a cent past the entry (a ~$4 stock like ACHR, or a
    low-volatility name like CAT), the rounding shrank the gap below
    $0.01 and Alpaca rejected the bracket with 42210000. Here the stop
    (and the target — same validate-then-round seam) is moved to the
    NEAREST LEGAL whole cent: rounding goes away from the entry, never
    toward it, and the $0.01 minimum gap is enforced on the submitted
    value itself. For ordinary cent-clean prices this is a no-op.
    Callers validate the raw prices first (a wrong-side stop is still
    refused, never silently moved) and validate the normalized prices
    again before submitting. Returns (stop_submit, target_submit);
    target_submit is None when the signal has no fixed TP."""
    entry = float(entry)
    stop = float(stop_price)
    if side == -1:
        stop_submit = _cent_ceil(max(stop, entry + 0.01))
    else:
        stop_submit = _cent_floor(min(stop, entry - 0.01))
    if target_price is None:
        return stop_submit, None
    target = float(target_price)
    if side == -1:
        target_submit = _cent_floor(min(target, entry - 0.01))
    else:
        target_submit = _cent_ceil(max(target, entry + 0.01))
    return stop_submit, target_submit


def resolve_target(sig, sleeve, cfg):
    """Single source of truth for a signal's take-profit. Priority:
    1. An explicit target price carried on the signal by the expert
       (Brooks range midpoint, Dalton opposite value edge) — the exact
       price _rr_ok() checked, so the checked target and the submitted
       target are the same number.
    2. The expert's own tp_r (Lien fader / Lien zeros: 2.0R).
    3. The SLEEVE's configured TP — day/scalp 2.5R
       (hedge_fund_overlay.take_profit_r_day), swing 2.0R
       (sleeves.swing.take_profit_r). The day target no longer leaks
       into the swing path (item 2).
    4. None — no fixed TP; the trade runs on stop / trail / decay.
       Only reached when the sleeve has no configured TP.
    Returns (target_price, tp_r); tp_r is None when there is no fixed TP.
    Raises ValueError if the resolved target is invalid (item 1)."""
    entry, stop, side = sig["entry"], sig["stop"], sig["side"]
    stop_dist = abs(entry - stop)
    if sig.get("no_target"):
        # Priority 0 (2026-11-21, orb5): the expert's frozen design
        # has NO profit target — winners run to the sleeve exit.
        # Only a signal that explicitly carries no_target reaches
        # this branch. DESIGN REPAIR 2026-11-29 (audit S1): the
        # research engines whose designs carry tp_r = None (connors,
        # vcp, pairs, eod_reversal, gap_and_go, late_day_cont,
        # crabel_nr7, williams_vol, holy_grail, reversal_15m,
        # williams_oops, and the Velez engines via velez_helpers when
        # tp_r is None) now set it, so the sleeve TP below is no
        # longer silently substituted for their designed no-target
        # exits. Returns the framework's no-target convention:
        # (None, None) -> submit_bracket sends an entry+stop OTO,
        # never a TP leg.
        return None, None
    if sig.get("target") is not None:
        tp = float(sig["target"])
        validate_target(entry, side, tp)
        return tp, (abs(tp - entry) / stop_dist if stop_dist else None)
    if sig.get("tp_r") is not None:
        tp_r = float(sig["tp_r"])
        tp = entry + side * tp_r * stop_dist
        validate_target(entry, side, tp)
        return tp, tp_r
    if sleeve == "swing":
        tp_r = ((cfg.get("sleeves", {}) or {}).get("swing", {}) or {}).get("take_profit_r")
    else:
        tp_r = ((cfg.get("hedge_fund_overlay", {}) or {}).get("take_profit_r_day"))
    if tp_r is None:
        # No fixed TP configured for this sleeve: the trade runs on
        # stop / trail / decay (submit_bracket sends entry+stop only).
        return None, None
    tp_r = float(tp_r)
    tp = entry + side * tp_r * stop_dist
    validate_target(entry, side, tp)
    return tp, tp_r


def tradeable_symbols(cfg):
    """Watchlist minus the filter symbol(s). The SPY filter symbol is
    never a tradeable: on 2026-11-09 the bot traded SPY itself (paper
    day LONG x5 via crabel_nr7) because SPY sits in the watchlist and
    nothing excluded it. The filter symbol still feeds the SPY filter,
    the RS ranks and the news gate — it just never becomes a position."""
    spy_cfg = (cfg.get("spy_filter", {}) or {})
    filter_syms = set(spy_cfg.get("filter_symbols", []) or [])
    filter_syms.add(spy_cfg.get("symbol", "SPY"))
    return [s for s in (cfg.get("watchlist", []) or []) if s not in filter_syms]


# Order statuses: a stop that Alpaca reports as HELD is live (it was
# invisible to the old open-orders scan, which is how the 2026-11-09
# BRK.B / JNJ / AAPL stops went 'missing'). PENDING_CANCEL is not live
# protection — the cancel is already in flight.
_LIVE_ORDER_STATUSES = {"NEW", "PARTIALLY_FILLED", "HELD", "ACCEPTED",
                        "PENDING_NEW"}
# Terminal for cancel purposes: nothing live under this id any more.
# FILLED is deliberately NOT here — a filled leg means the position may
# already be closed, so a close must abort, not proceed.
_TERMINAL_ORDER_STATUSES = {"CANCELED", "REPLACED", "EXPIRED"}


def _order_status(order):
    return _norm_status(getattr(order, "status", ""))


def resolve_live_order(broker, order_id, _depth=0):
    """Follow one order id to the live order behind it, by direct
    get_order_by_id (never the open-orders list — HELD legs are
    invisible there). A stop replace retires the old id as REPLACED
    and mints a new one (replaced_by); the tracked id then points at a
    dead order while the live stop is missed. Returns
    (live, order_id, stop_price). Any read failure counts as 'not
    verified' (False) — fail-closed, never assumed protected."""
    if not order_id or _depth > 3:
        return False, None, None
    try:
        o = broker.get_order(order_id)
    except Exception:
        return False, None, None
    if o is None:
        return False, None, None
    status = _order_status(o)
    if status in _LIVE_ORDER_STATUSES:
        try:
            price = float(getattr(o, "stop_price", None))
        except Exception:
            price = None
        return True, str(getattr(o, "id", order_id)), price
    if status == "REPLACED":
        nxt = getattr(o, "replaced_by", None)
        if nxt is None and isinstance(o, dict):
            nxt = o.get("replaced_by")
        if nxt:
            return resolve_live_order(broker, str(nxt), _depth + 1)
    return False, None, None


def verify_stop_on_broker(broker, symbol, tracked_id=None):
    """Round-two fix (item 4), hardened 2026-11-09: confirm a stop order
    actually exists on the broker for a symbol. Returns
    (exists, stop_order_id, stop_price). The tracked stop id is
    resolved DIRECTLY first (follows REPLACED chains, treats HELD as
    live); only if that fails does it fall back to scanning the
    broker's open stop orders. Any failure to READ the broker counts
    as 'not verified' (False) — fail-closed, never assumed protected."""
    if tracked_id:
        live, oid, price = resolve_live_order(broker, tracked_id)
        if live:
            return True, oid, price
    try:
        orders = broker.open_stop_orders(symbol)
    except Exception:
        return False, None, None
    for o in orders:
        if str(getattr(o, "symbol", "")) != symbol:
            continue
        price = getattr(o, "stop_price", None)
        try:
            price = float(price) if price is not None else None
        except Exception:
            price = None
        return True, str(getattr(o, "id", "")), price
    return False, None, None

def swing_should_carry(bars, side):
    """Swing carryover: carry to the next day if warranted — price still
    on the right side of EMA20 and the trade has not hit stop/TP.
    Returns True to carry, False to exit at the next open."""
    from experts import ema
    closes = [float(b["c"]) for b in bars]
    e20 = ema(closes, 20)
    if e20 is None or not closes:
        return False
    last = closes[-1]
    return last > e20 if side == 1 else last < e20

# ---------------------------------------------------------------- data

def fetch_bars(symbol, timeframe, broker, use_real, cfg=None):
    """Returns (bars, source). Bars are dicts {t, o, h, l, c, v},
    oldest first, COMPLETED bars only (a bar whose interval has not
    finished yet is dropped). Real bars use feed=iex explicitly and a
    start/end window — never a bare limit=100 with no start, which
    returned stale bars in the past."""
    if not use_real:
        return synthetic_bars(symbol, timeframe=timeframe), "SYNTHETIC"
    from alpaca.data.historical import StockHistoricalDataClient
    from alpaca.data.requests import StockBarsRequest
    from alpaca.data.timeframe import TimeFrame, TimeFrameUnit
    from alpaca.data.enums import DataFeed
    key, secret = alpaca_keys_from_env()
    client = StockHistoricalDataClient(key, secret)
    data_cfg = (cfg or {}).get("data", {}) or {}
    now = datetime.now(timezone.utc)
    if timeframe == "5min":
        tf = TimeFrame(5, TimeFrameUnit.Minute)
        days = int(data_cfg.get("history_days_5min", 5))
        delta = timedelta(minutes=5)
    else:
        tf = TimeFrame(1, TimeFrameUnit.Day)
        days = int(data_cfg.get("history_days_daily", 90))
        delta = timedelta(days=1)
    start = now - timedelta(days=days)
    req = StockBarsRequest(symbol_or_symbols=symbol, timeframe=tf,
                           start=start, end=now, limit=2000,
                           feed=DataFeed.IEX)
    df = _retry(lambda: client.get_stock_bars(req), f"get_stock_bars({symbol})").df
    out = []
    if df is not None and len(df):
        df = df.reset_index()
        for _, r in df.iterrows():
            ts = r["timestamp"]
            ts = ts.to_pydatetime() if hasattr(ts, "to_pydatetime") else ts
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            if ts + delta > now:
                continue  # incomplete bar — the current interval is not done
            out.append({"t": ts, "o": float(r["open"]), "h": float(r["high"]),
                        "l": float(r["low"]), "c": float(r["close"]),
                        "v": float(r["volume"])})
    out.sort(key=lambda b: b["t"])
    return out, "ALPACA"


def fetch_bars_multi(symbols, timeframe, broker, use_real, cfg=None):
    """Batched fetch_bars: ONE StockBarsRequest for the whole symbol list
    instead of one request per symbol (2026-11-11 run-timeout fix — a run
    was making ~120 sequential data calls and slow-API runs crossed the
    120s invocation limit). Returns ({symbol: bars}, source) with exactly
    the bar dicts fetch_bars returns: same IEX feed, same start/end
    window, same completed-bar filter. Pure transport — no strategy,
    signal, or sizing logic lives here.

    Falls back to the per-symbol fetch_bars loop on ANY batch failure,
    and whenever real keys are not in the environment: the test suites
    monkeypatch fetch_bars itself and run keyless, so they must keep
    seeing the per-symbol path they patched."""
    symbols = list(symbols)
    if not symbols:
        return {}, "ALPACA"
    if not use_real:
        out = {}
        for s in symbols:
            b, _src = fetch_bars(s, timeframe, broker, use_real, cfg)
            out[s] = b
        return out, "SYNTHETIC"
    key, secret = alpaca_keys_from_env()
    if not key or not secret:
        out = {}
        for s in symbols:
            b, _src = fetch_bars(s, timeframe, broker, use_real, cfg)
            out[s] = b
        return out, "ALPACA"
    try:
        from alpaca.data.historical import StockHistoricalDataClient
        from alpaca.data.requests import StockBarsRequest
        from alpaca.data.timeframe import TimeFrame, TimeFrameUnit
        from alpaca.data.enums import DataFeed
        client = StockHistoricalDataClient(key, secret)
        data_cfg = (cfg or {}).get("data", {}) or {}
        now = datetime.now(timezone.utc)
        if timeframe == "5min":
            tf = TimeFrame(5, TimeFrameUnit.Minute)
            days = int(data_cfg.get("history_days_5min", 5))
            delta = timedelta(minutes=5)
        else:
            tf = TimeFrame(1, TimeFrameUnit.Day)
            days = int(data_cfg.get("history_days_daily", 90))
            delta = timedelta(days=1)
        start = now - timedelta(days=days)
        # NO limit here: on a multi-symbol request the limit is a TOTAL
        # cap across all symbols (verified 2026-11-11: limit=2000 returned
        # only the first ~13 symbols' daily bars, the rest empty). With no
        # limit the SDK paginates and returns every symbol's full window.
        req = StockBarsRequest(symbol_or_symbols=symbols, timeframe=tf,
                               start=start, end=now,
                               feed=DataFeed.IEX)
        df = _retry(lambda: client.get_stock_bars(req),
                    "get_stock_bars(multi)").df
        grouped = {s: [] for s in symbols}
        if df is not None and len(df):
            df = df.reset_index()
            for _, r in df.iterrows():
                sym = r["symbol"]
                if sym not in grouped:
                    continue
                ts = r["timestamp"]
                ts = ts.to_pydatetime() if hasattr(ts, "to_pydatetime") else ts
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=timezone.utc)
                if ts + delta > now:
                    continue  # incomplete bar — same filter as fetch_bars
                grouped[sym].append({"t": ts, "o": float(r["open"]),
                                     "h": float(r["high"]),
                                     "l": float(r["low"]),
                                     "c": float(r["close"]),
                                     "v": float(r["volume"])})
        for s in grouped:
            grouped[s].sort(key=lambda b: b["t"])
        return grouped, "ALPACA"
    except Exception:  # noqa: BLE001 - any batch failure -> per-symbol path
        out = {}
        for s in symbols:
            b, _src = fetch_bars(s, timeframe, broker, use_real, cfg)
            out[s] = b
        return out, "ALPACA"

# ---------------------------------------------------------------- state reconciliation
# Realized P&L is reconstructed from the BROKER's own order fills
# (alpaca-py 0.44.0 has no account-activities endpoint, so fills are
# read from closed orders). Only Muse1's tracked positions count toward
# the daily loss cap — other bots' orders on a shared account are not
# Muse1's P&L. Once the bot runs on its own paper account (item 6),
# every order on the account is Muse1's.

def _order_status(o):
    return _norm_status(getattr(o, "status", ""))

def _filled(o):
    try:
        return float(getattr(o, "filled_qty", 0) or 0), float(getattr(o, "filled_avg_price", 0) or 0)
    except Exception:
        return 0.0, 0.0

def reconcile_state(state, broker_positions, broker, notes):
    """Sync state positions with the broker. Fills update entry/qty/1R;
    closed positions realize P&L from the closing order's fill and are
    removed; a position that vanished with no closing fill is flagged
    CLOSED-UNKNOWN (removed, NOT counted in day P&L). Returns nothing;
    mutates state and appends to notes."""
    for sym, pos in list(state.get("positions", {}).items()):
        bp = broker_positions.get(sym)
        if bp is not None:
            # Entry fill check (first run after submission).
            if pos.get("entry_order_id") and not pos.get("entry_filled"):
                try:
                    o = broker.get_order(pos["entry_order_id"])
                    fq, fa = _filled(o)
                    if "FILLED" in _order_status(o) and fq > 0 and fa > 0:
                        pos["entry"] = fa
                        pos["qty"] = int(fq)
                        pos["one_r"] = abs(fa - pos["stop_price"])
                        pos["entry_filled"] = True
                        notes.append(f"{sym}: entry filled {int(fq)} @ ${fa:.2f}")
                    elif any(s in _order_status(o) for s in ("CANCELED", "REJECTED", "EXPIRED")):
                        notes.append(f"{sym}: entry order {_order_status(o)} — dropping tracked position")
                        del state["positions"][sym]
                except Exception as e:  # noqa: BLE001 - noted, position kept
                    notes.append(f"{sym}: could not verify entry order: {e}")
            continue
        # Position is gone from the broker: find the closing fill.
        # First reconcile the ENTRY fill if it was never confirmed —
        # a position that opened AND closed entirely between runs
        # (e.g. a 15:55 placement whose DAY stop leg filled before
        # the next run: the Day 9 NFLX stale-flag case, 2026-11-20)
        # would otherwise realize P&L off the placement-time
        # reference entry/qty/1R instead of the broker's actual
        # fills, breaking this function's own contract above
        # ("Realized P&L is reconstructed from the BROKER's own
        # order fills" — on BOTH sides of the trade).
        if pos.get("entry_order_id") and not pos.get("entry_filled"):
            try:
                eo = broker.get_order(pos["entry_order_id"])
                efq, efa = _filled(eo)
                if "FILLED" in _order_status(eo) and efq > 0 and efa > 0:
                    pos["entry"] = efa
                    pos["qty"] = int(efq)
                    pos["one_r"] = abs(efa - pos["stop_price"])
                    pos["entry_filled"] = True
                    notes.append(f"{sym}: entry fill reconciled at close "
                                 f"{int(efq)} @ ${efa:.2f}")
            except Exception as e:  # noqa: BLE001 - noted, placeholder kept
                notes.append(f"{sym}: could not verify entry order at "
                             f"close: {e}")
        realized = None
        for key in ("target_order_id", "stop_order_id", "close_order_id"):
            oid = pos.get(key)
            if not oid:
                continue
            try:
                o = broker.get_order(oid)
            except Exception:
                continue
            fq, fa = _filled(o)
            if "FILLED" in _order_status(o) and fq > 0 and fa > 0:
                realized = (fa - pos["entry"]) * fq * pos["side"]
                notes.append(f"{sym}: closed via {key} @ ${fa:.2f}, realized ${realized:.2f}")
                break
        if realized is not None:
            state["day_pnl_dollars"] = round(state.get("day_pnl_dollars", 0.0) + realized, 2)
            # The bot's own per-engine close record for the day, in
            # the order closes are recorded here — the bad_day_throttle
            # / hot-streak boost input (owner-directed 2026-11-17).
            # A close counts on the day it is recorded; CLOSED-UNKNOWN
            # positions (no closing fill above) are never recorded.
            state.setdefault("day_closes", []).append(
                {"expert": pos.get("expert", "unknown"), "symbol": sym,
                 "pnl": round(realized, 2)})
            # Pairs stop-out cooldown (owner repair 2026-12-03): a
            # pairs leg closed by its BROKER STOP — the closing fill
            # was found under stop_order_id, not a target fill and
            # not a hook / market close (close_order_id) — may not
            # be re-entered in the same name for the rest of this
            # session. Recorded against state["day"], the session
            # this close is reconciled in (rollover runs before
            # reconcile in main(), so that is today). Recording is
            # unconditional bookkeeping; the entry gate in run_once
            # is what enforces it (and carries the config undo).
            if key == "stop_order_id" and pos.get("expert") == "pairs":
                _cd = state.get("pairs_stopout_cooldown")
                if not isinstance(_cd, dict):
                    _cd = {}
                    state["pairs_stopout_cooldown"] = _cd
                _cd[sym] = state.get("day")
                notes.append(
                    f"{sym}: pairs stop-out — same-session re-entry "
                    f"cooldown set for {state.get('day')} "
                    f"(owner repair 2026-12-03)")
            risk_dollars = pos["one_r"] * pos["qty"]
            if risk_dollars > 0:
                state["day_pnl_r"] = round(state.get("day_pnl_r", 0.0) + realized / risk_dollars, 3)
            del state["positions"][sym]
        else:
            notes.append(f"{sym}: position gone from broker, no closing fill "
                         f"found — CLOSED-UNKNOWN, removed from tracking, NOT "
                         f"counted in day P&L")
            del state["positions"][sym]

def adopt_broker_positions(state, broker_positions, broker, broker_open_orders, notes):
    """Round-two fix (item 5) + deploy setup (item 7b): reconcile against
    ALL broker positions, not just state.json. Any position the broker
    shows that state does not know about is ADOPTED (never ignored), so
    the bot cannot trade against a position it does not know exists.
    Two paths:
    1. Muse1 positions — a filled entry order carries a muse1-
       client_order_id: adopt with the fill entry; recover the stop /
       target leg ids (and prices) from the order's legs when present.
    2. Any OTHER broker position (another bot's, or a pre-existing one
       such as the parent-placed MSFT short): adopt as PROTECTED with
       the broker's entry price (avg_entry_price) — monitor-only, never
       managed, so the bot never cancels or replaces another bot's
       orders. one_r is derived from an open stop order for the symbol
       when one exists, so the position can actually be monitored
       (without a discoverable stop one_r stays 0 and management is
       skipped with a note, as before).
    Adopted positions block new orders on their symbol (duplicate
    check). The VM copy adopts the MSFT short from the broker on its
    first run this way — never from a file (state.json is never pushed).
    A failure to read closed orders aborts adoption for this run
    (fail-closed); the duplicate check still sees broker_positions."""
    open_stops = {}
    for o in broker_open_orders or []:
        sym = str(getattr(o, "symbol", "") or "")
        otype = str(getattr(o, "order_type", "") or "").lower()
        if sym and "stop" in otype:
            sp = getattr(o, "stop_price", None)
            try:
                sp = float(sp) if sp is not None else None
            except Exception:
                sp = None
            if sp is not None:
                open_stops.setdefault(sym, (str(getattr(o, "id", "")), sp))
    for sym, bp in broker_positions.items():
        if sym in state["positions"]:
            continue
        qty = int(abs(float(getattr(bp, "qty", 0) or 0)))
        if qty <= 0:
            continue
        side = 1 if str(getattr(bp, "side", "long")).lower().startswith("l") else -1
        # --- path 1: Muse1's own position (muse1- client_order_id).
        adopted = None
        try:
            orders = broker.closed_orders(limit=20)
        except Exception:
            notes.append(f"{sym}: could not read closed orders — adoption "
                         f"skipped this run; broker position still blocks "
                         f"new orders on {sym}")
            continue
        for o in orders:
            cid = str(getattr(o, "client_order_id", "") or "")
            if not cid.startswith("muse1-"):
                continue
            if str(getattr(o, "symbol", "")) != sym:
                continue
            fq, fa = _filled(o)
            if "FILLED" not in _order_status(o) or fq <= 0 or fa <= 0:
                continue
            if qty != int(fq):
                continue
            stop_price = target_price = None
            stop_id = target_id = None
            for leg in getattr(o, "legs", None) or []:
                lt = str(getattr(leg, "order_type", "") or "").lower()
                if "stop" in lt:
                    stop_id = str(getattr(leg, "id", ""))
                    try:
                        stop_price = float(getattr(leg, "stop_price", 0) or 0)
                    except Exception:
                        stop_price = None
                elif "limit" in lt:
                    target_id = str(getattr(leg, "id", ""))
                    try:
                        target_price = float(getattr(leg, "limit_price", 0) or 0)
                    except Exception:
                        target_price = None
            # Fall back to the live open stop order if the legs are gone.
            if stop_price is None and sym in open_stops:
                stop_id, stop_price = open_stops[sym]
            one_r = abs(fa - stop_price) if stop_price else 0.0
            adopted = {
                "symbol": sym, "side": side, "qty": qty, "entry": fa,
                "one_r": one_r, "stop_price": stop_price or 0.0,
                "target_price": target_price,
                "sleeve": "unknown", "expert": "adopted",
                "entry_order_id": str(o.id), "entry_filled": True,
                "stop_order_id": stop_id, "target_order_id": target_id,
                "peak": fa, "bars_held": 0, "adopted": True,
                "entry_time": datetime.now(ET).isoformat(),
            }
            notes.append(f"{sym}: adopted broker position into state "
                         f"(muse1 order {cid}, entry ${fa:.2f}"
                         + (f", stop ${stop_price:.2f}, 1R ${one_r:.2f})"
                            if stop_price else ", no stop found)"))
            break
        if adopted is not None:
            state["positions"][sym] = adopted
            continue
        # --- path 2: unknown broker position — adopt as PROTECTED,
        # monitor-only, with the broker's own entry price.
        try:
            entry = float(getattr(bp, "avg_entry_price", 0) or 0)
        except Exception:
            entry = 0.0
        if entry <= 0:
            notes.append(f"{sym}: broker position with no usable entry "
                         f"price — NOT adopted, but new orders on {sym} "
                         f"are still blocked")
            continue
        stop_id, stop_price = open_stops.get(sym, (None, None))
        one_r = abs(entry - stop_price) if stop_price else 0.0
        state["positions"][sym] = {
            "symbol": sym, "side": side, "qty": qty, "entry": entry,
            "one_r": one_r, "stop_price": stop_price or 0.0,
            "target_price": None,
            "sleeve": "unknown", "expert": "adopted-unknown",
            "entry_filled": True,
            "stop_order_id": stop_id,
            "peak": entry, "bars_held": 0, "adopted": True,
            "protected": True, "adopted_unknown": True,
            "entry_time": datetime.now(ET).isoformat(),
        }
        notes.append(f"{sym}: adopted UNKNOWN broker position into state "
                     f"as PROTECTED (monitor-only, entry ${entry:.2f}"
                     + (f", open stop ${stop_price:.2f}, 1R ${one_r:.2f})"
                        if stop_price else ", no open stop found)"))


def adopt_muse1_positions(state, broker_positions, broker, broker_open_orders=None, notes=None):
    """Backwards-compatible alias for adopt_broker_positions (old name,
    old call shape). Prefer adopt_broker_positions directly."""
    return adopt_broker_positions(state, broker_positions, broker,
                                  broker_open_orders or [], notes or [])

# ---------------------------------------------------------------- position management
# Runs BEFORE any new scan, every run. Enforces, for Muse1 positions:
# breakeven move (+1R), stair trail (replaces the stop leg), signal
# decay, max hold (scalp 30 min), swing 2R/EMA exits, and the 15:50 ET
# day flatten. PROTECTED pre-existing positions (the MSFT short) are
# monitored only — their orders are never cancelled or replaced.

def _parse_time(s):
    try:
        return datetime.fromisoformat(s)
    except Exception:
        return None

def manage_positions(cfg, broker, state, dry_run, now_et, flatten_et,
                     notes, brain_flip_armed=None):
    """Returns a list of action strings. In dry-run mode nothing is
    submitted, replaced or cancelled — actions are reported as WOULD."""
    actions = []
    if not state.get("positions"):
        return actions
    overlay = cfg.get("hedge_fund_overlay", {}) or {}
    be_after = float(overlay.get("breakeven_after_r", 1.0))
    time_exit_bars = int(overlay.get("time_exit_bars", 12))
    fh, fm = _parse_hhmm(flatten_et)
    flatten_dt = now_et.replace(hour=fh, minute=fm, second=0, microsecond=0)
    try:
        broker_pos = broker.positions()
    except Exception as e:  # noqa: BLE001 - fail-closed: no management on bad read
        raise RuntimeError(f"manage_positions: broker positions read failed: {e}")

    # --- SPY-FLIP EXIT run state (OWNER OVERRIDE 2026-12-02;
    # SPY_FLIP_EXIT_SPEC.md): on runs landing on a completed
    # 15-minute bar boundary (ET minute :00/:15/:30/:45), read
    # SPY's signed day return ONCE here and apply it per position
    # in the loop below (day/scalp sleeves only). FAIL-OPEN: an
    # unusable SPY read leaves _spy_flip_pct None, the per-position
    # check never fires, and a loud note is printed — no position
    # is ever closed on a bad read. Off-boundary runs and a
    # disabled/missing config skip the check entirely.
    _spy_flip_cfg = cfg.get("spy_flip_exit", {}) or {}
    _spy_flip_on = bool(_spy_flip_cfg.get("enabled", False)) \
        and now_et.minute % 15 == 0
    # REGIME BRAIN flip-arm gate (Phase 2, OWNER OVERRIDE
    # 2026-12-09): brain_flip_armed is the live brain posture's
    # flip_armed flag for this run (None = brain has no opinion —
    # disabled/failed open — and the flip behaves exactly as
    # before). False (RANGE / WHIPSAW postures) suppresses the
    # flip check for the whole run; every other exit in this
    # function is untouched.
    if brain_flip_armed is False and _spy_flip_on:
        _spy_flip_on = False
        notes.append("SPY-FLIP EXIT: disarmed this run by regime "
                     "brain posture (no flip closes)")
    try:
        _spy_flip_band = float(_spy_flip_cfg.get("band_pct", 0.15))
    except (TypeError, ValueError):
        _spy_flip_band = 0.15
    _spy_flip_pct = None
    if _spy_flip_on:
        try:
            _sf_bars, _ = fetch_bars("SPY", "5min", broker, True, cfg)
            _spy_flip_pct = spy_day_return_pct(_sf_bars)
        except Exception as e:  # noqa: BLE001 - fail-open, noted loudly
            _spy_flip_pct = None
            notes.append(f"SPY-FLIP EXIT: SPY bars fetch failed "
                         f"({e}) — no flip closes this run "
                         f"(fail-open)")
        if _spy_flip_pct is None and not any(
                n.startswith("SPY-FLIP EXIT:") for n in notes):
            notes.append("SPY-FLIP EXIT: SPY day return unusable "
                         "(missing/short bars) — no flip closes "
                         "this run (fail-open)")

    def _close(sym, pos, reason, broker_qty=None):
        """Cancel the bracket legs, then close at market. In dry-run,
        report only. Returns True if a close was submitted (or would be).

        2026-11-25 repair (NVDA): the close qty is clamped to the
        broker's actual position qty when the broker holds FEWER shares
        than state tracks. The NVDA velez_elephant short tracked 73
        shares while the broker position was 3 (netting on the shared
        paper account); Alpaca rejected every full-qty close with
        403 insufficient-qty (~33 runs) while price ran against the
        residual, and the position finally vanished CLOSED-UNKNOWN,
        uncounted. Closing the quantity that actually exists is the
        architecture's intent; a larger broker qty is never used
        (state qty stays the cap)."""
        if dry_run:
            actions.append(f"{sym}: WOULD CLOSE ({reason})")
            return True
        # 2026-11-27 repair (half-day flatten deadlock): if a close
        # order for this position was already submitted and is still
        # live at the broker, do NOT submit another. Alpaca holds the
        # full qty for the pending close, so every resubmission is
        # rejected 40310000 (insufficient qty, held_for_orders) —
        # on 2026-11-27 the 13:00 flatten's closes were submitted
        # after the early-close bell, never filled, and HIMS/META/
        # NEE/SO then retried and failed identically on every run
        # for over an hour. If the earlier close order is gone
        # (expired / cancelled unfilled), clear the pending flags
        # and fall through to a fresh close.
        if pos.get("close_pending") and pos.get("close_order_id"):
            _live, _live_id, _p = resolve_live_order(
                broker, pos["close_order_id"])
            if _live:
                actions.append(
                    f"{sym}: close already pending (order "
                    f"{pos['close_order_id']}) — not resubmitting "
                    f"({reason})")
                return True
            actions.append(
                f"{sym}: earlier close order "
                f"{pos['close_order_id']} no longer live — clearing "
                f"close_pending and retrying ({reason})")
            pos["close_pending"] = False
            pos["close_order_id"] = None
        close_qty = int(pos["qty"])
        if broker_qty:
            _bq = int(abs(int(broker_qty)))
            if 0 < _bq < close_qty:
                actions.append(f"{sym}: close qty clamped to broker "
                               f"position qty {_bq} (tracked {close_qty}) "
                               f"— tracked/broker qty mismatch")
                close_qty = _bq
        # Cancel legs first so the close cannot double-trade with a leg.
        for key in ("stop_order_id", "target_order_id"):
            oid = pos.get(key)
            if not oid:
                continue
            if key == "stop_order_id":
                # 2026-11-09 BRK.B: the tracked stop id was REPLACED by
                # a breakeven move, so cancelling the stale id aborted
                # the close. Follow the chain to the live stop first.
                live, live_id, _p = resolve_live_order(broker, oid)
                if live and live_id != oid:
                    pos["stop_order_id"] = live_id
                    oid = live_id
            ok, info = broker.cancel_order(oid)
            if not ok:
                actions.append(f"{sym}: ABORT close ({reason}) — could not "
                               f"cancel {key} {oid}: {info}")
                return False
        close_side = -pos["side"]  # order side that closes the position
        try:
            res = broker.close_market(sym, close_qty, close_side)
        except Exception as e:  # noqa: BLE001 - reported, position kept
            actions.append(f"{sym}: close order FAILED ({reason}): {e}")
            return False
        pos["close_order_id"] = res.get("order_id")
        pos["close_pending"] = True
        actions.append(f"{sym}: CLOSED ({reason}) — market order "
                       f"{res.get('order_id')} submitted, realized P&L on fill")
        return True

    def _move_stop(sym, pos, new_stop, reason, broker_qty=None):
        """Replace the stop leg. Round-two fix (item 4) — fail-safe, in
        order: (1) replace the leg; (2) if the replace fails, cancel it
        and re-submit a STANDALONE stop via broker.submit_stop(); (3)
        verify a stop exists on the broker afterwards; (4) if no stop
        can be confirmed, record the position in
        state["unprotected_positions"], say so loudly, and return False
        (run_once blocks new trades while any position is unprotected).
        A replace that reports success is still verified — a stop that
        cannot be found afterwards is treated the same as a failure.
        Dry-run reports only. Never touches a PROTECTED position's stop
        (the caller never calls this for protected positions)."""
        if dry_run:
            actions.append(f"{sym}: WOULD move stop to ${new_stop:.2f} ({reason})")
            return True
        oid = pos.get("stop_order_id")
        if not oid:
            actions.append(f"{sym}: cannot move stop ({reason}) — no stop order id")
            return False
        ok, info = broker.replace_stop(oid, new_stop)
        if ok:
            # The replace call returns the NEW order id in info: verify
            # THAT order directly. The old code ignored it and scanned
            # the open-orders list, where a HELD leg is invisible —
            # which is how a successful replace fell through to a
            # duplicate standalone stop on 2026-11-09.
            live, oid2, price2 = resolve_live_order(broker, info)
            if live:
                pos["stop_price"] = round(float(new_stop), 2)
                pos["stop_order_id"] = oid2
                state.get("unprotected_positions", {}).pop(sym, None)
                actions.append(f"{sym}: stop moved to ${new_stop:.2f} ({reason})")
                return True
            exists, oid2, price2 = verify_stop_on_broker(
                broker, sym, tracked_id=oid)
            if exists:
                pos["stop_price"] = round(float(new_stop), 2)
                if oid2:
                    pos["stop_order_id"] = oid2
                state.get("unprotected_positions", {}).pop(sym, None)
                actions.append(f"{sym}: stop moved to ${new_stop:.2f} ({reason})")
                return True
            actions.append(f"{sym}: stop replace reported success but no "
                           f"stop found on the broker — re-submitting a "
                           f"standalone stop")
        else:
            actions.append(f"{sym}: stop replace failed ({reason}): {info} — "
                           f"falling back to cancel + standalone stop")
        # Fallback: cancel the old leg (best effort), then submit a
        # standalone stop through the broker (retries + verification).
        ok2, info2 = broker.cancel_order(oid)
        if not ok2:
            # The old leg may still be live — check before declaring
            # the position unprotected.
            exists, oid2, price2 = verify_stop_on_broker(
                broker, sym, tracked_id=oid)
            if exists:
                actions.append(f"{sym}: stop move FAILED ({reason}) — replace "
                               f"failed and cancel failed ({info2}), but the "
                               f"old stop leg is still live at "
                               f"${price2:.2f} — position remains protected")
                return False
            actions.append(f"{sym}: stop move FAILED ({reason}) — replace "
                           f"failed and cancel failed ({info2}) and no stop "
                           f"leg is visible; attempting a standalone stop")
        else:
            # Cancel confirmed — but re-verify before submitting a
            # standalone stop: the replace may actually have succeeded
            # (e.g. the old id was already REPLACED), in which case a
            # live stop exists and a second one would double-protect.
            exists, oid2, price2 = verify_stop_on_broker(
                broker, sym, tracked_id=(info if ok else oid))
            if exists:
                pos["stop_order_id"] = oid2
                pos["stop_price"] = round(float(price2), 2)
                state.get("unprotected_positions", {}).pop(sym, None)
                actions.append(f"{sym}: stop already live at "
                               f"${price2:.2f} after failed replace "
                               f"({reason}) — adopted, no duplicate stop")
                return True
        # 2026-11-25 repair (NVDA): same qty clamp as _close — the
        # standalone-stop fallback submitted the tracked 73 shares
        # against a 3-share broker position and was rejected 403 on
        # every run, leaving the position flagged unprotected.
        stop_qty = int(pos["qty"])
        if broker_qty:
            _bq = int(abs(int(broker_qty)))
            if 0 < _bq < stop_qty:
                actions.append(f"{sym}: standalone stop qty clamped to "
                               f"broker position qty {_bq} (tracked "
                               f"{stop_qty}) — tracked/broker qty mismatch")
                stop_qty = _bq
        try:
            order = broker.submit_stop(sym, -pos["side"], stop_qty, new_stop)
            new_id = str(getattr(order, "id", "") or
                         (order.get("order_id") if isinstance(order, dict) else ""))
            if new_id:
                pos["stop_order_id"] = new_id
        except Exception as e:  # noqa: BLE001 - verified below, then recorded
            actions.append(f"{sym}: standalone stop submit failed ({reason}): {e}")
        # Final verification: is there a stop on the broker NOW?
        # (Resolves the just-submitted standalone stop id directly.)
        exists, oid2, price2 = verify_stop_on_broker(
            broker, sym, tracked_id=pos.get("stop_order_id"))
        if exists:
            pos["stop_order_id"] = oid2
            pos["stop_price"] = round(float(price2), 2)
            state.get("unprotected_positions", {}).pop(sym, None)
            actions.append(f"{sym}: stop re-established at ${price2:.2f} "
                           f"({reason}) after failed replace")
            return True
        # No stop can be confirmed: mark unprotected, block new trades.
        state.setdefault("unprotected_positions", {})[sym] = {
            "reason": f"stop move failed ({reason})",
            "since": now_et.isoformat(),
            "last_stop_price": pos.get("stop_price"),
        }
        actions.append(f"UNPROTECTED: {sym} has NO stop order on the broker "
                       f"after a failed stop move ({reason}) — new trades "
                       f"are BLOCKED until a stop is confirmed")
        return False

    for sym, pos in list(state["positions"].items()):
        bp = broker_pos.get(sym)
        if bp is None:
            continue  # reconciliation already handled the disappearance
        bp_qty = int(abs(float(getattr(bp, "qty", 0) or 0)))
        cur = float(getattr(bp, "current_price", pos["entry"]) or pos["entry"])
        entry, one_r, side = pos["entry"], pos["one_r"], pos["side"]
        if one_r <= 0:
            actions.append(f"{sym}: one_r is 0 (adopted position, no stop "
                           f"known) — management skipped, manual review needed")
            continue
        # Peak / bars held.
        peak = pos.get("peak", entry)
        peak = min(peak, cur) if side == -1 else max(peak, cur)
        pos["peak"] = peak
        peak_r = (entry - peak) / one_r if side == -1 else (peak - entry) / one_r
        pos["peak_r"] = round(peak_r, 3)
        et = _parse_time(pos.get("entry_time", "")) or now_et
        if et.tzinfo is None:
            et = et.replace(tzinfo=ET)
        minutes_held = max(0.0, (now_et - et.astimezone(ET)).total_seconds() / 60.0)
        pos["bars_held"] = int(minutes_held // 5) if pos.get("sleeve") != "swing" else int(minutes_held // (60 * 24))
        hard, trail = virtual_stop_levels(entry, one_r, side, peak)
        pos["trail_stop"] = trail

        # --- protected pre-existing position: monitor only, never touch.
        if pos.get("protected"):
            should_exit, reason, _, _ = virtual_exit_check(entry, one_r, side, cur, peak)
            if should_exit:
                actions.append(f"{sym} PROTECTED: {reason} at ${cur:.2f} — "
                               f"MANUAL ACTION REQUIRED (stop order is "
                               f"parent-placed; bot will not cancel/replace it)")
            else:
                actions.append(f"{sym} PROTECTED: holding, cur ${cur:.2f}, "
                               f"trail ${trail}, hard stop ${hard:.2f}, "
                               f"peak +{peak_r:.2f}R")
            continue

        # --- protection sweep (2026-11-30, owner-directed): a filled
        # position must never sit without a live stop on the broker.
        # The pre-fix no-target submit (order_class SIMPLE) silently
        # dropped its stop leg, and the stop-move machinery only
        # engages on a MOVE, so those positions ran unprotected all
        # session (TSLA/MSFT/GOOGL, 2026-11-30). Verify a live stop
        # exists; if none, place a standalone stop at the tracked
        # stop_price for the broker qty and record it. If price is
        # already past the stop, skip — the safety net below closes.
        if pos.get("stop_price") and not dry_run:
            _sp = float(pos["stop_price"])
            _past = (side == 1 and cur <= _sp) or (side == -1 and cur >= _sp)
            if not _past:
                _exists, _live_id, _live_px = verify_stop_on_broker(
                    broker, sym, tracked_id=pos.get("stop_order_id"))
                if _exists:
                    if _live_id and _live_id != pos.get("stop_order_id"):
                        pos["stop_order_id"] = _live_id
                    state.get("unprotected_positions", {}).pop(sym, None)
                else:
                    _sq = int(pos["qty"])
                    if 0 < bp_qty < _sq:
                        actions.append(
                            f"{sym}: protection sweep stop qty clamped "
                            f"to broker position qty {bp_qty} (tracked "
                            f"{_sq}) — tracked/broker qty mismatch")
                        _sq = bp_qty
                    try:
                        _ord = broker.submit_stop(
                            sym, -side, _sq, _sp,
                            client_order_id=(
                                f"muse1-{now_et.date().isoformat()}-{sym}-"
                                f"{pos.get('expert', 'unknown')}-stopfix"))
                        _nid = str(getattr(_ord, "id", "") or
                                   (_ord.get("order_id")
                                    if isinstance(_ord, dict) else ""))
                        if _nid:
                            pos["stop_order_id"] = _nid
                    except Exception as e:  # noqa: BLE001 - verified below
                        actions.append(
                            f"{sym}: protection sweep stop submit failed: {e}")
                    _ok, _oid2, _px2 = verify_stop_on_broker(
                        broker, sym, tracked_id=pos.get("stop_order_id"))
                    if _ok:
                        pos["stop_order_id"] = _oid2
                        state.get("unprotected_positions", {}).pop(sym, None)
                        actions.append(
                            f"{sym}: protection sweep placed standalone "
                            f"stop at ${_sp:.2f} — no live stop was on the "
                            f"broker for this filled position")
                    else:
                        state.setdefault("unprotected_positions", {})[sym] = {
                            "reason": "protection sweep: no live stop and "
                                      "standalone submit unconfirmed",
                            "since": now_et.isoformat(),
                            "last_stop_price": pos.get("stop_price"),
                        }
                        actions.append(
                            f"UNPROTECTED: {sym} has NO stop order on the "
                            f"broker — protection sweep could not confirm "
                            f"one; new trades are BLOCKED until a stop is "
                            f"confirmed")

        # --- safety net: price past the LIVE stop leg and still open.
        live_stop = pos.get("stop_price")
        if live_stop and ((side == -1 and cur >= live_stop) or (side == 1 and cur <= live_stop)):
            _close(sym, pos, f"price ${cur:.2f} past live stop ${live_stop:.2f} (broker leg missed)", broker_qty=bp_qty)
            continue
        # --- SPY-FLIP EXIT (OWNER OVERRIDE 2026-12-02;
        # SPY_FLIP_EXIT_SPEC.md): day/scalp positions only — swing
        # positions and pairs legs are EXCLUDED by the sleeve test;
        # close_pending positions are skipped (a close is already
        # working). _spy_flip_pct is read once per boundary run
        # above; None (fail-open) never fires. The close goes
        # through the same _close path as the 15:50 flatten
        # (bracket legs cancelled first, qty clamped to the broker
        # position), the position record is stamped so the daily
        # review can grade these closes separately, and the reason
        # carries the literal token spy_flip_exit plus the SPY
        # day % at trigger.
        if _spy_flip_pct is not None \
                and pos.get("sleeve") in ("day", "scalp") \
                and not pos.get("close_pending") \
                and spy_flip_exit_triggered(side, _spy_flip_pct,
                                            _spy_flip_band):
            pos["exit_reason"] = "spy_flip_exit"
            pos["spy_flip_spy_day_pct"] = round(_spy_flip_pct, 3)
            _close(sym, pos,
                   f"spy_flip_exit (SPY day {_spy_flip_pct:+.2f}% "
                   f"at trigger)", broker_qty=bp_qty)
            continue
        # --- williams_vbo BAILOUT exit (design exit, built
        # 2026-11-30; FAITHFUL_SCALP_BUILD_2026-11-30 item (f)2).
        # The design record (experts.py): "Bailout at the first
        # profitable close, stop = 50% of the prior bar's range. No
        # TP." The signal's exit_logic tag was stored on entry but
        # never consumed anywhere, so vbo positions exited only at
        # the broker stop or the 15:50 flatten (2026-11-30 design
        # audit, open item (b): 5 trades, 0 wins, -$29.87 on its
        # first live day — every one a stop-out). The rule lives in
        # williams_vbo_bailout_close() above; bars are fetch_bars'
        # COMPLETED 5-min bars. A bars failure skips the check for
        # this run only — the broker stop and the flatten still
        # govern, exactly as the research hooks fail.
        if pos.get("expert") == "williams_vbo":
            _bail_px = None
            try:
                _vbars, _ = fetch_bars(sym, "5min", broker, True, cfg)
                _bail_px = williams_vbo_bailout_close(pos, _vbars)
            except Exception as e:  # noqa: BLE001 - check skipped, stop/flatten still govern
                notes.append(f"{sym}: williams_vbo bailout check "
                             f"skipped: {e}")
            if _bail_px is not None:
                _close(sym, pos,
                       f"williams_vbo bailout — first profitable "
                       f"5-min close ${_bail_px:.2f} vs entry "
                       f"${entry:.2f} (design exit)", broker_qty=bp_qty)
                continue
        # --- velez_tails 20-MA TARGET exit (design target, built
        # 2026-12-02 under the owner's book-optimization order;
        # Velez & Capra ch. 11 / VELEZ_SYSTEMS_SPEC engine 5: the
        # source target is contextual — "next resistance / the
        # 20 MA" — with tp_r = None). Until this build the declared
        # target had no mechanism at all: tails positions exited on
        # the broker stop, the shared decay / breakeven / stair
        # machinery (which truncates winners well short of the MA
        # target while losers take the full wide tail-bar stop —
        # the engine's record, n=11, avg R -0.129 despite PF 1.03,
        # is that machinery's record, not the design's), or the
        # 15:50 flatten. The rule lives in
        # velez_tails_ma_target_close() above; bars are fetch_bars'
        # COMPLETED 5-min bars. A bars failure skips the check for
        # this run only — the broker stop and the flatten still
        # govern, exactly as the research hooks fail. velez_tails is
        # also exempted from the shared decay / breakeven / stair
        # machinery below (design_no_shared_exits) so the design
        # exit can actually be reached, on the 2026-11-29 audit D2
        # pattern for design-exit engines.
        if pos.get("expert") == "velez_tails":
            _ma_px = None
            try:
                _tbars, _ = fetch_bars(sym, "5min", broker, True, cfg)
                _ma_px = velez_tails_ma_target_close(pos, _tbars)
            except Exception as e:  # noqa: BLE001 - check skipped, stop/flatten still govern
                notes.append(f"{sym}: velez_tails 20-MA target check "
                             f"skipped: {e}")
            if _ma_px is not None:
                _close(sym, pos,
                       f"velez_tails 20-MA target — completed 5-min "
                       f"close ${_ma_px:.2f} reached the 20 MA "
                       f"(design target)", broker_qty=bp_qty)
                continue
        # --- bollinger_squeeze CARTER momentum exit (variant, built
        # 2026-12-02 under the owner's book-optimization order;
        # John Carter, *Mastering the Trade*, TTM Squeeze exit:
        # exit after two consecutive bars of declining momentum, or
        # when momentum crosses zero). Config-flagged via
        # bollinger_squeeze_exit.mode: carter_momentum (the default
        # from 2026-12-02) runs THIS exit and the 2-ATR design trail
        # below does not run; atr_trail_2 restores the pre-2026-12-02
        # behaviour exactly (the trail block's own mode test). The
        # signal's initial 2-ATR broker stop is unchanged in both
        # modes — no stop is ever removed. The rule lives in
        # bollinger_squeeze_carter_exit_close() above; bars are
        # fetch_bars' COMPLETED 5-min bars; a bars failure skips the
        # check for this run only.
        if pos.get("expert") == "bollinger_squeeze" \
                and str((cfg.get("bollinger_squeeze_exit", {})
                         or {}).get("mode", "atr_trail_2")) \
                == "carter_momentum":
            _mom_px = None
            try:
                _sbars, _ = fetch_bars(sym, "5min", broker, True, cfg)
                _mom_px = bollinger_squeeze_carter_exit_close(
                    pos, _sbars)
            except Exception as e:  # noqa: BLE001 - check skipped, stop/flatten still govern
                notes.append(f"{sym}: bollinger_squeeze Carter "
                             f"momentum check skipped: {e}")
            if _mom_px is not None:
                _close(sym, pos,
                       f"bollinger_squeeze Carter momentum exit — "
                       f"momentum faded (two declining bars or a "
                       f"zero cross) at completed close "
                       f"${_mom_px:.2f} (TTM Squeeze exit)",
                       broker_qty=bp_qty)
                continue
        # --- research exit hooks (Connors RSI>70, pairs z->0 / z>3.5,
        # EOD 15:59 close). Runs before flatten so a no_flatten position
        # can still close on its own rule. Bars are daily bars for swing
        # positions, None for intraday (time-based hooks use now_et).
        hook = EXIT_CHECKS.get(pos.get("expert", "")) if RESEARCH_AVAILABLE else None
        if hook is not None:
            try:
                hook_bars = None
                if pos.get("sleeve") == "swing":
                    if pos.get("expert") == "pairs" and pos.get("pair_symbol"):
                        # Pairs needs BOTH legs' daily bars to compute z.
                        hook_bars = {}
                        for leg in (sym, pos["pair_symbol"]):
                            lb, _ = fetch_bars(leg, "daily", broker, True, cfg)
                            hook_bars[leg] = lb
                    else:
                        hook_bars, _ = fetch_bars(sym, "daily", broker, True, cfg)
                res = hook(hook_bars, pos, now_et)
            except Exception as e:  # noqa: BLE001 - hook skipped, other rules still run
                notes.append(f"{sym}: exit hook {pos.get('expert')} skipped: {e}")
                res = None
            if res:
                should_exit, hook_reason = res
                if should_exit:
                    _close(sym, pos, hook_reason, broker_qty=bp_qty)
                    continue
        # --- flatten day/scalp at flatten_et (no_flatten positions, e.g.
        # EOD reversal/late-day continuation, close on their own hook).
        if pos.get("sleeve") in ("scalp", "day") and not pos.get("no_flatten") and now_et >= flatten_dt:
            _close(sym, pos, f"flatten {flatten_et} ET", broker_qty=bp_qty)
            continue
        # --- max hold: scalp 30 min (config intended_hold_minutes).
        # DESIGN REPAIR 2026-11-29 (audit D5): gap_and_go is EXEMPT —
        # its design carries its own 60-minute time-box exit hook
        # (gap_and_go.exit_check, registered in EXIT_CHECKS and run
        # above), which the 30-minute sleeve cap always pre-empted,
        # making the designed exit unreachable. The hook and the
        # 15:50 flatten now govern gap_and_go scalp positions.
        # FAITHFUL SCALP BUILD 2026-11-30 (owner): the four original
        # scalp experts are EXEMPT on the same principle — none of
        # their source designs states a holding-time cap (crabel_idnr4
        # is flat-at-close; williams_vbo bails at the first profitable
        # close; lien_zeros runs to its 2R target or its stop;
        # bollinger_squeeze runs on its trail). Their designed exits
        # and the 15:50 flatten govern; see
        # FAITHFUL_SCALP_BUILD_2026-11-30.md.
        if pos.get("sleeve") == "scalp" \
                and pos.get("expert") not in (
                    "gap_and_go", "crabel_idnr4", "williams_vbo",
                    "lien_zeros", "bollinger_squeeze"):
            max_hold = int(cfg["sleeves"]["scalp"].get("intended_hold_minutes", 30))
            if minutes_held > max_hold:
                _close(sym, pos, f"max hold {max_hold} min exceeded ({minutes_held:.0f} min)", broker_qty=bp_qty)
                continue
        # --- DESIGN REPAIR 2026-11-29 (audit D2): engines whose
        # documented exits are their own hook and/or the broker stop
        # are exempt from the shared exit machinery below, which
        # otherwise overrides the design:
        #   connors_rsi2 — exit is the RSI(2) > 70 hook or the 1xATR
        #     broker stop. No swing max-hold, no EMA20 break, no
        #     signal decay, no breakeven move, no trail.
        #   pairs — legs exit together on the hook (z -> 0, z > 3.5,
        #     or the 30-trading-day hold) or the static 1xATR broker
        #     stop. Same exemptions as connors_rsi2.
        #   vcp — exit is the ATR trail: it KEEPS the stair trail
        #     below (the bot's trail is its designed exit) but is
        #     exempt from the swing max-hold, the EMA20 break, signal
        #     decay and the breakeven move (none are in its design).
        #   crabel_nr7 / williams_vol — day-sleeve hold-to-close
        #     designs (flat_at_close / the 15:30 hook + broker stop):
        #     exempt from signal decay, the breakeven move and the
        #     stair trail; the 15:50 flatten and their hooks govern.
        #   FAITHFUL SCALP BUILD 2026-11-30 (owner): the four
        #     original scalp experts join the exemption on the same
        #     principle — none of their designs contains a signal-
        #     decay exit or a breakeven stop move (crabel_idnr4:
        #     stop + flat at close; williams_vbo: stop + bailout;
        #     lien_zeros: stop + fixed 2R target). bollinger_squeeze
        #     KEEPS a trail via design_keep_trail — its designed
        #     exit IS a trail. Since the 2026-11-30 faithful-exits
        #     build (FAITHFUL_SCALP_BUILD_2026-11-30 item (f)3) the
        #     trail that runs for it is the design's own 2-ATR trail
        #     (peak -/+ 2 x the signal-time ATR(14) stored on the
        #     position as design_atr), NOT the bot's peak-0.5R
        #     stair; the stair remains only as the fallback for a
        #     squeeze position that carries no design_atr (e.g. one
        #     opened before the build).
        #   velez_tails — added 2026-12-02 (book optimization): its
        #     design exits are the broker stop (beyond the tail bar)
        #     and the source's contextual target, whose 20-MA leg is
        #     now implemented by the dedicated block above; the
        #     shared decay / breakeven / stair machinery is exempt
        #     so the trade can actually reach that target.
        _expert = pos.get("expert", "")
        design_no_swing_exits = _expert in ("connors_rsi2", "vcp", "pairs")
        design_no_shared_exits = _expert in (
            "connors_rsi2", "pairs", "crabel_nr7", "williams_vol",
            "crabel_idnr4", "williams_vbo", "lien_zeros",
            "bollinger_squeeze", "velez_tails")
        # 2026-12-02 book optimization: bollinger_squeeze keeps a
        # trail ONLY in atr_trail_2 mode; under the Carter momentum
        # exit variant (config bollinger_squeeze_exit.mode =
        # carter_momentum, the default from 2026-12-02) no trail
        # runs for it at all — the momentum exit block above governs.
        design_keep_trail = _expert in ("vcp",) or (
            _expert == "bollinger_squeeze"
            and str((cfg.get("bollinger_squeeze_exit", {})
                     or {}).get("mode", "atr_trail_2"))
            != "carter_momentum")
        # --- swing: max hold days + EMA20 break.
        if pos.get("sleeve") == "swing" and not design_no_swing_exits:
            max_days = int(cfg["sleeves"]["swing"].get("max_hold_days", 10))
            if minutes_held > max_days * 60 * 24:
                _close(sym, pos, f"swing max hold {max_days} days exceeded", broker_qty=bp_qty)
                continue
            try:
                dbars, _ = fetch_bars(sym, "daily", broker, True, cfg)
                if dbars and not swing_should_carry(dbars, side):
                    _close(sym, pos, "swing EMA20 break (price crossed to the wrong side)", broker_qty=bp_qty)
                    continue
            except Exception as e:  # noqa: BLE001 - EMA check skipped, other rules still run
                notes.append(f"{sym}: swing EMA check skipped: {e}")
        # --- orb5 frozen exits (owner-directed 2026-11-21): an
        # orb5 position exits ONLY on its broker stop leg or the
        # 15:50 flatten above — the frozen spec forbids the
        # signal-decay exit, the breakeven move and the stair
        # trail for this expert (its edge claim is small fixed
        # losses and winners running untouched to the close).
        orb5_frozen = pos.get("expert") == "orb5"
        # --- signal decay: no progress past +0.5R in time_exit_bars bars.
        if not orb5_frozen and not design_no_shared_exits \
                and peak_r < 0.5 and pos["bars_held"] >= time_exit_bars:
            _close(sym, pos, f"signal decay (no progress past +0.5R in {time_exit_bars} bars)", broker_qty=bp_qty)
            continue
        # --- breakeven move after +1R.
        if not orb5_frozen and not design_no_shared_exits \
                and peak_r >= be_after and not pos.get("be_moved") and live_stop != entry:
            if _move_stop(sym, pos, entry, f"breakeven after +{peak_r:.2f}R", broker_qty=bp_qty):
                pos["be_moved"] = True
        # --- trail: tighten the stop to the trail when it is better.
        # Shared form is the peak-0.5R stair (virtual_stop_levels).
        # bollinger_squeeze with a stored design_atr instead runs
        # its OWN design trail (2026-11-30 faithful-exits build;
        # FAITHFUL_SCALP_BUILD_2026-11-30 item (f)3): peak -/+
        # 2 x ATR(14) from the signal-time bars — the same ATR the
        # signal's stop used (experts.bollinger_squeeze: stop =
        # close -/+ 2*atr). Like the stair it only ever tightens
        # (the `tighter` test against the live stop), never loosens.
        if not orb5_frozen \
                and (not design_no_shared_exits or design_keep_trail) \
                and live_stop is not None:
            _trail_px = trail
            _trail_why = f"stair trail (peak +{peak_r:.2f}R)"
            if _expert == "bollinger_squeeze" and pos.get("design_atr"):
                _da = float(pos["design_atr"])
                _trail_px = peak - 2.0 * _da if side == 1 \
                    else peak + 2.0 * _da
                _trail_why = (f"bollinger_squeeze 2-ATR design trail "
                              f"(peak ${peak:.2f} -/+ 2 x ATR "
                              f"${_da:.2f})")
                pos["trail_stop"] = _trail_px
            if _trail_px is not None:
                tighter = (side == -1 and _trail_px < live_stop) \
                    or (side == 1 and _trail_px > live_stop)
                if tighter:
                    _move_stop(sym, pos, _trail_px, _trail_why,
                               broker_qty=bp_qty)
    return actions

# ---------------------------------------------------------------- runner

def run_once(cfg, broker, dry_run, use_real, equity, state, now_et, flatten_et):
    """One scan over the watchlist, all three sleeves. Returns a report
    dict. Raises RuntimeError on a fail-closed broker read failure
    (main() maps that to exit 3 — the run is skipped, nothing traded,
    state untouched)."""
    # Strategy threshold from config (frozen).
    experts.MIN_REWARD_RISK = float((cfg.get("strategy", {}) or {}).get("min_reward_risk", 1.5))
    rollout = cfg.get("rollout", {}) or {}
    live_experts = set(rollout.get("live", []) or [])
    log_only_experts = set(rollout.get("log_only", []) or [])
    risk = RiskState(
        equity=equity,
        daily_loss_cap_pct=cfg["risk"]["daily_loss_cap_pct"],
        max_open_day_scalp=cfg["risk"]["max_open_day_scalp"],
        max_open_swing=cfg["risk"]["max_open_swing"],
        max_new_day_per_day=cfg["risk"]["max_new_day_per_day"],
    )
    sectors = cfg.get("sectors", {})
    overlay = cfg.get("hedge_fund_overlay", {})
    policy = exit_policy(tp_r=overlay.get("take_profit_r_day", 2.5),
                         breakeven_after_r=overlay.get("breakeven_after_r", 1.0))
    report = {"mode": "DRY_RUN" if dry_run else "PAPER",
              "data": "SYNTHETIC" if not use_real else "ALPACA",
              "policy": policy, "signals": [], "log_only_signals": [],
              "would_orders": [], "orders": [], "skipped": [],
              "management": [], "notes": [], "zone_events": []}
    notes = report["notes"]
    # orb5 signals generated this run ({symbol, sig}) — their
    # entered / rail-blocked outcomes are written to the control
    # ledger at the end of the run.
    orb5_generated = []

    # --- 1. Broker reads (fail-closed: any failure skips the whole run).
    try:
        broker_positions = broker.positions()
        broker_open_orders = broker.open_orders()
        acct_equity = broker.equity() if use_real else equity
    except Exception as e:  # noqa: BLE001 - fail-closed
        raise RuntimeError(f"broker read failed ({e}) — run skipped, "
                           f"account NOT assumed empty")
    equity = float(acct_equity)
    report["account_equity"] = round(equity, 2)

    # --- orb5 control ledger: snapshot the live orb5 positions
    # (references, not copies — reconcile_state updates the fill
    # entry/qty/1R in place before it detects a close) and the
    # day-close count, so orb5 exits can be graded into
    # orb5_shadow_ledger.jsonl right after the reconcile.
    _orb5_open_before = {s: p for s, p in
                         state.get("positions", {}).items()
                         if p.get("expert") == "orb5"}
    _orb5_closes_before = len(state.get("day_closes", []))

    # --- 2. Reconcile state with the broker (fills, closes, realized P&L),
    # then adopt EVERY broker position state does not know about.
    reconcile_state(state, broker_positions, broker, notes)
    adopt_broker_positions(state, broker_positions, broker, broker_open_orders, notes)
    open_positions = []  # for sizing + portfolio-limit checks
    for sym, pos in broker_positions.items():
        mv = float(getattr(pos, "market_value", 0.0) or 0.0)
        side = 1 if str(getattr(pos, "side", "long")).lower().startswith("l") else -1
        # Risk dollars come from the state record when the position is
        # tracked (otherwise the stress test would read $0 for it).
        tracked = state.get("positions", {}).get(sym, {})
        open_positions.append({"symbol": sym, "sector": sectors.get(sym, "unknown"),
                               "side": side, "notional": abs(mv),
                               "risk_dollars": round(tracked.get("qty", 0)
                                                   * tracked.get("one_r", 0.0), 2),
                               "source": "broker"})
    for sym, pos in state.get("positions", {}).items():
        if sym not in broker_positions:
            open_positions.append({"symbol": sym, "sector": sectors.get(sym, "unknown"),
                                   "side": pos["side"],
                                   "notional": abs(pos["qty"] * pos["entry"]),
                                   "risk_dollars": round(pos["qty"] * pos["one_r"], 2),
                                   "source": "state"})
    report["available_equity_start"] = round(available_equity(equity, open_positions), 2)
    report["state_day_pnl_dollars"] = round(state.get("day_pnl_dollars", 0.0), 2)
    report["state_day_pnl_r"] = round(state.get("day_pnl_r", 0.0), 3)

    # --- orb5 exit grading (control ledger): an orb5 position
    # that was open before the reconcile and is gone now closed
    # during it. Its realized P&L is the day_closes entry the
    # reconcile just appended; CLOSED-UNKNOWN closes have none
    # and are graded with pnl / R null, never invented.
    if not dry_run and _orb5_open_before:
        _new_closes = state.get("day_closes", [])[_orb5_closes_before:]
        for _sym, _pos in _orb5_open_before.items():
            if _sym in state.get("positions", {}):
                continue
            _cl = next((c for c in _new_closes
                        if c.get("symbol") == _sym
                        and c.get("expert") == "orb5"), None)
            _pnl = _cl.get("pnl") if _cl else None
            _qty = _pos.get("qty") or 0
            _one_r = _pos.get("one_r") or 0.0
            _risk = _one_r * _qty
            _r = (round(_pnl / _risk, 3)
                  if _pnl is not None and _risk > 0 else None)
            _exit_px = (round(_pos.get("entry", 0.0)
                              + _pos.get("side", 1) * _pnl / _qty, 2)
                        if _pnl is not None and _qty else None)
            _reason = "closed-unknown (no closing fill found)"
            for _n in notes:
                if _n.startswith(f"{_sym}: closed via "):
                    _reason = _n.split(":", 1)[1].strip()
                    break
            append_orb5_ledger({
                "event": "exit",
                "timestamp": now_et.isoformat(),
                "date": now_et.date().isoformat(),
                "symbol": _sym, "expert": "orb5", "sleeve": "day",
                "side": ("long" if _pos.get("side") == 1 else "short"),
                "side_int": _pos.get("side"),
                "qty": _qty, "entry": _pos.get("entry"),
                "one_r": _one_r, "exit_price": _exit_px,
                "pnl": _pnl, "r_multiple": _r,
                "exit_reason": _reason,
                "relvol": _pos.get("orb5_relvol"),
                "rank": _pos.get("orb5_rank"),
                "or_high": _pos.get("orb5_or_high"),
                "or_low": _pos.get("orb5_or_low")})

    # --- 3. Seed RiskState from persisted state; daily loss cap is REALIZED P&L.
    open_ds = sum(1 for p in state.get("positions", {}).values() if p.get("sleeve") in ("scalp", "day"))
    open_sw = sum(1 for p in state.get("positions", {}).values() if p.get("sleeve") == "swing")
    risk.seed(state.get("day_pnl_dollars", 0.0), state.get("trades_today", 0), open_ds, open_sw,
              day_pnl_r=state.get("day_pnl_r", 0.0),
              day_trades_today=state.get("day_trades_today", 0))
    cap_hit = risk.cap_hit()
    if cap_hit:
        notes.append(f"daily loss cap hit (realized ${state.get('day_pnl_dollars', 0.0):.2f} "
                     f"<= -${risk.daily_loss_cap_dollars():.2f}) — no new trades")

    # --- 3b. Regime Brain live gate (Phase 2, OWNER OVERRIDE
    # 2026-12-09; REGIME_BRAIN_SPEC.md): on evaluation runs the
    # brain evaluates and persists its state — 15-min boundary
    # runs all day, plus every run in the fast-morning window on
    # 5-min bars (Amendment 2026-12-10, owner order); other runs
    # reuse the persisted posture. brain_posture None = the brain
    # has no opinion (disabled/unavailable/failed open) and every
    # gate below is inert — the run proceeds on the static config
    # exactly as before. The boundary fetch is reused by the
    # entry scan (see _brain_prefetch seeding in step 5).
    brain_posture, _brain_prefetch = regime_brain_evaluate_live(
        cfg, broker, use_real, dry_run, now_et, notes)
    if brain_posture:
        report["regime_brain"] = {
            k: v for k, v in brain_posture.items()}
    _brain_flip_armed = None if brain_posture is None else bool(
        brain_posture.get("flip_armed", True))

    # --- 3c. Dispatcher summary (OWNER ORDER 2026-12-10): when
    # the dispatcher is enabled and the brain has a state, record
    # the deployment decision for this run. No state = fail-open
    # (all experts eligible) and nothing is recorded beyond the
    # brain's own notes.
    _disp_cfg = cfg.get("dispatcher", {}) or {}
    if _disp_cfg.get("enabled", False) and DISPATCHER_AVAILABLE \
            and brain_posture:
        _disp_state = brain_posture.get("_state")
        _disp_deployed = _dispatcher.deployed_for_state(
            _disp_state, _disp_cfg, live_experts)
        if _disp_deployed is not None:
            _dispatcher_log({
                "bot": "muse1", "event": "run_deployment",
                "state": _disp_state,
                "deployed": sorted(_disp_deployed),
                "dry_run": bool(dry_run)})
            notes.append(
                f"dispatcher: state={_disp_state} "
                f"deployed={','.join(sorted(_disp_deployed)) or 'none'}")

    # --- 4. Manage existing positions (exits run even when the cap is hit).
    report["management"] = manage_positions(
        cfg, broker, state, dry_run, now_et, flatten_et, notes,
        brain_flip_armed=_brain_flip_armed)

    # --- 4b. Unprotected positions (round-two item 4): a stop that could
    # not be confirmed after a failed stop move blocks ALL new trades
    # until a stop is verified again. Re-check each one now (a stop may
    # have appeared since — e.g. a manual fix), and drop entries for
    # symbols no longer held.
    unprotected = state.setdefault("unprotected_positions", {})
    for sym in list(unprotected):
        if sym not in state.get("positions", {}) and sym not in broker_positions:
            del unprotected[sym]
            notes.append(f"{sym}: no longer held — unprotected flag cleared")
            continue
        tracked = state.get("positions", {}).get(sym, {}).get("stop_order_id")
        exists, oid2, price2 = verify_stop_on_broker(
            broker, sym, tracked_id=tracked)
        if exists:
            del unprotected[sym]
            notes.append(f"{sym}: stop confirmed on the broker again "
                         f"(${price2:.2f}) — unprotected flag cleared")
    unprotected_block = bool(unprotected)
    if unprotected_block:
        notes.append("UNPROTECTED positions (no confirmed broker stop): "
                     + ", ".join(sorted(unprotected))
                     + " — NO new trades this run")

    # --- Trend-confirm LIVE gate run state (owner-directed
    # 2026-11-25; TREND_CONFIRM_LIVE_SPEC.md): the arms are loaded
    # inside the new-entry branch below, so tc_arms stays None on
    # cap-hit / unprotected runs, when no entries of any kind are
    # processed. tc_ok False means the arms file was corrupt —
    # the gate then fails open for the run and the file is never
    # overwritten.
    tc_arms = None
    tc_ok = True
    tc_dirty = False

    # --- 5. New signals.
    spy_cfg = cfg.get("spy_filter", {})
    # Filter symbols (SPY) are never tradeable — see tradeable_symbols().
    filter_symbols = set(cfg.get("watchlist", []) or []) - set(tradeable_symbols(cfg))
    spy_enabled = bool(spy_cfg.get("enabled", False))
    spy_mode = spy_cfg.get("mode", "vs_open")
    if cap_hit:
        report["skipped"].append(("--", "all", "all", "daily loss cap hit — no new trades"))
    elif unprotected_block:
        report["skipped"].append(("--", "all", "all",
                                  "unprotected position — no new trades until a stop is confirmed"))
    else:
        # --- news direction gate (one call per run, whole watchlist).
        # Owner-directed 2026-11-09; untested on this bot. Fail open.
        news_scores = {}
        news_cfg = cfg.get("news_filter", {}) or {}
        if news_cfg.get("enabled", False) and RESEARCH_AVAILABLE and news_gate is not None:
            try:
                key, secret = alpaca_keys_from_env()
                news_scores, news_note = news_gate.fetch_news_scores(
                    list(cfg["watchlist"]), key, secret,
                    lookback_hours=int(news_cfg.get("lookback_hours", 48)))
                notes.append(news_note)
            except Exception as e:  # noqa: BLE001 - gate open on failure
                notes.append(f"news gate failed ({e}) — gate open")
        report["news_scores"] = news_scores
        # --- earnings blackout calendar (owner-directed 2026-11-18):
        # loaded once per run; the loader fetches from Alpha Vantage
        # at most once per calendar day and caches to disk. Fail
        # open: any failure leaves the calendar None and the gate
        # below blocks nothing.
        earnings_calendar = None
        eb_cfg = cfg.get("earnings_blackout", {}) or {}
        if eb_cfg.get("enabled", False):
            earnings_calendar, eb_note = load_earnings_calendar(now_et.date())
            notes.append(eb_note)
        if not RESEARCH_AVAILABLE:
            notes.append("RESEARCH ENGINES UNAVAILABLE (research/ package not "
                         "importable) — old experts only, no research signals")
        # --- Run-scope bar cache (2026-11-11 timeout fix): one batched
        # fetch per timeframe serves every sleeve and the RS ranks,
        # instead of each sleeve re-fetching the whole watchlist on its
        # own (~120 sequential calls/run). Same bars, far fewer requests.
        _bars_cache = {}
        _bars_source = {}
        # Regime Brain boundary runs already fetched the whole
        # 5-min universe (step 3b): seed the cache so the scan
        # reuses those bars instead of a second full fetch.
        if _brain_prefetch:
            _bars_cache["5min"] = dict(_brain_prefetch)

        def _batch_bars_full(symbols, timeframe):
            cached = _bars_cache.setdefault(timeframe, {})
            missing = [s for s in symbols if s not in cached]
            if missing:
                fetched, src = fetch_bars_multi(missing, timeframe, broker,
                                                use_real, cfg)
                cached.update(fetched)
                _bars_source[timeframe] = src
            return cached, _bars_source.get(timeframe, "ALPACA")

        def _batch_bars(symbols, timeframe):
            return _batch_bars_full(symbols, timeframe)[0]

        # --- RS ranks (lazy: computed on the first trend-engine signal,
        # so a quiet run costs no extra daily-bar fetches).
        rs_cache = {}

        def _rs_ranks():
            if "ranks" not in rs_cache:
                try:
                    daily_all, _src = _batch_bars_full(
                        list(cfg["watchlist"]), "daily")
                    spy_dbars = daily_all.get("SPY", [])
                    daily = {s: b for s, b in daily_all.items() if s != "SPY"}
                    rs_cache["ranks"] = rs_ranks(daily, spy_dbars)
                except Exception as e:  # noqa: BLE001 - RS filter open
                    notes.append(f"RS ranks failed ({e}) — RS filter open")
                    rs_cache["ranks"] = {}
            return rs_cache["ranks"]

        # --- Trend-confirm LIVE gate (owner-directed 2026-11-25;
        # TREND_CONFIRM_LIVE_SPEC.md): load the arms recorded by
        # earlier runs and process them BEFORE the zone phase and
        # the sleeve scan, so confirmed entries consume capacity
        # ahead of brand-new signals. A corrupt arms file fails
        # the gate OPEN for the whole run: no processing, no new
        # arms, no overwrite — signals enter as before (the
        # sector filter's fail-open philosophy).
        tc = trend_confirm_live_cfg(cfg)
        if tc["enabled"]:
            tc_arms, tc_ok = load_trend_confirm_arms(cfg)
            if not tc_ok:
                notes.append(
                    "TREND-CONFIRM LIVE OPEN: arms state file "
                    f"{tc['state_file']} unreadable/corrupt — "
                    "confirmation gate bypassed this run, signals "
                    "enter as before, arms file left untouched")
                tc_arms = None
            elif tc_arms:
                tc_today = now_et.date().isoformat()
                # Same-day only: an arm never carries overnight.
                for _key in [k for k, a in tc_arms.items()
                             if a.get("date") != tc_today]:
                    notes.append(
                        f"TREND-CONFIRM DROP: {_key} arm dated "
                        f"{tc_arms[_key].get('date')} is stale — "
                        "arms never carry to a new session")
                    del tc_arms[_key]
                    tc_dirty = True
                _tc_h, _tc_m = _parse_hhmm(tc["window_end"])
                tc_window_end = now_et.replace(
                    hour=_tc_h, minute=_tc_m, second=0, microsecond=0)
                # 2026-11-27 repair: arms also expire at the day's
                # flatten — the configured 15:45 window end is a
                # full-day wall-clock value and would let an arm
                # confirm on the last pre-close bar and submit after
                # a 13:00 half-day close. No-op on full days (flatten
                # 15:50 is later than the 15:45 window end).
                _fl_h, _fl_m = _parse_hhmm(flatten_et)
                _fl_dt = now_et.replace(hour=_fl_h, minute=_fl_m,
                                        second=0, microsecond=0)
                if _fl_dt < tc_window_end:
                    tc_window_end = _fl_dt
                tc_past_end = now_et >= tc_window_end
                for _key, _arm in list(tc_arms.items()):
                    _sym = _arm["symbol"]
                    _side = int(_arm["side"])
                    _eng = _arm["engine"]
                    _slv = _arm["sleeve"]
                    _word = "LONG" if _side == 1 else "SHORT"
                    if _sym in state.get("positions", {}) \
                            or _sym in broker_positions:
                        notes.append(
                            f"TREND-CONFIRM DROP: {_sym} {_eng} "
                            f"({_slv}) {_word} — symbol already "
                            "has an open position")
                        del tc_arms[_key]
                        tc_dirty = True
                        continue
                    try:
                        _cbars = _batch_bars([_sym], "5min").get(
                            _sym) or []
                    except Exception as e:  # noqa: BLE001 - keep arm
                        notes.append(
                            f"TREND-CONFIRM: bars fetch failed "
                            f"for {_sym} ({e}) — arm kept, no "
                            "entry on missing data")
                        continue
                    if not _cbars:
                        notes.append(
                            f"TREND-CONFIRM: no 5-min bars for "
                            f"{_sym} — arm kept, no entry on "
                            "missing data")
                        continue
                    if tc_past_end:
                        # Only bars at/before the window end may
                        # still confirm (the bar closing AT the
                        # window end is the last confirming bar).
                        _scan_bars = [b for b in _cbars
                                      if b.get("t") is None
                                      or b["t"] <= tc_window_end]
                    else:
                        _scan_bars = _cbars
                    _verdict, _bar = trend_confirm_scan(
                        _arm, _scan_bars)
                    if _verdict == "pending":
                        if tc_past_end:
                            notes.append(
                                "TREND-CONFIRM EXPIRE: "
                                f"{_sym} {_eng} ({_slv}) {_word} "
                                f"— no confirming close by "
                                f"{tc['window_end']} ET, no trade")
                            del tc_arms[_key]
                            tc_dirty = True
                        continue
                    # Any terminal verdict consumes the arm.
                    del tc_arms[_key]
                    tc_dirty = True
                    if _verdict == "dead":
                        notes.append(
                            "TREND-CONFIRM DEAD (stop first): "
                            f"{_sym} {_eng} ({_slv}) {_word} — a "
                            "bar traded through the frozen stop "
                            f"${float(_arm['stop_price']):.2f} "
                            "before any confirming close, no trade")
                        continue
                    # --- Confirmed: enter through the normal
                    # rails, sized fresh off the confirming close
                    # vs the frozen stop at the frozen risk %.
                    _entry_ref = float(_bar["c"])
                    _stop = float(_arm["stop_price"])
                    _new_dist = abs(_entry_ref - _stop)
                    _kill = None
                    if _new_dist <= 0:
                        _kill = (f"confirmed close "
                                 f"${_entry_ref:.2f} is at/past "
                                 f"the frozen stop ${_stop:.2f} — "
                                 "no risk distance")
                    # Regime brain veto (Phase 2) + Dispatcher
                    # selection (2026-12-10): a confirmed arm still
                    # may not enter against the live posture, and
                    # its expert must be deployed in this state.
                    if _kill is None:
                        _rb_blk, _rb_rsn = dispatcher_veto(
                            cfg, brain_posture, _eng, _slv, _side,
                            set(spy_cfg.get("range_experts", [])
                                or []), live_experts)
                        if _rb_blk:
                            _kill = _rb_rsn
                    _tp_price = _arm.get("target_price")
                    if _kill is None and _tp_price is None \
                            and _arm.get("tp_r") is not None:
                        _tp_price = (_entry_ref + _side
                                     * float(_arm["tp_r"])
                                     * _new_dist)
                    if _kill is None:
                        try:
                            validate_stop(_entry_ref, _side, _stop)
                        except ValueError as e:
                            _kill = (f"stop invalid vs confirmed "
                                     f"close ({e})")
                    if _kill is None and _tp_price is not None:
                        try:
                            validate_target(_entry_ref, _side,
                                            float(_tp_price))
                        except ValueError as e:
                            _kill = (f"target invalid vs "
                                     f"confirmed close ({e})")
                    _qty, _notional = 0, 0.0
                    if _kill is None and _side == -1 \
                            and not broker.shortable(_sym):
                        _kill = ("not shortable (or could not "
                                 "verify) — no short")
                    if _kill is None and any(
                            str(getattr(o, "symbol", "")) == _sym
                            for o in broker_open_orders):
                        _kill = ("open order already pending for "
                                 "this stock")
                    if _kill is None:
                        _avail = available_equity(
                            equity, open_positions)
                        _qty, _notional = vol_scaled_size(
                            _avail, float(_arm["risk_pct"]),
                            _new_dist, _entry_ref,
                            max_notional_pct=cfg["risk"][
                                "max_notional_pct"])
                        if _qty <= 0:
                            _kill = ("size 0 after vol scaling "
                                     "on the confirmed entry")
                    if _kill is None:
                        _rd = _qty * _new_dist
                        _cost = costs(
                            _entry_ref, _qty,
                            bps_per_side=overlay.get(
                                "costs_bps_per_side", 3.0),
                            sec_fee_bps=overlay.get(
                                "sec_fee_bps", 0.1))
                        if _cost * 2 >= _rd:
                            _kill = (f"round-trip cost "
                                     f"${_cost * 2:.2f} >= "
                                     f"confirmed 1R risk ${_rd:.2f}")
                    if _kill is None:
                        _sector = sectors.get(_sym, "unknown")
                        _ok, _reason = check_portfolio_limits(
                            open_positions, _sym, _sector, _side,
                            sectors,
                            max_open=cfg["risk"][
                                "max_open_day_scalp"],
                            max_per_sector=cfg["risk"][
                                "max_per_sector"],
                            max_net_exposure_pct=cfg["risk"][
                                "max_net_exposure_pct"],
                            equity=equity, new_notional=_notional)
                        if not _ok:
                            _kill = _reason
                    if _kill is None:
                        _total_cap = int(
                            cfg["risk"].get("max_open_total", 5))
                        if len(open_positions) >= _total_cap:
                            _kill = (f"total max open "
                                     f"{_total_cap} reached")
                    if _kill is None:
                        _ok, _reason = risk.can_open(_slv)
                        if not _ok:
                            _kill = _reason
                    if _kill is not None:
                        notes.append(
                            "TREND-CONFIRM KILLED at entry: "
                            f"{_sym} {_eng} ({_slv}) {_word} "
                            f"confirmed at ${_entry_ref:.2f} — "
                            f"{_kill}")
                        report["skipped"].append(
                            (_sym, _slv, _eng,
                             f"trend_confirm_live: confirmed but "
                             f"entry rejected — {_kill}"))
                        continue
                    try:
                        if dry_run or not use_real:
                            placed = broker.submit_bracket(
                                _sym, _side, _qty, _entry_ref,
                                _stop, _tp_price, _slv, _eng)
                            report["would_orders"].append(placed)
                        else:
                            placed = broker.submit_bracket(
                                _sym, _side, _qty, _entry_ref,
                                _stop, _tp_price, _slv, _eng,
                                tif="DAY")
                            report["orders"].append(placed)
                            state["positions"][_sym] = {
                                "symbol": _sym, "side": _side,
                                "qty": _qty, "entry": _entry_ref,
                                "one_r": _new_dist,
                                "stop_price": placed.get(
                                    "stop_price", _stop),
                                "target_price": placed.get(
                                    "target_price", _tp_price),
                                "sleeve": _slv, "expert": _eng,
                                "no_flatten": bool(
                                    _arm.get("no_flatten", False)),
                                "pair_id": None, "pair_beta": None,
                                "pair_spread_mean": None,
                                "pair_spread_sd": None,
                                "pair_z_entry": None,
                                "pair_symbol": None,
                                "entry_order_id": placed.get(
                                    "order_id"),
                                "stop_order_id": placed.get(
                                    "stop_order_id"),
                                "target_order_id": placed.get(
                                    "target_order_id"),
                                "client_order_id": placed.get(
                                    "client_order_id"),
                                "entry_filled": False,
                                "peak": _entry_ref, "peak_r": 0.0,
                                "bars_held": 0, "be_moved": False,
                                "entry_time": now_et.isoformat(),
                                # Trend-confirm attribution: this
                                # position entered on a later
                                # confirming close, not its signal
                                # bar (TREND_CONFIRM_LIVE_SPEC.md).
                                "trend_confirm": True,
                                "tc_arm_time": _arm.get("arm_time"),
                                "tc_signal_bar_time": _arm.get(
                                    "signal_bar_time"),
                                "tc_confirm_bar_time":
                                    _bar["t"].isoformat(),
                                "tc_trigger": float(
                                    _arm["signal_high"]
                                    if _side == 1
                                    else _arm["signal_low"]),
                            }
                            state["trades_today"] = \
                                state.get("trades_today", 0) + 1
                            if _slv == "day":
                                state["day_trades_today"] = \
                                    state.get(
                                        "day_trades_today", 0) + 1
                        risk.record_open(_slv)
                        open_positions.append({
                            "symbol": _sym,
                            "sector": sectors.get(_sym, "unknown"),
                            "side": _side, "notional": _notional,
                            "risk_dollars": round(
                                _qty * _new_dist, 2)})
                        report["signals"].append({
                            "expert": _eng, "symbol": _sym,
                            "sleeve": _slv, "side": _side,
                            "entry": _entry_ref, "stop": _stop,
                            "qty": _qty,
                            "notional": round(_notional, 2),
                            "risk_dollars": round(
                                _qty * _new_dist, 2),
                            "tp_r": _arm.get("tp_r"),
                            "target_price": _tp_price,
                            # 2026-11-27 repair: the end-of-run
                            # summary printer reads s['exit'] and
                            # s['reason'] for every report signal;
                            # this dict omitted both, so the first
                            # trend-confirm entry of a run crashed
                            # main() with KeyError 'exit' AFTER the
                            # order was placed (2026-11-27 10:55,
                            # MSFT williams_vol).
                            "exit": _arm.get("exit")
                                    or "trend_confirm_live",
                            "reason": _arm.get("reason")
                                      or "trend-confirm entry",
                            "trend_confirm": True})
                        notes.append(
                            "TREND-CONFIRM ENTRY: "
                            f"{_sym} {_eng} ({_slv}) {_word} "
                            f"{_qty} @ ${_entry_ref:.2f} "
                            f"(confirming close through trigger "
                            f"${float(_arm['signal_high'] if _side == 1 else _arm['signal_low']):.2f}), "
                            f"stop ${_stop:.2f}, target "
                            f"{_tp_price}")
                    except (ValueError, RuntimeError) as e:
                        report["skipped"].append(
                            (_sym, _slv, _eng,
                             f"trend_confirm_live: submit "
                             f"refused/rejected — arm consumed "
                             f"({e})"))
                        notes.append(
                            "TREND-CONFIRM ENTRY FAILED: "
                            f"{_sym} {_eng} ({_slv}) {_word} "
                            f"confirmed at ${_entry_ref:.2f} — "
                            f"submit refused/rejected ({e})")

        # --- SR zone live phase (owner-directed 2026-11-18, LIVE
        # from the Thu 2026-11-19 session; config sr_zone_live):
        # entries for armed Doorman zone setups and Recycle
        # re-entries. Runs BEFORE the sleeve scan so already-qualified
        # zone entries consume capacity first. Inert when the switch
        # is off: zone_armed / zone_chains can only have been filled
        # by the arm path below, which is itself gated by the switch,
        # so with it off this whole block is skipped and the state
        # keys stay empty. Every entry re-checks the hard rails
        # against this run's snapshots (symbol not held anywhere, no
        # open order, shortable, earnings blackout for overnight
        # holds, portfolio limits, total cap, sleeve cap) and sizes
        # fresh on the ZONE stop distance at the sleeve's risk_pct
        # (x the entry-time bad-day form multiplier) — the signal's
        # market-direction filters (SPY/QQQ, news, RS) qualified it
        # at arm time and are not re-run, mirroring how a filled
        # limit-style entry relates to its signal.
        zone_cfg = cfg.get("sr_zone_live", {}) or {}
        if zone_cfg.get("enabled", False):
            armed = state.setdefault("zone_armed", {})
            chains = state.setdefault("zone_chains", {})
            today_s = now_et.date().isoformat()
            # Same-day only: drop anything carried across a day
            # boundary (rollover clears these too; this guards a
            # state file that crossed midnight between runs).
            for _sym in [s for s, z in armed.items()
                         if z.get("date") != today_s]:
                del armed[_sym]
            for _sym in [s for s, c in chains.items()
                         if c.get("date") != today_s]:
                del chains[_sym]

            def _zone_cap_dt(no_flatten):
                """The setup's day cap: the sleeve flatten time, or
                16:00 ET for a no_flatten setup on a full session
                (the frozen specs' touch caps: 15:50 / 16:00). On a
                half day the flatten time IS the close, for both."""
                fh, fm = _parse_hhmm(flatten_et)
                flat_dt = now_et.replace(hour=fh, minute=fm, second=0,
                                         microsecond=0)
                if no_flatten and flatten_et == "15:50":
                    return now_et.replace(hour=16, minute=0, second=0,
                                          microsecond=0)
                return flat_dt

            def _zone_event(ev):
                ev = {"timestamp": now_et.isoformat(),
                      "date": today_s, **ev}
                report["zone_events"].append(ev)
                if not dry_run:
                    append_sr_zone_live_event(ev)

            def _zone_enter(symbol, meta, entry_level, stop_price,
                            tp_price, touch_bar_time):
                """One zone entry attempt against this run's rails.
                meta: {engine, sleeve, side, cycle, no_flatten, exit,
                sig_tp_r}. Returns "entered", "retry" (a rail blocked
                it; the setup/chain may try again next run) or
                "expire" (price has passed the zone's stop or target
                — the setup's premise is gone)."""
                engine = meta["engine"]
                sleeve = meta["sleeve"]
                side = meta["side"]
                cycle = meta["cycle"]

                def _blocked(reason, verdict="retry"):
                    _zone_event({"event": "entry_blocked",
                                 "symbol": symbol, "engine": engine,
                                 "sleeve": sleeve, "cycle": cycle,
                                 "side": "long" if side == 1 else "short",
                                 "entry_level": entry_level,
                                 "reason": reason})
                    notes.append(f"sr_zone_live BLOCKED: {symbol} "
                                 f"{engine} ({sleeve}) cycle {cycle} — "
                                 f"{reason}")
                    return verdict
                if symbol in state.get("positions", {}):
                    return _blocked("already holds this stock "
                                    "(Muse1 position)")
                if symbol in broker_positions:
                    return _blocked("broker already holds this stock "
                                    "(not in state)")
                if any(str(getattr(o, "symbol", "")) == symbol
                       for o in broker_open_orders):
                    return _blocked("open order already pending for "
                                    "this stock")
                if side == -1 and not broker.shortable(symbol):
                    return _blocked("not shortable (or could not "
                                    "verify) — no short")
                # Regime brain veto (Phase 2) + Dispatcher
                # selection (2026-12-10): zone entries obey the
                # live posture and the state's deployment map
                # like every other entry path.
                _rb_blk, _rb_rsn = dispatcher_veto(
                    cfg, brain_posture, engine, sleeve, side,
                    set(spy_cfg.get("range_experts", []) or []),
                    live_experts)
                if _rb_blk:
                    return _blocked(_rb_rsn)
                if earnings_blackout_applies(
                        cfg, sleeve, engine, meta.get("no_flatten", False)):
                    edate = earnings_blackout_date(
                        earnings_calendar, symbol, now_et.date())
                    if edate is not None:
                        return _blocked(
                            f"earnings blackout: {symbol} reports "
                            f"earnings {edate.isoformat()} — no new "
                            f"overnight hold", verdict="expire")
                # Fresh-price guards: the fill is a market order at
                # THIS run, so if price has already run through the
                # zone stop or reached the zone target since the
                # touch bar, the setup is dead (the shadow fills at
                # the level itself and never faces this).
                try:
                    _latest = getattr(broker, "latest_price", None)
                    last_price = _latest(symbol) if callable(_latest) \
                        else None
                except Exception:
                    last_price = None
                entry_ref = last_price if last_price else entry_level
                if last_price is not None:
                    if (side == 1 and last_price <= stop_price) or \
                            (side == -1 and last_price >= stop_price):
                        return _blocked(
                            f"price ${last_price:.2f} already through "
                            f"the zone stop ${stop_price:.2f} — setup "
                            f"expired", verdict="expire")
                    if tp_price is not None and (
                            (side == 1 and last_price >= tp_price) or
                            (side == -1 and last_price <= tp_price)):
                        return _blocked(
                            f"price ${last_price:.2f} already at the "
                            f"zone target ${tp_price:.2f} — setup "
                            f"expired", verdict="expire")
                try:
                    validate_stop(entry_ref, side, stop_price,
                                  last_price)
                except ValueError as e:
                    return _blocked(f"stop invalid vs last price "
                                    f"({e})")
                if tp_price is not None:
                    try:
                        validate_target(entry_ref, side, tp_price)
                    except ValueError as e:
                        return _blocked(f"zone target invalid vs "
                                        f"entry price ({e})",
                                        verdict="expire")
                # Sizing on the ZONE stop distance (frozen R), at
                # the sleeve's risk and the entry-time form
                # multiplier — the same fixed-fractional rule as a
                # market entry, with the zone R in place of the
                # engine's stop distance.
                form_mult, _fs, _ft = bad_day_form_multiplier(
                    cfg, engine, state.get("day_closes", []))
                risk_pct = float(cfg["sleeves"][sleeve]["risk_pct"])
                # Trend-strength sizing (owner-directed 2026-11-19,
                # LIVE — see the sizing section above): an armed
                # trade's size is computed HERE, at entry time, so
                # its score is computed HERE too, from this run's
                # freshest bars for the symbol (the run-scope bar
                # cache) — the same ladder, scope, streak stacking,
                # 5% cap and loud fixed-% fallback as the signal
                # path. Zone arming/entry/exit mechanics unchanged.
                tss_dec = None
                tss_capped = False
                eff_risk_pct = risk_pct * form_mult
                if tss_in_scope(cfg, engine, sleeve, "5min"):
                    tss_bars = _batch_bars([symbol], "5min").get(
                        symbol) or []
                    tss_dec = trend_strength_sizing_decision(
                        cfg, engine, sleeve, side, tss_bars, "5min",
                        now_utc=now_et.astimezone(timezone.utc))
                    eff_risk_pct, tss_capped = \
                        tss_effective_risk_pct(tss_dec, risk_pct,
                                               form_mult)
                    if not dry_run:
                        append_tss_sizing_log({
                            "timestamp": now_et.isoformat(),
                            "date": today_s,
                            "path": "zone",
                            "symbol": symbol, "engine": engine,
                            "sleeve": sleeve,
                            "side": "long" if side == 1 else "short",
                            "cycle": cycle,
                            "score": tss_dec["score"],
                            "ladder_pct": (
                                round(tss_dec["ladder_pct"] * 100, 4)
                                if tss_dec["ladder_pct"] is not None
                                else None),
                            "throttle_mult": form_mult,
                            "final_pct": round(eff_risk_pct * 100, 4),
                            "capped": tss_capped,
                            "fallback": not tss_dec["ok"],
                            "reason": tss_dec["reason"],
                            "components_available":
                                tss_dec["components_available"],
                            "angle_ratio": (
                                round(tss_dec["angle_ratio"], 4)
                                if tss_dec["angle_ratio"] is not None
                                else None),
                        })
                    if tss_dec["ok"]:
                        notes.append(
                            f"trend_strength_sizing: {symbol} "
                            f"{engine} ({sleeve}) zone cycle {cycle} "
                            f"score {tss_dec['score']} -> "
                            f"{tss_dec['ladder_pct'] * 100:g}% "
                            f"x{form_mult:g} = "
                            f"{eff_risk_pct * 100:g}%"
                            + (" (capped at 5%)" if tss_capped
                               else ""))
                    else:
                        notes.append(
                            f"TREND STRENGTH SIZING OPEN: {symbol} "
                            f"{engine} ({sleeve}) zone cycle {cycle} "
                            f"score unavailable "
                            f"({tss_dec['reason']}) — fixed "
                            f"{risk_pct * 100:g}% sleeve sizing, "
                            f"no ladder sizing")
                avail = available_equity(equity, open_positions)
                stop_dist = abs(entry_level - stop_price)
                qty, notional = vol_scaled_size(
                    avail, eff_risk_pct, stop_dist, entry_ref,
                    max_notional_pct=cfg["risk"]["max_notional_pct"])
                if qty <= 0:
                    return _blocked("size 0 after vol scaling")
                risk_dollars = qty * stop_dist
                trade_cost = costs(
                    entry_ref, qty,
                    bps_per_side=overlay.get("costs_bps_per_side", 3.0),
                    sec_fee_bps=overlay.get("sec_fee_bps", 0.1))
                if trade_cost * 2 >= risk_dollars:
                    return _blocked(
                        f"round-trip cost ${trade_cost * 2:.2f} >= "
                        f"zone 1R risk ${risk_dollars:.2f}")
                sector = sectors.get(symbol, "unknown")
                ok, reason = check_portfolio_limits(
                    open_positions, symbol, sector, side, sectors,
                    max_open=cfg["risk"]["max_open_day_scalp"]
                    if sleeve != "swing"
                    else cfg["risk"]["max_open_swing"],
                    max_per_sector=cfg["risk"]["max_per_sector"],
                    max_net_exposure_pct=cfg["risk"]["max_net_exposure_pct"],
                    equity=equity, new_notional=notional)
                if not ok:
                    return _blocked(reason)
                total_cap = int(cfg["risk"].get("max_open_total", 5))
                if len(open_positions) >= total_cap:
                    return _blocked(f"total max open {total_cap} "
                                    f"reached")
                ok, reason = risk.can_open(sleeve)
                if not ok:
                    return _blocked(reason)
                # Submit the same market bracket the signal path
                # submits, with the zone stop / zone TP as its legs.
                # ValueError/RuntimeError = a skip, never a run-killer
                # (the signal path's convention).
                try:
                    if dry_run or not use_real:
                        placed = broker.submit_bracket(
                            symbol, side, qty, entry_ref, stop_price,
                            tp_price, sleeve, engine)
                        report["would_orders"].append(placed)
                    else:
                        placed = broker.submit_bracket(
                            symbol, side, qty, entry_ref, stop_price,
                            tp_price, sleeve, engine, tif="DAY")
                        report["orders"].append(placed)
                        state["positions"][symbol] = {
                            "symbol": symbol, "side": side,
                            "qty": qty, "entry": entry_ref,
                            "one_r": stop_dist,
                            "stop_price": placed.get("stop_price",
                                                     stop_price),
                            "target_price": placed.get("target_price",
                                                       tp_price),
                            "sleeve": sleeve, "expert": engine,
                            "no_flatten": bool(
                                meta.get("no_flatten", False)),
                            "pair_id": None, "pair_beta": None,
                            "pair_spread_mean": None,
                            "pair_spread_sd": None,
                            "pair_z_entry": None, "pair_symbol": None,
                            "entry_order_id": placed.get("order_id"),
                            "stop_order_id": placed.get("stop_order_id"),
                            "target_order_id": placed.get(
                                "target_order_id"),
                            "client_order_id": placed.get(
                                "client_order_id"),
                            "entry_filled": False, "peak": entry_ref,
                            "peak_r": 0.0, "bars_held": 0,
                            "be_moved": False,
                            "entry_time": now_et.isoformat(),
                            # Zone attribution: this position was a
                            # Doorman zone entry (cycle 0 = an armed
                            # signal's touch, >= 1 = a Recycle
                            # re-entry), managed from here by the
                            # bot's normal exits on the zone R.
                            "zone_live": True, "zone_cycle": cycle,
                            "zone_entry_level": entry_level,
                            "zone_stop": stop_price,
                            "zone_tp": tp_price,
                            "zone_one_r": stop_dist,
                        }
                        state["trades_today"] = \
                            state.get("trades_today", 0) + 1
                        if sleeve == "day":
                            state["day_trades_today"] = \
                                state.get("day_trades_today", 0) + 1
                except (ValueError, RuntimeError) as e:
                    return _blocked(f"submit refused/rejected — "
                                    f"skipped ({e})")
                risk.record_open(sleeve)
                open_positions.append(
                    {"symbol": symbol, "sector": sector, "side": side,
                     "notional": notional,
                     "risk_dollars": round(risk_dollars, 2)})
                report["signals"].append({
                    "expert": engine, "symbol": symbol,
                    "sleeve": sleeve, "side": side, "qty": qty,
                    "entry": entry_ref, "stop": stop_price,
                    "target_price": tp_price,
                    "tp_r": (round(abs(tp_price - entry_level)
                                   / stop_dist, 3)
                             if tp_price is not None else None),
                    "notional": round(notional, 2),
                    "available_equity": round(avail, 2),
                    "cost_one_side": round(trade_cost, 2),
                    "risk_dollars": round(risk_dollars, 2),
                    "exit": meta.get("exit"),
                    "reason": (f"sr_zone_live cycle {cycle}: zone "
                               f"touch at {entry_level:.2f} "
                               f"(stop {stop_price:.2f}, "
                               f"tp {tp_price})"),
                    "zone_live": True, "zone_cycle": cycle,
                    "zone_entry_level": entry_level,
                    "tss_score": (tss_dec["score"]
                                  if tss_dec is not None else None),
                    "tss_final_risk_pct": (
                        round(eff_risk_pct * 100, 4)
                        if tss_dec is not None else None),
                })
                # Recycle chain bookkeeping: the FIRST zone entry
                # on a symbol today anchors its chain (its engine,
                # sleeve and TP multiple govern the re-entries);
                # every zone entry counts toward the 3-per-day cap.
                ch = chains.get(symbol)
                if ch is None:
                    ch = {"date": today_s, "symbol": symbol,
                          "side": side, "engine": engine,
                          "sleeve": sleeve,
                          "anchor_tp_r": meta.get("sig_tp_r"),
                          "exit": meta.get("exit"),
                          "no_flatten": bool(
                              meta.get("no_flatten", False)),
                          "entries_used": 0, "open_position": False,
                          "eligible": False, "eligible_since": None,
                          "scan_after": None, "last_exit_at": None}
                    chains[symbol] = ch
                ch["entries_used"] = int(ch.get("entries_used", 0)) + 1
                ch["open_position"] = True
                ch["eligible"] = False
                _zone_event({"event": "entered", "symbol": symbol,
                             "engine": engine, "sleeve": sleeve,
                             "cycle": cycle,
                             "side": "long" if side == 1 else "short",
                             "entry_level": entry_level,
                             "fill_ref": entry_ref, "qty": qty,
                             "stop_price": stop_price,
                             "target_price": tp_price,
                             "touch_bar_time": touch_bar_time})
                notes.append(
                    f"sr_zone_live ENTER: {symbol} {engine} "
                    f"({sleeve}) cycle {cycle} "
                    f"{'LONG' if side == 1 else 'SHORT'} x{qty} — "
                    f"zone touch at {entry_level:.2f}, fill ref "
                    f"${entry_ref:.2f}, stop ${stop_price:.2f}, "
                    f"target {tp_price}")
                return "entered"

            zone_syms = sorted(set(armed) | set(chains))
            zbars = _batch_bars(zone_syms, "5min") if zone_syms else {}

            # -- chain exits: a zone position that has left state
            # makes its chain recycle-eligible for the rest of the
            # day (frozen rule: eligibility starts at the exit).
            for sym, ch in list(chains.items()):
                if ch.get("open_position") \
                        and sym not in state.get("positions", {}):
                    ch["open_position"] = False
                    ch["eligible"] = True
                    ch["eligible_since"] = now_et.isoformat()
                    ch["last_exit_at"] = now_et.isoformat()
                    day_bars = [b for b in (zbars.get(sym) or [])
                                if b["t"].astimezone(ET).date()
                                == now_et.date()]
                    ch["scan_after"] = (day_bars[-1]["t"].isoformat()
                                        if day_bars
                                        else now_et.isoformat())
                    _zone_event({"event": "recycle_armed",
                                 "symbol": sym,
                                 "engine": ch.get("engine"),
                                 "sleeve": ch.get("sleeve"),
                                 "entries_used":
                                     ch.get("entries_used")})
                    notes.append(
                        f"sr_zone_live RECYCLE ARMED: {sym} "
                        f"({ch.get('engine')}) — zone trade exited, "
                        f"re-entry scanning for the rest of today "
                        f"({ch.get('entries_used')}/"
                        f"{SR_ZONE_MAX_ENTRIES} entries used)")

            # -- armed setups: expiry, then the touch check.
            for sym in list(armed):
                z = armed[sym]
                cap_dt = _zone_cap_dt(z.get("no_flatten", False))
                day_bars = [b for b in (zbars.get(sym) or [])
                            if b["t"].astimezone(ET).date()
                            == now_et.date()]
                sig_t = _parse_time(z.get("signal_bar_time") or "")
                touch_bar = None
                for b in day_bars:
                    if sig_t is not None and b["t"] <= sig_t:
                        continue  # strictly after the signal bar
                    if b["t"] >= cap_dt:
                        break  # the touch window ends at the cap
                    if sr_zone_touched(b, z["entry_level"], z["side"]):
                        touch_bar = b
                        break
                if touch_bar is not None and now_et < cap_dt:
                    verdict = _zone_enter(
                        sym,
                        {"engine": z["engine"], "sleeve": z["sleeve"],
                         "side": z["side"], "cycle": 0,
                         "no_flatten": z.get("no_flatten", False),
                         "exit": z.get("exit"),
                         "sig_tp_r": z.get("sig_tp_r")},
                        z["entry_level"], z["stop_price"],
                        z.get("tp_price"),
                        touch_bar["t"].isoformat())
                    if verdict in ("entered", "expire"):
                        del armed[sym]
                    continue
                if now_et >= cap_dt:
                    _zone_event({"event": "expired_untouched",
                                 "symbol": sym,
                                 "engine": z.get("engine"),
                                 "sleeve": z.get("sleeve"),
                                 "side": "long" if z["side"] == 1
                                 else "short",
                                 "entry_level": z["entry_level"],
                                 "stop_price": z["stop_price"],
                                 "target_price": z.get("tp_price")})
                    notes.append(
                        f"sr_zone_live EXPIRED: {sym} "
                        f"{z.get('engine')} zone at "
                        f"{z['entry_level']:.2f} never touched — "
                        f"no trade")
                    del armed[sym]

            # -- Recycle re-entries: fresh zone + angle on every
            # candidate bar after the last exit, exactly the frozen
            # scan — a re-entry needs the recomputed angle agreeing
            # AND the bar trading through the fresh near edge.
            if zone_cfg.get("recycle_enabled", False):
                for sym, ch in list(chains.items()):
                    if not ch.get("eligible") \
                            or ch.get("open_position"):
                        continue
                    if sym in armed \
                            or sym in state.get("positions", {}):
                        continue  # an armed setup / a position leads
                    if int(ch.get("entries_used", 0)) \
                            >= SR_ZONE_MAX_ENTRIES:
                        continue  # the day's 3 entries are used
                    cap_dt = _zone_cap_dt(ch.get("no_flatten", False))
                    if now_et >= cap_dt:
                        ch["eligible"] = False
                        continue
                    fbars = zbars.get(sym) or []
                    scan_after = _parse_time(
                        ch.get("scan_after") or "")
                    for idx, b in enumerate(fbars):
                        if b["t"].astimezone(ET).date() \
                                != now_et.date():
                            continue
                        if scan_after is not None \
                                and b["t"] <= scan_after:
                            continue  # strictly after the exit bar
                        if b["t"] >= cap_dt:
                            break
                        snap = sr_zone_snapshot(fbars[:idx],
                                                ch["side"])
                        if snap["agreement"] != "Y" \
                                or snap["overlay_entry_level"] is None \
                                or snap["overlay_stop"] is None:
                            continue  # no entry on this bar; scan on
                        if not sr_zone_touched(
                                b, snap["overlay_entry_level"],
                                ch["side"]):
                            continue
                        tp_price = sr_zone_tp_price(
                            snap, ch["side"], ch.get("anchor_tp_r"))
                        if tp_price is not None:
                            try:
                                validate_target(
                                    snap["overlay_entry_level"],
                                    ch["side"], tp_price)
                            except ValueError:
                                continue
                        _zone_enter(
                            sym,
                            {"engine": ch["engine"],
                             "sleeve": ch["sleeve"],
                             "side": ch["side"],
                             "cycle": int(ch.get("entries_used", 1)),
                             "no_flatten": ch.get("no_flatten",
                                                  False),
                             "exit": ch.get("exit"),
                             "sig_tp_r": ch.get("anchor_tp_r")},
                            snap["overlay_entry_level"],
                            snap["overlay_stop"], tp_price,
                            b["t"].isoformat())
                        break  # one verdict per chain per run

        # orb5 per-run signal map (day sleeve only; filled by the
        # orb5 block inside the day iteration, before its Pass 2).
        orb5_by_symbol = {}
        orb5_only_symbols = set()

        for sleeve in ("scalp", "day", "swing"):
            sleeve_cfg = cfg["sleeves"][sleeve]
            # DESIGN REPAIR 2026-11-29 (audit S2): set per sleeve
            # iteration below when SPY is flat on the swing sleeve;
            # initialized here so every path through the sleeve loop
            # has it bound.
            flat_pairs_only = False
            if not sleeve_cfg.get("enabled", True):
                continue
            research_window = cfg.get("research_window_et", "09:45-15:50")
            in_window = True
            in_research_window = True
            if sleeve in ("scalp", "day"):
                window = sleeve_cfg.get("window_et", "10:00-15:45")
                # 2026-11-27 repair: cap both windows at today's
                # flatten time (no-op on full days — see
                # _cap_window_end) so no entries are scanned or
                # placed after the session's flatten on half days.
                window = _cap_window_end(window, flatten_et, minus_min=5)
                research_window = _cap_window_end(
                    research_window, flatten_et, minus_min=0)
                in_window = in_et_window(window, now_et)
                in_research_window = in_et_window(research_window, now_et)
                if not in_window and not in_research_window:
                    report["skipped"].append(
                        ("--", sleeve, "all",
                         f"outside windows {window} / {research_window} ET, "
                         f"no new {sleeve} trades"))
                    continue
            timeframe = sleeve_cfg["timeframe"]
            risk_pct = sleeve_cfg["risk_pct"]
            spy = 0
            flat_mode = False
            range_experts = set(spy_cfg.get("range_experts", []) or [])
            # Nasdaq filter state for this sleeve (owner-directed
            # 2026-11-18): ndq_active stays False — and the cohort
            # falls back to the SPY read via _effective_filter —
            # unless the QQQ computation below succeeds.
            ndq_cfg = cfg.get("nasdaq_filter", {}) or {}
            # Sector match filter state for this sleeve
            # (owner-directed 2026-11-19): stays None — and the
            # per-signal check fails open — unless the computation
            # below produces at least one usable sector ETF read.
            sf_cfg = cfg.get("sector_filter", {}) or {}
            sector_states = None
            ndq_cohort = set(ndq_cfg.get("cohort", []) or [])
            ndq_mode = ndq_cfg.get("mode", "vs_open")
            ndq = 0
            ndq_flat_mode = False
            ndq_active = False
            if spy_enabled:
                spy_bars = _batch_bars(["SPY"], timeframe).get("SPY", [])
                spy = spy_side(spy_bars, spy_mode, timeframe)
                flat_pct = spy_flat_pct(spy_bars, timeframe)
                threshold = float(spy_cfg.get("flat_threshold_pct", 0.15))
                flat_mode = bool(
                    spy_cfg.get("flat_mode") == "range_scalp"
                    and flat_pct is not None and flat_pct < threshold)
                report.setdefault("spy_filter", {})[sleeve] = {
                    "mode": spy_mode,
                    "side": "range_only" if flat_mode else "long_only" if spy == 1 else "short_only" if spy == -1 else "both",
                    "flat_pct": round(flat_pct, 3) if flat_pct is not None else None,
                    "flat_mode": flat_mode,
                }
                if flat_mode and sleeve == "swing":
                    report["skipped"].append(
                        ("SPY", sleeve, "all",
                         f"spy_filter: SPY flat ({flat_pct:.3f}% < {threshold}%), "
                         f"range/scalp only, swing off"))
                    # DESIGN REPAIR 2026-11-29 (audit S2): the pairs
                    # engine's design fires ONLY when SPY is flat (its
                    # docstring's mandatory SPY rule) — this skip used
                    # to kill its scan entirely, so the one engine
                    # designed for flat days never ran on them. The
                    # sleeve stays off for every other swing engine:
                    # flat_pairs_only gates the stage2 scan and the
                    # per-signal loop below; only the pairs
                    # cross-sectional scan proceeds.
                    flat_pairs_only = True
                # Staleness warning: newest completed 5-min bar older than threshold.
                if timeframe == "5min" and spy_bars:
                    newest = spy_bars[-1].get("t")
                    if newest is not None:
                        age_min = (datetime.now(timezone.utc) - newest).total_seconds() / 60.0
                        stale_after = int((cfg.get("data", {}) or {}).get("stale_bar_minutes", 30))
                        if age_min > stale_after:
                            notes.append(f"STALE DATA: newest 5-min SPY bar is "
                                         f"{age_min:.0f} min old (>{stale_after} min) — "
                                         f"entries are priced off old bars")
            # --- Nasdaq filter (owner-directed 2026-11-18): the
            # cohort follows QQQ with the same vs_open math and flat
            # rule as SPY, using the nasdaq block's own threshold.
            # Fail-open to SPY: unusable QQQ bars (flat_pct None)
            # leave ndq_active False, so _effective_filter routes the
            # cohort to the SPY read for this run, with a loud note.
            if spy_enabled and ndq_cfg.get("enabled", False):
                ndq_symbol = ndq_cfg.get("symbol", "QQQ")
                ndq_bars = _batch_bars([ndq_symbol], timeframe).get(ndq_symbol, [])
                ndq_pct = spy_flat_pct(ndq_bars, timeframe)
                if ndq_pct is None:
                    notes.append("NASDAQ FILTER OPEN: no usable QQQ bars "
                                 "— cohort following SPY filter this run")
                else:
                    ndq = spy_side(ndq_bars, ndq_mode, timeframe)
                    ndq_threshold = float(ndq_cfg.get("flat_threshold_pct", 0.15))
                    ndq_flat_mode = bool(
                        ndq_cfg.get("flat_mode") == "range_scalp"
                        and ndq_pct < ndq_threshold)
                    ndq_active = True
                    report.setdefault("nasdaq_filter", {})[sleeve] = {
                        "mode": ndq_mode,
                        "side": "range_only" if ndq_flat_mode else "long_only" if ndq == 1 else "short_only" if ndq == -1 else "both",
                        "flat_pct": round(ndq_pct, 3),
                        "flat_mode": ndq_flat_mode,
                    }
                    # Staleness warning, mirroring the SPY one above.
                    if timeframe == "5min" and ndq_bars:
                        newest = ndq_bars[-1].get("t")
                        if newest is not None:
                            age_min = (datetime.now(timezone.utc) - newest).total_seconds() / 60.0
                            stale_after = int((cfg.get("data", {}) or {}).get("stale_bar_minutes", 30))
                            if age_min > stale_after:
                                notes.append(f"STALE DATA: newest 5-min QQQ bar is "
                                             f"{age_min:.0f} min old (>{stale_after} min) — "
                                             f"entries are priced off old bars")
            # --- Sector match filter (owner-directed 2026-11-19):
            # per-ETF vs_open side/flat reads for the sector ETFs,
            # computed once per sleeve from one batch fetch alongside
            # SPY/QQQ. Day/scalp sleeves only (the swing sleeve is
            # out of scope). FAIL-OPEN, Nasdaq-filter precedent: if
            # NO sector ETF produces a usable read, sector_states
            # stays None and the check is skipped for the whole run
            # (loud note). An individual ETF with unusable bars
            # leaves only its own sector unchecked (loud note); a
            # sector label with no ETF mapping leaves its symbols
            # unchecked (loud note, symbols listed once here).
            if sf_cfg.get("enabled", False) and sleeve in ("day", "scalp"):
                etf_map = sf_cfg.get("etf_map", {}) or {}
                etfs = sorted({e for e in etf_map.values() if e})
                if etfs:
                    sec_bars = _batch_bars(etfs, timeframe)
                    _states, _any_usable = sector_states_from_bars(
                        cfg, sec_bars, timeframe)
                    if _any_usable:
                        sector_states = _states
                        for _etf in etfs:
                            if not _states[_etf]["usable"]:
                                notes.append(
                                    f"SECTOR FILTER OPEN: no usable "
                                    f"{_etf} bars — {_etf} sector "
                                    f"unchecked this run")
                        report.setdefault("sector_filter", {})[sleeve] = {
                            "mode": sf_cfg.get("mode", "match"),
                            "sectors": {
                                etf: {
                                    "side": ("flat" if st["flat"] else
                                             _sector_dir_word(st["side"])),
                                    "flat_pct": (round(st["flat_pct"], 3)
                                                 if st["flat_pct"]
                                                 is not None else None),
                                    "flat": st["flat"],
                                }
                                for etf, st in _states.items()
                                if st["usable"]},
                        }
                    else:
                        notes.append(
                            "SECTOR FILTER OPEN: no usable sector bars "
                            "— sector check skipped this run")
                _unmapped = {}
                for _sym in tradeable_symbols(cfg):
                    _lab = sectors.get(_sym)
                    if _lab and _lab not in etf_map:
                        _unmapped.setdefault(_lab, []).append(_sym)
                if _unmapped:
                    notes.append(
                        "SECTOR FILTER: no ETF mapping for sector(s) "
                        + "; ".join(
                            f"{lab} ({', '.join(sorted(syms))})"
                            for lab, syms in sorted(_unmapped.items()))
                        + " — those symbols unchecked (fail-open)")
            # Pass 1: fetch all bars (cross-sectional engines rank the
            # whole watchlist, so every symbol's bars are needed first).
            # Tradeable symbols only — the SPY filter symbol is excluded
            # here (2026-11-09: it was traded by mistake via crabel_nr7).
            all_bars = {}
            _pass1, _pass1_source = _batch_bars_full(
                tradeable_symbols(cfg), timeframe)
            report["data"] = _pass1_source
            for symbol in tradeable_symbols(cfg):
                bars = _pass1.get(symbol) or []
                if len(bars) < 51:
                    continue
                all_bars[symbol] = bars
            # Cross-sectional research signals, keyed by symbol.
            cross_by_symbol = {}
            if in_research_window and RESEARCH_AVAILABLE:
                for xname in CROSS_SECTIONAL.get(sleeve, []):
                    try:
                        # DESIGN REPAIR 2026-11-29 (audit S2): pairs'
                        # designed SPY state is "flat/both" — the
                        # bot's flat band (+/-0.15%) or a zero side.
                        # The raw daily side passed here is +/-1 on
                        # nearly every day, which starved the engine
                        # (signal_cross returns [] unless spy_side ==
                        # 0). Pairs gets the flat-aware side; other
                        # cross engines keep the raw side.
                        _xspy = spy
                        if xname == "pairs" and (flat_mode or not spy):
                            _xspy = 0
                        xsigs = research_scan_cross(all_bars, [xname], spy_side=_xspy)
                    except Exception as e:  # noqa: BLE001
                        notes.append(f"cross-sectional {xname} failed: {e}")
                        continue
                    for xs in xsigs:
                        cross_by_symbol.setdefault(xs.get("symbol"), []).append(xs)
            # Stage-2 RS swing engine (owner-directed 2026-11-17):
            # bot-native (not part of the research package), evaluated
            # once per swing run over the run-scope daily cache — the
            # watchlist fetch includes SPY, which the benchmark gate
            # and the RS comparison need. Signals join the unified
            # per-symbol loop below, so the rollout gate, SPY filter,
            # news gate, swing dedupe (one entry per symbol per signal
            # date), streak sizing and caps all apply unchanged.
            stage2_by_symbol = {}
            if sleeve == "swing" and in_research_window \
                    and not flat_pairs_only:
                try:
                    daily_all, _s2src = _batch_bars_full(
                        list(cfg["watchlist"]), "daily")
                    spy_dbars = daily_all.get("SPY", [])
                    for _sym in tradeable_symbols(cfg):
                        _sig = stage2_rs_signal(
                            cfg, daily_all.get(_sym) or [], spy_dbars)
                        if _sig:
                            stage2_by_symbol[_sym] = [_sig]
                except Exception as e:  # noqa: BLE001 - engine off this run
                    notes.append(f"stage2_rs scan failed ({e}) — "
                                 f"engine off this run")
            # ORB-5 Stocks in Play (owner-directed LIVE 2026-11-21;
            # ORB5_STOCKS_IN_PLAY_SPEC.md + amendment): bot-native
            # day expert, cross-sectional like stage2_rs — the
            # universe is the screener movers/most-actives pool
            # plus the watchlist, ranked by opening relative
            # volume; the top names' signals join the unified
            # per-symbol loop below, where the rollout gate,
            # dedupe, sizing and hard rails apply unchanged and
            # the SPY/sector/TSS/Doorman exemptions are scoped to
            # this expert (see the signal loop). Every generated
            # signal is written to the control ledger now; its
            # entered/blocked outcome is appended at the end of
            # the run.
            if sleeve == "day" and in_research_window \
                    and orb5_config(cfg)["enabled"]:
                try:
                    pool, screener_ok = orb5_candidate_pool(cfg, use_real)
                    if not screener_ok and use_real:
                        notes.append("orb5: screener pool unavailable "
                                     "— ranking the watchlist only "
                                     "this run")
                    # _batch_bars returns the whole run cache for
                    # the timeframe (Pass 1 + sector ETFs included),
                    # so restrict to the pool itself: the ranked
                    # universe is exactly screener ∪ watchlist.
                    _pool_all = _batch_bars(pool, timeframe)
                    pool_bars = {s: _pool_all[s] for s in pool
                                 if s in _pool_all}
                    ranked = orb5_rank_universe(pool_bars,
                                                now_et.date(), cfg)
                    ranked_syms = [r["symbol"] for r in ranked]
                    _daily_all = _batch_bars(ranked_syms, "daily") \
                        if ranked_syms else {}
                    daily_orb = {s: _daily_all[s] for s in ranked_syms
                                 if s in _daily_all}
                    for r in ranked:
                        _sym = r["symbol"]
                        _sig = orb5_signal(
                            _sym, pool_bars.get(_sym) or [],
                            daily_orb.get(_sym) or [],
                            r["relvol"], r["rank"], now_et.date(), cfg)
                        if _sig:
                            orb5_by_symbol[_sym] = [_sig]
                            orb5_generated.append(
                                {"symbol": _sym, "sig": _sig})
                            if not dry_run:
                                append_orb5_ledger({
                                    "event": "signal",
                                    "timestamp": now_et.isoformat(),
                                    "date": now_et.date().isoformat(),
                                    "symbol": _sym, "expert": "orb5",
                                    "sleeve": "day",
                                    "side": ("long" if _sig["side"] == 1
                                             else "short"),
                                    "side_int": _sig["side"],
                                    "relvol": round(r["relvol"], 4),
                                    "rank": r["rank"],
                                    "or_high": _sig["or_high"],
                                    "or_low": _sig["or_low"],
                                    "entry": _sig["entry"],
                                    "stop": _sig["stop"],
                                    "one_r": round(abs(
                                        _sig["entry"] - _sig["stop"]), 4),
                                    "signal_bar_time":
                                        _sig["signal_bar_time"],
                                    "rail_blocked": None})
                    if ranked:
                        notes.append(
                            "orb5 universe (top opening RelVol): "
                            + ", ".join(f"{r['symbol']} "
                                        f"{r['relvol']:.2f}"
                                        for r in ranked))
                    # Ranked names join this sleeve's bar map so
                    # Pass 2 iterates them. A name outside the
                    # watchlist is scanned for orb5 ONLY — no other
                    # engine's universe changes. A watchlist name
                    # still needs Pass 1's 51-bar floor to join.
                    _tradeable = set(tradeable_symbols(cfg))
                    for _sym in ranked_syms:
                        _pb = pool_bars.get(_sym)
                        if not _pb:
                            continue
                        if _sym not in _tradeable:
                            orb5_only_symbols.add(_sym)
                            all_bars.setdefault(_sym, _pb)
                        elif len(_pb) >= 51:
                            all_bars.setdefault(_sym, _pb)
                except Exception as e:  # noqa: BLE001 - engine off this run
                    notes.append(f"orb5 scan failed ({e}) — "
                                 f"engine off this run")
            # Pass 2: per-symbol scan + the existing signal handling.
            for symbol, bars in all_bars.items():
                # FAITHFUL SCALP BUILD 2026-11-30 (owner): the scalp
                # sleeve trades the large-cap watchlist ONLY — symbols
                # in sleeves.scalp.exclude_symbols (the six mid/small
                # cohort names) produce no scalp signals at all. Other
                # sleeves' universes are unchanged; position
                # management is separate and unaffected.
                if sleeve == "scalp" and symbol in (
                        sleeve_cfg.get("exclude_symbols") or []):
                    report["skipped"].append(
                        (symbol, sleeve, "all",
                         "faithful scalp build: mid/small cohort name "
                         "excluded from the scalp universe "
                         "(large caps only)"))
                    continue
                scan_bars = bars[-300:]  # experts need at most 51 bars
                if sleeve == "day" and symbol in orb5_only_symbols:
                    # orb5-only name (screener pool, not on the
                    # watchlist): no other engine scans it — every
                    # other expert's universe is unchanged.
                    signals = []
                else:
                    signals = scan(scan_bars, sleeve_cfg["experts"]) if in_window else []
                    if in_research_window and RESEARCH_AVAILABLE:
                        research_bars = bars[-1600:]  # noise-area needs 14 sessions
                        signals = signals + research_scan(
                            research_bars, SLEEVE_RESEARCH.get(sleeve, []))
                signals = signals + cross_by_symbol.get(symbol, [])
                signals = signals + stage2_by_symbol.get(symbol, [])
                if sleeve == "day":
                    signals = signals + orb5_by_symbol.get(symbol, [])
                signals = combine_signals(signals)
                # Signal date for swing dedupe: last completed daily bar's date.
                signal_date = None
                if sleeve == "swing" and scan_bars:
                    t = scan_bars[-1].get("t")
                    signal_date = t.astimezone(ET).date().isoformat() if t else date.today().isoformat()
                for sig in signals:
                    # --- filter-symbol guard (defense in depth — Pass 1
                    # already excludes it): the SPY filter symbol is
                    # never traded, whatever engine fired on it.
                    if symbol in filter_symbols:
                        report["skipped"].append(
                            (symbol, sleeve, sig["expert"],
                             "filter symbol (SPY) is never traded"))
                        continue
                    # --- flat-day swing gate (DESIGN REPAIR
                    # 2026-11-29, audit S2): on a flat day the swing
                    # sleeve is off for every engine EXCEPT pairs,
                    # whose design fires only when SPY is flat. Runs
                    # BEFORE the rollout gate so non-pairs swing
                    # engines behave exactly as they did when the
                    # sleeve was skipped wholesale (no trades, no
                    # log-only records on flat days).
                    if flat_pairs_only and sig["expert"] != "pairs":
                        report["skipped"].append(
                            (symbol, sleeve, sig["expert"],
                             "spy_filter: SPY flat — swing off "
                             "(pairs only on flat days)"))
                        continue
                    # --- rollout gate: log-only, live, or off.
                    if sig["expert"] in live_experts:
                        pass  # trades for real
                    elif sig["expert"] in log_only_experts:
                        report["log_only_signals"].append(
                            {**sig, "symbol": symbol, "sleeve": sleeve})
                        continue
                    else:
                        report["skipped"].append(
                            (symbol, sleeve, sig["expert"],
                             "not in rollout (log-only phase: raschke_soup only)"))
                        continue
                    # --- regime brain veto (Phase 2, OWNER
                    # OVERRIDE 2026-12-09) + Dispatcher selection
                    # (OWNER ORDER 2026-12-10): the expert must be
                    # deployed in the brain's current state, and a
                    # deployed expert still may not enter against
                    # the live posture. Restrict-only throughout.
                    _rb_blocked, _rb_reason = dispatcher_veto(
                        cfg, brain_posture, sig["expert"], sleeve,
                        sig["side"], range_experts, live_experts)
                    if _rb_blocked:
                        report["skipped"].append(
                            (symbol, sleeve, sig["expert"],
                             _rb_reason))
                        continue
                    # --- pairs stop-out cooldown (owner repair
                    # 2026-12-03, "Repair the losses"): a pairs leg
                    # closed by its broker stop earlier THIS session
                    # may not be re-entered in the same name today
                    # (Day 18: NFLX pairs stop-out -$211.80 at the
                    # 09:45 run, re-entered at 15:55). Entry layer
                    # only; governs NEW entries from the session the
                    # stop-out is reconciled in. Fails OPEN on
                    # unreadable cooldown state (helper logs loudly).
                    if sig["expert"] == "pairs" \
                            and pairs_stopout_cooldown_skip(
                                cfg, state, symbol,
                                now_et.date().isoformat(), notes):
                        report["skipped"].append(
                            (symbol, sleeve, sig["expert"],
                             "pairs stop-out cooldown: leg stopped "
                             "out earlier this session — no "
                             "same-session re-entry (owner repair "
                             "2026-12-03)"))
                        continue
                    # --- governing index for THIS symbol
                    # (owner-directed 2026-11-18): nasdaq_filter
                    # cohort symbols are governed by QQQ, everything
                    # else by SPY. The effective side/flat below feed
                    # the flat check, the side check and the
                    # trend-day-room call for this signal.
                    eff_side, eff_flat, eff_src = _effective_filter(
                        symbol, ndq_cohort, spy, flat_mode,
                        ndq, ndq_flat_mode, ndq_active)
                    # orb5 is EXEMPT from both SPY/QQQ checks below
                    # (frozen spec, 2026-11-21): its direction comes
                    # from each stock's own opening candle and the
                    # design is market-neutral — the index filter
                    # would block half its trades by construction.
                    # pairs is likewise EXEMPT (DESIGN REPAIR
                    # 2026-11-29, audit S2): the pair IS the SPY-flat
                    # trade — it only fires when SPY is flat/both, and
                    # its two legs are opposite sides by construction,
                    # so the side check would always kill one leg and
                    # break the pair. Both legs still pass the news
                    # gate and every rail below, per the pairs design.
                    if eff_flat and sig["expert"] not in range_experts \
                            and sig["expert"] != "orb5" \
                            and sig["expert"] != "pairs":
                        report["skipped"].append(
                            (symbol, sleeve, sig["expert"],
                             f"{'nasdaq_filter: QQQ' if eff_src == 'QQQ' else 'spy_filter: SPY'} flat, range experts only "
                             f"({sig['expert']} is trend/breakout)"))
                        continue
                    if spy_enabled and not eff_flat and eff_side != 0 \
                            and sig["side"] != eff_side \
                            and sig["expert"] != "orb5" \
                            and sig["expert"] != "pairs":
                        report["skipped"].append(
                            (symbol, sleeve, sig["expert"],
                             f"{'nasdaq_filter: QQQ' if eff_src == 'QQQ' else 'spy_filter: SPY'} "
                             f"{'up' if eff_side == 1 else 'down'} "
                             f"({ndq_mode if eff_src == 'QQQ' else spy_mode}), "
                             f"{'longs' if eff_side == 1 else 'shorts'} only"))
                        continue
                    # --- sector match filter (owner-directed
                    # 2026-11-19): a trend-family trade (six engines,
                    # day/scalp) proceeds only when the stock's
                    # sector ETF direction MATCHES the effective
                    # index direction (SPY, or QQQ for the Nasdaq
                    # cohort). Mismatch or a flat sector blocks; the
                    # helper fails open when disabled, out of scope,
                    # the index is flat/neutral, sector bars were
                    # unusable, or the sector has no ETF mapping.
                    sec_blocked, sec_reason = sector_match_decision(
                        cfg, sig["expert"], sleeve, symbol, sig["side"],
                        eff_side, eff_flat, eff_src, sector_states,
                        sectors)
                    if sec_blocked:
                        report["skipped"].append(
                            (symbol, sleeve, sig["expert"], sec_reason))
                        continue
                    # --- news direction gate: the symbol's 48h news
                    # sentiment restricts the side (owner-directed, untested).
                    if news_cfg.get("enabled", False) and news_scores:
                        nside = news_gate.news_side(
                            news_scores.get(symbol),
                            pos_threshold=float(news_cfg.get("pos_threshold", 0.15)),
                            neg_threshold=float(news_cfg.get("neg_threshold", -0.15)))
                        if nside != 0 and sig["side"] != nside:
                            report["skipped"].append(
                                (symbol, sleeve, sig["expert"],
                                 f"news gate: {symbol} news "
                                 f"{'positive' if nside == 1 else 'negative'} "
                                 f"({'longs' if nside == 1 else 'shorts'} only)"))
                            continue
                    # --- earnings blackout (owner-directed
                    # 2026-11-18): no NEW overnight hold — a
                    # no_flatten day engine (late_day_cont,
                    # eod_reversal) or any swing entry — when the
                    # symbol reports earnings today (after today's
                    # close) or on the next trading day (before that
                    # open). Intraday entries that flatten at 15:50
                    # are NOT blocked. Fail open: a None calendar
                    # (fetch/parse failure, note logged above)
                    # blocks nothing.
                    if earnings_blackout_applies(
                            cfg, sleeve, sig["expert"],
                            sig.get("no_flatten", False)):
                        edate = earnings_blackout_date(
                            earnings_calendar, symbol, now_et.date())
                        if edate is not None:
                            report["skipped"].append(
                                (symbol, sleeve, sig["expert"],
                                 f"earnings blackout: {symbol} reports "
                                 f"earnings {edate.isoformat()} — no new "
                                 f"overnight hold"))
                            notes.append(
                                f"earnings_blackout BLOCK: {symbol} "
                                f"{sig['expert']} ({sleeve}) earnings "
                                f"{edate.isoformat()}")
                            continue
                    # --- RS filter (trend engines only): longs need top-half
                    # RS, shorts need bottom-half RS.
                    if sig["expert"] in RS_TREND_ENGINES and RESEARCH_AVAILABLE:
                        ranks = _rs_ranks()
                        if ranks and not rs_rank_pass(sig["expert"], symbol, sig["side"], ranks):
                            report["skipped"].append(
                                (symbol, sleeve, sig["expert"],
                                 f"RS filter: {symbol} RS rank fails (side {sig['side']})"))
                            continue
                    # --- no duplicates: already holding this stock (Muse1),
                    # or an open order pending for it. Round-two item 5:
                    # the check also sees EVERY broker position, not just
                    # state.json — a position the broker shows (whether or
                    # not state knows about it) blocks repeat/opposite
                    # orders on that symbol.
                    if symbol in state.get("positions", {}):
                        report["skipped"].append(
                            (symbol, sleeve, sig["expert"],
                             "already holds this stock (Muse1 position)"))
                        continue
                    if symbol in state.get("zone_armed", {}):
                        # SR zone live: one armed setup per stock —
                        # the first stands (the one-position-per-
                        # symbol rule applied to pending zone entries).
                        report["skipped"].append(
                            (symbol, sleeve, sig["expert"],
                             "zone setup already armed for this stock "
                             "(sr_zone_live) — first setup stands"))
                        continue
                    if symbol in broker_positions:
                        report["skipped"].append(
                            (symbol, sleeve, sig["expert"],
                             "broker already holds this stock (not in state) "
                             "— no new order"))
                        continue
                    if any(str(getattr(o, "symbol", "")) == symbol for o in broker_open_orders):
                        report["skipped"].append(
                            (symbol, sleeve, sig["expert"],
                             "open order already pending for this stock"))
                        continue
                    # --- shortable check (fail-closed for shorts).
                    if sig["side"] == -1 and not broker.shortable(symbol):
                        report["skipped"].append(
                            (symbol, sleeve, sig["expert"],
                             "not shortable (or could not verify) — no short"))
                        continue
                    # --- orb5 dedupe: one entry per stock per day
                    # (frozen spec). The signal itself fires only
                    # on the first-break run; this state key also
                    # covers a stop-out followed by any later
                    # re-fire the same day.
                    if sig["expert"] == "orb5":
                        okey = (f"{symbol}:orb5:"
                                f"{now_et.date().isoformat()}")
                        if okey in state.get("orb5_signals_seen", {}):
                            report["skipped"].append(
                                (symbol, sleeve, sig["expert"],
                                 "orb5: already entered this stock "
                                 "today (one entry per stock per day)"))
                            continue
                    # --- swing dedupe: one entry per signal.
                    if sleeve == "swing":
                        key = f"{symbol}:{sig['expert']}:{signal_date}"
                        if key in state.get("swing_signals_seen", {}):
                            report["skipped"].append(
                                (symbol, sleeve, sig["expert"],
                                 f"swing signal already acted on ({signal_date})"))
                            continue
                    entry = sig["entry"]
                    stop_dist = abs(entry - sig["stop"])
                    if stop_dist <= 0:
                        continue
                    # --- trend-day room (owner-directed 2026-11-17,
                    # untested, forward-judged): on a confirmed SPY
                    # trend day, a listed trend engine trading WITH the
                    # trend gets its stop distance x the configured
                    # multiplier. The position's one_r IS this stop
                    # distance (see state tracking below), so the
                    # trailing stop (0.5 x one_r in virtual_stop_levels)
                    # widens by the same factor. Sizing right below
                    # divides risk dollars by stop_dist, so the wider
                    # stop shrinks qty and dollar risk per trade stays
                    # constant. The signal dict is COPIED with the
                    # widened stop — never mutated in place — so every
                    # downstream use (sizing, costs, target resolution,
                    # stop validation, the submitted bracket, state)
                    # sees the one widened stop consistently.
                    room_mult = trend_day_room_multiplier(
                        cfg, sig["expert"], sig["side"], eff_side, eff_flat)
                    base_stop_dist = None
                    if room_mult != 1.0:
                        base_stop_dist = stop_dist
                        stop_dist = stop_dist * room_mult
                        if sig["expert"] == "vcp":
                            # DESIGN REPAIR 2026-11-29 (audit D8):
                            # vcp's design caps the stop at 8% from
                            # entry (stop = max(stop, entry x 0.92));
                            # the x1.5 room widening could push an 8%
                            # stop to ~12%. The design cap wins: clamp
                            # the widened distance at 8% of entry.
                            _cap = 0.08 * entry
                            if stop_dist > _cap:
                                stop_dist = _cap
                        sig = {**sig,
                               "stop": entry - sig["side"] * stop_dist}
                        notes.append(
                            f"trend_day_room x{room_mult:g}: "
                            f"{sig['expert']} {symbol} "
                            f"{'LONG' if sig['side'] == 1 else 'SHORT'} "
                            f"stop distance ${base_stop_dist:.2f} -> "
                            f"${stop_dist:.2f} ({eff_src} trend day)")
                    # --- lien_zeros stop floor (owner-directed
                    # 2026-11-30, "analyze losers and fix"): floor the
                    # stop distance at 0.25 x daily ATR(14) through the
                    # prior close when the design stop is tighter —
                    # same copy-never-mutate pattern as trend-day room
                    # above, so sizing (which divides risk dollars by
                    # stop_dist), target resolution (2R off the floored
                    # stop), validation and the submitted bracket all
                    # see the one floored stop. Fails OFF: any fetch or
                    # ATR problem leaves the design stop untouched.
                    _lz_floor_cfg = cfg.get(
                        "lien_zeros_stop_floor", {}) or {}
                    if _lz_floor_cfg.get("enabled", False) and \
                            sig["expert"] in (
                                _lz_floor_cfg.get("engines", []) or []):
                        _floor_dist = None
                        try:
                            _dbars = _batch_bars(
                                [symbol], "daily").get(symbol, [])
                            _floor_dist = lien_stop_floor_distance(
                                cfg, sig["expert"],
                                experts.atr(_dbars, 14))
                        except Exception:  # noqa: BLE001 - floor off
                            _floor_dist = None
                        if _floor_dist is not None and \
                                stop_dist < _floor_dist:
                            _pre_floor = stop_dist
                            stop_dist = _floor_dist
                            sig = {**sig,
                                   "stop": entry - sig["side"] * stop_dist}
                            notes.append(
                                f"lien_stop_floor 0.25x daily ATR: "
                                f"{sig['expert']} {symbol} "
                                f"{'LONG' if sig['side'] == 1 else 'SHORT'} "
                                f"stop distance ${_pre_floor:.2f} -> "
                                f"${stop_dist:.2f}")
                    # --- bad-day throttle / hot-streak boost
                    # (owner-directed 2026-11-17, untested,
                    # forward-judged): per engine, per day — an engine
                    # closing losers today gets its risk dollars
                    # stepped down before sizing, an engine closing
                    # winners gets them stepped up (throttle wins any
                    # tie). Evaluated fresh at every entry on the
                    # closes reconcile_state has recorded so far
                    # today; nothing latches. The multiplier feeds
                    # sizing ONLY (risk_pct x mult -> risk dollars x
                    # mult -> qty), composing with the trend-day-room
                    # stop widening above; the notional cap inside
                    # vol_scaled_size, the daily loss cap, and the
                    # max-open caps are untouched.
                    form_mult, form_side, form_tier = \
                        bad_day_form_multiplier(
                            cfg, sig["expert"], state.get("day_closes", []))
                    if form_side == "throttle":
                        notes.append(
                            f"bad_day_throttle tier{form_tier} "
                            f"x{form_mult:g}: {sig['expert']} "
                            f"({'2 consecutive losses today' if form_tier == 1 else '3 of last 5 closes are losses today'})")
                    elif form_side == "boost":
                        notes.append(
                            f"hot_streak_boost tier{form_tier} "
                            f"x{form_mult:g}: {sig['expert']} "
                            f"({'2 consecutive wins today' if form_tier == 1 else '3 of last 5 closes are wins today'})")
                    # --- trend-strength sizing (owner-directed
                    # 2026-11-19, LIVE — see the sizing section
                    # above): for the six trend engines in day/scalp
                    # the base risk % comes from the frozen score
                    # ladder, computed fresh on this symbol's bars,
                    # side-aligned; the streak multiplier applies on
                    # top and the final % is capped at 5%. A score
                    # that cannot be computed fails LOUD and falls
                    # back to the sleeve's fixed % (the exact
                    # pre-existing sizing). Every in-scope decision
                    # is written to the sizing log. This sizing
                    # qualifies the signal (cost check, gate-block
                    # record, zone arming below); a zone entry
                    # re-sizes on the zone stop at entry time.
                    tss_dec = trend_strength_sizing_decision(
                        cfg, sig["expert"], sleeve, sig["side"], bars,
                        timeframe,
                        now_utc=now_et.astimezone(timezone.utc))
                    eff_risk_pct, tss_capped = tss_effective_risk_pct(
                        tss_dec, risk_pct, form_mult)
                    if tss_dec["in_scope"]:
                        if not dry_run:
                            append_tss_sizing_log({
                                "timestamp": now_et.isoformat(),
                                "date": now_et.date().isoformat(),
                                "path": "signal",
                                "symbol": symbol,
                                "engine": sig["expert"],
                                "sleeve": sleeve,
                                "side": ("long" if sig["side"] == 1
                                         else "short"),
                                "score": tss_dec["score"],
                                "ladder_pct": (
                                    round(tss_dec["ladder_pct"] * 100, 4)
                                    if tss_dec["ladder_pct"] is not None
                                    else None),
                                "throttle_mult": form_mult,
                                "final_pct": round(eff_risk_pct * 100, 4),
                                "capped": tss_capped,
                                "fallback": not tss_dec["ok"],
                                "reason": tss_dec["reason"],
                                "components_available":
                                    tss_dec["components_available"],
                                "angle_ratio": (
                                    round(tss_dec["angle_ratio"], 4)
                                    if tss_dec["angle_ratio"] is not None
                                    else None),
                            })
                        if tss_dec["ok"]:
                            notes.append(
                                f"trend_strength_sizing: {symbol} "
                                f"{sig['expert']} ({sleeve}) score "
                                f"{tss_dec['score']} -> "
                                f"{tss_dec['ladder_pct'] * 100:g}% "
                                f"x{form_mult:g} = "
                                f"{eff_risk_pct * 100:g}%"
                                + (" (capped at 5%)" if tss_capped
                                   else ""))
                        else:
                            notes.append(
                                f"TREND STRENGTH SIZING OPEN: {symbol} "
                                f"{sig['expert']} ({sleeve}) score "
                                f"unavailable ({tss_dec['reason']}) "
                                f"— fixed {risk_pct * 100:g}% sleeve "
                                f"sizing, no ladder sizing")
                    # Sizing on AVAILABLE equity, not full account equity.
                    avail = available_equity(equity, open_positions)
                    qty, notional = vol_scaled_size(
                        avail, eff_risk_pct, stop_dist, entry,
                        max_notional_pct=cfg["risk"]["max_notional_pct"])
                    if qty <= 0:
                        report["skipped"].append((symbol, sleeve, sig["expert"], "size 0 after vol scaling"))
                        continue
                    # Costs on the ACTUAL risk dollars (qty x stop distance
                    # after the notional cap), not the intended risk.
                    risk_dollars = qty * stop_dist
                    trade_cost = costs(entry, qty,
                                       bps_per_side=overlay.get("costs_bps_per_side", 3.0),
                                       sec_fee_bps=overlay.get("sec_fee_bps", 0.1))
                    round_trip = trade_cost * 2
                    if round_trip >= risk_dollars:
                        report["skipped"].append(
                            (symbol, sleeve, sig["expert"],
                             f"round-trip cost ${round_trip:.2f} >= actual 1R risk ${risk_dollars:.2f}"))
                        continue
                    # Target: resolved ONCE, from one source (round-two
                    # items 1-3 — see resolve_target). An invalid target
                    # (TP at/below entry for a long, at/above for a short)
                    # skips the signal instead of ever reaching a broker.
                    try:
                        target_price, tp_r = resolve_target(sig, sleeve, cfg)
                    except ValueError as e:
                        report["skipped"].append(
                            (symbol, sleeve, sig["expert"],
                             f"invalid target — skipped, never submitted ({e})"))
                        continue
                    if tp_r is not None and tp_r * risk_dollars - round_trip <= 0:
                        report["skipped"].append(
                            (symbol, sleeve, sig["expert"],
                             "no edge after costs at target"))
                        continue
                    # --- fresh-price stop check (2026-11-09 14:55 XOM):
                    # the stop must still sit on the right side of the
                    # LIVE price, not just the signal bar's close. Skip
                    # the signal (retry next run) instead of submitting
                    # a bracket Alpaca will reject. Runs before any risk
                    # slot is consumed, so a skip costs nothing.
                    try:
                        _latest = getattr(broker, "latest_price", None)
                        last_price = _latest(symbol) if callable(_latest) else None
                    except Exception:
                        last_price = None
                    try:
                        validate_stop(entry, sig["side"], sig["stop"], last_price)
                    except ValueError as e:
                        report["skipped"].append(
                            (symbol, sleeve, sig["expert"],
                             f"stop invalid vs last price — skipped, retry next run ({e})"))
                        continue
                    sector = sectors.get(symbol, "unknown")
                    ok, reason = check_portfolio_limits(
                        open_positions, symbol, sector, sig["side"], sectors,
                        max_open=cfg["risk"]["max_open_day_scalp"] if sleeve != "swing" else cfg["risk"]["max_open_swing"],
                        max_per_sector=cfg["risk"]["max_per_sector"],
                        max_net_exposure_pct=cfg["risk"]["max_net_exposure_pct"],
                        equity=equity, new_notional=notional)
                    if not ok:
                        report["skipped"].append((symbol, sleeve, sig["expert"], reason))
                        continue
                    # Hard total cap: up to 5 open trades at once, all sleeves.
                    total_cap = int(cfg["risk"].get("max_open_total", 5))
                    if len(open_positions) >= total_cap:
                        report["skipped"].append((symbol, sleeve, sig["expert"], f"total max open {total_cap} reached"))
                        continue
                    ok, reason = risk.can_open(sleeve)
                    if not ok:
                        report["skipped"].append((symbol, sleeve, sig["expert"], reason))
                        continue
                    # --- SR angle gate (the Doorman's angle half,
                    # promoted LIVE by the owner 2026-11-18 — see
                    # the gate section above and the promotion
                    # addendum in SR_ANGLE_OVERLAY_SPEC.md): a
                    # listed trend engine in the day/scalp sleeve
                    # may not enter when the 20-bar angle is FLAT
                    # or points against the trade. Runs after
                    # sizing/target resolution so a block is logged
                    # with the exact would-be trade (qty, final
                    # widened stop, target) for the shadow grader.
                    # Fails open on unusable bars.
                    gate = sr_angle_gate_decision(
                        cfg, sig["expert"], sleeve, sig["side"], bars,
                        timeframe)
                    if gate["in_scope"] and gate["state"] is None:
                        notes.append(
                            f"SR ANGLE GATE OPEN: {symbol} "
                            f"{sig['expert']} ({sleeve}) angle "
                            f"unavailable — entry not blocked")
                    if gate["blocked"]:
                        report["skipped"].append(
                            (symbol, sleeve, sig["expert"],
                             f"sr_angle_gate: angle {gate['state']} "
                             f"(ratio {gate['ratio']:+.2f}) does not "
                             f"agree with "
                             f"{'long' if sig['side'] == 1 else 'short'} "
                             f"— trend entry blocked"))
                        notes.append(
                            f"sr_angle_gate BLOCK: {symbol} "
                            f"{sig['expert']} ({sleeve}) "
                            f"{'LONG' if sig['side'] == 1 else 'SHORT'} "
                            f"angle {gate['state']} "
                            f"ratio {gate['ratio']:+.2f}")
                        append_sr_angle_gate_block({
                            "timestamp": now_et.isoformat(),
                            "date": now_et.date().isoformat(),
                            "symbol": symbol,
                            "engine": sig["expert"],
                            "side": ("long" if sig["side"] == 1
                                     else "short"),
                            "side_int": sig["side"],
                            "sleeve": sleeve,
                            "qty": qty,
                            "entry": entry,
                            "stop_price": sig["stop"],
                            "one_r": stop_dist,
                            "target_price": target_price,
                            "tp_r": tp_r,
                            "risk_dollars": round(risk_dollars, 2),
                            "no_flatten": bool(
                                sig.get("no_flatten", False)),
                            "angle_ratio": round(gate["ratio"], 4),
                            "trend_state": gate["state"],
                        })
                        continue
                    # --- Trend-confirm LIVE gate (owner-directed
                    # 2026-11-25; TREND_CONFIRM_LIVE_SPEC.md): an
                    # in-scope trend signal that has passed EVERY
                    # check above (filters, sizing, caps, angle
                    # gate) does NOT submit its bracket — it ARMS.
                    # The arm freezes this bar as the signal bar,
                    # the exact stop the bracket would have used,
                    # the target as the signal defined it, and the
                    # risk % sizing assigned; the confirm phase
                    # (top of this new-entry section) enters only
                    # on a later 5-min close through the signal
                    # bar's high/low. Sits BEFORE the sr_zone_live
                    # arming below: while this gate is on, an
                    # in-scope signal arms here and does not also
                    # arm a zone setup. One arm per symbol+side —
                    # a re-signal changes nothing. An arm consumes
                    # no risk slot and counts against no cap. On a
                    # corrupt arms file (tc_ok False) the gate
                    # fails open and the signal falls through to
                    # the prior behavior.
                    if trend_confirm_in_scope(
                            cfg, sig["expert"], sleeve, timeframe) \
                            and tc_ok and tc_arms is not None:
                        _tc_key = f"{symbol}:{sig['side']}"
                        _tc_existing = tc_arms.get(_tc_key)
                        if _tc_existing is not None \
                                and _tc_existing.get("date") \
                                == now_et.date().isoformat():
                            report["skipped"].append(
                                (symbol, sleeve, sig["expert"],
                                 "trend_confirm_live: already "
                                 "armed for this symbol+side — "
                                 "first arm stands"))
                            notes.append(
                                f"TREND-CONFIRM ARM (already): "
                                f"{symbol} {sig['expert']} "
                                f"({sleeve}) — first arm stands, "
                                "re-signal ignored")
                            continue
                        _sig_bar = bars[-1]
                        _tc_target_price = None
                        _tc_tp_r = None
                        if sig.get("target") is not None:
                            # The signal defined an explicit
                            # target price: freeze the price.
                            _tc_target_price = target_price
                        elif tp_r is not None:
                            # The signal (or the sleeve TP it
                            # resolved through) defined tp_r:
                            # freeze the multiple; the price is
                            # recomputed off the confirmed entry.
                            _tc_tp_r = tp_r
                        tc_arms[_tc_key] = {
                            "symbol": symbol, "side": sig["side"],
                            "engine": sig["expert"],
                            "sleeve": sleeve,
                            "date": now_et.date().isoformat(),
                            "arm_time": now_et.isoformat(),
                            "signal_bar_time":
                                _sig_bar["t"].isoformat(),
                            "signal_high": float(_sig_bar["h"]),
                            "signal_low": float(_sig_bar["l"]),
                            "signal_entry": entry,
                            "stop_price": sig["stop"],
                            "target_price": _tc_target_price,
                            "tp_r": _tc_tp_r,
                            "risk_pct": eff_risk_pct,
                            "tss_score": (
                                tss_dec["score"]
                                if tss_dec["in_scope"] else None),
                            "no_flatten": bool(
                                sig.get("no_flatten", False)),
                            "exit": sig.get("exit"),
                        }
                        tc_dirty = True
                        notes.append(
                            f"TREND-CONFIRM ARM: {symbol} "
                            f"{sig['expert']} ({sleeve}) "
                            f"{'LONG' if sig['side'] == 1 else 'SHORT'}"
                            f" — trigger "
                            f"${float(_sig_bar['h'] if sig['side'] == 1 else _sig_bar['l']):.2f} "
                            f"(signal bar "
                            f"{_sig_bar['t'].isoformat()}), stop "
                            f"${sig['stop']:.2f}, risk "
                            f"{eff_risk_pct * 100:g}% — no entry "
                            "until a later 5-min bar closes "
                            "through the trigger")
                        continue
                    # SR zone live (owner-directed 2026-11-18, LIVE
                    # from Thu 2026-11-19): an in-scope trend signal
                    # ARMS a Doorman zone setup from this signal bar
                    # instead of entering at market; the zone phase
                    # above enters only on a later touch. The signal
                    # has already passed every filter, gate, sizing
                    # and limit check above (those qualify the
                    # SIGNAL); sizing is re-done on the zone R at
                    # entry. The angle must agree at arm time: the
                    # gate above fails OPEN on unusable bars, and a
                    # setup armed without an agreeing angle is not a
                    # Doorman trade — skipped outright, with no
                    # market fallback while the switch is on.
                    zone_dec = sr_zone_live_decision(
                        cfg, sig["expert"], sleeve, timeframe)
                    if zone_dec["in_scope"]:
                        ch_today = state.setdefault(
                            "zone_chains", {}).get(symbol)
                        if ch_today is not None \
                                and ch_today.get("date") \
                                == now_et.date().isoformat() \
                                and int(ch_today.get("entries_used", 0)) \
                                >= SR_ZONE_MAX_ENTRIES:
                            report["skipped"].append(
                                (symbol, sleeve, sig["expert"],
                                 "sr_zone_live: 3 zone entries already "
                                 "used on this stock today — daily cap"))
                            continue
                        snap = sr_zone_snapshot(bars, sig["side"])
                        if snap["overlay_entry_level"] is None:
                            report["skipped"].append(
                                (symbol, sleeve, sig["expert"],
                                 "sr_zone_live: no 50-bar pivot level "
                                 "on the entry side — no zone to arm"))
                            continue
                        if snap["overlay_stop"] is None \
                                or not snap["overlay_one_r"]:
                            report["skipped"].append(
                                (symbol, sleeve, sig["expert"],
                                 "sr_zone_live: no ATR — cannot build "
                                 "the zone stop"))
                            continue
                        if snap["agreement"] != "Y":
                            report["skipped"].append(
                                (symbol, sleeve, sig["expert"],
                                 "sr_zone_live: angle "
                                 f"{snap['trend_state']} does not "
                                 "agree with the trade at arm time — "
                                 "setup not armed"))
                            continue
                        tp_price_z = sr_zone_tp_price(
                            snap, sig["side"], tp_r)
                        if tp_price_z is not None:
                            try:
                                validate_target(
                                    snap["overlay_entry_level"],
                                    sig["side"], tp_price_z)
                            except ValueError as e:
                                report["skipped"].append(
                                    (symbol, sleeve, sig["expert"],
                                     f"sr_zone_live: zone target "
                                     f"invalid ({e})"))
                                continue
                        zrec = {
                            "date": now_et.date().isoformat(),
                            "symbol": symbol,
                            "engine": sig["expert"],
                            "sleeve": sleeve, "side": sig["side"],
                            "signal_time": now_et.isoformat(),
                            "signal_bar_time": bars[-1]["t"].isoformat(),
                            "entry_level": snap["overlay_entry_level"],
                            "zone_top": snap["zone_top"],
                            "zone_bottom": snap["zone_bottom"],
                            "zone_fallback": snap["zone_fallback"],
                            "stop_price": snap["overlay_stop"],
                            "one_r": snap["overlay_one_r"],
                            "tp_price": tp_price_z,
                            "tp_source": snap["tp_source"],
                            "atr14": snap["atr14"],
                            "angle_ratio": snap["angle_ratio"],
                            "trend_state": snap["trend_state"],
                            "no_flatten": bool(sig.get("no_flatten")),
                            "sig_tp_r": tp_r,
                            "exit": sig.get("exit"),
                        }
                        state.setdefault("zone_armed", {})[symbol] = zrec
                        zev = {"event": "armed",
                               "timestamp": now_et.isoformat(),
                               "date": zrec["date"], "symbol": symbol,
                               "engine": sig["expert"], "sleeve": sleeve,
                               "cycle": 0,
                               "side": "long" if sig["side"] == 1
                               else "short",
                               "entry_level": zrec["entry_level"],
                               "stop_price": zrec["stop_price"],
                               "target_price": tp_price_z,
                               "signal_bar_time":
                                   zrec["signal_bar_time"]}
                        report["zone_events"].append(zev)
                        if not dry_run:
                            append_sr_zone_live_event(zev)
                        notes.append(
                            f"sr_zone_live ARMED: {symbol} "
                            f"{sig['expert']} ({sleeve}) "
                            f"{'LONG' if sig['side'] == 1 else 'SHORT'}"
                            f" — zone near edge "
                            f"{zrec['entry_level']:.2f}, stop "
                            f"{zrec['stop_price']:.2f}, target "
                            f"{tp_price_z}; entry only on a later touch")
                        continue
                    sig_out = {**sig, "symbol": symbol, "sleeve": sleeve,
                               "qty": qty, "notional": round(notional, 2),
                               "available_equity": round(avail, 2),
                               "cost_one_side": round(trade_cost, 2),
                               "risk_dollars": round(risk_dollars, 2),
                               "tp_r": tp_r, "target_price": target_price}
                    if base_stop_dist is not None:
                        # Trend-day room attribution for the daily ledger.
                        sig_out["trend_day_room_mult"] = room_mult
                        sig_out["base_stop_dist"] = round(base_stop_dist, 4)
                    if form_side == "throttle":
                        # Bad-day throttle attribution for the ledger.
                        sig_out["bad_day_throttle_tier"] = form_tier
                        sig_out["bad_day_risk_mult"] = form_mult
                    elif form_side == "boost":
                        # Hot-streak boost attribution for the ledger.
                        sig_out["bad_day_boost_tier"] = form_tier
                        sig_out["bad_day_risk_mult"] = form_mult
                    if tss_dec["in_scope"]:
                        # Trend-strength sizing attribution for the
                        # ledger (score None on a loud fallback).
                        sig_out["tss_score"] = tss_dec["score"]
                        sig_out["tss_final_risk_pct"] = \
                            round(eff_risk_pct * 100, 4)
                    if sleeve == "swing":
                        sig_out["carryover"] = swing_should_carry(scan_bars, sig["side"])
                    report["signals"].append(sig_out)
                    risk.record_open(sleeve)
                    open_positions.append({"symbol": symbol, "sector": sector,
                                           "side": sig["side"], "notional": notional,
                                           "risk_dollars": round(risk_dollars, 2)})
                    # submit_bracket re-validates stop/target and raises
                    # ValueError on a bad one (e.g. the price moved in
                    # the seconds since the fresh-price check), and the
                    # real broker raises RuntimeError when Alpaca
                    # rejects a bracket and no order landed (verified
                    # by client_order_id first): BOTH are a skip, not a
                    # run-killing FATAL — main() only catches
                    # RuntimeError, and before 2026-11-13 a single 422
                    # (ACHR, CAT) aborted the whole run, management of
                    # the remaining book included. (A risk slot was
                    # already consumed above; it self-heals next run,
                    # when RiskState is re-seeded from state.)
                    try:
                        if dry_run or not use_real:
                            placed = broker.submit_bracket(
                                symbol, sig["side"], qty, entry, sig["stop"],
                                target_price,
                                sleeve, sig["expert"])
                            report["would_orders"].append(placed)
                        else:
                            placed = broker.submit_bracket(
                                symbol, sig["side"], qty, entry, sig["stop"],
                                target_price,
                                sleeve, sig["expert"],
                                tif="GTC" if sleeve == "swing" else "DAY")
                            report["orders"].append(placed)
                            # Track the new position in state (paper only).
                            state["positions"][symbol] = {
                                "symbol": symbol, "side": sig["side"], "qty": qty,
                                "entry": entry, "one_r": stop_dist,
                                "stop_price": placed.get("stop_price", sig["stop"]),
                                "target_price": placed.get("target_price", target_price),
                                "sleeve": sleeve, "expert": sig["expert"],
                                "no_flatten": bool(sig.get("no_flatten", False)),
                                "pair_id": sig.get("pair_id"),
                                # Pairs legs: the exit hook needs the pair's
                                # spread stats + the partner symbol (both legs'
                                # daily bars are fetched in manage_positions).
                                "pair_beta": sig.get("pair_beta"),
                                "pair_spread_mean": sig.get("pair_spread_mean"),
                                "pair_spread_sd": sig.get("pair_spread_sd"),
                                "pair_z_entry": sig.get("pair_z_entry"),
                                "pair_symbol": sig.get("pair_symbol"),
                                "entry_order_id": placed.get("order_id"),
                                "stop_order_id": placed.get("stop_order_id"),
                                "target_order_id": placed.get("target_order_id"),
                                "client_order_id": placed.get("client_order_id"),
                                "entry_filled": False, "peak": entry, "peak_r": 0.0,
                                "bars_held": 0, "be_moved": False,
                                "entry_time": now_et.isoformat(),
                            }
                            state["trades_today"] = state.get("trades_today", 0) + 1
                            if sleeve == "day":
                                # Day-sleeve count only: the max-new-day-trades
                                # cap is enforced against this, not the total
                                # (scalp trades must not consume day slots).
                                state["day_trades_today"] = state.get("day_trades_today", 0) + 1
                            if sleeve == "swing":
                                state.setdefault("swing_signals_seen", {})[
                                    f"{symbol}:{sig['expert']}:{signal_date}"] = True
                            if sig["expert"] == "orb5":
                                # One-entry-per-day key + the
                                # control-ledger attribution the
                                # exit grading reads back.
                                state.setdefault("orb5_signals_seen", {})[
                                    f"{symbol}:orb5:"
                                    f"{now_et.date().isoformat()}"] = True
                                state["positions"][symbol].update({
                                    "orb5": True,
                                    "orb5_relvol": sig.get("relvol"),
                                    "orb5_rank": sig.get("rank"),
                                    "orb5_or_high": sig.get("or_high"),
                                    "orb5_or_low": sig.get("or_low")})
                            if sig["expert"] == "bollinger_squeeze":
                                # FAITHFUL (f)3 (built 2026-11-30):
                                # the design's 2-ATR trail needs the
                                # signal-time ATR(14) — the exact ATR
                                # the signal's own stop used
                                # (experts.bollinger_squeeze computes
                                # stop = close -/+ 2 * atr(scan_bars)
                                # with the default 14). Stored on the
                                # position; manage_positions trails
                                # peak -/+ 2 x design_atr. If it
                                # cannot be computed the position
                                # simply carries none and the shared
                                # stair remains its trail (fallback).
                                try:
                                    _da = experts.atr(scan_bars)
                                except Exception:  # noqa: BLE001
                                    _da = None
                                if _da:
                                    state["positions"][symbol][
                                        "design_atr"] = round(
                                            float(_da), 4)
                    except (ValueError, RuntimeError) as e:
                        report["skipped"].append(
                            (symbol, sleeve, sig["expert"],
                             f"submit refused/rejected — skipped, retry next run ({e})"))
                        continue
    # --- orb5 control ledger: close out this run's generated
    # signals as entered or rail-blocked (their "signal" records
    # were written at generation time). The first skip reason
    # recorded for a signal is the operative block.
    if orb5_generated and not dry_run:
        _placed = {}
        for _o in report["orders"] + report["would_orders"]:
            if isinstance(_o, dict) and _o.get("expert") == "orb5":
                _placed[_o.get("symbol")] = _o
        for _g in orb5_generated:
            _sym = _g["symbol"]
            _sig = _g["sig"]
            _base = {"timestamp": now_et.isoformat(),
                     "date": now_et.date().isoformat(),
                     "symbol": _sym, "expert": "orb5", "sleeve": "day",
                     "side": ("long" if _sig["side"] == 1 else "short"),
                     "side_int": _sig["side"],
                     "relvol": _sig.get("relvol"),
                     "rank": _sig.get("rank"),
                     "or_high": _sig.get("or_high"),
                     "or_low": _sig.get("or_low"),
                     "entry": _sig["entry"], "stop": _sig["stop"],
                     "one_r": round(abs(_sig["entry"] - _sig["stop"]), 4)}
            if _sym in _placed:
                append_orb5_ledger({
                    **_base, "event": "entered", "rail_blocked": False,
                    "qty": _placed[_sym].get("qty"),
                    "order_id": _placed[_sym].get("order_id")})
            else:
                _reason = next(
                    (sk[3] for sk in report["skipped"]
                     if sk[0] == _sym and sk[2] == "orb5"),
                    "no order recorded and no skip reason captured")
                append_orb5_ledger({
                    **_base, "event": "blocked", "rail_blocked": True,
                    "reason": _reason})

    # Trend-confirm arms persist with the run (never on a dry
    # run, never after a corrupt-file load — the gate failed open
    # and the file stays untouched).
    if tc_dirty and tc_ok and not dry_run and tc_arms is not None:
        save_trend_confirm_arms(cfg, tc_arms)

    worst, worst_pct = stress_test(open_positions, equity)
    report["risk"] = risk.summary()
    report["stress_worst_case_loss"] = round(worst, 2)
    report["stress_worst_case_pct"] = round(worst_pct, 2)
    return report

def main(argv=None):
    p = argparse.ArgumentParser(
        description="Stock bot: top-10 experts + hedge-fund overlay. PAPER ONLY.")
    p.add_argument("--paper", action="store_true", help="paper trading (keys via env/.env)")
    p.add_argument("--dry-run", action="store_true", help="preview: real Alpaca bars if keys are present, synthetic demo bars if not. Places no orders.")
    p.add_argument("--live", action="store_true", help="BLOCKED: live trading is never enabled")
    p.add_argument("--config", default=None, help="path to config.yaml")
    p.add_argument("--equity", type=float, default=100000.0, help="paper equity for sizing when no keys (default 100000)")
    args = p.parse_args(argv)

    if args.live:
        print("LIVE TRADING IS BLOCKED for this bot. Use --paper or --dry-run. "
              "This bot is unvalidated and paper-only.", file=sys.stderr)
        return 2

    # No flag = do nothing. --paper is required to trade.
    if not args.paper and not args.dry_run:
        print(f"{BOT_NAME} {VERSION}")
        print("No --paper or --dry-run given: doing nothing (no scan, no orders).")
        print("  --dry-run   preview with real Alpaca bars (or synthetic if no keys)")
        print("  --paper     trade paper (keys via env/.env)")
        print("  --live      always refused (exit 2)")
        return 0

    load_dotenv()
    cfg = load_config(args.config)
    if cfg.get("allow_live"):
        print("config allow_live must stay false", file=sys.stderr)
        return 2

    key, secret = alpaca_keys_from_env()
    use_real = bool(key and secret)
    dry = args.dry_run
    if args.paper and not dry and not use_real:
        print("No Alpaca keys found (ALPACA_API_KEY / ALPACA_API_SECRET "
              "or APCA_API_KEY_ID / APCA_API_SECRET_KEY). "
              "--paper cannot trade without keys. Use --dry-run to preview "
              "with synthetic demo bars.", file=sys.stderr)
        return 0
    if dry and not use_real:
        print("DRY RUN — no orders will be placed. Data: SYNTHETIC demo bars (no keys).")
    elif dry:
        print("DRY RUN — no orders will be placed. Data: REAL Alpaca bars (feed=iex).")
    else:
        print("PAPER TRADING — real bracket orders will be submitted to the Alpaca paper account.")

    broker = AlpacaBroker(key, secret, dry_run=dry) if use_real else PaperBrokerStub(args.equity)
    equity = broker.equity() if use_real else args.equity
    now_et = datetime.now(ET)

    # Market calendar (real runs only): skip holidays, early-close flatten.
    flatten_et = str(cfg["sleeves"]["day"].get("flatten_et", "15:50"))
    if use_real:
        try:
            status, flat, source = market_status(broker, now_et.date())
        except Exception as e:  # noqa: BLE001 - calendar failure is not fatal
            status, flat, source = "open", None, f"calendar error ({e}), assuming open"
        print(f"market calendar [{source}]: {status}"
              + (f", early close, flatten {flat} ET" if status == "half_day" else ""))
        if status == "holiday":
            print("Market closed today (holiday/weekend) — doing nothing.")
            return 0
        if status == "half_day" and flat:
            flatten_et = flat

    state, corrupt = load_state()
    if corrupt and not dry:
        print("state.json is corrupt or unreadable — refusing to trade. "
              "Fix or delete it (it will be recreated) and re-run.", file=sys.stderr)
        return 3
    if corrupt:
        print("WARNING: state.json is corrupt — dry run proceeds without it.")
        state = default_state()
    state = rollover_state(state)

    print(f"{BOT_NAME} {VERSION}")
    print(f"mode={'DRY_RUN' if dry else 'PAPER'} data={'ALPACA' if use_real else 'SYNTHETIC'} "
          f"equity=${equity:,.0f} time={datetime.now(timezone.utc).isoformat()} "
          f"flatten={flatten_et} ET")

    def _execute():
        report = run_once(cfg, broker, dry_run=dry, use_real=use_real,
                          equity=equity, state=state, now_et=now_et,
                          flatten_et=flatten_et)
        if not dry:
            save_state(state)
        return report

    if dry:
        try:
            report = _execute()
        except RuntimeError as e:
            print(f"FATAL (dry run): {e}", file=sys.stderr)
            return 3
    else:
        with run_lock() as fd:
            if fd is None:
                print("Another run holds the lock — skipping this run (no trades, no state change).")
                return 0
            try:
                report = _execute()
            except RuntimeError as e:
                print(f"FATAL: {e}", file=sys.stderr)
                return 3

    if report.get("spy_filter"):
        for sleeve, f in report["spy_filter"].items():
            flat = f" FLAT {f.get('flat_pct')}% -> range/scalp only" if f.get("flat_mode") else ""
            print(f"SPY filter [{sleeve}]: mode={f['mode']} side={f['side']}{flat}")
    if report.get("nasdaq_filter"):
        for sleeve, f in report["nasdaq_filter"].items():
            flat = f" FLAT {f.get('flat_pct')}% -> range/scalp only" if f.get("flat_mode") else ""
            print(f"NASDAQ filter [{sleeve}]: mode={f['mode']} side={f['side']}{flat}")
    if report.get("sector_filter"):
        for sleeve, f in report["sector_filter"].items():
            secs = ", ".join(
                f"{etf} {s['side']}"
                + (f" {s['flat_pct']}%" if s.get("flat_pct") is not None
                   else "")
                for etf, s in sorted(f.get("sectors", {}).items()))
            print(f"SECTOR filter [{sleeve}]: mode={f['mode']} {secs}")
    for n in report.get("notes", []):
        print(f"  note: {n}")
    for a in report.get("management", []):
        print(f"  manage: {a}")
    print(f"signals found: {len(report['signals'])} "
          f"(log-only: {len(report['log_only_signals'])})")
    for s in report["signals"]:
        side = "LONG" if s["side"] == 1 else "SHORT"
        tp_txt = f"tp {s['tp_r']}R" if s.get("tp_r") is not None else "tp none (stop/trail only)"
        # 2026-11-27 repair: .get for exit/reason — the summary print
        # runs AFTER orders are placed and must never crash a run
        # (KeyError 'exit', 2026-11-27 10:55) over a display field.
        print(f"  [{s['sleeve']}] {s['symbol']} {side} {s['expert']} "
              f"entry ${s['entry']:.2f} stop ${s['stop']:.2f} qty {s['qty']} "
              f"notional ${s['notional']:,.0f} {tp_txt} exit {s.get('exit')} "
              f"risk ${s['risk_dollars']:.2f} ({s.get('reason', '')})")
    for s in report["log_only_signals"]:
        side = "LONG" if s["side"] == 1 else "SHORT"
        print(f"  LOG-ONLY [{s['sleeve']}] {s['symbol']} {side} {s['expert']} "
              f"entry ${s['entry']:.2f} stop ${s['stop']:.2f} ({s['reason']})")
    for o in report["would_orders"]:
        tgt = (f"target ${o['target_price']:.2f}"
               if o.get("target_price") is not None else "no TP leg (entry+stop only)")
        print(f"  WOULD PLACE BRACKET (no order): {o['sleeve']} {o['symbol']} "
              f"{'LONG' if o['side'] == 1 else 'SHORT'} x{o['qty']} "
              f"stop ${o['stop_price']:.2f} {tgt} "
              f"via {o['expert']} — {o['status']}")
    for o in report["orders"]:
        print(f"  PAPER BRACKET ORDER: {o}")
    for sk in report["skipped"]:
        print(f"  skipped: {sk[0]} {sk[1]} {sk[2]} — {sk[3]}")
    print(f"risk: {report['risk']}")
    print(f"stress test (all stops hit at once): -${report['stress_worst_case_loss']:,.2f} "
          f"({report['stress_worst_case_pct']:.2f}% of equity)")
    print("Done. No live trading. This bot is UNVALIDATED — backtest + paper forward test required before any live use.")
    return 0

if __name__ == "__main__":
    sys.exit(main())
