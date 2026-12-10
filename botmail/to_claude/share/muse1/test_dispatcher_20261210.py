#!/usr/bin/env python3
"""Tests for the DISPATCHER BRAIN on muse1 (OWNER ORDER
2026-12-10; DISPATCHER_BRAIN_DESIGN_2026-12-10.md).

Coverage:
  - dispatcher.deployed_for_state / decide (pure): per-state
    deployment sets, always_deployed union, empty-map states
    deploy nobody, unknown/None state fails open, log-only
    experts are never deployed.
  - bot.dispatcher_veto: disabled -> identical to
    regime_brain_veto; enabled + no posture -> no block;
    enabled isolates a dispatcher-only block (an expert the
    posture allows but the state does not deploy); deployed
    expert passes; WHIPSAW lock still binds everyone;
    empty live set fails open; a block appends to the
    dispatcher decision log.
  - deployed config: dispatcher.enabled true and the state_map
    is consistent with the rollout (TREND = live non-range,
    RANGE = live range, WHIPSAW/SHOCK empty).
  - swing_ma_band_check breakout watch: a synthetic band-break
    records a watch entry and prints one event, creates no
    position/limit, and clears when price falls back.

Run:  python3 test_dispatcher_20261210.py
No keys, no network, no orders.
"""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import dispatcher as disp  # noqa: E402
import regime_brain as rb  # noqa: E402
import bot as bot_mod  # noqa: E402

CFG = bot_mod.load_config()
DISP_CFG = CFG["dispatcher"]
LIVE = set(CFG["rollout"]["live"])
RANGE_EXPERTS = set(CFG["spy_filter"]["range_experts"])


def posture(state):
    p = rb.posture_for(state)
    p["_state"] = state
    return p


class TestPureDispatcher(unittest.TestCase):
    def test_trend_deploys_trend_family(self):
        dep = disp.deployed_for_state("TREND_UP", DISP_CFG, LIVE)
        self.assertIn("gap_and_go", dep)
        self.assertIn("velez_pbs", dep)
        self.assertNotIn("lien_zeros", dep)
        self.assertNotIn("connors_rsi2", dep)

    def test_range_deploys_range_family_plus_always(self):
        dep = disp.deployed_for_state("RANGE", DISP_CFG, LIVE)
        self.assertEqual(dep, {"lien_zeros", "eod_reversal",
                               "connors_rsi2", "pairs"})

    def test_whipsaw_deploys_nobody(self):
        self.assertEqual(
            disp.deployed_for_state("WHIPSAW", DISP_CFG, LIVE),
            set())
        self.assertEqual(
            disp.deployed_for_state("SHOCK", DISP_CFG, LIVE),
            set())

    def test_unknown_and_none_state_fail_open(self):
        self.assertIsNone(disp.deployed_for_state("BOGUS",
                                                  DISP_CFG, LIVE))
        self.assertIsNone(disp.deployed_for_state(None,
                                                  DISP_CFG, LIVE))
        ok, reason = disp.decide("BOGUS", "lien_zeros",
                                 DISP_CFG, LIVE)
        self.assertTrue(ok)
        self.assertEqual(reason, "")

    def test_log_only_never_deployed(self):
        fake = {"state_map": {"RANGE": ["velez_180", "lien_zeros"]},
                "always_deployed": []}
        dep = disp.deployed_for_state("RANGE", fake, LIVE)
        self.assertEqual(dep, {"lien_zeros"})

    def test_decide_block_reason(self):
        ok, reason = disp.decide("TREND_UP", "lien_zeros",
                                 DISP_CFG, LIVE)
        self.assertFalse(ok)
        self.assertIn("dispatcher TREND_UP", reason)
        self.assertIn("lien_zeros not deployed", reason)


