"""Write a report as Markdown, for a terminal or a pull request."""

from __future__ import annotations

import re
import time
import unicodedata
from dataclasses import dataclass

from .decide import MIN_CASES_TO_PASS
from .evidence import CaseChange, Report, RunView
from .matching import as_text
from .store import PersonDecision

DECISIONS = {True: "✅ Approved", False: "⛔ Rejected"}
HEADLINES = {
    "pass": "✅ Pass",
    "block": "⛔ Block",
    "review": "🔎 Needs a person",
    "paused": "⏸️ Paused",
    "unchanged": "✅ Pass: the agent didn't change",
    "first": "✅ Pass: first version of the agent",
}
# The same in a list.
WORDS = {
    "pass": "pass",
    "block": "block",
    "review": "needs a person",
    "paused": "paused",
    "unchanged": "didn't change",
    "first": "first version",
}
MAX_CASES_SHOWN = 5
MAX_NAMES = 20
DECIDE_START, DECIDE_END = "<!-- decide -->", "<!-- /decide -->"


@dataclass(frozen=True)
class Advice:
    """What a reader can do next. That depends on where the report is shown."""

    decide: str = ""
    resume: str = "Finished runs are saved, so running this again carries on from here."
    see_every_case: str = ""


def render(
    report: Report,
    advice: Advice | None = None,
    *,
    decision: PersonDecision | None = None,
    project: str = ".",
    every_case: bool = False,
) -> str:
    """The report as Markdown. Agent output is untrusted, so it only appears in code."""
    advice = advice or Advice()
    shown = None if every_case else MAX_CASES_SHOWN
    found = HEADLINES[report.verdict]
    if decision:
        found = f"{DECISIONS[decision.approved]} by {_plain(decision.person)}"
    lines = [headline(found, project), ""]
    reason = f"{_plain(report.reason[:1].upper() + report.reason[1:]).rstrip('.')}."
    if decision:
        lines += [f"**Why:** {_plain(decision.reason)}", ""]
        reason = f"**What the gate found:** {reason}"
    lines += [reason, ""]
    if report.verdict == "paused":
        lines += [_when_to_resume(report, advice.resume), ""]
    if report.verdict == "block":
        lines += [
            "A block can't be approved. Fix the change. If a case or a limit is wrong instead,"
            " correct that first, in a change of its own.",
            "",
        ]
    for note in notes(report):
        lines += [f"> {note}", ""]
    if report.change is not None:
        lines += _numbers(report)
    if report.broken_rules:
        lines += _broken_rules(report)
    lines += _changed(report, shown)
    if report.hopeless:
        names = _names(report.hopeless)
        lines += [f"Neither version ever passes {names}. Check that the case is right.", ""]
    if report.failing or report.verdict == "first":
        lines += _tried(report, shown)
    if advice.see_every_case and shown and max(len(report.worse), len(report.failing)) > shown:
        lines += [advice.see_every_case, ""]
    if report.tools:
        lines += _tools(report)
    if report.verdict == "review" and decision is None and advice.decide:
        lines += [DECIDE_START, "### Decide", "", advice.decide, "", DECIDE_END, ""]
    lines += [f"<sub>Comparison `{report.id}`, {_runs(report)}</sub>"]
    return "\n".join(lines) + "\n"


def headline(text: str, project: str) -> str:
    """With several agents in a repository, a report has to say which one it's about."""
    return f"## {text}" + (f" in {_code(project)}" if project != "." else "")


