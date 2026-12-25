import math

import pytest
from simulate import breaks, erratic, flawless, flips, outcomes, steady, unchanged, worse_by

from weighbridge.decide import (
    BrokenRule,
    CaseScores,
    Limits,
    Verdict,
    decide,
    settle,
    suspects,
)


def suite(*groups):
    """Build cases from (how many, old scores, new scores)."""
    cases = {}
    for count, old, new in groups:
        for _ in range(count):
            cases[f"case-{len(cases)}"] = CaseScores(old, new)
    return cases


def final(cases, rules=(), limits=Limits()):  # noqa: B008
    return settle(decide(cases, limits, rules), cases, limits, rules)


def test_never_decides_before_the_minimum_rounds():
    assert decide(suite((20, [1], [0])), Limits()).verdict == Verdict.CONTINUE


def test_identical_results_pass():
    decision = final(suite((20, [1, 1], [1, 1])))
    assert decision.verdict == Verdict.PASS
    assert decision.low < 0 < decision.high


def test_a_big_drop_blocks():
    decision = decide(suite((10, [1, 1], [0, 0]), (10, [1, 1], [1, 1])), Limits())
    assert decision.verdict == Verdict.BLOCK
    assert decision.change == pytest.approx(-0.5)


def test_cases_that_change_in_both_directions_are_not_noise():
    """Four cases broke and three got fixed. That is one case worse, seen clearly."""
    cases = suite((4, [1] * 4, [0] * 4), (3, [0] * 4, [1] * 4), (13, [1] * 4, [1] * 4))
    decision = decide(cases, Limits())
    assert decision.change == pytest.approx(-0.05)
    assert decision.high - decision.low < 0.10


def test_a_drop_that_may_be_within_the_limit_is_for_a_person():
    cases = suite((4, [1] * 8, [0, 0, 0] + [1] * 5), (16, [1] * 8, [1] * 8))
    early = decide(cases, Limits(max_drop=0.08, max_rounds=9))
    assert -0.08 < early.change < early.high < 0
    assert early.verdict == Verdict.CONTINUE
    late = decide(cases, Limits(max_drop=0.08, max_rounds=8))
    assert late.verdict == Verdict.REVIEW
    assert "may be within the limit" in late.reason
    assert decide(cases, Limits(max_drop=0.07, max_rounds=8)).verdict == Verdict.BLOCK


def test_it_takes_more_than_two_broken_cases_to_block():
    """A block can't be approved, so a person should see the borderline ones."""
    for broken, verdict in ((1, "review"), (2, "review"), (3, "block")):
        cases = suite((broken, [1] * 4, [0] * 4), (10 - broken, [1] * 4, [1] * 4))
        assert decide(cases, Limits()).verdict == verdict
        assert final(cases).verdict == verdict


def test_one_broken_case_is_not_hidden_by_the_average():
    cases = suite((1, [1] * 5, [0] * 5), (49, [1] * 5, [1] * 5))
    overall = decide(cases, Limits())
    assert overall.verdict == Verdict.PASS
    assert suspects(cases, Limits()) == ("case-0",)
    decision = settle(overall, cases, Limits())
    assert decision.verdict == Verdict.REVIEW
    assert decision.broken_cases == ("case-0",)


def test_a_case_that_nearly_always_fails_now_counts_as_broken():
    cases = suite((1, [1] * 8, [0] * 7 + [1]), (49, [1] * 8, [1] * 8))
    assert final(cases).broken_cases == ("case-0",)


def test_a_case_that_was_never_reliable_is_not_called_broken():
    cases = suite((1, [1, 0, 1, 1, 0, 1], [0, 0, 1, 0, 0, 0]), (49, [1] * 6, [1] * 6))
    assert suspects(cases, Limits()) == ("case-0",)
    assert final(cases).verdict == Verdict.PASS


def test_more_cases_need_stronger_proof_that_one_is_broken():
    """With more cases, one of them having bad luck is less surprising."""
    odd = (1, [1] * 8, [0] * 5 + [1] * 3)
    assert final(suite(odd, (11, [1] * 8, [1] * 8))).broken_cases
    assert not final(suite(odd, (99, [1] * 8, [1] * 8))).broken_cases


