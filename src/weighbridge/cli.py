"""The `weighbridge` command."""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import getpass
import json
import os
import signal
import subprocess
import sys
import time
import traceback
from collections.abc import Iterator
from pathlib import Path

from . import __version__
from .budget import Paused
from .config import CONFIG_NAME, ConfigError, Suite, load_config, load_suite
from .decide import MIN_CASES_TO_PASS, Decision, Verdict, can_pass
from .dotenv import load_env_file
from .evidence import (
    Report,
    build_report,
    skipped_report,
    tools_never_called,
    usage_missing,
)
from .redact import redact
from .report import WORDS, Advice, count, for_terminal, points, render, render_try
from .runner import Comparison, NothingWorks, Tried
from .store import PersonDecision, Store
from .versions import (
    NoConfig,
    Version,
    data_folder,
    files_not_in_git,
    missing_from_command,
    resolve,
    run_setup,
    unwatched_changes,
    usual_baseline,
)

EXIT_CODES = {"pass": 0, "unchanged": 0, "first": 0, "block": 1, "review": 3, "paused": 75}
EXIT_PROBLEM = 2

STARTER_CONFIG = """\
version: 1

agent:
  command: python3 agent.py   # reads JSON on stdin, prints JSON on its last line
  # paths: [agent.py, prompts]  # the agent's files, if not everything in this folder

cases: cases.yaml

rules: []                     # rules that apply to every case

limits:
  max_drop: 0.10              # the biggest drop in score you can accept
  max_rounds: 8               # it stops as soon as the answer is clear
"""

STARTER_CASES = """\
- id: example
  input: What is your refund window?
  expect:
    output:
      contains: 30 days
"""

STARTER_AGENT = """\
# A stand-in that always gives the same answer. Call your own agent here instead.
import json
import sys

request = json.load(sys.stdin)  # request["input"] is what a case asks
print(json.dumps({"output": "You can return anything within 30 days.", "actions": []}))
"""

NEXT_STEPS = """
Let agent.py call your agent, or put another command into weighbridge.yaml. Then:
  weighbridge try       runs it once on every case
  weighbridge compare   compares your working copy with main
"""


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    signal.signal(signal.SIGTERM, _interrupt)
    try:
        if not args.project.is_dir():
            raise ConfigError(f"{args.project} isn't a folder")
        return int(args.run(args))
    except ConfigError as error:
        print(f"weighbridge: {error}", file=sys.stderr)
        return EXIT_PROBLEM
    except KeyboardInterrupt:
        return EXIT_CODES["paused"]
    except Exception as error:
        # Python itself would exit with 1, which means block.
        traceback.print_exc()
        print(f"weighbridge: something unexpected went wrong: {error}", file=sys.stderr)
        return EXIT_PROBLEM


def _interrupt(signum: int, frame: object) -> None:
    raise KeyboardInterrupt


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="weighbridge",
        description="Compare two versions of an AI agent and say pass, block, or ask a person.",
        epilog="Exit codes: 0 pass, 1 block, 2 a problem to fix, 3 needs a person, 75 paused.",
    )
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument(
        "--project", type=Path, default=Path("."), help=f"folder containing {CONFIG_NAME}"
    )
    commands = parser.add_subparsers(required=True, metavar="command")

    init = commands.add_parser("init", help="write starter files")
    init.set_defaults(run=_init)

    check = commands.add_parser("check", help="check the config and cases without running anything")
    check.set_defaults(run=_check)

    attempt = commands.add_parser("try", help="run the agent once on every case")
    attempt.add_argument("version", nargs="?", default=".", help="git ref or folder")
    attempt.add_argument("--fresh", action="store_true", help="don't use saved runs")
    attempt.set_defaults(run=_try)

    compare = commands.add_parser("compare", help="compare two versions of the agent")
    compare.add_argument(
        "--baseline", help="old version: git ref or folder (default: main, or else master)"
    )
    compare.add_argument("--candidate", default=".", help="new version: git ref or folder")
    compare.add_argument(
        "--grade-with",
        choices=["baseline", "candidate"],
        default="baseline",
        help="whose cases, rules, scorer and limits to use (default: baseline)",
    )
    compare.add_argument("--force", action="store_true", help="run even if the agent is unchanged")
    compare.add_argument("--fresh", action="store_true", help="don't use saved runs")
    compare.add_argument("--json", type=Path, help="also write the report as JSON to this file")
    compare.set_defaults(run=_compare)

    history = commands.add_parser("history", help="list recent comparisons")
    history.set_defaults(run=_history)

    show = commands.add_parser("show", help="show a saved comparison")
    show.add_argument("id", nargs="?", default="", help="its id, or the start of it")
    show.set_defaults(run=_show)

    for name, approved in (("approve", True), ("reject", False)):
        decide = commands.add_parser(name, help=f"{name} a comparison that needs a person")
        decide.add_argument("id")
        decide.add_argument("--reason", required=True)
        decide.set_defaults(run=_decide, approved=approved)

    publish = commands.add_parser(
        "github-report", help="post a report on the pull request (for use in GitHub Actions)"
    )
    publish.add_argument("report", type=Path, help="the file written by compare --json")
    publish.set_defaults(run=_github_report)

    answer = commands.add_parser(
        "github-decision", help="act on a /weighbridge comment (for use in GitHub Actions)"
    )
    answer.set_defaults(run=_github_decision)
    return parser


