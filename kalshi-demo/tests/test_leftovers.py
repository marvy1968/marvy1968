"""Offline tests (no network) for the 2026-12-10 Kalshi DEMO leftover fixes."""
import importlib.util, json, os, shutil, sys, tempfile, time, unittest
SRC = os.environ.get("KDEMO_SRC", os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "patched"))
FAKE_PG = "class ProdGateSkip(Exception): pass\ndef gate(ticker, side, count, limit, metas):\n    return count, limit\n"

def load(tmp, name):
    sys.path.insert(0, tmp)
    try:
        sp = importlib.util.spec_from_file_location(name, os.path.join(tmp, name + ".py"))
        m = importlib.util.module_from_spec(sp); sys.modules[name] = m; sp.loader.exec_module(m); return m
    finally:
        sys.path.remove(tmp)

class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(); os.makedirs(os.path.join(self.tmp, "data"))
        for f in ("kalshi_demo.py", "grader.py"): shutil.copy(os.path.join(SRC, f), self.tmp)
        open(os.path.join(self.tmp, "prod_gate.py"), "w").write(FAKE_PG)
        os.environ["LIVE"] = "0"; os.environ.pop("KALSHI_DEMO_BASE", None)
        self.K = load(self.tmp, "kalshi_demo")
        self.c = self.K.KalshiDemo(key_id=None, key_path=None)
        self.calls = []
        def fake_req(method, path, auth=False, **kw):
            self.calls.append((method, path, kw.get("json")))
            if method == "POST": return {"order_id": "REST1", "fill_count": "0.00"}
            if method == "DELETE": return {"reduced_by": "3"}
            return {}
        self.c._req = fake_req
        self.c._place_ioc = lambda t, s, n, p: {"order_id": "PARENT1", "fill_count": "2"}
    def tearDown(self): shutil.rmtree(self.tmp, ignore_errors=True)
    def rows(self, name):
        p = os.path.join(self.tmp, "data", name)
        return [json.loads(l) for l in open(p)] if os.path.exists(p) else []

class TestTagging(Base):
    REC = {"date": "2026-12-10", "pick": "DOG +5", "ticker": "T1", "key": "kalshi_demo_ncaab_dog:k1", "mode": "demo",
           "src": "kalshi_demo_ncaab_dog", "bet_type": "kalshi_demo_ncaab_dog", "me_type": "kalshi_demo_ncaab_dog", "lane": "kalshi_demo_ncaab_dog"}
    def test_rest_meta_writes_lane_row(self):
        gm = {k: self.REC[k] for k in ("src", "bet_type", "lane", "me_type", "pick", "ticker", "key")}
        r = self.c.place_order("T1", "no", 5, 40, gate_meta=gm, rest_meta=dict(self.REC))
        self.assertEqual(r["rest"]["count"], 3)
        log = self.rows("demo_log.jsonl"); self.assertEqual(len(log), 1)
        self.assertEqual(log[0]["bet_type"], "kalshi_demo_ncaab_dog"); self.assertEqual(log[0]["rest_of"], "PARENT1")
        self.assertEqual(log[0]["order"]["order_id"], "REST1"); self.assertEqual(log[0]["date"], "2026-12-10")
        self.assertEqual(self.rows("resting_orders.jsonl")[0]["lane"], "kalshi_demo_ncaab_dog")
        self.assertIsNone(getattr(self.c, "_rest_meta", None))   # cleared after the call
    def test_gate_meta_only_caller_is_tagged(self):   # alt70 / runner board style
        self.c.place_order("T1", "yes", 5, 40, gate_meta={"bet_type": "alt70", "key": "a:1", "pick": "X"})
        log = self.rows("demo_log.jsonl"); self.assertEqual(log[0]["bet_type"], "alt70"); self.assertEqual(log[0]["key"], "a:1:rest")
    def test_meta_caller_unchanged(self):
        self.c.place_order("T1", "yes", 5, 40, meta={"bet_type": "weather_ensemble", "lane": "weather_ensemble", "key": "w:1"},
                           gate_meta={"bet_type": "other"})
        self.assertEqual(self.rows("demo_log.jsonl")[0]["bet_type"], "weather_ensemble")
    def test_live_mirror_input_unchanged(self):
        seen = []
        os.environ["LIVE"] = "1"; self.K._live_hook_mirror = lambda t, s, p, m: seen.append(m)
        self.c.place_order("T1", "no", 5, 40, gate_meta={"bet_type": "x"}, rest_meta={"bet_type": "x"})
        self.assertEqual(seen, [None])   # same as before the fix: gate_meta/rest_meta never reach the LIVE mirror
    def test_no_meta_no_row(self):   # marv_cbb_kalshi style call: nothing to tag, behaviour unchanged
        self.c.place_order("T1", "no", 5, 40)
        self.assertEqual(self.rows("demo_log.jsonl"), [])
    def test_full_fill_no_rest(self):
        self.c._place_ioc = lambda t, s, n, p: {"order_id": "P", "fill_count": "5"}
        self.c.place_order("T1", "no", 5, 40, gate_meta={"bet_type": "x"}, rest_meta={"bet_type": "x"})
        self.assertEqual(self.rows("resting_orders.jsonl"), [])

