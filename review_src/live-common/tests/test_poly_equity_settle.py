"""Offline tests for the 2026-12-01 Poly LIVE equity + settle-row fix. No network, no SDK, no keys.
Run: /opt/polymarket-paper/live/venv/bin/python -m unittest /opt/live-common/tests/test_poly_equity_settle.py -v"""
import json, os, shutil, sys, tempfile, unittest
from unittest import mock

sys.path.insert(0, os.environ.get("LIVE_COMMON_DIR", "/opt/live-common"))
PLIVE = os.environ.get("PM_LIVE_DIR", "/opt/polymarket-paper/live"); sys.path.insert(0, PLIVE)
import livecore as LC
import pm_us_live as PU
import pm_live_order as PLO


def amt(v): return None if v is None else {"value": f"{v:.4f}", "currency": "USD"}


def res(slug, net, cost, realized_after, side, fees=None, base=None, ts="2026-12-01T05:37:12Z"):
    b = {"netPositionDecimal": f"{net:.4f}", "cost": amt(cost), "realized": amt(0.0), "fees": amt(fees), "baseCost": amt(base)}
    a = {"netPositionDecimal": "0.0000", "cost": amt(0.0), "realized": amt(realized_after)}
    return {"marketSlug": slug, "beforePosition": b, "afterPosition": a, "updateTime": ts,
            "side": {"long": "POSITION_RESOLUTION_SIDE_LONG", "short": "POSITION_RESOLUTION_SIDE_SHORT"}.get(side, side)}


def order(oid, slug, side, filled, est_cost, status="open", lane="nba_prop_live"):
    return {"ev": "order", "order_id": oid, "market": slug, "side": side, "filled": filled, "est_cost": est_cost,
            "status": status, "lane": lane, "venue": "poly"}


class FakeClient:
    def __init__(self, bal, positions, acts=None, pages=None):
        me = self; self.calls = []
        class A:
            def balances(_s): me.calls.append("balances"); return {"balances": [bal]}
        class P:
            def positions(_s, q=None): me.calls.append("positions"); return {"positions": positions, "eof": True}
            def activities(_s, q=None):
                me.calls.append(("activities", dict(q or {})))
                if pages is not None:
                    i = int((q or {}).get("cursor") or 0); pg = pages[i]
                    return {"activities": pg, "nextCursor": str(i + 1) if i + 1 < len(pages) else None, "eof": i + 1 >= len(pages)}
                return {"activities": acts or [], "eof": True}
        self.account, self.portfolio = A(), P()


def wrap(prs): return [{"type": "ACTIVITY_TYPE_POSITION_RESOLUTION", "positionResolution": p} for p in prs]


class Equity(unittest.TestCase):
    def test_no_open_positions_uses_buying_power_not_current_balance(self):
        # live numbers 2026-12-01: buyingPower 143.1493, currentBalance 143.6593, nothing open
        ad = PU.PolyAdapter(FakeClient({"buyingPower": 143.1493, "currentBalance": 143.6593}, {}))
        self.assertAlmostEqual(ad.equity(), 143.1493, places=4)
        self.assertAlmostEqual(ad.equity(ad.cash()), 143.1493, places=4)

    def test_open_not_positions_collateral_not_counted(self):
        # Nov 30 9:04 PM ET shape: 12 open NOT contracts; currentBalance carries ~$1/contract collateral
        pos = {"m1": {"netPosition": "-5", "cost": {"value": "2.49"}}, "m2": {"netPosition": "-7", "cost": {"value": "2.66"}},
               "gone": {"netPosition": "0", "cost": {"value": "9.99"}}, "exp": {"netPosition": "-1", "expired": True, "cost": {"value": "1"}}}
        ad = PU.PolyAdapter(FakeClient({"buyingPower": 142.5375, "currentBalance": 154.5375}, pos))
        self.assertAlmostEqual(ad.equity(), 142.5375 + 2.49 + 2.66, places=4)   # 147.6875, not 159.6875
        self.assertAlmostEqual(ad.equity(142.5375), 147.6875, places=4)

    def test_matches_reconcile_formula(self):
        pos = {"m1": {"netPosition": "-5", "cost": {"value": "2.49"}}, "m3": {"netPosition": "4", "cost": {"value": "1.20"}}}
        ad = PU.PolyAdapter(FakeClient({"buyingPower": 100.0, "currentBalance": 105.0}, pos))
        tmp = tempfile.mkdtemp()
        try:
            with mock.patch.dict(os.environ, {"LIVE_ROOT_POLY": tmp}):
                rep = LC.reconcile("poly", ad)
            self.assertAlmostEqual(rep["equity"], round(ad.equity(), 2), places=2)
        finally:
            shutil.rmtree(tmp)

    def test_cash_fallback_when_no_buying_power(self):
        ad = PU.PolyAdapter(FakeClient({"currentBalance": 50.0}, {}))
        self.assertAlmostEqual(ad.equity(), 50.0)