def _init(args: argparse.Namespace) -> int:
    if (args.project / CONFIG_NAME).exists():
        print(f"This is already set up: {args.project / CONFIG_NAME} exists")
        return 0
    starters = {
        CONFIG_NAME: STARTER_CONFIG,
        "cases.yaml": STARTER_CASES,
        "agent.py": STARTER_AGENT,
    }
    for name, text in starters.items():
        path = args.project / name
        if not path.exists():
            path.write_text(text)
            print(f"wrote {path}")
        elif name == "agent.py":
            print(f"{path} is yours. It has to read a case as JSON from stdin, and print JSON:")
            print("https://github.com/RJSIN147/weighbridge#connect-your-agent")
        else:
            print(f"{path} already exists, left alone")
    print(NEXT_STEPS, end="")
    return 0


def _check(args: argparse.Namespace) -> int:
    project = args.project.resolve()
    suite = load_suite(project)
    version = resolve(".", project)
    limits = suite.config.limits
    most = len(suite.cases) * limits.max_rounds * 2
    cases = count(len(suite.cases), "case")
    print(f"{cases}, up to {limits.max_rounds} rounds: at most {most} agent runs")
    if len(suite.cases) < MIN_CASES_TO_PASS:
        print(f"A change can't pass by itself with fewer than {MIN_CASES_TO_PASS} cases.")
    elif not can_pass(len(suite.cases), limits.to_limits()):
        print(
            f"A change can't pass by itself: even if every run passes, this is too little to rule"
            f" out a drop of {limits.max_drop * 100:g} points. Add cases or rounds."
        )
    for name in suite.missing_dollars():
        print(f"Something is expected to be called {name!r}. To compare numbers, write '${name}'.")
    for problem in missing_from_command(version):
        print(f"The agent may not start: {problem}.")
    return 0


