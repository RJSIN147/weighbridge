"""Turn an outcome into what a person needs to see."""

from __future__ import annotations

import os
from collections.abc import Callable, Collection, Sequence
from typing import Literal

from pydantic import BaseModel

from .budget import Paused
from .checks import Check
from .config import Suite
from .decide import Verdict
from .matching import as_text
from .protocol import Action
from .redact import redact_all
from .runner import SIDES, Collected, Outcome, ScoredRun, Side, Tried, comparison_id
from .stats import mean, variance
from .versions import Version

ReportVerdict = Literal["pass", "block", "review", "paused", "unchanged", "first"]
# With a scorer, a run can get any score. When one run is all there is, this much is a pass.
PASSED_FROM = 0.5
SKIPPED: dict[ReportVerdict, str] = {
    "unchanged": "The agent's files, command and settings are the same in both versions",
    "first": "There is no old version to compare with. Comparisons start with the next change",
}


class RunView(BaseModel):
    """One run, as shown next to another."""

    status: str
    score: float
    reason: str
    output: str
    actions: list[Action]
    failed: list[Check]


class CaseChange(BaseModel):
    id: str
    input: str
    baseline_scores: list[float]
    candidate_scores: list[float]
    broken: bool
    broke_rule: bool = False
    # The old version's best run and the new version's worst one.
    baseline: RunView
    candidate: RunView

    @property
    def change(self) -> float:
        return mean(self.candidate_scores) - mean(self.baseline_scores)


class FailedCase(BaseModel):
    id: str
    input: str
    run: RunView


class ToolChange(BaseModel):
    """How many runs called a tool at least once."""

    tool: str
    baseline_runs: int
    candidate_runs: int


class RuleChange(BaseModel):
    """How many of the runs it was checked in broke a critical rule.

    `cases` are those where the new version did so more often.
    """

    rule: str
    baseline_runs: int
    baseline_checked: int = 0
    candidate_runs: int
    candidate_checked: int = 0
    cases: list[str]


class SideTotals(BaseModel):
    label: str
    runs: int
    score: float
    crashes: int
    tokens: float
    cost_usd: float
    seconds: float


class Report(BaseModel):
    id: str
    verdict: ReportVerdict
    reason: str
    baseline: SideTotals
    candidate: SideTotals
    candidate_commit: str | None = None
    cases: int
    rounds: int
    max_rounds: int
    max_drop: float
    change: float | None = None
    low: float | None = None
    high: float | None = None
    small_drop: bool = False
    worse: list[CaseChange] = []
    better: list[str] = []
    # Cases that neither version ever passed, so they can't show a drop.
    hopeless: list[str] = []
    # Why the scores don't settle it: cases in which runs of the same version disagree.
    unsteady: list[str] = []
    # What the only version failed, when there is no old one to compare with.
    failing: list[FailedCase] = []
    tools: list[ToolChange] = []
    broken_rules: list[RuleChange] = []
    grading_edited: bool = False
    # Why the old version's cases and limits couldn't be used, so that the new ones were.
    old_files_problem: str = ""
    # Files that changed although the agent, going by `agent.paths`, did not.
    unwatched: list[str] = []
    unchecked_tools: list[str] = []
    # Runs beyond the whole rounds, for cases that needed a closer look.
    extra_runs: int = 0
    rechecked: list[str] = []
    fresh_runs: int = 0
    resume_at: float | None = None


