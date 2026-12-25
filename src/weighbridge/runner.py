"""Run both versions, one round at a time, until the answer is clear."""

from __future__ import annotations

import json
import shutil
import signal
import tempfile
import threading
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, NamedTuple, TypeVar

from .budget import DAY, Outage, Pacer, Paused, TryLater
from .checks import read_expected_files, run_checks
from .config import BudgetConfig, Case, ConfigError, Suite
from .decide import (
    BrokenRule,
    CaseScores,
    Decision,
    Verdict,
    decide,
    settle,
    suspects,
)
from .hashing import digest
from .process import ProcessGroup
from .protocol import AgentError, AgentResult, ProtocolError, Usage, build_request, parse_result
from .scorers import build_scorer
from .store import Run, RunKey, RunStatus, Score, Store
from .versions import Version, check_unedited

Side = Literal["baseline", "candidate"]
SIDES: tuple[Side, Side] = ("baseline", "candidate")

T = TypeVar("T")

# After this many failed runs in a row, check that the old version still works.
CHECK_AFTER_CRASHES = 3


class NothingWorks(ConfigError):
    """The reference version failed on every case."""

    def __init__(self, problem: str) -> None:
        super().__init__(
            "the old version failed on every case, so there is nothing to compare with."
            f" The first problem was:\n{problem}"
        )
        self.problem = problem


class RunResult(NamedTuple):
    """A run that ended, before it is saved."""

    status: RunStatus
    result: AgentResult
    problem: str
    files: dict[str, str | None]
    seconds: float


class Ended(NamedTuple):
    """When a run that is saved now started and ended."""

    key: RunKey
    status: RunStatus
    started: float
    ended: float


@dataclass(frozen=True)
class ScoredRun:
    run: Run
    score: Score


Collected = dict[str, dict[Side, list[ScoredRun]]]


@dataclass(frozen=True)
class Outcome:
    """What a comparison found. `decision` is None if it paused before any round finished.

    Every case has `rounds` runs of each version. Cases that needed a closer look have more.
    """

    runs: Collected
    rounds: int
    decision: Decision | None
    broken_rules: tuple[BrokenRule, ...]
    fresh_runs: int
    paused: Paused | None = None


@dataclass(frozen=True)
class Tried:
    """One run of every case, by a single version."""

    runs: Mapping[str, ScoredRun] = field(default_factory=dict)
    fresh_runs: int = 0