class TestSweep(Base):
    def write(self, rows):
        with open(os.path.join(self.tmp, "data", "resting_orders.jsonl"), "w") as f:
            for r in rows: f.write(json.dumps(r) + "\n")
    def test_lane_filter_and_age(self):
        now = int(time.time())
        self.write([
            {"ev": "placed", "order_id": "A", "lane": "kalshi_demo_ncaab_dog", "ts": now - 400, "expires_ts": now + 999, "count": 5},
            {"ev": "placed", "order_id": "B", "lane": "kalshi_demo_ncaab_dog", "ts": now - 60, "expires_ts": now + 240, "count": 5},
            {"ev": "placed", "order_id": "C", "lane": "gas_daily", "ts": now - 900, "expires_ts": now - 600, "count": 5},
            {"ev": "placed", "order_id": "D", "ts": now - 900, "expires_ts": now - 600, "count": 5},
            {"ev": "placed", "order_id": "E", "lane": "weather_ensemble", "ts": now - 900, "expires_ts": now - 600, "count": 5},
        ])
        out = self.c.sweep_resting(max_age_s=300, lanes={"kalshi_demo_ncaab_dog"})
        self.assertEqual([o["order_id"] for o in out], ["A"])
        self.assertEqual([p for m, p, _ in self.calls if m == "DELETE"], ["/portfolio/events/orders/A"])
        self.assertEqual(self.c.sweep_resting(max_age_s=300, lanes={"kalshi_demo_ncaab_dog"}), [])   # idempotent
        out = self.c.sweep_resting(max_age_s=300, lanes={"weather_ensemble"})
        self.assertEqual([o["order_id"] for o in out], ["E"])
    def test_default_sweep_unchanged(self):   # no args = old behaviour: every placed row past expires_ts
        now = int(time.time())
        self.write([{"ev": "placed", "order_id": "C", "ts": now - 900, "expires_ts": now - 600, "count": 5},
                    {"ev": "placed", "order_id": "F", "ts": now - 900, "expires_ts": now + 600, "count": 5}])
        self.assertEqual([o["order_id"] for o in self.c.sweep_resting()], ["C"])
    def test_refuses_prod_host(self):
        os.environ["KALSHI_DEMO_BASE"] = "https://api.elections.kalshi.com/trade-api/v2"
        try:
            with self.assertRaises(self.K.ProductionRefused): self.K.KalshiDemo()
        finally:
            os.environ.pop("KALSHI_DEMO_BASE", None)

class TestGraderBackfill(Base):
    def test_backfill(self):
        G = load(self.tmp, "grader")
        with open(os.path.join(self.tmp, "data", "resting_orders.jsonl"), "w") as f:
            f.write(json.dumps({"ev": "placed", "order_id": "R1", "parent_order_id": "P1"}) + "\n")
            f.write(json.dumps({"ev": "placed", "order_id": "R2", "parent_order_id": "P_MISSING"}) + "\n")
            f.write(json.dumps({"ev": "cancelled", "order_id": "R3", "parent_order_id": "P1"}) + "\n")
        parents = G.rest_parents(os.path.join(self.tmp, "data", "resting_orders.jsonl"))
        self.assertEqual(parents, {"R1": "P1", "R2": "P_MISSING"})
        bylog = {"P1": {"key": "kalshi_demo_ncaab_dog:k", "bet_type": "kalshi_demo_ncaab_dog", "me_type": "kalshi_demo_ncaab_dog", "date": "2026-12-09"}}
        self.assertEqual(G.backfill(bylog, ["P1", "R1", "R2", "X"], parents), 1)
        self.assertEqual(bylog["R1"]["me_type"], "kalshi_demo_ncaab_dog"); self.assertEqual(bylog["R1"]["key"], "kalshi_demo_ncaab_dog:k:rest")
        self.assertNotIn("R2", bylog); self.assertNotIn("X", bylog)
        self.assertEqual(G.backfill(bylog, ["R1"], parents), 0)   # idempotent
        self.assertEqual(bylog["P1"]["key"], "kalshi_demo_ncaab_dog:k")   # parent untouched

if __name__ == "__main__": unittest.main(verbosity=2)