def test_running_out_of_rounds_asks_a_person():
    cases = suite((2, [1, 1, 1], [0, 1, 1]), (2, [0, 1, 1], [1, 1, 1]), (6, [1] * 3, [1] * 3))
    assert decide(cases, Limits(max_rounds=4)).verdict == Verdict.CONTINUE
    assert decide(cases, Limits(max_rounds=3)).verdict == Verdict.REVIEW


def test_small_suites_never_pass_by_themselves():
    decision = final(suite((7, [1] * 9, [1] * 9)), limits=Limits(max_rounds=9))
    assert decision.verdict == Verdict.REVIEW
    assert "Only 7 cases" in decision.reason


def test_a_single_case_does_not_run_on_for_nothing():
    """However many rounds it gets, it can't show anything about the whole agent."""
    assert decide(suite((1, [1], [1])), Limits()).verdict == Verdict.CONTINUE
    assert decide(suite((1, [1, 1], [1, 0])), Limits()).verdict == Verdict.REVIEW


def test_cases_that_always_fail_do_not_count_towards_a_pass():
    cases = suite((7, [1] * 4, [1] * 4), (13, [0] * 4, [0] * 4))
    decision = final(cases)
    assert decision.verdict == Verdict.REVIEW
    assert "only ever passes 7 of 20 cases" in decision.reason


def test_a_clear_improvement_passes_however_bad_the_old_version_was():
    cases = suite((9, [0] * 4, [1] * 4), (3, [1] * 4, [1] * 4))
    assert final(cases).verdict == Verdict.PASS
    # But not if it also broke one of the few cases that used to work.
    cases = suite((9, [0] * 4, [1] * 4), (2, [1] * 4, [1] * 4), (1, [1] * 4, [0] * 4))
    assert final(cases).verdict == Verdict.REVIEW


def broke(old, new, runs=40):
    """`old` and `new` say how many runs of case-0, case-1… broke the rule."""
    return [
        BrokenRule(
            "never call refund",
            {f"case-{i}": count for i, count in enumerate(old)},
            {f"case-{i}": count for i, count in enumerate(new)},
            runs,
            runs,
        )
    ]


def test_a_rule_broken_all_over_the_suite_blocks_at_once():
    decision = decide(suite((20, [1], [1])), Limits(), broke([0] * 6, [1] * 6))
    assert decision.verdict == Verdict.BLOCK
    assert "never call refund (in 6 of 40 runs, was 0 of 40)" in decision.reason


def test_a_rule_broken_a_few_times_gets_a_closer_look_then_goes_to_a_person():
    cases = suite((20, [1, 1], [1, 1]))
    rules = broke([0, 0], [1, 1])
    assert decide(cases, Limits(), rules).verdict == Verdict.PASS
    assert suspects(cases, Limits(), rules) == ("case-0", "case-1")
    assert final(cases, rules).verdict == Verdict.REVIEW
    assert final(cases, broke([0, 0], [3, 3])).verdict == Verdict.BLOCK


def test_a_rule_about_one_case_blocks_once_that_case_breaks_it_every_time():
    cases = suite((1, [1] * 4, [0] * 4), (19, [1] * 4, [1] * 4))
    assert decide(cases, Limits(), broke([0], [4], runs=4)).verdict == Verdict.BLOCK
    assert final(cases, broke([0], [3], runs=3)).verdict == Verdict.REVIEW
    assert final(cases, broke([2], [4], runs=4)).verdict == Verdict.REVIEW


def test_more_broken_rules_need_stronger_proof_that_one_is_broken_more():
    cases = suite((20, [1] * 4, [1] * 4))
    clear, even = broke([0], [4], runs=4), broke([1], [1], runs=4)
    assert decide(cases, Limits(), clear).verdict == Verdict.BLOCK
    assert final(cases, clear + even * 4).verdict == Verdict.REVIEW


def test_a_rule_both_versions_break_equally_often_does_not_count_against_the_change():
    cases = suite((20, [1, 1], [1, 1]))
    assert suspects(cases, Limits(), broke([2, 0], [1, 1])) == ()
    assert final(cases, broke([2, 0], [1, 1])).verdict == Verdict.PASS