def build_report(suite: Suite, baseline: Version, candidate: Version, outcome: Outcome) -> Report:
    decision = outcome.decision
    rounds = outcome.rounds
    verdict: ReportVerdict
    if outcome.paused is not None:
        verdict, reason = "paused", outcome.paused.reason
    else:
        assert decision is not None
        verdict, reason = _final(decision.verdict), decision.reason
    broken = decision.broken_cases if decision else ()
    # Extra runs of a few cases would tilt an average, so those use whole rounds only.
    whole: Collected = {
        case_id: {side: items[:rounds] for side, items in sides.items()}
        for case_id, sides in outcome.runs.items()
    }
    extra = {
        case_id: sum(len(items) - rounds for items in sides.values())
        for case_id, sides in outcome.runs.items()
    }
    broke_rules = {name for rule in outcome.broken_rules for name in rule.worse_cases}
    changes = _case_changes(suite, outcome.runs, broken, broke_rules) if rounds else []
    report = Report(
        id=comparison_id(baseline, candidate, suite, outcome.runs),
        verdict=verdict,
        reason=reason,
        baseline=_totals(baseline, "baseline", whole),
        candidate=_totals(candidate, "candidate", whole),
        candidate_commit=candidate.commit,
        cases=len(suite.cases),
        rounds=rounds,
        max_rounds=suite.config.limits.max_rounds,
        max_drop=suite.config.limits.max_drop,
        change=decision.change if decision else None,
        low=decision.low if decision else None,
        high=decision.high if decision else None,
        small_drop=decision.small_drop if decision else False,
        worse=sorted(
            (c for c in changes if c.change < 0 or c.broke_rule),
            key=lambda c: (not c.broke_rule, not c.broken, c.change),
        ),
        better=[c.id for c in changes if c.change > 0 and not c.broke_rule],
        hopeless=[c.id for c in changes if not any(c.baseline_scores + c.candidate_scores)],
        unsteady=_unsteady(changes) if decision and decision.unclear else [],
        tools=_tool_changes(whole),
        broken_rules=[
            RuleChange(
                rule=item.rule,
                baseline_runs=item.old,
                baseline_checked=item.old_runs,
                candidate_runs=item.new,
                candidate_checked=item.new_runs,
                cases=list(item.worse_cases),
            )
            for item in outcome.broken_rules
        ],
        unchecked_tools=_unchecked_tools(suite, whole),
        extra_runs=sum(extra.values()),
        rechecked=[case_id for case_id, count in extra.items() if count],
        fresh_runs=outcome.fresh_runs,
        resume_at=outcome.paused.resume_at if outcome.paused else None,
    )
    return _redacted(report)


def skipped_report(
    verdict: ReportVerdict,
    suite: Suite,
    baseline: Version,
    candidate: Version,
    *,
    tried: Tried | None = None,
    paused: Paused | None = None,
    unwatched: Sequence[str] = (),
) -> Report:
    """A report for when there is nothing to compare.

    A first version passes if all its cases do. Otherwise a person looks at what failed:
    the old version may only be missing because the agent moved to another folder.
    """
    tried = tried or Tried()
    failing = failed_cases(suite, tried)
    reason = paused.reason if paused else SKIPPED[verdict]
    if verdict == "first" and failing:
        verdict = "review"
        reason = (
            "There is no old version to compare with,"
            f" and {len(failing)} of {len(suite.cases)} cases failed"
        )
    runs: Collected = {
        case_id: {"baseline": [], "candidate": [item]} for case_id, item in tried.runs.items()
    }
    report = Report(
        id=comparison_id(baseline, candidate, suite, runs),
        verdict=verdict,
        reason=reason,
        baseline=_totals(baseline, "baseline", runs),
        candidate=_totals(candidate, "candidate", runs),
        candidate_commit=candidate.commit,
        cases=len(suite.cases),
        rounds=0,
        max_rounds=suite.config.limits.max_rounds,
        max_drop=suite.config.limits.max_drop,
        resume_at=paused.resume_at if paused else None,
        failing=failing,
        unwatched=list(unwatched),
        fresh_runs=tried.fresh_runs,
    )
    return _redacted(report)


def failed_cases(suite: Suite, tried: Tried) -> list[FailedCase]:
    failed = [
        FailedCase(id=case.id, input=as_text(case.input), run=_view(tried.runs[case.id]))
        for case in suite.cases
        if case.id in tried.runs and tried.runs[case.id].score.value < PASSED_FROM
    ]
    return [FailedCase.model_validate(redact_all(c.model_dump(), os.environ)) for c in failed]


def tools_never_called(suite: Suite, tried: Tried) -> list[str]:
    """Tools that rules are about but no run called. Often a spelling mistake."""
    called = {action.tool for item in tried.runs.values() for action in item.run.result.actions}
    return sorted(_tools_in_rules(suite) - called)


def usage_missing(suite: Suite, tried: Tried) -> bool:
    """The budget needs to know what a run uses, but no run said it."""
    used = [item.run.result.usage for item in tried.runs.values()]
    return suite.config.budget.is_set and not any(usage.requests or usage.tokens for usage in used)