@contextlib.contextmanager
def _take_turns(project: Path) -> Iterator[Store]:
    """Open the store when no other comparison in this project is running.

    They would run the same agent twice, and go over the provider's limits together.
    """
    data = data_folder(project)
    with (data / "lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("Waiting for another comparison in this folder to finish", file=sys.stderr)
            fcntl.flock(lock, fcntl.LOCK_EX)
        with contextlib.closing(Store(data / "weighbridge.db")) as store:
            yield store


def _try(args: argparse.Namespace) -> int:
    project = args.project.resolve()
    load_env_file(project)
    try:
        with _take_turns(project) as store:
            version = _set_up(resolve(args.version, project))
            suite = load_suite(version.root)
            tried = _run_once(suite, version, store, fresh=args.fresh)
    except Paused as paused:
        print(f"Paused: {paused.reason}. Finished runs are saved, so run this again later.")
        return EXIT_CODES["paused"]
    text = render_try(
        skipped_report("first", suite, version, version, tried=tried),
        tools_never_called(suite, tried),
        usage_missing=usage_missing(suite, tried),
    )
    print(for_terminal(text))
    return 0


def _set_up(version: Version) -> Version:
    if version.agent.setup:
        Progress()(f"setting up {version.label}")
    return run_setup(version)


def _run_once(suite: Suite, version: Version, store: Store, *, fresh: bool) -> Tried:
    comparison = Comparison(suite, version, version, store, fresh=fresh, on_progress=Progress())
    try:
        return comparison.try_once()
    except NothingWorks as error:
        raise ConfigError(
            f"the agent failed on every case. The first problem was:\n{error.problem}"
        ) from error


def _compare(args: argparse.Namespace) -> int:
    if args.json:
        if not args.json.parent.is_dir():
            raise ConfigError(f"can't write {args.json}: its folder doesn't exist")
        # If this ends early, nobody should take an older report for its result.
        args.json.unlink(missing_ok=True)
    project = args.project.resolve()
    load_env_file(project)
    try:
        with _take_turns(project) as store:
            return _compare_versions(args, project, store)
    except ConfigError as error:
        if args.json:
            args.json.write_text(json.dumps({"problem": redact(str(error), os.environ)}))
        raise


def _compare_versions(args: argparse.Namespace, project: Path, store: Store) -> int:
    old = args.baseline if args.baseline is not None else usual_baseline(project)
    baseline, candidate = _resolve_both(old, args.candidate, project)
    suite, grading_edited, old_files_problem = _choose_suite(baseline, candidate, args.grade_with)
    if not baseline.has_agent:
        report = _first_report(suite, baseline, candidate, store, fresh=args.fresh)
    elif baseline.fingerprint == candidate.fingerprint and not args.force:
        unwatched = unwatched_changes(baseline, candidate)
        report = skipped_report("unchanged", suite, baseline, candidate, unwatched=unwatched)
        if not unwatched and args.baseline is None:
            hint = "If you already committed the edit, add: --baseline HEAD~1"
            print(hint, file=sys.stderr)
    else:
        print(f"Comparing {baseline.label} with {candidate.label}", file=sys.stderr)
        baseline, candidate = _set_up(baseline), _set_up(candidate)
        if new_files := files_not_in_git(candidate):
            print(
                f"Part of the agent, although they aren't in git: {', '.join(new_files[:10])}."
                " If that's wrong, let git ignore them, or list the agent's files in agent.paths.",
                file=sys.stderr,
            )
        comparison = Comparison(
            suite,
            baseline,
            candidate,
            store,
            fresh=args.fresh,
            on_round=_print_round,
            on_progress=Progress(),
        )
        try:
            outcome = comparison.run()
            report = build_report(suite, baseline, candidate, outcome)
        except NothingWorks:
            if baseline.has_config:
                raise
            # The agent was there, but not yet in a form the gate can run.
            report = _first_report(suite, baseline, candidate, store, fresh=False)
    report.grading_edited = grading_edited
    report.old_files_problem = redact(old_files_problem, os.environ)
    store.save_comparison(report.id, report.verdict, report.model_dump_json())
    decision = store.last_decision(report.id)
    print(for_terminal(render(report, _advice(report), decision=decision)))
    if args.json:
        args.json.write_text(report.model_dump_json(indent=2) + "\n")
    return _exit_code(report, decision)


def _first_report(
    suite: Suite, baseline: Version, candidate: Version, store: Store, *, fresh: bool
) -> Report:
    """There is nothing to compare with yet, but a broken agent or case still shows."""
    print(f"No old version to compare with. Running {candidate.label} once", file=sys.stderr)
    candidate = _set_up(candidate)
    try:
        tried = _run_once(suite, candidate, store, fresh=fresh)
    except Paused as paused:
        return skipped_report("paused", suite, baseline, candidate, paused=paused)
    return skipped_report("first", suite, baseline, candidate, tried=tried)


def _resolve_both(old: str, new: str, project: Path) -> tuple[Version, Version]:
    """A version without a config borrows the other's."""
    try:
        candidate = resolve(new, project)
        baseline = resolve(old, project, candidate)
    except NoConfig:
        baseline = resolve(old, project)
        candidate = resolve(new, project, baseline)
    if not candidate.has_agent:
        raise ConfigError(f"{new} has no agent: the files listed in agent.paths are missing")
    return baseline, candidate


def _choose_suite(
    baseline: Version, candidate: Version, grade_with: str
) -> tuple[Suite, bool, str]:
    """Judge with the old version's cases, so a change can't rewrite its own exam.

    Also returns whether the change edits those, and what is wrong with them if they can't be
    read. Then the new ones are used, or the change that repairs them could never be merged.
    """
    new = load_suite(candidate.root) if (candidate.root / CONFIG_NAME).exists() else None
    if new and (grade_with == "candidate" or not (baseline.root / CONFIG_NAME).exists()):
        return new, False, ""
    try:
        old = load_suite(baseline.root)
        old_hash = old.grading_hash()
    except ConfigError as error:
        if new is None:
            raise
        return new, False, str(error)
    if new is None:
        return old, True, ""
    # The provider's limits are what they are now, whichever version is running.
    now = {"budget": new.config.budget, "runner": new.config.runner}
    suite = old.model_copy(update={"config": old.config.model_copy(update=now)})
    return suite, new.grading_hash() != old_hash, ""


def _exit_code(report: Report, decision: PersonDecision | None) -> int:
    if report.verdict == "review" and decision is not None:
        return 0 if decision.approved else 1
    return EXIT_CODES[report.verdict]


def _advice(report: Report) -> Advice:
    return Advice(
        decide=f'Run `weighbridge approve {report.id} --reason "..."`'
        f' or `weighbridge reject {report.id} --reason "..."`.',
        see_every_case=f"`weighbridge show {report.id}` shows every case.",
    )


def _print_round(number: int, decision: Decision) -> None:
    clear = "\r\033[K" if sys.stderr.isatty() else ""
    text = f"{points(decision.low)} to {points(decision.high)}"
    if (decision.low, decision.high) == (-1, 1):
        text = "too early to tell"
    elif decision.verdict == Verdict.CONTINUE:
        text += ", not clear yet"
    print(f"{clear}Round {number}: {text}", file=sys.stderr)


class Progress:
    """One line that updates in a terminal, or a line now and then in a log."""

    def __init__(self, every: float = 30) -> None:
        self._every = every
        self._last = time.monotonic()

    def __call__(self, text: str) -> None:
        if sys.stderr.isatty():
            print(f"\r\033[K  {text}", end="", file=sys.stderr, flush=True)
        elif time.monotonic() - self._last >= self._every:
            print(f"  {text}", file=sys.stderr, flush=True)
            self._last = time.monotonic()


def _open_store(project: Path) -> Store:
    path = project.resolve() / ".weighbridge" / "weighbridge.db"
    if not path.exists():
        raise ConfigError("nothing has been compared here yet")
    return Store(path)


def _find(store: Store, prefix: str) -> Report:
    found = store.find_comparisons(prefix, limit=2 if prefix else 1)
    if not found:
        raise ConfigError(
            f"no comparison starts with {prefix!r}" if prefix else "no comparisons yet"
        )
    if len(found) > 1:
        raise ConfigError(f"more than one comparison starts with {prefix!r}")
    return Report.model_validate_json(found[0][2])


def _history(args: argparse.Namespace) -> int:
    store = _open_store(args.project)
    try:
        for id, created, text in store.find_comparisons():
            report = Report.model_validate_json(text)
            decision = store.last_decision(id)
            verdict = WORDS[report.verdict]
            if decision:
                verdict = "approved" if decision.approved else "rejected"
            when = time.strftime("%Y-%m-%d %H:%M", time.localtime(created))
            labels = f"{report.baseline.label} → {report.candidate.label}"
            print(f"{id}  {when}  {verdict:<14}  {labels}")
    finally:
        store.close()
    return 0


def _show(args: argparse.Namespace) -> int:
    store = _open_store(args.project)
    try:
        report = _find(store, args.id)
        decision = store.last_decision(report.id)
        text = render(report, _advice(report), decision=decision, every_case=True)
        print(for_terminal(text))
    finally:
        store.close()
    return 0


def _decide(args: argparse.Namespace) -> int:
    if not args.reason.strip():
        raise ConfigError("give a reason, so others can see why")
    store = _open_store(args.project)
    try:
        report = _find(store, args.id)
        if report.verdict != "review":
            verdict = WORDS[report.verdict]
            raise ConfigError(f"{report.id} doesn't need a person: its verdict is {verdict}")
        store.add_decision(report.id, args.approved, _person(), args.reason.strip())
        print(f"{'Approved' if args.approved else 'Rejected'} {report.id}")
    finally:
        store.close()
    return 0


def _person() -> str:
    done = subprocess.run(["git", "config", "user.name"], capture_output=True, text=True)
    return done.stdout.strip() or getpass.getuser()


def _github_report(args: argparse.Namespace) -> int:
    from .github import publish

    return publish(args.report, Path(os.path.relpath(args.project)).as_posix())


def _github_decision(args: argparse.Namespace) -> int:
    from .github import handle_comment

    def allow_author(project: str) -> bool:
        folder = args.project / project
        return (folder / CONFIG_NAME).exists() and load_config(folder).github.allow_author_decision

    print(handle_comment(allow_author))
    return 0


if __name__ == "__main__":
    sys.exit(main())
