"""The decision rule: pass, block, run more, or ask a person.

It works in two steps. `decide` looks at the whole suite after every round, until
the overall change is clear. `settle` then looks at single cases, because one
broken case hardly moves an average.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from enum import StrEnum

from .stats import chance_of_direction, chance_of_drop, chance_of_more, t_critical, tail_per_look

# With fewer cases than this, one odd case can swing the result, so the gate
# may still block but never passes a change by itself.
MIN_CASES_TO_PASS = 8

# A case that drops by this much keeps running after the rest of the suite stops.
SUSPECT_DROP = 0.5

# A block can't be approved, so one or two broken cases aren't enough for it. Three
# are, if nothing got better: the chance of three coin flips all landing the same way.
MAX_LUCK_TO_BLOCK = 1 / 8

# How many cases may look broken by luck, on average, in a whole suite of the
# most erratic cases there are. Real cases are steadier, so it's far less often.
MAX_FALSE_ALARMS = 0.25


class Verdict(StrEnum):
    PASS = "pass"
    BLOCK = "block"
    REVIEW = "review"
    CONTINUE = "continue"


@dataclass(frozen=True)
class Limits:
    max_drop: float = 0.10
    confidence: float = 0.95
    min_rounds: int = 2
    max_rounds: int = 8


@dataclass(frozen=True)
class CaseScores:
    """Scores between 0 and 1 for one case, one entry per run."""

    baseline: Sequence[float]
    candidate: Sequence[float]

    @property
    def change(self) -> float:
        return _mean(self.candidate) - _mean(self.baseline)

    @property
    def is_suspect(self) -> bool:
        return self.change <= -SUSPECT_DROP

    def is_broken(self, max_luck: float) -> bool:
        runs = min(len(self.baseline), len(self.candidate))
        never_passes_now = self.change == -1
        lucky = chance_of_drop(runs, -self.change * runs) if self.is_suspect else 1.0
        return never_passes_now or lucky <= max_luck


@dataclass(frozen=True)
class BrokenRule:
    """A critical rule, and how many runs of each case broke it.

    `old_runs` and `new_runs` count the runs in which it was checked.
    """

    rule: str
    baseline: Mapping[str, int]
    candidate: Mapping[str, int]
    old_runs: int
    new_runs: int

    @property
    def old(self) -> int:
        return sum(self.baseline.values())

    @property
    def new(self) -> int:
        return sum(self.candidate.values())

    @property
    def worse_cases(self) -> tuple[str, ...]:
        return tuple(c for c, runs in self.candidate.items() if runs > self.baseline.get(c, 0))

    def __str__(self) -> str:
        return (
            f"{self.rule} (in {self.new} of {self.new_runs} runs,"
            f" was {self.old} of {self.old_runs})"
        )


@dataclass(frozen=True)
class Decision:
    verdict: Verdict
    change: float
    low: float
    high: float
    reason: str
    broken_cases: tuple[str, ...] = ()
    small_drop: bool = False


def change_range(cases: Sequence[CaseScores], limits: Limits) -> tuple[float, float, float]:
    """The average change in score, with the range it plausibly lies in.

    The question is what the change did to these cases, so the only noise is that
    runs of the same case differ. A change that fixes one case and breaks another
    did both; that isn't noise.

    The range stays valid however many rounds were run before looking, because
    each look uses the stricter level from `tail_per_look`.
    """
    count = len(cases)
    rounds = min(len(case.candidate) for case in cases)
    average = _mean([case.change for case in cases])
    if count < 2 or rounds < 2:
        return average, -1.0, 1.0
    noise, freedom = _noise([runs for case in cases for runs in (case.baseline, case.candidate)])
    # Seeing no differences is not proof that there are none. One imaginary run
    # per version that disagreed keeps the range honest when all runs agree.
    noise += 2 / rounds**2
    tail = tail_per_look(1 - limits.confidence, limits.min_rounds, limits.max_rounds)
    margin = t_critical(tail, freedom or count - 1) * math.sqrt(noise) / count
    return average, max(-1.0, average - margin), min(1.0, average + margin)


def can_pass(count: int, limits: Limits) -> bool:
    """Whether this many cases could pass if every run of both versions did."""
    flawless = CaseScores([1.0] * limits.max_rounds, [1.0] * limits.max_rounds)
    _, low, _ = change_range([flawless] * count, limits)
    return count >= MIN_CASES_TO_PASS and low > -limits.max_drop


def _noise(groups: Sequence[Sequence[float]]) -> tuple[float, float]:
    """The variance of a sum of averages, and how many degrees of freedom it has.

    The second number is Welch and Satterthwaite's. If only a few cases vary, the
    noise is itself only roughly known, and this makes the range wider for it.
    """
    parts = [(_variance(runs) / len(runs), len(runs) - 1) for runs in groups]
    total = sum(part for part, _ in parts)
    if not total:
        return 0.0, 0.0
    return total, total**2 / sum(part**2 / freedom for part, freedom in parts)


def decide(
    cases: Mapping[str, CaseScores], limits: Limits, broken_rules: Sequence[BrokenRule] = ()
) -> Decision:
    """Judge the overall change after a round of the whole suite."""
    rounds = min(len(case.candidate) for case in cases.values())
    average, low, high = change_range(list(cases.values()), limits)
    limit = f"{limits.max_drop * 100:g} points"

    def result(verdict: Verdict, reason: str, small_drop: bool = False) -> Decision:
        return Decision(verdict, average, low, high, reason, (), small_drop)

    if rule := _clearly_more_often(broken_rules, limits):
        return result(Verdict.BLOCK, _broke_clearly(rule))
    if rounds < limits.min_rounds:
        return result(Verdict.CONTINUE, "Not enough rounds yet")
    if low > -limits.max_drop:
        return result(Verdict.PASS, f"A drop of {limit} or more is ruled out", high < 0)
    if high < 0 and average <= -limits.max_drop:
        if chance_of_direction([case.change for case in cases.values()]) <= MAX_LUCK_TO_BLOCK:
            return result(Verdict.BLOCK, "The new version is clearly worse, and past the limit")
        return result(Verdict.REVIEW, "The new version is worse, but only in a few cases")
    if rounds < limits.max_rounds and len(cases) > 1:  # one case can't show anything for all
        return result(Verdict.CONTINUE, "Not clear yet")
    if high < 0:
        return result(Verdict.REVIEW, "The new version is worse, but it may be within the limit")
    return result(Verdict.REVIEW, "The runs don't settle it either way")


def suspects(
    cases: Mapping[str, CaseScores], limits: Limits, broken_rules: Sequence[BrokenRule] = ()
) -> tuple[str, ...]:
    """Cases that need more runs, to tell bad luck from something really broken."""
    if _clearly_more_often(broken_rules, limits):
        return ()
    worse = {case for rule in broken_rules if rule.new > rule.old for case in rule.worse_cases}
    return tuple(name for name, case in cases.items() if case.is_suspect or name in worse)


def settle(
    decision: Decision,
    cases: Mapping[str, CaseScores],
    limits: Limits,
    broken_rules: Sequence[BrokenRule] = (),
) -> Decision:
    """The final verdict, once every suspect case has had its extra runs."""
    if decision.verdict == Verdict.BLOCK:
        return decision
    if rule := _clearly_more_often(broken_rules, limits):
        return replace(decision, verdict=Verdict.BLOCK, reason=_broke_clearly(rule))
    max_luck = MAX_FALSE_ALARMS / len(cases)
    broken = tuple(name for name, case in cases.items() if case.is_broken(max_luck))
    # A case that already always fails can't show that anything got worse.
    useful = sum(_mean(case.baseline) > 0 for case in cases.values())
    if broken:
        doubt = f"{len(broken)} case{'s' if len(broken) > 1 else ''} got much worse"
        if decision.verdict == Verdict.PASS:
            doubt += ", although the average is within the limit"
    elif more_often := [rule for rule in broken_rules if rule.new > rule.old]:
        doubt = f"The new version broke a critical rule, which may be luck: {more_often[0]}"
    elif len(cases) < MIN_CASES_TO_PASS:
        doubt = f"Only {len(cases)} case{'s' if len(cases) > 1 else ''};"
        doubt += f" at least {MIN_CASES_TO_PASS} are needed to pass"
    elif useful < MIN_CASES_TO_PASS and decision.low <= 0:
        doubt = f"The old version only ever passes {useful} of {len(cases)} cases;"
        doubt += f" it takes at least {MIN_CASES_TO_PASS} to tell"
    else:
        return decision
    return replace(decision, verdict=Verdict.REVIEW, reason=doubt, broken_cases=broken)


def _clearly_more_often(rules: Sequence[BrokenRule], limits: Limits) -> BrokenRule | None:
    """The first rule the new version broke more often than luck explains.

    An agent that sometimes slips will slip in the new version too, so a rule
    that both versions break about equally often says nothing about the change.
    This is checked after every round, so luck gets half the usual room. All the
    rules that were broken share that, because each is another chance for luck.
    """
    for rule in rules:
        luck = chance_of_more(rule.new, rule.new_runs, rule.old, rule.old_runs)
        if luck <= (1 - limits.confidence) / 2 / len(rules):
            return rule
    return None


def _broke_clearly(rule: BrokenRule) -> str:
    return f"The new version broke a critical rule clearly more often: {rule}"


def _mean(values: Sequence[float]) -> float:
    return sum(values) / len(values)


def _variance(values: Sequence[float]) -> float:
    average = _mean(values)
    return sum((value - average) ** 2 for value in values) / (len(values) - 1)
