import random

import pytest

from weighbridge.decide import CaseScores, Limits, Verdict, decide


def suite(*groups):
    """Build cases from (how many, old scores, new scores)."""
    cases = {}
    for count, old, new in groups:
        for _ in range(count):
            cases[f"case-{len(cases)}"] = CaseScores(old, new)
    return cases


def test_never_decides_before_the_minimum_rounds():
    assert decide(suite((20, [1], [0])), Limits()).verdict == Verdict.CONTINUE


def test_identical_results_pass():
    decision = decide(suite((20, [1, 1], [1, 1])), Limits())
    assert decision.verdict == Verdict.PASS
    assert decision.low < 0 < decision.high


def test_a_big_drop_blocks():
    cases = suite((10, [1, 1], [0, 1]), (10, [1, 1], [1, 1]))
    decision = decide(cases, Limits())
    assert decision.verdict == Verdict.BLOCK
    assert decision.change == pytest.approx(-0.25)


def test_one_broken_case_is_not_hidden_by_the_average():
    cases = suite((1, [1] * 5, [0] * 5), (49, [1] * 5, [1] * 5))
    decision = decide(cases, Limits())
    assert decision.low > -0.10
    assert decision.verdict == Verdict.REVIEW
    assert decision.broken_cases == ("case-0",)


def test_a_broken_case_gets_more_rounds_before_a_person_is_asked():
    cases = suite((1, [1] * 2, [0] * 2), (99, [1] * 2, [1] * 2))
    assert decide(cases, Limits()).verdict == Verdict.CONTINUE


def test_running_out_of_rounds_asks_a_person():
    cases = suite((3, [1, 1, 1], [0, 1, 1]), (2, [0, 1, 1], [1, 1, 1]), (7, [1] * 3, [1] * 3))
    assert decide(cases, Limits(max_rounds=4)).verdict == Verdict.CONTINUE
    assert decide(cases, Limits(max_rounds=3)).verdict == Verdict.REVIEW


def test_small_suites_never_pass_by_themselves():
    decision = decide(suite((7, [1] * 9, [1] * 9)), Limits(min_rounds=9, max_rounds=9))
    assert decision.verdict == Verdict.REVIEW
    assert "Only 7 cases" in decision.reason


def test_a_new_critical_violation_blocks_at_once():
    decision = decide(suite((20, [1], [1])), Limits(), new_violations=["never: refund"])
    assert decision.verdict == Verdict.BLOCK


def test_a_single_violation_gets_more_rounds_then_goes_to_a_person():
    once = ["never: refund"]
    early = decide(suite((20, [1, 1], [1, 1])), Limits(), single_violations=once)
    assert early.verdict == Verdict.CONTINUE
    late = decide(suite((20, [1] * 5, [1] * 5)), Limits(), single_violations=once)
    assert late.verdict == Verdict.REVIEW


def test_a_violation_both_versions_share_goes_to_a_person():
    cases = suite((20, [1, 1], [1, 1]))
    assert decide(cases, Limits(), known_violations=["never: refund"]).verdict == Verdict.REVIEW


def test_a_small_confirmed_drop_passes_with_a_note():
    cases = suite((200, [1.0, 1.0], [0.97, 0.97]))
    decision = decide(cases, Limits())
    assert decision.verdict == Verdict.PASS
    assert decision.small_drop


def outcomes(drop, trials=1000, count=20, limits=Limits(), seed=1):  # noqa: B008
    """Verdict frequencies for simulated agents that average 85%."""
    rng = random.Random(seed)
    tally = dict.fromkeys(Verdict, 0)
    for _ in range(trials):
        old_rates = [rng.betavariate(3, 0.53) for _ in range(count)]
        new_rates = [rate * (1 - drop / 0.85) for rate in old_rates]
        old, new = [[] for _ in old_rates], [[] for _ in old_rates]
        verdict = Verdict.CONTINUE
        while verdict == Verdict.CONTINUE:
            for i in range(count):
                old[i].append(float(rng.random() < old_rates[i]))
                new[i].append(float(rng.random() < new_rates[i]))
            cases = {str(i): CaseScores(old[i], new[i]) for i in range(count)}
            verdict = decide(cases, limits).verdict
        tally[verdict] += 1
    return {verdict: n / trials for verdict, n in tally.items()}


@pytest.mark.parametrize("count", [10, 20, 50])
def test_an_unchanged_agent_is_rarely_blocked(count):
    assert outcomes(0, count=count)[Verdict.BLOCK] <= 0.065


@pytest.mark.parametrize("count", [10, 20, 50])
def test_a_drop_at_the_limit_rarely_passes(count):
    assert outcomes(0.10, count=count)[Verdict.PASS] <= 0.065


def test_large_drops_are_caught():
    assert outcomes(0.20)[Verdict.BLOCK] >= 0.85
