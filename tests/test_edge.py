import math
import random
import unittest

from marv.edge import devig as D, ingame as G, pregame as P


class DevigTests(unittest.TestCase):
    def test_methods_sum_to_one_and_agree_on_even_market(self):
        for m in D.METHODS:
            p = D.devig([-110, -110], m)
            self.assertAlmostEqual(sum(p), 1.0, places=9)
            self.assertAlmostEqual(p[0], 0.5, places=9)

    def test_power_and_shin_put_more_margin_on_the_longshot(self):
        prices = [-400, 300]  # favourite / longshot with a margin
        mult = D.devig(prices, "multiplicative")
        for m in ("power", "shin"):
            p = D.devig(prices, m)
            self.assertAlmostEqual(sum(p), 1.0, places=9)
            self.assertLess(p[1], mult[1])  # longshot rated lower than equal-margin normalisation

    def test_price_formats(self):
        self.assertAlmostEqual(D.to_implied(-150), 0.6)
        self.assertAlmostEqual(D.to_implied(2.5), 0.4)
        self.assertAlmostEqual(D.to_implied(0.37), 0.37)
        self.assertAlmostEqual(D.devig([0.55, 0.50], "multiplicative")[0], 0.55 / 1.05)


class PregameTests(unittest.TestCase):
    BOOKS = {"pinnacle": [-150, 135], "circasports": [-148, 132], "fanduel": [-160, 140]}

    def test_consensus_needs_books_and_a_sharp_book(self):
        self.assertIsNone(P.consensus({"fanduel": [-150, 130]}))
        self.assertIsNone(P.consensus({"fanduel": [-150, 130], "draftkings": [-155, 135]}))  # no sharp book
        c = P.consensus(self.BOOKS)
        self.assertAlmostEqual(sum(c["fair"]), 1.0)
        self.assertTrue(0.57 < c["fair"][0] < 0.60)

    def test_buy_post_skip_and_longshot_guard(self):
        fair = P.consensus(self.BOOKS)["fair"]
        quotes = [{"venue": "kalshi", "outcome": "A", "bid": 0.50, "ask": 0.52},                    # cheap -> buy
                  {"venue": "kalshi", "outcome": "B", "bid": round(fair[1] - 0.06, 2), "ask": round(fair[1] + 0.01, 2)},  # post
                  {"venue": "kalshi", "outcome": "B", "bid": 0.08, "ask": 0.10},                    # longshot guard
                  {"venue": "polymarket", "outcome": "A", "bid": 0.58, "ask": 0.60}]                # no edge
        r = P.evaluate(["A", "B"], self.BOOKS, quotes, bankroll=1000)
        self.assertEqual([x["decision"] for x in r], ["buy", "post", "skip", "skip"])
        self.assertIn("longshot", r[2]["reason"])
        self.assertGreater(r[0]["edge"], 0.03)
        self.assertLessEqual(r[0]["stake"], 20.0)  # max 2% of bankroll
        self.assertGreaterEqual(r[1]["edge"], 0.02)

    def test_model_blend_and_clv(self):
        self.assertEqual(P.blend(0.5, 0.9, 0.0), 0.5)
        self.assertTrue(0.5 < P.blend(0.5, 0.9, 0.25) < 0.9)
        clv = P.grade_clv(0.52, {"pinnacle": [-170, 150], "circasports": [-168, 148]}, 0)
        self.assertTrue(clv["beat_close"])
        self.assertGreater(clv["clv"], 0)


def simulate(gate, pacer_noise, market_noise, n=6000, seed=1, informative=True):
    """True p per contract; market mid = truth + market noise; pacer = truth (+ its own noise) or pure noise."""
    rng = random.Random(seed)
    graded = []
    for i in range(n):
        truth = rng.uniform(0.2, 0.8)
        mid = min(max(truth + rng.gauss(0, market_noise), 0.18), 0.85)
        bid, ask = round(mid - 0.01, 2), round(mid + 0.01, 2)
        pacer = truth + rng.gauss(0, pacer_noise) if informative else mid + rng.gauss(0, market_noise)
        rec = gate.decide(min(max(pacer, 0.01), 0.99), bid, ask, i=i)
        graded.append(G.settle(rec, rng.random() < truth))
    return G.report(graded)