class Comparison:
    def __init__(
        self,
        suite: Suite,
        baseline: Version,
        candidate: Version,
        store: Store,
        *,
        fresh: bool = False,
        on_round: Callable[[int, Decision], None] = lambda number, decision: None,
        on_progress: Callable[[str], None] = lambda text: None,
        pacer: Pacer | None = None,
    ) -> None:
        settings = suite.config.runner
        self._suite = suite
        self._versions: dict[Side, Version] = {"baseline": baseline, "candidate": candidate}
        self._store = store
        self._on_round = on_round
        self._on_progress = on_progress
        self._processes = ProcessGroup()
        self._pacer = pacer or Pacer(suite.config.budget, store, max_wait=settings.max_wait_seconds)
        self._scorer = build_scorer(suite, self._processes)
        # The budget is about the agent's provider, which may not be the judge's.
        self._judge_pacer = Pacer(BudgetConfig(), max_wait=settings.max_wait_seconds)
        self._limits = suite.config.limits.to_limits()
        self._not_before = time.time() - (0 if fresh else suite.config.limits.reuse_days * DAY)
        store.forget_runs_before(min(self._not_before, time.time() - 30 * DAY))
        self._fresh = 0
        self._interrupted = False
        self._failed: list[Ended] = []
        self._failed_in_a_row = 0
        self._check_after = CHECK_AFTER_CRASHES
        self._worked_at = 0.0

    def try_once(self) -> Tried:
        """Run the old version once on every case. A comparison reuses these runs."""
        try:
            with self._gentle_interrupts():
                self._run_round(1, self._suite.cases, ["baseline"])
                self._check_baseline_works()
                scored = self._score_round(1, self._suite.cases, ["baseline"])
        except KeyboardInterrupt:
            raise Paused("stopped by you") from None
        return Tried({case: sides["baseline"] for case, sides in scored.items()}, self._fresh)

    def run(self) -> Outcome:
        collected: Collected = {case.id: {side: [] for side in SIDES} for case in self._suite.cases}
        rounds = 0
        decision: Decision | None = None
        paused: Paused | None = None
        try:
            with self._gentle_interrupts():
                while decision is None or decision.verdict == Verdict.CONTINUE:
                    self._round(rounds + 1, self._suite.cases, collected)
                    rounds += 1
                    decision = decide(_scores(collected), self._limits, _broken_rules(collected))
                    self._on_round(rounds, decision)
                if decision.verdict != Verdict.BLOCK:
                    self._look_closer(rounds, collected)
            decision = settle(decision, _scores(collected), self._limits, _broken_rules(collected))
        except Paused as error:
            paused = error
        except KeyboardInterrupt:
            paused = Paused("stopped by you")
        return Outcome(collected, rounds, decision, _broken_rules(collected), self._fresh, paused)

    def _look_closer(self, rounds: int, collected: Collected) -> None:
        """Run suspect cases for the rounds that are left, to tell bad luck from a broken case."""
        for number in range(rounds + 1, self._limits.max_rounds + 1):
            names = suspects(_scores(collected), self._limits, _broken_rules(collected))
            if not names:
                return
            self._round(number, [c for c in self._suite.cases if c.id in names], collected)

    def _round(self, number: int, cases: Sequence[Case], collected: Collected) -> None:
        self._run_round(number, cases)
        if number == 1:
            self._check_baseline_works()
        for case_id, sides in self._score_round(number, cases).items():
            for side, scored in sides.items():
                collected[case_id][side].append(scored)

    @contextmanager
    def _gentle_interrupts(self) -> Iterator[None]:
        """Let Ctrl-C and SIGTERM stop a round only where that is safe.

        Python raises KeyboardInterrupt wherever the main thread happens to be. Inside
        the thread pool's own code that breaks its locks, so here a signal sets a flag
        that `_as_done` looks at. A second signal stops at once.
        """

        def notice(signum: int, frame: object) -> None:
            if self._interrupted:
                raise KeyboardInterrupt
            self._interrupted = True

        if threading.current_thread() is not threading.main_thread():
            yield
            return
        before = {name: signal.signal(name, notice) for name in (signal.SIGINT, signal.SIGTERM)}
        try:
            yield
        finally:
            for name, handler in before.items():
                signal.signal(name, handler)

    def _as_done(self, futures: Iterable[Future[T]]) -> Iterator[Future[T]]:
        waiting = set(futures)
        while waiting:
            done, waiting = wait(waiting, timeout=0.2, return_when=FIRST_COMPLETED)
            if self._interrupted:
                raise KeyboardInterrupt
            yield from done

    # Running

    def _key(self, side: Side, case: Case, number: int) -> RunKey:
        versions = self._versions
        same = versions["baseline"].fingerprint == versions["candidate"].fingerprint
        # Comparing a version with itself still needs two separate sets of runs.
        slot = f"repeat-{number}" if same and side == "candidate" else str(number)
        return RunKey(versions[side].fingerprint, self._suite.input_hash(case), slot)

    def _run_round(self, number: int, cases: Sequence[Case], sides: Sequence[Side] = SIDES) -> None:
        jobs = []
        for position, case in enumerate(cases):
            # Take turns going first, so a slow spell at the provider hits both.
            order = SIDES if position % 2 else SIDES[::-1]
            jobs += [(side, case) for side in order if side in sides]
        jobs = [(side, case) for side, case in jobs if not self._is_saved(side, case, number)]
        if not jobs:
            return
        pool = ThreadPoolExecutor(self._suite.config.runner.concurrency)
        problem: Exception | None = None
        try:
            futures = [pool.submit(self._run_until_saved, *job, number) for job in jobs]
            for done, future in enumerate(self._as_done(futures), 1):
                if future.cancelled():
                    continue
                try:
                    self._note(future.result())
                    self._on_progress(f"round {number}: {done} of {len(jobs)} runs")
                    if problem is None:
                        self._check_for_an_outage()
                except Exception as error:
                    if problem is None:
                        # Let runs that already started finish and be saved.
                        problem = error
                        self._pacer.stop()
                        for other in futures:
                            other.cancel()
        except KeyboardInterrupt:
            self._pacer.stop()
            self._processes.kill_all()
            raise
        finally:
            pool.shutdown(cancel_futures=True)
        if isinstance(problem, Outage):
            # Only those that it can explain. Repeating every failed run would give a version
            # that fails now and then another chance with each pause.
            late = [run.key for run in self._failed if run.ended > self._worked_at]
            self._store.forget_failed_runs(late)
        if problem is not None:
            raise problem

    def _is_saved(self, side: Side, case: Case, number: int) -> bool:
        run = self._store.find_run(self._key(side, case, number), self._not_before)
        if run is None:
            return False
        # The time limit may be another one now. Would the run have ended the same way?
        limit = self._versions[side].agent.timeout_seconds
        return (run.status == "timeout") == (run.seconds >= limit)

    def _note(self, run: Ended) -> None:
        self._fresh += 1
        if run.status == "ok":
            self._worked(run.started)
            self._check_after = CHECK_AFTER_CRASHES
        else:
            self._failed.append(run)
            self._failed_in_a_row += 1

    def _worked(self, started: float) -> None:
        """A run that went well shows that no outage had begun when it started."""
        self._worked_at = max(self._worked_at, started)
        self._failed_in_a_row = 0

    def _check_for_an_outage(self) -> None:
        """Several failed runs in a row can mean a dead network or key instead of a bad change.

        The old version tells them apart. If it now fails on a case it has already
        handled, the change isn't to blame.
        """
        if self._failed_in_a_row < self._check_after:
            return
        self._check_after *= 2
        for case in self._suite.cases:
            for number in range(1, self._limits.max_rounds + 1):
                run = self._store.find_run(self._key("baseline", case, number), self._not_before)
                if run is None or run.status != "ok":
                    continue
                try:
                    again = self._run_with_patience("baseline", case, number)
                except Paused as error:
                    # Nobody can tell now what the failed runs were about.
                    raise Outage(error.reason, error.resume_at) from error
                if again.status != "ok":
                    raise Outage(
                        "the old version has stopped working too, so this isn't about the change."
                        f" Its problem was: {again.problem}"
                    )
                self._worked(time.monotonic() - again.seconds)
                return
        # It has never worked, which `_check_baseline_works` reports.

    def _run_until_saved(self, side: Side, case: Case, number: int) -> Ended:
        key = self._key(side, case, number)
        status, result, problem, files, seconds = self._run_with_patience(side, case, number)
        ended = time.monotonic()
        check_unedited(self._versions[side])
        if self._key(side, case, number) != key:
            raise _fixture_changed(case)
        self._store.save_run(key, status, result, files=files, problem=problem, seconds=seconds)
        return Ended(key, status, ended - seconds, ended)

    def _run_with_patience(self, side: Side, case: Case, number: int) -> RunResult:
        """Run once, retrying only when the provider was at fault."""

        def attempt() -> tuple[RunResult, Usage]:
            done = self._run_agent(side, case, number)
            error, usage = done.result.error, done.result.usage
            if error is not None and error.retryable:
                raise TryLater(f"the provider refused: {error.message}", error.retry_after, usage)
            return done, usage

        return self._pacer.run(attempt)

    def _run_agent(self, side: Side, case: Case, number: int) -> RunResult:
        version = self._versions[side]
        # Something that the agent left running may still write into this folder.
        with tempfile.TemporaryDirectory(
            prefix="weighbridge-", ignore_cleanup_errors=True
        ) as folder:
            workdir = Path(folder)
            if case.fixture:
                fixture = self._suite.root / case.fixture
                shutil.copytree(fixture, workdir, dirs_exist_ok=True, ignore_dangling_symlinks=True)
            try:
                done = self._processes.run(
                    version.agent.command,
                    cwd=version.root,
                    stdin=build_request(case.id, case.input, number, folder),
                    timeout=version.agent.timeout_seconds,
                )
            except OSError as error:
                raise ConfigError(f"can't start {version.label}: {error}") from error
            files = read_expected_files(case.expect, workdir)
        if done.timed_out:
            limit = f"no answer within {version.agent.timeout_seconds:g}s"
            return RunResult("timeout", AgentResult(), limit, files, done.seconds)
        try:
            result = parse_result(done.stdout)
        except ProtocolError as error:
            log = done.stderr.strip()[-2000:]
            problem = f"{error}\n{log}".strip() if done.code == 0 else log or f"exit {done.code}"
            return RunResult("crash", AgentResult(), problem, files, done.seconds)
        if result.error is not None:
            return RunResult("crash", result, result.error.message, files, done.seconds)
        if done.code:
            result.error = AgentError(message=f"exit code {done.code}")
            return RunResult("crash", result, f"exit code {done.code}", files, done.seconds)
        return RunResult("ok", result, "", files, done.seconds)

    def _check_baseline_works(self) -> None:
        """If the old version always crashes, the setup is broken, not the change."""
        keys = [self._key("baseline", case, 1) for case in self._suite.cases]
        runs = [self._store.find_run(key) for key in keys]
        if all(run is not None and run.status != "ok" for run in runs):
            other = [self._key("candidate", case, 1) for case in self._suite.cases]
            self._store.forget_failed_runs([*keys, *other])
            raise NothingWorks(runs[0].problem if runs[0] else "")

    # Scoring

    def _score_round(
        self, number: int, cases: Sequence[Case], sides: Sequence[Side] = SIDES
    ) -> dict[str, dict[Side, ScoredRun]]:
        result: dict[str, dict[Side, ScoredRun]] = {case.id: {} for case in cases}
        # Looks at the scorer's files before any worker starts. A worker that looked for
        # itself could be late and take an edited scorer for the one that was there.
        scoring = {case.id: self._suite.scoring_hash(case) for case in cases}
        with ThreadPoolExecutor(self._suite.config.runner.concurrency) as pool:
            jobs = {
                pool.submit(self._score, case, side, number, scoring[case.id]): (case, side)
                for case in cases
                for side in sides
            }
            try:
                for done, future in enumerate(self._as_done(jobs), 1):
                    case, side = jobs[future]
                    result[case.id][side] = future.result()
                    if self._scorer is not None:
                        self._on_progress(f"round {number}: {done} of {len(jobs)} runs scored")
            except BaseException as error:
                self._judge_pacer.stop()
                if isinstance(error, KeyboardInterrupt):
                    self._processes.kill_all()
                pool.shutdown(wait=False, cancel_futures=True)
                raise
        return result

    def _score(self, case: Case, side: Side, number: int, scoring: str) -> ScoredRun:
        run = self._store.find_run(self._key(side, case, number))
        if run is None:
            raise _fixture_changed(case)
        score = self._store.find_score(run.id, scoring)
        if score is None:
            score = self._judge(case, run)
            self._store.save_score(run.id, scoring, score)
        return ScoredRun(run, score)

    def _judge(self, case: Case, run: Run) -> Score:
        if run.status == "timeout":
            return Score(0.0, (), run.problem)
        checks = tuple(run_checks(case, self._suite.config.rules, run.result, run.files))
        if run.status == "crash":
            return Score(0.0, checks, "the agent crashed")
        failed = [check for check in checks if not check.passed]
        if failed:
            return Score(0.0, checks, failed[0].name)
        scorer = self._scorer
        if scorer is None:
            return Score(1.0, checks, "")
        value, reason = self._judge_pacer.run(
            lambda: (scorer(case, run.result, run.files), Usage())
        )
        self._suite.check_scorer_unedited()
        return Score(value, checks, reason)