class FractionalPositions(unittest.TestCase):
    # real 2026-12-01 payload shape: netPosition "0" while netPositionDecimal "-0.1500"
    POS = {"frac_short": {"netPosition": "0", "netPositionDecimal": "-0.1500", "cost": {"value": "0.0690"}},
           "frac_long": {"netPosition": "0", "netPositionDecimal": "0.0900", "cost": {"value": "0.0135"}},
           "int_only": {"netPosition": "5", "cost": {"value": "2.50"}},
           "int_neg_only": {"netPosition": "-2", "cost": {"value": "0.80"}},
           "zero": {"netPosition": "0", "netPositionDecimal": "0.0000", "cost": {"value": "0.0000"}},
           "zero_int": {"netPosition": "0", "cost": {"value": "0.0"}},
           "blank_dec": {"netPosition": "3", "netPositionDecimal": "", "cost": {"value": "1.00"}},
           "expired": {"netPosition": "0", "netPositionDecimal": "-0.3000", "expired": True, "cost": {"value": "0.1080"}}}

    def test_net_position_rule(self):
        self.assertAlmostEqual(PU.net_position(self.POS["frac_short"]), -0.15)
        self.assertEqual(PU.net_position(self.POS["int_only"]), 5.0)
        self.assertEqual(PU.net_position(self.POS["blank_dec"]), 3.0)
        self.assertEqual(PU.net_position(self.POS["zero"]), 0.0); self.assertEqual(PU.net_position({}), 0.0)

    def test_fractional_counted_integer_kept_zero_and_expired_excluded(self):
        ad = PU.PolyAdapter(FakeClient({"buyingPower": 143.1493, "currentBalance": 143.6593}, self.POS))
        pc = ad.positions_cost()
        self.assertEqual(sorted(pc), ["blank_dec", "frac_long", "frac_short", "int_neg_only", "int_only"])
        self.assertAlmostEqual(pc["frac_short"], 0.069); self.assertAlmostEqual(pc["int_neg_only"], 0.80)
        self.assertAlmostEqual(ad.equity(), 143.1493 + 0.069 + 0.0135 + 2.50 + 0.80 + 1.00, places=4)

    def test_reconcile_sees_fractional_position(self):
        ad = PU.PolyAdapter(FakeClient({"buyingPower": 143.1493}, {"frac_short": self.POS["frac_short"]}))
        tmp = tempfile.mkdtemp()
        try:
            with mock.patch.dict(os.environ, {"LIVE_ROOT_POLY": tmp}):
                rep = LC.reconcile("poly", ad)
            self.assertEqual(rep["unknown_positions"], ["frac_short"]); self.assertAlmostEqual(rep["equity"], 143.22, places=2)
        finally:
            shutil.rmtree(tmp)

    def test_settle_sync_treats_fractional_as_still_open(self):
        tmp = tempfile.mkdtemp(); os.makedirs(f"{tmp}/data")
        try:
            with mock.patch.dict(os.environ, {"LIVE_ROOT_POLY": tmp}):
                with open(f"{tmp}/data/live_ledger.jsonl", "w") as f:
                    f.write(json.dumps(order("O1", "frac_short", "short", 0.15, 0.069)) + "\n")
                c = FakeClient({"buyingPower": 1.0}, {"frac_short": self.POS["frac_short"]})
                out = PLO._settle_sync(PU.PolyAdapter(c))
            self.assertEqual(out["still_open_on_exchange"], 1); self.assertEqual(out["written"], 0)
            self.assertFalse(any(isinstance(x, tuple) for x in c.calls))   # no activities GET while it is open
        finally:
            shutil.rmtree(tmp)