class GateTests(unittest.TestCase):
    def test_guards(self):
        g = G.EdgeGate()
        self.assertEqual(g.decide(0.9, None, 0.5)["reason"], "no two-sided quote")
        self.assertIn("gap", g.decide(0.9, 0.40, 0.50)["reason"])
        self.assertEqual(g.decide(0.9, 0.40, 0.42, quote_ts=100, state_ts=200)["reason"], "quote older than the state change")
        self.assertEqual(g.decide(0.9, 0.40, 0.42, quote_ts=100, now_ts=400)["reason"], "quote stale")
        r = g.decide(0.60, 0.08, 0.10)  # pacer loves a 10c longshot
        self.assertIn("longshot", r["reason"])

    def test_blend_pulls_toward_market(self):
        r = G.EdgeGate().decide(0.80, 0.49, 0.51)
        self.assertTrue(0.5 < r["p"] < 0.6)  # 25% pacer weight

    def test_fit_weight_measures_information(self):
        rng = random.Random(5)
        good, noise = [], []
        for _ in range(4000):
            truth = rng.uniform(0.2, 0.8)
            mid = min(max(truth + rng.gauss(0, 0.10), 0.05), 0.95)
            won = rng.random() < truth
            good.append((min(max(truth + rng.gauss(0, 0.02), 0.01), 0.99), mid, won))
            noise.append((min(max(mid + rng.gauss(0, 0.10), 0.01), 0.99), mid, won))
        self.assertGreater(G.fit_weight(good), 0.7)
        self.assertLess(G.fit_weight(noise), 0.15)
        self.assertEqual(G.fit_weight(good[:50]), 0.25)  # too few graded rows: default

    def test_informed_pacer_passes_noise_pacer_fails(self):
        good = simulate(G.EdgeGate(G.GateConfig(weight=0.8)), pacer_noise=0.02, market_noise=0.10)
        self.assertTrue(good["verdict"].startswith("edge"), good)
        self.assertGreater(good["roi"], good["placebo_roi"])
        noise = simulate(G.EdgeGate(), pacer_noise=0.0, market_noise=0.10, informative=False)
        self.assertTrue(noise["verdict"].startswith("no edge"), noise)

    def test_report_waits_for_100_bets(self):
        self.assertIn("too early", G.report([])["verdict"])


if __name__ == "__main__":
    unittest.main()


class RunPregameTests(unittest.TestCase):
    def test_books_and_kalshi_no_side_mapping(self):
        from datetime import datetime, timezone
        from unittest import mock
        from marv.edge import run_pregame as RP
        ev = {"home_team": "Atlanta Hawks", "away_team": "Brooklyn Nets", "bookmakers": [
            {"key": "pinnacle", "markets": [{"key": "h2h", "outcomes": [{"name": "Atlanta Hawks", "price": -250},
                                                                       {"name": "Brooklyn Nets", "price": 210}]}]},
            {"key": "fanduel", "markets": [{"key": "spreads", "outcomes": []}]}]}
        self.assertEqual(RP.books_for(ev), {"pinnacle": [-250, 210]})
        fake = [{"venue": "kalshi", "kind": "ml", "team": "Atlanta", "direction": "over", "bid": 0.70, "ask": 0.71,
                 "id": "k1", "title": "Atlanta wins"},
                {"venue": "kalshi", "kind": "ml", "team": "Atlanta", "direction": "not", "bid": 0.28, "ask": 0.30,
                 "id": "k2", "title": "NOT Atlanta wins"},
                {"venue": "kalshi", "kind": "spread", "team": "Atlanta", "direction": "over", "bid": 0.5, "ask": 0.52,
                 "id": "k3", "title": "spread"}]
        with mock.patch.object(RP.X, "kalshi_game", return_value=fake), mock.patch.object(RP.X, "pm_game", return_value=[]):
            q = RP.exchange_quotes("nba", "Atlanta Hawks", "Brooklyn Nets", datetime.now(timezone.utc))
        self.assertEqual([(x["ref"], x["outcome"]) for x in q], [("k1", "home"), ("k2", "away")])
