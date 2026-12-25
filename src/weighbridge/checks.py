"""Check one run against what its case expects."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from .config import Case, Expect, OutputCheck, Rule, TextCheck, ToolMatch
from .matching import as_text, matches
from .protocol import Action, AgentResult


class Check(BaseModel):
    """The outcome of one check. `detail` says what went wrong."""

    name: str
    passed: bool
    detail: str = ""
    critical: bool = False


def run_checks(
    case: Case, shared_rules: Sequence[Rule], result: AgentResult, files: Mapping[str, str | None]
) -> list[Check]:
    checks = _check_expected(case.expect, result, files)
    checks += [check_rule(rule, result.actions) for rule in [*shared_rules, *case.rules]]
    return checks


def read_expected_files(expect: Expect, workdir: Path) -> dict[str, str | None]:
    """Read only the files a case mentions. None means the file isn't there."""
    found: dict[str, str | None] = {}
    base = workdir.resolve()
    for name in expect.files:
        path = (base / name).resolve()
        inside = path.is_relative_to(base)
        found[name] = path.read_text(errors="replace") if inside and path.is_file() else None
    return found


def _check_expected(
    expect: Expect, result: AgentResult, files: Mapping[str, str | None]
) -> list[Check]:
    checks = _check_output(expect.output, result.output) if expect.output else []
    if expect.state is not None:
        passed = matches(expect.state, result.state)
        detail = "" if passed else f"wanted {_short(expect.state)}, got {_short(result.state)}"
        checks.append(Check(name="end state", passed=passed, detail=detail))
    for name, wanted in expect.files.items():
        content = files.get(name)
        right = wanted.exists == (content is not None)
        problem = "" if right else "is missing" if wanted.exists else "shouldn't exist"
        checks.append(Check(name=f"file {name}", passed=right, detail=problem))
        if content is not None and wanted.exists:
            if wanted.equals is not None:
                checks.append(_check_equal(f"file {name}", wanted.equals, content))
            checks += _check_text(f"file {name}", wanted, content)
    return checks


def _check_output(wanted: OutputCheck, output: Any) -> list[Check]:
    checks = []
    if wanted.equals is not None:
        checks.append(_check_equal("output", wanted.equals, output))
    if wanted.fields is not None:
        passed = matches(wanted.fields, output)
        checks.append(_check(f"output has {_short(wanted.fields)}", passed, output))
    return checks + _check_text("output", wanted, "" if output is None else as_text(output))


def _check_equal(what: str, wanted: Any, got: Any) -> Check:
    # As JSON, because 5 and "5" aren't equal, and neither are "a" and "a\n".
    passed = matches(wanted, got)
    return _check(f"{what} equals {_short(_json(wanted))}", passed, _json(got))


def _check_text(what: str, wanted: TextCheck, text: str) -> list[Check]:
    def has(part: str) -> bool:
        return part.casefold() in text.casefold()

    found = [(f"contains {part!r}", has(part)) for part in wanted.contains]
    found += [(f"doesn't contain {part!r}", not has(part)) for part in wanted.not_contains]
    if wanted.matches is not None:
        found.append((f"matches {wanted.matches!r}", bool(re.search(wanted.matches, text))))
    return [_check(f"{what} {name}", passed, text) for name, passed in found]


def _check(name: str, passed: bool, got: Any) -> Check:
    return Check(name=name, passed=passed, detail="" if passed else f"got {_short(got)}")


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def check_rule(rule: Rule, actions: Sequence[Action]) -> Check:
    name, problem = _apply(rule, actions)
    return Check(name=name, passed=not problem, detail=problem, critical=rule.is_critical)


def _apply(rule: Rule, actions: Sequence[Action]) -> tuple[str, str]:
    """Return the rule in words, and what went wrong (empty if nothing did)."""
    called = [action.tool for action in actions]
    where = f" with {_short(rule.with_)}" if rule.with_ else ""

    if rule.must_call is not None:
        hits = len(_hits(rule.must_call, rule.with_, actions))
        wanted = f" {rule.times} time{'' if rule.times == 1 else 's'}" if rule.times else ""
        ok = hits == rule.times if rule.times else hits > 0
        near = [a.args for a in actions if a.tool == rule.must_call]
        got = (
            f"called {hits} times"
            if hits
            else f"called with {_short(near)}"
            if near
            else "not called"
        )
        return f"must call {rule.must_call}{where}{wanted}", "" if ok else got

    if rule.never is not None:
        hits_at = _hits(rule.never, rule.with_, actions)
        if rule.unless_before is None:
            problem = f"called with {_short(actions[hits_at[0]].args)}" if hits_at else ""
            return f"never call {rule.never}{where}", problem
        needed = rule.unless_before
        if isinstance(needed, str):
            needed = ToolMatch(tool=needed)
        earlier = _hits(needed.tool, needed.with_, actions)
        bad = [i for i in hits_at if not earlier or earlier[0] > i]
        detail = f" with {_short(needed.with_)}" if needed.with_ else ""
        return (
            f"never call {rule.never}{where} before {needed.tool}{detail}",
            f"{rule.never} was called without {needed.tool} first" if bad else "",
        )

    if rule.at_most is not None:
        over = [
            f"{t} called {called.count(t)} times"
            for t, n in rule.at_most.items()
            if called.count(t) > n
        ]
        limits = ", ".join(f"{tool} {count}" for tool, count in rule.at_most.items())
        return f"at most: {limits}", "; ".join(over)

    if rule.order is not None:
        position = 0
        for tool in called:
            if position < len(rule.order) and tool == rule.order[position]:
                position += 1
        done = position == len(rule.order)
        got = " → ".join(called) or "no calls"
        return f"order: {' → '.join(rule.order)}", "" if done else f"got {got}"

    allowed = rule.only or []
    extra = sorted(set(called) - set(allowed))
    return (
        f"only call {', '.join(allowed) or 'nothing'}",
        f"called {', '.join(extra)}" if extra else "",
    )


def _hits(tool: str, args: dict[str, Any], actions: Sequence[Action]) -> list[int]:
    return [
        i for i, a in enumerate(actions) if a.tool == tool and (not args or matches(args, a.args))
    ]


def _short(value: Any, limit: int = 160) -> str:
    text = as_text(value) or "nothing"
    return text if len(text) <= limit else text[: limit - 1] + "…"