def render_try(report: Report, never_called: list[str], *, usage_missing: bool = False) -> str:
    """What one run per case showed."""
    lines = _tried(report, None)
    if saved := report.cases - report.fresh_runs:
        runs = f"{saved} of {count(report.cases, 'run')} {'is' if saved == 1 else 'are'}"
        lines += [f"{runs} from before. To run every case again, add --fresh.", ""]
    if report.cases < MIN_CASES_TO_PASS:
        few = f"With fewer than {MIN_CASES_TO_PASS} cases, no change can pass without a person."
        lines += [few, ""]
    elif report.cases - len(report.failing) < MIN_CASES_TO_PASS:
        lines += [
            f"Until at least {MIN_CASES_TO_PASS} cases pass, only a clearly better version can"
            " pass without a person.",
            "",
        ]
    if never_called:
        lines += [
            f"No run called {_names(never_called)}, which your rules mention. That's fine for"
            " tools the agent should leave alone. Otherwise, check the spelling.",
            "",
        ]
    if usage_missing:
        lines += [
            "The agent doesn't report its `usage`, so the budget counts each run as one request"
            " without any tokens.",
            "",
        ]
    return "\n".join(lines)


def for_terminal(markdown: str) -> str:
    """Drop the parts of the Markdown that only help on a web page."""
    lines, fence = [], ""
    for line in markdown.splitlines():
        mark = re.match(r"`{3,}", line)
        if mark and not fence:
            fence = mark[0]
        elif fence:
            fence = "" if line == fence else fence
        else:
            line = re.sub(r"</?(details|summary|code|sub)>|<!--.*?-->|(?<!\\)\*\*", "", line)
            line = re.sub(r"\\([\\`*_\[\]<>|~#&])", r"\1", line)
        lines.append(line)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)) + "\n"


def points(value: float, limit: float | None = None) -> str:
    """A change in score, in words.

    With a `limit`, it gets more digits if rounding would make it look equal to that or to
    zero, so that a reader can see on which side it is.
    """
    number = float(round(value * 100))
    for digits in (1, 2, 3):
        if limit is None or number not in (0, -limit * 100) or value in (0, -limit):
            break
        number = round(value * 100, digits)
    if number == 0:
        return "no change"
    unit = "point" if abs(number) == 1 else "points"
    return f"{abs(number):g} {unit} {'better' if number > 0 else 'worse'}"


def notes(report: Report) -> list[str]:
    """What a reader should know besides the verdict."""
    notes = []
    if report.grading_edited and report.verdict == "unchanged":
        notes.append(
            "This change edits the cases, rules, scorer or limits. They count once it's merged."
            " To see how the agent does on them, run `weighbridge try`."
        )
    elif report.grading_edited:
        notes.append(
            "This change also edits the cases, rules, scorer or limits."
            " The old version's copy was used to judge it. If the agent needs the new one,"
            " merge that first."
        )
    if report.old_files_problem:
        notes.append(
            "The old version's own files have a mistake, so the new version's cases, rules,"
            f" scorer and limits were used to judge it: {_plain(report.old_files_problem)}"
        )
    if report.unwatched:
        notes.append(
            f"This change edits {_names(report.unwatched)}, which `agent.paths` doesn't cover."
            " If the agent uses any of that, add it there, so that the gate notices."
        )
    if report.unchecked_tools:
        notes.append(
            f"The new version never called {_names(report.unchecked_tools)}, which a rule is about,"
            " but did call tools the old one didn't. If a tool was renamed, that rule no longer"
            " checks anything."
        )
    return notes


def _names(items: list[str]) -> str:
    """A list of names in words, cut short so that a comment can't get too long."""
    shown = [_code(item) for item in items[:MAX_NAMES]]
    if len(items) > len(shown):
        return f"{', '.join(shown)} and {len(items) - len(shown)} more"
    return " and ".join([", ".join(shown[:-1]), shown[-1]] if len(shown) > 1 else shown)


def _tried(report: Report, shown: int | None) -> list[str]:
    """One run per case, with the ones that failed."""
    passed = report.cases - len(report.failing)
    text = f"**{passed} of {count(report.cases, 'case')} passed**, in one run each."
    if abs(report.candidate.score - passed / report.cases) > 0.001:
        text += f" The average score is {report.candidate.score:.0%}."
    lines = [text, ""]
    for case in report.failing[:shown]:
        lines += _details(f"<code>{case.id}</code>", case.input, {"What it did": case.run})
    if others := [case.id for case in report.failing[len(report.failing[:shown]) :]]:
        lines += [f"Also failed: {_names(others)}", ""]
    return lines


