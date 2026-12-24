"""Turn an outcome into what a person needs to see."""

from __future__ import annotations

import os
from collections.abc import Callable
from typing import Literal

from pydantic import BaseModel

from .checks import Check
from .config import Suite
from .decide import Verdict
from .matching import as_text
from .protocol import Action
from .redact import redact_all
from .runner import SIDES, Collected, Outcome, ScoredRun, Side, comparison_id
from .versions import Version

ReportVerdict = Literal["pass", "block", "review", "paused", "unchanged", "first"]
SKIPPED: dict[ReportVerdict, str] = {
    "unchanged": "The agent's files, command and settings are the same in both versions",
    "first": "The old version has no agent to compare with. Comparisons start with the next change",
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
    baseline: RunView
    candidate: RunView

    @property
    def change(self) -> float:
        return _mean(self.candidate_scores) - _mean(self.baseline_scores)


class ToolChange(BaseModel):
    """How many runs called a tool at least once."""

    tool: str
    baseline_runs: int
    candidate_runs: int


class RuleChange(BaseModel):
    """How many runs broke a critical rule, and the cases where the new version did so more."""

    rule: str
    baseline_runs: int
    candidate_runs: int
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
    tools: list[ToolChange] = []
    broken_rules: list[RuleChange] = []
    grading_edited: bool = False
    # Runs beyond the whole rounds, for cases that needed a closer look.
    extra_runs: int = 0
    rechecked: list[str] = []
    fresh_runs: int = 0
    resume_at: float | None = None


def build_report(
    suite: Suite,
    baseline: Version,
    candidate: Version,
    outcome: Outcome,
    *,
    grading_edited: bool = False,
) -> Report:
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
    changes = _case_changes(suite, outcome.runs, broken) if rounds else []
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
        worse=sorted((c for c in changes if c.change < 0), key=lambda c: (not c.broken, c.change)),
        better=[c.id for c in changes if c.change > 0],
        tools=_tool_changes(whole),
        broken_rules=[
            RuleChange(
                rule=item.rule,
                baseline_runs=item.old,
                candidate_runs=item.new,
                cases=list(item.worse_cases),
            )
            for item in outcome.broken_rules
        ],
        grading_edited=grading_edited,
        extra_runs=sum(extra.values()),
        rechecked=[case_id for case_id, count in extra.items() if count],
        fresh_runs=outcome.fresh_runs,
        resume_at=outcome.paused.resume_at if outcome.paused else None,
    )
    # Before any formatting, which would change how a secret is spelled.
    return Report.model_validate(redact_all(report.model_dump(), os.environ))


def skipped_report(
    verdict: ReportVerdict,
    suite: Suite,
    baseline: Version,
    candidate: Version,
    *,
    grading_edited: bool = False,
) -> Report:
    """A report for when there is nothing to run."""
    empty: Collected = {}
    return Report(
        id=comparison_id(baseline, candidate, suite, empty),
        verdict=verdict,
        reason=SKIPPED[verdict],
        baseline=_totals(baseline, "baseline", empty),
        candidate=_totals(candidate, "candidate", empty),
        candidate_commit=candidate.commit,
        cases=len(suite.cases),
        rounds=0,
        max_rounds=suite.config.limits.max_rounds,
        max_drop=suite.config.limits.max_drop,
        grading_edited=grading_edited,
    )


def _final(verdict: Verdict) -> ReportVerdict:
    if verdict == Verdict.PASS:
        return "pass"
    return "block" if verdict == Verdict.BLOCK else "review"


def _case_changes(suite: Suite, runs: Collected, broken: tuple[str, ...]) -> list[CaseChange]:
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
                baseline=_view(max(old, key=lambda item: item.score.value)),
                candidate=_view(min(new, key=lambda item: item.score.value)),
            )
        )
    return changes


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
        return _mean([value(item) for item in items]) if items else 0.0

    return SideTotals(
        label=version.label,
        runs=len(items),
        score=average(lambda item: item.score.value),
        crashes=sum(item.run.status != "ok" for item in items),
        tokens=average(lambda item: item.run.result.usage.tokens),
        cost_usd=average(lambda item: item.run.result.usage.cost_usd),
        seconds=average(lambda item: item.run.seconds),
    )


def _mean(values: list[float]) -> float:
    return sum(values) / len(values)
