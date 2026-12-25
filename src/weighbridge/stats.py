"""The small amount of statistics the gate needs, with no third-party packages.

Everything here is checked against SciPy or published tables in the test suite.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from functools import lru_cache
from itertools import pairwise
from statistics import NormalDist

_NORMAL = NormalDist()


def mean(values: Sequence[float]) -> float:
    return sum(values) / len(values)


def variance(values: Sequence[float]) -> float:
    average = mean(values)
    return sum((value - average) ** 2 for value in values) / (len(values) - 1)


def _incomplete_beta(a: float, b: float, x: float) -> float:
    """Regularised incomplete beta function, by Lentz's continued fraction."""
    if x <= 0:
        return 0.0
    if x >= 1:
        return 1.0
    if x > (a + 1) / (a + b + 2):
        return 1.0 - _incomplete_beta(b, a, 1.0 - x)
    front = math.exp(
        math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b) + a * math.log(x) + b * math.log1p(-x)
    )
    tiny = 1e-300
    c, d = 1.0, 1.0 - (a + b) * x / (a + 1)
    d = 1.0 / (d if abs(d) > tiny else tiny)
    result = d
    for m in range(1, 500):
        for step in (
            m * (b - m) * x / ((a + 2 * m - 1) * (a + 2 * m)),
            -(a + m) * (a + b + m) * x / ((a + 2 * m) * (a + 2 * m + 1)),
        ):
            d = 1.0 + step * d
            d = 1.0 / (d if abs(d) > tiny else tiny)
            c = 1.0 + step / c
            c = c if abs(c) > tiny else tiny
            result *= c * d
        if abs(c * d - 1.0) < 1e-13:
            break
    return front * result / a


def t_upper_tail(t: float, df: float) -> float:
    """P(T > t) for Student's t with `df` degrees of freedom."""
    tail = 0.5 * _incomplete_beta(df / 2, 0.5, df / (df + t * t))
    return tail if t >= 0 else 1.0 - tail


@lru_cache(maxsize=4096)
def t_critical(tail: float, df: float) -> float:
    """The t value with probability `tail` above it."""
    if not 0 < tail < 0.5:
        raise ValueError("tail must be between 0 and 0.5")
    low, high = 0.0, 1.0
    while t_upper_tail(high, df) > tail:
        high *= 2
    for _ in range(80):
        middle = (low + high) / 2
        if t_upper_tail(middle, df) > tail:
            low = middle
        else:
            high = middle
    return (low + high) / 2


def _simpson(points: int, step: float) -> list[float]:
    """Weights that turn evenly spaced heights into an area."""
    return [step * (1 if i in (0, points - 1) else 4 if i % 2 else 2) / 3 for i in range(points)]


def _crossing_probability(critical: float, rounds: Sequence[int]) -> float:
    """Chance that a no-change process ever exceeds `critical` at any look.

    Looks happen after each of `rounds`. This is the standard recursive
    integration for group sequential tests (Armitage, McPherson and Rowe, 1969).
    """
    points = 241
    floor = -8.0
    crossed = _NORMAL.cdf(-critical)
    # Density of the running sum, tracked only for paths that have not crossed.
    scale = math.sqrt(rounds[0])
    edges = (floor * scale, critical * scale)
    step = (edges[1] - edges[0]) / (points - 1)
    grid = [edges[0] + i * step for i in range(points)]
    density = [
        math.exp(-x * x / (2 * rounds[0])) / math.sqrt(2 * math.pi * rounds[0]) for x in grid
    ]
    weights = _simpson(points, step)
    for previous, current in pairwise(rounds):
        gained = current - previous
        sd = math.sqrt(gained)
        bound = critical * math.sqrt(current)
        mass = [w * f for w, f in zip(weights, density, strict=True)]
        crossed += sum(m * _NORMAL.cdf((x - bound) / sd) for m, x in zip(mass, grid, strict=True))
        low = floor * math.sqrt(current)
        step = (bound - low) / (points - 1)
        new_grid = [low + i * step for i in range(points)]
        norm = 1 / (sd * math.sqrt(2 * math.pi))
        density = [
            norm
            * sum(
                m * math.exp(-((y - x) ** 2) / (2 * gained))
                for m, x in zip(mass, grid, strict=True)
                if abs(y - x) < 7 * sd
            )
            for y in new_grid
        ]
        grid = new_grid
        weights = _simpson(points, step)
    return crossed


@lru_cache(maxsize=256)
def tail_per_look(alpha: float, first_round: int, last_round: int) -> float:
    """How strict each look must be so that all looks together stay within `alpha`.

    Checking after every round gives luck several chances to look like a real
    change, so each single check has to be stricter than `alpha`.
    """
    if first_round >= last_round:
        return alpha
    rounds = range(first_round, last_round + 1)
    low, high = _NORMAL.inv_cdf(1 - alpha), _NORMAL.inv_cdf(1 - alpha / len(rounds))
    for _ in range(22):
        middle = (low + high) / 2
        if _crossing_probability(middle, rounds) > alpha:
            low = middle
        else:
            high = middle
    return 1 - _NORMAL.cdf(high)


def chance_of_more(new: int, new_runs: int, old: int, old_runs: int) -> float:
    """How often at least `new` of `new + old` mishaps would land in the new runs by luck.

    This is Fisher's exact test.
    """
    mishaps = new + old
    ways = sum(
        math.comb(new_runs, k) * math.comb(old_runs, mishaps - k) for k in range(new, mishaps + 1)
    )
    return ways / math.comb(new_runs + old_runs, mishaps)


def chance_of_direction(changes: Sequence[float]) -> float:
    """How often the sum would be this low if each change were as likely to go the other way.

    This is a paired permutation test. It needs no assumption about how changes are
    distributed. Changes count in whole hundredths, which keeps the exact sum quick.
    """
    moved = [step for change in changes if (step := round(change * 100))]
    if len(moved) > 30:
        # By now the sum is very nearly normal.
        return _NORMAL.cdf(sum(moved) / math.sqrt(sum(step * step for step in moved)))
    chances = {0: 1.0}
    for step in moved:
        spread: dict[int, float] = {}
        for total, chance in chances.items():
            for end in (total + step, total - step):
                spread[end] = spread.get(end, 0.0) + chance / 2
        chances = spread
    return math.fsum(chance for total, chance in chances.items() if total <= sum(moved))


def chance_of_drop(runs: int, drop: float) -> float:
    """How often a case would lose at least `drop` passes in `runs` runs by luck alone.

    This is for the most erratic case there is, one that passes half the time in
    both versions, so for any real case the chance is lower.
    """
    lost = math.floor(drop + 1e-9)
    ways = sum(math.comb(2 * runs, k) for k in range(runs + lost, 2 * runs + 1))
    return float(ways / 4**runs)