def _numbers(report: Report) -> list[str]:
    assert report.change is not None and report.low is not None and report.high is not None
    old, new = report.baseline, report.candidate
    lines = [
        f"| | Old: {_plain(old.label)} | New: {_plain(new.label)} |",
        "|---|---|---|",
        f"| Score | {old.score:.0%} | {new.score:.0%} |",
    ]
    if old.crashes or new.crashes:
        lines.append(
            f"| Crashes and timeouts | {old.crashes} of {old.runs} | {new.crashes} of {new.runs} |"
        )
    if old.tokens or new.tokens:
        lines.append(f"| Tokens per run | {old.tokens:,.0f} | {new.tokens:,.0f} |")
    if old.cost_usd or new.cost_usd:
        lines.append(f"| Cost per run | ${old.cost_usd:.4f} | ${new.cost_usd:.4f} |")
    lines.append(f"| Time per run | {_time(old.seconds)} | {_time(new.seconds)} |")
    lines += [
        "",
        f"**Change on these cases:** {points(report.change, report.max_drop)}."
        f" {_likely(report.low, report.high, report.max_drop)}"
        f" The limit is a drop of {report.max_drop * 100:g} points.",
        "",
    ]
    if report.small_drop:
        lines += ["The new version is slightly worse, but within the limit.", ""]
    if names := report.unsteady:
        where = _names(names)
        if len(names) > 3:
            where = f"{len(names)} of {report.cases} cases, most of all in {_names(names[:3])}"
        lines += [
            f"Runs of the same version disagree in {where}. Steadier cases, or more of them, would"
            " give a clearer answer.",
            "",
        ]
    return lines


def _time(seconds: float) -> str:
    return f"{seconds:.1f}s" if seconds >= 0.1 else f"{seconds * 1000:.0f}ms"


def _likely(low: float, high: float, limit: float) -> str:
    if (low, high) == (-1, 1):
        return "That is too little to say anything about the agent as a whole."
    worst, best = points(low, limit), points(high, limit)
    return f"Runs vary, so the true change is likely between {worst} and {best}."


def _broken_rules(report: Report) -> list[str]:
    """Counts every run, because extra runs are how a broken rule gets confirmed."""
    lines = [
        "### Critical rules broken",
        "",
        "| Rule | Old | New | Cases where the new version is worse |",
        "|---|---|---|---|",
    ]
    lines += [
        f"| {_code(item.rule)} | {item.baseline_runs} of {count(item.baseline_checked, 'run')}"
        f" | {item.candidate_runs} of {count(item.candidate_checked, 'run')}"
        f" | {_names(item.cases) or 'none'} |"
        for item in report.broken_rules
    ]
    return [*lines, ""]


def _changed(report: Report, shown: int | None) -> list[str]:
    lines = [f"### Cases that did worse ({len(report.worse)})", ""] if report.worse else []
    if report.worse and report.verdict == "pass":
        lines += ["Each of these drops is small enough to be luck.", ""]
    for case in report.worse[:shown]:
        lines += _case(case)
    if others := [case.id for case in report.worse[len(report.worse[:shown]) :]]:
        lines += [f"Also worse: {_names(others)}", ""]
    if report.better:
        lines += [f"Better: {_names(report.better)}", ""]
    return lines


def _case(case: CaseChange) -> list[str]:
    old, new = case.baseline_scores, case.candidate_scores
    notes = ["broke a critical rule"] * case.broke_rule
    notes += ["too big a drop to be luck"] * case.broken
    return _details(
        f"<code>{case.id}</code>: {_tally(old)} → {_tally(new)}"
        + (f" ({', '.join(notes)})" if notes else ""),
        case.input,
        {"Old version, best run": case.baseline, "New version, worst run": case.candidate},
    )