def _unchecked_tools(suite: Suite, runs: Collected) -> list[str]:
    """Tools that rules are about, which the new version seems to have replaced.

    A `never` rule about a renamed tool passes without checking anything.
    """
    old, new = (
        {a.tool for sides in runs.values() for item in sides[side] for a in item.run.result.actions}
        for side in SIDES
    )
    return sorted(_tools_in_rules(suite) & (old - new)) if new - old else []


def _tools_in_rules(suite: Suite) -> set[str]:
    rules = [*suite.config.rules, *(rule for case in suite.cases for rule in case.rules)]
    return {tool for rule in rules for tool in rule.tools}


def _redacted(report: Report) -> Report:
    # Before any formatting, which would change how a secret is spelled.
    return Report.model_validate(redact_all(report.model_dump(), os.environ))


def _final(verdict: Verdict) -> ReportVerdict:
    if verdict == Verdict.PASS:
        return "pass"
    return "block" if verdict == Verdict.BLOCK else "review"


def _case_changes(
    suite: Suite, runs: Collected, broken: Collection[str], broke_rules: Collection[str]
) -> list[CaseChange]:
    inputs = {case.id: as_text(case.input) for case in suite.cases}
    changes = []
    for case_id, sides in runs.items():
        old, new = sides["baseline"], sides["candidate"]
        old_scores = [item.score.value for item in old]
        new_scores = [item.score.value for item in new]
        changes.append(
            CaseChange(
                id=case_id,
                input=inputs[case_id],
                baseline_scores=old_scores,
                candidate_scores=new_scores,
                broken=case_id in broken,
                broke_rule=case_id in broke_rules,
                baseline=_view(max(old, key=_quality)),
                candidate=_view(min(new, key=_quality)),
            )
        )
    return changes


def _unsteady(changes: Sequence[CaseChange]) -> list[str]:
    """Cases in which runs of the same version disagree, the most erratic first."""
    noise = {
        c.id: sum(variance(runs) / len(runs) for runs in (c.baseline_scores, c.candidate_scores))
        for c in changes
    }
    return sorted((name for name, much in noise.items() if much), key=lambda name: -noise[name])


def _quality(item: ScoredRun) -> tuple[bool, float]:
    """Sorts runs from worst to best. Breaking a critical rule is worse than any score."""
    kept_rules = not any(check.critical and not check.passed for check in item.score.checks)
    return kept_rules, item.score.value


def _view(item: ScoredRun) -> RunView:
    return RunView(
        status=item.run.status,
        score=item.score.value,
        reason=item.run.problem or item.score.reason,
        output=as_text(item.run.result.output) if item.run.status == "ok" else "",
        actions=item.run.result.actions,
        failed=[check for check in item.score.checks if not check.passed],
    )


def _tool_changes(runs: Collected) -> list[ToolChange]:
    counts: dict[str, dict[Side, int]] = {}
    totals: dict[Side, int] = {"baseline": 0, "candidate": 0}
    for sides in runs.values():
        for side in SIDES:
            for item in sides[side]:
                totals[side] += 1
                for tool in {action.tool for action in item.run.result.actions}:
                    counts.setdefault(tool, {"baseline": 0, "candidate": 0})[side] += 1
    changes = [
        ToolChange(tool=tool, baseline_runs=count["baseline"], candidate_runs=count["candidate"])
        for tool, count in counts.items()
        # One run more or less is ordinary variation.
        if abs(count["baseline"] - count["candidate"]) >= max(2, 0.05 * totals["baseline"])
    ]
    return sorted(changes, key=lambda c: -abs(c.baseline_runs - c.candidate_runs))


def _totals(version: Version, side: Side, runs: Collected) -> SideTotals:
    items = [item for sides in runs.values() for item in sides[side]]

    def average(value: Callable[[ScoredRun], float]) -> float:
        return mean([value(item) for item in items]) if items else 0.0

    return SideTotals(
        label=version.label,
        runs=len(items),
        score=average(lambda item: item.score.value),
        crashes=sum(item.run.status != "ok" for item in items),
        tokens=average(lambda item: item.run.result.usage.tokens),
        cost_usd=average(lambda item: item.run.result.usage.cost_usd),
        seconds=average(lambda item: item.run.seconds),
    )
