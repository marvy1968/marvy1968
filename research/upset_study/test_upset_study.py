"""python3 -m unittest test_upset_study -v   (synthetic data)"""
import unittest
import numpy as np
import pandas as pd
import upset_study as us


def synth(n=4000, seed=1, bias_group=None):
    rng = np.random.default_rng(seed)
    q = rng.uniform(0.07, 0.47, n)                 # no-vig dog win prob
    fav = 1 - q
    vig = 1.045
    def ml(p):
        p = p * vig
        return np.where(p >= 0.5, -100 * p / (1 - p), 100 * (1 - p) / p)
    d = pd.DataFrame({"season": rng.choice([2022, 2023, 2024, 2025, 2026], n), "date": "2024-01-01", "has_price": 1,
                      "dog": "D", "fav": "F", "dog_ml": ml(q), "fav_ml": ml(fav), "dog_spread": rng.uniform(1, 25, n),
                      "dog_is_home": rng.integers(0, 2, n), "dog_site": rng.choice(["home", "away", "neutral"], n),
                      "month_group": rng.choice(["Aug/Sep", "Oct", "Nov", "Dec+"], n), "conf_game": rng.integers(0, 2, n),
                      "total": rng.uniform(40, 70, n)})
    p_true = q.copy()
    if bias_group is not None:
        p_true[bias_group(d)] = np.clip(p_true[bias_group(d)] + 0.10, 0, 1)
    d["upset"] = (rng.uniform(size=n) < p_true).astype(float)
    for c in ("home_last3", "away_last3", "home_rest_days", "away_rest_days", "home_prev_opp_top10", "away_prev_opp_top10", "pred_margin_home"):
        d[c] = rng.normal(0, 8, n) if "rest" not in c and "top10" not in c else (rng.integers(5, 15, n) if "rest" in c else rng.integers(0, 2, n))
    return d


class T(unittest.TestCase):
    def test_implied_probability(self):
        self.assertAlmostEqual(float(us.ip(-200)), 2 / 3, places=6)
        self.assertAlmostEqual(float(us.ip(200)), 1 / 3, places=6)
        self.assertAlmostEqual(float(us.ip(100)), 0.5, places=6)

    def test_no_vig_probabilities_sum_to_one_and_profit_math(self):
        p = us.prepare(synth(200))
        a, b = us.ip(p["dog_ml"]), us.ip(p["fav_ml"])
        self.assertTrue(((a + b) > 1.0).all())                          # vig present
        self.assertTrue(np.allclose(p["q"], a / (a + b)))
        self.assertTrue(np.allclose(p.loc[p.win == 1, "profit"], p.loc[p.win == 1, "dog_ml"] / 100))
        self.assertTrue((p.loc[p.win == 0, "profit"] == -1).all())

    def test_calibrated_market_shows_no_pattern_after_holm(self):
        hits = 0
        for seed in range(4):
            t = us.run(synth(5000, seed))
            hits += int((t["p_holm"] < 0.05).sum())
        self.assertLessEqual(hits, 1)                                   # nothing real to find

    def test_planted_edge_is_found(self):
        d = synth(8000, 3, bias_group=lambda x: (x["month_group"] == "Dec+") & (x["dog_site"] == "neutral"))
        t = us.run(d).set_index("group")
        r = t.loc["Dec+ neutral-site dog (bowl-type)"]
        self.assertGreater(r["gap"], 0.05); self.assertGreater(r["z"], 3.0); self.assertGreater(r["roi"], 0)

    def test_holm_adjusted_p_never_below_raw(self):
        t = us.run(synth(3000, 5)).dropna(subset=["p_holm"])
        self.assertTrue((t["p_holm"] >= t["p"] - 1e-12).all())

    def test_report_renders(self):
        t = us.run(synth(1500, 9)); self.assertIn("groups tested", us.fmt(t))


if __name__ == "__main__":
    unittest.main()
