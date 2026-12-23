"""The decision rule: pass, block, run more, or ask a person."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum

from .stats import t_critical, tail_per_look

# With fewer cases than this, one odd case can swing the result, so the gate
# may still block but never passes a change by itself.
MIN_CASES_TO_PASS = 8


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
    max_rounds: int = 5


@dataclass(frozen=True)
class CaseScores:
    """Scores between 0 and 1 for one case, one entry per run."""

    baseline: Sequence[float]
    candidate: Sequence[float]

    @property
    def change(self) -> float:
        return _mean(self.candidate) - _mean(self.baseline)

    @property
    def looks_broken(self) -> bool:
        """Always worked before, never works now."""
        return (
            min(len(self.baseline), len(self.candidate)) >= 2
            and min(self.baseline) == 1.0
            and max(self.candidate) == 0.0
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


def _mean(values: Sequence[float]) -> float:
    return sum(values) / len(values)


def change_range(cases: Sequence[CaseScores], limits: Limits) -> tuple[float, float, float]:
    """The average change in score, with the range it plausibly lies in.

    The range stays valid however many rounds were run before looking, because
    each look uses the stricter level from `tail_per_look`.
    """
    changes = [case.change for case in cases]
    count = len(changes)
    average = _mean(changes)
    if count < 2:
        return average, -1.0, 1.0
    rounds = min(min(len(c.baseline), len(c.candidate)) for c in cases)
    variance = sum((c - average) ** 2 for c in changes) / (count - 1)
    # Seeing no differences is not proof that there are none. Adding one
    # imaginary run that disagreed keeps the range honest when all runs agree.
    error = math.sqrt(variance / count + 1 / (count * rounds) ** 2)
    first = min(limits.min_rounds, limits.max_rounds)
    tail = tail_per_look(1 - limits.confidence, first, limits.max_rounds)
    margin = t_critical(tail, count - 1) * error
    return average, max(-1.0, average - margin), min(1.0, average + margin)


def decide(
    cases: Mapping[str, CaseScores],
    limits: Limits,
    *,
    new_violations: Sequence[str] = (),
    single_violations: Sequence[str] = (),
    known_violations: Sequence[str] = (),
) -> Decision:
    """Decide after a finished round.

    `new_violations` are critical rules only the new version broke, in two or more runs.
    `single_violations` are the same, but seen in just one run. That can be bad luck.
    `known_violations` are critical rules both versions broke.
    """
    rounds = min(min(len(c.baseline), len(c.candidate)) for c in cases.values())
    average, low, high = change_range(list(cases.values()), limits)
    broken = tuple(name for name, case in cases.items() if case.looks_broken)

    def result(verdict: Verdict, reason: str, small_drop: bool = False) -> Decision:
        return Decision(verdict, average, low, high, reason, broken, small_drop)

    if new_violations:
        return result(Verdict.BLOCK, f"The new version broke a critical rule: {new_violations[0]}")
    if rounds < limits.min_rounds:
        return result(Verdict.CONTINUE, "Not enough rounds yet")

    out_of_rounds = rounds >= limits.max_rounds
    limit = f"{limits.max_drop * 100:g}"
    doubt = None
    if broken:
        doubt = f"{_count(broken, 'case')} always passed before and never passes now"
    elif single_violations:
        doubt = f"The new version broke a critical rule in one run: {single_violations[0]}"
    elif known_violations:
        doubt = f"Both versions broke a critical rule: {known_violations[0]}"

    if low > -limits.max_drop:
        if doubt is None and len(cases) < MIN_CASES_TO_PASS:
            doubt = f"Only {len(cases)} cases; at least {MIN_CASES_TO_PASS} are needed to pass"
        if doubt is None:
            return result(
                Verdict.PASS, f"A drop of {limit} points or more is ruled out", small_drop=high < 0
            )
        if (broken or single_violations) and not out_of_rounds:
            return result(Verdict.CONTINUE, doubt)
        return result(Verdict.REVIEW, doubt)
    if high < 0:
        return result(
            Verdict.BLOCK, f"The new version is worse, and the drop could be over {limit} points"
        )
    if out_of_rounds:
        return result(Verdict.REVIEW, doubt or "The runs don't settle it either way")
    return result(Verdict.CONTINUE, "Not clear yet")


def _count(items: Sequence[str], noun: str) -> str:
    return f"{len(items)} {noun}{'' if len(items) == 1 else 's'}"
