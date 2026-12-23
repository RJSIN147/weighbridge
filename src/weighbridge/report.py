"""Write a report as Markdown, for a terminal or a pull request."""

from __future__ import annotations

import os
import re
import time
import unicodedata
from collections.abc import Mapping

from .evidence import CaseChange, Report, RunView
from .matching import as_text
from .store import PersonDecision

HEADLINES = {
    "pass": "✅ Pass",
    "block": "⛔ Block",
    "review": "🔎 Needs a person",
    "paused": "⏸️ Paused",
    "unchanged": "✅ Pass: the agent didn't change",
}
MAX_CASES_SHOWN = 5
SECRET_NAME = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL", re.IGNORECASE)


def render(
    report: Report,
    *,
    decision: PersonDecision | None = None,
    how_to_decide: str = "",
    env: Mapping[str, str] | None = None,
) -> str:
    """The report as Markdown. Agent output is untrusted, so it only appears in code."""
    lines = [f"## {HEADLINES[report.verdict]}", ""]
    if decision:
        word = "Approved" if decision.approved else "Rejected"
        lines += [f"**{word} by {_plain(decision.person)}:** {_plain(decision.reason)}", ""]
    lines += [f"{_plain(report.reason)}.", ""]
    if report.verdict == "paused":
        lines += [_when_to_resume(report), ""]
    if report.grading_edited:
        lines += [
            "> This change also edits the cases, rules, scorer or limits."
            " The old version's copy was used to judge it.",
            "",
        ]
    if report.change is not None:
        lines += _numbers(report)
    lines += _violations(report)
    lines += _worse(report)
    if report.tools:
        lines += _tools(report)
    if report.verdict == "review" and decision is None and how_to_decide:
        lines += ["### Decide", "", how_to_decide, ""]
    lines += [f"<sub>Comparison `{report.id}`, {_runs(report)}</sub>"]
    return redact("\n".join(lines), os.environ if env is None else env) + "\n"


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
            line = re.sub(r"</?(details|summary|code|sub)>", "", line)
            line = re.sub(r"\\([\\`*_\[\]<>|~#])", r"\1", line)
        lines.append(line)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)) + "\n"


def redact(text: str, env: Mapping[str, str]) -> str:
    """Remove the values of environment variables that look like secrets."""
    secrets = [v for name, v in env.items() if SECRET_NAME.search(name) and len(v) >= 8]
    for secret in sorted(secrets, key=len, reverse=True):
        text = text.replace(secret, "[hidden]")
    return text


def points(value: float) -> str:
    number = round(value * 100)
    if number == 0:
        return "no change"
    unit = "point" if abs(number) == 1 else "points"
    return f"{abs(number)} {unit} {'better' if number > 0 else 'worse'}"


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
    lines.append(f"| Time per run | {old.seconds:.1f}s | {new.seconds:.1f}s |")
    lines += [
        "",
        f"**Change:** {points(report.change)}. The true change is likely between"
        f" {points(report.low)} and {points(report.high)}. The limit is a drop of"
        f" {report.max_drop * 100:g} points.",
        "",
    ]
    if report.small_drop:
        lines += ["The new version is slightly worse, but within the limit.", ""]
    return lines


def _violations(report: Report) -> list[str]:
    lines = []
    for title, items in (
        ("Critical rules only the new version broke", report.new_violations),
        ("Critical rules both versions broke", report.known_violations),
    ):
        if items:
            lines += [f"### {title}", "", *(f"- {_code(item)}" for item in items), ""]
    return lines


def _worse(report: Report) -> list[str]:
    if not report.worse:
        return []
    lines = [f"### Cases that got worse ({len(report.worse)})", ""]
    for case in report.worse[:MAX_CASES_SHOWN]:
        lines += _case(case)
    hidden = report.worse[MAX_CASES_SHOWN:]
    if hidden:
        lines += [f"Also worse: {', '.join(_code(case.id) for case in hidden)}", ""]
    if report.better:
        lines += [f"Better: {', '.join(_code(name) for name in report.better)}", ""]
    return lines


def _case(case: CaseChange) -> list[str]:
    old, new = case.baseline_scores, case.candidate_scores
    note = " (always passed before, never passes now)" if case.broken else ""
    return [
        "<details>",
        f"<summary><code>{case.id}</code>: {_tally(old)} → {_tally(new)}{note}</summary>",
        "",
        "Input:",
        "",
        _block(case.input),
        "",
        "Old version:",
        "",
        _block(_describe(case.baseline)),
        "",
        "New version:",
        "",
        _block(_describe(case.candidate)),
        "",
        "</details>",
        "",
    ]


def _describe(run: RunView) -> str:
    calls = [
        f"{a.tool}({', '.join(f'{k}={as_text(v)}' for k, v in a.args.items())})"
        for a in run.actions
    ]
    lines = [f"score {run.score:g}" + (f" ({run.status})" if run.status != "ok" else "")]
    if run.failed:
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
        for t in report.tools
    ]
    return [*lines, ""]


def _when_to_resume(report: Report) -> str:
    text = "Finished runs are saved, so running this again carries on from here."
    if report.resume_at:
        when = time.strftime("%H:%M on %d %b", time.localtime(report.resume_at))
        text += f" The limit should allow more runs from {when}."
    return text


def _runs(report: Report) -> str:
    total = report.baseline.runs + report.candidate.runs
    if not total:
        return "no runs used" if not report.fresh_runs else f"{report.fresh_runs} runs so far"
    rounds = f"{report.rounds} round{'' if report.rounds == 1 else 's'}"
    saved = total - report.fresh_runs
    reused = f", {saved} of them saved from before" if saved > 0 else ""
    return f"{report.cases} cases, {rounds}, {total} runs{reused}"


def _tally(scores: list[float]) -> str:
    if all(score in (0, 1) for score in scores):
        return f"passed {sum(scores):.0f} of {len(scores)}"
    return f"average {sum(scores) / len(scores):.2f}"


def _plain(text: str) -> str:
    """Text that can't add formatting, links or mentions to a comment."""
    text = _printable(" ".join(text.split()))
    text = re.sub(r"([\\`*_\[\]<>|~#])", r"\\\1", text)
    return text.replace("@", "@\u200b")  # an invisible space, so nobody is notified


def _printable(text: str) -> str:
    """Remove control characters, which could rewrite what a terminal shows."""
    return "".join(c for c in text if c in "\n\t" or unicodedata.category(c) not in ("Cc", "Cf"))


def _code(text: str) -> str:
    return "`" + _printable(" ".join(text.split())).replace("`", "'").replace("|", "¦") + "`"


def _block(text: str, limit: int = 1500) -> str:
    """A code block that its own content can't close."""
    text = _printable(text)
    if len(text) > limit:
        text = text[:limit] + f"\n… {len(text) - limit:,} more characters"
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}text\n{text}\n{fence}"
