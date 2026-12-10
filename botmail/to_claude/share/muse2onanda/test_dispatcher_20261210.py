"""Dispatcher brain tests for muse2onanda (OWNER ORDER 2026-12-10;
DISPATCHER_BRAIN_DESIGN_2026-12-10.md).

Coverage:
  - dispatcher.classify_pair_regime (pure): RANGE / TREND_UP /
    TREND_DOWN / WHIPSAW (disagreement + dead ATR) / UNKNOWN
    (short frame, NaN), and the forming-bar rule (last row
    ignored when marked forming).
  - dispatcher.deployed: fades only in RANGE + UNKNOWN fail-open.
  - dispatcher.judge_break: confirmed grind vs spike vs small
    break vs untouched.
  - bot._scan_for_entries: with virtual stops ON a Lien order
    sends the 90-pip catastrophe distance to the broker while
    the DB row records the 30-pip virtual stop; with them OFF
    the broker distance is 30 pips (pre-2026-12-10 behavior).
  - bot._handle_virtual_stop_touch: confirmed break closes the
    fade (exit_reason virtual_stop_break) and opens a 'flip'
    trade in the break direction; a spike holds the fade.
  - deployed config flags on.
"""
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pandas as pd

import bot as bot_mod
import dispatcher as disp
import state as state_mod
import strategy

HERE = os.path.dirname(os.path.abspath(__file__))
CFG_PATH = os.path.join(HERE, "config.yaml")


def _frame(adx=10.0, atr=0.0020, atr_med=0.0020, close=1.1000,
           sma100=1.1000, slope=0.0, n=200):
    mean20 = np.linspace(1.1000 - slope, 1.1000, n)
    return pd.DataFrame({
        "open": close, "high": close, "low": close, "close": close,
        "mean20": mean20, "sma100": sma100,
        "atr14": atr, "atr_med50": atr_med, "adx14": adx})


class TestClassify(unittest.TestCase):
    def test_range(self):
        self.assertEqual(disp.classify_pair_regime(_frame(adx=10)),
                         disp.RANGE)

    def test_trend_up(self):
        f = _frame(adx=40, close=1.1200, sma100=1.1000, slope=0.01)
        self.assertEqual(disp.classify_pair_regime(f), disp.TREND_UP)

    def test_trend_down(self):
        f = _frame(adx=40, close=1.0800, sma100=1.1000, slope=-0.01)
        # mean20 must fall: linspace from 1.09 to 1.08 via slope<0
        f["mean20"] = np.linspace(1.0900, 1.0800, len(f))
        self.assertEqual(disp.classify_pair_regime(f),
                         disp.TREND_DOWN)

    def test_whipsaw_disagreement(self):
        f = _frame(adx=40, close=1.1200, sma100=1.1000, slope=-0.01)
        f["mean20"] = np.linspace(1.1300, 1.1200, len(f))
        self.assertEqual(disp.classify_pair_regime(f), disp.WHIPSAW)

    def test_whipsaw_dead_atr(self):
        f = _frame(adx=10, atr=0.0005, atr_med=0.0020)
        self.assertEqual(disp.classify_pair_regime(f), disp.WHIPSAW)

    def test_unknown_short_and_nan(self):
        self.assertEqual(disp.classify_pair_regime(_frame(n=50)),
                         disp.UNKNOWN)
        f = _frame()
        f.loc[f.index[-1], "adx14"] = np.nan
        self.assertEqual(disp.classify_pair_regime(f), disp.UNKNOWN)

    def test_forming_bar_ignored(self):
        f = _frame(adx=10)
        f.loc[f.index[-1], "adx14"] = 60.0  # wild forming bar
        f.loc[f.index[-1], "close"] = 1.5000
        f.attrs["last_bar_forming"] = True
        self.assertEqual(disp.classify_pair_regime(f), disp.RANGE)
        f.attrs["last_bar_forming"] = False
        self.assertNotEqual(disp.classify_pair_regime(f), disp.RANGE)