class FeePnl(unittest.TestCase):
    def test_short_win_with_fee(self):
        # Derik Queen NOT 2+ STL (exchange 2026-12-01): 1.07 short, cost .1484 incl .01 fee, realized .9316
        f = PU.parse_resolution(res("q", -1.07, 0.1484, 0.9316, "short", fees=0.01, base=0.1384))
        self.assertEqual(f["our_side"], "short"); self.assertEqual(f["resolved_side"], "short")
        self.assertAlmostEqual(f["payout"], 1.07, places=4)
        self.assertAlmostEqual(f["pnl"], 1.07 - 0.1484, places=4)    # net of fee
        self.assertAlmostEqual(f["exch_fees"], 0.01); self.assertAlmostEqual(f["exch_cost"], 0.1484)

    def test_short_loss_no_fee_fields(self):
        # Alex Caruso NOT 1+ STL: 0.1 short, cost .032, resolved YES (long)
        f = PU.parse_resolution(res("c", -0.1, 0.032, -0.032, "long"))
        self.assertAlmostEqual(f["payout"], 0.0, places=4); self.assertAlmostEqual(f["pnl"], -0.032, places=4)
        self.assertEqual(f["exch_fees"], 0.0); self.assertAlmostEqual(f["exch_base_cost"], 0.032)

    def test_loss_with_fee_and_no_base_cost(self):
        # Ausar Thompson NOT 10+ PTS: 5 short, cost 2.49 incl .09 fee; realized excludes the fee
        f = PU.parse_resolution(res("t", -5, 2.49, -2.40, "long", fees=0.09))
        self.assertAlmostEqual(f["exch_base_cost"], 2.40); self.assertAlmostEqual(f["payout"], 0.0, places=4)
        self.assertAlmostEqual(f["pnl"], -2.49, places=4)

    def test_long_win(self):
        f = PU.parse_resolution(res("l", 4, 1.31, 2.75, "long", fees=0.06, base=1.25))
        self.assertEqual(f["our_side"], "long"); self.assertAlmostEqual(f["payout"], 4.0); self.assertAlmostEqual(f["pnl"], 2.69)


class Settle(unittest.TestCase):
    def setUp(self):
        self.rows = [order("O1", "q", "short", 1.07, 0.1584), order("O2", "c", "short", 0.1, 0.0332),
                     order("O3", "x", "short", 0, 0, status="unfilled"), {"ev": "cancel_all", "why": "t"}]
        self.res = [res("q", -1.07, 0.1484, 0.9316, "short", fees=0.01, base=0.1384), res("c", -0.1, 0.032, -0.032, "long")]

    def test_rows_and_refs(self):
        new, sk = PU.build_settle_rows(self.rows, self.res)
        self.assertEqual(sk, []); self.assertEqual([r["market_slug"] for r in new], ["c", "q"])
        q = [r for r in new if r["market_slug"] == "q"][0]
        self.assertEqual(q["ev"], "settle"); self.assertEqual(q["order_ids"], ["O1"]); self.assertEqual(q["result"], "win")
        self.assertAlmostEqual(q["pnl"], 0.9216, places=4); self.assertAlmostEqual(q["ledger_est_cost"], 0.1584)
        self.assertNotIn("status", q); self.assertNotIn("order_id", q); self.assertNotIn("market", q)

    def test_idempotent(self):
        new, _ = PU.build_settle_rows(self.rows, self.res)
        again, sk = PU.build_settle_rows(self.rows + new, self.res + self.res[:1])
        self.assertEqual(again, []); self.assertEqual(sk, [])
        self.assertEqual(PU.pending_settle_markets(self.rows + new), [])

    def test_ambiguous_skipped(self):
        rows = [order("A", "side", "long", 1, 0.5), order("B", "qty", "short", 5, 2.5), order("C", "void", "short", 2, 1.0),
                order("D", "two", "short", 1, 0.5)]
        rs = [res("side", -1, 0.5, 0.5, "short"), res("qty", -3, 1.5, -1.5, "long"), res("void", -2, 1.0, 0.0, "short"),
              res("two", -1, 0.5, 0.5, "short", ts="t1"), res("two", -1, 0.5, 0.5, "short", ts="t2"),
              res("unk", -1, 0.5, 0.5, "POSITION_RESOLUTION_SIDE_UNSPECIFIED")]
        new, sk = PU.build_settle_rows(rows, rs)
        self.assertEqual(new, []); self.assertEqual(sorted(s["market"] for s in sk), ["qty", "side", "two", "void"])

    def test_resting_not_pending(self):
        rows = [order("R", "r", "short", 1, 0.5, status="resting")]
        self.assertEqual(PU.pending_settle_markets(rows), [])
        self.assertEqual(PU.build_settle_rows(rows, [res("r", -1, 0.5, 0.5, "short")])[0], [])

    def test_multi_order_same_market(self):
        rows = [order("M1", "m", "short", 2, 1.0), order("M2", "m", "short", 3, 1.5)]
        new, sk = PU.build_settle_rows(rows, [res("m", -5, 2.5, 2.5, "short", base=2.5)])
        self.assertEqual(sk, []); self.assertEqual(new[0]["order_ids"], ["M1", "M2"]); self.assertAlmostEqual(new[0]["pnl"], 2.5)


