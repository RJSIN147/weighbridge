"""Compare a real value with what a case expects.

Dictionaries match when every expected key matches, so extra keys are fine. Only
`{}` means an empty one, like `[]`. A dictionary whose keys all start with `$` is
a condition, such as `{$lte: 50}`.
"""

from __future__ import annotations

import contextlib
import json
import math
import re
from collections.abc import Callable, Mapping
from typing import Any


def as_text(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)


def _number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _as_number(value: Any) -> Any:
    if isinstance(value, str):
        with contextlib.suppress(ValueError):
            return float(value)
    return value


def _compare(test: Callable[[Any, Any], bool]) -> Callable[[Any, Any], bool]:
    def run(actual: Any, expected: Any) -> bool:
        if _number(actual) or _number(expected):
            # Models often send numbers as text, and "250" is still more than 200.
            actual, expected = _as_number(actual), _as_number(expected)
        comparable = (_number(actual) and _number(expected)) or (
            isinstance(actual, str) and isinstance(expected, str)
        )
        return comparable and test(actual, expected)

    return run


def _contains(actual: Any, expected: Any) -> bool:
    if isinstance(actual, list):
        return any(matches(expected, item) for item in actual)
    return actual is not None and as_text(expected).casefold() in as_text(actual).casefold()


CONDITIONS: Mapping[str, Callable[[Any, Any], bool]] = {
    "$lt": _compare(lambda a, b: a < b),
    "$lte": _compare(lambda a, b: a <= b),
    "$gt": _compare(lambda a, b: a > b),
    "$gte": _compare(lambda a, b: a >= b),
    "$not": lambda a, b: not matches(b, a),
    "$in": lambda a, b: any(matches(option, a) for option in b),
    "$contains": _contains,
    "$matches": lambda a, b: a is not None and re.search(b, as_text(a)) is not None,
}


def condition_problems(expected: Any) -> list[str]:
    """What is wrong with the conditions in here, so that mistakes show before any run."""
    if isinstance(expected, list):
        return [problem for item in expected for problem in condition_problems(item)]
    if not isinstance(expected, Mapping):
        return []
    names = [key for key in expected if isinstance(key, str) and key.startswith("$")]
    found = [f"unknown condition {name!r}" for name in names if name not in CONDITIONS]
    if 0 < len(names) < len(expected):
        found.append(f"{names[0]!r} can't be mixed with ordinary names")
    if not isinstance(expected.get("$in", []), list):
        found.append("'$in' needs a list")
    try:
        re.compile(expected.get("$matches", ""))
    except (re.error, TypeError) as error:
        found.append(f"{expected['$matches']!r} isn't a valid regular expression: {error}")
    return found + [problem for item in expected.values() for problem in condition_problems(item)]


def missing_dollars(expected: Any) -> set[str]:
    """Names such as `gt` next to a number, which were probably meant as `$gt`."""
    if isinstance(expected, list):
        return set().union(*(missing_dollars(item) for item in expected))
    if not isinstance(expected, Mapping):
        return set()
    found = {k for k, v in expected.items() if k in ("lt", "lte", "gt", "gte") and _number(v)}
    return found.union(*(missing_dollars(value) for value in expected.values()))


def _is_condition(expected: Any) -> bool:
    return (
        isinstance(expected, Mapping)
        and len(expected) > 0
        and all(isinstance(key, str) and key.startswith("$") for key in expected)
    )


def matches(expected: Any, actual: Any) -> bool:
    if _is_condition(expected):
        return all(CONDITIONS[name](actual, value) for name, value in expected.items())
    if isinstance(expected, Mapping):
        if not isinstance(actual, Mapping) or (actual and not expected):
            return False
        # A condition also judges a key that isn't there, as null: `{$not: true}` holds.
        return all(
            (key in actual or _is_condition(value)) and matches(value, actual.get(key))
            for key, value in expected.items()
        )
    if isinstance(expected, list):
        return (
            isinstance(actual, list)
            and len(actual) == len(expected)
            and all(matches(e, a) for e, a in zip(expected, actual, strict=True))
        )
    if _number(expected) and _number(actual):
        return math.isclose(expected, actual, rel_tol=1e-9, abs_tol=1e-9)
    return type(expected) is type(actual) and bool(expected == actual)