class TestDeployedAndJudge(unittest.TestCase):
    def test_deployed_mapping(self):
        self.assertTrue(disp.deployed(disp.RANGE, "lien"))
        self.assertTrue(disp.deployed(disp.UNKNOWN, "lien"))
        for r in (disp.TREND_UP, disp.TREND_DOWN, disp.WHIPSAW):
            self.assertFalse(disp.deployed(r, "lien"))

    def test_judge_confirmed_grind(self):
        v = disp.judge_break("short", 1.1040, 1.1030, 1.1035, 5.0,
                             0.0001)
        self.assertTrue(v["touched"])
        self.assertTrue(v["confirmed"])

    def test_judge_spike(self):
        v = disp.judge_break("short", 1.1040, 1.1030, 1.1020, 5.0,
                             0.0001)
        self.assertTrue(v["touched"])
        self.assertFalse(v["confirmed"])

    def test_judge_small_break(self):
        v = disp.judge_break("short", 1.1033, 1.1030, 1.1035, 5.0,
                             0.0001)
        self.assertTrue(v["touched"])
        self.assertFalse(v["confirmed"])

    def test_judge_untouched(self):
        v = disp.judge_break("long", 1.0980, 1.0970, 1.0990, 5.0,
                             0.0001)
        self.assertFalse(v["touched"])
        self.assertFalse(v["confirmed"])


def _flat_candles(price=1.1000, n=200):
    times = pd.date_range("2026-11-01", periods=n, freq="4h",
                          tz="UTC")
    return [{"time": t.isoformat(), "open": price,
             "high": price + 0.0001, "low": price - 0.0001,
             "close": price, "volume": 100} for t in times]


class _OrderClient:
    def __init__(self):
        self.orders = []

    def candles(self, instrument, granularity=None, count=None,
                include_incomplete=False):
        return _flat_candles()

    def open_positions(self):
        return []

    def pip_value_per_unit(self, instrument, price=None):
        return (1.0, {"pip_location": -4})

    def market_order(self, instrument, units, **kwargs):
        self.orders.append({"instrument": instrument,
                            "units": units, **kwargs})
        return {"orderFillTransaction": {
            "price": "1.1000", "tradeOpened": {"tradeID": "7"}}}


class _RecState:
    def __init__(self):
        self.opened = []

    def get_setting(self, key, default=None):
        return default

    def get_day_state(self, nav):
        return {"trades_today": 0, "day_pnl": 0.0,
                "day_start_nav": nav, "consec_losses": 0}

    def get_week_start_nav(self, nav):
        return nav

    def get_open_trades(self):
        return []

    def get_open_trade(self, instrument):
        return None

    def open_trade(self, *args, **kwargs):
        self.opened.append((args, kwargs))
        return 1

    def increment_trades_today(self):
        pass


def _fake_lien_analyse(inst):
    def fake(df, symbol="", pip=0.0001, **kw):
        if symbol == "AUD/USD":
            return SimpleNamespace(
                side="long", entry=1.1000, stop=1.0970,
                target=1.1060, target_r=2.0, reasons=["fake"],
                blocked_by=None)
        return SimpleNamespace(side="none", reasons=[],
                               blocked_by=None)
    return fake


class TestVirtualStopDistances(unittest.TestCase):
    def _run_scan(self, cfg):
        client = _OrderClient()
        st = _RecState()
        prices = {inst: {"mid": 1.1000, "spread_pips": 0.5}
                  for inst in cfg["pairs"]}
        prices["USD/JPY"] = {"mid": 150.0, "spread_pips": 0.5}
        with patch.object(strategy, "lien_analyse",
                          _fake_lien_analyse(None)):
            bot_mod._scan_for_entries(
                client, st, cfg, prices, 50000.0, False,
                broker_instruments=set(), decisions=None)
        return client, st

    def test_virtual_on_catastrophe_to_broker_virtual_in_db(self):
        cfg = bot_mod.load_config(CFG_PATH)
        cfg["dispatcher"]["enabled"] = False  # isolate distances
        client, st = self._run_scan(cfg)
        aud = [o for o in client.orders
               if o["instrument"] == "AUD/USD"]
        self.assertEqual(len(aud), 1)
        self.assertAlmostEqual(aud[0]["stop_loss_distance"], 0.0090)
        self.assertAlmostEqual(aud[0]["take_profit_distance"],
                               0.0060)
        args, _ = st.opened[0]
        self.assertAlmostEqual(args[4], 1.0970)  # DB stop = virtual

    def test_virtual_off_matches_legacy(self):
        cfg = bot_mod.load_config(CFG_PATH)
        cfg["dispatcher"]["enabled"] = False
        cfg["virtual_stops"]["enabled"] = False
        client, st = self._run_scan(cfg)
        aud = [o for o in client.orders
               if o["instrument"] == "AUD/USD"]
        self.assertAlmostEqual(aud[0]["stop_loss_distance"], 0.0030)


