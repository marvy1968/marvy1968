"""Mocked Polymarket US tests (isolated live venv: polymarket-us SDK). No network: httpx MockTransport only.
Run: /opt/polymarket-paper/live/venv/bin/python -m unittest /opt/live-common/tests/test_live_poly.py -v"""
import base64, json, os, shutil, sys, tempfile, time, unittest, importlib.util
from unittest import mock
import httpx
from nacl.signing import SigningKey

sys.path.insert(0, "/opt/live-common"); PLIVE = os.environ.get("PM_LIVE_DIR", "/opt/polymarket-paper/live"); sys.path.insert(0, PLIVE)
import livecore as LC
import pm_us_live as PU


class T(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(); os.makedirs(f"{self.tmp}/p/data")
        self.env = mock.patch.dict(os.environ, {"LIVE_ROOT_POLY": f"{self.tmp}/p", "LIVE_MASTER_KILL": f"{self.tmp}/LIVE_KILL",
                                                "LIVE_BOT_KILL_POLY": f"{self.tmp}/p_KILL", "LIVE_ALERT_MOCK": "1", "PM_US_KEY_FILE": f"{self.tmp}/absent.env", "RAMP_PAPER_DB": f"{self.tmp}/no_paper.db"})
        self.env.start(); os.environ.pop("LIVE", None)
        os.environ.pop("POLY_LIVE_FIRST_ORDER", None); os.environ.pop("POLY_LIVE_FIRST_ORDER_USD", None)
        # Existing tests were written for the IOC path; new rest-mode tests set POLY_LIVE_FILL_MODE=rest explicitly.
        os.environ["POLY_LIVE_FILL_MODE"] = "ioc"
        for k in ("POLY_LIVE_REST_INLINE", "POLY_LIVE_REST_SEC", "POLY_LIVE_IMPROVE_TICK", "POLY_LIVE_MIN_EDGE"):
            os.environ.pop(k, None)
        self.sk = SigningKey.generate(); self.secret = base64.b64encode(bytes(self.sk)).decode(); self.calls = []
    def tearDown(self): self.env.stop(); shutil.rmtree(self.tmp)

    def client(self, routes):
        c = PU.make_client("key-uuid-1", self.secret)
        def handler(req):
            self.calls.append(req); body = routes.get((req.method, req.url.path))
            if callable(body): body = body(req)
            return httpx.Response(200, json=body if body is not None else {})
        c._http = httpx.Client(transport=httpx.MockTransport(handler)); return c

    def verify(self, req):
        h = req.headers; msg = (h["X-PM-Timestamp"] + req.method + req.url.path).encode()
        self.sk.verify_key.verify(msg, base64.b64decode(h["X-PM-Signature"]))
        self.assertEqual(h["X-PM-Access-Key"], "key-uuid-1"); self.assertLess(abs(int(h["X-PM-Timestamp"]) - time.time() * 1000), 5000)
        self.assertEqual(req.url.host, "api.polymarket.us")

    def test_no_key_raises(self):
        with self.assertRaises(PU.NoProdKey): PU.PolyAdapter.from_env()

    def test_signed_short_order_price_is_long_side_and_ioc(self):
        ad = PU.PolyAdapter(self.client({("POST", "/v1/orders"): {"id": "O1", "executions": [{"type": "EXECUTION_TYPE_FILL", "lastShares": "10", "lastPx": {"value": "0.3500"}}]},
                                          ("GET", "/v1/order/O1"): {"order": {"cumQuantity": 10, "leavesQuantity": 0, "state": "ORDER_STATE_FILLED", "avgPx": {"value": "0.35"}}}}))
        r = ad.buy_ioc({"market": "nba-x", "side": "short", "price": 0.65}, 10)
        post = [c for c in self.calls if c.method == "POST"][0]; self.verify(post); body = json.loads(post.content)
        self.assertEqual(body["intent"], "ORDER_INTENT_BUY_SHORT"); self.assertEqual(body["price"]["value"], "0.3500")
        self.assertEqual(body["tif"], "TIME_IN_FORCE_IMMEDIATE_OR_CANCEL"); self.assertEqual(body["quantity"], 10)
        self.assertEqual(r["filled"], 10); self.assertAlmostEqual(r["avg_price"], 0.65)

    def test_partial_fill_and_leftover_cancel(self):
        ad = PU.PolyAdapter(self.client({("POST", "/v1/orders"): {"id": "O2", "executions": [{"type": "EXECUTION_TYPE_PARTIAL_FILL", "lastShares": "4", "lastPx": {"value": "0.40"}}]},
                                          ("GET", "/v1/order/O2"): {"order": {"cumQuantity": 4, "leavesQuantity": 6, "state": "ORDER_STATE_PARTIALLY_FILLED"}},
                                          ("POST", "/v1/order/O2/cancel"): {}}))
        r = ad.buy_ioc({"market": "nba-y", "side": "long", "price": 0.40}, 10)
        self.assertEqual(r["filled"], 4); self.assertIn("cancel_sent", r["raw"]["state"])
        self.assertTrue(any(c.url.path == "/v1/order/O2/cancel" for c in self.calls))
        for c in self.calls: self.verify(c)

    def test_balances_positions_quote_and_cancel_all(self):
        ad = PU.PolyAdapter(self.client({("GET", "/v1/account/balances"): {"balances": [{"currentBalance": 480.0, "buyingPower": 470.0}]},
                                          ("GET", "/v1/portfolio/positions"): {"positions": {"a": {"netPosition": "5", "cost": {"value": "2.50"}}, "b": {"netPosition": "0"}}, "eof": True},
                                          ("GET", "/v1/markets/nba-z/bbo"): {"marketData": {"state": "MARKET_STATE_OPEN", "bestBid": {"value": "0.38"}, "bestAsk": {"value": "0.41"}}},
                                          ("POST", "/v1/orders/open/cancel"): {"canceledOrderIds": ["x"]}}))
        self.assertEqual(ad.cash(), 470.0); self.assertEqual(ad.positions_cost(), {"a": 2.5}); self.assertEqual(ad.equity(), 472.5)   # buyingPower + positions cost (2026-12-01), not currentBalance
        self.assertTrue(ad.quote_ok({"market": "nba-z", "side": "long", "price": 0.41})[0]); self.assertFalse(ad.quote_ok({"market": "nba-z", "side": "long", "price": 0.40})[0])
        self.assertTrue(ad.quote_ok({"market": "nba-z", "side": "short", "price": 0.62})[0]); self.assertFalse(ad.quote_ok({"market": "nba-z", "side": "short", "price": 0.61})[0])
        self.assertEqual(ad.cancel_all(), ["x"])

    def _poly_client(self, markets, fill=True):
        """Mock Poly US client. fill=False -> IOC unfilled (0 contracts). Order ids E1, E2, ... use posted qty."""
        self.orders = {}
        bbo = {"marketData": {"state": "MARKET_STATE_OPEN", "bestBid": {"value": "0.30"}, "bestAsk": {"value": "0.33"}}}
        routes = {("GET", "/v1/account/balances"): {"balances": [{"currentBalance": 500.0, "buyingPower": 500.0}]},
                  ("GET", "/v1/portfolio/positions"): {"positions": {}, "eof": True}}
        for m in markets:
            routes[("GET", f"/v1/markets/{m}/bbo")] = bbo
        def on_post(req):
            q = int(json.loads(req.content)["quantity"]); oid = f"E{len(self.orders)+1}"; self.orders[oid] = q
            if fill:
                return {"id": oid, "executions": [{"type": "EXECUTION_TYPE_FILL", "lastShares": str(q), "lastPx": {"value": "0.33"}}]}
            return {"id": oid, "executions": []}
        def on_get(req):
            oid = req.url.path.rsplit("/", 1)[-1]; q = int(self.orders.get(oid) or 0)
            if fill:
                return {"order": {"cumQuantity": q, "leavesQuantity": 0, "state": "ORDER_STATE_FILLED"}}
            return {"order": {"cumQuantity": 0, "leavesQuantity": q, "state": "ORDER_STATE_NEW"}}
        routes[("POST", "/v1/orders")] = on_post
        # retrieve paths are registered lazily in handler via prefix — use a catch-all wrapper below
        c = PU.make_client("key-uuid-1", self.secret)
        def handler(req):
            self.calls.append(req)
            key = (req.method, req.url.path)
            if key[0] == "GET" and key[1].startswith("/v1/order/") and key[1] != "/v1/orders":
                body = on_get(req)
            else:
                body = routes.get(key)
                if callable(body): body = body(req)
            return httpx.Response(200, json=body if body is not None else {})
        c._http = httpx.Client(transport=httpx.MockTransport(handler)); return c

    def _bet(self, key, market, price=0.33, **kw):
        b = {"lane": "nba_prop_live", "key": key, "market": market, "side": "long", "price": price, "fair": 0.55, "pick": "P 20+", "mirror_of": "pm_paper:"+key}
        b.update(kw); return b

    def test_end_to_end_execute_with_sdk_mock(self):
        open(f"{self.tmp}/p/live.env", "w").write("LIVE=1\n"); open(f"{self.tmp}/p/allowlist.txt", "w").write("nba_prop_live\n")
        c = self._poly_client(["nba-e2e", "nba-e2e-2"])
        r = LC.execute("poly", lambda: PU.PolyAdapter(c), self._bet("poly:k1", "nba-e2e"))
        self.assertEqual(r["result"], "filled"); self.assertEqual(r["intended"], 2)   # first order $1 / (0.33 + 0.095*0.33*0.67)
        self.assertTrue(LC.first_order_filled("poly"))
        r2 = LC.execute("poly", lambda: PU.PolyAdapter(c), self._bet("poly:k2", "nba-e2e-2"))
        self.assertEqual(r2["result"], "filled"); self.assertEqual(r2["intended"], 28)   # then 2% of $500 = $10
        al = [json.loads(l) for l in open(f"{self.tmp}/p/data/alerts_mock.jsonl")]; self.assertIn("LIVE FILL Polymarket US", al[-1]["lines"][0])

    def test_pm_hook_off_and_allowlist(self):
        sp = importlib.util.spec_from_file_location("pm_hook_t", os.path.join(PLIVE, "pm_hook.py")); H = importlib.util.module_from_spec(sp); sp.loader.exec_module(H)
        run = mock.Mock(side_effect=AssertionError("subprocess"))
        rec = {"key": "nbalive:1", "slug": "nba-q", "side": "long", "pick": "Q 10+"}
        self.assertEqual(H.mirror(rec, "nba_prop_live", 0.4, 0.6, runner=run)["result"], "off")
        open(f"{self.tmp}/p/live.env", "w").write("LIVE=1\n")
        self.assertEqual(H.mirror(rec, "nba_prop_live", 0.4, 0.6, runner=run)["reason"], "lane not on live allowlist"); run.assert_not_called()
        open(f"{self.tmp}/p/allowlist.txt", "w").write("nba_prop_live\n")
        run2 = mock.Mock(return_value=mock.Mock(stdout='{"result": "filled", "filled": 3}\n', stderr=""))
        self.assertEqual(H.mirror(rec, "nba_prop_live", 0.4, 0.6, runner=run2)["result"], "filled")
        bet = run2.call_args[0][0]; self.assertEqual(bet["key"], "poly:nbalive:1"); self.assertEqual(bet["mirror_of"], "pm_paper:nbalive:1")

    def test_nba_prop_max_price_cap(self):
        """0.52 is skipped, 0.48 is allowed (then fills via mock). LIVE is on only in this temp root."""
        open(f"{self.tmp}/p/live.env", "w").write("LIVE=1\nPOLY_NBA_LIVEPROP_MAX_PRICE=0.50\n")
        open(f"{self.tmp}/p/allowlist.txt", "w").write("nba_prop_live\n")
        boom = lambda: (_ for _ in ()).throw(AssertionError("adapter should not be built for a >50c skip"))
        r = LC.execute("poly", boom, {"lane": "nba_prop_live", "key": "poly:hi", "market": "nba-hi", "side": "long", "price": 0.52, "fair": 0.65, "pick": "X 10+"})
        self.assertEqual(r["result"], "skip"); self.assertIn("POLY_NBA_LIVEPROP_MAX_PRICE", r["reason"]); self.assertIn("0.52", r["reason"])
        # other lanes are not capped
        r2 = LC.execute("poly", boom, {"lane": "nfl_prop_live", "key": "poly:nfl", "market": "nfl-x", "side": "long", "price": 0.52, "fair": 0.65, "pick": "Y"})
        self.assertEqual(r2["reason"], "lane not on live allowlist")
        c = self.client({("GET", "/v1/account/balances"): {"balances": [{"currentBalance": 500.0, "buyingPower": 500.0}]},
                         ("GET", "/v1/portfolio/positions"): {"positions": {}, "eof": True},
                         ("GET", "/v1/markets/nba-lo/bbo"): {"marketData": {"state": "MARKET_STATE_OPEN", "bestBid": {"value": "0.46"}, "bestAsk": {"value": "0.48"}}},
                         ("POST", "/v1/orders"): lambda req: {"id": "C1", "executions": [{"type": "EXECUTION_TYPE_FILL", "lastShares": str(json.loads(req.content)["quantity"]), "lastPx": {"value": "0.48"}}]},
                         ("GET", "/v1/order/C1"): {"order": {"cumQuantity": 20, "leavesQuantity": 0, "state": "ORDER_STATE_FILLED"}}})
        r3 = LC.execute("poly", lambda: PU.PolyAdapter(c), {"lane": "nba_prop_live", "key": "poly:lo", "market": "nba-lo", "side": "long", "price": 0.48, "fair": 0.62, "pick": "Z 10+"})
        self.assertEqual(r3["result"], "filled")
        # cap can be turned off: factory is reached (execute wraps the boom as skip)
        open(f"{self.tmp}/p/live.env", "w").write("LIVE=1\nPOLY_NBA_LIVEPROP_MAX_PRICE=off\n")
        r4 = LC.execute("poly", boom, {"lane": "nba_prop_live", "key": "poly:off", "market": "nba-hi", "side": "long", "price": 0.52, "fair": 0.65, "pick": "X 10+"})
        self.assertEqual(r4["result"], "skip"); self.assertIn("prod client unavailable", r4["reason"])
        self.assertIsNone(LC.price_cap_reason("poly", {"lane": "nfl_prop_live", "price": 0.52}))
        self.assertIsNone(LC.price_cap_reason("kalshi", {"lane": "nba_prop_live", "price": 0.52}))
        # 0.50 itself is allowed past the cap (factory would be reached)
        open(f"{self.tmp}/p/live.env", "w").write("LIVE=1\nPOLY_NBA_LIVEPROP_MAX_PRICE=0.50\n")
        self.assertIsNone(LC.price_cap_reason("poly", {"lane": "nba_prop_live", "price": 0.50}))
        self.assertIsNotNone(LC.price_cap_reason("poly", {"lane": "nba_prop_live", "price": 0.52}))

    def test_poly_order_fee_bankers_rounding(self):
        ad = PU.PolyAdapter(self.client({}))
        self.assertAlmostEqual(ad.fee(0.50), 0.095 * 0.50 * 0.50)
        self.assertEqual(ad.order_fee(100, 0.50), 2.38)   # 2.375 -> 2.38
        self.assertEqual(ad.order_fee(10, 0.50), 0.24)    # 0.2375 -> 0.24
        self.assertEqual(ad.order_fee(0, 0.50), 0.00)

    def test_pm_hook_price_cap_does_not_spawn(self):
        sp = importlib.util.spec_from_file_location("pm_hook_t2", os.path.join(PLIVE, "pm_hook.py")); H = importlib.util.module_from_spec(sp); sp.loader.exec_module(H)
        open(f"{self.tmp}/p/live.env", "w").write("LIVE=1\nPOLY_NBA_LIVEPROP_MAX_PRICE=0.50\n")
        open(f"{self.tmp}/p/allowlist.txt", "w").write("nba_prop_live\n")
        run = mock.Mock(side_effect=AssertionError("subprocess should not run for >50c"))
        rec = {"key": "nbalive:1", "slug": "nba-q", "side": "long", "pick": "Q 10+"}
        r = H.mirror(rec, "nba_prop_live", 0.52, 0.65, runner=run)
        self.assertEqual(r["result"], "skip"); self.assertIn("POLY_NBA_LIVEPROP_MAX_PRICE", r["reason"]); run.assert_not_called()
        run2 = mock.Mock(return_value=mock.Mock(stdout='{"result": "filled", "filled": 3}\n', stderr=""))
        self.assertEqual(H.mirror(rec, "nba_prop_live", 0.48, 0.62, runner=run2)["result"], "filled"); run2.assert_called_once()


    def test_first_order_unfilled_stays_at_one_dollar(self):
        open(f"{self.tmp}/p/live.env", "w").write("LIVE=1\n"); open(f"{self.tmp}/p/allowlist.txt", "w").write("nba_prop_live\n")
        c = self._poly_client(["nba-u1", "nba-u2"], fill=False)
        r = LC.execute("poly", lambda: PU.PolyAdapter(c), self._bet("poly:u1", "nba-u1"))
        self.assertEqual(r["result"], "unfilled"); self.assertEqual(r["intended"], 2); self.assertEqual(r["filled"], 0)
        self.assertFalse(LC.first_order_filled("poly"))
        self.assertFalse(os.path.exists(LC.paths("poly")["first_order"]))
        r2 = LC.execute("poly", lambda: PU.PolyAdapter(c), self._bet("poly:u2", "nba-u2"))
        self.assertEqual(r2["result"], "unfilled"); self.assertEqual(r2["intended"], 2)  # still $1
        rows = [x for x in LC.ledger_rows("poly") if x.get("ev") == "order"]
        self.assertEqual([x["stake"] for x in rows], [1.0, 1.0])

    def test_first_order_kill_switch_uses_two_pct(self):
        open(f"{self.tmp}/p/live.env", "w").write("LIVE=1\n"); open(f"{self.tmp}/p/allowlist.txt", "w").write("nba_prop_live\n")
        open(f"{self.tmp}/p/data/LIVE_FIRST_ORDER_OFF", "w").write("off\n")
        c = self._poly_client(["nba-off"])
        r = LC.execute("poly", lambda: PU.PolyAdapter(c), self._bet("poly:off", "nba-off"))
        self.assertEqual(r["result"], "filled"); self.assertEqual(r["intended"], 28)  # 2% immediately
        self.assertFalse(LC.first_order_filled("poly"))

    def test_first_order_env_amount_and_price_cap(self):
        open(f"{self.tmp}/p/live.env", "w").write("LIVE=1\nPOLY_NBA_LIVEPROP_MAX_PRICE=0.50\nPOLY_LIVE_FIRST_ORDER_USD=2\n")
        open(f"{self.tmp}/p/allowlist.txt", "w").write("nba_prop_live\n")
        boom = lambda: (_ for _ in ()).throw(AssertionError("adapter should not be built for a >50c skip"))
        r = LC.execute("poly", boom, self._bet("poly:hi", "nba-hi", price=0.52))
        self.assertEqual(r["result"], "skip"); self.assertIn("POLY_NBA_LIVEPROP_MAX_PRICE", r["reason"])
        self.assertAlmostEqual(LC.first_order_usd("poly"), 2.0)
        # $2 / (0.33 + 0.095*0.33*0.67) = 5 contracts
        c = self._poly_client(["nba-lo"])
        r2 = LC.execute("poly", lambda: PU.PolyAdapter(c), self._bet("poly:lo", "nba-lo"))
        self.assertEqual(r2["result"], "filled"); self.assertEqual(r2["intended"], 5)



    def _rest_env(self, rest_sec=0.2, improve="0.01", inline=True, min_edge="0.10"):
        os.environ["POLY_LIVE_FILL_MODE"] = "rest"
        os.environ["POLY_LIVE_REST_SEC"] = str(rest_sec)
        os.environ["POLY_LIVE_IMPROVE_TICK"] = str(improve)
        os.environ["POLY_LIVE_MIN_EDGE"] = str(min_edge)
        if inline:
            os.environ["POLY_LIVE_REST_INLINE"] = "1"
        else:
            os.environ.pop("POLY_LIVE_REST_INLINE", None)
        open(f"{self.tmp}/p/live.env", "w").write("LIVE=1\nPOLY_LIVE_FILL_MODE=rest\n")
        open(f"{self.tmp}/p/allowlist.txt", "w").write("nba_prop_live\n")
        open(f"{self.tmp}/p/data/LIVE_FIRST_ORDER_OFF", "w").write("off\n")  # 2% sizing, skip $1 first-order

    def test_adjust_limit_improves_one_tick_when_edge_clears(self):
        self._rest_env(improve="0.01")
        bet = self._bet("poly:a", "nba-a", price=0.33, fair=0.55)
        px, why = PU.adjust_limit_price(bet)
        self.assertEqual(why, "improved"); self.assertAlmostEqual(px, 0.34)

    def test_adjust_limit_blocked_by_min_edge_and_50c_cap(self):
        self._rest_env(improve="0.01", min_edge="0.10")
        # fair 0.44, 0.33 already has lots of edge? 0.44-0.34-fee(0.34)~0.44-0.34-0.021=0.079 < 0.10 -> no improve from 0.33
        px, why = PU.adjust_limit_price(self._bet("poly:e", "nba-e", price=0.33, fair=0.44))
        self.assertEqual(why, "min_edge"); self.assertAlmostEqual(px, 0.33)
        # 0.50 is already at the cap
        px, why = PU.adjust_limit_price(self._bet("poly:c", "nba-c", price=0.50, fair=0.80))
        self.assertEqual(why, "cap"); self.assertAlmostEqual(px, 0.50)
        # 0.49 can go to 0.50 if edge clears (fair 0.80)
        px, why = PU.adjust_limit_price(self._bet("poly:d", "nba-d", price=0.49, fair=0.80))
        self.assertEqual(why, "improved"); self.assertAlmostEqual(px, 0.50)
        # ioc mode never improves
        os.environ["POLY_LIVE_FILL_MODE"] = "ioc"
        px, why = PU.adjust_limit_price(self._bet("poly:i", "nba-i", price=0.33, fair=0.55))
        self.assertEqual(why, "ioc"); self.assertAlmostEqual(px, 0.33)

    def test_rest_quote_ok_allows_limit_below_ask(self):
        self._rest_env()
        ad = PU.PolyAdapter(self.client({("GET", "/v1/markets/nba-z/bbo"): {"marketData": {"state": "MARKET_STATE_OPEN", "bestBid": {"value": "0.38"}, "bestAsk": {"value": "0.41"}}}}))
        self.assertTrue(ad.quote_ok({"market": "nba-z", "side": "long", "price": 0.40})[0])
        self.assertTrue(ad.quote_ok({"market": "nba-z", "side": "long", "price": 0.41})[0])
        os.environ["POLY_LIVE_FILL_MODE"] = "ioc"
        self.assertFalse(ad.quote_ok({"market": "nba-z", "side": "long", "price": 0.40})[0])

    def test_rest_gtc_partial_then_cancel_records_final_fill(self):
        """GTC posts, first retrieve is partial, after the window leftover is cancelled; ledger has final qty."""
        self._rest_env(rest_sec=0.15, improve="0", inline=True)
        reads = {"n": 0}
        def on_post(req):
            body = json.loads(req.content)
            self.assertEqual(body["tif"], "TIME_IN_FORCE_GOOD_TILL_CANCEL")
            self.assertEqual(body["price"]["value"], "0.3300")
            return {"id": "R1", "executions": [{"type": "EXECUTION_TYPE_PARTIAL_FILL", "lastShares": "3", "lastPx": {"value": "0.33"}}]}
        def on_get(req):
            reads["n"] += 1
            if reads["n"] == 1:
                return {"order": {"cumQuantity": 3, "leavesQuantity": 25, "state": "ORDER_STATE_PARTIALLY_FILLED", "avgPx": {"value": "0.33"}}}
            # later polls: 5 filled, then cancel
            return {"order": {"cumQuantity": 5, "leavesQuantity": 23, "state": "ORDER_STATE_PARTIALLY_FILLED", "avgPx": {"value": "0.33"}}}
        cancelled = {"n": 0}
        def on_cancel(req):
            cancelled["n"] += 1
            return {}
        c = self.client({
            ("GET", "/v1/account/balances"): {"balances": [{"currentBalance": 500.0, "buyingPower": 500.0}]},
            ("GET", "/v1/portfolio/positions"): {"positions": {}, "eof": True},
            ("GET", "/v1/markets/nba-rest/bbo"): {"marketData": {"state": "MARKET_STATE_OPEN", "bestBid": {"value": "0.30"}, "bestAsk": {"value": "0.40"}}},
            ("POST", "/v1/orders"): on_post,
            ("GET", "/v1/order/R1"): on_get,
            ("POST", "/v1/order/R1/cancel"): on_cancel,
        })
        r = LC.execute("poly", lambda: PU.PolyAdapter(c), self._bet("poly:rest1", "nba-rest", price=0.33, fair=0.55))
        self.assertEqual(r["result"], "filled")
        self.assertEqual(r["filled"], 5)
        self.assertGreaterEqual(cancelled["n"], 1)
        rows = [x for x in LC.ledger_rows("poly") if x.get("ev") == "order"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["filled"], 5)
        self.assertEqual(rows[0]["status"], "open")
        self.assertAlmostEqual(float(rows[0].get("reserved_cost") or 0), 0.0)

    def test_rest_cancels_when_market_closes(self):
        self._rest_env(rest_sec=5, improve="0", inline=True)
        polls = {"n": 0}
        def on_bbo(req):
            polls["n"] += 1
            if polls["n"] <= 2:
                return {"marketData": {"state": "MARKET_STATE_OPEN", "bestBid": {"value": "0.30"}, "bestAsk": {"value": "0.40"}}}
            return {"marketData": {"state": "MARKET_STATE_EXPIRED"}}
        def on_post(req):
            return {"id": "C1", "executions": []}
        def on_get(req):
            return {"order": {"cumQuantity": 0, "leavesQuantity": 10, "state": "ORDER_STATE_NEW"}}
        cancelled = {"n": 0}
        c = self.client({
            ("GET", "/v1/account/balances"): {"balances": [{"currentBalance": 500.0, "buyingPower": 500.0}]},
            ("GET", "/v1/portfolio/positions"): {"positions": {}, "eof": True},
            ("GET", "/v1/markets/nba-cls/bbo"): on_bbo,
            ("POST", "/v1/orders"): on_post,
            ("GET", "/v1/order/C1"): on_get,
            ("POST", "/v1/order/C1/cancel"): lambda req: cancelled.__setitem__("n", cancelled["n"]+1) or {},
        })
        r = LC.execute("poly", lambda: PU.PolyAdapter(c), self._bet("poly:cls", "nba-cls", price=0.33, fair=0.55))
        self.assertEqual(r["filled"], 0)
        self.assertGreaterEqual(cancelled["n"], 1)
        self.assertIn(r["result"], ("unfilled", "filled"))

    def test_rest_reserved_cost_blocks_budget_while_open(self):
        """A resting order reserves its intended cost; the next bet cannot spend past the $25 step-1 budget."""
        import importlib.util
        sp = importlib.util.spec_from_file_location("live_ramp_t", os.path.join(os.path.dirname(LC.__file__), "ramp.py"))
        Ramp = importlib.util.module_from_spec(sp); sp.loader.exec_module(Ramp)
        # Use rest but do not inline-finish so the ledger stays status=resting (spawn is mocked).
        self._rest_env(rest_sec=30, improve="0", inline=False)
        def on_post(req):
            return {"id": "B1", "executions": [{"type": "EXECUTION_TYPE_PARTIAL_FILL", "lastShares": "1", "lastPx": {"value": "0.33"}}]}
        c = self.client({
            ("GET", "/v1/account/balances"): {"balances": [{"currentBalance": 500.0, "buyingPower": 500.0}]},
            ("GET", "/v1/portfolio/positions"): {"positions": {}, "eof": True},
            ("GET", "/v1/markets/nba-bud/bbo"): {"marketData": {"state": "MARKET_STATE_OPEN", "bestBid": {"value": "0.30"}, "bestAsk": {"value": "0.40"}}},
            ("POST", "/v1/orders"): on_post,
            ("GET", "/v1/order/B1"): {"order": {"cumQuantity": 1, "leavesQuantity": 27, "state": "ORDER_STATE_PARTIALLY_FILLED", "avgPx": {"value": "0.33"}}},
        })
        spawned = {"n": 0}
        def fake_spawn(*a, **k):
            spawned["n"] += 1; return True
        with mock.patch.object(LC, "spawn_poly_finish_rest", fake_spawn):
            r = LC.execute("poly", lambda: PU.PolyAdapter(c), self._bet("poly:bud", "nba-bud", price=0.33, fair=0.55))
        self.assertEqual(r["result"], "resting")
        self.assertEqual(spawned["n"], 1)
        row = [x for x in LC.ledger_rows("poly") if x.get("ev") == "order"][0]
        self.assertEqual(row["status"], "resting")
        self.assertGreater(float(row["reserved_cost"]), 9.0)  # ~$10 of 2% of $500
        # ramp gate on the same ledger should see nearly the full reserved cost
        p = Ramp.P(f"{self.tmp}/p/data")
        orders = Ramp.ledger_orders(p)
        committed = Ramp._day_summary(orders, Ramp.trading_day(Ramp._ts(row["ts"])))["committed"]
        self.assertAlmostEqual(committed, float(row["reserved_cost"]))

    def test_ioc_mode_still_posts_ioc_and_cancels_leftover(self):
        os.environ["POLY_LIVE_FILL_MODE"] = "ioc"
        open(f"{self.tmp}/p/live.env", "w").write("LIVE=1\nPOLY_LIVE_FILL_MODE=ioc\n")
        open(f"{self.tmp}/p/allowlist.txt", "w").write("nba_prop_live\n")
        cancelled = {"n": 0}
        def on_post(req):
            self.assertEqual(json.loads(req.content)["tif"], "TIME_IN_FORCE_IMMEDIATE_OR_CANCEL")
            return {"id": "I1", "executions": []}
        c = self.client({
            ("GET", "/v1/account/balances"): {"balances": [{"currentBalance": 500.0, "buyingPower": 500.0}]},
            ("GET", "/v1/portfolio/positions"): {"positions": {}, "eof": True},
            ("GET", "/v1/markets/nba-ioc/bbo"): {"marketData": {"state": "MARKET_STATE_OPEN", "bestBid": {"value": "0.30"}, "bestAsk": {"value": "0.33"}}},
            ("POST", "/v1/orders"): on_post,
            ("GET", "/v1/order/I1"): {"order": {"cumQuantity": 0, "leavesQuantity": 2, "state": "ORDER_STATE_NEW"}},
            ("POST", "/v1/order/I1/cancel"): lambda req: cancelled.__setitem__("n", cancelled["n"]+1) or {},
        })
        r = LC.execute("poly", lambda: PU.PolyAdapter(c), self._bet("poly:ioc1", "nba-ioc"))
        self.assertEqual(r["result"], "unfilled"); self.assertEqual(r["filled"], 0)
        self.assertGreaterEqual(cancelled["n"], 1)

    def test_nba_live_3pm_track_only_reb_still_places(self):
        """2026-11-29 Marvin: 3PM live is track-only (decision logged, no order); REB still places."""
        open(f"{self.tmp}/p/live.env", "w").write("LIVE=1\n")
        open(f"{self.tmp}/p/allowlist.txt", "w").write("nba_prop_live\n")
        open(f"{self.tmp}/p/data/LIVE_FIRST_ORDER_OFF", "w").write("off\n")
        boom = lambda: (_ for _ in ()).throw(AssertionError("adapter should not be built for 3PM track-only"))
        r = LC.execute("poly", boom, self._bet(
            "poly:nbalive:401910029:kingston flemings:3PM:1:short",
            "astatc-nba-det-atl-2026-11-22-3pm-kinfle-gte1",
            price=0.21, side="short", pick="Kingston Flemings NOT 1+ 3PM", fair=0.36))
        self.assertEqual(r["result"], "skip")
        self.assertIn("3PM track-only", r["reason"])
        decs = [json.loads(l) for l in open(f"{self.tmp}/p/data/live_decisions.jsonl")]
        self.assertTrue(any(d.get("ev") == "skip" and "3PM track-only" in (d.get("reason") or "") for d in decs))
        c = self._poly_client(["astatc-nba-det-atl-2026-11-22-reb-johcol-gte6"])
        r2 = LC.execute("poly", lambda: PU.PolyAdapter(c), self._bet(
            "poly:nbalive:401910029:john collins:REB:6:long",
            "astatc-nba-det-atl-2026-11-22-reb-johcol-gte6",
            price=0.33, side="long", pick="John Collins 6+ REB", fair=0.55))
        self.assertEqual(r2["result"], "filled")
        self.assertGreater(r2.get("intended") or 0, 0)
        self.assertTrue(any(req.method == "POST" and req.url.path == "/v1/orders" for req in self.calls))
        open(f"{self.tmp}/p/data/POLY_LIVE_3PM_TRACK_OFF", "w").write("off\n")
        r3 = LC.execute("poly", boom, self._bet(
            "poly:nbalive:401910029:kingston flemings:3PM:1:short",
            "astatc-nba-det-atl-2026-11-22-3pm-kinfle-gte1",
            price=0.21, side="short", pick="Kingston Flemings NOT 1+ 3PM", fair=0.36))
        self.assertEqual(r3["result"], "skip")
        self.assertIn("prod client unavailable", r3["reason"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