def _fixture_changed(case: Case) -> ConfigError:
    return ConfigError(
        f"the fixture of case {case.id} changed while it was running."
        " Run this again to use the new files"
    )


def _scores(collected: Collected) -> dict[str, CaseScores]:
    return {
        case_id: CaseScores(
            [item.score.value for item in sides["baseline"]],
            [item.score.value for item in sides["candidate"]],
        )
        for case_id, sides in collected.items()
    }


def _broken_rules(collected: Collected) -> tuple[BrokenRule, ...]:
    """Every critical rule either version broke, the most clearly worse first."""
    checked: Counter[tuple[str, Side]] = Counter()
    broken: defaultdict[tuple[str, Side], Counter[str]] = defaultdict(Counter)
    for case_id, sides in collected.items():
        for side in SIDES:
            for item in sides[side]:
                critical = [check for check in item.score.checks if check.critical]
                checked.update({(check.name, side) for check in critical})
                for name in {check.name for check in critical if not check.passed}:
                    broken[name, side][case_id] += 1
    rules = [
        BrokenRule(
            name,
            broken[name, "baseline"],
            broken[name, "candidate"],
            checked[name, "baseline"],
            checked[name, "candidate"],
        )
        for name in {name for name, _ in broken}
    ]
    return tuple(sorted(rules, key=lambda rule: (rule.old - rule.new, rule.rule)))


def comparison_id(baseline: Version, candidate: Version, suite: Suite, runs: Collected) -> str:
    """The same evidence always gets the same id, so a person's decision stays attached to it."""
    scores = {
        case_id: {side: [(i.run.id, i.score.value) for i in items] for side, items in sides.items()}
        for case_id, sides in runs.items()
    }
    parts = [baseline.fingerprint, candidate.fingerprint, suite.grading_hash(), json.dumps(scores)]
    return digest(parts)[:10]