class TestSizingOffCatastropheStop(unittest.TestCase):
    """Claude review point 2 (owner-approved 2026-12-10): with
    virtual stops ON, the sizer is handed the 90-pip catastrophe
    stop, so units are ~1/3 of the 30-pip sizing; OFF, legacy."""

    def _run_scan(self, cfg, sizer=None):
        client = _OrderClient()
        st = _RecState()
        prices = {inst: {"mid": 1.1000, "spread_pips": 0.5}
                  for inst in cfg["pairs"]}
        prices["USD/JPY"] = {"mid": 150.0, "spread_pips": 0.5}
        patches = [patch.object(strategy, "lien_analyse",
                                _fake_lien_analyse(None))]
        if sizer is not None:
            patches.append(patch.object(bot_mod, "position_size",
                                        sizer))
        for p in patches:
            p.start()
        try:
            bot_mod._scan_for_entries(
                client, st, cfg, prices, 50000.0, False,
                broker_instruments=set(), decisions=None)
        finally:
            for p in patches:
                p.stop()
        return client, st

    def test_sizer_gets_catastrophe_stop_when_virtual_on(self):
        seen = []

        def rec(nav, entry, stop, risk_pct, pvu, **kw):
            seen.append((entry, stop))
            return 1000

        cfg = bot_mod.load_config(CFG_PATH)
        cfg["dispatcher"]["enabled"] = False  # isolate sizing
        self._run_scan(cfg, sizer=rec)
        self.assertEqual(len(seen), 1)
        entry, stop = seen[0]
        self.assertAlmostEqual(entry - stop, 0.0090)  # 90 pips

    def test_sizer_gets_virtual_stop_when_virtual_off(self):
        seen = []

        def rec(nav, entry, stop, risk_pct, pvu, **kw):
            seen.append((entry, stop))
            return 1000

        cfg = bot_mod.load_config(CFG_PATH)
        cfg["dispatcher"]["enabled"] = False
        cfg["virtual_stops"]["enabled"] = False
        self._run_scan(cfg, sizer=rec)
        self.assertEqual(len(seen), 1)
        entry, stop = seen[0]
        self.assertAlmostEqual(entry - stop, 0.0030)  # 30 pips

    def test_catastrophe_units_are_one_third(self):
        from risk import position_size as ps
        # notional cap disabled (None) to isolate the R math
        s30 = ps(50000.0, 1.1000, 1.0970, 0.005, 1.0)
        s90 = ps(50000.0, 1.1000, 1.0910, 0.005, 1.0)
        self.assertGreater(s30, 0)
        self.assertGreater(s90, 0)
        self.assertLessEqual(abs(s30 - 3 * s90), 3)  # flooring

    def test_scan_units_shrink_when_virtual_on(self):
        cfg = bot_mod.load_config(CFG_PATH)
        cfg["dispatcher"]["enabled"] = False
        client_on, _ = self._run_scan(cfg)
        cfg2 = bot_mod.load_config(CFG_PATH)
        cfg2["dispatcher"]["enabled"] = False
        cfg2["virtual_stops"]["enabled"] = False
        client_off, _ = self._run_scan(cfg2)
        u_on = [o for o in client_on.orders
                if o["instrument"] == "AUD/USD"][0]["units"]
        u_off = [o for o in client_off.orders
                 if o["instrument"] == "AUD/USD"][0]["units"]
        self.assertLess(u_on, u_off)


class _GateDecisions:
    def __init__(self):
        self.records = []

    def record(self, *a, **k):
        self.records.append((a, k))


