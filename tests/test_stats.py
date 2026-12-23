from statistics import NormalDist

import pytest
from scipy.stats import t

from weighbridge.stats import t_critical, tail_per_look


@pytest.mark.parametrize("df", [1, 2, 7, 19, 60, 500])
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
