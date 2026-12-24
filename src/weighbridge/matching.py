"""Compare a real value with what a case expects.

Dictionaries match when every expected key matches, so extra keys are fine.
A dictionary whose keys all start with `$` is a condition, such as `{$lte: 50}`.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable, Mapping
from typing import Any


def as_text(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)


def _number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _compare(test: Callable[[Any, Any], bool]) -> Callable[[Any, Any], bool]:
    def run(actual: Any, expected: Any) -> bool:
        comparable = (_number(actual) and _number(expected)) or (
            isinstance(actual, str) and isinstance(expected, str)
        )
        return comparable and test(actual, expected)

    return run


def _contains(actual: Any, expected: Any) -> bool:
    if isinstance(actual, list):
        return any(matches(expected, item) for item in actual)
    return as_text(expected).casefold() in as_text(actual).casefold()


CONDITIONS: Mapping[str, Callable[[Any, Any], bool]] = {
    "$lt": _compare(lambda a, b: a < b),
    "$lte": _compare(lambda a, b: a <= b),
    "$gt": _compare(lambda a, b: a > b),
    "$gte": _compare(lambda a, b: a >= b),
    "$not": lambda a, b: not matches(b, a),
    "$in": lambda a, b: any(matches(option, a) for option in b),
    "$contains": _contains,
    "$matches": lambda a, b: re.search(b, as_text(a)) is not None,
}


def unknown_conditions(expected: Any) -> list[str]:
    """Names starting with `$` that don't exist, so typos fail before any run."""
    found: list[str] = []
    if isinstance(expected, Mapping):
        for key, value in expected.items():
            if isinstance(key, str) and key.startswith("$") and key not in CONDITIONS:
                found.append(key)
            found += unknown_conditions(value)
    elif isinstance(expected, list):
        for item in expected:
            found += unknown_conditions(item)
    return found


def missing_dollars(expected: Any) -> set[str]:
    """Names such as `gt` next to a number, which were probably meant as `$gt`."""
    if isinstance(expected, list):
        return set().union(*(missing_dollars(item) for item in expected))
    if not isinstance(expected, Mapping):
        return set()
    found = {k for k, v in expected.items() if k in ("lt", "lte", "gt", "gte") and _number(v)}
    return found.union(*(missing_dollars(value) for value in expected.values()))


def matches(expected: Any, actual: Any) -> bool:
    if isinstance(expected, Mapping):
        if expected and all(isinstance(k, str) and k.startswith("$") for k in expected):
            return all(CONDITIONS[name](actual, value) for name, value in expected.items())
        return isinstance(actual, Mapping) and all(
            key in actual and matches(value, actual[key]) for key, value in expected.items()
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
