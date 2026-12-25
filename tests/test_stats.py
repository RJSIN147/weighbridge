from itertools import product
from statistics import NormalDist

import pytest
from scipy.stats import fisher_exact, permutation_test, t

from weighbridge.stats import (
    chance_of_direction,
    chance_of_drop,
    chance_of_more,
    t_critical,
    tail_per_look,
)


@pytest.mark.parametrize("df", [1, 2.5, 7, 19, 60.3, 500])
@pytest.mark.parametrize("tail", [0.001, 0.02, 0.05, 0.3])
def test_t_critical_matches_scipy(tail, df):
    assert t_critical(tail, df) == pytest.approx(t.isf(tail, df), rel=1e-8)


# Pocock constants for a two-sided 10% test, Jennison and Turnbull (2000), table 2.1.
@pytest.mark.parametrize(("looks", "constant"), [(2, 1.875), (3, 1.992), (4, 2.067), (5, 2.122)])
def test_tail_per_look_matches_published_constants(looks, constant):
    critical = NormalDist().inv_cdf(1 - tail_per_look(0.05, 1, looks))
    assert critical == pytest.approx(constant, abs=0.002)


def test_a_single_look_needs_no_correction():
    assert tail_per_look(0.05, 3, 3) == 0.05


def test_chance_of_drop_matches_counting_every_outcome():
    """Every way two sets of 4 coin flips can fall."""
    flips = list(product([0, 1], repeat=4))
    for drop in range(1, 5):
        ways = sum(sum(old) - sum(new) >= drop for old in flips for new in flips)
        assert chance_of_drop(4, drop) == pytest.approx(ways / 4**4)


@pytest.mark.parametrize(
    "changes",
    [
        [-1, -1, -1],
        [-1, -1, -1, 0, 0.25, -0.25, 0.5],
        [-0.37, 0.12, -0.05, -0.6, 0.31, -0.22, -0.4, 0.08],
        [0.5, 0.25],
    ],
)
def test_chance_of_direction_matches_scipy(changes):
    exact = permutation_test(
        (changes,), sum, permutation_type="samples", alternative="less", n_resamples=2**12
    )
    assert chance_of_direction(changes) == pytest.approx(exact.pvalue)


def test_chance_of_direction_in_plain_numbers():
    assert chance_of_direction([-1, -1, -1]) == 1 / 8
    assert chance_of_direction([-1, -1]) == 1 / 4
    assert chance_of_direction([0, 0]) == chance_of_direction([]) == 1


def test_many_changes_use_an_approximation_that_agrees_with_the_exact_sum():
    changes = [-0.5, 0.25, -0.25, 0.125, -1, 0.5] * 5
    exact = chance_of_direction(changes)
    assert chance_of_direction([*changes, 0.01]) == pytest.approx(exact, abs=0.015)


@pytest.mark.parametrize("runs", [(5, 5), (40, 40), (7, 12)])
def test_chance_of_more_matches_scipy(runs):
    new_runs, old_runs = runs
    for new, old in product(range(6), repeat=2):
        table = [[new, new_runs - new], [old, old_runs - old]]
        exact = fisher_exact(table, alternative="greater").pvalue
        assert chance_of_more(new, new_runs, old, old_runs) == pytest.approx(exact)


def test_chance_of_more_in_plain_numbers():
    assert chance_of_more(4, 4, 0, 4) == 1 / 70
    assert chance_of_more(0, 4, 0, 4) == chance_of_more(0, 4, 3, 4) == 1
