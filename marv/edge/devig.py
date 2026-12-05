"""Remove the bookmaker margin (vig) from a set of prices for mutually exclusive outcomes.

Methods (all return probabilities that sum to 1):
  multiplicative  p = q / sum(q)                      the simple "equal margin" normalisation; tends to over-rate longshots
  additive        p = q - (sum(q) - 1) / n            equal absolute margin per outcome
  power           p = q ^ k, k chosen so sum = 1      margin weighted toward longshots (odds-ratio family); default
  shin            Shin (1993) insider model, z solved so sum = 1; also margin weighted toward longshots
q = the raw implied probabilities (1 / decimal odds). Power and Shin account for the favourite-longshot pattern in how
books spread their margin, which the multiplicative method ignores.
"""

from __future__ import annotations

import math


def american_to_decimal(a: float) -> float:
    a = float(a)
    if a >= 100:
        return 1 + a / 100
    if a <= -100:
        return 1 + 100 / -a
    raise ValueError(f"not an American price: {a}")


def to_implied(price: float, fmt: str = "auto") -> float:
    """Raw implied probability from American (+150 / -120), decimal (2.5) or probability (0.4) prices."""
    p = float(price)
    if fmt == "prob" or (fmt == "auto" and 0 < p < 1):
        return p
    if fmt == "decimal" or (fmt == "auto" and 1 < p < 100 and abs(p) < 100):
        return 1 / p
    return 1 / american_to_decimal(p)


def _bisect(f, lo: float, hi: float, tol: float = 1e-12, it: int = 200) -> float:
    flo = f(lo)
    for _ in range(it):
        mid = (lo + hi) / 2
        fm = f(mid)
        if abs(fm) < tol or hi - lo < tol:
            return mid
        if (fm > 0) == (flo > 0):
            lo, flo = mid, fm
        else:
            hi = mid
    return (lo + hi) / 2


def multiplicative(q: list[float]) -> list[float]:
    s = sum(q)
    return [x / s for x in q]


def additive(q: list[float]) -> list[float]:
    m = (sum(q) - 1) / len(q)
    p = [max(x - m, 1e-9) for x in q]
    return multiplicative(p)


def power(q: list[float]) -> list[float]:
    if abs(sum(q) - 1) < 1e-12:
        return list(q)
    k = _bisect(lambda k: sum(x ** k for x in q) - 1, 0.01, 20.0)
    return multiplicative([x ** k for x in q])  # final renormalise removes bisection residue


def shin(q: list[float]) -> list[float]:
    s = sum(q)
    if abs(s - 1) < 1e-12:
        return list(q)

    def probs(z):
        return [(math.sqrt(z * z + 4 * (1 - z) * x * x / s) - z) / (2 * (1 - z)) for x in q]

    z = _bisect(lambda z: sum(probs(z)) - 1, 0.0, 0.5)
    return multiplicative(probs(z))


METHODS = {"multiplicative": multiplicative, "additive": additive, "power": power, "shin": shin}


def devig(prices: list[float], method: str = "power", fmt: str = "auto") -> list[float]:
    """Fair probabilities for mutually exclusive outcomes from one book's prices (all outcomes of the market)."""
    q = [to_implied(p, fmt) for p in prices]
    if any(x <= 0 or x >= 1 for x in q):
        raise ValueError(f"bad prices {prices}")
    return METHODS[method](q)