class SettleSync(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(); os.makedirs(f"{self.tmp}/data")
        self.env = mock.patch.dict(os.environ, {"LIVE_ROOT_POLY": self.tmp}); self.env.start()
        self.led = f"{self.tmp}/data/live_ledger.jsonl"
        rows = [order("O1", "q", "short", 1.07, 0.1584), order("O2", "c", "short", 0.1, 0.0332), order("O9", "open1", "short", 2, 1.0)]
        with open(self.led, "w") as f:
            for r in rows: f.write(json.dumps(r) + "\n")
        self.before = open(self.led).read()
        self.acts = wrap([res("q", -1.07, 0.1484, 0.9316, "short", fees=0.01, base=0.1384), res("c", -0.1, 0.032, -0.032, "long")])
    def tearDown(self): self.env.stop(); shutil.rmtree(self.tmp)

    def ad(self, positions=None, acts=None, pages=None):
        return PU.PolyAdapter(FakeClient({"buyingPower": 1.0}, positions if positions is not None else {"open1": {"netPosition": "-2", "cost": {"value": "1.0"}}},
                                         acts=self.acts if acts is None else acts, pages=pages))

    def test_append_only_and_idempotent(self):
        out = PLO._settle_sync(self.ad())
        self.assertEqual(out["written"], 2); self.assertEqual(out["still_open_on_exchange"], 1)
        after = open(self.led).read()
        self.assertTrue(after.startswith(self.before))   # existing rows untouched, byte for byte
        out2 = PLO._settle_sync(self.ad())
        self.assertEqual(out2["written"], 0); self.assertEqual(open(self.led).read(), after)
        st = json.load(open(f"{self.tmp}/data/settle_state.json")); self.assertEqual(st["written"], 0)
        rows = LC.ledger_rows("poly"); self.assertEqual(sum(r.get("ev") == "settle" for r in rows), 2)
        self.assertTrue(all(r.get("venue") == "poly" and r.get("ts") for r in rows if r.get("ev") == "settle"))

    def test_dry_run_writes_nothing(self):
        out = PLO._settle_sync(self.ad(), dry_run=True)
        self.assertEqual(out["would_write"], 2); self.assertEqual(open(self.led).read(), self.before)
        self.assertFalse(os.path.exists(f"{self.tmp}/data/settle_state.json"))

    def test_no_pending_makes_no_api_call(self):
        PLO._settle_sync(self.ad())
        a = self.ad(positions={"open1": {"netPosition": "-2", "cost": {"value": "1.0"}}})
        PLO._settle_sync(a)
        self.assertFalse(any(isinstance(c, tuple) for c in a.c.calls))   # open1 still on exchange -> no activities GET

    def test_pagination_and_lock_busy(self):
        pages = [wrap([res("zz", -1, 0.5, -0.5, "long")]), self.acts]
        out = PLO._settle_sync(self.ad(pages=pages)); self.assertEqual(out["written"], 2)
        open(self.led, "w").write(self.before)
        import fcntl
        fh = open(f"{self.tmp}/data/.live.lock", "a+"); fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            with mock.patch.object(LC.time, "sleep", lambda s: None), mock.patch.object(LC.time, "time", side_effect=[0, 0, 100, 100, 100]):
                out = PLO._settle_sync(self.ad())
            self.assertEqual(out["result"], "skip"); self.assertEqual(open(self.led).read(), self.before)
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN); fh.close()


if __name__ == "__main__":
    unittest.main()