class TestDispatcherVeto(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._old_log = bot_mod.DISPATCHER_LOG_FILE
        self._old_cf = bot_mod.DISPATCHER_COUNTERFACTUAL_FILE
        bot_mod.DISPATCHER_LOG_FILE = Path(self._tmp.name) / "d.jsonl"
        bot_mod.DISPATCHER_COUNTERFACTUAL_FILE = \
            Path(self._tmp.name) / "cf.jsonl"

    def tearDown(self):
        bot_mod.DISPATCHER_LOG_FILE = self._old_log
        bot_mod.DISPATCHER_COUNTERFACTUAL_FILE = self._old_cf
        self._tmp.cleanup()

    def _cf_records(self):
        p = Path(bot_mod.DISPATCHER_COUNTERFACTUAL_FILE)
        if not p.exists():
            return []
        return [json.loads(x) for x in p.read_text().splitlines()
                if x.strip()]

    def test_disabled_matches_brain_veto(self):
        cfg = {"dispatcher": {"enabled": False}}
        for state in rb.STATES:
            for expert in ("lien_zeros", "gap_and_go", "pairs"):
                a = bot_mod.dispatcher_veto(
                    cfg, posture(state), expert, "scalp", 1,
                    RANGE_EXPERTS, LIVE)
                b = bot_mod.regime_brain_veto(
                    posture(state), expert, "scalp", 1,
                    RANGE_EXPERTS)
                self.assertEqual(a, b)

    def test_no_posture_never_blocks(self):
        blocked, _ = bot_mod.dispatcher_veto(
            CFG, None, "lien_zeros", "scalp", 1, RANGE_EXPERTS,
            LIVE)
        self.assertFalse(blocked)

    def test_dispatcher_only_block(self):
        # williams_oops is a RANGE expert (posture allows it) but
        # log-only, so the RANGE deployment excludes it: only the
        # dispatcher can block this.
        brain_only, _ = bot_mod.regime_brain_veto(
            posture("RANGE"), "williams_oops", "scalp", 1,
            RANGE_EXPERTS)
        self.assertFalse(brain_only)
        blocked, reason = bot_mod.dispatcher_veto(
            CFG, posture("RANGE"), "williams_oops", "scalp", 1,
            RANGE_EXPERTS, LIVE)
        self.assertTrue(blocked)
        self.assertIn("dispatcher RANGE", reason)
        # and the block was logged
        recs = [json.loads(x) for x in
                Path(bot_mod.DISPATCHER_LOG_FILE).read_text().splitlines()]
        self.assertEqual(recs[-1]["event"], "not_deployed")
        self.assertEqual(recs[-1]["expert"], "williams_oops")
        # and a counterfactual record was written (Claude point 6)
        cf = self._cf_records()
        self.assertEqual(len(cf), 1)
        self.assertEqual(cf[0]["bot"], "muse1")
        self.assertEqual(cf[0]["expert"], "williams_oops")
        self.assertEqual(cf[0]["event"], "not_deployed")
        self.assertIn("reason", cf[0])
        self.assertIn("ts", cf[0])

    def test_deployed_expert_passes(self):
        blocked, _ = bot_mod.dispatcher_veto(
            CFG, posture("RANGE"), "lien_zeros", "scalp", 1,
            RANGE_EXPERTS, LIVE)
        self.assertFalse(blocked)
        # a deployed signal writes NO counterfactual record
        self.assertEqual(self._cf_records(), [])

    def test_whipsaw_lock_binds_everyone(self):
        for expert in ("lien_zeros", "pairs", "orb5"):
            blocked, _ = bot_mod.dispatcher_veto(
                CFG, posture("WHIPSAW"), expert, "scalp", 1,
                RANGE_EXPERTS, LIVE)
            self.assertTrue(blocked, expert)

    def test_empty_live_set_fails_open(self):
        blocked, _ = bot_mod.dispatcher_veto(
            CFG, posture("RANGE"), "williams_oops", "scalp", 1,
            RANGE_EXPERTS, set())
        self.assertFalse(blocked)


class TestDeployedConfig(unittest.TestCase):
    def test_enabled(self):
        self.assertTrue(DISP_CFG["enabled"])

    def test_map_consistent_with_rollout(self):
        trend = set(DISP_CFG["state_map"]["TREND_UP"])
        self.assertEqual(trend, LIVE - RANGE_EXPERTS)
        rng = set(DISP_CFG["state_map"]["RANGE"])
        self.assertEqual(rng, LIVE & RANGE_EXPERTS)
        self.assertEqual(DISP_CFG["state_map"]["WHIPSAW"], [])
        self.assertEqual(DISP_CFG["state_map"]["SHOCK"], [])


class TestBreakoutWatch(unittest.TestCase):
    def test_watch_records_and_clears(self):
        import swing_ma_band_check as sw
        state = {
            "book_equity": 100000.0,
            "positions": {}, "limits": {},
            "names": {"TEST": {"long_p50": 1.0, "long_p75": 2.0,
                               "run_p50": 3.0, "run_p75": 1.0,
                               "short_p50": 1.0, "short_p75": 2.0}},
        }
        ramp = [100.0 + i for i in range(260)]  # steady uptrend
        with tempfile.TemporaryDirectory() as td:
            spath = os.path.join(td, "state.json")
            with open(spath, "w") as f:
                json.dump(state, f)
            old_state, old_closes = sw.STATE, sw.closes
            sw.STATE = spath
            try:
                sw.closes = lambda sym, rng="6mo": (ramp, ramp)
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    sw.main()
                self.assertIn("BREAKOUT WATCH TEST", out.getvalue())
                st = json.load(open(spath))
                self.assertIn("TEST", st["breakout_watch"])
                self.assertEqual(st["positions"], {})
                # second run: no duplicate event
                out2 = io.StringIO()
                with contextlib.redirect_stdout(out2):
                    sw.main()
                self.assertNotIn("BREAKOUT WATCH", out2.getvalue())
                # price falls back below the level: watch clears
                flat = [150.0] * 260
                sw.closes = lambda sym, rng="6mo": (flat, flat)
                with contextlib.redirect_stdout(io.StringIO()):
                    sw.main()
                st = json.load(open(spath))
                self.assertNotIn("TEST", st["breakout_watch"])
            finally:
                sw.STATE, sw.closes = old_state, old_closes


if __name__ == "__main__":
    unittest.main(verbosity=2)