def test_a_small_confirmed_drop_passes_with_a_note():
    decision = final(suite((200, [1.0, 1.0], [0.97, 0.97])))
    assert decision.verdict == Verdict.PASS
    assert decision.small_drop


# The rest plays the whole rule, many times, against agents whose real quality is known.


def rarely(rate, trials=600):
    """The promise is 5%. Counting a limited number of trials adds a little noise of its own."""
    return rate <= 0.05 + 3 * math.sqrt(0.05 * 0.95 / trials)


def test_an_unchanged_agent_usually_passes():
    assert outcomes(steady, 20, unchanged)[Verdict.PASS] >= 0.9
    assert outcomes(steady, 50, unchanged, trials=300)[Verdict.PASS] >= 0.95


@pytest.mark.parametrize("agent", [steady, erratic])
@pytest.mark.parametrize("count", [10, 20, 50])
def test_an_unchanged_agent_is_rarely_blocked(agent, count):
    assert rarely(outcomes(agent, count, unchanged)[Verdict.BLOCK])


@pytest.mark.parametrize("agent", [steady, erratic])
@pytest.mark.parametrize("count", [10, 20, 50])
def test_a_drop_at_the_limit_rarely_passes(agent, count):
    assert rarely(outcomes(agent, count, worse_by(0.10))[Verdict.PASS])


@pytest.mark.parametrize("count", [10, 20])
def test_an_agent_that_never_failed_gets_no_free_pass(count):
    """With no failures in the first rounds, it looks as if nothing could be wrong."""
    result = outcomes(flawless, count, worse_by(0.10), trials=2000)
    assert rarely(result[Verdict.PASS], trials=2000)


@pytest.mark.parametrize("agent", [steady, erratic])
def test_large_drops_are_caught(agent):
    assert outcomes(agent, 20, worse_by(0.20))[Verdict.BLOCK] >= 0.95


@pytest.mark.parametrize("count", [10, 20, 50])
def test_a_broken_case_never_passes(count):
    assert outcomes(steady, count, breaks(1), trials=300)[Verdict.PASS] == 0


def test_a_few_broken_cases_are_usually_blocked_and_never_pass():
    result = outcomes(steady, 20, breaks(3))
    assert result[Verdict.BLOCK] >= 0.85
    assert result[Verdict.PASS] == 0


@pytest.mark.parametrize("count", [10, 20, 50])
def test_a_change_that_flips_cases_both_ways_is_rarely_blocked(count):
    """It is really different on these cases, but not worse in general."""
    assert rarely(outcomes(flawless, count, flips(0.10))[Verdict.BLOCK])


def slips(rng, count):
    """Two cases go wrong now and then, in both versions."""
    return [0.75, 0.75] + [1.0] * (count - 2)


def slips_often(rng, count):
    return [0.6] * 10 + [1.0] * (count - 10)


@pytest.mark.parametrize("critical", ["one", "each"])
@pytest.mark.parametrize("agent", [slips, slips_often])
def test_an_agent_that_sometimes_breaks_critical_rules_is_not_blocked_for_it(agent, critical):
    assert rarely(outcomes(agent, 16, unchanged, critical=critical)[Verdict.BLOCK])


def test_an_agent_that_seldom_breaks_a_critical_rule_can_still_pass():
    assert outcomes(slips, 16, unchanged, critical="one")[Verdict.PASS] >= 0.7


@pytest.mark.parametrize("critical", ["one", "each"])
def test_a_case_that_now_always_breaks_a_critical_rule_is_blocked(critical):
    assert outcomes(flawless, 50, breaks(1), trials=100)[Verdict.REVIEW] == 1
    assert outcomes(flawless, 50, breaks(1), trials=100, critical=critical)[Verdict.BLOCK] == 1


def test_a_few_rounds_are_enough_to_block_for_a_rule_about_one_case():
    result = outcomes(
        flawless, 16, breaks(1), trials=100, critical="each", limits=Limits(max_rounds=5)
    )
    assert result[Verdict.BLOCK] == 1