class TestCounterfactualLog(unittest.TestCase):
    """Claude review point 6 (owner-approved 2026-12-10): a
    non-deployed gate result writes a counterfactual record; a
    deployed one does not."""

    def _gate(self, frame):
        cfg = bot_mod.load_config(CFG_PATH)
        tmp = tempfile.mkdtemp()
        log_path = os.path.join(tmp, "dispatcher_decisions.jsonl")
        ok = bot_mod._dispatcher_gate(
            cfg, frame, "EUR/USD", "lien", False,
            _GateDecisions(), False, 0.5, 1.0, log_path)
        cf_path = os.path.join(tmp, "dispatcher_counterfactual.jsonl")
        cf = []
        if os.path.exists(cf_path):
            import json as _json
            cf = [_json.loads(x) for x in open(cf_path)
                  if x.strip()]
        return ok, cf

    def test_not_deployed_writes_counterfactual(self):
        f = _frame(adx=40, close=1.1200, sma100=1.1000, slope=0.01)
        ok, cf = self._gate(f)  # TREND_UP -> fade not deployed
        self.assertFalse(ok)
        self.assertEqual(len(cf), 1)
        self.assertEqual(cf[0]["bot"], "muse2onanda")
        self.assertEqual(cf[0]["pair"], "EUR/USD")
        self.assertEqual(cf[0]["expert"], "lien")
        self.assertEqual(cf[0]["event"], "not_deployed")
        self.assertIn("reason", cf[0])
        self.assertIn("ts", cf[0])

    def test_deployed_writes_no_counterfactual(self):
        ok, cf = self._gate(_frame(adx=10))  # RANGE -> deployed
        self.assertTrue(ok)
        self.assertEqual(cf, [])


class _FlipClient:
    def __init__(self, last_closed):
        self.last_closed = last_closed
        self.orders = []
        self.closed = []

    def candles(self, instrument, granularity=None, count=None,
                include_incomplete=False):
        bars = _flat_candles(1.1000, 12)
        bars[-2]["close"] = self.last_closed
        bars[-1]["close"] = self.last_closed
        return bars

    def close_trade(self, trade_id, units=None):
        self.closed.append(trade_id)
        return {}

    def prices(self, instruments):
        return {i: {"mid": 1.1040, "spread_pips": 0.5}
                for i in instruments}

    def pip_value_per_unit(self, instrument, price=None):
        return (1.0, {"pip_location": -4})

    def market_order(self, instrument, units, **kwargs):
        self.orders.append({"instrument": instrument,
                            "units": units, **kwargs})
        return {"orderFillTransaction": {
            "price": "1.1040", "tradeOpened": {"tradeID": "88"}}}


class _Decisions:
    def record(self, *a, **k):
        pass


class TestFlipFlow(unittest.TestCase):
    def _setup(self, last_closed):
        cfg = bot_mod.load_config(CFG_PATH)
        tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        tmp.close()
        st = state_mod.State(tmp.name)
        st.open_trade("EUR/USD", "short", 10000, 1.1000, 1.1030,
                      1.0940, 2.0, 0.005, broker_trade_id="55",
                      strategy="lien")
        trade = dict(st.get_open_trades()[0])
        client = _FlipClient(last_closed)
        prices = {"EUR/USD": {"mid": 1.1040, "spread_pips": 0.5},
                  "USD/JPY": {"mid": 150.0, "spread_pips": 0.5}}
        log = os.path.join(tempfile.mkdtemp(), "disp.jsonl")
        bot_mod._handle_virtual_stop_touch(
            client, st, cfg, trade, 1.1040, 50000.0, prices, False,
            _Decisions(), log)
        rows = [dict(r) for r in
                st.conn.execute("SELECT * FROM trades ORDER BY id")]
        st.close()
        os.unlink(tmp.name)
        return rows, client

    def test_confirmed_break_flips(self):
        rows, client = self._setup(last_closed=1.1035)
        self.assertEqual(rows[0]["status"], "closed")
        self.assertEqual(rows[0]["exit_reason"],
                         "virtual_stop_break")
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1]["strategy"], "flip")
        self.assertEqual(rows[1]["side"], "long")
        self.assertEqual(len(client.orders), 1)
        self.assertAlmostEqual(
            client.orders[0]["stop_loss_distance"], 0.0030)

    def test_spike_holds_fade(self):
        rows, client = self._setup(last_closed=1.1020)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "open")
        self.assertEqual(client.orders, [])
        self.assertEqual(client.closed, [])


class TestConfig(unittest.TestCase):
    def test_flags_on(self):
        cfg = bot_mod.load_config(CFG_PATH)
        self.assertTrue(cfg["dispatcher"]["enabled"])
        self.assertTrue(cfg["virtual_stops"]["enabled"])
        self.assertTrue(cfg["flip"]["enabled"])
        self.assertEqual(cfg["virtual_stops"]["catastrophe_pips"],
                         90.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