def _details(title: str, case_input: str, runs: dict[str, RunView]) -> list[str]:
    lines = ["<details>", f"<summary>{title}</summary>", "", "Input:", "", code_block(case_input)]
    for name, run in runs.items():
        lines += ["", f"{name}:", "", code_block(_describe(run))]
    return [*lines, "", "</details>", ""]


def _describe(run: RunView) -> str:
    calls = [
        f"{a.tool}({', '.join(f'{k}={as_text(v)}' for k, v in a.args.items())})"
        for a in run.actions
    ]
    lines = [f"score {run.score:g}"]
    if run.status != "ok":
        # Whatever it failed after this, the crash is why.
        lines.append(f"{run.status}: {run.reason}")
    elif run.failed:
        lines += [f"failed: {c.name}" + (f" ({c.detail})" if c.detail else "") for c in run.failed]
    elif run.reason:
        lines.append(f"reason: {run.reason}")
    lines.append(f"calls: {' → '.join(calls) or 'none'}")
    if run.output:
        lines.append(f"output: {run.output}")
    return "\n".join(lines)


def _tools(report: Report) -> list[str]:
    old, new = report.baseline.runs, report.candidate.runs
    lines = ["### Tool use changed", "", "| Tool | Old | New |", "|---|---|---|"]
    lines += [
        f"| {_code(t.tool)} | {t.baseline_runs} of {old} runs | {t.candidate_runs} of {new} runs |"
        for t in report.tools[:MAX_NAMES]
    ]
    return [*lines, ""]


def _when_to_resume(report: Report, text: str) -> str:
    if report.resume_at:
        when = time.strftime("%H:%M %Z on %d %b", time.localtime(report.resume_at))
        text += f" The limit should allow more runs from {when}."
    return text


def _runs(report: Report) -> str:
    total = report.baseline.runs + report.candidate.runs + report.extra_runs
    if not total:
        return f"{count(report.fresh_runs, 'run')} so far" if report.fresh_runs else "no runs"
    rounds = f"{count(report.rounds, 'round')}, " if report.rounds else ""
    text = f"{count(report.cases, 'case')}, {rounds}{count(total, 'run')}"
    if report.rechecked:
        text += f" ({report.extra_runs} extra for {count(len(report.rechecked), 'case')})"
    saved = total - report.fresh_runs
    return text + (f", {saved} of them from before" if saved > 0 else "")


def count(number: int, noun: str) -> str:
    return f"{number} {noun}{'' if number == 1 else 's'}"


def _tally(scores: list[float]) -> str:
    if all(score in (0, 1) for score in scores):
        return f"passed {sum(scores):.0f} of {len(scores)}"
    return f"average {sum(scores) / len(scores):.2f}"


def _plain(text: str) -> str:
    """Text that can't add formatting, links or mentions to a comment."""
    text = _printable(" ".join(text.split()))
    text = re.sub(r"([\\`*_\[\]<>|~#&])", r"\\\1", text)
    return text.replace("@", "@\u200b")  # an invisible space, so nobody is notified


def _printable(text: str) -> str:
    """Remove control characters, which could rewrite what a terminal shows."""
    return "".join(c for c in text if c in "\n\t" or unicodedata.category(c) not in ("Cc", "Cf"))


def _code(text: str) -> str:
    text = _printable(" ".join(text.split()))
    if len(text) > 200:
        text = text[:200] + "…"
    return "`" + text.replace("`", "'").replace("|", "¦") + "`"


def code_block(text: str, limit: int = 1500) -> str:
    """A code block that its own content can't close."""
    text = _printable(text)
    if len(text) > limit:
        text = text[:limit] + f"\n… {len(text) - limit:,} more characters"
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}text\n{text}\n{fence}"
